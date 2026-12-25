"""Consent registry, withdrawal purge, PII scanning and pseudonymisation (AI-10).

Privacy model
-------------
* ``consent_records`` stores one row per participant (pseudonym code, optional
  real name/contact, status, purposes, expiry).
* ``source_consents`` links consent records to source items.  A source may be
  covered by several consent records; it is ``consented`` when at least one
  linked record is ``granted`` and not expired.
* Withdrawing consent (or a subset of linked sources) **permanently** deletes
  the affected source items and everything derived from them, purges undo/redo
  snapshots that could restore the content, and leaves an immutable tombstone.
  The database is vacuumed after commit (``secure_delete`` is enabled first).
  Audit events never contain source text, quotes, real names or contacts.
* Exports accept ``redaction`` = ``none`` | ``masked`` | ``consented``.
  ``masked`` pseudonymises participant/source names and masks PII patterns;
  ``consented`` additionally restricts the export to sources with active consent.
"""

from __future__ import annotations

import csv
import html as html_lib
import io
import itertools
import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from ..db import (
    CONSENT_PURPOSES,
    CONSENT_STATUSES,
    DEFAULT_CONSENT_PURPOSES,
    ConflictError,
    Project,
    new_id,
    utcnow,
)
from . import audit as audit_svc
from . import items as items_svc
from . import sources as sources_svc

_UNSET = object()
_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


# -- validation helpers ----------------------------------------------------

def _now(now: str | None = None) -> str:
    return now if now is not None else utcnow()


def _validate_user_id(project: Project, user_id: Any) -> str | None:
    if user_id is None:
        return None
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("user_id must be a non-empty string")
    if project.query_one(
            "SELECT 1 FROM users WHERE id = ?", (user_id,)) is None:
        raise ValueError(f"user_id not found: {user_id}")
    return user_id


def _clean_text(value: Any, name: str, *, max_len: int = 500,
                required: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    text = value.strip()
    if required and not text:
        raise ValueError(f"{name} must not be empty")
    if len(text) > max_len:
        raise ValueError(f"{name} must be at most {max_len} characters")
    return text


def _clean_ts(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be an ISO UTC timestamp (YYYY-MM-DDTHH:MM:SSZ)")
    try:
        parsed = datetime.strptime(value, _TS_FORMAT)
    except ValueError:
        raise ValueError(
            f"{name} must be an ISO UTC timestamp (YYYY-MM-DDTHH:MM:SSZ)") from None
    if parsed.strftime(_TS_FORMAT) != value:
        raise ValueError(
            f"{name} must be a canonical ISO UTC timestamp "
            "(zero-padded YYYY-MM-DDTHH:MM:SSZ)")
    return value


def _clean_purposes(value: Any, *, allow_default: bool = True) -> list[str]:
    if value is None:
        if not allow_default:
            raise ValueError(
                "purposes must be a non-empty list of: "
                + ", ".join(CONSENT_PURPOSES))
        value = list(DEFAULT_CONSENT_PURPOSES)
    if not isinstance(value, list) or not value:
        raise ValueError("purposes must be a non-empty list of: "
                         + ", ".join(CONSENT_PURPOSES))
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or item not in CONSENT_PURPOSES:
            raise ValueError("purposes must contain only: "
                             + ", ".join(CONSENT_PURPOSES))
        if item not in out:
            out.append(item)
    return out


def _clean_status(value: Any) -> str:
    if not isinstance(value, str) or value not in CONSENT_STATUSES:
        raise ValueError("status must be one of: " + ", ".join(CONSENT_STATUSES))
    return value


def _source_ids(project: Project, raw: Any, *, allow_empty: bool = True) -> list[str]:
    if raw is None:
        if allow_empty:
            return []
        raise ValueError("source_ids must be a non-empty list of strings")
    if not isinstance(raw, list) or any(not isinstance(v, str) or not v.strip()
                                        for v in raw):
        raise ValueError("source_ids must be a list of non-empty strings")
    ids = list(dict.fromkeys(raw))
    if not ids and not allow_empty:
        raise ValueError("source_ids must be a non-empty list")
    for sid in ids:
        row = project.query_one(
            "SELECT type FROM items WHERE id = ?", (sid,))
        if row is None:
            raise KeyError(f"source not found: {sid}")
        if row["type"] != "source":
            raise ValueError(f"item is not a source: {sid}")
    return ids


def _case_ids(project: Project, raw: Any, *, allow_empty: bool = True) -> list[str]:
    if raw is None:
        if allow_empty:
            return []
        raise ValueError("case_ids must be a non-empty list of strings")
    if not isinstance(raw, list) or any(
            not isinstance(v, str) or not v.strip() for v in raw):
        raise ValueError("case_ids must be a list of non-empty strings")
    ids = list(dict.fromkeys(raw))
    if not ids and not allow_empty:
        raise ValueError("case_ids must be a non-empty list")
    for cid in ids:
        row = project.query_one("SELECT type FROM items WHERE id = ?", (cid,))
        if row is None:
            raise KeyError(f"case not found: {cid}")
        if row["type"] != "case":
            raise ValueError(f"item is not a case: {cid}")
    return ids


def _consent_case_rows(project: Project, consent_id: str) -> list[dict[str, Any]]:
    return [dict(r) for r in project.query(
        """SELECT i.id AS case_id, i.name AS case_name,
                  i.hierarchical_name AS case_path
           FROM consent_cases cc JOIN items i ON i.id = cc.case_id
           WHERE cc.consent_id = ? ORDER BY i.hierarchical_name, i.id""",
        (consent_id,))]


def _is_expired(expires_at: str | None, now: str) -> bool:
    return bool(expires_at) and expires_at <= now


def _consent_active(row: Any, now: str) -> bool:
    return (row["status"] == "granted"
            and not _is_expired(row["expires_at"], now))


def _parse_purposes(raw: Any) -> list[str]:
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return []
    return [p for p in value if isinstance(p, str)] if isinstance(value, list) else []


def _consent_dict(project: Project, row: Any, now: str) -> dict[str, Any]:
    source_ids = [r["source_id"] for r in project.query(
        "SELECT source_id FROM source_consents WHERE consent_id = ? "
        "ORDER BY source_id", (row["id"],))]
    cases = _consent_case_rows(project, row["id"])
    return {
        "id": row["id"],
        "participant_code": row["participant_code"],
        "participant_name": row["participant_name"],
        "contact": row["contact"],
        "status": row["status"],
        "purposes": _parse_purposes(row["purposes"]),
        "consent_reference": row["consent_reference"],
        "granted_at": row["granted_at"],
        "expires_at": row["expires_at"],
        "expired": _is_expired(row["expires_at"], now),
        "active": _consent_active(row, now),
        "notes": row["notes"],
        "source_ids": source_ids,
        "case_ids": [c["case_id"] for c in cases],
        "cases": cases,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _require_consent_row(project: Project, consent_id: str) -> Any:
    row = project.query_one(
        "SELECT * FROM consent_records WHERE id = ?", (consent_id,))
    if row is None:
        raise KeyError(f"consent not found: {consent_id}")
    return row


# -- consent registry ------------------------------------------------------

def list_consents(project: Project, *, now: str | None = None) -> list[dict[str, Any]]:
    now = _now(now)
    rows = project.query(
        "SELECT * FROM consent_records ORDER BY created_at, participant_code, id")
    return [_consent_dict(project, row, now) for row in rows]


def get_consent(project: Project, consent_id: str, *,
                now: str | None = None) -> dict[str, Any]:
    row = _require_consent_row(project, consent_id)
    return _consent_dict(project, row, _now(now))


def create_consent(
    project: Project,
    *,
    participant_code: str,
    participant_name: str = "",
    contact: str = "",
    status: str = "granted",
    purposes: list[str] | None = None,
    consent_reference: str = "",
    granted_at: str | None = None,
    expires_at: str | None = None,
    notes: str = "",
    source_ids: list[str] | None = None,
    user_id: str | None = None,
) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    user_id = _validate_user_id(project, user_id)
    code = _clean_text(participant_code, "participant_code", max_len=80,
                       required=True)
    name = _clean_text(participant_name, "participant_name", max_len=300)
    contact_text = _clean_text(contact, "contact", max_len=300)
    status = _clean_status(status)
    clean_purposes = _clean_purposes(purposes)
    reference = _clean_text(consent_reference, "consent_reference", max_len=500)
    note_text = _clean_text(notes, "notes", max_len=4000)
    clean_expires = (None if expires_at is None
                     else _clean_ts(expires_at, "expires_at"))
    if granted_at is not None:
        clean_granted = _clean_ts(granted_at, "granted_at")
    elif status == "granted":
        clean_granted = utcnow()
    else:
        clean_granted = None
    now = utcnow()
    with project.transaction():
        if project.query_one(
                "SELECT 1 FROM consent_records WHERE participant_code = ?",
                (code,)) is not None:
            raise ConflictError(f"participant_code already exists: {code}")
        # Validate sources inside the write transaction.
        links = _source_ids(project, source_ids)
        cid = new_id()
        project.execute(
            """INSERT INTO consent_records
               (id, participant_code, participant_name, contact, status, purposes,
                consent_reference, granted_at, expires_at, notes, created_at,
                updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (cid, code, name, contact_text, status,
             json.dumps(clean_purposes, ensure_ascii=False), reference,
             clean_granted, clean_expires, note_text, now, now),
        )
        for sid in links:
            project.execute(
                "INSERT OR IGNORE INTO source_consents(consent_id, source_id, created_at) "
                "VALUES (?,?,?)", (cid, sid, now))
            project.execute(
                "INSERT OR IGNORE INTO consent_source_history(consent_id, source_id, created_at) "
                "VALUES (?,?,?)", (cid, sid, now))
        project.touch()
        audit_svc.record_event(
            project, "privacy.consent_created", detail={
                "consent_id": cid, "participant_code": code,
                "status": status, "purposes": clean_purposes,
                "sources": len(links), "expires_at": clean_expires,
            }, user_id=user_id)
        project.commit()
        return _consent_dict(project, _require_consent_row(project, cid), now)


def update_consent(
    project: Project, consent_id: str, *,
    participant_name: Any = _UNSET,
    contact: Any = _UNSET,
    status: Any = _UNSET,
    purposes: Any = _UNSET,
    consent_reference: Any = _UNSET,
    granted_at: Any = _UNSET,
    expires_at: Any = _UNSET,
    notes: Any = _UNSET,
    user_id: str | None = None,
) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    user_id = _validate_user_id(project, user_id)
    now = utcnow()
    with project.transaction():
        row = _require_consent_row(project, consent_id)
        updates: dict[str, Any] = {}
        if participant_name is not _UNSET:
            updates["participant_name"] = _clean_text(
                participant_name, "participant_name", max_len=300)
        if contact is not _UNSET:
            updates["contact"] = _clean_text(contact, "contact", max_len=300)
        if status is not _UNSET:
            new_status = _clean_status(status)
            updates["status"] = new_status
            if new_status == "granted" and row["granted_at"] is None \
                    and granted_at is _UNSET:
                updates["granted_at"] = now
        if purposes is not _UNSET:
            updates["purposes"] = json.dumps(
                _clean_purposes(purposes, allow_default=False),
                ensure_ascii=False)
        if consent_reference is not _UNSET:
            updates["consent_reference"] = _clean_text(
                consent_reference, "consent_reference", max_len=500)
        if granted_at is not _UNSET:
            updates["granted_at"] = (
                None if granted_at is None
                else _clean_ts(granted_at, "granted_at"))
        if expires_at is not _UNSET:
            updates["expires_at"] = (
                None if expires_at is None
                else _clean_ts(expires_at, "expires_at"))
        if notes is not _UNSET:
            updates["notes"] = _clean_text(notes, "notes", max_len=4000)
        if updates:
            updates["updated_at"] = now
            cols = ", ".join(f"{k} = ?" for k in updates)
            project.execute(
                f"UPDATE consent_records SET {cols} WHERE id = ?",
                (*updates.values(), consent_id))
            project.touch()
            audit_svc.record_event(
                project, "privacy.consent_updated", detail={
                    "consent_id": consent_id,
                    "fields": sorted(k for k in updates if k != "updated_at"),
                    "status": updates.get("status", row["status"]),
                }, user_id=user_id)
            project.commit()
        return _consent_dict(project, _require_consent_row(project, consent_id), now)


def link_sources(project: Project, consent_id: str,
                 source_ids: list[str], *, user_id: str | None = None) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    user_id = _validate_user_id(project, user_id)
    now = utcnow()
    with project.transaction():
        _require_consent_row(project, consent_id)
        ids = _source_ids(project, source_ids, allow_empty=False)
        added = 0
        added_ids: list[str] = []
        for sid in ids:
            cur = project.execute(
                "INSERT OR IGNORE INTO source_consents(consent_id, source_id, created_at) "
                "VALUES (?,?,?)", (consent_id, sid, now))
            if cur.rowcount:
                added += 1
                added_ids.append(sid)
            project.execute(
                "INSERT OR IGNORE INTO consent_source_history(consent_id, source_id, created_at) "
                "VALUES (?,?,?)", (consent_id, sid, now))
        if added:
            project.execute(
                "UPDATE consent_records SET updated_at = ? WHERE id = ?",
                (now, consent_id))
            project.touch()
            audit_svc.record_event(
                project, "privacy.consent_sources_linked",
                detail={"consent_id": consent_id, "added": added,
                        "source_ids": added_ids}, user_id=user_id)
            project.commit()
        result = _consent_dict(project, _require_consent_row(project, consent_id), now)
        result["added"] = added
        return result


def unlink_source(project: Project, consent_id: str, source_id: str, *,
                  user_id: str | None = None) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    user_id = _validate_user_id(project, user_id)
    now = utcnow()
    with project.transaction():
        _require_consent_row(project, consent_id)
        cur = project.execute(
            "DELETE FROM source_consents WHERE consent_id = ? AND source_id = ?",
            (consent_id, source_id))
        if (cur.rowcount or 0) == 0:
            raise KeyError("source is not linked to this consent")
        project.execute(
            "DELETE FROM consent_source_history WHERE consent_id = ? AND source_id = ?",
            (consent_id, source_id))
        project.execute(
            "UPDATE consent_records SET updated_at = ? WHERE id = ?",
            (now, consent_id))
        project.touch()
        audit_svc.record_event(
            project, "privacy.consent_source_unlinked",
            detail={"consent_id": consent_id, "source_id": source_id},
            user_id=user_id)
        audit_svc.scrub_consent_link_journal(project, consent_id, source_id)
        project.commit()
        return _consent_dict(project, _require_consent_row(project, consent_id), now)


def list_consent_cases(project: Project, consent_id: str) -> list[dict[str, Any]]:
    _require_consent_row(project, consent_id)
    return _consent_case_rows(project, consent_id)


def link_cases(project: Project, consent_id: str, case_ids: list[str], *,
               allow_shared: bool = False,
               user_id: str | None = None) -> dict[str, Any]:
    """Link participant cases to a consent record.

    Linking a case already attached to another consent is refused unless
    ``allow_shared`` is true (e.g. a focus group); withdrawal then purges the
    shared case.
    """
    if project.readonly:
        raise PermissionError("project is opened read-only")
    user_id = _validate_user_id(project, user_id)
    if not isinstance(allow_shared, bool):
        raise ValueError("allow_shared must be a boolean")
    now = utcnow()
    with project.transaction():
        _require_consent_row(project, consent_id)
        ids = _case_ids(project, case_ids, allow_empty=False)
        conflicts: list[str] = []
        for cid in ids:
            other = project.query_one(
                "SELECT consent_id FROM consent_cases WHERE case_id = ? "
                "AND consent_id != ? ORDER BY consent_id LIMIT 1",
                (cid, consent_id))
            if other is not None:
                conflicts.append(cid)
        if conflicts and not allow_shared:
            raise ConflictError(
                "case already linked to another consent; pass allow_shared=true "
                "to link anyway: " + ", ".join(conflicts))
        existing = {r["case_id"] for r in project.query(
            "SELECT case_id FROM consent_cases WHERE consent_id = ?",
            (consent_id,))}
        inserted: list[dict[str, Any]] = []
        for cid in ids:
            if cid in existing:
                continue
            row = {"consent_id": consent_id, "case_id": cid,
                   "created_at": now}
            project.execute(
                "INSERT INTO consent_cases(consent_id, case_id, created_at) "
                "VALUES (?,?,?)", (consent_id, cid, now))
            inserted.append(row)
        if inserted:
            project.execute(
                "UPDATE consent_records SET updated_at = ? WHERE id = ?",
                (now, consent_id))
            project.touch()
            audit_svc.record_command(
                project, "consent.link_case",
                event_type="consent.case_linked", item_id=inserted[0]["case_id"],
                detail={"consent_id": consent_id,
                        "case_ids": [r["case_id"] for r in inserted],
                        "shared": bool(conflicts)},
                user_id=user_id,
                forward={"op": "insert_rows", "table": "consent_cases",
                         "rows": inserted},
                inverse={"op": "delete_rows", "table": "consent_cases",
                         "where": {"consent_id": consent_id,
                                   "case_id": [r["case_id"] for r in inserted]}},
            )
        result = _consent_dict(project, _require_consent_row(project, consent_id), now)
        result["added"] = len(inserted)
        result["shared"] = bool(conflicts)
        return result


def unlink_case(project: Project, consent_id: str, case_id: str, *,
                user_id: str | None = None) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    user_id = _validate_user_id(project, user_id)
    now = utcnow()
    with project.transaction():
        _require_consent_row(project, consent_id)
        row = project.query_one(
            "SELECT * FROM consent_cases WHERE consent_id = ? AND case_id = ?",
            (consent_id, case_id))
        if row is None:
            raise KeyError("case is not linked to this consent")
        project.execute(
            "DELETE FROM consent_cases WHERE consent_id = ? AND case_id = ?",
            (consent_id, case_id))
        project.execute(
            "UPDATE consent_records SET updated_at = ? WHERE id = ?",
            (now, consent_id))
        project.touch()
        audit_svc.record_command(
            project, "consent.unlink_case",
            event_type="consent.case_unlinked", item_id=case_id,
            detail={"consent_id": consent_id, "case_id": case_id},
            user_id=user_id,
            forward={"op": "delete_rows", "table": "consent_cases",
                     "where": {"consent_id": consent_id, "case_id": case_id}},
            inverse={"op": "insert_rows", "table": "consent_cases",
                     "rows": [dict(row)]},
        )
        result = _consent_dict(project, _require_consent_row(project, consent_id), now)
        result["removed"] = 1
        return result


# -- source consent state --------------------------------------------------

def consent_state(project: Project, source_id: str, *,
                  now: str | None = None) -> dict[str, Any]:
    now = _now(now)
    rows = project.query(
        """SELECT c.* FROM consent_records c
           JOIN source_consents sc ON sc.consent_id = c.id
           WHERE sc.source_id = ? ORDER BY c.participant_code, c.id""",
        (source_id,))
    consent_ids = [r["id"] for r in rows]
    active = [r for r in rows if _consent_active(r, now)]
    active_purposes: set[str] = set()
    for r in active:
        active_purposes.update(_parse_purposes(r["purposes"]))
    expired = [r for r in rows
               if r["status"] == "granted" and _is_expired(r["expires_at"], now)]
    if not rows:
        state = "not_recorded"
    elif active:
        state = "consented"
    elif any(r["status"] == "pending" for r in rows):
        state = "pending"
    elif expired:
        state = "expired"
    else:
        state = "declined"
    return {
        "source_id": source_id,
        "state": state,
        "consented": bool(active),
        "consent_ids": consent_ids,
        "active_consent_ids": [r["id"] for r in active],
        "purposes": sorted(active_purposes),
        "now": now,
    }


def source_consent_states(project: Project, *,
                          now: str | None = None) -> dict[str, dict[str, Any]]:
    now = _now(now)
    ids = [r["id"] for r in project.query(
        "SELECT id FROM items WHERE type = 'source' ORDER BY id")]
    return {sid: consent_state(project, sid, now=now) for sid in ids}


def consented_source_ids(project: Project, *, purpose: str | None = None,
                         now: str | None = None) -> set[str]:
    """Sources with at least one active consent (optionally covering *purpose*)."""
    if purpose is not None and purpose not in CONSENT_PURPOSES:
        raise ValueError("purpose must be one of: " + ", ".join(CONSENT_PURPOSES))
    now = _now(now)
    rows = project.query(
        """SELECT sc.source_id, c.* FROM source_consents sc
           JOIN consent_records c ON c.id = sc.consent_id
           JOIN items i ON i.id = sc.source_id AND i.type = 'source'""")
    out: set[str] = set()
    for row in rows:
        if not _consent_active(row, now):
            continue
        if purpose is not None and purpose not in _parse_purposes(row["purposes"]):
            continue
        out.add(row["source_id"])
    return out


# -- privacy settings / AI gating -----------------------------------------

def privacy_settings(project: Project) -> dict[str, Any]:
    raw = project.settings().get("privacy")
    raw = raw if isinstance(raw, dict) else {}
    days = raw.get("retention_days")
    if not isinstance(days, int) or isinstance(days, bool) or days < 1:
        days = None
    return {
        "retention_days": days,
        "require_consent_for_ai": bool(raw.get("require_consent_for_ai", False)),
    }


def set_privacy_settings(project: Project, *,
                         retention_days: Any = _UNSET,
                         require_consent_for_ai: Any = _UNSET,
                         user_id: str | None = None) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    user_id = _validate_user_id(project, user_id)
    current = privacy_settings(project)
    if retention_days is not _UNSET:
        if retention_days is not None:
            if (not isinstance(retention_days, int) or isinstance(retention_days, bool)
                    or retention_days < 1 or retention_days > 36500):
                raise ValueError(
                    "retention_days must be null or an integer between 1 and 36500")
            current["retention_days"] = retention_days
        else:
            current["retention_days"] = None
    if require_consent_for_ai is not _UNSET:
        if not isinstance(require_consent_for_ai, bool):
            raise ValueError("require_consent_for_ai must be a boolean")
        current["require_consent_for_ai"] = require_consent_for_ai
    with project.transaction():
        s = project.settings()
        s["privacy"] = current
        project.execute(
            "UPDATE project SET settings = ?, modified_at = ?",
            (json.dumps(s), utcnow()))
        project.touch()
        audit_svc.record_event(
            project, "privacy.settings_updated", detail={"settings": current},
            user_id=user_id)
        project.commit()
    return current


def require_ai_consent(project: Project, source_id: str, *,
                       now: str | None = None,
                       require_recorded: bool = False) -> dict[str, Any]:
    """Gate sending *source_id* to a real AI provider.

    Sources linked to consent records need an active consent whose purposes
    include ``ai_processing``.  External-provider callers pass
    ``require_recorded=True`` (matching provider chat) so unlinked sources with
    no recorded consent are refused too; local deterministic/fake AI and
    autonomy policy checks keep the legacy opt-in behaviour via
    ``privacy.require_consent_for_ai``.
    """
    source_row = project.query_one(
        "SELECT 1 FROM items i JOIN sources s ON s.item_id = i.id "
        "WHERE i.id = ? AND i.type = 'source'", (source_id,))
    if source_row is None:
        raise PermissionError(
            "source was withdrawn or deleted; it cannot be sent to a provider")
    state = consent_state(project, source_id, now=now)
    settings = privacy_settings(project)
    if state["state"] == "not_recorded":
        if require_recorded or settings["require_consent_for_ai"]:
            raise PermissionError(
                "source has no recorded participant consent; record and link a "
                "consent that includes 'ai_processing' before sending it to a provider")
        return state
    if state["consented"] and "ai_processing" in state["purposes"]:
        return state
    raise PermissionError(
        "source has no active consent covering 'ai_processing'; "
        "update the consent record or do not send this source to a provider")


def retention_status(project: Project, *, now: str | None = None) -> dict[str, Any]:
    now = _now(now)
    settings = privacy_settings(project)
    days = settings["retention_days"]
    due: list[dict[str, Any]] = []
    if days is not None:
        now_dt = datetime.strptime(now, _TS_FORMAT).replace(tzinfo=timezone.utc)
        cutoff = now_dt - timedelta(days=days)
        for row in project.query(
                """SELECT i.id, i.name, i.created_at FROM items i
                   JOIN sources s ON s.item_id = i.id
                   WHERE i.type = 'source' ORDER BY i.created_at, i.id"""):
            try:
                created = datetime.strptime(
                    row["created_at"], _TS_FORMAT).replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                continue
            if created <= cutoff:
                due.append({
                    "source_id": row["id"], "name": row["name"],
                    "created_at": row["created_at"],
                    "age_days": (now_dt - created).days,
                })
    expired_consents = []
    for row in project.query(
            "SELECT * FROM consent_records ORDER BY expires_at, id"):
        if _is_expired(row["expires_at"], now):
            expired_consents.append({
                "consent_id": row["id"],
                "participant_code": row["participant_code"],
                "status": row["status"],
                "expires_at": row["expires_at"],
            })
    return {
        "retention_days": days,
        "as_of": now,
        "policy": "flag-only",  # retention never deletes automatically
        "due_sources": due,
        "due_count": len(due),
        "expired_consents": expired_consents,
    }


# -- withdrawal / secure purge ---------------------------------------------

def _tombstone_dict(row: Any) -> dict[str, Any]:
    def loads(value: Any, fallback: Any) -> Any:
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return fallback
    return {
        "id": row["id"],
        "consent_id": row["consent_id"],
        "participant_code": row["participant_code"],
        "source_ids": loads(row["source_ids"], []),
        "reason": row["reason"],
        "removed_counts": loads(row["removed_counts"], {}),
        "method": row["method"],
        "vacuumed": bool(row["vacuumed"]),
        "maintenance_error": row["maintenance_error"] or "",
        "purged_at": row["purged_at"],
        "purge_scope": row["purge_scope"],
        "created_at": row["created_at"],
    }


def list_tombstones(project: Project) -> list[dict[str, Any]]:
    rows = project.query(
        "SELECT * FROM consent_tombstones ORDER BY purged_at DESC, id")
    return [_tombstone_dict(r) for r in rows]


def get_tombstone(project: Project, tombstone_id: str) -> dict[str, Any]:
    row = project.query_one(
        "SELECT * FROM consent_tombstones WHERE id = ?", (tombstone_id,))
    if row is None:
        raise KeyError(f"tombstone not found: {tombstone_id}")
    return _tombstone_dict(row)


def _ph(ids: Iterable[str]) -> str:
    return ",".join("?" for _ in ids)


def withdraw_consent(
    project: Project, consent_id: str, *,
    source_ids: list[str] | None = None,
    reason: str = "",
    user_id: str | None = None,
    purge_unlinked_memos: bool = False,
    redact_residual: bool = False,
    expected_source_ids: list[str] | None = None,
    expected_case_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Withdraw a consent record and permanently purge its source data.

    ``source_ids=None`` withdraws the whole consent (deletes the record and all
    linked sources).  Passing a subset of linked sources performs a
    source-level withdrawal and keeps the consent active for remaining
    sources.  The purge cannot be undone; see ``services.privacy_purge``.
    """
    from . import privacy_purge

    return privacy_purge.withdraw_consent(
        project, consent_id, source_ids=source_ids, reason=reason,
        user_id=user_id, purge_unlinked_memos=purge_unlinked_memos,
        redact_residual=redact_residual,
        expected_source_ids=expected_source_ids,
        expected_case_ids=expected_case_ids)


def withdraw_sources(project: Project, source_ids: list[str], *,
                     reason: str = "", user_id: str | None = None,
                     purge_unlinked_memos: bool = False,
                     redact_residual: bool = False) -> list[dict[str, Any]]:
    """Withdraw sources directly, reconciling every linked consent atomically."""
    from . import privacy_purge

    return privacy_purge.withdraw_sources(
        project, source_ids, reason=reason, user_id=user_id,
        purge_unlinked_memos=purge_unlinked_memos,
        redact_residual=redact_residual)


def complete_pending_vacuum(project: Project) -> dict[str, Any]:
    """Retry WAL checkpoint + VACUUM for tombstones left pending by a busy WAL."""
    from . import privacy_purge

    return privacy_purge.complete_pending_vacuum(project)


# -- PII scanning ----------------------------------------------------------

def _unicode_marks_class() -> str:
    """Regex character-class body for Unicode combining marks (categories M*).

    ``\\w`` covers letters/digits/underscore but not combining marks, so Indic
    vowel signs and other marks would otherwise break email detection.  The
    class is generated once from unicodedata categories rather than accepting
    every non-ASCII character (which would swallow separators such as U+00A0
    or U+3001 and neighbouring words).
    """
    ranges: list[tuple[int, int]] = []
    start: int | None = None
    prev: int | None = None
    for cp in range(0x110000):
        if unicodedata.category(chr(cp)).startswith("M"):
            if start is None:
                start = prev = cp
            elif cp == prev + 1:  # type: ignore[operator]
                prev = cp
            else:
                ranges.append((start, prev))  # type: ignore[arg-type]
                start = prev = cp
    if start is not None and prev is not None:
        ranges.append((start, prev))

    def esc(cp: int) -> str:
        return f"\\u{cp:04x}" if cp <= 0xFFFF else f"\\U{cp:08x}"

    parts: list[str] = []
    for a, b in ranges:
        parts.append(esc(a) if a == b else f"{esc(a)}-{esc(b)}")
    return "".join(parts)


_MARKS_CLASS = _unicode_marks_class()


def _uts46_legacy_class(table: Any) -> str:
    """Build the label class from idna<=3.10's tuple-style UTS #46 table."""
    # idna<=3.10 encodes each entry's codepoint as the START of a range that
    # extends to the next entry (two-field entries are compressed ranges).
    parsed: list[tuple[int, str, Any]] = []
    for entry in table:
        fields = tuple(entry)
        try:
            if len(fields) == 4:
                start, end, status, rep = fields
                if isinstance(start, tuple):
                    raise TypeError
            elif len(fields) == 3:
                a, status, rep = fields
                if isinstance(a, tuple):
                    start, end = a
                else:
                    start = end = int(a)
            elif len(fields) == 2:
                a, status = fields
                rep = None
                if isinstance(a, tuple):
                    start, end = a
                else:
                    start = end = int(a)
            else:
                continue
        except (TypeError, ValueError):
            continue
        status = status if isinstance(status, str) else chr(int(status))
        try:
            parsed.append((int(start), status, rep))
        except (TypeError, ValueError):
            continue
    parsed.sort(key=lambda item: item[0])
    status_map: dict[int, tuple[str, Any]] = {}
    for i, (start, status, rep) in enumerate(parsed):
        end = (parsed[i + 1][0] - 1) if i + 1 < len(parsed) else 0x10FFFF
        for code in range(start, end + 1):
            status_map[code] = (status, rep)

    def rep_text(rep: Any) -> str:
        if rep is None:
            return ""
        return rep.decode("utf-8", "ignore") if isinstance(rep, (bytes, bytearray)) else str(rep)

    codes: list[int] = []
    for cp, (status, rep) in status_map.items():
        if cp < 0x80:
            continue
        if status in ("V", "I"):
            codes.append(cp)
            continue
        if status not in ("M", "P"):
            continue
        text = rep_text(rep)
        if not text:
            continue
        ok = True
        for ch in text:
            if ch == "-" or ch.isalnum():
                continue
            inner = status_map.get(ord(ch))
            if inner is not None and inner[0] in ("V", "I"):
                continue
            ok = False
            break
        if ok:
            codes.append(cp)
    if not codes:
        return ""
    codes.sort()
    ranges: list[tuple[int, int]] = []
    run_start = prev = codes[0]
    for cp in codes[1:]:
        if cp == prev + 1:
            prev = cp
            continue
        ranges.append((run_start, prev))
        run_start = prev = cp
    ranges.append((run_start, prev))

    def esc(cp: int) -> str:
        return f"\\u{cp:04x}" if cp <= 0xFFFF else f"\\U{cp:08x}"

    return "".join(
        esc(a) if a == b else f"{esc(a)}-{esc(b)}" for a, b in ranges)


def _uts46_fallback_class() -> str:
    """Approximate the UTS #46 label class without idna lookup tables.

    Used when the installed idna predates the array-based interface: a
    character participates when NFKC+casefold maps it to letters/digits (or
    deletes it entirely), which covers the compatibility squircles, enclosed
    CJK, superscripts and format characters seen in real-world handles.
    """
    import unicodedata as _ud
    codes: list[int] = []
    for cp in range(0x80, 0x110000):
        ch = chr(cp)
        if _ud.category(ch) == "Cf":
            codes.append(cp)
            continue
        mapped = _ud.normalize("NFKC", ch).casefold()
        if not mapped:
            codes.append(cp)
            continue
        if all(m == "-" or m.isalnum() for m in mapped):
            codes.append(cp)
    if not codes:
        return ""
    ranges: list[tuple[int, int]] = []
    run_start = prev = codes[0]
    for cp in codes[1:]:
        if cp == prev + 1:
            prev = cp
            continue
        ranges.append((run_start, prev))
        run_start = prev = cp
    ranges.append((run_start, prev))

    def esc(cp: int) -> str:
        return f"\\u{cp:04x}" if cp <= 0xFFFF else f"\\U{cp:08x}"

    return "".join(
        esc(a) if a == b else f"{esc(a)}-{esc(b)}" for a, b in ranges)


def _uts46_label_class() -> str:
    """Regex class body for characters IDNA/UTS #46 maps into label letters.

    Any codepoint that UTS #46 *maps* to an alphanumeric string (compatibility
    squircles, enclosed CJK, Kangxi radicals, superscripts, ...) or *ignores*
    (some format characters) can appear inside a real-world domain label, so
    the email/URL matchers must accept them or the address escapes masking.
    Built from the packaged idna tables at import time.
    """
    try:
        from bisect import bisect_right
        import idna.uts46data as _uts46
        uts46_replacements = getattr(_uts46, "uts46_replacements", None)
        uts46_starts = getattr(_uts46, "uts46_starts", None)
        uts46_statuses = getattr(_uts46, "uts46_statuses", None)
        if uts46_replacements is None or uts46_starts is None \
                or uts46_statuses is None:
            raise ImportError("idna table interface too old")
    except Exception:  # pragma: no cover - idna is a hard dependency
        try:
            from idna.uts46data import uts46data as _legacy_table
        except Exception:
            return _uts46_fallback_class()
        # Union with the NFKC heuristic: older tables classify some
        # compatibility characters as disallowed even though they appear in
        # real-world handles, and over-matching is the safe direction here.
        return (_uts46_legacy_class(_legacy_table)
                + _uts46_fallback_class())

    def _uts46_status(cp: int) -> str:
        idx = bisect_right(uts46_starts, cp) - 1
        if idx < 0:
            return "X"
        return chr(int(uts46_statuses[idx]))
    codes: list[int] = []
    total = len(uts46_starts)
    for i in range(total):
        start = int(uts46_starts[i])
        end = (int(uts46_starts[i + 1]) - 1) if i + 1 < total else 0x10FFFF
        status = chr(int(uts46_statuses[i]))
        rep = uts46_replacements[i]
        if start < 0x80:
            continue  # ASCII handled by \w and explicit classes
        if status in ("I", "V"):
            codes.extend(range(start, end + 1))
            continue
        if status not in ("M", "P"):
            continue
        if rep is None:
            continue
        text = rep.decode("utf-8", "ignore") if isinstance(rep, (bytes, bytearray)) else str(rep)
        if not text:
            continue
        if all(ch == "-" or ch.isalnum() or _uts46_status(ord(ch)) in ("V", "I")
               for ch in text):
            codes.extend(range(start, end + 1))
    return _codes_to_class(codes)


def _codes_to_class(codes: list[int]) -> str:
    if not codes:
        return ""
    ranges: list[tuple[int, int]] = []
    run_start = prev = codes[0]
    for cp in codes[1:]:
        if cp == prev + 1:
            prev = cp
            continue
        ranges.append((run_start, prev))
        run_start = prev = cp
    ranges.append((run_start, prev))

    def esc(cp: int) -> str:
        return f"\\u{cp:04x}" if cp <= 0xFFFF else f"\\U{cp:08x}"

    return "".join(
        esc(a) if a == b else f"{esc(a)}-{esc(b)}" for a, b in ranges)


_UTS46_CLASS = (_uts46_label_class()
                + _uts46_fallback_class())
# RFC 5322 atext punctuation accepted in local parts (plus dot separators).
# "/" and "|" are intentionally excluded: they are far more often list or
# path separators than local-part punctuation, and including them would merge
# adjacent addresses or swallow URL paths.
_EMAIL_LOCAL_SPECIALS = (
    r".!#$%&'*+=?^_`{}~/|\-" + "\u2019\u200C\u200D"
    + "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\u30FB\uFF65"
    + "\u05F3\u05F4\u00B7\u2018\uFE58\uFE63"
    + "\u2024\uFE52\uFE30-\uFE6F\U0001CC00-\U0001CCFF"
    + "\u00AD\u061C\u115F\u1160\u1806\u180E\u200B\u200E\u200F\u202A-\u202E\u2060-\u206F\u2066-\u2069\uFEFF\u3164\uFFA0"
    + "\u0600-\u0605\u06DD\u070F\u08E2\U000110BD-\U000110CD"
    + "\U0001D100-\U0001D1FF\uFFF9-\uFFFB\U00013430-\U0001345F"
    + "\U0001BCA0-\U0001BCA3\U0001CCE4"
    + "\u00AE\u00A9\u2190-\u2BFF\u3200-\u32FF"
    + "\u2100-\u214F\u2460-\u24FF\u2070-\u209F\u3300-\u33FF"
    + "\U0001F000-\U0001FAFF\U0001F130-\U0001F149"
    + "\U000E0000-\U000E0FFF"
    # Fullwidth forms of RFC 5322 atext punctuation (e.g. ！＃), excluding
    # fullwidth comma because it is a list separator in CJK prose.
    + "".join(chr(cp) for cp in (
        0xFF01, 0xFF02, 0xFF03, 0xFF04, 0xFF05, 0xFF06, 0xFF07, 0xFF08,
        0xFF09, 0xFF0A, 0xFF0B, 0xFF0D, 0xFF0E, 0xFF0F, 0xFF1A, 0xFF1B,
        0xFF1C, 0xFF1D, 0xFF1E, 0xFF1F, 0xFF3B, 0xFF3C, 0xFF3D,
        0xFF3E, 0xFF3F, 0xFF40, 0xFF5B, 0xFF5C, 0xFF5D, 0xFF5E))
)
_INVISIBLE = (r"\u00AD\u061C\u115F\u1160\u1806\u180E\u200B\u200C\u200D\u200E\u200F\u3164\uFFA0"
              r"\u202A-\u202E\u2060-\u206F\u2066-\u2069\uFEFF"
              r"\U000E0000-\U000E0FFF"
              r"\U0001D100-\U0001D1FF"
              r"\uFFF9-\uFFFB\U00013430-\U0001345F\U0001BCA0-\U0001BCA3"
              r"\u0600-\u0605\u06DD\u070F\u08E2\U000110BD-\U000110CD"
              r"\U0001CCE4")
_INVISIBLE_CLASS = "[" + _INVISIBLE + "]"
_EMAIL_LOCAL = ("[" + r"\w" + _MARKS_CLASS + _UTS46_CLASS
                + _EMAIL_LOCAL_SPECIALS + "]")
_EMAIL_LABEL = (
    r"[\w\-\uFE30-\uFE6F\U0001CC00-\U0001CCFF"
    r"\u0600-\u0605\u06DD\u070F\u08E2\U000110BD-\U000110CD"
    r"\U0001D100-\U0001D1FF\uFFF9-\uFFFB\U00013430-\U0001345F"
    r"\U0001BCA0-\U0001BCA3\U0001CCE4\u00AD\u180E\u200B-\u200F"
    r"\u202A-\u202E\u2060-\u206F\uFEFF"
    r"\w\-\u2010-\u2015\u2212\uFE58\uFE63\uFF0D"
    r"\u00B7\u00AD\u061C\u115F\u1160\u1806\u180E\u200B\u200C\u200D\u200E\u200F\u3164\uFFA0"
    r"\u202A-\u202E\u2060-\u206F\u2066-\u2069\uFEFF"
    r"\u00AE\u00A9\u2190-\u2BFF\u3200-\u32FF"
    r"\u2100-\u214F\u2460-\u24FF\u2070-\u209F\u3300-\u33FF"
    r"\U0001F000-\U0001FAFF\U0001F130-\U0001F149"
    r"\U000E0000-\U000E0FFF"
    r"\u30FB\uFF65\u05F3\u05F4\u0375"
    + _MARKS_CLASS + _UTS46_CLASS + "]"
)
_DOMAIN_DOT = r"[.\u3002\uFF0E\uFF61\u2024\uFE52]"
_EMAIL_AT = r"[@\uFF20\uFE6B]"
_EMAIL_TLD_LETTER = (r"(?:[^\W\d_]|[" + _MARKS_CLASS
                      + r"\uFE30-\uFE6F\U0001CC00-\U0001CCFF"
                      + r"\u00AE\u00A9\u2190-\u2BFF\u3200-\u32FF"
                      r"\u2100-\u214F\u2460-\u24FF\u2070-\u209F"
                      r"\u3300-\u33FF\U0001F000-\U0001FAFF"
                      + _UTS46_CLASS + r"])")

_TLD_LETTERS = r"(?:" + _INVISIBLE_CLASS + r"*" + _EMAIL_TLD_LETTER + r")"
_EMAIL_TLD = (
    r"(?:[Xx][Nn]--(?:" + _INVISIBLE_CLASS + r"|[A-Za-z0-9\-])+?|"
    r"(?=" + _TLD_LETTERS + r"{2})" + _TLD_LETTERS
    + r"(?:" + _INVISIBLE_CLASS + r"|" + _EMAIL_TLD_LETTER + r")*)"
)
_EMAIL_LABEL_TAIL = r"[\w" + _MARKS_CLASS + "]"
_EMAIL_QUOTED_LOCAL = r'"(?:[^"\\\r\n]|\\.){1,64}"'
# Any non-space, non-at character may sit between the @ and the opening
# bracket (or trail the closing bracket): code points in this gap are not
# meaningfully part of the address but must never break detection.
# Between the @ and the opening bracket only non-word punctuation/format
# characters may appear (never letters, digits, quotes, brackets, commas or
# at-signs that could span into a neighbouring address).
_BRACKET_INVIS = (r"(?:[^\w\s@\uFF20\uFE6B\"'\[\]\uFF3B\uFF3D,;:"
                  r"\-\u2010-\u2015\u2212\uFE58\uFE63\uFF0D]"
                  r"|[\u115F\u1160\u3164\uFFA0])")
# After the closing bracket only non-word punctuation/format characters may
# trail (never letters, digits, quotes or at-signs that start the next
# address).
_BRACKET_TRAIL = (r"(?:[^\w\s\"'@\uFF20\uFE6B,;:"
                  r"\-\u2010-\u2015\u2212\uFE58\uFE63\uFF0D]"
                  r"|[\u115F\u1160\u3164\uFFA0])")
_EMAIL_BRACKET_DOMAIN = (
    _BRACKET_INVIS + r"*[\[\uFF3B]"
    r"(?:[^\[\]\uFF3B\uFF3D\s@])+"
    r"[\]\uFF3D]"
)

_EMAIL_SUFFIX_STOP = (
    r"\s@,;:()\[\]{}<>\""
    r"（）［］｛｝「」『』《》〈〉【】〔〕〖〗〘〙〚〛“”«»‹›„‟‚‛｢｣､"
    r"、。，；：．！？｡…•●‣▪⁃∙◦◆‧○■◇·‥⁚⁛⁐⁎⁓⁕⁖⁘⁙⁚\u00B7\u2022-\u2027\u203B\u2043\u204C\u204D\u2219\u22C5\u2E31\u2E32\u25AA\u25CF\u25E6\u25C6\u25CB\u25A0\u25C7\u2027\u2026\u22EF\u3016\u3017\u3018\u3019\u301A\u301B\u060C\u061B\uFF08\uFF09\uFF0C\uFF1B\uFF1E\uFF1F\uFF0E\uFF61"
)
# Hyphen variants that may introduce an identifying suffix after an address
# (fullwidth, non-breaking, en/em dash, minus, small forms).
_EMAIL_DASH = r"[-\u2010-\u2015\u2212\uFE58\uFE63\uFF0D]"
# Quotes are allowed inside a suffix (PatientO‘Connell) unless they open
# another address (PatientSmith‘bob@example.org).
# A suffix after the address is only allowed to continue over name-like
# characters; every other symbol/separator implicitly terminates it, so new
# Unicode separator characters cannot produce a leak without being listed.
_SUFFIX_CHAR = (r"(?:[\w" + _MARKS_CLASS + r".\u2024\uFE52\u3002\uFF0E\uFF61'\u2019\u2018\u00B7+_"
               r"\-\u2010-\u2015\u2212\uFE58\uFE63\uFF0D]|"
               + _INVISIBLE_CLASS + r")")
_SUFFIX_QUOTE_SAFE = r"[\u2018\u2019](?!" + _SUFFIX_CHAR + r"*@)"
_EMAIL_SUFFIX = (
    r"(?:" + _INVISIBLE_CLASS + r"*(?:" + _EMAIL_DASH + r")"
    r"(?!(?:" + _SUFFIX_CHAR + r"|" + _SUFFIX_QUOTE_SAFE + r")*[@\uFF20\uFE6B])"
    r"(?:" + _SUFFIX_CHAR + r"|" + _SUFFIX_QUOTE_SAFE + r")+"
    r"|" + _SUFFIX_QUOTE_SAFE + r"+"
    r")*"
)
_EMAIL_RE = re.compile(
    rf"(?:{_EMAIL_QUOTED_LOCAL}|(?<![^\W\u115F\u1160\u3164\uFFA0]){_EMAIL_LOCAL}+){_EMAIL_AT}"
    rf"(?:{_EMAIL_BRACKET_DOMAIN}{_BRACKET_TRAIL}*{_EMAIL_SUFFIX}"
    rf"(?!{_INVISIBLE_CLASS}|{_EMAIL_AT})"
    rf"|(?:{_EMAIL_LABEL}+(?:{_DOMAIN_DOT}))+{_EMAIL_TLD}"
    rf"{_EMAIL_SUFFIX}(?!{_EMAIL_LABEL_TAIL}|{_INVISIBLE_CLASS}|{_EMAIL_AT}))")
_URL_WWW_LABEL = (
    r"(?:(?!(?:[-_]?https?://|www\.|www\u3002|www\uFF0E|www\uFF61))"
    r"[\w\-\u2010-\u2015\u2212\uFE58\uFE63\uFF0D"
    r"\u00b7\u00AD\u061C\u180E\u200B\u200C\u200D\u200E\u200F"
    r"\u202A-\u202E\u2060-\u206F\u2066-\u2069\uFEFF"
    r"\u00AE\u00A9\u2190-\u2BFF\u3200-\u32FF"
    r"\u2100-\u214F\u2460-\u24FF\u2070-\u209F\u3300-\u33FF"
    r"\U0001F000-\U0001FAFF\U0001F130-\U0001F149"
    r"\U000E0000-\U000E0FFF"
    r"\u0375"
    + _MARKS_CLASS + _UTS46_CLASS + r"])+"
)
_URL_RE = re.compile(
    r"(?<!\w)(?:https?://[^\s<>\"|]+"
    r"|www" + _DOMAIN_DOT + _URL_WWW_LABEL
    + r"(?:" + _DOMAIN_DOT + _URL_WWW_LABEL + r")*\.?"
    r"(?::\d+)?(?:[/?#][^\s<>\"|]*)?)",
    re.IGNORECASE)
_URL_TRAILING = "-_.,;:)]}'\"*"


def _select_url_email_matches(
    text: str,
) -> list[tuple[int, int, str, str]]:
    """Jointly choose non-overlapping email and URL spans.

    Overlapping candidates are merged into one span so an ambiguous run such
    as ``jane.doe+www.news?tag@example.org;active`` can never expose the
    identifying prefix of either interpretation.
    """
    candidates: list[tuple[int, int, str]] = []
    email_spans: list[tuple[int, int]] = []
    for m in _EMAIL_RE.finditer(text):
        value = m.group(0).rstrip(".")
        if not value:
            continue
        start, end = m.start(), m.start() + len(value)
        candidates.append((start, end, "email"))
        email_spans.append((start, end))
    for m in _URL_RE.finditer(text):
        raw = m.group(0)
        base = m.start()
        if re.match(r"(?i)www" + _DOMAIN_DOT, raw):
            pieces = re.split(
                r"(?<=[,;\-_])(?=(?:https?://|www" + _DOMAIN_DOT + r"))", raw,
                flags=re.IGNORECASE)
        else:
            pieces = [raw]
        pos = base
        for piece in pieces:
            if re.match(r"(?i)(?:https?://|www" + _DOMAIN_DOT + r")", piece):
                value = piece.rstrip(_URL_TRAILING)
                if value:
                    candidates.append((pos, pos + len(value), "url"))
            pos += len(piece)
    # A tempered www label can stop before "-https"/"_https"; make sure the
    # trailing scheme is still masked as its own URL candidate.
    for m in re.finditer(
            r"(?i)(?:https?://|www" + _DOMAIN_DOT + r")[^\s<>\"|]+", text):
        value = m.group(0).rstrip(_URL_TRAILING)
        if not value:
            continue
        start, end = m.start(), m.start() + len(value)
        if not any(cs <= start and end <= ce and kind == "url"
                   for cs, ce, kind in candidates):
            candidates.append((start, end, "url"))
    if not candidates:
        return []
    # A TLD may end right before compatibility/format characters that UTS #46
    # folds into the domain (the regexes only cover ASCII punycode runs).
    # Extend each email span across those characters — and across a following
    # dash-suffix without an inner @ — so identities cannot survive next to
    # the address.
    _ext_stop_re = re.compile(
        "[" + _EMAIL_SUFFIX_STOP + r"\u2018\u2019]|[-@]")
    _suffix_char_re = re.compile(_SUFFIX_CHAR)

    def _extend(end: int) -> int:
        changed = True
        while changed and end < len(text):
            changed = False
            saw_compat = False
            while end < len(text):
                ch = text[end]
                if _ext_stop_re.match(ch) or ch.isspace():
                    break
                if ch.isascii():
                    if not saw_compat:
                        break
                else:
                    saw_compat = True
                end += 1
                changed = True
            changed = saw_compat
            if (end < len(text) and text[end] == "-"
                    and not text[end + 1:].startswith("@")):
                j = end + 1
                while j < len(text) and (_suffix_char_re.match(text[j])
                                         or text[j] in "‘’"):
                    j += 1
                if j > end + 1 and (j >= len(text)
                                    or text[j] not in "@\uFF20\uFE6B"):
                    end = j
                    changed = True
            if end < len(text) and text[end] in "‘’":
                j = end + 1
                while j < len(text) and (_suffix_char_re.match(text[j])
                                         or text[j] in "‘’"):
                    j += 1
                if j > end + 1 and (j >= len(text)
                                    or text[j] not in "@\uFF20\uFE6B"):
                    end = j
                    changed = True
        return end

    for idx, cand in enumerate(candidates):
        start, end, kind = cand[0], cand[1], cand[2]
        if kind == "email" and end < len(text) \
                and not text[end].isascii():
            new_end = _extend(end)
            if new_end > end:
                candidates[idx] = (start, new_end, kind)
    candidates.sort(key=lambda item: (item[0], -item[1]))
    merged: list[tuple[int, int, str, str]] = []
    cur_s, cur_e, cur_kind = candidates[0]
    cur_url_len = (cur_e - cur_s) if cur_kind == "url" else 0
    cur_email_len = (cur_e - cur_s) if cur_kind == "email" else 0
    for start, end, kind in candidates[1:]:
        if start < cur_e:
            if end > cur_e:
                if kind == "url":
                    cur_url_len = max(cur_url_len, end - start)
                else:
                    cur_email_len = max(cur_email_len, end - start)
                cur_e = end
            else:
                if kind == "url":
                    cur_url_len = max(cur_url_len, end - start)
                else:
                    cur_email_len = max(cur_email_len, end - start)
            if kind == "url":
                cur_kind = cur_kind or "url"
            continue
        if cur_url_len > cur_email_len:
            token_kind = "url"
        elif cur_email_len > 0:
            token_kind = "email"
        else:
            token_kind = "url"
        merged.append((cur_s, cur_e, token_kind, text[cur_s:cur_e]))
        cur_s, cur_e, cur_kind = start, end, kind
        cur_url_len = (end - start) if kind == "url" else 0
        cur_email_len = (end - start) if kind == "email" else 0
    if cur_url_len > cur_email_len:
        token_kind = "url"
    elif cur_email_len > 0:
        token_kind = "email"
    else:
        token_kind = "url"
    merged.append((cur_s, cur_e, token_kind, text[cur_s:cur_e]))
    return merged


_IP_RE = re.compile(
    r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}"
    r"(?:25[0-5]|2[0-4]\d|1?\d?\d)(?!\d|\.\d)")
_PHONE_RE = re.compile(
    r"(?<![\w])(?:\+\d{1,3}[\s.-]?)?(?:\(\d{2,4}\)|\d{2,4})[\s.-]?\d{3,4}[\s.-]?\d{3,4}(?![\w])")
_HONORIFIC_RE = re.compile(
    r"\b(?:Mr|Mrs|Ms|Miss|Dr|Prof|Mx)\.?\s+[A-Z][A-Za-z'’\-]+(?:\s+[A-Z][A-Za-z'’\-]+)?")
_NAME_PAIR_RE = re.compile(
    r"\b[A-Z][a-z]{1,}(?:['’\-][A-Za-z]+)?\s+[A-Z][a-z]{1,}(?:['’\-][A-Za-z]+)?\b")

_PII_TOKEN = {
    "email": "[email]",
    "url": "[url]",
    "ip": "[ip]",
    "phone": "[phone]",
}


def _registry_names(project: Project) -> list[str]:
    names: list[str] = []
    for row in project.query(
            "SELECT participant_name FROM consent_records "
            "ORDER BY length(participant_name) DESC"):
        name = (row["participant_name"] or "").strip()
        if len(name) >= 2 and name not in names:
            names.append(name)
    return names


def _char_normalization_variants(ch: str) -> list[str]:
    nfd = unicodedata.normalize("NFD", ch)
    if len(nfd) <= 1:
        return [ch]
    base, marks = nfd[0], nfd[1:]
    variants = [ch]
    # Cover every partial composition and combining-mark order: e + dot below
    # + circumflex can appear as ệ, ê + dot below, e + marks in either order.
    perms = set(itertools.permutations(marks)) if len(marks) <= 3 else {tuple(marks)}
    for perm in perms:
        for k in range(0, len(perm) + 1):
            prefix = unicodedata.normalize("NFC", base + "".join(perm[:k]))
            variant = prefix + "".join(perm[k:])
            if variant not in variants:
                variants.append(variant)
    return variants


def _html_literal_variants(literal: str) -> set[str]:
    special_names = {"'": "apos", '"': "quot"}
    choices: list[list[str]] = []
    for ch in literal:
        if (not ch.isalnum() and not ch.isspace()) or not ch.isascii():
            named = (special_names.get(ch)
                     or html_lib.entities.codepoint2name.get(ord(ch)))
            opts = [ch, f"&#{ord(ch)};", f"&#{ord(ch):03d};",
                    f"&#{ord(ch):04d};", f"&#{ord(ch):05d};",
                    f"&#x{ord(ch):x};", html_lib.escape(ch, quote=True)]
            if named:
                opts.append(f"&{named};")
            unique: list[str] = []
            for opt in opts:
                if opt not in unique:
                    unique.append(opt)
            choices.append(unique)
        else:
            choices.append([ch])
    count = 1
    for opts in choices:
        count *= len(opts)
    if count > 128:
        return {literal, html_lib.escape(literal)}
    return {"".join(parts) for parts in itertools.product(*choices)}


def _literal_variants_for_mask(literal: str) -> list[str]:
    nfc = unicodedata.normalize("NFC", literal)
    options = [_char_normalization_variants(ch) for ch in nfc]
    combos: list[str] = [literal, nfc,
                         unicodedata.normalize("NFD", literal)]
    total = 1
    for opts in options:
        total *= len(opts)
    if total <= 256:
        for parts in itertools.product(*options):
            combos.append("".join(parts))
    for html_variant in _html_literal_variants(literal):
        combos.append(html_variant)
    out: list[str] = []
    for variant in combos:
        if not variant:
            continue
        for candidate in (variant,
                          json.dumps(variant, ensure_ascii=True)[1:-1]):
            if candidate and candidate not in out:
                out.append(candidate)
    return out


_I_FAMILY_REGEX = r"(?:i\u0307|I\u0307|İ|ı|I|i)"


def _s_run_regex(weight: int) -> str:
    """Regex matching an s/ß run whose case-folded width equals *weight*."""
    alternatives: set[str] = set()

    def build(remaining: int, acc: str) -> None:
        if remaining == 0:
            alternatives.add(acc)
            return
        build(remaining - 1, acc + "s")
        if remaining >= 2:
            build(remaining - 2, acc + "ß")

    build(weight, "")
    ordered = sorted(alternatives, key=lambda v: (-len(v), v))
    if len(ordered) == 1:
        return re.escape(ordered[0])
    return "(?:" + "|".join(re.escape(v) for v in ordered) + ")"


def _literal_pattern(
    literal: str, *, email_boundary: bool = False,
) -> re.Pattern[str]:
    # Match each character under composed, decomposed, or partially composed
    # Unicode normalization so mixed names still mask/scrub correctly.
    nfc = unicodedata.normalize("NFC", literal)
    pieces: list[str] = []
    idx = 0
    while idx < len(nfc):
        ch = nfc[idx]
        # Turkish dotted/dotless I family, including decomposed i + dot.
        if ch in "iIıİ" or ch == "\u0130":
            if ch == "i" and idx + 1 < len(nfc) and nfc[idx + 1] == "\u0307":
                idx += 1
            pieces.append(_I_FAMILY_REGEX)
            idx += 1
            continue
        # German sharp-s is a width-2 s run; match both directions
        # (literal "Weiß" against text "WEISS" and vice versa).
        if ch in "sSßẞ":
            weight = 0
            while idx < len(nfc) and nfc[idx] in "sSßẞ":
                weight += 2 if nfc[idx] in "ßẞ" else 1
                idx += 1
            pieces.append(_s_run_regex(weight))
            continue
        if ch.isspace():
            # Identities are often obfuscated with underscores; any whitespace
            # run in a registered name matches a single separator (or an
            # underscore run) so double spaces still mask Jane_Doe.
            while idx + 1 < len(nfc) and nfc[idx + 1].isspace():
                idx += 1
            pieces.append("[\\s_]+")
            idx += 1
            continue
        variants = _char_normalization_variants(ch)
        expanded: list[str] = []
        for variant in variants:
            for option in (variant, variant.lower(), variant.upper(),
                           variant.casefold()):
                if option and option not in expanded:
                    expanded.append(option)
        expanded.sort(key=len, reverse=True)
        if len(expanded) > 1:
            pieces.append("(?:" + "|".join(
                re.escape(v) for v in expanded) + ")")
        else:
            pieces.append(re.escape(ch))
        idx += 1
    body = "".join(pieces)
    if email_boundary:
        return re.compile(
            rf"(?<!{_EMAIL_LOCAL})" + body
            + rf"(?!{_EMAIL_LABEL}|\.{_EMAIL_LABEL})",
            re.IGNORECASE)
    if re.match(r"^[A-Za-z0-9]", nfc) and re.search(r"[A-Za-z0-9]$", nfc):
        # Underscore is deliberately NOT part of the boundary set: identities
        # are commonly obfuscated as Jane_Doe_2026 and must still mask.
        return re.compile(r"(?<![A-Za-z0-9])" + body + r"(?![A-Za-z0-9])",
                          re.IGNORECASE)
    return re.compile(body, re.IGNORECASE)


def _overlap_resolve(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pick non-overlapping findings, preferring confidence then length."""
    ordered = sorted(
        candidates,
        key=lambda c: (-float(c["confidence"]), -(c["end"] - c["start"]),
                       c["start"], c["kind"]))
    accepted: list[dict[str, Any]] = []
    for cand in ordered:
        if any(not (cand["end"] <= a["start"] or cand["start"] >= a["end"])
               for a in accepted):
            continue
        accepted.append(cand)
    accepted.sort(key=lambda c: (c["start"], c["end"]))
    return accepted


def _scan_text(text: str, registry_names: list[str]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []

    def add(match_start: int, match_end: int, kind: str, value: str,
            confidence: float, origin: str) -> None:
        if match_end <= match_start:
            return
        candidates.append({
            "kind": kind, "start": match_start, "end": match_end,
            "text": value, "confidence": confidence, "origin": origin,
        })

    for name in registry_names:
        for m in _literal_pattern(name).finditer(text):
            add(m.start(), m.end(), "name", m.group(0), 1.0, "registry")
    for start, end, kind, value in _select_url_email_matches(text):
        add(start, end, kind, value, 0.95 if kind == "url" else 1.0, "pattern")
    for m in _IP_RE.finditer(text):
        add(m.start(), m.end(), "ip", m.group(0), 0.95, "pattern")
    for m in _PHONE_RE.finditer(text):
        value = m.group(0).strip()
        digits = re.sub(r"\D", "", value)
        if 9 <= len(digits) <= 15 and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            add(m.start(), m.start() + len(m.group(0)), "phone", value, 0.8,
                "pattern")
    for m in _HONORIFIC_RE.finditer(text):
        add(m.start(), m.end(), "name", m.group(0), 0.85, "honorific")
    for m in _NAME_PAIR_RE.finditer(text):
        # Skip candidates fully inside an already-seen registry/email/url match.
        add(m.start(), m.end(), "name", m.group(0), 0.4, "heuristic")
    return _overlap_resolve(candidates)


def _walk_strings(value: Any, path: str = "") -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if isinstance(value, str):
        if value:
            out.append((path, value))
    elif isinstance(value, dict):
        for k, v in value.items():
            key = str(k)
            child = f"{path}.{key}" if path else key
            out.extend(_walk_strings(v, child))
    elif isinstance(value, list):
        for idx, v in enumerate(value):
            if isinstance(v, str) and v:
                out.append((f"{path}[{idx}]", v))
            elif isinstance(v, (dict, list)):
                out.extend(_walk_strings(v, f"{path}[{idx}]"))
    return out


def _scan_targets(project: Project, source_id: str | None,
                  scope: str) -> list[dict[str, Any]]:
    targets: list[dict[str, Any]] = []

    def add(item_id: str, name: str, item_type: str, text: str,
            *, locator: str = "", field: str = "") -> None:
        targets.append({
            "id": item_id, "name": name, "item_type": item_type,
            "text": text or "", "locator": locator or item_id,
            "field": field,
        })

    if source_id is not None:
        src_row = project.query_one(
            "SELECT i.id, i.name, s.metadata FROM items i "
            "JOIN sources s ON s.item_id = i.id "
            "WHERE i.id = ? AND i.type = 'source'", (source_id,))
        if src_row is not None:
            text = project.scalar(
                "SELECT plain_text FROM sources WHERE item_id = ?",
                (src_row["id"],)) or ""
            add(src_row["id"], src_row["name"], "source", text)
            if scope == "all":
                try:
                    meta = json.loads(src_row["metadata"] or "{}")
                except (TypeError, ValueError):
                    meta = {}
                for path, value in _walk_strings(meta, "metadata"):
                    add(src_row["id"], src_row["name"], "metadata",
                        value, locator=src_row["id"], field=path)
        else:
            memo_row = project.query_one(
                "SELECT i.id, i.name FROM items i JOIN sources s ON s.item_id = i.id "
                "WHERE i.id = ? AND i.type = 'memo'", (source_id,))
            if memo_row is None:
                raise KeyError(f"source not found: {source_id}")
            text = project.scalar(
                "SELECT plain_text FROM sources WHERE item_id = ?",
                (memo_row["id"],)) or ""
            add(memo_row["id"], memo_row["name"], "memo", text)
    else:
        source_rows = project.query(
            "SELECT i.id, i.name, s.plain_text, s.metadata FROM items i "
            "JOIN sources s ON s.item_id = i.id "
            "WHERE i.type = 'source' ORDER BY i.hierarchical_name, i.id")
        for row in source_rows:
            add(row["id"], row["name"], "source", row["plain_text"] or "")
            if scope == "all":
                try:
                    meta = json.loads(row["metadata"] or "{}")
                except (TypeError, ValueError):
                    meta = {}
                for path, value in _walk_strings(meta, "metadata"):
                    add(row["id"], row["name"], "metadata", value,
                        locator=row["id"], field=path)
        memo_rows = project.query(
            "SELECT i.id, i.name, s.plain_text FROM items i "
            "JOIN sources s ON s.item_id = i.id "
            "WHERE i.type = 'memo' ORDER BY i.hierarchical_name, i.id")
        for row in memo_rows:
            add(row["id"], row["name"], "memo", row["plain_text"] or "")
        annotation_rows = project.query(
            """SELECT a.id, a.text, i.name AS parent_name
               FROM annotations a LEFT JOIN items i ON i.id = a.item_id
               ORDER BY a.item_id, a.start_x, a.id""")
        for row in annotation_rows:
            parent = row["parent_name"] or "item"
            add(row["id"], f"Annotation on {parent}",
                "annotation", row["text"] or "")
        # Case identity fields (name, alias, description) are participant
        # data even without any source text; scan them in every scope.
        for row in project.query(
                "SELECT id, name, description, props FROM items "
                "WHERE type = 'case' ORDER BY hierarchical_name, id"):
            add(row["id"], row["name"], "case", row["name"] or "",
                locator=row["id"], field="name")
            add(row["id"], row["name"], "case", row["description"] or "",
                locator=row["id"], field="description")
            try:
                props = json.loads(row["props"] or "{}")
            except (TypeError, ValueError):
                props = {}
            if isinstance(props, dict) and isinstance(props.get("alias"), str):
                add(row["id"], row["name"], "case", props["alias"],
                    locator=row["id"], field="alias")
        # Attribute values (case and file classifications) may carry names,
        # contacts or other identifiers; scan them in every scope too.
        for row in project.query(
                "SELECT v.id, v.item_id, v.value_text, a.name AS attr_name, "
                "i.name AS item_name "
                "FROM attribute_values v "
                "JOIN attributes a ON a.id = v.attribute_id "
                "JOIN items i ON i.id = v.item_id "
                "WHERE v.value_text IS NOT NULL AND v.value_text != '' "
                "ORDER BY v.item_id, v.ordinal, v.id"):
            add(row["item_id"], row["item_name"], "attribute_value",
                row["value_text"], locator=row["id"],
                field=row["attr_name"])

    if scope == "all" and source_id is None:
        settings = project.settings() or {}
        for entry in settings.get("logbook") or []:
            if not isinstance(entry, dict):
                continue
            eid = str(entry.get("id") or "logbook")
            title = str(entry.get("title") or "")
            for field in ("title", "body"):
                if entry.get(field):
                    add(eid, title or "Logbook entry", "logbook",
                        str(entry[field]), locator=eid, field=field)
            tags = entry.get("tags")
            if isinstance(tags, list):
                for idx, tag in enumerate(tags):
                    if isinstance(tag, str) and tag:
                        add(eid, title or "Logbook entry", "logbook", tag,
                            locator=eid, field=f"tags[{idx}]")
        for session in settings.get("ai_chat_sessions") or []:
            if not isinstance(session, dict):
                continue
            sid = str(session.get("id") or "chat")
            if session.get("title"):
                add(sid, str(session["title"]), "chat_session",
                    str(session["title"]), locator=sid, field="title")
            for msg in session.get("messages") or []:
                if not isinstance(msg, dict):
                    continue
                mid = str(msg.get("id") or sid)
                if msg.get("content"):
                    add(mid, str(session.get("title") or "Chat message"),
                        "chat_message", str(msg["content"]),
                        locator=mid, field="content")
                for idx, cit in enumerate(msg.get("citations") or []):
                    if isinstance(cit, dict) and cit.get("text"):
                        add(mid, str(session.get("title") or "Chat message"),
                            "chat_message", str(cit["text"]),
                            locator=mid, field=f"citations[{idx}].text")
        statement = settings.get("ai_use_statement")
        if isinstance(statement, (dict, list, str)):
            for path, value in _walk_strings(statement, "statement"):
                add("statement", "AI use statement draft", "statement",
                    value, locator="statement", field=path)
        prompts = settings.get("ai_prompts")
        if isinstance(prompts, (dict, list)):
            for path, value in _walk_strings(prompts, "prompts"):
                add("prompts", "Prompt library", "prompt", value,
                    locator="prompts", field=path)
        for row in project.query(
                "SELECT item_id, content, config FROM reports ORDER BY item_id"):
            rid = row["item_id"]
            if row["content"]:
                add(rid, "Report", "report", row["content"],
                    locator=rid, field="content")
            try:
                cfg = json.loads(row["config"] or "{}")
            except (TypeError, ValueError):
                cfg = {}
            for path, value in _walk_strings(cfg, "config"):
                add(rid, "Report", "report", value,
                    locator=rid, field=path)
        for row in project.query(
                "SELECT row_item_id, col_item_id, summary "
                "FROM framework_summaries ORDER BY row_item_id, col_item_id"):
            cid = f"{row['row_item_id']}:{row['col_item_id']}"
            add(cid, "Framework cell summary", "framework_cell",
                row["summary"] or "", locator=cid, field="summary")
        for row in project.query(
                "SELECT id, anchor_quote, summary_quote, note "
                "FROM framework_summary_links ORDER BY id"):
            for field in ("anchor_quote", "summary_quote", "note"):
                if row[field]:
                    add(row["id"], "Framework summary link",
                        "framework_link", row[field],
                        locator=row["id"], field=field)
        for row in project.query(
                "SELECT q.item_id, q.query_type, q.criteria, i.name "
                "FROM queries q JOIN items i ON i.id = q.item_id "
                "ORDER BY q.item_id"):
            try:
                criteria = json.loads(row["criteria"] or "{}")
            except (TypeError, ValueError):
                criteria = {}
            for path, value in _walk_strings(criteria, "criteria"):
                add(row["item_id"], row["name"], "query", value,
                    locator=row["item_id"], field=path)
        for row in project.query(
                "SELECT item_id, config, layout FROM matrices ORDER BY item_id"):
            try:
                cfg = json.loads(row["config"] or "{}")
                layout = json.loads(row["layout"] or "{}")
            except (TypeError, ValueError):
                continue
            for path, value in _walk_strings(cfg, "config"):
                add(row["item_id"], "Matrix", "matrix", value,
                    locator=row["item_id"], field=path)
            for path, value in _walk_strings(layout, "layout"):
                add(row["item_id"], "Matrix", "matrix", value,
                    locator=row["item_id"], field=path)
        for row in project.query(
                "SELECT id, label, value_key FROM attribute_options ORDER BY id"):
            add(row["id"], "Attribute option", "attribute_option",
                row["label"] or "", locator=row["id"], field="label")
            if row["value_key"]:
                add(row["id"], "Attribute option", "attribute_option",
                    row["value_key"], locator=row["id"], field="value_key")
        for row in project.query(
                "SELECT id, contact, notes, consent_reference "
                "FROM consent_records ORDER BY id"):
            for field in ("contact", "notes", "consent_reference"):
                if row[field]:
                    add(row["id"], "Consent record", "consent",
                        row[field], locator=row["id"], field=field)
    return targets


def scan_pii(project: Project, source_id: str | None = None, *,
             scope: str = "content",
             item_types: list[str] | None = None,
             limit: int = 1000) -> dict[str, Any]:
    """Scan project text for PII candidates without persisting findings.

    ``scope="content"`` covers sources, memos (including unlinked) and
    annotations.  ``scope="all"`` additionally covers metadata, logbook, chat,
    statement/prompts, reports, framework cells, saved queries/matrices,
    attribute values and consent-registry fields.  ``limit`` caps returned
    findings while ``total``/``truncated`` still describe the full match set.
    """
    if scope not in ("content", "all"):
        raise ValueError("scope must be content or all")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 \
            or limit > 100_000:
        raise ValueError("limit must be an integer 1..100000")
    if item_types is not None:
        if not isinstance(item_types, list) or any(
                not isinstance(t, str) or not t for t in item_types):
            raise ValueError("item_types must be a list of non-empty strings")
        item_types = list(dict.fromkeys(item_types))
    targets = _scan_targets(project, source_id, scope)
    if item_types is not None:
        targets = [t for t in targets if t["item_type"] in item_types]

    registry_names = _registry_names(project)
    findings: list[dict[str, Any]] = []
    counts: dict[str, int] = {"email": 0, "phone": 0, "url": 0, "ip": 0, "name": 0}
    scanned_by_type: dict[str, int] = {}
    for target in targets:
        scanned_by_type[target["item_type"]] = \
            scanned_by_type.get(target["item_type"], 0) + 1
        for finding in _scan_text(target["text"], registry_names):
            counts[finding["kind"]] = counts.get(finding["kind"], 0) + 1
            findings.append({
                # Legacy fields (source_id/source_name) stay for older clients;
                # item_id/item_type distinguish all scanned stores/fields.
                "source_id": target["id"], "source_name": target["name"],
                "item_id": target["id"], "item_name": target["name"],
                "item_type": target["item_type"],
                "locator": target["locator"], "field": target["field"],
                **finding,
            })
    total = len(findings)
    truncated = total > limit
    if truncated:
        findings = findings[:limit]
    return {
        "findings": findings,
        "counts": counts,
        "total": total,
        "returned": len(findings),
        "truncated": truncated,
        "scope": scope,
        "sources_scanned": scanned_by_type.get("source", 0),
        "memos_scanned": scanned_by_type.get("memo", 0),
        "annotations_scanned": scanned_by_type.get("annotation", 0),
        "cases_scanned": len({
            t["id"] for t in targets if t["item_type"] == "case"}),
        "attributes_scanned": scanned_by_type.get("attribute_value", 0),
        "items_scanned": len(targets),
        "scanned_by_type": scanned_by_type,
    }


def _literal_kind(literal: str) -> str:
    value = (literal or "").strip()
    if _EMAIL_RE.fullmatch(value):
        return "email"
    if _URL_RE.fullmatch(value):
        return "url"
    if _IP_RE.fullmatch(value):
        return "ip"
    digits = re.sub(r"\D", "", value)
    if _PHONE_RE.fullmatch(value) and 9 <= len(digits) <= 15:
        return "phone"
    return "name"


def residual_pii(project: Project, literals: list[str], *,
                 limit_ids: int = 50) -> dict[str, Any]:
    """Bounded count of withdrawn literals/pattern PII left in remaining stores.

    Returns counts, container types and capped ids only — never raw text — so
    the report is safe for tombstones, audit details and CLI/API output.
    """
    clean_literals: list[str] = []
    for lit in literals or []:
        if isinstance(lit, str) and lit.strip() and lit not in clean_literals:
            clean_literals.append(lit.strip())
    targets = [t for t in _scan_targets(project, None, "all")
               if t["item_type"] != "consent"]
    counts: dict[str, int] = {}
    containers: dict[str, int] = {}
    ids: list[str] = []
    total = 0
    for target in targets:
        text = target["text"] or ""
        if not text:
            continue
        kinds: set[str] = {f["kind"] for f in _scan_text(text, [])}
        for literal in clean_literals:
            try:
                if _literal_pattern(literal).search(text):
                    kinds.add(_literal_kind(literal))
            except re.error:
                if literal.casefold() in text.casefold():
                    kinds.add(_literal_kind(literal))
        if not kinds:
            continue
        for kind in kinds:
            counts[kind] = counts.get(kind, 0) + 1
            total += 1
        containers[target["item_type"]] = \
            containers.get(target["item_type"], 0) + 1
        locator = target.get("locator") or target["id"]
        if locator not in ids and len(ids) < limit_ids:
            ids.append(locator)
    return {
        "total": total,
        "counts": counts,
        "containers": containers,
        "item_ids": ids,
        "ids_truncated": len(ids) >= limit_ids,
    }


# -- pseudonyms & masking --------------------------------------------------

def pseudonym_map(project: Project, *, now: str | None = None) -> list[dict[str, Any]]:
    """Deterministic mapping of sources/participants to pseudonyms.

    The mapping itself contains real names and contacts: treat exported
    mapping files as sensitive key material and never include them in shares.
    """
    now = _now(now)
    sources = [dict(r) for r in project.query(
        """SELECT i.id, i.name, i.created_at FROM items i
           JOIN sources s ON s.item_id = i.id
           WHERE i.type = 'source' ORDER BY i.created_at, i.id""")]
    links: dict[str, list[Any]] = {}
    for row in project.query(
            """SELECT sc.source_id, c.* FROM source_consents sc
               JOIN consent_records c ON c.id = sc.consent_id
               ORDER BY c.participant_code, c.id"""):
        links.setdefault(row["source_id"], []).append(row)
    # Base pseudonym per source: linked participant code, else S01/S02/...
    base: dict[str, str] = {}
    chosen: dict[str, Any] = {}
    for idx, src in enumerate(sources, start=1):
        linked = links.get(src["id"], [])
        if linked:
            base[src["id"]] = linked[0]["participant_code"]
            chosen[src["id"]] = linked[0]
        else:
            base[src["id"]] = f"S{idx:02d}"
    totals: dict[str, int] = {}
    for code in base.values():
        totals[code] = totals.get(code, 0) + 1
    seen: dict[str, int] = {}
    out: list[dict[str, Any]] = []
    for src in sources:
        code = base[src["id"]]
        seen[code] = seen.get(code, 0) + 1
        pseudo = code if totals[code] == 1 else f"{code}-{seen[code]:02d}"
        row = chosen.get(src["id"])
        out.append({
            "source_id": src["id"],
            "source_name": src["name"],
            "pseudonym": pseudo,
            "consent_id": row["id"] if row is not None else "",
            "participant_code": row["participant_code"] if row is not None else "",
            "participant_name": row["participant_name"] if row is not None else "",
            "contact": row["contact"] if row is not None else "",
            "status": row["status"] if row is not None else "not_recorded",
            "expires_at": row["expires_at"] if row is not None else None,
            "active": _consent_active(row, now) if row is not None else False,
        })
    return out


def pseudonym_map_text(project: Project, fmt: str = "json") -> tuple[str, str, str]:
    """Return ``(text, media_type, extension)`` for the pseudonym mapping."""
    fmt = (fmt or "json").strip().lower()
    rows = pseudonym_map(project)
    if fmt == "json":
        return (json.dumps({"sources": rows}, ensure_ascii=False, indent=2),
                "application/json", "json")
    if fmt == "csv":
        buf = io.StringIO()
        cols = ["source_id", "source_name", "pseudonym", "consent_id",
                "participant_code", "participant_name", "contact", "status",
                "expires_at", "active"]
        writer = csv.DictWriter(buf, fieldnames=cols, lineterminator="\r\n")
        writer.writeheader()
        for row in rows:
            safe = {k: (("'" + v) if isinstance(v, str)
                        and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v)
                    for k, v in row.items()}
            writer.writerow({**safe, "active": "true" if row["active"] else "false"})
        return buf.getvalue(), "text/csv", "csv"
    raise ValueError("format must be 'json' or 'csv'")


_PII_RULES: list[tuple[Any, str, str]] = [
    (_URL_RE, "url", _PII_TOKEN["url"]),
    (_EMAIL_RE, "email", _PII_TOKEN["email"]),
    (_IP_RE, "ip", _PII_TOKEN["ip"]),
    (_PHONE_RE, "phone", _PII_TOKEN["phone"]),
]


def _mask_rule_piece(kind: str, value: str, match: Any) -> tuple[int, int, str, int, str]:
    """Return (full_start, full_end, token, trim_end, full_replacement).

    URL/email matches keep trailing punctuation outside the token (``trim_end``)
    while the full match is replaced once so punctuation is never duplicated.
    """
    raw = match.group(0)
    if kind == "literal":
        return match.start(), match.end(), value, match.end(), value
    if kind in ("url", "email"):
        stripped = raw.rstrip(".,;:)]}'\"") if kind == "url" else raw.rstrip(".")
        trim_end = match.start() + len(stripped)
        return match.start(), match.end(), value, trim_end, value + raw[len(stripped):]
    return match.start(), match.end(), value, match.end(), value


def _apply_mask_rules(text: str, rules: list[tuple[Any, str, str]]) -> str:
    value = text
    url_token = next((tok for pat, kd, tok in rules if kd == "url"), "[url]")
    email_token = next((tok for pat, kd, tok in rules if kd == "email"), "[email]")
    did_url_email = False
    for pattern, kind, token in rules:
        if kind in ("url", "email"):
            if did_url_email:
                continue
            did_url_email = True
            parts: list[str] = []
            last = 0
            for start, end, matched_kind, _val in _select_url_email_matches(value):
                parts.append(value[last:start])
                parts.append(url_token if matched_kind == "url" else email_token)
                last = end
            if parts:
                parts.append(value[last:])
                value = "".join(parts)
            continue
        if kind == "literal":
            value = pattern.sub(lambda _m, repl=token: repl, value)
        else:
            def _repl(m: Any, kind: str = kind, token: str = token) -> str:
                return _mask_rule_piece(kind, token, m)[4]
            value = pattern.sub(_repl, value)
    return value


def _pii_masker(text: str) -> str:
    """Mask PII patterns without touching names."""
    return _apply_mask_rules(text, _PII_RULES)


def mask_pseudonym(pseudo: str) -> str:
    """Mask PII-shaped pseudonyms (including ``-01``/``-100`` suffixed variants)."""
    if not isinstance(pseudo, str) or not pseudo:
        return pseudo
    match = re.match(r"^(.*?)-(\d+)$", pseudo, re.DOTALL)
    if match:
        base = _pii_masker(match.group(1))
        if base != match.group(1):
            return unicodedata.normalize(
                "NFC", f"{base}-{match.group(2)}")
    masked = _pii_masker(pseudo)
    if masked != pseudo:
        return unicodedata.normalize("NFC", masked)
    return unicodedata.normalize("NFC", pseudo)


def _rule_target(value: str) -> str:
    return unicodedata.normalize("NFC", mask_pseudonym(value or ""))


def _mask_rule_list(
    project: Project, *, now: str | None = None,
    extra_literals: list[tuple[str, str]] | None = None,
) -> list[tuple[Any, str, str]]:
    """Literal rules, PII pattern rules and pre-protected contact rules.

    Contacts run before PII patterns so a known contact email maps to the
    participant code; PII patterns then run before general short literals so a
    short case/participant name cannot alter an email domain before the email
    rule sees the whole address. Longest literals still win among themselves.
    """
    mapping = pseudonym_map(project, now=now)
    pre_contacts: list[tuple[str, str]] = []
    pre_literals: list[tuple[str, str]] = []
    replacements: list[tuple[str, str]] = []
    seen_keys: set[str] = set()

    def add(old: str, new: str, *, before_pii: bool = False,
            allow_short: bool = False) -> None:
        old = (old or "").strip()
        if not old or (not allow_short and len(old) < 2 and old.isascii()):
            return
        target = _rule_target(new)
        # Multi-word literals (for example "Jules Meyer") cannot be part of an
        # unquoted email local part, so apply them before PII rules; otherwise
        # "Jules Meyer&alice@example.org" would be partly consumed by the
        # email matcher and expose "Jules". Single-token rules stay after PII
        # so a short case name like "Li" cannot rewrite an email TLD.
        if before_pii:
            bucket = pre_contacts
        elif any(ch.isspace() for ch in old):
            bucket = pre_literals
        else:
            bucket = replacements
        for variant in _literal_variants_for_mask(old):
            key = variant.casefold()
            if key not in seen_keys:
                bucket.append((variant, target))
                seen_keys.add(key)

    for row in project.query("SELECT * FROM consent_records ORDER BY id"):
        code = row["participant_code"]
        name = (row["participant_name"] or "").strip()
        add(name, code)
        for token in re.split(r"[\s\-]+", name):
            if len(token) >= 2 or (len(token) == 1 and not token.isascii()):
                add(token, code)
        contact = (row["contact"] or "").strip()
        if len(contact) >= 3:
            add(contact, code, before_pii=True)
    for row in mapping:
        add(row.get("source_name") or "", row["pseudonym"])
    # Case names are often participant names or other identifying labels and
    # must not survive a masked export.  Give each case a stable neutral token.
    case_token_by_id: dict[str, str] = {}
    for idx, row in enumerate(project.query(
            "SELECT id, name, props FROM items WHERE type = 'case' "
            "ORDER BY created_at, id"),
            start=1):
        token = f"CASE-{idx:02d}"
        case_token_by_id[row["id"]] = token
        add(row["name"] or "", token)
        try:
            props_row = json.loads(row["props"] or "{}")
        except (TypeError, ValueError):
            props_row = None
        if isinstance(props_row, dict) and isinstance(props_row.get("alias"), str) \
                and props_row["alias"].strip():
            # Aliases are identifying labels; mask even single-character ones
            # and let the longest-first literal order beat shorter name rules.
            add(unicodedata.normalize("NFC", props_row["alias"].strip()),
                token, allow_short=True)
        if isinstance(props_row, dict):
            # Identities of cases merged/split into this one remain ordinary
            # identifying literals for every masked export (not only sheets).
            for ident in props_row.get("merged_identities") or []:
                if not isinstance(ident, dict):
                    continue
                for key in ("name", "alias"):
                    val = ident.get(key)
                    if isinstance(val, str) and val.strip():
                        add(unicodedata.normalize("NFC", val.strip()),
                            token, allow_short=True)
                for raw_id in ident.get("identifiers") or []:
                    if isinstance(raw_id, str) and raw_id.strip():
                        add(unicodedata.normalize("NFC", raw_id.strip()),
                            token, allow_short=True)
    # Survey respondent identifiers are participant data too: a case template
    # ("Participant {identifier}") embeds them in the case name, but the raw
    # identifier can still appear in copied text or sheet columns.
    if case_token_by_id:
        try:
            ident_rows = project.query(
                "SELECT DISTINCT case_id, identifier FROM dataset_rows "
                "WHERE case_id IS NOT NULL AND identifier IS NOT NULL "
                "UNION SELECT DISTINCT case_id, identifier FROM "
                "dataset_row_history WHERE case_id IS NOT NULL "
                "AND identifier IS NOT NULL")
        except Exception:
            ident_rows = []
        for row in ident_rows:
            cid = row["case_id"]
            token = case_token_by_id.get(cid)
            ident = (row["identifier"] or "").strip()
            if token and ident:
                add(unicodedata.normalize("NFC", ident), token,
                    allow_short=True)
    for old, new in (extra_literals or []):
        add(old, new, allow_short=True)
    pre_contacts.sort(key=lambda item: -len(item[0]))
    pre_literals.sort(key=lambda item: -len(item[0]))
    replacements.sort(key=lambda item: -len(item[0]))
    rules: list[tuple[Any, str, str]] = [
        (_literal_pattern(old, email_boundary=True), "literal", new)
        for old, new in pre_contacts
    ]
    rules.extend(
        (_literal_pattern(old), "literal", new)
        for old, new in pre_literals
    )
    rules.extend(_PII_RULES)
    rules.extend(
        (_literal_pattern(old), "literal", new)
        for old, new in replacements
    )
    return rules


def build_masker(
    project: Project, *, now: str | None = None,
    extra_literals: list[tuple[str, str]] | None = None,
) -> Callable[[str], str]:
    """Return a text masker for ``redaction='masked'`` exports.

    * participant real names (and their individual name tokens) and contacts
      are replaced by the participant code,
    * source names are replaced by deterministic pseudonyms,
    * emails, URLs, IP addresses and phone numbers become ``[email]`` etc.
    """
    rules = _mask_rule_list(project, now=now, extra_literals=extra_literals)

    def mask(value: str) -> str:
        if not isinstance(value, str) or not value:
            return value
        return _apply_mask_rules(value, rules)

    return mask


def mask_text_with_positions(
    project: Project, text: str, spans: list[tuple[int, int]], *,
    now: str | None = None,
) -> tuple[str, list[tuple[int, int]]]:
    """Mask *text* and remap character spans from the original to masked text.

    Spans fully or partially inside a replaced match are widened to cover the
    replacement token so coding selections remain valid in masked shares.
    """
    rules = _mask_rule_list(project, now=now)
    current = text
    positions: list[list[Any]] = []
    for start, end in spans:
        positions.append([max(0, min(len(text), int(start))), "start"])
        positions.append([max(0, min(len(text), int(end))), "end"])
    did_url_email = False
    url_token = next((tok for pat, kd, tok in rules if kd == "url"), "[url]")
    email_token = next((tok for pat, kd, tok in rules if kd == "email"), "[email]")
    for pattern, kind, token in rules:
        if kind in ("url", "email"):
            if did_url_email:
                continue
            did_url_email = True
            reps = []
            for start, end, matched_kind, _val in _select_url_email_matches(current):
                tok = url_token if matched_kind == "url" else email_token
                reps.append((start, end, tok, end, tok))
            if not reps:
                continue
        else:
            matches = list(pattern.finditer(current))
            if not matches:
                continue
            if kind == "literal":
                reps = [(m.start(), m.end(), token, m.end(), token) for m in matches]
            else:
                reps = [_mask_rule_piece(kind, token, m) for m in matches]
            if not reps:
                continue
        for pos in positions:
            cur = pos[0]
            role = pos[1]
            delta = 0
            new_pos = cur
            for full_s, full_e, tok, trim_end, repl_full in reps:
                if cur >= full_e:
                    delta += len(repl_full) - (full_e - full_s)
                    new_pos = cur + delta
                elif cur > full_s:
                    if cur < trim_end:
                        new_pos = full_s + delta + (0 if role == "start" else len(tok))
                    elif cur == trim_end:
                        new_pos = full_s + delta + len(tok)
                    else:
                        new_pos = full_s + delta + len(tok) + (cur - trim_end)
                    break
                else:
                    new_pos = cur + delta
                    break
            pos[0] = new_pos
        out: list[str] = []
        last = 0
        for full_s, full_e, _tok, _trim_end, repl_full in reps:
            out.append(current[last:full_s])
            out.append(repl_full)
            last = full_e
        out.append(current[last:])
        current = "".join(out)
    mapped: list[tuple[int, int]] = []
    for i in range(0, len(positions), 2):
        s_pos = positions[i][0]
        e_pos = positions[i + 1][0] if i + 1 < len(positions) else s_pos
        if e_pos < s_pos:
            e_pos = s_pos
        mapped.append((s_pos, e_pos))
    return current, mapped


def mask_text(project: Project, text: str, *, now: str | None = None) -> str:
    return build_masker(project, now=now)(text)


# Keys whose scalar values are structural identifiers/enums/counters and must
# never be rewritten by redaction.  Large containers under these names are
# still recursed (top-level "sources" is a list of source descriptors).
_ALWAYS_SKIP_KEYS = {"excluded_source_ids", "scope_ids", "effective_blocks"}
_NO_MASK_SCALAR_KEYS = {
    "id", "item_id", "source_id", "case_id", "code_id", "reference_id",
    "region_id", "suggestion_id", "run_id", "matrix_id",
    "framework_id", "from_item_id", "to_item_id", "type_item_id",
    "from_region_id", "to_region_id", "query_item_id", "coding_reference_id",
    "format", "kind", "type", "ref_type", "source_type", "redaction",
    "dataset", "template", "media_type", "extension", "status", "prompt_name",
    "prompt_hash", "report_id", "generated_from_modified_at", "created_at",
    "modified_at", "updated_at", "expires_at", "granted_at", "decided_at",
    "start_x", "length_x", "start_y", "length_y", "start_z", "cluster_id",
    "count", "count_type", "references", "sources", "coded_chars",
    "tokens_in", "tokens_out", "cost_usd", "confidence", "coverage",
    "grounded", "char_count", "word_count", "pages", "source", "target",
    "ai_assisted", "from_item_id", "to_item_id", "item_type", "generated_at",
    "is_ai", "coder_kind", "coder_identity", "coder_badge", "coder_id",
    "coder_initials", "coder_color_hex", "ai_confirmation_source",
    "ai_confirmed_by",
}


def case_pseudonym_map(
    project: Project, *, now: str | None = None,
    masker: Callable[[str], str] | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Stable structural tokens for cases: ``(by_id, by_name)``.

    Participant-name literals map to their pseudonym when the masker changes
    the name; duplicate case names, single-character ASCII names and empty
    names get distinct ``CASE-NN`` tokens so two cases can never collapse to
    the same structural label.
    """
    active_masker = masker or build_masker(project, now=now)
    clock = _now(now)
    from . import cases as cases_svc
    rows = list(project.query(
        "SELECT id, name FROM items WHERE type = 'case' "
        "ORDER BY created_at, rowid"))
    name_counts: dict[str, int] = {}
    for row in rows:
        key = (row["name"] or "").casefold()
        if key:
            name_counts[key] = name_counts.get(key, 0) + 1

    def participant_code_for(case_id: str) -> str | None:
        explicit = [r["participant_code"] for r in project.query(
            """SELECT DISTINCT c.participant_code, c.id
               FROM consent_cases cc JOIN consent_records c ON c.id = cc.consent_id
               WHERE cc.case_id = ? ORDER BY c.participant_code, c.id""",
            (case_id,))]
        codes = {c for c in explicit if isinstance(c, str) and c}
        if codes:
            return next(iter(codes)) if len(codes) == 1 else None
        linked = {r["source_id"] for r in project.query(
            "SELECT source_id FROM case_source_links WHERE case_id = ?",
            (case_id,))}
        if not linked:
            try:
                linked = {e["source_id"] for e in
                          cases_svc._legacy_attachments(project, case_id)
                          if e.get("origin") in (
                              "legacy_parent", "legacy_relationship")}
            except Exception:
                linked = set()
        if not linked:
            return None
        phl = ",".join("?" for _ in linked)
        codes = set()
        for row in project.query(
                f"""SELECT DISTINCT c.participant_code, c.status, c.expires_at
                    FROM source_consents sc
                    JOIN consent_records c ON c.id = sc.consent_id
                    WHERE sc.source_id IN ({phl})""", sorted(linked)):
            if _consent_active(row, clock) and isinstance(
                    row["participant_code"], str) and row["participant_code"]:
                codes.add(row["participant_code"])
        return next(iter(codes)) if len(codes) == 1 else None

    base: dict[str, str] = {}
    neutral: set[str] = set()
    for idx, row in enumerate(rows, start=1):
        code = participant_code_for(row["id"])
        if code:
            base[row["id"]] = mask_pseudonym(code)
            continue
        cname = row["name"] or ""
        masked_name = active_masker(cname) if cname else ""
        duplicate_name = name_counts.get(cname.casefold(), 0) > 1
        if not cname or duplicate_name or masked_name == cname:
            neutral.add(row["id"])
        else:
            base[row["id"]] = masked_name
    totals: dict[str, int] = {}
    for cid, token in base.items():
        if cid not in neutral:
            totals[token] = totals.get(token, 0) + 1
    used: set[str] = set()
    by_id: dict[str, str] = {}
    for row in rows:
        cid = row["id"]
        if cid in neutral:
            continue
        base_token = base[cid]
        if totals.get(base_token, 0) > 1 or base_token in used:
            n = 1
            token = f"{base_token}-{n:02d}"
            while token in used:
                n += 1
                token = f"{base_token}-{n:02d}"
        else:
            token = base_token
        by_id[cid] = token
        used.add(token)
    for idx, row in enumerate(rows, start=1):
        cid = row["id"]
        if cid not in neutral:
            continue
        candidate = f"CASE-{idx:02d}"
        n = idx
        while candidate in used:
            n += 1
            candidate = f"CASE-{n:02d}"
        by_id[cid] = candidate
        used.add(candidate)
    by_name: dict[str, str] = {}
    for row in rows:
        if row["name"]:
            by_name.setdefault(row["name"], by_id[row["id"]])
    return by_id, by_name


def mask_export_data(
    project: Project,
    data: dict[str, Any],
    *,
    now: str | None = None,
    extract_source_ids: dict[str, str] | None = None,
    recompute_quotes: bool = True,
    quote_redactor: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Mask an export snapshot without corrupting structural fields.

    Source descriptors are pseudonymised by id (so even one-character or
    punctuation-only names are hidden), then every human-readable string is
    passed through the text masker.  Identifiers, enums, dates and counters are
    copied verbatim.
    """
    masker = build_masker(project, now=now)
    mapping = pseudonym_map(project, now=now)
    by_id = {row["source_id"]: row["pseudonym"] for row in mapping}
    by_name = {row["source_name"]: row["pseudonym"] for row in mapping}

    def walk(value: Any, key: str | None = None) -> Any:
        if isinstance(value, dict):
            return {k: walk(v, k) for k, v in value.items()}
        if isinstance(value, list):
            if key in _ALWAYS_SKIP_KEYS:
                return list(value)
            if key == "blocks":
                # Block type selectors are structural; custom block titles are
                # human-readable and must be masked.
                out_blocks: list[Any] = []
                for item in value:
                    if isinstance(item, dict):
                        out_blocks.append({
                            k: (v if k == "type" else walk(v, k))
                            for k, v in item.items()})
                    else:
                        out_blocks.append(item)
                return out_blocks
            return [walk(v, key) for v in value]
        if isinstance(value, str):
            if key in _ALWAYS_SKIP_KEYS or key in _NO_MASK_SCALAR_KEYS:
                return value
            return masker(value)
        return value

    result = walk(data)

    def _display(pseudo: str) -> str:
        # Pseudonym codes are user-supplied: never emit PII-shaped (e.g. email)
        # or unescaped codes verbatim into structured fields.
        return mask_pseudonym(pseudo)

    by_id_display = {k: _display(v) for k, v in by_id.items()}
    by_name_display = {k: _display(v) for k, v in by_name.items()}

    # Structural case pseudonyms: literal rules cannot safely replace
    # single-character ASCII case names (e.g. "X"), so always map structured
    # case fields by case id / exact name to a neutral or pseudonym token.
    case_id_tokens, case_name_tokens = case_pseudonym_map(
        project, now=now, masker=masker)
    def _case_part_token(part: str) -> str:
        if part in case_name_tokens:
            return case_name_tokens[part]
        # Duplicate case names are exported as "Name [case_id]" so extracts do
        # not collapse them; map the trailing id to its own pseudonym token.
        if part.endswith("]") and " [" in part:
            base, suffix = part.rsplit(" [", 1)
            case_id = suffix[:-1]
            if case_id in case_id_tokens:
                return case_id_tokens[case_id]
        return part

    for extract in result.get("extracts") or []:
        if isinstance(extract, dict) and extract.get("case"):
            extract["case"] = "; ".join(
                _case_part_token(part)
                for part in str(extract["case"]).split("; "))
    for case_row in result.get("cases") or []:
        if not isinstance(case_row, dict):
            continue
        token = case_id_tokens.get(case_row.get("case_id"))
        if token:
            case_row["case_name"] = token
            case_row["case_path"] = token

    # Structured pseudonymisation by id/original name for fields whose
    # user-chosen names may be shorter than the literal-mask threshold.
    for src in result.get("sources") or []:
        if isinstance(src, dict) and src.get("id") in by_id_display:
            src["name"] = by_id_display[src["id"]]
            src["path"] = by_id_display[src["id"]]
    for extract in result.get("extracts") or []:
        if not isinstance(extract, dict):
            continue
        if extract.get("coder_kind") == "ai":
            # Reserved virtual coder identity must survive literal masking.
            extract["coder"] = "AI Agent"
        sid = (extract_source_ids or {}).get(extract.get("reference_id"))
        if sid in by_id_display:
            extract["source_name"] = by_id_display[sid]
            extract["source_path"] = by_id_display[sid]
            continue
        orig = extract.get("source_name")
        if orig in by_name_display:
            pseudo = by_name_display[orig]
            extract["source_name"] = pseudo
            extract["source_path"] = pseudo
        elif extract.get("source_type") == "memo":
            # Memo extracts keep their leaf memo name; ancestor folders may
            # contain unmasked private labels.
            extract["source_path"] = extract.get("source_name") or ""
    cbd = result.get("code_by_document") or {}
    for col in cbd.get("columns") or []:
        if isinstance(col, dict) and col.get("id") in by_id_display:
            col["name"] = by_id_display[col["id"]]
            col["path"] = by_id_display[col["id"]]
    for memo in result.get("memos") or []:
        if not isinstance(memo, dict):
            continue
        if isinstance(memo.get("path"), str):
            # Drop ancestor paths in masked shares; memo names are already masked.
            memo["path"] = memo.get("name") or ""
        if callable(quote_redactor) and isinstance(memo.get("text"), str):
            # Same ordering as quotes: masked full text first, then custom.
            memo["text"] = quote_redactor(memo["text"])
    for rel in result.get("relationships") or []:
        if not isinstance(rel, dict):
            continue
        if rel.get("from_item_id") in by_id_display:
            rel["from_name"] = by_id_display[rel["from_item_id"]]
        elif rel.get("from_item_id") in case_id_tokens:
            rel["from_name"] = case_id_tokens[rel["from_item_id"]]
        elif rel.get("from_name") in by_name_display:
            rel["from_name"] = by_name_display[rel["from_name"]]
        elif rel.get("from_name") in case_name_tokens:
            rel["from_name"] = case_name_tokens[rel["from_name"]]
        if rel.get("to_item_id") in by_id_display:
            rel["to_name"] = by_id_display[rel["to_item_id"]]
        elif rel.get("to_item_id") in case_id_tokens:
            rel["to_name"] = case_id_tokens[rel["to_item_id"]]
        elif rel.get("to_name") in by_name_display:
            rel["to_name"] = by_name_display[rel["to_name"]]
        elif rel.get("to_name") in case_name_tokens:
            rel["to_name"] = case_name_tokens[rel["to_name"]]
    for graph_name in ("cooccurrence", "relationships"):
        graph = (result.get("graphs") or {}).get(graph_name) or {}
        for node in graph.get("nodes") or []:
            if not isinstance(node, dict):
                continue
            if node.get("id") in by_id_display:
                node["label"] = by_id_display[node["id"]]
                node["path"] = by_id_display[node["id"]]
            elif node.get("id") in case_id_tokens:
                node["label"] = case_id_tokens[node["id"]]
                node["path"] = case_id_tokens[node["id"]]
            elif node.get("label") in by_name_display:
                pseudo = by_name_display[node["label"]]
                node["label"] = pseudo
                node["path"] = pseudo
            elif node.get("label") in case_name_tokens:
                token = case_name_tokens[node["label"]]
                node["label"] = token
                node["path"] = token
    def _mask_label(label: Any) -> Any:
        """Mask composite labels ("X, Y", "Path\\X", "Attr = X") structurally."""
        if not isinstance(label, str) or not label:
            return label
        pieces = label.split(", ")
        mapped: list[str] = []
        for piece in pieces:
            if piece in case_name_tokens:
                mapped.append(case_name_tokens[piece])
            elif piece in by_name_display:
                mapped.append(by_name_display[piece])
            else:
                mapped.append(masker(piece))
        return ", ".join(mapped)

    for matrix in result.get("matrices") or []:
        if not isinstance(matrix, dict):
            continue
        for key in ("row_labels", "column_labels"):
            if isinstance(matrix.get(key), list):
                matrix[key] = [_mask_label(label) for label in matrix[key]]
    for framework in result.get("frameworks") or []:
        if not isinstance(framework, dict):
            continue
        for key in ("row_labels", "column_labels"):
            if isinstance(framework.get(key), list):
                framework[key] = [_mask_label(label)
                                  for label in framework[key]]
        if isinstance(framework.get("path"), str):
            framework["path"] = _mask_label(framework["path"])

    # Re-derive quoted excerpts from the FULL source (or region) text with
    # span remapping.  Masking a pre-sliced quote can miss a phone/email/name
    # that was cut by the coding boundary, leaking a partial identifier.
    extract_list = result.get("extracts") or []
    if recompute_quotes and extract_source_ids and extract_list:
        text_cache: dict[tuple[str, str], str] = {}
        grouped: dict[tuple[str, str], list[tuple[dict[str, Any], int, int]]] = {}
        for ex in extract_list:
            if not isinstance(ex, dict) or ex.get("ref_type") != "coding":
                continue
            # Only re-derive quotes that actually existed.  Non-text/dataset
            # refs deliberately export an empty quote; re-slicing raw text
            # would invent a quote the unmasked export never showed.  Custom
            # pre-redacted quotes are likewise preserved via recompute_quotes.
            if not ex.get("quote"):
                continue
            sid = extract_source_ids.get(ex.get("reference_id"))
            if not sid:
                continue
            try:
                start = int(ex.get("start_x") or 0)
                length = int(ex.get("length_x") or 0)
            except (TypeError, ValueError):
                continue
            if length <= 0 or start < 0:
                continue
            rid = ex.get("region_id")
            if rid:
                key = ("region", str(rid))
                if key not in text_cache:
                    row = project.query_one(
                        "SELECT text, source_id FROM regions WHERE id = ?",
                        (str(rid),))
                    if row is None or row["source_id"] != sid:
                        continue
                    text_cache[key] = row["text"] or ""
            else:
                key = ("source", sid)
                if key not in text_cache:
                    row = project.query_one(
                        "SELECT plain_text FROM sources WHERE item_id = ?",
                        (sid,))
                    if row is None:
                        continue
                    text_cache[key] = row["plain_text"] or ""
            full = text_cache.get(key)
            if full is None or start + length > len(full):
                continue
            grouped.setdefault(key, []).append((ex, start, start + length))
        for key, entries in grouped.items():
            full = text_cache[key]
            spans = [(s, e) for _ex, s, e in entries]
            masked_text, mapped = mask_text_with_positions(
                project, full, spans, now=now)
            for (ex, _s, _e), (ms, me) in zip(entries, mapped):
                ex["quote"] = masked_text[ms:me]
                # Exported coordinates must address the masked text, not the
                # original text: masking can lengthen/shorten a span (e.g. a
                # phone number becomes "[phone]"), so keeping raw start/length
                # would point at the wrong characters in a masked bundle.
                ex["start_x"] = ms
                ex["length_x"] = me - ms
                if callable(quote_redactor):
                    # Still honour caller-supplied quote redaction, but apply
                    # it AFTER masking the full-text slice so a partial quote
                    # can never expose a raw PII fragment.
                    ex["quote"] = quote_redactor(ex["quote"])
                    ex["length_x"] = len(ex["quote"])
    if isinstance(result, dict):
        result["coordinate_space"] = (
            "custom" if callable(quote_redactor) else "masked")
    return result


def apply_mask(value: Any, masker: Callable[[str], str]) -> Any:
    """Recursively mask string values (simple helper; exports use mask_export_data)."""
    if isinstance(value, str):
        return masker(value)
    if isinstance(value, list):
        return [apply_mask(v, masker) for v in value]
    if isinstance(value, tuple):
        return [apply_mask(v, masker) for v in value]
    if isinstance(value, dict):
        return {k: apply_mask(v, masker) for k, v in value.items()}
    return value
