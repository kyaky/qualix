"""AI-11 AI quality evaluation and benchmark bench."""

from __future__ import annotations

import copy
import json
import sqlite3
from pathlib import Path

from starlette.testclient import TestClient

from qualix.db import Project
from qualix.services import ai_eval, audit, coding, sources
from qualix.web.app import create_app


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


def test_benchmark_report_passes_all_checks_and_is_deterministic():
    report = ai_eval.benchmark()
    assert report["ok"] is True
    assert report["benchmark"] == "qualix-ai-11"
    assert report["failures"] == []
    assert report["fixtures_declared"] == len(ai_eval.FIXTURES) >= 5
    checks = report["checks"]
    assert all(checks.values()), checks
    for key in (
        "grounding_perfect", "grounding_metrics_defined",
        "zero_unconfirmed_writes", "all_references_confirmed",
        "fabricated_batches_rejected", "mixed_batches_rejected",
        "all_suggestions_match", "all_runs_grounded",
        "all_confirmed_valid", "prompt_regression_passed",
        "permission_gating_ok", "audit_chain_ok",
        "audit_events_match_expected", "withdrawal_purge_ok",
    ):
        assert checks[key] is True, key
    g = report["grounding"]
    assert g["precision"] == 1.0 and g["recall"] == 1.0
    assert g["fabricated_total"] > 0
    assert g["fabricated_detected"] == g["fabricated_total"]
    assert g["fabricated_grounded"] == 0
    assert g["span_errors"] == []
    fr = report["fake_run"]
    assert fr["unconfirmed_writes"] == 0
    assert fr["runs"] == len(ai_eval.FIXTURES)
    assert fr["suggestions_expected"] == fr["suggestions_returned"]
    assert fr["suggestions_match"] is True
    assert fr["fabricated_batches_expected"] == len(ai_eval.FIXTURES)
    assert fr["fabricated_batches"] == len(ai_eval.FIXTURES)
    assert fr["fabricated_batches_rejected"] == len(ai_eval.FIXTURES)
    assert fr["mixed_batches_expected"] == 4
    assert fr["mixed_batches_rejected"] == 4
    assert fr["confirmed"] == fr["confirmed_expected"] == 4
    prompt = report["prompt_regression"]
    assert prompt["all_passed"] is True
    assert prompt["cases"] == len(ai_eval.PROMPT_GOLDEN) == 3
    assert set(ai_eval.PROMPT_MESSAGE_GOLDEN) == set(ai_eval.PROMPT_GOLDEN)
    assert all(row["passed"] for row in prompt["results"])
    for row in prompt["results"]:
        assert row["roles_ok"] is True
        assert row["structure_ok"] is True
        assert row["message_structure_hash"] == row["expected_structure_hash"]
        assert len(row["message_structure_hash"]) == 64
    gov = report["governance"]["checks"]
    assert gov["consent_pending_blocked"] is True
    assert gov["consent_granted_allowed"] is True
    assert gov["preview_pending_blocked"] is True
    assert gov["preview_granted_allowed"] is True
    assert gov["ai_run_completed_events"] == len(ai_eval.FIXTURES)
    assert gov["ai_confirmed_events"] == 4
    assert gov["audit_events_match_expected"] is True
    assert gov["withdrawn_run_removed"] is True
    assert gov["withdrawn_suggestion_removed"] is True
    assert gov["withdrawn_reference_removed"] is True
    assert gov["withdrawal_vacuumed"] is True
    assert gov["withdrawal_cleanup_ok"] is True
    assert gov["ai_audit_events"] > 0
    perf = report["performance"]
    assert perf["total_cost_usd"] == 0.0
    assert perf["total_latency_ms"] >= 0
    assert perf["provider"].startswith("fake")
    assert len(report["fixtures"]) == len(ai_eval.FIXTURES)
    for row in report["fixtures"]:
        assert row["all_grounded"] is True
        assert row["initially_suggested"] is True
        assert row["suggestions_match"] is True
        assert row["suggestions"] == row["expected_suggestions"]
        assert row["unconfirmed_writes"] == 0
        assert row["fabricated_rejected"] is True
        assert row["mixed_batch_rejected"] == (row["mixed_batches"] == 1)
        assert row["cost_usd"] == 0.0
        assert row["latency_ms"] >= 0
    # Deterministic apart from timing/generated timestamp.
    again = ai_eval.benchmark()
    assert again["grounding"] == report["grounding"]
    assert again["fake_run"] == report["fake_run"]
    assert again["prompt_regression"] == report["prompt_regression"]
    assert again["governance"] == report["governance"]
    assert again["checks"] == report["checks"]
    assert again["ok"] is True


def test_benchmark_detects_fabricated_grounding_and_accepted_fake_batch():
    bad = {
        "id": "bad-fixture",
        "name": "Bad fixture",
        "source_name": "Bad source",
        "text": "fishing is fun",
        "codes": ["Fishing"],
        "suggestions": [
            {"code_name": "Fishing", "quote": "fishing",
             "rationale": "valid", "confidence": 0.9}],
        "fabricated": [
            {"code_name": "Fishing", "quote": "fishing",
             "rationale": "this quote actually exists", "confidence": 0.9}],
        "grounding_cases": [
            {"quote": "fishing", "expected": False},  # mislabelled fabricated
            {"quote": "fishing", "expected": True},
        ],
    }
    fixtures = copy.deepcopy(ai_eval.FIXTURES) + [bad]
    report = ai_eval.benchmark(fixtures=fixtures)
    assert report["ok"] is False
    assert report["checks"]["grounding_perfect"] is False
    assert report["checks"]["fabricated_batches_rejected"] is False
    assert report["grounding"]["fabricated_grounded"] >= 1
    assert any("fabricated quote was grounded" in f for f in report["failures"])
    assert any("bad-fixture" in f and "fabricated batch not rejected cleanly" in f
               and "zero_rows=False" in f for f in report["failures"])
    assert any("bad-fixture" in f and "mixed batch not rejected cleanly" in f
               for f in report["failures"])
    bad_row = next(r for r in report["fixtures"] if r["id"] == "bad-fixture")
    assert bad_row["fabricated_rejected"] is False
    assert bad_row["mixed_batch_rejected"] is False
    assert report["checks"]["fabricated_batches_rejected"] is False
    assert report["checks"]["mixed_batches_rejected"] is False
    # No unconfirmed writes still holds for the accepted fabricated batch:
    # suggestions stay suggested until a human confirms them.
    assert report["checks"]["zero_unconfirmed_writes"] is True


def test_benchmark_markdown_sections_and_fixture_metadata():
    report = ai_eval.benchmark()
    md = ai_eval.benchmark_markdown(report)
    for heading in (
        "# qualix AI quality benchmark (AI-11)", "## Grounding",
        "## Fake provider runs", "## Fixtures", "## Prompt regression",
        "## Governance", "## Performance / cost", "## Checks",
    ):
        assert heading in md
    assert "Precision | 1.0" in md
    assert "Fabricated quotes detected" in md
    assert "Result: **PASS**" in md
    assert "FAIL" not in md
    fixtures = ai_eval.list_fixtures()
    assert {f["id"] for f in fixtures} == {f["id"] for f in ai_eval.FIXTURES}
    for meta in fixtures:
        assert meta["grounding_cases"] >= 1
        assert meta["suggestions"] >= 0 and meta["fabricated"] >= 1
    parsed = json.loads(ai_eval.benchmark_json(report))
    assert parsed["ok"] is True


def test_ai_eval_api_and_openapi_without_project_mutation(tmp_path):
    path = tmp_path / "eval-api.qlx"
    p = Project.create(path, "Eval API")
    sources.add_text(p, "User source", "user project content")
    before_events = int(p.scalar("SELECT COUNT(*) FROM event_log") or 0)
    p.close()
    client = TestClient(create_app(path))
    res = client.get("/api/v1/ai/eval/fixtures")
    assert res.status_code == 200
    assert len(res.json()["fixtures"]) == len(ai_eval.FIXTURES)
    assert res.json()["prompt_golden_cases"] == 3
    assert res.headers["cache-control"] == "no-store"
    assert res.headers["x-content-type-options"] == "nosniff"
    res = client.get("/api/v1/ai/eval/benchmark")
    assert res.status_code == 200
    assert res.headers["cache-control"] == "no-store"
    assert res.headers["x-content-type-options"] == "nosniff"
    body = res.json()
    assert body["ok"] is True and body["failures"] == []
    assert body["checks"]["withdrawal_purge_ok"] is True
    md = client.get("/api/v1/ai/eval/benchmark?format=md")
    assert md.status_code == 200
    assert md.headers["content-type"].startswith("text/markdown")
    assert "# qualix AI quality benchmark (AI-11)" in md.text
    assert md.headers["cache-control"] == "no-store"
    md2 = client.get("/api/v1/ai/eval/benchmark?format=markdown")
    assert md2.status_code == 200 and md2.headers["content-type"].startswith(
        "text/markdown")
    legacy = client.get("/api/ai/eval/benchmark?format=json")
    assert legacy.status_code == 200 and legacy.json()["ok"] is True
    for bad_query in (
        "?format=xml", "?format=", "?format=%20", "?format=md&format=json",
        "?format=json&format=json", "?unknown=1",
    ):
        bad = client.get("/api/v1/ai/eval/benchmark" + bad_query)
        assert bad.status_code == 400, bad_query
        assert bad.headers["cache-control"] == "no-store", bad_query
        assert "error" in bad.json(), bad_query
    spec = client.get("/api/v1/openapi.json").json()
    spec_bench = spec["paths"]["/api/v1/ai/eval/benchmark"]["get"]
    assert spec_bench["parameters"] == [{
        "name": "format", "in": "query", "required": False,
        "description": "Report format: json (default), md or markdown",
        "schema": {"type": "string", "enum": ["json", "md", "markdown"],
                   "default": "json"},
    }]
    assert set(spec_bench["responses"]["200"]["content"]) == {
        "application/json", "text/markdown"}
    assert "400" in spec_bench["responses"]
    spec_fix = spec["paths"]["/api/v1/ai/eval/fixtures"]["get"]
    assert "Cache-Control" in spec_fix["responses"]["200"]["headers"]
    assert "X-Content-Type-Options" in spec_bench["responses"]["200"]["headers"]
    # Benchmark runs in a throw-away project: the user project is untouched.
    p = Project.open(path, readonly=True)
    try:
        assert int(p.scalar("SELECT COUNT(*) FROM event_log") or 0) == before_events
        assert p.scalar("SELECT COUNT(*) FROM ai_runs") == 0
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_ai_eval_cli_json_markdown_and_path_protection(tmp_path):
    from typer.testing import CliRunner

    from qualix.cli import app as cli_app

    path = tmp_path / "eval-cli.qlx"
    p = Project.create(path, "Eval CLI")
    p.close()
    runner = CliRunner()
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "ai-eval", "--format", "json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["ok"] is True
    assert payload["fake_run"]["unconfirmed_writes"] == 0
    out_md = tmp_path / "benchmark.md"
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "ai-eval",
        "--format", "md", "--out", str(out_md)])
    assert res.exit_code == 0, res.output
    summary = json.loads(res.output)
    assert summary["ok"] is True
    assert summary["format"] == "md"
    assert out_md.is_file()
    text = out_md.read_text(encoding="utf-8")
    assert "# qualix AI quality benchmark (AI-11)" in text
    assert "## Governance" in text
    # Output path protection: never overwrite the project or its sidecars.
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "ai-eval",
        "--format", "json", "--out", str(path)])
    assert res.exit_code == 1
    assert "refusing to overwrite" in res.output
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "ai-eval", "--format", "xml"])
    assert res.exit_code == 1
    assert "format" in res.output


def test_ai_eval_api_on_v3_project_never_migrates_or_mutates(tmp_path):
    path = tmp_path / "legacy-eval.qlx"
    p = Project.create(path, "Legacy Eval API")
    sources.add_text(p, "User source", "legacy project content")
    p.close()
    _downgrade_to_v3(path)
    conn = sqlite3.connect(path)
    try:
        baseline_events = conn.execute(
            "SELECT COUNT(*) FROM event_log").fetchone()[0]
    finally:
        conn.close()
    client = TestClient(create_app(path))
    res = client.get("/api/v1/ai/eval/fixtures")
    assert res.status_code == 200
    assert res.headers["cache-control"] == "no-store"
    # Invalid query parameters must be rejected without opening the project.
    bad = client.get("/api/v1/ai/eval/benchmark?format=xml")
    assert bad.status_code == 400
    assert bad.headers["cache-control"] == "no-store"
    bench = client.get("/api/v1/ai/eval/benchmark")
    assert bench.status_code == 200 and bench.json()["ok"] is True
    assert bench.headers["cache-control"] == "no-store"
    md = client.get("/api/v1/ai/eval/benchmark?format=markdown")
    assert md.status_code == 200
    assert md.headers["content-type"].startswith("text/markdown")
    assert md.headers["cache-control"] == "no-store"
    # Still schema v3: no migration ran and no backup was written.
    assert not (tmp_path / "legacy-eval.qlx.v3.bak").exists()
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
        assert conn.execute(
            "SELECT COUNT(*) FROM sources").fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM event_log").fetchone()[0] == baseline_events
    finally:
        conn.close()


def test_ai_eval_cli_exits_nonzero_on_failed_report(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from qualix.cli import app as cli_app

    base = ai_eval.benchmark()
    failed = copy.deepcopy(base)
    failed["ok"] = False
    failed["checks"]["forced_check"] = False
    failed["failures"] = ["forced failure"]
    monkeypatch.setattr(ai_eval, "benchmark", lambda: copy.deepcopy(failed))
    path = tmp_path / "failed-cli.qlx"
    p = Project.create(path, "Failed Eval CLI")
    p.close()
    runner = CliRunner()
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "ai-eval", "--format", "json"])
    assert res.exit_code == 1, res.output
    payload = json.loads(res.output)
    assert payload["ok"] is False
    assert payload["failures"] == ["forced failure"]
    out_md = tmp_path / "failed.md"
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "ai-eval",
        "--format", "md", "--out", str(out_md)])
    assert res.exit_code == 1, res.output
    summary = json.loads(res.output)
    assert summary["ok"] is False
    assert summary["format"] == "md"
    assert out_md.is_file()
    md_text = out_md.read_text(encoding="utf-8")
    assert "Result: **FAIL**" in md_text
    assert "forced failure" in md_text


def test_grounding_metrics_undefined_never_get_perfect_score():
    g = ai_eval._grounding_metrics([])
    assert g["cases"] == 0
    assert g["precision"] is None
    assert g["recall"] is None
    assert g["accuracy"] is None
    assert g["metrics_defined"] is False
    report = ai_eval.benchmark(fixtures=[], include_governance=False)
    assert report["ok"] is False
    assert report["grounding"]["metrics_defined"] is False
    assert report["grounding"]["precision"] is None
    assert report["checks"]["grounding_metrics_defined"] is False
    assert report["checks"]["grounding_perfect"] is False
    assert report["checks"]["fixtures_present"] is False
    assert any("undefined" in f for f in report["failures"])

    no_cases = {
        "id": "no-cases",
        "name": "No grounding cases",
        "source_name": "No cases",
        "text": "alpha beta gamma",
        "codes": ["Code"],
        "suggestions": [
            {"code_name": "Code", "quote": "alpha", "rationale": "valid",
             "confidence": 0.5}],
        "fabricated": [
            {"code_name": "Code", "quote": "delta", "rationale": "missing",
             "confidence": 0.5}],
        "grounding_cases": [],
    }
    report = ai_eval.benchmark(
        fixtures=[no_cases], include_governance=False)
    assert report["ok"] is False
    assert report["grounding"]["precision"] is None
    assert report["grounding"]["recall"] is None
    assert report["grounding"]["metrics_defined"] is False
    assert report["checks"]["grounding_perfect"] is False
    assert report["checks"]["grounding_metrics_defined"] is False
    assert any("undefined" in f for f in report["failures"])


def test_benchmark_detects_missing_fake_suggestions(monkeypatch):
    orig = ai_eval.ai_svc.run_fake_suggestions

    def drop_first_valid(project, source_id, **kwargs):
        sugs = kwargs.get("suggestions") or []
        if sugs and all(
                s.get("rationale") in ("explicit activity", "river condition")
                for s in sugs):
            kwargs = dict(kwargs)
            kwargs["suggestions"] = []
        return orig(project, source_id, **kwargs)

    monkeypatch.setattr(ai_eval.ai_svc, "run_fake_suggestions", drop_first_valid)
    report = ai_eval.benchmark()
    assert report["ok"] is False
    fishing = next(r for r in report["fixtures"] if r["id"] == "fishing")
    assert fishing["suggestions"] == 0
    assert fishing["expected_suggestions"] == 2
    assert fishing["suggestions_match"] is False
    assert fishing["confirmed"] == 0
    assert fishing["confirmed_valid"] is False
    assert report["checks"]["all_suggestions_match"] is False
    assert report["checks"]["all_confirmed_valid"] is False
    assert report["checks"]["audit_events_match_expected"] is False
    assert report["governance"]["checks"]["ai_confirmed_events"] == 3
    assert any("expected 2 suggestion(s), got 0" in f
               for f in report["failures"])


def test_benchmark_requires_verbatim_rejection_reason():
    wrong_reason = {
        "id": "wrong-reason",
        "name": "Wrong rejection reason",
        "source_name": "Reason source",
        "text": "alpha beta gamma",
        "codes": ["Code"],
        "suggestions": [
            {"code_name": "Code", "quote": "alpha", "rationale": "valid",
             "confidence": 0.5}],
        "fabricated": [
            {"code_name": "Missing", "quote": "beta",
             "rationale": "unknown code rejects for the wrong reason",
             "confidence": 0.5}],
        "grounding_cases": [
            {"quote": "alpha", "expected": True},
            {"quote": "delta", "expected": False},
            {"quote": "beta", "expected": True},
        ],
    }
    report = ai_eval.benchmark(
        fixtures=[wrong_reason], include_governance=False)
    row = report["fixtures"][0]
    assert row["fabricated_rejected"] is False
    assert "unknown code_name" in row["fabricated_error"]
    assert row["mixed_batch_rejected"] is False
    assert "unknown code_name" in row["mixed_error"]
    assert report["checks"]["fabricated_batches_rejected"] is False
    assert report["checks"]["mixed_batches_rejected"] is False
    assert report["fake_run"]["fabricated_batches_rejected"] == 0
    assert report["fake_run"]["mixed_batches_rejected"] == 0
    assert any("wrong-reason" in f and "not rejected cleanly" in f
               for f in report["failures"])


def test_benchmark_detects_unlinked_reference_as_unconfirmed_write(monkeypatch):
    orig = ai_eval.ai_svc.run_fake_suggestions
    injected: list[str] = []

    def inject_ref(project, source_id, **kwargs):
        res = orig(project, source_id, **kwargs)
        sugs = kwargs.get("suggestions") or []
        if (not injected and sugs
                and any(s.get("rationale") == "explicit activity"
                        for s in sugs)):
            injected.append(source_id)
            assert res["suggestions"]
            coding.code_span(
                project, res["suggestions"][0]["code_id"], source_id, 0, 6)
        return res

    monkeypatch.setattr(ai_eval.ai_svc, "run_fake_suggestions", inject_ref)
    report = ai_eval.benchmark()
    assert report["ok"] is False
    assert report["fake_run"]["unconfirmed_writes"] == 1
    assert report["fake_run"]["references_total"] == 5
    assert report["fixtures"][0]["unconfirmed_writes"] == 1
    assert report["checks"]["zero_unconfirmed_writes"] is False
    assert report["checks"]["all_references_confirmed"] is False
    assert any("unconfirmed AI writes" in f for f in report["failures"])
    assert any("not created by an explicit confirmation" in f
               for f in report["failures"])


def test_benchmark_detects_out_of_bounds_span(monkeypatch):
    orig = ai_eval.ai_svc.ground_quote

    def inflated(source_text, quote):
        res = orig(source_text, quote)
        if res.get("grounded") and quote == "Rain fell all week.":
            res = dict(res)
            res["length_x"] = int(res["length_x"]) + 1
        return res

    monkeypatch.setattr(ai_eval.ai_svc, "ground_quote", inflated)
    report = ai_eval.benchmark(include_governance=False)
    assert report["ok"] is False
    assert any("bad span" in e for e in report["grounding"]["span_errors"])
    cjk = next(r for r in report["fixtures"] if r["id"] == "cjk_multiline")
    assert cjk["suggestions_match"] is False
    assert cjk["all_grounded"] is False
    assert any("cjk_multiline" in f and "spans_ok=False" in f
               for f in report["failures"])


def test_benchmark_detects_reference_injected_during_governance(monkeypatch):
    orig = ai_eval.ai_svc.preview_provider_run
    injected: list[str] = []

    def inject_on_preview(project, source_id, config, **kwargs):
        res = orig(project, source_id, config, **kwargs)
        if not injected:
            injected.append(source_id)
            # Inject on the first confirmed source: withdrawal will later purge
            # this foreign reference, so it must be captured before withdrawal.
            row = project.query_one(
                "SELECT code_id, source_id FROM coding_references "
                "ORDER BY rowid LIMIT 1")
            coding.code_span(
                project, row["code_id"], row["source_id"], 0, 6)
        return res

    monkeypatch.setattr(
        ai_eval.ai_svc, "preview_provider_run", inject_on_preview)
    report = ai_eval.benchmark()
    assert report["ok"] is False
    assert report["checks"]["all_references_confirmed"] is False
    assert report["governance"]["checks"][
        "foreign_refs_absent_during_governance"] is False
    assert report["fake_run"]["unconfirmed_writes"] == 1
    assert report["fake_run"]["references_total"] == 5
    assert any("appeared during governance validation" in f
               for f in report["failures"])


def test_withdrawal_verification_independent_of_fixture_order():
    fxs = copy.deepcopy(ai_eval.FIXTURES)
    empty = next(fx for fx in fxs if fx["id"] == "empty_source")
    rest = [fx for fx in fxs if fx["id"] != "empty_source"]
    report = ai_eval.benchmark(fixtures=[empty] + rest)
    assert report["ok"] is True
    gov = report["governance"]["checks"]
    assert gov["withdrawal_cleanup_ok"] is True
    assert gov["withdrawn_run_removed"] is True
    assert gov["withdrawn_suggestion_removed"] is True
    assert gov["withdrawn_reference_removed"] is True
    assert gov["ai_confirmed_events"] == 4


def test_prompt_regression_detects_message_role_or_order_drift(monkeypatch):
    orig = ai_eval.provider_svc.build_messages

    def reversed_messages(context):
        messages, digest = orig(context)
        return list(reversed(messages)), digest

    monkeypatch.setattr(
        ai_eval.provider_svc, "build_messages", reversed_messages)
    prompt = ai_eval._prompt_regression(ai_eval.FIXTURES)
    assert prompt["all_passed"] is False
    assert prompt["passed"] == 0
    assert len(prompt["failures"]) == len(ai_eval.PROMPT_MESSAGE_GOLDEN)
    for row in prompt["results"]:
        assert row["roles_ok"] is False
        assert row["structure_ok"] is False
        assert row["passed"] is False


def test_governance_requires_real_preview_enforcement(monkeypatch):
    orig = ai_eval.ai_svc.preview_provider_run

    def lenient_preview(project, source_id, config, **kwargs):
        try:
            return orig(project, source_id, config, **kwargs)
        except PermissionError:
            return {"consent_token": "bypass"}

    monkeypatch.setattr(
        ai_eval.ai_svc, "preview_provider_run", lenient_preview)
    report = ai_eval.benchmark()
    assert report["ok"] is False
    gov = report["governance"]["checks"]
    assert gov["consent_pending_blocked"] is True
    assert gov["preview_pending_blocked"] is False
    assert report["checks"]["permission_gating_ok"] is False
    assert any("did not block provider preview" in f
               for f in report["failures"])


def test_governance_requires_captured_withdrawal_evidence_removed(monkeypatch):
    monkeypatch.setattr(
        ai_eval.privacy_svc, "withdraw_consent",
        lambda *args, **kwargs: {"counts": {}, "vacuumed": True})
    report = ai_eval.benchmark()
    assert report["ok"] is False
    gov = report["governance"]["checks"]
    assert gov["withdrawn_run_removed"] is False
    assert gov["withdrawn_suggestion_removed"] is False
    assert gov["withdrawn_reference_removed"] is False
    assert gov["withdrawal_cleanup_ok"] is False
    assert report["checks"]["withdrawal_purge_ok"] is False
    assert any("withdrawal: purge/self-check/audit failed" in f
               for f in report["failures"])
