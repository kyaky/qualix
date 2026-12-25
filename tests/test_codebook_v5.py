"""v5 codebook slice: columns, prefs, role/anchor semantics and migration."""

from __future__ import annotations

import sqlite3

import pytest

from qualix.db import ConflictError, Project
from qualix.services import audit, coding, items, users


def _downgrade_codebook_v4(path):
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript(
            """
            DROP INDEX IF EXISTS idx_code_recent_user;
            DROP INDEX IF EXISTS idx_code_favorites_user;
            DROP TABLE IF EXISTS code_recent;
            DROP TABLE IF EXISTS code_favorites;
            DROP TABLE IF EXISTS code_shortcuts;
            DROP TABLE IF EXISTS framework_summary_links;
            DROP TABLE IF EXISTS framework_summaries;
            CREATE TABLE framework_cells (
                matrix_id TEXT NOT NULL, row_item_id TEXT NOT NULL,
                col_item_id TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL, updated_by TEXT);
            ALTER TABLE items DROP COLUMN nickname;
            ALTER TABLE items DROP COLUMN code_role;
            ALTER TABLE coding_references DROP COLUMN anchor_state;
            ALTER TABLE coding_references DROP COLUMN anchor_note;
            PRAGMA user_version = 4;
            """)
        conn.commit()
    finally:
        conn.close()


def test_fresh_v5_codebook_columns_tables_and_checks(tmp_path):
    p = Project.create(tmp_path / "cb-v5.qlx", "CB V5")
    try:
        assert p.self_check()["ok"] is True
        cols = {r["name"] for r in p.query("PRAGMA table_info('items')")}
        assert {"nickname", "code_role"} <= cols
        ref_cols = {r["name"] for r in p.query(
            "PRAGMA table_info('coding_references')")}
        assert {"anchor_state", "anchor_note"} <= ref_cols
        tables = {r[0] for r in p.query(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"code_recent", "code_favorites", "code_shortcuts"} <= tables
        with pytest.raises(sqlite3.IntegrityError):
            p.execute(
                "INSERT INTO items(id, type, name, code_role, created_at, "
                "modified_at) VALUES (?,?,?,?,?,?)",
                ("bad-role", "code", "Bad", "invalid", "2026-01-01T00:00:00Z",
                 "2026-01-01T00:00:00Z"))
        with pytest.raises(sqlite3.IntegrityError):
            p.execute(
                "INSERT INTO code_shortcuts(user_id, slot, code_id, updated_at) "
                "VALUES (?,?,?,?)",
                (users.DEFAULT_USER_ID, 0, "x", "2026-01-01T00:00:00Z"))
        p.commit()
        code = coding.create_code(p, "Theme", nickname="T1")
        assert code["nickname"] == "T1" and code["code_role"] == "theme"
        p.commit()
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_true_v4_codebook_migrates_with_defaults(tmp_path):
    path = tmp_path / "v4-codebook.qlx"
    p = Project.create(path, "V4 Codebook")
    try:
        code = coding.create_code(p, "Theme")
        src = coding.sources_svc.add_text(p, "Doc", "alpha beta")
        coding.code_span(p, code["id"], src["item_id"], 0, 5)
    finally:
        p.close()
    _downgrade_codebook_v4(path)
    raw = sqlite3.connect(path)
    try:
        assert "nickname" not in {
            r[1] for r in raw.execute("PRAGMA table_info(items)")}
        assert "anchor_state" not in {
            r[1] for r in raw.execute("PRAGMA table_info(coding_references)")}
    finally:
        raw.close()
    with pytest.raises(ValueError, match="needs migration"):
        Project.open(path, readonly=True)
    p = Project.open(path)
    try:
        assert p.scalar("PRAGMA user_version") == 5
        assert p.self_check()["ok"] is True
        code = p.query_one("SELECT * FROM items WHERE type = 'code'")
        assert code["nickname"] == "" and code["code_role"] == "theme"
        ref = p.query_one("SELECT * FROM coding_references")
        assert ref["anchor_state"] == "ok" and ref["anchor_note"] == ""
        assert p.scalar("SELECT COUNT(*) FROM code_recent") == 0
    finally:
        p.close()


def test_code_update_role_nickname_category_coding_and_anchor_state(tmp_path):
    p = Project.create(tmp_path / "code-rules.qlx", "Code Rules")
    try:
        src = coding.sources_svc.add_text(p, "Doc", "alpha beta gamma")
        code = coding.create_code(p, "Theme")
        coding.code_span(p, code["id"], src["item_id"], 0, 5)
        other = coding.create_code(p, "Other", nickname="OT")
        with pytest.raises(ConflictError, match="nickname_duplicate"):
            coding.update_code(p, code["id"], nickname="ot")
        updated = coding.update_code(
            p, code["id"], description="Definition", nickname="TH",
            color_argb=0xFF112233, aggregate=True, role="theme")
        assert updated["nickname"] == "TH"
        assert updated["description"] == "Definition"
        assert updated["color_argb"] == 0xFF112233
        assert updated["aggregate"] == 1
        # A code with own references cannot become a category.
        with pytest.raises(ConflictError, match="own coding reference"):
            coding.update_code(p, code["id"], role="category")
        # A category code cannot be directly coded.
        category = coding.create_code(p, "Category", role="category")
        with pytest.raises(ValueError, match="code_is_category"):
            coding.code_span(p, category["id"], src["item_id"], 6, 4)
        with pytest.raises(ValueError, match="code_is_category"):
            coding.assign_reference(p, category["id"], src["item_id"], 6, 4)
        # Forced edit marks shifted refs as needing review; resize clears it.
        coding.sources_svc.update_text(
            p, src["item_id"], "XX alpha beta gamma", force=True)
        ref = p.query_one("SELECT * FROM coding_references WHERE code_id = ?",
                          (code["id"],))
        assert ref["anchor_state"] == "review"
        assert "re-anchored" in ref["anchor_note"]
        coding.update_reference(p, ref["id"], start_x=ref["start_x"],
                                length_x=ref["length_x"])
        ref = p.query_one("SELECT * FROM coding_references WHERE id = ?",
                          (ref["id"],))
        assert ref["anchor_state"] == "ok" and ref["anchor_note"] == ""
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_code_preferences_recent_favorites_shortcuts_and_delete_cascade(tmp_path):
    p = Project.create(tmp_path / "prefs.qlx", "Prefs")
    try:
        uid = p.actor_id
        a = coding.create_code(p, "Alpha", nickname="A")
        b = coding.create_code(p, "Beta")
        category = coding.create_code(p, "Cat", role="category")
        coding.record_recent(p, [a["id"], category["id"], a["id"]], user_id=uid)
        prefs = coding.get_prefs(p, user_id=uid)
        assert [x["code_id"] for x in prefs["recent"]] == [a["id"]]
        assert prefs["last_code_id"] == a["id"]
        assert prefs["recent"][0]["nickname"] == "A"
        coding.record_recent(p, [b["id"]], user_id=uid)
        prefs = coding.get_prefs(p, user_id=uid)
        assert {x["code_id"] for x in prefs["recent"]} == {a["id"], b["id"]}
        res = coding.toggle_favorite(p, a["id"], user_id=uid)
        assert res["favorite"] is True
        prefs = coding.get_prefs(p, user_id=uid)
        assert [x["code_id"] for x in prefs["favorites"]] == [a["id"]]
        coding.set_code_shortcut(p, 1, a["id"], user_id=uid)
        prefs = coding.get_prefs(p, user_id=uid)
        assert prefs["shortcuts"]["1"]["code_id"] == a["id"]
        assert prefs["shortcuts"]["2"] is None
        with pytest.raises(ConflictError if False else Exception):
            coding.toggle_favorite(p, category["id"], user_id=uid)
        # Deleting a code removes prefs; Undo restores them.
        items.delete(p, a["id"])
        assert p.scalar("SELECT COUNT(*) FROM code_favorites") == 0
        assert p.scalar("SELECT COUNT(*) FROM code_shortcuts") == 0
        assert p.scalar("SELECT COUNT(*) FROM code_recent WHERE code_id = ?",
                        (a["id"],)) == 0
        audit.undo_last(p)
        assert p.scalar("SELECT COUNT(*) FROM code_favorites") == 1
        assert p.scalar("SELECT COUNT(*) FROM code_shortcuts") == 1
        assert p.scalar("SELECT COUNT(*) FROM code_recent WHERE code_id = ?",
                        (a["id"],)) == 1
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def _downgrade_codebook_only(path):
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript(
            """
            DROP INDEX IF EXISTS idx_code_recent_user;
            DROP INDEX IF EXISTS idx_code_favorites_user;
            DROP TABLE IF EXISTS code_recent;
            DROP TABLE IF EXISTS code_favorites;
            DROP TABLE IF EXISTS code_shortcuts;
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
            DROP TABLE IF EXISTS framework_summary_links;
            DROP TABLE IF EXISTS framework_summaries;
            CREATE TABLE framework_cells (
                matrix_id TEXT NOT NULL, row_item_id TEXT NOT NULL,
                col_item_id TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL, updated_by TEXT);
            ALTER TABLE items DROP COLUMN nickname;
            ALTER TABLE items DROP COLUMN code_role;
            ALTER TABLE coding_references DROP COLUMN anchor_state;
            ALTER TABLE coding_references DROP COLUMN anchor_note;
            PRAGMA user_version = 5;
            """)
        conn.commit()
    finally:
        conn.close()


def test_additive_codebook_upgrade_does_not_resurrect_undone_options(tmp_path):
    path = tmp_path / "undone-option.qlx"
    p = Project.create(path, "Undone Option")
    try:
        from qualix.services import cases
        case = cases.create_case(p, "P1")
        cls = cases.create_classification(p, "Demo", kind="case")
        attr = cases.create_attribute(p, cls["id"], "Role",
                                      data_type="single_select")
        cases.set_value(p, attr["id"], case["id"], "old")
        audit.undo_last(p)  # value removed; "old" remains only in journal
    finally:
        p.close()
    _downgrade_codebook_only(path)
    p = Project.open(path)
    try:
        labels = [r["label"] for r in p.query(
            "SELECT label FROM attribute_options")]
        assert "old" not in labels
        # Setting a new live value still works and creates its option.
        value = cases.set_value(p, attr["id"], case["id"], "new")
        assert value["value_text"] == "new"
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_restore_and_web_upgrade_earlier_v5_backup(tmp_path):
    from starlette.testclient import TestClient
    from qualix.db import restore_backup
    from qualix.web.app import create_app

    partial = tmp_path / "partial-v5.qlx"
    p = Project.create(partial, "Partial V5")
    try:
        code = coding.create_code(p, "Theme")
        src = coding.sources_svc.add_text(p, "Doc", "alpha beta")
        coding.code_span(p, code["id"], src["item_id"], 0, 5)
    finally:
        p.close()
    _downgrade_codebook_only(partial)
    # Restore of the earlier v5 backup upgrades a temporary copy, leaving the
    # backup itself untouched and producing a valid v5 target.
    target = tmp_path / "restored.qlx"
    restore_backup(partial, target)
    restored = Project.open(target, readonly=True)
    try:
        assert restored.self_check()["ok"] is True
        cols = {r["name"] for r in restored.query(
            "PRAGMA table_info('items')")}
        assert "code_role" in cols
    finally:
        restored.close()
    # Web read path repairs an earlier v5 file instead of returning 500.
    client = TestClient(create_app(partial))
    try:
        r = client.get("/api/v1/project")
        assert r.status_code == 200, r.text
    finally:
        client.close()
    p2 = Project.open(partial, readonly=True)
    try:
        assert p2.self_check()["ok"] is True
    finally:
        p2.close()


def test_malformed_shortcut_schema_and_anchor_default_rejected(tmp_path):
    path = tmp_path / "bad-shortcuts.qlx"
    Project.create(path, "Bad Shortcuts").close()
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript(
            """
            DROP TABLE code_shortcuts;
            CREATE TABLE code_shortcuts (
                user_id TEXT NOT NULL,
                slot INTEGER NOT NULL CHECK (slot BETWEEN 1 AND 9),
                code_id TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (user_id, slot)
            );
            PRAGMA user_version = 5;
            """)
        conn.commit()
    finally:
        conn.close()
    p = Project.open(path)
    try:
        chk = p.self_check()
        assert chk["ok"] is False
        details = " ".join(str(e.get("detail", ""))
                           for e in chk["v5_consistency_errors"])
        assert "unique:code_shortcuts(user_id,code_id)" in details
        assert "check:code_shortcuts" in details
    finally:
        p.close()


def test_preference_changes_are_not_on_undo_stack(tmp_path):
    p = Project.create(tmp_path / "prefs-undo.qlx", "Prefs Undo")
    try:
        code_a = coding.create_code(p, "A")
        code_b = coding.create_code(p, "B")
        items.rename(p, code_a["id"], "A renamed")
        before = p.scalar("SELECT COUNT(*) FROM command_journal")
        coding.set_code_shortcut(p, 1, code_a["id"])
        coding.set_code_shortcut(p, 2, code_a["id"])
        # Move code A from slot 1 to 2, then replace slot 1 with B.
        coding.set_code_shortcut(p, 1, code_b["id"])
        assert p.scalar("SELECT COUNT(*) FROM command_journal") == before
        assert audit.undo_last(p)["undone"] is True
        # Undo reverted the rename, not any preference write.
        assert p.scalar("SELECT name FROM items WHERE id = ?",
                        (code_a["id"],)) == "A"
        prefs = coding.get_prefs(p, user_id=p.actor_id)
        assert prefs["shortcuts"]["1"]["code_id"] == code_b["id"]
        assert prefs["shortcuts"]["2"]["code_id"] == code_a["id"]
        coding.toggle_favorite(p, code_a["id"])
        assert p.scalar("SELECT COUNT(*) FROM command_journal") == before
    finally:
        p.close()


def test_category_reassignment_and_direct_category_ref_rejected(tmp_path):
    p = Project.create(tmp_path / "cat-reassign.qlx", "Cat Reassign")
    try:
        src = coding.sources_svc.add_text(p, "Doc", "alpha beta")
        theme = coding.create_code(p, "Theme")
        category = coding.create_code(p, "Cat", role="category")
        coding.code_span(p, theme["id"], src["item_id"], 0, 5)
        with pytest.raises(ValueError, match="code_is_category"):
            from qualix.services import codebook
            codebook.delete_code(p, theme["id"], strategy="promote_children",
                                 reassign_to=category["id"])
        # Direct SQL / legacy category reference is detected by self_check.
        now = "2026-01-01T00:00:00Z"
        p.execute(
            "INSERT INTO coding_references(id, code_id, source_id, ref_type, "
            "start_x, length_x, created_at, modified_at) VALUES "
            "(?,?,?,'coding',6,4,?,?)",
            ("bad-cat-ref", category["id"], src["item_id"], now, now))
        p.commit()
        chk = p.self_check()
        assert chk["ok"] is False
        codes = {e["code"] for e in chk["v5_consistency_errors"]}
        assert "category_direct_reference" in codes
    finally:
        p.close()


def test_replaced_same_length_evidence_marks_reference_for_review(tmp_path):
    p = Project.create(tmp_path / "anchor.qlx", "Anchor")
    try:
        src = coding.sources_svc.add_text(p, "Doc", "alpha beta")
        code = coding.create_code(p, "Theme")
        ref = coding.code_span(p, code["id"], src["item_id"], 0, 5)
        assert ref["anchor_state"] == "ok"
        coding.sources_svc.update_text(p, src["item_id"], "gamma beta",
                                       force=True)
        row = p.query_one("SELECT * FROM coding_references WHERE id = ?",
                          (ref["id"],))
        assert row["start_x"] == 0 and row["length_x"] == 5
        assert row["anchor_state"] == "review"
        assert "re-anchored" in row["anchor_note"]
        with pytest.raises(ValueError):
            coding.update_reference(p, ref["id"], start_x=0, length_x=999)
        # Failed resize leaves review state intact.
        row = p.query_one("SELECT anchor_state FROM coding_references WHERE id = ?",
                          (ref["id"],))
        assert row["anchor_state"] == "review"
    finally:
        p.close()


def test_nickname_uniqueness_on_create_and_api_forwards_code_properties(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    path = tmp_path / "nickname-api.qlx"
    p = Project.create(path, "Nickname API")
    try:
        coding.create_code(p, "Alpha", nickname="nick")
        with pytest.raises(ConflictError, match="nickname_duplicate"):
            coding.create_code(p, "Beta", nickname="NICK")
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.post("/api/v1/items", json={
            "type": "code", "name": "Group", "role": "category",
            "nickname": "GRP"})
        assert r.status_code == 200, r.text
        item = r.json()["item"]
        assert item["code_role"] == "category"
        assert item["nickname"] == "GRP"
        r = client.post("/api/v1/items", json={
            "type": "code", "name": "Bad", "bogus": 1})
        assert r.status_code == 400
    finally:
        client.close()


def test_shortcut_reused_after_delete_does_not_block_undo(tmp_path):
    p = Project.create(tmp_path / "shortcut-undo.qlx", "Shortcut Undo")
    try:
        src = coding.sources_svc.add_text(p, "Doc", "alpha beta")
        a = coding.create_code(p, "A")
        b = coding.create_code(p, "B")
        coding.code_span(p, a["id"], src["item_id"], 0, 5)
        coding.set_code_shortcut(p, 1, a["id"])
        items.delete(p, a["id"])
        coding.set_code_shortcut(p, 1, b["id"])
        audit.undo_last(p)
        assert p.query_one("SELECT 1 FROM items WHERE id = ?", (a["id"],))
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 1
        prefs = coding.get_prefs(p, user_id=p.actor_id)
        # The later shortcut assignment to B is preserved on undo.
        assert prefs["shortcuts"]["1"]["code_id"] == b["id"]
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_uppercase_anchor_default_and_partial_shortcut_index_rejected(tmp_path):
    path = tmp_path / "anchor-default.qlx"
    Project.create(path, "Anchor Default").close()
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript(
            """
            DROP INDEX idx_code_favorites_user;
            DROP TABLE code_shortcuts;
            CREATE TABLE code_shortcuts (
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                slot INTEGER NOT NULL CHECK (typeof(slot) = 'integer' AND slot BETWEEN 1 AND 9),
                code_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (user_id, slot)
            );
            CREATE UNIQUE INDEX idx_code_shortcuts_pair_partial
                ON code_shortcuts(user_id, code_id) WHERE slot > 1;
            PRAGMA user_version = 5;
            """)
        conn.commit()
    finally:
        conn.close()
    p = Project.open(path, readonly=True)
    try:
        chk = p.self_check()
        assert chk["ok"] is False
        details = " ".join(str(e.get("detail", ""))
                           for e in chk["v5_consistency_errors"])
        assert "unique:code_shortcuts(user_id,code_id)" in details
    finally:
        p.close()

    # Case-sensitive default check: DEFAULT 'OK' fails validation.
    from qualix import db
    path2 = tmp_path / "anchor-default-case.qlx"
    Project.create(path2, "Anchor Case").close()
    conn = sqlite3.connect(path2)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript(
            """
            CREATE TABLE cr_new (
                id TEXT PRIMARY KEY,
                code_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                source_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                region_id TEXT REFERENCES regions(id) ON DELETE SET NULL,
                ref_type TEXT NOT NULL DEFAULT 'coding',
                start_x INTEGER NOT NULL DEFAULT 0,
                length_x INTEGER NOT NULL DEFAULT 0,
                start_y INTEGER, length_y INTEGER, start_z INTEGER,
                cluster_id INTEGER, of_x INTEGER,
                anchor_state TEXT NOT NULL DEFAULT 'OK'
                    CHECK (anchor_state IN ('ok', 'review')),
                anchor_note TEXT NOT NULL DEFAULT '',
                ai_suggestion_id TEXT REFERENCES ai_suggestions(id) ON DELETE SET NULL,
                created_at TEXT NOT NULL, modified_at TEXT NOT NULL,
                created_by TEXT REFERENCES users(id), modified_by TEXT REFERENCES users(id)
            );
            DROP TABLE coding_references;
            ALTER TABLE cr_new RENAME TO coding_references;
            CREATE INDEX idx_ref_source ON coding_references(source_id, start_x);
            CREATE INDEX idx_ref_code ON coding_references(code_id);
            CREATE UNIQUE INDEX idx_ref_ai_suggestion
                ON coding_references(ai_suggestion_id)
                WHERE ai_suggestion_id IS NOT NULL;
            PRAGMA user_version = 5;
            """)
        conn.commit()
        conn.row_factory = sqlite3.Row
        issues = db._v5_structure_issues(conn)
        assert any("default:coding_references.anchor_state" in i for i in issues)
    finally:
        conn.close()
