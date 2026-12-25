"""End-to-end acceptance tests for queries, matrices, sets, framework,
visualisation, reports and comparative CLI workflows.

Each test drives the feature the way a researcher would: build a small
project, use the service layer / HTTP API / CLI, and assert the result is
complete, persisted, validated and usable.  Spec references point at the
domain dossiers in ``research/gap-backlog``.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from qualix.cli import app as cli_app
from qualix.db import Project
from qualix.services import (
    ai as ai_svc,
    audit,
    cases,
    coding,
    framework,
    items,
    matrices,
    qql,
    queries,
    relations,
    reports,
    saved_queries,
    search,
    sets,
    sources,
)
from qualix.web.app import create_app


# -- helpers --------------------------------------------------------------

@contextmanager
def _client(path: Path):
    client = TestClient(create_app(path), raise_server_exceptions=False)
    try:
        yield client
    finally:
        client.close()


def _ok(res, status: int = 200):
    assert res.status_code == status, f"{res.status_code}: {res.text}"
    return res.json()


def _run_cli(path: Path, *args: str):
    return CliRunner().invoke(
        cli_app, ["--project", str(path), "--json", *args],
        catch_exceptions=False)


def _json_cli(path: Path, *args: str):
    res = _run_cli(path, *args)
    assert res.exit_code == 0, res.output
    return json.loads(res.output)


def _segments(result) -> dict[str, list[tuple[int, int]]]:
    return {
        row["source_id"]: [(s["start"], s["length"]) for s in row["segments"]]
        for row in result["sources"]
    }


def _owner(project: Project) -> str:
    return project.scalar(
        "SELECT id FROM users ORDER BY created_at, id LIMIT 1")


def _span(project: Project, code_id: str, source_id: str,
          start: int, length: int):
    return coding.code_span(project, code_id, source_id, start, length)


def _ok_cli_json(res):
    assert res.exit_code == 0, res.output
    return json.loads(res.output)


def _rows_close(actual, expected, *, abs: float = 1e-9):
    assert len(actual) == len(expected), (actual, expected)
    for got, want in zip(actual, expected):
        if isinstance(want, (list, tuple)):
            _rows_close(got, want, abs=abs)
        else:
            assert got == pytest.approx(want, abs=abs), (actual, expected)


# -- 1. coding_query ------------------------------------------------------

def test_coding_query_operators_codes_lists_scope_and_api(tmp_path):
    """GAP-QRY-01 / GAP-MAT-01: boolean + proximity operators, code lists,
    hierarchical children and scope filtering, persisted across reopen."""
    path = tmp_path / "coding-query.qlx"
    p = Project.create(path, "Coding Query Acceptance")
    folder = items.create(p, type="folder", name="Field")
    s1 = sources.add_text(p, "Interview 1", "0123456789abcdefghij")
    s2 = sources.add_text(p, "Interview 2", "klmnopqrst",
                          parent_id=folder["id"])
    parent = coding.create_code(p, "Parent")
    a = coding.create_code(p, "A", parent_id=parent["id"])["id"]
    b = coding.create_code(p, "B")["id"]
    c = coding.create_code(p, "C")["id"]
    d = coding.create_code(p, "D")["id"]
    w = coding.create_code(p, "Wrapper")["id"]

    # Source 1: A [0,6), B [4,8), C [10,14), D [15,18), W [0,14)
    _span(p, a, s1["item_id"], 0, 6)
    _span(p, b, s1["item_id"], 4, 4)
    _span(p, c, s1["item_id"], 10, 4)
    _span(p, d, s1["item_id"], 15, 3)
    _span(p, w, s1["item_id"], 0, 14)
    # Source 2: A [0,4), B [5,9), C [2,7)
    _span(p, a, s2["item_id"], 0, 4)
    _span(p, b, s2["item_id"], 5, 4)
    _span(p, c, s2["item_id"], 2, 5)

    sid1, sid2 = s1["item_id"], s2["item_id"]

    # OR merges overlapping spans per source.
    r_or = queries.coding_query(p, {"op": "OR", "children": [
        {"code_id": a}, {"code_id": b}]})
    assert r_or["total_segments"] == 3 and r_or["source_count"] == 2
    assert _segments(r_or) == {sid1: [(0, 8)], sid2: [(0, 4), (5, 4)]}

    # AND intersects compatible ranges.
    r_and = queries.coding_query(p, {"op": "AND", "children": [
        {"code_id": a}, {"code_id": b}]})
    assert _segments(r_and) == {sid1: [(4, 2)]}

    # AND NOT subtracts from the positive anchor.
    r_not = queries.coding_query(p, {"op": "AND", "children": [
        {"code_id": a}, {"op": "NOT", "children": [{"code_id": b}]}]})
    assert _segments(r_not) == {sid1: [(0, 4)], sid2: [(0, 4)]}

    # NEAR uses gap characters (distance 1 matches, distance 0 does not).
    r_near = queries.coding_query(p, {"op": "NEAR", "distance": 1,
                                      "children": [{"code_id": c}, {"code_id": d}]})
    assert _segments(r_near) == {sid1: [(10, 4)]}
    r_near0 = queries.coding_query(p, {"op": "NEAR", "distance": 0,
                                       "children": [{"code_id": c}, {"code_id": d}]})
    assert r_near0["total_segments"] == 0

    # PRECEDING is directional and honours an optional distance.
    r_prec = queries.coding_query(p, {"op": "PRECEDING", "distance": 5,
                                      "children": [{"code_id": b}, {"code_id": c}]})
    assert _segments(r_prec) == {sid1: [(4, 4)]}
    r_prec_rev = queries.coding_query(p, {"op": "PRECEDING", "distance": 5,
                                          "children": [{"code_id": c}, {"code_id": b}]})
    assert r_prec_rev["total_segments"] == 0
    r_prec_unbounded = queries.coding_query(p, {"op": "PRECEDING", "children": [
        {"code_id": c}, {"code_id": d}]})
    assert _segments(r_prec_unbounded) == {sid1: [(10, 4)]}

    # SURROUNDING keeps only first operands containing the second.
    r_surr = queries.coding_query(p, {"op": "SURROUNDING", "children": [
        {"code_id": w}, {"code_id": c}]})
    assert _segments(r_surr) == {sid1: [(0, 14)]}
    r_surr_rev = queries.coding_query(p, {"op": "SURROUNDING", "children": [
        {"code_id": c}, {"code_id": w}]})
    assert r_surr_rev["total_segments"] == 0

    # codes[] leaf union.
    r_list = queries.coding_query(p, {"codes": [a, d]})
    assert r_list["total_segments"] == 3
    assert _segments(r_list) == {
        sid1: [(0, 6), (15, 3)], sid2: [(0, 4)]}

    # A parent code includes descendants by default; exact opt-out is empty
    # because the parent itself was never coded.
    r_children = queries.coding_query(p, {"code_id": parent["id"]})
    assert _segments(r_children) == {sid1: [(0, 6)], sid2: [(0, 4)]}
    r_exact = queries.coding_query(p, {
        "code_id": parent["id"], "include_children": False})
    assert r_exact["total_segments"] == 0

    # Scope: folder -> only its source; code scope -> sources where the code
    # occurs; parent code scope includes child code codings.
    assert _segments(queries.coding_query(
        p, {"code_id": a}, scope_ids=[folder["id"]])) == {sid2: [(0, 4)]}
    assert _segments(queries.coding_query(
        p, {"op": "OR", "children": [{"code_id": a}, {"code_id": b}]},
        scope_ids=[sid1])) == {sid1: [(0, 8)]}
    scoped_parent = queries.coding_query(p, {"code_id": a},
                                         scope_ids=[parent["id"]])
    assert scoped_parent["source_count"] == 2
    assert scoped_parent["total_segments"] == 2

    p.close()

    # Persistence across reopen.
    p = Project.open(path, readonly=True)
    try:
        assert _segments(queries.coding_query(
            p, {"op": "OR", "children": [{"code_id": a}, {"code_id": b}]})
        ) == {sid1: [(0, 8)], sid2: [(0, 4), (5, 4)]}
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()

    # HTTP API contract and validation.
    with _client(path) as client:
        body = _ok(client.post("/api/queries/coding", json={
            "criteria": {"op": "OR", "children": [
                {"code_id": a}, {"code_id": b}]},
            "scope_ids": [sid1],
        }))
        assert _segments(body) == {sid1: [(0, 8)]}
        bad = client.post("/api/queries/coding", json={
            "criteria": {"op": "XOR", "children": [
                {"code_id": a}, {"code_id": b}]}})
        assert bad.status_code == 400
        assert "unknown operator" in bad.json()["error"]


# -- 2. QQL ---------------------------------------------------------------

def _seed_qql_project(project: Project):
    text = "0123456789abcdefghijABCDEFGHIJ"  # 30 chars
    s1 = sources.add_text(project, "Doc", text)
    s2 = sources.add_text(project, "Scope source", "scopeonly")
    theme = coding.create_code(project, "Theme")["id"]
    trust = coding.create_code(project, "Trust", parent_id=theme)["id"]
    risk = coding.create_code(project, "Risk", parent_id=theme)["id"]
    isolation = coding.create_code(project, "Isolation")["id"]
    scope = coding.create_code(project, "Scope")["id"]
    _span(project, theme, s1["item_id"], 0, 10)
    _span(project, trust, s1["item_id"], 0, 10)
    _span(project, risk, s1["item_id"], 5, 10)
    _span(project, isolation, s1["item_id"], 15, 10)
    _span(project, scope, s2["item_id"], 0, 5)
    return {
        "s1": s1["item_id"], "s2": s2["item_id"], "theme": theme,
        "trust": trust, "risk": risk, "isolation": isolation,
        "scope": scope,
    }


def test_qql_parse_evaluate_normalize_errors_and_cli(tmp_path):
    """GAP-QRY-02 (v1 grammar): precedence, normalisation, resolution,
    evaluation, scope and actionable errors across service/API/CLI."""
    path = tmp_path / "qql.qlx"
    p = Project.create(path, "QQL Acceptance")
    ids = _seed_qql_project(p)
    expr = 'code("Trust") OR code("Isolation") AND NOT code("Risk")'

    parsed = qql.parse_qql(p, expr)
    tree = parsed["criteria"]
    assert tree["op"] == "OR"
    assert tree["children"][0] == {
        "code_id": ids["trust"], "include_children": True}
    assert tree["children"][1]["op"] == "AND"
    assert tree["children"][1]["children"][1] == {
        "op": "NOT",
        "children": [{"code_id": ids["risk"], "include_children": True}]}

    trust_path = p.scalar(
        "SELECT hierarchical_name FROM items WHERE id = ?", (ids["trust"],))
    risk_path = p.scalar(
        "SELECT hierarchical_name FROM items WHERE id = ?", (ids["risk"],))

    def esc(value: str) -> str:
        return value.replace("\\", "\\\\")

    expected_norm = (
        f'OR(code("{esc(trust_path)}"), '
        f'AND(code("Isolation"), NOT(code("{esc(risk_path)}"))))')
    assert parsed["normalized"] == expected_norm
    assert {c["name"] for c in parsed["codes"]} == {
        "Trust", "Isolation", "Risk"}

    # Precedence: AND binds tighter than OR; parentheses change the spans.
    res = qql.evaluate_qql(p, expr)
    assert res["total_segments"] == 2 and res["source_count"] == 1
    assert _segments(res["result"]) == {ids["s1"]: [(0, 10), (15, 10)]}
    grouped = qql.evaluate_qql(
        p, '(code("Trust") OR code("Isolation")) AND NOT code("Risk")')
    assert _segments(grouped["result"]) == {ids["s1"]: [(0, 5), (15, 10)]}

    both = qql.evaluate_qql(p, 'code("Trust") AND code("Risk")')
    assert _segments(both["result"]) == {ids["s1"]: [(5, 5)]}
    double_not = qql.evaluate_qql(p, 'code("Trust") AND NOT NOT code("Risk")')
    assert _segments(double_not["result"]) == {ids["s1"]: [(5, 5)]}
    assert qql.evaluate_qql(p, 'NOT code("Theme")')["total_segments"] == 0

    # Parent includes descendants; exact / false exclude them.
    assert _segments(qql.evaluate_qql(p, 'code("Theme")')["result"]) == {
        ids["s1"]: [(0, 15)]}
    assert _segments(qql.evaluate_qql(p, 'code_exact("Theme")')["result"]) == {
        ids["s1"]: [(0, 10)]}
    assert _segments(qql.evaluate_qql(p, 'code("Theme", false)')["result"]) == {
        ids["s1"]: [(0, 10)]}

    # Resolution by name (case-insensitive), UUID and hierarchical path.
    assert _segments(qql.evaluate_qql(p, 'code("trust")')["result"]) == {
        ids["s1"]: [(0, 10)]}
    assert qql.parse_qql(p, f'code("{ids["trust"]}")')["criteria"]["code_id"] == ids["trust"]
    assert qql.parse_qql(p, f'code("{trust_path}")')["criteria"]["code_id"] == ids["trust"]
    assert qql.parse_qql(
        p, f'code("{esc(trust_path)}")')["criteria"]["code_id"] == ids["trust"]

    # Scope filtering and validation.
    assert qql.evaluate_qql(p, 'code("Scope")')["total_segments"] == 1
    assert qql.evaluate_qql(
        p, 'code("Scope")', scope_ids=[ids["s1"]])["total_segments"] == 0
    assert qql.evaluate_qql(
        p, 'code("Scope")', scope_ids=[ids["s2"]])["total_segments"] == 1
    assert qql.evaluate_qql(
        p, 'code("Scope")', scope_ids=[])["total_segments"] == 1
    assert qql.evaluate_qql(
        p, 'code("Scope")', scope_ids=[ids["trust"]])["total_segments"] == 0
    with pytest.raises(ValueError):
        qql.evaluate_qql(p, 'code("Scope")', scope_ids=["missing"])
    with pytest.raises(ValueError):
        qql.evaluate_qql(p, 'code("Scope")', scope_ids="bad")

    # Ambiguous names and syntax/semantic errors are actionable.
    p1 = coding.create_code(p, "P1")["id"]
    p2 = coding.create_code(p, "P2")["id"]
    coding.create_code(p, "Dup", parent_id=p1)
    coding.create_code(p, "Dup", parent_id=p2)
    with pytest.raises(qql.QQLError, match="ambiguous"):
        qql.parse_qql(p, 'code("Dup")')
    for bad in (
        "", "   ", 'code("Missing")', 'code("Theme"', 'code("Theme") AND',
        'code("Theme") XOR code("Isolation")', 'code("")', "code(Theme)",
        '"unterminated', 'code("Theme") code("Isolation")',
        'code("Theme")' + ' OR code("Theme")' * 600,
        "(" * 60 + 'code("Theme")' + ")" * 60,
    ):
        with pytest.raises(ValueError):
            qql.parse_qql(p, bad)
    with pytest.raises(ValueError):
        qql.parse_qql(p, 5)  # type: ignore[arg-type]
    p.close()

    # API contract: success, aliases and strict 400 responses.
    with _client(path) as client:
        body = _ok(client.post("/api/queries/qql", json={
            "expression": expr, "scope_ids": [ids["s1"]]}))
        assert body["normalized"] == expected_norm
        assert body["total_segments"] == 2
        assert body["source_count"] == 1
        assert _segments(body["result"]) == {ids["s1"]: [(0, 10), (15, 10)]}
        assert "codes" in body and "criteria" in body
        assert _ok(client.post("/api/v1/queries/qql", json={
            "expression": 'code("Scope")', "scope_ids": [ids["s2"]]}))[
            "total_segments"] == 1
        for payload in (
            {}, {"expression": 5},
            {"expression": 'code("Missing")'},
            {"expression": 'code("Theme"'},
            {"expression": 'code("Theme")', "bogus": 1},
            {"expression": 'code("Theme")', "scope_ids": ["missing"]},
            {"expression": 'code("Theme")', "scope_ids": None},
        ):
            r = client.post("/api/queries/qql", json=payload)
            assert r.status_code == 400, (payload, r.status_code, r.text)
            assert "error" in r.json()

    # CLI: parse-only, evaluation with scope and friendly error exit.
    out = _json_cli(path, "qql", expr, "--scope", ids["s1"])
    assert out["total_segments"] == 2
    parsed_out = _json_cli(path, "qql", expr, "--parse-only")
    assert parsed_out["normalized"] == expected_norm
    assert "result" not in parsed_out
    bad_cli = _run_cli(path, "qql", 'code("Missing")')
    assert bad_cli.exit_code == 1
    assert "error" in json.loads(bad_cli.output)
    assert "Traceback" not in bad_cli.output

    p = Project.open(path, readonly=True)
    try:
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_qql_v11_path_proximity_parse_only_structured_errors_and_help(tmp_path):
    """Spec GAP-QRY-02 (QQL v1.1): slash path normalisation, proximity
    functions, structured errors, parse_only and the help endpoint."""
    path = tmp_path / "qql-v11.qlx"
    p = Project.create(path, "QQL v1.1 Acceptance")
    src = sources.add_text(p, "Doc", "alpha beta gamma delta")
    theme = coding.create_code(p, "Theme")["id"]
    trust = coding.create_code(p, "Trust", parent_id=theme)["id"]
    risk = coding.create_code(p, "Risk")["id"]
    outer = coding.create_code(p, "Outer")["id"]
    _span(p, trust, src["item_id"], 0, 5)    # alpha
    _span(p, risk, src["item_id"], 6, 4)     # beta
    _span(p, outer, src["item_id"], 0, 10)   # alpha beta
    issues: list[str] = []

    # 1. Slash-separated hierarchical path resolves (normalised to backslash).
    try:
        parsed = qql.parse_qql(p, 'code("Theme/Trust")')
        if parsed["criteria"]["code_id"] != trust:
            issues.append("code(\"Theme/Trust\") resolved to the wrong code")
    except Exception as exc:  # noqa: BLE001
        issues.append(f"slash path normalisation rejected: {exc}")

    # 2. Proximity functions evaluate like their criteria trees.
    for expression, expected in (
        ('near(code("Trust"), code("Risk"), 1)', (0, 5)),
        ('preceding(code("Trust"), code("Risk"), 5)', (0, 5)),
        ('surrounding(code("Outer"), code("Risk"))', (0, 10)),
    ):
        try:
            res = qql.evaluate_qql(p, expression)
            segs = [(s["start"], s["length"])
                    for row in res["result"]["sources"]
                    for s in row["segments"]]
            if segs != [expected]:
                issues.append(
                    f"{expression} returned {segs}, expected {[expected]}")
        except Exception as exc:  # noqa: BLE001
            issues.append(f"{expression} failed: {exc}")

    # 3. Structured QQLError fields.
    try:
        qql.parse_qql(p, 'code("Theme"')
        issues.append("unterminated expression did not raise")
    except qql.QQLError as exc:  # type: ignore[misc]
        for attr in ("error_type", "position", "snippet", "hint"):
            if not hasattr(exc, attr):
                issues.append(f"QQLError lacks structured field '{attr}'")
    except Exception as exc:  # noqa: BLE001
        issues.append(f"wrong exception type for syntax error: {exc}")

    p.close()

    with _client(path) as client:
        # 4. parse_only returns parsed keys without evaluation.
        r = client.post("/api/queries/qql", json={
            "expression": 'near(code("Trust"), code("Risk"), 1)',
            "parse_only": True})
        if r.status_code != 200:
            issues.append(f"parse_only request returned {r.status_code}: {r.text}")
        else:
            body = r.json()
            for key in ("normalized", "criteria", "codes"):
                if key not in body:
                    issues.append(f"parse_only response missing '{key}'")
            if "result" in body or "total_segments" in body:
                issues.append("parse_only response unexpectedly evaluated")

        # 5. Structured API error payload.
        r = client.post("/api/queries/qql", json={"expression": 'code("Theme"'})
        if r.status_code != 400:
            issues.append(f"invalid QQL returned HTTP {r.status_code}")
        else:
            payload = r.json()
            for key in ("error", "error_type", "position", "snippet", "hint"):
                if key not in payload:
                    issues.append(f"QQL 400 payload missing '{key}'")

        # 6. Help endpoint documents grammar/functions.
        r = client.get("/api/queries/qql/help")
        if r.status_code != 200:
            issues.append(f"QQL help endpoint returned {r.status_code}")
        else:
            help_body = r.json()
            for key in ("grammar", "operators", "precedence", "functions",
                        "examples", "limits"):
                if key not in help_body:
                    issues.append(f"QQL help missing '{key}'")
            names = {f.get("name") for f in help_body.get("functions", [])}
            missing = {"near", "preceding", "surrounding", "code", "case",
                       "attr"} - names
            if missing:
                issues.append(
                    "QQL help missing functions: " + ", ".join(sorted(missing)))

    assert not issues, "QQL v1.1 gaps:\n" + "\n".join(f"- {i}" for i in issues)


# -- 3. saved queries -----------------------------------------------------

def test_saved_queries_coding_and_qql_create_run_rerun_after_changes(tmp_path):
    """GAP-QRY-01 / QRY-03: create, validate, run and rerun saved coding/QQL
    queries after data changes, deleted codes, edits and undo."""
    path = tmp_path / "saved-queries.qlx"
    p = Project.create(path, "Saved Queries Acceptance")
    src = sources.add_text(p, "Interview", "alpha beta gamma")
    trust = coding.create_code(p, "Trust")["id"]
    care = coding.create_code(p, "Care")["id"]
    _span(p, trust, src["item_id"], 0, 5)   # alpha
    _span(p, care, src["item_id"], 6, 4)    # beta
    sid = src["item_id"]
    p.close()

    with _client(path) as client:
        coding_q = _ok(client.post("/api/saved-queries", json={
            "name": "Trust quotes", "query_type": "coding",
            "description": "All Trust coding",
            "criteria": {"criteria": {"code_id": trust},
                         "scope_ids": [sid]}}))["query"]
        qql_q = _ok(client.post("/api/saved-queries", json={
            "name": "Trust without care", "query_type": "qql",
            "criteria": {"expression": 'code("Trust") AND NOT code("Care")'}}))["query"]
        coding_id, qql_id = coding_q["item_id"], qql_q["item_id"]
        assert coding_q["query_type"] == "coding"
        assert qql_q["query_type"] == "qql"

        coding_list = _ok(client.get("/api/saved-queries?type=coding"))
        assert coding_list["count"] == 1
        assert coding_list["queries"][0]["item_id"] == coding_id
        assert _ok(client.get("/api/saved-queries?type=qql"))["count"] == 1
        assert client.get("/api/saved-queries?type=bogus").status_code == 400
        assert client.get("/api/saved-queries?bogus=1").status_code == 400

        run_coding = _ok(client.post(f"/api/saved-queries/{coding_id}/run"))
        assert run_coding["total"] == 1
        assert run_coding["result"]["sources"][0]["segments"][0]["text"] == "alpha"
        run_qql = _ok(client.post(f"/api/saved-queries/{qql_id}/run"))
        assert run_qql["total"] == 1
        assert run_qql["result"]["result"]["total_segments"] == 1

        # Creation validation: malformed types, criteria, names and scopes.
        for payload in (
            {"name": "No type", "criteria": {"query": "x"}},
            {"name": "Bad type", "query_type": "bogus", "criteria": {}},
            {"name": "Bad name/x", "query_type": "text_search",
             "criteria": {"query": "x"}},
            {"name": "Bad coding", "query_type": "coding",
             "criteria": {"criteria": {"op": "XOR", "children": [
                 {"code_id": trust}]}}},
            {"name": "Missing code", "query_type": "coding",
             "criteria": {"criteria": {"code_id": "missing"}}},
            {"name": "Bad qql", "query_type": "qql",
             "criteria": {"expression": 'code("Missing")'}},
            {"name": "Bad scope", "query_type": "coding",
             "criteria": {"criteria": {"code_id": trust},
                          "scope_ids": ["missing"]}},
        ):
            r = client.post("/api/saved-queries", json=payload)
            assert r.status_code == 400, (payload, r.status_code, r.text)
        assert _ok(client.get("/api/saved-queries"))["count"] == 2

    # Researcher adds another Trust coding, then reruns both saved queries.
    p = Project.open(path)
    try:
        _span(p, trust, sid, 11, 5)  # gamma
    finally:
        p.close()

    with _client(path) as client:
        rerun_coding = _ok(client.post(f"/api/saved-queries/{coding_id}/run"))
        assert rerun_coding["total"] == 2
        texts = [s["text"] for row in rerun_coding["result"]["sources"]
                 for s in row["segments"]]
        assert texts == ["alpha", "gamma"]
        rerun_qql = _ok(client.post(f"/api/saved-queries/{qql_id}/run"))
        assert rerun_qql["total"] == 2

        # Editing the saved QQL criteria takes effect on the next run.
        updated = _ok(client.patch(f"/api/saved-queries/{qql_id}", json={
            "criteria": {"expression": 'code("Care")'}}))["query"]
        assert updated["name"] == "Trust without care"
        edited_run = _ok(client.post(f"/api/saved-queries/{qql_id}/run"))
        assert edited_run["total"] == 1
        assert edited_run["result"]["result"]["sources"][0]["segments"][0]["text"] == "beta"

        # Validation on update and missing resources.
        assert client.patch(f"/api/saved-queries/{qql_id}",
                            json={"criteria": None}).status_code == 400
        assert client.patch(f"/api/saved-queries/{qql_id}",
                            json={"bogus": 1}).status_code == 400
        assert client.get("/api/saved-queries/missing").status_code == 404

        # Delete with undo restores the saved query.
        assert _ok(client.delete(f"/api/saved-queries/{qql_id}"))["deleted"] is True
        assert client.get(f"/api/saved-queries/{qql_id}").status_code == 404
        assert _ok(client.post("/api/undo"))["undone"] is True
        restored = _ok(client.get(f"/api/saved-queries/{qql_id}"))["query"]
        assert restored["name"] == "Trust without care"

    # CLI run/list and error contract.
    cli_run = _json_cli(path, "saved-query", "run", coding_id)
    assert cli_run["total"] == 2
    cli_list = _json_cli(path, "saved-query", "list")
    assert cli_list["count"] == 2
    cli_bad = _run_cli(path, "saved-query", "add", "--name", "Bad",
                       "--type", "text_search", "--criteria", "{")
    assert cli_bad.exit_code == 1 and "error" in json.loads(cli_bad.output)

    # Deleting a referenced code makes rerun fail with an actionable 409;
    # undo restores both the code and the query's ability to run.
    p = Project.open(path)
    try:
        items.delete(p, care)
    finally:
        p.close()
    with _client(path) as client:
        broken = client.post(f"/api/saved-queries/{qql_id}/run")
        assert broken.status_code == 409, broken.text
        msg = broken.json()["error"].lower()
        assert ("deleted code" in msg or "code not found" in msg)
        assert "edit" in msg
        assert _ok(client.post("/api/undo"))["undone"] is True
        healed = _ok(client.post(f"/api/saved-queries/{qql_id}/run"))
        assert healed["total"] == 1
        assert _ok(client.get("/api/saved-queries"))["count"] == 2

    p = Project.open(path, readonly=True)
    try:
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_saved_query_results_snapshots_and_staleness_check(tmp_path):
    """Spec GAP-QRY-03: saved results snapshots are immutable and a freshness
    check reports result/criteria/source-query staleness."""
    path = tmp_path / "query-results.qlx"
    p = Project.create(path, "Query Results Acceptance")
    src = sources.add_text(p, "Interview", "alpha beta gamma")
    trust = coding.create_code(p, "Trust")["id"]
    care = coding.create_code(p, "Care")["id"]
    _span(p, trust, src["item_id"], 0, 5)
    _span(p, care, src["item_id"], 6, 4)
    q = saved_queries.create_query(
        p, name="Trust QQL", query_type="qql",
        criteria={"expression": 'code("Trust")'})
    qid = q["item_id"]
    sid = src["item_id"]
    p.close()

    issues: list[str] = []
    with _client(path) as client:
        r = client.post(f"/api/saved-queries/{qid}/results",
                        json={"name": "Trust snapshot"})
        if r.status_code != 200:
            issues.append(
                f"POST /api/saved-queries/{qid}/results -> {r.status_code}")
            listing = client.get("/api/query-results")
            if listing.status_code != 200:
                issues.append(
                    f"GET /api/query-results -> {listing.status_code}")
        else:
            result_item = r.json().get("query_result") or {}
            rid = result_item.get("item_id")
            if not rid:
                issues.append("saved snapshot response has no query_result.item_id")
            else:
                snapshot = _ok(client.get(f"/api/query-results/{rid}"))
                stored = snapshot.get("result", snapshot)
                assert stored.get("total") == 1
                # Adding a coding must not change the stored snapshot, but
                # the freshness check must report it stale.
                p2 = Project.open(path)
                try:
                    _span(p2, trust, sid, 11, 5)
                finally:
                    p2.close()
                still = _ok(client.get(f"/api/query-results/{rid}"))
                assert (still.get("result", still)).get("total") == 1
                check = _ok(client.get(f"/api/query-results/{rid}/check"))
                if not check.get("stale"):
                    issues.append("snapshot freshness check did not detect new coding")
                # Updating the saved criteria flags criteria_changed.
                p2 = Project.open(path)
                try:
                    saved_queries.update_query(
                        p2, qid,
                        criteria={"expression": 'code("Care")'})
                finally:
                    p2.close()
                check2 = _ok(client.get(f"/api/query-results/{rid}/check"))
                if not check2.get("stale"):
                    issues.append("snapshot freshness check did not detect criteria change")
                # Deleting the saved query keeps the snapshot readable.
                _ok(client.delete(f"/api/saved-queries/{qid}"))
                surviving = _ok(client.get(f"/api/query-results/{rid}"))
                if not surviving.get("source_query_missing"):
                    issues.append("snapshot did not survive source query deletion")
    assert not issues, "Saved query result gaps:\n" + "\n".join(
        f"- {i}" for i in issues)


# -- 4. matrices ----------------------------------------------------------

def test_matrix_metrics_attribute_operands_category_rollup_and_drilldown(tmp_path):
    """GAP-MAT-01 / IP-02: references/sources/characters metrics, case
    attribute operands, category forced roll-up vs theme own counts and
    cell-level evidence drill-down."""
    path = tmp_path / "matrix-metrics.qlx"
    p = Project.create(path, "Matrix Metrics Acceptance")
    s1 = sources.add_text(p, "S1", "0123456789abcdefghij")
    s2 = sources.add_text(p, "S2", "klmnopqrst")
    a = coding.create_code(p, "A")["id"]
    b = coding.create_code(p, "B")["id"]
    _span(p, a, s1["item_id"], 0, 10)
    _span(p, b, s1["item_id"], 5, 10)
    _span(p, a, s2["item_id"], 0, 5)
    _span(p, b, s2["item_id"], 0, 5)
    rows = [{"kind": "code", "id": a}]
    cols = [{"kind": "code", "id": b}]

    assert queries.matrix_coding(p, rows, cols, count="references")["cells"] == [[2]]
    assert queries.matrix_coding(p, rows, cols, count="sources")["cells"] == [[2]]
    assert queries.matrix_coding(p, rows, cols, count="characters")["cells"] == [[10]]

    # Theme keeps own references even when it has children; a category is
    # forced to roll up its subtree even if include_children=False.
    theme = coding.create_code(p, "Theme")["id"]
    kid = coding.create_code(p, "Kid", parent_id=theme)["id"]
    cat = coding.create_code(p, "Cat", role="category")["id"]
    sub = coding.create_code(p, "Sub", parent_id=cat)["id"]
    _span(p, theme, s1["item_id"], 15, 5)   # own span
    _span(p, kid, s1["item_id"], 0, 5)      # child span overlapping A/B
    _span(p, sub, s1["item_id"], 0, 5)      # category child span
    theme_rows = [{"kind": "code", "id": theme}]
    cat_rows = [{"kind": "code", "id": cat, "include_children": False}]
    assert queries.matrix_coding(p, theme_rows, theme_rows)["cells"] == [[1]]
    assert queries.matrix_coding(
        p, theme_rows, [{"kind": "code", "id": kid}])["cells"] == [[0]]
    assert queries.matrix_coding(p, cat_rows, cat_rows)["cells"] == [[1]]
    assert queries.matrix_coding(
        p, cat_rows, [{"kind": "code", "id": sub}])["cells"] == [[1]]

    # Case attribute operands: whole-source and span-restricted bindings.
    cls = cases.create_classification(p, "Participants")
    group = cases.create_attribute(p, cls["id"], "Group", data_type="text")
    east = cases.create_case(p, "East case")
    west = cases.create_case(p, "West case")
    cases.set_value(p, group["id"], east["id"], "East")
    cases.set_value(p, group["id"], west["id"], "West")
    cases.link_sources(p, east["id"], [s1["item_id"]], link_kind="whole")
    cases.link_sources(p, west["id"], [s2["item_id"]], link_kind="span",
                       spans=[{"start_x": 0, "length_x": 5}])
    east_col = [{"kind": "attribute_value", "attribute_id": group["id"],
                 "value": "East"}]
    west_col = [{"kind": "attribute_value", "attribute_id": group["id"],
                 "value": "West"}]
    assert queries.matrix_coding(
        p, rows, east_col, count="references")["cells"] == [[1]]
    assert queries.matrix_coding(
        p, rows, east_col, count="characters")["cells"] == [[10]]
    assert queries.matrix_coding(
        p, rows, west_col, count="references")["cells"] == [[1]]
    assert queries.matrix_coding(
        p, rows, west_col, count="characters")["cells"] == [[5]]

    # Drill-down returns the exact contributing references and segments.
    cell = queries.matrix_cell_references(p, rows, cols, 0, 0)
    assert cell["contributing_references"] == 4
    assert {r["code_name"] for r in cell["references"]} == {"A", "B"}
    by_source: dict[str, list[str]] = {}
    for ref in cell["references"]:
        by_source.setdefault(ref["source_id"], []).append(ref["coded_text"])
        assert ref["segments"] == [{"start": ref["segments"][0]["start"],
                                    "length": 5,
                                    "text": ref["coded_text"]}]
    assert by_source == {s1["item_id"]: ["56789", "56789"],
                         s2["item_id"]: ["klmno", "klmno"]}
    assert len(cell["intervals"]) == 2
    scoped_cell = queries.matrix_cell_references(
        p, rows, cols, 0, 0, scope_ids=[s1["item_id"]])
    assert scoped_cell["contributing_references"] == 2
    assert all(r["coded_text"] == "56789" for r in scoped_cell["references"])
    assert len(scoped_cell["intervals"]) == 1
    attr_cell = queries.matrix_cell_references(p, rows, east_col, 0, 0)
    assert attr_cell["contributing_references"] == 1
    assert attr_cell["references"][0]["code_name"] == "A"
    assert attr_cell["references"][0]["coded_text"] == "0123456789"

    with pytest.raises(ValueError, match="row index out of range"):
        queries.matrix_cell_references(p, rows, cols, 1, 0)
    with pytest.raises(ValueError, match="column index out of range"):
        queries.matrix_cell_references(p, rows, cols, 0, 1)

    assert audit.verify_chain(p)["ok"] is True
    p.close()


def test_matrix_http_save_rerun_staleness_cell_and_persistence(tmp_path):
    """GAP-MAT-02: save a matrix through the API, rerun for staleness after
    new coding, drill into a saved cell and persist across reopen."""
    path = tmp_path / "matrix-http.qlx"
    p = Project.create(path, "Matrix HTTP Acceptance")
    s1 = sources.add_text(p, "S1", "0123456789abcdefghij")
    s2 = sources.add_text(p, "S2", "klmnopqrst")
    a = coding.create_code(p, "A")["id"]
    b = coding.create_code(p, "B")["id"]
    _span(p, a, s1["item_id"], 0, 10)
    _span(p, b, s1["item_id"], 5, 10)
    _span(p, a, s2["item_id"], 0, 5)
    _span(p, b, s2["item_id"], 0, 5)
    sid2 = s2["item_id"]
    p.close()

    rows = [{"kind": "code", "id": a}]
    cols = [{"kind": "code", "id": b}]
    with _client(path) as client:
        saved = _ok(client.post("/api/v1/queries/matrix", json={
            "rows": rows, "columns": cols, "count": "references",
            "save": {"name": "Overlap all"}}))
        assert saved["cells"] == [[2]]
        mid = saved["matrix_id"]
        listing = _ok(client.get("/api/v1/matrices"))["matrices"]
        assert [m["name"] for m in listing] == ["Overlap all"]
        assert listing[0]["config"]["count"] == "references"
        rerun = _ok(client.get(f"/api/v1/matrices/{mid}"))
        assert rerun["stored"]["cells"] == [[2]]
        assert rerun["recomputed"]["cells"] == [[2]]
        assert rerun["up_to_date"] is True and rerun["stale"] is False
        cell = _ok(client.get(f"/api/v1/matrices/{mid}/cell",
                              params={"row": 0, "col": 0}))
        assert cell["contributing_references"] == 4
        assert {r["code_name"] for r in cell["references"]} == {"A", "B"}
        assert {r["coded_text"] for r in cell["references"]} == {
            "56789", "klmno"}
        assert len(cell["intervals"]) == 2

        # New disjoint codings on S2 make the stored matrix stale.
        p = Project.open(path)
        try:
            _span(p, a, sid2, 6, 4)
            _span(p, b, sid2, 6, 4)
        finally:
            p.close()
        rerun = _ok(client.get(f"/api/v1/matrices/{mid}"))
        assert rerun["stored"]["cells"] == [[2]]
        assert rerun["recomputed"]["cells"] == [[3]]
        assert rerun["stale"] is True and rerun["up_to_date"] is False
        all_cell = _ok(client.get(f"/api/v1/matrices/{mid}/cell",
                                  params={"row": 0, "col": 0}))
        assert all_cell["contributing_references"] == 6
        assert "qrst" in {r["coded_text"] for r in all_cell["references"]}

        assert client.get("/api/v1/matrices/missing").status_code == 404
        assert client.get(f"/api/v1/matrices/{mid}/cell",
                          params={"row": 9, "col": 0}).status_code == 400

    p = Project.open(path, readonly=True)
    try:
        saved_row = matrices.get(p, mid)
        assert saved_row is not None and saved_row["name"] == "Overlap all"
        assert saved_row["data"]["cells"] == [[2]]
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_matrix_contract_validation_rejects_bad_count_operands_and_transform(tmp_path):
    """Spec GAP-MAT-02: invalid count/operand/transform/scope produce
    actionable 400s (never 404 for a bad count and never a silent zero)."""
    path = tmp_path / "matrix-validation.qlx"
    p = Project.create(path, "Matrix Validation Acceptance")
    src = sources.add_text(p, "S", "abc")
    code = coding.create_code(p, "C")["id"]
    _span(p, code, src["item_id"], 0, 3)
    p.close()

    issues: list[str] = []
    # Service: invalid count must raise ValueError with the documented text.
    p = Project.open(path, readonly=True)
    try:
        try:
            queries.matrix_coding(
                p, [{"kind": "code", "id": code}],
                [{"kind": "code", "id": code}], count="bogus")
            issues.append("matrix_coding(count='bogus') did not raise")
        except ValueError as exc:
            if "count must be" not in str(exc):
                issues.append(f"unexpected count error message: {exc}")
        except Exception as exc:  # noqa: BLE001
            issues.append(
                f"matrix_coding(count='bogus') raised {type(exc).__name__} "
                "instead of ValueError")
    finally:
        p.close()

    with _client(path) as client:
        bad_requests = [
            ("invalid count", {
                "rows": [{"kind": "code", "id": code}],
                "columns": [{"kind": "code", "id": code}],
                "count": "bogus"}),
            ("unknown operand field", {
                "rows": [{"kind": "code", "id": code, "bogus": 1}],
                "columns": [{"kind": "code", "id": code}]}),
            ("unknown code operand", {
                "rows": [{"kind": "code", "id": "missing"}],
                "columns": [{"kind": "code", "id": code}]}),
            ("invalid transform", {
                "rows": [{"kind": "code", "id": code}],
                "columns": [{"kind": "code", "id": code}],
                "transform": "diagonal"}),
            ("empty axes", {"rows": [], "columns": []}),
            ("unknown scope item", {
                "rows": [{"kind": "code", "id": code}],
                "columns": [{"kind": "code", "id": code}],
                "scope_ids": ["missing"]}),
        ]
        for label, payload in bad_requests:
            r = client.post("/api/v1/queries/matrix", json=payload)
            if r.status_code != 400:
                issues.append(
                    f"{label}: expected HTTP 400, got {r.status_code} "
                    f"({r.text[:120]})")
            else:
                body = r.json()
                if "error" not in body:
                    issues.append(f"{label}: 400 response has no error message")

    assert not issues, "Matrix validation gaps:\n" + "\n".join(
        f"- {i}" for i in issues)


# -- 5. crosstabs ---------------------------------------------------------

def _seed_case_crosstab(project: Project):
    cls = cases.create_classification(project, "Participants")
    age = cases.create_attribute(project, cls["id"], "Age Group",
                                 data_type="single_select")
    gender = cases.create_attribute(project, cls["id"], "Gender",
                                    data_type="single_select")
    for attr, options in ((age, ("old", "young")), (gender, ("F", "M"))):
        for option in options:
            cases.add_attribute_option(project, attr["id"], option)
    for name, age_v, gender_v in (
        ("A", "young", "F"), ("B", "young", "M"), ("C", "young", "M"),
        ("D", "old", "F"), ("E", "old", "F"), ("F", "old", "F"),
    ):
        case = cases.create_case(project, name)
        cases.set_value(project, age["id"], case["id"], age_v)
        cases.set_value(project, gender["id"], case["id"], gender_v)
    return {"age": age["id"], "gender": gender["id"]}


def test_crosstab_legacy_compare_percentages_save_and_rerun_staleness(tmp_path):
    """GAP-MAT-01 / MAT-04: case crosstab rows/columns/cells, CLI compare
    percentages, --save and matrices.rerun staleness detection."""
    path = tmp_path / "crosstab-legend.qlx"
    p = Project.create(path, "Crosstab Acceptance")
    ids = _seed_case_crosstab(p)
    res = queries.crosstab(p, ids["age"], ids["gender"])
    assert res["rows"] == ["old", "young"]
    assert res["columns"] == ["F", "M"]
    assert res["cells"] == [[3, 0], [1, 2]]
    assert res["count"] == "cases"
    subset = queries.crosstab(
        p, ids["age"], ids["gender"],
        row_values=["young"], col_values=["F", "M"])
    assert subset["rows"] == ["young"] and subset["cells"] == [[1, 2]]
    p.close()

    with _client(path) as client:
        legacy = _ok(client.post("/api/v1/queries/crosstab", json={
            "row_attribute_id": ids["age"],
            "col_attribute_id": ids["gender"]}))
        assert legacy == {"rows": ["old", "young"], "columns": ["F", "M"],
                          "cells": [[3, 0], [1, 2]], "count": "cases"}

    rows_json = json.dumps([
        {"attribute": "Age Group", "value": "old"},
        {"attribute": "Age Group", "value": "young"}])
    cols_json = json.dumps([
        {"attribute": "Gender", "value": "F"},
        {"attribute": "Gender", "value": "M"}])
    row_out = _json_cli(
        path, "compare", "--rows-json", rows_json, "--columns-json", cols_json,
        "--metric", "cases", "--percentages", "row", "--save", "Age by gender")
    assert row_out["rows"] == ["Age Group=old", "Age Group=young"]
    assert row_out["columns"] == ["Gender=F", "Gender=M"]
    assert row_out["cells"] == [[3, 0], [1, 2]]
    assert row_out["percentages"]["mode"] == "row"
    _rows_close(row_out["percentages"]["cells"],
                [[1.0, 0.0], [1 / 3, 2 / 3]])
    mid = row_out["id"]
    assert row_out["matrix_id"] == mid

    col_out = _json_cli(
        path, "compare", "--rows-json", rows_json, "--columns-json", cols_json,
        "--metric", "cases", "--percentages", "column")
    assert col_out["percentages"]["mode"] == "column"
    _rows_close(col_out["percentages"]["cells"],
                [[0.75, 0.0], [0.25, 1.0]])

    with _client(path) as client:
        rerun = _ok(client.get(f"/api/v1/matrices/{mid}"))
        assert rerun["stored"]["cells"] == [[3, 0], [1, 2]]
        assert rerun["recomputed"]["cells"] == [[3, 0], [1, 2]]
        assert rerun["up_to_date"] is True and rerun["stale"] is False
        assert rerun["config"]["count"] == "cases"

        # A new case with the same attributes makes the saved comparison stale.
        p = Project.open(path)
        try:
            case = cases.create_case(p, "G")
            cases.set_value(p, ids["age"], case["id"], "old")
            cases.set_value(p, ids["gender"], case["id"], "F")
        finally:
            p.close()
        stale = _ok(client.get(f"/api/v1/matrices/{mid}"))
        assert stale["stored"]["cells"] == [[3, 0], [1, 2]]
        assert stale["recomputed"]["cells"] == [[4, 0], [1, 2]]
        assert stale["stale"] is True and stale["up_to_date"] is False

    p = Project.open(path, readonly=True)
    try:
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_cli_crosstab_by_attribute_save_rerun_stale_and_errors(tmp_path):
    """GAP-MAT-04: CLI crosstab (code x attribute) with --save, rerun
    staleness, case-metric parity and friendly error envelopes."""
    path = tmp_path / "cli-crosstab.qlx"
    p = Project.create(path, "CLI Crosstab Acceptance")
    src = sources.add_text(p, "Interview 1", "alpha beta gamma delta")
    case = cases.create_case(p, "Ken")
    cases.link_sources(p, case["id"], [src["item_id"]], link_kind="whole")
    cls = cases.create_classification(p, "Participants")
    group = cases.create_attribute(p, cls["id"], "Group",
                                   data_type="single_select")
    cases.add_attribute_option(p, group["id"], "East")
    cases.set_value(p, group["id"], case["id"], "East")
    code = coding.create_code(p, "A")["id"]
    _span(p, code, src["item_id"], 0, 5)
    p.close()

    out = _json_cli(
        path, "crosstab", "--code", "A", "--by-attribute", "Group",
        "--metric", "references", "--save", "Codes by group")
    assert out["rows"] == ["A"]
    assert out["columns"] == ["East"]
    assert out["cells"] == [[1]]
    assert out["metric"] == "references"
    mid = out["id"]
    assert out["matrix_id"] == mid

    cases_out = _json_cli(
        path, "crosstab", "--code", "A", "--by-attribute", "Group",
        "--metric", "cases", "--save", "Cases by group")
    assert cases_out["cells"] == [[1]]
    cases_mid = cases_out["id"]

    with _client(path) as client:
        rerun = _ok(client.get(f"/api/v1/matrices/{mid}"))
        assert rerun["recomputed"]["cells"] == [[1]]
        assert rerun["up_to_date"] is True
        cases_rerun = _ok(client.get(f"/api/v1/matrices/{cases_mid}"))
        assert cases_rerun["recomputed"]["cells"] == [[1]]
        assert cases_rerun["up_to_date"] is True

        # Add a disjoint reference: reference metric becomes stale, case
        # metric still counts one case (span-aware case counting).
        p = Project.open(path)
        try:
            _span(p, code, src["item_id"], 7, 4)
        finally:
            p.close()
        stale = _ok(client.get(f"/api/v1/matrices/{mid}"))
        assert stale["stored"]["cells"] == [[1]]
        assert stale["recomputed"]["cells"] == [[2]]
        assert stale["stale"] is True and stale["up_to_date"] is False
        still_cases = _ok(client.get(f"/api/v1/matrices/{cases_mid}"))
        assert still_cases["recomputed"]["cells"] == [[1]]
        assert still_cases["up_to_date"] is True

    # Friendly JSON errors, no traceback.
    error_calls = [
        ("compare", "--rows-json", "[]", "--columns-json", "[]"),
        ("compare", "--rows-json", "[", "--columns-json", "[]"),
        ("compare", "--rows-json", '[{"code":"A"}]',
         "--columns-json", '[{"code":"A"}]', "--metric", "bogus"),
        ("compare", "--rows-json", '[{"code":"A"}]',
         "--columns-json", '[{"code":"A"}]', "--percentages", "diagonal"),
        ("crosstab", "--by-attribute", "Group"),
        ("crosstab", "--code", "A", "--by-attribute", "Missing"),
    ]
    for args in error_calls:
        res = _run_cli(path, *args)
        assert res.exit_code == 1, (args, res.exit_code, res.output)
        assert "Traceback" not in res.output
        payload = json.loads(res.output)
        assert payload.get("error"), (args, payload)

    p = Project.open(path, readonly=True)
    try:
        assert audit.verify_chain(p)["ok"] is True
        assert {m["name"] for m in matrices.list_saved(p)} == {
            "Codes by group", "Cases by group"}
    finally:
        p.close()


def test_crosstab_matrix_totals_transforms_save_and_rerun(tmp_path):
    """Spec GAP-MAT-01 / MAT-02: crosstab axes return labels, totals,
    grand_total and transformed percentages, can be saved and rerun."""
    path = tmp_path / "crosstab-matrix.qlx"
    p = Project.create(path, "Crosstab Matrix Acceptance")
    ids = _seed_case_crosstab(p)
    p.close()

    issues: list[str] = []
    with _client(path) as client:
        r = client.post("/api/v1/queries/crosstab", json={
            "rows": [
                {"kind": "attribute_value", "attribute_id": ids["age"],
                 "value": "old"},
                {"kind": "attribute_value", "attribute_id": ids["age"],
                 "value": "young"},
            ],
            "columns": [
                {"kind": "attribute_value", "attribute_id": ids["gender"],
                 "value": "F"},
                {"kind": "attribute_value", "attribute_id": ids["gender"],
                 "value": "M"},
            ],
            "transform": "row_percent",
            "save": {"name": "Age by gender"},
        })
        if r.status_code != 200:
            issues.append(f"new crosstab body returned {r.status_code}: {r.text}")
        else:
            body = r.json()
            if body.get("cells") != [[3, 0], [1, 2]]:
                issues.append(f"unexpected raw cells: {body.get('cells')}")
            for key in ("row_totals", "column_totals", "grand_total",
                        "transformed_cells", "matrix_id"):
                if key not in body:
                    issues.append(f"crosstab response missing '{key}'")
            if "row_totals" in body and body["row_totals"] != [3, 3]:
                issues.append(f"row_totals wrong: {body['row_totals']}")
            if "column_totals" in body and body["column_totals"] != [4, 2]:
                issues.append(f"column_totals wrong: {body['column_totals']}")
            if body.get("grand_total") != 6:
                issues.append(f"grand_total wrong: {body.get('grand_total')}")
            if "transformed_cells" in body:
                _rows_close(body["transformed_cells"],
                            [[100.0, 0.0], [100 / 3, 200 / 3]])
            mid = body.get("matrix_id")
            if not mid:
                issues.append(
                    "saved crosstab has no matrix_id; rerun/drilldown unavailable")
            else:
                rerun = _ok(client.get(f"/api/v1/matrices/{mid}"))
                if rerun.get("matrix_type") != "crosstab":
                    issues.append(
                        f"saved matrix_type is {rerun.get('matrix_type')!r}, "
                        "expected 'crosstab'")
                if rerun.get("recomputed", {}).get("cells") != [[3, 0], [1, 2]]:
                    issues.append("saved crosstab rerun cells changed")
                if not rerun.get("up_to_date"):
                    issues.append("freshly saved crosstab rerun reports stale")
    assert not issues, "Crosstab matrix gaps:\n" + "\n".join(
        f"- {i}" for i in issues)


# -- 6. comparisons -------------------------------------------------------

def test_coding_comparison_and_human_ai_comparison_metrics(tmp_path):
    """GAP-IRR-01 / IRR-06: character-level Cohen's kappa and agreement for
    code-vs-code and human-vs-AI comparisons, including hierarchy and scope."""
    path = tmp_path / "comparisons.qlx"
    p = Project.create(path, "Comparisons Acceptance")
    s1 = sources.add_text(p, "S1", "01234567890123456789")  # 20 chars
    s2 = sources.add_text(p, "S2", "abcdefghij")            # 10 chars
    a = coding.create_code(p, "A")["id"]
    b = coding.create_code(p, "B")["id"]
    parent = coding.create_code(p, "Parent")["id"]
    child = coding.create_code(p, "Child", parent_id=parent)["id"]
    h = coding.create_code(p, "H")["id"]
    _span(p, a, s1["item_id"], 0, 10)
    _span(p, b, s1["item_id"], 5, 10)
    _span(p, a, s2["item_id"], 0, 5)
    _span(p, b, s2["item_id"], 3, 4)
    _span(p, parent, s1["item_id"], 16, 4)
    _span(p, child, s1["item_id"], 5, 5)
    _span(p, h, s1["item_id"], 0, 10)
    uid = _owner(p)
    run = ai_svc.run_fake_suggestions(
        p, s1["item_id"], suggestions=[{
            "code_name": "H", "quote": "56789",
            "rationale": "ai suggestion", "confidence": 0.95}])
    ai_svc.confirm_suggestion(p, run["suggestions"][0]["id"], user_id=uid)

    all_res = queries.coding_comparison(p, a, b)
    assert all_res["chars_agreed"] == 7
    assert all_res["chars_only_a"] == 8
    assert all_res["chars_only_b"] == 7
    assert all_res["chars_neither"] == 8
    assert all_res["agreement"] == pytest.approx(0.5)
    assert all_res["kappa"] == pytest.approx(0.0)
    single = queries.coding_comparison(p, a, b, source_ids=[s1["item_id"]])
    assert single["chars_agreed"] == 5
    assert single["chars_only_a"] == 5
    assert single["chars_only_b"] == 5
    assert single["chars_neither"] == 5
    assert single["agreement"] == pytest.approx(0.5)

    own = queries.coding_comparison(
        p, parent, b, source_ids=[s1["item_id"]], include_children=False)
    assert (own["chars_agreed"], own["chars_only_a"], own["chars_only_b"],
            own["chars_neither"]) == (0, 4, 10, 6)
    assert own["kappa"] == pytest.approx(-0.4)
    rolled = queries.coding_comparison(
        p, parent, b, source_ids=[s1["item_id"]], include_children=True)
    assert (rolled["chars_agreed"], rolled["chars_only_a"],
            rolled["chars_only_b"], rolled["chars_neither"]) == (5, 4, 5, 6)
    assert rolled["agreement"] == pytest.approx(0.55)
    assert rolled["kappa"] == pytest.approx(0.1)
    with pytest.raises(ValueError, match="by_user"):
        queries.coding_comparison(p, a, b, by_user=True)

    hai = queries.human_ai_comparison(p, code_id=h)
    assert hai["comparison"] == "human_vs_ai"
    assert hai["ai_coder"]["name"] == "AI Agent"
    assert hai["ai_references"] == 1 and hai["human_references"] == 1
    assert hai["chars_agreed"] == 5
    assert hai["chars_only_ai"] == 0
    assert hai["chars_only_human"] == 5
    assert hai["chars_neither"] == 20
    assert hai["agreement"] == pytest.approx(25 / 30)
    assert hai["kappa"] == pytest.approx(4 / 7)
    s1_row = next(r for r in hai["sources"] if r["source_id"] == s1["item_id"])
    assert s1_row["spans_ai"] == [
        {"start": 5, "length": 5, "text": "56789"}]
    assert s1_row["spans_human"] == [
        {"start": 0, "length": 10, "text": "0123456789"}]
    assert s1_row["spans_agreed"] == [
        {"start": 5, "length": 5, "text": "56789"}]
    pooled = queries.human_ai_comparison(p)
    assert [c["code_id"] for c in pooled["by_code"]] == [h]
    assert pooled["ai_references"] == 1
    assert pooled["kappa"] == pytest.approx(4 / 7)
    assert audit.verify_chain(p)["ok"] is True
    p.close()

    with _client(path) as client:
        cmp_body = _ok(client.post("/api/v1/queries/coding-comparison", json={
            "code_a": a, "code_b": b, "source_ids": [s1["item_id"]]}))
        assert cmp_body["chars_agreed"] == 5
        assert cmp_body["agreement"] == pytest.approx(0.5)
        assert len(cmp_body["sources"]) == 1
        rolled_api = _ok(client.post("/api/v1/queries/coding-comparison", json={
            "code_a": parent, "code_b": b, "source_ids": [s1["item_id"]],
            "include_children": True}))
        assert rolled_api["chars_agreed"] == 5
        assert client.post("/api/v1/queries/coding-comparison", json={
            "code_a": a, "code_b": b, "by_user": True}).status_code == 400
        assert client.post("/api/v1/queries/coding-comparison", json={
            "code_a": a, "code_b": b, "bogus": 1}).status_code == 400
        assert client.post("/api/v1/queries/coding-comparison", json={
            "code_a": a, "code_b": b,
            "include_children": "yes"}).status_code == 400

        hai_api = _ok(client.post("/api/v1/queries/human-ai-comparison", json={
            "code_id": h}))
        assert hai_api["chars_agreed"] == 5
        assert hai_api["agreement"] == pytest.approx(25 / 30)
        assert hai_api["kappa"] == pytest.approx(4 / 7)
        agg_api = _ok(client.post("/api/v1/queries/human-ai-comparison", json={}))
        assert [c["code_id"] for c in agg_api["by_code"]] == [h]
        assert agg_api["ai_references"] == 1
        assert client.post("/api/v1/queries/human-ai-comparison", json={
            "code_id": h, "source_ids": [s1["item_id"], s1["item_id"]]
        }).status_code == 400
        assert client.post("/api/v1/queries/human-ai-comparison", json={
            "bogus": 1}).status_code == 400
        assert client.post("/api/v1/queries/human-ai-comparison", json={
            "code_id": "missing"}).status_code == 404


# -- 7. sets --------------------------------------------------------------

def test_sets_static_dynamic_members_evaluation_and_api(tmp_path):
    """GAP-SET-01 / SET-02 (implemented slice): static/dynamic sets,
    member add/remove with undo, re-evaluation and API persistence."""
    path = tmp_path / "sets.qlx"
    p = Project.create(path, "Sets Acceptance")
    s1 = sources.add_text(p, "Coded one", "alpha beta")
    s2 = sources.add_text(p, "Coded two", "gamma delta")
    uncoded = sources.add_text(p, "Plain", "nothing")
    heavy = coding.create_code(p, "Heavy")["id"]
    light = coding.create_code(p, "Light")["id"]
    _span(p, heavy, s1["item_id"], 0, 5)
    _span(p, heavy, s2["item_id"], 0, 5)
    _span(p, light, s1["item_id"], 6, 4)
    cls = cases.create_classification(p, "Participants")
    group = cases.create_attribute(p, cls["id"], "Group", data_type="text")
    east = cases.create_case(p, "East")
    west = cases.create_case(p, "West")
    cases.set_value(p, group["id"], east["id"], "East")
    cases.set_value(p, group["id"], west["id"], "West")

    static = sets.create_static(
        p, "Pilot", members=[s2["item_id"], s1["item_id"], s2["item_id"]])
    sid = static["item_id"]
    members = sets.members(p, sid)
    assert [m["item_id"] for m in members] == [s2["item_id"], s1["item_id"]]

    sets.add_member(p, sid, heavy)
    assert heavy in [m["item_id"] for m in sets.members(p, sid)]
    assert audit.undo_last(p)["undone"] is True
    assert heavy not in [m["item_id"] for m in sets.members(p, sid)]
    assert audit.redo_last(p)["redone"] is True
    assert heavy in [m["item_id"] for m in sets.members(p, sid)]

    sets.remove_member(p, sid, s1["item_id"])
    assert s1["item_id"] not in [m["item_id"] for m in sets.members(p, sid)]
    assert audit.undo_last(p)["undone"] is True
    assert s1["item_id"] in [m["item_id"] for m in sets.members(p, sid)]

    dyn_code = sets.create_dynamic(
        p, "Heavy codes", {"type": "code", "min_references": 2})
    assert [m["item_id"] for m in sets.members(p, dyn_code["item_id"])] == [heavy]
    # Dynamic membership re-evaluates as new coding arrives.
    _span(p, light, s2["item_id"], 6, 4)
    assert {m["item_id"] for m in sets.members(p, dyn_code["item_id"])} == {
        heavy, light}

    dyn_sources = sets.create_dynamic(
        p, "Coded sources", {"type": "source", "coded": True})
    assert [m["item_id"] for m in sets.members(p, dyn_sources["item_id"])] == [
        s1["item_id"], s2["item_id"]]
    dyn_text = sets.create_dynamic(
        p, "All text sources", {"type": "source", "format": "text"})
    assert {m["item_id"] for m in sets.members(p, dyn_text["item_id"])} == {
        s1["item_id"], s2["item_id"], uncoded["item_id"]}
    dyn_attr = sets.create_dynamic(
        p, "East cases", {"attr": {"attribute_id": group["id"], "value": "East"}})
    assert [m["item_id"] for m in sets.members(p, dyn_attr["item_id"])] == [
        east["id"]]
    with pytest.raises(ValueError, match="static"):
        sets.add_member(p, dyn_code["item_id"], uncoded["item_id"])
    assert audit.verify_chain(p)["ok"] is True
    p.close()

    with _client(path) as client:
        listing = _ok(client.get("/api/v1/sets"))["sets"]
        assert {"Pilot", "Heavy codes", "Coded sources", "All text sources",
                "East cases"} <= {s["name"] for s in listing}
        static_members = _ok(client.get(f"/api/v1/sets/{sid}/members"))["members"]
        assert {m["item_id"] for m in static_members} == {
            s2["item_id"], s1["item_id"], heavy}
        dyn_members = _ok(client.get(
            f"/api/v1/sets/{dyn_code['item_id']}/members"))["members"]
        assert {m["item_id"] for m in dyn_members} == {heavy, light}
        assert client.get("/api/v1/sets/missing/members").status_code == 404

        created = _ok(client.post("/api/v1/sets", json={
            "kind": "static", "name": "API static",
            "members": [s1["item_id"]]}))["set"]
        assert created["name"] == "API static"
        api_members = _ok(client.get(
            f"/api/v1/sets/{created['item_id']}/members"))["members"]
        assert [m["item_id"] for m in api_members] == [s1["item_id"]]
        created_dyn = _ok(client.post("/api/v1/sets", json={
            "kind": "dynamic", "name": "API dynamic",
            "criteria": {"type": "code", "min_references": 2}}))["set"]
        assert created_dyn["name"] == "API dynamic"
        api_dyn_members = _ok(client.get(
            f"/api/v1/sets/{created_dyn['item_id']}/members"))["members"]
        assert {m["item_id"] for m in api_dyn_members} == {heavy, light}

    p = Project.open(path, readonly=True)
    try:
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_sets_api_crud_validation_duplicate_add_and_system_sets(tmp_path):
    """Spec GAP-SET-02: strict set CRUD API, member add/remove endpoints,
    duplicate no-op, parsed criteria, dynamic validation and system sets."""
    path = tmp_path / "sets-api.qlx"
    p = Project.create(path, "Sets API Acceptance")
    src = sources.add_text(p, "S1", "alpha")
    code = coding.create_code(p, "C")["id"]
    p.close()

    issues: list[str] = []

    def expect(label: str, res, status: int):
        if res.status_code != status:
            issues.append(
                f"{label}: expected HTTP {status}, got {res.status_code} "
                f"({res.text[:140]})")
            return None
        return res.json()

    with _client(path) as client:
        static_body = expect("create static set", client.post(
            "/api/sets", json={"kind": "static", "name": "Pilot",
                               "members": [src["item_id"]]}), 200)
        sid = (static_body or {}).get("set", {}).get("item_id")
        dyn_body = expect("create dynamic set", client.post(
            "/api/sets", json={"kind": "dynamic", "name": "Coded",
                               "criteria": {"type": "code", "min_references": 1}}),
            200)
        did = (dyn_body or {}).get("set", {}).get("item_id")

        expect("unknown set kind", client.post(
            "/api/sets", json={"kind": "bogus", "name": "Bad kind"}), 400)
        expect("unknown dynamic criteria type", client.post(
            "/api/sets", json={"kind": "dynamic", "name": "Bad dyn",
                               "criteria": {"type": "bogus"}}), 400)
        expect("empty dynamic criteria", client.post(
            "/api/sets", json={"kind": "dynamic", "name": "Empty",
                               "criteria": {}}), 400)

        listing = client.get("/api/sets")
        if listing.status_code == 200:
            payload = listing.json()
            if "count" not in payload:
                issues.append("GET /api/sets response missing count")
            bad_criteria = [
                s for s in payload.get("sets", [])
                if s.get("name") in {"Pilot", "Coded"}
                and not isinstance(s.get("criteria"), dict)]
            if bad_criteria:
                issues.append("GET /api/sets leaves criteria unparsed as strings")
            if not any(s.get("item_id") == "system:all_sources"
                       for s in payload.get("sets", [])):
                issues.append("GET /api/sets?include_system=1 omits system sets")
        else:
            issues.append(f"GET /api/sets -> {listing.status_code}")

        system_list = client.get("/api/sets?include_system=1")
        if system_list.status_code == 200 and not any(
                s.get("item_id") == "system:all_sources"
                for s in system_list.json().get("sets", [])):
            issues.append("system sets absent from include_system=1 listing")

        if sid:
            expect("get one set", client.get(f"/api/sets/{sid}"), 200)
            expect("add member", client.post(
                f"/api/sets/{sid}/members", json={"item_id": code}), 200)
            expect("remove member", client.delete(
                f"/api/sets/{sid}/members/{code}"), 200)
            expect("rename set", client.patch(
                f"/api/sets/{sid}", json={"name": "Pilot renamed"}), 200)
        if did:
            expect("update dynamic criteria", client.patch(
                f"/api/sets/{did}",
                json={"criteria": {"type": "code", "min_references": 2}}), 200)
            expect("delete dynamic set", client.delete(f"/api/sets/{did}"), 200)

        # Duplicate add must return False and must not create an undo command.
        p2 = Project.open(path)
        try:
            if sid:
                present = {m["item_id"] for m in sets.members(p2, sid)}
                before = p2.scalar("SELECT COUNT(*) FROM command_journal")
                if code in present:
                    second = sets.add_member(p2, sid, code)
                    after = p2.scalar("SELECT COUNT(*) FROM command_journal")
                    if second is not False or after != before:
                        issues.append(
                            "duplicate add_member did not behave as a no-op "
                            f"(returned {second!r}, journal {before}->{after})")
                else:
                    added = sets.add_member(p2, sid, code)
                    after_add = p2.scalar("SELECT COUNT(*) FROM command_journal")
                    if added is not True or after_add != before + 1:
                        issues.append(
                            "sets.add_member/add returned "
                            f"{added!r}, journal {before}->{after_add}")
                    second = sets.add_member(p2, sid, code)
                    after_dup = p2.scalar("SELECT COUNT(*) FROM command_journal")
                    if second is not False or after_dup != after_add:
                        issues.append(
                            "duplicate add_member did not behave as a no-op "
                            f"(returned {second!r}, journal "
                            f"{after_add}->{after_dup})")
        finally:
            p2.close()

    assert not issues, "Sets API gaps:\n" + "\n".join(f"- {i}" for i in issues)


def test_sets_are_usable_as_scope_everywhere(tmp_path):
    """Spec GAP-SET-01: static/dynamic sets resolve as query, matrix, search
    and report scope instead of yielding silent zeros or whole-project data."""
    path = tmp_path / "set-scope.qlx"
    p = Project.create(path, "Set Scope Acceptance")
    s1 = sources.add_text(p, "Pilot interview", "alpha beta")
    s2 = sources.add_text(p, "Other interview", "alpha gamma")
    code = coding.create_code(p, "Q")["id"]
    _span(p, code, s1["item_id"], 0, 5)
    _span(p, code, s2["item_id"], 0, 5)
    pilot = sets.create_static(p, "Pilot set", members=[s1["item_id"]])
    sid = pilot["item_id"]
    dynamic = sets.create_dynamic(
        p, "Coded dynamic", {"type": "source", "coded": True})
    issues: list[str] = []

    # Coding query scoped to a set.
    res = queries.coding_query(p, {"code_id": code}, scope_ids=[sid])
    if res["total_segments"] != 1 or res["source_count"] != 1:
        issues.append(
            "coding_query scoped to static set returned "
            f"{res['total_segments']} segments in {res['source_count']} sources")
    elif res["sources"][0]["source_id"] != s1["item_id"]:
        issues.append("coding_query scoped to static set returned wrong source")

    # QQL scoped to a set.
    try:
        qres = qql.evaluate_qql(p, 'code("Q")', scope_ids=[sid])
        if qres["total_segments"] != 1:
            issues.append(
                f"QQL scoped to set returned {qres['total_segments']} segments")
    except Exception as exc:  # noqa: BLE001
        issues.append(f"QQL scoped to set failed: {exc}")

    # Matrix scoped to a set (static and dynamic).
    try:
        mres = queries.matrix_coding(
            p, [{"kind": "code", "id": code}],
            [{"kind": "code", "id": code}], scope_ids=[sid])
        if mres["cells"] != [[1]]:
            issues.append(f"matrix scoped to static set returned {mres['cells']}")
    except Exception as exc:  # noqa: BLE001
        issues.append(
            f"matrix scoped to static set failed: {type(exc).__name__}: {exc}")
    try:
        mres_dyn = queries.matrix_coding(
            p, [{"kind": "code", "id": code}],
            [{"kind": "code", "id": code}], scope_ids=[dynamic["item_id"]])
        if mres_dyn["cells"] != [[2]]:
            issues.append(
                f"matrix scoped to dynamic set returned {mres_dyn['cells']}")
    except Exception as exc:  # noqa: BLE001
        issues.append(
            f"matrix scoped to dynamic set failed: {type(exc).__name__}: {exc}")

    # Search scoped to a set.
    try:
        sres = search.text_search(p, "alpha", scope_ids=[sid])
        if sres["total"] != 1:
            issues.append(
                f"text_search scoped to set returned {sres['total']} hits")
    except Exception as exc:  # noqa: BLE001
        issues.append(f"text_search scoped to set failed: {exc}")

    # Report summary scoped to a set.
    try:
        report_data = reports.project_summary_data(p, scope_ids=[sid])
        counts = report_data["counts"]
        if counts["sources"] != 1 or counts["coding_references"] != 1:
            issues.append(
                "scoped project summary counts wrong: "
                f"sources={counts['sources']}, refs={counts['coding_references']}")
    except Exception as exc:  # noqa: BLE001
        issues.append(f"reports.project_summary_data(scope_ids=...) failed: {exc}")

    p.close()
    with _client(path) as client:
        r = client.get("/api/v1/reports/summary", params={"scope": sid})
        if r.status_code != 200:
            issues.append(f"GET /api/v1/reports/summary?scope=set -> {r.status_code}")
        else:
            counts = r.json()["data"]["counts"]
            if counts["sources"] != 1 or counts["coding_references"] != 1:
                issues.append(
                    "scoped report summary API ignored set scope: "
                    f"sources={counts['sources']}, refs={counts['coding_references']}")
        resolve = client.get("/api/v1/scopes/resolve", params={"ids": sid})
        if resolve.status_code != 200:
            issues.append(
                f"GET /api/v1/scopes/resolve?ids=set -> {resolve.status_code}")
        elif s1["item_id"] not in resolve.json().get("source_ids", []):
            issues.append("scope resolver did not expand the set to its source")

    assert not issues, "Set-scope gaps:\n" + "\n".join(
        f"- {i}" for i in issues)


# -- 8. framework matrices ------------------------------------------------

def _seed_framework(project: Project):
    s1 = sources.add_text(project, "S1", "alpha beta gamma")
    s2 = sources.add_text(project, "S2", "beta gamma")
    case = cases.create_case(project, "Ken")
    cases.link_sources(project, case["id"], [s1["item_id"]], link_kind="whole")
    theme = coding.create_code(project, "Theme")["id"]
    child = coding.create_code(project, "Child", parent_id=theme)["id"]
    cat = coding.create_code(project, "Cat", role="category")["id"]
    pos = coding.create_code(project, "Pos", parent_id=cat)["id"]
    _span(project, theme, s1["item_id"], 0, 5)
    _span(project, child, s1["item_id"], 6, 4)
    _span(project, pos, s1["item_id"], 11, 5)
    _span(project, theme, s2["item_id"], 0, 4)
    _span(project, pos, s2["item_id"], 5, 5)
    return {
        "s1": s1["item_id"], "s2": s2["item_id"], "case": case["id"],
        "theme": theme, "child": child, "cat": cat, "pos": pos,
    }


def test_framework_matrix_rows_summaries_cells_view_and_api(tmp_path):
    """GAP-FW-02: framework with case and source rows, hierarchical/category
    columns, cell reference counts, revisioned summaries, validation and
    persistence across reopen."""
    path = tmp_path / "framework.qlx"
    p = Project.create(path, "Framework Acceptance")
    ids = _seed_framework(p)
    p.close()

    key = f"{ids['case']}|{ids['theme']}"
    with _client(path) as client:
        assert _ok(client.get("/api/v1/frameworks")) == {"frameworks": []}
        created = _ok(client.post("/api/v1/frameworks", json={
            "name": "Synthesis", "row_ids": [ids["case"], ids["s2"]],
            "column_ids": [ids["theme"], ids["cat"]]}))["framework"]
        fid = created["item_id"]
        assert created["config"]["rows"] == [ids["case"], ids["s2"]]
        assert created["config"]["columns"] == [ids["theme"], ids["cat"]]

        view = _ok(client.get(f"/api/v1/frameworks/{fid}"))
        assert [r["name"] for r in view["rows"]] == ["Ken", "S2"]
        assert [c["name"] for c in view["columns"]] == ["Theme", "Cat"]
        assert view["privacy_revision"] == 0
        counts = {k: cell["reference_count"] for k, cell in view["cells"].items()}
        assert counts == {
            f"{ids['case']}|{ids['theme']}": 2,
            f"{ids['case']}|{ids['cat']}": 1,
            f"{ids['s2']}|{ids['theme']}": 1,
            f"{ids['s2']}|{ids['cat']}": 1,
        }
        assert view["cells"][key]["summary"] == ""
        assert view["cells"][key]["revision"] == 0

        saved = _ok(client.post(f"/api/v1/frameworks/{fid}/cells", json={
            "row_item_id": ids["case"], "col_item_id": ids["theme"],
            "summary": "Synthesis **note**", "summary_format": "markdown",
            "expected_revision": 0, "expected_privacy_revision": 0,
            "draft_started_at": "2026-01-01T00:00:00.000000Z"}))
        cell = saved["cells"][key]
        assert cell["summary"] == "Synthesis **note**"
        assert cell["summary_format"] == "markdown"
        assert cell["revision"] == 1 and cell["updated_at"]

        # Optimistic concurrency conflict is 409 and preserves the summary.
        conflict = client.post(f"/api/v1/frameworks/{fid}/cells", json={
            "row_item_id": ids["case"], "col_item_id": ids["theme"],
            "summary": "stale overwrite", "expected_revision": 0})
        assert conflict.status_code == 409
        assert _ok(client.get(f"/api/v1/frameworks/{fid}"))["cells"][key][
            "summary"] == "Synthesis **note**"
        second = _ok(client.post(f"/api/v1/frameworks/{fid}/cells", json={
            "row_item_id": ids["case"], "col_item_id": ids["theme"],
            "summary": "Synthesis **note** v2", "summary_format": "markdown",
            "expected_revision": 1}))
        assert second["cells"][key]["revision"] == 2
        assert second["cells"][key]["summary"] == "Synthesis **note** v2"

        # Validation: length, NUL, membership, format and privacy revision.
        assert client.post(f"/api/v1/frameworks/{fid}/cells", json={
            "row_item_id": ids["case"], "col_item_id": ids["theme"],
            "summary": "x" * 8001}).status_code == 400
        assert client.post(f"/api/v1/frameworks/{fid}/cells", json={
            "row_item_id": ids["case"], "col_item_id": ids["theme"],
            "summary": "bad\x00text"}).status_code == 400
        assert client.post(f"/api/v1/frameworks/{fid}/cells", json={
            "row_item_id": "missing", "col_item_id": ids["theme"],
            "summary": "x"}).status_code == 400
        assert client.post(f"/api/v1/frameworks/{fid}/cells", json={
            "row_item_id": ids["case"], "col_item_id": ids["theme"],
            "summary": "x", "summary_format": "html"}).status_code == 400
        stale_privacy = client.post(f"/api/v1/frameworks/{fid}/cells", json={
            "row_item_id": ids["case"], "col_item_id": ids["theme"],
            "summary": "x", "expected_privacy_revision": 99,
            "draft_started_at": "2026-01-01T00:00:00.000000Z"})
        assert stale_privacy.status_code == 409

        # Rows and columns can be added; columns must be codes.
        added_row = _ok(client.post(f"/api/v1/frameworks/{fid}/items", json={
            "kind": "row", "item_id": ids["s1"]}))
        assert len(added_row["rows"]) == 3
        added_col = _ok(client.post(f"/api/v1/frameworks/{fid}/items", json={
            "kind": "column", "item_id": ids["child"]}))
        assert len(added_col["columns"]) == 3
        assert client.post(f"/api/v1/frameworks/{fid}/items", json={
            "kind": "column", "item_id": ids["case"]}).status_code == 400
        assert client.post(f"/api/v1/frameworks/{fid}/items", json={
            "kind": "row", "item_id": "missing"}).status_code == 404
        assert client.get("/api/v1/frameworks/missing").status_code == 404
        assert _ok(client.get("/api/v1/frameworks"))["frameworks"][0][
            "name"] == "Synthesis"

    p = Project.open(path)
    try:
        stored = framework.view(p, fid)
        assert stored["cells"][key]["summary"] == "Synthesis **note** v2"
        assert stored["cells"][key]["revision"] == 2
        refs = framework.references_in_cell(p, ids["case"], ids["theme"])
        assert len(refs) == 2
        assert [r["text"] for r in refs] == ["alpha", "beta"]
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_framework_cli_create_then_api_view_and_summary(tmp_path):
    """GAP-FW-07 / MAT-04 style CLI flow: init -> add-text -> add-code -> code
    -> framework-create, then API view/summary and validation."""
    path = tmp_path / "framework-cli.qlx"
    runner = CliRunner()

    def run(*args: str):
        return runner.invoke(
            cli_app, ["--project", str(path), "--json", *args],
            catch_exceptions=False)

    init = run("init", str(path), "--title", "Framework CLI Study")
    assert init.exit_code == 0, init.output
    src = _ok_cli_json(run("add-text", "Interview 1",
                           "--text", "alpha beta gamma"))
    theme = _ok_cli_json(run("add-code", "Theme"))
    child = _ok_cli_json(run("add-code", "Child", "--parent", "Theme"))
    coded = _ok_cli_json(run("code", "Theme", "Interview 1", "0", "5"))
    assert coded["coded_text"] == "alpha"
    fw = _ok_cli_json(run("framework-create", "Synthesis",
                          "--row", "Interview 1",
                          "--column", "Theme",
                          "--column", "Theme/Child"))
    fid = fw["item_id"]
    assert fw["config"]["rows"] == [src["item_id"]]
    assert fw["config"]["columns"] == [theme["id"], child["id"]]
    assert fw["config_revision"] == 0

    # A missing item is reported without a traceback.
    missing = run("framework-create", "Bad", "--column", "missing")
    assert missing.exit_code != 0
    assert "Traceback" not in missing.output

    with _client(path) as client:
        listing = _ok(client.get("/api/v1/frameworks"))["frameworks"]
        assert [f["name"] for f in listing] == ["Synthesis"]
        view = _ok(client.get(f"/api/v1/frameworks/{fid}"))
        assert [r["name"] for r in view["rows"]] == ["Interview 1"]
        assert [c["path"] for c in view["columns"]] == [
            "Theme", "Theme\\Child"]
        assert view["cells"][f"{src['item_id']}|{theme['id']}"][
            "reference_count"] == 1
        assert view["cells"][f"{src['item_id']}|{child['id']}"][
            "reference_count"] == 0
        updated = _ok(client.post(f"/api/v1/frameworks/{fid}/cells", json={
            "row_item_id": src["item_id"], "col_item_id": theme["id"],
            "summary": "CLI-created matrix summary"}))
        assert updated["cells"][f"{src['item_id']}|{theme['id']}"][
            "summary"] == "CLI-created matrix summary"

    p = Project.open(path, readonly=True)
    try:
        assert framework.view(p, fid)["cells"][
            f"{src['item_id']}|{theme['id']}"]["summary"] == (
                "CLI-created matrix summary")
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_framework_excerpts_detail_and_summary_links_api(tmp_path):
    """Spec GAP-FW-03: cell excerpts, cell detail and summary links validate
    targets/ranges, persist and prune when the summary shrinks."""
    path = tmp_path / "framework-links.qlx"
    p = Project.create(path, "Framework Links Acceptance")
    src = sources.add_text(p, "S", "alpha beta gamma")
    code = coding.create_code(p, "Theme")["id"]
    ref = _span(p, code, src["item_id"], 0, 5)
    case = cases.create_case(p, "Ken")
    cases.link_sources(p, case["id"], [src["item_id"]], link_kind="whole")
    fw = framework.create(p, "FW", row_ids=[case["id"]], column_ids=[code])
    framework.set_summary(p, fw["item_id"], case["id"], code,
                          "Synthesis of alpha")
    fid = fw["item_id"]
    p.close()

    issues: list[str] = []
    with _client(path) as client:
        detail = client.get(
            f"/api/v1/frameworks/{fid}/cells/detail",
            params={"row_item_id": case["id"], "col_item_id": code})
        if detail.status_code != 200:
            issues.append(f"cells/detail -> {detail.status_code}")
        else:
            body = detail.json()
            for key in ("cell", "links", "excerpts_count", "privacy_revision"):
                if key not in body:
                    issues.append(f"cells/detail missing '{key}'")
            if body.get("excerpts_count") != 1:
                issues.append(
                    f"excerpts_count was {body.get('excerpts_count')}, expected 1")

        excerpts = client.get(
            f"/api/v1/frameworks/{fid}/cells/excerpts",
            params={"row_item_id": case["id"], "col_item_id": code})
        if excerpts.status_code != 200:
            issues.append(f"cells/excerpts -> {excerpts.status_code}")
        else:
            ex = excerpts.json()
            if ex.get("total") != 1 or ex.get("reference_count") != 1:
                issues.append(
                    "excerpt count mismatch: "
                    f"total={ex.get('total')} ref={ex.get('reference_count')}")
            items = ex.get("excerpts") or []
            if not items or items[0].get("reference_id") != ref["id"]:
                issues.append("excerpts do not include the contributing reference")
            if items and items[0].get("text") != "alpha":
                issues.append(f"excerpt text wrong: {items[0].get('text')!r}")

        link_res = client.post(f"/api/v1/frameworks/{fid}/cells/links", json={
            "row_item_id": case["id"], "col_item_id": code,
            "coding_reference_id": ref["id"],
            "summary_start": 0, "summary_length": 9,
            "note": "anchor"})
        if link_res.status_code != 200:
            issues.append(f"POST cells/links -> {link_res.status_code}")
        else:
            created = link_res.json()
            link_obj = created.get("link") or created
            link_id = link_obj.get("id")
            if not link_id:
                issues.append("cells/links response has no link id")
            else:
                linked_detail = _ok(client.get(
                    f"/api/v1/frameworks/{fid}/cells/detail",
                    params={"row_item_id": case["id"], "col_item_id": code}))
                links = linked_detail.get("links") or []
                if not any(x.get("id") == link_id for x in links):
                    issues.append("cell detail omits the created summary link")
                patched = client.patch(
                    f"/api/v1/frameworks/{fid}/cells/links/{link_id}",
                    json={"note": "updated"})
                if patched.status_code != 200:
                    issues.append(f"PATCH link -> {patched.status_code}")
                # Shortening the summary must prune/clamp the link.
                _ok(client.post(f"/api/v1/frameworks/{fid}/cells", json={
                    "row_item_id": case["id"], "col_item_id": code,
                    "summary": "S", "expected_revision": 1}))
                short_detail = _ok(client.get(
                    f"/api/v1/frameworks/{fid}/cells/detail",
                    params={"row_item_id": case["id"], "col_item_id": code}))
                if short_detail.get("links"):
                    issues.append(
                        "summary links were not pruned when summary shortened")
                deleted = client.delete(
                    f"/api/v1/frameworks/{fid}/cells/links/{link_id}")
                if deleted.status_code not in (200, 404):
                    issues.append(f"DELETE link -> {deleted.status_code}")

    assert not issues, "Framework links/excerpts gaps:\n" + "\n".join(
        f"- {i}" for i in issues)


# -- 9. visualisation -----------------------------------------------------

def test_visualization_legacy_graph_hierarchy_sociogram_and_wordfreq(tmp_path):
    """GAP-VIZ-01/03/09: implemented /api/graph hierarchy, relationship
    sociogram and co-occurrence modes plus word frequency endpoint."""
    path = tmp_path / "viz.qlx"
    p = Project.create(path, "Visualization Acceptance")
    s1 = sources.add_text(p, "Interview 1", "trust trust care")
    s2 = sources.add_text(p, "Interview 2", "alpha beta gamma")
    folder = items.create(p, type="folder", name="Themes")
    a = coding.create_code(p, "A")["id"]
    b = coding.create_code(p, "B", parent_id=a)["id"]
    c = coding.create_code(p, "C", parent_id=folder["id"])["id"]
    _span(p, a, s1["item_id"], 0, 5)
    _span(p, a, s2["item_id"], 0, 5)
    _span(p, b, s1["item_id"], 0, 5)
    _span(p, c, s2["item_id"], 6, 4)
    case = cases.create_case(p, "Ken")
    rel = relations.create_relationship(
        p, case["id"], s1["item_id"], name="source")
    assert rel["kind"] == "relationship"
    p.close()

    with _client(path) as client:
        rel_graph = _ok(client.get("/api/graph", params={
            "mode": "relationships"}))
        assert rel_graph["privacy_revision"] == 0
        assert len(rel_graph["nodes"]) == 2 and len(rel_graph["edges"]) == 1
        assert rel_graph["edges"][0]["name"] == "source"
        assert {n["label"] for n in rel_graph["nodes"]} == {"Ken", "Interview 1"}
        for node in rel_graph["nodes"]:
            assert node["degree"] == 1
            assert node["betweenness"] == 0.0
            assert node["closeness"] == pytest.approx(1.0)

        co_all = _ok(client.get("/api/graph", params={"mode": "cooccurrence"}))
        assert {n["label"] for n in co_all["nodes"]} == {"A", "B", "C"}
        edges = {
            frozenset((e["source"], e["target"])): e["weight"]
            for e in co_all["edges"]}
        assert edges == {frozenset((a, b)): 1, frozenset((a, c)): 1}
        nodes_by_label = {n["label"]: n for n in co_all["nodes"]}
        assert nodes_by_label["A"]["degree"] == 2
        assert nodes_by_label["A"]["references"] == 2
        assert nodes_by_label["B"]["references"] == 1

        co_s1 = _ok(client.get("/api/graph", params={
            "mode": "cooccurrence", "scope": s1["item_id"]}))
        assert {n["label"] for n in co_s1["nodes"]} == {"A", "B"}
        assert len(co_s1["edges"]) == 1
        assert co_s1["edges"][0]["weight"] == 1

        hierarchy = _ok(client.get("/api/graph", params={"mode": "hierarchy"}))
        assert hierarchy["privacy_revision"] == 0
        roots = {n["name"]: n for n in hierarchy["roots"]}
        # Folder-nested C becomes a root; B is a child of A.
        assert set(roots) == {"A", "C"}
        assert [child["name"] for child in roots["A"]["children"]] == ["B"]
        assert roots["A"]["references"] == 2
        assert roots["A"]["rollup_references"] == 3
        assert roots["A"]["sources"] == 2
        assert roots["C"]["references"] == 1

        freq = _ok(client.get("/api/queries/word-frequency", params={
            "scope": s1["item_id"], "min_length": 5, "stop_words": 0}))
        assert freq["words"][0]["word"] == "trust"
        assert freq["words"][0]["count"] == 2
        assert "care" not in {w["word"] for w in freq["words"]}

    p = Project.open(path, readonly=True)
    try:
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_visualization_envelope_word_cloud_and_scope_sentiment_endpoints(tmp_path):
    """Spec 06 §7.1 + GAP-VIZ-02/08/09 + GAP-SCOPE-01: visualisation API
    envelope, word cloud endpoint and the deliberate-scope boundary for
    automated sentiment/topic modelling."""
    path = tmp_path / "viz-api.qlx"
    p = Project.create(path, "Visualization API Acceptance")
    src = sources.add_text(p, "Interview", "trust trust care alpha beta")
    code = coding.create_code(p, "Trust")["id"]
    _span(p, code, src["item_id"], 0, 5)
    p.close()

    issues: list[str] = []
    with _client(path) as client:
        options = client.get("/api/v1/visualizations/options")
        if options.status_code != 200:
            issues.append(
                f"/api/v1/visualizations/options -> {options.status_code}")

        for path_key in (
            "/api/v1/visualizations/hierarchy",
            "/api/v1/visualizations/cooccurrence",
            "/api/v1/visualizations/network?mode=relationships",
        ):
            r = client.get(path_key)
            if r.status_code != 200:
                issues.append(f"{path_key} -> {r.status_code}")
                continue
            body = r.json()
            for key in ("kind", "version", "meta", "table", "data"):
                if key not in body:
                    issues.append(f"{path_key} missing envelope key '{key}'")
            if "privacy_revision" not in (body.get("meta") or {}):
                issues.append(f"{path_key} meta missing privacy_revision")

        wc = client.get("/api/v1/visualizations/word-cloud",
                        params={"min_length": 2, "max_words": 50})
        if wc.status_code != 200:
            issues.append(
                f"/api/v1/visualizations/word-cloud -> {wc.status_code}")
        else:
            body = wc.json()
            for key in ("kind", "version", "meta", "table", "data"):
                if key not in body:
                    issues.append(f"word-cloud missing envelope key '{key}'")
            words = (body.get("data") or {}).get("words") or []
            if not words:
                issues.append("word-cloud returned no words")
            else:
                first = words[0]
                if first.get("word", "").lower() != "trust":
                    issues.append(
                        f"word-cloud top word was {first.get('word')!r}, "
                        "expected 'trust'")
                if first.get("count") != 2:
                    issues.append(
                        f"word-cloud top count was {first.get('count')}, expected 2")

        scope = client.get("/api/v1/scope")
        if scope.status_code != 200:
            issues.append(f"/api/v1/scope -> {scope.status_code}")
        else:
            body = scope.json()
            ids = {item.get("id") for item in body.get("not_included", [])}
            if "automated_sentiment_topics" not in ids:
                issues.append(
                    "/api/v1/scope not_included lacks "
                    "'automated_sentiment_topics'")

    assert not issues, "Visualisation API gaps:\n" + "\n".join(
        f"- {i}" for i in issues)


# -- 10. reports ----------------------------------------------------------

def test_reports_summary_saved_report_exports_and_cli(tmp_path):
    """GAP-REPORT-01/02 (implemented slice) + EXPORT-02: project summary,
    report builder config (blocks/title/redaction), persistence, export via
    API/CLI and friendly validation."""
    path = tmp_path / "reports.qlx"
    p = Project.create(path, "Reports Acceptance")
    src = sources.add_text(p, "Interview", "alpha beta gamma")
    code = coding.create_code(p, "Quota")["id"]
    _span(p, code, src["item_id"], 0, 5)
    case = cases.create_case(p, "Ken")
    cases.link_sources(p, case["id"], [src["item_id"]], link_kind="whole")
    sources_memo = __import__("qualix.services.memos", fromlist=["create"])
    sources_memo.create(p, "Reflection", "A memo for the report")
    fw = framework.create(p, "FW", row_ids=[case["id"]], column_ids=[code])
    framework.set_summary(p, fw["item_id"], case["id"], code, "Cell summary")
    sets.create_static(p, "Pilot", members=[src["item_id"]])
    p.close()

    with _client(path) as client:
        summary = _ok(client.get("/api/v1/reports/summary"))
        counts = summary["data"]["counts"]
        assert counts["sources"] == 1
        assert counts["coding_references"] == 1
        assert counts["codes"] == 1
        assert counts["cases"] == 1
        assert counts["memos"] == 1
        assert counts["sets"] == 1
        assert counts["framework_matrices"] == 1
        assert summary["privacy_revision"] == 0
        assert "# Project Summary: Reports Acceptance" in summary["markdown"]
        assert "| Quota | Quota | 1 |" in summary["markdown"]

        config = {
            "title": "Estuary Findings",
            "blocks": ["summary", "codebook", "extracts", "cases", "frameworks"],
            "redaction": "masked",
        }
        report = _ok(client.post("/api/v1/reports", json={
            "name": "Estuary Findings", "format": "markdown",
            "config": config}))["report"]
        rid = report["item_id"]
        assert report["format"] == "markdown"
        assert report["template"] == "project_summary"
        assert "# Estuary Findings" in report["content"]
        assert "## Codebook" in report["content"]
        assert "Quota" in report["content"]

        listing = _ok(client.get("/api/v1/reports"))["reports"]
        assert [r["name"] for r in listing] == ["Estuary Findings"]
        assert listing[0]["item_id"] == rid
        detail = _ok(client.get(f"/api/v1/reports/{rid}"))["report"]
        assert detail["content"] == report["content"]
        assert client.get("/api/v1/reports/missing").status_code == 404

        # Export using the saved report config (JSON bundle + Markdown).
        exported = client.post("/api/v1/exports", json={
            "format": "json", "report_id": rid})
        assert exported.status_code == 200, exported.text
        assert "Estuary_Findings.json" in exported.headers[
            "content-disposition"]
        bundle = json.loads(exported.content)
        assert bundle["blocks"] == config["blocks"]
        assert len(bundle["extracts"]) == 1
        assert bundle["extracts"][0]["quote"] == "alpha"
        assert bundle["summary"]["counts"]["sources"] == 1

        md = client.post("/api/v1/exports", json={
            "format": "md",
            "config": {"title": "Executive",
                       "blocks": [{"type": "summary", "title": "Overview"}]}})
        assert md.status_code == 200, md.text
        assert md.text.startswith("# Executive")
        assert "## Overview" in md.text and "## Codebook" not in md.text
        html = client.post("/api/v1/exports", json={
            "format": "html", "config": {"blocks": ["summary", "codebook"]}})
        assert html.status_code == 200, html.text
        assert "text/html" in html.headers["content-type"]
        assert "<h2>Codebook</h2>" in html.text

        # Report validation rejects unknown blocks/formats/fields and leaves
        # no orphan report rows.
        assert client.post("/api/v1/reports", json={
            "name": "Bad", "format": "markdown",
            "config": {"blocks": ["nope"]}}).status_code == 400
        assert client.post("/api/v1/reports", json={
            "name": "Bad format", "format": "xml"}).status_code == 400
        assert client.post("/api/v1/reports", json={
            "name": "Bad field", "bogus": 1}).status_code == 400
        assert _ok(client.get("/api/v1/reports"))["reports"][0]["item_id"] == rid
        assert len(_ok(client.get("/api/v1/reports"))["reports"]) == 1
        assert client.post("/api/v1/exports", json={
            "format": "json", "report_id": "missing"}).status_code == 404

        # Delete + undo preserves the saved report and its content.
        assert _ok(client.delete(f"/api/v1/items/{rid}"))["deleted"] is True
        assert _ok(client.get("/api/v1/reports"))["reports"] == []
        assert _ok(client.post("/api/undo"))["undone"] is True
        restored = _ok(client.get("/api/v1/reports"))["reports"]
        assert [r["item_id"] for r in restored] == [rid]

    # CLI report --out writes the project summary markdown.
    out_file = tmp_path / "project-summary.md"
    cli_out = _json_cli(path, "report", "--out", str(out_file))
    assert Path(cli_out["written"]) == out_file
    text = out_file.read_text(encoding="utf-8")
    assert text.startswith("# Project Summary: Reports Acceptance")
    assert "Quota" in text

    p = Project.open(path, readonly=True)
    try:
        assert [r["name"] for r in reports.list_reports(p)] == [
            "Estuary Findings"]
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_report_builder_v2_templates_preview_crud_duplicate_and_export_route(tmp_path):
    """Spec GAP-REPORT-01 / REPORT-02: templates, preview, v2 config,
    update, duplicate and per-report export endpoints."""
    path = tmp_path / "report-builder.qlx"
    p = Project.create(path, "Report Builder Acceptance")
    src = sources.add_text(p, "Interview", "alpha beta gamma")
    code = coding.create_code(p, "Quota")["id"]
    _span(p, code, src["item_id"], 0, 5)
    p.close()

    issues: list[str] = []
    with _client(path) as client:
        base = client.post("/api/v1/reports", json={
            "name": "Findings v1", "format": "markdown"})
        if base.status_code != 200:
            issues.append(f"base report creation -> {base.status_code}")
            rid = None
        else:
            rid = base.json()["report"]["item_id"]

        templates = client.get("/api/v1/reports/templates")
        if templates.status_code != 200:
            issues.append(
                f"GET /api/v1/reports/templates -> {templates.status_code}")
        else:
            payload = templates.json()
            entries = (payload.get("templates") if isinstance(payload, dict)
                       else payload) or []
            names: set[str] = set()
            for entry in entries:
                if isinstance(entry, dict):
                    names.update(str(entry[k]) for k in
                                 ("template", "id", "key", "name")
                                 if entry.get(k))
                else:
                    names.add(str(entry))
            blob = json.dumps(payload)
            if not ("project_summary" in names or
                    "project_summary" in blob):
                issues.append("report templates missing project_summary")
            if not ("extracts_by_code" in names or
                    "extracts_by_code" in blob):
                issues.append("report templates missing extracts_by_code")

        preview = client.post("/api/v1/reports/preview", json={
            "config": {
                "schema_version": 2, "title": "Preview",
                "blocks": [{"type": "summary", "title": "Overview"}]},
            "max_rows": 5})
        if preview.status_code != 200:
            issues.append(f"POST /api/v1/reports/preview -> {preview.status_code}")
        else:
            body = preview.json()
            if not (body.get("html") or body.get("markdown")):
                issues.append("report preview returned no html/markdown")
            if len(_ok(client.get("/api/v1/reports"))["reports"]) != 1:
                issues.append("preview persisted a report row")

        v2 = client.post("/api/v1/reports", json={
            "name": "V2 Config", "format": "markdown",
            "config": {
                "schema_version": 2, "title": "V2 Title",
                "blocks": [{"type": "summary", "title": "Overview",
                            "options": {"metrics": ["sources"]}}]}})
        if v2.status_code != 200:
            issues.append(f"POST report with v2 config -> {v2.status_code}")

        templated = client.post("/api/v1/reports", json={
            "name": "Extracts by code", "format": "markdown",
            "template": "extracts_by_code"})
        if templated.status_code != 200:
            issues.append(
                f"POST report with template extracts_by_code -> "
                f"{templated.status_code}")

        if rid:
            patched = client.patch(f"/api/v1/reports/{rid}", json={
                "name": "Findings v2",
                "config": {"schema_version": 2,
                           "blocks": ["summary", "codebook"]}})
            if patched.status_code != 200:
                issues.append(f"PATCH report -> {patched.status_code}")
            else:
                updated = patched.json()["report"]
                if updated.get("name") != "Findings v2":
                    issues.append("PATCH report did not update the name")

            dup = client.post(f"/api/v1/reports/{rid}/duplicate", json={
                "name": "Findings v2 (copy)"})
            if dup.status_code != 200:
                issues.append(f"POST report duplicate -> {dup.status_code}")
            else:
                copied = dup.json().get("report") or {}
                if not copied.get("item_id") or copied.get("item_id") == rid:
                    issues.append("duplicate report did not create a new item")

            exported = client.post(f"/api/v1/reports/{rid}/export",
                                   json={"format": "md"})
            if exported.status_code != 200:
                issues.append(
                    f"POST report export -> {exported.status_code}")
            elif "text/markdown" not in exported.headers.get("content-type", ""):
                issues.append("report export content-type is not markdown")

    assert not issues, "Report builder gaps:\n" + "\n".join(
        f"- {i}" for i in issues)
