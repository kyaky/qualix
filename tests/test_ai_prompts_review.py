"""Regression coverage for the AI-02 prompt/chat privacy review."""

from __future__ import annotations

import json

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from qualix.cli import app as cli_app
from qualix.db import ConflictError, Project, utcnow
from qualix.services import (
    ai_chat,
    ai_prompts,
    audit,
    coding,
    exports,
    privacy,
    sources,
)
from qualix.web.app import create_app


def _users(p: Project) -> list[str]:
    return [r["id"] for r in p.query(
        "SELECT id FROM users ORDER BY created_at, id")]


def _add_user(p: Project, uid: str, name: str) -> None:
    p.execute(
        "INSERT INTO users(id, name, initials, color_argb, created_at) "
        "VALUES (?, ?, ?, ?, ?)", (uid, name, name[:1], "#336699", utcnow()))
    p.conn.commit()


def _consent(p: Project, source_id: str, name: str, *,
             purposes: list[str] | None = None) -> dict:
    return privacy.create_consent(
        p, participant_code=name.upper().replace(" ", "_"),
        participant_name=name, purposes=purposes or ["analysis"],
        source_ids=[source_id])


def test_chat_memo_consented_export_and_undo_provenance(tmp_path):
    p = Project.create(tmp_path / "memo-export.qlx", "Memo Export")
    try:
        a = sources.add_text(p, "A", "Trust alpha evidence")
        b = sources.add_text(p, "B", "Trust beta confidential")
        _consent(p, a["item_id"], "Alpha", purposes=["quotation"])
        consent_b = _consent(p, b["item_id"], "Beta", purposes=["analysis"])
        turn = ai_chat.send_message(
            p, "Tell me about trust", prompt_id="builtin:text",
            source_ids=[a["item_id"], b["item_id"]])
        memo = ai_chat.save_message_as_memo(
            p, turn["session"]["id"], turn["message"]["id"])["memo"]
        meta = json.loads(p.scalar(
            "SELECT metadata FROM sources WHERE item_id = ?", (memo["item_id"],)))
        assert meta["origin"] == "ai_chat"
        assert set(meta["source_ids"]) == {a["item_id"], b["item_id"]}
        # Both attached sources were linked; removing the B link (undo) must
        # not expose B's text through a consented export.
        deleted = p.execute(
            "DELETE FROM links WHERE kind = 'memo_link' "
            "AND from_item_id = ? AND to_item_id = ?",
            (b["item_id"], memo["item_id"])).rowcount
        assert deleted == 1
        p.conn.commit()
        data = exports.build_export_data(
            p, config={"redaction": "consented", "blocks": ["memos"]},
            format="json")
        blob = json.dumps(data)
        assert "Trust beta confidential" not in blob
        assert memo["name"] not in blob
        # Renaming B must still let withdrawal discover the memo by provenance.
        sources.update_text(p, b["item_id"], "Renamed text")
        privacy.withdraw_consent(p, consent_b["id"])
        assert p.query_one(
            "SELECT 1 FROM items WHERE id = ?", (memo["item_id"],)) is None
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_zero_source_and_historical_chat_memos_and_unrelated_memo(tmp_path):
    # Zero-source participant consent still removes a chat memo naming them.
    p = Project.create(tmp_path / "zero.qlx", "Zero")
    try:
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Robin Hill",
            purposes=["analysis"])
        turn = ai_chat.send_message(
            p, "Tell me about Robin Hill", prompt_id="builtin:general",
            title="Robin Hill chat")
        memo = ai_chat.save_message_as_memo(
            p, turn["session"]["id"], turn["message"]["id"])["memo"]
        privacy.withdraw_consent(p, consent["id"])
        assert p.query_one(
            "SELECT 1 FROM items WHERE id = ?", (memo["item_id"],)) is None
    finally:
        p.close()

    # A source named General must not delete an unrelated builtin:general memo.
    p = Project.create(tmp_path / "general.qlx", "General")
    try:
        src = sources.add_text(p, "General", "General data")
        consent = _consent(p, src["item_id"], "Sam")
        turn = ai_chat.send_message(
            p, "hello there", prompt_id="builtin:general", title="hello there")
        memo = ai_chat.save_message_as_memo(
            p, turn["session"]["id"], turn["message"]["id"])["memo"]
        privacy.withdraw_consent(p, consent["id"])
        assert p.query_one(
            "SELECT 1 FROM items WHERE id = ?", (memo["item_id"],)) is not None
        assert "hello there" in ai_chat.get_session(
            p, turn["session"]["id"])["messages"][0]["content"]
    finally:
        p.close()

    # A memo citing a historically deleted source is purged on withdrawal.
    p = Project.create(tmp_path / "historical.qlx", "Historical")
    try:
        src = sources.add_text(p, "Interview", "Trust quote")
        consent = _consent(p, src["item_id"], "Robin Hill")
        turn = ai_chat.send_message(
            p, "trust", prompt_id="builtin:text", source_ids=[src["item_id"]])
        memo = ai_chat.save_message_as_memo(
            p, turn["session"]["id"], turn["message"]["id"])["memo"]
        # Simulate legacy raw delete: consent link/history remain in history.
        p.execute("DELETE FROM source_fts WHERE item_id = ?", (src["item_id"],))
        p.execute("DELETE FROM items WHERE id = ?", (src["item_id"],))
        p.conn.commit()
        assert p.query_one(
            "SELECT 1 FROM items WHERE id = ?", (memo["item_id"],)) is not None
        privacy.withdraw_consent(p, consent["id"])
        assert p.query_one(
            "SELECT 1 FROM items WHERE id = ?", (memo["item_id"],)) is None
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_short_names_remove_prompt_keys_chat_headers_and_memo(tmp_path):
    p = Project.create(tmp_path / "short.qlx", "Short")
    try:
        src = sources.add_text(p, "Interview", "Li trusts care")
        consent = _consent(p, src["item_id"], "Li")
        prompt = ai_prompts.create_prompt(
            p, name="Notes", task="general", key="li_notes",
            body="Discuss care {{input}}")
        turn = ai_chat.send_message(
            p, "hello", prompt_id=prompt["id"], title="turn")
        memo = ai_chat.save_message_as_memo(
            p, turn["session"]["id"], turn["message"]["id"])["memo"]
        privacy.withdraw_consent(p, consent["id"])
        got = ai_prompts.get_prompt(p, prompt["id"])
        assert "li_notes" not in got["key"]
        assert got["key"].startswith("redacted_prompt_")
        chat = ai_chat.get_session(p, turn["session"]["id"])
        assert all("li_notes" not in (m.get("prompt_key") or "")
                   for m in chat["messages"])
        assert all("li_notes" not in m["content"] for m in chat["messages"])
        assert p.query_one(
            "SELECT 1 FROM items WHERE id = ?", (memo["item_id"],)) is None
        blob = json.dumps(p.settings())
        assert "li_notes" not in blob
        # Existing-style audit details with the generated key are scrubbed.
        audit.record_event(
            p, "prompt.updated", item_id=prompt["id"],
            detail={"prompt_id": prompt["id"], "key": "li_notes"})
        p.conn.commit()
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()

    # sam_notes survives in the assistant header until withdrawal; it must
    # not survive after the participant is withdrawn even when the user
    # message itself does not contain the name.
    p = Project.create(tmp_path / "sam.qlx", "Sam")
    try:
        src = sources.add_text(p, "Interview", "Some text")
        consent = _consent(p, src["item_id"], "Sam")
        prompt = ai_prompts.create_prompt(
            p, name="General notes", task="general", key="sam_notes",
            body="Write notes about {{input}}")
        turn = ai_chat.send_message(
            p, "hello", prompt_id=prompt["id"], title="turn")
        memo = ai_chat.save_message_as_memo(
            p, turn["session"]["id"], turn["message"]["id"])["memo"]
        assert "sam_notes" in turn["message"]["content"]
        privacy.withdraw_consent(p, consent["id"])
        chat = ai_chat.get_session(p, turn["session"]["id"])
        assert all("sam_notes" not in m["content"] for m in chat["messages"])
        assert p.query_one(
            "SELECT 1 FROM items WHERE id = ?", (memo["item_id"],)) is None
    finally:
        p.close()


def test_prompt_versions_drafts_and_cli_guard(tmp_path):
    path = tmp_path / "drafts.qlx"
    p = Project.create(path, "Drafts")
    try:
        src = sources.add_text(p, "S", "Trust quote")
        consent = _consent(p, src["item_id"], "Robin Hill")
        prompt = ai_prompts.create_prompt(
            p, name="Draft", task="general", body="Initial")
        old = "2020-01-01T00:00:00.000000Z"
        privacy.withdraw_consent(p, consent["id"])
        with pytest.raises(ConflictError):
            ai_prompts.create_prompt(
                p, name="Stale", task="general", body="Robin Hill")
        with pytest.raises(ConflictError):
            ai_prompts.create_prompt(
                p, name="Stale", task="general", body="Robin Hill",
                expected_privacy_revision=p.settings()["privacy_revision"],
                draft_started_at=old)
        with pytest.raises(ConflictError):
            ai_chat.send_message(
                p, "Robin Hill", expected_privacy_revision=1,
                draft_started_at=old)
    finally:
        p.close()

    # CLI writes do not silently fill in the current privacy generation.
    runner = CliRunner()
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "prompts", "add",
        "--name", "Post", "--task", "general", "--body", "Post body"])
    assert res.exit_code == 1 and "privacy revision" in res.output.lower()
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "prompts", "add",
        "--name", "Post", "--task", "general", "--body", "Post body",
        "--expected-privacy-revision", "1"])
    assert res.exit_code == 0, res.output
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "chat", "send", "hello",
        "--expected-privacy-revision", "1"])
    assert res.exit_code == 0, res.output

    p = Project.open(path)
    try:
        # Built-in overrides keep monotonic revisions across delete/recreate.
        ai_prompts.update_prompt(
            p, "builtin:topic", body="one", expected_privacy_revision=1)
        ai_prompts.update_prompt(
            p, "builtin:topic", body="two", expected_privacy_revision=1)
        ai_prompts.delete_prompt(p, "builtin:topic")
        v4 = ai_prompts.update_prompt(
            p, "builtin:topic", body="three", expected_privacy_revision=1)
        assert v4["version"] == 4
        with pytest.raises(ConflictError):
            ai_prompts.update_prompt(
                p, "builtin:topic", body="stale", expected_version=3,
                expected_privacy_revision=1)
        # Any edit (including a rename) advances the prompt version.
        a = ai_prompts.update_prompt(
            p, prompt["id"], name="Renamed", expected_version=1,
            expected_privacy_revision=1)
        assert a["version"] == 2
        with pytest.raises(ConflictError):
            ai_prompts.update_prompt(
                p, prompt["id"], body="Stale body", expected_version=1,
                expected_privacy_revision=1)
    finally:
        p.close()


def test_stale_citation_memo_sanitizes_rendered_content(tmp_path):
    p = Project.create(tmp_path / "stale.qlx", "Stale")
    try:
        src = sources.add_text(
            p, "Recording", "Trust emerged repeatedly and care followed.")
        turn = ai_chat.send_message(
            p, "trust", prompt_id="builtin:code_critic",
            source_ids=[src["item_id"]])
        sources.update_text(p, src["item_id"], "Gone")
        saved = ai_chat.save_message_as_memo(
            p, turn["session"]["id"], turn["message"]["id"])
        assert saved["stale_citations_omitted"] == 1
        text = p.scalar(
            "SELECT plain_text FROM sources WHERE item_id = ?",
            (saved["memo"]["item_id"],))
        assert "Trust emerged" not in text
        assert "@0 (+40)" not in text
        assert "## Citations" not in text
    finally:
        p.close()


def test_user_prompt_owner_operations_and_cross_user_send(tmp_path):
    path = tmp_path / "owner.qlx"
    p = Project.create(path, "Owner")
    try:
        owners = _users(p)
        owner = owners[0]
        _add_user(p, "user-b", "User B")
        prompt = ai_prompts.create_prompt(
            p, name="Private", task="general", body="Hi {{input}}",
            scope="user", owner_id=owner, user_id=owner)
        session = ai_chat.create_session(p, title="mine", user_id=owner)
        # Cross-user send is refused rather than stealing/confusing ownership.
        with pytest.raises(PermissionError):
            ai_chat.send_message(
                p, "hi", session_id=session["id"], prompt_id=prompt["id"],
                user_id="user-b")
        with pytest.raises(PermissionError):
            ai_chat.send_message(
                p, "hi", session_id=session["id"], prompt_id=prompt["id"])
    finally:
        p.close()
    client = TestClient(create_app(path))
    upd = client.patch(f"/api/prompts/{prompt['id']}", json={
        "name": "Private renamed", "user_id": owner,
        "expected_version": 1, "expected_privacy_revision": 0,
        "draft_started_at": "2030-01-01T00:00:00Z"})
    assert upd.status_code == 200, upd.text
    assert client.delete(
        f"/api/prompts/{prompt['id']}?user_id={owner}").status_code == 200


def test_unused_template_variables_do_not_reject_large_attachment(tmp_path):
    p = Project.create(tmp_path / "large.qlx", "Large")
    try:
        src = sources.add_text(p, "Big", "x" * 102_000)
        turn = ai_chat.send_message(
            p, "hello", prompt_id="builtin:general",
            source_ids=[src["item_id"]])
        assert turn["message"]["role"] == "assistant"
        assert "hello" in turn["message"]["content"]
        # A used variable is truncated to the render limit rather than failing.
        turn2 = ai_chat.send_message(
            p, "summarize", prompt_id="builtin:text",
            source_ids=[src["item_id"]])
        assert turn2["message"]["role"] == "assistant"
    finally:
        p.close()


def test_third_round_privacy_draft_memo_and_export_regressions(tmp_path):
    import json as _json
    # Fresh draft_started_at cannot rescue a stale expected privacy revision.
    p = Project.create(tmp_path / "fresh.qlx", "Fresh")
    try:
        s = sources.add_text(p, "S", "x")
        c = _consent(p, s["item_id"], "Al")
        prompt = ai_prompts.create_prompt(p, name="P", task="general", body="b")
        privacy.withdraw_consent(p, c["id"])
        fresh = "2031-01-01T00:00:00.000000Z"
        with pytest.raises(ConflictError):
            ai_prompts.create_prompt(
                p, name="X", task="general", body="Y",
                expected_privacy_revision=0, draft_started_at=fresh)
        with pytest.raises(ConflictError):
            ai_prompts.update_prompt(
                p, prompt["id"], body="Z", expected_privacy_revision=0,
                draft_started_at=fresh)
        with pytest.raises(ConflictError):
            ai_chat.create_session(
                p, expected_privacy_revision=0, draft_started_at=fresh)
        with pytest.raises(ConflictError):
            ai_chat.send_message(
                p, "hi", expected_privacy_revision=0, draft_started_at=fresh)
    finally:
        p.close()

    # Unattached memo body is inspected when the originating session is gone.
    p = Project.create(tmp_path / "body.qlx", "Body")
    try:
        c = privacy.create_consent(
            p, participant_code="P1", participant_name="Sam", purposes=["analysis"])
        turn = ai_chat.send_message(
            p, "Discuss Sam", prompt_id="builtin:general", title="Review")
        memo = ai_chat.save_message_as_memo(
            p, turn["session"]["id"], turn["message"]["id"], name="Review")["memo"]
        ai_chat.delete_session(p, turn["session"]["id"])
        privacy.withdraw_consent(p, c["id"])
        assert p.query_one(
            "SELECT 1 FROM items WHERE id = ?", (memo["item_id"],)) is None
        # Sam must not match the unrelated word "samples".
        c2 = privacy.create_consent(
            p, participant_code="P2", participant_name="Sam", purposes=["analysis"])
        t2 = ai_chat.send_message(
            p, "Compare samples", prompt_id="builtin:general",
            title="Review samples",
            expected_privacy_revision=p.settings()["privacy_revision"])
        m2 = ai_chat.save_message_as_memo(
            p, t2["session"]["id"], t2["message"]["id"],
            name="Compare samples")["memo"]
        privacy.withdraw_consent(p, c2["id"])
        assert p.query_one(
            "SELECT 1 FROM items WHERE id = ?", (m2["item_id"],)) is not None
        assert ai_chat.get_session(
            p, t2["session"]["id"])["messages"][0]["content"] != "[redacted]"
    finally:
        p.close()

    # Custom project prompt keyed "general" v1 is not mistaken for built-in.
    p = Project.create(tmp_path / "custom-general.qlx", "Custom General")
    try:
        s = sources.add_text(p, "S", "context")
        c = _consent(p, s["item_id"], "Rita")
        custom = ai_prompts.create_prompt(
            p, name="Custom general", task="general", key="general",
            body="Talk about Rita {{input}}")
        turn = ai_chat.send_message(
            p, "hello", prompt_id=custom["id"], title="t")
        privacy.withdraw_consent(p, c["id"])
        msg = ai_chat.get_session(p, turn["session"]["id"])["messages"][1]
        assert "Rita" not in msg["content"]
    finally:
        p.close()

    # An unnamed participant + source "General" must not delete unrelated
    # builtin:general memos (including stripping generated "Chat: " prefix).
    p = Project.create(tmp_path / "general2.qlx", "General2")
    try:
        s = sources.add_text(p, "General", "data")
        c = privacy.create_consent(
            p, participant_code="P1", participant_name="",
            purposes=["analysis"], source_ids=[s["item_id"]])
        turn = ai_chat.send_message(
            p, "hello", prompt_id="builtin:general", title="Review")
        memo = ai_chat.save_message_as_memo(
            p, turn["session"]["id"], turn["message"]["id"], name="Review")["memo"]
        privacy.withdraw_consent(p, c["id"])
        assert p.query_one(
            "SELECT 1 FROM items WHERE id = ?", (memo["item_id"],)) is not None
    finally:
        p.close()

    # Nested source under a matching chat memo is counted in its own consent
    # tombstone, and its derived chat memo is also purged.
    p = Project.create(tmp_path / "nested.qlx", "Nested")
    try:
        src = sources.add_text(p, "Interview", "Private notes")
        c = _consent(p, src["item_id"], "Sam")
        turn = ai_chat.send_message(
            p, "Discuss Sam", prompt_id="builtin:general", title="Review")
        memo = ai_chat.save_message_as_memo(
            p, turn["session"]["id"], turn["message"]["id"], name="Review")["memo"]
        nested = sources.add_text(
            p, "Nested", "Nested secrets", parent_id=memo["item_id"])
        cn = privacy.create_consent(
            p, participant_code="P2", participant_name="Nora",
            purposes=["analysis"], source_ids=[nested["item_id"]])
        t2 = ai_chat.send_message(
            p, "Nested secrets", prompt_id="builtin:text",
            source_ids=[nested["item_id"]], title="nested")
        m2 = ai_chat.save_message_as_memo(
            p, t2["session"]["id"], t2["message"]["id"])["memo"]
        out = privacy.withdraw_consent(p, c["id"])
        tombstones = [privacy.get_tombstone(p, tid)
                      for tid in out["tombstone_ids"]]
        assert any(nested["item_id"] in t["source_ids"] for t in tombstones)
        assert p.query_one(
            "SELECT 1 FROM items WHERE id = ?", (m2["item_id"],)) is None
        assert cn["id"] not in [r["id"] for r in p.query(
            "SELECT id FROM consent_records")]
    finally:
        p.close()

    # Mentioning a consented source UUID in unlinked memo text grants nothing.
    p = Project.create(tmp_path / "uuid.qlx", "UUID")
    try:
        a = sources.add_text(p, "A", "shared text")
        privacy.create_consent(
            p, participant_code="P1", participant_name="Alpha",
            purposes=["quotation"], source_ids=[a["item_id"]])
        from qualix.services import memos
        memo = memos.create(
            p, "Unattached memo", "private notes quoting " + a["item_id"])
        data = exports.build_export_data(
            p, config={"redaction": "consented", "blocks": ["memos"]},
            format="json")
        blob = _json.dumps(data)
        assert "private notes" not in blob and memo["name"] not in blob
    finally:
        p.close()

    # Unconsented parent source name must not appear in rendered memo headings
    # or citations when only its child is consented.
    p = Project.create(tmp_path / "parent.qlx", "Parent")
    try:
        parent = sources.add_text(p, "PARENT-SECRET", "parent text")
        child = sources.add_text(
            p, "Child", "child text trust", parent_id=parent["item_id"])
        privacy.create_consent(
            p, participant_code="P1", participant_name="Child Person",
            purposes=["quotation"], source_ids=[child["item_id"]])
        turn = ai_chat.send_message(
            p, "trust", prompt_id="builtin:text", source_ids=[child["item_id"]])
        memo = ai_chat.save_message_as_memo(
            p, turn["session"]["id"], turn["message"]["id"])["memo"]
        data = exports.build_export_data(
            p, config={"redaction": "consented", "blocks": ["memos"]},
            format="json")
        blob = _json.dumps(data)
        assert "PARENT-SECRET" not in blob
        assert memo["name"] in blob
    finally:
        p.close()

    # Multiline stale quotations are removed for both Code Critic and Text.
    for pid in ("builtin:code_critic", "builtin:text"):
        p = Project.create(tmp_path / f"multi-{pid.split(':')[1]}.qlx", "Multi")
        try:
            src = sources.add_text(
                p, "Recording",
                "Trust line one\ncontinuation secret line two\ncare follows.")
            turn = ai_chat.send_message(
                p, "trust", prompt_id=pid, source_ids=[src["item_id"]])
            sources.update_text(p, src["item_id"], "Gone\nnew")
            saved = ai_chat.save_message_as_memo(
                p, turn["session"]["id"], turn["message"]["id"])
            assert saved["stale_citations_omitted"] == 1
            text = p.scalar(
                "SELECT plain_text FROM sources WHERE item_id = ?",
                (saved["memo"]["item_id"],))
            assert "Trust line one" not in text
            assert "continuation secret" not in text
            assert "care follows" not in text
        finally:
            p.close()


def test_third_round_highwater_and_render_unused_variable(tmp_path):
    p = Project.create(tmp_path / "versions.qlx", "Versions")
    try:
        ai_prompts.update_prompt(p, "builtin:topic", body="one")
        ai_prompts.update_prompt(p, "builtin:topic", body="two")
        # Simulate a pre-hardening override: v3 with counter left at 2.
        settings = p.settings()
        settings["ai_prompts"]["meta"]["builtin_versions"]["builtin:topic"] = 2
        p.execute("UPDATE project SET settings = ?", (json.dumps(settings),))
        p.conn.commit()
        ai_prompts.delete_prompt(p, "builtin:topic")
        v = ai_prompts.update_prompt(p, "builtin:topic", body="three")
        assert v["version"] == 4
        # Direct render ignores size limits for variables the template does
        # not reference.
        rendered = ai_prompts.render_prompt(
            p, "builtin:general", variables={"source_text": "x" * 102_000})
        assert "User input" in rendered["rendered"]
    finally:
        p.close()


def test_source_snapshot_and_user_role_memo_privacy(tmp_path):
    import json as _json
    # Saving a user message as a memo and deleting the session must still let
    # withdrawal find the participant name in the memo body.
    p = Project.create(tmp_path / "user-memo.qlx", "User Memo")
    try:
        s = sources.add_text(p, "X", "x")
        c = _consent(p, s["item_id"], "Sam")
        turn = ai_chat.send_message(
            p, "Discuss Sam", prompt_id="builtin:general", title="Review")
        user_mid = turn["session"]["messages"][0]["id"]
        memo = ai_chat.save_message_as_memo(
            p, turn["session"]["id"], user_mid, name="Review")["memo"]
        ai_chat.delete_session(p, turn["session"]["id"])
        privacy.withdraw_consent(p, c["id"])
        assert p.query_one(
            "SELECT 1 FROM items WHERE id = ?", (memo["item_id"],)) is None
    finally:
        p.close()

    # A source edit outside the cited span still invalidates the rendered
    # full-source snapshot embedded in a memo (and consented exports).
    p = Project.create(tmp_path / "snapshot.qlx", "Snapshot")
    try:
        s = sources.add_text(
            p, "Public", "Trust " + "a" * 210 + "\nFirst removed line\nSecond removed line")
        privacy.create_consent(
            p, participant_code="P1", participant_name="Taylor",
            purposes=["quotation"], source_ids=[s["item_id"]])
        turn = ai_chat.send_message(
            p, "trust", prompt_id="builtin:text",
            source_ids=[s["item_id"]], title="Focus")
        sources.update_text(p, s["item_id"], "Trust " + "a" * 210 + "\nRevised")
        saved = ai_chat.save_message_as_memo(
            p, turn["session"]["id"], turn["message"]["id"])
        assert saved["stale_citations_omitted"] >= 1
        text = p.scalar(
            "SELECT plain_text FROM sources WHERE item_id = ?",
            (saved["memo"]["item_id"],))
        assert "First removed line" not in text
        data = exports.build_export_data(
            p, config={"redaction": "consented", "blocks": ["memos"]},
            format="json")
        assert "Second removed line" not in _json.dumps(data)
    finally:
        p.close()

    # A source named "Source" must not delete an unrelated built-in memo via
    # the generated "(No source citations ...)" footer.
    p = Project.create(tmp_path / "source-name.qlx", "Source Name")
    try:
        s = sources.add_text(p, "Source", "example")
        c = privacy.create_consent(
            p, participant_code="P1", participant_name="",
            purposes=["analysis"], source_ids=[s["item_id"]])
        turn = ai_chat.send_message(
            p, "hello", prompt_id="builtin:general", title="Review")
        memo = ai_chat.save_message_as_memo(
            p, turn["session"]["id"], turn["message"]["id"],
            name="Review")["memo"]
        privacy.withdraw_consent(p, c["id"])
        assert p.query_one(
            "SELECT 1 FROM items WHERE id = ?", (memo["item_id"],)) is not None
    finally:
        p.close()
