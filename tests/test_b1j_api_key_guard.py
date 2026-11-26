"""B1j: UTF-8 API Key validation and internal request credential propagation."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from lan_mesh import auth, http_retry, station_routes_common as common
from lan_mesh.worker import WorkerAgent


@pytest.fixture
def credentials(monkeypatch, tmp_path):
    monkeypatch.delenv("LAN_MESH_API_KEY", raising=False)
    monkeypatch.delenv("LAN_MESH_TOKEN", raising=False)
    monkeypatch.setattr(http_retry, "_auth_token", "")
    monkeypatch.setattr(auth, "_TOKEN_FILE", tmp_path / "missing-token")
    monkeypatch.setattr(common, "_API_KEY", "k")
    monkeypatch.setattr(common, "_bootstrap_mode", "auto")
    monkeypatch.setattr(common, "_mesh_auth_enabled", False)
    monkeypatch.setattr(common, "_mesh_auth_token", "test-mesh")
    monkeypatch.setattr(common, "_users_db", None)
    monkeypatch.setattr(common, "_users", {})
    monkeypatch.setattr(common, "_user_tokens", {})
    monkeypatch.setattr(common, "_rate_limiter", common._RateLimiter(1000))


@pytest.fixture
def client(credentials):
    app = FastAPI()
    app.middleware("http")(common.api_guard_middleware)

    async def endpoint():
        return {"ok": True}

    for path in ("/api/hosts", "/api/register", "/api/heartbeat",
                 "/api/secrets/fetch", "/api/version/upgrade-notice"):
        app.add_api_route(path, endpoint, methods=["GET", "POST"])
    with TestClient(app) as test_client:
        yield test_client


@pytest.mark.parametrize("headers,params,status", [
    ({}, {"api_key": "错误"}, 401),
    ({}, {"api_key": ""}, 401),
    ({"X-API-Key": ""}, {}, 401),
    ({}, {}, 401),
    ({"X-API-Key": "wrong"}, {}, 401),
    ({"X-API-Key": "k"}, {}, 200),
    ({}, {"api_key": "k"}, 200),
    ({"X-API-Key": "wrong"}, {"api_key": "k"}, 401),
    ({"X-API-Key": ""}, {"api_key": "k"}, 200),
])
def test_guard_key_inputs(client, headers, params, status):
    assert client.get("/api/hosts", headers=headers, params=params).status_code == status


@pytest.mark.parametrize("provided,expected,status", [
    ("é", "k", 401), ("é", "é", 200), ("", "é", 401),
])
def test_non_ascii_raw_header(credentials, monkeypatch, provided, expected, status):
    # ASGI headers use Latin-1; httpx rejects non-ASCII header strings client-side.
    monkeypatch.setattr(common, "_API_KEY", expected)
    request = Request({"type": "http", "method": "GET", "path": "/api/hosts",
                       "query_string": b"", "headers": [(b"x-api-key", provided.encode("latin-1"))]})
    from starlette.responses import JSONResponse

    async def next_handler(request):
        return JSONResponse({"ok": True})

    response = asyncio.run(common.api_guard_middleware(request, next_handler))
    assert response.status_code == status


@pytest.mark.parametrize("key", [None, "", "   ", " k "])
@pytest.mark.parametrize("token", ["", "test-mesh"])
def test_http_headers(credentials, monkeypatch, key, token):
    if key is not None:
        monkeypatch.setenv("LAN_MESH_API_KEY", key)
    http_retry.set_auth_token(token)
    expected = {"X-API-Key": "k"} if key and key.strip() else {}
    assert http_retry.api_key_headers() == expected
    if token:
        expected["Authorization"] = f"Bearer {token}"
    assert http_retry.auth_headers() == expected
    assert http_retry._merge_auth_headers({}) == expected


def test_explicit_headers_win_without_mutation(credentials, monkeypatch):
    monkeypatch.setenv("LAN_MESH_API_KEY", "k")
    http_retry.set_auth_token("test-mesh")
    headers = {"X-API-Key": "caller-key", "Authorization": "Bearer caller"}
    before = dict(headers)
    assert http_retry._merge_auth_headers({"headers": headers}) == before
    assert headers == before
    assert http_retry._merge_auth_headers({"headers": {"X-API-Key": ""}})["X-API-Key"] == ""


@pytest.mark.parametrize("source", ["none", "process", "state", "config", "env", "file"])
@pytest.mark.parametrize("key", ["", "k"])
def test_worker_headers(credentials, monkeypatch, source, key):
    monkeypatch.setenv("LAN_MESH_API_KEY", key)
    worker = WorkerAgent.__new__(WorkerAgent)
    worker.state = SimpleNamespace(mesh_token="test-mesh" if source == "state" else "")
    worker.cfg = SimpleNamespace(security=SimpleNamespace(
        mesh_token="test-mesh" if source == "config" else ""))
    token = "test-mesh"
    if source == "process":
        http_retry.set_auth_token(token)
    elif source == "env":
        monkeypatch.setenv("LAN_MESH_TOKEN", token)
    elif source == "file":
        token = "stored-mesh-" + "x" * 32
        auth._TOKEN_FILE.write_text(token, encoding="utf-8")
    expected = {"X-API-Key": key} if key else {}
    if source != "none":
        expected["Authorization"] = f"Bearer {token}"
    assert worker._secretary_auth_headers() == expected
    assert worker.state.mesh_token == (token if source != "none" else "")
    assert auth._TOKEN_FILE.exists() == (source == "file")


@pytest.mark.parametrize("mode", ["strict", "multiuser"])
def test_internal_requests_pass_both_guards(client, monkeypatch, mode):
    monkeypatch.setenv("LAN_MESH_API_KEY", "k")
    if mode == "strict":
        monkeypatch.setattr(common, "_bootstrap_mode", "strict")
    else:
        common.configure_users([{"name": "Boss", "role": "boss", "token": "test-boss"}])
    http_retry.set_auth_token("test-mesh")
    def send(method, url, **kwargs):
        kwargs.pop("timeout", None)
        return client.request(method, url, **kwargs)

    post = Mock(side_effect=send)
    monkeypatch.setattr(http_retry.requests, "request", post)
    for path in ("/api/register", "/api/heartbeat", "/api/secrets/fetch",
                 "/api/version/upgrade-notice"):
        assert client.post(path, headers={"Authorization": "Bearer test-mesh"}).status_code == 401
        assert http_retry.http_post(path, retries=0).status_code == 200


def test_rejections_do_not_log_keys(client, monkeypatch, caplog):
    configured = "configured-secret-marker"
    rejected = "rejected-secret-marker"
    monkeypatch.setattr(common, "_API_KEY", configured)
    with caplog.at_level(logging.DEBUG):
        assert client.get("/api/hosts", headers={"X-API-Key": rejected}).status_code == 401
        assert client.get("/api/hosts", headers={"X-API-Key": configured}).status_code == 200
        assert client.get("/api/hosts").status_code == 401
    assert configured not in caplog.text
    assert rejected not in caplog.text
