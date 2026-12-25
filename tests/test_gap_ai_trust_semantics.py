"""GAP-AI-01: source-aware default prompts, citation boundaries, consent parity."""

from __future__ import annotations

import pytest

from qualix.db import Project
from qualix.services import ai, ai_chat, privacy, sources


def test_default_prompt_sends_attached_source_and_citation_starts_at_boundary(tmp_path):
    p = Project.create(tmp_path / "ai-trust.qlx", "AI Trust")
    try:
        text = ("The quokka study found strong results. "
                "The community discussed trust in local institutions.")
        src = sources.add_text(p, "Interview", text)
        turn = ai_chat.send_message(
            p, "What did they say about trust?", prompt_id="builtin:general",
            source_ids=[src["item_id"]])
        content = turn["message"]["content"]
        # The default general template has no {{source_text}} placeholder, yet
        # the rendered request must include attached source material.
        assert "Attached source material" in content
        assert "The community discussed trust in local institutions." in content
        cites = turn["message"]["citations"]
        assert cites
        # Citation starts at a sentence/word boundary, never mid-word.
        assert cites[0]["text"].startswith("The community discussed trust")
        assert cites[0]["start"] == text.index("The community discussed")
    finally:
        p.close()


def test_coding_provider_gate_matches_chat_for_unlinked_and_expired_sources(tmp_path):
    p = Project.create(tmp_path / "ai-gate.qlx", "AI Gate")
    try:
        src = sources.add_text(p, "Interview", "I love fishing.")
        ai.set_ai_enabled(p, True)
        cfg = {"kind": "openai_compatible",
               "base_url": "http://127.0.0.1:9/v1",
               "model": "local-test-model", "timeout": 1.0}
        with pytest.raises(PermissionError, match="no recorded participant consent"):
            ai.preview_provider_run(p, src["item_id"], cfg)
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["ai_processing"],
            source_ids=[src["item_id"]])
        assert ai.preview_provider_run(p, src["item_id"], cfg)["consent_token"]
        privacy.update_consent(
            p, consent["id"], expires_at="2020-01-01T00:00:00Z")
        with pytest.raises(PermissionError, match="ai_processing"):
            ai.preview_provider_run(p, src["item_id"], cfg)
    finally:
        p.close()


def test_preview_provider_requires_project_ai_enabled(tmp_path):
    import json
    p = Project.create(tmp_path / "ai-off.qlx", "AI Off")
    try:
        src = sources.add_text(p, "Interview", "I love fishing.")
        privacy.create_consent(
            p, participant_code="P01", purposes=["ai_processing"],
            source_ids=[src["item_id"]])
        cfg = {"kind": "openai_compatible",
               "base_url": "http://127.0.0.1:9/v1",
               "model": "local-test-model", "timeout": 1.0}
        with pytest.raises(PermissionError, match="disabled"):
            ai.preview_provider_run(p, src["item_id"], cfg)
    finally:
        p.close()
