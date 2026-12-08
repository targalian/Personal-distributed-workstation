"""Approval seam: live policy override, bounded one-shot decisions and digest-only audit."""

import copy
import hashlib
import json
import math
import os
import queue
import threading
import time
from functools import lru_cache
from typing import Any

DEFAULT_MODE = 'off'
_startup_config: Any = None


def configure(cfg: Any) -> None:
    """Inject the effective startup config shared by policy and audit storage."""
    global _startup_config
    _startup_config = cfg


def migrate_approval(conn: Any) -> None:
    """Add v21 audit storage without committing the caller's transaction."""
    conn.execute('''CREATE TABLE IF NOT EXISTS approval_audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL, task_id TEXT NOT NULL, subtask_id TEXT NOT NULL,
        tool TEXT NOT NULL, params_digest TEXT NOT NULL,
        decision TEXT NOT NULL, reason TEXT NOT NULL, elapsed_ms REAL NOT NULL
    )''')


@lru_cache(maxsize=1)
def _fallback_config() -> dict:
    from .config import load_config
    return load_config().model_dump()


def _config() -> Any:
    return _startup_config if _startup_config is not None else _fallback_config()


@lru_cache(maxsize=4)
def _database(path: str) -> Any:
    from .database import Database
    return Database(os.path.expanduser(path))


def _policy(context: dict) -> tuple[str, dict]:
    override = os.environ.get('LAN_MESH_APPROVAL_MODE')
    if override == 'off':
        return 'off', {}
    config = context.get('config')
    if config is None:
        config = _config()
    if hasattr(config, 'model_dump'):
        config = config.model_dump()
    policy = config.get('security', {}).get('approval', {})
    return override if override is not None else policy.get('mode', DEFAULT_MODE), policy


def _audit(context: dict, name: str, digest: str, decision: str,
           reason: str, started: float) -> None:
    db = context.get('db')
    if db is None:
        config = context.get('config')
        if config is None:
            config = _config()
        if hasattr(config, 'model_dump'):
            config = config.model_dump()
        db = _database(config.get('secretary', {}).get('db_path', '~/.lan_mesh/secretary.sqlite3'))
    conn = db._get_conn()
    conn.execute('''INSERT INTO approval_audit
        (ts,task_id,subtask_id,tool,params_digest,decision,reason,elapsed_ms)
        VALUES (?,?,?,?,?,?,?,?)''',
        (time.time(), context.get('task_id', ''), context.get('subtask_id', ''),
         name, digest, decision, reason, (time.perf_counter() - started) * 1000))
    conn.commit()


def _ask(responder: Any, request: dict, timeout: Any) -> tuple[bool, str, str]:
    if not callable(responder):
        return False, 'unavailable', 'no_responder'
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        return False, 'unavailable', 'invalid_timeout'
    if not math.isfinite(timeout) or timeout <= 0:
        return False, 'unavailable', 'invalid_timeout'
    replies: queue.Queue = queue.Queue(maxsize=1)

    def respond() -> None:
        try:
            replies.put(responder(request))
        except Exception:
            replies.put(None)

    threading.Thread(target=respond, daemon=True, name='approval-response').start()
    try:
        reply = replies.get(timeout=timeout)
    except queue.Empty:
        return False, 'unavailable', 'timeout'
    if type(reply) is not bool:
        return False, 'unavailable', 'invalid_or_failed_responder'
    return (True, 'allow', 'approved_once') if reply else (False, 'deny', 'responder_denied')


def guard(name: str, params: dict, context: dict) -> dict:
    """Return allowed/decision/reason; responders return a strict bool for this call only.

    Context is trusted host wiring (config, db, responder, timeout_s, task/subtask IDs),
    never tool arguments. Off skips responders, parameter hashing and audit storage.
    """
    started = time.perf_counter()
    try:
        mode, policy = _policy(context)
        if mode == 'off':
            return dict(allowed=True, decision='off', reason='bypass')
        digest = hashlib.sha256(json.dumps(params, sort_keys=True, ensure_ascii=False,
                                          default=str).encode()).hexdigest()
        allowed, decision, reason = False, 'never', 'policy_never'
        if mode == 'ask':
            _audit(context, name, digest, 'ask', 'approval_requested', started)
            timeout = context.get('timeout_s', policy.get('timeout_s', 10))
            allowed, decision, reason = _ask(context.get('responder'),
                dict(tool=name, params=copy.deepcopy(params), task_id=context.get('task_id', ''),
                     subtask_id=context.get('subtask_id', '')), timeout)
        elif mode != 'never':
            decision, reason = 'unavailable', 'invalid_mode'
        _audit(context, name, digest, decision, reason, started)
    except Exception:
        allowed, decision, reason = False, 'unavailable', 'approval_internal_or_audit_error'
    print(f'[AgentRuntime] 审批裁决: tool={name} decision={decision} reason={reason}')
    return dict(allowed=allowed, decision=decision, reason=reason)
