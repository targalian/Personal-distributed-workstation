"""Compatibility and event-loop isolation for remaining infrastructure HTTP adapters."""

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lan_mesh import auth, http_retry, station_routes_common as common
from lan_mesh.station_secretary import StationSecretaryMixin

from lan_mesh.station_routes_basic import build_basic_routes
from lan_mesh.station_routes_pm import build_pm_routes
from lan_mesh.station_routes_worker import build_worker_routes


def controller() -> SimpleNamespace:
    class Controller(SimpleNamespace):
        def __getattr__(self,name):return Mock()
    return Controller(db=Mock(),state=SimpleNamespace(ws_clients=set(),shared_folder=Mock()),
                      discovery=Mock(),station_director=Mock())


def test_infrastructure_api_contract_snapshot():
    app=FastAPI();ctl=controller()
    for builder in (build_basic_routes,build_pm_routes,build_worker_routes):app.include_router(builder(ctl))
    fixture=json.loads((Path(__file__).parent/'fixtures/infrastructure_api_contract.json').read_text(encoding='utf-8'))
    assert app.openapi()==fixture


def test_healing_io_does_not_block_status_queries():
    ctl=controller();entered,release=threading.Event(),threading.Event()
    def heal(action,category):
        entered.set();assert release.wait(3)
        return {'ok':True}
    ctl.run_heal_action=heal;ctl.get_auto_heal_status=lambda: {'running':True}
    app=FastAPI();app.include_router(build_basic_routes(ctl))
    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://station') as client:
            task=asyncio.create_task(client.post('/api/errors/heal',params={'action':'check'}))
            try:
                assert await asyncio.to_thread(entered.wait,2)
                response=await asyncio.wait_for(client.get('/api/errors/heal/status'),1)
                assert response.json()=={'running':True}
            finally:release.set()
            assert (await task).json()=={'ok':True}
    try:asyncio.run(exercise())
    finally:release.set()


def test_network_query_uses_discovery_replaced_after_route_assembly():
    from fastapi.testclient import TestClient
    ctl=controller()
    def discovery(port):
        return SimpleNamespace(network_status=lambda:SimpleNamespace(
            udp_port=port,api_port=8000,local_ips=[],broadcast_targets=[]))
    ctl.discovery=discovery(1111)
    app=FastAPI();app.include_router(build_basic_routes(ctl))
    ctl.discovery=discovery(2222)
    with TestClient(app) as client:
        assert client.get('/api/network').json()['udp_port']==2222


# P0-C1: bootstrap-token authentication and convergence.
@pytest.fixture
def bootstrap_client(monkeypatch):
    """隔离用户表、认证态与 token 存储，不读写真实用户文件。"""
    monkeypatch.setattr(common, "_users", {})
    monkeypatch.setattr(common, "_user_tokens", {})
    monkeypatch.setattr(common, "_mesh_auth_enabled", True)
    monkeypatch.setattr(common, "_mesh_auth_token", "mesh-test-secret")
    monkeypatch.setattr(common, "_rate_limiter", common._RateLimiter(1000))
    common.configure_users([
        {"name": role, "role": role, "token": f"{role}-test-secret"}
        for role in ("boss", "operator", "viewer")
    ])
    fallback = Mock(return_value="fallback-test-secret")
    monkeypatch.setattr(auth, "get_mesh_token", fallback)
    app = FastAPI()
    app.middleware("http")(common.api_guard_middleware)
    app.include_router(build_basic_routes(Mock()))
    with TestClient(app) as client:
        yield client, fallback


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("authorization", [
    None, "Bearer unknown-test-secret", "Bearer operator-test-secret",
    "Bearer viewer-test-secret", "Bearer ", "Basic boss-test-secret",
])
def test_bootstrap_rejects_non_boss(bootstrap_client, monkeypatch, enabled, authorization):
    client, fallback = bootstrap_client
    monkeypatch.setattr(common, "_mesh_auth_enabled", enabled)
    headers = {"Authorization": authorization} if authorization is not None else {}
    response = client.get("/api/station/bootstrap-token", headers=headers)
    assert response.status_code == 401
    assert response.json() == {"detail": "需要 mesh token 或 boss 身份"}
    fallback.assert_not_called()


@pytest.mark.parametrize("token", ["mesh-test-secret", "boss-test-secret"])
def test_bootstrap_boss_receives_current_mesh_token(bootstrap_client, token):
    client, fallback = bootstrap_client
    response = client.get("/api/station/bootstrap-token", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert response.json() == {"mesh_token": "mesh-test-secret"}
    fallback.assert_not_called()


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("memory_token", ["mesh-test-secret", ""])
def test_bootstrap_no_users_preserves_anonymous_compatibility(
    bootstrap_client, monkeypatch, enabled, memory_token,
):
    client, fallback = bootstrap_client
    common.configure_users([])
    monkeypatch.setattr(common, "_mesh_auth_enabled", enabled)
    monkeypatch.setattr(common, "_mesh_auth_token", memory_token)
    response = client.get("/api/station/bootstrap-token")
    assert response.status_code == 200
    assert response.json() == {"mesh_token": memory_token or "fallback-test-secret"}
    assert fallback.call_count == (0 if memory_token else 1)


@pytest.mark.parametrize("status", [401, 403])
def test_converge_rejected_keeps_local_token(monkeypatch, status):
    response = Mock(status_code=status)
    response.json.return_value = {"mesh_token": "must-not-be-saved"}
    get = Mock(return_value=response)
    save, set_token, warning = Mock(), Mock(), Mock()
    monkeypatch.setattr(http_retry, "http_get", get)
    monkeypatch.setattr(http_retry, "set_auth_token", set_token)
    monkeypatch.setattr(auth, "save_mesh_token", save)
    monkeypatch.setattr("lan_mesh.station_secretary.logger.warning", warning)
    controller = SimpleNamespace(_mesh_token="local-test-secret", _mesh_auth_enabled=True)
    StationSecretaryMixin._converge_mesh_token(controller, "192.0.2.1", 8080)
    get.assert_called_once_with("http://192.0.2.1:8080/api/station/bootstrap-token", timeout=10)
    response.json.assert_not_called()
    save.assert_not_called()
    set_token.assert_not_called()
    assert controller._mesh_token == "local-test-secret"
    warning.assert_called_once()
    assert "人工同步" in warning.call_args.args[0]
    assert "local-test-secret" not in str(warning.call_args)


def test_converge_success_still_saves_mesh_token(monkeypatch):
    response = Mock(status_code=200)
    response.json.return_value = {"mesh_token": "new-test-secret"}
    save, set_token = Mock(return_value=True), Mock()
    monkeypatch.setattr(http_retry, "http_get", Mock(return_value=response))
    monkeypatch.setattr(http_retry, "set_auth_token", set_token)
    monkeypatch.setattr(auth, "save_mesh_token", save)
    controller = SimpleNamespace(_mesh_token="local-test-secret", _mesh_auth_enabled=True)
    StationSecretaryMixin._converge_mesh_token(controller, "192.0.2.1", 8080)
    save.assert_called_once_with("new-test-secret")
    set_token.assert_called_once_with("new-test-secret")
    assert controller._mesh_token == "new-test-secret"
