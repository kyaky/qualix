"""Persisted matrices (matrix coding results and crosstabs)."""

from __future__ import annotations

import json
from typing import Any

from ..constants import ItemType
from ..db import Project, utcnow
from . import audit as audit_svc
from . import items as items_svc


def save(
    project: Project,
    name: str,
    *,
    matrix_type: str = "coding",
    config: dict[str, Any] | None = None,
    layout: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    parent_id: str | None = None,
    created_by: str | None = None,
    description: str = "",
) -> dict[str, Any]:
    with project.transaction():
        item = items_svc.create(
            project, type=ItemType.MATRIX, subtype=matrix_type, name=name,
            description=description or "",
            parent_id=parent_id, created_by=created_by, commit=False,
        )
        now = utcnow()
        project.execute(
            """INSERT INTO matrices(item_id, matrix_type, config, layout, data, modified_at)
               VALUES (?,?,?,?,?,?)""",
            (
                item["id"], matrix_type, json.dumps(config or {}),
                json.dumps(layout or {}), json.dumps(data or {}), now,
            ),
        )
        project.touch()
        item_row = dict(project.query_one("SELECT * FROM items WHERE id = ?", (item["id"],)))
        mat_row = dict(project.query_one(
            "SELECT * FROM matrices WHERE item_id = ?", (item["id"],)))
        audit_svc.record_command(
            project, "matrix.create", event_type="matrix.created",
            item_id=item["id"],
            detail={"name": name, "matrix_type": matrix_type},
            forward={"ops": [
                {"op": "insert_rows", "table": "items", "rows": [item_row]},
                {"op": "insert_rows", "table": "matrices", "rows": [mat_row]},
            ]},
            inverse={"ops": [
                {"op": "delete_rows", "table": "matrices", "where": {"item_id": item["id"]}},
                {"op": "delete_rows", "table": "items", "where": {"id": item["id"]}},
            ]},
        )
    return get(project, item["id"])  # type: ignore[return-value]


def get(project: Project, matrix_id: str) -> dict[str, Any] | None:
    row = project.query_one(
        """SELECT m.*, i.name, i.hierarchical_name FROM matrices m
           JOIN items i ON i.id = m.item_id WHERE m.item_id = ?""",
        (matrix_id,),
    )
    if row is None:
        return None
    d = dict(row)
    for k in ("config", "layout", "data"):
        try:
            d[k] = json.loads(d.get(k) or "{}")
        except json.JSONDecodeError:
            d[k] = {}
    return d


def matrix_support(config: Any) -> tuple[bool, str | None]:
    """Whether a stored matrix definition can be recomputed safely."""
    if not isinstance(config, dict):
        return True, None
    if any(str(k).startswith("legacy_") for k in config):
        return False, "legacy_options_unsupported"
    return True, None


def require_executable(saved: dict[str, Any]) -> None:
    executable, reason = matrix_support(saved.get("config") or {})
    if not executable:
        raise ValueError(
            "imported matrix is not executable: "
            + (reason or "legacy_options_unsupported"))


def update_data(project: Project, matrix_id: str, data: dict[str, Any]) -> None:
    before = [dict(project.query_one(
        "SELECT * FROM matrices WHERE item_id = ?", (matrix_id,)))]
    if not before:
        raise KeyError(f"matrix not found: {matrix_id}")
    project.execute(
        "UPDATE matrices SET data = ?, modified_at = ? WHERE item_id = ?",
        (json.dumps(data), utcnow(), matrix_id),
    )
    project.touch()
    after = [dict(project.query_one(
        "SELECT * FROM matrices WHERE item_id = ?", (matrix_id,)))]
    audit_svc.record_command(
        project, "matrix.update_data", event_type="matrix.updated",
        item_id=matrix_id, detail={"matrix_id": matrix_id},
        forward={"op": "restore_rows", "table": "matrices", "key": "item_id",
                 "rows": after},
        inverse={"op": "restore_rows", "table": "matrices", "key": "item_id",
                 "rows": before},
    )
    project.commit()


def list_matrices(project: Project) -> list[dict[str, Any]]:
    rows = project.query(
        """SELECT m.item_id, m.matrix_type, m.config, i.name, i.hierarchical_name
           FROM matrices m JOIN items i ON i.id = m.item_id
           ORDER BY i.hierarchical_name"""
    )
    out = []
    for r in rows:
        d = dict(r)
        try:
            cfg = json.loads(d.pop("config", None) or "{}")
        except json.JSONDecodeError:
            cfg = {}
        executable, reason = matrix_support(cfg)
        d["executable"] = executable
        d["execution_reason"] = None if executable else reason
        out.append(d)
    return out


def list_saved(project: Project) -> list[dict[str, Any]]:
    """Saved matrices with config/type metadata."""
    rows = project.query(
        """SELECT m.item_id, m.matrix_type, m.modified_at, m.config,
                  i.name, i.hierarchical_name
           FROM matrices m JOIN items i ON i.id = m.item_id
           ORDER BY i.hierarchical_name"""
    )
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["config"] = json.loads(d.get("config") or "{}")
        except json.JSONDecodeError:
            d["config"] = {}
        executable, reason = matrix_support(d["config"])
        d["executable"] = executable
        d["execution_reason"] = None if executable else reason
        out.append(d)
    return out


def rerun(project: Project, matrix_id: str) -> dict[str, Any]:
    """Recompute a saved matrix from its stored config and report staleness."""
    from . import queries as queries_svc

    saved = get(project, matrix_id)
    if saved is None:
        raise KeyError(f"matrix not found: {matrix_id}")
    require_executable(saved)
    cfg = saved.get("config") or {}
    count = cfg.get("count", "references")
    scope_ids = cfg.get("scope_ids")
    engine = cfg.get("engine") or (
        "crosstab" if saved.get("matrix_type") == "crosstab" else None)
    if (saved.get("matrix_type") == "crosstab"
            or engine in ("crosstab", "cases", "matrix")
            or cfg.get("kind") == "crosstab"):
        rows_cfg = cfg.get("rows", [])
        cols_cfg = cfg.get("columns", [])
        handled = False
        if not rows_cfg or not cols_cfg:
            # Stored crosstabs may legitimately have an empty axis when no
            # attribute values/rows exist at save time.
            result = {
                "row_count": len(rows_cfg), "column_count": len(cols_cfg),
                "cells": ([[] for _ in rows_cfg] if not cols_cfg else []),
                "count": count,
                "row_labels": [queries_svc.descriptor_label(project, d)
                               for d in rows_cfg],
                "column_labels": [queries_svc.descriptor_label(project, d)
                                  for d in cols_cfg],
            }
            handled = True
        try:
            if not handled:
                result = queries_svc.crosstab_matrix(
                    project, rows_cfg, cols_cfg,
                    scope_ids=scope_ids, count=count,
                    include_unassigned=bool(
                        cfg.get("include_unassigned", False)),
                    transform=cfg.get("transform", "none"),
                    allow_long_values=True)
                handled = True
        except ValueError:
            # Legacy code/attribute cross-tabs with the cases metric are not
            # generalized crosstabs; evaluate them with the span-aware engine.
            if count not in ("cases", "items"):
                raise
        if not handled:
            from . import cases as cases_svc
            cells = cases_svc.case_metric_cells(
                project, rows_cfg, cols_cfg, scope_ids=scope_ids)
            result = {
                "row_count": len(rows_cfg), "column_count": len(cols_cfg),
                "cells": cells, "count": count,
                "row_labels": [queries_svc.descriptor_label(project, d)
                               for d in rows_cfg],
                "column_labels": [queries_svc.descriptor_label(project, d)
                                  for d in cols_cfg],
            }
        else:
            result.setdefault(
                "row_count", len(result.get("rows")
                                 or result.get("row_labels") or []))
            result.setdefault(
                "column_count", len(result.get("columns")
                                    or result.get("column_labels") or []))
    elif cfg.get("kind") == "compare":
        from . import cases as cases_svc
        rows_cfg = cfg.get("rows", [])
        cols_cfg = cfg.get("columns", [])
        if count == "references":
            cells = cases_svc.compare_reference_cells(
                project, rows_cfg, cols_cfg, scope_ids=scope_ids)
        elif count in ("cases", "items"):
            cells = cases_svc.case_metric_cells(
                project, rows_cfg, cols_cfg, scope_ids=scope_ids)
        else:
            cells = queries_svc.matrix_coding(
                project, rows_cfg, cols_cfg, scope_ids=scope_ids,
                count=count, validate=False)["cells"]
        result = {
            "row_count": len(rows_cfg), "column_count": len(cols_cfg),
            "cells": cells, "count": count,
            "row_labels": [queries_svc.descriptor_label(project, d)
                           for d in rows_cfg],
            "column_labels": [queries_svc.descriptor_label(project, d)
                              for d in cols_cfg],
        }
    elif count in ("cases", "items"):
        from . import cases as cases_svc
        cells = cases_svc.case_metric_cells(
            project, cfg.get("rows", []), cfg.get("columns", []),
            scope_ids=scope_ids)
        result = {"row_count": len(cfg.get("rows", [])),
                  "column_count": len(cfg.get("columns", [])),
                  "cells": cells, "count": count}
    elif count == "references" and cfg.get("kind") == "compare":
        from . import cases as cases_svc
        rows_cfg = cfg.get("rows", [])
        cols_cfg = cfg.get("columns", [])
        cells = cases_svc.compare_reference_cells(
            project, rows_cfg, cols_cfg, scope_ids=scope_ids)
        result = {
            "row_count": len(rows_cfg), "column_count": len(cols_cfg),
            "cells": cells, "count": count,
            "row_labels": [queries_svc.descriptor_label(project, d)
                           for d in rows_cfg],
            "column_labels": [queries_svc.descriptor_label(project, d)
                              for d in cols_cfg],
        }
    elif count == "references" and cfg.get("columns") and all(
            c.get("kind") == "attribute_value"
            for c in cfg.get("columns") or []) and all(
            r.get("kind") == "code" for r in cfg.get("rows") or []):
        # Crosstab and code-x-attribute compare matrices share the distinct
        # reference-identity counting rule.
        from . import cases as cases_svc
        cells = cases_svc.crosstab_reference_cells(
            project, cfg.get("rows", []), cfg.get("columns", []),
            scope_ids=scope_ids)
        result = {"row_count": len(cfg.get("rows", [])),
                  "column_count": len(cfg.get("columns", [])),
                  "cells": cells, "count": count}
    else:
        rows_cfg = cfg.get("rows", [])
        cols_cfg = cfg.get("columns", [])
        # Stored matrices may legitimately have empty axes after dependency
        # cleanup (e.g. a deleted code removed every row); tolerate those on
        # rerun while still validating each present descriptor.
        allow_empty = not rows_cfg or not cols_cfg
        result = queries_svc.matrix_coding(
            project, rows_cfg, cols_cfg,
            scope_ids=scope_ids, count=count,
            validate=not allow_empty,
        )
        if allow_empty:
            result.setdefault("row_count", len(rows_cfg))
            result.setdefault("column_count", len(cols_cfg))
            result.setdefault("row_labels",
                              [queries_svc.operand_label(project, d)
                               for d in rows_cfg])
            result.setdefault("column_labels",
                              [queries_svc.operand_label(project, d)
                               for d in cols_cfg])
    stored = saved.get("data") or {}
    reasons: list[str] = []
    if stored.get("cells") != result.get("cells"):
        reasons.append("cells_changed")
    if stored.get("row_labels") is not None and result.get("row_labels") is not None:
        if stored.get("row_labels") != result.get("row_labels"):
            reasons.append("rows_changed")
    elif stored.get("row_count") is not None and result.get("row_count") is not None:
        if stored.get("row_count") != result.get("row_count"):
            reasons.append("rows_changed")
    if stored.get("column_labels") is not None and result.get("column_labels") is not None:
        if stored.get("column_labels") != result.get("column_labels"):
            reasons.append("columns_changed")
    elif stored.get("column_count") is not None and result.get("column_count") is not None:
        if stored.get("column_count") != result.get("column_count"):
            reasons.append("columns_changed")
    if cfg.get("kind") == "compare":
        if stored.get("rows") is not None and result.get("row_labels") is not None:
            if stored.get("rows") != result.get("row_labels"):
                reasons.append("rows_changed")
        if stored.get("columns") is not None \
                and result.get("column_labels") is not None:
            if stored.get("columns") != result.get("column_labels"):
                reasons.append("columns_changed")
        if stored.get("row_count") is not None \
                and result.get("row_count") is not None \
                and stored.get("row_count") != result.get("row_count"):
            if "rows_changed" not in reasons:
                reasons.append("rows_changed")
        if stored.get("column_count") is not None \
                and result.get("column_count") is not None \
                and stored.get("column_count") != result.get("column_count"):
            if "columns_changed" not in reasons:
                reasons.append("columns_changed")
    stale = bool(reasons)
    return {
        "id": saved["item_id"],
        "name": saved.get("name"),
        "hierarchical_name": saved.get("hierarchical_name"),
        "matrix_type": saved.get("matrix_type"),
        "config": cfg,
        "stored": stored,
        "recomputed": result,
        "stale_reasons": reasons,
        "up_to_date": not stale,
        "stale": stale,
    }
