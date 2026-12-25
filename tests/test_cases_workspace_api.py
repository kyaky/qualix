"""API contract for the React Cases & classifications workspace."""

from __future__ import annotations

import json

from qualix.db import Project
from qualix.services import cases, sources


def test_cases_workspace_http_contract(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    path = tmp_path / "cases-ui.qlx"
    p = Project.create(path, "Cases UI")
    try:
        src = sources.add_text(p, "Interview one", "coded words here")
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.get("/api/v1/cases")
        assert r.status_code == 200
        body = r.json()
        assert body["cases"] == [] and body["classifications"] == []
        assert body["privacy_revision"] == 0
        rev = body["privacy_revision"]

        r = client.post("/api/v1/cases",
                        json={"name": "Ken React",
                              "description": "First participant"})
        assert r.status_code == 200, r.text
        case = r.json()["item"]
        assert case["name"] == "Ken React"
        assert case["description"] == "First participant"
        cid = case["id"]

        r = client.post("/api/v1/cases", json={"name": "X", "bogus": 1})
        assert r.status_code == 400
        r = client.post("/api/v1/cases",
                        json={"name": "Stale", "expected_privacy_revision": 99})
        assert r.status_code == 409, r.text
        r = client.post("/api/v1/classifications",
                        json={"name": "Stale class",
                              "expected_privacy_revision": 99})
        assert r.status_code == 409, r.text
        r = client.post("/api/v1/cases/from-sources",
                        json={"source_ids": [src["item_id"]],
                              "expected_privacy_revision": 99})
        assert r.status_code == 409, r.text

        r = client.post("/api/v1/cases/from-sources",
                        json={"source_ids": [src["item_id"]],
                              "link_kind": "whole", "existing": "skip"})
        assert r.status_code == 200, r.text
        created = r.json()["created"]
        assert len(created) == 1
        assert created[0]["case"]["name"] == "Interview one"

        r = client.post(f"/api/v1/cases/{cid}/sources",
                        json={"source_ids": [src["item_id"]],
                              "link_kind": "whole"})
        assert r.status_code == 200, r.text
        link_id = r.json()["links"][0]["id"]
        r = client.get(f"/api/v1/cases/{cid}/sources")
        assert r.status_code == 200
        body = r.json()
        assert body["case_id"] == cid
        assert [l["source_id"] for l in body["links"]] == [src["item_id"]]
        assert body["links"][0]["source"]["name"] == "Interview one"
        assert body["legacy_links"] == []
        r = client.delete(
            f"/api/v1/cases/{cid}/sources/{src['item_id']}?link_id={link_id}")
        assert r.status_code == 200, r.text
        assert r.json()["unlinked"] == 1

        r = client.post("/api/v1/classifications",
                        json={"name": "Participant", "kind": "case",
                              "attributes": [{"name": "Age",
                                              "data_type": "number"}]})
        assert r.status_code == 200, r.text
        cls = r.json()["classification"]
        attrs = r.json()["attributes"]
        assert attrs[0]["name"] == "Age"
        r = client.post("/api/v1/attribute-values",
                        json={"attribute_id": attrs[0]["id"],
                              "item_id": cid, "value": 42,
                              "expected_privacy_revision": rev,
                              "draft_started_at": "2026-01-01T00:00:00.000000Z"})
        assert r.status_code == 200, r.text
        assert r.json()["value"]["value_number"] == 42.0

        # Stale privacy generation and unknown fields are rejected.
        r = client.post("/api/v1/attribute-values",
                        json={"attribute_id": attrs[0]["id"],
                              "item_id": cid, "value": 43,
                              "expected_privacy_revision": rev + 1})
        assert r.status_code == 409, r.text
        r = client.post("/api/v1/attribute-values",
                        json={"attribute_id": attrs[0]["id"],
                              "item_id": cid, "value": 43, "bogus": 1})
        assert r.status_code == 400
        r = client.post("/api/v1/attribute-values",
                        json={"attribute_id": attrs[0]["id"],
                              "item_id": cid})
        assert r.status_code == 400, r.text

        # Clearing removes the stored value row entirely.
        r = client.post("/api/v1/attribute-values",
                        json={"attribute_id": attrs[0]["id"],
                              "item_id": cid, "value": None,
                              "expected_privacy_revision": rev})
        assert r.status_code == 200, r.text
        assert r.json()["cleared"]["cleared"] == 1
        r = client.get("/api/v1/cases")
        row_cleared = next(c for c in r.json()["cases"] if c["item"]["id"] == cid)
        assert row_cleared["values"] == []
        # Restore a value for the response-shape assertions below.
        r = client.post("/api/v1/attribute-values",
                        json={"attribute_id": attrs[0]["id"],
                              "item_id": cid, "value": 42,
                              "expected_privacy_revision": rev})
        assert r.status_code == 200, r.text

        r = client.get("/api/v1/cases")
        payload = r.json()
        row = next(c for c in payload["cases"] if c["item"]["id"] == cid)
        assert row["values"][0]["attribute_name"] == "Age"
        assert row["values"][0]["data_type"] == "number"
        cls_row = next(c for c in payload["classifications"]
                       if c["item"]["id"] == cls["id"])
        assert cls_row["members"] == [{"item_id": cid}]
        assert cls_row["attributes"][0]["data_type"] == "number"
    finally:
        client.close()


def test_case_lifecycle_update_preview_delete_and_undo(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    path = tmp_path / "cases-lifecycle.qlx"
    p = Project.create(path, "Cases Lifecycle")
    try:
        src = sources.add_text(p, "Interview", "alpha beta")
        cls = cases.create_classification(p, "Participants", kind="case")
        attr = cases.create_attribute(p, cls["id"], "Site", data_type="text")
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.post("/api/v1/cases", json={
            "name": "Ken", "description": "Initial", "alias": "K"})
        assert r.status_code == 200, r.text
        cid = r.json()["item"]["id"]
        assert r.json()["item"]["props"]["alias"] == "K"
        r = client.post("/api/v1/attribute-values", json={
            "attribute_id": attr["id"], "item_id": cid, "value": "North",
            "expected_privacy_revision": 0})
        assert r.status_code == 200

        r = client.patch(f"/api/v1/cases/{cid}", json={
            "name": "Ken Updated", "description": "Revised", "alias": "KU"})
        assert r.status_code == 200, r.text
        item = r.json()["case"]
        assert item["name"] == "Ken Updated"
        assert item["description"] == "Revised"
        assert item["props"]["alias"] == "KU"
        r = client.patch(f"/api/v1/cases/{cid}", json={})
        assert r.status_code == 400
        r = client.patch(f"/api/v1/cases/{cid}", json={"name": "Bad/Name"})
        assert r.status_code == 400
        r = client.patch(f"/api/v1/cases/{cid}", json={"bogus": 1})
        assert r.status_code == 400

        r = client.get(f"/api/v1/cases/{cid}/delete-preview")
        assert r.status_code == 200, r.text
        prev = r.json()
        assert prev["can_delete"] is True
        assert prev["counts"]["attribute_values"] == 1
        assert prev["counts"]["classification_memberships"] == 1

        # Clearing alias via null works.
        r = client.patch(f"/api/v1/cases/{cid}", json={"alias": None})
        assert r.status_code == 200
        assert "alias" not in r.json()["case"]["props"]

        # Undo restores alias="KU", then undo restores original props.
        r = client.post("/api/v1/undo")
        assert r.status_code == 200 and r.json()["undone"] is True
        r = client.get("/api/v1/cases")
        row = next(c for c in r.json()["cases"] if c["item"]["id"] == cid)
        assert row["item"]["props"]["alias"] == "KU"
        r = client.post("/api/v1/undo")
        assert r.json()["undone"] is True
        r = client.get("/api/v1/cases")
        row = next(c for c in r.json()["cases"] if c["item"]["id"] == cid)
        assert row["item"]["name"] == "Ken"
        assert row["item"]["description"] == "Initial"
        assert row["item"]["props"]["alias"] == "K"

        r = client.delete(f"/api/v1/items/{cid}")
        assert r.status_code == 200, r.text
        r = client.get("/api/v1/cases")
        assert all(c["item"]["id"] != cid for c in r.json()["cases"])
        r = client.post("/api/v1/undo")
        assert r.status_code == 200 and r.json()["undone"] is True
        r = client.get("/api/v1/cases")
        row = next(c for c in r.json()["cases"] if c["item"]["id"] == cid)
        assert row["values"] and row["values"][0]["value_text"] == "North"

        # Consent-linked cases cannot be deleted and preview reports blocker.
        consent = client.post("/api/v1/privacy/consents", json={
            "participant_code": "P01", "purposes": ["analysis"]}).json()
        r = client.post(f"/api/v1/privacy/consents/{consent['id']}/cases",
                        json={"case_ids": [cid]})
        assert r.status_code == 200
        r = client.get(f"/api/v1/cases/{cid}/delete-preview")
        assert r.json()["can_delete"] is False
        assert r.json()["blockers"] == ["consent_linked_case"]
        r = client.delete(f"/api/v1/items/{cid}")
        assert r.status_code == 409
    finally:
        client.close()


def test_case_update_preserves_props_and_enforces_privacy_generation(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    path = tmp_path / "case-privacy.qlx"
    p = Project.create(path, "Case Privacy")
    try:
        case = cases.create_case(p, "Ken", alias="K")
        raw = json.loads(p.query_one(
            "SELECT props FROM items WHERE id = ?", (case["id"],))["props"])
        raw["custom"] = "keep-me"
        p.execute("UPDATE items SET props = ? WHERE id = ?",
                  (json.dumps(raw), case["id"]))
        p.commit()
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.patch(f"/api/v1/cases/{case['id']}", json={
            "alias": "Kenny", "expected_privacy_revision": 99})
        assert r.status_code == 409, r.text
        r = client.patch(f"/api/v1/cases/{case['id']}", json={
            "alias": "Kenny", "expected_privacy_revision": 0,
            "draft_started_at": "2026-01-01T00:00:00.000000Z"})
        assert r.status_code == 200, r.text
        props = r.json()["case"]["props"]
        assert props["alias"] == "Kenny"
        assert props["custom"] == "keep-me"
    finally:
        client.close()


def test_case_delete_preview_counts_nested_links_and_source_consent_blocker(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    path = tmp_path / "case-nested-preview.qlx"
    p = Project.create(path, "Nested Preview")
    try:
        parent = cases.create_case(p, "Parent case")
        child = cases.create_case(p, "Child case", parent_id=parent["id"])
        s1 = sources.add_text(p, "S1", "one", parent_id=child["id"])
        s2 = sources.add_text(p, "S2", "two", parent_id=child["id"])
        cases.link_sources(p, child["id"], [s1["item_id"], s2["item_id"]])
        unrelated = cases.create_case(p, "Unrelated case")
        cases.link_sources(p, unrelated["id"], [s1["item_id"]])
        privacy = __import__("qualix.services.privacy", fromlist=["x"])
        privacy.create_consent(p, participant_code="P01", purposes=["analysis"],
                               source_ids=[s1["item_id"]])
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.get(f"/api/v1/cases/{parent['id']}/delete-preview")
        assert r.status_code == 200, r.text
        prev = r.json()
        assert prev["counts"]["child_cases"] == 1
        # Includes links from surviving cases into a subtree source.
        assert prev["counts"]["explicit_source_links"] == 3
        assert prev["counts"]["legacy_source_links"] == 2
        assert prev["counts"]["descendant_sources"] == 2
        assert prev["counts"]["source_consent_links"] == 1
        assert prev["can_delete"] is False
        assert "consent_linked_source" in prev["blockers"]
    finally:
        client.close()
