"""Station Bot persistence and atomic idle/running/closed state transitions."""

from __future__ import annotations

import re
import sqlite3
import time
from typing import Any
from uuid import uuid4

from .logger import get_logger
from .schema_upgrade import add_column, execute_schema

logger = get_logger("bot_registry")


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


def migrate_bot_names(conn: sqlite3.Connection) -> None:
    """Apply v23 without commit; 空串保留给本机作用域，任何真实 PM 不得使用空串。"""
    add_column(conn, "bots", "previous_name", "TEXT NOT NULL DEFAULT ''")
    rows = conn.execute(
        "SELECT rowid, pm_id, name FROM bots ORDER BY pm_id, name, created_at, rowid"
    ).fetchall()
    occupied = {(row[1], row[2]) for row in rows}
    seen = set()
    for rowid, pm_id, name in rows:
        key = (pm_id, name)
        if key not in seen:
            seen.add(key)
            continue
        suffix = 2
        while (pm_id, f"{name}-{suffix}") in occupied:
            suffix += 1
        replacement = f"{name}-{suffix}"
        conn.execute("UPDATE bots SET name=? WHERE rowid=?", (replacement, rowid))
        occupied.add((pm_id, replacement))
    execute_schema(conn, """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_bots_owner_name ON bots(pm_id, name);
    """)


def _validate_name(name: str) -> None:
    if not 1 <= len(name) <= 64 or re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name) is None:
        raise ValueError("Bot 名称须为 1–64 位小写字母、数字或单连字符分隔的名称")


class BotNotFound(Exception):
    """The requested Bot does not exist."""


class BotConflict(Exception):
    """The Bot state does not allow the requested transition."""


class BotRegistry:
    """Persist Bots; pm_id 空串保留给本机作用域，任何真实 PM 不得使用空串。"""

    def __init__(self, database: Any) -> None:
        self.database = database

    def create(self, name: str, root_task_id: str = "", pm_id: str = "",
               parent_bot_id: str = "", approval_policy: str = "never") -> dict:
        """Create an idle Bot with an independent identity."""
        _validate_name(name)
        if parent_bot_id and name == "lead":
            raise ValueError("lead 保留给根 Bot")
        bot_id = "bot_" + uuid4().hex[:12]
        now = time.time()
        conn = self.database._get_conn()
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if not parent_bot_id and conn.execute(
                    "SELECT 1 FROM bots WHERE pm_id=? AND parent_bot_id=''", (pm_id,)
                ).fetchone():
                    raise BotConflict("同作用域只能有一个根 Bot")
                if parent_bot_id:
                    parent = self.get(parent_bot_id)
                    if parent is None or parent["pm_id"] != pm_id:
                        raise BotConflict("父 Bot 必须存在且属于同一作用域")
                conn.execute(
                    "INSERT INTO bots (bot_id, root_task_id, pm_id, parent_bot_id, "
                    "name, approval_policy, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                    (bot_id, root_task_id, pm_id, parent_bot_id, name, approval_policy, now, now))
                bot = dict(conn.execute("SELECT * FROM bots WHERE bot_id=?", (bot_id,)).fetchone())
        except sqlite3.IntegrityError as exc:
            raise BotConflict("同作用域 Bot 名称已存在") from exc
        print(f"[Bot] 已创建: {bot_id} idle", flush=True)
        return bot

    def get(self, bot_id: str) -> dict | None:
        """Return Bot metadata, or None when absent."""
        row = self.database._get_conn().execute(
            "SELECT * FROM bots WHERE bot_id=?", (bot_id,)).fetchone()
        return dict(row) if row is not None else None

    def path(self, bot_id: str) -> str:
        """Compute the current path with at most 16 Bots; detect broken ancestry and cycles."""
        names, seen = [], set()
        bot = self.get(bot_id)
        if bot is None:
            raise BotNotFound("Bot 不存在")
        scope = bot["pm_id"]
        while bot is not None:
            if bot["bot_id"] in seen or len(seen) >= 16 or bot["pm_id"] != scope:
                raise BotConflict("Bot 层级异常")
            seen.add(bot["bot_id"])
            if not bot["parent_bot_id"]:
                return "/".join(["lead", *reversed(names)])
            names.append(bot["name"])
            bot = self.get(bot["parent_bot_id"])
        raise BotConflict("Bot 层级异常")

    def resolve(self, pm_id: str, path: str) -> str | None:
        """Resolve absolute or root-relative paths within one scope to a Bot ID."""
        segments = path.split("/")
        if segments[0] == "lead":
            segments = segments[1:]
        if any(not segment for segment in segments):
            return None
        conn = self.database._get_conn()
        roots = conn.execute(
            "SELECT bot_id FROM bots WHERE pm_id=? AND parent_bot_id=''", (pm_id,)
        ).fetchall()
        if len(roots) > 1:
            raise BotConflict("Bot 层级异常")
        if not roots:
            return None
        bot_id = roots[0][0]
        for segment in segments:
            row = conn.execute(
                "SELECT bot_id FROM bots WHERE pm_id=? AND parent_bot_id=? AND name=?",
                (pm_id, bot_id, segment)).fetchone()
            if row is None:
                return None
            bot_id = row[0]
        self.path(bot_id)
        return bot_id

    def renamed_path(self, pm_id: str, path: str) -> str | None:
        """Suggest only the latest old leaf name when its current parent path matches."""
        parent_path, _, previous = path.rpartition("/")
        parent_id = self.resolve(pm_id, parent_path or "lead")
        if parent_id is None or not previous:
            return None
        rows = self.database._get_conn().execute(
            "SELECT bot_id FROM bots WHERE pm_id=? AND parent_bot_id=? AND previous_name=? "
            "ORDER BY updated_at DESC, rowid DESC", (pm_id, parent_id, previous)).fetchall()
        return self.path(rows[0][0]) if rows else None

    def rename(self, bot_id: str, new_name: str) -> dict:
        """Rename atomically, preserving only the most recent previous name."""
        _validate_name(new_name)
        conn = self.database._get_conn()
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                bot = self.get(bot_id)
                if bot is None:
                    raise BotNotFound("Bot 不存在")
                if not bot["parent_bot_id"] and new_name != "lead":
                    raise BotConflict("根 Bot 只能叫 lead")
                if bot["parent_bot_id"] and new_name == "lead":
                    raise ValueError("lead 保留给根 Bot")
                if bot["name"] != new_name:
                    conn.execute(
                        "UPDATE bots SET name=?, previous_name=?, updated_at=? WHERE bot_id=?",
                        (new_name, bot["name"], time.time(), bot_id))
                result = self.get(bot_id)
        except sqlite3.IntegrityError as exc:
            raise BotConflict("同作用域 Bot 名称已存在") from exc
        print(f"[Bot] 已改名: {bot_id} -> {new_name}", flush=True)
        return result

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

    def recover(self) -> list[dict]:
        """把遗留 running 的 Bot 回落到 idle；幂等，返回被恢复的行。"""
        conn = self.database._get_conn()
        rows = conn.execute("SELECT bot_id FROM bots WHERE state='running'").fetchall()
        recovered = []
        for row in rows:
            bot_id = row["bot_id"]
            try:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    updated = conn.execute(
                        "UPDATE bots SET state='idle' WHERE bot_id=? AND state='running'",
                        (bot_id,))
                    bot = self.get(bot_id) if updated.rowcount == 1 else None
                if bot is not None:
                    recovered.append(bot)
                    logger.info("[Bot] 冷恢复: %s running -> idle", bot_id)
            except Exception as exc:
                logger.warning("[Bot] WARN 冷恢复失败 bot_id=%s: %s", bot_id, exc)
        return recovered

    def _transition(self, bot_id: str, source: str, target: str, reason: str = "") -> dict:
        conn = self.database._get_conn()
        condition = "state != 'closed'" if target == "closed" else "state = ?"
        params = (bot_id,) if target == "closed" else (bot_id, source)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self.get(bot_id)
            eligible = current is not None and (
                current["state"] != "closed" if target == "closed"
                else current["state"] == source)
            if eligible and target in {"idle", "closed"}:
                if any(child["state"] == "running" for child in self.children(bot_id)):
                    raise BotConflict("子 Bot 未结算")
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
