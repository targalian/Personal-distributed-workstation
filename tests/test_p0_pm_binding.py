"""P0-C5: PM subtask sync respects task ownership and incoming batch limits."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lan_mesh import station_routes_common as common
from lan_mesh import station_routes_pm as routes
from lan_mesh.database import Database
from lan_mesh.protocol import Task


@pytest.fixture
def sync_api(tmp_path, monkeypatch):
    monkeypatch.setattr(Database, "backup", lambda self: "")
    monkeypatch.setattr(common, "_mesh_auth_enabled", True)
    monkeypatch.setattr(common, "_mesh_auth_token", "test-mesh-credential")
    monkeypatch.setattr(common, "_users", {})
    monkeypatch.setattr(common, "_user_tokens", {})
    db = Database(str(tmp_path / "pm-binding.db"))
    db.save_task(Task(
        task_id="task-a", name="A", pm_agent_id="pm-1", created_at=1,
        subtasks=[{"subtask_id": "sub-original", "name": "step", "status": "pending",
                   "description": "keep", "assigned_agent_id": "worker-1"}],
    ))
    db.save_task(Task(task_id="task-b", name="B", pm_agent_id="pm-2", created_at=2))
    db.save_task(Task(task_id="legacy", name="Legacy", pm_agent_id="", created_at=3))
    update = Mock(wraps=db.update_task_subtasks)
    monkeypatch.setattr(db, "update_task_subtasks", update)
    broadcast = AsyncMock()
    monkeypatch.setattr(routes, "_broadcast", broadcast)
    controller = SimpleNamespace(db=db, state=SimpleNamespace(ws_clients=set()),
                                 secretary_active=True)
    app = FastAPI()
    app.middleware("http")(common.api_guard_middleware)
    app.include_router(routes.build_pm_routes(controller))
    with TestClient(app, headers={"Authorization": "Bearer test-mesh-credential"}) as client:
        yield SimpleNamespace(client=client, db=db, update=update, broadcast=broadcast)
    db._get_conn().close()


def test_other_pm_cannot_overwrite_subtasks(sync_api):
    before = sync_api.db.get_task("task-a").to_dict()
    response = sync_api.client.post("/api/pm/pm-2/subtasks", json={
        "task_id": "task-a", "subtasks": [{"name": "malicious", "status": "completed"}],
    })
    assert response.status_code == 409
    assert response.json() == {"detail": "任务不属于该 PM"}
    assert sync_api.db.get_task("task-a").to_dict() == before
    sync_api.update.assert_not_called()
    sync_api.broadcast.assert_not_awaited()


def test_owner_can_sync_and_preserve_existing_fields(sync_api):
    response = sync_api.client.post("/api/pm/pm-1/subtasks", json={
        "task_id": "task-a", "subtasks": [{"name": "step", "status": "completed"}],
    })
    assert response.status_code == 200
    assert response.json() == {"ok": True, "task_id": "task-a", "subtasks": 1}
    task = sync_api.db.get_task("task-a")
    assert task.pm_agent_id == "pm-1"
    assert task.subtasks[0] == {
        "subtask_id": "sub-original", "parent_task_id": "task-a", "name": "step",
        "status": "completed", "description": "keep", "assigned_agent_id": "worker-1",
        "required_skill": "", "depends_on": [],
    }
    sync_api.update.assert_called_once_with("task-a", task.subtasks)
    sync_api.broadcast.assert_awaited_once_with(
        sync_api.broadcast.call_args.args[0], "task_updated", task.to_dict(),
    )


def test_legacy_unbound_task_syncs_with_warning(sync_api, caplog):
    with caplog.at_level(logging.WARNING, logger=routes.logger.name):
        response = sync_api.client.post("/api/pm/pm-1/subtasks", json={
            "task_id": "legacy", "subtasks": [{"name": "step"}],
        })
    assert response.status_code == 200
    task = sync_api.db.get_task("legacy")
    assert task.pm_agent_id == ""
    assert task.subtasks[0]["name"] == "step"
    assert "[PM] 兼容旧任务: 任务 legacy 无 pm_agent_id, 由 pm-1 同步" in caplog.text


@pytest.mark.parametrize("count, expected", [(200, 200), (201, 400)])
def test_incoming_subtask_limit(sync_api, count, expected):
    before = sync_api.db.get_task("task-a").to_dict()
    response = sync_api.client.post("/api/pm/pm-1/subtasks", json={
        "task_id": "task-a", "subtasks": [{"name": f"step-{i}"} for i in range(count)],
    })
    assert response.status_code == expected
    if expected == 400:
        assert sync_api.db.get_task("task-a").to_dict() == before
        sync_api.update.assert_not_called()
        sync_api.broadcast.assert_not_awaited()
    else:
        assert len(sync_api.db.get_task("task-a").subtasks) == count


def test_missing_task_id_resolves_only_calling_pm_latest_task(sync_api):
    sync_api.db.save_task(Task(task_id="task-new", name="New", pm_agent_id="pm-1", created_at=4))
    response = sync_api.client.post("/api/pm/pm-1/subtasks", json={"subtasks": [{"name": "step"}]})
    assert response.status_code == 200
    assert response.json()["task_id"] == "task-new"
    assert sync_api.db.get_task("task-new").subtasks[0]["name"] == "step"
    assert sync_api.db.get_task("task-a").subtasks[0]["status"] == "pending"
    assert sync_api.db.get_task("task-b").subtasks == []
    assert sync_api.db.get_task("legacy").subtasks == []


@pytest.mark.parametrize("pm_id, payload, expected", [
    ("pm-unknown", {"subtasks": []}, 400),
    ("pm-1", {"task_id": "missing", "subtasks": []}, 404),
])
def test_missing_task_errors_remain_unchanged(sync_api, pm_id, payload, expected):
    response = sync_api.client.post(f"/api/pm/{pm_id}/subtasks", json=payload)
    assert response.status_code == expected
    sync_api.update.assert_not_called()
    sync_api.broadcast.assert_not_awaited()
