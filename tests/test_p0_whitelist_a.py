"""P0-A: bootstrap whitelist policy, multiuser authentication and health redaction."""

import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lan_mesh import station_routes_common as common
from lan_mesh.config import SecurityConfig
from lan_mesh.station_routes_basic import build_basic_routes


@pytest.fixture
def guard(monkeypatch):
    monkeypatch.setattr(common, "_users", {})
    monkeypatch.setattr(common, "_user_tokens", {})
    monkeypatch.setattr(common, "_mesh_auth_enabled", True)
    monkeypatch.setattr(common, "_mesh_auth_token", "test-mesh")
    monkeypatch.setattr(common, "_bootstrap_mode", "auto")
    monkeypatch.setattr(common, "_API_KEY", "")
    monkeypatch.setattr(common, "_rate_limiter", common._RateLimiter(1000))
    hit = Mock()
    app = FastAPI()
    app.middleware("http")(common.api_guard_middleware)

    async def endpoint():
        hit()
        return {"ok": True}

    for path in common._PUBLIC_SINGLE_USER | {
        "/static/test.js", "/spa/index.html", "/api/station/admin", "/api/tasks",
        "/static-private", "/spa-private",
    }:
        app.add_api_route(path, endpoint, methods=["GET", "POST"])
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, hit=hit)


def _users():
    common.configure_users([
        {"name": role, "role": role, "token": f"test-{role}"}
        for role in ("boss", "viewer")
    ])


def _headers(role="boss"):
    return {"Authorization": f"Bearer test-{role}"}


def test_single_user_auto_preserves_public_paths(guard):
    for path in sorted(common._PUBLIC_SINGLE_USER | {"/static/test.js"}):
        assert guard.client.get(path).status_code == 200, path


def test_multiuser_auto_rejects_anonymous_bootstrap(guard):
    _users()
    for path in common._PUBLIC_SINGLE_USER - common._PUBLIC_ALWAYS:
        assert guard.client.get(path).status_code == 401, path
    guard.hit.assert_not_called()


def test_multiuser_without_mesh_auth_still_requires_credentials(guard, monkeypatch):
    _users()
    monkeypatch.setattr(common, "_mesh_auth_enabled", False)
    for path in ("/api/register", "/api/heartbeat", "/api/secrets/fetch",
                 "/api/version/upgrade-notice", "/api/tasks"):
        assert guard.client.post(path).status_code == 401
        assert guard.client.post(path, headers=_headers("invalid")).status_code == 401
    guard.hit.assert_not_called()


def test_missing_bearer_is_unauthorized(guard):
    _users()
    assert guard.client.post("/api/station/admin").status_code == 401
    guard.hit.assert_not_called()


@pytest.mark.parametrize("token", ["unknown-token", ""])
def test_unresolved_bearer_is_unauthorized(guard, token):
    _users()
    response = guard.client.post("/api/station/admin", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401
    guard.hit.assert_not_called()


def test_boss_authenticated_with_mesh_auth_disabled(guard, monkeypatch):
    _users()
    monkeypatch.setattr(common, "_mesh_auth_enabled", False)
    assert guard.client.post("/api/station/admin", headers=_headers()).status_code == 200
    guard.hit.assert_called_once()


def test_mesh_token_is_boss_with_mesh_auth_disabled(guard, monkeypatch):
    _users()
    monkeypatch.setattr(common, "_mesh_auth_enabled", False)
    access = Mock(wraps=common._check_role_access)
    monkeypatch.setattr(common, "_check_role_access", access)
    response = guard.client.post("/api/station/admin", headers=_headers("mesh"))
    assert response.status_code == 200
    access.assert_called_once_with("/api/station/admin", "POST", "boss")
    guard.hit.assert_called_once()


@pytest.mark.parametrize("token", ["", "unknown-token"])
def test_empty_mesh_token_cannot_authenticate(guard, monkeypatch, token):
    _users()
    monkeypatch.setattr(common, "_mesh_auth_enabled", False)
    monkeypatch.setattr(common, "_mesh_auth_token", "")
    response = guard.client.post("/api/station/admin", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401
    guard.hit.assert_not_called()


@pytest.mark.parametrize("mode", ["auto", "strict", "legacy"])
def test_multiuser_auth_token_is_public_and_redacted(guard, mode):
    _users()
    common.configure_bootstrap_mode(mode)
    owner = SimpleNamespace(db=Mock(), state=SimpleNamespace(shared_folder=""),
                            station_director=Mock())
    app = FastAPI()
    app.middleware("http")(common.api_guard_middleware)
    app.include_router(build_basic_routes(owner))
    with TestClient(app) as client:
        response = client.get("/api/station/auth-token")
    assert response.status_code == 200
    assert response.json()["role"] == ""
    assert response.json()["mesh_token"] == ""


def test_viewer_write_is_denied_without_side_effects(guard, monkeypatch):
    _users()
    monkeypatch.setattr(common, "_mesh_auth_enabled", False)
    assert guard.client.post("/api/station/admin", headers=_headers("viewer")).status_code == 403
    guard.hit.assert_not_called()


def test_legacy_preserves_public_paths_with_users(guard):
    _users()
    common.configure_bootstrap_mode("legacy")
    for path in common._PUBLIC_SINGLE_USER:
        assert guard.client.get(path).status_code == 200
    assert guard.client.get("/api/tasks").status_code == 401


def test_strict_protects_bootstrap_without_users(guard):
    common.configure_bootstrap_mode("strict")
    for path in common._PUBLIC_SINGLE_USER - common._PUBLIC_ALWAYS:
        assert guard.client.get(path).status_code == 401
    for path in common._PUBLIC_ALWAYS:
        assert guard.client.get(path).status_code == 200


def test_invalid_mode_warns_and_falls_back_to_auto(guard, monkeypatch):
    warning = Mock()
    monkeypatch.setattr(common.logger, "warning", warning)
    common.configure_bootstrap_mode("xxx")
    assert common._bootstrap_mode == "auto"
    warning.assert_called_once()
    assert guard.client.get("/api/register").status_code == 200


def test_health_redacts_workload_and_device_id(tmp_path):
    owner = SimpleNamespace(
        db=Mock(), state=SimpleNamespace(shared_folder=SimpleNamespace(path=tmp_path),
                                        start_time=time.time(), device_id="private-id"),
        station_director=Mock(), _start_timestamp=time.time(), secretary_active=False,
        discovery=Mock(), _local_pm_agent=None, bot_gateway=None,
    )
    app = FastAPI()
    app.include_router(build_basic_routes(owner))
    with TestClient(app) as client:
        health = client.get("/health").json()
        assert {"status", "uptime_secs", "components", "resources"} <= health.keys()
        assert health["workload"] == {"active_tasks": 0, "active_pms": 0, "ws_clients": 0}
        assert not {"active_tasks", "active_pms", "ws_clients"} & health.keys()
        api_health = client.get("/api/health").json()
        assert "device_id" not in api_health
        assert {"status", "uptime"} <= api_health.keys()
    owner.db.list_tasks.assert_not_called()


def test_api_key_uses_same_public_policy(guard, monkeypatch):
    monkeypatch.setattr(common, "_API_KEY", "test-api")
    assert guard.client.get("/api/register").status_code == 200
    _users()
    assert guard.client.get("/api/register", headers=_headers()).status_code == 401
    assert guard.client.get("/api/register", headers={**_headers(), "X-API-Key": "test-api"}).status_code == 200


def test_static_prefix_requires_directory_boundary(guard):
    _users()
    for path in ("/static/test.js", "/spa/index.html"):
        assert guard.client.get(path).status_code == 200
    for path in ("/static-private", "/spa-private"):
        assert guard.client.get(path).status_code == 401


def test_policy_tracks_users_added_and_removed(guard):
    assert common.is_public_path("/api/register")
    _users()
    assert not common.is_public_path("/api/register")
    common.configure_users([])
    assert common.is_public_path("/api/register")


def test_multiuser_rate_limit_keeps_anonymous_in_strict_bucket(guard, monkeypatch):
    _users()
    monkeypatch.setattr(common, "_mesh_auth_enabled", False)
    common.configure_rate_limit(1, 10)
    assert guard.client.get("/health").status_code == 200
    assert guard.client.get("/health").status_code == 429
    assert guard.client.get("/api/tasks", headers=_headers()).status_code == 200


def test_security_config_defaults_to_auto():
    assert SecurityConfig().bootstrap_mode == "auto"
    assert SecurityConfig(bootstrap_mode="strict").bootstrap_mode == "strict"


@pytest.mark.parametrize("auth_enabled", [False, True])
@pytest.mark.parametrize("multiuser", [False, True])
@pytest.mark.parametrize("token", [None, "", "invalid", "test-mesh", "test-boss", "test-viewer"])
def test_strict_bootstrap_identity_consistent(guard, monkeypatch, auth_enabled, multiuser, token):
    common.configure_bootstrap_mode("strict")
    monkeypatch.setattr(common, "_mesh_auth_enabled", auth_enabled)
    if multiuser:
        _users()
    owner = SimpleNamespace(db=Mock(), state=SimpleNamespace(shared_folder=""),
                            station_director=Mock())
    app = FastAPI()
    app.middleware("http")(common.api_guard_middleware)
    app.include_router(build_basic_routes(owner))
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    boss = token == "test-mesh" or (multiuser and token == "test-boss")
    viewer = multiuser and token == "test-viewer"
    with TestClient(app) as client:
        auth = client.get("/api/station/auth-token", headers=headers)
        bootstrap = client.get("/api/station/bootstrap-token", headers=headers)
    assert auth.status_code == 200
    assert auth.json()["role"] == ("boss" if boss else "viewer" if viewer else "")
    assert auth.json()["mesh_token"] == ("test-mesh" if boss and auth_enabled else "")
    assert bootstrap.status_code == (200 if boss else 401)
    if boss:
        assert bootstrap.json()["mesh_token"] == "test-mesh"


def test_mesh_identity_uses_trusted_rate_limit_with_auth_disabled(guard, monkeypatch):
    _users()
    monkeypatch.setattr(common, "_mesh_auth_enabled", False)
    common.configure_rate_limit(1, 10)
    assert guard.client.get("/health").status_code == 200
    assert guard.client.get("/health").status_code == 429
    assert guard.client.post("/api/station/admin", headers=_headers("mesh")).status_code == 200


@pytest.mark.parametrize("auth_enabled", [False, True])
@pytest.mark.parametrize("user_source", ["none", "config", "database"])
def test_controller_outbound_credentials_before_user_loading(tmp_path, monkeypatch, auth_enabled, user_source):
    from pathlib import Path
    from lan_mesh import auth, http_retry, station_controller as module
    from lan_mesh.config import AppConfig, UserAccount

    cfg = AppConfig()
    cfg.security.auth_enabled = auth_enabled
    if user_source == "config":
        cfg.security.users = [UserAccount(name="boss", role="boss", token="test-boss")]
    database = Mock()
    database.list_users_db.return_value = ([{"name": "boss"}] if user_source == "database" else [])
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(module, "Database", Mock(return_value=database))
    for name in ("SharedFolderManager", "StationDirector", "SkillRegistry", "BotGateway"):
        monkeypatch.setattr(module, name, Mock())
    monkeypatch.setattr("lan_mesh.skill_market.SkillMarket", Mock())
    monkeypatch.setattr("lan_mesh.shadow_dev.ShadowDevManager", Mock())
    monkeypatch.setattr("lan_mesh.workstation_optimizer.WorkstationOptimizationManager", Mock())
    monkeypatch.setattr(module.StationController, "_load_bot_config", Mock())
    monkeypatch.setattr(auth, "get_mesh_token", lambda cfg: "test-outbound-mesh")
    monkeypatch.setattr(http_retry, "_auth_token", "")
    ctl = module.StationController(cfg)
    assert ctl._mesh_auth_enabled is auth_enabled
    expected = "test-outbound-mesh" if auth_enabled or user_source != "none" else ""
    assert http_retry.get_auth_token() == expected
    assert http_retry.auth_headers() == ({"Authorization": f"Bearer {expected}"} if expected else {})
