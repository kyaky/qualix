"""End-to-end use-case tests for the gap-fix batch.

These scenarios follow a researcher from ingestion through comparative
analysis, querying, privacy-safe sharing, QDPX exchange and audit checks.
"""

from __future__ import annotations

import io
import json
import zipfile

import pytest
from typer.testing import CliRunner

from qualix.cli import app as cli_app
from qualix.db import Project
from qualix.services import (
    annotations,
    audit,
    cases,
    coding,
    exports,
    memos,
    privacy,
    qdpx,
    queries,
    relations,
    saved_queries,
    share,
    sources,
)


def _odt_bytes() -> bytes:
    content = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
        "<office:body><office:text>"
        "<text:p>Quota notes from the field visit.</text:p>"
        "</office:text></office:body></office:document-content>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        zf.writestr("content.xml", content)
    return buf.getvalue()


def test_use_case_researcher_full_project(tmp_path):
    """One researcher: mixed-format import -> cases/attributes -> matrix ->
    saved QQL -> PII scan -> masked share -> QDPX round trip -> audit verify."""
    p = Project.create(tmp_path / "study.qlx", "Estuary Fisheries Study")
    try:
        # 1. Mixed-format ingestion (HTML, RTF, ODT, CSV dataset).
        html = tmp_path / "web.html"
        html.write_text(
            "<html><head><title>Estuary News</title></head><body>"
            "<h1>River pollution</h1><p>The community discussed quotas.</p>"
            "</body></html>", encoding="utf-8")
        rtf = tmp_path / "interview.rtf"
        rtf.write_bytes(b"{\\rtf1\\ansi{\\fonttbl{\\f0 Arial;}}Hello from RTF.\\par}")
        odt = tmp_path / "notes.odt"
        odt.write_bytes(_odt_bytes())
        csv_path = tmp_path / "survey.csv"
        csv_path.write_text(
            "Participant,Group\nKen,Fishing\nWanda,Fishing\nHelen,Tourism\n",
            encoding="utf-8")

        html_src = sources.import_file(p, html)
        rtf_src = sources.import_file(p, rtf)
        odt_src = sources.import_file(p, odt)
        csv_src = sources.import_file(p, csv_path)
        assert sources.get_text(p, html_src["item_id"]).splitlines()[0] == "River pollution"
        assert html_src["metadata"]["html_title"] == "Estuary News"
        assert sources.get_text(p, rtf_src["item_id"]) == "Hello from RTF."
        assert "Quota notes" in sources.get_text(p, odt_src["item_id"])
        assert csv_src["metadata"]["headers"] == ["Participant", "Group"]
        assert csv_src["metadata"]["row_count"] == 3

        # 2. Interview source, coding, case + attribute + relationship link.
        src = sources.add_text(
            p, "Ken interview",
            "Call me at +1 555-123-4567. The quota changed after the storm.")
        quota = coding.create_code(p, "Quota")["id"]
        storm = coding.create_code(p, "Storm")["id"]
        quota_span = "The quota changed after the storm."
        coding.code_span(p, quota, src["item_id"],
                         sources.get_text(p, src["item_id"]).index(quota_span),
                         len(quota_span))
        # A second span that ends in the middle of the phone number.
        phone_ref = coding.code_span(
            p, storm, src["item_id"], 0, sources.get_text(p, src["item_id"]).index("555"))

        cls = cases.create_classification(p, "Participant")
        attr = cases.create_attribute(p, cls["id"], "Group", data_type="text")
        case = cases.create_case(p, "Ken Nakamura")
        cases.set_value(p, attr["id"], case["id"], "Fishing")
        relations.create_relationship(p, case["id"], src["item_id"], name="source")

        # 3. Code x case-attribute matrix is no longer silently zero.
        matrix = queries.matrix_coding(
            p,
            rows=[{"kind": "code", "id": quota}],
            columns=[{"kind": "attribute_value", "attribute_id": attr["id"],
                      "value": "Fishing"}],
            count="references",
        )
        assert matrix["cells"] == [[1]]

        # 4. Saved coding and QQL queries both return rendered segments.
        coding_q = saved_queries.create_query(
            p, name="Quota quotes", query_type="coding",
            criteria={"criteria": {"code_id": quota}})
        qql_q = saved_queries.create_query(
            p, name="Quota OR storm", query_type="qql",
            criteria={"expression": 'code("Quota") OR code("Storm")'})
        run_coding = saved_queries.run_query(p, coding_q["item_id"])
        run_qql = saved_queries.run_query(p, qql_q["item_id"])
        assert run_coding["total"] == 1
        assert run_coding["result"]["sources"][0]["segments"][0]["text"] == quota_span
        assert run_qql["total"] == 2
        assert run_qql["result"]["result"]["total_segments"] == 2

        # 5. PII scan covers sources, unlinked memos and annotations.
        memo = memos.create(p, "Private note", "Phone +1 555-123-4567")
        annotations.create(p, src["item_id"], "Email contact: jane@example.org",
                           start_x=0, length_x=4)
        scan = privacy.scan_pii(p)
        assert scan["sources_scanned"] == 5
        assert scan["memos_scanned"] == 1
        assert scan["annotations_scanned"] == 1
        assert any(f["kind"] == "email" and f["item_type"] == "annotation"
                   for f in scan["findings"])
        assert any(f["kind"] == "phone" and f["item_id"] == memo["item_id"]
                   for f in scan["findings"])

        # 6. Masked export/share must not leak truncated PII or the case name.
        privacy.create_consent(
            p, participant_code="P01", participant_name="Ken Nakamura",
            purposes=["analysis", "quotation", "sharing"],
            source_ids=[src["item_id"]])
        data = json.loads(exports.build_export(
            p, "json", config={"blocks": ["extracts"], "redaction": "masked"}).data)
        by_ref = {e["reference_id"]: e for e in data["extracts"]}
        assert by_ref[quota_ref_id(p, quota, src["item_id"])]["quote"] == quota_span
        assert "555" not in by_ref[phone_ref["id"]]["quote"]
        assert "[phone]" in by_ref[phone_ref["id"]]["quote"]
        blob = json.dumps(data)
        assert "Ken" not in blob and "Nakamura" not in blob
        share_html = share.build_share(p, "html", redaction="masked").data.decode("utf-8")
        assert "555-123" not in share_html
        assert "Ken Nakamura" not in share_html

        # 7. QDPX round-trip into a fresh project; guard repeated import.
        qpath = tmp_path / "study.qdpx"
        qdpx.export_qdpx(p, qpath)
        fresh = Project.create(tmp_path / "fresh.qlx", "Imported")
        try:
            first = qdpx.import_qdpx(fresh, qpath)
            assert first["codes"] == 2
            assert first["sources"] >= 5
            assert first["coding_references"] == 2
            before = {
                "codes": len(fresh.query("SELECT id FROM items WHERE type='code'")),
                "sources": len(sources.list_sources(fresh)),
            }
            with pytest.raises(ValueError, match="not empty"):
                qdpx.import_qdpx(fresh, qpath)
            again = qdpx.import_qdpx(fresh, qpath, merge=True, duplicate_policy="skip")
            assert again["codes"] == 0 and again["sources"] == 0
            assert again["skipped"]["codes"] >= 2
            assert len(fresh.query("SELECT id FROM items WHERE type='code'")) == before["codes"]
            assert audit.verify_chain(fresh)["ok"] is True
        finally:
            fresh.close()

        # 8. Audit chain remains valid after the whole workflow.
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def quota_ref_id(project: Project, code_id: str, source_id: str) -> str:
    row = project.query_one(
        "SELECT id FROM coding_references WHERE code_id = ? AND source_id = ? "
        "ORDER BY start_x LIMIT 1", (code_id, source_id))
    assert row is not None
    return row["id"]


def test_use_case_cli_workflow_with_friendly_errors(tmp_path):
    """CLI path: init -> import RTF -> add code -> code span -> export ->
    friendly bad import -> audit verify."""
    project_path = tmp_path / "cli-study.qlx"
    rtf = tmp_path / "interview.rtf"
    rtf.write_bytes(b"{\\rtf1\\ansi Community trust matters.\\par}")
    bad = tmp_path / "broken.pdf"
    bad.write_bytes(b"%PDF-1.7\nnot a pdf")
    runner = CliRunner()

    def run(*args):
        return runner.invoke(cli_app, ["--project", str(project_path), "--json", *args],
                             catch_exceptions=False)

    res = run("init", str(project_path), "--title", "CLI Study")
    assert res.exit_code == 0, res.output
    res = run("import", str(rtf))
    assert res.exit_code == 0, res.output
    imported = json.loads(res.output)
    assert imported["name"] == "interview.rtf"
    res = run("add-code", "Trust")
    assert res.exit_code == 0, res.output
    res = run("code", "Trust", "interview.rtf", "0", "9")
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["coded_text"] == "Community"

    rejected = run("import", str(bad))
    assert rejected.exit_code == 1
    assert "could not read PDF" in rejected.output
    assert "Traceback" not in rejected.output

    out = tmp_path / "export.json"
    res = run("export", "--format", "json", "--out", str(out))
    assert res.exit_code == 0, res.output
    assert out.exists()
    data = json.loads(out.read_text(encoding="utf-8"))
    assert any(e["quote"] == "Community" for e in data["extracts"])

    res = run("audit-verify")
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["ok"] is True

    # Export/import QDPX CLI with a bad file leaves no orphan project.
    qdpx_path = tmp_path / "cli.qdpx"
    res = run("export-qdpx", str(qdpx_path))
    assert res.exit_code == 0, res.output
    orphan = tmp_path / "orphan.qlx"
    res = runner.invoke(
        cli_app, ["--project", str(orphan), "--json", "import-qdpx", str(bad)],
        catch_exceptions=False)
    assert res.exit_code == 1
    assert not orphan.exists()

    dst = tmp_path / "dst-cli.qlx"
    res = runner.invoke(
        cli_app, ["--project", str(dst), "--json", "import-qdpx", str(qdpx_path)],
        catch_exceptions=False)
    assert res.exit_code == 0, res.output
