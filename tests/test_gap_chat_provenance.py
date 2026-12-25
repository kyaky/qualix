"""GAP-IP-12: chat provenance invariants and normal source-deletion scrub."""

from __future__ import annotations

import json

from qualix.db import Project
from qualix.services import ai_chat, coding, items, memos, privacy, sources


def test_load_drops_orphan_source_names_hashes_and_citations(tmp_path):
    p = Project.create(tmp_path / "chat-load.qlx", "Chat Load")
    try:
        src = sources.add_text(p, "Interview", "Trust matters.")
        session = ai_chat.create_session(p, title="Session")
        sent = ai_chat.send_message(
            p, "trust", session_id=session["id"], source_ids=[src["item_id"]])
        settings = p.settings()
        sessions = settings["ai_chat_sessions"]
        msg = sessions[0]["messages"][1]
        msg["source_names"]["dead-source"] = "Orphan Secret"
        msg["source_hashes"]["dead-source"] = "hash"
        msg["citations"].append({
            "source_id": "dead-source", "source_name": "Orphan Secret",
            "start": 0, "length": 5, "text": "Trust",
        })
        p.update_settings(ai_chat_sessions=sessions)
        loaded = ai_chat.get_session(p, session["id"])
        assistant = loaded["messages"][1]
        assert "dead-source" not in assistant["source_names"]
        assert "dead-source" not in assistant["source_hashes"]
        assert all(c["source_id"] != "dead-source"
                   for c in assistant["citations"])
        assert "Trust matters." in assistant["content"]
    finally:
        p.close()


def test_save_normalizes_orphan_provenance(tmp_path):
    p = Project.create(tmp_path / "chat-save.qlx", "Chat Save")
    try:
        src = sources.add_text(p, "Interview", "Trust matters.")
        session = ai_chat.create_session(p, title="Session")
        # Save is called by send_message; then verify a crafted payload cannot
        # survive a subsequent _save round-trip.
        ai_chat.send_message(p, "trust", session_id=session["id"],
                             source_ids=[src["item_id"]])
        sessions = ai_chat._load(p)
        sessions[0]["messages"][1]["source_names"]["orphan"] = "Secret"
        ai_chat._save(p, sessions)
        stored = p.settings()["ai_chat_sessions"][0]["messages"][1]
        assert "orphan" not in stored["source_names"]
    finally:
        p.close()


def test_withdrawal_drops_orphan_provenance_and_removes_withdrawn_source(tmp_path):
    p = Project.create(tmp_path / "chat-withdraw.qlx", "Chat Withdraw")
    try:
        src = sources.add_text(p, "P02 interview", "Private trust quote.")
        code = coding.create_code(p, "Trust")
        coding.code_span(p, code["id"], src["item_id"], 0, 5)
        session = ai_chat.create_session(p, title="Session")
        sent = ai_chat.send_message(
            p, "trust", session_id=session["id"], source_ids=[src["item_id"]])
        settings = p.settings()
        msg = settings["ai_chat_sessions"][0]["messages"][1]
        msg["source_names"]["dead-source-id"] = "Orphan Secret"
        msg["source_hashes"]["dead-source-id"] = "deadbeef"
        p.update_settings(ai_chat_sessions=settings["ai_chat_sessions"])
        consent = privacy.create_consent(
            p, participant_code="P02", participant_name="Jane Doe",
            purposes=["analysis"], source_ids=[src["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        blob = json.dumps(p.settings())
        assert "dead-source-id" not in blob
        assert "Orphan Secret" not in blob
        assert src["item_id"] not in blob
        raw = p.path.read_bytes()
        assert b"dead-source-id" not in raw
        assert b"Orphan Secret" not in raw
    finally:
        p.close()


def test_normal_source_delete_scrubs_chat_session_and_memo_provenance(tmp_path):
    p = Project.create(tmp_path / "chat-delete.qlx", "Chat Delete")
    try:
        src = sources.add_text(p, "Interview A", "Trust matters in the community.")
        session = ai_chat.create_session(p, title="Session")
        sent = ai_chat.send_message(
            p, "trust", session_id=session["id"], source_ids=[src["item_id"]])
        saved = ai_chat.save_message_as_memo(
            p, session["id"], sent["message"]["id"], name="Chat memo")
        memo_id = saved["memo"]["item_id"]
        items.delete(p, src["item_id"])
        loaded = ai_chat.get_session(p, session["id"])
        assistant = loaded["messages"][1]
        assert assistant["source_ids"] == []
        assert assistant["source_ids_redacted"] is True
        assert assistant["source_names"] == {}
        assert assistant["source_hashes"] == {}
        assert assistant["citations"] == []
        assert assistant["content"] == "[redacted]"
        meta = json.loads(p.scalar(
            "SELECT metadata FROM sources WHERE item_id = ?", (memo_id,)))
        assert meta.get("origin") == "ai_chat"
        assert meta.get("source_ids") == []
        assert meta.get("source_ids_redacted") is True
        assert meta.get("source_names") == {}
        assert not meta.get("source_hashes")
        assert "Interview A" not in json.dumps(meta)
        assert items.get(p, memo_id) is not None
    finally:
        p.close()


def test_offline_chat_never_cites_text_beyond_rendered_99k_limit(tmp_path):
    p = Project.create(tmp_path / "chat-cap.qlx", "Chat Cap")
    try:
        src = sources.add_text(
            p, "Long Interview", "x" * 101_977 + " secretmarker")
        session = ai_chat.create_session(p, title="Long")
        sent = ai_chat.send_message(
            p, "secretmarker", session_id=session["id"],
            source_ids=[src["item_id"]])
        citations = sent["message"]["citations"]
        assert citations == []
        assert all(c["start"] < 99_000 for c in citations)
    finally:
        p.close()


def test_citation_filter_requires_source_specific_rendered_span(tmp_path):
    p = Project.create(tmp_path / "chat-source-specific.qlx", "Chat Source")
    try:
        src_a = sources.add_text(p, "Source A", "shared phrase only here")
        src_b = sources.add_text(p, "Source B", "shared phrase only here")
        # The rendered prompt contains only Source B's block.
        rendered = "## Source B\nshared phrase only here"
        citations = [
            {"source_id": src_a["item_id"], "source_name": "Source A",
             "start": 0, "length": 13, "text": "shared phrase"},
            {"source_id": src_b["item_id"], "source_name": "Source B",
             "start": 0, "length": 13, "text": "shared phrase"},
        ]
        kept = ai_chat._filter_citations_for_rendered(
            p, citations, [src_a["item_id"], src_b["item_id"]], rendered)
        assert [c["source_id"] for c in kept] == [src_b["item_id"]]
        # A quote under the wrong offset in the correct block is rejected too.
        shifted = [{"source_id": src_b["item_id"], "source_name": "Source B",
                    "start": 7, "length": 13, "text": "shared phrase"}]
        assert ai_chat._filter_citations_for_rendered(
            p, shifted, [src_b["item_id"]], rendered) == []
    finally:
        p.close()
