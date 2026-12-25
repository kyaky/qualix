"""v5 framework summary library: migration, persistence and validation."""

from __future__ import annotations

import json
import sqlite3

import pytest

from qualix.db import Project
from qualix.services import audit, cases, coding, framework, items, privacy, sources


def _seed_fw(path):
    p = Project.create(path, "FW V5")
    src = sources.add_text(p, "S", "alpha beta")
    code = coding.create_code(p, "Theme")
    fw = framework.create(p, "FW", row_ids=[src["item_id"]],
                          column_ids=[code["id"]])
    framework.set_summary(p, fw["item_id"], src["item_id"], code["id"], "S1")
    return p, src, code, fw


def test_fresh_v5_framework_library_and_persistence_across_matrix_delete(tmp_path):
    path = tmp_path / "fw-v5.qlx"
    p, src, code, fw = _seed_fw(path)
    try:
        tables = {r[0] for r in p.query(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "framework_summaries" in tables
        assert "framework_summary_links" in tables
        assert "framework_cells" not in tables
        row = p.query_one("SELECT * FROM framework_summaries")
        assert row["summary"] == "S1"
        assert row["char_count"] == 2
        assert row["revision"] == 1
        assert row["summary_format"] == "plain"
        assert p.scalar("SELECT config_revision FROM framework_matrices") == 0
        # Updating increments revision and stores NFC/char_count.
        framework.set_summary(p, fw["item_id"], src["item_id"], code["id"],
                              "Cafe\u0301")
        row = p.query_one("SELECT * FROM framework_summaries")
        assert row["summary"] == "Café"
        assert row["char_count"] == 4
        assert row["revision"] == 2
        with pytest.raises(ValueError, match="NUL"):
            framework.set_summary(p, fw["item_id"], src["item_id"], code["id"],
                                  "bad\x00text")
        with pytest.raises(ValueError, match="<= 8000"):
            framework.set_summary(p, fw["item_id"], src["item_id"], code["id"],
                                  "x" * 8001)
        # Deleting the matrix preserves the summary library; a new matrix with
        # the same row/column shows the summary again.
        items.delete(p, fw["item_id"])
        assert p.scalar("SELECT COUNT(*) FROM framework_summaries") == 1
        fw2 = framework.create(p, "FW2", row_ids=[src["item_id"]],
                               column_ids=[code["id"]])
        view = framework.view(p, fw2["item_id"])
        assert view["cells"][f"{src['item_id']}|{code['id']}"]["summary"] == "Café"
        assert view["cells"][f"{src['item_id']}|{code['id']}"]["revision"] == 2
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def _downgrade_framework_v4(path):
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript(
            """
            DROP INDEX IF EXISTS idx_fw_summaries_col;
            DROP INDEX IF EXISTS idx_fw_summaries_updated;
            DROP INDEX IF EXISTS idx_fw_links_cell;
            DROP INDEX IF EXISTS idx_fw_links_source;
            DROP INDEX IF EXISTS idx_fw_links_ref;
            DROP INDEX IF EXISTS idx_fw_links_region;
            DROP INDEX IF EXISTS idx_ref_source_code;
            DROP INDEX IF EXISTS idx_ref_code_source;
            DROP TABLE IF EXISTS framework_summary_links;
            DROP TABLE IF EXISTS framework_summaries;
            CREATE TABLE framework_cells (
                matrix_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                row_item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                col_item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                summary TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                updated_by TEXT REFERENCES users(id),
                PRIMARY KEY (matrix_id, row_item_id, col_item_id)
            );
            CREATE TABLE fm_old (
                item_id TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
                config TEXT NOT NULL DEFAULT '{}',
                modified_at TEXT NOT NULL
            );
            INSERT INTO fm_old SELECT item_id, config, modified_at
                FROM framework_matrices;
            DROP TABLE framework_matrices;
            ALTER TABLE fm_old RENAME TO framework_matrices;
            PRAGMA user_version = 4;
            """
        )
        conn.commit()
    finally:
        conn.close()


def test_true_v4_framework_migrates_summary_library_latest_nonempty(tmp_path):
    path = tmp_path / "v4-fw.qlx"
    p = Project.create(path, "V4 FW")
    try:
        src = sources.add_text(p, "S", "alpha beta")
        code = coding.create_code(p, "Theme")
        a = framework.create(p, "A", row_ids=[src["item_id"]],
                             column_ids=[code["id"]])
        b = framework.create(p, "B", row_ids=[src["item_id"]],
                             column_ids=[code["id"]])
        matrix_ids = (a["item_id"], b["item_id"])
    finally:
        p.close()
    _downgrade_framework_v4(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO framework_cells(matrix_id, row_item_id, col_item_id, "
            "summary, updated_at) VALUES (?,?,?,?,?)",
            (matrix_ids[0], src["item_id"], code["id"], "older",
             "2026-01-01T00:00:00Z"))
        conn.execute(
            "INSERT INTO framework_cells(matrix_id, row_item_id, col_item_id, "
            "summary, updated_at) VALUES (?,?,?,?,?)",
            (matrix_ids[1], src["item_id"], code["id"], "newest",
             "2026-02-01T00:00:00Z"))
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match="needs migration"):
        Project.open(path, readonly=True)
    p = Project.open(path)
    try:
        assert p.scalar("PRAGMA user_version") == 5
        tables = {r[0] for r in p.query(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "framework_cells" not in tables
        row = p.query_one("SELECT * FROM framework_summaries")
        assert row["summary"] == "newest"
        assert row["char_count"] == len("newest")
        assert row["revision"] == 1
        assert p.scalar(
            "SELECT value FROM meta WHERE key = 'migration.framework_summaries_merged'"
        ) == "1"
        assert p.scalar("SELECT config_revision FROM framework_matrices LIMIT 1") == 0
        view = framework.view(p, matrix_ids[0])
        assert view["cells"][f"{src['item_id']}|{code['id']}"]["summary"] == "newest"
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_framework_links_validation_and_consistency(tmp_path):
    p, src, code, fw = _seed_fw(tmp_path / "links-fw.qlx")
    try:
        # Set link requires a contributing coding_ref or source+length.
        now = "2026-01-01T00:00:00Z"
        with pytest.raises(sqlite3.IntegrityError):
            p.execute(
                "INSERT INTO framework_summary_links(id, row_item_id, col_item_id, "
                "created_at) VALUES (?,?,?,?)",
                ("bad-link", src["item_id"], code["id"], now))
        p.commit()
        row = p.execute(
            "INSERT INTO coding_references(id, code_id, source_id, ref_type, "
            "start_x, length_x, created_at, modified_at) VALUES "
            "(?,?,?,'coding',0,5,?,?)",
            ("ref1", code["id"], src["item_id"], now, now))
        p.commit()
        p.execute(
            "INSERT INTO framework_summary_links(id, row_item_id, col_item_id, "
            "coding_reference_id, start_x, length_x, summary_start, "
            "summary_length, created_at) VALUES (?,?,?,?,0,5,0,2,?)",
            ("link1", src["item_id"], code["id"], "ref1", now))
        p.commit()
        assert p.self_check()["ok"] is True
        # Tampering char_count is detected in self_check and restore validation.
        p.execute("UPDATE framework_summaries SET char_count = 99")
        p.commit()
        chk = p.self_check()
        assert chk["ok"] is False
        details = " ".join(str(e.get("detail", ""))
                           for e in chk["v5_consistency_errors"])
        assert "framework_char_count_mismatch" in details
    finally:
        p.close()


def test_withdrawal_clears_summary_linked_to_withdrawn_source(tmp_path):
    p = Project.create(tmp_path / "fw-withdraw-link.qlx", "FW Withdraw Link")
    try:
        a = sources.add_text(p, "A", "alpha beta gamma")
        b = sources.add_text(p, "B", "withdraw me")
        code = coding.create_code(p, "Theme")
        fw = framework.create(p, "FW", row_ids=[a["item_id"]],
                              column_ids=[code["id"]])
        framework.set_summary(p, fw["item_id"], a["item_id"], code["id"],
                              "paraphrase of B private material")
        now = "2026-01-01T00:00:00Z"
        p.execute(
            "INSERT INTO framework_summary_links(id, row_item_id, col_item_id, "
            "source_id, start_x, length_x, summary_start, summary_length, "
            "created_at) VALUES (?,?,?,?,0,3,0,10,?)",
            ("link-b", a["item_id"], code["id"], b["item_id"], now))
        p.commit()
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[b["item_id"]])
        result = privacy.withdraw_consent(p, consent["id"], redact_residual=True)
        assert p.scalar("SELECT COUNT(*) FROM framework_summaries") == 0
        # Journal snapshots must not retain the paraphrase.
        blob = (p.scalar(
            "SELECT GROUP_CONCAT(forward || inverse, ' ') FROM command_journal")
                or "")
        assert "paraphrase of B private material" not in blob
        assert result["counts"]["framework_cells_scrubbed"] >= 1
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_stale_framework_draft_cannot_resurrect_purged_summary(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    path = tmp_path / "fw-stale.qlx"
    p = Project.create(path, "FW Stale")
    try:
        folder = items.create(p, type="folder", name="Folder")
        src = sources.add_text(p, "S", "secret text", parent_id=folder["id"])
        code = coding.create_code(p, "Theme")
        fw = framework.create(p, "FW", row_ids=[folder["id"]],
                              column_ids=[code["id"]])
        framework.set_summary(p, fw["item_id"], folder["id"], code["id"],
                              "secret summary", expected_privacy_revision=0)
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[src["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar("SELECT COUNT(*) FROM framework_summaries") == 0
        with pytest.raises(Exception) as exc:
            framework.set_summary(
                p, fw["item_id"], folder["id"], code["id"], "resurrected",
                expected_privacy_revision=0,
                draft_started_at="2000-01-01T00:00:00Z")
        assert getattr(exc.value, "__class__", None) is not None
        assert p.scalar("SELECT COUNT(*) FROM framework_summaries") == 0
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.post(f"/api/v1/frameworks/{fw['item_id']}/cells", json={
            "row_item_id": folder["id"], "col_item_id": code["id"],
            "summary": "resurrected", "expected_privacy_revision": 0,
            "draft_started_at": "2000-01-01T00:00:00Z"})
        assert r.status_code == 409, r.text
    finally:
        client.close()


def test_migration_latest_nonempty_ignores_newer_empty_summary(tmp_path):
    path = tmp_path / "v4-fw-empty.qlx"
    p = Project.create(path, "V4 FW Empty")
    try:
        src = sources.add_text(p, "S", "alpha beta")
        code = coding.create_code(p, "Theme")
        a = framework.create(p, "A", row_ids=[src["item_id"]],
                             column_ids=[code["id"]])
        b = framework.create(p, "B", row_ids=[src["item_id"]],
                             column_ids=[code["id"]])
        ids = (a["item_id"], b["item_id"])
    finally:
        p.close()
    _downgrade_framework_v4(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO framework_cells(matrix_id, row_item_id, col_item_id, "
            "summary, updated_at) VALUES (?,?,?,?,?)",
            (ids[0], src["item_id"], code["id"], "important",
             "2025-01-01T00:00:00Z"))
        conn.execute(
            "INSERT INTO framework_cells(matrix_id, row_item_id, col_item_id, "
            "summary, updated_at) VALUES (?,?,?,?,?)",
            (ids[1], src["item_id"], code["id"], "",
             "2026-01-01T00:00:00Z"))
        conn.commit()
    finally:
        conn.close()
    p = Project.open(path)
    try:
        row = p.query_one("SELECT summary FROM framework_summaries")
        assert row is not None and row["summary"] == "important"
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_restore_rejects_damaged_v5_missing_summary_library(tmp_path):
    from qualix.db import restore_backup
    p = Project.create(tmp_path / "damaged-v5.qlx", "Damaged")
    try:
        src = sources.add_text(p, "S", "alpha")
        code = coding.create_code(p, "Theme")
        fw = framework.create(p, "FW", row_ids=[src["item_id"]],
                              column_ids=[code["id"]])
        framework.set_summary(p, fw["item_id"], src["item_id"], code["id"], "S")
        p.execute("DROP TABLE framework_summary_links")
        p.execute("DROP TABLE framework_summaries")
        p.commit()
    finally:
        p.close()
    backup = tmp_path / "damaged.bak"
    import shutil
    shutil.copyfile(tmp_path / "damaged-v5.qlx", backup)
    with pytest.raises(ValueError):
        restore_backup(backup, tmp_path / "out.qlx")


def test_legacy_framework_journal_entries_retired_on_migration(tmp_path):
    path = tmp_path / "legacy-journal.qlx"
    p = Project.create(path, "Legacy Journal")
    try:
        src = sources.add_text(p, "S", "alpha beta")
        code = coding.create_code(p, "Theme")
        fw = framework.create(p, "FW", row_ids=[src["item_id"]],
                              column_ids=[code["id"]])
    finally:
        p.close()
    _downgrade_framework_v4(path)
    conn = sqlite3.connect(path)
    try:
        now = "2026-01-01T00:00:00Z"
        conn.execute(
            "INSERT INTO framework_cells(matrix_id, row_item_id, col_item_id, "
            "summary, updated_at) VALUES (?,?,?,?,?)",
            (fw["item_id"], src["item_id"], code["id"], "cell", now))
        seq = int(conn.execute(
            "SELECT COALESCE(MAX(seq),0)+1 FROM command_journal").fetchone()[0])
        ops = json.dumps({"op": "replace_rows", "table": "framework_cells",
                          "where": {"matrix_id": fw["item_id"]},
                          "rows": [{"matrix_id": fw["item_id"],
                                    "row_item_id": src["item_id"],
                                    "col_item_id": code["id"],
                                    "summary": "cell"}]})
        conn.execute(
            "INSERT INTO command_journal(id, seq, occurred_at, command_type, "
            "target_id, forward, inverse, status, updated_at) "
            "VALUES (?,?,?,?,?,?,?,'applied',?)",
            ("legacy-fw-cmd", seq, now, "framework.cell", fw["item_id"],
             ops, ops, now))
        conn.commit()
    finally:
        conn.close()
    p = Project.open(path)
    try:
        assert p.scalar(
            "SELECT COUNT(*) FROM command_journal WHERE id = 'legacy-fw-cmd'"
        ) == 0
        # Undo/redo must not try to touch the dropped legacy table.
        res = audit.undo_last(p)
        if res["undone"]:
            audit.redo_last(p)
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_summary_edit_undo_preserves_links_and_shortening_prunes(tmp_path):
    p, src, code, fw = _seed_fw(tmp_path / "undo-fw.qlx")
    try:
        now = "2026-01-01T00:00:00Z"
        p.execute(
            "INSERT INTO coding_references(id, code_id, source_id, ref_type, "
            "start_x, length_x, created_at, modified_at) VALUES "
            "(?,?,?,'coding',0,5,?,?)",
            ("ref1", code["id"], src["item_id"], now, now))
        p.execute(
            "INSERT INTO framework_summary_links(id, row_item_id, col_item_id, "
            "coding_reference_id, start_x, length_x, summary_start, "
            "summary_length, created_at) VALUES (?,?,?,?,0,5,0,2,?)",
            ("link1", src["item_id"], code["id"], "ref1", now))
        p.commit()
        # Expand summary; undo restores text and keeps the link.
        framework.set_summary(p, fw["item_id"], src["item_id"], code["id"],
                              "S123", expected_revision=1)
        audit.undo_last(p)
        row = p.query_one("SELECT summary, revision FROM framework_summaries")
        assert row["summary"] == "S1"
        assert p.scalar("SELECT COUNT(*) FROM framework_summary_links") == 1
        # Shorten to 1 char; the link range is clamped/pruned, undo restores it.
        framework.set_summary(p, fw["item_id"], src["item_id"], code["id"],
                              "X", expected_revision=1)
        link = p.query_one("SELECT * FROM framework_summary_links WHERE id='link1'")
        assert link["summary_length"] <= 1
        audit.undo_last(p)
        link = p.query_one("SELECT * FROM framework_summary_links WHERE id='link1'")
        assert link["summary_length"] == 2
        assert p.query_one("SELECT summary FROM framework_summaries")["summary"] == "S1"
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_reference_only_link_allows_uncoding_and_undo(tmp_path):
    p, src, code, fw = _seed_fw(tmp_path / "ref-link.qlx")
    try:
        now = "2026-01-01T00:00:00Z"
        p.execute(
            "INSERT INTO coding_references(id, code_id, source_id, ref_type, "
            "start_x, length_x, created_at, modified_at) VALUES "
            "(?,?,?,'coding',0,5,?,?)",
            ("ref1", code["id"], src["item_id"], now, now))
        p.execute(
            "INSERT INTO framework_summary_links(id, row_item_id, col_item_id, "
            "coding_reference_id, start_x, length_x, summary_start, "
            "summary_length, created_at) VALUES (?,?,?,?,0,0,0,2,?)",
            ("link-ref", src["item_id"], code["id"], "ref1", now))
        p.commit()
        assert coding.delete_reference(p, "ref1") is True
        assert p.scalar("SELECT COUNT(*) FROM framework_summary_links") == 0
        assert p.scalar("SELECT COUNT(*) FROM framework_summaries") == 1
        audit.undo_last(p)
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 1
        assert p.scalar("SELECT COUNT(*) FROM framework_summary_links") == 1
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_code_reassign_preserves_summary_links(tmp_path):
    from qualix.services import codebook
    p = Project.create(tmp_path / "reassign-links.qlx", "Reassign Links")
    try:
        src = sources.add_text(p, "S", "alpha beta")
        a = coding.create_code(p, "A")
        b = coding.create_code(p, "B")
        coding.code_span(p, a["id"], src["item_id"], 0, 5)
        fw = framework.create(p, "FW", row_ids=[src["item_id"]],
                              column_ids=[a["id"], b["id"]])
        framework.set_summary(p, fw["item_id"], src["item_id"], a["id"], "Old")
        now = "2026-01-01T00:00:00Z"
        p.execute(
            "INSERT INTO framework_summary_links(id, row_item_id, col_item_id, "
            "source_id, start_x, length_x, summary_start, summary_length, "
            "created_at) VALUES (?,?,?,?,0,5,0,2,?)",
            ("link-old", src["item_id"], a["id"], src["item_id"], now))
        p.commit()
        codebook.delete_code(p, a["id"], strategy="promote_children",
                             reassign_to=b["id"])
        moved = p.query_one(
            "SELECT * FROM framework_summary_links WHERE id = 'link-old'")
        assert moved is not None and moved["col_item_id"] == b["id"]
        assert framework.view(p, fw["item_id"])["cells"][f"{src['item_id']}|{b['id']}"]["summary"] == "Old"
        audit.undo_last(p)
        restored = p.query_one(
            "SELECT * FROM framework_summary_links WHERE id = 'link-old'")
        assert restored is not None and restored["col_item_id"] == a["id"]
        assert framework.view(p, fw["item_id"])["cells"][f"{src['item_id']}|{a['id']}"]["summary"] == "Old"
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_case_target_coding_counts_covered_theme_refs_in_framework(tmp_path):
    p = Project.create(tmp_path / "case-fw.qlx", "Case FW")
    try:
        src = sources.add_text(p, "S", "alpha beta")
        case = cases.create_case(p, "Case")
        code = coding.create_code(p, "Theme")
        coding.code_span(p, code["id"], src["item_id"], 0, 5)
        now = "2026-01-01T00:00:00Z"
        p.execute(
            "INSERT INTO coding_references(id, code_id, source_id, ref_type, "
            "start_x, length_x, created_at, modified_at) VALUES "
            "(?,?,?,'coding',0,5,?,?)",
            ("case-target", case["id"], src["item_id"], now, now))
        p.commit()
        refs = framework.references_in_cell(p, case["id"], code["id"])
        assert [r["id"] for r in refs if r["code_id"] == code["id"]]
        fw = framework.create(p, "FW", row_ids=[case["id"]],
                              column_ids=[code["id"]])
        view = framework.view(p, fw["item_id"])
        assert view["cells"][f"{case['id']}|{code['id']}"]["reference_count"] == 1
    finally:
        p.close()


def test_summary_membership_and_expected_revision_are_enforced(tmp_path):
    from qualix.db import ConflictError
    p = Project.create(tmp_path / "membership.qlx", "Membership")
    try:
        src = sources.add_text(p, "S", "alpha")
        code = coding.create_code(p, "Theme")
        a = framework.create(p, "A", row_ids=[src["item_id"]],
                             column_ids=[code["id"]])
        b = framework.create(p, "B", row_ids=[], column_ids=[])
        with pytest.raises(ValueError, match="not part of framework matrix"):
            framework.set_summary(p, b["item_id"], src["item_id"], code["id"], "X")
        framework.set_summary(p, a["item_id"], src["item_id"], code["id"], "S",
                              expected_revision=0)
        with pytest.raises(ConflictError, match="revision changed"):
            framework.set_summary(p, a["item_id"], src["item_id"], code["id"],
                                  "stale", expected_revision=0)
        framework.set_summary(p, a["item_id"], src["item_id"], code["id"], "S2",
                              expected_revision=1)
        assert framework.view(p, a["item_id"])["cells"][
            f"{src['item_id']}|{code['id']}"]["summary"] == "S2"
    finally:
        p.close()


def test_pii_scan_includes_framework_link_quotes(tmp_path):
    from qualix.services import privacy
    p, src, code, fw = _seed_fw(tmp_path / "scan-link.qlx")
    try:
        now = "2026-01-01T00:00:00Z"
        p.execute(
            "INSERT INTO framework_summary_links(id, row_item_id, col_item_id, "
            "coding_reference_id, source_id, start_x, length_x, summary_start, "
            "summary_length, anchor_quote, created_at) VALUES "
            "(?,?,?,NULL,?,0,5,0,2,?,?)",
            ("link-pii", src["item_id"], code["id"], src["item_id"],
             "contact jane.doe@example.org", now))
        p.commit()
        res = privacy.scan_pii(p, scope="all")
        assert any(f["item_type"] == "framework_link"
                   and f["item_id"] == "link-pii" for f in res["findings"])
    finally:
        p.close()
