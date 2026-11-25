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
    from lan_mesh import http_retry

    monkeypatch.setattr(http_retry, "_auth_token", "")
    monkeypatch.setattr(common, "_users_db", None)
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
        "/static/test.js", "/spa/", "/spa/index.html", "/api/station/admin", "/api/tasks",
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


@pytest.mark.parametrize("auth_enabled", [False, True])
@pytest.mark.parametrize("token", [None, "", "invalid", "test-mesh"])
def test_strict_protected_posts_require_identity(guard, monkeypatch, auth_enabled, token):
    common.configure_bootstrap_mode("strict")
    monkeypatch.setattr(common, "_mesh_auth_enabled", auth_enabled)
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    for path in ("/api/register", "/api/heartbeat", "/api/tasks"):
        assert guard.client.post(path, headers=headers).status_code == (200 if token == "test-mesh" else 401)
    if token != "test-mesh":
        guard.hit.assert_not_called()


def test_strict_without_mesh_auth_uses_authenticated_rate_buckets(guard, monkeypatch):
    common.configure_bootstrap_mode("strict")
    monkeypatch.setattr(common, "_mesh_auth_enabled", False)
    common.configure_rate_limit(1, 10)
    assert guard.client.get("/health").status_code == 200
    assert guard.client.get("/health").status_code == 429
    assert guard.client.post("/api/register", headers=_headers("mesh")).status_code == 200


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


@pytest.mark.parametrize("mode", ["auto", "legacy", "strict"])
def test_static_prefix_requires_directory_boundary(guard, mode):
    common.configure_bootstrap_mode(mode)
    _users()
    for path in ("/static/test.js", "/spa", "/spa/", "/spa/index.html"):
        assert common.is_public_path(path)
        assert guard.client.get(path).status_code == 200
    for path in ("/static-private", "/spa-private"):
        assert not common.is_public_path(path)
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
@pytest.mark.parametrize("mode", ["auto", "strict"])
def test_controller_outbound_credentials_before_user_loading(tmp_path, monkeypatch, auth_enabled, user_source, mode):
    from pathlib import Path
    from lan_mesh import auth, http_retry, station_controller as module
    from lan_mesh.config import AppConfig, UserAccount

    cfg = AppConfig()
    cfg.security.auth_enabled = auth_enabled
    cfg.security.bootstrap_mode = mode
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
    expected = "test-outbound-mesh" if auth_enabled or user_source != "none" or mode == "strict" else ""
    assert http_retry.get_auth_token() == expected
    assert http_retry.auth_headers() == ({"Authorization": f"Bearer {expected}"} if expected else {})


@pytest.mark.parametrize("policy", ["strict", "multiuser"])
@pytest.mark.parametrize("source", ["process", "state", "config", "env", "file", "missing", "invalid"])
def test_worker_bootstrap_uses_existing_credentials(guard, monkeypatch, tmp_path, policy, source):
    from lan_mesh import auth, http_retry, worker as module
    from lan_mesh.config import AppConfig

    token = "a" * 64
    monkeypatch.setattr(common, "_mesh_auth_token", token)
    common.configure_bootstrap_mode("strict" if policy == "strict" else "auto")
    if policy == "multiuser":
        _users()
    monkeypatch.delenv("LAN_MESH_TOKEN", raising=False)
    token_file = tmp_path / "mesh_token"
    monkeypatch.setattr(auth, "_TOKEN_FILE", token_file)
    generate = Mock(side_effect=AssertionError("Worker must not generate a token"))
    monkeypatch.setattr(auth, "generate_token", generate)
    worker = module.WorkerAgent.__new__(module.WorkerAgent)
    worker.cfg = AppConfig()
    worker.state = module.WorkerState(secretary_ip="secretary", secretary_port=8080,
                                      device_id="worker", shared_folder=Mock())
    if source == "process":
        http_retry.set_auth_token(token)
    elif source == "state":
        worker.state.mesh_token = token
    elif source == "config":
        worker.cfg.security.mesh_token = token
    elif source == "env":
        monkeypatch.setenv("LAN_MESH_TOKEN", token)
    elif source in {"file", "invalid"}:
        token_file.write_text(token if source == "file" else "b" * 64, encoding="utf-8")
    info = SimpleNamespace(to_dict=lambda: {"device_id": "worker"}, cpu_percent=1,
                           memory_percent=2, disk_percent=3, shared_file_count=0)
    worker._collect_info = Mock(return_value=info)
    worker._register_agent_card = Mock()
    worker._pull_skills = Mock()
    monkeypatch.setattr("lan_mesh.model_resources.set_report_target_global", Mock())
    calls = []

    def post(url, **kwargs):
        calls.append(kwargs)
        assert kwargs["timeout"] == 10
        response = guard.client.post("/api/" + url.rsplit("/", 1)[-1],
                                     json=kwargs["json"], headers=kwargs["headers"])
        assert response.status_code == (401 if source in {"missing", "invalid"} else 200)
        return response

    monkeypatch.setattr(module.requests, "post", post)
    accepted = source not in {"missing", "invalid"}
    assert worker._register_with_secretary() is accepted
    assert worker._send_heartbeat() is accepted
    expected = {} if source == "missing" else {"Authorization": f"Bearer {'b' * 64 if source == 'invalid' else token}"}
    assert [call["headers"] for call in calls] == [expected, expected]
    generate.assert_not_called()
    if source != "file" and source != "invalid":
        assert not token_file.exists()
    if not accepted:
        guard.hit.assert_not_called()
        worker._register_agent_card.assert_not_called()


def test_first_dynamic_user_enables_outbound_mesh_without_restart(guard, monkeypatch):
    from lan_mesh import http_retry

    monkeypatch.setattr(common, "_mesh_auth_enabled", False)
    database = Mock()
    monkeypatch.setattr(common, "_users_db", database)
    assert http_retry.auth_headers() == {}
    created = common.create_user("first-boss", "boss")
    assert "token" in created
    database.upsert_user_db.assert_called_once()
    assert common.mesh_auth_enabled() is False
    assert http_retry.auth_headers() == _headers("mesh")
    assert guard.client.get("/api/tasks").status_code == 401

    def request(method, url, **kwargs):
        return guard.client.request(method, "/api/tasks", headers=kwargs["headers"])

    monkeypatch.setattr(http_retry.requests, "request", request)
    assert http_retry.http_get("http://station/api/tasks").status_code == 200


@pytest.mark.parametrize("policy", ["strict", "multiuser"])
@pytest.mark.parametrize("source", ["process", "state", "config", "env", "file", "missing", "invalid"])
def test_worker_card_and_skill_download_authenticate(guard, monkeypatch, tmp_path, policy, source):
    from pathlib import Path
    from lan_mesh import auth, http_retry, worker as module
    from lan_mesh.config import AppConfig

    token = "a" * 64
    monkeypatch.setattr(common, "_mesh_auth_token", token)
    monkeypatch.setattr(common, "_mesh_auth_enabled", False)
    common.configure_bootstrap_mode("strict" if policy == "strict" else "auto")
    if policy == "multiuser":
        _users()
    monkeypatch.delenv("LAN_MESH_TOKEN", raising=False)
    token_file = tmp_path / "token"
    monkeypatch.setattr(auth, "_TOKEN_FILE", token_file)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    generate = Mock(side_effect=AssertionError("Must not generate bootstrap credentials"))
    monkeypatch.setattr(auth, "generate_token", generate)
    worker = module.WorkerAgent.__new__(module.WorkerAgent)
    worker.cfg = AppConfig()
    worker.state = module.WorkerState(secretary_ip="secretary", secretary_port=8080, device_id="worker")
    worker._collect_info = Mock(return_value=SimpleNamespace(ip_addresses=["127.0.0.1"]))
    card = SimpleNamespace(to_dict=lambda: {"agent_id": "worker"}, skills=[], tools=[])
    monkeypatch.setattr(module, "generate_agent_card", Mock(return_value=card))
    if source == "process":
        http_retry.set_auth_token(token)
    elif source == "state":
        worker.state.mesh_token = token
    elif source == "config":
        worker.cfg.security.mesh_token = token
    elif source == "env":
        monkeypatch.setenv("LAN_MESH_TOKEN", token)
    elif source in {"file", "invalid"}:
        token_file.write_text(token if source == "file" else "b" * 64, encoding="utf-8")
    effects = Mock()
    app = FastAPI()
    app.middleware("http")(common.api_guard_middleware)

    @app.post("/api/agents/register")
    async def register():
        effects.register()
        return {"ok": True}

    @app.get("/api/station/skills/download")
    async def download():
        effects.download()
        return [{"skill_id": "sample", "content": "# skill"}]

    calls = []
    with TestClient(app) as client:
        def request(method, url, **kwargs):
            calls.append(url)
            assert kwargs.pop("timeout") == 10
            return client.request(method, "/api/" + url.split("/api/", 1)[1], **kwargs)

        monkeypatch.setattr(module.requests, "post", lambda url, **kw: request("POST", url, **kw))
        monkeypatch.setattr(module.requests, "get", lambda url, **kw: request("GET", url, **kw))
        worker._register_agent_card()
        worker._pull_skills()
    assert len(calls) == 2
    cached = tmp_path / ".lan_mesh/skills_cache/sample/SKILL.md"
    if source in {"missing", "invalid"}:
        assert effects.mock_calls == []
        assert not cached.exists()
    else:
        effects.register.assert_called_once()
        effects.download.assert_called_once()
        assert cached.read_text(encoding="utf-8") == "# skill"
        assert worker.state.mesh_token == token
    generate.assert_not_called()


@pytest.mark.parametrize("status", [200, 401, 403])
def test_station_convergence_preserves_outbound_credentials(guard, monkeypatch, status):
    from lan_mesh import auth, http_retry
    from lan_mesh.station_secretary import StationSecretaryMixin

    owner = SimpleNamespace(_mesh_auth_enabled=False, _mesh_token="old")
    http_retry.set_auth_token("old")
    response = Mock(status_code=status)
    response.json.return_value = {"mesh_token": "new"}
    monkeypatch.setattr(http_retry, "http_get", Mock(return_value=response))
    save = Mock(return_value=True)
    monkeypatch.setattr(auth, "save_mesh_token", save)
    StationSecretaryMixin._converge_mesh_token(owner, "peer", 8080)
    expected = "new" if status == 200 else "old"
    assert owner._mesh_token == http_retry.get_auth_token() == expected
    if status != 200:
        save.assert_not_called()


def test_federation_sends_mesh_with_local_auth_disabled(guard, monkeypatch):
    import requests
    from lan_mesh.station_scheduler import StationSchedulerMixin

    owner = SimpleNamespace(_mesh_auth_enabled=False, _mesh_token="test-mesh",
                            state=SimpleNamespace(api_port=8080, device_id="local"), db=Mock())
    response = Mock(status_code=401)
    get = Mock(return_value=response)
    monkeypatch.setattr(requests, "get", get)
    peer = SimpleNamespace(host="peer", port=8080, name="peer")
    assert StationSchedulerMixin._federation_sync_peer(owner, peer) == 0
    assert get.call_args.kwargs == {"headers": _headers("mesh"), "timeout": 10}
    owner.db.upsert_host.assert_not_called()


@pytest.mark.parametrize("explicit", ["", "report-token"])
def test_usage_report_falls_back_to_process_credentials(guard, monkeypatch, explicit):
    import requests
    from lan_mesh import http_retry
    from lan_mesh.resource_reporting_service import ResourceReportingService

    http_retry.set_auth_token("test-mesh")
    database = Mock()
    database.query_unreported_usage.return_value = [
        dict(id=1, usage_id="usage", model_id="model", input_tokens=1, output_tokens=1)]
    owner = SimpleNamespace(_secretary_url="http://peer", _db=database,
                            _ws_last_ok=0, _ws_token=explicit)
    service = ResourceReportingService.__new__(ResourceReportingService)
    service.owner = owner
    response = Mock()
    response.json.return_value = {"accepted_ids": ["usage"]}
    post = Mock(return_value=response)
    monkeypatch.setattr(requests, "post", post)
    assert service.report_once() == {"reported": 1, "duplicate": 0}
    assert post.call_args.kwargs["headers"] == {"Authorization": f"Bearer {explicit or 'test-mesh'}"}
    assert post.call_args.kwargs["timeout"] == 10
    database.mark_usage_reported.assert_called_once_with([1])
