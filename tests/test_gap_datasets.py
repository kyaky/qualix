"""GAP-INGEST-05: survey dataset inspection/import, undo and withdrawal."""

from __future__ import annotations

import io
import zipfile

import pytest

from qualix.db import Project
from qualix.services import audit, cases, coding, datasets, privacy, sources


CSV = (b"RespondentID,AgeGroup,Consent,Comment,Followup\n"
       b"P01,30-39,TRUE,Great service,More parks\n"
       b"P02,40-49,false,,Need transit\n"
       b"P03,50-59,Yes,Loved it,\n")


def _plan(**overrides):
    plan = {
        "name": "Estuary survey", "layout": "per_response", "id_column": 0,
        "case_policy": "create_or_link",
        "case_name_template": "{identifier} - Estuary survey",
        "classification": {"name": "Survey respondents", "kind": "case"},
        "columns": [
            {"ordinal": 0, "role": "classifying", "name": "RespondentID",
             "data_type": "text", "attribute_name": "Respondent ID"},
            {"ordinal": 1, "role": "classifying", "name": "AgeGroup",
             "data_type": "single_select", "choices": ["30-39", "40-49", "50-59"],
             "attribute_name": "Age Group"},
            {"ordinal": 2, "role": "classifying", "name": "Consent",
             "data_type": "boolean", "attribute_name": "Consent"},
            {"ordinal": 3, "role": "codable", "name": "Comment",
             "question_text": "What matters most?"},
            {"ordinal": 4, "role": "codable", "name": "Followup",
             "question_text": "Any other comment?"},
        ],
    }
    plan.update(overrides)
    return plan


def _minimal_xlsx(sheets: dict[str, list[list[str]]]) -> bytes:
    out = io.BytesIO()
    names = list(sheets)
    with zipfile.ZipFile(out, "w") as zf:
        wb_sheets = "".join(
            f'<sheet name="{name}" sheetId="{i + 1}" r:id="rId{i + 1}"/>'
            for i, name in enumerate(names))
        zf.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            f'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{wb_sheets}</sheets></workbook>')
        rels = "".join(
            f'<Relationship Id="rId{i + 1}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{i + 1}.xml"/>'
            for i in range(len(names)))
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'{rels}</Relationships>')
        for i, name in enumerate(names):
            rows_xml = []
            for r_idx, row in enumerate(sheets[name], 1):
                cells = []
                for c_idx, val in enumerate(row):
                    col = chr(ord("A") + c_idx)
                    cells.append(
                        f'<c r="{col}{r_idx}" t="inlineStr"><is><t>{val}</t></is></c>')
                rows_xml.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
            zf.writestr(
                f"xl/worksheets/sheet{i + 1}.xml",
                f'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(rows_xml)}</sheetData></worksheet>')
    return out.getvalue()


def test_inspect_csv_and_xlsx_infers_columns_and_rows():
    preview = datasets.inspect_tabular(
        b"Name;Age\r\nAlice;30\r\nBob;40\r\n", "people.csv")
    assert preview["delimiter"] == ";"
    assert preview["row_count"] == 2
    assert [c["name"] for c in preview["columns"]] == ["Name", "Age"]
    assert preview["columns"][1]["inferred_type"] == "integer"
    assert preview["sample_rows"][0] == ["Alice", "30"]
    xlsx = _minimal_xlsx({
        "First": [["ID", "Flag"], ["P1", "yes"]],
        "Responses": [["ID", "Comment"], ["P1", "Hello"], ["P2", "World"]],
    })
    preview2 = datasets.inspect_tabular(xlsx, "survey.xlsx", sheet="Responses")
    assert preview2["sheet"] == "Responses"
    assert preview2["sheets"] == ["First", "Responses"]
    assert preview2["row_count"] == 2
    assert preview2["columns"][1]["name"] == "Comment"
    with pytest.raises(ValueError, match="worksheet not found"):
        datasets.inspect_tabular(xlsx, "survey.xlsx", sheet="Missing")
    with pytest.raises(ValueError, match="could not decode"):
        datasets.inspect_tabular(b"\xff\xfe\xff", "x.csv", encoding="utf-8")
    # Explicit encoding override for non-UTF-8 content.
    p3 = datasets.inspect_tabular("Name\nCafé\n".encode("cp1252"), "x.csv",
                                  encoding="cp1252")
    assert p3["columns"][0]["distinct_sample"] == ["Café"]


def test_import_survey_per_response_creates_cases_attributes_regions_and_spans(tmp_path):
    p = Project.create(tmp_path / "survey.qlx", "Survey")
    try:
        result = datasets.import_survey(p, CSV, "survey.csv", _plan(),
                                        expected_privacy_revision=0)
        counts = result["counts"]
        assert counts["cases_created"] == 3
        assert counts["attributes_created"] == 3
        assert counts["sources_created"] == 3
        assert counts["regions_created"] == 4
        assert p.scalar("SELECT COUNT(*) FROM items WHERE type='case'") == 3
        case_names = {r["name"] for r in p.query(
            "SELECT name FROM items WHERE type='case'")}
        assert "P01 - Estuary survey" in case_names
        attrs = {r["name"]: dict(r) for r in p.query("SELECT * FROM attributes")}
        assert attrs["Age Group"]["data_type"] == "single_select"
        assert attrs["Consent"]["data_type"] == "boolean"
        assert p.scalar("SELECT COUNT(*) FROM attribute_options") == 3
        row = p.query_one(
            "SELECT i.id, s.plain_text FROM items i JOIN sources s ON s.item_id=i.id "
            "WHERE i.name='P01 - Estuary survey'")
        assert "What matters most?: Great service" in row["plain_text"]
        assert "Any other comment?: More parks" in row["plain_text"]
        regions = list(p.query(
            "SELECT * FROM regions WHERE source_id = ? ORDER BY start_x",
            (row["id"],)))
        assert [r["text"] for r in regions] == ["Great service", "More parks"]
        for reg in regions:
            assert reg["kind"] == "cell"
            assert row["plain_text"][reg["start_x"]:reg["start_x"] + reg["length_x"]] == reg["text"]
        ds = datasets.get_dataset(p, result["dataset"]["source_id"])
        assert ds["row_count"] == 3
        assert ds["column_count"] == 5
        assert len(ds["columns"]) == 5
        assert [r["identifier"] for r in ds["rows"]] == ["P01", "P02", "P03"]
        assert all(r["case_id"] and r["source_id"] for r in ds["rows"])
        # Anchor is metadata-only and contains no answers.
        anchor = sources.get(p, result["dataset"]["source_id"])
        assert anchor["has_content"] is False
        assert "Great service" not in anchor["plain_text"]
        # Whole import is one undo step and redo restores exact ids.
        audit.undo_last(p)
        assert p.scalar("SELECT COUNT(*) FROM items") == 0
        assert p.scalar("SELECT COUNT(*) FROM datasets") == 0
        assert p.scalar("SELECT COUNT(*) FROM attributes") == 0
        assert p.self_check()["ok"] is True
        audit.redo_last(p)
        assert p.scalar("SELECT COUNT(*) FROM dataset_rows") == 3
        assert p.scalar("SELECT COUNT(*) FROM regions WHERE kind='cell'") == 4
        assert p.self_check()["ok"] is True
        # A coding span inside a cell region works after redo.
        code = coding.create_code(p, "Service")
        coding.code_span(p, code["id"], row["id"], 0,
                         len("Great service"), region_id=regions[0]["id"])
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 1
    finally:
        p.close()


def test_survey_per_question_layout_and_single_layout(tmp_path):
    p = Project.create(tmp_path / "layouts.qlx", "Layouts")
    try:
        plan = _plan(layout="per_question")
        res = datasets.import_survey(p, CSV, "survey.csv", plan,
                                     expected_privacy_revision=0)
        assert res["counts"]["sources_created"] == 2
        assert res["counts"]["cases_created"] == 3
        ds = datasets.get_dataset(p, res["dataset"]["source_id"])
        codable_cols = [c for c in ds["columns"] if c["role"] == "codable"]
        assert all(c["source_id"] for c in codable_cols)
        assert all(r["source_id"] is None for r in ds["rows"])
        qsrc = p.query_one(
            "SELECT s.plain_text FROM sources s WHERE s.item_id = ?",
            (codable_cols[0]["source_id"],))
        assert "[P01] Great service" in qsrc["plain_text"]
        assert "[P02]" not in qsrc["plain_text"] or "Need transit" in qsrc["plain_text"]
        regions = list(p.query(
            "SELECT * FROM regions WHERE source_id = ? ORDER BY start_x",
            (codable_cols[0]["source_id"],)))
        assert {r["text"] for r in regions} == {"Great service", "Loved it"}
    finally:
        p.close()
    p2 = Project.create(tmp_path / "single.qlx", "Single")
    try:
        res = datasets.import_survey(p2, CSV, "survey.csv",
                                     _plan(layout="single", case_name_template="{identifier}"),
                                     expected_privacy_revision=0)
        ds = datasets.get_dataset(p2, res["dataset"]["source_id"])
        assert ds["layout"] == "single"
        assert res["counts"]["sources_created"] == 0
        anchor = sources.get(p2, res["dataset"]["source_id"])
        assert anchor["has_content"] is True
        assert sources.get_content(p2, res["dataset"]["source_id"]) == CSV
        assert "[Row 1]" in anchor["plain_text"]
        assert all(r["source_id"] is None for r in ds["rows"])
        assert p2.scalar("SELECT COUNT(*) FROM items WHERE type='case'") == 3
    finally:
        p2.close()


def test_survey_dry_run_validates_plan_and_row_errors(tmp_path):
    p = Project.create(tmp_path / "validate.qlx", "Validate")
    try:
        bad = _plan()
        bad["columns"] = [c for c in bad["columns"] if c["role"] != "codable"]
        with pytest.raises(ValueError, match="at least one codable"):
            datasets.import_survey(p, CSV, "survey.csv", bad,
                                   expected_privacy_revision=0)
        bad2 = _plan(id_column=None)
        with pytest.raises(ValueError, match="id_column is required"):
            datasets.import_survey(p, CSV, "survey.csv", bad2,
                                   expected_privacy_revision=0)
        dup = b"ID,Comment\nP1,a\nP1,b\n"
        plan = {"name": "Dup", "layout": "per_response", "id_column": 0,
                "duplicate_identifiers": "fail",
                "columns": [{"ordinal": 0, "role": "classifying"},
                            {"ordinal": 1, "role": "codable"}]}
        with pytest.raises(ValueError, match="duplicate identifiers"):
            datasets.import_survey(p, dup, "d.csv", plan,
                                   expected_privacy_revision=0)
        dry = datasets.import_survey(p, CSV, "survey.csv", _plan(), dry_run=True)
        assert dry["dry_run"] is True
        assert dry["counts"]["rows"] == 3
        assert p.scalar("SELECT COUNT(*) FROM items") == 0
        # Invalid typed values become warnings, not crashes.
        badvalues = b"ID,Age,Comment\nP1,not-a-number,ok\n"
        plan2 = {"name": "Bad values", "layout": "per_response", "id_column": 0,
                 "case_policy": "create_or_link",
                 "classification": {"name": "Survey respondents"},
                 "columns": [
                     {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                     {"ordinal": 1, "role": "classifying", "data_type": "number",
                      "attribute_name": "Age"},
                     {"ordinal": 2, "role": "codable"}]}
        res = datasets.import_survey(p, badvalues, "b.csv", plan2,
                                     expected_privacy_revision=0)
        assert any(w["code"] == "invalid_number" for w in res["warnings"])
        assert p.scalar("SELECT COUNT(*) FROM attribute_values") == 1
        plan2["strict_types"] = True
        with pytest.raises(ValueError, match="strict_types"):
            datasets.import_survey(p, badvalues, "b.csv", plan2,
                                   expected_privacy_revision=0)
    finally:
        p.close()


def test_survey_import_undo_and_withdrawal_purges_participant_rows(tmp_path):
    p = Project.create(tmp_path / "withdraw.qlx", "Withdraw")
    try:
        res = datasets.import_survey(p, CSV, "survey.csv", _plan(),
                                     expected_privacy_revision=0)
        ds = datasets.get_dataset(p, res["dataset"]["source_id"])
        row2 = next(r for r in ds["rows"] if r["identifier"] == "P02")
        consent = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"],
            source_ids=[row2["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
        assert sources.get(p, row2["source_id"]) is None
        assert p.scalar("SELECT COUNT(*) FROM dataset_rows") == 2
        assert p.scalar("SELECT COUNT(*) FROM dataset_rows WHERE identifier='P02'") == 0
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_values WHERE item_id = ?",
            (row2["case_id"],)) == 0
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_values WHERE item_id != ?",
            (row2["case_id"],)) > 0
        anchor = sources.get(p, res["dataset"]["source_id"])
        assert "Need transit" not in anchor["plain_text"]
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_survey_duplicate_attribute_names_and_existing_classification_reuse(tmp_path):
    p = Project.create(tmp_path / "reuse.qlx", "Reuse")
    try:
        cls = cases.create_classification(p, "Survey respondents", kind="case")
        cases.create_attribute(p, cls["id"], "Age Group", data_type="number")
        plan = _plan(columns=[
            {"ordinal": 0, "role": "classifying", "attribute_name": "Respondent ID"},
            {"ordinal": 1, "role": "classifying", "data_type": "number",
             "attribute_name": "Age Group"},
            {"ordinal": 2, "role": "classifying", "data_type": "text",
             "attribute_name": "Age Group"},
            {"ordinal": 3, "role": "codable", "question_text": "Q1"},
            {"ordinal": 4, "role": "codable", "question_text": "Q2"},
        ])
        data = b"ID,Age,Other,Comment,Followup\nP1,42,x,good,y\n"
        res = datasets.import_survey(p, data, "s.csv", plan,
                                     expected_privacy_revision=0)
        assert res["counts"]["attributes_reused"] == 1
        assert res["counts"]["cases_created"] == 1
        names = [r["name"] for r in p.query(
            "SELECT name FROM attributes ORDER BY ordinal")]
        assert names[0] == "Age Group"
        assert "Age Group (2)" in names
        assert any(w["code"] == "attribute_renamed" for w in res["warnings"])
        assert p.scalar("SELECT COUNT(*) FROM items WHERE type='classification'") == 1
        # Second import links existing cases rather than duplicating them.
        res2 = datasets.import_survey(p, data, "s.csv", plan,
                                      expected_privacy_revision=0)
        assert res2["counts"]["cases_linked"] == 1
        assert res2["counts"]["cases_created"] == 0
        assert p.scalar("SELECT COUNT(*) FROM items WHERE type='case'") == 1
    finally:
        p.close()


def test_survey_http_inspect_import_and_dataset_get(tmp_path):
    import json
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    path = tmp_path / "http-survey.qlx"
    p = Project.create(path, "HTTP Survey")
    p.close()
    client = TestClient(create_app(path))
    try:
        r = client.post(
            "/api/v1/imports/survey/inspect",
            files={"file": ("survey.csv", CSV, "text/csv")},
            data={"encoding": "utf-8"})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["row_count"] == 3
        assert data["columns"][1]["name"] == "AgeGroup"
        r = client.post(
            "/api/v1/imports/survey",
            files={"file": ("survey.csv", CSV, "text/csv")},
            data={"plan": json.dumps(_plan()), "dry_run": "true"})
        assert r.status_code == 200, r.text
        assert r.json()["dry_run"] is True
        r = client.post(
            "/api/v1/imports/survey",
            files={"file": ("survey.csv", CSV, "text/csv")},
            data={"plan": json.dumps(_plan()),
                  "expected_privacy_revision": "0"})
        assert r.status_code == 200, r.text
        source_id = r.json()["dataset"]["source_id"]
        r = client.get(f"/api/v1/datasets/{source_id}?limit=2&offset=0")
        assert r.status_code == 200, r.text
        ds = r.json()
        assert ds["row_count"] == 3
        assert ds["total_rows"] == 3
        assert ds["has_more"] is True
        assert len(ds["rows"]) == 2
        assert len(ds["columns"]) == 5
    finally:
        client.close()


def test_survey_cli_auto_plan_and_dry_run(tmp_path):
    import json
    from typer.testing import CliRunner
    from qualix.cli import app as cli_app

    path = tmp_path / "cli-survey.qlx"
    Project.create(path, "CLI Survey").close()
    csv_path = tmp_path / "survey.csv"
    csv_path.write_bytes(CSV)
    runner = CliRunner()
    res = runner.invoke(cli_app, ["--project", str(path), "--json",
                                  "import-survey", str(csv_path),
                                  "--auto-plan"])
    assert res.exit_code == 0, res.output
    generated = json.loads(res.output)
    assert generated["id_column"] == 0
    assert any(c["role"] == "codable" for c in generated["columns"])
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(_plan()), encoding="utf-8")
    res = runner.invoke(cli_app, ["--project", str(path), "--json",
                                  "import-survey", str(csv_path),
                                  "--plan", "@" + str(plan_path), "--dry-run"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["dry_run"] is True
    res = runner.invoke(cli_app, ["--project", str(path), "--json",
                                  "import-survey", str(csv_path),
                                  "--plan", str(plan_path)])
    assert res.exit_code == 0, res.output
    source_id = json.loads(res.output)["dataset"]["source_id"]
    res = runner.invoke(cli_app, ["--project", str(path), "--json",
                                  "dataset", "show", source_id])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["row_count"] == 3


def test_dataset_delete_anchor_source_case_and_attribute_undo(tmp_path):
    from qualix.services import items
    p = Project.create(tmp_path / "delete-undo.qlx", "Delete Undo")
    try:
        res = datasets.import_survey(p, CSV, "survey.csv", _plan(),
                                     expected_privacy_revision=0)
        anchor_id = res["dataset"]["source_id"]
        ds = datasets.get_dataset(p, anchor_id)
        row = ds["rows"][0]
        # Deleting a generated response source nulls dataset_rows.source_id
        # and undo restores the mapping.
        items.delete(p, row["source_id"])
        ds2 = datasets.get_dataset(p, anchor_id)
        first = next(r for r in ds2["rows"] if r["identifier"] == "P01")
        assert first["source_id"] is None
        audit.undo_last(p)
        first = next(r for r in datasets.get_dataset(p, anchor_id)["rows"]
                     if r["identifier"] == "P01")
        assert first["source_id"] == row["source_id"]
        # Deleting a case nulls dataset_rows.case_id and undo restores it.
        items.delete(p, row["case_id"])
        first = next(r for r in datasets.get_dataset(p, anchor_id)["rows"]
                     if r["identifier"] == "P01")
        assert first["case_id"] is None
        audit.undo_last(p)
        first = next(r for r in datasets.get_dataset(p, anchor_id)["rows"]
                     if r["identifier"] == "P01")
        assert first["case_id"] == row["case_id"]
        # Deleting the classification nulls attribute ids on dataset_columns
        # and undo restores both attributes and mappings.
        col_attr = next(c for c in ds["columns"] if c["attribute_id"])
        cls_id = p.scalar(
            "SELECT classification_id FROM attributes WHERE id = ?",
            (col_attr["attribute_id"],))
        items.delete(p, cls_id)
        col = next(c for c in datasets.get_dataset(p, anchor_id)["columns"]
                   if c["ordinal"] == col_attr["ordinal"])
        assert col["attribute_id"] is None
        audit.undo_last(p)
        col = next(c for c in datasets.get_dataset(p, anchor_id)["columns"]
                   if c["ordinal"] == col_attr["ordinal"])
        assert col["attribute_id"] == col_attr["attribute_id"]
        # Deleting the dataset anchor removes the mapping; undo restores it.
        items.delete(p, anchor_id)
        assert p.scalar("SELECT COUNT(*) FROM datasets") == 0
        audit.undo_last(p)
        assert p.scalar("SELECT COUNT(*) FROM datasets") == 1
        assert p.scalar("SELECT COUNT(*) FROM dataset_rows") == 3
        assert p.scalar("SELECT COUNT(*) FROM dataset_columns") == 5
        assert p.self_check()["ok"] is True
    finally:
        p.close()
