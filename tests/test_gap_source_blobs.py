"""GAP-INGEST-04 core: source fingerprints, blob store, duplicate policies."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3

import pytest

from qualix.db import ConflictError, Project
from qualix.services import audit, coding, items, privacy, sources


def test_import_journal_keeps_only_blob_reference_and_undo_redo_bytes(tmp_path):
    fake = tmp_path / "evidence.png"
    payload = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 1024
    fake.write_bytes(payload)
    p = Project.create(tmp_path / "blob.qlx", "Blob")
    try:
        src = sources.import_file(p, fake)
        sid = src["item_id"]
        assert src["has_content"] is True
        assert src["sha256"] == hashlib.sha256(payload).hexdigest()
        assert src["origin"] == "local"
        assert src["blob_sha256"] == src["sha256"]
        assert src["metadata"]["sha256"] == src["sha256"]
        assert sources.get_content(p, sid) == payload
        assert p.scalar(
            "SELECT COUNT(*) FROM source_blobs WHERE sha256 = ?",
            (src["sha256"],)) == 1
        row = p.query_one("SELECT content, blob_sha256 FROM sources WHERE item_id = ?",
                          (sid,))
        assert row["content"] is None and row["blob_sha256"] == src["sha256"]
        journal = [dict(r) for r in p.query(
            "SELECT forward, inverse FROM command_journal")]
        assert journal
        b64 = base64.b64encode(payload).decode("ascii")
        for jr in journal:
            assert len(jr["forward"]) + len(jr["inverse"]) < 20_000
            assert b64[:64] not in jr["forward"]
            assert b64[:64] not in jr["inverse"]
            assert "\\u0089PNG" not in jr["forward"]
            assert src["blob_sha256"] in jr["forward"]
        audit.undo_last(p)
        assert sources.get(p, sid) is None
        audit.redo_last(p)
        assert sources.get_content(p, sid) == payload
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_duplicate_policies_rename_skip_fail_and_replace(tmp_path):
    src_file = tmp_path / "a.txt"
    src_file.write_text("one", encoding="utf-8")
    p = Project.create(tmp_path / "dups.qlx", "Dups")
    try:
        first = sources.import_file(p, src_file)
        assert first["name"] == "a.txt"
        # Default rename keeps both with a disambiguated name.
        second = sources.import_file(p, src_file)
        assert second["name"] == "a (2).txt"
        assert second["item_id"] != first["item_id"]
        # Skip returns the existing source and writes nothing.
        before = p.scalar("SELECT COUNT(*) FROM items")
        skipped = sources.import_file(p, src_file, duplicate_policy="skip")
        assert skipped["status"] == "skipped_duplicate"
        assert skipped["duplicate_of"] == first["item_id"]
        assert p.scalar("SELECT COUNT(*) FROM items") == before
        # Content duplicate under a different name is still skipped.
        renamed = tmp_path / "renamed.txt"
        renamed.write_text("one", encoding="utf-8")
        other = sources.import_file(p, renamed, duplicate_policy="skip")
        assert other["status"] == "skipped_duplicate"
        assert other["duplicate_of"] == first["item_id"]
        # Fail raises a conflict.
        with pytest.raises(ConflictError, match="IMPORT_DUPLICATE"):
            sources.import_file(p, src_file, duplicate_policy="fail")
        # Replace accepts corrected same-name content and is undoable.
        src_file.write_text("two", encoding="utf-8")
        replaced = sources.import_file(p, src_file, duplicate_policy="replace")
        assert replaced["item_id"] == first["item_id"]
        assert sources.get_text(p, first["item_id"]) == "two"
        assert sources.get_content(p, first["item_id"]) == b"two"
        audit.undo_last(p)
        assert sources.get_text(p, first["item_id"]) == "one"
        assert sources.get_content(p, first["item_id"]) == b"one"
        audit.redo_last(p)
        assert sources.get_text(p, first["item_id"]) == "two"
        # Coding references block replacement.
        code = coding.create_code(p, "Theme")
        coding.code_span(p, code["id"], first["item_id"], 0, 3)
        src_file.write_text("three", encoding="utf-8")
        with pytest.raises(ConflictError, match="REPLACE_BLOCKED_REFERENCES"):
            sources.import_file(p, src_file, duplicate_policy="replace")
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_v4_content_moves_to_blob_on_migration(tmp_path):
    path = tmp_path / "legacy-content.qlx"
    p = Project.create(path, "Legacy Content")
    try:
        src = sources.add_text(p, "Paper", "text", subtype="pdf",
                               content=b"%PDF-1.4 legacy bytes",
                               metadata={"source_file": "paper.pdf"})
        sid = src["item_id"]
    finally:
        p.close()
    # Rebuild the sources table in the pre-v5 shape containing raw content.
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
                format TEXT NOT NULL,
                plain_text TEXT NOT NULL DEFAULT '', content BLOB,
                metadata TEXT NOT NULL DEFAULT '{}',
                word_count INTEGER NOT NULL DEFAULT 0,
                char_count INTEGER NOT NULL DEFAULT 0,
                modified_at TEXT NOT NULL);
            INSERT INTO sources_old
            SELECT item_id, format, plain_text,
                   CAST('%PDF-1.4 legacy bytes' AS BLOB), metadata,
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
        assert p.scalar("PRAGMA user_version") == 5
        row = p.query_one("SELECT * FROM sources WHERE item_id = ?", (sid,))
        assert row["content"] is None
        assert row["blob_sha256"] == hashlib.sha256(
            b"%PDF-1.4 legacy bytes").hexdigest()
        assert row["sha256"] == row["blob_sha256"]
        assert row["origin"] == "local"
        assert sources.get_content(p, sid) == b"%PDF-1.4 legacy bytes"
        assert json.loads(row["metadata"])["sha256"] == row["sha256"]
        assert (tmp_path / "legacy-content.qlx.v4.bak").exists()
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_blob_gc_keeps_undo_and_withdrawal_purges_bytes(tmp_path):
    fake = tmp_path / "secret.png"
    payload = b"\x89PNG\r\n\x1a\nUNIQUE-BINARY-SECRET-4c91" + b"\x00" * 1024
    fake.write_bytes(payload)
    path = tmp_path / "gc.qlx"
    p = Project.create(path, "GC")
    try:
        src = sources.import_file(p, fake)
        sid = src["item_id"]
        items.delete(p, sid)
        sha = src["sha256"]
        # Undo snapshot keeps the blob reference alive.
        assert p.scalar("SELECT COUNT(*) FROM source_blobs WHERE sha256 = ?",
                        (sha,)) == 1
        audit.undo_last(p)
        assert sources.get_content(p, sid) == payload
    finally:
        p.close()
    p = Project.open(path)
    try:
        src = p.query_one(
            "SELECT item_id, sha256 FROM sources WHERE item_id = ?", (sid,))
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"], source_ids=[sid])
        result = privacy.withdraw_consent(p, consent["id"])
        assert result["ok"] if "ok" in result else True
        assert p.scalar("SELECT COUNT(*) FROM source_blobs") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()
    # After VACUUM the raw database file no longer contains the file magic.
    assert b"UNIQUE-BINARY-SECRET-4c91" not in path.read_bytes()
