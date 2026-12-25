"""End-to-end acceptance tests: core project I/O, imports, annotations,
search, undo/audit, classic exports, static share pages and QDPX interchange.

Every test drives the feature the way a researcher actually uses it:
services, the HTTP API through ``starlette.testclient.TestClient`` and the
CLI through ``typer.testing.CliRunner``.  Projects are created in ``tmp_path``
and reopened/persisted between steps.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from qualix.cli import app as cli_app
from qualix.constants import SourceFormat
from qualix.db import Project
from qualix.services import (
    annotations,
    audit,
    cases,
    coding,
    items,
    memos,
    privacy,
    qdpx,
    relations,
    reports,
    sets,
    sources,
)
from qualix.web.app import create_app

QDA_NS = "{urn:QDA-XML:project:1.0}"
EXTRACT_HEADERS = [
    "Reference ID", "Source Type", "Source", "Source Path", "Case",
    "Code", "Code Path", "Ref Type", "Region ID", "Start", "Length",
    "Start Y", "Length Y", "Start Z", "Coder", "AI-Assisted", "Quote",
    "AI Confirmation Source", "AI Confirmed By",
]
CODEBOOK_HEADERS = [
    "Code ID", "Code", "Path", "References", "Sources", "Coded Characters",
]
CASE_HEADERS = [
    "Item Type", "Case", "Case Path", "Classification", "Attribute",
    "Data Type", "Value",
]
MEMO_HEADERS = ["ID", "Name", "Path", "Text", "Modified"]

TEXT_A = "=SUM(A1) changed the quota after the storm."
TEXT_B = "Trust & care <tag> matters."
TRUST_SPAN = "Trust & care <tag>"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _run_cli(project: Path, *args):
    return CliRunner().invoke(
        cli_app,
        ["--project", str(project), "--json", *[str(a) for a in args]],
        catch_exceptions=False,
    )


def _cli_ok(project: Path, *args):
    res = _run_cli(project, *args)
    assert res.exit_code == 0, res.output
    assert "Traceback" not in res.output
    return res


def _cli_json(project: Path, *args):
    return json.loads(_cli_ok(project, *args).output)


def _assert_friendly(result):
    assert result.exit_code == 1, result.output
    assert "Traceback" not in result.output


def _manual_event(project: Project, event_type: str, *, occurred_at: str,
                  user_id: str | None = None, item_id: str | None = None,
                  detail: dict | None = None):
    with project.transaction():
        return audit.record_event(
            project, event_type, occurred_at=occurred_at, user_id=user_id,
            item_id=item_id, detail=detail or {})


def _xlsx_sheets(payload: bytes) -> dict[str, list[list[object]]]:
    """Parse an XLSX workbook into {sheet name: [[cell, ...], ...]}."""
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    rel_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    pkg_ns = {"p": "http://schemas.openxmlformats.org/package/2006/relationships"}
    with zipfile.ZipFile(io.BytesIO(payload)) as zf:
        for name in zf.namelist():
            if name.endswith((".xml", ".rels")):
                ET.fromstring(zf.read(name))
        wb = ET.fromstring(zf.read("xl/workbook.xml"))
        rels: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in zf.namelist():
            rel_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            for rel in rel_root.findall("p:Relationship", pkg_ns):
                target = rel.attrib.get("Target", "")
                if target.startswith("/"):
                    target = target.lstrip("/")
                elif not target.startswith("xl/"):
                    target = "xl/" + target
                rels[rel.attrib.get("Id", "")] = target
        sheets = []
        for i, sheet in enumerate(wb.findall(".//m:sheet", ns), 1):
            rid = sheet.attrib.get(f"{{{rel_ns}}}id") or sheet.attrib.get("r:id")
            part = rels.get(rid or "", f"xl/worksheets/sheet{i}.xml")
            sheets.append((sheet.attrib["name"], part))
        out: dict[str, list[list[object]]] = {}
        for name, part in sheets:
            root = ET.fromstring(zf.read(part))
            rows = []
            for row in root.findall(".//m:sheetData/m:row", ns):
                values: list[object] = []
                for cell in row.findall("m:c", ns):
                    ref = cell.attrib["r"]
                    col = 0
                    for ch in ref:
                        if ch.isalpha():
                            col = col * 26 + (ord(ch) - 64)
                    while len(values) < col - 1:
                        values.append(None)
                    if cell.attrib.get("t") == "inlineStr":
                        values.append("".join(
                            t.text or "" for t in cell.findall(".//m:t", ns)))
                    else:
                        v = cell.find("m:v", ns)
                        raw = v.text if v is not None else None
                        if raw is None:
                            values.append(None)
                        elif "." in raw:
                            values.append(float(raw))
                        else:
                            values.append(int(raw))
                rows.append(values)
            out[name] = rows
    return out


def _share_viewer(html_text: str) -> dict:
    m = re.search(
        r'<script id="qualix-share-data" type="application/json">(.*?)</script>',
        html_text, re.S)
    assert m is not None, "share HTML must embed a JSON viewer snapshot"
    return json.loads(m.group(1))


def _csv_rows(data: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(data.decode("utf-8"), newline="")))


def _seed_export_study(path: Path) -> dict:
    """One realistic small study used by the classic export/report tests."""
    p = Project.create(path, "Export Study", description="Study description")
    try:
        src_a = sources.add_text(p, "Interview A", TEXT_A)
        src_b = sources.add_text(p, "Interview B", TEXT_B)
        quota_code = coding.create_code(p, "Quota")
        trust_code = coding.create_code(p, "Trust")
        ref_formula = coding.code_span(
            p, quota_code["id"], src_a["item_id"], 0, len("=SUM(A1)"))
        quota_at = TEXT_A.index("quota")
        ref_quota = coding.code_span(
            p, quota_code["id"], src_a["item_id"], quota_at, len("quota"))
        ref_trust = coding.code_span(
            p, trust_code["id"], src_b["item_id"], 0, len(TRUST_SPAN))
        annotation = annotations.create(
            p, src_a["item_id"], "reviewer note", start_x=0, length_x=5)
        memo = memos.create(p, "Field memo", "Memo body about quota.")
        case = cases.create_case(p, "Ken Nakamura")
        cls = cases.create_classification(p, "Participant", kind="case")
        attr = cases.create_attribute(p, cls["id"], "Group", data_type="text")
        cases.set_value(p, attr["id"], case["id"], "Fishing")
    finally:
        p.close()
    return {
        "src_a": src_a, "src_b": src_b,
        "quota_code": quota_code, "trust_code": trust_code,
        "ref_formula": ref_formula, "ref_quota": ref_quota,
        "ref_trust": ref_trust, "annotation": annotation,
        "memo": memo, "case": case, "attr": attr,
    }


def _seed_masked_share_study(path: Path) -> dict:
    text = (
        "Ken Nakamura said: call +1 555-123-4567 or email "
        "ken.nakamura@example.org. The quota changed after the storm."
    )
    p = Project.create(path, "Sharing Study", description="Study about trust")
    try:
        src_pii = sources.add_text(p, "Interview Ken", text)
        src_other = sources.add_text(p, "Community notes",
                                     "Trust & care <tag> matters.")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Ken Nakamura",
            contact="ken.nakamura@example.org",
            purposes=["analysis", "quotation", "sharing"],
            source_ids=[src_pii["item_id"]])
        quota_code = coding.create_code(p, "Quota")
        trust_code = coding.create_code(p, "Trust")
        quota_at = text.index("The quota changed")
        ref_quota = coding.code_span(
            p, quota_code["id"], src_pii["item_id"], quota_at,
            len("The quota changed"))
        ref_trust = coding.code_span(
            p, trust_code["id"], src_other["item_id"], 0, len(TRUST_SPAN))
        memo = memos.create(p, "Ken memo",
                            "Ken Nakamura called +1 555-123-4567.")
        case = cases.create_case(p, "Ken Nakamura")
        relations.create_relationship(
            p, case["id"], src_pii["item_id"], name="source")
    finally:
        p.close()
    return {
        "text": text, "src_pii": src_pii, "src_other": src_other,
        "consent": consent, "quota_code": quota_code,
        "ref_quota": ref_quota, "ref_trust": ref_trust,
        "memo": memo, "case": case,
    }


# ---------------------------------------------------------------------------
# project lifecycle
# ---------------------------------------------------------------------------


def test_cli_project_lifecycle_init_backup_restore_check_doctor(tmp_path):
    """Researcher creates a project, works, backs up, restores and verifies."""
    path = tmp_path / "field-study.qlx"
    backup = tmp_path / "field-study.backup.qlx"

    res = _run_cli(path, "init", path, "--title", "Field Study")
    assert res.exit_code == 0, res.output
    init = json.loads(res.output)
    assert Path(init["created"]) == path and init["title"] == "Field Study"
    assert path.is_file()

    text1 = "I love fishing. The river is clean."
    first = _cli_json(path, "add-text", "Interview 1", "--text", text1)
    assert first["name"] == "Interview 1"
    assert first["plain_text"] == text1

    bk = _cli_json(path, "backup", backup)
    assert Path(bk["written"]) == backup and backup.is_file()
    assert Path(bk["project"]) == path

    # Mutate after the backup; project now has two sources.
    second = _cli_json(path, "add-text", "Interview 2",
                       "--text", "Second source after the backup.")
    assert second["name"] == "Interview 2"

    info = _cli_json(path, "info")
    assert info["info"]["title"] == "Field Study"
    summary = info["summary"]["counts"]
    assert summary["sources"] == 2
    assert summary["codes"] == 0
    assert summary["coding_references"] == 0

    check = _cli_json(path, "check")
    assert check["ok"] is True
    assert check["schema_version"] == check["expected_schema_version"]
    assert check["integrity"] == "ok"
    assert check["foreign_key_violations"] == 0
    assert check["audit_chain_ok"] is True
    assert check["missing_tables"] == [] and check["missing_columns"] == []

    doctor = _cli_json(path, "doctor")
    assert doctor["project_exists"] is True
    assert Path(doctor["project_path"]) == path
    assert doctor["fts5"] is True
    assert doctor["integrity"] == "ok"
    assert doctor["schema_version"] == check["schema_version"]
    assert doctor["sync_provider"] == "none"
    assert doctor["python"] and doctor["sqlite"]

    verified = _cli_json(path, "audit-verify")
    assert verified["ok"] is True and verified["events"] >= 2

    # Restoring over a live project requires an explicit overwrite flag.
    refused = _run_cli(path, "restore", backup)
    _assert_friendly(refused)
    assert "already exists" in refused.output
    assert _cli_json(path, "info")["summary"]["counts"]["sources"] == 2

    restored = _cli_json(path, "restore", backup, "--overwrite")
    assert Path(restored["restored"]) == path
    assert Path(restored["from"]) == backup

    # The restored project is the backup snapshot: one source, same title,
    # valid audit chain and self-check.
    p = Project.open(path, readonly=True)
    try:
        assert p.info()["title"] == "Field Study"
        assert [s["name"] for s in sources.list_sources(p)] == ["Interview 1"]
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()
    assert _cli_json(path, "audit-verify")["events"] == 1

    # A corrupt file is rejected as a backup and leaves the project untouched.
    corrupt = tmp_path / "corrupt.qlx"
    corrupt.write_bytes(b"this is not a sqlite database")
    bad = _run_cli(path, "restore", corrupt, "--overwrite")
    _assert_friendly(bad)
    assert "readable SQLite database" in bad.output
    assert _cli_json(path, "info")["summary"]["counts"]["sources"] == 1
    assert _cli_json(path, "check")["ok"] is True


def test_cli_restore_refuses_newer_consent_withdrawal_tombstones(tmp_path):
    """A backup taken before withdrawal cannot silently resurrect data."""
    path = tmp_path / "privacy-restore.qlx"
    p = Project.create(path, "Privacy Restore")
    try:
        src = sources.add_text(p, "Interview", "private transcript")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Jane Doe",
            purposes=["analysis", "quotation"], source_ids=[src["item_id"]])
    finally:
        p.close()
    backup = tmp_path / "before-withdrawal.qlx"
    _cli_ok(path, "backup", backup)

    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, consent["id"])
        assert sources.list_sources(p) == []
    finally:
        p.close()

    refused = _run_cli(path, "restore", backup, "--overwrite")
    _assert_friendly(refused)
    assert "consent withdrawal tombstones" in refused.output
    assert "allow_privacy_rollback" in refused.output

    p = Project.open(path, readonly=True)
    try:
        assert sources.list_sources(p) == []  # nothing was resurrected
    finally:
        p.close()

    # Explicit override is the only way to roll back a withdrawal.
    allowed = _cli_json(path, "restore", backup, "--overwrite",
                        "--allow-privacy-rollback")
    assert Path(allowed["restored"]) == path
    p = Project.open(path, readonly=True)
    try:
        assert [s["name"] for s in sources.list_sources(p)] == ["Interview"]
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


# ---------------------------------------------------------------------------
# imports, folders, regions, import defaults
# ---------------------------------------------------------------------------


def test_folder_hierarchy_mixed_format_imports_regions_and_reopen(tmp_path):
    """Folders + markdown/HTML/CSV uploads + text source + regions persist."""
    path = tmp_path / "imports.qlx"
    Project.create(path, "Import Study").close()

    md_bytes = b"# Field note\n\nThe quota changed after the storm.\n"
    md_text = md_bytes.decode("utf-8")
    html_bytes = (
        b"<html><head><title>Estuary News</title></head><body>"
        b"<h1>River pollution</h1>"
        b"<p>The community discussed quotas.</p></body></html>"
    )
    csv_bytes = (
        b"Participant,Group\nKen,Fishing\nWanda,Fishing\nHelen,Tourism\n"
    )

    client = TestClient(create_app(path))
    try:
        r = client.post("/api/v1/items",
                        json={"type": "folder", "name": "Interviews"})
        assert r.status_code == 200, r.text
        folder = r.json()["item"]
        r = client.post("/api/v1/items", json={
            "type": "folder", "name": "Rounds", "parent_id": folder["id"]})
        assert r.status_code == 200, r.text
        subfolder = r.json()["item"]
        assert subfolder["hierarchical_name"].replace("\\", "/") == \
            "Interviews/Rounds"

        # Duplicate sibling folders are rejected, not silently doubled.
        dup = client.post("/api/v1/items",
                          json={"type": "folder", "name": "Interviews"})
        assert dup.status_code == 409, dup.text

        r = client.post(
            "/api/v1/sources",
            files={"file": ("notes.md", md_bytes, "text/markdown")},
            data={"parent_id": subfolder["id"]})
        assert r.status_code == 200, r.text
        md_src = r.json()["source"]
        assert md_src["format"] == "markdown"
        assert md_src["name"] == "notes.md"
        assert md_src["plain_text"] == md_text
        assert md_src["has_content"] is True
        assert md_src["metadata"]["source_file"] == "notes.md"
        assert md_src["hierarchical_name"].endswith("notes.md")
        assert "Interviews" in md_src["hierarchical_name"]
        assert "Rounds" in md_src["hierarchical_name"]

        r = client.post(
            "/api/v1/sources",
            files={"file": ("web.html", html_bytes, "text/html")},
            data={"parent_id": folder["id"]})
        assert r.status_code == 200, r.text
        html_src = r.json()["source"]
        assert html_src["format"] == "html"
        assert html_src["metadata"]["html_title"] == "Estuary News"
        assert "River pollution" in html_src["plain_text"]
        assert "The community discussed quotas." in html_src["plain_text"]
        assert "<h1>" not in html_src["plain_text"]
        assert "<p>" not in html_src["plain_text"]

        r = client.post(
            "/api/v1/sources",
            files={"file": ("survey.csv", csv_bytes, "text/csv")})
        assert r.status_code == 200, r.text
        csv_src = r.json()["source"]
        assert csv_src["format"] == "dataset"
        assert csv_src["metadata"]["headers"] == ["Participant", "Group"]
        assert csv_src["metadata"]["row_count"] == 3
        assert csv_src["metadata"]["delimiter"] == ","
        assert "Participant: Ken; Group: Fishing" in csv_src["plain_text"]

        r = client.post("/api/v1/sources", json={
            "name": "Field note", "text": "Trust and care matter."})
        assert r.status_code == 200, r.text
        text_src = r.json()["source"]
        assert r.json()["consent_state"] == "not_recorded"

        # Raw original upload bytes are downloadable.
        r = client.get(f"/api/v1/sources/{md_src['item_id']}/content")
        assert r.status_code == 200
        assert r.content == md_bytes

        r = client.get("/api/v1/tree", params={"parent": subfolder["id"]})
        assert r.status_code == 200
        assert [i["name"] for i in r.json()["items"]] == ["notes.md"]

        # Unreadable / empty uploads fail cleanly and create no source rows.
        empty = client.post(
            "/api/v1/sources",
            files={"file": ("empty.txt", b"", "text/plain")})
        assert empty.status_code == 400 and "empty" in empty.text
        broken_pdf = client.post(
            "/api/v1/sources",
            files={"file": ("broken.pdf", b"%PDF-1.7\nnot a pdf",
                            "application/pdf")})
        assert broken_pdf.status_code == 400
        assert "could not read PDF" in broken_pdf.text
        sources_now = client.get("/api/v1/sources").json()["sources"]
        assert len(sources_now) == 4
    finally:
        client.close()

    # Transcript regions are added on the imported source and persist.
    quota_at = md_text.index("The quota changed")
    p = Project.open(path)
    try:
        reg1 = sources.add_region(
            p, md_src["item_id"], "The quota changed", kind="transcript",
            start_x=quota_at, length_x=len("The quota changed"),
            properties={"speaker": "Interviewer"})
        storm_at = md_text.index("after the storm.")
        reg2 = sources.add_region(
            p, md_src["item_id"], "after the storm.", kind="transcript",
            start_x=storm_at, length_x=len("after the storm."),
            properties={"speaker": "Ken"})
    finally:
        p.close()

    client = TestClient(create_app(path))
    try:
        detail = client.get(f"/api/v1/sources/{md_src['item_id']}").json()
        assert detail["source"]["plain_text"] == md_text
        assert [r["id"] for r in detail["regions"]] == [reg1["id"], reg2["id"]]
        assert [r["ordinal"] for r in detail["regions"]] == [0, 1]
        assert [r["properties"] for r in detail["regions"]] == [
            {"speaker": "Interviewer"}, {"speaker": "Ken"}]
        assert detail["regions"][0]["text"] == "The quota changed"
        assert detail["regions"][0]["kind"] == "transcript"
        assert client.get(
            f"/api/v1/sources/{html_src['item_id']}").json()["source"][
                "metadata"]["html_title"] == "Estuary News"

        listed = client.get("/api/v1/sources").json()["sources"]
        assert sorted(s["name"] for s in listed) == [
            "Field note", "notes.md", "survey.csv", "web.html"]
    finally:
        client.close()

    p = Project.open(path, readonly=True)
    try:
        assert sources.get_text(p, md_src["item_id"]) == md_text
        assert sources.get_text(p, csv_src["item_id"]).startswith(
            "[Row 1] Participant: Ken")
        assert len(sources.list_regions(p, md_src["item_id"])) == 2
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_import_defaults_cli_pii_scan_duplicates_and_http_persistence(tmp_path):
    """Import defaults persist; opt-in PII scan warns without audit leakage."""
    path = tmp_path / "defaults-import.qlx"
    _cli_ok(path, "init", path, "--title", "Import Study")

    defaults = _cli_json(path, "import-defaults", "show")["import_defaults"]
    assert defaults == {
        "consent_policy": "unlinked", "consent_id": None,
        "duplicate_policy": "rename", "create_case_per_source": False,
        "scan_pii_on_import": False, "pii_warn_threshold": 1,
    }

    updated = _cli_json(
        path, "import-defaults", "set", "--set",
        '{"scan_pii_on_import": true, "pii_warn_threshold": 2, '
        '"duplicate_policy": "rename"}')["import_defaults"]
    assert updated["scan_pii_on_import"] is True
    assert updated["pii_warn_threshold"] == 2

    for bad_set in (
            '{"pii_warn_threshold": 0}',
            '{"duplicate_policy": "bogus"}',
            '{"unknown": 1}',
            '{"scan_pii_on_import": "yes"}',
            '{not json'):
        bad = _run_cli(path, "import-defaults", "set", "--set", bad_set)
        _assert_friendly(bad)

    interview = tmp_path / "interview.txt"
    interview.write_text(
        "Contact jane@example.org or call +1 555-123-4567.", encoding="utf-8")
    first = _cli_json(path, "import", interview)
    assert first["name"] == "interview.txt"
    scan = first["pii_scan"]
    assert scan["total"] >= 2
    assert scan["counts"]["email"] >= 1
    assert scan["counts"]["phone"] >= 1

    # Default duplicate policy "rename" keeps both files.
    second = _cli_json(path, "import", interview)
    assert second["name"] == "interview (2).txt"
    assert second["item_id"] != first["item_id"]

    _cli_ok(path, "import-defaults", "set", "--set",
            '{"duplicate_policy": "skip"}')
    skipped = _cli_json(path, "import", interview)
    assert skipped["status"] == "skipped_duplicate"
    assert skipped["item_id"] == first["item_id"]
    assert skipped["duplicate_of"] == first["item_id"]
    assert skipped["duplicate_kind"] == "exact"
    assert _cli_json(path, "info")["summary"]["counts"]["sources"] == 2

    # HTTP settings read the persisted defaults; opt-in scan via API too.
    client = TestClient(create_app(path))
    try:
        got = client.get("/api/v1/imports/defaults").json()["import_defaults"]
        assert got["duplicate_policy"] == "skip"
        assert got["scan_pii_on_import"] is True
        assert got["pii_warn_threshold"] == 2
        assert client.get("/api/v1/project").json()["import_defaults"] == got

        r = client.post("/api/v1/sources", json={
            "name": "HTTP PII", "text":
            "Reach http@example.org or call +1 555-123-4567."})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["pii_scan"]["warns"] is True
        assert body["pii_scan"]["threshold"] == 2
        assert body["pii_scan"]["counts"]["email"] >= 1
        assert body["pii_scan"]["counts"]["phone"] >= 1

        r = client.patch("/api/v1/imports/defaults", json={
            "scan_pii_on_import": False, "pii_warn_threshold": 3})
        assert r.status_code == 200, r.text
        assert r.json()["import_defaults"]["pii_warn_threshold"] == 3
        assert client.patch(
            "/api/v1/imports/defaults",
            json={"pii_warn_threshold": 0}).status_code == 400
        assert client.patch(
            "/api/v1/imports/defaults",
            json={"unknown": 1}).status_code == 400
        assert client.get("/api/v1/project").json()[
            "import_defaults"]["scan_pii_on_import"] is False
    finally:
        client.close()

    p = Project.open(path, readonly=True)
    try:
        assert p.settings()["import_defaults"]["pii_warn_threshold"] == 3
        assert p.settings()["import_defaults"]["duplicate_policy"] == "skip"
        assert len(sources.list_sources(p)) == 3
        details = "\n".join(
            r["detail"] or "" for r in p.query("SELECT detail FROM event_log"))
        for secret in ("jane@example.org", "555-123-4567", "http@example.org"):
            assert secret not in details
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_import_consent_defaults_and_privacy_revision_gate(tmp_path):
    """Consent defaults link imports; withdrawals gate every later write."""
    path = tmp_path / "consent-gate.qlx"
    p = Project.create(path, "Consent Import")
    try:
        granted = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"])
        declined = privacy.create_consent(
            p, participant_code="P02", status="declined",
            purposes=["analysis"])
    finally:
        p.close()

    client = TestClient(create_app(path))
    try:
        r = client.patch("/api/v1/imports/defaults", json={
            "consent_policy": "link_existing", "consent_id": granted["id"],
            "scan_pii_on_import": False})
        assert r.status_code == 200, r.text

        r = client.patch("/api/v1/imports/defaults", json={
            "consent_policy": "link_existing", "consent_id": declined["id"]})
        assert r.status_code == 400 and "CONSENT_DECLINED" in r.text
        r = client.patch("/api/v1/imports/defaults", json={
            "consent_policy": "link_existing", "consent_id": None})
        assert r.status_code == 400
        assert "consent_id is required" in r.text

        r = client.post("/api/v1/sources", json={
            "name": "Linked default", "text": "plain text"})
        assert r.status_code == 200, r.text
        linked_sid = r.json()["source"]["item_id"]
        assert r.json()["consent_state"] == "consented"
    finally:
        client.close()

    p = Project.open(path)
    try:
        assert privacy.consent_state(p, linked_sid)["state"] == "consented"
        assert p.scalar(
            "SELECT COUNT(*) FROM source_consents WHERE consent_id = ? "
            "AND source_id = ?", (granted["id"], linked_sid)) == 1
        created_event = p.query_one(
            "SELECT detail FROM event_log WHERE event_type = 'source.created' "
            "AND item_id = ?", (linked_sid,))
        assert json.loads(created_event["detail"])["consent_id"] == granted["id"]
        privacy.withdraw_consent(p, granted["id"])
        assert sources.list_sources(p) == []
        revision = p.settings()["privacy_revision"]
        assert revision >= 1
    finally:
        p.close()

    client = TestClient(create_app(path))
    try:
        assert client.get("/api/v1/project").json()[
            "privacy_revision"] == revision

        stale = client.post("/api/v1/sources", json={
            "name": "Stale", "text": "x", "expected_privacy_revision": 0})
        assert stale.status_code == 409
        assert "privacy revision" in stale.text
        no_expected = client.post("/api/v1/sources", json={
            "name": "Stale no expected", "text": "x"})
        assert no_expected.status_code == 409

        r = client.patch("/api/v1/imports/defaults", json={
            "consent_policy": "unlinked", "consent_id": None})
        assert r.status_code == 200, r.text
        good = client.post("/api/v1/sources", json={
            "name": "Fresh", "text": "fresh text",
            "expected_privacy_revision": revision})
        assert good.status_code == 200, good.text
        assert good.json()["consent_state"] == "not_recorded"

        blocked = client.post("/api/v1/sources", json={
            "name": "Blocked", "text": "x", "consent_id": declined["id"],
            "expected_privacy_revision": revision})
        assert blocked.status_code == 400
        assert "CONSENT_DECLINED" in blocked.text
    finally:
        client.close()

    p = Project.open(path, readonly=True)
    try:
        assert [s["name"] for s in sources.list_sources(p)] == ["Fresh"]
        assert p.settings()["privacy_revision"] == revision
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_cli_import_friendly_errors_and_duplicate_policies(tmp_path):
    path = tmp_path / "cli-import.qlx"
    _cli_ok(path, "init", path, "--title", "CLI Import")

    good = tmp_path / "field-note.txt"
    good.write_text("Alpha field note.", encoding="utf-8")
    empty = tmp_path / "empty.txt"
    empty.write_bytes(b"")
    broken_pdf = tmp_path / "broken.pdf"
    broken_pdf.write_bytes(b"%PDF-1.7\nnot a pdf")
    legacy_doc = tmp_path / "old.doc"
    legacy_doc.write_bytes(
        b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"legacy binary")

    first = _cli_json(path, "import", good)
    assert first["name"] == "field-note.txt"
    assert first["plain_text"] == "Alpha field note."

    second = _cli_json(path, "import", good)  # default policy: rename
    assert second["name"] == "field-note (2).txt"
    assert second["item_id"] != first["item_id"]

    skipped = _cli_json(path, "import", good, "--duplicate-policy", "skip")
    assert skipped["status"] == "skipped_duplicate"
    assert skipped["item_id"] == first["item_id"]
    assert skipped["duplicate_of"] == first["item_id"]

    failed_dup = _run_cli(path, "import", good, "--duplicate-policy", "fail")
    _assert_friendly(failed_dup)
    assert "IMPORT_DUPLICATE" in failed_dup.output

    for bad_path, expected in (
            (empty, "file is empty"),
            (broken_pdf, "could not read PDF"),
            (legacy_doc, "legacy binary Office")):
        bad = _run_cli(path, "import", bad_path)
        _assert_friendly(bad)
        assert expected in bad.output

    info = _cli_json(path, "info")
    assert info["summary"]["counts"]["sources"] == 2
    assert _cli_json(path, "check")["ok"] is True
    assert _cli_json(path, "audit-verify")["ok"] is True

    p = Project.open(path, readonly=True)
    try:
        assert sorted(s["name"] for s in sources.list_sources(p)) == [
            "field-note (2).txt", "field-note.txt"]
        assert all(sources.get_text(p, s["item_id"]) == "Alpha field note."
                   for s in sources.list_sources(p))
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


# ---------------------------------------------------------------------------
# annotations
# ---------------------------------------------------------------------------


def test_annotation_crud_bounds_undo_redo_and_audit(tmp_path):
    path = tmp_path / "annotations.qlx"
    p = Project.create(path, "Annotation Study")
    try:
        src = sources.add_text(p, "Doc", "alpha beta gamma delta")
        region = sources.add_region(
            p, src["item_id"], "beta gamma", kind="transcript",
            start_x=6, length_x=10)
    finally:
        p.close()

    client = TestClient(create_app(path))
    try:
        r = client.post("/api/v1/annotations", json={
            "item_id": src["item_id"], "text": "source note",
            "start_x": 0, "length_x": 5})
        assert r.status_code == 200, r.text
        source_ann = r.json()["annotation"]
        assert source_ann["text"] == "source note"
        assert source_ann["region_id"] is None

        r = client.post("/api/v1/annotations", json={
            "item_id": src["item_id"], "region_id": region["id"],
            "text": "region note", "start_x": 0, "length_x": 4})
        assert r.status_code == 200, r.text
        region_ann = r.json()["annotation"]
        assert region_ann["region_id"] == region["id"]

        detail = client.get(f"/api/v1/sources/{src['item_id']}").json()
        assert [a["text"] for a in detail["annotations"]] == [
            "source note", "region note"]

        # Validation errors never mutate or journal.
        bad_span = client.patch(
            f"/api/v1/annotations/{region_ann['id']}",
            json={"start_x": 8, "length_x": 5})
        assert bad_span.status_code == 400
        assert "region text bounds" in bad_span.text
        assert client.patch(
            f"/api/v1/annotations/{source_ann['id']}",
            json={"text": "   "}).status_code == 400
        assert client.post("/api/v1/annotations", json={
            "item_id": src["item_id"], "text": "over",
            "start_x": 10, "length_x": 50}).status_code == 400
        assert client.post("/api/v1/annotations", json={
            "item_id": "missing-source", "text": "nope"}).status_code == 404
        assert client.patch(
            "/api/v1/annotations/missing-annotation",
            json={"text": "x"}).status_code == 404

        # Update text + span, then delete the region annotation.
        r = client.patch(
            f"/api/v1/annotations/{source_ann['id']}",
            json={"text": "edited source note", "length_x": 6})
        assert r.status_code == 200, r.text
        assert r.json()["annotation"]["text"] == "edited source note"
        assert r.json()["annotation"]["length_x"] == 6

        r = client.delete(f"/api/v1/annotations/{region_ann['id']}")
        assert r.status_code == 200 and r.json()["deleted"] is True
        assert [a["text"] for a in client.get(
            f"/api/v1/sources/{src['item_id']}").json()[
                "annotations"]] == ["edited source note"]

        # Undo the delete, the edit, both creates and the earlier region
        # create, validating the chain after every step.
        expected_undo = [
            "annotation.delete", "annotation.update",
            "annotation.create", "annotation.create", "region.create",
            "source.create",
        ]
        for index, command in enumerate(expected_undo):
            r = client.post("/api/v1/undo")
            assert r.status_code == 200, r.text
            assert r.json()["undone"] is True
            assert r.json()["command_type"] == command
            assert client.get("/api/v1/audit/verify").json()["ok"] is True
            if index == len(expected_undo) - 1:
                # Undoing the seeded source removes it (and its annotations).
                assert client.get(
                    f"/api/v1/sources/{src['item_id']}").status_code == 404
                continue
            detail = client.get(
                f"/api/v1/sources/{src['item_id']}").json()
            anns = detail["annotations"]
            if index == 0:
                assert [a["text"] for a in anns] == [
                    "edited source note", "region note"]
            elif index == 1:
                assert anns[0]["text"] == "source note"
                assert anns[0]["length_x"] == 5
            elif index == 2:
                assert [a["text"] for a in anns] == ["source note"]
            elif index == 3:
                assert anns == []
            else:
                assert anns == [] and detail["regions"] == []

        assert client.post("/api/v1/undo").json() == {"undone": False}

        # Redo restores all six commands in reverse undo order.
        for command in reversed(expected_undo):
            r = client.post("/api/v1/redo")
            assert r.status_code == 200, r.text
            assert r.json()["redone"] is True
            assert r.json()["command_type"] == command
            assert client.get("/api/v1/audit/verify").json()["ok"] is True
        detail = client.get(f"/api/v1/sources/{src['item_id']}").json()
        assert [(a["text"], a["length_x"]) for a in detail["annotations"]] == [
            ("edited source note", 6)]
        assert len(detail["regions"]) == 1
    finally:
        client.close()

    p = Project.open(path, readonly=True)
    try:
        anns = annotations.list_for_item(p, src["item_id"])
        assert [(a["text"], a["length_x"]) for a in anns] == [
            ("edited source note", 6)]
        types = [e["event_type"] for e in audit.history(p, limit=1000)]
        for event_type in ("annotation.created", "annotation.updated",
                           "annotation.deleted", "undo", "redo"):
            assert event_type in types
        details = "\n".join(
            r["detail"] or "" for r in p.query("SELECT detail FROM event_log"))
        for text in ("source note", "edited source note", "region note"):
            assert text not in details  # free annotation text is not audited
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


# ---------------------------------------------------------------------------
# search + word frequency
# ---------------------------------------------------------------------------


def test_text_search_modes_scope_http_and_cli(tmp_path):
    path = tmp_path / "search.qlx"
    p = Project.create(path, "Search Study")
    try:
        interviews = items.create(p, type="folder", name="Interviews")
        archive = items.create(p, type="folder", name="Archive")
        s1 = sources.add_text(
            p, "Interview 1",
            "I love fishing. The river is beautiful. Fishing is life.",
            parent_id=interviews["id"])
        s2 = sources.add_text(
            p, "Interview 2",
            "The fishing village is quiet. I love the river.",
            parent_id=interviews["id"])
        s3 = sources.add_text(
            p, "Archive note",
            "Fishing quota changed after the storm.",
            parent_id=archive["id"])
    finally:
        p.close()

    client = TestClient(create_app(path))
    try:
        before = client.get("/api/v1/project").json()["project"]["modified_at"]

        def search(**params):
            r = client.get("/api/v1/queries/text-search", params=params)
            assert r.status_code == 200, r.text
            return r.json()

        phrase = search(q="I love fishing", mode="phrase")
        assert phrase["total"] == 1
        hit = phrase["hits"][0]
        assert hit["text"] == "I love fishing"
        assert hit["source_id"] == s1["item_id"]
        assert hit["start"] == 0 and hit["length"] == len("I love fishing")
        text = "I love fishing. The river is beautiful. Fishing is life."
        assert text[hit["start"]:hit["start"] + hit["length"]] == hit["text"]

        all_hits = search(q="fishing river", mode="all")
        assert all_hits["total"] == 5
        assert set(all_hits["by_source"]) == {
            s1["item_id"], s2["item_id"]}

        any_hits = search(q="quiet storm", mode="any")
        assert any_hits["total"] == 2
        assert set(any_hits["by_source"]) == {
            s2["item_id"], s3["item_id"]}

        boolean_and = search(q="fishing AND village", mode="boolean")
        assert boolean_and["total"] == 2
        assert boolean_and["by_source"] == {s2["item_id"]: 2}

        boolean_not = search(q="fishing NOT village", mode="boolean")
        assert boolean_not["total"] == 3
        assert set(boolean_not["by_source"]) == {
            s1["item_id"], s3["item_id"]}

        grouped = search(q="(fishing OR quiet) AND river", mode="boolean")
        assert grouped["total"] == 6
        assert set(grouped["by_source"]) == {s1["item_id"], s2["item_id"]}

        phrase_or = search(q='"fishing village" OR quiet', mode="boolean")
        assert phrase_or["total"] == 2
        assert [h["text"] for h in phrase_or["hits"]] == [
            "fishing village", "quiet"]

        assert search(q="FISHING", mode="all", match_case="1")["total"] == 0
        assert search(q="fish", mode="all", whole_words="0")["total"] == 4
        assert search(q="fish*", mode="all", wildcards="1")["total"] == 4

        scoped = search(q="fishing", mode="all", scope=interviews["id"])
        assert scoped["total"] == 3
        assert set(scoped["by_source"]) == {s1["item_id"], s2["item_id"]}
        assert search(q="fishing", mode="all", scope=interviews["id"],
                      include_children="0")["total"] == 0

        assert search(q="", mode="all") == {
            "hits": [], "total": 0, "by_source": {}}
        assert client.get("/api/v1/queries/text-search", params={
            "q": "x", "mode": "bogus"}).status_code == 400
        assert client.get("/api/v1/queries/text-search", params={
            "q": "x", "max_hits": "0"}).status_code == 400
        assert client.get("/api/v1/queries/text-search", params={
            "q": "x", "max_hits": "100000"}).status_code == 400

        assert client.get("/api/v1/audit/verify").json()["ok"] is True
        after = client.get("/api/v1/project").json()["project"]["modified_at"]
        assert after == before  # search is read-only
    finally:
        client.close()

    # CLI parity.
    cli_boolean = _cli_json(path, "search", "fishing AND village",
                            "--mode", "boolean")
    assert cli_boolean["total"] == 2
    assert {h["source_id"] for h in cli_boolean["hits"]} == {s2["item_id"]}
    cli_phrase = _cli_json(path, "search", "I love fishing",
                           "--mode", "phrase")
    assert cli_phrase["total"] == 1
    cli_case = _cli_json(path, "search", "FISHING", "--mode", "all",
                         "--match-case")
    assert cli_case["total"] == 0
    cli_wild = _cli_json(path, "search", "fish*", "--mode", "all",
                         "--wildcards")
    assert cli_wild["total"] == 4


def test_word_frequency_scope_stopwords_http_and_cli(tmp_path):
    path = tmp_path / "wordfreq.qlx"
    p = Project.create(path, "Word Frequency")
    try:
        set_a = items.create(p, type="folder", name="Set A")
        s1 = sources.add_text(
            p, "S1", "The cat sat on the mat. The cat is happy.",
            parent_id=set_a["id"])
        s2 = sources.add_text(
            p, "S2", "The dog sat on the mat.", parent_id=set_a["id"])
        s3 = sources.add_text(p, "S3", "Cat cat cat in the hat.")
    finally:
        p.close()

    client = TestClient(create_app(path))
    try:
        def freq(**params):
            r = client.get("/api/v1/queries/word-frequency", params=params)
            assert r.status_code == 200, r.text
            return r.json()

        default = freq()
        assert default["total_words"] == 12
        assert default["distinct_words"] == 6
        assert default["source_count"] == 3
        words = {w["word"]: w for w in default["words"]}
        assert words["cat"]["count"] == 5
        assert words["mat"]["count"] == 2
        assert words["sat"]["count"] == 2
        assert "the" not in words
        assert default["words"][0]["word"] == "cat"
        assert default["words"][0]["percent"] == pytest.approx(5 / 12)

        scoped = freq(scope=set_a["id"])
        assert scoped["total_words"] == 8
        assert scoped["distinct_words"] == 5
        assert scoped["source_count"] == 2
        assert {w["word"]: w["count"] for w in scoped["words"]} == {
            "cat": 2, "mat": 2, "sat": 2, "dog": 1, "happy": 1}

        raw = freq(stop_words="0")
        assert raw["total_words"] == 22
        assert raw["distinct_words"] == 10
        raw_words = {w["word"]: w["count"] for w in raw["words"]}
        assert raw_words["the"] == 6
        assert raw_words["on"] == 2

        long_words = freq(stop_words="0", min_length="3")
        assert long_words["total_words"] == 18
        assert long_words["distinct_words"] == 7
        assert "on" not in {w["word"] for w in long_words["words"]}
        assert {w["word"]: w["count"] for w in long_words["words"]}["the"] == 6
    finally:
        client.close()

    default_cli = _cli_json(path, "wordfreq", "--limit", "5")
    assert default_cli["total_words"] == 12
    assert len(default_cli["words"]) == 5
    assert default_cli["words"][0]["word"] == "cat"
    assert "the" not in {w["word"] for w in default_cli["words"]}

    raw_cli = _cli_json(path, "wordfreq", "--limit", "3", "--no-stop-words")
    assert raw_cli["total_words"] == 22
    assert len(raw_cli["words"]) == 3
    assert [(w["word"], w["count"]) for w in raw_cli["words"]] == [
        ("the", 6), ("cat", 5), ("mat", 2)]

    raw_cli_all = _cli_json(path, "wordfreq", "--limit", "10")
    assert raw_cli_all["source_count"] == 3
    p = Project.open(path, readonly=True)
    try:
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


# ---------------------------------------------------------------------------
# classic exports, xlsx and saved reports
# ---------------------------------------------------------------------------


def test_classic_exports_json_html_csv_datasets_api_and_cli(tmp_path):
    path = tmp_path / "exports.qlx"
    seeded = _seed_export_study(path)

    client = TestClient(create_app(path))
    try:
        formats = client.get("/api/v1/exports/formats").json()
        assert {f["format"] for f in formats["formats"]} == {
            "xlsx", "docx", "pdf", "html", "md", "csv", "tsv", "json",
            "graphml"}
        assert formats["share_formats"] == ["html", "zip"]
        modified_before = client.get(
            "/api/v1/project").json()["project"]["modified_at"]

        r = client.post("/api/v1/exports", json={
            "format": "json",
            "config": {"blocks": ["summary", "codebook", "extracts",
                                  "memos", "cases"],
                       "title": "Field Export"}})
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("application/json")
        assert 'filename="Field_Export.json"' in r.headers[
            "content-disposition"]
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["x-content-type-options"] == "nosniff"
        data = r.json()
        assert data["format"] == "json"
        assert data["title"] == "Field Export"
        assert data["blocks"] == [
            "summary", "codebook", "extracts", "memos", "cases"]
        assert data["config"]["title"] == "Field Export"
        assert set(data["project"]) <= {
            "id", "title", "description", "created_at", "modified_at"}
        assert "settings" not in data["project"]
        assert "event_log" not in data and "audit" not in data

        extracts = {e["quote"]: e for e in data["extracts"]}
        assert set(extracts) == {"=SUM(A1)", "quota", TRUST_SPAN}
        formula = extracts["=SUM(A1)"]
        assert formula["start_x"] == 0 and formula["length_x"] == 8
        assert formula["source_name"] == "Interview A"
        assert formula["code_path"] == "Quota"
        assert formula["ref_type"] == "coding"
        assert formula["ai_assisted"] is False
        assert formula["reference_id"] == seeded["ref_formula"]["id"]
        assert extracts["quota"]["start_x"] == TEXT_A.index("quota")

        codebook = {c["name"]: c for c in data["codebook"]}
        assert set(codebook) == {"Quota", "Trust"}
        assert codebook["Quota"]["references"] == 2
        assert codebook["Quota"]["sources"] == 1
        assert codebook["Trust"]["references"] == 1
        assert [m["text"] for m in data["memos"]] == ["Memo body about quota."]
        case_rows = data["cases"]
        assert len(case_rows) == 1
        assert case_rows[0]["case_name"] == "Ken Nakamura"
        assert case_rows[0]["classification"] == "Participant"
        assert case_rows[0]["attribute"] == "Group"
        assert case_rows[0]["value"] == "Fishing"
        counts = data["summary"]["counts"]
        assert counts["sources"] == 2
        assert counts["codes"] == 2
        assert counts["coding_references"] == 3
        assert counts["memos"] == 1 and counts["cases"] == 1
        assert counts["annotations"] == 1
        assert isinstance(data["pii_preflight"], dict)

        # HTML report escapes project strings and embeds no scripts.
        r = client.post("/api/v1/exports", json={
            "format": "html",
            "config": {"blocks": ["extracts"], "title": "Field <Export>"}})
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("text/html")
        html = r.text
        assert html.startswith("<!doctype html>")
        assert "<title>Field &lt;Export&gt;</title>" in html
        assert "<h1>Field &lt;Export&gt;</h1>" in html
        assert "Trust &amp; care &lt;tag&gt;" in html
        assert "<tag>" not in html
        assert "<script" not in html.lower()

        # CSV extracts neutralise formulas and keep the exact schema.
        csv_res = client.post("/api/v1/exports", json={"format": "csv"})
        assert csv_res.status_code == 200, csv_res.text
        assert csv_res.headers["content-type"].startswith("text/csv")
        rows = _csv_rows(csv_res.content)
        assert rows[0] == EXTRACT_HEADERS
        assert len(rows) == 4
        by_quote = {row[16]: row for row in rows[1:]}
        assert "'=SUM(A1)" in by_quote
        assert "quota" in by_quote
        assert TRUST_SPAN in by_quote
        formula_row = by_quote["'=SUM(A1)"]
        assert formula_row[10] == "8"  # length column
        assert formula_row[15] == "false"  # AI-Assisted

        # CSV datasets: codebook / cases / memos.
        code_csv = client.post("/api/v1/exports", json={
            "format": "csv", "config": {"dataset": "codebook"}})
        assert code_csv.status_code == 200, code_csv.text
        code_rows = _csv_rows(code_csv.content)
        assert code_rows[0] == CODEBOOK_HEADERS
        assert {r[1] for r in code_rows[1:]} == {"Quota", "Trust"}
        by_code = {r[1]: r for r in code_rows[1:]}
        assert by_code["Quota"][3] == "2" and by_code["Quota"][4] == "1"
        assert by_code["Trust"][3] == "1"

        case_csv = client.post("/api/v1/exports", json={
            "format": "csv", "config": {"dataset": "cases"}})
        assert case_csv.status_code == 200, case_csv.text
        case_rows = _csv_rows(case_csv.content)
        assert case_rows[0] == CASE_HEADERS
        assert case_rows[1][:7] == [
            "case", "Ken Nakamura", "Ken Nakamura", "Participant", "Group",
            "text", "Fishing"]

        memo_csv = client.post("/api/v1/exports", json={
            "format": "csv", "config": {"dataset": "memos"}})
        assert memo_csv.status_code == 200, memo_csv.text
        memo_rows = _csv_rows(memo_csv.content)
        assert memo_rows[0] == MEMO_HEADERS
        assert memo_rows[1][1:4] == [
            "Field memo", "Field memo", "Memo body about quota."]

        # Validation errors are structured 4xx responses.
        for body, status in (
                ({}, 400),
                ({"format": "exe"}, 400),
                ({"format": "md", "unknown": 1}, 400),
                ({"format": "csv", "config": {"blocks": ["summary"]}}, 400),
                ({"format": "md", "config": {"dataset": "codebook"}}, 400),
                ({"format": "csv", "config": {"dataset": "bogus"}}, 400),
                ({"format": "md", "config": {"blocks": ["bogus"]}}, 400),
                ({"format": "md", "report_id": "missing"}, 404)):
            res = client.post("/api/v1/exports", json=body)
            assert res.status_code == status, (body, res.status_code, res.text)

        assert client.get("/api/v1/project").json()["project"][
            "modified_at"] == modified_before
        assert client.get("/api/v1/audit/verify").json()["ok"] is True
    finally:
        client.close()

    # CLI: dataset export and @config-style JSON config string.
    codebook_file = tmp_path / "codebook.csv"
    payload = _cli_json(path, "export", "--format", "csv",
                        "--dataset", "codebook", "--out", codebook_file)
    assert payload["format"] == "csv"
    assert payload["dataset"] == "codebook"
    assert Path(payload["written"]) == codebook_file
    assert payload["bytes"] == codebook_file.stat().st_size
    assert _csv_rows(codebook_file.read_bytes()) == code_rows

    json_file = tmp_path / "summary.json"
    payload = _cli_json(
        path, "export", "--format", "json",
        "--config", '{"blocks": ["summary", "codebook"], "title": "CLI Export"}',
        "--out", json_file)
    assert payload["format"] == "json"
    cli_data = json.loads(json_file.read_text(encoding="utf-8"))
    assert cli_data["title"] == "CLI Export"
    assert cli_data["blocks"] == ["summary", "codebook"]
    assert "extracts" not in cli_data

    bad = _run_cli(path, "export", "--format", "bad", "--out",
                   tmp_path / "bad.out")
    assert bad.exit_code == 1 and "Traceback" not in bad.output

    p = Project.open(path, readonly=True)
    try:
        assert p.info()["modified_at"] == modified_before
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_xlsx_and_saved_report_export_roundtrip(tmp_path):
    path = tmp_path / "reports.qlx"
    _seed_export_study(path)

    client = TestClient(create_app(path))
    try:
        # Default XLSX workbook has every supported sheet.
        r = client.post("/api/v1/exports", json={"format": "xlsx"})
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith(
            "application/vnd.openxmlformats-officedocument.spreadsheetml")
        assert 'filename="Export_Study.xlsx"' in r.headers[
            "content-disposition"]
        wb = _xlsx_sheets(r.content)
        assert list(wb) == [
            "Summary", "Codebook", "Extracts", "Code x Document", "Memos",
            "Cases & Attributes", "AI Use Statement"]
        extract_rows = wb["Extracts"]
        assert extract_rows[0] == EXTRACT_HEADERS
        assert len(extract_rows) == 4
        quotes = [row[16] for row in extract_rows[1:]]
        assert "'=SUM(A1)" in quotes
        assert TRUST_SPAN in quotes
        codebook_rows = wb["Codebook"]
        assert codebook_rows[0] == CODEBOOK_HEADERS
        assert {row[1] for row in codebook_rows[1:]} == {"Quota", "Trust"}
        memo_text = " ".join(
            str(c) for row in wb["Memos"][1:] for c in row)
        assert "Memo body about quota." in memo_text
        case_text = " ".join(
            str(c) for row in wb["Cases & Attributes"][1:] for c in row)
        assert "Ken Nakamura" in case_text and "Fishing" in case_text

        # Save a report with a custom block selection; it persists and is
        # reusable by all output formats.
        r = client.post("/api/v1/reports", json={
            "name": "Quota Report",
            "config": {"blocks": ["summary", "codebook", "extracts"]}})
        assert r.status_code == 200, r.text
        report = r.json()["report"]
        report_id = report["item_id"]
        assert report["name"] == "Quota Report"
        assert report["format"] == "markdown"
        report_cfg = json.loads(report["config"]) \
            if isinstance(report["config"], str) else report["config"]
        assert report_cfg["blocks"] == ["summary", "codebook", "extracts"]
        for heading in ("# Quota Report", "## Project Summary", "## Codebook",
                        "## Extracts"):
            assert heading in report["content"]
        assert "## Memos" not in report["content"]

        listed = client.get("/api/v1/reports").json()["reports"]
        assert [(x["item_id"], x["name"]) for x in listed] == [
            (report_id, "Quota Report")]
        got = client.get(f"/api/v1/reports/{report_id}").json()["report"]
        got_cfg = json.loads(got["config"]) \
            if isinstance(got["config"], str) else got["config"]
        assert got_cfg["blocks"] == ["summary", "codebook", "extracts"]

        r = client.post("/api/v1/exports", json={
            "format": "xlsx", "report_id": report_id})
        assert r.status_code == 200, r.text
        assert 'filename="Quota_Report.xlsx"' in r.headers[
            "content-disposition"]
        report_wb = _xlsx_sheets(r.content)
        assert list(report_wb) == ["Summary", "Codebook", "Extracts"]

        r = client.post("/api/v1/exports", json={
            "format": "md", "report_id": report_id})
        assert r.status_code == 200, r.text
        md = r.text
        assert "# Quota Report" in md
        assert "## Codebook" in md and "## Extracts" in md
        assert "## Memos" not in md

        r = client.post("/api/v1/exports", json={
            "format": "html", "report_id": report_id})
        assert r.status_code == 200, r.text
        assert "<h2>Extracts</h2>" in r.text
        assert "<h2>Memos</h2>" not in r.text

        # The saved report create is an undoable command.
        undone = client.post("/api/v1/undo")
        assert undone.status_code == 200
        assert undone.json()["undone"] is True
        assert undone.json()["command_type"] == "report.create"
        assert client.get(f"/api/v1/reports/{report_id}").status_code == 404
        redone = client.post("/api/v1/redo")
        assert redone.json()["redone"] is True
        assert client.get(f"/api/v1/reports/{report_id}").status_code == 200

        # Report validation errors are actionable.
        for body, status in (
                ({"name": "Bad", "config": {"blocks": ["nope"]}}, 400),
                ({"name": "   ", "config": {"blocks": ["summary"]}}, 400),
                ({"name": "Bad", "template": "other"}, 400),
                ({"name": "Bad", "format": "pdf"}, 400),
                ({"name": "Bad", "unknown": 1}, 400)):
            res = client.post("/api/v1/reports", json=body)
            assert res.status_code == status, (body, res.status_code, res.text)

        assert client.get("/api/v1/audit/verify").json()["ok"] is True
    finally:
        client.close()

    out_file = tmp_path / "report.md"
    _cli_ok(path, "export", "--format", "md", "--report", report_id,
            "--out", out_file)
    md_cli = out_file.read_text(encoding="utf-8")
    assert "# Quota Report" in md_cli
    assert "## Codebook" in md_cli and "## Extracts" in md_cli
    assert "## Memos" not in md_cli

    p = Project.open(path, readonly=True)
    try:
        stored = reports.get_report(p, report_id)
        assert stored is not None
        assert json.loads(stored["config"])["blocks"] == [
            "summary", "codebook", "extracts"]
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


# ---------------------------------------------------------------------------
# static read-only share packages
# ---------------------------------------------------------------------------


def test_share_html_masked_readonly_api_cli_and_errors(tmp_path):
    path = tmp_path / "share-masked.qlx"
    seeded = _seed_masked_share_study(path)

    p = Project.open(path, readonly=True)
    try:
        modified_before = p.info()["modified_at"]
        events_before = p.scalar("SELECT COUNT(*) FROM event_log")
    finally:
        p.close()

    client = TestClient(create_app(path))
    try:
        r = client.post("/api/v1/share", json={
            "format": "html", "redaction": "masked",
            "title": "Read Only <Share>"})
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("text/html")
        assert 'filename="Read-Only-Share.html"' in r.headers[
            "content-disposition"]
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["x-content-type-options"] == "nosniff"
        html = r.text

        # A self-contained read-only snapshot: no scripts loaded from the
        # network, no DOM injection sinks, strict CSP, no external URLs.
        assert html.startswith("<!doctype html>")
        assert "default-src 'none'" in html
        assert "read-only share" in html.lower()
        assert "innerHTML" not in html
        assert "textContent" in html
        assert not re.search(r'(?:src|href)\s*=\s*["\']https?://', html)
        assert "fetch(" not in html and "XMLHttpRequest" not in html
        assert "Read Only &lt;Share&gt;" in html
        assert "<Share>" not in html

        # Masked output carries no participant identifiers or PII.
        for secret in (
                "Ken Nakamura", "Interview Ken", "Community notes",
                "555-123-4567", "555-123", "ken.nakamura@example.org",
                "Ken memo"):
            assert secret not in html, secret
        assert "\\u003ctag\\u003e" in html or "&lt;tag&gt;" in html
        assert "<tag>" not in html

        viewer = _share_viewer(html)
        assert viewer["format"] == "qualix-share-viewer"
        assert viewer["version"] == 1
        assert viewer["title"] == "Read Only <Share>"
        assert viewer["redaction"] == "masked"
        assert set(viewer["project"]) <= {
            "id", "title", "description", "created_at", "modified_at"}
        forbidden = {"settings", "event_log", "ai_prompts",
                     "ai_chat_sessions", "consent_records", "audit"}
        assert forbidden.isdisjoint(viewer.keys())
        assert forbidden.isdisjoint(viewer["project"].keys())

        extracts = {e["code_name"]: e for e in viewer["extracts"]}
        quota_extract = extracts["Quota"]
        assert quota_extract["quote"] == "The quota changed"
        assert quota_extract["case"] == "P01"
        assert extracts["Trust"]["quote"] == TRUST_SPAN
        assert all("Ken" not in (s["name"] or "") for s in viewer["sources"])
        assert len(viewer["sources"]) == 2
        assert viewer["memos"][0]["name"] == "P01 memo"
        assert viewer["memos"][0]["text"] == "P01 called [phone]."
        case_rows = [c for c in viewer["cases"] if c.get("item_type") == "case"]
        assert case_rows and case_rows[0]["case_name"] == "P01"
        assert seeded["consent"]["id"] not in html  # no consent registry ids

        # POST /api/share is the only share surface; building a package is
        # read-only and does not mutate the project.
        assert client.get("/api/v1/share").status_code == 405

        for body, status in (
                ({}, 400),
                ({"format": "bogus"}, 400),
                ({"format": "html", "redaction": "secret"}, 400),
                ({"format": "html", "redaction": None}, 400),
                ({"format": "html", "config": {"redaction": None}}, 400),
                ({"format": "html", "unknown": 1}, 400),
                ({"format": "html", "config": []}, 400),
                ({"format": "html", "title": "   "}, 400)):
            res = client.post("/api/v1/share", json=body)
            assert res.status_code == status, (body, res.status_code, res.text)
    finally:
        client.close()

    p = Project.open(path, readonly=True)
    try:
        assert p.info()["modified_at"] == modified_before
        assert p.scalar("SELECT COUNT(*) FROM event_log") == events_before
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()

    # CLI share writes the same self-contained page and protects the project.
    out_html = tmp_path / "share.html"
    payload = _cli_json(path, "share", "--format", "html",
                        "--redaction", "masked",
                        "--title", "Read Only <Share>",
                        "--out", out_html)
    assert payload["format"] == "html"
    assert payload["redaction"] == "masked"
    assert payload["bytes"] == out_html.stat().st_size
    assert Path(payload["written"]) == out_html
    cli_html = out_html.read_text(encoding="utf-8")
    assert cli_html.startswith("<!doctype html>")
    assert "default-src 'none'" in cli_html
    assert "Ken Nakamura" not in cli_html
    assert "555-123" not in cli_html

    bad_fmt = _run_cli(path, "share", "--format", "pdf", "--out",
                       tmp_path / "bad-share.html")
    assert bad_fmt.exit_code == 1 and "unsupported share format" in \
        bad_fmt.output and "Traceback" not in bad_fmt.output
    assert not (tmp_path / "bad-share.html").exists()
    bad_redaction = _run_cli(path, "share", "--format", "html",
                             "--redaction", "secret", "--out",
                             tmp_path / "bad-redaction.html")
    assert bad_redaction.exit_code == 1
    assert "redaction" in bad_redaction.output
    protect = _run_cli(path, "share", "--format", "html", "--out", path)
    assert protect.exit_code == 1 and "Traceback" not in protect.output


def test_share_zip_consented_manifest_determinism_and_cli(tmp_path):
    path = tmp_path / "share-consented.qlx"
    p = Project.create(path, "Consent Share",
                       description="Secret description Ken")
    try:
        allowed = sources.add_text(p, "Allowed Alpha", "alpha allowed quote")
        second = sources.add_text(p, "Allowed Delta", "delta allowed")
        hidden = sources.add_text(p, "Hidden Beta", "SECRET-B unconsented quote")
        c1 = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis", "quotation",
                                                  "sharing"],
            source_ids=[allowed["item_id"], second["item_id"]])
        c2 = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"],
            source_ids=[hidden["item_id"]])
        code = coding.create_code(p, "Shared")
        coding.code_span(p, code["id"], allowed["item_id"], 0, 5)
        coding.code_span(p, code["id"], hidden["item_id"], 0, 8)
        memo_ok = memos.create(p, "Allowed memo", "Allowed memo body alpha")
        memo_bad = memos.create(p, "Loose memo", "LOOSE-MEMO-SECRET")
        relations.link_memo(p, memo_ok["item_id"], allowed["item_id"])
        case = cases.create_case(p, "Hidden Person Case")
        relations.create_relationship(p, case["id"], hidden["item_id"],
                                      name="hidden rel")
        relations.create_relationship(p, case["id"], allowed["item_id"],
                                      name="allowed rel")
        relations.create_relationship(p, allowed["item_id"], second["item_id"],
                                      name="ok")
        sets.create_static(p, "MixedSet", members=[
            allowed["item_id"], hidden["item_id"], code["id"]])
    finally:
        p.close()

    client = TestClient(create_app(path))
    try:
        r1 = client.post("/api/v1/share", json={
            "format": "zip", "redaction": "consented"})
        assert r1.status_code == 200, r1.text
        assert r1.headers["content-type"].startswith("application/zip")
        assert 'filename="Consent-Share.zip"' in r1.headers[
            "content-disposition"]
        r2 = client.post("/api/v1/share", json={
            "format": "zip", "redaction": "consented"})
        assert r2.content == r1.content  # deterministic archives
        data = r1.content

        zf = zipfile.ZipFile(io.BytesIO(data))
        assert zf.namelist() == [
            "index.html", "data.json", "manifest.json", "README.txt"]
        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["format"] == "qualix-share-package"
        assert manifest["version"] == 1
        assert manifest["redaction"] == "consented"
        assert manifest["title"] == "Consent Share"
        files = {f["path"]: f for f in manifest["files"]}
        assert set(files) == {"index.html", "data.json"}
        for name in ("index.html", "data.json"):
            payload = zf.read(name)
            assert files[name]["bytes"] == len(payload)
            assert files[name]["sha256"] == hashlib.sha256(payload).hexdigest()

        data_json = zf.read("data.json")
        blob = data_json.decode("utf-8")
        viewer = json.loads(data_json)
        assert viewer["redaction"] == "consented"
        assert viewer["project"]["description"] == ""  # may name others
        assert [s["name"] for s in viewer["sources"]] == [
            "Allowed Alpha", "Allowed Delta"]
        assert [m["name"] for m in viewer["memos"]] == ["Allowed memo"]
        assert [(e["quote"], e["source_name"]) for e in viewer["extracts"]] \
            == [("alpha", "Allowed Alpha")]
        assert "Shared" in {c["name"] for c in viewer["codebook"]}
        assert "consented" in " ".join(viewer["warnings"]).lower()

        # No unconsented source, memo, case or description leaks anywhere.
        for secret in (
                "Hidden Beta", "SECRET-B unconsented quote", "Loose memo",
                "LOOSE-MEMO-SECRET", "Hidden Person Case",
                "Secret description Ken", "hidden rel", "P02"):
            assert secret not in blob, secret
            assert secret not in zf.read("index.html").decode("utf-8"), secret
            assert secret not in zf.read("README.txt").decode("utf-8"), secret
        embedded = _share_viewer(zf.read("index.html").decode("utf-8"))
        assert embedded == viewer
        readme = zf.read("README.txt").decode("utf-8").lower()
        assert "offline" in readme and "snapshot" in readme
        assert "no scripts, network requests or project mutation" in \
            zf.read("index.html").decode("utf-8").lower()
    finally:
        client.close()

    # CLI produces the identical deterministic archive.
    out_zip = tmp_path / "share.zip"
    payload = _cli_json(path, "share", "--format", "zip",
                        "--redaction", "consented", "--out", out_zip)
    assert payload["format"] == "zip"
    assert payload["redaction"] == "consented"
    assert payload["bytes"] == out_zip.stat().st_size
    assert out_zip.read_bytes() == data
    assert zipfile.ZipFile(out_zip).namelist()[0] == "index.html"
    assert zipfile.ZipFile(out_zip).read("data.json") == data_json

    p = Project.open(path, readonly=True)
    try:
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


# ---------------------------------------------------------------------------
# undo/redo and audit trail
# ---------------------------------------------------------------------------


def test_undo_redo_across_command_kinds_with_chain_check_each_step(tmp_path):
    path = tmp_path / "undo.qlx"
    p = Project.create(path, "Undo Study")
    try:
        folder = items.create(p, type="folder", name="Files")
        src = sources.add_text(p, "Interview", "alpha beta gamma",
                               parent_id=folder["id"])
        code = coding.create_code(p, "Theme")
        ref = coding.code_span(p, code["id"], src["item_id"], 0, 5)
        ann = annotations.create(p, src["item_id"], "first note",
                                 start_x=0, length_x=5)
        annotations.update(p, ann["id"], text="edited note")
        items.rename(p, folder["id"], "Data")
        cls = cases.create_classification(p, "Person", kind="case")
        attr = cases.create_attribute(p, cls["id"], "Age", data_type="number")
        case = cases.create_case(p, "Ken")
        cases.set_value(p, attr["id"], case["id"], 52)
        memo = memos.create(p, "Memo", "memo text")
        link = relations.create_relationship(
            p, src["item_id"], case["id"], name="linked")
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()

    expected_undo = [
        "link.create", "memo.create", "attribute_value.set",
        "classification.assign", "item.create", "attribute.create",
        "item.create", "item.rename", "annotation.update",
        "annotation.create", "reference.create", "item.create",
        "source.create", "item.create",
    ]
    p = Project.open(path)
    try:
        assert audit.undo_stack(p) == {"undo": len(expected_undo), "redo": 0}
        for index, command in enumerate(expected_undo):
            res = audit.undo_last(p)
            assert res["undone"] is True
            assert res["command_type"] == command
            assert audit.verify_chain(p)["ok"] is True, index
            if index == 0:
                assert relations.list_relationships(p) == []
            elif index == 1:
                assert memos.list_memos(p) == []
            elif index == 2:
                assert cases.values_for_item(p, case["id"]) == []
            elif index == 3:
                assert p.scalar(
                    "SELECT COUNT(*) FROM classifications_members "
                    "WHERE item_id = ?", (case["id"],)) == 0
            elif index == 4:
                assert items.get(p, case["id"]) is None
            elif index == 5:
                assert cases.get_attribute(p, attr["id"]) is None
            elif index == 6:
                assert items.get(p, cls["id"]) is None
            elif index == 7:
                assert items.require(p, folder["id"])["name"] == "Files"
            elif index == 8:
                assert annotations.list_for_item(p, src["item_id"])[0][
                    "text"] == "first note"
            elif index == 9:
                assert annotations.list_for_item(p, src["item_id"]) == []
            elif index == 10:
                assert coding.references_for_source(p, src["item_id"]) == []
            elif index == 11:
                assert items.get(p, code["id"]) is None
            elif index == 12:
                assert sources.get(p, src["item_id"]) is None
            else:
                assert items.get(p, folder["id"]) is None
        assert audit.undo_stack(p) == {"undo": 0, "redo": len(expected_undo)}
        assert audit.undo_last(p) == {"undone": False}
        assert audit.verify_chain(p)["ok"] is True

        # Redo replays every command in original order (reverse of undo).
        for command in reversed(expected_undo):
            res = audit.redo_last(p)
            assert res["redone"] is True
            assert res["command_type"] == command
            assert audit.verify_chain(p)["ok"] is True
        assert audit.redo_last(p) == {"redone": False}

        assert items.require(p, folder["id"])["name"] == "Data"
        assert sources.get_text(p, src["item_id"]) == "alpha beta gamma"
        assert sources.get(p, src["item_id"])["hierarchical_name"] == \
            "Data\\Interview"
        assert [coding.coded_text(p, r) for r in
                coding.references_for_source(p, src["item_id"])] == ["alpha"]
        assert [a["text"] for a in
                annotations.list_for_item(p, src["item_id"])] == ["edited note"]
        assert [(v["attribute_name"], v["value_number"]) for v in
                cases.values_for_item(p, case["id"])] == [("Age", 52.0)]
        assert [m["name"] for m in memos.list_memos(p)] == ["Memo"]
        assert len(relations.list_relationships(p)) == 1
        assert audit.undo_stack(p) == {
            "undo": len(expected_undo), "redo": 0}
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True

        # A fresh command discards the redo stack.
        audit.undo_last(p)
        assert audit.undo_stack(p)["redo"] == 1
        sources.add_text(p, "After undo", "new branch")
        assert audit.undo_stack(p)["redo"] == 0
        assert audit.redo_last(p) == {"redone": False}
        assert audit.verify_chain(p)["ok"] is True

        # Reopen: state and chain must still be intact on disk.
        types = [e["event_type"] for e in audit.history(p, limit=1000)]
        assert "undo" in types and "redo" in types
    finally:
        p.close()

    p = Project.open(path, readonly=True)
    try:
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_audit_log_filters_cli_and_http(tmp_path):
    path = tmp_path / "audit-log.qlx"
    p = Project.create(path, "Audit Study")
    try:
        src = sources.add_text(p, "Interview", "I love fishing.")
        code = coding.create_code(p, "Fishing")
        coding.code_span(p, code["id"], src["item_id"], 7, 7)
        annotations.create(p, src["item_id"], "secret note",
                           start_x=0, length_x=5)
        _manual_event(p, "manual.alpha", occurred_at="2026-01-01T10:00:00Z",
                      user_id="u1", item_id="i1",
                      detail={"note": "needle one"})
        _manual_event(p, "manual.alpha", occurred_at="2026-01-02T10:00:00Z",
                      user_id="u2", item_id="i2",
                      detail={"note": "100%_literal"})
        _manual_event(p, "manual.beta", occurred_at="2026-01-03T10:00:00Z",
                      user_id="u1", item_id="i1",
                      detail={"note": "needle two"})
        total_events = p.scalar("SELECT COUNT(*) FROM event_log")
    finally:
        p.close()

    # CLI audit-log filters: type, search, order, limit, item and date range.
    events = _cli_json(path, "audit-log", "--type", "manual.alpha",
                       "--type", "manual.beta", "--search", "needle",
                       "--order", "desc", "--limit", "1")
    assert len(events) == 1
    assert events[0]["event_type"] == "manual.beta"
    assert events[0]["detail"] == {"note": "needle two"}
    assert events[0]["user_id"] == "u1"

    by_item = _cli_json(path, "audit-log", "--type", "source.created",
                        "--item", src["item_id"])
    assert len(by_item) == 1
    assert by_item[0]["event_type"] == "source.created"
    assert by_item[0]["item_id"] == src["item_id"]

    by_user = _cli_json(path, "audit-log", "--type", "manual.alpha",
                        "--user", "u1")
    assert [e["item_id"] for e in by_user] == ["i1"]

    by_date = _cli_json(path, "audit-log", "--type", "manual.alpha",
                        "--since", "2026-01-02", "--until", "2026-01-02")
    assert len(by_date) == 1
    assert by_date[0]["user_id"] == "u2"
    assert by_date[0]["detail"] == {"note": "100%_literal"}
    assert _cli_json(path, "audit-log", "--type", "manual.alpha",
                     "--search", "100%_literal")[0]["user_id"] == "u2"

    for args in (
            ("audit-log", "--since", "bad"),
            ("audit-log", "--order", "up"),
            ("audit-log", "--limit", "0")):
        bad = _run_cli(path, *args)
        _assert_friendly(bad)

    assert _cli_json(path, "audit-verify")["ok"] is True

    # HTTP audit viewer and strict parameter validation.
    client = TestClient(create_app(path))
    try:
        r = client.get("/api/v1/audit", params={
            "types": "manual.alpha,manual.beta", "limit": 2, "offset": 1,
            "order": "desc", "search": "needle"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["total"] == 2
        assert len(body["events"]) == 1
        assert body["order"] == "desc"
        assert body["filters"]["event_types"] == ["manual.alpha",
                                                   "manual.beta"]
        assert body["filters"]["search"] == "needle"
        assert body["events"][0]["event_type"] == "manual.alpha"
        assert "stack" in body

        for qs in ("?limit=0", "?limit=1001", "?offset=-1", "?order=up",
                   "?since=bad", "?unknown=1", "?search="):
            assert client.get("/api/v1/audit" + qs).status_code == 400, qs

        stats = client.get("/api/v1/audit/stats").json()
        assert stats["verification"]["ok"] is True
        assert stats["events"]["total"] == total_events
        names = {row["event_type"] for row in client.get(
            "/api/v1/audit/event-types").json()["event_types"]}
        assert {"manual.alpha", "manual.beta"} <= names

        # Reading the audit log never appends events.
        assert client.get("/api/v1/audit/verify").json()["events"] == \
            total_events
    finally:
        client.close()

    p = Project.open(path, readonly=True)
    try:
        assert p.scalar("SELECT COUNT(*) FROM event_log") == total_events
    finally:
        p.close()


def test_audit_export_filters_formats_and_redaction(tmp_path):
    path = tmp_path / "audit-export.qlx"
    p = Project.create(path, "Audit Export Study")
    try:
        src = sources.add_text(p, "Interview", "I love fishing.")
        coding.create_code(p, "Fishing")
        _manual_event(p, "manual.alpha", occurred_at="2026-01-01T10:00:00Z",
                      user_id="u1", item_id="i1",
                      detail={"note": "needle one"})
        _manual_event(p, "manual.alpha", occurred_at="2026-01-02T10:00:00Z",
                      user_id="u2", item_id="i2",
                      detail={"note": "100%_literal"})
        _manual_event(p, "manual.beta", occurred_at="2026-01-03T10:00:00Z",
                      user_id="u1", item_id="i1",
                      detail={"note": "needle two"})
        privacy.create_consent(
            p, participant_code="SECRET-P01", participant_name="Secret Name",
            contact="secret@example.com", notes="private note",
            purposes=["analysis"], source_ids=[src["item_id"]])
        total_events = p.scalar("SELECT COUNT(*) FROM event_log")
    finally:
        p.close()

    # CSV export filtered by type and date, with chain verification metadata.
    out_csv = tmp_path / "audit.csv"
    summary = _cli_json(path, "audit-export", "--format", "csv",
                        "--out", out_csv, "--type", "manual.alpha",
                        "--since", "2026-01-02", "--until", "2026-01-02")
    assert Path(summary["written"]) == out_csv
    assert summary["format"] == "csv"
    assert summary["media_type"] == "text/csv; charset=utf-8"
    assert summary["events"] == summary["total"] == 1
    assert summary["verification_ok"] is True
    assert summary["filters"] == {
        "event_types": ["manual.alpha"], "user_id": None, "item_id": None,
        "since": "2026-01-02T00:00:00Z", "until": "2026-01-02T23:59:59Z",
        "search": None}
    rows = _csv_rows(out_csv.read_bytes())
    assert rows[0] == [
        "seq", "occurred_at", "user_id", "event_type", "item_id",
        "command_status", "detail", "prev_hash", "hash"]
    assert len(rows) == 2
    assert rows[1][2:5] == ["u2", "manual.alpha", "i2"]
    assert json.loads(rows[1][6]) == {"note": "100%_literal"}
    assert len(rows[1][8]) == 64

    # JSON export with a sensitive search term: the term and consent PII are
    # redacted from the export while the full chain is still verified.
    out_json = tmp_path / "audit.json"
    summary = _cli_json(path, "audit-export", "--format", "json",
                        "--out", out_json, "--search", "SECRET-P01")
    assert summary["format"] == "json"
    assert summary["events"] == summary["total"] >= 1
    assert summary["verification_ok"] is True
    assert summary["filters"]["search"] == "[redacted]"
    raw_json = out_json.read_text(encoding="utf-8")
    for secret in ("SECRET-P01", "Secret Name", "secret@example.com",
                   "private note", "I love fishing"):
        assert secret not in raw_json, secret
    data = json.loads(raw_json)
    assert data["export"] == "qualix-audit"
    assert data["version"] == 1
    assert data["project"]["title"] == "Audit Export Study"
    assert data["verification"]["ok"] is True
    assert data["verification"]["events"] == total_events
    assert data["disclosure"]["events"]["total"] == total_events
    assert data["filters"]["search"] == "[redacted]"
    assert data["redaction"]["policy"] == "sensitive-fields-redacted"
    assert set(data["redaction"]["fields"]) == {
        "participant_code", "participant_name", "contact", "notes"}
    assert "[redacted]" in raw_json
    # The underlying audit event in the database still records the original
    # consent detail; only the exported view is redacted.
    p = Project.open(path, readonly=True)
    try:
        raw_detail = p.scalar(
            "SELECT detail FROM event_log WHERE event_type = "
            "'privacy.consent_created'")
        assert "SECRET-P01" in raw_detail
    finally:
        p.close()

    # HTML and Markdown exports of a filtered type.
    out_html = tmp_path / "audit.html"
    summary = _cli_json(path, "audit-export", "--format", "html",
                        "--out", out_html, "--type", "manual.beta")
    assert summary["events"] == summary["total"] == 1
    html = out_html.read_text(encoding="utf-8")
    assert "qualix audit log" in html.lower()
    assert "manual.beta" in html
    assert "VALID" in html and "@media print" in html
    assert "<script" not in html.lower()

    out_md = tmp_path / "audit.md"
    summary = _cli_json(path, "audit-export", "--format", "md",
                        "--out", out_md, "--type", "manual.beta")
    assert summary["format"] == "md"
    md = out_md.read_text(encoding="utf-8")
    assert "# qualix audit log" in md
    assert "Hash chain: **VALID**" in md
    assert "manual.beta" in md

    # Errors: unsupported format, bad order, project overwrite protection.
    for args, expected in (
            (("audit-export", "--format", "pdf", "--out",
              tmp_path / "x.pdf"), "format must be"),
            (("audit-export", "--format", "json", "--out",
              tmp_path / "x.json", "--order", "up"), "order"),
            (("audit-export", "--format", "json", "--out", path),
             "refusing to overwrite")):
        bad = _run_cli(path, *args)
        _assert_friendly(bad)
        assert expected in bad.output

    # HTTP export headers, filters and validation.
    client = TestClient(create_app(path))
    try:
        r = client.get("/api/v1/audit/export", params={
            "format": "csv", "types": "manual.alpha", "search": "needle",
            "order": "desc"})
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("text/csv")
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["x-content-type-options"] == "nosniff"
        assert "attachment; filename=\"qualix-audit-" in r.headers[
            "content-disposition"]
        http_rows = list(csv.reader(io.StringIO(r.text, newline="")))
        assert len(http_rows) == 2
        assert http_rows[1][3] == "manual.alpha"

        default = client.get("/api/v1/audit/export",
                             params={"types": "manual.beta"})
        assert default.status_code == 200
        assert default.headers["content-type"].startswith("application/json")
        body = default.json()
        assert body["total"] == 1
        assert body["verification"]["ok"] is True
        assert body["events"][0]["event_type"] == "manual.beta"

        md_resp = client.get("/api/v1/audit/export", params={
            "format": "markdown", "types": "manual.beta"})
        assert md_resp.status_code == 200
        assert md_resp.headers["content-type"].startswith("text/markdown")
        assert "# qualix audit log" in md_resp.text

        for qs in ("?format=pdf", "?format=", "?bad=1", "?since=bad",
                   "?types=", "?order=up"):
            res = client.get("/api/v1/audit/export" + qs)
            assert res.status_code == 400, qs
            assert res.headers["cache-control"] == "no-store"
            assert res.headers["x-content-type-options"] == "nosniff"
    finally:
        client.close()

    p = Project.open(path, readonly=True)
    try:
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


# ---------------------------------------------------------------------------
# QDPX round-trip, redaction and CLI merge guards
# ---------------------------------------------------------------------------


def test_qdpx_roundtrip_preserves_sources_coding_cases_memos_sets_links_and_codebook(tmp_path):
    path = tmp_path / "qdpx-source.qlx"
    p = Project.create(path, "QDPX Rich Study")
    try:
        folder = items.create(p, type="folder", name="Fieldwork")
        sub = items.create(p, type="folder", name="Visit 1",
                           parent_id=folder["id"])
        cat = coding.create_code(p, "Sentiment", role="category")
        pos = coding.create_code(p, "Positive", parent_id=cat["id"],
                                 nickname="pos", color_argb=0xFF112233)
        env = coding.create_code(p, "Environment", parent_id=sub["id"],
                                 aggregate=True, nickname="env")
        alpha = coding.create_code(p, "Alpha", parent_id=env["id"],
                                   description="Water mentions")
        s1 = sources.add_text(p, "Interview 1",
                              "I love fishing. The river is clean.")
        s2 = sources.add_text(p, "Interview 2",
                              "Fishing is hard. The river floods.")
        coding.code_span(p, pos["id"], s1["item_id"], 7, 7)       # fishing
        coding.code_span(p, env["id"], s1["item_id"], 16, 19)     # river
        coding.code_span(p, alpha["id"], s2["item_id"], 0, 7)     # Fishing
        # Extension-only reference (explicit start_y=0) preserved via sidecar.
        ext_ref = coding.code_span(p, alpha["id"], s2["item_id"], 8, 2,
                                   start_y=0)                     # is
        cls = cases.create_classification(p, "Person", kind="case")
        age = cases.create_attribute(p, cls["id"], "Age", data_type="number")
        grp = cases.create_attribute(p, cls["id"], "Group", data_type="text")
        for name, age_v, group in [("Ken", 52, "Fishing"),
                                   ("Wanda", 44, "Tourism")]:
            case = cases.create_case(p, name)
            cases.set_value(p, age["id"], case["id"], age_v)
            cases.set_value(p, grp["id"], case["id"], group)
        memo = memos.create(p, "Protocol", "Keep coding consistent.")
        set_item = sets.create_static(p, "Coded", members=[
            s1["item_id"], pos["id"], memo["item_id"]])
        relations.create_relationship(
            p, s1["item_id"], s2["item_id"], name="follows")
        annotations.create(p, s1["item_id"], "review note",
                           start_x=0, length_x=5)
        sources.add_region(p, s1["item_id"], "I love fishing",
                           kind="transcript", start_x=0, length_x=14)
        reports.save_report(p, "Summary report", "# summary",
                            config={"blocks": ["summary"]})
        archive = tmp_path / "rich.qdpx"
        rep = qdpx.export_loss_report(p)
        qdpx.export_qdpx(p, archive)
    finally:
        p.close()

    loss_by_entity = {item["entity"]: item["count"] for item in rep["items"]}
    assert loss_by_entity["annotations"] == 1
    assert loss_by_entity["regions"] == 1
    assert loss_by_entity["reports"] == 1
    assert loss_by_entity["coding_references.extension_only"] == 1
    assert loss_by_entity["codebook.folders_as_categories"] == 1
    assert loss_by_entity["codebook.metadata_extension_only"] == 3
    assert loss_by_entity["event_log"] >= 1
    assert rep["total_count"] == sum(loss_by_entity.values())

    with zipfile.ZipFile(archive) as zf:
        names = set(zf.namelist())
        assert {"project.qde", "qualix-extension.json",
                "qualix-loss-report.json"} <= names
        qde = zf.read("project.qde")
        ext = json.loads(zf.read("qualix-extension.json"))
        loss_in_archive = json.loads(zf.read("qualix-loss-report.json"))

    xml_text = qde.decode("utf-8")
    assert xml_text.count('isCodable="false"') == 3  # 2 folders + category
    for expected in ("Fieldwork", "Visit 1", "Environment", "Positive",
                     "Alpha", "Sentiment", "Ken", "Wanda", "Protocol",
                     "Coded", "follows", "QDPX Rich Study"):
        assert expected in xml_text, expected
    assert ext["redaction"] == "none"
    assert ext["files"] == []
    assert ext["code_metadata"][folder["id"]]["kind"] == "folder"
    assert ext["code_metadata"][sub["id"]]["kind"] == "folder"
    assert ext["code_metadata"][cat["id"]]["role"] == "category"
    assert ext["code_metadata"][env["id"]]["aggregate"] is True
    assert ext["code_metadata"][env["id"]]["nickname"] == "env"
    assert ext["code_metadata"][pos["id"]]["color_argb"] == 0xFF112233
    ext_refs = {r["id"]: r for r in ext["references"]}
    assert ext_refs[ext_ref["id"]]["start_y"] == 0
    assert ext_refs[ext_ref["id"]]["start_x"] == 8
    assert ext_refs[ext_ref["id"]]["length_x"] == 2
    assert loss_in_archive["total_count"] == rep["total_count"]
    assert {i["entity"]: i["count"] for i in loss_in_archive["items"]} == \
        loss_by_entity

    # Fresh-project import restores the complete model as one transaction.
    dst_path = tmp_path / "qdpx-dest.qlx"
    dst = Project.create(dst_path, "Imported")
    try:
        counts = qdpx.import_qdpx(dst, archive)
        assert counts["codes"] == 4
        assert counts.get("folders") == 2
        assert counts["sources"] == 2
        assert counts["coding_references"] == 4
        assert counts["cases"] == 2
        assert counts["variables"] == 2
        assert counts["sets"] == 1
        assert counts["links"] == 1
        assert counts["notes"] == 1
        assert counts["losses"] == []

        by_name = {s["name"]: s for s in sources.list_sources(dst)}
        assert set(by_name) == {"Interview 1", "Interview 2"}
        assert sources.get_text(dst, by_name["Interview 1"]["item_id"]) == \
            "I love fishing. The river is clean."
        assert sources.get_text(dst, by_name["Interview 2"]["item_id"]) == \
            "Fishing is hard. The river floods."
        refs1 = {coding.coded_text(dst, r): r for r in
                 coding.references_for_source(dst, by_name["Interview 1"]["item_id"])}
        assert set(refs1) == {"fishing", "The river is clean."}
        refs2 = {coding.coded_text(dst, r): r for r in
                 coding.references_for_source(dst, by_name["Interview 2"]["item_id"])}
        assert set(refs2) == {"Fishing", "is"}
        assert refs2["is"]["start_y"] == 0

        nodes = {r["name"]: dict(r) for r in dst.query(
            "SELECT id, name, type, parent_id, code_role, aggregate, nickname, "
            "color_argb, description FROM items "
            "WHERE type IN ('code', 'folder')")}
        assert nodes["Fieldwork"]["type"] == "folder"
        assert nodes["Visit 1"]["parent_id"] == nodes["Fieldwork"]["id"]
        assert nodes["Environment"]["parent_id"] == nodes["Visit 1"]["id"]
        assert nodes["Environment"]["aggregate"] in (1, True)
        assert nodes["Environment"]["nickname"] == "env"
        assert nodes["Alpha"]["parent_id"] == nodes["Environment"]["id"]
        assert nodes["Alpha"]["description"] == "Water mentions"
        assert nodes["Sentiment"]["code_role"] == "category"
        assert nodes["Positive"]["parent_id"] == nodes["Sentiment"]["id"]
        assert nodes["Positive"]["nickname"] == "pos"
        assert nodes["Positive"]["color_argb"] == 0xFF112233

        attr_types = {r["name"]: r["data_type"] for r in dst.query(
            "SELECT name, data_type FROM attributes ORDER BY name")}
        assert attr_types == {"Age": "number", "Group": "text"}
        case_values = {}
        for case in items.list_by_type(dst, "case"):
            case_values[case["name"]] = {
                v["attribute_name"]: (v["value_number"], v["value_text"])
                for v in cases.values_for_item(dst, case["id"])}
        assert case_values["Ken"]["Age"][0] == 52.0
        assert case_values["Ken"]["Group"][1] == "Fishing"
        assert case_values["Wanda"]["Age"][0] == 44.0
        assert case_values["Wanda"]["Group"][1] == "Tourism"

        memos_imported = {m["name"]: m for m in memos.list_memos(dst)}
        assert set(memos_imported) == {"Protocol"}
        assert sources.get_text(dst, memos_imported["Protocol"]["id"]) == \
            "Keep coding consistent."

        imported_set = next(r for r in dst.query(
            "SELECT s.item_id, i.name FROM sets s JOIN items i ON i.id = s.item_id"))
        assert imported_set["name"] == "Coded"
        members = {(m.get("type"), m.get("name")) for m in sets.members(
            dst, imported_set["item_id"])}
        assert members == {("code", "Positive"), ("source", "Interview 1"),
                           ("memo", "Protocol")}

        rels = relations.list_relationships(dst)
        assert len(rels) == 1
        assert rels[0]["name"] == "follows"
        assert rels[0]["from_name"] == "Interview 1"
        assert rels[0]["to_name"] == "Interview 2"

        assert dst.self_check()["ok"] is True
        assert audit.verify_chain(dst)["ok"] is True
    finally:
        dst.close()


def test_qdpx_masked_export_invariants_and_reimport_via_cli(tmp_path):
    path = tmp_path / "qdpx-masked.qlx"
    p = Project.create(path, "Helen Carter Study")
    try:
        text = (
            "Helen Carter said: email helen.carter@example.org or call "
            "+1 415-555-0199."
        )
        src = sources.add_text(p, "Helen Carter", text)
        keep = sources.add_text(p, "Keep source", "keep this plain text")
        pdf = sources.add_text(
            p, "Helen Carter PDF", "Helen Carter pdf text",
            subtype=SourceFormat.PDF, content=b"%PDF-HIDDEN-Helen-Carter")
        code = coding.create_code(p, "Helen Carter Code")
        name_at = text.index("Helen Carter")
        email_at = text.index("helen.carter@example.org")
        coding.code_span(p, code["id"], src["item_id"], name_at,
                         len("Helen Carter"))
        coding.code_span(p, code["id"], src["item_id"], email_at,
                         len("helen.carter@example.org"))
        coding.code_span(p, code["id"], keep["item_id"], 0, 4)
        # Extension-only duplicate selection (start_y=0) must be remapped too.
        ext_ref = coding.code_span(p, code["id"], src["item_id"], name_at,
                                   len("Helen Carter"), start_y=0)
        memo = memos.create(p, "Memo Helen Carter",
                            "Helen Carter wrote from jane@example.org")
        relations.link_memo(p, memo["item_id"], src["item_id"])
        cases.create_case(p, "Helen Carter Case")
        sets.create_static(p, "Helen Carter Set",
                           members=[src["item_id"], code["id"]])
        annotations.create(p, src["item_id"], "phone +1 415-555-0199",
                           start_x=0, length_x=5)
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Helen Carter",
            contact="helen.carter@example.org",
            purposes=["analysis", "quotation", "sharing"],
            source_ids=[src["item_id"]])
    finally:
        p.close()

    archive = tmp_path / "masked.qdpx"
    loss_path = tmp_path / "masked-loss.json"
    payload = _cli_json(path, "export-qdpx", archive, "--redaction", "masked",
                        "--loss-report", loss_path)
    assert Path(payload["written"]) == archive
    assert payload["redaction"] == "masked"
    assert archive.is_file() and loss_path.is_file()
    loss_items = {x["entity"]: x["count"]
                  for x in payload["loss_report"]["items"]}
    assert loss_items["annotations"] == 1
    loss_file = json.loads(loss_path.read_text(encoding="utf-8"))
    assert loss_file["total_count"] == payload["loss_report"]["total_count"]
    assert {x["entity"]: x["count"] for x in loss_file["items"]} == loss_items

    with zipfile.ZipFile(archive) as zf:
        names = zf.namelist()
        qde_bytes = zf.read("project.qde")
        ext = json.loads(zf.read("qualix-extension.json"))
        archived_loss = zf.read("qualix-loss-report.json").decode("utf-8")
    assert not any(n.startswith("Sources/files/") for n in names)
    qde = qde_bytes.decode("utf-8")
    loss_text = loss_path.read_text(encoding="utf-8")
    secrets = ["Helen Carter", "helen.carter@example.org", "415-555-0199",
               "jane@example.org", "PDF-HIDDEN-Helen-Carter", "Helen"]
    for secret in secrets:
        assert secret not in qde, secret
        assert secret not in loss_text, secret
        assert secret not in archived_loss, secret
    assert "P01" in qde
    assert ext["redaction"] == "masked"
    assert ext["files"] == []
    ext_refs = {r["id"]: r for r in ext["references"]}
    assert ext_ref["id"] in ext_refs
    assert ext_refs[ext_ref["id"]]["start_y"] == 0
    assert ext_refs[ext_ref["id"]]["start_x"] == 0
    assert ext_refs[ext_ref["id"]]["length_x"] == 3  # "P01" in masked text

    root = ET.fromstring(qde_bytes)
    src_els = root.findall(f".//{QDA_NS}TextSource")
    src_names = {el.attrib["name"] for el in src_els}
    assert "P01" in src_names and len(src_names) == 2
    assert root.find(f".//{QDA_NS}PDFSource") is None
    p01_el = next(el for el in src_els if el.attrib["name"] == "P01")
    plain = p01_el.findtext(f"{QDA_NS}PlainTextContent") or ""
    assert plain.startswith("P01 said: email P01 or call [phone].")
    assert "P01" in plain and "[phone]" in plain
    selections = p01_el.findall(f"{QDA_NS}PlainTextSelection")
    assert selections
    for sel in selections:
        start = int(sel.attrib["startPosition"])
        end = int(sel.attrib["endPosition"])
        assert 0 <= start < end <= len(plain)
        assert plain[start:end]
    assert plain[ext_refs[ext_ref["id"]]["start_x"]:
                 ext_refs[ext_ref["id"]]["start_x"] +
                 ext_refs[ext_ref["id"]]["length_x"]] == "P01"
    code_el = root.find(f".//{QDA_NS}Code")
    assert code_el is not None and "Helen" not in code_el.attrib["name"]

    # The masked archive re-imports cleanly with valid spans and no source PII.
    dst = Project.create(tmp_path / "masked-import.qlx", "Imported masked")
    try:
        counts = qdpx.import_qdpx(dst, archive)
        assert counts["sources"] == 2
        assert counts["coding_references"] == 4
        assert counts["notes"] == 1
        imported = {s["name"]: s for s in sources.list_sources(dst)}
        assert "P01" in imported
        assert all("Helen" not in name for name in imported)
        p01_id = imported["P01"]["item_id"]
        text_out = sources.get_text(dst, p01_id)
        assert text_out.startswith("P01 said: email P01 or call [phone].")
        refs = coding.references_for_source(dst, p01_id)
        assert len(refs) == 3
        for ref in refs:
            assert 0 <= ref["start_x"] <= ref["start_x"] + ref["length_x"] \
                <= len(text_out)
            assert coding.coded_text(dst, ref)
        assert any(r["start_y"] == 0 for r in refs)
        imported_memo = memos.list_memos(dst)[0]
        assert "Helen" not in imported_memo["name"]
        assert "Helen" not in sources.get_text(dst, imported_memo["id"])
        assert dst.self_check()["ok"] is True
        assert audit.verify_chain(dst)["ok"] is True
    finally:
        dst.close()

    bad = _run_cli(path, "export-qdpx", tmp_path / "bad.qdpx",
                   "--redaction", "secret")
    _assert_friendly(bad)
    assert "redaction" in bad.output
    assert not (tmp_path / "bad.qdpx").exists()


def test_qdpx_consented_export_filters_sources_and_omits_cases_via_http(tmp_path):
    path = tmp_path / "qdpx-consented.qlx"
    p = Project.create(path, "Consent Study")
    try:
        allowed = sources.add_text(p, "Allowed Alpha", "alpha allowed quote")
        second = sources.add_text(p, "Allowed Delta", "delta allowed")
        hidden = sources.add_text(p, "Hidden Beta", "BETA-SECRET-QUOTE")
        expired = sources.add_text(p, "Expired Gamma", "GAMMA-EXPIRED-QUOTE")
        analysis_only = sources.add_text(p, "Analysis Only",
                                         "ANALYSIS-ONLY-QUOTE")
        code = coding.create_code(p, "SharedCode")
        coding.code_span(p, code["id"], allowed["item_id"], 0, 5)
        coding.code_span(p, code["id"], hidden["item_id"], 0, 4)
        coding.code_span(p, code["id"], expired["item_id"], 0, 5)
        coding.code_span(p, code["id"], analysis_only["item_id"], 0, 8)
        ext_ref = coding.code_span(p, code["id"], allowed["item_id"], 6, 7,
                                   start_y=0)  # "allowed"
        memo_ok = memos.create(p, "Allowed memo", "ALPHA-MEMO-TEXT")
        memo_mixed = memos.create(p, "Mixed memo", "MIXED-MEMO-SECRET")
        memo_loose = memos.create(p, "Loose memo", "LOOSE-MEMO-SECRET")
        relations.link_memo(p, memo_ok["item_id"], allowed["item_id"])
        relations.link_memo(p, memo_mixed["item_id"], allowed["item_id"])
        relations.link_memo(p, memo_mixed["item_id"], hidden["item_id"])
        relations.create_relationship(
            p, allowed["item_id"], second["item_id"], name="ok")
        relations.create_relationship(
            p, allowed["item_id"], hidden["item_id"], name="bad")
        sets.create_static(p, "MixedSet", members=[
            allowed["item_id"], hidden["item_id"], code["id"]])
        cls = cases.create_classification(p, "Person", kind="case")
        attr = cases.create_attribute(p, cls["id"], "Name", data_type="text")
        case = cases.create_case(p, "Hidden Person Case")
        cases.set_value(p, attr["id"], case["id"], "BETA-SECRET-QUOTE")
        privacy.create_consent(
            p, participant_code="P01",
            purposes=["analysis", "quotation", "sharing"],
            source_ids=[allowed["item_id"], second["item_id"]])
        privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"],
            source_ids=[analysis_only["item_id"]])
        privacy.create_consent(
            p, participant_code="P03", purposes=["analysis", "sharing"],
            expires_at="2020-01-01T00:00:00Z",
            source_ids=[expired["item_id"]])
    finally:
        p.close()

    client = TestClient(create_app(path))
    try:
        loss = client.get("/api/v1/qdpx/loss-report")
        assert loss.status_code == 200, loss.text
        loss_body = loss.json()
        assert loss_body["format"].startswith("QDPX")
        assert loss_body["privacy_revision"] == 0
        assert loss_body["total_count"] == sum(
            i["count"] for i in loss_body["items"])
        assert any(i["entity"] == "annotations" or
                   i["entity"] == "event_log"
                   for i in loss_body["items"])

        r = client.post("/api/v1/qdpx/export", json={"redaction": "consented"})
        assert r.status_code == 200, r.text
        exported_bytes = r.content
        assert r.headers["content-type"].startswith("application/zip")
        assert r.headers["x-qdpx-redaction"] == "consented"
        assert "Consent" not in r.headers["content-disposition"]
        assert "qualix-export.qdpx" in r.headers["content-disposition"]

        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            names = zf.namelist()
            qde_bytes = zf.read("project.qde")
            ext = json.loads(zf.read("qualix-extension.json"))
        assert not any(n.startswith("Sources/files/") for n in names)
        qde = qde_bytes.decode("utf-8")
        for secret in (
                "Hidden Beta", "BETA-SECRET-QUOTE", "Expired Gamma",
                "GAMMA-EXPIRED-QUOTE", "Analysis Only",
                "ANALYSIS-ONLY-QUOTE", "Mixed memo", "MIXED-MEMO-SECRET",
                "Loose memo", "LOOSE-MEMO-SECRET", "Hidden Person Case"):
            assert secret not in qde, secret
        root = ET.fromstring(qde_bytes)
        src_names = {el.attrib["name"] for el in root.findall(
            f".//{QDA_NS}TextSource")}
        assert src_names == {"Allowed Alpha", "Allowed Delta"}
        note_names = {el.attrib["name"] for el in root.findall(
            f".//{QDA_NS}Note")}
        assert note_names == {"Allowed memo"}
        assert root.find(f".//{QDA_NS}Cases") is None
        assert root.find(f".//{QDA_NS}Variables") is None
        pairs = {(l.attrib["originGUID"], l.attrib["targetGUID"]) for l in
                 root.findall(f".//{QDA_NS}Link")}
        assert (allowed["item_id"], second["item_id"]) in pairs
        assert all(hidden["item_id"] not in pair for pair in pairs)
        set_members = {m.attrib["targetGUID"] for m in
                       root.findall(f".//{QDA_NS}Set/*")}
        assert hidden["item_id"] not in set_members
        assert allowed["item_id"] in set_members
        assert ext["redaction"] == "consented"
        assert ext["files"] == []
        ext_ref_rows = {x["id"]: x for x in ext["references"]}
        assert ext_ref["id"] in ext_ref_rows
        assert ext_ref_rows[ext_ref["id"]]["source_id"] == allowed["item_id"]
        assert {x["source_id"] for x in ext["references"]} <= {
            allowed["item_id"], second["item_id"]}

        r = client.post("/api/v1/qdpx/export", json={"redaction": "bogus"})
        assert r.status_code == 400, r.text
    finally:
        client.close()

    # Round-trip: the consented archive contains only shareable sources.
    archive = tmp_path / "consented.qdpx"
    archive.write_bytes(exported_bytes)
    dst = Project.create(tmp_path / "consented-import.qlx",
                         "Imported consented")
    try:
        counts = qdpx.import_qdpx(dst, archive)
        imported = {s["name"]: s for s in sources.list_sources(dst)}
        assert set(imported) == {"Allowed Alpha", "Allowed Delta"}
        allowed_id = imported["Allowed Alpha"]["item_id"]
        assert sorted(coding.coded_text(dst, r) for r in
                      coding.references_for_source(dst, allowed_id)) == [
            "allowed", "alpha"]
        memos_imported = {m["name"]: m for m in memos.list_memos(dst)}
        assert set(memos_imported) == {"Allowed memo"}
        assert counts["cases"] == 0 and counts["variables"] == 0
        assert dst.self_check()["ok"] is True
        assert audit.verify_chain(dst)["ok"] is True
    finally:
        dst.close()


def test_cli_qdpx_export_import_merge_guards_and_clean_failures(tmp_path):
    path = tmp_path / "cli-qdpx.qlx"
    p = Project.create(path, "CLI QDPX Study")
    try:
        src1 = sources.add_text(p, "Interview", "alpha beta gamma delta")
        src2 = sources.add_text(p, "Field note", "delta epsilon")
        folder = items.create(p, type="folder", name="Themes")
        code = coding.create_code(p, "Theme", parent_id=folder["id"])
        coding.code_span(p, code["id"], src1["item_id"], 0, 5)
        coding.code_span(p, code["id"], src1["item_id"], 6, 4)
        coding.code_span(p, code["id"], src2["item_id"], 0, 5)
        case = cases.create_case(p, "Participant A")
        cls = cases.create_classification(p, "Person", kind="case")
        age = cases.create_attribute(p, cls["id"], "Age", data_type="number")
        cases.set_value(p, age["id"], case["id"], 42)
        memo = memos.create(p, "Note", "memo text")
        sets.create_static(p, "Coded", members=[src1["item_id"], code["id"]])
        relations.create_relationship(
            p, src1["item_id"], src2["item_id"], name="follows")
        annotations.create(p, src1["item_id"], "review note",
                           start_x=0, length_x=5)
        reports.save_report(p, "R1", "# report",
                            config={"blocks": ["summary"]})
    finally:
        p.close()

    archive = tmp_path / "cli.qdpx"
    loss_path = tmp_path / "cli-loss.json"
    payload = _cli_json(path, "export-qdpx", archive,
                        "--loss-report", loss_path)
    assert Path(payload["written"]) == archive
    assert payload["redaction"] == "none"
    assert archive.is_file() and loss_path.is_file()
    lost = {x["entity"]: x["count"]
            for x in payload["loss_report"]["items"]}
    assert lost["annotations"] == 1
    assert lost["reports"] == 1
    assert lost["codebook.folders_as_categories"] == 1
    assert lost["event_log"] >= 1
    loss_file = json.loads(loss_path.read_text(encoding="utf-8"))
    assert loss_file["total_count"] == payload["loss_report"]["total_count"]
    with zipfile.ZipFile(archive) as zf:
        assert "qualix-loss-report.json" in zf.namelist()
        assert "CLI QDPX Study" in zf.read("project.qde").decode("utf-8")
        ext = json.loads(zf.read("qualix-extension.json"))
    assert any(meta["kind"] == "folder"
               for meta in ext["code_metadata"].values())

    bad_redaction = _run_cli(path, "export-qdpx",
                             tmp_path / "bad-redaction.qdpx",
                             "--redaction", "secret")
    _assert_friendly(bad_redaction)
    assert "redaction" in bad_redaction.output
    assert not (tmp_path / "bad-redaction.qdpx").exists()

    # Fresh import creates the project and carries the full model.
    dst = tmp_path / "cli-imported.qlx"
    first = _cli_json(dst, "import-qdpx", archive)
    assert dst.is_file()
    assert first["codes"] == 1 and first.get("folders") == 1
    assert first["sources"] == 2
    assert first["coding_references"] == 3
    assert first["cases"] == 1 and first["variables"] == 1
    assert first["sets"] == 1 and first["links"] == 1
    assert first["notes"] == 1
    assert first["losses"] == []
    assert _cli_json(dst, "audit-verify")["ok"] is True
    assert _cli_json(dst, "check")["ok"] is True
    assert _cli_json(dst, "info")["summary"]["counts"]["sources"] == 2

    counts_before = _cli_json(dst, "info")["summary"]["counts"]

    # Non-empty target requires --merge, even via the CLI.
    refused = _run_cli(dst, "import-qdpx", archive)
    _assert_friendly(refused)
    assert "not empty" in refused.output
    assert _cli_json(dst, "info")["summary"]["counts"] == counts_before

    merged_skip = _cli_json(dst, "import-qdpx", archive, "--merge",
                            "--duplicates", "skip")
    assert merged_skip["codes"] == 0
    assert merged_skip["sources"] == 0
    assert merged_skip["coding_references"] == 0
    assert merged_skip["skipped"]["sources"] == 2
    # Folders travel as codebook nodes, so both the folder and the code count.
    assert merged_skip["skipped"]["codes"] == 2
    assert _cli_json(dst, "info")["summary"]["counts"] == counts_before

    merged_rename = _cli_json(dst, "import-qdpx", archive, "--merge",
                              "--duplicates", "rename")
    assert merged_rename["codes"] == 1
    assert merged_rename["sources"] == 2
    assert merged_rename["cases"] == 1
    assert merged_rename["notes"] == 1
    assert merged_rename["sets"] == 1
    assert merged_rename["links"] == 1
    p = Project.open(dst, readonly=True)
    try:
        source_names = sorted(s["name"] for s in sources.list_sources(p))
        assert source_names == [
            "Field note", "Field note (imported 2)",
            "Interview", "Interview (imported 2)"]
        folder_names = sorted(r["name"] for r in p.query(
            "SELECT name FROM items WHERE type = 'folder'"))
        assert folder_names == ["Themes", "Themes (imported 2)"]
        assert sorted(c["name"] for c in
                      items.list_by_type(p, "case")) == [
            "Participant A", "Participant A (imported 2)"]
        assert sorted(m["name"] for m in memos.list_memos(p)) == [
            "Note", "Note (imported 2)"]
        assert sorted(r["name"] for r in p.query(
            "SELECT i.name FROM sets s JOIN items i ON i.id = s.item_id")) == [
            "Coded", "Coded (imported 2)"]
        assert len(relations.list_relationships(p)) == 2
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 6
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()

    bad_dup = _run_cli(dst, "import-qdpx", archive, "--merge",
                       "--duplicates", "replace")
    _assert_friendly(bad_dup)
    assert "duplicate_policy" in bad_dup.output

    # Corrupt archives fail cleanly and leave no orphan project or sidecars.
    corrupt = tmp_path / "corrupt.qdpx"
    corrupt.write_bytes(b"not a zip archive")
    orphan = tmp_path / "orphan-cli.qlx"
    bad_import = _run_cli(orphan, "import-qdpx", corrupt)
    _assert_friendly(bad_import)
    assert "not a valid QDPX archive" in bad_import.output
    assert not orphan.exists()
    assert not Path(str(orphan) + "-wal").exists()
    assert not Path(str(orphan) + "-shm").exists()
