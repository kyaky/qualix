from pathlib import Path

import pytest
from starlette.testclient import TestClient

from qualix.db import Project
from qualix.services import autocode, coding, queries, sources
from qualix.web.app import create_app


@pytest.fixture()
def proj(tmp_path):
    p = Project.create(tmp_path / "ac.qlx", "Auto")
    yield p
    p.close()


def test_autocode_paragraphs_and_speakers(proj):
    src = sources.add_text(
        proj, "Transcript",
        "Interviewer: Why do you fish?\nParticipant: Because my family always has.\n\nInterviewer: Thank you.")
    res = autocode.autocode_paragraphs(proj, [src["item_id"]])
    assert res["references"] == 3  # each line is a paragraph
    names = {c["name"] for c in proj.query("SELECT name FROM items WHERE type='code'")}
    assert {"Paragraph 1", "Paragraph 2", "Paragraph 3"} <= names
    res2 = autocode.autocode_speakers(proj, [src["item_id"]])
    assert res2["speakers"] == 2
    assert res2["references"] == 3
    codes = {c["name"]: c for c in proj.query("SELECT id, name FROM items WHERE type='code'")}
    refs = coding.references_for_code(proj, codes["Participant"]["id"])
    assert len(refs) == 1
    assert coding.coded_text(proj, refs[0]).startswith("Because my family")


def test_autocode_headings(proj):
    src = sources.add_text(proj, "Notes", "# Intro\nSome opening text.\n\n## Detail\nMore detail here.\n\n# Closing\nBye.")
    res = autocode.autocode_headings(proj, [src["item_id"]])
    assert res["codes_created"] == 3 and res["references"] == 3
    names = {c["name"] for c in proj.query("SELECT name FROM items WHERE type='code'")}
    assert {"Intro", "Detail", "Closing"} <= names


def test_preceding_and_surrounding_operators(proj):
    s = sources.add_text(proj, "Doc", "alpha beta gamma delta epsilon zeta")
    a = coding.create_code(proj, "A")
    b = coding.create_code(proj, "B")
    coding.code_span(proj, a["id"], s["item_id"], 0, 5)     # alpha
    coding.code_span(proj, b["id"], s["item_id"], 11, 5)    # gamma
    r = queries.coding_query(proj, {"op": "PRECEDING", "children": [
        {"code_id": a["id"]}, {"code_id": b["id"]}]})
    assert r["total_segments"] == 1
    assert r["sources"][0]["segments"][0]["text"] == "alpha"
    r = queries.coding_query(proj, {"op": "SURROUNDING", "children": [
        {"code_id": b["id"]}, {"code_id": a["id"]}]})
    assert r["total_segments"] == 0


def test_web_api_end_to_end(tmp_path):
    path = tmp_path / "api.qlx"
    p = Project.create(path, "API Test")
    src = sources.add_text(p, "Doc1", "I love fishing. The river is beautiful.")
    p.close()

    client = TestClient(create_app(path))
    assert client.get("/").status_code == 200
    assert client.get("/static/app.js").status_code == 200

    r = client.get("/api/project")
    assert r.status_code == 200 and r.json()["project"]["title"] == "API Test"

    r = client.post("/api/items", json={"type": "folder", "name": "Codes"})
    folder = r.json()["item"]
    r = client.post("/api/items", json={"type": "code", "name": "Nature",
                                        "parent_id": folder["id"]})
    code = r.json()["item"]
    assert code["hierarchical_name"] == "Codes\\Nature"

    r = client.post("/api/references", json={
        "code_id": code["id"], "source_id": src["item_id"],
        "start_x": 16, "length_x": 23})
    ref = r.json()["reference"]
    assert ref["coded_text"] == "The river is beautiful."

    r = client.get(f"/api/sources/{src['item_id']}")
    assert r.status_code == 200 and len(r.json()["references"]) == 1
    r = client.get(f"/api/codes/{code['id']}")
    assert r.json()["references"][0]["coded_text"] == "The river is beautiful."

    r = client.get("/api/queries/text-search", params={"q": "fishing", "mode": "all"})
    assert r.json()["total"] == 1
    r = client.get("/api/queries/word-frequency", params={"min_length": 3})
    words = {w["word"]: w["count"] for w in r.json()["words"]}
    assert words["fishing"] == 1
    r = client.post("/api/queries/coding", json={"criteria": {"code_id": code["id"]}})
    assert r.json()["total_segments"] == 1
    r = client.post("/api/queries/matrix", json={
        "rows": [{"kind": "code", "id": code["id"]}],
        "columns": [{"kind": "code", "id": code["id"]}]})
    assert r.json()["cells"] == [[1]]

    r = client.post("/api/frameworks", json={"name": "FW"})
    fid = r.json()["framework"]["item_id"]
    r = client.post(f"/api/frameworks/{fid}/items", json={"kind": "row", "item_id": src["item_id"]})
    r = client.post(f"/api/frameworks/{fid}/items", json={"kind": "column", "item_id": code["id"]})
    r = client.post(f"/api/frameworks/{fid}/cells", json={
        "row_item_id": src["item_id"], "col_item_id": code["id"], "summary": "River"})
    view = client.get(f"/api/frameworks/{fid}").json()
    cell = view["cells"][f"{src['item_id']}|{code['id']}"]
    assert cell["summary"] == "River" and cell["reference_count"] == 1

    r = client.post("/api/cases", json={"name": "Ken"})
    assert r.status_code == 200
    r = client.post("/api/classifications", json={
        "name": "Person", "attributes": [{"name": "Age", "data_type": "number"}]})
    cls = r.json()
    case_id = client.get("/api/cases").json()["cases"][0]["item"]["id"]
    r = client.post("/api/attribute-values", json={
        "attribute_id": cls["attributes"][0]["id"], "item_id": case_id, "value": 52})
    assert r.status_code == 200
    cases_json = client.get("/api/cases").json()
    assert cases_json["cases"][0]["values"][0]["value_number"] == 52.0

    r = client.get("/api/graph", params={"mode": "cooccurrence"})
    assert r.status_code == 200 and len(r.json()["nodes"]) == 1
    r = client.get("/api/reports/summary")
    assert r.status_code == 200 and "Project Summary: API Test" in r.json()["markdown"]
    r = client.post("/api/reports", json={"name": "Summary"})
    assert r.status_code == 200

    r = client.patch(f"/api/items/{code['id']}", json={"name": "Environment"})
    assert r.json()["item"]["hierarchical_name"] == "Codes\\Environment"
    r = client.delete(f"/api/items/{code['id']}")
    assert r.status_code == 200
    assert client.get(f"/api/codes/{code['id']}").status_code == 404
