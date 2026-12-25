"""Regression tests for withdrawal/privacy P0 findings (CLI cases rereview5)."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from qualix.cli import app as cli_app
from qualix.db import Project, new_id, utcnow
from qualix.services import (
    cases,
    datasets,
    exports,
    privacy,
    relations,
    sources,
)


def _invoke(path, *args):
    return CliRunner().invoke(
        cli_app, ["--project", str(path), "--json", *args],
        catch_exceptions=False)


def _json_invoke(path, *args):
    res = _invoke(path, *args)
    assert res.exit_code == 0, res.output
    return json.loads(res.output)


def _survey_plan(diag_type="text", diag_choices=None):
    col = {"ordinal": 1, "role": "classifying", "data_type": diag_type}
    if diag_choices is not None:
        col["choices"] = list(diag_choices)
    return {
        "name": "Survey", "layout": "per_response", "id_column": 0,
        "classification": {"name": "Respondents", "kind": "case"},
        "columns": [
            {"ordinal": 0, "role": "classifying", "data_type": "text"},
            col,
            {"ordinal": 2, "role": "codable", "data_type": "text"},
        ],
    }


def _survey_setup(path, data=None, plan=None):
    p = Project.create(path, "Survey")
    data = data or (b"ID,Diagnosis,Comment\nAnn,confidential,answer one\n"
                    b"Bea,healthy,answer two\n")
    ds = datasets.import_survey(p, data, "survey.csv", plan or _survey_plan(),
                                expected_privacy_revision=0)
    anchor = ds["dataset"]["source_id"]
    rows = datasets.get_dataset(p, anchor)["rows"]
    return p, rows


def _diagnosis_values(p):
    return [dict(r) for r in p.query(
        "SELECT i.name AS case_name, v.value_text FROM attribute_values v "
        "JOIN items i ON i.id = v.item_id JOIN attributes a "
        "ON a.id = v.attribute_id WHERE a.name = 'Diagnosis' "
        "ORDER BY i.name, v.ordinal")]


def _confidential_count(p):
    return int(p.scalar(
        "SELECT COUNT(*) FROM attribute_values v JOIN attributes a "
        "ON a.id = v.attribute_id WHERE a.name = 'Diagnosis' "
        "AND v.value_text LIKE 'confidential%'") or 0)


def _consent(p, sid, purposes=("analysis",), code="T01"):
    return privacy.create_consent(
        p, participant_code=code, purposes=list(purposes),
        source_ids=[sid])


# -- P0-1 audit values -----------------------------------------------------

def test_withdrawal_redacts_numeric_and_boolean_audit_events(tmp_path):
    from qualix.services import coding
    for dtype, raw in (("number", "48327"), ("integer", "48327"),
                       ("boolean", "true")):
        path = tmp_path / f"audit-{dtype}.qlx"
        data = (f"ID,Diagnosis,Comment\nAnn,{raw},answer one\n"
                f"Bea,{raw.replace('48327', '96').replace('true', 'false')},"
                "answer two\n").encode()
        p, rows = _survey_setup(path, data=data,
                                plan=_survey_plan(dtype))
        ann_id, resp = rows[0]["case_id"], rows[0]["source_id"]
        ken = cases.create_case(p, "Ken")
        coding.assign_reference(p, coding.create_code(p, "Q")["id"],
                                resp, 0, 3)
        p.close()
        _json_invoke(path, "case", "merge", "Ken", "Ann", "--yes")
        p = Project.open(path)
        try:
            consent = _consent(p, resp, ("analysis",))
            privacy.withdraw_consent(p, consent["id"])
            needle = "48327" if dtype != "boolean" else "true"
            leaked = int(p.scalar(
                "SELECT COUNT(*) FROM event_log WHERE event_type IN "
                "('attribute_value.set', 'attribute_value.add') "
                "AND detail LIKE ?", (f"%{needle}%",)) or 0)
            assert leaked == 0, (dtype, _diagnosis_values(p))
        finally:
            p.close()


def test_withdrawal_redacts_cleared_text_audit_event(tmp_path):
    path = tmp_path / "audit-cleared.qlx"
    p, rows = _survey_setup(path)
    resp = rows[0]["source_id"]
    cases.create_case(p, "Ken")
    p.close()
    _json_invoke(path, "case", "merge", "Ken", "Ann", "--yes")
    _json_invoke(path, "case", "clear", "Ken", "Diagnosis")
    p = Project.open(path)
    try:
        consent = _consent(p, resp, ("analysis",))
        privacy.withdraw_consent(p, consent["id"])
        leaked = int(p.scalar(
            "SELECT COUNT(*) FROM event_log WHERE detail LIKE "
            "'%confidential%'") or 0)
        assert leaked == 0
    finally:
        p.close()


# -- P0-2 / P0-3 identities -----------------------------------------------

def test_withdrawal_scrubs_renamed_and_merged_identities(tmp_path):
    from qualix.services import coding
    path = tmp_path / "identities.qlx"
    p, rows = _survey_setup(path)
    ann_id, resp = rows[0]["case_id"], rows[0]["source_id"]
    cases.update_case(p, ann_id, alias="DaisyJane")
    cases.create_case(p, "Ken")
    coding.assign_reference(p, coding.create_code(p, "Q")["id"], resp, 0, 3)
    p.close()
    _json_invoke(path, "case", "update", "Ann", "--name", "Nancy Smith")
    _json_invoke(path, "case", "merge", "Ken", "Nancy Smith", "--yes")
    p = Project.open(path)
    try:
        consent = _consent(p, resp, ("analysis",))
        privacy.withdraw_consent(p, consent["id"])
        for row in p.query("SELECT props FROM items WHERE type = 'case'"):
            props = row["props"] or ""
            assert "Nancy Smith" not in props and "DaisyJane" not in props
        leaked = int(p.scalar(
            "SELECT COUNT(*) FROM event_log WHERE detail LIKE '%DaisyJane%' "
            "OR detail LIKE '%Nancy Smith%'") or 0)
        assert leaked == 0
    finally:
        p.close()


def test_withdrawal_preserves_masking_for_unrelated_merged_identity(tmp_path):
    from qualix.services import coding
    path = tmp_path / "mask-after-withdraw.qlx"
    p, rows = _survey_setup(path)
    ann_id, resp = rows[0]["case_id"], rows[0]["source_id"]
    cls_id = p.scalar(
        "SELECT classification_id FROM classifications_members "
        "WHERE item_id = ?", (ann_id,))
    notes = cases.create_attribute(p, cls_id, "Notes", data_type="text")
    cases.update_case(p, ann_id, alias="DaisyJane")
    cases.set_value(p, notes["id"], ann_id, "DaisyJane had surgery")
    ken = cases.create_case(p, "Ken")
    joanne = cases.create_case(p, "Joanne")
    cases.update_case(p, joanne["id"], alias="Jojo")
    cases.set_value(p, notes["id"], joanne["id"],
                    "Joanne aka Jojo had surgery")
    coding.assign_reference(p, coding.create_code(p, "Q")["id"], resp, 0, 3)
    p.close()
    _json_invoke(path, "case", "merge", "Ken", "Ann", "--yes")
    _json_invoke(path, "case", "merge", "Ken", "Joanne", "--yes")
    p = Project.open(path)
    try:
        consent = _consent(p, resp, ("analysis",))
        privacy.withdraw_consent(p, consent["id"])
        out = tmp_path / "masked.csv"
        _json_invoke(path, "classification", "sheet-export", "Respondents",
                     str(out), "--redaction", "masked")
    finally:
        p.close()
    text = out.read_text(encoding="utf-8-sig")
    assert "DaisyJane" not in text
    assert "Joanne" not in text and "Jojo" not in text
    assert "had surgery" in text


# -- P0-4 / P0-5 provenance -----------------------------------------------

def test_multiselect_append_and_edited_replacement_keep_provenance(tmp_path):
    path = tmp_path / "ms-append.qlx"
    p, rows = _survey_setup(
        path, data=b"ID,Diagnosis,Comment\nAnn,confidential,answer one\n",
        plan=_survey_plan("multi_select", ["confidential", "healthy"]))
    ann_id, resp = rows[0]["case_id"], rows[0]["source_id"]
    p.close()
    _json_invoke(path, "case", "set", "Ann", "Diagnosis", "CONFIDENTIAL",
                 "--add")
    p = Project.open(path)
    try:
        consent = _consent(p, resp, ("analysis",))
        privacy.withdraw_consent(p, consent["id"])
        assert _confidential_count(p) == 0, _diagnosis_values(p)
    finally:
        p.close()

    path2 = tmp_path / "text-edit.qlx"
    p, rows = _survey_setup(path2)
    resp = rows[0]["source_id"]
    cases.create_case(p, "Ken")
    p.close()
    _json_invoke(path2, "case", "merge", "Ken", "Ann", "--yes")
    _json_invoke(path2, "case", "set", "Ken", "Diagnosis", "confidential ")
    p = Project.open(path2)
    try:
        consent = _consent(p, resp, ("analysis",))
        privacy.withdraw_consent(p, consent["id"])
        assert _confidential_count(p) == 0, _diagnosis_values(p)
        leaked = int(p.scalar(
            "SELECT COUNT(*) FROM event_log WHERE detail LIKE "
            "'%confidential%'") or 0)
        assert leaked == 0
    finally:
        p.close()

    # Editing a merged survey value must still redact the original and
    # edited values from attribute-value audit events on withdrawal.
    path3 = tmp_path / "text-edit-audit.qlx"
    p, rows = _survey_setup(path3)
    resp = rows[0]["source_id"]
    cases.create_case(p, "Ken")
    p.close()
    _json_invoke(path3, "case", "merge", "Ken", "Ann", "--yes")
    _json_invoke(path3, "case", "set", "Ken", "Diagnosis", "revised value")
    p = Project.open(path3)
    try:
        consent = _consent(p, resp, ("analysis",))
        privacy.withdraw_consent(p, consent["id"])
        leaked = int(p.scalar(
            "SELECT COUNT(*) FROM event_log WHERE detail LIKE "
            "'%confidential%' OR detail LIKE '%revised value%'") or 0)
        assert leaked == 0
    finally:
        p.close()


def test_service_set_value_replacement_undoes_atomically_with_provenance(tmp_path):
    path = tmp_path / "svc-undo.qlx"
    p, rows = _survey_setup(path)
    ann_id, resp = rows[0]["case_id"], rows[0]["source_id"]
    attr_id = p.scalar(
        "SELECT id FROM attributes WHERE name = 'Diagnosis'")
    p.close()
    p = Project.open(path)
    try:
        cases.set_value(p, attr_id, ann_id, "confidential")
    finally:
        p.close()
    res = _invoke(path, "undo")
    assert res.exit_code == 0, res.output
    p = Project.open(path)
    try:
        consent = _consent(p, resp, ("analysis",))
        privacy.withdraw_consent(p, consent["id"])
        assert _confidential_count(p) == 0, _diagnosis_values(p)
    finally:
        p.close()


# -- P0-6 / P0-7 / P0-8 split/merge/legacy withdrawal ---------------------

def _case_with_confidential(p, name, sources_links):
    cls = cases.create_classification(p, "P")
    diag = cases.create_attribute(p, cls["id"], "Diagnosis", data_type="text")
    case = cases.create_case(p, name)
    cases.assign(p, cls["id"], case["id"])
    cases.set_value(p, diag["id"], case["id"], "confidential")
    for sid in sources_links:
        cases.link_sources(p, case["id"], [sid], link_kind="whole")
    return case["id"], diag["id"], cls["id"]


def test_detached_split_copies_stay_covered_across_split_and_merge(tmp_path):
    for variant in ("split", "merge"):
        path = tmp_path / f"detached-{variant}.qlx"
        p = Project.create(path, "Detached")
        s = sources.add_text(p, "S", "evidence text")["item_id"]
        tom, _diag, _cls = _case_with_confidential(p, "Tom", [s])
        ken = cases.create_case(p, "Ken")["id"]
        consent = _consent(p, s, ("sharing",))
        p.close()
        _json_invoke(path, "case", "split", "Tom", "--name", "New")
        if variant == "split":
            _json_invoke(path, "case", "split", "New", "--name", "Third")
        else:
            _json_invoke(path, "case", "merge", "Ken", "New", "--yes")
        p = Project.open(path)
        try:
            privacy.withdraw_consent(p, consent["id"])
            assert _confidential_count(p) == 0, (variant, _diagnosis_values(p))
        finally:
            p.close()


def test_sequential_withdrawals_purge_split_cases_with_multiple_markers(tmp_path):
    path = tmp_path / "seq-withdraw.qlx"
    p = Project.create(path, "Sequential")
    s = sources.add_text(p, "S", "one")["item_id"]
    r = sources.add_text(p, "R", "two")["item_id"]
    tom, _diag, _cls = _case_with_confidential(p, "Tom", [s, r])
    c_s = _consent(p, s, ("sharing",), code="T01")
    c_r = _consent(p, r, ("sharing",), code="T02")
    p.close()
    _json_invoke(path, "case", "split", "Tom", "--name", "New")
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, c_s["id"])
        privacy.withdraw_consent(p, c_r["id"])
        assert _confidential_count(p) == 0, _diagnosis_values(p)
        remaining = [r["name"] for r in p.query(
            "SELECT name FROM items WHERE type = 'case'")]
        assert remaining == [], remaining
    finally:
        p.close()


def test_withdrawal_does_not_reactivate_ignored_legacy_consent(tmp_path):
    path = tmp_path / "ignored-legacy-withdraw.qlx"
    p = Project.create(path, "Ignored legacy")
    cls = cases.create_classification(p, "P")
    diag = cases.create_attribute(p, cls["id"], "Diagnosis", data_type="text")
    tom = cases.create_case(p, "Tom")
    cases.assign(p, cls["id"], tom["id"])
    cases.set_value(p, diag["id"], tom["id"], "confidential")
    s = sources.add_text(p, "S", "plain")["item_id"]
    r = sources.add_text(p, "R", "ref source")["item_id"]
    u = sources.add_text(p, "U", "legacy source")["item_id"]
    cases.link_sources(p, tom["id"], [s], link_kind="whole")
    now = utcnow()
    p.execute(
        "INSERT INTO coding_references (id, code_id, source_id, ref_type, "
        "start_x, length_x, created_at, modified_at) VALUES (?,?,?,?,?,?,?,?)",
        (new_id(), tom["id"], r, "coding", 0, 4, now, now))
    relations.create_relationship(p, tom["id"], u)
    t02 = _consent(p, s, ("analysis",), code="T02")
    _consent(p, u, ("sharing",), code="T01")
    p.close()
    before = tmp_path / "before.csv"
    _json_invoke(path, "classification", "sheet-export", "P", str(before),
                 "--redaction", "consented")
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, t02["id"])
    finally:
        p.close()
    after = tmp_path / "after.csv"
    _json_invoke(path, "classification", "sheet-export", "P", str(after),
                 "--redaction", "consented")
    text = after.read_text(encoding="utf-8-sig")
    assert len(text.strip().splitlines()) == 1
    assert "confidential" not in text
    assert "T01" not in text


def test_imported_reference_does_not_suppress_surviving_legacy_binding(tmp_path):
    path = tmp_path / "ref-legacy.qlx"
    p = Project.create(path, "Ref legacy")
    s = sources.add_text(p, "S", "one two")["item_id"]
    r = sources.add_text(p, "R", "three four")["item_id"]
    tom, _diag, _cls = _case_with_confidential(p, "Tom", [])
    now = utcnow()
    p.execute(
        "INSERT INTO coding_references (id, code_id, source_id, ref_type, "
        "start_x, length_x, created_at, modified_at) VALUES (?,?,?,?,?,?,?,?)",
        (new_id(), tom, s, "coding", 0, 3, now, now))
    relations.create_relationship(p, tom, r)
    consent = _consent(p, s, ("sharing",), code="T01")
    p.close()
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, consent["id"])
        assert p.query_one("SELECT id FROM items WHERE id = ?", (tom,)) is not None
        assert p.query_one("SELECT id FROM items WHERE id = ?", (r,)) is not None
    finally:
        p.close()


def test_reference_only_split_does_not_activate_ignored_relationship(tmp_path):
    from qualix.services import coding
    path = tmp_path / "ref-split.qlx"
    p = Project.create(path, "Ref split")
    s = sources.add_text(p, "S", "0123456789")["item_id"]
    r = sources.add_text(p, "R", "other")["item_id"]
    q = coding.create_code(p, "Q")["id"]
    cls = cases.create_classification(p, "P")
    g = cases.create_attribute(p, cls["id"], "G", data_type="single_select")
    for opt in ("A", "B"):
        cases.add_attribute_option(p, g["id"], opt)
    tom = cases.create_case(p, "Tom")
    cases.set_value(p, g["id"], tom["id"], "B")
    cases.link_sources(p, tom["id"], [r], link_kind="whole")
    now = utcnow()
    p.execute(
        "INSERT INTO coding_references (id, code_id, source_id, ref_type, "
        "start_x, length_x, created_at, modified_at) VALUES (?,?,?,?,?,?,?,?)",
        (new_id(), tom["id"], s, "coding", 0, 3, now, now))
    rtype = relations.create_relationship_type(p, "Author of")
    relations.create_relationship(p, tom["id"], s, type_item_id=rtype["id"])
    p.close()
    first = _invoke(path, "case", "code", "Tom", q, "--source", s,
                    "--range", "6:10")
    assert first.exit_code == 1, first.output
    _json_invoke(path, "case", "split", "Tom", "--name", "New",
                 "--source", s)
    second = _invoke(path, "case", "code", "New", q, "--source", s,
                     "--range", "6:10")
    assert second.exit_code == 1, second.output
    allowed = _json_invoke(path, "case", "code", "New", q, "--source", s,
                           "--range", "0:3")
    assert allowed["reference"]["length_x"] == 3
