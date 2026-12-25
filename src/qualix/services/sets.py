"""Static sets and simple dynamic sets."""

from __future__ import annotations

import json
from typing import Any

from ..constants import ItemType
from ..db import Project, utcnow
from . import audit as audit_svc
from . import items as items_svc


def _log_set_create(project: Project, item_id: str, kind: str,
                    members: list[dict[str, Any]] | None = None) -> None:
    item_row = dict(project.query_one("SELECT * FROM items WHERE id = ?", (item_id,)))
    set_row = dict(project.query_one("SELECT * FROM sets WHERE item_id = ?", (item_id,)))
    fwd: list[dict[str, Any]] = [
        {"op": "insert_rows", "table": "items", "rows": [item_row]},
        {"op": "insert_rows", "table": "sets", "rows": [set_row]},
    ]
    inv: list[dict[str, Any]] = [
        {"op": "delete_rows", "table": "set_members", "where": {"set_id": item_id}},
        {"op": "delete_rows", "table": "sets", "where": {"item_id": item_id}},
        {"op": "delete_rows", "table": "items", "where": {"id": item_id}},
    ]
    if members:
        fwd.append({"op": "insert_rows", "table": "set_members", "rows": members})
    audit_svc.record_command(
        project, "set.create", event_type="set.created", item_id=item_id,
        detail={"kind": kind, "member_count": len(members or [])},
        forward={"ops": fwd}, inverse={"ops": inv},
    )


def create_static(project: Project, name: str, *,
                  parent_id: str | None = None,
                  members: list[str] | None = None,
                  created_by: str | None = None) -> dict[str, Any]:
    with project.transaction():
        item = items_svc.create(
            project, type=ItemType.SET, subtype="static", name=name,
            parent_id=parent_id, created_by=created_by, commit=False,
        )
        now = utcnow()
        project.execute(
            "INSERT INTO sets(item_id, kind, criteria, modified_at) VALUES (?, 'static', '{}', ?)",
            (item["id"], now),
        )
        for i, mid in enumerate(members or []):
            _add_member_raw(project, item["id"], mid, i, now)
        project.touch()
        member_rows = [dict(r) for r in project.query(
            "SELECT * FROM set_members WHERE set_id = ? ORDER BY ordinal", (item["id"],))]
        _log_set_create(project, item["id"], "static", member_rows)
    return get(project, item["id"])  # type: ignore[return-value]


_DYNAMIC_TYPES = ("code", "source", "all_sources", "all_cases", "all_codes",
                  "attribute", "attr")


def validate_dynamic_criteria(project: Project, criteria: Any) -> dict[str, Any]:
    """Strictly validate dynamic-set criteria."""
    if not isinstance(criteria, dict) or not criteria:
        raise ValueError(
            "dynamic set criteria must be a non-empty object with a type")
    if "attr" in criteria:
        attr = criteria.get("attr")
        if not isinstance(attr, dict) or not attr.get("attribute_id"):
            raise ValueError("dynamic set attr criteria require attribute_id")
        if project.query_one(
                "SELECT 1 FROM attributes WHERE id = ?",
                (attr["attribute_id"],)) is None:
            raise ValueError(
                f"attribute not found: {attr['attribute_id']}")
        return dict(criteria)
    kind = criteria.get("type")
    if not isinstance(kind, str) or kind not in _DYNAMIC_TYPES:
        allowed = ", ".join(t for t in _DYNAMIC_TYPES if t != "attr")
        raise ValueError(
            f"unknown dynamic set criteria type: {kind!r}; expected one of: "
            + allowed)
    out = dict(criteria)
    if kind == "code":
        min_refs = out.get("min_references", 1)
        if isinstance(min_refs, bool) or not isinstance(min_refs, int) \
                or min_refs < 0:
            raise ValueError("min_references must be a non-negative integer")
        if "parent_id" in out and out["parent_id"] is not None:
            pid = out["parent_id"]
            if not isinstance(pid, str) or not pid.strip():
                raise ValueError("parent_id must be a non-empty string")
            row = items_svc.get(project, pid.strip())
            if row is None or row.get("type") != ItemType.CODE:
                raise ValueError(f"code not found: {pid}")
    elif kind == "source":
        if "format" in out and out["format"] is not None \
                and not isinstance(out["format"], str):
            raise ValueError("format must be a string")
        if "coded" in out and not isinstance(out["coded"], bool):
            raise ValueError("coded must be a boolean")
    elif kind in ("attribute", "attr"):
        attr_id = out.get("attribute_id")
        if not isinstance(attr_id, str) or not attr_id.strip():
            raise ValueError(
                "dynamic set attribute criteria require attribute_id")
        if project.query_one(
                "SELECT 1 FROM attributes WHERE id = ?",
                (attr_id.strip(),)) is None:
            raise ValueError(f"attribute not found: {attr_id}")
    return out


def create_dynamic(project: Project, name: str, criteria: dict[str, Any], *,
                   parent_id: str | None = None,
                   created_by: str | None = None) -> dict[str, Any]:
    criteria = validate_dynamic_criteria(project, criteria)
    with project.transaction():
        item = items_svc.create(
            project, type=ItemType.SET, subtype="dynamic", name=name,
            parent_id=parent_id, created_by=created_by, commit=False,
        )
        now = utcnow()
        project.execute(
            "INSERT INTO sets(item_id, kind, criteria, modified_at) VALUES (?, 'dynamic', ?, ?)",
            (item["id"], json.dumps(criteria or {}), now),
        )
        project.touch()
        _log_set_create(project, item["id"], "dynamic", [])
    return get(project, item["id"])  # type: ignore[return-value]


def _add_member_raw(project: Project, set_id: str, item_id: str, ordinal: int,
                    now: str) -> None:
    items_svc.require(project, item_id)
    project.execute(
        """INSERT OR IGNORE INTO set_members(set_id, item_id, ordinal, added_at)
           VALUES (?,?,?,?)""",
        (set_id, item_id, ordinal, now),
    )


def get(project: Project, set_id: str) -> dict[str, Any] | None:
    row = project.query_one(
        """SELECT s.*, i.name, i.hierarchical_name FROM sets s
           JOIN items i ON i.id = s.item_id WHERE s.item_id = ?""",
        (set_id,),
    )
    if row is None:
        return None
    d = dict(row)
    try:
        d["criteria"] = json.loads(d.get("criteria") or "{}")
    except json.JSONDecodeError:
        d["criteria"] = {}
    return d


def add_member(project: Project, set_id: str, item_id: str) -> bool:
    """Add *item_id* to a static set; returns False for duplicates (no-op)."""
    s = get(project, set_id)
    if s is None:
        raise KeyError(f"set not found: {set_id}")
    if s["kind"] != "static":
        raise ValueError("members can only be added to a static set")
    items_svc.require(project, item_id)
    existing = project.query_one(
        "SELECT 1 FROM set_members WHERE set_id = ? AND item_id = ?",
        (set_id, item_id))
    if existing is not None:
        return False
    row = project.query_one(
        "SELECT COALESCE(MAX(ordinal), -1) + 1 AS n FROM set_members WHERE set_id = ?",
        (set_id,),
    )
    _add_member_raw(project, set_id, item_id, int(row["n"]), utcnow())
    project.touch()
    member_row = dict(project.query_one(
        "SELECT * FROM set_members WHERE set_id = ? AND item_id = ?",
        (set_id, item_id)))
    audit_svc.record_command(
        project, "set.member.add", event_type="set.member_added",
        item_id=set_id, detail={"set_id": set_id, "item_id": item_id},
        forward={"op": "insert_rows", "table": "set_members", "rows": [member_row]},
        inverse={"op": "delete_rows", "table": "set_members",
                 "where": {"set_id": set_id, "item_id": item_id}},
    )
    project.commit()
    return True


def remove_member(project: Project, set_id: str, item_id: str) -> bool:
    s = get(project, set_id)
    if s is None:
        raise KeyError(f"set not found: {set_id}")
    if s["kind"] != "static":
        raise ValueError("members can only be removed from a static set")
    before = [dict(r) for r in project.query(
        "SELECT * FROM set_members WHERE set_id = ? AND item_id = ?",
        (set_id, item_id))]
    project.execute(
        "DELETE FROM set_members WHERE set_id = ? AND item_id = ?",
        (set_id, item_id),
    )
    project.touch()
    if before:
        audit_svc.record_command(
            project, "set.member.remove", event_type="set.member_removed",
            item_id=set_id, detail={"set_id": set_id, "item_id": item_id},
            forward={"op": "delete_rows", "table": "set_members",
                     "where": {"set_id": set_id, "item_id": item_id}},
            inverse={"op": "insert_rows", "table": "set_members", "rows": before},
        )
    project.commit()
    return bool(before)


def update_set(project: Project, set_id: str, *, name: Any = None,
               criteria: Any = None) -> dict[str, Any]:
    """Rename a set and/or update dynamic criteria (journaled)."""
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if name is None and criteria is None:
        raise ValueError("at least one of name or criteria must be provided")
    before_set = [dict(r) for r in project.query(
        "SELECT * FROM sets WHERE item_id = ?", (set_id,))]
    if not before_set:
        raise KeyError(f"set not found: {set_id}")
    before_item = [dict(r) for r in project.query(
        "SELECT * FROM items WHERE id = ?", (set_id,))]
    s = get(project, set_id)
    assert s is not None
    new_name = s["name"]
    if name is not None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name must be a non-empty string")
        if "/" in name or "\\" in name:
            raise ValueError("name must not contain '/' or '\\'")
        new_name = name.strip()
    new_criteria = s["criteria"]
    if criteria is not None:
        if s["kind"] != "dynamic":
            raise ValueError("criteria can only be updated on a dynamic set")
        new_criteria = validate_dynamic_criteria(project, criteria)
    now = utcnow()
    with project.transaction():
        project.execute(
            "UPDATE items SET name = ?, modified_at = ? WHERE id = ?",
            (new_name, now, set_id))
        project.execute(
            "UPDATE sets SET criteria = ?, modified_at = ? WHERE item_id = ?",
            (json.dumps(new_criteria, ensure_ascii=False), now, set_id))
        project.touch()
        after_set = [dict(r) for r in project.query(
            "SELECT * FROM sets WHERE item_id = ?", (set_id,))]
        after_item = [dict(r) for r in project.query(
            "SELECT * FROM items WHERE id = ?", (set_id,))]
        audit_svc.record_command(
            project, "set.update", event_type="set.updated", item_id=set_id,
            detail={"set_id": set_id},
            forward={"ops": [
                {"op": "restore_rows", "table": "items", "key": "id",
                 "rows": after_item},
                {"op": "restore_rows", "table": "sets", "key": "item_id",
                 "rows": after_set},
            ]},
            inverse={"ops": [
                {"op": "restore_rows", "table": "items", "key": "id",
                 "rows": before_item},
                {"op": "restore_rows", "table": "sets", "key": "item_id",
                 "rows": before_set},
            ]})
    return get(project, set_id)  # type: ignore[return-value]


def delete_set(project: Project, set_id: str) -> bool:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    s = get(project, set_id)
    if s is None:
        raise KeyError(f"set not found: {set_id}")
    items_svc.delete(project, set_id)
    return True


_SUPPORTED_DYNAMIC_TYPES = {"code", "source", "all_sources", "all_cases",
                            "all_codes", "attribute", "attr"}


def dynamic_support(criteria: Any) -> tuple[bool, str | None]:
    """Whether a dynamic set definition can be evaluated safely.

    Imported legacy sets keep opaque native criteria; they must never look
    like a legitimately empty set.
    """
    if not isinstance(criteria, dict) or not criteria:
        return False, "criteria_missing"
    if "legacy_criteria_xml" in criteria:
        return False, "legacy_criteria_unsupported"
    if "attr" in criteria:
        attr = criteria.get("attr")
        if isinstance(attr, dict) and attr.get("attribute_id"):
            return True, None
        return False, "unsupported_criteria"
    kind = criteria.get("type")
    if kind in ("attribute", "attr"):
        if isinstance(criteria.get("attribute_id"), str) \
                and criteria.get("attribute_id").strip():
            return True, None
        return False, "unsupported_criteria"
    if kind in _SUPPORTED_DYNAMIC_TYPES:
        return True, None
    return False, "unsupported_criteria"


def _require_executable_dynamic(criteria: Any) -> None:
    executable, reason = dynamic_support(criteria)
    if not executable:
        raise ValueError(
            "dynamic set is not executable: " + (reason or "unsupported_criteria"))


def member_ids(project: Project, set_id: str) -> list[str]:
    """Efficient id-only member list (static or evaluated dynamic)."""
    s = get(project, set_id)
    if s is None:
        return []
    if s["kind"] == "dynamic":
        _require_executable_dynamic(s["criteria"])
        return [m["item_id"] for m in _eval_dynamic(project, s["criteria"])
                if m.get("item_id")]
    return [r["item_id"] for r in project.query(
        "SELECT item_id FROM set_members WHERE set_id = ? ORDER BY ordinal",
        (set_id,))]


def public_set(project: Project, row: dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    try:
        d["criteria"] = json.loads(d.get("criteria") or "{}") \
            if isinstance(d.get("criteria"), str) else (d.get("criteria") or {})
    except (TypeError, ValueError):
        d["criteria"] = {}
    sid = d.get("item_id")
    if d.get("kind") == "dynamic":
        executable, reason = dynamic_support(d["criteria"])
        d["executable"] = executable
        d["execution_reason"] = None if executable else reason
        if not executable:
            d["count"] = None
        else:
            try:
                d["count"] = len(members(project, sid)) if sid else 0
            except (KeyError, ValueError):
                d["executable"] = False
                d["execution_reason"] = "evaluation_failed"
                d["count"] = None
    else:
        d["executable"] = True
        d["execution_reason"] = None
        try:
            d["count"] = len(members(project, sid)) if sid else 0
        except KeyError:
            d["count"] = 0
    d["system"] = False
    return d


def list_sets(project: Project, *, include_system: bool = False
              ) -> list[dict[str, Any]]:
    rows = [dict(r) for r in project.query(
        "SELECT s.item_id, s.kind, s.criteria, s.modified_at, i.name, "
        "i.hierarchical_name FROM sets s JOIN items i ON i.id = s.item_id "
        "ORDER BY i.hierarchical_name, s.item_id")]
    out = [public_set(project, r) for r in rows]
    if include_system:
        all_sources = [r["item_id"] for r in project.query(
            "SELECT s.item_id FROM sources s JOIN items i ON i.id = s.item_id "
            "WHERE i.type = 'source' ORDER BY s.item_id")]
        all_cases = [r["id"] for r in project.query(
            "SELECT id FROM items WHERE type = 'case' ORDER BY id")]
        all_codes = [r["id"] for r in project.query(
            "SELECT id FROM items WHERE type = 'code' ORDER BY id")]
        out.extend([
            {"item_id": "system:all_sources", "name": "All Sources",
             "hierarchical_name": "System\All Sources", "kind": "system",
             "criteria": {}, "count": len(all_sources), "system": True,
             "member_ids": all_sources},
            {"item_id": "system:all_cases", "name": "All Cases",
             "hierarchical_name": "System\All Cases", "kind": "system",
             "criteria": {}, "count": len(all_cases), "system": True,
             "member_ids": all_cases},
            {"item_id": "system:all_codes", "name": "All Codes",
             "hierarchical_name": "System\All Codes", "kind": "system",
             "criteria": {}, "count": len(all_codes), "system": True,
             "member_ids": all_codes},
        ])
    return out


def members(project: Project, set_id: str) -> list[dict[str, Any]]:
    s = get(project, set_id)
    if s is None:
        raise KeyError(f"set not found: {set_id}")
    if s["kind"] == "dynamic":
        _require_executable_dynamic(s["criteria"])
        return _eval_dynamic(project, s["criteria"])
    rows = project.query(
        """SELECT sm.item_id, sm.ordinal, i.name, i.type, i.subtype, i.hierarchical_name
           FROM set_members sm JOIN items i ON i.id = sm.item_id
           WHERE sm.set_id = ? ORDER BY sm.ordinal, i.name""",
        (set_id,),
    )
    return [dict(r) for r in rows]


def _eval_dynamic(project: Project, criteria: dict[str, Any]) -> list[dict[str, Any]]:
    """Very small dynamic-set evaluator.

    Supported criteria:
      {"type": "code", "min_references": N, "parent_id": optional}
      {"type": "source", "format": optional, "coded": bool}
      {"attr": {"attribute_id": ..., "value": ...}}
    """
    _require_executable_dynamic(criteria)
    kind = criteria.get("type")
    if kind == "code":
        min_refs = int(criteria.get("min_references", 1))
        rows = project.query(
            """SELECT c.id AS item_id, c.name, c.type, c.subtype, c.hierarchical_name,
                      COUNT(r.id) AS refs
               FROM items c LEFT JOIN coding_references r ON r.code_id = c.id
               WHERE c.type = 'code' GROUP BY c.id HAVING COUNT(r.id) >= ?
               ORDER BY c.hierarchical_name""", (min_refs,),
        )
        out = [dict(r) for r in rows]
        parent_id = criteria.get("parent_id")
        if parent_id:
            allowed = set(items_svc.subtree_ids(project, parent_id))
            out = [r for r in out if r["item_id"] in allowed]
        return out
    if kind == "all_sources":
        rows = project.query(
            """SELECT s.item_id, i.name, i.type, i.subtype,
                      i.hierarchical_name, s.word_count
               FROM sources s JOIN items i ON i.id = s.item_id
               WHERE i.type = 'source' ORDER BY i.hierarchical_name""")
        return [dict(r) for r in rows]
    if kind == "all_cases":
        rows = project.query(
            """SELECT c.id AS item_id, c.name, c.type, c.subtype,
                      c.hierarchical_name
               FROM items c WHERE c.type = 'case'
               ORDER BY c.hierarchical_name""")
        return [dict(r) for r in rows]
    if kind == "all_codes":
        rows = project.query(
            """SELECT c.id AS item_id, c.name, c.type, c.subtype,
                      c.hierarchical_name
               FROM items c WHERE c.type = 'code'
               ORDER BY c.hierarchical_name""")
        return [dict(r) for r in rows]
    if kind in ("attribute", "attr") and "attribute_id" in criteria:
        rows = project.query(
            """SELECT v.item_id, i.name, i.type, i.subtype,
                      i.hierarchical_name
               FROM attribute_values v JOIN items i ON i.id = v.item_id
               WHERE v.attribute_id = ? AND v.value_text = ?
               ORDER BY i.hierarchical_name""",
            (criteria.get("attribute_id"), criteria.get("value")))
        return [dict(r) for r in rows]
    if kind == "source":
        fmt = criteria.get("format")
        sql = """SELECT s.item_id, i.name, i.type, i.subtype, i.hierarchical_name,
                        s.word_count
                 FROM sources s JOIN items i ON i.id = s.item_id"""
        params: list[Any] = []
        if fmt:
            sql += " WHERE s.format = ?"
            params.append(fmt)
        sql += " ORDER BY i.hierarchical_name"
        rows = project.query(sql, params)
        out = [dict(r) for r in rows]
        if criteria.get("coded"):
            coded = {r["source_id"] for r in project.query(
                "SELECT DISTINCT source_id FROM coding_references")}
            out = [r for r in out if r["item_id"] in coded]
        return out
    if "attr" in criteria:
        a = criteria["attr"]
        rows = project.query(
            """SELECT v.item_id, i.name, i.type, i.subtype, i.hierarchical_name
               FROM attribute_values v JOIN items i ON i.id = v.item_id
               WHERE v.attribute_id = ? AND v.value_text = ?
               ORDER BY i.hierarchical_name""",
            (a.get("attribute_id"), a.get("value")),
        )
        return [dict(r) for r in rows]
    raise ValueError("unsupported dynamic set criteria")
