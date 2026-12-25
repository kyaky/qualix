"""Storage reliability batch: schema v2 migration, lock, readonly, backup/restore, rescue."""

from __future__ import annotations

import base64
import json
import os
import socket
import sqlite3

import pytest

from qualix.db import Project, rescue_database, restore_backup
from qualix.lock import detect_sync_provider, lock_path_for
from qualix.services import audit, sources


def _make_v1_project(path):
    """Create a full v2 project, then downgrade its event_log/schema to v1."""
    Project.create(path, "Legacy").close()
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        DROP TRIGGER event_log_no_update;
        DROP TRIGGER event_log_no_delete;
        DROP INDEX idx_event_log_seq;
        DROP TABLE command_journal;
        DROP INDEX idx_event_log_time;
        ALTER TABLE event_log DROP COLUMN seq;
        ALTER TABLE event_log DROP COLUMN prev_hash;
        ALTER TABLE event_log DROP COLUMN hash;
        CREATE INDEX idx_event_log_time ON event_log(occurred_at);
        INSERT INTO event_log(id, occurred_at, user_id, event_type, item_id, detail)
        VALUES ('e1', '2026-01-01T00:00:00Z', NULL, 'legacy.event', 'x', '{"a":1}'),
               ('e2', '2026-01-02T00:00:00Z', NULL, 'legacy.event', 'y', '{"b":2}');
        PRAGMA user_version = 1;
        """
    )
    conn.commit()
    conn.close()


def test_v1_project_migrates_to_v2_with_backfilled_hash_chain(tmp_path):
    path = tmp_path / "legacy.qlx"
    _make_v1_project(path)

    p = Project.open(path)
    try:
        assert p.scalar("PRAGMA user_version") == 5
        rows = p.query("SELECT seq, prev_hash, hash FROM event_log ORDER BY seq")
        assert [r["seq"] for r in rows] == [1, 2]
        assert len(rows[0]["hash"]) == 64
        assert rows[1]["prev_hash"] == rows[0]["hash"]
        assert p.scalar(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='command_journal'"
        ) == 1
        assert audit.verify_chain(p)["ok"] is True
        with pytest.raises(sqlite3.DatabaseError):
            p.execute("UPDATE event_log SET detail = '{}' WHERE seq = 1")
        with pytest.raises(sqlite3.DatabaseError):
            p.execute("DELETE FROM event_log WHERE seq = 1")
        assert p.self_check()["ok"] is True
    finally:
        p.close()
    backup = tmp_path / "legacy.qlx.v1.bak"
    assert backup.is_file()
    c = sqlite3.connect(backup)
    try:
        assert c.execute("PRAGMA user_version").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM event_log").fetchone()[0] == 2
    finally:
        c.close()


def test_new_project_is_v2_and_self_check_reports_health(tmp_path):
    p = Project.create(tmp_path / "new.qlx", "New")
    try:
        assert p.scalar("PRAGMA user_version") == 5
        chk = p.self_check()
        assert chk["schema_version"] == 5
        assert chk["expected_schema_version"] == 5
        assert chk["integrity"] == "ok"
        assert chk["foreign_key_violations"] == 0
        assert chk["ok"] is True
    finally:
        p.close()


def test_single_writer_lock_blocks_foreign_process_and_recovers_stale(tmp_path):
    path = tmp_path / "locked.qlx"
    p = Project.create(path, "Lock")
    p2 = None
    try:
        assert lock_path_for(path).exists()
        # Same-process handles share the lock (needed for concurrent web
        # requests) and the lock survives until the last handle closes.
        p2 = Project.open(path)
        p.close()
        assert lock_path_for(path).exists()
        p = None
        p2.close()
        p2 = None
        assert not lock_path_for(path).exists()
    finally:
        if p is not None:
            p.close()
        if p2 is not None:
            p2.close()

    # An active lock held by another host/process is refused.
    lp = lock_path_for(path)
    lp.write_text(json.dumps({
        "pid": 424242, "host": "another-host",
        "acquired_at": "2026-01-01T00:00:00Z",
    }), encoding="utf-8")
    with pytest.raises(PermissionError, match="locked"):
        Project.open(path)

    # A stale lock from a dead local pid is reclaimed automatically.
    lp.write_text(json.dumps({
        "pid": 99999999, "host": socket.gethostname(),
        "acquired_at": "2026-01-01T00:00:00Z",
    }), encoding="utf-8")
    p3 = Project.open(path)
    try:
        assert p3.info()["title"] == "Lock"
    finally:
        p3.close()


def test_readonly_open_does_not_take_lock_and_refuses_writes(tmp_path):
    path = tmp_path / "ro.qlx"
    p = Project.create(path, "RO")
    src = sources.add_text(p, "Doc", "read me")
    p.close()

    ro = Project.open(path, readonly=True)
    try:
        assert not lock_path_for(path).exists()
        assert sources.get_text(ro, src["item_id"]) == "read me"
        with pytest.raises(PermissionError, match="read-only"):
            sources.add_text(ro, "Nope", "cannot write")
    finally:
        ro.close()
    assert not lock_path_for(path).exists()


def test_backup_restore_roundtrip_and_validation(tmp_path):
    path = tmp_path / "study.qlx"
    backup = tmp_path / "study.backup.qlx"
    p = Project.create(path, "Study")
    sources.add_text(p, "Keep me", "Important interview data.")
    p.backup(backup)
    p.execute("DELETE FROM sources")
    p.execute("DELETE FROM items")
    p.conn.commit()
    p.close()

    # Restoring over an existing project requires overwrite=True.
    with pytest.raises(FileExistsError):
        restore_backup(backup, path)
    restore_backup(backup, path, overwrite=True)
    p2 = Project.open(path)
    try:
        assert [s["name"] for s in sources.list_sources(p2)] == ["Keep me"]
        assert p2.self_check()["ok"] is True
    finally:
        p2.close()

    bad = tmp_path / "not-a-backup.qlx"
    bad.write_text("not sqlite", encoding="utf-8")
    with pytest.raises(ValueError, match="SQLite"):
        restore_backup(bad, tmp_path / "other.qlx", overwrite=True)


def test_rescue_exports_readable_tables_and_bytes(tmp_path):
    path = tmp_path / "rescue.qlx"
    p = Project.create(path, "Rescue")
    src = sources.add_text(p, "Blob", "hello", content=b"\x00\x01\xff")
    p.close()

    out = tmp_path / "rescue.json"
    report = rescue_database(path, out)
    assert report["written"] == str(out)
    assert report["errors"] == []
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["errors"] == []
    assert len(payload["tables"]["items"]) == 1
    row = next(r for r in payload["tables"]["sources"] if r["item_id"] == src["item_id"])
    assert base64.b64decode(row["content"]["__bytes_b64__"]) == b"\x00\x01\xff"
    names = payload["tables"].keys()
    assert "source_fts_data" not in names


def test_sync_provider_detection():
    assert detect_sync_provider(r"C:\Users\someone\OneDrive\study.qlx") == "OneDrive"
    assert detect_sync_provider(r"C:\Users\someone\OneDrive - Contoso\study.qlx") == "OneDrive"
    assert detect_sync_provider(r"C:\Users\someone\Dropbox\study.qlx") == "Dropbox"
    assert detect_sync_provider(r"C:\Users\someone\Documents\study.qlx") is None
