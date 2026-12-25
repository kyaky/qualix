"""Event log, hash chain, audit verify and undo/redo tests."""

from __future__ import annotations

import json
import sqlite3

import pytest

from qualix.db import Project
from qualix.services import audit, cases, coding, items, memos, relations, sets, sources


@pytest.fixture()
def proj(tmp_path):
    p = Project.create(tmp_path / "audit.qlx", "Audit")
    yield p
    p.close()


def _event_types(proj):
    return [e["event_type"] for e in audit.history(proj, limit=1000)]


def test_mutations_append_hash_chained_events_and_are_append_only(proj):
    src = sources.add_text(proj, "Interview", "I love fishing. The river is clean.")
    code = coding.create_code(proj, "Nature")
    coding.code_span(proj, code["id"], src["item_id"], 7, 7)

    types = _event_types(proj)
    assert "source.created" in types
    assert "item.created" in types
    assert "reference.created" in types
    chain = audit.verify_chain(proj)
    assert chain["ok"] is True and chain["events"] >= 3

    with pytest.raises(sqlite3.DatabaseError):
        proj.execute("UPDATE event_log SET event_type = 'tampered' WHERE seq = 1")
    with pytest.raises(sqlite3.DatabaseError):
        proj.execute("DELETE FROM event_log WHERE seq = 1")
    assert audit.verify_chain(proj)["ok"] is True


def test_undo_redo_coding_reference(proj):
    src = sources.add_text(proj, "Doc", "I love fishing.")
    code = coding.create_code(proj, "Fishing")
    ref = coding.code_span(proj, code["id"], src["item_id"], 7, 7)
    assert len(coding.references_for_source(proj, src["item_id"])) == 1

    res = audit.undo_last(proj)
    assert res["undone"] is True and res["command_type"] == "reference.create"
    assert coding.references_for_source(proj, src["item_id"]) == []

    res = audit.redo_last(proj)
    assert res["redone"] is True
    refs = coding.references_for_source(proj, src["item_id"])
    assert len(refs) == 1 and refs[0]["id"] == ref["id"]
    assert coding.coded_text(proj, refs[0]) == "fishing"
    assert "undo" in _event_types(proj) and "redo" in _event_types(proj)
    assert audit.verify_chain(proj)["ok"] is True


def test_new_command_discards_redo_stack(proj):
    src = sources.add_text(proj, "Doc", "alpha beta")
    code = coding.create_code(proj, "C")
    coding.code_span(proj, code["id"], src["item_id"], 0, 5)
    audit.undo_last(proj)
    # source.create + item.create remain applied; reference.create is redoable.
    assert audit.undo_stack(proj) == {"undo": 2, "redo": 1}

    coding.code_span(proj, code["id"], src["item_id"], 6, 4)
    assert audit.redo_last(proj) == {"redone": False}
    assert audit.undo_stack(proj)["redo"] == 0


def test_undo_rename_restores_descendant_paths_and_redo_reapplies(proj):
    folder = items.create(proj, type="folder", name="Files")
    src = sources.add_text(proj, "Interview", "hello", parent_id=folder["id"])
    assert src["hierarchical_name"] == "Files\\Interview"

    items.rename(proj, folder["id"], "Data")
    assert items.require(proj, src["item_id"])["hierarchical_name"] == "Data\\Interview"
    audit.undo_last(proj)
    assert items.require(proj, folder["id"])["name"] == "Files"
    assert items.require(proj, src["item_id"])["hierarchical_name"] == "Files\\Interview"
    audit.redo_last(proj)
    assert items.require(proj, src["item_id"])["hierarchical_name"] == "Data\\Interview"


def test_undo_delete_source_restores_rows_refs_annotations_and_fts(proj):
    src = sources.add_text(proj, "Interview", "I love fishing.")
    code = coding.create_code(proj, "Fishing")
    ref = coding.code_span(proj, code["id"], src["item_id"], 7, 7)
    proj.execute(
        """INSERT INTO annotations(id, item_id, text, start_x, length_x,
               created_at, modified_at)
           VALUES ('ann-1', ?, 'note', 0, 1, '2026-01-01T00:00:00Z',
                   '2026-01-01T00:00:00Z')""",
        (src["item_id"],),
    )
    proj.conn.commit()

    items.delete(proj, src["item_id"])
    assert items.get(proj, src["item_id"]) is None
    assert proj.scalar("SELECT COUNT(*) FROM coding_references WHERE source_id = ?",
                       (src["item_id"],)) == 0

    res = audit.undo_last(proj)
    assert res["undone"] is True and res["command_type"] == "item.delete"
    assert items.require(proj, src["item_id"])["name"] == "Interview"
    assert sources.get_text(proj, src["item_id"]) == "I love fishing."
    refs = coding.references_for_source(proj, src["item_id"])
    assert len(refs) == 1 and refs[0]["id"] == ref["id"]
    assert proj.scalar("SELECT text FROM annotations WHERE id = 'ann-1'") == "note"
    hits = proj.query("SELECT item_id FROM source_fts WHERE source_fts MATCH 'fishing'")
    assert [h["item_id"] for h in hits] == [src["item_id"]]

    audit.redo_last(proj)
    assert items.get(proj, src["item_id"]) is None
    assert proj.scalar("SELECT COUNT(*) FROM source_fts WHERE item_id = ?",
                       (src["item_id"],)) == 0


def test_undo_source_text_update_restores_text_refs_and_fts(proj):
    src = sources.add_text(proj, "Doc", "The river is clean.")
    code = coding.create_code(proj, "River")
    ref = coding.code_span(proj, code["id"], src["item_id"], 4, 5)
    sources.update_text(proj, src["item_id"], "The river is very clean.", force=True)
    assert coding.coded_text(proj, coding.get_reference(proj, ref["id"])) == "river"

    audit.undo_last(proj)
    assert sources.get_text(proj, src["item_id"]) == "The river is clean."
    assert coding.coded_text(proj, coding.get_reference(proj, ref["id"])) == "river"
    assert proj.query("SELECT item_id FROM source_fts WHERE source_fts MATCH 'very'") == []
    assert [h["item_id"] for h in proj.query(
        "SELECT item_id FROM source_fts WHERE source_fts MATCH 'clean'")] == [src["item_id"]]


def test_undo_attribute_value_restores_previous_value(proj):
    cls = cases.create_classification(proj, "Person")
    attr = cases.create_attribute(proj, cls["id"], "Age", data_type="number")
    case = cases.create_case(proj, "Ken")
    cases.set_value(proj, attr["id"], case["id"], 52)
    cases.set_value(proj, attr["id"], case["id"], 53)
    assert cases.values_for_item(proj, case["id"])[0]["value_number"] == 53.0

    audit.undo_last(proj)  # undo 53 -> 52
    assert cases.values_for_item(proj, case["id"])[0]["value_number"] == 52.0
    audit.redo_last(proj)
    assert cases.values_for_item(proj, case["id"])[0]["value_number"] == 53.0


def test_undo_unassign_restores_and_redo_removes_values(proj):
    cls = cases.create_classification(proj, "Person")
    attr = cases.create_attribute(proj, cls["id"], "Age", data_type="number")
    case = cases.create_case(proj, "Ken")
    cases.set_value(proj, attr["id"], case["id"], 52)
    cases.unassign(proj, cls["id"], case["id"])
    assert cases.values_for_item(proj, case["id"]) == []
    assert proj.scalar(
        "SELECT COUNT(*) FROM classifications_members WHERE item_id = ?",
        (case["id"],)) == 0

    audit.undo_last(proj)
    assert cases.values_for_item(proj, case["id"])[0]["value_number"] == 52.0
    assert proj.scalar(
        "SELECT COUNT(*) FROM classifications_members WHERE item_id = ?",
        (case["id"],)) == 1

    audit.redo_last(proj)
    assert cases.values_for_item(proj, case["id"]) == []
    assert proj.scalar(
        "SELECT COUNT(*) FROM classifications_members WHERE item_id = ?",
        (case["id"],)) == 0


def test_undo_memo_link_and_set_members(proj):
    src = sources.add_text(proj, "Src", "text")
    memo = memos.create(proj, "Memo", "note")
    link = relations.link_memo(proj, memo["item_id"], src["item_id"])
    audit.undo_last(proj)
    assert relations.links_of(proj, src["item_id"]) == []
    audit.redo_last(proj)
    assert len(relations.links_of(proj, src["item_id"])) == 1

    st = sets.create_static(proj, "My set", members=[src["item_id"]])
    sets.add_member(proj, st["item_id"], memo["item_id"])
    assert len(sets.members(proj, st["item_id"])) == 2
    audit.undo_last(proj)
    assert [m["item_id"] for m in sets.members(proj, st["item_id"])] == [src["item_id"]]


def test_verify_chain_detects_direct_tampering(proj):
    sources.add_text(proj, "A", "one")
    sources.add_text(proj, "B", "two")
    assert audit.verify_chain(proj)["ok"] is True
    proj.execute("DROP TRIGGER event_log_no_update")
    proj.execute("UPDATE event_log SET detail = '{\"tampered\":true}' WHERE seq = 1")
    proj.conn.commit()
    report = audit.verify_chain(proj)
    assert report["ok"] is False
    assert any("hash mismatch" in e["reason"] for e in report["errors"])


def test_cli_audit_and_undo_commands(tmp_path):
    from typer.testing import CliRunner

    from qualix.cli import app

    path = tmp_path / "cli-audit.qlx"
    p = Project.create(path, "CLI Audit")
    src = sources.add_text(p, "Doc", "alpha beta")
    code = coding.create_code(p, "C")
    coding.code_span(p, code["id"], src["item_id"], 0, 5)
    p.close()

    runner = CliRunner()
    r = runner.invoke(app, ["--project", str(path), "--json", "audit-verify"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["ok"] is True

    r = runner.invoke(app, ["--project", str(path), "--json", "undo"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["undone"] is True

    r = runner.invoke(app, ["--project", str(path), "--json", "check"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["ok"] is True


def test_web_audit_undo_redo_endpoints(tmp_path):
    from starlette.testclient import TestClient

    from qualix.web.app import create_app

    path = tmp_path / "web-audit.qlx"
    p = Project.create(path, "Web Audit")
    src = sources.add_text(p, "Doc", "alpha beta")
    code = coding.create_code(p, "C")
    coding.code_span(p, code["id"], src["item_id"], 0, 5)
    p.close()

    client = TestClient(create_app(path))
    audit_resp = client.get("/api/audit").json()
    assert audit_resp["stack"]["undo"] >= 1
    assert audit_resp["events"][-1]["event_type"] == "reference.created"
    assert client.get("/api/audit/verify").json()["ok"] is True

    assert client.post("/api/undo").json()["undone"] is True
    assert client.get(f"/api/sources/{src['item_id']}").json()["references"] == []
    assert client.post("/api/redo").json()["redone"] is True
    refs = client.get(f"/api/sources/{src['item_id']}").json()["references"]
    assert len(refs) == 1 and refs[0]["coded_text"] == "alpha"
    assert client.get("/api/audit/verify").json()["ok"] is True
