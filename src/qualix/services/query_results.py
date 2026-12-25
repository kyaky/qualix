"""Saved query-results snapshots (GAP-QRY-03 / QRY-03).

A snapshot is an immutable item (``type='query_result'``) whose JSON payload
lives in the existing ``query_results`` table.  Snapshots survive deletion of
their source saved query and can be checked for staleness against the current
project/coding.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from ..constants import ItemType
from ..db import Project, new_id, utcnow
from . import audit as audit_svc
from . import items as items_svc
from . import privacy_guard
from . import queries as queries_svc
from . import qql as qql_svc
from . import saved_queries as saved_queries_svc
from . import search as search_svc

SNAPSHOT_VERSION = 1
MAX_SNAPSHOT_BYTES = 5_000_000
SUPPORTED_SNAPSHOT_TYPES = ("text_search", "coding", "qql")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _checksum(snapshot: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(snapshot).encode("utf-8")).hexdigest()


def _result_checksum(result: Any) -> str:
    return hashlib.sha256(_canonical_json(result).encode("utf-8")).hexdigest()


def _check_parent(project: Project, parent_id: Any) -> str | None:
    if parent_id is None:
        return None
    if not isinstance(parent_id, str) or not parent_id.strip():
        raise ValueError("parent_id must be a non-empty string")
    parent_id = parent_id.strip()
    parent = items_svc.get(project, parent_id)
    if parent is None:
        raise ValueError(f"parent item not found: {parent_id}")
    return parent_id


def _evaluate(project: Project, qtype: str, criteria: dict[str, Any]
              ) -> tuple[dict[str, Any], int]:
    """Evaluate normalized criteria (read-only) -> (result, total)."""
    qtype = qtype.strip()
    if qtype not in SUPPORTED_SNAPSHOT_TYPES:
        raise ValueError(
            "query_type must be one of: " + ", ".join(SUPPORTED_SNAPSHOT_TYPES))
    normalized = saved_queries_svc.validate_criteria(project, qtype, criteria)
    has_scope = "scope_ids" in normalized
    scope_ids = normalized.get("scope_ids") or None
    if has_scope and not scope_ids:
        if qtype == "text_search":
            return {"hits": [], "total": 0, "by_source": {}}, 0
        if qtype == "coding":
            return {"sources": [], "total_segments": 0,
                    "source_count": 0}, 0
        parsed = qql_svc.parse_qql(project, normalized["expression"])
        return {
            "expression": normalized["expression"],
            "normalized": parsed["normalized"],
            "criteria": parsed["criteria"],
            "codes": parsed["codes"],
            "result": {"sources": [], "total_segments": 0,
                       "source_count": 0},
            "total_segments": 0,
            "source_count": 0,
        }, 0
    if qtype == "text_search":
        result = search_svc.text_search(
            project, normalized["query"], mode=normalized["mode"],
            match_case=normalized["match_case"],
            whole_words=normalized["whole_words"],
            wildcards=normalized["wildcards"], scope_ids=scope_ids,
            include_children=normalized["include_children"],
            max_hits=normalized.get("max_hits", 5000))
        total = result.get("total", len(result.get("hits") or []))
        return result, total
    if qtype == "coding":
        result = queries_svc.coding_query(
            project, normalized["criteria"], scope_ids=scope_ids)
        return result, result.get("total_segments", 0)
    result = qql_svc.evaluate_qql(
        project, normalized["expression"], scope_ids=scope_ids)
    return result, result.get("total_segments", 0)


def _row_to_public(project: Project, row: Any) -> dict[str, Any]:
    d = dict(row)
    snapshot = json.loads(d.get("result") or "{}")
    source_id = d.get("query_item_id")
    source_exists = bool(
        source_id and project.query_one(
            "SELECT 1 FROM queries WHERE item_id = ?", (source_id,)))
    public = {
        "item_id": d.get("item_id"),
        "name": d.get("name") or "",
        "path": d.get("hierarchical_name") or d.get("name") or "",
        "description": d.get("description") or "",
        "query_type": d.get("query_type") or snapshot.get("query_type"),
        "created_at": d.get("created_at"),
        "modified_at": d.get("modified_at"),
        "source_query_id": source_id or snapshot.get("source_query_id"),
        "source_query_exists": source_exists,
        "total": snapshot.get("total"),
        "captured_at": snapshot.get("captured_at"),
    }
    return public


def create_result(project: Project, *, name: Any, saved_query_id: Any = None,
                  query_type: Any = None, criteria: Any = None,
                  description: Any = "", parent_id: Any = None,
                  mode: Any = "snapshot", user_id: Any = None
                  ) -> dict[str, Any]:
    """Create an immutable snapshot (or matrix) from a saved/ad-hoc query."""
    if project.readonly:
        raise PermissionError("project is opened read-only")
    clean_name = saved_queries_svc._clean_name(name)
    clean_desc = saved_queries_svc._clean_description(description)
    if mode is None:
        mode = "snapshot"
    if mode not in ("snapshot", "matrix"):
        raise ValueError("mode must be snapshot or matrix")
    has_saved = saved_query_id is not None
    has_adhoc = query_type is not None or criteria is not None
    if has_saved == has_adhoc:
        raise ValueError(
            "provide exactly one of saved_query_id or query_type+criteria")
    if has_adhoc and (query_type is None or criteria is None):
        raise ValueError(
            "provide exactly one of saved_query_id or query_type+criteria")
    clean_parent = _check_parent(project, parent_id)
    if saved_query_id is not None:
        if not isinstance(saved_query_id, str) or not saved_query_id.strip():
            raise ValueError("saved_query_id must be a non-empty string")
        saved = saved_queries_svc.get_query(project, saved_query_id.strip())
        qtype = saved["query_type"]
        raw_criteria = saved["criteria"]
        normalized = saved_queries_svc.validate_criteria(
            project, qtype, raw_criteria)
        run = saved_queries_svc.run_query(project, saved["item_id"])
        result = run["result"]
        total = run["total"]
        source_id = saved["item_id"]
        source_modified = saved["modified_at"]
    else:
        qtype = query_type.strip() if isinstance(query_type, str) else ""
        if qtype == "coding_comparison":
            raise ValueError(
                "comparison results cannot be saved; save criteria or export "
                "instead")
        normalized = saved_queries_svc.validate_criteria(
            project, qtype, criteria)
        result, total = _evaluate(project, qtype, normalized)
        source_id = None
        source_modified = None
    if qtype == "coding_comparison":
        raise ValueError(
            "comparison results cannot be saved; save criteria or export "
            "instead")
    if mode == "matrix":
        if qtype not in ("matrix_coding", "crosstab"):
            raise ValueError(
                "mode=matrix is only supported for matrix_coding and "
                "crosstab queries")
        raise ValueError(
            "mode=matrix requires matrix query engines (not yet available)")
    if qtype not in SUPPORTED_SNAPSHOT_TYPES:
        raise ValueError(
            "query_type must be one of: "
            + ", ".join(SUPPORTED_SNAPSHOT_TYPES))
    now = utcnow()
    snapshot = {
        "snapshot_version": SNAPSHOT_VERSION,
        "query_type": qtype,
        "criteria": normalized,
        "result": result,
        "total": total,
        "captured_at": now,
        "source_query_id": source_id,
        "source_query_modified_at": source_modified,
        "privacy_revision": privacy_guard.privacy_revision(project),
    }
    serialized = json.dumps(snapshot, ensure_ascii=False)
    if len(serialized.encode("utf-8")) > MAX_SNAPSHOT_BYTES:
        raise ValueError(
            "result snapshot is too large to save (limit 5 MiB); narrow the "
            "query or export it instead")
    with project.transaction():
        new_item_id = new_id()
        item = items_svc.create(
            project, type=ItemType.QUERY_RESULT, subtype=qtype,
            name=clean_name, description=clean_desc, parent_id=clean_parent,
            created_by=None, commit=False, log=False, item_id=new_item_id)
        project.execute(
            "INSERT INTO query_results(item_id, query_item_id, result, "
            "modified_at) VALUES (?,?,?,?)",
            (new_item_id, source_id, serialized, now))
        project.touch()
        item_row = dict(project.query_one(
            "SELECT * FROM items WHERE id = ?", (new_item_id,)))
        result_row = dict(project.query_one(
            "SELECT * FROM query_results WHERE item_id = ?", (new_item_id,)))
        audit_svc.record_command(
            project, "query_result.create",
            event_type="query_result.created", item_id=new_item_id,
            user_id=None,
            detail={"query_result_id": new_item_id, "query_type": qtype,
                    "name": clean_name,
                    "source_query_id": source_id, "total": total},
            forward={"ops": [
                {"op": "insert_rows", "table": "items",
                 "rows": [item_row]},
                {"op": "insert_rows", "table": "query_results",
                 "rows": [result_row]},
            ]},
            inverse={"ops": [
                {"op": "delete_rows", "table": "query_results",
                 "where": {"item_id": new_item_id}},
                {"op": "delete_rows", "table": "items",
                 "where": {"id": new_item_id}},
            ]})
    return {"query_result": get_result(project, new_item_id)}


def list_results(project: Project, *, query_type: str | None = None
                 ) -> list[dict[str, Any]]:
    if query_type is not None and (
            not isinstance(query_type, str)
            or query_type not in saved_queries_svc.QUERY_TYPES):
        raise ValueError(
            "query_type must be one of: "
            + ", ".join(saved_queries_svc.QUERY_TYPES))
    params: list[Any] = []
    where = ""
    if query_type is not None:
        where = " AND (i.subtype = ? OR qr.query_item_id IN " \
                "(SELECT item_id FROM queries WHERE query_type = ?))"
        params = [query_type, query_type]
    rows = project.query(
        "SELECT i.*, i.id AS item_id, qr.item_id AS qr_item_id, "
        "qr.query_item_id, qr.result, qr.modified_at AS qr_modified_at "
        "FROM items i JOIN query_results qr ON qr.item_id = i.id "
        "WHERE i.type = 'query_result'" + where +
        " ORDER BY i.hierarchical_name, i.id", tuple(params))
    return [_row_to_public(project, row) for row in rows]


def _snapshot_row(project: Project, result_id: str) -> dict[str, Any]:
    if not isinstance(result_id, str) or not result_id:
        raise ValueError("result_id must be a non-empty string")
    row = project.query_one(
        "SELECT i.*, qr.item_id AS qr_item_id, qr.query_item_id, qr.result, "
        "qr.modified_at AS qr_modified_at "
        "FROM items i LEFT JOIN query_results qr ON qr.item_id = i.id "
        "WHERE i.id = ?", (result_id,))
    if row is None:
        raise KeyError(f"saved result not found: {result_id}")
    if row["type"] != ItemType.QUERY_RESULT or row["qr_item_id"] is None:
        raise ValueError(f"not a saved result: {result_id}")
    return dict(row)


def _parse_snapshot(row: dict[str, Any]) -> dict[str, Any]:
    try:
        snapshot = json.loads(row.get("result") or "{}")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"saved result is corrupt: {exc}") from exc
    if not isinstance(snapshot, dict):
        raise ValueError("saved result is corrupt: snapshot is not an object")
    return snapshot


def get_result(project: Project, result_id: str, *, check: bool = False
               ) -> dict[str, Any]:
    row = _snapshot_row(project, result_id)
    snapshot = _parse_snapshot(row)
    source_id = row.get("query_item_id") or snapshot.get("source_query_id")
    source_exists = bool(
        row.get("query_item_id") and project.query_one(
            "SELECT 1 FROM queries WHERE item_id = ?",
            (row["query_item_id"],)))
    public: dict[str, Any] = {
        "item_id": row["id"],
        "name": row.get("name") or "",
        "path": row.get("hierarchical_name") or row.get("name") or "",
        "description": row.get("description") or "",
        "query_type": row.get("subtype") or snapshot.get("query_type"),
        "created_at": row.get("created_at"),
        "modified_at": row.get("modified_at"),
        "snapshot_version": snapshot.get("snapshot_version", 1),
        "criteria": snapshot.get("criteria"),
        "result": snapshot.get("result"),
        "total": snapshot.get("total"),
        "captured_at": snapshot.get("captured_at"),
        "source_query_id": source_id,
        "source_query_modified_at": snapshot.get(
            "source_query_modified_at"),
        "privacy_revision": snapshot.get("privacy_revision"),
        "source_query_exists": source_exists,
        "checksum": _checksum(snapshot),
    }
    if check:
        public["check"] = check_result(project, result_id)
    return public


def check_result(project: Project, result_id: str) -> dict[str, Any]:
    """Read-only freshness check: compare the snapshot with live results."""
    row = _snapshot_row(project, result_id)
    snapshot = _parse_snapshot(row)
    stored_criteria = snapshot.get("criteria")
    stored_result = snapshot.get("result")
    stored_total = snapshot.get("total")
    qtype = snapshot.get("query_type") or row.get("subtype")
    reasons: list[str] = []
    source_missing = False
    criteria_changed = False
    current_total: Any = None
    error: str | None = None
    recompute_failed = False

    live_criteria = stored_criteria
    source_id = row.get("query_item_id")
    source_exists = bool(
        source_id and project.query_one(
            "SELECT 1 FROM queries WHERE item_id = ?", (source_id,)))
    if source_id and not source_exists:
        source_missing = True
        reasons.append("source_query_missing")
    if source_exists and source_id:
        qrow = project.query_one(
            "SELECT query_type, criteria FROM queries WHERE item_id = ?",
            (source_id,))
        if qrow is not None:
            try:
                raw = json.loads(qrow["criteria"] or "{}")
                validated = saved_queries_svc.validate_criteria(
                    project, qrow["query_type"], raw)
            except ValueError as exc:
                error = str(exc)
                recompute_failed = True
                validated = None
            if validated is not None:
                if _canonical_json(validated) != _canonical_json(
                        stored_criteria):
                    criteria_changed = True
                    reasons.append("saved_query_criteria_changed")
                live_criteria = validated
                qtype = qrow["query_type"]

    if not recompute_failed:
        try:
            live_result, current_total = _evaluate(
                project, qtype, live_criteria)
            if _result_checksum(live_result) != _result_checksum(
                    stored_result):
                reasons.append("result_changed")
        except Exception as exc:  # noqa: BLE001 - report as stale state
            error = str(exc)
            recompute_failed = True
            reasons.append(f"recompute_failed: {exc}")
            current_total = None

    current_rev = privacy_guard.privacy_revision(project)
    stored_rev = snapshot.get("privacy_revision")
    if stored_rev != current_rev:
        reasons.append("privacy_revision_changed")
    stale = bool(
        recompute_failed
        or "result_changed" in reasons
        or criteria_changed)
    out: dict[str, Any] = {
        "stale": stale,
        "up_to_date": not stale,
        "reasons": reasons,
        "stored_total": stored_total,
        "current_total": current_total,
        "captured_at": snapshot.get("captured_at"),
        "checked_at": utcnow(),
        "source_query_missing": source_missing,
        "source_query_id": source_id or snapshot.get("source_query_id"),
        "privacy_revision": current_rev,
    }
    if error is not None:
        out["error"] = error
    return out


def delete_result(project: Project, result_id: str, *,
                  user_id: Any = None) -> bool:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    _snapshot_row(project, result_id)  # validates type/missing
    items_svc.delete(project, result_id)
    return True
