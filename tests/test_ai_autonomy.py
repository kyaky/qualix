"""AI-05 deterministic autonomy policy, exception queue, lock and API/CLI."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from qualix.db import ConflictError, Project
from qualix.services import ai as ai_svc
from qualix.services import ai_autonomy as auto_svc
from qualix.services import audit, coding, privacy, sources
from qualix.web.app import create_app


def _owner(project) -> str:
    return project.scalar(
        "SELECT id FROM users ORDER BY created_at, id LIMIT 1")


def _future(hours: int = 1) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _set(project, **kwargs):
    kwargs.setdefault("user_id", _owner(project))
    return auto_svc.set_autonomy(project, **kwargs)


def _lock(project, **kwargs):
    kwargs.setdefault("user_id", _owner(project))
    return auto_svc.lock_autonomy(project, **kwargs)


def _resolve(project, exception_id, action, **kwargs):
    kwargs.setdefault("user_id", _owner(project))
    return auto_svc.resolve_exception(project, exception_id, action, **kwargs)


def _setup(project) -> dict:
    src = sources.add_text(
        project, "Interview",
        "I love fishing. The river is calm and the sky is blue.")
    codes = {name: coding.create_code(project, name)["id"]
             for name in ("Fishing", "Environment", "Denied", "Low")}
    return {"src": src["item_id"], **codes}


def _run(project, source_id, suggestions, *, template=""):
    return ai_svc.run_fake_suggestions(
        project, source_id, suggestions=suggestions,
        prompt_name="coding", prompt_template=template)


def _suggestion(code_name, quote, confidence):
    return {"code_name": code_name, "quote": quote,
            "rationale": "r", "confidence": confidence}


def test_autonomy_defaults_escalation_phrases_and_policy_validation(tmp_path):
    p = Project.create(tmp_path / "auto-defaults.qlx", "Autonomy defaults")
    try:
        st = auto_svc.settings(p)
        assert st["mode"] == "review"
        assert st["default_mode"] == "review"
        assert st["full_auto_default_hidden"] is True
        assert st["advanced_modes_hidden"] is True
        assert st["modes"] == ["review", "cruise"]
        assert "full_auto" not in st["modes"]
        assert "confirm_phrases" not in st and "unlock_confirm_phrase" not in st
        assert st["locked"] is False
        assert st["policy"] == auto_svc.DEFAULT_POLICY
        assert st["exceptions"] == {"open": 0, "total": 0}

        st = _set(
            p, policy={"min_confidence": 0.8, "max_auto_confirms_per_run": 4})
        assert st["policy"]["min_confidence"] == 0.8
        assert st["policy"]["max_auto_confirms_per_run"] == 4
        assert st["policy"]["max_auto_confirms_per_source"] == 5
        assert st["mode"] == "review"

        for kwargs in (
            {"mode": "cruise"},
            {"mode": "cruise", "confirm": "ENABLE FULL AUTO"},
            {"mode": "full_auto"},
            {"mode": "full_auto", "confirm": "ENABLE CRUISE"},
        ):
            with pytest.raises(ValueError):
                _set(p, **kwargs)
        assert auto_svc.settings(p)["mode"] == "review"

        st = _set(
            p, mode="cruise", confirm="ENABLE CRUISE")
        assert st["mode"] == "cruise"
        with pytest.raises(ValueError):
            _set(p, policy={"min_confidence": 0.7})
        st = _set(
            p, policy={"min_confidence": 0.7}, confirm="ENABLE CRUISE")
        assert st["policy"]["min_confidence"] == 0.7
        st = _set(
            p, mode="full_auto", confirm="ENABLE FULL AUTO",
            expires_at=_future())
        assert st["mode"] == "full_auto"
        # Downgrading to review never needs a phrase.
        st = _set(p, mode="review")
        assert st["mode"] == "review"

        bad_policies = [
            {"unknown": 1},
            {"min_confidence": True},
            {"min_confidence": 1.1},
            {"min_confidence": float("nan")},
            {"max_auto_confirms_per_run": 0},
            {"max_auto_confirms_per_source": 1001},
            {"max_auto_confirms_per_run": True},
            {"allowed_code_ids": "abc"},
            {"allowed_code_ids": [""]},
            {"denied_code_ids": [1]},
            {"allowed_code_ids": ["c1"], "denied_code_ids": ["c1"]},
            {"require_consent": 1},
        ]
        for policy in bad_policies:
            with pytest.raises(ValueError):
                _set(p, policy=policy)
        with pytest.raises(ValueError):
            _set(p)
        with pytest.raises(ValueError):
            _set(p, mode="admin")
        with pytest.raises(ValueError):
            _set(p, policy={"min_confidence": 0.5},
                 user_id="missing-user")
        assert auto_svc.settings(p)["policy"]["min_confidence"] == 0.7

        events = [dict(r) for r in p.query(
            "SELECT event_type, detail FROM event_log "
            "WHERE event_type = 'ai.autonomy.changed' ORDER BY seq")]
        assert len(events) == 5
        assert json.loads(events[1]["detail"])["to_mode"] == "cruise"
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_autonomy_lock_blocks_changes_ai_toggle_and_evaluation(tmp_path):
    p = Project.create(tmp_path / "auto-lock.qlx", "Autonomy lock")
    try:
        ids = _setup(p)
        ai_svc.set_ai_enabled(p, True)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95)])
        _set(p, mode="cruise", confirm="ENABLE CRUISE")
        st = _lock(
            p, locked=True, actor="lecturer", reason="class exercise")
        assert st["locked"] is True
        assert st["locked_by"] == "lecturer"
        assert st["locked_reason"] == "class exercise"
        assert st["locked_at"]
        with pytest.raises(PermissionError):
            _set(p, mode="review")
        with pytest.raises(PermissionError):
            _set(
                p, policy={"min_confidence": 0.5},
                confirm="ENABLE CRUISE")
        with pytest.raises(PermissionError):
            ai_svc.set_ai_enabled(p, False)
        with pytest.raises(PermissionError):
            auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert ai_svc.ai_settings(p)["autonomy_locked"] is True
        assert ai_svc.ai_settings(p)["autonomy_mode"] == "cruise"
        # Lock state persists in safe settings; no secret state involved.
        assert auto_svc.settings(p)["locked"] is True

        with pytest.raises(ValueError):
            _lock(p, locked=False)
        with pytest.raises(ValueError):
            _lock(p, locked=False, confirm="wrong")
        assert auto_svc.settings(p)["locked"] is True
        st = _lock(
            p, locked=False, confirm="UNLOCK AUTONOMY")
        assert st["locked"] is False and st["locked_by"] is None
        _set(p, mode="review")
        ai_svc.set_ai_enabled(p, False)
        assert auto_svc.settings(p)["mode"] == "review"

        events = {r["event_type"] for r in p.query(
            "SELECT event_type FROM event_log")}
        assert {"ai.autonomy.locked", "ai.autonomy.unlocked"} <= events
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_review_mode_does_not_auto_confirm_or_queue(tmp_path):
    p = Project.create(tmp_path / "auto-review.qlx", "Autonomy review")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.99)])
        result = auto_svc.evaluate_run(
            p, run_id=run["run"]["id"], user_id=None)
        assert result["mode"] == "review"
        assert result["evaluated"] == 0
        assert result["auto_confirmed"] == []
        assert result["exceptions"] == []
        assert "review" in result["note"]
        sug = run["suggestions"][0]
        assert ai_svc.get_suggestion(p, sug["id"])["status"] == "suggested"
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 0
        assert auto_svc.list_exceptions(p, status="all") == []
    finally:
        p.close()


def test_cruise_auto_confirms_policy_matches_and_queues_exceptions(tmp_path):
    p = Project.create(tmp_path / "auto-cruise.qlx", "Autonomy cruise")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95),
            _suggestion("Environment", "The river is calm", 0.5),
            _suggestion("Denied", "the sky is blue", 0.97),
        ])
        _set(
            p, mode="cruise", confirm="ENABLE CRUISE",
            policy={"min_confidence": 0.9,
                    "denied_code_ids": [ids["Denied"]]})
        result = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert result["evaluated"] == 3
        assert len(result["auto_confirmed"]) == 1
        assert result["auto_confirmed"][0]["suggestion_id"] == \
            run["suggestions"][0]["id"]
        assert result["auto_rejected"] == []
        reasons = {e["reason"] for e in result["exceptions"]}
        assert reasons == {"low_confidence", "code_denied"}
        assert result["open_exceptions"] == 2

        confirmed = ai_svc.get_suggestion(p, run["suggestions"][0]["id"])
        assert confirmed["status"] == "confirmed"
        assert "auto-confirmed" in confirmed["decision_note"]
        assert p.scalar(
            "SELECT COUNT(*) FROM coding_references "
            "WHERE ai_suggestion_id = ?", (confirmed["id"],)) == 1
        assert ai_svc.get_suggestion(
            p, run["suggestions"][1]["id"])["status"] == "suggested"
        assert ai_svc.get_suggestion(
            p, run["suggestions"][2]["id"])["status"] == "suggested"

        ev = [json.loads(r["detail"]) for r in p.query(
            "SELECT detail FROM event_log "
            "WHERE event_type = 'ai.suggestion_confirmed'")]
        assert ev[-1]["decision_source"] == "autonomy"
        auto_events = [json.loads(r["detail"]) for r in p.query(
            "SELECT detail FROM event_log "
            "WHERE event_type = 'ai.autonomy.auto_confirmed'")]
        assert len(auto_events) == 1
        assert auto_events[0]["mode"] == "cruise"

        exceptions = auto_svc.list_exceptions(p, status="open")
        assert len(exceptions) == 2
        for entry in exceptions:
            assert entry["status"] == "open"
            assert "quote" not in entry and "rationale" not in entry
            assert "fishing" not in json.dumps(entry).lower()
        # Re-evaluating does not duplicate open exceptions.
        again = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert again["auto_confirmed"] == []
        assert len(again["exceptions"]) == 2
        assert len(auto_svc.list_exceptions(p, status="open")) == 2

        low = next(e for e in exceptions if e["reason"] == "low_confidence")
        resolved = _resolve(
            p, low["id"], "confirm", note="looks right")
        assert resolved["exception"]["status"] == "resolved"
        assert resolved["exception"]["resolution"] == "confirmed"
        assert resolved["suggestion"]["status"] == "confirmed"
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 2
        with pytest.raises(ConflictError):
            _resolve(p, low["id"], "confirm")
        denied = next(e for e in exceptions if e["reason"] == "code_denied")
        dismissed = _resolve(p, denied["id"], "dismiss")
        assert dismissed["exception"]["status"] == "dismissed"
        assert ai_svc.get_suggestion(
            p, run["suggestions"][2]["id"])["status"] == "suggested"
        assert auto_svc.list_exceptions(p, status="open") == []
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_full_auto_auto_rejects_quality_and_queues_safety(tmp_path):
    p = Project.create(tmp_path / "auto-full.qlx", "Autonomy full")
    try:
        ids = _setup(p)
        other = sources.add_text(p, "Pending source", "I also love fishing.")
        privacy.create_consent(
            p, participant_code="P01", status="pending",
            purposes=["analysis", "ai_processing"],
            source_ids=[other["item_id"]])
        run1 = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95),
            _suggestion("Low", "I love fishing", 0.4),
            _suggestion("Denied", "the sky is blue", 0.95),
        ])
        run2 = _run(p, other["item_id"], [
            _suggestion("Fishing", "fishing", 0.99),
        ])
        _set(
            p, mode="full_auto", confirm="ENABLE FULL AUTO",
            expires_at=_future(), policy={"min_confidence": 0.9,
                    "denied_code_ids": [ids["Denied"]]})
        result = auto_svc.evaluate_run(p)
        assert result["mode"] == "full_auto"
        assert len(result["auto_confirmed"]) == 1
        assert len(result["auto_rejected"]) == 2
        rejected = {r["reason"] for r in result["auto_rejected"]}
        assert rejected == {"low_confidence", "code_denied"}
        assert len(result["exceptions"]) == 1
        assert result["exceptions"][0]["reason"] == "consent_required"
        assert result["exceptions"][0]["source_id"] == other["item_id"]

        for sug, expected in zip(run1["suggestions"],
                                 ("confirmed", "rejected", "rejected")):
            assert ai_svc.get_suggestion(p, sug["id"])["status"] == expected
        assert ai_svc.get_suggestion(
            p, run2["suggestions"][0]["id"])["status"] == "suggested"
        # Safety exception is not auto-rejected in full_auto mode.
        assert p.scalar(
            "SELECT COUNT(*) FROM ai_suggestions WHERE status='rejected'") == 2
        rej_events = [json.loads(r["detail"]) for r in p.query(
            "SELECT detail FROM event_log "
            "WHERE event_type = 'ai.suggestion_rejected'")]
        assert all(e["decision_source"] == "autonomy" for e in rej_events)
        assert len(rej_events) == 2
        # Auto-rejection is a normal journaled command and can be undone.
        undone = audit.undo_last(p)
        assert undone["undone"] is True
        assert p.scalar(
            "SELECT COUNT(*) FROM ai_suggestions WHERE status='rejected'") == 1
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_auto_confirmation_is_reversible_with_undo(tmp_path):
    p = Project.create(tmp_path / "auto-undo.qlx", "Autonomy undo")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.99)])
        _set(
            p, mode="cruise", confirm="ENABLE CRUISE",
            policy={"min_confidence": 0.8})
        result = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert len(result["auto_confirmed"]) == 1
        sug_id = run["suggestions"][0]["id"]
        assert ai_svc.get_suggestion(p, sug_id)["status"] == "confirmed"
        undone = audit.undo_last(p)
        assert undone["undone"] is True
        assert undone["command_type"] == "ai.confirm"
        assert ai_svc.get_suggestion(p, sug_id)["status"] == "suggested"
        assert p.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE ai_suggestion_id = ?",
            (sug_id,)) == 0
        # Re-evaluation after undo confirms again deterministically.
        again = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert len(again["auto_confirmed"]) == 1
        assert ai_svc.get_suggestion(p, sug_id)["status"] == "confirmed"
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_policy_limits_and_safety_exceptions(tmp_path):
    p = Project.create(tmp_path / "auto-limits.qlx", "Autonomy limits")
    try:
        ids = _setup(p)
        # Two high-confidence matches: per-run limit allows one auto-confirm.
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95),
            _suggestion("Environment", "The river is calm", 0.95),
        ])
        _set(
            p, mode="cruise", confirm="ENABLE CRUISE",
            policy={"min_confidence": 0.9, "max_auto_confirms_per_run": 1})
        result = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert len(result["auto_confirmed"]) == 1
        assert [e["reason"] for e in result["exceptions"]] == [
            "run_limit_reached"]
        # Per-source limit within one evaluation: run limit is high.
        run2 = _run(p, ids["src"], [
            _suggestion("Environment", "the sky is blue", 0.95),
            _suggestion("Low", "I love fishing", 0.95),
        ])
        _set(
            p, policy={"min_confidence": 0.9,
                       "max_auto_confirms_per_run": 10,
                       "max_auto_confirms_per_source": 1},
            confirm="ENABLE CRUISE")
        res2 = auto_svc.evaluate_run(p, run_id=run2["run"]["id"])
        # Limits are cumulative: the source already has one policy
        # auto-confirmation from the earlier evaluation.
        assert res2["auto_confirmed"] == []
        assert {e["reason"] for e in res2["exceptions"]} == {
            "source_limit_reached"}
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_stale_duplicate_code_missing_and_consent_exceptions(tmp_path):
    # duplicate reference
    p = Project.create(tmp_path / "auto-dup.qlx", "Dup")
    try:
        ids = _setup(p)
        coding.code_span(p, ids["Fishing"], ids["src"], 7, 7)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95)])
        _set(
            p, mode="cruise", confirm="ENABLE CRUISE",
            policy={"min_confidence": 0.5})
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert [e["reason"] for e in res["exceptions"]] == [
            "duplicate_reference"]
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 1
    finally:
        p.close()

    # stale source (hash/span mismatch without changing suggestion status)
    p = Project.create(tmp_path / "auto-stale.qlx", "Stale")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95)])
        with p.transaction():
            p.execute("UPDATE sources SET plain_text = ? WHERE item_id = ?",
                      ("completely different text", ids["src"]))
        _set(
            p, mode="cruise", confirm="ENABLE CRUISE",
            policy={"min_confidence": 0.5})
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert [e["reason"] for e in res["exceptions"]] == ["stale_source"]
        assert ai_svc.get_suggestion(
            p, run["suggestions"][0]["id"])["status"] == "suggested"
    finally:
        p.close()

    # missing code (e.g. legacy orphan after code removal)
    p = Project.create(tmp_path / "auto-code.qlx", "Missing code")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95)])
        with p.transaction():
            p.execute("UPDATE ai_suggestions SET code_id = NULL WHERE id = ?",
                      (run["suggestions"][0]["id"],))
        _set(
            p, mode="cruise", confirm="ENABLE CRUISE",
            policy={"min_confidence": 0.5})
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert [e["reason"] for e in res["exceptions"]] == ["code_missing"]
    finally:
        p.close()

    # pending consent linked to the source
    p = Project.create(tmp_path / "auto-consent.qlx", "Consent")
    try:
        ids = _setup(p)
        privacy.create_consent(
            p, participant_code="P01", status="pending",
            purposes=["analysis", "ai_processing"], source_ids=[ids["src"]])
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95)])
        _set(
            p, mode="cruise", confirm="ENABLE CRUISE",
            policy={"min_confidence": 0.5})
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert [e["reason"] for e in res["exceptions"]] == ["consent_required"]
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 0
    finally:
        p.close()


def test_exception_resolution_stale_and_privacy_purge_cleanup(tmp_path):
    p = Project.create(tmp_path / "auto-privacy.qlx", "Autonomy privacy")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.4)])
        _set(
            p, mode="cruise", confirm="ENABLE CRUISE",
            policy={"min_confidence": 0.9})
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        exc_id = res["exceptions"][0]["id"]
        with p.transaction():
            p.execute("UPDATE sources SET plain_text = ? WHERE item_id = ?",
                      ("changed text", ids["src"]))
            new_hash = ai_svc.source_hash("changed text")
            p.execute(
                "UPDATE ai_suggestions SET source_hash = ? WHERE id = ?",
                (new_hash, run["suggestions"][0]["id"]))
            p.execute(
                "UPDATE ai_runs SET source_hash = ? WHERE source_id = ?",
                (new_hash, ids["src"]))
        stale = _resolve(p, exc_id, "confirm")
        assert stale["stale"] is True
        assert stale["exception"]["status"] == "stale"
        assert ai_svc.get_suggestion(
            p, run["suggestions"][0]["id"])["status"] == "stale"

        # Open exception on a source that is later withdrawn is removed from
        # settings by the privacy purge engine.
        p2_src = sources.add_text(
            p, "Withdraw me", "I love fishing very much.")
        run2 = _run(p, p2_src["item_id"], [
            _suggestion("Fishing", "fishing", 0.2)])
        res2 = auto_svc.evaluate_run(p, run_id=run2["run"]["id"])
        assert len(res2["exceptions"]) == 1
        assert auto_svc.settings(p)["exceptions"]["open"] == 1
        consent = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis", "ai_processing"],
            source_ids=[p2_src["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        remaining = auto_svc.list_exceptions(p, status="all")
        assert all(e["source_id"] != p2_src["item_id"] for e in remaining)
        assert auto_svc.settings(p)["exceptions"]["open"] == 0
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_owner_expiry_and_full_auto_hidden_controls(tmp_path):
    p = Project.create(tmp_path / "auto-owner.qlx", "Autonomy owner")
    try:
        ids = _setup(p)
        owner = _owner(p)
        # Add a second non-owner user.
        with p.transaction():
            p.execute(
                "INSERT INTO users(id, name, initials, color_argb, created_at) "
                "VALUES ('user-two', 'Second', 'S', 0, ?)", (audit.utcnow(),))
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95)])
        # Cruise (explicit phrase) is allowed for any project user.
        cruise = auto_svc.set_autonomy(
            p, mode="cruise", confirm="ENABLE CRUISE", user_id="user-two")
        assert cruise["mode"] == "cruise"
        assert cruise["full_auto_authorized_by"] is None
        with pytest.raises(PermissionError):
            auto_svc.set_autonomy(
                p, mode="full_auto", confirm="ENABLE FULL AUTO",
                expires_at=_future(), user_id="user-two")
        with pytest.raises(ValueError):
            auto_svc.set_autonomy(
                p, mode="cruise", confirm="ENABLE CRUISE", user_id=None)
        with pytest.raises(ValueError):
            auto_svc.set_autonomy(
                p, mode="full_auto", confirm="ENABLE FULL AUTO",
                user_id=owner)
        with pytest.raises(ValueError):
            auto_svc.set_autonomy(
                p, mode="full_auto", confirm="ENABLE FULL AUTO",
                expires_at="2000-01-01T00:00:00Z", user_id=owner)
        with pytest.raises(ValueError):
            auto_svc.set_autonomy(
                p, mode="full_auto", confirm="ENABLE FULL AUTO",
                expires_at=_future(hours=24 * 40), user_id=owner)
        with pytest.raises(ValueError):
            auto_svc.set_autonomy(
                p, mode="full_auto", confirm="ENABLE FULL AUTO",
                expires_at="2026-1-1T00:00:00Z", user_id=owner)

        st = auto_svc.set_autonomy(
            p, mode="cruise", confirm="ENABLE CRUISE", user_id=owner)
        assert st["mode"] == "cruise"
        assert "full_auto" not in st["modes"]
        assert "confirm_phrases" not in st
        assert "unlock_confirm_phrase" not in st
        st = auto_svc.set_autonomy(
            p, mode="full_auto", confirm="ENABLE FULL AUTO",
            expires_at=_future(2), user_id=owner)
        assert st["mode"] == "full_auto"
        assert st["full_auto_active"] is True
        assert st["full_auto_authorized_by"] == owner
        assert st["full_auto_authorized_at"]
        assert st["full_auto_expires_at"]

        # Force expiry by rewriting the stored expiry into the past.
        cfg = p.settings()["ai"]
        cfg["autonomy"] = dict(cfg["autonomy"])
        cfg["autonomy"]["full_auto_expires_at"] = "2000-01-01T00:00:00Z"
        with p.transaction():
            p.execute(
                "UPDATE project SET settings = ?", (json.dumps(p.settings() | {"ai": cfg}),))
        view = auto_svc.settings(p)
        assert view["mode"] == "review"
        assert view["full_auto_expired"] is True
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert res["mode"] == "review"
        assert "expired" in res["note"]
        assert auto_svc.settings(p)["mode"] == "review"
        assert any(r["event_type"] == "ai.autonomy.expired"
                   for r in p.query("SELECT event_type FROM event_log"))
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 0

        # Lock may be set by another user, but only the owner can unlock.
        _lock(p, locked=True, actor="Second", user_id="user-two")
        with pytest.raises(PermissionError):
            auto_svc.lock_autonomy(
                p, locked=False, confirm="UNLOCK AUTONOMY", user_id="user-two")
        st = auto_svc.lock_autonomy(
            p, locked=False, confirm="UNLOCK AUTONOMY", user_id=owner)
        assert st["locked"] is False
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_partial_policy_merge_and_overflow_confidence(tmp_path):
    p = Project.create(tmp_path / "auto-merge.qlx", "Partial policy")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Denied", "the sky is blue", 0.95)])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"denied_code_ids": [ids["Denied"]]})
        # Partial policy update keeps existing restrictions.
        st = _set(p, policy={"min_confidence": 0.8},
                  confirm="ENABLE CRUISE")
        assert st["policy"]["denied_code_ids"] == [ids["Denied"]]
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert res["auto_confirmed"] == []
        assert [e["reason"] for e in res["exceptions"]] == ["code_denied"]
        for value in (10 ** 400, float("inf")):
            with pytest.raises(ValueError):
                _set(p, policy={"min_confidence": value},
                     confirm="ENABLE CRUISE")
        # Explicit empty list clears the restriction.
        st = _set(p, policy={"denied_code_ids": []}, confirm="ENABLE CRUISE")
        assert st["policy"]["denied_code_ids"] == []
    finally:
        p.close()


def test_disclosure_and_exports_distinguish_human_and_autonomy(tmp_path):
    p = Project.create(tmp_path / "auto-disclosure.qlx", "Disclosure")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95),
            _suggestion("Environment", "The river is calm", 0.4),
        ])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9})
        auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        ai_svc.confirm_suggestion(
            p, run["suggestions"][1]["id"], note="human review")
        stmt = ai_svc.use_statement(p)
        assert stmt["suggestions"]["confirmed"] == 2
        assert stmt["confirmed_by_human"] == 1
        assert stmt["confirmed_by_autonomy"] == 1
        assert stmt["human_confirmed_only"] is False
        stats = audit.stats(p)["ai"]
        assert stats["confirmed_by_human"] == 1
        assert stats["confirmed_by_autonomy"] == 1
        assert stats["human_confirmed_only"] is False

        from qualix.services import audit_export as audit_export_svc
        from qualix.services import exports as exports_svc
        for fmt in ("json", "html", "md"):
            text = audit_export_svc.build_audit_export(
                p, fmt, generated_at="2026-05-01T12:00:00Z").data.decode()
            if fmt == "json":
                data = json.loads(text)
                assert data["disclosure"]["ai"]["confirmed_by_human"] == 1
                assert data["disclosure"]["ai"]["confirmed_by_autonomy"] == 1
            elif fmt == "md":
                assert "Confirmed by human" in text
                assert "Confirmed by autonomy policy" in text
                assert "require human confirmation." not in text
            else:
                assert "Human-confirmed AI suggestions" in text
                assert "Policy-confirmed AI suggestions" in text
                assert "require human confirmation." not in text
        exported = json.loads(exports_svc.build_export(
            p, "json", config={"blocks": ["ai_statement"]}).data)
        assert exported["ai_statement"]["confirmed_by_human"] == 1
        assert exported["ai_statement"]["confirmed_by_autonomy"] == 1
        assert exported["ai_statement"]["human_confirmed_only"] is False
    finally:
        p.close()


def test_locked_resolve_source_edit_reconciliation_and_undo_queue(tmp_path):
    p = Project.create(tmp_path / "auto-reconcile.qlx", "Reconcile")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.4)])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9})
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        exc_id = res["exceptions"][0]["id"]
        # Lock blocks exception resolution (audited scope: lock freezes
        # autonomy including queue actions).
        _lock(p, locked=True, actor="lecturer", reason="class")
        with pytest.raises(PermissionError):
            _resolve(p, exc_id, "confirm")
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 0
        _lock(p, locked=False, confirm="UNLOCK AUTONOMY")

        # Resolve then undo: the exception reopens because the suggestion is
        # back to suggested.
        done = _resolve(p, exc_id, "confirm", note="ok")
        assert done["exception"]["status"] == "resolved"
        assert len(auto_svc.list_exceptions(p, status="open")) == 0
        assert audit.undo_last(p)["undone"] is True
        reopened = auto_svc.list_exceptions(p, status="open")
        assert len(reopened) == 1 and reopened[0]["id"] == exc_id
        assert reopened[0]["resolution"] is None

        # Real source edit through sources.update_text marks the suggestion
        # stale; resolving confirm reconciles the exception instead of
        # leaving it open with HTTP 409 forever.
        sources.update_text(
            p, ids["src"], "The content changed completely.")
        stale = _resolve(p, exc_id, "confirm")
        assert stale["stale"] is True
        assert stale["exception"]["status"] == "stale"
        assert auto_svc.list_exceptions(p, status="open") == []
        assert len(auto_svc.list_exceptions(p, status="stale")) == 1

        # Undoing ai.run removes suggestions; dangling exceptions are pruned.
        p2 = Project.create(tmp_path / "auto-run-undo.qlx", "Run undo")
        try:
            ids2 = _setup(p2)
            run2 = _run(p2, ids2["src"], [
                _suggestion("Fishing", "fishing", 0.4)])
            _set(p2, mode="cruise", confirm="ENABLE CRUISE",
                 policy={"min_confidence": 0.9})
            auto_svc.evaluate_run(p2, run_id=run2["run"]["id"])
            assert len(auto_svc.list_exceptions(p2, status="open")) == 1
            assert audit.undo_last(p2)["command_type"] == "ai.run"
            assert auto_svc.list_exceptions(p2, status="all") == []
            assert auto_svc.settings(p2)["exceptions"]["open"] == 0
        finally:
            p2.close()
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_full_auto_duplicate_safety_precedes_quality_rejection(tmp_path):
    p = Project.create(tmp_path / "auto-dup-full.qlx", "Duplicate safety")
    try:
        ids = _setup(p)
        coding.code_span(p, ids["Fishing"], ids["src"], 7, 7)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.1)])
        _set(p, mode="full_auto", confirm="ENABLE FULL AUTO",
             expires_at=_future(), policy={"min_confidence": 0.9})
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert res["auto_rejected"] == []
        assert [e["reason"] for e in res["exceptions"]] == [
            "duplicate_reference"]
        assert ai_svc.get_suggestion(
            p, run["suggestions"][0]["id"])["status"] == "suggested"
    finally:
        p.close()


def test_lock_reason_and_autonomy_data_redacted_on_withdrawal(tmp_path):
    p = Project.create(tmp_path / "auto-redact.qlx", "Autonomy redact")
    try:
        ids = _setup(p)
        privacy.create_consent(
            p, participant_code="P01", participant_name="Alice Smith",
            purposes=["analysis", "ai_processing"], source_ids=[ids["src"]])
        _lock(p, locked=True, actor="Alice Smith",
              reason="Withdrawal requested by Alice Smith")
        assert "Alice Smith" in json.dumps(p.info())
        consent = p.query_one("SELECT id FROM consent_records LIMIT 1")["id"]
        privacy.withdraw_consent(p, consent)
        info = p.info()
        assert "Alice Smith" not in json.dumps(info)
        assert auto_svc.settings(p)["locked_reason"] == "[redacted]"
        assert auto_svc.settings(p)["locked"] is True
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_withdrawal_literals_preserve_autonomy_cap_disclosure_and_allowlist(tmp_path):
    p = Project.create(tmp_path / "auto-withdraw.qlx", "Autonomy withdraw")
    try:
        src = sources.add_text(
            p, "Target", "I love fishing. The river is calm and sky is blue.")
        fishing = coding.create_code(p, "Fishing")["id"]
        env = coding.create_code(p, "Environment")["id"]
        run = _run(p, src["item_id"], [
            _suggestion("Fishing", "fishing", 0.95),
            _suggestion("Environment", "The river is calm", 0.95),
        ])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9, "max_auto_confirms_per_run": 1})
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert len(res["auto_confirmed"]) == 1
        assert [e["reason"] for e in res["exceptions"]] == [
            "run_limit_reached"]
        # Withdraw an unrelated consent-linked source whose name contains
        # the literal "Cruise" (which also appears in the auto-confirm audit
        # detail as mode:"cruise").
        other = sources.add_text(p, "Cruise interview", "unrelated transcript")
        consent = privacy.create_consent(
            p, participant_code="OTHER", participant_name="Other Person",
            purposes=["analysis"], source_ids=[other["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        stats = audit.stats(p)["ai"]
        assert stats["confirmed_by_autonomy"] == 1
        assert stats["confirmed_by_human"] == 0
        assert stats["human_confirmed_only"] is False
        stmt = ai_svc.use_statement(p)
        assert stmt["confirmed_by_autonomy"] == 1
        assert stmt["human_confirmed_only"] is False
        again = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        # The cumulative run cap still holds after the unrelated withdrawal.
        assert again["auto_confirmed"] == []
        assert [e["reason"] for e in again["exceptions"]] == [
            "run_limit_reached"]
        assert p.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE ai_suggestion_id = ?",
            (run["suggestions"][1]["id"],)) == 0
        # Internal decision provenance is not exposed in project info.
        assert "decisions" not in json.dumps(p.info())
        assert p.self_check()["ok"] is True
    finally:
        p.close()

    # Withdrawing a source that contains the sole allowlisted code must not
    # broaden allowed_code_ids to "unrestricted".
    p = Project.create(tmp_path / "auto-allow.qlx", "Allowlist withdraw")
    try:
        holder = sources.add_text(p, "Holder", "alpha beta gamma")
        allowed = coding.create_code(p, "Allowed")["id"]
        other_code = coding.create_code(p, "Other")["id"]
        with p.transaction():
            # Simulate the allowlisted code living in the withdrawn subtree.
            p.execute("UPDATE items SET parent_id = ? WHERE id = ?",
                      (holder["item_id"], allowed))
        elsewhere = sources.add_text(p, "Elsewhere", "delta epsilon")
        run = _run(p, elsewhere["item_id"], [
            _suggestion("Other", "delta", 0.95)])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9,
                     "allowed_code_ids": [allowed]})
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert res["auto_confirmed"] == []
        assert [e["reason"] for e in res["exceptions"]] == [
            "code_not_allowed"]
        consent = privacy.create_consent(
            p, participant_code="HOLDER", purposes=["analysis"],
            source_ids=[holder["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        policy = auto_svc.settings(p)["policy"]
        assert policy["allowed_code_ids"] == [allowed]
        again = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert again["auto_confirmed"] == []
        assert [e["reason"] for e in again["exceptions"]] == [
            "code_not_allowed"]
        assert p.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE ai_suggestion_id = ?",
            (run["suggestions"][0]["id"],)) == 0
    finally:
        p.close()


def test_consent_without_sources_withdrawal_scrubs_autonomy_settings(tmp_path):
    p = Project.create(tmp_path / "auto-no-source.qlx", "No source consent")
    try:
        _setup(p)
        consent = privacy.create_consent(
            p, participant_code="ALICE", participant_name="Alice Smith",
            contact="alice@example.com", notes="call Alice Smith",
            purposes=["analysis"])
        _lock(p, locked=True, actor="Alice Smith",
              reason="requested by Alice Smith")
        assert "Alice Smith" in json.dumps(p.info())
        privacy.withdraw_consent(p, consent["id"])
        blob = json.dumps(p.info())
        assert "Alice Smith" not in blob
        st = auto_svc.settings(p)
        assert st["locked_reason"] == "[redacted]"
        assert st["locked_by"] == "[redacted]"
        assert st["locked"] is True
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_ai_settings_and_replay_note_reflect_expiry_and_autonomy(tmp_path):
    path = tmp_path / "auto-settings.qlx"
    p = Project.create(path, "Autonomy settings")
    try:
        ids = _setup(p)
        owner = _owner(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95)])
        auto_svc.set_autonomy(
            p, mode="full_auto", confirm="ENABLE FULL AUTO",
            expires_at=_future(2), user_id=owner)
        cfg = p.settings()["ai"]
        cfg["autonomy"] = dict(cfg["autonomy"])
        cfg["autonomy"]["full_auto_expires_at"] = "2000-01-01T00:00:00Z"
        with p.transaction():
            p.execute("UPDATE project SET settings = ?",
                      (json.dumps(p.settings() | {"ai": cfg}),))
        settings = ai_svc.ai_settings(p)
        assert settings["autonomy_mode"] == "review"
        assert settings["full_auto_expired"] is True
        auto_svc.set_autonomy(
            p, mode="cruise", confirm="ENABLE CRUISE", user_id=owner)
        auto_svc.evaluate_run(p, run_id=run["run"]["id"], user_id=owner)
        p.close()
        client = TestClient(create_app(path))
        replay = client.get(
            f"/api/v1/ai/runs/{run['run']['id']}").json()["replay"]
        assert "human confirms each" not in replay["note"]
        assert "decision_source" in replay["note"]
        assert "undo" in replay["note"]
    finally:
        try:
            p.close()
        except Exception:
            pass


def test_use_statement_snapshot_under_concurrent_confirmation(tmp_path, monkeypatch):
    path = tmp_path / "auto-statement-snap.qlx"
    p = Project.create(path, "Statement snapshot")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.4)])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9})
        auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        sug_id = run["suggestions"][0]["id"]
        orig = audit.confirmed_decision_counts
        state = {"done": False}

        def hook(project, **kwargs):
            if not state["done"]:
                state["done"] = True
                conn = sqlite3.connect(path, timeout=5)
                try:
                    conn.execute(
                        "UPDATE ai_suggestions SET status = 'confirmed', "
                        "decision_note = ? WHERE id = ?",
                        ("auto-confirmed by AI autonomy policy (cruise)",
                         sug_id))
                    conn.commit()
                finally:
                    conn.close()
            return orig(project, **kwargs)

        monkeypatch.setattr(audit, "confirmed_decision_counts", hook)
        stmt = ai_svc.use_statement(p)
        # Counts and decision breakdown come from one snapshot.
        assert stmt["suggestions"]["confirmed"] == 0
        assert stmt["confirmed_by_autonomy"] == 0
        assert stmt["confirmed_by_human"] == 0
        monkeypatch.setattr(audit, "confirmed_decision_counts", orig)
        stmt2 = ai_svc.use_statement(p)
        assert stmt2["suggestions"]["confirmed"] == 1
        assert stmt2["confirmed_by_autonomy"] == 1
    finally:
        p.close()


def test_exception_reconciliation_after_source_undo_and_ordinary_reject(tmp_path):
    # Undo a source edit: stale exception reopens (same id, no duplicate).
    p = Project.create(tmp_path / "auto-undo-edit.qlx", "Undo edit")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.4)])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9})
        exc = auto_svc.evaluate_run(p, run_id=run["run"]["id"])[
            "exceptions"][0]
        sources.update_text(p, ids["src"], "Edited source text only.")
        assert len(auto_svc.list_exceptions(p, status="stale")) == 1
        assert audit.undo_last(p)["undone"] is True
        reopened = auto_svc.list_exceptions(p, status="open")
        assert len(reopened) == 1 and reopened[0]["id"] == exc["id"]
        again = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert len(again["exceptions"]) == 1
        assert again["exceptions"][0]["id"] == exc["id"]
        assert len(auto_svc.list_exceptions(p, status="all")) == 1
    finally:
        p.close()

    # Undo an exception confirmation, then reject through the ordinary
    # suggestion service: exception resolution follows the suggestion.
    p = Project.create(tmp_path / "auto-undo-reject.qlx", "Undo reject")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.4)])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9})
        exc = auto_svc.evaluate_run(p, run_id=run["run"]["id"])[
            "exceptions"][0]
        _resolve(p, exc["id"], "confirm")
        assert audit.undo_last(p)["command_type"] == "ai.confirm"
        assert [e["id"] for e in auto_svc.list_exceptions(
            p, status="open")] == [exc["id"]]
        ai_svc.reject_suggestion(
            p, run["suggestions"][0]["id"], note="ordinary rejection")
        entries = auto_svc.list_exceptions(p, status="all")
        assert len(entries) == 1
        assert entries[0]["status"] == "resolved"
        assert entries[0]["resolution"] == "rejected"
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_decision_log_attribution_and_legacy_cap_merge(tmp_path):
    # Human confirm -> undo -> Cruise auto-confirm -> unrelated withdrawal.
    p = Project.create(tmp_path / "auto-attr1.qlx", "Attribution 1")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95)])
        sid = run["suggestions"][0]["id"]
        ai_svc.confirm_suggestion(p, sid, note="human first")
        assert audit.undo_last(p)["command_type"] == "ai.confirm"
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9})
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert len(res["auto_confirmed"]) == 1
        other = sources.add_text(p, "Cruise interview", "unrelated")
        consent = privacy.create_consent(
            p, participant_code="OTHER", purposes=["analysis"],
            source_ids=[other["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        stats = audit.stats(p)["ai"]
        assert stats["confirmed_by_autonomy"] == 1
        assert stats["confirmed_by_human"] == 0
        assert stats["human_confirmed_only"] is False
    finally:
        p.close()

    # Reverse order: Cruise auto-confirm -> undo -> human confirm.
    p = Project.create(tmp_path / "auto-attr2.qlx", "Attribution 2")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95)])
        sid = run["suggestions"][0]["id"]
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9})
        auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert audit.undo_last(p)["command_type"] == "ai.confirm"
        ai_svc.confirm_suggestion(p, sid, note="human after undo")
        other = sources.add_text(p, "Cruise interview", "unrelated")
        consent = privacy.create_consent(
            p, participant_code="OTHER", purposes=["analysis"],
            source_ids=[other["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        stmt = ai_svc.use_statement(p)
        assert stmt["confirmed_by_human"] == 1
        assert stmt["confirmed_by_autonomy"] == 0
        assert stmt["human_confirmed_only"] is True
    finally:
        p.close()

    # Legacy project (auto events, no decision log) + one new decision keeps
    # cumulative caps across both sources of history.
    p = Project.create(tmp_path / "auto-legacy.qlx", "Legacy caps")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95),
            _suggestion("Environment", "The river is calm", 0.95),
        ])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9, "max_auto_confirms_per_run": 1,
                     "max_auto_confirms_per_source": 1})
        assert len(auto_svc.evaluate_run(
            p, run_id=run["run"]["id"])["auto_confirmed"]) == 1
        # Simulate a pre-fix project with only audit events.
        settings = p.settings()
        settings.pop("ai_decisions", None)
        with p.transaction():
            p.execute("UPDATE project SET settings = ?",
                      (json.dumps(settings),))
        again = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert again["auto_confirmed"] == []
        assert [e["reason"] for e in again["exceptions"]] == [
            "run_limit_reached"]
        extra_src = sources.add_text(p, "Extra", "I love fishing too.")
        extra_run = _run(p, extra_src["item_id"], [
            _suggestion("Fishing", "fishing", 0.95)])
        extra_res = auto_svc.evaluate_run(p, run_id=extra_run["run"]["id"])
        assert len(extra_res["auto_confirmed"]) == 1
        after = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert after["auto_confirmed"] == []
        assert [e["reason"] for e in after["exceptions"]] == [
            "run_limit_reached"]
    finally:
        p.close()


def test_code_parent_withdrawal_preserves_cap_and_historical_records(tmp_path):
    p = Project.create(tmp_path / "auto-code-parent.qlx", "Code parent")
    try:
        target = sources.add_text(
            p, "Target", "I love fishing. The river is calm.")
        holder = sources.add_text(p, "Holder", "holder text")
        fishing = coding.create_code(p, "Fishing")["id"]
        coding.create_code(p, "Environment")["id"]
        with p.transaction():
            p.execute("UPDATE items SET parent_id = ? WHERE id = ?",
                      (holder["item_id"], fishing))
        run = _run(p, target["item_id"], [
            _suggestion("Fishing", "fishing", 0.95),
            _suggestion("Environment", "The river is calm", 0.95),
        ])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9, "max_auto_confirms_per_run": 1})
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert len(res["auto_confirmed"]) == 1
        assert [e["reason"] for e in res["exceptions"]] == [
            "run_limit_reached"]
        consent = privacy.create_consent(
            p, participant_code="HOLDER", purposes=["analysis"],
            source_ids=[holder["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        again = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        # Environment on the surviving Target must not bypass the run cap
        # because the confirmed code's parent source was withdrawn.
        assert again["auto_confirmed"] == []
        assert [e["reason"] for e in again["exceptions"]] == [
            "run_limit_reached"]
        assert p.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE ai_suggestion_id = ?",
            (run["suggestions"][1]["id"],)) == 0
    finally:
        p.close()

    # Legacy-deleted (historical) source withdrawal scrubs autonomy records.
    p = Project.create(tmp_path / "auto-historical.qlx", "Historical source")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95)])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9})
        auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        consent = privacy.create_consent(
            p, participant_code="P-HIST", purposes=["analysis"],
            source_ids=[ids["src"]])
        p.execute("DELETE FROM source_fts WHERE item_id = ?",
                  (ids["src"],))
        p.execute("DELETE FROM items WHERE id = ?", (ids["src"],))
        p.conn.commit()
        out = privacy.withdraw_consent(p, consent["id"])
        assert out["counts"]["historical_sources_recorded"] == 1
        assert p.settings().get("ai_decisions") == []
        auto = p.settings()["ai"]["autonomy"]
        assert all(e.get("source_id") != ids["src"]
                   for e in auto.get("exceptions", []))
        info = json.dumps(p.info())
        assert ids["src"] not in info
        assert run["run"]["id"] not in info
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_exception_reconciliation_stale_reject_and_provenance(tmp_path):
    # Persisted stale exception + undo source edit + ordinary rejection.
    p = Project.create(tmp_path / "auto-stale-reject.qlx", "Stale reject")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.4)])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9})
        auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        sources.update_text(p, ids["src"], "Edited content only.")
        assert len(auto_svc.list_exceptions(p, status="stale")) == 1
        auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert audit.undo_last(p)["undone"] is True
        ai_svc.reject_suggestion(p, run["suggestions"][0]["id"],
                                 note="ordinary reject")
        entries = auto_svc.list_exceptions(p, status="all")
        assert len(entries) == 1
        assert entries[0]["status"] == "resolved"
        assert entries[0]["resolution"] == "rejected"
    finally:
        p.close()

    # Auto-confirmed resolution provenance is preserved; ordinary rejection
    # updates resolver to the ordinary actor.
    p = Project.create(tmp_path / "auto-prov.qlx", "Provenance")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.75)])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9})
        auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        _set(p, policy={"min_confidence": 0.7}, confirm="ENABLE CRUISE")
        auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        entries = auto_svc.list_exceptions(p, status="all")
        assert entries[0]["resolution"] == "auto_confirmed"
        assert entries[0]["status"] == "resolved"

        with p.transaction():
            p.execute(
                "INSERT INTO users(id, name, initials, color_argb, created_at) "
                "VALUES ('user-a', 'A', 'A', 0, ?)", (audit.utcnow(),))
        run2 = _run(p, ids["src"], [
            _suggestion("Environment", "The river is calm", 0.4)])
        exc2 = auto_svc.evaluate_run(p, run_id=run2["run"]["id"])[
            "exceptions"][0]
        _resolve(p, exc2["id"], "confirm", user_id="user-a")
        assert audit.undo_last(p)["undone"] is True
        ai_svc.reject_suggestion(
            p, run2["suggestions"][0]["id"], user_id=_owner(p),
            note="user B reject")
        found = next(e for e in auto_svc.list_exceptions(p, status="all")
                     if e["id"] == exc2["id"])
        assert found["status"] == "resolved"
        assert found["resolution"] == "rejected"
        assert found["resolved_by"] == _owner(p)
    finally:
        p.close()


def test_autonomy_api_flow_strict_validation_and_openapi(tmp_path):
    path = tmp_path / "auto-api.qlx"
    p = Project.create(path, "Autonomy API")
    ids = _setup(p)
    uid = _owner(p)
    p.close()
    client = TestClient(create_app(path))
    st = client.get("/api/v1/ai/autonomy")
    assert st.status_code == 200
    assert st.json()["mode"] == "review"
    assert st.json()["full_auto_default_hidden"] is True

    assert client.patch("/api/v1/ai/autonomy", json={
        "mode": "cruise", "user_id": uid}).status_code == 400
    assert client.patch("/api/v1/ai/autonomy", json={
        "mode": "cruise", "confirm": "ENABLE CRUISE",
        "user_id": uid}).status_code == 200
    assert client.patch("/api/v1/ai/autonomy", json={
        "policy": {"min_confidence": 0.8},
        "confirm": "ENABLE CRUISE", "user_id": uid}).json()[
            "policy"]["min_confidence"] == 0.8
    for body in (
        {}, {"mode": "bad", "user_id": uid},
        {"policy": "x", "user_id": uid},
        {"policy": {"x": 1}, "user_id": uid},
        {"mode": "cruise", "bogus": 1, "user_id": uid},
        {"mode": "cruise", "confirm": 5, "user_id": uid},
        {"mode": "cruise", "confirm": "ENABLE CRUISE", "user_id": 5},
        {"mode": "cruise", "confirm": "ENABLE CRUISE"},
        {"mode": "cruise", "confirm": "ENABLE CRUISE", "user_id": uid,
         "policy": None},
    ):
        res = client.patch("/api/v1/ai/autonomy", json=body)
        assert res.status_code == 400, body

    run_res = client.post("/api/v1/ai/runs", json={
        "source_id": ids["src"],
        "suggestions": [_suggestion("Fishing", "fishing", 0.95),
                        _suggestion("Low", "I love fishing", 0.4)],
        "prompt_name": "coding"})
    assert run_res.status_code == 200, run_res.text
    run_id = run_res.json()["run"]["id"]
    ev = client.post("/api/v1/ai/autonomy/evaluate", json={"run_id": run_id})
    assert ev.status_code == 200, ev.text
    body = ev.json()
    assert len(body["auto_confirmed"]) == 1
    assert len(body["exceptions"]) == 1
    assert client.post("/api/v1/ai/autonomy/evaluate", json={
        "run_id": 5}).status_code == 400
    assert client.post("/api/v1/ai/autonomy/evaluate", json={
        "run_id": None}).status_code == 400
    assert client.post("/api/v1/ai/autonomy/evaluate", json={
        "run_id": run_id, "extra": 1}).status_code == 400
    assert client.post("/api/v1/ai/autonomy/evaluate", json={
        "run_id": "missing"}).status_code == 404

    listed = client.get("/api/v1/ai/autonomy/exceptions")
    assert listed.status_code == 200
    exceptions = listed.json()["exceptions"]
    assert len(exceptions) == 1
    assert "quote" not in exceptions[0]
    exc_id = exceptions[0]["id"]
    assert client.get(
        "/api/v1/ai/autonomy/exceptions?status=bad").status_code == 400
    assert client.get(
        "/api/v1/ai/autonomy/exceptions?bogus=1").status_code == 400
    assert client.post(
        f"/api/v1/ai/autonomy/exceptions/{exc_id}/resolve",
        json={"action": "nope", "user_id": uid}).status_code == 400
    assert client.post(
        f"/api/v1/ai/autonomy/exceptions/{exc_id}/resolve",
        json={"action": "confirm", "extra": 1,
              "user_id": uid}).status_code == 400
    assert client.post(
        f"/api/v1/ai/autonomy/exceptions/{exc_id}/resolve",
        json={"action": "confirm"}).status_code == 400
    resolved = client.post(
        f"/api/v1/ai/autonomy/exceptions/{exc_id}/resolve",
        json={"action": "reject", "note": "not relevant", "user_id": uid})
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["exception"]["resolution"] == "rejected"
    assert client.post(
        f"/api/v1/ai/autonomy/exceptions/{exc_id}/resolve",
        json={"action": "reject", "user_id": uid}).status_code == 409
    assert client.post(
        "/api/v1/ai/autonomy/exceptions/missing/resolve",
        json={"action": "dismiss", "user_id": uid}).status_code == 404

    assert client.post("/api/v1/ai/autonomy/lock",
                       json={"locked": True}).status_code == 400
    assert client.post("/api/v1/ai/autonomy/lock",
                       json={"locked": True, "user_id": uid}).status_code == 200
    assert client.post("/api/v1/ai/settings",
                       json={"enabled": True}).status_code == 409
    assert client.post("/api/v1/ai/autonomy/lock",
                       json={"locked": False, "user_id": uid}).status_code == 400
    assert client.post("/api/v1/ai/autonomy/lock", json={
        "locked": False, "confirm": "UNLOCK AUTONOMY",
        "user_id": uid}).status_code == 200
    assert client.post("/api/v1/ai/settings",
                       json={"enabled": True}).status_code == 200
    legacy = client.get("/api/ai/autonomy")
    assert legacy.status_code == 200 and legacy.json()["mode"] == "cruise"

    spec = client.get("/api/v1/openapi.json").json()
    for path_key in (
        "/api/v1/ai/autonomy", "/api/v1/ai/autonomy/evaluate",
        "/api/v1/ai/autonomy/exceptions",
        "/api/v1/ai/autonomy/exceptions/{exception_id}/resolve",
        "/api/v1/ai/autonomy/lock",
    ):
        assert path_key in spec["paths"], path_key
    patch_op = spec["paths"]["/api/v1/ai/autonomy"]["patch"]
    assert patch_op["requestBody"]["content"]["application/json"]["schema"][
        "additionalProperties"] is False


def test_autonomy_cli_status_set_lock_evaluate_and_exceptions(tmp_path):
    from typer.testing import CliRunner

    from qualix.cli import app as cli_app

    path = tmp_path / "auto-cli.qlx"
    p = Project.create(path, "Autonomy CLI")
    ids = _setup(p)
    run = _run(p, ids["src"], [
        _suggestion("Fishing", "fishing", 0.4)])
    uid = _owner(p)
    p.close()
    runner = CliRunner()
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "ai-autonomy", "status"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["mode"] == "review"

    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "ai-autonomy", "set",
        "--mode", "cruise", "--user", uid])
    assert res.exit_code == 1 and "ENABLE CRUISE" in res.output
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "ai-autonomy", "set",
        "--mode", "cruise", "--confirm", "ENABLE CRUISE",
        "--policy", json.dumps({"min_confidence": 0.9}),
        "--user", uid])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["mode"] == "cruise"

    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "ai-autonomy", "evaluate",
        "--run", run["run"]["id"]])
    assert res.exit_code == 0, res.output
    evaluated = json.loads(res.output)
    assert evaluated["auto_confirmed"] == []
    assert len(evaluated["exceptions"]) == 1

    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "ai-autonomy", "exceptions"])
    assert res.exit_code == 0, res.output
    exceptions = json.loads(res.output)["exceptions"]
    assert len(exceptions) == 1
    exc_id = exceptions[0]["id"]
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "ai-autonomy", "resolve",
        exc_id, "--action", "dismiss", "--user", uid])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["exception"]["status"] == "dismissed"

    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "ai-autonomy", "lock",
        "--lock", "--actor", "lecturer", "--reason", "class",
        "--user", uid])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["locked"] is True
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "ai-autonomy", "lock", "--unlock",
        "--user", uid])
    assert res.exit_code == 1
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "ai-autonomy", "lock", "--unlock",
        "--confirm", "UNLOCK AUTONOMY", "--user", uid])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["locked"] is False

    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "ai-autonomy", "set",
        "--policy", "not-json", "--user", uid])
    assert res.exit_code == 1
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "ai-autonomy", "resolve",
        "missing", "--action", "dismiss", "--user", uid])
    assert res.exit_code == 1

def test_withdrawal_preserves_legacy_logs_and_event_only_autonomy_history(tmp_path):
    # Legacy autonomy.decisions log + auto events survive an unrelated
    # withdrawal whose source name matches the audit mode literal "cruise".
    p = Project.create(tmp_path / "auto-legacy-withdraw.qlx", "Legacy withdraw")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95),
            _suggestion("Environment", "The river is calm", 0.95),
        ])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9, "max_auto_confirms_per_run": 1})
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert len(res["auto_confirmed"]) == 1
        # Move the decision log into the legacy pre-upgrade location.
        settings = p.settings()
        top = settings.pop("ai_decisions", [])
        assert len(top) == 1
        settings["ai"]["autonomy"]["decisions"] = top
        with p.transaction():
            p.execute("UPDATE project SET settings = ?",
                      (json.dumps(settings),))
        other = sources.add_text(p, "Cruise interview", "unrelated transcript")
        consent = privacy.create_consent(
            p, participant_code="OTHER", purposes=["analysis"],
            source_ids=[other["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        stats = audit.stats(p)["ai"]
        assert stats["confirmed_by_autonomy"] == 1
        assert stats["confirmed_by_human"] == 0
        again = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert again["auto_confirmed"] == []
        assert [e["reason"] for e in again["exceptions"]] == [
            "run_limit_reached"]
    finally:
        p.close()

    # Event-only legacy project: no decision logs at all.
    p = Project.create(tmp_path / "auto-event-only.qlx", "Event only")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95),
            _suggestion("Environment", "The river is calm", 0.95),
        ])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9, "max_auto_confirms_per_run": 1})
        auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        settings = p.settings()
        settings.pop("ai_decisions", None)
        settings["ai"]["autonomy"].pop("decisions", None)
        with p.transaction():
            p.execute("UPDATE project SET settings = ?",
                      (json.dumps(settings),))
        other = sources.add_text(p, "Cruise interview", "unrelated transcript")
        consent = privacy.create_consent(
            p, participant_code="OTHER", purposes=["analysis"],
            source_ids=[other["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        stats = audit.stats(p)["ai"]
        assert stats["confirmed_by_autonomy"] == 1
        assert stats["confirmed_by_human"] == 0
        again = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert again["auto_confirmed"] == []
        assert [e["reason"] for e in again["exceptions"]] == [
            "run_limit_reached"]
    finally:
        p.close()


def test_duplicate_same_suggestion_auto_confirmations_consume_cumulative_cap(tmp_path):
    p = Project.create(tmp_path / "auto-dup-cap.qlx", "Duplicate cap")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95)])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9, "max_auto_confirms_per_run": 2})
        first = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert len(first["auto_confirmed"]) == 1
        assert audit.undo_last(p)["undone"] is True
        # Same suggestion auto-confirmed a second time under the cap.
        second = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert len(second["auto_confirmed"]) == 1
        assert audit.undo_last(p)["undone"] is True
        # The two distinct historical confirmations consume the cap even
        # though both target the same suggestion id.
        third = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert third["auto_confirmed"] == []
        assert [e["reason"] for e in third["exceptions"]] == [
            "run_limit_reached"]
        log = p.settings()["ai_decisions"]
        assert sum(1 for e in log if e["decision_source"] == "autonomy") == 2
    finally:
        p.close()


def test_same_outcome_reconciliation_updates_resolver_and_human_provenance(tmp_path):
    p = Project.create(tmp_path / "auto-same-outcome.qlx", "Same outcome")
    try:
        ids = _setup(p)
        with p.transaction():
            p.execute(
                "INSERT INTO users(id, name, initials, color_argb, created_at) "
                "VALUES ('user-a', 'A', 'A', 0, ?)", (audit.utcnow(),))
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.4)])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9})
        exc = auto_svc.evaluate_run(p, run_id=run["run"]["id"])[
            "exceptions"][0]
        _resolve(p, exc["id"], "confirm", user_id="user-a")
        assert audit.undo_last(p)["undone"] is True
        ai_svc.confirm_suggestion(
            p, run["suggestions"][0]["id"], user_id=_owner(p),
            note="owner confirm")
        entries = auto_svc.list_exceptions(p, status="all")
        assert entries[0]["resolution"] == "confirmed"
        assert entries[0]["resolved_by"] == _owner(p)
    finally:
        p.close()

    # Auto-confirmed queue resolution followed by undo + human confirmation
    # must not keep the auto provenance.
    p = Project.create(tmp_path / "auto-human-after.qlx", "Human after auto")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.75)])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9})
        auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        _set(p, policy={"min_confidence": 0.7}, confirm="ENABLE CRUISE")
        auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert auto_svc.list_exceptions(p, status="all")[0]["resolution"] == \
            "auto_confirmed"
        assert audit.undo_last(p)["undone"] is True
        ai_svc.confirm_suggestion(
            p, run["suggestions"][0]["id"], user_id=_owner(p),
            note="human after undo")
        entries = auto_svc.list_exceptions(p, status="all")
        assert entries[0]["status"] == "resolved"
        assert entries[0]["resolution"] == "confirmed"
        assert entries[0]["resolved_by"] == _owner(p)
    finally:
        p.close()

    # Same-outcome rejection: user A rejects via the queue, undo, owner rejects.
    p = Project.create(tmp_path / "auto-reject-resolver.qlx", "Reject resolver")
    try:
        ids = _setup(p)
        with p.transaction():
            p.execute(
                "INSERT INTO users(id, name, initials, color_argb, created_at) "
                "VALUES ('user-c', 'C', 'C', 0, ?)", (audit.utcnow(),))
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.4)])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9})
        exc = auto_svc.evaluate_run(p, run_id=run["run"]["id"])[
            "exceptions"][0]
        _resolve(p, exc["id"], "reject", user_id="user-c")
        assert audit.undo_last(p)["undone"] is True
        ai_svc.reject_suggestion(
            p, run["suggestions"][0]["id"], user_id=_owner(p),
            note="owner reject")
        entries = auto_svc.list_exceptions(p, status="all")
        assert entries[0]["resolution"] == "rejected"
        assert entries[0]["resolved_by"] == _owner(p)
    finally:
        p.close()


def test_redo_restores_automatic_exception_resolution_provenance(tmp_path):
    p = Project.create(tmp_path / "auto-redo.qlx", "Redo provenance")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.75)])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9})
        queued = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert [e["reason"] for e in queued["exceptions"]] == [
            "low_confidence"]
        _set(p, policy={"min_confidence": 0.7}, confirm="ENABLE CRUISE")
        auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert auto_svc.list_exceptions(p, status="all")[0]["resolution"] == \
            "auto_confirmed"
        assert audit.undo_last(p)["undone"] is True
        _set(p, policy={"min_confidence": 0.9}, confirm="ENABLE CRUISE")
        reopened = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert reopened["auto_confirmed"] == []
        assert auto_svc.list_exceptions(p, status="open")[0]["status"] == "open"
        assert audit.redo_last(p)["redone"] is True
        entries = auto_svc.list_exceptions(p, status="all")
        assert entries[0]["status"] == "resolved"
        assert entries[0]["resolution"] == "auto_confirmed"
    finally:
        p.close()


def test_unrelated_withdrawal_preserves_undo_and_ai_provenance(tmp_path):
    p = Project.create(tmp_path / "auto-undo-withdraw.qlx", "Undo withdraw")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95)])
        sid = run["suggestions"][0]["id"]
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9})
        assert len(auto_svc.evaluate_run(
            p, run_id=run["run"]["id"])["auto_confirmed"]) == 1
        other = sources.add_text(p, "Cruise interview", "unrelated")
        consent = privacy.create_consent(
            p, participant_code="OTHER", purposes=["analysis"],
            source_ids=[other["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        undone = audit.undo_last(p)
        assert undone["undone"] is True
        assert undone["command_type"] == "ai.confirm"
        sug = ai_svc.get_suggestion(p, sid)
        assert sug["status"] == "suggested"
        assert p.scalar(
            "SELECT COUNT(*) FROM coding_references "
            "WHERE ai_suggestion_id = ?", (sid,)) == 0
        redone = audit.redo_last(p)
        assert redone["redone"] is True
        assert ai_svc.get_suggestion(p, sid)["status"] == "confirmed"
        assert p.scalar(
            "SELECT COUNT(*) FROM coding_references "
            "WHERE ai_suggestion_id = ?", (sid,)) == 1
        assert audit.stats(p)["ai"]["confirmed_by_autonomy"] == 1
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_undo_dispute_and_rejection_restores_auto_confirmation_attribution(tmp_path):
    p = Project.create(tmp_path / "auto-undo-dispute.qlx", "Undo dispute")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.75)])
        sid = run["suggestions"][0]["id"]
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9})
        auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        _set(p, policy={"min_confidence": 0.7}, confirm="ENABLE CRUISE")
        assert len(auto_svc.evaluate_run(
            p, run_id=run["run"]["id"])["auto_confirmed"]) == 1
        ai_svc.dispute_suggestion(p, sid, note="second look")
        ai_svc.reject_suggestion(p, sid, note="human rejected")
        assert audit.undo_last(p)["undone"] is True
        assert audit.undo_last(p)["undone"] is True
        assert ai_svc.get_suggestion(p, sid)["status"] == "confirmed"
        stmt = ai_svc.use_statement(p)
        assert stmt["confirmed_by_autonomy"] == 1
        assert stmt["confirmed_by_human"] == 0
        assert stmt["human_confirmed_only"] is False
        entries = auto_svc.list_exceptions(p, status="all")
        assert entries[0]["status"] == "resolved"
        assert entries[0]["resolution"] == "auto_confirmed"
    finally:
        p.close()


def test_withdrawn_code_parent_preserves_event_caps_and_single_source_count(tmp_path):
    # Event-only historical caps survive withdrawal of a denied code parent.
    p = Project.create(tmp_path / "auto-cap-withdraw.qlx", "Cap withdraw")
    try:
        target = sources.add_text(
            p, "Target", "I love fishing. The river is calm.")
        holder = sources.add_text(p, "Holder", "holder text")
        denied_id = coding.create_code(p, "Denied")["id"]
        coding.create_code(p, "Fishing")["id"]
        coding.create_code(p, "Environment")["id"]
        with p.transaction():
            p.execute("UPDATE items SET parent_id = ? WHERE id = ?",
                      (holder["item_id"], denied_id))
        run = _run(p, target["item_id"], [
            _suggestion("Fishing", "fishing", 0.95),
            _suggestion("Environment", "The river is calm", 0.95),
        ])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9, "max_auto_confirms_per_run": 1,
                     "max_auto_confirms_per_source": 2,
                     "denied_code_ids": [denied_id]})
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert len(res["auto_confirmed"]) == 1
        settings = p.settings()
        settings.pop("ai_decisions", None)
        settings["ai"]["autonomy"].pop("decisions", None)
        with p.transaction():
            p.execute("UPDATE project SET settings = ?",
                      (json.dumps(settings),))
        consent = privacy.create_consent(
            p, participant_code="HOLDER", purposes=["analysis"],
            source_ids=[holder["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        again = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert again["auto_confirmed"] == []
        assert [e["reason"] for e in again["exceptions"]] == [
            "run_limit_reached"]
        assert p.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE ai_suggestion_id = ?",
            (run["suggestions"][1]["id"],)) == 0
    finally:
        p.close()

    # With intact decision logs, the same historical event must not double
    # count against the per-source cap.
    p = Project.create(tmp_path / "auto-cap-source.qlx", "Source cap")
    try:
        target = sources.add_text(
            p, "Target", "I love fishing. The river is calm.")
        holder = sources.add_text(p, "Holder", "holder text")
        denied_id = coding.create_code(p, "Denied")["id"]
        coding.create_code(p, "Fishing")["id"]
        coding.create_code(p, "Environment")["id"]
        with p.transaction():
            p.execute("UPDATE items SET parent_id = ? WHERE id = ?",
                      (holder["item_id"], denied_id))
        run1 = _run(p, target["item_id"], [
            _suggestion("Fishing", "fishing", 0.95)])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9, "max_auto_confirms_per_run": 10,
                     "max_auto_confirms_per_source": 2,
                     "denied_code_ids": [denied_id]})
        assert len(auto_svc.evaluate_run(
            p, run_id=run1["run"]["id"])["auto_confirmed"]) == 1
        consent = privacy.create_consent(
            p, participant_code="HOLDER", purposes=["analysis"],
            source_ids=[holder["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        run2 = _run(p, target["item_id"], [
            _suggestion("Environment", "The river is calm", 0.95)])
        second = auto_svc.evaluate_run(p, run_id=run2["run"]["id"])
        assert len(second["auto_confirmed"]) == 1
        run3 = _run(p, target["item_id"], [
            _suggestion("Environment", "calm", 0.95)])
        third = auto_svc.evaluate_run(p, run_id=run3["run"]["id"])
        assert third["auto_confirmed"] == []
        assert [e["reason"] for e in third["exceptions"]] == [
            "source_limit_reached"]
    finally:
        p.close()


def test_event_only_latest_human_attribution_survives_withdrawal_literal(tmp_path):
    p = Project.create(tmp_path / "auto-event-human.qlx", "Event human")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95)])
        sid = run["suggestions"][0]["id"]
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9})
        auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert audit.undo_last(p)["undone"] is True
        ai_svc.confirm_suggestion(p, sid, note="Cruise")
        settings = p.settings()
        settings.pop("ai_decisions", None)
        settings["ai"]["autonomy"].pop("decisions", None)
        with p.transaction():
            p.execute("UPDATE project SET settings = ?",
                      (json.dumps(settings),))
        before = audit.stats(p)["ai"]
        assert before["confirmed_by_human"] == 1
        assert before["confirmed_by_autonomy"] == 0
        other = sources.add_text(p, "Cruise interview", "unrelated")
        consent = privacy.create_consent(
            p, participant_code="OTHER", purposes=["analysis"],
            source_ids=[other["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        after = audit.stats(p)["ai"]
        assert after["confirmed_by_human"] == 1
        assert after["confirmed_by_autonomy"] == 0
        stmt = ai_svc.use_statement(p)
        assert stmt["human_confirmed_only"] is True
    finally:
        p.close()


def test_policy_ids_reject_free_text_and_withdrawal_scrubs_legacy_policy_and_events(tmp_path):
    p = Project.create(tmp_path / "auto-policy-literal.qlx", "Policy literal")
    try:
        ids = _setup(p)
        _set(p, policy={"min_confidence": 0.9})
        with pytest.raises(ValueError):
            _set(p, policy={"denied_code_ids": ["Alice Smith"]})
        with pytest.raises(ValueError):
            _set(p, policy={"allowed_code_ids": ["not-a-uuid"]})
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Alice Smith",
            purposes=["analysis"])
        # Seed a legacy persisted policy with a free-text id and a synthetic
        # telemetry event that echoes it; withdrawal must scrub both.
        settings = p.settings()
        ai_cfg = settings["ai"]
        auto = dict(ai_cfg["autonomy"])
        auto["mode"] = "cruise"
        auto["policy"] = dict(auto["policy"])
        auto["policy"]["denied_code_ids"] = ["Alice Smith"]
        ai_cfg["autonomy"] = auto
        with p.transaction():
            p.execute("UPDATE project SET settings = ?",
                      (json.dumps(settings),))
            audit.record_event(
                p, "ai.autonomy.evaluated",
                detail={"mode": "cruise", "suggestion_id": "s1",
                        "policy": {"denied_code_ids": ["Alice Smith"]}})
        privacy.withdraw_consent(p, consent["id"])
        raw = json.dumps(p.settings())
        assert "Alice Smith" not in raw
        policy = p.settings()["ai"]["autonomy"]["policy"]
        assert policy["denied_code_ids"] == ["[redacted]"]
        event_detail = p.query_one(
            "SELECT detail FROM event_log WHERE event_type = "
            "'ai.autonomy.evaluated' ORDER BY seq DESC LIMIT 1")["detail"]
        assert "Alice Smith" not in event_detail
        parsed = json.loads(event_detail)
        assert parsed["suggestion_id"] == "s1"
        assert parsed["mode"] == "cruise"
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_direct_service_cannot_manufacture_autonomy_provenance(tmp_path):
    p = Project.create(tmp_path / "auto-token.qlx", "Autonomy token")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95)])
        sid = run["suggestions"][0]["id"]
        with pytest.raises(PermissionError):
            ai_svc.confirm_suggestion(
                p, sid, decision_source="autonomy", note="Alice Smith")
        assert ai_svc.get_suggestion(p, sid)["status"] == "suggested"
        assert p.settings().get("ai_decisions") in (None, [])
        _lock(p, locked=True, reason="locked")
        with pytest.raises(PermissionError):
            ai_svc.reject_suggestion(
                p, sid, decision_source="autonomy", note="Alice Smith")
        assert ai_svc.get_suggestion(p, sid)["status"] == "suggested"
        assert audit.stats(p)["ai"]["confirmed_by_autonomy"] == 0
        assert audit.stats(p)["ai"]["confirmed_by_human"] == 0
    finally:
        p.close()


def test_duplicate_decision_log_copy_does_not_consume_extra_cap(tmp_path):
    p = Project.create(tmp_path / "auto-dup-log.qlx", "Duplicate log")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95)])
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9, "max_auto_confirms_per_run": 2})
        assert len(auto_svc.evaluate_run(
            p, run_id=run["run"]["id"])["auto_confirmed"]) == 1
        assert audit.undo_last(p)["undone"] is True
        settings = p.settings()
        entry = settings["ai_decisions"][0]
        settings["ai"]["autonomy"]["decisions"] = [dict(entry)]
        with p.transaction():
            p.execute("UPDATE project SET settings = ?",
                      (json.dumps(settings),))
        again = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert len(again["auto_confirmed"]) == 1
    finally:
        p.close()


def test_exception_reconciliation_snapshot_under_concurrent_transition(
        tmp_path, monkeypatch):
    path = tmp_path / "auto-snap.qlx"
    p = Project.create(path, "Reconcile snapshot")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.75)])
        sid = run["suggestions"][0]["id"]
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9})
        exc = auto_svc.evaluate_run(p, run_id=run["run"]["id"])[
            "exceptions"][0]
        _resolve(p, exc["id"], "reject")
        orig = auto_svc._latest_decision_sources
        state = {"done": False}

        def hook(project, statuses):
            if not state["done"]:
                state["done"] = True
                other = Project.open(path)
                try:
                    with other.transaction():
                        audit.undo_last(other)
                        auto_svc.set_autonomy(
                            other, policy={"min_confidence": 0.7},
                            confirm="ENABLE CRUISE", user_id=_owner(other))
                        auto_svc.evaluate_run(
                            other, run_id=run["run"]["id"],
                            user_id=_owner(other))
                finally:
                    other.close()
            return orig(project, statuses)

        monkeypatch.setattr(auto_svc, "_latest_decision_sources", hook)
        entries = auto_svc.list_exceptions(p, status="all")
        assert entries[0]["resolution"] == "rejected"
        monkeypatch.setattr(auto_svc, "_latest_decision_sources", orig)
        fresh = auto_svc.list_exceptions(p, status="all")
        assert fresh[0]["resolution"] == "auto_confirmed"
        assert ai_svc.get_suggestion(p, sid)["status"] == "confirmed"
    finally:
        p.close()


def test_same_outcome_resolver_updates_resolved_timestamp(tmp_path):
    p = Project.create(tmp_path / "auto-ts.qlx", "Resolver timestamp")
    try:
        ids = _setup(p)
        with p.transaction():
            p.execute(
                "INSERT INTO users(id, name, initials, color_argb, created_at) "
                "VALUES ('user-a', 'A', 'A', 0, ?)", (audit.utcnow(),))
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.4)])
        sid = run["suggestions"][0]["id"]
        _set(p, mode="cruise", confirm="ENABLE CRUISE",
             policy={"min_confidence": 0.9})
        exc = auto_svc.evaluate_run(p, run_id=run["run"]["id"])[
            "exceptions"][0]
        _resolve(p, exc["id"], "confirm", user_id="user-a")
        assert audit.undo_last(p)["undone"] is True
        time.sleep(1.1)
        ai_svc.confirm_suggestion(
            p, sid, user_id=_owner(p), note="owner later")
        entries = auto_svc.list_exceptions(p, status="all")
        assert entries[0]["resolved_by"] == _owner(p)
        decided_at = ai_svc.get_suggestion(p, sid)["decided_at"]
        assert entries[0]["resolved_at"] == decided_at
    finally:
        p.close()


def test_full_auto_expiry_mid_evaluation_and_malformed_legacy(tmp_path, monkeypatch):
    p = Project.create(tmp_path / "auto-expiry-race.qlx", "Expiry race")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95)])
        sid = run["suggestions"][0]["id"]
        owner = _owner(p)
        _set(p, mode="full_auto", confirm="ENABLE FULL AUTO",
             expires_at=_future(hours=1), user_id=owner)
        before = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        after = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        calls = {"n": 0}

        def fake_now():
            calls["n"] += 1
            return before if calls["n"] == 1 else after

        monkeypatch.setattr(auto_svc, "utcnow", fake_now)
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"], user_id=owner)
        assert res["auto_confirmed"] == []
        assert res["mode"] == "review"
        assert ai_svc.get_suggestion(p, sid)["status"] == "suggested"
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 0
        assert any(r["event_type"] == "ai.autonomy.expired"
                   for r in p.query("SELECT event_type FROM event_log"))
    finally:
        p.close()

    # Legacy malformed/missing authorization fields never activate full_auto.
    p = Project.create(tmp_path / "auto-expiry-bad.qlx", "Bad expiry")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95)])
        _set(p, policy={"min_confidence": 0.9}, user_id=_owner(p))
        settings = p.settings()
        ai_cfg = settings["ai"]
        auto = dict(ai_cfg["autonomy"])
        auto["mode"] = "full_auto"
        auto["full_auto_expires_at"] = "not-a-date"
        auto["full_auto_authorized_by"] = None
        auto["full_auto_authorized_at"] = None
        auto["policy"] = dict(auto["policy"])
        auto["policy"]["min_confidence"] = 0.5
        ai_cfg["autonomy"] = auto
        with p.transaction():
            p.execute("UPDATE project SET settings = ?",
                      (json.dumps(settings),))
        view = auto_svc.settings(p)
        assert view["mode"] == "review"
        assert view["full_auto_active"] is False
        assert view["full_auto_expired"] is True
        assert ai_svc.ai_settings(p)["autonomy_mode"] == "review"
        assert ai_svc.ai_settings(p)["full_auto_expired"] is True
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert res["mode"] == "review"
        assert res["auto_confirmed"] == []
        assert ai_svc.get_suggestion(
            p, run["suggestions"][0]["id"])["status"] == "suggested"
    finally:
        p.close()


def test_withdrawal_redacts_free_text_decision_notes_of_withdrawn_source_events(tmp_path):
    p = Project.create(tmp_path / "auto-note-purge.qlx", "Note purge")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95)])
        sid = run["suggestions"][0]["id"]
        ai_svc.confirm_suggestion(
            p, sid, user_id=_owner(p),
            note="private field observation not in literals")
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[ids["src"]])
        privacy.withdraw_consent(p, consent["id"])
        events = "\n".join(
            r["detail"] or "" for r in p.query("SELECT detail FROM event_log"))
        assert "private field observation not in literals" not in events
        for jr in p.query("SELECT forward, inverse FROM command_journal"):
            blob = (jr["forward"] or "") + (jr["inverse"] or "")
            assert "private field observation not in literals" not in blob
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_full_auto_authorization_edges_and_mid_eval_evaluated_count(
        tmp_path, monkeypatch):
    # Missing owner / inconsistent dates / >30-day expiry never activate.
    p = Project.create(tmp_path / "auto-owner-edges.qlx", "Owner edges")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95),
            _suggestion("Environment", "The river is calm", 0.95),
        ])
        owner = _owner(p)
        _set(p, mode="full_auto", confirm="ENABLE FULL AUTO",
             expires_at=_future(hours=2), user_id=owner)
        assert auto_svc.settings(p)["mode"] == "full_auto"

        def rewrite(mutator):
            settings = p.settings()
            auto = dict(settings["ai"]["autonomy"])
            mutator(auto)
            cfg = dict(settings["ai"])
            cfg["autonomy"] = auto
            settings["ai"] = cfg
            with p.transaction():
                p.execute("UPDATE project SET settings = ?",
                          (json.dumps(settings),))

        # expiry exceeds the 30-day maximum measured from authorization.
        rewrite(lambda a: a.update({
            "full_auto_expires_at": _future(hours=24 * 40),
            "full_auto_authorized_at": audit.utcnow()}))
        view = auto_svc.settings(p)
        assert view["mode"] == "review"
        assert view["full_auto_active"] is False
        assert ai_svc.ai_settings(p)["autonomy_mode"] == "review"
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert res["mode"] == "review"
        assert res["evaluated"] == 0
        assert len(res["auto_confirmed"]) == 0

        # authorization timestamp later than expiry.
        _set(p, mode="full_auto", confirm="ENABLE FULL AUTO",
             expires_at=_future(hours=2), user_id=owner)
        rewrite(lambda a: a.update({
            "full_auto_authorized_at": _future(hours=5)}))
        assert auto_svc.settings(p)["mode"] == "review"
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert res["mode"] == "review"
        assert len(res["auto_confirmed"]) == 0

        # owner row removed (legacy orphaned project).
        _set(p, mode="full_auto", confirm="ENABLE FULL AUTO",
             expires_at=_future(hours=2), user_id=owner)
        with p.transaction():
            p.execute("DELETE FROM users")
        view = auto_svc.settings(p)
        assert view["mode"] == "review"
        assert view["full_auto_active"] is False
        assert ai_svc.ai_settings(p)["autonomy_mode"] == "review"
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"])
        assert res["mode"] == "review"
        assert res["auto_confirmed"] == []
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 0
    finally:
        p.close()

    # Mid-evaluation expiry before the first suggestion -> evaluated 0.
    p = Project.create(tmp_path / "auto-mid-eval0.qlx", "Mid eval zero")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95),
            _suggestion("Environment", "The river is calm", 0.95),
        ])
        owner = _owner(p)
        _set(p, mode="full_auto", confirm="ENABLE FULL AUTO",
             expires_at=_future(hours=1), user_id=owner)
        before = audit.utcnow()
        after = _future(hours=2)
        calls = {"n": 0}

        def fake_now():
            calls["n"] += 1
            return before if calls["n"] == 1 else after

        monkeypatch.setattr(auto_svc, "utcnow", fake_now)
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"], user_id=owner)
        assert res["mode"] == "review"
        assert res["evaluated"] == 0
        assert res["auto_confirmed"] == []
        ev = json.loads(p.query_one(
            "SELECT detail FROM event_log WHERE event_type = "
            "'ai.autonomy.evaluated' ORDER BY seq DESC LIMIT 1")["detail"])
        assert ev["evaluated"] == 0
    finally:
        p.close()
        monkeypatch.undo()

    # Expiry after the first confirmation -> evaluated 1, one confirmation.
    p = Project.create(tmp_path / "auto-mid-eval1.qlx", "Mid eval one")
    try:
        ids = _setup(p)
        run = _run(p, ids["src"], [
            _suggestion("Fishing", "fishing", 0.95),
            _suggestion("Environment", "The river is calm", 0.95),
        ])
        owner = _owner(p)
        _set(p, mode="full_auto", confirm="ENABLE FULL AUTO",
             expires_at=_future(hours=1), user_id=owner)
        before = audit.utcnow()
        after = _future(hours=2)
        calls = {"n": 0}

        def fake_now():
            calls["n"] += 1
            return before if calls["n"] <= 3 else after

        monkeypatch.setattr(auto_svc, "utcnow", fake_now)
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"], user_id=owner)
        assert res["evaluated"] == 1
        assert len(res["auto_confirmed"]) == 1
        assert res["mode"] == "review"
        statuses = [ai_svc.get_suggestion(p, s["id"])["status"]
                    for s in run["suggestions"]]
        assert sorted(statuses) == ["confirmed", "suggested"]
        ev = json.loads(p.query_one(
            "SELECT detail FROM event_log WHERE event_type = "
            "'ai.autonomy.evaluated' ORDER BY seq DESC LIMIT 1")["detail"])
        assert ev["evaluated"] == 1
    finally:
        p.close()
