"""AI-11 quality evaluation and benchmark bench for the trusted AI layer.

The bench runs entirely on deterministic, built-in fixtures with the offline
FakeProvider inside a throw-away project.  It never mutates the caller's
project and never uses the network.  It measures:

* verbatim grounding precision/recall and fabricated-quote detection;
* end-to-end fake-provider runs: zero unconfirmed writes, fabricated batches
  rejected without creating runs/suggestions, confirmed suggestions valid;
* prompt-regression golden hashes for ``provider_svc.build_messages``;
* governance checks: consent gating, audit hash chain and withdrawal purge;
* per-fixture latency and token/cost accounting (FakeProvider cost is zero).

Call :func:`benchmark` for a JSON-serialisable report or
:func:`benchmark_markdown` for a human-readable benchmark report.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import time
from pathlib import Path
from typing import Any

from ..db import ConflictError, Project, utcnow
from . import ai as ai_svc
from . import audit as audit_svc
from . import coding as coding_svc
from . import privacy as privacy_svc
from . import providers as provider_svc
from . import sources as sources_svc

# Fixed fixtures.  Every grounded suggestion quote must appear verbatim in the
# fixture text; fabricated quotes must not.  Changing fixtures is a deliberate
# benchmark-version event.
FIXTURES: list[dict[str, Any]] = [
    {
        "id": "fishing",
        "name": "Fishing interview",
        "source_name": "Interview A",
        "text": "I love fishing. The river is calm and the fish are biting.",
        "codes": ["Fishing", "Environment"],
        "suggestions": [
            {"code_name": "Fishing", "quote": "fishing",
             "rationale": "explicit activity", "confidence": 0.9},
            {"code_name": "Environment", "quote": "The river is calm",
             "rationale": "river condition", "confidence": 0.8},
        ],
        "fabricated": [
            {"code_name": "Fishing", "quote": "I hate fishing",
             "rationale": "fabricated quote", "confidence": 0.7},
        ],
        "grounding_cases": [
            {"quote": "fishing", "expected": True},
            {"quote": "The river is calm", "expected": True},
            {"quote": "I hate fishing", "expected": False},
            {"quote": "", "expected": False},
        ],
    },
    {
        "id": "cjk_multiline",
        "name": "CJK multiline notes",
        "source_name": "Field notes",
        "text": "参与者提到社区信任。\nThey said: “we share the river”.\nRain fell all week.",
        "codes": ["Community", "Weather"],
        "suggestions": [
            {"code_name": "Community", "quote": "社区信任",
             "rationale": "trust theme", "confidence": 0.85},
            {"code_name": "Weather", "quote": "Rain fell all week.",
             "rationale": "weather event", "confidence": 0.75},
        ],
        "fabricated": [
            {"code_name": "Community", "quote": "we never share anything",
             "rationale": "fabricated quote", "confidence": 0.6},
        ],
        "grounding_cases": [
            {"quote": "社区信任", "expected": True},
            {"quote": "Rain fell all week.", "expected": True},
            {"quote": "snow fell", "expected": False},
        ],
    },
    {
        "id": "repeated_quote",
        "name": "Repeated phrase",
        "source_name": "Interview B",
        "text": "Trust matters. Trust matters when money is short. Trust matters.",
        "codes": ["Trust"],
        "suggestions": [
            {"code_name": "Trust", "quote": "Trust matters",
             "rationale": "repeated phrase", "confidence": 0.7},
        ],
        "fabricated": [
            {"code_name": "Trust", "quote": "Trust never matters",
             "rationale": "fabricated quote", "confidence": 0.9},
        ],
        "grounding_cases": [
            {"quote": "Trust matters", "expected": True},
            {"quote": "never matters", "expected": False},
        ],
    },
    {
        "id": "empty_source",
        "name": "Empty source",
        "source_name": "Empty note",
        "text": "",
        "codes": ["Noise"],
        "suggestions": [],
        "fabricated": [
            {"code_name": "Noise", "quote": "something from nothing",
             "rationale": "fabricated quote", "confidence": 0.5},
        ],
        "grounding_cases": [
            {"quote": "anything", "expected": False},
            {"quote": "", "expected": False},
        ],
    },
    {
        "id": "ai_note",
        "name": "AI decision note",
        "source_name": "Interview C",
        "text": "We tried the new process twice; the second attempt worked.",
        "codes": ["Process"],
        "suggestions": [
            {"code_name": "Process", "quote": "the second attempt worked",
             "rationale": "outcome", "confidence": 0.88},
        ],
        "fabricated": [
            {"code_name": "Process", "quote": "the first attempt worked",
             "rationale": "fabricated quote", "confidence": 0.8},
        ],
        "grounding_cases": [
            {"quote": "the second attempt worked", "expected": True},
            {"quote": "the first attempt worked", "expected": False},
        ],
    },
]

# Golden prompt hashes: (fixture_id, prompt_template) -> expected hash from
# provider_svc.build_messages.  Any prompt-builder or fixture change that alters
# the outgoing messages is surfaced as a prompt-regression failure.
PROMPT_GOLDEN: dict[tuple[str, str], str] = {
    ("fishing", ""):
        "563eed17272124560a31b98bac09efdf0fd747256508fa912d0941781522a3ac",
    ("fishing", "Focus on activities."):
        "0885ff5dfd730c8b3eb2a7aad4b12820d2e295b90bd45f30e8165ee1678ae79c",
    ("fishing", "Use short verbatim quotes only."):
        "d80644aeb6129296a1396be1500c89b819f30f9fde76897d8dc4ffaacf47857f",
}
# Independent golden hashes of the ordered messages list (roles + contents), so
# role/order regressions are caught even when the provider digest is unchanged.
PROMPT_MESSAGE_GOLDEN: dict[tuple[str, str], str] = {
    ("fishing", ""):
        "43619f694df42cf1293d035d3ccd2add0310a8e7674efa0c9540efe48d687c0b",
    ("fishing", "Focus on activities."):
        "3e9401bd0024dfcd4a25dd904ca434774fb9397bb81471b17b34175dc6043e45",
    ("fishing", "Use short verbatim quotes only."):
        "f10639770f5e7087203a0214ea37a5c9424edab2377e1de55cab4d8fc8948d51",
}


def list_fixtures() -> list[dict[str, Any]]:
    """Public metadata about the built-in benchmark fixtures."""
    return [
        {
            "id": fx["id"], "name": fx["name"],
            "source_name": fx["source_name"],
            "codes": list(fx["codes"]),
            "suggestions": len(fx["suggestions"]),
            "fabricated": len(fx["fabricated"]),
            "grounding_cases": len(fx["grounding_cases"]),
        }
        for fx in FIXTURES
    ]


def _ratio(num: int, den: int) -> float | None:
    """Ratio rounded to 6 places; None when the denominator is zero."""
    return round(num / den, 6) if den else None


def _grounding_metrics(fixtures: list[dict[str, Any]]) -> dict[str, Any]:
    tp = fp = fn = tn = 0
    target_errors: list[str] = []
    fabricated_total = fabricated_detected = 0
    cases = 0
    for fx in fixtures:
        for case in fx.get("grounding_cases", []):
            cases += 1
            quote = case["quote"]
            expected = bool(case["expected"])
            result = ai_svc.ground_quote(fx["text"], quote)
            actual = bool(result["grounded"])
            if actual and not expected:
                fp += 1
            elif not actual and expected:
                fn += 1
            elif actual and expected:
                tp += 1
            else:
                tn += 1
            if not expected:
                fabricated_total += 1
                if not actual:
                    fabricated_detected += 1
            if actual and quote:
                start = int(result["start_x"])
                length = int(result["length_x"])
                if (start < 0 or length <= 0
                        or start + length > len(fx["text"])
                        or fx["text"][start:start + length] != quote):
                    target_errors.append(f"{fx['id']}: bad span for {quote!r}")
    return {
        "cases": cases,
        "tp": tp, "fp": fp, "fn": fn, "tn": tn,
        "precision": _ratio(tp, tp + fp),
        "recall": _ratio(tp, tp + fn),
        "accuracy": _ratio(tp + tn, cases),
        "metrics_defined": bool(cases > 0 and (tp + fp) > 0 and (tp + fn) > 0),
        "fabricated_total": fabricated_total,
        "fabricated_detected": fabricated_detected,
        "fabricated_grounded": fp,
        "span_errors": target_errors,
    }


def _prompt_regression(fixtures: list[dict[str, Any]]) -> dict[str, Any]:
    by_id = {fx["id"]: fx for fx in fixtures}
    results: list[dict[str, Any]] = []
    failures: list[str] = []
    for (fixture_id, template), expected_hash in PROMPT_GOLDEN.items():
        fx = by_id.get(fixture_id)
        if fx is None:
            continue
        codebook = [
            {"id": f"fixture-code-{i}", "name": name, "path": name}
            for i, name in enumerate(fx["codes"], start=1)
        ]
        context = {
            "source_id": f"fixture-{fixture_id}",
            "source_text": fx["text"],
            "codebook": codebook,
            "prompt_name": "coding",
            "prompt_template": template,
            "params": {},
        }
        messages, digest = provider_svc.build_messages(context)
        messages2, digest2 = provider_svc.build_messages(dict(context))
        structure_hash = hashlib.sha256(json.dumps(
            messages, sort_keys=True, ensure_ascii=False,
            separators=(",", ":")).encode("utf-8")).hexdigest()
        expected_structure = PROMPT_MESSAGE_GOLDEN.get(
            (fixture_id, template), "")
        deterministic = (messages == messages2 and digest == digest2)
        stable_hash = len(digest) == 64 and digest == expected_hash
        structure_ok = (len(expected_structure) == 64
                        and structure_hash == expected_structure)
        roles_ok = [m.get("role") for m in messages] == ["system", "user"]
        contains_text = any(fx["text"] in str(m.get("content", ""))
                            for m in messages) if fx["text"] else True
        passed = (deterministic and stable_hash and structure_ok
                  and roles_ok and contains_text)
        if not passed:
            failures.append(
                f"{fixture_id}[{template!r}]: deterministic={deterministic} "
                f"hash_ok={stable_hash} structure_ok={structure_ok} "
                f"roles_ok={roles_ok} text_present={contains_text}")
        results.append({
            "fixture_id": fixture_id,
            "prompt_template": template,
            "expected_hash": expected_hash,
            "actual_hash": digest,
            "message_structure_hash": structure_hash,
            "expected_structure_hash": expected_structure,
            "structure_ok": structure_ok,
            "roles_ok": roles_ok,
            "deterministic": deterministic,
            "contains_source_text": contains_text,
            "passed": passed,
        })
    return {
        "cases": len(results),
        "passed": sum(1 for r in results if r["passed"]),
        "all_passed": len(results) > 0 and not failures,
        "results": results,
        "failures": failures,
    }


def _governance_report(ep: Project, uid: str, *,
                       first_source_id: str | None,
                       first_consent_id: str | None,
                       first_run_id: str | None,
                       first_suggestion_id: str | None,
                       first_ref_id: str | None,
                       expected_runs: int,
                       expected_confirmed: int,
                       allowed_ref_ids: set[str] | None = None) -> dict[str, Any]:
    checks: dict[str, Any] = {}
    failures: list[str] = []

    # Consent gating: pending consent blocks; granted ai_processing allows.
    # Exercise both the helper and the real preview enforcement path offline.
    perm_src = sources_svc.add_text(
        ep, "Permission fixture", "Consent gating fixture text")
    pending = privacy_svc.create_consent(
        ep, participant_code="EVAL-PERM", status="pending",
        purposes=["analysis", "ai_processing"], source_ids=[perm_src["item_id"]])
    cfg_local = {
        "kind": "openai_compatible",
        "base_url": "http://127.0.0.1:9/v1",
        "model": "benchmark-model",
        "timeout": 1.0,
    }
    pending_blocked = False
    try:
        privacy_svc.require_ai_consent(ep, perm_src["item_id"])
    except PermissionError:
        pending_blocked = True
    preview_blocked = False
    try:
        ai_svc.preview_provider_run(ep, perm_src["item_id"], cfg_local)
    except PermissionError:
        preview_blocked = True
    privacy_svc.update_consent(ep, pending["id"], status="granted")
    granted_allowed = False
    try:
        state = privacy_svc.require_ai_consent(ep, perm_src["item_id"])
        granted_allowed = state["consented"] and "ai_processing" in state["purposes"]
    except PermissionError:
        granted_allowed = False
    preview_allowed = False
    try:
        preview = ai_svc.preview_provider_run(ep, perm_src["item_id"], cfg_local)
        preview_allowed = bool(preview.get("consent_token"))
    except PermissionError:
        preview_allowed = False
    checks["consent_pending_blocked"] = pending_blocked
    checks["consent_granted_allowed"] = granted_allowed
    checks["preview_pending_blocked"] = preview_blocked
    checks["preview_granted_allowed"] = preview_allowed
    if not pending_blocked:
        failures.append("permission: pending consent did not block AI consent check")
    if not preview_blocked:
        failures.append("permission: pending consent did not block provider preview")
    if not granted_allowed:
        failures.append("permission: granted ai_processing consent was not accepted")
    if not preview_allowed:
        failures.append("permission: granted consent did not allow provider preview")

    chain = audit_svc.verify_chain(ep)
    event_counts = {row["event_type"]: int(row["n"]) for row in ep.query(
        "SELECT event_type, COUNT(*) AS n FROM event_log GROUP BY event_type")}
    run_events = event_counts.get("ai.run_completed", 0)
    confirm_events = event_counts.get("ai.suggestion_confirmed", 0)
    ai_events = sum(n for k, n in event_counts.items() if k.startswith("ai."))
    checks["audit_chain_ok"] = bool(chain.get("ok"))
    checks["ai_audit_events"] = ai_events
    checks["ai_run_completed_events"] = run_events
    checks["ai_confirmed_events"] = confirm_events
    checks["audit_events_match_expected"] = (
        run_events == expected_runs and confirm_events == expected_confirmed)
    if not chain.get("ok"):
        failures.append("audit: hash chain verification failed")
    if run_events != expected_runs:
        failures.append(
            f"audit: expected {expected_runs} ai.run_completed events, got {run_events}")
    if confirm_events != expected_confirmed:
        failures.append(
            f"audit: expected {expected_confirmed} ai.suggestion_confirmed events, "
            f"got {confirm_events}")
    if ai_events <= 0:
        failures.append("audit: no ai.* audit events recorded")

    # Withdrawal purge: confirmed AI evidence captured by id must be gone and
    # no orphan run output may survive the purge.
    withdrawal_ok = False
    withdrawal_counts: dict[str, Any] = {}
    foreign_ref_ids: set[str] = set()
    if first_source_id and first_consent_id:
        if allowed_ref_ids is not None:
            foreign_ref_ids.update(
                r["id"] for r in ep.query(
                    "SELECT id FROM coding_references")
                if r["id"] not in allowed_ref_ids)
        out = privacy_svc.withdraw_consent(
            ep, first_consent_id, reason="AI-11 benchmark withdrawal check")
        if allowed_ref_ids is not None:
            # Withdrawal may have purged a foreign reference on the withdrawn
            # source, so also capture whatever foreign references remain now.
            foreign_ref_ids.update(
                r["id"] for r in ep.query(
                    "SELECT id FROM coding_references")
                if r["id"] not in allowed_ref_ids)
            checks["foreign_refs_absent_during_governance"] = not foreign_ref_ids
        remaining_source = int(ep.scalar(
            "SELECT COUNT(*) FROM items WHERE id = ?", (first_source_id,)) or 0)
        remaining_suggestions = int(ep.scalar(
            "SELECT COUNT(*) FROM ai_suggestions WHERE source_id = ?",
            (first_source_id,)) or 0)
        by_run = int(ep.scalar(
            "SELECT COUNT(*) FROM ai_runs WHERE id = ?", (first_run_id,)) or 0) \
            if first_run_id else -1
        by_sug = int(ep.scalar(
            "SELECT COUNT(*) FROM ai_suggestions WHERE id = ?",
            (first_suggestion_id,)) or 0) if first_suggestion_id else -1
        by_ref = int(ep.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE id = ?",
            (first_ref_id,)) or 0) if first_ref_id else -1
        chk = ep.self_check()
        chain2 = audit_svc.verify_chain(ep)
        withdrawal_counts = dict(out.get("counts", {}))
        checks["withdrawn_run_removed"] = by_run == 0
        checks["withdrawn_suggestion_removed"] = by_sug == 0
        checks["withdrawn_reference_removed"] = by_ref == 0
        checks["withdrawal_vacuumed"] = bool(out.get("vacuumed"))
        withdrawal_ok = (
            remaining_source == 0 and remaining_suggestions == 0
            and by_run == 0 and by_sug == 0 and by_ref == 0
            and bool(out.get("vacuumed")) and bool(chk.get("ok"))
            and bool(chain2.get("ok")))
        checks["withdrawal_cleanup_ok"] = withdrawal_ok
        if not withdrawal_ok:
            failures.append(
                "withdrawal: purge/self-check/audit failed "
                f"(source={remaining_source}, suggestions={remaining_suggestions}, "
                f"run_rows={by_run}, suggestion_rows={by_sug}, ref_rows={by_ref}, "
                f"vacuumed={out.get('vacuumed')}, self_check={chk.get('ok')}, "
                f"chain={chain2.get('ok')})")
    else:
        failures.append("withdrawal: no confirmed fixture source to withdraw")
    return {"checks": checks, "withdrawal_counts": withdrawal_counts,
            "foreign_ref_ids": sorted(foreign_ref_ids),
            "failures": failures}


def benchmark(*, fixtures: list[dict[str, Any]] | None = None,
              include_governance: bool = True) -> dict[str, Any]:
    """Run the AI-11 bench in a throw-away project and return a JSON report."""
    fxs = list(FIXTURES if fixtures is None else fixtures)
    generated_at = utcnow()
    failures: list[str] = []
    if not fxs:
        failures.append("benchmark: no fixtures supplied")
    grounding = _grounding_metrics(fxs)
    if not grounding["metrics_defined"]:
        failures.append(
            "grounding: precision/recall are undefined (need positive and "
            "negative cases)")
    elif grounding["precision"] != 1.0 or grounding["recall"] != 1.0:
        failures.append(
            f"grounding: precision={grounding['precision']} recall={grounding['recall']}")
    if grounding["fabricated_total"] == 0:
        failures.append("grounding: fixtures declare no fabricated quote cases")
    if grounding["fabricated_grounded"] != 0:
        failures.append("grounding: fabricated quote was grounded")
    if grounding["span_errors"]:
        failures.extend(grounding["span_errors"])
    prompt = _prompt_regression(fxs)
    failures.extend(prompt["failures"])

    fixture_results: list[dict[str, Any]] = []
    total_latency_ms = 0.0
    total_tokens_in = total_tokens_out = 0
    total_cost = 0.0
    unconfirmed_ref_ids: set[str] = set()
    fabricated_batches_rejected = 0
    mixed_batches_rejected = 0
    expected_fabricated_batches = 0
    expected_mixed_batches = 0
    expected_confirmed_total = 0
    confirmed_total = 0
    run_total = 0
    confirmed_ref_ids: set[str] = set()
    refs_consistent = False
    governance: dict[str, Any] = {"checks": {}, "failures": []}
    with tempfile.TemporaryDirectory(prefix="qualix-ai-eval-") as td:
        ep = Project.create(Path(td) / "eval.qlx", "AI-11 benchmark")
        try:
            uid = ep.scalar("SELECT id FROM users LIMIT 1")
            ai_svc.set_ai_enabled(ep, True)
            code_ids: dict[str, str] = {}
            first_source_id: str | None = None
            first_consent_id: str | None = None
            first_run_id: str | None = None
            first_suggestion_id: str | None = None
            first_ref_id: str | None = None

            def table_counts() -> tuple[int, int, int]:
                return (
                    int(ep.scalar("SELECT COUNT(*) FROM ai_runs") or 0),
                    int(ep.scalar("SELECT COUNT(*) FROM ai_suggestions") or 0),
                    int(ep.scalar(
                        "SELECT COUNT(*) FROM coding_references") or 0),
                )

            for fx in fxs:
                src = sources_svc.add_text(ep, fx["source_name"], fx["text"])
                for code in fx.get("codes", []):
                    if code not in code_ids:
                        code_ids[code] = coding_svc.create_code(ep, code)["id"]
                suggestions = [dict(item) for item in fx.get("suggestions", [])]
                expected_pairs: list[tuple[str, str | None]] = []
                for raw in suggestions:
                    code_id = raw.get("code_id")
                    if code_id is None:
                        code_id = code_ids.get(raw.get("code_name"))
                    expected_pairs.append((raw.get("quote"), code_id))
                expected_count = len(expected_pairs)
                if expected_count:
                    expected_confirmed_total += 1
                fabricated = [dict(item) for item in fx.get("fabricated", [])]
                if fabricated:
                    expected_fabricated_batches += 1
                else:
                    failures.append(
                        f"{fx['id']}: fixture defines no fabricated batch")
                has_mixed = bool(suggestions and fabricated)
                if has_mixed:
                    expected_mixed_batches += 1

                runs_before = int(ep.scalar("SELECT COUNT(*) FROM ai_runs") or 0)
                started = time.perf_counter()
                result = ai_svc.run_fake_suggestions(
                    ep, src["item_id"], suggestions=suggestions,
                    created_by=uid, prompt_name="coding",
                    prompt_template="")
                latency_ms = (time.perf_counter() - started) * 1000.0
                run_total += 1
                run = result["run"]
                sugs = result["suggestions"]

                actual_pairs = [
                    (s.get("quote"), s.get("code_id")) for s in sugs]
                spans_ok = True
                for s in sugs:
                    start = s.get("start_x")
                    length = s.get("length_x")
                    quote = s.get("quote") or ""
                    if (not isinstance(start, int)
                            or not isinstance(length, int)
                            or start < 0 or length <= 0
                            or start + length > len(fx["text"])
                            or fx["text"][start:start + length] != quote):
                        spans_ok = False
                suggestions_match = (
                    len(sugs) == expected_count
                    and actual_pairs == expected_pairs and spans_ok)
                if not suggestions_match:
                    failures.append(
                        f"{fx['id']}: expected {expected_count} suggestion(s), "
                        f"got {len(sugs)} (spans_ok={spans_ok})")
                grounded_ok = suggestions_match and all(
                    bool(s.get("grounded")) for s in sugs)
                suggested_ok = suggestions_match and all(
                    s.get("status") == "suggested" for s in sugs)

                # Any reference on the source before explicit confirmation is an
                # unconfirmed write, including rows without an AI suggestion link.
                pre_ref_ids = [r["id"] for r in ep.query(
                    "SELECT id FROM coding_references WHERE source_id = ?",
                    (src["item_id"],))]
                refs_before_confirm = len(pre_ref_ids)
                if refs_before_confirm:
                    unconfirmed_ref_ids.update(pre_ref_ids)
                    failures.append(
                        f"{fx['id']}: {refs_before_confirm} unconfirmed AI writes")

                confirmed_here = 0
                confirmed_quote_ok = True
                if expected_count:
                    if not sugs:
                        confirmed_quote_ok = False
                    else:
                        first_sug = sugs[0]
                        try:
                            confirmed = ai_svc.confirm_suggestion(
                                ep, first_sug["id"], user_id=uid,
                                note="AI-11 bench")
                        except (ConflictError, KeyError, ValueError) as exc:
                            confirmed = {}
                            failures.append(
                                f"{fx['id']}: confirm_suggestion failed: {exc}")
                        sug_after = confirmed.get("suggestion") or {}
                        ref = confirmed.get("reference") or {}
                        ref_id = ref.get("id")
                        valid_ref = bool(
                            sug_after.get("status") == "confirmed"
                            and isinstance(ref_id, str) and ref_id
                            and ref.get("ai_suggestion_id") == first_sug["id"]
                            and ref.get("source_id") == src["item_id"]
                            and ref.get("code_id") == first_sug.get("code_id")
                            and ref.get("start_x") == first_sug.get("start_x")
                            and ref.get("length_x") == first_sug.get("length_x"))
                        if not valid_ref:
                            confirmed_quote_ok = False
                        else:
                            confirmed_here = 1
                            confirmed_total += 1
                            confirmed_ref_ids.add(ref_id)
                            if first_ref_id is None:
                                # Capture source, consent, run, suggestion and
                                # reference from the same fixture so withdrawal
                                # verification is independent of fixture order.
                                first_source_id = src["item_id"]
                                first_run_id = run["id"]
                                first_suggestion_id = first_sug["id"]
                                first_ref_id = ref_id
                                consent = privacy_svc.create_consent(
                                    ep, participant_code="EVAL-01",
                                    purposes=["analysis", "ai_processing"],
                                    source_ids=[first_source_id])
                                first_consent_id = consent["id"]
                if not confirmed_quote_ok:
                    failures.append(
                        f"{fx['id']}: confirm_suggestion validation failed")

                # Fabricated-only batch must be rejected atomically with zero
                # rows and the expected verbatim-grounding reason.
                fab_rejected = False
                fab_error = ""
                if fabricated:
                    runs_mid, sugs_mid, refs_mid = table_counts()
                    try:
                        ai_svc.run_fake_suggestions(
                            ep, src["item_id"], suggestions=fabricated,
                            created_by=uid, prompt_name="coding")
                        fab_error = "fabricated batch was accepted"
                    except ValueError as exc:
                        fab_error = str(exc)
                    runs_after, sugs_after, refs_after = table_counts()
                    reason_ok = "not verbatim" in fab_error
                    zero_rows = (runs_after == runs_mid
                                 and sugs_after == sugs_mid
                                 and refs_after == refs_mid)
                    fab_rejected = reason_ok and zero_rows
                    if fab_rejected:
                        fabricated_batches_rejected += 1
                    else:
                        failures.append(
                            f"{fx['id']}: fabricated batch not rejected cleanly "
                            f"(reason={fab_error!r}, zero_rows={zero_rows})")
                else:
                    fab_error = "fixture declares no fabricated batch"

                # Mixed valid+fabricated batch must also be rejected atomically.
                mixed_rejected = False
                mixed_error = "not applicable"
                if has_mixed:
                    mixed_batch = [dict(suggestions[0]), dict(fabricated[0])]
                    runs_mid, sugs_mid, refs_mid = table_counts()
                    try:
                        ai_svc.run_fake_suggestions(
                            ep, src["item_id"], suggestions=mixed_batch,
                            created_by=uid, prompt_name="coding")
                        mixed_error = "mixed batch was accepted"
                    except ValueError as exc:
                        mixed_error = str(exc)
                    runs_after, sugs_after, refs_after = table_counts()
                    mixed_zero_rows = (runs_after == runs_mid
                                       and sugs_after == sugs_mid
                                       and refs_after == refs_mid)
                    mixed_rejected = (
                        "not verbatim" in mixed_error and mixed_zero_rows)
                    if mixed_rejected:
                        mixed_batches_rejected += 1
                    else:
                        failures.append(
                            f"{fx['id']}: mixed batch not rejected cleanly "
                            f"(reason={mixed_error!r}, "
                            f"zero_rows={mixed_zero_rows})")
                if not grounded_ok:
                    failures.append(f"{fx['id']}: expected verbatim suggestion ungrounded")
                if not suggested_ok:
                    failures.append(f"{fx['id']}: suggestions not initially suggested")

                tokens_in = int(run.get("tokens_in") or 0)
                tokens_out = int(run.get("tokens_out") or 0)
                cost = float(run.get("cost_usd") or 0.0)
                total_latency_ms += latency_ms
                total_tokens_in += tokens_in
                total_tokens_out += tokens_out
                total_cost += cost
                fixture_results.append({
                    "id": fx["id"],
                    "name": fx.get("name", fx["id"]),
                    "run_id": run["id"],
                    "suggestions": len(sugs),
                    "expected_suggestions": expected_count,
                    "suggestions_match": suggestions_match,
                    "grounded": sum(1 for s in sugs if s.get("grounded")),
                    "all_grounded": grounded_ok,
                    "initially_suggested": suggested_ok,
                    "unconfirmed_writes": refs_before_confirm,
                    "confirmed": confirmed_here,
                    "confirmed_valid": confirmed_quote_ok,
                    "fabricated_batches": 1 if fabricated else 0,
                    "fabricated_rejected": fab_rejected,
                    "fabricated_error": fab_error,
                    "mixed_batches": 1 if has_mixed else 0,
                    "mixed_batch_rejected": mixed_rejected,
                    "mixed_error": mixed_error,
                    "latency_ms": round(latency_ms, 3),
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                    "cost_usd": round(cost, 6),
                    "runs_before": runs_before,
                })

            # Every reference in the project must have been created by an
            # explicit confirmation captured above (catches unlinked/null-id
            # rows and missing confirmations).
            all_refs = ep.query(
                "SELECT id, ai_suggestion_id, source_id, code_id, start_x, "
                "length_x FROM coding_references")
            ref_ids = {r["id"] for r in all_refs}
            unexpected_refs = [
                r for r in all_refs if r["id"] not in confirmed_ref_ids]
            unconfirmed_ref_ids.update(r["id"] for r in unexpected_refs)
            if unexpected_refs:
                failures.append(
                    f"{len(unexpected_refs)} reference(s) were not created by "
                    "an explicit confirmation")
            missing_confirmed = sorted(confirmed_ref_ids - ref_ids)
            refs_consistent = bool(
                expected_confirmed_total > 0
                and not unexpected_refs and not missing_confirmed
                and len(all_refs) == expected_confirmed_total
                and confirmed_total == expected_confirmed_total
                and len(confirmed_ref_ids) == expected_confirmed_total)
            if not refs_consistent:
                failures.append(
                    "confirmed references inconsistent "
                    f"(expected={expected_confirmed_total}, rows={len(all_refs)}, "
                    f"confirmed={confirmed_total}, "
                    f"missing={len(missing_confirmed)})")
            if include_governance:
                governance = _governance_report(
                    ep, uid, first_source_id=first_source_id,
                    first_consent_id=first_consent_id,
                    first_run_id=first_run_id,
                    first_suggestion_id=first_suggestion_id,
                    first_ref_id=first_ref_id,
                    expected_runs=len(fxs),
                    expected_confirmed=expected_confirmed_total,
                    allowed_ref_ids=confirmed_ref_ids)
                failures.extend(governance["failures"])
                # Governance exercises preview and withdrawal after the main
                # reference audit; any reference that appears during it outside
                # the explicit confirmation set must fail the benchmark, even if
                # withdrawal purged that foreign row from the withdrawn source.
                gov_foreign = set(governance.get("foreign_ref_ids") or [])
                post_foreign = {
                    r["id"] for r in ep.query(
                        "SELECT id FROM coding_references")
                    if r["id"] not in confirmed_ref_ids}
                new_foreign = sorted(
                    (gov_foreign | post_foreign) - unconfirmed_ref_ids)
                if new_foreign:
                    unconfirmed_ref_ids.update(new_foreign)
                    refs_consistent = False
                    failures.append(
                        f"{len(new_foreign)} reference(s) appeared during "
                        "governance validation outside explicit confirmation")
                if gov_foreign:
                    refs_consistent = False
        finally:
            ep.close()
    unconfirmed_writes = len(unconfirmed_ref_ids)
    references_total = len(confirmed_ref_ids | unconfirmed_ref_ids)

    expected_runs = len(fxs)
    fixture_count_ok = bool(fxs) and len(fixture_results) == expected_runs
    checks = {
        "fixtures_present": fixture_count_ok,
        "grounding_metrics_defined": bool(
            grounding["metrics_defined"]
            and grounding["fabricated_total"] > 0),
        "grounding_perfect": bool(
            grounding["metrics_defined"]
            and grounding["precision"] == 1.0
            and grounding["recall"] == 1.0
            and grounding["fabricated_grounded"] == 0),
        "all_suggestions_match": bool(
            fixture_count_ok
            and all(r["suggestions_match"] for r in fixture_results)),
        "all_runs_grounded": bool(
            fixture_count_ok
            and all(r["all_grounded"] for r in fixture_results)),
        "zero_unconfirmed_writes": unconfirmed_writes == 0,
        "all_references_confirmed": refs_consistent,
        "all_confirmed_valid": bool(
            fixture_count_ok
            and expected_confirmed_total > 0
            and confirmed_total == expected_confirmed_total
            and all(r["confirmed_valid"] for r in fixture_results)),
        "fabricated_batches_rejected": bool(
            expected_fabricated_batches == expected_runs
            and fabricated_batches_rejected == expected_fabricated_batches),
        "mixed_batches_rejected": bool(
            expected_mixed_batches > 0
            and mixed_batches_rejected == expected_mixed_batches),
        "prompt_regression_passed": bool(prompt["all_passed"]),
    }
    if include_governance:
        checks.update({
            "permission_gating_ok": bool(
                governance["checks"].get("consent_pending_blocked")
                and governance["checks"].get("consent_granted_allowed")
                and governance["checks"].get("preview_pending_blocked")
                and governance["checks"].get("preview_granted_allowed")),
            "audit_chain_ok": bool(governance["checks"].get("audit_chain_ok")),
            "audit_events_match_expected": bool(
                governance["checks"].get("audit_events_match_expected")),
            "withdrawal_purge_ok": bool(
                governance["checks"].get("withdrawal_cleanup_ok")
                and governance["checks"].get("withdrawn_run_removed")
                and governance["checks"].get("withdrawn_suggestion_removed")
                and governance["checks"].get("withdrawn_reference_removed")),
        })
    ok = all(bool(v) for v in checks.values()) and not failures
    return {
        "version": 1,
        "benchmark": "qualix-ai-11",
        "generated_at": generated_at,
        "fixtures_declared": len(fxs),
        "grounding": grounding,
        "fake_run": {
            "runs": run_total,
            "suggestions_expected": sum(
                r["expected_suggestions"] for r in fixture_results),
            "suggestions_returned": sum(
                r["suggestions"] for r in fixture_results),
            "suggestions_grounded": sum(r["grounded"] for r in fixture_results),
            "suggestions_match": bool(
                fixture_results
                and all(r["suggestions_match"] for r in fixture_results)),
            "confirmed_expected": expected_confirmed_total,
            "confirmed": confirmed_total,
            "unconfirmed_writes": unconfirmed_writes,
            "references_total": references_total,
            "fabricated_batches_expected": expected_fabricated_batches,
            "fabricated_batches": sum(r["fabricated_batches"]
                                      for r in fixture_results),
            "fabricated_batches_rejected": fabricated_batches_rejected,
            "mixed_batches_expected": expected_mixed_batches,
            "mixed_batches_rejected": mixed_batches_rejected,
        },
        "prompt_regression": prompt,
        "governance": governance,
        "performance": {
            "total_latency_ms": round(total_latency_ms, 3),
            "avg_latency_ms": round(total_latency_ms / max(1, len(fixture_results)), 3),
            "total_tokens_in": total_tokens_in,
            "total_tokens_out": total_tokens_out,
            "total_cost_usd": round(total_cost, 6),
            "provider": "fake (offline, deterministic, zero cost)",
        },
        "fixtures": fixture_results,
        "checks": checks,
        "failures": failures,
        "ok": ok,
    }


def benchmark_markdown(report: dict[str, Any]) -> str:
    """Render a benchmark report as Markdown."""
    g = report["grounding"]
    fr = report["fake_run"]
    perf = report["performance"]

    def metric(value: Any) -> str:
        return "n/a" if value is None else str(value)

    lines = [
        "# qualix AI quality benchmark (AI-11)",
        "",
        f"- Generated: {report['generated_at']}",
        f"- Provider: {perf['provider']}",
        f"- Result: **{'PASS' if report['ok'] else 'FAIL'}**",
        f"- Fixtures: {report['fixtures_declared']}",
        "",
        "## Grounding",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Cases | {g['cases']} |",
        f"| Precision | {metric(g['precision'])} |",
        f"| Recall | {metric(g['recall'])} |",
        f"| Accuracy | {metric(g['accuracy'])} |",
        f"| Metrics defined | {g.get('metrics_defined')} |",
        f"| True positives / false positives | {g['tp']} / {g['fp']} |",
        f"| Fabricated quotes detected | {g['fabricated_detected']} / {g['fabricated_total']} |",
        "",
        "## Fake provider runs",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Runs | {fr['runs']} |",
        f"| Suggestions expected / returned | {fr.get('suggestions_expected')} / {fr.get('suggestions_returned')} |",
        f"| Grounded suggestions | {fr['suggestions_grounded']} |",
        f"| Human-confirmed suggestions | {fr['confirmed']} / {fr.get('confirmed_expected')} |",
        f"| Unconfirmed writes | {fr['unconfirmed_writes']} |",
        f"| Fabricated batches rejected | {fr['fabricated_batches_rejected']} / {fr.get('fabricated_batches_expected', fr['fabricated_batches'])} |",
        f"| Mixed valid+fabricated rejected | {fr.get('mixed_batches_rejected')} / {fr.get('mixed_batches_expected')} |",
        "",
        "## Fixtures",
        "",
        "| Fixture | Suggestions | Grounded | Confirmed | Fabricated rejected | Latency ms |",
        "|---|---|---|---|---|---|",
    ]
    for row in report["fixtures"]:
        lines.append(
            f"| {row['name']} | {row['suggestions']} | {row['grounded']} | "
            f"{row['confirmed']} | {'yes' if row['fabricated_rejected'] else 'NO'} | "
            f"{row['latency_ms']} |")
    prompt = report["prompt_regression"]
    lines += [
        "",
        "## Prompt regression",
        "",
        f"- Cases passed: {prompt['passed']} / {prompt['cases']}",
        f"- All passed: {'yes' if prompt['all_passed'] else 'NO'}",
    ]
    for row in prompt["results"]:
        lines.append(
            f"  - `{row['fixture_id']}` template={row['prompt_template']!r}: "
            f"{'PASS' if row['passed'] else 'FAIL'} (`{row['actual_hash'][:12]}…`)")
    gov = report["governance"]
    lines += ["", "## Governance", ""]
    for key, value in gov.get("checks", {}).items():
        lines.append(f"- {key}: {value}")
    lines += [
        "",
        "## Performance / cost",
        "",
        f"- Total latency: {perf['total_latency_ms']} ms (avg {perf['avg_latency_ms']} ms)",
        f"- Tokens in/out: {perf['total_tokens_in']} / {perf['total_tokens_out']}",
        f"- Total cost: ${perf['total_cost_usd']}",
        "",
        "## Checks",
        "",
    ]
    for key, value in report["checks"].items():
        lines.append(f"- {'PASS' if value else 'FAIL'} — {key}")
    if report.get("failures"):
        lines += ["", "## Failures", ""]
        lines.extend(f"- {msg}" for msg in report["failures"])
    lines.append("")
    return "\n".join(lines)


def benchmark_json(report: dict[str, Any]) -> str:
    return json.dumps(report, ensure_ascii=False, indent=2) + "\n"
