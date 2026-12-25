"""Native media fixture extraction: bridge manifest validation and blob staging."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from qualix.db import Project
from qualix.importers.legacy_project import import_legacy_export
from qualix.services import audit as audit_svc
from qualix.services import sources as sources_svc

PDF_A = b"%PDF-1.7\n" + (b"0123456789abcdef" * 2048)
PDF_B = b"%PDF-1.7\n" + (b"fedcba9876543210" * 2048)
PNG = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 4096)


def _item(item_id: str, type_id: int, name: str) -> dict:
    return {
        "Id": item_id, "TypeId": type_id, "Name": name,
        "System": False, "ReadOnly": False, "Aggregate": False,
    }


def _source(item_id: str, source_type: int, text: str = "") -> dict:
    return {
        "Item_Id": item_id, "TypeId": source_type, "PlainText": text,
        "LengthX": len(text), "LengthY": 0, "LengthZ": 0,
    }


def _manifest(item_id: str, item_type: int, data: bytes,
              token: str | None = None, **overrides) -> dict:
    entry = {
        "item_id": item_id, "item_type": item_type, "source_type": 0,
        "byte_length": len(data), "token": token or hashlib.sha256(data).hexdigest()[:32],
        "sha256": hashlib.sha256(data).hexdigest(), "status": "ok",
    }
    entry.update(overrides)
    return entry


def _payload(items: list[dict], sources: list[dict], media: list[dict]) -> dict:
    return {
        "project": [{"Title": "Media fixture"}],
        "users": [], "items": items, "sources": sources,
        "roles": [], "coding_references": [], "links": [],
        "queries": [], "matrices": [], "categories": [],
        "search_folders": [], "framework_matrices": [],
        "datasets": [], "media": media,
    }


def test_media_manifest_validation_dedup_and_diagnostics(tmp_path):
    p = Project.create(tmp_path / "media.qlx", "Media")
    staging = tmp_path / "staging"
    staging.mkdir()
    tokens = {
        "pdf-a": "a" * 32,
        "pdf-b": "b" * 32,
        "png": "c" * 32,
        "bad": "d" * 32,
        "hash": "e" * 32,
        "size": "f" * 32,
        "traversal": "../evil",
    }
    files = {
        "pdf-a": PDF_A, "pdf-b": PDF_A, "png": PNG,
        "bad": PDF_A, "hash": PDF_B, "size": PDF_B,
        "traversal": PDF_A,
    }
    for name, data in files.items():
        if name == "traversal":
            continue
        (staging / f"{tokens[name]}.bin").write_bytes(data)
    ids = {
        "pdf-a": "11111111-1111-4111-8111-111111111111",
        "pdf-b": "22222222-2222-4222-8222-222222222222",
        "png": "33333333-3333-4333-8333-333333333333",
        "bad": "44444444-4444-4444-8444-444444444444",
        "hash": "55555555-5555-4555-8555-555555555555",
        "size": "66666666-6666-4666-8666-666666666666",
        "traversal": "77777777-7777-4777-8777-777777777777",
        "missing": "88888888-8888-4888-8888-888888888888",
    }
    items = [
        _item(ids["pdf-a"], 34, "a.pdf"),
        _item(ids["pdf-b"], 34, "b.pdf"),
        _item(ids["png"], 33, "c.png"),
        _item(ids["bad"], 33, "bad.png"),
        _item(ids["hash"], 34, "hash.pdf"),
        _item(ids["size"], 34, "size.pdf"),
        _item(ids["traversal"], 34, "evil.pdf"),
        _item(ids["missing"], 32, "missing.mp4"),
    ]
    sources = [
        _source(ids["pdf-a"], 11), _source(ids["pdf-b"], 11),
        _source(ids["png"], 12), _source(ids["bad"], 12),
        _source(ids["hash"], 11), _source(ids["size"], 11),
        _source(ids["traversal"], 11), _source(ids["missing"], 18),
    ]
    media = [
        _manifest(ids["pdf-a"], 34, PDF_A, tokens["pdf-a"]),
        # Same bytes and token represent content dedup across sources.
        _manifest(ids["pdf-b"], 34, PDF_A, tokens["pdf-b"]),
        _manifest(ids["png"], 33, PNG, tokens["png"]),
        _manifest(ids["bad"], 33, PDF_A, tokens["bad"]),
        _manifest(ids["hash"], 34, PDF_B, tokens["hash"],
                  sha256="0" * 64),
        _manifest(ids["size"], 34, PDF_B, tokens["size"],
                  byte_length=len(PDF_B) + 5),
        _manifest(ids["traversal"], 34, PDF_A, tokens["traversal"]),
    ]
    try:
        report = import_legacy_export(
            p, _payload(items, sources, media), media_dir=staging)
        assert report["media_extracted"] == 3
        assert report["media_bytes"] == len(PDF_A) * 2 + len(PNG)
        assert report["media_deduped"] == 1
        assert report["media_by_type"] == {"pdf": 2, "picture": 1}
        reasons = {d["item_id"]: d["reason"] for d in report["media_diagnostics"]}
        assert reasons[ids["bad"]] == "format_mismatch"
        assert reasons[ids["hash"]] == "hash_mismatch"
        assert reasons[ids["size"]] == "size_mismatch"
        assert reasons[ids["traversal"]] == "invalid_token"
        assert reasons[ids["missing"]] == "missing_content"
        assert report["media_skipped"] == 5
        assert sources_svc.get_content(p, ids["pdf-a"]) == PDF_A
        assert sources_svc.get_content(p, ids["png"]) == PNG
        assert sources_svc.get_content(p, ids["bad"]) is None
        assert sources_svc.get_content(p, ids["missing"]) is None
        # Only two distinct blobs are stored (PDF_A shared).
        assert p.scalar("SELECT COUNT(*) FROM source_blobs") == 2
        # Raw bytes never enter journal snapshots or the report payload.
        journal = p.scalar("SELECT forward FROM command_journal "
                           "WHERE command_type = 'legacy.import'") or ""
        assert len(journal) < 2_000_000
        assert "JVBERi" not in journal  # base64 PDF prefix
        assert sources_svc.get_content(p, ids["pdf-a"]) == PDF_A
        # Undo/redo keeps the blob reference; GC preserves journal snapshots.
        assert audit_svc.undo_last(p)["undone"] is True
        assert p.scalar("SELECT COUNT(*) FROM sources") == 0
        assert sources_svc.gc_source_blobs(p) == 0
        assert audit_svc.redo_last(p)["redone"] is True
        assert sources_svc.get_content(p, ids["pdf-a"]) == PDF_A
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_store_blob_path_streams_and_rejects_collision(tmp_path):
    p = Project.create(tmp_path / "blob.qlx", "Blob")
    try:
        file_a = tmp_path / "a.bin"
        file_a.write_bytes(PDF_A)
        sha = hashlib.sha256(PDF_A).hexdigest()
        with p.transaction():
            assert sources_svc.store_blob_path(
                p, file_a, sha256=sha, byte_length=len(PDF_A)) == sha
        assert bytes(p.scalar("SELECT data FROM source_blobs WHERE sha256 = ?",
                              (sha,))) == PDF_A
        # Existing blob is accepted only when its bytes match the stream.
        with p.transaction():
            assert sources_svc.store_blob_path(
                p, file_a, sha256=sha, byte_length=len(PDF_A)) == sha
        other = tmp_path / "other.bin"
        other.write_bytes(PDF_B)
        try:
            with p.transaction():
                sources_svc.store_blob_path(
                    p, other, sha256=sha, byte_length=len(PDF_B))
            raise AssertionError("expected size collision")
        except ValueError:
            pass
        assert bytes(p.scalar("SELECT data FROM source_blobs WHERE sha256 = ?",
                              (sha,))) == PDF_A
    finally:
        p.close()


def test_real_media_sample_extracts_native_pdfs(tmp_path):
    sample = os.environ.get("QUALIX_NVIVO_MEDIA_SAMPLE", "").strip()
    if not sample or not Path(sample).is_file():
        pytest.skip("set QUALIX_NVIVO_MEDIA_SAMPLE to a media-bearing .nvp file")
    from qualix.importers.nvp_project import import_nvp_project
    src = Path(sample)
    before = hashlib.sha256(src.read_bytes()).hexdigest()
    p = Project.create(tmp_path / "real-media.qlx", "Real media")
    try:
        report = import_nvp_project(p, src, timeout=600)
        pdfs = int(report.get("media_by_type", {}).get("pdf", 0))
        assert pdfs >= 1
        assert report["media_extracted"] == sum(
            int(v) for v in report["media_by_type"].values())
        rows = p.query(
            "SELECT item_id FROM sources WHERE blob_sha256 IS NOT NULL")
        assert len(rows) == report["media_extracted"]
        checked_pdf = 0
        for row in rows:
            data = sources_svc.get_content(p, row["item_id"])
            assert data is not None and len(data) > 0
            fmt = p.scalar("SELECT format FROM sources WHERE item_id = ?",
                           (row["item_id"],))
            if fmt == "pdf":
                assert data.startswith(b"%PDF-")
                checked_pdf += 1
        assert checked_pdf == pdfs
        assert p.self_check()["ok"] is True
        assert hashlib.sha256(src.read_bytes()).hexdigest() == before
    finally:
        p.close()
