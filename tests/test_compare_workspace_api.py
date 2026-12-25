"""API contract for the React Compare & matrices workspace."""

from __future__ import annotations

from qualix.db import Project
from qualix.services import cases, coding, sources


def test_compare_workspace_http_contract(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    path = tmp_path / "compare-ui.qlx"
    p = Project.create(path, "Compare UI")
    try:
        src = sources.add_text(
            p, "Ken interview",
            "The quota changed after the storm. Weather was calm.")
        case = cases.create_case(p, "Ken")
        cases.link_sources(p, case["id"], [src["item_id"]], link_kind="whole")
        cls = cases.create_classification(p, "Participants", kind="case")
        site = cases.create_attribute(p, cls["id"], "Site", data_type="single_select")
        cases.set_value(p, site["id"], case["id"], "Fishing")
        round_attr = cases.create_attribute(p, cls["id"], "Round", data_type="text")
        cases.set_value(p, round_attr["id"], case["id"], "R1")
        quota = coding.create_code(p, "Quota")
        weather = coding.create_code(p, "Weather")
        coding.code_span(p, quota["id"], src["item_id"], 4, 5)
        coding.code_span(p, weather["id"], src["item_id"], 30, 7)
        file_cls = cases.create_classification(p, "Documents", kind="file")
        doc_type = cases.create_attribute(p, file_cls["id"], "Doc type", data_type="text")
        cases.set_value(p, doc_type["id"], src["item_id"], "Transcript")
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.get("/api/v1/cases")
        assert r.status_code == 200
        payload = r.json()
        people = next(c for c in payload["classifications"]
                      if c["item"]["name"] == "Participants")
        attrs = people["attributes"]
        assert [a["name"] for a in attrs] == ["Site", "Round"]
        observed = {(v["attribute_id"], v["value_text"])
                    for v in payload["attribute_values"]}
        assert (site["id"], "Fishing") in observed
        assert (round_attr["id"], "R1") in observed
        # File-classification attribute values are exposed for the attribute
        # picker as well as case attribute values.
        assert (doc_type["id"], "Transcript") in observed

        r = client.post("/api/v1/queries/matrix", json={
            "rows": [{"kind": "code", "id": quota["id"]}],
            "columns": [{"kind": "attribute_value",
                         "attribute_id": site["id"], "value": "Fishing"}],
            "count": "references",
            "save": {"name": "Codes by site"},
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["cells"] == [[1]]
        assert body["count"] == "references"
        mid = body["matrix_id"]
        assert mid

        r = client.get("/api/v1/matrices")
        assert r.status_code == 200
        rows = r.json()["matrices"]
        assert [m["name"] for m in rows] == ["Codes by site"]
        assert rows[0]["config"]["rows"] == [{"kind": "code", "id": quota["id"]}]

        r = client.get(f"/api/v1/matrices/{mid}")
        assert r.status_code == 200, r.text
        rerun = r.json()
        assert rerun["recomputed"]["cells"] == [[1]]
        assert rerun["stale"] is False
        assert rerun["config"]["count"] == "references"

        r = client.get(f"/api/v1/matrices/{mid}/cell?row=0&col=0")
        assert r.status_code == 200, r.text
        cell = r.json()
        assert cell["contributing_references"] == 1
        assert cell["references"][0]["code_name"] == "Quota"
        assert "quota" in cell["references"][0]["coded_text"].lower()

        r = client.post("/api/v1/queries/matrix", json={
            "rows": [{"kind": "code", "id": quota["id"]}],
            "columns": [{"kind": "items", "ids": [src["item_id"]]}],
            "count": "sources",
        })
        assert r.status_code == 200, r.text
        assert r.json()["cells"] == [[1]]

        r = client.post("/api/v1/queries/crosstab", json={
            "row_attribute_id": site["id"],
            "col_attribute_id": round_attr["id"],
        })
        assert r.status_code == 200, r.text
        ct = r.json()
        assert ct["rows"] == ["Fishing"]
        assert ct["columns"] == ["R1"]
        assert ct["cells"] == [[1]]
    finally:
        client.close()
