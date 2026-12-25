"""GAP-INGEST-06: import consent linking, privacy revision gate and defaults."""

from __future__ import annotations

import json

import pytest

from qualix.db import ConflictError, Project
from qualix.services import audit, privacy, privacy_guard, sources


def _consent(p, *, status="granted", code="P01"):
    return privacy.create_consent(
        p, participant_code=code, status=status, purposes=["analysis"])


def test_import_defaults_roundtrip_validation_and_project_api(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    path = tmp_path / "defaults.qlx"
    p = Project.create(path, "Defaults")
    try:
        defaults = sources.get_import_defaults(p)
        assert defaults["consent_policy"] == "unlinked"
        assert defaults["duplicate_policy"] == "rename"
        assert defaults["scan_pii_on_import"] is False
        updated = sources.set_import_defaults(p, {
            "scan_pii_on_import": True, "pii_warn_threshold": 3,
            "duplicate_policy": "skip", "create_case_per_source": True})
        assert updated["scan_pii_on_import"] is True
        assert updated["pii_warn_threshold"] == 3
        assert updated["duplicate_policy"] == "skip"
        assert p.settings()["import_defaults"]["pii_warn_threshold"] == 3
        for bad in (
                {"consent_policy": "nope"},
                {"consent_policy": "create_pending"},
                {"duplicate_policy": "nope"},
                {"scan_pii_on_import": "yes"},
                {"pii_warn_threshold": 0},
                {"pii_warn_threshold": True},
                {"unknown": 1}):
            with pytest.raises(ValueError):
                sources.set_import_defaults(p, bad)
        declined = _consent(p, status="declined", code="P02")
        with pytest.raises(ValueError, match="CONSENT_DECLINED"):
            sources.set_import_defaults(p, {
                "consent_policy": "link_existing", "consent_id": declined["id"]})
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.get("/api/v1/imports/defaults")
        assert r.status_code == 200
        assert r.json()["import_defaults"]["scan_pii_on_import"] is True
        r = client.patch("/api/v1/imports/defaults",
                         json={"scan_pii_on_import": False,
                               "consent_policy": "unlinked"})
        assert r.status_code == 200
        assert r.json()["import_defaults"]["scan_pii_on_import"] is False
        r = client.get("/api/v1/project")
        assert r.json()["import_defaults"]["consent_policy"] == "unlinked"
        r = client.patch("/api/v1/imports/defaults",
                         json={"pii_warn_threshold": 0})
        assert r.status_code == 400, r.text
    finally:
        client.close()


def test_import_links_consent_and_undo_redo_roundtrip(tmp_path):
    p = Project.create(tmp_path / "link.qlx", "Link")
    try:
        consent = _consent(p)
        before_rev = privacy_guard.privacy_revision(p)
        src = sources.add_text(p, "Interview", "secret transcript",
                               consent_id=consent["id"])
        sid = src["item_id"]
        assert p.scalar(
            "SELECT COUNT(*) FROM source_consents WHERE consent_id = ? "
            "AND source_id = ?", (consent["id"], sid)) == 1
        assert p.scalar(
            "SELECT COUNT(*) FROM consent_source_history WHERE consent_id = ? "
            "AND source_id = ?", (consent["id"], sid)) == 1
        assert privacy.consent_state(p, sid)["state"] == "consented"
        assert privacy_guard.privacy_revision(p) == before_rev
        audit.undo_last(p)
        assert sources.get(p, sid) is None
        assert p.scalar(
            "SELECT COUNT(*) FROM source_consents WHERE source_id = ?", (sid,)) == 0
        # History survives undo (like source deletion history) so withdrawal
        # can still discover the undone source snapshot.
        assert p.scalar(
            "SELECT COUNT(*) FROM consent_source_history WHERE source_id = ?",
            (sid,)) == 1
        audit.redo_last(p)
        assert sources.get(p, sid) is not None
        assert p.scalar(
            "SELECT COUNT(*) FROM source_consents WHERE consent_id = ? "
            "AND source_id = ?", (consent["id"], sid)) == 1
        assert p.scalar(
            "SELECT COUNT(*) FROM consent_source_history WHERE consent_id = ? "
            "AND source_id = ?", (consent["id"], sid)) == 1
        assert p.self_check()["ok"] is True
        # File import has the same journaled consent link behavior.
        f = tmp_path / "note.txt"
        f.write_text("file text", encoding="utf-8")
        imported = sources.import_file(p, f, consent_id=consent["id"])
        iid = imported["item_id"]
        assert privacy.consent_state(p, iid)["state"] == "consented"
        audit.undo_last(p)
        assert sources.get(p, iid) is None
        assert p.scalar(
            "SELECT COUNT(*) FROM source_consents WHERE source_id = ?", (iid,)) == 0
        audit.redo_last(p)
        assert privacy.consent_state(p, iid)["state"] == "consented"
        assert sources.get_content(p, iid) == b"file text"
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_import_rejects_declined_consent_and_stale_privacy_revision(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    path = tmp_path / "gate.qlx"
    p = Project.create(path, "Gate")
    try:
        declined = _consent(p, status="declined")
        before = p.scalar("SELECT COUNT(*) FROM items")
        with pytest.raises(ValueError, match="CONSENT_DECLINED"):
            sources.add_text(p, "Blocked", "text", consent_id=declined["id"])
        assert p.scalar("SELECT COUNT(*) FROM items") == before
        # Withdrawal bumps privacy_revision.
        old = sources.add_text(p, "Old", "withdraw me")
        consent = privacy.create_consent(
            p, participant_code="P09", purposes=["analysis"],
            source_ids=[old["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        rev = privacy_guard.privacy_revision(p)
        assert rev >= 1
        with pytest.raises(ConflictError, match="privacy revision"):
            sources.add_text(p, "After", "new text")
        with pytest.raises(ConflictError, match="privacy revision"):
            sources.add_text(p, "After2", "new text",
                             expected_privacy_revision=rev - 1)
        ok = sources.add_text(p, "After3", "new text",
                              expected_privacy_revision=rev)
        assert sources.get(p, ok["item_id"]) is not None
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        # API stale check and declined consent mapping.
        p2 = Project.open(path)
        try:
            rev = privacy_guard.privacy_revision(p2)
            declined = _consent(p2, status="declined", code="P10")
        finally:
            p2.close()
        r = client.post("/api/v1/sources", json={
            "name": "Stale", "text": "x", "expected_privacy_revision": 0})
        assert r.status_code == 409, r.text
        r = client.post("/api/v1/sources", json={
            "name": "Good", "text": "x", "expected_privacy_revision": rev})
        assert r.status_code == 200, r.text
        r = client.post("/api/v1/sources", json={
            "name": "Declined", "text": "x",
            "consent_id": declined["id"],
            "expected_privacy_revision": rev})
        assert r.status_code == 400, r.text
        assert "CONSENT_DECLINED" in r.text
    finally:
        client.close()


def test_import_links_consent_via_multipart_and_settings_defaults(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    path = tmp_path / "multipart.qlx"
    p = Project.create(path, "Multipart")
    try:
        consent = _consent(p, code="P03")
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.post(
            "/api/v1/sources",
            files={"file": ("interview.txt", "hello email a@b.org", "text/plain")},
            data={"consent_id": consent["id"],
                  "expected_privacy_revision": "0",
                  "scan_pii": "true"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["source"]["name"] == "interview.txt"
        assert body["source"]["metadata"]["source_file"] == "interview.txt"
        assert body["consent_state"] == "consented"
        assert body["pii_scan"]["warns"] is True
        assert body["pii_scan"]["counts"]["email"] >= 1
        sid = body["source"]["item_id"]
        p2 = Project.open(path)
        try:
            assert privacy.consent_state(p2, sid)["state"] == "consented"
            assert sources.get_content(p2, sid) == b"hello email a@b.org"
            # PII findings are not persisted in audit details.
            details = "\n".join(r["detail"] or "" for r in p2.query(
                "SELECT detail FROM event_log"))
            assert "a@b.org" not in details
        finally:
            p2.close()
        # Default link_existing applies without explicit consent_id.
        p3 = Project.open(path)
        try:
            sources.set_import_defaults(p3, {
                "consent_policy": "link_existing",
                "consent_id": consent["id"],
                "scan_pii_on_import": False})
            rev = privacy_guard.privacy_revision(p3)
        finally:
            p3.close()
        r = client.post("/api/v1/sources", json={
            "name": "DefaultLinked", "text": "plain text",
            "expected_privacy_revision": rev})
        assert r.status_code == 200, r.text
        body2 = r.json()
        assert body2["consent_state"] == "consented"
        assert "pii_scan" not in body2
        # Skip duplicates does not create a second item or link.
        dupe_file = tmp_path / "dupe.txt"
        dupe_file.write_text("dupe", encoding="utf-8")
        p4 = Project.open(path)
        try:
            first = sources.import_file(p4, dupe_file, duplicate_policy="skip")
            skipped = sources.import_file(p4, dupe_file, duplicate_policy="skip")
            assert skipped["item_id"] == first["item_id"]
            assert skipped["status"] == "skipped_duplicate"
        finally:
            p4.close()
    finally:
        client.close()


def test_cli_import_consent_revision_and_defaults(tmp_path):
    from typer.testing import CliRunner
    from qualix.cli import app as cli_app

    path = tmp_path / "cli.qlx"
    p = Project.create(path, "CLI")
    try:
        consent = _consent(p, code="P04")
    finally:
        p.close()
    src_file = tmp_path / "cli.txt"
    src_file.write_text("cli text", encoding="utf-8")
    runner = CliRunner()
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "import", str(src_file),
        "--consent-id", consent["id"], "--expected-privacy-revision", "0"])
    assert res.exit_code == 0, res.output
    sid = json.loads(res.output)["item_id"]
    p = Project.open(path)
    try:
        assert privacy.consent_state(p, sid)["state"] == "consented"
    finally:
        p.close()
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "import-defaults", "show"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["import_defaults"]["duplicate_policy"] == "rename"
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "import-defaults", "set",
        "--set", '{"scan_pii_on_import": true, "pii_warn_threshold": 2}'])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["import_defaults"]["pii_warn_threshold"] == 2
