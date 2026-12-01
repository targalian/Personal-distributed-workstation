"""Real uvicorn handshakes: pre-accept ASGI closes become HTTP 403 on the wire."""

import asyncio
import json
import socket
import threading
import time
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import uvicorn
import websockets
from fastapi import FastAPI

from lan_mesh import event_bus, runtime_trace
from lan_mesh import station_routes_common as common
from lan_mesh.station_api import create_station_router


@pytest.fixture
def transport_url(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setattr(common, "_bootstrap_mode", "strict")
    monkeypatch.setattr(common, "_mesh_auth_enabled", False)
    monkeypatch.setattr(common, "_mesh_auth_token", "transport-mesh")
    monkeypatch.setattr(common, "_users", {})
    monkeypatch.setattr(common, "_user_tokens", {})
    monkeypatch.setattr(event_bus, "_bus", event_bus.EventBus())
    monkeypatch.setattr(runtime_trace, "_db_ref", None)
    common.configure_users([
        {"name": "boss", "role": "boss", "token": "transport-boss"},
    ])
    controller = MagicMock()
    controller.db.list_hosts.return_value = []
    controller.state = SimpleNamespace(ws_clients=set(), p2p_messages={}, shared_folder=None)
    controller.secretary_active = True
    app = FastAPI()
    app.include_router(create_station_router(controller))

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started:
                assert thread.is_alive(), "uvicorn exited before startup"
                assert time.monotonic() < deadline, "uvicorn did not start within 5s"
                time.sleep(0.01)
            yield f"ws://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(10)
            assert not thread.is_alive(), "uvicorn did not stop within 10s"


async def _assert_handshake_403(url: str) -> None:
    # Exception names differ across websockets versions; check the HTTP result.
    with pytest.raises(Exception) as caught:
        async with websockets.connect(url, open_timeout=5, close_timeout=5):
            pass
    response = getattr(caught.value, "response", None)
    status_code = getattr(response, "status_code", None)
    if status_code is not None:
        assert status_code == 403
    else:
        assert "403" in str(caught.value)


def test_anonymous_dashboard_handshake_is_403(transport_url: str) -> None:
    asyncio.run(_assert_handshake_403(transport_url + "/ws"))


def test_user_subprotocol_dashboard_receives_hosts(transport_url: str) -> None:
    async def receive_hosts() -> None:
        async with websockets.connect(
            transport_url + "/ws",
            subprotocols=["lan-mesh", "token.transport-boss"],
            open_timeout=5,
            close_timeout=5,
        ) as ws:
            assert ws.subprotocol == "lan-mesh"
            frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
            assert frame == {"type": "hosts", "data": []}

    asyncio.run(receive_hosts())


def test_anonymous_worker_handshake_is_403(transport_url: str) -> None:
    asyncio.run(_assert_handshake_403(transport_url + "/ws/worker"))


def test_mesh_token_worker_connects_and_acknowledges(transport_url: str) -> None:
    async def receive_ack() -> None:
        async with websockets.connect(
            transport_url + "/ws/worker?token=transport-mesh",
            open_timeout=5,
            close_timeout=5,
        ) as ws:
            await ws.send(json.dumps({"type": "transport_probe", "data": {}}))
            frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
            assert frame == {"ok": True}

    asyncio.run(receive_ack())
