"""GAP-IP-09: PII scan scope, withdrawal residual policy and preflight."""

from __future__ import annotations

import json

from qualix.db import Project
from qualix.services import (
    ai_chat, cases, coding, framework, memos, privacy, saved_queries, sources,
)


def _withdraw_fixture(tmp_path, memo_text="Email jane.doe@example.org applies."):
    p = Project.create(tmp_path / "residual.qlx", "Residual")
    src = sources.add_text(p, "P02 interview", "Private trust quote.")
    memo = memos.create(p, "Unlinked memo", memo_text)
    consent = privacy.create_consent(
        p, participant_code="P02", participant_name="Jane Doe",
        contact="jane.doe@example.org", purposes=["analysis", "quotation"],
        source_ids=[src["item_id"]])
    return p, src, memo, consent


def test_scan_pii_scope_all_covers_extended_stores_without_persisting(tmp_path):
    p = Project.create(tmp_path / "scan-all.qlx", "Scan all")
    try:
        src = sources.add_text(
            p, "S", "Contact jane.doe@example.org or +1 555-123-4567.")
        p.execute("UPDATE sources SET metadata = ? WHERE item_id = ?",
                  (json.dumps({"html_title": "Jane Doe page"}), src["item_id"]))
        p.commit()
        memo = memos.create(p, "Memo", "Call 555-123-4567 about consent.")
        ann = p.query_one("SELECT id FROM annotations") or None
        from qualix.services import annotations
        annotations.create(p, src["item_id"], "See jane.doe@example.org", length_x=0)
        p.update_settings(
            logbook=[{"id": "lb1", "title": "Field note jane.doe@example.org",
                      "body": "Observed Jane Doe.", "tags": ["P02"],
                      "kind": "note", "occurred_at": "2026-01-01T00:00:00Z",
                      "created_at": "2026-01-01T00:00:00Z",
                      "updated_at": "2026-01-01T00:00:00Z", "links": []}],
            ai_chat_sessions=[{
                "id": "sess1", "title": "Chat about Jane Doe", "messages": [
                    {"id": "m1", "role": "assistant",
                     "content": "Quote jane.doe@example.org",
                     "citations": [{"text": "mail 555-123-4567"}]}],
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z"}],
            ai_use_statement={"draft": {"text": "Jane Doe narrative."}},
            ai_prompts={"project": {"p1": {"name": "Custom",
                                           "body": "Ask Jane Doe"}}},
        )
        before_blob = json.dumps(p.settings(), sort_keys=True)
        before_events = p.scalar("SELECT COUNT(*) FROM event_log")
        content = privacy.scan_pii(p)
        types = {f["item_type"] for f in content["findings"]}
        assert {"source", "memo", "annotation"} <= types
        assert "logbook" not in types
        everything = privacy.scan_pii(p, scope="all")
        all_types = {f["item_type"] for f in everything["findings"]}
        assert {"source", "memo", "metadata", "logbook", "chat_session",
                "chat_message", "statement", "prompt"} <= all_types
        assert everything["scanned_by_type"]["logbook"] >= 1
        assert everything["total"] == len(everything["findings"])
        # Findings are not persisted anywhere in project settings/audit.
        assert json.dumps(p.settings(), sort_keys=True) == before_blob
        assert p.scalar("SELECT COUNT(*) FROM event_log") == before_events
        # Limit truncation is deterministic and reports totals.
        limited = privacy.scan_pii(p, scope="all", limit=1)
        assert limited["returned"] == 1
        assert limited["truncated"] is True
        assert limited["total"] == everything["total"]
        # Item type filtering and validation.
        only_log = privacy.scan_pii(p, scope="all", item_types=["logbook"])
        assert all(f["item_type"] == "logbook" for f in only_log["findings"])
        try:
            privacy.scan_pii(p, scope="bogus")
            assert False
        except ValueError:
            pass
        # Memo-specific scan still works.
        one = privacy.scan_pii(p, memo["item_id"])
        assert all(f["item_id"] == memo["item_id"] for f in one["findings"])
    finally:
        p.close()


def test_withdrawal_reports_residual_pii_without_raw_text(tmp_path):
    p, src, memo, consent = _withdraw_fixture(tmp_path)
    try:
        result = privacy.withdraw_consent(p, consent["id"])
        assert result["counts"]["residual_pii_findings"] > 0
        residual = result["residual_pii"]
        assert residual["total"] > 0
        assert residual["containers"].get("memo", 0) >= 1
        assert memo["item_id"] in residual["item_ids"]
        blob = json.dumps(result)
        assert "jane.doe@example.org" not in blob
        assert "Jane Doe" not in blob
        tomb = p.query_one(
            "SELECT removed_counts FROM consent_tombstones WHERE id = ?",
            (result["tombstone_id"],))
        counts = json.loads(tomb["removed_counts"])
        assert counts["residual_pii_findings"] > 0
        # The unlinked memo remains findable with scope=all.
        scan = privacy.scan_pii(p, scope="all")
        assert any(f["item_type"] == "memo" and
                   f["item_id"] == memo["item_id"] for f in scan["findings"])
    finally:
        p.close()


def test_withdraw_redact_residual_preserves_unrelated_sentences(tmp_path):
    p, src, memo, consent = _withdraw_fixture(
        tmp_path,
        memo_text="Email jane.doe@example.org applies. Keep this unrelated note.")
    try:
        result = privacy.withdraw_consent(
            p, consent["id"], redact_residual=True)
        assert result["counts"].get("residual_memos_redacted", 0) >= 1
        assert result["residual_pii"]["total"] == 0
        row = p.query_one("SELECT plain_text FROM sources WHERE item_id = ?",
                          (memo["item_id"],))
        assert "Keep this unrelated note." in row["plain_text"]
        assert "jane.doe@example.org" not in row["plain_text"]
        fts = p.scalar("SELECT text FROM source_fts WHERE item_id = ?",
                       (memo["item_id"],))
        assert "Keep this unrelated note." in fts
        assert "jane.doe@example.org" not in fts
    finally:
        p.close()


def test_withdraw_purge_unlinked_memos_flag_and_idempotence(tmp_path):
    p, src, memo, consent = _withdraw_fixture(tmp_path)
    try:
        unrelated = memos.create(p, "Other memo", "Nothing sensitive here.")
        result = privacy.withdraw_consent(
            p, consent["id"], purge_unlinked_memos=True)
        assert result["counts"]["memos_unlinked_purged"] == 1
        assert p.query_one("SELECT 1 FROM items WHERE id = ?",
                           (memo["item_id"],)) is None
        assert p.query_one("SELECT 1 FROM items WHERE id = ?",
                           (unrelated["item_id"],)) is not None
        assert result["residual_pii"]["total"] == 0
        # Second withdrawal of the same consent cannot resurrect anything.
        try:
            privacy.withdraw_consent(p, consent["id"])
            assert False
        except KeyError:
            pass
        assert p.query_one("SELECT 1 FROM items WHERE id = ?",
                           (unrelated["item_id"],)) is not None
    finally:
        p.close()


def test_export_share_pii_preflight_and_warnings(tmp_path):
    from starlette.testclient import TestClient
    from qualix.services import exports, share
    from qualix.web.app import create_app

    path = tmp_path / "preflight.qlx"
    p = Project.create(path, "Preflight")
    src = sources.add_text(p, "S", "Email jane.doe@example.org here.")
    code = coding.create_code(p, "Theme")
    coding.code_span(p, code["id"], src["item_id"], 0, 5)
    p.close()

    p = Project.open(path, readonly=True)
    try:
        unmasked = exports.build_export(
            p, "json", config={"blocks": ["extracts"]})
        payload = json.loads(unmasked.data)
        assert payload["pii_preflight"]["total"] >= 1
        assert any("PII preflight" in w for w in payload["warnings"])
        assert unmasked.pii_preflight["total"] >= 1
        assert unmasked.warnings

        masked = exports.build_export(
            p, "json", config={"blocks": ["extracts"], "redaction": "masked"})
        masked_payload = json.loads(masked.data)
        assert masked_payload["pii_preflight"]["redaction"] == "masked"
        assert "jane.doe@example.org" not in json.dumps(masked_payload)

        shared = share.build_share(p, "html", config={"blocks": ["extracts"]})
        assert shared.pii_preflight["total"] >= 1
        assert any("PII preflight" in w for w in shared.warnings)
        assert shared.warnings
    finally:
        p.close()

    client = TestClient(create_app(path))
    try:
        r = client.post("/api/v1/exports", json={
            "format": "json", "config": {"blocks": ["extracts"]}})
        assert r.status_code == 200
        assert int(r.headers.get("X-Qualix-PII-Findings", "0")) >= 1
        assert r.headers.get("X-Qualix-Warnings")
        r = client.post("/api/v1/share", json={
            "format": "html", "config": {"blocks": ["extracts"]}})
        assert r.status_code == 200
        assert int(r.headers.get("X-Qualix-PII-Findings", "0")) >= 1
        assert r.headers.get("X-Qualix-Warnings")
        r = client.post("/api/v1/privacy/pii/scan", json={"scope": "all"})
        assert r.status_code == 200
        assert r.json()["scope"] == "all"
    finally:
        client.close()
