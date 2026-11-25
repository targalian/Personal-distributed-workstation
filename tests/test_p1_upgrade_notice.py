"""P1-E11: upgrade notices require credentials and respect local upgrade policy."""

from types import SimpleNamespace
from unittest.mock import Mock, create_autospec

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lan_mesh import station_routes_basic as basic
from lan_mesh import station_routes_common as common
from lan_mesh import station_sync as policy
from lan_mesh.station_controller import StationController
from lan_mesh.station_sync_service import StationSyncService


@pytest.fixture
def notice(monkeypatch):
    monkeypatch.setattr(common, "_mesh_auth_enabled", True)
    monkeypatch.setattr(common, "_mesh_auth_token", "test-mesh-credential")
    monkeypatch.setattr(common, "_users", {})
    monkeypatch.setattr(common, "_user_tokens", {})
    events, commands = Mock(), Mock()
    monkeypatch.setattr(basic, "publish_event", events)
    monkeypatch.setattr("subprocess.run", commands)
    thread = Mock()
    monkeypatch.setattr(policy.threading, "Thread", thread)
    owner = SimpleNamespace(
        db=Mock(), state=SimpleNamespace(shared_folder=""), station_director=Mock(),
        auto_upgrade_enabled=True, _upgrade_attempted=set(),
    )
    owner._auto_upgrade = lambda commit, name: StationController._auto_upgrade(owner, commit, name)
    upgrade = create_autospec(StationSyncService._auto_upgrade,
                              side_effect=StationSyncService._auto_upgrade)
    monkeypatch.setattr(StationSyncService, "_auto_upgrade", upgrade)
    app = FastAPI()
    app.middleware("http")(common.api_guard_middleware)
    app.include_router(basic.build_basic_routes(owner))
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, owner=owner, events=events,
                              commands=commands, thread=thread, upgrade=upgrade)


def send(notice, token="test-mesh-credential", **fields):
    body = {"commit": "abc123", "from_name": "leader", **fields}
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return notice.client.post("/api/version/upgrade-notice", json=body, headers=headers)


@pytest.mark.parametrize("multiuser", [False, True])
@pytest.mark.parametrize("token", [None, "invalid"])
def test_unauthenticated_cannot_trigger_upgrade(notice, multiuser, token):
    if multiuser:
        common.configure_users([{"name": "viewer", "role": "viewer", "token": "user-test"}])
    assert send(notice, token).status_code == 401
    notice.upgrade.assert_not_called()
    notice.events.assert_not_called()
    notice.thread.assert_not_called()
    notice.commands.assert_not_called()


@pytest.mark.parametrize("token", ["test-mesh-credential", "user-test"])
@pytest.mark.parametrize("auth_enabled", [False, True])
def test_multiuser_notices_are_display_only(notice, monkeypatch, token, auth_enabled):
    monkeypatch.setattr(common, "_mesh_auth_enabled", auth_enabled)
    common.configure_users([{"name": "viewer", "role": "viewer", "token": "user-test"}])
    response = send(notice, token)
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    notice.events.assert_called_once()
    notice.upgrade.assert_called_once()
    assert notice.upgrade.call_args.kwargs == {"leader_commit": "abc123", "leader_name": "leader"}
    notice.thread.assert_not_called()
    notice.commands.assert_not_called()
    assert notice.owner._upgrade_attempted == set()
    # Startup/version-leadership callers use the same protected facade.
    StationController._auto_upgrade(notice.owner, "other123", "startup-leader")
    assert notice.upgrade.call_count == 2
    notice.thread.assert_not_called()
    assert notice.owner._upgrade_attempted == set()


def test_single_user_preserves_automatic_upgrade(notice):
    assert send(notice).status_code == 200
    notice.thread.assert_called_once()
    notice.thread.return_value.start.assert_called_once()
    assert notice.owner._upgrade_attempted == {"abc123"}
    notice.events.assert_called_once()


def test_disabled_upgrade_still_displays_notice(notice):
    notice.owner.auto_upgrade_enabled = False
    assert send(notice).status_code == 200
    notice.events.assert_called_once()
    notice.upgrade.assert_not_called()
    notice.thread.assert_not_called()


def test_multiuser_credentials_required_even_when_mesh_auth_disabled(notice, monkeypatch):
    monkeypatch.setattr(common, "_mesh_auth_enabled", False)
    common.configure_users([{"name": "viewer", "role": "viewer", "token": "user-test"}])
    assert send(notice, None).status_code == 401
    assert send(notice, "invalid").status_code == 401
    notice.upgrade.assert_not_called()
    notice.events.assert_not_called()
    assert send(notice).status_code == 200
    notice.events.assert_called_once()
    notice.thread.assert_not_called()
    notice.commands.assert_not_called()


@pytest.mark.parametrize("token", [None, "invalid", "test-mesh-credential"])
def test_legacy_anonymous_notice_allowed_when_auth_disabled(notice, monkeypatch, token):
    monkeypatch.setattr(common, "_mesh_auth_enabled", False)
    assert send(notice, token).status_code == 200
    notice.events.assert_called_once()
    notice.upgrade.assert_called_once()
    assert notice.upgrade.call_args.kwargs == {"leader_commit": "abc123", "leader_name": "leader"}
    notice.thread.return_value.start.assert_called_once()


@pytest.mark.parametrize("body", [[], None, {}, {"commit": " \n "}])
def test_invalid_body_has_no_side_effects(notice, body):
    response = notice.client.post("/api/version/upgrade-notice", json=body,
                                  headers={"Authorization": "Bearer test-mesh-credential"})
    assert response.status_code == 400
    notice.upgrade.assert_not_called()
    notice.events.assert_not_called()


def test_notice_deduplication_expires_after_sixty_seconds(notice, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(basic.time, "monotonic", lambda: now[0])
    assert send(notice).status_code == 200
    now[0] = 159.99
    assert send(notice).json() == {"ok": True}
    assert notice.events.call_count == notice.upgrade.call_count == 1
    now[0] = 160.0
    assert send(notice).status_code == 200
    assert notice.events.call_count == notice.upgrade.call_count == 2
    assert send(notice, from_name="other-leader").status_code == 200
    assert send(notice, commit="def456").status_code == 200
    assert notice.events.call_count == 4


@pytest.mark.parametrize("field", ["from_name", "commit", "note", "upgrade_hint", "version"])
@pytest.mark.parametrize("value", [{"untrusted": True}, "x" * 2001])
def test_invalid_notice_fields_have_no_side_effects(notice, field, value):
    assert send(notice, **{field: value}).status_code == 400
    notice.upgrade.assert_not_called()
    notice.events.assert_not_called()


def test_notice_preserves_display_fields(notice):
    assert send(notice, note="release note", upgrade_hint="restart node", version="1.2").status_code == 200
    notice.events.assert_called_once_with("version_upgrade_notice", {
        "behind": True, "from_name": "leader", "commit": "abc123",
        "note": "release note", "hint": "restart node", "version": "1.2",
    })
