"""Second-round AI-10 privacy review regressions."""

from __future__ import annotations

import json
import sqlite3
import zipfile

import pytest
from starlette.testclient import TestClient

from qualix import db
from qualix.constants import ItemType
from qualix.db import Project, restore_backup
from qualix.services import (
    ai,
    annotations,
    audit,
    coding,
    exports,
    framework,
    items,
    memos,
    privacy,
    relations,
    reports,
    sources,
    visualization,
)
from qualix.web.app import create_app


def _src(p: Project, name: str, text: str, parent_id: str | None = None) -> dict:
    return sources.add_text(p, name, text, parent_id=parent_id)


def _raw(path) -> bytes:
    return path.read_bytes()


# -- P0.5: derived invalidation must not delete unrelated descendants ------

def test_invalidating_derived_items_preserves_unrelated_child_sources(tmp_path):
    p = Project.create(tmp_path / "children.qlx", "Children")
    try:
        a = _src(p, "A", "alpha source")
        mat = items.create(p, type=ItemType.MATRIX, name="Matrix")
        p.execute(
            "INSERT INTO matrices(item_id, matrix_type, config, layout, data, modified_at) "
            "VALUES (?, 'coding', '{}', '{}', '{}', '2026-01-01T00:00:00Z')",
            (mat["id"],))
        b = _src(p, "B", "BETA-CHILD-SECRET", parent_id=mat["id"])
        q = items.create(p, type=ItemType.QUERY_RESULT, name="Q")
        p.execute(
            "INSERT INTO query_results(item_id, query_item_id, result, modified_at) "
            "VALUES (?, NULL, '{}', '2026-01-01T00:00:00Z')", (q["id"],))
        qc = _src(p, "QC", "QC content", parent_id=q["id"])
        model = items.create(p, type=ItemType.MODEL, name="M")
        p.execute(
            "INSERT INTO models(item_id, model, groups, modified_at) "
            "VALUES (?, '{}', '{}', '2026-01-01T00:00:00Z')", (model["id"],))
        mc = _src(p, "MC", "MC content", parent_id=model["id"])
        p.conn.commit()
        consent_a = privacy.create_consent(
            p, participant_code="P01", source_ids=[a["item_id"]])
        privacy.create_consent(
            p, participant_code="P02", source_ids=[b["item_id"], qc["item_id"], mc["item_id"]])
        out = privacy.withdraw_consent(p, consent_a["id"])
        assert out["counts"]["matrices_invalidated"] == 1
        # Direct children of invalidated derived items survive with consent links.
        for child in (b, qc, mc):
            assert sources.get(p, child["item_id"]) is not None, child["name"]
            assert privacy.consent_state(p, child["item_id"])["state"] == "consented"
        assert p.scalar("SELECT COUNT(*) FROM items WHERE id IN (?, ?, ?)",
                        (mat["id"], q["id"], model["id"])) == 0
        # They were re-parented to the derived item's parent (root here).
        assert p.scalar("SELECT parent_id FROM items WHERE id = ?", (b["item_id"],)) is None
        assert p.scalar("SELECT hierarchical_name FROM items WHERE id = ?",
                        (b["item_id"],)) == "B"
        assert sources.get(p, a["item_id"]) is None
        assert "BETA-CHILD-SECRET".encode() in _raw(tmp_path / "children.qlx")
        assert out["purged_source_ids"] == [a["item_id"]]
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


# -- P1.1 / P1.2: consent lifecycle and historical scopes ------------------

def test_full_withdrawal_with_no_sources_deletes_consent(tmp_path):
    path = tmp_path / "empty.qlx"
    p = Project.create(path, "Empty")
    try:
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Alice Secretly",
            contact="alice@example.org", notes="IDENTIFYING-NOTE-55")
        out = privacy.withdraw_consent(p, consent["id"], reason="no data")
        assert out["full_withdrawal"] is True
        assert out["counts"]["sources"] == 0
        assert out["tombstone"]["source_ids"] == []
        assert out["vacuumed"] is True
        with pytest.raises(KeyError):
            privacy.get_consent(p, consent["id"])
        assert p.scalar("SELECT COUNT(*) FROM consent_records") == 0
        raw = _raw(path)
        assert b"Alice Secretly" not in raw
        assert b"alice@example.org" not in raw
        assert b"IDENTIFYING-NOTE-55" not in raw
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_unlink_last_source_then_withdraw_deletes_consent(tmp_path):
    p = Project.create(tmp_path / "unlinked.qlx", "Unlinked")
    try:
        src = _src(p, "S", "text")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Alice",
            source_ids=[src["item_id"]])
        privacy.unlink_source(p, consent["id"], src["item_id"])
        out = privacy.withdraw_consent(p, consent["id"])
        assert out["full_withdrawal"] is True
        assert p.scalar("SELECT COUNT(*) FROM consent_records") == 0
        assert sources.get(p, src["item_id"]) is not None  # unlinked source survives
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_historical_sources_included_in_full_withdrawal_and_other_consents(tmp_path):
    p = Project.create(tmp_path / "hist2.qlx", "Hist 2")
    try:
        a = _src(p, "Live A", "ALPHA-LIVE-SECRET")
        b = _src(p, "Gone B", "BETA-HISTORY-SECRET")
        consent = privacy.create_consent(
            p, participant_code="P01", source_ids=[a["item_id"], b["item_id"]])
        # Simulate legacy deletion of B (history row persists).
        p.execute("DELETE FROM source_fts WHERE item_id = ?", (b["item_id"],))
        p.execute("DELETE FROM items WHERE id = ?", (b["item_id"],))
        p.conn.commit()
        out = privacy.withdraw_consent(p, consent["id"])
        assert out["counts"]["sources"] == 1
        assert out["counts"]["historical_sources_recorded"] == 1
        assert set(out["tombstone"]["source_ids"]) == {a["item_id"], b["item_id"]}
        assert p.scalar("SELECT COUNT(*) FROM consent_records") == 0
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
        for _ in range(30):
            if not audit.undo_last(p)["undone"]:
                break
        for _ in range(30):
            if not audit.redo_last(p)["redone"]:
                break
        assert sources.get(p, a["item_id"]) is None
        assert sources.get(p, b["item_id"]) is None
        raw = _raw(tmp_path / "hist2.qlx")
        assert b"ALPHA-LIVE-SECRET" not in raw
        assert b"BETA-HISTORY-SECRET" not in raw
    finally:
        p.close()


def test_other_consents_on_historical_source_are_reconciled(tmp_path):
    p = Project.create(tmp_path / "hist3.qlx", "Hist 3")
    try:
        a = _src(p, "Gone A", "GAMMA-HISTORY-SECRET")
        c1 = privacy.create_consent(
            p, participant_code="P01", participant_name="Alice",
            source_ids=[a["item_id"]])
        c2 = privacy.create_consent(
            p, participant_code="P02", participant_name="Bob",
            source_ids=[a["item_id"]])
        p.execute("DELETE FROM source_fts WHERE item_id = ?", (a["item_id"],))
        p.execute("DELETE FROM items WHERE id = ?", (a["item_id"],))
        p.conn.commit()
        out = privacy.withdraw_consent(p, c1["id"])
        assert p.scalar("SELECT COUNT(*) FROM consent_records") == 0
        assert p.scalar("SELECT COUNT(*) FROM consent_source_history") == 0
        assert len(privacy.list_tombstones(p)) == 2
        assert out["tombstone"]["source_ids"] == [a["item_id"]]
        assert p.self_check()["ok"] is True
    finally:
        p.close()


# -- P1.3: framework ancestors and report free-text config -----------------

def test_framework_summary_for_ancestor_folder_row_is_cleared(tmp_path):
    p = Project.create(tmp_path / "fwanc.qlx", "FW Ancestor")
    try:
        folder = items.create(p, type=ItemType.FOLDER, name="Private Folder")
        src = _src(p, "Child Source", "child source text", parent_id=folder["id"])
        keep = _src(p, "Keep", "keep text")
        code = coding.create_code(p, "C")
        fw = framework.create(
            p, "FW", row_ids=[folder["id"], keep["item_id"]], column_ids=[code["id"]])
        for row_id, summary in ((folder["id"], "folder summary SECRET-ANCESTOR"),
                                (keep["item_id"], "keep summary")):
            framework.set_summary(p, fw["item_id"], row_id, code["id"],
                                  summary)
        p.conn.commit()
        consent = privacy.create_consent(
            p, participant_code="P01", source_ids=[src["item_id"]])
        out = privacy.withdraw_consent(p, consent["id"])
        view = framework.view(p, fw["item_id"])
        assert view["cells"][f"{folder['id']}|{code['id']}"]["summary"] == ""
        assert view["cells"][f"{keep['item_id']}|{code['id']}"]["summary"] == "keep summary"
        assert out["counts"]["framework_cells_scrubbed"] >= 1
        exported = json.loads(exports.build_export(
            p, "json", config={"blocks": ["frameworks"]}).data)
        assert exported["frameworks"][0].get("error") is None
        assert exported["frameworks"][0]["cells"] == [[""], ["keep summary"]]
        raw = _raw(tmp_path / "fwanc.qlx")
        assert b"SECRET-ANCESTOR" not in raw
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_report_config_free_text_is_stripped_but_redaction_kept(tmp_path):
    p = Project.create(tmp_path / "reptitle.qlx", "Report Title")
    try:
        src = _src(p, "Source", "alpha quote")
        privacy.create_consent(
            p, participant_code="P01", participant_name="Jane Smith",
            purposes=["analysis", "quotation", "sharing"],
            source_ids=[src["item_id"]])
        rep = reports.save_report(
            p, "Saved report", "old content",
            config={
                "title": "Jane Smith interview",
                "blocks": [
                    {"type": "summary", "title": "Jane Smith summary"},
                    {"type": "extracts"},
                ],
                "redaction": "masked",
                "scope_ids": [src["item_id"]],
            })
        rid = rep["item_id"]
        privacy.withdraw_consent(p, privacy.list_consents(p)[0]["id"])
        row = p.query_one("SELECT content, config FROM reports WHERE item_id = ?", (rid,))
        assert row["content"] == ""
        assert json.loads(row["config"]) == {
            "blocks": [{"type": "summary"}, {"type": "extracts"}],
            "redaction": "masked",
            "scope_ids": ["__privacy_invalidated__"],
        }
        res = exports.build_export(p, "json", report_id=rid)
        text = res.data.decode()
        assert "Jane" not in text
        assert json.loads(text)["config"]["redaction"] == "masked"
        assert p.self_check()["ok"] is True
    finally:
        p.close()


# -- P1.4 / P1.5: literal matching and broken audit chains -----------------

def test_short_participant_name_redacts_events_journal_and_ai_notes(tmp_path):
    path = tmp_path / "shortname.qlx"
    p = Project.create(path, "Short Name")
    try:
        target = _src(p, "Target", "target source text")
        keep = _src(p, "Keep", "keep source text")
        coding.create_code(p, "C")
        run = ai.run_fake_suggestions(
            p, keep["item_id"],
            suggestions=[{"code_name": "C", "quote": "keep", "rationale": "about Li"}])
        sug = run["suggestions"][0]
        ai.reject_suggestion(p, sug["id"], note="li VIA interview")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Li",
            source_ids=[target["item_id"]])
        out = privacy.withdraw_consent(p, consent["id"])
        assert out["counts"]["audit_events_redacted"] > 0
        events = "\n".join(json.dumps(json.loads(r["detail"] or "{}"))
                           for r in p.query("SELECT detail FROM event_log"))
        assert "via interview" not in events.lower()
        assert "VIA interview" not in events
        for jr in p.query("SELECT forward, inverse FROM command_journal"):
            blob = (jr["forward"] or "") + (jr["inverse"] or "")
            assert "interview" not in blob.lower()
        live = p.query_one("SELECT rationale, decision_note FROM ai_suggestions WHERE id = ?",
                           (sug["id"],))
        assert live is not None
        assert "interview" not in (live["decision_note"] or "").lower()
        assert live["rationale"] == "[redacted]"
        assert audit.verify_chain(p)["ok"] is True
        raw = _raw(path)
        assert b"VIA interview" not in raw
        assert b"about Li" not in raw
    finally:
        p.close()


def test_broken_audit_chain_is_not_legitimised_and_empty_detail_reseals(tmp_path):
    p = Project.create(tmp_path / "broken.qlx", "Broken")
    try:
        src = _src(p, "Helen Carter", "text")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Helen Carter",
            source_ids=[src["item_id"]])
        # Corrupt an unrelated earlier event without updating its hash.
        conn = p.conn
        conn.execute("DROP TRIGGER event_log_no_update")
        first = conn.execute("SELECT id FROM event_log ORDER BY seq LIMIT 1").fetchone()
        conn.execute("UPDATE event_log SET detail = '{\"tampered\":true}' WHERE id = ?",
                     (first["id"],))
        conn.execute(
            "CREATE TRIGGER event_log_no_update BEFORE UPDATE ON event_log "
            "BEGIN SELECT RAISE(ABORT, 'event_log is append-only'); END")
        conn.commit()
        assert audit.verify_chain(p)["ok"] is False
        out = privacy.withdraw_consent(p, consent["id"])
        assert out["counts"]["audit_events_redacted"] > 0
        assert out["counts"]["audit_chain_valid_after_purge"] == 0
        assert audit.verify_chain(p)["ok"] is False
        # New events can still be appended; chain remains detectably broken.
        privacy.create_consent(p, participant_code="P02")
        assert audit.verify_chain(p)["ok"] is False
    finally:
        p.close()

    p2 = Project.create(tmp_path / "emptydetail.qlx", "Empty Detail")
    try:
        src = _src(p2, "Helen Carter", "text")
        consent = privacy.create_consent(
            p2, participant_code="P01", participant_name="Helen Carter",
            source_ids=[src["item_id"]])
        audit.record_event(p2, "custom.empty", detail="")
        p2.conn.commit()
        assert audit.verify_chain(p2)["ok"] is True
        out = privacy.withdraw_consent(p2, consent["id"])
        assert out["counts"]["audit_events_redacted"] > 0
        assert out["counts"]["audit_chain_valid_after_purge"] == 1
        assert audit.verify_chain(p2)["ok"] is True
    finally:
        p2.close()


# -- P1.6 / P1.7: consented ancestry and masked structured fields ----------

def test_consented_export_hides_ancestors_graph_paths_and_nested_memos(tmp_path):
    p = Project.create(tmp_path / "anc.qlx", "Ancestors")
    try:
        private_parent = _src(p, "Private Parent", "private parent text")
        child = _src(p, "Child", "child consented text", parent_id=private_parent["item_id"])
        other = _src(p, "Other", "other consented text")
        code = coding.create_code(p, "C")
        coding.code_span(p, code["id"], child["item_id"], 0, 5)
        coding.code_span(p, code["id"], other["item_id"], 0, 5)
        rel = relations.create_relationship(p, child["item_id"], other["item_id"],
                                            name="rel")
        nested_memo = memos.create(
            p, "Nested memo", "private parent memo SECRET-NOTE",
            parent_id=private_parent["item_id"])
        relations.link_memo(p, nested_memo["item_id"], child["item_id"])
        allowed_memo = memos.create(p, "Allowed memo", "consented memo text")
        relations.link_memo(p, allowed_memo["item_id"], child["item_id"])
        privacy.create_consent(
            p, participant_code="P01", purposes=["analysis", "quotation", "sharing"],
            source_ids=[child["item_id"], other["item_id"]])
        cfg = {"redaction": "consented",
               "blocks": ["extracts", "code_by_document", "memos",
                          "relationships"]}
        data = json.loads(exports.build_export(p, "json", config=cfg).data)
        assert {e["source_name"] for e in data["extracts"]} == {"Child", "Other"}
        assert all(e["source_path"] == e["source_name"] for e in data["extracts"])
        assert all(col["path"] == col["name"]
                   for col in data["code_by_document"]["columns"])
        assert [m["name"] for m in data["memos"]] == ["Allowed memo"]
        assert all(r["from_item_id"] in {child["item_id"], other["item_id"]}
                   for r in data["relationships"])
        assert "Private Parent" not in json.dumps(data)
        assert "SECRET-NOTE" not in json.dumps(data)
        # GraphML must not reveal the ancestor folder path either.
        graph = exports.build_export(
            p, "graphml",
            config={"redaction": "consented", "blocks": ["relationships"]}).data
        gtext = graph.decode("utf-8")
        assert "Private Parent" not in gtext
        assert "Child" in gtext
    finally:
        p.close()


def test_masked_export_masks_custom_block_titles_ai_model_and_single_char_sources(tmp_path):
    p = Project.create(tmp_path / "maskfields.qlx", "Mask Fields")
    try:
        x = _src(p, "X", "X said hi")
        y = _src(p, "Y", "Y said hello")
        code = coding.create_code(p, "C")
        coding.code_span(p, code["id"], x["item_id"], 0, 1)
        relations.create_relationship(p, x["item_id"], y["item_id"], name="XY")
        fw = framework.create(p, "FW", row_ids=[x["item_id"], y["item_id"]],
                              column_ids=[code["id"]])
        privacy.create_consent(
            p, participant_code="P01", participant_name="Jane Smith",
            purposes=["analysis", "quotation", "sharing"])
        run = ai.run_fake_suggestions(
            p, x["item_id"], model="jane@example.org",
            suggestions=[{"code_name": "C", "quote": "X", "rationale": "because"}])
        assert run["run"]["model"] == "jane@example.org"
        cfg = {
            "redaction": "masked",
            "blocks": [
                {"type": "summary", "title": "Jane Smith summary"},
                "extracts", "relationships", "frameworks", "ai_statement",
            ],
        }
        data = json.loads(exports.build_export(p, "json", config=cfg).data)
        # Block type preserved, custom title masked.
        block_specs = data["config"]["blocks"]
        assert block_specs[0]["type"] == "summary"
        assert "Jane" not in json.dumps(block_specs[0])
        assert data["blocks"][0] == "summary"
        # Human-readable model string masked; provider/model structure intact.
        ai_stmt = data.get("ai_statement") or {}
        assert "jane@example.org" not in json.dumps(ai_stmt)
        assert "[email]" in json.dumps(ai_stmt)
        pseudo = {r["source_id"]: r["pseudonym"] for r in privacy.pseudonym_map(p)}
        rel_rows = data["relationships"]
        assert rel_rows
        assert rel_rows[0]["from_name"] == pseudo[x["item_id"]]
        assert rel_rows[0]["to_name"] == pseudo[y["item_id"]]
        assert rel_rows[0]["from_item_id"] == x["item_id"]
        fw_data = data["frameworks"][0]
        assert fw_data["row_labels"] == [pseudo[x["item_id"]], pseudo[y["item_id"]]]
        # GraphML node labels/paths and edge ids are structural-safe.
        graph = exports.build_export(
            p, "graphml", config={"redaction": "masked", "blocks": ["relationships"]}).data
        gtext = graph.decode("utf-8")
        assert pseudo[x["item_id"]] in gtext
        assert x["item_id"] in gtext
        assert ">X<" not in gtext
        assert "[phone]" not in gtext
        # Enum-like source_type stays "source" even for a source named "source".
        enum_src = _src(p, "source", "enum source text")
        coding.code_span(p, code["id"], enum_src["item_id"], 0, 4)
        enum_data = json.loads(exports.build_export(
            p, "json", config={"redaction": "masked", "blocks": ["extracts"]}).data)
        row = next(e for e in enum_data["extracts"]
                   if e["reference_id"] and e["source_name"] == privacy.pseudonym_map(p)[-1]["pseudonym"]
                   or e["source_name"] == "S01" or e["source_name"] == "S02"
                   or e["source_name"] == "S03")
        assert row["source_type"] == "source"
    finally:
        p.close()


# -- P1.8: strict creation validation ---------------------------------------

def test_creation_rejects_falsey_and_noncanonical_expiry_and_api_null_sources(tmp_path):
    path = tmp_path / "create.qlx"
    p = Project.create(path, "Create")
    src = _src(p, "Doc", "hello")
    p.close()
    p = Project.open(path)
    try:
        for bad in (False, "", 0, [], {}, True, 123):
            with pytest.raises(ValueError):
                privacy.create_consent(p, participant_code="P01", expires_at=bad)
        ok = privacy.create_consent(
            p, participant_code="P02", expires_at="2099-12-31T23:59:59Z")
        assert ok["expires_at"] == "2099-12-31T23:59:59Z"
        assert ok["active"] is True
    finally:
        p.close()
    client = TestClient(create_app(path))
    for bad in (
        {"participant_code": "P03", "expires_at": False},
        {"participant_code": "P03", "expires_at": ""},
        {"participant_code": "P03", "source_ids": None},
        {"participant_code": "P03", "source_ids": "nope"},
    ):
        assert client.post("/api/v1/privacy/consents", json=bad).status_code == 400, bad
    res = client.post("/api/v1/privacy/consents", json={
        "participant_code": "P03", "expires_at": None,
        "source_ids": [src["item_id"]]})
    assert res.status_code == 200, res.text


# -- P1.9: restore guard fails closed and re-checks under lock -------------

def test_restore_guard_fails_closed_on_unreadable_target_and_rechecks(tmp_path, monkeypatch):
    path = tmp_path / "proj.qlx"
    p = Project.create(path, "Proj")
    src = _src(p, "S", "text")
    privacy.create_consent(p, participant_code="P01", source_ids=[src["item_id"]])
    backup = tmp_path / "backup.qlx"
    p.backup(backup)
    p.close()
    corrupt = tmp_path / "corrupt.qlx"
    corrupt.write_bytes(b"this is not a sqlite database")
    with pytest.raises(PermissionError, match="cannot verify withdrawal tombstones"):
        restore_backup(backup, corrupt, overwrite=True)
    restore_backup(backup, corrupt, overwrite=True, allow_privacy_rollback=True)
    q = Project.open(corrupt)
    try:
        assert q.self_check()["ok"] is True
    finally:
        q.close()

    calls = {"n": 0}
    original = db._guard_privacy_rollback

    def counting_guard(target, backup_conn, allow):
        calls["n"] += 1
        return original(target, backup_conn, allow)

    monkeypatch.setattr(db, "_guard_privacy_rollback", counting_guard)
    target = tmp_path / "target.qlx"
    restore_backup(backup, target)
    calls["n"] = 0
    restore_backup(backup, target, overwrite=True)
    # initial pre-lock check + under-lock recheck before replacement
    assert calls["n"] == 2


# -- P2 batch ---------------------------------------------------------------

def test_masked_extracts_distinguish_duplicate_source_names(tmp_path):
    p = Project.create(tmp_path / "dup.qlx", "Dup")
    try:
        s1 = _src(p, "Interview", "first interview text")
        s2 = _src(p, "Interview", "second interview text")
        code = coding.create_code(p, "C")
        r1 = coding.code_span(p, code["id"], s1["item_id"], 0, 5)
        r2 = coding.code_span(p, code["id"], s2["item_id"], 0, 6)
        privacy.create_consent(p, participant_code="P01", participant_name="Alice",
                               source_ids=[s1["item_id"]])
        privacy.create_consent(p, participant_code="P02", participant_name="Bob",
                               source_ids=[s2["item_id"]])
        data = json.loads(exports.build_export(
            p, "json", config={"redaction": "masked", "blocks": ["extracts"]}).data)
        by_ref = {e["reference_id"]: e for e in data["extracts"]}
        assert by_ref[r1["id"]]["source_name"] == "P01"
        assert by_ref[r2["id"]]["source_name"] == "P02"
        assert "Interview" not in json.dumps(data)
    finally:
        p.close()


def test_consented_summary_counts_ignore_hidden_annotations_and_derived(tmp_path):
    p = Project.create(tmp_path / "counts.qlx", "Counts")
    try:
        a = _src(p, "Allowed", "allowed text")
        b = _src(p, "Hidden", "hidden text")
        annotations.create(p, a["item_id"], "allowed annotation")
        annotations.create(p, b["item_id"], "hidden annotation")
        framework.create(p, "FW")
        mat = items.create(p, type=ItemType.MATRIX, name="M")
        p.execute(
            "INSERT INTO matrices(item_id, matrix_type, config, layout, data, modified_at) "
            "VALUES (?, 'coding', '{}', '{}', '{}', '2026-01-01T00:00:00Z')",
            (mat["id"],))
        privacy.create_consent(
            p, participant_code="P01", purposes=["analysis", "sharing"],
            source_ids=[a["item_id"]])
        data = json.loads(exports.build_export(p, "json", config={
            "redaction": "consented", "blocks": ["summary"],
            "include_project_level": True}).data)
        counts = data["summary"]["counts"]
        assert counts["sources"] == 1
        assert counts["annotations"] == 1
        assert counts["matrices"] == 0
        assert counts["framework_matrices"] == 0
        assert counts["cases"] == 0
        assert counts["memos"] == 0
        assert counts["relationships"] == 0
    finally:
        p.close()


def test_privacy_schema_validation_rejects_partial_index_noop_trigger_and_nulls(tmp_path):
    p = Project.create(tmp_path / "struct.qlx", "Struct")
    try:
        src = _src(p, "S", "text")
        consent = privacy.create_consent(
            p, participant_code="P01", source_ids=[src["item_id"]])
        # Noncanonical source_consents timestamp.
        p.execute("UPDATE source_consents SET created_at = '2026-2-01T00:00:00Z'")
        chk = p.self_check()
        assert chk["ok"] is False
        assert any(e["code"] == "invalid_source_consent_timestamp"
                   for e in chk["privacy_consistency_errors"])
        p.execute("UPDATE source_consents SET created_at = '2026-01-01T00:00:00Z'")
        # Partial unique index with the right name.
        p.execute("DROP INDEX idx_consent_participant")
        p.execute(
            "CREATE UNIQUE INDEX idx_consent_participant "
            "ON consent_records(participant_code) WHERE 1 = 0")
        chk = p.self_check()
        assert chk["ok"] is False
        assert any("idx_consent_participant" in e.get("detail", "")
                   for e in chk["privacy_consistency_errors"])
        p.execute("DROP INDEX idx_consent_participant")
        p.execute(
            "CREATE UNIQUE INDEX idx_consent_participant "
            "ON consent_records(participant_code)")
        assert p.self_check()["ok"] is True
        # Ineffective same-name tombstone trigger.
        out = privacy.withdraw_consent(p, consent["id"])
        tomb_id = out["tombstone_id"]
        p.execute("DROP TRIGGER consent_tombstones_no_delete")
        p.execute(
            "CREATE TRIGGER consent_tombstones_no_delete BEFORE DELETE "
            "ON consent_tombstones BEGIN SELECT 1; END")
        chk = p.self_check()
        assert chk["ok"] is False
        assert any("consent_tombstones_no_delete" in e.get("detail", "")
                   for e in chk["privacy_consistency_errors"])
        # NULL tombstone id must be rejected by the immutable trigger.
        p.execute("DROP TRIGGER consent_tombstones_no_delete")
        p.execute(
            "CREATE TRIGGER consent_tombstones_no_delete BEFORE DELETE "
            "ON consent_tombstones BEGIN SELECT RAISE(ABORT, 'consent_tombstones is append-only'); END")
        p.conn.commit()
        with pytest.raises(sqlite3.DatabaseError):
            p.execute("UPDATE consent_tombstones SET id = NULL WHERE id = ?",
                      (tomb_id,))
        p.conn.rollback()
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_failed_commit_clears_after_commit_callbacks(tmp_path):
    p = Project.create(tmp_path / "commit.qlx", "Commit")
    calls: list[str] = []
    try:
        with pytest.raises(sqlite3.IntegrityError):
            with p.transaction():
                p.execute("PRAGMA defer_foreign_keys = ON")
                p.execute(
                    "INSERT INTO source_consents(consent_id, source_id, created_at) "
                    "VALUES ('missing-consent', 'missing-source', '2026-01-01T00:00:00Z')")
                p.after_commit(lambda _p: calls.append("stale"))
        assert not p.conn.in_transaction
        # A later unrelated commit must not run callbacks from the failed tx.
        with p.transaction():
            p.execute("UPDATE meta SET value = value WHERE key = 'app_version'")
        assert calls == []
        # A normal commit still runs its own callback.
        with p.transaction():
            p.after_commit(lambda _p: calls.append("fresh"))
        assert calls == ["fresh"]
    finally:
        p.close()


def test_tombstone_counts_include_journal_and_audit_totals(tmp_path):
    p = Project.create(tmp_path / "counts2.qlx", "Counts 2")
    try:
        src = _src(p, "Helen Carter", "text quote SECRET-COUNT-9")
        code = coding.create_code(p, "C")
        coding.code_span(p, code["id"], src["item_id"], 0, 4)
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Helen Carter",
            source_ids=[src["item_id"]])
        out = privacy.withdraw_consent(p, consent["id"])
        counts = out["counts"]
        assert counts["command_journal_purged"] >= 1
        assert counts["audit_events_redacted"] >= 1
        assert counts["fts_rebuilt"] == 1
        assert counts["audit_chain_valid_after_purge"] == 1
        tomb = out["tombstone"]
        assert tomb["removed_counts"]["command_journal_purged"] == counts["command_journal_purged"]
        assert tomb["removed_counts"]["audit_events_redacted"] == counts["audit_events_redacted"]
        assert tomb["removed_counts"]["fts_rebuilt"] == 1
        assert p.self_check()["ok"] is True
    finally:
        p.close()
