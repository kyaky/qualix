"""Regression tests for CLI-cases rereview10 findings."""

from __future__ import annotations

import json

from qualix.db import Project
from qualix.services import (
    cases,
    coding,
    datasets,
    exports,
    memos,
    privacy,
    queries,
    relations,
    sources,
)


def _single_plan(ignored=None, duplicates="fail"):
    cols = [
        {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
        {"ordinal": 1, "role": "classifying", "attribute_name": "Diagnosis"},
        {"ordinal": 2, "role": "classifying", "attribute_name": "Ignored"},
        {"ordinal": 3, "role": "codable", "question_text": "Comment"},
    ]
    plan = {
        "name": "Survey", "layout": "single", "id_column": 0,
        "case_policy": "create_or_link",
        "duplicate_identifiers": duplicates,
        "classification": {"name": "Respondents", "kind": "case"},
        "columns": cols,
    }
    if ignored:
        cols[2]["role"] = "ignore"
    return plan


def test_sequential_single_layout_withdrawals_keep_only_survivors(tmp_path):
    path = tmp_path / "seq-single.qlx"
    Project.create(path, "Seq single").close()
    p = Project.open(path)
    try:
        res = datasets.import_survey(
            p, b"ID,Diagnosis,Ignored,Comment\n"
               b"A,one,x,alpha answer\nB,two,y,beta answer\nC,three,z,gamma answer\n",
            "s.csv", _single_plan(), expected_privacy_revision=0)
        rows = res["rows"]
        anchor = res["dataset"]["source_id"]
        consents = []
        for row in rows[:2]:
            c = privacy.create_consent(
                p, participant_code=f"P-{row['identifier']}",
                purposes=["analysis"])
            privacy.link_cases(p, c["id"], [row["case_id"]])
            consents.append(c)
    finally:
        p.close()
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, consents[0]["id"])
        privacy.withdraw_consent(p, consents[1]["id"])
        text = p.scalar("SELECT plain_text FROM sources WHERE item_id = ?",
                        (anchor,))
        blob = (sources.get_content(p, anchor) or b"").decode("utf-8-sig")
        for removed in ("alpha answer", "beta answer"):
            assert removed not in text, text
            assert removed not in blob, blob
        assert "gamma answer" in text and "gamma answer" in blob
    finally:
        p.close()


def test_single_layout_multiline_ignored_column_row_fully_removed(tmp_path):
    path = tmp_path / "multi-ignored.qlx"
    Project.create(path, "Multi ignored").close()
    p = Project.open(path)
    try:
        res = datasets.import_survey(
            p,
            b'ID,Diagnosis,Ignored,Comment\n'
            b'A,one,x,"first line\nsecond private line"\n'
            b'B,two,y,"other answer"\n',
            "s.csv", _single_plan(ignored=True), expected_privacy_revision=0)
        rows = res["rows"]
        anchor = res["dataset"]["source_id"]
        c = privacy.create_consent(
            p, participant_code="P-A", purposes=["analysis"])
        privacy.link_cases(p, c["id"], [rows[0]["case_id"]])
    finally:
        p.close()
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, c["id"])
        text = p.scalar("SELECT plain_text FROM sources WHERE item_id = ?",
                        (anchor,))
        assert "first line" not in text, text
        assert "second private line" not in text, text
        assert "other answer" in text
    finally:
        p.close()


def test_single_layout_merge_rows_removes_all_duplicate_records(tmp_path):
    path = tmp_path / "merge-rows.qlx"
    Project.create(path, "Merge rows").close()
    p = Project.open(path)
    try:
        res = datasets.import_survey(
            p,
            b'ID,Diagnosis,Ignored,Comment\n'
            b'A,one,x,"first record answer"\n'
            b'A,,,"second record answer"\n'
            b'B,two,y,"other answer"\n',
            "s.csv", _single_plan(duplicates="merge_rows"),
            expected_privacy_revision=0)
        rows = res["rows"]
        anchor = res["dataset"]["source_id"]
        c = privacy.create_consent(
            p, participant_code="P-A", purposes=["analysis"])
        privacy.link_cases(p, c["id"], [rows[0]["case_id"]])
    finally:
        p.close()
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, c["id"])
        text = p.scalar("SELECT plain_text FROM sources WHERE item_id = ?",
                        (anchor,))
        blob = (sources.get_content(p, anchor) or b"").decode("utf-8-sig")
        for needle in ("first record answer", "second record answer"):
            assert needle not in text, text
            assert needle not in blob, blob
        assert "other answer" in text
    finally:
        p.close()


def test_case_only_withdrawal_purges_memo_linked_to_case(tmp_path):
    path = tmp_path / "case-memo.qlx"
    Project.create(path, "Case memo").close()
    p = Project.open(path)
    try:
        case = cases.create_case(p, "Alice")
        memo = memos.create(p, "Case memo", "confidential answer")
        relations.link_memo(p, memo["item_id"], case["id"])
        consent = privacy.create_consent(
            p, participant_code="P-A", purposes=["analysis"])
        privacy.link_cases(p, consent["id"], [case["id"]])
    finally:
        p.close()
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, consent["id"])
        assert p.query_one("SELECT 1 FROM items WHERE id = ?",
                           (memo["item_id"],)) is None
    finally:
        p.close()


def test_partial_withdrawal_keeps_survey_response_and_its_consent(tmp_path):
    path = tmp_path / "partial-response.qlx"
    Project.create(path, "Partial response").close()
    plan = {
        "name": "Survey", "layout": "per_response", "id_column": 0,
        "case_policy": "create_or_link",
        "classification": {"name": "Respondents", "kind": "case"},
        "columns": [
            {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
            {"ordinal": 1, "role": "classifying", "data_type": "text",
             "attribute_name": "Diagnosis"},
            {"ordinal": 2, "role": "codable", "question_text": "Comment"},
        ]}
    p = Project.open(path)
    try:
        res = datasets.import_survey(
            p, b"ID,Diagnosis,Comment\nAlice,rare,secret answer\n",
            "s.csv", plan, expected_privacy_revision=0)
        row = res["rows"][0]
        resp = row["source_id"]
        case_id = row["case_id"]
        other = sources.add_text(p, "Interview", "other interview")["item_id"]
        # Case explicitly linked ONLY to the other interview.
        cases.link_sources(p, case_id, [other], link_kind="whole")
        consent = privacy.create_consent(
            p, participant_code="P-A", purposes=["analysis"],
            source_ids=[resp, other])
    finally:
        p.close()
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, consent["id"], source_ids=[other])
        assert p.query_one("SELECT 1 FROM items WHERE id = ?",
                           (resp,)) is not None
        assert p.query_one(
            "SELECT 1 FROM source_consents WHERE consent_id = ? AND source_id = ?",
            (consent["id"], resp)) is not None
        assert p.query_one("SELECT 1 FROM items WHERE id = ?",
                           (other,)) is None
    finally:
        p.close()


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
    cases.link_sources(p, ken, [s], link_kind="whole")
    cases.link_sources(p, tom, [s], link_kind="whole")
    coding.assign_reference(p, q, s, 0, 3)
    p.close()
    return {"s": s, "q": q, "g": g["id"], "ken": ken, "tom": tom}


def test_cases_metric_export_respects_scope_intersection_and_exclusion(tmp_path):
    path = tmp_path / "cases-scope.qlx"
    ids = _shared(path)
    p = Project.open(path)
    try:
        ids["mid"] = __import__("qualix.services.matrices", fromlist=["x"]).save(
            p, "M", matrix_type="crosstab",
            config={"kind": "crosstab", "engine": "matrix",
                    "rows": [{"kind": "code", "id": ids["q"]}],
                    "columns": [{"kind": "attribute_value",
                                 "attribute_id": ids["g"], "value": "A"}],
                    "count": "cases", "scope_ids": [ids["ken"]]},
            data={"cells": [[1]]})["item_id"]
    finally:
        p.close()
    p = Project.open(path)
    try:
        intersected = exports.build_export_data(p, config={
            "blocks": ["matrices"], "scope_ids": [ids["s"]]})
        assert intersected["matrices"][0]["cells"] == [[1]], intersected["matrices"]
        excluded = exports.build_export_data(p, config={
            "blocks": ["matrices"], "excluded_source_ids": [ids["s"]]})
        assert excluded["matrices"][0]["cells"] == [[0]], excluded["matrices"]
    finally:
        p.close()


def test_scoped_coefficient_overlap_outside_spans_is_zero(tmp_path):
    path = tmp_path / "coeff-outside.qlx"
    p = Project.create(path, "Coeff outside")
    s = sources.add_text(p, "S", "0123456789")["item_id"]
    q = coding.create_code(p, "Q")["id"]
    r = coding.create_code(p, "R")["id"]
    case = cases.create_case(p, "Ken")["id"]
    cases.link_sources(p, case, [s], link_kind="span",
                       spans=[{"start_x": 0, "length_x": 2},
                              {"start_x": 6, "length_x": 2}])
    coding.assign_reference(p, q, s, 0, 5)
    coding.assign_reference(p, r, s, 3, 5)
    p.close()
    p = Project.open(path)
    try:
        out = queries.matrix_coding(
            p, [{"kind": "code", "id": q}], [{"kind": "code", "id": r}],
            scope_ids=[case], coefficient="c")
        coeff = out["coefficients"][0][0]
        assert coeff["n1"] == 1 and coeff["n2"] == 1, coeff
        assert coeff["n12"] == 0, coeff
        assert coeff["c"] == 0.0, coeff
    finally:
        p.close()


def test_summary_and_codebook_count_fragmented_reference_once(tmp_path):
    path = tmp_path / "fragments.qlx"
    p = Project.create(path, "Fragments")
    s = sources.add_text(p, "S", "0123456789")["item_id"]
    q = coding.create_code(p, "Q")["id"]
    case = cases.create_case(p, "Ken")["id"]
    cases.link_sources(p, case, [s], link_kind="span",
                       spans=[{"start_x": 0, "length_x": 2},
                              {"start_x": 6, "length_x": 2}])
    coding.assign_reference(p, q, s, 0, 8)
    try:
        data = exports.build_export_data(p, config={
            "blocks": ["summary", "codebook"], "scope_ids": [case]})
        assert data["summary"]["counts"]["coding_references"] == 1, data["summary"]
        qrow = next(c for c in data["codebook"] if c["id"] == q)
        assert qrow["references"] == 1, qrow
    finally:
        p.close()


def test_single_layout_suffix_duplicate_withdrawal_keeps_first(tmp_path):
    path = tmp_path / "suffix.qlx"
    Project.create(path, "Suffix").close()
    p = Project.open(path)
    try:
        res = datasets.import_survey(
            p,
            b"ID,Diagnosis,Ignored,Comment\n"
            b"A,one,x,first answer\nA,two,y,second answer\n",
            "s.csv", _single_plan(duplicates="suffix"),
            expected_privacy_revision=0)
        rows = res["rows"]
        anchor = res["dataset"]["source_id"]
        second = next(r for r in rows if r["identifier"] == "A-2")
        c = privacy.create_consent(
            p, participant_code="P-A2", purposes=["analysis"])
        privacy.link_cases(p, c["id"], [second["case_id"]])
    finally:
        p.close()
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, c["id"])
        text = p.scalar("SELECT plain_text FROM sources WHERE item_id = ?",
                        (anchor,))
        blob = (sources.get_content(p, anchor) or b"").decode("utf-8-sig")
        assert "second answer" not in text, text
        assert "second answer" not in blob, blob
        assert "first answer" in text and "first answer" in blob
    finally:
        p.close()


def test_single_layout_merge_rows_ignored_column_removes_correct_row(tmp_path):
    path = tmp_path / "merge-ignored.qlx"
    Project.create(path, "Merge ignored").close()
    p = Project.open(path)
    try:
        res = datasets.import_survey(
            p,
            b"ID,Diagnosis,Ignored,Comment\n"
            b"A,one,x,first A answer\nA,,,second A answer\n"
            b"B,two,y,B answer\nC,three,z,C answer\n",
            "s.csv", _single_plan(ignored=True, duplicates="merge_rows"),
            expected_privacy_revision=0)
        rows = res["rows"]
        anchor = res["dataset"]["source_id"]
        b = next(r for r in rows if r["identifier"] == "B")
        c = privacy.create_consent(
            p, participant_code="P-B", purposes=["analysis"])
        privacy.link_cases(p, c["id"], [b["case_id"]])
    finally:
        p.close()
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, c["id"])
        text = p.scalar("SELECT plain_text FROM sources WHERE item_id = ?",
                        (anchor,))
        assert "B answer" not in text, text
        assert "C answer" in text
        assert "first A answer" in text and "second A answer" in text
    finally:
        p.close()


def test_per_question_retained_answer_lines_lookalike_identifier(tmp_path):
    path = tmp_path / "lookalike.qlx"
    Project.create(path, "Lookalike").close()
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
            b'ID,Comment\nA,answer A\nB,"B first\n[A] planted line\nB last"\n',
            "s.csv", plan, expected_privacy_revision=0)
        rows = res["rows"]
        c = privacy.create_consent(
            p, participant_code="P-A", purposes=["analysis"])
        privacy.link_cases(p, c["id"], [rows[0]["case_id"]])
    finally:
        p.close()
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, c["id"])
        text = p.query_one(
            "SELECT s.plain_text FROM sources s JOIN items i "
            "ON i.id = s.item_id WHERE i.name LIKE 'Comment%'")["plain_text"]
        assert "answer A" not in text
        assert "B first" in text
        assert "[A] planted line" in text
        assert "B last" in text
    finally:
        p.close()


def test_partial_withdrawal_preserves_case_row_and_diagnosis(tmp_path):
    path = tmp_path / "partial-retain.qlx"
    Project.create(path, "Partial retain").close()
    plan = {
        "name": "Survey", "layout": "per_response", "id_column": 0,
        "case_policy": "create_or_link",
        "classification": {"name": "Respondents", "kind": "case"},
        "columns": [
            {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
            {"ordinal": 1, "role": "classifying", "data_type": "text",
             "attribute_name": "Diagnosis"},
            {"ordinal": 2, "role": "codable", "question_text": "Comment"},
        ]}
    p = Project.open(path)
    try:
        res = datasets.import_survey(
            p, b"ID,Diagnosis,Comment\nAlice,rare,secret answer\n",
            "s.csv", plan, expected_privacy_revision=0)
        row = res["rows"][0]
        resp, case_id = row["source_id"], row["case_id"]
        other = sources.add_text(p, "Interview", "other")["item_id"]
        cases.link_sources(p, case_id, [other], link_kind="whole")
        consent = privacy.create_consent(
            p, participant_code="P-A", purposes=["analysis"],
            source_ids=[resp, other])
    finally:
        p.close()
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, consent["id"], source_ids=[other])
        assert p.query_one("SELECT 1 FROM items WHERE id = ?",
                           (case_id,)) is not None
        assert p.query_one("SELECT 1 FROM items WHERE id = ?",
                           (resp,)) is not None
        ds_rows = datasets.get_dataset(p, row["dataset_id"])["rows"]
        assert [r["identifier"] for r in ds_rows] == ["Alice"]
        vals = [r["value_text"] for r in p.query(
            "SELECT v.value_text FROM attribute_values v JOIN attributes a "
            "ON a.id = v.attribute_id WHERE a.name='Diagnosis'")]
        assert "rare" in vals, vals
    finally:
        p.close()


def test_single_layout_withdrawal_remaps_surviving_case_span(tmp_path):
    path = tmp_path / "span-single.qlx"
    Project.create(path, "Span single").close()
    p = Project.open(path)
    try:
        res = datasets.import_survey(
            p,
            b"ID,Diagnosis,Ignored,Comment\n"
            b"A,one,x,alpha answer\nB,two,y,beta answer\n",
            "s.csv", _single_plan(), expected_privacy_revision=0)
        rows = res["rows"]
        anchor = res["dataset"]["source_id"]
        before = sources.get(p, anchor)["plain_text"]
        b_case = next(r for r in rows if r["identifier"] == "B")["case_id"]
        pos = before.index("beta answer")
        cases.link_sources(p, b_case, [anchor], link_kind="span",
                           spans=[{"start_x": pos, "length_x": 11}])
        c = privacy.create_consent(
            p, participant_code="P-A", purposes=["analysis"])
        privacy.link_cases(p, c["id"], [rows[0]["case_id"]])
    finally:
        p.close()
    p = Project.open(path)
    try:
        privacy.withdraw_consent(p, c["id"])
        after = sources.get(p, anchor)["plain_text"]
        link = p.query_one(
            "SELECT start_x, length_x FROM case_source_links "
            "WHERE case_id = ?", (b_case,))
        quoted = after[link["start_x"]:link["start_x"] + link["length_x"]]
        assert quoted == "beta answer", (quoted, after)
    finally:
        p.close()


def test_disjoint_case_scopes_cases_metric_export_returns_zero(tmp_path):
    path = tmp_path / "disjoint.qlx"
    ids = _shared(path)
    p = Project.open(path)
    try:
        from qualix.services import matrices as matrices_svc
        mid = matrices_svc.save(
            p, "M", matrix_type="crosstab",
            config={"kind": "crosstab", "engine": "matrix",
                    "rows": [{"kind": "code", "id": ids["q"]}],
                    "columns": [{"kind": "attribute_value",
                                 "attribute_id": ids["g"], "value": "A"}],
                    "count": "cases", "scope_ids": [ids["ken"]]},
            data={"cells": [[1]]})["item_id"]
        data = exports.build_export_data(p, config={
            "blocks": ["matrices"], "scope_ids": [ids["tom"]]})
        assert data["matrices"][0]["cells"] == [[0]], data["matrices"]
    finally:
        p.close()
