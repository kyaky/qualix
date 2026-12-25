"""Regression tests for the second functional review of analysis/API code.

Each test reproduces one P1 finding from
``verification/codex-analysis-api-review2.txt``.
"""

from __future__ import annotations

import json
from contextlib import contextmanager

from starlette.testclient import TestClient

from qualix.db import Project
from qualix.services import (
    audit,
    cases,
    coding,
    exports,
    items,
    matrices,
    queries,
    query_results,
    reports,
    sets,
    sources,
    visualization,
)
from qualix.web.app import create_app


@contextmanager
def _client(path):
    client = TestClient(create_app(path), raise_server_exceptions=False)
    try:
        yield client
    finally:
        client.close()


def _ok(res, status: int = 200):
    assert res.status_code == status, f"{res.status_code}: {res.text}"
    return res.json()


def test_snapshot_creation_supports_undo_and_redo(tmp_path):
    path = tmp_path / "snap-redo.qlx"
    p = Project.create(path, "Snap redo")
    try:
        sources.add_text(p, "S", "alpha beta")
        snap = query_results.create_result(
            p, name="Snap", query_type="text_search",
            criteria={"query": "alpha"})
        rid = snap["query_result"]["item_id"]
        audit.undo_last(p)
        assert query_results.list_results(p) == []
        audit.redo_last(p)
        restored = query_results.get_result(p, rid)
        assert restored["result"]["total"] == 1
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_deleting_code_keeps_snapshot_readable_and_marks_stale(tmp_path):
    path = tmp_path / "snap-code-delete.qlx"
    p = Project.create(path, "Snap code delete")
    try:
        src = sources.add_text(p, "S", "alpha beta gamma")
        trust = coding.create_code(p, "Trust")["id"]
        coding.assign_reference(p, trust, src["item_id"], 0, 5)
        snap = query_results.create_result(
            p, name="Trust snap", query_type="qql",
            criteria={"expression": 'code("Trust")'})
        rid = snap["query_result"]["item_id"]
        items.delete(p, trust)
        assert rid in [r["item_id"] for r in query_results.list_results(p)]
        got = query_results.get_result(p, rid, check=True)
        assert got["result"]["total_segments"] == 1
        assert got["check"]["stale"] is True
        assert got["check"]["up_to_date"] is False
        assert any("recompute_failed" in r for r in got["check"]["reasons"])
    finally:
        p.close()


def test_saved_case_axis_crosstab_reopens(tmp_path):
    path = tmp_path / "case-crosstab-reopen.qlx"
    p = Project.create(path, "Case crosstab reopen")
    cls = cases.create_classification(p, "P")
    gender = cases.create_attribute(p, cls["id"], "Gender",
                                    data_type="single_select")
    cases.add_attribute_option(p, gender["id"], "F")
    case = cases.create_case(p, "A")
    cases.set_value(p, gender["id"], case["id"], "F")
    p.close()
    with _client(path) as client:
        created = _ok(client.post("/api/v1/queries/crosstab", json={
            "rows": [{"kind": "case", "id": case["id"]}],
            "columns": [{"kind": "attribute_value",
                         "attribute_id": gender["id"], "value": "F"}],
            "save": {"name": "Case by gender"},
        }))
        assert created["cells"] == [[1]]
        mid = created["matrix_id"]
        reopened = _ok(client.get(f"/api/v1/matrices/{mid}"))
        assert reopened["recomputed"]["cells"] == [[1]]
        assert reopened["up_to_date"] is True


def test_saved_dynamic_attribute_axes_reexpand_and_report_stale(tmp_path):
    path = tmp_path / "dynamic-axis.qlx"
    p = Project.create(path, "Dynamic axis")
    cls = cases.create_classification(p, "P")
    age = cases.create_attribute(p, cls["id"], "Age",
                                 data_type="single_select")
    gender = cases.create_attribute(p, cls["id"], "Gender",
                                    data_type="single_select")
    for attr, options in ((age, ("old", "young")), (gender, ("F", "M"))):
        for option in options:
            cases.add_attribute_option(p, attr["id"], option)
    a = cases.create_case(p, "A")
    cases.set_value(p, age["id"], a["id"], "old")
    cases.set_value(p, gender["id"], a["id"], "F")
    p.close()
    with _client(path) as client:
        created = _ok(client.post("/api/v1/queries/crosstab", json={
            "rows": [{"kind": "attribute", "attribute_id": age["id"]}],
            "columns": [{"kind": "attribute",
                         "attribute_id": gender["id"]}],
            "save": {"name": "Dynamic axes"},
        }))
        assert created["cells"] == [[1]]
        mid = created["matrix_id"]
        p2 = Project.open(path)
        try:
            b = cases.create_case(p2, "B")
            cases.set_value(p2, age["id"], b["id"], "young")
            cases.set_value(p2, gender["id"], b["id"], "M")
        finally:
            p2.close()
        rerun = _ok(client.get(f"/api/v1/matrices/{mid}"))
        assert rerun["recomputed"]["row_count"] == 2
        assert rerun["recomputed"]["column_count"] == 2
        assert rerun["recomputed"]["grand_total"] == 2
        assert rerun["stale"] is True
        assert rerun["up_to_date"] is False


def test_case_count_crosstab_cell_drilldown_returns_matching_cases(tmp_path):
    path = tmp_path / "crosstab-drill.qlx"
    p = Project.create(path, "Crosstab drill")
    cls = cases.create_classification(p, "P")
    age = cases.create_attribute(p, cls["id"], "Age",
                                 data_type="single_select")
    gender = cases.create_attribute(p, cls["id"], "Gender",
                                    data_type="single_select")
    for attr, options in ((age, ("old", "young")), (gender, ("F", "M"))):
        for option in options:
            cases.add_attribute_option(p, attr["id"], option)
    wanted = []
    for name, age_v, gender_v in (("A", "old", "F"), ("B", "young", "M")):
        c = cases.create_case(p, name)
        cases.set_value(p, age["id"], c["id"], age_v)
        cases.set_value(p, gender["id"], c["id"], gender_v)
        if name == "A":
            wanted.append(c["id"])
    p.close()
    with _client(path) as client:
        created = _ok(client.post("/api/v1/queries/crosstab", json={
            "rows": [{"kind": "attribute", "attribute_id": age["id"]}],
            "columns": [{"kind": "attribute",
                         "attribute_id": gender["id"]}],
            "save": {"name": "Age x gender"},
        }))
        assert created["cells"] == [[1, 0], [0, 1]]
        mid = created["matrix_id"]
        cell = _ok(client.get(
            f"/api/v1/matrices/{mid}/cell", params={"row": 0, "col": 0}))
        assert cell["engine"] == "cases"
        assert sorted(c["case_id"] for c in cell["cases"]) == sorted(wanted)


def test_hierarchy_visualization_respects_selected_scope(tmp_path):
    path = tmp_path / "hierarchy-scope.qlx"
    p = Project.create(path, "Hierarchy scope")
    try:
        s1 = sources.add_text(p, "First", "alpha")
        s2 = sources.add_text(p, "Second", "alpha")
        trust = coding.create_code(p, "Trust")["id"]
        coding.assign_reference(p, trust, s1["item_id"], 0, 5)
        coding.assign_reference(p, trust, s2["item_id"], 0, 5)
        env = visualization.hierarchy_envelope(p, scope_ids=[s1["item_id"]])
        flat = env["data"]["flat"]
        node = next(r for r in flat if r["id"] == trust)
        assert node["references"] == 1
        assert node["sources"] == 1
        assert env["data"]["totals"]["references"] == 1
        assert env["meta"]["semantics"]["scope"] == "selection"
    finally:
        p.close()


def test_report_export_set_scope_includes_member_evidence(tmp_path):
    path = tmp_path / "report-set-scope.qlx"
    p = Project.create(path, "Report set scope")
    try:
        s1 = sources.add_text(p, "Pilot interview", "alpha beta")
        code = coding.create_code(p, "Trust")["id"]
        coding.assign_reference(p, code, s1["item_id"], 0, 5)
        aset = sets.create_static(p, "Pilot set", members=[s1["item_id"]])
        summary = reports.project_summary_data(p, scope_ids=[aset["item_id"]])
        assert summary["counts"]["sources"] == 1
        assert summary["counts"]["coding_references"] == 1
        data = exports.build_export_data(p, config={
            "schema_version": 2,
            "scope_ids": [aset["item_id"]],
            "blocks": ["summary", "extracts"],
        })
        payload = json.dumps(data, default=str)
        assert "Pilot interview" in payload
        assert "alpha" in payload
        # Unscoped project export also includes it, so compare that the set
        # scope did not resolve to an empty selection.
        assert data
    finally:
        p.close()
