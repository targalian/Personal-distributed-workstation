"""B5 non-tool enforcement, boss responses, pending events and dry-run parity."""

import builtins
import hashlib
import json
import subprocess
import statistics
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lan_mesh import approval, database, event_bus, schema_upgrade, station_routes_common
from lan_mesh.agent_runtime import AgentRuntime
from lan_mesh.component_service import get_service_runtime
from lan_mesh.config import AppConfig, ApprovalConfig
from lan_mesh.runtime_skill_service import RuntimeSkillService
from lan_mesh.tool_registry import ToolRegistry
from lan_mesh.worker import WorkerAgent


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.delenv('LAN_MESH_APPROVAL_MODE', raising=False)
    monkeypatch.delenv('LAN_MESH_APPROVAL_DRY_RUN', raising=False)
    monkeypatch.setattr(approval, '_startup_config', None)
    monkeypatch.setattr(approval, '_worker_default', False)
    monkeypatch.setattr(approval, '_fallback_config', lambda: {})
    monkeypatch.setattr(approval, '_pending', {})
    monkeypatch.setattr(database.Database, 'backup', lambda self: '')
    monkeypatch.setattr(schema_upgrade, 'backup_root', lambda: tmp_path / 'snapshots')
    monkeypatch.setattr(event_bus, '_bus', event_bus.EventBus())
    monkeypatch.setattr(station_routes_common, '_users', {})
    monkeypatch.setattr(station_routes_common, '_user_tokens', {})
    monkeypatch.setattr(station_routes_common, '_mesh_auth_token', '')
    station_routes_common.configure_users([
        {'name': role, 'role': role, 'token': role + '-test'}
        for role in ('boss', 'operator', 'viewer')])


@pytest.fixture
def context(tmp_path):
    db = database.Database(str(tmp_path / 'approval.db'))
    yield {'db': db, 'task_id': 'task', 'subtask_id': 'sub',
           'config': {'security': {'approval': {'mode': 'never', 'dry_run': False}}}}
    db._get_conn().close()


def audit(context):
    return context['db']._get_conn().execute(
        'SELECT * FROM approval_audit ORDER BY id').fetchall()


def service(context, tmp_path):
    return RuntimeSkillService(None, SimpleNamespace(
        shared_folder=str(tmp_path), approval_context=context))


@pytest.mark.parametrize('skill', ['shell_exec', 'file_ops'])
def test_denied_skill_cannot_reach_execution(context, tmp_path, monkeypatch, skill):
    handler = service(context, tmp_path)
    execution = Mock(side_effect=AssertionError('must not execute'))
    if skill == 'shell_exec':
        monkeypatch.setattr(subprocess, 'run', execution)
        params = {'command': 'echo forbidden'}
    else:
        monkeypatch.setattr(builtins, 'open', execution)
        params = {'action': 'write', 'path': str(tmp_path / 'forbidden'), 'content': 'x'}
    result = getattr(handler, '_handle_' + skill)(params)
    assert result == {'error': '审批拒绝', 'status': 'failed',
                      'decision': 'never', 'reason': 'policy_never'}
    execution.assert_not_called()
    assert not (tmp_path / 'forbidden').exists()


@pytest.mark.parametrize('action,operation', [('read', 'open'), ('write', 'open'),
                                            ('list', 'listdir'), ('delete', 'remove')])
def test_every_file_action_denied(context, tmp_path, monkeypatch, action, operation):
    target = tmp_path / 'target'
    target.write_text('original', encoding='utf-8')
    execution = Mock(side_effect=AssertionError('must not execute'))
    monkeypatch.setattr(builtins if operation == 'open' else __import__('os'),
                        operation, execution)
    result = service(context, tmp_path)._handle_file_ops(
        {'action': action, 'path': str(target), 'content': 'changed'})
    assert result['decision'] == 'never'
    execution.assert_not_called()


@pytest.mark.parametrize('skill', ['shell_exec', 'file_ops', 'tool'])
def test_default_dry_run_executes_once_and_audits(context, tmp_path, monkeypatch, skill):
    context['config']['security']['approval'].pop('dry_run')
    handler = service(context, tmp_path)
    expected = {'stdout': 'normal', 'stderr': '', 'returncode': 0}
    execution = Mock(return_value=SimpleNamespace(**expected))
    if skill == 'shell_exec':
        monkeypatch.setattr(subprocess, 'run', execution)
        result = handler._handle_shell_exec({'command': 'echo normal'})
        assert result == expected
    elif skill == 'file_ops':
        target = tmp_path / 'out.txt'
        original_open = builtins.open
        execution = Mock(wraps=original_open)
        monkeypatch.setattr(builtins, 'open', execution)
        result = handler._handle_file_ops({'action': 'write', 'path': str(target),
                                           'content': 'normal'})
        assert result == {'path': str(target), 'written': 6}
    else:
        registry = ToolRegistry(context)
        execution = Mock(return_value=expected)
        registry._tools['probe'] = {'handler': execution}
        try:
            result = registry.call_tool('probe', {})
            assert result['result'] == expected and result['isError'] is False
        finally:
            get_service_runtime(registry).close()
    assert execution.call_count == 1
    rows = audit(context)
    assert len(rows) == 1
    assert (rows[0]['decision'], rows[0]['reason']) == ('would_be_denied', 'policy_never')


def client():
    app = FastAPI()
    app.include_router(approval.build_approval_routes())
    return TestClient(app)


@pytest.mark.parametrize('role', ['viewer', 'operator', 'anonymous'])
def test_response_requires_boss_even_without_middleware(role):
    headers = {} if role == 'anonymous' else {'Authorization': 'Bearer ' + role + '-test'}
    with client() as http:
        assert http.post('/api/approvals/unknown', json={'decision': 'allow'},
                         headers=headers).status_code == 403


def test_boss_unknown_and_invalid_body():
    with client() as http:
        headers = {'Authorization': 'Bearer boss-test'}
        assert http.post('/api/approvals/unknown', json={'decision': 'allow'},
                         headers=headers).status_code == 404
        assert http.post('/api/approvals/unknown', json={'decision': 'always'},
                         headers=headers).status_code == 422


@pytest.mark.parametrize('decision', ['allow', 'deny'])
def test_pending_boss_response_and_events(context, monkeypatch, decision):
    context['config']['security']['approval'].update(mode='ask', timeout_s=2)
    requested = threading.Event()
    publish = approval.publish_event

    def observe(kind, data):
        publish(kind, data)
        if kind == 'approval_requested':
            requested.set()

    monkeypatch.setattr(approval, 'publish_event', observe)
    handler = Mock(return_value={'ok': True})

    def execute():
        verdict = approval.guard('probe', {'secret': 'private'}, context)
        if verdict['allowed']:
            handler()
        return verdict

    with client() as http, ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(execute)
        assert requested.wait(1)
        event = event_bus.recent_events()[-1]
        pending_id = event['data']['id']
        assert event['type'] == 'approval_requested'
        assert event['data']['tool'] == 'probe' and event['data']['task_id'] == 'task'
        pending = approval._pending[pending_id]
        assert pending['created_at'] > 0 and pending['subtask_id'] == 'sub'
        assert pending['params_digest'] == hashlib.sha256(
            json.dumps({'secret': 'private'}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        assert 'private' not in str(pending) and 'private' not in str(event)
        assert http.post('/api/approvals/' + pending_id, json={'decision': 'allow'},
                         headers={'Authorization': 'Bearer viewer-test'}).status_code == 403
        assert http.post('/api/approvals/' + pending_id, json={'decision': decision},
                         headers={'Authorization': 'Bearer boss-test'}).status_code == 200
        verdict = result.result(timeout=1)
        assert verdict['allowed'] == (decision == 'allow')
        assert handler.call_count == (1 if decision == 'allow' else 0)
        assert http.post('/api/approvals/' + pending_id, json={'decision': 'allow'},
                         headers={'Authorization': 'Bearer boss-test'}).status_code == 404
    assert not approval._pending
    assert event_bus.recent_events()[-1]['type'] == 'approval_resolved'
    assert event_bus.recent_events()[-1]['data']['decision'] == decision
    assert audit(context)[-1]['decision'] == decision


def test_timeout_no_ui_denies_and_late_reply_is_404(context):
    context['config']['security']['approval'].update(mode='ask', timeout_s=0.02)
    start = time.perf_counter()
    result = approval.guard('probe', {}, context)
    elapsed = time.perf_counter() - start
    assert result == dict(allowed=False, decision='unavailable', reason='timeout')
    assert 0.015 <= elapsed < 1
    events = event_bus.recent_events()
    assert [e['type'] for e in events] == ['approval_requested', 'approval_resolved']
    assert not event_bus.get_event_bus().has_sink
    assert not approval._pending
    with client() as http:
        assert http.post('/api/approvals/' + events[0]['data']['id'],
                         json={'decision': 'allow'},
                         headers={'Authorization': 'Bearer boss-test'}).status_code == 404
    assert audit(context)[-1]['reason'] == 'timeout'


def test_dry_run_ask_never_waits_for_default_timeout(context):
    context['config']['security']['approval'] = {'mode': 'ask'}
    start = time.perf_counter()
    verdict = approval.guard('probe', {}, context)
    assert time.perf_counter() - start < 0.5
    assert verdict == dict(allowed=True, decision='would_be_denied', reason='no_responder')
    assert audit(context)[-1]['decision'] == 'would_be_denied'
    assert not approval._pending
    assert [e['type'] for e in event_bus.recent_events()] == [
        'approval_requested', 'approval_resolved']


def test_dry_run_env_override(context, monkeypatch):
    monkeypatch.setenv('LAN_MESH_APPROVAL_DRY_RUN', '1')
    assert approval.guard('probe', {}, context)['allowed'] is True
    context['config']['security']['approval']['dry_run'] = True
    monkeypatch.setenv('LAN_MESH_APPROVAL_DRY_RUN', '0')
    assert approval.guard('probe', {}, context)['allowed'] is False
    assert [r['decision'] for r in audit(context)] == ['would_be_denied', 'never']


@pytest.mark.parametrize('reply,reason,decision', [
    (True, 'approved_once', 'allow'),
    (False, 'responder_denied', 'would_be_denied'),
    (None, 'invalid_or_failed_responder', 'would_be_denied'),
])
def test_dry_run_preserves_real_responder_decision(context, reply, reason, decision):
    context['config']['security']['approval'].update(mode='ask', dry_run=True)
    responder = Mock(return_value=reply)
    context['responder'] = responder
    verdict = approval.guard('probe', {}, context)
    assert verdict == dict(allowed=True, decision=decision, reason=reason)
    responder.assert_called_once()
    assert (audit(context)[-1]['decision'], audit(context)[-1]['reason']) == (decision, reason)


def test_dry_run_preserves_responder_exception_reason(context):
    context['config']['security']['approval'].update(mode='ask', dry_run=True)
    context['responder'] = Mock(side_effect=RuntimeError('private'))
    verdict = approval.guard('probe', {}, context)
    assert verdict == dict(allowed=True, decision='would_be_denied',
                          reason='invalid_or_failed_responder')
    assert audit(context)[-1]['reason'] == 'invalid_or_failed_responder'


def test_dry_run_preserves_responder_timeout_reason(context):
    release = threading.Event()
    context['config']['security']['approval'].update(mode='ask', dry_run=True, timeout_s=0.01)
    context['responder'] = lambda request: release.wait(1)
    try:
        verdict = approval.guard('probe', {}, context)
        assert verdict == dict(allowed=True, decision='would_be_denied', reason='timeout')
        assert audit(context)[-1]['reason'] == 'timeout'
    finally:
        release.set()


def test_worker_defaults_and_explicit_policy(context, tmp_path, monkeypatch):
    from lan_mesh import worker
    monkeypatch.setattr(worker.Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(worker, 'load_or_create_device_id', lambda *args, **kwargs: 'test')
    monkeypatch.setattr(worker, 'SharedFolderManager', Mock())
    WorkerAgent(AppConfig())
    assert approval._policy({})[0] == 'never'
    assert approval._dry_run(approval._policy({})[1]) is True
    wiring = {'db': context['db']}
    assert approval.guard('probe', {}, wiring)['decision'] == 'would_be_denied'
    monkeypatch.setenv('LAN_MESH_APPROVAL_DRY_RUN', '0')
    assert approval.guard('probe', {}, wiring) == dict(
        allowed=False, decision='never', reason='policy_never')
    assert approval._policy({'config': {'security': {'approval': {'mode': 'ask'}}}})[0] == 'ask'
    cfg = AppConfig(security={'approval': {'mode': 'off'}})
    WorkerAgent(cfg)
    assert approval._policy({})[0] == 'off'
    monkeypatch.setenv('LAN_MESH_APPROVAL_MODE', 'never')
    assert approval._policy({'config': {'security': {'approval': {'mode': 'ask'}}}})[0] == 'never'


@pytest.fixture
def worker_factory(tmp_path, monkeypatch):
    from lan_mesh import worker
    monkeypatch.setattr(worker.Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(worker, 'load_or_create_device_id', lambda *args, **kwargs: 'test')
    monkeypatch.setattr(worker, 'SharedFolderManager', Mock())
    return lambda **policy: WorkerAgent(AppConfig(security={'approval': policy}))


def test_worker_has_no_approval_route(worker_factory):
    app = worker_factory()._create_app()
    assert not any(route.path.startswith('/api/approvals') for route in app.routes)
    # No lifespan: this test must not start delivery services or background workers.
    http = TestClient(app)
    try:
        response = http.post('/api/approvals/unknown', json={'decision': 'allow'},
                             headers={'Authorization': 'Bearer boss-test'})
        assert response.status_code == 404
    finally:
        http.close()


def test_worker_ask_without_responder_denies_skill(context, tmp_path, monkeypatch,
                                                 worker_factory):
    worker_factory(mode='ask', dry_run=False, timeout_s=0.01)
    handler = service({'db': context['db']}, tmp_path)
    execution = Mock(side_effect=AssertionError('must not execute'))
    monkeypatch.setattr(subprocess, 'run', execution)
    result = handler._handle_shell_exec({'command': 'echo forbidden'})
    assert result == dict(error='审批拒绝', status='failed',
                          decision='unavailable', reason='timeout')
    execution.assert_not_called()
    assert audit(context)[-1]['decision'] == 'unavailable'
    assert not approval._pending


def test_worker_default_dry_run_executes_skill_and_audits(context, tmp_path, monkeypatch,
                                                       worker_factory):
    worker_factory(mode='ask')
    handler = service({'db': context['db']}, tmp_path)
    expected = dict(stdout='normal', stderr='', returncode=0)
    execution = Mock(return_value=SimpleNamespace(**expected))
    monkeypatch.setattr(subprocess, 'run', execution)
    assert handler._handle_shell_exec({'command': 'echo normal'}) == expected
    execution.assert_called_once()
    assert (audit(context)[-1]['decision'], audit(context)[-1]['reason']) == (
        'would_be_denied', 'no_responder')
    assert not approval._pending


def test_config_defaults():
    cfg = ApprovalConfig()
    assert (cfg.mode, cfg.dry_run, cfg.timeout_s) == ('off', True, 30)
    assert approval.DEFAULT_TIMEOUT_S == 30


def test_real_runtime_direct_skill_ids_and_denial(context, tmp_path, monkeypatch):
    runtime = AgentRuntime('b5', str(tmp_path))
    runtime.approval_context = context
    execution = Mock(side_effect=AssertionError('must not execute'))
    monkeypatch.setattr(subprocess, 'run', execution)
    try:
        result = runtime.execute({'required_skill': 'shell_exec', 'parent_task_id': 'parent',
                                  'subtask_id': 'child', 'input_data': {'command': 'echo denied'}})
        assert result['status'] == 'failed'
        assert result['output']['reason'] == 'policy_never'
        execution.assert_not_called()
        row = audit(context)[-1]
        assert (row['task_id'], row['subtask_id']) == ('parent', 'child')
    finally:
        get_service_runtime(runtime).close()


def test_direct_skill_baseline_results_and_timings(context, tmp_path, monkeypatch):
    """Run real shell/file operations against the requested baseline and B5."""
    source = subprocess.check_output(
        ['git', 'show', '2ee475c:lan_mesh/runtime_skill_service.py']).decode('utf-8')
    baseline = types.ModuleType('lan_mesh._b5_baseline')
    baseline.__package__ = 'lan_mesh'
    exec(compile(source, '<2ee475c runtime skill>', 'exec'), baseline.__dict__)
    context['config']['security']['approval'].pop('dry_run')
    current = service(context, tmp_path)
    before = baseline.RuntimeSkillService(None, current.owner)
    target = tmp_path / 'parity.txt'
    params = {'path': str(target), 'content': 'same content'}
    timings = {}
    for run in range(7):
        outputs = {}
        for label, handler in [('before', before), ('after', current)]:
            started = time.perf_counter()
            shell = handler._handle_shell_exec({'command': 'echo b5-parity'})
            shell_ms = (time.perf_counter() - started) * 1000
            started = time.perf_counter()
            files = [handler._handle_file_ops(dict(params, action=action))
                     for action in ('write', 'read', 'list', 'delete')]
            files_ms = (time.perf_counter() - started) * 1000
            outputs[label] = shell, files
            if run:
                timings.setdefault('shell_' + label + '_ms', []).append(shell_ms)
                timings.setdefault('files_' + label + '_ms', []).append(files_ms)
        assert outputs['before'] == outputs['after']
    assert len(audit(context)) == 7 * 5
    assert {row['decision'] for row in audit(context)} == {'would_be_denied'}
    print('B5_TIMINGS ' + json.dumps({key: statistics.median(values)
                                    for key, values in timings.items()}, sort_keys=True))
