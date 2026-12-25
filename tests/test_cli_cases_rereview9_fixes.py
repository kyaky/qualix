"""Regression tests for CLI-cases rereview9 findings."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from qualix.cli import app as cli_app
from qualix.db import Project
from qualix.services import (
    cases,
    coding,
    datasets,
    exports,
    items,
    memos,
    privacy,
    queries,
    relations,
    sources,
)


def _invoke(path, *args):
    return CliRunner().invoke(
        cli_app, ["--project", str(path), "--json", *args],
        catch_exceptions=False)


def _json(path, *args):
    res = _invoke(path, *args)
    assert res.exit_code == 0, res.output
    return json.loads(res.output)


def _plan(layout="per_response", diag="text", template="{identifier}"):
    col = {"ordinal": 1, "role": "classifying", "data_type": diag,
           "attribute_name": "Diagnosis"}
    return {
        "name": "Survey", "layout": layout, "id_column": 0,
        "case_policy": "create_or_link", "case_name_template": template,
        "classification": {"name": "Respondents", "kind": "case"},
        "columns": [
            {"ordinal": 0, "role": "classifying",
             "attribute_name": "ID"},
            col,
            {"ordinal": 2, "role": "codable", "question_text": "Comment"},
        ],
    }


def _import(path, data, plan):
    p = Project.open(path)
    try:
        res = datasets.import_survey(p, data, "s.csv", plan,
                                     expected_privacy_revision=0)
        return res
    finally:
        p.close()


def test_multiline_per_question_answer_fully_removed(tmp_path):
    path = tmp_path / "multiline.qlx"
    Project.create(path, "Multiline").close()
    p = Project.open(path)
    try:
        plan = {
            "name": "Survey", "layout": "per_question", "id_column": 0,
            "case_policy": "create_or_link",
            "classification": {"name": "Respondents", "kind": "case"},
            "columns": [
                {"ordinal": 0, "role": "classifying",
                 "attribute_name": "ID"},
                {"ordinal": 1, "role": "codable", "question_text": "Comment"},
            ]}
        res = datasets.import_survey(
            p,
            b'ID,Comment\nAlice Walker,"first\n\nprivate second paragraph"\n'
            b'Bea,other answer\n', "s.csv", plan,
            expected_privacy_revision=0)
        rows = res["rows"]
        consent = privacy.create_consent(
            p, participant_code="P03", purposes=["analysis"])
        privacy.link_cases(p, consent["id"], [rows[0]["case_id"]])
    finally:
        p.close()
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, consent["id"])
        text = p.query_one(
            "SELECT s.plain_text FROM sources s JOIN items i "
            "ON i.id = s.item_id WHERE i.name LIKE 'Comment%'")["plain_text"]
        assert "Alice Walker" not in text
        assert "first" not in text
        assert "private second paragraph" not in text
        assert "Bea" in text and "other answer" in text
    finally:
        p.close()


def test_single_layout_anchor_and_bytes_exclude_withdrawn_row(tmp_path):
    path = tmp_path / "single.qlx"
    Project.create(path, "Single").close()
    res = _import(path, b"ID,Diagnosis,Comment\n"
                        b"Alice Walker,rare,my secret answer\n"
                        b"Bea,flu,other answer\n",
                  _plan(layout="single"))
    rows = res["rows"]
    anchor = res["dataset"]["source_id"]
    p = Project.open(path)
    try:
        consent = privacy.create_consent(
            p, participant_code="P03", purposes=["analysis"])
        privacy.link_cases(p, consent["id"], [rows[0]["case_id"]])
    finally:
        p.close()
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, consent["id"])
        text = p.scalar("SELECT plain_text FROM sources WHERE item_id = ?",
                        (anchor,))
        assert "Alice Walker" not in text
        assert "my secret answer" not in text
        assert "Bea" in text and "other answer" in text
        blob = sources.get_content(p, anchor) or b""
        blob_text = blob.decode("utf-8-sig")
        assert "Alice Walker" not in blob_text
        assert "my secret answer" not in blob_text
        assert "Bea" in blob_text
    finally:
        p.close()


def test_case_only_withdrawal_purges_linked_memo(tmp_path):
    path = tmp_path / "linked-memo.qlx"
    Project.create(path, "Linked memo").close()
    res = _import(path, b"ID,Diagnosis,Comment\n"
                        b"Alice Walker,rare,secret answer\n", _plan())
    rows = res["rows"]
    p = Project.open(path)
    try:
        memo = memos.create(p, "Memo", "Alice Walker said secret answer")
        relations.link_memo(p, memo["item_id"], rows[0]["source_id"])
        consent = privacy.create_consent(
            p, participant_code="P03", purposes=["analysis"])
        privacy.link_cases(p, consent["id"], [rows[0]["case_id"]])
    finally:
        p.close()
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, consent["id"])
        assert p.query_one("SELECT 1 FROM items WHERE id = ?",
                           (memo["item_id"],)) is None
        blob = json.dumps([dict(r) for r in p.query(
            "SELECT * FROM event_log")], default=str)
        assert "secret answer" not in blob
    finally:
        p.close()


def test_masked_sheet_keeps_identifier_after_anchor_deleted_split_delete(tmp_path):
    path = tmp_path / "hist-mask.qlx"
    Project.create(path, "Hist mask").close()
    res = _import(path, b"ID,Diagnosis,Comment\n"
                        b"Alice Walker,flu,answer\n",
                  _plan(template="{identifier} - Survey"))
    rows = res["rows"]
    anchor = res["dataset"]["source_id"]
    p = Project.open(path)
    try:
        items.delete(p, anchor)
    finally:
        p.close()
    _json(path, "case", "split", rows[0]["case_id"], "--name", "Copy")
    _json(path, "case", "delete", rows[0]["case_id"], "--yes")
    out = tmp_path / "masked.csv"
    _json(path, "classification", "sheet-export", "Respondents", str(out),
          "--redaction", "masked")
    text = out.read_text(encoding="utf-8-sig")
    assert "Alice Walker" not in text, text
    assert "flu" in text


def _shared(path):
    p = Project.create(path, "Shared")
    s = sources.add_text(p, "S", "0123456789")["item_id"]
    q = coding.create_code(p, "Q")["id"]
    cls = cases.create_classification(p, "P")
    g = cases.create_attribute(p, cls["id"], "G", data_type="single_select")
    for opt in ("A", "B"):
        cases.add_attribute_option(p, g["id"], opt)
    d = cases.create_attribute(p, cls["id"], "Diagnosis", data_type="text")
    ken = cases.create_case(p, "Ken")["id"]
    tom = cases.create_case(p, "Tom")["id"]
    cases.set_value(p, g["id"], ken, "A")
    cases.set_value(p, g["id"], tom, "B")
    cases.set_value(p, d["id"], tom, "private diagnosis")
    cases.link_sources(p, ken, [s], link_kind="whole")
    cases.link_sources(p, tom, [s], link_kind="whole")
    coding.assign_reference(p, q, s, 0, 3)
    p.close()
    return {"s": s, "q": q, "g": g["id"], "ken": ken, "tom": tom}


def test_case_scoped_export_only_includes_scoped_case_attributes(tmp_path):
    path = tmp_path / "case-scope.qlx"
    ids = _shared(path)
    p = Project.open(path)
    try:
        data = exports.build_export_data(p, config={
            "blocks": ["cases"], "scope_ids": [ids["ken"]]})
        names = {r["case_name"] for r in data["cases"]}
        assert names == {"Ken"}, names
        blob = json.dumps(data, default=str)
        assert "private diagnosis" not in blob
    finally:
        p.close()


def test_masked_memo_export_respects_case_span(tmp_path):
    path = tmp_path / "memo-scope.qlx"
    p = Project.create(path, "Memo scope")
    mem = memos.create(p, "Field memo", "yes private answer")
    ken = cases.create_case(p, "Ken")
    cases.link_sources(p, ken["id"], [mem["item_id"]], link_kind="span",
                       spans=[{"start_x": 0, "length_x": 3}])
    try:
        data = exports.build_export_data(p, config={
            "blocks": ["memos"], "scope_ids": [ken["id"]],
            "redaction": "masked"})
        memo_rows = data.get("memos") or []
        text_blob = " ".join(r.get("text", "") for r in memo_rows)
        assert "private answer" not in text_blob
        assert "yes" in text_blob
    finally:
        p.close()


def test_partial_withdrawal_keeps_retained_survey_row_and_attribute(tmp_path):
    path = tmp_path / "partial-survey.qlx"
    Project.create(path, "Partial survey").close()
    res = _import(path, b"ID,Diagnosis,Comment\n"
                        b"Alice Walker,rare,secret answer\n", _plan())
    rows = res["rows"]
    case_id = rows[0]["case_id"]
    resp = rows[0]["source_id"]
    p = Project.open(path)
    try:
        other = sources.add_text(p, "Other", "other interview")["item_id"]
        cases.link_sources(p, case_id, [resp, other], link_kind="whole")
        consent = privacy.create_consent(
            p, participant_code="P04", purposes=["analysis"],
            source_ids=[other])
    finally:
        p.close()
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, consent["id"])
        ds = datasets.get_dataset(p, rows[0]["dataset_id"])
        assert [r["identifier"] for r in ds["rows"]] == ["Alice Walker"]
        assert p.query_one("SELECT 1 FROM items WHERE id = ?",
                           (resp,)) is not None
        vals = [r["value_text"] for r in p.query(
            "SELECT v.value_text FROM attribute_values v JOIN attributes a "
            "ON a.id = v.attribute_id WHERE a.name='Diagnosis'")]
        assert "rare" in vals
    finally:
        p.close()


def test_export_scope_intersection_excludes_unrelated_case(tmp_path):
    path = tmp_path / "intersect.qlx"
    ids = _shared(path)
    saved = _json(path, "crosstab", "--code", "Q", "--by-attribute", "G",
                  "--scope", "Ken", "--save", "M")
    assert saved["cells"] == [[1, 0]]
    p = Project.open(path)
    try:
        data = exports.build_export_data(p, config={
            "blocks": ["matrices"], "scope_ids": [ids["s"]]})
        assert data["matrices"][0]["cells"] == [[1, 0]], data["matrices"]
    finally:
        p.close()


def test_exclusion_only_matrix_export_keeps_distinct_references(tmp_path):
    path = tmp_path / "exclude-refs.qlx"
    p = Project.create(path, "Exclude refs")
    s = sources.add_text(p, "S", "0123456789")["item_id"]
    t = sources.add_text(p, "T", "unrelated")["item_id"]
    q = coding.create_code(p, "Q")["id"]
    cls = cases.create_classification(p, "P")
    g = cases.create_attribute(p, cls["id"], "G", data_type="single_select")
    cases.add_attribute_option(p, g["id"], "A")
    ken = cases.create_case(p, "Ken")["id"]
    cases.set_value(p, g["id"], ken, "A")
    cases.link_sources(p, ken, [s], link_kind="whole")
    coding.assign_reference(p, q, s, 0, 5)
    coding.assign_reference(p, q, s, 3, 5)
    p.close()
    saved = _json(path, "crosstab", "--code", "Q", "--by-attribute", "G",
                  "--save", "M")
    assert saved["cells"] == [[2]]
    p = Project.open(path)
    try:
        data = exports.build_export_data(p, config={
            "blocks": ["matrices"], "excluded_source_ids": [t]})
        assert data["matrices"][0]["cells"] == [[2]], data["matrices"]
    finally:
        p.close()


def test_export_saved_cases_metric_matrix(tmp_path):
    path = tmp_path / "cases-metric.qlx"
    ids = _shared(path)
    saved = _json(path, "crosstab", "--code", "Q", "--by-attribute", "G",
                  "--metric", "cases", "--save", "M")
    assert saved["cells"] == [[1, 1]]
    p = Project.open(path)
    try:
        data = exports.build_export_data(p, config={"blocks": ["matrices"]})
        assert data["matrices"][0]["cells"] == [[1, 1]], data["matrices"]
    finally:
        p.close()


def test_scoped_matrix_coefficients_count_logical_references(tmp_path):
    path = tmp_path / "coeff-frag.qlx"
    p = Project.create(path, "Coeff frag")
    s = sources.add_text(p, "S", "0123456789")["item_id"]
    q = coding.create_code(p, "Q")["id"]
    r = coding.create_code(p, "R")["id"]
    case = cases.create_case(p, "Ken")["id"]
    cases.link_sources(p, case, [s], link_kind="span",
                       spans=[{"start_x": 0, "length_x": 2},
                              {"start_x": 6, "length_x": 2}])
    coding.assign_reference(p, q, s, 0, 8)
    coding.assign_reference(p, r, s, 0, 2)
    p.close()
    p = Project.open(path)
    try:
        out = queries.matrix_coding(
            p, [{"kind": "code", "id": q}], [{"kind": "code", "id": r}],
            scope_ids=[case], coefficient="c")
        coeff = out["coefficients"][0][0]
        assert coeff["n1"] == 1 and coeff["n2"] == 1 and coeff["n12"] == 1, coeff
        assert coeff["c"] == 1.0, coeff
    finally:
        p.close()


def test_export_summary_respects_case_span_scope(tmp_path):
    path = tmp_path / "summary-scope.qlx"
    p = Project.create(path, "Summary scope")
    s = sources.add_text(p, "S", "0123456789")["item_id"]
    q = coding.create_code(p, "Q")["id"]
    ken = cases.create_case(p, "Ken")["id"]
    tom = cases.create_case(p, "Tom")["id"]
    cases.link_sources(p, ken, [s], link_kind="span",
                       spans=[{"start_x": 0, "length_x": 3}])
    cases.link_sources(p, tom, [s], link_kind="span",
                       spans=[{"start_x": 6, "length_x": 4}])
    coding.assign_reference(p, q, s, 6, 4)
    try:
        data = exports.build_export_data(p, config={
            "blocks": ["summary"], "scope_ids": [ken]})
        assert data["summary"]["counts"]["coding_references"] == 0, data["summary"]
        qrow = next(c for c in data["summary"]["codes"] if c["id"] == q)
        assert qrow["references"] == 0, qrow
    finally:
        p.close()
