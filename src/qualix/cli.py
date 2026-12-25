"""qualix command line interface."""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import typer

from . import fileio
from .constants import DataType, ItemType
from .db import ConflictError, Project
from .services import (
    cases as cases_svc,
    coding as coding_svc,
    datasets as datasets_svc,
    exports as exports_svc,
    framework as framework_svc,
    items as items_svc,
    matrices as matrices_svc,
    privacy as privacy_svc,
    providers as providers_svc,
    queries as queries_svc,
    reports as reports_svc,
    search as search_svc,
    sources as sources_svc,
)

app = typer.Typer(no_args_is_help=True, add_completion=False,
                  help="qualix - local SQLite qualitative data analysis workbench")
_state: dict = {"project": None, "json": False}


def _out(data) -> None:
    if _state["json"]:
        print(json.dumps(data, ensure_ascii=False, indent=1))
    elif isinstance(data, str):
        print(data)
    else:
        print(json.dumps(data, ensure_ascii=False, indent=1))


_ERROR_CODES = {
    "ValueError": "invalid_value",
    "KeyError": "not_found",
    "ConflictError": "conflict",
    "PermissionError": "permission_denied",
    "FileNotFoundError": "not_found",
    "IsADirectoryError": "invalid_path",
    "NotADirectoryError": "invalid_path",
    "PermissionError ": "permission_denied",
    "OSError": "io_error",
    "BadParameter": "usage",
    "DatabaseError": "database_error",
    "OperationalError": "database_error",
    "IntegrityError": "database_error",
}


def _error_code(exc: Exception) -> str:
    """Short snake_case code for JSON error envelopes."""
    import re as _re

    message = str(exc) or ""
    head = message.split(":", 1)[0].strip()
    if _re.fullmatch(r"[a-z][a-z0-9_]{2,40}", head) and (
            ":" in message or " " not in head):
        return head
    name = type(exc).__name__
    if name in _ERROR_CODES:
        return _ERROR_CODES[name]
    return _re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _fail(exc: Exception) -> None:
    """Report an operational error cleanly instead of a Python traceback."""
    message = str(exc) or type(exc).__name__
    code = _error_code(exc)
    if _state["json"]:
        print(json.dumps({"error": message, "error_type": type(exc).__name__,
                          "error_code": code},
                         ensure_ascii=False))
    else:
        print(f"error: {message}", file=sys.stderr)
    raise typer.Exit(code=1)


@app.callback()
def main(
    project: Optional[Path] = typer.Option(
        None, "--project", "-p", envvar="QUALIX_PROJECT",
        help="Path to the .qlx project file (default: ./project.qlx)"),
    json_out: bool = typer.Option(False, "--json", help="Print machine-readable JSON"),
):
    _state["project"] = project
    _state["json"] = json_out


def _path() -> Path:
    return Path(_state["project"] or "project.qlx")


def _open() -> Project:
    return Project.open(_path())


def _open_readonly() -> Project:
    return Project.open(_path(), readonly=True)


@app.command()
def init(
    path: Path = typer.Argument(..., help="New .qlx project file"),
    title: Optional[str] = typer.Option(None, "--title"),
    description: str = typer.Option("", "--description"),
):
    """Create a new project."""
    p = Project.create(path, title=title or path.stem, description=description)
    info = p.info()
    p.close()
    _out({"created": str(path), "title": info["title"]})


@app.command()
def info():
    """Show project metadata and counts."""
    p = _open()
    try:
        _out({"info": p.info(), "summary": reports_svc.project_summary_data(p)})
    finally:
        p.close()


@app.command("import")
def import_file(
    path: Path = typer.Argument(..., exists=True, help="File to import"),
    name: Optional[str] = typer.Option(None, "--name"),
    into: Optional[str] = typer.Option(None, "--into", help="Folder item id (or path)"),
    duplicate_policy: Optional[str] = typer.Option(
        None, "--duplicate-policy", help="rename|skip|replace|fail"),
    consent_id: Optional[str] = typer.Option(None, "--consent-id"),
    expected_privacy_revision: Optional[int] = typer.Option(
        None, "--expected-privacy-revision"),
    scan_pii: Optional[bool] = typer.Option(
        None, "--scan-pii/--no-scan-pii"),
):
    """Import a source file into the project."""
    p = _open()
    try:
        defaults = sources_svc.get_import_defaults(p)
        if duplicate_policy is None:
            duplicate_policy = defaults["duplicate_policy"]
        if consent_id is None and defaults["consent_policy"] == "link_existing":
            consent_id = defaults["consent_id"]
        effective_scan = (defaults["scan_pii_on_import"]
                          if scan_pii is None else scan_pii)
        parent_id = _resolve(p, into) if into else None
        src = sources_svc.import_file(
            p, path, name=name, parent_id=parent_id,
            duplicate_policy=duplicate_policy, consent_id=consent_id,
            expected_privacy_revision=expected_privacy_revision)
        if effective_scan and src.get("item_id"):
            src = dict(src)
            src["pii_scan"] = privacy_svc.scan_pii(
                p, source_id=src["item_id"], scope="content", limit=20)
        _out(src)
    except (ValueError, OSError, KeyError, ConflictError, sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        p.close()


@app.command("import-defaults")
def import_defaults_cmd(
    action: str = typer.Argument("show", help="show | set"),
    updates: Optional[str] = typer.Option(
        None, "--set", help="JSON object of import_defaults updates"),
):
    """Show or update project import privacy/duplicate defaults."""
    p = _open()
    try:
        if action == "show":
            _out({"import_defaults": sources_svc.get_import_defaults(p)})
        elif action == "set":
            if not updates:
                raise ValueError("--set JSON object is required")
            obj = json.loads(updates)
            _out({"import_defaults": sources_svc.set_import_defaults(
                p, obj, user_id=p.actor_id)})
        else:
            raise ValueError("action must be 'show' or 'set'")
    except (ValueError, KeyError, ConflictError, json.JSONDecodeError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        p.close()


def _auto_survey_plan(preview: dict, name: str) -> dict:
    columns = []
    for col in preview.get("columns") or []:
        ordinal = col["ordinal"]
        if ordinal == 0:
            columns.append({
                "ordinal": ordinal, "role": "classifying",
                "name": col["name"], "data_type": "text",
                "attribute_name": col["name"]})
            continue
        inferred = col.get("inferred_type", "text")
        if inferred == "text":
            columns.append({
                "ordinal": ordinal, "role": "codable",
                "name": col["name"], "question_text": col["name"]})
        else:
            columns.append({
                "ordinal": ordinal, "role": "classifying",
                "name": col["name"], "data_type": inferred,
                "attribute_name": col["name"]})
    if not any(c["role"] == "codable" for c in columns):
        for col in columns[1:2]:
            col.update({"role": "codable", "data_type": "text",
                        "question_text": col["name"]})
            col.pop("attribute_name", None)
    return {
        "name": name or "Survey dataset",
        "layout": "per_response",
        "id_column": 0 if columns else None,
        "case_policy": "create_or_link",
        "classification": {"name": f"{name or 'Survey'} respondents",
                           "kind": "case"},
        "columns": columns,
    }


@app.command("import-survey")
def import_survey_cmd(
    path: Path = typer.Argument(..., exists=True, help="CSV/TSV/XLSX survey file"),
    plan: Optional[str] = typer.Option(
        None, "--plan", help="Plan JSON file (or @file / inline JSON)"),
    sheet: Optional[str] = typer.Option(None, "--sheet", help="Worksheet name or index"),
    into: Optional[str] = typer.Option(None, "--into", help="Folder item id (or path)"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    auto_plan: bool = typer.Option(
        False, "--auto-plan", help="Print a starter plan without importing"),
    out_plan: Optional[Path] = typer.Option(None, "--out-plan"),
    expected_privacy_revision: Optional[int] = typer.Option(
        None, "--expected-privacy-revision"),
):
    """Import a survey file into cases, attributes and response sources."""
    p = _open()
    try:
        data = path.read_bytes()
        if auto_plan:
            preview = datasets_svc.inspect_tabular(
                data, path.name,
                sheet=(int(sheet) if sheet and sheet.isdigit() else sheet))
            generated = _auto_survey_plan(preview, path.stem)
            if out_plan is not None:
                out_plan.write_text(
                    json.dumps(generated, ensure_ascii=False, indent=2),
                    encoding="utf-8")
                _out({"plan": str(out_plan), "preview": preview})
            else:
                _out(generated)
            return
        if not plan:
            raise ValueError("--plan FILE is required (or use --auto-plan)")
        raw = plan[1:] if plan.startswith("@") else plan
        plan_path = Path(raw)
        plan_text = (plan_path.read_text(encoding="utf-8")
                     if plan_path.is_file() else plan)
        plan_obj = json.loads(plan_text)
        if not isinstance(plan_obj, dict):
            raise ValueError("plan JSON must be an object")
        if sheet is not None and "sheet" not in plan_obj:
            plan_obj["sheet"] = int(sheet) if sheet.isdigit() else sheet
        result = datasets_svc.import_survey(
            p, data, path.name, plan_obj,
            parent_id=_resolve(p, into) if into else None,
            created_by=p.actor_id, dry_run=dry_run,
            expected_privacy_revision=expected_privacy_revision)
        _out(result)
    except (ValueError, OSError, KeyError, ConflictError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        p.close()


@app.command("dataset")
def dataset_cmd(
    action: str = typer.Argument(
        ..., help="show | list | provenance | repair-provenance"),
    source_id: Optional[str] = typer.Argument(None, help="dataset source item id"),
    limit: int = typer.Option(100, "--limit"),
    offset: int = typer.Option(0, "--offset"),
    apply: bool = typer.Option(
        False, "--apply",
        help="apply evidence-only provenance repair (repair-provenance only; dry-run by default)"),
):
    """Inspect imported survey dataset mappings and provenance coverage."""
    p = _open()
    try:
        if action == "list":
            rows = [dict(r) for r in p.query(
                "SELECT d.source_id, d.name, d.layout, d.row_count, d.column_count, "
                "i.hierarchical_name FROM datasets d JOIN items i ON i.id = d.source_id "
                "ORDER BY i.hierarchical_name")]
            _out({"datasets": rows})
        elif action == "show":
            if not source_id:
                raise ValueError("dataset show requires a dataset source id")
            _out(datasets_svc.get_dataset(
                p, source_id, limit=limit, offset=offset))
        elif action == "provenance":
            _out(datasets_svc.diagnose_dataset_provenance(p, source_id))
        elif action == "repair-provenance":
            if not source_id:
                raise ValueError(
                    "dataset repair-provenance requires a dataset source id")
            _out(datasets_svc.repair_dataset_provenance(
                p, source_id, apply=apply))
        else:
            raise ValueError(
                "action must be 'show', 'list', 'provenance' or "
                "'repair-provenance'")
    except (ValueError, OSError, KeyError, ConflictError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        p.close()


@app.command("add-text")
def add_text(
    name: str = typer.Argument(..., help="Source name"),
    text: Optional[str] = typer.Option(None, "--text"),
    file: Optional[Path] = typer.Option(None, "--file", exists=True),
    into: Optional[str] = typer.Option(None, "--into"),
    consent_id: Optional[str] = typer.Option(None, "--consent-id"),
    expected_privacy_revision: Optional[int] = typer.Option(
        None, "--expected-privacy-revision"),
    scan_pii: Optional[bool] = typer.Option(
        None, "--scan-pii/--no-scan-pii"),
):
    """Add a text source (from --text or --file, else standard input)."""
    if file is not None:
        body = file.read_text(encoding="utf-8")
    elif text is not None:
        body = text
    else:
        import sys
        body = sys.stdin.read()
    p = _open()
    try:
        defaults = sources_svc.get_import_defaults(p)
        if consent_id is None and defaults["consent_policy"] == "link_existing":
            consent_id = defaults["consent_id"]
        effective_scan = (defaults["scan_pii_on_import"]
                          if scan_pii is None else scan_pii)
        parent_id = _resolve(p, into) if into else None
        src = sources_svc.add_text(
            p, name, body, parent_id=parent_id, consent_id=consent_id,
            expected_privacy_revision=expected_privacy_revision)
        if effective_scan and src.get("item_id"):
            src = dict(src)
            src["pii_scan"] = privacy_svc.scan_pii(
                p, source_id=src["item_id"], scope="content", limit=20)
        _out(src)
    except (ValueError, KeyError, ConflictError) as exc:
        _fail(exc)
    finally:
        p.close()


def _resolve(p: Project, ref: str) -> str:
    """An item id or a path like Files/Interviews."""
    item = items_svc.get(p, ref)
    if item is not None:
        return item["id"]
    item = items_svc.find_by_path(p, ref)
    if item is None:
        raise typer.BadParameter(f"no such item: {ref}")
    return item["id"]


@app.command("mkdir")
def mkdir(
    name: str = typer.Argument(...),
    parent: Optional[str] = typer.Option(None, "--parent"),
):
    """Create a folder."""
    p = _open()
    try:
        parent_id = _resolve(p, parent) if parent else None
        _out(items_svc.create(p, type=ItemType.FOLDER, name=name, parent_id=parent_id))
    finally:
        p.close()


@app.command("add-code")
def add_code(
    name: str = typer.Argument(...),
    parent: Optional[str] = typer.Option(None, "--parent"),
    description: str = typer.Option("", "--description"),
    nickname: str = typer.Option("", "--nickname",
                                 help="Short alias for quick coding"),
    role: str = typer.Option("theme", "--role", help="theme | category"),
    color: Optional[str] = typer.Option(
        None, "--color", help="Code colour as #RRGGBB or #AARRGGBB"),
    aggregate: bool = typer.Option(
        False, "--aggregate/--no-aggregate",
        help="Include subcodes by default in roll-ups"),
    as_json: bool = typer.Option(False, "--json",
                                 help="Print machine-readable JSON"),
):
    """Create a code with optional colour/nickname/role properties.

    Example: qualix add-code "Quota" --nickname Q2 --role theme --color "#336699"
    """
    _maybe_json(as_json)
    p = None
    try:
        if role not in ("theme", "category"):
            raise ValueError("role must be 'theme' or 'category'")
        argb = _parse_cli_color(color)
        p = _open()
        parent_id = _resolve(p, parent) if parent else None
        created = coding_svc.create_code(
            p, name, parent_id=parent_id, description=description,
            aggregate=bool(aggregate) and role != "category",
            color_argb=argb, nickname=nickname, code_role=role, role=role)
        _out(created)
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@app.command("ls")
def ls(
    parent: Optional[str] = typer.Option(None, "--parent"),
    as_json: bool = typer.Option(False, "--json"),
):
    """List items under a folder (or the root tree)."""
    p = _open()
    try:
        parent_id = _resolve(p, parent) if parent else None
        kids = items_svc.children(p, parent_id)
        if as_json:
            print(json.dumps(kids, ensure_ascii=False, indent=1))
        else:
            for k in kids:
                print(f"{k['id']}  {k['type']:16s}  {k['hierarchical_name']}")
    finally:
        p.close()


@app.command("code")
def code_span(
    code_id: str = typer.Argument(..., help="Code item id or name/path"),
    source_id: str = typer.Argument(..., help="Source item id or path"),
    start: int = typer.Argument(...),
    length: int = typer.Argument(...),
    region: Optional[str] = typer.Option(None, "--region", help="Region id"),
    created_by: Optional[str] = typer.Option(None, "--created-by"),
    allow_duplicate: bool = typer.Option(
        False, "--allow-duplicate",
        help="Create another reference even if this coder already coded this span"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Code a span of a source (strict: overlong spans are rejected).

    Example: qualix code Quota Interview 4 5 --created-by alice
    """
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        _validate_created_by(p, created_by)
        resolved_source = _resolve_source_ref(p, source_id)
        result = coding_svc.assign_reference(
            p, _resolve_code_ref(p, code_id), resolved_source, start, length,
            region_id=region, created_by=created_by,
            on_duplicate="allow" if allow_duplicate else "ignore")
        ref = result["reference"]
        ref["coded_text"] = coding_svc.coded_text(p, ref)
        ref["duplicate"] = result["duplicate"]
        _out(ref)
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@app.command("codes")
def codes_list(
    descriptions: bool = typer.Option(
        False, "--descriptions", help="Show code descriptions in human output"),
    as_json: bool = typer.Option(False, "--json"),
):
    """List codes with reference counts.

    Example: qualix codes --json
    """
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        summary = coding_svc.code_summary(p)
        if _state["json"]:
            print(json.dumps(summary, ensure_ascii=False, indent=1))
        else:
            for c in summary:
                roll = ""
                if c.get("rollup_reference_count", c["reference_count"]) != c["reference_count"]:
                    roll = f"  Σ {c['rollup_reference_count']:5d} refs"
                tag = "" if c.get("code_role", "theme") == "theme" else f" [{c['code_role']}]"
                agg = " Σ" if c.get("aggregate") else ""
                nick = f"  ({c['nickname']})" if c.get("nickname") else ""
                print(f"{c['reference_count']:5d} refs  {c['source_count']:3d} src{roll}  {c['hierarchical_name']}{nick}{tag}{agg}")
                if descriptions and c.get("description"):
                    print(f"       {c['description']}")
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@app.command("search")
def search_cmd(
    query: str = typer.Argument(...),
    mode: str = typer.Option("all", "--mode", help="phrase | all | any | boolean"),
    match_case: bool = typer.Option(False, "--match-case"),
    wildcards: bool = typer.Option(False, "--wildcards"),
):
    """Run a text search."""
    p = _open()
    try:
        res = search_svc.text_search(p, query, mode=mode, match_case=match_case,
                                     wildcards=wildcards)
        if _state["json"]:
            print(json.dumps(res, ensure_ascii=False, indent=1))
        else:
            print(f"{res['total']} hit(s)")
            for h in res["hits"]:
                print(f"{h['source_path']}  [{h['start']}:{h['end']}]  …{h['context_before']}**{h['text']}**{h['context_after']}…")
    finally:
        p.close()


@app.command("wordfreq")
def wordfreq_cmd(
    limit: int = typer.Option(50, "--limit"),
    use_stop_words: bool = typer.Option(True, "--stop-words/--no-stop-words"),
):
    """Word frequency across all sources."""
    p = _open()
    try:
        res = search_svc.word_frequency(p, use_stop_words=use_stop_words)
        res["words"] = res["words"][:limit]
        if _state["json"]:
            print(json.dumps(res, ensure_ascii=False, indent=1))
        else:
            for w in res["words"]:
                print(f"{w['count']:6d}  {w['percent'] * 100:5.2f}%  {w['word']}")
    finally:
        p.close()


@app.command("coding-query")
def coding_query_cmd(criteria: str = typer.Argument(..., help="JSON criteria")):
    """Run a coding query from a JSON criteria tree."""
    p = _open()
    try:
        _out(queries_svc.coding_query(p, json.loads(criteria)))
    finally:
        p.close()


@app.command("report")
def report_cmd(
    out: Optional[Path] = typer.Option(None, "--out", help="Write Markdown here"),
):
    """Generate the project summary report."""
    p = None
    try:
        if out is not None:
            fileio.protect_project_output(_path(), out)
        p = Project.open(_path(), readonly=True)
        md = reports_svc.project_summary_markdown(p)
    except (ValueError, OSError, sqlite3.DatabaseError) as exc:
        _out({"error": str(exc)})
        raise typer.Exit(code=1)
    finally:
        if p is not None:
            p.close()
    if out is None:
        print(md)
        return
    try:
        fileio.atomic_write_text(out, md)
    except (ValueError, OSError) as exc:
        _out({"error": str(exc)})
        raise typer.Exit(code=1)
    _out({"written": str(out)})


@app.command("framework-create")
def framework_create(
    name: str = typer.Argument(...),
    rows: list[str] = typer.Option([], "--row", help="Row item ids/paths"),
    columns: list[str] = typer.Option([], "--column", help="Column code ids/paths"),
):
    """Create a framework matrix."""
    p = _open()
    try:
        fw = framework_svc.create(
            p, name, row_ids=[_resolve(p, r) for r in rows],
            column_ids=[_resolve(p, c) for c in columns],
        )
        _out(fw)
    finally:
        p.close()


@app.command("serve")
def serve_cmd(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8765, "--port"),
):
    """Start the local web UI."""
    from .web.app import serve

    serve(_path(), host=host, port=port)




@app.command("doctor")
def doctor():
    """Show platform, Python/SQLite versions and optional feature availability."""
    import platform
    import sqlite3
    import sys

    def has_fts5() -> bool:
        try:
            c = sqlite3.connect(":memory:")
            c.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
            c.close()
            return True
        except sqlite3.OperationalError:
            return False

    info = {
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "sqlite": sqlite3.sqlite_version,
        "fts5": has_fts5(),
        "project_path": str(_path()),
        "project_exists": _path().exists(),
    }
    if _path().exists():
        try:
            p = Project.open(_path())
            try:
                chk = p.self_check()
                info["schema_version"] = chk["schema_version"]
                info["integrity"] = chk["integrity"]
                info["foreign_key_violations"] = chk["foreign_key_violations"]
                info["sync_provider"] = chk["sync_provider"] or "none"
            finally:
                p.close()
        except Exception as exc:  # doctor must report, never crash
            info["integrity"] = f"error: {exc}"
    if _state["json"]:
        print(json.dumps(info, indent=1))
    else:
        for k, v in info.items():
            print(f"{k:16s} {v}")


@app.command("backup")
def backup_cmd(
    out: Path = typer.Argument(..., help="Destination backup file, e.g. study.backup.qlx"),
):
    """Write a consistent online backup without migrating the source project."""
    from .db import backup_database

    try:
        dest = backup_database(_path(), out)
    except (FileNotFoundError, ValueError, OSError,
            sqlite3.DatabaseError) as exc:
        _out({"error": str(exc)})
        raise typer.Exit(code=1)
    _out({"written": str(dest), "project": str(_path())})


@app.command("restore")
def restore_cmd(
    source: Path = typer.Argument(..., exists=True, help="Backup .qlx file to restore"),
    overwrite: bool = typer.Option(False, "--overwrite", help="Replace an existing project"),
    allow_privacy_rollback: bool = typer.Option(
        False, "--allow-privacy-rollback",
        help="Allow restoring over newer consent-withdrawal tombstones"),
):
    """Validate a backup and atomically restore it over the --project path."""
    from .db import restore_backup

    try:
        target = restore_backup(
            source, _path(), overwrite=overwrite,
            allow_privacy_rollback=allow_privacy_rollback)
    except (FileExistsError, PermissionError, ValueError) as exc:
        _out({"error": str(exc)})
        raise typer.Exit(code=1)
    _out({"restored": str(target), "from": str(source)})


@app.command("check")
def check_cmd():
    """Run self-check (schema version, integrity, foreign keys, sync-folder hint)."""
    p = _open()
    try:
        _out(p.self_check())
    finally:
        p.close()


@app.command("rescue")
def rescue_cmd(
    out: Path = typer.Argument(..., help="Write best-effort JSON export here"),
):
    """Export whatever tables/rows are readable from a damaged project database."""
    from .db import rescue_database

    try:
        _out(rescue_database(_path(), out))
    except (ValueError, OSError, sqlite3.DatabaseError) as exc:
        _out({"error": str(exc)})
        raise typer.Exit(code=1)


@app.command("undo")
def undo_cmd():
    """Undo the most recent reversible command."""
    from .services import audit as audit_svc

    p = _open()
    try:
        _out(audit_svc.undo_last(p))
    finally:
        p.close()


@app.command("redo")
def redo_cmd():
    """Redo the most recently undone command."""
    from .services import audit as audit_svc

    p = _open()
    try:
        _out(audit_svc.redo_last(p))
    finally:
        p.close()


@app.command("audit-verify")
def audit_verify_cmd():
    """Verify the event log hash chain (read-only; never migrates)."""
    from .services import audit as audit_svc

    try:
        p = _open_readonly()
    except (ValueError, OSError, sqlite3.DatabaseError) as exc:
        _out({"error": str(exc)})
        raise typer.Exit(code=1)
    try:
        _out(audit_svc.verify_chain(p))
    finally:
        p.close()


@app.command("audit-log")
def audit_log_cmd(
    limit: int = typer.Option(100, "--limit"),
    offset: int = typer.Option(0, "--offset"),
    event_type: list[str] = typer.Option(
        [], "--type", help="Filter by event type (repeatable)"),
    user_id: Optional[str] = typer.Option(None, "--user", help="Actor user id"),
    item_id: Optional[str] = typer.Option(None, "--item", help="Item id"),
    since: Optional[str] = typer.Option(
        None, "--since", help="YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ"),
    until: Optional[str] = typer.Option(
        None, "--until", help="YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ"),
    search: Optional[str] = typer.Option(None, "--search", help="Text in event/detail"),
    order: str = typer.Option("asc", "--order", help="asc | desc"),
):
    """Show filtered audit events (oldest first by default; read-only)."""
    from .services import audit as audit_svc

    p = None
    try:
        p = _open_readonly()
        result = audit_svc.query_events(
            p, event_types=event_type or None, user_id=user_id,
            item_id=item_id, since=since, until=until, search=search,
            limit=limit, offset=offset, order=order)
        events = result["events"]
        if _state["json"]:
            print(json.dumps(events, ensure_ascii=False, indent=1))
        else:
            for e in events:
                print(f"#{e['seq']:5d}  {e['occurred_at']}  {e['event_type']:26s}  "
                      f"{e.get('item_id') or ''}")
    except (ValueError, KeyError, ConflictError, OSError,
            sqlite3.DatabaseError) as exc:
        _out({"error": str(exc)})
        raise typer.Exit(code=1)
    finally:
        if p is not None:
            p.close()


@app.command("audit-stats")
def audit_stats_cmd():
    """Show audit/disclosure statistics (read-only; never migrates)."""
    from .services import audit as audit_svc

    p = None
    try:
        p = _open_readonly()
        _out(audit_svc.stats(p))
    except (ValueError, KeyError, ConflictError, OSError,
            sqlite3.DatabaseError) as exc:
        _out({"error": str(exc)})
        raise typer.Exit(code=1)
    finally:
        if p is not None:
            p.close()


@app.command("audit-export")
def audit_export_cmd(
    out: Path = typer.Option(..., "--out", "-o", help="Output file path"),
    fmt: str = typer.Option(
        "json", "--format", "-f", help="json | csv | html | md"),
    event_type: list[str] = typer.Option(
        [], "--type", help="Filter by event type (repeatable)"),
    user_id: Optional[str] = typer.Option(None, "--user", help="Actor user id"),
    item_id: Optional[str] = typer.Option(None, "--item", help="Item id"),
    since: Optional[str] = typer.Option(
        None, "--since", help="YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ"),
    until: Optional[str] = typer.Option(
        None, "--until", help="YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ"),
    search: Optional[str] = typer.Option(None, "--search", help="Text in event/detail"),
    order: str = typer.Option("asc", "--order", help="asc | desc"),
):
    """Export a read-only filtered audit log (JSON/CSV/HTML/Markdown)."""
    from .services import audit_export as audit_export_svc

    def fail(message: str) -> None:
        if _state["json"]:
            print(json.dumps({"error": message, "error_type": "audit-export"}))
        else:
            typer.echo(f"Error: {message}", err=True)
        raise typer.Exit(code=1)

    try:
        fileio.protect_project_output(_path(), out)
    except (ValueError, OSError) as exc:
        fail(str(exc))
        return
    p = None
    try:
        try:
            p = Project.open(_path(), readonly=True)
        except ValueError as exc:
            if ("needs migration" in str(exc)
                    or "older v5 build" in str(exc)):
                fail(str(exc))
                return
            raise
        result = audit_export_svc.build_audit_export(
            p, fmt, event_types=event_type or None, user_id=user_id,
            item_id=item_id, since=since, until=until, search=search,
            order=order)
    except typer.Exit:
        raise
    except (ValueError, KeyError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        fail(str(exc))
        return
    finally:
        if p is not None:
            p.close()
    try:
        fileio.atomic_write_bytes(out, result.data)
    except (OSError, ValueError) as exc:
        fail(f"could not write {out}: {exc}")
        return
    _out({
        "written": str(out),
        "format": result.format,
        "media_type": result.media_type,
        "events": result.returned,
        "total": result.total,
        "verification_ok": result.verification_ok,
        "filters": result.filters,
    })


@app.command("import-legacy")
def import_legacy_cmd(
    export_json: Path = typer.Argument(..., exists=True, help="JSON export from the legacy project bridge"),
    title: Optional[str] = typer.Option(None, "--title"),
):
    """Import a legacy desktop QDA project export into this qualix project."""
    from .importers.legacy_project import import_legacy_export

    path = _path()
    if export_json.suffix.lower() in (".nvp", ".nvp15", ".nvpx"):
        from .importers.nvp_project import import_nvp_project
        created = not path.exists()
        p = Project.create(path, title=title or path.stem) if created else Project.open(path)
        try:
            report = import_nvp_project(p, export_json)
            _out(report)
        except (ValueError, OSError, KeyError, ConflictError, sqlite3.DatabaseError) as exc:
            if created:
                try:
                    p.close()
                except Exception:
                    pass
                p = None
                for suffix in ("", "-wal", "-shm"):
                    try:
                        Path(str(path) + suffix).unlink(missing_ok=True)
                    except OSError:
                        pass
            _fail(exc)
        finally:
            if p is not None:
                p.close()
        return
    if path.exists():
        p = Project.open(path)
    else:
        p = Project.create(path, title=title or path.stem)
    try:
        payload = json.loads(export_json.read_text(encoding="utf-8"))
        report = import_legacy_export(p, payload)
        _out(report)
    finally:
        p.close()


@app.command("import-nvivo")
def import_nvivo_cmd(
    project_file: Path = typer.Argument(..., exists=True,
                                        help="Native NVivo project (.nvp / .nvp15)"),
    merge: bool = typer.Option(
        False, "--merge",
        help="Allow importing into a non-empty project"),
    title: Optional[str] = typer.Option(
        None, "--title", help="Override the imported project title"),
    timeout: int = typer.Option(
        600, "--timeout", min=10, max=3600,
        help="Seconds allowed for reading the SQL Server LocalDB database"),
):
    """Load a native NVivo Windows project (.nvp) into this qualix project.

    The .nvp file is never modified or attached in place: a temporary copy is
    attached via a temporary SQL Server LocalDB database name
    (FOR ATTACH_REBUILD_LOG) and dropped afterwards.
    Requires Windows with SQL Server LocalDB (installed by NVivo) and
    PowerShell; Mac .nvpx projects use SQL Anywhere and are not supported by
    this loader (export QDPX/QDC instead).
    """
    from .importers.nvp_project import (
        NvpFormatError, detect_nvp_format, import_nvp_project)
    from .services import qdpx as qdpx_svc

    path = _path()
    created = not path.exists()
    p = None
    try:
        detect_nvp_format(project_file)
        if not created:
            p_probe = Project.open(path)
            try:
                content = qdpx_svc._project_content_counts(p_probe)
            finally:
                p_probe.close()
            if content and not merge:
                summary = ", ".join(f"{v} {k}" for k, v in content.items())
                raise ValueError(
                    "target project is not empty (" + summary + "); import "
                    "into a new project or pass --merge")
        p = Project.create(path, title=title or path.stem) if created else Project.open(path)
        report = import_nvp_project(p, project_file, timeout=int(timeout))
        if title:
            from .db import utcnow as _utcnow
            p.execute("UPDATE project SET title = ?, modified_at = ?",
                      (title, _utcnow()))
            p.touch()
            p.conn.commit()
            report = dict(report)
            report["title_override"] = title
        _out(report)
    except (ValueError, OSError, KeyError, ConflictError, sqlite3.DatabaseError) as exc:
        if p is not None:
            p.close()
            p = None
        if created:
            for suffix in ("", "-wal", "-shm"):
                try:
                    Path(str(path) + suffix).unlink(missing_ok=True)
                except OSError:
                    pass
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@app.command("import-qdpx")
def import_qdpx_cmd(
    qdpx_file: Path = typer.Argument(..., exists=True),
    merge: bool = typer.Option(
        False, "--merge",
        help="Allow importing into a non-empty project (duplicates handled by --duplicates)"),
    duplicates: str = typer.Option(
        "skip", "--duplicates",
        help="Duplicate policy in --merge mode: skip | rename | fail"),
    title: Optional[str] = typer.Option(
        None, "--title", help="Override the imported project title"),
    description: Optional[str] = typer.Option(
        None, "--description", help="Override the imported project description"),
):
    """Import a REFI-QDA .qdpx file into this qualix project.

    Importing into a non-empty project is refused unless --merge is given.
    The archive is validated before a new project file is created, so a bad
    file never leaves an orphan .qlx behind.
    """
    from .services.qdpx import import_qdpx, validate_qdpx

    path = _path()
    created = not path.exists()
    p = None
    try:
        validate_qdpx(qdpx_file)
        p = Project.create(path, title=path.stem) if created else Project.open(path)
        _out(import_qdpx(
            p, qdpx_file, merge=merge, duplicate_policy=duplicates,
            title=title, description=description))
    except (ValueError, OSError, KeyError, ConflictError, sqlite3.DatabaseError) as exc:
        if p is not None:
            p.close()
            p = None
        if created:
            for suffix in ("", "-wal", "-shm"):
                try:
                    Path(str(path) + suffix).unlink(missing_ok=True)
                except OSError:
                    pass
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@app.command("export-qdpx")
def export_qdpx_cmd(
    out: Path = typer.Argument(..., help="Output .qdpx file"),
    loss_report: Optional[Path] = typer.Option(
        None, "--loss-report", help="Also write the JSON loss report here"),
    redaction: str = typer.Option(
        "none", "--redaction",
        help="none | masked (pseudonymised, remapped spans, no binary assets) | "
             "consented (active quotation/sharing consent sources only)"),
):
    """Export this qualix project as REFI-QDA .qdpx (with loss report)."""
    from .services.qdpx import export_loss_report, export_qdpx

    try:
        p = Project.open(_path(), readonly=True)
        try:
            report = export_loss_report(p)
            written = export_qdpx(
                p, out, loss_report_path=loss_report, redaction=redaction)
        finally:
            p.close()
    except (ValueError, OSError, sqlite3.DatabaseError) as exc:
        _out({"error": str(exc)})
        raise typer.Exit(code=1)
    _out({"written": str(written), "redaction": redaction.lower(),
          "loss_report": report})




@app.command("export")
def export_cmd(
    fmt: str = typer.Option(..., "--format", "-f",
                            help="xlsx | docx | pdf | html | md | csv | tsv | json | graphml"),
    out: Path = typer.Option(..., "--out", "-o", help="Output file path"),
    report: Optional[str] = typer.Option(None, "--report",
                                        help="Saved report item id whose config.blocks to reuse"),
    config: Optional[str] = typer.Option(
        None, "--config",
        help="JSON export config string, or @file.json (blocks/excluded_source_ids/scope_ids/dataset)"),
    dataset: Optional[str] = typer.Option(
        None, "--dataset", help="CSV/TSV dataset: extracts | codebook | cases | memos"),
    title: Optional[str] = typer.Option(None, "--title"),
):
    """Export the project/report to XLSX, DOCX, HTML, Markdown, CSV, JSON or GraphML."""

    def fail(message: str) -> None:
        if _state["json"]:
            print(json.dumps({"error": message, "error_type": "export"}))
        else:
            typer.echo(f"Error: {message}", err=True)
        raise typer.Exit(code=1)

    cfg: dict = {}
    if config is not None:
        try:
            raw = config[1:] if config.startswith("@") else config
            loaded = json.loads(
                Path(raw).read_text(encoding="utf-8") if config.startswith("@") else raw)
        except (OSError, ValueError) as exc:
            fail(f"invalid --config: {exc}")
            return
        if not isinstance(loaded, dict):
            fail("--config must be a JSON object")
            return
        cfg = dict(loaded)
    if dataset is not None:
        cfg["dataset"] = dataset
    if title is not None:
        cfg["title"] = title

    try:
        fileio.protect_project_output(_path(), out)
    except (ValueError, OSError) as exc:
        fail(str(exc))
        return

    p = None
    tmp_name: str | None = None
    try:
        try:
            p = Project.open(_path(), readonly=True)
        except ValueError as exc:
            if ("needs migration" in str(exc)
                    or "older v5 build" in str(exc)):
                fail(str(exc))
            raise
        result = exports_svc.build_export(
            p, fmt, config=cfg, report_id=report)
    except typer.Exit:
        raise
    except (ValueError, KeyError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        fail(str(exc))
        return
    finally:
        if p is not None:
            p.close()
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=out.name + ".", suffix=".tmp", dir=str(out.parent))
        with os.fdopen(fd, "wb") as handle:
            handle.write(result.data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, out)
        tmp_name = None
    except (OSError, ValueError) as exc:
        fail(f"could not write {out}: {exc}")
    finally:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    _out({"written": str(out), "format": result.format,
          "bytes": len(result.data), "media_type": result.media_type,
          "filename": result.filename, "dataset": cfg.get("dataset"),
          "pii_preflight": getattr(result, "pii_preflight", {}) or {},
          "warnings": getattr(result, "warnings", []) or []})
    if sys.stderr.isatty():
        for warning in getattr(result, "warnings", []) or []:
            typer.echo(f"warning: {warning}", err=True)


@app.command("share")
def share_cmd(
    fmt: str = typer.Option("html", "--format", "-f",
                            help="html (single file) | zip (package bundle)"),
    out: Path = typer.Option(..., "--out", "-o", help="Output file path"),
    redaction: Optional[str] = typer.Option(
        None, "--redaction",
        help="none | masked | consented (defaults to config/none)"),
    config: Optional[str] = typer.Option(
        None, "--config",
        help="JSON share/export config string, or @file.json"),
    title: Optional[str] = typer.Option(None, "--title"),
):
    """Build a self-contained read-only static share package (HTML or zip)."""
    from .services import share as share_svc

    def fail(message: str) -> None:
        if _state["json"]:
            print(json.dumps({"error": message, "error_type": "share"}))
        else:
            typer.echo(f"Error: {message}", err=True)
        raise typer.Exit(code=1)

    cfg: dict = {}
    if config is not None:
        try:
            raw = config[1:] if config.startswith("@") else config
            loaded = json.loads(
                Path(raw).read_text(encoding="utf-8")
                if config.startswith("@") else raw)
        except (OSError, ValueError) as exc:
            fail(f"invalid --config: {exc}")
            return
        if not isinstance(loaded, dict):
            fail("--config must be a JSON object")
            return
        cfg = dict(loaded)
    try:
        fileio.protect_project_output(_path(), out)
    except (ValueError, OSError) as exc:
        fail(str(exc))
        return

    p = None
    tmp_name: str | None = None
    try:
        try:
            p = Project.open(_path(), readonly=True)
        except ValueError as exc:
            if ("needs migration" in str(exc)
                    or "older v5 build" in str(exc)):
                fail(str(exc))
            raise
        result = share_svc.build_share(
            p, fmt, config=cfg,
            redaction=(share_svc.UNSET if redaction is None else redaction),
            title=title)
    except typer.Exit:
        raise
    except (ValueError, KeyError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        fail(str(exc))
        return
    finally:
        if p is not None:
            p.close()
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=out.name + ".", suffix=".tmp", dir=str(out.parent))
        with os.fdopen(fd, "wb") as handle:
            handle.write(result.data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, out)
        tmp_name = None
    except (OSError, ValueError) as exc:
        fail(f"could not write {out}: {exc}")
    finally:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    _out({"written": str(out), "format": result.format,
          "bytes": len(result.data), "media_type": result.media_type,
          "filename": result.filename,
          "redaction": (redaction or cfg.get("redaction") or "none"),
          "pii_preflight": getattr(result, "pii_preflight", {}) or {},
          "warnings": getattr(result, "warnings", []) or []})
    if sys.stderr.isatty():
        for warning in getattr(result, "warnings", []) or []:
            typer.echo(f"warning: {warning}", err=True)


@app.command("ai-eval")
def ai_eval_cmd(
    out: Optional[Path] = typer.Option(None, "--out", "-o",
                                       help="Write the benchmark report to a file"),
    fmt: str = typer.Option("json", "--format", "-f", help="json | md"),
):
    """Run the offline AI-11 quality benchmark (fixtures, grounding, governance)."""
    from .services import ai_eval as ai_eval_svc

    try:
        fmt_key = (fmt or "json").strip().lower()
        if fmt_key not in ("json", "md", "markdown"):
            raise ValueError("format must be 'json' or 'md'")
        report = ai_eval_svc.benchmark()
        if fmt_key == "json":
            text = ai_eval_svc.benchmark_json(report)
        else:
            text = ai_eval_svc.benchmark_markdown(report)
        if out is not None:
            fileio.protect_project_output(_path(), out)
            fileio.atomic_write_text(out, text)
            _out({"written": str(out), "format": "md" if fmt_key != "json" else "json",
                  "ok": report["ok"], "checks": report["checks"],
                  "failures": report["failures"]})
        elif fmt_key == "json":
            _out(report)
        else:
            print(text)
        if not report["ok"]:
            raise typer.Exit(code=1)
    except (ValueError, OSError, sqlite3.DatabaseError) as exc:
        _out({"error": str(exc)})
        raise typer.Exit(code=1)


@app.command("autocode-paragraphs")
def autocode_paragraphs_cmd(
    source: list[str] = typer.Option([], "--source", help="Source ids (default: all sources)"),
    parent: Optional[str] = typer.Option(None, "--parent", help="Folder/code to hold the new codes"),
):
    """Code each paragraph under numbered codes (Paragraph 1, 2, ...)."""
    from .services import autocode as autocode_svc

    p = _open()
    try:
        if source:
            ids = [_resolve(p, s) for s in source]
        else:
            ids = [r["item_id"] for r in p.query(
                "SELECT s.item_id FROM sources s JOIN items i ON i.id = s.item_id "
                "WHERE i.type = 'source'")]
        parent_id = _resolve(p, parent) if parent else None
        _out(autocode_svc.autocode_paragraphs(p, ids, parent_id=parent_id))
    finally:
        p.close()


@app.command("autocode-speakers")
def autocode_speakers_cmd(
    source: list[str] = typer.Option([], "--source", help="Source ids (default: all sources)"),
    parent: Optional[str] = typer.Option(None, "--parent"),
):
    """Code 'Speaker: ...' turns under speaker-named codes."""
    from .services import autocode as autocode_svc

    p = _open()
    try:
        if source:
            ids = [_resolve(p, s) for s in source]
        else:
            ids = [r["item_id"] for r in p.query(
                "SELECT s.item_id FROM sources s JOIN items i ON i.id = s.item_id "
                "WHERE i.type = 'source'")]
        parent_id = _resolve(p, parent) if parent else None
        _out(autocode_svc.autocode_speakers(p, ids, parent_id=parent_id))
    finally:
        p.close()


privacy_app = typer.Typer(no_args_is_help=True,
                          help="Consent registry, withdrawal purge, PII scan and pseudonyms")
app.add_typer(privacy_app, name="privacy")


def _privacy_resolve(p: Project, ref: str) -> str:
    try:
        return _resolve(p, ref)
    except typer.BadParameter as exc:
        raise ValueError(str(exc)) from None


def _privacy_fail(exc: Exception) -> None:
    message = exc.args[0] if isinstance(exc, KeyError) and exc.args else str(exc)
    if _state["json"]:
        print(json.dumps({"error": str(message), "error_type": "privacy"},
                         ensure_ascii=False))
    else:
        typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code=1)


@privacy_app.command("list")
def privacy_list_cmd():
    """List participant consent records."""
    from .services import privacy as privacy_svc

    p = _open()
    try:
        _out({"consents": privacy_svc.list_consents(p)})
    finally:
        p.close()


@privacy_app.command("create")
def privacy_create_cmd(
    code: str = typer.Option(..., "--code", help="Participant code / pseudonym"),
    name: str = typer.Option("", "--name", help="Participant real name"),
    contact: str = typer.Option("", "--contact"),
    status: str = typer.Option("granted", "--status",
                               help="granted | pending | declined"),
    purposes: str = typer.Option("analysis,quotation,sharing", "--purposes",
                                 help="Comma-separated: analysis,quotation,sharing,ai_processing"),
    reference: str = typer.Option("", "--reference"),
    expires: Optional[str] = typer.Option(None, "--expires",
                                          help="YYYY-MM-DDTHH:MM:SSZ"),
    notes: str = typer.Option("", "--notes"),
    source: list[str] = typer.Option([], "--source", help="Source id/path to link"),
):
    """Create a consent record and optionally link sources."""
    from .services import privacy as privacy_svc

    p = _open()
    try:
        ids = [_privacy_resolve(p, s) for s in source] if source else []
        _out(privacy_svc.create_consent(
            p, participant_code=code, participant_name=name, contact=contact,
            status=status, purposes=[x.strip() for x in purposes.split(",") if x.strip()],
            consent_reference=reference, expires_at=expires, notes=notes,
            source_ids=ids))
    except (ValueError, KeyError, PermissionError, ConflictError) as exc:
        _privacy_fail(exc)
    finally:
        p.close()


@privacy_app.command("link")
def privacy_link_cmd(
    consent_id: str = typer.Argument(...),
    source: list[str] = typer.Argument(..., help="Source id/path"),
):
    """Link sources to a consent record."""
    from .services import privacy as privacy_svc

    p = _open()
    try:
        ids = [_privacy_resolve(p, s) for s in source]
        _out(privacy_svc.link_sources(p, consent_id, ids))
    except (ValueError, KeyError, PermissionError, ConflictError) as exc:
        _privacy_fail(exc)
    finally:
        p.close()


@privacy_app.command("withdraw")
def privacy_withdraw_cmd(
    consent_id: str = typer.Argument(...),
    source: list[str] = typer.Option([], "--source", help="Only withdraw these linked sources"),
    reason: str = typer.Option("", "--reason"),
    purge_unlinked_memos: bool = typer.Option(
        False, "--purge-unlinked-memos",
        help="Also delete unlinked memos matching withdrawn identifiers/PII"),
    redact_residual: bool = typer.Option(
        False, "--redact-residual",
        help="Sentence-redact matching withdrawn identifiers/PII in surviving stores"),
):
    """Withdraw consent: permanently purge linked sources and record a tombstone."""
    from .services import privacy as privacy_svc

    p = _open()
    try:
        ids = [_privacy_resolve(p, s) for s in source] if source else None
        result = privacy_svc.withdraw_consent(
            p, consent_id, source_ids=ids, reason=reason,
            purge_unlinked_memos=purge_unlinked_memos,
            redact_residual=redact_residual)
        _out(result)
        residual = result.get("residual_pii") or {}
        if residual.get("total") and sys.stderr.isatty():
            typer.echo(
                f"warning: {residual['total']} residual PII finding(s) remain; "
                "review with 'qualix privacy scan --scope all' or pass "
                "--purge-unlinked-memos / --redact-residual", err=True)
    except (ValueError, KeyError, PermissionError, ConflictError) as exc:
        _privacy_fail(exc)
    finally:
        p.close()


@privacy_app.command("withdraw-source")
def privacy_withdraw_source_cmd(
    source: list[str] = typer.Argument(..., help="Source id/path"),
    reason: str = typer.Option("", "--reason"),
    purge_unlinked_memos: bool = typer.Option(
        False, "--purge-unlinked-memos",
        help="Also delete unlinked memos matching withdrawn identifiers/PII"),
    redact_residual: bool = typer.Option(
        False, "--redact-residual",
        help="Sentence-redact matching withdrawn identifiers/PII in surviving stores"),
):
    """Withdraw sources directly (detaches linked consents and purges the data)."""
    from .services import privacy as privacy_svc

    p = _open()
    try:
        ids = [_privacy_resolve(p, s) for s in source]
        results = privacy_svc.withdraw_sources(
            p, ids, reason=reason,
            purge_unlinked_memos=purge_unlinked_memos,
            redact_residual=redact_residual)
        _out({"withdrawals": results})
        residual = (results[0].get("residual_pii") if results else None) or {}
        if residual.get("total") and sys.stderr.isatty():
            typer.echo(
                f"warning: {residual['total']} residual PII finding(s) remain; "
                "review with 'qualix privacy scan --scope all'", err=True)
    except (ValueError, KeyError, PermissionError, ConflictError) as exc:
        _privacy_fail(exc)
    finally:
        p.close()


@privacy_app.command("scan")
def privacy_scan_cmd(
    source: Optional[str] = typer.Option(None, "--source", help="Limit to one source"),
    scope: str = typer.Option(
        "content", "--scope",
        help="content (sources/memos/annotations) | all (adds metadata, logbook, chat, statement, prompts, reports, framework, queries, matrices, attributes)"),
    item_type: list[str] = typer.Option(
        [], "--type", help="Limit findings to item type(s); repeatable"),
    limit: int = typer.Option(1000, "--limit", help="Maximum findings returned"),
):
    """Scan project text for emails, phones, URLs, IPs and name candidates."""
    from .services import privacy as privacy_svc

    p = _open()
    try:
        sid = _privacy_resolve(p, source) if source else None
        result = privacy_svc.scan_pii(
            p, sid, scope=scope,
            item_types=list(item_type) if item_type else None,
            limit=limit)
        _out(result)
        if result.get("truncated"):
            typer.echo(
                f"note: {result['total']} findings, showing {result['returned']}",
                err=True)
    except (ValueError, KeyError, PermissionError, ConflictError) as exc:
        _privacy_fail(exc)
    finally:
        p.close()


@privacy_app.command("tombstones")
def privacy_tombstones_cmd():
    """List withdrawal tombstones."""
    from .services import privacy as privacy_svc

    p = _open()
    try:
        _out({"tombstones": privacy_svc.list_tombstones(p)})
    finally:
        p.close()


@privacy_app.command("mapping")
def privacy_mapping_cmd(
    out: Path = typer.Option(..., "--out", "-o", help="Mapping output path (sensitive)"),
    fmt: str = typer.Option("json", "--format", help="json | csv"),
):
    """Export the pseudonymisation mapping (contains real names: keep private)."""
    from .services import privacy as privacy_svc

    p = _open()
    try:
        try:
            fileio.protect_project_output(p.path, out)
        except (ValueError, OSError) as exc:
            _privacy_fail(exc)
            return
        text, _media, _ext = privacy_svc.pseudonym_map_text(p, fmt)
        fileio.atomic_write_text(out, text)
        _out({"written": str(out), "format": fmt,
              "sources": len(privacy_svc.pseudonym_map(p)),
              "warning": "mapping contains real names/contacts; do not share"})
    except (ValueError, KeyError, PermissionError, ConflictError, OSError) as exc:
        _privacy_fail(exc)
    finally:
        p.close()


@privacy_app.command("vacuum")
def privacy_vacuum_cmd():
    """Retry WAL checkpoint + VACUUM for tombstones left pending."""
    from .services import privacy as privacy_svc

    p = _open()
    try:
        _out(privacy_svc.complete_pending_vacuum(p))
    except (ValueError, KeyError, PermissionError, ConflictError) as exc:
        _privacy_fail(exc)
    finally:
        p.close()


@privacy_app.command("retention")
def privacy_retention_cmd(
    days: Optional[int] = typer.Option(None, "--days",
                                       help="Retention period in days (flag-only)"),
    clear: bool = typer.Option(False, "--clear", help="Disable retention policy"),
):
    """Show or set the flag-only retention policy and list due sources."""
    from .services import privacy as privacy_svc

    p = _open()
    try:
        if days is not None and clear:
            raise ValueError("use either --days or --clear, not both")
        if days is not None or clear:
            privacy_svc.set_privacy_settings(
                p, retention_days=None if clear else days)
        _out({"settings": privacy_svc.privacy_settings(p),
              "retention": privacy_svc.retention_status(p)})
    except (ValueError, KeyError, PermissionError, ConflictError) as exc:
        _privacy_fail(exc)
    finally:
        p.close()


mcp_app = typer.Typer(no_args_is_help=True,
                      help="Built-in MCP server, policy and bearer tokens (AI-07)")
mcp_token_app = typer.Typer(no_args_is_help=True,
                            help="Manage MCP bearer tokens")
mcp_app.add_typer(mcp_token_app, name="token")
app.add_typer(mcp_app, name="mcp")


def _mcp_fail(exc: Exception) -> None:
    _out({"error": str(exc)})
    raise typer.Exit(code=1)


@mcp_app.command("status")
def mcp_status_cmd():
    """Show the safe MCP policy and token metadata (no hashes)."""
    from .services import mcp as mcp_svc

    p = _open()
    try:
        _out(mcp_svc.status(p))
    except (ValueError, KeyError, PermissionError, ConflictError) as exc:
        _mcp_fail(exc)
    finally:
        p.close()


@mcp_app.command("enable")
def mcp_enable_cmd(
    mode: Optional[str] = typer.Option(
        None, "--mode",
        help="read_only | sandboxed | full (default: keep current, initially read_only)"),
    write_tool: list[str] = typer.Option(
        [], "--write-tool",
        help="Grant a write tool in sandboxed mode (replaces the list)"),
    allow_tool: list[str] = typer.Option(
        [], "--allow-tool",
        help="Restrict tools to this allowlist (replaces the list)"),
):
    """Enable MCP for this project and set its policy."""
    from .services import mcp as mcp_svc

    p = _open()
    try:
        _out(mcp_svc.update_policy(
            p, enabled=True, mode=mode, write_tools=write_tool,
            tool_allowlist=allow_tool))
    except (ValueError, KeyError, PermissionError, ConflictError) as exc:
        _mcp_fail(exc)
    finally:
        p.close()


@mcp_app.command("disable")
def mcp_disable_cmd():
    """Disable MCP for this project (keeps policy and tokens)."""
    from .services import mcp as mcp_svc

    p = _open()
    try:
        _out(mcp_svc.update_policy(p, enabled=False))
    except (ValueError, KeyError, PermissionError, ConflictError) as exc:
        _mcp_fail(exc)
    finally:
        p.close()


@mcp_app.command("serve")
def mcp_serve_cmd(
    transport: str = typer.Option("stdio", "--transport", help="stdio (HTTP is POST /api/v1/mcp)"),
    token: Optional[str] = typer.Option(
        None, "--token", help="Optional bearer token to scope this session"),
):
    """Serve newline-delimited MCP JSON-RPC over stdio."""
    from .services import mcp as mcp_svc

    if transport != "stdio":
        _mcp_fail(ValueError(
            "mcp serve supports stdio; HTTP MCP is POST /api/v1/mcp"))
    p = _open()
    try:
        meta = mcp_svc.authenticate_token(p, token) if token else None
        mcp_svc.configure_utf8_stdio(sys.stdin, sys.stdout)
        mcp_svc.serve_stdio(p, sys.stdin, sys.stdout, token_meta=meta)
    except (ValueError, KeyError, PermissionError, ConflictError) as exc:
        _mcp_fail(exc)
    finally:
        p.close()


@mcp_app.command("config")
def mcp_config_cmd():
    """Print a Claude Desktop mcpServers configuration snippet."""
    path = _path().resolve()
    src_root = str(Path(__file__).resolve().parent.parent)
    _out({"mcpServers": {"qualix": {
        "command": sys.executable,
        "args": ["-m", "qualix.cli", "--project", str(path), "mcp", "serve"],
        "env": {"PYTHONPATH": src_root},
    }}})


@mcp_token_app.command("create")
def mcp_token_create_cmd(
    name: str = typer.Option(..., "--name", help="Human label for the token"),
    scope: list[str] = typer.Option(
        ["read"], "--scope", help="read and/or write (repeatable)"),
    expires_at: Optional[str] = typer.Option(
        None, "--expires-at", help="UTC timestamp YYYY-MM-DDTHH:MM:SSZ"),
    expires_in_days: Optional[int] = typer.Option(
        None, "--expires-in-days", help="Expire after N days"),
):
    """Create a bearer token; the raw token is shown once."""
    from .services import mcp as mcp_svc

    p = _open()
    try:
        if expires_at is not None and expires_in_days is not None:
            raise ValueError("use either --expires-at or --expires-in-days")
        expiry = expires_at
        if expires_in_days is not None:
            if expires_in_days <= 0:
                raise ValueError("expires-in-days must be positive")
            expiry = (datetime.now(timezone.utc)
                      + timedelta(days=expires_in_days)).strftime(
                          mcp_svc.TS_FORMAT)
        _out(mcp_svc.create_token(
            p, name, scopes=scope, expires_at=expiry))
    except (ValueError, KeyError, PermissionError, ConflictError) as exc:
        _mcp_fail(exc)
    finally:
        p.close()


@mcp_token_app.command("list")
def mcp_token_list_cmd():
    """List MCP token metadata (never token values or hashes)."""
    from .services import mcp as mcp_svc

    p = _open()
    try:
        _out({"tokens": mcp_svc.list_tokens(p)})
    except (ValueError, KeyError, PermissionError, ConflictError) as exc:
        _mcp_fail(exc)
    finally:
        p.close()


@mcp_token_app.command("revoke")
def mcp_token_revoke_cmd(
    token_id: str = typer.Argument(..., help="Token id from `mcp token list`"),
):
    """Revoke an MCP bearer token."""
    from .services import mcp as mcp_svc

    p = _open()
    try:
        _out(mcp_svc.revoke_token(p, token_id))
    except (ValueError, KeyError, PermissionError, ConflictError) as exc:
        _mcp_fail(exc)
    finally:
        p.close()


ai_autonomy_app = typer.Typer(
    no_args_is_help=True,
    help="AI autonomy policy, exception queue and administrator lock (AI-05)")
app.add_typer(ai_autonomy_app, name="ai-autonomy")


ai_coder_app = typer.Typer(
    no_args_is_help=True,
    help="AI coder identity, visibility/filter metadata and human-vs-AI comparison")
app.add_typer(ai_coder_app, name="ai-coder")


def _identity_fail(exc: Exception) -> None:
    message = exc.args[0] if isinstance(exc, KeyError) and exc.args else str(exc)
    if _state["json"]:
        print(json.dumps({"error": str(message), "error_type": "ai-coder"},
                         ensure_ascii=False))
    else:
        typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code=1)


@ai_coder_app.command("status")
def ai_coder_status_cmd():
    """Show human/AI coders, reference counts and AI visibility."""
    from .services import ai_identity as identity_svc

    p = None
    try:
        p = _open_readonly()
        _out({"ai_coder": identity_svc.ai_coder_profile(p),
              "coders": identity_svc.list_coders(p)})
    except (ValueError, KeyError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _identity_fail(exc)
    finally:
        if p is not None:
            p.close()


@ai_coder_app.command("visibility")
def ai_coder_visibility_cmd(
    show: bool = typer.Option(False, "--show/--hide",
                              help="Show or hide the AI coder in default listings"),
    user_id: Optional[str] = typer.Option(None, "--user", help="Acting user id"),
):
    """Show or hide AI-originated coding in default reference listings."""
    from .services import ai_identity as identity_svc

    p = None
    try:
        p = _open()
        _out(identity_svc.set_ai_coder_visibility(
            p, show, user_id=user_id))
    except (ValueError, KeyError, PermissionError, ConflictError, OSError,
            sqlite3.DatabaseError) as exc:
        _identity_fail(exc)
    finally:
        if p is not None:
            p.close()


@ai_coder_app.command("compare")
def ai_coder_compare_cmd(
    code: Optional[str] = typer.Option(None, "--code", help="Code id/path"),
    source: list[str] = typer.Option([], "--source", help="Limit to source id/path"),
):
    """Compare AI-originated vs human coding (Cohen's kappa + agreement)."""
    from .services import ai_identity as identity_svc
    from .services import queries as queries_svc

    p = None
    try:
        p = _open_readonly()
        cid = _resolve(p, code) if code else None
        sids = [_resolve(p, s) for s in source] if source else None
        _out(queries_svc.human_ai_comparison(
            p, code_id=cid, source_ids=sids))
    except (ValueError, KeyError, PermissionError, typer.BadParameter,
            OSError, sqlite3.DatabaseError) as exc:
        _identity_fail(exc)
    finally:
        if p is not None:
            p.close()


ai_statement_app = typer.Typer(
    no_args_is_help=True,
    help="Editable AI-use statement appendix (show/save/export)")
app.add_typer(ai_statement_app, name="ai-statement")


def _statement_fail(exc: Exception) -> None:
    message = exc.args[0] if isinstance(exc, KeyError) and exc.args else str(exc)
    if _state["json"]:
        print(json.dumps({"error": str(message), "error_type": "ai-statement"},
                         ensure_ascii=False))
    else:
        typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code=1)


@ai_statement_app.command("show")
def ai_statement_show_cmd(
    fmt: str = typer.Option("json", "--format", "-f", help="json | md"),
):
    """Show the AI-use statement counters and editable draft narrative."""
    from .services import ai as ai_svc
    from .services import ai_identity as identity_svc

    p = None
    try:
        p = _open_readonly()
        if fmt.strip().lower() == "md":
            _out(identity_svc.render_use_statement_markdown(p))
        elif fmt.strip().lower() == "json":
            _out(ai_svc.use_statement(p))
        else:
            raise ValueError("format must be json or md")
    except (ValueError, KeyError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _statement_fail(exc)
    finally:
        if p is not None:
            p.close()


@ai_statement_app.command("save")
def ai_statement_save_cmd(
    text: Optional[str] = typer.Option(None, "--text", help="Narrative text"),
    file: Optional[Path] = typer.Option(None, "--file", help="Read narrative from UTF-8 file"),
    user_id: Optional[str] = typer.Option(None, "--user", help="Acting user id"),
):
    """Save the editable draft narrative (--text or --file, not both)."""
    from .services import ai_identity as identity_svc

    if (text is None) == (file is None):
        _statement_fail(ValueError("provide exactly one of --text or --file"))
        return
    if file is not None:
        try:
            text = file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            _statement_fail(exc)
            return
    p = None
    try:
        p = _open()
        current = identity_svc.get_statement_draft(p)
        _out(identity_svc.save_statement_draft(
            p, text, user_id=user_id,
            expected_revision=current["revision"]))
    except (ValueError, KeyError, PermissionError, ConflictError, OSError,
            sqlite3.DatabaseError) as exc:
        _statement_fail(exc)
    finally:
        if p is not None:
            p.close()


@ai_statement_app.command("export")
def ai_statement_export_cmd(
    out: Path = typer.Option(..., "--out", "-o", help="Output file path"),
    fmt: str = typer.Option("md", "--format", "-f",
                            help="md | html | docx | xlsx | pdf | json"),
):
    """Export the AI-use statement appendix (read-only; never migrates)."""
    from .services import ai_identity as identity_svc

    try:
        fileio.protect_project_output(_path(), out)
    except (ValueError, OSError) as exc:
        _statement_fail(exc)
        return
    p = None
    result = None
    try:
        try:
            p = Project.open(_path(), readonly=True)
        except ValueError as exc:
            _statement_fail(exc)
            return
        result = identity_svc.export_use_statement(p, fmt)
    except typer.Exit:
        raise
    except (ValueError, KeyError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _statement_fail(exc)
        return
    finally:
        if p is not None:
            p.close()
    try:
        fileio.atomic_write_bytes(out, result.data)
    except (OSError, ValueError) as exc:
        _statement_fail(exc)
        return
    _out({"written": str(out), "format": result.format,
          "media_type": result.media_type, "filename": result.filename,
          "bytes": len(result.data)})


def _autonomy_fail(exc: Exception) -> None:
    _out({"error": str(exc)})
    raise typer.Exit(code=1)


def _parse_policy_option(raw: str) -> dict:
    text = raw[1:] if raw.startswith("@") else raw
    try:
        loaded = json.loads(
            Path(text).read_text(encoding="utf-8")
            if raw.startswith("@") else text)
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid --policy: {exc}") from exc
    if not isinstance(loaded, dict):
        raise ValueError("--policy must be a JSON object")
    return loaded


@ai_autonomy_app.command("status")
def ai_autonomy_status_cmd():
    """Show autonomy mode, policy, lock state and exception counts."""
    from .services import ai_autonomy as auto_svc

    p = None
    try:
        p = _open_readonly()
        _out(auto_svc.settings(p))
    except (ValueError, KeyError, PermissionError, ConflictError, OSError,
            sqlite3.DatabaseError) as exc:
        _autonomy_fail(exc)
    finally:
        if p is not None:
            p.close()


@ai_autonomy_app.command("set")
def ai_autonomy_set_cmd(
    mode: Optional[str] = typer.Option(
        None, "--mode", help="review | cruise | full_auto"),
    policy: Optional[str] = typer.Option(
        None, "--policy", help="Policy JSON string or @file.json"),
    confirm: Optional[str] = typer.Option(
        None, "--confirm",
        help="Required phrase: ENABLE CRUISE or ENABLE FULL AUTO"),
    expires_at: Optional[str] = typer.Option(
        None, "--expires-at",
        help="full_auto expiry YYYY-MM-DDTHH:MM:SSZ (owner only, required)"),
    user_id: Optional[str] = typer.Option(
        None, "--user", help="Acting user id (required)"),
):
    """Change autonomy mode and/or deterministic policy."""
    from .services import ai_autonomy as auto_svc

    p = _open()
    try:
        if mode is None and policy is None:
            raise ValueError("provide --mode and/or --policy")
        loaded = _parse_policy_option(policy) if policy is not None else None
        _out(auto_svc.set_autonomy(
            p, mode=mode, policy=loaded, confirm=confirm,
            expires_at=expires_at, user_id=user_id))
    except (ValueError, KeyError, PermissionError, ConflictError) as exc:
        _autonomy_fail(exc)
    finally:
        p.close()


@ai_autonomy_app.command("evaluate")
def ai_autonomy_evaluate_cmd(
    run_id: Optional[str] = typer.Option(None, "--run", help="AI run id"),
    user_id: Optional[str] = typer.Option(None, "--user"),
):
    """Run the deterministic autonomy policy over suggested items."""
    from .services import ai_autonomy as auto_svc

    p = _open()
    try:
        _out(auto_svc.evaluate_run(p, run_id=run_id, user_id=user_id))
    except (ValueError, KeyError, PermissionError, ConflictError) as exc:
        _autonomy_fail(exc)
    finally:
        p.close()


@ai_autonomy_app.command("exceptions")
def ai_autonomy_exceptions_cmd(
    status: str = typer.Option(
        "open", "--status",
        help="open | resolved | dismissed | stale | all"),
):
    """List autonomy exception queue entries."""
    from .services import ai_autonomy as auto_svc

    p = None
    try:
        p = _open_readonly()
        _out({"exceptions": auto_svc.list_exceptions(p, status=status)})
    except (ValueError, KeyError, PermissionError, ConflictError, OSError,
            sqlite3.DatabaseError) as exc:
        _autonomy_fail(exc)
    finally:
        if p is not None:
            p.close()


@ai_autonomy_app.command("resolve")
def ai_autonomy_resolve_cmd(
    exception_id: str = typer.Argument(..., help="Exception id"),
    action: str = typer.Option(..., "--action", help="confirm | reject | dismiss"),
    user_id: Optional[str] = typer.Option(None, "--user"),
    note: str = typer.Option("", "--note"),
):
    """Resolve an open exception as a human decision."""
    from .services import ai_autonomy as auto_svc

    p = _open()
    try:
        result = auto_svc.resolve_exception(
            p, exception_id, action, user_id=user_id, note=note)
        if result.get("stale"):
            _out({"error": "suggestion is stale; exception marked stale", **result})
            raise typer.Exit(code=1)
        _out(result)
    except typer.Exit:
        raise
    except (ValueError, KeyError, PermissionError, ConflictError) as exc:
        _autonomy_fail(exc)
    finally:
        p.close()


@ai_autonomy_app.command("lock")
def ai_autonomy_lock_cmd(
    locked: bool = typer.Option(
        False, "--lock/--unlock", help="Lock or unlock autonomy settings"),
    actor: Optional[str] = typer.Option(None, "--actor"),
    reason: str = typer.Option("", "--reason"),
    confirm: Optional[str] = typer.Option(
        None, "--confirm", help="Unlocking requires UNLOCK AUTONOMY"),
    user_id: Optional[str] = typer.Option(None, "--user"),
):
    """Administrator/teacher lock for autonomy and AI enable settings."""
    from .services import ai_autonomy as auto_svc

    p = _open()
    try:
        _out(auto_svc.lock_autonomy(
            p, locked=locked, actor=actor, reason=reason,
            confirm=confirm, user_id=user_id))
    except (ValueError, KeyError, PermissionError, ConflictError) as exc:
        _autonomy_fail(exc)
    finally:
        p.close()


logbook_app = typer.Typer(no_args_is_help=True, help="Research logbook / diary entries")
app.add_typer(logbook_app, name="logbook")


def _logbook_fail(exc: Exception) -> None:
    message = exc.args[0] if isinstance(exc, KeyError) and exc.args else str(exc)
    if _state["json"]:
        print(json.dumps({"error": str(message), "error_type": "logbook"},
                         ensure_ascii=False))
    else:
        typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code=1)


@logbook_app.command("list")
def logbook_list_cmd(
    search: Optional[str] = typer.Option(None, "--search"),
    tag: Optional[str] = typer.Option(None, "--tag"),
    link: Optional[str] = typer.Option(None, "--link", help="Linked item id"),
    kind: Optional[str] = typer.Option(None, "--kind"),
    limit: int = typer.Option(200, "--limit"),
    offset: int = typer.Option(0, "--offset"),
):
    """List logbook entries (read-only; never migrates)."""
    from .services import logbook as logbook_svc

    p = None
    try:
        p = _open_readonly()
        _out(logbook_svc.snapshot_page(
            p, search=search, tag=tag, linked_item_id=link, kind=kind,
            limit=limit, offset=offset))
    except (ValueError, KeyError, OSError, sqlite3.DatabaseError) as exc:
        _logbook_fail(exc)
    finally:
        if p is not None:
            p.close()


@logbook_app.command("add")
def logbook_add_cmd(
    title: str = typer.Option(..., "--title"),
    body: str = typer.Option("", "--body"),
    kind: str = typer.Option("note", "--kind"),
    tags: str = typer.Option("", "--tags", help="Comma-separated tags"),
    link: list[str] = typer.Option([], "--link", help="Linked item id/path"),
    occurred_at: Optional[str] = typer.Option(None, "--at"),
    user_id: Optional[str] = typer.Option(None, "--user"),
    expected_privacy_revision: Optional[int] = typer.Option(
        None, "--expected-privacy-revision",
        help="Privacy generation from logbook show/list (required after a withdrawal)"),
):
    """Create a logbook entry."""
    from .services import logbook as logbook_svc

    p = None
    try:
        p = _open()
        links = [_resolve(p, x) for x in link] if link else []
        _out({"entry": logbook_svc.create_entry(
            p, title=title, body=body, kind=kind,
            tags=[x.strip() for x in tags.split(",") if x.strip()],
            links=links, occurred_at=occurred_at, user_id=user_id,
            expected_privacy_revision=expected_privacy_revision)})
    except (ValueError, KeyError, PermissionError, ConflictError, OSError,
            sqlite3.DatabaseError, typer.BadParameter) as exc:
        _logbook_fail(exc)
    finally:
        if p is not None:
            p.close()


@logbook_app.command("show")
def logbook_show_cmd(entry_id: str = typer.Argument(...)):
    """Show one logbook entry (read-only)."""
    from .services import logbook as logbook_svc

    p = None
    try:
        p = _open_readonly()
        _out(logbook_svc.snapshot_entry(p, entry_id))
    except (ValueError, KeyError, OSError, sqlite3.DatabaseError) as exc:
        _logbook_fail(exc)
    finally:
        if p is not None:
            p.close()


@logbook_app.command("edit")
def logbook_edit_cmd(
    entry_id: str = typer.Argument(...),
    title: Optional[str] = typer.Option(None, "--title"),
    body: Optional[str] = typer.Option(None, "--body"),
    kind: Optional[str] = typer.Option(None, "--kind"),
    tags: Optional[str] = typer.Option(None, "--tags", help="Comma-separated tags"),
    link: list[str] = typer.Option([], "--link", help="Linked item id/path"),
    clear_links: bool = typer.Option(False, "--clear-links",
                                     help="Remove all links (including deleted items)"),
    at: Optional[str] = typer.Option(None, "--at"),
    user_id: Optional[str] = typer.Option(None, "--user"),
    expected_revision: Optional[int] = typer.Option(
        None, "--expected-revision",
        help="Fail if the entry revision differs (optimistic concurrency)"),
    expected_privacy_revision: Optional[int] = typer.Option(
        None, "--expected-privacy-revision",
        help="Privacy generation from logbook show/list (auto-read when omitted)"),
):
    """Update a logbook entry."""
    from .services import logbook as logbook_svc

    p = None
    try:
        if link and clear_links:
            raise ValueError("--link and --clear-links cannot be combined")
        p = _open()
        if link:
            existing_links = set(logbook_svc.get_entry(p, entry_id)["links"])

            def _resolve_link(value: str) -> str:
                try:
                    return _resolve(p, value)
                except typer.BadParameter:
                    if value.strip() in existing_links:
                        return value.strip()
                    raise
            links = [_resolve_link(x) for x in link]
        elif clear_links:
            links = []
        else:
            links = None
        _out({"entry": logbook_svc.update_entry(
            p, entry_id, title=title, body=body, kind=kind,
            tags=[x.strip() for x in tags.split(",") if x.strip()]
            if tags is not None else None,
            links=links, occurred_at=at, user_id=user_id,
            expected_revision=expected_revision,
            expected_privacy_revision=expected_privacy_revision)})
    except (ValueError, KeyError, PermissionError, ConflictError, OSError,
            sqlite3.DatabaseError, typer.BadParameter) as exc:
        _logbook_fail(exc)
    finally:
        if p is not None:
            p.close()


@logbook_app.command("delete")
def logbook_delete_cmd(entry_id: str = typer.Argument(...)):
    """Delete a logbook entry."""
    from .services import logbook as logbook_svc

    p = None
    try:
        p = _open()
        _out({"deleted": logbook_svc.delete_entry(p, entry_id)})
    except (ValueError, KeyError, PermissionError, ConflictError, OSError,
            sqlite3.DatabaseError) as exc:
        _logbook_fail(exc)
    finally:
        if p is not None:
            p.close()


@logbook_app.command("export")
def logbook_export_cmd(
    out: Path = typer.Option(..., "--out", "-o"),
    fmt: str = typer.Option("md", "--format", "-f", help="md | html | json | pdf"),
    search: Optional[str] = typer.Option(None, "--search"),
    tag: Optional[str] = typer.Option(None, "--tag"),
    link: Optional[str] = typer.Option(None, "--link", help="Linked item id"),
    kind: Optional[str] = typer.Option(None, "--kind"),
):
    """Export the logbook (read-only; never migrates)."""
    from .services import logbook as logbook_svc

    try:
        fileio.protect_project_output(_path(), out)
    except (ValueError, OSError) as exc:
        _logbook_fail(exc)
        return
    p = None
    result = None
    try:
        try:
            p = Project.open(_path(), readonly=True)
        except (ValueError, OSError) as exc:
            _logbook_fail(exc)
            return
        data, media, filename = logbook_svc.export_logbook(
            p, fmt, search=search, tag=tag, linked_item_id=link, kind=kind)
        result = (data, media, filename)
    except typer.Exit:
        raise
    except (ValueError, KeyError, OSError, sqlite3.DatabaseError) as exc:
        _logbook_fail(exc)
        return
    finally:
        if p is not None:
            p.close()
    try:
        fileio.atomic_write_bytes(out, result[0])
    except (OSError, ValueError) as exc:
        _logbook_fail(exc)
        return
    _out({"written": str(out), "format": fmt.lower(),
          "media_type": result[1], "filename": result[2],
          "bytes": len(result[0])})


users_app = typer.Typer(no_args_is_help=True, help="Profiles and user groups")
users_groups_app = typer.Typer(no_args_is_help=True, help="User groups")
users_app.add_typer(users_groups_app, name="groups")
app.add_typer(users_app, name="users")


def _user_ref(p, ref: str, *, follow_merged: bool = True,
              allow_disabled: bool = False):
    from .services import users as users_svc
    return users_svc.resolve_user_ref(
        p, ref, follow_merged=follow_merged,
        allow_disabled=allow_disabled)


@users_app.command("list")
def users_list_cmd(
    include_disabled: bool = typer.Option(False, "--all", help="Include disabled/merged"),
):
    """List profiles."""
    from .services import users as users_svc

    p = _open_readonly()
    try:
        _out({"users": users_svc.list_users(
            p, include_disabled=include_disabled,
            include_merged=include_disabled)})
    except (ValueError, KeyError, ConflictError, sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        p.close()


@users_app.command("add")
def users_add_cmd(
    name: str = typer.Argument(...),
    initials: Optional[str] = typer.Option(None, "--initials"),
    role: str = typer.Option("editor", "--role"),
    locale: str = typer.Option("", "--locale"),
    color: Optional[int] = typer.Option(None, "--color"),
):
    """Create a profile."""
    from .services import users as users_svc

    p = _open()
    try:
        _out({"user": users_svc.create_user(
            p, name, initials=initials, role=role, locale=locale,
            color_argb=color)})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        p.close()


@users_app.command("update")
def users_update_cmd(
    ref: str = typer.Argument(...),
    name: Optional[str] = typer.Option(None, "--name"),
    initials: Optional[str] = typer.Option(None, "--initials"),
    role: Optional[str] = typer.Option(None, "--role"),
    locale: Optional[str] = typer.Option(None, "--locale"),
    color: Optional[int] = typer.Option(None, "--color"),
):
    """Update a profile."""
    from .services import users as users_svc

    p = _open()
    try:
        user = _user_ref(p, ref, follow_merged=False, allow_disabled=True)
        _out({"user": users_svc.update_user(
            p, user["id"], name=name, initials=initials, role=role,
            locale=locale, color_argb=color)})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        p.close()


@users_app.command("disable")
def users_disable_cmd(ref: str = typer.Argument(...)):
    """Disable a profile (soft)."""
    from .services import users as users_svc

    p = _open()
    try:
        user = _user_ref(p, ref, follow_merged=False)
        _out({"user": users_svc.disable_user(p, user["id"])})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        p.close()


@users_app.command("enable")
def users_enable_cmd(ref: str = typer.Argument(...)):
    """Enable a disabled profile."""
    from .services import users as users_svc

    p = _open()
    try:
        user = _user_ref(p, ref, follow_merged=False, allow_disabled=True)
        _out({"user": users_svc.enable_user(p, user["id"])})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        p.close()


@users_app.command("merge")
def users_merge_cmd(source: str = typer.Argument(...),
                    target: str = typer.Argument(...)):
    """Merge source profile into target profile."""
    from .services import users as users_svc

    p = _open()
    try:
        src = _user_ref(p, source, follow_merged=False, allow_disabled=True)
        dst = _user_ref(p, target, follow_merged=False, allow_disabled=True)
        _out(users_svc.merge_profiles(p, src["id"], dst["id"]))
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        p.close()


@users_app.command("active")
def users_active_cmd(ref: Optional[str] = typer.Argument(None)):
    """Show or switch the active profile."""
    from .services import users as users_svc

    if ref is None:
        p = _open_readonly()
        try:
            _out({"active_user": users_svc.active_user(p)})
        finally:
            p.close()
        return
    p = _open()
    try:
        _out({"active_user": users_svc.set_active_user(p, ref)})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        p.close()


@users_app.command("switch")
def users_switch_cmd(ref: str = typer.Argument(...)):
    """Switch the active profile (alias of users active REF)."""
    from .services import users as users_svc

    p = _open()
    try:
        _out({"active_user": users_svc.set_active_user(p, ref)})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        p.close()


@users_app.command("current")
def users_current_cmd():
    """Show the current active profile."""
    from .services import users as users_svc

    p = _open_readonly()
    try:
        user = users_svc.active_user(p)
        _out({"user": user, "active_user": user,
              "actor_id": p.actor_id})
    except (ValueError, KeyError, ConflictError, sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        p.close()


@users_groups_app.command("list")
def users_groups_list_cmd():
    """List user groups."""
    from .services import users as users_svc

    p = _open_readonly()
    try:
        _out({"groups": users_svc.list_groups(p)})
    except (ValueError, KeyError, ConflictError, sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        p.close()


@users_groups_app.command("add")
def users_groups_add_cmd(
    name: str = typer.Argument(...),
    member: list[str] = typer.Option([], "--member", help="Member id/name (repeatable)"),
    description: str = typer.Option("", "--description"),
):
    """Create a user group."""
    from .services import users as users_svc

    p = _open()
    try:
        ids = [_user_ref(p, ref, follow_merged=False)["id"] for ref in member]
        _out({"group": users_svc.create_group(
            p, name, ids, description=description)})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        p.close()


@users_groups_app.command("show")
def users_groups_show_cmd(ref: str = typer.Argument(...)):
    """Resolve a group to its canonical active member ids."""
    from .services import users as users_svc

    p = _open_readonly()
    try:
        _out({"group": ref, "members": users_svc.resolve_group(p, ref)})
    except (ValueError, KeyError, ConflictError, sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        p.close()


@users_groups_app.command("set-members")
def users_groups_set_members_cmd(
    ref: str = typer.Argument(...),
    member: list[str] = typer.Option([], "--member", help="Member id/name"),
):
    """Replace a group's members."""
    from .services import users as users_svc

    p = _open()
    try:
        ids = [_user_ref(p, r, follow_merged=False)["id"] for r in member]
        group = next((g for g in users_svc.list_groups(p)
                      if g["id"] == ref
                      or g["name"].casefold() == ref.casefold()), None)
        if group is None:
            raise KeyError(f"group not found: {ref}")
        _out({"group": users_svc.set_group_members(p, group["id"], ids)})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        p.close()


@users_groups_app.command("delete")
def users_groups_delete_cmd(ref: str = typer.Argument(...)):
    """Delete a user group."""
    from .services import users as users_svc

    p = _open()
    try:
        group = next((g for g in users_svc.list_groups(p)
                      if g["id"] == ref
                      or g["name"].casefold() == ref.casefold()), None)
        if group is None:
            raise KeyError(f"group not found: {ref}")
        users_svc.delete_group(p, group["id"])
        _out({"deleted": True, "group_id": group["id"]})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        p.close()


case_app = typer.Typer(no_args_is_help=True, help="Cases, source bindings and attributes")
app.add_typer(case_app, name="case")


def _case_parse_range(raw: str) -> dict:
    """Parse --range START:END (character offsets, END exclusive)."""
    try:
        start_s, end_s = raw.split(":", 1)
        start = int(start_s)
        end = int(end_s)
    except (ValueError, AttributeError):
        raise ValueError("--range must be START:END with integer values")
    if start < 0 or end <= start:
        raise ValueError("--range must satisfy 0 <= START < END")
    return {"start_x": start, "length_x": end - start}


@case_app.command("sources")
def case_sources_cmd(
    case_ref: str = typer.Argument(..., help="Case id or path"),
    as_json: bool = typer.Option(False, "--json"),
):
    """List explicit and legacy source bindings for a case."""
    from .services import cases as cases_svc

    _maybe_json(as_json)
    p = None
    try:
        p = _open_readonly()
        cid = _resolve(p, case_ref)
        _out(cases_svc.list_source_links(p, cid))
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@case_app.command("link")
def case_link_cmd(
    case_ref: str = typer.Argument(..., help="Case id or path"),
    source_ref: list[str] = typer.Argument(..., help="Source/memo ids or paths"),
    kind: str = typer.Option("whole", "--kind", help="whole | span | row"),
    range_: list[str] = typer.Option([], "--range",
                                     help="Span range START:LENGTH (repeatable)"),
    row_: list[str] = typer.Option([], "--row", help="Row index (repeatable)"),
    created_by: Optional[str] = typer.Option(None, "--created-by"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Link sources/memos to a case explicitly (single undoable command).

    Example: qualix case link Ken Ken.txt --kind span --range 3:6
    """
    from .services import cases as cases_svc

    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        cid = _resolve(p, case_ref)
        sids = [_resolve(p, ref) for ref in source_ref]
        spans = [_case_parse_range(r) for r in range_] if range_ else None
        rows = None
        if kind == "row":
            try:
                rows = [{"start_y": int(v), "length_y": 1} for v in row_]
            except ValueError:
                raise ValueError("--row must be an integer index")
            if not rows:
                raise ValueError("--row is required for row links")
        result = cases_svc.link_sources(
            p, cid, sids, link_kind=kind, spans=spans, rows=rows,
            created_by=created_by)
        _out(result)
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@case_app.command("unlink")
def case_unlink_cmd(
    case_ref: str = typer.Argument(..., help="Case id or path"),
    source_ref: list[str] = typer.Argument(..., help="Source/memo ids or paths"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Remove explicit links from a case to these sources."""
    from .services import cases as cases_svc

    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        cid = _resolve(p, case_ref)
        sids = [_resolve(p, ref) for ref in source_ref]
        _out(cases_svc.unlink_sources(p, cid, source_ids=sids))
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@case_app.command("from-sources")
def case_from_sources_cmd(
    source_ref: list[str] = typer.Argument(..., help="Source ids or paths"),
    classification: Optional[str] = typer.Option(None, "--classification"),
    parent: Optional[str] = typer.Option(None, "--parent"),
    naming: str = typer.Option("source_name", "--naming",
                               help="source_name | source_title"),
    existing: str = typer.Option("skip", "--existing",
                                 help="skip | reuse | error"),
    created_by: Optional[str] = typer.Option(None, "--created-by"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Create one case per source and bind it explicitly."""
    from .services import cases as cases_svc

    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        sids = [_resolve(p, ref) for ref in source_ref]
        _out(cases_svc.create_cases_from_sources(
            p, sids,
            classification_id=_resolve(p, classification) if classification else None,
            parent_id=_resolve(p, parent) if parent else None,
            naming=naming, existing=existing, created_by=created_by))
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@case_app.command("backfill")
def case_backfill_cmd(
    dry_run: bool = typer.Option(False, "--dry-run"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Materialize legacy parent/relationship case bindings as explicit links."""
    from .services import cases as cases_svc

    _maybe_json(as_json)
    p = None
    try:
        p = _open_readonly() if dry_run else _open()
        _out(cases_svc.backfill_legacy_links(p, dry_run=dry_run))
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


# ---------------------------------------------------------------------------
# GAP-CASE-13: case / classification / attribute / sheet / comparison CLI
# ---------------------------------------------------------------------------

_ATTR_TYPE_ALIASES = {
    "text": DataType.TEXT, "string": DataType.TEXT, "str": DataType.TEXT,
    "integer": DataType.INTEGER, "int": DataType.INTEGER,
    "float": DataType.NUMBER, "number": DataType.NUMBER,
    "date": DataType.DATE,
    "boolean": DataType.BOOLEAN, "bool": DataType.BOOLEAN,
    "single_select": DataType.SINGLE_SELECT,
    "multi_select": DataType.MULTI_SELECT,
}

def _require_item(p: Project, item_id: str) -> dict[str, Any]:
    return dict(items_svc.require(p, item_id))


def _resolve_item(p: Project, ref: str) -> str:
    """Resolve an item id or hierarchical path (KeyError -> clean CLI error)."""
    item = items_svc.get(p, ref) or items_svc.find_by_path(p, ref)
    if item is None:
        raise KeyError(f"no such item: {ref}")
    return item["id"]


def _attr_type(raw: str) -> str:
    key = (raw or "").strip().lower()
    if key not in _ATTR_TYPE_ALIASES:
        raise ValueError(
            "unknown attribute type: " + raw + "; allowed: text, integer, "
            "float, number, date, boolean, single_select, multi_select")
    return _ATTR_TYPE_ALIASES[key]


def _maybe_json(as_json: bool) -> None:
    if as_json:
        _state["json"] = True


def _resolve_case(p: Project, ref: str) -> str:
    item = items_svc.get(p, ref) or items_svc.find_by_path(p, ref)
    if item is None:
        matches = [r for r in items_svc.list_by_type(p, ItemType.CASE)
                   if (r["name"] or "").casefold() == ref.strip().casefold()]
        if len(matches) == 1:
            item = matches[0]
        elif len(matches) > 1:
            raise ValueError(f"ambiguous case name: {ref}")
    if item is None:
        raise KeyError(f"case not found: {ref}")
    if item["type"] != ItemType.CASE:
        raise ValueError(f"item {ref} is not a case")
    return item["id"]


def _resolve_classification(p: Project, ref: str) -> str:
    item = items_svc.get(p, ref) or items_svc.find_by_path(p, ref)
    if item is None:
        matches = [r for r in items_svc.list_by_type(p, ItemType.CLASSIFICATION)
                   if (r["name"] or "").casefold() == ref.strip().casefold()]
        if len(matches) == 1:
            item = matches[0]
        elif len(matches) > 1:
            raise ValueError(f"ambiguous classification name: {ref}")
    if item is None:
        raise KeyError(f"classification not found: {ref}")
    if item["type"] != ItemType.CLASSIFICATION:
        raise ValueError(f"item {ref} is not a classification")
    return item["id"]


def _resolve_attribute(p: Project, ref: str,
                       classification_id: str | None = None) -> str:
    attr = cases_svc.get_attribute(p, ref)
    if attr is not None and (classification_id is None
                             or attr["classification_id"] == classification_id):
        return attr["id"]
    if classification_id is not None:
        attrs = cases_svc.list_attributes(p, classification_id)
    else:
        attrs = [dict(r) for r in p.query(
            "SELECT * FROM attributes ORDER BY name, id")]
    needle = ref.strip().casefold()
    if needle.startswith("attributes/") or "/" in needle:
        # Allow "Classification/Attribute" paths.
        tail = ref.replace("\\", "/").rsplit("/", 1)[-1].strip().casefold()
    else:
        tail = needle
    exact = [a for a in attrs if (a["name"] or "").casefold() == tail]
    if len(exact) == 1:
        return exact[0]["id"]
    if len(exact) > 1:
        raise ValueError(f"ambiguous attribute name: {ref}")
    by_key = [a for a in attrs
              if any(o["value_key"] and o["value_key"].casefold() == tail
                     for o in p.query(
                         "SELECT value_key FROM attribute_options "
                         "WHERE attribute_id = ?", (a["id"],)))]
    if len(by_key) == 1:
        return by_key[0]["id"]
    raise KeyError(f"attribute not found: {ref}")


def _attr_for_set(p: Project, case_id: str, ref: str,
                  classification_id: str | None = None) -> str:
    """Resolve an attribute for a case, preferring its own classifications."""
    if classification_id is not None:
        return _resolve_attribute(p, ref, classification_id)
    try:
        return _resolve_attribute(p, ref)
    except ValueError:
        # Ambiguous across classifications: narrow to the case's memberships.
        cls_ids = [r["classification_id"] for r in p.query(
            "SELECT classification_id FROM classifications_members "
            "WHERE item_id = ?", (case_id,))]
        narrow = [_resolve_attribute(p, ref, cid) for cid in cls_ids
                  if any((a["name"] or "").casefold() == ref.strip().casefold()
                         for a in cases_svc.list_attributes(p, cid))]
        unique = list(dict.fromkeys(narrow))
        if len(unique) == 1:
            return unique[0]
        raise


def _parse_attr_value(attr: dict[str, Any], raw: str) -> Any:
    dt = attr["data_type"]
    if dt == DataType.INTEGER:
        text_int = raw.strip()
        if not re.fullmatch(r"[+-]?\d+", text_int):
            raise ValueError(f"invalid integer attribute value: {raw!r}")
        return int(text_int)
    if dt == DataType.NUMBER:
        text = raw.strip()
        try:
            number = float(text)
        except ValueError:
            raise ValueError(f"invalid number attribute value: {raw!r}")
        if not math.isfinite(number):
            raise ValueError(f"invalid number attribute value: {raw!r}")
        return number
    if dt == DataType.BOOLEAN:
        low = raw.strip().lower()
        if low in ("true", "1", "yes", "y"):
            return True
        if low in ("false", "0", "no", "n"):
            return False
        raise ValueError(f"invalid boolean attribute value: {raw!r}")
    if dt == DataType.DATE:
        text = raw.strip()
        try:
            datetime.strptime(text, "%Y-%m-%d")
        except ValueError:
            raise ValueError(
                f"invalid date attribute value {raw!r}; expected YYYY-MM-DD")
        return text
    return raw


def _raw_row_value(dt: str, row: dict[str, Any]) -> Any:
    if dt == DataType.INTEGER:
        return row.get("value_text")
    if dt == DataType.NUMBER:
        return row.get("value_number")
    if dt == DataType.DATE:
        return row.get("value_date")
    if dt == DataType.BOOLEAN:
        return bool(row.get("value_bool"))
    return row.get("value_text")


def _clear_attr(p: Project, attribute_id: str, item_id: str) -> int:
    ordinals = [int(r["ordinal"]) for r in p.query(
        "SELECT DISTINCT ordinal FROM attribute_values "
        "WHERE attribute_id = ? AND item_id = ? ORDER BY ordinal",
        (attribute_id, item_id))]
    if not ordinals:
        return 0
    from .services import audit as audit_svc
    cleared = 0
    # One journal command per clear so one undo restores every value, even
    # for multi-select attributes with several ordinals.  Nested inside an
    # outer command group (set/merge) it folds into that group's command.
    with p.transaction():
        with audit_svc.command_group(
                p, "case.clear_value", target_id=item_id):
            for ordinal in ordinals:
                cleared += int(cases_svc.clear_value(
                    p, attribute_id, item_id, ordinal=ordinal).get("cleared", 0))
    return cleared


def _apply_attribute_value(p: Project, case_id: str, attribute_id: str,
                           raw: str, *, add: bool = False) -> list[dict[str, Any]]:
    attr = cases_svc.get_attribute(p, attribute_id)
    if attr is None:
        raise KeyError(f"attribute not found: {attribute_id}")
    if add and attr["data_type"] != DataType.MULTI_SELECT:
        raise ValueError("--add is only valid for multi_select attributes")
    out: list[dict[str, Any]] = []
    from .services import audit as audit_svc
    # Atomic + single-undo: clear and set are recorded in one command group so
    # one undo restores the previous value(s); a validation error rolls the
    # whole write back.
    with p.transaction():
        with audit_svc.command_group(p, "case.set_value", target_id=case_id):
            return _apply_attribute_value_tx(p, attr, case_id, attribute_id,
                                             raw, add=add, out=out)


def _apply_attribute_value_tx(p: Project, attr: dict[str, Any], case_id: str,
                              attribute_id: str, raw: str, *, add: bool,
                              out: list[dict[str, Any]]) -> list[dict[str, Any]]:
        def _prov_key(rec: dict[str, Any]) -> tuple:
            vt = rec.get("value_text")
            if vt is not None:
                return ("t", unicodedata.normalize(
                    "NFC", str(vt)).strip().casefold())
            return ("v", rec.get("value_number"), rec.get("value_date"),
                    rec.get("value_bool"))

        old_rows = [
            dict(r) for r in p.query(
                "SELECT id, value_text, value_number, value_date, value_bool "
                "FROM attribute_values WHERE attribute_id = ? AND item_id = ? "
                "ORDER BY ordinal, id", (attribute_id, case_id))]

        def _carry_provenance(union_all: bool = False) -> None:
            if not old_rows:
                return
            by_key: dict[tuple, list[str]] = {}
            all_old_ids = [str(old["id"]) for old in old_rows]
            for old in old_rows:
                by_key.setdefault(_prov_key(old), []).append(old["id"])
            for new in out:
                old_ids = all_old_ids if union_all                     else by_key.get(_prov_key(new))
                if old_ids:
                    cases_svc.copy_value_provenance(
                        p, old_ids, [new.get("id")], item_id=case_id)

        if attr["data_type"] == DataType.MULTI_SELECT:
            labels = [t.strip() for t in raw.split("|") if t.strip()]
            if not labels:
                raise ValueError("multi_select value must not be empty")
            existing = [v for v in cases_svc.values_for_item(p, case_id)
                        if v["attribute_id"] == attribute_id]
            existing_labels = {
                cases_svc._norm_option(cases_svc.value_as_display(v))
                for v in existing}
            # Append after the highest stored ordinal: option removal can
            # leave ordinal gaps, so len(existing) would overwrite a survivor.
            start = (max((int(v.get("ordinal") or 0) for v in existing),
                         default=-1) + 1) if add else 0
            if not add:
                existing_labels = set()
                _clear_attr(p, attribute_id, case_id)
            pos = start
            for label in labels:
                norm_label = cases_svc._norm_option(label)
                if norm_label in existing_labels:
                    continue
                existing_labels.add(norm_label)
                out.append(cases_svc.set_value(
                    p, attribute_id, case_id, label, ordinal=pos))
                pos += 1
            # Replacement maps provenance per value key (merged multi-select
            # selections from different respondents); appended selections
            # inherit the existing row provenance.
            _carry_provenance(union_all=add)
            return out
        value = _parse_attr_value(attr, raw)
        _clear_attr(p, attribute_id, case_id)
        out.append(cases_svc.set_value(
            p, attribute_id, case_id, value, ordinal=0))
        _carry_provenance(union_all=True)
        return out


def _case_value_dicts(p: Project, case_id: str) -> list[dict[str, Any]]:
    return [{
        "attribute_id": v["attribute_id"],
        "attribute": v["attribute_name"],
        "data_type": v["data_type"],
        "value": cases_svc.value_as_display(v),
        "classification_id": v["classification_id"],
    } for v in cases_svc.values_for_item(p, case_id)]


def _set_item_description(p: Project, item_id: str, description: str) -> None:
    from .db import utcnow as _utcnow
    from .services import audit as audit_svc

    before = [dict(p.query_one("SELECT * FROM items WHERE id = ?", (item_id,)))]
    p.execute("UPDATE items SET description = ?, modified_at = ? WHERE id = ?",
              (description, _utcnow(), item_id))
    after = [dict(p.query_one("SELECT * FROM items WHERE id = ?", (item_id,)))]
    audit_svc.record_command(
        p, "item.update", event_type="item.updated", item_id=item_id,
        detail={"field": "description"},
        forward={"op": "restore_rows", "table": "items", "rows": after},
        inverse={"op": "restore_rows", "table": "items", "rows": before},
    )
    p.commit()


@case_app.command("list")
def case_list_cmd(
    search: Optional[str] = typer.Option(None, "--search"),
    classification: Optional[str] = typer.Option(None, "--classification"),
    attribute: list[str] = typer.Option([], "--attribute",
                                        help="Filter ATTR=VALUE (repeatable, AND)"),
    has_sources: bool = typer.Option(False, "--has-sources"),
    sort: str = typer.Option("name", "--sort", help="name | sources | refs"),
    as_json: bool = typer.Option(False, "--json"),
):
    """List cases with values and source links.

    Example: qualix case list --attribute "Age Group=50-59" --json
    """
    _maybe_json(as_json)
    if sort not in ("name", "sources", "refs"):
        _fail(ValueError("sort must be one of: name, sources, refs"))
        return
    p = None
    try:
        p = _open_readonly()
        cls_id = _resolve_classification(p, classification) if classification else None
        member_ids: set[str] | None = None
        if cls_id is not None:
            member_ids = {r["item_id"] for r in p.query(
                "SELECT item_id FROM classifications_members "
                "WHERE classification_id = ?", (cls_id,))}
        filters: list[tuple[str, str]] = []
        for expr in attribute:
            if "=" not in expr:
                raise ValueError("--attribute must be ATTR=VALUE")
            name, value = expr.split("=", 1)
            if not name.strip():
                raise ValueError("--attribute must be ATTR=VALUE")
            filters.append((name.strip(), value.strip()))
        out: list[dict[str, Any]] = []
        for item in items_svc.list_by_type(p, ItemType.CASE):
            cid = item["id"]
            if member_ids is not None and cid not in member_ids:
                continue
            values = _case_value_dicts(p, cid)
            props = item.get("props") if isinstance(item.get("props"), dict) else {}
            alias = props.get("alias") or ""
            if search:
                q = search.strip().casefold()
                hay = " ".join([item["name"] or "", alias,
                                item.get("description") or ""]).casefold()
                if q not in hay:
                    continue
            matched_filters = True
            for name, want in filters:
                needle = want.casefold()
                hit = False
                for v in values:
                    if (v["attribute"].casefold() == name.casefold()
                            or v["attribute_id"] == name):
                        if (v["value"] or "").casefold() == needle:
                            hit = True
                            break
                if not hit:
                    matched_filters = False
                    break
            if not matched_filters:
                continue
            links = cases_svc.list_source_links(p, cid)
            eff = links["effective_sources"]
            if has_sources and not eff:
                continue
            refs = int(p.scalar(
                "SELECT COUNT(*) FROM coding_references WHERE code_id = ?",
                (cid,)) or 0)
            out.append({
                "id": cid, "item_id": cid, "name": item["name"],
                "alias": alias, "description": item.get("description") or "",
                "path": item.get("hierarchical_name") or item["name"],
                "parent_id": item.get("parent_id"),
                "values": values,
                "source_count": len(eff), "sources": eff,
                "reference_count": refs,
            })
        if sort == "sources":
            out.sort(key=lambda c: (-c["source_count"], (c["name"] or "").casefold()))
        elif sort == "refs":
            out.sort(key=lambda c: (-c["reference_count"], (c["name"] or "").casefold()))
        else:
            out.sort(key=lambda c: (c["name"] or "").casefold())
        result = {"total": len(out), "cases": out}
        if _state["json"]:
            _out(result)
        else:
            for c in out:
                line = f"{c['id']}  {c['name']}  sources={c['source_count']} refs={c['reference_count']}"
                if c["values"]:
                    line += "  " + ", ".join(
                        f"{v['attribute']}={v['value']}" for v in c["values"])
                print(line)
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@case_app.command("show")
def case_show_cmd(
    case_ref: str = typer.Argument(..., help="Case id, path or unique name"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Show one case with attribute values, classifications and source links.

    Example: qualix case show Ken --json
    """
    _maybe_json(as_json)
    p = None
    try:
        p = _open_readonly()
        cid = _resolve_case(p, case_ref)
        item = _require_item(p, cid)
        props = item.get("props") if isinstance(item.get("props"), dict) else {}
        links = cases_svc.list_source_links(p, cid)
        result = {
            "id": cid, "item_id": cid, "name": item["name"],
            "alias": props.get("alias") or "",
            "description": item.get("description") or "",
            "path": item.get("hierarchical_name") or item["name"],
            "parent_id": item.get("parent_id"),
            "created_at": item.get("created_at"),
            "modified_at": item.get("modified_at"),
            "values": _case_value_dicts(p, cid),
            "classifications": [
                {"id": r["classification_id"], "name": r["name"] or ""}
                for r in p.query(
                    "SELECT m.classification_id, i.name FROM classifications_members m "
                    "JOIN items i ON i.id = m.classification_id WHERE m.item_id = ? "
                    "ORDER BY i.name", (cid,))],
            "links": {
                "explicit_count": links["explicit_count"],
                "legacy_count": links["legacy_count"],
                "effective_sources": links["effective_sources"],
            },
        }
        if _state["json"]:
            _out(result)
        else:
            print(f"{result['name']}  ({result['id']})")
            for v in result["values"]:
                print(f"  {v['attribute']}: {v['value']}")
            print(f"  linked sources: {len(result['links']['effective_sources'])}")
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@case_app.command("create")
def case_create_cmd(
    name: str = typer.Argument(..., help="Case name"),
    parent: Optional[str] = typer.Option(None, "--parent", help="Parent folder/case path"),
    alias: Optional[str] = typer.Option(None, "--alias"),
    description: Optional[str] = typer.Option(None, "--description"),
    classification: Optional[str] = typer.Option(None, "--classification"),
    set_: list[str] = typer.Option([], "--set", help="ATTR=VALUE (repeatable)"),
    created_by: Optional[str] = typer.Option(None, "--created-by"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Create a case, optionally assign a classification and set attributes.

    Example: qualix case create Ken --classification Participant --set "Community=Fishing"
    """
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        from .db import new_id as _new_id
        from .services import audit as audit_svc
        parent_id = _resolve_item(p, parent) if parent else None
        cls_id = _resolve_classification(p, classification) if classification else None
        cid = _new_id()
        # One atomic, single-undo command: a failure (unknown attribute,
        # invalid option, bad --set) leaves no partially created case.
        with p.transaction():
            with audit_svc.command_group(p, "case.create", target_id=cid):
                cases_svc.create_case(
                    p, name, parent_id=parent_id,
                    description=description if description is not None else "",
                    alias=alias, created_by=created_by, item_id=cid)
                if cls_id is not None:
                    cases_svc.assign(p, cls_id, cid)
                for expr in set_:
                    if "=" not in expr:
                        raise ValueError("--set must be ATTR=VALUE")
                    attr_ref, raw = expr.split("=", 1)
                    attr_id = _attr_for_set(p, cid, attr_ref.strip(), cls_id)
                    _apply_attribute_value(p, cid, attr_id, raw)
        fresh = _require_item(p, cid)
        props = fresh.get("props") if isinstance(fresh.get("props"), dict) else {}
        result = {
            "id": cid, "item_id": cid, "name": fresh["name"],
            "alias": props.get("alias") or "",
            "description": fresh.get("description") or "",
            "parent_id": fresh.get("parent_id"),
            "classification_id": cls_id,
            "values": _case_value_dicts(p, cid),
        }
        _out(result)
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@case_app.command("update")
def case_update_cmd(
    case_ref: str = typer.Argument(..., help="Case id, path or unique name"),
    name: Optional[str] = typer.Option(None, "--name"),
    alias: Optional[str] = typer.Option(None, "--alias"),
    description: Optional[str] = typer.Option(None, "--description"),
    parent: Optional[str] = typer.Option(None, "--parent"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Update a case's name, alias, description or parent."""
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        cid = _resolve_case(p, case_ref)
        kwargs: dict[str, Any] = {}
        if name is not None:
            kwargs["name"] = name
        if alias is not None:
            kwargs["alias"] = alias
        if description is not None:
            kwargs["description"] = description
        if parent is not None:
            kwargs["parent_id"] = _resolve_item(p, parent)
        if not kwargs:
            raise ValueError("at least one of --name/--alias/--description/--parent is required")
        case = cases_svc.update_case(p, cid, **kwargs)
        props = case.get("props") if isinstance(case.get("props"), dict) else {}
        _out({"id": case["id"], "item_id": case["id"], "name": case["name"],
              "alias": props.get("alias") or "",
              "description": case.get("description") or "",
              "parent_id": case.get("parent_id")})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


def _delete_confirmation(prev: dict[str, Any], dry_run: bool, yes: bool) -> bool:
    """Return True when deletion should proceed, or exit per CLI policy."""
    blockers = prev.get("blockers") or []
    if dry_run:
        _out({**prev, "dry_run": True})
        return False
    if blockers:
        raise ConflictError(
            "deletion is blocked: " + ", ".join(str(b) for b in blockers))
    if not yes:
        if _state["json"]:
            payload = {**prev, "applied": False, "requires_yes": True,
                       "error": "re-run with --yes to delete",
                       "error_type": "confirmation_required"}
            print(json.dumps(payload, ensure_ascii=False, indent=1))
        else:
            _out(prev)
            print("error: re-run with --yes to delete", file=sys.stderr)
        raise typer.Exit(code=1)
    return True


@case_app.command("delete")
def case_delete_cmd(
    case_ref: str = typer.Argument(..., help="Case id, path or unique name"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    yes: bool = typer.Option(False, "--yes", help="Confirm destructive deletion"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Delete a case subtree after previewing counts and blockers.

    Example: qualix case delete Ken --dry-run
    """
    _maybe_json(as_json)
    p = None
    try:
        p = _open_readonly() if dry_run else _open()
        cid = _resolve_case(p, case_ref)
        prev = cases_svc.delete_preview(p, cid)
        if not _delete_confirmation(prev, dry_run, yes):
            return
        items_svc.delete(p, cid)
        _out({"deleted": True, "id": cid, "counts": prev["counts"]})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@case_app.command("set")
def case_set_cmd(
    case_ref: str = typer.Argument(..., help="Case id, path or unique name"),
    attribute: str = typer.Argument(..., help="Attribute id, name or classification/name"),
    value: Optional[str] = typer.Argument(None, help="Value (omit with --clear)"),
    add: bool = typer.Option(False, "--add", help="Append to multi-select values"),
    clear: bool = typer.Option(False, "--clear", help="Remove stored value(s)"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Set, append (--add) or clear (--clear) an attribute value on a case.

    Example: qualix case set Ken "Community" "Fishing"
    """
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        cid = _resolve_case(p, case_ref)
        attr_id = _attr_for_set(p, cid, attribute)
        attr = cases_svc.get_attribute(p, attr_id)
        if attr is None:
            raise KeyError(f"attribute not found: {attribute}")
        if clear:
            cleared = _clear_attr(p, attr_id, cid)
            _out({"id": cid, "attribute_id": attr_id, "cleared": cleared,
                  "values": _case_value_dicts(p, cid)})
            return
        if value is None:
            raise ValueError("VALUE is required unless --clear is used")
        created = _apply_attribute_value(p, cid, attr_id, value, add=add)
        _out({"id": cid, "attribute_id": attr_id,
              "values_written": len(created),
              "value": [cases_svc.value_as_display(v) for v in created],
              "attribute_values": _case_value_dicts(p, cid)})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@case_app.command("clear")
def case_clear_cmd(
    case_ref: str = typer.Argument(..., help="Case id, path or unique name"),
    attribute: str = typer.Argument(..., help="Attribute id or name"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Remove all stored values for an attribute on a case."""
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        cid = _resolve_case(p, case_ref)
        attr_id = _attr_for_set(p, cid, attribute)
        cleared = _clear_attr(p, attr_id, cid)
        _out({"id": cid, "attribute_id": attr_id, "cleared": cleared})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()



def _case_code_attachment_ok(mapping: dict[str, Any], source_id: str, *,
                             span: tuple[int, int] | None = None,
                             row: int | None = None,
                             col: int | None = None,
                             project: Any = None,
                             info: dict[str, Any] | None = None
                             ) -> tuple[bool, str | None]:
    atts = [a for a in mapping.get("attachments") or []
            if a.get("source_id") == source_id]
    if not atts:
        return False, "source is not linked to this case"
    region_match: str | None = None
    region_start = 0
    for att in atts:
        kind = att.get("kind")
        if kind == "whole":
            return True, None
        ranges = att.get("ranges") or []
        if span is not None:
            if kind == "row":
                continue
            s, length = span
            for rg in ranges:
                if rg.get("start_y") is not None:
                    continue
                rid = rg.get("region_id")
                if rid and project is not None:
                    reg = project.query_one(
                        "SELECT start_x, length_x FROM regions WHERE id = ?",
                        (rid,))
                    if reg is not None:
                        rs = int(reg["start_x"] or 0)
                        rl = int(reg["length_x"] or 0)
                        if rl > 0:
                            # Imported region-bound evidence uses source-text
                            # bounds for the request and region-local offsets
                            # for the stored reference.
                            if not (rs <= s and s + length <= rs + rl):
                                continue
                            # A narrower region-bound attachment still caps
                            # the allowed passage (imported case-target refs
                            # store region-local offsets).
                            a = int(rg.get("start") or 0)
                            al = int(rg.get("length") or 0)
                            if al > 0:
                                if att.get("origin") == "case_ref":
                                    local_start = s - rs
                                    if not (local_start < a + al
                                            and a < local_start + length):
                                        continue
                                elif not (s < a + al and a < s + length):
                                    continue
                            if region_match is None:
                                region_match = rid
                                region_start = rs
                            continue
                a = int(rg.get("start") or 0)
                al = int(rg.get("length") or 0)
                if not (al <= 0 or (s < a + al and a < s + length)):
                    continue
                if rid:
                    if region_match is None:
                        region_match = rid
                        region_start = 0
                    continue
                return True, None
        else:
            if kind != "row":
                continue
            assert row is not None
            for rg in ranges:
                if rg.get("start_y") is None:
                    continue
                a_sy = int(rg.get("start_y") or 0)
                a_ly = int(rg.get("length_y") or 0)
                if not (row < a_sy + a_ly and a_sy < row + 1):
                    continue
                a_sz = rg.get("start_z")
                if a_sz is not None and col is not None:
                    a_lz = int(rg.get("length_z") or 0) or 1
                    if not (col < int(a_sz) + a_lz and int(a_sz) < col + 1):
                        continue
                rid = rg.get("region_id")
                if rid:
                    if region_match is None:
                        region_match = rid
                        region_start = 0
                    continue
                return True, None
    if region_match is not None:
        if info is not None:
            info["region_id"] = region_match
            info["region_start_x"] = region_start
        return True, None
    return False, "passage is not attached to this case"


@case_app.command("code")
def case_code_cmd(
    case_ref: str = typer.Argument(..., help="Case id, path or unique name"),
    code_ref: str = typer.Argument(..., help="Code id, name or path"),
    source: str = typer.Option(..., "--source", help="Source id or path"),
    range_: Optional[str] = typer.Option(None, "--range", help="Character range START:END"),
    whole: bool = typer.Option(False, "--whole", help="Code the whole source text"),
    row: Optional[int] = typer.Option(None, "--row", help="Dataset row index"),
    col: Optional[int] = typer.Option(None, "--col", help="Dataset column index with --row"),
    created_by: Optional[str] = typer.Option(None, "--created-by"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Code a passage of a source in the context of a case.

    Example: qualix case code Ken Quota --source Ken.txt --range 15:35
    """
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        cid = _resolve_case(p, case_ref)
        code_id = _resolve_item(p, code_ref)
        code = _require_item(p, code_id)
        if code["type"] != ItemType.CODE:
            raise ValueError(f"item {code_ref} is not a code")
        source_id = _resolve_item(p, source)
        src = _require_item(p, source_id)
        if src["type"] != ItemType.SOURCE:
            raise ValueError(f"item {source} is not a source")
        modes = sum([bool(range_), bool(whole), row is not None])
        if modes != 1:
            raise ValueError("provide exactly one of --range, --whole or --row")
        kwargs: dict[str, Any] = {}
        check_span: tuple[int, int] | None = None
        if whole:
            start_x, length_x = 0, len(sources_svc.get_text(p, source_id))
            if length_x <= 0:
                raise ValueError("source has no text to code")
            check_span = (0, length_x)
        elif range_:
            try:
                start_s, end_s = range_.split(":", 1)
                start_x, end_x = int(start_s), int(end_s)
            except (ValueError, AttributeError):
                raise ValueError("--range must be START:END with integer values")
            if start_x < 0 or end_x <= start_x:
                raise ValueError("--range must satisfy 0 <= START < END")
            length_x = end_x - start_x
            check_span = (start_x, length_x)
        else:
            if col is not None and row is None:
                raise ValueError("--col requires --row")
            if int(row) < 0:
                raise ValueError("--row must be a non-negative integer")
            bounds = cases_svc._dataset_bounds(p, source_id)
            rc = bounds.get("row_count")
            if rc is not None and int(row) >= int(rc):
                raise ValueError(
                    f"row index out of range: {row} (dataset has {rc} row(s))")
            if col is not None:
                if int(col) < 0:
                    raise ValueError("--col must be a non-negative integer")
                cc = bounds.get("column_count")
                if cc is not None and int(col) >= int(cc):
                    raise ValueError(
                        f"column index out of range: {col} "
                        f"(dataset has {cc} column(s))")
            start_x, length_x = 0, 1
            kwargs = {"ref_type": "rows", "start_y": int(row),
                      "length_y": 1, "start_z": col}
            # Per-response datasets store evidence on generated response
            # sources; resolve the anchor row coordinate to its response.
            row_source = cases_svc.dataset_row_source(p, source_id, int(row))
            if row_source:
                source_id = row_source
        # Case-context coding must not attribute evidence from material that
        # belongs exclusively to another case: the requested passage/row has
        # to overlap one of THIS case's attachment ranges.
        mapping = cases_svc.attachment_map(p, [cid])[cid]
        region_info: dict[str, Any] = {}
        allowed, reason = _case_code_attachment_ok(
            mapping, source_id, span=check_span,
            row=int(row) if row is not None else None,
            col=int(col) if col is not None else None,
            project=p, info=region_info)
        if not allowed:
            raise ValueError(reason or "passage is not attached to this case")
        if region_info.get("region_id"):
            kwargs["region_id"] = region_info["region_id"]
            if kwargs.get("ref_type") != "rows":
                # Region references store region-local character offsets.
                start_x = start_x - int(region_info.get("region_start_x") or 0)
        result = coding_svc.assign_reference(
            p, code_id, source_id, start_x, length_x,
            created_by=created_by, **kwargs)
        ref = result["reference"]
        _out({"id": ref["id"], "reference": ref, "case_id": cid,
              "code_id": code_id, "source_id": source_id,
              "created": result["created"], "duplicate": result["duplicate"]})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


def _link_sig(row: dict[str, Any]) -> tuple:
    return (row.get("source_id"), row.get("link_kind"), row.get("start_x"),
            row.get("length_x"), row.get("start_y"), row.get("length_y"),
            row.get("start_z"), row.get("length_z"))


def _copy_links_from_rows(p: Project, target_id: str,
                          link_rows: list[dict[str, Any]],
                          existing_sigs: set[tuple]) -> int:
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in link_rows:
        sig = _link_sig(r)
        if sig in existing_sigs:
            continue
        existing_sigs.add(sig)
        grouped.setdefault((r["source_id"], r["link_kind"]), []).append(r)
    moved = 0
    for (sid, kind), rows in grouped.items():
        if kind == "whole":
            res = cases_svc.link_sources(p, target_id, [sid], link_kind="whole")
        elif kind == "span":
            spans = [{"start_x": r["start_x"], "length_x": r["length_x"]}
                     for r in rows]
            res = cases_svc.link_sources(
                p, target_id, [sid], link_kind="span", spans=spans)
        else:
            rws = [{"start_y": r["start_y"], "length_y": r["length_y"],
                    "start_z": r["start_z"], "length_z": r["length_z"]}
                   for r in rows]
            res = cases_svc.link_sources(
                p, target_id, [sid], link_kind="row", rows=rws)
        moved += int(res.get("created", 0))
    return moved


def _framework_summary_blockers(p: Project, source_ids: list[str],
                                target_id: str) -> list[str]:
    """Block merges whose combined framework summaries would exceed the cap."""
    from .services import framework as framework_svc

    max_chars = int(getattr(framework_svc, "FRAMEWORK_SUMMARY_MAX_CHARS", 20000))
    blockers: list[str] = []
    target_name = _require_item(p, target_id)["name"]
    target_texts = {r["col_item_id"]: (r["summary"] or "") for r in p.query(
        "SELECT col_item_id, summary FROM framework_summaries "
        "WHERE row_item_id = ?", (target_id,))}
    for sid in source_ids:
        source_name = _require_item(p, sid)["name"]
        for row in p.query(
                "SELECT col_item_id, summary FROM framework_summaries "
                "WHERE row_item_id = ? ORDER BY col_item_id", (sid,)):
            base = target_texts.get(row["col_item_id"], "")
            src_text = row["summary"] or ""
            if base.strip():
                header = f"\n\n[Merged from “{source_name}”]\n"
                combined = base + header + src_text
                if len(combined) > max_chars:
                    blockers.append(
                        f"framework_summary_too_long: merging “{source_name}” "
                        f"into “{target_name}” would exceed {max_chars} "
                        "characters in one cell; shorten the summaries first")
                    continue
                target_texts[row["col_item_id"]] = combined
            else:
                target_texts[row["col_item_id"]] = src_text
    return blockers


def _merge_framework_rows(p: Project, source_id: str, target_id: str,
                          source_name: str, policy: str) -> dict[str, int]:
    """Rewrite framework matrix rows/summaries for a merged source case.

    Both policies dedupe the row list (the source case item is deleted, so a
    dangling row id cannot remain) and preserve every cell summary: source
    summaries move to the target cell, or are appended under a
    "[Merged from “name”]" header when the target cell already has text.
    Summary links follow their text: moved links keep their offsets, links in
    an appended block are shifted by the prefix length and dropped (counted)
    if their stored quote no longer matches the combined summary.
    """
    from .db import utcnow as _utcnow
    from .services import audit as audit_svc
    from .services import framework as framework_svc

    now = _utcnow()
    stats = {"matrices": 0, "summaries_moved": 0, "summaries_combined": 0,
             "links_shifted": 0, "links_dropped": 0}
    max_chars = int(getattr(framework_svc, "FRAMEWORK_SUMMARY_MAX_CHARS", 20000))

    def merge_cell(col_id: str) -> str | None:
        src = p.query_one(
            "SELECT * FROM framework_summaries WHERE row_item_id = ? AND col_item_id = ?",
            (source_id, col_id))
        if src is None:
            return None
        tgt = p.query_one(
            "SELECT * FROM framework_summaries WHERE row_item_id = ? AND col_item_id = ?",
            (target_id, col_id))
        if tgt is None or not (tgt["summary"] or "").strip():
            src_links = [dict(r) for r in p.query(
                "SELECT * FROM framework_summary_links "
                "WHERE row_item_id = ? AND col_item_id = ? ORDER BY id",
                (source_id, col_id))]
            if tgt is not None:
                p.execute(
                    "DELETE FROM framework_summaries WHERE row_item_id = ? AND col_item_id = ?",
                    (target_id, col_id))
            # framework_summary_links has a composite FK to the summary row, so
            # links cannot be updated to a key that does not exist yet (nor
            # left pointing at a key being renamed): delete them, move the
            # summary row, then re-insert the links at the destination.
            for link in src_links:
                p.execute("DELETE FROM framework_summary_links WHERE id = ?",
                          (link["id"],))
            # Allocate a revision above every historical revision of both the
            # source and target cell so stale drafts (including revisions
            # from a previously cleared target summary) cannot overwrite it.
            base_rev = max(int(src["revision"] or 0),
                           int(tgt["revision"] or 0) if tgt is not None else 0)
            next_rev = getattr(framework_svc, "_next_summary_revision", None)
            new_rev = (next_rev(p, target_id, col_id, base_rev)
                       if callable(next_rev) else base_rev + 1)
            p.execute(
                "UPDATE framework_summaries SET row_item_id = ?, "
                "revision = ?, updated_at = ? "
                "WHERE row_item_id = ? AND col_item_id = ?",
                (target_id, new_rev, now, source_id, col_id))
            for link in src_links:
                moved = dict(link)
                moved["row_item_id"] = target_id
                cols = list(moved.keys())
                p.execute(
                    f"INSERT INTO framework_summary_links "
                    f"({','.join(cols)}) VALUES "
                    f"({','.join('?' for _ in cols)})",
                    [moved[c] for c in cols])
            return "moved"
        header = f"\n\n[Merged from “{source_name}”]\n"
        base = tgt["summary"] or ""
        src_text = src["summary"] or ""
        combined = base + header + src_text
        if len(combined) > max_chars:
            raise ConflictError(
                f"framework_summary_too_long: merging “{source_name}” would "
                f"exceed {max_chars} characters in one cell; shorten the "
                "summaries first")
        insert_at = len(base) + len(header)
        base_rev = max(int(tgt["revision"] or 0),
                       int(src["revision"] or 0))
        next_rev = getattr(framework_svc, "_next_summary_revision", None)
        new_rev = (next_rev(p, target_id, col_id, base_rev)
                   if callable(next_rev) else base_rev + 1)
        p.execute(
            "UPDATE framework_summaries SET summary = ?, char_count = ?, "
            "revision = ?, updated_at = ? "
            "WHERE row_item_id = ? AND col_item_id = ?",
            (combined, len(combined), new_rev, now, target_id, col_id))
        links = [dict(r) for r in p.query(
            "SELECT * FROM framework_summary_links "
            "WHERE row_item_id = ? AND col_item_id = ? ORDER BY id",
            (source_id, col_id))]
        for link in links:
            old_start = int(link["summary_start"] or 0)
            length = int(link["summary_length"] or 0)
            quote = link["summary_quote"] or ""
            new_start = insert_at + old_start
            if combined[new_start:new_start + length] == quote:
                p.execute(
                    "UPDATE framework_summary_links SET row_item_id = ?, "
                    "summary_start = ?, summary_length = ? WHERE id = ?",
                    (target_id, new_start, length, link["id"]))
                stats["links_shifted"] += 1
            else:
                p.execute("DELETE FROM framework_summary_links WHERE id = ?",
                          (link["id"],))
                stats["links_dropped"] += 1
        p.execute(
            "DELETE FROM framework_summaries WHERE row_item_id = ? AND col_item_id = ?",
            (source_id, col_id))
        return "combined"

    handled_cols: set[str] = set()
    for m in [dict(r) for r in p.query(
            "SELECT item_id, config FROM framework_matrices ORDER BY item_id")]:
        try:
            cfg = json.loads(m["config"] or "{}")
        except (TypeError, ValueError):
            continue
        rows_list = cfg.get("rows") if isinstance(cfg, dict) else None
        if not isinstance(rows_list, list):
            continue
        src_cols = [r["col_item_id"] for r in p.query(
            "SELECT DISTINCT col_item_id FROM framework_summaries "
            "WHERE row_item_id = ?", (source_id,))]
        if source_id not in rows_list and not src_cols:
            continue
        before_mat = [dict(r) for r in p.query(
            "SELECT * FROM framework_matrices WHERE item_id = ?", (m["item_id"],))]
        before_sum = [dict(r) for r in p.query(
            "SELECT * FROM framework_summaries WHERE row_item_id IN (?, ?) "
            "ORDER BY row_item_id, col_item_id", (source_id, target_id))]
        before_links = [dict(r) for r in p.query(
            "SELECT * FROM framework_summary_links WHERE row_item_id IN (?, ?) "
            "ORDER BY id", (source_id, target_id))]
        if source_id in rows_list:
            new_rows: list[Any] = []
            seen: set[str] = set()
            for x in rows_list:
                y = target_id if x == source_id else x
                if y in seen:
                    continue
                seen.add(y)
                new_rows.append(y)
            cfg["rows"] = new_rows
            p.execute(
                "UPDATE framework_matrices SET config = ?, "
                "config_revision = COALESCE(config_revision, 0) + 1, "
                "modified_at = ? WHERE item_id = ?",
                (json.dumps(cfg), now, m["item_id"]))
            stats["matrices"] += 1
        for col_id in src_cols:
            outcome = merge_cell(col_id)
            if outcome == "moved":
                stats["summaries_moved"] += 1
                handled_cols.add(col_id)
            elif outcome == "combined":
                stats["summaries_combined"] += 1
                handled_cols.add(col_id)
        after_mat = [dict(r) for r in p.query(
            "SELECT * FROM framework_matrices WHERE item_id = ?", (m["item_id"],))]
        after_sum = [dict(r) for r in p.query(
            "SELECT * FROM framework_summaries WHERE row_item_id IN (?, ?) "
            "ORDER BY row_item_id, col_item_id", (source_id, target_id))]
        after_links = [dict(r) for r in p.query(
            "SELECT * FROM framework_summary_links WHERE row_item_id IN (?, ?) "
            "ORDER BY id", (source_id, target_id))]
        if before_mat != after_mat or before_sum != after_sum \
                or before_links != after_links:
            p.touch()
            audit_svc.record_command(
                p, "framework.merge_rows", event_type="framework.rows_merged",
                item_id=m["item_id"],
                detail={"matrix_id": m["item_id"], "from": source_id,
                        "to": target_id, "policy": policy},
                forward={"ops": [
                    {"op": "restore_rows", "table": "framework_matrices",
                     "key": "item_id", "rows": after_mat},
                    {"op": "replace_rows", "table": "framework_summaries",
                     "where": {"row_item_id": [source_id, target_id]},
                     "rows": after_sum},
                    {"op": "replace_rows", "table": "framework_summary_links",
                     "where": {"row_item_id": [source_id, target_id]},
                     "rows": after_links},
                ]},
                inverse={"ops": [
                    {"op": "replace_rows", "table": "framework_summaries",
                     "where": {"row_item_id": [source_id, target_id]},
                     "rows": before_sum},
                    {"op": "replace_rows", "table": "framework_summary_links",
                     "where": {"row_item_id": [source_id, target_id]},
                     "rows": before_links},
                    {"op": "restore_rows", "table": "framework_matrices",
                     "key": "item_id", "rows": before_mat},
                ]},
            )
    # Summaries not referenced by any matrix that lists the source row.
    orphan_cols = [r["col_item_id"] for r in p.query(
        "SELECT DISTINCT col_item_id FROM framework_summaries "
        "WHERE row_item_id = ?", (source_id,))
        if r["col_item_id"] not in handled_cols]
    if orphan_cols:
        before_sum = [dict(r) for r in p.query(
            "SELECT * FROM framework_summaries WHERE row_item_id IN (?, ?) "
            "ORDER BY row_item_id, col_item_id", (source_id, target_id))]
        before_links = [dict(r) for r in p.query(
            "SELECT * FROM framework_summary_links WHERE row_item_id IN (?, ?) "
            "ORDER BY id", (source_id, target_id))]
        for col_id in orphan_cols:
            outcome = merge_cell(col_id)
            if outcome == "moved":
                stats["summaries_moved"] += 1
            elif outcome == "combined":
                stats["summaries_combined"] += 1
        after_sum = [dict(r) for r in p.query(
            "SELECT * FROM framework_summaries WHERE row_item_id IN (?, ?) "
            "ORDER BY row_item_id, col_item_id", (source_id, target_id))]
        after_links = [dict(r) for r in p.query(
            "SELECT * FROM framework_summary_links WHERE row_item_id IN (?, ?) "
            "ORDER BY id", (source_id, target_id))]
        if before_sum != after_sum or before_links != after_links:
            p.touch()
            audit_svc.record_command(
                p, "framework.merge_rows", event_type="framework.rows_merged",
                item_id=target_id,
                detail={"from": source_id, "to": target_id, "policy": policy},
                forward={"ops": [
                    {"op": "replace_rows", "table": "framework_summaries",
                     "where": {"row_item_id": [source_id, target_id]},
                     "rows": after_sum},
                    {"op": "replace_rows", "table": "framework_summary_links",
                     "where": {"row_item_id": [source_id, target_id]},
                     "rows": after_links},
                ]},
                inverse={"ops": [
                    {"op": "replace_rows", "table": "framework_summaries",
                     "where": {"row_item_id": [source_id, target_id]},
                     "rows": before_sum},
                    {"op": "replace_rows", "table": "framework_summary_links",
                     "where": {"row_item_id": [source_id, target_id]},
                     "rows": before_links},
                ]},
            )
    return stats


def _retired_value_problems(p: Project, case_id: str,
                            attr_ids: set[str] | None = None) -> list[str]:
    """Labels of select values on *case_id* that point at retired options."""
    out: list[str] = []
    for v in cases_svc.values_for_item(p, case_id):
        if attr_ids is not None and v["attribute_id"] not in attr_ids:
            continue
        attr = cases_svc.get_attribute(p, v["attribute_id"])
        if attr is None or attr["data_type"] not in (
                DataType.SINGLE_SELECT, DataType.MULTI_SELECT):
            continue
        opt = None
        if v.get("option_id"):
            opt = p.query_one(
                "SELECT * FROM attribute_options WHERE id = ?",
                (v["option_id"],))
        if opt is None:
            opts = [dict(r) for r in p.query(
                "SELECT * FROM attribute_options WHERE attribute_id = ?",
                (attr["id"],))]
            key = cases_svc._norm_option(v.get("value_text"))
            opt = next(
                (o for o in opts
                 if cases_svc._norm_option(o["label"]) == key
                 or cases_svc._norm_option(o["value_key"]) == key), None)
        if opt is not None and int(opt["active"] or 0) != 1:
            out.append(f"{attr['name']}={opt['label']}")
    return sorted(set(out))


def _rewrite_matrix_config(obj: Any, old_ids: set[str],
                           new_id: str) -> tuple[Any, bool]:
    """Replace merged case ids in a saved matrix config.

    Lists are deduplicated only when an entry was actually rewritten, so
    unrelated merges (and intentional duplicate rows such as [Q, Q, R]) stay
    byte-for-byte unchanged.
    """
    if isinstance(obj, dict):
        out_dict: dict[Any, Any] = {}
        any_changed = False
        for k, v in obj.items():
            if k in {"value", "values", "attribute_values", "value_key",
                     "attribute_id", "label", "name", "description"}:
                # Literal attribute values may coincidentally equal a merged
                # case UUID; only id-bearing fields are rewritten.
                out_dict[k] = v
                continue
            nv, ch = _rewrite_matrix_config(v, old_ids, new_id)
            out_dict[k] = nv
            any_changed = any_changed or ch
        return (out_dict if any_changed else obj), any_changed
    if isinstance(obj, list):
        pairs = [_rewrite_matrix_config(item, old_ids, new_id)
                 for item in obj]
        if not any(ch for _v, ch in pairs):
            return obj, False
        unchanged_keys = {
            json.dumps(v, sort_keys=True, ensure_ascii=False)
            for (v, ch) in pairs if not ch}
        out: list[Any] = []
        seen_changed: set[str] = set()
        for value, ch in pairs:
            if not ch:
                out.append(value)
                continue
            key = json.dumps(value, sort_keys=True, ensure_ascii=False)
            if key in unchanged_keys or key in seen_changed:
                continue
            seen_changed.add(key)
            out.append(value)
        return out, True
    if isinstance(obj, str) and obj in old_ids:
        return new_id, True
    return obj, False


def _rewrite_saved_matrix_references(p: Project, old_ids: Any, new_id: str,
                                     audit_svc: Any) -> int:
    """Repoint saved matrix configs (scopes/descriptors) from merged cases."""
    from .db import utcnow as _utcnow

    if isinstance(old_ids, str):
        old_list = [old_ids]
    else:
        old_list = [str(x) for x in old_ids if x]
    old_set = set(old_list)
    if not old_set:
        return 0
    rewritten = 0
    pending: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []
    for row in [dict(r) for r in p.query(
            "SELECT item_id, config FROM matrices ORDER BY item_id")]:
        try:
            cfg = json.loads(row["config"] or "{}")
        except (TypeError, ValueError):
            continue
        current = cfg
        changed = False
        for old_id in old_list:
            current, ch = _rewrite_matrix_config(current, {old_id}, new_id)
            changed = changed or ch
        if not changed:
            continue
        before = [dict(r) for r in p.query(
            "SELECT * FROM matrices WHERE item_id = ?", (row["item_id"],))]
        p.execute("UPDATE matrices SET config = ?, modified_at = ? "
                  "WHERE item_id = ?",
                  (json.dumps(current, ensure_ascii=False), _utcnow(),
                   row["item_id"]))
        pending.append((row["item_id"], before, current))
    # Refresh stored cells only after ALL merged sources are gone, so a
    # multi-source merge cannot freeze an intermediate recomputation.
    for matrix_id, before, current_cfg in pending:
        try:
            recomputed = matrices_svc.rerun(p, matrix_id).get("recomputed") or {}
        except Exception:
            recomputed = {}
        if "cells" in recomputed:
            try:
                old_data = json.loads(
                    p.query_one("SELECT data FROM matrices WHERE item_id = ?",
                                (matrix_id,))["data"] or "{}")
            except (TypeError, ValueError, KeyError):
                old_data = {}
            if not isinstance(old_data, dict):
                old_data = {}
            new_data = dict(old_data)
            new_data["cells"] = recomputed.get("cells")
            for key in ("row_count", "column_count", "count"):
                if key in recomputed:
                    new_data[key] = recomputed[key]
            if isinstance(current_cfg, dict) \
                    and current_cfg.get("kind") == "compare":
                # Labels follow the rewritten descriptors (e.g. a deleted
                # merged case column disappears rather than shifting cells).
                new_data["rows"] = _descriptor_labels(
                    p, current_cfg.get("rows") or [])
                new_data["columns"] = _descriptor_labels(
                    p, current_cfg.get("columns") or [])
                new_data["row_count"] = len(current_cfg.get("rows") or [])
                new_data["column_count"] = len(
                    current_cfg.get("columns") or [])
            p.execute("UPDATE matrices SET data = ?, modified_at = ? "
                      "WHERE item_id = ?",
                      (json.dumps(new_data, ensure_ascii=False), _utcnow(),
                       matrix_id))
        after = [dict(r) for r in p.query(
            "SELECT * FROM matrices WHERE item_id = ?", (matrix_id,))]
        audit_svc.record_command(
            p, "matrix.case_merge_rewrite", event_type="matrix.updated",
            item_id=matrix_id,
            detail={"matrix_id": matrix_id, "from": old_list, "to": new_id},
            forward={"op": "restore_rows", "table": "matrices",
                     "key": "item_id", "rows": after},
            inverse={"op": "restore_rows", "table": "matrices",
                     "key": "item_id", "rows": before},
        )
        rewritten += 1
    return rewritten


def _transfer_case_associations(p: Project, source_id: str, target_id: str,
                                audit_svc: Any) -> dict[str, int]:
    """Repoint relationship/see-also links and static set memberships."""
    from .db import utcnow as _utcnow

    now = _utcnow()
    before_links = [dict(r) for r in p.query(
        "SELECT * FROM links WHERE from_item_id IN (?, ?) "
        "OR to_item_id IN (?, ?) ORDER BY id",
        (source_id, target_id, source_id, target_id))]
    source_link_ids = {r["id"] for r in before_links
                       if source_id in (r["from_item_id"], r["to_item_id"])}

    def link_sig(r: dict[str, Any]) -> tuple:
        return (r["kind"], r["from_item_id"], r["to_item_id"],
                r.get("type_item_id"), r.get("from_region_id"),
                r.get("to_region_id"), r.get("from_start_x"),
                r.get("from_length_x"), r.get("to_start_x"),
                r.get("to_length_x"), r.get("name"), r.get("description"))

    existing_sigs = {
        link_sig(r) for r in before_links
        if source_id not in (r["from_item_id"], r["to_item_id"])}
    moved_links = 0
    removed_links = 0
    for r in before_links:
        if r["id"] not in source_link_ids:
            continue
        new_from = target_id if r["from_item_id"] == source_id else r["from_item_id"]
        new_to = target_id if r["to_item_id"] == source_id else r["to_item_id"]
        if new_from == new_to:
            p.execute("DELETE FROM links WHERE id = ?", (r["id"],))
            removed_links += 1
            continue
        candidate = dict(r)
        candidate["from_item_id"] = new_from
        candidate["to_item_id"] = new_to
        sig = link_sig(candidate)
        if sig in existing_sigs:
            p.execute("DELETE FROM links WHERE id = ?", (r["id"],))
            removed_links += 1
            continue
        p.execute(
            "UPDATE links SET from_item_id = ?, to_item_id = ?, "
            "modified_at = ? WHERE id = ?",
            (new_from, new_to, now, r["id"]))
        existing_sigs.add(sig)
        moved_links += 1
    after_links = [dict(r) for r in p.query(
        "SELECT * FROM links WHERE from_item_id IN (?, ?) "
        "OR to_item_id IN (?, ?) ORDER BY id",
        (source_id, target_id, source_id, target_id))]

    before_members = [dict(r) for r in p.query(
        "SELECT * FROM set_members WHERE item_id IN (?, ?) ORDER BY set_id, item_id",
        (source_id, target_id))]
    target_sets = {r["set_id"] for r in before_members
                   if r["item_id"] == target_id}
    moved_sets = 0
    removed_sets = 0
    for r in before_members:
        if r["item_id"] != source_id:
            continue
        if r["set_id"] in target_sets:
            p.execute("DELETE FROM set_members WHERE set_id = ? AND item_id = ?",
                      (r["set_id"], source_id))
            removed_sets += 1
            continue
        p.execute(
            "UPDATE set_members SET item_id = ? WHERE set_id = ? AND item_id = ?",
            (target_id, r["set_id"], source_id))
        target_sets.add(r["set_id"])
        moved_sets += 1
    after_members = [dict(r) for r in p.query(
        "SELECT * FROM set_members WHERE item_id IN (?, ?) ORDER BY set_id, item_id",
        (source_id, target_id))]

    before_annotations = [dict(r) for r in p.query(
        "SELECT * FROM annotations WHERE item_id IN (?, ?) ORDER BY id",
        (source_id, target_id))]
    moved_annotations = 0
    for r in before_annotations:
        if r["item_id"] != source_id:
            continue
        p.execute(
            "UPDATE annotations SET item_id = ?, modified_at = ? WHERE id = ?",
            (target_id, now, r["id"]))
        moved_annotations += 1
    after_annotations = [dict(r) for r in p.query(
        "SELECT * FROM annotations WHERE item_id IN (?, ?) ORDER BY id",
        (source_id, target_id))]

    link_changed = before_links != after_links
    members_changed = before_members != after_members
    annotations_changed = before_annotations != after_annotations
    if link_changed or members_changed or annotations_changed:
        p.touch()
        link_ids_union = sorted(
            {r["id"] for r in before_links} | {r["id"] for r in after_links})
        ops_fwd: list[dict[str, Any]] = []
        ops_inv: list[dict[str, Any]] = []
        if link_changed:
            ops_fwd.append({"op": "replace_rows", "table": "links",
                            "where": {"id": link_ids_union},
                            "rows": after_links})
            ops_inv.append({"op": "replace_rows", "table": "links",
                            "where": {"id": link_ids_union},
                            "rows": before_links})
        if members_changed:
            ops_fwd.append({"op": "replace_rows", "table": "set_members",
                            "where": {"item_id": [source_id, target_id]},
                            "rows": after_members})
            ops_inv.append({"op": "replace_rows", "table": "set_members",
                            "where": {"item_id": [source_id, target_id]},
                            "rows": before_members})
        if annotations_changed:
            ann_ids = sorted(
                {r["id"] for r in before_annotations}
                | {r["id"] for r in after_annotations})
            ops_fwd.append({"op": "replace_rows", "table": "annotations",
                            "where": {"id": ann_ids},
                            "rows": after_annotations})
            ops_inv.append({"op": "replace_rows", "table": "annotations",
                            "where": {"id": ann_ids},
                            "rows": before_annotations})
        audit_svc.record_command(
            p, "case.merge.associations",
            event_type="case.associations_transferred", item_id=target_id,
            detail={"from": source_id, "to": target_id,
                    "links_moved": moved_links, "links_removed": removed_links,
                    "set_memberships_moved": moved_sets,
                    "set_memberships_removed": removed_sets,
                    "annotations_moved": moved_annotations},
            forward={"ops": ops_fwd}, inverse={"ops": list(reversed(ops_inv))},
        )
    return {"links_moved": moved_links, "links_removed": removed_links,
            "set_memberships_moved": moved_sets,
            "set_memberships_removed": removed_sets,
            "annotations_moved": moved_annotations}


def _preserve_merged_identity(p: Project, target_id: str, source_id: str,
                              audit_svc: Any) -> int:
    """Keep a merged source case's name/alias on the target for masking.

    Masked/consented exports build literal rules from live case items; once
    the source case is deleted, copied attribute text mentioning its name or
    alias would no longer be masked.  Store those identities on the target
    props (one undoable row restore) so sheet export can keep masking them.
    """
    from .db import utcnow as _utcnow

    def _props_dict(item: dict[str, Any]) -> dict[str, Any]:
        raw = item.get("props")
        if isinstance(raw, dict):
            return dict(raw)
        try:
            parsed = json.loads(raw or "{}")
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    src = _require_item(p, source_id)
    src_props = _props_dict(src)
    identifiers: list[str] = []
    try:
        for drow in p.query(
                "SELECT DISTINCT identifier FROM dataset_rows "
                "WHERE case_id = ? AND identifier IS NOT NULL AND identifier != '' "
                "UNION SELECT DISTINCT identifier FROM dataset_row_history "
                "WHERE case_id = ? AND identifier IS NOT NULL "
                "AND identifier != ''",
                (source_id, source_id)):
            val = str(drow["identifier"]).strip()
            if val and val not in identifiers:
                identifiers.append(val)
    except Exception:
        identifiers = []
    base_entry: dict[str, Any] = {
        "name": (src.get("name") or "").strip(),
        "alias": (src_props.get("alias") or "").strip(),
    }
    if identifiers:
        base_entry["identifiers"] = sorted(identifiers)
    candidates: list[dict[str, Any]] = [base_entry]
    # Chained merges/splits: carry identities already recorded on the source
    # so a second merge or a later delete cannot unmask copied text.
    for existing in src_props.get("merged_identities") or []:
        if isinstance(existing, dict):
            carried = {
                "name": (existing.get("name") or "").strip(),
                "alias": (existing.get("alias") or "").strip(),
            }
            ident_ids = existing.get("identifiers")
            if isinstance(ident_ids, list) and ident_ids:
                carried["identifiers"] = sorted(
                    {str(x).strip() for x in ident_ids
                     if isinstance(x, str) and x.strip()})
            candidates.append(carried)
    candidates = [e for e in candidates if e["name"] or e["alias"]]
    if not candidates:
        return 0
    tgt = _require_item(p, target_id)
    tgt_props = _props_dict(tgt)
    identities = [e for e in (tgt_props.get("merged_identities") or [])
                  if isinstance(e, dict)]
    existing_keys = {
        ((e.get("name") or "").strip().casefold(),
         (e.get("alias") or "").strip().casefold())
        for e in identities}
    added: list[dict[str, Any]] = []
    for entry in candidates:
        key = (entry["name"].casefold(), entry["alias"].casefold())
        if key in existing_keys:
            if entry.get("identifiers"):
                for existing in identities:
                    if ((existing.get("name") or "").strip().casefold(),
                            (existing.get("alias") or "").strip().casefold()) == key:
                        merged_ids = sorted(set(existing.get("identifiers") or [])
                                            | set(entry["identifiers"]))
                        existing["identifiers"] = merged_ids
                        added.append(entry)
                        break
                continue
            continue
        existing_keys.add(key)
        identities.append(entry)
        added.append(entry)
    if not added:
        return 0
    before = [dict(r) for r in p.query(
        "SELECT * FROM items WHERE id = ?", (target_id,))]
    new_props = dict(tgt_props)
    new_props["merged_identities"] = identities
    p.execute(
        "UPDATE items SET props = ?, modified_at = ? WHERE id = ?",
        (json.dumps(new_props, ensure_ascii=False, sort_keys=True),
         _utcnow(), target_id))
    after = [dict(r) for r in p.query(
        "SELECT * FROM items WHERE id = ?", (target_id,))]
    audit_svc.record_command(
        p, "case.merge.identity", event_type="item.updated",
        item_id=target_id,
        detail={"from_case": source_id, "to_case": target_id,
                "preserved": added},
        forward={"op": "restore_rows", "table": "items",
                 "key": "id", "rows": after},
        inverse={"op": "restore_rows", "table": "items",
                 "key": "id", "rows": before},
    )
    return len(added)


def _record_split_privacy_sources(p: Project, original_id: str, new_id: str,
                                  sources: list[str], audit_svc: Any) -> None:
    """Mark both split cases as derived from the original's source evidence.

    Withdrawal purges cases bound to a withdrawn source; a detached split
    copy has no live link, and moving the link leaves the original detached.
    The marker is privacy-only metadata (not an attachment) so exports and
    displays keep normal split semantics while withdrawal still covers both.
    """
    from .db import utcnow as _utcnow

    source_set = {str(s) for s in (sources or []) if s}
    try:
        orig_row = p.query_one(
            "SELECT props FROM items WHERE id = ?", (original_id,))
        orig_raw = orig_row["props"] if orig_row is not None else "{}"
        if isinstance(orig_raw, dict):
            orig_props = dict(orig_raw)
        else:
            orig_props = json.loads(orig_raw or "{}")
        if isinstance(orig_props, dict):
            source_set |= {str(x) for x in
                           (orig_props.get("privacy_source_ids") or [])
                           if isinstance(x, str) and x}
    except Exception:
        pass
    if not source_set:
        return
    source_set = sorted(source_set)
    for item_id, role in ((original_id, "original"), (new_id, "split_copy")):
        before = [dict(r) for r in p.query(
            "SELECT * FROM items WHERE id = ?", (item_id,))]
        if not before:
            continue
        raw = before[0].get("props")
        if isinstance(raw, dict):
            props_obj = dict(raw)
        else:
            try:
                props_obj = json.loads(raw or "{}")
            except (TypeError, ValueError):
                props_obj = {}
            if not isinstance(props_obj, dict):
                props_obj = {}
        existing = [str(x) for x in (props_obj.get("privacy_source_ids") or [])
                    if isinstance(x, str)]
        merged = sorted(set(existing) | set(source_set))
        if merged == existing:
            continue
        props_obj["privacy_source_ids"] = merged
        p.execute(
            "UPDATE items SET props = ?, modified_at = ? WHERE id = ?",
            (json.dumps(props_obj, ensure_ascii=False, sort_keys=True),
             _utcnow(), item_id))
        after = [dict(r) for r in p.query(
            "SELECT * FROM items WHERE id = ?", (item_id,))]
        audit_svc.record_command(
            p, "case.split.privacy_sources", event_type="item.updated",
            item_id=item_id,
            detail={"role": role, "sources": merged},
            forward={"op": "restore_rows", "table": "items",
                     "key": "id", "rows": after},
            inverse={"op": "restore_rows", "table": "items",
                     "key": "id", "rows": before},
        )


def _transfer_privacy_markers(p: Project, source_id: str, target_id: str,
                              audit_svc: Any) -> None:
    """Carry split/withdrawal privacy markers from a merged source case."""
    from .db import utcnow as _utcnow

    def _props(item_id: str) -> tuple[dict[str, Any], str]:
        row = p.query_one("SELECT props FROM items WHERE id = ?", (item_id,))
        raw = row["props"] if row is not None else "{}"
        try:
            obj = json.loads(raw or "{}") if not isinstance(raw, dict) else dict(raw)
        except (TypeError, ValueError):
            obj = {}
        return (obj if isinstance(obj, dict) else {}), json.dumps(
            obj if isinstance(obj, dict) else {}, ensure_ascii=False,
            sort_keys=True)

    src_props, _ = _props(source_id)
    tgt_props, tgt_raw = _props(target_id)
    changed = False
    for key in ("privacy_source_ids", "privacy_suppressed_legacy_ids"):
        src_vals = {str(x) for x in (src_props.get(key) or [])
                    if isinstance(x, str) and x}
        if not src_vals:
            continue
        tgt_vals = {str(x) for x in (tgt_props.get(key) or [])
                    if isinstance(x, str) and x}
        merged = sorted(tgt_vals | src_vals)
        if merged != sorted(tgt_vals):
            tgt_props[key] = merged
            changed = True
    # Remember merged-away case ids so withdrawal can still redact their
    # historical attribute-value audit events.
    existing_old = {str(x) for x in
                    (tgt_props.get("privacy_merged_case_ids") or [])
                    if isinstance(x, str) and x}
    old_ids = set(existing_old)
    old_ids |= {str(x) for x in (src_props.get("privacy_merged_case_ids") or [])
                if isinstance(x, str) and x}
    old_ids.add(source_id)
    if sorted(old_ids) != sorted(existing_old):
        tgt_props["privacy_merged_case_ids"] = sorted(old_ids)
        changed = True
    if not changed:
        return
    before = [dict(r) for r in p.query(
        "SELECT * FROM items WHERE id = ?", (target_id,))]
    p.execute(
        "UPDATE items SET props = ?, modified_at = ? WHERE id = ?",
        (json.dumps(tgt_props, ensure_ascii=False, sort_keys=True),
         _utcnow(), target_id))
    after = [dict(r) for r in p.query(
        "SELECT * FROM items WHERE id = ?", (target_id,))]
    audit_svc.record_command(
        p, "case.merge.privacy_markers", event_type="item.updated",
        item_id=target_id,
        detail={"from_case": source_id, "to_case": target_id},
        forward={"op": "restore_rows", "table": "items", "key": "id",
                 "rows": after},
        inverse={"op": "restore_rows", "table": "items", "key": "id",
                 "rows": before},
    )


def _transfer_survey_case_bindings(p: Project, source_id: str,
                                   target_id: str, audit_svc: Any) -> int:
    """Repoint survey dataset rows from a merged case to the target case."""
    rows = [dict(r) for r in p.query(
        "SELECT * FROM dataset_rows WHERE case_id = ? ORDER BY dataset_id, "
        "row_index", (source_id,))]
    if not rows:
        return 0
    p.execute("UPDATE dataset_rows SET case_id = ? WHERE case_id = ?",
              (target_id, source_id))
    keys = [(r["dataset_id"], int(r["row_index"])) for r in rows]
    after: list[dict[str, Any]] = []
    for ds_id, row_idx in keys:
        r = p.query_one(
            "SELECT * FROM dataset_rows WHERE dataset_id = ? AND row_index = ?",
            (ds_id, row_idx))
        if r is not None:
            after.append(dict(r))
    p.touch()
    audit_svc.record_command(
        p, "case.merge.dataset_rows", event_type="dataset.row_reassigned",
        item_id=target_id,
        detail={"from_case": source_id, "to_case": target_id,
                "rows": len(rows)},
        forward={"op": "restore_rows", "table": "dataset_rows",
                 "key": ["dataset_id", "row_index"], "rows": after},
        inverse={"op": "restore_rows", "table": "dataset_rows",
                 "key": ["dataset_id", "row_index"], "rows": rows},
    )
    return len(rows)


@case_app.command("merge")
def case_merge_cmd(
    target_ref: str = typer.Argument(..., help="Target case id/path/name"),
    source_ref: list[str] = typer.Argument(..., help="Source case id/path/name"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    yes: bool = typer.Option(False, "--yes", help="Confirm destructive merge"),
    attribute_policy: str = typer.Option(
        "keep", "--attribute-policy", help="keep | overwrite"),
    framework_policy: str = typer.Option(
        "target", "--framework-policy", help="target | append"),
    created_by: Optional[str] = typer.Option(None, "--created-by"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Merge source cases into a target case (attributes, links, memberships).

    Source cases are deleted after their values, links and memberships are
    copied to the target, so ``--yes`` (or ``--dry-run`` for a preview) is
    required.  Sources with nested source/memo items are refused.

    Example: qualix case merge "Ken" "Ken old" --dry-run --json
    """
    _maybe_json(as_json)
    from .services import audit as audit_svc
    if attribute_policy not in ("keep", "overwrite"):
        _fail(ValueError("attribute-policy must be keep or overwrite"))
        return
    if framework_policy not in ("target", "append"):
        _fail(ValueError("framework-policy must be target or append"))
        return
    p = None
    try:
        p = _open_readonly() if dry_run else _open()
        target_id = _resolve_case(p, target_ref)
        source_ids = [_resolve_case(p, ref) for ref in source_ref]
        if target_id in source_ids:
            raise ValueError("target case cannot also be a source case")
        if len(set(source_ids)) != len(source_ids):
            raise ValueError("duplicate source cases")
        t_sub = set(items_svc.subtree_ids(p, target_id))
        blockers: list[str] = []
        for sid in source_ids:
            s_sub = set(items_svc.subtree_ids(p, sid))
            if target_id in s_sub:
                raise ValueError("cannot merge a case into its own descendant")
            if sid in t_sub:
                raise ValueError("cannot merge a parent case into its child")
            children = [r["id"] for r in p.query(
                "SELECT id FROM items WHERE type = 'case' AND parent_id = ?",
                (sid,))]
            if children:
                raise ValueError(
                    f"source case {sid} has child cases; move or merge them first")
        plan: list[dict[str, Any]] = []
        target_links = [dict(r) for r in p.query(
            "SELECT * FROM case_source_links WHERE case_id = ?", (target_id,))]
        target_sigs = {_link_sig(r) for r in target_links}
        # Existing legacy attachments on the target are materialized as whole
        # links before source links are added (otherwise the first explicit
        # link would suppress them).
        target_legacy = ([] if target_links
                         else cases_svc._legacy_attachments(p, target_id))
        for entry in target_legacy:
            target_sigs.add((entry["source_id"], "whole", None, None, None,
                             None, None, None))
        # Simulate attribute state across sources exactly like apply does.
        tv_state: dict[str, list[str]] = {}
        for v in cases_svc.values_for_item(p, target_id):
            tv_state.setdefault(v["attribute_id"], []).append(
                cases_svc.value_as_display(v) or "")
        for sid in source_ids:
            s_values = cases_svc.values_for_item(p, sid)
            s_links = [dict(r) for r in p.query(
                "SELECT * FROM case_source_links WHERE case_id = ? ORDER BY id",
                (sid,))]
            descendant_rows = [dict(r) for r in p.query(
                "SELECT id, type, name FROM items WHERE id IN ({}) AND id != ? "
                "ORDER BY hierarchical_name".format(
                    ",".join("?" for _ in items_svc.subtree_ids(p, sid)) or "NULL"),
                [*items_svc.subtree_ids(p, sid), sid])]
            descendant_items = [d for d in descendant_rows
                                if d["type"] != ItemType.CASE]
            if descendant_items:
                blockers.append(
                    f"{items_svc.require(p, sid)['name']!r} contains "
                    f"{len(descendant_items)} nested item(s) "
                    f"({', '.join(sorted({d['type'] for d in descendant_items}))})")
            links_to_move = [r for r in s_links if _link_sig(r) not in target_sigs]
            # Legacy relationship/hierarchy bindings act like whole-source
            # links when the case has no explicit links; materialize them on
            # the target so merging keeps the evidence attached.
            legacy_entries = [] if s_links else cases_svc._legacy_attachments(p, sid)
            legacy_to_move = [
                e["source_id"] for e in legacy_entries
                if (e["source_id"], "whole", None, None, None, None, None, None)
                not in target_sigs]
            values_to_copy = 0
            value_conflicts = 0
            by_attr: dict[str, list[dict[str, Any]]] = {}
            for v in sorted(s_values, key=lambda r: int(r["ordinal"])):
                by_attr.setdefault(v["attribute_id"], []).append(v)
            for attr_id, rows in by_attr.items():
                attr = cases_svc.get_attribute(p, attr_id)
                if attr is None:
                    continue
                dt = attr["data_type"]
                if attribute_policy == "overwrite":
                    values_to_copy += len(rows) if dt == DataType.MULTI_SELECT else 1
                    tv_state[attr_id] = [
                        cases_svc.value_as_display(r) or "" for r in rows]
                    continue
                if dt == DataType.MULTI_SELECT:
                    current = tv_state.setdefault(attr_id, [])
                    for row in rows:
                        disp = cases_svc.value_as_display(row) or ""
                        if disp in current:
                            value_conflicts += 1
                        else:
                            values_to_copy += 1
                            current.append(disp)
                else:
                    if tv_state.get(attr_id):
                        value_conflicts += 1
                    else:
                        values_to_copy += 1
                        tv_state[attr_id] = [
                            cases_svc.value_as_display(rows[0]) or ""]
            memberships = [r["classification_id"] for r in p.query(
                "SELECT classification_id FROM classifications_members "
                "WHERE item_id = ?", (sid,))]
            sid_name = _require_item(p, sid)["name"]
            retired_problems = _retired_value_problems(p, sid)
            if retired_problems:
                blockers.append(
                    f"retired_option_value: “{sid_name}” has retired "
                    "value(s) " + ", ".join(retired_problems))
            if p.scalar(
                    "SELECT 1 FROM consent_cases WHERE case_id = ? LIMIT 1",
                    (sid,)) is not None:
                blockers.append(
                    f"consent_linked_case: source case {sid_name!r} has "
                    "linked consent records; withdraw the consent or unlink "
                    "the case before merging")
            annotation_count = int(p.scalar(
                "SELECT COUNT(*) FROM annotations WHERE item_id = ?",
                (sid,)) or 0)
            link_count = int(p.scalar(
                "SELECT COUNT(*) FROM links WHERE kind = 'relationship' AND ("
                "(from_item_id = ? AND to_item_id != ?) OR "
                "(to_item_id = ? AND from_item_id != ?))",
                (sid, target_id, sid, target_id)) or 0)
            set_count = int(p.scalar(
                "SELECT COUNT(*) FROM set_members WHERE item_id = ?",
                (sid,)) or 0)
            case_ref_count = int(p.scalar(
                "SELECT COUNT(*) FROM coding_references WHERE code_id = ?",
                (sid,)) or 0)
            plan.append({
                "id": sid, "name": sid_name,
                "values_total": len(s_values),
                "values_to_copy": values_to_copy,
                "value_conflicts": value_conflicts,
                "links_total": len(s_links),
                "links_to_move": len(links_to_move) + len(legacy_to_move),
                "legacy_links_to_move": len(legacy_to_move),
                "relationships": link_count,
                "sets": set_count,
                "annotations": annotation_count,
                "case_references_to_move": case_ref_count,
                "descendant_items": len(descendant_items),
                "descendant_item_names": [d["name"] for d in descendant_items],
                "classifications": memberships,
            })
            target_sigs |= {_link_sig(r) for r in links_to_move}
            for legacy_source in legacy_to_move:
                target_sigs.add((legacy_source, "whole", None, None, None,
                                 None, None, None))
        blockers.extend(_framework_summary_blockers(p, source_ids, target_id))
        result = {
            "dry_run": bool(dry_run),
            "target": {"id": target_id,
                       "name": _require_item(p, target_id)["name"]},
            "sources": plan,
            "blockers": blockers,
            "target_legacy_links_materialized": len(target_legacy),
            "attribute_policy": attribute_policy,
            "framework_policy": framework_policy,
        }
        if dry_run:
            _out(result)
            return
        if blockers:
            raise ConflictError("merge blocked: " + "; ".join(blockers))
        if not yes:
            payload = {**result, "applied": False, "requires_yes": True,
                       "error": "re-run with --yes to merge cases",
                       "error_type": "confirmation_required",
                       "error_code": "confirmation_required"}
            if _state["json"]:
                print(json.dumps(payload, ensure_ascii=False, indent=1))
            else:
                _out(result)
                print("error: re-run with --yes to merge cases", file=sys.stderr)
            raise typer.Exit(code=1)
        moved_values = 0
        moved_links = 0
        removed = 0
        fw_stats = {"matrices": 0, "summaries_moved": 0,
                    "summaries_combined": 0, "links_shifted": 0,
                    "links_dropped": 0}
        assoc_stats = {"links_moved": 0, "links_removed": 0,
                       "set_memberships_moved": 0,
                       "set_memberships_removed": 0,
                       "annotations_moved": 0}
        matrices_rewritten = 0
        moved_case_refs = 0
        target_legacy_materialized = 0
        with p.transaction():
            with audit_svc.command_group(p, "case.merge", target_id=target_id):
                if p.query_one(
                        "SELECT 1 FROM case_source_links WHERE case_id = ? "
                        "LIMIT 1", (target_id,)) is None:
                    for entry in cases_svc._legacy_attachments(p, target_id):
                        res = cases_svc.link_sources(
                            p, target_id, [entry["source_id"]],
                            link_kind="whole")
                        target_legacy_materialized += int(res.get("created", 0))
                for source in plan:
                    sid = source["id"]
                    sid_name = source["name"]
                    s_values = cases_svc.values_for_item(p, sid)
                    by_attr: dict[str, list[dict[str, Any]]] = {}
                    for v in sorted(s_values, key=lambda r: int(r["ordinal"])):
                        by_attr.setdefault(v["attribute_id"], []).append(v)
                    t_values = cases_svc.values_for_item(p, target_id)
                    tv_map: dict[str, list[dict[str, Any]]] = {}
                    for v in t_values:
                        tv_map.setdefault(v["attribute_id"], []).append(v)
                    for attr_id, rows in by_attr.items():
                        attr = cases_svc.get_attribute(p, attr_id)
                        if attr is None:
                            continue
                        dt = attr["data_type"]
                        existing = tv_map.get(attr_id, [])
                        existing_displays = {
                            cases_svc.value_as_display(v) or "" for v in existing}
                        if attribute_policy == "overwrite":
                            _clear_attr(p, attr_id, target_id)
                            existing = []
                            existing_displays = set()
                        if dt == DataType.MULTI_SELECT:
                            ordinal = max(
                                (int(v.get("ordinal") or 0) for v in existing),
                                default=-1) + 1
                            for row in rows:
                                disp = cases_svc.value_as_display(row) or ""
                                if disp in existing_displays:
                                    continue
                                new_val = cases_svc.set_value(
                                    p, attr_id, target_id,
                                    _raw_row_value(dt, row), ordinal=ordinal)
                                cases_svc.copy_value_provenance(
                                    p, [row.get("id")], [new_val.get("id")],
                                    item_id=target_id)
                                ordinal += 1
                                existing_displays.add(disp)
                                moved_values += 1
                        else:
                            if existing:
                                continue
                            row = rows[0]
                            new_val = cases_svc.set_value(
                                p, attr_id, target_id, _raw_row_value(dt, row),
                                ordinal=0)
                            cases_svc.copy_value_provenance(
                                p, [row.get("id")], [new_val.get("id")],
                                item_id=target_id)
                            moved_values += 1
                    s_links = [dict(r) for r in p.query(
                        "SELECT * FROM case_source_links WHERE case_id = ? ORDER BY id",
                        (sid,))]
                    t_links = [dict(r) for r in p.query(
                        "SELECT * FROM case_source_links WHERE case_id = ?",
                        (target_id,))]
                    moved_links += _copy_links_from_rows(
                        p, target_id, s_links, {_link_sig(r) for r in t_links})
                    if not s_links:
                        for entry in cases_svc._legacy_attachments(p, sid):
                            res = cases_svc.link_sources(
                                p, target_id, [entry["source_id"]],
                                link_kind="whole")
                            moved_links += int(res.get("created", 0))
                    for cls_id in source["classifications"]:
                        cases_svc.assign(p, cls_id, target_id)
                    stats = _merge_framework_rows(
                        p, sid, target_id, sid_name, framework_policy)
                    for key in fw_stats:
                        fw_stats[key] += stats[key]
                    assoc = _transfer_case_associations(
                        p, sid, target_id, audit_svc)
                    for key in assoc_stats:
                        assoc_stats[key] += assoc[key]
                    # Imported case-target coding references (code_id = case)
                    # follow the evidence to the target instead of being
                    # cascade-deleted with the source case.
                    case_refs = [dict(r) for r in p.query(
                        "SELECT * FROM coding_references WHERE code_id = ? "
                        "ORDER BY id", (sid,))]
                    if case_refs:
                        ref_ids = [r["id"] for r in case_refs]
                        p.execute(
                            "UPDATE coding_references SET code_id = ? "
                            "WHERE code_id = ?", (target_id, sid))
                        after_refs = [dict(r) for r in p.query(
                            "SELECT * FROM coding_references WHERE id IN "
                            f"({','.join('?' for _ in ref_ids)}) ORDER BY id",
                            ref_ids)]
                        p.touch()
                        moved_case_refs += len(case_refs)
                        audit_svc.record_command(
                            p, "case.merge.case_refs",
                            event_type="reference.reassigned",
                            item_id=target_id,
                            detail={"from_case": sid, "to_case": target_id,
                                    "references": len(ref_ids)},
                            forward={"op": "restore_rows",
                                     "table": "coding_references",
                                     "rows": after_refs},
                            inverse={"op": "restore_rows",
                                     "table": "coding_references",
                                     "rows": case_refs},
                        )
                    _preserve_merged_identity(p, target_id, sid, audit_svc)
                    _transfer_privacy_markers(p, sid, target_id, audit_svc)
                    _transfer_survey_case_bindings(p, sid, target_id, audit_svc)
                    items_svc.delete(p, sid)
                    removed += 1
                # Rewrite/refresh saved matrices once after ALL sources are
                # gone so multi-source merges do not freeze intermediate cells.
                matrices_rewritten += _rewrite_saved_matrix_references(
                    p, [source["id"] for source in plan], target_id,
                    audit_svc)
        result.update({
            "merged": removed, "values_copied": moved_values,
            "links_moved": moved_links, "target_id": target_id,
            "id": target_id,
            "framework": fw_stats,
            "target_legacy_links_materialized": target_legacy_materialized,
            "associations": assoc_stats,
            "matrices_rewritten": matrices_rewritten,
            "case_references_moved": moved_case_refs,
            "target": {"id": target_id,
                       "name": _require_item(p, target_id)["name"]},
        })
        _out(result)
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@case_app.command("split")
def case_split_cmd(
    case_ref: str = typer.Argument(..., help="Case id, path or unique name"),
    name: str = typer.Option(..., "--name", help="Name of the new case"),
    source: list[str] = typer.Option([], "--source",
                                     help="Move links to these sources to the new case"),
    copy_attribute: list[str] = typer.Option([], "--copy-attribute",
                                             help="Attribute(s) to copy (default: all)"),
    created_by: Optional[str] = typer.Option(None, "--created-by"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Split a new case out of an existing case (attribute copy, optional links).

    The split is one atomic, single-undo command: all --source references,
    attribute values and consent restrictions are validated before anything
    is written.  Direct consent links on the original case are copied to the
    new case so consent restrictions are preserved.

    Example: qualix case split "Ken" --name "Ken follow-up" --copy-attribute "Age Group"
    """
    _maybe_json(as_json)
    from .db import new_id as _new_id
    from .db import utcnow as _utcnow
    from .services import audit as audit_svc
    p = None
    try:
        p = _open()
        cid = _resolve_case(p, case_ref)
        original = _require_item(p, cid)
        if not name.strip():
            raise ValueError("--name must not be empty")
        src_values = cases_svc.values_for_item(p, cid)
        if copy_attribute:
            wanted_ids: list[str] = []
            for ref in copy_attribute:
                wanted_ids.append(_attr_for_set(p, cid, ref))
        else:
            wanted_ids = list(dict.fromkeys(v["attribute_id"] for v in src_values))
        # Retired select values cannot be copied to a new case: block cleanly
        # before any mutation instead of failing halfway through.
        retired_problems = _retired_value_problems(
            p, cid, attr_ids=set(wanted_ids))
        if retired_problems:
            raise ConflictError(
                "retired_option_value: cannot copy retired value(s) "
                + ", ".join(retired_problems)
                + "; reactivate the option(s) or clear the value(s) first")
        # Validate every --source before mutating anything.
        cid_explicit = [dict(r) for r in p.query(
            "SELECT * FROM case_source_links WHERE case_id = ?", (cid,))]
        explicit_sources = {r["source_id"] for r in cid_explicit}
        all_legacy: dict[str, str] = {}
        for entry in cases_svc._legacy_attachments(p, cid):
            all_legacy[entry["source_id"]] = (
                entry.get("origin") or "legacy_relationship")
        # Legacy bindings are effective only while no explicit link exists;
        # otherwise they are ignored and must not silently reactivate later.
        legacy_effective = {} if explicit_sources else dict(all_legacy)
        legacy_ignored = ({sid: origin for sid, origin in all_legacy.items()
                           if sid not in explicit_sources}
                          if explicit_sources else {})
        ref_sources = {r["source_id"] for r in p.query(
            "SELECT DISTINCT source_id FROM coding_references "
            "WHERE code_id = ?", (cid,))}
        link_plan: list[tuple[str, list[dict[str, Any]], str | None]] = []
        for ref in source:
            sid = _resolve_item(p, ref)
            # A hierarchy attachment reactivates as soon as an explicit link
            # is removed, so splitting it would leave both cases attached
            # (or broaden a span-restricted case back to the whole source).
            if all_legacy.get(sid) == "legacy_parent":
                raise ValueError(
                    "source is attached through the case hierarchy; move the "
                    "source item instead of splitting it")
            link_rows = [dict(r) for r in p.query(
                "SELECT * FROM case_source_links WHERE case_id = ? AND source_id = ? "
                "ORDER BY id", (cid, sid))]
            origin: str | None = None
            if not link_rows:
                if sid in legacy_effective:
                    origin = legacy_effective[sid]
                    link_rows = [{"source_id": sid, "link_kind": "whole",
                                  "start_x": None, "length_x": None,
                                  "start_y": None, "length_y": None,
                                  "start_z": None, "length_z": None}]
                elif sid in ref_sources:
                    # Imported case-target coding references are first-class
                    # attachments; moving them is a valid reference-only split.
                    origin = "case_ref"
                    link_rows = []
                else:
                    raise ValueError(f"source is not linked to the case: {ref}")
            link_plan.append((sid, link_rows, origin))
        moved_sids = {sid for sid, _rows, _origin in link_plan}
        remaining_ignored = {sid: origin for sid, origin in legacy_ignored.items()
                             if sid not in moved_sids}
        if explicit_sources and not (explicit_sources - moved_sids) \
                and remaining_ignored:
            linked_names = sorted(
                _require_item(p, sid).get("name") or sid
                for sid in remaining_ignored)
            raise ConflictError(
                "split would reactivate ignored legacy attachment(s) on "
                f"{original.get('name') or cid}: " + ", ".join(linked_names)
                + "; materialize or remove the legacy binding first")
        new_id = _new_id()
        inherited_sources = list(
            cases_svc.attachment_map(p, [cid])[cid].get("sources") or [])
        memberships = [r["classification_id"] for r in p.query(
            "SELECT classification_id FROM classifications_members "
            "WHERE item_id = ?", (cid,))]
        consent_ids = [r["consent_id"] for r in p.query(
            "SELECT consent_id FROM consent_cases WHERE case_id = ? "
            "ORDER BY consent_id", (cid,))]
        copied = 0
        moved_links = 0
        moved_sources: list[str] = []
        moved_case_refs = 0
        with p.transaction():
            with audit_svc.command_group(p, "case.split", target_id=new_id):
                cases_svc.create_case(
                    p, name.strip(), parent_id=original.get("parent_id"),
                    description=original.get("description") or "",
                    created_by=created_by, item_id=new_id)
                _preserve_merged_identity(p, new_id, cid, audit_svc)
                _record_split_privacy_sources(
                    p, cid, new_id, inherited_sources, audit_svc)
                for cls_id in memberships:
                    cases_svc.assign(p, cls_id, new_id)
                # Preserve the original case's direct consent restrictions on
                # the new case (e.g. ai_processing-only must stay restricted).
                if consent_ids:
                    now = _utcnow()
                    consent_rows = [{"consent_id": consent_cid,
                                     "case_id": new_id, "created_at": now}
                                    for consent_cid in consent_ids]
                    for row in consent_rows:
                        p.execute(
                            "INSERT INTO consent_cases "
                            "(consent_id, case_id, created_at) VALUES (?,?,?)",
                            (row["consent_id"], row["case_id"],
                             row["created_at"]))
                    audit_svc.record_command(
                        p, "case.split.consent_links",
                        event_type="consent.case_linked", item_id=new_id,
                        detail={"consent_ids": consent_ids,
                                "from_case": cid, "to_case": new_id},
                        forward={"op": "insert_rows",
                                 "table": "consent_cases",
                                 "rows": consent_rows},
                        inverse={"op": "delete_rows",
                                 "table": "consent_cases",
                                 "where": {"case_id": new_id,
                                           "consent_id": consent_ids}},
                    )
                for attr_id in wanted_ids:
                    attr = cases_svc.get_attribute(p, attr_id)
                    if attr is None:
                        continue
                    rows = [v for v in src_values
                            if v["attribute_id"] == attr_id]
                    if not rows:
                        continue
                    dt = attr["data_type"]
                    for idx, row in enumerate(sorted(
                            rows, key=lambda r: int(r["ordinal"]))):
                        new_val = cases_svc.set_value(
                            p, attr_id, new_id, _raw_row_value(dt, row),
                            ordinal=idx)
                        cases_svc.copy_value_provenance(
                            p, [row.get("id")], [new_val.get("id")],
                            item_id=new_id)
                        copied += 1
                for sid, link_rows, origin in link_plan:
                    existing = [dict(r) for r in p.query(
                        "SELECT * FROM case_source_links WHERE case_id = ?",
                        (new_id,))]
                    moved_links += _copy_links_from_rows(
                        p, new_id, link_rows, {_link_sig(r) for r in existing})
                    cases_svc.unlink_sources(
                        p, cid, source_ids=[sid],
                        _allow_legacy_reactivation=True)
                    # Remove relationship links between the old case and the
                    # moved source: otherwise they reactivate as legacy
                    # attachments once the explicit link is gone (backfilled
                    # cases keep their original relationship row).
                    rel_rows = [dict(r) for r in p.query(
                        "SELECT * FROM links WHERE kind = 'relationship' "
                        "AND ((from_item_id = ? AND to_item_id = ?) "
                        "OR (from_item_id = ? AND to_item_id = ?)) "
                        "ORDER BY id", (cid, sid, sid, cid))]
                    if rel_rows:
                        def _is_substantive(rel: dict[str, Any]) -> bool:
                            return bool(
                                rel.get("type_item_id")
                                or (rel.get("name") or "").strip()
                                or (rel.get("description") or "").strip()
                                or rel.get("from_region_id")
                                or rel.get("to_region_id"))
                        substantive = [r for r in rel_rows
                                       if _is_substantive(r)]
                        if origin == "case_ref" and substantive \
                                and (explicit_sources - moved_sids):
                            # This relationship was ignored on the original
                            # because other explicit links suppressed it.
                            # Moving it to a reference-only split copy would
                            # activate an unintended whole-source attachment.
                            substantive = []
                        binding = [r for r in rel_rows
                                   if not _is_substantive(r)]
                        if substantive:
                            sub_ids = [r["id"] for r in substantive]
                            for r in substantive:
                                new_from = (new_id if r["from_item_id"] == cid
                                            else r["from_item_id"])
                                new_to = (new_id if r["to_item_id"] == cid
                                          else r["to_item_id"])
                                p.execute(
                                    "UPDATE links SET from_item_id = ?, "
                                    "to_item_id = ?, modified_at = ? "
                                    "WHERE id = ?",
                                    (new_from, new_to, _utcnow(), r["id"]))
                            after_rel = [dict(r) for r in p.query(
                                f"SELECT * FROM links WHERE id IN "
                                f"({','.join('?' for _ in sub_ids)}) "
                                "ORDER BY id", sub_ids)]
                            p.touch()
                            audit_svc.record_command(
                                p, "case.split.relationship_move",
                                event_type="link.updated", item_id=new_id,
                                detail={"from_case": cid, "to_case": new_id,
                                        "source_id": sid,
                                        "links": len(sub_ids)},
                                forward={"op": "restore_rows",
                                         "table": "links",
                                         "rows": after_rel},
                                inverse={"op": "restore_rows",
                                         "table": "links",
                                         "rows": substantive},
                            )
                        if binding:
                            ids = [r["id"] for r in binding]
                            p.execute(
                                f"DELETE FROM links WHERE id IN "
                                f"({','.join('?' for _ in ids)})", ids)
                            p.touch()
                            audit_svc.record_command(
                                p, "case.split.legacy_unlink",
                                event_type="link.deleted", item_id=cid,
                                detail={"case_id": cid, "source_id": sid,
                                        "links": len(ids)},
                                forward={"op": "delete_rows", "table": "links",
                                         "where": {"id": ids}},
                                inverse={"op": "insert_rows", "table": "links",
                                         "rows": binding},
                            )
                    # Imported case-target coding references on the moved
                    # source follow the evidence to the new case.
                    target_refs = [dict(r) for r in p.query(
                        "SELECT * FROM coding_references WHERE code_id = ? "
                        "AND source_id = ? ORDER BY id", (cid, sid))]
                    if target_refs:
                        ref_ids = [r["id"] for r in target_refs]
                        p.execute(
                            f"UPDATE coding_references SET code_id = ? "
                            f"WHERE id IN ({','.join('?' for _ in ref_ids)})",
                            [new_id, *ref_ids])
                        after_refs = [dict(r) for r in p.query(
                            "SELECT * FROM coding_references WHERE "
                            f"id IN ({','.join('?' for _ in ref_ids)}) "
                            "ORDER BY id", ref_ids)]
                        moved_case_refs += len(target_refs)
                        audit_svc.record_command(
                            p, "case.split.case_refs",
                            event_type="reference.reassigned", item_id=new_id,
                            detail={"from_case": cid, "to_case": new_id,
                                    "source_id": sid,
                                    "references": len(ref_ids)},
                            forward={"op": "restore_rows",
                                     "table": "coding_references",
                                     "rows": after_refs},
                            inverse={"op": "restore_rows",
                                     "table": "coding_references",
                                     "rows": target_refs},
                        )
                    moved_sources.append(sid)
        fresh = _require_item(p, new_id)
        _out({"id": new_id, "item_id": new_id, "name": fresh["name"],
              "source_case_id": cid, "values_copied": copied,
              "links_moved": moved_links, "sources_moved": moved_sources,
              "case_references_moved": moved_case_refs,
              "consent_links_copied": len(consent_ids)})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


case_links_app = typer.Typer(no_args_is_help=True,
                             help="Case<->source link maintenance")
case_app.add_typer(case_links_app, name="links")


@case_links_app.command("backfill")
def case_links_backfill_cmd(
    dry_run: bool = typer.Option(False, "--dry-run"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Materialize legacy parent/relationship case bindings as explicit links."""
    _maybe_json(as_json)
    p = None
    try:
        p = _open_readonly() if dry_run else _open()
        _out(cases_svc.backfill_legacy_links(p, dry_run=dry_run))
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


# -- Classification commands ------------------------------------------------

classification_app = typer.Typer(
    no_args_is_help=True,
    help="Classifications, attributes, options and classification sheets")
app.add_typer(classification_app, name="classification")


def _classification_summary(p: Project, cls: dict[str, Any]) -> dict[str, Any]:
    cid = cls["id"]
    attrs = cases_svc.list_attributes(p, cid)
    members = int(p.scalar(
        "SELECT COUNT(*) FROM classifications_members WHERE classification_id = ?",
        (cid,)) or 0)
    return {
        "id": cid, "item_id": cid, "name": cls["name"],
        "kind": cls.get("subtype") or "case",
        "description": cls.get("description") or "",
        "path": cls.get("hierarchical_name") or cls["name"],
        "attribute_count": len(attrs), "member_count": members,
    }


@classification_app.command("list")
def classification_list_cmd(
    as_json: bool = typer.Option(False, "--json"),
):
    """List classifications with attribute and member counts."""
    _maybe_json(as_json)
    p = None
    try:
        p = _open_readonly()
        rows = [_classification_summary(p, c) for c in
                items_svc.list_by_type(p, ItemType.CLASSIFICATION)]
        result = {"total": len(rows), "classifications": rows}
        if _state["json"]:
            _out(result)
        else:
            for c in rows:
                print(f"{c['id']}  {c['name']}  ({c['kind']}, "
                      f"{c['attribute_count']} attrs, {c['member_count']} members)")
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@classification_app.command("show")
def classification_show_cmd(
    ref: str = typer.Argument(..., help="Classification id, path or name"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Show a classification with its attributes, options and members."""
    _maybe_json(as_json)
    p = None
    try:
        p = _open_readonly()
        cid = _resolve_classification(p, ref)
        cls = _require_item(p, cid)
        attrs = []
        for a in cases_svc.list_attributes(p, cid):
            attrs.append({
                **a,
                "id": a["id"],
                "options": [dict(r) for r in p.query(
                    "SELECT id, label, value_key, ordinal, option_kind, active, "
                    "color_argb FROM attribute_options WHERE attribute_id = ? "
                    "ORDER BY ordinal, id", (a["id"],))],
            })
        members = [{"id": r["item_id"], "name": r["name"]} for r in p.query(
            "SELECT m.item_id, i.name FROM classifications_members m "
            "JOIN items i ON i.id = m.item_id WHERE m.classification_id = ? "
            "ORDER BY i.name", (cid,))]
        result = {**_classification_summary(p, cls),
                  "attributes": attrs, "members": members}
        _out(result)
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@classification_app.command("create")
def classification_create_cmd(
    name: str = typer.Argument(..., help="Classification name"),
    kind: str = typer.Option("case", "--kind", help="case | file"),
    description: Optional[str] = typer.Option(None, "--description"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Create a case or file classification."""
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        cls = cases_svc.create_classification(p, name, kind=kind)
        if description is not None:
            _set_item_description(p, cls["id"], description)
            cls = _require_item(p, cls["id"])
        _out(_classification_summary(p, cls))
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@classification_app.command("update")
def classification_update_cmd(
    ref: str = typer.Argument(..., help="Classification id, path or name"),
    name: Optional[str] = typer.Option(None, "--name"),
    description: Optional[str] = typer.Option(None, "--description"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Rename or describe a classification."""
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        cid = _resolve_classification(p, ref)
        if name is None and description is None:
            raise ValueError("at least one of --name/--description is required")
        if name is not None:
            items_svc.rename(p, cid, name)
        if description is not None:
            _set_item_description(p, cid, description)
        _out(_classification_summary(p, _require_item(p, cid)))
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@classification_app.command("delete")
def classification_delete_cmd(
    ref: str = typer.Argument(..., help="Classification id, path or name"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    yes: bool = typer.Option(False, "--yes"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Delete a classification with its attributes, options and values."""
    _maybe_json(as_json)
    p = None
    try:
        p = _open_readonly() if dry_run else _open()
        cid = _resolve_classification(p, ref)
        cls = _require_item(p, cid)
        attrs = cases_svc.list_attributes(p, cid)
        attr_ids = [a["id"] for a in attrs]
        values = 0
        if attr_ids:
            ph = ",".join("?" for _ in attr_ids)
            values = int(p.scalar(
                f"SELECT COUNT(*) FROM attribute_values WHERE attribute_id IN ({ph})",
                attr_ids) or 0)
        members = int(p.scalar(
            "SELECT COUNT(*) FROM classifications_members WHERE classification_id = ?",
            (cid,)) or 0)
        prev = {
            "classification": {"id": cid, "name": cls["name"]},
            "counts": {"attributes": len(attrs), "values": values,
                       "memberships": members},
            "blockers": [], "can_delete": True,
        }
        if not _delete_confirmation(prev, dry_run, yes):
            return
        items_svc.delete(p, cid)
        _out({"deleted": True, "id": cid, "counts": prev["counts"]})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@classification_app.command("attr-add")
def classification_attr_add_cmd(
    ref: str = typer.Argument(..., help="Classification id, path or name"),
    name: str = typer.Argument(..., help="Attribute name"),
    type_: str = typer.Option(
        "text", "--type",
        help="text | integer | float | number | date | boolean | "
             "single_select | multi_select"),
    description: Optional[str] = typer.Option(None, "--description"),
    option: list[str] = typer.Option([], "--option", help="Option label (repeatable)"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Add an attribute definition (with optional select options).

    Example: qualix classification attr-add Participant "Region" --type single_select --option North --option South
    """
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        cid = _resolve_classification(p, ref)
        data_type = _attr_type(type_)
        if option and data_type not in (DataType.SINGLE_SELECT,
                                        DataType.MULTI_SELECT):
            raise ValueError(
                "options are only allowed for single_select and multi_select "
                "attributes")
        labels = [o.strip() for o in option]
        if any(not lab for lab in labels):
            raise ValueError("option labels must not be empty")
        from .services import audit as audit_svc
        # Attribute + all options are one atomic command group: a duplicate
        # option rolls back the attribute and one undo removes everything.
        with p.transaction():
            with audit_svc.command_group(
                    p, "classification.attr_add", target_id=cid):
                attr = cases_svc.create_attribute(
                    p, cid, name, data_type=data_type,
                    description=description or "")
                options = [cases_svc.add_attribute_option(p, attr["id"], lab)
                           for lab in labels]
        _out({**attr, "id": attr["id"], "classification_id": cid,
              "options": options})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@classification_app.command("attr-set")
def classification_attr_set_cmd(
    ref: str = typer.Argument(..., help="Classification id, path or name"),
    attribute: str = typer.Argument(..., help="Attribute id or name"),
    name: Optional[str] = typer.Option(None, "--name"),
    type_: Optional[str] = typer.Option(None, "--type"),
    description: Optional[str] = typer.Option(None, "--description"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Update an attribute definition's name, type or description."""
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        cid = _resolve_classification(p, ref)
        attr_id = _resolve_attribute(p, attribute, cid)
        if name is None and type_ is None and description is None:
            raise ValueError(
                "at least one of --name/--type/--description is required")
        data_type = _attr_type(type_) if type_ is not None else None
        attr = cases_svc.update_attribute(
            p, attr_id, name=name, data_type=data_type,
            description=description)
        _out({**attr, "id": attr_id, "classification_id": cid})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@classification_app.command("attr-delete")
def classification_attr_delete_cmd(
    ref: str = typer.Argument(..., help="Classification id, path or name"),
    attribute: str = typer.Argument(..., help="Attribute id or name"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    yes: bool = typer.Option(False, "--yes"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Delete an attribute definition (with its options and values)."""
    _maybe_json(as_json)
    p = None
    try:
        p = _open_readonly() if dry_run else _open()
        cid = _resolve_classification(p, ref)
        attr_id = _resolve_attribute(p, attribute, cid)
        prev = cases_svc.attribute_delete_preview(p, attr_id)
        if not _delete_confirmation(prev, dry_run, yes):
            return
        result = cases_svc.delete_attribute(p, attr_id)
        _out(result)
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@classification_app.command("attr-option-add")
def classification_attr_option_add_cmd(
    ref: str = typer.Argument(..., help="Classification id, path or name"),
    attribute: str = typer.Argument(..., help="Attribute id or name"),
    label: str = typer.Argument(..., help="Option label"),
    kind: str = typer.Option(
        "value", "--kind", help="value | unassigned | not_applicable"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Append an option to a single_select/multi_select attribute."""
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        cid = _resolve_classification(p, ref)
        attr_id = _resolve_attribute(p, attribute, cid)
        opt = cases_svc.add_attribute_option(
            p, attr_id, label, option_kind=kind)
        _out({**opt, "id": opt["id"], "classification_id": cid})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@classification_app.command("attr-option-remove")
def classification_attr_option_remove_cmd(
    ref: str = typer.Argument(..., help="Classification id, path or name"),
    attribute: str = typer.Argument(..., help="Attribute id or name"),
    label: str = typer.Argument(..., help="Option label or value_key"),
    on_in_use: str = typer.Option(
        "retire", "--on-in-use", help="retire | reject | clear"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Retire, reject or clear-and-remove an attribute option."""
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        cid = _resolve_classification(p, ref)
        attr_id = _resolve_attribute(p, attribute, cid)
        result = cases_svc.remove_attribute_option(
            p, attr_id, label, on_in_use=on_in_use)
        _out({**result, "id": result["id"], "classification_id": cid})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()



def _protected_project_paths(p: Project) -> list[Path]:
    base = Path(getattr(p, "path", None) or _path())
    try:
        resolved = base.resolve()
    except OSError:
        resolved = base.absolute()
    return [Path(str(resolved) + suffix)
            for suffix in ("", "-wal", "-shm", "-journal")]


def _same_output_path(a: Path, b: Path) -> bool:
    try:
        if os.path.normcase(os.path.realpath(str(a))) == \
                os.path.normcase(os.path.realpath(str(b))):
            return True
    except OSError:
        pass
    try:
        if a.exists() and b.exists() and os.path.samefile(a, b):
            return True
    except OSError:
        pass
    return False


def _refuse_protected_output(p: Project, target: Path) -> None:
    for protected in _protected_project_paths(p):
        if _same_output_path(target, protected):
            raise ValueError(
                "refusing to write a sheet over the project database or its "
                f"journal files: {target}")


@classification_app.command("sheet-export")
def classification_sheet_export_cmd(
    ref: str = typer.Argument(..., help="Classification id, path or name"),
    out: str = typer.Argument(..., help="Output path (.csv/.tsv/.xlsx) or '-' for stdout"),
    fmt: Optional[str] = typer.Option(None, "--format", help="csv | tsv | xlsx"),
    layout: str = typer.Option("wide", "--layout", help="wide | long"),
    include_unclassified: bool = typer.Option(
        True, "--include-unclassified/--exclude-unclassified"),
    redaction: str = typer.Option(
        "none", "--redaction", help="none | masked | consented"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Export a classification sheet to CSV/TSV/XLSX.

    Example: qualix classification sheet-export Participant sheet.csv --redaction masked
    """
    _maybe_json(as_json)
    p = None
    try:
        p = _open_readonly()
        cid = _resolve_classification(p, ref)
        if layout not in ("wide", "long"):
            raise ValueError("layout must be wide or long")
        if layout == "long":
            raise ValueError(
                "long layout is not supported by this exporter; use --layout wide")
        if not include_unclassified:
            raise ValueError(
                "--exclude-unclassified is not supported by this exporter")
        if out == "-":
            format_ = (fmt or "csv").strip().lower()
            if format_ not in ("csv", "tsv"):
                raise ValueError(
                    "stdout output supports csv or tsv; pass a .xlsx file path")
            if _state["json"]:
                raise ValueError("--json cannot be combined with '-' output")
            payload, filename, _media = cases_svc.export_sheet(
                p, cid, format=format_, redaction=redaction)
            sys.stdout.buffer.write(payload)
            sys.stdout.flush()
            return
        target = Path(out)
        ext = target.suffix.lower()
        inferred = {".xlsx": "xlsx", ".tsv": "tsv", ".csv": "csv"}.get(ext)
        if inferred is None:
            raise ValueError(
                "output path must end with .csv, .tsv or .xlsx: " + out)
        format_ = (fmt or inferred).strip().lower()
        if format_ not in ("csv", "tsv", "xlsx"):
            raise ValueError("format must be csv, tsv or xlsx")
        if format_ != inferred:
            raise ValueError(
                f"format {format_!r} does not match output extension {ext!r}")
        if target.exists() and target.is_dir():
            raise ValueError(f"output path is a directory: {out}")
        _refuse_protected_output(p, target)
        payload, filename, _media = cases_svc.export_sheet(
            p, cid, format=format_, redaction=redaction)
        if target.parent and not target.parent.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        _out({"id": cid, "classification_id": cid, "path": str(target),
              "bytes": len(payload), "filename": filename,
              "format": format_, "redaction": redaction})
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


def _load_json_arg(raw: str, *, name: str) -> Any:
    text = raw.strip()
    if text.startswith("@"):
        path = Path(text[1:])
        if not path.is_file():
            raise ValueError(f"{name} file not found: {path}")
        text = path.read_text(encoding="utf-8-sig")
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ValueError(f"{name} must be valid JSON: {exc}")


@classification_app.command("sheet-import")
def classification_sheet_import_cmd(
    ref: str = typer.Argument(..., help="Classification id, path or name"),
    file: str = typer.Argument(..., help="CSV/TSV/XLSX sheet file"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    create_missing: bool = typer.Option(
        True, "--create-missing/--no-create-missing"),
    on_unknown_option: str = typer.Option(
        "reject", "--on-unknown-option", help="create | reject | clear"),
    separator: str = typer.Option(
        ";", "--separator", help="Multi-select cell separator (default ';')"),
    layout: str = typer.Option("auto", "--layout", help="auto | wide"),
    types: Optional[str] = typer.Option(
        None, "--types", help="JSON map attribute name -> data type for created attributes"),
    yes: bool = typer.Option(False, "--yes",
                             help="Apply the import (default applies unless --dry-run)"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Preview or apply a classification sheet import.

    Example: qualix classification sheet-import Participant sheet.csv --dry-run
    """
    _maybe_json(as_json)
    from .services import audit as audit_svc
    if layout not in ("auto", "wide", "long"):
        _fail(ValueError("layout must be auto, wide or long"))
        return
    if layout == "long":
        _fail(ValueError("long layout is not supported by this importer"))
        return
    if not separator or len(separator) > 8:
        _fail(ValueError("--separator must be a non-empty string (1-8 characters)"))
        return
    unknown_map = {"reject": "error", "error": "error", "create": "create",
                   "clear": "clear"}
    unknown = unknown_map.get((on_unknown_option or "").strip().lower())
    if unknown is None:
        _fail(ValueError("on-unknown-option must be create, reject or clear"))
        return

    def create_typed(p: Project, cid: str,
                     type_map: dict[str, str]) -> None:
        if not (create_missing and type_map):
            return
        existing_names = {
            (a["name"] or "").casefold()
            for a in cases_svc.list_attributes(p, cid)}
        for attr_name, dt in type_map.items():
            if attr_name.strip().casefold() not in existing_names:
                cases_svc.create_attribute(p, cid, attr_name.strip(),
                                           data_type=dt)

    p = None
    try:
        src_path = Path(file)
        if not src_path.is_file():
            raise KeyError(f"sheet file not found: {file}")
        data = src_path.read_bytes()
        type_map: dict[str, str] = {}
        strict_types: dict[str, str] = {}
        if types:
            parsed = _load_json_arg(types, name="--types")
            if not isinstance(parsed, dict):
                raise ValueError("--types must be a JSON object")
            for k, v in parsed.items():
                name_key = str(k)
                spec = str(v).strip().lower()
                dt = _attr_type(spec)
                type_map[name_key] = dt
                if dt == DataType.NUMBER and spec in ("integer", "int"):
                    strict_types[name_key] = "integer"
        if dry_run:
            if type_map and create_missing:
                # Validate against the typed attributes without committing
                # them: run the preview inside a transaction that is rolled
                # back via the sentinel exception.
                class _PreviewRollback(Exception):
                    pass

                p = _open()
                preview: dict[str, Any] | None = None
                try:
                    with p.transaction():
                        cid = _resolve_classification(p, ref)
                        create_typed(p, cid, type_map)
                        preview = cases_svc.sheet_preview(
                            p, cid, data, src_path.name,
                            create_missing=create_missing,
                            unknown_option=unknown, separator=separator,
                            strict_types=strict_types)
                        raise _PreviewRollback()
                except _PreviewRollback:
                    pass
                assert preview is not None
                _out({"dry_run": True, "id": cid, "classification_id": cid,
                      "file": str(src_path), "preview": preview})
                return
            p = _open_readonly()
            cid = _resolve_classification(p, ref)
            preview = cases_svc.sheet_preview(
                p, cid, data, src_path.name, create_missing=create_missing,
                unknown_option=unknown, separator=separator,
                strict_types=strict_types)
            _out({"dry_run": True, "id": cid, "classification_id": cid,
                  "file": str(src_path), "preview": preview})
            return
        p = _open()
        cid = _resolve_classification(p, ref)
        # One transaction + command group: typed attribute creation, preview
        # validation and the import all roll back together on any error.
        with p.transaction():
            with audit_svc.command_group(
                    p, "classification.sheet_import", target_id=cid):
                create_typed(p, cid, type_map)
                preview = cases_svc.sheet_preview(
                    p, cid, data, src_path.name,
                    create_missing=create_missing, unknown_option=unknown,
                    separator=separator, strict_types=strict_types)
                if preview.get("errors"):
                    raise ValueError(
                        "sheet has validation errors: " + "; ".join(
                            f"row {e.get('row')} {e.get('column')}: {e.get('error')}"
                            for e in preview["errors"][:10]))
                result = cases_svc.apply_sheet(
                    p, cid, data, src_path.name,
                    create_missing=create_missing, unknown_option=unknown,
                    separator=separator, strict_types=strict_types)
        _out({"applied": True, "id": cid, "classification_id": cid,
              "file": str(src_path), "result": result})
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


# -- Comparative analysis: compare & crosstab -------------------------------

def _resolve_attribute_any(p: Project, ref: str) -> str:
    """Resolve an attribute across all classifications by id or unique name."""
    attr = cases_svc.get_attribute(p, ref)
    if attr is not None:
        return attr["id"]
    needle = ref.strip().casefold()
    matches = [a for a in (dict(r) for r in p.query(
        "SELECT * FROM attributes ORDER BY name, id"))
        if (a["name"] or "").casefold() == needle]
    if len(matches) == 1:
        return matches[0]["id"]
    if len(matches) > 1:
        raise ValueError(f"ambiguous attribute name: {ref}")
    raise KeyError(f"attribute not found: {ref}")


def _resolve_descriptor(p: Project, desc: Any) -> dict[str, Any]:
    """Normalise a matrix/compare descriptor, resolving paths and names."""
    if not isinstance(desc, dict):
        raise ValueError("rows/columns descriptors must be JSON objects")
    d = dict(desc)
    kind = d.get("kind")
    if kind is None:
        if "code" in d:
            d["kind"] = "code"
            d["path"] = d.pop("code")
        elif "attribute" in d or "attribute_id" in d or "attribute_path" in d:
            d["kind"] = "attribute_value"
        elif "ids" in d or "paths" in d:
            d["kind"] = "items"
        else:
            d["kind"] = "code"
        kind = d["kind"]
    if kind == "code":
        if "path" in d and d["path"] is not None:
            d["id"] = _resolve_item(p, str(d["path"]))
        if d.get("id") is not None:
            cid = items_svc.get(p, str(d["id"]))
            if cid is None:
                cid = items_svc.find_by_path(p, str(d["id"]))
            if cid is None:
                raise KeyError(f"code not found: {d['id']}")
            if cid["type"] != ItemType.CODE:
                raise ValueError(f"item {d['id']} is not a code")
            d["id"] = cid["id"]
        if d.get("ids") is not None:
            if not isinstance(d["ids"], list):
                raise ValueError("code descriptor 'ids' must be a list")
            resolved = []
            for ref in d["ids"]:
                item = items_svc.get(p, str(ref)) or items_svc.find_by_path(p, str(ref))
                if item is None or item["type"] != ItemType.CODE:
                    raise KeyError(f"code not found: {ref}")
                resolved.append(item["id"])
            d["ids"] = resolved
        if not d.get("id") and not d.get("ids"):
            raise ValueError("code descriptor requires 'id', 'ids' or 'path'")
        # Emit a strict canonical descriptor: the service rejects unknown
        # fields such as the convenience 'path' / 'code' aliases.
        out: dict[str, Any] = {"kind": "code"}
        if d.get("id") is not None:
            out["id"] = d["id"]
        if d.get("ids") is not None:
            out["ids"] = d["ids"]
        if "include_children" in d:
            out["include_children"] = d["include_children"]
        return out
    if kind == "attribute_value":
        attr_ref = d.get("attribute_id") or d.get("attribute") or d.get("attribute_path")
        if not attr_ref:
            raise ValueError("attribute_value descriptor requires an attribute")
        out = {"kind": "attribute_value",
               "attribute_id": _resolve_attribute_any(p, str(attr_ref))}
        if d.get("unassigned"):
            out["unassigned"] = True
        if "value" in d and d.get("value") is not None:
            out["value"] = d["value"]
        if "values" in d and d.get("values") is not None:
            out["values"] = d["values"]
        if "op" in d and d.get("op") is not None:
            out["op"] = d["op"]
        if not (out.get("unassigned") or "value" in out or "values" in out):
            raise ValueError(
                "attribute_value descriptor requires 'value', 'values' or 'unassigned'")
        return out
    if kind == "items":
        ids = d.get("ids")
        if ids is None and d.get("paths") is not None:
            ids = d["paths"]
        if not isinstance(ids, list) or not ids:
            raise ValueError("items descriptor requires a non-empty 'ids' or 'paths' list")
        resolved = []
        for ref in ids:
            item = items_svc.get(p, str(ref)) or items_svc.find_by_path(p, str(ref))
            if item is None:
                raise KeyError(f"item not found: {ref}")
            resolved.append(item["id"])
        return {"kind": "items", "ids": resolved}
    raise ValueError(f"unsupported operand kind: {kind}")


def _percentages(cells: list[list[float]], mode: str) -> list[list[float]]:
    n_rows = len(cells)
    n_cols = len(cells[0]) if cells else 0
    out: list[list[float]] = [[0.0] * n_cols for _ in range(n_rows)]
    if mode == "column":
        totals = [sum(cells[r][c] for r in range(n_rows)) for c in range(n_cols)]
        for r in range(n_rows):
            for c in range(n_cols):
                out[r][c] = (cells[r][c] / totals[c]) if totals[c] else 0.0
    else:
        for r in range(n_rows):
            total = sum(cells[r])
            for c in range(n_cols):
                out[r][c] = (cells[r][c] / total) if total else 0.0
    return out


def _print_matrix(result: dict[str, Any]) -> None:
    rows = result.get("rows") or []
    cols = result.get("columns") or []
    cells = result.get("cells") or []
    print("rows: " + ", ".join(str(r) for r in rows))
    print("columns: " + ", ".join(str(c) for c in cols))
    for r_idx, row in enumerate(cells):
        label = rows[r_idx] if r_idx < len(rows) else str(r_idx)
        print(f"{label}: " + ", ".join(
            f"{cols[c] if c < len(cols) else c}={value}"
            for c, value in enumerate(row)))


def _compare_core(p: Project, rows: list[dict[str, Any]],
                  columns: list[dict[str, Any]], metric: str,
                  scope_ids: list[str] | None) -> dict[str, Any]:
    if not rows or not columns:
        raise ValueError("rows and columns must not be empty")
    if metric == "references":
        # Distinct reference identities per cell regardless of matrix shape
        # or operand orientation (code x attribute uses the crosstab rule).
        cells = cases_svc.compare_reference_cells(
            p, rows, columns, scope_ids=scope_ids)
        return {"rows": cells, "columns": None,
                "cells": cells, "metric": metric}
    if metric in ("sources", "characters"):
        res = queries_svc.matrix_coding(
            p, rows, columns, scope_ids=scope_ids, count=metric)
        return {"rows": res["cells"], "columns": None,
                "cells": res["cells"], "metric": metric}
    if metric in ("cases", "items"):
        # Span-aware object counts; scope_ids may include cases (restricted to
        # their attachment ranges) as well as folders/sources/codes.
        cells = cases_svc.case_metric_cells(
            p, rows, columns, scope_ids=scope_ids)
        return {"rows": cells, "columns": None, "cells": cells, "metric": metric}
    raise ValueError(
        "metric must be one of: references, cases, sources, characters, items")


@case_links_app.command("list")
def case_links_list_cmd(
    case_ref: str = typer.Argument(..., help="Case id, path or unique name"),
    as_json: bool = typer.Option(False, "--json"),
):
    """List explicit and legacy source bindings for a case."""
    _maybe_json(as_json)
    p = None
    try:
        p = _open_readonly()
        cid = _resolve_case(p, case_ref)
        _out(cases_svc.list_source_links(p, cid))
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@case_app.command("clear-attributes")
def case_clear_attributes_cmd(
    case_ref: str = typer.Argument(..., help="Case id, path or unique name"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Clear every attribute value on a case."""
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        cid = _resolve_case(p, case_ref)
        seen: dict[str, int] = {}
        for v in cases_svc.values_for_item(p, cid):
            seen[v["attribute_id"]] = seen.get(v["attribute_id"], 0) + 1
        cleared = 0
        if seen:
            from .services import audit as audit_svc
            with p.transaction():
                with audit_svc.command_group(
                        p, "case.clear_attributes", target_id=cid):
                    for attr_id in seen:
                        cleared += _clear_attr(p, attr_id, cid)
        _out({"id": cid, "cleared": cleared})
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@app.command("compare")
def compare_cmd(
    rows_json: str = typer.Option(..., "--rows-json",
                                  help="JSON array of row descriptors (or @file.json)"),
    columns_json: str = typer.Option(..., "--columns-json",
                                     help="JSON array of column descriptors (or @file.json)"),
    metric: str = typer.Option("references", "--metric",
                               help="references | cases | sources | characters | items"),
    scope: list[str] = typer.Option([], "--scope", help="Scope path (repeatable)"),
    include_unassigned: bool = typer.Option(False, "--include-unassigned",
                                            help="Include unassigned attribute values"),
    percentages: Optional[str] = typer.Option(
        None, "--percentages", help="column | row"),
    save: Optional[str] = typer.Option(None, "--save", help="Save as matrix NAME"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Run a comparison matrix from JSON row/column descriptors.

    Example: qualix compare --rows-json '[{"code":"Economy/Fishing"}]' --columns-json '[{"attribute":"Community","value":"North"}]'
    """
    _maybe_json(as_json)
    p = None
    try:
        if percentages is not None and percentages not in ("column", "row"):
            raise ValueError("percentages must be column or row")
        rows_spec = _load_json_arg(rows_json, name="--rows-json")
        cols_spec = _load_json_arg(columns_json, name="--columns-json")
        if not isinstance(rows_spec, list) or not isinstance(cols_spec, list):
            raise ValueError("rows-json and columns-json must be JSON arrays")
        p = _open_readonly() if not save else _open()
        rows = [_resolve_descriptor(p, d) for d in rows_spec]
        columns = [_resolve_descriptor(p, d) for d in cols_spec]
        scope_ids = [_resolve_item(p, s) for s in scope] if scope else None
        core = _compare_core(p, rows, columns, metric, scope_ids)
        cells = core["cells"]
        result: dict[str, Any] = {
            "rows": _descriptor_labels(p, rows),
            "columns": _descriptor_labels(p, columns),
            "row_descriptors": rows,
            "column_descriptors": columns,
            "cells": cells,
            "metric": metric,
            "scope_ids": scope_ids or [],
        }
        if include_unassigned and any(
                d["kind"] == "attribute_value" for d in columns):
            # Informational: expose values present in data but not requested.
            present: list[str] = []
            for d in columns:
                if d["kind"] == "attribute_value":
                    for val in cases_svc.distinct_values(p, d["attribute_id"]):
                        if val not in present:
                            present.append(val)
            result["available_values"] = present
        if percentages is not None:
            result["percentages"] = {
                "mode": percentages,
                "cells": _percentages(cells, percentages),
            }
        if save:
            saved = matrices_svc.save(
                p, save, matrix_type="coding",
                config={"kind": "compare", "rows": rows, "columns": columns,
                        "count": metric, "scope_ids": scope_ids,
                        "percentages": percentages},
                data={"rows": result["rows"], "columns": result["columns"],
                      "cells": cells, "metric": metric})
            result["id"] = saved.get("item_id")
            result["matrix_id"] = saved.get("item_id")
            result["saved"] = saved.get("name")
        if _state["json"]:
            _out(result)
        else:
            _print_matrix(result)
            if "saved" in result:
                print(f"saved matrix: {result['id']}")
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


def _descriptor_labels(p: Project, descs: list[dict[str, Any]]) -> list[str]:
    return [queries_svc.descriptor_label(p, d) for d in descs]


@app.command("crosstab")
def crosstab_cmd(
    code: list[str] = typer.Option([], "--code", help="Code id/path/name (repeatable)"),
    by_attribute: str = typer.Option(..., "--by-attribute",
                                     help="Attribute id or unique name"),
    metric: str = typer.Option("references", "--metric",
                               help="references | sources | cases | characters"),
    scope: list[str] = typer.Option([], "--scope", help="Scope path (repeatable)"),
    save: Optional[str] = typer.Option(None, "--save", help="Save as matrix NAME"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Crosstab codes by the values of a select attribute.

    Example: qualix crosstab --code "Economy/Fishing" --by-attribute "Community" --metric references --save "Fishing by community"
    """
    _maybe_json(as_json)
    if metric not in ("references", "sources", "cases", "characters"):
        _fail(ValueError("metric must be one of: references, sources, characters, cases"))
        return
    if not code:
        _fail(ValueError("at least one --code is required"))
        return
    p = None
    try:
        p = _open_readonly() if not save else _open()
        attr_id = _resolve_attribute_any(p, by_attribute)
        values = cases_svc.distinct_values(p, attr_id)
        rows: list[dict[str, Any]] = []
        row_labels: list[str] = []
        for ref in code:
            item = items_svc.get(p, ref)
            if item is None:
                found = None
                for c in items_svc.list_by_type(p, ItemType.CODE):
                    if (c["name"] or "").casefold() == ref.strip().casefold() \
                            or (c.get("hierarchical_name") or "").casefold() == ref.strip().casefold():
                        if found is not None:
                            raise ValueError(f"ambiguous code: {ref}")
                        found = c
                item = found
            if item is None:
                raise KeyError(f"code not found: {ref}")
            if item["type"] != ItemType.CODE:
                raise ValueError(f"item {ref} is not a code")
            rows.append({"kind": "code", "id": item["id"]})
            row_labels.append(item.get("hierarchical_name") or item["name"])
        columns = [{"kind": "attribute_value", "attribute_id": attr_id,
                    "value": val} for val in values]
        scope_ids = [_resolve_item(p, s) for s in scope] if scope else None
        if metric == "cases":
            # Span-aware: a case counts only when its attached ranges overlap
            # the code's references; case scopes restrict refs to the scope
            # case's own attachment ranges.
            cells = cases_svc.case_metric_cells(
                p, rows, columns, scope_ids=scope_ids)
            core = {"cells": cells}
        elif metric == "references":
            # Distinct reference identities per cell (not merged intervals);
            # categories expand to descendant refs and case scopes filter refs.
            cells = cases_svc.crosstab_reference_cells(
                p, rows, columns, scope_ids=scope_ids)
            core = {"cells": cells}
        else:
            core = _compare_core(p, rows, columns, metric, scope_ids)
        result: dict[str, Any] = {
            "rows": row_labels,
            "columns": values,
            "row_descriptors": rows,
            "column_descriptors": columns,
            "cells": core["cells"],
            "metric": metric,
            "attribute_id": attr_id,
            "scope_ids": scope_ids or [],
        }
        if save:
            saved = matrices_svc.save(
                p, save, matrix_type="coding",
                config={"kind": "crosstab", "rows": rows, "columns": columns,
                        "count": metric, "scope_ids": scope_ids,
                        "attribute_id": attr_id, "attribute_values": values},
                data={"rows": row_labels, "columns": values,
                      "cells": core["cells"], "metric": metric})
            result["id"] = saved.get("item_id")
            result["matrix_id"] = saved.get("item_id")
            result["saved"] = saved.get("name")
        if _state["json"]:
            _out(result)
        else:
            _print_matrix(result)
            if "saved" in result:
                print(f"saved matrix: {result['id']}")
    except (ValueError, KeyError, ConflictError, PermissionError,
            sqlite3.DatabaseError, OSError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


codebook_app = typer.Typer(no_args_is_help=True, help="Manage the code tree, merge/split, import/export codebooks")
app.add_typer(codebook_app, name="codebook")


@codebook_app.command("dependencies")
def codebook_dependencies_cmd(
    code_ref: str = typer.Argument(..., help="Code id or name/path"),
    children: bool = typer.Option(False, "--children", help="Include descendant codes"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Show saved analyses that reference a code before deleting it."""
    from .services import codebook as codebook_svc

    p = None
    try:
        p = _open_readonly()
        cid = _resolve(p, code_ref)
        result = codebook_svc.dependencies(p, [cid], include_children=children)
        if as_json or _state["json"]:
            print(json.dumps(result, ensure_ascii=False, indent=1))
        else:
            counts = result.get("counts") or {}
            print(f"code: {code_ref}  refs={counts.get('references', 0)}")
            print("dependents: " + json.dumps(result.get("details"),
                                             ensure_ascii=False))
            if result.get("blockers"):
                print("blockers: " + ", ".join(result["blockers"]))
            if result.get("warnings"):
                print("warnings: " + ", ".join(result["warnings"]))
    except (ValueError, KeyError, ConflictError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@codebook_app.command("tree")
def codebook_tree_cmd(
    include_folders: bool = typer.Option(True, "--folders/--no-folders",
                                         help="Include code folders"),
    coder: Optional[str] = typer.Option(None, "--coder",
                                        help="Coder selector (ai, human, user id, all)"),
    sort: str = typer.Option("path", "--sort", help="path | name | references"),
    include_empty: bool = typer.Option(True, "--empty/--no-empty",
                                       help="Include codes with no references"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Show the codebook tree with own and roll-up reference counts."""
    from .services import codebook as codebook_svc

    p = None
    try:
        p = _open_readonly()
        result = codebook_svc.tree(
            p, include_folders=include_folders, coder=coder, sort=sort,
            include_empty=include_empty)
        if as_json or _state["json"]:
            print(json.dumps(result, ensure_ascii=False, indent=1))
        else:
            for node in result["flat"]:
                own = node["counts"]["own"]
                roll = node["counts"]["rollup"]
                role = "" if node["type"] == "folder" else (
                    " [category]" if node["role"] == "category" else "")
                agg = " Σ" if node["aggregate"] else ""
                extra = ""
                if roll["references"] != own["references"] or node["type"] == "folder":
                    extra = f"  Σ {roll['references']} refs"
                print(f"{'  ' * node['depth']}{node['name']}  "
                      f"({own['references']} refs){extra}{role}{agg}")
            for warning in result.get("warnings") or []:
                print(f"warning: {warning}")
    except (ValueError, KeyError, ConflictError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@codebook_app.command("delete")
def codebook_delete_cmd(
    code_ref: str = typer.Argument(..., help="Code id or name/path"),
    strategy: str = typer.Option("delete_subtree", "--strategy",
                                 help="delete_subtree | promote_children"),
    reassign_to: Optional[str] = typer.Option(None, "--reassign-to"),
    child_conflict: str = typer.Option("fail", "--child-conflict",
                                       help="fail | rename"),
    update_autonomy_policy: bool = typer.Option(
        False, "--update-autonomy-policy",
        help="Explicitly remove deleted ids from AI autonomy allow/deny lists"),
    dry_run: bool = typer.Option(False, "--dry-run",
                                 help="Print the delete preview without deleting"),
    fingerprint: Optional[str] = typer.Option(
        None, "--fingerprint", help="Preview fingerprint for optimistic check"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Delete a code safely, cleaning or blocking dependent saved analyses.

    Example: qualix codebook delete "Theme B" --dry-run --json
    """
    _maybe_json(as_json)
    from .services import codebook as codebook_svc

    p = None
    try:
        p = _open_readonly() if dry_run else _open()
        cid = _resolve(p, code_ref)
        if dry_run:
            _out(codebook_svc.preview_delete(
                p, cid, strategy=strategy,
                reassign_to=_resolve(p, reassign_to) if reassign_to else None,
                child_conflict=child_conflict))
            return
        result = codebook_svc.delete_code(
            p, cid, strategy=strategy, child_conflict=child_conflict,
            reassign_to=_resolve(p, reassign_to) if reassign_to else None,
            update_dependents=True,
            update_autonomy_policy=update_autonomy_policy,
            expected_fingerprint=fingerprint)
        _out(result)
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


# -- Coding & codebook CLI families (GAP-CODE-11) ---------------------------

def _parse_cli_color(value: Optional[str]) -> Optional[int]:
    """Parse #RRGGBB or #AARRGGBB into an unsigned ARGB integer."""
    if value is None:
        return None
    raw = str(value).strip()
    if raw.startswith("#"):
        raw = raw[1:]
    if len(raw) not in (6, 8) or any(
            ch not in "0123456789abcdefABCDEF" for ch in raw):
        raise ValueError("color must be #RRGGBB or #AARRGGBB")
    rgb = int(raw, 16)
    return rgb if len(raw) == 8 else (0xFF000000 | rgb)


def _resolve_code_ref(p: Project, ref: str, *, allow_name: bool = True) -> str:
    """Resolve a code by id, path, or (optionally) a unique leaf name."""
    text = str(ref or "").strip()
    if not text:
        raise ValueError("code reference must not be empty")
    item = items_svc.get(p, text) or items_svc.find_by_path(p, text)
    if item is not None:
        if item["type"] != ItemType.CODE:
            raise ValueError(f"item is not a code: {ref}")
        return item["id"]
    if allow_name:
        key = text.casefold()
        matches = [row for row in items_svc.list_by_type(p, ItemType.CODE)
                   if (row["name"] or "").casefold() == key]
        if len(matches) == 1:
            return matches[0]["id"]
        if len(matches) > 1:
            paths = ", ".join(sorted(
                (m.get("hierarchical_name") or m["name"]) for m in matches))
            raise ValueError(
                f"ambiguous code name: {ref} (matches: {paths}); use the path")
    raise KeyError(f"code not found: {ref}")


def _resolve_tree_ref(p: Project, ref: str) -> str:
    """Resolve a code or folder by id, path or unique leaf name."""
    text = str(ref or "").strip()
    if not text:
        raise ValueError("item reference must not be empty")
    item = items_svc.get(p, text) or items_svc.find_by_path(p, text)
    if item is None:
        key = text.casefold()
        candidates = (items_svc.list_by_type(p, ItemType.CODE)
                      + items_svc.list_by_type(p, ItemType.FOLDER))
        matches = [row for row in candidates
                   if (row["name"] or "").casefold() == key]
        if len(matches) == 1:
            item = matches[0]
        elif len(matches) > 1:
            raise ValueError(f"ambiguous item name: {ref}; use the path")
    if item is None:
        raise KeyError(f"item not found: {ref}")
    if item["type"] not in (ItemType.CODE, ItemType.FOLDER):
        raise ValueError(f"item is not a code or folder: {ref}")
    return item["id"]


def _resolve_source_ref(p: Project, ref: str) -> str:
    """Resolve a source by id, path or unique leaf name."""
    text = str(ref or "").strip()
    if not text:
        raise ValueError("source reference must not be empty")
    item = items_svc.get(p, text) or items_svc.find_by_path(p, text)
    if item is None:
        key = text.casefold()
        matches = [row for row in items_svc.list_by_type(p, ItemType.SOURCE)
                   if (row["name"] or "").casefold() == key]
        if len(matches) == 1:
            item = matches[0]
        elif len(matches) > 1:
            raise ValueError(f"ambiguous source name: {ref}; use the path")
    if item is None:
        raise KeyError(f"source not found: {ref}")
    if item["type"] != ItemType.SOURCE:
        raise ValueError(f"item is not a source: {ref}")
    return item["id"]


def _validate_created_by(p: Project, created_by: Optional[str]) -> None:
    if created_by is None:
        return
    if not isinstance(created_by, str) or not created_by.strip():
        raise ValueError("created_by must be a non-empty string")
    if p.query_one("SELECT 1 FROM users WHERE id = ?", (created_by,)) is None:
        raise ValueError(f"created_by user not found: {created_by!r}")


def _parse_span_range(raw: str, *, flag: str = "range") -> tuple[int, int]:
    """Parse START:END (end exclusive) into (start, length)."""
    parts = str(raw or "").split(":")
    if len(parts) != 2:
        raise ValueError(f"--{flag} must be START:END (end exclusive)")
    try:
        start, end = int(parts[0]), int(parts[1])
    except ValueError:
        raise ValueError(f"--{flag} must be START:END with integer offsets")
    if start < 0 or end <= start:
        raise ValueError(f"--{flag} must satisfy 0 <= START < END")
    return start, end - start


def _paragraph_bounds(text: str) -> list[tuple[int, int]]:
    """Character bounds of non-empty paragraphs (blank-line separated)."""
    bounds: list[tuple[int, int]] = []
    pos = 0
    for match in re.finditer(r"(?:\r?\n)[ \t]*(?:\r?\n)+", text):
        bounds.append((pos, match.start()))
        pos = match.end()
    bounds.append((pos, len(text)))
    return [(s, e) for s, e in bounds if text[s:e].strip()]


def _span_text(p: Project, source_id: str, region_id: Optional[str]) -> str:
    if region_id:
        region = sources_svc.get_region(p, region_id)
        if region is None:
            raise KeyError(f"region not found: {region_id}")
        if region["source_id"] != source_id:
            raise ValueError("region does not belong to this source")
        return region["text"] or ""
    src = sources_svc.get(p, source_id)
    if src is None:
        raise KeyError(f"source not found: {source_id}")
    return src["plain_text"] or ""


def _ref_payload(p: Project, ref: Any) -> Any:
    if not isinstance(ref, dict):
        return ref
    out = dict(ref)
    if "source_id" in out and "start_x" in out:
        out["coded_text"] = coding_svc.coded_text(p, out)
    return out


def _emit_result(payload: dict, human: Optional[str] = None) -> None:
    if _state["json"] or human is None:
        _out(payload)
    else:
        print(human)


coding_app = typer.Typer(no_args_is_help=True,
                         help="Code, uncode and manage references")
app.add_typer(coding_app, name="coding")


@coding_app.command("assign")
def coding_assign_cmd(
    code: Optional[list[str]] = typer.Option(
        None, "--code", help="Code id, path or unique name (repeatable)"),
    new_code: Optional[list[str]] = typer.Option(
        None, "--new-code", help="Create this new code and assign it (repeatable)"),
    source: Optional[list[str]] = typer.Option(
        None, "--source", help="Source id, path or unique name (repeatable)"),
    whole: bool = typer.Option(False, "--whole",
                               help="Code the whole source text"),
    range_: Optional[str] = typer.Option(
        None, "--range", help="Character range START:END (end exclusive)"),
    paragraphs: Optional[str] = typer.Option(
        None, "--paragraphs", help="Paragraph range A-B (1-based, inclusive)"),
    target: Optional[list[str]] = typer.Option(
        None, "--target", help="SOURCE:START:END target (repeatable)"),
    region: Optional[str] = typer.Option(None, "--region", help="Region id"),
    allow_duplicate: bool = typer.Option(
        False, "--allow-duplicate",
        help="Create another reference even if already coded by this coder"),
    dry_run: bool = typer.Option(False, "--dry-run",
                                 help="Validate and print the plan only"),
    acknowledge_consent: bool = typer.Option(
        False, "--acknowledge-consent",
        help="Acknowledge that the source may have consent restrictions"),
    created_by: Optional[str] = typer.Option(None, "--created-by"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Assign one or more codes to passages across sources.

    Example: qualix coding assign --code "Theme A" --source Interview --whole
    Example: qualix coding assign --code A --code B --source Doc --range 10:20
    """
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        _validate_created_by(p, created_by)
        code_refs = list(code or [])
        new_names: list[str] = []
        for raw_name in (new_code or []):
            clean = (raw_name or "").strip()
            if not clean:
                raise ValueError("--new-code must not be empty")
            new_names.append(items_svc.normalize_name(clean, kind="code"))
        if not code_refs and not new_names:
            raise ValueError("provide at least one --code or --new-code")
        tasks: list[dict[str, Any]] = []
        if target:
            if source or whole or range_ is not None or paragraphs is not None:
                raise ValueError(
                    "--target cannot be combined with --source/--whole/"
                    "--range/--paragraphs")
            for item in target:
                parts = str(item).rsplit(":", 2)
                if len(parts) != 3:
                    raise ValueError("--target must be SOURCE:START:END")
                try:
                    start, end = int(parts[1]), int(parts[2])
                except ValueError:
                    raise ValueError(
                        "--target offsets must be integers (SOURCE:START:END)")
                if start < 0 or end <= start:
                    raise ValueError(
                        "--target must satisfy 0 <= START < END")
                tasks.append({"source_id": _resolve_source_ref(p, parts[0]),
                              "start_x": start, "length_x": end - start})
        else:
            if not source:
                raise ValueError(
                    "provide --source with --whole/--range/--paragraphs, or --target")
            mode_flags = int(bool(whole)) + int(range_ is not None) \
                + int(paragraphs is not None)
            if mode_flags != 1:
                raise ValueError(
                    "choose exactly one of --whole, --range or --paragraphs")
            for sref in source:
                sid = _resolve_source_ref(p, sref)
                text = _span_text(p, sid, region)
                if whole:
                    start, length = 0, len(text)
                elif range_ is not None:
                    start, length = _parse_span_range(range_, flag="range")
                else:
                    pr = str(paragraphs).split("-", 1)
                    if len(pr) != 2:
                        raise ValueError("--paragraphs must be A-B")
                    try:
                        first, last = int(pr[0]), int(pr[1])
                    except ValueError:
                        raise ValueError("--paragraphs must be A-B with integers")
                    bounds = _paragraph_bounds(text)
                    if first < 1 or last < first or last > len(bounds):
                        raise ValueError(
                            f"--paragraphs {paragraphs} out of range "
                            f"(source has {len(bounds)} paragraph(s))")
                    start = bounds[first - 1][0]
                    end = bounds[last - 1][1]
                    length = end - start
                tasks.append({"source_id": sid, "start_x": start,
                              "length_x": length})
        code_ids: list[str] = []
        for ref in code_refs:
            cid = _resolve_code_ref(p, ref)
            coding_svc.require_codable_code(p, cid)
            if cid not in code_ids:
                code_ids.append(cid)
        for task in tasks:
            coding_svc.validate_span(
                p, task["source_id"], task["start_x"], task["length_x"],
                region_id=region or None, ref_type="coding")
        if dry_run:
            _emit_result(
                {"dry_run": True, "codes": code_ids, "new_codes": new_names,
                 "targets": tasks, "created_count": 0,
                 "duplicate_count": 0},
                human=(f"dry-run: would create {len(tasks)} coding target(s) "
                       f"with {len(code_ids) + len(new_names)} code(s)"))
            return
        created_codes: list[dict[str, Any]] = []
        results: list[dict[str, Any]] = []
        total_created = total_duplicates = 0
        on_dup = "allow" if allow_duplicate else "ignore"
        with p.transaction():
            for name in new_names:
                created = coding_svc.create_code(p, name)
                created_codes.append(created)
                code_ids.append(created["id"])
            for task in tasks:
                sid = task["source_id"]
                if len(code_ids) == 1:
                    res = coding_svc.assign_reference(
                        p, code_ids[0], sid, task["start_x"], task["length_x"],
                        region_id=region or None, created_by=created_by,
                        on_duplicate=on_dup)
                    entries = [{"code_id": code_ids[0], **res}]
                    created_n = 1 if res["created"] else 0
                    dup_n = 1 if res["duplicate"] else 0
                else:
                    res = coding_svc.assign_many(
                        p, code_ids, sid, task["start_x"], task["length_x"],
                        region_id=region or None, created_by=created_by,
                        on_duplicate=on_dup)
                    entries = res["references"]
                    created_n = res["created_count"]
                    dup_n = res["duplicate_count"]
                for entry in entries:
                    entry["reference"] = _ref_payload(p, entry.get("reference"))
                results.append({**task, "references": entries})
                total_created += created_n
                total_duplicates += dup_n
        _emit_result(
            {"created_count": total_created,
             "duplicate_count": total_duplicates,
             "codes": code_ids, "created_codes": created_codes,
             "targets": results},
            human=(f"created {total_created} reference(s), "
                   f"{total_duplicates} duplicate(s) skipped"))
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@coding_app.command("in-vivo")
def coding_in_vivo_cmd(
    source: str = typer.Argument(..., help="Source id, path or unique name"),
    start: int = typer.Argument(..., help="Start offset (characters)"),
    length: int = typer.Argument(..., help="Span length (characters)"),
    name: Optional[str] = typer.Option(
        None, "--name", help="New code name (defaults to the selected text)"),
    parent: Optional[str] = typer.Option(None, "--parent", help="Parent code/folder"),
    no_reuse: bool = typer.Option(
        False, "--no-reuse",
        help="Do not reuse an existing same-name sibling code"),
    color: Optional[str] = typer.Option(
        None, "--color", help="Code colour as #RRGGBB or #AARRGGBB"),
    created_by: Optional[str] = typer.Option(None, "--created-by"),
    acknowledge_consent: bool = typer.Option(False, "--acknowledge-consent"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Create (or reuse) an in-vivo code and code the selected passage.

    Example: qualix coding in-vivo Interview 4 5 --name "Quota pressure"
    """
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        _validate_created_by(p, created_by)
        if start < 0 or length <= 0:
            raise ValueError("START must be >= 0 and LENGTH must be positive")
        sid = _resolve_source_ref(p, source)
        text = _span_text(p, sid, None)
        code_name = (name or "").strip()
        if not code_name:
            snippet = text[start:start + length].strip()
            if not snippet:
                raise ValueError(
                    "--name is required when the selected text is empty")
            code_name = snippet[:60]
        parent_id = _resolve_tree_ref(p, parent) if parent else None
        argb = _parse_cli_color(color)
        result = coding_svc.create_code_and_assign(
            p, code_name, sid, start, length, parent_id=parent_id,
            created_by=created_by, reuse_existing=not no_reuse)
        if argb is not None and result.get("code_created"):
            coding_svc.update_code(
                p, result["code"]["id"], color_argb=argb)
            result["code"] = coding_svc.get_code(p, result["code"]["id"])
        for entry in result.get("references") or []:
            entry["reference"] = _ref_payload(p, entry.get("reference"))
        _emit_result(
            result,
            human=(f"{'created' if result.get('code_created', True) else 'reused'} "
                   f"code “{result['code']['name']}” and created "
                   f"{result.get('created_count', 0)} reference(s)"))
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@coding_app.command("resize")
def coding_resize_cmd(
    ref: str = typer.Argument(..., help="Coding reference id"),
    start: Optional[int] = typer.Option(None, "--start",
                                        help="New start offset (characters)"),
    length: Optional[int] = typer.Option(None, "--length",
                                         help="New span length"),
    end: Optional[int] = typer.Option(None, "--end",
                                      help="New exclusive end offset"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Resize the span of an existing manual coding reference.

    Example: qualix coding resize REF --start 10 --end 25
    """
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        if start is None and length is None and end is None:
            raise ValueError("provide at least one of --start, --length or --end")
        if length is not None and end is not None:
            raise ValueError("provide either --length or --end, not both")
        current = coding_svc.get_reference(p, ref)
        if current is None:
            raise KeyError(f"reference not found: {ref}")
        cur_start = int(current["start_x"])
        cur_len = int(current["length_x"])
        new_start = cur_start if start is None else int(start)
        if end is not None:
            new_end = int(end)
        elif length is not None:
            new_end = new_start + int(length)
        else:
            new_end = cur_start + cur_len
        if new_start < 0 or new_end <= new_start:
            raise ValueError("resized span must satisfy 0 <= start < end")
        updated = coding_svc.update_reference(
            p, ref, start_x=new_start, length_x=new_end - new_start)
        updated = _ref_payload(p, updated)
        _emit_result(
            {"reference": updated},
            human=(f"resized {ref}: start={new_start} "
                   f"length={new_end - new_start}"))
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@coding_app.command("recode")
def coding_recode_cmd(
    refs: list[str] = typer.Argument(..., help="Coding reference id(s)"),
    to: str = typer.Option(..., "--to", help="Target code id, path or unique name"),
    no_dedupe: bool = typer.Option(
        False, "--no-dedupe",
        help="Keep the reference even if the target already has the same span"),
    created_by: Optional[str] = typer.Option(None, "--created-by"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Move one or more manual references to another code.

    Example: qualix coding recode REF --to "Theme B"
    """
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        _validate_created_by(p, created_by)
        target_id = _resolve_code_ref(p, to)
        coding_svc.require_codable_code(p, target_id)
        moved: list[dict[str, Any]] = []
        deduped: list[str] = []
        with p.transaction():
            for ref_id in refs:
                ref = coding_svc.get_reference(p, ref_id)
                if ref is None:
                    raise KeyError(f"reference not found: {ref_id}")
                if (not no_dedupe and not ref.get("ai_suggestion_id")
                        and ref["code_id"] != target_id):
                    duplicate = coding_svc._find_manual_duplicate(
                        p, target_id, ref["source_id"], int(ref["start_x"]),
                        int(ref["length_x"]),
                        region_id=ref.get("region_id"),
                        ref_type=ref.get("ref_type") or "coding",
                        start_y=ref.get("start_y"),
                        length_y=ref.get("length_y"),
                        start_z=ref.get("start_z"),
                        created_by=ref.get("created_by"))
                    if duplicate is not None:
                        coding_svc.delete_reference(p, ref_id)
                        deduped.append(ref_id)
                        continue
                updated = coding_svc.recode_reference(
                    p, ref_id, target_id, created_by=created_by)
                moved.append(_ref_payload(p, updated))
        _emit_result(
            {"to": target_id, "recode": moved, "references": moved,
             "deduped": deduped, "recode_count": len(moved),
             "deduped_count": len(deduped)},
            human=(f"recoded {len(moved)} reference(s) to {to}; "
                   f"{len(deduped)} duplicate(s) removed"))
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@coding_app.command("uncode")
def coding_uncode_cmd(
    refs: Optional[list[str]] = typer.Argument(
        None, help="Coding reference id(s) to remove"),
    source: Optional[str] = typer.Option(
        None, "--source", help="Source id, path or unique name"),
    all_: bool = typer.Option(False, "--all",
                              help="Remove every reference on the source"),
    code: Optional[str] = typer.Option(
        None, "--code", help="Remove references to this code on the source"),
    span: Optional[str] = typer.Option(
        None, "--span", help="Remove references overlapping START:END"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Remove coding references by id, or by source/code/span filters.

    Example: qualix coding uncode --source Interview --code "Theme A"
    """
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        selected: list[dict[str, Any]] = []
        if refs:
            if source or all_ or code or span:
                raise ValueError(
                    "reference ids cannot be combined with --source filters")
            for ref_id in refs:
                ref = coding_svc.get_reference(p, ref_id)
                if ref is None:
                    raise KeyError(f"reference not found: {ref_id}")
                selected.append(ref)
        else:
            if not source:
                raise ValueError(
                    "provide reference ids or --source with --all/--code/--span")
            filters = int(bool(all_)) + int(code is not None) + int(span is not None)
            if filters != 1:
                raise ValueError(
                    "choose exactly one of --all, --code or --span with --source")
            sid = _resolve_source_ref(p, source)
            candidates = [dict(r) for r in coding_svc.references_for_source(p, sid)]
            if all_:
                selected = candidates
            elif code is not None:
                cid = _resolve_code_ref(p, code)
                selected = [r for r in candidates if r["code_id"] == cid]
            else:
                st, ln = _parse_span_range(span, flag="span")
                en = st + ln
                selected = [
                    r for r in candidates
                    if int(r["start_x"]) < en
                    and int(r["start_x"]) + int(r["length_x"]) > st]
        skipped_ai = 0
        removable: list[str] = []
        for ref in selected:
            if ref.get("ai_suggestion_id"):
                skipped_ai += 1
                continue
            removable.append(ref["id"])
        deleted = 0
        if not dry_run:
            with p.transaction():
                for ref_id in removable:
                    if coding_svc.delete_reference(p, ref_id):
                        deleted += 1
        else:
            deleted = 0
        _emit_result(
            {"dry_run": bool(dry_run), "matched": len(selected),
             "deleted": deleted, "would_delete": len(removable),
             "skipped_ai": skipped_ai, "references": removable},
            human=(f"{'would delete' if dry_run else 'deleted'} "
                   f"{len(removable)} reference(s); {skipped_ai} AI-linked "
                   "skipped"))
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


def _cli_prefs_payload(project: Project, user: Optional[str],
                       limit: int = 20) -> dict[str, Any]:
    from .services import logbook as logbook_svc

    payload = coding_svc.get_prefs(project, user_id=user, recent_limit=limit)
    payload["privacy_revision"] = logbook_svc.privacy_revision(project)
    return payload


@coding_app.command("prefs")
def coding_prefs_cmd(
    user: Optional[str] = typer.Option(None, "--user",
                                       help="User id, initials or name"),
    limit: int = typer.Option(20, "--limit", help="Recent codes to return (1..100)"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Show recent, favourite and shortcut code preferences.

    Example: qualix coding prefs --json
    """
    _maybe_json(as_json)
    p = None
    try:
        p = _open_readonly()
        _emit_result(
            _cli_prefs_payload(p, user, limit),
            human=f"recent={len(coding_svc.get_prefs(p, user_id=user, recent_limit=limit)['recent'])}")
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@coding_app.command("recent")
def coding_recent_cmd(
    codes: Optional[list[str]] = typer.Argument(
        None, help="Code id/name(s) to record as recently used"),
    user: Optional[str] = typer.Option(None, "--user"),
    limit: int = typer.Option(20, "--limit"),
    clear: bool = typer.Option(False, "--clear", help="Clear recent history"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Show, record or clear recently used codes.

    Example: qualix coding recent --clear
    """
    _maybe_json(as_json)
    p = None
    try:
        if clear and codes:
            raise ValueError("--clear cannot be combined with code arguments")
        p = _open_readonly() if (not codes and not clear) else _open()
        if codes:
            ids = [_resolve_code_ref(p, ref) for ref in codes]
            coding_svc.record_recent(p, ids, user_id=user)
        if clear:
            uid = coding_svc._prefs_user_id(p, user)
            if uid is not None:
                with p.transaction():
                    p.execute("DELETE FROM code_recent WHERE user_id = ?", (uid,))
                    p.touch()
        payload = _cli_prefs_payload(p, user, limit)
        _emit_result(
            payload,
            human=(f"{len(payload['recent'])} recent code(s): " + ", ".join(
                item["name"] for item in payload["recent"])))
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@coding_app.command("favorites")
def coding_favorites_cmd(
    codes: Optional[list[str]] = typer.Argument(
        None, help="Code id/name(s) to add as favourites"),
    remove: Optional[list[str]] = typer.Option(
        None, "--remove", help="Code id/name(s) to remove (repeatable)"),
    clear: bool = typer.Option(False, "--clear", help="Remove all favourites"),
    user: Optional[str] = typer.Option(None, "--user"),
    as_json: bool = typer.Option(False, "--json"),
):
    """List, add or remove favourite codes.

    Example: qualix coding favorites "Theme A" --json
    """
    _maybe_json(as_json)
    p = None
    try:
        if clear and (codes or remove):
            raise ValueError("--clear cannot be combined with code arguments")
        p = _open_readonly() if (not codes and not remove and not clear) else _open()
        if clear:
            for fav in coding_svc.get_prefs(p, user_id=user)["favorites"]:
                coding_svc.toggle_favorite(
                    p, fav["code_id"], favorite=False, user_id=user)
        for ref in (codes or []):
            coding_svc.toggle_favorite(
                p, _resolve_code_ref(p, ref), favorite=True, user_id=user)
        for ref in (remove or []):
            coding_svc.toggle_favorite(
                p, _resolve_code_ref(p, ref), favorite=False, user_id=user)
        payload = _cli_prefs_payload(p, user)
        _emit_result(
            payload,
            human=(f"{len(payload['favorites'])} favourite(s): " + ", ".join(
                item["name"] for item in payload["favorites"])))
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@coding_app.command("shortcut")
def coding_shortcut_cmd(
    code_ref: Optional[str] = typer.Argument(
        None, help="Code id, path or unique name"),
    slot: Optional[int] = typer.Argument(None, help="Shortcut slot 1..9"),
    clear: Optional[int] = typer.Option(
        None, "--clear", help="Clear this shortcut slot (1..9)"),
    replace: bool = typer.Option(
        False, "--replace", help="Replace an existing binding in the slot"),
    user: Optional[str] = typer.Option(None, "--user"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Bind a code to a keyboard shortcut slot (1..9) or clear a slot.

    Example: qualix coding shortcut "Theme A" 1 --json
    Example: qualix coding shortcut --clear 1
    """
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        if clear is not None:
            if code_ref or slot is not None:
                raise ValueError("--clear takes no code or slot arguments")
            result = coding_svc.set_code_shortcut(p, clear, None, user_id=user)
            _emit_result(result, human=f"cleared shortcut slot {clear}")
            return
        if code_ref is None or slot is None:
            raise ValueError("provide CODE SLOT, or --clear SLOT")
        cid = _resolve_code_ref(p, code_ref)
        prefs = coding_svc.get_prefs(p, user_id=user)
        bound = prefs["shortcuts"].get(str(slot))
        if bound is not None and bound["code_id"] != cid and not replace:
            raise ConflictError(
                f"shortcut slot {slot} is already bound to {bound['name']}; "
                "pass --replace")
        result = coding_svc.set_code_shortcut(p, slot, cid, user_id=user)
        _emit_result(
            {**result, "code": coding_svc.get_code(p, cid)},
            human=f"bound shortcut slot {slot} to {code_ref}")
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


# -- codebook additions (GAP-CODE-11) ---------------------------------------

def _clear_code_color(p: Project, code_id: str) -> dict[str, Any]:
    """Clear color_argb (NULL) with one journaled restore command."""
    from .db import utcnow as _utcnow
    from .services import audit as audit_svc

    code = coding_svc.get_code(p, code_id)
    if code["system"] or code["readonly"]:
        raise PermissionError("code is read-only or system protected")
    before_ids = items_svc.subtree_ids(p, code_id)
    before = items_svc._select_items(p, before_ids)
    now = _utcnow()
    with p.transaction():
        p.execute(
            "UPDATE items SET color_argb = NULL, modified_at = ? WHERE id = ?",
            (now, code_id))
        p.touch()
        after_ids = items_svc.subtree_ids(p, code_id)
        after = items_svc._select_items(p, after_ids)
        audit_svc.record_command(
            p, "code.update", event_type="code.updated", item_id=code_id,
            detail={"code_id": code_id, "fields": ["color_argb"]},
            forward={"op": "restore_rows", "table": "items", "rows": after},
            inverse={"op": "restore_rows", "table": "items", "rows": before})
    return coding_svc.get_code(p, code_id)


@codebook_app.command("show")
def codebook_show_cmd(
    code_ref: str = typer.Argument(..., help="Code id, path or unique name"),
    refs: bool = typer.Option(False, "--refs", help="Include coding references"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Show one code with counts, properties and optional references.

    Example: qualix codebook show "Theme A" --refs --json
    """
    _maybe_json(as_json)
    p = None
    try:
        p = _open_readonly()
        cid = _resolve_code_ref(p, code_ref)
        item = _require_item(p, cid)
        stats = coding_svc.codebook_stats(p, None).get(cid)
        payload: dict[str, Any] = {
            "id": cid, "code": item,
            "counts": stats if stats else None,
        }
        if refs:
            payload["references"] = [
                _ref_payload(p, row)
                for row in coding_svc.references_for_code(p, cid)]
        _emit_result(
            payload,
            human=(f"{item['name']}  path={item.get('hierarchical_name')}  "
                   f"role={item.get('code_role') or 'theme'}"))
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


def _read_description_file(path: Optional[Path]) -> Optional[str]:
    if path is None:
        return None
    try:
        return Path(path).read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise FileNotFoundError(f"description file not found: {path}")
    except UnicodeDecodeError:
        raise ValueError("description file must be UTF-8 text")


@codebook_app.command("add")
def codebook_add_cmd(
    name: str = typer.Argument(..., help="New code name"),
    parent: Optional[str] = typer.Option(None, "--parent", help="Parent code/folder"),
    description: Optional[str] = typer.Option(None, "--description"),
    description_file: Optional[Path] = typer.Option(
        None, "--description-file", help="Read description from a UTF-8 file"),
    color: Optional[str] = typer.Option(
        None, "--color", help="Code colour as #RRGGBB or #AARRGGBB"),
    nickname: str = typer.Option("", "--nickname"),
    role: str = typer.Option("theme", "--role", help="theme | category"),
    aggregate: bool = typer.Option(
        False, "--aggregate/--no-aggregate",
        help="Include subcodes by default in roll-ups"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Add a code with properties under an optional parent.

    Example: qualix codebook add "Trust" --parent "Themes" --color "#336699"
    """
    _maybe_json(as_json)
    p = None
    try:
        if role not in ("theme", "category"):
            raise ValueError("role must be 'theme' or 'category'")
        if description is not None and description_file is not None:
            raise ValueError("provide either --description or --description-file")
        desc = description if description is not None else (
            _read_description_file(description_file) or "")
        argb = _parse_cli_color(color)
        p = _open()
        parent_id = _resolve_tree_ref(p, parent) if parent else None
        created = coding_svc.create_code(
            p, name, parent_id=parent_id, description=desc,
            aggregate=bool(aggregate) and role != "category",
            color_argb=argb, nickname=nickname, code_role=role, role=role)
        _emit_result(
            {"id": created["id"], "code": created},
            human=f"created code {created['id']} ({created['hierarchical_name']})")
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@codebook_app.command("edit")
def codebook_edit_cmd(
    code_ref: str = typer.Argument(..., help="Code id, path or unique name"),
    name: Optional[str] = typer.Option(None, "--name", help="New name"),
    description: Optional[str] = typer.Option(None, "--description"),
    description_file: Optional[Path] = typer.Option(
        None, "--description-file"),
    clear_description: bool = typer.Option(False, "--clear-description"),
    color: Optional[str] = typer.Option(
        None, "--color", help="Code colour as #RRGGBB or #AARRGGBB"),
    clear_color: bool = typer.Option(False, "--clear-color"),
    nickname: Optional[str] = typer.Option(None, "--nickname"),
    clear_nickname: bool = typer.Option(False, "--clear-nickname"),
    role: Optional[str] = typer.Option(None, "--role", help="theme | category"),
    aggregate: Optional[bool] = typer.Option(
        None, "--aggregate/--no-aggregate"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Edit a code's name, description, colour, nickname, role or aggregate.

    Example: qualix codebook edit "Theme A" --nickname TA --aggregate --json
    """
    _maybe_json(as_json)
    p = None
    try:
        p = _open()
        cid = _resolve_code_ref(p, code_ref)
        if description is not None and description_file is not None:
            raise ValueError("provide either --description or --description-file")
        if clear_description and (description is not None
                                  or description_file is not None):
            raise ValueError("--clear-description cannot be combined with --description")
        if color is not None and clear_color:
            raise ValueError("--color cannot be combined with --clear-color")
        if nickname is not None and clear_nickname:
            raise ValueError("--nickname cannot be combined with --clear-nickname")
        kwargs: dict[str, Any] = {}
        if name is not None:
            kwargs["name"] = name
        if clear_description:
            kwargs["description"] = ""
        elif description is not None:
            kwargs["description"] = description
        elif description_file is not None:
            kwargs["description"] = _read_description_file(description_file) or ""
        if color is not None:
            kwargs["color_argb"] = _parse_cli_color(color)
        if clear_nickname:
            kwargs["nickname"] = ""
        elif nickname is not None:
            kwargs["nickname"] = nickname
        if role is not None:
            kwargs["role"] = role
        if aggregate is not None:
            kwargs["aggregate"] = bool(aggregate)
        if not kwargs and not clear_color:
            raise ValueError("provide at least one field to edit")
        updated = None
        if kwargs:
            updated = coding_svc.update_code(p, cid, **kwargs)
        if clear_color:
            updated = _clear_code_color(p, cid)
        _emit_result(
            {"id": cid, "code": updated},
            human=f"updated code {cid}")
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@codebook_app.command("move")
def codebook_move_cmd(
    code_ref: str = typer.Argument(..., help="Code id, path or unique name"),
    parent: Optional[str] = typer.Option(
        None, "--parent", help="Destination parent code/folder (omit for top level)"),
    before: Optional[str] = typer.Option(
        None, "--before", help="Place before this sibling (id/path/name)"),
    after: Optional[str] = typer.Option(
        None, "--after", help="Place after this sibling (id/path/name)"),
    index: Optional[int] = typer.Option(
        None, "--index", help="Zero-based position among destination siblings"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Move a code to another parent and/or reorder it among siblings.

    Example: qualix codebook move "Alpha" --parent "Environment" --index 0
    """
    _maybe_json(as_json)
    p = None
    try:
        from .services import codebook as codebook_svc

        p = _open()
        cid = _resolve_code_ref(p, code_ref)
        parent_id = _resolve_tree_ref(p, parent) if parent else None
        before_id = _resolve_code_ref(p, before) if before else None
        after_id = _resolve_code_ref(p, after) if after else None
        if index is not None:
            if before_id or after_id:
                raise ValueError("--index cannot be combined with --before/--after")
            if index < 0:
                raise ValueError("--index must be non-negative")
            siblings = [row for row in items_svc.children(p, parent_id)
                        if row["id"] != cid]
            if index > len(siblings):
                raise ValueError(
                    f"--index {index} out of range (0..{len(siblings)})")
            if index < len(siblings):
                before_id = siblings[index]["id"]
            elif siblings:
                after_id = siblings[-1]["id"]
        moved = codebook_svc.move_code(
            p, cid, parent_id=parent_id, before=before_id, after=after_id)
        _emit_result(
            {"id": moved["id"], "item": moved},
            human=f"moved {moved['hierarchical_name']}")
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@codebook_app.command("merge")
def codebook_merge_cmd(
    sources: list[str] = typer.Argument(
        ..., help="Source code id/path/name(s) to merge"),
    into: str = typer.Option(..., "--into", help="Target code id, path or unique name"),
    dedupe: str = typer.Option(
        "same_coder", "--dedupe", help="same_coder | none"),
    child_conflict: str = typer.Option(
        "rename", "--child-conflict", help="rename | fail"),
    update_autonomy_policy: bool = typer.Option(
        False, "--update-autonomy-policy",
        help="Remove merged code ids from AI autonomy allow/deny lists"),
    dry_run: bool = typer.Option(False, "--dry-run",
                                 help="Preview without changing the project"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Merge source codes into a target code (references, children, dependents).

    Example: qualix codebook merge "Theme B" --into "Theme A" --dry-run --json
    Example: qualix codebook merge "Theme B" --into "Theme A" --json
    """
    _maybe_json(as_json)
    p = None
    try:
        from .services import codebook as codebook_svc

        if dedupe not in ("same_coder", "none"):
            raise ValueError("--dedupe must be 'same_coder' or 'none'")
        if dedupe == "none":
            raise ValueError(
                "--dedupe none is not supported by the merge service; "
                "same-coder duplicates are always deduplicated")
        if child_conflict not in ("rename", "fail"):
            raise ValueError("--child-conflict must be 'rename' or 'fail'")
        p = _open_readonly() if dry_run else _open()
        target_id = _resolve_code_ref(p, into)
        source_ids: list[str] = []
        for ref in sources:
            sid = _resolve_code_ref(p, ref)
            if sid == target_id:
                raise ValueError("a source code cannot also be the merge target")
            if sid in source_ids:
                raise ValueError(f"duplicate source code: {ref}")
            source_ids.append(sid)
        previews: list[dict[str, Any]] = []
        blockers: list[str] = []
        for sid in source_ids:
            preview = codebook_svc.preview_delete(
                p, sid, strategy="promote_children",
                reassign_to=target_id, child_conflict=child_conflict)
            hard = [b for b in preview.get("blockers") or []
                    if not (b == "autonomy_policy_references_codes"
                            and update_autonomy_policy)]
            blockers.extend(f"{sid}: {b}" for b in hard)
            previews.append({"source_id": sid, "preview": preview,
                             "blockers": hard})
        if dry_run:
            payload = {
                "dry_run": True, "target_id": target_id,
                "sources": source_ids, "previews": previews,
                "blockers": blockers, "can_merge": not blockers,
                "dedupe": dedupe, "child_conflict": child_conflict,
            }
            _emit_result(
                payload,
                human=(f"dry-run: would merge {len(source_ids)} code(s) into "
                       f"{into}; blockers={len(blockers)}"))
            return
        if blockers:
            raise ConflictError(
                "merge is blocked: " + "; ".join(blockers))
        results: list[dict[str, Any]] = []
        with p.transaction():
            for entry in previews:
                sid = entry["source_id"]
                preview = codebook_svc.preview_delete(
                    p, sid, strategy="promote_children",
                    reassign_to=target_id, child_conflict=child_conflict)
                hard = [b for b in preview.get("blockers") or []
                        if not (b == "autonomy_policy_references_codes"
                                and update_autonomy_policy)]
                if hard:
                    raise ConflictError(
                        f"merge of {sid} is blocked: " + "; ".join(hard))
                result = codebook_svc.delete_code(
                    p, sid, strategy="promote_children",
                    reassign_to=target_id, child_conflict=child_conflict,
                    update_dependents=True,
                    update_autonomy_policy=update_autonomy_policy,
                    expected_fingerprint=preview.get("fingerprint"))
                results.append({"source_id": sid, "result": result})
        target = _require_item(p, target_id)
        _emit_result(
            {"target_id": target_id, "target": target,
             "sources": source_ids, "merged": results},
            human=f"merged {len(source_ids)} code(s) into {target['name']}")
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


def _read_assignments(value: Optional[str]) -> Any:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        raise ValueError("--assignments must not be empty")
    if raw.startswith("["):
        parsed = json.loads(raw)
    else:
        path = Path(raw)
        if not path.is_file():
            raise FileNotFoundError(f"assignments file not found: {value}")
        try:
            parsed = json.loads(path.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"assignments file is not valid JSON: {exc}") from exc
    if not isinstance(parsed, list):
        raise ValueError("assignments must be a JSON array")
    return parsed


@codebook_app.command("split")
def codebook_split_cmd(
    code_ref: str = typer.Argument(..., help="Code id, path or unique name"),
    into: list[str] = typer.Option(
        ..., "--into", help="Name of a new child/independent code (repeatable)"),
    mode: str = typer.Option(
        "category", "--mode", help="category | independent"),
    default: Optional[str] = typer.Option(
        None, "--default", help="keep | unassigned | first"),
    assignments: Optional[str] = typer.Option(
        None, "--assignments",
        help="JSON file or literal array of {ref_id, to} assignments"),
    copy_description: bool = typer.Option(False, "--copy-description"),
    parent: Optional[str] = typer.Option(
        None, "--parent", help="Parent for independent-mode new codes"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Split a code into new codes, staging the reference assignments.

    Example: qualix codebook split "Trust" --into Trust --into Risk --dry-run --json
    """
    _maybe_json(as_json)
    p = None
    try:
        from .services import codebook as codebook_svc

        if mode not in ("category", "independent"):
            raise ValueError("--mode must be 'category' or 'independent'")
        new_names = [(n or "").strip() for n in (into or [])]
        if not new_names or any(not n for n in new_names):
            raise ValueError("provide at least one non-empty --into NAME")
        new_codes = [{"name": n} for n in new_names]
        parsed_assignments = _read_assignments(assignments)
        p = _open_readonly() if dry_run else _open()
        cid = _resolve_code_ref(p, code_ref)
        parent_id = _resolve_tree_ref(p, parent) if parent else None
        if dry_run:
            preview = codebook_svc.preview_split(
                p, cid, new_codes, mode=mode, default=default,
                parent_id=parent_id)
            _emit_result(
                preview,
                human=(f"dry-run: split into {len(new_names)} code(s); "
                       f"can_split={preview.get('can_split')}"))
            return
        preview = codebook_svc.preview_split(
            p, cid, new_codes, mode=mode, default=default,
            parent_id=parent_id)
        hard = list(preview.get("blockers") or [])
        if hard:
            raise ConflictError("split is blocked: " + "; ".join(hard))
        result = codebook_svc.split_code(
            p, cid, new_codes, mode=mode, default=default,
            assignments=parsed_assignments,
            copy_description=bool(copy_description), parent_id=parent_id,
            expected_fingerprint=preview.get("fingerprint"))
        _emit_result(
            result,
            human=(f"split into {len(result.get('new_codes') or [])} code(s); "
                   f"refs moved={result.get('refs_moved', 0)}"))
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


def _assert_safe_output_path(p: Project, out: Path) -> None:
    """Refuse to overwrite the project database (or its WAL/SHM files)."""
    target = Path(out).resolve()
    project_path = Path(getattr(p, "path", "") or "").resolve()
    protected = {
        os.path.normcase(str(project_path)),
        os.path.normcase(str(project_path) + "-wal"),
        os.path.normcase(str(project_path) + "-shm"),
        os.path.normcase(str(project_path) + "-journal"),
    }
    if os.path.normcase(str(target)) in protected:
        raise ValueError(
            "refusing to overwrite the project database; choose another "
            "--out path")
    if target.exists() and target.is_dir():
        raise ValueError(f"--out points to a directory: {out}")


def _atomic_write_bytes(out: Path, data: bytes) -> None:
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, out)


@codebook_app.command("export")
def codebook_export_cmd(
    format: str = typer.Option(
        ..., "--format", help="csv | json | qdc | xlsx | docx"),
    out: Path = typer.Option(..., "--out", help="Output file path"),
    scope: Optional[list[str]] = typer.Option(
        None, "--scope", help="Export only this code/folder subtree (repeatable)"),
    counts: str = typer.Option("both", "--counts", help="own | rollup | both"),
    redaction: str = typer.Option("none", "--redaction", help="none | masked"),
    include_empty: bool = typer.Option(
        True, "--include-empty/--no-include-empty"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Export the codebook as CSV/JSON/QDC/XLSX/DOCX.

    Example: qualix codebook export --format csv --out codebook.csv --json
    """
    _maybe_json(as_json)
    p = None
    try:
        from .services import codebook_io as codebook_io_svc

        p = _open_readonly()
        scope_ids = None
        if scope:
            scope_ids = []
            for ref in scope:
                sid = _resolve_tree_ref(p, ref)
                if sid not in scope_ids:
                    scope_ids.append(sid)
        result = codebook_io_svc.build_codebook_export(
            p, format, scope_ids=scope_ids, counts=counts,
            include_empty=bool(include_empty), redaction=redaction)
        _assert_safe_output_path(p, out)
        _atomic_write_bytes(out, result.data)
        payload = {
            "path": str(out), "filename": result.filename,
            "bytes": len(result.data), "format": result.format,
            "warnings": list(result.warnings),
        }
        _emit_result(
            payload,
            human=f"exported {result.filename} -> {out} ({len(result.data)} bytes)")
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


@codebook_app.command("import")
def codebook_import_cmd(
    file: Path = typer.Argument(..., help="Codebook file (CSV/JSON/QDC)"),
    format: str = typer.Option(
        "auto", "--format", help="auto | csv | json | qdc"),
    on_conflict: str = typer.Option(
        "reuse", "--on-conflict", help="reuse | rename | skip | fail"),
    skip_invalid: bool = typer.Option(
        False, "--skip-invalid", help="Skip invalid rows instead of failing"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview the import without writing"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Import a codebook file with conflict handling and preview.

    Example: qualix codebook import codebook.csv --dry-run --json
    """
    _maybe_json(as_json)
    p = None
    try:
        from .services import codebook_io as codebook_io_svc

        path = Path(file)
        if not path.is_file():
            raise FileNotFoundError(f"import file not found: {file}")
        raw = path.read_bytes()
        try:
            content = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ValueError("import file must be UTF-8 text (CSV/JSON/QDC)")
        p = _open_readonly() if dry_run else _open()
        if dry_run:
            preview = codebook_io_svc.preview_codebook_import(
                p, content, format, filename=path.name,
                on_conflict=on_conflict, skip_invalid=bool(skip_invalid))
            _emit_result(
                preview,
                human=(f"dry-run: can_apply={preview.get('can_apply')} "
                       f"errors={preview.get('errors_total', 0)}"))
            if int(preview.get("errors_total") or 0) > 0 and not skip_invalid:
                raise typer.Exit(code=1)
            return
        result = codebook_io_svc.import_codebook(
            p, content, format, filename=path.name,
            on_conflict=on_conflict, skip_invalid=bool(skip_invalid))
        _emit_result(
            result,
            human=(f"imported {result.get('created_count', 0)} code(s) "
                   f"({result.get('categories_created', 0)} categories, "
                   f"{result.get('reused', 0)} reused, "
                   f"{result.get('renamed', 0)} renamed, "
                   f"{result.get('skipped', 0)} skipped)"))
    except typer.Exit:
        raise
    except (ValueError, KeyError, ConflictError, PermissionError, OSError,
            sqlite3.DatabaseError) as exc:
        _fail(exc)
    finally:
        if p is not None:
            p.close()


saved_query_app = typer.Typer(no_args_is_help=True, help="Saved searches and coding queries")
app.add_typer(saved_query_app, name="saved-query")


def _saved_query_fail(exc: Exception) -> None:
    message = exc.args[0] if isinstance(exc, KeyError) and exc.args else str(exc)
    if _state["json"]:
        print(json.dumps({"error": str(message), "error_type": "saved-query"},
                         ensure_ascii=False))
    else:
        typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code=1)


def _saved_criteria_arg(raw: str) -> dict:
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"criteria must be valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError("criteria must be a JSON object")
    return value


@saved_query_app.command("list")
def saved_query_list_cmd(
    query_type: Optional[str] = typer.Option(None, "--type"),
):
    """List saved queries (read-only; never migrates)."""
    from .services import saved_queries as sq_svc

    p = None
    try:
        p = _open_readonly()
        rows = sq_svc.list_queries(p, query_type=query_type)
        _out({"queries": rows, "count": len(rows)})
    except (ValueError, KeyError, OSError, sqlite3.DatabaseError) as exc:
        _saved_query_fail(exc)
    finally:
        if p is not None:
            p.close()


@saved_query_app.command("show")
def saved_query_show_cmd(query_id: str = typer.Argument(...)):
    """Show one saved query (read-only)."""
    from .services import saved_queries as sq_svc

    p = None
    try:
        p = _open_readonly()
        _out({"query": sq_svc.get_query(p, query_id)})
    except (ValueError, KeyError, OSError, sqlite3.DatabaseError) as exc:
        _saved_query_fail(exc)
    finally:
        if p is not None:
            p.close()


@saved_query_app.command("add")
def saved_query_add_cmd(
    name: str = typer.Option(..., "--name"),
    query_type: str = typer.Option(..., "--type"),
    criteria: str = typer.Option(..., "--criteria", help="Criteria as JSON"),
    description: str = typer.Option("", "--description"),
    user_id: Optional[str] = typer.Option(None, "--user"),
):
    """Create a saved text/coding/QQL query."""
    from .services import saved_queries as sq_svc

    p = None
    try:
        parsed = _saved_criteria_arg(criteria)
        p = _open()
        _out({"query": sq_svc.create_query(
            p, name=name, query_type=query_type, criteria=parsed,
            description=description, user_id=user_id)})
    except (ValueError, KeyError, PermissionError, ConflictError, OSError,
            sqlite3.DatabaseError, typer.BadParameter) as exc:
        _saved_query_fail(exc)
    finally:
        if p is not None:
            p.close()


@saved_query_app.command("edit")
def saved_query_edit_cmd(
    query_id: str = typer.Argument(...),
    name: Optional[str] = typer.Option(None, "--name"),
    description: Optional[str] = typer.Option(None, "--description"),
    criteria: Optional[str] = typer.Option(None, "--criteria", help="Criteria as JSON"),
    user_id: Optional[str] = typer.Option(None, "--user"),
):
    """Update a saved query."""
    from .services import saved_queries as sq_svc

    p = None
    try:
        parsed = _saved_criteria_arg(criteria) if criteria is not None else None
        p = _open()
        _out({"query": sq_svc.update_query(
            p, query_id, name=name, description=description,
            criteria=parsed, user_id=user_id)})
    except (ValueError, KeyError, PermissionError, ConflictError, OSError,
            sqlite3.DatabaseError, typer.BadParameter) as exc:
        _saved_query_fail(exc)
    finally:
        if p is not None:
            p.close()


@saved_query_app.command("delete")
def saved_query_delete_cmd(query_id: str = typer.Argument(...)):
    """Delete a saved query."""
    from .services import saved_queries as sq_svc

    p = None
    try:
        p = _open()
        _out({"deleted": sq_svc.delete_query(p, query_id)})
    except (ValueError, KeyError, PermissionError, ConflictError, OSError,
            sqlite3.DatabaseError) as exc:
        _saved_query_fail(exc)
    finally:
        if p is not None:
            p.close()


@saved_query_app.command("run")
def saved_query_run_cmd(query_id: str = typer.Argument(...)):
    """Evaluate a saved query (read-only)."""
    from .services import saved_queries as sq_svc

    p = None
    try:
        p = _open_readonly()
        _out(sq_svc.run_query(p, query_id))
    except (ValueError, KeyError, OSError, sqlite3.DatabaseError) as exc:
        _saved_query_fail(exc)
    finally:
        if p is not None:
            p.close()


prompts_app = typer.Typer(no_args_is_help=True, help="Editable versioned prompt library")
app.add_typer(prompts_app, name="prompts")
chat_app = typer.Typer(no_args_is_help=True, help="Offline prompt chat with citations")
app.add_typer(chat_app, name="chat")


def _privacy_gen(project) -> int:
    value = project.settings().get("privacy_revision")
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _prompt_chat_fail(exc: Exception) -> None:
    message = exc.args[0] if isinstance(exc, KeyError) and exc.args else str(exc)
    if _state["json"]:
        print(json.dumps({"error": str(message), "error_type": "prompts-chat"},
                         ensure_ascii=False))
    else:
        typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code=1)


def _json_object_arg(raw: str, name: str) -> dict:
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a JSON object")
    return value


@prompts_app.command("list")
def prompts_list_cmd(
    task: Optional[str] = typer.Option(None, "--task"),
    scope: Optional[str] = typer.Option(None, "--scope"),
    user_id: Optional[str] = typer.Option(None, "--user"),
):
    """List effective prompts (read-only)."""
    from .services import ai_prompts as p_svc

    p = None
    try:
        p = _open_readonly()
        rows = p_svc.list_prompts(p, user_id=user_id, task=task, scope=scope)
        _out({"prompts": rows, "count": len(rows)})
    except (ValueError, KeyError, OSError, sqlite3.DatabaseError) as exc:
        _prompt_chat_fail(exc)
    finally:
        if p is not None:
            p.close()


@prompts_app.command("show")
def prompts_show_cmd(
    prompt_id: str = typer.Argument(...),
    user_id: Optional[str] = typer.Option(None, "--user"),
):
    """Show one prompt with version history (read-only)."""
    from .services import ai_prompts as p_svc

    p = None
    try:
        p = _open_readonly()
        _out({"prompt": p_svc.get_prompt(p, prompt_id, user_id=user_id)})
    except (ValueError, KeyError, OSError, sqlite3.DatabaseError) as exc:
        _prompt_chat_fail(exc)
    finally:
        if p is not None:
            p.close()


@prompts_app.command("add")
def prompts_add_cmd(
    name: str = typer.Option(..., "--name"),
    task: str = typer.Option(..., "--task"),
    body: str = typer.Option(..., "--body"),
    scope: str = typer.Option("project", "--scope"),
    key: Optional[str] = typer.Option(None, "--key"),
    owner_id: Optional[str] = typer.Option(None, "--owner"),
    note: str = typer.Option("", "--note"),
    user_id: Optional[str] = typer.Option(None, "--user"),
    expected_privacy_revision: Optional[int] = typer.Option(
        None, "--expected-privacy-revision"),
    draft_started_at: Optional[str] = typer.Option(None, "--draft-started-at"),
):
    """Create a versioned Markdown prompt."""
    from .services import ai_prompts as p_svc

    p = None
    try:
        p = _open()
        _out({"prompt": p_svc.create_prompt(
            p, name=name, task=task, body=body, scope=scope, key=key,
            owner_id=owner_id, note=note, user_id=user_id,
            expected_privacy_revision=expected_privacy_revision,
            draft_started_at=draft_started_at)})
    except (ValueError, KeyError, PermissionError, ConflictError, OSError,
            sqlite3.DatabaseError, typer.BadParameter) as exc:
        _prompt_chat_fail(exc)
    finally:
        if p is not None:
            p.close()


@prompts_app.command("edit")
def prompts_edit_cmd(
    prompt_id: str = typer.Argument(...),
    name: Optional[str] = typer.Option(None, "--name"),
    body: Optional[str] = typer.Option(None, "--body"),
    note: str = typer.Option("", "--note"),
    user_id: Optional[str] = typer.Option(None, "--user"),
    expected_version: Optional[int] = typer.Option(None, "--expected-version"),
    expected_privacy_revision: Optional[int] = typer.Option(
        None, "--expected-privacy-revision"),
    draft_started_at: Optional[str] = typer.Option(None, "--draft-started-at"),
):
    """Update a prompt, creating a new version when the body changes."""
    from .services import ai_prompts as p_svc

    p = None
    try:
        p = _open()
        _out({"prompt": p_svc.update_prompt(
            p, prompt_id, name=name, body=body, note=note, user_id=user_id,
            expected_version=expected_version,
            expected_privacy_revision=expected_privacy_revision,
            draft_started_at=draft_started_at)})
    except (ValueError, KeyError, PermissionError, ConflictError, OSError,
            sqlite3.DatabaseError, typer.BadParameter) as exc:
        _prompt_chat_fail(exc)
    finally:
        if p is not None:
            p.close()


@prompts_app.command("delete")
def prompts_delete_cmd(
    prompt_id: str = typer.Argument(...),
    user_id: Optional[str] = typer.Option(None, "--user"),
):
    """Delete a stored prompt/override (restoring built-ins)."""
    from .services import ai_prompts as p_svc

    p = None
    try:
        p = _open()
        _out({"deleted": p_svc.delete_prompt(p, prompt_id, user_id=user_id)})
    except (ValueError, KeyError, PermissionError, ConflictError, OSError,
            sqlite3.DatabaseError) as exc:
        _prompt_chat_fail(exc)
    finally:
        if p is not None:
            p.close()


@prompts_app.command("render")
def prompts_render_cmd(
    prompt_id: str = typer.Argument(...),
    variables: str = typer.Option("{}", "--variables", help="JSON object"),
    user_id: Optional[str] = typer.Option(None, "--user"),
):
    """Render a prompt with variables (read-only)."""
    from .services import ai_prompts as p_svc

    p = None
    try:
        p = _open_readonly()
        _out(p_svc.render_prompt(
            p, prompt_id, variables=_json_object_arg(variables, "variables"),
            user_id=user_id))
    except (ValueError, KeyError, OSError, sqlite3.DatabaseError) as exc:
        _prompt_chat_fail(exc)
    finally:
        if p is not None:
            p.close()


@chat_app.command("list")
def chat_list_cmd(
    user_id: Optional[str] = typer.Option(None, "--user"),
    limit: int = typer.Option(100, "--limit"),
):
    """List chat sessions (read-only)."""
    from .services import ai_chat as chat_svc

    p = None
    try:
        p = _open_readonly()
        rows = chat_svc.list_sessions(p, user_id=user_id, limit=limit)
        _out({"sessions": rows, "count": len(rows)})
    except (ValueError, KeyError, OSError, sqlite3.DatabaseError) as exc:
        _prompt_chat_fail(exc)
    finally:
        if p is not None:
            p.close()


@chat_app.command("show")
def chat_show_cmd(session_id: str = typer.Argument(...)):
    """Show one chat session (read-only)."""
    from .services import ai_chat as chat_svc

    p = None
    try:
        p = _open_readonly()
        _out({"session": chat_svc.get_session(p, session_id)})
    except (ValueError, KeyError, OSError, sqlite3.DatabaseError) as exc:
        _prompt_chat_fail(exc)
    finally:
        if p is not None:
            p.close()


@chat_app.command("new")
def chat_new_cmd(
    title: Optional[str] = typer.Option(None, "--title"),
    prompt_id: Optional[str] = typer.Option(None, "--prompt"),
    user_id: Optional[str] = typer.Option(None, "--user"),
    expected_privacy_revision: Optional[int] = typer.Option(
        None, "--expected-privacy-revision"),
    draft_started_at: Optional[str] = typer.Option(None, "--draft-started-at"),
):
    """Create an empty chat session."""
    from .services import ai_chat as chat_svc

    p = None
    try:
        p = _open()
        _out({"session": chat_svc.create_session(
            p, title=title, prompt_id=prompt_id, user_id=user_id,
            expected_privacy_revision=expected_privacy_revision,
            draft_started_at=draft_started_at)})
    except (ValueError, KeyError, PermissionError, ConflictError, OSError,
            sqlite3.DatabaseError) as exc:
        _prompt_chat_fail(exc)
    finally:
        if p is not None:
            p.close()


@chat_app.command("preview")
def chat_preview_cmd(
    message: str = typer.Argument(...),
    session_id: Optional[str] = typer.Option(None, "--session"),
    prompt_id: Optional[str] = typer.Option(None, "--prompt"),
    source: list[str] = typer.Option([], "--source", help="Attach source id/path"),
    title: Optional[str] = typer.Option(None, "--title"),
    provider: str = typer.Option(..., "--provider", help="JSON provider config"),
    user_id: Optional[str] = typer.Option(None, "--user"),
    expected_privacy_revision: Optional[int] = typer.Option(
        None, "--expected-privacy-revision"),
    draft_started_at: Optional[str] = typer.Option(None, "--draft-started-at"),
):
    """Preview an external provider chat request and issue a consent token."""
    from .services import ai_chat as chat_svc

    p = None
    try:
        p = _open()
        sources_ids = [_resolve(p, s) for s in source] if source else []
        _out(chat_svc.preview_provider_chat(
            p, message, session_id=session_id, prompt_id=prompt_id,
            source_ids=sources_ids, title=title,
            provider=_json_object_arg(provider, "provider"),
            user_id=user_id,
            expected_privacy_revision=expected_privacy_revision,
            draft_started_at=draft_started_at))
    except (ValueError, KeyError, PermissionError, ConflictError, OSError,
            sqlite3.DatabaseError, typer.BadParameter) as exc:
        _prompt_chat_fail(exc)
    finally:
        if p is not None:
            p.close()


@chat_app.command("send")
def chat_send_cmd(
    message: str = typer.Argument(...),
    session_id: Optional[str] = typer.Option(None, "--session"),
    prompt_id: Optional[str] = typer.Option(None, "--prompt"),
    source: list[str] = typer.Option([], "--source", help="Attach source id/path"),
    title: Optional[str] = typer.Option(None, "--title"),
    user_id: Optional[str] = typer.Option(None, "--user"),
    expected_privacy_revision: Optional[int] = typer.Option(
        None, "--expected-privacy-revision"),
    draft_started_at: Optional[str] = typer.Option(None, "--draft-started-at"),
    provider: Optional[str] = typer.Option(
        None, "--provider", help="JSON provider config for a consent-gated provider turn"),
    consent_token: Optional[str] = typer.Option(
        None, "--consent-token", help="One-use token from `chat preview`"),
):
    """Send a chat message (offline by default, or consent-gated provider)."""
    from .services import ai_chat as chat_svc

    p = None
    try:
        p = _open()
        sources_ids = [_resolve(p, s) for s in source] if source else []
        provider_cfg = (_json_object_arg(provider, "provider")
                        if provider is not None else None)
        _out(chat_svc.send_message(
            p, message, session_id=session_id, prompt_id=prompt_id,
            source_ids=sources_ids, title=title, user_id=user_id,
            expected_privacy_revision=expected_privacy_revision,
            draft_started_at=draft_started_at, provider=provider_cfg,
            consent_token=consent_token))
    except (ValueError, KeyError, PermissionError, ConflictError, OSError,
            sqlite3.DatabaseError, typer.BadParameter,
            providers_svc.ProviderError) as exc:
        _prompt_chat_fail(exc)
    finally:
        if p is not None:
            p.close()


@chat_app.command("delete")
def chat_delete_cmd(session_id: str = typer.Argument(...)):
    """Delete a chat session."""
    from .services import ai_chat as chat_svc

    p = None
    try:
        p = _open()
        _out({"deleted": chat_svc.delete_session(p, session_id)})
    except (ValueError, KeyError, PermissionError, ConflictError, OSError,
            sqlite3.DatabaseError) as exc:
        _prompt_chat_fail(exc)
    finally:
        if p is not None:
            p.close()


@chat_app.command("memo")
def chat_memo_cmd(
    session_id: str = typer.Argument(...),
    message_id: str = typer.Argument(...),
    name: Optional[str] = typer.Option(None, "--name"),
    user_id: Optional[str] = typer.Option(None, "--user"),
):
    """Save a chat message (with citations) as a memo."""
    from .services import ai_chat as chat_svc

    p = None
    try:
        p = _open()
        _out(chat_svc.save_message_as_memo(
            p, session_id, message_id, name=name, user_id=user_id))
    except (ValueError, KeyError, PermissionError, ConflictError, OSError,
            sqlite3.DatabaseError) as exc:
        _prompt_chat_fail(exc)
    finally:
        if p is not None:
            p.close()


@app.command("qql")
def qql_cmd(
    expression: str = typer.Argument(..., help="QQL expression"),
    scope: list[str] = typer.Option([], "--scope", help="Scope item id/path"),
    parse_only: bool = typer.Option(False, "--parse-only"),
):
    """Evaluate a Qualix Query Language boolean coding query (read-only)."""
    from .services import qql as qql_svc

    p = None
    try:
        p = _open_readonly()
        sids = [_resolve(p, s) for s in scope] if scope else None
        if parse_only:
            _out(qql_svc.parse_qql(p, expression))
        else:
            _out(qql_svc.evaluate_qql(p, expression, scope_ids=sids))
    except (ValueError, KeyError, OSError, sqlite3.DatabaseError,
            typer.BadParameter) as exc:
        _out({"error": str(exc)})
        raise typer.Exit(code=1)
    finally:
        if p is not None:
            p.close()


if __name__ == "__main__":
    app()
