"""Export & Report Pack: XLSX/DOCX/HTML/MD/CSV/TSV/JSON/GraphML + API/CLI."""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import sqlite3
import zipfile
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from qualix.cli import app as cli_app
from qualix.db import Project
from qualix.services import (
    ai, annotations, cases, coding, exports, framework, matrices, memos,
    queries, relations, reports, sources, visualization,
)
from qualix.web.app import create_app


TEXT_A = (
    "Résumé 研究 😀\r\n"
    'He said =HYPERLINK("http://evil.example") while fishing.\r\n'
    "Second line."
)
FORMULA_QUOTE = '=HYPERLINK("http://evil.example")'
CRLF_QUOTE = "😀\r\nHe said"
MEMO_TEXT = "Memo note 研究 😀\r\nsecond line"


def _seed(path: Path) -> dict:
    p = Project.create(path, "Export Study", description="Study 描述 😀")
    case = cases.create_case(p, "Participant 1")
    src_a = sources.add_text(p, "Interview 研究 😀", TEXT_A,
                             parent_id=case["id"])
    src_b = sources.add_text(p, "Second Source", "Beta source =SUM(A1)")
    from qualix.services import items as items_svc
    folder = items_svc.create(p, type="folder", name="Codebook")
    code1 = coding.create_code(p, "Fishing", parent_id=folder["id"])
    code2 = coding.create_code(p, "River 研究")
    i_formula = TEXT_A.index(FORMULA_QUOTE)
    coding.code_span(p, code1["id"], src_a["item_id"], i_formula,
                     len(FORMULA_QUOTE))
    i_crlf = TEXT_A.index(CRLF_QUOTE)
    coding.code_span(p, code2["id"], src_a["item_id"], i_crlf, len(CRLF_QUOTE))
    # Manual ref on second source for excluded-source tests.
    i_beta = "Beta source =SUM(A1)".index("Beta")
    coding.code_span(p, code2["id"], src_b["item_id"], i_beta, 4)

    # AI suggestion: one confirmed (formal ref, flagged), one left suggested.
    run = ai.run_fake_suggestions(p, src_a["item_id"], suggestions=[
        {"code_id": code1["id"], "quote": "fishing"},
        {"code_id": code2["id"], "quote": "Second"},
    ])
    confirmed = ai.confirm_suggestion(p, run["suggestions"][0]["id"],
                                      note="ok 确认")
    memo = memos.create(p, "Memo 1", MEMO_TEXT)
    annotation = annotations.create(p, src_a["item_id"], "Reviewer note",
                                    start_x=0, length_x=5)

    cls = cases.create_classification(p, "Demographics")
    attr_text = cases.create_attribute(p, cls["id"], "Age Group")
    attr_num = cases.create_attribute(p, cls["id"], "Score",
                                      data_type="number")
    cases.assign(p, cls["id"], case["id"])
    cases.set_value(p, attr_text["id"], case["id"], "40-49")
    cases.set_value(p, attr_num["id"], case["id"], 7)

    fw = framework.create(p, "FW 1", row_ids=[src_a["item_id"]],
                          column_ids=[code1["id"]])
    framework.set_summary(p, fw["item_id"], src_a["item_id"], code1["id"],
                          "Summary 摘要 😀\r\nline2")
    matrix = matrices.save(
        p, "Matrix 1",
        config={"rows": [{"kind": "code", "id": code1["id"]}],
                "columns": [{"kind": "code", "id": code2["id"]}],
                "count": "references"},
        data={"cells": [[2]]},
    )
    report = reports.save_report(
        p, "Custom Report", "# custom",
        config={"blocks": ["summary", "codebook"]},
    )
    p.close()
    return {
        "path": path, "case": case, "src_a": src_a, "src_b": src_b,
        "code1": code1, "code2": code2, "run": run,
        "ref_ai": confirmed["reference"]["id"], "memo": memo,
        "annotation": annotation,
        "attr_text": attr_text, "attr_num": attr_num,
        "framework": fw, "matrix": matrix, "report": report,
    }


@pytest.fixture()
def seeded(tmp_path):
    return _seed(tmp_path / "exports.qlx")


def _read_xlsx(payload: bytes) -> dict[str, list[list[object]]]:
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    rel_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    pkg_ns = {"p": "http://schemas.openxmlformats.org/package/2006/relationships"}
    with zipfile.ZipFile(io.BytesIO(payload)) as zf:
        for name in zf.namelist():
            if name.endswith(".xml") or name.endswith(".rels"):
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
        out = {}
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
                        text = "".join(t.text or "" for t in cell.findall(".//m:t", ns))
                        values.append(text)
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


def _read_docx(payload: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(payload)) as zf:
        for name in zf.namelist():
            ET.fromstring(zf.read(name))
        root = ET.fromstring(zf.read("word/document.xml"))
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    return "\n".join(t.text or "" for t in root.findall(".//w:t", ns))


class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data):
        self.parts.append(data)


def test_export_formats_content_and_consistency(seeded, tmp_path):
    path = seeded["path"]
    p = Project.open(path, readonly=True)
    try:
        result_xlsx = exports.build_export(p, "xlsx")
        assert result_xlsx.media_type.endswith("spreadsheetml.sheet")
        assert result_xlsx.filename.endswith(".xlsx")
        wb = _read_xlsx(result_xlsx.data)
        assert list(wb) == [
            "Summary", "Codebook", "Extracts", "Code x Document",
            "Memos", "Cases & Attributes", "AI Use Statement",
        ]
        # Extracts = all formal refs only (manual + AI-confirmed); no suggested.
        extract_headers = wb["Extracts"][0]
        assert extract_headers == [
            "Reference ID", "Source Type", "Source", "Source Path", "Case",
            "Code", "Code Path", "Ref Type", "Region ID", "Start", "Length",
            "Start Y", "Length Y", "Start Z", "Coder", "AI-Assisted",
            "Quote", "AI Confirmation Source", "AI Confirmed By",
        ]
        extract_rows = [dict(zip(extract_headers, row))
                        for row in wb["Extracts"][1:]]
        assert len(extract_rows) == 4
        assert len(extract_rows) == p.scalar(
            "SELECT COUNT(*) FROM coding_references")
        assert not any(row["Quote"] == "Second" for row in extract_rows)
        assert {row["Reference ID"] for row in extract_rows} == {
            r["id"] for r in p.query("SELECT id FROM coding_references")}
        ai_rows = [r for r in extract_rows if r["AI-Assisted"] == "true"]
        assert len(ai_rows) == 1
        assert ai_rows[0]["Quote"] == "fishing"
        assert ai_rows[0]["Ref Type"] == "coding"
        assert ai_rows[0]["Start"] == TEXT_A.index("fishing")
        # Formula injection neutralized in spreadsheet cells.
        formula_rows = [r for r in extract_rows
                        if FORMULA_QUOTE in str(r["Quote"])]
        assert formula_rows and str(formula_rows[0]["Quote"]).startswith("'=")
        # CRLF/emoji/CJK survive OOXML parse.
        crlf_rows = [r for r in extract_rows if r["Quote"] == CRLF_QUOTE]
        assert crlf_rows and "\r\n" in crlf_rows[0]["Quote"]
        # Case attached via source parent.
        assert any(r["Case"] == "Participant 1" for r in extract_rows)

        # Codebook counts match filtered refs; Code x Document matches query.
        code_rows = wb["Codebook"][1:]
        assert len(code_rows) == 2
        q = queries.matrix_coding(
            p,
            [{"kind": "code", "id": seeded["code1"]["id"]},
             {"kind": "code", "id": seeded["code2"]["id"]}],
            [{"kind": "items", "ids": [seeded["src_a"]["item_id"]]},
             {"kind": "items", "ids": [seeded["src_b"]["item_id"]]}],
            count="references",
        )
        doc_rows = wb["Code x Document"]
        assert doc_rows[0][0] == "Code"
        assert [row[1:] for row in doc_rows[1:]] == q["cells"]

        # Cases & Attributes rows preserve values.
        case_text = json.dumps(wb["Cases & Attributes"], ensure_ascii=False)
        assert "Participant 1" in case_text and "40-49" in case_text
        assert "7" in case_text and "Age Group" in case_text
        # Memos preserve CRLF/CJK/emoji.
        memo_text = " ".join(str(c) for r in wb["Memos"][1:] for c in r)
        assert "Memo note 研究 😀" in memo_text and "\r\n" in memo_text
        # AI statement sheet reflects confirmed/suggested state.
        ai_text = json.dumps(wb["AI Use Statement"], ensure_ascii=False)
        assert "Confirmed" in ai_text and "1" in ai_text

        docx = exports.build_export(p, "docx")
        assert docx.media_type.endswith("wordprocessingml.document")
        doc_text = _read_docx(docx.data)
        for expected in (
            "Export Study", "Codebook", "Extracts", "Code x Document",
            "Memo note 研究 😀", "Summary 摘要 😀", "Participant 1",
            "AI Use Statement", "fishing", FORMULA_QUOTE, "Interview 研究 😀",
        ):
            assert expected in doc_text, expected
        assert "\r\n" in doc_text

        html = exports.build_export(p, "html").data.decode("utf-8")
        parser = _HTMLText()
        parser.feed(html)
        html_text = "".join(parser.parts)
        assert "<!doctype html>" in html.lower()
        assert "Memo note 研究 😀" in html_text
        assert "Summary 摘要 😀" in html_text
        assert '<script' not in html.lower()
        assert "<script>" not in html_text.lower()

        md = exports.build_export(p, "md").data.decode("utf-8")
        assert "# Export Study" in md and "## Codebook" in md
        assert "Memo note 研究 😀" in md and "Summary 摘要 😀" in md
        assert "fishing" in md and "研究" in md
        md_lines = md.splitlines()
        start = md_lines.index("## Extracts")
        end = next(i for i in range(start + 1, len(md_lines))
                   if md_lines[i].startswith("## "))
        table = [line for line in md_lines[start + 1:end] if line.strip()]
        assert all(line.startswith("|") for line in table)
        assert len(table) == 6  # header + separator + 4 extracts
        assert CRLF_QUOTE.replace("\r\n", "<br>") in md

        csv_bytes = exports.build_export(p, "csv").data
        decoded = csv_bytes.decode("utf-8")
        assert "=HYPERLINK" in decoded and "'=HYPERLINK" in decoded
        rows = list(csv.reader(io.StringIO(decoded)))
        assert rows[0] == extract_headers
        assert len(rows) - 1 == 4
        assert any(r[16] == CRLF_QUOTE for r in rows[1:])
        assert any(r[15] == "true" for r in rows[1:])
        tsv = exports.build_export(p, "tsv").data.decode("utf-8")
        assert "\t" in tsv.splitlines()[0]
        assert len(list(csv.reader(io.StringIO(tsv), delimiter="\t"))) == 5

        bundle = json.loads(exports.build_export(p, "json").data)
        assert bundle["title"] == "Export Study"
        assert "explicit_blocks" not in bundle["config"]
        assert all("title" not in b for b in bundle["config"]["blocks"])
        assert "null" not in json.dumps(bundle["config"])
        assert bundle["config"]["excluded_source_ids"] == []
        assert "dataset" not in bundle["config"]
        roundtrip = json.loads(exports.build_export(
            p, "json", config=bundle["config"]).data)
        assert len(roundtrip["extracts"]) == len(bundle["extracts"]) == 4
        assert "true" in html.lower()
        assert ">True<" not in html
        assert len(bundle["extracts"]) == 4
        assert any(e["ai_assisted"] is True and e["quote"] == "fishing"
                   for e in bundle["extracts"])
        assert not any(e["quote"] == "Second" for e in bundle["extracts"])
        assert bundle["extracts"][0]["quote"] == FORMULA_QUOTE or any(
            e["quote"] == FORMULA_QUOTE for e in bundle["extracts"])
        assert any(e["quote"] == CRLF_QUOTE for e in bundle["extracts"])
        assert bundle["codebook"][0]["path"].startswith("Codebook")
        assert any(c["case_name"] == "Participant 1" for c in bundle["cases"])
        assert any(m["text"] == MEMO_TEXT for m in bundle["memos"])
        assert bundle["frameworks"][0]["cells"][0][0].startswith("Summary 摘要")

        graph = exports.build_export(p, "graphml").data
        root = ET.fromstring(graph)
        ns = {"g": "http://graphml.graphdrawing.org/xmlns"}
        assert root.tag.endswith("graphml")
        graph_nodes = root.findall(".//g:node", ns)
        graph_edges = root.findall(".//g:edge", ns)
        co = visualization.cooccurrence_graph(p)
        assert len(graph_nodes) >= len(co["nodes"])
        assert len(graph_edges) == len(co["edges"])

        # Export is read-only and deterministic.
        before = p.info()["modified_at"]
        again = exports.build_export(p, "xlsx").data
        assert again == result_xlsx.data
        assert exports.build_export(p, "json").data == \
            exports.build_export(p, "json").data
        assert p.info()["modified_at"] == before
    finally:
        p.close()


def test_export_blocks_exclusions_scope_and_saved_report(seeded):
    p = Project.open(seeded["path"], readonly=True)
    try:
        report_id = seeded["report"]["item_id"]
        md = exports.build_export(p, "md", report_id=report_id).data.decode()
        assert "## Project Summary" in md and "## Codebook" in md
        assert "## Extracts" not in md and "## Memos" not in md
        assert exports.build_export(p, "md", report_id=report_id).data == \
            exports.build_export(p, "md", report_id=report_id).data
        wb = _read_xlsx(exports.build_export(p, "xlsx", report_id=report_id).data)
        assert list(wb) == ["Summary", "Codebook"]
        bundle = json.loads(exports.build_export(p, "json", report_id=report_id).data)
        assert bundle["blocks"] == ["summary", "codebook"]
        assert "extracts" not in bundle and "memos" not in bundle
        html = exports.build_export(p, "html", report_id=report_id).data.decode()
        assert "<h2>Codebook</h2>" in html and "<h2>Extracts</h2>" not in html

        # Block titles and ordering are honored.
        md2 = exports.build_export(p, "md", config={
            "blocks": [
                {"type": "extracts", "title": "Quotes 摘录"},
                {"type": "summary", "title": "概览"},
            ]}).data.decode()
        assert md2.index("## Quotes 摘录") < md2.index("## 概览")
        assert "## Codebook" not in md2

        # Excluded sources disappear from extracts and matrix columns.
        excluded = exports.build_export(p, "json", config={
            "excluded_source_ids": [seeded["src_a"]["item_id"]]})
        data = json.loads(excluded.data)
        assert len(data["extracts"]) == 1
        assert data["extracts"][0]["quote"] == "Beta"
        assert [c["id"] for c in data["code_by_document"]["columns"]] == [
            seeded["src_b"]["item_id"]]
        assert data["summary"]["counts"]["sources"] == 1
        assert data["summary"]["counts"]["sources_coded"] == 1
        assert data["summary"]["counts"]["coding_references"] == 1
        summary_codes = {c["id"]: c for c in data["summary"]["codes"]}
        assert summary_codes[seeded["code1"]["id"]]["references"] == 0
        assert summary_codes[seeded["code2"]["id"]]["references"] == 1
        assert data["summary"]["counts"]["cases"] == 0
        assert data["summary"]["counts"]["memos"] == 0
        assert data["summary"]["counts"]["annotations"] == 0
        assert data["memos"] == []
        assert data["cases"] == []
        assert data["frameworks"][0]["row_labels"] == []
        assert data["ai_statement"]["runs"] == 0
        assert data["ai_statement"]["suggestions"]["suggested"] == 0
        assert data["ai_statement"]["suggestions"]["confirmed"] == 0
        # Project-level items can be explicitly retained while extracts stay scoped.
        kept = json.loads(exports.build_export(p, "json", config={
            "excluded_source_ids": [seeded["src_a"]["item_id"]],
            "include_project_level": True}).data)
        assert len(kept["extracts"]) == 1
        assert any(c["case_name"] == "Participant 1" for c in kept["cases"])
        assert len(kept["memos"]) == 1
        # Annotation counts stay scoped to visible sources even when
        # project-level cases/memos are retained (hidden annotations never leak).
        assert kept["summary"]["counts"]["annotations"] == 0

        # Scope to just the second source via its item id.
        scoped = json.loads(exports.build_export(p, "json", config={
            "scope_ids": [seeded["src_b"]["item_id"]]}).data)
        assert len(scoped["extracts"]) == 1
        assert scoped["extracts"][0]["quote"] == "Beta"
        assert scoped["summary"]["counts"]["coding_references"] == 1
        assert scoped["memos"] == []

        # Custom CSV/TSV still extract only; blocks config accepts aliases.
        aliases = json.loads(exports.build_export(p, "json", config={
            "blocks": ["quotes", "use_statement"]}).data)
        assert aliases["blocks"] == ["extracts", "ai_statement"]
        assert "codebook" not in aliases
        # Unsafe report config / unknown blocks / bad format fail loudly.
        for bad_config in (
            {"blocks": ["nope"]},
            {"blocks": "summary"},
            {"blocks": []},
            {"unknown": 1},
            {"excluded_source_ids": "x"},
            {"redaction": 5},
            {"redaction": "bogus"},
            {"title": None},
            {"scope_ids": None},
            {"dataset": "nope"},
            {"include_project_level": "yes"},
            {"template": 5},
            {"template": "project_summary"},
            {"blocks": [{"type": "summary", "title": 3}]},
            {"blocks": [{"type": "summary", "title": None}]},
            {"blocks": [{"type": "summary", "title": "  "}]},
            {"blocks": [{"type": "summary", "extra": 1}]},
        ):
            with pytest.raises(ValueError):
                exports.build_export(p, "md", config=bad_config)
        with pytest.raises(ValueError):
            exports.build_export(p, "exe")
        with pytest.raises(KeyError):
            exports.build_export(p, "md", report_id="missing-report")

        # Capability validation: unsupported explicit blocks fail loudly.
        with pytest.raises(ValueError, match="XLSX export does not support"):
            exports.build_export(p, "xlsx", config={
                "blocks": ["summary", "frameworks"]})
        with pytest.raises(ValueError, match="supports only the extracts block"):
            exports.build_export(p, "csv", config={"blocks": ["summary"]})
        with pytest.raises(ValueError, match="GraphML export"):
            exports.build_export(p, "graphml", config={"blocks": ["summary"]})
        with pytest.raises(ValueError, match="only the relationships block"):
            exports.build_export(p, "graphml", config={
                "blocks": ["relationships", "summary"]})
        with pytest.raises(ValueError, match="cannot combine"):
            exports.build_export(p, "csv", config={
                "blocks": ["extracts"], "dataset": "codebook"})
        with pytest.raises(ValueError, match="only supported for CSV/TSV"):
            exports.build_export(p, "md", config={"dataset": "codebook"})
        with pytest.raises(ValueError, match="only supported for CSV/TSV"):
            exports.build_export(p, "xlsx", config={"dataset": "codebook"})

        # XLSX honors custom sheet titles and ordering; duplicate names dedupe.
        wb = _read_xlsx(exports.build_export(p, "xlsx", config={
            "blocks": [
                {"type": "extracts", "title": "Quotes 2026"},
                {"type": "summary", "title": "Overview"},
            ]}).data)
        assert list(wb) == ["Quotes 2026", "Overview"]
        wb = _read_xlsx(exports.build_export(p, "xlsx", config={
            "blocks": [
                {"type": "summary", "title": "Same"},
                {"type": "codebook", "title": "Same"},
            ]}).data)
        assert list(wb) == ["Same", "Same_2"]
        assert exports._xlsx_sheet_name("History", "Summary") == "History_"
        assert exports._xlsx_sheet_name("a" * 30 + "'b", "Summary") == "a" * 30
        trailing_apostrophe = _read_xlsx(exports.build_export(p, "xlsx", config={
            "blocks": [{"type": "summary", "title": "a" * 30 + "'b"}]}).data)
        assert list(trailing_apostrophe) == ["a" * 30]

        # CSV dataset mode exports codebook instead of extracts.
        code_csv = exports.build_export(
            p, "csv", config={"dataset": "codebook"}).data.decode("utf-8")
        code_rows = list(csv.reader(io.StringIO(code_csv)))
        assert code_rows[0] == exports._codebook_headers()
        assert len(code_rows) == 3
    finally:
        p.close()


def test_export_api_and_openapi(tmp_path):
    seeded = _seed(tmp_path / "api-export.qlx")
    path = seeded["path"]
    client = TestClient(create_app(path))
    formats = client.get("/api/v1/exports/formats").json()["formats"]
    assert {f["format"] for f in formats} >= {
        "xlsx", "docx", "html", "md", "csv", "tsv", "json", "graphml"}

    r = client.post("/api/v1/exports", json={"format": "xlsx"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert 'filename="Export_Study.xlsx"' in r.headers["content-disposition"]
    assert list(_read_xlsx(r.content))[:2] == ["Summary", "Codebook"]
    assert r.headers["cache-control"] == "no-store"

    r = client.post("/api/v1/exports", json={
        "format": "md", "report_id": seeded["report"]["item_id"]})
    assert r.status_code == 200 and b"## Codebook" in r.content
    assert b"## Extracts" not in r.content

    r = client.post("/api/v1/exports", json={
        "format": "csv", "config": {"excluded_source_ids": [
            seeded["src_a"]["item_id"]]}})
    assert r.status_code == 200
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8"))))
    assert len(rows) == 2 and rows[1][16] == "Beta"

    # Read-only export does not mutate project metadata.
    p = Project.open(path, readonly=True)
    modified = p.info()["modified_at"]
    p.close()
    assert client.post("/api/v1/exports", json={"format": "json"}).status_code == 200
    p = Project.open(path, readonly=True)
    try:
        assert p.info()["modified_at"] == modified
        assert p.self_check()["ok"] is True
    finally:
        p.close()

    for body, status in (
        ({"format": "exe"}, 400),
        ({"format": "md", "unknown": 1}, 400),
        ({"format": "md", "config": None}, 400),
        ({"format": "md", "config": {"blocks": ["bad"]}}, 400),
        ({"format": "md", "report_id": "missing"}, 404),
        ({}, 400),
    ):
        r = client.post("/api/v1/exports", json=body)
        assert r.status_code == status, (body, r.status_code, r.text)
    r = client.post("/api/v1/exports", content="{", headers={
        "content-type": "application/json"})
    assert r.status_code == 400
    spec = client.get("/api/v1/openapi.json").json()
    op = spec["paths"]["/api/v1/exports"]["post"]
    assert op["requestBody"]["required"] is True
    schema = op["requestBody"]["content"]["application/json"]["schema"]
    assert schema["required"] == ["format"]
    assert schema["properties"]["format"]["enum"] == sorted(
        exports.FORMAT_ALIASES)


def test_export_cli(tmp_path):
    seeded = _seed(tmp_path / "cli-export.qlx")
    path = seeded["path"]
    out = tmp_path / "out.json"
    runner = CliRunner()
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "export",
        "--format", "json", "--out", str(out),
    ])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["format"] == "json" and Path(payload["written"]).is_file()
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["title"] == "Export Study"

    xlsx = tmp_path / "out.xlsx"
    cfg = json.dumps({"blocks": ["summary", "extracts"]})
    res = runner.invoke(cli_app, [
        "--project", str(path), "export", "--format", "xlsx",
        "--out", str(xlsx), "--config", cfg,
    ])
    assert res.exit_code == 0, res.output
    assert list(_read_xlsx(xlsx.read_bytes())) == ["Summary", "Extracts"]

    res = runner.invoke(cli_app, [
        "--project", str(path), "export", "--format", "md",
        "--out", str(tmp_path / "r.md"), "--report",
        seeded["report"]["item_id"],
    ])
    assert res.exit_code == 0, res.output
    text = (tmp_path / "r.md").read_text(encoding="utf-8")
    assert "## Codebook" in text and "## Extracts" not in text

    res = runner.invoke(cli_app, [
        "--project", str(path), "export", "--format", "bad-format",
        "--out", str(tmp_path / "x"),
    ])
    assert res.exit_code != 0


def test_safe_cell_formula_injection_variants():
    for bad in ("=1+1", "+cmd", "-2+3", "@SUM(A1)", "\tfoo", "\rfoo"):
        assert exports._safe_cell(bad) == "'" + bad
    for safe in ("normal", "1+1", 5, -2, None):
        assert exports._safe_cell(safe) == safe


def test_export_cli_protects_project_and_reports_clean_errors(tmp_path):
    seeded = _seed(tmp_path / "cli-safe.qlx")
    path = seeded["path"]
    runner = CliRunner()
    before = path.read_bytes()

    # CLI must never overwrite the project database (directly or via hardlink).
    res = runner.invoke(cli_app, [
        "--project", str(path), "export", "--format", "json",
        "--out", str(path),
    ])
    assert res.exit_code == 1
    assert "refusing to overwrite project/lock file" in res.output
    assert path.read_bytes() == before

    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "export", "--format", "json",
        "--out", str(path) + "-wal",
    ])
    assert res.exit_code == 1
    payload = json.loads(res.output)
    assert payload["error_type"] == "export"
    assert "refusing to overwrite" in payload["error"]

    link = tmp_path / "hardlink.qlx"
    try:
        os.link(path, link)
    except OSError:
        link = None
    if link is not None:
        try:
            res = runner.invoke(cli_app, [
                "--project", str(path), "export", "--format", "json",
                "--out", str(link),
            ])
            assert res.exit_code == 1, res.output
            assert "refusing to overwrite" in res.output
            assert path.read_bytes() == before
        finally:
            link.unlink(missing_ok=True)

    # Bad format, missing report, invalid config: clean errors, no output file.
    out_bad = tmp_path / "bad.out"
    res = runner.invoke(cli_app, [
        "--project", str(path), "export", "--format", "exe",
        "--out", str(out_bad),
    ])
    assert res.exit_code == 1
    assert "unsupported export format" in res.output
    assert "Traceback" not in res.output
    assert not out_bad.exists()

    out_missing = tmp_path / "missing-report.md"
    res = runner.invoke(cli_app, [
        "--project", str(path), "export", "--format", "md",
        "--out", str(out_missing), "--report", "missing-report",
    ])
    assert res.exit_code == 1
    assert "report not found" in res.output
    assert not out_missing.exists()

    out_cfg = tmp_path / "bad-config.md"
    res = runner.invoke(cli_app, [
        "--project", str(path), "export", "--format", "md",
        "--out", str(out_cfg), "--config", '{"redaction": "bogus"}',
    ])
    assert res.exit_code == 1
    assert "redaction" in res.output
    assert not out_cfg.exists()

    out_json_cfg = tmp_path / "bad-json.md"
    res = runner.invoke(cli_app, [
        "--project", str(path), "export", "--format", "md",
        "--out", str(out_json_cfg), "--config", "{",
    ])
    assert res.exit_code != 0
    assert "invalid --config" in res.output
    assert not out_json_cfg.exists()

    # CSV dataset option maps through config.dataset.
    csv_out = tmp_path / "codes.csv"
    res = runner.invoke(cli_app, [
        "--project", str(path), "export", "--format", "csv",
        "--out", str(csv_out), "--dataset", "codebook",
    ])
    assert res.exit_code == 0, res.output
    meta = json.loads(res.output)
    assert meta["dataset"] == "codebook"
    rows = list(csv.reader(io.StringIO(csv_out.read_text(encoding="utf-8"))))
    assert rows[0] == exports._codebook_headers()


def test_export_readonly_snapshot_and_v2_no_migration(seeded, monkeypatch):
    path = seeded["path"]
    # A raw writer commits after the export snapshot has started; the export
    # must see the original consistent snapshot, and new opens see the insert.
    p = Project.open(path, readonly=True)
    try:
        orig_summary = exports.reports_svc.project_summary_data
        inserted = {"done": False}

        def summary_then_write(project):
            out = orig_summary(project)
            if not inserted["done"]:
                raw = sqlite3.connect(path)
                try:
                    raw.execute(
                        """INSERT INTO coding_references
                           (id, code_id, source_id, ref_type, start_x, length_x,
                            created_at, modified_at)
                           VALUES (?, ?, ?, 'coding', 0, 4, ?, ?)""",
                        ("snapshot-late-ref", seeded["code1"]["id"],
                         seeded["src_b"]["item_id"], "2026-01-01T00:00:00Z",
                         "2026-01-01T00:00:00Z"))
                    raw.commit()
                finally:
                    raw.close()
                inserted["done"] = True
            return out

        monkeypatch.setattr(exports.reports_svc, "project_summary_data",
                            summary_then_write)
        bundle = json.loads(exports.render_export(
            exports.build_export_data(p, format="json"), "json"))
        assert inserted["done"] is True
        assert len(bundle["extracts"]) == 4
        assert bundle["extracts"][0]["reference_id"] != "snapshot-late-ref"
        assert bundle["summary"]["counts"]["coding_references"] == 4
        assert p.info()["modified_at"] == bundle["generated_from_modified_at"]
    finally:
        p.close()
    p = Project.open(path, readonly=True)
    try:
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 5
    finally:
        p.close()

    # Legacy schema project: formats endpoint and exports never migrate/write.
    v2_dir = seeded["path"].parent / "v2"
    v2_dir.mkdir()
    v2_seed = _seed(v2_dir / "legacy.qlx")
    v2_path = v2_seed["path"]
    conn = sqlite3.connect(v2_path)
    try:
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
    finally:
        conn.close()
    before = v2_path.read_bytes()
    client = TestClient(create_app(v2_path))
    assert client.get("/api/v1/exports/formats").status_code == 200
    assert v2_path.read_bytes() == before
    r = client.post("/api/v1/exports", json={"format": "json"})
    assert r.status_code == 409
    assert "needs migration" in r.json()["error"]
    assert v2_path.read_bytes() == before
    assert not list(v2_dir.glob("*.v2.bak"))
    out = v2_dir / "out.json"
    runner = CliRunner()
    res = runner.invoke(cli_app, [
        "--project", str(v2_path), "export", "--format", "json",
        "--out", str(out),
    ])
    assert res.exit_code == 1
    assert "needs migration" in res.output
    assert not out.exists()
    report_out = v2_dir / "report.md"
    qdpx_out = v2_dir / "export.qdpx"
    for args in (
        ["report"],
        ["report", "--out", str(report_out)],
        ["export-qdpx", str(qdpx_out)],
    ):
        res = runner.invoke(cli_app, ["--project", str(v2_path)] + args)
        assert res.exit_code == 1, (args, res.output)
        assert "needs migration" in res.output
    assert not report_out.exists() and not qdpx_out.exists()
    assert v2_path.read_bytes() == before
    assert not list(v2_dir.glob("*.v2.bak"))


def test_export_memo_codings_coordinates_and_region(tmp_path):
    path = tmp_path / "memo-codes.qlx"
    p = Project.create(path, "Memo Coding Study")
    src = sources.add_text(p, "Source A", "Alpha Beta Gamma")
    memo = memos.create(p, "Memo A", "Memo Delta end")
    code1 = coding.create_code(p, "Code One")
    code2 = coding.create_code(p, "Code Two")
    p.execute(
        "INSERT INTO users(id, name, initials, created_at) VALUES (?,?,?,?)",
        ("user-coder", "Coder Alice", "CA", "2026-01-01T00:00:00Z"))
    p.commit()
    r1 = coding.code_span(p, code1["id"], src["item_id"], 6, 4,
                          start_y=2, length_y=2, start_z=1,
                          created_by="user-coder")
    r2 = coding.code_span(p, code2["id"], src["item_id"], 6, 4)
    r3 = coding.code_span(p, code1["id"], memo["item_id"], 5, 5)
    region = sources.add_region(p, src["item_id"], "Beta",
                                start_x=6, length_x=4, start_y=9,
                                length_y=1)
    r4 = coding.code_span(p, code1["id"], src["item_id"], 0, 4,
                          region_id=region["id"])
    p.close()

    p = Project.open(path, readonly=True)
    try:
        data = json.loads(exports.build_export(p, "json").data)
        assert len(data["extracts"]) == 4
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 4
        by_id = {e["reference_id"]: e for e in data["extracts"]}
        assert set(by_id) == {r1["id"], r2["id"], r3["id"], r4["id"]}
        assert by_id[r1["id"]]["start_y"] == 2
        assert by_id[r1["id"]]["length_y"] == 2
        assert by_id[r1["id"]]["start_z"] == 1
        assert by_id[r1["id"]]["coder"] == "Coder Alice"
        assert by_id[r2["id"]]["coder"] == ""
        assert by_id[r2["id"]]["start_x"] == by_id[r1["id"]]["start_x"]
        assert by_id[r2["id"]]["quote"] == "Beta"
        memo_ref = by_id[r3["id"]]
        assert memo_ref["source_type"] == "memo"
        assert memo_ref["case"] == ""
        assert memo_ref["quote"] == "Delta"
        region_ref = by_id[r4["id"]]
        assert region_ref["region_id"] == region["id"]
        assert region_ref["ref_type"] == "coding"
        assert region_ref["quote"] == "Beta"
        codebook = {c["id"]: c for c in data["codebook"]}
        assert codebook[code1["id"]]["references"] == 3
        assert codebook[code1["id"]]["sources"] == 2
        assert codebook[code2["id"]]["references"] == 1
        # Code x Document columns are sources only; memo coding is in Extracts.
        assert [c["id"] for c in data["code_by_document"]["columns"]] == [
            src["item_id"]]
        assert data["code_by_document"]["rows"][0]["cells"] == [2]

        wb = _read_xlsx(exports.build_export(p, "xlsx").data)
        headers = wb["Extracts"][0]
        rows = [dict(zip(headers, row)) for row in wb["Extracts"][1:]]
        memo_row = next(r for r in rows if r["Reference ID"] == r3["id"])
        assert memo_row["Source Type"] == "memo"
        assert memo_row["Quote"] == "Delta"
        coder_row = next(r for r in rows if r["Reference ID"] == r1["id"])
        assert coder_row["Coder"] == "Coder Alice"
        assert len(rows) == 4
    finally:
        p.close()


def test_export_markdown_xml_filename_and_limits(tmp_path):
    path = tmp_path / "xml.qlx"
    p = Project.create(path, "Xml \ufffe Study", description="Desc \uffff")
    text = "Line one \ufffe\r\nLine two \uffff"
    src = sources.add_text(p, "Source", text)
    code = coding.create_code(p, "C")
    start = text.index("one")
    coding.code_span(p, code["id"], src["item_id"], start,
                     text.index("Line two") + 8 - start)
    p.close()

    p = Project.open(path, readonly=True)
    try:
        raw_title = "<script>alert(1)</script> *x* | y"
        xlsx = exports.build_export(
            p, "xlsx", config={"title": raw_title}).data
        wb = _read_xlsx(xlsx)  # parses every XML part and asserts validity
        all_cells = " ".join(
            str(c) for rows in wb.values() for row in rows for c in row)
        assert "<script>alert(1)</script>" in all_cells
        assert "\ufffe" not in all_cells and "\uffff" not in all_cells

        docx = exports.build_export(p, "docx").data
        assert "\ufffe" not in _read_docx(docx)
        assert "\uffff" not in _read_docx(docx)

        md = exports.build_export(
            p, "md", config={"title": raw_title}).data.decode("utf-8")
        assert "<script>alert(1)</script>" not in md
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in md
        assert "\\*x\\*" in md and "\\|" in md
        # Table cells never split onto raw new lines.
        table_lines = [line for line in md.splitlines()
                       if line.startswith("|")]
        assert all(line.count("|") >= 2 for line in table_lines)
        assert "one <br>Line two" in md
        assert "\ufffe" not in md and "\uffff" not in md

        html = exports.build_export(
            p, "html", config={"title": raw_title}).data.decode("utf-8")
        assert "<script>alert(1)</script>" not in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
        assert "\ufffe" not in html and "\uffff" not in html
    finally:
        p.close()

    # File-name safety and value boundary handling.
    assert exports._safe_filename("CON", "md") == "qualix-CON.md"
    assert exports._safe_filename("lpt1.txt", "md") == "qualix-lpt1.txt.md"
    assert exports._safe_filename("...", "md") == "qualix-export.md"
    name = exports._safe_filename('a/b:c*?"<>|\r\n', "docx")
    assert all(ch not in name for ch in '/\\:*?"<>|\r\n')
    assert exports._normalize_cell(float("nan")) == "nan"
    assert exports._normalize_cell(float("inf")) == "inf"
    assert exports._normalize_cell(b"ab") == "[binary 2 bytes]"
    assert exports._normalize_cell(dt.date(2026, 1, 2)) == "2026-01-02"
    assert exports._json_default(b"ab") == {"__bytes_b64__": "YWI="}
    assert exports._json_default(dt.datetime(2026, 1, 2, 3, 4, 5)) == \
        "2026-01-02T03:04:05"
    assert exports._normalize_cell(True) == "true"
    assert exports._normalize_cell(False) == "false"
    with pytest.raises(ValueError, match="32,767"):
        exports._xlsx_cell("A1", "x" * 32768)
    with pytest.raises(ValueError, match="1,048,576"):
        exports._xlsx_sheet_xml([[]] * 1_048_577)
    with pytest.raises(ValueError, match="16,384"):
        exports._xlsx_sheet_xml([[0] * 16_385])


def test_export_graphml_directed_relationships_and_degrees(tmp_path):
    path = tmp_path / "graph.qlx"
    p = Project.create(path, "Graph Study")
    src_a = sources.add_text(p, "Source A", "Alpha Beta")
    src_b = sources.add_text(p, "Source B", "Gamma")
    code1 = coding.create_code(p, "Code A")
    code2 = coding.create_code(p, "Code B")
    coding.code_span(p, code1["id"], src_a["item_id"], 0, 5)
    coding.code_span(p, code2["id"], src_a["item_id"], 6, 4)
    rel = relations.create_relationship(
        p, src_a["item_id"], src_b["item_id"], name="points to")
    p.close()

    p = Project.open(path, readonly=True)
    try:
        root = ET.fromstring(exports.build_export(p, "graphml").data)
        ns = {"g": "http://graphml.graphdrawing.org/xmlns"}
        graph = root.find("g:graph", ns)
        assert graph is not None
        assert graph.attrib["edgedefault"] == "directed"
        edges = graph.findall("g:edge", ns)
        assert len(edges) == 2
        kinds = {}
        for edge in edges:
            kind_el = edge.find("g:data[@key='kind']", ns)
            kinds.setdefault(kind_el.text if kind_el is not None else "", []).append(edge)
        assert len(kinds.get("cooccurrence", [])) == 1
        co_edge = kinds["cooccurrence"][0]
        assert {co_edge.attrib["source"], co_edge.attrib["target"]} == {
            code1["id"], code2["id"]}
        rel_edge = kinds["relationship"][0]
        assert rel_edge.attrib["source"] == src_a["item_id"]
        assert rel_edge.attrib["target"] == src_b["item_id"]
        assert rel["id"]

        incident: dict[str, int] = {}
        for edge in edges:
            for nid in (edge.attrib["source"], edge.attrib["target"]):
                incident[nid] = incident.get(nid, 0) + 1
        nodes = graph.findall("g:node", ns)
        assert {n.attrib["id"] for n in nodes} == set(incident)
        for node in nodes:
            degree = node.find("g:data[@key='degree']", ns)
            assert degree is not None
            assert int(degree.text or 0) == incident[node.attrib["id"]]
    finally:
        p.close()


def test_export_report_api_config_and_openapi_contract(tmp_path):
    seeded = _seed(tmp_path / "report-api.qlx")
    path = seeded["path"]
    client = TestClient(create_app(path))

    report_cfg = {
        "blocks": [
            {"type": "extracts", "title": "API Quotes"},
            {"type": "summary", "title": "API Summary"},
        ],
        "excluded_source_ids": [seeded["src_a"]["item_id"]],
    }
    r = client.post("/api/v1/reports", json={
        "name": "Only Extracts API", "config": report_cfg})
    assert r.status_code == 200, r.text
    report = r.json()["report"]
    report_id = report["item_id"]
    saved_cfg = json.loads(report["config"])
    assert saved_cfg["blocks"][0]["title"] == "API Quotes"
    assert saved_cfg["excluded_source_ids"] == [seeded["src_a"]["item_id"]]
    assert "## API Quotes" in report["content"]
    assert report["content"].startswith("# Only Extracts API")
    assert "Beta" in report["content"]
    assert "Interview 研究" not in report["content"]
    assert "Project Summary: Export Study" not in report["content"]

    r = client.post("/api/v1/exports", json={
        "format": "md", "report_id": report_id})
    assert r.status_code == 200, r.text
    md = r.content.decode("utf-8")
    assert md.startswith("# Only Extracts API")
    assert "## API Quotes" in md and "## API Summary" in md
    assert "Beta" in md and "Interview 研究" not in md
    assert "## Codebook" not in md

    # Caller config overrides saved blocks while saved exclusions still apply.
    r = client.post("/api/v1/exports", json={
        "format": "json", "report_id": report_id,
        "config": {"blocks": ["summary"]}})
    assert r.status_code == 200, r.text
    bundle = json.loads(r.content)
    assert bundle["blocks"] == ["summary"]
    assert bundle["summary"]["counts"]["sources"] == 1
    assert "extracts" not in bundle

    # Codelist CSV via dataset works through API and honors scoping.
    r = client.post("/api/v1/exports", json={
        "format": "csv", "config": {"dataset": "codebook"}})
    assert r.status_code == 200, r.text
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8"))))
    assert rows[0] == exports._codebook_headers()
    assert len(rows) == 3

    for body in (
        {"name": "bad", "config": {"blocks": ["summary"], "title": None}},
        {"name": "bad", "config": ["summary"]},
        {"name": "bad", "config": {"blocks": ["summary"]}, "extra": 1},
        {"name": "bad", "config": {"redaction": "bogus"}},
        {"name": "bad", "config": {"blocks": ["nope"]}},
        {"name": "bad", "config": {"blocks": ["summary"]}, "template": "fancy"},
        {"name": "bad", "config": {"blocks": ["summary"]}, "format": "pdf"},
        {"name": "bad", "config": {"blocks": ["summary"]}, "format": "xlsx"},
    ):
        assert client.post("/api/v1/reports", json=body).status_code == 400, body

    for body in (
        {"format": "md", "config": {"redaction": "bogus"}},
        {"format": "md", "config": {"title": None}},
        {"format": "csv", "config": {"blocks": ["summary"]}},
        {"format": "xlsx", "config": {"blocks": ["frameworks"]}},
        {"format": "xlsx", "config": {"dataset": "codebook"}},
        {"format": "md", "report_id": ""},
        {"format": "md", "report_id": "x" * 201},
    ):
        r = client.post("/api/v1/exports", json=body)
        assert r.status_code == 400, (body, r.status_code, r.text)

    spec = client.get("/api/v1/openapi.json").json()
    op = spec["paths"]["/api/v1/exports"]["post"]
    req_schema = op["requestBody"]["content"]["application/json"]["schema"]
    cfg_schema = req_schema["properties"]["config"]
    assert cfg_schema["additionalProperties"] is False
    assert cfg_schema["properties"]["redaction"]["enum"] == ["none", "masked", "consented"]
    assert cfg_schema["properties"]["dataset"]["enum"] == [
        "extracts", "codebook", "cases", "memos"]
    assert req_schema["properties"]["report_id"]["maxLength"] == 200
    assert cfg_schema == spec["components"]["schemas"]["ExportConfig"]
    block_enum = cfg_schema["properties"]["blocks"]["items"]["oneOf"][0]["enum"]
    assert {"summary", "extracts", "quotes", "code_x_document",
            "use_statement"} <= set(block_enum)
    obj_schema = cfg_schema["properties"]["blocks"]["items"]["oneOf"][1]
    assert obj_schema["properties"]["type"]["enum"] == block_enum
    assert obj_schema["additionalProperties"] is False
    ok = op["responses"]["200"]
    assert "Content-Disposition" in ok["headers"]
    assert len(ok["content"]) == 9
    for media in (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/pdf",
        "text/csv", "application/json", "application/xml",
    ):
        assert ok["content"][media]["schema"]["format"] == "binary"
    for status in ("400", "404", "409", "500"):
        assert status in op["responses"]
    formats_op = spec["paths"]["/api/v1/exports/formats"]["get"]
    fcontent = formats_op["responses"]["200"]["content"]["application/json"]
    assert fcontent["schema"]["properties"]["formats"]["items"]["$ref"] == \
        "#/components/schemas/ExportFormatInfo"
    assert spec["components"]["schemas"]["ExportConfig"]["additionalProperties"] \
        is False

    # Corrupt saved report config must fail loudly, never expand scope to all.
    for bad_saved in ("{broken", "", "   ",
                      '{"excluded_source_ids": null}',
                      '{"scope_ids": null}'):
        conn = sqlite3.connect(path)
        try:
            conn.execute("UPDATE reports SET config = ? WHERE item_id = ?",
                         (bad_saved, report_id))
            conn.commit()
        finally:
            conn.close()
        r = client.post("/api/v1/exports", json={
            "format": "md", "report_id": report_id})
        assert r.status_code == 400, (bad_saved, r.status_code, r.text)
        assert "JSON" in r.text
        assert "Interview 研究" not in r.text

    p = Project.open(path)
    try:
        for bad_cfg in ({"excluded_source_ids": None},
                        {"scope_ids": [None]},
                        {"blocks": [{"type": "summary", "title": None}]},
                        {"blocks": ["summary"], "title": None}, ""):
            with pytest.raises(ValueError):
                reports.save_report(p, "Bad Config Report", "x", config=bad_cfg)
    finally:
        p.close()


def test_export_lazy_blocks_and_framework_error_handling(seeded, monkeypatch):
    p = Project.open(seeded["path"], readonly=True)
    try:
        calls: list[str] = []

        def broken_view(*args, **kwargs):
            calls.append("view")
            raise RuntimeError("corrupt framework")

        monkeypatch.setattr(exports.framework_svc, "view", broken_view)
        bundle = json.loads(exports.build_export(p, "json", config={
            "blocks": ["summary"]}).data)
        assert calls == []
        assert "frameworks" not in bundle

        bundle = json.loads(exports.build_export(p, "json", config={
            "blocks": ["frameworks"]}).data)
        assert calls == ["view"]
        assert bundle["frameworks"][0]["error"].startswith(
            "framework unavailable")
        assert bundle["frameworks"][0]["row_labels"] == []

        # Non-JSON formats also render the failure as text without crashing.
        md = exports.build_export(p, "md", config={
            "blocks": ["frameworks"]}).data.decode("utf-8")
        assert "Framework Matrices" in md
        assert "framework unavailable" in md
        with pytest.raises(ValueError):
            exports.build_export(p, "xlsx", config={"blocks": ["frameworks"]})
    finally:
        p.close()


def test_export_formula_variants_actual_outputs(tmp_path):
    path = tmp_path / "formulas.qlx"
    p = Project.create(path, "Formula Study")
    text = "=sum(1) +plus -minus @at normal"
    src = sources.add_text(p, "Formula Source", text)
    code = coding.create_code(p, "Formula Code")
    tokens = ["=sum(1)", "+plus", "-minus", "@at"]
    for token in tokens:
        coding.code_span(p, code["id"], src["item_id"],
                         text.index(token), len(token))
    p.close()
    p = Project.open(path, readonly=True)
    try:
        csv_text = exports.build_export(p, "csv").data.decode("utf-8")
        rows = list(csv.reader(io.StringIO(csv_text)))
        csv_quotes = [r[16] for r in rows[1:]]
        assert csv_quotes == ["'" + t for t in tokens]

        wb = _read_xlsx(exports.build_export(p, "xlsx").data)
        headers = wb["Extracts"][0]
        xlsx_rows = [dict(zip(headers, row)) for row in wb["Extracts"][1:]]
        assert [r["Quote"] for r in xlsx_rows] == ["'" + t for t in tokens]

        bundle = json.loads(exports.build_export(p, "json").data)
        assert [e["quote"] for e in bundle["extracts"]] == tokens
    finally:
        p.close()


def test_export_excluded_subtree_matrix_graph_and_relationship_scope(tmp_path):
    path = tmp_path / "scope-subtree.qlx"
    p = Project.create(path, "Scope Subtree Study")
    from qualix.services import items as items_svc
    folder = items_svc.create(p, type="folder", name="Folder")
    src_a = sources.add_text(p, "Child A", "alpha beta", parent_id=folder["id"])
    src_b = sources.add_text(p, "Child B", "alpha beta", parent_id=folder["id"])
    src_out = sources.add_text(p, "Outside", "alpha beta")
    code1 = coding.create_code(p, "Code One")
    code2 = coding.create_code(p, "Code Two")
    for src in (src_a, src_b, src_out):
        coding.code_span(p, code1["id"], src["item_id"], 0, 5)
        coding.code_span(p, code2["id"], src["item_id"], 0, 5)
    rel_in = relations.create_relationship(
        p, src_a["item_id"], src_b["item_id"], name="inside")
    rel_out = relations.create_relationship(
        p, src_b["item_id"], src_out["item_id"], name="outside")
    matrices.save(
        p, "Overlap",
        config={"rows": [{"kind": "code", "id": code1["id"]}],
                "columns": [{"kind": "code", "id": code2["id"]}],
                "count": "references"},
        data={"cells": [[3]]},
    )
    p.close()

    p = Project.open(path, readonly=True)
    try:
        # Scope to the folder: only inside relationship A->B, never B->Outside.
        scoped = json.loads(exports.build_export(p, "json", config={
            "scope_ids": [folder["id"]]}).data)
        assert len(scoped["extracts"]) == 4
        assert {r["name"] for r in scoped["relationships"]} == {"inside"}
        assert scoped["summary"]["counts"]["relationships"] == 1
        assert scoped["matrices"][0]["cells"] == [[2]]
        graph = ET.fromstring(exports.build_export(p, "graphml", config={
            "scope_ids": [folder["id"]]}).data)
        ns = {"g": "http://graphml.graphdrawing.org/xmlns"}
        edges = graph.findall(".//g:edge", ns)
        rel_edges = [e for e in edges if e.find("g:data[@key='kind']", ns).text
                     == "relationship"]
        assert [(e.attrib["source"], e.attrib["target"])
                for e in rel_edges] == [(src_a["item_id"], src_b["item_id"])]
        co_edge = next(e for e in edges
                       if e.find("g:data[@key='kind']", ns).text == "cooccurrence")
        assert int(co_edge.find("g:data[@key='weight']", ns).text) == 2
        for e in rel_edges:
            assert e.attrib["source"] != src_out["item_id"]
            assert e.attrib["target"] != src_out["item_id"]

        # Excluding one child source removes it from extracts, summaries,
        # saved matrices, relationships and co-occurrence weights.
        excluded = json.loads(exports.build_export(p, "json", config={
            "scope_ids": [folder["id"]],
            "excluded_source_ids": [src_a["item_id"]]}).data)
        assert len(excluded["extracts"]) == 2
        assert {e["source_name"] for e in excluded["extracts"]} == {"Child B"}
        assert excluded["summary"]["counts"]["sources"] == 1
        assert excluded["summary"]["counts"]["coding_references"] == 2
        assert excluded["summary"]["counts"]["relationships"] == 0
        assert excluded["relationships"] == []
        assert excluded["matrices"][0]["cells"] == [[1]]
        graph = ET.fromstring(exports.build_export(p, "graphml", config={
            "scope_ids": [folder["id"]],
            "excluded_source_ids": [src_a["item_id"]]}).data)
        edges = graph.findall(".//g:edge", ns)
        assert all(e.find("g:data[@key='kind']", ns).text == "cooccurrence"
                   for e in edges)
        co_edge = edges[0]
        assert int(co_edge.find("g:data[@key='weight']", ns).text) == 1

        # Excluding the folder itself excludes its whole source subtree.
        excluded_folder = json.loads(exports.build_export(p, "json", config={
            "excluded_source_ids": [folder["id"]]}).data)
        assert len(excluded_folder["extracts"]) == 2
        assert {e["source_name"] for e in excluded_folder["extracts"]} == {
            "Outside"}
        assert excluded_folder["summary"]["counts"]["sources"] == 1
        assert excluded_folder["matrices"][0]["cells"] == [[1]]
        assert rel_in["id"] and rel_out["id"]
        # Excluding ancestor does not leak non-scoped relationship endpoints.
        assert excluded_folder["relationships"] == []
    finally:
        p.close()


def test_export_docx_splits_wide_tables_to_word_limit(tmp_path):
    path = tmp_path / "wide-docx.qlx"
    p = Project.create(path, "Wide DOCX")
    code = coding.create_code(p, "Wide Code")
    first = None
    for i in range(65):
        src = sources.add_text(p, f"Source {i:02d}", "text")
        if first is None:
            first = src
    coding.code_span(p, code["id"], first["item_id"], 0, 4)
    p.close()
    p = Project.open(path, readonly=True)
    try:
        payload = exports.build_export(
            p, "docx", config={"blocks": ["code_by_document"]}).data
        with zipfile.ZipFile(io.BytesIO(payload)) as zf:
            for name in zf.namelist():
                ET.fromstring(zf.read(name))
            root = ET.fromstring(zf.read("word/document.xml"))
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        tables = root.findall(".//w:tbl", ns)
        assert len(tables) >= 2
        for table in tables:
            assert len(table.findall("w:tblGrid/w:gridCol", ns)) <= 63
        text = _read_docx(payload)
        for name in ("Source 00", "Source 64", "Wide Code"):
            assert name in text
    finally:
        p.close()


def test_export_memo_link_exclusion_case_targets_and_nontext_quotes(tmp_path):
    path = tmp_path / "memo-case-quote.qlx"
    p = Project.create(path, "Evidence Study")
    src = sources.add_text(p, "Source A", "Alpha Beta Gamma")
    memo = memos.create(p, "Linked Memo", "Secret memo delta")
    relations.link_memo(p, memo["item_id"], src["item_id"])
    code = coding.create_code(p, "Code")
    coding.code_span(p, code["id"], src["item_id"], 0, 5)
    coding.code_span(p, code["id"], memo["item_id"], 0, 6)
    case = cases.create_case(p, "Target Case")
    p.execute(
        """INSERT INTO coding_references
           (id, code_id, source_id, ref_type, start_x, length_x,
            created_at, modified_at)
           VALUES (?, ?, ?, 'coding', 6, 4, ?, ?)""",
        ("case-target-ref", case["id"], src["item_id"],
         "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
    img_code = coding.create_code(p, "Image Code")
    img_ref = coding.code_span(
        p, img_code["id"], src["item_id"], 0, 3, ref_type="image",
        start_y=1, length_y=2, start_z=1)
    p.execute("UPDATE sources SET format = 'pdf' WHERE item_id = ?",
              (src["item_id"],))
    p.commit()
    p.close()

    p = Project.open(path, readonly=True)
    try:
        excluded_cfg = {"excluded_source_ids": [src["item_id"]]}
        for extra in ({}, {"include_project_level": True}):
            cfg = dict(excluded_cfg, **extra)
            data = json.loads(exports.build_export(p, "json", config=cfg).data)
            assert data["extracts"] == []
            assert data["memos"] == []
            assert data["summary"]["counts"]["coding_references"] == 0
            assert data["summary"]["counts"]["memos"] == 0

        data = json.loads(exports.build_export(p, "json").data)
        assert len(data["extracts"]) == 4
        by_id = {e["reference_id"]: e for e in data["extracts"]}
        assert by_id[img_ref["id"]]["quote"] == ""
        assert by_id[img_ref["id"]]["ref_type"] == "image"
        assert by_id[img_ref["id"]]["start_y"] == 1
        assert by_id[img_ref["id"]]["length_y"] == 2
        assert by_id[img_ref["id"]]["start_z"] == 1
        assert by_id["case-target-ref"]["case"] == "Target Case"
        assert by_id["case-target-ref"]["quote"] == "Beta"
        assert any(e["quote"] == "Alpha" and e["ref_type"] == "coding"
                   for e in data["extracts"])
        memo_rows = [e for e in data["extracts"] if e["source_type"] == "memo"]
        assert len(memo_rows) == 1 and memo_rows[0]["quote"] == "Secret"

        # Scoped summary uses unique cases (case-target coding included).
        scoped = json.loads(exports.build_export(p, "json", config={
            "scope_ids": [src["item_id"]]}).data)
        assert scoped["summary"]["counts"]["cases"] == 1
        assert {c["case_name"] for c in scoped["cases"]} == {"Target Case"}
    finally:
        p.close()


def test_export_exact_source_scope_matrix_labels_framework_and_graphml(tmp_path):
    path = tmp_path / "exact-scope.qlx"
    p = Project.create(path, "Parent Child Study")
    parent = sources.add_text(p, "Parent Source", "parent text")
    child = sources.add_text(p, "Secret Child Source", "secret child text",
                             parent_id=parent["item_id"])
    code1 = coding.create_code(p, "One")
    code2 = coding.create_code(p, "Two")
    coding.code_span(p, code1["id"], child["item_id"], 0, 5)
    coding.code_span(p, code2["id"], child["item_id"], 0, 5)
    relations.create_relationship(
        p, parent["item_id"], child["item_id"], name="parent-child")
    fw = framework.create(p, "FW", row_ids=[child["item_id"], parent["item_id"]],
                          column_ids=[code1["id"], code2["id"]])
    framework.set_summary(p, fw["item_id"], child["item_id"], code1["id"],
                          "Secret child summary")
    framework.set_summary(p, fw["item_id"], parent["item_id"], code1["id"],
                          "Parent summary")
    matrices.save(
        p, "Matrix",
        config={"rows": [{"kind": "code", "id": code1["id"]}],
                "columns": [
                    {"kind": "items", "ids": [child["item_id"]]},
                    {"kind": "items", "ids": [parent["item_id"]]},
                ],
                "count": "references"},
        data={"cells": [[1, 0]]},
    )
    p.close()

    p = Project.open(path, readonly=True)
    try:
        cfg = {"scope_ids": [parent["item_id"]],
               "excluded_source_ids": [child["item_id"]]}
        for extra in ({}, {"include_project_level": True}):
            c = dict(cfg, **extra)
            data = json.loads(exports.build_export(p, "json", config=c).data)
            assert data["extracts"] == []
            mat = data["matrices"][0]
            assert mat["column_labels"] == ["Parent Source"]
            assert mat["cells"] == [[0]]
            assert "Secret Child Source" not in json.dumps(
                mat, ensure_ascii=False)
            fw_data = data["frameworks"][0]
            assert fw_data["row_labels"] == ["Parent Source"]
            assert "Secret child summary" not in json.dumps(
                data["frameworks"], ensure_ascii=False)
            assert "Parent summary" in json.dumps(
                data["frameworks"], ensure_ascii=False)
            graph = ET.fromstring(exports.build_export(
                p, "graphml", config=c).data)
            ns = {"g": "http://graphml.graphdrawing.org/xmlns"}
            assert graph.findall(".//g:edge", ns) == []

        included = json.loads(exports.build_export(p, "json", config={
            "scope_ids": [parent["item_id"]]}).data)
        assert len(included["extracts"]) == 2
        assert included["matrices"][0]["column_labels"] == [
            "Parent Source\\Secret Child Source", "Parent Source"]
        assert included["matrices"][0]["cells"] == [[1, 0]]
        assert set(included["frameworks"][0]["row_labels"]) == {
            "Parent Source", "Parent Source\\Secret Child Source"}
        graph = ET.fromstring(exports.build_export(p, "graphml", config={
            "scope_ids": [parent["item_id"]]}).data)
        ns = {"g": "http://graphml.graphdrawing.org/xmlns"}
        assert len(graph.findall(".//g:edge", ns)) == 2  # cooccurrence + rel
    finally:
        p.close()


def test_export_lazy_refs_graphs_and_matrix_errors(seeded, monkeypatch):
    p = Project.open(seeded["path"], readonly=True)
    try:
        def forbidden(*args, **kwargs):
            raise AssertionError("unselected work was computed")

        monkeypatch.setattr(exports, "_fetch_text_map", forbidden)
        monkeypatch.setattr(exports.queries_svc, "matrix_coding", forbidden)
        code_csv = exports.build_export(
            p, "csv", config={"dataset": "codebook"}).data.decode("utf-8")
        rows = list(csv.reader(io.StringIO(code_csv)))
        assert rows[0] == exports._codebook_headers()

        monkeypatch.setattr(exports.viz_svc, "cooccurrence_graph", forbidden)
        bundle = json.loads(exports.build_export(
            p, "json", config={"blocks": ["relationships"]}).data)
        assert "relationships" in bundle

        def matrix_boom(*args, **kwargs):
            raise ValueError("boom")

        monkeypatch.setattr(exports.queries_svc, "matrix_coding", matrix_boom)
        cfg = {"blocks": ["matrices"],
               "excluded_source_ids": [seeded["src_a"]["item_id"]]}
        bundle = json.loads(exports.build_export(p, "json", config=cfg).data)
        mat = bundle["matrices"][0]
        assert "matrix recompute failed" in mat["error"]
        assert mat["cells"] == []
        md = exports.build_export(p, "md", config=cfg).data.decode("utf-8")
        assert "matrix recompute failed" in md
        html = exports.build_export(p, "html", config=cfg).data.decode("utf-8")
        assert "matrix recompute failed" in html
    finally:
        p.close()


def test_export_other_cli_outputs_protect_project_and_json_errors(tmp_path):
    seeded = _seed(tmp_path / "cli-outputs.qlx")
    path = seeded["path"]
    runner = CliRunner()
    before = path.read_bytes()

    for args, json_mode in (
        (["report", "--out", str(path)], True),
        (["rescue", str(path)], True),
        (["export-qdpx", str(path)], False),
        (["backup", str(path)], False),
    ):
        base = ["--project", str(path)]
        if json_mode:
            base.append("--json")
        res = runner.invoke(cli_app, base + args)
        assert res.exit_code == 1, (args, res.output)
        assert "refusing to overwrite" in res.output, (args, res.output)
        assert path.read_bytes() == before

    bad_loss = runner.invoke(cli_app, [
        "--project", str(path), "export-qdpx",
        str(tmp_path / "ok.qdpx"), "--loss-report", str(path),
    ])
    assert bad_loss.exit_code == 1
    assert "refusing to overwrite" in bad_loss.output
    assert not (tmp_path / "ok.qdpx").exists()
    assert path.read_bytes() == before

    lock_dir = Path(str(path) + ".lock")
    out_inside_lock = lock_dir / "evil.json"
    res = runner.invoke(cli_app, [
        "--project", str(path), "export", "--format", "json",
        "--out", str(out_inside_lock),
    ])
    assert res.exit_code == 1
    assert "refusing to write inside project lock path" in res.output
    assert not lock_dir.exists()
    assert path.read_bytes() == before

    sidecar_dirs = [Path(str(path) + "-wal"), Path(str(path) + "-shm")]
    if os.name == "nt":
        sidecar_dirs.append(Path(str(path) + ".lock."))
    for sidecar in sidecar_dirs:
        res = runner.invoke(cli_app, [
            "--project", str(path), "export", "--format", "json",
            "--out", str(sidecar / "evil.json"),
        ])
        assert res.exit_code == 1, (sidecar, res.output)
        assert not (sidecar / "evil.json").exists()
        assert not Path(str(path) + "-wal").is_dir()
        assert not Path(str(path) + "-shm").is_dir()
        assert not lock_dir.is_dir()
        assert path.read_bytes() == before

    for bad_cfg in ("{", ""):
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "export", "--format", "md",
            "--out", str(tmp_path / "bad.md"), "--config", bad_cfg,
        ])
        assert res.exit_code == 1, bad_cfg
        payload = json.loads(res.output)
        assert payload["error_type"] == "export"
        assert "invalid --config" in payload["error"]
        assert not (tmp_path / "bad.md").exists()

    if os.name == "nt":
        from qualix import fileio
        extended = Path("\\\\?\\" + str(path.resolve()) + "-wal") / "evil.json"
        with pytest.raises(ValueError, match="sidecar"):
            fileio.protect_project_output(path, extended)

    # Project remains healthy and openable after failed protected outputs.
    p = Project.open(path, readonly=True)
    try:
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_export_real_sample_fixture_evidence_and_docx_limits(tmp_path):
    from qualix.importers.legacy_project import import_legacy_export
    fixture = Path(__file__).parent / "fixtures" / "sample_project_export.json"
    if not fixture.is_file():
        pytest.skip("local-only fixture sample_project_export.json not present")
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    path = tmp_path / "sample-export.qlx"
    p = Project.create(path, "Sample Export")
    import_legacy_export(p, payload)
    p.close()
    p = Project.open(path, readonly=True)
    try:
        data = exports.build_export_data(p, format="json")
        extracts = data["extracts"]
        assert len(extracts) == 4357
        assert all(e["coder"] for e in extracts)
        assert data["counts"]["sources_coded"] == 48
        assert reports.project_summary_data(p)["counts"]["sources_coded"] == 48
        assert len(data["matrices"]) == 4
        assert all(m.get("error") for m in data["matrices"])
        case_ids = {r["id"] for r in p.query(
            "SELECT id FROM items WHERE type = 'case'")}
        case_targets = [e for e in extracts if e["code_id"] in case_ids]
        assert len(case_targets) == 1023
        assert all(e["case"] for e in case_targets)
        pdf_images = [e for e in extracts if e["ref_type"] == "image"
                      and e["source_name"] == "Fishermen spread shells to restore habitat"]
        assert len(pdf_images) == 4
        assert all(e["quote"] == "" for e in pdf_images)

        dorothy = p.query_one(
            "SELECT id FROM items WHERE type = 'source' AND name = 'Dorothy'")["id"]
        scoped = json.loads(exports.build_export(p, "json", config={
            "scope_ids": [dorothy]}).data)
        assert scoped["summary"]["counts"]["cases"] == 8
        co = visualization.cooccurrence_graph(p, exact_source_ids=[dorothy])
        node = co["nodes"][0]
        assert node["references"] == p.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE source_id = ? "
            "AND code_id = ?", (dorothy, node["id"]))
        williston = p.query_one(
            "SELECT id FROM items WHERE type = 'case' "
            "AND name = 'Williston (Smyrna)'")["id"]
        for blocks in (["summary"], ["summary", "extracts"],
                       ["summary", "codebook"]):
            filtered = json.loads(exports.build_export(p, "json", config={
                "blocks": blocks, "scope_ids": [dorothy],
                "excluded_source_ids": [williston]}).data)
            assert filtered["summary"]["counts"]["coding_references"] == 82, blocks
            if "extracts" in blocks:
                assert len(filtered["extracts"]) == 82

        all_sources = [r["item_id"] for r in p.query(
            "SELECT s.item_id FROM sources s JOIN items i ON i.id = s.item_id "
            "WHERE i.type = 'source'")]
        no_sources = json.loads(exports.build_export(p, "json", config={
            "excluded_source_ids": all_sources}).data)
        assert no_sources["extracts"] == []
        assert no_sources["memos"] == []

        docx = exports.build_export(p, "docx").data
        with zipfile.ZipFile(io.BytesIO(docx)) as zf:
            root = ET.fromstring(zf.read("word/document.xml"))
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        tables = root.findall(".//w:tbl", ns)
        assert tables
        for table in tables:
            assert len(table.findall("w:tblGrid/w:gridCol", ns)) <= 63
    finally:
        p.close()


def test_export_excluded_case_and_hidden_memo_not_leaked_via_csv_or_graphml(tmp_path):
    path = tmp_path / "hidden-case-memo.qlx"
    p = Project.create(path, "Hidden Case Memo")
    src = sources.add_text(p, "Allowed Source", "Alpha Beta Gamma")
    excluded_src = sources.add_text(p, "Excluded Source", "secret source")
    hidden_memo = memos.create(p, "Hidden Memo", "hidden memo secret")
    relations.link_memo(p, hidden_memo["item_id"], excluded_src["item_id"])
    secret_case = cases.create_case(p, "Secret Case")
    code = coding.create_code(p, "Code")
    coding.code_span(p, code["id"], src["item_id"], 0, 5)
    p.execute(
        """INSERT INTO coding_references
           (id, code_id, source_id, ref_type, start_x, length_x,
            created_at, modified_at)
           VALUES (?, ?, ?, 'coding', 6, 4, ?, ?)""",
        ("target-secret-case", secret_case["id"], src["item_id"],
         "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
    relations.create_relationship(
        p, src["item_id"], hidden_memo["item_id"], name="leak edge")
    p.close()

    p = Project.open(path, readonly=True)
    try:
        cfg = {"excluded_source_ids": [excluded_src["item_id"],
                                       secret_case["id"]]}
        summary_only = json.loads(exports.build_export(
            p, "json", config={"blocks": ["summary"],
                               "excluded_source_ids": cfg["excluded_source_ids"]}
        ).data)
        assert summary_only["summary"]["counts"]["coding_references"] == 1
        csv_text = exports.build_export(p, "csv", config=cfg).data.decode("utf-8")
        assert "Secret Case" not in csv_text
        assert "hidden memo secret" not in csv_text
        rows = list(csv.reader(io.StringIO(csv_text)))
        assert len(rows) == 2 and rows[1][16] == "Alpha"

        data = json.loads(exports.build_export(p, "json", config=cfg).data)
        assert len(data["extracts"]) == 1
        assert data["relationships"] == []
        assert data["memos"] == []

        graph = exports.build_export(p, "graphml", config=cfg).data.decode("utf-8")
        assert "Secret Case" not in graph
        assert "Hidden Memo" not in graph
        root = ET.fromstring(graph)
        ns = {"g": "http://graphml.graphdrawing.org/xmlns"}
        node_ids = {n.attrib["id"] for n in root.findall(".//g:node", ns)}
        assert hidden_memo["item_id"] not in node_ids
        assert secret_case["id"] not in node_ids
    finally:
        p.close()


def test_export_matrix_include_children_hidden_case_and_framework_columns(tmp_path):
    path = tmp_path / "include-children.qlx"
    p = Project.create(path, "Include Children Study")
    src = sources.add_text(p, "Allowed Source", "Parent case child")
    hidden_src = sources.add_text(p, "Hidden Column Source", "hidden")
    parent_case = cases.create_case(p, "Allowed Parent Case")
    child_case = cases.create_case(p, "Excluded Child Case",
                                   parent_id=parent_case["id"])
    relations.create_relationship(
        p, parent_case["id"], src["item_id"], name="case membership")
    private_case = cases.create_case(p, "Private Unrelated Case")
    code = coding.create_code(p, "Public Code")
    cls = cases.create_classification(p, "Group Class")
    attr = cases.create_attribute(p, cls["id"], "Group")
    cases.assign(p, cls["id"], parent_case["id"])
    cases.set_value(p, attr["id"], parent_case["id"], "G")
    cases.set_value(p, attr["id"], child_case["id"], "G")
    p.execute(
        """INSERT INTO coding_references
           (id, code_id, source_id, ref_type, start_x, length_x,
            created_at, modified_at)
           VALUES (?, ?, ?, 'coding', 0, 5, ?, ?)""",
        ("child-case-ref", child_case["id"], src["item_id"],
         "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
    matrices.save(
        p, "Parent Case Matrix",
        config={"rows": [{"kind": "code", "id": parent_case["id"],
                          "include_children": True}],
                "columns": [{"kind": "items", "ids": [src["item_id"]]}],
                "count": "references"},
        data={"cells": [[1]]},
    )
    matrices.save(
        p, "Attribute Value Matrix",
        config={"rows": [{"kind": "attribute_value",
                          "attribute_id": attr["id"], "value": "G"}],
                "columns": [{"kind": "items", "ids": [src["item_id"]]}],
                "count": "references"},
        data={"cells": [[1]]},
    )
    matrices.save(
        p, "Source Item Matrix",
        config={"rows": [{"kind": "items", "ids": [src["item_id"]]}],
                "columns": [{"kind": "items", "ids": [src["item_id"]]}],
                "count": "references"},
        data={"cells": [[1]]},
    )
    matrices.save(
        p, "Private Case Matrix",
        config={"rows": [{"kind": "items", "ids": [private_case["id"]]}],
                "columns": [{"kind": "items", "ids": [src["item_id"]]}],
                "count": "references"},
        data={"cells": [[1]]},
    )
    fw = framework.create(p, "Historical FW", row_ids=[src["item_id"]],
                          column_ids=[code["id"]])
    old_cfg = json.dumps({"rows": [src["item_id"]],
                          "columns": [hidden_src["item_id"], code["id"]]})
    p.execute("UPDATE framework_matrices SET config = ? WHERE item_id = ?",
              (old_cfg, fw["item_id"]))
    framework.set_summary(p, fw["item_id"], src["item_id"],
                          hidden_src["item_id"], "HIDDEN CELL")
    framework.set_summary(p, fw["item_id"], src["item_id"], code["id"],
                          "PUBLIC CELL")
    p.commit()
    p.close()

    p = Project.open(path, readonly=True)
    try:
        for include_project in (False, True):
            cfg = {"blocks": ["summary", "extracts", "matrices"],
                   "excluded_source_ids": [child_case["id"]],
                   "include_project_level": include_project}
            data = json.loads(exports.build_export(p, "json", config=cfg).data)
            assert data["extracts"] == []
            assert data["summary"]["counts"]["coding_references"] == 0
            mats = {m["name"]: m for m in data["matrices"]}
            mat = mats["Parent Case Matrix"]
            assert mat["row_labels"] == ["Allowed Parent Case"]
            assert mat["column_labels"] == ["Allowed Source"]
            assert mat["cells"] == [[0]]
            attr_mat = mats["Attribute Value Matrix"]
            assert attr_mat["cells"] == [[0]]
            source_mat = mats["Source Item Matrix"]
            assert source_mat["cells"] == [[0]]
            private_mat = mats["Private Case Matrix"]
            if include_project:
                assert private_mat["row_labels"] == ["Private Unrelated Case"]
            else:
                assert private_mat["row_labels"] == []
                assert "Private Unrelated Case" not in json.dumps(
                    data["matrices"], ensure_ascii=False)
            fw_data = json.loads(exports.build_export(p, "json", config={
                "blocks": ["frameworks"],
                "excluded_source_ids": [hidden_src["item_id"]],
                "include_project_level": include_project}).data)["frameworks"][0]
            assert fw_data["column_labels"] == ["Public Code"]
            assert fw_data["cells"] == [["PUBLIC CELL"]]
            assert "HIDDEN CELL" not in json.dumps(data, ensure_ascii=False)

        client = TestClient(create_app(path))
        r = client.post("/api/v1/frameworks", json={
            "name": "Bad FW", "row_ids": [src["item_id"]],
            "column_ids": [hidden_src["item_id"]]})
        assert r.status_code == 400
        assert "columns must be codes" in r.json()["error"]
    finally:
        p.close()


def test_export_region_ownership_mismatch_quote_and_self_check(tmp_path):
    path = tmp_path / "region-owner.qlx"
    p = Project.create(path, "Region Owner Study")
    src = sources.add_text(p, "Public Source", "Public text")
    secret_src = sources.add_text(p, "Secret Source", "Secret region text")
    code = coding.create_code(p, "Code")
    region = sources.add_region(p, secret_src["item_id"], "Secret region",
                                start_x=0, length_x=14)
    p.execute(
        """INSERT INTO coding_references
           (id, code_id, source_id, region_id, ref_type, start_x, length_x,
            created_at, modified_at)
           VALUES (?, ?, ?, ?, 'coding', 0, 14, ?, ?)""",
        ("cross-source-region-ref", code["id"], src["item_id"], region["id"],
         "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
    p.commit()
    p.close()

    p = Project.open(path, readonly=True)
    try:
        data = json.loads(exports.build_export(p, "json").data)
        row = next(e for e in data["extracts"]
                   if e["reference_id"] == "cross-source-region-ref")
        assert row["quote"] == ""
        assert row["region_id"] == region["id"]
        chk = p.self_check()
        assert chk["region_consistency_ok"] is False
        assert chk["ok"] is False
        assert any(e.get("code") == "region_source_mismatch"
                   for e in chk["region_consistency_errors"])
    finally:
        p.close()
    from qualix import db as db_mod
    bak = tmp_path / "region-bad.backup.qlx"
    db_mod.backup_database(path, bak)
    target = tmp_path / "region-restored.qlx"
    with pytest.raises(ValueError, match="region consistency") as exc_info:
        db_mod.restore_backup(bak, target, overwrite=True)
    assert "audit hash chain" not in str(exc_info.value)
    assert not target.exists()


def test_export_summary_only_is_lazy_for_memos_and_cases(seeded, monkeypatch):
    p = Project.open(seeded["path"], readonly=True)
    try:
        def forbidden(*args, **kwargs):
            raise AssertionError("summary-only computed detail rows")

        monkeypatch.setattr(exports, "_fetch_text_map", forbidden)
        monkeypatch.setattr(exports, "_build_cases_rows", forbidden)
        monkeypatch.setattr(exports.queries_svc, "matrix_coding", forbidden)
        data = json.loads(exports.build_export(p, "json", config={
            "blocks": ["summary"],
            "excluded_source_ids": [seeded["src_a"]["item_id"]]}).data)
        assert data["summary"]["counts"]["coding_references"] == 1
        assert data["summary"]["counts"]["sources_coded"] == 1
        assert data["summary"]["counts"]["cases"] == 0
        assert data["summary"]["counts"]["memos"] == 0
    finally:
        p.close()


def test_export_malformed_and_legacy_matrix_errors_do_not_break_export(tmp_path):
    path = tmp_path / "bad-matrix.qlx"
    p = Project.create(path, "Bad Matrix")
    src = sources.add_text(p, "Source", "Alpha Beta")
    code = coding.create_code(p, "Code")
    coding.code_span(p, code["id"], src["item_id"], 0, 5)
    matrices.save(p, "Broken Descriptor",
                  config={"rows": [None], "columns": []},
                  data={"cells": []})
    broken_json = matrices.save(
        p, "Broken JSON", config={"rows": [], "columns": []},
        data={"cells": []})
    matrices.save(
        p, "Infinite Count",
        config={"rows": [], "columns": [], "count": float("inf")},
        data={"cells": []})
    p.execute("UPDATE matrices SET config = '{broken' WHERE item_id = ?",
              (broken_json["item_id"],))
    p.commit()
    p.close()
    p = Project.open(path, readonly=True)
    try:
        data = json.loads(exports.build_export(p, "json").data)
        assert len(data["extracts"]) == 1
        assert len(data["matrices"]) == 3
        assert all(m.get("error") for m in data["matrices"])
        assert any("unsupported matrix count" in m["error"]
                   for m in data["matrices"])
        client = TestClient(create_app(path))
        r = client.post("/api/v1/exports", json={"format": "json"})
        assert r.status_code == 200, r.text
    finally:
        p.close()


def test_project_backup_protection_cleanup_and_qdpx_loss_order(tmp_path, monkeypatch):
    seeded = _seed(tmp_path / "backup-qdpx.qlx")
    path = seeded["path"]
    p = Project.open(path, readonly=True)
    try:
        with pytest.raises(ValueError):
            p.backup(path)
        good_bak = tmp_path / "good.backup.qlx"
        p.backup(good_bak)
        restored_check = Project.open(good_bak, readonly=True)
        try:
            assert restored_check.self_check()["ok"] is True
        finally:
            restored_check.close()

        import qualix.db as db_mod
        real_connect = db_mod.sqlite3.connect

        def fail_ro_connect(*args, **kwargs):
            if "mode=ro" in str(args[0] if args else "") and kwargs.get("uri"):
                raise sqlite3.OperationalError("simulated connect failure")
            return real_connect(*args, **kwargs)

        monkeypatch.setattr(db_mod.sqlite3, "connect", fail_ro_connect)
        bad_dest = tmp_path / "bad.backup.qlx"
        with pytest.raises(sqlite3.OperationalError):
            db_mod.backup_database(path, bad_dest)
        assert not bad_dest.exists()
        assert not list(tmp_path.glob("bad.backup.qlx.*.tmp"))
        monkeypatch.setattr(db_mod.sqlite3, "connect", real_connect)

        from qualix.services import qdpx as qdpx_mod
        out = tmp_path / "loss-order.qdpx"
        loss = tmp_path / "loss-order-loss.json"
        real_zip = qdpx_mod.zipfile.ZipFile

        def broken_zip(*args, **kwargs):
            raise OSError("simulated zip failure")

        monkeypatch.setattr(qdpx_mod.zipfile, "ZipFile", broken_zip)
        with pytest.raises(OSError):
            qdpx_mod.export_qdpx(p, out, loss_report_path=loss)
        assert not out.exists() and not loss.exists()
        monkeypatch.setattr(qdpx_mod.zipfile, "ZipFile", real_zip)
        qdpx_mod.export_qdpx(p, out, loss_report_path=loss)
        assert out.exists() and loss.exists()

        out2 = tmp_path / "loss-order-replace.qdpx"
        loss2 = tmp_path / "loss-order-replace.json"
        real_replace = qdpx_mod.os.replace

        def failed_replace(*args, **kwargs):
            raise OSError("simulated replace failure")

        monkeypatch.setattr(qdpx_mod.os, "replace", failed_replace)
        with pytest.raises(OSError):
            qdpx_mod.export_qdpx(p, out2, loss_report_path=loss2)
        assert not out2.exists() and not loss2.exists()
        assert not list(tmp_path.glob("loss-order-replace.qdpx.*.tmp"))
        monkeypatch.setattr(qdpx_mod.os, "replace", real_replace)
        if os.name == "nt":
            alias_out = tmp_path / "alias-main.qdpx"
            alias_loss = Path("\\\\?\\" + str(alias_out.resolve()))
            with pytest.raises(ValueError, match="must differ"):
                qdpx_mod.export_qdpx(p, alias_out, loss_report_path=alias_loss)
            assert not alias_out.exists()
    finally:
        p.close()


def test_legacy_import_duplicate_region_id_keeps_first_owner(tmp_path):
    from qualix.importers.legacy_project import import_legacy_export
    fixture = Path(__file__).parent / "fixtures" / "sample_project_export.json"
    if not fixture.is_file():
        pytest.skip("local-only fixture sample_project_export.json not present")
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    by_item = {str(i.get("Id")).strip("{}").lower(): i for i in payload["items"]}
    regions = [dict(r) for r in payload["regions"]]
    reg = next(r for r in regions if r.get("Item_Id") and r.get("PlainText"))
    owner_a = str(reg["Item_Id"]).strip("{}").lower()
    source_b = next(
        str(src["Item_Id"]).strip("{}").lower()
        for src in payload["sources"]
        if str(src["Item_Id"]).strip("{}").lower() != owner_a
        and by_item.get(str(src["Item_Id"]).strip("{}").lower(), {}).get("TypeId") == 2)
    code_id = next(i for i in payload["items"] if i.get("TypeId") == 16)["Id"]
    dup = dict(reg)
    dup["Item_Id"] = source_b
    dup["PlainText"] = "duplicate region text from another source"
    regions.append(dup)
    new_ref = dict(payload["coding_references"][0])
    new_ref.update({
        "Id": "22222222-2222-2222-2222-222222222222",
        "Node_Item_Id": code_id,
        "Source_Item_Id": source_b,
        "CompoundSourceRegion_Id": reg["Id"],
        "ReferenceTypeId": 0,
        "StartX": 0,
        "LengthX": 5,
    })
    payload2 = dict(payload)
    payload2["regions"] = regions
    payload2["coding_references"] = list(payload["coding_references"]) + [new_ref]
    path = tmp_path / "dup-region.qlx"
    p = Project.create(path, "Duplicate Region")
    import_legacy_export(p, payload2)
    try:
        row = p.query_one(
            "SELECT region_id FROM coding_references WHERE id = ?",
            ("22222222-2222-2222-2222-222222222222",))
        assert row is not None and row["region_id"] is None
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_export_pdf_unicode_blocks_api_cli_and_openapi(seeded, tmp_path):
    import io as _io
    from pypdf import PdfReader
    from typer.testing import CliRunner
    from qualix.cli import app as cli_app

    path = seeded["path"]
    p = Project.open(path, readonly=True)
    try:
        result = exports.build_export(p, "pdf")
        assert result.format == "pdf"
        assert result.media_type == "application/pdf"
        assert result.filename.endswith(".pdf")
        assert result.data.startswith(b"%PDF-")
        reader = PdfReader(_io.BytesIO(result.data))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        assert "Export Study" in text
        assert "Codebook" in text and "Fishing" in text
        assert "Extracts" in text and "fishing" in text
        assert "Memo 1" in text and "AI Use Statement" in text
        assert "Page 1" in text
        # Excluded blocks are absent, and redacted/masked exports use the same
        # prepared data as every other format.
        only_summary = exports.build_export(
            p, "pdf", config={"blocks": ["summary"]})
        only_text = "\n".join(
            page.extract_text() or ""
            for page in PdfReader(_io.BytesIO(only_summary.data)).pages)
        assert "Project Summary" in only_text
        assert "Codebook" not in only_text
    finally:
        p.close()
    try:
        client = TestClient(create_app(path))
        formats = client.get("/api/v1/exports/formats").json()["formats"]
        assert any(f["format"] == "pdf" for f in formats)
        r = client.post("/api/v1/exports", json={"format": "pdf",
                                                  "config": {"blocks": ["summary"]}})
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("application/pdf")
        assert 'filename="Export_Study.pdf"' in r.headers["content-disposition"]
        assert r.headers["cache-control"] == "no-store"
        assert r.content.startswith(b"%PDF-")
        spec = client.get("/api/v1/openapi.json").json()["paths"][
            "/api/v1/exports"]["post"]
        assert "application/pdf" in spec["responses"]["200"]["content"]
        assert "pdf" in spec["requestBody"]["content"]["application/json"][
            "schema"]["properties"]["format"]["enum"]
        out = tmp_path / "report.pdf"
        res = CliRunner().invoke(cli_app, [
            "--project", str(path), "--json", "export",
            "--format", "pdf", "--out", str(out)])
        assert res.exit_code == 0, res.output
        assert out.read_bytes().startswith(b"%PDF-")
    finally:
        try:
            p.close()
        except Exception:
            pass


def test_logbook_pdf_export_api_cli_and_unicode(tmp_path):
    import io as _io
    from qualix.services import logbook
    from pypdf import PdfReader
    from typer.testing import CliRunner
    from qualix.cli import app as cli_app

    path = tmp_path / "log-pdf.qlx"
    p = Project.create(path, "Log PDF 研究")
    try:
        logbook.create_entry(
            p, title="决策记录 café", body="Alice 中文 body",
            tags=["方法"], occurred_at="2026-04-05")
        data, media, filename = logbook.export_logbook(p, "pdf")
        assert media == "application/pdf" and filename == "logbook.pdf"
        assert data.startswith(b"%PDF-")
        text = "\n".join(
            page.extract_text() or ""
            for page in PdfReader(_io.BytesIO(data)).pages)
        assert "Logbook" in text
        if "决策记录" not in text:
            assert "[U+51B3]" in text
        if "中文 body" not in text:
            assert "[U+4E2D]" in text
        if "方法" not in text:
            assert "[U+65B9]" in text
    finally:
        p.close()
    client = TestClient(create_app(path))
    r = client.get("/api/logbook/export?format=pdf")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/pdf")
    assert r.headers["cache-control"] == "no-store"
    assert r.content.startswith(b"%PDF-")
    spec = client.get("/api/v1/openapi.json").json()["paths"][
        "/api/v1/logbook/export"]["get"]
    enum = next(x for x in spec["parameters"]
                if x["name"] == "format")["schema"]["enum"]
    assert "pdf" in enum
    assert "application/pdf" in spec["responses"]["200"]["content"]
    out = tmp_path / "log.pdf"
    res = CliRunner().invoke(cli_app, [
        "--project", str(path), "--json", "logbook", "export",
        "--format", "pdf", "--out", str(out)])
    assert res.exit_code == 0, res.output
    assert out.read_bytes().startswith(b"%PDF-")


def test_export_pdf_wide_headers_unicode_emoji_and_consented_description(tmp_path):
    import io as _io
    from pypdf import PdfReader
    from qualix.services import pdf as pdf_svc, privacy

    # 63 sources -> 64-column Code x Document table; long header names; emoji;
    # and an unconsented participant referenced only in the project description.
    path = tmp_path / "pdf-wide.qlx"
    p = Project.create(
        path, "Wide PDF",
        description="Beta participant Casey Jones beta@example.org")
    try:
        sources_ids = []
        for i in range(63):
            name = (f"Interview_Participant_{i:04d}_" * 4) if i == 0 \
                else f"Source {i}"
            sources_ids.append(sources.add_text(p, name, "Some text " * 4)["item_id"])
        code = coding.create_code(p, "Discussion")["id"]
        coding.code_span(p, code, sources_ids[0], 0, 4)
        data = exports.build_export(p, "pdf").data
        assert data.startswith(b"%PDF-")
        text = "\n".join(
            page.extract_text() or ""
            for page in PdfReader(_io.BytesIO(data)).pages)
        assert "PDF" in text and "Discussion" in text
        emoji_pdf = pdf_svc.render_pdf(
            title="T 😀 and 研究",
            blocks=[{"type": "paragraph",
                     "text": "Hello 😀 研究 café [tag] & <x>"}])
        emoji_text = "\n".join(
            page.extract_text() or ""
            for page in PdfReader(_io.BytesIO(emoji_pdf)).pages)
        assert ("😀" in emoji_text or "[U+1F600]" in emoji_text)
        assert ("研究" in emoji_text
                or ("[U+7814]" in emoji_text and "[U+7A76]" in emoji_text))
        assert "[tag]" in emoji_text and "& <x>" in emoji_text
        rtl_pdf = pdf_svc.render_pdf(
            title="RTL", blocks=[{"type": "paragraph", "text": "العربية"}])
        rtl_text = "\n".join(
            page.extract_text() or ""
            for page in PdfReader(_io.BytesIO(rtl_pdf)).pages)
        if "العربية" in rtl_text:
            assert rtl_text.index("العربية") >= 0
        else:
            positions = [rtl_text.index(f"[U+{ord(ch):04X}]")
                         for ch in "العربية"]
            assert positions == sorted(positions)
        expanded = pdf_svc.render_pdf(
            title="Expanded",
            blocks=[{"type": "table", "headers": ["A"],
                     "rows": [["मराठी " * 200]]}])
        assert expanded.startswith(b"%PDF-")

        # Consented export excludes analysis-only participant data even when
        # it appears in project description; same guard applies to all formats.
        privacy.create_consent(
            p, participant_code="P01", participant_name="Casey Jones",
            contact="beta@example.org", purposes=["analysis"],
            source_ids=[sources_ids[0]])
        consented = exports.build_export(p, "pdf", config={
            "blocks": ["extracts", "summary", "codebook"],
            "redaction": "consented", "title": "Safe export"}).data
        ctext = "\n".join(
            page.extract_text() or ""
            for page in PdfReader(_io.BytesIO(consented)).pages)
        assert "Casey Jones" not in ctext
        assert "beta@example.org" not in ctext
        assert "Some text" not in ctext
        for fmt in ("md", "html", "json"):
            body = exports.build_export(p, fmt, config={
                "blocks": ["summary"], "redaction": "consented"}).data
            blob = body.decode("utf-8")
            assert "Casey Jones" not in blob and "beta@example.org" not in blob
        classic = (Path(__file__).resolve().parents[1] /
                   "src/qualix/web/static/index.html").read_text(encoding="utf-8")
        assert 'value="pdf"' in classic
    finally:
        p.close()
