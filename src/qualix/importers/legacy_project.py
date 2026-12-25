"""Import a legacy desktop QDA project export (JSON produced by a read-only
bridge that reads an attached local project database).

The bridge script runs on Windows and writes JSON; this module turns that JSON
into a qualix SQLite project.  It is the basis for the compatibility / parity
tests (``tests/test_parity.py``) and for migrating existing projects into
qualix.

Mapped entities: folders, sources/memos, codes (nested), coding references,
compound regions, cases, classifications/attributes/values, relationships,
see-also links, annotations, static/dynamic sets, queries, matrices,
framework matrices, models and reports.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any

from ..constants import AICoder, ItemType, QueryType
from ..db import Project, new_id, utcnow
from ..namecodec import decode_text
from .nvp_attributes import (native_attribute_type, parse_properties_xml,
                             typed_value_fields)
from .nvp_datasets import (DatasetSpanError, complete_entries,
                           dataset_source_id, materialize_dataset,
                           prepare_dataset, resolve_cell_span)

# Legacy object type id -> (qualix item type, subtype)
TYPE_MAP: dict[int, tuple[str, str | None]] = {
    0: (ItemType.FOLDER, None),
    1: (ItemType.SET, "static"),
    2: (ItemType.SOURCE, "text"),
    3: (ItemType.MEMO, "text"),
    4: (ItemType.SOURCE, "external"),
    16: (ItemType.CODE, None),
    17: (ItemType.MATRIX, "coding"),
    18: (ItemType.RELATIONSHIP, None),
    19: (ItemType.RELATIONSHIP_TYPE, None),
    20: (ItemType.ATTRIBUTE, None),
    22: (ItemType.QUERY, QueryType.TEXT_SEARCH),
    23: (ItemType.QUERY, QueryType.CODING),
    24: (ItemType.QUERY, QueryType.MATRIX_CODING),
    25: (ItemType.QUERY, QueryType.COMPOUND),
    29: (ItemType.QUERY, QueryType.WORD_FREQUENCY),
    31: (ItemType.SOURCE, "audio"),
    32: (ItemType.SOURCE, "video"),
    33: (ItemType.SOURCE, "picture"),
    34: (ItemType.SOURCE, "pdf"),
    39: (ItemType.QUERY, QueryType.CODING_COMPARISON),
    48: (ItemType.SOURCE, "dataset"),
    50: (ItemType.SET, "dynamic"),
    51: (ItemType.CLASSIFICATION, "file"),
    52: (ItemType.CLASSIFICATION, "case"),
    53: (ItemType.QUERY, QueryType.GROUP),
    55: (ItemType.REPORT, "extract"),
    56: (ItemType.REPORT, "formatted"),
    57: (ItemType.FRAMEWORK_MATRIX, None),
    62: (ItemType.CASE, None),
    63: (ItemType.MODEL, "project"),
    64: (ItemType.MODEL, "concept"),
    65: (ItemType.MODEL, "mindmap"),
    66: (ItemType.CODE, "sentiment"),
    67: (ItemType.QUERY, QueryType.CROSSTAB),
    68: (ItemType.MATRIX, "crosstab"),
}

REF_TYPE_MAP = {0: "coding", 1: "stream", 2: "image", 3: "entire", 4: "rows"}


def _dec(value: Any) -> str:
    if value is None:
        return ""
    s = str(value)
    if not s:
        return s
    try:
        return decode_text(s)
    except ValueError:
        return s


def _ts(value: Any) -> str:
    if not value:
        return utcnow()
    s = str(value)
    # 2010-05-27T11:03:08 -> keep ISO-ish; our code only compares/sorts text
    if s.endswith("Z") or "+" in s[10:] or s.endswith("+00:00"):
        return s
    if len(s) >= 19 and s[10] == "T":
        return s[:19] + "Z"
    return s


def _guid(value: Any) -> str:
    if not value:
        return new_id()
    return str(value).strip("{}").lower()


def _parse_stop_words(xml: str | None) -> list[str]:
    if not xml:
        return []
    words = re.findall(r"<Word>(.*?)</Word>", xml)
    out = []
    for w in words:
        w = (w.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
             .replace("&quot;", '"').replace("&apos;", "'"))
        out.append(w)
    return out


_SNAPSHOT_KEYS: list[tuple[str, tuple[str, ...]]] = [
    ("project", ("id",)),
    ("users", ("id",)),
    ("items", ("id",)),
    ("sources", ("item_id",)),
    ("source_fts", ("item_id",)),
    ("regions", ("id",)),
    ("coding_references", ("id",)),
    ("attributes", ("id",)),
    ("attribute_values", ("id",)),
    ("classifications_members", ("classification_id", "item_id")),
    ("links", ("id",)),
    ("annotations", ("id",)),
    ("sets", ("item_id",)),
    ("set_members", ("set_id", "item_id")),
    ("queries", ("item_id",)),
    ("matrices", ("item_id",)),
    ("framework_matrices", ("item_id",)),
    ("datasets", ("source_id",)),
    ("dataset_columns", ("id",)),
    ("dataset_rows", ("dataset_id", "row_index")),
    ("dataset_row_payloads", ("dataset_id", "row_index")),
    ("dataset_value_tracking", ("dataset_id",)),
    ("dataset_inferred_options", ("attribute_id", "label")),
    ("dataset_row_attributes", ("dataset_id", "row_index", "attribute_id",
                                "value_id")),
]


def _snapshot_legacy_tables(project: Project) -> dict[str, dict[tuple, dict]]:
    out: dict[str, dict[tuple, dict]] = {}
    for table, keys in _SNAPSHOT_KEYS:
        rows = [dict(r) for r in project.query(f"SELECT * FROM {table}")]
        if table == "items":
            rows.sort(key=lambda r: str(r.get("hierarchical_name") or "").count("\\"))
        out[table] = {tuple(row[k] for k in keys): row for row in rows}
    return out


def _legacy_journal_ops(
    project: Project,
    before: dict[str, dict[tuple, dict]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build reversible row-diff ops for one legacy import command.

    The post-import state is streamed table by table instead of materializing
    a second full snapshot mapping; this substantially lowers peak memory for
    large imports while producing the same dependency-ordered operations.
    """
    keys_by_table = dict(_SNAPSHOT_KEYS)
    order = [table for table, _ in _SNAPSHOT_KEYS]

    def delete_ops(table: str, rows: list[dict]) -> list[dict[str, Any]]:
        if not rows:
            return []
        keys = keys_by_table[table]
        if len(keys) == 1:
            col = keys[0]
            vals = [row[col] for row in rows]
            return [
                {"op": "delete_rows", "table": table,
                 "where": {col: vals[i:i + 500]}}
                for i in range(0, len(vals), 500)
            ]
        return [
            {"op": "delete_rows", "table": table,
             "where": {k: row[k] for k in keys}}
            for row in rows
        ]

    def insert_ops(table: str, rows: list[dict]) -> list[dict[str, Any]]:
        if not rows:
            return []
        return [{"op": "insert_rows", "table": table, "rows": rows}]

    def restore_ops(table: str, rows: list[dict]) -> list[dict[str, Any]]:
        if not rows:
            return []
        keys = keys_by_table[table]
        if len(keys) == 1 and table != "source_fts":
            col = keys[0]
            return [{"op": "restore_rows", "table": table, "key": col,
                     "rows": rows}]
        if len(keys) == 1:
            col = keys[0]
            return [{"op": "replace_rows", "table": table,
                     "where": {col: row[col]}, "rows": [row]} for row in rows]
        return [
            {"op": "replace_rows", "table": table,
             "where": {k: row[k] for k in keys}, "rows": [row]}
            for row in rows
        ]

    delete_removed: dict[str, list[dict[str, Any]]] = {}
    delete_added: dict[str, list[dict[str, Any]]] = {}
    insert_added: dict[str, list[dict[str, Any]]] = {}
    insert_removed: dict[str, list[dict[str, Any]]] = {}
    restore_after: dict[str, list[dict[str, Any]]] = {}
    restore_before: dict[str, list[dict[str, Any]]] = {}
    for table, keys in _SNAPSHOT_KEYS:
        before_table = before.pop(table, {})
        rows = [dict(r) for r in project.query(f"SELECT * FROM {table}")]
        if table == "items":
            rows.sort(key=lambda r: str(r.get("hierarchical_name") or "").count("\\"))
        added: list[dict] = []
        mod_before: list[dict] = []
        mod_after: list[dict] = []
        seen: set[tuple] = set()
        for row in rows:
            key = tuple(row[k] for k in keys)
            seen.add(key)
            old = before_table.get(key)
            if old is None:
                added.append(row)
            elif old != row:
                mod_before.append(old)
                mod_after.append(row)
        removed = [row for key, row in before_table.items() if key not in seen]
        delete_removed[table] = delete_ops(table, removed)
        delete_added[table] = delete_ops(table, added)
        insert_added[table] = insert_ops(table, added)
        insert_removed[table] = insert_ops(table, removed)
        restore_after[table] = restore_ops(table, mod_after)
        restore_before[table] = restore_ops(table, mod_before)
        del rows, added, removed, mod_before, mod_after, before_table, seen
    forward: list[dict[str, Any]] = []
    for table in reversed(order):
        forward.extend(delete_removed[table])
    for table in order:
        forward.extend(insert_added[table])
    for table in order:
        forward.extend(restore_after[table])
    inverse: list[dict[str, Any]] = []
    for table in reversed(order):
        inverse.extend(delete_added[table])
    for table in order:
        inverse.extend(insert_removed[table])
    for table in order:
        inverse.extend(restore_before[table])
    return forward, inverse

def import_legacy_export(project: Project, payload: dict[str, Any], *,
                         media_dir: Path | None = None) -> dict[str, Any]:
    """Atomically import *payload* (legacy export JSON) into *project*.

    Captures a reversible row diff and records one compound ``legacy.import``
    undo command so a bulk import never sits beneath unrelated commands on the
    undo stack.  When *media_dir* is supplied, validated native media files
    referenced by ``payload["media"]`` are streamed into ``source_blobs``.
    """
    with project.transaction():
        before = _snapshot_legacy_tables(project)
        report = _import_legacy_export_impl(project, payload, media_dir=media_dir)
        forward_ops, inverse_ops = _legacy_journal_ops(project, before)
        del before
        from ..services import audit as audit_svc

        audit_svc.record_command(
            project, "legacy.import", event_type="legacy.imported",
            detail={"counts": report},
            forward={"ops": forward_ops}, inverse={"ops": inverse_ops},
        )
        project.touch()
        return report


def _import_legacy_export_impl(project: Project, payload: dict[str, Any], *,
                                media_dir: Path | None = None) -> dict[str, Any]:
    """Import *payload* (legacy export JSON) into *project*."""
    report: dict[str, Any] = {
        "items": 0, "sources": 0, "memos": 0, "codes": 0,
        "coding_references": 0, "regions": 0, "cases": 0,
        "classifications": 0, "attributes": 0, "attribute_values": 0,
        "relationships": 0, "links": 0, "annotations": 0, "sets": 0,
        "set_members": 0, "queries": 0, "matrices": 0, "skipped_items": 0,
        "hierarchy_mismatches": 0, "unmapped_roles": {},
        "skipped_references": 0, "skipped_reference_reasons": {},
        "datasets_created": 0, "dataset_rows": 0, "dataset_columns": 0,
        "dataset_codable_columns": 0, "dataset_classifying_columns": 0,
        "dataset_response_sources": 0, "dataset_cell_regions": 0,
        "dataset_cases_matched": 0, "dataset_cases_unmatched_rows": 0,
        "dataset_duplicate_identifiers": 0,
        "dataset_direct_attribute_matches": 0,
        "dataset_cell_references": 0, "dataset_whole_column_references": 0,
        "dataset_span_adjusted": 0, "dataset_row_payloads": 0,
        "dataset_row_attributes": 0,
        "attributes_typed": 0, "attributes_fallback_typed": 0,
        "attribute_type_diagnostics": {},
        "dataset_span_adjustments": {},
        "duplicate_references": 0,
        "dataset_diagnostics": [],
        "media_extracted": 0, "media_bytes": 0, "media_deduped": 0,
        "media_skipped": 0, "media_by_type": {}, "media_skip_reasons": {},
        "media_duplicate_entries_ignored": 0, "media_invalid_entries": 0,
        "media_diagnostics": [], "media_diagnostics_truncated": 0,
    }

    # ---- project metadata -------------------------------------------------
    proj_rows = payload.get("project") or []
    if proj_rows:
        p = proj_rows[0]
        if any(str(p.get(key) or "").strip()
               for key in ("ReadPassword", "WritePassword")):
            raise ValueError(
                "password-protected native projects are not supported; remove "
                "the password in the vendor application or export QDPX/QDC")
        title = _dec(p.get("Title")) or project.info().get("title") or "Imported"
        desc = _dec(p.get("Description"))
        project.execute(
            "UPDATE project SET title = ?, description = ?, modified_at = ?",
            (title[:2048], desc[:2048], utcnow()),
        )
        stop = _parse_stop_words(p.get("StopWords"))
        if stop:
            project.update_settings(stop_words=stop)

    # ---- users ------------------------------------------------------------
    user_ids: set[str] = set()
    user_remap: dict[str, str] = {}
    for u in payload.get("users") or []:
        original_uid = _guid(u.get("Id"))
        uid = original_uid
        if uid == AICoder.ID:
            uid = new_id()
            user_remap[original_uid] = uid
        user_ids.add(uid)
        if project.query_one("SELECT 1 FROM users WHERE id = ?", (uid,)):
            continue
        project.execute(
            """INSERT INTO users(id, name, initials, account_name, color_argb, created_at)
               VALUES (?,?,?,?,?,?)""",
            (uid, _dec(u.get("Name")) or "User", u.get("Initials") or "",
             u.get("AccountName"), u.get("ColorArgb"), utcnow()),
        )
    default_user = project.scalar("SELECT id FROM users ORDER BY created_at LIMIT 1")

    def user_ref(uid: Any) -> str | None:
        g = _guid(uid) if uid else None
        if g is None:
            return None
        g = user_remap.get(g, g)
        return g if g in user_ids else None

    # ---- items ------------------------------------------------------------
    raw_items = payload.get("items") or []
    by_id: dict[str, dict[str, Any]] = {_guid(i["Id"]): i for i in raw_items}
    extended_props: dict[str, dict[str, str]] = {}
    for ext in payload.get("extended_items") or []:
        eid = _guid(ext.get("Item_Id"))
        if eid:
            extended_props[eid] = parse_properties_xml(ext.get("Properties"))
    mapped: dict[str, tuple[str, str | None]] = {}
    value_items: dict[str, str] = {}       # attribute-value item id -> decoded value
    for nid, it in by_id.items():
        tid = int(it.get("TypeId") or 0)
        if tid == 21:  # AttributeValue items become rows in attribute_values
            value_items[nid] = _dec(it.get("Name"))
            continue
        spec = TYPE_MAP.get(tid)
        if spec is None:
            report["skipped_items"] += 1
            continue
        mapped[nid] = spec

    # ---- roles ------------------------------------------------------------
    roles = payload.get("roles") or []
    folder_parent: dict[str, str] = {}
    node_parent: dict[str, str] = {}
    relation_roles: dict[int, list[tuple[str, str, Any]]] = {}
    attr_class: dict[str, str] = {}
    class_members: list[tuple[str, str]] = []
    attr_owner_value: dict[str, str] = {}   # value item -> attribute item
    item_value_assign: list[tuple[str, str, Any]] = []  # (item, value item, tag)
    shortcut_target: dict[str, str] = {}
    shortcut_owner: dict[str, str] = {}
    for r in roles:
        rt = int(r.get("TypeId") or 0)
        a = _guid(r.get("Item1_Id"))
        b = _guid(r.get("Item2_Id"))
        tag = r.get("Tag")
        if rt == 0:
            # owner/container: Item1 contains Item2
            if a in mapped and b in mapped:
                if mapped[a][0] in (ItemType.FOLDER, ItemType.SET) and mapped[b][0] != ItemType.SET:
                    folder_parent.setdefault(b, a)
                elif mapped[a][0] == ItemType.SET and mapped[b][0] == ItemType.SET:
                    folder_parent.setdefault(b, a)
            if b in by_id and int(by_id[b].get("TypeId") or 0) == 5 and a in mapped:
                shortcut_owner.setdefault(b, a)
        elif rt == 1:
            if a in mapped and b in mapped:
                if mapped[a][0] == mapped[b][0] == ItemType.CODE:
                    node_parent[b] = a
                elif mapped[a][0] == mapped[b][0] == ItemType.CASE:
                    node_parent[b] = a
                elif mapped[b][0] in (ItemType.FOLDER, ItemType.SET):
                    folder_parent.setdefault(b, a)
        elif rt == 3:
            if b in mapped and a in by_id and int(by_id[a].get("TypeId") or 0) == 5:
                shortcut_target[a] = b
        elif rt == 2:
            relation_roles.setdefault(rt, []).append((a, b, tag))
        elif rt in (4, 6, 7, 8, 9, 10, 11, 13, 14, 15):
            relation_roles.setdefault(rt, []).append((a, b, tag))
            if rt == 13 and a in mapped and b in mapped:
                attr_class[a] = b
            elif rt == 14 and a in mapped and b in mapped:
                class_members.append((a, b))
            elif rt == 6 and a in mapped and b in value_items:
                attr_owner_value[b] = a
            elif rt == 7 and a in mapped and b in value_items:
                item_value_assign.append((a, b, tag))
        else:
            report["unmapped_roles"][rt] = report["unmapped_roles"].get(rt, 0) + 1

    # ---- insert items -----------------------------------------------------
    for nid, (itype, subtype) in mapped.items():
        it = by_id[nid]
        name = _dec(it.get("Name"))
        if not name:
            name = f"{itype}-{nid[:8]}"
        name = name.replace("\r", " ").replace("\n", " ")[:512]
        props = {"legacy_type_id": int(it.get("TypeId") or 0)}
        project.execute(
            """INSERT INTO items
               (id, type, subtype, parent_id, ordinal, name, description,
                hierarchical_name, system, readonly, aggregate, color_argb, props,
                created_at, modified_at, created_by, modified_by)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                nid, itype, subtype, None, 0, name,
                _dec(it.get("Description"))[:2048],
                "", int(bool(it.get("System"))), int(bool(it.get("ReadOnly"))),
                int(bool(it.get("Aggregate"))), it.get("ColorArgb"),
                json.dumps(props), _ts(it.get("CreatedDate")), _ts(it.get("ModifiedDate")),
                user_ref(it.get("CreatedBy")), user_ref(it.get("ModifiedBy")),
            ),
        )
        report["items"] += 1

    # ---- resolve parents --------------------------------------------------
    def resolve_parent(nid: str) -> str | None:
        itype = mapped[nid][0]
        if itype == ItemType.ATTRIBUTE:
            cand = attr_class.get(nid) or folder_parent.get(nid)
        elif itype == ItemType.CODE:
            cand = node_parent.get(nid) or folder_parent.get(nid)
        elif itype == ItemType.CASE:
            cand = node_parent.get(nid) or folder_parent.get(nid)
        else:
            cand = folder_parent.get(nid)
        if cand is None or cand == nid or cand not in mapped:
            return None
        return cand

    parents: dict[str, str | None] = {}
    for nid in mapped:
        parent = resolve_parent(nid)
        # break cycles
        seen = {nid}
        cur = parent
        while cur is not None:
            if cur in seen:
                parent = None
                break
            seen.add(cur)
            cur = resolve_parent(cur)
        parents[nid] = parent
    for nid, parent in parents.items():
        if parent:
            project.execute("UPDATE items SET parent_id = ? WHERE id = ?", (parent, nid))

    # ordinal: keep original order by hierarchical name inside siblings
    from ..services import items as items_svc  # local import to avoid cycle
    for nid in mapped:
        parent = parents[nid]
        row = project.query_one(
            "SELECT COALESCE(MAX(ordinal), -1) + 1 AS n FROM items WHERE parent_id IS ?",
            (parent,))
        project.execute("UPDATE items SET ordinal = ? WHERE id = ?", (int(row["n"]), nid))

    # ---- hierarchical names ----------------------------------------------
    from ..services.items import _refresh_descendant_paths
    roots = [nid for nid, p in parents.items() if p is None]
    for nid in roots:
        _refresh_descendant_paths(project, nid)
    # compare with the stored HierarchicalName (normalise \\ -> \)
    for nid, (_, _) in mapped.items():
        orig = by_id[nid].get("HierarchicalName")
        ours = project.scalar("SELECT hierarchical_name FROM items WHERE id = ?", (nid,))
        if orig:
            norm = str(orig).replace("\\\\", "\\").strip("\\")
            if norm != (ours or "").strip("\\"):
                report["hierarchy_mismatches"] += 1

    # ---- sources & memos --------------------------------------------------
    source_rows = {}
    for s in payload.get("sources") or []:
        sid = _guid(s.get("Item_Id"))
        if sid in mapped and mapped[sid][0] in (ItemType.SOURCE, ItemType.MEMO):
            source_rows[sid] = s
    from ..text import word_count
    for sid, s in source_rows.items():
        itype, subtype = mapped[sid]
        text = s.get("PlainText") or ""
        meta = {
            "legacy_source_type": int(s.get("TypeId") or 0),
            "length_x": s.get("LengthX"), "length_y": s.get("LengthY"),
            "length_z": s.get("LengthZ"),
        }
        import hashlib
        import unicodedata
        digest = hashlib.sha256(
            unicodedata.normalize("NFC", text).encode("utf-8")).hexdigest()
        meta["sha256"] = digest
        project.execute(
            """INSERT OR REPLACE INTO sources
               (item_id, format, plain_text, content, metadata, word_count,
                char_count, modified_at, sha256, origin)
               VALUES (?,?,?,NULL,?,?,?,?,?,'legacy')""",
            (sid, subtype or "text", text, json.dumps(meta),
             word_count(text), len(text), _ts(by_id[sid].get("ModifiedDate")),
             digest),
        )
        project.execute("DELETE FROM source_fts WHERE item_id = ?", (sid,))
        project.execute("INSERT INTO source_fts(item_id, text) VALUES (?,?)", (sid, text))
        if itype == ItemType.SOURCE:
            report["sources"] += 1
        else:
            report["memos"] += 1
    _extract_native_media(project, payload, mapped, source_rows, report,
                          media_dir)
    for nid, (itype, subtype) in mapped.items():
        if itype == ItemType.CODE:
            report["codes"] += 1
        elif itype == ItemType.CASE:
            report["cases"] += 1
        elif itype == ItemType.CLASSIFICATION:
            report["classifications"] += 1

    # ---- classifications, typed attributes & values ------------------------
    # (run before dataset materialization so dataset_columns can reference
    #  attribute ids, and before coding references so case values resolve)
    attr_order: dict[str, int] = {}
    for a, b, tag in relation_roles.get(13, []):
        if a in mapped and isinstance(tag, (int, float)) and a not in attr_order:
            attr_order[a] = int(tag)
    # Preindex value assignments by owning attribute: item_value_assign holds
    # (item_id, value_item_id, tag), so ownership goes through attr_owner_value.
    values_by_attr: dict[str, list[str]] = {}
    for _item_id, _value_id, _tag in item_value_assign:
        _aid = attr_owner_value.get(_value_id)
        if _aid:
            values_by_attr.setdefault(_aid, []).append(
                value_items.get(_value_id, ""))
    owned_values_by_attr: dict[str, list[str]] = {}
    for _vid, _val in value_items.items():
        _aid = attr_owner_value.get(_vid)
        if _aid:
            owned_values_by_attr.setdefault(_aid, []).append(_val)
    imported_attr_values: dict[tuple[str, str], list[str]] = {}
    for nid, (itype, subtype) in mapped.items():
        if itype != ItemType.ATTRIBUTE:
            continue
        cls_id = attr_class.get(nid)
        if cls_id not in mapped or mapped[cls_id][0] != ItemType.CLASSIFICATION:
            continue
        owned_values = owned_values_by_attr.get(nid, [])
        native_type, diag = native_attribute_type(extended_props.get(nid, {}))
        if diag:
            diags = report["attribute_type_diagnostics"]
            diags[diag] = diags.get(diag, 0) + 1
        assigned_values = values_by_attr.get(nid, [])
        meaningful = [v for v in assigned_values if str(v).strip()]
        typed_ok = bool(native_type) and all(
            bool(typed_value_fields(native_type, v)) for v in meaningful)
        if typed_ok:
            dtype = native_type
            report["attributes_typed"] += 1
        else:
            if native_type:
                report["attributes_special_value_fallback"] = report.get(
                    "attributes_special_value_fallback", 0) + 1
                # An explicit native type that failed conversion must not be
                # overridden by numeric inference.
                dtype = "text"
            else:
                dtype = "text"
                if owned_values and all(_is_number(v) for v in owned_values if v.strip()):
                    dtype = "number"
            report["attributes_fallback_typed"] += 1
        it = by_id[nid]
        ordinal = attr_order.get(nid)
        if ordinal is None:
            ordinal = len(owned_values)
        project.execute(
            """INSERT OR REPLACE INTO attributes
               (id, classification_id, name, data_type, ordinal, description,
                created_at, modified_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (nid, cls_id, _dec(it.get("Name"))[:256] or "Attribute", dtype,
             ordinal, _dec(it.get("Description"))[:512],
             _ts(it.get("CreatedDate")), _ts(it.get("ModifiedDate"))),
        )
        report["attributes"] += 1

    for item_id, value_id, tag in item_value_assign:
        attr_id = attr_owner_value.get(value_id)
        if attr_id is None or item_id not in mapped:
            continue
        if not project.query_one("SELECT 1 FROM attributes WHERE id = ?", (attr_id,)):
            continue
        if not project.query_one("SELECT 1 FROM items WHERE id = ?", (item_id,)):
            continue
        val = value_items.get(value_id, "")
        dtype = project.scalar("SELECT data_type FROM attributes WHERE id = ?", (attr_id,))
        typed = typed_value_fields(dtype or "text", val)
        num = typed.get("value_number")
        if num is None and dtype == "number" and _is_number(val):
            num = float(val)
        value_row_id = new_id()
        project.execute(
            """INSERT INTO attribute_values
               (id, attribute_id, item_id, value_text, value_number, value_date,
                value_bool, value_item_id, ordinal, created_at, modified_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (value_row_id, attr_id, item_id, val, num, typed.get("value_date"),
             typed.get("value_bool"), None,
             int(tag) if isinstance(tag, (int, float)) else 0, utcnow(), utcnow()),
        )
        imported_attr_values.setdefault((item_id, attr_id), []).append(value_row_id)
        report["attribute_values"] += 1

    for item_id, cls_id in class_members:
        if item_id in mapped and mapped[cls_id][0] == ItemType.CLASSIFICATION:
            project.execute(
                """INSERT OR IGNORE INTO classifications_members
                   (classification_id, item_id, created_at) VALUES (?,?,?)""",
                (cls_id, item_id, utcnow()),
            )

    # ---- native datasets (complete bridge payloads only) -------------------
    # Preview-only exports (sample_rows without a complete-data contract) keep
    # the historical import path unchanged.
    native_ds_contexts: dict[str, dict[str, Any]] = {}
    failed_ds_anchors: set[str] = set()
    for entry in complete_entries(payload, mapped):
        anchor_id = dataset_source_id(entry)
        srow = source_rows.get(anchor_id)
        if srow is None:
            failed_ds_anchors.add(anchor_id)
            continue
        anchor_name = _dec(by_id[anchor_id].get("Name")) or "Dataset"
        try:
            ctx = prepare_dataset(
                entry, anchor_id=anchor_id, anchor_name=anchor_name,
                anchor_props=extended_props.get(anchor_id, {}),
                meta_xml=srow.get("MetaData"), mapped=mapped, by_id=by_id,
                class_members=class_members, item_value_assign=item_value_assign,
                attr_class=attr_class)
        except ValueError as exc:
            report["skipped_datasets"] = report.get("skipped_datasets", 0) + 1
            failed_ds_anchors.add(anchor_id)
            report.setdefault("dataset_diagnostics", []).append(
                {"code": "dataset_prepare_failed", "dataset": anchor_id,
                 "message": str(exc)})
            continue
        materialize_dataset(project, ctx, anchor_parent_id=parents.get(anchor_id),
                            report=report,
                            imported_attr_values=imported_attr_values)
        native_ds_contexts[anchor_id] = ctx

    # ---- regions ----------------------------------------------------------
    region_ids: set[str] = set()
    region_sources: dict[str, str] = {}
    for r in payload.get("regions") or []:
        rid = _guid(r.get("Id"))
        sid = _guid(r.get("Item_Id"))
        if sid not in mapped:
            continue
        props = {"legacy_properties_xml": r.get("Properties")} if r.get("Properties") else {}
        cur = project.execute(
            """INSERT OR IGNORE INTO regions
               (id, source_id, ordinal, kind, start_x, length_x, start_y, length_y,
                start_z, text, properties, entire, created_at, modified_at,
                created_by, modified_by)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (rid, sid, int(r.get("OrderId") or 0), "region",
             int(r.get("StartX") or 0), int(r.get("LengthX") or 0),
             r.get("StartY"), r.get("LengthY"), None,
             r.get("PlainText") or "", json.dumps(props),
             int(bool(r.get("Entire"))), _ts(r.get("CreatedDate")),
             _ts(r.get("ModifiedDate")), user_ref(r.get("CreatedBy")),
             user_ref(r.get("ModifiedBy"))),
        )
        if cur.rowcount:
            region_ids.add(rid)
            region_sources[rid] = sid
            report["regions"] += 1

    # ---- coding references ------------------------------------------------
    ref_reasons: dict[str, int] = {}
    for ref in payload.get("coding_references") or []:
        nid = _guid(ref.get("Node_Item_Id"))
        sid = _guid(ref.get("Source_Item_Id"))
        reason = None
        if nid not in mapped:
            reason = f"unmapped_target_type:{by_id.get(nid, {}).get('TypeId', 'missing')}"
        elif sid not in mapped:
            reason = f"unmapped_source_type:{by_id.get(sid, {}).get('TypeId', 'missing')}"
        elif mapped[nid][0] not in (ItemType.CODE, ItemType.CASE):
            reason = f"unsupported_target:{mapped[nid][0]}"
        elif mapped[sid][0] not in (ItemType.SOURCE, ItemType.MEMO):
            reason = f"unsupported_source:{mapped[sid][0]}"
        if reason is not None:
            report["skipped_references"] += 1
            ref_reasons[reason] = ref_reasons.get(reason, 0) + 1
            continue
        rid = _guid(ref.get("CompoundSourceRegion_Id")) if ref.get("CompoundSourceRegion_Id") else None
        if rid is not None and (
                rid not in region_ids or region_sources.get(rid) != sid):
            rid = None
        ref_type_id = int(ref.get("ReferenceTypeId") or 0)
        rt = REF_TYPE_MAP.get(ref_type_id, "coding")
        sy_raw = ref.get("StartY")
        sz_raw = ref.get("StartZ")
        sy = int(sy_raw) if sy_raw not in (None, "") else None
        sz = int(sz_raw) if sz_raw not in (None, "") else None
        if sid in failed_ds_anchors:
            report["skipped_references"] += 1
            ref_reasons["dataset_unavailable"] = \
                ref_reasons.get("dataset_unavailable", 0) + 1
            continue
        dsctx = native_ds_contexts.get(sid)
        if dsctx is not None:
            ts_created = _ts(ref.get("CreatedDate"))
            ts_modified = _ts(ref.get("ModifiedDate"))
            cb = user_ref(ref.get("CreatedBy"))
            mb = user_ref(ref.get("ModifiedBy"))
            if ref_type_id == 4 or sy == -1:
                # Structural whole-column reference: keep on the dataset anchor.
                if sz not in dsctx["columns_by_ordinal"]:
                    reason = "dataset_whole_column_unknown_column"
                    report["skipped_references"] += 1
                    ref_reasons[reason] = ref_reasons.get(reason, 0) + 1
                    continue
                cur = project.execute(
                    """INSERT OR IGNORE INTO coding_references
                       (id, code_id, source_id, region_id, ref_type, start_x, length_x,
                        start_y, length_y, start_z, cluster_id, of_x,
                        created_at, modified_at, created_by, modified_by)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (_guid(ref.get("Id")), nid, sid, None, "rows", 0, 0,
                     None, None, sz, ref.get("ClusterId"), None,
                     ts_created, ts_modified, cb, mb),
                )
                if cur.rowcount:
                    report["coding_references"] += 1
                    report["dataset_whole_column_references"] += 1
                else:
                    report["duplicate_references"] += 1
                continue
            row_index = dsctx["row_by_native_id"].get(sy) if sy is not None else None
            col = dsctx["columns_by_ordinal"].get(sz) if sz is not None else None
            cell = None
            if row_index is None:
                reason = "dataset_missing_row"
            elif col is None:
                reason = "dataset_unknown_column"
            elif col["role"] != "codable":
                reason = "dataset_non_codable_column"
            else:
                cell = dsctx["cells"].get((row_index, col["ordinal"]))
                if cell is None:
                    reason = "dataset_empty_cell"
            if reason is not None or cell is None:
                report["skipped_references"] += 1
                ref_reasons[reason or "dataset_unresolved"] = \
                    ref_reasons.get(reason or "dataset_unresolved", 0) + 1
                continue
            try:
                span = resolve_cell_span(
                    cell["text"], start_x=ref.get("StartX"),
                    length_x=ref.get("LengthX"), of_x=ref.get("OfX"))
            except DatasetSpanError as exc:
                report["skipped_references"] += 1
                ref_reasons[exc.reason] = ref_reasons.get(exc.reason, 0) + 1
                continue
            sx = int(span["start_x"])
            lx = int(span["length_x"])
            ofx = span["of_x"]
            if span["adjusted"]:
                report["dataset_span_adjusted"] += 1
                tgt_type = str(by_id.get(nid, {}).get("TypeId", "missing"))
                adj_key = f"target_type_{tgt_type}:delta_4"
                adjustments = report["dataset_span_adjustments"]
                adjustments[adj_key] = adjustments.get(adj_key, 0) + 1
            cur = project.execute(
                """INSERT OR IGNORE INTO coding_references
                   (id, code_id, source_id, region_id, ref_type, start_x, length_x,
                    start_y, length_y, start_z, cluster_id, of_x,
                    created_at, modified_at, created_by, modified_by)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (_guid(ref.get("Id")), nid, cell["source_id"], cell["region_id"],
                 "coding", sx, lx, row_index, 0, col["ordinal"],
                 ref.get("ClusterId"),
                 ofx if ofx is not None else len(cell["text"]),
                 ts_created, ts_modified, cb, mb),
            )
            if cur.rowcount:
                report["coding_references"] += 1
                report["dataset_cell_references"] += 1
            else:
                report["duplicate_references"] += 1
            continue
        cur = project.execute(
            """INSERT OR IGNORE INTO coding_references
               (id, code_id, source_id, region_id, ref_type, start_x, length_x,
                start_y, length_y, start_z, cluster_id, of_x,
                created_at, modified_at, created_by, modified_by)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (_guid(ref.get("Id")), nid, sid, rid, rt,
             int(ref.get("StartX") or 0), int(ref.get("LengthX") or 0),
             ref.get("StartY"), ref.get("LengthY"), ref.get("StartZ"),
             ref.get("ClusterId"), ref.get("OfX"),
             _ts(ref.get("CreatedDate")), _ts(ref.get("ModifiedDate")),
             user_ref(ref.get("CreatedBy")), user_ref(ref.get("ModifiedBy"))),
        )
        if cur.rowcount:
            report["coding_references"] += 1
        else:
            report["duplicate_references"] += 1
    report["skipped_reference_reasons"] = dict(sorted(ref_reasons.items()))

    # ---- relationships & links -------------------------------------------
    rel_from: dict[str, str] = {}
    rel_to: dict[str, str] = {}
    rel_type: dict[str, str] = {}
    for a, b, tag in relation_roles.get(10, []):
        if a in mapped and mapped[a][0] == ItemType.RELATIONSHIP:
            rel_from[a] = b
    for a, b, tag in relation_roles.get(11, []):
        if a in mapped and mapped[a][0] == ItemType.RELATIONSHIP:
            rel_to[a] = b
    for a, b, tag in relation_roles.get(4, []):
        if a in mapped and mapped[a][0] == ItemType.RELATIONSHIP:
            rel_type[a] = b
    for rel_id, frm in rel_from.items():
        to = rel_to.get(rel_id)
        if not to or to not in mapped or frm not in mapped:
            continue
        tid = rel_type.get(rel_id)
        tname = ""
        if tid in mapped:
            tname = _dec(by_id[tid].get("Name"))
        project.execute(
            """INSERT OR IGNORE INTO links
               (id, kind, from_item_id, to_item_id, type_item_id, name,
                created_at, modified_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (rel_id, "relationship", frm, to, tid if tid in mapped else None,
             tname, _ts(by_id[rel_id].get("CreatedDate")),
             _ts(by_id[rel_id].get("ModifiedDate"))),
        )
        report["relationships"] += 1

    for l in payload.get("links") or []:
        a = _guid(l.get("Item1_Id"))
        b = _guid(l.get("Item2_Id"))
        if a not in mapped or b not in mapped:
            continue
        project.execute(
            """INSERT OR IGNORE INTO links
               (id, kind, from_item_id, to_item_id, from_start_x, from_length_x,
                to_start_x, to_length_x, created_at, modified_at, created_by, modified_by)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (_guid(l.get("Id")), "see_also", a, b,
             int(l.get("StartX1") or 0), int(l.get("LengthX1") or 0),
             int(l.get("StartX2") or 0), int(l.get("LengthX2") or 0),
             _ts(l.get("CreatedDate")), _ts(l.get("ModifiedDate")),
             user_ref(l.get("CreatedBy")), user_ref(l.get("ModifiedBy"))),
        )
        report["links"] += 1

    # memo links: Role 9 (Item1 = item, Item2 = memo)
    for a, b, tag in relation_roles.get(9, []):
        if a in mapped and b in mapped and mapped[b][0] == ItemType.MEMO:
            project.execute(
                """INSERT OR IGNORE INTO links
                   (id, kind, from_item_id, to_item_id, created_at, modified_at)
                   VALUES (?, 'memo_link', ?, ?, ?, ?)""",
                (new_id(), a, b, utcnow(), utcnow()),
            )

    # ---- annotations ------------------------------------------------------
    for an in payload.get("annotations") or []:
        item_id = _guid(an.get("Item_Id"))
        if item_id not in mapped:
            continue
        rid = _guid(an.get("CompoundSourceRegion_Id")) if an.get("CompoundSourceRegion_Id") else None
        if rid is not None and rid not in region_ids:
            rid = None
        project.execute(
            """INSERT OR IGNORE INTO annotations
               (id, item_id, region_id, text, start_x, length_x, start_y, length_y,
                created_at, modified_at, created_by, modified_by)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (_guid(an.get("Id")), item_id, rid, an.get("Text") or "",
             int(an.get("StartX") or 0), int(an.get("LengthX") or 0),
             an.get("StartY"), an.get("LengthY"),
             _ts(an.get("CreatedDate")), _ts(an.get("ModifiedDate")),
             user_ref(an.get("CreatedBy")), user_ref(an.get("ModifiedBy"))),
        )
        report["annotations"] += 1

    # ---- sets -------------------------------------------------------------
    # identify shortcut targets and owners
    for nid, (itype, subtype) in mapped.items():
        if itype != ItemType.SET:
            continue
        project.execute(
            "INSERT OR REPLACE INTO sets(item_id, kind, criteria, modified_at) VALUES (?,?,?,?)",
            (nid, subtype or "static", "{}", _ts(by_id[nid].get("ModifiedDate"))),
        )
        report["sets"] += 1
    for sk, owner in shortcut_owner.items():
        if owner in mapped and mapped[owner][0] == ItemType.SET:
            target = shortcut_target.get(sk)
            if target and target in mapped:
                row = project.query_one(
                    "SELECT COALESCE(MAX(ordinal), -1) + 1 AS n FROM set_members WHERE set_id = ?",
                    (owner,))
                project.execute(
                    """INSERT OR IGNORE INTO set_members(set_id, item_id, ordinal, added_at)
                       VALUES (?,?,?,?)""", (owner, target, int(row["n"]), utcnow()))
                report["set_members"] += 1

    # dynamic sets (SearchFolder criteria)
    for sf in payload.get("search_folders") or []:
        sid = _guid(sf.get("Item_Id"))
        if sid in mapped and mapped[sid][0] == ItemType.SET:
            project.execute(
                "UPDATE sets SET criteria = ? WHERE item_id = ?",
                (json.dumps({"legacy_criteria_xml": sf.get("Criteria")}), sid),
            )

    # ---- queries & matrices ----------------------------------------------
    for q in payload.get("queries") or []:
        qid = _guid(q.get("Item_Id"))
        if qid not in mapped or mapped[qid][0] != ItemType.QUERY:
            continue
        project.execute(
            "INSERT OR REPLACE INTO queries(item_id, query_type, criteria, modified_at) VALUES (?,?,?,?)",
            (qid, mapped[qid][1] or "unknown",
             json.dumps({"legacy_options_xml": q.get("Options")}),
             _ts(q.get("ModifiedDate"))),
        )
        report["queries"] += 1
    for m in payload.get("matrices") or []:
        mid = _guid(m.get("Item_Id"))
        if mid not in mapped or mapped[mid][0] != ItemType.MATRIX:
            continue
        mtype = mapped[mid][1] or "coding"
        project.execute(
            """INSERT OR REPLACE INTO matrices(item_id, matrix_type, config, layout, data, modified_at)
               VALUES (?,?,?,?,?,?)""",
            (mid, mtype,
             json.dumps({"legacy_options_xml": m.get("Options")}),
             json.dumps({"legacy_layout_xml": m.get("Layout")}),
             json.dumps({"legacy_data_xml": m.get("Data")}),
             _ts(m.get("ModifiedDate"))),
        )
        report["matrices"] += 1

    # framework matrices (none in the samples but support them)
    for fw in payload.get("framework_matrices") or []:
        fid = _guid(fw.get("Item_Id"))
        if fid in mapped and mapped[fid][0] == ItemType.FRAMEWORK_MATRIX:
            project.execute(
                "INSERT OR REPLACE INTO framework_matrices(item_id, config, modified_at) VALUES (?,?,?)",
                (fid, json.dumps({"legacy_layout_xml": fw.get("Layout")}),
                 _ts(fw.get("ModifiedDate"))),
            )

    # Additive compatibility summary (report_version 2): counts always come
    # from this import, and unsupported semantics remain visible.
    dynamic_sets = int(project.scalar(
        "SELECT COUNT(*) FROM sets WHERE criteria LIKE '%legacy_criteria_xml%'"
    ) or 0)
    event_history = bool(payload.get("event_log"))
    group_permissions = bool(
        payload.get("user_groups") or payload.get("item_authorisation")
        or payload.get("members"))
    metadata_only = {
        "queries": int(report.get("queries") or 0),
        "matrices": int(report.get("matrices") or 0),
        "dynamic_sets": dynamic_sets,
    }
    unsupported = {
        "event_history": event_history,
        "group_permissions": group_permissions,
    }
    partial = bool(
        any(metadata_only.values()) or any(unsupported.values())
        or report.get("skipped_items") or report.get("skipped_references")
        or report.get("duplicate_references") or report.get("unmapped_roles")
        or report.get("dataset_diagnostics"))
    report["report_version"] = 2
    report["compatibility"] = {
        "status": "partial" if partial else "complete",
        "metadata_only": metadata_only,
        "unsupported": unsupported,
    }
    project.touch()
    return report


_MEDIA_SUBTYPES = {"pdf", "picture", "audio", "video"}
_MEDIA_ITEM_TYPES = {"audio": 31, "video": 32, "picture": 33, "pdf": 34}
_MEDIA_STATUSES = {"ok", "oversized", "total_oversized", "read_error",
                   "extract_error"}
DEFAULT_MAX_MEDIA_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_MEDIA_TOTAL_BYTES = 256 * 1024 * 1024


def _positive_limit(name: str, default: int, environ: Any = None) -> int:
    env = os.environ if environ is None else environ
    raw = str(env.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = int(raw, 10)
    except ValueError:
        raise ValueError(f"{name} must be a positive integer") from None
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def media_limits(environ: Any = None) -> tuple[int, int]:
    """Configured per-object and aggregate native media byte budgets."""
    return (
        _positive_limit("QUALIX_NVP_MAX_MEDIA_BYTES",
                        DEFAULT_MAX_MEDIA_BYTES, environ),
        _positive_limit("QUALIX_NVP_MAX_MEDIA_TOTAL_BYTES",
                        DEFAULT_MAX_MEDIA_TOTAL_BYTES, environ),
    )


def _media_container(subtype: str, head: bytes) -> tuple[str, str] | None:
    h = head[:32]
    if subtype == "pdf":
        if h.startswith(b"%PDF-"):
            return ("pdf", "application/pdf")
        return None
    if subtype == "picture":
        if h.startswith(b"\xff\xd8\xff"):
            return ("jpeg", "image/jpeg")
        if h.startswith(b"\x89PNG\r\n\x1a\n"):
            return ("png", "image/png")
        if h.startswith(b"GIF87a") or h.startswith(b"GIF89a"):
            return ("gif", "image/gif")
        if h.startswith(b"BM"):
            return ("bmp", "image/bmp")
        if h.startswith(b"II*\x00") or h.startswith(b"MM\x00*"):
            return ("tiff", "image/tiff")
        if h.startswith(b"RIFF") and h[8:12] == b"WEBP":
            return ("webp", "image/webp")
        return None
    if subtype == "audio":
        if h.startswith(b"ID3") or h[:2] in (
                b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
            return ("mp3", "audio/mpeg")
        if h.startswith(b"RIFF") and h[8:12] == b"WAVE":
            return ("wav", "audio/wav")
        if h.startswith(b"OggS"):
            return ("ogg", "audio/ogg")
        if h.startswith(b"fLaC"):
            return ("flac", "audio/flac")
        if h[4:8] == b"ftyp":
            return ("m4a", "audio/mp4")
        return None
    if subtype == "video":
        if h.startswith(b"\x1aE\xdf\xa3"):
            return ("webm", "video/webm")
        if h.startswith(b"RIFF") and h[8:12] == b"AVI ":
            return ("avi", "video/x-msvideo")
        if h.startswith(b"OggS"):
            return ("ogv", "video/ogg")
        if h[4:8] == b"ftyp":
            return ("mp4", "video/mp4")
        if h[4:8] in (b"moov", b"mdat", b"wide"):
            return ("mov", "video/quicktime")
        if h.startswith(b"\x00\x00\x01\xba"):
            return ("mpeg", "video/mpeg")
        if h.startswith(b"FLV\x01"):
            return ("flv", "video/x-flv")
        return None
    return None


def _media_diag(report: dict[str, Any], item_id: str, reason: str,
                subtype: str | None = None) -> None:
    report["media_skipped"] = int(report.get("media_skipped") or 0) + 1
    reasons = report.setdefault("media_skip_reasons", {})
    reasons[reason] = int(reasons.get(reason) or 0) + 1
    diagnostics = report.setdefault("media_diagnostics", [])
    if len(diagnostics) >= 200:
        report["media_diagnostics_truncated"] = int(
            report.get("media_diagnostics_truncated") or 0) + 1
        return
    entry: dict[str, Any] = {"item_id": item_id, "reason": reason}
    if subtype:
        entry["subtype"] = subtype
    diagnostics.append(entry)


def _extract_native_media(project: Project, payload: dict[str, Any],
                          mapped: dict[str, tuple[str, str | None]],
                          source_rows: dict[str, dict[str, Any]],
                          report: dict[str, Any],
                          media_dir: Path | None) -> None:
    """Validate bridge-staged native media files and stream them into blobs."""
    from ..services import sources as sources_svc
    max_blob, max_total = media_limits()
    entries = payload.get("media")
    if not isinstance(entries, list):
        entries = []
    by_sid: dict[str, list[dict[str, Any]]] = {}
    invalid_entries = 0
    for entry in entries:
        if not isinstance(entry, dict):
            invalid_entries += 1
            continue
        sid = _guid(entry.get("item_id"))
        if not sid:
            invalid_entries += 1
            continue
        by_sid.setdefault(sid, []).append(entry)
    if invalid_entries:
        report["media_invalid_entries"] = int(
            report.get("media_invalid_entries") or 0) + invalid_entries
    seen: set[str] = set()
    budget_used = 0
    staging_root = Path(media_dir).resolve() if media_dir is not None else None
    for sid in sorted(by_sid):
        group = by_sid[sid]
        if sid not in source_rows:
            _media_diag(report, sid, "source_missing")
            continue
        spec = mapped.get(sid)
        subtype = spec[1] if spec else None
        if subtype not in _MEDIA_SUBTYPES:
            _media_diag(report, sid, "unsupported_type", subtype)
            continue
        first = group[0]
        if any(item != first for item in group[1:]):
            seen.add(sid)
            _media_diag(report, sid, "conflicting_duplicate", subtype)
            continue
        if len(group) > 1:
            report["media_duplicate_entries_ignored"] = int(
                report.get("media_duplicate_entries_ignored") or 0) + len(group) - 1
        seen.add(sid)
        status = first.get("status")
        if not isinstance(status, str) or status not in _MEDIA_STATUSES:
            _media_diag(report, sid, "invalid_status", subtype)
            continue
        item_type = first.get("item_type")
        source_type = first.get("source_type")
        if (not isinstance(item_type, int) or isinstance(item_type, bool)
                or item_type != _MEDIA_ITEM_TYPES[subtype]):
            _media_diag(report, sid, "subtype_mismatch", subtype)
            continue
        if (not isinstance(source_type, int) or isinstance(source_type, bool)):
            _media_diag(report, sid, "invalid_type", subtype)
            continue
        if status != "ok":
            _media_diag(report, sid, status, subtype)
            continue
        if media_dir is None or staging_root is None:
            _media_diag(report, sid, "staging_unavailable", subtype)
            continue
        token = first.get("token")
        if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
            _media_diag(report, sid, "invalid_token", subtype)
            continue
        blob_path = Path(media_dir) / f"{token}.bin"
        if blob_path.is_symlink() or not blob_path.is_file():
            _media_diag(report, sid, "missing_file", subtype)
            continue
        try:
            if blob_path.resolve().parent != staging_root:
                _media_diag(report, sid, "invalid_file", subtype)
                continue
        except OSError:
            _media_diag(report, sid, "read_error", subtype)
            continue
        byte_length = first.get("byte_length")
        if (not isinstance(byte_length, int) or isinstance(byte_length, bool)
                or byte_length < 1):
            _media_diag(report, sid, "invalid_length", subtype)
            continue
        if byte_length > max_blob:
            _media_diag(report, sid, "oversized", subtype)
            continue
        if budget_used + byte_length > max_total:
            _media_diag(report, sid, "total_oversized", subtype)
            continue
        budget_used += byte_length
        if blob_path.stat().st_size != byte_length:
            _media_diag(report, sid, "size_mismatch", subtype)
            continue
        expected_sha = first.get("sha256")
        expected_sha = expected_sha.lower() if isinstance(expected_sha, str) else ""
        if not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
            _media_diag(report, sid, "invalid_hash", subtype)
            continue
        digest = hashlib.sha256()
        head = b""
        try:
            with blob_path.open("rb") as handle:
                while True:
                    chunk = handle.read(1024 * 1024)
                    if not chunk:
                        break
                    if len(head) < 32:
                        head += chunk[:32 - len(head)]
                    digest.update(chunk)
        except OSError:
            _media_diag(report, sid, "read_error", subtype)
            continue
        if digest.hexdigest() != expected_sha:
            _media_diag(report, sid, "hash_mismatch", subtype)
            continue
        container = _media_container(subtype, head)
        if container is None:
            _media_diag(report, sid, "format_mismatch", subtype)
            continue
        container_name, mime_type = container
        already = bool(project.scalar(
            "SELECT 1 FROM source_blobs WHERE sha256 = ?", (expected_sha,)))
        try:
            stored = sources_svc.store_blob_path(
                project, blob_path, sha256=expected_sha,
                byte_length=byte_length)
        except (OSError, ValueError):
            _media_diag(report, sid, "store_error", subtype)
            continue
        meta_text = project.scalar(
            "SELECT metadata FROM sources WHERE item_id = ?", (sid,)) or "{}"
        try:
            meta = json.loads(meta_text)
            if not isinstance(meta, dict):
                meta = {}
        except (TypeError, ValueError):
            meta = {}
        meta["media"] = {
            "extracted": True, "subtype": subtype,
            "container": container_name, "mime_type": mime_type,
            "byte_length": byte_length, "sha256": stored,
            "origin": "embedded",
        }
        project.execute(
            "UPDATE sources SET blob_sha256 = ?, metadata = ? WHERE item_id = ?",
            (stored, json.dumps(meta, ensure_ascii=False), sid))
        report["media_extracted"] = int(report.get("media_extracted") or 0) + 1
        report["media_bytes"] = int(report.get("media_bytes") or 0) + byte_length
        if already:
            report["media_deduped"] = int(report.get("media_deduped") or 0) + 1
        by_type = report.setdefault("media_by_type", {})
        by_type[subtype] = int(by_type.get(subtype) or 0) + 1
    for sid in sorted(source_rows):
        spec = mapped.get(sid)
        subtype = spec[1] if spec else None
        if subtype in _MEDIA_SUBTYPES and sid not in seen:
            _media_diag(report, sid, "missing_content", subtype)

def _is_number(value: str) -> bool:
    try:
        float(value.strip())
        return True
    except (TypeError, ValueError):
        return False
