"""AI-09 audit viewer filters, disclosure stats, exports and replay detail."""

from __future__ import annotations

import csv
import io
import json
import sqlite3

import pytest
from starlette.testclient import TestClient

from qualix.db import Project
from qualix.services import (
    ai as ai_svc,
    audit,
    audit_export,
    coding,
    mcp,
    privacy,
    sources,
)
from qualix.web.app import create_app


def _add_manual(project, event_type, *, occurred_at, user_id=None,
                item_id=None, detail=None):
    with project.transaction():
        return audit.record_event(
            project, event_type, occurred_at=occurred_at, user_id=user_id,
            item_id=item_id, detail=detail or {})


def _seed_manual(project):
    _add_manual(project, "manual.alpha", occurred_at="2026-01-01T10:00:00Z",
                user_id="u1", item_id="i1", detail={"note": "needle one"})
    _add_manual(project, "manual.alpha", occurred_at="2026-01-02T10:00:00Z",
                user_id="u2", item_id="i2", detail={"note": "100%_literal"})
    _add_manual(project, "manual.beta", occurred_at="2026-01-03T10:00:00Z",
                user_id="u1", item_id="i1", detail={"note": "needle two"})
    _add_manual(project, "manual.gamma", occurred_at="2026-01-04T10:00:00Z",
                user_id="u3", item_id="i3", detail={"note": "other"})


def test_audit_query_filters_search_paging_and_validation(tmp_path):
    p = Project.create(tmp_path / "audit-query.qlx", "Audit query")
    try:
        _seed_manual(p)
        q = audit.query_events(p, event_types=["manual.alpha", "manual.beta"])
        assert q["total"] == 3
        assert [e["seq"] for e in q["events"]] == sorted(
            e["seq"] for e in q["events"])
        assert all(e["event_type"].startswith("manual.") for e in q["events"])
        assert isinstance(q["events"][0]["detail"], dict)
        assert q["filters"]["event_types"] == ["manual.alpha", "manual.beta"]

        assert audit.query_events(p, event_type="manual.beta")["total"] == 1
        assert audit.query_events(
            p, event_types=["manual.alpha"], user_id="u1",
            item_id="i1")["total"] == 1
        assert audit.query_events(
            p, event_types=["manual.alpha"], item_id="i2")["total"] == 1

        date_only = audit.query_events(
            p, event_types=["manual.alpha"], since="2026-01-02",
            until="2026-01-02")
        assert date_only["total"] == 1
        assert date_only["events"][0]["user_id"] == "u2"
        assert date_only["filters"]["since"] == "2026-01-02T00:00:00Z"
        assert date_only["filters"]["until"] == "2026-01-02T23:59:59Z"
        bounded = audit.query_events(
            p, event_types=["manual.alpha"],
            since="2026-01-02T10:00:00Z", until="2026-01-02T10:00:00Z")
        assert bounded["total"] == 1

        found = audit.query_events(p, search="NEEDLE")
        assert found["total"] == 2
        assert all("needle" in json.dumps(e["detail"]) for e in found["events"])
        literal = audit.query_events(p, search="100%_literal")
        assert literal["total"] == 1
        assert audit.query_events(p, search="100%_x")["total"] == 0
        by_event = audit.query_events(p, search="manual.gamma")
        assert by_event["total"] == 1
        assert audit.query_events(p, search="MANUAL.GAMMA")["total"] == 1
        _add_manual(p, "manual.unicode", occurred_at="2026-01-05T10:00:00Z",
                    detail={"name": "AmÉlie"})
        assert audit.query_events(p, search="AmÉlie")["total"] == 1
        assert audit.query_events(p, search="amélie")["total"] == 1

        desc = audit.query_events(
            p, event_types=["manual.alpha", "manual.beta"], order="desc")
        asc = audit.query_events(
            p, event_types=["manual.alpha", "manual.beta"], order="asc")
        assert [e["seq"] for e in desc["events"]] == list(
            reversed([e["seq"] for e in asc["events"]]))
        page = audit.query_events(
            p, event_types=["manual.alpha", "manual.beta"],
            limit=2, offset=1)
        assert page["total"] == 3 and page["returned"] == 2
        assert [e["seq"] for e in page["events"]] == [
            e["seq"] for e in asc["events"][1:3]]

        types = audit.event_types(p)
        by_name = {row["event_type"]: row["count"] for row in types}
        assert by_name["manual.alpha"] == 2 and by_name["manual.gamma"] == 1

        for kwargs in (
            {"limit": 0}, {"limit": 100001}, {"limit": True},
            {"offset": -1}, {"offset": 9223372036854775808},
            {"offset": audit.MAX_QUERY_OFFSET + 1},
            {"order": "up"}, {"since": "not-a-date"},
            {"since": "2026-1-1T00:00:00Z"},
            {"since": "2026-01-01T0:00:00Z"},
            {"since": "2026-01-01T00:00:00+00:00"},
            {"until": "2026-13-01"}, {"since": "2026-02-01",
                                      "until": "2026-01-01"},
            {"search": ""}, {"search": "x" * 201}, {"event_type": ""},
            {"event_types": "manual.alpha"}, {"event_types": [""]},
            {"user_id": ""}, {"item_id": 5},
        ):
            with pytest.raises(ValueError):
                audit.query_events(p, **kwargs)
    finally:
        p.close()


def test_audit_stats_disclosure_counts(tmp_path):
    p = Project.create(tmp_path / "audit-stats.qlx", "Audit stats")
    try:
        src = sources.add_text(p, "Doc", "I love fishing today.")
        code = coding.create_code(p, "Fishing")
        run = ai_svc.run_fake_suggestions(
            p, src["item_id"],
            suggestions=[{"code_name": "Fishing", "quote": "fishing",
                          "rationale": "activity", "confidence": 0.9}])
        ai_svc.confirm_suggestion(p, run["suggestions"][0]["id"])
        consent = privacy.create_consent(
            p, participant_code="SECRET-P01", participant_name="Secret Name",
            purposes=["analysis", "ai_processing"], source_ids=[src["item_id"]])
        mcp.update_policy(p, enabled=True, mode="read_only")
        token = mcp.create_token(p, "t", scopes=["read"])["token"]
        meta = mcp.authenticate_token(p, token)
        mcp.handle_message(p, {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "get_source",
                       "arguments": {"source_id": src["item_id"]}}},
            token_meta=meta)
        mcp.handle_message(p, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "create_code", "arguments": {"name": "Nope"}}},
            token_meta=meta)

        st = audit.stats(p)
        assert st["verification"]["ok"] is True
        assert st["events"]["total"] == st["verification"]["events"] >= 1
        assert st["events"]["first_seq"] == 1
        assert st["events"]["last_seq"] >= st["events"]["first_seq"]
        cats = {row["category"]: row["count"] for row in st["by_category"]}
        assert cats["ai"] >= 2 and cats["mcp"] >= 3 and cats["privacy"] >= 1
        types = {row["event_type"]: row["count"] for row in st["by_type"]}
        assert types["ai.run_completed"] == 1
        assert types["ai.suggestion_confirmed"] == 1
        assert st["ai"]["runs"] == 1
        assert st["ai"]["suggestions"] == 1
        assert st["ai"]["suggestion_statuses"]["confirmed"] == 1
        assert st["ai"]["ungrounded"] == 0
        assert st["ai"]["human_confirmed_only"] is True
        assert st["ai"]["providers"][0]["runs"] == 1
        assert st["mcp"]["tool_calls"] == 2
        assert st["mcp"]["tool_calls_ok"] == 1
        assert st["mcp"]["tool_calls_failed"] == 1
        assert st["mcp"]["permission_denied"] == 1
        assert st["mcp"]["tokens_created"] == 1
        assert st["privacy"]["consents"] == 1
        assert st["privacy"]["consent_statuses"]["granted"] == 1
        assert st["privacy"]["source_links"] == 1
        assert st["undo"]["undo"] >= 1
        blob = json.dumps(st, ensure_ascii=False)
        assert "SECRET-P01" not in blob
        assert "Secret Name" not in blob
        assert token not in blob
        assert "token_hash" not in blob
        assert "I love fishing" not in blob
        # Consent id is not a disclosure counter either.
        assert consent["id"] not in blob
    finally:
        p.close()


def test_audit_stats_mcp_redaction_permission_and_ai_history(tmp_path):
    p = Project.create(tmp_path / "audit-history.qlx", "Audit history")
    try:
        src = sources.add_text(p, "Doc", "I love fishing today.")
        coding.create_code(p, "Fishing")
        ai_svc.run_fake_suggestions(
            p, src["item_id"],
            suggestions=[{"code_name": "Fishing", "quote": "fishing",
                          "rationale": "activity", "confidence": 0.9}])
        assert audit.undo_last(p)["undone"] is True
        st = audit.stats(p)
        assert st["ai"]["runs"] == st["ai"]["runs_historical"] == 1
        assert st["ai"]["runs_retained"] == 0
        assert st["ai"]["suggestions_generated"] == 1
        assert st["ai"]["providers_source"] == "audit"
        assert st["ai"]["providers"][0]["provider"] == "fake"
        assert st["ai"]["providers"][0]["runs"] == 1

        mcp.update_policy(p, enabled=True, mode="read_only")
        token = mcp.create_token(p, "t", scopes=["read"])["token"]
        meta = mcp.authenticate_token(p, token)
        ok = mcp.handle_message(p, {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "get_source",
                       "arguments": {"source_id": src["item_id"]}}},
            token_meta=meta)
        assert ok["result"]["isError"] is False
        consent = privacy.create_consent(
            p, participant_code="SECRET-P02", purposes=["analysis"],
            source_ids=[src["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        st = audit.stats(p)
        # The successful read on the withdrawn source was redacted, not
        # reclassified as a failure.
        assert st["mcp"]["tool_calls"] == 1
        assert st["mcp"]["tool_calls_ok"] == 0
        assert st["mcp"]["tool_calls_failed"] == 0
        assert st["mcp"]["tool_calls_redacted"] == 1

        missing = mcp.handle_message(p, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "get_source",
                       "arguments": {"source_id": "permission denied"}}},
            token_meta=meta)
        assert missing["result"]["isError"] is True
        assert "not found" in missing["result"]["content"][0]["text"]
        st = audit.stats(p)
        assert st["mcp"]["permission_denied"] == 0
        assert st["mcp"]["tool_calls_failed"] == 1
        assert st["mcp"]["tool_calls_redacted"] == 1
        assert st["mcp"]["tool_calls"] == 2
    finally:
        p.close()


def test_audit_export_redacts_consent_identifiers(tmp_path):
    p = Project.create(tmp_path / "audit-redact.qlx", "Audit redact")
    try:
        src = sources.add_text(p, "Doc", "alpha")
        privacy.create_consent(
            p, participant_code="SECRET-P01", participant_name="Secret Name",
            contact="secret@example.com", notes="private note",
            purposes=["analysis", "ai_processing"], source_ids=[src["item_id"]])
        secrets = ("SECRET-P01", "Secret Name", "secret@example.com",
                   "private note")
        for fmt in ("json", "csv", "html", "md"):
            result = audit_export.build_audit_export(
                p, fmt, generated_at="2026-05-01T12:00:00Z")
            text = result.data.decode("utf-8")
            for secret in secrets:
                assert secret not in text, (fmt, secret)
            assert "[redacted]" in text, fmt
        # The search term itself must not leak through export filter metadata.
        for fmt in ("json", "csv", "html", "md"):
            result = audit_export.build_audit_export(
                p, fmt, search="SECRET-P01",
                generated_at="2026-05-01T12:00:00Z")
            text = result.data.decode("utf-8")
            for secret in secrets:
                assert secret not in text, (fmt, "search", secret)
            assert result.filters["search"] == "[redacted]"
            assert result.returned >= 1
        payload = json.loads(audit_export.build_audit_export(
            p, "json", generated_at="2026-05-01T12:00:00Z").data)
        assert payload["redaction"]["policy"] == "sensitive-fields-redacted"
        assert set(payload["redaction"]["fields"]) == {
            "participant_code", "participant_name", "contact", "notes"}
        consent_event = next(
            e for e in payload["events"]
            if e["event_type"] == "privacy.consent_created")
        assert consent_event["detail"]["participant_code"] == "[redacted]"
        # The underlying audit event itself remains unchanged in the DB.
        raw = p.query_one(
            "SELECT detail FROM event_log "
            "WHERE event_type = 'privacy.consent_created'")
        assert "SECRET-P01" in raw["detail"]
    finally:
        p.close()


def test_audit_export_uses_single_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "audit-snapshot.qlx"
    p = Project.create(path, "Audit snapshot")
    try:
        _seed_manual(p)
        baseline = audit.query_events(p)["total"]
        assert baseline >= 4
        orig_verify = audit.verify_chain
        state = {"wrote": False}

        def write_then_verify(project):
            if not state["wrote"]:
                state["wrote"] = True
                conn = sqlite3.connect(path, timeout=5)
                try:
                    last = conn.execute(
                        "SELECT seq, hash FROM event_log "
                        "ORDER BY seq DESC LIMIT 1").fetchone()
                    seq = int(last[0]) + 1
                    prev = last[1]
                    at = "2026-02-01T00:00:00Z"
                    detail = audit.canonical_detail({"x": 1})
                    h = audit.chain_hash(
                        prev, seq, at, None, "manual.concurrent", None, detail)
                    conn.execute(
                        "INSERT INTO event_log (id, seq, occurred_at, "
                        "user_id, event_type, item_id, detail, prev_hash, hash) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        ("concurrent-id", seq, at, None, "manual.concurrent",
                         None, detail, prev, h))
                    conn.commit()
                finally:
                    conn.close()
            return orig_verify(project)

        monkeypatch.setattr(audit, "verify_chain", write_then_verify)
        result = audit_export.build_audit_export(
            p, "json", generated_at="2026-05-01T12:00:00Z")
        data = json.loads(result.data)
        assert result.total == baseline
        assert data["total"] == baseline
        assert data["returned"] == baseline
        assert data["verification"]["events"] == baseline
        assert data["verification"]["ok"] is True
        assert data["disclosure"]["events"]["total"] == baseline
        assert all(e["event_type"] != "manual.concurrent"
                   for e in data["events"])
        conn = sqlite3.connect(path)
        try:
            assert conn.execute(
                "SELECT COUNT(*) FROM event_log").fetchone()[0] == baseline + 1
        finally:
            conn.close()
    finally:
        p.close()


def test_audit_query_and_stats_each_use_one_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "audit-read-snapshot.qlx"
    p = Project.create(path, "Audit read snapshot")
    try:
        _seed_manual(p)
        baseline = audit.query_events(p)["total"]
        state = {"writes": 0}

        def append_concurrent() -> None:
            state["writes"] += 1
            conn = sqlite3.connect(path, timeout=5)
            try:
                last = conn.execute(
                    "SELECT seq, hash FROM event_log "
                    "ORDER BY seq DESC LIMIT 1").fetchone()
                seq = int(last[0]) + 1
                prev = last[1]
                at = f"2026-02-0{state['writes']}T00:00:00Z"
                detail = audit.canonical_detail({"n": state["writes"]})
                h = audit.chain_hash(
                    prev, seq, at, None, "manual.concurrent", None, detail)
                conn.execute(
                    "INSERT INTO event_log (id, seq, occurred_at, user_id, "
                    "event_type, item_id, detail, prev_hash, hash) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (f"concurrent-{state['writes']}", seq, at, None,
                     "manual.concurrent", None, detail, prev, h))
                conn.commit()
            finally:
                conn.close()

        # 1. query_events: count and page must come from the same snapshot.
        orig_scalar = p.scalar

        def scalar_hook(sql, params=()):
            value = orig_scalar(sql, params)
            if "COUNT(*) FROM event_log" in sql and state["writes"] == 0:
                append_concurrent()
            return value

        monkeypatch.setattr(p, "scalar", scalar_hook)
        res = audit.query_events(p)
        monkeypatch.setattr(p, "scalar", orig_scalar)
        assert res["total"] == baseline
        assert res["returned"] == baseline
        assert len(res["events"]) == baseline
        assert all(e["event_type"] != "manual.concurrent"
                   for e in res["events"])

        # 2. stats: counts and chain verification must share one snapshot.
        baseline2 = audit.query_events(p)["total"]
        assert baseline2 == baseline + 1
        orig_verify = audit.verify_chain

        def verify_then_write(project):
            if state["writes"] == 1:
                append_concurrent()
            return orig_verify(project)

        monkeypatch.setattr(audit, "verify_chain", verify_then_write)
        st = audit.stats(p)
        assert st["events"]["total"] == baseline2
        assert st["verification"]["events"] == baseline2
        assert st["verification"]["ok"] is True
        assert state["writes"] == 2
    finally:
        p.close()


def test_audit_stats_flags_redacted_ai_history(tmp_path):
    p = Project.create(tmp_path / "audit-ai-history.qlx", "AI history")
    try:
        src1 = sources.add_text(p, "One", "I love fishing.")
        src2 = sources.add_text(p, "Two", "I also love fishing.")
        coding.create_code(p, "Fishing")
        for src in (src1, src2):
            ai_svc.run_fake_suggestions(
                p, src["item_id"],
                suggestions=[{"code_name": "Fishing", "quote": "fishing",
                              "rationale": "activity", "confidence": 0.9}])
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis", "ai_processing"],
            source_ids=[src1["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        st = audit.stats(p)
        ai = st["ai"]
        assert ai["runs_historical"] == 2
        assert ai["runs_retained"] == 1
        assert ai["runs_historical_redacted"] == 1
        assert ai["historical_incomplete"] is True
        assert ai["suggestions_generated_complete"] is False
        assert ai["providers_complete"] is False
        assert ai["providers_unknown_runs"] == 1
        assert ai["suggestions_generated"] == 1
        assert sum(row["runs"] for row in ai["providers"]) == 1
    finally:
        p.close()


def test_audit_export_json_deterministic_and_filtered(tmp_path):
    p = Project.create(tmp_path / "audit-json.qlx", "Audit JSON")
    try:
        _seed_manual(p)
        full = audit_export.build_audit_export(
            p, "json", generated_at="2026-05-01T12:00:00Z")
        parsed = json.loads(full.data)
        assert parsed["export"] == "qualix-audit"
        assert parsed["version"] == 1
        assert parsed["generated_at"] == "2026-05-01T12:00:00Z"
        assert parsed["project"]["title"] == "Audit JSON"
        assert parsed["verification"]["ok"] is True
        assert parsed["verification"]["events"] == parsed["disclosure"][
            "events"]["total"]
        assert parsed["total"] == parsed["returned"] == len(parsed["events"])
        assert full.verification_ok is True
        assert full.filename == "qualix-audit-20260501T120000Z.json"

        filtered = audit_export.build_audit_export(
            p, "json", event_types=["manual.alpha"], search="needle",
            order="desc", generated_at="2026-05-01T12:00:00Z")
        data = json.loads(filtered.data)
        assert data["total"] == 1
        assert len(data["events"]) == 1
        assert data["events"][0]["event_type"] == "manual.alpha"
        assert data["filters"]["event_types"] == ["manual.alpha"]
        assert data["filters"]["search"] == "[redacted]"
        assert filtered.filters["search"] == "[redacted]"
        assert data["redaction"]["filters"] == "search term redacted"
        assert data["order"] == "desc"
        assert data["scope"]["filtered"] is True
        # Chain verification still covers the full log, not only matched rows.
        assert data["verification"]["events"] == parsed["verification"]["events"]
        assert data["disclosure"]["events"]["total"] == parsed["disclosure"][
            "events"]["total"]
        same = audit_export.build_audit_export(
            p, "json", event_types=["manual.alpha"], search="needle",
            order="desc", generated_at="2026-05-01T12:00:00Z")
        assert same.data == filtered.data
        later = audit_export.build_audit_export(
            p, "json", generated_at="2026-05-02T12:00:00Z")
        assert later.filename != full.filename
        assert json.loads(later.data)["generated_at"] != parsed["generated_at"]
    finally:
        p.close()


def test_audit_export_csv_formula_safety_and_roundtrip(tmp_path):
    p = Project.create(tmp_path / "audit-csv.qlx", "Audit CSV")
    try:
        _add_manual(p, "=CMD()", occurred_at="2026-01-01T00:00:00Z",
                    user_id="=user", item_id="@item",
                    detail={"multiline": "line1\nline2",
                            "quote": 'he said "hi"'})
        _add_manual(p, "manual.safe", occurred_at="2026-01-02T00:00:00Z",
                    user_id="u1", detail={"n": 1})
        result = audit_export.build_audit_export(
            p, "csv", generated_at="2026-05-01T12:00:00Z")
        assert result.media_type == "text/csv; charset=utf-8"
        assert result.filename.endswith(".csv")
        text = result.data.decode("utf-8")
        assert "\r\n" in text
        rows = list(csv.reader(io.StringIO(text, newline="")))
        header = rows[0]
        assert header == [
            "seq", "occurred_at", "user_id", "event_type", "item_id",
            "command_status", "detail", "prev_hash", "hash"]
        assert len(rows) == 1 + result.total
        danger = next(r for r in rows[1:] if "CMD" in r[3])
        assert danger[3] == "'=CMD()"
        assert danger[2] == "'=user"
        assert danger[4] == "'@item"
        detail = json.loads(danger[6])
        assert detail["multiline"] == "line1\nline2"
        assert all(len(r) == len(header) for r in rows)
        assert "=CMD()" not in text.replace("'=CMD()", "")
    finally:
        p.close()


def test_audit_export_html_markdown_escape_and_summary(tmp_path):
    p = Project.create(tmp_path / "audit-html.qlx", "<script>title</script>")
    try:
        _add_manual(
            p, "manual.unsafe", occurred_at="2026-01-01T00:00:00Z",
            user_id='"><script>alert(1)</script>',
            item_id="item|pipe",
            detail="a|b\nc <img src=x onerror=alert(1)>")
        html_res = audit_export.build_audit_export(
            p, "html", generated_at="2026-05-01T12:00:00Z")
        html_text = html_res.data.decode("utf-8")
        assert html_res.media_type == "text/html; charset=utf-8"
        assert html_res.filename.endswith(".html")
        assert "<script" not in html_text.lower()
        assert "&lt;script&gt;title&lt;/script&gt;" in html_text
        assert "&lt;img src=x onerror=alert(1)&gt;" in html_text
        assert "&lt;script&gt;alert(1)" in html_text
        assert "VALID" in html_text and "@media print" in html_text
        assert "Disclosure summary" in html_text
        assert "manual.unsafe" in html_text
        assert "http://" not in html_text and "https://" not in html_text

        md_res = audit_export.build_audit_export(
            p, "markdown", generated_at="2026-05-01T12:00:00Z")
        md = md_res.data.decode("utf-8")
        assert md_res.format == "md" and md_res.filename.endswith(".md")
        assert "# qualix audit log" in md
        assert "Hash chain: **VALID**" in md
        assert "a\\|b<br>c" in md
        assert "item\\|pipe" in md
        row_lines = [line for line in md.splitlines() if line.startswith("| ")]
        # Every table row stays on one line despite embedded newlines.
        assert any("manual.unsafe" in line for line in row_lines)
        assert "&lt;img src=x onerror=alert(1)&gt;" in md
    finally:
        p.close()


def test_audit_export_validation_limits_and_formats(tmp_path):
    p = Project.create(tmp_path / "audit-limits.qlx", "Audit limits")
    try:
        _seed_manual(p)
        formats = audit_export.available_formats()
        assert [f["format"] for f in formats] == ["json", "csv", "html", "md"]
        assert audit_export.normalize_format("htm") == "html"
        assert audit_export.normalize_format("markdown") == "md"
        with pytest.raises(ValueError):
            audit_export.build_audit_export(p, "pdf")
        with pytest.raises(ValueError):
            audit_export.build_audit_export(p, "")
        for bad_ts in (
            "yesterday", "2026-1-11T00:00:00Z", "2026-11-1T00:00:00Z",
            "2026-05-01T00:00:00+00:00", "2026-05-01T00:00:00",
        ):
            with pytest.raises(ValueError):
                audit_export.build_audit_export(
                    p, "json", generated_at=bad_ts)
        with pytest.raises(ValueError):
            audit_export.build_audit_export(p, "json", max_events=1)
        with pytest.raises(ValueError):
            audit_export.build_audit_export(p, "json", max_events=True)
        with pytest.raises(ValueError):
            audit_export.build_audit_export(p, "json", order="up")
    finally:
        p.close()


def test_audit_api_filters_stats_event_types_and_strict_params(tmp_path):
    path = tmp_path / "audit-api.qlx"
    p = Project.create(path, "Audit API")
    try:
        _seed_manual(p)
    finally:
        p.close()
    client = TestClient(create_app(path))
    res = client.get(
        "/api/v1/audit?types=manual.alpha,manual.beta&limit=2&offset=1"
        "&order=desc&search=needle")
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 2
    assert body["limit"] == 2 and body["offset"] == 1
    assert body["order"] == "desc"
    assert body["filters"]["event_types"] == ["manual.alpha", "manual.beta"]
    assert len(body["events"]) == 1
    assert body["events"][0]["detail"]["note"] == "needle one"
    assert "stack" in body
    legacy = client.get("/api/audit?limit=1")
    assert legacy.status_code == 200 and len(legacy.json()["events"]) == 1
    for qs in (
        "?unknown=1", "?limit=1&limit=2", "?type=", "?types=",
        "?types=manual.alpha,", "?limit=0", "?limit=1001", "?limit=x",
        "?offset=-1", "?offset=9223372036854775808", "?order=up",
        "?since=bad", "?since=2026-1-1T00:00:00Z", "?search=",
    ):
        res = client.get("/api/v1/audit" + qs)
        assert res.status_code == 400, qs

    stats = client.get("/api/v1/audit/stats")
    assert stats.status_code == 200
    st = stats.json()
    assert st["verification"]["ok"] is True
    assert st["events"]["total"] >= 4
    assert client.get("/api/v1/audit/stats?x=1").status_code == 400
    types = client.get("/api/v1/audit/event-types")
    assert types.status_code == 200
    names = {row["event_type"] for row in types.json()["event_types"]}
    assert {"manual.alpha", "manual.beta", "manual.gamma"} <= names
    assert client.get("/api/v1/audit/event-types?x=1").status_code == 400


def test_audit_export_api_headers_filters_and_openapi(tmp_path):
    path = tmp_path / "audit-export-api.qlx"
    p = Project.create(path, "Audit Export API")
    try:
        _seed_manual(p)
    finally:
        p.close()
    client = TestClient(create_app(path))
    csv_res = client.get(
        "/api/v1/audit/export?format=csv&types=manual.alpha&search=needle"
        "&order=desc")
    assert csv_res.status_code == 200
    assert csv_res.headers["content-type"].startswith("text/csv")
    assert csv_res.headers["cache-control"] == "no-store"
    assert csv_res.headers["x-content-type-options"] == "nosniff"
    assert "attachment; filename=\"qualix-audit-" in csv_res.headers[
        "content-disposition"]
    rows = list(csv.reader(io.StringIO(csv_res.text, newline="")))
    assert len(rows) == 2  # header + one matching event
    assert rows[1][3] in ("manual.alpha", "'manual.alpha")

    default = client.get("/api/v1/audit/export?types=manual.beta")
    assert default.status_code == 200
    assert default.headers["content-type"].startswith("application/json")
    payload = default.json()
    assert payload["total"] == 1
    assert payload["verification"]["ok"] is True
    assert payload["events"][0]["event_type"] == "manual.beta"

    md = client.get("/api/v1/audit/export?format=markdown&types=manual.beta")
    assert md.status_code == 200
    assert md.headers["content-type"].startswith("text/markdown")
    assert "# qualix audit log" in md.text
    html_res = client.get("/api/v1/audit/export?format=html&types=manual.beta")
    assert html_res.status_code == 200
    assert html_res.headers["content-type"].startswith("text/html")
    assert "qualix audit log" in html_res.text
    legacy = client.get("/api/audit/export?format=json&types=manual.beta")
    assert legacy.status_code == 200 and legacy.json()["total"] == 1

    for qs in (
        "?format=pdf", "?format=", "?format=json&format=csv", "?bad=1",
        "?since=bad", "?types=", "?order=up", "?limit=1",
    ):
        res = client.get("/api/v1/audit/export" + qs)
        assert res.status_code == 400, qs
        assert res.headers["cache-control"] == "no-store"
        assert res.headers["x-content-type-options"] == "nosniff"

    spec = client.get("/api/v1/openapi.json").json()
    op = spec["paths"]["/api/v1/audit/export"]["get"]
    assert op["parameters"][0]["name"] == "format"
    assert set(op["responses"]["200"]["content"]) == {
        "application/json", "text/csv", "text/html", "text/markdown"}
    assert "400" in op["responses"]
    audit_op = spec["paths"]["/api/v1/audit"]["get"]
    audit_params = {p["name"] for p in audit_op["parameters"]}
    assert {"types", "since", "until", "order", "limit", "offset"} <= audit_params


def test_audit_export_api_v3_project_not_migrated(tmp_path):
    path = tmp_path / "audit-v3.qlx"
    p = Project.create(path, "Audit v3")
    _seed_manual(p)
    p.close()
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
    client = TestClient(create_app(path))
    res = client.get("/api/v1/audit/export?format=csv")
    assert res.status_code == 409
    assert "needs migration" in res.json()["error"]
    assert res.headers["cache-control"] == "no-store"
    assert not (tmp_path / "audit-v3.qlx.v3.bak").exists()
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    finally:
        conn.close()


def test_ai_run_detail_and_replay_endpoint(tmp_path):
    path = tmp_path / "audit-ai-run.qlx"
    p = Project.create(path, "AI run detail")
    src = sources.add_text(p, "Doc", "I love fishing today.")
    code = coding.create_code(p, "Fishing")
    run = ai_svc.run_fake_suggestions(
        p, src["item_id"],
        suggestions=[{"code_name": "Fishing", "quote": "fishing",
                      "rationale": "activity", "confidence": 0.9}],
        prompt_name="coding", prompt_template="Focus on activities.")
    run_id = run["run"]["id"]
    src2 = sources.add_text(p, "Doc 2", "We also love fishing here.")
    run2 = ai_svc.run_fake_suggestions(
        p, src2["item_id"],
        suggestions=[{"code_name": "Fishing", "quote": "fishing",
                      "rationale": "activity", "confidence": 0.9}],
        prompt_name="coding", prompt_template="Focus on activities.")
    run_id2 = run2["run"]["id"]
    with p.transaction():
        # Simulate a legacy run created before hash-scope markers existed.
        p.execute("UPDATE ai_runs SET params = '{}' WHERE id = ?", (run_id,))
    p.close()
    client = TestClient(create_app(path))
    res = client.get(f"/api/v1/ai/runs/{run_id}")
    assert res.status_code == 200
    body = res.json()
    assert body["run"]["id"] == run_id
    assert len(body["suggestions"]) == 1
    assert body["suggestions"][0]["status"] == "suggested"
    replay = body["replay"]
    assert replay["provider"] == "fake"
    assert replay["prompt_name"] == "coding"
    assert len(replay["prompt_hash"]) == 64
    assert replay["effective_prompt_hash"] is None
    assert replay["hash_scope_known"] is False
    assert "legacy" in replay["hash_scope"].lower()
    assert replay["hash_covers_source"] is None
    assert replay["output"]
    assert "non-binding" in replay["note"]
    # Current fake runs hash the effective messages, so different sources
    # produce different stored hashes even with an identical template.
    other = client.get(f"/api/v1/ai/runs/{run_id2}").json()["replay"]
    assert other["prompt_hash"] != replay["prompt_hash"]
    assert other["effective_prompt_hash"] == other["prompt_hash"]
    assert other["hash_scope_known"] is True
    assert other["hash_covers_source"] is True
    assert "effective messages" in other["hash_scope"]
    assert client.get("/api/v1/ai/runs/missing").status_code == 404
    assert client.get(f"/api/ai/runs/{run_id}").status_code == 200
    assert "get" in client.get("/api/v1/openapi.json").json()["paths"][
        "/api/v1/ai/runs/{run_id}"]


def test_audit_api_stack_is_from_same_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "audit-stack-snap.qlx"
    p = Project.create(path, "Audit stack snapshot")
    src = sources.add_text(p, "Doc", "alpha beta")
    code = coding.create_code(p, "C")
    coding.code_span(p, code["id"], src["item_id"], 0, 5)
    p.close()
    client = TestClient(create_app(path))
    orig_stack = audit.undo_stack
    state = {"done": False}

    def stack_then_commit_undo(project):
        if not state["done"]:
            state["done"] = True
            conn = sqlite3.connect(path, timeout=5)
            try:
                row = conn.execute(
                    "SELECT id FROM command_journal WHERE status='applied' "
                    "ORDER BY seq DESC LIMIT 1").fetchone()
                assert row is not None
                conn.execute(
                    "UPDATE command_journal SET status='undone', "
                    "undoing_seq=1 WHERE id = ?", (row[0],))
                conn.commit()
            finally:
                conn.close()
        return orig_stack(project)

    monkeypatch.setattr(audit, "undo_stack", stack_then_commit_undo)
    res = client.get("/api/v1/audit?limit=20")
    assert res.status_code == 200
    stack = res.json()["stack"]
    # Snapshot still sees the command as applied (not undo=1/redo=1 mix).
    assert stack["undo"] >= 1
    assert stack["redo"] == 0
    monkeypatch.setattr(audit, "undo_stack", orig_stack)
    after = client.get("/api/v1/audit?limit=20").json()["stack"]
    assert after["undo"] == stack["undo"] - 1
    assert after["redo"] == 1


def test_ai_run_detail_uses_single_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "audit-run-snap.qlx"
    p = Project.create(path, "Run snapshot")
    src = sources.add_text(p, "Doc", "I love fishing.")
    coding.create_code(p, "Fishing")
    run = ai_svc.run_fake_suggestions(
        p, src["item_id"],
        suggestions=[{"code_name": "Fishing", "quote": "fishing",
                      "rationale": "activity", "confidence": 0.9}])
    run_id = run["run"]["id"]
    p.close()
    client = TestClient(create_app(path))
    orig_list = ai_svc.list_suggestions
    state = {"done": False}

    def list_then_delete(project, **kwargs):
        if not state["done"]:
            state["done"] = True
            conn = sqlite3.connect(path, timeout=5)
            try:
                conn.execute(
                    "DELETE FROM ai_suggestions WHERE run_id = ?", (run_id,))
                conn.execute("DELETE FROM ai_runs WHERE id = ?", (run_id,))
                conn.commit()
            finally:
                conn.close()
        return orig_list(project, **kwargs)

    monkeypatch.setattr(ai_svc, "list_suggestions", list_then_delete)
    res = client.get(f"/api/v1/ai/runs/{run_id}")
    assert res.status_code == 200
    body = res.json()
    assert body["run"]["id"] == run_id
    assert len(body["suggestions"]) == 1
    monkeypatch.setattr(ai_svc, "list_suggestions", orig_list)
    assert client.get(f"/api/v1/ai/runs/{run_id}").status_code == 404


def test_ai_run_replay_marks_fallback_hash_template_only(tmp_path, monkeypatch):
    class MutatingOfflineProvider:
        name = "local-rules"
        offline_only = True

        def __init__(self):
            self.last_usage = {}
            self.last_cost_usd = 0.0

        def suggest(self, context):
            # Mutating the provider-visible context must not corrupt the
            # recorded effective-message hash or replay parameters.
            context["codebook"] = {"tampered"}
            context["params"].setdefault("rules", {})["threshold"] = 0.8
            # A malicious/offline provider cannot override the recorded hash.
            self.last_prompt_hash = "f" * 64
            return []

    path = tmp_path / "audit-run-fallback.qlx"
    p = Project.create(path, "Run fallback")
    try:
        s1 = sources.add_text(p, "One", "first source body")
        s2 = sources.add_text(p, "Two", "second source body")
        coding.create_code(p, "C")
        ids = []
        for src in (s1, s2):
            res = ai_svc.run_fake_suggestions(
                p, src["item_id"], provider=MutatingOfflineProvider(),
                prompt_name="coding", prompt_template="Same template.",
                params={"rules": {"threshold": 0.5}})
            ids.append(res["run"]["id"])
            assert res["run"]["params"]["rules"]["threshold"] == 0.5
            assert "_qualix_prompt_hash_scope" not in res["run"]["params"]
        p.close()

        client = TestClient(create_app(path))
        listed = client.get("/api/v1/ai/runs").json()
        assert "_qualix_prompt_hash_scope" not in json.dumps(listed)
        r1 = client.get(f"/api/v1/ai/runs/{ids[0]}").json()["replay"]
        r2 = client.get(f"/api/v1/ai/runs/{ids[1]}").json()["replay"]
        # Provider-side mutation cannot make different sources share a hash
        # or produce a false template-only fallback.
        assert r1["prompt_hash"] != r2["prompt_hash"]
        for replay in (r1, r2):
            assert replay["effective_prompt_hash"] == replay["prompt_hash"]
            assert replay["hash_scope_known"] is True
            assert replay["hash_covers_source"] is True
            assert replay["params"]["rules"]["threshold"] == 0.5
            assert "_qualix_prompt_hash_scope" not in replay["params"]

        # Force the genuine serialization-failure fallback path.
        p = Project.open(path)
        try:
            def broken(_context):
                raise ValueError("cannot serialize messages")

            monkeypatch.setattr(ai_svc.provider_svc, "build_messages", broken)
            res = ai_svc.run_fake_suggestions(
                p, s1["item_id"], provider=MutatingOfflineProvider(),
                prompt_name="coding", prompt_template="Same template.",
                params={"rules": {"threshold": 0.5}})
            fallback_id = res["run"]["id"]
        finally:
            p.close()
        replay = client.get(
            f"/api/v1/ai/runs/{fallback_id}").json()["replay"]
        assert replay["effective_prompt_hash"] is None
        assert replay["hash_scope_known"] is True
        assert replay["hash_covers_source"] is False
        assert "template/name-only" in replay["hash_scope"]
        assert "NOT covered" in replay["hash_scope"]
    finally:
        try:
            p.close()
        except Exception:
            pass


def test_offline_provider_codebook_mutation_cannot_corrupt_validation(tmp_path):
    class SwappingProvider:
        name = "swapper"
        offline_only = True

        def __init__(self):
            self.last_usage = {}
            self.last_cost_usd = 0.0

        def suggest(self, context):
            cb = context["codebook"]
            assert len(cb) >= 2
            cb[0]["id"], cb[1]["id"] = cb[1]["id"], cb[0]["id"]
            return [{"code_name": "Alpha", "quote": "alpha",
                     "rationale": "r", "confidence": 0.5}]

    p = Project.create(tmp_path / "audit-codebook-swap.qlx", "Swap")
    try:
        src = sources.add_text(p, "Doc", "alpha beta")
        alpha = coding.create_code(p, "Alpha")
        beta = coding.create_code(p, "Beta")
        res = ai_svc.run_fake_suggestions(
            p, src["item_id"], provider=SwappingProvider(),
            prompt_name="coding", prompt_template="Same template.")
        suggestion = res["suggestions"][0]
        assert suggestion["code_id"] == alpha["id"]
        assert suggestion["code_id"] != beta["id"]
        assert suggestion["quote"] == "alpha"
    finally:
        p.close()


def test_reserved_params_rejected_and_public_replay_reproducible(tmp_path):
    path = tmp_path / "audit-reserved-params.qlx"
    p = Project.create(path, "Reserved params")
    src = sources.add_text(p, "Doc", "alpha beta")
    coding.create_code(p, "Alpha")
    p.close()
    client = TestClient(create_app(path))
    body = {
        "source_id": src["item_id"],
        "suggestions": [{"code_name": "Alpha", "quote": "alpha",
                         "rationale": "r", "confidence": 0.5}],
        "prompt_name": "coding", "prompt_template": "Same template.",
        "params": {"rules": {"threshold": 0.5},
                   "_qualix_prompt_hash_scope": "effective_messages"},
    }
    bad = client.post("/api/v1/ai/runs", json=body)
    assert bad.status_code == 400
    assert "reserved" in bad.json()["error"]
    body["params"] = {"rules": {"threshold": 0.5}}
    first = client.post("/api/v1/ai/runs", json=body)
    assert first.status_code == 200, first.text
    run1 = first.json()["run"]
    assert run1["params"] == {"rules": {"threshold": 0.5}}
    assert "_qualix_prompt_hash_scope" not in json.dumps(run1)
    # Resubmitting the public replay params against the unchanged project
    # reproduces the same effective prompt hash.
    second = client.post("/api/v1/ai/runs", json={
        **body, "params": run1["params"]})
    assert second.status_code == 200, second.text
    assert second.json()["run"]["prompt_hash"] == run1["prompt_hash"]


def test_audit_cli_filters_stats_export_and_protection(tmp_path):
    from typer.testing import CliRunner

    from qualix.cli import app as cli_app

    path = tmp_path / "audit-cli.qlx"
    p = Project.create(path, "Audit CLI")
    _seed_manual(p)
    p.close()
    runner = CliRunner()
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "audit-log",
        "--type", "manual.alpha", "--type", "manual.beta",
        "--search", "needle", "--order", "desc", "--limit", "1"])
    assert res.exit_code == 0, res.output
    events = json.loads(res.output)
    assert len(events) == 1
    assert events[0]["event_type"] == "manual.beta"
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "audit-log", "--since", "bad"])
    assert res.exit_code == 1 and "error" in res.output

    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "audit-stats"])
    assert res.exit_code == 0, res.output
    st = json.loads(res.output)
    assert st["verification"]["ok"] is True
    assert st["events"]["total"] >= 4

    out_csv = tmp_path / "audit.csv"
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "audit-export",
        "--format", "csv", "--out", str(out_csv),
        "--type", "manual.alpha", "--since", "2026-01-02",
        "--until", "2026-01-02"])
    assert res.exit_code == 0, res.output
    summary = json.loads(res.output)
    assert summary["written"] == str(out_csv)
    assert summary["format"] == "csv"
    assert summary["total"] == summary["events"] == 1
    assert summary["verification_ok"] is True
    rows = list(csv.reader(io.StringIO(
        out_csv.read_text(encoding="utf-8"), newline="")))
    assert len(rows) == 2 and rows[1][2] == "u2"

    out_html = tmp_path / "audit.html"
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "audit-export",
        "--format", "html", "--out", str(out_html)])
    assert res.exit_code == 0, res.output
    summary = json.loads(res.output)
    assert summary["total"] == 4 and summary["verification_ok"] is True
    assert "qualix audit log" in out_html.read_text(encoding="utf-8")

    # Output path protection: never overwrite the project or its sidecars.
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "audit-export",
        "--format", "json", "--out", str(path)])
    assert res.exit_code == 1
    assert "refusing to overwrite" in res.output
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "audit-export",
        "--format", "pdf", "--out", str(tmp_path / "x.pdf")])
    assert res.exit_code == 1
    assert "format" in res.output
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "audit-export",
        "--format", "json", "--out", str(tmp_path / "x.json"),
        "--order", "up"])
    assert res.exit_code == 1


def test_audit_cli_inspection_on_v3_never_migrates(tmp_path):
    from typer.testing import CliRunner

    from qualix.cli import app as cli_app

    path = tmp_path / "audit-cli-v3.qlx"
    p = Project.create(path, "Audit CLI v3")
    _seed_manual(p)
    p.close()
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
    runner = CliRunner()
    out_path = tmp_path / "v3-export.json"
    commands = [
        ["audit-log"],
        ["audit-stats"],
        ["audit-verify"],
        ["audit-export", "--format", "json", "--out", str(out_path)],
    ]
    for command in commands:
        res = runner.invoke(
            cli_app, ["--project", str(path), "--json", *command])
        assert res.exit_code == 1, (command, res.output)
        assert "needs migration" in res.output, command
    assert not out_path.exists()
    assert not (tmp_path / "audit-cli-v3.qlx.v3.bak").exists()
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
        assert conn.execute(
            "SELECT COUNT(*) FROM event_log").fetchone()[0] >= 4
    finally:
        conn.close()