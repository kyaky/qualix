"""Regression tests for the 2026-12-24 Codex high audit (IP-15/CBOOK-11/12)."""

from __future__ import annotations

import json
import sqlite3
import uuid
import zipfile
from pathlib import Path

import pytest

from qualix.db import Project, new_id, restore_backup
from qualix.services import (ai, ai_autonomy, annotations, audit, codebook,
                             coding, items, mcp, privacy, qdpx, relations,
                             sources)


def _owner(p: Project) -> str:
    return p.scalar("SELECT id FROM users WHERE role='owner' LIMIT 1")


def _run_confirmed(p: Project, src_id: str, code_id: str, quote: str,
                   user_id: str, **run_kw) -> dict:
    run = ai.run_fake_suggestions(
        p, src_id, suggestions=[{"code_id": code_id, "quote": quote}],
        **run_kw)
    sid = run["suggestions"][0]["id"]
    ai.confirm_suggestion(p, sid, user_id=user_id)
    return {"run": run, "sid": sid}


def _extension(path: Path) -> dict:
    with zipfile.ZipFile(path) as zf:
        return json.loads(zf.read("qualix-extension.json"))


def _qde(path: Path) -> str:
    with zipfile.ZipFile(path) as zf:
        return zf.read("project.qde").decode("utf-8")


# -- DB restore / performance indexes -------------------------------------

def test_restore_accepts_valid_v5_backup_missing_perf_indexes(tmp_path):
    backup = tmp_path / "old-v5.qlx"
    p = Project.create(backup, "Old v5")
    sources.add_text(p, "Doc", "alpha beta")
    p.close()
    conn = sqlite3.connect(backup)
    conn.execute("DROP INDEX idx_ref_identity")
    conn.commit()
    conn.close()
    target = tmp_path / "restored.qlx"
    restore_backup(backup, target, overwrite=True)
    rp = Project.open(target)
    try:
        idx = {r["name"] for r in rp.query(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        assert "idx_ref_identity" in idx
        assert rp.self_check()["ok"] is True
    finally:
        rp.close()


# -- AI privacy / provenance / autonomy -----------------------------------

def test_ai_run_for_withdrawn_source_is_not_persisted_with_output(tmp_path):
    p = Project.create(tmp_path / "src.qlx", "Src")
    src = sources.add_text(p, "Interview", "Secret fishing passage here.")
    code = coding.create_code(p, "Fishing")
    _run_confirmed(p, src["item_id"], code["id"],
                   "Secret fishing passage", _owner(p))
    out = tmp_path / "ai.qdpx"
    qdpx.export_qdpx(p, out)
    p.close()
    # Destination has a tombstone for the source (withdrawn before re-import).
    dst = Project.create(tmp_path / "dst.qlx", "Dst")
    try:
        qdpx.import_qdpx(dst, out)
        new_src = dst.scalar("SELECT id FROM items WHERE type='source'")
        consent = privacy.create_consent(
            dst, participant_code="P01", purposes=["analysis"],
            source_ids=[new_src])
        privacy.withdraw_consent(dst, consent["id"])
        before_runs = dst.scalar("SELECT COUNT(*) FROM ai_runs")
        res = qdpx.import_qdpx(dst, out, merge=True)
        assert res["sources"] == 0
        assert dst.scalar("SELECT COUNT(*) FROM ai_runs") == before_runs
        blob = (json.dumps(dst.settings(), default=str)
                + str([tuple(r) for r in dst.query("SELECT * FROM ai_runs")]))
        assert "Secret fishing passage" not in blob
        assert any(x["entity"] in ("source:withdrawn_guid",
                                   "ai_run:unknown_source")
                   for x in res["losses"])
    finally:
        dst.close()


def test_masked_ai_provenance_remaps_offsets_and_quote(tmp_path):
    p = Project.create(tmp_path / "mask-ai.qlx", "MaskAI")
    src = sources.add_text(
        p, "Interview", "Email bob@example.com then fishing spot now.")
    code = coding.create_code(p, "Fishing")
    owner = _owner(p)
    r = _run_confirmed(p, src["item_id"], code["id"], "fishing spot", owner)
    out = tmp_path / "mask-ai.qdpx"
    qdpx.export_qdpx(p, out, redaction="masked")
    with zipfile.ZipFile(out) as zf:
        ext = json.loads(zf.read("qualix-extension.json"))
    assert ext["ai_suggestions"], "AI provenance should survive masked export"
    sug = ext["ai_suggestions"][0]
    assert "bob@example.com" not in sug["quote"]
    assert "fishing spot" in sug["quote"]
    assert "bob@example" not in json.dumps(ext)
    dst = Project.create(tmp_path / "mask-ai-dst.qlx", "D")
    try:
        counts = qdpx.import_qdpx(dst, out)
        assert counts["ai_suggestions"] == 1
        ref = dst.query_one("SELECT * FROM coding_references")
        assert ref["ai_suggestion_id"] is not None
        assert dst.self_check()["ok"] is True, dst.self_check()
    finally:
        dst.close()
        p.close()


def test_masked_metadata_and_region_keys_are_masked(tmp_path):
    p = Project.create(tmp_path / "keys.qlx", "Keys")
    src = sources.add_text(
        p, "Doc", "some text", metadata={"bob@example.com": "value",
                                         "author": "alice@example.com"})
    sources.add_region(p, src["item_id"], "some", length_x=4,
                       properties={"carol@example.com": "x"})
    out = tmp_path / "keys.qdpx"
    qdpx.export_qdpx(p, out, redaction="masked")
    with zipfile.ZipFile(out) as zf:
        ext = zf.read("qualix-extension.json")
        qde = zf.read("project.qde")
    for email in (b"bob@example.com", b"alice@example.com",
                  b"carol@example.com"):
        assert email not in ext and email not in qde
    p.close()


def test_masked_pdf_annotation_does_not_crash(tmp_path):
    p = Project.create(tmp_path / "pdf.qlx", "PDF")
    pdf = sources.add_text(p, "Paper", "Extracted text for annotation.",
                           subtype="pdf")
    annotations.create(p, pdf["item_id"], "note", start_x=0, length_x=9)
    out = tmp_path / "pdf.qdpx"
    qdpx.export_qdpx(p, out, redaction="masked")
    assert out.is_file()
    p.close()


def test_ai_provenance_matches_same_coder_not_identical_human_ref(tmp_path):
    p = Project.create(tmp_path / "coder.qlx", "Coder")
    src = sources.add_text(p, "Doc", "I love fishing today.")
    code = coding.create_code(p, "Fishing")
    owner = _owner(p)
    human_id = str(uuid.uuid4())
    p.execute(
        "INSERT INTO users(id,name,initials,role,created_at) VALUES (?,?,?,?,?)",
        (human_id, "Human Coder", "HC", "editor", "2026-01-01T00:00:00Z"))
    p.conn.commit()
    # Human codes the same span; AI codes it too and is confirmed by owner.
    coding.code_span(p, code["id"], src["item_id"], 7, 7, created_by=human_id)
    _run_confirmed(p, src["item_id"], code["id"], "fishing", owner)
    out = tmp_path / "coder.qdpx"
    qdpx.export_qdpx(p, out)
    dst = Project.create(tmp_path / "coder-dst.qlx", "D")
    try:
        qdpx.import_qdpx(dst, out)
        refs = [dict(r) for r in dst.query(
            "SELECT created_by, ai_suggestion_id FROM coding_references")]
        assert len(refs) == 2
        human = next(r for r in refs if r["created_by"] == human_id)
        ai_ref = next(r for r in refs if r["created_by"] == owner)
        assert human["ai_suggestion_id"] is None
        assert ai_ref["ai_suggestion_id"] is not None
        assert dst.self_check()["ok"] is True
    finally:
        dst.close()
        p.close()


def test_merge_rename_does_not_overwrite_original_ai_provenance(tmp_path):
    p = Project.create(tmp_path / "orig.qlx", "Orig")
    src = sources.add_text(p, "Doc", "I love fishing today.")
    code = coding.create_code(p, "Fishing")
    _run_confirmed(p, src["item_id"], code["id"], "fishing", _owner(p))
    out = tmp_path / "orig.qdpx"
    qdpx.export_qdpx(p, out)
    p.close()
    dst = Project.create(tmp_path / "rename.qlx", "Dst")
    try:
        qdpx.import_qdpx(dst, out)
        before_sug = {r["id"]: r["coding_reference_id"] for r in dst.query(
            "SELECT id, coding_reference_id FROM ai_suggestions")}
        before_refs = {r["id"]: r["ai_suggestion_id"] for r in dst.query(
            "SELECT id, ai_suggestion_id FROM coding_references")}
        before_runs = dst.scalar("SELECT COUNT(*) FROM ai_runs")
        res = qdpx.import_qdpx(dst, out, merge=True, duplicate_policy="rename")
        assert res["ai_suggestions"] == 1
        assert res["ai_runs"] == 1
        assert dst.scalar("SELECT COUNT(*) FROM ai_runs") == before_runs + 1
        for sid, rid in before_sug.items():
            row = dst.query_one(
                "SELECT coding_reference_id FROM ai_suggestions WHERE id = ?",
                (sid,))
            assert row["coding_reference_id"] == rid
        for rid, sid in before_refs.items():
            row = dst.query_one(
                "SELECT ai_suggestion_id FROM coding_references WHERE id = ?",
                (rid,))
            assert row["ai_suggestion_id"] == sid
        assert dst.self_check()["ok"] is True
    finally:
        dst.close()


def test_disputed_ai_suggestion_keeps_confirmation_history_roundtrip(tmp_path):
    p = Project.create(tmp_path / "disp.qlx", "Disp")
    src = sources.add_text(p, "Doc", "I love fishing today.")
    code = coding.create_code(p, "Fishing")
    owner = _owner(p)
    r = _run_confirmed(p, src["item_id"], code["id"], "fishing", owner)
    # Simulate an autonomy-confirmed decision (the confirmation provenance).
    settings = p.settings()
    log = list(settings.get("ai_decisions") or [])
    log.append({"decision_id": new_id(), "suggestion_id": r["sid"],
                "run_id": r["run"]["run"]["id"], "source_id": src["item_id"],
                "code_id": code["id"], "decision_source": "autonomy",
                "decision": "confirmed", "at": "2026-01-01T00:00:00Z",
                "decided_by": owner})
    p.update_settings(ai_decisions=log)
    ai.dispute_suggestion(p, r["sid"], user_id=owner, note="Human disagrees")
    out = tmp_path / "disp.qdpx"
    qdpx.export_qdpx(p, out)
    dst = Project.create(tmp_path / "disp-dst.qlx", "D")
    try:
        qdpx.import_qdpx(dst, out)
        stmt = ai.use_statement(dst)
        assert stmt["confirmed_by_autonomy"] == 1
        assert stmt["confirmed_by_human"] == 0
        assert stmt["human_confirmed_only"] is False
    finally:
        dst.close()
        p.close()


def test_codebook_description_change_during_ai_run_aborts_persistence(
        tmp_path, monkeypatch):
    p = Project.create(tmp_path / "race.qlx", "Race")
    src = sources.add_text(p, "Doc", "I love fishing today.")
    code = coding.create_code(p, "Fishing", description="secret A")
    ai.set_ai_enabled(p, True)
    ai.set_ai_code_descriptions(p, True)
    privacy.create_consent(p, participant_code="P01",
                           purposes=["ai_processing"],
                           source_ids=[src["item_id"]])
    ctx = ai._codebook_context(p)
    assert ctx[0]["description"] == "secret A"

    class Prov:
        name = "fake"
        model = "fake"
        last_usage = {}
        last_cost_usd = 0.0
        last_prompt_hash = None
        last_raw_content = None

        def suggest(self, context):
            # Withdrawal scrubs the description while the request is running.
            coding.update_code(p, code["id"], description="[scrubbed]")
            return [{"code_id": code["id"], "quote": "fishing"}]

    with pytest.raises(Exception) as ei:
        ai._execute_provider_run(
            p, src["item_id"], Prov(), source_text="I love fishing today.",
            codebook=ctx, model="fake", prompt_name="coding",
            prompt_template="", params={}, created_by=None,
            upstream_error=False)
    assert "codebook" in str(ei.value).lower()
    assert p.scalar("SELECT COUNT(*) FROM ai_runs") == 0
    assert p.scalar("SELECT COUNT(*) FROM ai_suggestions") == 0
    p.close()


def test_autonomy_policy_lock_full_auto_and_exhausted_allowlist(tmp_path):
    p = Project.create(tmp_path / "policy.qlx", "Policy")
    src = sources.add_text(p, "Doc", "I love fishing today.")
    a = coding.create_code(p, "A")
    b = coding.create_code(p, "B")
    c = coding.create_code(p, "C")
    owner = _owner(p)
    privacy.create_consent(p, participant_code="P01",
                           purposes=["ai_processing"],
                           source_ids=[src["item_id"]])
    ai.set_ai_enabled(p, True)
    # Merge the sole allowed code into a denied code: restriction must stay
    # active (empty allowlist normally means "all").
    p.update_settings(ai={"enabled": True, "autonomy": {
        "mode": "cruise",
        "policy": {"allowed_code_ids": [a["id"]],
                   "denied_code_ids": [b["id"]]}}})
    res = ai_autonomy.rewrite_code_references(
        p, {a["id"]: b["id"]}, user_id=owner)
    assert res["policy"]["allowed_code_ids"] == []
    assert res["policy"]["allowed_code_ids_exhausted"] is True
    text = "I love fishing today."
    sug = {"grounded": 1, "source_id": src["item_id"],
           "source_hash": ai.source_hash(text), "start_x": 7, "length_x": 7,
           "quote": "fishing", "code_id": c["id"], "confidence": 0.99}
    reason, kind = ai_autonomy._policy_reasons(
        p, sug, res["policy"])
    assert reason == "allowed_list_exhausted" and kind == "safety"
    # Lock blocks rewrites.
    ai_autonomy.lock_autonomy(p, locked=True, actor=owner,
                              reason="freeze", user_id=owner)
    with pytest.raises(PermissionError, match="locked"):
        ai_autonomy.rewrite_code_references(
            p, {b["id"]: c["id"]}, user_id=owner)
    ai_autonomy.lock_autonomy(
        p, locked=False, actor=owner, reason="unlock",
        confirm=getattr(ai_autonomy, "UNLOCK_PHRASE", "UNLOCK AUTONOMY"),
        user_id=owner)
    # MCP merge with update_autonomy_policy cannot bypass a lock.
    p.update_settings(ai={"enabled": True, "autonomy": {
        "mode": "cruise", "locked": True,
        "policy": {"allowed_code_ids": [b["id"]]}}})
    mcp.update_policy(p, enabled=True, mode="sandboxed",
                      write_tools=["merge_codes"])
    resp = mcp.handle_message(p, {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "merge_codes", "arguments": {
            "source_code_id": b["id"], "target_code_id": c["id"],
            "update_autonomy_policy": True}}})
    assert resp["result"]["isError"] is True
    assert "locked" in resp["result"]["content"][0]["text"].lower()
    assert p.settings()["ai"]["autonomy"]["policy"]["allowed_code_ids"] == [
        b["id"]]
    p.close()


def test_mcp_merge_codes_full_auto_policy_rewrite_requires_owner(tmp_path):
    p = Project.create(tmp_path / "full.qlx", "Full")
    src = sources.add_text(p, "Doc", "alpha beta")
    a = coding.create_code(p, "A")
    b = coding.create_code(p, "B")
    owner = _owner(p)
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    auth_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    expires = (now + timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    p.update_settings(ai={"enabled": True, "autonomy": {
        "mode": "full_auto", "locked": False,
        "full_auto_authorized_by": owner,
        "full_auto_authorized_at": auth_at,
        "full_auto_expires_at": expires,
        "policy": {"allowed_code_ids": [a["id"]]}}})
    with pytest.raises(PermissionError, match="owner"):
        ai_autonomy.rewrite_code_references(p, {a["id"]: b["id"]})
    # Owner can still rewrite explicitly.
    res = ai_autonomy.rewrite_code_references(
        p, {a["id"]: b["id"]}, user_id=owner)
    assert res["policy"]["allowed_code_ids"] == [b["id"]]
    p.close()


# -- QDPX ------------------------------------------------------------------

def test_memo_link_kind_and_see_also_anchors_roundtrip(tmp_path):
    p = Project.create(tmp_path / "links.qlx", "Links")
    s1 = sources.add_text(p, "S1", "alpha beta gamma delta")
    s2 = sources.add_text(p, "S2", "second source text")
    memo = sources.add_text(p, "Memo", "memo body")  # source; use memos_svc below
    from qualix.services import memos as memos_svc
    m = memos_svc.create(p, "Protocol", "linked memo")
    relations.link_memo(p, m["item_id"], s1["item_id"])
    relations.create_see_also(p, s1["item_id"], s2["item_id"],
                              from_start_x=1, from_length_x=4,
                              to_start_x=2, to_length_x=5, name="see")
    out = tmp_path / "links.qdpx"
    qdpx.export_qdpx(p, out)
    dst = Project.create(tmp_path / "links-dst.qlx", "D")
    try:
        qdpx.import_qdpx(dst, out)
        rows = [dict(r) for r in dst.query("SELECT * FROM links")]
        memo_links = [r for r in rows if r["kind"] == "memo_link"]
        see = [r for r in rows if r["kind"] == "see_also"]
        assert len(memo_links) == 1
        assert len(see) == 1
        assert (see[0]["from_start_x"], see[0]["from_length_x"],
                see[0]["to_start_x"], see[0]["to_length_x"]) == (1, 4, 2, 5)
        assert dst.self_check()["ok"] is True
    finally:
        dst.close()
        p.close()


def test_external_standard_annotation_note_without_extension(tmp_path):
    qde = """<?xml version="1.0" encoding="UTF-8"?>
<Project xmlns="urn:QDA-XML:project:1.0" name="External annotation">
  <Users><User guid="11111111-1111-4111-8111-111111111111" name="Ana"/></Users>
  <Sources><TextSource guid="22222222-2222-4222-8222-222222222222" name="Doc">
    <PlainTextContent>alpha beta gamma</PlainTextContent>
    <PlainTextSelection guid="77777777-7777-4777-8777-777777777777" name=""
      startPosition="0" endPosition="5">
      <NoteRef targetGUID="88888888-8888-4888-8888-888888888888"/>
    </PlainTextSelection>
  </TextSource></Sources>
  <Notes>
    <Note guid="88888888-8888-4888-8888-888888888888" name="Annotation"
      creationDateTime="2026-01-01T00:00:00Z"
      creatingUser="11111111-1111-4111-8111-111111111111">
      <PlainTextContent>Important span</PlainTextContent>
    </Note>
  </Notes>
</Project>
"""
    archive = tmp_path / "external-ann.qdpx"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("project.qde", qde)
    dst = Project.create(tmp_path / "ext-ann.qlx", "D")
    try:
        counts = qdpx.import_qdpx(dst, archive)
        assert counts.get("notes", 0) == 0
        assert counts.get("annotations") == 1
        assert dst.scalar("SELECT COUNT(*) FROM items WHERE type='memo'") == 0
        src_id = dst.scalar("SELECT id FROM items WHERE type='source'")
        anns = annotations.list_for_item(dst, src_id)
        assert len(anns) == 1
        assert anns[0]["text"] == "Important span"
        assert (anns[0]["start_x"], anns[0]["length_x"]) == (0, 5)
        assert dst.self_check()["ok"] is True
    finally:
        dst.close()


def test_classifications_without_attributes_roundtrip(tmp_path):
    p = Project.create(tmp_path / "clsonly.qlx", "Cls")
    src = sources.add_text(p, "Doc", "alpha beta")
    from qualix.services import cases
    cls = cases.create_classification(p, "Files only", kind="file")
    cases.assign(p, cls["id"], src["item_id"])
    out = tmp_path / "clsonly.qdpx"
    qdpx.export_qdpx(p, out)
    ext = _extension(out)
    assert ext["attributes"] == []
    assert ext["classifications"][0]["name"] == "Files only"
    dst = Project.create(tmp_path / "clsonly-dst.qlx", "D")
    try:
        qdpx.import_qdpx(dst, out)
        c = dst.query_one(
            "SELECT * FROM items WHERE type='classification'")
        assert c is not None and c["name"] == "Files only"
        assert c["subtype"] == "file"
        assert dst.scalar(
            "SELECT 1 FROM classifications_members WHERE classification_id = ?",
            (c["id"],)) == 1
    finally:
        dst.close()
        p.close()


def test_import_title_override_undo_restores_previous_metadata(tmp_path):
    p = Project.create(tmp_path / "title.qlx", "Original Title")
    p.execute("UPDATE project SET description = 'original desc'")
    p.conn.commit()
    sources.add_text(p, "Doc", "alpha")
    out = tmp_path / "title.qdpx"
    qdpx.export_qdpx(p, out)
    p.close()
    dst = Project.create(tmp_path / "title-dst.qlx", "Keep Title")
    try:
        qdpx.import_qdpx(dst, out, title="Override Title",
                         description="override desc")
        assert dst.info()["title"] == "Override Title"
        assert dst.info()["description"] == "override desc"
        assert audit.undo_last(dst)
        assert dst.info()["title"] == "Keep Title"
        assert dst.info()["description"] == ""
        assert audit.verify_chain(dst)["ok"]
    finally:
        dst.close()


def test_loss_report_ai_counts_only_exported_linked_provenance(tmp_path):
    p = Project.create(tmp_path / "lossai.qlx", "LossAI")
    src = sources.add_text(p, "Doc", "I love fishing today.")
    code = coding.create_code(p, "Fishing")
    ai.run_fake_suggestions(p, src["item_id"], suggestions=[
        {"code_id": code["id"], "quote": "fishing"}])  # pending, unlinked
    p.update_settings(ai_use_statement={"draft": {"text": "AI was used."}})
    rep = qdpx.export_loss_report(p)
    by = {x["entity"]: x for x in rep["items"]}
    assert by.get("ai_runs") is None  # none exported
    by_entity = {x["entity"]: x["count"] for x in rep["items"]}
    assert by_entity["ai_runs.unlinked"] == 1
    assert by_entity["ai_suggestions.unlinked"] == 1
    assert by_entity["ai_grounding_checks.unlinked"] == 1
    assert by_entity["ai_use_statement"] == 1
    p.close()


def test_ai_panel_statement_draft_refresh_and_exhausted_contracts():
    root = Path(__file__).resolve().parents[1]
    ai_tsx = (root / "frontend" / "src" / "AIPanel.tsx").read_text(
        encoding="utf-8")
    assert "statementBaseRevRef" in ai_tsx
    assert "AI-use statement draft refreshed after a project/privacy change." in ai_tsx
    assert "allowed_code_ids_exhausted" in ai_tsx
    assert "no allowed codes remain" in ai_tsx


def test_merge_collapsing_identical_refs_keeps_distinct_ai_suggestions(tmp_path):
    p = Project.create(tmp_path / "dupsug.qlx", "DupSug")
    src = sources.add_text(p, "Doc", "I love fishing today.")
    code = coding.create_code(p, "Fishing")
    target = coding.create_code(p, "Target")
    owner = _owner(p)
    sids = []
    for _ in range(2):
        r = _run_confirmed(p, src["item_id"], code["id"], "fishing", owner)
        sids.append(r["sid"])
    res = codebook.delete_code(
        p, code["id"], strategy="promote_children", reassign_to=target["id"],
        child_conflict="rename")
    assert res["detail"]["reassigned_references"] == 2
    rows = [dict(r) for r in p.query(
        "SELECT ai_suggestion_id FROM coding_references")]
    assert {r["ai_suggestion_id"] for r in rows} == set(sids)
    assert p.self_check()["ok"] is True
    p.close()


# -- second re-audit regressions -------------------------------------------

def test_withdrawn_source_linked_memo_is_not_recreated(tmp_path):
    p = Project.create(tmp_path / "mem.qlx", "Mem")
    src = sources.add_text(p, "Interview", "alpha beta")
    from qualix.services import memos as memos_svc
    memo = memos_svc.create(p, "Private memo", "withdrawn-side memo")
    relations.link_memo(p, memo["item_id"], src["item_id"])
    out = tmp_path / "mem.qdpx"
    qdpx.export_qdpx(p, out)
    p.close()
    dst = Project.create(tmp_path / "mem-dst.qlx", "D")
    try:
        qdpx.import_qdpx(dst, out)
        ns = dst.scalar("SELECT id FROM items WHERE type='source'")
        consent = privacy.create_consent(
            dst, participant_code="P01", purposes=["analysis"],
            source_ids=[ns])
        privacy.withdraw_consent(dst, consent["id"])
        res = qdpx.import_qdpx(dst, out, merge=True)
        assert dst.scalar("SELECT COUNT(*) FROM items WHERE type='memo'") == 0
        assert any(x["entity"] == "note:withdrawn_guid" for x in res["losses"])
        assert dst.self_check()["ok"] is True
    finally:
        dst.close()


def test_memo_contained_annotation_without_sidecar(tmp_path):
    qde = """<?xml version="1.0" encoding="UTF-8"?>
<Project xmlns="urn:QDA-XML:project:1.0" name="Memo annotation">
  <Users><User guid="11111111-1111-4111-8111-111111111111" name="Ana"/></Users>
  <Notes>
    <Note guid="33333333-3333-4333-8333-333333333333" name="Memo"
      creationDateTime="2026-01-01T00:00:00Z">
      <PlainTextContent>memo body goes here</PlainTextContent>
      <PlainTextSelection guid="77777777-7777-4777-8777-777777777777" name=""
        startPosition="0" endPosition="4">
        <NoteRef targetGUID="88888888-8888-4888-8888-888888888888"/>
      </PlainTextSelection>
    </Note>
    <Note guid="88888888-8888-4888-8888-888888888888" name="Annotation"
      creationDateTime="2026-01-01T00:00:00Z">
      <PlainTextContent>memo annotation text</PlainTextContent>
    </Note>
  </Notes>
</Project>
"""
    archive = tmp_path / "memo-ann.qdpx"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("project.qde", qde)
    dst = Project.create(tmp_path / "memo-ann.qlx", "D")
    try:
        counts = qdpx.import_qdpx(dst, archive)
        assert counts.get("notes") == 1
        assert counts.get("annotations") == 1
        memo = dst.query_one("SELECT id FROM items WHERE type='memo'")
        anns = annotations.list_for_item(dst, memo["id"])
        assert len(anns) == 1
        assert anns[0]["text"] == "memo annotation text"
        assert (anns[0]["start_x"], anns[0]["length_x"]) == (0, 4)
    finally:
        dst.close()


def test_masked_see_also_anchor_coordinates_remap_and_distinct_links(
        tmp_path):
    p = Project.create(tmp_path / "see.qlx", "See")
    s1 = sources.add_text(p, "S1", "Email bob@example.com alpha beta gamma")
    s2 = sources.add_text(p, "S2", "Email carol@example.com delta epsilon")
    a1 = s1["plain_text"].index("alpha")
    a2 = s2["plain_text"].index("delta")
    relations.create_see_also(p, s1["item_id"], s2["item_id"],
                              from_start_x=a1, from_length_x=5,
                              to_start_x=a2, to_length_x=5, name="")
    relations.create_see_also(p, s1["item_id"], s2["item_id"],
                              from_start_x=a1 + 6, from_length_x="beta".__len__(),
                              to_start_x=a2 + 6, to_length_x="epsilon".__len__(),
                              name="")
    out = tmp_path / "see.qdpx"
    qdpx.export_qdpx(p, out, redaction="masked")
    ext = _extension(out)
    assert len(ext["links_ext"]) == 2
    seen_slices = []
    for entry in ext["links_ext"]:
        seen_slices.append((entry["from_start_x"], entry["from_length_x"],
                            entry["to_start_x"], entry["to_length_x"]))
    dst = Project.create(tmp_path / "see-dst.qlx", "D")
    try:
        qdpx.import_qdpx(dst, out)
        rows = [dict(r) for r in dst.query(
            "SELECT * FROM links WHERE kind='see_also' ORDER BY from_start_x")]
        assert len(rows) == 2
        srcs = {r["item_id"]: r for r in dst.query(
            "SELECT s.item_id, s.plain_text FROM sources s "
            "JOIN items i ON i.id = s.item_id WHERE i.type='source'")}
        slices = set()
        for r in rows:
            fs = srcs[r["from_item_id"]]["plain_text"][
                r["from_start_x"]:r["from_start_x"] + r["from_length_x"]]
            ts = srcs[r["to_item_id"]]["plain_text"][
                r["to_start_x"]:r["to_start_x"] + r["to_length_x"]]
            slices.add((fs, ts))
        assert slices == {("alpha", "delta"), ("beta", "epsilon")}
        assert dst.self_check()["ok"] is True
    finally:
        dst.close()
        p.close()


def test_disputed_ai_confirmation_uses_original_confirmer_coder(tmp_path):
    p = Project.create(tmp_path / "disp2.qlx", "Disp2")
    src = sources.add_text(p, "Doc", "I love fishing today.")
    code = coding.create_code(p, "Fishing")
    owner = _owner(p)
    other = str(uuid.uuid4())
    p.execute(
        "INSERT INTO users(id,name,initials,role,created_at) VALUES (?,?,?,?,?)",
        (other, "Reviewer B", "RB", "editor", "2026-01-01T00:00:00Z"))
    p.conn.commit()
    # Reviewer B has an identical human coding.
    coding.code_span(p, code["id"], src["item_id"], 7, 7, created_by=other)
    _run_confirmed(p, src["item_id"], code["id"], "fishing", owner)
    sid = p.scalar("SELECT id FROM ai_suggestions")
    ai.dispute_suggestion(p, sid, user_id=other, note="B disputes")
    out = tmp_path / "disp2.qdpx"
    qdpx.export_qdpx(p, out)
    dst = Project.create(tmp_path / "disp2-dst.qlx", "D")
    try:
        qdpx.import_qdpx(dst, out)
        refs = [dict(r) for r in dst.query(
            "SELECT id, created_by, ai_suggestion_id FROM coding_references")]
        ai_ref = next(r for r in refs if r["created_by"] == owner)
        human_ref = next(r for r in refs if r["created_by"] == other)
        assert ai_ref["ai_suggestion_id"] is not None
        assert human_ref["ai_suggestion_id"] is None
        assert dst.scalar(
            "SELECT coding_reference_id FROM ai_suggestions") == ai_ref["id"]
        assert dst.self_check()["ok"] is True
    finally:
        dst.close()
        p.close()


def test_merge_two_runs_same_passage_keeps_both_suggestions(tmp_path):
    p = Project.create(tmp_path / "runs.qlx", "Runs")
    src = sources.add_text(p, "Doc", "I love fishing today.")
    code = coding.create_code(p, "Fishing")
    owner = _owner(p)
    for _ in range(2):
        _run_confirmed(p, src["item_id"], code["id"], "fishing", owner)
    out = tmp_path / "runs.qdpx"
    qdpx.export_qdpx(p, out)
    dst = Project.create(tmp_path / "runs-dst.qlx", "D")
    try:
        qdpx.import_qdpx(dst, out)
        assert dst.scalar("SELECT COUNT(*) FROM ai_suggestions") == 2
        assert dst.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE ai_suggestion_id IS NOT NULL") == 2
        qdpx.import_qdpx(dst, out, merge=True, duplicate_policy="rename")
        assert dst.scalar("SELECT COUNT(*) FROM ai_suggestions") == 4
        assert dst.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE ai_suggestion_id IS NOT NULL") == 4
        assert dst.self_check()["ok"] is True
    finally:
        dst.close()


def test_merge_skip_disputed_suggestion_does_not_crash_or_duplicate(tmp_path):
    p = Project.create(tmp_path / "dispskip.qlx", "DispSkip")
    src = sources.add_text(p, "Doc", "I love fishing today.")
    code = coding.create_code(p, "Fishing")
    owner = _owner(p)
    r = _run_confirmed(p, src["item_id"], code["id"], "fishing", owner)
    out = tmp_path / "dispskip.qdpx"
    qdpx.export_qdpx(p, out)
    dst = Project.create(tmp_path / "dispskip-dst.qlx", "D")
    try:
        qdpx.import_qdpx(dst, out)
        sid = dst.scalar("SELECT id FROM ai_suggestions")
        ai.dispute_suggestion(dst, sid, user_id=owner, note="local dispute")
        res = qdpx.import_qdpx(dst, out, merge=True)
        assert dst.scalar("SELECT COUNT(*) FROM ai_suggestions") == 1
        assert dst.scalar("SELECT COUNT(*) FROM ai_runs") == 1
        assert res.get("skipped", {}).get("ai_suggestions") == 1
        assert dst.self_check()["ok"] is True
    finally:
        dst.close()
        p.close()


def test_merge_confirmed_ai_refs_into_existing_manual_ref_keeps_links(tmp_path):
    p = Project.create(tmp_path / "manual.qlx", "Manual")
    src = sources.add_text(p, "Doc", "I love fishing today.")
    code = coding.create_code(p, "Fishing")
    target = coding.create_code(p, "Target")
    owner = _owner(p)
    # An identical manual reference already exists on the target code.
    coding.code_span(p, target["id"], src["item_id"], 7, 7, created_by=owner)
    for _ in range(2):
        _run_confirmed(p, src["item_id"], code["id"], "fishing", owner)
    res = codebook.delete_code(
        p, code["id"], strategy="promote_children", reassign_to=target["id"],
        child_conflict="rename")
    assert p.scalar("SELECT COUNT(*) FROM ai_suggestions") == 2
    assert p.scalar(
        "SELECT COUNT(*) FROM coding_references WHERE ai_suggestion_id IS NOT NULL") == 2
    assert p.self_check()["ok"] is True
    p.close()


def test_delete_sole_allowed_code_sets_exhausted_and_respects_lock(tmp_path):
    p = Project.create(tmp_path / "delpol.qlx", "DelPol")
    a = coding.create_code(p, "A")
    b = coding.create_code(p, "B")
    owner = _owner(p)
    p.update_settings(ai={"enabled": True, "autonomy": {
        "mode": "cruise", "policy": {"allowed_code_ids": [a["id"]]}}})
    ai_autonomy.lock_autonomy(p, locked=True, actor=owner,
                              reason="freeze", user_id=owner)
    with pytest.raises(PermissionError, match="locked"):
        codebook.delete_code(p, a["id"], update_autonomy_policy=True,
                             user_id=owner)
    ai_autonomy.lock_autonomy(
        p, locked=False, actor=owner, reason="unlock",
        confirm=getattr(ai_autonomy, "UNLOCK_PHRASE", "UNLOCK AUTONOMY"),
        user_id=owner)
    res = codebook.delete_code(p, a["id"], update_autonomy_policy=True,
                               user_id=owner)
    policy = p.settings()["ai"]["autonomy"]["policy"]
    assert policy["allowed_code_ids"] == []
    assert policy["allowed_code_ids_exhausted"] is True
    assert res["warnings"]
    p.close()


def test_masked_and_consented_loss_report_ai_scope(tmp_path):
    p = Project.create(tmp_path / "lossred.qlx", "LossRed")
    pdf = sources.add_text(p, "Paper", "I love fishing in the paper.",
                           subtype="pdf")
    code = coding.create_code(p, "Fishing")
    _run_confirmed(p, pdf["item_id"], code["id"], "fishing", _owner(p))
    cons = qdpx.export_loss_report(p, redaction="consented")
    byc = {x["entity"]: x for x in cons["items"]}
    assert byc["ai_runs"]["disposition"] == "privacy_omitted"
    assert "ai_runs" in byc and byc["ai_runs"]["count"] == 1
    mask = qdpx.export_loss_report(p, redaction="masked")
    bym = {x["entity"]: x for x in mask["items"]}
    assert bym["ai_suggestions.unlinked"]["count"] == 1
    assert bym.get("ai_suggestions") is None  # no preserved claim for PDF
    p.close()


def test_legacy_event_only_autonomy_confirmation_survives_roundtrip(tmp_path):
    p = Project.create(tmp_path / "legacy.qlx", "Legacy")
    src = sources.add_text(p, "Doc", "I love fishing today.")
    code = coding.create_code(p, "Fishing")
    owner = _owner(p)
    r = _run_confirmed(p, src["item_id"], code["id"], "fishing", owner)
    # Remove the ordered decision log and rewrite the confirmation event as
    # an autonomy decision (the legacy shape).
    settings = p.settings()
    settings.pop("ai_decisions", None)
    p.conn.execute(
        "UPDATE project SET settings = ?",
        (json.dumps(settings),))
    audit.record_event(
        p, "ai.suggestion_confirmed", item_id=src["item_id"],
        detail={"suggestion_id": r["sid"], "code_id": code["id"],
                "decision_source": "autonomy", "decided_by": owner})
    p.conn.commit()
    ai.dispute_suggestion(p, r["sid"], user_id=owner, note="disputed")
    out = tmp_path / "legacy.qdpx"
    qdpx.export_qdpx(p, out)
    dst = Project.create(tmp_path / "legacy-dst.qlx", "D")
    try:
        qdpx.import_qdpx(dst, out)
        stmt = ai.use_statement(dst)
        assert stmt["confirmed_by_autonomy"] == 1
        assert stmt["confirmed_by_human"] == 0
    finally:
        dst.close()
        p.close()


# -- third re-audit P0/P1 regressions --------------------------------------

def test_transitive_withdrawn_memo_chain_is_not_recreated(tmp_path):
    p = Project.create(tmp_path / "chain.qlx", "Chain")
    src = sources.add_text(p, "Interview", "alpha beta")
    from qualix.services import memos as memos_svc
    ma = memos_svc.create(p, "Memo A", "first private note")
    mb = memos_svc.create(p, "Memo B", "second private note")
    relations.link_memo(p, ma["item_id"], src["item_id"])
    relations.link_memo(p, mb["item_id"], ma["item_id"])
    out = tmp_path / "chain.qdpx"
    qdpx.export_qdpx(p, out)
    p.close()
    dst = Project.create(tmp_path / "chain-dst.qlx", "D")
    try:
        qdpx.import_qdpx(dst, out)
        ns = dst.scalar("SELECT id FROM items WHERE type='source'")
        consent = privacy.create_consent(
            dst, participant_code="P01", purposes=["analysis"],
            source_ids=[ns])
        privacy.withdraw_consent(dst, consent["id"])
        res = qdpx.import_qdpx(dst, out, merge=True)
        assert dst.scalar("SELECT COUNT(*) FROM items WHERE type='memo'") == 0
        assert any(x["entity"] == "note:withdrawn_guid" for x in res["losses"])
    finally:
        dst.close()


def test_memo_qdpx_in_vivo_code_not_leaked_in_consented_export(tmp_path):
    p = Project.create(tmp_path / "in-vivo.qlx", "InVivo")
    allowed = sources.add_text(p, "Allowed", "alpha beta gamma")
    blocked = sources.add_text(p, "Blocked", "participant secret quote here")
    code_ok = coding.create_code(p, "PublicCode")
    leak = coding.create_code(p, "participant secret quote")
    coding.code_span(p, code_ok["id"], allowed["item_id"], 0, 5)
    coding.code_span(p, leak["id"], blocked["item_id"], 0, 10)
    privacy.create_consent(p, participant_code="P01",
                           purposes=["quotation", "sharing"],
                           source_ids=[allowed["item_id"]])
    out = tmp_path / "consented.qdpx"
    qdpx.export_qdpx(p, out, redaction="consented")
    qde = _qde(out)
    assert "PublicCode" in qde
    assert "participant secret quote" not in qde
    assert "Blocked" not in qde
    p.close()


def test_pre_withdrawal_codebook_not_restored_on_merge(tmp_path):
    p = Project.create(tmp_path / "cbw.qlx", "CBW")
    src = sources.add_text(p, "Interview", "secret participant words")
    code = coding.create_code(
        p, "secret participant words",
        description="in-vivo from withdrawn participant")
    coding.code_span(p, code["id"], src["item_id"], 0, 6)
    out = tmp_path / "cbw.qdpx"
    qdpx.export_qdpx(p, out)
    p.close()
    dst = Project.create(tmp_path / "cbw-dst.qlx", "D")
    try:
        qdpx.import_qdpx(dst, out)
        ns = dst.scalar("SELECT id FROM items WHERE type='source'")
        consent = privacy.create_consent(
            dst, participant_code="P01", purposes=["analysis"],
            source_ids=[ns])
        privacy.withdraw_consent(dst, consent["id"])
        codes_before = dst.scalar(
            "SELECT COUNT(*) FROM items WHERE type IN ('code', 'folder')")
        res = qdpx.import_qdpx(dst, out, merge=True,
                               duplicate_policy="rename")
        assert dst.scalar(
            "SELECT COUNT(*) FROM items WHERE type IN ('code', 'folder')") == codes_before
        assert any(x["entity"] == "codebook:withdrawn_source_archive"
                   for x in res["losses"])
        assert dst.self_check()["ok"] is True
    finally:
        dst.close()


def test_second_ai_run_incremental_merge_keeps_its_reference(tmp_path):
    p = Project.create(tmp_path / "inc.qlx", "Inc")
    src = sources.add_text(p, "Doc", "I love fishing today.")
    code = coding.create_code(p, "Fishing")
    owner = _owner(p)
    _run_confirmed(p, src["item_id"], code["id"], "fishing", owner)
    out1 = tmp_path / "run1.qdpx"
    qdpx.export_qdpx(p, out1)
    _run_confirmed(p, src["item_id"], code["id"], "fishing", owner)
    out2 = tmp_path / "run2.qdpx"
    qdpx.export_qdpx(p, out2)
    dst = Project.create(tmp_path / "inc-dst.qlx", "D")
    try:
        qdpx.import_qdpx(dst, out1)
        assert dst.scalar("SELECT COUNT(*) FROM ai_suggestions") == 1
        qdpx.import_qdpx(dst, out2, merge=True)
        assert dst.scalar("SELECT COUNT(*) FROM ai_suggestions") == 2
        assert dst.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE ai_suggestion_id IS NOT NULL") == 2
        assert dst.self_check()["ok"] is True
    finally:
        dst.close()
        p.close()


def test_merge_skip_after_local_reject_does_not_recreate_coding(tmp_path):
    p = Project.create(tmp_path / "rej.qlx", "Rej")
    src = sources.add_text(p, "Doc", "I love fishing today.")
    code = coding.create_code(p, "Fishing")
    owner = _owner(p)
    r = _run_confirmed(p, src["item_id"], code["id"], "fishing", owner)
    out = tmp_path / "rej.qdpx"
    qdpx.export_qdpx(p, out)
    dst = Project.create(tmp_path / "rej-dst.qlx", "D")
    try:
        qdpx.import_qdpx(dst, out)
        sid = dst.scalar("SELECT id FROM ai_suggestions")
        ai.dispute_suggestion(dst, sid, user_id=owner, note="local dispute")
        ai.reject_suggestion(dst, sid, user_id=owner, note="local reject")
        assert dst.scalar("SELECT COUNT(*) FROM coding_references") == 0
        res = qdpx.import_qdpx(dst, out, merge=True)
        assert dst.scalar("SELECT COUNT(*) FROM coding_references") == 0
        assert dst.scalar("SELECT COUNT(*) FROM ai_suggestions") == 1
        assert res.get("skipped", {}).get("ai_suggestions") == 1
        assert dst.self_check()["ok"] is True
    finally:
        dst.close()
        p.close()


def test_repeated_skip_merge_keeps_decisions_and_undo_removes_import(tmp_path):
    p = Project.create(tmp_path / "dec.qlx", "Dec")
    src = sources.add_text(p, "Doc", "I love fishing today.")
    code = coding.create_code(p, "Fishing")
    owner = _owner(p)
    _run_confirmed(p, src["item_id"], code["id"], "fishing", owner)
    out = tmp_path / "dec.qdpx"
    qdpx.export_qdpx(p, out)
    dst = Project.create(tmp_path / "dec-dst.qlx", "D")
    try:
        qdpx.import_qdpx(dst, out)
        events1 = int(dst.scalar(
            "SELECT COUNT(*) FROM event_log "
            "WHERE event_type='ai.suggestion_confirmed'") or 0)
        assert events1 == 1
        qdpx.import_qdpx(dst, out, merge=True)
        events2 = int(dst.scalar(
            "SELECT COUNT(*) FROM event_log "
            "WHERE event_type='ai.suggestion_confirmed'") or 0)
        assert events2 == events1
        undo_result = audit.undo_last(dst)
        assert undo_result and undo_result.get("undone") is True
        assert dst.scalar("SELECT COUNT(*) FROM ai_suggestions") == 0
        assert audit.verify_chain(dst)["ok"]
    finally:
        dst.close()
        p.close()


def test_merge_manual_into_ai_target_keeps_human_evidence_after_reject(
        tmp_path):
    p = Project.create(tmp_path / "evid.qlx", "Evid")
    src = sources.add_text(p, "Doc", "I love fishing today.")
    src_code = coding.create_code(p, "Fishing")
    target = coding.create_code(p, "Target")
    owner = _owner(p)
    r = _run_confirmed(p, src["item_id"], target["id"], "fishing", owner)
    coding.code_span(p, src_code["id"], src["item_id"], 7, 7,
                     created_by=owner)
    codebook.delete_code(p, src_code["id"], strategy="promote_children",
                         reassign_to=target["id"], child_conflict="rename")
    assert dst_count(p, "coding_references") == 2
    ai.dispute_suggestion(p, r["sid"], user_id=owner, note="dispute AI")
    ai.reject_suggestion(p, r["sid"], user_id=owner, note="reject AI")
    rows = [dict(x) for x in p.query(
        "SELECT created_by, ai_suggestion_id FROM coding_references")]
    assert len(rows) == 1 and rows[0]["ai_suggestion_id"] is None
    assert p.self_check()["ok"] is True
    p.close()


def dst_count(project, table: str) -> int:
    return int(project.scalar(f"SELECT COUNT(*) FROM {table}") or 0)


def test_see_also_merge_dedupe_respects_anchors(tmp_path):
    p = Project.create(tmp_path / "seem.qlx", "SeeM")
    s1 = sources.add_text(p, "S1", "alpha beta gamma delta")
    s2 = sources.add_text(p, "S2", "epsilon zeta eta theta")
    relations.create_see_also(p, s1["item_id"], s2["item_id"],
                              from_start_x=0, from_length_x=5,
                              to_start_x=0, to_length_x=7, name="")
    out = tmp_path / "seem.qdpx"
    qdpx.export_qdpx(p, out)
    dst = Project.create(tmp_path / "seem-dst.qlx", "D")
    try:
        qdpx.import_qdpx(dst, out)
        # Incoming same endpoints/name but different anchors must not be skipped.
        qdpx.import_qdpx(dst, out, merge=True)
        assert dst.scalar(
            "SELECT COUNT(*) FROM links WHERE kind='see_also'") == 1
        # A second archive with a distinct anchor adds a second link.
        p2 = Project.open(tmp_path / "seem.qlx")
        try:
            relations.create_see_also(p2, s1["item_id"], s2["item_id"],
                                      from_start_x=6, from_length_x=4,
                                      to_start_x=8, to_length_x=3, name="")
            out2 = tmp_path / "seem2.qdpx"
            qdpx.export_qdpx(p2, out2)
        finally:
            p2.close()
        qdpx.import_qdpx(dst, out2, merge=True)
        assert dst.scalar(
            "SELECT COUNT(*) FROM links WHERE kind='see_also'") == 2
        assert dst.self_check()["ok"] is True
    finally:
        dst.close()
        p.close()


def test_anonymous_ai_ref_creator_does_not_bind_to_disputing_coder(tmp_path):
    p = Project.create(tmp_path / "anon.qlx", "Anon")
    src = sources.add_text(p, "Doc", "I love fishing today.")
    code = coding.create_code(p, "Fishing")
    owner = _owner(p)
    other = str(uuid.uuid4())
    p.execute(
        "INSERT INTO users(id,name,initials,role,created_at) VALUES (?,?,?,?,?)",
        (other, "Reviewer B", "RB", "editor", "2026-01-01T00:00:00Z"))
    p.conn.commit()
    r = _run_confirmed(p, src["item_id"], code["id"], "fishing", owner)
    # Make the AI reference's creator anonymous (null) while B has coded the
    # same passage.
    coding.code_span(p, code["id"], src["item_id"], 7, 7, created_by=other)
    p.execute("UPDATE coding_references SET created_by = NULL "
              "WHERE ai_suggestion_id = ?", (r["sid"],))
    p.conn.commit()
    ai.dispute_suggestion(p, r["sid"], user_id=other, note="B disputes")
    out = tmp_path / "anon.qdpx"
    qdpx.export_qdpx(p, out)
    dst = Project.create(tmp_path / "anon-dst.qlx", "D")
    try:
        qdpx.import_qdpx(dst, out)
        refs = [dict(x) for x in dst.query(
            "SELECT created_by, ai_suggestion_id FROM coding_references")]
        ai_ref = next(x for x in refs if x["ai_suggestion_id"] is not None)
        human = next(x for x in refs if x["ai_suggestion_id"] is None)
        assert ai_ref["created_by"] is None
        assert human["created_by"] == other
        assert dst.self_check()["ok"] is True
    finally:
        dst.close()
        p.close()


def test_nfc_span_mapper_handles_decomposed_hangul_jamo():
    from qualix.services.qdpx import _nfc_span_mapper
    raw = "\u1100\u1161X"  # L+V jamo compose to 가 in NFC
    assert len(raw) == 3
    mapper = _nfc_span_mapper(raw)
    s, e = mapper(2, 3)
    assert (s, e) == (1, 2)


def test_consented_export_excludes_reused_in_vivo_code_from_unconsented(tmp_path):
    p = Project.create(tmp_path / "reuse.qlx", "Reuse")
    allowed = sources.add_text(p, "Allowed", "public allowed passage")
    blocked = sources.add_text(p, "Blocked", "private quote from blocked")
    privacy.create_consent(p, participant_code="P01",
                           purposes=["quotation", "sharing"],
                           source_ids=[allowed["item_id"]])
    from qualix.services import coding as coding_svc
    # Create an in-vivo code from the blocked source, then reuse it on allowed.
    created = coding_svc.create_code_and_assign(
        p, "private quote from blocked", blocked["item_id"], 0, 13,
        created_by=_owner(p))
    code_id = created["code"]["id"] if "code" in created else created["id"]
    coding_svc.code_span(p, code_id, allowed["item_id"], 0, 6,
                         created_by=_owner(p))
    out = tmp_path / "reuse.qdpx"
    qdpx.export_qdpx(p, out, redaction="consented")
    qde = _qde(out)
    assert "private quote from blocked" not in qde
    p.close()


def test_source_code_with_ai_and_manual_refs_merge_keeps_manual_evidence(tmp_path):
    p = Project.create(tmp_path / "both.qlx", "Both")
    src = sources.add_text(p, "Doc", "I love fishing today.")
    src_code = coding.create_code(p, "Src")
    target = coding.create_code(p, "Target")
    owner = _owner(p)
    r = _run_confirmed(p, src["item_id"], src_code["id"], "fishing", owner)
    coding.code_span(p, src_code["id"], src["item_id"], 7, 7,
                     created_by=owner)
    res = codebook.delete_code(p, src_code["id"], strategy="promote_children",
                               reassign_to=target["id"], child_conflict="rename")
    assert p.scalar("SELECT COUNT(*) FROM coding_references") == 2
    ai.dispute_suggestion(p, r["sid"], user_id=owner, note="dispute")
    ai.reject_suggestion(p, r["sid"], user_id=owner, note="reject")
    assert p.scalar("SELECT COUNT(*) FROM coding_references") == 1
    assert p.self_check()["ok"] is True
    p.close()
