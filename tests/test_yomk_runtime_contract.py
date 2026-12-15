"""Contracts for the embedded YomkServerPy runtime and topology adapters."""

from collections.abc import Iterator

import pytest

from lan_mesh._vendor.yomk import ctx, event_loop, fn_pool, log, server, srv_info
from lan_mesh._vendor.yomk.msgs import YomkMsg
from lan_mesh._vendor.yomk.msgs.ctx import ContextOpts
from lan_mesh._vendor.yomk.msgs.event_loop import EventLoopOpts
from lan_mesh._vendor.yomk.msgs.fn_pool import FunctionOpts
from lan_mesh._vendor.yomk.msgs.server import ResStatus, Response
from lan_mesh._vendor.yomk.server import YomkServer, YomkService
from lan_mesh._vendor.yomk_graph import PythonObserver
from lan_mesh.service_runtime import ServiceCall, ServiceRuntime
from lan_mesh.yomk_graph import RuntimeGraph


@pytest.fixture
def runtime() -> Iterator[ServiceRuntime]:
    instance = ServiceRuntime()
    try:
        echo = YomkService(instance.server)
        echo.set_name("/Echo")
        instance.register(echo, {"echo": lambda *, value: value})
        yield instance
    finally:
        instance.close()


def test_domain_versions() -> None:
    for domain in (server, ctx, event_loop, fn_pool, log, srv_info):
        assert domain.__version__ == "2.6.16", domain.__name__


def test_service_call_metadata(runtime: ServiceRuntime) -> None:
    assert issubclass(ServiceCall, YomkMsg)
    assert "ServiceCall" in ServiceCall.TYPE_NAME
    info = runtime.server.service_func_infos("/Echo")["/echo"]
    assert info.msg_name == ServiceCall.TYPE_NAME
    assert runtime.request_sync("/Echo/echo", value=17) == 17


def test_service_call_clone() -> None:
    call = ServiceCall({"value": [1]})
    cloned = call.clone()
    assert isinstance(cloned, ServiceCall)
    assert cloned == call and cloned is not call
    cloned.arguments["value"].append(2)
    assert call.arguments == {"value": [1]}


def test_server_lifecycle() -> None:
    instance = YomkServer.create(async_thread_count=2)
    try:
        instance.start_service(["/YomkContext", "/YomkServerInfo"])
        echo = YomkService(instance)
        echo.set_name("/Echo")
        assert instance.add_service(echo) == 0
        echo.install_func("/echo", ServiceRuntime._wrap(lambda value: value),
                          ServiceCall.TYPE_NAME, "Echo")
        response = instance.request("/Echo/echo", ServiceCall({"value": 7}))
        assert isinstance(response, Response)
        assert response.status == ResStatus.Succeeded
        assert response.data == 7
    finally:
        instance.shutdown()
    instance.shutdown()
    assert instance.shutdown_done


def test_invalid_payload_and_missing_function(runtime: ServiceRuntime) -> None:
    request = runtime.server.request
    assert request("/Echo/echo", {"value": 1}).status == ResStatus.Invalid
    assert request("/Echo/missing", ServiceCall()).status == ResStatus.Failed


def test_describe(runtime: ServiceRuntime) -> None:
    services = runtime.describe()
    assert isinstance(services, list)
    assert {"service": "/Echo", "operations": ["/echo"]} in services


def test_observer_snapshot_and_shutdown(runtime: ServiceRuntime) -> None:
    with PythonObserver(runtime.server, capture=False) as observer:
        snapshot = observer.snapshot()
        assert snapshot["version"] == "2.6.16"
        assert any(item["name"] == "/Echo" for item in snapshot["services"])
        assert set(snapshot["resources"]) == {"/YomkContext"}
        assert isinstance(snapshot["resources"]["/YomkContext"], list)
        for service in ("/YomkEventLoop", "/YomkFunctionPool"):
            assert service + " 的资源元信息暂不可用；服务清单仍可查看。" in snapshot["warnings"]
        runtime.close()
        with pytest.raises(RuntimeError):
            observer.snapshot()


def test_observer_resource_metadata() -> None:
    instance = YomkServer.create(async_thread_count=2)
    try:
        instance.start_service(["/YomkServerInfo", "/YomkContext", "/YomkEventLoop", "/YomkFunctionPool"])
        message = ServiceCall.TYPE_NAME
        entry = ContextOpts("job", ServiceCall({"value": "private"}))
        loop = EventLoopOpts("jobs", lambda call: call, message)
        func = FunctionOpts("echo", lambda call: call, message, "Echo")
        assert instance.request("/YomkContext/create", entry).status == ResStatus.Succeeded
        assert instance.request("/YomkEventLoop/start", loop).status == ResStatus.Succeeded
        assert instance.request("/YomkFunctionPool/install", func).status == ResStatus.Succeeded
        with PythonObserver(instance) as observer:
            snapshot = observer.snapshot()
        assert snapshot["edges"] == []
        assert snapshot["resources"] == {
            "/YomkContext": [{"group": "main", "keys": [
                {"name": "job", "message": message, "monitors": 0,
                 "async_monitors": 0, "checker_on": False},
            ]}],
            "/YomkEventLoop": [{"name": "jobs", "running": True, "pending": 0,
                                "message": message, "has_default_func": True}],
            "/YomkFunctionPool": [{"name": "echo", "message": message, "description": "Echo"}],
        }
    finally:
        instance.shutdown()


def test_observer_continues_after_missing_event_loop() -> None:
    instance = YomkServer.create(async_thread_count=2)
    try:
        instance.start_service(["/YomkServerInfo", "/YomkContext", "/YomkFunctionPool"])
        with PythonObserver(instance) as observer:
            snapshot = observer.snapshot()
        assert set(snapshot["resources"]) == {"/YomkContext", "/YomkFunctionPool"}
        assert snapshot["resources"]["/YomkFunctionPool"] == []
        assert "/YomkEventLoop 的资源元信息暂不可用；服务清单仍可查看。" in snapshot["warnings"]
    finally:
        instance.shutdown()


def test_observer_capture(runtime: ServiceRuntime) -> None:
    with PythonObserver(runtime.server) as observer:
        assert runtime.request_sync("/Echo/echo", value=1) == 1
        runtime.server.request("/Echo/echo", msg={})
        edges = observer.snapshot()["edges"]
        assert len(edges) == 1
        assert edges[0]["errors"] == 1


def test_refresh_clears_stale_services(runtime: ServiceRuntime) -> None:
    graph = RuntimeGraph()
    graph.refresh(runtime.server)
    assert graph.snapshot()["services"]
    runtime.close()
    graph.refresh(runtime.server)
    assert graph.snapshot()["services"] == []
