"""API contract for the React Framework matrices workspace."""

from __future__ import annotations

from qualix.db import Project
from qualix.services import cases, coding, privacy_guard, sources


def test_framework_workspace_http_contract(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    path = tmp_path / "fw-ui.qlx"
    p = Project.create(path, "FW UI")
    try:
        src = sources.add_text(p, "Interview", "alpha beta")
        case = cases.create_case(p, "Ken")
        cases.link_sources(p, case["id"], [src["item_id"]], link_kind="whole")
        code = coding.create_code(p, "Theme")
        coding.code_span(p, code["id"], src["item_id"], 0, 5)
        rev = privacy_guard.privacy_revision(p)
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.get("/api/v1/frameworks")
        assert r.status_code == 200
        assert r.json() == {"frameworks": []}

        r = client.post("/api/v1/frameworks",
                        json={"name": "Synthesis", "row_ids": [case["id"]],
                              "column_ids": [code["id"]]})
        assert r.status_code == 200, r.text
        fw = r.json()["framework"]
        assert fw["item_id"]
        fid = fw["item_id"]
        assert fw["config"]["rows"] == [case["id"]]
        assert fw["config"]["columns"] == [code["id"]]

        r = client.get(f"/api/v1/frameworks/{fid}")
        assert r.status_code == 200, r.text
        view = r.json()
        assert [row["id"] for row in view["rows"]] == [case["id"]]
        assert [c["id"] for c in view["columns"]] == [code["id"]]
        assert view["privacy_revision"] == rev
        key = f"{case['id']}|{code['id']}"
        cell = view["cells"][key]
        assert cell["summary"] == ""
        assert cell["revision"] == 0
        assert cell["reference_count"] == 1

        r = client.post(f"/api/v1/frameworks/{fid}/items",
                        json={"kind": "column", "item_id": code["id"]})
        assert r.status_code == 200
        r = client.post(f"/api/v1/frameworks/{fid}/items",
                        json={"kind": "row", "item_id": src["item_id"]})
        assert r.status_code == 200
        view = r.json()
        assert len(view["rows"]) == 2
        assert len(view["columns"]) == 1

        r = client.post(f"/api/v1/frameworks/{fid}/cells",
                        json={"row_item_id": case["id"],
                              "col_item_id": code["id"],
                              "summary": "First synthesis **note**",
                              "summary_format": "markdown",
                              "expected_revision": 0,
                              "expected_privacy_revision": rev,
                              "draft_started_at": "2026-01-01T00:00:00.000000Z"})
        assert r.status_code == 200, r.text
        view = r.json()
        cell = view["cells"][key]
        assert cell["summary"] == "First synthesis **note**"
        assert cell["summary_format"] == "markdown"
        assert cell["revision"] == 1

        r = client.post("/api/v1/frameworks",
                        json={"name": "Stale FW", "expected_privacy_revision": 99})
        assert r.status_code == 409, r.text
        r = client.post(f"/api/v1/frameworks/{fid}/items",
                        json={"kind": "column", "item_id": case["id"]})
        assert r.status_code == 400, r.text
        r = client.post(f"/api/v1/frameworks/{fid}/items",
                        json={"kind": "bogus", "item_id": case["id"]})
        assert r.status_code == 400, r.text
        r = client.post("/api/v1/frameworks",
                        json={"name": "Bad rows", "row_ids": ["missing-row"]})
        assert r.status_code == 404, r.text
        r = client.get("/api/v1/frameworks")
        assert [f["name"] for f in r.json()["frameworks"]] == ["Synthesis"]
    finally:
        client.close()
