"""QQL parser/evaluator API and CLI tests."""

from __future__ import annotations

import json

import pytest
from starlette.testclient import TestClient

from qualix.db import Project
from qualix.services import coding, qql, queries, sources
from qualix.web.app import create_app


def _setup(p):
    src = sources.add_text(p, "Doc", "0123456789abcdefghijABCDEFGHIJ")
    a = coding.create_code(p, "Alpha")["id"]
    b = coding.create_code(p, "Beta")["id"]
    c = coding.create_code(p, "Gamma")["id"]
    child = coding.create_code(p, "Sub", parent_id=a)["id"]
    trust = coding.create_code(p, "trust", parent_id=a)["id"]
    coding.create_code(p, "risk", parent_id=a)
    coding.create_code(p, "negative", parent_id=a)
    coding.code_span(p, a, src["item_id"], 0, 10)
    coding.code_span(p, b, src["item_id"], 5, 10)
    coding.code_span(p, c, src["item_id"], 15, 10)
    return {"src": src["item_id"], "a": a, "b": b, "c": c, "child": child,
            "trust": trust}


def test_qql_parse_precedence_parens_not_and_normalization():
    import tempfile
    from pathlib import Path
    p = Project.create(Path(tempfile.mkdtemp()) / "qql.qlx", "QQL")
    try:
        ids = _setup(p)
        parsed = qql.parse_qql(
            p, 'code("Alpha") OR code("Beta") AND NOT code("Gamma")')
        tree = parsed["criteria"]
        assert tree["op"] == "OR"
        assert tree["children"][0] == {
            "code_id": ids["a"], "include_children": True}
        and_node = tree["children"][1]
        assert and_node["op"] == "AND"
        assert and_node["children"][1] == {
            "op": "NOT",
            "children": [{"code_id": ids["c"],
                          "include_children": True}]}
        assert parsed["normalized"] == (
            'OR(code("Alpha"), AND(code("Beta"), NOT(code("Gamma"))))')
        parens = qql.parse_qql(
            p, '(code("Alpha") OR code("Beta")) AND code_exact("Gamma")')
        assert parens["criteria"]["op"] == "AND"
        assert parens["criteria"]["children"][1] == {
            "code_id": ids["c"], "include_children": False}
        by_id = qql.parse_qql(p, f'code("{ids["a"]}")')
        assert by_id["criteria"]["code_id"] == ids["a"]
        child_path = p.scalar(
            "SELECT hierarchical_name FROM items WHERE id = ?", (ids["child"],))
        # Both natural single-backslash paths and escaped backslashes resolve.
        by_path = qql.parse_qql(p, f'code("{child_path}")')
        assert by_path["criteria"]["code_id"] == ids["child"]
        escaped_path = child_path.replace("\\", "\\\\")
        by_escaped = qql.parse_qql(p, f'code("{escaped_path}")')
        assert by_escaped["criteria"]["code_id"] == ids["child"]
        trust_path = p.scalar(
            "SELECT hierarchical_name FROM items WHERE id = ?", (ids["trust"],))
        by_trust = qql.parse_qql(p, f'code("{trust_path}")')
        assert by_trust["criteria"]["code_id"] == ids["trust"]
        for child_name in ("risk", "negative"):
            path = f"{p.scalar('SELECT hierarchical_name FROM items WHERE id = ?', (ids['a'],))}\\{child_name}"
            assert qql.parse_qql(p, f'code("{path}")')["codes"][0]["name"] == child_name
        escaped = qql.parse_qql(p, 'code("Alpha")')
        assert escaped["codes"][0]["name"] == "Alpha"
        assert qql.parse_qql(p, 'code("Alpha", false)')["criteria"][
            "include_children"] is False
    finally:
        p.close()


def test_qql_errors():
    import tempfile
    from pathlib import Path
    p = Project.create(Path(tempfile.mkdtemp()) / "qql-err.qlx", "QQL Err")
    try:
        _setup(p)
        for expr in ("", "   ", 'code("Missing")', 'code("Alpha"',
                     'code("Alpha") AND', 'code("Alpha") XOR code("Beta")',
                     'code("")', 'code(Alpha)', '"unterminated',
                     'code("Alpha") code("Beta")', "code(\"Alpha\\"):
            with pytest.raises(ValueError):
                qql.parse_qql(p, expr)
        with pytest.raises(ValueError):
            qql.parse_qql(p, 'code("Alpha")' + " OR code(\"Alpha\")" * 600)
        with pytest.raises(ValueError):
            qql.parse_qql(p, "(" * 60 + 'code("Alpha")' + ")" * 60)
        with pytest.raises(ValueError):
            qql.evaluate_qql(p, 'code("Alpha")', scope_ids=["missing"])
        with pytest.raises(ValueError):
            qql.parse_qql(p, 5)  # type: ignore[arg-type]
    finally:
        p.close()


def test_qql_evaluate_matches_coding_query_and_scope():
    import tempfile
    from pathlib import Path
    p = Project.create(Path(tempfile.mkdtemp()) / "qql-eval.qlx", "QQL Eval")
    try:
        ids = _setup(p)
        res = qql.evaluate_qql(p, 'code("Alpha") AND NOT code("Beta")')
        segs = res["result"]["sources"][0]["segments"]
        assert segs == [{"start": 0, "length": 5, "text": "01234"}]
        assert res["total_segments"] == 1
        direct = queries.coding_query(p, res["criteria"])
        assert direct["total_segments"] == 1
        overlap = qql.evaluate_qql(p, 'code("Alpha") OR code("Beta")')
        assert overlap["total_segments"] == 1
        assert overlap["result"]["sources"][0]["segments"][0]["length"] == 15
        grouped = qql.evaluate_qql(
            p, 'code("Alpha") AND (NOT code("Beta") AND NOT code("Gamma"))')
        assert grouped["result"]["sources"][0]["segments"] == [
            {"start": 0, "length": 5, "text": "01234"}]
        nested_neg = qql.evaluate_qql(
            p, 'code("Alpha") AND NOT NOT code("Beta")')
        assert nested_neg["result"]["sources"][0]["segments"] == [
            {"start": 5, "length": 5, "text": "56789"}]
        grouped_or = qql.evaluate_qql(
            p, 'code("Alpha") AND NOT (code("Beta") OR code("Gamma"))')
        assert grouped_or["result"]["sources"][0]["segments"] == [
            {"start": 0, "length": 5, "text": "01234"}]
        assert qql.evaluate_qql(p, 'NOT code("Alpha")')["total_segments"] == 0
        both = qql.evaluate_qql(p, 'code("Alpha") AND code("Beta")')
        assert both["result"]["sources"][0]["segments"] == [
            {"start": 5, "length": 5, "text": "56789"}]
        scoped = qql.evaluate_qql(
            p, 'code("Gamma")', scope_ids=[ids["src"]])
        assert scoped["total_segments"] == 1
        empty_scope = qql.evaluate_qql(
            p, 'code("Gamma")', scope_ids=[])
        # Empty list is treated as unscoped by sources_for_scope.
        assert empty_scope["total_segments"] == 1
        code_scope = qql.evaluate_qql(
            p, 'code("Alpha")', scope_ids=[ids["a"]])
        assert code_scope["total_segments"] == 1
        assert code_scope["result"]["sources"][0]["segments"] == [
            {"start": 0, "length": 10, "text": "0123456789"}]
    finally:
        p.close()


def test_qql_source_count_is_unique_across_regions():
    import tempfile
    from pathlib import Path
    p = Project.create(Path(tempfile.mkdtemp()) / "qql-region.qlx", "QQL Region")
    try:
        src = sources.add_text(p, "Doc", "0123456789abcdefghij")
        region = sources.add_region(p, src["item_id"], "0123456789",
                                    length_x=10)
        alpha = coding.create_code(p, "Alpha")["id"]
        coding.code_span(p, alpha, src["item_id"], 0, 5)
        coding.code_span(p, alpha, src["item_id"], 0, 5,
                         region_id=region["id"])
        res = qql.evaluate_qql(p, 'code("Alpha")')
        assert res["total_segments"] == 2
        assert len(res["result"]["sources"]) == 2
        assert res["source_count"] == 1
    finally:
        p.close()


def test_qql_api_and_cli(tmp_path):
    from typer.testing import CliRunner

    from qualix.cli import app as cli_app

    path = tmp_path / "qql-api.qlx"
    p = Project.create(path, "QQL API")
    ids = _setup(p)
    p.close()
    client = TestClient(create_app(path))
    r = client.post("/api/queries/qql", json={
        "expression": 'code("Alpha") AND NOT code("Beta")',
        "scope_ids": [ids["src"]]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total_segments"] == 1
    assert body["normalized"].startswith("AND(")
    assert client.post("/api/queries/qql",
                       json={"expression": 5}).status_code == 400
    assert client.post("/api/queries/qql",
                       json={"expression": 'code("Nope")'}).status_code == 400
    assert client.post("/api/queries/qql",
                       json={"expression": 'code("Alpha")',
                             "bogus": 1}).status_code == 400
    assert client.post("/api/queries/qql",
                       json={"expression": 'code("Alpha")',
                             "scope_ids": ["missing"]}).status_code == 400
    assert client.post("/api/queries/qql",
                       json={"expression": 'code("Alpha")',
                             "scope_ids": None}).status_code == 400
    openapi = client.get("/api/v1/openapi.json").json()["paths"]
    assert "/api/v1/queries/qql" in openapi
    assert "post" in openapi["/api/v1/queries/qql"]

    runner = CliRunner()
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "qql",
        'code("Alpha") AND NOT code("Beta")'])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["total_segments"] == 1
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "qql", 'code("Nope")'])
    assert res.exit_code == 1 and "error" in json.loads(res.output)
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "qql", 'code("Alpha")',
        "--parse-only"])
    assert res.exit_code == 0
    assert json.loads(res.output)["normalized"] == 'code("Alpha")'


def _run_spans(project, tree):
    res = queries.coding_query(project, tree)
    return [(s["start"], s["start"] + s["length"])
            for row in res["sources"] for s in row["segments"]]


def test_nested_not_inside_proximity_queries():
    import tempfile
    from pathlib import Path
    p = Project.create(Path(tempfile.mkdtemp()) / "qql-near.qlx", "QQL Near")
    try:
        src = sources.add_text(p, "Doc", "0123456789")["item_id"]
        a = coding.create_code(p, "A")["id"]
        b = coding.create_code(p, "B")["id"]
        c = coding.create_code(p, "C")["id"]
        coding.code_span(p, a, src, 0, 6)
        coding.code_span(p, b, src, 2, 2)
        coding.code_span(p, c, src, 5, 3)
        not_b_and_a = {"op": "AND", "children": [
            {"code_id": a}, {"op": "NOT", "children": [{"code_id": b}]}]}
        near = {"op": "NEAR", "distance": 1,
                "children": [not_b_and_a, {"code_id": c}]}
        assert _run_spans(p, near) == [(4, 6)]
        preceding = {"op": "PRECEDING", "distance": 5,
                     "children": [not_b_and_a, {"code_id": c}]}
        assert _run_spans(p, preceding) == [(0, 2)]
        surrounding = {"op": "SURROUNDING",
                       "children": [not_b_and_a, {"code_id": c}]}
        assert _run_spans(p, surrounding) == []
    finally:
        p.close()


def test_media_coordinate_sources_support_not_and_double_negation():
    import tempfile
    from pathlib import Path
    from qualix.constants import SourceFormat

    p = Project.create(Path(tempfile.mkdtemp()) / "qql-media.qlx", "QQL Media")
    try:
        src = sources.add_text(
            p, "Audio", "", subtype=SourceFormat.AUDIO)["item_id"]
        a = coding.create_code(p, "A")["id"]
        b = coding.create_code(p, "B")["id"]
        coding.code_span(p, a, src, 100, 300)
        coding.code_span(p, b, src, 200, 100)
        assert _run_spans(p, {"code_id": a}) == [(100, 400)]
        assert _run_spans(p, {"op": "NOT", "children": [
            {"op": "NOT", "children": [{"code_id": a}]}]}) == [(100, 400)]
        expected = [(100, 200), (300, 400)]
        assert _run_spans(p, {"op": "AND", "children": [
            {"code_id": a},
            {"op": "NOT", "children": [{"code_id": b}]}]}) == expected
        assert _run_spans(p, {"op": "ANDNOT", "children": [
            {"code_id": a}, {"code_id": b}]}) == expected
    finally:
        p.close()
