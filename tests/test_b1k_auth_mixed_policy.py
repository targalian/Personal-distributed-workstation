"""B1k: mixed inbound policies and strict requests with normalized deployment keys."""

from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lan_mesh import auth, http_retry, station_routes_common as common


@pytest.fixture
def isolated_credentials(monkeypatch):
    monkeypatch.delenv("LAN_MESH_API_KEY", raising=False)
    monkeypatch.setattr(http_retry, "_auth_token", "")
    monkeypatch.setattr(common, "_API_KEY", "")
    monkeypatch.setattr(common, "_bootstrap_mode", "auto")
    monkeypatch.setattr(common, "_mesh_auth_enabled", False)
    monkeypatch.setattr(common, "_mesh_auth_token", "shared")
    monkeypatch.setattr(common, "_users_db", None)
    monkeypatch.setattr(common, "_users", {})
    monkeypatch.setattr(common, "_user_tokens", {})
    monkeypatch.setattr(common, "_rate_limiter", common._RateLimiter(1000))


@pytest.fixture
def client(isolated_credentials):
    app = FastAPI()
    app.middleware("http")(common.api_guard_middleware)

    async def endpoint():
        return {"ok": True}

    app.add_api_route("/api/hosts", endpoint, methods=["GET", "POST"])
    with TestClient(app) as test_client:
        yield test_client


def _controller(monkeypatch, tmp_path, token):
    from lan_mesh import station_controller as module
    from lan_mesh.config import AppConfig

    cfg = AppConfig()
    cfg.security.auth_enabled = False
    cfg.security.bootstrap_mode = "auto"
    database = Mock()
    database.list_users_db.return_value = []
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(module, "Database", Mock(return_value=database))
    for name in ("SharedFolderManager", "StationDirector", "SkillRegistry", "BotGateway"):
        monkeypatch.setattr(module, name, Mock())
    monkeypatch.setattr("lan_mesh.skill_market.SkillMarket", Mock())
    monkeypatch.setattr("lan_mesh.shadow_dev.ShadowDevManager", Mock())
    monkeypatch.setattr("lan_mesh.workstation_optimizer.WorkstationOptimizationManager", Mock())
    monkeypatch.setattr(module.StationController, "_load_bot_config", Mock())
    loader = Mock(return_value=token)
    monkeypatch.setattr(auth, "get_mesh_token", loader)
    controller = module.StationController(cfg)
    loader.assert_called_once_with(cfg)
    return controller


@pytest.mark.parametrize("token", ["shared", ""])
def test_controller_registers_loaded_token(isolated_credentials, monkeypatch, tmp_path, token):
    http_retry.set_auth_token("previous")
    controller = _controller(monkeypatch, tmp_path, token)
    assert controller._mesh_auth_enabled is False
    assert controller._mesh_token == token
    assert http_retry.get_auth_token() == token
    assert http_retry.auth_headers() == ({"Authorization": f"Bearer {token}"} if token else {})


@pytest.mark.parametrize("receiver_policy", ["multiuser", "mesh"])
@pytest.mark.parametrize("token", ["shared", ""])
def test_mixed_policy_internal_http(client, monkeypatch, tmp_path, receiver_policy, token):
    controller = _controller(monkeypatch, tmp_path, token)
    assert controller._mesh_auth_enabled is False
    if receiver_policy == "multiuser":
        common.configure_users([{"name": "boss", "role": "boss", "token": "personal"}])
        assert common._mesh_auth_enabled is False
    else:
        common.configure_mesh_auth(True, "shared")

    def send(method, url, **kwargs):
        kwargs.pop("timeout", None)
        return client.request(method, url, **kwargs)

    request = Mock(side_effect=send)
    monkeypatch.setattr(http_retry.requests, "request", request)
    assert client.get("/api/hosts").status_code == 401
    for invoke in (http_retry.http_post, http_retry.http_get):
        response = invoke("/api/hosts", retries=0)
        assert response.status_code == (200 if token else 401)
        headers = request.call_args.kwargs["headers"]
        assert headers == ({"Authorization": "Bearer shared"} if token else {})


@pytest.mark.parametrize("value,expected", [
    (None, ""), ("", ""), (" k ", "k"), ("\tk\n", "k"), ("   ", ""),
])
def test_normalized_environment(isolated_credentials, monkeypatch, value, expected):
    if value is not None:
        monkeypatch.setenv("LAN_MESH_API_KEY", value)
    assert common._normalized_api_key() == expected


@pytest.mark.parametrize("source", ["header", "query"])
@pytest.mark.parametrize("provided,status", [
    (" k ", 401), ("\tk\n", 401), ("   ", 401), ("", 401), ("k", 200),
])
def test_request_keys_remain_exact(client, monkeypatch, source, provided, status):
    monkeypatch.setattr(common, "_API_KEY", "k")
    kwargs = ({"headers": {"X-API-Key": provided}} if source == "header"
              else {"params": {"api_key": provided}})
    assert client.get("/api/hosts", **kwargs).status_code == status


@pytest.mark.parametrize("value", [None, "", "   "])
def test_empty_environment_disables_key_guard(client, monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("LAN_MESH_API_KEY", value)
    monkeypatch.setattr(common, "_API_KEY", common._normalized_api_key())
    assert common._API_KEY == ""
    assert http_retry.api_key_headers() == {}
    assert client.get("/api/hosts").status_code == 200


def test_padded_environment_matches_internal_headers(client, monkeypatch):
    monkeypatch.setenv("LAN_MESH_API_KEY", " k ")
    monkeypatch.setattr(common, "_API_KEY", common._normalized_api_key())
    assert common._API_KEY == "k"
    assert http_retry.api_key_headers() == {"X-API-Key": "k"}
    assert client.get("/api/hosts", headers=http_retry.auth_headers()).status_code == 200
    assert client.get("/api/hosts", params={"api_key": "k"}).status_code == 200
    assert client.get("/api/hosts").status_code == 401


@pytest.mark.parametrize("value,expected", [
    (None, ""), ("", ""), ("   ", ""), (" k ", "k"), ("\tk\n", "k"),
])
def test_import_initializes_normalized_key(isolated_credentials, monkeypatch, value, expected):
    import os
    import subprocess
    import sys

    if value is not None:
        monkeypatch.setenv("LAN_MESH_API_KEY", value)
    result = subprocess.run(
        [sys.executable, "-c", "from lan_mesh.station_routes_common import _API_KEY; "
         f"assert _API_KEY == {expected!r}"], env=os.environ.copy(), capture_output=True,
        text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
