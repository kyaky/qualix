"""Regression tests for comparative-analysis P1 findings (rereview5)."""

from __future__ import annotations

import json
from contextlib import contextmanager

from starlette.testclient import TestClient
from typer.testing import CliRunner

from qualix.cli import app as cli_app
from qualix.db import Project, new_id, utcnow
from qualix.services import (
    cases,
    coding,
    exports,
    matrices,
    privacy,
    queries,
    relations,
    sets,
    sources,
)
from qualix.web.app import create_app


def _invoke(path, *args):
    return CliRunner().invoke(
        cli_app, ["--project", str(path), "--json", *args],
        catch_exceptions=False)


def _json(path, *args):
    res = _invoke(path, *args)
    assert res.exit_code == 0, res.output
    return json.loads(res.output)


@contextmanager
def _client(path):
    client = TestClient(create_app(path), raise_server_exceptions=False)
    try:
        yield client
    finally:
        client.close()


def _ok(res):
    assert res.status_code == 200, f"{res.status_code}: {res.text}"
    return res.json()


def _group_cases(path, text="0123456789"):
    p = Project.create(path, "Comparative")
    s = sources.add_text(p, "S", text)["item_id"]
    q = coding.create_code(p, "Q")["id"]
    cls = cases.create_classification(p, "P")
    g = cases.create_attribute(p, cls["id"], "G", data_type="single_select")
    for opt in ("A", "B"):
        cases.add_attribute_option(p, g["id"], opt)
    ken = cases.create_case(p, "Ken")["id"]
    tom = cases.create_case(p, "Tom")["id"]
    cases.set_value(p, g["id"], ken, "A")
    cases.set_value(p, g["id"], tom, "B")
    p.close()
    return {"s": s, "q": q, "cls": cls["id"], "g": g["id"],
            "ken": ken, "tom": tom}


def _span(project, code_id, source_id, start, length, **kw):
    return coding.assign_reference(
        project, code_id, source_id, start, length, **kw)


# -- P1-12 region validation bounded by attachment ------------------------

def test_region_case_coding_respects_narrow_imported_attachment(tmp_path):
    path = tmp_path / "region.qlx"
    ids = _group_cases(path)
    p = Project.open(path)
    try:
        region = sources.add_region(p, ids["s"], "234567", start_x=2,
                                    length_x=6)
        now = utcnow()
        p.execute(
            "INSERT INTO coding_references (id, code_id, source_id, ref_type, "
            "region_id, start_x, length_x, created_at, modified_at) "
            "VALUES ('case-ref', ?, ?, 'coding', ?, 0, 2, ?, ?)",
            (ids["ken"], ids["s"], region["id"], now, now))
        p.commit()
    finally:
        p.close()
    bad = _invoke(path, "case", "code", "Ken", ids["q"],
                  "--source", ids["s"], "--range", "6:8")
    assert bad.exit_code == 1, bad.output
    ok = _json(path, "case", "code", "Ken", ids["q"],
               "--source", ids["s"], "--range", "2:4")
    assert ok["reference"]["region_id"] == region["id"]


# -- P1-13 region-bound row attachments reject unbound refs ----------------

def test_region_bound_row_attachment_ignores_unbound_row_reference(tmp_path):
    path = tmp_path / "rowregion.qlx"
    ids = _group_cases(path)
    p = Project.open(path)
    try:
        region = sources.add_region(p, ids["s"], "0123", start_x=0,
                                    length_x=4)
        now = utcnow()
        # Imported Ken row 1 col 0 reference bound to region R.
        p.execute(
            "INSERT INTO coding_references (id, code_id, source_id, ref_type, "
            "region_id, start_x, length_x, start_y, length_y, start_z, "
            "created_at, modified_at) VALUES ('k-row', ?, ?, 'rows', ?, "
            "0, 1, 1, 1, 0, ?, ?)",
            (ids["ken"], ids["s"], region["id"], now, now))
        # Q row ref at same coordinates but with region_id NULL.
        p.execute(
            "INSERT INTO coding_references (id, code_id, source_id, ref_type, "
            "start_x, length_x, start_y, length_y, start_z, created_at, "
            "modified_at) VALUES ('q-row', ?, ?, 'rows', 0, 1, 1, 1, 0, ?, ?)",
            (ids["q"], ids["s"], now, now))
        p.commit()
    finally:
        p.close()
    out = _json(path, "crosstab", "--code", "Q", "--by-attribute", "G",
                "--scope", "Ken", "--metric", "references")
    assert out["cells"] == [[0, 0]]


# -- P1-14 mixed scopes clip disjoint evidence -----------------------------

def test_mixed_case_and_source_scope_clips_shared_source_evidence(tmp_path):
    path = tmp_path / "mixed.qlx"
    ids = _group_cases(path)
    t = sources.add_text(Project.open(path), "T", "uncoded")["item_id"]
    p = Project.open(path)
    try:
        cases.link_sources(p, ids["ken"], [ids["s"]], link_kind="span",
                           spans=[{"start_x": 0, "length_x": 3}])
        cases.link_sources(p, ids["tom"], [ids["s"]], link_kind="span",
                           spans=[{"start_x": 6, "length_x": 4}])
        cases.link_sources(p, ids["tom"], [t], link_kind="whole")
        _span(p, ids["q"], ids["s"], 0, 10)
    finally:
        p.close()
    out = {}
    for m in ("references", "cases", "sources", "characters"):
        out[m] = _json(path, "crosstab", "--code", "Q", "--by-attribute", "G",
                       "--scope", "Ken", "--scope", "T",
                       "--metric", m)["cells"][0]
    assert out["references"] == [1, 0], out
    assert out["cases"] == [1, 0], out
    assert out["sources"] == [1, 0], out
    assert out["characters"] == [3, 0], out


# -- P1-15 dynamic attribute set scope -------------------------------------

def test_dynamic_attribute_set_scope_matches_case_scope(tmp_path):
    path = tmp_path / "dynamic-attr.qlx"
    ids = _group_cases(path)
    p = Project.open(path)
    try:
        cases.link_sources(p, ids["ken"], [ids["s"]], link_kind="span",
                           spans=[{"start_x": 0, "length_x": 3}])
        cases.link_sources(p, ids["tom"], [ids["s"]], link_kind="span",
                           spans=[{"start_x": 6, "length_x": 4}])
        _span(p, ids["q"], ids["s"], 6, 4)
        dyn = sets.create_dynamic(p, "B cases", {
            "type": "attribute", "attribute_id": ids["g"], "value": "B"})
    finally:
        p.close()
    out = {}
    for m in ("references", "characters", "cases", "sources"):
        out[m] = _json(path, "crosstab", "--code", "Q", "--by-attribute", "G",
                       "--scope", "B cases", "--metric", m)["cells"][0]
    assert out["references"] == [0, 1], out
    assert out["characters"] == [0, 4], out


# -- P1-16 case-scoped extracts stay within attachment --------------------

def test_case_scoped_masked_extract_clips_passage_and_labels(tmp_path):
    path = tmp_path / "extract-scope.qlx"
    p = Project.create(path, "Extracts")
    s = sources.add_text(p, "S", "yes private answer")["item_id"]
    q = coding.create_code(p, "Q")["id"]
    ken = cases.create_case(p, "Ken")["id"]
    tom = cases.create_case(p, "Tom")["id"]
    cases.link_sources(p, ken, [s], link_kind="span",
                       spans=[{"start_x": 0, "length_x": 3}])
    cases.link_sources(p, tom, [s], link_kind="span",
                       spans=[{"start_x": 4, "length_x": 14}])
    _span(p, q, s, 0, 18)
    try:
        data = exports.build_export_data(p, config={
            "blocks": ["extracts"], "scope_ids": [ken],
            "redaction": "masked"})
        text = json.dumps(data, default=str)
        extracts = data.get("extracts") or []
        assert extracts, data.keys()
        assert extracts[0]["length_x"] == 3
        assert extracts[0]["quote"] == "yes"
        assert "private answer" not in extracts[0]["quote"]
        assert "Tom" not in extracts[0].get("case", "")
        assert "Tom" not in text or "CASE-" in text
    finally:
        p.close()


# -- P1-17 filtered matrix exports keep scope and identity -----------------

def test_filtered_matrix_export_keeps_case_scope_and_distinct_refs(tmp_path):
    path = tmp_path / "matrix-export.qlx"
    ids = _group_cases(path)
    p = Project.open(path)
    try:
        cases.link_sources(p, ids["ken"], [ids["s"]], link_kind="span",
                           spans=[{"start_x": 0, "length_x": 3}])
        cases.link_sources(p, ids["tom"], [ids["s"]], link_kind="span",
                           spans=[{"start_x": 6, "length_x": 4}])
        _span(p, ids["q"], ids["s"], 6, 4)
    finally:
        p.close()
    saved = _json(path, "crosstab", "--code", "Q", "--by-attribute", "G",
                  "--scope", "Ken", "--metric", "references", "--save", "M")
    assert saved["cells"] == [[0, 0]]
    p = Project.open(path)
    try:
        data = exports.build_export_data(p, config={
            "blocks": ["matrices"], "scope_ids": [ids["ken"]]})
        cell = data["matrices"][0]
        assert cell["cells"] == [[0, 0]], cell
    finally:
        p.close()

    # Overlapping references on a whole-linked source keep reference identity.
    path2 = tmp_path / "matrix-export2.qlx"
    ids2 = _group_cases(path2)
    p = Project.open(path2)
    try:
        cases.link_sources(p, ids2["ken"], [ids2["s"]], link_kind="whole")
        _span(p, ids2["q"], ids2["s"], 0, 5)
        _span(p, ids2["q"], ids2["s"], 3, 5)
    finally:
        p.close()
    saved2 = _json(path2, "crosstab", "--code", "Q", "--by-attribute", "G",
                   "--metric", "references", "--save", "M2")
    assert saved2["cells"] == [[2, 0]]
    p = Project.open(path2)
    try:
        data2 = exports.build_export_data(p, config={
            "blocks": ["matrices"], "scope_ids": [ids2["ken"]]})
        assert data2["matrices"][0]["cells"] == [[2, 0]], data2["matrices"]
    finally:
        p.close()


# -- P1-18 numeric predicates exact equality/precision ---------------------

def test_numeric_attribute_predicates_equality_and_big_integers(tmp_path):
    path = tmp_path / "numbers.qlx"
    ids = _group_cases(path)
    p = Project.open(path)
    try:
        cls = ids["cls"]
        age = cases.create_attribute(p, cls, "Age", data_type="number")
        big = cases.create_attribute(p, cls, "Big", data_type="integer")
        cases.link_sources(p, ids["ken"], [ids["s"]], link_kind="whole")
        cases.set_value(p, age["id"], ids["ken"], 12)
        cases.set_value(p, big["id"], ids["ken"], 9007199254740993)
        _span(p, ids["q"], ids["s"], 0, 3)
    finally:
        p.close()
    for desc in ({"attribute": "Age", "value": 12},
                 {"attribute": "Age", "value": 12.0},
                 {"attribute": "Big", "op": ">",
                  "value": 9007199254740992}):
        out = _json(path, "compare", "--rows-json",
                    json.dumps([{"code": "Q"}]), "--columns-json",
                    json.dumps([desc]), "--metric", "references")
        assert out["cells"] == [[1]], (desc, out)


# -- P1-19 unassigned predicate uses cases only ----------------------------

def test_unassigned_case_predicate_excludes_unlinked_sources(tmp_path):
    path = tmp_path / "unassigned.qlx"
    ids = _group_cases(path)
    t = sources.add_text(Project.open(path), "T", "other")["item_id"]
    p = Project.open(path)
    try:
        cases.link_sources(p, ids["ken"], [ids["s"]], link_kind="whole")
        _span(p, ids["q"], ids["s"], 0, 3)
        _span(p, ids["q"], t, 0, 3)
    finally:
        p.close()
    out = _json(path, "compare", "--rows-json",
                json.dumps([{"code": "Q"}]), "--columns-json",
                json.dumps([{"attribute": "G", "unassigned": True}]),
                "--metric", "cases")
    assert out["cells"] == [[0]], out


# -- P1-20 list predicate honors operator ----------------------------------

def test_list_attribute_predicate_honors_not_equal_operator(tmp_path):
    path = tmp_path / "list-op.qlx"
    ids = _group_cases(path)
    p = Project.open(path)
    try:
        cases.link_sources(p, ids["ken"], [ids["s"]], link_kind="whole")
        _span(p, ids["q"], ids["s"], 0, 3)
    finally:
        p.close()
    out = _json(path, "compare", "--rows-json",
                json.dumps([{"code": "Q"}]), "--columns-json",
                json.dumps([{"attribute": "G", "op": "!=",
                             "values": ["A"]}]), "--metric", "references")
    assert out["cells"] == [[0]], out


# -- P1-21 item descriptors under scope ------------------------------------

def test_item_descriptors_resolve_codes_and_case_attachments(tmp_path):
    path = tmp_path / "items.qlx"
    ids = _group_cases(path)
    p = Project.open(path)
    try:
        cases.link_sources(p, ids["ken"], [ids["s"]], link_kind="whole")
        _span(p, ids["q"], ids["s"], 0, 3)
    finally:
        p.close()

    def run(cols, scope=None):
        args = ["compare", "--rows-json", json.dumps([{"code": "Q"}]),
                "--columns-json", json.dumps(cols), "--metric", "references"]
        if scope:
            args += ["--scope", scope]
        return _json(path, *args)["cells"]

    assert run([{"paths": ["Q"]}]) == [[1]]
    assert run([{"paths": ["Q"]}], "S") == [[1]]
    assert run([{"paths": ["Ken"]}]) == [[1]]
    assert run([{"paths": ["S"]}], "S") == [[1]]


# -- P1-22 matrix/crosstab reference dispatch ------------------------------

def test_standard_matrix_and_crosstab_reference_dispatch_agree(tmp_path):
    path = tmp_path / "dispatch.qlx"
    ids = _group_cases(path)
    p = Project.open(path)
    try:
        cases.link_sources(p, ids["ken"], [ids["s"]], link_kind="whole")
        _span(p, ids["q"], ids["s"], 0, 5)
        _span(p, ids["q"], ids["s"], 3, 5)
    finally:
        p.close()
    with _client(path) as client:
        saved = _ok(client.post("/api/v1/queries/matrix", json={
            "rows": [{"kind": "code", "id": ids["q"]}],
            "columns": [{"kind": "attribute_value",
                         "attribute_id": ids["g"], "value": "A"}],
            "count": "references", "save": {"name": "Saved"}}))
        assert saved["cells"] == [[2]], saved
        mid = saved["matrix_id"]
        rerun = _ok(client.get(f"/api/v1/matrices/{mid}"))
        assert rerun["recomputed"]["cells"] == [[2]]
        assert rerun["up_to_date"] is True
    p = Project.open(path)
    try:
        code_desc = {"kind": "code", "id": ids["q"]}
        attr_desc = {"kind": "attribute_value", "attribute_id": ids["g"],
                     "value": "A"}
        assert queries.crosstab_matrix(p, [attr_desc], [code_desc])[
            "cells"] == [[2]]
        mixed = queries.crosstab_matrix(p, [code_desc], [attr_desc, code_desc])
        assert mixed["cells"] == [[2, 1]], mixed["cells"]
        hidden = queries.crosstab_matrix(
            p, [code_desc], [attr_desc], hidden_item_ids={ids["s"]})
        assert hidden["cells"] == [[0]], hidden["cells"]
    finally:
        p.close()


# -- P1-23 comparison staleness labels -------------------------------------

def test_saved_comparison_staleness_is_metric_and_rename_aware(tmp_path):
    path = tmp_path / "staleness.qlx"
    ids = _group_cases(path)
    p = Project.open(path)
    try:
        cases.link_sources(p, ids["ken"], [ids["s"]], link_kind="whole")
        _span(p, ids["q"], ids["s"], 0, 3)
    finally:
        p.close()
    rows = json.dumps([{"code": "Q"}])
    cols = json.dumps([{"attribute": "G", "value": "A"}])
    for metric in ("references", "sources", "characters", "cases"):
        out = _json(path, "compare", "--rows-json", rows,
                    "--columns-json", cols, "--metric", metric,
                    "--save", f"M-{metric}")
        mid = out["matrix_id"]
        p = Project.open(path)
        try:
            rerun = matrices.rerun(p, mid)
            assert rerun["up_to_date"] is True, (metric, rerun)
        finally:
            p.close()
    # Renaming the attribute makes a saved cases comparison stale.
    attr = cases.get_attribute(Project.open(path), ids["g"])
    p = Project.open(path)
    try:
        cases.update_attribute(p, ids["g"], name="Group")
        saved_id = matrices.list_saved(p)
        target = next(m["item_id"] for m in saved_id if m["name"] == "M-cases")
        rerun = matrices.rerun(p, target)
        assert rerun["stale"] is True, rerun
    finally:
        p.close()


# -- P1-24 merge keeps literal attribute values in saved matrices ----------

def test_merge_does_not_rewrite_literal_attribute_values(tmp_path):
    path = tmp_path / "literal-matrix.qlx"
    ids = _group_cases(path)
    p = Project.open(path)
    try:
        ident = cases.create_attribute(p, ids["cls"], "ID", data_type="text")
        cases.link_sources(p, ids["ken"], [ids["s"]], link_kind="whole")
        cases.set_value(p, ident["id"], ids["ken"], ids["tom"])
        _span(p, ids["q"], ids["s"], 0, 3)
    finally:
        p.close()
    out = _json(path, "crosstab", "--code", "Q", "--by-attribute", "ID",
                "--save", "M")
    assert out["cells"] == [[1]]
    mid = out["matrix_id"]
    _json(path, "case", "merge", "Ken", "Tom", "--yes")
    p = Project.open(path)
    try:
        rerun = matrices.rerun(p, mid)
        assert rerun["recomputed"]["cells"] == [[1]]
        assert rerun["up_to_date"] is True
    finally:
        p.close()


# -- P1-25 saved crosstabs with empty/long axes rerun ----------------------

def test_saved_crosstabs_with_empty_and_long_axes_rerun(tmp_path):
    path = tmp_path / "empty-axis.qlx"
    ids = _group_cases(path)
    p = Project.open(path)
    try:
        title = cases.create_attribute(p, ids["cls"], "Title",
                                       data_type="text")
        cases.link_sources(p, ids["ken"], [ids["s"]], link_kind="whole")
        _span(p, ids["q"], ids["s"], 0, 3)
    finally:
        p.close()
    empty = _json(path, "crosstab", "--code", "Q", "--by-attribute", "Title",
                  "--save", "Empty")
    assert empty["cells"] == [[]]
    p = Project.open(path)
    try:
        rerun_empty = matrices.rerun(p, empty["matrix_id"])
        assert rerun_empty["recomputed"]["cells"] == [[]]
        assert rerun_empty["up_to_date"] is True
        cases.set_value(p, title["id"], ids["ken"], "A" * 201)
    finally:
        p.close()
    long = _json(path, "crosstab", "--code", "Q", "--by-attribute", "Title",
                 "--save", "Long")
    assert long["cells"] == [[1]]
    p = Project.open(path)
    try:
        rerun_long = matrices.rerun(p, long["matrix_id"])
        assert rerun_long["recomputed"]["cells"] == [[1]]
        assert rerun_long["up_to_date"] is True
    finally:
        p.close()
