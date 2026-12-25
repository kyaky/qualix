"""Operational reliability: interrupted imports, rollback and backup recovery."""

from __future__ import annotations

import sqlite3

import pytest

from qualix.constants import SourceFormat
from qualix.db import Project, restore_backup
from qualix.importers import legacy_project
from qualix.services import audit
from qualix.services import sources as sources_svc


def _payload() -> dict:
    return {
        "project": [{"Title": "Ops"}],
        "users": [],
        "items": [
            {"Id": "11111111-1111-4111-8111-111111111111", "TypeId": 2,
             "Name": "note.txt"},
        ],
        "sources": [
            {"Item_Id": "11111111-1111-4111-8111-111111111111", "TypeId": 0,
             "PlainText": "body", "LengthX": 4, "LengthY": 0, "LengthZ": 0},
        ],
        "roles": [], "coding_references": [], "links": [],
        "queries": [], "matrices": [], "categories": [],
        "search_folders": [], "framework_matrices": [],
        "datasets": [], "media": [],
    }


def test_interrupted_import_rolls_back_completely(tmp_path, monkeypatch):
    p = Project.create(tmp_path / "ops.qlx", "Ops")
    try:
        baseline = (
            p.scalar("SELECT COUNT(*) FROM items"),
            p.scalar("SELECT COUNT(*) FROM sources"),
            p.scalar("SELECT COUNT(*) FROM command_journal"),
            p.scalar("SELECT COUNT(*) FROM event_log"),
        )

        def boom(*args, **kwargs):
            raise RuntimeError("simulated interruption")

        monkeypatch.setattr(legacy_project, "_extract_native_media", boom)
        with pytest.raises(RuntimeError, match="interruption"):
            legacy_project.import_legacy_export(p, _payload())
        after = (
            p.scalar("SELECT COUNT(*) FROM items"),
            p.scalar("SELECT COUNT(*) FROM sources"),
            p.scalar("SELECT COUNT(*) FROM command_journal"),
            p.scalar("SELECT COUNT(*) FROM event_log"),
        )
        assert after == baseline
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_disk_full_during_media_attach_rolls_back_blob(tmp_path, monkeypatch):
    p = Project.create(tmp_path / "disk.qlx", "Disk")
    staging = tmp_path / "staging"
    staging.mkdir()
    import hashlib
    data = b"%PDF-1.7\n" + b"x" * 2048
    token = hashlib.sha256(data).hexdigest()[:32]
    (staging / f"{token}.bin").write_bytes(data)
    payload = _payload()
    payload["items"] = [
        {"Id": "22222222-2222-4222-8222-222222222222", "TypeId": 34,
         "Name": "paper.pdf"}]
    payload["sources"] = [
        {"Item_Id": "22222222-2222-4222-8222-222222222222", "TypeId": 11,
         "PlainText": "", "LengthX": 0, "LengthY": 0, "LengthZ": 0}]
    payload["media"] = [{
        "item_id": "22222222-2222-4222-8222-222222222222",
        "item_type": 34, "source_type": 11, "byte_length": len(data),
        "token": token, "sha256": hashlib.sha256(data).hexdigest(),
        "status": "ok"}]
    try:
        before = (p.scalar("SELECT COUNT(*) FROM items"),
                  p.scalar("SELECT COUNT(*) FROM source_blobs"),
                  p.scalar("SELECT COUNT(*) FROM command_journal"))

        def full(*args, **kwargs):
            raise sqlite3.OperationalError("database or disk is full")

        monkeypatch.setattr(sources_svc, "store_blob_path", full)
        with pytest.raises(sqlite3.OperationalError, match="disk is full"):
            legacy_project.import_legacy_export(
                p, payload, media_dir=staging)
        after = (p.scalar("SELECT COUNT(*) FROM items"),
                 p.scalar("SELECT COUNT(*) FROM source_blobs"),
                 p.scalar("SELECT COUNT(*) FROM command_journal"))
        assert after == before
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_backup_and_restore_preserve_media_blob_and_audit(tmp_path):
    path = tmp_path / "backup.qlx"
    p = Project.create(path, "Backup")
    pdf = b"%PDF-1.7\n" + b"z" * 1024
    try:
        src = sources_svc.add_text(
            p, "paper.pdf", "text", subtype=SourceFormat.PDF, content=pdf)
        backup_path = p.backup(tmp_path / "backup.sqlite")
        assert sources_svc.get_content(p, src["item_id"]) == pdf
        # Delete the source after backup; restore must recover bytes and audit.
        from qualix.services import items as items_svc
        items_svc.delete(p, src["item_id"])
        p.close()
        p = None
        restore_backup(backup_path, path, overwrite=True)
        restored = Project.open(path)
        try:
            assert sources_svc.get_content(restored, src["item_id"]) == pdf
            assert restored.self_check()["ok"] is True
            assert audit.verify_chain(restored)["ok"] is True
        finally:
            restored.close()
    finally:
        if p is not None:
            p.close()
