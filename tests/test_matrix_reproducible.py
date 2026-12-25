"""Reproducible saved matrices + cell-level evidence drill-down."""

from __future__ import annotations

from starlette.testclient import TestClient

from qualix.db import Project
from qualix.services import coding, sources
from qualix.web.app import create_app


def test_saved_matrix_rerun_staleness_and_cell_drilldown(tmp_path):
    path = tmp_path / "matrix-repro.qlx"
    p = Project.create(path, "Matrix Repro")
    uid = p.scalar("SELECT id FROM users LIMIT 1")
    s1 = sources.add_text(p, "S1", "alpha beta gamma")
    s2 = sources.add_text(p, "S2", "alpha beta")
    a = coding.create_code(p, "A")
    b = coding.create_code(p, "B")
    r1 = coding.code_span(p, a["id"], s1["item_id"], 0, 10, created_by=uid)   # alpha beta
    r2 = coding.code_span(p, b["id"], s1["item_id"], 6, 10, created_by=uid)   # beta gamma
    p.close()

    client = TestClient(create_app(path))
    r = client.post("/api/v1/queries/matrix", json={
        "rows": [{"kind": "code", "id": a["id"]}],
        "columns": [{"kind": "code", "id": b["id"]}],
        "scope_ids": [s1["item_id"]],
        "save": {"name": "Overlap"},
    })
    assert r.status_code == 200
    saved = r.json()
    assert saved["cells"] == [[1]]
    mid = saved["matrix_id"]

    listing = client.get("/api/v1/matrices").json()["matrices"]
    assert [m["name"] for m in listing] == ["Overlap"]
    assert listing[0]["config"]["scope_ids"] == [s1["item_id"]]

    rerun = client.get(f"/api/v1/matrices/{mid}").json()
    assert rerun["recomputed"]["cells"] == [[1]]
    assert rerun["stored"]["cells"] == [[1]]
    assert rerun["up_to_date"] is True and rerun["stale"] is False

    cell = client.get(f"/api/v1/matrices/{mid}/cell", params={"row": 0, "col": 0}).json()
    assert cell["row_index"] == 0 and cell["column_index"] == 0
    assert cell["contributing_references"] == 2
    assert {x["code_name"] for x in cell["references"]} == {"A", "B"}
    assert {x["reference_id"] for x in cell["references"]} == {r1["id"], r2["id"]}
    for ref in cell["references"]:
        assert ref["coded_text"] == "beta"
        assert ref["segments"] == [{"start": 6, "length": 4, "text": "beta"}]
        assert ref["created_by"] == uid
        assert ref["author_name"] == "Default User"
    assert cell["intervals"][0]["spans"] == [{"start": 6, "length": 4}]

    # Add overlapping codings on S2: stored matrix stays historical, rerun is stale.
    p2 = Project.open(path)
    try:
        coding.code_span(p2, a["id"], s2["item_id"], 0, 5)
        coding.code_span(p2, b["id"], s2["item_id"], 0, 5)
    finally:
        p2.close()
    # The saved config is scoped to S1, so it remains up to date.
    rerun = client.get(f"/api/v1/matrices/{mid}").json()
    assert rerun["up_to_date"] is True

    # Without scope, a new saved matrix sees both S1 and S2 cells.
    r = client.post("/api/v1/queries/matrix", json={
        "rows": [{"kind": "code", "id": a["id"]}],
        "columns": [{"kind": "code", "id": b["id"]}],
        "save": {"name": "All sources"},
    })
    assert r.json()["cells"] == [[2]]

    bad = client.get(f"/api/v1/matrices/{mid}/cell", params={"row": 5, "col": 0})
    assert bad.status_code == 400
