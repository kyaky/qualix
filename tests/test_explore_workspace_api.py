"""API contract for the React Explore / visualization workspace."""

from __future__ import annotations

from qualix.db import Project
from qualix.services import cases, coding, relations, sources


def test_explore_workspace_http_contract(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    path = tmp_path / "explore-ui.qlx"
    p = Project.create(path, "Explore UI")
    try:
        src = sources.add_text(p, "Interview", "quota and trust")
        case = cases.create_case(p, "Ken")
        relations.create_relationship(p, case["id"], src["item_id"], name="source")
        quota = coding.create_code(p, "Quota")
        trust = coding.create_code(p, "Trust")
        coding.code_span(p, quota["id"], src["item_id"], 0, 5)
        coding.code_span(p, trust["id"], src["item_id"], 10, 5)
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.get("/api/v1/graph?mode=relationships")
        assert r.status_code == 200, r.text
        rel = r.json()
        assert rel["privacy_revision"] == 0
        assert len(rel["nodes"]) == 2
        assert len(rel["edges"]) == 1
        assert all("degree" in n and "betweenness" in n for n in rel["nodes"])

        r = client.get("/api/v1/graph?mode=cooccurrence")
        assert r.status_code == 200, r.text
        co = r.json()
        assert co["privacy_revision"] == 0
        assert len(co["nodes"]) == 2
        assert len(co["edges"]) == 1
        edge = co["edges"][0]
        assert {edge["source"], edge["target"]} == {quota["id"], trust["id"]}
        assert edge["weight"] == 1
        assert all("references" in n for n in co["nodes"])

        r = client.get("/api/v1/graph?mode=hierarchy")
        assert r.status_code == 200, r.text
        hi = r.json()
        assert hi["privacy_revision"] == 0
        assert {n["name"] for n in hi["roots"]} == {"Quota", "Trust"}
        quota_root = next(n for n in hi["roots"] if n["name"] == "Quota")
        assert quota_root["references"] == 1 and quota_root["sources"] == 1
    finally:
        client.close()
