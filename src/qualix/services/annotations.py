"""Free-text annotations attached to an item (optionally to a character span)."""

from __future__ import annotations

from typing import Any

from ..db import Project, new_id, utcnow
from . import audit as audit_svc
from . import items as items_svc


def _row(project: Project, annotation_id: str) -> dict[str, Any]:
    row = project.query_one(
        "SELECT * FROM annotations WHERE id = ?", (annotation_id,))
    if row is None:
        raise KeyError(f"annotation not found: {annotation_id}")
    return dict(row)


def _validate_span(project: Project, item_id: str, region_id: str | None,
                   start_x: int, length_x: int) -> tuple[int, int]:
    items_svc.require(project, item_id)
    start_x = int(start_x)
    length_x = int(length_x)
    if start_x < 0 or length_x < 0:
        raise ValueError("annotation offsets must be non-negative")
    if region_id:
        row = project.query_one(
            "SELECT source_id, text FROM regions WHERE id = ?", (region_id,))
        if row is None or row["source_id"] != item_id:
            raise ValueError("region does not belong to this item")
        limit = len(row["text"] or "")
        if start_x + length_x > limit:
            raise ValueError("annotation span exceeds region text bounds")
    else:
        row = project.query_one(
            "SELECT plain_text FROM sources WHERE item_id = ?", (item_id,))
        if row is not None and start_x + length_x > len(row["plain_text"] or ""):
            raise ValueError("annotation span exceeds source text bounds")
    return start_x, length_x


def create(
    project: Project,
    item_id: str,
    text: str,
    *,
    region_id: str | None = None,
    start_x: int = 0,
    length_x: int = 0,
    created_by: str | None = None,
) -> dict[str, Any]:
    start_x, length_x = _validate_span(project, item_id, region_id, start_x, length_x)
    if not text or not text.strip():
        raise ValueError("annotation text must not be empty")
    aid = new_id()
    now = utcnow()
    with project.transaction():
        project.execute(
            """INSERT INTO annotations(id, item_id, region_id, text, start_x, length_x,
                   created_at, modified_at, created_by, modified_by)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (aid, item_id, region_id, text, int(start_x), int(length_x),
             now, now, created_by, created_by),
        )
        project.touch()
        row = _row(project, aid)
        audit_svc.record_command(
            project, "annotation.create", event_type="annotation.created",
            item_id=item_id,
            detail={"annotation_id": aid, "item_id": item_id,
                    "start_x": row["start_x"], "length_x": row["length_x"],
                    "chars": len(text)},
            forward={"op": "insert_rows", "table": "annotations", "rows": [row]},
            inverse={"op": "delete_rows", "table": "annotations",
                     "where": {"id": aid}},
        )
    return _row(project, aid)


def update(project: Project, annotation_id: str, *,
           text: str | None = None,
           start_x: int | None = None,
           length_x: int | None = None) -> dict[str, Any]:
    before = _row(project, annotation_id)
    if text is not None and not text.strip():
        raise ValueError("annotation text must not be empty")
    new_start, new_length = _validate_span(
        project, before["item_id"], before.get("region_id"),
        before["start_x"] if start_x is None else start_x,
        before["length_x"] if length_x is None else length_x,
    )
    now = utcnow()
    with project.transaction():
        project.execute(
            """UPDATE annotations SET text = ?, start_x = ?, length_x = ?,
                      modified_at = ? WHERE id = ?""",
            (before["text"] if text is None else text,
             new_start, new_length, now, annotation_id),
        )
        project.touch()
        after = _row(project, annotation_id)
        audit_svc.record_command(
            project, "annotation.update", event_type="annotation.updated",
            item_id=after["item_id"],
            detail={"annotation_id": annotation_id},
            forward={"op": "restore_rows", "table": "annotations", "rows": [after]},
            inverse={"op": "restore_rows", "table": "annotations", "rows": [before]},
        )
    return _row(project, annotation_id)


def delete(project: Project, annotation_id: str) -> bool:
    row = project.query_one(
        "SELECT * FROM annotations WHERE id = ?", (annotation_id,))
    if row is None:
        return False
    raw = dict(row)
    with project.transaction():
        project.execute("DELETE FROM annotations WHERE id = ?", (annotation_id,))
        project.touch()
        audit_svc.record_command(
            project, "annotation.delete", event_type="annotation.deleted",
            item_id=raw["item_id"],
            detail={"annotation_id": annotation_id, "item_id": raw["item_id"]},
            forward={"op": "delete_rows", "table": "annotations",
                     "where": {"id": annotation_id}},
            inverse={"op": "insert_rows", "table": "annotations", "rows": [raw]},
        )
    return True


def list_for_item(project: Project, item_id: str) -> list[dict[str, Any]]:
    return [
        dict(r) for r in project.query(
            "SELECT * FROM annotations WHERE item_id = ? ORDER BY start_x, created_at",
            (item_id,))
    ]
