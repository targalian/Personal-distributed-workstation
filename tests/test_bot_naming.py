"""B2 Bot naming, path resolution, boss renaming and v20 naming-migration invariants.

B2 migrates v19 to v20; the earlier draft label v23 was dropped when the batch
took the next consecutive number (see docs/MIGRATIONS.md rule 4).
"""

import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lan_mesh import station_routes_common as common
from lan_mesh.bot_registry import (
    BotConflict, BotNotFound, BotRegistry, migrate_bots, migrate_bot_names,
)
from lan_mesh.station_routes_bots import build_bot_routes


@pytest.fixture
def conn():
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("BEGIN")
    migrate_bots(connection)
    migrate_bot_names(connection)
    connection.commit()
    yield connection
    connection.close()


@pytest.fixture
def registry(conn):
    return BotRegistry(SimpleNamespace(_get_conn=lambda: conn))


@pytest.fixture
def tree(registry):
    root = registry.create("lead")
    a = registry.create("a", parent_bot_id=root["bot_id"])
    b = registry.create("b", parent_bot_id=a["bot_id"])
    return root, a, b


@pytest.fixture
def http(registry, monkeypatch):
    for key, value in {"_bootstrap_mode": "strict", "_mesh_auth_enabled": False,
                       "_mesh_auth_token": "mesh-test", "_users_db": None,
                       "_users": {}, "_user_tokens": {}, "_API_KEY": "",
                       "_rate_limiter": common._RateLimiter(1000)}.items():
        monkeypatch.setattr(common, key, value)
    common.configure_users([
        {"name": "Boss", "role": "boss", "token": "boss-test"},
        {"name": "Viewer", "role": "viewer", "token": "viewer-test"},
    ])
    app = FastAPI()
    app.middleware("http")(common.api_guard_middleware)
    app.include_router(build_bot_routes(SimpleNamespace(bot_registry=registry)))
    with TestClient(app) as client:
        yield client


AUTH = {"Authorization": "Bearer boss-test"}


@pytest.mark.parametrize("name", ["a", "a-2", "0", "x" * 64])
def test_valid_names(registry, name):
    assert registry.create(name)["name"] == name


@pytest.mark.parametrize("name", ["Lead", "a_b", "-a", "a--b", "x" * 65, " a", ""])
def test_invalid_names(registry, name):
    with pytest.raises(ValueError):
        registry.create(name)


def test_scope_name_and_root_uniqueness(registry, tree):
    root, a, _ = tree
    with pytest.raises(BotConflict):
        registry.create("a", parent_bot_id=root["bot_id"])
    with pytest.raises(BotConflict):
        registry.create("other-root")
    assert registry.create("a", pm_id="pm-other")["pm_id"] == "pm-other"
    with pytest.raises(ValueError):
        registry.create("lead", parent_bot_id=a["bot_id"])
    with pytest.raises(BotConflict):
        registry.create("cross", pm_id="pm-other", parent_bot_id=a["bot_id"])


def test_paths_and_absolute_relative_resolve(registry, tree):
    for bot, path in zip(tree, ["lead", "lead/a", "lead/a/b"]):
        assert registry.path(bot["bot_id"]) == path
        assert registry.resolve("", path) == bot["bot_id"]
    assert registry.resolve("", "a") == tree[1]["bot_id"]
    assert registry.resolve("", "a/b") == tree[2]["bot_id"]
    for path in ["", "missing", "lead/a/missing", "lead//a", "lead/a/", "lead/a' OR 1=1--"]:
        assert registry.resolve("", path) is None
    assert registry.resolve("other", "lead") is None


def test_depth_limit_and_cycle(registry, conn, tree):
    parent = tree[-1]["bot_id"]
    for index in range(3, 17):
        conn.execute("INSERT INTO bots(bot_id,name,parent_bot_id) VALUES (?,?,?)",
                     (f"deep-{index}", f"n{index}", parent))
        parent = f"deep-{index}"
    conn.commit()
    assert registry.path("deep-15").startswith("lead/a/b/")
    with pytest.raises(BotConflict, match="Bot 层级异常"):
        registry.path(parent)
    with pytest.raises(BotConflict):
        registry.resolve("", "lead/a/b/" + "/".join(f"n{i}" for i in range(3, 17)))
    conn.execute("UPDATE bots SET parent_bot_id=? WHERE bot_id=?", (parent, tree[1]["bot_id"]))
    conn.commit()
    with pytest.raises(BotConflict, match="Bot 层级异常"):
        registry.path(tree[1]["bot_id"])


def test_rename_changes_descendant_paths_without_storing_paths(registry, conn, tree):
    root, a, b = tree
    old = registry.get(a["bot_id"])
    renamed = registry.rename(a["bot_id"], "b2")
    assert renamed["previous_name"] == "a"
    assert renamed["updated_at"] >= old["updated_at"]
    assert registry.resolve("", "lead/b2") == a["bot_id"]
    assert registry.resolve("", "lead/a") is None
    assert registry.path(b["bot_id"]) == "lead/b2/b"
    assert "path" not in {row[1] for row in conn.execute("PRAGMA table_info(bots)")}
    with pytest.raises(BotConflict):
        registry.rename(a["bot_id"], "b")
    with pytest.raises(BotConflict):
        registry.rename(root["bot_id"], "other")
    with pytest.raises(BotNotFound):
        registry.rename("missing", "new")
    assert registry.rename(root["bot_id"], "lead")["previous_name"] == ""


def test_latest_previous_name_and_parent_matching(registry, tree):
    _, a, _ = tree
    registry.rename(a["bot_id"], "b2")
    assert registry.renamed_path("", "lead/a") == "lead/b2"
    assert registry.renamed_path("", "a") == "lead/b2"
    assert registry.renamed_path("", "lead/b2/a") is None
    registry.rename(a["bot_id"], "b3")
    assert registry.renamed_path("", "lead/a") is None
    assert registry.renamed_path("", "lead/b2") == "lead/b3"


def test_http_resolve_and_old_path_hint(http, tree):
    bot_id = tree[1]["bot_id"]
    assert http.get("/api/bots/resolve").status_code == 401
    assert http.get("/api/bots/resolve", headers=AUTH).status_code == 422
    for name in ["a", "lead/a"]:
        response = http.get("/api/bots/resolve", params={"name": name}, headers=AUTH)
        assert response.status_code == 200
        assert response.json()["bot"]["bot_id"] == bot_id
        assert response.json()["path"] == "lead/a"
    assert http.patch(f"/api/bots/{bot_id}", json={"name": "b2"}, headers=AUTH).status_code == 200
    response = http.get("/api/bots/resolve", params={"name": "lead/a"}, headers=AUTH)
    assert response.status_code == 404
    assert "新路径为 lead/b2" in response.json()["detail"]
    assert http.get("/api/bots/resolve", params={"name": "lead/b2"}, headers=AUTH).status_code == 200
    http.patch(f"/api/bots/{bot_id}", json={"name": "b3"}, headers=AUTH)
    assert http.get("/api/bots/resolve", params={"name": "lead/a"}, headers=AUTH).json() == {
        "detail": "路径不存在"}


@pytest.mark.parametrize("authorization,status", [
    ("Bearer boss-test", 200), ("Bearer viewer-test", 403), ("", 401),
    ("Basic boss-test", 401), ("Bearer invalid", 401),
])
def test_http_rename_authorization(http, tree, authorization, status):
    response = http.patch(f"/api/bots/{tree[1]['bot_id']}", json={"name": "new"},
                          headers={"Authorization": authorization})
    assert response.status_code == status


def test_http_conflicts_missing_and_invalid(http, tree):
    root, a, _ = tree
    for bot_id, name, status in [(a["bot_id"], "b", 409), (root["bot_id"], "other", 409),
                                 ("missing", "ok", 404), (a["bot_id"], "Bad", 422),
                                 (a["bot_id"], "x" * 65, 422)]:
        assert http.patch(f"/api/bots/{bot_id}", json={"name": name}, headers=AUTH).status_code == status
    assert http.post("/api/bots", json={"name": "other"}, headers=AUTH).status_code == 409
    assert http.post("/api/bots", json={"name": "a", "parent_bot_id": root["bot_id"]},
                     headers=AUTH).status_code == 409
    assert http.post("/api/bots", json={"name": "Bad"}, headers=AUTH).status_code == 422


def test_v20_migration_dedup_is_reentrant_and_ties_use_rowid():
    with sqlite3.connect(":memory:") as conn:
        migrate_bots(conn)
        # Reverse IDs ensure rowid, rather than the primary key, breaks equal-time ties.
        for bot_id in ["z", "y", "x"]:
            conn.execute("INSERT INTO bots(bot_id,pm_id,name,created_at) VALUES (?,'pm','x',42)",
                         (bot_id,))
        conn.commit()
        conn.execute("BEGIN")
        migrate_bot_names(conn)
        snapshot = conn.execute("SELECT * FROM bots ORDER BY rowid").fetchall()
        assert [row[4] for row in snapshot] == ["x", "x-2", "x-3"]
        assert len(snapshot) == 3 and all(row[-1] == "" for row in snapshot)
        changes = conn.total_changes
        migrate_bot_names(conn)
        assert conn.total_changes == changes
        assert conn.execute("SELECT * FROM bots ORDER BY rowid").fetchall() == snapshot
        assert "previous_name" in {row[1] for row in conn.execute("PRAGMA table_info(bots)")}
        assert "uq_bots_owner_name" in {row[1] for row in conn.execute("PRAGMA index_list(bots)")}
        assert conn.in_transaction
        conn.rollback()
        assert "previous_name" not in {row[1] for row in conn.execute("PRAGMA table_info(bots)")}
        assert conn.execute("SELECT name FROM bots ORDER BY rowid").fetchall() == [("x",)] * 3


def test_migration_avoids_occupied_suffix_and_preserves_other_fields():
    with sqlite3.connect(":memory:") as conn:
        migrate_bots(conn)
        for bot_id, name, created in [("first", "x", 1), ("second", "x", 2),
                                      ("suffix", "x-2", 0)]:
            conn.execute("INSERT INTO bots(bot_id,name,created_at,updated_at) VALUES (?,?,?,99)",
                         (bot_id, name, created))
        migrate_bot_names(conn)
        assert conn.execute("SELECT bot_id,name,updated_at FROM bots ORDER BY rowid").fetchall() == [
            ("first", "x", 99), ("second", "x-3", 99), ("suffix", "x-2", 99)]


def test_route_checks_identity_even_without_global_guard(registry, tree, monkeypatch):
    monkeypatch.setattr(common, "resolve_role", lambda token: (
        {"role": "viewer"} if token == "viewer-only" else None))
    monkeypatch.setattr(common, "_mesh_auth_token", "")
    app = FastAPI()
    app.include_router(build_bot_routes(SimpleNamespace(bot_registry=registry)))
    with TestClient(app) as client:
        path = f"/api/bots/{tree[1]['bot_id']}"
        assert client.patch(path, json={"name": "new"}).status_code == 401
        assert client.patch(path, json={"name": "new"}, headers={
            "Authorization": "Basic viewer-only"}).status_code == 401
        assert client.patch(path, json={"name": "new"}, headers={
            "Authorization": "Bearer viewer-only"}).status_code == 403


def test_migration_created_at_precedes_rowid_and_preserves_scopes():
    with sqlite3.connect(":memory:") as conn:
        migrate_bots(conn)
        for bot_id, pm_id, created in [("later", "pm", 9), ("earliest", "pm", 1),
                                       ("local", "", 0)]:
            conn.execute("INSERT INTO bots(bot_id,pm_id,name,created_at) VALUES (?,?,'x',?)",
                         (bot_id, pm_id, created))
        migrate_bot_names(conn)
        assert conn.execute("SELECT bot_id,name FROM bots ORDER BY rowid").fetchall() == [
            ("later", "x-2"), ("earliest", "x"), ("local", "x")]


def test_v19_upgrade_to_v20_adds_naming_schema(tmp_path, monkeypatch):
    from lan_mesh import database, schema_upgrade

    monkeypatch.setattr(database.Database, "backup", lambda self: "")
    monkeypatch.setattr(schema_upgrade, "backup_root", lambda: tmp_path / "snapshots")
    path = tmp_path / "v19.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO schema_meta VALUES ('version', '19')")
        migrate_bots(conn)
        conn.execute("INSERT INTO bots(bot_id,pm_id,name) VALUES ('old','pm','legacy')")
    upgraded = database.Database(str(path))
    try:
        conn = upgraded._get_conn()
        assert database.SCHEMA_VERSION == 20
        assert upgraded._get_schema_version(conn) == 20
        assert "previous_name" in {row[1] for row in conn.execute("PRAGMA table_info(bots)")}
        indexes = {row[1]: row[2] for row in conn.execute("PRAGMA index_list(bots)")}
        assert indexes["uq_bots_owner_name"] == 1
        assert [row[2] for row in conn.execute("PRAGMA index_info(uq_bots_owner_name)")] == [
            "pm_id", "name"]
        assert conn.execute("SELECT name,previous_name FROM bots WHERE bot_id='old'").fetchone()[:] == (
            "legacy", "")
    finally:
        upgraded._get_conn().close()
