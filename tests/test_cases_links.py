"""GAP-CASE-02: first-class case <-> source bindings and legacy backfill."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from qualix.cli import app as cli_app
from qualix.db import Project
from qualix.services import audit, cases, coding, queries, relations, sources
from qualix.web.app import create_app


def _matrix_cell(p, code_id, attr_id, value):
    result = queries.matrix_coding(
        p, [{"kind": "code", "id": code_id}],
        [{"kind": "attribute_value", "attribute_id": attr_id, "value": value}])
    return result["cells"][0][0] if "cells" in result else result


def test_link_whole_span_and_unlink_are_single_undo_commands(tmp_path):
    p = Project.create(tmp_path / "links.qlx", "Links")
    try:
        src = sources.add_text(p, "Interview", "alpha beta gamma")
        case = cases.create_case(p, "P1")
        first = cases.link_sources(p, case["id"], [src["item_id"]])
        assert first["created"] == 1
        row = p.query_one("SELECT * FROM case_source_links")
        assert row["link_kind"] == "whole"
        assert row["start_x"] is None
        listed = cases.list_source_links(p, case["id"])
        assert len(listed["links"]) == 1
        assert listed["links"][0]["source"]["name"] == "Interview"
        # Duplicate link is skipped by default.
        dup = cases.link_sources(p, case["id"], [src["item_id"]])
        assert dup["created"] == 0 and dup["duplicates"] == 1
        # Undo removes the link; Redo restores it.
        audit.undo_last(p)
        assert p.scalar("SELECT COUNT(*) FROM case_source_links") == 0
        audit.redo_last(p)
        assert p.scalar("SELECT COUNT(*) FROM case_source_links") == 1
        # Span links dedupe and validate bounds.
        with pytest.raises(ValueError, match="span exceeds source text bounds"):
            cases.link_sources(p, case["id"], [src["item_id"]],
                               link_kind="span", spans=[{"start_x": 12, "length_x": 5}])
        with pytest.raises(ValueError, match="span length must be positive"):
            cases.link_sources(p, case["id"], [src["item_id"]],
                               link_kind="span", spans=[{"start_x": 0, "length_x": 0}])
        spans = cases.link_sources(
            p, case["id"], [src["item_id"]], link_kind="span",
            spans=[{"start_x": 0, "length_x": 5},
                   {"start_x": 6, "length_x": 4}])
        assert spans["created"] == 2
        assert len(cases.source_links_for(p, src["item_id"])) == 3
        result = cases.unlink_sources(p, case["id"], source_ids=[src["item_id"]])
        assert result["unlinked"] == 3
        assert p.scalar("SELECT COUNT(*) FROM case_source_links") == 0
        audit.undo_last(p)
        assert p.scalar("SELECT COUNT(*) FROM case_source_links") == 3
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_span_link_reanchors_on_forced_edit_and_restricts_matrix(tmp_path):
    p = Project.create(tmp_path / "span-matrix.qlx", "Span Matrix")
    try:
        src = sources.add_text(p, "Interview", "alpha beta gamma")
        case = cases.create_case(p, "P1")
        cls = cases.create_classification(p, "Demographics", kind="case")
        attr = cases.create_attribute(p, cls["id"], "Role", data_type="text")
        cases.set_value(p, attr["id"], case["id"], "Leader")
        code_alpha = coding.create_code(p, "Alpha")
        code_beta = coding.create_code(p, "Beta")
        coding.code_span(p, code_alpha["id"], src["item_id"], 0, 5)
        coding.code_span(p, code_beta["id"], src["item_id"], 6, 4)
        # No link: case attribute counts no code refs.
        assert _matrix_cell(p, code_alpha["id"], attr["id"], "Leader") == 0
        # Explicit span link covers only alpha; beta is outside.
        cases.link_sources(p, case["id"], [src["item_id"]],
                           link_kind="span",
                           spans=[{"start_x": 0, "length_x": 5}])
        assert _matrix_cell(p, code_alpha["id"], attr["id"], "Leader") == 1
        assert _matrix_cell(p, code_beta["id"], attr["id"], "Leader") == 0
        # A legacy relationship does not broaden the explicit span binding.
        relations.create_relationship(p, case["id"], src["item_id"])
        assert _matrix_cell(p, code_beta["id"], attr["id"], "Leader") == 0
        mapped = cases.attachment_map(p, [case["id"]])[case["id"]]
        assert "ignored_legacy_bindings" in mapped["warnings"]
        # Forced text edit with prefix shifts the span link.
        sources.update_text(p, src["item_id"], "XX alpha beta gamma", force=True)
        link = cases.list_source_links(p, case["id"])["links"][0]
        assert link["start_x"] == 3 and link["length_x"] == 5
        assert _matrix_cell(p, code_alpha["id"], attr["id"], "Leader") == 1
        assert _matrix_cell(p, code_beta["id"], attr["id"], "Leader") == 0
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_row_link_restricts_dataset_refs(tmp_path):
    p = Project.create(tmp_path / "rows.qlx", "Rows")
    try:
        src = sources.add_text(p, "Survey", "alpha beta")
        p.execute("UPDATE sources SET metadata = ? WHERE item_id = ?",
                  ('{"row_count": 5}', src["item_id"]))
        p.commit()
        case = cases.create_case(p, "Respondent")
        cls = cases.create_classification(p, "Survey", kind="case")
        attr = cases.create_attribute(p, cls["id"], "Group", data_type="text")
        cases.set_value(p, attr["id"], case["id"], "G1")
        code = coding.create_code(p, "Issue")
        coding.code_span(p, code["id"], src["item_id"], 0, 5, start_y=0)
        coding.code_span(p, code["id"], src["item_id"], 0, 5, start_y=2)
        # Row link covers row 2 only.
        cases.link_sources(p, case["id"], [src["item_id"]],
                           link_kind="row",
                           rows=[{"start_y": 2, "length_y": 1}])
        assert _matrix_cell(p, code["id"], attr["id"], "G1") == 1
        with pytest.raises(ValueError, match="row range exceeds dataset rows"):
            cases.link_sources(p, case["id"], [src["item_id"]],
                               link_kind="row",
                               rows=[{"start_y": 4, "length_y": 2}])
    finally:
        p.close()


def test_create_cases_from_sources_policies_backfill_and_undo(tmp_path):
    p = Project.create(tmp_path / "from-sources.qlx", "From Sources")
    try:
        s1 = sources.add_text(p, "A.txt", "one")
        s2 = sources.add_text(p, "B.txt", "two")
        s3 = sources.add_text(p, "C.txt", "three")
        cls = cases.create_classification(p, "People", kind="case")
        res = cases.create_cases_from_sources(
            p, [s1["item_id"], s2["item_id"]],
            classification_id=cls["id"], naming="source_title")
        assert len(res["created"]) == 2
        assert {x["case"]["name"] for x in res["created"]} == {"A", "B"}
        assert p.scalar("SELECT COUNT(*) FROM case_source_links") == 2
        # Existing source: skip and error policies.
        again = cases.create_cases_from_sources(
            p, [s1["item_id"], s3["item_id"]], existing="skip")
        assert len(again["created"]) == 1 and len(again["skipped"]) == 1
        with pytest.raises(Exception):
            cases.create_cases_from_sources(
                p, [s1["item_id"]], existing="error")
        # Undo the first create group only after undoing the second command.
        audit.undo_last(p)
        assert len(cases.list_source_links(p, res["created"][0]["case"]["id"])["links"]) == 1
        audit.undo_last(p)  # first create_cases_from_sources group
        assert p.scalar("SELECT COUNT(*) FROM case_source_links") == 0
        assert p.scalar("SELECT COUNT(*) FROM items WHERE type = 'case'") == 0

        # Legacy relationship backfill: dry run then real, idempotent.
        legacy_case = cases.create_case(p, "Legacy")
        relations.create_relationship(p, legacy_case["id"], s1["item_id"])
        dry = cases.backfill_legacy_links(p, dry_run=True)
        assert dry["would_create"] == 1
        real = cases.backfill_legacy_links(p)
        assert real["created"] == 1
        assert cases.backfill_legacy_links(p)["created"] == 0
        assert len(cases.list_source_links(p, legacy_case["id"])["links"]) == 1
    finally:
        p.close()


def test_case_links_api_cli_and_validation(tmp_path):
    path = tmp_path / "links-api.qlx"
    p = Project.create(path, "Links API")
    src = sources.add_text(p, "Interview", "alpha beta")
    case = cases.create_case(p, "P1")
    p.close()
    client = TestClient(create_app(path))
    try:
        r = client.post(f"/api/v1/cases/{case['id']}/sources", json={
            "source_ids": [src["item_id"]], "link_kind": "whole"})
        assert r.status_code == 200, r.text
        assert r.json()["created"] == 1
        got = client.get(f"/api/v1/cases/{case['id']}/sources").json()
        assert got["explicit_count"] == 1
        assert got["links"][0]["source"]["name"] == "Interview"

        bad = client.post(f"/api/v1/cases/{case['id']}/sources", json={
            "source_ids": [src["item_id"]], "link_kind": "span",
            "spans": [{"start_x": 100, "length_x": 5}]})
        assert bad.status_code == 400
        assert "span exceeds source text bounds" in bad.json()["error"]
        wrong = client.post(f"/api/v1/cases/{case['id']}/sources", json={
            "source_ids": [case["id"]], "link_kind": "whole"})
        assert wrong.status_code == 400
        missing = client.post("/api/v1/cases/missing/sources", json={
            "source_ids": [src["item_id"]]})
        assert missing.status_code == 404
        unknown = client.post(f"/api/v1/cases/{case['id']}/sources", json={
            "source_ids": [src["item_id"]], "bogus": 1})
        assert unknown.status_code == 400

        deleted = client.delete(
            f"/api/v1/cases/{case['id']}/sources/{src['item_id']}")
        assert deleted.status_code == 200
        assert deleted.json()["unlinked"] == 1
        assert client.post("/api/v1/undo").json()["undone"] is True
        assert client.get(
            f"/api/v1/cases/{case['id']}/sources").json()["explicit_count"] == 1

        from_res = client.post("/api/v1/cases/from-sources", json={
            "source_ids": [src["item_id"]], "existing": "skip"})
        assert from_res.status_code == 200
        assert from_res.json()["skipped"]
    finally:
        client.close()

    runner = CliRunner()
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "case", "sources", case["id"]])
    assert res.exit_code == 0, res.output
    assert res.output.strip().startswith("{")


def test_case_links_qdpx_extension_roundtrip(tmp_path):
    from qualix.services import qdpx

    src_path = tmp_path / "source.qlx"
    p = Project.create(src_path, "Links Export")
    try:
        src = sources.add_text(p, "Interview", "alpha beta gamma delta")
        case = cases.create_case(p, "P1")
        cases.link_sources(p, case["id"], [src["item_id"]],
                           link_kind="whole")
        cases.link_sources(p, case["id"], [src["item_id"]],
                           link_kind="span",
                           spans=[{"start_x": 0, "length_x": 5}])
        qdpx_file = tmp_path / "links.qdpx"
        qdpx.export_qdpx(p, qdpx_file)
        assert qdpx_file.is_file()
    finally:
        p.close()
    dst_path = tmp_path / "dest.qlx"
    dst = Project.create(dst_path, "Links Import")
    try:
        counts = qdpx.import_qdpx(dst, qdpx_file)
        assert counts["cases"] == 1 and counts["sources"] == 1
        assert counts["case_source_links"] == 2
        imported_case = dst.query_one(
            "SELECT id FROM items WHERE type = 'case'")["id"]
        links = cases.list_source_links(dst, imported_case)["links"]
        assert {row["link_kind"] for row in links} == {"whole", "span"}
        span = next(row for row in links if row["link_kind"] == "span")
        assert span["start_x"] == 0 and span["length_x"] == 5
        assert audit.verify_chain(dst)["ok"] is True
    finally:
        dst.close()


def test_case_scope_uses_explicit_links_over_legacy_parent_sources(tmp_path):
    p = Project.create(tmp_path / "scope-override.qlx", "Scope Override")
    try:
        case = cases.create_case(p, "Case")
        legacy_src = sources.add_text(p, "Legacy", "legacy text",
                                      parent_id=case["id"])
        explicit_src = sources.add_text(p, "Explicit", "explicit text")
        scope = queries.sources_for_scope(p, [case["id"]])
        assert legacy_src["item_id"] in scope  # legacy wins without explicit
        cases.link_sources(p, case["id"], [explicit_src["item_id"]],
                           link_kind="whole")
        scope = queries.sources_for_scope(p, [case["id"]])
        assert scope == [explicit_src["item_id"]]
        assert cases.linked_sources(p, case["id"]) == [explicit_src["item_id"]]
    finally:
        p.close()
