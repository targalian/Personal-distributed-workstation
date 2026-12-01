"""B1g: strict/users identity requirements cover both WebSocket surfaces.
4401/4003 are in-process ASGI semantics; real transport: test_ws_transport_auth.py."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from lan_mesh import event_bus
from lan_mesh import station_routes_common as common
from lan_mesh.station_api import create_station_router


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(common, "_bootstrap_mode", "strict")
    monkeypatch.setattr(common, "_mesh_auth_enabled", False)
    monkeypatch.setattr(common, "_mesh_auth_token", "")
    monkeypatch.setattr(common, "_users", {})
    monkeypatch.setattr(common, "_user_tokens", {})
    monkeypatch.setattr(event_bus, "_bus", event_bus.EventBus())
    controller = MagicMock()
    controller.db.list_hosts.return_value = []
    controller.state = SimpleNamespace(ws_clients=set(), p2p_messages={}, shared_folder=None)
    controller.secretary_active = True
    app = FastAPI()
    app.include_router(create_station_router(controller))
    with TestClient(app) as test_client:
        yield test_client


def rejected(client, path, code, **kwargs):
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(path, **kwargs):
            pass
    assert exc.value.code == code


def worker_ack(client, path):
    with client.websocket_connect(path) as ws:
        ws.send_json({"type": "b1g_probe", "data": {"probe": True}})
        assert ws.receive_json() == {"ok": True}


def test_strict_anonymous_dashboard_rejected(client):
    rejected(client, "/ws", 4401)


def test_strict_anonymous_worker_rejected(client):
    rejected(client, "/ws/worker", 4003)


def test_rejected_worker_cannot_publish(client):
    bus = event_bus.get_event_bus()
    before = bus.recent(100)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws/worker") as ws:
            ws.send_json({"type": "b1g_unauthorized", "data": {"probe": True}})
            ws.receive_json()
    assert exc.value.code == 4003
    assert bus.recent(100) == before


@pytest.mark.parametrize("credentials", [
    {"headers": {"Authorization": "Bearer secret-tk"}},
    {"subprotocols": ["lan-mesh", "token.secret-tk"]},
])
def test_strict_node_token_with_auth_off(client, monkeypatch, credentials):
    monkeypatch.setattr(common, "_mesh_auth_token", "secret-tk")
    with client.websocket_connect("/ws", **credentials) as ws:
        assert ws.receive_json() == {"type": "hosts", "data": []}
        if "subprotocols" in credentials:
            assert ws.accepted_subprotocol == "lan-mesh"
    worker_ack(client, "/ws/worker?token=secret-tk")


def test_strict_user_token_dashboard_only(client):
    common.configure_users([{"name": "boss", "role": "boss", "token": "qa-boss"}])
    with client.websocket_connect("/ws", subprotocols=["lan-mesh", "token.qa-boss"]) as ws:
        assert ws.receive_json()["type"] == "hosts"
    rejected(client, "/ws", 4401, subprotocols=["lan-mesh", "token.invalid"])
    rejected(client, "/ws/worker?token=qa-boss", 4003)


def test_auto_without_users_remains_anonymous(client, monkeypatch):
    monkeypatch.setattr(common, "_bootstrap_mode", "auto")
    with client.websocket_connect("/ws") as ws:
        assert ws.receive_json()["type"] == "hosts"
    worker_ack(client, "/ws/worker")


def test_users_require_identity_with_auth_off(client, monkeypatch):
    monkeypatch.setattr(common, "_bootstrap_mode", "auto")
    common.configure_users([{"name": "boss", "role": "boss", "token": "qa-boss"}])
    rejected(client, "/ws", 4401)
    rejected(client, "/ws/worker", 4003)


@pytest.mark.parametrize("mode,users,enabled,required", [
    ("strict", False, False, True),
    ("auto", False, False, False),
    ("auto", True, False, True),
    ("auto", False, True, True),
])
def test_auth_token_requirement_is_additive(client, monkeypatch, mode, users, enabled, required):
    monkeypatch.setattr(common, "_bootstrap_mode", mode)
    monkeypatch.setattr(common, "_mesh_auth_enabled", enabled)
    if users:
        common.configure_users([{"name": "boss", "role": "boss", "token": "qa-boss"}])
    response = client.get("/api/station/auth-token")
    assert response.status_code == 200
    data = response.json()
    assert data["auth_enabled"] is enabled
    assert data["auth_required"] is required
    assert data["mesh_token"] == ""
    assert data["role"] == ("" if mode == "strict" or users else "boss")
