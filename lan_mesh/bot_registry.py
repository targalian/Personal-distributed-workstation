"""Station Bot persistence and atomic idle/running/closed state transitions."""

from __future__ import annotations

import sqlite3
import time
from typing import Any
from uuid import uuid4

from .schema_upgrade import execute_schema


def migrate_bots(conn: sqlite3.Connection) -> None:
    """Create the v19 Bot schema in the caller's migration transaction."""
    execute_schema(conn, '''
        CREATE TABLE IF NOT EXISTS bots (
            bot_id          TEXT PRIMARY KEY,
            root_task_id    TEXT NOT NULL DEFAULT '',
            pm_id           TEXT NOT NULL DEFAULT '',
            parent_bot_id   TEXT NOT NULL DEFAULT '',
            name            TEXT NOT NULL DEFAULT '',
            state           TEXT NOT NULL DEFAULT 'idle',
            close_reason    TEXT NOT NULL DEFAULT '',
            approval_policy TEXT NOT NULL DEFAULT 'never',
            created_at      REAL NOT NULL DEFAULT 0,
            updated_at      REAL NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_bots_task ON bots(root_task_id);
        CREATE INDEX IF NOT EXISTS idx_bots_parent ON bots(parent_bot_id);
    ''')


class BotNotFound(Exception):
    """The requested Bot does not exist."""


class BotConflict(Exception):
    """The Bot state does not allow the requested transition."""


class BotRegistry:
    """Use Database thread-local connections to persist Bot metadata."""

    def __init__(self, database: Any) -> None:
        self.database = database

    def create(self, name: str, root_task_id: str = "", pm_id: str = "",
               parent_bot_id: str = "", approval_policy: str = "never") -> dict:
        """Create an idle Bot with an independent identity."""
        name = name.strip()
        if not name or len(name) > 120:
            raise ValueError("Bot 名称必须为 1-120 个字符")
        bot_id = "bot_" + uuid4().hex[:12]
        now = time.time()
        conn = self.database._get_conn()
        with conn:
            conn.execute(
                "INSERT INTO bots (bot_id, root_task_id, pm_id, parent_bot_id, "
                "name, approval_policy, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (bot_id, root_task_id, pm_id, parent_bot_id, name, approval_policy, now, now))
            bot = dict(conn.execute("SELECT * FROM bots WHERE bot_id=?", (bot_id,)).fetchone())
        print(f"[Bot] 已创建: {bot_id} idle", flush=True)
        return bot

    def get(self, bot_id: str) -> dict | None:
        """Return Bot metadata, or None when absent."""
        row = self.database._get_conn().execute(
            "SELECT * FROM bots WHERE bot_id=?", (bot_id,)).fetchone()
        return dict(row) if row is not None else None

    def list(self, state: str = "", pm_id: str = "", parent_bot_id: str = "",
             root_task_id: str = "", limit: int = 100) -> list[dict]:
        """List matching Bots from oldest to newest, bounded to 1-500 rows."""
        filters = {"state": state, "pm_id": pm_id, "parent_bot_id": parent_bot_id,
                   "root_task_id": root_task_id}
        active = {key: value for key, value in filters.items() if value}
        where = " AND ".join(f"{key}=?" for key in active) or "1=1"
        rows = self.database._get_conn().execute(
            f"SELECT * FROM bots WHERE {where} ORDER BY created_at ASC, rowid ASC LIMIT ?",
            (*active.values(), max(1, min(500, limit)))).fetchall()
        return [dict(row) for row in rows]

    def _transition(self, bot_id: str, source: str, target: str, reason: str = "") -> dict:
        conn = self.database._get_conn()
        condition = "state != 'closed'" if target == "closed" else "state = ?"
        params = (bot_id,) if target == "closed" else (bot_id, source)
        with conn:
            updated = conn.execute(
                f"UPDATE bots SET state=?, updated_at=?, close_reason=? "
                f"WHERE bot_id=? AND {condition}",
                (target, time.time(), reason, *params))
            row = conn.execute("SELECT * FROM bots WHERE bot_id=?", (bot_id,)).fetchone()
            if updated.rowcount != 1:
                if row is None:
                    raise BotNotFound("Bot 不存在")
                if row["state"] == "closed":
                    raise BotConflict("Bot 已关闭")
                if row["state"] == "running":
                    raise BotConflict("Bot 正在运行")
                raise BotConflict("Bot 未在运行")
            bot = dict(row)
        print(f"[Bot] 状态变更: {bot_id} -> {target}", flush=True)
        return bot

    def start(self, bot_id: str) -> dict:
        """Atomically claim an idle Bot for one runner."""
        return self._transition(bot_id, "idle", "running")

    def finish(self, bot_id: str) -> dict:
        """Return a running Bot to idle."""
        return self._transition(bot_id, "running", "idle")

    def close(self, bot_id: str, reason: str = "") -> dict:
        """Permanently close an idle or running Bot and save its reason."""
        return self._transition(bot_id, "", "closed", reason)

    def children(self, bot_id: str) -> list[dict]:
        """Return all direct children, ordered by creation time."""
        rows = self.database._get_conn().execute(
            "SELECT * FROM bots WHERE parent_bot_id=? ORDER BY created_at ASC, rowid ASC",
            (bot_id,)).fetchall()
        return [dict(row) for row in rows]
