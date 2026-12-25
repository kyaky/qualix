"""Codes and coding references (the core coding workflow)."""

from __future__ import annotations

from typing import Any

from ..constants import ItemType
from ..db import ConflictError, Project, new_id, utcnow
from ..text import clamp_span, merge_spans
from . import audit as audit_svc
from . import items as items_svc
from . import sources as sources_svc


def _row(row) -> dict[str, Any] | None:
    return None if row is None else dict(row)


def create_code(
    project: Project,
    name: str,
    *,
    parent_id: str | None = None,
    description: str = "",
    aggregate: bool = False,
    color_argb: int | None = None,
    nickname: str = "",
    role: str | None = None,
    code_role: str | None = None,
    created_by: str | None = None,
    item_id: str | None = None,
    ordinal: int | None = None,
    props: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if parent_id is not None:
        parent = items_svc.require(project, parent_id)
        if parent["type"] not in (ItemType.FOLDER, ItemType.CODE):
            raise ValueError("a code's parent must be a folder or another code")
    resolved_role = code_role if code_role is not None else (role or "theme")
    return items_svc.create(
        project, type=ItemType.CODE, name=name, parent_id=parent_id,
        description=description, aggregate=int(aggregate),
        color_argb=color_argb, nickname=nickname, code_role=resolved_role,
        props=props, created_by=created_by, item_id=item_id,
        ordinal=ordinal,
    )


def get_code(project: Project, code_id: str) -> dict[str, Any]:
    item = items_svc.require(project, code_id)
    if item["type"] != ItemType.CODE:
        raise ValueError(f"item {code_id} is not a code")
    return item


def require_codable_code(project: Project, code_id: str) -> dict[str, Any]:
    """Return a code item, rejecting category nodes from direct coding."""
    code = get_code(project, code_id)
    if code.get("code_role") == "category" or code.get("subtype") == "category":
        raise ValueError(
            f"code_is_category: code {code['name']!r} is a category; "
            "choose a subcode")
    return code


def update_code(project: Project, code_id: str, *, name: Any = None,
                description: Any = None, nickname: Any = None,
                color_argb: Any = None, aggregate: Any = None,
                role: Any = None, code_role: Any = None) -> dict[str, Any]:
    """Update editable code properties with audit/undo snapshots."""
    if project.readonly:
        raise PermissionError("project is opened read-only")
    code = get_code(project, code_id)
    if code["system"] or code["readonly"]:
        raise PermissionError("code is read-only or system protected")
    updates: dict[str, Any] = {}
    if name is not None:
        updates["name"] = items_svc.normalize_name(name, kind="code")
        items_svc.check_sibling_name(project, code["parent_id"],
                                     updates["name"], exclude_id=code_id)
    if description is not None:
        if not isinstance(description, str):
            raise ValueError("description must be a string")
        updates["description"] = description
    if nickname is not None:
        if not isinstance(nickname, str):
            raise ValueError("nickname must be a string")
        import unicodedata
        nick = unicodedata.normalize("NFC", nickname).strip()
        if len(nick) > 64 or "/" in nick or "\\" in nick \
                or items_svc._CONTROL_RE.search(nick):
            raise ValueError(
                "nickname must be <= 64 characters without '/'/'\\' or "
                "control characters")
        if nick:
            for other in project.query(
                    "SELECT id, nickname FROM items WHERE type = 'code' "
                    "AND id != ? AND nickname != ''", (code_id,)):
                if (other["nickname"] or "").casefold() == nick.casefold():
                    raise ConflictError(
                        f"nickname_duplicate: {nick!r} is already used by "
                        f"another code")
        updates["nickname"] = nick
    if color_argb is not None:
        if isinstance(color_argb, bool) or not isinstance(color_argb, int) \
                or color_argb < 0 or color_argb > 0xFFFFFFFF:
            raise ValueError("color_argb must be an integer 0..4294967295")
        updates["color_argb"] = color_argb
    if aggregate is not None:
        if not isinstance(aggregate, bool):
            raise ValueError("aggregate must be a boolean")
        updates["aggregate"] = int(aggregate)
    new_role = code_role if code_role is not None else role
    if new_role is not None:
        if new_role not in ("theme", "category"):
            raise ValueError("role must be 'theme' or 'category'")
        if new_role == "category" and code.get("code_role") != "category":
            refs = int(project.scalar(
                "SELECT COUNT(*) FROM coding_references WHERE code_id = ?",
                (code_id,)) or 0)
            if refs:
                raise ConflictError(
                    f"code has {refs} own coding reference(s); move them "
                    "before converting to category")
        updates["code_role"] = new_role
    if not updates:
        return get_code(project, code_id)
    import unicodedata
    before_ids = items_svc.subtree_ids(project, code_id)
    before = items_svc._select_items(project, before_ids)
    now = utcnow()
    sets = ", ".join(f"{k} = ?" for k in updates)
    with project.transaction():
        project.execute(
            f"UPDATE items SET {sets}, modified_at = ? WHERE id = ?",
            (*updates.values(), now, code_id))
        if "name" in updates:
            items_svc._refresh_descendant_paths(project, code_id)
        project.touch()
        after_ids = items_svc.subtree_ids(project, code_id)
        after = items_svc._select_items(project, after_ids)
        audit_svc.record_command(
            project, "code.update", event_type="code.updated", item_id=code_id,
            detail={"code_id": code_id, "fields": sorted(updates)},
            forward={"op": "restore_rows", "table": "items", "rows": after},
            inverse={"op": "restore_rows", "table": "items", "rows": before},
        )
    return get_code(project, code_id)


def validate_span(
    project: Project,
    source_id: str,
    start_x: int,
    length_x: int,
    *,
    region_id: str | None = None,
    ref_type: str = "coding",
) -> tuple[int, int]:
    """Strictly validate a user-supplied coding span without clamping.

    Text references must fit inside the source/region text; an overlong
    selection is an error rather than a silent truncation.  Coordinate-only
    references (media rectangles, dataset rows, ``entire``/``stream``) keep
    their coordinate semantics and are not text-bound.
    """
    ref_type = ref_type or "coding"
    if ref_type not in {"coding", "stream", "image", "entire", "rows"}:
        raise ValueError(f"unsupported ref_type: {ref_type}")
    if start_x < 0 or length_x < 0:
        raise ValueError("coordinates must be non-negative")
    src = sources_svc.get(project, source_id)
    if src is None:
        raise KeyError(f"source not found: {source_id}")
    if region_id is not None:
        region = sources_svc.get_region(project, region_id)
        if region is None or region["source_id"] != source_id:
            raise ValueError("region does not belong to this source")
        limit = len(region["text"] or "")
    else:
        limit = len(src["plain_text"] or "")
    if ref_type != "coding":
        return start_x, length_x
    if limit == 0:
        if src.get("format") in ("text", "markdown", "docx", "pdf", "html",
                                 "dataset"):
            raise ValueError(
                "This source has no text to code. Add text or import a text "
                "source first.")
        # Non-text/empty media with a coding ref keeps non-negative
        # coordinate semantics (already validated above).
        return start_x, length_x
    if length_x <= 0:
        raise ValueError("length must be > 0")
    if start_x >= limit:
        raise ValueError(
            f"start {start_x} is past the end of the source ({limit})")
    end = start_x + length_x
    if end > limit:
        raise ValueError(
            f"Selection ends at character {end}, but this source has {limit} "
            "characters. Re-select the passage; nothing was coded.")
    return start_x, length_x


def _record_created_recent(project: Project, code_ids: list[str],
                           user_id: str | None = None) -> None:
    """Best-effort recents update for successful user-facing coding.

    Preference rows are not audited/journaled (GAP-CODE-05); a bad coder
    reference must never abort the coding write itself.
    """
    if project.readonly:
        return
    ids = list(dict.fromkeys(cid for cid in code_ids if isinstance(cid, str)))
    if not ids:
        return
    try:
        record_recent(project, ids, user_id=user_id, commit=False)
    except Exception:
        if user_id is not None:
            try:
                record_recent(project, ids, user_id=None, commit=False)
            except Exception:
                pass


def _find_manual_duplicate(
    project: Project, code_id: str, source_id: str, start_x: int, length_x: int,
    *, region_id: str | None, ref_type: str, start_y: int | None,
    length_y: int | None, start_z: int | None, created_by: str | None,
) -> dict[str, Any] | None:
    row = project.query_one(
        """SELECT * FROM coding_references
           WHERE code_id = ? AND source_id = ?
             AND COALESCE(region_id, '') = COALESCE(?, '')
             AND COALESCE(ref_type, 'coding') = ?
             AND start_x = ? AND length_x = ?
             AND COALESCE(start_y, -2147483648) = COALESCE(?, -2147483648)
             AND COALESCE(length_y, -2147483648) = COALESCE(?, -2147483648)
             AND COALESCE(start_z, -2147483648) = COALESCE(?, -2147483648)
             AND COALESCE(created_by, '') = COALESCE(?, '')
             AND ai_suggestion_id IS NULL
           ORDER BY id LIMIT 1""",
        (code_id, source_id, region_id, ref_type, start_x, length_x,
         start_y, length_y, start_z, created_by))
    return _row(row)


def assign_reference(
    project: Project,
    code_id: str,
    source_id: str,
    start_x: int,
    length_x: int,
    *,
    region_id: str | None = None,
    ref_type: str = "coding",
    start_y: int | None = None,
    length_y: int | None = None,
    start_z: int | None = None,
    cluster_id: int | None = None,
    created_by: str | None = None,
    on_duplicate: str = "ignore",
    _record_recent: bool = True,
) -> dict[str, Any]:
    """Strict, idempotent manual coding entry point for user surfaces.

    Returns ``{"reference": row, "created": bool, "duplicate": bool}``.
    Repeating the same manual coding call with the same coder returns the
    existing reference without writing/auditing; pass ``on_duplicate="allow"``
    (or use :func:`code_span` for legacy importers) to force a new row.
    """
    if on_duplicate not in ("ignore", "allow"):
        raise ValueError("on_duplicate must be 'ignore' or 'allow'")
    require_codable_code(project, code_id)
    start_x, length_x = validate_span(
        project, source_id, int(start_x), int(length_x),
        region_id=region_id, ref_type=ref_type)
    if on_duplicate == "ignore":
        existing = _find_manual_duplicate(
            project, code_id, source_id, start_x, length_x,
            region_id=region_id, ref_type=ref_type, start_y=start_y,
            length_y=length_y, start_z=start_z, created_by=created_by)
        if existing is not None:
            return {"reference": existing, "created": False, "duplicate": True}
    ref = _insert_reference(
        project, code_id, source_id, start_x, length_x, region_id=region_id,
        ref_type=ref_type, start_y=start_y, length_y=length_y, start_z=start_z,
        cluster_id=cluster_id, created_by=created_by,
    )
    if _record_recent:
        _record_created_recent(project, [code_id], created_by)
    return {"reference": ref, "created": True, "duplicate": False}


def assign_many(
    project: Project,
    code_ids: list[str],
    source_id: str,
    start_x: int,
    length_x: int,
    *,
    region_id: str | None = None,
    ref_type: str = "coding",
    created_by: str | None = None,
    on_duplicate: str = "ignore",
) -> dict[str, Any]:
    """Apply several codes to one span as a single atomic, undoable batch.

    Validates every code and the span before writing, deduplicates code ids
    preserving order, and journals one compound command so undo removes all
    newly created references together. Existing manual references are reused
    when ``on_duplicate='ignore'`` (the default).
    """
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if on_duplicate not in ("ignore", "allow"):
        raise ValueError("on_duplicate must be 'ignore' or 'allow'")
    if not isinstance(code_ids, (list, tuple)):
        raise ValueError("code_ids must be a list of code ids")
    if not code_ids:
        raise ValueError("code_ids must contain at least one code id")
    if len(code_ids) > 200:
        raise ValueError("at most 200 codes can be assigned at once")
    resolved: list[str] = []
    seen: set[str] = set()
    for raw_id in code_ids:
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise ValueError("code_ids must contain non-empty strings")
        cid = raw_id.strip()
        if cid not in seen:
            seen.add(cid)
            resolved.append(cid)
    for cid in resolved:
        require_codable_code(project, cid)
    validate_span(project, source_id, int(start_x), int(length_x),
                  region_id=region_id, ref_type=ref_type)
    results: list[dict[str, Any]] = []
    with project.transaction():
        with audit_svc.command_group(
                project, "coding.assign_many", target_id=source_id):
            for cid in resolved:
                result = assign_reference(
                    project, cid, source_id, int(start_x), int(length_x),
                    region_id=region_id, ref_type=ref_type,
                    created_by=created_by, on_duplicate=on_duplicate,
                    _record_recent=False)
                results.append({"code_id": cid, **result})
        created_ids = [item["code_id"] for item in results
                       if item.get("created")]
        if created_ids:
            _record_created_recent(project, created_ids, created_by)
    return {
        "references": results,
        "created_count": sum(1 for item in results if item["created"]),
        "duplicate_count": sum(1 for item in results if item["duplicate"]),
    }


def _sibling_code_match(
    project: Project, parent_id: str | None, name: str,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Find existing code items under the same parent with a casefold name.

    Returns ``(theme_match, category_matches)``.  Only editable theme codes
    are reused; a category with the same name is reported separately so the
    caller can raise a helpful category error.
    """
    import unicodedata
    folded = unicodedata.normalize("NFC", name).casefold()
    rows = [dict(r) for r in project.query(
        "SELECT * FROM items WHERE type = 'code' AND parent_id IS ? "
        "ORDER BY ordinal, name, id", (parent_id,))]
    matches = [r for r in rows
               if unicodedata.normalize("NFC", r["name"] or "").casefold()
               == folded]
    themes = [r for r in matches
              if (r.get("code_role") or "theme") != "category"
              and not r.get("system") and not r.get("readonly")]
    categories = [r for r in matches
                  if (r.get("code_role") or "theme") == "category"]
    return (themes[0] if themes else None), categories


def _similar_codes_elsewhere(
    project: Project, name: str, parent_id: str | None,
) -> list[dict[str, Any]]:
    """Theme codes with the same name under a different parent."""
    import unicodedata
    folded = unicodedata.normalize("NFC", name).casefold()
    out: list[dict[str, Any]] = []
    for row in project.query(
            "SELECT id, name, hierarchical_name, parent_id FROM items "
            "WHERE type = 'code' AND COALESCE(code_role, 'theme') != 'category' "
            "ORDER BY hierarchical_name, id"):
        if (row["parent_id"] or None) == (parent_id or None):
            continue
        if unicodedata.normalize("NFC", row["name"] or "").casefold() == folded:
            out.append({"id": row["id"],
                        "path": row["hierarchical_name"] or row["name"]})
    return out


def create_code_and_assign(
    project: Project,
    name: str,
    source_id: str,
    start_x: int,
    length_x: int,
    *,
    parent_id: str | None = None,
    code_ids: list[str] | None = None,
    created_by: str | None = None,
    expected_privacy_revision: Any = None,
    draft_started_at: Any = None,
    reuse_existing: bool = True,
) -> dict[str, Any]:
    """Create (or reuse) an in-vivo code and code the span atomically.

    If privacy changed or the span/code validation fails, nothing is written
    (no orphan code).  The new code and all references undo as one command.
    With ``reuse_existing`` (default) an existing same-name theme sibling
    under the same parent is reused instead of creating a duplicate
    (GAP-CODE-03); the response reports ``code_created`` accordingly.
    """
    from . import privacy_guard as privacy_guard_svc
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if not isinstance(reuse_existing, bool):
        raise ValueError("reuse_existing must be a boolean")
    if draft_started_at is not None and not isinstance(draft_started_at, str):
        raise ValueError("draft_started_at must be a UTC timestamp string")
    if expected_privacy_revision is not None or draft_started_at is not None:
        privacy_guard_svc.check_privacy(
            project, expected_privacy_revision, draft_started_at,
            subject="in-vivo coding")
    clean_name = items_svc.normalize_name(name, kind="code")
    if parent_id is not None:
        parent = items_svc.require(project, parent_id)
        if parent["type"] not in (ItemType.FOLDER, ItemType.CODE):
            raise ValueError("a code's parent must be a folder or another code")
    if code_ids is None:
        code_ids = []
    if not isinstance(code_ids, (list, tuple)):
        raise ValueError("code_ids must be a list of code ids")
    extra: list[str] = []
    seen: set[str] = set()
    for raw in code_ids:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("code_ids must contain non-empty strings")
        cid = raw.strip()
        if cid not in seen:
            seen.add(cid)
            extra.append(cid)
    for cid in extra:
        require_codable_code(project, cid)
    validate_span(project, source_id, int(start_x), int(length_x))
    warnings: list[dict[str, Any]] = []
    with project.transaction():
        existing: dict[str, Any] | None = None
        if reuse_existing:
            existing, categories = _sibling_code_match(
                project, parent_id, clean_name)
            if existing is None and categories:
                raise ConflictError(
                    "code_is_category: a category named "
                    f"{clean_name!r} already exists here; choose a subcode "
                    "or a different name")
        with audit_svc.command_group(
                project, "coding.in_vivo", target_id=source_id):
            if existing is not None:
                code_created = False
                code_item = existing
            else:
                similar = _similar_codes_elsewhere(
                    project, clean_name, parent_id)
                if similar:
                    warnings.append({
                        "code": "similar_code_elsewhere",
                        "message": (
                            f"A code named {clean_name!r} already exists "
                            "elsewhere in the codebook."),
                        "paths": [s["path"] for s in similar],
                    })
                created = create_code(
                    project, clean_name, parent_id=parent_id,
                    description="", created_by=created_by,
                    props={"in_vivo": True,
                           "in_vivo_source_id": source_id})
                code_created = True
                code_item = created
            all_ids = [code_item["id"], *extra]
            results: list[dict[str, Any]] = []
            for cid in all_ids:
                result = assign_reference(
                    project, cid, source_id, int(start_x), int(length_x),
                    created_by=created_by, on_duplicate="ignore",
                    _record_recent=False)
                results.append({"code_id": cid, **result})
        _record_created_recent(project, list(all_ids), created_by)
    return {
        "code": code_item,
        "code_created": code_created,
        "references": results,
        "created_count": sum(1 for item in results if item["created"]),
        "duplicate_count": sum(1 for item in results if item["duplicate"]),
        "warnings": warnings,
    }


def code_span(
    project: Project,
    code_id: str,
    source_id: str,
    start_x: int,
    length_x: int,
    *,
    region_id: str | None = None,
    ref_type: str = "coding",
    start_y: int | None = None,
    length_y: int | None = None,
    start_z: int | None = None,
    cluster_id: int | None = None,
    created_by: str | None = None,
) -> dict[str, Any]:
    """Apply *code_id* to a span of a source (or one of its regions).

    Legacy lenient service entry point (importers/tests rely on clamping).
    User-facing API/CLI/MCP call :func:`assign_reference` instead.
    """
    return _insert_reference(
        project, code_id, source_id, start_x, length_x, region_id=region_id,
        ref_type=ref_type, start_y=start_y, length_y=length_y, start_z=start_z,
        cluster_id=cluster_id, created_by=created_by,
    )


def _insert_reference(
    project: Project,
    code_id: str,
    source_id: str,
    start_x: int,
    length_x: int,
    *,
    region_id: str | None = None,
    ref_type: str = "coding",
    start_y: int | None = None,
    length_y: int | None = None,
    start_z: int | None = None,
    cluster_id: int | None = None,
    created_by: str | None = None,
) -> dict[str, Any]:
    """Manual reference insertion (never carries AI provenance)."""
    require_codable_code(project, code_id)
    src = sources_svc.get(project, source_id)
    if src is None:
        raise KeyError(f"source not found: {source_id}")
    if region_id is not None:
        region = sources_svc.get_region(project, region_id)
        if region is None or region["source_id"] != source_id:
            raise ValueError("region does not belong to this source")
        limit = len(region["text"] or "")
    else:
        limit = len(src["plain_text"] or "")
    if limit and (ref_type or "coding") == "coding":
        # Legacy lenient behaviour for text references only.  Coordinate
        # references (image/stream/rows/entire) keep their coordinates intact
        # so idempotency checks and media rectangles are not silently altered.
        start_x, length_x = clamp_span(limit, start_x, length_x)
    ref_id = new_id()
    now = utcnow()
    project.execute(
        """INSERT INTO coding_references
           (id, code_id, source_id, region_id, ref_type, start_x, length_x,
            start_y, length_y, start_z, cluster_id, ai_suggestion_id,
            created_at, modified_at, created_by, modified_by)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,?,?)""",
        (
            ref_id, code_id, source_id, region_id, ref_type, start_x, length_x,
            start_y, length_y, start_z, cluster_id, now, now,
            created_by, created_by,
        ),
    )
    project.execute(
        "UPDATE items SET modified_at = ? WHERE id IN (?, ?)",
        (now, code_id, source_id),
    )
    project.touch()
    row = dict(project.query_one(
        "SELECT * FROM coding_references WHERE id = ?", (ref_id,)))
    audit_svc.record_command(
        project, "reference.create", event_type="reference.created",
        item_id=source_id, user_id=created_by,
        detail={"reference_id": ref_id, "code_id": code_id,
                "source_id": source_id, "region_id": region_id,
                "start_x": start_x, "length_x": length_x},
        forward={"op": "insert_rows", "table": "coding_references", "rows": [row]},
        inverse={"op": "delete_rows", "table": "coding_references",
                 "where": {"id": ref_id}},
    )
    project.commit()
    return get_reference(project, ref_id)  # type: ignore[return-value]


def _insert_ai_reference(project: Project, suggestion_id: str, *,
                         created_by: str | None = None,
                         note: str = "",
                         decided_at: str | None = None,
                         confirm_token: object | None = None) -> dict[str, Any]:
    """Create the reference + confirmed suggestion state in one transaction.

    Valid only inside an already-open transaction (owned by
    :func:`qualix.services.ai.confirm_suggestion`): it never commits, and both
    sides of the bidirectional link plus decision fields are written together.
    """
    import hashlib

    if (getattr(project, "_tx_depth", 0) <= 0
            or not project.conn.in_transaction
            or confirm_token is None
            or getattr(project, "_ai_confirm_token", None)
                != (suggestion_id, confirm_token)):
        raise RuntimeError(
            "AI reference insertion requires an active confirmation transaction")
    sug = project.query_one(
        "SELECT * FROM ai_suggestions WHERE id = ?", (suggestion_id,))
    if sug is None:
        raise KeyError(f"AI suggestion not found: {suggestion_id}")
    if project.query_one(
            "SELECT 1 FROM coding_references WHERE ai_suggestion_id = ?",
            (suggestion_id,)) is not None:
        raise ConflictError("AI suggestion already has a coding reference")
    if sug["status"] != "suggested" or not sug["grounded"]:
        raise ConflictError(
            "AI reference requires a fresh, grounded, suggested AI suggestion")
    if not sug["code_id"]:
        raise ValueError("suggestion has no code; create a code first")
    try:
        start_x = int(sug["start_x"])
        length_x = int(sug["length_x"])
    except (TypeError, ValueError) as exc:
        raise ValueError("suggestion has invalid span coordinates") from exc
    code_id = sug["code_id"]
    source_id = sug["source_id"]
    require_codable_code(project, code_id)
    src = sources_svc.get(project, source_id)
    if src is None:
        raise KeyError(f"source not found: {source_id}")
    text = src["plain_text"] or ""
    quote = sug["quote"] or ""
    if (not quote or start_x < 0 or length_x <= 0
            or start_x + length_x > len(text)
            or text[start_x:start_x + length_x] != quote):
        raise ValueError("AI quote does not match the suggestion span")
    current_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if current_hash != sug["source_hash"]:
        raise ConflictError(
            "AI suggestion is stale: source text changed since generation")
    ref_id = new_id()
    now = decided_at or utcnow()
    project.execute(
        """INSERT INTO coding_references
           (id, code_id, source_id, region_id, ref_type, start_x, length_x,
            start_y, length_y, start_z, cluster_id, ai_suggestion_id,
            created_at, modified_at, created_by, modified_by)
           VALUES (?,?,?,NULL,'coding',?,?,NULL,NULL,NULL,NULL,?,?,?,?,?)""",
        (
            ref_id, code_id, source_id, start_x, length_x, suggestion_id,
            now, now, created_by, created_by,
        ),
    )
    project.execute(
        "UPDATE items SET modified_at = ? WHERE id IN (?, ?)",
        (now, code_id, source_id),
    )
    cur = project.execute(
        """UPDATE ai_suggestions
           SET status = 'confirmed', coding_reference_id = ?, updated_at = ?,
               decided_by = ?, decided_at = ?, decision_note = ?
           WHERE id = ?""",
        (ref_id, now, created_by, now, note, suggestion_id),
    )
    if cur.rowcount != 1:
        raise ConflictError(
            "AI suggestion state transition did not apply; confirmation rolled back")
    project.touch()
    return get_reference(project, ref_id)  # type: ignore[return-value]


def get_reference(project: Project, ref_id: str) -> dict[str, Any] | None:
    row = project.query_one(
        """SELECT r.*, c.name AS code_name, c.hierarchical_name AS code_path,
                  s.name AS source_name, s.hierarchical_name AS source_path
           FROM coding_references r
           JOIN items c ON c.id = r.code_id
           JOIN items s ON s.id = r.source_id
           WHERE r.id = ?""",
        (ref_id,),
    )
    return _row(row)


def delete_reference(project: Project, ref_id: str) -> bool:
    ref = get_reference(project, ref_id)
    if ref is None:
        return False
    if ref.get("ai_suggestion_id"):
        raise ConflictError(
            "AI-linked coding references cannot be deleted directly; "
            "dispute then reject the AI suggestion instead")
    raw = dict(project.query_one(
        "SELECT * FROM coding_references WHERE id = ?", (ref_id,)))
    # Reference-only summary links cannot survive ON DELETE SET NULL; remove
    # them explicitly so uncoding never fails the link CHECK constraint.
    links = [dict(r) for r in project.query(
        "SELECT * FROM framework_summary_links WHERE coding_reference_id = ? "
        "AND (source_id IS NULL OR length_x <= 0) ORDER BY id", (ref_id,))]
    forward_ops: list[dict[str, Any]] = []
    inverse_ops: list[dict[str, Any]] = []
    if links:
        ids = [row["id"] for row in links]
        project.execute(
            f"DELETE FROM framework_summary_links WHERE id IN "
            f"({','.join('?' for _ in ids)})", ids)
        forward_ops.append({"op": "delete_rows",
                            "table": "framework_summary_links",
                            "where": {"id": ids}})
    project.execute("DELETE FROM coding_references WHERE id = ?", (ref_id,))
    project.touch()
    forward_ops.append({"op": "delete_rows", "table": "coding_references",
                        "where": {"id": ref_id}})
    inverse_ops.append({"op": "insert_rows", "table": "coding_references",
                        "rows": [raw]})
    if links:
        inverse_ops.append({"op": "insert_rows",
                            "table": "framework_summary_links",
                            "rows": links})
    audit_svc.record_command(
        project, "reference.delete", event_type="reference.deleted",
        item_id=ref["source_id"],
        detail={"reference_id": ref_id, "code_id": ref["code_id"],
                "source_id": ref["source_id"]},
        forward={"ops": forward_ops}, inverse={"ops": inverse_ops},
    )
    project.commit()
    return True


def update_reference(
    project: Project, ref_id: str, *, start_x: int, length_x: int
) -> dict[str, Any]:
    ref = get_reference(project, ref_id)
    if ref is None:
        raise KeyError(f"reference not found: {ref_id}")
    if ref.get("ai_suggestion_id"):
        raise ConflictError(
            "AI-linked coding reference evidence cannot be edited directly; "
            "dispute then reject the AI suggestion or create a manual reference")
    start_x, length_x = validate_span(
        project, ref["source_id"], start_x, length_x,
        region_id=ref.get("region_id"),
        ref_type=ref.get("ref_type") or "coding")
    before = [dict(project.query_one(
        "SELECT * FROM coding_references WHERE id = ?", (ref_id,)))]
    now = utcnow()
    project.execute(
        "UPDATE coding_references SET start_x = ?, length_x = ?, "
        "anchor_state = 'ok', anchor_note = '', modified_at = ? WHERE id = ?",
        (start_x, length_x, now, ref_id),
    )
    project.touch()
    after = [dict(project.query_one(
        "SELECT * FROM coding_references WHERE id = ?", (ref_id,)))]
    audit_svc.record_command(
        project, "reference.update", event_type="reference.updated",
        item_id=ref["source_id"],
        detail={"reference_id": ref_id, "start_x": start_x,
                "length_x": length_x},
        forward={"op": "restore_rows", "table": "coding_references",
                 "rows": after},
        inverse={"op": "restore_rows", "table": "coding_references",
                 "rows": before},
    )
    project.commit()
    return get_reference(project, ref_id)  # type: ignore[return-value]


def recode_reference(
    project: Project, ref_id: str, code_id: str, *,
    created_by: str | None = None,
) -> dict[str, Any]:
    """Move a manual reference to another codable code (single journaled op)."""
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if not isinstance(code_id, str) or not code_id.strip():
        raise ValueError("code_id must be a non-empty string")
    target_id = code_id.strip()
    ref = get_reference(project, ref_id)
    if ref is None:
        raise KeyError(f"reference not found: {ref_id}")
    if ref.get("ai_suggestion_id"):
        raise ConflictError(
            "AI-linked coding references cannot be recoded directly; "
            "dispute then reject the AI suggestion or create a manual reference")
    require_codable_code(project, target_id)
    if ref["code_id"] == target_id:
        return ref
    before = [dict(project.query_one(
        "SELECT * FROM coding_references WHERE id = ?", (ref_id,)))]
    now = utcnow()
    project.execute(
        "UPDATE coding_references SET code_id = ?, modified_at = ?, "
        "modified_by = COALESCE(?, modified_by) WHERE id = ?",
        (target_id, now, created_by, ref_id),
    )
    project.execute(
        "UPDATE items SET modified_at = ? WHERE id IN (?, ?)",
        (now, ref["code_id"], target_id),
    )
    project.touch()
    after = [dict(project.query_one(
        "SELECT * FROM coding_references WHERE id = ?", (ref_id,)))]
    audit_svc.record_command(
        project, "reference.recode", event_type="reference.recoded",
        item_id=ref["source_id"], user_id=created_by,
        detail={"reference_id": ref_id, "from_code_id": ref["code_id"],
                "to_code_id": target_id, "source_id": ref["source_id"]},
        forward={"op": "restore_rows", "table": "coding_references",
                 "rows": after},
        inverse={"op": "restore_rows", "table": "coding_references",
                 "rows": before},
    )
    project.commit()
    return get_reference(project, ref_id)  # type: ignore[return-value]


def register(project: Project, ref_id: str, *, commit: bool = True) -> dict[str, Any]:
    return get_reference(project, ref_id)  # type: ignore[return-value]


def references_for_source(project: Project, source_id: str) -> list[dict[str, Any]]:
    rows = project.query(
        """SELECT r.*, c.name AS code_name, c.hierarchical_name AS code_path
           FROM coding_references r JOIN items c ON c.id = r.code_id
           WHERE r.source_id = ? ORDER BY r.start_x, c.hierarchical_name""",
        (source_id,),
    )
    return [dict(r) for r in rows]


def references_for_code(project: Project, code_id: str) -> list[dict[str, Any]]:
    rows = project.query(
        """SELECT r.*, s.name AS source_name, s.hierarchical_name AS source_path
           FROM coding_references r JOIN items s ON s.id = r.source_id
           WHERE r.code_id = ? ORDER BY s.hierarchical_name, r.start_x""",
        (code_id,),
    )
    return [dict(r) for r in rows]


def coded_text(project: Project, ref: dict[str, Any]) -> str:
    """The text a coding reference covers."""
    if ref.get("region_id"):
        region = sources_svc.get_region(project, ref["region_id"])
        if region is None:
            return ""
        text = region["text"] or ""
    else:
        text = sources_svc.get_text(project, ref["source_id"])
    start = int(ref["start_x"])
    return text[start:start + int(ref["length_x"])]


def _is_plain_text_ref(r: Any) -> bool:
    return (
        (r["ref_type"] or "coding") == "coding"
        and r.get("region_id") is None
        and int(r.get("start_y") or 0) == 0
        and int(r.get("length_y") or 0) == 0
        and int(r.get("start_z") or 0) == 0
    )


def _zero_block() -> dict[str, Any]:
    return {
        "references": 0, "sources": 0, "coded_chars": 0,
        "chars_total": 0, "coverage": 0.0,
    }


def _stat_block(project: Project, refs: list[dict[str, Any]],
                text_lens: dict[str, int], *,
                legacy_chars: bool = False) -> dict[str, Any]:
    """Count references/sources/chars for a set of coding reference rows.

    ``legacy_chars`` reproduces the historical *code_summary* definition
    (sum of reference lengths, unmerged); otherwise ``coded_chars`` is the
    merged span measure used for coverage and roll-ups.
    """
    sources: set[str] = set()
    by_source: dict[str, list[tuple[int, int]]] = {}
    char_sum = 0
    for r in refs:
        sources.add(r["source_id"])
        if _is_plain_text_ref(r):
            by_source.setdefault(r["source_id"], []).append(
                (int(r["start_x"] or 0), int(r["length_x"] or 0)))
    covered = total = 0
    for sid, spans in by_source.items():
        tl = text_lens.get(sid)
        if tl is None:
            tl = len(sources_svc.get_text(project, sid))
            text_lens[sid] = tl
        clean = [(s, ln) for s, ln in spans
                 if 0 <= s < tl and ln > 0 and s + ln <= tl]
        if legacy_chars:
            char_sum += sum(ln for _, ln in clean)
        merged = merge_spans([(s, s + ln) for s, ln in clean])
        covered += sum(e - s for s, e in merged)
        if merged:
            total += tl
    return {
        "references": len(refs),
        "sources": len(sources),
        "coded_chars": char_sum if legacy_chars else covered,
        "chars_total": total,
        "coverage": (covered / total) if total else 0.0,
    }


def codebook_stats(project: Project,
                   refs: list[dict[str, Any]] | None = None
                   ) -> dict[str, dict[str, Any]]:
    """Own and subtree roll-up counts for every code and folder node.

    Codes roll up their own references plus every descendant code (through
    intervening folders); folder nodes have zero own counts and roll up all
    contained codes.  ``refs`` may be pre-filtered by the caller (for example
    by coder); when omitted, every coding reference is included.
    """
    rows = [dict(r) for r in project.query(
        "SELECT id, parent_id, type, code_role FROM items")]
    node_ids = {r["id"] for r in rows if r["type"] in ("code", "folder")}
    code_ids = {r["id"] for r in rows if r["type"] == "code"}
    roles = {r["id"]: (r["code_role"] or "theme") for r in rows}
    parent = {r["id"]: r["parent_id"] for r in rows}
    children: dict[str, list[str]] = {}
    for r in rows:
        pid = r["parent_id"]
        if pid in node_ids and r["id"] in node_ids:
            children.setdefault(pid, []).append(r["id"])

    order: list[str] = []
    stack = [nid for nid in node_ids if parent.get(nid) not in node_ids]
    seen: set[str] = set()
    while stack:
        nid = stack.pop()
        if nid in seen:
            continue
        seen.add(nid)
        order.append(nid)
        stack.extend(children.get(nid, []))
    order.extend(nid for nid in node_ids if nid not in seen)

    if refs is None:
        refs = [dict(r) for r in project.query(
            "SELECT code_id, source_id, region_id, ref_type, start_x, "
            "length_x, start_y, length_y, start_z FROM coding_references")]
    own_refs: dict[str, list[dict[str, Any]]] = {}
    for r in refs:
        cid = r["code_id"]
        if cid in code_ids:
            own_refs.setdefault(cid, []).append(r)

    text_lens: dict[str, int] = {}
    roll_refs: dict[str, list[dict[str, Any]]] = {}
    sub_codes: dict[str, set[str]] = {}
    out: dict[str, dict[str, Any]] = {}
    for nid in reversed(order):
        is_code = nid in code_ids
        own = own_refs.get(nid, []) if is_code else []
        all_refs = list(own)
        codes = {nid} if is_code else set()
        for ch in children.get(nid, []):
            all_refs.extend(roll_refs.get(ch, []))
            codes |= sub_codes.get(ch, set())
        roll_refs[nid] = all_refs
        sub_codes[nid] = codes
        if is_code and roles.get(nid) != "category":
            own_block = _stat_block(project, own, text_lens, legacy_chars=True)
        else:
            own_block = _zero_block()
        roll_block = _stat_block(project, all_refs, text_lens,
                                 legacy_chars=False)
        roll_block["descendant_codes"] = len(codes) - (1 if is_code else 0)
        roll_block["categories_included"] = sum(
            1 for cid in codes if roles.get(cid) == "category")
        out[nid] = {"type": "code" if is_code else "folder",
                    "own": own_block, "rollup": roll_block}
    return out


def code_summary(project: Project) -> list[dict[str, Any]]:
    """Per-code counts: references, distinct sources, coded characters.

    Legacy keys keep their original own-reference meaning; roll-up keys add
    subtree totals for the codebook workspace.
    """
    codes = [dict(r) for r in project.query(
        "SELECT id, name, hierarchical_name FROM items "
        "WHERE type = 'code' ORDER BY hierarchical_name")]
    items_by_id = {r["id"]: dict(r) for r in project.query(
        "SELECT id, description, nickname, code_role, aggregate, color_argb "
        "FROM items WHERE type = 'code'")}
    stats = codebook_stats(project)
    out: list[dict[str, Any]] = []
    for c in codes:
        st = stats.get(c["id"])
        own = st["own"] if st else _zero_block()
        roll = st["rollup"] if st else {
            **_zero_block(), "descendant_codes": 0,
            "categories_included": 0}
        meta = items_by_id.get(c["id"], {})
        out.append({
            "code_id": c["id"], "name": c["name"],
            "hierarchical_name": c["hierarchical_name"],
            "reference_count": own["references"],
            "source_count": own["sources"],
            "coded_chars": own["coded_chars"],
            "description": meta.get("description") or "",
            "nickname": meta.get("nickname") or "",
            "code_role": meta.get("code_role") or "theme",
            "aggregate": bool(meta.get("aggregate")),
            "color_argb": meta.get("color_argb"),
            "descendant_code_count": roll["descendant_codes"],
            "rollup_reference_count": roll["references"],
            "rollup_source_count": roll["sources"],
            "rollup_coded_chars": roll["coded_chars"],
            "rollup_coverage": roll["coverage"],
        })
    return out

def _cell_region_span(project: Project, ref: dict[str, Any]) -> tuple[str, int, int] | None:
    """Project a region-bound ``cell`` reference onto its readable source text.

    Returns ``(source_id, doc_start, doc_end)`` or None when the reference is
    not a character cell span or does not fit inside its region's source.
    """
    if (ref.get("ref_type") or "coding") != "coding" or not ref.get("region_id"):
        return None
    region = sources_svc.get_region(project, ref["region_id"])
    if region is None or (region.get("kind") or "") != "cell":
        return None
    text = sources_svc.get_text(project, region["source_id"])
    start = int(region.get("start_x") or 0) + int(ref.get("start_x") or 0)
    end = start + int(ref.get("length_x") or 0)
    if int(ref.get("length_x") or 0) <= 0 or end > len(text):
        return None
    return region["source_id"], start, end


def coverage_for_source_refs(project: Project, source_id: str,
                             refs: list[dict[str, Any]]) -> dict[str, Any]:
    """Character coverage for a source restricted to supplied reference rows."""
    text = sources_svc.get_text(project, source_id)
    text_len = len(text)
    valid = []
    for r in refs:
        if r.get("source_id", source_id) == source_id \
                and not r.get("region_id") \
                and (r.get("ref_type") or "coding") == "coding" \
                and int(r.get("start_y") or 0) == 0 \
                and int(r.get("length_y") or 0) == 0 \
                and int(r.get("start_z") or 0) == 0:
            start = int(r.get("start_x") or 0)
            length = int(r.get("length_x") or 0)
            if 0 <= start < text_len and length > 0 and start + length <= text_len:
                valid.append((start, start + length))
            continue
        projected = _cell_region_span(project, r)
        if projected and projected[0] == source_id:
            valid.append((projected[1], projected[2]))
    merged = merge_spans(valid)
    covered = sum(e - s for s, e in merged)
    return {
        "source_id": source_id,
        "chars_total": text_len,
        "chars_coded": covered,
        "coverage": (covered / text_len) if text_len else 0.0,
        "reference_count": len(valid),
    }


def coverage_for_source(project: Project, source_id: str) -> dict[str, Any]:
    """How much of a source is coded (merged spans, as a fraction of characters)."""
    text = sources_svc.get_text(project, source_id)
    rows = project.query(
        "SELECT start_x, length_x, region_id, ref_type FROM coding_references "
        "WHERE source_id = ? AND ref_type = 'coding' "
        "AND region_id IS NULL "
        "AND COALESCE(start_y, 0) = 0 AND COALESCE(length_y, 0) = 0 "
        "AND COALESCE(start_z, 0) = 0",
        (source_id,),
    )
    total = len(text)
    spans = [(r["start_x"], r["start_x"] + r["length_x"]) for r in rows
             if 0 <= r["start_x"] < total and r["length_x"] > 0
             and r["start_x"] + r["length_x"] <= total]
    cell_refs = project.query(
        "SELECT r.start_x, r.length_x, reg.start_x AS region_start "
        "FROM coding_references r JOIN regions reg ON reg.id = r.region_id "
        "WHERE r.source_id = ? AND r.ref_type = 'coding' "
        "AND reg.kind = 'cell'",
        (source_id,),
    )
    for r in cell_refs:
        start = int(r["region_start"] or 0) + int(r["start_x"] or 0)
        end = start + int(r["length_x"] or 0)
        if 0 <= start < total and end <= total and end > start:
            spans.append((start, end))
    merged = merge_spans(spans)
    covered = sum(e - s for s, e in merged)
    return {
        "source_id": source_id,
        "chars_total": total,
        "chars_coded": covered,
        "coverage": (covered / total) if total else 0.0,
        "reference_count": len(spans),
    }


def coverage_for_code_refs(project: Project, code_id: str,
                           refs: list[dict[str, Any]], *,
                           include_children: bool = False) -> dict[str, Any]:
    """Character coverage for a code restricted to supplied reference rows."""
    allowed = {code_id}
    if include_children:
        allowed = {i for i in items_svc.subtree_ids(project, code_id)
                   if (items_svc.get(project, i) or {}).get("type")
                   == ItemType.CODE}
    rows = [
        r for r in refs
        if r.get("code_id", code_id) in allowed
        and (r.get("ref_type") or "coding") == "coding"
        and (r.get("region_id") is not None
             or (int(r.get("start_y") or 0) == 0
                 and int(r.get("length_y") or 0) == 0
                 and int(r.get("start_z") or 0) == 0))
    ]
    by_source: dict[str, list[tuple[int, int]]] = {}
    for r in rows:
        if r.get("region_id"):
            projected = _cell_region_span(project, r)
            if projected is None:
                continue
            by_source.setdefault(projected[0], []).append(
                (projected[1], projected[2]))
            continue
        by_source.setdefault(r["source_id"], []).append(
            (int(r["start_x"]), int(r["length_x"])))
    covered = total = 0
    per_source: dict[str, float] = {}
    valid_count = 0
    for sid, spans in by_source.items():
        text = sources_svc.get_text(project, sid)
        text_len = len(text)
        clean = [(s, s + ln) for s, ln in spans
                 if 0 <= s < text_len and ln > 0 and s + ln <= text_len]
        valid_count += len(clean)
        merged = merge_spans(clean)
        if not merged:
            continue
        c = sum(e - s for s, e in merged)
        covered += c
        total += text_len
        per_source[sid] = (c / text_len) if text_len else 0.0
    return {
        "code_id": code_id,
        "source_count": len(per_source),
        "reference_count": valid_count,
        "chars_coded": covered,
        "chars_total": total,
        "coverage": (covered / total) if total else 0.0,
        "per_source": per_source,
    }


def coverage_for_code(project: Project, code_id: str, *,
                      include_children: bool = False) -> dict[str, Any]:
    """Coverage of all sources by one code, and how much of the code's own text.

    Character coverage only counts plain text coding references; stream/image
    or other non-character spans are excluded so coverage cannot exceed 100%.
    With ``include_children`` the union of the code and its subtree is measured.
    """
    ids = [code_id]
    if include_children:
        ids = [i for i in items_svc.subtree_ids(project, code_id)
               if (items_svc.get(project, i) or {}).get("type") == ItemType.CODE]
    ph = ",".join("?" for _ in ids)
    rows = project.query(
        "SELECT r.source_id, r.start_x, r.length_x, reg.start_x AS region_start, "
        "reg.kind AS region_kind FROM coding_references r "
        "LEFT JOIN regions reg ON reg.id = r.region_id "
        f"WHERE r.code_id IN ({ph}) AND r.ref_type = 'coding' "
        "AND (r.region_id IS NOT NULL OR (COALESCE(r.start_y, 0) = 0 "
        "AND COALESCE(r.length_y, 0) = 0 AND COALESCE(r.start_z, 0) = 0)) "
        "AND (r.region_id IS NULL OR reg.kind = 'cell')",
        ids,
    )
    by_source: dict[str, list[tuple[int, int]]] = {}
    for r in rows:
        if r["region_start"] is not None:
            start = int(r["region_start"] or 0) + int(r["start_x"] or 0)
            by_source.setdefault(r["source_id"], []).append(
                (start, start + int(r["length_x"] or 0)))
            continue
        by_source.setdefault(r["source_id"], []).append(
            (r["start_x"], r["start_x"] + r["length_x"])
        )
    covered = total = 0
    per_source: dict[str, float] = {}
    valid_count = 0
    for sid, spans in by_source.items():
        text = sources_svc.get_text(project, sid)
        text_len = len(text)
        clean = [(s, e) for s, e in spans
                 if 0 <= s < text_len and e > s and e <= text_len]
        valid_count += len(clean)
        merged = merge_spans(clean)
        if not merged:
            continue
        c = sum(e - s for s, e in merged)
        covered += c
        total += text_len
        per_source[sid] = (c / text_len) if text_len else 0.0
    return {
        "code_id": code_id,
        "source_count": len(per_source),
        "reference_count": valid_count,
        "chars_coded": covered,
        "chars_total": total,
        "coverage": (covered / total) if total else 0.0,
        "per_source": per_source,
    }


# -- per-user code preferences (v5) ---------------------------------------

def _prefs_user_id(project: Project, user_id: str | None) -> str | None:
    from . import users as users_svc
    if user_id is not None:
        return users_svc.resolve_user_ref(project, user_id)["id"]
    active = users_svc.active_user(project)
    return active["id"] if active is not None else None


def record_recent(project: Project, code_ids: list[str], *,
                  user_id: str | None = None, now: str | None = None,
                  commit: bool = True) -> None:
    """Record recently used theme codes (no audit; bounded to 20 per user)."""
    if project.readonly:
        return
    uid = _prefs_user_id(project, user_id)
    if uid is None:
        return
    stamp = now or utcnow()
    ids = list(dict.fromkeys(
        cid for cid in code_ids if isinstance(cid, str) and cid.strip()))
    valid: list[str] = []
    for cid in ids:
        row = project.query_one(
            "SELECT type, code_role FROM items WHERE id = ?", (cid,))
        if row is not None and row["type"] == ItemType.CODE \
                and row["code_role"] != "category":
            valid.append(cid)
    if not valid:
        return
    with project.transaction():
        for cid in valid:
            # Delete + reinsert so rowid records true use order even when
            # several actions share the same second-precision timestamp
            # (ordering ties would otherwise fall back to random UUIDs).
            prev = project.query_one(
                "SELECT use_count FROM code_recent "
                "WHERE user_id = ? AND code_id = ?", (uid, cid))
            count = (int(prev["use_count"]) + 1) if prev is not None else 1
            project.execute(
                "DELETE FROM code_recent WHERE user_id = ? AND code_id = ?",
                (uid, cid))
            project.execute(
                "INSERT INTO code_recent(user_id, code_id, last_used_at, use_count) "
                "VALUES (?,?,?,?)", (uid, cid, stamp, count))
        project.execute(
            "DELETE FROM code_recent WHERE user_id = ? AND code_id NOT IN "
            "(SELECT code_id FROM code_recent WHERE user_id = ? "
            "ORDER BY last_used_at DESC, rowid DESC LIMIT 20)", (uid, uid))
        if commit:
            project.commit()


def _pref_code_payload(row: Any) -> dict[str, Any]:
    return {
        "code_id": row["code_id"], "name": row["name"],
        "path": row["hierarchical_name"], "nickname": row["nickname"] or "",
        "color_argb": row["color_argb"], "role": row["code_role"] or "theme",
        "hierarchical_name": row["hierarchical_name"],
    }


def get_prefs(project: Project, *, user_id: str | None = None,
              recent_limit: int = 20) -> dict[str, Any]:
    """Return recent/favourite/shortcut code preferences for a profile."""
    if isinstance(recent_limit, bool) or not isinstance(recent_limit, int) \
            or recent_limit < 1 or recent_limit > 100:
        raise ValueError("recent_limit must be an integer 1..100")
    uid = _prefs_user_id(project, user_id)
    recent: list[dict[str, Any]] = []
    favorites: list[dict[str, Any]] = []
    shortcuts: dict[str, Any] = {str(i): None for i in range(1, 10)}
    if uid is not None:
        for row in project.query(
                """SELECT r.code_id, r.last_used_at, r.use_count,
                          i.name, i.hierarchical_name, i.nickname,
                          i.color_argb, i.code_role
                   FROM code_recent r JOIN items i ON i.id = r.code_id
                   WHERE r.user_id = ? AND i.type = 'code'
                     AND COALESCE(i.code_role, 'theme') != 'category'
                   ORDER BY r.last_used_at DESC, r.rowid DESC LIMIT ?""",
                (uid, recent_limit)):
            entry = _pref_code_payload(row)
            entry["last_used_at"] = row["last_used_at"]
            entry["use_count"] = int(row["use_count"] or 0)
            recent.append(entry)
        for row in project.query(
                """SELECT f.code_id, i.name, i.hierarchical_name, i.nickname,
                          i.color_argb, i.code_role
                   FROM code_favorites f JOIN items i ON i.id = f.code_id
                   WHERE f.user_id = ? AND i.type = 'code'
                     AND COALESCE(i.code_role, 'theme') != 'category'
                   ORDER BY f.ordinal, f.added_at, f.code_id""", (uid,)):
            favorites.append(_pref_code_payload(row))
        for row in project.query(
                """SELECT s.slot, s.code_id, i.name, i.hierarchical_name,
                          i.nickname, i.color_argb, i.code_role
                   FROM code_shortcuts s JOIN items i ON i.id = s.code_id
                   WHERE s.user_id = ? AND i.type = 'code'
                     AND COALESCE(i.code_role, 'theme') != 'category'
                   ORDER BY s.slot""", (uid,)):
            shortcuts[str(row["slot"])] = _pref_code_payload(row)
    return {
        "user_id": uid,
        "recent": recent,
        "favorites": favorites,
        "shortcuts": shortcuts,
        "last_code_id": recent[0]["code_id"] if recent else None,
        "recent_limit": recent_limit,
    }


def toggle_favorite(project: Project, code_id: str, *,
                    favorite: bool | None = None,
                    user_id: str | None = None,
                    ordinal: int | None = None) -> dict[str, Any]:
    """Add/remove a favourite code with journal snapshots."""
    if project.readonly:
        raise PermissionError("project is opened read-only")
    uid = _prefs_user_id(project, user_id)
    if uid is None:
        raise ValueError("no active user for coding preferences")
    require_codable_code(project, code_id)
    existing = project.query_one(
        "SELECT * FROM code_favorites WHERE user_id = ? AND code_id = ?",
        (uid, code_id))
    want = (existing is None) if favorite is None else bool(favorite)
    if not want:
        if existing is None:
            return {"favorite": False}
        with project.transaction():
            project.execute(
                "DELETE FROM code_favorites WHERE user_id = ? AND code_id = ?",
                (uid, code_id))
            project.touch()
            audit_svc.record_event(
                project, "code.favorite_removed", item_id=code_id,
                detail={"code_id": code_id, "user_id": uid})
        return {"favorite": False}
    if existing is not None:
        return {"favorite": True}
    if ordinal is None:
        ordinal = int(project.scalar(
            "SELECT COALESCE(MAX(ordinal), -1) + 1 FROM code_favorites "
            "WHERE user_id = ?", (uid,)) or 0)
    now = utcnow()
    row = {"user_id": uid, "code_id": code_id, "ordinal": ordinal,
           "added_at": now}
    with project.transaction():
        project.execute(
            "INSERT INTO code_favorites(user_id, code_id, ordinal, added_at) "
            "VALUES (?,?,?,?)", (uid, code_id, ordinal, now))
        project.touch()
        audit_svc.record_event(
            project, "code.favorite_added", item_id=code_id,
            detail={"code_id": code_id, "user_id": uid})
    return {"favorite": True}


def set_code_shortcut(project: Project, slot: int, code_id: str | None, *,
                      user_id: str | None = None) -> dict[str, Any]:
    """Assign (or clear) a 1..9 shortcut for a codable code (not journaled)."""
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if isinstance(slot, bool) or not isinstance(slot, int) or not 1 <= slot <= 9:
        raise ValueError("slot must be an integer 1..9")
    uid = _prefs_user_id(project, user_id)
    if uid is None:
        raise ValueError("no active user for coding preferences")
    now = utcnow()
    if code_id is not None:
        require_codable_code(project, code_id)
    with project.transaction():
        project.execute(
            "DELETE FROM code_shortcuts WHERE user_id = ? AND slot = ?",
            (uid, slot))
        if code_id is not None:
            project.execute(
                "DELETE FROM code_shortcuts WHERE user_id = ? AND code_id = ?",
                (uid, code_id))
            project.execute(
                "INSERT INTO code_shortcuts(user_id, slot, code_id, updated_at) "
                "VALUES (?,?,?,?)", (uid, slot, code_id, now))
        project.touch()
        audit_svc.record_event(
            project, "code.shortcut_set", item_id=code_id or "",
            detail={"slot": slot, "code_id": code_id, "user_id": uid})
    return {"slot": slot, "code_id": code_id}
