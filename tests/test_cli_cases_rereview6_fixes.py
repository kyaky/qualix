"""Regression tests for CLI-cases rereview6 findings."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from qualix.cli import app as cli_app
from qualix.db import Project, utcnow
from qualix.services import (
    cases,
    coding,
    datasets,
    exports,
    matrices,
    privacy,
    queries,
    sets,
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


def _plan(diag_type="text", template="{identifier}",
          choices=None, choices_inferred=False):
    col = {"ordinal": 1, "role": "classifying", "data_type": diag_type,
           "attribute_name": "Diagnosis"}
    if choices is not None:
        col["choices"] = list(choices)
        col["choices_inferred"] = choices_inferred
    return {
        "name": "Survey", "layout": "per_response", "id_column": 0,
        "case_name_template": template, "case_policy": "create_or_link",
        "classification": {"name": "Respondents", "kind": "case"},
        "columns": [
            {"ordinal": 0, "role": "classifying", "data_type": "text",
             "attribute_name": "ID"},
            col,
            {"ordinal": 2, "role": "codable", "data_type": "text"},
        ],
    }


def _import(path, data, plan):
    p = Project.open(path)
    try:
        ds = datasets.import_survey(p, data, "survey.csv", plan,
                                    expected_privacy_revision=0)
        rows = datasets.get_dataset(p, ds["dataset"]["source_id"])["rows"]
        return ds["dataset"]["source_id"], rows
    finally:
        p.close()


def _value_count(p, name, needle):
    return int(p.scalar(
        "SELECT COUNT(*) FROM attribute_values v JOIN attributes a "
        "ON a.id = v.attribute_id WHERE a.name = ? AND "
        "(v.value_text LIKE ? OR v.value_text = ?)",
        (name, f"%{needle}%", needle)) or 0)


# -- P0-1 edited-then-merged audit history --------------------------------

def test_edited_then_merged_survey_audit_history_is_redacted(tmp_path):
    path = tmp_path / "edited-merge.qlx"
    Project.create(path, "Edited merge").close()
    resp, rows = _import(
        path, b"ID,Diagnosis,Comment\nAnn,confidential,answer\n", _plan())
    ann = rows[0]["case_id"]
    _json(path, "case", "create", "Ken")
    _json(path, "case", "set", "Ann", "Diagnosis", "updated")
    _json(path, "case", "merge", "Ken", "Ann", "--yes")
    p = Project.open(path)
    try:
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[resp])
        privacy.withdraw_consent(p, consent["id"])
        leaked = int(p.scalar(
            "SELECT COUNT(*) FROM event_log WHERE detail LIKE '%confidential%' "
            "OR detail LIKE '%updated%'") or 0)
        assert leaked == 0, [dict(r) for r in p.query(
            "SELECT event_type, detail FROM event_log WHERE detail LIKE "
            "'%confidential%' OR detail LIKE '%updated%'")]
    finally:
        p.close()


# -- P0-2 short identifier scrub preserves UUID markers --------------------

def test_short_identifier_scrub_preserves_markers_and_final_withdrawal(tmp_path):
    path = tmp_path / "id4.qlx"
    Project.create(path, "ID four").close()
    resp, rows = _import(
        path, b"ID,Diagnosis,Comment\n4,confidential,answer\n", _plan())
    case_id = rows[0]["case_id"]
    p = Project.open(path)
    try:
        secret = sources.add_text(p, "Extra", "other text")["item_id"]
        cls_id = p.scalar(
            "SELECT classification_id FROM classifications_members "
            "WHERE item_id = ?", (case_id,))
        sensitive = cases.create_attribute(p, cls_id, "Sensitive",
                                           data_type="text")
        cases.set_value(p, sensitive["id"], case_id, "hidden secret")
        cases.link_sources(p, case_id, [secret], link_kind="whole")
    finally:
        p.close()
    _json(path, "case", "split", "4", "--name", "Copy")
    p = Project.open(path)
    try:
        consent_extra = privacy.create_consent(
            p, participant_code="P02", purposes=["sharing"],
            source_ids=[secret])
        consent_resp = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[resp])
    finally:
        p.close()
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, consent_resp["id"])
        for row in p.query(
                "SELECT id, props FROM items WHERE type = 'case'"):
            props = row["props"] or ""
            assert "[redacted]" not in props, props
            if "privacy_source_ids" in props:
                obj = json.loads(props)
                assert all(len(x) >= 30 for x in
                           (obj.get("privacy_source_ids") or []))
    finally:
        p.close()
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, consent_extra["id"])
        remaining = p.query("SELECT id FROM items WHERE type = 'case'")
        assert remaining == [], [dict(r) for r in remaining]
        assert _value_count(p, "Sensitive", "hidden secret") == 0
    finally:
        p.close()


# -- P0-3 masked sheet after split + delete original -----------------------

def test_masked_sheet_keeps_identifier_pseudonym_after_split_delete(tmp_path):
    path = tmp_path / "split-mask.qlx"
    Project.create(path, "Split mask").close()
    _resp, rows = _import(
        path, b"ID,Diagnosis,Comment\nAlice Walker,flu,answer\n",
        _plan(template="{identifier} - Estuary survey"))
    source_case_id = rows[0]["case_id"]
    _json(path, "case", "split", source_case_id, "--name", "Copy")
    _json(path, "case", "delete", source_case_id, "--yes")
    out = tmp_path / "masked.csv"
    _json(path, "classification", "sheet-export", "Respondents", str(out),
          "--redaction", "masked")
    text = out.read_text(encoding="utf-8-sig")
    assert "Alice Walker" not in text, text
    assert "flu" in text


# -- P0-4 direct case-consent withdrawal purges survey metadata -----------

def test_direct_case_consent_withdrawal_purges_survey_metadata(tmp_path):
    path = tmp_path / "case-only.qlx"
    Project.create(path, "Case only").close()
    _resp, rows = _import(
        path,
        b"ID,Diagnosis,Comment\nAlice Walker,rare-disorder,answer\n",
        _plan(diag_type="single_select"))
    case_id = rows[0]["case_id"]
    response_source = rows[0]["source_id"]
    p = Project.open(path)
    try:
        anchor = p.scalar("SELECT source_id FROM datasets LIMIT 1")
        consent = privacy.create_consent(
            p, participant_code="P03", purposes=["analysis"])
        privacy.link_cases(p, consent["id"], [case_id])
    finally:
        p.close()
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, consent["id"])
        ds = datasets.get_dataset(p, anchor)
        assert all(r["identifier"] != "Alice Walker" for r in ds["rows"])
        assert p.query_one(
            "SELECT 1 FROM items WHERE id = ?", (response_source,)) is None
        remaining_opts = [r["label"] for r in p.query(
            "SELECT ao.label FROM attribute_options ao JOIN attributes a "
            "ON a.id = ao.attribute_id WHERE a.name = 'Diagnosis'")]
        assert "rare-disorder" not in remaining_opts
        leaked = int(p.scalar(
            "SELECT COUNT(*) FROM event_log WHERE detail LIKE "
            "'%rare-disorder%' OR detail LIKE '%Alice Walker%'") or 0)
        assert leaked == 0
    finally:
        p.close()


# -- P1-1 exact integer survey attributes ----------------------------------

def test_survey_integer_attributes_preserve_large_integer_precision(tmp_path):
    path = tmp_path / "bigint.qlx"
    Project.create(path, "Big int").close()
    _resp, rows = _import(
        path,
        b"ID,Diagnosis,Comment\nA,9007199254740993,one\n"
        b"B,9007199254740992,two\n",
        _plan(diag_type="integer"))
    first_case = next(r["case_id"] for r in rows if r["identifier"] == "A")
    p = Project.open(path)
    try:
        attr_id = p.scalar("SELECT id FROM attributes WHERE name='Diagnosis'")
        matched_first = queries._matching_object_ids(
            p, {"kind": "attribute_value", "attribute_id": attr_id,
                "value": 9007199254740993})
        matched_second = queries._matching_object_ids(
            p, {"kind": "attribute_value", "attribute_id": attr_id,
                "value": 9007199254740992})
        assert matched_first == [first_case], matched_first
        assert len(matched_second) == 1 and matched_second != matched_first
    finally:
        p.close()
    _json(path, "case", "split", "A", "--name", "Copy")
    p = Project.open(path)
    try:
        values = [r["value_text"] for r in p.query(
            "SELECT v.value_text FROM attribute_values v JOIN items i "
            "ON i.id = v.item_id JOIN attributes a ON a.id = v.attribute_id "
            "JOIN classifications_members m ON m.item_id = i.id "
            "JOIN items c ON c.id = m.classification_id "
            "WHERE a.name='Diagnosis' AND i.name='Copy'")]
        assert values == ["9007199254740993"], values
    finally:
        p.close()


# -- shared comparative fixture -------------------------------------------

def _shared(path):
    p = Project.create(path, "Shared")
    s = sources.add_text(p, "S", "0123456789")["item_id"]
    q = coding.create_code(p, "Q")["id"]
    cls = cases.create_classification(p, "P")
    g = cases.create_attribute(p, cls["id"], "G", data_type="single_select")
    for opt in ("A", "B"):
        cases.add_attribute_option(p, g["id"], opt)
    ken = cases.create_case(p, "Ken")["id"]
    tom = cases.create_case(p, "Tom")["id"]
    cases.set_value(p, g["id"], ken, "A")
    cases.set_value(p, g["id"], tom, "B")
    cases.link_sources(p, ken, [s], link_kind="span",
                       spans=[{"start_x": 0, "length_x": 3}])
    cases.link_sources(p, tom, [s], link_kind="span",
                       spans=[{"start_x": 6, "length_x": 4}])
    coding.assign_reference(p, q, s, 6, 4)
    p.close()
    return {"s": s, "q": q, "cls": cls["id"], "g": g["id"],
            "ken": ken, "tom": tom}


# -- P1-2 export intersection of saved and export scopes -------------------

def test_matrix_export_intersects_saved_and_export_case_scopes(tmp_path):
    path = tmp_path / "scope-intersect.qlx"
    ids = _shared(path)
    saved = _json(path, "crosstab", "--code", "Q", "--by-attribute", "G",
                  "--scope", "Ken", "--save", "M")
    assert saved["cells"] == [[0, 0]]
    p = Project.open(path)
    try:
        data = exports.build_export_data(p, config={
            "blocks": ["matrices"], "scope_ids": [ids["s"]]})
        assert data["matrices"][0]["cells"] == [[0, 0]], data["matrices"]
    finally:
        p.close()


# -- P1-3 case-scoped codebook / code_by_document --------------------------

def test_case_scoped_codebook_and_document_export_agree(tmp_path):
    path = tmp_path / "codebook-scope.qlx"
    ids = _shared(path)
    p = Project.open(path)
    try:
        only_tom = exports.build_export_data(p, config={
            "blocks": ["codebook", "code_by_document"],
            "scope_ids": [ids["ken"]]})
        qrow = next(c for c in only_tom["codebook"] if c["id"] == ids["q"])
        assert qrow["references"] == 0 and qrow["coded_chars"] == 0, qrow
        cbd_row = next(r for r in only_tom["code_by_document"]["rows"]
                       if r["id"] == ids["q"])
        assert all(n == 0 for n in cbd_row["cells"]), cbd_row
    finally:
        p.close()

    # Crossing reference [0,8) clipped to Ken's [0,3): 3 chars everywhere.
    p = Project.open(path)
    try:
        p.execute("UPDATE coding_references SET start_x = 0, length_x = 8 "
                  "WHERE code_id = ?", (ids["q"],))
        p.commit()
        for blocks in (["codebook", "code_by_document"],
                       ["codebook", "extracts"]):
            data = exports.build_export_data(p, config={
                "blocks": blocks, "scope_ids": [ids["ken"]]})
            qrow = next(c for c in data["codebook"] if c["id"] == ids["q"])
            assert qrow["coded_chars"] == 3, (blocks, qrow)
            if "code_by_document" in blocks:
                row = next(r for r in data["code_by_document"]["rows"]
                           if r["id"] == ids["q"])
                assert row["cells"] == [1], (blocks, row)
            else:
                assert all(e["length_x"] == 3 for e in data["extracts"])
    finally:
        p.close()


# -- P1-4 dynamic set in attribute crosstab --------------------------------

def test_attribute_crosstab_scope_expands_dynamic_set(tmp_path):
    path = tmp_path / "dyn-attr.qlx"
    ids = _shared(path)
    p = Project.open(path)
    try:
        dyn = sets.create_dynamic(p, "B set", {
            "type": "attribute", "attribute_id": ids["g"], "value": "B"})
        desc = {"kind": "attribute_value", "attribute_id": ids["g"],
                "value": "B"}
        assert queries.crosstab_matrix(
            p, [desc], [desc], scope_ids=[dyn["item_id"]])["cells"] == [[1]]
        assert queries.crosstab_matrix(
            p, [desc], [desc], scope_ids=[ids["tom"]])["cells"] == [[1]]
    finally:
        p.close()


# -- P1-5 saved compare item-descriptor drill-down --------------------------

def test_compare_item_descriptor_drilldown_returns_reference(tmp_path):
    path = tmp_path / "item-drill.qlx"
    ids = _shared(path)
    p = Project.open(path)
    try:
        res = queries.matrix_cell_references(
            p, [{"kind": "code", "id": ids["q"]}],
            [{"kind": "items", "ids": [ids["tom"]]}], 0, 0)
        assert res["contributing_references"] == 1, res
        assert res["references"][0]["reference_id"]
        assert res["references"][0]["coded_text"] == "6789"
    finally:
        p.close()


# -- P1-6 scoped matrix coefficients ---------------------------------------

def test_case_scoped_matrix_coefficients_exclude_out_of_scope_refs(tmp_path):
    path = tmp_path / "coeff-scope.qlx"
    ids = _shared(path)
    p = Project.open(path)
    try:
        r = coding.create_code(p, "R")["id"]
        coding.assign_reference(p, r, ids["s"], 6, 4)
        out = queries.matrix_coding(
            p, [{"kind": "code", "id": ids["q"]}],
            [{"kind": "code", "id": r}],
            scope_ids=[ids["ken"]], coefficient="c")
        assert out["cells"] == [[0]], out["cells"]
        coeff = out["coefficients"][0][0]
        assert coeff["n1"] == 0 and coeff["n2"] == 0 and coeff["n12"] == 0
        assert coeff["c"] is None
    finally:
        p.close()


def test_direct_case_consent_withdrawal_redacts_shared_question_source(tmp_path):
    path = tmp_path / "per-question.qlx"
    Project.create(path, "Per question").close()
    p = Project.create(path, "Per question") if False else Project.open(path)
    plan = {
        "name": "Survey", "layout": "per_question", "id_column": 0,
        "case_policy": "create_or_link",
        "classification": {"name": "Respondents", "kind": "case"},
        "columns": [
            {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
            {"ordinal": 1, "role": "codable", "question_text": "Comment"},
        ],
    }
    try:
        res = datasets.import_survey(
            p, b"ID,Comment\nAlice Walker,my secret answer\n"
               b"Bea,other answer\n", "s.csv", plan,
            expected_privacy_revision=0)
        rows = res["rows"]
        case_id = rows[0]["case_id"]
        consent = privacy.create_consent(
            p, participant_code="P03", purposes=["analysis"])
        privacy.link_cases(p, consent["id"], [case_id])
    finally:
        p.close()
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, consent["id"])
        qsrc = p.query_one(
            "SELECT s.plain_text FROM sources s JOIN items i ON i.id = s.item_id "
            "WHERE i.name LIKE 'Comment%'")
        assert "Alice Walker" not in qsrc["plain_text"]
        assert "my secret answer" not in qsrc["plain_text"]
        assert "Bea" in qsrc["plain_text"]
        remaining = [r["identifier"] for r in datasets.get_dataset(
            p, rows[0]["dataset_id"])["rows"]]
        assert remaining == ["Bea"]
        regs = [dict(r) for r in p.query(
            "SELECT text FROM regions WHERE source_id = "
            "(SELECT id FROM items WHERE name LIKE 'Comment%')")]
        assert all(r["text"] != "my secret answer" for r in regs)
    finally:
        p.close()


def test_withdrawal_invalidates_split_clear_journal_restoring_values(tmp_path):
    from qualix.services import audit
    path = tmp_path / "split-clear-undo.qlx"
    Project.create(path, "Split clear undo").close()
    resp, rows = _import(
        path, b"ID,Diagnosis,Comment\nAnn,rarecondition,secretanswer\n",
        _plan())
    _json(path, "case", "split", rows[0]["case_id"], "--name", "Copy")
    _json(path, "case", "clear", "Copy", "Diagnosis")
    p = Project.open(path)
    try:
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[resp])
        privacy.withdraw_consent(p, consent["id"])
        assert audit.undo_last(p).get("undone") is False
        vals = [r["value_text"] for r in p.query(
            "SELECT value_text FROM attribute_values")]
        assert "rarecondition" not in vals, vals
    finally:
        p.close()


def test_deleted_anchor_direct_case_withdrawal_purges_history_response(tmp_path):
    from qualix.services import items
    path = tmp_path / "deleted-anchor.qlx"
    Project.create(path, "Deleted anchor").close()
    resp, rows = _import(
        path, b"ID,Diagnosis,Comment\nAlice Walker,flu,my secret answer\n",
        _plan())
    anchor = rows[0]["dataset_id"]
    case_id = rows[0]["case_id"]
    p = Project.open(path)
    try:
        items.delete(p, anchor)
        consent = privacy.create_consent(
            p, participant_code="P03", purposes=["analysis"])
        privacy.link_cases(p, consent["id"], [case_id])
    finally:
        p.close()
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, consent["id"])
        assert p.query_one(
            "SELECT 1 FROM items WHERE id = ?", (resp,)) is None
        leaked = int(p.scalar(
            "SELECT COUNT(*) FROM event_log WHERE detail LIKE "
            "'%my secret answer%' OR detail LIKE '%Alice Walker%'") or 0)
        assert leaked == 0
    finally:
        p.close()
