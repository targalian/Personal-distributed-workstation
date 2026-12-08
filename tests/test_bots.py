"""B1-bots schema upgrades, atomic lifecycle, persistence and guarded Station API."""

import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import lan_mesh.schema_upgrade as schema_upgrade
from lan_mesh import station_routes_common as common
from lan_mesh.bot_registry import BotConflict, BotNotFound, BotRegistry, migrate_bots
from lan_mesh.database import SCHEMA_VERSION, Database
from lan_mesh.station_api import create_station_router


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(Database, "backup", lambda self: "")
    monkeypatch.setattr(schema_upgrade, "backup_root", lambda: tmp_path / "snapshots")
    database = Database(str(tmp_path / "bots.sqlite3"))
    yield database
    database._get_conn().close()


@pytest.fixture
def registry(db):
    return BotRegistry(db)


def test_fresh_schema_and_indexes(db):
    assert SCHEMA_VERSION == 21
    assert db._get_schema_version(db._get_conn()) == 21
    assert [row[1] for row in db._get_conn().execute("PRAGMA table_info(bots)")] == [
        "bot_id", "root_task_id", "pm_id", "parent_bot_id", "name", "state",
        "close_reason", "approval_policy", "created_at", "updated_at", "previous_name"]
    indexes = {row[1] for row in db._get_conn().execute("PRAGMA index_list(bots)")}
    assert {"idx_bots_task", "idx_bots_parent", "uq_bots_owner_name"} <= indexes
    assert db.upgrade_backup_path is None


def test_v18_upgrade_preserves_data_and_snapshots(db):
    conn = db._get_conn()
    conn.execute("CREATE TABLE preserved (value TEXT)")
    conn.execute("INSERT INTO preserved VALUES ('old data')")
    conn.execute("DROP TABLE bots")
    conn.execute("UPDATE schema_meta SET value='18' WHERE key='version'")
    conn.commit()
    upgraded = Database(str(db.path))
    try:
        assert upgraded._get_schema_version(upgraded._get_conn()) == 21
        assert BotRegistry(upgraded).list() == []
        assert upgraded._get_conn().execute("SELECT value FROM preserved").fetchone()[0] == "old data"
        with sqlite3.connect(upgraded.upgrade_backup_path) as snapshot:
            assert snapshot.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()[0] == "18"
            assert snapshot.execute("SELECT value FROM preserved").fetchone()[0] == "old data"
            assert not snapshot.execute("SELECT name FROM sqlite_master WHERE name='bots'").fetchall()
    finally:
        upgraded._get_conn().close()


def test_migration_is_idempotent_and_does_not_commit():
    with sqlite3.connect(":memory:") as conn:
        conn.execute("BEGIN")
        migrate_bots(conn)
        migrate_bots(conn)
        assert conn.in_transaction
        conn.rollback()
        assert not conn.execute("SELECT name FROM sqlite_master WHERE name='bots'").fetchall()


def test_create_get_filters_and_children(registry):
    parent = registry.create("parent", root_task_id="task-a", pm_id="pm-a")
    child = registry.create("child", root_task_id="task-a", pm_id="pm-a",
                            parent_bot_id=parent["bot_id"], approval_policy="review")
    other = registry.create("other", root_task_id="task-b", pm_id="pm-b")
    assert re.fullmatch(r"bot_[0-9a-f]{12}", parent["bot_id"])
    assert parent["name"] == "parent" and parent["state"] == "idle"
    assert parent["created_at"] == parent["updated_at"] > 0
    assert parent["approval_policy"] == "never" and child["approval_policy"] == "review"
    assert registry.get(parent["bot_id"]) == parent
    assert registry.get("missing") is None
    assert registry.list(pm_id="pm-a") == [parent, child]
    assert registry.list(root_task_id="task-a") == [parent, child]
    assert registry.list(pm_id="pm-a", root_task_id="task-a", state="idle",
                         parent_bot_id=parent["bot_id"]) == [child]
    assert registry.list(parent_bot_id=parent["bot_id"]) == [child]
    assert registry.children(parent["bot_id"]) == [child]
    assert registry.children("missing") == []
    assert registry.list(limit=0) == [parent]
    assert registry.list(limit=1000) == [parent, child, other]


def test_list_and_children_order_is_deterministic_with_equal_timestamps(registry, monkeypatch):
    """Equal timestamps use insertion order even when Bot IDs sort in reverse."""
    monkeypatch.setattr("lan_mesh.bot_registry.time.time", lambda: 1700000000.0)
    monkeypatch.setattr("lan_mesh.bot_registry.uuid4", MagicMock(side_effect=[
        MagicMock(hex=char * 32) for char in ("f", "e", "d")]))
    parent = registry.create("parent")
    first = registry.create("first", parent_bot_id=parent["bot_id"])
    second = registry.create("second", parent_bot_id=parent["bot_id"])
    assert [bot["name"] for bot in registry.list()] == ["parent", "first", "second"]
    assert registry.list(limit=1)[0]["name"] == "parent"
    assert [bot["name"] for bot in registry.children(parent["bot_id"])] == ["first", "second"]


@pytest.mark.parametrize("name", ["", "   ", "x" * 65, "Bad_Name", "-lead-"])
def test_invalid_name(registry, name):
    with pytest.raises(ValueError):
        registry.create(name)
    assert registry.list() == []


def test_start_conflict_and_finish(registry):
    bot_id = registry.create("runner")["bot_id"]
    assert registry.start(bot_id)["state"] == "running"
    with pytest.raises(BotConflict, match="正在运行"):
        registry.start(bot_id)
    assert registry.get(bot_id)["state"] == "running"
    assert registry.finish(bot_id)["state"] == "idle"
    with pytest.raises(BotConflict):
        registry.finish(bot_id)


@pytest.mark.parametrize("running", [False, True])
def test_close_is_terminal(registry, running):
    bot_id = registry.create("close-me")["bot_id"]
    if running:
        registry.start(bot_id)
    closed = registry.close(bot_id, "done")
    assert closed["state"] == "closed" and closed["close_reason"] == "done"
    for action in (registry.start, registry.finish, registry.close):
        with pytest.raises(BotConflict, match="已关闭"):
            action(bot_id)
    assert registry.get(bot_id) == closed


@pytest.mark.parametrize("action", ["start", "finish", "close"])
def test_missing_transition(registry, action):
    with pytest.raises(BotNotFound):
        getattr(registry, action)("missing")


def test_concurrent_start_has_exactly_one_winner(registry, db):
    bot_id = registry.create("contended")["bot_id"]
    barrier = Barrier(4)

    def claim():
        try:
            barrier.wait(timeout=10)
            registry.start(bot_id)
            return "started"
        except BotConflict:
            return "conflict"
        finally:
            db._get_conn().close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: claim(), range(4)))
    assert results.count("started") == 1
    assert results.count("conflict") == 3
    assert registry.get(bot_id)["state"] == "running"


def test_state_persists_on_database_reopen(registry, db):
    bot_id = registry.create("persistent")["bot_id"]
    expected = registry.start(bot_id)
    reopened = Database(str(db.path))
    try:
        assert BotRegistry(reopened).get(bot_id) == expected
    finally:
        reopened._get_conn().close()


@pytest.fixture
def client(registry, monkeypatch):
    monkeypatch.setattr(common, "_bootstrap_mode", "strict")
    monkeypatch.setattr(common, "_mesh_auth_enabled", False)
    monkeypatch.setattr(common, "_mesh_auth_token", "test-mesh")
    monkeypatch.setattr(common, "_users_db", None)
    monkeypatch.setattr(common, "_users", {})
    monkeypatch.setattr(common, "_user_tokens", {})
    monkeypatch.setattr(common, "_API_KEY", "")
    monkeypatch.setattr(common, "_rate_limiter", common._RateLimiter(1000))
    common.configure_users([{"name": "Boss", "role": "boss", "token": "test-boss"}])
    controller = MagicMock()
    controller.bot_registry = registry
    controller.secretary_active = False
    controller.db.list_hosts.return_value = []
    app = FastAPI()
    app.middleware("http")(common.api_guard_middleware)
    app.include_router(create_station_router(controller))
    with TestClient(app) as test_client:
        yield test_client, controller


AUTH = {"Authorization": "Bearer test-boss"}


def test_http_crud_without_secretary_and_auth_guard(client):
    http, _ = client
    assert http.get("/api/bots").status_code == 401
    assert http.post("/api/bots", json={"name": "anonymous"}).status_code == 401
    response = http.post("/api/bots", json={"name": "http-bot", "pm_id": "pm"}, headers=AUTH)
    assert response.status_code == 201
    bot = response.json()["bot"]
    bot_id = bot["bot_id"]
    assert http.get(f"/api/bots/{bot_id}", headers=AUTH).json() == bot
    assert http.get("/api/bots", params={"pm_id": "pm"}, headers=AUTH).json() == {
        "bots": [bot], "total": 1}
    assert http.get("/api/bots", params={"root_task_id": "other"}, headers=AUTH).json()["total"] == 0
    closed = http.post(f"/api/bots/{bot_id}/close", json={"reason": "done"}, headers=AUTH)
    assert closed.status_code == 200
    assert closed.json()["bot"]["close_reason"] == "done"
    conflict = http.post(f"/api/bots/{bot_id}/close", json={}, headers=AUTH)
    assert conflict.status_code == 409 and conflict.json()["detail"] == "Bot 已关闭"
    assert http.get("/api/bots/missing", headers=AUTH).status_code == 404
    assert http.post("/api/bots/missing/close", json={}, headers=AUTH).status_code == 404


@pytest.mark.parametrize("name", ["", "   ", "x" * 65, "Bad_Name", "-lead-"])
def test_http_invalid_name(client, name):
    http, _ = client
    assert http.post("/api/bots", json={"name": name}, headers=AUTH).status_code == 422


def test_http_validation_and_missing_registry(client):
    http, controller = client
    assert http.get("/api/bots", params={"limit": 0}, headers=AUTH).status_code == 422
    assert http.get("/api/bots", params={"limit": 501}, headers=AUTH).status_code == 422
    assert http.post("/api/bots/missing/close", json={"reason": "x" * 4001}, headers=AUTH).status_code == 422
    controller.bot_registry = None
    for method, path, body in [("get", "/api/bots", None), ("get", "/api/bots/id", None),
                               ("post", "/api/bots", {"name": "ok"}),
                               ("post", "/api/bots/id/close", {})]:
        assert http.request(method, path, json=body, headers=AUTH).status_code == 503
