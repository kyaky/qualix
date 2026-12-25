"""Framework matrix: rows x columns with a summary in every cell."""

from __future__ import annotations

import json
import unicodedata
from typing import Any

from ..constants import ItemType
from ..db import ConflictError, Project, utcnow
from . import audit as audit_svc
from . import cases as cases_svc
from . import items as items_svc
from . import sources as sources_svc


def create(
    project: Project,
    name: str,
    *,
    row_ids: list[str] | None = None,
    column_ids: list[str] | None = None,
    parent_id: str | None = None,
    created_by: str | None = None,
) -> dict[str, Any]:
    for cid in list(column_ids or []):
        col = items_svc.require(project, cid)
        if col["type"] != ItemType.CODE:
            raise ValueError("framework matrix columns must be codes")
    with project.transaction():
        item = items_svc.create(
            project, type=ItemType.FRAMEWORK_MATRIX, name=name, parent_id=parent_id,
            created_by=created_by, commit=False,
        )
        config = {"rows": list(row_ids or []), "columns": list(column_ids or [])}
        now = utcnow()
        project.execute(
            "INSERT INTO framework_matrices(item_id, config, config_revision, "
            "modified_at) VALUES (?,?,0,?)",
            (item["id"], json.dumps(config), now),
        )
        project.touch()
        item_row = dict(project.query_one("SELECT * FROM items WHERE id = ?", (item["id"],)))
        fw_row = dict(project.query_one(
            "SELECT * FROM framework_matrices WHERE item_id = ?", (item["id"],)))
        audit_svc.record_command(
            project, "framework.create", event_type="framework.created",
            item_id=item["id"],
            detail={"name": name, "rows": len(config["rows"]),
                    "columns": len(config["columns"])},
            forward={"ops": [
                {"op": "insert_rows", "table": "items", "rows": [item_row]},
                {"op": "insert_rows", "table": "framework_matrices", "rows": [fw_row]},
            ]},
            inverse={"ops": [
                {"op": "delete_rows", "table": "framework_matrices",
                 "where": {"item_id": item["id"]}},
                {"op": "delete_rows", "table": "items", "where": {"id": item["id"]}},
            ]},
        )
    return get(project, item["id"])  # type: ignore[return-value]


def get(project: Project, matrix_id: str) -> dict[str, Any] | None:
    row = project.query_one(
        """SELECT f.*, i.name, i.hierarchical_name, i.description
           FROM framework_matrices f JOIN items i ON i.id = f.item_id
           WHERE f.item_id = ?""", (matrix_id,),
    )
    if row is None:
        return None
    d = dict(row)
    d["config"] = json.loads(d.get("config") or "{}")
    return d


def _update_config(project: Project, matrix_id: str, config: dict[str, Any], *,
                   detail: dict[str, Any] | None = None) -> None:
    before = dict(project.query_one(
        "SELECT * FROM framework_matrices WHERE item_id = ?", (matrix_id,)))
    new_revision = int(before.get("config_revision") or 0) + 1
    config = dict(config)
    config["schema"] = 2
    config["config_revision"] = new_revision
    project.execute(
        "UPDATE framework_matrices SET config = ?, config_revision = ?, "
        "modified_at = ? WHERE item_id = ?",
        (json.dumps(config, ensure_ascii=False), new_revision,
         utcnow(), matrix_id),
    )
    project.touch()
    after = dict(project.query_one(
        "SELECT * FROM framework_matrices WHERE item_id = ?", (matrix_id,)))
    audit_svc.record_command(
        project, "framework.update", event_type="framework.updated",
        item_id=matrix_id, detail=detail or {},
        forward={"op": "restore_rows", "table": "framework_matrices",
                 "key": "item_id", "rows": [after]},
        inverse={"op": "restore_rows", "table": "framework_matrices",
                 "key": "item_id", "rows": [before]},
    )
    project.commit()


def add_row(project: Project, matrix_id: str, item_id: str) -> dict[str, Any]:
    m = get(project, matrix_id)
    if m is None:
        raise KeyError(f"framework matrix not found: {matrix_id}")
    items_svc.require(project, item_id)
    cfg = m["config"]
    rows = cfg.setdefault("rows", [])
    if item_id not in rows:
        rows.append(item_id)
        _update_config(project, matrix_id, cfg,
                       detail={"action": "add_row", "item_id": item_id})
    return get(project, matrix_id)  # type: ignore[return-value]


def add_column(project: Project, matrix_id: str, code_id: str) -> dict[str, Any]:
    m = get(project, matrix_id)
    if m is None:
        raise KeyError(f"framework matrix not found: {matrix_id}")
    code = items_svc.require(project, code_id)
    if code["type"] != ItemType.CODE:
        raise ValueError("framework matrix columns must be codes")
    cfg = m["config"]
    cols = cfg.setdefault("columns", [])
    if code_id not in cols:
        cols.append(code_id)
        _update_config(project, matrix_id, cfg,
                       detail={"action": "add_column", "item_id": code_id})
    return get(project, matrix_id)  # type: ignore[return-value]


FRAMEWORK_SUMMARY_MAX_CHARS = 8000
FRAMEWORK_SUMMARY_FORMATS = ("plain", "markdown")


def _next_summary_revision(project: Project, row_item_id: str,
                           col_item_id: str, current: int) -> int:
    """Monotonic revision that does not go backwards when undo restores a row.

    Scanning the append-only event log (and surviving journal snapshots) keeps
    optimistic concurrency tokens unique even after save -> undo -> new save.
    """
    highest = int(current or 0)

    def consider(row: Any) -> None:
        nonlocal highest
        if not isinstance(row, dict):
            return
        if (row.get("row_item_id") == row_item_id
                and row.get("col_item_id") == col_item_id):
            rev = row.get("revision")
            if isinstance(rev, int) and not isinstance(rev, bool) \
                    and rev > highest:
                highest = rev

    for ev in project.query(
            "SELECT detail FROM event_log "
            "WHERE event_type = 'framework.cell_updated'"):
        try:
            detail = json.loads(ev["detail"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(detail, dict) \
                and detail.get("row_item_id") == row_item_id \
                and detail.get("col_item_id") == col_item_id:
            rev = detail.get("revision")
            if isinstance(rev, int) and not isinstance(rev, bool) \
                    and rev > highest:
                highest = rev

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("table") == "framework_summaries":
                for row in node.get("rows") or []:
                    consider(row)
                consider(node.get("values"))
                where = node.get("where")
                if isinstance(where, dict) and where.get("row_item_id") == row_item_id \
                        and where.get("col_item_id") == col_item_id:
                    consider(node.get("values"))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for jr in project.query("SELECT forward, inverse FROM command_journal"):
        for raw in (jr["forward"], jr["inverse"]):
            try:
                walk(json.loads(raw or "{}"))
            except (TypeError, ValueError):
                continue
    return highest + 1


def set_summary(project: Project, matrix_id: str, row_item_id: str,
                col_item_id: str, summary: str, *,
                summary_format: str = "plain",
                user_id: str | None = None,
                expected_privacy_revision: Any = None,
                draft_started_at: Any = None,
                expected_revision: int | None = None) -> None:
    """Upsert a cell-level summary with membership/privacy/revision guards."""
    from . import privacy_guard as privacy_guard_svc

    m = get(project, matrix_id)
    if m is None:
        raise KeyError(f"framework matrix not found: {matrix_id}")
    if not isinstance(summary, str):
        raise ValueError("summary must be a string")
    if "\x00" in summary:
        raise ValueError("summary must not contain NUL characters")
    summary = unicodedata.normalize("NFC", summary)
    if len(summary) > FRAMEWORK_SUMMARY_MAX_CHARS:
        raise ValueError(
            f"summary must be <= {FRAMEWORK_SUMMARY_MAX_CHARS} characters")
    if summary_format not in FRAMEWORK_SUMMARY_FORMATS:
        raise ValueError(
            "summary_format must be one of: "
            + ", ".join(FRAMEWORK_SUMMARY_FORMATS))
    cfg = m["config"]
    if row_item_id not in (cfg.get("rows") or []):
        raise ValueError(
            f"row item {row_item_id} is not part of framework matrix {matrix_id}")
    if col_item_id not in (cfg.get("columns") or []):
        raise ValueError(
            f"column item {col_item_id} is not part of framework matrix {matrix_id}")
    if expected_revision is not None:
        if isinstance(expected_revision, bool) \
                or not isinstance(expected_revision, int) \
                or expected_revision < 0:
            raise ValueError("expected_revision must be a non-negative integer")
    now = utcnow()
    where = {"row_item_id": row_item_id, "col_item_id": col_item_id}
    with project.transaction():
        privacy_guard_svc.check_privacy(
            project, expected_privacy_revision, draft_started_at,
            subject="framework summary draft")
        existing = project.query_one(
            "SELECT * FROM framework_summaries WHERE row_item_id = ? "
            "AND col_item_id = ?", (row_item_id, col_item_id))
        before = [dict(existing)] if existing is not None else []
        current_revision = int(existing["revision"] or 0) if existing else 0
        if expected_revision is not None \
                and expected_revision != current_revision:
            raise ConflictError(
                "framework summary revision changed; reload and retry")
        revision = _next_summary_revision(
            project, row_item_id, col_item_id, current_revision)
        forward_ops: list[dict[str, Any]] = []
        inverse_ops: list[dict[str, Any]] = []
        if existing is not None:
            project.execute(
                "UPDATE framework_summaries SET summary = ?, summary_format = ?, "
                "char_count = ?, revision = ?, updated_at = ?, updated_by = ?, "
                "origin = 'human', human_edited = 1 "
                "WHERE row_item_id = ? AND col_item_id = ?",
                (summary, summary_format, len(summary), revision, now,
                 user_id, row_item_id, col_item_id))
            after = [dict(project.query_one(
                "SELECT * FROM framework_summaries WHERE row_item_id = ? "
                "AND col_item_id = ?", (row_item_id, col_item_id)))]
            before_vals = {k: v for k, v in before[0].items()
                           if k not in ("row_item_id", "col_item_id")}
            forward_ops.append({"op": "update_rows",
                                "table": "framework_summaries",
                                "values": after[0], "where": where})
            inverse_ops.append({"op": "update_rows",
                                "table": "framework_summaries",
                                "values": before_vals, "where": where})
        else:
            project.execute(
                """INSERT INTO framework_summaries
                   (row_item_id, col_item_id, summary, summary_format,
                    char_count, revision, updated_at, updated_by, origin,
                    human_edited)
                   VALUES (?,?,?,?,?,?,?,?, 'human', 1)""",
                (row_item_id, col_item_id, summary, summary_format,
                 len(summary), revision, now, user_id))
            after = [dict(project.query_one(
                "SELECT * FROM framework_summaries WHERE row_item_id = ? "
                "AND col_item_id = ?", (row_item_id, col_item_id)))]
            forward_ops.append({"op": "insert_rows",
                                "table": "framework_summaries", "rows": after})
            inverse_ops.append({"op": "delete_rows",
                                "table": "framework_summaries",
                                "where": where})
        # Shortened summaries may invalidate anchor ranges; prune/clamp them
        # with explicit undo snapshots.
        if len(summary) < len(before[0]["summary"] if before else ""):
            links = [dict(r) for r in project.query(
                "SELECT * FROM framework_summary_links WHERE row_item_id = ? "
                "AND col_item_id = ? ORDER BY id",
                (row_item_id, col_item_id))]
            for link in links:
                st = int(link["summary_start"] or 0)
                ln = int(link["summary_length"] or 0)
                stored_quote = link.get("summary_quote") or ""
                quote_broken = bool(
                    stored_quote
                    and not (summary[st:] or "").startswith(stored_quote))
                if st >= len(summary) or quote_broken:
                    project.execute(
                        "DELETE FROM framework_summary_links WHERE id = ?",
                        (link["id"],))
                    forward_ops.append({"op": "delete_rows",
                                        "table": "framework_summary_links",
                                        "where": {"id": link["id"]}})
                    inverse_ops.append({"op": "insert_rows",
                                        "table": "framework_summary_links",
                                        "rows": [link]})
                elif st + ln > len(summary):
                    new_ln = len(summary) - st
                    project.execute(
                        "UPDATE framework_summary_links SET summary_length = ? "
                        "WHERE id = ?", (new_ln, link["id"]))
                    forward_ops.append({"op": "update_rows",
                                        "table": "framework_summary_links",
                                        "values": {"summary_length": new_ln},
                                        "where": {"id": link["id"]}})
                    inverse_ops.append({"op": "update_rows",
                                        "table": "framework_summary_links",
                                        "values": {"summary_length": ln},
                                        "where": {"id": link["id"]}})
        project.touch()
        audit_svc.record_command(
            project, "framework.cell", event_type="framework.cell_updated",
            item_id=matrix_id,
            detail={"matrix_id": matrix_id, "row_item_id": row_item_id,
                    "col_item_id": col_item_id, "revision": revision},
            forward={"ops": forward_ops}, inverse={"ops": inverse_ops},
        )
    project.commit()

def references_in_cell(project: Project, row_item_id: str, col_code_id: str,
                       *, include_children: bool = True) -> list[dict[str, Any]]:
    """All coding references from the row's source(s) at the column's code."""
    col_item = items_svc.get(project, col_code_id)
    if (col_item is not None and col_item.get("type") == ItemType.CODE
            and (col_item.get("code_role") or "theme") == "category"):
        include_children = True
    ids = [col_code_id]
    if include_children:
        ids = [i for i in items_svc.subtree_ids(project, col_code_id)
               if (items_svc.get(project, i) or {}).get("type") == ItemType.CODE]
    source_ids: list[str]
    case_attachments: dict[str, list[dict[str, Any]]] = {}
    row_item = items_svc.get(project, row_item_id)
    if row_item is not None and row_item.get("type") == ItemType.CASE:
        mapping = cases_svc.attachment_map(project, [row_item_id])[row_item_id]
        source_ids = list(mapping.get("sources") or [])
        for att in mapping.get("attachments") or []:
            sid = att.get("source_id")
            if isinstance(sid, str):
                case_attachments.setdefault(sid, []).append(att)
    elif project.scalar("SELECT 1 FROM sources WHERE item_id = ?", (row_item_id,)):
        source_ids = [row_item_id]
    else:
        child_ids = items_svc.subtree_ids(project, row_item_id)
        ph = ",".join("?" for _ in child_ids)
        source_ids = [r["item_id"] for r in project.query(
            f"SELECT item_id FROM sources WHERE item_id IN ({ph})", child_ids)]
    if not source_ids:
        return []
    ph_c = ",".join("?" for _ in ids)
    ph_s = ",".join("?" for _ in source_ids)
    rows = project.query(
        f"""SELECT * FROM coding_references
            WHERE code_id IN ({ph_c}) AND source_id IN ({ph_s})
            ORDER BY source_id, start_x""",
        ids + source_ids,
    )
    def _covered(att: dict[str, Any], ref: dict[str, Any]) -> bool:
        kind = att.get("kind")
        ranges = att.get("ranges") or []
        if kind == "whole":
            return True
        if kind == "span":
            rs = int(ref.get("start_x") or 0)
            re_ = rs + int(ref.get("length_x") or 0)
            for rng in ranges:
                rng_region = rng.get("region_id")
                ref_region = ref.get("region_id")
                if rng_region:
                    if rng_region != ref_region:
                        continue
                elif ref_region is not None:
                    # Source-coordinate ranges cannot be compared with
                    # region-relative reference coordinates.
                    continue
                s = int(rng.get("start") or 0)
                e = s + int(rng.get("length") or 0)
                if rs < e and re_ > s:
                    return True
            return False
        if kind == "row":
            ry = ref.get("start_y")
            rr = ref.get("start_z")
            if ry is None:
                return False
            ry_i = int(ry)
            rz_i = int(rr) if rr is not None else None
            for rng in ranges:
                sy = int(rng.get("start_y") or 0)
                ly = int(rng.get("length_y") or 0)
                if not (sy <= ry_i < sy + ly):
                    continue
                sz = rng.get("start_z")
                lz = rng.get("length_z")
                if sz is None or lz is None:
                    return True
                if rz_i is not None and int(sz) <= rz_i < int(sz) + int(lz):
                    return True
            return False
        return True

    out = []
    for r in rows:
        d = dict(r)
        if case_attachments:
            atts = case_attachments.get(d["source_id"]) or []
            if not any(_covered(att, d) for att in atts):
                continue
        if d.get("region_id"):
            reg = sources_svc.get_region(project, d["region_id"])
            text = (reg or {}).get("text") or ""
        else:
            text = sources_svc.get_text(project, d["source_id"])
        d["text"] = text[d["start_x"]:d["start_x"] + d["length_x"]]
        out.append(d)
    return out


def _require_cell_member(m: dict[str, Any], row_item_id: Any,
                         col_item_id: Any) -> tuple[str, str]:
    matrix_id = m["item_id"]
    if not isinstance(row_item_id, str) or not row_item_id.strip():
        raise ValueError("row_item_id must be a non-empty string")
    if not isinstance(col_item_id, str) or not col_item_id.strip():
        raise ValueError("col_item_id must be a non-empty string")
    cfg = m["config"]
    if row_item_id not in (cfg.get("rows") or []):
        raise ValueError(
            f"row item {row_item_id} is not part of framework matrix {matrix_id}")
    if col_item_id not in (cfg.get("columns") or []):
        raise ValueError(
            f"column item {col_item_id} is not part of framework matrix {matrix_id}")
    return row_item_id, col_item_id


def _cell_summary_row(project: Project, row_item_id: str,
                      col_item_id: str) -> dict[str, Any] | None:
    row = project.query_one(
        "SELECT * FROM framework_summaries WHERE row_item_id = ? "
        "AND col_item_id = ?", (row_item_id, col_item_id))
    return dict(row) if row is not None else None


def list_cell_links(project: Project, matrix_id: str, row_item_id: str,
                    col_item_id: str) -> list[dict[str, Any]]:
    m = get(project, matrix_id)
    if m is None:
        raise KeyError(f"framework matrix not found: {matrix_id}")
    row_item_id, col_item_id = _require_cell_member(
        m, row_item_id, col_item_id)
    return [dict(r) for r in project.query(
        "SELECT * FROM framework_summary_links WHERE row_item_id = ? "
        "AND col_item_id = ? ORDER BY summary_start, id",
        (row_item_id, col_item_id))]


def cell_detail(project: Project, matrix_id: str, row_item_id: str,
                col_item_id: str) -> dict[str, Any]:
    from . import privacy_guard as privacy_guard_svc
    m = get(project, matrix_id)
    if m is None:
        raise KeyError(f"framework matrix not found: {matrix_id}")
    row_item_id, col_item_id = _require_cell_member(
        m, row_item_id, col_item_id)
    summary_row = _cell_summary_row(project, row_item_id, col_item_id)
    refs = references_in_cell(project, row_item_id, col_item_id)
    links = [dict(r) for r in project.query(
        "SELECT * FROM framework_summary_links WHERE row_item_id = ? "
        "AND col_item_id = ? ORDER BY summary_start, id",
        (row_item_id, col_item_id))]
    cell = {
        "row_item_id": row_item_id,
        "col_item_id": col_item_id,
        "summary": (summary_row["summary"] if summary_row else ""),
        "summary_format": (summary_row["summary_format"]
                           if summary_row else "plain"),
        "revision": (int(summary_row["revision"] or 0)
                     if summary_row else 0),
        "updated_at": (summary_row["updated_at"] if summary_row else None),
        "reference_count": len(refs),
        "links_count": len(links),
    }
    return {
        "matrix_id": matrix_id,
        "row_item_id": row_item_id,
        "col_item_id": col_item_id,
        "cell": cell,
        "links": links,
        "excerpts_count": len(refs),
        "privacy_revision": privacy_guard_svc.privacy_revision(project),
    }


def cell_excerpts(project: Project, matrix_id: str, row_item_id: str,
                  col_item_id: str) -> dict[str, Any]:
    m = get(project, matrix_id)
    if m is None:
        raise KeyError(f"framework matrix not found: {matrix_id}")
    row_item_id, col_item_id = _require_cell_member(
        m, row_item_id, col_item_id)
    refs = references_in_cell(project, row_item_id, col_item_id)
    excerpts = []
    for r in refs:
        excerpts.append({
            "reference_id": r.get("id"),
            "id": r.get("id"),
            "code_id": r.get("code_id"),
            "source_id": r.get("source_id"),
            "region_id": r.get("region_id"),
            "start_x": r.get("start_x"),
            "length_x": r.get("length_x"),
            "text": r.get("text", ""),
            "created_by": r.get("created_by"),
        })
    return {
        "matrix_id": matrix_id,
        "row_item_id": row_item_id,
        "col_item_id": col_item_id,
        "total": len(excerpts),
        "reference_count": len(refs),
        "excerpts": excerpts,
    }


def create_link(project: Project, matrix_id: str, row_item_id: Any,
                col_item_id: Any, *, coding_reference_id: Any = None,
                summary_start: Any = 0, summary_length: Any = None,
                note: Any = "", source_id: Any = None,
                user_id: str | None = None) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if isinstance(summary_start, bool) or not isinstance(summary_start, int) \
            or summary_start < 0:
        raise ValueError("summary_start must be a non-negative integer")
    if isinstance(summary_length, bool) or not isinstance(summary_length, int) \
            or summary_length <= 0:
        raise ValueError("summary_length must be a positive integer")
    if not isinstance(note, str):
        raise ValueError("note must be a string")
    if len(note) > 2000:
        raise ValueError("note must be <= 2000 characters")
    if not isinstance(coding_reference_id, str) \
            or not coding_reference_id.strip():
        if source_id is None:
            raise ValueError("coding_reference_id must be a non-empty string")
    m = get(project, matrix_id)
    if m is None:
        raise KeyError(f"framework matrix not found: {matrix_id}")
    row_item_id, col_item_id = _require_cell_member(
        m, row_item_id, col_item_id)
    summary_row = _cell_summary_row(project, row_item_id, col_item_id)
    if summary_row is None:
        raise ValueError(
            "cell summary not found; save the summary before linking")
    summary = summary_row["summary"] or ""
    if summary_start + summary_length > len(summary):
        raise ValueError(
            "summary range is out of bounds for the current summary")
    if summary_length > 2000:
        raise ValueError("summary_length must be <= 2000")
    quote = summary[summary_start:summary_start + summary_length]
    link_id = None
    ref_row: dict[str, Any] | None = None
    if coding_reference_id is not None:
        ref_id = coding_reference_id.strip()
        found = None
        for r in references_in_cell(project, row_item_id, col_item_id):
            if r.get("id") == ref_id:
                found = r
                break
        if found is None:
            exists = project.query_one(
                "SELECT 1 FROM coding_references WHERE id = ?", (ref_id,))
            if exists is None:
                raise ValueError(f"coding reference not found: {ref_id}")
            raise ValueError(
                "coding reference does not belong to this framework cell")
        ref_row = found
    from ..db import new_id
    link_id = new_id()
    now = utcnow()
    sid = ref_row["source_id"] if ref_row else source_id
    region = ref_row.get("region_id") if ref_row else None
    start_x = int(ref_row.get("start_x") or 0) if ref_row else 0
    length_x = int(ref_row.get("length_x") or 0) if ref_row else 0
    anchor_quote = (ref_row.get("text") or "") if ref_row else ""
    if not coding_reference_id and not (sid and length_x > 0):
        raise ValueError(
            "links require a coding reference or a source range")
    with project.transaction():
        project.execute(
            """INSERT INTO framework_summary_links
               (id, row_item_id, col_item_id, coding_reference_id, source_id,
                region_id, start_x, length_x, summary_start, summary_length,
                summary_quote, anchor_quote, note, created_at, created_by)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (link_id, row_item_id, col_item_id,
             coding_reference_id.strip() if coding_reference_id else None,
             sid, region, start_x, length_x, summary_start, summary_length,
             quote, anchor_quote, note, now, user_id))
        project.touch()
        row = dict(project.query_one(
            "SELECT * FROM framework_summary_links WHERE id = ?", (link_id,)))
        audit_svc.record_command(
            project, "framework.link.create",
            event_type="framework.link_created", item_id=matrix_id,
            user_id=user_id,
            detail={"matrix_id": matrix_id, "link_id": link_id,
                    "row_item_id": row_item_id, "col_item_id": col_item_id},
            forward={"ops": [{"op": "insert_rows",
                              "table": "framework_summary_links",
                              "rows": [row]}]},
            inverse={"ops": [{"op": "delete_rows",
                              "table": "framework_summary_links",
                              "where": {"id": link_id}}]})
    return row


def _require_link(project: Project, matrix_id: str,
                  link_id: str) -> dict[str, Any]:
    m = get(project, matrix_id)
    if m is None:
        raise KeyError(f"framework matrix not found: {matrix_id}")
    row = project.query_one(
        "SELECT * FROM framework_summary_links WHERE id = ?", (link_id,))
    if row is None:
        raise KeyError(f"summary link not found: {link_id}")
    link = dict(row)
    cfg = m["config"]
    if (link["row_item_id"] not in (cfg.get("rows") or [])
            or link["col_item_id"] not in (cfg.get("columns") or [])):
        raise KeyError(f"summary link not found: {link_id}")
    return link


def update_link(project: Project, matrix_id: str, link_id: str, *,
                note: Any = None, user_id: str | None = None
                ) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    before = _require_link(project, matrix_id, link_id)
    if note is None:
        raise ValueError("note is required")
    if not isinstance(note, str):
        raise ValueError("note must be a string")
    if len(note) > 2000:
        raise ValueError("note must be <= 2000 characters")
    with project.transaction():
        project.execute(
            "UPDATE framework_summary_links SET note = ? WHERE id = ?",
            (note, link_id))
        project.touch()
        after = dict(project.query_one(
            "SELECT * FROM framework_summary_links WHERE id = ?", (link_id,)))
        audit_svc.record_command(
            project, "framework.link.update",
            event_type="framework.link_updated", item_id=matrix_id,
            user_id=user_id,
            detail={"matrix_id": matrix_id, "link_id": link_id},
            forward={"ops": [{"op": "restore_rows",
                              "table": "framework_summary_links",
                              "key": "id", "rows": [after]}]},
            inverse={"ops": [{"op": "restore_rows",
                              "table": "framework_summary_links",
                              "key": "id", "rows": [before]}]})
    return after


def delete_link(project: Project, matrix_id: str, link_id: str, *,
                user_id: str | None = None) -> bool:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    before = _require_link(project, matrix_id, link_id)
    with project.transaction():
        project.execute(
            "DELETE FROM framework_summary_links WHERE id = ?", (link_id,))
        project.touch()
        audit_svc.record_command(
            project, "framework.link.delete",
            event_type="framework.link_deleted", item_id=matrix_id,
            user_id=user_id,
            detail={"matrix_id": matrix_id, "link_id": link_id},
            forward={"ops": [{"op": "delete_rows",
                              "table": "framework_summary_links",
                              "where": {"id": link_id}}]},
            inverse={"ops": [{"op": "insert_rows",
                              "table": "framework_summary_links",
                              "rows": [before]}]})
    return True


def view(project: Project, matrix_id: str) -> dict[str, Any]:
    """Everything the UI needs: rows, columns, summaries, reference counts."""
    m = get(project, matrix_id)
    if m is None:
        raise KeyError(f"framework matrix not found: {matrix_id}")
    cfg = m["config"]
    raw_rows, raw_cols = cfg.get("rows", []), cfg.get("columns", [])

    def _label(item_id: str) -> dict[str, Any] | None:
        row = items_svc.get(project, item_id)
        if row is None:
            return None
        return {"id": item_id, "name": row["name"],
                "path": row["hierarchical_name"]}

    rows = [r for i in raw_rows if (r := _label(i)) is not None]
    cols = [c for i in raw_cols if (c := _label(i)) is not None]
    cells = {}
    for row in rows:
        for col in cols:
            cell = project.query_one(
                "SELECT * FROM framework_summaries WHERE row_item_id = ? "
                "AND col_item_id = ?", (row["id"], col["id"]))
            refs = references_in_cell(project, row["id"], col["id"])
            cells[f"{row['id']}|{col['id']}"] = {
                "summary": (cell["summary"] if cell else ""),
                "summary_format": (cell["summary_format"] if cell else "plain"),
                "updated_at": (cell["updated_at"] if cell else None),
                "revision": (cell["revision"] if cell else 0),
                "reference_count": len(refs),
            }
    from . import privacy_guard as privacy_guard_svc
    return {
        "id": m["item_id"],
        "name": m["name"],
        "hierarchical_name": m["hierarchical_name"],
        "rows": rows,
        "columns": cols,
        "cells": cells,
        "privacy_revision": privacy_guard_svc.privacy_revision(project),
    }
