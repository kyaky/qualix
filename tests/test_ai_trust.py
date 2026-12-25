"""Trusted AI foundation: runs, verbatim grounding, human decisions, staleness."""

from __future__ import annotations

import sqlite3

import pytest
from starlette.testclient import TestClient

from qualix.db import ConflictError, Project
from qualix.services import ai, audit, coding, sources
from qualix.web.app import create_app


@pytest.fixture()
def proj(tmp_path):
    p = Project.create(tmp_path / "ai.qlx", "AI Trust")
    yield p
    p.close()


def test_fake_run_grounding_and_human_confirm(proj):
    uid = proj.scalar("SELECT id FROM users LIMIT 1")
    src = sources.add_text(proj, "Doc", "I love fishing. The river is clean.")
    code = coding.create_code(proj, "Fishing")
    provider = ai.FakeProvider([
        {"code_name": "Fishing", "quote": "fishing", "rationale": "activity"},
        {"code_name": "Fishing", "quote": "river", "rationale": "water"},
    ])
    res = ai.run_fake_suggestions(proj, src["item_id"], provider=provider,
                                  prompt_template="Find mentions", created_by=uid)
    run = res["run"]
    assert run["provider"] == "fake" and run["source_id"] == src["item_id"]
    sugs = res["suggestions"]
    assert len(sugs) == 2
    assert [s["grounded"] for s in sugs] == [1, 1]
    assert sugs[0]["start_x"] == 7 and sugs[0]["length_x"] == 7
    assert sugs[0]["code_id"] == code["id"]
    assert sugs[1]["code_id"] == code["id"]
    assert all(s["status"] == "suggested" for s in sugs)
    assert "ai.run_completed" in [
        e["event_type"] for e in audit.history(proj, limit=100)]

    # Strict validation rejects the whole batch (no partial run) for
    # fabricated quotes or unknown codes.
    with pytest.raises(ValueError, match="not verbatim"):
        ai.run_fake_suggestions(proj, src["item_id"], suggestions=[
            {"code_name": "Fishing", "quote": "flying"}])
    with pytest.raises(ValueError, match="unknown code"):
        ai.run_fake_suggestions(proj, src["item_id"], suggestions=[
            {"code_name": "Unknown", "quote": "river"}])
    assert proj.scalar("SELECT COUNT(*) FROM ai_runs") == 1
    assert proj.scalar("SELECT COUNT(*) FROM ai_suggestions") == 2

    confirmed = ai.confirm_suggestion(proj, sugs[0]["id"], user_id=uid,
                                      note="looks right")
    ref = confirmed["reference"]
    assert confirmed["suggestion"]["status"] == "confirmed"
    assert confirmed["suggestion"]["coding_reference_id"] == ref["id"]
    row = proj.query_one("SELECT * FROM coding_references WHERE id = ?", (ref["id"],))
    assert row["ai_suggestion_id"] == sugs[0]["id"]
    assert coding.coded_text(proj, dict(row)) == "fishing"
    assert row["created_by"] == uid
    with pytest.raises(ConflictError):
        ai.confirm_suggestion(proj, sugs[0]["id"], user_id=uid)

    disputed = ai.dispute_suggestion(proj, sugs[1]["id"], user_id=uid, note="check")
    assert disputed["status"] == "disputed"
    rejected = ai.reject_suggestion(proj, sugs[1]["id"], user_id=uid, note="no")
    assert rejected["status"] == "rejected"
    stmt = ai.use_statement(proj)
    assert stmt["runs"] == 1
    assert stmt["suggestions"]["confirmed"] == 1
    assert stmt["suggestions"]["rejected"] == 1
    assert stmt["ungrounded"] == 0
    assert stmt["human_confirmed_only"] is True
    assert audit.verify_chain(proj)["ok"] is True


def test_text_edit_marks_open_suggestions_stale_and_blocks_confirm(proj, tmp_path):
    src = sources.add_text(proj, "Doc", "I love fishing.")
    code = coding.create_code(proj, "Fishing")
    run = ai.run_fake_suggestions(proj, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "fishing"}])
    sid = run["suggestions"][0]["id"]
    sources.update_text(proj, src["item_id"], "I really love fishing.")
    s = ai.get_suggestion(proj, sid)
    assert s["status"] == "stale"
    with pytest.raises(ConflictError, match="source text changed"):
        ai.confirm_suggestion(proj, sid)
    assert proj.scalar("SELECT COUNT(*) FROM coding_references") == 0
    assert audit.verify_chain(proj)["ok"] is True


def test_ai_web_endpoints_and_openapi(tmp_path):
    path = tmp_path / "ai-web.qlx"
    p = Project.create(path, "AI Web")
    src = sources.add_text(p, "Doc", "alpha beta gamma")
    code = coding.create_code(p, "Alpha")
    p.close()

    client = TestClient(create_app(path))
    r = client.post("/api/v1/ai/runs", json={
        "source_id": src["item_id"],
        "suggestions": [
            {"code_id": code["id"], "quote": "alpha", "confidence": 0.9},
            {"code_id": code["id"], "quote": "not in text"},
        ],
    })
    assert r.status_code == 400
    assert client.get("/api/v1/ai/runs").json()["runs"] == []

    r = client.post("/api/v1/ai/runs", json={
        "source_id": src["item_id"],
        "suggestions": [
            {"code_id": code["id"], "quote": "alpha", "confidence": 0.9},
            {"code_id": code["id"], "quote": "beta"},
        ],
    })
    assert r.status_code == 200, r.text
    run_body = r.json()
    sugs = run_body["suggestions"]
    assert [s["grounded"] for s in sugs] == [1, 1]

    listing = client.get("/api/v1/ai/suggestions",
                         params={"source_id": src["item_id"]}).json()
    assert len(listing["suggestions"]) == 2

    r = client.post(f"/api/v1/ai/suggestions/{sugs[1]['id']}/confirm",
                    json={"note": "ok"})
    assert r.status_code == 200, r.text
    assert r.json()["suggestion"]["status"] == "confirmed"
    refs = client.get(f"/api/v1/sources/{src['item_id']}").json()["references"]
    assert len(refs) == 1 and refs[0]["coded_text"] == "beta"

    r = client.post(f"/api/v1/ai/suggestions/{sugs[0]['id']}/reject", json={})
    assert r.status_code == 200 and r.json()["suggestion"]["status"] == "rejected"
    stmt = client.get("/api/v1/ai/use-statement").json()
    assert stmt["suggestions"]["confirmed"] == 1
    runs = client.get("/api/v1/ai/runs").json()["runs"]
    assert runs and runs[0]["id"] == run_body["run"]["id"]
    spec = client.get("/api/v1/openapi.json").json()
    assert "/api/v1/ai/runs" in spec["paths"]
    assert "/api/v1/ai/suggestions/{suggestion_id}/confirm" in spec["paths"]


def test_v2_project_migrates_to_v3_with_ai_tables(tmp_path):
    path = tmp_path / "legacy-v2.qlx"
    p = Project.create(path, "Legacy v2")
    src = sources.add_text(p, "Doc", "alpha beta")
    code = coding.create_code(p, "A")
    ref = coding.code_span(p, code["id"], src["item_id"], 0, 5)
    p.close()

    conn = sqlite3.connect(path)
    conn.executescript(
        """
        DROP INDEX idx_ref_ai_suggestion;
        DROP TABLE ai_grounding_checks;
        DROP TABLE ai_suggestions;
        DROP TABLE ai_runs;
        ALTER TABLE coding_references DROP COLUMN ai_suggestion_id;
        PRAGMA user_version = 2;
        """
    )
    conn.commit()
    conn.close()

    migrated = Project.open(path)
    try:
        assert migrated.scalar("PRAGMA user_version") == 5
        assert migrated.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE id = ?", (ref["id"],)) == 1
        for table in ("ai_runs", "ai_suggestions", "ai_grounding_checks"):
            assert migrated.scalar(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)) == 1
        assert migrated.self_check()["ok"] is True
    finally:
        migrated.close()
    assert (tmp_path / "legacy-v2.qlx.v2.bak").is_file()


def test_ai_confirm_and_decisions_are_undoable_consistently(proj):
    src = sources.add_text(proj, "Doc", "I love fishing.")
    code = coding.create_code(proj, "Fishing")
    run = ai.run_fake_suggestions(proj, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "fishing"}])
    sid = run["suggestions"][0]["id"]
    confirmed = ai.confirm_suggestion(proj, sid)
    ref_id = confirmed["reference"]["id"]

    audit.undo_last(proj)
    s = ai.get_suggestion(proj, sid)
    assert s["status"] == "suggested"
    assert s["coding_reference_id"] is None
    assert proj.query_one("SELECT 1 FROM coding_references WHERE id = ?", (ref_id,)) is None

    audit.redo_last(proj)
    s = ai.get_suggestion(proj, sid)
    assert s["status"] == "confirmed"
    assert s["coding_reference_id"] == ref_id
    row = proj.query_one("SELECT ai_suggestion_id FROM coding_references WHERE id = ?",
                         (ref_id,))
    assert row["ai_suggestion_id"] == sid
    assert audit.verify_chain(proj)["ok"] is True

    run2 = ai.run_fake_suggestions(proj, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "love"}])
    sid2 = run2["suggestions"][0]["id"]
    ai.reject_suggestion(proj, sid2)
    audit.undo_last(proj)
    assert ai.get_suggestion(proj, sid2)["status"] == "suggested"
    ai.dispute_suggestion(proj, sid2)
    audit.undo_last(proj)
    assert ai.get_suggestion(proj, sid2)["status"] == "suggested"
    with pytest.raises(ValueError, match="unknown user"):
        ai.reject_suggestion(proj, sid2, user_id="not-a-user")


def test_reject_after_disputing_confirmed_suggestion_retracts_coding(proj):
    src = sources.add_text(proj, "Doc", "I love fishing.")
    code = coding.create_code(proj, "Fishing")
    run = ai.run_fake_suggestions(proj, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "fishing"}])
    sid = run["suggestions"][0]["id"]
    ref_id = ai.confirm_suggestion(proj, sid)["reference"]["id"]

    disputed = ai.dispute_suggestion(proj, sid)
    assert disputed["status"] == "disputed"
    assert proj.query_one("SELECT 1 FROM coding_references WHERE id = ?", (ref_id,))

    rejected = ai.reject_suggestion(proj, sid)
    assert rejected["status"] == "rejected"
    assert rejected["coding_reference_id"] is None
    assert proj.query_one("SELECT 1 FROM coding_references WHERE id = ?", (ref_id,)) is None

    audit.undo_last(proj)
    s = ai.get_suggestion(proj, sid)
    assert s["status"] == "disputed" and s["coding_reference_id"] == ref_id
    assert proj.query_one("SELECT 1 FROM coding_references WHERE id = ?", (ref_id,))
    audit.redo_last(proj)
    s = ai.get_suggestion(proj, sid)
    assert s["status"] == "rejected" and s["coding_reference_id"] is None
    assert proj.query_one("SELECT 1 FROM coding_references WHERE id = ?", (ref_id,)) is None
    assert audit.verify_chain(proj)["ok"] is True


def test_undo_delete_source_restores_ai_runs_suggestions_and_refs(proj):
    from qualix.services import items

    src = sources.add_text(proj, "Doc", "I love fishing.")
    code = coding.create_code(proj, "Fishing")
    run = ai.run_fake_suggestions(proj, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "fishing"}])
    sid = run["suggestions"][0]["id"]
    ref_id = ai.confirm_suggestion(proj, sid)["reference"]["id"]
    run_id = run["run"]["id"]

    items.delete(proj, src["item_id"])
    assert proj.query_one("SELECT 1 FROM ai_suggestions WHERE id = ?", (sid,)) is None
    assert proj.query_one("SELECT 1 FROM coding_references WHERE id = ?", (ref_id,)) is None

    audit.undo_last(proj)  # undo delete
    assert proj.query_one("SELECT 1 FROM items WHERE id = ?", (src["item_id"],))
    s = ai.get_suggestion(proj, sid)
    assert s["status"] == "confirmed"
    assert s["coding_reference_id"] == ref_id
    assert proj.query_one(
        "SELECT 1 FROM ai_runs WHERE id = ? AND source_id = ?",
        (run_id, src["item_id"]))
    assert proj.scalar(
        "SELECT COUNT(*) FROM ai_grounding_checks WHERE suggestion_id = ?",
        (sid,)) == 1
    assert proj.query_one("SELECT 1 FROM coding_references WHERE id = ?", (ref_id,))
    assert audit.verify_chain(proj)["ok"] is True

    audit.redo_last(proj)  # redo delete
    assert proj.query_one("SELECT 1 FROM ai_suggestions WHERE id = ?", (sid,)) is None
    assert proj.query_one("SELECT 1 FROM coding_references WHERE id = ?", (ref_id,)) is None

def test_ai_reference_writes_are_confined_to_confirmation(proj):
    src = sources.add_text(proj, "Doc", "I love fishing.")
    code = coding.create_code(proj, "Fishing")
    run = ai.run_fake_suggestions(proj, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "fishing"},
        {"code_id": code["id"], "quote": "love"},
    ])
    good, bad = run["suggestions"]
    # Simulate an ungrounded legacy suggestion state for the confirm guard.
    proj.execute("UPDATE ai_suggestions SET grounded = 0 WHERE id = ?",
                 (bad["id"],))
    proj.commit()

    # Public and shared manual coding APIs cannot carry AI provenance.
    with pytest.raises(TypeError):
        coding.code_span(proj, code["id"], src["item_id"], 7, 7,
                         ai_suggestion_id=good["id"])
    with pytest.raises(TypeError):
        coding._insert_reference(proj, code["id"], src["item_id"], 7, 7,
                                 ai_suggestion_id=good["id"])
    # The AI-only helper refuses to run (and commit) outside a confirmation tx.
    with pytest.raises(RuntimeError, match="active confirmation transaction"):
        coding._insert_ai_reference(proj, good["id"])
    assert proj.scalar("SELECT COUNT(*) FROM coding_references") == 0
    assert proj.self_check()["ok"] is True

    # Even wrapped in a caller transaction the private helper refuses to run
    # without the one-shot capability owned by ai.confirm_suggestion.
    with pytest.raises(RuntimeError, match="active confirmation transaction"):
        with proj.transaction():
            coding._insert_ai_reference(proj, good["id"])
    with pytest.raises(RuntimeError, match="active confirmation transaction"):
        with proj.transaction():
            coding._insert_ai_reference(proj, good["id"], confirm_token=object())
    assert proj.scalar("SELECT COUNT(*) FROM coding_references") == 0
    assert proj.self_check()["ok"] is True
    assert ai.get_suggestion(proj, good["id"])["status"] == "suggested"
    # The supported confirmation path still applies valid suggestions, while
    # ungrounded suggestions remain blocked before any write.
    with pytest.raises(ValueError, match="ungrounded"):
        ai.confirm_suggestion(proj, bad["id"])
    assert proj.scalar("SELECT COUNT(*) FROM coding_references") == 0
    assert proj.self_check()["ok"] is True


def test_confirm_rolls_back_reference_when_suggestion_update_fails(proj):
    src = sources.add_text(proj, "Doc", "I love fishing.")
    code = coding.create_code(proj, "Fishing")
    run = ai.run_fake_suggestions(proj, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "fishing"}])
    sid = run["suggestions"][0]["id"]
    proj.execute(
        "CREATE TRIGGER fail_confirm BEFORE UPDATE OF status ON ai_suggestions "
        "WHEN NEW.status = 'confirmed' BEGIN "
        "SELECT RAISE(ABORT, 'injected confirm failure'); END")
    proj.commit()
    with pytest.raises(sqlite3.DatabaseError, match="injected confirm failure"):
        ai.confirm_suggestion(proj, sid)
    assert proj.scalar("SELECT COUNT(*) FROM coding_references") == 0
    assert ai.get_suggestion(proj, sid)["status"] == "suggested"
    proj.execute("DROP TRIGGER fail_confirm")
    proj.commit()
    assert proj.self_check()["ok"] is True
    assert audit.verify_chain(proj)["ok"] is True


def test_ai_reference_cannot_be_deleted_or_edited_generically(proj):
    src = sources.add_text(proj, "Doc", "I love fishing.")
    code = coding.create_code(proj, "Fishing")
    run = ai.run_fake_suggestions(proj, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "fishing"}])
    sid = run["suggestions"][0]["id"]
    ref_id = ai.confirm_suggestion(proj, sid)["reference"]["id"]

    with pytest.raises(ConflictError, match="cannot be deleted directly"):
        coding.delete_reference(proj, ref_id)
    with pytest.raises(ConflictError, match="cannot be edited directly"):
        coding.update_reference(proj, ref_id, start_x=0, length_x=5)
    s = ai.get_suggestion(proj, sid)
    assert s["status"] == "confirmed" and s["coding_reference_id"] == ref_id
    assert coding.get_reference(proj, ref_id)["start_x"] == 7
    assert proj.self_check()["ok"] is True

    # The supported withdrawal path stays consistent and undoable.
    ai.dispute_suggestion(proj, sid)
    ai.reject_suggestion(proj, sid)
    assert proj.scalar("SELECT COUNT(*) FROM coding_references") == 0
    assert ai.get_suggestion(proj, sid)["status"] == "rejected"
    assert proj.self_check()["ok"] is True
    audit.undo_last(proj)
    assert ai.get_suggestion(proj, sid)["status"] == "disputed"
    assert coding.get_reference(proj, ref_id) is not None
    audit.redo_last(proj)
    assert ai.get_suggestion(proj, sid)["status"] == "rejected"
    assert coding.get_reference(proj, ref_id) is None
    assert proj.self_check()["ok"] is True
    assert audit.verify_chain(proj)["ok"] is True


def test_delete_code_folder_pauses_external_ai_suggestions_and_redo(proj):
    from qualix.services import items

    folder = items.create(proj, type="folder", name="Codebook")
    src = sources.add_text(proj, "Doc", "I love fishing.")
    code = coding.create_code(proj, "Fishing", parent_id=folder["id"])
    run = ai.run_fake_suggestions(proj, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "fishing"}])
    sid = run["suggestions"][0]["id"]
    ref_id = ai.confirm_suggestion(proj, sid, note="accepted")["reference"]["id"]

    items.delete(proj, folder["id"])
    s = ai.get_suggestion(proj, sid)
    assert s["status"] == "stale"
    assert s["coding_reference_id"] is None and s["code_id"] is None
    assert s["decision_note"] == "accepted" and s["decided_at"]
    assert proj.scalar("SELECT COUNT(*) FROM coding_references") == 0
    assert proj.self_check()["ok"] is True

    audit.undo_last(proj)
    s = ai.get_suggestion(proj, sid)
    assert s["status"] == "confirmed"
    assert s["coding_reference_id"] == ref_id
    assert s["code_id"] == code["id"]
    assert coding.get_reference(proj, ref_id)["code_id"] == code["id"]
    assert proj.self_check()["ok"] is True

    audit.redo_last(proj)
    s = ai.get_suggestion(proj, sid)
    assert s["status"] == "stale"
    assert s["coding_reference_id"] is None and s["code_id"] is None
    assert s["decision_note"] == "accepted"
    assert proj.self_check()["ok"] is True
    assert audit.verify_chain(proj)["ok"] is True


def test_force_edit_reconciles_ai_references_and_undo_redo(proj):
    import json

    uid = proj.scalar("SELECT id FROM users LIMIT 1")
    src = sources.add_text(proj, "Doc", "I love fishing.")
    code = coding.create_code(proj, "Fishing")
    run = ai.run_fake_suggestions(proj, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "fishing"}], created_by=uid)
    sid = run["suggestions"][0]["id"]
    conf = ai.confirm_suggestion(proj, sid, user_id=uid, note="looks right")
    ref_id = conf["reference"]["id"]

    # Editing outside the quoted evidence keeps the confirmed reference valid.
    sources.update_text(proj, src["item_id"], "Today I love fishing.", force=True)
    s = ai.get_suggestion(proj, sid)
    assert s["status"] == "confirmed"
    assert s["coding_reference_id"] == ref_id
    assert proj.self_check()["ok"] is True

    # Editing over the quote retracts the reference and pauses the suggestion,
    # while retaining the original human confirmation history.
    with pytest.raises(ConflictError):
        sources.update_text(proj, src["item_id"], "Today I love hiking.")
    sources.update_text(proj, src["item_id"], "Today I love hiking.", force=True)
    s = ai.get_suggestion(proj, sid)
    assert s["status"] == "stale"
    assert s["coding_reference_id"] is None
    assert s["decided_by"] == uid
    assert s["decided_at"]
    assert s["decision_note"] == "looks right"
    assert proj.query_one(
        "SELECT 1 FROM coding_references WHERE id = ?", (ref_id,)) is None
    assert proj.scalar("SELECT COUNT(*) FROM coding_references") == 0
    assert proj.self_check()["ok"] is True
    stale_events = [e for e in audit.history(proj, limit=100)
                    if e["event_type"] == "ai.suggestion_stale"]
    assert stale_events
    detail = stale_events[-1]["detail"]
    if isinstance(detail, str):
        detail = json.loads(detail)
    assert detail["retracted_reference_id"] == ref_id
    assert detail["preserved_decision"]["decision_note"] == "looks right"

    # Undo restores the source text, reference and confirmed suggestion state.
    audit.undo_last(proj)
    s = ai.get_suggestion(proj, sid)
    assert s["status"] == "confirmed"
    assert s["coding_reference_id"] == ref_id
    row = proj.query_one(
        "SELECT * FROM coding_references WHERE id = ?", (ref_id,))
    assert row is not None and row["ai_suggestion_id"] == sid
    assert coding.coded_text(proj, dict(row)) == "fishing"
    assert proj.self_check()["ok"] is True

    # Redo invalidates again without leaving a dangling reference.
    audit.redo_last(proj)
    s = ai.get_suggestion(proj, sid)
    assert s["status"] == "stale" and s["coding_reference_id"] is None
    assert proj.query_one(
        "SELECT 1 FROM coding_references WHERE id = ?", (ref_id,)) is None
    assert proj.self_check()["ok"] is True
    assert audit.verify_chain(proj)["ok"] is True


def _copy_db(src, dst):
    source = sqlite3.connect(src)
    dest = sqlite3.connect(dst)
    try:
        source.backup(dest)
    finally:
        dest.close()
        source.close()


def test_self_check_and_restore_validate_complete_ai_schema(tmp_path):
    from qualix import db

    path = tmp_path / "schema.qlx"
    p = Project.create(path, "Schema")
    src = sources.add_text(p, "Doc", "I love fishing.")
    code = coding.create_code(p, "Fishing")
    run = ai.run_fake_suggestions(p, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "fishing"}])
    sid = run["suggestions"][0]["id"]
    ref = ai.confirm_suggestion(p, sid)["reference"]
    p.close()

    bad_cols = tmp_path / "bad-cols.qlx"
    _copy_db(path, bad_cols)
    conn = sqlite3.connect(bad_cols)
    conn.execute("ALTER TABLE ai_runs DROP COLUMN output")
    conn.commit()
    conn.close()
    p = Project.open(bad_cols)
    try:
        chk = p.self_check()
        assert chk["ok"] is False
        assert "ai_runs.output" in chk["missing_columns"]
    finally:
        p.close()
    target = tmp_path / "target-cols.qlx"
    with pytest.raises(ValueError, match="missing columns"):
        db.restore_backup(bad_cols, target, overwrite=True)
    assert not target.exists()

    tampered = tmp_path / "tampered.qlx"
    _copy_db(path, tampered)
    conn = sqlite3.connect(tampered)
    conn.execute("UPDATE coding_references SET start_x = 0 WHERE id = ?",
                 (ref["id"],))
    conn.commit()
    conn.close()
    p = Project.open(tampered)
    try:
        chk = p.self_check()
        assert chk["ok"] is False
        assert chk["ai_consistency_ok"] is False
        assert "ai_reference_span_mismatch" in {
            e["code"] for e in chk["ai_consistency_errors"]}
    finally:
        p.close()
    target = tmp_path / "target-refs.qlx"
    with pytest.raises(ValueError, match="AI consistency"):
        db.restore_backup(tampered, target, overwrite=True)
    assert not target.exists()


def test_failed_migration_validation_rolls_back_ai_schema(tmp_path, monkeypatch):
    from qualix import db

    path = tmp_path / "legacy.qlx"
    p = Project.create(path, "Legacy")
    src = sources.add_text(p, "Doc", "alpha")
    code = coding.create_code(p, "A")
    coding.code_span(p, code["id"], src["item_id"], 0, 5)
    p.close()
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        DROP INDEX idx_ref_ai_suggestion;
        DROP TABLE ai_grounding_checks;
        DROP TABLE ai_suggestions;
        DROP TABLE ai_runs;
        ALTER TABLE coding_references DROP COLUMN ai_suggestion_id;
        PRAGMA user_version = 2;
        """
    )
    conn.commit()
    conn.close()

    original = list(db._AI_V3_DDL)
    monkeypatch.setattr(db, "_AI_V3_DDL", [
        stmt for stmt in original if "ai_grounding_checks" not in stmt])
    with pytest.raises(ValueError, match="complete AI schema"):
        Project.open(path)
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ai_runs'"
        ).fetchone() is None
    finally:
        conn.close()

    monkeypatch.setattr(db, "_AI_V3_DDL", original)
    migrated = Project.open(path)
    try:
        assert migrated.scalar("PRAGMA user_version") == 5
        assert migrated.self_check()["ok"] is True
    finally:
        migrated.close()


def test_web_rejects_malformed_json_fields_and_persists_stale_confirm(tmp_path):
    path = tmp_path / "ai-web-stale.qlx"
    p = Project.create(path, "AI Web Stale")
    src = sources.add_text(p, "Doc", "alpha beta gamma")
    code = coding.create_code(p, "Alpha")
    run = ai.run_fake_suggestions(p, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "alpha"}])
    sid = run["suggestions"][0]["id"]
    p.close()

    client = TestClient(create_app(path))
    headers = {"content-type": "application/json"}
    r = client.post("/api/v1/ai/runs", content='{"source_id":', headers=headers)
    assert r.status_code == 400 and "invalid JSON" in r.json()["error"]
    r = client.post("/api/v1/ai/runs", content="[]", headers=headers)
    assert r.status_code == 400 and "JSON object" in r.json()["error"]
    r = client.post("/api/v1/ai/runs", content='{"source_id": NaN}',
                    headers=headers)
    assert r.status_code == 400 and "invalid JSON constant" in r.json()["error"]
    r = client.post("/api/v1/ai/runs", json={
        "source_id": src["item_id"], "suggestions": "not-a-list"})
    assert r.status_code == 400 and "list of objects" in r.json()["error"]
    r = client.post(f"/api/v1/ai/suggestions/{sid}/confirm",
                    json={"note": 5})
    assert r.status_code == 400 and "note must be a string" in r.json()["error"]
    r = client.post(f"/api/v1/ai/suggestions/{sid}/dispute",
                    json={"user_id": 5})
    assert r.status_code == 400 and "user_id must be a string" in r.json()["error"]
    listing = client.get("/api/v1/ai/suggestions",
                         params={"source_id": src["item_id"]}).json()
    assert listing["suggestions"][0]["status"] == "suggested"
    assert listing["suggestions"][0]["decision_note"] == ""
    assert client.get(f"/api/v1/sources/{src['item_id']}").json()["references"] == []

    # Simulate text drift discovered at confirmation time: the stale decision
    # must be committed and visible even though the response is 409.
    conn = sqlite3.connect(path)
    conn.execute("UPDATE sources SET plain_text = 'changed text' WHERE item_id = ?",
                 (src["item_id"],))
    conn.commit()
    conn.close()
    r = client.post(f"/api/v1/ai/suggestions/{sid}/confirm", json={})
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["stale"] is True
    assert body["suggestion"]["status"] == "stale"
    assert "source text changed" in body["error"]
    listing = client.get("/api/v1/ai/suggestions",
                         params={"source_id": src["item_id"]}).json()
    s = listing["suggestions"][0]
    assert s["status"] == "stale"
    assert s["coding_reference_id"] is None
    assert client.get(f"/api/v1/sources/{src['item_id']}").json()["references"] == []


def test_web_text_edit_undo_redo_syncs_ai_suggestion_state(tmp_path):
    path = tmp_path / "ai-web-sync.qlx"
    p = Project.create(path, "AI Web Sync")
    src = sources.add_text(p, "Doc", "I love fishing.")
    code = coding.create_code(p, "Fishing")
    p.close()

    client = TestClient(create_app(path))
    r = client.post("/api/v1/ai/runs", json={
        "source_id": src["item_id"],
        "suggestions": [{"code_id": code["id"], "quote": "fishing"}],
    })
    assert r.status_code == 200, r.text
    sid = r.json()["suggestions"][0]["id"]
    r = client.post(f"/api/v1/ai/suggestions/{sid}/confirm",
                    json={"note": "ok"})
    assert r.status_code == 200, r.text
    ref_id = r.json()["reference"]["id"]

    def suggestion():
        return client.get("/api/v1/ai/suggestions", params={
            "source_id": src["item_id"]}).json()["suggestions"][0]

    r = client.patch(f"/api/v1/sources/{src['item_id']}",
                     json={"text": "I love hiking.", "force": True})
    assert r.status_code == 200, r.text
    assert suggestion()["status"] == "stale"
    assert suggestion()["coding_reference_id"] is None
    assert client.get(f"/api/v1/sources/{src['item_id']}").json()["references"] == []

    r = client.post("/api/v1/undo", json={})
    assert r.status_code == 200 and r.json()["undone"] is True
    s = suggestion()
    assert s["status"] == "confirmed" and s["coding_reference_id"] == ref_id
    refs = client.get(f"/api/v1/sources/{src['item_id']}").json()["references"]
    assert len(refs) == 1 and refs[0]["coded_text"] == "fishing"

    r = client.post("/api/v1/redo", json={})
    assert r.status_code == 200 and r.json()["redone"] is True
    s = suggestion()
    assert s["status"] == "stale" and s["coding_reference_id"] is None
    assert client.get(f"/api/v1/sources/{src['item_id']}").json()["references"] == []


def test_ai_run_is_journaled_and_cross_command_undo_redo_restores_rows(tmp_path):
    p = Project.create(tmp_path / "run-journal.qlx", "Run Journal")
    try:
        code = coding.create_code(p, "A")
        src = sources.add_text(p, "Doc", "alpha beta")
        run = ai.run_fake_suggestions(p, src["item_id"], suggestions=[
            {"code_id": code["id"], "quote": "alpha", "confidence": 0.8}],
            prompt_template="prompt")
        run_id = run["run"]["id"]
        sid = run["suggestions"][0]["id"]
        ref_id = ai.confirm_suggestion(p, sid)["reference"]["id"]

        audit.undo_last(p)  # confirm
        s = ai.get_suggestion(p, sid)
        assert s["status"] == "suggested" and s["coding_reference_id"] is None
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 0

        audit.undo_last(p)  # ai.run
        assert p.scalar("SELECT COUNT(*) FROM ai_runs") == 0
        assert p.scalar("SELECT COUNT(*) FROM ai_suggestions") == 0
        assert p.scalar("SELECT COUNT(*) FROM ai_grounding_checks") == 0
        assert p.scalar("SELECT COUNT(*) FROM items WHERE id = ?",
                        (src["item_id"],)) == 1

        audit.undo_last(p)  # source.create
        assert p.scalar("SELECT COUNT(*) FROM items WHERE id = ?",
                        (src["item_id"],)) == 0

        audit.redo_last(p)  # source.create
        assert p.scalar("SELECT COUNT(*) FROM items WHERE id = ?",
                        (src["item_id"],)) == 1
        audit.redo_last(p)  # ai.run (restores original rows, no provider call)
        r = ai.get_run(p, run_id)
        assert r["id"] == run_id and r["source_id"] == src["item_id"]
        assert isinstance(r["output"], list) and len(r["output"]) == 1
        s = ai.get_suggestion(p, sid)
        assert s["id"] == sid and s["status"] == "suggested"
        assert s["confidence"] == 0.8
        assert p.scalar(
            "SELECT COUNT(*) FROM ai_grounding_checks WHERE suggestion_id = ?",
            (sid,)) == 1
        audit.redo_last(p)  # confirm
        s = ai.get_suggestion(p, sid)
        assert s["status"] == "confirmed" and s["coding_reference_id"] == ref_id
        assert p.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE id = ?",
            (ref_id,)) == 1
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_new_ai_run_after_undo_restore_discards_stale_redo(tmp_path):
    from qualix.services import items

    p = Project.create(tmp_path / "redo-stack.qlx", "Redo Stack")
    try:
        code = coding.create_code(p, "A")
        src = sources.add_text(p, "Doc", "alpha beta")
        run_a = ai.run_fake_suggestions(p, src["item_id"], suggestions=[
            {"code_id": code["id"], "quote": "alpha"}])
        sid_a = run_a["suggestions"][0]["id"]
        ref_a = ai.confirm_suggestion(p, sid_a)["reference"]["id"]

        items.delete(p, src["item_id"])
        audit.undo_last(p)  # undo delete restores A and avoids emptying the redo stack
        assert ai.get_suggestion(p, sid_a)["status"] == "confirmed"
        assert p.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE id = ?",
            (ref_a,)) == 1

        run_b = ai.run_fake_suggestions(p, src["item_id"], suggestions=[
            {"code_id": code["id"], "quote": "beta"}])
        sid_b = run_b["suggestions"][0]["id"]
        run_b_id = run_b["run"]["id"]
        # The new AI run is a mutation and must discard the undone delete.
        assert audit.redo_last(p)["redone"] is False
        assert ai.get_suggestion(p, sid_a)["status"] == "confirmed"
        assert ai.get_suggestion(p, sid_b)["status"] == "suggested"
        assert p.scalar("SELECT COUNT(*) FROM ai_suggestions") == 2
        assert p.scalar(
            "SELECT COUNT(*) FROM ai_grounding_checks") == 2
        assert p.scalar("SELECT source_id FROM ai_runs WHERE id = ?",
                        (run_b_id,)) == src["item_id"]
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_ai_decision_events_record_before_after_user_time_note_and_reference(proj):
    import json

    uid = proj.scalar("SELECT id FROM users LIMIT 1")
    src = sources.add_text(proj, "Doc", "I love fishing.")
    code = coding.create_code(proj, "Fishing")
    run = ai.run_fake_suggestions(proj, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "fishing"}])
    sid = run["suggestions"][0]["id"]

    def events(event_type):
        out = []
        for event in audit.history(proj, limit=100):
            if event["event_type"] != event_type:
                continue
            detail = event["detail"]
            if isinstance(detail, str):
                detail = json.loads(detail)
            out.append(detail)
        return out

    ref_id = ai.confirm_suggestion(
        proj, sid, user_id=uid, note="accepted")["reference"]["id"]
    confirmed = events("ai.suggestion_confirmed")[-1]
    assert confirmed["from_status"] == "suggested"
    assert confirmed["to_status"] == "confirmed"
    assert confirmed["decided_by"] == uid and confirmed["decided_at"]
    assert confirmed["note"] == "accepted"
    assert confirmed["decision_note"] == "accepted"
    assert confirmed["reference_id"] == ref_id

    ai.dispute_suggestion(proj, sid, user_id=uid, note="needs review")
    disputed = events("ai.suggestion_disputed")[-1]
    assert disputed["from_status"] == "confirmed"
    assert disputed["to_status"] == "disputed"
    assert disputed["decided_by"] == uid and disputed["decided_at"]
    assert disputed["note"] == "needs review"
    assert disputed["reference_id"] == ref_id

    ai.reject_suggestion(proj, sid, user_id=uid, note="no")
    rejected = events("ai.suggestion_rejected")[-1]
    assert rejected["from_status"] == "disputed"
    assert rejected["to_status"] == "rejected"
    assert rejected["decided_by"] == uid and rejected["decided_at"]
    assert rejected["note"] == "no"
    assert rejected["retracted_reference_id"] == ref_id
    assert proj.self_check()["ok"] is True


def test_force_edit_keeps_unchanged_quote_when_both_ends_change(proj):
    src = sources.add_text(proj, "Doc", "left alpha right")
    code = coding.create_code(proj, "Alpha")
    run = ai.run_fake_suggestions(proj, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "alpha"}])
    sid = run["suggestions"][0]["id"]
    ref_id = ai.confirm_suggestion(proj, sid)["reference"]["id"]

    sources.update_text(proj, src["item_id"], "LEFT alpha RIGHT", force=True)
    s = ai.get_suggestion(proj, sid)
    assert s["status"] == "confirmed" and s["coding_reference_id"] == ref_id
    ref = coding.get_reference(proj, ref_id)
    assert coding.coded_text(proj, ref) == "alpha"
    assert (ref["start_x"], ref["length_x"]) == (5, 5)
    assert proj.self_check()["ok"] is True

    audit.undo_last(proj)
    assert ai.get_suggestion(proj, sid)["status"] == "confirmed"
    assert coding.coded_text(proj, coding.get_reference(proj, ref_id)) == "alpha"
    audit.redo_last(proj)
    assert coding.coded_text(proj, coding.get_reference(proj, ref_id)) == "alpha"
    assert proj.self_check()["ok"] is True


def test_self_check_validates_ai_index_predicate_fks_and_runtime_columns(tmp_path):
    from qualix import db

    base = tmp_path / "base.qlx"
    p = Project.create(base, "Base")
    sources.add_text(p, "Doc", "alpha beta")
    coding.create_code(p, "A")
    p.close()
    target = tmp_path / "target.qlx"

    wrong_idx = tmp_path / "wrong-index.qlx"
    _copy_db(base, wrong_idx)
    conn = sqlite3.connect(wrong_idx)
    conn.executescript(
        "DROP INDEX idx_ref_ai_suggestion; "
        "CREATE INDEX idx_ref_ai_suggestion ON coding_references(code_id);")
    conn.commit()
    conn.close()
    p = Project.open(wrong_idx)
    try:
        chk = p.self_check()
        assert chk["ok"] is False and chk["ai_consistency_ok"] is False
        assert "invalid_ai_index" in {
            e["code"] for e in chk["ai_consistency_errors"]}
    finally:
        p.close()
    with pytest.raises(ValueError, match="AI consistency"):
        db.restore_backup(wrong_idx, target, overwrite=True)
    assert not target.exists()

    wrong_fk = tmp_path / "wrong-fk.qlx"
    _copy_db(base, wrong_fk)
    conn = sqlite3.connect(wrong_fk)
    conn.execute("PRAGMA foreign_keys = OFF")
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='ai_suggestions'"
    ).fetchone()
    ddl = row[0].replace(
        "REFERENCES coding_references(id) ON DELETE SET NULL",
        "REFERENCES coding_references(id) ON DELETE CASCADE")
    assert ddl != row[0]
    ddl_new = ddl.replace("CREATE TABLE ai_suggestions",
                          "CREATE TABLE ai_suggestions_new", 1)
    conn.executescript(
        ddl_new + ";\n"
        "INSERT INTO ai_suggestions_new SELECT * FROM ai_suggestions;\n"
        "DROP TABLE ai_suggestions;\n"
        "ALTER TABLE ai_suggestions_new RENAME TO ai_suggestions;\n"
        "CREATE INDEX idx_ai_suggestions_source "
        "ON ai_suggestions(source_id, status);\n"
        "CREATE INDEX idx_ai_suggestions_run ON ai_suggestions(run_id);\n")
    conn.commit()
    conn.close()
    p = Project.open(wrong_fk)
    try:
        chk = p.self_check()
        assert chk["ok"] is False
        errs = chk["ai_consistency_errors"]
        assert any(e["code"] == "missing_foreign_key"
                   and "coding_reference_id" in e.get("detail", "") for e in errs)
    finally:
        p.close()
    with pytest.raises(ValueError, match="AI consistency"):
        db.restore_backup(wrong_fk, target, overwrite=True)
    assert not target.exists()

    missing_col = tmp_path / "missing-start-y.qlx"
    _copy_db(base, missing_col)
    conn = sqlite3.connect(missing_col)
    conn.execute("ALTER TABLE coding_references DROP COLUMN start_y")
    conn.commit()
    conn.close()
    p = Project.open(missing_col)
    try:
        chk = p.self_check()
        assert chk["ok"] is False
        assert "coding_references.start_y" in chk["missing_columns"]
    finally:
        p.close()
    with pytest.raises(ValueError, match="missing columns"):
        db.restore_backup(missing_col, target, overwrite=True)
    assert not target.exists()


def test_migration_rejects_incomplete_v2_projects_and_rolls_back(tmp_path):
    from qualix import db

    def downgrade(path):
        conn = sqlite3.connect(path)
        conn.executescript(
            "DROP INDEX idx_ref_ai_suggestion; "
            "DROP TABLE ai_grounding_checks; "
            "DROP TABLE ai_suggestions; "
            "DROP TABLE ai_runs; "
            "ALTER TABLE coding_references DROP COLUMN ai_suggestion_id; "
            "PRAGMA user_version = 2;")
        conn.commit()
        conn.close()

    # Missing a required base table.
    missing_table = tmp_path / "missing-table.qlx"
    p = Project.create(missing_table, "Missing Table")
    coding.create_code(p, "A")
    p.close()
    downgrade(missing_table)
    conn = sqlite3.connect(missing_table)
    conn.execute("DROP TABLE coding_references")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="migration produced an invalid project"):
        Project.open(missing_table)
    conn = sqlite3.connect(missing_table)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        for table in ("ai_runs", "ai_suggestions", "ai_grounding_checks"):
            assert conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,)).fetchone() is None
    finally:
        conn.close()

    # Missing a runtime-required column on coding_references.
    missing_col = tmp_path / "missing-col-v2.qlx"
    p = Project.create(missing_col, "Missing Column")
    src = sources.add_text(p, "Doc", "alpha")
    code = coding.create_code(p, "A")
    coding.code_span(p, code["id"], src["item_id"], 0, 5)
    p.close()
    downgrade(missing_col)
    conn = sqlite3.connect(missing_col)
    conn.execute("ALTER TABLE coding_references DROP COLUMN start_y")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="migration produced an invalid project"):
        Project.open(missing_col)
    conn = sqlite3.connect(missing_col)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ai_runs'"
        ).fetchone() is None
    finally:
        conn.close()
    assert (tmp_path / "missing-col-v2.qlx.v2.bak").is_file()
    assert db.SCHEMA_VERSION == 5


def test_self_check_catches_ai_evidence_run_and_grounding_inconsistencies(tmp_path):
    base = tmp_path / "ai-base.qlx"
    p = Project.create(base, "AI Base")
    src = sources.add_text(p, "Doc", "alpha beta gamma")
    code = coding.create_code(p, "A")
    region = sources.add_region(p, src["item_id"], "bravo",
                                start_x=6, length_x=5)
    run = ai.run_fake_suggestions(p, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "alpha"}])
    run_id = run["run"]["id"]
    sid = run["suggestions"][0]["id"]
    ref_id = ai.confirm_suggestion(p, sid)["reference"]["id"]
    p.close()

    cases = [
        ("run-source", [
            ("UPDATE ai_runs SET source_id = NULL WHERE id = ?", (run_id,)),
        ], "ai_run_mismatch"),
        ("run-hash", [
            ("UPDATE ai_runs SET source_hash = 'deadbeef' WHERE id = ?",
             (run_id,)),
        ], "ai_run_mismatch"),
        ("grounding", [
            ("DELETE FROM ai_grounding_checks WHERE suggestion_id = ?", (sid,)),
        ], "missing_grounding_check"),
        ("region", [
            ("UPDATE coding_references SET region_id = ? WHERE id = ?",
             (region["id"], ref_id)),
        ], "ai_reference_region_bound"),
        ("negative", [
            ("UPDATE ai_suggestions SET start_x = -1, length_x = 5 WHERE id = ?",
             (sid,)),
            ("UPDATE coding_references SET start_x = -1, length_x = 5 WHERE id = ?",
             (ref_id,)),
        ], "ai_reference_quote_mismatch"),
        ("overflow", [
            ("UPDATE ai_suggestions SET start_x = 0, length_x = 9999 WHERE id = ?",
             (sid,)),
            ("UPDATE coding_references SET start_x = 0, length_x = 9999 WHERE id = ?",
             (ref_id,)),
        ], "ai_reference_quote_mismatch"),
        ("nonnumeric", [
            ("UPDATE ai_suggestions SET start_x = 'abc' WHERE id = ?", (sid,)),
            ("UPDATE coding_references SET start_x = 'abc' WHERE id = ?",
             (ref_id,)),
        ], "ai_reference_invalid_coordinates"),
    ]
    for name, statements, expected in cases:
        path = tmp_path / f"{name}.qlx"
        _copy_db(base, path)
        conn = sqlite3.connect(path)
        try:
            for sql, params in statements:
                conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()
        p = Project.open(path)
        try:
            chk = p.self_check()
            assert chk["ok"] is False, name
            codes = {e["code"] for e in chk["ai_consistency_errors"]}
            assert expected in codes, (name, chk["ai_consistency_errors"])
        finally:
            p.close()


def test_web_strict_ai_and_source_field_validation(tmp_path):
    path = tmp_path / "strict-web.qlx"
    p = Project.create(path, "Strict Web")
    src = sources.add_text(p, "Doc", "alpha beta gamma")
    code = coding.create_code(p, "Alpha")
    p.close()
    client = TestClient(create_app(path))
    headers = {"content-type": "application/json"}

    for bad in (None, False, {}, [1], "bogus", 10 ** 400):
        r = client.post("/api/v1/ai/runs", json={
            "source_id": src["item_id"],
            "suggestions": [
                {"code_id": code["id"], "quote": "alpha", "confidence": bad}],
        })
        assert r.status_code == 400, (bad, r.text)
        assert "confidence" in r.json()["error"]
    assert client.get("/api/v1/ai/runs").json()["runs"] == []
    assert client.get("/api/v1/ai/suggestions").json()["suggestions"] == []
    assert client.post("/api/v1/ai/runs", json={
        "source_id": None, "suggestions": []}).status_code == 400
    assert client.post("/api/v1/ai/runs", json={
        "source_id": src["item_id"], "suggestions": None}).status_code == 400
    assert client.post("/api/v1/ai/runs", json={
        "source_id": src["item_id"], "params": None}).status_code == 400

    r = client.post("/api/v1/ai/runs", json={
        "source_id": src["item_id"],
        "suggestions": [
            {"code_id": code["id"], "quote": "alpha", "confidence": 0.5}],
        "params": {"temperature": 0}})
    assert r.status_code == 200, r.text
    sid = r.json()["suggestions"][0]["id"]
    for content in ("   ", "{"):
        r = client.post(f"/api/v1/ai/suggestions/{sid}/confirm",
                        content=content, headers=headers)
        assert r.status_code == 400
    for payload in ({"note": None}, {"user_id": None}, {"note": False}):
        r = client.post(f"/api/v1/ai/suggestions/{sid}/confirm", json=payload)
        assert r.status_code == 400
    s = client.get("/api/v1/ai/suggestions", params={
        "source_id": src["item_id"]}).json()["suggestions"][0]
    assert s["status"] == "suggested" and s["decision_note"] == ""

    r = client.post(f"/api/v1/ai/suggestions/{sid}/confirm", json={"note": "ok"})
    assert r.status_code == 200, r.text
    detail = client.get(f"/api/v1/sources/{src['item_id']}").json()
    assert len(detail["references"]) == 1
    for payload in (
        {"text": 123},
        {"text": False, "force": True},
        {"text": "changed", "force": "true"},
        {"text": "changed", "force": None},
        {"text": None},
        {"force": "true"},
        {"force": 1},
        {"force": None},
    ):
        r = client.patch(f"/api/v1/sources/{src['item_id']}", json=payload)
        assert r.status_code == 400, (payload, r.text)
    detail = client.get(f"/api/v1/sources/{src['item_id']}").json()
    assert detail["source"]["plain_text"] == "alpha beta gamma"
    assert len(detail["references"]) == 1
    assert detail["references"][0]["coded_text"] == "alpha"
    s = client.get("/api/v1/ai/suggestions", params={
        "source_id": src["item_id"]}).json()["suggestions"][0]
    assert s["status"] == "confirmed"
    r = client.patch(f"/api/v1/sources/{src['item_id']}",
                     json={"text": "alpha beta gamma", "force": False})
    assert r.status_code == 200


def test_qdpx_roundtrip_preserves_ai_provenance_via_extension(tmp_path):
    from qualix.services import qdpx

    src_path = tmp_path / "ai-export.qlx"
    p = Project.create(src_path, "AI Export")
    src = sources.add_text(p, "Doc", "I love fishing.")
    code = coding.create_code(p, "Fishing")
    run = ai.run_fake_suggestions(p, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "fishing"}])
    sid = run["suggestions"][0]["id"]
    ai.confirm_suggestion(p, sid)
    report = qdpx.export_loss_report(p)
    by_entity = {item["entity"]: item["count"] for item in report["items"]}
    assert by_entity["ai_runs"] == 1
    assert by_entity["ai_suggestions"] == 1
    by_disposition = {item["entity"]: item["disposition"]
                      for item in report["items"]}
    assert by_disposition["ai_runs"] == "preserved_extension"
    assert by_disposition["ai_suggestions"] == "preserved_extension"
    out = tmp_path / "ai-export.qdpx"
    qdpx.export_qdpx(p, out)
    p.close()

    dst_path = tmp_path / "ai-import.qlx"
    dst = Project.create(dst_path, "AI Import")
    try:
        qdpx.import_qdpx(dst, out)
        assert dst.scalar("SELECT COUNT(*) FROM coding_references") == 1
        assert dst.scalar(
            "SELECT COUNT(*) FROM coding_references "
            "WHERE ai_suggestion_id IS NOT NULL") == 1
        assert dst.scalar("SELECT COUNT(*) FROM ai_runs") == 1
        assert dst.scalar("SELECT COUNT(*) FROM ai_suggestions") == 1
        assert dst.self_check()["ok"] is True
        audit.undo_last(dst)  # whole import command group
        assert dst.scalar("SELECT COUNT(*) FROM coding_references") == 0
        assert dst.scalar("SELECT COUNT(*) FROM ai_runs") == 0
        assert dst.scalar("SELECT COUNT(*) FROM ai_suggestions") == 0
        audit.redo_last(dst)
        assert dst.scalar("SELECT COUNT(*) FROM coding_references") == 1
        assert dst.scalar("SELECT COUNT(*) FROM ai_runs") == 1
        assert dst.scalar("SELECT COUNT(*) FROM ai_suggestions") == 1
        assert dst.self_check()["ok"] is True
        assert audit.verify_chain(dst)["ok"] is True
    finally:
        dst.close()


def test_randomized_ai_workflow_invariants(tmp_path):
    import random

    from qualix.services import items

    rng = random.Random(20261222)
    expected_errors = (ConflictError, ValueError, KeyError, PermissionError)
    seen: set[str] = set()
    actions = [
        "source", "code", "run", "confirm", "dispute", "reject", "edit",
        "delete_code", "delete_source", "undo", "redo",
    ]
    for seed in range(100):
        p = Project.create(tmp_path / f"fuzz-{seed}.qlx", f"Fuzz {seed}")
        try:
            sources.add_text(p, "Base", "base alpha beta gamma")
            coding.create_code(p, "BaseCode")
            for step in range(30):
                action = rng.choice(actions)
                try:
                    if action == "source":
                        sources.add_text(
                            p, f"S{seed}-{step}",
                            f"text{step} alpha{step} beta{step} gamma{step}")
                        seen.add(action)
                    elif action == "code":
                        coding.create_code(p, f"C{seed}-{step}")
                        seen.add(action)
                    elif action == "run":
                        srcs = [dict(r) for r in p.query(
                            "SELECT s.item_id, s.plain_text FROM sources s "
                            "JOIN items i ON i.id = s.item_id")]
                        codes = [r["id"] for r in p.query(
                            "SELECT id FROM items WHERE type = 'code'")]
                        if srcs and codes:
                            src = rng.choice(srcs)
                            words = [w for w in src["plain_text"].split() if w]
                            if words:
                                ai.run_fake_suggestions(
                                    p, src["item_id"], suggestions=[{
                                        "code_id": rng.choice(codes),
                                        "quote": rng.choice(words),
                                    }])
                                seen.add(action)
                    elif action == "confirm":
                        sugs = [s for s in ai.list_suggestions(
                            p, status="suggested") if s.get("grounded")]
                        if sugs:
                            ai.confirm_suggestion(p, rng.choice(sugs)["id"])
                            seen.add(action)
                    elif action == "dispute":
                        cands = (ai.list_suggestions(p, status="suggested")
                                 + ai.list_suggestions(p, status="confirmed"))
                        if cands:
                            ai.dispute_suggestion(p, rng.choice(cands)["id"])
                            seen.add(action)
                    elif action == "reject":
                        cands = (ai.list_suggestions(p, status="suggested")
                                 + ai.list_suggestions(p, status="disputed"))
                        if cands:
                            ai.reject_suggestion(p, rng.choice(cands)["id"])
                            seen.add(action)
                    elif action == "edit":
                        srcs = [r["item_id"] for r in p.query(
                            "SELECT item_id FROM sources")]
                        if srcs:
                            sid = rng.choice(srcs)
                            old = sources.get_text(p, sid) or "text"
                            mode = rng.choice(["append", "prepend", "both"])
                            if mode == "append":
                                new = old + f" tail{seed}-{step}"
                            elif mode == "prepend":
                                new = f"head{seed}-{step} " + old
                            else:
                                new = f"H{seed}-{step} {old} T{seed}-{step}"
                            sources.update_text(p, sid, new, force=True)
                            seen.add(action)
                    elif action == "delete_code":
                        codes = [r["id"] for r in p.query(
                            "SELECT id FROM items WHERE type = 'code'")]
                        if codes:
                            items.delete(p, rng.choice(codes))
                            seen.add(action)
                    elif action == "delete_source":
                        srcs = [r["item_id"] for r in p.query(
                            "SELECT item_id FROM sources")]
                        if srcs:
                            items.delete(p, rng.choice(srcs))
                            seen.add(action)
                    elif action == "undo":
                        if audit.undo_last(p)["undone"]:
                            seen.add(action)
                    else:
                        if audit.redo_last(p)["redone"]:
                            seen.add(action)
                except expected_errors:
                    pass
                chk = p.self_check()
                assert chk["ok"] is True, (seed, step, action, chk)
                assert audit.verify_chain(p)["ok"] is True, (seed, step, action)
                assert not p.conn.in_transaction, (seed, step, action)
        finally:
            p.close()
    assert set(actions) <= seen, (set(actions) - seen)


def test_classic_ui_exposes_ai_review_workspace(tmp_path):
    path = tmp_path / "ai-ui.qlx"
    Project.create(path, "AI UI").close()
    client = TestClient(create_app(path))
    html = client.get("/").text
    assert 'id="view-ai"' in html
    assert 'data-view="ai"' in html
    assert "Review grounded AI suggestions" in html
    js = client.get("/static/app.js").text
    assert "loadAIReview" in js and "aiDecision" in js
    assert "Confirm coding" in js and "Download .md" in js
    assert "previewAIProviderRun" in js and "runAIProvider" in js
    assert "AbortController" in js and "aiPreviewSeq" in js
    assert "cancelAIProviderRun" in js and "idempotency_key" in js
    assert "request_id" in js and "setAIProviderRunning" in js
    assert 'id="ai-provider-form"' in html and "Preview data to send" in html
    assert 'aria-expanded="false"' in html and 'aria-controls="ai-provider-form"' in html
    assert 'role="status"' in html and 'id="ai-run-cancel"' in html
    assert 'id="report-export-btn"' in html and 'id="report-format"' in html
    assert "exportReport" in js and "/api/exports" in js
    css = client.get("/static/style.css").text
    assert ".ai-card" in css and ".ai-context mark" in css
    assert ".ai-consent-box" in css


def test_legacy_untracked_ai_run_survives_source_undo_redo(proj):
    code = coding.create_code(proj, "A")
    src = sources.add_text(proj, "Doc", "alpha beta")
    run = ai.run_fake_suggestions(proj, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "alpha"}])
    run_id = run["run"]["id"]
    sid = run["suggestions"][0]["id"]
    # Simulate an old v3 project where the run was only in event_log, not the
    # command journal (remove the modern ai.run command row).
    proj.execute("DELETE FROM command_journal WHERE command_type = 'ai.run'")
    proj.commit()
    assert proj.scalar(
        "SELECT command_type FROM command_journal WHERE status = 'applied' "
        "ORDER BY seq DESC LIMIT 1") == "source.create"

    audit.undo_last(proj)  # legacy source.create inverse deletes the source
    assert proj.query_one("SELECT 1 FROM items WHERE id = ?",
                          (src["item_id"],)) is None
    assert proj.scalar("SELECT COUNT(*) FROM ai_suggestions") == 0
    assert proj.scalar("SELECT COUNT(*) FROM ai_grounding_checks") == 0
    assert proj.query_one(
        "SELECT source_id FROM ai_runs WHERE id = ?", (run_id,))["source_id"] is None
    assert proj.self_check()["ok"] is True

    audit.redo_last(proj)  # forward was augmented with the cascaded rows
    assert proj.query_one("SELECT 1 FROM items WHERE id = ?",
                          (src["item_id"],)) is not None
    assert proj.query_one(
        "SELECT source_id FROM ai_runs WHERE id = ?", (run_id,))["source_id"] == src["item_id"]
    s = ai.get_suggestion(proj, sid)
    assert s["status"] == "suggested"
    assert proj.scalar(
        "SELECT COUNT(*) FROM ai_grounding_checks WHERE suggestion_id = ?",
        (sid,)) == 1
    assert proj.self_check()["ok"] is True
    assert audit.verify_chain(proj)["ok"] is True


def test_delete_code_pauses_suggested_and_preserves_rejected_states(proj, monkeypatch):
    from qualix.services import items

    src = sources.add_text(proj, "Doc", "alpha beta gamma delta")
    code = coding.create_code(proj, "A")
    run = ai.run_fake_suggestions(proj, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "alpha"},
        {"code_id": code["id"], "quote": "beta"},
        {"code_id": code["id"], "quote": "gamma"},
        {"code_id": code["id"], "quote": "delta"},
    ])
    s_alpha, s_beta, s_gamma, s_delta = [
        s["id"] for s in run["suggestions"]]
    ref_id = ai.confirm_suggestion(proj, s_alpha, note="keep")["reference"]["id"]
    ai.dispute_suggestion(proj, s_gamma, note="check")
    ai.reject_suggestion(proj, s_delta, note="no")

    seen_in_tx = []
    orig_snapshot = items._delete_snapshot

    def spy(project, ids):
        seen_in_tx.append(project.conn.in_transaction)
        return orig_snapshot(project, ids)

    monkeypatch.setattr(items, "_delete_snapshot", spy)
    items.delete(proj, code["id"])
    assert seen_in_tx == [True]
    expected = {
        s_alpha: ("stale", "keep"),
        s_beta: ("stale", ""),
        s_gamma: ("stale", "check"),
        s_delta: ("rejected", "no"),
    }
    for sid, (status, note) in expected.items():
        s = ai.get_suggestion(proj, sid)
        assert s["status"] == status
        assert s["coding_reference_id"] is None and s["code_id"] is None
        assert s["decision_note"] == note
    assert proj.scalar("SELECT COUNT(*) FROM coding_references") == 0
    assert proj.self_check()["ok"] is True

    audit.undo_last(proj)
    s = ai.get_suggestion(proj, s_alpha)
    assert s["status"] == "confirmed" and s["code_id"] == code["id"]
    assert s["coding_reference_id"] == ref_id
    assert ai.get_suggestion(proj, s_beta)["status"] == "suggested"
    assert ai.get_suggestion(proj, s_gamma)["status"] == "disputed"
    assert ai.get_suggestion(proj, s_delta)["status"] == "rejected"
    for sid in expected:
        assert ai.get_suggestion(proj, sid)["code_id"] == code["id"]
    assert proj.self_check()["ok"] is True

    audit.redo_last(proj)
    for sid, (status, note) in expected.items():
        s = ai.get_suggestion(proj, sid)
        assert s["status"] == status and s["decision_note"] == note
        assert s["coding_reference_id"] is None and s["code_id"] is None
    assert proj.self_check()["ok"] is True
    assert audit.verify_chain(proj)["ok"] is True


def test_delete_failure_rolls_back_transaction_and_preserves_data(proj):
    from qualix.services import items

    src = sources.add_text(proj, "Doc", "I love fishing.")
    code = coding.create_code(proj, "Fishing")
    run = ai.run_fake_suggestions(proj, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "fishing"}])
    sid = run["suggestions"][0]["id"]
    ref_id = ai.confirm_suggestion(proj, sid)["reference"]["id"]
    proj.execute(
        "CREATE TRIGGER fail_stale BEFORE UPDATE OF status ON ai_suggestions "
        "WHEN NEW.status = 'stale' BEGIN "
        "SELECT RAISE(ABORT, 'stale failed'); END")
    proj.commit()
    with pytest.raises(sqlite3.DatabaseError, match="stale failed"):
        items.delete(proj, code["id"])
    assert proj.conn.in_transaction is False
    assert proj.query_one("SELECT 1 FROM items WHERE id = ?", (code["id"],))
    assert proj.query_one("SELECT 1 FROM items WHERE id = ?", (src["item_id"],))
    assert coding.get_reference(proj, ref_id) is not None
    s = ai.get_suggestion(proj, sid)
    assert s["status"] == "confirmed" and s["code_id"] == code["id"]
    assert proj.scalar(
        "SELECT COUNT(*) FROM command_journal WHERE command_type = 'item.delete'") == 0
    proj.execute("DROP TRIGGER fail_stale")
    proj.commit()
    other = coding.create_code(proj, "Other")
    assert proj.query_one("SELECT 1 FROM items WHERE id = ?", (code["id"],))
    assert other["id"]
    assert proj.self_check()["ok"] is True
    assert audit.verify_chain(proj)["ok"] is True


def test_confirm_ignore_trigger_rolls_back_reference_and_checks_rowcount(proj):
    src = sources.add_text(proj, "Doc", "I love fishing.")
    code = coding.create_code(proj, "Fishing")
    run = ai.run_fake_suggestions(proj, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "fishing"}])
    sid = run["suggestions"][0]["id"]
    proj.execute(
        "CREATE TRIGGER ignore_confirm BEFORE UPDATE OF status ON ai_suggestions "
        "WHEN NEW.status = 'confirmed' BEGIN SELECT RAISE(IGNORE); END")
    proj.commit()
    with pytest.raises(ConflictError, match="did not apply"):
        ai.confirm_suggestion(proj, sid)
    assert proj.scalar("SELECT COUNT(*) FROM coding_references") == 0
    assert ai.get_suggestion(proj, sid)["status"] == "suggested"
    assert proj.scalar(
        "SELECT COUNT(*) FROM command_journal WHERE command_type = 'ai.confirm'") == 0
    proj.execute("DROP TRIGGER ignore_confirm")
    proj.commit()
    assert proj.self_check()["ok"] is True
    assert audit.verify_chain(proj)["ok"] is True


def test_confirm_decision_time_matches_suggestion_row(proj, monkeypatch):
    import json

    src = sources.add_text(proj, "Doc", "I love fishing.")
    code = coding.create_code(proj, "Fishing")
    run = ai.run_fake_suggestions(proj, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "fishing"}])
    sid = run["suggestions"][0]["id"]
    fixed = "2026-01-01T00:00:00Z"
    monkeypatch.setattr(ai, "utcnow", lambda: fixed)
    monkeypatch.setattr(coding, "utcnow", lambda: "2026-01-01T00:00:01Z")
    ai.confirm_suggestion(proj, sid)
    s = ai.get_suggestion(proj, sid)
    assert s["decided_at"] == fixed
    event = [e for e in audit.history(proj, limit=100)
             if e["event_type"] == "ai.suggestion_confirmed"][-1]
    detail = event["detail"]
    if isinstance(detail, str):
        detail = json.loads(detail)
    assert detail["decided_at"] == fixed


def test_self_check_rejects_bad_ai_index_and_fk_constraints(tmp_path):
    from qualix import db

    base = tmp_path / "fk-base.qlx"
    p = Project.create(base, "FK Base")
    sources.add_text(p, "Doc", "alpha beta")
    coding.create_code(p, "A")
    p.close()
    target = tmp_path / "fk-target.qlx"

    def check_invalid(path, expected_parts):
        p = Project.open(path)
        try:
            chk = p.self_check()
            assert chk["ok"] is False
            errs = chk["ai_consistency_errors"]
            texts = [str(e) for e in errs]
            for part in expected_parts:
                assert any(part in text for text in texts), (part, texts)
        finally:
            p.close()
        with pytest.raises(ValueError, match="AI consistency"):
            db.restore_backup(path, target, overwrite=True)
        assert not target.exists()

    # Same-named unique index with an extra predicate term.
    pred = tmp_path / "bad-predicate.qlx"
    _copy_db(base, pred)
    conn = sqlite3.connect(pred)
    conn.executescript(
        "DROP INDEX idx_ref_ai_suggestion; "
        "CREATE UNIQUE INDEX idx_ref_ai_suggestion "
        "ON coding_references(ai_suggestion_id) "
        "WHERE ai_suggestion_id IS NOT NULL AND 0;")
    conn.commit()
    conn.close()
    check_invalid(pred, ["invalid_ai_index", "AND 0"])

    # Expression key added to the unique index.
    expr = tmp_path / "bad-expr-index.qlx"
    _copy_db(base, expr)
    conn = sqlite3.connect(expr)
    conn.executescript(
        "DROP INDEX idx_ref_ai_suggestion; "
        "CREATE UNIQUE INDEX idx_ref_ai_suggestion "
        "ON coding_references(ai_suggestion_id, lower(id)) "
        "WHERE ai_suggestion_id IS NOT NULL;")
    conn.commit()
    conn.close()
    check_invalid(expr, ["invalid_ai_index"])

    def rebuild(conn, table, transform):
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
            (table,)).fetchone()
        ddl = transform(row[0])
        new_ddl = ddl.replace(f"CREATE TABLE {table}",
                              f"CREATE TABLE {table}_new", 1)
        cols = [r[1] for r in conn.execute(
            f"PRAGMA table_info('{table}')").fetchall()]
        col_list = ",".join(cols)
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(new_ddl)
        conn.execute(
            f"INSERT INTO {table}_new ({col_list}) SELECT {col_list} FROM {table}")
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"ALTER TABLE {table}_new RENAME TO {table}")

    # Conflicting extra ON DELETE CASCADE on ai_suggestions.coding_reference_id.
    extra_fk = tmp_path / "extra-fk.qlx"
    _copy_db(base, extra_fk)
    conn = sqlite3.connect(extra_fk)
    try:
        def add_conflicting(ddl):
            idx = ddl.rfind(")")
            return (ddl[:idx] +
                    ",\n    FOREIGN KEY(coding_reference_id) "
                    "REFERENCES coding_references(id) ON DELETE CASCADE\n" +
                    ddl[idx:])
        rebuild(conn, "ai_suggestions", add_conflicting)
        conn.executescript(
            "CREATE INDEX idx_ai_suggestions_source "
            "ON ai_suggestions(source_id, status);"
            "CREATE INDEX idx_ai_suggestions_run ON ai_suggestions(run_id);")
        conn.commit()
    finally:
        conn.close()
    check_invalid(extra_fk, ["unexpected fk", "coding_reference_id", "CASCADE"])

    # Missing base FK coding_references.code_id -> items.id ON DELETE CASCADE.
    missing_fk = tmp_path / "missing-base-fk.qlx"
    _copy_db(base, missing_fk)
    conn = sqlite3.connect(missing_fk)
    try:
        def drop_code_fk(ddl):
            lines = []
            for line in ddl.splitlines():
                if line.lstrip().startswith("code_id"):
                    line = line.replace(
                        " REFERENCES items(id) ON DELETE CASCADE", "")
                lines.append(line)
            return "\n".join(lines)
        rebuild(conn, "coding_references", drop_code_fk)
        conn.executescript(
            "CREATE INDEX idx_ref_source ON coding_references(source_id, start_x);"
            "CREATE INDEX idx_ref_code ON coding_references(code_id);"
            "CREATE UNIQUE INDEX idx_ref_ai_suggestion "
            "ON coding_references(ai_suggestion_id) "
            "WHERE ai_suggestion_id IS NOT NULL;")
        conn.commit()
    finally:
        conn.close()
    check_invalid(missing_fk, ["fk:coding_references.code_id->items.id ON DELETE CASCADE"])


def test_self_check_rejects_non_integer_coordinate_storage_classes(tmp_path):
    base = tmp_path / "coord-base.qlx"
    p = Project.create(base, "Coord Base")
    src = sources.add_text(p, "Doc", "alpha beta")
    code = coding.create_code(p, "A")
    run = ai.run_fake_suggestions(p, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "alpha"},
        {"code_id": code["id"], "quote": "beta"},
    ])
    sid_ref, sid_open = [s["id"] for s in run["suggestions"]]
    ref_id = ai.confirm_suggestion(p, sid_ref)["reference"]["id"]
    p.close()

    cases = [
        ("ref-float-neg", [
            ("UPDATE coding_references SET start_x = -0.5 WHERE id = ?",
             (ref_id,)),
        ], "ai_reference_invalid_coordinates"),
        ("ref-float-pos", [
            ("UPDATE coding_references SET start_x = 0.5 WHERE id = ?",
             (ref_id,)),
        ], "ai_reference_invalid_coordinates"),
        ("ref-blob", [
            ("UPDATE coding_references SET start_x = X'30' WHERE id = ?",
             (ref_id,)),
        ], "ai_reference_invalid_coordinates"),
        ("ref-inf", [
            ("UPDATE coding_references SET start_x = 1e999 WHERE id = ?",
             (ref_id,)),
        ], "ai_reference_invalid_coordinates"),
        ("suggestion-float", [
            ("UPDATE ai_suggestions SET start_x = 0.5 WHERE id = ?",
             (sid_open,)),
        ], "ai_suggestion_invalid_coordinates"),
    ]
    for name, statements, expected in cases:
        path = tmp_path / f"{name}.qlx"
        _copy_db(base, path)
        conn = sqlite3.connect(path)
        try:
            for sql, params in statements:
                conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()
        p = Project.open(path)
        try:
            chk = p.self_check()
            assert chk["ok"] is False, name
            assert expected in {e["code"] for e in chk["ai_consistency_errors"]}, (
                name, chk["ai_consistency_errors"])
        finally:
            p.close()


def test_legacy_import_is_a_single_undoable_command(proj):
    from qualix.importers.legacy_project import import_legacy_export

    src = sources.add_text(proj, "Doc", "I love fishing.")
    code = coding.create_code(proj, "Fishing")
    run = ai.run_fake_suggestions(proj, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "fishing"}])
    sid = run["suggestions"][0]["id"]
    ref_id = ai.confirm_suggestion(proj, sid)["reference"]["id"]
    imported_id = "11111111-1111-1111-1111-111111111111"
    report = import_legacy_export(proj, {"items": [{
        "Id": imported_id, "TypeId": 16, "Name": "Imported Code"}]})
    assert report["codes"] == 1
    assert proj.query_one("SELECT 1 FROM items WHERE id = ?", (imported_id,))

    audit.undo_last(proj)  # must undo the legacy import, not the earlier ai.run
    assert proj.query_one(
        "SELECT 1 FROM items WHERE id = ?", (imported_id,)) is None
    assert ai.get_suggestion(proj, sid)["status"] == "confirmed"
    assert coding.get_reference(proj, ref_id) is not None
    assert proj.scalar("SELECT COUNT(*) FROM ai_runs") == 1
    assert proj.self_check()["ok"] is True

    audit.redo_last(proj)
    assert proj.query_one("SELECT 1 FROM items WHERE id = ?", (imported_id,))
    assert ai.get_suggestion(proj, sid)["status"] == "confirmed"
    assert proj.self_check()["ok"] is True
    assert audit.verify_chain(proj)["ok"] is True


def test_ai_run_rechecks_source_hash_inside_write_transaction(tmp_path):
    path = tmp_path / "provider-race.qlx"
    p = Project.create(path, "Provider Race")
    try:
        src = sources.add_text(p, "Doc", "alpha beta")
        code = coding.create_code(p, "A")

        class MutatingProvider(ai.FakeProvider):
            name = "mutating"
            model = "m"

            def suggest(self, context):
                conn = sqlite3.connect(path, timeout=5)
                try:
                    conn.execute(
                        "UPDATE sources SET plain_text = ? WHERE item_id = ?",
                        ("beta gamma", src["item_id"]))
                    conn.commit()
                finally:
                    conn.close()
                return [{"code_id": code["id"], "quote": "alpha"}]

        with pytest.raises(ConflictError, match="source text changed"):
            ai.run_fake_suggestions(
                p, src["item_id"], provider=MutatingProvider())
        assert p.scalar("SELECT COUNT(*) FROM ai_runs") == 0
        assert p.scalar("SELECT COUNT(*) FROM ai_suggestions") == 0
        assert p.scalar("SELECT COUNT(*) FROM ai_grounding_checks") == 0
        assert p.scalar(
            "SELECT COUNT(*) FROM command_journal WHERE command_type = 'ai.run'") == 0
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_open_readwrite_repairs_missing_legacy_v3_index(tmp_path):
    path = tmp_path / "legacy-v3-index.qlx"
    Project.create(path, "Legacy v3").close()
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        DROP INDEX idx_ref_ai_suggestion;
        DROP TRIGGER consent_tombstones_no_delete;
        DROP TRIGGER consent_tombstones_immutable;
        DROP TABLE source_consents;
        DROP TABLE consent_tombstones;
        DROP TABLE consent_records;
        PRAGMA user_version = 3;
        """
    )
    conn.commit()
    conn.close()
    p = Project.open(path)  # v3 -> v4 migration repairs the missing legacy index
    p.close()
    assert (tmp_path / "legacy-v3-index.qlx.v3.bak").is_file()
    conn = sqlite3.connect(path)
    try:
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' "
            "AND name='idx_ref_ai_suggestion'").fetchone() is not None
    finally:
        conn.close()
    p = Project.open(path, readonly=True)
    try:
        assert p.self_check()["ok"] is True
    finally:
        p.close()
