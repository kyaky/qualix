"""Deterministic AI autonomy policy, exception queue and guided confirmation (AI-05).

Modes
-----
* ``review`` (default): every suggestion needs an explicit human decision.
* ``cruise``: policy-matching suggestions are auto-confirmed by the
  deterministic policy; everything else goes to the human exception queue.
* ``full_auto`` (hidden by default; requires the explicit acknowledgement
  phrase ``ENABLE FULL AUTO``): policy-matching suggestions are auto-confirmed
  and clearly unsafe/low-value outputs (ungrounded, low confidence, code not
  allowed/denied/missing) are auto-rejected; safety/limit cases still go to
  the exception queue for a human.

Every auto-confirmation/rejection uses the normal human decision commands
(``ai.confirm`` / ``ai.reject``), so it is journaled, audited with
``decision_source="autonomy"`` and reversible with the normal undo/redo stack.
Exception entries contain only ids, reason, confidence and timestamps — never
source text, quotes, rationales or participant identifiers.
"""

from __future__ import annotations

import copy
import json
import math
import re
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

from ..db import ConflictError, Project, new_id, utcnow
from . import ai as ai_svc
from . import audit as audit_svc
from . import privacy as privacy_svc
from . import sources as sources_svc

AUTONOMY_MODES = ("review", "cruise", "full_auto")
CONFIRM_PHRASES = {
    "cruise": "ENABLE CRUISE",
    "full_auto": "ENABLE FULL AUTO",
}
UNLOCK_PHRASE = "UNLOCK AUTONOMY"
FULL_AUTO_MAX_DAYS = 30
AUTONOMY_ACTOR = "ai-autonomy-policy"
_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
POLICY_KEYS = (
    "min_confidence", "max_auto_confirms_per_run",
    "max_auto_confirms_per_source", "allowed_code_ids", "denied_code_ids",
    "require_consent", "allowed_code_ids_exhausted",
)
DEFAULT_POLICY: dict[str, Any] = {
    "min_confidence": 0.9,
    "max_auto_confirms_per_run": 10,
    "max_auto_confirms_per_source": 5,
    "allowed_code_ids": [],
    "denied_code_ids": [],
    "require_consent": True,
    # True only when a rewrite (merge/delete) removed the last allowed code:
    # an empty allowlist normally means unrestricted, but this flag keeps the
    # restriction (block all auto-confirmations) until a human saves a policy.
    "allowed_code_ids_exhausted": False,
}
_DEFAULT_AUTONOMY: dict[str, Any] = {
    "mode": "review",
    "policy": dict(DEFAULT_POLICY),
    "locked": False,
    "locked_by": None,
    "locked_reason": "",
    "locked_at": None,
    "exceptions": [],
    "decisions": [],
    "full_auto_authorized_by": None,
    "full_auto_authorized_at": None,
    "full_auto_expires_at": None,
    "updated_at": None,
}
_REJECTABLE_FULL_AUTO = frozenset({
    "ungrounded", "low_confidence", "invalid_confidence", "code_missing",
    "code_denied", "code_not_allowed",
})


def _ai_cfg(project: Project) -> dict[str, Any]:
    settings = project.settings()
    cfg = settings.get("ai")
    return dict(cfg) if isinstance(cfg, dict) else {}


def _safe_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _now_text() -> str:
    return utcnow()


def _parse_timestamp(value: Any, *, name: str) -> str:
    if not isinstance(value, str) or not _TS_RE.match(value.strip()):
        raise ValueError(f"{name} must be YYYY-MM-DDTHH:MM:SSZ")
    text = value.strip()
    try:
        parsed = datetime.strptime(text, _TS_FORMAT)
    except ValueError as exc:
        raise ValueError(f"{name} must be YYYY-MM-DDTHH:MM:SSZ") from exc
    if parsed.strftime(_TS_FORMAT) != text:
        raise ValueError(f"{name} must be YYYY-MM-DDTHH:MM:SSZ")
    return text


def _owner_id(project: Project) -> str | None:
    reserved_ai = "00000000-0000-0000-0000-0000000000a1"
    row = project.query_one(
        "SELECT id FROM users WHERE role = 'owner' AND disabled = 0 "
        "AND merged_into_id IS NULL AND id != ? ORDER BY created_at, id LIMIT 1",
        (reserved_ai,))
    if row is None:
        row = project.query_one(
            "SELECT id FROM users WHERE disabled = 0 AND merged_into_id IS NULL "
            "AND id != ? ORDER BY created_at, id LIMIT 1", (reserved_ai,))
    return row["id"] if row is not None else None


def _valid_timestamp(value: Any) -> str | None:
    if not isinstance(value, str) or not _TS_RE.fullmatch(value.strip()):
        return None
    text = value.strip()
    try:
        parsed = datetime.strptime(text, _TS_FORMAT)
    except ValueError:
        return None
    if parsed.strftime(_TS_FORMAT) != text:
        return None
    return text


def _full_auto_authorized(auto: dict[str, Any], now: str | None = None,
                          owner_id: str | None = None) -> bool:
    """Whether full_auto has a valid, unexpired, owner-granted authorization."""
    if owner_id is None:
        # A project without a current owner has no authority to grant
        # full_auto; legacy/orphaned settings stay in review mode.
        return False
    expires = _valid_timestamp(auto.get("full_auto_expires_at"))
    authorized_at = _valid_timestamp(auto.get("full_auto_authorized_at"))
    authorized_by = auto.get("full_auto_authorized_by")
    if expires is None or authorized_at is None:
        return False
    if not isinstance(authorized_by, str) or authorized_by != owner_id:
        return False
    now_text = now or _now_text()
    if authorized_at > now_text or expires <= now_text:
        return False
    try:
        auth_dt = datetime.strptime(authorized_at, _TS_FORMAT)
        exp_dt = datetime.strptime(expires, _TS_FORMAT)
    except ValueError:
        return False
    if auth_dt >= exp_dt:
        return False
    max_expiry = (auth_dt + timedelta(days=FULL_AUTO_MAX_DAYS)).strftime(
        _TS_FORMAT)
    if expires > max_expiry:
        return False
    return True


def _effective_mode(auto: dict[str, Any], now: str | None = None,
                    owner_id: str | None = None) -> str:
    mode = auto.get("mode")
    if mode not in AUTONOMY_MODES:
        mode = "review"
    if mode == "full_auto" and not _full_auto_authorized(
            auto, now, owner_id):
        return "review"
    return mode


def _sanitize_policy(raw: Any) -> dict[str, Any]:
    out = copy.deepcopy(DEFAULT_POLICY)
    if not isinstance(raw, dict):
        return out
    out["allowed_code_ids_exhausted"] = raw.get(
        "allowed_code_ids_exhausted") is True
    try:
        conf = float(raw.get("min_confidence", out["min_confidence"]))
        if math.isfinite(conf) and 0.0 <= conf <= 1.0:
            out["min_confidence"] = conf
    except (TypeError, ValueError, OverflowError):
        pass
    for key in ("max_auto_confirms_per_run", "max_auto_confirms_per_source"):
        value = raw.get(key, out[key])
        if isinstance(value, int) and not isinstance(value, bool) \
                and 1 <= value <= 1000:
            out[key] = value
    for key in ("allowed_code_ids", "denied_code_ids"):
        value = raw.get(key)
        if isinstance(value, list):
            clean: list[str] = []
            for item in value:
                if (isinstance(item, str) and item.strip()
                        and _ID_RE.fullmatch(item.strip())):
                    if item.strip() not in clean:
                        clean.append(item.strip())
            out[key] = clean[:1000]
    if isinstance(raw.get("require_consent"), bool):
        out["require_consent"] = raw["require_consent"]
    return out


def _sanitize_exception(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    for key in ("id", "suggestion_id", "source_id", "reason"):
        if not isinstance(item.get(key), str) or not item[key]:
            return None
    reason = item["reason"]
    if len(reason) > 100:
        reason = reason[:100]
    status = item.get("status")
    if status not in ("open", "resolved", "dismissed", "stale"):
        status = "open"
    out = {
        "id": item["id"],
        "suggestion_id": item["suggestion_id"],
        "source_id": item["source_id"],
        "run_id": item.get("run_id") if isinstance(item.get("run_id"), str) else None,
        "code_id": item.get("code_id")
        if isinstance(item.get("code_id"), str) else None,
        "reason": reason,
        "status": status,
        "confidence": item.get("confidence")
        if isinstance(item.get("confidence"), (int, float))
        and not isinstance(item.get("confidence"), bool) else None,
        "created_at": item.get("created_at")
        if isinstance(item.get("created_at"), str) else "",
        "updated_at": item.get("updated_at")
        if isinstance(item.get("updated_at"), str) else "",
        "resolution": item.get("resolution")
        if isinstance(item.get("resolution"), str) else None,
        "resolved_by": item.get("resolved_by")
        if isinstance(item.get("resolved_by"), str) else None,
        "resolved_at": item.get("resolved_at")
        if isinstance(item.get("resolved_at"), str) else None,
    }
    return out


def _sanitize_autonomy(raw: Any) -> dict[str, Any]:
    out = copy.deepcopy(_DEFAULT_AUTONOMY)
    if not isinstance(raw, dict):
        return out
    if raw.get("mode") in AUTONOMY_MODES:
        out["mode"] = raw["mode"]
    out["policy"] = _sanitize_policy(raw.get("policy"))
    out["locked"] = raw.get("locked") is True
    out["locked_by"] = raw.get("locked_by") if isinstance(
        raw.get("locked_by"), str) else None
    out["locked_reason"] = raw.get("locked_reason") if isinstance(
        raw.get("locked_reason"), str) else ""
    out["locked_at"] = raw.get("locked_at") if isinstance(
        raw.get("locked_at"), str) else None
    for key in ("full_auto_authorized_by", "full_auto_authorized_at",
                "full_auto_expires_at"):
        out[key] = raw.get(key) if isinstance(raw.get(key), str) else None
    out["updated_at"] = raw.get("updated_at") if isinstance(
        raw.get("updated_at"), str) else None
    exceptions = []
    if isinstance(raw.get("exceptions"), list):
        for entry in raw["exceptions"]:
            sanitized = _sanitize_exception(entry)
            if sanitized is not None:
                exceptions.append(sanitized)
    out["exceptions"] = exceptions
    decisions = []
    if isinstance(raw.get("decisions"), list):
        for item in raw["decisions"]:
            if not isinstance(item, dict):
                continue
            sid = item.get("suggestion_id")
            choice = item.get("decision")
            source = item.get("decision_source")
            if (not isinstance(sid, str) or not sid or choice not in
                    ("confirmed", "rejected") or source not in
                    ("human", "autonomy")):
                continue
            decisions.append({
                "suggestion_id": sid,
                "run_id": item.get("run_id") if isinstance(
                    item.get("run_id"), str) else None,
                "source_id": item.get("source_id") if isinstance(
                    item.get("source_id"), str) else None,
                "code_id": item.get("code_id") if isinstance(
                    item.get("code_id"), str) else None,
                "decision_source": source,
                "decision": choice,
                "at": item.get("at") if isinstance(item.get("at"), str) else "",
            })
    out["decisions"] = decisions
    return out


def _autonomy(project: Project) -> dict[str, Any]:
    return _sanitize_autonomy(_ai_cfg(project).get("autonomy"))


def _check_user(project: Project, user_id: str | None) -> str:
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("user_id is required for this action")
    if project.query_one("SELECT 1 FROM users WHERE id = ?", (user_id,)) is None:
        raise ValueError(f"user_id not found: {user_id}")
    return user_id


def _require_owner(project: Project, user_id: str | None) -> str:
    actor = _check_user(project, user_id)
    owner = _owner_id(project)
    if owner is None or actor != owner:
        raise PermissionError(
            "this AI autonomy action requires the project owner")
    return actor


def _public_exception(item: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in item.items()}


def _policy_code_label(project: Project, code_id: str) -> str:
    row = project.query_one(
        "SELECT name, hierarchical_name, type, code_role FROM items WHERE id = ?",
        (code_id,))
    if row is None:
        return code_id
    return row["hierarchical_name"] or row["name"] or code_id


def _validate_policy(raw: Any, base: dict[str, Any] | None = None,
                     project: Project | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("policy must be an object")
    unknown = sorted(set(raw) - set(POLICY_KEYS))
    if unknown:
        raise ValueError(f"unknown policy field(s): {', '.join(unknown)}")
    out = copy.deepcopy(base if base is not None else DEFAULT_POLICY)
    if "min_confidence" in raw:
        value = raw["min_confidence"]
        number = _safe_float(value)
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or number is None or not 0.0 <= number <= 1.0):
            raise ValueError("min_confidence must be a finite number in [0, 1]")
        out["min_confidence"] = number
    for key in ("max_auto_confirms_per_run", "max_auto_confirms_per_source"):
        if key in raw:
            value = raw[key]
            if (isinstance(value, bool) or not isinstance(value, int)
                    or not 1 <= value <= 1000):
                raise ValueError(f"{key} must be an integer between 1 and 1000")
            out[key] = value
    for key in ("allowed_code_ids", "denied_code_ids"):
        if key in raw:
            value = raw[key]
            if not isinstance(value, list) or len(value) > 1000:
                raise ValueError(f"{key} must be a list of up to 1000 code ids")
            clean: list[str] = []
            for item in value:
                if (not isinstance(item, str) or not item.strip()
                        or not _ID_RE.fullmatch(item.strip())):
                    raise ValueError(
                        f"{key} must contain UUID code ids")
                if item.strip() not in clean:
                    clean.append(item.strip())
            out[key] = clean
    if "require_consent" in raw:
        if not isinstance(raw["require_consent"], bool):
            raise ValueError("require_consent must be a boolean")
        out["require_consent"] = raw["require_consent"]
    if "allowed_code_ids_exhausted" in raw:
        if not isinstance(raw["allowed_code_ids_exhausted"], bool):
            raise ValueError(
                "allowed_code_ids_exhausted must be a boolean")
        out["allowed_code_ids_exhausted"] = raw["allowed_code_ids_exhausted"]
    if out["allowed_code_ids"]:
        # A non-empty allowlist always wins over a stale exhausted marker.
        out["allowed_code_ids_exhausted"] = False
    overlap = set(out["allowed_code_ids"]) & set(out["denied_code_ids"])
    if project is not None:
        labels: dict[str, str] = {}
        for key in ("allowed_code_ids", "denied_code_ids"):
            for cid in out[key]:
                row = project.query_one(
                    "SELECT name, hierarchical_name, type, code_role "
                    "FROM items WHERE id = ?", (cid,))
                if row is None:
                    raise ValueError(
                        f"{key} references unknown code: {cid}")
                label = row["hierarchical_name"] or row["name"] or cid
                if row["type"] != "code":
                    raise ValueError(
                        f"{key} must reference a code, not another item: {label}")
                if (row["code_role"] or "theme") == "category":
                    raise ValueError(
                        f"{key} cannot include a category; choose a subcode: "
                        f"{label}")
                labels[cid] = label
        if overlap:
            raise ValueError(
                "a code cannot be both allowed and denied: "
                + ", ".join(labels[c] for c in out["allowed_code_ids"]
                            if c in overlap))
    elif overlap:
        raise ValueError("a code id cannot be both allowed and denied")
    return out


def rewrite_code_references(project: Project, mapping: dict[str, str | None],
                            *, denied_wins: bool = True,
                            user_id: str | None = None) -> dict[str, Any]:
    """Rewrite autonomy allow/deny code ids after merge or delete.

    ``mapping`` maps old code ids to replacement ids (or ``None`` when a code
    was deleted with no replacement).  Duplicates collapse; with
    ``denied_wins=True`` a code that becomes both allowed and denied is kept
    only in the denied list.  Records one audited ``ai.autonomy.changed``
    event when anything changes; returns ``{changed, policy, removed}``.
    """
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if not isinstance(mapping, dict):
        raise ValueError("mapping must be an object of code ids")
    clean_map: dict[str, str | None] = {}
    for old, new in mapping.items():
        if not isinstance(old, str) or not old.strip():
            raise ValueError("mapping keys must be non-empty code ids")
        if new is not None and (not isinstance(new, str) or not new.strip()):
            raise ValueError("mapping values must be code ids or null")
        clean_map[old.strip()] = new.strip() if isinstance(new, str) else None
    changed = False
    removed: dict[str, list[str]] = {}
    with project.transaction():
        cfg = _ai_cfg(project)
        raw_auto = cfg.get("autonomy")
        if not isinstance(raw_auto, dict):
            return {"changed": False,
                    "policy": _sanitize_autonomy(raw_auto).get("policy"),
                    "removed": {}}
        auto_view = _sanitize_autonomy(raw_auto)
        if auto_view.get("locked") is True:
            raise PermissionError(
                "AI autonomy is locked by an administrator; policy cannot be "
                "rewritten until it is explicitly unlocked")
        owner = _owner_id(project)
        if _effective_mode(auto_view, owner_id=owner) == "full_auto":
            if user_id is None or user_id != owner:
                raise PermissionError(
                    "rewriting AI autonomy policy in full_auto mode requires "
                    "the project owner")
        sources: list[dict[str, Any]] = []
        if isinstance(raw_auto.get("policy"), dict):
            sources.append(raw_auto["policy"])
        sources.append(raw_auto)
        for source in sources:
            if not any(k in source for k in (
                    "allowed_code_ids", "denied_code_ids")):
                continue
            def _apply(vals: Any, key: str) -> tuple[list[str], bool]:
                if not isinstance(vals, list):
                    return [], False
                out: list[str] = []
                seen: set[str] = set()
                hit = False
                for value in vals:
                    if not isinstance(value, str):
                        continue
                    new_val = clean_map.get(value, value)
                    if new_val is None:
                        hit = True
                        removed.setdefault(key, []).append(value)
                        continue
                    if new_val != value:
                        hit = True
                        removed.setdefault(key, []).append(value)
                    if new_val in seen:
                        hit = True
                        continue
                    seen.add(new_val)
                    out.append(new_val)
                return out, hit
            allowed, hit_a = _apply(source.get("allowed_code_ids") or [],
                                    "allowed_code_ids")
            denied, hit_d = _apply(source.get("denied_code_ids") or [],
                                   "denied_code_ids")
            was_restricted = bool(source.get("allowed_code_ids"))
            conflict = set(allowed) & set(denied)
            if conflict:
                if denied_wins:
                    allowed = [x for x in allowed if x not in conflict]
                else:
                    denied = [x for x in denied if x not in conflict]
                hit_a = hit_d = True
            exhausted = bool(source.get("allowed_code_ids_exhausted")) and not allowed
            if was_restricted and not allowed and not source.get(
                    "allowed_code_ids_exhausted"):
                # Removing the last allowed code must not silently turn the
                # allowlist into "unrestricted": block auto-confirmation until
                # a human saves a new policy.
                exhausted = True
                hit_a = True
            if allowed:
                exhausted = False
            if hit_a or hit_d or bool(exhausted) != bool(
                    source.get("allowed_code_ids_exhausted")):
                source["allowed_code_ids"] = allowed
                source["denied_code_ids"] = denied
                source["allowed_code_ids_exhausted"] = exhausted
                changed = True
        if changed:
            cfg["autonomy"] = raw_auto
            project.update_settings(ai=cfg)
            audit_svc.record_event(
                project, "ai.autonomy.changed", user_id=user_id,
                detail={"reason": "code_rewrite",
                        "mapping": clean_map,
                        "policy": raw_auto.get("policy", raw_auto),
                        "denied_wins": bool(denied_wins)})
    policy_raw = raw_auto.get("policy") if isinstance(
        raw_auto.get("policy"), dict) else raw_auto
    return {"changed": changed, "policy": _sanitize_policy(policy_raw),
            "removed": {k: sorted(set(v)) for k, v in removed.items()} if changed else {}}


@contextmanager
def _read_snapshot(project: Project):
    """Reuse an active transaction snapshot or hold one for a consistent read."""
    own_tx = not project.conn.in_transaction
    if own_tx:
        project.conn.execute("BEGIN DEFERRED")
    try:
        yield
    finally:
        if own_tx and project.conn.in_transaction:
            try:
                project.conn.rollback()
            except Exception:
                pass


def _latest_decision_sources(
        project: Project,
        statuses: dict[str, tuple[str, str | None, str | None]],
) -> dict[str, str]:
    """Latest human/autonomy source matching each suggestion's current outcome."""
    desired: dict[str, str] = {}
    for sid, (status, _by, _at) in statuses.items():
        if status in ("confirmed", "rejected"):
            desired[sid] = status
    if not desired:
        return {}
    result: dict[str, str] = {}
    settings = project.settings()
    top_log = settings.get("ai_decisions") if isinstance(settings, dict) else None
    ai_cfg = settings.get("ai") if isinstance(settings, dict) else None
    auto_cfg = (ai_cfg.get("autonomy")
                if isinstance(ai_cfg, dict) else None)
    legacy_log = (auto_cfg.get("decisions")
                  if isinstance(auto_cfg, dict) else None)
    for log in (legacy_log, top_log):
        for entry in (log if isinstance(log, list) else []):
            if not isinstance(entry, dict):
                continue
            sid = entry.get("suggestion_id")
            source = entry.get("decision_source")
            if (sid in desired and entry.get("decision") == desired[sid]
                    and source in ("human", "autonomy")):
                result[sid] = source
    missing = set(desired) - set(result)
    if missing:
        for row in project.query(
                "SELECT event_type, detail FROM event_log "
                "WHERE event_type IN ('ai.suggestion_confirmed', "
                "'ai.suggestion_rejected') ORDER BY seq ASC"):
            decision = ("confirmed"
                        if row["event_type"] == "ai.suggestion_confirmed"
                        else "rejected")
            try:
                detail = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                detail = {}
            if not isinstance(detail, dict):
                continue
            sid = detail.get("suggestion_id")
            if sid in missing and desired.get(sid) == decision:
                source = detail.get("decision_source")
                result[sid] = source if source in ("human", "autonomy") else "human"
    return result


def _reconcile_exceptions(project: Project, auto: dict[str, Any]) -> bool:
    """Align queue entries with current suggestion states (undo/source edits)."""
    with _read_snapshot(project):
        return _reconcile_exceptions_inner(project, auto)


def _reconcile_exceptions_inner(project: Project, auto: dict[str, Any]) -> bool:
    entries = auto.get("exceptions")
    if not isinstance(entries, list) or not entries:
        return False
    ids = sorted({e["suggestion_id"] for e in entries if isinstance(e, dict)
                  and isinstance(e.get("suggestion_id"), str)})
    statuses: dict[str, tuple[str, str | None, str | None]] = {}
    for start in range(0, len(ids), 400):
        chunk = ids[start:start + 400]
        ph = ",".join("?" for _ in chunk)
        for row in project.query(
                f"SELECT id, status, decided_by, decided_at FROM ai_suggestions "
                f"WHERE id IN ({ph})", chunk):
            statuses[row["id"]] = (
                row["status"], row["decided_by"], row["decided_at"])
    latest_sources = _latest_decision_sources(project, statuses)
    now = utcnow()
    changed = False
    kept: list[dict[str, Any]] = []
    reopenable = ("confirmed", "rejected", "auto_confirmed", "auto_rejected")
    for entry in entries:
        if not isinstance(entry, dict):
            changed = True
            continue
        sid = entry.get("suggestion_id")
        info = statuses.get(sid)
        if info is None:
            # Suggestion no longer exists (e.g. ai.run undone or withdrawn).
            changed = True
            continue
        status, decided_by, decided_at = info
        is_auto = latest_sources.get(sid) == "autonomy"
        expected = ("auto_" + status) if is_auto and status in (
            "confirmed", "rejected") else status
        expected_by = None if is_auto else decided_by
        decision_at = (decided_at if isinstance(decided_at, str) and decided_at
                       else now)

        if entry["status"] == "open" and status == "stale":
            entry["status"] = "stale"
            entry["resolution"] = "stale"
            entry["resolved_at"] = now
            entry["updated_at"] = now
            changed = True
        elif entry["status"] == "open" and status in ("confirmed", "rejected"):
            entry["status"] = "resolved"
            entry["resolution"] = expected
            entry["resolved_by"] = expected_by
            entry["resolved_at"] = decision_at
            entry["updated_at"] = now
            changed = True
        elif (entry["status"] == "resolved"
              and entry.get("resolution") in reopenable
              and status == "suggested"):
            entry["status"] = "open"
            entry["resolution"] = None
            entry["resolved_by"] = None
            entry["resolved_at"] = None
            entry["updated_at"] = now
            changed = True
        elif (entry["status"] == "resolved"
              and entry.get("resolution") in reopenable
              and status == "stale"):
            entry["status"] = "stale"
            entry["resolution"] = "stale"
            entry["resolved_by"] = expected_by
            entry["resolved_at"] = now
            entry["updated_at"] = now
            changed = True
        elif (entry["status"] == "resolved"
              and entry.get("resolution") in reopenable
              and status in ("confirmed", "rejected")):
            if entry.get("resolution") != expected:
                entry["resolution"] = expected
                entry["resolved_by"] = expected_by
                entry["resolved_at"] = decision_at
                entry["updated_at"] = now
                changed = True
            elif (entry.get("resolved_by") != expected_by
                  or entry.get("resolved_at") != decision_at):
                entry["resolved_by"] = expected_by
                entry["resolved_at"] = decision_at
                entry["updated_at"] = now
                changed = True
        elif (entry["status"] == "stale"
              and status == "suggested"):
            # Undoing a source edit restores the suggestion; reopen the queue
            # entry instead of leaving it stuck as stale.
            entry["status"] = "open"
            entry["resolution"] = None
            entry["resolved_by"] = None
            entry["resolved_at"] = None
            entry["updated_at"] = now
            changed = True
        elif (entry["status"] == "stale"
              and status in ("confirmed", "rejected")):
            entry["status"] = "resolved"
            entry["resolution"] = expected
            entry["resolved_by"] = expected_by
            entry["resolved_at"] = decision_at
            entry["updated_at"] = now
            changed = True
        kept.append(entry)
    if len(kept) != len(entries):
        changed = True
    auto["exceptions"] = kept
    return changed


def settings(project: Project) -> dict[str, Any]:
    """Safe autonomy settings, policy, lock state and exception counts."""
    with _read_snapshot(project):
        return _settings_inner(project)


def _settings_inner(project: Project) -> dict[str, Any]:
    auto = _autonomy(project)
    _reconcile_exceptions(project, auto)
    owner = _owner_id(project)
    effective = _effective_mode(auto, owner_id=owner)
    expired = auto["mode"] == "full_auto" and effective == "review"
    open_count = sum(1 for e in auto["exceptions"] if e["status"] == "open")
    return {
        "mode": effective,
        "locked": auto["locked"],
        "locked_by": auto["locked_by"],
        "locked_reason": auto["locked_reason"],
        "locked_at": auto["locked_at"],
        "updated_at": auto["updated_at"],
        "policy": copy.deepcopy(auto["policy"]),
        # full-auto stays hidden by default; the API accepts it only with
        # owner authorization, the acknowledgement phrase and a future expiry.
        "modes": ["review", "cruise"],
        "advanced_modes_hidden": True,
        "default_mode": "review",
        "full_auto_default_hidden": True,
        "full_auto_expired": expired,
        "full_auto_active": effective == "full_auto",
        "full_auto_authorized_by": auto["full_auto_authorized_by"],
        "full_auto_authorized_at": auto["full_auto_authorized_at"],
        "full_auto_expires_at": auto["full_auto_expires_at"],
        "exceptions": {
            "open": open_count,
            "total": len(auto["exceptions"]),
        },
    }


def _validate_expiry(expires_at: Any, now_text: str) -> str:
    text = _parse_timestamp(expires_at, name="expires_at")
    now_dt = datetime.strptime(now_text, _TS_FORMAT).replace(
        tzinfo=timezone.utc)
    exp_dt = datetime.strptime(text, _TS_FORMAT).replace(
        tzinfo=timezone.utc)
    if exp_dt <= now_dt:
        raise ValueError("expires_at must be in the future")
    if exp_dt > now_dt + timedelta(days=FULL_AUTO_MAX_DAYS):
        raise ValueError(
            f"expires_at must be within {FULL_AUTO_MAX_DAYS} days")
    return text


def _expire_if_needed(project: Project, cfg: dict[str, Any],
                      auto: dict[str, Any], now: str,
                      user_id: str | None = None) -> bool:
    if auto.get("mode") != "full_auto":
        return False
    expires = auto.get("full_auto_expires_at")
    owner = _owner_id(project)
    if _effective_mode(auto, now, owner) == "full_auto":
        return False
    auto["mode"] = "review"
    auto["updated_at"] = now
    cfg["autonomy"] = auto
    project.update_settings(ai=cfg)
    audit_svc.record_event(
        project, "ai.autonomy.expired", user_id=user_id,
        detail={"previous_mode": "full_auto", "expires_at": expires,
                "actor": "system", "reverted_to": "review"})
    return True


def set_autonomy(project: Project, *, mode: str | None = None,
                 policy: dict[str, Any] | None = None,
                 confirm: str | None = None,
                 expires_at: str | None = None,
                 user_id: str | None = None) -> dict[str, Any]:
    """Update autonomy mode/policy with actor, phrase and owner/expiry rules."""
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if mode is None and policy is None:
        raise ValueError("mode or policy is required")
    actor = _check_user(project, user_id)
    if mode is not None and mode not in AUTONOMY_MODES:
        raise ValueError("mode must be one of: " + ", ".join(AUTONOMY_MODES))
    if expires_at is not None and mode != "full_auto":
        raise ValueError("expires_at is only valid for full_auto mode")
    with project.transaction():
        cfg = _ai_cfg(project)
        auto = _sanitize_autonomy(cfg.get("autonomy"))
        now = utcnow()
        previous_mode = auto["mode"]
        expired_now = _expire_if_needed(project, cfg, auto, now, actor)
        if auto["locked"]:
            raise PermissionError(
                "AI autonomy is locked by an administrator; unlock explicitly first")
        old_mode = previous_mode
        old_policy = copy.deepcopy(auto["policy"])
        new_mode = mode if mode is not None else auto["mode"]
        if new_mode == "full_auto":
            if actor != _owner_id(project):
                raise PermissionError(
                    "enabling full_auto requires owner authorization")
        if new_mode in CONFIRM_PHRASES:
            required = CONFIRM_PHRASES[new_mode]
            if confirm != required:
                raise ValueError(
                    f"changing to or updating {new_mode} mode requires the "
                    f"explicit acknowledgement phrase {required!r}")
        new_policy = (_validate_policy(policy, base=auto["policy"],
                                       project=project)
                      if policy is not None else None)
        if new_mode == "full_auto":
            if expires_at is not None:
                expiry = _validate_expiry(expires_at, now)
            elif (auto.get("mode") == "full_auto"
                  and isinstance(auto.get("full_auto_expires_at"), str)
                  and auto["full_auto_expires_at"] > now):
                expiry = auto["full_auto_expires_at"]
            else:
                raise ValueError(
                    "full_auto mode requires an explicit future expires_at")
            auto["full_auto_authorized_by"] = actor
            auto["full_auto_authorized_at"] = now
            auto["full_auto_expires_at"] = expiry
        elif new_mode != "full_auto":
            auto["full_auto_authorized_by"] = None
            auto["full_auto_authorized_at"] = None
            auto["full_auto_expires_at"] = None
        if new_policy is not None:
            auto["policy"] = new_policy
        auto["mode"] = new_mode
        auto["updated_at"] = now
        cfg["autonomy"] = auto
        project.update_settings(ai=cfg)
        audit_svc.record_event(
            project, "ai.autonomy.changed", user_id=actor,
            detail={"from_mode": old_mode, "to_mode": new_mode,
                    "actor": actor,
                    "policy_changed": new_policy is not None
                    and new_policy != old_policy,
                    "policy": auto["policy"],
                    "full_auto_expires_at": auto["full_auto_expires_at"]})
    return settings(project)


def lock_autonomy(project: Project, *, locked: bool,
                  actor: str | None = None, reason: str = "",
                  confirm: str | None = None,
                  user_id: str | None = None) -> dict[str, Any]:
    """Owner-controlled lock: freezes autonomy, AI toggles and queue actions."""
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if not isinstance(locked, bool):
        raise ValueError("locked must be a boolean")
    if actor is not None and (not isinstance(actor, str)
                              or not actor.strip() or len(actor) > 200):
        raise ValueError("actor must be a non-empty string (<= 200 chars)")
    if not isinstance(reason, str) or len(reason) > 500:
        raise ValueError("reason must be a string (<= 500 chars)")
    user = _check_user(project, user_id)
    if not locked:
        _require_owner(project, user)
        if confirm != UNLOCK_PHRASE:
            raise ValueError(
                f"unlocking AI autonomy requires the explicit phrase "
                f"{UNLOCK_PHRASE!r}")
    with project.transaction():
        cfg = _ai_cfg(project)
        auto = _sanitize_autonomy(cfg.get("autonomy"))
        now = utcnow()
        auto["locked"] = locked
        auto["locked_by"] = (actor or user) if locked else None
        auto["locked_reason"] = reason if locked else ""
        auto["locked_at"] = now if locked else None
        auto["updated_at"] = now
        cfg["autonomy"] = auto
        project.update_settings(ai=cfg)
        audit_svc.record_event(
            project, "ai.autonomy.locked" if locked else "ai.autonomy.unlocked",
            user_id=user,
            detail={"locked": locked, "actor": actor or user, "reason": reason})
    return settings(project)


def list_exceptions(project: Project, *, status: str = "open"
                    ) -> list[dict[str, Any]]:
    if status not in ("open", "resolved", "dismissed", "stale", "all"):
        raise ValueError(
            "status must be open, resolved, dismissed, stale or all")
    with _read_snapshot(project):
        auto = _autonomy(project)
        _reconcile_exceptions(project, auto)
        entries = auto["exceptions"]
        if status != "all":
            entries = [entry for entry in entries
                       if entry["status"] == status]
        return [_public_exception(entry) for entry in sorted(
            entries, key=lambda e: (e.get("created_at") or "", e["id"]))]


def _policy_reasons(project: Project, suggestion: dict[str, Any],
                    policy: dict[str, Any]) -> tuple[str | None, str]:
    """Return (reason, safety-kind) for the first failed deterministic rule."""
    if not suggestion.get("grounded"):
        return "ungrounded", "quality"
    source_id = suggestion["source_id"]
    text = sources_svc.get_text(project, source_id)
    if ai_svc.source_hash(text) != suggestion.get("source_hash"):
        return "stale_source", "safety"
    try:
        start = int(suggestion.get("start_x"))
        length = int(suggestion.get("length_x"))
    except (TypeError, ValueError):
        return "stale_source", "safety"
    if (start < 0 or length <= 0 or start + length > len(text)
            or text[start:start + length] != suggestion.get("quote")):
        return "stale_source", "safety"
    if policy["require_consent"]:
        try:
            privacy_svc.require_ai_consent(project, source_id)
        except PermissionError:
            return "consent_required", "safety"
    code_id = suggestion.get("code_id")
    if isinstance(code_id, str) and code_id:
        duplicate = project.query_one(
            "SELECT 1 FROM coding_references WHERE source_id = ? AND code_id = ? "
            "AND region_id IS NULL AND ref_type = 'coding' "
            "AND start_x = ? AND length_x = ?",
            (source_id, code_id, start, length))
        if duplicate is not None:
            return "duplicate_reference", "safety"
    confidence = suggestion.get("confidence")
    number = _safe_float(confidence)
    if number is None:
        return "invalid_confidence", "quality"
    if number < policy["min_confidence"]:
        return "low_confidence", "quality"
    if not isinstance(code_id, str) or not code_id:
        return "code_missing", "quality"
    code = project.query_one(
        "SELECT 1 FROM items WHERE id = ? AND type = 'code'", (code_id,))
    if code is None:
        return "code_missing", "quality"
    if policy.get("allowed_code_ids_exhausted"):
        return "allowed_list_exhausted", "safety"
    if code_id in policy["denied_code_ids"]:
        return "code_denied", "quality"
    if policy["allowed_code_ids"] and code_id not in policy["allowed_code_ids"]:
        return "code_not_allowed", "quality"
    return None, ""


def evaluate_run(project: Project, *, run_id: str | None = None,
                 user_id: str | None = None) -> dict[str, Any]:
    """Apply the deterministic autonomy policy to suggested items."""
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if run_id is not None and (not isinstance(run_id, str)
                               or not run_id.strip()):
        raise ValueError("run_id must be a non-empty string")
    if user_id is not None:
        _check_user(project, user_id)
    with project.transaction():
        cfg = _ai_cfg(project)
        auto = _sanitize_autonomy(cfg.get("autonomy"))
        now = utcnow()
        expired = _expire_if_needed(project, cfg, auto, now, user_id)
        if auto["locked"]:
            raise PermissionError("AI autonomy is locked by an administrator")
        if _reconcile_exceptions(project, auto):
            cfg["autonomy"] = auto
            project.update_settings(ai=cfg)
        mode = _effective_mode(auto, now, _owner_id(project))
        if mode == "review":
            note = ("full_auto authorization expired: reverted to review mode"
                    if expired else
                    "review mode: every suggestion requires a human decision")
            return {"mode": "review", "run_id": run_id, "evaluated": 0,
                    "auto_confirmed": [], "auto_rejected": [], "exceptions": [],
                    "note": note}
        policy = auto["policy"]
        if run_id is not None:
            if project.query_one(
                    "SELECT 1 FROM ai_runs WHERE id = ?", (run_id,)) is None:
                raise KeyError(f"AI run not found: {run_id}")
            rows = project.query(
                "SELECT * FROM ai_suggestions WHERE status = 'suggested' "
                "AND run_id = ? ORDER BY created_at, source_id, start_x, id",
                (run_id,))
        else:
            rows = project.query(
                "SELECT * FROM ai_suggestions WHERE status = 'suggested' "
                "ORDER BY created_at, source_id, start_x, id")
        suggestions = [dict(row) for row in rows]

        exceptions = auto["exceptions"]
        open_by_suggestion = {
            entry["suggestion_id"]: entry for entry in exceptions
            if entry["status"] == "open"
        }
        # Limits are cumulative across evaluations. Combine the ordered
        # decision logs (legacy autonomy.decisions + top-level ai_decisions)
        # with legacy auto_confirmed events using max-counts per (suggestion,
        # run, source) key so duplicate evidence is not double-counted while
        # distinct repeated confirmations and legacy history are preserved.
        run_counts: dict[str, int] = {}
        source_counts: dict[str, int] = {}
        settings_all = project.settings()
        ai_all = settings_all.get("ai") if isinstance(settings_all, dict) else None
        auto_all = (ai_all.get("autonomy")
                    if isinstance(ai_all, dict) else None)
        legacy_log = (auto_all.get("decisions")
                      if isinstance(auto_all, dict) else [])
        top_log = settings_all.get("ai_decisions")
        store_counter: Counter = Counter()
        seen_store: set[tuple[Any, ...]] = set()
        for source_list in (legacy_log, top_log):
            if not isinstance(source_list, list):
                continue
            for entry in source_list:
                if not isinstance(entry, dict):
                    continue
                if entry.get("decision_source") != "autonomy" \
                        or entry.get("decision") != "confirmed":
                    continue
                sid = entry.get("suggestion_id")
                if not isinstance(sid, str) or not sid:
                    continue
                run_key = str(entry.get("run_id") or "")
                src_key = str(entry.get("source_id") or "")
                identity = (
                    sid, run_key, src_key,
                    str(entry.get("code_id") or ""),
                    str(entry.get("decision") or ""),
                    str(entry.get("decision_source") or ""),
                    str(entry.get("at") or ""),
                )
                # A legacy migration may retain identical copies of the same
                # confirmation in both logs; distinct repeated confirmations
                # are preserved by the append-only event counter below.
                if identity in seen_store:
                    continue
                seen_store.add(identity)
                store_counter[(sid, run_key, src_key)] += 1
        event_counter: Counter = Counter()
        for row in project.query(
                "SELECT item_id, detail FROM event_log "
                "WHERE event_type = 'ai.autonomy.auto_confirmed'"):
            try:
                old = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                old = {}
            if not isinstance(old, dict):
                old = {}
            old_sid = old.get("suggestion_id")
            if not isinstance(old_sid, str) or not old_sid:
                # Unparseable legacy event: preserve a source-level count.
                event_counter[("", "", str(row["item_id"] or ""))] += 1
                continue
            event_counter[(old_sid, str(old.get("run_id") or ""),
                           str(old.get("source_id") or row["item_id"] or ""))] += 1
        store_sources = {src for (_, _, src) in store_counter if src}
        parsed_event_sources = {
            src for (sid, _, src) in event_counter if sid and src}
        combined = {}
        for key in set(store_counter) | set(event_counter):
            if not key[0] and key[2] in (
                    store_sources | parsed_event_sources):
                continue
            combined[key] = max(store_counter.get(key, 0),
                                event_counter.get(key, 0))
        for (sid, old_run, old_src), count in combined.items():
            if old_run:
                run_counts[old_run] = run_counts.get(old_run, 0) + count
            if old_src:
                source_counts[old_src] = source_counts.get(old_src, 0) + count

        auto_confirmed: list[dict[str, Any]] = []
        auto_rejected: list[dict[str, Any]] = []
        summary_exceptions: list[dict[str, Any]] = []
        changed_exceptions = False

        expired_mid = False
        processed = 0
        for suggestion in suggestions:
            if (auto.get("mode") == "full_auto"
                    and _expire_if_needed(
                        project, cfg, auto, utcnow(), user_id)):
                mode = "review"
                expired_mid = True
                break
            processed += 1
            sid = suggestion["id"]
            source_id = suggestion["source_id"]
            confidence = suggestion.get("confidence")
            reason, kind = _policy_reasons(project, suggestion, policy)

            if reason is None:
                rkey = suggestion.get("run_id") or ""
                if run_counts.get(rkey, 0) >= policy["max_auto_confirms_per_run"]:
                    reason, kind = "run_limit_reached", "safety"
                elif source_counts.get(source_id, 0) >= policy[
                        "max_auto_confirms_per_source"]:
                    reason, kind = "source_limit_reached", "safety"

            if reason is None:
                try:
                    result = ai_svc.confirm_suggestion(
                        project, sid, user_id=user_id,
                        note=f"auto-confirmed by AI autonomy policy ({mode})",
                        decision_source="autonomy",
                        _autonomy_token=ai_svc._AUTONOMY_TOKEN)
                except (ConflictError, ValueError, PermissionError):
                    reason, kind = "confirm_failed", "safety"
                else:
                    ref = result.get("reference") or {}
                    run_counts[rkey] = run_counts.get(rkey, 0) + 1
                    source_counts[source_id] = source_counts.get(source_id, 0) + 1
                    auto_confirmed.append({
                        "suggestion_id": sid, "source_id": source_id,
                        "reference_id": ref.get("id"),
                        "confidence": confidence,
                    })
                    previous = open_by_suggestion.pop(sid, None)
                    if previous is not None:
                        previous["status"] = "resolved"
                        previous["resolution"] = "auto_confirmed"
                        previous["resolved_at"] = now
                        previous["updated_at"] = now
                        changed_exceptions = True
                    audit_svc.record_event(
                        project, "ai.autonomy.auto_confirmed",
                        item_id=source_id, user_id=user_id,
                        detail={"suggestion_id": sid,
                                "reference_id": ref.get("id"),
                                "source_id": source_id,
                                "run_id": suggestion.get("run_id"),
                                "mode": mode, "policy": policy,
                                "actor": AUTONOMY_ACTOR,
                                "triggered_by": user_id})
                    continue

            if mode == "full_auto" and reason in _REJECTABLE_FULL_AUTO:
                try:
                    ai_svc.reject_suggestion(
                        project, sid, user_id=user_id,
                        note=f"auto-rejected by full_auto policy: {reason}",
                        decision_source="autonomy",
                        _autonomy_token=ai_svc._AUTONOMY_TOKEN)
                except (ConflictError, ValueError, PermissionError):
                    reason, kind = "confirm_failed", "safety"
                else:
                    auto_rejected.append({
                        "suggestion_id": sid, "source_id": source_id,
                        "reason": reason, "confidence": confidence,
                    })
                    previous = open_by_suggestion.pop(sid, None)
                    if previous is not None:
                        previous["status"] = "resolved"
                        previous["resolution"] = "auto_rejected"
                        previous["resolved_at"] = now
                        previous["updated_at"] = now
                        changed_exceptions = True
                    audit_svc.record_event(
                        project, "ai.autonomy.auto_rejected",
                        item_id=source_id, user_id=user_id,
                        detail={"suggestion_id": sid, "reason": reason,
                                "source_id": source_id,
                                "run_id": suggestion.get("run_id"),
                                "mode": mode, "policy": policy,
                                "actor": AUTONOMY_ACTOR,
                                "triggered_by": user_id})
                    continue

            entry = open_by_suggestion.get(sid)
            if entry is None:
                entry = {
                    "id": new_id(), "suggestion_id": sid,
                    "source_id": source_id,
                    "run_id": suggestion.get("run_id"),
                    "code_id": suggestion.get("code_id"),
                    "reason": reason, "status": "open",
                    "confidence": confidence,
                    "created_at": now, "updated_at": now,
                    "resolution": None, "resolved_by": None,
                    "resolved_at": None,
                }
                exceptions.append(entry)
                open_by_suggestion[sid] = entry
                changed_exceptions = True
                audit_svc.record_event(
                    project, "ai.autonomy.exception_queued",
                    item_id=source_id, user_id=user_id,
                    detail={"exception_id": entry["id"],
                            "suggestion_id": sid, "reason": reason,
                            "kind": kind, "mode": mode,
                            "actor": AUTONOMY_ACTOR,
                            "triggered_by": user_id})
            else:
                if entry["reason"] != reason:
                    entry["reason"] = reason
                    entry["updated_at"] = now
                    changed_exceptions = True
                entry["confidence"] = confidence
            summary_exceptions.append({
                "id": entry["id"], "suggestion_id": sid,
                "source_id": source_id, "reason": entry["reason"],
                "status": entry["status"],
            })

        if changed_exceptions:
            auto["exceptions"] = exceptions
            cfg["autonomy"] = auto
            project.update_settings(ai=cfg)
        audit_svc.record_event(
            project, "ai.autonomy.evaluated", user_id=user_id,
            detail={"mode": mode, "run_id": run_id,
                    "evaluated": processed,
                    "auto_confirmed": len(auto_confirmed),
                    "auto_rejected": len(auto_rejected),
                    "exceptions": len(summary_exceptions),
                    "policy": policy, "actor": AUTONOMY_ACTOR,
                    "triggered_by": user_id})
        open_count = sum(1 for e in auto["exceptions"] if e["status"] == "open")
        out = {
            "mode": mode,
            "run_id": run_id,
            "evaluated": processed,
            "auto_confirmed": auto_confirmed,
            "auto_rejected": auto_rejected,
            "exceptions": summary_exceptions,
            "open_exceptions": open_count,
        }
        if expired_mid:
            out["note"] = (
                "full_auto authorization expired during evaluation: "
                "remaining suggestions require human review")
        return out


def resolve_exception(project: Project, exception_id: str, action: str, *,
                      user_id: str | None = None, note: str = "") -> dict[str, Any]:
    """Human resolution of an exception: confirm, reject or dismiss."""
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if not isinstance(exception_id, str) or not exception_id:
        raise ValueError("exception_id must be a non-empty string")
    if action not in ("confirm", "reject", "dismiss"):
        raise ValueError("action must be confirm, reject or dismiss")
    if not isinstance(note, str) or len(note) > 4000:
        raise ValueError("note must be a string (<= 4000 chars)")
    user = _check_user(project, user_id)
    with project.transaction():
        cfg = _ai_cfg(project)
        auto = _sanitize_autonomy(cfg.get("autonomy"))
        if auto["locked"]:
            raise PermissionError("AI autonomy is locked by an administrator")
        reconciled = _reconcile_exceptions(project, auto)
        entry = next(
            (item for item in auto["exceptions"] if item["id"] == exception_id),
            None)
        if entry is None:
            raise KeyError(f"AI autonomy exception not found: {exception_id}")
        if entry["status"] == "stale" and action in ("confirm", "reject"):
            if reconciled:
                cfg["autonomy"] = auto
                project.update_settings(ai=cfg)
            return {
                "exception": _public_exception(entry),
                "suggestion": ai_svc.get_suggestion(
                    project, entry["suggestion_id"]),
                "stale": True,
            }
        if entry["status"] != "open":
            raise ConflictError(f"exception is {entry['status']}, not open")
        suggestion_row = project.query_one(
            "SELECT id, status FROM ai_suggestions WHERE id = ?",
            (entry["suggestion_id"],))
        if suggestion_row is None:
            raise KeyError(
                f"AI suggestion not found: {entry['suggestion_id']}")
        now = utcnow()
        suggestion_result: Any = None
        stale = False

        if action in ("confirm", "reject") and suggestion_row["status"] == "stale":
            stale = True
        elif action == "confirm":
            res = ai_svc.confirm_suggestion(
                project, entry["suggestion_id"], user_id=user,
                note=note or "confirmed from AI autonomy exception queue",
                raise_on_stale=False, decision_source="human")
            suggestion_result = res.get("suggestion")
            stale = bool(res.get("stale"))
        elif action == "reject":
            suggestion_result = ai_svc.reject_suggestion(
                project, entry["suggestion_id"], user_id=user,
                note=note or "rejected from AI autonomy exception queue",
                decision_source="human")
        else:
            suggestion_result = None

        if stale:
            entry["status"] = "stale"
            entry["resolution"] = "stale"
            entry["resolved_by"] = user
            entry["resolved_at"] = now
            entry["updated_at"] = now
            suggestion_result = ai_svc.get_suggestion(
                project, entry["suggestion_id"])
        elif action == "confirm":
            entry["status"] = "resolved"
            entry["resolution"] = "confirmed"
            entry["resolved_by"] = user
            entry["resolved_at"] = now
            entry["updated_at"] = now
        elif action == "reject":
            entry["status"] = "resolved"
            entry["resolution"] = "rejected"
            entry["resolved_by"] = user
            entry["resolved_at"] = now
            entry["updated_at"] = now
        else:
            entry["status"] = "dismissed"
            entry["resolution"] = "dismissed"
            entry["resolved_by"] = user
            entry["resolved_at"] = now
            entry["updated_at"] = now
        cfg["autonomy"] = auto
        project.update_settings(ai=cfg)
        audit_svc.record_event(
            project, "ai.autonomy.exception_resolved",
            item_id=entry["source_id"], user_id=user,
            detail={"exception_id": exception_id,
                    "suggestion_id": entry["suggestion_id"],
                    "action": action, "status": entry["status"],
                    "resolution": entry["resolution"], "stale": stale,
                    "actor": user})
    return {
        "exception": _public_exception(entry),
        "suggestion": suggestion_result,
        "stale": stale,
    }
