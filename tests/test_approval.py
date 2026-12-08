"""B4 central approval seam, additive migration and actual dispatch regression evidence."""

import json
import os
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
import types
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lan_mesh import approval, database, schema_upgrade
from lan_mesh.agent_runtime import AgentRuntime
from lan_mesh.component_service import get_service_runtime
from lan_mesh.runtime_react_service import RuntimeReactService
from lan_mesh.tool_execution_service import ToolExecutionService
from lan_mesh.tool_registry import ToolRegistry
from lan_mesh.worker_routes_basic import build_basic_routes


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.delenv('LAN_MESH_APPROVAL_MODE', raising=False)
    # B4 regressions explicitly exercise enforcement; B5 defaults to observation.
    monkeypatch.setenv('LAN_MESH_APPROVAL_DRY_RUN', '0')
    monkeypatch.setattr(approval, '_worker_default', False)
    monkeypatch.setattr(approval, 'DEFAULT_TIMEOUT_S', 0.01)
    monkeypatch.setattr(approval, '_startup_config', None)
    monkeypatch.setattr(approval, '_fallback_config', lambda: {})
    monkeypatch.setattr(database.Database, 'backup', lambda self: '')
    monkeypatch.setattr(schema_upgrade, 'backup_root', lambda: tmp_path / 'snapshots')


@pytest.fixture
def registry(tmp_path):
    db = database.Database(str(tmp_path / 'audit.db'))
    registry = ToolRegistry({'db': db, 'config': {}, 'task_id': 'task', 'subtask_id': 'sub',
                             'responder': None})
    registry._tools['probe'] = {'handler': Mock(return_value={'ok': True})}
    yield registry
    get_service_runtime(registry).close()
    db._get_conn().close()


def rows(registry):
    return registry.approval_context['db']._get_conn().execute(
        'SELECT * FROM approval_audit ORDER BY id').fetchall()


def mode(registry, value):
    registry.approval_context['config'] = {'security': {'approval': {'mode': value}}}


def test_code_default_off(registry):
    assert approval.DEFAULT_MODE == 'off'
    assert not registry.call_tool('probe', {})['isError']
    registry._tools['probe']['handler'].assert_called_once_with({})
    assert not rows(registry)


def test_never_denies_without_handler(registry):
    mode(registry, 'never')
    result = registry.call_tool('probe', {'secret': 'not-in-audit'})
    assert result['isError'] and '审批拒绝' in result['content'][0]['text']
    registry._tools['probe']['handler'].assert_not_called()
    audit = rows(registry)
    assert len(audit) == 1 and audit[0]['decision'] == 'never'
    assert 'not-in-audit' not in str(tuple(audit[0]))


def test_ask_unavailable_and_audit_fields(registry):
    mode(registry, 'ask')
    result = registry.call_tool('probe', {'b': 2, 'a': 1})
    assert result['isError'] and 'unavailable' in result['content'][0]['text']
    registry._tools['probe']['handler'].assert_not_called()
    audit = rows(registry)
    assert [r['decision'] for r in audit] == ['ask', 'unavailable']
    for row in audit:
        assert (row['task_id'], row['subtask_id'], row['tool']) == ('task', 'sub', 'probe')
        assert len(row['params_digest']) == 64
        assert row['reason'] and row['ts'] > 0 and row['elapsed_ms'] >= 0
    assert audit[0]['params_digest'] == audit[1]['params_digest']


def test_allow_once_reasks(registry):
    mode(registry, 'ask')
    responder = Mock(side_effect=[True, False])
    registry.approval_context['responder'] = responder
    assert not registry.call_tool('probe', {})['isError']
    assert registry.call_tool('probe', {})['isError']
    assert responder.call_count == 2
    registry._tools['probe']['handler'].assert_called_once()
    assert [r['decision'] for r in rows(registry)] == ['ask', 'allow', 'ask', 'deny']


@pytest.mark.parametrize('reply', [None, 'allow', {'allowed': True}, 1])
def test_malformed_responder_fails_closed(registry, reply):
    mode(registry, 'ask')
    registry.approval_context['responder'] = lambda request: reply
    assert registry.call_tool('probe', {})['isError']
    registry._tools['probe']['handler'].assert_not_called()
    assert rows(registry)[-1]['decision'] == 'unavailable'


def test_exception_responder_fails_closed(registry):
    mode(registry, 'ask')
    registry.approval_context['responder'] = Mock(side_effect=RuntimeError('private'))
    assert registry.call_tool('probe', {})['isError']
    registry._tools['probe']['handler'].assert_not_called()
    assert [r['decision'] for r in rows(registry)] == ['ask', 'unavailable']


def test_timeout_and_late_allow_never_executes(registry):
    mode(registry, 'ask')
    release, done = threading.Event(), threading.Event()

    def responder(request):
        release.wait(1)
        done.set()
        return True

    registry.approval_context.update(responder=responder, timeout_s=0.01)
    start = time.perf_counter()
    try:
        assert registry.call_tool('probe', {})['isError']
        assert time.perf_counter() - start < 0.8
        assert rows(registry)[-1]['reason'] == 'timeout'
    finally:
        release.set()
    assert done.wait(1)
    registry._tools['probe']['handler'].assert_not_called()
    assert len(rows(registry)) == 2


def test_emergency_switch_ask_to_off_same_call(registry, monkeypatch):
    mode(registry, 'never')
    monkeypatch.setenv('LAN_MESH_APPROVAL_MODE', 'ask')
    assert registry.call_tool('probe', {'same': 1})['isError']
    registry._tools['probe']['handler'].assert_not_called()
    monkeypatch.setenv('LAN_MESH_APPROVAL_MODE', 'off')
    assert not registry.call_tool('probe', {'same': 1})['isError']
    registry._tools['probe']['handler'].assert_called_once_with({'same': 1})
    assert len(rows(registry)) == 2


def test_off_bypasses_broken_config_audit_responder(registry, monkeypatch):
    registry.approval_context.update(config=object(), db=object(), responder=Mock())
    monkeypatch.setenv('LAN_MESH_APPROVAL_MODE', 'off')
    assert not registry.call_tool('probe', {})['isError']
    registry.approval_context['responder'].assert_not_called()


def test_invalid_mode_closed(registry):
    mode(registry, 'typo')
    assert registry.call_tool('probe', {})['isError']
    registry._tools['probe']['handler'].assert_not_called()


def test_audit_failure_cannot_allow(registry):
    mode(registry, 'ask')
    registry.approval_context.update(db=object(), responder=Mock(return_value=True))
    assert registry.call_tool('probe', {})['isError']
    registry._tools['probe']['handler'].assert_not_called()
    registry.approval_context['responder'].assert_not_called()


@pytest.mark.parametrize('timeout', ['bad', 0, -1, float('nan'), float('inf')])
def test_invalid_timeout_is_audited(registry, timeout):
    mode(registry, 'ask')
    registry.approval_context.update(timeout_s=timeout, responder=Mock(return_value=True))
    assert registry.call_tool('probe', {})['isError']
    registry._tools['probe']['handler'].assert_not_called()
    assert [r['decision'] for r in rows(registry)] == ['ask', 'unavailable']
    assert rows(registry)[-1]['reason'] == 'invalid_timeout'


def test_yaml_config_loaded_and_env_overrides(tmp_path, monkeypatch):
    from lan_mesh.config import load_config
    config_path = tmp_path / 'approval.yaml'
    config_path.write_text('security:\n  approval:\n    mode: never\n', encoding='utf-8')
    config = load_config(str(config_path))
    assert config.security.approval.mode == 'never'
    context = {'config': config}
    assert approval._policy(context)[0] == 'never'
    monkeypatch.setenv('LAN_MESH_APPROVAL_MODE', 'ask')
    assert approval._policy(context)[0] == 'ask'
    monkeypatch.setenv('LAN_MESH_APPROVAL_MODE', 'off')
    assert approval.guard('probe', {}, context)['allowed']



@pytest.mark.parametrize(('startup_mode', 'decision', 'audit_decisions'), [
    ('never', 'never', ['never']),
    ('ask', 'unavailable', ['ask', 'unavailable']),
])
def test_startup_yaml_without_context_config(tmp_path, registry, startup_mode,
                                             decision, audit_decisions):
    """Use the real startup load/configure sequence, including its audit DB path."""
    from lan_mesh.config import load_config
    config_path = tmp_path / 'custom.yaml'
    db_path = tmp_path / 'startup-audit.db'
    config_path.write_text(
        f'security:\n  approval:\n    mode: {startup_mode}\n'
        f'secretary:\n  db_path: {json.dumps(str(db_path))}\n', encoding='utf-8')
    cfg = load_config(str(config_path))
    approval.configure(cfg)
    context = {'task_id': 'startup-task', 'subtask_id': 'startup-sub', 'responder': None}
    try:
        result = approval.guard('probe', {}, context)
        assert result['decision'] == decision
        assert result['allowed'] is False
        if startup_mode == 'ask':
            assert result['reason'] == 'no_responder'
        db = approval._database(str(db_path))
        audit = db._get_conn().execute('SELECT * FROM approval_audit ORDER BY id').fetchall()
        assert len(audit) == len(audit_decisions)
        assert [row['decision'] for row in audit] == audit_decisions
        assert {(row['task_id'], row['subtask_id']) for row in audit} == {
            ('startup-task', 'startup-sub')}
        registry.approval_context = context
        assert registry.call_tool('probe', {})['isError']
        registry._tools['probe']['handler'].assert_not_called()
    finally:
        approval._database(str(db_path))._get_conn().close()
        approval._database.cache_clear()


@pytest.mark.parametrize(('env', 'context_mode', 'startup_mode', 'fallback_mode', 'expected'), [
    ('ask', 'never', 'off', 'never', 'ask'),
    (None, 'ask', 'never', 'off', 'ask'),
    (None, None, 'never', 'off', 'never'),
    (None, None, None, 'ask', 'ask'),
    (None, None, None, None, 'off'),
])
def test_config_source_priority(monkeypatch, env, context_mode, startup_mode,
                                fallback_mode, expected):
    def config(value):
        return {} if value is None else {'security': {'approval': {'mode': value}}}

    if env is not None:
        monkeypatch.setenv('LAN_MESH_APPROVAL_MODE', env)
    monkeypatch.setattr(approval, '_fallback_config', lambda: config(fallback_mode))
    if startup_mode is not None:
        approval.configure(config(startup_mode))
    context = {} if context_mode is None else {'config': config(context_mode)}
    assert approval._policy(context)[0] == expected


def test_main_configures_approval_immediately_after_load():
    source = (Path(__file__).resolve().parents[1] / 'main.py').read_text(encoding='utf-8')
    assert source.count('approval.configure(') == 1
    assert 'cfg = load_config(args.config)\n    approval.configure(cfg)' in source
    assert source.index('approval.configure(cfg)') < source.index('controller = StationController(cfg)')
    assert source.index('approval.configure(cfg)') < source.index('_run_resources_cli(cfg, args)')
    assert source.index('approval.configure(cfg)') < source.index('agent = WorkerAgent(cfg)')


def test_runtime_supplies_task_subtask_audit_ids(tmp_path, registry, monkeypatch):
    monkeypatch.setenv('LAN_MESH_APPROVAL_MODE', 'ask')
    monkeypatch.setattr(approval, '_database', lambda path: registry.approval_context['db'])
    runtime = AgentRuntime('scoped-approval', str(tmp_path))
    call = {'id': 'probe', 'function': {'name': 'file_write', 'arguments':
            json.dumps({'path': 'must-not-exist', 'content': 'denied'})}}
    monkeypatch.setattr(runtime, '_build_system_prompt', lambda requirement: '')
    monkeypatch.setattr(runtime, '_call_llm_messages_with_tools', lambda *args:
                        {'model': 'fixture', 'message': {'tool_calls': [call]}})
    try:
        result = runtime.execute({'required_skill': 'react_agent', 'parent_task_id': 'parent',
                                  'subtask_id': 'child', 'input_data': {'requirement': 'write'}})
        assert result['status'] == 'failed'
        assert not (tmp_path / 'must-not-exist').exists()
        audit = rows(registry)
        assert len(audit) == 6
        assert {(r['task_id'], r['subtask_id']) for r in audit} == {('parent', 'child')}
    finally:
        get_service_runtime(runtime).close()


def test_v21_migration_reentrant_and_rollback():
    conn = sqlite3.connect(':memory:')
    conn.execute('BEGIN')
    approval.migrate_approval(conn)
    approval.migrate_approval(conn)
    assert [r[1] for r in conn.execute('PRAGMA table_info(approval_audit)')] == [
        'id', 'ts', 'task_id', 'subtask_id', 'tool', 'params_digest',
        'decision', 'reason', 'elapsed_ms']
    conn.rollback()
    assert not conn.execute("SELECT name FROM sqlite_master WHERE name='approval_audit'").fetchall()
    conn.close()


def test_v20_upgrade_additive(tmp_path):
    path = tmp_path / 'upgrade.db'
    db = database.Database(str(path))
    conn = db._get_conn()
    conn.execute('DROP TABLE approval_audit')
    conn.execute("UPDATE schema_meta SET value='20' WHERE key='version'")
    conn.commit()
    before = list(conn.execute('SELECT type,name,sql FROM sqlite_master ORDER BY name'))
    conn.close()
    upgraded = database.Database(str(path))
    conn = upgraded._get_conn()
    assert database.SCHEMA_VERSION == 21 == upgraded._get_schema_version(conn)
    after = list(conn.execute("SELECT type,name,sql FROM sqlite_master WHERE name!='approval_audit' ORDER BY name"))
    assert [tuple(r) for r in before] == [tuple(r) for r in after]
    assert upgraded.upgrade_backup_path
    conn.close()


def test_real_paths_before_after_timings(tmp_path, monkeypatch):
    """Compare the approved B4 baseline against this seam through three entry paths."""
    from lan_mesh.shared_folder import SharedFolderManager
    source = subprocess.check_output(['git', 'show', '2a51433:lan_mesh/tool_execution_service.py']).decode('utf-8')
    baseline = types.ModuleType('lan_mesh._approval_baseline')
    baseline.__package__ = 'lan_mesh'
    exec(compile(source, '<2a51433 tool execution>', 'exec'), baseline.__dict__)
    current = ToolExecutionService.call_tool
    monkeypatch.setenv('LAN_MESH_APPROVAL_MODE', 'off')
    runtime = AgentRuntime('approval-test', str(tmp_path))
    registry = ToolRegistry()
    service = RuntimeReactService(None, runtime)
    target = tmp_path / 'read.txt'
    target.write_text('real-tool-result', encoding='utf-8')
    call = {'id': 'one', 'function': {'name': 'file_read', 'arguments': json.dumps({'path': str(target)})}}
    app = FastAPI()
    app.include_router(build_basic_routes(lambda: None, SharedFolderManager(str(tmp_path)), runtime))
    payload = {'subtask_id': 'sub-real', 'parent_task_id': 'task-real', 'required_skill': 'react_agent',
               'input_data': {'requirement': 'read file', 'cwd': str(tmp_path)}}

    def model(*args):
        messages = args[0]
        message = {'content': 'done'} if any(m['role'] == 'tool' for m in messages) else {'tool_calls': [call]}
        return {'message': message, 'model': 'fixture-codec'}

    monkeypatch.setattr(runtime, '_call_llm_messages_with_tools', model)
    monkeypatch.setattr(runtime, '_build_system_prompt', lambda requirement: '')
    timings = {}
    try:
        with TestClient(app) as client:
            for run in range(6):
              for label, method in [('before', baseline.ToolExecutionService.call_tool), ('after', current)]:
                monkeypatch.setattr(ToolExecutionService, 'call_tool', method)
                start = time.perf_counter()
                text, step, result = service._execute_tool(call, registry, str(tmp_path), 1)
                codec_ms = (time.perf_counter() - start) * 1000
                assert not step['is_error'] and 'real-tool-result' in text
                start = time.perf_counter()
                result = registry.call_tool('shell_exec', {'command': 'echo approval-local', 'cwd': str(tmp_path)})
                local_ms = (time.perf_counter() - start) * 1000
                assert not result['isError'] and 'approval-local' in result['result']['stdout']
                start = time.perf_counter()
                response = client.post('/tasks/execute', json=payload)
                worker_ms = (time.perf_counter() - start) * 1000
                assert response.status_code == 200
                body = response.json()
                assert body['status'] == 'completed', body
                assert body['output']['steps'][0]['tool'] == 'file_read'
                assert 'real-tool-result' in body['output']['steps'][0]['result_preview']
                if run:
                    for path, elapsed in [('codec', codec_ms), ('local', local_ms), ('worker', worker_ms)]:
                        timings.setdefault(f'{path}_{label}_ms', []).append(elapsed)
        print('B4_TIMINGS ' + json.dumps({key: statistics.median(value)
                                         for key, value in timings.items()}, sort_keys=True))
    finally:
        get_service_runtime(registry).close()
        get_service_runtime(runtime).close()


@pytest.mark.parametrize('yaml_mode', ['off', 'false', '"ask"'])
def test_yaml_approval_mode_normalization(tmp_path, yaml_mode):
    from lan_mesh.config import load_config
    config_path = tmp_path / 'approval.yaml'
    config_path.write_text(
        f'security:\n  approval:\n    mode: {yaml_mode}\n', encoding='utf-8')
    expected = 'ask' if yaml_mode == '"ask"' else 'off'
    assert load_config(str(config_path)).security.approval.mode == expected


def test_yaml_approval_true_has_explicit_error(tmp_path):
    from pydantic import ValidationError
    from lan_mesh.config import load_config
    config_path = tmp_path / 'approval.yaml'
    config_path.write_text('security:\n  approval:\n    mode: true\n', encoding='utf-8')
    with pytest.raises(ValidationError) as error:
        load_config(str(config_path))
    assert 'true 语义不明确，请写 "ask" / "never" / "off"' in str(error.value)


@pytest.mark.parametrize('yaml_mode', ['"typo"', '1', 'null', '[]', '{}'])
def test_yaml_approval_invalid_mode_has_allowed_values(tmp_path, yaml_mode):
    from pydantic import ValidationError
    from lan_mesh.config import load_config
    config_path = tmp_path / 'approval.yaml'
    config_path.write_text(
        f'security:\n  approval:\n    mode: {yaml_mode}\n', encoding='utf-8')
    with pytest.raises(ValidationError) as error:
        load_config(str(config_path))
    assert '审批 mode 无效，允许值：ask|never|off' in str(error.value)


def test_approval_config_default_remains_off():
    from lan_mesh.config import ApprovalConfig
    assert ApprovalConfig().mode == 'off'


def test_startup_ask_to_unquoted_off_after_restart(tmp_path):
    """Recover by editing YAML and restarting, with no in-process policy override."""
    config_path = tmp_path / 'restart.yaml'
    db_path = tmp_path / 'restart-audit.db'
    child_code = '''
import json
import os
import sys
from unittest.mock import Mock
from lan_mesh import approval
from lan_mesh.config import load_config

cfg = load_config(sys.argv[1])
approval.configure(cfg)
handler = Mock(return_value={'ok': True})
result = approval.guard('probe', {}, {'task_id': 'restart-task', 'responder': None})
if result['allowed']:
    handler({})
if cfg.security.approval.mode == 'ask':
    assert result == dict(allowed=False, decision='unavailable', reason='no_responder')
    handler.assert_not_called()
else:
    assert cfg.security.approval.mode == 'off'
    assert result == dict(allowed=True, decision='off', reason='bypass')
    handler.assert_called_once_with({})
print('RESTART_RESULT ' + json.dumps(dict(pid=os.getpid(), result=result,
                                         handler_calls=handler.call_count)))
'''
    env = os.environ.copy()
    env.pop('LAN_MESH_APPROVAL_MODE', None)
    # Keep real Database startup backups inside this test's temporary directory.
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), PYTHONIOENCODING='utf-8')
    results = []
    for yaml_mode in ['"ask"', 'off']:
        config_path.write_text(
            f'security:\n  approval:\n    mode: {yaml_mode}\n'
            f'secretary:\n  db_path: {json.dumps(str(db_path))}\n', encoding='utf-8')
        child = subprocess.run(
            [sys.executable, '-c', child_code, str(config_path)],
            cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True,
            text=True, encoding='utf-8', timeout=30, check=True)
        payload = next(line.removeprefix('RESTART_RESULT ')
                       for line in child.stdout.splitlines() if line.startswith('RESTART_RESULT '))
        results.append(json.loads(payload))
        with sqlite3.connect(db_path) as conn:
            audit = conn.execute(
                'SELECT decision, reason, task_id FROM approval_audit ORDER BY id').fetchall()
        assert audit == [('ask', 'approval_requested', 'restart-task'),
                         ('unavailable', 'no_responder', 'restart-task')]
        assert len(audit) == 2  # Off must leave the first process's audit untouched.
    first, second = results
    assert first['pid'] != second['pid']
    assert first['result'] == dict(allowed=False, decision='unavailable', reason='no_responder')
    assert second['result'] == dict(allowed=True, decision='off', reason='bypass')
    assert [first['handler_calls'], second['handler_calls']] == [0, 1]
    print('B4_RESTART ' + json.dumps(dict(processes=results, audit_rows=len(audit))))
