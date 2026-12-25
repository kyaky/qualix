"""Tree/item operations shared by folders, codes, cases, sources and containers."""

from __future__ import annotations

import json
import re
import unicodedata
from contextlib import contextmanager
from itertools import count
from typing import Any

from ..constants import ItemType
from ..db import ConflictError, Project, new_id, utcnow
from . import audit as audit_svc

CODE_NAMESPACE = ("code", "folder")
MAX_NAME_CHARS = 255
MAX_HIER_CHARS = 2048
MAX_TREE_DEPTH = 64
WARN_TREE_DEPTH = 10
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def normalize_name(value: Any, *, kind: str = "item") -> str:
    """NFC, trim, and validate names shared by create/rename/move surfaces."""
    if not isinstance(value, str):
        raise ValueError(f"{kind} name must be a string")
    name = unicodedata.normalize("NFC", value).strip()
    if not name:
        raise ValueError(f"{kind} name must not be empty")
    if _CONTROL_RE.search(name):
        raise ValueError(f"{kind} name must not contain control characters")
    if "/" in name or "\\" in name:
        raise ValueError(f"{kind} name must not contain '/' or '\\'")
    if len(name) > MAX_NAME_CHARS:
        raise ValueError(
            f"{kind} name must be <= {MAX_NAME_CHARS} characters")
    return name


def check_sibling_name(project: Project, parent_id: str | None, name: str,
                       *, exclude_id: str | None = None,
                       namespace: tuple[str, ...] = CODE_NAMESPACE,
                       allow_duplicate: bool = False) -> None:
    if allow_duplicate:
        return
    folded = name.casefold()
    placeholders = ",".join("?" for _ in namespace)
    params: list[Any] = [*namespace]
    if parent_id is None:
        sql = (f"SELECT id, name FROM items WHERE parent_id IS NULL "
               f"AND type IN ({placeholders})")
    else:
        sql = (f"SELECT id, name FROM items WHERE parent_id = ? "
               f"AND type IN ({placeholders})")
        params.insert(0, parent_id)
    for row in project.query(sql, params):
        if exclude_id is not None and row["id"] == exclude_id:
            continue
        if unicodedata.normalize("NFC", row["name"] or "").casefold() == folded:
            parent = get(project, parent_id) if parent_id else None
            where = (parent.get("hierarchical_name") or parent.get("name"))                 if parent else "root"
            raise ConflictError(
                f"code_name_duplicate: {name!r} already exists under {where}")


def _parent_allows(item_type: str, parent_type: str | None) -> bool:
    if item_type == ItemType.CODE:
        return parent_type in (None, ItemType.FOLDER, ItemType.CODE)
    if item_type == ItemType.FOLDER:
        # Codes are not folder parents.  Legacy/imported trees may still nest
        # folders under sources/matrices for privacy scoping, so only reject a
        # code parent here (the documented cycle/depth checks still apply).
        return parent_type != ItemType.CODE
    return True


def _subtree_max_depth(project: Project, item_id: str) -> int:
    """Maximum number of nodes from *item_id* down to its deepest descendant."""
    best = 1
    next_ids = [item_id]
    depth = 1
    while next_ids:
        ph = ",".join("?" for _ in next_ids)
        rows = project.query(
            f"SELECT id FROM items WHERE parent_id IN ({ph})", next_ids)
        next_ids = [r["id"] for r in rows]
        if next_ids:
            depth += 1
            best = max(best, depth)
    return best


def _depth_of(project: Project, parent_id: str | None) -> int:
    depth = 0
    cursor = parent_id
    seen: set[str] = set()
    while cursor is not None and cursor not in seen:
        seen.add(cursor)
        row = get(project, cursor)
        if row is None:
            break
        depth += 1
        cursor = row["parent_id"]
    return depth


def _dict(row) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    if isinstance(d.get("props"), str):
        try:
            d["props"] = json.loads(d["props"] or "{}")
        except json.JSONDecodeError:
            d["props"] = {}
    return d


def get(project: Project, item_id: str) -> dict[str, Any] | None:
    return _dict(project.query_one("SELECT * FROM items WHERE id = ?", (item_id,)))


def require(project: Project, item_id: str) -> dict[str, Any]:
    item = get(project, item_id)
    if item is None:
        raise KeyError(f"item not found: {item_id}")
    return item


def _next_ordinal(project: Project, parent_id: str | None) -> int:
    if parent_id is None:
        row = project.query_one(
            "SELECT COALESCE(MAX(ordinal), -1) + 1 AS n FROM items WHERE parent_id IS NULL"
        )
    else:
        row = project.query_one(
            "SELECT COALESCE(MAX(ordinal), -1) + 1 AS n FROM items WHERE parent_id = ?",
            (parent_id,),
        )
    return int(row["n"])


def _hierarchical_name(project: Project, parent_id: str | None, name: str) -> str:
    if parent_id is None:
        return name
    parent = require(project, parent_id)
    prefix = parent["hierarchical_name"] or parent["name"]
    return f"{prefix}\\{name}" if prefix else name


def create(
    project: Project,
    *,
    type: str,
    name: str,
    parent_id: str | None = None,
    subtype: str | None = None,
    description: str = "",
    props: dict[str, Any] | None = None,
    aggregate: int = 0,
    system: int = 0,
    readonly: int = 0,
    color_argb: int | None = None,
    nickname: str = "",
    code_role: str = "theme",
    ordinal: int | None = None,
    created_by: str | None = None,
    commit: bool = True,
    log: bool = True,
    item_id: str | None = None,
    allow_duplicate: bool = False,
) -> dict[str, Any]:
    """Create an item in the tree and return the stored row.

    *item_id* allows importers to preserve a stable external GUID; everything
    else (event log/undo journal) is recorded against that id from the start.
    """
    if type in CODE_NAMESPACE:
        name = normalize_name(name, kind=type)
    else:
        if not name or not name.strip():
            raise ValueError("item name must not be empty")
        if "/" in name or "\\" in name:
            raise ValueError("item name must not contain '/' or '\\'")
    if type == ItemType.CODE:
        if code_role not in ("theme", "category"):
            raise ValueError("code_role must be 'theme' or 'category'")
        if not isinstance(nickname, str):
            raise ValueError("nickname must be a string")
        nickname = unicodedata.normalize("NFC", nickname).strip()
        if len(nickname) > 64 or "/" in nickname or "\\" in nickname \
                or _CONTROL_RE.search(nickname):
            raise ValueError("nickname must be <= 64 characters without '/'/'\\' or control characters")
        if nickname:
            for other in project.query(
                    "SELECT id, name, nickname FROM items WHERE type = 'code' "
                    "AND nickname != ''"):
                if (other["nickname"] or "").casefold() == nickname.casefold():
                    raise ConflictError(
                        f"nickname_duplicate: {nickname!r} is already used by "
                        f"{other['name']!r}")
    else:
        nickname = ""
        code_role = "theme"
    parent = require(project, parent_id) if parent_id is not None else None
    if not _parent_allows(type, parent["type"] if parent else None):
        raise ValueError(
            f"a {type} cannot be placed under a {parent['type'] if parent else 'root'}")
    if type in CODE_NAMESPACE:
        check_sibling_name(project, parent_id, name, allow_duplicate=allow_duplicate)
    if parent is not None:
        depth = _depth_of(project, parent_id) + 1
        if depth > MAX_TREE_DEPTH:
            raise ValueError(f"tree depth exceeds {MAX_TREE_DEPTH}")
    now = utcnow()
    if item_id is not None:
        if not str(item_id).strip():
            raise ValueError("item_id must not be empty")
        if get(project, item_id) is not None:
            raise ValueError(f"item already exists: {item_id}")
    else:
        item_id = new_id()
    if ordinal is None:
        ordinal = _next_ordinal(project, parent_id)
    hier = _hierarchical_name(project, parent_id, name)
    if len(hier) > MAX_HIER_CHARS:
        raise ValueError(f"hierarchical path exceeds {MAX_HIER_CHARS} characters")
    project.execute(
        """INSERT INTO items
           (id, type, subtype, parent_id, ordinal, name, description,
            hierarchical_name, system, readonly, aggregate, nickname, code_role,
            color_argb, props, created_at, modified_at, created_by, modified_by)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            item_id, type, subtype, parent_id, ordinal, name, description,
            hier, int(system), int(readonly), int(aggregate), nickname,
            code_role, color_argb, json.dumps(props or {}), now, now,
            created_by, created_by,
        ),
    )
    if commit:
        project.touch()
        if log and not project.readonly:
            row = dict(project.query_one("SELECT * FROM items WHERE id = ?", (item_id,)))
            audit_svc.record_command(
                project, "item.create", event_type="item.created",
                item_id=item_id, user_id=created_by,
                detail={"type": type, "subtype": subtype, "name": name,
                        "parent_id": parent_id},
                forward={"op": "insert_rows", "table": "items", "rows": [row]},
                inverse={"op": "delete_rows", "table": "items",
                         "where": {"id": item_id}},
            )
        project.commit()
    return require(project, item_id)


def _select_items(project: Project, ids: list[str]) -> list[dict[str, Any]]:
    if not ids:
        return []
    ph = ",".join("?" for _ in ids)
    return [dict(r) for r in project.query(
        f"SELECT * FROM items WHERE id IN ({ph})", ids)]


def rename(project: Project, item_id: str, new_name: str) -> dict[str, Any]:
    item = require(project, item_id)
    if item["type"] in CODE_NAMESPACE:
        new_name = normalize_name(new_name, kind=item["type"])
        check_sibling_name(project, item["parent_id"], new_name,
                           exclude_id=item_id)
    else:
        if not new_name or not new_name.strip():
            raise ValueError("item name must not be empty")
        if "/" in new_name or "\\" in new_name:
            raise ValueError("item name must not contain '/' or '\\'")
    if item["readonly"] or item["system"]:
        raise PermissionError("item is read-only")
    parent = get(project, item["parent_id"]) if item["parent_id"] else None
    prefix = (parent["hierarchical_name"] or parent["name"]) if parent else ""
    new_hier = f"{prefix}\\{new_name}" if prefix else new_name
    if len(new_hier) > MAX_HIER_CHARS:
        raise ValueError(f"hierarchical path exceeds {MAX_HIER_CHARS} characters")
    ids = subtree_ids(project, item_id)
    before = _select_items(project, ids)
    project.execute(
        "UPDATE items SET name = ?, modified_at = ? WHERE id = ?",
        (new_name, utcnow(), item_id),
    )
    _refresh_descendant_paths(project, item_id)
    project.touch()
    after = _select_items(project, ids)
    audit_svc.record_command(
        project, "item.rename", event_type="item.renamed", item_id=item_id,
        detail={"from": item["name"], "to": new_name},
        forward={"op": "restore_rows", "table": "items", "rows": after},
        inverse={"op": "restore_rows", "table": "items", "rows": before},
    )
    project.commit()
    return require(project, item_id)


def move(project: Project, item_id: str, new_parent_id: str | None,
         ordinal: int | None = None) -> dict[str, Any]:
    item = require(project, item_id)
    if item["system"]:
        raise PermissionError("system item cannot be moved")
    if item["readonly"]:
        raise PermissionError("item is read-only")
    parent = None
    if new_parent_id is not None:
        parent = require(project, new_parent_id)
        # refuse moving into itself or a descendant
        cursor: str | None = new_parent_id
        while cursor is not None:
            if cursor == item_id:
                raise ValueError("cannot move an item into itself or its descendant")
            prow = get(project, cursor)
            cursor = prow["parent_id"] if prow else None
        if not _parent_allows(item["type"], parent["type"]):
            raise ValueError(
                f"a {item['type']} cannot be placed under a {parent['type']}")
        if parent["type"] == ItemType.CODE and item["type"] == ItemType.FOLDER:
            raise ValueError("a folder cannot be placed under a code")
    elif item["type"] == ItemType.FOLDER:
        pass
    if item["type"] in CODE_NAMESPACE:
        check_sibling_name(project, new_parent_id, item["name"],
                           exclude_id=item_id)
        depth_after = _depth_of(project, new_parent_id) + _subtree_max_depth(
            project, item_id)
        if depth_after > MAX_TREE_DEPTH:
            raise ValueError(f"tree depth exceeds {MAX_TREE_DEPTH}")
        prefix = (parent["hierarchical_name"] or parent["name"]) if parent else ""
        max_name = item["hierarchical_name"].split("\\")[-1]
        # Reject moves whose longest descendant path would exceed the cap.
        hier = f"{prefix}\\{item['name']}" if prefix else item["name"]
        if len(hier) + (_subtree_max_depth(project, item_id) - 1) * 2 > MAX_HIER_CHARS:
            raise ValueError(
                f"hierarchical path exceeds {MAX_HIER_CHARS} characters")
    if ordinal is None:
        ordinal = _next_ordinal(project, new_parent_id)
    ids = subtree_ids(project, item_id)
    before = _select_items(project, ids)
    project.execute(
        "UPDATE items SET parent_id = ?, ordinal = ?, modified_at = ? WHERE id = ?",
        (new_parent_id, ordinal, utcnow(), item_id),
    )
    _refresh_descendant_paths(project, item_id)
    project.touch()
    after = _select_items(project, ids)
    audit_svc.record_command(
        project, "item.move", event_type="item.moved", item_id=item_id,
        detail={"from_parent": item["parent_id"], "to_parent": new_parent_id},
        forward={"op": "restore_rows", "table": "items", "rows": after},
        inverse={"op": "restore_rows", "table": "items", "rows": before},
    )
    project.commit()
    return require(project, item_id)


def _refresh_descendant_paths(project: Project, item_id: str) -> None:
    """Recompute hierarchical_name for *item_id* and all its descendants."""
    root = require(project, item_id)
    parent = get(project, root["parent_id"]) if root["parent_id"] else None
    prefix = (parent["hierarchical_name"] or parent["name"]) if parent else ""
    root_hier = f"{prefix}\\{root['name']}" if prefix else root["name"]
    if root["hierarchical_name"] != root_hier:
        project.execute("UPDATE items SET hierarchical_name = ? WHERE id = ?",
                        (root_hier, item_id))
    _refresh_subtree(project, item_id, root_hier)


def _refresh_subtree(project: Project, item_id: str, root_hier: str) -> None:
    levels: list[list[dict[str, Any]]] = []
    next_ids = [item_id]
    mapping = {item_id: root_hier}
    while next_ids:
        placeholders = ",".join("?" for _ in next_ids)
        kids = [
            _dict(r)
            for r in project.query(
                f"SELECT * FROM items WHERE parent_id IN ({placeholders}) ORDER BY ordinal",
                next_ids,
            )
        ]
        if not kids:
            break
        levels.append(kids)
        next_ids = []
        for k in kids:
            ph = mapping.get(k["parent_id"])
            if ph is None:
                continue
            new_hier = f"{ph}\\{k['name']}"
            if k["hierarchical_name"] != new_hier:
                project.execute(
                    "UPDATE items SET hierarchical_name = ? WHERE id = ?",
                    (new_hier, k["id"]),
                )
            mapping[k["id"]] = new_hier
            next_ids.append(k["id"])



_TEMP_ID_SEQ = count(1)


@contextmanager
def _temp_id_set(project: Project, ids: list[Any]):
    """Connection-local temporary ID table (parameter-limit safe)."""
    name = f"_qualix_tmp_ids_{next(_TEMP_ID_SEQ)}"
    conn = project.conn
    conn.execute(
        f'CREATE TEMP TABLE "{name}" (id TEXT PRIMARY KEY) WITHOUT ROWID')
    try:
        if ids:
            conn.executemany(
                f'INSERT OR IGNORE INTO "{name}"(id) VALUES (?)',
                ((str(v),) for v in ids))
        yield f'"{name}"'
    finally:
        try:
            conn.execute(f'DROP TABLE IF EXISTS temp."{name}"')
        except Exception:
            pass

def _delete_snapshot(project: Project, ids: list[str]) -> list[dict[str, Any]]:
    """Capture every row that deleting *ids* will remove (for undo)."""
    if not ids:
        return []
    snapshots: list[tuple[str, list[dict[str, Any]]]] = []

    def snap(table: str, where: str) -> None:
        rows = [audit_svc.strip_blob_columns(table, dict(r))
                for r in project.query(
                    f"SELECT * FROM {table} WHERE {where}")]
        if rows:
            snapshots.append((table, rows))

    with _temp_id_set(project, ids) as ids_t:
        regions = [r["id"] for r in project.query(
            f"SELECT id FROM regions WHERE source_id IN (SELECT id FROM {ids_t})")]
        attributes = [r["id"] for r in project.query(
            f"SELECT id FROM attributes WHERE classification_id IN "
            f"(SELECT id FROM {ids_t})")]
        suggestion_ids = [r["id"] for r in project.query(
            f"SELECT id FROM ai_suggestions WHERE source_id IN "
            f"(SELECT id FROM {ids_t})")]
        with _temp_id_set(project, attributes) as attrs_t, \
                _temp_id_set(project, suggestion_ids) as sugg_t:
            snap("items", f"id IN (SELECT id FROM {ids_t})")
            # Consent links cascade-delete with source items; keeping them in
            # the undo snapshot preserves consent coverage if deletion is undone.
            snap("source_consents",
                 f"source_id IN (SELECT id FROM {ids_t})")
            snap("ai_suggestions",
                 f"source_id IN (SELECT id FROM {ids_t})")
            snap("ai_grounding_checks",
                 f"suggestion_id IN (SELECT id FROM {sugg_t})")
            snap("sources", f"item_id IN (SELECT id FROM {ids_t})")
            snap("datasets", f"source_id IN (SELECT id FROM {ids_t})")
            snap("regions", f"source_id IN (SELECT id FROM {ids_t})")
            snap("coding_references",
                 f"source_id IN (SELECT id FROM {ids_t}) "
                 f"OR code_id IN (SELECT id FROM {ids_t})")
            snap("annotations", f"item_id IN (SELECT id FROM {ids_t})")
            snap("links",
                 f"from_item_id IN (SELECT id FROM {ids_t}) "
                 f"OR to_item_id IN (SELECT id FROM {ids_t})")
            snap("case_source_links",
                 f"case_id IN (SELECT id FROM {ids_t}) "
                 f"OR source_id IN (SELECT id FROM {ids_t})")
            snap("consent_cases", f"case_id IN (SELECT id FROM {ids_t})")
            snap("code_recent", f"code_id IN (SELECT id FROM {ids_t})")
            snap("code_favorites", f"code_id IN (SELECT id FROM {ids_t})")
            snap("code_shortcuts", f"code_id IN (SELECT id FROM {ids_t})")
            snap("attributes",
                 f"classification_id IN (SELECT id FROM {ids_t})")
            # Options must be restored before attribute_values (option_id FK).
            snap("attribute_options",
                 f"attribute_id IN (SELECT id FROM {attrs_t})")
            snap("dataset_inferred_options",
                 f"attribute_id IN (SELECT id FROM {attrs_t})")
            snap("classifications_members",
                 f"classification_id IN (SELECT id FROM {ids_t}) "
                 f"OR item_id IN (SELECT id FROM {ids_t})")
            snap("attribute_values",
                 f"item_id IN (SELECT id FROM {ids_t}) "
                 f"OR attribute_id IN (SELECT id FROM {attrs_t})")
            # Rows and original payloads cascade-delete with a dataset anchor;
            # surviving rows that merely lose a case/attribute/source FK are
            # handled by _fk_modified_snapshots.
            snap("dataset_columns",
                 f"dataset_id IN (SELECT id FROM {ids_t})")
            snap("dataset_rows",
                 f"dataset_id IN (SELECT id FROM {ids_t})")
            snap("dataset_row_payloads",
                 f"dataset_id IN (SELECT id FROM {ids_t})")
            snap("sets", f"item_id IN (SELECT id FROM {ids_t})")
            snap("set_members",
                 f"set_id IN (SELECT id FROM {ids_t}) "
                 f"OR item_id IN (SELECT id FROM {ids_t})")
            snap("queries", f"item_id IN (SELECT id FROM {ids_t})")
            snap("query_results", f"item_id IN (SELECT id FROM {ids_t})")
            snap("matrices", f"item_id IN (SELECT id FROM {ids_t})")
            snap("framework_matrices",
                 f"item_id IN (SELECT id FROM {ids_t})")
            snap("framework_summaries",
                 f"row_item_id IN (SELECT id FROM {ids_t}) "
                 f"OR col_item_id IN (SELECT id FROM {ids_t})")
            snap("framework_summary_links",
                 f"row_item_id IN (SELECT id FROM {ids_t}) "
                 f"OR col_item_id IN (SELECT id FROM {ids_t}) "
                 f"OR source_id IN (SELECT id FROM {ids_t})")
            snap("models", f"item_id IN (SELECT id FROM {ids_t})")
            snap("reports", f"item_id IN (SELECT id FROM {ids_t})")
            snap("source_fts", f"item_id IN (SELECT id FROM {ids_t})")

    ops: list[dict[str, Any]] = []
    ai_suggestion_rows: list[dict[str, Any]] | None = None
    for table, rows in snapshots:
        if table == "items":
            rows.sort(key=lambda r: (r.get("hierarchical_name") or "").count("\\"))
        if table == "ai_suggestions":
            # Break the circular FK (suggestions <-> coding_references): insert
            # suggestions first with coding_reference_id NULL, then relink after
            # coding_references have been restored.
            ai_suggestion_rows = rows
            rows = [{**r, "coding_reference_id": None} for r in rows]
        ops.append({"op": "insert_rows", "table": table, "rows": rows})
    if ai_suggestion_rows:
        ops.append({"op": "restore_rows", "table": "ai_suggestions",
                    "rows": ai_suggestion_rows})
    return ops

def _fk_modified_snapshots(project: Project, ids: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Rows outside the deleted subtree that FK ON DELETE SET NULL will alter."""
    restore_ops: list[dict[str, Any]] = []
    forward_ops: list[dict[str, Any]] = []
    if not ids:
        return restore_ops, forward_ops
    with _temp_id_set(project, ids) as ids_t:
        region_ids = [r["id"] for r in project.query(
            f"SELECT id FROM regions WHERE source_id IN (SELECT id FROM {ids_t})")]
        attribute_ids = [r["id"] for r in project.query(
            f"SELECT id FROM attributes WHERE classification_id IN "
            f"(SELECT id FROM {ids_t})")]
        with _temp_id_set(project, region_ids) as reg_t, \
                _temp_id_set(project, attribute_ids) as attrs_t:
            # Links on external items whose type or region_ref points into the
            # deleted subtree.
            link_rows = [dict(r) for r in project.query(
                f"SELECT * FROM links WHERE (type_item_id IN (SELECT id FROM {ids_t}) "
                f"OR from_region_id IN (SELECT id FROM {reg_t}) "
                f"OR to_region_id IN (SELECT id FROM {reg_t})) "
                f"AND from_item_id NOT IN (SELECT id FROM {ids_t}) "
                f"AND to_item_id NOT IN (SELECT id FROM {ids_t})")]
            if link_rows:
                restore_ops.append({"op": "restore_rows", "table": "links",
                                    "key": "id", "rows": link_rows})
                groups: dict[tuple[str, ...], list[str]] = {}
                for row in link_rows:
                    fields = []
                    if row.get("type_item_id") in ids:
                        fields.append("type_item_id")
                    if region_ids and row.get("from_region_id") in region_ids:
                        fields.append("from_region_id")
                    if region_ids and row.get("to_region_id") in region_ids:
                        fields.append("to_region_id")
                    if fields:
                        groups.setdefault(tuple(fields), []).append(row["id"])
                for fields, row_ids in groups.items():
                    forward_ops.append({
                        "op": "update_rows", "table": "links",
                        "values": {f: None for f in fields},
                        "where": {"id": row_ids},
                    })

            ann_rows = [dict(r) for r in project.query(
                f"SELECT * FROM annotations "
                f"WHERE region_id IN (SELECT id FROM {reg_t}) "
                f"AND item_id NOT IN (SELECT id FROM {ids_t})")]
            if ann_rows:
                restore_ops.append({"op": "restore_rows", "table": "annotations",
                                    "key": "id", "rows": ann_rows})
                forward_ops.append({
                    "op": "update_rows", "table": "annotations",
                    "values": {"region_id": None},
                    "where": {"id": [r["id"] for r in ann_rows]},
                })

            # Preserve original semantics: value_item_id in deleted items, and
            # when attribute_ids exist exclude surviving attributes' own rows.
            if attribute_ids:
                av_rows = [dict(r) for r in project.query(
                    f"SELECT * FROM attribute_values "
                    f"WHERE value_item_id IN (SELECT id FROM {ids_t}) "
                    f"AND attribute_id NOT IN (SELECT id FROM {attrs_t}) "
                    f"AND item_id NOT IN (SELECT id FROM {ids_t})")]
            else:
                av_rows = [dict(r) for r in project.query(
                    f"SELECT * FROM attribute_values "
                    f"WHERE value_item_id IN (SELECT id FROM {ids_t}) "
                    f"AND item_id NOT IN (SELECT id FROM {ids_t})")]
            if av_rows:
                restore_ops.append({"op": "restore_rows", "table": "attribute_values",
                                    "key": "id", "rows": av_rows})
                forward_ops.append({
                    "op": "update_rows", "table": "attribute_values",
                    "values": {"value_item_id": None},
                    "where": {"id": [r["id"] for r in av_rows]},
                })

            option_ids = [r["id"] for r in project.query(
                f"SELECT id FROM attribute_options "
                f"WHERE attribute_id IN (SELECT id FROM {attrs_t})")]
            with _temp_id_set(project, option_ids) as opt_t:
                av_opt_rows = [dict(r) for r in project.query(
                    f"SELECT * FROM attribute_values "
                    f"WHERE option_id IN (SELECT id FROM {opt_t}) "
                    f"AND item_id NOT IN (SELECT id FROM {ids_t}) "
                    f"AND attribute_id NOT IN (SELECT id FROM {attrs_t})")]
                if av_opt_rows:
                    restore_ops.append({
                        "op": "restore_rows", "table": "attribute_values",
                        "key": "id", "rows": av_opt_rows})
                    forward_ops.append({
                        "op": "update_rows", "table": "attribute_values",
                        "values": {"option_id": None},
                        "where": {"id": [r["id"] for r in av_opt_rows]},
                    })
            qr_rows = [dict(r) for r in project.query(
                f"SELECT * FROM query_results "
                f"WHERE query_item_id IN (SELECT id FROM {ids_t}) "
                f"AND item_id NOT IN (SELECT id FROM {ids_t})")]
            if qr_rows:
                restore_ops.append({"op": "restore_rows", "table": "query_results",
                                    "key": "item_id", "rows": qr_rows})
                forward_ops.append({
                    "op": "update_rows", "table": "query_results",
                    "values": {"query_item_id": None},
                    "where": {"item_id": [r["item_id"] for r in qr_rows]},
                })

            # AI runs referencing a deleted source are kept with source_id NULL.
            run_rows = [dict(r) for r in project.query(
                f"SELECT * FROM ai_runs "
                f"WHERE source_id IN (SELECT id FROM {ids_t})")]
            if run_rows:
                restore_ops.append({"op": "restore_rows", "table": "ai_runs",
                                    "key": "id", "rows": run_rows})
                forward_ops.append({
                    "op": "update_rows", "table": "ai_runs",
                    "values": {"source_id": None},
                    "where": {"id": [r["id"] for r in run_rows]},
                })

            # Suggestions on external sources whose code_id points into the
            # deleted subtree.
            sug_rows = [dict(r) for r in project.query(
                f"SELECT * FROM ai_suggestions "
                f"WHERE code_id IN (SELECT id FROM {ids_t}) "
                f"AND source_id NOT IN (SELECT id FROM {ids_t})")]
            if sug_rows:
                restore_ops.append({"op": "restore_rows", "table": "ai_suggestions",
                                    "key": "id", "rows": sug_rows})
                forward_ops.append({
                    "op": "update_rows", "table": "ai_suggestions",
                    "values": {"code_id": None},
                    "where": {"id": [r["id"] for r in sug_rows]},
                })

            # Dataset mappings on surviving datasets whose attribute/generated
            # source or case row loses its FK target (ON DELETE SET NULL).
            dcol_rows = [dict(r) for r in project.query(
                f"SELECT * FROM dataset_columns "
                f"WHERE dataset_id NOT IN (SELECT id FROM {ids_t}) "
                f"AND (attribute_id IN (SELECT id FROM {attrs_t}) "
                f"OR source_id IN (SELECT id FROM {ids_t}))")]
            if dcol_rows:
                restore_ops.append({"op": "restore_rows", "table": "dataset_columns",
                                    "key": "id", "rows": dcol_rows})
                for fld in ("attribute_id", "source_id"):
                    matching = [r for r in dcol_rows if r.get(fld) in
                                (set(attribute_ids) if fld == "attribute_id"
                                 else set(ids))]
                    if matching:
                        forward_ops.append({
                            "op": "update_rows", "table": "dataset_columns",
                            "values": {fld: None},
                            "where": {"id": [r["id"] for r in matching]},
                        })
            drow_rows = [dict(r) for r in project.query(
                f"SELECT * FROM dataset_rows "
                f"WHERE dataset_id NOT IN (SELECT id FROM {ids_t}) "
                f"AND (case_id IN (SELECT id FROM {ids_t}) "
                f"OR source_id IN (SELECT id FROM {ids_t}))")]
            if drow_rows:
                restore_ops.append({"op": "restore_rows", "table": "dataset_rows",
                                    "key": ("dataset_id", "row_index"),
                                    "rows": drow_rows})
                for fld in ("case_id", "source_id"):
                    for row in drow_rows:
                        if row.get(fld) in set(ids):
                            forward_ops.append({
                                "op": "update_rows", "table": "dataset_rows",
                                "values": {fld: None},
                                "where": {"dataset_id": row["dataset_id"],
                                          "row_index": row["row_index"]},
                            })
    return restore_ops, forward_ops

def _archive_dataset_provenance(project: Project, ids: list[str],
                                now: str) -> None:
    """Preserve dataset row/column provenance before FK nulling/cascades."""
    if not ids:
        return
    ph = ",".join("?" for _ in ids)
    attr_ids = [r["id"] for r in project.query(
        f"SELECT id FROM attributes WHERE classification_id IN ({ph})", ids)]
    row_conds = [f"dataset_id IN ({ph})", f"case_id IN ({ph})",
                 f"source_id IN ({ph})"]
    for row in project.query(
            "SELECT * FROM dataset_rows WHERE " + " OR ".join(row_conds),
            ids * 3):
        project.execute(
            "INSERT INTO dataset_row_history(dataset_id, row_index, "
            "identifier, case_id, source_id, archived_at) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(dataset_id, row_index) DO UPDATE SET "
            "identifier = CASE WHEN excluded.identifier != '' "
            "THEN excluded.identifier ELSE dataset_row_history.identifier END, "
            "case_id = COALESCE(excluded.case_id, dataset_row_history.case_id), "
            "source_id = COALESCE(excluded.source_id, "
            "dataset_row_history.source_id), "
            "archived_at = excluded.archived_at",
            (row["dataset_id"], row["row_index"], row["identifier"] or "",
             row["case_id"], row["source_id"], now))
    col_conds = [f"dataset_id IN ({ph})", f"source_id IN ({ph})"]
    col_params: list[Any] = list(ids) + list(ids)
    if attr_ids:
        pha = ",".join("?" for _ in attr_ids)
        col_conds.append(f"attribute_id IN ({pha})")
        col_params.extend(attr_ids)
    for col in project.query(
            "SELECT * FROM dataset_columns WHERE " + " OR ".join(col_conds),
            col_params):
        if not col["attribute_id"]:
            continue
        project.execute(
            "INSERT INTO dataset_column_history(dataset_id, attribute_id, "
            "source_id, archived_at) VALUES (?,?,?,?) "
            "ON CONFLICT(dataset_id, attribute_id) DO UPDATE SET "
            "source_id = COALESCE(excluded.source_id, "
            "dataset_column_history.source_id), "
            "archived_at = excluded.archived_at",
            (col["dataset_id"], col["attribute_id"], col["source_id"], now))


def delete(project: Project, item_id: str, *,
           update_autonomy_policy: bool = False,
           user_id: str | None = None,
           extra_forward_ops: list[dict[str, Any]] | None = None,
           extra_inverse_ops: list[dict[str, Any]] | None = None,
           extra_detail: dict[str, Any] | None = None,
           command_type: str = "item.delete",
           event_type: str = "item.deleted",
           reassign_map: dict[str, str] | None = None,
           reassign_labels: dict[str, str] | None = None
           ) -> dict[str, Any]:
    with project.transaction():
        item = require(project, item_id)
        if item["system"]:
            raise PermissionError("system item cannot be deleted")
        if item["type"] == ItemType.CODE and item["readonly"]:
            raise PermissionError("item is read-only")
        ids = subtree_ids(project, item_id)
        if ids:
            ph = ",".join("?" for _ in ids)
            linked = project.query_one(
                f"SELECT 1 FROM source_consents WHERE source_id IN ({ph}) LIMIT 1",
                ids)
            if linked is not None:
                raise PermissionError(
                    "source has linked consent records; withdraw the consent or "
                    "unlink the source before deleting it")
            linked_case = project.query_one(
                f"SELECT 1 FROM consent_cases WHERE case_id IN ({ph}) LIMIT 1",
                ids)
            if linked_case is not None:
                raise PermissionError(
                    "case has linked consent records; withdraw the consent or "
                    "unlink the case before deleting it")
        from . import codebook as codebook_pre
        code_ids = [iid for iid in ids
                    if (get(project, iid) or {}).get("type") == ItemType.CODE]
        policy_result = {"changed": False, "removed": {}, "warnings": []}
        if code_ids:
            policy_result = codebook_pre.cleanup_autonomy_policy(
                project, code_ids, allow=update_autonomy_policy,
                user_id=user_id)
        snapshot_ops = _delete_snapshot(project, ids)
        fk_restore_ops, fk_forward_ops = _fk_modified_snapshots(project, ids)
        placeholders = ",".join("?" for _ in ids)
        now = utcnow()
        _archive_dataset_provenance(project, ids, now)
        # Suggestions on *surviving* sources can lose code_id / coding_reference_id
        # through FK SET NULL / cascade when a code (or its refs) is deleted.
        # They are not deleted with the subtree, so snapshot them separately.
        deleted_ref_ids = [r["id"] for r in project.query(
            f"SELECT id FROM coding_references WHERE source_id IN ({placeholders}) "
            f"OR code_id IN ({placeholders})", ids + ids)]
        # Reference-only summary links pointing at references that will be
        # deleted would fail the link CHECK when ON DELETE SET NULL fires.
        # Remove them explicitly (with undo snapshots) before the delete.
        dangling_links: list[dict[str, Any]] = []
        if deleted_ref_ids:
            phr_d = ",".join("?" for _ in deleted_ref_ids)
            dangling_links = [dict(r) for r in project.query(
                f"SELECT * FROM framework_summary_links "
                f"WHERE (source_id IS NULL OR length_x <= 0) "
                f"AND coding_reference_id IN ({phr_d}) ORDER BY id",
                deleted_ref_ids)]
        snapshot_link_ids = {
            row.get("id")
            for op in snapshot_ops
            if op.get("table") == "framework_summary_links"
            for row in (op.get("rows") or [])
            if isinstance(row, dict)}
        if dangling_links:
            d_ids = [row["id"] for row in dangling_links]
            project.execute(
                f"DELETE FROM framework_summary_links WHERE id IN "
                f"({','.join('?' for _ in d_ids)})", d_ids)
        surviving_before: list[dict[str, Any]] = []
        if deleted_ref_ids:
            phr = ",".join("?" for _ in deleted_ref_ids)
            surviving_before = [dict(r) for r in project.query(
                f"SELECT * FROM ai_suggestions WHERE source_id NOT IN ({placeholders}) "
                f"AND (code_id IN ({placeholders}) OR coding_reference_id IN ({phr}))",
                ids + ids + deleted_ref_ids)]
        else:
            surviving_before = [dict(r) for r in project.query(
                f"SELECT * FROM ai_suggestions WHERE source_id NOT IN ({placeholders}) "
                f"AND code_id IN ({placeholders})", ids + ids)]
        # Collect source ids in the subtree so their FTS rows go too.
        project.execute(
            f"DELETE FROM source_fts WHERE item_id IN ({placeholders})", ids
        )
        for iid in ids:
            if get(project, iid) and get(project, iid)["type"] == ItemType.SOURCE:
                project.execute("DELETE FROM sources WHERE item_id = ?", (iid,))
        project.execute("DELETE FROM items WHERE id = ?", (item_id,))
        # Clean dangling code references from surviving analysis objects
        # (matrices, framework matrices, models) with undo snapshots.  Errors
        # must abort/roll back the delete, never silently leave stale data.
        from . import codebook as codebook_svc
        cleanup_forward, cleanup_inverse, cleanup_summary = \
            codebook_svc.cleanup_dependents(
                project, list(ids), now=now,
                reassign_map=reassign_map,
                reassign_labels=reassign_labels)
        surviving_after: list[dict[str, Any]] = []
        stale_events: list[dict[str, Any]] = []
        for before in surviving_before:
            affected = (
                before.get("status") in ("suggested", "confirmed", "disputed")
                or before.get("coding_reference_id") in deleted_ref_ids
            )
            if not affected:
                continue
            new_status = ("rejected" if before.get("status") == "rejected"
                          else "stale")
            project.execute(
                "UPDATE ai_suggestions SET status = ?, coding_reference_id = NULL, "
                "updated_at = ? WHERE id = ?",
                (new_status, now, before["id"]))
            if new_status == "stale":
                stale_events.append({
                    "suggestion_id": before["id"],
                    "reason": ("code_deleted: code or coding reference deleted; "
                               "review required"),
                    "preserved_decision": {
                        "decided_by": before.get("decided_by"),
                        "decided_at": before.get("decided_at"),
                        "decision_note": before.get("decision_note"),
                    },
                })
        if surviving_before:
            sb_ids = [r["id"] for r in surviving_before]
            phs = ",".join("?" for _ in sb_ids)
            surviving_after = [dict(r) for r in project.query(
                f"SELECT * FROM ai_suggestions WHERE id IN ({phs})", sb_ids)]
        from . import ai_chat as ai_chat_svc
        chat_scrub = ai_chat_svc.scrub_sources(project, ids)
        project.touch()
        for ev in stale_events:
            audit_svc.record_event(
                project, "ai.suggestion_stale", item_id=item_id, detail=ev)
        forward_ops: list[dict[str, Any]] = []
        if dangling_links:
            forward_ops.append({
                "op": "delete_rows", "table": "framework_summary_links",
                "where": {"id": [row["id"] for row in dangling_links]}})
        # Replay code reassignment/cleanup before deleting the item so
        # reassigned references are moved off the deleted code first and the
        # item cascade cannot drop them (or trip link FKs).
        forward_ops.extend(fk_forward_ops)
        forward_ops.extend(cleanup_forward)
        forward_ops.extend(extra_forward_ops or [])
        forward_ops.extend([
            {"op": "delete_rows", "table": "source_fts",
             "where": {"item_id": ids}},
            {"op": "delete_rows", "table": "items", "where": {"id": item_id}},
        ])
        if surviving_after:
            forward_ops.append({
                "op": "restore_rows", "table": "ai_suggestions",
                "rows": surviving_after,
            })
        inverse_ops: list[dict[str, Any]] = [*snapshot_ops, *fk_restore_ops]
        restored_dangling = [row for row in dangling_links
                             if row["id"] not in snapshot_link_ids]
        if restored_dangling:
            inverse_ops.append({
                "op": "insert_rows", "table": "framework_summary_links",
                "rows": restored_dangling})
        if surviving_before:
            inverse_ops.append({
                "op": "restore_rows", "table": "ai_suggestions",
                "rows": surviving_before,
            })
        inverse_ops.extend(cleanup_inverse)
        inverse_ops.extend(extra_inverse_ops or [])
        detail: dict[str, Any] = {
            "type": item["type"], "name": item["name"],
            "subtree_size": len(ids),
            "stale_ai_suggestions": len(stale_events),
            "chat_provenance_scrubbed": chat_scrub,
            "dependents_cleaned": cleanup_summary,
        }
        warnings = list(policy_result.get("warnings") or [])
        if policy_result.get("changed"):
            detail["ai_autonomy_cleaned"] = policy_result.get("removed") or {}
            warnings.extend(policy_result.get("warnings") or [])
        if extra_detail:
            detail.update(extra_detail)
        if warnings:
            detail["warnings"] = sorted(set(warnings))
        audit_svc.record_command(
            project, command_type, event_type=event_type, item_id=item_id,
            detail=detail,
            forward={"ops": forward_ops},
            inverse={"ops": inverse_ops},
        )
        if policy_result.get("changed"):
            audit_svc.record_event(
                project, "ai.autonomy.changed", item_id=item_id,
                detail={"reason": "code_deleted",
                        "removed": policy_result.get("removed") or {},
                        "warnings": policy_result.get("warnings") or []})
        project.commit()
        return {
            "deleted": True,
            "deleted_ids": ids,
            "detail": detail,
            "warnings": warnings,
            "dependents_cleaned": cleanup_summary,
            "ai_autonomy_cleaned": policy_result.get("removed") or {},
        }


def children(project: Project, parent_id: str | None = None,
             type: str | None = None) -> list[dict[str, Any]]:
    if parent_id is None:
        sql = "SELECT * FROM items WHERE parent_id IS NULL"
        params: list[Any] = []
    else:
        sql = "SELECT * FROM items WHERE parent_id = ?"
        params = [parent_id]
    if type is not None:
        sql += " AND type = ?"
        params.append(type)
    sql += " ORDER BY ordinal, name"
    return [_dict(r) for r in project.query(sql, params)]


def list_by_type(project: Project, type: str) -> list[dict[str, Any]]:
    return [
        _dict(r)
        for r in project.query(
            "SELECT * FROM items WHERE type = ? ORDER BY hierarchical_name", (type,)
        )
    ]


def all_items(project: Project) -> list[dict[str, Any]]:
    return [_dict(r) for r in project.query("SELECT * FROM items ORDER BY hierarchical_name")]


def find_by_path(project: Project, path: str) -> dict[str, Any] | None:
    norm = path.replace("/", "\\").strip("\\")
    row = project.query_one(
        "SELECT * FROM items WHERE hierarchical_name = ?", (norm,)
    )
    if row is not None:
        return _dict(row)
    # Fall back to walking from root (handles duplicates).
    parent_id: str | None = None
    current: dict[str, Any] | None = None
    for part in norm.split("\\"):
        matches = [
            c for c in children(project, parent_id) if c["name"] == part
        ]
        if not matches:
            return None
        current = matches[0]
        parent_id = current["id"]
    return current


def subtree_ids(project: Project, item_id: str, include_self: bool = True) -> list[str]:
    rows = project.query(
        """WITH RECURSIVE sub(id) AS (
               SELECT id FROM items WHERE id = ?
               UNION ALL
               SELECT i.id FROM items i JOIN sub s ON i.parent_id = s.id
           ) SELECT id FROM sub""",
        (item_id,),
    )
    ids = [r["id"] for r in rows]
    if not include_self:
        ids = [i for i in ids if i != item_id]
    return ids
