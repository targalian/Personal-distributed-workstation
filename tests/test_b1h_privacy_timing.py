"""B1h: hide anonymous user lists and compare API keys with compare_digest."""

from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lan_mesh import station_routes_common as common
from lan_mesh.station_api import create_station_router


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(common, "_bootstrap_mode", "strict")
    monkeypatch.setattr(common, "_mesh_auth_enabled", False)
    monkeypatch.setattr(common, "_mesh_auth_token", "test-mesh")
    monkeypatch.setattr(common, "_users_db", None)
    monkeypatch.setattr(common, "_users", {})
    monkeypatch.setattr(common, "_user_tokens", {})
    monkeypatch.setattr(common, "_API_KEY", "")
    monkeypatch.setattr(common, "_rate_limiter", common._RateLimiter(1000))
    controller = MagicMock()
    controller.db.list_hosts.return_value = []
    controller.secretary_active = True
    app = FastAPI()
    app.middleware("http")(common.api_guard_middleware)
    app.include_router(create_station_router(controller))
    with TestClient(app) as test_client:
        yield test_client


@pytest.mark.parametrize("auth_enabled", [False, True])
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer invalid"}])
def test_strict_anonymous_users_hidden_boss_users_visible(client, monkeypatch, auth_enabled, headers):
    monkeypatch.setattr(common, "_mesh_auth_enabled", auth_enabled)
    common.configure_users([
        {"name": "Boss", "role": "boss", "token": "test-boss"},
        {"name": "Reader", "role": "viewer", "token": "test-viewer"},
    ])
    response = client.get("/api/station/auth-token", headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert data["users"] == []
    assert data["role"] == ""
    assert data["mesh_token"] == ""
    assert data["auth_required"] is True

    response = client.get("/api/station/auth-token", headers={"Authorization": "Bearer test-boss"})
    assert response.status_code == 200
    data = response.json()
    assert data["role"] == "boss"
    assert data["users"] == [
        {"name": "Boss", "role": "boss"},
        {"name": "Reader", "role": "viewer"},
    ]


@pytest.mark.parametrize("auth_enabled", [False, True])
def test_strict_without_users_keeps_anonymous_auth_redacted(client, monkeypatch, auth_enabled):
    monkeypatch.setattr(common, "_mesh_auth_enabled", auth_enabled)
    common.configure_users([])
    response = client.get("/api/station/auth-token")
    assert response.status_code == 200
    data = response.json()
    assert data["users"] == []
    assert data["role"] == ""
    assert data["mesh_token"] == ""
    assert data["auth_required"] is True


@pytest.mark.parametrize("headers,params,provided,status", [
    ({}, {}, "", 401),
    ({"X-API-Key": "wrong"}, {}, "wrong", 401),
    ({"X-API-Key": "k"}, {}, "k", 200),
    ({}, {"api_key": "k"}, "k", 200),
    ({"X-API-Key": "wrong"}, {"api_key": "k"}, "wrong", 401),
])
def test_api_key_guard_uses_compare_digest(client, monkeypatch, headers, params, provided, status):
    monkeypatch.setattr(common, "_bootstrap_mode", "auto")
    monkeypatch.setattr(common, "_API_KEY", "k")
    compare = MagicMock(wraps=common.hmac.compare_digest)
    monkeypatch.setattr(common.hmac, "compare_digest", compare)

    response = client.get("/api/hosts", headers=headers, params=params)

    assert response.status_code == status
    if provided:
        compare.assert_called_once_with(provided.encode("utf-8"), b"k")
        assert all(isinstance(value, bytes) for value in compare.call_args.args)
    else:
        compare.assert_not_called()
