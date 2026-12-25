"""End-to-end acceptance tests: cases, classifications, attributes and sheets.

These follow a researcher through realistic workflows on temporary projects:
case lifecycle and consent blockers, explicit source bindings and legacy
backfill, create-from-sources, case merge/split/coding, every attribute type
and option policy, classification sheets in plain/masked/consented modes, and
the CASE/CLASSIFICATION CLI family with JSON envelopes and exit codes.

Design citations refer to ``research/gap-backlog/02-cases-classification-analysis.md``
(GAP-CASE-02, 06, 07, 08, 09, 13 and section 3.3/3.4).
"""

from __future__ import annotations

import csv
import io
import json
import zipfile

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from qualix.cli import app as cli_app
from qualix.db import Project
from qualix.services import (
    audit,
    cases,
    coding,
    privacy,
    relations,
    sources,
)
from qualix.web.app import create_app

runner = CliRunner()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _invoke(path, *args):
    return runner.invoke(cli_app, ["--project", str(path), *args])


def _ok(res):
    assert res.exit_code == 0, res.output
    return json.loads(res.output)


def _fail(res, expected_code=1):
    assert res.exit_code == expected_code, res.output
    return json.loads(res.output)


def _csv_rows(payload: bytes):
    return list(csv.reader(io.StringIO(payload.decode("utf-8-sig"))))


def _client(path):
    return TestClient(create_app(path))


def _open(path):
    return Project.open(path)


def _open_ro(path):
    return Project.open(path, readonly=True)


def _make_csv(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8-sig")
    return path


def _attr_values(p, item_id):
    rows = p.query(
        "SELECT v.attribute_id, v.value_text, v.value_number, v.value_date, "
        "v.value_bool, v.option_id, v.ordinal, a.name AS attribute_name "
        "FROM attribute_values v JOIN attributes a ON a.id = v.attribute_id "
        "WHERE v.item_id = ? ORDER BY a.ordinal, v.ordinal",
        (item_id,),
    )
    out = {}
    for row in rows:
        out.setdefault(row["attribute_name"], []).append(dict(row))
    return out


def _case_values(snapshot, case_id):
    row = next(c for c in snapshot["cases"] if c["item"]["id"] == case_id)
    out = {}
    for value in row["values"]:
        out.setdefault(value["attribute_name"], []).append(value)
    return out


# ---------------------------------------------------------------------------
# Case CRUD, hierarchy, delete preview, consent blockers
# ---------------------------------------------------------------------------


def test_case_crud_http_create_update_undo_redo_and_reopen(tmp_path):
    """GAP-CASE-06 R1/R7: create, validate, update, undo/redo, persist."""
    path = tmp_path / "case-crud.qlx"
    p = Project.create(path, "Case CRUD")
    try:
        cls = cases.create_classification(p, "Participants")
        cases.create_attribute(p, cls["id"], "Role", data_type="text")
    finally:
        p.close()

    with _client(path) as client:
        r = client.post("/api/v1/cases", json={
            "name": "Ken Nakamura", "description": "Initial notes",
            "alias": "Ken"})
        assert r.status_code == 200, r.text
        item = r.json()["item"]
        cid = item["id"]
        assert item["name"] == "Ken Nakamura"
        assert item["description"] == "Initial notes"
        assert item["props"]["alias"] == "Ken"

        snapshot = client.get("/api/v1/cases").json()
        row = next(c for c in snapshot["cases"] if c["item"]["id"] == cid)
        assert row["values"] == []
        assert snapshot["privacy_revision"] == 0

        # Invalid creates are rejected without writing.
        for body, expected in (
            ({"name": "  "}, 400),
            ({"name": "Bad/Name"}, 400),
            ({"name": "X", "bogus": 1}, 400),
            ({"name": "Stale", "expected_privacy_revision": 99}, 409),
        ):
            r = client.post("/api/v1/cases", json=body)
            assert r.status_code == expected, (body, r.text)
        assert client.get("/api/v1/cases").json()["cases"] == [
            c for c in client.get("/api/v1/cases").json()["cases"]
            if c["item"]["id"] == cid]

        # One PATCH is one undoable command (name + description + alias).
        r = client.patch(f"/api/v1/cases/{cid}", json={
            "name": "Ken N.", "description": "Revised notes", "alias": "KN"})
        assert r.status_code == 200, r.text
        updated = r.json()["case"]
        assert updated["name"] == "Ken N."
        assert updated["description"] == "Revised notes"
        assert updated["props"]["alias"] == "KN"

        for body, expected in (
            ({}, 400),
            ({"bogus": 1}, 400),
            ({"name": "Bad/Name"}, 400),
            ({"parent_id": cid}, 400),
        ):
            r = client.patch(f"/api/v1/cases/{cid}", json=body)
            assert r.status_code == expected, (body, r.text)
        assert client.patch("/api/v1/cases/missing", json={
            "alias": "x"}).status_code == 404

        # Undo restores the pre-update case; redo reapplies the update.
        assert client.post("/api/v1/undo").json()["undone"] is True
        row = next(c for c in client.get("/api/v1/cases").json()["cases"]
                   if c["item"]["id"] == cid)
        assert row["item"]["name"] == "Ken Nakamura"
        assert row["item"]["description"] == "Initial notes"
        assert row["item"]["props"]["alias"] == "Ken"
        assert client.post("/api/v1/redo").json()["redone"] is True
        row = next(c for c in client.get("/api/v1/cases").json()["cases"]
                   if c["item"]["id"] == cid)
        assert row["item"]["name"] == "Ken N."
        assert row["item"]["props"]["alias"] == "KN"

    # Reopen the project: the update is persisted and the audit chain intact.
    p = _open_ro(path)
    try:
        stored = p.query_one(
            "SELECT name, description, props FROM items WHERE id = ?", (cid,))
        assert stored["name"] == "Ken N."
        assert stored["description"] == "Revised notes"
        assert json.loads(stored["props"])["alias"] == "KN"
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_case_hierarchy_delete_preview_consent_blockers_and_undo_http(tmp_path):
    """GAP-CASE-02/05/06: hierarchy, preview counts, consent blockers, undo."""
    path = tmp_path / "case-tree.qlx"
    p = Project.create(path, "Case Tree")
    try:
        cls = cases.create_classification(p, "Participants")
        role = cases.create_attribute(p, cls["id"], "Role", data_type="text")
        src1 = sources.add_text(p, "Interview 1", "alpha beta gamma")
    finally:
        p.close()

    with _client(path) as client:
        parent = client.post("/api/v1/cases", json={
            "name": "Household", "description": "Parent case"}).json()["item"]
        assert parent["parent_id"] is None
        child_resp = client.post("/api/v1/cases", json={
            "name": "Ken", "parent_id": parent["id"]})
        assert child_resp.status_code == 200, child_resp.text
        child = child_resp.json()["item"]
        assert child["hierarchical_name"] in {"Household/Ken",
                                              "Household\\Ken"}

        # A case cannot be moved into its own descendant.
        r = client.patch(f"/api/v1/cases/{parent['id']}",
                         json={"parent_id": child["id"]})
        assert r.status_code == 400, r.text
        assert "cannot move" in r.json()["error"]

        # A source parented under the child is a legacy binding.
        r = client.post("/api/v1/sources", json={
            "name": "Survey response", "text": "gamma delta",
            "parent_id": child["id"]})
        assert r.status_code == 200, r.text
        src2_id = r.json()["source"]["item_id"]

        # Explicit link + typed value on the child.
        r = client.post(f"/api/v1/cases/{child['id']}/sources",
                        json={"source_ids": [src1["item_id"]],
                              "link_kind": "whole"})
        assert r.status_code == 200 and r.json()["created"] == 1
        r = client.post("/api/v1/attribute-values", json={
            "attribute_id": role["id"], "item_id": child["id"],
            "value": "Child role", "expected_privacy_revision": 0})
        assert r.status_code == 200, r.text

        # Preview counts cover descendants, links and values.
        r = client.get(f"/api/v1/cases/{parent['id']}/delete-preview")
        assert r.status_code == 200, r.text
        prev = r.json()
        assert prev["can_delete"] is True and prev["blockers"] == []
        assert prev["counts"] == {
            "child_cases": 1,
            "explicit_source_links": 1,
            "legacy_source_links": 1,
            "descendant_sources": 1,
            "source_consent_links": 0,
            "attribute_values": 1,
            "classification_memberships": 1,
            "dataset_rows": 0,
            "consent_links": 0,
            "framework_summaries": 0,
        }

        # Consent covering both the child case and its source blocks deletion.
        r = client.post("/api/v1/privacy/consents", json={
            "participant_code": "P01", "purposes": ["analysis"]})
        assert r.status_code == 200, r.text
        consent = r.json()
        assert client.post(f"/api/v1/privacy/consents/{consent['id']}/cases",
                           json={"case_ids": [child["id"]]}).status_code == 200
        assert client.post(f"/api/v1/privacy/consents/{consent['id']}/sources",
                           json={"source_ids": [src2_id]}).status_code == 200

        prev = client.get(f"/api/v1/cases/{parent['id']}/delete-preview").json()
        assert prev["can_delete"] is False
        assert set(prev["blockers"]) == {
            "consent_linked_case", "consent_linked_source"}
        assert prev["counts"]["consent_links"] == 1
        assert prev["counts"]["source_consent_links"] == 1
        r = client.delete(f"/api/v1/items/{parent['id']}")
        assert r.status_code == 409, r.text
        snapshot = client.get("/api/v1/cases").json()
        ids = {c["item"]["id"] for c in snapshot["cases"]}
        assert {parent["id"], child["id"]} <= ids

        # Unlink consent -> blockers clear -> delete -> undo restores the tree.
        assert client.delete(
            f"/api/v1/privacy/consents/{consent['id']}/cases/{child['id']}"
        ).status_code == 200
        prev = client.get(f"/api/v1/cases/{parent['id']}/delete-preview").json()
        assert prev["blockers"] == ["consent_linked_source"]
        assert client.delete(
            f"/api/v1/privacy/consents/{consent['id']}/sources/{src2_id}"
        ).status_code == 200
        prev = client.get(f"/api/v1/cases/{parent['id']}/delete-preview").json()
        assert prev["can_delete"] is True and prev["blockers"] == []

        r = client.delete(f"/api/v1/items/{parent['id']}")
        assert r.status_code == 200 and r.json()["deleted"] is True
        snapshot = client.get("/api/v1/cases").json()
        assert all(c["item"]["id"] not in (parent["id"], child["id"])
                   for c in snapshot["cases"])
        assert client.get(f"/api/v1/sources/{src2_id}").status_code == 404

        assert client.post("/api/v1/undo").json()["undone"] is True
        snapshot = client.get("/api/v1/cases").json()
        ids = {c["item"]["id"] for c in snapshot["cases"]}
        assert {parent["id"], child["id"]} <= ids
        assert _case_values(snapshot, child["id"])["Role"][0]["value_text"] \
            == "Child role"
        cls_row = next(c for c in snapshot["classifications"]
                       if c["item"]["id"] == cls["id"])
        assert child["id"] in {m["item_id"] for m in cls_row["members"]}
        links = client.get(f"/api/v1/cases/{child['id']}/sources").json()
        assert links["explicit_count"] == 1
        assert links["links"][0]["source_id"] == src1["item_id"]
        restored_source = client.get(f"/api/v1/sources/{src2_id}")
        assert restored_source.status_code == 200
        assert restored_source.json()["source"]["name"] == "Survey response"

    p = _open_ro(path)
    try:
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


# ---------------------------------------------------------------------------
# Explicit case <-> source bindings, unlink, backfill
# ---------------------------------------------------------------------------


def test_case_links_http_whole_span_row_validation_reanchor_unlink_undo(tmp_path):
    """GAP-CASE-02 R1/R2/R3/R9: whole/span/row bindings and undo."""
    path = tmp_path / "case-links.qlx"
    p = Project.create(path, "Case Links")
    try:
        text_src = sources.add_text(p, "Interview", "alpha beta gamma delta")
        survey_csv = _make_csv(
            tmp_path, "survey.csv",
            "Participant,Group,Score\nKen,Fishing,5\nWanda,Tourism,3\n")
        survey = sources.import_file(p, survey_csv)
        assert survey["metadata"]["row_count"] == 2
        case = cases.create_case(p, "P1")
    finally:
        p.close()

    text_id = text_src["item_id"]
    survey_id = survey["item_id"]
    case_id = case["id"]

    with _client(path) as client:
        # Whole link and exact-duplicate skipping.
        r = client.post(f"/api/v1/cases/{case_id}/sources", json={
            "source_ids": [text_id], "link_kind": "whole"})
        assert r.status_code == 200, r.text
        assert r.json()["created"] == 1
        whole_link = r.json()["links"][0]
        assert whole_link["link_kind"] == "whole"
        dup = client.post(f"/api/v1/cases/{case_id}/sources", json={
            "source_ids": [text_id], "link_kind": "whole"}).json()
        assert dup["created"] == 0 and dup["duplicates"] == 1

        # Validation errors are clear 400/404 responses.
        bad_cases = [
            ({"source_ids": [text_id], "link_kind": "bogus"},
             400, "link_kind must be one of"),
            ({"source_ids": [text_id], "link_kind": "span"},
             400, "spans are required"),
            ({"source_ids": [text_id], "link_kind": "span",
              "spans": [{"start_x": 100, "length_x": 5}]},
             400, "span exceeds source text bounds"),
            ({"source_ids": [text_id], "link_kind": "span",
              "spans": [{"start_x": 0, "length_x": 0}]},
             400, "span length must be positive"),
            ({"source_ids": [text_id], "link_kind": "span",
              "spans": [{"start_x": 0, "length_x": 5}],
              "rows": [{"start_y": 0, "length_y": 1}]},
             400, "spans and rows cannot be combined"),
            ({"source_ids": [survey_id], "link_kind": "row"},
             400, "rows are required"),
            ({"source_ids": [survey_id], "link_kind": "row",
              "rows": [{"start_y": 2, "length_y": 1}]},
             400, "row range exceeds dataset rows"),
            ({"source_ids": [case_id], "link_kind": "whole"},
             400, "target must be a source or memo"),
            ({"source_ids": [], "link_kind": "whole"},
             400, "source_ids must be a non-empty list"),
            ({"source_ids": [text_id], "link_kind": "whole", "bogus": 1},
             400, "unknown request field"),
        ]
        for body, status, needle in bad_cases:
            r = client.post(f"/api/v1/cases/{case_id}/sources", json=body)
            assert r.status_code == status, (body, r.text)
            assert needle in r.json()["error"], (body, r.text)
        assert client.post("/api/v1/cases/missing/sources", json={
            "source_ids": [text_id]}).status_code == 404

        # Row link validates against imported dataset metadata.
        r = client.post(f"/api/v1/cases/{case_id}/sources", json={
            "source_ids": [survey_id], "link_kind": "row",
            "rows": [{"start_y": 1, "length_y": 1}]})
        assert r.status_code == 200, r.text
        row_link = r.json()["links"][0]
        assert row_link["link_kind"] == "row"
        assert row_link["start_y"] == 1 and row_link["length_y"] == 1

        # Two span links; exact duplicates skipped, all one command.
        spans = client.post(f"/api/v1/cases/{case_id}/sources", json={
            "source_ids": [text_id], "link_kind": "span",
            "spans": [{"start_x": 0, "length_x": 5},
                      {"start_x": 6, "length_x": 4}]})
        assert spans.status_code == 200, spans.text
        assert spans.json()["created"] == 2
        assert spans.json()["links"][0]["start_x"] == 0
        duplicate_span = client.post(f"/api/v1/cases/{case_id}/sources", json={
            "source_ids": [text_id], "link_kind": "span",
            "spans": [{"start_x": 0, "length_x": 5}]}).json()
        assert duplicate_span["created"] == 0
        assert duplicate_span["duplicates"] == 1
        span_link_id = spans.json()["links"][0]["id"]

        listed = client.get(f"/api/v1/cases/{case_id}/sources").json()
        assert listed["explicit_count"] == 4
        assert listed["legacy_count"] == 0
        assert {l["link_kind"] for l in listed["links"]} == {
            "whole", "span", "row"}
        by_source = {l["source_id"]: l["source"] for l in listed["links"]}
        assert by_source[text_id]["name"] == "Interview"
        assert set(listed["effective_sources"]) == {text_id, survey_id}

    # Forced prefix edit re-anchors span links to their original passage.
    p = _open(path)
    try:
        sources.update_text(p, text_id, "XX alpha beta gamma delta", force=True)
    finally:
        p.close()

    with _client(path) as client:
        listed = client.get(f"/api/v1/cases/{case_id}/sources").json()
        span_links = sorted(
            (l for l in listed["links"] if l["link_kind"] == "span"),
            key=lambda l: l["start_x"])
        assert [(l["start_x"], l["length_x"]) for l in span_links] == [
            (3, 5), (9, 4)]

        # Unlink one span via link_id (single undo step).
        r = client.delete(
            f"/api/v1/cases/{case_id}/sources/{text_id}?link_id={span_link_id}")
        assert r.status_code == 200 and r.json()["unlinked"] == 1
        assert client.get(
            f"/api/v1/cases/{case_id}/sources").json()["explicit_count"] == 3
        assert client.post("/api/v1/undo").json()["undone"] is True
        assert client.get(
            f"/api/v1/cases/{case_id}/sources").json()["explicit_count"] == 4

        # Unlink the dataset row binding by source, then undo.
        r = client.delete(
            f"/api/v1/cases/{case_id}/sources/{survey_id}")
        assert r.status_code == 200 and r.json()["unlinked"] == 1
        assert client.get(
            f"/api/v1/cases/{case_id}/sources").json()["explicit_count"] == 3
        assert client.post("/api/v1/undo").json()["undone"] is True
        assert client.get(
            f"/api/v1/cases/{case_id}/sources").json()["explicit_count"] == 4

    p = _open_ro(path)
    try:
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_legacy_case_links_backfill_cli_dry_run_idempotent_undo(tmp_path):
    """GAP-CASE-02 R6: legacy parent/relationship backfill and CLI unlink."""
    path = tmp_path / "backfill.qlx"
    p = Project.create(path, "Backfill")
    try:
        case_a = cases.create_case(p, "Case A")
        case_b = cases.create_case(p, "Case B")
        case_c = cases.create_case(p, "Case C")
        case_d = cases.create_case(p, "Case D")
        s_a = sources.add_text(p, "S-A.txt", "alpha",
                               parent_id=case_a["id"])
        s_b = sources.add_text(p, "S-B.txt", "beta")
        relations.create_relationship(p, case_b["id"], s_b["item_id"])
        s_c = sources.add_text(p, "S-C.txt", "gamma")
        relations.create_relationship(p, case_c["id"], s_c["item_id"])
        relations.create_relationship(p, case_d["id"], s_c["item_id"])
    finally:
        p.close()

    # Dry run reports exactly what it would materialize and writes nothing.
    dry = _ok(_invoke(path, "case", "links", "backfill", "--dry-run",
                      "--json"))
    assert dry["dry_run"] is True
    assert dry["would_create"] == 2
    planned = {(e["case_id"], e["source_id"]): e["origin"]
               for e in dry["links"]}
    assert planned == {
        (case_a["id"], s_a["item_id"]): "legacy_parent",
        (case_b["id"], s_b["item_id"]): "legacy_relationship",
    }
    assert dry["skipped"] == [{
        "source_id": s_c["item_id"],
        "case_ids": sorted([case_c["id"], case_d["id"]]),
        "reason": "multi_case_legacy_attachment",
    }]
    before = _ok(_invoke(path, "case", "sources", "Case A", "--json"))
    assert before["explicit_count"] == 0
    assert before["legacy_count"] == 1
    assert before["effective_sources"] == [s_a["item_id"]]

    # Real run materializes both unambiguous links.
    real = _ok(_invoke(path, "case", "links", "backfill", "--json"))
    assert real["dry_run"] is False and real["created"] == 2
    assert {(l["case_id"], l["source_id"]) for l in real["links"]} == {
        (case_a["id"], s_a["item_id"]), (case_b["id"], s_b["item_id"])}
    after_a = _ok(_invoke(path, "case", "sources", "Case A", "--json"))
    assert after_a["explicit_count"] == 1
    assert after_a["links"][0]["source"]["name"] == "S-A.txt"
    assert after_a["legacy_links"][0]["ignored"] is True
    after_c = _ok(_invoke(path, "case", "sources", "Case C", "--json"))
    assert after_c["explicit_count"] == 0
    assert after_c["legacy_count"] == 1
    assert after_c["effective_sources"] == [s_c["item_id"]]

    # Backfill is one undoable group; redo restores both explicit links.
    _ok(_invoke(path, "undo"))
    undone_a = _ok(_invoke(path, "case", "sources", "Case A", "--json"))
    assert undone_a["explicit_count"] == 0
    undone_b = _ok(_invoke(path, "case", "sources", "Case B", "--json"))
    assert undone_b["explicit_count"] == 0
    _ok(_invoke(path, "redo"))
    redone_a = _ok(_invoke(path, "case", "sources", "Case A", "--json"))
    assert redone_a["explicit_count"] == 1

    # CLI unlink is undoable; legacy fallback keeps the source effective.
    unlinked = _ok(_invoke(path, "case", "unlink", "Case A",
                           s_a["item_id"], "--json"))
    assert unlinked["unlinked"] == 1
    unlinked_a = _ok(_invoke(path, "case", "sources", "Case A", "--json"))
    assert unlinked_a["explicit_count"] == 0
    assert unlinked_a["effective_sources"] == [s_a["item_id"]]
    _ok(_invoke(path, "undo"))
    assert _ok(_invoke(path, "case", "sources", "Case A",
                       "--json"))["explicit_count"] == 1

    # A second backfill is idempotent (ambiguous source still skipped).
    again = _ok(_invoke(path, "case", "links", "backfill", "--json"))
    assert again["created"] == 0
    assert [s["source_id"] for s in again["skipped"]] == [s_c["item_id"]]

    p = _open_ro(path)
    try:
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_cli_create_cases_from_sources_policies_undo_and_persistence(tmp_path):
    """GAP-CASE-02 R5/R9: create cases from sources with existing policies."""
    path = tmp_path / "from-sources.qlx"
    p = Project.create(path, "From Sources")
    try:
        s1 = sources.add_text(p, "Ken.txt", "alpha beta")
        s2 = sources.add_text(p, "Wanda.txt", "gamma delta")
        s3 = sources.add_text(p, "Notes.txt", "field notes")
        cases.create_classification(p, "Participant")
    finally:
        p.close()

    res = _ok(_invoke(path, "case", "from-sources", s1["item_id"],
                      s2["item_id"], "--classification", "Participant",
                      "--naming", "source_title", "--json"))
    assert len(res["created"]) == 2
    assert {c["case"]["name"] for c in res["created"]} == {"Ken", "Wanda"}
    link_by_source = {c["link"]["source_id"]: c["case"]["id"]
                      for c in res["created"]}
    assert set(link_by_source) == {s1["item_id"], s2["item_id"]}
    ken_id = link_by_source[s1["item_id"]]

    cls_show = _ok(_invoke(path, "classification", "show", "Participant",
                           "--json"))
    assert cls_show["member_count"] == 2
    assert {m["name"] for m in cls_show["members"]} == {"Ken", "Wanda"}
    ken_show = _ok(_invoke(path, "case", "show", "Ken", "--json"))
    assert ken_show["links"]["effective_sources"] == [s1["item_id"]]
    assert ken_show["links"]["explicit_count"] == 1

    # skip, reuse and error policies for an already-bound source.
    skipped = _ok(_invoke(path, "case", "from-sources", s1["item_id"],
                          "--existing", "skip", "--json"))
    assert skipped["created"] == [] and skipped["skipped"] == [{
        "source_id": s1["item_id"], "case_id": ken_id}]
    reused = _ok(_invoke(path, "case", "from-sources", s1["item_id"],
                         "--existing", "reuse", "--json"))
    assert len(reused["created"]) == 1
    assert reused["created"][0]["reused"] is True
    assert reused["created"][0]["case"]["id"] == ken_id
    conflict = _fail(_invoke(path, "case", "from-sources", s1["item_id"],
                             "--existing", "error", "--json"))
    assert conflict["error_code"] == "conflict"
    assert "already bound" in conflict["error"]
    assert _ok(_invoke(path, "case", "list", "--json"))["total"] == 2

    # Default naming keeps the source name; a single undo removes that case.
    notes = _ok(_invoke(path, "case", "from-sources", s3["item_id"],
                        "--json"))
    assert notes["created"][0]["case"]["name"] == "Notes.txt"
    _ok(_invoke(path, "undo"))
    assert _ok(_invoke(path, "case", "list", "--json"))["total"] == 2
    # The first create-from-sources is one undo group; redo restores it.
    _ok(_invoke(path, "undo"))
    assert _ok(_invoke(path, "case", "list", "--json"))["total"] == 0
    _ok(_invoke(path, "redo"))
    listed = _ok(_invoke(path, "case", "list", "--json"))
    assert {c["name"] for c in listed["cases"]} == {"Ken", "Wanda"}
    assert all(c["source_count"] == 1 for c in listed["cases"])
    with_sources = _ok(_invoke(path, "case", "list", "--has-sources",
                               "--json"))
    assert with_sources["total"] == 2

    # Persisted across reopen and audit chain valid.
    p = _open_ro(path)
    try:
        assert audit.verify_chain(p)["ok"] is True
        assert p.scalar("SELECT COUNT(*) FROM case_source_links") == 2
        assert p.scalar(
            "SELECT COUNT(*) FROM classifications_members") == 2
    finally:
        p.close()


# ---------------------------------------------------------------------------
# Case coding, merge and split CLI flows
# ---------------------------------------------------------------------------


def test_cli_case_code_requires_attachment_range_and_undo(tmp_path):
    """GAP-CASE-03/13: case-context coding validates link overlap and rows."""
    path = tmp_path / "case-code.qlx"
    p = Project.create(path, "Case Code")
    try:
        src = sources.add_text(p, "Interview.txt", "0123456789")
        survey_csv = _make_csv(
            tmp_path, "survey.csv", "A,B\n1,2\n3,4\n")
        survey = sources.import_file(p, survey_csv)
        assert survey["metadata"]["row_count"] == 2
        code = coding.create_code(p, "Quota")
        ken = cases.create_case(p, "Ken")
        tom = cases.create_case(p, "Tom")
    finally:
        p.close()

    src_id = src["item_id"]
    survey_id = survey["item_id"]
    code_id = code["id"]
    ken_id = ken["id"]

    # Span links for Ken (0:5) and Tom (5:10); row link for Tom.
    linked = _ok(_invoke(path, "case", "link", "Ken", src_id,
                         "--kind", "span", "--range", "0:5", "--json"))
    assert linked["links"][0]["start_x"] == 0
    assert linked["links"][0]["length_x"] == 5
    _ok(_invoke(path, "case", "link", "Tom", src_id,
                "--kind", "span", "--range", "5:10", "--json"))
    row_link = _ok(_invoke(path, "case", "link", "Tom", survey_id,
                           "--kind", "row", "--row", "1", "--json"))
    assert row_link["links"][0]["start_y"] == 1
    assert row_link["links"][0]["length_y"] == 1

    # Outside Ken's span range -> refused; inside -> coded.
    denied = _fail(_invoke(path, "case", "code", "Ken", code_id,
                           "--source", src_id, "--range", "5:10", "--json"))
    assert "not attached" in denied["error"]
    coded = _ok(_invoke(path, "case", "code", "Ken", code_id,
                        "--source", src_id, "--range", "0:5", "--json"))
    assert coded["created"] is True and coded["duplicate"] is False
    assert coded["case_id"] == ken_id and coded["code_id"] == code_id
    assert coded["reference"]["start_x"] == 0
    assert coded["reference"]["length_x"] == 5
    assert coded["id"] == coded["reference"]["id"]
    again = _ok(_invoke(path, "case", "code", "Ken", code_id,
                        "--source", src_id, "--range", "0:5", "--json"))
    assert again["id"] == coded["id"]
    assert again["created"] is False and again["duplicate"] is True

    # Row-attached coding must target an attached row.
    wrong_row = _fail(_invoke(path, "case", "code", "Tom", code_id,
                              "--source", survey_id, "--row", "0", "--json"))
    assert "not attached" in wrong_row["error"]
    row_ref = _ok(_invoke(path, "case", "code", "Tom", code_id,
                          "--source", survey_id, "--row", "1", "--col", "1",
                          "--json"))
    assert row_ref["reference"]["ref_type"] == "rows"
    assert row_ref["reference"]["start_y"] == 1
    assert row_ref["reference"]["start_z"] == 1
    out_of_range = _fail(_invoke(path, "case", "link", "Tom", survey_id,
                                 "--kind", "row", "--row", "5", "--json"))
    assert "row range exceeds dataset rows" in out_of_range["error"]

    # Range/code errors are clean JSON envelopes.
    bad_range = _fail(_invoke(path, "case", "code", "Ken", code_id,
                              "--source", src_id, "--range", "6:3", "--json"))
    assert "0 <= START < END" in bad_range["error"]
    missing_code = _fail(_invoke(path, "case", "code", "Ken", "no-such-code",
                                 "--source", src_id, "--range", "0:5",
                                 "--json"))
    assert missing_code["error_code"] == "not_found"

    # Undo removes the last reference (row ref); redo restores it.
    _ok(_invoke(path, "undo"))
    p = _open_ro(path)
    try:
        refs = [dict(r) for r in p.query(
            "SELECT start_x, length_x, start_y, ref_type FROM coding_references "
            "ORDER BY start_x")]
    finally:
        p.close()
    assert refs == [{"start_x": 0, "length_x": 5, "start_y": None,
                     "ref_type": "coding"}]
    _ok(_invoke(path, "redo"))
    p = _open_ro(path)
    try:
        refs = [dict(r) for r in p.query(
            "SELECT start_y, ref_type FROM coding_references "
            "WHERE start_y IS NOT NULL")]
        assert refs == [{"start_y": 1, "ref_type": "rows"}]
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_cli_case_merge_and_split_workflow_undo_redo(tmp_path):
    """GAP-CASE-06 R4/R5 + GAP-CASE-13: merge conflicts, split, undo."""
    path = tmp_path / "merge-split.qlx"
    p = Project.create(path, "Merge Split")
    try:
        cls = cases.create_classification(p, "Participant")
        region = cases.create_attribute(p, cls["id"], "Region",
                                        data_type="single_select")
        for opt in ("North", "South"):
            cases.add_attribute_option(p, region["id"], opt)
        tags = cases.create_attribute(p, cls["id"], "Tags",
                                      data_type="multi_select")
        for opt in ("A", "B", "C"):
            cases.add_attribute_option(p, tags["id"], opt)
        ken = cases.create_case(p, "Ken", alias="K")
        old = cases.create_case(p, "Ken old")
        cases.set_value(p, region["id"], ken["id"], "North")
        cases.set_value(p, tags["id"], ken["id"], "A", ordinal=0)
        cases.set_value(p, region["id"], old["id"], "South")
        cases.set_value(p, tags["id"], old["id"], "A", ordinal=0)
        cases.set_value(p, tags["id"], old["id"], "B", ordinal=1)
        s1 = sources.add_text(p, "S1.txt", "alpha beta")
        s2 = sources.add_text(p, "S2.txt", "gamma delta")
        cases.link_sources(p, ken["id"], [s1["item_id"]])
        cases.link_sources(p, old["id"], [s2["item_id"]])
    finally:
        p.close()
    s1_id, s2_id = s1["item_id"], s2["item_id"]
    ken_id, old_id = ken["id"], old["id"]

    # Preview counts conflicts and copied values without writing.
    dry = _ok(_invoke(path, "case", "merge", "Ken", "Ken old",
                      "--dry-run", "--json"))
    assert dry["dry_run"] is True
    assert dry["blockers"] == []
    assert dry["target"]["id"] == ken_id
    plan = dry["sources"][0]
    assert plan["id"] == old_id
    assert plan["values_total"] == 3
    assert plan["value_conflicts"] == 2
    assert plan["values_to_copy"] == 1
    assert plan["links_to_move"] == 1
    assert _ok(_invoke(path, "case", "show", "Ken old", "--json"))["id"] \
        == old_id

    # Destructive merge requires --yes, and validates its policy option.
    no_yes = _fail(_invoke(path, "case", "merge", "Ken", "Ken old", "--json"))
    assert no_yes["requires_yes"] is True
    assert no_yes["error_code"] == "confirmation_required"
    bad_policy = _fail(_invoke(path, "case", "merge", "Ken", "Ken old",
                               "--yes", "--attribute-policy", "bogus",
                               "--json"))
    assert "attribute-policy" in bad_policy["error"]
    assert _ok(_invoke(path, "case", "show", "Ken old", "--json"))["id"] \
        == old_id

    # Merge moves links, keeps target on conflict and copies non-conflicting.
    merged = _ok(_invoke(path, "case", "merge", "Ken", "Ken old",
                         "--yes", "--json"))
    assert merged["merged"] == 1 and merged["links_moved"] == 1
    assert merged["values_copied"] == 1 and merged["id"] == ken_id
    assert _invoke(path, "case", "show", "Ken old", "--json").exit_code == 1
    combined = _ok(_invoke(path, "case", "show", "Ken", "--json"))
    values = {}
    for v in combined["values"]:
        values.setdefault(v["attribute"], []).append(v["value"])
    assert values["Region"] == ["North"]
    assert sorted(values["Tags"]) == ["A", "B"]
    assert set(combined["links"]["effective_sources"]) == {s1_id, s2_id}

    # One undo restores both source case and target's pre-merge state.
    undone = _ok(_invoke(path, "undo"))
    assert undone["undone"] is True and undone["command_type"] == "case.merge"
    old_show = _ok(_invoke(path, "case", "show", "Ken old", "--json"))
    assert old_show["links"]["effective_sources"] == [s2_id]
    old_vals = {}
    for v in old_show["values"]:
        old_vals.setdefault(v["attribute"], []).append(v["value"])
    assert old_vals["Region"] == ["South"]
    assert sorted(old_vals["Tags"]) == ["A", "B"]
    ken_undone = _ok(_invoke(path, "case", "show", "Ken", "--json"))
    assert ken_undone["links"]["effective_sources"] == [s1_id]
    und_vals = {}
    for v in ken_undone["values"]:
        und_vals.setdefault(v["attribute"], []).append(v["value"])
    assert und_vals["Region"] == ["North"]
    assert und_vals["Tags"] == ["A"]

    # Redo re-applies the merge; then split off a follow-up case.
    _ok(_invoke(path, "redo"))
    split = _ok(_invoke(path, "case", "split", "Ken", "--name", "Follow-up",
                        "--copy-attribute", "Region", "--source", s2_id,
                        "--json"))
    new_id = split["id"]
    assert split["values_copied"] == 1 and split["links_moved"] == 1
    assert split["sources_moved"] == [s2_id]
    follow = _ok(_invoke(path, "case", "show", "Follow-up", "--json"))
    follow_vals = {}
    for v in follow["values"]:
        follow_vals.setdefault(v["attribute"], []).append(v["value"])
    assert follow_vals == {"Region": ["North"]}
    assert follow["links"]["effective_sources"] == [s2_id]
    assert _ok(_invoke(path, "case", "show", "Ken", "--json"))[
        "links"]["effective_sources"] == [s1_id]

    # Failed split is atomic: no partial link move, no new case.
    bad_split = _fail(_invoke(path, "case", "split", "Ken",
                              "--name", "Broken", "--source", s1_id,
                              "--source", s2_id, "--json"))
    assert "not linked" in bad_split["error"]
    assert _invoke(path, "case", "show", "Broken", "--json").exit_code == 1
    assert _ok(_invoke(path, "case", "show", "Ken", "--json"))[
        "links"]["effective_sources"] == [s1_id]

    # Undo of the split removes the new case and restores both links.
    undo_split = _ok(_invoke(path, "undo"))
    assert undo_split["command_type"] == "case.split"
    assert _invoke(path, "case", "show", new_id, "--json").exit_code == 1
    restored = _ok(_invoke(path, "case", "show", "Ken", "--json"))
    assert set(restored["links"]["effective_sources"]) == {s1_id, s2_id}

    p = _open_ro(path)
    try:
        assert p.scalar("SELECT COUNT(*) FROM items WHERE type = 'case'") == 1
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


# ---------------------------------------------------------------------------
# Attributes: all types, validation, options
# ---------------------------------------------------------------------------


def test_http_typed_attribute_values_all_types_validation_and_undo(tmp_path):
    """GAP-CASE-07/08: every type stored/validated through HTTP + undo."""
    path = tmp_path / "typed-http.qlx"
    p = Project.create(path, "Typed HTTP")
    try:
        cls = cases.create_classification(p, "Measurements")
        attrs = {
            "note": cases.create_attribute(p, cls["id"], "Note",
                                           data_type="text"),
            "score": cases.create_attribute(p, cls["id"], "Score",
                                            data_type="number"),
            "count": cases.create_attribute(p, cls["id"], "Count",
                                            data_type="integer"),
            "enrolled": cases.create_attribute(p, cls["id"], "Enrolled",
                                               data_type="date"),
            "active": cases.create_attribute(p, cls["id"], "Active",
                                             data_type="boolean"),
            "region": cases.create_attribute(p, cls["id"], "Region",
                                             data_type="single_select"),
            "tags": cases.create_attribute(p, cls["id"], "Tags",
                                           data_type="multi_select"),
        }
        for opt in ("North", "South"):
            cases.add_attribute_option(p, attrs["region"]["id"], opt)
        for opt in ("A", "B", "C"):
            cases.add_attribute_option(p, attrs["tags"]["id"], opt)
    finally:
        p.close()

    with _client(path) as client:
        r = client.post("/api/v1/cases", json={"name": "Ken"})
        assert r.status_code == 200, r.text
        cid = r.json()["item"]["id"]

        def post_value(attr, value, *, ordinal=None):
            body = {"attribute_id": attrs[attr]["id"], "item_id": cid,
                    "value": value}
            if ordinal is not None:
                body["ordinal"] = ordinal
            return client.post("/api/v1/attribute-values", json=body)

        r = post_value("note", "Field note")
        assert r.status_code == 200 and r.json()["value"]["value_text"] \
            == "Field note"
        r = post_value("score", 42)
        assert r.status_code == 200
        assert r.json()["value"]["value_number"] == 42.0
        r = post_value("count", 50)
        assert r.status_code == 200
        assert r.json()["value"]["value_number"] == 50.0
        assert r.json()["value"]["value_text"] == "50"
        r = post_value("enrolled", "2024-02-29")
        assert r.status_code == 200
        assert r.json()["value"]["value_date"] == "2024-02-29"
        r = post_value("active", True)
        assert r.status_code == 200
        assert r.json()["value"]["value_bool"] == 1
        r = post_value("region", "North")
        assert r.status_code == 200
        region_val = r.json()["value"]
        assert region_val["value_text"] == "North"
        assert region_val["option_id"]
        r = post_value("tags", "A", ordinal=0)
        assert r.status_code == 200 and r.json()["value"]["ordinal"] == 0
        first_tag_option = r.json()["value"]["option_id"]
        r = post_value("tags", "B", ordinal=1)
        assert r.status_code == 200 and r.json()["value"]["ordinal"] == 1
        assert r.json()["value"]["option_id"] != first_tag_option

        snapshot = client.get("/api/v1/cases").json()
        values = _case_values(snapshot, cid)
        assert values["Note"][0]["value_text"] == "Field note"
        assert values["Score"][0]["value_number"] == 42.0
        assert values["Count"][0]["value_number"] == 50.0
        assert values["Enrolled"][0]["value_date"] == "2024-02-29"
        assert values["Active"][0]["value_bool"] == 1
        assert values["Region"][0]["value_text"] == "North"
        assert [v["value_text"] for v in values["Tags"]] == ["A", "B"]
        cls_row = next(c for c in snapshot["classifications"]
                       if c["item"]["id"] == cls["id"])
        member_ids = {m["item_id"] for m in cls_row["members"]}
        assert member_ids == {cid}

        # Typed storage lands in the correct columns.
        p = _open_ro(path)
        try:
            stored = _attr_values(p, cid)
            assert stored["Note"][0]["value_text"] == "Field note"
            assert stored["Score"][0]["value_number"] == 42.0
            assert stored["Count"][0]["value_number"] == 50.0
            assert stored["Enrolled"][0]["value_date"] == "2024-02-29"
            assert stored["Active"][0]["value_bool"] == 1
            assert stored["Region"][0]["option_id"] is not None
            assert len(stored["Tags"]) == 2
            assert all(row["option_id"] for row in stored["Tags"])
        finally:
            p.close()

        # Invalid values and request shapes are rejected with 400/404.
        r = post_value("score", "abc")
        assert r.status_code == 400 and "abc" in r.json()["error"]
        r = post_value("count", "1.5")
        assert r.status_code == 400
        assert "invalid integer" in r.json()["error"]
        r = post_value("active", "maybe")
        assert r.status_code == 400 and "invalid boolean" in r.json()["error"]
        r = post_value("region", "Atlantis")
        assert r.status_code == 400
        assert "invalid option value" in r.json()["error"]
        assert "allowed" in r.json()["error"]
        r = post_value("tags", "Z")
        assert r.status_code == 400 and "invalid option value" in r.json()["error"]
        missing_value = client.post("/api/v1/attribute-values", json={
            "attribute_id": attrs["note"]["id"], "item_id": cid})
        assert missing_value.status_code == 400
        assert "value is required" in missing_value.json()["error"]
        unknown = client.post("/api/v1/attribute-values", json={
            "attribute_id": attrs["note"]["id"], "item_id": cid,
            "value": "x", "bogus": 1})
        assert unknown.status_code == 400
        for ordinal in (-1, True):
            bad_ord = client.post("/api/v1/attribute-values", json={
                "attribute_id": attrs["tags"]["id"], "item_id": cid,
                "value": "A", "ordinal": ordinal})
            assert bad_ord.status_code == 400
            assert "ordinal" in bad_ord.json()["error"]
        assert client.post("/api/v1/attribute-values", json={
            "attribute_id": "no-such-attr", "item_id": cid,
            "value": 1}).status_code == 404
        assert client.post("/api/v1/attribute-values", json={
            "attribute_id": attrs["note"]["id"], "item_id": "no-such-case",
            "value": "x"}).status_code == 404

        # String boolean coercion remains strict but accepts true/false forms.
        r = post_value("active", "false")
        assert r.status_code == 200 and r.json()["value"]["value_bool"] == 0
        r = post_value("active", "TRUE")
        assert r.status_code == 200 and r.json()["value"]["value_bool"] == 1

        # Clearing removes the stored row; undo/redo round-trips it.
        cleared = client.post("/api/v1/attribute-values", json={
            "attribute_id": attrs["note"]["id"], "item_id": cid,
            "value": None})
        assert cleared.status_code == 200
        assert cleared.json()["cleared"]["cleared"] == 1
        values = _case_values(client.get("/api/v1/cases").json(), cid)
        assert "Note" not in values
        assert client.post("/api/v1/undo").json()["undone"] is True
        values = _case_values(client.get("/api/v1/cases").json(), cid)
        assert values["Note"][0]["value_text"] == "Field note"
        assert client.post("/api/v1/redo").json()["redone"] is True
        values = _case_values(client.get("/api/v1/cases").json(), cid)
        assert "Note" not in values

    p = _open_ro(path)
    try:
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_http_date_attribute_rejects_invalid_iso_values(tmp_path):
    """GAP-CASE-07 R1 + section 3.3: date values must be strict ISO dates."""
    path = tmp_path / "date-validation.qlx"
    p = Project.create(path, "Date Validation")
    try:
        cls = cases.create_classification(p, "People")
        born = cases.create_attribute(p, cls["id"], "Born", data_type="date")
        ken = cases.create_case(p, "Ken")
    finally:
        p.close()

    invalid = ["31/12/2024", "2024-02-30", "not-a-date"]
    http_problems = []
    with _client(path) as client:
        r = client.post("/api/v1/attribute-values", json={
            "attribute_id": born["id"], "item_id": ken["id"],
            "value": "2024-02-29", "expected_privacy_revision": 0})
        assert r.status_code == 200, r.text
        assert r.json()["value"]["value_date"] == "2024-02-29"
        for value in invalid:
            r = client.post("/api/v1/attribute-values", json={
                "attribute_id": born["id"], "item_id": ken["id"],
                "value": value})
            if r.status_code != 400:
                http_problems.append(
                    (value, r.status_code, r.json().get("value", {})))
            elif "date" not in r.json().get("error", "").lower():
                http_problems.append(
                    (value, r.status_code, r.json().get("error")))

    p = _open(path)
    try:
        service_problems = []
        for value in invalid:
            try:
                cases.set_value(p, born["id"], ken["id"], value)
            except ValueError:
                continue
            service_problems.append(value)
        if service_problems:
            p.conn.rollback()
    finally:
        p.close()

    assert not http_problems and not service_problems, (
        "invalid date values must be rejected with a 400 validation error; "
        f"HTTP problems={http_problems}, service accepted={service_problems}")


def test_http_required_body_fields_return_400_validation(tmp_path):
    """GAP-CASE-06/07 + section 3.3: missing required fields are 400 errors."""
    path = tmp_path / "required-fields.qlx"
    p = Project.create(path, "Required Fields")
    try:
        cls = cases.create_classification(p, "Participants")
        attr = cases.create_attribute(p, cls["id"], "Role", data_type="text")
        src = sources.add_text(p, "Interview", "alpha beta")
        case = cases.create_case(p, "Ken")
    finally:
        p.close()

    with _client(path) as client:
        # Explicitly empty/invalid values already produce 400 validation errors.
        assert client.post("/api/v1/cases", json={"name": "  "}).status_code \
            == 400
        assert client.post("/api/v1/cases", json={
            "name": "Bad/Name"}).status_code == 400
        assert client.post("/api/v1/cases", json={
            "name": "X", "bogus": 1}).status_code == 400
        assert client.post("/api/v1/classifications", json={
            "name": ""}).status_code == 400
        assert client.post("/api/v1/classifications", json={
            "name": "BadType",
            "attributes": [{"name": "N", "data_type": "bogus"}]
        }).status_code == 400
        snapshot = client.get("/api/v1/cases").json()
        assert all(c["item"]["name"] != "BadType"
                   for c in snapshot["classifications"])
        assert client.post("/api/v1/attribute-values", json={
            "attribute_id": attr["id"], "item_id": case["id"]}).status_code \
            == 400
        assert client.post("/api/v1/cases/from-sources", json={}).status_code \
            == 400

        # Missing required "name"/field must not surface as 404 "not found".
        problems = []
        for label, response in (
            ("POST /api/v1/cases {}", client.post("/api/v1/cases", json={})),
            ("POST /api/v1/classifications {}",
             client.post("/api/v1/classifications", json={})),
            ("POST /api/v1/classifications attribute missing name",
             client.post("/api/v1/classifications", json={
                 "name": "NoAttrName",
                 "attributes": [{"data_type": "text"}]})),
        ):
            if response.status_code != 400 or \
                    "name" not in response.text.lower():
                problems.append((label, response.status_code, response.text))
        assert not problems, (
            "missing required fields must return a 400 validation error "
            f"mentioning the field, got: {problems}")

    # The failed multi-step classification create must not leave partial rows.
    p = _open_ro(path)
    try:
        assert p.query_one(
            "SELECT id FROM items WHERE name = 'NoAttrName'") is None
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_cli_attributes_every_type_typed_storage_and_errors(tmp_path):
    """GAP-CASE-07/08/13: CLI set/validate/clear every attribute type."""
    path = tmp_path / "typed-cli.qlx"
    p = Project.create(path, "Typed CLI")
    cls = cases.create_classification(p, "Participant")
    p.close()

    def add_attr(name, type_, *options):
        args = ["classification", "attr-add", "Participant", name,
                "--type", type_, "--json"]
        for opt in options:
            args += ["--option", opt]
        return _ok(_invoke(path, *args))

    note = add_attr("Note", "text")
    age = add_attr("Age", "integer")
    score = add_attr("Score", "number")
    born = add_attr("Born", "date")
    active = add_attr("Active", "boolean")
    region = add_attr("Region", "single_select", "North", "South")
    tags = add_attr("Tags", "multi_select", "A", "B", "C")
    assert age["data_type"] == "integer"
    assert [o["label"] for o in region["options"]] == ["North", "South"]

    bad_type = _fail(_invoke(path, "classification", "attr-add",
                             "Participant", "Weird", "--type", "bogus",
                             "--json"))
    assert "unknown attribute type" in bad_type["error"]
    bad_opts = _fail(_invoke(path, "classification", "attr-add",
                             "Participant", "BadOpts", "--type", "text",
                             "--option", "X", "--json"))
    assert "options are only allowed" in bad_opts["error"]

    created = _ok(_invoke(
        path, "case", "create", "Ken", "--classification", "Participant",
        "--alias", "K", "--description", "Kenny",
        "--set", "Note=Ken Nakamura", "--set", "Age=50",
        "--set", "Score=9.5", "--set", "Born=2024-02-29",
        "--set", "Active=true", "--set", "Region=North",
        "--set", "Tags=A|B", "--json"))
    ken_id = created["id"]
    assert created["alias"] == "K"
    values = {}
    for v in created["values"]:
        values.setdefault(v["attribute"], []).append(v["value"])
    assert values["Note"] == ["Ken Nakamura"]
    assert float(values["Age"][0]) == 50.0
    assert float(values["Score"][0]) == 9.5
    assert values["Born"] == ["2024-02-29"]
    assert values["Active"] == ["true"]
    assert values["Region"] == ["North"]
    assert sorted(values["Tags"]) == ["A", "B"]

    # Typed values are stored in their typed columns and option references.
    p = _open_ro(path)
    try:
        stored = _attr_values(p, ken_id)
        assert stored["Note"][0]["value_text"] == "Ken Nakamura"
        assert stored["Age"][0]["value_number"] == 50.0
        assert stored["Score"][0]["value_number"] == 9.5
        assert stored["Born"][0]["value_date"] == "2024-02-29"
        assert stored["Active"][0]["value_bool"] == 1
        assert stored["Region"][0]["option_id"] is not None
        assert len(stored["Tags"]) == 2
    finally:
        p.close()

    # Invalid values fail with invalid_value envelopes and no state change.
    invalid_cases = [
        ("Age", "abc", "integer"),
        ("Age", "1.5", "integer"),
        ("Score", "not-a-number", "number"),
        ("Born", "31/12/2024", "date"),
        ("Active", "maybe", "boolean"),
        ("Region", "West", "allowed"),
    ]
    for attr_name, raw, needle in invalid_cases:
        err = _fail(_invoke(path, "case", "set", "Ken", attr_name, raw,
                            "--json"))
        assert err["error_code"] == "invalid_value", (attr_name, err)
        assert needle in err["error"].lower(), (attr_name, err)
    bad_multi = _fail(_invoke(path, "case", "set", "Ken", "Tags", "A|Nope",
                              "--json"))
    assert bad_multi["error_code"] == "invalid_value"
    assert "allowed" in bad_multi["error"]
    after_bad = _ok(_invoke(path, "case", "show", "Ken", "--json"))
    after_values = {}
    for v in after_bad["values"]:
        after_values.setdefault(v["attribute"], []).append(v["value"])
    assert after_values["Region"] == ["North"]
    assert sorted(after_values["Tags"]) == ["A", "B"]
    assert float(after_values["Age"][0]) == 50.0

    # Required/structural errors: missing VALUE, malformed --set, bad --add.
    missing_value = _fail(_invoke(path, "case", "set", "Ken", "Region",
                                  "--json"))
    assert "VALUE is required" in missing_value["error"]
    bad_add = _fail(_invoke(path, "case", "set", "Ken", "Region", "South",
                            "--add", "--json"))
    assert "multi_select" in bad_add["error"]
    malformed = _fail(_invoke(path, "case", "create", "Bad1",
                              "--set", "novalue", "--json"))
    assert "--set must be ATTR=VALUE" in malformed["error"]
    bad_option = _fail(_invoke(path, "case", "create", "Bad2",
                               "--classification", "Participant",
                               "--set", "Region=Atlantis", "--json"))
    assert bad_option["error_code"] == "invalid_value"
    bad_class = _fail(_invoke(path, "case", "create", "Bad3",
                              "--classification", "NoSuchClass", "--json"))
    assert "classification" in bad_class["error"].lower()
    for missing_name in ("Bad1", "Bad2", "Bad3"):
        assert _invoke(path, "case", "show", missing_name,
                       "--json").exit_code == 1
    assert _ok(_invoke(path, "case", "list", "--json"))["total"] == 1

    # Valid replacements, multi-select append and clear + undo.
    replaced = _ok(_invoke(path, "case", "set", "Ken", "Region", "South",
                           "--json"))
    assert replaced["value"] == ["South"]
    appended = _ok(_invoke(path, "case", "set", "Ken", "Tags", "C",
                           "--add", "--json"))
    assert appended["value"] == ["C"]
    show = _ok(_invoke(path, "case", "show", "Ken", "--json"))
    by_name = {}
    for v in show["values"]:
        by_name.setdefault(v["attribute"], []).append(v["value"])
    assert by_name["Region"] == ["South"]
    assert by_name["Tags"] == ["A", "B", "C"]
    assert _ok(_invoke(path, "case", "list", "--attribute", "Region=South",
                       "--json"))["total"] == 1
    cleared = _ok(_invoke(path, "case", "set", "Ken", "Region",
                          "--clear", "--json"))
    assert cleared["cleared"] == 1
    assert _ok(_invoke(path, "case", "list", "--attribute", "Region=South",
                       "--json"))["total"] == 0
    _ok(_invoke(path, "undo"))
    restored = _ok(_invoke(path, "case", "show", "Ken", "--json"))
    restored_by = {}
    for v in restored["values"]:
        restored_by.setdefault(v["attribute"], []).append(v["value"])
    assert restored_by["Region"] == ["South"]
    assert restored_by["Tags"] == ["A", "B", "C"]

    p = _open_ro(path)
    try:
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_cli_attribute_option_lifecycle_policies_and_undo(tmp_path):
    """GAP-CASE-07 R2/R3: add/retire/reject/clear/delete option policies."""
    path = tmp_path / "options.qlx"
    p = Project.create(path, "Options")
    try:
        cls = cases.create_classification(p, "P")
        tags = cases.create_attribute(p, cls["id"], "Tags",
                                      data_type="multi_select")
        for opt in ("A", "B", "C"):
            cases.add_attribute_option(p, tags["id"], opt)
        region = cases.create_attribute(p, cls["id"], "Region",
                                        data_type="single_select")
        for opt in ("North", "South"):
            cases.add_attribute_option(p, region["id"], opt)
        cases.create_attribute(p, cls["id"], "Note", data_type="text")
        ken = cases.create_case(p, "Ken")
        ann = cases.create_case(p, "Ann")
        for case_id in (ken["id"], ann["id"]):
            cases.set_value(p, tags["id"], case_id, "A", ordinal=0)
            cases.set_value(p, tags["id"], case_id, "B", ordinal=1)
        cases.set_value(p, region["id"], ken["id"], "North")
    finally:
        p.close()

    # Add option: duplicate conflicts; non-select rejected; sentinel accepted.
    dup = _fail(_invoke(path, "classification", "attr-option-add", "P",
                        "Tags", "A", "--json"))
    assert dup["error_code"] == "conflict"
    assert "already exists" in dup["error"]
    non_select = _fail(_invoke(path, "classification", "attr-option-add",
                               "P", "Note", "X", "--json"))
    assert "options are only allowed" in non_select["error"]
    added = _ok(_invoke(path, "classification", "attr-option-add", "P",
                        "Tags", "D", "--kind", "unassigned", "--json"))
    assert added["label"] == "D" and added["option_kind"] == "unassigned"

    # Reject policy refuses in-use option and preserves values.
    reject = _fail(_invoke(path, "classification", "attr-option-remove", "P",
                           "Tags", "A", "--on-in-use", "reject", "--json"))
    assert reject["error_code"] == "conflict"
    assert "in use" in reject["error"]

    # Retire policy keeps stored values but blocks new assignments.
    retired = _ok(_invoke(path, "classification", "attr-option-remove", "P",
                          "Tags", "A", "--on-in-use", "retire", "--json"))
    assert retired["outcome"] == "retired" and retired["in_use"] == 2
    show_p = _ok(_invoke(path, "classification", "show", "P", "--json"))
    tags_attr = next(a for a in show_p["attributes"] if a["name"] == "Tags")
    by_label = {o["label"]: o for o in tags_attr["options"]}
    assert by_label["A"]["active"] == 0
    assert by_label["D"]["active"] == 1
    assert by_label["D"]["option_kind"] == "unassigned"
    bad_assign = _fail(_invoke(path, "case", "create", "New",
                               "--classification", "P",
                               "--set", "Tags=A", "--json"))
    assert bad_assign["error_code"] == "invalid_value"
    assert "retired" in bad_assign["error"]
    assert _invoke(path, "case", "show", "New", "--json").exit_code == 1

    # Removing an unused option deletes it; clear policy removes option+values.
    deleted = _ok(_invoke(path, "classification", "attr-option-remove", "P",
                          "Tags", "C", "--json"))
    assert deleted["outcome"] == "deleted" and deleted["in_use"] == 0
    cleared = _ok(_invoke(path, "classification", "attr-option-remove", "P",
                          "Tags", "B", "--on-in-use", "clear", "--json"))
    assert cleared["outcome"] == "cleared" and cleared["in_use"] == 2
    for case_name in ("Ken", "Ann"):
        case_show = _ok(_invoke(path, "case", "show", case_name, "--json"))
        labels = [v["value"] for v in case_show["values"]
                  if v["attribute"] == "Tags"]
        assert labels == ["A"]
    show_p = _ok(_invoke(path, "classification", "show", "P", "--json"))
    tags_attr = next(a for a in show_p["attributes"] if a["name"] == "Tags")
    assert [o["label"] for o in tags_attr["options"]] == ["A", "D"]

    # One undo restores the cleared option and both stored values.
    _ok(_invoke(path, "undo"))
    show_p = _ok(_invoke(path, "classification", "show", "P", "--json"))
    tags_attr = next(a for a in show_p["attributes"] if a["name"] == "Tags")
    by_label = {o["label"]: o for o in tags_attr["options"]}
    assert set(by_label) == {"A", "B", "D"}
    assert by_label["B"]["active"] == 1
    for case_name in ("Ken", "Ann"):
        case_show = _ok(_invoke(path, "case", "show", case_name, "--json"))
        labels = [v["value"] for v in case_show["values"]
                  if v["attribute"] == "Tags"]
        assert sorted(labels) == ["A", "B"]

    # Unknown option is a clean not_found; attribute delete previews and undoes.
    unknown = _fail(_invoke(path, "classification", "attr-option-remove", "P",
                            "Tags", "NoSuch", "--json"))
    assert unknown["error_code"] == "not_found"
    dry = _ok(_invoke(path, "classification", "attr-delete", "P", "Tags",
                      "--dry-run", "--json"))
    assert dry["dry_run"] is True and dry["can_delete"] is True
    assert dry["counts"] == {"values": 4, "options": 3}
    no_yes = _fail(_invoke(path, "classification", "attr-delete", "P", "Tags",
                           "--json"))
    assert no_yes["requires_yes"] is True
    deleted_attr = _ok(_invoke(path, "classification", "attr-delete", "P",
                               "Tags", "--yes", "--json"))
    assert deleted_attr["deleted"] is True
    assert deleted_attr["values"] == 4 and deleted_attr["options"] == 3
    show_p = _ok(_invoke(path, "classification", "show", "P", "--json"))
    assert all(a["name"] != "Tags" for a in show_p["attributes"])
    assert all(v["attribute"] != "Tags"
               for v in _ok(_invoke(path, "case", "show", "Ken",
                                    "--json"))["values"])
    _ok(_invoke(path, "undo"))
    show_p = _ok(_invoke(path, "classification", "show", "P", "--json"))
    tags_attr = next(a for a in show_p["attributes"] if a["name"] == "Tags")
    assert set(o["label"] for o in tags_attr["options"]) == {"A", "B", "D"}
    ki = _ok(_invoke(path, "case", "show", "Ken", "--json"))
    assert sorted(v["value"] for v in ki["values"]
                  if v["attribute"] == "Tags") == ["A", "B"]

    p = _open_ro(path)
    try:
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_cli_classification_crud_lifecycle_and_json_envelopes(tmp_path):
    """GAP-CASE-06/07/13: classification create/list/show/update/delete."""
    path = tmp_path / "classification-crud.qlx"
    Project.create(path, "Classification CRUD").close()

    part = _ok(_invoke(path, "classification", "create", "Participants",
                       "--description", "Baseline", "--json"))
    assert part["kind"] == "case" and part["description"] == "Baseline"
    docs = _ok(_invoke(path, "classification", "create", "Documents",
                       "--kind", "file", "--json"))
    assert docs["kind"] == "file"
    bad_kind = _fail(_invoke(path, "classification", "create", "Bad",
                             "--kind", "bogus", "--json"))
    assert bad_kind["error_code"] == "invalid_value"
    assert "kind must be" in bad_kind["error"]

    listed = _ok(_invoke(path, "classification", "list", "--json"))
    assert listed["total"] == 2
    assert {c["name"] for c in listed["classifications"]} == {
        "Participants", "Documents"}

    checked = _ok(_invoke(path, "classification", "show", "Participants",
                          "--json"))
    assert checked["id"] == part["id"]
    assert checked["attributes"] == [] and checked["members"] == []
    assert checked["attribute_count"] == 0 and checked["member_count"] == 0

    region = _ok(_invoke(path, "classification", "attr-add", "Participants",
                         "Region", "--type", "single_select",
                         "--description", "Geographic zone",
                         "--option", "North", "--option", "South",
                         "--json"))
    assert region["description"] == "Geographic zone"
    assert [o["label"] for o in region["options"]] == ["North", "South"]
    age = _ok(_invoke(path, "classification", "attr-add", "Participants",
                      "Age", "--type", "integer", "--json"))
    assert age["data_type"] == "integer"

    created = _ok(_invoke(path, "case", "create", "Ken",
                          "--classification", "Participants",
                          "--set", "Region=North", "--set", "Age=42",
                          "--json"))
    ken_id = created["id"]

    checked = _ok(_invoke(path, "classification", "show", "Participants",
                          "--json"))
    assert checked["attribute_count"] == 2 and checked["member_count"] == 1
    assert [m["name"] for m in checked["members"]] == ["Ken"]
    attrs = {a["name"]: a for a in checked["attributes"]}
    assert attrs["Region"]["data_type"] == "single_select"
    assert [o["label"] for o in attrs["Region"]["options"]] == [
        "North", "South"]

    # Attribute rename is reflected on the existing case value.
    renamed = _ok(_invoke(path, "classification", "attr-set", "Participants",
                          "Region", "--name", "Zone",
                          "--description", "Renamed zone", "--json"))
    assert renamed["name"] == "Zone"
    assert renamed["description"] == "Renamed zone"
    case_show = _ok(_invoke(path, "case", "show", "Ken", "--json"))
    by_attr = {v["attribute"]: v["value"] for v in case_show["values"]}
    assert by_attr["Zone"] == "North"
    assert float(by_attr["Age"]) == 42.0

    # Classification update: rename + description.
    updated = _ok(_invoke(path, "classification", "update", "Participants",
                          "--name", "Study Participants",
                          "--description", "Updated description", "--json"))
    assert updated["name"] == "Study Participants"
    assert updated["description"] == "Updated description"
    assert _invoke(path, "classification", "show", "Participants",
                   "--json").exit_code == 1
    no_fields = _fail(_invoke(path, "classification", "update",
                              "Study Participants", "--json"))
    assert "at least one" in no_fields["error"]

    # Delete: dry-run preview, --yes confirmation contract, undo restores.
    dry = _ok(_invoke(path, "classification", "delete", "Study Participants",
                      "--dry-run", "--json"))
    assert dry["dry_run"] is True and dry["can_delete"] is True
    assert dry["counts"] == {"attributes": 2, "values": 2, "memberships": 1}
    no_yes = _fail(_invoke(path, "classification", "delete",
                           "Study Participants", "--json"))
    assert no_yes["requires_yes"] is True
    assert no_yes["error_type"] == "confirmation_required"
    assert _invoke(path, "classification", "show", "Study Participants",
                   "--json").exit_code == 0

    gone = _ok(_invoke(path, "classification", "delete", "Study Participants",
                       "--yes", "--json"))
    assert gone["deleted"] is True
    assert gone["counts"] == {"attributes": 2, "values": 2, "memberships": 1}
    assert _ok(_invoke(path, "classification", "list",
                       "--json"))["total"] == 1
    assert _invoke(path, "classification", "show", "Study Participants",
                   "--json").exit_code == 1

    _ok(_invoke(path, "undo"))
    restored = _ok(_invoke(path, "classification", "show",
                           "Study Participants", "--json"))
    assert restored["attribute_count"] == 2
    assert {a["name"] for a in restored["attributes"]} == {"Zone", "Age"}
    zone_attr = next(a for a in restored["attributes"]
                     if a["name"] == "Zone")
    assert [o["label"] for o in zone_attr["options"]] == ["North", "South"]
    restored_case = _ok(_invoke(path, "case", "show", "Ken", "--json"))
    restored_vals = {v["attribute"]: v["value"]
                     for v in restored_case["values"]}
    assert restored_vals["Zone"] == "North"
    assert float(restored_vals["Age"]) == 42.0

    missing_show = _fail(_invoke(path, "classification", "show", "NoSuch",
                                 "--json"))
    assert missing_show["error_code"] == "not_found"
    missing_delete = _fail(_invoke(path, "classification", "delete", "NoSuch",
                                   "--yes", "--json"))
    assert missing_delete["error_code"] == "not_found"

    p = _open_ro(path)
    try:
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


# ---------------------------------------------------------------------------
# Classification sheet export: formats, masked, consented
# ---------------------------------------------------------------------------


def test_sheet_export_http_formats_option_labels_and_errors(tmp_path):
    """GAP-CASE-09: CSV/TSV/XLSX export with option labels and typed cells."""
    path = tmp_path / "export-formats.qlx"
    p = Project.create(path, "Export Formats")
    try:
        cls = cases.create_classification(p, "Participants", kind="case")
        region = cases.create_attribute(p, cls["id"], "Region",
                                        data_type="single_select")
        cases.add_attribute_option(p, region["id"], "North", value_key="N")
        cases.add_attribute_option(p, region["id"], "South", value_key="S")
        tags = cases.create_attribute(p, cls["id"], "Tags",
                                      data_type="multi_select")
        for opt in ("Youth", "Elder"):
            cases.add_attribute_option(p, tags["id"], opt)
        age = cases.create_attribute(p, cls["id"], "Age",
                                     data_type="number")
        enrolled = cases.create_attribute(p, cls["id"], "Enrolled",
                                          data_type="date")
        active = cases.create_attribute(p, cls["id"], "Active",
                                        data_type="boolean")
        ken = cases.create_case(p, "Ken Nakamura", alias="Ken")
        cases.set_value(p, region["id"], ken["id"], "N")
        cases.set_value(p, tags["id"], ken["id"], "Youth", ordinal=0)
        cases.set_value(p, tags["id"], ken["id"], "Elder", ordinal=1)
        cases.set_value(p, age["id"], ken["id"], 42)
        cases.set_value(p, enrolled["id"], ken["id"], "2024-01-31")
        cases.set_value(p, active["id"], ken["id"], True)
    finally:
        p.close()

    with _client(path) as client:
        base = f"/api/v1/classifications/{cls['id']}/sheet"
        r = client.get(f"{base}?format=csv")
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("text/csv")
        assert 'filename="Participants-sheet.csv"' in \
            r.headers["content-disposition"]
        assert r.content[:3] == b"\xef\xbb\xbf"
        rows = _csv_rows(r.content)
        assert rows[0] == ["item_id", "name", "alias", "Region", "Tags",
                           "Age", "Enrolled", "Active"]
        assert len(rows) == 2
        assert rows[1] == [ken["id"], "Ken Nakamura", "Ken", "North",
                           "Youth; Elder", "42", "2024-01-31", "true"]

        r = client.get(f"{base}?format=tsv")
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith(
            "text/tab-separated-values")
        assert 'filename="Participants-sheet.tsv"' in \
            r.headers["content-disposition"]
        assert r.content[:3] == b"\xef\xbb\xbf"
        lines = r.content.decode("utf-8-sig").splitlines()
        assert lines[0].split("\t") == rows[0]
        assert lines[1].split("\t") == rows[1]

        r = client.get(f"{base}?format=xlsx")
        assert r.status_code == 200, r.text
        assert r.content[:2] == b"PK"
        assert 'filename="Participants-sheet.xlsx"' in \
            r.headers["content-disposition"]
        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            names = zf.namelist()
            assert "xl/worksheets/sheet1.xml" in names
            xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        for text in ("Ken Nakamura", "North", "Youth; Elder",
                     "2024-01-31", "true"):
            assert text in xml
        assert "42" in xml

        r = client.get(f"{base}?format=bogus")
        assert r.status_code == 400 and "format must be one of" in r.text
        r = client.get(f"{base}?format=csv&redaction=bogus")
        assert r.status_code == 400 and "redaction must be" in r.text
        r = client.get("/api/v1/classifications/missing/sheet")
        assert r.status_code == 404


def test_sheet_export_http_masked_headers_filenames_and_values(tmp_path):
    """GAP-CASE-05/09: masked export hides identities, headers, filenames."""
    path = tmp_path / "masked-sheet.qlx"
    p = Project.create(path, "Masked Sheet")
    try:
        cls = cases.create_classification(p, "Jane Doe Clinic", kind="case")
        site = cases.create_attribute(p, cls["id"], "Site",
                                      data_type="single_select")
        cases.add_attribute_option(p, site["id"], "North", value_key="N")
        cases.add_attribute_option(p, site["id"], "Jane Doe")
        age = cases.create_attribute(p, cls["id"], "Age", data_type="number")
        contact = cases.create_attribute(
            p, cls["id"], "Contact helen@example.org", data_type="text")
        jane = cases.create_case(p, "Jane Doe", alias="JD")
        cases.set_value(p, site["id"], jane["id"], "N")
        cases.set_value(p, age["id"], jane["id"], 42)
        cases.set_value(p, contact["id"], jane["id"],
                        "Met Jane Doe; email helen@example.org")
        ann = cases.create_case(p, "Ann Other")
        cases.set_value(p, site["id"], ann["id"], "Jane Doe")
    finally:
        p.close()

    with _client(path) as client:
        base = f"/api/v1/classifications/{cls['id']}/sheet"
        plain = client.get(f"{base}?format=csv&redaction=none")
        assert plain.status_code == 200, plain.text
        plain_text = plain.content.decode("utf-8-sig")
        assert "Jane Doe" in plain_text and "JD" in plain_text
        assert ",Jane Doe," in plain_text  # option label exported verbatim
        assert "Contact helen@example.org" in plain_text
        assert 'filename="Jane_Doe_Clinic-sheet.csv"' in \
            plain.headers["content-disposition"]

        masked = client.get(f"{base}?format=csv&redaction=masked")
        assert masked.status_code == 200, masked.text
        disposition = masked.headers["content-disposition"]
        assert "Jane_Doe" not in disposition and "Jane Doe" not in disposition
        assert "-sheet-masked.csv" in disposition
        text = masked.content.decode("utf-8-sig")
        assert "Jane Doe" not in text and "JD" not in text
        assert "Ann Other" not in text
        assert "helen@example.org" not in text
        assert "[email]" in text
        rows = _csv_rows(masked.content)
        assert rows[0][0:3] == ["item_id", "name", "alias"]
        assert rows[0][3] == "Site"
        assert rows[0][4] == "Age"
        assert rows[0][5] == "Contact [email]"
        assert rows[0][6] == "__qualix_redaction"
        assert len(rows) == 3
        by_id = {row[0]: row for row in rows[1:]}
        assert set(by_id) == {jane["id"], ann["id"]}
        # Option labels survive masking; identifying option text is masked.
        assert by_id[jane["id"]][1] != ""  # neutral pseudonym token
        assert by_id[jane["id"]][2] == ""   # alias never exported
        assert by_id[jane["id"]][3] == "North"
        assert by_id[jane["id"]][4] == "42"
        assert "[email]" in by_id[jane["id"]][5]
        assert by_id[ann["id"]][2] == ""
        assert by_id[ann["id"]][3] not in ("Jane Doe", "")
        assert by_id[jane["id"]][6] == "masked"

        # A masked export (renamed or not) cannot be re-imported destructively.
        filename = disposition.split('filename="')[1].split('"')[0]
        for upload_name in (filename, "edited.csv"):
            r = client.post(
                f"{base}/preview",
                files={"file": (upload_name, masked.content, "text/csv")},
                data={"create_missing": "false"})
            assert r.status_code == 400, r.text
            assert "cannot be re-imported safely" in r.json()["error"]

    p = _open_ro(path)
    try:
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_sheet_export_http_consented_purpose_filtering(tmp_path):
    """GAP-CASE-05/09: consented export requires active 'sharing' consent."""
    path = tmp_path / "consented-sheet.qlx"
    p = Project.create(path, "Consented Sheet")
    try:
        cls = cases.create_classification(p, "Participants", kind="case")
        role = cases.create_attribute(p, cls["id"], "Role", data_type="text")
        shared_source = sources.add_text(p, "Shared protocol", "protocol text")
        cases_created = {}
        for name, alias in (
            ("Ann Sharing", "AS"), ("Ben Analysis", "BA"),
            ("Cara Expired", "CE"), ("Dan Fallback", "DF"),
            ("Eve Own", "EO"), ("Frank Declined", "FD"),
            ("Grace Sharing", "GS"),
        ):
            case = cases.create_case(p, name, alias=alias)
            cases_created[name] = case
            cases.set_value(p, role["id"], case["id"],
                            "leader" if name.startswith(("Ann", "Grace"))
                            else "member")

        ann = cases_created["Ann Sharing"]
        ben = cases_created["Ben Analysis"]
        cara = cases_created["Cara Expired"]
        dan = cases_created["Dan Fallback"]
        eve = cases_created["Eve Own"]
        frank = cases_created["Frank Declined"]
        grace = cases_created["Grace Sharing"]
        # Dan has no own consent and links to a sharing-consented source.
        # Eve owns an ai_processing-only grant and must NOT inherit the source
        # consent that happens to cover the same source.
        for case in (dan, eve):
            cases.link_sources(p, case["id"], [shared_source["item_id"]],
                               link_kind="whole")

        c_ann = privacy.create_consent(
            p, participant_code="S01", participant_name="Ann Sharing",
            purposes=["sharing"])
        privacy.link_cases(p, c_ann["id"], [ann["id"]])
        c_ben = privacy.create_consent(
            p, participant_code="S02", participant_name="Ben Analysis",
            purposes=["analysis"])
        privacy.link_cases(p, c_ben["id"], [ben["id"]])
        c_cara = privacy.create_consent(
            p, participant_code="S03", participant_name="Cara Expired",
            purposes=["sharing"], expires_at="2000-01-01T00:00:00Z")
        privacy.link_cases(p, c_cara["id"], [cara["id"]])
        c_eve = privacy.create_consent(
            p, participant_code="S05", participant_name="Eve Own",
            purposes=["ai_processing"])
        privacy.link_cases(p, c_eve["id"], [eve["id"]])
        c_frank = privacy.create_consent(
            p, participant_code="S06", participant_name="Frank Declined",
            purposes=["sharing"], status="declined")
        privacy.link_cases(p, c_frank["id"], [frank["id"]])
        c_grace = privacy.create_consent(
            p, participant_code="S07", participant_name="Grace Sharing",
            purposes=["sharing", "quotation"])
        privacy.link_cases(p, c_grace["id"], [grace["id"]])
        privacy.create_consent(
            p, participant_code="SRC1", purposes=["sharing"],
            source_ids=[shared_source["item_id"]])

        # A second classification with no consent records: header only.
        cls2 = cases.create_classification(p, "Unscreened", kind="case")
        no_consent = cases.create_case(p, "No Consent Person")
        cases.assign(p, cls2["id"], no_consent["id"])
    finally:
        p.close()

    with _client(path) as client:
        r = client.get(
            f"/api/v1/classifications/{cls['id']}/sheet"
            "?format=csv&redaction=consented")
        assert r.status_code == 200, r.text
        assert "-sheet-consented.csv" in r.headers["content-disposition"]
        text = r.content.decode("utf-8-sig")
        rows = _csv_rows(r.content)
        assert rows[0][-1] == "__qualix_redaction"
        included = {row[0] for row in rows[1:]}
        assert included == {ann["id"], dan["id"], grace["id"]}
        excluded = {ben["id"], cara["id"], eve["id"], frank["id"]}
        assert not (included & excluded)
        # Names/aliases are pseudonymised; roles and option labels are not.
        for forbidden in ("Ann Sharing", "Ben Analysis", "Cara Expired",
                          "Dan Fallback", "Eve Own", "Frank Declined",
                          "Grace Sharing", "AS", "BA", "CE", "DF", "EO",
                          "FD", "GS"):
            assert forbidden not in text, forbidden
        by_id = {row[0]: row for row in rows[1:]}
        for case in (ann, dan, grace):
            assert by_id[case["id"]][2] == ""  # alias suppressed
            assert by_id[case["id"]][-1] == "consented"
        assert by_id[ann["id"]][3] == "leader"
        assert by_id[grace["id"]][3] == "leader"
        assert by_id[dan["id"]][3] == "member"

        r = client.get(
            f"/api/v1/classifications/{cls2['id']}/sheet"
            "?format=csv&redaction=consented")
        assert r.status_code == 200, r.text
        rows2 = _csv_rows(r.content)
        assert len(rows2) == 1
        assert rows2[0][-1] == "__qualix_redaction"
        assert "No Consent Person" not in r.content.decode("utf-8-sig")

    p = _open_ro(path)
    try:
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


# ---------------------------------------------------------------------------
# Classification sheet import: preview/apply/policies/rollback
# ---------------------------------------------------------------------------


def test_sheet_import_http_preview_apply_create_missing_unknown_and_undo(tmp_path):
    """GAP-CASE-09 R3/R4: preview errors, apply, create missing, undo/redo."""
    path = tmp_path / "import-http.qlx"
    p = Project.create(path, "Import HTTP")
    try:
        cls = cases.create_classification(p, "Participants", kind="case")
        site = cases.create_attribute(p, cls["id"], "Site",
                                      data_type="single_select")
        for opt in ("North", "South"):
            cases.add_attribute_option(p, site["id"], opt)
        age = cases.create_attribute(p, cls["id"], "Age",
                                     data_type="number")
        tags = cases.create_attribute(p, cls["id"], "Tags",
                                      data_type="multi_select")
        for opt in ("A", "B"):
            cases.add_attribute_option(p, tags["id"], opt)
        ken = cases.create_case(p, "Ken Nakamura", alias="Ken")
        cases.set_value(p, site["id"], ken["id"], "North")
        cases.set_value(p, age["id"], ken["id"], 42)
        cases.set_value(p, tags["id"], ken["id"], "A", ordinal=0)
    finally:
        p.close()

    invalid_csv = (
        "name,alias,Site,Age,Tags,Extra\n"
        "Ken Nakamura,Kenny,South,not-a-number,B,ignored\n"
        "Wanda New,W,West,31,,ignored\n"
        ",,,10,,ignored\n"
    ).encode("utf-8")
    valid_csv = (
        "name,alias,Site,Age,Tags,Extra\n"
        "Ken Nakamura,Kenny,South,43,A; B,ignored\n"
        "Wanda New,W,West,31,,ignored\n"
    ).encode("utf-8")
    base = f"/api/v1/classifications/{cls['id']}/sheet"

    def preview(body, **fields):
        data = {"create_missing": "true", "unknown_option": "error"}
        data.update(fields)
        return client.post(f"{base}/preview",
                           files={"file": ("import.csv", body, "text/csv")},
                           data=data)

    def apply(body, **fields):
        data = {"create_missing": "true", "unknown_option": "error",
                "expected_privacy_revision": "0"}
        data.update(fields)
        return client.post(f"{base}/import",
                           files={"file": ("import.csv", body, "text/csv")},
                           data=data)

    with _client(path) as client:
        prev = preview(invalid_csv)
        assert prev.status_code == 200, prev.text
        body = prev.json()
        assert body["ignored_columns"] == ["Extra"]
        errors = " | ".join(e["error"] for e in body["errors"])
        assert "invalid number" in errors
        assert "unknown option: West" in errors
        assert "neither item_id nor name" in errors
        assert body["can_apply"] is False and body["new_options"] == 0

        prev = preview(invalid_csv, unknown_option="create")
        body = prev.json()
        errors = " | ".join(e["error"] for e in body["errors"])
        assert "unknown option" not in errors
        assert "invalid number" in errors
        assert body["can_apply"] is False and body["new_options"] == 1

        prev = preview(valid_csv, create_missing="false",
                       unknown_option="create")
        body = prev.json()
        assert body["can_apply"] is False
        assert any("unknown item: Wanda New" in e["error"]
                   for e in body["errors"])

        # Applying with create_missing=false fails atomically: no Ken update.
        failed = apply(valid_csv, create_missing="false",
                       unknown_option="create")
        assert failed.status_code == 400, failed.text
        assert "unknown item: Wanda New" in failed.json()["error"]
        snapshot = client.get("/api/v1/cases").json()
        assert all(c["item"]["name"] != "Wanda New" for c in snapshot["cases"])
        assert next(
            c for c in snapshot["cases"]
            if c["item"]["name"] == "Ken Nakamura")["item"]["props"][
                "alias"] == "Ken"

        prev = preview(valid_csv, unknown_option="create")
        body = prev.json()
        assert body["can_apply"] is True, body["errors"]
        assert body["rows"] == 2
        assert body["create_items"] == 1 and body["update_items"] == 1
        assert body["new_options"] == 1
        assert body["ignored_columns"] == ["Extra"]

        applied = apply(valid_csv, unknown_option="create")
        assert applied.status_code == 200, applied.text
        result = applied.json()
        assert result["created_items"] == 1
        assert result["updated_items"] == 1
        assert result["created_options"] == 1

        snapshot = client.get("/api/v1/cases").json()
        wanda = next(c for c in snapshot["cases"]
                     if c["item"]["name"] == "Wanda New")
        ken_row = next(c for c in snapshot["cases"]
                       if c["item"]["name"] == "Ken Nakamura")
        assert wanda["item"]["props"]["alias"] == "W"
        assert ken_row["item"]["props"]["alias"] == "Kenny"
        wanda_vals = {}
        for v in wanda["values"]:
            wanda_vals.setdefault(v["attribute_name"], []).append(v)
        assert wanda_vals["Site"][0]["value_text"] == "West"
        assert wanda_vals["Age"][0]["value_number"] == 31.0
        assert "Tags" not in wanda_vals
        ken_vals = {}
        for v in ken_row["values"]:
            ken_vals.setdefault(v["attribute_name"], []).append(v)
        assert ken_vals["Site"][0]["value_text"] == "South"
        assert ken_vals["Age"][0]["value_number"] == 43.0
        assert [v["value_text"] for v in ken_vals["Tags"]] == ["A", "B"]

        p = _open_ro(path)
        try:
            opt = p.query_one(
                "SELECT label, active FROM attribute_options "
                "WHERE attribute_id = ? AND label = 'West'", (site["id"],))
            assert opt is not None and opt["active"] == 1
        finally:
            p.close()

        # One undo reverts the whole import, including the new option/case.
        assert client.post("/api/v1/undo").json()["undone"] is True
        snapshot = client.get("/api/v1/cases").json()
        assert all(c["item"]["name"] != "Wanda New" for c in snapshot["cases"])
        ken_row = next(c for c in snapshot["cases"]
                       if c["item"]["name"] == "Ken Nakamura")
        assert ken_row["item"]["props"]["alias"] == "Ken"
        ken_vals = {}
        for v in ken_row["values"]:
            ken_vals.setdefault(v["attribute_name"], []).append(v)
        assert ken_vals["Site"][0]["value_text"] == "North"
        assert ken_vals["Age"][0]["value_number"] == 42.0
        assert [v["value_text"] for v in ken_vals["Tags"]] == ["A"]
        p = _open_ro(path)
        try:
            assert p.query_one(
                "SELECT id FROM attribute_options WHERE attribute_id = ? "
                "AND label = 'West'", (site["id"],)) is None
        finally:
            p.close()

        # Redo restores the import (case, alias, option and values).
        assert client.post("/api/v1/redo").json()["redone"] is True
        snapshot = client.get("/api/v1/cases").json()
        wanda = next(c for c in snapshot["cases"]
                     if c["item"]["name"] == "Wanda New")
        assert wanda["item"]["props"]["alias"] == "W"

        # Stale privacy generation and malformed revision are rejected.
        stale = apply(valid_csv, unknown_option="create",
                      expected_privacy_revision="99")
        assert stale.status_code == 409, stale.text
        bad_rev = apply(valid_csv, unknown_option="create",
                        expected_privacy_revision="abc")
        assert bad_rev.status_code == 400, bad_rev.text
        assert "expected_privacy_revision" in bad_rev.json()["error"]

    p = _open_ro(path)
    try:
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_sheet_import_http_rollback_xlsx_tsv_and_errors(tmp_path):
    """GAP-CASE-09 R3/R4: roundtrip preview, atomic rollback, error contracts."""
    path = tmp_path / "import-roundtrip.qlx"
    p = Project.create(path, "Import Roundtrip")
    try:
        cls = cases.create_classification(p, "Participants", kind="case")
        region = cases.create_attribute(p, cls["id"], "Region",
                                        data_type="single_select")
        cases.add_attribute_option(p, region["id"], "North")
        age = cases.create_attribute(p, cls["id"], "Age",
                                     data_type="number")
        ken = cases.create_case(p, "Ken")
        cases.set_value(p, region["id"], ken["id"], "North")
        cases.set_value(p, age["id"], ken["id"], 42)
    finally:
        p.close()
    base = f"/api/v1/classifications/{cls['id']}/sheet"

    with _client(path) as client:
        # Malformed uploads and option fields are clean 400 responses.
        r = client.post(f"{base}/preview", json={})
        assert r.status_code == 400 and "multipart" in r.text
        bad_xlsx = client.post(
            f"{base}/preview",
            files={"file": ("bad.xlsx", b"not-a-zip", "application/octet-stream")})
        assert bad_xlsx.status_code == 400
        assert "could not read XLSX" in bad_xlsx.json()["error"]
        bad_xls = client.post(
            f"{base}/preview",
            files={"file": ("old.xls", b"a,b\n", "application/vnd.ms-excel")})
        assert bad_xls.status_code == 400
        assert ".xls is not supported" in bad_xls.json()["error"]
        dup_name = client.post(
            f"{base}/preview",
            files={"file": ("dup.csv", b"name,name\nA,B\n", "text/csv")})
        assert dup_name.status_code == 400
        assert "duplicate name columns" in dup_name.json()["error"]
        no_key = client.post(
            f"{base}/preview",
            files={"file": ("nokey.csv", b"Region\nNorth\n", "text/csv")})
        assert no_key.status_code == 400
        assert "must include an item_id or name" in no_key.json()["error"]
        good_csv = b"name,Region,Age\nKen,North,42\n"
        bad_create = client.post(
            f"{base}/preview",
            files={"file": ("ok.csv", good_csv, "text/csv")},
            data={"create_missing": "maybe"})
        assert bad_create.status_code == 400
        assert "create_missing must be true or false" in \
            bad_create.json()["error"]
        bad_unknown = client.post(
            f"{base}/import",
            files={"file": ("ok.csv", good_csv, "text/csv")},
            data={"unknown_option": "bogus", "expected_privacy_revision": "0"})
        assert bad_unknown.status_code == 400
        assert "unknown_option must be error, create or clear" in \
            bad_unknown.json()["error"]

        # XLSX and TSV exports round-trip through preview with typed columns.
        xlsx = client.get(f"{base}?format=xlsx")
        assert xlsx.status_code == 200
        prev = client.post(
            f"{base}/preview",
            files={"file": ("roundtrip.xlsx", xlsx.content,
                            "application/vnd.openxmlformats-officedocument."
                            "spreadsheetml.sheet")},
            data={"create_missing": "false"})
        assert prev.status_code == 200, prev.text
        assert prev.json()["can_apply"] is True, prev.json()["errors"]
        assert prev.json()["rows"] == 1

        tsv = client.get(f"{base}?format=tsv")
        assert tsv.status_code == 200
        prev = client.post(
            f"{base}/preview",
            files={"file": ("roundtrip.tsv", tsv.content,
                            "text/tab-separated-values")},
            data={"create_missing": "false"})
        assert prev.status_code == 200, prev.text
        assert prev.json()["can_apply"] is True, prev.json()["errors"]
        assert prev.json()["rows"] == 1

        # A mixed valid/invalid sheet fails atomically: no partial case.
        rollback_csv = (
            "name,Region,Age\n"
            "New Valid,North,30\n"
            "Bad Row,North,abc\n"
        ).encode("utf-8")
        prev = client.post(
            f"{base}/preview",
            files={"file": ("rollback.csv", rollback_csv, "text/csv")})
        assert prev.status_code == 200
        assert prev.json()["can_apply"] is False
        assert any("invalid number" in e["error"]
                   for e in prev.json()["errors"])
        failed = client.post(
            f"{base}/import",
            files={"file": ("rollback.csv", rollback_csv, "text/csv")},
            data={"expected_privacy_revision": "0"})
        assert failed.status_code == 400, failed.text
        snapshot = client.get("/api/v1/cases").json()
        assert all(c["item"]["name"] != "New Valid"
                   for c in snapshot["cases"])
        assert sum(1 for c in snapshot["cases"]
                   if c["item"]["name"] == "Ken") == 1

        # Unknown option under the default error policy rolls back too.
        option_csv = b"name,Region\nZed,Atlantis\n"
        prev = client.post(
            f"{base}/preview",
            files={"file": ("opt.csv", option_csv, "text/csv")})
        assert prev.json()["can_apply"] is False
        assert any("unknown option: Atlantis" in e["error"]
                   for e in prev.json()["errors"])
        failed = client.post(
            f"{base}/import",
            files={"file": ("opt.csv", option_csv, "text/csv")},
            data={"expected_privacy_revision": "0"})
        assert failed.status_code == 400
        assert all(c["item"]["name"] != "Zed"
                   for c in client.get("/api/v1/cases").json()["cases"])

        # A name-only row creates the case and its classification membership.
        only_name = b"name\nOnly Name\n"
        prev = client.post(
            f"{base}/preview",
            files={"file": ("only.csv", only_name, "text/csv")})
        assert prev.status_code == 200
        assert prev.json()["can_apply"] is True
        assert prev.json()["create_items"] == 1
        applied = client.post(
            f"{base}/import",
            files={"file": ("only.csv", only_name, "text/csv")},
            data={"expected_privacy_revision": "0"})
        assert applied.status_code == 200, applied.text
        assert applied.json()["created_items"] == 1
        snapshot = client.get("/api/v1/cases").json()
        only = next(c for c in snapshot["cases"]
                    if c["item"]["name"] == "Only Name")
        assert only["values"] == []
        cls_row = next(c for c in snapshot["classifications"]
                       if c["item"]["id"] == cls["id"])
        assert only["item"]["id"] in {m["item_id"] for m in cls_row["members"]}
        assert client.post("/api/v1/undo").json()["undone"] is True
        snapshot = client.get("/api/v1/cases").json()
        assert all(c["item"]["name"] != "Only Name"
                   for c in snapshot["cases"])
        cls_row = next(c for c in snapshot["classifications"]
                       if c["item"]["id"] == cls["id"])
        assert all(m["item_id"] != only["item"]["id"]
                   for m in cls_row["members"])

    p = _open_ro(path)
    try:
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_cli_sheet_import_dry_run_typed_separator_unknown_and_rollback(tmp_path):
    """GAP-CASE-09/13: CLI dry-run, typed columns, separators, policy rollback."""
    path = tmp_path / "import-cli.qlx"
    p = Project.create(path, "Import CLI")
    try:
        cls = cases.create_classification(p, "P")
        region = cases.create_attribute(p, cls["id"], "Region",
                                        data_type="single_select")
        for opt in ("North", "South"):
            cases.add_attribute_option(p, region["id"], opt)
        topics = cases.create_attribute(p, cls["id"], "Topics",
                                        data_type="multi_select")
        for opt in ("X", "Y", "Z"):
            cases.add_attribute_option(p, topics["id"], opt)
        ken = cases.create_case(p, "Ken")
        cases.set_value(p, region["id"], ken["id"], "North")
        cases.set_value(p, topics["id"], ken["id"], "X", ordinal=0)
        cases.set_value(p, topics["id"], ken["id"], "Y", ordinal=1)
    finally:
        p.close()

    typed_tsv = _make_csv(
        tmp_path, "typed.tsv",
        "name\tTopics\tJoined\tActive\tScore\tCount\n"
        "New Person\tX|Z\t2024-02-29\ttrue\t9.5\t7\n")
    types = json.dumps({
        "Joined": "date", "Active": "boolean",
        "Score": "number", "Count": "integer"})

    # Dry run validates typed columns without persisting attributes or cases.
    dry = _ok(_invoke(path, "classification", "sheet-import", "P",
                      str(typed_tsv), "--separator", "|", "--types", types,
                      "--dry-run", "--json"))
    assert dry["dry_run"] is True
    assert dry["preview"]["can_apply"] is True, dry["preview"]["errors"]
    assert dry["preview"]["rows"] == 1
    assert dry["preview"]["create_items"] == 1
    show = _ok(_invoke(path, "classification", "show", "P", "--json"))
    assert [a["name"] for a in show["attributes"]] == ["Region", "Topics"]
    assert _invoke(path, "case", "show", "New Person", "--json").exit_code == 1

    applied = _ok(_invoke(path, "classification", "sheet-import", "P",
                          str(typed_tsv), "--separator", "|",
                          "--types", types, "--json"))
    assert applied["applied"] is True
    assert applied["result"]["created_items"] == 1
    assert applied["result"]["updated_values"] == 6
    show = _ok(_invoke(path, "classification", "show", "P", "--json"))
    attrs = {a["name"]: a for a in show["attributes"]}
    assert attrs["Joined"]["data_type"] == "date"
    assert attrs["Active"]["data_type"] == "boolean"
    assert attrs["Score"]["data_type"] == "number"
    assert attrs["Count"]["data_type"] == "integer"
    person = _ok(_invoke(path, "case", "show", "New Person", "--json"))
    vals = {}
    for v in person["values"]:
        vals.setdefault(v["attribute"], []).append(v["value"])
    assert sorted(vals["Topics"]) == ["X", "Z"]
    assert vals["Joined"] == ["2024-02-29"]
    assert vals["Active"] == ["true"]
    assert float(vals["Score"][0]) == 9.5
    assert float(vals["Count"][0]) == 7.0

    # Invalid typed values block preview and apply atomically (no attribute).
    bad_tsv = _make_csv(
        tmp_path, "bad-typed.tsv",
        "name\tBadBorn\tBadCount\nBad Person\tnot-a-date\t1.5\n")
    bad_types = json.dumps({"BadBorn": "date", "BadCount": "integer"})
    dry_bad = _ok(_invoke(path, "classification", "sheet-import", "P",
                          str(bad_tsv), "--types", bad_types,
                          "--dry-run", "--json"))
    assert dry_bad["preview"]["can_apply"] is False
    err_text = " | ".join(e["error"] for e in dry_bad["preview"]["errors"])
    assert "invalid date" in err_text
    assert "invalid integer" in err_text
    failed = _fail(_invoke(path, "classification", "sheet-import", "P",
                           str(bad_tsv), "--types", bad_types, "--json"))
    assert "validation errors" in failed["error"]
    show = _ok(_invoke(path, "classification", "show", "P", "--json"))
    attr_names = {a["name"] for a in show["attributes"]}
    assert "BadBorn" not in attr_names and "BadCount" not in attr_names
    assert _invoke(path, "case", "show", "Bad Person",
                   "--json").exit_code == 1

    # Reject policy: unknown option is a preview blocker and clean CLI error.
    unknown_csv = _make_csv(
        tmp_path, "unknown.csv", "name,Region\nZed,Atlantis\n")
    dry_unknown = _ok(_invoke(path, "classification", "sheet-import", "P",
                              str(unknown_csv), "--on-unknown-option",
                              "reject", "--dry-run", "--json"))
    assert dry_unknown["preview"]["can_apply"] is False
    assert any("unknown option: Atlantis" in e["error"]
               for e in dry_unknown["preview"]["errors"])
    rejected = _fail(_invoke(path, "classification", "sheet-import", "P",
                             str(unknown_csv), "--on-unknown-option",
                             "reject", "--json"))
    assert "unknown option: Atlantis" in rejected["error"]
    assert _invoke(path, "case", "show", "Zed", "--json").exit_code == 1

    # --no-create-missing rejects unknown member names without creating them.
    ghost_csv = _make_csv(
        tmp_path, "ghost.csv", "name,Region\nGhost,North\n")
    dry_ghost = _ok(_invoke(path, "classification", "sheet-import", "P",
                            str(ghost_csv), "--no-create-missing",
                            "--dry-run", "--json"))
    assert dry_ghost["preview"]["can_apply"] is False
    assert any("unknown item: Ghost" in e["error"]
               for e in dry_ghost["preview"]["errors"])
    _fail(_invoke(path, "classification", "sheet-import", "P",
                  str(ghost_csv), "--no-create-missing", "--json"))
    assert _invoke(path, "case", "show", "Ghost", "--json").exit_code == 1

    # Clear policy removes the multi-select values for an unknown option;
    # one undo restores the option's stored values.
    clear_csv = _make_csv(
        tmp_path, "clear.csv", "name,Topics\nKen,Bogus\n")
    cleared = _ok(_invoke(path, "classification", "sheet-import", "P",
                          str(clear_csv), "--on-unknown-option", "clear",
                          "--json"))
    assert cleared["applied"] is True
    ken_show = _ok(_invoke(path, "case", "show", "Ken", "--json"))
    ken_attrs = {v["attribute"] for v in ken_show["values"]}
    assert "Topics" not in ken_attrs
    assert "Region" in ken_attrs
    _ok(_invoke(path, "undo"))
    ken_show = _ok(_invoke(path, "case", "show", "Ken", "--json"))
    assert sorted(v["value"] for v in ken_show["values"]
                  if v["attribute"] == "Topics") == ["X", "Y"]

    p = _open_ro(path)
    try:
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_cli_sheet_export_edit_reimport_undo_redaction_and_safety(tmp_path):
    """GAP-CASE-09/13: CLI export -> edit -> re-import, redaction, safety."""
    # Project file ends in .csv so overwrite-protection is directly testable.
    path = tmp_path / "study.csv"
    p = Project.create(path, "Sheet Safety")
    try:
        cls = cases.create_classification(p, "Participant", kind="case")
        region = cases.create_attribute(p, cls["id"], "Region",
                                        data_type="single_select")
        for opt in ("North", "South"):
            cases.add_attribute_option(p, region["id"], opt)
        age = cases.create_attribute(p, cls["id"], "Age",
                                     data_type="number")
        ken = cases.create_case(p, "Ken Nakamura", alias="K")
        cases.set_value(p, region["id"], ken["id"], "North")
        cases.set_value(p, age["id"], ken["id"], 50)
    finally:
        p.close()

    out_csv = tmp_path / "participants.csv"
    exported = _ok(_invoke(path, "classification", "sheet-export",
                           "Participant", str(out_csv), "--json"))
    assert exported["format"] == "csv"
    assert exported["redaction"] == "none"
    assert exported["filename"] == "Participant-sheet.csv"
    assert out_csv.is_file()
    text = out_csv.read_text(encoding="utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0] == ["item_id", "name", "alias", "Region", "Age"]
    assert rows[1][1:] == ["Ken Nakamura", "K", "North", "50"]

    # Dry run on the unchanged export previews one update without writing.
    dry = _ok(_invoke(path, "classification", "sheet-import", "Participant",
                      str(out_csv), "--dry-run", "--json"))
    assert dry["dry_run"] is True
    assert dry["preview"]["can_apply"] is True
    assert dry["preview"]["update_items"] == 1

    # Edit the sheet: change Ken's region and add a new participant.
    edited = [rows[0], [rows[1][0], "Ken Nakamura", "K", "South", "50"],
              ["", "Wanda Field", "W", "North", "44"]]
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerows(edited)
    out_csv.write_text(buf.getvalue(), encoding="utf-8-sig")

    applied = _ok(_invoke(path, "classification", "sheet-import",
                          "Participant", str(out_csv), "--json"))
    assert applied["applied"] is True
    assert applied["result"]["created_items"] == 1
    assert applied["result"]["updated_items"] == 1
    wanda = _ok(_invoke(path, "case", "show", "Wanda Field", "--json"))
    assert wanda["alias"] == "W"
    wanda_vals = {v["attribute"]: v["value"] for v in wanda["values"]}
    assert wanda_vals["Region"] == "North"
    assert float(wanda_vals["Age"]) == 44.0
    ken = _ok(_invoke(path, "case", "show", "Ken Nakamura", "--json"))
    ken_vals = {v["attribute"]: v["value"] for v in ken["values"]}
    assert ken_vals["Region"] == "South"
    assert _ok(_invoke(path, "classification", "show", "Participant",
                       "--json"))["member_count"] == 2

    # Undo/redo the import.
    _ok(_invoke(path, "undo"))
    assert _invoke(path, "case", "show", "Wanda Field",
                   "--json").exit_code == 1
    ken = _ok(_invoke(path, "case", "show", "Ken Nakamura", "--json"))
    assert {v["attribute"]: v["value"]
            for v in ken["values"]}["Region"] == "North"
    _ok(_invoke(path, "redo"))
    assert _invoke(path, "case", "show", "Wanda Field",
                   "--json").exit_code == 0

    # Masked and consented CLI exports never leak identity.
    masked_out = tmp_path / "masked.csv"
    masked = _ok(_invoke(path, "classification", "sheet-export",
                         "Participant", str(masked_out),
                         "--redaction", "masked", "--json"))
    assert masked["redaction"] == "masked"
    assert masked["filename"] == "Participant-sheet-masked.csv"
    masked_text = masked_out.read_text(encoding="utf-8-sig")
    assert "Ken Nakamura" not in masked_text
    assert "Wanda Field" not in masked_text
    assert "__qualix_redaction" in masked_text
    assert "North" in masked_text and "South" in masked_text

    consent_out = tmp_path / "consented.csv"
    consented = _ok(_invoke(path, "classification", "sheet-export",
                            "Participant", str(consent_out),
                            "--redaction", "consented", "--json"))
    assert consented["redaction"] == "consented"
    assert consented["filename"] == "Participant-sheet-consented.csv"
    consent_rows = list(csv.reader(
        io.StringIO(consent_out.read_text(encoding="utf-8-sig"))))
    assert len(consent_rows) == 1
    assert consent_rows[0][-1] == "__qualix_redaction"

    # Safety guards: never overwrite the project, extension/format mismatch.
    same = _fail(_invoke(path, "classification", "sheet-export",
                         "Participant", str(path), "--json"))
    assert "refusing" in same["error"]
    p = _open_ro(path)
    try:
        assert p.query_one("SELECT 1 FROM items LIMIT 1") is not None
    finally:
        p.close()
    bad_ext = _fail(_invoke(path, "classification", "sheet-export",
                            "Participant", str(tmp_path / "out.txt"),
                            "--json"))
    assert "must end with" in bad_ext["error"]
    mismatch = _fail(_invoke(path, "classification", "sheet-export",
                             "Participant", str(tmp_path / "out2.csv"),
                             "--format", "xlsx", "--json"))
    assert "does not match" in mismatch["error"]
    bad_red = _fail(_invoke(path, "classification", "sheet-export",
                            "Participant", str(tmp_path / "out3.csv"),
                            "--redaction", "bogus", "--json"))
    assert "redaction must be" in bad_red["error"]
    missing_cls = _fail(_invoke(path, "classification", "sheet-export",
                                "NoSuch", str(tmp_path / "out4.csv"),
                                "--json"))
    assert missing_cls["error_code"] == "not_found"

    p = _open_ro(path)
    try:
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


# ---------------------------------------------------------------------------
# CLI envelopes, exit codes, help
# ---------------------------------------------------------------------------


def test_cli_json_envelopes_exit_codes_and_help(tmp_path):
    """GAP-CASE-13 R2/R3/R4: clean JSON errors, exit codes, grouped help."""
    missing = tmp_path / "missing.qlx"
    res = _invoke(missing, "case", "list", "--json")
    assert res.exit_code == 1
    payload = json.loads(res.output)
    assert payload["error_code"] == "not_found"
    assert "error" in payload and "error_type" in payload
    assert "Traceback" not in res.output

    path = tmp_path / "envelopes.qlx"
    p = Project.create(path, "Envelopes")
    try:
        cls = cases.create_classification(p, "P")
        region = cases.create_attribute(p, cls["id"], "Region",
                                        data_type="single_select")
        for opt in ("A", "B"):
            cases.add_attribute_option(p, region["id"], opt)
        ken = cases.create_case(p, "Ken")
        cases.set_value(p, region["id"], ken["id"], "A")
    finally:
        p.close()

    invalid = _fail(_invoke(path, "case", "set", "Ken", "Region", "Bad",
                            "--json"))
    assert invalid["error_code"] == "invalid_value"
    assert invalid["error_type"] == "ValueError"
    assert "Traceback" not in json.dumps(invalid)
    conflict = _fail(_invoke(path, "classification", "attr-option-add", "P",
                             "Region", "A", "--json"))
    assert conflict["error_code"] == "conflict"
    unknown_case = _fail(_invoke(path, "case", "show", "NoSuch", "--json"))
    assert unknown_case["error_code"] == "not_found"
    bad_filter = _fail(_invoke(path, "case", "list", "--attribute",
                               "novalue", "--json"))
    assert bad_filter["error_code"] == "invalid_value"
    assert "ATTR=VALUE" in bad_filter["error"]
    bad_sort = _fail(_invoke(path, "case", "list", "--sort", "bogus",
                             "--json"))
    assert bad_sort["error_code"] == "invalid_value"
    missing_file = _fail(_invoke(path, "classification", "sheet-import", "P",
                                 str(tmp_path / "nope.csv"), "--json"))
    assert missing_file["error_code"] == "not_found"
    assert "sheet file not found" in missing_file["error"]

    sheet = _make_csv(tmp_path, "sheet.csv", "name,Region\nNew,North\n")
    bad_types = _fail(_invoke(path, "classification", "sheet-import", "P",
                              str(sheet), "--types", "{not json",
                              "--json"))
    assert bad_types["error_code"] == "invalid_value"
    assert "JSON" in bad_types["error"]

    # Typer usage errors exit 2.
    usage = runner.invoke(cli_app, ["case", "code", "Ken"])
    assert usage.exit_code == 2
    usage2 = runner.invoke(cli_app, ["classification", "create"])
    assert usage2.exit_code == 2

    # --json works globally before the subcommand and after it.
    global_json = runner.invoke(
        cli_app, ["--project", str(path), "--json", "case", "list"])
    assert global_json.exit_code == 0, global_json.output
    after_json = _invoke(path, "case", "list", "--json")
    assert after_json.exit_code == 0, after_json.output
    assert json.loads(global_json.output) == json.loads(after_json.output)
    assert json.loads(after_json.output)["total"] == 1

    # Grouped help documents the command families and examples.
    case_help = runner.invoke(cli_app, ["case", "--help"])
    assert case_help.exit_code == 0
    for cmd in ("list", "show", "create", "update", "delete", "link",
                "unlink", "from-sources", "code", "merge", "split",
                "links"):
        assert cmd in case_help.output, cmd
    class_help = runner.invoke(cli_app, ["classification", "--help"])
    assert class_help.exit_code == 0
    for cmd in ("list", "show", "create", "update", "delete", "attr-add",
                "attr-set", "attr-delete", "attr-option-add",
                "attr-option-remove", "sheet-export", "sheet-import"):
        assert cmd in class_help.output, cmd
    for args in (["case", "create", "--help"],
                 ["classification", "attr-add", "--help"]):
        help_res = runner.invoke(cli_app, args)
        assert help_res.exit_code == 0
        assert "Example" in help_res.output

    p = _open_ro(path)
    try:
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()
