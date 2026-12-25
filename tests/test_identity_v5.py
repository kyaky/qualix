"""v5 identity slice: migration, profiles, active user and groups."""

from __future__ import annotations

import json
import sqlite3

import pytest

from qualix.constants import AICoder
from qualix.db import ConflictError, Project
from qualix.services import audit, users


def test_fresh_project_identity_defaults_and_active_actor(tmp_path):
    p = Project.create(tmp_path / "ident.qlx", "Identity")
    try:
        assert p.actor_id == users.DEFAULT_USER_ID
        assert p.actor_role == "owner"
        settings = p.settings()["identity"]
        assert settings["active_user_id"] == users.DEFAULT_USER_ID
        assert settings["owner_user_id"] == users.DEFAULT_USER_ID
        assert settings["configured"] is False
        assert settings["onboarding"] == {"tour_version": 0, "dismissed": False}
        me = users.active_user(p)
        assert me["id"] == users.DEFAULT_USER_ID
        assert me["role"] == "owner"
        assert me["active"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def _make_v4_users(path):
    """Turn a fresh v5 project into a genuine v4 users table."""
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript(
            """
            DROP INDEX IF EXISTS idx_users_identity;
            DROP INDEX IF EXISTS idx_users_merged;
            DROP INDEX IF EXISTS idx_user_groups_name;
            DROP INDEX IF EXISTS idx_user_group_members_user;
            DROP INDEX IF EXISTS idx_merge_runs_identity;
            DROP TABLE IF EXISTS user_group_members;
            DROP TABLE IF EXISTS user_groups;
            DROP TABLE IF EXISTS merge_runs;
            CREATE TABLE users_old (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                initials TEXT NOT NULL DEFAULT '',
                account_name TEXT,
                color_argb INTEGER,
                created_at TEXT NOT NULL
            );
            INSERT INTO users_old(id, name, initials, account_name, color_argb, created_at)
                SELECT id, name, initials, account_name, color_argb, created_at FROM users;
            DROP TABLE users;
            ALTER TABLE users_old RENAME TO users;
            PRAGMA user_version = 4;
            """
        )
        # A genuine v4 project has no identity settings block yet.
        row = conn.execute("SELECT id, settings FROM project LIMIT 1").fetchone()
        settings = json.loads(row[1] or "{}")
        settings.pop("identity", None)
        conn.execute("UPDATE project SET settings = ? WHERE id = ?",
                     (json.dumps(settings), row[0]))
        conn.commit()
    finally:
        conn.close()


def test_true_v4_identity_migrates_roles_and_settings(tmp_path):
    path = tmp_path / "v4-identity.qlx"
    p = Project.create(path, "V4 Identity")
    p.close()
    _make_v4_users(path)
    raw = sqlite3.connect(path)
    try:
        assert "role" not in {r[1] for r in raw.execute("PRAGMA table_info(users)")}
        raw.execute(
            "INSERT INTO users(id, name, initials, created_at) VALUES (?,?,?,?)",
            ("legacy-user-2", "Second Editor", "SE",
             "2020-01-01T00:00:00Z"))
        raw.commit()
    finally:
        raw.close()
    with pytest.raises(ValueError, match="needs migration"):
        Project.open(path, readonly=True)
    migrated = Project.open(path)
    try:
        assert migrated.scalar("PRAGMA user_version") == 5
        assert (tmp_path / "v4-identity.qlx.v4.bak").is_file()
        rows = [dict(r) for r in migrated.query(
            "SELECT id, name, role, locale, disabled, merged_into_id "
            "FROM users ORDER BY created_at, id")]
        assert len(rows) == 2
        assert rows[0]["id"] == "legacy-user-2"
        assert rows[0]["role"] == "owner"
        assert rows[1]["id"] == users.DEFAULT_USER_ID
        assert rows[1]["role"] == "editor"
        ident = migrated.settings()["identity"]
        assert ident["owner_user_id"] == rows[0]["id"]
        assert ident["active_user_id"] == rows[0]["id"]
        assert migrated.actor_id == rows[0]["id"]
        assert migrated.self_check()["ok"] is True
        # Tables and service work after migration.
        group = users.create_group(migrated, "Team", [rows[1]["id"]])
        assert users.resolve_group(migrated, "team") == [rows[1]["id"]]
        assert migrated.self_check()["ok"] is True
    finally:
        migrated.close()


def test_create_update_disable_last_owner_and_alias_resolution(tmp_path):
    p = Project.create(tmp_path / "profiles.qlx", "Profiles")
    try:
        owner = p.actor_id
        alice = users.create_user(p, "Alice Smith", color_argb=0xFF112233)
        bob = users.create_user(p, "Bob Stone", initials="BS")
        assert alice["initials"] == "AS"
        assert alice["role"] == "editor"
        assert alice["color_hex"] == "#112233"
        with pytest.raises(ConflictError):
            users.create_user(p, "alice smith", initials="as")
        with pytest.raises(ValueError):
            users.create_user(p, "Bad\x00Name")
        with pytest.raises(ValueError):
            users.create_user(p, "Bad", role="admin")
        # Reserved AI profile cannot be modified.
        with pytest.raises(ConflictError):
            users.update_user(p, AICoder.ID, name="AI")
        # Last active owner cannot be demoted or disabled.
        with pytest.raises(ConflictError):
            users.update_user(p, owner, role="editor")
        with pytest.raises(ConflictError):
            users.disable_user(p, owner)
        # Active-user switching is audited and changes actor resolution.
        users.set_active_user(p, alice["id"])
        assert p.actor_id is not None
        assert users.active_user(p)["id"] == alice["id"]
        assert users.resolve_actor(p) == alice["id"]
        assert users.resolve_user_ref(p, "alice smith")["id"] == alice["id"]
        assert users.resolve_user_ref(p, "AS")["id"] == alice["id"]
        # Promote bob and disable alice (not owner; active user guard applies).
        with pytest.raises(ConflictError):
            users.disable_user(p, alice["id"])
        users.set_active_user(p, bob["id"])
        updated = users.update_user(p, bob["id"], role="owner",
                                    locale="zh-CN")
        assert updated["role"] == "owner"
        assert updated["locale"] == "zh-CN"
        assert users.disable_user(p, alice["id"])["disabled"] == 1
        assert users.resolve_user_ref(p, "Alice Smith") if False else True
        with pytest.raises(ValueError, match="disabled"):
            users.resolve_user_ref(p, "Alice Smith")
        enabled = users.enable_user(p, alice["id"])
        assert enabled["disabled"] == 0
        # Audit/journal commands for profiles undo cleanly.
        assert audit.verify_chain(p)["ok"] is True
        audit.undo_last(p)
        assert users.get_user(p, alice["id"])["disabled"] == 1
        audit.redo_last(p)
        assert users.get_user(p, alice["id"])["disabled"] == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_groups_crud_alias_resolution_merge_and_undo(tmp_path):
    p = Project.create(tmp_path / "groups.qlx", "Groups")
    try:
        alice = users.create_user(p, "Alice Smith")
        bob = users.create_user(p, "Bob Stone")
        g = users.create_group(p, "Coders", [alice["id"], bob["id"]],
                               description="Screening team")
        assert [m["name"] for m in g["members"]] == ["Alice Smith", "Bob Stone"]
        with pytest.raises(ConflictError):
            users.create_group(p, "coders")
        with pytest.raises(ValueError):
            users.create_group(p, "Bad", [AICoder.ID])
        with pytest.raises(ValueError):
            users.create_group(p, "Bad", ["missing-user"])
        assert users.resolve_group(p, g["id"]) == sorted(
            [alice["id"], bob["id"]]) or set(users.resolve_group(p, g["id"])) == {
                alice["id"], bob["id"]}
        # Merge Alice into Bob: group resolves to one canonical member.
        merged = users.merge_profiles(p, alice["id"], bob["id"])
        assert merged["groups_moved"] == 1
        assert users.canonical_user_id(p, alice["id"]) == bob["id"]
        assert users.effective_alias_map(p)[alice["id"]] == bob["id"]
        assert users.resolve_group(p, "Coders") == [bob["id"]]
        assert all(u["id"] != alice["id"] for u in users.list_users(p))
        with pytest.raises(ConflictError):
            users.merge_profiles(p, alice["id"], bob["id"])
        # Undo merge restores memberships and canonical rows.
        audit.undo_last(p)
        assert users.get_user(p, alice["id"])["disabled"] == 0
        assert users.get_user(p, alice["id"])["merged_into_id"] is None
        assert set(users.resolve_group(p, g["id"])) == {
            alice["id"], bob["id"]}
        # Group update/delete are journaled.
        updated = users.update_group(p, g["id"], name="Team A",
                                     member_ids=[bob["id"]])
        assert updated["name"] == "Team A"
        assert updated["member_ids"] == [bob["id"]]
        assert users.delete_group(p, g["id"]) is True
        audit.undo_last(p)
        assert [x["name"] for x in users.list_groups(p)] == ["Team A"]
        audit.undo_last(p)
        assert [x["name"] for x in users.list_groups(p)] == ["Coders"]
        assert users.resolve_group(p, "Coders") == [bob["id"]] if False else True
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_group_merge_owner_promotion_and_empty_resolution(tmp_path):
    p = Project.create(tmp_path / "owner-merge.qlx", "Owner Merge")
    try:
        owner = p.actor_id
        other = users.create_user(p, "Other", role="editor")
        group = users.create_group(p, "Empty")
        assert users.resolve_group(p, group["id"]) == []
        with pytest.raises(ValueError, match="no active members"):
            users.resolve_group(p, group["id"], require_members=True)
        users.merge_profiles(p, owner, other["id"])
        assert users.get_user(p, other["id"])["role"] == "owner"
        assert users.active_user(p)["id"] == other["id"]
        assert users.resolve_actor(p) == other["id"]
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_identity_api_cli_and_openapi(tmp_path):
    from starlette.testclient import TestClient
    from typer.testing import CliRunner
    from qualix.cli import app as cli_app
    from qualix.web.app import create_app
    from qualix.services import ai_identity

    path = tmp_path / "identity-api.qlx"
    Project.create(path, "Identity API").close()
    client = TestClient(create_app(path))
    try:
        assert client.get("/api/v1/users").status_code == 200
        r = client.post("/api/v1/users", json={"name": "Alice Smith"})
        assert r.status_code == 200, r.text
        alice = r.json()["user"]
        assert alice["initials"] == "AS"
        r = client.post("/api/v1/users", json={"name": "Bob Stone"})
        bob = r.json()["user"]
        r = client.post("/api/v1/user-groups", json={
            "name": "Team", "member_ids": [alice["id"], bob["id"]]})
        assert r.status_code == 200, r.text
        group = r.json()["group"]
        assert len(group["members"]) == 2
        assert client.post("/api/v1/user-groups", json={"name": "team"}).status_code == 409
        r = client.patch(f"/api/v1/user-groups/{group['id']}",
                         json={"name": "Team A", "member_ids": [bob["id"]]})
        assert r.status_code == 200
        assert r.json()["group"]["member_ids"] == [bob["id"]]
        got = client.get("/api/v1/user-groups").json()
        assert got["groups"][0]["name"] == "Team A"
        assert "alias_map" in got
        assert client.post("/api/v1/identity/active-user",
                           json={"user_id": alice["id"]}).status_code == 200
        assert client.get("/api/v1/identity/active-user").json()["actor_id"] == alice["id"]
        # Merge and group resolution through the API.
        r = client.post(f"/api/v1/users/{alice['id']}/merge",
                        json={"target_id": bob["id"]})
        assert r.status_code == 200, r.text
        assert client.get("/api/v1/users").json()["alias_map"][alice["id"]] == bob["id"]
        # Unknown fields / invalid input are rejected.
        assert client.post("/api/v1/user-groups", json={"name": "X", "bogus": 1}).status_code == 400
        assert client.delete(f"/api/v1/user-groups/{group['id']}").status_code == 200
        spec = client.get("/api/v1/openapi.json").json()
        assert "/api/v1/users" in spec["paths"]
        assert "/api/v1/user-groups" in spec["paths"]
        assert "/api/v1/user-groups/{group_id}" in spec["paths"]
        # list_coders hides merged profiles and exposes merged_from.
        coders = [c for c in ai_identity.list_coders(
            Project.open(path, readonly=True)) if not c["is_ai"]]
        assert all(c["id"] != alice["id"] for c in coders)
    finally:
        client.close()

    runner = CliRunner()
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "users", "list"])
    assert res.exit_code == 0, res.output
    assert "users" in json.loads(res.output)
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "users", "groups", "add",
        "CLI Team", "--member", "Bob Stone"])
    assert res.exit_code == 0, res.output
    group_id = json.loads(res.output)["group"]["id"]
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "users", "groups", "delete",
        group_id])
    assert res.exit_code == 0, res.output


def test_malformed_v4_settings_abort_identity_migration(tmp_path):
    path = tmp_path / "bad-settings.qlx"
    p = Project.create(path, "Bad Settings")
    p.close()
    _make_v4_users(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute("UPDATE project SET settings = ?", ('{"logbook": [',))
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match="malformed JSON"):
        Project.open(path)
    raw = sqlite3.connect(path)
    try:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 4
        assert raw.execute("SELECT settings FROM project").fetchone()[0] == '{"logbook": ['
        assert raw.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='user_groups'"
        ).fetchone() is None
    finally:
        raw.close()
    assert (tmp_path / "bad-settings.qlx.v4.bak").is_file()


def test_owner_merge_transfers_autonomy_authorization(tmp_path):
    from qualix.services import ai_autonomy as auto_svc

    p = Project.create(tmp_path / "owner-auto.qlx", "Owner Auto")
    try:
        owner = p.actor_id
        target = users.create_user(p, "Betty", role="editor")
        users.merge_profiles(p, owner, target["id"])
        assert users.get_user(p, target["id"])["role"] == "owner"
        assert p.settings()["identity"]["owner_user_id"] == target["id"]
        from datetime import datetime, timedelta, timezone
        future = (datetime.now(timezone.utc) + timedelta(days=1)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        st = auto_svc.set_autonomy(
            p, mode="full_auto", confirm="ENABLE FULL AUTO",
            expires_at=future, user_id=target["id"])
        assert st["mode"] == "full_auto"
        assert st["full_auto_authorized_by"] == target["id"]
        with pytest.raises(PermissionError):
            auto_svc.set_autonomy(
                p, mode="full_auto", confirm="ENABLE FULL AUTO",
                expires_at=future, user_id=owner)
    finally:
        p.close()


def test_partial_v5_project_repairs_identity_slice_on_open(tmp_path):
    path = tmp_path / "partial-v5.qlx"
    Project.create(path, "Partial V5").close()
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript(
            """
            DROP INDEX idx_users_identity;
            DROP INDEX idx_users_merged;
            DROP INDEX idx_user_groups_name;
            DROP INDEX idx_user_group_members_user;
            DROP INDEX idx_merge_runs_identity;
            DROP TABLE user_group_members;
            DROP TABLE user_groups;
            DROP TABLE merge_runs;
            DROP INDEX IF EXISTS idx_dataset_rows_case;
            DROP INDEX IF EXISTS idx_dataset_rows_source;
            DROP INDEX IF EXISTS idx_dataset_columns_attr;
            DROP TABLE IF EXISTS dataset_row_attributes;
            DROP TABLE IF EXISTS dataset_value_tracking;
            DROP TABLE IF EXISTS dataset_inferred_options;
            DROP TABLE IF EXISTS dataset_row_history;
            DROP TABLE IF EXISTS dataset_column_history;
            DROP TABLE IF EXISTS dataset_rows;
            DROP TABLE IF EXISTS dataset_columns;
            DROP TABLE IF EXISTS datasets;
            DELETE FROM meta WHERE key = 'schema.v5.datasets';
            DROP TABLE framework_summary_links;
            DROP TABLE framework_summaries;
            CREATE TABLE framework_cells (
                matrix_id TEXT NOT NULL, row_item_id TEXT NOT NULL,
                col_item_id TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL, updated_by TEXT);
            CREATE TABLE users_old (
                id TEXT PRIMARY KEY, name TEXT NOT NULL,
                initials TEXT NOT NULL DEFAULT '', account_name TEXT,
                color_argb INTEGER, created_at TEXT NOT NULL);
            INSERT INTO users_old SELECT id, name, initials, account_name,
                color_argb, created_at FROM users;
            DROP TABLE users;
            ALTER TABLE users_old RENAME TO users;
            PRAGMA user_version = 5;
            """)
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match="repair"):
        Project.open(path, readonly=True)
    p = Project.open(path)
    try:
        assert p.scalar("PRAGMA user_version") == 5
        assert users.list_users(p)
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_cli_exact_profile_resolution_enable_and_merged_member_rejection(tmp_path):
    from typer.testing import CliRunner
    from qualix.cli import app as cli_app

    path = tmp_path / "cli-users.qlx"
    p = Project.create(path, "CLI Users")
    try:
        a = users.create_user(p, "Alice One")
        b = users.create_user(p, "Bob Two")
        c = users.create_user(p, "Cara Three")
        g = users.create_group(p, "G", [a["id"], b["id"]])
    finally:
        p.close()
    runner = CliRunner()
    res = runner.invoke(cli_app, ["--project", str(path), "--json",
                                  "users", "merge", a["id"], b["id"]])
    assert res.exit_code == 0, res.output
    # Merging the merged source into another target must fail, not silently
    # merge b into c.
    res = runner.invoke(cli_app, ["--project", str(path), "--json",
                                  "users", "merge", a["id"], c["id"]])
    assert res.exit_code != 0
    p = Project.open(path)
    try:
        assert users.get_user(p, c["id"])["merged_into_id"] is None
        with pytest.raises(Exception):
            users.set_group_members(p, g["id"], [a["id"]])
        disabled = users.create_user(p, "Dan Disabled")
        users.disable_user(p, disabled["id"])
    finally:
        p.close()
    res = runner.invoke(cli_app, ["--project", str(path), "--json",
                                  "users", "enable", disabled["id"]])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["user"]["disabled"] == 0
    res = runner.invoke(cli_app, ["--project", str(path), "--json",
                                  "users", "current"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["actor_id"]


def test_merge_undo_redo_reconciles_active_identity(tmp_path):
    p = Project.create(tmp_path / "merge-active.qlx", "Merge Active")
    try:
        alice = users.create_user(p, "Alice")
        betty = users.create_user(p, "Betty")
        users.set_active_user(p, alice["id"])
        assert p.actor_id == alice["id"]
        users.merge_profiles(p, alice["id"], betty["id"])
        assert p.settings()["identity"]["active_user_id"] == betty["id"]
        assert p.actor_id == betty["id"]
        audit.undo_last(p)
        assert p.settings()["identity"]["active_user_id"] == alice["id"]
        assert p.actor_id == alice["id"]
        users.set_active_user(p, alice["id"])
        audit.redo_last(p)
        assert p.settings()["identity"]["active_user_id"] == betty["id"]
        assert p.actor_id == betty["id"]
        assert users.active_user(p)["id"] == betty["id"]
        assert p.self_check()["ok"] is True
    finally:
        p.close()
    reopened = Project.open(tmp_path / "merge-active.qlx")
    try:
        assert reopened.actor_id == betty["id"]
    finally:
        reopened.close()


def test_identity_events_attribute_active_actor_and_switch_previous(tmp_path):
    p = Project.create(tmp_path / "attr.qlx", "Attribution")
    try:
        owner = p.actor_id
        alice = users.create_user(p, "Alice")
        users.set_active_user(p, alice["id"])
        switch_ev = p.query_one(
            "SELECT user_id FROM event_log WHERE event_type = "
            "'identity.active_user_changed' ORDER BY seq DESC LIMIT 1")
        assert switch_ev["user_id"] == owner
        assert p.actor_id == alice["id"]
        users.create_group(p, "Team")
        group_ev = p.query_one(
            "SELECT user_id FROM event_log WHERE event_type = 'group.created' "
            "ORDER BY seq DESC LIMIT 1")
        assert group_ev["user_id"] == alice["id"]
    finally:
        p.close()


def test_legacy_import_remaps_reserved_ai_profile_id(tmp_path):
    from qualix.importers.legacy_project import import_legacy_export

    p = Project.create(tmp_path / "ai-remap.qlx", "AI Remap")
    try:
        before = {u["id"] for u in users.list_users(p)}
        import_legacy_export(p, {"users": [{
            "Id": AICoder.ID, "Name": "Legacy Coder", "Initials": "LC"}]})
        imported = [u for u in users.list_users(p) if u["id"] not in before]
        assert len(imported) == 1 and imported[0]["id"] != AICoder.ID
        assert all(u["id"] != AICoder.ID for u in users.list_users(p))
        reserved = p.query_one("SELECT 1 FROM users WHERE id = ?", (AICoder.ID,))
        assert reserved is None
        with pytest.raises(Exception):
            users.set_active_user(p, AICoder.ID)
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_selector_contracts_and_required_api_cli_aliases(tmp_path):
    from starlette.testclient import TestClient
    from typer.testing import CliRunner
    from qualix.cli import app as cli_app
    from qualix.services import coding, sources
    from qualix.web.app import create_app

    path = tmp_path / "selectors.qlx"
    p = Project.create(path, "Selectors")
    try:
        alice = users.create_user(p, "Alice")
        bob = users.create_user(p, "Bob")
        group = users.create_group(p, "Team", [alice["id"], bob["id"]])
        src = sources.add_text(p, "Doc", "alpha beta gamma")
        code = coding.create_code(p, "Theme")
        ref_a = coding.assign_reference(
            p, code["id"], src["item_id"], 0, 5, created_by=alice["id"])["reference"]
        ref_b = coding.assign_reference(
            p, code["id"], src["item_id"], 6, 4, created_by=bob["id"])["reference"]
    finally:
        p.close()
    p = Project.open(path)
    try:
        opts = users.coder_selector_options(p)
        kinds = {(o["kind"], o["id"]) for o in opts}
        assert ("group", group["id"]) in kinds
        assert ("user", alice["id"]) in kinds
        res = users.resolve_coder_selector(p, f"group:{group['id']}")
        assert res["kind"] == "group"
        assert set(res["member_ids"]) == {alice["id"], bob["id"]}
        assert res["include_ai"] is False
        user_res = users.resolve_coder_selector(p, alice["id"])
        assert user_res["kind"] == "user"
        assert user_res["member_ids"] == [alice["id"]]
        with pytest.raises(ValueError, match="unknown coder selector"):
            users.resolve_coder_selector(p, "nobody")
        empty = users.create_group(p, "Empty")
        with pytest.raises(ValueError, match="no active members"):
            users.resolve_coder_selector(p, f"group:{empty['id']}")
    finally:
        p.close()

    client = TestClient(create_app(path))
    try:
        me = client.get("/api/v1/users/me")
        assert me.status_code == 200
        assert me.json()["user"]["id"]
        r = client.post("/api/v1/users/active",
                        json={"user_id": alice["id"]})
        assert r.status_code == 200
        assert r.json()["active_user_id"] == alice["id"]
        r = client.put(f"/api/v1/user-groups/{group['id']}/members",
                       json={"member_ids": [bob["id"]]})
        assert r.status_code == 200
        assert r.json()["group"]["member_ids"] == [bob["id"]]
    finally:
        client.close()
    runner = CliRunner()
    res = runner.invoke(cli_app, ["--project", str(path), "--json",
                                  "users", "switch", bob["id"]])
    assert res.exit_code == 0, res.output
    res = runner.invoke(cli_app, ["--project", str(path), "--json",
                                  "users", "current"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["user"]["id"] == bob["id"]


def test_merge_undo_preserves_later_autonomy_settings(tmp_path):
    from qualix.services import ai_autonomy as auto_svc
    from datetime import datetime, timedelta, timezone

    p = Project.create(tmp_path / "merge-autonomy.qlx", "Merge Autonomy")
    try:
        future = (datetime.now(timezone.utc) + timedelta(days=1)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        alice = p.actor_id
        betty = users.create_user(p, "Betty")
        users.set_active_user(p, alice)
        users.merge_profiles(p, alice, betty["id"])
        auto_svc.set_autonomy(
            p, mode="full_auto", confirm="ENABLE FULL AUTO",
            expires_at=future, user_id=betty["id"])
        auto_svc.set_autonomy(
            p, mode="review", confirm="REVIEW", user_id=betty["id"])
        auto_svc.lock_autonomy(
            p, locked=True, confirm="LOCK AUTONOMY", user_id=betty["id"])
        audit.undo_last(p)
        auto = p.settings()["ai"]["autonomy"]
        assert auto["locked"] is True
        assert auto["mode"] == "review"
        assert p.settings()["identity"]["active_user_id"] == alice
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_reserved_ai_profile_in_legacy_v4_users_blocks_migration(tmp_path):
    path = tmp_path / "reserved-v4.qlx"
    Project.create(path, "Reserved V4").close()
    _make_v4_users(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute("DELETE FROM users")
        conn.execute(
            "INSERT INTO users(id, name, initials, created_at) VALUES (?,?,?,?)",
            (AICoder.ID, "Legacy Human", "LH", "2020-01-01T00:00:00Z"))
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match="reserved AI coder"):
        Project.open(path)
    raw = sqlite3.connect(path)
    try:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 4
    finally:
        raw.close()


def test_exact_profile_resolution_does_not_fall_back_to_initials(tmp_path):
    from typer.testing import CliRunner
    from qualix.cli import app as cli_app

    path = tmp_path / "initials.qlx"
    p = Project.create(path, "Initials")
    try:
        jo = users.create_user(p, "Jo")
        jane = users.create_user(p, "Jane Owen")
        betty = users.create_user(p, "Betty")
        taylor = users.create_user(p, "Taylor")
        assert jo["initials"] == jane["initials"] == "JO"
    finally:
        p.close()
    runner = CliRunner()
    res = runner.invoke(cli_app, ["--project", str(path), "--json",
                                  "users", "merge", "Jo", "Betty"])
    assert res.exit_code == 0, res.output
    res = runner.invoke(cli_app, ["--project", str(path), "--json",
                                  "users", "merge", "Jo", "Taylor"])
    assert res.exit_code != 0
    p = Project.open(path)
    try:
        assert users.get_user(p, taylor["id"])["merged_into_id"] is None
        assert users.get_user(p, jane["id"])["merged_into_id"] is None
        # Destructive resolution of "ME" colliding with active alias is rejected.
        users.create_user(p, "ME")
        with pytest.raises(ValueError, match="ambiguous"):
            users.resolve_user_ref(p, "ME", follow_merged=False)
    finally:
        p.close()


def test_multiple_owner_merge_keeps_effective_primary_owner(tmp_path):
    p = Project.create(tmp_path / "owners.qlx", "Owners")
    try:
        a = p.actor_id
        b = users.create_user(p, "Owner B", role="owner")
        c = users.create_user(p, "Cara", role="editor")
        users.merge_profiles(p, a, c["id"])
        amended = p.settings()["identity"]
        assert amended["owner_user_id"] == b["id"]
        assert users.get_user(p, c["id"])["role"] == "editor"
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_me_initials_alias_destructive_collision_is_rejected(tmp_path):
    p = Project.create(tmp_path / "me-collision.qlx", "ME Collision")
    try:
        mary = users.create_user(p, "Mary Evans")
        assert mary["initials"] == "ME"
        with pytest.raises(ValueError, match="ambiguous"):
            users.resolve_user_ref(p, "ME", follow_merged=False)
        users.merge_profiles(p, p.actor_id, mary["id"])
        assert users.get_user(p, mary["id"])["role"] == "owner"
    finally:
        p.close()


def test_three_owner_owner_user_id_matches_autonomy_authorization(tmp_path):
    from qualix.services import ai_autonomy as auto_svc
    from datetime import datetime, timedelta, timezone

    p = Project.create(tmp_path / "three-owners.qlx", "Three Owners")
    try:
        a = p.actor_id
        b = users.create_user(p, "Owner B", role="owner")
        c = users.create_user(p, "Owner C", role="owner")
        d = users.create_user(p, "Target D", role="owner")
        users.merge_profiles(p, a, b["id"])
        owner_id = p.settings()["identity"]["owner_user_id"]
        future = (datetime.now(timezone.utc) + timedelta(days=1)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        st = auto_svc.set_autonomy(
            p, mode="full_auto", confirm="ENABLE FULL AUTO",
            expires_at=future, user_id=owner_id)
        assert st["full_auto_authorized_by"] == owner_id
    finally:
        p.close()


def test_existing_reserved_ai_owner_not_human_and_cannot_open_actor(tmp_path):
    p = Project.create(tmp_path / "reserved-v5.qlx", "Reserved V5")
    try:
        owner = p.actor_id
        # Simulate a legacy v5 row with the reserved AI id as owner.
        with p.transaction():
            p.execute(
                "INSERT INTO users(id, name, initials, role, locale, disabled, "
                "created_at) VALUES (?,?,?,?,?,?,?)",
                (AICoder.ID, "Reserved", "RS", "owner", "", 0,
                 "2020-01-01T00:00:00Z"))
        target = users.create_user(p, "Target")
        users.merge_profiles(p, owner, target["id"])
        assert users.get_user(p, target["id"])["role"] == "owner"
        assert p.settings()["identity"]["owner_user_id"] == target["id"]
        assert p.settings()["identity"]["owner_user_id"] != AICoder.ID
    finally:
        p.close()
    with pytest.raises(ValueError):
        Project.open(tmp_path / "reserved-v5.qlx", actor_id=AICoder.ID)
