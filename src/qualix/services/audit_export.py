"""Read-only audit/logbook exports (JSON, CSV, printable HTML, Markdown).

Exports honour the same filtering as :func:`audit.query_events`, always verify
the full hash chain, and include disclosure statistics.  Generated output is
deterministic given ``generated_at`` so exports can be archived and compared.
"""

from __future__ import annotations

import csv
import html
import io
import json
import re
from datetime import datetime
from typing import Any

from ..db import Project, utcnow
from . import audit as audit_svc

FORMAT_ALIASES = {
    "json": "json",
    "csv": "csv",
    "html": "html",
    "htm": "html",
    "md": "md",
    "markdown": "md",
}
MEDIA_TYPES = {
    "json": "application/json; charset=utf-8",
    "csv": "text/csv; charset=utf-8",
    "html": "text/html; charset=utf-8",
    "md": "text/markdown; charset=utf-8",
}
EXTENSIONS = {fmt: fmt for fmt in MEDIA_TYPES}
MAX_EXPORT_EVENTS = 100_000
_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
SENSITIVE_DETAIL_KEYS = frozenset({
    "participant_code", "participant_name", "contact", "notes",
})


def _redact_sensitive(value: Any) -> Any:
    """Redact consent/participant identifiers from exported audit details."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if key in SENSITIVE_DETAIL_KEYS:
                out[key] = "[redacted]" if item not in (None, "", [], {}) \
                    else item
            else:
                out[key] = _redact_sensitive(item)
        return out
    if isinstance(value, list):
        return [_redact_sensitive(item) for item in value]
    return value


def _sanitized_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for event in events:
        item = dict(event)
        if "detail" in item:
            item["detail"] = _redact_sensitive(item["detail"])
        out.append(item)
    return out


class AuditExportResult:
    def __init__(self, *, data: bytes, filename: str, media_type: str,
                 format: str, total: int, returned: int,
                 verification_ok: bool, filters: dict[str, Any]):
        self.data = data
        self.filename = filename
        self.media_type = media_type
        self.format = format
        self.total = total
        self.returned = returned
        self.verification_ok = verification_ok
        self.filters = filters


def available_formats() -> list[dict[str, str]]:
    return [
        {"format": fmt, "media_type": MEDIA_TYPES[fmt],
         "extension": EXTENSIONS[fmt]}
        for fmt in ("json", "csv", "html", "md")
    ]


def normalize_format(fmt: Any) -> str:
    if not isinstance(fmt, str) or not fmt.strip():
        raise ValueError("format must be a non-empty string")
    key = fmt.strip().lower()
    if key not in FORMAT_ALIASES:
        raise ValueError("format must be json, csv, html or md")
    return FORMAT_ALIASES[key]


def _safe_timestamp(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("generated_at must be a UTC timestamp")
    text = value.strip()
    if not _TS_RE.match(text):
        raise ValueError("generated_at must be YYYY-MM-DDTHH:MM:SSZ")
    try:
        parsed = datetime.strptime(text, _TS_FORMAT)
    except ValueError as exc:
        raise ValueError(
            "generated_at must be YYYY-MM-DDTHH:MM:SSZ") from exc
    if parsed.strftime(_TS_FORMAT) != text:
        raise ValueError("generated_at must be YYYY-MM-DDTHH:MM:SSZ")
    return text


def _sanitized_filters(filters: dict[str, Any]) -> dict[str, Any]:
    """Never echo a raw search term in export metadata (it may be an id)."""
    out = dict(filters)
    if out.get("search") is not None:
        out["search"] = "[redacted]"
    return out


def _detail_text(event: dict[str, Any]) -> str:
    detail = event.get("detail")
    if isinstance(detail, str):
        return detail
    return json.dumps(detail if detail is not None else {},
                      ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _csv_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    if text.startswith(_FORMULA_PREFIXES):
        text = "'" + text
    return text


def _md_inline(value: Any) -> str:
    text = "" if value is None else str(value)
    text = html.escape(text, quote=False)
    text = text.replace("\\", "\\\\")
    text = text.replace("|", "\\|")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.replace("\n", "<br>")


def _render_json(project_title: str, generated: str, query: dict[str, Any],
                 verification: dict[str, Any],
                 disclosure: dict[str, Any]) -> bytes:
    payload = {
        "export": "qualix-audit",
        "version": 1,
        "generated_at": generated,
        "project": {"title": project_title},
        "scope": {
            "filtered": any(value not in (None, [], "") for key, value in
                            query["filters"].items() if key != "event_types")
            or bool(query["filters"].get("event_types")),
            "full_chain_verification": True,
        },
        "redaction": {
            "policy": "sensitive-fields-redacted",
            "fields": sorted(SENSITIVE_DETAIL_KEYS),
            "filters": "search term redacted",
        },
        "filters": query["filters"],
        "total": query["total"],
        "returned": query["returned"],
        "order": query["order"],
        "verification": verification,
        "disclosure": disclosure,
        "events": query["events"],
    }
    return (json.dumps(payload, ensure_ascii=False, indent=2,
                       sort_keys=True) + "\n").encode("utf-8")


def _render_csv(query: dict[str, Any]) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow([
        "seq", "occurred_at", "user_id", "event_type", "item_id",
        "command_status", "detail", "prev_hash", "hash",
    ])
    for event in query["events"]:
        writer.writerow([
            _csv_cell(event.get("seq")),
            _csv_cell(event.get("occurred_at")),
            _csv_cell(event.get("user_id")),
            _csv_cell(event.get("event_type")),
            _csv_cell(event.get("item_id")),
            _csv_cell(event.get("command_status")),
            _csv_cell(_detail_text(event)),
            _csv_cell(event.get("prev_hash")),
            _csv_cell(event.get("hash")),
        ])
    return buf.getvalue().encode("utf-8")


def _filters_summary(filters: dict[str, Any]) -> str:
    active = {key: value for key, value in filters.items()
              if value not in (None, [], "")}
    return json.dumps(active, ensure_ascii=False, sort_keys=True)


def _render_html(project_title: str, generated: str, query: dict[str, Any],
                 verification: dict[str, Any],
                 disclosure: dict[str, Any]) -> bytes:
    valid = bool(verification.get("ok"))
    badge = "VALID" if valid else "INVALID"
    badge_class = "ok" if valid else "bad"
    esc = lambda value: html.escape(  # noqa: E731
        "" if value is None else str(value), quote=True)
    rows = []
    for event in query["events"]:
        rows.append(
            "<tr>"
            f"<td class=\"num\">{esc(event.get('seq'))}</td>"
            f"<td class=\"nowrap\">{esc(event.get('occurred_at'))}</td>"
            f"<td><code>{esc(event.get('event_type'))}</code></td>"
            f"<td class=\"mono\">{esc(event.get('item_id') or '—')}</td>"
            f"<td>{esc(event.get('user_id') or '—')}</td>"
            f"<td class=\"detail\"><code>{esc(_detail_text(event))}</code></td>"
            "</tr>")
    ai = disclosure.get("ai", {})
    mcp = disclosure.get("mcp", {})
    privacy = disclosure.get("privacy", {})
    event_rows = "\n".join(rows) if rows else (
        "<tr><td colspan=\"6\" class=\"empty\">No matching audit events.</td></tr>")
    doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>qualix audit log — {esc(project_title)}</title>
<style>
:root {{ color-scheme: light; }}
* {{ box-sizing: border-box; }}
body {{ margin: 0; padding: 28px; font: 14px/1.45 -apple-system, "Segoe UI", Roboto, sans-serif; color: #1d2433; background: #f5f7fb; }}
main {{ max-width: 1180px; margin: 0 auto; background: #fff; padding: 28px 32px; border-radius: 12px; box-shadow: 0 2px 16px rgba(20,30,60,.08); }}
h1 {{ margin: 0 0 4px; font-size: 24px; }}
h2 {{ margin: 26px 0 10px; font-size: 16px; }}
.meta {{ color: #5a657a; margin: 0 0 16px; }}
.badge {{ display: inline-block; padding: 3px 10px; border-radius: 999px; font-weight: 700; font-size: 12px; letter-spacing: .04em; }}
.badge.ok {{ background: #e2f5ea; color: #136b3c; }}
.badge.bad {{ background: #fde8e8; color: #a01a1a; }}
.cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; margin: 14px 0; }}
.card {{ border: 1px solid #dde3ee; border-radius: 8px; padding: 10px 12px; }}
.card b {{ display: block; font-size: 19px; }}
.card span {{ color: #5a657a; font-size: 12px; }}
table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; }}
th {{ text-align: left; background: #eef2f8; border-bottom: 2px solid #cbd5e4; padding: 7px 8px; position: sticky; top: 0; }}
td {{ vertical-align: top; border-bottom: 1px solid #e8edf5; padding: 6px 8px; }}
tr:nth-child(even) td {{ background: #fafbfe; }}
.num {{ text-align: right; }}
.nowrap {{ white-space: nowrap; }}
.mono, code {{ font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 11.5px; }}
.detail {{ word-break: break-word; }}
.detail code {{ white-space: pre-wrap; }}
.empty {{ text-align: center; color: #5a657a; padding: 18px; }}
.filters {{ font-family: ui-monospace, monospace; font-size: 11.5px; background: #f2f5fa; padding: 8px 10px; border-radius: 6px; word-break: break-word; }}
footer {{ margin-top: 22px; color: #5a657a; font-size: 11.5px; border-top: 1px solid #e2e8f2; padding-top: 10px; }}
@media print {{ body {{ background: #fff; padding: 0; }} main {{ box-shadow: none; padding: 0; max-width: none; }} th {{ position: static; }} }}
</style>
</head>
<body>
<main>
<h1>qualix audit log</h1>
<p class="meta">Project: <b>{esc(project_title)}</b> · Generated: {esc(generated)} · Order: {esc(query['order'])}<br>
Hash chain: <span class="badge {badge_class}">{badge}</span> ({esc(verification.get('events', 0))} events, {len(verification.get('errors') or [])} errors)</p>
<h2>Disclosure summary</h2>
<div class="cards">
  <div class="card"><b>{esc(disclosure.get('events', {}).get('total', 0))}</b><span>Audit events</span></div>
  <div class="card"><b>{esc(query['total'])}</b><span>Matching events</span></div>
  <div class="card"><b>{esc(ai.get('runs', 0))}</b><span>AI runs</span></div>
  <div class="card"><b>{esc(ai.get('confirmed_by_human', 0))}</b><span>Human-confirmed AI suggestions</span></div>
  <div class="card"><b>{esc(ai.get('confirmed_by_autonomy', 0))}</b><span>Policy-confirmed AI suggestions</span></div>
  <div class="card"><b>{esc(mcp.get('tool_calls', 0))}</b><span>MCP tool calls ({esc(mcp.get('permission_denied', 0))} denied)</span></div>
  <div class="card"><b>{esc(privacy.get('tombstones', 0))}</b><span>Withdrawal tombstones</span></div>
</div>
<p class="meta">AI disclosure: suggestions require explicit human confirmation by default; autonomous policy confirmations (cruise/full-auto) are labeled by decision source, journaled, reversible and counted separately. Counts only; no source text or participant identifiers are included in this summary.</p>
<h2>Filters</h2>
<p class="filters">{esc(_filters_summary(query['filters']))}</p>
<h2>Events</h2>
<table>
<thead><tr><th>#</th><th>Time (UTC)</th><th>Event</th><th>Item</th><th>Actor</th><th>Detail</th></tr></thead>
<tbody>
{event_rows}
</tbody>
</table>
<footer>Generated locally by qualix. The full event log is append-only and hash-chained; verification above covers the entire chain, not only filtered events. Sensitive consent fields (participant code/name, contact, notes) are redacted in exported event details and search filter terms are not echoed in export metadata.</footer>
</main>
</body>
</html>
"""
    return doc.encode("utf-8")


def _render_markdown(project_title: str, generated: str,
                     query: dict[str, Any], verification: dict[str, Any],
                     disclosure: dict[str, Any]) -> bytes:
    valid = bool(verification.get("ok"))
    ai = disclosure.get("ai", {})
    mcp = disclosure.get("mcp", {})
    privacy = disclosure.get("privacy", {})
    lines = [
        "# qualix audit log",
        "",
        f"- Project: {_md_inline(project_title)}",
        f"- Generated: {generated}",
        f"- Match order: {query['order']}",
        f"- Hash chain: **{'VALID' if valid else 'INVALID'}** "
        f"({verification.get('events', 0)} events, "
        f"{len(verification.get('errors') or [])} errors)",
        f"- Matching events: {query['total']} (returned {query['returned']})",
        f"- Filters: `{_filters_summary(query['filters'])}`",
        "",
        "## Disclosure summary",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Audit events | {disclosure.get('events', {}).get('total', 0)} |",
        f"| AI runs | {ai.get('runs', 0)} |",
        f"| AI suggestions | {ai.get('suggestions', 0)} |",
        f"| Confirmed AI suggestions | "
        f"{ai.get('suggestion_statuses', {}).get('confirmed', 0)} |",
        f"| Confirmed by human | {ai.get('confirmed_by_human', 0)} |",
        f"| Confirmed by autonomy policy | "
        f"{ai.get('confirmed_by_autonomy', 0)} |",
        f"| Ungrounded AI suggestions | {ai.get('ungrounded', 0)} |",
        f"| MCP tool calls | {mcp.get('tool_calls', 0)} "
        f"({mcp.get('permission_denied', 0)} denied) |",
        f"| Withdrawal tombstones | {privacy.get('tombstones', 0)} |",
        "",
        "## Events",
        "",
        "| # | Time (UTC) | Event | Item | Actor | Detail |",
        "|---|---|---|---|---|---|",
    ]
    for event in query["events"]:
        lines.append(
            f"| {event.get('seq')} | {_md_inline(event.get('occurred_at'))} | "
            f"`{_md_inline(event.get('event_type'))}` | "
            f"{_md_inline(event.get('item_id') or '—')} | "
            f"{_md_inline(event.get('user_id') or '—')} | "
            f"{_md_inline(_detail_text(event))} |")
    if not query["events"]:
        lines.append("| — | — | — | — | — | No matching audit events. |")
    lines += [
        "",
        "> Generated locally by qualix. The hash chain verification covers the "
        "entire append-only log; AI suggestions require human confirmation by "
        "default, while labeled autonomous policy confirmations are counted "
        "separately and remain reversible. "
        "Sensitive consent fields (participant code/name, contact, notes) "
        "are redacted in exported event details and search filter terms are "
        "not echoed in export metadata.",
        "",
    ]
    return "\n".join(lines).encode("utf-8")


def build_audit_export(
    project: Project,
    fmt: str = "json",
    *,
    event_type: str | None = None,
    event_types: list[str] | None = None,
    user_id: str | None = None,
    item_id: str | None = None,
    since: str | None = None,
    until: str | None = None,
    search: str | None = None,
    order: str = "asc",
    generated_at: str | None = None,
    max_events: int = MAX_EXPORT_EVENTS,
) -> AuditExportResult:
    fmt_key = normalize_format(fmt)
    if isinstance(max_events, bool) or not isinstance(max_events, int) \
            or max_events < 1 or max_events > MAX_EXPORT_EVENTS:
        raise ValueError(
            f"max_events must be an integer between 1 and {MAX_EXPORT_EVENTS}")
    generated = (_safe_timestamp(generated_at) if generated_at is not None
                 else utcnow())
    # One deferred read transaction keeps events, chain verification, counts
    # and disclosure statistics on the same SQLite snapshot even if another
    # connection commits while the export is being built.
    own_tx = not project.conn.in_transaction
    if own_tx:
        project.conn.execute("BEGIN DEFERRED")
    try:
        query = audit_svc.query_events(
            project, event_type=event_type, event_types=event_types,
            user_id=user_id, item_id=item_id, since=since, until=until,
            search=search, limit=max_events, offset=0, order=order)
        if query["total"] > max_events:
            raise ValueError(
                f"too many matching audit events ({query['total']}); narrow "
                f"the filters or raise max_events (limit {MAX_EXPORT_EVENTS})")
        verification = audit_svc.verify_chain(project)
        disclosure = audit_svc.stats(project)
        project_title = str(project.info().get("title") or "")
    finally:
        if own_tx and project.conn.in_transaction:
            try:
                project.conn.rollback()
            except Exception:
                pass
    disclosure["generated_at"] = generated
    query = dict(query)
    query["events"] = _sanitized_events(query["events"])
    query["filters"] = _sanitized_filters(query["filters"])
    if fmt_key == "json":
        data = _render_json(project_title, generated, query, verification,
                            disclosure)
    elif fmt_key == "csv":
        data = _render_csv(query)
    elif fmt_key == "html":
        data = _render_html(project_title, generated, query, verification,
                            disclosure)
    else:
        data = _render_markdown(project_title, generated, query, verification,
                                disclosure)
    stamp = generated.replace("-", "").replace(":", "")
    filename = f"qualix-audit-{stamp}.{EXTENSIONS[fmt_key]}"
    return AuditExportResult(
        data=data, filename=filename, media_type=MEDIA_TYPES[fmt_key],
        format=fmt_key, total=query["total"], returned=query["returned"],
        verification_ok=bool(verification.get("ok")),
        filters=query["filters"])
