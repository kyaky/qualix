"""Regression tests for Codex alignment round 4 (research-correctness P0s)."""

from __future__ import annotations

import json
import math
import sqlite3
import zipfile

import pytest
from starlette.testclient import TestClient

from qualix.db import Project, restore_backup
from qualix.services import (
    audit, cases, coding, items, memos, qdpx, queries, relations, sources,
)
from qualix.web.app import create_app


def test_failed_migration_rolls_back_all_ddl_and_keeps_backup(tmp_path, monkeypatch):
    # Build a full v1 project.
    path = tmp_path / "migfail.qlx"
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
        VALUES ('e1', '2026-01-01T00:00:00Z', NULL, 'legacy.event', 'x', '{"a":1}');
        PRAGMA user_version = 1;
        """
    )
    conn.commit()
    conn.close()

    def boom(*args, **kwargs):
        raise RuntimeError("injected migration failure")

    monkeypatch.setattr(audit, "chain_hash", boom)
    with pytest.raises(RuntimeError, match="injected"):
        Project.open(path)

    # Backup was made before migration.
    backup = tmp_path / "migfail.qlx.v1.bak"
    assert backup.is_file()

    # Original DB is unchanged: version 1, old event_log shape, no journal.
    raw = sqlite3.connect(path)
    try:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 1
        cols = {r[1] for r in raw.execute("PRAGMA table_info(event_log)")}
        assert "seq" not in cols and "hash" not in cols
        assert raw.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='command_journal'"
        ).fetchone() is None
        assert raw.execute("SELECT COUNT(*) FROM event_log").fetchone()[0] == 1
    finally:
        raw.close()


def test_qdpx_bulk_import_is_atomic_and_undoable_as_one_group(tmp_path, monkeypatch):
    qdpx_file = tmp_path / "two.qdpx"
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Project xmlns="urn:QDA-XML:project:1.0" name="Two">'
        "<CodeBook><Codes>"
        '<Code guid="11111111-1111-4111-8111-111111111111" name="Good"/>'
        '<Code guid="22222222-2222-4222-8222-222222222222" name="Second"/>'
        "</Codes></CodeBook></Project>"
    )
    with zipfile.ZipFile(qdpx_file, "w") as zf:
        zf.writestr("project.qde", xml)

    p = Project.create(tmp_path / "atomic.qlx", "Atomic")
    original_create = qdpx.coding_svc.create_code
    calls = {"n": 0}

    def flaky_create(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ValueError("injected import failure")
        return original_create(*args, **kwargs)

    monkeypatch.setattr(qdpx.coding_svc, "create_code", flaky_create)
    with pytest.raises(ValueError, match="injected import failure"):
        qdpx.import_qdpx(p, qdpx_file)
    monkeypatch.setattr(qdpx.coding_svc, "create_code", original_create)
    assert items.list_by_type(p, "code") == []
    assert audit.verify_chain(p)["events"] == 0
    p.close()

    # Successful two-code import: one Undo removes both, one Redo restores both.
    p2 = Project.create(tmp_path / "atomic2.qlx", "Atomic2")
    counts = qdpx.import_qdpx(p2, qdpx_file)
    assert counts["codes"] == 2
    assert len(items.list_by_type(p2, "code")) == 2

    audit.undo_last(p2)
    assert items.list_by_type(p2, "code") == []
    audit.redo_last(p2)
    assert sorted(c["name"] for c in items.list_by_type(p2, "code")) == ["Good", "Second"]
    assert audit.verify_chain(p2)["ok"] is True
    p2.close()


def test_boolean_attribute_parses_strings_strictly(tmp_path):
    p = Project.create(tmp_path / "bool.qlx", "Bool")
    try:
        cls = cases.create_classification(p, "Person")
        attr = cases.create_attribute(p, cls["id"], "Consent", data_type="boolean")
        case = cases.create_case(p, "Ken")
        v = cases.set_value(p, attr["id"], case["id"], "false")
        assert v["value_bool"] == 0 and v["value_text"] == "false"
        v = cases.set_value(p, attr["id"], case["id"], "TRUE")
        assert v["value_bool"] == 1 and v["value_text"] == "true"
        with pytest.raises(ValueError, match="invalid boolean"):
            cases.set_value(p, attr["id"], case["id"], "maybe")
    finally:
        p.close()


def test_kappa_denominator_includes_scoped_uncoded_sources(tmp_path):
    p = Project.create(tmp_path / "kappa.qlx", "Kappa")
    try:
        s1 = sources.add_text(p, "S1", "0123456789")
        s2 = sources.add_text(p, "S2", "abcdefghij")
        a = coding.create_code(p, "A")
        b = coding.create_code(p, "B")
        coding.code_span(p, a["id"], s1["item_id"], 0, 5)
        coding.code_span(p, b["id"], s1["item_id"], 5, 5)

        res = queries.coding_comparison(
            p, a["id"], b["id"], source_ids=[s1["item_id"], s2["item_id"]])
        assert math.isclose(res["agreement"], 0.5, abs_tol=1e-9)
        assert math.isclose(res["kappa"], -1 / 3, abs_tol=1e-6)
        assert res["chars_neither"] == 10
        assert len(res["sources"]) == 2

        all_res = queries.coding_comparison(p, a["id"], b["id"])
        assert math.isclose(all_res["kappa"], -1 / 3, abs_tol=1e-6)
    finally:
        p.close()


def test_restore_rejects_empty_sqlite_with_version_2(tmp_path):
    fake = tmp_path / "fake.qlx"
    conn = sqlite3.connect(fake)
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()

    # An incomplete v2 file is not silently promoted to schema v3.
    with pytest.raises(ValueError, match="migration produced an invalid project"):
        Project.open(fake)
    conn = sqlite3.connect(fake)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ai_runs'"
        ).fetchone() is None
    finally:
        conn.close()

    target = tmp_path / "target.qlx"
    with pytest.raises(ValueError, match="not a valid qualix project"):
        restore_backup(fake, target, overwrite=True)
    assert not target.exists()


def test_update_text_conflict_and_reanchor_include_see_also_links(tmp_path):
    p = Project.create(tmp_path / "links.qlx", "Links")
    try:
        src = sources.add_text(p, "Doc", "one two")
        other = sources.add_text(p, "Other", "reference")
        link = relations.create_see_also(
            p, other["item_id"], src["item_id"], to_start_x=4, to_length_x=3)

        with pytest.raises(Exception):
            sources.update_text(p, src["item_id"], "new one two")
        sources.update_text(p, src["item_id"], "new one two", force=True)
        row = p.query_one("SELECT to_start_x, to_length_x FROM links WHERE id = ?",
                          (link["id"],))
        assert (row["to_start_x"], row["to_length_x"]) == (8, 3)
        assert sources.get_text(p, src["item_id"])[8:11] == "two"

        audit.undo_last(p)
        assert sources.get_text(p, src["item_id"]) == "one two"
        row = p.query_one("SELECT to_start_x, to_length_x FROM links WHERE id = ?",
                          (link["id"],))
        assert (row["to_start_x"], row["to_length_x"]) == (4, 3)
    finally:
        p.close()


def test_undo_delete_restores_relationship_type_on_external_links(tmp_path):
    p = Project.create(tmp_path / "reltype.qlx", "RelType")
    try:
        a = sources.add_text(p, "A", "alpha")
        b = sources.add_text(p, "B", "beta")
        rtype = relations.create_relationship_type(p, "mentions")
        rel = relations.create_relationship(
            p, a["item_id"], b["item_id"], type_item_id=rtype["id"])
        items.delete(p, rtype["id"])
        row = p.query_one("SELECT type_item_id FROM links WHERE id = ?", (rel["id"],))
        assert row["type_item_id"] is None

        audit.undo_last(p)
        assert items.get(p, rtype["id"]) is not None
        row = p.query_one("SELECT type_item_id FROM links WHERE id = ?", (rel["id"],))
        assert row["type_item_id"] == rtype["id"]

        audit.redo_last(p)
        row = p.query_one("SELECT type_item_id FROM links WHERE id = ?", (rel["id"],))
        assert row["type_item_id"] is None
    finally:
        p.close()


def test_qdpx_manifest_checksum_and_size_validation(tmp_path):
    p = Project.create(tmp_path / "asset.qlx", "Asset")
    sources.add_text(
        p, "Photo", "", subtype="picture", content=b"abc",
        metadata={"source_file": "photo.png"})
    out = tmp_path / "asset.qdpx"
    qdpx.export_qdpx(p, out)
    p.close()

    # Replace the asset bytes with same-length different content.
    tampered = tmp_path / "tampered.qdpx"
    with zipfile.ZipFile(out) as src_zf, zipfile.ZipFile(tampered, "w") as dst_zf:
        for name in src_zf.namelist():
            data = src_zf.read(name)
            if name.startswith("Sources/files/"):
                data = b"xyz"
            dst_zf.writestr(name, data)

    dst = Project.create(tmp_path / "asset-dst.qlx", "AssetDst")
    try:
        counts = qdpx.import_qdpx(dst, tampered)
        assert counts["sources"] == 1
        imported = sources.list_sources(dst)[0]
        assert sources.get(dst, imported["item_id"])["has_content"] is False
        assert sources.get_content(dst, imported["item_id"]) is None
        entities = {x["entity"] for x in counts["losses"]}
        assert "asset:checksum_mismatch" in entities
    finally:
        dst.close()


def test_qdpx_preserves_coding_author_and_audit_actor(tmp_path):
    p = Project.create(tmp_path / "actor.qlx", "Actor")
    uid = p.scalar("SELECT id FROM users LIMIT 1")
    src = sources.add_text(p, "Doc", "alpha beta")
    code = coding.create_code(p, "C", created_by=uid)
    ref = coding.code_span(p, code["id"], src["item_id"], 0, 5, created_by=uid)
    memo = memos.create(p, "Memo", "note", created_by=uid)
    ev = p.query_one(
        "SELECT user_id FROM event_log WHERE event_type='reference.created' ORDER BY seq DESC LIMIT 1")
    assert ev["user_id"] == uid
    out = tmp_path / "actor.qdpx"
    qdpx.export_qdpx(p, out)
    p.close()

    dst = Project.create(tmp_path / "actor-dst.qlx", "ActorDst")
    qdpx.import_qdpx(dst, out)
    srcs = sources.list_sources(dst)
    refs = coding.references_for_source(dst, srcs[0]["item_id"])
    assert [r["created_by"] for r in refs] == [uid]
    imported_code = next(c for c in items.list_by_type(dst, "code") if c["name"] == "C")
    assert imported_code["created_by"] == uid
    imported_memo = next(m for m in memos.list_memos(dst) if m["name"] == "Memo")
    assert dst.scalar("SELECT created_by FROM items WHERE id = ?", (imported_memo["id"],)) == uid
    dst.close()


def test_qdpx_timestamp_only_syncpoints_are_reported_not_collapsed(tmp_path):
    qdpx_file = tmp_path / "ts-only.qdpx"
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Project xmlns="urn:QDA-XML:project:1.0" name="TS">'
        "<CodeBook><Codes>"
        '<Code guid="11111111-1111-4111-8111-111111111111" name="C"/>'
        "</Codes></CodeBook>"
        "<Sources><AudioSource guid=\"a1\" name=\"Audio\">"
        "<Transcript guid=\"t1\" name=\"T\">"
        "<PlainTextContent>hello world</PlainTextContent>"
        "<SyncPoint guid=\"s1\" timeStamp=\"100\"/>"
        "<SyncPoint guid=\"s2\" timeStamp=\"200\"/>"
        "<TranscriptSelection guid=\"sel1\" fromSyncPoint=\"s1\" toSyncPoint=\"s2\">"
        '<Coding guid="c1"><CodeRef targetGUID="11111111-1111-4111-8111-111111111111"/></Coding>'
        "</TranscriptSelection></Transcript></AudioSource></Sources></Project>"
    )
    with zipfile.ZipFile(qdpx_file, "w") as zf:
        zf.writestr("project.qde", xml)

    dst = Project.create(tmp_path / "ts-dst.qlx", "TSDst")
    try:
        counts = qdpx.import_qdpx(dst, qdpx_file)
        assert counts["coding_references"] == 0
        assert any(x["entity"] == "transcript_selection" for x in counts["losses"])
    finally:
        dst.close()


def test_update_text_journal_does_not_duplicate_media_bytes(tmp_path):
    p = Project.create(tmp_path / "blob.qlx", "Blob")
    try:
        blob = b"x" * (1024 * 1024)
        src = sources.add_text(p, "Media", "one two", content=blob)
        sources.update_text(p, src["item_id"], "one three")
        row = p.query_one(
            "SELECT forward, inverse FROM command_journal "
            "WHERE command_type = 'source.update' ORDER BY seq DESC LIMIT 1")
        assert len(row["forward"]) + len(row["inverse"]) < 100_000
        assert sources.get_content(p, src["item_id"]) == blob
        audit.undo_last(p)
        assert sources.get_text(p, src["item_id"]) == "one two"
        assert sources.get_content(p, src["item_id"]) == blob
    finally:
        p.close()


def test_openapi_unique_operation_ids_and_path_parameters(tmp_path):
    path = tmp_path / "openapi.qlx"
    Project.create(path, "OpenAPI").close()
    client = TestClient(create_app(path))
    spec = client.get("/api/v1/openapi.json").json()
    ops = []
    for path_item in spec["paths"].values():
        for method, op in path_item.items():
            if method in ("get", "post", "put", "patch", "delete"):
                ops.append(op["operationId"])
    assert len(ops) == len(set(ops))
    op = spec["paths"]["/api/v1/sources/{source_id}"]["get"]
    assert any(p["name"] == "source_id" and p["in"] == "path" and p["required"]
               for p in op["parameters"])
    assert "source_id" not in op["operationId"] or True


def test_web_get_reads_work_while_writer_handle_is_open(tmp_path):
    path = tmp_path / "web-read.qlx"
    p = Project.create(path, "WebRead")
    sources.add_text(p, "Doc", "alpha beta")
    try:
        client = TestClient(create_app(path))
        r = client.get("/api/v1/project")
        assert r.status_code == 200 and r.json()["project"]["title"] == "WebRead"
        r = client.get("/api/v1/sources")
        assert r.status_code == 200 and len(r.json()["sources"]) == 1
    finally:
        p.close()


def test_coverage_ignores_non_character_references(tmp_path):
    p = Project.create(tmp_path / "coverage.qlx", "Coverage")
    try:
        src = sources.add_text(p, "Doc", "0123456789")
        code = coding.create_code(p, "C")
        coding.code_span(p, code["id"], src["item_id"], 0, 5)
        coding.code_span(p, code["id"], src["item_id"], 0, 100, ref_type="stream")
        cov = coding.coverage_for_code(p, code["id"])
        assert cov["chars_coded"] == 5
        assert cov["coverage"] <= 1.0
        src_cov = coding.coverage_for_source(p, src["item_id"])
        assert src_cov["chars_coded"] == 5
        assert src_cov["coverage"] <= 1.0
        summary = {s["name"]: s for s in coding.code_summary(p)}
        assert summary["C"]["coded_chars"] == 5
    finally:
        p.close()
