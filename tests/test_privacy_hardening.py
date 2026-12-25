"""Regression tests for the AI-10 privacy hardening review (withdrawal, masking)."""

from __future__ import annotations

import json
import sqlite3

import pytest
from starlette.testclient import TestClient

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
    relations,
    reports,
    search,
    sources,
)
from qualix.web.app import create_app


def _src(p: Project, name: str, text: str, parent_id: str | None = None) -> dict:
    return sources.add_text(p, name, text, parent_id=parent_id)


def _raw(path) -> bytes:
    return path.read_bytes()


# -- undo / redo / derived snapshots --------------------------------------

def test_linked_source_delete_is_blocked_and_unlink_allows_delete(tmp_path):
    path = tmp_path / "blocked.qlx"
    p = Project.create(path, "Blocked")
    try:
        src = _src(p, "Helen Carter", "UNIQUE-HISTORY-SECRET-42 quote")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Helen Carter",
            contact="helen@example.org", source_ids=[src["item_id"]])
        with pytest.raises(PermissionError, match="linked consent"):
            items.delete(p, src["item_id"])
        assert sources.get(p, src["item_id"]) is not None
        assert privacy.consent_state(p, src["item_id"])["state"] == "consented"
        # Explicit unlink removes the historical link too, then delete is allowed
        # and can be undone without restoring consent coverage.
        privacy.unlink_source(p, consent["id"], src["item_id"])
        assert p.scalar("SELECT COUNT(*) FROM consent_source_history") == 0
        items.delete(p, src["item_id"])
        assert audit.undo_last(p)["undone"] is True
        assert sources.get(p, src["item_id"]) is not None
        assert privacy.consent_state(p, src["item_id"])["state"] == "not_recorded"
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_legacy_deleted_source_is_purged_through_history_and_audit(tmp_path):
    """Simulates a source deleted by an older version that allowed deleting a
    consent-linked source: history + withdrawal must purge all journal/audit
    evidence so undo/redo can never resurrect it."""
    path = tmp_path / "legacy.qlx"
    p = Project.create(path, "Legacy Deleted")
    try:
        src = _src(p, "Helen Carter", "UNIQUE-LEGACY-SECRET-42")
        code = coding.create_code(p, "C")
        coding.code_span(p, code["id"], src["item_id"], 0, 12)
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Helen Carter",
            contact="helen@example.org", source_ids=[src["item_id"]])
        # Raw cascade delete mimics the old service behaviour (no permission
        # check, no journal snapshot, source_consents cascaded, history kept).
        p.execute("DELETE FROM source_fts WHERE item_id = ?", (src["item_id"],))
        p.execute("DELETE FROM items WHERE id = ?", (src["item_id"],))
        p.conn.commit()
        assert p.scalar("SELECT COUNT(*) FROM source_consents") == 0
        assert p.scalar("SELECT COUNT(*) FROM consent_source_history") == 1
        out = privacy.withdraw_consent(p, consent["id"], reason="legacy")
        assert out["counts"]["sources"] == 0
        assert out["counts"]["historical_sources_recorded"] == 1
        assert out["source_ids"] == [src["item_id"]]
        assert out["tombstone"]["source_ids"] == [src["item_id"]]
        assert out["vacuumed"] is True
        for _ in range(30):
            if not audit.undo_last(p)["undone"]:
                break
        for _ in range(30):
            if not audit.redo_last(p)["redone"]:
                break
        assert sources.get(p, src["item_id"]) is None
        assert p.scalar("SELECT COUNT(*) FROM items WHERE id = ?",
                        (src["item_id"],)) == 0
        assert p.scalar("SELECT COUNT(*) FROM consent_records") == 0
        assert p.scalar("SELECT COUNT(*) FROM consent_source_history") == 0
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
        raw = _raw(path)
        assert b"UNIQUE-LEGACY-SECRET-42" not in raw
        assert b"Helen Carter" not in raw
        assert b"helen@example.org" not in raw
    finally:
        p.close()


def test_report_undo_withdraw_redo_cannot_restore_content(tmp_path):
    path = tmp_path / "redo.qlx"
    p = Project.create(path, "Redo")
    try:
        src = _src(p, "Target", "target quote SECRET-REPORT-77")
        consent = privacy.create_consent(
            p, participant_code="P01", source_ids=[src["item_id"]])
        rep = reports.save_report(
            p, "Saved", "report body SECRET-REPORT-77",
            config={"blocks": ["summary"], "scope_ids": [src["item_id"]]})
        rep_id = rep["item_id"]
        assert audit.undo_last(p)["undone"] is True
        assert p.scalar("SELECT COUNT(*) FROM reports WHERE item_id = ?",
                        (rep_id,)) == 0
        out = privacy.withdraw_consent(p, consent["id"], reason="withdraw")
        assert out["vacuumed"] is True
        assert audit.redo_last(p)["redone"] is False
        assert p.scalar("SELECT COUNT(*) FROM items WHERE id = ?", (rep_id,)) == 0
        assert p.scalar("SELECT COUNT(*) FROM reports WHERE item_id = ?",
                        (rep_id,)) == 0
        raw = _raw(path)
        assert b"SECRET-REPORT-77" not in raw
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_scrubbed_report_keeps_restrictive_redaction_config(tmp_path):
    p = Project.create(tmp_path / "rep.qlx", "Report")
    try:
        a = _src(p, "Alpha", "alpha quote")
        b = _src(p, "Beta", "beta quote")
        code = coding.create_code(p, "T")
        coding.code_span(p, code["id"], a["item_id"], 0, 5)
        coding.code_span(p, code["id"], b["item_id"], 0, len("beta quote"))
        privacy.create_consent(
            p, participant_code="P01", purposes=["analysis", "sharing"],
            source_ids=[a["item_id"]])
        rep = reports.save_report(
            p, "Consented report", "old content with Beta quote",
            config={"blocks": ["extracts"], "redaction": "consented"})
        rid = rep["item_id"]
        privacy.withdraw_consent(p, privacy.list_consents(p)[0]["id"])
        row = p.query_one("SELECT content, config FROM reports WHERE item_id = ?",
                          (rid,))
        assert row["content"] == ""
        assert json.loads(row["config"]) == {
            "blocks": ["extracts"], "redaction": "consented"}
        # Re-exporting the scrubbed report must not silently drop redaction and
        # expose non-consented source Beta.
        res = exports.build_export(p, "json", report_id=rid)
        text = res.data.decode()
        assert "beta quote" not in text
        assert "Beta" not in text
        assert json.loads(text)["extracts"] == []
        # Source B is still in the project and only shows in an unredacted export.
        assert sources.add_text(
            p, "Gamma", "gamma quote",
            expected_privacy_revision=p.settings().get("privacy_revision", 0))
        # keep project non-empty
        plain = exports.build_export(
            p, "json", config={"blocks": ["extracts"], "redaction": "none"}).data.decode()
        assert "beta quote" in plain
    finally:
        p.close()


def test_fts_index_does_not_retain_withdrawn_tokens_after_vacuum(tmp_path):
    path = tmp_path / "fts.qlx"
    p = Project.create(path, "FTS")
    try:
        src = _src(p, "Token source", "ZQXUNIQUETOKEN9199 appears only here")
        keep = _src(p, "Keep", "ZQXKEEPTOKEN1111 stays")
        consent = privacy.create_consent(
            p, participant_code="P01", source_ids=[src["item_id"]])
        assert search.text_search(p, "ZQXUNIQUETOKEN9199")["total"] >= 1
        out = privacy.withdraw_consent(p, consent["id"])
        assert out["vacuumed"] is True
        assert search.text_search(p, "ZQXUNIQUETOKEN9199")["total"] == 0
        assert search.text_search(p, "ZQXKEEPTOKEN1111")["total"] >= 1
        raw = _raw(path)
        assert b"ZQXUNIQUETOKEN9199" not in raw
        assert b"zqxuniquetoken9199" not in raw
        # FTS5 shadow data must not retain the withdrawn token either.
        for row in p.query("SELECT block FROM source_fts_data"):
            block = row["block"]
            if isinstance(block, (bytes, memoryview)):
                assert b"zqxuniquetoken9199" not in bytes(block).lower()
        assert b"ZQXKEEPTOKEN1111" in raw
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_multiple_consents_on_one_source_are_all_reconciled(tmp_path):
    path = tmp_path / "multi.qlx"
    p = Project.create(path, "Multi")
    try:
        src = _src(p, "Shared", "MULTI-CONSENT-SECRET-88")
        c1 = privacy.create_consent(
            p, participant_code="P01", participant_name="Alice Alpha",
            contact="alice@example.org", source_ids=[src["item_id"]])
        c2 = privacy.create_consent(
            p, participant_code="P02", participant_name="Bob Beta",
            contact="bob@example.org", source_ids=[src["item_id"]])
        out = privacy.withdraw_sources(p, [src["item_id"]], reason="both asked")
        assert len(out) == 2
        assert {o["consent_id"] for o in out} == {c1["id"], c2["id"]}
        assert p.scalar("SELECT COUNT(*) FROM consent_records") == 0
        assert p.scalar("SELECT COUNT(*) FROM source_consents") == 0
        assert sources.get(p, src["item_id"]) is None
        assert p.scalar("SELECT COUNT(*) FROM consent_tombstones") == 2
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
        raw = _raw(path)
        for needle in (b"Alice Alpha", b"Bob Beta", b"alice@example.org",
                       b"bob@example.org", b"MULTI-CONSENT-SECRET-88"):
            assert needle not in raw
    finally:
        p.close()


def test_nested_child_sources_withdrawn_atomically_without_stale_consent(tmp_path):
    path = tmp_path / "nested.qlx"
    p = Project.create(path, "Nested")
    try:
        parent = _src(p, "Parent", "PARENTSECRET-AAA")
        child = _src(p, "Child", "CHILDSECRET-BBB", parent_id=parent["item_id"])
        consent = privacy.create_consent(
            p, participant_code="P01",
            source_ids=[parent["item_id"], child["item_id"]])
        out = privacy.withdraw_consent(
            p, consent["id"], source_ids=[parent["item_id"]], reason="nested")
        assert out["purge_scope"] == "consent"
        assert out["full_withdrawal"] is True
        assert out["counts"]["sources"] == 2
        assert set(out["source_ids"]) == {parent["item_id"], child["item_id"]}
        assert p.scalar("SELECT COUNT(*) FROM consent_records") == 0
        assert p.scalar("SELECT COUNT(*) FROM source_consents") == 0
        assert sources.get(p, parent["item_id"]) is None
        assert sources.get(p, child["item_id"]) is None
        assert p.self_check()["ok"] is True
        raw = _raw(path)
        assert b"PARENTSECRET-AAA" not in raw
        assert b"CHILDSECRET-BBB" not in raw
    finally:
        p.close()

    # Explicitly naming both parent and child must not fail after mutation.
    path2 = tmp_path / "nested2.qlx"
    p2 = Project.create(path2, "Nested 2")
    try:
        parent = _src(p2, "Parent", "parent two")
        child = _src(p2, "Child", "child two", parent_id=parent["item_id"])
        consent = privacy.create_consent(
            p2, participant_code="P01",
            source_ids=[parent["item_id"], child["item_id"]])
        out = privacy.withdraw_consent(
            p2, consent["id"],
            source_ids=[parent["item_id"], child["item_id"]])
        assert out["counts"]["sources"] == 2
        assert p2.self_check()["ok"] is True
    finally:
        p2.close()

    # Invalid batch is rejected before any deletion.
    path3 = tmp_path / "atomic.qlx"
    p3 = Project.create(path3, "Atomic")
    try:
        keep = _src(p3, "Keep", "keep intact")
        with pytest.raises(KeyError):
            privacy.withdraw_sources(p3, [keep["item_id"], "missing-source"])
        assert sources.get(p3, keep["item_id"]) is not None
        assert p3.scalar("SELECT COUNT(*) FROM consent_tombstones") == 0
        memo = memos.create(p3, "Not a source", "memo text")
        with pytest.raises(ValueError):
            privacy.withdraw_sources(p3, [keep["item_id"], memo["item_id"]])
        assert sources.get(p3, keep["item_id"]) is not None
    finally:
        p3.close()


def test_derived_artifacts_invalidated_on_withdrawal(tmp_path):
    path = tmp_path / "derived.qlx"
    p = Project.create(path, "Derived")
    try:
        case = items.create(p, type=ItemType.CASE, name="Case A")
        tgt = _src(p, "Helen Carter", "DERIVED-TARGET-SECRET", parent_id=case["id"])
        keep = _src(p, "Keep", "keep text")
        code = coding.create_code(p, "Code")
        # second-hop memo closure: source -> memo1 -> memo2
        memo1 = memos.create(p, "Memo 1", "memo one DERIVED-TARGET-SECRET")
        memo2 = memos.create(p, "Memo 2", "memo two quotes DERIVED-TARGET-SECRET")
        memo3 = memos.create(p, "Memo 3", "unrelated memo")
        relations.link_memo(p, memo1["item_id"], tgt["item_id"])
        relations.link_memo(p, memo2["item_id"], memo1["item_id"])
        # ID-free query-result snapshot + its item.
        qitem = items.create(p, type=ItemType.QUERY_RESULT, name="Snapshot")
        p.execute(
            "INSERT INTO query_results(item_id, query_item_id, result, modified_at) "
            "VALUES (?, NULL, ?, '2026-01-01T00:00:00Z')",
            (qitem["id"], json.dumps({"text": "DERIVED-TARGET-SECRET"})))
        # saved matrix whose config has a participant descriptor label.
        mat = items.create(p, type=ItemType.MATRIX, name="Matrix")
        p.execute(
            "INSERT INTO matrices(item_id, matrix_type, config, layout, data, modified_at) "
            "VALUES (?, 'coding', ?, '{}', '{}', '2026-01-01T00:00:00Z')",
            (mat["id"], json.dumps({"rows": [{"kind": "attribute_value",
                                              "label": "Helen Carter"}],
                                    "columns": []})))
        # framework with target row, case row and keep row.
        fw = framework.create(
            p, "FW", row_ids=[tgt["item_id"], keep["item_id"], case["id"]],
            column_ids=[code["id"]])
        for row_id, summary in (
            (tgt["item_id"], "target cell summary"),
            (case["id"], "case cell SECRET-QUOTE"),
            (keep["item_id"], "keep cell summary"),
        ):
            framework.set_summary(p, fw["item_id"], row_id, code["id"],
                                  summary)
        # report scoped elsewhere but whose content includes the quote.
        other = items.create(p, type=ItemType.FOLDER, name="Other")
        rep = reports.save_report(
            p, "Elsewhere", "report body DERIVED-TARGET-SECRET",
            config={"blocks": ["extracts"], "scope_ids": [other["id"]]})
        p.conn.commit()
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Helen Carter",
            source_ids=[tgt["item_id"]])

        out = privacy.withdraw_consent(p, consent["id"], reason="derived")
        counts = out["counts"]
        assert counts["memos"] == 2
        assert counts["query_results_scrubbed"] == 1
        assert counts["matrices_invalidated"] == 1
        assert counts["saved_reports_scrubbed"] >= 1
        assert counts["cases"] == 1
        assert out["vacuumed"] is True
        # memos: linked chain removed, unlinked survives
        assert p.scalar("SELECT COUNT(*) FROM items WHERE id IN (?, ?, ?)",
                        (memo1["item_id"], memo2["item_id"], memo3["item_id"])) == 1
        assert p.scalar("SELECT COUNT(*) FROM items WHERE id = ?",
                        (memo3["item_id"],)) == 1
        # ID-free query snapshot + matrix removed entirely
        assert p.scalar("SELECT COUNT(*) FROM items WHERE id IN (?, ?)",
                        (qitem["id"], mat["id"])) == 0
        assert p.scalar("SELECT COUNT(*) FROM query_results") == 0
        assert p.scalar("SELECT COUNT(*) FROM matrices") == 0
        # report content cleared, config retained
        row = p.query_one("SELECT content, config FROM reports WHERE item_id = ?",
                          (rep["item_id"],))
        assert row["content"] == ""
        assert json.loads(row["config"]) == {
            "blocks": ["extracts"], "scope_ids": [other["id"]]}
        # framework keeps remaining rows; the bound case (all its sources
        # withdrawn) is purged with its summaries and row.
        assert items.get(p, case["id"]) is None
        view = framework.view(p, fw["item_id"])
        assert [r["name"] for r in view["rows"]] == ["Keep"]
        summaries = {k.split("|")[0]: c["summary"] for k, c in view["cells"].items()}
        assert tgt["item_id"] not in summaries
        assert f"{case['id']}|{code['id']}" not in view["cells"]
        assert view["cells"][f"{keep['item_id']}|{code['id']}"]["summary"] == "keep cell summary"
        exported = json.loads(exports.build_export(
            p, "json", config={"blocks": ["frameworks"]}).data)
        assert exported["frameworks"][0].get("error") is None
        assert exported["frameworks"][0]["row_labels"] == ["Keep"]
        assert exported["frameworks"][0]["cells"] == [
            ["keep cell summary"]]
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
        raw = _raw(path)
        for needle in (b"DERIVED-TARGET-SECRET", b"target cell summary",
                       b"case cell SECRET-QUOTE", b"Helen Carter",
                       b"memo one", b"memo two"):
            assert needle not in raw
        assert b"keep cell summary" in raw
    finally:
        p.close()


# -- masking / consented export hardening ----------------------------------

def test_masked_export_short_names_partial_quotes_and_structural_fields(tmp_path):
    p = Project.create(tmp_path / "mask.qlx", "Mask Study")
    try:
        li = _src(p, "Li", "Li met Jane Smith at the clinic on Monday.")
        summary_src = _src(p, "Summary", "plain summary source")
        code = coding.create_code(p, "Li")
        full_ref = coding.code_span(
            p, code["id"], li["item_id"], 0, len("Li met Jane Smith"))
        jane_at = "Li met Jane Smith at the clinic on Monday.".index("Jane")
        partial_ref = coding.code_span(p, code["id"], li["item_id"], jane_at, 4)
        summary_ref = coding.code_span(p, code["id"], summary_src["item_id"], 0, 6)
        privacy.create_consent(
            p, participant_code="P01", participant_name="Jane Smith",
            purposes=["analysis", "quotation", "sharing"],
            source_ids=[li["item_id"]])
        fake_uuid = "12345678-1234-1234-1234-123456789012"
        data = json.loads(exports.build_export(p, "json", config={
            "blocks": ["summary", "extracts", "codebook"],
            "redaction": "masked",
            "excluded_source_ids": [fake_uuid],
        }).data)
        assert isinstance(data["summary"], dict)
        assert data["summary"]["counts"]["sources"] == 2
        assert data["blocks"] == ["summary", "extracts", "codebook"]
        assert data["config"]["redaction"] == "masked"
        assert data["config"]["excluded_source_ids"] == [fake_uuid]
        by_ref = {e["reference_id"]: e for e in data["extracts"]}
        assert set(by_ref) == {full_ref["id"], partial_ref["id"], summary_ref["id"]}
        # Source names are pseudonymised through source ids even when short.
        assert by_ref[full_ref["id"]]["source_name"] == "P01"
        assert by_ref[full_ref["id"]]["source_path"] == "P01"
        assert by_ref[summary_ref["id"]]["source_name"] != "Summary"
        assert by_ref[summary_ref["id"]]["source_path"] == \
            by_ref[summary_ref["id"]]["source_name"]
        # Quotes covering only a first name are masked via name tokens.
        assert by_ref[full_ref["id"]]["quote"] == "P01 met P01"
        assert by_ref[partial_ref["id"]]["quote"] == "P01"
        assert "Li" not in json.dumps(data)
        assert "Jane" not in json.dumps(data)
        # Numeric-looking uuid in config/excluded ids untouched by phone masking.
        assert fake_uuid in exports.build_export(p, "json", config={
            "blocks": ["summary"], "redaction": "masked",
            "excluded_source_ids": [fake_uuid]}).data.decode()
    finally:
        p.close()


def test_consented_export_drops_mixed_memos_cases_and_derived_blocks(tmp_path):
    p = Project.create(tmp_path / "strict.qlx", "Strict")
    try:
        a = _src(p, "Alpha", "alpha quote one")
        b = _src(p, "Beta", "beta quote two")
        code = coding.create_code(p, "T")
        coding.code_span(p, code["id"], a["item_id"], 0, 5)
        coding.code_span(p, code["id"], b["item_id"], 0, 4)
        only_a = memos.create(p, "Only A", "alpha memo text")
        mixed = memos.create(p, "Mixed", "mixed memo alpha beta text")
        only_b = memos.create(p, "Only B", "beta memo text")
        loose = memos.create(p, "Loose", "loose memo text")
        relations.link_memo(p, only_a["item_id"], a["item_id"])
        relations.link_memo(p, mixed["item_id"], a["item_id"])
        relations.link_memo(p, mixed["item_id"], b["item_id"])
        relations.link_memo(p, only_b["item_id"], b["item_id"])
        case = items.create(p, type=ItemType.CASE, name="Case Shared")
        p.execute(
            "INSERT INTO links(id, kind, from_item_id, to_item_id, created_at, "
            "modified_at) VALUES ('rel-case-a', 'relationship', ?, ?, "
            "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
            (case["id"], a["item_id"]))
        privacy.create_consent(
            p, participant_code="P01", purposes=["analysis", "quotation", "sharing"],
            source_ids=[a["item_id"]])
        cfg = {
            "redaction": "consented", "include_project_level": True,
            "blocks": ["summary", "codebook", "extracts", "memos", "cases",
                       "matrices", "frameworks", "relationships"],
        }
        data = json.loads(exports.build_export(p, "json", config=cfg).data)
        assert {e["source_name"] for e in data["extracts"]} == {"Alpha"}
        assert [m["name"] for m in data["memos"]] == ["Only A"]
        assert data["cases"] == []
        assert data["matrices"] == []
        assert data["frameworks"] == []
        assert data["relationships"] == []
        text = json.dumps(data)
        for hidden in ("Mixed", "Only B", "Loose", "Case Shared",
                       "beta quote", "mixed memo", "loose memo"):
            assert hidden not in text
        # Explicitly scoping an unlinked memo does not bypass consent rules.
        scoped = json.loads(exports.build_export(p, "json", config={
            "redaction": "consented", "blocks": ["memos"],
            "scope_ids": [loose["item_id"]]}).data)
        assert scoped.get("memos", []) == []
    finally:
        p.close()


# -- audit / consent validation / self-check -------------------------------

def test_audit_redaction_removes_names_notes_and_reseals_chain(tmp_path):
    path = tmp_path / "audit.qlx"
    p = Project.create(path, "Audit")
    try:
        tgt = _src(p, "Helen Carter", "quote needed for AI run")
        keep = _src(p, "Keep Me", "keep source text")
        code = coding.create_code(p, "Theme")
        run = ai.run_fake_suggestions(
            p, tgt["item_id"],
            suggestions=[{"code_name": "Theme", "quote": "quote",
                          "rationale": "because"}])
        sug = run["suggestions"][0]
        ai.reject_suggestion(p, sug["id"], note="bad: Helen Carter note SIG-991")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Helen Carter",
            contact="helen@example.org", notes="private note SIG-991",
            source_ids=[tgt["item_id"]])
        before = p.query("SELECT detail FROM event_log WHERE item_id = ?",
                         (keep["item_id"],))
        assert before and "Keep Me" in before[0]["detail"]
        out = privacy.withdraw_consent(p, consent["id"], reason="audit")
        assert out["counts"]["audit_events_redacted"] > 0
        details = "\n".join(r["detail"] or "" for r in p.query(
            "SELECT detail FROM event_log"))
        for secret in ("Helen Carter", "SIG-991", "private note", "helen@example.org"):
            assert secret not in details
        keep_event = p.query_one(
            "SELECT detail FROM event_log WHERE item_id = ?", (keep["item_id"],))
        assert "Keep Me" in keep_event["detail"]
        ev = json.loads(p.query_one(
            "SELECT detail FROM event_log WHERE event_type = "
            "'privacy.consent_withdrawn'")["detail"])
        assert ev["audit_events_redacted"] == out["counts"]["audit_events_redacted"]
        assert audit.verify_chain(p)["ok"] is True
        # New events append cleanly to the re-sealed chain.
        privacy.create_consent(p, participant_code="P02")
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
        raw = _raw(path)
        assert b"SIG-991" not in raw
        assert b"Helen Carter" not in raw
    finally:
        p.close()


def test_noncanonical_and_falsey_consent_values_rejected(tmp_path):
    p = Project.create(tmp_path / "validate.qlx", "Validate")
    try:
        for bad in ("2026-2-01T00:00:00Z", "2026-02-1T00:00:00Z",
                    "2026-02-01T00:00:00", "2026-02-01 00:00:00Z"):
            with pytest.raises(ValueError):
                privacy.create_consent(p, participant_code="P01", expires_at=bad)
        c = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            expires_at="2026-12-31T23:59:59Z")
        for kwargs in ({"purposes": None}, {"expires_at": ""},
                       {"expires_at": False}, {"granted_at": ""},
                       {"granted_at": 0}, {"purposes": []}):
            with pytest.raises(ValueError):
                privacy.update_consent(p, c["id"], **kwargs)
        updated = privacy.update_consent(p, c["id"], purposes=["analysis"])
        assert updated["purposes"] == ["analysis"]
        assert privacy.consent_state(p, "x", now="2027-01-01T00:00:00Z")["state"] == "not_recorded"
        # Tampered non-canonical timestamp is caught by self_check/restore.
        p.execute("UPDATE consent_records SET expires_at = '2026-2-01T00:00:00Z' "
                  "WHERE id = ?", (c["id"],))
        p.conn.commit()
        chk = p.self_check()
        assert chk["ok"] is False and chk["privacy_consistency_ok"] is False
        assert any(e["code"] == "invalid_consent_timestamp"
                   for e in chk["privacy_consistency_errors"])
        bad_backup = tmp_path / "bad-backup.qlx"
        p.backup(bad_backup)
        with pytest.raises(ValueError, match="privacy consistency"):
            restore_backup(bad_backup, tmp_path / "restored.qlx")
    finally:
        p.close()


def test_self_check_and_restore_require_privacy_triggers_and_index(tmp_path):
    path = tmp_path / "structure.qlx"
    p = Project.create(path, "Structure")
    try:
        consent = privacy.create_consent(p, participant_code="P01")
        privacy.withdraw_consent(p, consent["id"])
        assert p.self_check()["ok"] is True
        p.execute("DROP TRIGGER consent_tombstones_no_delete")
        chk = p.self_check()
        assert chk["ok"] is False
        assert any(e["code"] == "privacy_schema_issue"
                   and "consent_tombstones_no_delete" in e["detail"]
                   for e in chk["privacy_consistency_errors"])
        bad = tmp_path / "bad-trigger.qlx"
        p.backup(bad)
    finally:
        p.close()
    with pytest.raises(ValueError, match="privacy consistency"):
        restore_backup(bad, tmp_path / "out.qlx")

    path2 = tmp_path / "structure2.qlx"
    p2 = Project.create(path2, "Structure 2")
    try:
        p2.execute("DROP INDEX idx_consent_participant")
        chk = p2.self_check()
        assert chk["ok"] is False
        assert any("idx_consent_participant" in e.get("detail", "")
                   for e in chk["privacy_consistency_errors"])
    finally:
        p2.close()


# -- AI gating / tokens / secure maintenance -------------------------------

def test_ai_tokens_invalidated_on_withdrawal_and_missing_source_rejected(tmp_path):
    p = Project.create(tmp_path / "ai-token.qlx", "AI Token")
    try:
        src = _src(p, "Interview", "I love fishing.")
        coding.create_code(p, "Fishing")
        ai.set_ai_enabled(p, True)
        cfg = {"kind": "openai_compatible", "base_url": "http://127.0.0.1:9/v1",
               "model": "local-test-model", "timeout": 1.0}
        sid = src["item_id"]
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis", "ai_processing"],
            source_ids=[sid])
        preview = ai.preview_provider_run(p, sid, cfg)
        token = preview["consent_token"]
        assert p.settings()["ai"].get("consents")
        # Revoking consent after preview blocks the run before any network use.
        privacy.update_consent(p, consent["id"], status="pending")
        with pytest.raises(PermissionError, match="ai_processing"):
            ai.run_provider_suggestions(p, sid, cfg, consent_token=token)

        privacy.update_consent(p, consent["id"], status="granted")
        preview = ai.preview_provider_run(p, sid, cfg)
        token = preview["consent_token"]
        out = privacy.withdraw_consent(p, consent["id"])
        assert out["vacuumed"] is True
        ai_cfg = p.settings().get("ai") or {}
        assert not ai_cfg.get("consents")
        assert not ai_cfg.get("idempotency")
        with pytest.raises(PermissionError, match="withdrawn|deleted|consent"):
            ai._reserve_submission(
                p, token=token, source_id=sid, fingerprint="stale",
                idempotency_key=None)
        with pytest.raises((KeyError, PermissionError)):
            ai.run_provider_suggestions(p, sid, cfg, consent_token=token)
    finally:
        p.close()


def test_wal_checkpoint_busy_reports_pending_and_retry_completes(tmp_path):
    path = tmp_path / "wal.qlx"
    p = Project.create(path, "WAL")
    reader = None
    try:
        src = _src(p, "Busy", "WALBUSYSECRET-123 " + "filler text " * 100)
        consent = privacy.create_consent(
            p, participant_code="P01", source_ids=[src["item_id"]])
        reader = sqlite3.connect(path, isolation_level=None)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM items").fetchone()
        out = privacy.withdraw_consent(p, consent["id"], reason="busy reader")
        assert out["vacuumed"] is False
        assert "wal_checkpoint" in out["maintenance_error"]
        tomb = privacy.get_tombstone(p, out["tombstone_id"])
        assert tomb["vacuumed"] is False
        assert "wal_checkpoint" in tomb["maintenance_error"]
        chk = p.self_check()
        assert chk["ok"] is True and chk["privacy_consistency_ok"] is True
        reader.execute("COMMIT")
        reader.close()
        reader = None
        retry = privacy.complete_pending_vacuum(p)
        assert retry["completed"] == 1 and retry["pending"] == 0
        fixed = privacy.get_tombstone(p, out["tombstone_id"])
        assert fixed["vacuumed"] is True and fixed["maintenance_error"] == ""
        again = privacy.complete_pending_vacuum(p)
        assert again == {"pending": 0, "completed": 0, "tombstones": []}
        raw = _raw(path)
        assert b"WALBUSYSECRET-123" not in raw
        assert p.self_check()["ok"] is True
    finally:
        if reader is not None:
            try:
                reader.execute("COMMIT")
                reader.close()
            except Exception:
                pass
        p.close()


# -- restore / transaction callback edge cases ----------------------------

def test_restore_cannot_silently_reverse_withdrawal(tmp_path):
    path = tmp_path / "guard.qlx"
    p = Project.create(path, "Guard")
    src = _src(p, "Helen Carter", "guard secret text")
    consent = privacy.create_consent(
        p, participant_code="P01", participant_name="Helen Carter",
        source_ids=[src["item_id"]])
    backup = tmp_path / "before-withdraw.qlx"
    p.backup(backup)
    privacy.withdraw_consent(p, consent["id"])
    p.close()

    with pytest.raises(PermissionError, match="tombstones"):
        restore_backup(backup, path, overwrite=True)
    q = Project.open(path, readonly=True)
    try:
        assert sources.get(q, src["item_id"]) is None
        assert q.scalar("SELECT COUNT(*) FROM consent_tombstones") == 1
    finally:
        q.close()

    restore_backup(backup, path, overwrite=True, allow_privacy_rollback=True)
    q = Project.open(path)
    try:
        assert sources.get(q, src["item_id"]) is not None
        assert q.self_check()["ok"] is True
    finally:
        q.close()


def test_nested_transaction_rollback_discards_after_commit_callbacks(tmp_path):
    p = Project.create(tmp_path / "callbacks.qlx", "Callbacks")
    called: list[str] = []
    try:
        with p.transaction():
            try:
                with p.transaction():
                    p.after_commit(lambda _p: called.append("rolled-back-nested"))
                    raise RuntimeError("inner failure")
            except RuntimeError:
                pass
            p.after_commit(lambda _p: called.append("outer-kept"))
        assert called == ["outer-kept"]

        called.clear()
        with pytest.raises(RuntimeError):
            with p.transaction():
                p.after_commit(lambda _p: called.append("rolled-back-outer"))
                raise RuntimeError("outer failure")
        assert called == []
    finally:
        p.close()


# -- API / CLI edge validation ---------------------------------------------

def test_privacy_api_strict_edge_validation(tmp_path):
    path = tmp_path / "api-edge.qlx"
    p = Project.create(path, "API Edge")
    src = _src(p, "Doc", "hello world")
    p.close()
    client = TestClient(create_app(path))
    res = client.post("/api/v1/privacy/consents", json={
        "participant_code": "P01", "source_ids": [src["item_id"]]})
    assert res.status_code == 200
    cid = res.json()["id"]
    assert client.post(f"/api/v1/privacy/consents/{cid}/sources",
                       json={"source_ids": None}).status_code == 400
    assert client.post(f"/api/v1/privacy/consents/{cid}/sources",
                       json={}).status_code == 400
    assert client.patch(f"/api/v1/privacy/consents/{cid}",
                        json={"purposes": None}).status_code == 400
    assert client.patch(f"/api/v1/privacy/consents/{cid}",
                        json={"expires_at": ""}).status_code == 400
    assert client.patch(f"/api/v1/privacy/consents/{cid}",
                        json={"expires_at": False}).status_code == 400
    assert client.post("/api/v1/privacy/pii/scan",
                       json={"source_id": ""}).status_code == 400
    assert client.get("/api/v1/privacy/pii/scan?source_id=").status_code == 400
    assert client.post("/api/v1/privacy/pii/scan", json={}).status_code == 200


def test_privacy_cli_duplicate_consent_is_structured_error(tmp_path):
    from typer.testing import CliRunner

    from qualix.cli import app as cli_app

    path = tmp_path / "cli-dup.qlx"
    Project.create(path, "CLI Dup").close()
    runner = CliRunner()
    res1 = runner.invoke(cli_app, [
        "--project", str(path), "--json", "privacy", "create", "--code", "P01"])
    assert res1.exit_code == 0, res1.output
    res2 = runner.invoke(cli_app, [
        "--project", str(path), "--json", "privacy", "create", "--code", "P01"])
    assert res2.exit_code == 1
    payload = json.loads(res2.output)
    assert "participant_code" in payload["error"]
    assert payload["error_type"] == "privacy"
