"""Annotation CRUD, audit and undo/redo."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from qualix.db import Project
from qualix.services import annotations, audit, sources
from qualix.web.app import create_app


@pytest.fixture()
def proj(tmp_path):
    p = Project.create(tmp_path / "ann.qlx", "Annotations")
    yield p
    p.close()


def test_annotation_crud_and_undo_redo(proj):
    src = sources.add_text(proj, "Doc", "alpha beta gamma")
    ann = annotations.create(proj, src["item_id"], "first note", start_x=0, length_x=5)
    assert annotations.list_for_item(proj, src["item_id"])[0]["text"] == "first note"

    updated = annotations.update(proj, ann["id"], text="edited note", length_x=4)
    assert updated["text"] == "edited note" and updated["length_x"] == 4
    audit.undo_last(proj)
    assert annotations.list_for_item(proj, src["item_id"])[0]["text"] == "first note"
    audit.redo_last(proj)
    assert annotations.list_for_item(proj, src["item_id"])[0]["text"] == "edited note"

    assert annotations.delete(proj, ann["id"]) is True
    assert annotations.list_for_item(proj, src["item_id"]) == []
    audit.undo_last(proj)
    assert annotations.list_for_item(proj, src["item_id"])[0]["text"] == "edited note"
    assert audit.verify_chain(proj)["ok"] is True

    with pytest.raises(ValueError):
        annotations.create(proj, src["item_id"], "   ")


def test_web_annotation_endpoints(tmp_path):
    path = tmp_path / "ann-web.qlx"
    p = Project.create(path, "Web Ann")
    src = sources.add_text(p, "Doc", "alpha beta")
    p.close()

    client = TestClient(create_app(path))
    r = client.post("/api/v1/annotations", json={
        "item_id": src["item_id"], "text": "note", "start_x": 0, "length_x": 5})
    assert r.status_code == 200
    aid = r.json()["annotation"]["id"]

    detail = client.get(f"/api/v1/sources/{src['item_id']}").json()
    assert [a["text"] for a in detail["annotations"]] == ["note"]

    r = client.patch(f"/api/v1/annotations/{aid}", json={"text": "changed"})
    assert r.status_code == 200 and r.json()["annotation"]["text"] == "changed"

    r = client.delete(f"/api/v1/annotations/{aid}")
    assert r.status_code == 200 and r.json()["deleted"] is True
    assert client.get(f"/api/v1/sources/{src['item_id']}").json()["annotations"] == []
    assert client.post("/api/v1/undo").json()["undone"] is True
    assert client.get(f"/api/v1/sources/{src['item_id']}").json()["annotations"][0]["text"] == "changed"
