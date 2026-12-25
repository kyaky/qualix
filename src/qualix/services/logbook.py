"""Research logbook / diary entries stored in project settings (COL-06 / AI-09).

Entries are project-local, human-readable records of methodological decisions,
reflections and events with tags and optional links to items.  No schema
migration is required; writes are transactional/audited and withdrawal scrubs
matching text.
"""

from __future__ import annotations

import copy
import html as html_lib
import json
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

from ..db import ConflictError, Project, new_id, utcnow
from . import audit as audit_svc

MAX_ENTRIES = 2000
MAX_TITLE = 200
MAX_BODY = 20_000
MAX_TAGS = 20
MAX_TAG_LEN = 40
MAX_LINKS = 50
KINDS = ("note", "decision", "reflection", "method", "event")
_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _parse_date(value: Any, *, name: str) -> str:
    from datetime import datetime
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a string")
    text = value.strip()
    if len(text) == 10:
        try:
            day = datetime.strptime(text, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError(f"{name} must be YYYY-MM-DD or UTC timestamp") from exc
        if day.strftime("%Y-%m-%d") != text:
            raise ValueError(f"{name} must be YYYY-MM-DD or UTC timestamp")
        return text + "T00:00:00Z"
    try:
        dt = datetime.strptime(text, _TS_FORMAT)
    except ValueError as exc:
        raise ValueError(f"{name} must be YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ") from exc
    if dt.strftime(_TS_FORMAT) != text:
        raise ValueError(f"{name} must be YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ")
    return text


def _check_user(project: Project, user_id: str | None) -> str | None:
    if user_id is None:
        return None
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("user_id must be a non-empty string")
    if project.query_one("SELECT 1 FROM users WHERE id = ?", (user_id,)) is None:
        raise ValueError(f"user_id not found: {user_id}")
    return user_id


def _clean_tags(raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_TAGS:
        raise ValueError(f"tags must be a list of up to {MAX_TAGS} strings")
    out: list[str] = []
    seen: set[str] = set()
    for tag in raw:
        if not isinstance(tag, str):
            raise ValueError("tags must contain strings")
        value = tag.strip()
        if not value or len(value) > MAX_TAG_LEN:
            raise ValueError(
                f"tags must be non-empty strings <= {MAX_TAG_LEN} chars")
        key = value.casefold()
        if key not in seen:
            seen.add(key)
            out.append(value)
    return out


def _clean_links(project: Project, raw: Any,
                 allowed_missing: set[str] | frozenset[str] = frozenset()
                 ) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_LINKS:
        raise ValueError(f"links must be a list of up to {MAX_LINKS} item ids")
    out: list[str] = []
    for item_id in raw:
        if not isinstance(item_id, str) or not item_id.strip():
            raise ValueError("links must contain non-empty item ids")
        ident = item_id.strip()
        exists = project.query_one(
            "SELECT 1 FROM items WHERE id = ?", (ident,)) is not None
        if not exists and ident not in allowed_missing:
            raise ValueError(f"linked item not found: {ident}")
        if ident not in out:
            out.append(ident)
    return out


def _sanitize_entry(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    eid = raw.get("id")
    title = raw.get("title")
    if not isinstance(eid, str) or not eid or not isinstance(title, str):
        return None
    body = raw.get("body") if isinstance(raw.get("body"), str) else ""
    kind = raw.get("kind") if raw.get("kind") in KINDS else "note"
    tags = [t.strip() for t in (raw.get("tags") or [])
            if isinstance(t, str) and t.strip()][:MAX_TAGS]
    links = [x for x in (raw.get("links") or [])
             if isinstance(x, str) and x][:MAX_LINKS]
    return {
        "id": eid, "title": title[:MAX_TITLE], "body": body[:MAX_BODY],
        "kind": kind, "tags": tags, "links": links,
        "occurred_at": raw.get("occurred_at") if isinstance(
            raw.get("occurred_at"), str) else "",
        "created_at": raw.get("created_at") if isinstance(
            raw.get("created_at"), str) else "",
        "updated_at": raw.get("updated_at") if isinstance(
            raw.get("updated_at"), str) else "",
        "created_by": raw.get("created_by") if isinstance(
            raw.get("created_by"), str) else None,
        "updated_by": raw.get("updated_by") if isinstance(
            raw.get("updated_by"), str) else None,
        "revision": raw.get("revision") if isinstance(
            raw.get("revision"), int) and not isinstance(
                raw.get("revision"), bool) and raw.get("revision") >= 0 else 0,
        "redacted": bool(raw.get("redacted")),
    }


def _load(project: Project) -> list[dict[str, Any]]:
    settings = project.settings()
    raw = settings.get("logbook") if isinstance(settings, dict) else None
    if not isinstance(raw, list):
        return []
    return [e for e in (_sanitize_entry(x) for x in raw) if e is not None]


def privacy_revision(project: Project) -> int:
    """Monotonic project privacy generation bumped on every withdrawal."""
    value = project.settings().get("privacy_revision")
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def privacy_changed_at(project: Project) -> str | None:
    value = project.settings().get("privacy_changed_at")
    return value if isinstance(value, str) and value else None


_TS_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$")


def _parse_utc(value: Any, *, name: str) -> datetime:
    if not isinstance(value, str) or not _TS_RE.fullmatch(value):
        raise ValueError(f"{name} must be a UTC timestamp ending in Z")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{name} must be a valid UTC timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise ValueError(f"{name} must be a UTC timestamp")
    return parsed


def finalize_privacy_cutoff(project: Project) -> None:
    """Finalize a committed-withdrawal cutoff before validating drafts."""
    # Never finalize inside an active outer transaction: a later rejection
    # would roll the finalization back and leave the cutoff pending.
    if getattr(project, "_tx_depth", 0) > 0 or project.conn.in_transaction:
        return
    if not project.settings().get("privacy_cutoff_pending"):
        return
    with project.transaction():
        settings = project.settings()
        if not settings.get("privacy_cutoff_pending"):
            return
        settings["privacy_changed_at"] = datetime.now(
            timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        settings["privacy_cutoff_pending"] = False
        project.execute(
            "UPDATE project SET settings = ?, modified_at = ?",
            (json.dumps(settings), utcnow()))
        project.touch()


def _check_privacy(project: Project, expected_privacy_revision: Any,
                   draft_started_at: Any) -> None:
    """Reject writes whose pending draft predates the latest withdrawal.

    A client that captured ``draft_started_at`` before the latest withdrawal
    cannot safely submit the draft even if it later learned the new privacy
    generation.  Clients that send a fresh timestamp (after the withdrawal, or
    in a project with no withdrawals yet) are accepted; callers without a
    timestamp must supply the current expected privacy generation.
    """
    if project.settings().get("privacy_cutoff_pending"):
        # Rechecked under the write lock: a purge committed after our
        # preflight finalization attempt.  Reject; the post-commit callback or
        # the next request's preflight finalizes the cutoff.
        raise ConflictError(
            "privacy withdrawal cutoff is finalizing; retry the write")
    current = privacy_revision(project)
    if draft_started_at is not None:
        started = _parse_utc(draft_started_at, name="draft_started_at")
        changed_raw = privacy_changed_at(project)
        if changed_raw is not None:
            changed = _parse_utc(changed_raw, name="privacy_changed_at")
            if started <= changed:
                raise ConflictError(
                    "logbook draft started before the latest privacy "
                    "withdrawal; reload and retry")
            return
        if current == 0:
            return
    if current > 0:
        if expected_privacy_revision is None:
            raise ConflictError(
                "logbook privacy revision changed; reload and provide "
                "expected_privacy_revision")
        if expected_privacy_revision != current:
            raise ConflictError(
                "logbook privacy revision changed; reload and retry")
    elif (expected_privacy_revision is not None
          and expected_privacy_revision != 0):
        raise ConflictError(
            "logbook privacy revision changed; reload and retry")


def _validate_fields(project: Project, *, title: Any, body: Any, kind: Any,
                     tags: Any, links: Any, occurred_at: Any,
                     allowed_missing_links: set[str] | frozenset[str]
                     = frozenset()) -> dict[str, Any]:
    if not isinstance(title, str) or not title.strip():
        raise ValueError("title must be a non-empty string")
    if len(title) > MAX_TITLE:
        raise ValueError(f"title must be <= {MAX_TITLE} characters")
    if not isinstance(body, str):
        raise ValueError("body must be a string")
    if len(body) > MAX_BODY:
        raise ValueError(f"body must be <= {MAX_BODY} characters")
    if kind not in KINDS:
        raise ValueError("kind must be one of: " + ", ".join(KINDS))
    return {
        "title": title.strip(), "body": body, "kind": kind,
        "tags": _clean_tags(tags),
        "links": _clean_links(project, links, allowed_missing_links),
        "occurred_at": _parse_date(occurred_at, name="occurred_at"),
    }


def _filtered_entries(project: Project, *, search: str | None = None,
                      tag: str | None = None,
                      linked_item_id: str | None = None,
                      kind: str | None = None) -> list[dict[str, Any]]:
    if search is not None and (not isinstance(search, str) or len(search) > 500):
        raise ValueError("search must be a string <= 500 characters")
    if tag is not None and (not isinstance(tag, str) or not tag.strip()):
        raise ValueError("tag must be a non-empty string")
    if linked_item_id is not None and (
            not isinstance(linked_item_id, str) or not linked_item_id.strip()):
        raise ValueError("link must be a non-empty item id")
    if kind is not None and kind not in KINDS:
        raise ValueError("kind must be one of: " + ", ".join(KINDS))
    entries = _load(project)
    if kind is not None:
        entries = [e for e in entries if e["kind"] == kind]
    if tag is not None:
        needle = tag.strip().casefold()
        entries = [e for e in entries
                   if any(t.casefold() == needle for t in e["tags"])]
    if linked_item_id is not None:
        entries = [e for e in entries
                   if linked_item_id.strip() in e["links"]]
    if search is not None and search.strip():
        needle = search.strip().casefold()
        entries = [e for e in entries if needle in e["title"].casefold()
                   or needle in e["body"].casefold()
                   or any(needle in t.casefold() for t in e["tags"])]
    entries.sort(key=lambda e: (e["occurred_at"] or "", e["created_at"] or "",
                                e["id"]), reverse=True)
    return entries


def list_entries(project: Project, *, search: str | None = None,
                 tag: str | None = None, linked_item_id: str | None = None,
                 kind: str | None = None, limit: int = 200,
                 offset: int = 0) -> list[dict[str, Any]]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise ValueError("limit must be an integer between 1 and 1000")
    if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 1_000_000:
        raise ValueError("offset must be an integer >= 0")
    entries = _filtered_entries(
        project, search=search, tag=tag, linked_item_id=linked_item_id,
        kind=kind)
    return [copy.deepcopy(e) for e in entries[offset:offset + limit]]


def count_entries(project: Project, *, search: str | None = None,
                  tag: str | None = None, linked_item_id: str | None = None,
                  kind: str | None = None) -> int:
    return len(_filtered_entries(
        project, search=search, tag=tag, linked_item_id=linked_item_id,
        kind=kind))


@contextmanager
def _read_snapshot(project: Project):
    """Hold one consistent read snapshot across entries/tags/generation."""
    own_tx = not project.conn.in_transaction
    if own_tx:
        project.conn.execute("BEGIN DEFERRED")
    try:
        yield
    finally:
        if own_tx and project.conn.in_transaction:
            try:
                project.conn.rollback()
            except Exception:
                pass


def snapshot_page(project: Project, *, search: str | None = None,
                  tag: str | None = None, linked_item_id: str | None = None,
                  kind: str | None = None, limit: int = 200,
                  offset: int = 0) -> dict[str, Any]:
    """Entries, totals, tags and privacy generation from one read snapshot."""
    with _read_snapshot(project):
        entries = list_entries(
            project, search=search, tag=tag, linked_item_id=linked_item_id,
            kind=kind, limit=limit, offset=offset)
        total = count_entries(
            project, search=search, tag=tag, linked_item_id=linked_item_id,
            kind=kind)
        tags = tags_summary(project)
        generation = privacy_revision(project)
    return {
        "entries": entries, "tags": tags, "count": len(entries),
        "total": total, "has_more": offset + len(entries) < total,
        "privacy_revision": generation,
    }


def snapshot_entry(project: Project, entry_id: str) -> dict[str, Any]:
    """One entry and the privacy generation from a single read snapshot."""
    with _read_snapshot(project):
        entry = get_entry(project, entry_id)
        generation = privacy_revision(project)
    return {"entry": entry, "privacy_revision": generation}


def get_entry(project: Project, entry_id: str) -> dict[str, Any]:
    if not isinstance(entry_id, str) or not entry_id:
        raise ValueError("entry_id must be a non-empty string")
    for entry in _load(project):
        if entry["id"] == entry_id:
            return copy.deepcopy(entry)
    raise KeyError(f"logbook entry not found: {entry_id}")


def create_entry(project: Project, *, title: Any, body: Any = "",
                 kind: Any = "note", tags: Any = None, links: Any = None,
                 occurred_at: Any = None, user_id: str | None = None,
                 expected_privacy_revision: Any = None,
                 draft_started_at: Any = None
                 ) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if expected_privacy_revision is not None and (
            isinstance(expected_privacy_revision, bool)
            or not isinstance(expected_privacy_revision, int)
            or expected_privacy_revision < 0):
        raise ValueError(
            "expected_privacy_revision must be a non-negative integer")
    actor = _check_user(project, user_id)
    now = utcnow()
    fields = _validate_fields(
        project, title=title, body=body, kind=kind, tags=tags, links=links,
        occurred_at=occurred_at if occurred_at is not None else now)
    finalize_privacy_cutoff(project)
    with project.transaction():
        _check_privacy(project, expected_privacy_revision, draft_started_at)
        entries = _load(project)
        if len(entries) >= MAX_ENTRIES:
            raise ValueError(f"logbook entry limit reached ({MAX_ENTRIES})")
        entry = {
            "id": new_id(), **fields, "created_at": now, "updated_at": now,
            "created_by": actor, "updated_by": actor, "revision": 0,
            "redacted": False,
        }
        entries.append(entry)
        project.update_settings(logbook=entries)
        audit_svc.record_event(
            project, "logbook.created", item_id=entry["id"], user_id=actor,
            detail={"entry_id": entry["id"], "kind": kind,
                    "tags": len(fields["tags"]), "links": len(fields["links"])})
    return copy.deepcopy(entry)


def update_entry(project: Project, entry_id: str, *, title: Any = None,
                 body: Any = None, kind: Any = None, tags: Any = None,
                 links: Any = None, occurred_at: Any = None,
                 user_id: str | None = None,
                 expected_revision: Any = None,
                 expected_privacy_revision: Any = None,
                 draft_started_at: Any = None) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if not isinstance(entry_id, str) or not entry_id:
        raise ValueError("entry_id must be a non-empty string")
    if all(v is None for v in (title, body, kind, tags, links, occurred_at)):
        raise ValueError("at least one field must be provided")
    if expected_revision is not None and (
            isinstance(expected_revision, bool)
            or not isinstance(expected_revision, int)
            or expected_revision < 0):
        raise ValueError("expected_revision must be a non-negative integer")
    if expected_privacy_revision is not None and (
            isinstance(expected_privacy_revision, bool)
            or not isinstance(expected_privacy_revision, int)
            or expected_privacy_revision < 0):
        raise ValueError(
            "expected_privacy_revision must be a non-negative integer")
    actor = _check_user(project, user_id)
    finalize_privacy_cutoff(project)
    with project.transaction():
        entries = _load(project)
        current = next((e for e in entries if e["id"] == entry_id), None)
        if current is None:
            raise KeyError(f"logbook entry not found: {entry_id}")
        if (expected_revision is not None
                and current.get("revision", 0) != expected_revision):
            raise ConflictError(
                "logbook entry changed since it was loaded; reload and retry")
        # Pending edits are checked against the withdrawal timeline and the
        # project privacy generation (see _check_privacy).
        _check_privacy(project, expected_privacy_revision, draft_started_at)
        # A privacy withdrawal may have scrubbed this entry while an older
        # client still holds the pre-withdrawal body.  Require an explicit
        # revision for scrubbed entries so an omitted/revisionless stale PATCH
        # cannot reintroduce withdrawn content.
        if expected_revision is None and current.get("redacted"):
            raise ConflictError(
                "logbook entry was privacy-redacted; reload and provide "
                "expected_revision")
        merged = {
            "title": title if title is not None else current["title"],
            "body": body if body is not None else current["body"],
            "kind": kind if kind is not None else current["kind"],
            "tags": tags if tags is not None else current["tags"],
            "links": links if links is not None else current["links"],
            "occurred_at": occurred_at if occurred_at is not None
            else current["occurred_at"],
        }
        fields = _validate_fields(
            project, **merged,
            allowed_missing_links=frozenset(current.get("links") or []))
        changed = [k for k, v in fields.items() if current.get(k) != v]
        current.update(fields)
        current["revision"] = current.get("revision", 0) + 1
        current["updated_at"] = utcnow()
        current["updated_by"] = actor
        project.update_settings(logbook=entries)
        audit_svc.record_event(
            project, "logbook.updated", item_id=entry_id, user_id=actor,
            detail={"entry_id": entry_id, "changed": changed})
        result = copy.deepcopy(current)
    return result


def delete_entry(project: Project, entry_id: str, *,
                 user_id: str | None = None,
                 expected_revision: int | None = None) -> bool:
    from ..db import ConflictError
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if not isinstance(entry_id, str) or not entry_id:
        raise ValueError("entry_id must be a non-empty string")
    actor = _check_user(project, user_id)
    with project.transaction():
        entries = _load(project)
        current = next((e for e in entries if e["id"] == entry_id), None)
        if current is None:
            raise KeyError(f"logbook entry not found: {entry_id}")
        if expected_revision is not None \
                and int(current.get("revision", 0)) != int(expected_revision):
            raise ConflictError(
                "logbook entry changed; reload before deleting")
        kept = [e for e in entries if e["id"] != entry_id]
        project.update_settings(logbook=kept)
        audit_svc.record_event(
            project, "logbook.deleted", item_id=entry_id, user_id=actor,
            detail={"entry_id": entry_id})
    return True


def tags_summary(project: Project) -> list[dict[str, Any]]:
    counts: dict[str, tuple[str, int]] = {}
    for entry in _load(project):
        for tag in entry["tags"]:
            key = tag.casefold()
            label, n = counts.get(key, (tag, 0))
            counts[key] = (label, n + 1)
    return [{"tag": label, "count": n}
            for label, n in sorted(counts.values(),
                                   key=lambda x: (-x[1], x[0].casefold()))]


def export_logbook(project: Project, format: str, *,
                  when: str | None = None, search: str | None = None,
                  tag: str | None = None, linked_item_id: str | None = None,
                  kind: str | None = None) -> tuple[bytes, str, str]:
    """Read-only deterministic logbook export: md, html, json or pdf."""
    fmt = str(format or "").strip().lower()
    alias = {"markdown": "md", "htm": "html"}.get(fmt, fmt)
    if alias not in ("md", "html", "json", "pdf"):
        raise ValueError(
            "unsupported logbook format: choose md, html, json, pdf")
    entries = [copy.deepcopy(e) for e in _filtered_entries(
        project, search=search, tag=tag, linked_item_id=linked_item_id,
        kind=kind)]
    generated = when or utcnow()
    project_title = project.info().get("title") or "qualix project"
    if alias == "json":
        payload = {"generated_at": generated, "project": project_title,
                   "entries": entries}
        data = json.dumps(payload, ensure_ascii=False, indent=2,
                          sort_keys=True) + "\n"
        return data.encode("utf-8"), "application/json; charset=utf-8", "logbook.json"
    if alias == "pdf":
        from . import pdf as pdf_svc

        blocks: list[dict[str, Any]] = []
        if not entries:
            blocks.append({"type": "paragraph",
                           "text": "No logbook entries."})
        for e in entries:
            blocks.append({
                "type": "heading3",
                "text": f"{e['occurred_at']} · {e['title']}"})
            meta = (f"Kind: {e['kind']} · Tags: "
                    f"{', '.join(e['tags']) or '—'} · Links: "
                    f"{', '.join(e['links']) or '—'}")
            blocks.append({"type": "meta", "text": meta})
            if e["body"]:
                blocks.append({"type": "paragraph", "text": e["body"]})
        data = pdf_svc.render_pdf(
            title=f"Logbook — {project_title}",
            subtitle=f"Generated: {generated}", blocks=blocks)
        return data, "application/pdf", "logbook.pdf"
    if alias == "md":
        lines = [f"# Logbook — {project_title}", "",
                 f"Generated: {generated}", ""]
        if not entries:
            lines.append("_No logbook entries._")
        for e in entries:
            lines += [f"## {e['occurred_at']} · {e['title']}", "",
                      f"- Kind: {e['kind']}",
                      f"- Tags: {', '.join(e['tags']) or '—'}",
                      f"- Links: {', '.join(e['links']) or '—'}", ""]
            if e["body"]:
                lines += [e["body"], ""]
        data = "\n".join(lines).rstrip() + "\n"
        return data.encode("utf-8"), "text/markdown; charset=utf-8", "logbook.md"
    esc = html_lib.escape
    parts = [
        "<!doctype html><html><head><meta charset=\"utf-8\">",
        f"<title>Logbook — {esc(project_title)}</title>",
        "<style>body{font-family:system-ui,sans-serif;max-width:820px;"
        "margin:36px auto;padding:0 18px;line-height:1.55}"
        "article{border-bottom:1px solid #ddd;padding:14px 0}"
        "h1{font-size:22px} h2{font-size:16px;margin:0 0 6px}"
        ".meta{color:#555;font-size:12px} .body{white-space:pre-wrap}</style>",
        "</head><body>",
        f"<h1>Logbook — {esc(project_title)}</h1>",
        f"<p class=\"meta\">Generated: {esc(generated)}</p>",
    ]
    if not entries:
        parts.append("<p><em>No logbook entries.</em></p>")
    for e in entries:
        parts += [
            "<article>",
            f"<h2>{esc(e['occurred_at'])} · {esc(e['title'])}</h2>",
            f"<div class=\"meta\">Kind: {esc(e['kind'])} · Tags: "
            f"{esc(', '.join(e['tags']) or '—')} · Links: "
            f"{esc(', '.join(e['links']) or '—')}</div>",
            f"<div class=\"body\">{esc(e['body'])}</div>",
            "</article>",
        ]
    parts.append("</body></html>")
    return ("\n".join(parts)).encode("utf-8"), \
        "text/html; charset=utf-8", "logbook.html"
