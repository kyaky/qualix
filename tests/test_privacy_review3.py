"""Third-round AI-10 privacy review regressions (undo/redo, AI races, exports)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from qualix.constants import ItemType
from qualix.db import Project, restore_backup
from qualix.services import (
    ai,
    audit,
    coding,
    exports,
    framework,
    items,
    memos,
    privacy,
    providers,
    relations,
    reports,
    sources,
)
from qualix.web.app import create_app
from starlette.testclient import TestClient


def _src(p: Project, name: str, text: str, parent_id: str | None = None) -> dict:
    return sources.add_text(p, name, text, parent_id=parent_id)


def _raw(path) -> bytes:
    return path.read_bytes()


# -- P0.1 / P0.2: undo/redo guards and outstanding history -----------------

def test_redo_delete_and_undo_create_blocked_when_consent_linked(tmp_path):
    p = Project.create(tmp_path / "redo.qlx", "Redo Guard")
    try:
        a = _src(p, "A", "alpha text")
        b = _src(p, "B", "beta text")
        items.move(p, b["item_id"], a["item_id"])
        items.delete(p, a["item_id"])
        assert audit.undo_last(p)["undone"] is True
        privacy.create_consent(
            p, participant_code="P01", source_ids=[a["item_id"]])
        with pytest.raises(PermissionError, match="linked consent"):
            audit.redo_last(p)
        assert sources.get(p, a["item_id"]) is not None
        assert sources.get(p, b["item_id"]) is not None
        # Undo of a source creation that is now consent-linked is also refused.
        c = _src(p, "C", "gamma text")
        privacy.create_consent(
            p, participant_code="P02", source_ids=[c["item_id"]])
        with pytest.raises(PermissionError, match="linked consent"):
            audit.undo_last(p)
        assert sources.get(p, c["item_id"]) is not None
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_partial_withdrawal_preserves_unpurged_historical_coverage(tmp_path):
    p = Project.create(tmp_path / "partial-hist.qlx", "Partial Hist")
    try:
        a = _src(p, "A", "alpha live")
        b = _src(p, "B", "BETA-HISTORY-SECRET")
        consent = privacy.create_consent(
            p, participant_code="P01", source_ids=[a["item_id"], b["item_id"]])
        # Legacy/raw deletion of B leaves history row for B.
        p.execute("DELETE FROM source_fts WHERE item_id = ?", (b["item_id"],))
        p.execute("DELETE FROM items WHERE id = ?", (b["item_id"],))
        p.conn.commit()
        out = privacy.withdraw_consent(
            p, consent["id"], source_ids=[a["item_id"]], reason="only A")
        assert out["full_withdrawal"] is False
        assert out["purge_scope"] == "source"
        assert out["tombstone"]["source_ids"] == [a["item_id"]]
        kept = privacy.get_consent(p, consent["id"])
        assert kept["source_ids"] == []
        hist = [r["source_id"] for r in p.query(
            "SELECT source_id FROM consent_source_history WHERE consent_id = ?",
            (consent["id"],))]
        assert hist == [b["item_id"]]
        assert sources.get(p, a["item_id"]) is None
        # Full withdrawal now records the outstanding historical source B.
        final = privacy.withdraw_consent(p, consent["id"])
        assert final["full_withdrawal"] is True
        assert final["tombstone"]["source_ids"] == [b["item_id"]]
        assert final["counts"]["historical_sources_recorded"] == 1
        assert p.scalar("SELECT COUNT(*) FROM consent_records") == 0
        assert p.scalar("SELECT COUNT(*) FROM consent_source_history") == 0
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


# -- P0.3: AI transport guard consistency ----------------------------------

class _RetryStub:
    """Local OpenAI-compatible server that withdraws on first attempt then 500s."""

    def __init__(self, on_first_request):
        self.requests: list[dict] = []
        self.on_first_request = on_first_request
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                stub.requests.append(json.loads(raw.decode("utf-8")))
                if len(stub.requests) == 1 and stub.on_first_request:
                    try:
                        stub.on_first_request()
                    except Exception:
                        pass
                    self.send_response(500)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def test_ai_before_request_rejects_withdrawal_and_stale_codebook(tmp_path):
    path = tmp_path / "ai-race.qlx"
    p = Project.create(path, "AI Race")
    stub = None
    try:
        src_a = _src(p, "Public source", "public source text")
        nested_folder = items.create(p, type=ItemType.FOLDER, name="Private folder")
        src_b = _src(p, "Private source", "private source text")
        items.move(p, nested_folder["id"], src_b["item_id"])
        code_public = coding.create_code(p, "PublicCode")
        private_code = coding.create_code(
            p, "PrivateCode", parent_id=nested_folder["id"])
        privacy.create_consent(
            p, participant_code="P01", purposes=["ai_processing"],
            source_ids=[src_a["item_id"]])
        consent_b = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis", "ai_processing"],
            source_ids=[src_b["item_id"]])
        ai.set_ai_enabled(p, True)
        cfg_base = {
            "kind": "openai_compatible", "model": "stub-model",
            "timeout": 2.0, "max_retries": 1,
        }

        # Variant 1: withdraw between the guard's source read and its consent
        # check (simulated by monkeypatching require_ai_consent once).
        cfg = {**cfg_base, "base_url": "http://127.0.0.1:9/v1"}
        preview = ai.preview_provider_run(p, src_a["item_id"], cfg)
        original_require = privacy.require_ai_consent

        def withdraw_inside(project, source_id, **kw):
            # Runs inside the guard's write transaction; delete the source via
            # a raw SQL step simulating a racing withdrawal, then call original.
            project.execute("DELETE FROM source_fts WHERE item_id = ?",
                            (src_a["item_id"],))
            project.execute("DELETE FROM items WHERE id = ?", (src_a["item_id"],))
            return original_require(project, source_id, **kw)

        privacy.require_ai_consent = withdraw_inside
        try:
            with pytest.raises(PermissionError):
                ai.run_provider_suggestions(
                    p, src_a["item_id"], cfg,
                    consent_token=preview["consent_token"])
        finally:
            privacy.require_ai_consent = original_require
        assert sources.get(p, src_a["item_id"]) is None
        # Restore a clean source A for variant 2 in a fresh project state.
        src_a = _src(p, "Public source", "public source text again")
        privacy.create_consent(
            p, participant_code="P01B", purposes=["ai_processing"],
            source_ids=[src_a["item_id"]])
        privacy.unlink_source(p, consent_b["id"], src_b["item_id"]) if False else None
        privacy.update_consent(p, consent_b["id"], source_ids=None) if False else None

        # Variant 2: withdrawal during the first transport attempt removes a
        # code from the cached codebook; the retry guard must abort.
        def withdraw_b():
            q = Project.open(path)
            try:
                privacy.withdraw_consent(q, consent_b["id"], reason="during call")
            finally:
                q.close()

        stub = _RetryStub(withdraw_b)
        cfg2 = {**cfg_base, "base_url": stub.base_url}
        preview2 = ai.preview_provider_run(p, src_a["item_id"], cfg2)
        assert any(c["name"] == "PrivateCode"
                   for c in preview2["data_scope"]["codebook"])
        with pytest.raises(Exception) as excinfo:
            ai.run_provider_suggestions(
                p, src_a["item_id"], cfg2,
                consent_token=preview2["consent_token"])
        assert "codebook or linked sources changed" in str(excinfo.value)
        assert len(stub.requests) == 1
        assert p.scalar("SELECT COUNT(*) FROM ai_runs") == 0
        assert sources.get(p, src_b["item_id"]) is None
        assert p.scalar("SELECT COUNT(*) FROM items WHERE id = ?",
                        (private_code["id"],)) == 0
        assert sources.get(p, src_a["item_id"]) is not None
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        if stub is not None:
            stub.close()
        p.close()


# -- P1.4: idempotency ownership -------------------------------------------

def test_idempotency_completion_requires_matching_fingerprint_and_source(tmp_path):
    p = Project.create(tmp_path / "idem.qlx", "Idem")
    try:
        src_a = _src(p, "A", "alpha text")
        src_b = _src(p, "B", "beta text")
        src_c = _src(p, "C", "gamma text")
        coding.create_code(p, "C")
        ai.set_ai_enabled(p, True)
        cfg = {"kind": "openai_compatible", "base_url": "http://127.0.0.1:9/v1",
               "model": "m", "timeout": 1.0}
        consent_c = privacy.create_consent(
            p, participant_code="PC", source_ids=[src_c["item_id"]])
        privacy.create_consent(
            p, participant_code="PA", purposes=["ai_processing"],
            source_ids=[src_a["item_id"]])
        privacy.create_consent(
            p, participant_code="PB", purposes=["ai_processing"],
            source_ids=[src_b["item_id"]])
        preview_a = ai.preview_provider_run(p, src_a["item_id"], cfg)
        cfg_obj = providers.parse_provider_config(cfg)

        def fingerprint(source_id):
            return ai._consent_fingerprint(
                source_id, sources.get_text(p, source_id),
                ai._codebook_context(p), config=cfg_obj,
                prompt_name="coding", prompt_template="", params={})

        fp_a = fingerprint(src_a["item_id"])
        assert ai._reserve_submission(
            p, token=preview_a["consent_token"], source_id=src_a["item_id"],
            fingerprint=fp_a, idempotency_key="K") == ("claimed", None)
        # Unrelated withdrawal clears the pending store and all preview tokens.
        privacy.withdraw_consent(p, consent_c["id"])
        assert not (p.settings().get("ai") or {}).get("idempotency")
        assert not (p.settings().get("ai") or {}).get("consents")
        # B reserves the same key with a fresh preview after the withdrawal.
        preview_b = ai.preview_provider_run(p, src_b["item_id"], cfg)
        fp_b = fingerprint(src_b["item_id"])
        assert ai._reserve_submission(
            p, token=preview_b["consent_token"], source_id=src_b["item_id"],
            fingerprint=fp_b, idempotency_key="K") == ("claimed", None)

        def add_run(run_id, source_id):
            p.execute(
                "INSERT INTO ai_runs(id, provider, model, source_id, created_at) "
                "VALUES (?, 'fake', 'm', ?, '2026-01-01T00:00:00Z')",
                (run_id, source_id))
            p.conn.commit()

        add_run("run-a", src_a["item_id"])
        add_run("run-b", src_b["item_id"])
        # A's late completion must not overwrite B's pending reservation.
        ai._complete_idempotency(p, "K", "run-a", fp_a, src_a["item_id"])
        entry = (p.settings().get("ai") or {})["idempotency"]["K"]
        assert entry["status"] == "pending"
        assert "run_id" not in entry
        # A late release with the wrong fingerprint must not remove B's entry.
        ai._release_idempotency(p, "K", fp_a)
        assert "K" in (p.settings().get("ai") or {})["idempotency"]
        # B's completion lands; replay resolves B's run, never A's.
        ai._complete_idempotency(p, "K", "run-b", fp_b, src_b["item_id"])
        outcome, run_id = ai._reserve_submission(
            p, token=preview_b["consent_token"], source_id=src_b["item_id"],
            fingerprint=fp_b, idempotency_key="K")
        assert (outcome, run_id) == ("replay", "run-b")
        # A stale replay crafted for a different source is rejected.
        with pytest.raises(PermissionError):
            ai._reserve_submission(
                p, token=preview_a["consent_token"], source_id=src_a["item_id"],
                fingerprint=fp_a, idempotency_key="K")
    finally:
        p.close()


# -- P1.5: explicit unlink not resurrected by stale journal snapshots ------

def test_stale_source_consents_journal_rows_cannot_restore_unlinked_link(tmp_path):
    p = Project.create(tmp_path / "unlink-undo.qlx", "Unlink Undo")
    try:
        src = _src(p, "S", "text")
        consent = privacy.create_consent(
            p, participant_code="P01", source_ids=[src["item_id"]])
        privacy.unlink_source(p, consent["id"], src["item_id"])
        assert p.scalar("SELECT COUNT(*) FROM consent_source_history") == 0
        # A stale snapshot (as if recorded while the link existed) must be
        # ignored because the explicit unlink removed its history row.
        audit._apply_op(p, {
            "op": "insert_rows", "table": "source_consents",
            "rows": [{"consent_id": consent["id"], "source_id": src["item_id"],
                      "created_at": "2026-01-01T00:00:00Z"}],
        })
        assert p.scalar("SELECT COUNT(*) FROM source_consents") == 0
        assert privacy.consent_state(p, src["item_id"])["state"] == "not_recorded"
        # Undo/redo cycles remain consistent.
        for _ in range(5):
            audit.undo_last(p)
            audit.redo_last(p)
        assert privacy.consent_state(p, src["item_id"])["state"] == "not_recorded"
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


# -- P1.6: report names and scope broadening -------------------------------

def test_report_title_scrub_and_invalidated_exclusion_cannot_broaden(tmp_path):
    p = Project.create(tmp_path / "rep-rename.qlx", "Report Rename")
    try:
        a = _src(p, "Allowed A", "alpha quote")
        b = _src(p, "Beta B", "BETA-SECRET-QUOTE")
        code = coding.create_code(p, "C")
        coding.code_span(p, code["id"], a["item_id"], 0, 5)
        coding.code_span(p, code["id"], b["item_id"], 0, 4)
        privacy.create_consent(
            p, participant_code="P01", participant_name="Jane Smith",
            purposes=["analysis", "sharing"], source_ids=[a["item_id"]])
        rep = reports.save_report(
            p, "Jane Smith interview", "old content",
            config={"title": "Neutral Title", "redaction": "masked",
                    "blocks": ["extracts"]})
        # Matrix containing B; report excludes it explicitly.
        mat = items.create(p, type=ItemType.MATRIX, name="Matrix B")
        p.execute(
            "INSERT INTO matrices(item_id, matrix_type, config, layout, data, modified_at) "
            "VALUES (?, 'coding', '{}', '{}', '{}', '2026-01-01T00:00:00Z')",
            (mat["id"],))
        items.move(p, b["item_id"], mat["id"])
        p.conn.commit()
        rep2 = reports.save_report(
            p, "Scoped report", "old scoped content",
            config={"blocks": ["extracts"], "redaction": "none",
                    "excluded_source_ids": [mat["id"]]})
        privacy.withdraw_consent(
            p, privacy.list_consents(p)[0]["id"], reason="withdraw A")
        # 1) Report name containing participant name is scrubbed.
        row = p.query_one(
            "SELECT i.name, r.content, r.config FROM reports r "
            "JOIN items i ON i.id = r.item_id WHERE r.item_id = ?", (rep["item_id"],))
        assert row["name"] == "Redacted report"
        assert json.loads(row["config"]).get("redaction") == "masked"
        assert "title" not in json.loads(row["config"])
        exported = exports.build_export(p, "json", report_id=rep["item_id"]).data.decode()
        assert "Jane" not in exported
        assert json.loads(exported)["title"] == "Redacted report"
        # 2) Exclusion through the invalidated matrix cannot silently drop and
        # let B's quote back into the report.
        row2 = p.query_one(
            "SELECT content, config FROM reports WHERE item_id = ?", (rep2["item_id"],))
        cfg2 = json.loads(row2["config"])
        assert cfg2["scope_ids"] == ["__privacy_invalidated__"]
        assert "excluded_source_ids" not in cfg2
        exported2 = exports.build_export(p, "json", report_id=rep2["item_id"]).data.decode()
        assert "BETA-SECRET-QUOTE" not in exported2
        assert json.loads(exported2).get("extracts", []) == []
        # B survives, re-parented out of the invalidated matrix.
        assert sources.get(p, b["item_id"]) is not None
        assert p.self_check()["ok"] is True
    finally:
        p.close()


# -- P1.7 / P1.8: memo ancestor framework and surviving AI suggestions -----

def test_framework_summary_for_linked_memo_ancestor_cleared(tmp_path):
    p = Project.create(tmp_path / "memo-fw.qlx", "Memo FW")
    try:
        folder = items.create(p, type=ItemType.FOLDER, name="Memo Folder")
        src = _src(p, "S", "source text")
        memo = memos.create(p, "Linked memo", "MEMO-QUOTE-SECRET",
                            parent_id=folder["id"])
        relations.link_memo(p, memo["item_id"], src["item_id"])
        keep = _src(p, "Keep", "keep")
        code = coding.create_code(p, "C")
        fw = framework.create(p, "FW", row_ids=[folder["id"], keep["item_id"]],
                              column_ids=[code["id"]])
        for row_id, summary in ((folder["id"], "folder summary MEMO-QUOTE-SECRET"),
                                (keep["item_id"], "keep summary")):
            framework.set_summary(p, fw["item_id"], row_id, code["id"],
                                  summary)
        p.conn.commit()
        consent = privacy.create_consent(
            p, participant_code="P01", source_ids=[src["item_id"]])
        out = privacy.withdraw_consent(p, consent["id"])
        assert out["counts"]["memos"] == 1
        view = framework.view(p, fw["item_id"])
        assert view["cells"][f"{folder['id']}|{code['id']}"]["summary"] == ""
        assert view["cells"][f"{keep['item_id']}|{code['id']}"]["summary"] == "keep summary"
        raw = _raw(tmp_path / "memo-fw.qlx")
        assert b"MEMO-QUOTE-SECRET" not in raw
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_surviving_confirmed_suggestion_becomes_stale_when_code_deleted(tmp_path):
    p = Project.create(tmp_path / "stale.qlx", "Stale AI")
    try:
        src_a = _src(p, "Withdrawn", "withdrawn text")
        folder = items.create(p, type=ItemType.FOLDER, name="Inside A",
                              parent_id=src_a["item_id"])
        nested_code = coding.create_code(p, "NestedCode", parent_id=folder["id"])
        src_b = _src(p, "Survivor", "beta quote on survivor")
        run = ai.run_fake_suggestions(
            p, src_b["item_id"],
            suggestions=[{"code_name": "NestedCode", "quote": "beta quote",
                          "rationale": "r"}])
        sug_id = run["suggestions"][0]["id"]
        ai.confirm_suggestion(p, sug_id)
        assert p.scalar("SELECT COUNT(*) FROM coding_references WHERE code_id = ?",
                        (nested_code["id"],)) == 1
        consent = privacy.create_consent(
            p, participant_code="P01", source_ids=[src_a["item_id"]])
        out = privacy.withdraw_consent(p, consent["id"])
        assert out["counts"]["stale_ai_suggestions"] == 1
        row = p.query_one("SELECT status, coding_reference_id FROM ai_suggestions WHERE id = ?",
                          (sug_id,))
        assert row["status"] == "stale"
        assert row["coding_reference_id"] is None
        assert p.scalar("SELECT COUNT(*) FROM coding_references WHERE ai_suggestion_id = ?",
                        (sug_id,)) == 0
        assert sources.get(p, src_b["item_id"]) is not None
        chk = p.self_check()
        assert chk["ok"] is True and chk["ai_consistency_ok"] is True
        backup = tmp_path / "stale-backup.qlx"
        p.backup(backup)
        restore_backup(backup, tmp_path / "stale-restored.qlx")
        assert p.self_check()["ok"] is True
    finally:
        p.close()


# -- P1.9: zero-link consent literal cleanup --------------------------------

def test_zero_link_withdrawal_scrubs_ai_notes_events_and_journal(tmp_path):
    path = tmp_path / "zero.qlx"
    p = Project.create(path, "Zero Link")
    try:
        keep = _src(p, "Keep", "keep source")
        coding.create_code(p, "C")
        run = ai.run_fake_suggestions(
            p, keep["item_id"],
            suggestions=[{"code_name": "C", "quote": "keep", "rationale": "Jane Smith said keep"}])
        sug = run["suggestions"][0]
        ai.reject_suggestion(p, sug["id"], note="Jane Smith was here")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Jane Smith")
        out = privacy.withdraw_consent(p, consent["id"])
        assert out["counts"]["audit_events_redacted"] > 0
        assert out["counts"]["command_journal_purged"] > 0
        details = "\n".join(r["detail"] or "" for r in p.query("SELECT detail FROM event_log"))
        assert "Jane Smith" not in details
        for jr in p.query("SELECT forward, inverse FROM command_journal"):
            assert "Jane Smith" not in (jr["forward"] or "") + (jr["inverse"] or "")
        live = p.query_one("SELECT rationale, decision_note FROM ai_suggestions WHERE id = ?",
                           (sug["id"],))
        assert live is not None
        assert "Jane Smith" not in (live["rationale"] or "")
        assert "Jane Smith" not in (live["decision_note"] or "")
        assert sources.get(p, keep["item_id"]) is not None
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
        raw = _raw(path)
        assert b"Jane Smith" not in raw
    finally:
        p.close()


# -- P1.10 / P1.11: consented code paths, memo relationships, masked fields -

def test_consented_export_leaf_code_paths_and_case_relationship_memo(tmp_path):
    p = Project.create(tmp_path / "code-path.qlx", "Code Path")
    try:
        private_folder = items.create(p, type=ItemType.FOLDER, name="Private Parent")
        inner = items.create(p, type=ItemType.FOLDER, name="Inner",
                             parent_id=private_folder["id"])
        code = coding.create_code(p, "LeafCode", parent_id=inner["id"])
        allowed = _src(p, "Allowed", "allowed source text")
        coding.code_span(p, code["id"], allowed["item_id"], 0, 7)
        case = items.create(p, type=ItemType.CASE, name="Private Case")
        memo = memos.create(p, "Memo with case link", "MEMO-BODY-SECRET")
        relations.link_memo(p, memo["item_id"], allowed["item_id"])
        relations.create_relationship(p, memo["item_id"], case["id"], name="rel")
        privacy.create_consent(
            p, participant_code="P01", purposes=["analysis", "quotation", "sharing"],
            source_ids=[allowed["item_id"]])
        data = json.loads(exports.build_export(p, "json", config={
            "redaction": "consented",
            "blocks": ["extracts", "codebook", "code_by_document", "summary", "memos"],
        }).data)
        assert data["extracts"][0]["code_path"] == "LeafCode"
        assert data["codebook"][0]["path"] == "LeafCode"
        assert data["code_by_document"]["rows"][0]["path"] == "LeafCode"
        assert {c["path"] for c in data["summary"]["codes"]} == {"LeafCode"}
        assert data.get("memos", []) == []
        text = json.dumps(data)
        assert "Private Parent" not in text
        assert "Private Case" not in text
        assert "MEMO-BODY-SECRET" not in text
    finally:
        p.close()


def test_masked_export_coder_backslash_email_codes_and_matrix_labels(tmp_path):
    p = Project.create(tmp_path / "maskedge.qlx", "Mask Edge")
    try:
        # coder with email display name
        p.execute(
            "INSERT INTO users(id, name, initials, created_at) VALUES (?,?,?,?)",
            ("u-email", "coder@example.org", "CE", "2026-01-01T00:00:00Z"))
        p.conn.commit()
        s1 = _src(p, "Marin Green", "marin quote text")
        s2 = _src(p, "Second", "second source text")
        s3 = _src(p, "EmailCodeSource", "email code source text")
        code = coding.create_code(p, "C")
        r1 = coding.code_span(p, code["id"], s1["item_id"], 0, 5, created_by="u-email")
        r2 = coding.code_span(p, code["id"], s2["item_id"], 0, 6)
        r3 = coding.code_span(p, code["id"], s3["item_id"], 0, 5)
        privacy.create_consent(
            p, participant_code=r"P\g<0>", participant_name="Marin Green",
            source_ids=[s1["item_id"]])
        privacy.create_consent(
            p, participant_code="p@example.org", participant_name="Secret Person",
            source_ids=[s3["item_id"]])
        data = json.loads(exports.build_export(
            p, "json", config={"redaction": "masked", "blocks": ["extracts"]}).data)
        by_ref = {e["reference_id"]: e for e in data["extracts"]}
        # Backslash/group-like pseudonym inserted literally, no regex expansion.
        assert by_ref[r1["id"]]["source_name"] == r"P\g<0>"
        assert by_ref[r1["id"]]["coder"] == "[email]"
        assert "Marin" not in json.dumps(data)
        assert "Secret Person" not in json.dumps(data)
        # Email-shaped participant code is masked even in structured fields.
        assert by_ref[r3["id"]]["source_name"] == "[email]"
        assert "p@example.org" not in json.dumps(data)
        # Duplicate coder field for normal coder absent; r2 source unlinked.
        assert by_ref[r2["id"]]["source_name"] != "Second"
        # Matrix labels for single-character sources are pseudonymised.
        x = _src(p, "X", "x source")
        y = _src(p, "Y", "y source")
        mat = items.create(p, type=ItemType.MATRIX, name="M")
        p.execute(
            "INSERT INTO matrices(item_id, matrix_type, config, layout, data, modified_at) "
            "VALUES (?, 'coding', ?, '{}', '{}', '2026-01-01T00:00:00Z')",
            (mat["id"], json.dumps({
                "rows": [{"kind": "items", "ids": [x["item_id"]]}],
                "columns": [{"kind": "code", "id": code["id"]}],
            })))
        p.conn.commit()
        mdata = json.loads(exports.build_export(
            p, "json", config={"redaction": "masked", "blocks": ["matrices"]}).data)
        labels = mdata["matrices"][0]["row_labels"]
        assert labels and labels[0] != "X"
        assert labels[0] == privacy._pii_masker(
            {r["source_id"]: r["pseudonym"] for r in privacy.pseudonym_map(p)}[x["item_id"]])
    finally:
        p.close()


# -- P1.14 / P2: restore, API, triggers, CLI, misc --------------------------

def test_restore_v4_missing_tombstone_table_fails_closed(tmp_path):
    path = tmp_path / "v4.qlx"
    p = Project.create(path, "V4")
    src = _src(p, "S", "text")
    privacy.create_consent(p, participant_code="P01", source_ids=[src["item_id"]])
    backup = tmp_path / "backup.qlx"
    p.backup(backup)
    p.close()
    damaged = tmp_path / "damaged.qlx"
    damaged.write_bytes(backup.read_bytes())
    conn = sqlite3.connect(damaged)
    conn.execute("DROP TABLE consent_tombstones")
    conn.commit()
    conn.close()
    with pytest.raises(PermissionError, match="cannot verify withdrawal tombstones"):
        restore_backup(backup, damaged, overwrite=True)
    restore_backup(backup, damaged, overwrite=True, allow_privacy_rollback=True)
    q = Project.open(damaged)
    try:
        assert q.self_check()["ok"] is True
    finally:
        q.close()


def test_api_withdraw_requires_body_user_id_validation_and_audit_chain(tmp_path):
    path = tmp_path / "api3.qlx"
    p = Project.create(path, "API 3")
    src = _src(p, "Doc", "hello")
    p.close()
    client = TestClient(create_app(path))
    # Bodyless POST withdrawal must not delete anything.
    res = client.post("/api/v1/privacy/consents", json={
        "participant_code": "P01", "source_ids": [src["item_id"]]})
    assert res.status_code == 200
    cid = res.json()["id"]
    res = client.post(f"/api/v1/privacy/consents/{cid}/withdraw")
    assert res.status_code == 400
    assert client.get(f"/api/v1/sources/{src['item_id']}").status_code == 200
    assert client.get(f"/api/v1/privacy/consents/{cid}").status_code == 200
    # Invalid user_id types/values return 400 and keep the audit chain valid.
    for bad_user in (7, ["x"], {"id": "x"}, "", "missing-user"):
        res = client.post("/api/v1/privacy/consents", json={
            "participant_code": f"P-{abs(hash(str(bad_user))) % 10000}",
            "user_id": bad_user})
        assert res.status_code == 400, (bad_user, res.text)
    valid_user = p.scalar("SELECT id FROM users LIMIT 1") if False else None
    q = Project.open(path, readonly=True)
    try:
        valid_user = q.scalar("SELECT id FROM users LIMIT 1")
        assert q.self_check()["ok"] is True
        assert audit.verify_chain(q)["ok"] is True
    finally:
        q.close()
    res = client.post("/api/v1/privacy/consents", json={
        "participant_code": "P-valid", "user_id": valid_user})
    assert res.status_code == 200, res.text
    q = Project.open(path, readonly=True)
    try:
        assert audit.verify_chain(q)["ok"] is True
    finally:
        q.close()


def test_tombstone_insert_guard_blocks_replace_and_null(tmp_path):
    p = Project.create(tmp_path / "tomb.qlx", "Tomb")
    try:
        p.execute(
            "INSERT INTO consent_tombstones(id, consent_id, participant_code, "
            "source_ids, reason, removed_counts, method, vacuumed, maintenance_error, "
            "purged_at, purge_scope, created_at) VALUES ('t1','c','P','[]','','{}',"
            "'m',0,'','2026-01-01T00:00:00Z','source','2026-01-01T00:00:00Z')")
        with pytest.raises(sqlite3.DatabaseError):
            p.execute(
                "INSERT OR REPLACE INTO consent_tombstones(id, consent_id, "
                "participant_code, source_ids, reason, removed_counts, method, "
                "vacuumed, maintenance_error, purged_at, purge_scope, created_at) "
                "VALUES ('t1','c','X','[]','','{}','m',0,'','2026-01-01T00:00:00Z',"
                "'source','2026-01-01T00:00:00Z')")
        with pytest.raises(sqlite3.DatabaseError):
            p.execute(
                "INSERT INTO consent_tombstones(id, consent_id, participant_code, "
                "source_ids, reason, removed_counts, method, vacuumed, "
                "maintenance_error, purged_at, purge_scope, created_at) VALUES "
                "(NULL,'c','P','[]','','{}','m',0,'','2026-01-01T00:00:00Z','source',"
                "'2026-01-01T00:00:00Z')")
        p.conn.rollback()
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_generic_source_item_without_content_is_purged(tmp_path):
    p = Project.create(tmp_path / "generic.qlx", "Generic")
    try:
        generic = items.create(p, type=ItemType.SOURCE, name="Generic source")
        consent = privacy.create_consent(
            p, participant_code="P01", source_ids=[generic["id"]])
        out = privacy.withdraw_consent(p, consent["id"])
        assert out["counts"]["sources"] == 1
        assert out["source_ids"] == [generic["id"]]
        assert p.scalar("SELECT COUNT(*) FROM items WHERE id = ?",
                        (generic["id"],)) == 0
        assert p.scalar("SELECT COUNT(*) FROM consent_records") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_journal_literal_matching_ignores_json_keys(tmp_path):
    p = Project.create(tmp_path / "key.qlx", "Key")
    try:
        named_id = _src(p, "id", "source named id")
        keep = _src(p, "Keep", "keep text")
        code = coding.create_code(p, "KeepCode")
        coding.code_span(p, code["id"], keep["item_id"], 0, 4)
        consent = privacy.create_consent(
            p, participant_code="P01", source_ids=[named_id["item_id"]])
        before_keep_rows = p.scalar(
            "SELECT COUNT(*) FROM command_journal WHERE target_id IN (?, ?)",
            (keep["item_id"], code["id"]))
        assert before_keep_rows >= 1
        out = privacy.withdraw_consent(p, consent["id"])
        assert out["counts"]["memos"] == 0
        after_keep_rows = p.scalar(
            "SELECT COUNT(*) FROM command_journal WHERE target_id IN (?, ?)",
            (keep["item_id"], code["id"]))
        assert after_keep_rows == before_keep_rows
        assert audit.undo_stack(p)["undo"] >= 1
        assert sources.get(p, keep["item_id"]) is not None
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_framework_config_prunes_invalidated_ids_and_undo_refreshes_paths(tmp_path):
    p = Project.create(tmp_path / "fwpath.qlx", "FW Path")
    try:
        src_a = _src(p, "A", "alpha source")
        mat = items.create(p, type=ItemType.MATRIX, name="RemovedMatrix")
        p.execute(
            "INSERT INTO matrices(item_id, matrix_type, config, layout, data, modified_at) "
            "VALUES (?, 'coding', '{}', '{}', '{}', '2026-01-01T00:00:00Z')",
            (mat["id"],))
        folder = items.create(p, type=ItemType.FOLDER, name="Folder",
                              parent_id=mat["id"])
        keep = _src(p, "Keep", "old keep text", parent_id=folder["id"])
        code = coding.create_code(p, "C")
        fw = framework.create(p, "FW", row_ids=[mat["id"], keep["item_id"]],
                              column_ids=[code["id"]])
        # Edit keep source after it was nested under the matrix/folder.
        sources.update_text(p, keep["item_id"], "new keep text")
        consent = privacy.create_consent(
            p, participant_code="P01", source_ids=[src_a["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        view = framework.view(p, fw["item_id"])
        assert [r["name"] for r in view["rows"]] == ["Keep"]
        exported = json.loads(exports.build_export(
            p, "json", config={"blocks": ["frameworks"]}).data)
        assert exported["frameworks"][0].get("error") is None
        # Undo the surviving source-text edit: the restored row must use the
        # refreshed hierarchy, not the obsolete RemovedMatrix path.
        assert audit.undo_last(p)["undone"] is True
        assert sources.get_text(p, keep["item_id"]) == "old keep text"
        row = p.query_one("SELECT hierarchical_name, parent_id FROM items WHERE id = ?",
                          (keep["item_id"],))
        assert row["parent_id"] == folder["id"]
        assert row["hierarchical_name"] == "Folder\\Keep"
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_cli_privacy_missing_item_returns_structured_json(tmp_path):
    from typer.testing import CliRunner

    from qualix.cli import app as cli_app

    path = tmp_path / "cli3.qlx"
    Project.create(path, "CLI 3").close()
    runner = CliRunner()
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "privacy", "withdraw-source", "missing"])
    assert res.exit_code == 1, res.output
    payload = json.loads(res.output)
    assert payload["error_type"] == "privacy"
    assert "no such item" in payload["error"]


def test_grouped_move_then_delete_of_linked_source_is_blocked(tmp_path):
    p = Project.create(tmp_path / "grouped.qlx", "Grouped")
    try:
        folder = items.create(p, type=ItemType.FOLDER, name="Folder")
        src = _src(p, "Linked", "linked source text")
        privacy.create_consent(
            p, participant_code="P01", source_ids=[src["item_id"]])
        spec = {"ops": [
            {"op": "update_rows", "table": "items",
             "values": {"parent_id": folder["id"]},
             "where": {"id": [src["item_id"]]}},
            {"op": "delete_rows", "table": "items",
             "where": {"id": [folder["id"]]}},
        ]}
        with pytest.raises(PermissionError, match="linked consent"):
            audit._guard_item_deletes(p, spec)
        # A grouped delete of an unrelated folder is still allowed.
        other = items.create(p, type=ItemType.FOLDER, name="Other")
        audit._guard_item_deletes(p, {"ops": [
            {"op": "delete_rows", "table": "items", "where": {"id": [other["id"]]}}]})
    finally:
        p.close()


def test_report_name_starting_with_bracket_private_is_still_scrubbed(tmp_path):
    p = Project.create(tmp_path / "bracket.qlx", "Bracket")
    try:
        src = _src(p, "Source", "text")
        privacy.create_consent(
            p, participant_code="P01", participant_name="Jane Smith",
            purposes=["analysis", "sharing"], source_ids=[src["item_id"]])
        rep = reports.save_report(
            p, "[Private] Jane Smith interview", "content",
            config={"blocks": ["summary"], "redaction": "masked"})
        privacy.withdraw_consent(p, privacy.list_consents(p)[0]["id"])
        name = p.scalar("SELECT name FROM items WHERE id = ?", (rep["item_id"],))
        assert name == "Redacted report"
        out = exports.build_export(p, "json", report_id=rep["item_id"]).data.decode()
        assert "Jane Smith" not in out
        assert "[Private]" not in out
    finally:
        p.close()
