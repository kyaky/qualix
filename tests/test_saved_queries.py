"""Saved searches, coding queries and QQL definitions (QRY-01 / QRY-03)."""

from __future__ import annotations

import json

import pytest
from starlette.testclient import TestClient

from qualix.db import Project
from qualix.services import (
    audit,
    coding,
    privacy,
    saved_queries,
    sources,
)
from qualix.web.app import create_app


def _owner(p: Project) -> str:
    return p.scalar("SELECT id FROM users ORDER BY created_at, id LIMIT 1")


def _setup(p: Project) -> dict:
    src = sources.add_text(p, "Interview", "Alice Smith discussed trust and care.")
    code = coding.create_code(p, "Trust")["id"]
    coding.code_span(p, code, src["item_id"], 0, 11)
    return {"src": src["item_id"], "code": code}


def test_saved_queries_crud_run_validation_and_undo(tmp_path):
    p = Project.create(tmp_path / "saved.qlx", "Saved Queries")
    try:
        ids = _setup(p)
        owner = _owner(p)
        text_q = saved_queries.create_query(
            p, name="Smith quotes",
            query_type="text_search",
            criteria={"query": "trust", "mode": "all", "whole_words": True,
                      "scope_ids": [ids["src"]]},
            description="Search for trust", user_id=owner)
        assert text_q["item_id"] and text_q["query_type"] == "text_search"
        assert text_q["criteria"]["query"] == "trust"
        assert text_q["criteria"]["match_case"] is False
        assert text_q["created_by"] == owner

        coding_q = saved_queries.create_query(
            p, name="Trust coding", query_type="coding",
            criteria={"criteria": {"code_id": ids["code"]},
                      "scope_ids": [ids["src"]]})
        qql_q = saved_queries.create_query(
            p, name="Trust QQL", query_type="qql",
            criteria={"expression": 'code("Trust")'})
        assert qql_q["criteria"]["expression"] == 'code("Trust")'

        rows = saved_queries.list_queries(p)
        assert {r["item_id"] for r in rows} == {
            text_q["item_id"], coding_q["item_id"], qql_q["item_id"]}
        assert [r["item_id"] for r in saved_queries.list_queries(
            p, query_type="qql")] == [qql_q["item_id"]]
        assert saved_queries.get_query(p, text_q["item_id"])["name"] == "Smith quotes"

        run_text = saved_queries.run_query(p, text_q["item_id"])
        assert run_text["query_type"] == "text_search"
        assert run_text["total"] == 1
        assert run_text["result"]["hits"][0]["source_id"] == ids["src"]
        run_coding = saved_queries.run_query(p, coding_q["item_id"])
        assert run_coding["total"] == 1
        assert run_coding["result"]["sources"][0]["source_id"] == ids["src"]
        run_qql = saved_queries.run_query(p, qql_q["item_id"])
        assert run_qql["total"] == 1

        updated = saved_queries.update_query(
            p, text_q["item_id"], name="Care quotes",
            criteria={"query": "care", "mode": "phrase"})
        assert updated["name"] == "Care quotes"
        assert updated["criteria"]["query"] == "care"
        assert updated["criteria"]["mode"] == "phrase"
        assert "whole_words" in updated["criteria"]
        with pytest.raises(ValueError):
            saved_queries.update_query(p, text_q["item_id"])

        with pytest.raises(ValueError):
            saved_queries.create_query(
                p, name="Bad", query_type="bogus", criteria={})
        with pytest.raises(ValueError):
            saved_queries.create_query(
                p, name="Bad", query_type="text_search", criteria={"query": ""})
        with pytest.raises(ValueError):
            saved_queries.create_query(
                p, name="Bad/x", query_type="text_search",
                criteria={"query": "x"})
        with pytest.raises(ValueError):
            saved_queries.create_query(
                p, name="Bad scope", query_type="text_search",
                criteria={"query": "x", "scope_ids": ["missing"]})
        with pytest.raises(ValueError):
            saved_queries.create_query(
                p, name="Bad code", query_type="coding",
                criteria={"criteria": {"code_id": "missing"}})
        with pytest.raises(ValueError):
            saved_queries.create_query(
                p, name="Bad qql", query_type="qql",
                criteria={"expression": "code(\"Missing\")"})
        with pytest.raises(ValueError):
            saved_queries.create_query(
                p, name="Bad op", query_type="coding",
                criteria={"criteria": {"op": "XOR", "children": [
                    {"code_id": ids["code"]}]}})
        with pytest.raises(ValueError):
            saved_queries.create_query(
                p, name="Bad andnot", query_type="coding",
                criteria={"criteria": {"op": "ANDNOT", "children": [
                    {"code_id": ids["code"]}, {"code_id": ids["code"]},
                    {"code_id": ids["code"]}]}})
        with pytest.raises(ValueError):
            saved_queries.create_query(
                p, name="Bad near", query_type="coding",
                criteria={"criteria": {"op": "NEAR", "distance": None,
                                       "children": [
                                           {"code_id": ids["code"]},
                                           {"code_id": ids["code"]}]}})

        with pytest.raises(KeyError):
            saved_queries.get_query(p, "missing")
        with pytest.raises(KeyError):
            saved_queries.delete_query(p, "missing")

        # Command journal undo/redo for update, create and delete.
        assert audit.undo_last(p)["undone"] is True
        assert saved_queries.get_query(
            p, text_q["item_id"])["name"] == "Smith quotes"
        assert audit.redo_last(p)["redone"] is True
        assert saved_queries.get_query(
            p, text_q["item_id"])["name"] == "Care quotes"
        assert saved_queries.delete_query(p, qql_q["item_id"]) is True
        with pytest.raises(KeyError):
            saved_queries.delete_query(p, qql_q["item_id"])
        assert len(saved_queries.list_queries(p)) == 2
        assert audit.undo_last(p)["undone"] is True
        assert saved_queries.get_query(p, qql_q["item_id"])["name"] == "Trust QQL"
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_saved_queries_api_strict_cli_and_openapi(tmp_path):
    from typer.testing import CliRunner
    from qualix.cli import app as cli_app

    path = tmp_path / "saved-api.qlx"
    p = Project.create(path, "Saved API")
    ids = _setup(p)
    p.close()
    client = TestClient(create_app(path))
    r = client.post("/api/saved-queries", json={
        "name": "API saved", "query_type": "text_search",
        "criteria": {"query": "trust", "mode": "all"}})
    assert r.status_code == 200, r.text
    assert r.headers.get("cache-control") == "no-store"
    item = r.json()["query"]
    assert client.post("/api/saved-queries", json={"name": "x"}).status_code == 400
    assert client.post("/api/saved-queries", json={
        "name": "x", "query_type": "text_search",
        "criteria": {"query": "x"}, "bogus": 1}).status_code == 400
    assert client.post("/api/saved-queries", json={
        "name": "x", "query_type": "qql",
        "criteria": {"expression": "code(\"Nope\")"}}).status_code == 400
    listing = client.get("/api/saved-queries?type=text_search")
    assert listing.status_code == 200
    assert listing.headers.get("cache-control") == "no-store"
    assert listing.json()["count"] == 1
    assert client.get("/api/saved-queries?bogus=1").status_code == 400
    assert client.get("/api/saved-queries?type=bogus").status_code == 400
    assert client.get(f"/api/saved-queries/{item['item_id']}").status_code == 200
    run = client.post(f"/api/saved-queries/{item['item_id']}/run")
    assert run.status_code == 200, run.text
    assert run.json()["total"] == 1
    assert run.headers.get("cache-control") == "no-store"
    upd = client.patch(f"/api/saved-queries/{item['item_id']}", json={
        "name": "API renamed", "criteria": {"query": "care"}})
    assert upd.status_code == 200
    assert upd.json()["query"]["name"] == "API renamed"
    assert client.patch(f"/api/saved-queries/{item['item_id']}",
                        json={"bogus": 1}).status_code == 400
    assert client.patch(f"/api/saved-queries/{item['item_id']}",
                        json={"criteria": None}).status_code == 400
    owner = _owner(sources.Project.open(path)) if False else None
    # A schema-valid user_id-only PATCH is accepted as provenance update.
    p = __import__("qualix.db", fromlist=["Project"]).Project.open(path)
    try:
        owner = _owner(p)
    finally:
        p.close()
    ok_user = client.patch(
        f"/api/saved-queries/{item['item_id']}", json={"user_id": owner})
    assert ok_user.status_code == 200, ok_user.text
    bad_near = client.post("/api/saved-queries", json={
        "name": "Near null", "query_type": "coding",
        "criteria": {"criteria": {"op": "NEAR", "distance": None,
                                  "children": [{"code_id": ids["code"]},
                                               {"code_id": ids["code"]}]}}})
    assert bad_near.status_code == 400
    assert client.get("/api/saved-queries/missing").status_code == 404
    assert client.delete(
        f"/api/saved-queries/{item['item_id']}").json()["deleted"] is True
    openapi = client.get("/api/v1/openapi.json").json()["paths"]
    for key in ("/api/v1/saved-queries", "/api/v1/saved-queries/{query_id}",
                "/api/v1/saved-queries/{query_id}/run"):
        assert key in openapi
    assert "post" in openapi["/api/v1/saved-queries"]
    assert "patch" in openapi["/api/v1/saved-queries/{query_id}"]

    runner = CliRunner()
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "saved-query", "add",
        "--name", "CLI saved", "--type", "coding",
        "--criteria", json.dumps({"criteria": {"code_id": ids["code"]}})])
    assert res.exit_code == 0, res.output
    qid = json.loads(res.output)["query"]["item_id"]
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "saved-query", "list"])
    assert res.exit_code == 0 and json.loads(res.output)["count"] == 1
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "saved-query", "run", qid])
    assert res.exit_code == 0 and json.loads(res.output)["total"] == 1
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "saved-query", "edit", qid,
        "--name", "CLI edited", "--criteria", '{"criteria":{"codes":["%s"]}}' % ids["code"]])
    assert res.exit_code == 0 and json.loads(res.output)["query"]["name"] == "CLI edited"
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "saved-query", "show", qid])
    assert res.exit_code == 0 and json.loads(res.output)["query"]["name"] == "CLI edited"
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "saved-query", "add",
        "--name", "Bad", "--type", "text_search", "--criteria", "{"])
    assert res.exit_code == 1 and "error" in json.loads(res.output)
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "saved-query", "delete", qid])
    assert res.exit_code == 0 and json.loads(res.output)["deleted"] is True
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "saved-query", "show", qid])
    assert res.exit_code == 1 and "error" in json.loads(res.output)


def test_saved_queries_privacy_scrub_metadata_and_scope(tmp_path):
    p = Project.create(tmp_path / "saved-privacy.qlx", "Saved Privacy")
    try:
        target = sources.add_text(p, "Alice source", "Alice Smith trust")
        keep = sources.add_text(p, "Keep", "neutral text")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Alice Smith",
            purposes=["analysis"], source_ids=[target["item_id"]])
        text_q = saved_queries.create_query(
            p, name="Alice Smith search", query_type="text_search",
            description="Notes about Alice Smith",
            criteria={"query": "Alice Smith", "scope_ids": [
                target["item_id"], keep["item_id"]]})
        trust_code = coding.create_code(p, "Trust")["id"]
        qql_q = saved_queries.create_query(
            p, name="Expression", query_type="qql",
            criteria={"expression": 'code("Trust")'})
        exclusive_q = saved_queries.create_query(
            p, name="Scoped only Alice", query_type="text_search",
            criteria={"query": "trust", "scope_ids": [target["item_id"]]})
        exclusive_coding = saved_queries.create_query(
            p, name="Scoped coding", query_type="coding",
            criteria={"criteria": {"code_id": trust_code},
                      "scope_ids": [target["item_id"]]})
        privacy.withdraw_consent(p, consent["id"])
        # A scope emptied by withdrawal must not broaden to the whole project.
        assert saved_queries.run_query(
            p, exclusive_q["item_id"])["total"] == 0
        assert saved_queries.run_query(
            p, exclusive_coding["item_id"])["total"] == 0
        assert saved_queries.get_query(
            p, exclusive_q["item_id"])["criteria"]["scope_ids"] == []
        got = saved_queries.get_query(p, text_q["item_id"])
        assert got["name"] == "Redacted query"
        assert got["description"] == "[redacted]"
        assert "Alice Smith" not in json.dumps(got["criteria"])
        assert got["criteria"]["query"] == "[redacted]"
        assert got["criteria"]["scope_ids"] == [keep["item_id"]]
        assert saved_queries.get_query(p, qql_q["item_id"])["name"] == "Expression"
        assert "Alice Smith" not in json.dumps(p.settings())
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_saved_query_delete_blocks_consent_linked_child_and_restores_children(tmp_path):
    from qualix.services import items as items_svc

    p = Project.create(tmp_path / "saved-delete.qlx", "Saved Delete")
    try:
        q = saved_queries.create_query(
            p, name="Parent query", query_type="text_search",
            criteria={"query": "x"})
        # A source parented under the saved query item with a consent link.
        child = sources.add_text(
            p, "Child source", "child text", parent_id=q["item_id"])
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[child["item_id"]])
        with pytest.raises(PermissionError):
            saved_queries.delete_query(p, q["item_id"])
        assert saved_queries.get_query(p, q["item_id"])["name"] == "Parent query"
        privacy.unlink_source(p, consent["id"], child["item_id"])
        assert saved_queries.delete_query(p, q["item_id"]) is True
        assert audit.undo_last(p)["undone"] is True
        assert saved_queries.get_query(p, q["item_id"])["name"] == "Parent query"
        # Child, consent link and FTS row are restored by standard item undo.
        assert p.query_one("SELECT 1 FROM items WHERE id = ?",
                           (child["item_id"],)) is not None
        assert p.query_one(
            "SELECT 1 FROM consent_records WHERE id = ?", (consent["id"],)
        ) is not None
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_saved_query_withdrawal_preserves_structural_fields_and_undo(tmp_path):
    p = Project.create(tmp_path / "saved-struct.qlx", "Saved Struct")
    try:
        q = saved_queries.create_query(
            p, name="Unrelated search", query_type="text_search",
            criteria={"query": "river", "mode": "all", "match_case": True,
                      "whole_words": True})
        for name in ("All", "Case notes"):
            src = sources.add_text(
                p, name, f"{name} body",
                expected_privacy_revision=p.settings().get(
                    "privacy_revision", 0))
            consent = privacy.create_consent(
                p, participant_code="P-" + name[:2], participant_name=name,
                purposes=["analysis"], source_ids=[src["item_id"]])
            privacy.withdraw_consent(p, consent["id"])
        got = saved_queries.get_query(p, q["item_id"])
        assert got["criteria"]["mode"] == "all"
        assert got["criteria"]["match_case"] is True
        assert got["criteria"]["query"] == "river"
        assert saved_queries.run_query(p, q["item_id"])["query_type"] == "text_search"
        assert audit.undo_last(p)["undone"] is True
        assert audit.redo_last(p)["redone"] is True
        after = saved_queries.get_query(p, q["item_id"])
        assert after["criteria"]["mode"] == "all"
        assert saved_queries.run_query(p, q["item_id"])["total"] == 0
    finally:
        p.close()


def test_saved_query_list_excludes_legacy_imported_queries(tmp_path):
    from qualix.constants import ItemType
    from qualix.services import items as items_svc

    p = Project.create(tmp_path / "saved-legacy.qlx", "Saved Legacy")
    try:
        good = saved_queries.create_query(
            p, name="Good", query_type="text_search",
            criteria={"query": "x"})
        legacy = items_svc.create(
            p, type=ItemType.QUERY, subtype="text_search",
            name="Legacy imported")
        p.execute(
            "INSERT INTO queries(item_id, query_type, criteria, modified_at) "
            "VALUES (?,?,?,?)",
            (legacy["id"], "text_search",
             json.dumps({"legacy_options_xml": "<Options/>"}), "2026-01-01T00:00:00Z"))
        unknown = items_svc.create(
            p, type=ItemType.QUERY, subtype="unknown", name="Unknown type")
        p.execute(
            "INSERT INTO queries(item_id, query_type, criteria, modified_at) "
            "VALUES (?,?,?,?)",
            (unknown["id"], "matrix_coding", "{}", "2026-01-01T00:00:00Z"))
        rows = saved_queries.list_queries(p)
        assert [r["item_id"] for r in rows] == [good["item_id"]]
        with pytest.raises(ValueError):
            saved_queries.run_query(p, legacy["id"])
    finally:
        p.close()


def test_saved_query_validation_trims_code_ids_and_near_requires_int(tmp_path):
    p = Project.create(tmp_path / "saved-ids.qlx", "Saved IDs")
    try:
        ids = _setup(p)
        padded = saved_queries.create_query(
            p, name="Padded code", query_type="coding",
            criteria={"criteria": {"code_id": f"  {ids['code']}  "}})
        assert padded["criteria"]["criteria"]["code_id"] == ids["code"]
        assert saved_queries.run_query(p, padded["item_id"])["total"] == 1
        padded_codes = saved_queries.create_query(
            p, name="Padded codes", query_type="coding",
            criteria={"criteria": {"codes": [f" {ids['code']} "]}})
        assert padded_codes["criteria"]["criteria"]["codes"] == [ids["code"]]
        assert saved_queries.run_query(p, padded_codes["item_id"])["total"] == 1
    finally:
        p.close()


def test_saved_query_withdrawal_journal_legacy_xml_and_qql_structural_safety(tmp_path):
    from qualix.constants import ItemType
    from qualix.services import items as items_svc

    p = Project.create(tmp_path / "saved-struct2.qlx", "Saved Struct 2")
    try:
        alice_src = sources.add_text(p, "Interview", "Alice Smith text")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Alice Smith",
            purposes=["analysis"], source_ids=[alice_src["item_id"]])
        q = saved_queries.create_query(
            p, name="Q1", query_type="text_search",
            criteria={"query": "Alice Smith"})
        saved_queries.update_query(p, q["item_id"], name="Q2")
        trust_code = coding.create_code(p, "Trust")["id"]
        qql_q = saved_queries.create_query(
            p, name="Trust expr", query_type="qql",
            criteria={"expression": 'code("Trust")'})
        legacy = items_svc.create(
            p, type=ItemType.QUERY, subtype="coding", name="Legacy 22")
        p.execute(
            "INSERT INTO queries(item_id, query_type, criteria, modified_at) "
            "VALUES (?,?,?,?)",
            (legacy["id"], "coding",
             json.dumps({"legacy_options_xml":
                         "<Options><Text>Alice Smith</Text></Options>"}),
             "2026-01-01T00:00:00Z"))
        privacy.withdraw_consent(p, consent["id"])
        # Rename undo restores from journal snapshots; scrubbed criteria must
        # remain scrubbed after undo/redo.
        assert saved_queries.get_query(p, q["item_id"])["criteria"]["query"] == "[redacted]"
        assert audit.undo_last(p)["undone"] is True
        after_undo = saved_queries.get_query(p, q["item_id"])
        assert "Alice Smith" not in json.dumps(after_undo)
        assert audit.redo_last(p)["redone"] is True
        assert "Alice Smith" not in json.dumps(saved_queries.get_query(
            p, q["item_id"]))

        # Legacy imported criteria XML is scrubbed even when hidden from list.
        legacy_row = saved_queries.get_query(p, legacy["id"])
        assert "Alice Smith" not in json.dumps(legacy_row)
        assert legacy_row["criteria"]["legacy_options_xml"] == "[redacted]"

        # An unrelated source named "Code notes" must not corrupt QQL syntax.
        notes_src = sources.add_text(
            p, "Code notes", "notes text",
            expected_privacy_revision=p.settings().get("privacy_revision", 0))
        c2 = privacy.create_consent(
            p, participant_code="P02", participant_name="Code notes",
            purposes=["analysis"], source_ids=[notes_src["item_id"]])
        privacy.withdraw_consent(p, c2["id"])
        got_qql = saved_queries.get_query(p, qql_q["item_id"])
        assert got_qql["criteria"]["expression"] == 'code("Trust")'
        assert saved_queries.run_query(p, qql_q["item_id"])["total"] == 0

        # Unrelated source named "Scope" must not corrupt scope_ids in journal.
        keep = sources.add_text(p, "Keep source", "neutral", expected_privacy_revision=p.settings().get("privacy_revision", 0))
        scoped = saved_queries.create_query(
            p, name="Scoped", query_type="text_search",
            criteria={"query": "neutral", "scope_ids": [keep["item_id"]]})
        scope_src = sources.add_text(p, "Scope", "scope text", expected_privacy_revision=p.settings().get("privacy_revision", 0))
        c3 = privacy.create_consent(
            p, participant_code="P03", participant_name="Scope",
            purposes=["analysis"], source_ids=[scope_src["item_id"]])
        privacy.withdraw_consent(p, c3["id"])
        assert audit.undo_last(p)["undone"] is True
        assert audit.redo_last(p)["redone"] is True
        got_scoped = saved_queries.get_query(p, scoped["item_id"])
        assert got_scoped["criteria"]["scope_ids"] == [keep["item_id"]]
        assert saved_queries.run_query(p, scoped["item_id"])["total"] == 1
    finally:
        p.close()


def test_text_search_api_scope_match_case_max_hits(tmp_path):
    p = Project.create(tmp_path / "ts-params.qlx", "TS Params")
    try:
        a = sources.add_text(p, "A", "TRUST TRUST")["item_id"]
        sources.add_text(p, "B", "TRUST trust")
        client = TestClient(create_app(tmp_path / "ts-params.qlx"))
    finally:
        p.close()
    r = client.get("/api/queries/text-search", params={
        "q": "TRUST", "mode": "all", "match_case": "1",
        "scope": a, "max_hits": "1"})
    assert r.status_code == 200, r.text
    assert r.json()["total"] == 1
    assert r.json()["hits"][0]["source_id"] == a
    assert client.get("/api/queries/text-search", params={
        "q": "TRUST", "max_hits": "0"}).status_code == 400
