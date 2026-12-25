"""Saved text searches, coding queries and QQL queries (QRY-01/QRY-03).

Saved definitions live in the existing ``queries`` table linked to an
``items(type='query')`` row, so they participate in the project tree, backup,
QDPX counts and command journal undo/redo without a schema migration.
"""

from __future__ import annotations

import copy
import json
from typing import Any

from ..constants import ItemType
from ..db import ConflictError, Project, new_id, utcnow
from . import audit as audit_svc
from . import items as items_svc
from . import qql as qql_svc
from . import queries as queries_svc
from . import search as search_svc

QUERY_TYPES = ("text_search", "coding", "qql")
MAX_NAME = 200
MAX_DESCRIPTION = 2000
MAX_CRITERIA_BYTES = 200_000
MAX_SCOPE_IDS = 500
MAX_CRITERIA_NODES = 2000
MAX_CRITERIA_DEPTH = 64
_BOOL_KEYS = ("match_case", "whole_words", "wildcards", "include_children")


def _clean_name(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("name must be a non-empty string")
    name = value.strip()
    if len(name) > MAX_NAME:
        raise ValueError(f"name must be <= {MAX_NAME} characters")
    if "/" in name or "\\" in name:
        raise ValueError("name must not contain '/' or '\\'")
    return name


def _clean_description(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("description must be a string")
    if len(value) > MAX_DESCRIPTION:
        raise ValueError(f"description must be <= {MAX_DESCRIPTION} characters")
    return value


def _check_user(project: Project, user_id: Any) -> str | None:
    if user_id is None:
        return None
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("user_id must be a non-empty string")
    if project.query_one("SELECT 1 FROM users WHERE id = ?", (user_id,)) is None:
        raise ValueError(f"user_id not found: {user_id}")
    return user_id


def _clean_scope_ids(project: Project, raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_SCOPE_IDS:
        raise ValueError(f"scope_ids must be a list of up to {MAX_SCOPE_IDS} ids")
    out: list[str] = []
    for value in raw:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("scope_ids must contain non-empty item ids")
        ident = value.strip()
        if items_svc.get(project, ident) is None:
            raise ValueError(f"scope item not found: {ident}")
        if ident not in out:
            out.append(ident)
    return out


def _validate_coding_node(project: Project, node: Any, *, depth: int,
                          count: list[int]) -> None:
    if not isinstance(node, dict):
        raise ValueError("coding criteria nodes must be objects")
    if depth > MAX_CRITERIA_DEPTH:
        raise ValueError("coding criteria nesting is too deep")
    count[0] += 1
    if count[0] > MAX_CRITERIA_NODES:
        raise ValueError("coding criteria has too many nodes")
    op = node.get("op")
    if op is None:
        allowed = {"code_id", "codes", "include_children"}
        extra = set(node.keys()) - allowed
        if extra:
            raise ValueError(
                "unknown coding leaf field(s): " + ", ".join(sorted(extra)))
        if ("code_id" in node) == ("codes" in node):
            raise ValueError("coding leaf requires exactly one of code_id or codes")
        if "code_id" in node:
            cid = node["code_id"]
            if not isinstance(cid, str) or not cid.strip():
                raise ValueError("code_id must be a non-empty string")
            cid = cid.strip()
            row = project.query_one(
                "SELECT type FROM items WHERE id = ?", (cid,))
            if row is None or row["type"] != ItemType.CODE:
                raise ValueError(f"code not found: {cid}")
            node["code_id"] = cid
        else:
            codes = node["codes"]
            if not isinstance(codes, list) or not codes or len(codes) > 1000:
                raise ValueError("codes must be a non-empty list of code ids")
            normalized_codes: list[str] = []
            for cid in codes:
                if not isinstance(cid, str) or not cid.strip():
                    raise ValueError("codes must contain non-empty code ids")
                cid = cid.strip()
                row = project.query_one(
                    "SELECT type FROM items WHERE id = ?", (cid,))
                if row is None or row["type"] != ItemType.CODE:
                    raise ValueError(f"code not found: {cid}")
                normalized_codes.append(cid)
            node["codes"] = normalized_codes
        if "include_children" in node and not isinstance(
                node["include_children"], bool):
            raise ValueError("include_children must be a boolean")
        return
    if not isinstance(op, str) or op.upper() not in {
            "AND", "OR", "NOT", "ANDNOT", "NEAR", "PRECEDING", "SURROUNDING"}:
        raise ValueError(f"unknown coding operator: {op!r}")
    allowed = {"op", "children", "distance", "within"}
    extra = set(node.keys()) - allowed
    if extra:
        raise ValueError(
            "unknown coding operator field(s): " + ", ".join(sorted(extra)))
    children = node.get("children")
    if not isinstance(children, list) or not children or len(children) > 1000:
        raise ValueError("coding operator requires a non-empty children list")
    if op.upper() == "NOT" and len(children) != 1:
        raise ValueError("NOT requires exactly one child")
    for child in children:
        _validate_coding_node(project, child, depth=depth + 1, count=count)
    if op.upper() == "ANDNOT" and len(children) != 2:
        raise ValueError("ANDNOT requires exactly two children")
    if op.upper() == "NEAR" and "distance" in node:
        dist = node["distance"]
        if (dist is None or isinstance(dist, bool)
                or not isinstance(dist, int)
                or dist < 0 or dist > 1_000_000):
            raise ValueError("NEAR distance must be an integer 0..1000000")
    if (op.upper() == "PRECEDING" and "distance" in node
            and node["distance"] is not None):
        dist = node["distance"]
        if (isinstance(dist, bool) or not isinstance(dist, int)
                or dist < 0 or dist > 1_000_000):
            raise ValueError("PRECEDING distance must be an integer >= 0")
    if "within" in node and not isinstance(node["within"], bool):
        raise ValueError("within must be a boolean")


def validate_criteria(project: Project, query_type: Any,
                      criteria: Any) -> dict[str, Any]:
    """Validate and normalize saved-query criteria strictly."""
    if not isinstance(query_type, str) or query_type.strip() not in QUERY_TYPES:
        raise ValueError("query_type must be one of: " + ", ".join(QUERY_TYPES))
    qtype = query_type.strip()
    if not isinstance(criteria, dict):
        raise ValueError("criteria must be an object")
    try:
        raw_size = len(json.dumps(criteria, ensure_ascii=False))
    except (TypeError, ValueError) as exc:
        raise ValueError("criteria must be JSON serializable") from exc
    if raw_size > MAX_CRITERIA_BYTES:
        raise ValueError("criteria is too large")
    if qtype == "text_search":
        allowed = {"query", "mode", "match_case", "whole_words", "wildcards",
                   "scope_ids", "include_children", "max_hits"}
        extra = set(criteria.keys()) - allowed
        if extra:
            raise ValueError(
                "unknown text_search criteria field(s): "
                + ", ".join(sorted(extra)))
        query = criteria.get("query")
        if not isinstance(query, str) or not query.strip() or len(query) > 500:
            raise ValueError("criteria.query must be a non-empty string <= 500 chars")
        mode = criteria.get("mode", "all")
        if mode not in ("phrase", "all", "any", "boolean"):
            raise ValueError("criteria.mode must be phrase, all, any or boolean")
        out: dict[str, Any] = {"query": query.strip(), "mode": mode}
        for key in _BOOL_KEYS:
            if key in criteria:
                if not isinstance(criteria[key], bool):
                    raise ValueError(f"criteria.{key} must be a boolean")
                out[key] = criteria[key]
        out.setdefault("match_case", False)
        out.setdefault("whole_words", True)
        out.setdefault("wildcards", False)
        out.setdefault("include_children", True)
        if "scope_ids" in criteria:
            out["scope_ids"] = _clean_scope_ids(project, criteria["scope_ids"])
        if "max_hits" in criteria:
            mh = criteria["max_hits"]
            if (isinstance(mh, bool) or not isinstance(mh, int)
                    or not 1 <= mh <= 50_000):
                raise ValueError("criteria.max_hits must be an integer 1..50000")
            out["max_hits"] = mh
        return out
    if qtype == "coding":
        extra = set(criteria.keys()) - {"criteria", "scope_ids"}
        if extra:
            raise ValueError(
                "unknown coding criteria field(s): "
                + ", ".join(sorted(extra)))
        if "criteria" not in criteria:
            raise ValueError("criteria.criteria is required")
        coding_tree = copy.deepcopy(criteria["criteria"])
        _validate_coding_node(project, coding_tree, depth=0, count=[0])
        out = {"criteria": coding_tree}
        if "scope_ids" in criteria:
            out["scope_ids"] = _clean_scope_ids(project, criteria["scope_ids"])
        return out
    # qql
    extra = set(criteria.keys()) - {"expression", "scope_ids"}
    if extra:
        raise ValueError(
            "unknown qql criteria field(s): " + ", ".join(sorted(extra)))
    expression = criteria.get("expression")
    if not isinstance(expression, str):
        raise ValueError("criteria.expression must be a string")
    parsed = qql_svc.parse_qql(project, expression)
    out = {"expression": expression.strip()}
    if "scope_ids" in criteria:
        out["scope_ids"] = _clean_scope_ids(project, criteria["scope_ids"])
    return out


def _row_to_public(row: Any) -> dict[str, Any]:
    d = dict(row)
    raw_criteria = d.get("criteria")
    try:
        parsed = json.loads(raw_criteria) if isinstance(raw_criteria, str) else {}
    except (TypeError, ValueError):
        parsed = {}
    item_id = d.get("item_id") or d.get("id")
    return {
        "item_id": item_id,
        "name": d.get("name") or "",
        "path": d.get("hierarchical_name") or d.get("name") or "",
        "description": d.get("description") or "",
        "query_type": d.get("query_type"),
        "criteria": parsed,
        "created_at": d.get("created_at"),
        "modified_at": d.get("modified_at"),
        "created_by": d.get("created_by"),
        "modified_by": d.get("modified_by"),
    }


def _select_sql(where: str = "", extra: str = "") -> str:
    return (
        "SELECT i.*, q.item_id AS query_item_id, q.query_type, q.criteria, "
        "q.modified_at AS q_modified_at FROM items i "
        "JOIN queries q ON q.item_id = i.id "
        "WHERE i.type = 'query' " + where + " ORDER BY i.hierarchical_name, i.id"
    ) + extra


def list_queries(project: Project, *, query_type: str | None = None) -> list[dict[str, Any]]:
    if query_type is not None and query_type not in QUERY_TYPES:
        raise ValueError("query_type must be one of: " + ", ".join(QUERY_TYPES))
    if query_type is None:
        rows = project.query(_select_sql())
    else:
        rows = project.query(
            _select_sql("AND q.query_type = ? "), (query_type,))
    out = []
    for row in rows:
        d = dict(row)
        # Keep the query row's modified_at as the public modified timestamp.
        if d.get("q_modified_at"):
            d["modified_at"] = d["q_modified_at"]
        public = _row_to_public(d)
        if not _is_runnable_public(public):
            continue
        out.append(public)
    return out


def _is_runnable_public(query: dict[str, Any]) -> bool:
    qtype = query.get("query_type")
    criteria = query.get("criteria")
    if qtype not in QUERY_TYPES or not isinstance(criteria, dict):
        return False
    if "legacy_options_xml" in criteria:
        return False
    if qtype == "text_search":
        return isinstance(criteria.get("query"), str)
    if qtype == "coding":
        return isinstance(criteria.get("criteria"), dict)
    return isinstance(criteria.get("expression"), str)


def get_query(project: Project, query_id: str) -> dict[str, Any]:
    if not isinstance(query_id, str) or not query_id:
        raise ValueError("query_id must be a non-empty string")
    row = project.query_one(
        "SELECT i.*, q.query_type, q.criteria, q.modified_at AS q_modified_at "
        "FROM items i JOIN queries q ON q.item_id = i.id "
        "WHERE i.id = ? AND i.type = 'query'", (query_id,))
    if row is None:
        raise KeyError(f"saved query not found: {query_id}")
    d = dict(row)
    if d.get("q_modified_at"):
        d["modified_at"] = d["q_modified_at"]
    return _row_to_public(d)


def _snapshot(project: Project, item_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    item_row = project.query_one(
        "SELECT * FROM items WHERE id = ? AND type = 'query'", (item_id,))
    if item_row is None:
        raise KeyError(f"saved query not found: {item_id}")
    qrow = project.query_one(
        "SELECT * FROM queries WHERE item_id = ?", (item_id,))
    if qrow is None:
        raise KeyError(f"saved query not found: {item_id}")
    return dict(item_row), dict(qrow)


def create_query(project: Project, *, name: Any, query_type: Any,
                 criteria: Any, description: Any = "", user_id: Any = None
                 ) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    clean_name = _clean_name(name)
    clean_desc = _clean_description(description)
    actor = _check_user(project, user_id)
    clean_criteria = validate_criteria(project, query_type, criteria)
    qtype = query_type.strip()
    now = utcnow()
    with project.transaction():
        item = items_svc.create(
            project, type=ItemType.QUERY, subtype=qtype, name=clean_name,
            description=clean_desc, created_by=actor, commit=False, log=False,
            item_id=new_id())
        project.execute(
            "INSERT INTO queries(item_id, query_type, criteria, modified_at) "
            "VALUES (?,?,?,?)",
            (item["id"], qtype,
             json.dumps(clean_criteria, ensure_ascii=False, sort_keys=True),
             now))
        project.touch()
        item_row, query_row = _snapshot(project, item["id"])
        audit_svc.record_command(
            project, "saved_query.create", event_type="saved_query.created",
            item_id=item["id"], user_id=actor,
            detail={"query_id": item["id"], "query_type": qtype,
                    "name": clean_name},
            forward={"ops": [
                {"op": "insert_rows", "table": "items", "rows": [item_row]},
                {"op": "insert_rows", "table": "queries", "rows": [query_row]},
            ]},
            inverse={"ops": [
                {"op": "delete_rows", "table": "queries",
                 "where": {"item_id": item["id"]}},
                {"op": "delete_rows", "table": "items",
                 "where": {"id": item["id"]}},
            ]})
    return get_query(project, item["id"])


def update_query(project: Project, query_id: str, *, name: Any = None,
                 description: Any = None, criteria: Any = None,
                 user_id: Any = None) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if all(v is None for v in (name, description, criteria, user_id)):
        raise ValueError("at least one field must be provided")
    actor = _check_user(project, user_id)
    before_item, before_query = _snapshot(project, query_id)
    qtype = before_query["query_type"]
    new_name = before_item["name"] if name is None else _clean_name(name)
    new_desc = (before_item.get("description") or ""
                if description is None else _clean_description(description))
    if criteria is None:
        current_criteria = json.loads(before_query["criteria"] or "{}")
        new_criteria = validate_criteria(project, qtype, current_criteria)
    else:
        new_criteria = validate_criteria(project, qtype, criteria)
    now = utcnow()
    with project.transaction():
        project.execute(
            "UPDATE items SET name = ?, description = ?, "
            "modified_at = ?, modified_by = ? WHERE id = ?",
            (new_name, new_desc, now, actor, query_id))
        try:
            items_svc._refresh_descendant_paths(project, query_id)
        except KeyError:
            pass
        project.execute(
            "UPDATE queries SET criteria = ?, modified_at = ? WHERE item_id = ?",
            (json.dumps(new_criteria, ensure_ascii=False, sort_keys=True),
             now, query_id))
        project.touch()
        after_item, after_query = _snapshot(project, query_id)
        audit_svc.record_command(
            project, "saved_query.update", event_type="saved_query.updated",
            item_id=query_id, user_id=actor,
            detail={"query_id": query_id, "query_type": qtype},
            forward={"ops": [
                {"op": "restore_rows", "table": "items", "key": "id",
                 "rows": [after_item]},
                {"op": "restore_rows", "table": "queries", "key": "item_id",
                 "rows": [after_query]},
            ]},
            inverse={"ops": [
                {"op": "restore_rows", "table": "items", "key": "id",
                 "rows": [before_item]},
                {"op": "restore_rows", "table": "queries", "key": "item_id",
                 "rows": [before_query]},
            ]})
    return get_query(project, query_id)


def delete_query(project: Project, query_id: str, *,
                 user_id: Any = None) -> bool:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    actor = _check_user(project, user_id)
    before_item, before_query = _snapshot(project, query_id)
    qtype = before_query["query_type"]
    with project.transaction():
        # Delegate to the standard item deletion guard/snapshot so child
        # sources with consent links are blocked and undo restores descendants,
        # set members and FTS rows as well as the query definition itself.
        items_svc.delete(project, query_id)
        audit_svc.record_event(
            project, "saved_query.deleted", item_id=query_id, user_id=actor,
            detail={"query_id": query_id, "query_type": qtype})
    return True


def run_query(project: Project, query_id: str) -> dict[str, Any]:
    """Evaluate a saved query against the current project (read-only)."""
    query = get_query(project, query_id)
    qtype = query["query_type"]
    try:
        criteria = validate_criteria(project, qtype, query["criteria"])
    except qql_svc.QQLError as exc:
        raise ConflictError(
            f"Saved query cannot run: {exc}. Edit the query to choose "
            "current codes.") from None
    except ValueError as exc:
        message = str(exc)
        if "code not found" in message or "scope item not found" in message:
            raise ConflictError(
                f"Saved query references a deleted code or item ({message}). "
                "Edit the query to choose a current code.") from None
        raise
    has_scope = "scope_ids" in criteria
    scope_ids = criteria.get("scope_ids") or None
    if has_scope and not scope_ids:
        # An explicitly scoped query whose scope was fully withdrawn must not
        # silently broaden to the whole project.
        if qtype == "text_search":
            result: dict[str, Any] = {"hits": [], "total": 0,
                                      "by_source": {}}
            total = 0
        elif qtype == "coding":
            result = {"sources": [], "total_segments": 0,
                      "source_count": 0}
            total = 0
        else:
            parsed = qql_svc.parse_qql(project, criteria["expression"])
            result = {
                "expression": criteria["expression"],
                "normalized": parsed["normalized"],
                "criteria": parsed["criteria"],
                "codes": parsed["codes"],
                "result": {"sources": [], "total_segments": 0,
                           "source_count": 0},
                "total_segments": 0, "source_count": 0,
            }
            total = 0
        return {"query": query, "query_type": qtype, "result": result,
                "total": total, "run_at": utcnow()}
    if qtype == "text_search":
        result = search_svc.text_search(
            project, criteria["query"], mode=criteria["mode"],
            match_case=criteria["match_case"],
            whole_words=criteria["whole_words"],
            wildcards=criteria["wildcards"], scope_ids=scope_ids,
            include_children=criteria["include_children"],
            max_hits=criteria.get("max_hits", 5000))
        total = result.get("total", len(result.get("hits") or []))
    elif qtype == "coding":
        result = queries_svc.coding_query(
            project, criteria["criteria"], scope_ids=scope_ids)
        total = result.get("total_segments", 0)
    else:
        result = qql_svc.evaluate_qql(
            project, criteria["expression"], scope_ids=scope_ids)
        total = result.get("total_segments", 0)
    return {
        "query": query,
        "query_type": qtype,
        "result": result,
        "total": total,
        "run_at": utcnow(),
    }
