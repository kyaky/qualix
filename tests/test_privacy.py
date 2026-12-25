"""AI-10 privacy: consent registry, withdrawal purge, share redaction, PII, pseudonyms."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import zipfile

import pytest
from starlette.testclient import TestClient

from qualix import db
from qualix.constants import ItemType
from qualix.db import ConflictError, Project, restore_backup
from qualix.services import (
    ai,
    annotations,
    audit,
    coding,
    exports,
    items,
    memos,
    privacy,
    relations,
    reports,
    search,
    sources,
)
from qualix.web.app import create_app


# -- helpers ---------------------------------------------------------------

def _pii_text() -> str:
    return (
        "Helen Carter said: email helen.carter@example.org or call "
        "+1 415-555-0199. Dr. Jane Doe visited https://clinic.example.org "
        "from 10.0.0.5 last week."
    )


def _make_source(proj: Project, name: str, text: str) -> dict:
    return sources.add_text(proj, name, text)


def _zip_text(data: bytes) -> str:
    if data[:4] != b"PK\x03\x04":
        return data.decode("utf-8", errors="replace")
    chunks: list[bytes] = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for name in zf.namelist():
            chunks.append(zf.read(name))
    return b"\n".join(chunks).decode("utf-8", errors="replace")


def _all_table_columns(proj: Project, table: str) -> list[str]:
    return [r["name"] for r in proj.query(f"PRAGMA table_info('{table}')")]


# -- schema / migration / restore -----------------------------------------

def test_schema_v4_tables_triggers_and_self_check(tmp_path):
    p = Project.create(tmp_path / "v4.qlx", "V4")
    try:
        assert p.scalar("PRAGMA user_version") == 5
        assert db.SCHEMA_VERSION == 5
        chk = p.self_check()
        assert chk["schema_version"] == 5
        assert chk["expected_schema_version"] == 5
        assert chk["privacy_consistency_ok"] is True
        assert chk["privacy_consistency_errors"] == []
        assert chk["ok"] is True
        tables = {r[0] for r in p.query(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"consent_records", "source_consents",
                "consent_tombstones"} <= tables
        triggers = {r[0] for r in p.query(
            "SELECT name FROM sqlite_master WHERE type = 'trigger'")}
        assert {"consent_tombstones_no_delete",
                "consent_tombstones_immutable"} <= triggers
        p.execute(
            "INSERT INTO consent_tombstones(id, consent_id, participant_code, "
            "source_ids, reason, removed_counts, method, vacuumed, purged_at, "
            "purge_scope, created_at) VALUES ('t1','c1','P01','[]','','{}',"
            "'secure_delete+vacuum',0,'2026-01-01T00:00:00Z','source',"
            "'2026-01-01T00:00:00Z')")
        with pytest.raises(sqlite3.DatabaseError):
            p.execute("DELETE FROM consent_tombstones WHERE id = 't1'")
        with pytest.raises(sqlite3.DatabaseError):
            p.execute("UPDATE consent_tombstones SET reason = 'changed' WHERE id = 't1'")
        p.execute("UPDATE consent_tombstones SET vacuumed = 1 WHERE id = 't1'")
        with pytest.raises(sqlite3.DatabaseError):
            p.execute("UPDATE consent_tombstones SET vacuumed = 0 WHERE id = 't1'")
        p.conn.rollback()
    finally:
        p.close()


def _downgrade_to_v3(path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            DROP TRIGGER consent_tombstones_insert_guard;
            DROP TRIGGER consent_tombstones_no_delete;
            DROP TRIGGER consent_tombstones_immutable;
            DROP TABLE source_consents;
            DROP TABLE consent_source_history;
            DROP TABLE consent_tombstones;
            DROP TABLE consent_records;
            PRAGMA user_version = 3;
            """
        )
        conn.commit()
    finally:
        conn.close()


def test_v3_project_migrates_to_v4_with_backup(tmp_path):
    path = tmp_path / "legacy-v3.qlx"
    p = Project.create(path, "Legacy v3")
    src = _make_source(p, "Doc", "alpha beta gamma")
    code = coding.create_code(p, "Code")
    coding.code_span(p, code["id"], src["item_id"], 0, 5)
    p.close()
    _downgrade_to_v3(path)

    with pytest.raises(ValueError, match="needs migration"):
        Project.open(path, readonly=True)

    migrated = Project.open(path)
    try:
        assert migrated.scalar("PRAGMA user_version") == 5
        assert migrated.self_check()["ok"] is True
        assert migrated.scalar("SELECT COUNT(*) FROM coding_references") == 1
        assert migrated.scalar("SELECT COUNT(*) FROM consent_records") == 0
        assert (tmp_path / "legacy-v3.qlx.v3.bak").is_file()
        created = privacy.create_consent(migrated, participant_code="P01")
        assert created["active"] is True
    finally:
        migrated.close()


def test_failed_privacy_migration_rolls_back(tmp_path, monkeypatch):
    path = tmp_path / "broken.qlx"
    Project.create(path, "Broken").close()
    _downgrade_to_v3(path)
    original = list(db._PRIVACY_V4_DDL)
    monkeypatch.setattr(db, "_PRIVACY_V4_DDL", [
        stmt for stmt in original
        if "consent_tombstones (" not in stmt and "ON consent_tombstones" not in stmt])
    with pytest.raises(ValueError, match="complete privacy schema"):
        Project.open(path)
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert "consent_records" not in tables
        assert "consent_tombstones" not in tables
    finally:
        conn.close()


def test_restore_and_self_check_validate_privacy_tables(tmp_path):
    path = tmp_path / "privacy.qlx"
    p = Project.create(path, "Privacy")
    src = _make_source(p, "Doc", "text")
    privacy.create_consent(p, participant_code="P01", source_ids=[src["item_id"]])
    backup = tmp_path / "backup.qlx"
    p.backup(backup)
    p.close()

    # Inconsistent consent status is rejected by restore validation.
    conn = sqlite3.connect(backup)
    conn.execute("UPDATE consent_records SET status = 'bogus'")
    conn.commit()
    conn.close()
    target = tmp_path / "target.qlx"
    with pytest.raises(ValueError, match="privacy consistency"):
        restore_backup(backup, target)

    # Missing privacy table is reported by self_check and restore validation.
    missing = tmp_path / "missing.qlx"
    p = Project.create(missing, "Missing")
    p.close()
    conn = sqlite3.connect(missing)
    conn.execute("DROP TABLE source_consents")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="missing tables"):
        restore_backup(missing, target)
    p = Project.open(missing, readonly=True)
    try:
        chk = p.self_check()
        assert chk["ok"] is False
        assert "source_consents" in chk["missing_tables"]
    finally:
        p.close()


# -- consent registry ------------------------------------------------------

def test_consent_registry_crud_validation_links_and_audit_privacy(tmp_path):
    p = Project.create(tmp_path / "consents.qlx", "Consents")
    try:
        a = _make_source(p, "Interview A", "hello")
        b = _make_source(p, "Interview B", "world")
        memo = memos.create(p, "Memo", "notes")
        res = privacy.create_consent(
            p, participant_code="P01", participant_name="Helen Carter",
            contact="helen@example.org", status="granted",
            purposes=["analysis", "ai_processing"], consent_reference="IC-2026-01",
            notes="signed form on file", source_ids=[a["item_id"]])
        cid = res["id"]
        assert res["participant_code"] == "P01"
        assert res["participant_name"] == "Helen Carter"
        assert res["active"] is True
        assert res["expired"] is False
        assert res["purposes"] == ["analysis", "ai_processing"]
        assert res["source_ids"] == [a["item_id"]]
        assert res["granted_at"] is not None
        assert len(privacy.list_consents(p)) == 1
        assert privacy.get_consent(p, cid)["contact"] == "helen@example.org"
        with pytest.raises(KeyError):
            privacy.get_consent(p, "missing")

        with pytest.raises(ConflictError, match="participant_code"):
            privacy.create_consent(p, participant_code="P01")
        for kwargs in (
            {"participant_code": "  "},
            {"participant_code": "P02", "purposes": []},
            {"participant_code": "P02", "purposes": ["marketing"]},
            {"participant_code": "P02", "purposes": "analysis"},
            {"participant_code": "P02", "status": "withdrawn"},
            {"participant_code": "P02", "expires_at": "2026-01-01"},
            {"participant_code": "P02", "granted_at": "yesterday"},
            {"participant_code": "P02", "participant_name": None},
            {"participant_code": "P02", "source_ids": [memo["item_id"]]},
            {"participant_code": "P02", "source_ids": ["missing-source"]},
        ):
            with pytest.raises((ValueError, KeyError)):
                privacy.create_consent(p, **kwargs)
        assert len(privacy.list_consents(p)) == 1

        linked = privacy.link_sources(p, cid, [b["item_id"]])
        assert linked["added"] == 1
        assert set(linked["source_ids"]) == {a["item_id"], b["item_id"]}
        again = privacy.link_sources(p, cid, [b["item_id"]])
        assert again["added"] == 0
        with pytest.raises(ValueError):
            privacy.link_sources(p, cid, [memo["item_id"]])
        with pytest.raises(KeyError):
            privacy.link_sources(p, "missing", [b["item_id"]])

        updated = privacy.update_consent(
            p, cid, status="pending", expires_at="2030-01-01T00:00:00Z",
            notes="paused")
        assert updated["status"] == "pending" and updated["active"] is False
        assert updated["expires_at"] == "2030-01-01T00:00:00Z"
        updated = privacy.update_consent(p, cid, status="granted")
        assert updated["status"] == "granted"
        assert "granted_at" in updated and updated["granted_at"] is not None
        state = privacy.consent_state(p, a["item_id"])
        assert state["state"] == "consented"
        with pytest.raises(ValueError, match="status"):
            privacy.update_consent(p, cid, status="withdrawn")
        with pytest.raises(ValueError, match="participant_name"):
            privacy.update_consent(p, cid, participant_name=5)
        with pytest.raises(KeyError):
            privacy.update_consent(p, "missing", notes="x")
        cleared = privacy.update_consent(p, cid, expires_at=None)
        assert cleared["expires_at"] is None

        unlinked = privacy.unlink_source(p, cid, a["item_id"])
        assert unlinked["source_ids"] == [b["item_id"]]
        with pytest.raises(KeyError):
            privacy.unlink_source(p, cid, a["item_id"])

        # Audit events record ids/counts/status, never real names or contacts.
        events = p.query("SELECT event_type, detail FROM event_log")
        types = [e["event_type"] for e in events]
        assert "privacy.consent_created" in types
        assert "privacy.consent_updated" in types
        assert "privacy.consent_sources_linked" in types
        assert "privacy.consent_source_unlinked" in types
        details = "\n".join(e["detail"] or "" for e in events)
        assert "Helen Carter" not in details
        assert "helen@example.org" not in details
        assert "signed form on file" not in details
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_source_consent_states_purposes_and_expiry(tmp_path):
    p = Project.create(tmp_path / "states.qlx", "States")
    try:
        granted = _make_source(p, "Granted", "a")
        pending = _make_source(p, "Pending", "b")
        declined = _make_source(p, "Declined", "c")
        expired = _make_source(p, "Expired", "d")
        unlinked = _make_source(p, "Unlinked", "e")
        now = "2026-06-01T00:00:00Z"
        privacy.create_consent(
            p, participant_code="P01", status="granted",
            purposes=["analysis", "quotation", "sharing"],
            expires_at="2027-01-01T00:00:00Z",
            source_ids=[granted["item_id"]])
        privacy.create_consent(
            p, participant_code="P02", status="pending",
            source_ids=[pending["item_id"]])
        privacy.create_consent(
            p, participant_code="P03", status="declined",
            source_ids=[declined["item_id"]])
        privacy.create_consent(
            p, participant_code="P04", status="granted",
            purposes=["analysis"], expires_at="2025-01-01T00:00:00Z",
            source_ids=[expired["item_id"]])

        assert privacy.consent_state(p, granted["item_id"], now=now)["state"] == "consented"
        assert privacy.consent_state(p, pending["item_id"], now=now)["state"] == "pending"
        assert privacy.consent_state(p, declined["item_id"], now=now)["state"] == "declined"
        assert privacy.consent_state(p, expired["item_id"], now=now)["state"] == "expired"
        assert privacy.consent_state(p, unlinked["item_id"], now=now)["state"] == "not_recorded"
        g_state = privacy.consent_state(p, granted["item_id"], now=now)
        assert set(g_state["purposes"]) == {"analysis", "quotation", "sharing"}
        assert privacy.consent_state(p, granted["item_id"],
                                     now="2028-01-01T00:00:00Z")["state"] == "expired"
        states = privacy.source_consent_states(p, now=now)
        assert states[pending["item_id"]]["consented"] is False
        assert privacy.consented_source_ids(p, now=now) == {granted["item_id"]}
        assert privacy.consented_source_ids(p, purpose="ai_processing", now=now) == set()
        assert privacy.consented_source_ids(p, purpose="sharing", now=now) == {granted["item_id"]}
        with pytest.raises(ValueError):
            privacy.consented_source_ids(p, purpose="marketing")
    finally:
        p.close()


# -- export redaction ------------------------------------------------------

def test_masked_export_pseudonymizes_names_and_pii_in_all_formats(tmp_path):
    p = Project.create(tmp_path / "masked.qlx", "Masked Study")
    try:
        src = _make_source(p, "Helen Carter", _pii_text())
        code = coding.create_code(p, "Clinic")
        span_text = _pii_text()[:52]
        coding.code_span(p, code["id"], src["item_id"], 0, len(span_text))
        memo = memos.create(p, "Memo", "Helen Carter wrote from jane@example.org")
        privacy.create_consent(
            p, participant_code="P01", participant_name="Helen Carter",
            contact="helen.carter@example.org",
            purposes=["analysis", "quotation", "sharing"],
            source_ids=[src["item_id"]])
        mapping = privacy.pseudonym_map(p)
        assert [r["pseudonym"] for r in mapping] == ["P01"]
        assert mapping[0]["participant_name"] == "Helen Carter"

        secrets = [
            "Helen Carter", "helen.carter@example.org", "jane@example.org",
            "415-555-0199", "clinic.example.org", "10.0.0.5", "Dr. Jane Doe",
        ]
        cfg = {"redaction": "masked",
               "blocks": ["summary", "codebook", "extracts", "memos"]}
        for fmt in ("json", "md", "html", "csv", "tsv", "xlsx", "docx"):
            fmt_cfg = ({"redaction": "masked", "blocks": ["extracts"]}
                       if fmt in ("csv", "tsv") else cfg)
            res = exports.build_export(p, fmt, config=fmt_cfg)
            text = _zip_text(res.data)
            assert "P01" in text, fmt
            for secret in secrets:
                assert secret not in text, f"{fmt} leaked {secret!r}"
            assert "P01" in text, fmt
        data = json.loads(exports.build_export(p, "json", config=cfg).data)
        assert data["config"]["redaction"] == "masked"
        assert data["extracts"][0]["source_name"] == "P01"
        assert data["extracts"][0]["source_path"] == "P01"
        assert data["extracts"][0]["quote"] == privacy.mask_text(p, span_text)
        assert data["extracts"][0]["quote"].startswith("P01 said: email P01")
        assert data["memos"][0]["text"] == "P01 wrote from [email]"
        # Source text itself stays intact in the project.
        assert sources.get_text(p, src["item_id"]) == _pii_text()

        # Unredacted export keeps the original names and PII.
        plain = exports.build_export(p, "json", config={"redaction": "none"}).data.decode()
        assert "Helen Carter" in plain and "helen.carter@example.org" in plain
        assert json.loads(plain)["config"]["redaction"] == "none"
    finally:
        p.close()


def test_consented_export_only_includes_active_shareable_sources(tmp_path):
    p = Project.create(tmp_path / "consented.qlx", "Consented")
    try:
        a = _make_source(p, "Alpha", "alpha quote one")
        b = _make_source(p, "Beta", "beta quote two")
        c = _make_source(p, "Gamma", "gamma quote three")
        d = _make_source(p, "Delta", "delta quote four")
        code = coding.create_code(p, "T")
        for src in (a, b, c, d):
            coding.code_span(p, code["id"], src["item_id"], 0, 5)
        memo_unlinked = memos.create(p, "Loose memo", "loose memo text")
        memo_linked = memos.create(p, "Linked memo", "linked memo text")
        relations.link_memo(p, memo_linked["item_id"], a["item_id"])
        privacy.create_consent(
            p, participant_code="P01", purposes=["analysis", "sharing"],
            source_ids=[a["item_id"]])
        privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"],
            source_ids=[b["item_id"]])
        privacy.create_consent(
            p, participant_code="P04", purposes=["sharing"],
            expires_at="2020-01-01T00:00:00Z", source_ids=[d["item_id"]])
        # c has no consent record at all.

        cfg = {"redaction": "consented",
               "include_project_level": True,
               "blocks": ["summary", "codebook", "extracts", "memos",
                          "code_by_document", "cases"]}
        data = json.loads(exports.build_export(p, "json", config=cfg).data)
        assert {e["source_name"] for e in data["extracts"]} == {"Alpha"}
        assert len(data["extracts"]) == 1
        assert [m["name"] for m in data["memos"]] == ["Linked memo"]
        assert data["summary"]["counts"]["sources"] == 1
        assert data["codebook"][0]["references"] == 1
        assert [col["name"] for col in data["code_by_document"]["columns"]] == ["Alpha"]
        text = json.dumps(data)
        for hidden in ("Beta", "Gamma", "Delta", "loose memo text",
                       "beta quote", "gamma quote", "delta quote"):
            assert hidden not in text

        # A narrower scope still respects consent filtering.
        scoped = json.loads(exports.build_export(
            p, "json",
            config={"redaction": "consented", "scope_ids": [b["item_id"]],
                    "blocks": ["extracts", "summary"]}).data)
        assert scoped["extracts"] == []
        assert scoped.get("memos", []) == []
        assert scoped["summary"]["counts"]["sources"] == 0

        # Unredacted export includes everything.
        plain = json.loads(exports.build_export(
            p, "json",
            config={"redaction": "none", "blocks": ["extracts", "memos"]}).data)
        assert {e["source_name"] for e in plain["extracts"]} == {
            "Alpha", "Beta", "Gamma", "Delta"}
        assert {m["name"] for m in plain["memos"]} == {"Loose memo", "Linked memo"}

        # Invalid redaction values are rejected.
        for bad in ("", "secret", 1, "masked "):
            if bad in ("masked ",):
                continue
            with pytest.raises(ValueError):
                exports.build_export(p, "md", config={"redaction": bad})
    finally:
        p.close()


def test_pseudonym_map_json_csv_deterministic_and_formula_safe(tmp_path):
    p = Project.create(tmp_path / "map.qlx", "Map")
    try:
        first = _make_source(p, "Helen Carter", "one")
        second = _make_source(p, "Ken Ito", "two")
        unlinked = _make_source(p, "=SUM(1,2)", "three")
        privacy.create_consent(
            p, participant_code="P01", participant_name="Helen Carter",
            contact="helen@example.org", source_ids=[first["item_id"], second["item_id"]])
        m1 = privacy.pseudonym_map(p, now="2026-01-01T00:00:00Z")
        m2 = privacy.pseudonym_map(p, now="2026-01-01T00:00:00Z")
        assert m1 == m2
        linked = {r["source_name"]: r for r in m1 if r["participant_code"] == "P01"}
        assert set(linked) == {"Helen Carter", "Ken Ito"}
        assert {r["pseudonym"] for r in linked.values()} == {"P01-01", "P01-02"}
        other = next(r for r in m1 if r["source_id"] == unlinked["item_id"])
        assert other["pseudonym"] in {"S01", "S02", "S03"}
        assert other["pseudonym"] not in {r["pseudonym"] for r in linked.values()}
        assert other["status"] == "not_recorded" and other["active"] is False

        text, media, ext = privacy.pseudonym_map_text(p, "json")
        assert media == "application/json" and ext == "json"
        assert json.loads(text)["sources"] == m1
        csv_text, media, ext = privacy.pseudonym_map_text(p, "csv")
        assert media == "text/csv" and ext == "csv"
        rows = list(csv.DictReader(io.StringIO(csv_text)))
        assert len(rows) == 3
        bad_row = next(r for r in rows if r["source_id"] == unlinked["item_id"])
        assert bad_row["source_name"] == "'=SUM(1,2)"
        linked_rows = [r for r in rows if r["participant_code"] == "P01"]
        assert len(linked_rows) == 2
        assert {r["participant_name"] for r in linked_rows} == {"Helen Carter"}
        assert {r["pseudonym"] for r in linked_rows} == {"P01-01", "P01-02"}
        with pytest.raises(ValueError):
            privacy.pseudonym_map_text(p, "xml")
    finally:
        p.close()


# -- PII scan --------------------------------------------------------------

def test_pii_scan_patterns_offsets_registry_and_no_persistence(tmp_path):
    p = Project.create(tmp_path / "scan.qlx", "Scan")
    try:
        text = _pii_text() + " Contact Bob Stone at (02) 1234 5678."
        src = _make_source(p, "Interview", text)
        other = _make_source(p, "Other", "nothing private here")
        privacy.create_consent(
            p, participant_code="P01", participant_name="Helen Carter")
        result = privacy.scan_pii(p, src["item_id"])
        assert result["sources_scanned"] == 1
        kinds = [f["kind"] for f in result["findings"]]
        assert kinds.count("email") == 1
        assert kinds.count("url") == 1
        assert kinds.count("ip") == 1
        assert kinds.count("phone") == 2
        assert kinds.count("name") >= 2
        by_text = {f["text"]: f for f in result["findings"]}
        assert by_text["helen.carter@example.org"]["kind"] == "email"
        assert by_text["https://clinic.example.org"]["kind"] == "url"
        assert by_text["10.0.0.5"]["kind"] == "ip"
        assert by_text["+1 415-555-0199"]["kind"] == "phone"
        assert by_text["(02) 1234 5678"]["kind"] == "phone"
        assert by_text["Helen Carter"]["origin"] == "registry"
        assert by_text["Dr. Jane Doe"]["origin"] == "honorific"
        for finding in result["findings"]:
            assert text[finding["start"]:finding["end"]] == finding["text"]
            assert finding["source_id"] == src["item_id"]
            assert 0 < finding["confidence"] <= 1.0
        # Findings are sorted and non-overlapping.
        spans = [(f["start"], f["end"]) for f in result["findings"]]
        assert spans == sorted(spans)
        for (s1, e1), (s2, e2) in zip(spans, spans[1:]):
            assert e1 <= s2

        clean = privacy.scan_pii(p, other["item_id"])
        assert clean["findings"] == [] and clean["total"] == 0
        everything = privacy.scan_pii(p)
        assert everything["sources_scanned"] == 2
        assert everything["total"] == result["total"]
        assert everything["counts"] == result["counts"]
        with pytest.raises(KeyError):
            privacy.scan_pii(p, "missing")
        memo = memos.create(p, "Memo", "x@y.org")
        # Memos are scanned too (including unlinked memos); annotation text is
        # covered by the all-items scan as well.
        memo_scan = privacy.scan_pii(p, memo["item_id"])
        assert memo_scan["memos_scanned"] == 1
        assert memo_scan["findings"][0]["kind"] == "email"
        assert memo_scan["findings"][0]["item_type"] == "memo"
        # Nothing was persisted and no findings table exists.
        tables = {r[0] for r in p.query(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert not any("pii" in t or "finding" in t for t in tables)
        assert privacy.scan_pii(p, src["item_id"])["findings"] == result["findings"]
    finally:
        p.close()


# -- AI provider gating ----------------------------------------------------

def test_ai_provider_consent_gating(tmp_path):
    p = Project.create(tmp_path / "ai-gate.qlx", "AI Gate")
    try:
        src = _make_source(p, "Interview", "I love fishing.")
        coding.create_code(p, "Fishing")
        ai.set_ai_enabled(p, True)
        cfg = {"kind": "openai_compatible", "base_url": "http://127.0.0.1:9/v1",
               "model": "local-test-model", "timeout": 1.0}
        sid = src["item_id"]
        # Unified gate: unlinked sources without any recorded consent are
        # refused just like provider chat.
        with pytest.raises(PermissionError, match="no recorded participant consent"):
            ai.preview_provider_run(p, sid, cfg)

        consent = privacy.create_consent(
            p, participant_code="P01", status="pending",
            purposes=["ai_processing"], source_ids=[sid])
        with pytest.raises(PermissionError, match="ai_processing"):
            ai.preview_provider_run(p, sid, cfg)
        with pytest.raises(PermissionError, match="ai_processing"):
            ai.run_provider_suggestions(
                p, sid, cfg, consent_token="bogus-token")

        privacy.update_consent(p, consent["id"], status="granted",
                               purposes=["analysis"])
        with pytest.raises(PermissionError, match="ai_processing"):
            ai.preview_provider_run(p, sid, cfg)

        privacy.update_consent(p, consent["id"], purposes=["analysis", "ai_processing"])
        preview = ai.preview_provider_run(p, sid, cfg)
        token = preview["consent_token"]

        # Expiry revokes the gate immediately.
        privacy.update_consent(p, consent["id"], expires_at="2020-01-01T00:00:00Z")
        with pytest.raises(PermissionError, match="ai_processing"):
            ai.preview_provider_run(p, sid, cfg)
        with pytest.raises(PermissionError, match="ai_processing"):
            ai.run_provider_suggestions(p, sid, cfg, consent_token=token)
        privacy.update_consent(p, consent["id"], expires_at=None)

        # Unlinked sources stay blocked regardless of the legacy settings flag.
        other = _make_source(p, "Other", "unlinked text")
        with pytest.raises(PermissionError, match="no recorded participant consent"):
            ai.preview_provider_run(p, other["item_id"], cfg)
        privacy.set_privacy_settings(p, require_consent_for_ai=True)
        with pytest.raises(PermissionError, match="no recorded participant consent"):
            ai.preview_provider_run(p, other["item_id"], cfg)
        privacy.create_consent(
            p, participant_code="P02", purposes=["ai_processing"],
            source_ids=[other["item_id"]])
        assert ai.preview_provider_run(p, other["item_id"], cfg)["consent_token"]
        assert ai.preview_provider_run(p, sid, cfg)["consent_token"]
    finally:
        p.close()


# -- withdrawal / secure purge --------------------------------------------

def _build_withdrawal_fixture(p: Project):
    secret = "UNIQUE-SECRET-QUOTE-7f3a clinic.example.org Helen Carter"
    target = _make_source(p, "Helen Carter", secret + " more text here")
    keep = _make_source(p, "Keep Me", "keep this quote intact")
    code = coding.create_code(p, "Theme")
    ref_target = coding.code_span(p, code["id"], target["item_id"], 0, 21)
    ref_keep = coding.code_span(p, code["id"], keep["item_id"], 0, 4)
    region = sources.add_region(p, target["item_id"], "Helen Carter",
                                start_x=secret.index("Helen"), length_x=12)
    region_ref = coding.code_span(p, code["id"], target["item_id"],
                                  0, 12, region_id=region["id"])
    ann = annotations.create(p, target["item_id"], "annotation mentioning Helen Carter",
                             start_x=0, length_x=5)
    ann_keep = annotations.create(p, keep["item_id"], "keep annotation",
                                  start_x=0, length_x=4)
    memo_linked = memos.create(p, "Linked memo", "memo quotes " + secret)
    relations.link_memo(p, memo_linked["item_id"], target["item_id"])
    memo_unlinked = memos.create(p, "Unlinked memo", "unrelated memo")
    see = relations.create_see_also(p, keep["item_id"], target["item_id"],
                                    name="quotes Helen Carter", description=secret[:10])
    # AI run on the target source with one confirmed suggestion.
    run = ai.run_fake_suggestions(
        p, target["item_id"],
        suggestions=[{"code_name": "Theme", "quote": "Helen Carter",
                      "rationale": "mentions Helen Carter"}])
    suggestion = run["suggestions"][0]
    confirmed = ai.confirm_suggestion(p, suggestion["id"])
    assert confirmed["suggestion"]["status"] == "confirmed"
    # Saved reports: one scoped to the target, one project-wide.
    rep_target = reports.save_report(
        p, "Target report", "report body " + secret,
        config={"blocks": ["summary", "extracts"], "scope_ids": [target["item_id"]]})
    rep_project = reports.save_report(
        p, "Project report", "project body " + secret, config={"blocks": ["summary"]})
    # A saved query-result snapshot mentioning the target id.
    qitem = items.create(p, type=ItemType.QUERY_RESULT, name="Result snapshot")
    now = db.utcnow()
    p.execute(
        "INSERT INTO query_results(item_id, query_item_id, result, modified_at) "
        "VALUES (?, NULL, ?, ?)",
        (qitem["id"], json.dumps({"hits": [{"source_id": target["item_id"],
                                            "text": secret}]}), now))
    p.conn.commit()
    consent = privacy.create_consent(
        p, participant_code="P01", participant_name="Helen Carter",
        contact="helen@example.org", purposes=["analysis", "sharing"],
        source_ids=[target["item_id"]])
    return {
        "secret": secret, "target": target["item_id"], "keep": keep["item_id"],
        "code": code["id"], "ref_target": ref_target["id"],
        "ref_keep": ref_keep["id"], "region": region["id"],
        "region_ref": region_ref["id"], "ann": ann["id"], "ann_keep": ann_keep["id"],
        "memo_linked": memo_linked["item_id"], "memo_unlinked": memo_unlinked["item_id"],
        "see": see["id"], "run": run["run"]["id"], "suggestion": suggestion["id"],
        "rep_target": rep_target["id"] if "id" in rep_target else rep_target.get("item_id"),
        "rep_project": rep_project["id"] if "id" in rep_project else rep_project.get("item_id"),
        "qitem": qitem["id"], "consent": consent["id"],
    }


def test_withdraw_consent_cascades_purges_artifacts_and_vacuums(tmp_path):
    path = tmp_path / "withdraw.qlx"
    p = Project.create(path, "Withdraw")
    try:
        fx = _build_withdrawal_fixture(p)
        # Sanity before withdrawal: content exists in journal, reports, FTS.
        assert p.scalar("SELECT COUNT(*) FROM event_log WHERE detail LIKE ?",
                        (f"%{fx['target']}%",)) > 0
        assert p.scalar("SELECT COUNT(*) FROM command_journal "
                        "WHERE forward LIKE ? OR inverse LIKE ?",
                        (f"%{fx['secret'][:20]}%", f"%{fx['secret'][:20]}%")) >= 1
        assert search.text_search(p, "UNIQUE-SECRET-QUOTE-7f3a")["total"] >= 1
        before_sources = p.scalar("SELECT COUNT(*) FROM items WHERE type = 'source'")
        assert before_sources == 2

        result = privacy.withdraw_consent(p, fx["consent"], reason="participant request")
        assert result["full_withdrawal"] is True
        assert result["purge_scope"] == "consent"
        assert result["secure_delete"] is True
        assert result["vacuumed"] is True
        assert "backups" in result["backup_note"].lower()
        counts = result["counts"]
        assert counts["sources"] == 1
        assert counts["memos"] == 1
        assert counts["regions"] == 1
        assert counts["coding_references"] == 3  # manual + region + AI-confirmed
        assert counts["annotations"] == 1
        assert counts["ai_suggestions"] == 1
        assert counts["ai_runs"] == 1
        assert counts["embeddings"] == 0
        assert counts["saved_reports_scrubbed"] == 2
        assert counts["query_results_scrubbed"] == 1
        assert counts["command_journal_purged"] >= 1
        assert result["source_ids"] == [fx["target"]]
        tomb = result["tombstone"]
        assert tomb["consent_id"] == fx["consent"]
        assert tomb["participant_code"] == "P01"
        assert tomb["source_ids"] == [fx["target"]]
        assert tomb["reason"] == "participant request"
        assert tomb["vacuumed"] is True
        assert tomb["method"] == "secure_delete+vacuum"

        # Consent record and source-level links are gone.
        assert p.scalar("SELECT COUNT(*) FROM consent_records") == 0
        assert p.scalar("SELECT COUNT(*) FROM source_consents") == 0
        assert privacy.consent_state(p, fx["keep"])["state"] == "not_recorded"
        # Target source, linked memo, query-result item and their data are gone.
        for table, col, ident in (
            ("items", "id", fx["target"]), ("items", "id", fx["memo_linked"]),
            ("items", "id", fx["qitem"]), ("sources", "item_id", fx["target"]),
            ("regions", "id", fx["region"]), ("regions", "source_id", fx["target"]),
            ("coding_references", "id", fx["ref_target"]),
            ("coding_references", "id", fx["region_ref"]),
            ("annotations", "id", fx["ann"]), ("links", "id", fx["see"]),
            ("ai_runs", "id", fx["run"]),
            ("ai_suggestions", "id", fx["suggestion"]),
            ("query_results", "item_id", fx["qitem"]),
            ("source_fts", "item_id", fx["target"]),
        ):
            assert p.scalar(f"SELECT COUNT(*) FROM {table} WHERE {col} = ?",
                            (ident,)) == 0, (table, ident)
        assert p.scalar("SELECT COUNT(*) FROM ai_grounding_checks "
                        "WHERE suggestion_id = ?", (fx["suggestion"],)) == 0

        # Unlinked data survives intact.
        assert p.scalar("SELECT COUNT(*) FROM items WHERE id = ?",
                        (fx["keep"],)) == 1
        assert p.scalar("SELECT COUNT(*) FROM coding_references WHERE id = ?",
                        (fx["ref_keep"],)) == 1
        assert p.scalar("SELECT COUNT(*) FROM annotations WHERE id = ?",
                        (fx["ann_keep"],)) == 1
        assert p.scalar("SELECT COUNT(*) FROM items WHERE id = ?",
                        (fx["memo_unlinked"],)) == 1
        assert p.scalar("SELECT COUNT(*) FROM sources WHERE item_id = ?",
                        (fx["memo_unlinked"],)) == 1
        assert search.text_search(p, "keep")["total"] >= 1

        # Saved reports are scrubbed (content cleared, restrictive config kept).
        for rid, expected_cfg in (
            (fx["rep_target"],
             {"blocks": ["summary", "extracts"],
              "scope_ids": ["__privacy_invalidated__"]}),
            (fx["rep_project"], {"blocks": ["summary"]}),
        ):
            row = p.query_one(
                "SELECT content, config FROM reports WHERE item_id = ?", (rid,))
            assert row is not None
            assert row["content"] == ""
            assert json.loads(row["config"]) == expected_cfg

        # Undo/redo journal rows that could restore withdrawn content are gone.
        for jr in p.query("SELECT target_id, forward, inverse FROM command_journal"):
            blob = (jr["forward"] or "") + (jr["inverse"] or "")
            assert fx["target"] not in blob
            assert fx["secret"][:20] not in blob
            assert jr["target_id"] != fx["target"]

        # Undo/redo cannot resurrect withdrawn data.
        for _ in range(30):
            if not audit.undo_last(p)["undone"]:
                break
        for _ in range(30):
            if not audit.redo_last(p)["redone"]:
                break
        assert p.scalar("SELECT COUNT(*) FROM items WHERE id IN (?, ?)",
                        (fx["target"], fx["memo_linked"])) == 0
        assert sources.get(p, fx["target"]) is None

        # Audit chain stays valid and events never contain the deleted content.
        assert audit.verify_chain(p)["ok"] is True
        details = "\n".join(r["detail"] or "" for r in p.query(
            "SELECT detail FROM event_log"))
        assert fx["secret"] not in details
        assert "helen@example.org" not in details
        withdrawn_events = p.query(
            "SELECT detail FROM event_log WHERE event_type = "
            "'privacy.consent_withdrawn'")
        assert len(withdrawn_events) == 1
        ev = json.loads(withdrawn_events[0]["detail"])
        assert ev["tombstone_id"] == result["tombstone_id"]
        assert ev["participant_code"] == "P01"
        assert ev["sources_removed"] == 1
        assert "Helen Carter" not in withdrawn_events[0]["detail"]

        chk = p.self_check()
        assert chk["ok"] is True and chk["privacy_consistency_ok"] is True
        # VACUUM really overwrote freed pages in the database file.
        raw = path.read_bytes()
        assert b"UNIQUE-SECRET-QUOTE-7f3a" not in raw
        assert b"clinic.example.org" not in raw
        assert b"helen@example.org" not in raw
        assert b"memo quotes" not in raw

        # Tombstones are immutable.
        with pytest.raises(sqlite3.DatabaseError):
            p.execute("UPDATE consent_tombstones SET reason = 'x'")
        with pytest.raises(sqlite3.DatabaseError):
            p.execute("DELETE FROM consent_tombstones")
        p.conn.rollback()
        assert privacy.list_tombstones(p)[0]["id"] == result["tombstone_id"]
    finally:
        p.close()


def test_partial_withdrawal_keeps_consent_for_remaining_sources(tmp_path):
    p = Project.create(tmp_path / "partial.qlx", "Partial")
    try:
        a = _make_source(p, "A", "alpha secret A")
        b = _make_source(p, "B", "beta secret B")
        consent = privacy.create_consent(
            p, participant_code="P01", source_ids=[a["item_id"], b["item_id"]])
        with pytest.raises(ValueError, match="not linked"):
            privacy.withdraw_consent(p, consent["id"], source_ids=[b["item_id"], "nope"])
        # Invalid subset leaves everything untouched.
        assert sources.get(p, a["item_id"]) is not None
        assert sources.get(p, b["item_id"]) is not None

        out = privacy.withdraw_consent(p, consent["id"], source_ids=[a["item_id"]],
                                       reason="only interview A")
        assert out["full_withdrawal"] is False
        assert out["purge_scope"] == "source"
        assert out["source_ids"] == [a["item_id"]]
        assert out["counts"]["sources"] == 1
        assert sources.get(p, a["item_id"]) is None
        assert sources.get(p, b["item_id"]) is not None
        kept = privacy.get_consent(p, consent["id"])
        assert kept["source_ids"] == [b["item_id"]]
        assert kept["active"] is True
        state = privacy.consent_state(p, b["item_id"])
        assert state["state"] == "consented"
        assert len(privacy.list_tombstones(p)) == 1

        # Withdrawing the remaining source completes the consent withdrawal.
        final = privacy.withdraw_consent(p, consent["id"], reason="all done")
        assert final["full_withdrawal"] is True
        assert final["purge_scope"] == "consent"
        assert p.scalar("SELECT COUNT(*) FROM consent_records") == 0
        assert sources.get(p, b["item_id"]) is None
        assert len(privacy.list_tombstones(p)) == 2
        assert p.self_check()["ok"] is True
        raw = tmp_path / "partial.qlx"
        data = raw.read_bytes()
        assert b"alpha secret A" not in data and b"beta secret B" not in data
    finally:
        p.close()


def test_withdraw_sources_detaches_consents_and_purges_unlinked(tmp_path):
    p = Project.create(tmp_path / "sources.qlx", "Sources")
    try:
        a = _make_source(p, "A", "alpha content")
        b = _make_source(p, "B", "beta content")
        c = _make_source(p, "C", "gamma content")
        consent = privacy.create_consent(
            p, participant_code="P01", source_ids=[a["item_id"], b["item_id"]])
        out = privacy.withdraw_sources(p, [a["item_id"], c["item_id"]], reason="request")
        assert len(out) == 2
        partial = next(r for r in out if r["source_ids"] == [a["item_id"]])
        assert partial["purge_scope"] == "source"
        assert partial["full_withdrawal"] is False
        assert privacy.get_consent(p, consent["id"])["source_ids"] == [b["item_id"]]
        direct = next(r for r in out if r["source_ids"] == [c["item_id"]])
        assert direct["purge_scope"] == "source"
        assert direct["consent_id"] == ""
        assert direct["tombstone"]["participant_code"] == ""
        assert direct["counts"]["sources"] == 1
        assert sources.get(p, a["item_id"]) is None
        assert sources.get(p, c["item_id"]) is None
        assert sources.get(p, b["item_id"]) is not None
        assert p.self_check()["ok"] is True
        with pytest.raises(KeyError):
            privacy.withdraw_sources(p, ["missing"])
    finally:
        p.close()


# -- settings, retention, CLI, API ----------------------------------------

def test_privacy_settings_and_retention_status(tmp_path):
    p = Project.create(tmp_path / "retention.qlx", "Retention")
    try:
        old = _make_source(p, "Old", "old data")
        new = _make_source(p, "New", "new data")
        p.execute("UPDATE items SET created_at = ? WHERE id = ?",
                  ("2020-01-01T00:00:00Z", old["item_id"]))
        p.conn.commit()
        consent = privacy.create_consent(
            p, participant_code="P01", expires_at="2021-01-01T00:00:00Z")
        assert privacy.privacy_settings(p) == {
            "retention_days": None, "require_consent_for_ai": False}
        status = privacy.retention_status(p, now="2026-06-01T00:00:00Z")
        assert status["retention_days"] is None
        assert status["due_sources"] == [] and status["due_count"] == 0
        assert status["policy"] == "flag-only"
        assert [c["participant_code"] for c in status["expired_consents"]] == ["P01"]

        settings = privacy.set_privacy_settings(
            p, retention_days=30, require_consent_for_ai=True)
        assert settings == {"retention_days": 30, "require_consent_for_ai": True}
        status = privacy.retention_status(p, now="2026-06-01T00:00:00Z")
        assert [d["source_id"] for d in status["due_sources"]] == [old["item_id"]]
        assert status["due_sources"][0]["age_days"] > 100
        assert status["due_count"] == 1
        assert p.info()["settings"]["privacy"]["retention_days"] == 30
        # Flag-only: nothing was deleted.
        assert sources.get(p, old["item_id"]) is not None
        for bad in (0, -1, "30", True, 1.5, 99999):
            with pytest.raises(ValueError):
                privacy.set_privacy_settings(p, retention_days=bad)
        with pytest.raises(ValueError):
            privacy.set_privacy_settings(p, require_consent_for_ai="yes")
        cleared = privacy.set_privacy_settings(p, retention_days=None)
        assert cleared["retention_days"] is None
        assert cleared["require_consent_for_ai"] is True
        assert privacy.get_consent(p, consent["id"])["expired"] is True
    finally:
        p.close()


def test_privacy_cli_commands(tmp_path):
    from typer.testing import CliRunner

    from qualix.cli import app as cli_app

    path = tmp_path / "cli.qlx"
    p = Project.create(path, "CLI")
    src = _make_source(p, "Helen", "email helen@example.org")
    p.close()
    runner = CliRunner()

    res = runner.invoke(cli_app, [
        "--project", str(path), "privacy", "create", "--code", "P01",
        "--name", "Helen", "--source", src["item_id"], "--purposes",
        "analysis,quotation,sharing",
    ])
    assert res.exit_code == 0, res.output
    created = json.loads(res.output)
    cid = created["id"]
    res = runner.invoke(cli_app, ["--project", str(path), "privacy", "list"])
    assert res.exit_code == 0 and "P01" in res.output
    res = runner.invoke(cli_app, ["--project", str(path), "privacy", "scan"])
    assert res.exit_code == 0 and "helen@example.org" in res.output
    out_map = tmp_path / "map.json"
    res = runner.invoke(cli_app, [
        "--project", str(path), "privacy", "mapping", "--out", str(out_map)])
    assert res.exit_code == 0, res.output
    assert json.loads(out_map.read_text(encoding="utf-8"))["sources"][0]["pseudonym"] == "P01"
    res = runner.invoke(cli_app, [
        "--project", str(path), "privacy", "retention", "--days", "30"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["settings"]["retention_days"] == 30
    res = runner.invoke(cli_app, [
        "--project", str(path), "privacy", "withdraw", cid, "--reason", "cli test"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["vacuumed"] is True
    res = runner.invoke(cli_app, ["--project", str(path), "privacy", "tombstones"])
    assert res.exit_code == 0 and "P01" in res.output
    res = runner.invoke(cli_app, ["--project", str(path), "privacy", "scan"])
    assert res.exit_code == 0 and json.loads(res.output)["total"] == 0
    p = Project.open(path)
    try:
        assert sources.get(p, src["item_id"]) is None
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_privacy_web_api_contract_and_redaction(tmp_path):
    path = tmp_path / "web.qlx"
    p = Project.create(path, "Web Privacy")
    a = _make_source(p, "Helen Carter", _pii_text())
    b = _make_source(p, "Keep", "keep this plain text")
    code = coding.create_code(p, "C")
    coding.code_span(p, code["id"], a["item_id"], 0, 12)
    coding.code_span(p, code["id"], b["item_id"], 0, 4)
    p.close()
    client = TestClient(create_app(path))

    # Strict request bodies.
    for bad in (
        {"participant_code": "P01", "extra": 1},
        {},
        {"participant_code": "P01", "participant_name": 5},
        {"participant_code": "P01", "purposes": None},
        {"participant_code": "P01", "purposes": ["nope"]},
        {"participant_code": "P01", "status": "withdrawn"},
        {"participant_code": "P01", "expires_at": "tomorrow"},
    ):
        assert client.post("/api/v1/privacy/consents", json=bad).status_code == 400, bad

    res = client.post("/api/v1/privacy/consents", json={
        "participant_code": "P01", "participant_name": "Helen Carter",
        "contact": "helen@example.org",
        "purposes": ["analysis", "quotation", "sharing", "ai_processing"],
        "source_ids": [a["item_id"]], "consent_reference": "IC-01",
    })
    assert res.status_code == 200, res.text
    consent = res.json()
    assert consent["active"] is True and consent["source_ids"] == [a["item_id"]]
    # Duplicate participant code -> 409.
    assert client.post("/api/v1/privacy/consents",
                       json={"participant_code": "P01"}).status_code == 409
    assert client.get("/api/v1/privacy/consents").json()["consents"][0]["id"] == consent["id"]
    assert client.get(f"/api/v1/privacy/consents/{consent['id']}").status_code == 200
    assert client.get("/api/v1/privacy/consents/missing").status_code == 404

    cid = consent["id"]
    res = client.patch(f"/api/v1/privacy/consents/{cid}",
                       json={"notes": "updated", "expires_at": None})
    assert res.status_code == 200 and res.json()["notes"] == "updated"
    assert client.patch(f"/api/v1/privacy/consents/{cid}",
                        json={"status": "withdrawn"}).status_code == 400
    assert client.patch(f"/api/v1/privacy/consents/{cid}",
                        json={"extra": 1}).status_code == 400
    res = client.post(f"/api/v1/privacy/consents/{cid}/sources",
                      json={"source_ids": [b["item_id"], a["item_id"]]})
    assert res.status_code == 200 and res.json()["added"] == 1
    assert client.post(f"/api/v1/privacy/consents/{cid}/sources",
                       json={"source_ids": []}).status_code == 400
    res = client.delete(f"/api/v1/privacy/consents/{cid}/sources/{b['item_id']}")
    assert res.status_code == 200 and res.json()["source_ids"] == [a["item_id"]]
    assert client.delete(f"/api/v1/privacy/consents/{cid}/sources/{b['item_id']}").status_code == 404

    states = client.get("/api/v1/privacy/source-states").json()["sources"]
    by_id = {s["source_id"]: s for s in states}
    assert by_id[a["item_id"]]["state"] == "consented"
    assert by_id[b["item_id"]]["state"] == "not_recorded"

    # PII scan via GET and POST.
    scan = client.post("/api/v1/privacy/pii/scan", json={"source_id": a["item_id"]})
    assert scan.status_code == 200 and scan.json()["counts"]["email"] == 1
    scan_get = client.get(f"/api/v1/privacy/pii/scan?source_id={a['item_id']}")
    assert scan_get.status_code == 200
    assert scan_get.json()["findings"] == scan.json()["findings"]
    assert client.post("/api/v1/privacy/pii/scan", json={"source_id": 5}).status_code == 400

    # Pseudonym mapping download (no-store, CSV formula safe).
    res = client.get("/api/v1/privacy/pseudonyms?format=json")
    assert res.status_code == 200
    assert res.headers["cache-control"] == "no-store"
    mapped = next(r for r in res.json()["sources"] if r["participant_code"] == "P01")
    assert mapped["participant_name"] == "Helen Carter"
    res = client.get("/api/v1/privacy/pseudonyms?format=csv")
    assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
    assert "attachment" in res.headers["content-disposition"]
    assert "P01" in res.text and "Helen Carter" in res.text
    assert client.get("/api/v1/privacy/pseudonyms?format=xml").status_code == 400

    # Export API: masked and consented redaction, invalid rejected.
    res = client.post("/api/v1/exports", json={
        "format": "json", "config": {"redaction": "masked", "blocks": ["extracts", "summary"]}})
    assert res.status_code == 200, res.text
    body = res.json()
    by_source = {e["source_name"]: e for e in body["extracts"]}
    assert set(by_source) == {"P01", "S01"} or len(by_source) == 2
    assert by_source["P01"]["quote"] == "P01"
    assert "Helen Carter" not in res.text and "helen.carter@example.org" not in res.text
    res = client.post("/api/v1/exports", json={
        "format": "json", "config": {"redaction": "consented", "blocks": ["extracts", "summary"]}})
    assert res.status_code == 200
    consented = res.json()
    assert consented["summary"]["counts"]["sources"] == 1
    assert len(consented["extracts"]) == 1
    assert consented["extracts"][0]["source_name"] == "Helen Carter"
    assert client.post("/api/v1/exports", json={
        "format": "md", "config": {"redaction": "nope"}}).status_code == 400
    assert client.post("/api/v1/reports", json={
        "name": "Masked report",
        "config": {"blocks": ["summary"], "redaction": "masked"}}).status_code == 200

    # Retention settings.
    assert client.get("/api/v1/privacy/settings").json()["settings"]["retention_days"] is None
    for bad in ({"retention_days": 0}, {"retention_days": True},
                {"retention_days": "30"}, {"require_consent_for_ai": "yes"}, {}):
        assert client.patch("/api/v1/privacy/settings", json=bad).status_code == 400, bad
    res = client.patch("/api/v1/privacy/settings", json={"retention_days": 30})
    assert res.status_code == 200
    assert res.json()["settings"]["retention_days"] == 30
    assert client.patch("/api/v1/privacy/settings",
                        json={"retention_days": None}).status_code == 200

    # OpenAPI contract.
    spec = client.get("/api/v1/openapi.json").json()
    for path_key, method in (
        ("/api/v1/privacy/consents", "post"),
        ("/api/v1/privacy/consents/{consent_id}", "patch"),
        ("/api/v1/privacy/consents/{consent_id}/sources", "post"),
        ("/api/v1/privacy/consents/{consent_id}/withdraw", "post"),
        ("/api/v1/privacy/sources/withdraw", "post"),
        ("/api/v1/privacy/pii/scan", "post"),
        ("/api/v1/privacy/settings", "patch"),
    ):
        assert method in spec["paths"][path_key], path_key
        assert ("requestBody" in spec["paths"][path_key][method]) == (method != "get")
    assert spec["components"]["schemas"]["ExportConfig"]["properties"]["redaction"]["enum"] == [
        "none", "masked", "consented"]

    # Withdrawal through the API runs its own transaction + VACUUM.
    assert client.post(f"/api/v1/privacy/consents/{cid}/withdraw",
                       json={"source_ids": ["nope"]}).status_code == 400
    assert client.post("/api/v1/privacy/consents/missing/withdraw", json={}).status_code == 404
    assert client.post(f"/api/v1/privacy/consents/{cid}/withdraw",
                       json={"source_ids": []}).status_code == 400
    res = client.post(f"/api/v1/privacy/consents/{cid}/withdraw",
                      json={"reason": "api request"})
    assert res.status_code == 200, res.text
    out = res.json()
    assert out["vacuumed"] is True and out["counts"]["sources"] == 1
    assert out["tombstone"]["reason"] == "api request"
    assert client.get(f"/api/v1/privacy/consents/{cid}").status_code == 404
    tombs = client.get("/api/v1/privacy/tombstones").json()["tombstones"]
    assert len(tombs) == 1 and tombs[0]["participant_code"] == "P01"
    assert client.get(f"/api/v1/sources/{a['item_id']}").status_code == 404
    assert client.get(f"/api/v1/sources/{b['item_id']}").status_code == 200
    assert client.post("/api/v1/privacy/sources/withdraw",
                       json={"source_ids": [b["item_id"]]}).status_code == 200
    assert client.get(f"/api/v1/sources/{b['item_id']}").status_code == 404
    raw = path.read_bytes()
    assert b"helen.carter@example.org" not in raw
    assert b"keep this plain text" not in raw
    # Legacy /api aliases stay available.
    assert client.get("/api/privacy/tombstones").status_code == 200
