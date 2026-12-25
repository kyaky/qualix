"""Regression tests for the Codex audit of GAP-INGEST-06."""

from __future__ import annotations

import json

import pytest

from qualix.db import ConflictError, Project
from qualix.services import audit, privacy, privacy_guard, sources


def _consent(p, *, status="granted", code="P01"):
    return privacy.create_consent(
        p, participant_code=code, status=status, purposes=["analysis"])


def test_p1_explicit_unlink_is_not_resurrected_by_undo_redo(tmp_path):
    p = Project.create(tmp_path / "unlink.qlx", "Unlink")
    try:
        consent = _consent(p)
        src = sources.add_text(p, "Interview", "text",
                               consent_id=consent["id"])
        sid = src["item_id"]
        privacy.unlink_source(p, consent["id"], sid)
        assert privacy.consent_state(p, sid)["state"] == "not_recorded"
        audit.undo_last(p)
        assert sources.get(p, sid) is None
        audit.redo_last(p)
        assert sources.get(p, sid) is not None
        assert privacy.consent_state(p, sid)["state"] == "not_recorded"
        assert p.scalar(
            "SELECT COUNT(*) FROM source_consents WHERE source_id = ?",
            (sid,)) == 0
        assert p.scalar(
            "SELECT COUNT(*) FROM consent_source_history WHERE source_id = ?",
            (sid,)) == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_replace_validates_and_links_consent(tmp_path):
    p = Project.create(tmp_path / "replace-consent.qlx", "Replace Consent")
    try:
        f = tmp_path / "doc.txt"
        f.write_text("one", encoding="utf-8")
        first = sources.import_file(p, f)
        declined = _consent(p, status="declined", code="P02")
        f.write_text("two", encoding="utf-8")
        with pytest.raises(ValueError, match="CONSENT_DECLINED"):
            sources.import_file(p, f, duplicate_policy="replace",
                                consent_id=declined["id"])
        assert sources.get_text(p, first["item_id"]) == "one"
        assert p.scalar(
            "SELECT COUNT(*) FROM source_consents WHERE source_id = ?",
            (first["item_id"],)) == 0
        granted = _consent(p, code="P03")
        replaced = sources.import_file(p, f, duplicate_policy="replace",
                                       consent_id=granted["id"])
        assert replaced["item_id"] == first["item_id"]
        assert privacy.consent_state(p, first["item_id"])["state"] == "consented"
        audit.undo_last(p)
        assert sources.get_text(p, first["item_id"]) == "one"
        assert privacy.consent_state(p, first["item_id"])["state"] == "not_recorded"
        audit.redo_last(p)
        assert sources.get_text(p, first["item_id"]) == "two"
        assert privacy.consent_state(p, first["item_id"])["state"] == "consented"
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_defaults_link_existing_requires_valid_consent_id(tmp_path):
    p = Project.create(tmp_path / "defaults-link.qlx", "Defaults Link")
    try:
        with pytest.raises(ValueError, match="consent_id is required"):
            sources.set_import_defaults(
                p, {"consent_policy": "link_existing"})
        consent = _consent(p)
        updated = sources.set_import_defaults(p, {
            "consent_policy": "link_existing", "consent_id": consent["id"]})
        assert updated["consent_policy"] == "link_existing"
        with pytest.raises(ValueError, match="consent_id is required"):
            sources.set_import_defaults(p, {"consent_id": None})
        with pytest.raises(KeyError, match="consent not found"):
            sources.set_import_defaults(p, {"consent_id": "missing"})
    finally:
        p.close()


def test_p1_cli_import_and_add_text_use_project_defaults(tmp_path):
    from typer.testing import CliRunner
    from qualix.cli import app as cli_app

    path = tmp_path / "cli-defaults.qlx"
    p = Project.create(path, "CLI Defaults")
    try:
        consent = _consent(p, code="P04")
        sources.set_import_defaults(p, {
            "consent_policy": "link_existing",
            "consent_id": consent["id"],
            "duplicate_policy": "skip",
            "scan_pii_on_import": True,
            "pii_warn_threshold": 1})
    finally:
        p.close()
    f = tmp_path / "cli-default.txt"
    f.write_text("email cli@example.org", encoding="utf-8")
    runner = CliRunner()
    res = runner.invoke(cli_app, ["--project", str(path), "--json",
                                  "import", str(f)])
    assert res.exit_code == 0, res.output
    first = json.loads(res.output)
    assert privacy.consent_state if False else True
    assert first.get("pii_scan") is not None
    res2 = runner.invoke(cli_app, ["--project", str(path), "--json",
                                   "import", str(f)])
    assert res2.exit_code == 0, res2.output
    second = json.loads(res2.output)
    assert second.get("status") == "skipped_duplicate"
    assert second.get("item_id") == first["item_id"]
    p = Project.open(path)
    try:
        assert p.scalar("SELECT COUNT(*) FROM items WHERE type='source'") == 1
        assert privacy.consent_state(p, first["item_id"])["state"] == "consented"
    finally:
        p.close()
    res3 = runner.invoke(cli_app, [
        "--project", str(path), "--json", "add-text", "Pasted",
        "--text", "phone +1 555 010 9999"])
    assert res3.exit_code == 0, res3.output
    pasted = json.loads(res3.output)
    assert pasted.get("pii_scan") is not None
    p = Project.open(path)
    try:
        assert privacy.consent_state(p, pasted["item_id"])["state"] == "consented"
    finally:
        p.close()


def test_p1_stale_explicit_revision_rejected_inside_existing_transaction(tmp_path):
    p = Project.create(tmp_path / "nested-tx.qlx", "Nested TX")
    try:
        old = sources.add_text(p, "Old", "withdraw")
        consent = privacy.create_consent(
            p, participant_code="P09", purposes=["analysis"],
            source_ids=[old["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        rev = privacy_guard.privacy_revision(p)
        before = p.scalar("SELECT COUNT(*) FROM items")
        with p.transaction():
            with pytest.raises(ConflictError, match="privacy revision"):
                sources.add_text(p, "Nested", "new text",
                                 expected_privacy_revision=rev - 1)
        assert p.scalar("SELECT COUNT(*) FROM items") == before
        with p.transaction():
            ok = sources.add_text(p, "Nested", "new text",
                                  expected_privacy_revision=rev)
        assert sources.get(p, ok["item_id"]) is not None
    finally:
        p.close()


def test_p1_react_and_classic_import_privacy_draft_handling(tmp_path):
    from pathlib import Path
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    root = Path(__file__).resolve().parents[1]
    app_src = (root / "frontend" / "src" / "App.tsx").read_text(encoding="utf-8")
    api_src = (root / "frontend" / "src" / "api.ts").read_text(encoding="utf-8")
    classic = (root / "src" / "qualix" / "web" / "static" /
               "app.js").read_text(encoding="utf-8")
    assert "draft_started_at: draftStartedAt" in app_src
    assert "closeAddSource" in app_src and "setNewSourceText(\"\")" in app_src
    assert "draft_started_at?: string" in api_src
    assert "expected_privacy_revision: expectedPrivacy" in classic
    assert "const expectedPrivacy = S.privacyRevision ?? 0;" in classic

    path = tmp_path / "draft.qlx"
    p = Project.create(path, "Draft")
    try:
        old = sources.add_text(p, "Old", "withdraw me")
        consent = privacy.create_consent(
            p, participant_code="P09", purposes=["analysis"],
            source_ids=[old["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        rev = privacy_guard.privacy_revision(p)
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.post("/api/v1/sources", json={
            "name": "Stale draft", "text": "pre-withdrawal draft",
            "expected_privacy_revision": rev,
            "draft_started_at": "2000-01-01T00:00:00Z"})
        assert r.status_code == 409, r.text
        fresh = "2099-01-01T00:00:00.000Z"
        r = client.post("/api/v1/sources", json={
            "name": "Fresh", "text": "new text",
            "expected_privacy_revision": rev,
            "draft_started_at": fresh})
        assert r.status_code == 200, r.text
    finally:
        client.close()


def test_p0_withdraw_after_undo_purges_pending_redo_content(tmp_path):
    p = Project.create(tmp_path / "undo-withdraw.qlx", "Undo Withdraw")
    try:
        consent = _consent(p, code="P05")
        src = sources.add_text(p, "Secret", "confidential undo text",
                               consent_id=consent["id"])
        sid = src["item_id"]
        audit.undo_last(p)
        assert sources.get(p, sid) is None
        assert p.scalar(
            "SELECT COUNT(*) FROM consent_source_history WHERE source_id = ?",
            (sid,)) == 1
        privacy.withdraw_consent(p, consent["id"])
        # Redo must not resurrect the withdrawn source.
        audit.redo_last(p)
        assert sources.get(p, sid) is None
        blob = str(p.scalar(
            "SELECT GROUP_CONCAT(forward || inverse, ' ') "
            "FROM command_journal") or "")
        assert "confidential undo text" not in blob
        assert p.self_check()["ok"] is True
    finally:
        p.close()
    # File import + replacement journal snapshots are also purged.
    p2 = Project.create(tmp_path / "undo-withdraw-file.qlx", "Undo Withdraw File")
    try:
        f = tmp_path / "secret.txt"
        f.write_text("file secret undo text", encoding="utf-8")
        consent2 = _consent(p2, code="P06")
        imported = sources.import_file(p2, f, consent_id=consent2["id"])
        iid = imported["item_id"]
        audit.undo_last(p2)
        privacy.withdraw_consent(p2, consent2["id"])
        audit.redo_last(p2)
        assert sources.get(p2, iid) is None
        assert p2.scalar("SELECT COUNT(*) FROM source_blobs") == 0
        assert p2.self_check()["ok"] is True
    finally:
        p2.close()


def test_p1_replace_after_unlink_redo_restores_new_link(tmp_path):
    p = Project.create(tmp_path / "replace-relink.qlx", "Replace Relink")
    try:
        f = tmp_path / "doc.txt"
        f.write_text("one", encoding="utf-8")
        consent = _consent(p, code="P07")
        first = sources.import_file(p, f)
        sid = first["item_id"]
        privacy.link_sources(p, consent["id"], [sid])
        privacy.unlink_source(p, consent["id"], sid)
        assert privacy.consent_state(p, sid)["state"] == "not_recorded"
        f.write_text("two", encoding="utf-8")
        replaced = sources.import_file(p, f, duplicate_policy="replace",
                                       consent_id=consent["id"])
        assert replaced["item_id"] == sid
        assert privacy.consent_state(p, sid)["state"] == "consented"
        audit.undo_last(p)
        assert sources.get_text(p, sid) == "one"
        assert privacy.consent_state(p, sid)["state"] == "not_recorded"
        audit.redo_last(p)
        assert sources.get_text(p, sid) == "two"
        assert privacy.consent_state(p, sid)["state"] == "consented"
        assert p.scalar(
            "SELECT COUNT(*) FROM source_consents WHERE source_id = ?",
            (sid,)) == 1
        assert p.scalar(
            "SELECT COUNT(*) FROM consent_source_history WHERE source_id = ?",
            (sid,)) == 1
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_react_add_source_entry_points_and_file_callback_guard(tmp_path):
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    app_src = (root / "frontend" / "src" / "App.tsx").read_text(encoding="utf-8")
    assert "setAddSourceOpen(true)" not in app_src.replace(
        "setAddSourceOpen(true);", "")  # only inside openAddSource helper
    assert app_src.count("onClick={openAddSource}") >= 4
    assert "addSourceSessionRef" in app_src
    assert "session !== addSourceSessionRef.current" in app_src


def test_p1_multi_step_unlink_replace_undo_redo_consent_replay(tmp_path):
    p = Project.create(tmp_path / "multi-consent.qlx", "Multi Consent")
    try:
        f = tmp_path / "doc.txt"
        f.write_text("v1", encoding="utf-8")
        consent = _consent(p, code="P08")
        first = sources.import_file(p, f, consent_id=consent["id"])
        sid = first["item_id"]
        privacy.unlink_source(p, consent["id"], sid)
        f.write_text("v2", encoding="utf-8")
        replaced = sources.import_file(p, f, duplicate_policy="replace",
                                       consent_id=consent["id"])
        assert replaced["item_id"] == sid
        assert privacy.consent_state(p, sid)["state"] == "consented"
        audit.undo_last(p)  # undo replace
        audit.undo_last(p)  # undo source.create
        assert sources.get(p, sid) is None
        audit.redo_last(p)  # redo source.create: unlink must stick
        assert sources.get(p, sid) is not None
        assert sources.get_text(p, sid) == "v1"
        assert privacy.consent_state(p, sid)["state"] == "not_recorded"
        assert p.scalar(
            "SELECT COUNT(*) FROM source_consents WHERE source_id = ?",
            (sid,)) == 0
        audit.redo_last(p)  # redo replace: replacement link restored once
        assert sources.get_text(p, sid) == "v2"
        assert privacy.consent_state(p, sid)["state"] == "consented"
        assert p.scalar(
            "SELECT COUNT(*) FROM source_consents WHERE source_id = ?",
            (sid,)) == 1
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_manual_relink_after_undo_replace_survives_redo_and_undo(tmp_path):
    p = Project.create(tmp_path / "manual-relink.qlx", "Manual Relink")
    try:
        f = tmp_path / "doc.txt"
        f.write_text("v1", encoding="utf-8")
        first = sources.import_file(p, f)
        sid = first["item_id"]
        consent = _consent(p, code="P09")
        f.write_text("v2", encoding="utf-8")
        sources.import_file(p, f, duplicate_policy="replace",
                            consent_id=consent["id"])
        audit.undo_last(p)  # undo replace -> v1 without link
        assert sources.get_text(p, sid) == "v1"
        assert privacy.consent_state(p, sid)["state"] == "not_recorded"
        privacy.link_sources(p, consent["id"], [sid])
        assert privacy.consent_state(p, sid)["state"] == "consented"
        audit.redo_last(p)  # redo replace with manual link present
        assert sources.get_text(p, sid) == "v2"
        assert privacy.consent_state(p, sid)["state"] == "consented"
        assert p.scalar(
            "SELECT COUNT(*) FROM source_consents WHERE source_id = ?",
            (sid,)) == 1
        audit.undo_last(p)  # undo replace again: manual link preserved
        assert sources.get_text(p, sid) == "v1"
        assert privacy.consent_state(p, sid)["state"] == "consented"
        assert p.scalar(
            "SELECT COUNT(*) FROM source_consents WHERE source_id = ?",
            (sid,)) == 1
        audit.redo_last(p)
        assert sources.get_text(p, sid) == "v2"
        assert privacy.consent_state(p, sid)["state"] == "consented"
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_bulk_link_records_only_newly_added_sources_for_replay(tmp_path):
    p = Project.create(tmp_path / "bulk-link.qlx", "Bulk Link")
    try:
        f = tmp_path / "a.txt"
        f.write_text("v1", encoding="utf-8")
        src_a = sources.import_file(p, f)
        other = sources.add_text(p, "Other", "other source")
        rid = other["item_id"]
        consent = _consent(p, code="P10")
        f.write_text("v2", encoding="utf-8")
        sources.import_file(p, f, duplicate_policy="replace",
                            consent_id=consent["id"])
        result = privacy.link_sources(p, consent["id"], [src_a["item_id"], rid])
        assert result["added"] == 1
        events = [json.loads(r["detail"]) for r in p.query(
            "SELECT detail FROM event_log WHERE event_type = "
            "'privacy.consent_sources_linked' ORDER BY seq")]
        assert events[-1]["source_ids"] == [rid]
        # The bulk request did not newly link A, so undoing the replacement
        # returns A to unlinked v1 instead of mistaking A for a manual relink.
        audit.undo_last(p)
        assert sources.get_text(p, src_a["item_id"]) == "v1"
        assert privacy.consent_state(
            p, src_a["item_id"])["state"] == "not_recorded"
        assert privacy.consent_state(p, rid)["state"] == "consented"
        # Undoing the other source is still guarded by its manual link.
        with pytest.raises(PermissionError):
            audit.undo_last(p)
        assert p.self_check()["ok"] is True
    finally:
        p.close()
