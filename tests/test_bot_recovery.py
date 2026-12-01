"""B3 Bot cold recovery, direct-child settlement ordering and startup isolation."""

import ast
import asyncio
import inspect
import logging
import pickle
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import lan_mesh.schema_upgrade as schema_upgrade
from lan_mesh.bot_registry import BotConflict, BotRegistry
from lan_mesh.database import Database
from lan_mesh import station_lifecycle
from lan_mesh.station_routes_bots import build_bot_routes


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(Database, "backup", lambda self: "")
    monkeypatch.setattr(schema_upgrade, "backup_root", lambda: tmp_path / "snapshots")
    database = Database(str(tmp_path / "bots.sqlite3"))
    yield database
    database._get_conn().close()


@pytest.fixture
def registry(db):
    return BotRegistry(db)


@pytest.fixture
def tree(registry):
    parent = registry.create("lead")["bot_id"]
    child = registry.create("child", parent_bot_id=parent)["bot_id"]
    return parent, child


def _snapshot(db):
    rows = db._get_conn().execute("SELECT * FROM bots ORDER BY rowid").fetchall()
    return pickle.dumps([tuple(row) for row in rows])


def _mixed_states(registry):
    root = registry.create("lead")["bot_id"]
    bots = [root] + [registry.create(name, parent_bot_id=root)["bot_id"]
                     for name in ("second", "idle", "closed")]
    registry.rename(bots[1], "renamed")
    for bot_id in bots[:2]:
        registry.start(bot_id)
    registry.close(bots[3], "preserved reason")
    return bots


def test_recover_only_changes_running_state_and_preserves_count(registry, db, caplog):
    caplog.set_level(logging.INFO, logger="lan_mesh.bot_registry")
    bots = _mixed_states(registry)
    before = {bot_id: registry.get(bot_id) for bot_id in bots}
    count = db._get_conn().execute("SELECT COUNT(*) FROM bots").fetchone()[0]
    recovered = registry.recover()
    assert {bot["bot_id"] for bot in recovered} == set(bots[:2])
    assert db._get_conn().execute("SELECT COUNT(*) FROM bots").fetchone()[0] == count
    for bot_id in bots:
        expected = dict(before[bot_id])
        if expected["state"] == "running":
            expected["state"] = "idle"
        assert pickle.dumps(registry.get(bot_id)) == pickle.dumps(expected)
    for bot_id in bots[:2]:
        assert ("lan_mesh.bot_registry", logging.INFO,
                f"[Bot] 冷恢复: {bot_id} running -> idle") in caplog.record_tuples


def test_recover_second_call_is_byte_identical(registry, db):
    _mixed_states(registry)
    assert len(registry.recover()) == 2
    first = _snapshot(db)
    assert registry.recover() == []
    assert _snapshot(db) == first


def test_recover_after_connection_closed_and_database_reopened(registry, db):
    bot_id = registry.create("lead")["bot_id"]
    registry.start(bot_id)
    db._get_conn().close()
    del db._local.conn
    reopened = Database(str(db.path))
    try:
        restored = BotRegistry(reopened)
        assert restored.get(bot_id)["state"] == "running"
        assert restored.recover()[0]["bot_id"] == bot_id
        assert restored.get(bot_id)["state"] == "idle"
    finally:
        reopened._get_conn().close()


def test_recover_logs_failed_row_and_continues(registry, db, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="lan_mesh.bot_registry")
    bots = _mixed_states(registry)
    connection = db._get_conn()

    class FailingConnection:
        def __enter__(self):
            connection.__enter__()
            return self

        def __exit__(self, *args):
            return connection.__exit__(*args)

        def close(self) -> None:
            connection.close()

        def execute(self, sql, params=()):
            if sql.startswith("UPDATE bots SET state='idle'") and params[0] == bots[0]:
                raise sqlite3.OperationalError("injected row failure")
            return connection.execute(sql, params)

    monkeypatch.setattr(db, "_get_conn", lambda: FailingConnection())
    assert [bot["bot_id"] for bot in registry.recover()] == [bots[1]]
    assert registry.get(bots[0])["state"] == "running"
    assert registry.get(bots[1])["state"] == "idle"
    assert ("lan_mesh.bot_registry", logging.WARNING,
            f"[Bot] WARN 冷恢复失败 bot_id={bots[0]}: injected row failure") in caplog.record_tuples
    assert ("lan_mesh.bot_registry", logging.INFO,
            f"[Bot] 冷恢复: {bots[1]} running -> idle") in caplog.record_tuples
    assert connection.execute("SELECT COUNT(*) FROM bots").fetchone()[0] == 4


def test_finish_blocks_running_direct_child(registry, tree, db):
    parent, child = tree
    registry.start(parent)
    registry.start(child)
    before = _snapshot(db)
    with pytest.raises(BotConflict, match="^子 Bot 未结算$"):
        registry.finish(parent)
    assert _snapshot(db) == before


def test_child_finish_allows_parent_finish(registry, tree):
    parent, child = tree
    registry.start(parent)
    registry.start(child)
    registry.finish(child)
    assert registry.finish(parent)["state"] == "idle"


@pytest.mark.parametrize("parent_running", [False, True])
def test_close_blocks_until_child_closed(registry, tree, db, parent_running):
    parent, child = tree
    if parent_running:
        registry.start(parent)
    registry.start(child)
    before = _snapshot(db)
    with pytest.raises(BotConflict, match="^子 Bot 未结算$"):
        registry.close(parent, "done")
    assert _snapshot(db) == before
    registry.close(child)
    assert registry.close(parent, "done")["state"] == "closed"


@pytest.mark.parametrize("action", ["finish", "close"])
def test_running_grandchild_does_not_block_parent(registry, tree, action):
    parent, child = tree
    grandchild = registry.create("grandchild", parent_bot_id=child)["bot_id"]
    registry.start(parent)
    registry.start(grandchild)
    assert getattr(registry, action)(parent)["state"] == (
        "idle" if action == "finish" else "closed")
    assert registry.get(grandchild)["state"] == "running"


@pytest.mark.parametrize("action,closed,message", [
    ("finish", False, "Bot 未在运行"),
    ("finish", True, "Bot 已关闭"),
    ("close", True, "Bot 已关闭"),
])
def test_existing_self_state_conflicts_keep_priority(registry, tree, action, closed, message):
    parent, child = tree
    if closed:
        registry.close(parent)
    registry.start(child)
    with pytest.raises(BotConflict, match=f"^{message}$"):
        getattr(registry, action)(parent)


def test_close_route_returns_exact_conflict(registry, tree):
    parent, child = tree
    registry.start(child)
    app = FastAPI()
    app.include_router(build_bot_routes(SimpleNamespace(bot_registry=registry)))
    with TestClient(app) as client:
        response = client.post(f"/api/bots/{parent}/close", json={})
    assert response.status_code == 409
    assert response.json()["detail"] == "子 Bot 未结算"
    assert registry.get(parent)["state"] == "idle"


def _startup_node():
    source = inspect.getsource(station_lifecycle)
    node = next(node for node in ast.walk(ast.parse(source))
                if isinstance(node, ast.AsyncFunctionDef) and node.name == "startup_event")
    return source, node


def test_startup_source_calls_recover_before_background_work():
    source, node = _startup_node()
    startup_source = ast.get_source_segment(source, node)
    assert "bot_registry.recover()" in startup_source
    assert startup_source.index("bot_registry.recover()") < startup_source.index("await run_in_threadpool")


@pytest.mark.parametrize("mode", ["failure", "absent", "success"])
def test_startup_recovery_does_not_block_start(mode, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="lan_mesh.station")
    import lan_mesh.mesh_delivery_service as delivery
    _, node = _startup_node()
    node.decorator_list = []
    recovery = MagicMock(return_value=[{"bot_id": "restored"}])
    if mode == "failure":
        recovery.side_effect = RuntimeError("injected startup failure")
    controller = SimpleNamespace(_ws_push_loop=AsyncMock())
    if mode != "absent":
        controller.bot_registry = SimpleNamespace(recover=recovery)
    app = SimpleNamespace(state=SimpleNamespace())
    start_delivery = MagicMock()
    monkeypatch.setattr(delivery, "call_delivery", start_delivery)
    namespace = {"__package__": "lan_mesh", "self": controller, "app": app,
                 "asyncio": asyncio, "logger": station_lifecycle.logger}
    module = ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[]))
    exec(compile(module, "<startup_event>", "exec"), namespace)

    async def run_startup():
        await namespace["startup_event"]()
        await asyncio.gather(*app.state.background_tasks)

    asyncio.run(run_startup())
    start_delivery.assert_called_once_with(controller, "start")
    if mode == "absent":
        recovery.assert_not_called()
        assert not caplog.records
    else:
        recovery.assert_called_once_with()
        message = ("[Bot] 冷恢复失败（不阻断启动）: injected startup failure" if mode == "failure"
                   else "[Bot] 启动冷恢复完成: 1 个 running -> idle")
        level = logging.WARNING if mode == "failure" else logging.INFO
        assert ("lan_mesh.station", level, message) in caplog.record_tuples
