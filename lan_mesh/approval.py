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
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .event_bus import publish_event

DEFAULT_MODE = 'off'
_startup_config: Any = None
_worker_default = False
_pending: dict[str, dict] = {}
_pending_lock = threading.Lock()
DEFAULT_TIMEOUT_S = 30


def configure(cfg: Any, *, worker: bool = False) -> None:
    """Inject the effective startup config shared by policy and audit storage."""
    global _startup_config, _worker_default
    _startup_config = cfg
    _worker_default = worker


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
        config = config.model_dump(exclude_unset=True)
    policy = config.get('security', {}).get('approval', {})
    return override if override is not None else policy.get('mode', 'never' if _worker_default else DEFAULT_MODE), policy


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


class ApprovalReply(BaseModel):
    """One-shot boss decision; no persistent permission grants."""
    decision: Literal['allow', 'deny']


def build_approval_routes() -> APIRouter:
    """Expose the same process-local pending table used by guard."""
    router = APIRouter()

    @router.post('/api/approvals/{approval_id}')
    def respond(approval_id: str, body: ApprovalReply, request: Request) -> dict:
        from .station_routes_common import resolve_request_identity
        token = request.headers.get('Authorization', '').removeprefix('Bearer ')
        identity = resolve_request_identity(token)
        if identity is None or identity.get('role') != 'boss':
            raise HTTPException(403, 'boss role required')
        with _pending_lock:
            pending = _pending.get(approval_id)
            if (pending is None or pending['reply'] is not None
                    or time.monotonic() >= pending['deadline']):
                raise HTTPException(404, 'approval not pending')
            pending['reply'] = body.decision == 'allow'
            pending['event'].set()
        return {'id': approval_id, 'decision': body.decision}

    return router


def _pending_ask(request: dict, timeout: float, dry_run: bool) -> tuple[bool, str, str, str]:
    approval_id = uuid4().hex
    event = threading.Event()
    pending = dict(request, created_at=time.time(), deadline=time.monotonic() + timeout,
                   event=event, reply=None)
    with _pending_lock:
        _pending[approval_id] = pending
    try:
        publish_event('approval_requested', dict(id=approval_id, **request))
        if dry_run:
            return False, 'unavailable', 'no_responder', approval_id
        event.wait(max(0, pending['deadline'] - time.monotonic()))
        with _pending_lock:
            reply = pending['reply']
        if reply is None:
            return False, 'unavailable', 'timeout', approval_id
        verdict = (True, 'allow', 'approved_once') if reply else (False, 'deny', 'responder_denied')
        return *verdict, approval_id
    finally:
        with _pending_lock:
            _pending.pop(approval_id, None)


def _dry_run(policy: dict) -> bool:
    override = os.environ.get('LAN_MESH_APPROVAL_DRY_RUN')
    if override is not None:
        return override.strip().lower() not in ('0', 'false', 'no', 'off')
    return bool(policy.get('dry_run', True))


def _decide(name: str, params: dict, context: dict, policy: dict,
            digest: str, dry_run: bool) -> tuple[bool, str, str, str]:
    timeout = context.get('timeout_s', policy.get('timeout_s', DEFAULT_TIMEOUT_S))
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        return False, 'unavailable', 'invalid_timeout', ''
    if not math.isfinite(timeout) or timeout <= 0:
        return False, 'unavailable', 'invalid_timeout', ''
    request = dict(tool=name, params_digest=digest, task_id=context.get('task_id', ''),
                   subtask_id=context.get('subtask_id', ''))
    if 'responder' not in context:
        return _pending_ask(request, timeout, dry_run)
    return *_ask(context['responder'], dict(request, params=copy.deepcopy(params)), timeout), ''


def guard(name: str, params: dict, context: dict) -> dict:
    """Apply policy before execution; dry-run adds no manual approval wait.

    Context is trusted host wiring, never tool arguments. Off bypasses everything.
    Pending approvals and strict-bool legacy responders authorize only one call.
    """
    started = time.perf_counter()
    dry_run = _dry_run({})
    approval_id = ''
    try:
        mode, policy = _policy(context)
        if mode == 'off':
            return dict(allowed=True, decision='off', reason='bypass')
        dry_run = _dry_run(policy)
        digest = hashlib.sha256(json.dumps(params, sort_keys=True, ensure_ascii=False,
                                          default=str).encode()).hexdigest()
        allowed, decision, reason = False, 'never', 'policy_never'
        if mode == 'ask':
            _audit(context, name, digest, 'ask', 'approval_requested', started)
            allowed, decision, reason, approval_id = _decide(
                name, params, context, policy, digest, dry_run)
        elif mode != 'never':
            decision, reason = 'unavailable', 'invalid_mode'
        if not allowed and dry_run:
            decision = 'would_be_denied'
        _audit(context, name, digest, decision, reason, started)
    except Exception:
        allowed, decision, reason = False, 'unavailable', 'approval_internal_or_audit_error'
        if dry_run:
            decision = 'would_be_denied'
            try:
                _audit(context, name, locals().get('digest', ''), decision, reason, started)
            except Exception:
                pass
    if approval_id:
        publish_event('approval_resolved', dict(id=approval_id, tool=name,
                      task_id=context.get('task_id', ''), decision=decision, reason=reason))
    print(f'[AgentRuntime] 审批裁决: tool={name} decision={decision} reason={reason}')
    return dict(allowed=allowed or dry_run, decision=decision, reason=reason)
