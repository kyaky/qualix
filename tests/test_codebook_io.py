"""Codebook export/import with definitions (GAP-CBOOK-07)."""

from __future__ import annotations

import io
import json
import zipfile
from xml.etree import ElementTree as ET

import pytest
from starlette.testclient import TestClient

from qualix.db import Project
from qualix.services import codebook_io, coding, items, sources
from qualix.web.app import create_app

QDC_NS = "urn:QDA-XML:codebook:1.0"


@pytest.fixture()
def setup(tmp_path):
    path = tmp_path / "codebook-io.qlx"
    p = Project.create(path, "Demo Study")
    try:
        src = sources.add_text(p, "Interview", "The quota changed after the storm.")
        folder = items.create(p, type="folder", name="Themes folder")
        trust = coding.create_code(
            p, "Trust", parent_id=folder["id"], color_argb=0xFF336699,
            description="Core concept with \"quotes\", commas,\nand newline.")
        coding.create_code(
            p, "Sub code", parent_id=trust["id"],
            description="=formula-like description", aggregate=True,
            nickname="SubNick")
        coding.create_code(p, "Category A", code_role="category")
        coding.assign_reference(p, trust["id"], src["item_id"], 4, 5)
        p.commit()
    finally:
        p.close()
    return path, folder["id"]


def test_csv_export_roundtrip_conflicts_and_undo(tmp_path, setup):
    path, _folder = setup
    p = Project.open(path)
    try:
        res = codebook_io.build_codebook_export(p, "csv")
        assert res.data.startswith(b"\xef\xbb\xbf")
        assert res.filename.endswith(".csv")
        text = res.data.decode("utf-8-sig")
        assert "Code ID,Parent ID,Path,Depth,Name,Nickname,Role" in text
        assert "'=formula-like description" in text
        assert "\"Core concept with \"\"quotes\"\", commas,\nand newline.\"" in text
        # Re-import into the same project: all paths reused.
        preview = codebook_io.preview_codebook_import(
            p, text, filename="cb.csv", on_conflict="reuse")
        assert preview["format"] == "csv"
        assert preview["has_blockers"] is False
        assert preview["counts"]["reuse"] == 4  # folder context + 3 codes
        assert preview["counts"]["create"] == 0
        # Rename conflicts creates unique siblings; confirm full export/import
        # into an empty project restores definitions and roles.
    finally:
        p.close()
    dst_path = tmp_path / "copy.qlx"
    dst = Project.create(dst_path, "Copy")
    try:
        result = codebook_io.import_codebook(dst, text, filename="cb.csv")
        assert result["created_count"] == 4
        assert result["categories_created"] == 1
        rows = {r["name"]: dict(r) for r in dst.query(
            "SELECT * FROM items WHERE type = 'code'")}
        assert rows["Trust"]["color_argb"] == 0xFF336699
        assert "Core concept" in rows["Trust"]["description"]
        assert rows["Sub code"]["nickname"] == "SubNick"
        assert rows["Sub code"]["description"].startswith("'=formula")
        assert rows["Category A"]["code_role"] == "category"
        # Folder path is a theme node in CSV path; child hierarchy preserved.
        assert rows["Sub code"]["parent_id"] == rows["Trust"]["id"]
        from qualix.services import audit
        assert audit.verify_chain(dst)["ok"] is True
        # One undo removes all created codes and the import journal entry.
        from qualix.services import audit as audit_svc
        assert audit_svc.undo_last(dst)
        assert dst.scalar(
            "SELECT COUNT(*) FROM items WHERE type = 'code'") == 0
        # Redo restores them.
        assert audit_svc.redo_last(dst)
        assert dst.scalar(
            "SELECT COUNT(*) FROM items WHERE type = 'code'") == 4
    finally:
        dst.close()
    client = TestClient(create_app(path))
    try:
        content = text.replace("Trust", "Renamed Trust")
        # Fresh custom CSV to test rename/skip/fail policy.
        custom = "Path,Name,Role,Description\nAlpha,Alpha,theme,First\n"
        r = client.post("/api/v1/codebook/import/preview", json={
            "content": custom, "filename": "new.csv", "on_conflict": "reuse"})
        assert r.status_code == 200, r.text
        prev = r.json()
        assert prev["counts"]["create"] == 1
        r = client.post("/api/v1/codebook/import", json={
            "content": custom, "filename": "new.csv",
            "expected_fingerprint": prev["fingerprint"],
            "expected_privacy_revision": prev["privacy_revision"]})
        assert r.status_code == 200, r.text
        assert r.json()["created_count"] == 1
        # Same content now conflicts under each policy.
        prev_fail = client.post("/api/v1/codebook/import/preview", json={
            "content": custom, "filename": "new.csv", "on_conflict": "fail"}).json()
        assert prev_fail["has_blockers"] is True
        prev_skip = client.post("/api/v1/codebook/import/preview", json={
            "content": custom, "filename": "new.csv", "on_conflict": "skip"}).json()
        assert prev_skip["counts"]["skip"] == 1
        prev_rename = client.post("/api/v1/codebook/import/preview", json={
            "content": custom, "filename": "new.csv", "on_conflict": "rename"}).json()
        assert prev_rename["counts"]["rename"] == 1
        r = client.post("/api/v1/codebook/import", json={
            "content": custom, "filename": "new.csv", "on_conflict": "rename",
            "expected_fingerprint": "stale"})
        assert r.status_code == 409, r.text
        r = client.post("/api/v1/codebook/import", json={
            "content": custom, "filename": "new.csv", "on_conflict": "rename",
            "expected_fingerprint": prev_rename["fingerprint"],
            "expected_privacy_revision": 99})
        assert r.status_code == 409, r.text
        # Invalid content reports blockers on preview and 400 on import.
        r = client.post("/api/v1/codebook/import/preview", json={
            "content": "{not valid json", "filename": "bad.json"})
        assert r.status_code == 200, r.text
        assert r.json()["has_blockers"] is True
        r = client.post("/api/v1/codebook/import", json={
            "content": "{not valid json", "filename": "bad.json"})
        assert r.status_code == 400, r.text
        r = client.post("/api/v1/codebook/export", json={"format": "csv"})
        assert r.status_code == 200
        assert r.headers["content-disposition"].startswith("attachment;")
        assert r.content.startswith(b"\xef\xbb\xbf")
    finally:
        client.close()


def test_json_export_import_preserves_properties_and_masking(tmp_path, setup):
    path, folder = setup
    p = Project.open(path)
    try:
        res = codebook_io.build_codebook_export(
            p, "json", scope_ids=[folder])
        payload = json.loads(res.data)
        assert payload["format"] == "qualix-codebook" and payload["version"] == 1
        names = {c["name"] for c in payload["codes"]}
        assert names == {"Trust", "Sub code"}
        trust = next(c for c in payload["codes"] if c["name"] == "Trust")
        assert trust["color_argb"] == 0xFF336699
        assert trust["counts"]["own"]["refs"] == 1
        assert trust["counts"]["rollup"]["refs"] == 1
        dst = Project.create(tmp_path / "json-copy.qlx", "Copy")
        try:
            result = codebook_io.import_codebook(
                dst, res.data.decode("utf-8"), filename="cb.json")
            assert result["created_count"] == 3  # folder context + 2 codes
            rows = {r["name"]: dict(r) for r in dst.query(
                "SELECT * FROM items WHERE type = 'code'")}
            assert rows["Trust"]["color_argb"] == 0xFF336699
            assert "Core concept" in rows["Trust"]["description"]
            assert rows["Sub code"]["aggregate"] == 1
            assert rows["Sub code"]["nickname"] == "SubNick"
            assert rows["Sub code"]["parent_id"] == rows["Trust"]["id"]
            folder_row = dst.query_one(
                "SELECT id FROM items WHERE type = 'folder' AND name = ?",
                ("Themes folder",))
            assert folder_row is not None
            assert rows["Trust"]["parent_id"] == folder_row["id"]
            assert result["folders_created"] == 1
        finally:
            dst.close()
        # Masked export hides participant/case names in descriptions.
        from qualix.services import cases
        case = cases.create_case(p, "Jane Secret")
        coding.update_code(p, trust["id"], description="Discussed with Jane Secret")
        p.commit()
        masked = codebook_io.build_codebook_export(p, "json", redaction="masked")
        assert b"Jane Secret" not in masked.data
        assert res.filename.endswith(".json")
    finally:
        p.close()


def test_qdc_export_import_safety_and_unsupported_formats(tmp_path, setup):
    path, _folder = setup
    p = Project.open(path)
    try:
        res = codebook_io.build_codebook_export(p, "qdc")
        root = ET.fromstring(res.data)
        assert root.tag == f"{{{QDC_NS}}}CodeBook"
        codes = root.findall(f".//{{{QDC_NS}}}Code")
        assert any(c.attrib["name"] == "Category A"
                   and c.attrib["isCodable"] == "false" for c in codes)
        assert any(c.attrib["name"] == "Trust"
                   and c.attrib.get("color") == "#336699" for c in codes)
        dst = Project.create(tmp_path / "qdc-copy.qlx", "QDC Copy")
        try:
            result = codebook_io.import_codebook(
                dst, res.data.decode("utf-8"), filename="cb.qdc")
            assert result["created_count"] >= 4
            rows = {r["name"]: dict(r) for r in dst.query(
                "SELECT * FROM items WHERE type = 'code'")}
            assert rows["Category A"]["code_role"] == "category"
            assert rows["Trust"]["color_argb"] == 0xFF336699
            assert rows["Trust"]["parent_id"] == rows["Themes folder"]["id"]
            assert "Core concept" in rows["Trust"]["description"]
        finally:
            dst.close()
        # DTD/entities and broken XML rejected.
        bad = '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e "boom">]><CodeBook/>'
        bad_prev = codebook_io.preview_codebook_import(p, bad, "qdc")
        assert bad_prev["has_blockers"] is True
        assert any("DTD" in e["error"] for e in bad_prev["errors"])
        broken = codebook_io.preview_codebook_import(p, "<CodeBook><oops>", "qdc")
        assert broken["has_blockers"] is True
        assert any("invalid QDC XML" in e["error"] for e in broken["errors"])
        with pytest.raises(ValueError, match="import_parse_error"):
            codebook_io.import_codebook(p, bad, "qdc")
        # XLSX and DOCX export open as zips with expected members.
        for fmt, member in (
                ("xlsx", "xl/worksheets/sheet1.xml"),
                ("docx", "word/document.xml")):
            out = codebook_io.build_codebook_export(p, fmt)
            zf = zipfile.ZipFile(io.BytesIO(out.data))
            assert member in zf.namelist()
            blob = zf.read(member)
            if fmt == "xlsx":
                assert b"Trust" in blob
            else:
                assert b"Codebook" in blob
    finally:
        p.close()


def test_codebook_io_audit_regressions(tmp_path):
    # Masked JSON/CSV must not leak raw paths or creator names.
    from qualix.services import cases, privacy
    path = tmp_path / "audit.qlx"
    p = Project.create(path, "Audit")
    try:
        case = cases.create_case(p, "Jane Secret")
        user = p.query_one("SELECT id FROM users WHERE name = 'Default User'")
        code = coding.create_code(p, "Note about Jane Secret",
                                  description="Jane Secret wrote this")
        p.execute("UPDATE items SET created_by = ? WHERE id = ?",
                  (user["id"], code["id"]))
        case_row = p.query_one("SELECT name FROM items WHERE id = ?",
                               (case["id"],))
        p.commit()
        js = codebook_io.build_codebook_export(p, "json", redaction="masked")
        assert b"Jane Secret" not in js.data
        assert b"raw_path" not in js.data
        csv_out = codebook_io.build_codebook_export(p, "csv", redaction="masked")
        assert b"Jane Secret" not in csv_out.data
        # Creator user name is masked when user is a participant identity.
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Default User",
            purposes=["analysis"])
        p.commit()
        csv2 = codebook_io.build_codebook_export(p, "csv", redaction="masked")
        assert b"Default User" not in csv2.data
    finally:
        p.close()


def test_codebook_io_stale_preview_fail_policy_and_renames(tmp_path):
    path = tmp_path / "policies.qlx"
    p = Project.create(path, "Policies")
    try:
        coding.create_code(p, "Trust", nickname="T")
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        csv_a = b"Path,Description\nA,first\nA/B,child\n"
        prev = client.post("/api/v1/codebook/import/preview", json={
            "content": csv_a.decode(), "filename": "a.csv",
            "on_conflict": "reuse"}).json()
        assert prev["counts"]["create"] == 2
        # Destination changes after preview -> stale fingerprint 409.
        p = Project.open(path)
        try:
            coding.create_code(p, "A", description="different")
            p.commit()
        finally:
            p.close()
        r = client.post("/api/v1/codebook/import", json={
            "content": csv_a.decode(), "filename": "a.csv",
            "on_conflict": "reuse",
            "expected_fingerprint": prev["fingerprint"]})
        assert r.status_code == 409, r.text
        # fail policy still blocks even with skip_invalid.
        csv_fail = "Name\nTrust\nNew\n"
        prev_fail = client.post("/api/v1/codebook/import/preview", json={
            "content": csv_fail, "filename": "f.csv", "on_conflict": "fail",
            "skip_invalid": True}).json()
        assert prev_fail["has_blockers"] is True
        r = client.post("/api/v1/codebook/import", json={
            "content": csv_fail, "filename": "f.csv", "on_conflict": "fail",
            "skip_invalid": True,
            "expected_fingerprint": prev_fail["fingerprint"]})
        assert r.status_code == 400, r.text
        # Rename avoids duplicate sibling names and duplicate nicknames.
        csv_rename = "Name,Nickname\nTrust,T\nTrust (2),\n"
        prev_rename = client.post("/api/v1/codebook/import/preview", json={
            "content": csv_rename, "filename": "r.csv",
            "on_conflict": "rename"}).json()
        assert prev_rename["has_blockers"] is False
        r = client.post("/api/v1/codebook/import", json={
            "content": csv_rename, "filename": "r.csv",
            "on_conflict": "rename",
            "expected_fingerprint": prev_rename["fingerprint"]})
        assert r.status_code == 200, r.text
        assert r.json()["created_count"] == 2
        p = Project.open(path)
        try:
            names = sorted(r["name"] for r in p.query(
                "SELECT name FROM items WHERE type = 'code'"))
            assert len(names) == len(set(names))
            assert names.count("Trust (2)") <= 1
            nicks = [r["nickname"] for r in p.query(
                "SELECT nickname FROM items WHERE type = 'code' AND nickname != ''")]
            assert len(nicks) == len(set(nicks))
        finally:
            p.close()
        # Folder reuse conflict: explicit definition with same name as folder
        # blocks reuse and suggests rename.
        p = Project.open(path)
        try:
            items.create(p, type="folder", name="Themes")
            p.commit()
        finally:
            p.close()
        prev_folder = client.post("/api/v1/codebook/import/preview", json={
            "content": "Name,Description\nThemes,Important definition\n",
            "filename": "folder.csv", "on_conflict": "reuse"}).json()
        assert prev_folder["has_blockers"] is True
        r = client.post("/api/v1/codebook/import/preview", json={
            "content": "Name,Description\nThemes,Important definition\n",
            "filename": "folder.csv", "on_conflict": "rename"})
        assert r.status_code == 200 and r.json()["counts"]["rename"] == 1
        # Literal code name containing ">>" round-trips through JSON.
        p = Project.open(path)
        try:
            coding.create_code(p, "A >> B", description="literal name")
            p.commit()
            exported = codebook_io.build_codebook_export(p, "json")
            dst = Project.create(tmp_path / "literal-copy.qlx", "Literal")
            try:
                codebook_io.import_codebook(
                    dst, exported.data.decode("utf-8"), filename="cb.json")
                row = dst.query_one(
                    "SELECT id, parent_id, name FROM items WHERE name = ?",
                    ("A >> B",))
                assert row is not None and row["parent_id"] is None
            finally:
                dst.close()
        finally:
            p.close()
    finally:
        client.close()


def test_codebook_io_rereview_folder_collisions_limits_and_names(tmp_path):
    # Case-insensitive planned paths block under non-rename policies.
    ci_path = tmp_path / "ci.qlx"
    Project.create(ci_path, "CI").close()
    client = TestClient(create_app(ci_path))
    try:
        ci_csv = "Path,Description\nTrust,one\ntrust/Child,two\n"
        for policy in ("reuse", "skip", "fail"):
            prev = client.post("/api/v1/codebook/import/preview", json={
                "content": ci_csv, "filename": "ci.csv",
                "on_conflict": policy}).json()
            assert prev["has_blockers"] is True, (policy, prev)
            assert any("case-insensitive" in e["error"] for e in prev["errors"])
        # Rename policy resolves the collision deterministically.
        prev_ren = client.post("/api/v1/codebook/import/preview", json={
            "content": ci_csv, "filename": "ci.csv",
            "on_conflict": "rename"}).json()
        assert prev_ren["has_blockers"] is False
        r = client.post("/api/v1/codebook/import", json={
            "content": ci_csv, "filename": "ci.csv", "on_conflict": "rename",
            "expected_fingerprint": prev_ren["fingerprint"]})
        assert r.status_code == 200, r.text
        # 10,001 folders rejected even with empty codes.
        many_folders = {"format": "qualix-codebook", "version": 1,
                        "codes": [], "folders": [
                            {"path": f"F{i}"} for i in range(10001)]}
        prev_lim = client.post("/api/v1/codebook/import/preview", json={
            "content": json.dumps(many_folders), "filename": "many.json"}).json()
        assert prev_lim["has_blockers"] is True
        assert any("too many" in e["error"] for e in prev_lim["errors"])
    finally:
        client.close()

    # JSON folder colliding with an existing code blocks reuse; rename succeeds.
    path = tmp_path / "folders.qlx"
    p = Project.create(path, "Folders")
    try:
        coding.create_code(p, "Themes")
        coding.create_code(p, "Trust", nickname="T")
        # Empty source folder must not appear in JSON export.
        src = sources.add_text(p, "Interview 37", "text")
        items.create(p, type="folder", name="Empty source folder",
                     parent_id=src["item_id"])
        p.commit()
        exported = codebook_io.build_codebook_export(p, "json", include_empty=False)
        payload = json.loads(exported.data)
        assert all(f["name"] != "Empty source folder"
                   for f in payload.get("folders", []))
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        folder_json = {
            "format": "qualix-codebook", "version": 1,
            "folders": [{"path": "Themes"}],
            "codes": [{"path": "Themes\\Child", "name": "Child"}],
        }
        content = json.dumps(folder_json)
        prev = client.post("/api/v1/codebook/import/preview", json={
            "content": content, "filename": "f.json", "on_conflict": "reuse"}).json()
        assert prev["has_blockers"] is True
        prev2 = client.post("/api/v1/codebook/import/preview", json={
            "content": content, "filename": "f.json", "on_conflict": "rename"}).json()
        assert prev2["has_blockers"] is False
        # Nickname with surrounding whitespace and 255-char names rename safely.
        long_name = "N" * 255
        csv_body = ("Name,Nickname\n" + "Trust, T \n" + long_name + ",N\n")
        prev3 = client.post("/api/v1/codebook/import/preview", json={
            "content": csv_body, "filename": "n.csv",
            "on_conflict": "rename"}).json()
        assert prev3["has_blockers"] is False, prev3
        r = client.post("/api/v1/codebook/import", json={
            "content": csv_body, "filename": "n.csv", "on_conflict": "rename",
            "expected_fingerprint": prev3["fingerprint"]})
        assert r.status_code == 200, r.text
    finally:
        client.close()


def test_codebook_io_implicit_limits_and_folder_ancestor_conflict(tmp_path):
    path = tmp_path / "limits.qlx"
    p = Project.create(path, "Limits")
    try:
        # JSON folder A/B and explicit code A conflict at preview.
        content = json.dumps({
            "format": "qualix-codebook", "version": 1,
            "folders": [{"path": "A/B"}],
            "codes": [{"path": "A", "name": "A"}],
        })
        prev = codebook_io.preview_codebook_import(
            p, content, filename="conflict.json")
        assert prev["has_blockers"] is True
        assert any("folder ancestor" in e["error"] for e in prev["errors"])
        # Implicit CSV ancestors count toward the 10,000 item limit.
        lines = ["Path"] + [f"P{i}/C{i}" for i in range(5001)]
        big = codebook_io.preview_codebook_import(
            p, "\n".join(lines), filename="big.csv")
        assert big["has_blockers"] is True
        assert any("too many items" in e["error"] for e in big["errors"])
        big_skip = codebook_io.preview_codebook_import(
            p, "\n".join(lines), filename="big.csv", skip_invalid=True)
        assert big_skip["has_blockers"] is True
        # Scoped JSON export does not include a same-named unrelated source folder.
        source = sources.add_text(p, "Themes", "text")
        items.create(p, type="folder", name="Sub", parent_id=source["item_id"])
        top = items.create(p, type="folder", name="Themes")
        sub = items.create(p, type="folder", name="Sub", parent_id=top["id"])
        child = coding.create_code(p, "Child", parent_id=sub["id"])
        p.commit()
        exported = codebook_io.build_codebook_export(
            p, "json", scope_ids=[child["id"]])
        payload = json.loads(exported.data)
        folder_parent_ids = {f.get("parent_id") for f in payload["folders"]}
        assert source["item_id"] not in folder_parent_ids
        assert len(payload["folders"]) == 2
    finally:
        p.close()
