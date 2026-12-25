"""Reports: project summaries and saved report items."""

from __future__ import annotations

import json
from typing import Any

from ..constants import ItemType, SourceFormat
from ..db import Project, utcnow
from . import items as items_svc


def project_summary_data(project: Project,
                         scope_ids: list[str] | None = None
                         ) -> dict[str, Any]:
    """Counts and lists mirroring the reference Project Summary Report/Extract."""
    scope_sources: set[str] | None = None
    if scope_ids:
        from . import queries as queries_svc
        scope_sources = set(queries_svc.sources_for_scope(project, scope_ids))
    if scope_sources is not None:
        placeholders = ",".join("?" for _ in scope_sources) or "''"
        params = tuple(sorted(scope_sources))
        by_format = {
            r["format"]: r["n"]
            for r in project.query(
                f"""SELECT s.format, COUNT(*) AS n FROM sources s
                    JOIN items i ON i.id = s.item_id WHERE i.type = 'source'
                    AND s.item_id IN ({placeholders})
                    GROUP BY s.format ORDER BY s.format""", params)
        } if scope_sources else {}
        codes = project.query(
            f"""SELECT c.id, c.name, c.hierarchical_name,
                       (SELECT COUNT(*) FROM coding_references r
                        WHERE r.code_id = c.id AND r.source_id IN ({placeholders})) AS refs
                FROM items c WHERE c.type = 'code' ORDER BY c.hierarchical_name""",
            params) if scope_sources else []
        refs = (project.scalar(
            f"SELECT COUNT(*) FROM coding_references WHERE source_id IN ({placeholders})",
            params) or 0) if scope_sources else 0
        coded_sources = (project.scalar(
            f"""SELECT COUNT(DISTINCT r.source_id) FROM coding_references r
                JOIN items i ON i.id = r.source_id WHERE i.type = 'source'
                AND r.source_id IN ({placeholders})""", params) or 0) \
            if scope_sources else 0
        source_count = len(scope_sources)
    else:
        by_format = {
            r["format"]: r["n"]
            for r in project.query(
                """SELECT s.format, COUNT(*) AS n FROM sources s
                   JOIN items i ON i.id = s.item_id WHERE i.type = 'source'
                   GROUP BY s.format ORDER BY s.format"""
            )
        }
        codes = project.query(
            """SELECT c.id, c.name, c.hierarchical_name,
                      (SELECT COUNT(*) FROM coding_references r WHERE r.code_id = c.id) AS refs
               FROM items c WHERE c.type = 'code' ORDER BY c.hierarchical_name"""
        )
        refs = project.scalar("SELECT COUNT(*) FROM coding_references") or 0
        coded_sources = project.scalar(
            """SELECT COUNT(DISTINCT r.source_id) FROM coding_references r
               JOIN items i ON i.id = r.source_id WHERE i.type = 'source'""") or 0
        source_count = project.scalar(
            "SELECT COUNT(*) FROM sources s JOIN items i ON i.id = s.item_id WHERE i.type = 'source'") or 0
    return {
        "project": project.info(),
        "counts": {
            "sources": source_count,
            "sources_by_format": by_format,
            "sources_coded": coded_sources,
            "codes": len(codes),
            "coding_references": refs,
            "cases": project.scalar("SELECT COUNT(*) FROM items WHERE type = 'case'") or 0,
            "memos": project.scalar("SELECT COUNT(*) FROM items WHERE type = 'memo'") or 0,
            "classifications": project.scalar(
                "SELECT COUNT(*) FROM items WHERE type = 'classification'") or 0,
            "attributes": project.scalar("SELECT COUNT(*) FROM attributes") or 0,
            "relationships": project.scalar(
                "SELECT COUNT(*) FROM links WHERE kind = 'relationship'") or 0,
            "sets": project.scalar("SELECT COUNT(*) FROM items WHERE type = 'set'") or 0,
            "queries": project.scalar("SELECT COUNT(*) FROM queries") or 0,
            "matrices": project.scalar("SELECT COUNT(*) FROM matrices") or 0,
            "framework_matrices": project.scalar(
                "SELECT COUNT(*) FROM items WHERE type = 'framework_matrix'") or 0,
            "annotations": project.scalar("SELECT COUNT(*) FROM annotations") or 0,
        },
        "codes": [
            {"id": r["id"], "name": r["name"], "path": r["hierarchical_name"],
             "references": r["refs"]}
            for r in codes
        ],
    }


def project_summary_markdown(project: Project,
                             scope_ids: list[str] | None = None) -> str:
    d = project_summary_data(project, scope_ids=scope_ids)
    p = d["project"]
    c = d["counts"]
    lines = [
        f"# Project Summary: {p.get('title', 'Untitled')}",
        "",
        f"- Created: {p.get('created_at', '')}",
        f"- Modified: {p.get('modified_at', '')}",
        "",
        "## Sources",
        "",
        f"- Total sources: {c['sources']}",
    ]
    for fmt, n in c["sources_by_format"].items():
        lines.append(f"  - {fmt}: {n}")
    lines += [
        f"- Sources coded: {c['sources_coded']}",
        "",
        "## Coding",
        "",
        f"- Codes: {c['codes']}",
        f"- Coding references: {c['coding_references']}",
        "",
        "## Other items",
        "",
        f"- Cases: {c['cases']}",
        f"- Memos: {c['memos']}",
        f"- Classifications: {c['classifications']} (attributes: {c['attributes']})",
        f"- Relationships: {c['relationships']}",
        f"- Sets: {c['sets']}",
        f"- Queries: {c['queries']}",
        f"- Matrices: {c['matrices']}",
        f"- Framework matrices: {c['framework_matrices']}",
        f"- Annotations: {c['annotations']}",
        "",
        "## Codes and reference counts",
        "",
        "| Code | Path | References |",
        "|---|---|---|",
    ]
    for row in d["codes"]:
        lines.append(f"| {row['name']} | {row['path']} | {row['references']} |")
    return "\n".join(lines) + "\n"


REPORT_TEMPLATES: dict[str, dict[str, Any]] = {
    "project_summary": {
        "template": "project_summary",
        "name": "Project summary",
        "description": "Summary counts, codebook and selected extract blocks.",
        "format": "markdown",
        "config": {
            "schema_version": 2,
            "blocks": [
                "summary", "codebook", "extracts", "code_by_document",
                "memos", "cases", "matrices", "frameworks", "ai_statement",
                "relationships",
            ],
        },
    },
    "extracts_by_code": {
        "template": "extracts_by_code",
        "name": "Extracts by code",
        "description": "Coded extracts grouped by code for each source.",
        "format": "markdown",
        "config": {"schema_version": 2, "blocks": ["extracts"]},
    },
}


def list_templates() -> list[dict[str, Any]]:
    return [dict({"id": key, **tpl}) for key, tpl in REPORT_TEMPLATES.items()]


def template_default_config(template: str, title: str | None = None
                            ) -> dict[str, Any]:
    tpl = REPORT_TEMPLATES.get(template)
    if tpl is None:
        raise ValueError(f"unsupported report template: {template}")
    cfg = json.loads(json.dumps(tpl["config"]))
    if title:
        cfg["title"] = title
    return cfg


def _validate_config(project: Project, config: Any) -> dict[str, Any]:
    from . import exports as exports_svc
    return exports_svc._normalize_config(project, config, None)


def _render_markdown(project: Project, config: dict[str, Any]) -> str:
    from . import exports as exports_svc
    result = exports_svc.build_export(project, "md", config=config)
    return result.data.decode("utf-8")


def update_report(project: Project, report_id: str, *, name: Any = None,
                  config: Any = None) -> dict[str, Any]:
    """Rename and/or re-configure a saved report (journaled)."""
    from . import audit as audit_svc
    from ..db import ConflictError
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if name is None and config is None:
        raise ValueError("at least one of name or config must be provided")
    existing = get_report(project, report_id)
    if existing is None:
        raise KeyError(f"report not found: {report_id}")
    new_name = existing["name"]
    if name is not None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name must be a non-empty string")
        if len(name.strip()) > 200:
            raise ValueError("name must be <= 200 characters")
        if "/" in name or "\\" in name:
            raise ValueError("name must not contain '/' or '\\'")
        new_name = name.strip()
    stored_cfg: dict[str, Any]
    try:
        stored_cfg = json.loads(existing.get("config") or "{}")
    except (TypeError, ValueError):
        stored_cfg = {}
    if not isinstance(stored_cfg, dict):
        stored_cfg = {}
    if config is not None:
        if not isinstance(config, dict):
            raise ValueError("config must be an object")
        merged = dict(stored_cfg)
        merged.update(config)
        _validate_config(project, merged)
        stored_cfg = merged
        content = _render_markdown(project, stored_cfg)
    else:
        _validate_config(project, stored_cfg)
        content = existing.get("content") or ""
    now = utcnow()
    with project.transaction():
        before_item = dict(project.query_one(
            "SELECT * FROM items WHERE id = ?", (report_id,)))
        before_report = dict(project.query_one(
            "SELECT * FROM reports WHERE item_id = ?", (report_id,)))
        project.execute(
            "UPDATE items SET name = ?, modified_at = ? WHERE id = ?",
            (new_name, now, report_id))
        project.execute(
            "UPDATE reports SET content = ?, config = ?, modified_at = ? "
            "WHERE item_id = ?",
            (content, json.dumps(stored_cfg, ensure_ascii=False), now,
             report_id))
        project.touch()
        after_item = dict(project.query_one(
            "SELECT * FROM items WHERE id = ?", (report_id,)))
        after_report = dict(project.query_one(
            "SELECT * FROM reports WHERE item_id = ?", (report_id,)))
        audit_svc.record_command(
            project, "report.update", event_type="report.updated",
            item_id=report_id, detail={"name": new_name},
            forward={"ops": [
                {"op": "restore_rows", "table": "items", "key": "id",
                 "rows": [after_item]},
                {"op": "restore_rows", "table": "reports", "key": "item_id",
                 "rows": [after_report]},
            ]},
            inverse={"ops": [
                {"op": "restore_rows", "table": "items", "key": "id",
                 "rows": [before_item]},
                {"op": "restore_rows", "table": "reports", "key": "item_id",
                 "rows": [before_report]},
            ]})
    return get_report(project, report_id)  # type: ignore[return-value]


def duplicate_report(project: Project, report_id: str, *, name: Any = None
                     ) -> dict[str, Any]:
    """Create an independent copy of a saved report (journaled)."""
    from . import audit as audit_svc
    if project.readonly:
        raise PermissionError("project is opened read-only")
    existing = get_report(project, report_id)
    if existing is None:
        raise KeyError(f"report not found: {report_id}")
    new_name = f"{existing['name']} (copy)" if name is None else name
    if not isinstance(new_name, str) or not new_name.strip():
        raise ValueError("name must be a non-empty string")
    if len(new_name.strip()) > 200:
        raise ValueError("name must be <= 200 characters")
    if "/" in new_name or "\\" in new_name:
        raise ValueError("name must not contain '/' or '\\'")
    new_name = new_name.strip()
    now = utcnow()
    with project.transaction():
        item = items_svc.create(
            project, type=ItemType.REPORT,
            subtype=existing.get("template") or "project_summary",
            name=new_name, parent_id=existing.get("parent_id"),
            created_by=None, commit=False,
        )
        project.execute(
            """INSERT INTO reports(item_id, format, template, content,
                                   config, modified_at)
               VALUES (?,?,?,?,?,?)""",
            (item["id"], existing.get("format") or "markdown",
             existing.get("template") or "project_summary",
             existing.get("content") or "",
             existing.get("config") or "{}", now))
        project.touch()
        item_row = dict(project.query_one(
            "SELECT * FROM items WHERE id = ?", (item["id"],)))
        report_row = dict(project.query_one(
            "SELECT * FROM reports WHERE item_id = ?", (item["id"],)))
        audit_svc.record_command(
            project, "report.duplicate", event_type="report.created",
            item_id=item["id"],
            detail={"source_report_id": report_id, "name": new_name},
            forward={"ops": [
                {"op": "insert_rows", "table": "items", "rows": [item_row]},
                {"op": "insert_rows", "table": "reports",
                 "rows": [report_row]},
            ]},
            inverse={"ops": [
                {"op": "delete_rows", "table": "reports",
                 "where": {"item_id": item["id"]}},
                {"op": "delete_rows", "table": "items",
                 "where": {"id": item["id"]}},
            ]})
    return get_report(project, item["id"])  # type: ignore[return-value]


def save_report(project: Project, name: str, content: str, *,
                format: str = "markdown", template: str = "project_summary",
                config: dict[str, Any] | None = None,
                parent_id: str | None = None,
                created_by: str | None = None) -> dict[str, Any]:
    from . import audit as audit_svc

    from . import exports as exports_svc
    exports_svc._normalize_config(project, config, None)
    config_json = json.dumps(config if config is not None else {})
    with project.transaction():
        item = items_svc.create(
            project, type=ItemType.REPORT, subtype=template, name=name,
            parent_id=parent_id, created_by=created_by, commit=False,
        )
        now = utcnow()
        project.execute(
            """INSERT INTO reports(item_id, format, template, content, config, modified_at)
               VALUES (?,?,?,?,?,?)""",
            (item["id"], format, template, content, config_json, now),
        )
        project.touch()
        item_row = dict(project.query_one("SELECT * FROM items WHERE id = ?", (item["id"],)))
        report_row = dict(project.query_one(
            "SELECT * FROM reports WHERE item_id = ?", (item["id"],)))
        audit_svc.record_command(
            project, "report.create", event_type="report.created",
            item_id=item["id"],
            detail={"name": name, "format": format, "chars": len(content or "")},
            forward={"ops": [
                {"op": "insert_rows", "table": "items", "rows": [item_row]},
                {"op": "insert_rows", "table": "reports", "rows": [report_row]},
            ]},
            inverse={"ops": [
                {"op": "delete_rows", "table": "reports", "where": {"item_id": item["id"]}},
                {"op": "delete_rows", "table": "items", "where": {"id": item["id"]}},
            ]},
        )
    return get_report(project, item["id"])  # type: ignore[return-value]


def get_report(project: Project, report_id: str) -> dict[str, Any] | None:
    row = project.query_one(
        """SELECT r.*, i.name, i.hierarchical_name FROM reports r
           JOIN items i ON i.id = r.item_id WHERE r.item_id = ?""",
        (report_id,),
    )
    return None if row is None else dict(row)


def list_reports(project: Project) -> list[dict[str, Any]]:
    rows = project.query(
        """SELECT r.item_id, r.format, r.template, i.name, i.hierarchical_name, r.modified_at
           FROM reports r JOIN items i ON i.id = r.item_id
           ORDER BY i.hierarchical_name"""
    )
    return [dict(r) for r in rows]
