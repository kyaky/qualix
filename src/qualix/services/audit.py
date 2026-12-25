"""Append-only event log, hash chain, command journal and undo/redo.

The event log is the audit source of truth: one row per mutation, strictly
sequential, hash-chained to the previous row.  Database triggers refuse
UPDATE/DELETE on it.  A separate mutable ``command_journal`` holds the
forward/inverse data needed for undo/redo; undo/redo never rewrites history -
they only append new ``undo`` / ``redo`` events.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterator

from ..db import Project, new_id, utcnow

GENESIS_HASH = "0" * 64

_ALLOWED_TABLES = {
    "project", "users", "items", "sources", "source_fts", "regions", "coding_references",
    "annotations", "links", "attributes", "classifications_members",
    "attribute_values", "sets", "set_members", "queries", "query_results",
    "matrices", "framework_matrices", "framework_cells", "models", "reports",
    "ai_suggestions", "ai_runs", "ai_grounding_checks", "source_consents",
    "consent_source_history",
    "case_source_links", "attribute_options", "consent_cases",
    "user_groups", "user_group_members", "merge_runs",
    "code_recent", "code_favorites", "code_shortcuts",
    "framework_summaries", "framework_summary_links",
    "datasets", "dataset_columns", "dataset_rows",
    "dataset_inferred_options", "dataset_row_attributes",
    "dataset_value_tracking", "dataset_row_payloads",
}

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


# -- canonical hashing -----------------------------------------------------

def canonical_detail(detail: Any) -> str:
    """Canonical JSON text for an event detail payload."""
    if isinstance(detail, str):
        try:
            obj = json.loads(detail)
        except (TypeError, ValueError):
            return detail
    else:
        obj = detail if detail is not None else {}
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def event_payload(seq: int, occurred_at: str, user_id: str | None,
                  event_type: str, item_id: str | None, detail: Any) -> str:
    return json.dumps(
        [seq, occurred_at, user_id, event_type, item_id, canonical_detail(detail)],
        separators=(",", ":"), ensure_ascii=False,
    )


def chain_hash(prev_hash: str, seq: int, occurred_at: str,
               user_id: str | None, event_type: str,
               item_id: str | None, detail: Any) -> str:
    payload = event_payload(seq, occurred_at, user_id, event_type, item_id, detail)
    return hashlib.sha256((prev_hash + "\n" + payload).encode("utf-8")).hexdigest()


# -- JSON helpers for row snapshots ---------------------------------------

def jsonable(value: Any) -> Any:
    """Convert SQLite row values into JSON-safe values (bytes -> base64 marker).

    Containers whose children are already JSON-safe are returned unchanged to
    avoid copying large journal snapshots during import.
    """
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"__bytes_b64__": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, dict):
        changed = False
        out: dict[Any, Any] = {}
        for k, v in value.items():
            nv = jsonable(v)
            if nv is not v:
                changed = True
            out[k] = nv
        return out if changed else value
    if isinstance(value, list):
        changed = False
        out_list: list[Any] = []
        for v in value:
            nv = jsonable(v)
            if nv is not v:
                changed = True
            out_list.append(nv)
        return out_list if changed else value
    if isinstance(value, tuple):
        return [jsonable(v) for v in value]
    return value


def restore_value(value: Any) -> Any:
    if isinstance(value, dict) and set(value.keys()) == {"__bytes_b64__"}:
        return base64.b64decode(value["__bytes_b64__"])
    return value


def row_to_dict(row: Any) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


# Large binary columns that must never be embedded in undo journal JSON.
_BLOB_COLUMNS = {"sources": ("content",), "source_blobs": ("data",)}


def strip_blob_columns(table: str, row: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of *row* without raw binary payload columns."""
    cols = _BLOB_COLUMNS.get(table)
    if not cols or not isinstance(row, dict):
        return row
    out = dict(row)
    for col in cols:
        out.pop(col, None)
    return out


def _sanitize_blob_spec(node: Any) -> Any:
    """Strip raw blobs from journal specs, sharing unchanged subtrees."""
    if isinstance(node, dict):
        out = node
        table = node.get("table")
        if isinstance(table, str) and table in _BLOB_COLUMNS:
            if isinstance(node.get("rows"), list):
                rows = [strip_blob_columns(table, row)
                        if isinstance(row, dict) else row
                        for row in node["rows"]]
                if out is node:
                    out = dict(node)
                out["rows"] = rows
            if isinstance(node.get("values"), dict):
                vals = strip_blob_columns(table, node["values"])
                if out is node:
                    out = dict(node)
                out["values"] = vals
        for key in ("ops", "forward", "inverse"):
            if key in node:
                sanitized = _sanitize_blob_spec(node[key])
                if sanitized is not node[key]:
                    if out is node:
                        out = dict(node)
                    out[key] = sanitized
        return out
    if isinstance(node, list):
        out_list = node
        for index, value in enumerate(node):
            sanitized = _sanitize_blob_spec(value)
            if sanitized is not value:
                if out_list is node:
                    out_list = list(node)
                out_list[index] = sanitized
        return out_list
    return node


# -- event log -------------------------------------------------------------

def record_event(project: Project, event_type: str, *,
                 item_id: str | None = None,
                 detail: Any = None,
                 user_id: str | None = None,
                 occurred_at: str | None = None) -> dict[str, Any]:
    """Append one hash-chained event.  Does not commit (caller/transaction does)."""
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if user_id is not None and not isinstance(user_id, str):
        raise ValueError("user_id must be a string")
    last = project.query_one(
        "SELECT seq, hash FROM event_log ORDER BY seq DESC LIMIT 1")
    seq = int(last["seq"]) + 1 if last is not None else 1
    prev_hash = last["hash"] if last is not None else GENESIS_HASH
    now = occurred_at or utcnow()
    detail_text = canonical_detail(detail)
    h = chain_hash(prev_hash, seq, now, user_id, event_type, item_id, detail_text)
    eid = new_id()
    project.execute(
        """INSERT INTO event_log
           (id, seq, occurred_at, user_id, event_type, item_id, detail, prev_hash, hash)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (eid, seq, now, user_id, event_type, item_id, detail_text, prev_hash, h),
    )
    return {
        "id": eid, "seq": seq, "occurred_at": now, "user_id": user_id,
        "event_type": event_type, "item_id": item_id, "detail": detail_text,
        "prev_hash": prev_hash, "hash": h,
    }


def _insert_journal(project: Project, command_type: str, event: dict[str, Any],
                    target_id: str | None, forward: dict[str, Any],
                    inverse: dict[str, Any]) -> None:
    now = event["occurred_at"]
    # A new mutation clears the redo stack.
    project.execute(
        "UPDATE command_journal SET status = 'discarded', updated_at = ? "
        "WHERE status = 'undone'", (now,),
    )
    row = project.query_one(
        "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM command_journal")
    cseq = int(row["n"])
    cid = new_id()
    project.execute(
        """INSERT INTO command_journal
           (id, seq, event_id, occurred_at, command_type, target_id,
            forward, inverse, status, undoing_seq, updated_at)
           VALUES (?,?,?,?,?,?,?,?, 'applied', NULL, ?)""",
        (
            cid, cseq, event["id"], now, command_type, target_id,
            json.dumps(jsonable(forward), ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")),
            json.dumps(jsonable(inverse), ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")),
            now,
        ),
    )


def record_command(
    project: Project,
    command_type: str,
    *,
    event_type: str | None = None,
    item_id: str | None = None,
    target_id: str | None = None,
    detail: Any = None,
    forward: dict[str, Any] | None = None,
    inverse: dict[str, Any] | None = None,
    user_id: str | None = None,
) -> dict[str, Any]:
    """Record an event plus an undo/redo journal entry for a mutation.

    Inside :func:`command_group` the event is still appended to the audit log
    immediately, while forward/inverse operations are collected into one
    compound journal entry so a batch import undoes/redoes as a single step.
    """
    group = getattr(project, "_audit_group", None)
    if group is not None and isinstance(detail, dict):
        detail = dict(detail)
        detail.setdefault("command_group_id", group.get("group_id"))
    event = record_event(
        project, event_type or command_type, item_id=item_id,
        detail=detail, user_id=user_id,
    )
    if forward is None or inverse is None:
        raise ValueError("forward and inverse operations are required")
    forward = _sanitize_blob_spec(forward)
    inverse = _sanitize_blob_spec(inverse)
    if group is not None:
        group["forward"].append(forward)
        group["inverse"].append(inverse)
        group["event_ids"].append(event["id"])
        return event
    _insert_journal(project, command_type, event, target_id or item_id,
                    forward, inverse)
    return event


@contextmanager
def command_group(project: Project, command_type: str, *,
                  target_id: str | None = None) -> Iterator[dict[str, Any]]:
    """Collect child commands into one compound undo/redo journal entry.

    The caller must also wrap the work in ``project.transaction()`` so a
    failure rolls back both business rows and the collected journal state.
    """
    existing = getattr(project, "_audit_group", None)
    if existing is not None:
        # Nested groups fold into the outer group.
        yield existing
        return
    group: dict[str, Any] = {"forward": [], "inverse": [], "event_ids": [],
                             "group_id": new_id()}
    project._audit_group = group
    try:
        yield group
    finally:
        if getattr(project, "_audit_group", None) is group:
            project._audit_group = None
    if not group["forward"]:
        return
    event: dict[str, Any] | None = None
    if group["event_ids"]:
        last_id = group["event_ids"][-1]
        row = project.query_one(
            "SELECT * FROM event_log WHERE id = ?", (last_id,))
        if row is not None:
            event = dict(row)
    if event is None:
        event = record_event(project, command_type, item_id=target_id)
    _insert_journal(
        project, command_type, event, target_id,
        {"ops": group["forward"], "_event_ids": list(group["event_ids"])},
        {"ops": list(reversed(group["inverse"])),
         "_event_ids": list(group["event_ids"])},
    )


def history(project: Project, *, limit: int = 200) -> list[dict[str, Any]]:
    rows = project.query(
        """SELECT e.*, c.status AS command_status, c.id AS command_id
           FROM event_log e
           LEFT JOIN command_journal c ON c.event_id = e.id
           ORDER BY e.seq DESC LIMIT ?""", (limit,),
    )
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["detail"] = json.loads(d.get("detail") or "{}")
        except (TypeError, ValueError):
            pass
        out.append(d)
    return list(reversed(out))


def verify_chain_rows(rows: Any) -> dict[str, Any]:
    errors: list[dict[str, Any]] = []
    expected_prev = GENESIS_HASH
    expected_seq = 1
    count = 0
    for r in rows:
        count += 1
        seq = r["seq"]
        if seq != expected_seq:
            errors.append({"seq": seq, "id": r["id"],
                           "reason": f"expected seq {expected_seq}, got {seq}"})
        if (r["prev_hash"] or "") != expected_prev:
            errors.append({"seq": seq, "id": r["id"],
                           "reason": "prev_hash does not match previous event hash"})
        expected_hash = chain_hash(
            expected_prev, seq, r["occurred_at"], r["user_id"],
            r["event_type"], r["item_id"], r["detail"],
        )
        if (r["hash"] or "") != expected_hash:
            errors.append({"seq": seq, "id": r["id"],
                           "reason": "hash mismatch (event content was altered)"})
        expected_prev = r["hash"] or ""
        expected_seq = seq + 1
    return {"ok": not errors, "events": count, "errors": errors}


def verify_chain(project: Project) -> dict[str, Any]:
    """Recompute the entire hash chain; returns {ok, events, errors}."""
    rows = project.query(
        "SELECT id, seq, occurred_at, user_id, event_type, item_id, detail, "
        "prev_hash, hash FROM event_log ORDER BY seq")
    return verify_chain_rows(rows)


# -- generic operation executor -------------------------------------------

def _check_table(table: str) -> str:
    if table not in _ALLOWED_TABLES or not _IDENT.match(table):
        raise ValueError(f"table not allowed in journal operation: {table!r}")
    return table


def _where_clause(where: dict[str, Any]) -> tuple[str, list[Any]]:
    if not where:
        raise ValueError("journal operation requires a non-empty WHERE clause")
    parts: list[str] = []
    params: list[Any] = []
    for col, value in where.items():
        if not _IDENT.match(col):
            raise ValueError(f"invalid column name: {col!r}")
        if value is None:
            parts.append(f"{col} IS NULL")
        elif isinstance(value, (list, tuple)):
            vals = [restore_value(v) for v in value]
            if not vals:
                parts.append("0")
            else:
                parts.append(f"{col} IN ({','.join('?' for _ in vals)})")
                params.extend(vals)
        else:
            parts.append(f"{col} = ?")
            params.append(restore_value(value))
    return " AND ".join(parts), params


def _normalise_attribute_row(project: Project, table: str,
                             row: Any) -> Any:
    """Restore option_id for legacy attribute_values journal payloads."""
    if table != "attribute_values" or not isinstance(row, dict):
        return row
    if row.get("option_id") is not None:
        return row
    aid = row.get("attribute_id")
    val = row.get("value_text")
    if not isinstance(aid, str) or not isinstance(val, str) or not val:
        return row
    try:
        found = project.query_one(
            "SELECT id FROM attribute_options WHERE attribute_id = ? "
            "AND (label = ? OR value_key = ?) ORDER BY id LIMIT 1",
            (aid, val, val))
    except Exception:
        return row
    if found is None:
        return row
    out = dict(row)
    out["option_id"] = found["id"]
    return out


def _normalise_source_blob_row(project: Project, table: str,
                               row: Any) -> Any:
    """Migrate legacy inline source bytes into source_blobs during replay."""
    if table != "sources" or not isinstance(row, dict):
        return row
    if row.get("content") is None:
        return row
    raw = restore_value(row.get("content"))
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        return row
    blob = bytes(raw)
    digest = hashlib.sha256(blob).hexdigest()
    project.execute(
        "INSERT OR IGNORE INTO source_blobs(sha256, data, size_bytes, "
        "created_at) VALUES (?,?,?,?)", (digest, blob, len(blob), utcnow()))
    out = dict(row)
    out["content"] = None
    out["blob_sha256"] = row.get("blob_sha256") or digest
    out["sha256"] = row.get("sha256") or digest
    return out


def scrub_consent_link_journal(project: Project, consent_id: str,
                               source_id: str) -> int:
    """Remove consent-link journal ops for a pair after explicit unlink.

    Redoing an older source creation/replacement must never resurrect a link
    the user explicitly removed; later commands establish their own link ops.
    Returns the number of journal rows changed.
    """
    changed_rows = 0

    def matches_where(where: Any) -> bool:
        if not isinstance(where, dict):
            return False
        cid = where.get("consent_id")
        sid = where.get("source_id")
        c_ok = cid == consent_id or (
            isinstance(cid, list) and consent_id in cid)
        s_ok = sid == source_id or (
            isinstance(sid, list) and source_id in sid)
        return bool(c_ok and s_ok)

    def scrub(node: Any) -> Any:
        if isinstance(node, list):
            out = []
            for item in node:
                cleaned = scrub(item)
                if cleaned is not None:
                    out.append(cleaned)
            return out
        if isinstance(node, dict):
            if node.get("table") in ("source_consents",
                                     "consent_source_history"):
                if isinstance(node.get("rows"), list):
                    kept = [r for r in node["rows"]
                            if not (isinstance(r, dict)
                                    and r.get("consent_id") == consent_id
                                    and r.get("source_id") == source_id)]
                    if not kept and node.get("op") in (
                            "insert_rows", "replace_rows", "restore_rows"):
                        return None
                    out = dict(node)
                    out["rows"] = kept
                    return out
                if matches_where(node.get("where")):
                    return None
            out = {}
            for key, value in node.items():
                if key in ("forward", "inverse", "ops"):
                    cleaned = scrub(value)
                    out[key] = cleaned
                else:
                    out[key] = value
            return out
        return node

    for row in project.query(
            "SELECT id, forward, inverse FROM command_journal"):
        try:
            fwd = json.loads(row["forward"] or "{}")
            inv = json.loads(row["inverse"] or "{}")
        except (TypeError, ValueError):
            continue
        nf, ni = scrub(fwd), scrub(inv)
        if nf != fwd or ni != inv:
            project.execute(
                "UPDATE command_journal SET forward = ?, inverse = ? "
                "WHERE id = ?",
                (json.dumps(jsonable(nf), ensure_ascii=False, sort_keys=True),
                 json.dumps(jsonable(ni), ensure_ascii=False, sort_keys=True),
                 row["id"]))
            changed_rows += 1
    return changed_rows


def _latest_consent_link_event(project: Project, consent_id: Any,
                               source_id: Any) -> tuple[str | None, int]:
    """Return (kind, seq) of the latest link/unlink event for a pair."""
    if not isinstance(consent_id, str) or not isinstance(source_id, str):
        return None, 0
    last: str | None = None
    last_seq = 0
    for ev in project.query(
            "SELECT seq, event_type, detail FROM event_log WHERE event_type IN "
            "('privacy.consent_sources_linked', "
            "'privacy.consent_source_unlinked') ORDER BY seq"):
        try:
            detail = json.loads(ev["detail"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(detail, dict) or detail.get("consent_id") != consent_id:
            continue
        if ev["event_type"] == "privacy.consent_source_unlinked":
            if detail.get("source_id") == source_id:
                last, last_seq = "unlinked", int(ev["seq"])
        else:
            ids = detail.get("source_ids")
            if isinstance(ids, list) and source_id in ids:
                last, last_seq = "linked", int(ev["seq"])
    return last, last_seq


def _consent_explicitly_unlinked(project: Project, consent_id: Any,
                                   source_id: Any) -> bool:
    """True when the latest link/unlink audit event for the pair is unlink."""
    kind, _seq = _latest_consent_link_event(project, consent_id, source_id)
    return kind == "unlinked"


def _consent_manually_linked_after(project: Project, consent_id: Any,
                                   source_id: Any,
                                   command_seq: int | None) -> bool:
    """True when a user (re)linked the pair after the replayed command."""
    if not command_seq:
        return False
    kind, seq = _latest_consent_link_event(project, consent_id, source_id)
    return kind == "linked" and seq > command_seq


def _apply_op(project: Project, spec: dict[str, Any],
              command_seq: int | None = None) -> None:
    if "ops" in spec:
        for sub in spec["ops"]:
            _apply_op(project, sub, command_seq=command_seq)
        return
    if "op" not in spec:
        raise ValueError("invalid journal operation spec")
    op = spec["op"]
    if op == "patch_settings":
        values = spec.get("values") or {}
        if not isinstance(values, dict):
            raise ValueError("patch_settings requires an object of values")
        row = project.query_one("SELECT id, settings FROM project LIMIT 1")
        if row is None:
            raise ValueError("project row missing")
        try:
            settings = json.loads(row["settings"] or "{}")
        except (TypeError, ValueError):
            settings = {}
        if not isinstance(settings, dict):
            settings = {}
        for key, value in values.items():
            settings[key] = value
        project.execute(
            "UPDATE project SET settings = ? WHERE id = ?",
            (json.dumps(settings, ensure_ascii=False, sort_keys=True),
             row["id"]))
        return
    if "table" not in spec:
        raise ValueError("invalid journal operation spec")
    table = _check_table(spec["table"])
    if op == "delete_rows":
        where_sql, params = _where_clause(spec.get("where") or {})
        if table == "source_consents" and command_seq is not None:
            # Preserve a link the user re-established after the replayed
            # command; undoing the older command must not remove it.
            for link in project.query(
                    f"SELECT consent_id, source_id FROM source_consents "
                    f"WHERE {where_sql}", params):
                if _consent_manually_linked_after(
                        project, link["consent_id"], link["source_id"],
                        command_seq):
                    continue
                project.execute(
                    "DELETE FROM source_consents WHERE consent_id = ? "
                    "AND source_id = ?",
                    (link["consent_id"], link["source_id"]))
            return
        project.execute(f"DELETE FROM {table} WHERE {where_sql}", params)
    elif op == "insert_rows":
        rows = list(spec.get("rows") or [])
        if table == "source_consents":
            # Undo/redo snapshots must never resurrect a link that was
            # explicitly unlinked (history row removed / unlink event) or whose
            # consent is gone.
            rows = [r for r in rows
                    if project.query_one(
                        "SELECT 1 FROM consent_source_history WHERE consent_id = ? "
                        "AND source_id = ?",
                        (r.get("consent_id"), r.get("source_id"))) is not None
                    and project.query_one(
                        "SELECT 1 FROM consent_records WHERE id = ?",
                        (r.get("consent_id"),)) is not None
                    and not _consent_explicitly_unlinked(
                        project, r.get("consent_id"), r.get("source_id"))]
        elif table == "consent_source_history":
            rows = [r for r in rows
                    if project.query_one(
                        "SELECT 1 FROM consent_records WHERE id = ?",
                        (r.get("consent_id"),)) is not None
                    and not _consent_explicitly_unlinked(
                        project, r.get("consent_id"), r.get("source_id"))]
        for row in rows:
            row = _normalise_attribute_row(project, table, row)
            row = _normalise_source_blob_row(project, table, row)
            if table in ("source_consents", "consent_source_history"):
                # Replay is idempotent when a link already exists (for example
                # a user manually re-linked the pair before redoing a replace).
                if project.query_one(
                        "SELECT 1 FROM {0} WHERE consent_id = ? AND source_id = ?"
                        .format(table),
                        (row.get("consent_id"), row.get("source_id"))) is not None:
                    continue
            if table == "code_shortcuts":
                # Preferences can legitimately change after a code deletion;
                # preserve the current assignment when undoing the deletion.
                if project.query_one(
                        "SELECT 1 FROM code_shortcuts WHERE user_id = ? "
                        "AND (slot = ? OR code_id = ?)",
                        (row.get("user_id"), row.get("slot"),
                         row.get("code_id"))) is not None:
                    continue
            elif table in ("code_favorites", "code_recent"):
                if project.query_one(
                        f"SELECT 1 FROM {table} WHERE user_id = ? "
                        "AND code_id = ?",
                        (row.get("user_id"), row.get("code_id"))) is not None:
                    continue
            cols = list(row.keys())
            for c in cols:
                if not _IDENT.match(c):
                    raise ValueError(f"invalid column name: {c!r}")
            params = [restore_value(row[c]) for c in cols]
            ph = ",".join("?" for _ in cols)
            project.execute(
                f"INSERT INTO {table} ({','.join(cols)}) VALUES ({ph})", params)
    elif op == "update_rows":
        values = spec.get("values") or {}
        if not values:
            raise ValueError("update_rows requires values")
        values = _normalise_source_blob_row(project, table, values)
        set_parts: list[str] = []
        params: list[Any] = []
        for c, v in values.items():
            if not _IDENT.match(c):
                raise ValueError(f"invalid column name: {c!r}")
            set_parts.append(f"{c} = ?")
            params.append(restore_value(v))
        where_sql, where_params = _where_clause(spec.get("where") or {})
        project.execute(
            f"UPDATE {table} SET {', '.join(set_parts)} WHERE {where_sql}",
            params + where_params,
        )
    elif op == "restore_rows":
        key = spec.get("key", "id")
        key_cols = [key] if isinstance(key, str) else list(key)
        if not key_cols or any(not _IDENT.match(k) for k in key_cols):
            raise ValueError(f"invalid key column: {key!r}")
        for row in spec.get("rows") or []:
            row = _normalise_attribute_row(project, table, row)
            row = _normalise_source_blob_row(project, table, row)
            cols = [c for c in row.keys() if c not in key_cols]
            if not cols:
                continue
            for c in cols:
                if not _IDENT.match(c):
                    raise ValueError(f"invalid column name: {c!r}")
            set_sql = ", ".join(f"{c} = ?" for c in cols)
            where_sql = " AND ".join(f"{k} = ?" for k in key_cols)
            params = ([restore_value(row[c]) for c in cols]
                      + [restore_value(row[k]) for k in key_cols])
            project.execute(
                f"UPDATE {table} SET {set_sql} WHERE {where_sql}", params)
            if table == "items" and key_cols == ["id"]:
                from . import items as items_svc

                try:
                    items_svc._refresh_descendant_paths(
                        project, restore_value(row[key_cols[0]]))
                except KeyError:
                    pass
    elif op == "replace_rows":
        where_sql, where_params = _where_clause(spec.get("where") or {})
        project.execute(f"DELETE FROM {table} WHERE {where_sql}", where_params)
        for row in spec.get("rows") or []:
            row = _normalise_attribute_row(project, table, row)
            row = _normalise_source_blob_row(project, table, row)
            cols = list(row.keys())
            for c in cols:
                if not _IDENT.match(c):
                    raise ValueError(f"invalid column name: {c!r}")
            params = [restore_value(row[c]) for c in cols]
            ph = ",".join("?" for _ in cols)
            project.execute(
                f"INSERT INTO {table} ({','.join(cols)}) VALUES ({ph})", params)
    else:
        raise ValueError(f"unknown journal operation: {op!r}")


# -- legacy/untracked row protection --------------------------------------

_ROW_KEYS: dict[str, tuple[str, ...]] = {
    "project": ("id",), "users": ("id",), "items": ("id",),
    "sources": ("item_id",), "source_fts": ("item_id",),
    "regions": ("id",), "coding_references": ("id",),
    "annotations": ("id",), "links": ("id",), "attributes": ("id",),
    "attribute_values": ("id",), "sets": ("item_id",),
    "set_members": ("set_id", "item_id"), "queries": ("item_id",),
    "matrices": ("item_id",), "query_results": ("item_id",),
    "framework_matrices": ("item_id",),
    "framework_cells": ("matrix_id", "row_item_id", "col_item_id"),
    "models": ("item_id",), "reports": ("item_id",),
    "ai_runs": ("id",), "ai_suggestions": ("id",),
    "ai_grounding_checks": ("id",),
    "classifications_members": ("classification_id", "item_id"),
    "source_consents": ("consent_id", "source_id"),
    "consent_source_history": ("consent_id", "source_id"),
    "case_source_links": ("id",),
    "attribute_options": ("id",),
    "consent_cases": ("consent_id", "case_id"),
    "user_groups": ("id",),
    "user_group_members": ("group_id", "user_id"),
    "merge_runs": ("id",),
    "code_recent": ("user_id", "code_id"),
    "code_favorites": ("user_id", "code_id"),
    "code_shortcuts": ("user_id", "slot"),
    "framework_summaries": ("row_item_id", "col_item_id"),
    "datasets": ("source_id",), "dataset_columns": ("id",),
    "dataset_rows": ("dataset_id", "row_index"),
    "dataset_inferred_options": ("attribute_id", "label"),
    "dataset_row_attributes": ("dataset_id", "row_index", "attribute_id", "value_id"),
    "dataset_value_tracking": ("dataset_id",),
    "dataset_row_payloads": ("dataset_id", "row_index"),
    "framework_summary_links": ("id",),
}


def _iter_spec_ops(spec: Any):
    if not isinstance(spec, dict):
        return
    if "ops" in spec:
        for sub in spec.get("ops") or []:
            yield from _iter_spec_ops(sub)
    else:
        yield spec


def _row_key(row: dict[str, Any], cols: tuple[str, ...]) -> tuple | None:
    if not all(c in row for c in cols):
        return None
    return tuple(row.get(c) for c in cols)


def _append_ops(spec: dict[str, Any], extras: list[dict[str, Any]]) -> dict[str, Any]:
    if "ops" in spec:
        new = dict(spec)
        new["ops"] = list(spec.get("ops") or []) + extras
        return new
    return {"ops": [spec] + extras}


def _augment_opposite_for_item_deletes(
    project: Project, applying: dict[str, Any], opposite: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Protect rows cascaded by an item-deleting journal op (legacy journals).

    Older v3 journals may delete items without having snapshotted AI rows that
    were created by untracked legacy runs.  Immediately before applying such an
    op, capture all dependent rows / FK SET NULL targets and append the missing
    restore operations to the opposite direction so redo restores them too.
    """
    ids: list[str] = []
    for op in _iter_spec_ops(applying):
        if op.get("op") == "delete_rows" and op.get("table") == "items":
            val = (op.get("where") or {}).get("id")
            if isinstance(val, (list, tuple)):
                ids.extend(str(v) for v in val)
            elif val is not None:
                ids.append(str(val))
    if not ids:
        return opposite, False
    from . import items as items_svc

    expanded: list[str] = []
    seen: set[str] = set()
    for iid in ids:
        if iid in seen or items_svc.get(project, iid) is None:
            continue
        for sub in items_svc.subtree_ids(project, iid):
            if sub not in seen:
                seen.add(sub)
                expanded.append(sub)
    if not expanded:
        return opposite, False
    snapshot_ops = items_svc._delete_snapshot(project, expanded)
    fk_restore_ops, _ = items_svc._fk_modified_snapshots(project, expanded)

    covered_insert: dict[str, set] = {}
    covered_restore: dict[str, set] = {}
    for op in _iter_spec_ops(opposite):
        table = op.get("table")
        if not table or table not in _ROW_KEYS:
            continue
        cols = _ROW_KEYS[table]
        if op.get("op") in ("insert_rows", "replace_rows"):
            for row in op.get("rows") or []:
                key = _row_key(row, cols)
                if key is not None:
                    covered_insert.setdefault(table, set()).add(key)
        elif op.get("op") == "restore_rows":
            key_col = op.get("key") or "id"
            rcols = (key_col,) if isinstance(key_col, str) else tuple(key_col)
            for row in op.get("rows") or []:
                key = _row_key(row, rcols)
                if key is not None:
                    covered_restore.setdefault(table, set()).add(key)

    extras: list[dict[str, Any]] = []
    appended_suggestions: set = set()
    for op in snapshot_ops:
        if op.get("op") == "insert_rows":
            table = op["table"]
            cols = _ROW_KEYS.get(table, ("id",))
            # Rows already restored by restore_rows/insert ops in the opposite
            # spec must not be inserted a second time (e.g. after redoing a
            # code merge, where a second undo would hit UNIQUE constraints).
            cov = (covered_insert.get(table, set())
                   | covered_restore.get(table, set()))
            keep = [row for row in op.get("rows") or []
                    if _row_key(row, cols) not in cov]
            if keep:
                extras.append({"op": "insert_rows", "table": table, "rows": keep})
                if table == "ai_suggestions":
                    appended_suggestions.update(
                        _row_key(row, cols) for row in keep)
        elif op.get("op") == "restore_rows":
            table = op["table"]
            cols = _ROW_KEYS.get(table, ("id",))
            rows = op.get("rows") or []
            if table == "ai_suggestions":
                if not appended_suggestions:
                    continue
                keep = [row for row in rows
                        if _row_key(row, cols) in appended_suggestions]
            else:
                cov = covered_restore.get(table, set())
                keep = [row for row in rows if _row_key(row, cols) not in cov]
            if keep:
                extras.append({"op": "restore_rows", "table": table,
                               "key": op.get("key", cols[0]), "rows": keep})
    for op in fk_restore_ops:
        if op.get("op") != "restore_rows":
            continue
        table = op["table"]
        key_col = op.get("key", "id")
        cols = (key_col,) if isinstance(key_col, str) else tuple(key_col)
        cov = covered_restore.get(table, set())
        keep = [row for row in op.get("rows") or []
                if _row_key(row, cols) not in cov]
        if keep:
            extras.append({"op": "restore_rows", "table": table,
                           "key": key_col, "rows": keep})
    if not extras:
        return opposite, False
    return _append_ops(opposite, extras), True


# -- undo / redo -----------------------------------------------------------

def _where_item_ids(where: Any) -> list[str]:
    if not isinstance(where, dict):
        return []
    raw = where.get("id")
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list):
        return [v for v in raw if isinstance(v, str)]
    return []


def _guard_item_deletes(project: Project, spec: Any) -> None:
    """Refuse journal item deletions that would remove consent-linked sources.

    The spec is simulated in order because a grouped command can first move a
    linked source under a folder (update_rows parent_id) and only then delete
    that folder; checking current subtrees alone would miss it.
    """
    ops = list(_iter_spec_ops(spec))
    if not any(op.get("table") == "items" and op.get("op") in (
            "delete_rows", "replace_rows") for op in ops):
        return
    parent: dict[str, str | None] = {
        r["id"]: r["parent_id"] for r in project.query(
            "SELECT id, parent_id FROM items")}
    linked_pairs = {(r["consent_id"], r["source_id"]) for r in project.query(
        "SELECT consent_id, source_id FROM source_consents")}
    linked_sources = {sid for _cid, sid in linked_pairs}
    linked_cases = {r["case_id"] for r in project.query(
        "SELECT case_id FROM consent_cases")}
    if not linked_sources and not linked_cases:
        return

    def _where_matches(value: str, expected: Any) -> bool:
        if isinstance(expected, str):
            return value == expected
        if isinstance(expected, (list, tuple)):
            return value in expected
        return True

    def subtree(root: str) -> set[str]:
        children: dict[str | None, list[str]] = {}
        for iid, pid in parent.items():
            children.setdefault(pid, []).append(iid)
        out: set[str] = set()
        stack = [root]
        while stack:
            cur = stack.pop()
            if cur in out or cur not in parent:
                continue
            out.add(cur)
            stack.extend(children.get(cur, []))
        return out

    for op in ops:
        if op.get("table") == "source_consents":
            where = op.get("where") or {}
            kind_link = op.get("op")
            if kind_link in ("delete_rows", "replace_rows"):
                for pair in list(linked_pairs):
                    if _where_matches(pair[0], where.get("consent_id")) \
                            and _where_matches(pair[1], where.get("source_id")):
                        linked_pairs.discard(pair)
                linked_sources = {sid for _cid, sid in linked_pairs}
            elif kind_link == "insert_rows":
                for row in op.get("rows") or []:
                    if isinstance(row, dict) and row.get("consent_id") \
                            and row.get("source_id"):
                        linked_pairs.add((str(row["consent_id"]),
                                          str(row["source_id"])))
                linked_sources = {sid for _cid, sid in linked_pairs}
            continue
        if op.get("table") == "consent_cases":
            where = op.get("where") or {}
            kind_link = op.get("op")
            if kind_link in ("delete_rows", "replace_rows"):
                for case_id in list(linked_cases):
                    if _where_matches(case_id, where.get("case_id")):
                        linked_cases.discard(case_id)
            elif kind_link == "insert_rows":
                for row in op.get("rows") or []:
                    if isinstance(row, dict) and row.get("case_id"):
                        linked_cases.add(str(row["case_id"]))
            continue
        if op.get("table") != "items":
            continue
        kind = op.get("op")
        if kind == "update_rows":
            values = op.get("values") or {}
            if "parent_id" in values:
                for iid in _where_item_ids(op.get("where")):
                    if iid in parent:
                        parent[iid] = values.get("parent_id")
        elif kind == "delete_rows":
            for root in _where_item_ids(op.get("where")):
                closure = subtree(root)
                if closure & linked_sources:
                    raise PermissionError(
                        "cannot delete source with linked consent records; withdraw "
                        "the consent or unlink the source first")
                if closure & linked_cases:
                    raise PermissionError(
                        "case has linked consent records; withdraw the consent or "
                        "unlink the case before deleting it")
                for cid in closure:
                    parent.pop(cid, None)
        elif kind == "replace_rows":
            for root in _where_item_ids(op.get("where")):
                closure = subtree(root)
                if closure & linked_sources:
                    raise PermissionError(
                        "cannot delete source with linked consent records; withdraw "
                        "the consent or unlink the source first")
                if closure & linked_cases:
                    raise PermissionError(
                        "case has linked consent records; withdraw the consent or "
                        "unlink the case before deleting it")
                for cid in closure:
                    parent.pop(cid, None)
            for row in op.get("rows") or []:
                if isinstance(row, dict) and isinstance(row.get("id"), str):
                    parent[row["id"]] = row.get("parent_id")
        elif kind == "insert_rows":
            for row in op.get("rows") or []:
                if isinstance(row, dict) and isinstance(row.get("id"), str):
                    parent[row["id"]] = row.get("parent_id")


def _option_provenance_detail(project: Project,
                              row: Any) -> dict[str, Any]:
    """Snapshot inferred-option provenance on undo/redo of option commands."""
    raw = str(row["forward"] or "") + str(row["inverse"] or "")
    if "attribute_options" not in raw \
            and "dataset_inferred_options" not in raw:
        return {}
    try:
        rows = project.query(
            "SELECT attribute_id, label FROM dataset_inferred_options "
            "ORDER BY attribute_id, label")
    except Exception:
        return {}
    mapping: dict[str, list[str]] = {}
    for r in rows:
        mapping.setdefault(r["attribute_id"], []).append(r["label"])
    return {"option_provenance": mapping}


def undo_last(project: Project) -> dict[str, Any]:
    """Undo the most recent applied command.  Returns {undone: bool, ...}."""
    with project.transaction():
        row = project.query_one(
            "SELECT * FROM command_journal WHERE status = 'applied' "
            "ORDER BY seq DESC LIMIT 1")
        if row is None:
            return {"undone": False}
        inverse_spec = json.loads(row["inverse"])
        forward_spec = json.loads(row["forward"])
        option_event_ids = list(forward_spec.get("_event_ids") or []) \
            if isinstance(forward_spec, dict) else []
        _guard_item_deletes(project, inverse_spec)
        forward_spec, changed = _augment_opposite_for_item_deletes(
            project, inverse_spec, forward_spec)
        command_seq = project.scalar(
            "SELECT seq FROM event_log WHERE id = ?", (row["event_id"],))
        _apply_op(project, inverse_spec, command_seq=command_seq)
        undo_seq = int(project.scalar(
            "SELECT COALESCE(MAX(undoing_seq), 0) + 1 FROM command_journal") or 1)
        now = utcnow()
        if changed:
            project.execute(
                "UPDATE command_journal SET status = 'undone', undoing_seq = ?, "
                "updated_at = ?, forward = ? WHERE id = ?",
                (undo_seq, now,
                 json.dumps(jsonable(forward_spec), ensure_ascii=False,
                            sort_keys=True), row["id"]),
            )
        else:
            project.execute(
                "UPDATE command_journal SET status = 'undone', undoing_seq = ?, "
                "updated_at = ? WHERE id = ?", (undo_seq, now, row["id"]),
            )
        undo_detail = {
            "command_id": row["id"], "command_type": row["command_type"],
            "original_event_id": row["event_id"]}
        if option_event_ids:
            undo_detail["option_event_ids"] = option_event_ids
        undo_detail.update(_option_provenance_detail(project, row))
        event = record_event(
            project, "undo", item_id=row["target_id"], detail=undo_detail,
        )
        project.touch()
        project._resolve_actor()
        return {"undone": True, "command_id": row["id"],
                "command_type": row["command_type"], "event": event}


def redo_last(project: Project) -> dict[str, Any]:
    """Redo the most recently undone command (if no newer command replaced it)."""
    with project.transaction():
        row = project.query_one(
            "SELECT * FROM command_journal WHERE status = 'undone' "
            "ORDER BY undoing_seq DESC LIMIT 1")
        if row is None:
            return {"redone": False}
        forward_spec = json.loads(row["forward"])
        inverse_spec = json.loads(row["inverse"])
        option_event_ids = list(forward_spec.get("_event_ids") or []) \
            if isinstance(forward_spec, dict) else []
        _guard_item_deletes(project, forward_spec)
        inverse_spec, changed = _augment_opposite_for_item_deletes(
            project, forward_spec, inverse_spec)
        command_seq = project.scalar(
            "SELECT seq FROM event_log WHERE id = ?", (row["event_id"],))
        _apply_op(project, forward_spec, command_seq=command_seq)
        now = utcnow()
        if changed:
            project.execute(
                "UPDATE command_journal SET status = 'applied', undoing_seq = NULL, "
                "updated_at = ?, inverse = ? WHERE id = ?",
                (now, json.dumps(jsonable(inverse_spec), ensure_ascii=False,
                                 sort_keys=True), row["id"]),
            )
        else:
            project.execute(
                "UPDATE command_journal SET status = 'applied', undoing_seq = NULL, "
                "updated_at = ? WHERE id = ?", (now, row["id"]),
            )
        redo_detail = {
            "command_id": row["id"], "command_type": row["command_type"],
            "original_event_id": row["event_id"]}
        if option_event_ids:
            redo_detail["option_event_ids"] = option_event_ids
        redo_detail.update(_option_provenance_detail(project, row))
        event = record_event(
            project, "redo", item_id=row["target_id"], detail=redo_detail,
        )
        project.touch()
        project._resolve_actor()
        return {"redone": True, "command_id": row["id"],
                "command_type": row["command_type"], "event": event}


def undo_stack(project: Project) -> dict[str, Any]:
    undone = int(project.scalar(
        "SELECT COUNT(*) FROM command_journal WHERE status = 'applied'") or 0)
    redoable = int(project.scalar(
        "SELECT COUNT(*) FROM command_journal WHERE status = 'undone'") or 0)
    return {"undo": undone, "redo": redoable}


# -- filtered audit viewer, disclosure stats and export --------------------

_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
MAX_QUERY_OFFSET = 100_000_000


def _parse_bound(value: Any, *, name: str, end_of_day: bool = False) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty date or UTC timestamp")
    text = value.strip()
    if _DATE_RE.match(text):
        try:
            day = datetime.strptime(text, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError(f"{name} is not a valid date: {value}") from exc
        if day.strftime("%Y-%m-%d") != text:
            raise ValueError(f"{name} is not a valid date: {value}")
        suffix = "T23:59:59Z" if end_of_day else "T00:00:00Z"
        return day.strftime("%Y-%m-%d") + suffix
    if not _TS_RE.match(text):
        raise ValueError(
            f"{name} must be YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ")
    try:
        parsed = datetime.strptime(text, _TS_FORMAT)
    except ValueError as exc:
        raise ValueError(
            f"{name} must be YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ") from exc
    if parsed.strftime(_TS_FORMAT) != text:
        raise ValueError(
            f"{name} must be YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ")
    return text


def _escape_like(term: str) -> str:
    return (term.replace("\\", "\\\\")
            .replace("%", "\\%").replace("_", "\\_"))


def query_events(
    project: Project,
    *,
    event_type: str | None = None,
    event_types: list[str] | None = None,
    user_id: str | None = None,
    item_id: str | None = None,
    since: str | None = None,
    until: str | None = None,
    search: str | None = None,
    limit: int = 200,
    offset: int = 0,
    order: str = "asc",
) -> dict[str, Any]:
    """Filtered audit query evaluated on one consistent SQLite read snapshot."""
    own_tx = not project.conn.in_transaction
    if own_tx:
        project.conn.execute("BEGIN DEFERRED")
    try:
        return _query_events_inner(
            project, event_type=event_type, event_types=event_types,
            user_id=user_id, item_id=item_id, since=since, until=until,
            search=search, limit=limit, offset=offset, order=order)
    finally:
        if own_tx and project.conn.in_transaction:
            try:
                project.conn.rollback()
            except Exception:
                pass


def _query_events_inner(
    project: Project,
    *,
    event_type: str | None = None,
    event_types: list[str] | None = None,
    user_id: str | None = None,
    item_id: str | None = None,
    since: str | None = None,
    until: str | None = None,
    search: str | None = None,
    limit: int = 200,
    offset: int = 0,
    order: str = "asc",
) -> dict[str, Any]:
    """Query the append-only audit log with deterministic filters.

    ``since``/``until`` accept a date (UTC day boundaries) or a canonical
    ``YYYY-MM-DDTHH:MM:SSZ`` timestamp; both bounds are inclusive.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) \
            or limit < 1 or limit > 100_000:
        raise ValueError("limit must be an integer between 1 and 100000")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    if offset > MAX_QUERY_OFFSET:
        raise ValueError(
            f"offset must be at most {MAX_QUERY_OFFSET}")
    if order not in ("asc", "desc"):
        raise ValueError("order must be 'asc' or 'desc'")
    types: list[str] = []
    if event_type is not None:
        if not isinstance(event_type, str) or not event_type.strip() \
                or len(event_type.strip()) > 100:
            raise ValueError("event_type must be a non-empty string")
        types.append(event_type.strip())
    if event_types is not None:
        if not isinstance(event_types, list):
            raise ValueError("event_types must be a list of strings")
        for item in event_types:
            if not isinstance(item, str) or not item.strip() \
                    or len(item.strip()) > 100:
                raise ValueError("event_types must contain non-empty strings")
            if item.strip() not in types:
                types.append(item.strip())
    for value, name in ((user_id, "user_id"), (item_id, "item_id")):
        if value is not None and (not isinstance(value, str)
                                  or not value.strip() or len(value) > 200):
            raise ValueError(f"{name} must be a non-empty string (<= 200 chars)")
    search_clean: str | None = None
    if search is not None:
        if not isinstance(search, str) or not search.strip() \
                or len(search) > 200:
            raise ValueError("search must be a non-empty string (<= 200 chars)")
        search_clean = search.strip()
    since_clean = (_parse_bound(since, name="since")
                   if since is not None else None)
    until_clean = (_parse_bound(until, name="until", end_of_day=True)
                   if until is not None else None)
    if since_clean and until_clean and since_clean > until_clean:
        raise ValueError("since must not be later than until")

    where: list[str] = []
    params: list[Any] = []
    if types:
        where.append("e.event_type IN (" + ",".join("?" for _ in types) + ")")
        params.extend(types)
    if user_id is not None:
        where.append("e.user_id = ?")
        params.append(user_id.strip())
    if item_id is not None:
        where.append("e.item_id = ?")
        params.append(item_id.strip())
    if since_clean:
        where.append("e.occurred_at >= ?")
        params.append(since_clean)
    if until_clean:
        where.append("e.occurred_at <= ?")
        params.append(until_clean)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    direction = "ASC" if order == "asc" else "DESC"
    base_query = (
        "SELECT e.*, c.status AS command_status, c.id AS command_id "
        "FROM event_log e LEFT JOIN command_journal c ON c.event_id = e.id"
        + clause)
    if search_clean:
        # Python casefold matches SQLite's ASCII-only LOWER() for ASCII but is
        # Unicode-aware (e.g. "AmÉlie" / "amélie"), and treats %/_ literally.
        needle = search_clean.casefold()
        candidates = project.query(
            base_query + f" ORDER BY e.seq {direction}", tuple(params))
        matched = [
            row for row in candidates
            if needle in "\n".join((
                str(row["event_type"] or ""),
                str(row["user_id"] or ""),
                str(row["item_id"] or ""),
                str(row["detail"] or ""),
            )).casefold()
        ]
        total = len(matched)
        rows = matched[offset:offset + limit]
    else:
        total = int(project.scalar(
            "SELECT COUNT(*) FROM event_log e" + clause, tuple(params)) or 0)
        rows = project.query(
            base_query + f" ORDER BY e.seq {direction} LIMIT ? OFFSET ?",
            tuple(params) + (limit, offset))
    events: list[dict[str, Any]] = []
    for row in rows:
        d = dict(row)
        try:
            d["detail"] = json.loads(d.get("detail") or "{}")
        except (TypeError, ValueError):
            pass
        events.append(d)
    return {
        "events": events,
        "total": total,
        "returned": len(events),
        "limit": limit,
        "offset": offset,
        "order": order,
        "filters": {
            "event_types": types,
            "user_id": user_id.strip() if isinstance(user_id, str) else None,
            "item_id": item_id.strip() if isinstance(item_id, str) else None,
            "since": since_clean,
            "until": until_clean,
            "search": search_clean,
        },
    }


def query_page(
    project: Project,
    *,
    event_type: str | None = None,
    event_types: list[str] | None = None,
    user_id: str | None = None,
    item_id: str | None = None,
    since: str | None = None,
    until: str | None = None,
    search: str | None = None,
    limit: int = 200,
    offset: int = 0,
    order: str = "asc",
) -> dict[str, Any]:
    """Audit page query plus undo/redo stack from one read snapshot."""
    own_tx = not project.conn.in_transaction
    if own_tx:
        project.conn.execute("BEGIN DEFERRED")
    try:
        result = _query_events_inner(
            project, event_type=event_type, event_types=event_types,
            user_id=user_id, item_id=item_id, since=since, until=until,
            search=search, limit=limit, offset=offset, order=order)
        result = dict(result)
        result["stack"] = undo_stack(project)
        return result
    finally:
        if own_tx and project.conn.in_transaction:
            try:
                project.conn.rollback()
            except Exception:
                pass


def confirmed_decision_counts(
        project: Project, *, source_ids: set[str] | None = None
        ) -> dict[str, int]:
    """Count active AI coding references by original human/autonomy source.

    Uses existing AI-linked coding references rather than only suggestions
    whose current status is confirmed: disputing a confirmed suggestion keeps
    its exported reference until rejection, so the autonomy disclosure must
    stay non-zero while that reference is present.
    """
    from . import ai_identity as identity_svc

    rows = [dict(r) for r in project.query(
        "SELECT r.ai_suggestion_id AS suggestion_id, r.source_id AS source_id, "
        "s.decision_note AS decision_note "
        "FROM coding_references r "
        "LEFT JOIN ai_suggestions s ON s.id = r.ai_suggestion_id "
        "WHERE r.ai_suggestion_id IS NOT NULL")]
    # Legacy/synthetic projects may mark a suggestion confirmed without a
    # coding-reference row; include those once when no AI reference exists.
    rows.extend(dict(r) for r in project.query(
        "SELECT s.id AS suggestion_id, s.source_id AS source_id, "
        "s.decision_note AS decision_note "
        "FROM ai_suggestions s "
        "LEFT JOIN coding_references r ON r.ai_suggestion_id = s.id "
        "WHERE s.status = 'confirmed' AND r.id IS NULL"))
    provenance = identity_svc.confirmation_provenance(
        project, {r["suggestion_id"] for r in rows if r["suggestion_id"]})
    counts = {"human": 0, "autonomy": 0}
    for row in rows:
        if source_ids is not None and row["source_id"] not in source_ids:
            continue
        sid = row["suggestion_id"]
        source = (provenance.get(sid) or {}).get("source")
        if source not in ("human", "autonomy"):
            note = row.get("decision_note") or ""
            source = ("autonomy"
                      if note.startswith("auto-confirmed by AI autonomy policy")
                      else "human")
        counts[source] += 1
    return counts


def event_types(project: Project) -> list[dict[str, Any]]:
    rows = project.query(
        "SELECT event_type, COUNT(*) AS count FROM event_log "
        "GROUP BY event_type ORDER BY count DESC, event_type ASC")
    return [{"event_type": r["event_type"], "count": int(r["count"])}
            for r in rows]


def stats(project: Project) -> dict[str, Any]:
    """Disclosure statistics evaluated on one consistent read snapshot."""
    own_tx = not project.conn.in_transaction
    if own_tx:
        project.conn.execute("BEGIN DEFERRED")
    try:
        return _stats_inner(project)
    finally:
        if own_tx and project.conn.in_transaction:
            try:
                project.conn.rollback()
            except Exception:
                pass


def _stats_inner(project: Project) -> dict[str, Any]:
    """Disclosure statistics derived only from append-only logs/counters."""
    total = int(project.scalar("SELECT COUNT(*) FROM event_log") or 0)
    first = project.query_one(
        "SELECT seq, occurred_at FROM event_log ORDER BY seq ASC LIMIT 1")
    last = project.query_one(
        "SELECT seq, occurred_at FROM event_log ORDER BY seq DESC LIMIT 1")
    by_type = event_types(project)
    category: dict[str, int] = {}
    for row in by_type:
        key = row["event_type"].split(".", 1)[0]
        category[key] = category.get(key, 0) + row["count"]
    users = [dict(r) for r in project.query(
        "SELECT e.user_id AS user_id, u.name AS user_name, COUNT(*) AS count "
        "FROM event_log e LEFT JOIN users u ON u.id = e.user_id "
        "GROUP BY e.user_id ORDER BY count DESC, e.user_id ASC")]
    status_counts = {r["status"]: int(r["n"]) for r in project.query(
        "SELECT status, COUNT(*) AS n FROM ai_suggestions GROUP BY status")}
    suggestion_total = sum(status_counts.values())
    retained_runs = int(project.scalar("SELECT COUNT(*) FROM ai_runs") or 0)
    # Historical usage comes from the append-only event log, so undoing an
    # ai.run command does not erase evidence that a model was invoked.
    historical_runs = 0
    historical_suggestions = 0
    historical_redacted = 0
    event_providers: dict[tuple[str, str], int] = {}
    for row in project.query(
            "SELECT detail FROM event_log WHERE event_type = 'ai.run_completed'"):
        historical_runs += 1
        try:
            detail = json.loads(row["detail"] or "{}")
        except (TypeError, ValueError):
            detail = {}
        if not isinstance(detail, dict):
            detail = {}
        provider = detail.get("provider")
        model = detail.get("model")
        if not isinstance(provider, str) or not isinstance(model, str):
            # Withdrawal redaction removes provider/suggestion metadata from
            # historical run events; surface that the totals are incomplete.
            historical_redacted += 1
            continue
        try:
            historical_suggestions += max(0, int(detail.get("suggestions") or 0))
        except (TypeError, ValueError):
            pass
        key = (provider, model)
        event_providers[key] = event_providers.get(key, 0) + 1
    if event_providers:
        providers = [
            {"provider": key[0], "model": key[1], "runs": count}
            for key, count in sorted(
                event_providers.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        providers_source = "audit"
    else:
        providers = [dict(r) for r in project.query(
            "SELECT provider, model, COUNT(*) AS runs FROM ai_runs "
            "GROUP BY provider, model ORDER BY runs DESC, provider, model")]
        providers_source = "retained"

    tool_ok = tool_failed = tool_redacted = 0
    privilege_denied = 0
    for row in project.query(
            "SELECT detail FROM event_log WHERE event_type = 'mcp.tool_call'"):
        try:
            detail = json.loads(row["detail"] or "{}")
        except (TypeError, ValueError):
            detail = {}
        if not isinstance(detail, dict) or "ok" not in detail:
            tool_redacted += 1
            continue
        if detail.get("ok") is True:
            tool_ok += 1
        else:
            tool_failed += 1
        err = detail.get("error")
        if isinstance(err, str) and err.startswith("permission_denied"):
            privilege_denied += 1

    def _aux_counts(event_type: str) -> tuple[int, int, int]:
        ok = failed = redacted = 0
        for row in project.query(
                "SELECT detail FROM event_log WHERE event_type = ?",
                (event_type,)):
            try:
                detail = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                detail = {}
            if not isinstance(detail, dict) or "ok" not in detail:
                redacted += 1
            elif detail.get("ok") is True:
                ok += 1
            else:
                failed += 1
        return ok, failed, redacted

    res_ok, res_fail, res_redacted = _aux_counts("mcp.resource_read")
    prompt_ok, prompt_fail, prompt_redacted = _aux_counts("mcp.prompt_get")
    mcp_counts = {r["event_type"]: int(r["n"]) for r in project.query(
        "SELECT event_type, COUNT(*) AS n FROM event_log "
        "WHERE event_type IN ('mcp.auth_denied', 'mcp.token_created', "
        "'mcp.token_revoked') GROUP BY event_type")}
    consent_statuses = {r["status"]: int(r["n"]) for r in project.query(
        "SELECT status, COUNT(*) AS n FROM consent_records GROUP BY status")}
    decision_counts = confirmed_decision_counts(project)
    return {
        "generated_at": utcnow(),
        "project": {
            "title": project.info().get("title", ""),
            "schema_version": int(project.scalar("PRAGMA user_version") or 0),
        },
        "events": {
            "total": total,
            "first_seq": first["seq"] if first else None,
            "first_at": first["occurred_at"] if first else None,
            "last_seq": last["seq"] if last else None,
            "last_at": last["occurred_at"] if last else None,
        },
        "by_type": by_type,
        "by_category": [
            {"category": key, "count": count}
            for key, count in sorted(category.items(),
                                     key=lambda kv: (-kv[1], kv[0]))],
        "by_user": users,
        "ai": {
            "runs": historical_runs,
            "runs_historical": historical_runs,
            "runs_retained": retained_runs,
            "runs_historical_redacted": historical_redacted,
            "historical_incomplete": historical_redacted > 0,
            "suggestions": suggestion_total,
            "suggestions_generated": historical_suggestions,
            "suggestions_generated_complete": historical_redacted == 0,
            "suggestion_statuses": status_counts,
            "ungrounded": int(project.scalar(
                "SELECT COUNT(*) FROM ai_suggestions WHERE grounded = 0") or 0),
            "providers": providers,
            "providers_source": providers_source,
            "providers_complete": historical_redacted == 0,
            "providers_unknown_runs": historical_redacted,
            "confirmed_by_human": decision_counts["human"],
            "confirmed_by_autonomy": decision_counts["autonomy"],
            "human_confirmed_only": decision_counts["autonomy"] == 0,
        },
        "mcp": {
            "tool_calls": tool_ok + tool_failed + tool_redacted,
            "tool_calls_ok": tool_ok,
            "tool_calls_failed": tool_failed,
            "tool_calls_redacted": tool_redacted,
            "permission_denied": privilege_denied,
            "auth_denied": mcp_counts.get("mcp.auth_denied", 0),
            "tokens_created": mcp_counts.get("mcp.token_created", 0),
            "tokens_revoked": mcp_counts.get("mcp.token_revoked", 0),
            "resource_reads": res_ok + res_fail + res_redacted,
            "resource_reads_failed": res_fail,
            "resource_reads_redacted": res_redacted,
            "prompt_gets": prompt_ok + prompt_fail + prompt_redacted,
            "prompt_gets_failed": prompt_fail,
            "prompt_gets_redacted": prompt_redacted,
        },
        "privacy": {
            "consents": int(project.scalar(
                "SELECT COUNT(*) FROM consent_records") or 0),
            "consent_statuses": consent_statuses,
            "source_links": int(project.scalar(
                "SELECT COUNT(*) FROM source_consents") or 0),
            "tombstones": int(project.scalar(
                "SELECT COUNT(*) FROM consent_tombstones") or 0),
        },
        "undo": undo_stack(project),
        "verification": verify_chain(project),
    }
