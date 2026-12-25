"""Relationships, relationship types, see-also links and memos."""

from __future__ import annotations

import json
from typing import Any

from ..constants import ItemType
from ..db import Project, new_id, utcnow
from . import audit as audit_svc
from . import items as items_svc


def _log_link(project: Project, link_id: str, event_type: str,
              command_type: str, detail: dict[str, Any]) -> None:
    row = dict(project.query_one("SELECT * FROM links WHERE id = ?", (link_id,)))
    audit_svc.record_command(
        project, command_type, event_type=event_type, item_id=row["from_item_id"],
        detail=detail,
        forward={"op": "insert_rows", "table": "links", "rows": [row]},
        inverse={"op": "delete_rows", "table": "links", "where": {"id": link_id}},
    )


def create_relationship_type(project: Project, name: str, *,
                             description: str = "",
                             parent_id: str | None = None) -> dict[str, Any]:
    return items_svc.create(
        project, type=ItemType.RELATIONSHIP_TYPE, name=name,
        description=description, parent_id=parent_id,
    )


def create_relationship(
    project: Project,
    from_item_id: str,
    to_item_id: str,
    *,
    type_item_id: str | None = None,
    name: str = "",
    description: str = "",
    created_by: str | None = None,
) -> dict[str, Any]:
    """Create a directed relationship (optionally typed) between two items."""
    items_svc.require(project, from_item_id)
    items_svc.require(project, to_item_id)
    if type_item_id:
        tid = items_svc.require(project, type_item_id)
        if tid["type"] != ItemType.RELATIONSHIP_TYPE:
            raise ValueError("type_item_id must be a relationship type item")
    lid = new_id()
    now = utcnow()
    project.execute(
        """INSERT INTO links(id, kind, from_item_id, to_item_id, type_item_id,
               name, description, created_at, modified_at, created_by, modified_by)
           VALUES (?, 'relationship', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (lid, from_item_id, to_item_id, type_item_id, name, description,
         now, now, created_by, created_by),
    )
    project.touch()
    _log_link(project, lid, "link.created", "link.create",
              {"link_id": lid, "kind": "relationship",
               "from_item_id": from_item_id, "to_item_id": to_item_id})
    project.commit()
    return get_link(project, lid)  # type: ignore[return-value]


def create_see_also(
    project: Project,
    from_item_id: str,
    to_item_id: str,
    *,
    from_start_x: int = 0, from_length_x: int = 0,
    to_start_x: int = 0, to_length_x: int = 0,
    name: str = "", description: str = "",
    created_by: str | None = None,
) -> dict[str, Any]:
    items_svc.require(project, from_item_id)
    items_svc.require(project, to_item_id)
    lid = new_id()
    now = utcnow()
    project.execute(
        """INSERT INTO links(id, kind, from_item_id, to_item_id,
               from_start_x, from_length_x, to_start_x, to_length_x,
               name, description, created_at, modified_at, created_by, modified_by)
           VALUES (?, 'see_also', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (lid, from_item_id, to_item_id, from_start_x, from_length_x,
         to_start_x, to_length_x, name, description, now, now, created_by, created_by),
    )
    project.touch()
    _log_link(project, lid, "link.created", "link.create",
              {"link_id": lid, "kind": "see_also",
               "from_item_id": from_item_id, "to_item_id": to_item_id})
    project.commit()
    return get_link(project, lid)  # type: ignore[return-value]


def link_memo(project: Project, memo_id: str, item_id: str,
              created_by: str | None = None) -> dict[str, Any]:
    """Link a memo (type 'memo' item) to another item."""
    memo = items_svc.require(project, memo_id)
    if memo["type"] != ItemType.MEMO:
        raise ValueError("memo_id must be a memo item")
    items_svc.require(project, item_id)
    lid = new_id()
    now = utcnow()
    project.execute(
        """INSERT INTO links(id, kind, from_item_id, to_item_id,
               created_at, modified_at, created_by, modified_by)
           VALUES (?, 'memo_link', ?, ?, ?, ?, ?, ?)""",
        (lid, item_id, memo_id, now, now, created_by, created_by),
    )
    project.touch()
    _log_link(project, lid, "link.created", "link.create",
              {"link_id": lid, "kind": "memo_link",
               "from_item_id": item_id, "to_item_id": memo_id})
    project.commit()
    return get_link(project, lid)  # type: ignore[return-value]


def get_link(project: Project, link_id: str) -> dict[str, Any] | None:
    row = project.query_one(
        """SELECT l.*, f.name AS from_name, f.hierarchical_name AS from_path,
                  t.name AS to_name, t.hierarchical_name AS to_path
           FROM links l
           JOIN items f ON f.id = l.from_item_id
           JOIN items t ON t.id = l.to_item_id
           WHERE l.id = ?""", (link_id,),
    )
    return None if row is None else dict(row)


def links_of(project: Project, item_id: str, kind: str | None = None) -> list[dict[str, Any]]:
    sql = """SELECT l.*, f.name AS from_name, t.name AS to_name
             FROM links l JOIN items f ON f.id = l.from_item_id
             JOIN items t ON t.id = l.to_item_id
             WHERE (l.from_item_id = ? OR l.to_item_id = ?)"""
    params: list[Any] = [item_id, item_id]
    if kind:
        sql += " AND l.kind = ?"
        params.append(kind)
    return [dict(r) for r in project.query(sql, params)]


def delete_link(project: Project, link_id: str) -> bool:
    row = project.query_one("SELECT * FROM links WHERE id = ?", (link_id,))
    if row is None:
        return False
    raw = dict(row)
    project.execute("DELETE FROM links WHERE id = ?", (link_id,))
    project.touch()
    audit_svc.record_command(
        project, "link.delete", event_type="link.deleted",
        item_id=raw["from_item_id"],
        detail={"link_id": link_id, "kind": raw["kind"]},
        forward={"op": "delete_rows", "table": "links", "where": {"id": link_id}},
        inverse={"op": "insert_rows", "table": "links", "rows": [raw]},
    )
    project.commit()
    return True


def list_relationships(project: Project) -> list[dict[str, Any]]:
    rows = project.query(
        """SELECT l.*, f.name AS from_name, f.hierarchical_name AS from_path,
                  t.name AS to_name, t.hierarchical_name AS to_path,
                  rt.name AS type_name
           FROM links l
           JOIN items f ON f.id = l.from_item_id
           JOIN items t ON t.id = l.to_item_id
           LEFT JOIN items rt ON rt.id = l.type_item_id
           WHERE l.kind = 'relationship'
           ORDER BY f.hierarchical_name, t.hierarchical_name"""
    )
    return [dict(r) for r in rows]
