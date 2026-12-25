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
        if before == "8deb996c2e37748dae37bafad89550e44c7380eeaa15203cac2b6b1b9d89dc6a":
            assert report["media_extracted"] == 14
            assert report["media_bytes"] == 14284394
            assert report["media_by_type"] == {"pdf": 14}
            assert report["media_skip_reasons"] == {"missing_content": 2}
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


def test_duplicate_and_conflicting_manifest_entries_are_rejected(tmp_path):
    p = Project.create(tmp_path / "dups.qlx", "Dups")
    staging = tmp_path / "staging"
    staging.mkdir()
    token = "1" * 32
    (staging / f"{token}.bin").write_bytes(PDF_A)
    sid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    sid2 = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    items = [_item(sid, 34, "one.pdf"), _item(sid2, 34, "two.pdf")]
    sources = [_source(sid, 11), _source(sid2, 11)]
    good = _manifest(sid, 34, PDF_A, token)
    bad1 = dict(good, item_id=sid2, sha256="f" * 64)
    bad2 = dict(good, item_id=sid2, status="oversized")
    media = [good, dict(good), bad1, bad2]
    try:
        report = import_legacy_export(
            p, _payload(items, sources, media), media_dir=staging)
        # Identical repeat for sid counts once; conflicting duplicates for
        # sid2 reject both entries and attach neither object.
        assert report["media_extracted"] == 1
        assert report["media_duplicate_entries_ignored"] == 1
        reasons = {d["item_id"]: d["reason"] for d in report["media_diagnostics"]}
        assert reasons[sid2] == "conflicting_duplicate"
        assert sources_svc.get_content(p, sid) == PDF_A
        assert sources_svc.get_content(p, sid2) is None
    finally:
        p.close()


def test_manifest_structure_and_python_budgets_are_strict(tmp_path, monkeypatch):
    staging = tmp_path / "staging"
    staging.mkdir()
    tokens = {c: c * 32 for c in "abcd"}
    for c in tokens:
        (staging / f"{tokens[c]}.bin").write_bytes(PDF_A)
    ids = {c: f"{c}" * 8 + "-" + "1" * 4 + "-4" + "1" * 3 + "-8" + "1" * 3 + "-" + "1" * 12 for c in tokens}
    items = [_item(ids[c], 34, f"{c}.pdf") for c in "abcd"]
    sources = [_source(ids[c], 11) for c in "abcd"]
    media = [
        _manifest(ids["a"], 34, PDF_A, tokens["a"], byte_length="100"),
        _manifest(ids["b"], 34, PDF_A, tokens["b"], byte_length=True),
        dict(_manifest(ids["c"], 34, PDF_A, tokens["c"]), item_type=33),
        _manifest(ids["d"], 34, PDF_A, tokens["d"], status="weird"),
    ]
    # Invalid explicit configuration fails the import instead of silently
    # falling back to defaults.
    monkeypatch.setenv("QUALIX_NVP_MAX_MEDIA_BYTES", "not-a-number")
    p0 = Project.create(tmp_path / "strict0.qlx", "Strict0")
    try:
        try:
            import_legacy_export(
                p0, _payload(items, sources, media), media_dir=staging)
            raise AssertionError("expected configuration error")
        except ValueError as exc:
            assert "QUALIX_NVP_MAX_MEDIA_BYTES" in str(exc)
        assert p0.scalar("SELECT COUNT(*) FROM sources") == 0
    finally:
        p0.close()
    media_ok = [_manifest(ids["a"], 34, PDF_A, tokens["a"])]
    monkeypatch.setenv("QUALIX_NVP_MAX_MEDIA_BYTES", "10")
    p1 = Project.create(tmp_path / "strict1.qlx", "Strict1")
    try:
        report = import_legacy_export(
            p1, _payload([items[0]], [sources[0]], media_ok), media_dir=staging)
        assert report["media_extracted"] == 0
        assert report["media_skip_reasons"] == {"oversized": 1}
    finally:
        p1.close()
    monkeypatch.setenv("QUALIX_NVP_MAX_MEDIA_BYTES", str(len(PDF_A) + 10))
    monkeypatch.setenv("QUALIX_NVP_MAX_MEDIA_TOTAL_BYTES", "1")
    p2 = Project.create(tmp_path / "strict2.qlx", "Strict2")
    try:
        report2 = import_legacy_export(
            p2, _payload([items[0]], [sources[0]], media_ok), media_dir=staging)
        assert report2["media_skipped"] >= 1
        assert "total_oversized" in report2["media_skip_reasons"]
    finally:
        p2.close()
    monkeypatch.delenv("QUALIX_NVP_MAX_MEDIA_TOTAL_BYTES")
    p3 = Project.create(tmp_path / "strict3.qlx", "Strict3")
    try:
        report3 = import_legacy_export(
            p3, _payload(items, sources, media), media_dir=staging)
        reasons = {d["item_id"]: d["reason"] for d in report3["media_diagnostics"]}
        assert reasons[ids["a"]] == "invalid_length"
        assert reasons[ids["b"]] == "invalid_length"
        assert reasons[ids["c"]] == "subtype_mismatch"
        assert reasons[ids["d"]] == "invalid_status"
        assert report3["media_extracted"] == 0
    finally:
        p3.close()

def test_store_blob_path_hashes_stream_actually_written(tmp_path):
    p = Project.create(tmp_path / "race.qlx", "Race")
    try:
        file_a = tmp_path / "a.bin"
        file_a.write_bytes(PDF_A)
        sha = hashlib.sha256(PDF_A).hexdigest()
        # Same length, different bytes after validation: the store must reject.
        mutated = b"%PDF-1.7\n" + b"X" + PDF_A[len(b"%PDF-1.7\n") + 1:]
        file_a.write_bytes(mutated)
        try:
            with p.transaction():
                sources_svc.store_blob_path(
                    p, file_a, sha256=sha, byte_length=len(PDF_A))
            raise AssertionError("expected stream integrity failure")
        except ValueError:
            pass
        assert p.scalar("SELECT COUNT(*) FROM source_blobs") == 0
    finally:
        p.close()


def test_legacy_media_content_duplicates_use_blob_digest(tmp_path):
    p = Project.create(tmp_path / "dupsrc.qlx", "Dup source")
    staging = tmp_path / "staging"
    staging.mkdir()
    token = "9" * 32
    (staging / f"{token}.bin").write_bytes(PDF_A)
    sid = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    try:
        report = import_legacy_export(
            p,
            _payload([_item(sid, 34, "paper.pdf")],
                     [_source(sid, 11, text="plain text digest differs")],
                     [_manifest(sid, 34, PDF_A, token)]),
            media_dir=staging,
        )
        assert report["media_extracted"] == 1
        binary_sha = hashlib.sha256(PDF_A).hexdigest()
        dups = sources_svc.find_duplicates(p, None, "other-name.pdf", binary_sha)
        assert any(d["item_id"] == sid and d["kind"] == "same_content"
                   for d in dups)
        # The plaintext digest remains separately available in sha256.
        assert p.scalar("SELECT blob_sha256 FROM sources WHERE item_id = ?",
                        (sid,)) == binary_sha
        assert p.scalar("SELECT sha256 FROM sources WHERE item_id = ?",
                        (sid,)) != binary_sha
    finally:
        p.close()


def test_imported_dynamic_sets_expose_unsupported_membership(tmp_path):
    from qualix.services import queries as queries_svc
    from qualix.services import sets as sets_svc
    p = Project.create(tmp_path / "sets.qlx", "Sets")
    try:
        sid = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
        report = import_legacy_export(p, {
            "project": [{"Title": "Sets"}], "users": [],
            "items": [_item(sid, 50, "Imported dynamic set")],
            "sources": [],
            "search_folders": [{"Item_Id": sid,
                                "Criteria": "<SearchFolder><Criteria/></SearchFolder>"}],
            "roles": [], "coding_references": [], "links": [],
            "queries": [], "matrices": [], "categories": [],
            "framework_matrices": [], "datasets": [], "media": [],
        })
        assert report["compatibility"]["metadata_only"]["dynamic_sets"] == 1
        row = sets_svc.get(p, sid)
        assert row is not None
        public = sets_svc.public_set(p, row)
        assert public["executable"] is False
        assert public["count"] is None
        assert public["execution_reason"] == "legacy_criteria_unsupported"
        try:
            sets_svc.members(p, sid)
            raise AssertionError("expected unsupported criteria error")
        except ValueError as exc:
            assert "legacy_criteria_unsupported" in str(exc)
        try:
            queries_svc.sources_for_scope(p, [sid])
            raise AssertionError("expected scope resolution error")
        except ValueError as exc:
            assert "legacy_criteria_unsupported" in str(exc)
    finally:
        p.close()
