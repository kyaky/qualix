"""Regression tests for the combined framework/source-blob Codex re-audit."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3

import pytest

from qualix import db
from qualix.db import ConflictError, Project, restore_backup
from qualix.services import (audit, codebook, coding, exports, framework,
                             items, privacy, sources)

NOW = "2026-01-01T00:00:00Z"


def _insert_link(project, link_id, row_id, col_id, *, source_id=None,
                 ref_id=None, start_x=0, length_x=5, summary_start=0,
                 summary_length=3):
    project.execute(
        "INSERT INTO framework_summary_links(id, row_item_id, col_item_id, "
        "coding_reference_id, source_id, start_x, length_x, summary_start, "
        "summary_length, summary_quote, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (link_id, row_id, col_id, ref_id, source_id, start_x, length_x,
         summary_start, summary_length, "abc", NOW))
    project.commit()


def _withdraw(project, source_id):
    consent = privacy.create_consent(
        project, participant_code="P01", purposes=["analysis"],
        source_ids=[source_id])
    return privacy.withdraw_consent(project, consent["id"])


def test_p0_ref_only_anchor_hidden_in_excluded_export(tmp_path):
    p = Project.create(tmp_path / "exp-ref.qlx", "Exp Ref")
    try:
        a = sources.add_text(p, "A", "public row")
        b = sources.add_text(p, "B", "confidential text")
        code = coding.create_code(p, "Theme")
        ref = coding.code_span(p, code["id"], b["item_id"], 0, 5)
        fw = framework.create(p, "FW", row_ids=[a["item_id"]],
                              column_ids=[code["id"]])
        framework.set_summary(p, fw["item_id"], a["item_id"], code["id"],
                              "secret paraphrase")
        _insert_link(p, "link-ref", a["item_id"], code["id"], ref_id=ref["id"],
                     start_x=0, length_x=0)
        bundle = json.loads(exports.build_export(
            p, "json", config={"blocks": ["frameworks"],
                               "excluded_source_ids": [b["item_id"]]}).data)
        assert bundle["frameworks"][0]["cells"] == [[""]]
    finally:
        p.close()


def test_p0_moved_summary_cleared_after_uncode_and_reassign(tmp_path):
    p = Project.create(tmp_path / "moved.qlx", "Moved")
    try:
        a = sources.add_text(p, "A", "summary row")
        b = sources.add_text(p, "B", "private text")
        old_code = coding.create_code(p, "Old")
        new_code = coding.create_code(p, "New")
        ref = coding.code_span(p, old_code["id"], b["item_id"], 0, 7)
        fw = framework.create(p, "FW", row_ids=[a["item_id"]],
                              column_ids=[old_code["id"], new_code["id"]])
        framework.set_summary(p, fw["item_id"], a["item_id"], old_code["id"],
                              "paraphrase of secret")
        _insert_link(p, "link-ref", a["item_id"], old_code["id"],
                     ref_id=ref["id"], start_x=0, length_x=0)
        coding.delete_reference(p, ref["id"])
        codebook.delete_code(p, old_code["id"], strategy="promote_children",
                             reassign_to=new_code["id"])
        assert p.scalar("SELECT COUNT(*) FROM framework_summaries") == 1
        _withdraw(p, b["item_id"])
        assert p.scalar("SELECT COUNT(*) FROM framework_summaries") == 0
        blob = str(p.scalar(
            "SELECT GROUP_CONCAT(forward || inverse, ' ') FROM command_journal")
            or "")
        assert "paraphrase of secret" not in blob
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_blob_gc_ignores_unrelated_text_journal_hash(tmp_path):
    f = tmp_path / "same.txt"
    payload = b"identical text payload"
    f.write_bytes(payload)
    p = Project.create(tmp_path / "gc.qlx", "GC")
    try:
        imported = sources.import_file(p, f)
        pasted = sources.add_text(p, "Pasted", "identical text payload")
        assert pasted["sha256"] == imported["sha256"]
        assert pasted["blob_sha256"] is None
        sources.update_text(p, pasted["item_id"], "unrelated changed text")
        # The unrelated pasted-source journal still stores the same sha256.
        journal_blob = str(p.scalar(
            "SELECT GROUP_CONCAT(forward || inverse, ' ') FROM command_journal")
            or "")
        assert imported["sha256"] in journal_blob
        _withdraw(p, imported["item_id"])
        assert p.scalar("SELECT COUNT(*) FROM source_blobs") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_legacy_journal_replay_preserves_bytes_across_delete_undo(tmp_path):
    path = tmp_path / "legacy-replay.qlx"
    data = b"legacy original bytes"
    p = Project.create(path, "Legacy Replay")
    try:
        src = sources.add_text(p, "Legacy", "legacy", subtype="pdf",
                               content=data)
        sid = src["item_id"]
    finally:
        p.close()
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        row = conn.execute(
            "SELECT id, forward FROM command_journal "
            "WHERE command_type = 'source.create' ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        forward = json.loads(row[1])
        for op in forward.get("ops") or []:
            if op.get("table") == "sources":
                for srow in op.get("rows") or []:
                    srow.pop("blob_sha256", None)
                    srow.pop("sha256", None)
                    srow["content"] = {
                        "__bytes_b64__": base64.b64encode(data).decode("ascii")}
        conn.execute("UPDATE command_journal SET forward = ? WHERE id = ?",
                     (json.dumps(forward), row[0]))
        conn.executescript(
            """
            DROP INDEX IF EXISTS idx_sources_sha256;
            DROP INDEX IF EXISTS idx_sources_origin;
            DROP INDEX IF EXISTS idx_sources_batch;
            CREATE TABLE sources_old (
                item_id TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
                format TEXT NOT NULL, plain_text TEXT NOT NULL DEFAULT '',
                content BLOB, metadata TEXT NOT NULL DEFAULT '{}',
                word_count INTEGER NOT NULL DEFAULT 0,
                char_count INTEGER NOT NULL DEFAULT 0,
                modified_at TEXT NOT NULL);
            INSERT INTO sources_old
            SELECT item_id, format, plain_text,
                   CAST('legacy original bytes' AS BLOB), metadata,
                   word_count, char_count, modified_at FROM sources;
            DROP TABLE sources;
            ALTER TABLE sources_old RENAME TO sources;
            DROP TABLE source_blobs;
            PRAGMA user_version = 4;
            """)
        conn.commit()
    finally:
        conn.close()
    p = Project.open(path)
    try:
        audit.undo_last(p)  # legacy source.create inverse deletes source
        assert sources.get(p, sid) is None
        audit.redo_last(p)  # legacy forward replay normalizes to blob
        assert sources.get_content(p, sid) == data
        items.delete(p, sid)
        audit.undo_last(p)
        assert sources.get_content(p, sid) == data
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_reassign_merge_does_not_reuse_summary_revision(tmp_path):
    p = Project.create(tmp_path / "merge-rev.qlx", "Merge Rev")
    try:
        src = sources.add_text(p, "S", "alpha")
        a = coding.create_code(p, "A")
        b = coding.create_code(p, "B")
        fw = framework.create(p, "FW", row_ids=[src["item_id"]],
                              column_ids=[a["id"], b["id"]])
        rid = src["item_id"]
        framework.set_summary(p, fw["item_id"], rid, b["id"], "one")
        framework.set_summary(p, fw["item_id"], rid, b["id"], "two",
                              expected_revision=1)
        audit.undo_last(p)
        framework.set_summary(p, fw["item_id"], rid, a["id"], "from A")
        codebook.delete_code(p, a["id"], strategy="promote_children",
                             reassign_to=b["id"])
        cell = framework.view(p, fw["item_id"])["cells"][f"{rid}|{b['id']}"]
        assert cell["revision"] >= 3
        with pytest.raises(ConflictError, match="revision changed"):
            framework.set_summary(p, fw["item_id"], rid, b["id"], "stale",
                                  expected_revision=2)
    finally:
        p.close()


def test_p1_replace_avoids_ambiguous_overwrite(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("one", encoding="utf-8")
    p = Project.create(tmp_path / "replace.qlx", "Replace")
    try:
        first = sources.import_file(p, f)
        f.write_text("two", encoding="utf-8")
        second = sources.import_file(p, f)
        assert second["name"] == "a (2).txt"
        f.write_text("three", encoding="utf-8")
        replaced = sources.import_file(p, f, duplicate_policy="replace")
        assert replaced["item_id"] == first["item_id"]
        assert sources.get_text(p, first["item_id"]) == "three"
        assert sources.get_text(p, second["item_id"]) == "two"
        # Manually duplicated names make replacement ambiguous.
        dup_file = tmp_path / "dup.txt"
        dup_file.write_text("x", encoding="utf-8")
        sources.add_text(p, "dup.txt", "one copy")
        sources.add_text(p, "dup.txt", "another copy")
        dup_file.write_text("replacement", encoding="utf-8")
        with pytest.raises(ConflictError, match="ambiguous replacement"):
            sources.import_file(p, dup_file, duplicate_policy="replace")
    finally:
        p.close()


def test_p1_restore_rejects_missing_journal_only_blob(tmp_path):
    path = tmp_path / "missing-journal-blob.qlx"
    p = Project.create(path, "Missing Blob")
    try:
        f = tmp_path / "x.png"
        f.write_bytes(b"\x89PNG journal-only blob")
        src = sources.import_file(p, f)
        audit.undo_last(p)  # source gone; forward journal references blob
        assert sources.get(p, src["item_id"]) is None
        sha = src["sha256"]
    finally:
        p.close()
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("DELETE FROM source_blobs WHERE sha256 = ?", (sha,))
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match="not a valid qualix project"):
        restore_backup(path, tmp_path / "restored.qlx")
    p = Project.open(path, readonly=True)
    try:
        chk = p.self_check()
        assert chk["ok"] is False
        assert any(e.get("code") == "source_blob_missing"
                   for e in chk["v5_consistency_errors"])
    finally:
        p.close()


def test_p1_blob_validation_checks_beyond_10000_rows(tmp_path):
    path = tmp_path / "blobs.qlx"
    Project.create(path, "Blobs").close()
    conn = sqlite3.connect(path)
    try:
        rows = []
        for i in range(10001):
            data = f"blob-{i}".encode()
            rows.append((hashlib.sha256(data).hexdigest(), data, len(data), NOW))
        conn.executemany(
            "INSERT INTO source_blobs(sha256, data, size_bytes, created_at) "
            "VALUES (?,?,?,?)", rows)
        bad = rows[-1]
        replacement = b"X" * len(bad[1])
        conn.execute("UPDATE source_blobs SET data = ? WHERE sha256 = ?",
                     (replacement, bad[0]))
        conn.commit()
    finally:
        conn.close()
    p = Project.open(path, readonly=True)
    try:
        chk = p.self_check()
        assert chk["ok"] is False
        assert any("source_blob_sha_mismatch" in str(e.get("detail", ""))
                   for e in chk["v5_consistency_errors"])
    finally:
        p.close()


def test_p1_damaged_current_with_dataset_marker_is_not_repaired(tmp_path):
    path = tmp_path / "damaged-source.qlx"
    p = Project.create(path, "Damaged Source")
    try:
        sources.add_text(p, "S", "alpha")
    finally:
        p.close()
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript(
            """
            DROP INDEX IF EXISTS idx_sources_sha256;
            DROP INDEX IF EXISTS idx_sources_origin;
            DROP INDEX IF EXISTS idx_sources_batch;
            CREATE TABLE sources_old (
                item_id TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
                format TEXT NOT NULL, plain_text TEXT NOT NULL DEFAULT '',
                content BLOB, metadata TEXT NOT NULL DEFAULT '{}',
                word_count INTEGER NOT NULL DEFAULT 0,
                char_count INTEGER NOT NULL DEFAULT 0,
                modified_at TEXT NOT NULL);
            INSERT INTO sources_old
            SELECT item_id, format, plain_text, NULL, metadata,
                   word_count, char_count, modified_at FROM sources;
            DROP TABLE sources;
            ALTER TABLE sources_old RENAME TO sources;
            DROP TABLE source_blobs;
            """)
        # Keep the datasets tables and schema.v5.datasets marker (current shape).
        assert conn.execute(
            "SELECT 1 FROM meta WHERE key='schema.v5.datasets'").fetchone()
        assert db._v5_missing_additive(conn) is False
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match="not a valid qualix project"):
        restore_backup(path, tmp_path / "restored.qlx")
