"""API v1 aliases + OpenAPI surface."""

from __future__ import annotations

from starlette.testclient import TestClient

from qualix.db import Project
from qualix.services import coding, sources
from qualix.web.app import create_app


def test_api_v1_aliases_and_openapi(tmp_path):
    path = tmp_path / "api-v1.qlx"
    p = Project.create(path, "API v1")
    src = sources.add_text(p, "Doc", "alpha beta")
    code = coding.create_code(p, "C")
    coding.code_span(p, code["id"], src["item_id"], 0, 5)
    p.close()

    client = TestClient(create_app(path))
    v = client.get("/api/v1/version").json()
    assert v["api"] == "v1"
    assert v["schema_version"] == 5
    assert client.get("/api/version").json()["app"] == "qualix"

    # Legacy and v1 responses are identical for the same endpoint.
    legacy = client.get("/api/project").json()
    modern = client.get("/api/v1/project").json()
    assert legacy == modern
    assert client.get(f"/api/v1/sources/{src['item_id']}").json()["source"]["name"] == "Doc"

    # Writes work through v1 with the same transaction/audit behaviour.
    r = client.post("/api/v1/items", json={"type": "folder", "name": "V1 Folder"})
    assert r.status_code == 200 and r.json()["item"]["name"] == "V1 Folder"
    assert client.post("/api/v1/undo").json()["undone"] is True
    assert client.get("/api/v1/audit/verify").json()["ok"] is True

    spec = client.get("/api/v1/openapi.json").json()
    assert spec["openapi"] == "3.1.0"
    paths = spec["paths"]
    assert "/api/v1/project" in paths
    assert "/api/v1/sources/{source_id}" in paths
    assert "patch" in paths["/api/v1/sources/{source_id}"]
    assert "post" in paths["/api/v1/undo"]
    assert "/api/v1/openapi.json" not in paths
    assert client.get("/api/openapi.json").json()["openapi"] == "3.1.0"

    # React/Vite migration build is served at /app/ when present, while the
    # classic vanilla SPA stays at /.
    html = client.get("/app/")
    assert html.status_code == 200
    assert '<div id="root"></div>' in html.text
    assert client.get("/").status_code == 200


def test_force_string_false_is_not_truthy(tmp_path):
    path = tmp_path / "force.qlx"
    p = Project.create(path, "Force")
    src = sources.add_text(p, "Doc", "The river is clean.")
    code = coding.create_code(p, "River")
    coding.code_span(p, code["id"], src["item_id"], 4, 5)
    p.close()

    client = TestClient(create_app(path))
    r = client.patch(f"/api/v1/sources/{src['item_id']}",
                     json={"text": "The river is very clean.", "force": "false"})
    assert r.status_code == 400
    assert "force must be a boolean" in r.json()["error"]
    detail = client.get(f"/api/v1/sources/{src['item_id']}").json()
    assert detail["source"]["plain_text"] == "The river is clean."

    r = client.patch(f"/api/v1/sources/{src['item_id']}",
                     json={"text": "The river is very clean.", "force": False})
    assert r.status_code == 409
    detail = client.get(f"/api/v1/sources/{src['item_id']}").json()
    assert detail["source"]["plain_text"] == "The river is clean."

    r = client.patch(f"/api/v1/sources/{src['item_id']}",
                     json={"text": "The river is very clean.", "force": True})
    assert r.status_code == 200
    detail = client.get(f"/api/v1/sources/{src['item_id']}").json()
    assert detail["references"][0]["coded_text"] == "river"


def test_saved_matrix_config_preserves_scope_ids(tmp_path):
    from qualix.services import matrices

    path = tmp_path / "matrix.qlx"
    p = Project.create(path, "Matrix")
    s1 = sources.add_text(p, "S1", "alpha beta")
    s2 = sources.add_text(p, "S2", "alpha gamma")
    code = coding.create_code(p, "A")
    coding.code_span(p, code["id"], s1["item_id"], 0, 5)
    coding.code_span(p, code["id"], s2["item_id"], 0, 5)
    p.close()

    client = TestClient(create_app(path))
    r = client.post("/api/v1/queries/matrix", json={
        "rows": [{"kind": "code", "id": code["id"]}],
        "columns": [{"kind": "code", "id": code["id"]}],
        "scope_ids": [s1["item_id"]],
        "save": {"name": "Scoped matrix"},
    })
    assert r.status_code == 200
    body = r.json()
    assert body["cells"] == [[1]]
    mid = body["matrix_id"]

    p2 = Project.open(path)
    try:
        saved = matrices.get(p2, mid)
        assert saved["config"]["scope_ids"] == [s1["item_id"]]
        assert saved["config"]["rows"] == [{"kind": "code", "id": code["id"]}]
    finally:
        p2.close()
