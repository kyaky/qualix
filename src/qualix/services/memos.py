"""Memos: free-text notes that live in the tree and can be linked to items."""

from __future__ import annotations

import json

from typing import Any

from ..constants import ItemType, SourceFormat
from ..db import Project, utcnow
from ..text import word_count
from . import audit as audit_svc
from . import items as items_svc
from . import sources as sources_svc


def create(project: Project, name: str, text: str = "", *,
           parent_id: str | None = None,
           created_by: str | None = None,
           metadata: dict[str, Any] | None = None,
           item_id: str | None = None) -> dict[str, Any]:
    """Create a memo.  The text is stored in ``sources`` so it shares the
    text/coding/annotation plumbing, but the item type is ``memo``."""
    with project.transaction():
        item = items_svc.create(
            project, type=ItemType.MEMO, subtype=SourceFormat.TEXT, name=name,
            parent_id=parent_id, created_by=created_by, commit=False,
            item_id=item_id,
        )
        now = utcnow()
        meta_json = json.dumps(metadata or {}, ensure_ascii=False, sort_keys=True)
        project.execute(
            """INSERT INTO sources(item_id, format, plain_text, content, metadata,
                   word_count, char_count, modified_at)
               VALUES (?, 'text', ?, NULL, ?, ?, ?, ?)""",
            (item["id"], text or "", meta_json, word_count(text or ""),
             len(text or ""), now),
        )
        project.execute(
            "INSERT INTO source_fts(item_id, text) VALUES (?, ?)", (item["id"], text or ""))
        project.touch()
        item_row = dict(project.query_one("SELECT * FROM items WHERE id = ?", (item["id"],)))
        source_row = dict(project.query_one(
            "SELECT * FROM sources WHERE item_id = ?", (item["id"],)))
        audit_svc.record_command(
            project, "memo.create", event_type="memo.created",
            item_id=item["id"], user_id=created_by,
            detail={"name": name, "chars": len(text or "")},
            forward={"ops": [
                {"op": "insert_rows", "table": "items", "rows": [item_row]},
                {"op": "insert_rows", "table": "sources", "rows": [source_row]},
                {"op": "insert_rows", "table": "source_fts",
                 "rows": [{"item_id": item["id"], "text": text or ""}]},
            ]},
            inverse={"ops": [
                {"op": "delete_rows", "table": "source_fts",
                 "where": {"item_id": item["id"]}},
                {"op": "delete_rows", "table": "items", "where": {"id": item["id"]}},
            ]},
        )
    return sources_svc.get(project, item["id"])  # type: ignore[return-value]


def list_memos(project: Project) -> list[dict[str, Any]]:
    rows = project.query(
        """SELECT i.id, i.name, i.hierarchical_name, s.char_count, i.modified_at
           FROM items i LEFT JOIN sources s ON s.item_id = i.id
           WHERE i.type = 'memo' ORDER BY i.hierarchical_name"""
    )
    return [dict(r) for r in rows]
