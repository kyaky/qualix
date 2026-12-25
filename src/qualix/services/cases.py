"""Cases, classifications, attributes and attribute values."""

from __future__ import annotations

import csv
from datetime import date as _date
import io
import json
import math
import re
import unicodedata
from typing import Any

from ..constants import DataType, ItemType
from ..db import ConflictError, Project, new_id, utcnow
from . import audit as audit_svc
from . import items as items_svc


def _norm_option(text: Any) -> str:
    """NFC + casefold comparison key for option labels / value keys."""
    return unicodedata.normalize("NFC", str(text if text is not None else "")
                                 ).strip().casefold()


def copy_value_provenance(project: Project, old_value_ids: list[str],
                          new_value_ids: list[str], *,
                          item_id: str | None = None,
                          record: bool = True) -> Any:
    """Carry survey row provenance onto replacement attribute-value ids.

    Withdrawal purges survey-derived values by the value ids recorded in
    ``dataset_row_attributes``.  Merge/split/sheet-import create fresh
    ``attribute_values`` rows, so the old provenance rows are duplicated for
    the new ids (the old rows are kept; they are harmless and disappear when
    the dataset row itself is purged).
    """
    olds = [str(v) for v in old_value_ids if v]
    news = [str(v) for v in new_value_ids if v]
    if not olds or not news:
        return 0
    provenance: list[dict[str, Any]] = []
    for old in dict.fromkeys(olds):
        for r in project.query(
                "SELECT dataset_id, row_index, attribute_id FROM "
                "dataset_row_attributes WHERE value_id = ? ORDER BY "
                "dataset_id, row_index, attribute_id", (old,)):
            provenance.append({"dataset_id": r["dataset_id"],
                               "row_index": int(r["row_index"]),
                               "attribute_id": r["attribute_id"]})
    if not provenance:
        return 0
    inserted: list[dict[str, Any]] = []
    seen: set[tuple] = set()
    for new in dict.fromkeys(news):
        for p in provenance:
            key = (p["dataset_id"], p["row_index"], p["attribute_id"], new)
            if key in seen:
                continue
            seen.add(key)
            if project.scalar(
                    "SELECT 1 FROM dataset_row_attributes WHERE dataset_id = ? "
                    "AND row_index = ? AND attribute_id = ? AND value_id = ?",
                    key) is not None:
                continue
            row = {"dataset_id": p["dataset_id"],
                   "row_index": p["row_index"],
                   "attribute_id": p["attribute_id"], "value_id": new}
            project.execute(
                "INSERT INTO dataset_row_attributes "
                "(dataset_id, row_index, attribute_id, value_id) VALUES (?,?,?,?)",
                (row["dataset_id"], row["row_index"],
                 row["attribute_id"], row["value_id"]))
            inserted.append(row)
    if inserted and record:
        new_ids = sorted({r["value_id"] for r in inserted})
        audit_svc.record_command(
            project, "dataset_row_attributes.copy",
            event_type="dataset_row_attribute.copied", item_id=item_id,
            detail={"rows": len(inserted), "value_ids": news},
            forward={"op": "insert_rows", "table": "dataset_row_attributes",
                     "rows": inserted},
            inverse={"op": "delete_rows", "table": "dataset_row_attributes",
                     "where": {"value_id": new_ids}},
        )
    return len(inserted) if record else inserted


def _coerce_bool(value: Any) -> bool:
    """Parse boolean attribute values without Python truthiness surprises."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value in (0, 1):
            return bool(value)
        raise ValueError(f"invalid boolean attribute value: {value!r}")
    if value is None:
        return False
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off", ""}:
        return False
    raise ValueError(f"invalid boolean attribute value: {value!r}")


def create_case(project: Project, name: str, *, parent_id: str | None = None,
                description: str = "", alias: str | None = None,
                created_by: str | None = None,
                item_id: str | None = None) -> dict[str, Any]:
    if parent_id is not None:
        parent = items_svc.require(project, parent_id)
        if parent["type"] not in (ItemType.FOLDER, ItemType.CASE):
            raise ValueError("a case's parent must be a folder or another case")
    props: dict[str, Any] = {}
    if alias is not None:
        if not isinstance(alias, str):
            raise ValueError("alias must be a string or null")
        clean_alias = unicodedata.normalize("NFC", alias.strip())
        if len(clean_alias) > 200:
            raise ValueError("alias must be at most 200 characters")
        if clean_alias:
            props["alias"] = clean_alias
    return items_svc.create(
        project, type=ItemType.CASE, name=name, parent_id=parent_id,
        description=description, props=props or None,
        created_by=created_by, item_id=item_id,
    )


_UNSET = object()


def get_case(project: Project, case_id: str) -> dict[str, Any]:
    return _require_case(project, case_id)


def update_case(project: Project, case_id: str, *,
                name: Any = _UNSET, description: Any = _UNSET,
                alias: Any = _UNSET, parent_id: Any = _UNSET) -> dict[str, Any]:
    """Update case lifecycle fields in one undoable command."""
    if project.readonly:
        raise PermissionError("project is opened read-only")
    case = _require_case(project, case_id)
    if case["system"] or case["readonly"]:
        raise PermissionError("case is read-only")
    updates: dict[str, Any] = {}
    if name is not _UNSET:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("case name must be a non-empty string")
        clean = unicodedata.normalize("NFC", name.strip())
        if "/" in clean or "\\" in clean:
            raise ValueError("case name must not contain '/' or '\\'")
        if len(clean) > 500:
            raise ValueError("case name must be at most 500 characters")
        updates["name"] = clean
    if description is not _UNSET:
        if not isinstance(description, str):
            raise ValueError("description must be a string")
        updates["description"] = description
    if alias is not _UNSET:
        if alias is not None and not isinstance(alias, str):
            raise ValueError("alias must be a string or null")
        clean_alias = unicodedata.normalize("NFC", (alias or "").strip())
        if len(clean_alias) > 200:
            raise ValueError("alias must be at most 200 characters")
        raw_props = case.get("props")
        if isinstance(raw_props, dict):
            props = dict(raw_props)
        else:
            try:
                props = json.loads(raw_props or "{}")
            except (TypeError, ValueError):
                props = {}
            if not isinstance(props, dict):
                props = {}
        if clean_alias:
            props["alias"] = clean_alias
        else:
            props.pop("alias", None)
        updates["props"] = json.dumps(props, ensure_ascii=False, sort_keys=True)
    if parent_id is not _UNSET:
        if parent_id is not None:
            if not isinstance(parent_id, str) or not parent_id.strip():
                raise ValueError("parent_id must be a non-empty string or null")
            parent = items_svc.require(project, parent_id)
            if parent["type"] not in (ItemType.FOLDER, ItemType.CASE):
                raise ValueError("a case's parent must be a folder or another case")
            cursor: str | None = parent_id
            while cursor is not None:
                if cursor == case_id:
                    raise ValueError("cannot move a case into itself or its descendant")
                prow = items_svc.get(project, cursor)
                cursor = prow["parent_id"] if prow else None
        updates["parent_id"] = parent_id
        updates["ordinal"] = items_svc._next_ordinal(project, parent_id)
    if not updates:
        return case
    subtree_before = items_svc.subtree_ids(project, case_id)
    before = items_svc._select_items(project, subtree_before)
    now = utcnow()
    columns = ", ".join(f"{key} = ?" for key in updates)
    with project.transaction():
        project.execute(
            f"UPDATE items SET {columns}, modified_at = ? WHERE id = ?",
            (*updates.values(), now, case_id))
        if "name" in updates or "parent_id" in updates:
            items_svc._refresh_descendant_paths(project, case_id)
        project.touch()
        after = items_svc._select_items(
            project, items_svc.subtree_ids(project, case_id))
        audit_svc.record_command(
            project, "case.update", event_type="case.updated", item_id=case_id,
            detail={"fields": sorted(updates)},
            forward={"op": "restore_rows", "table": "items", "rows": after},
            inverse={"op": "restore_rows", "table": "items", "rows": before},
        )
    return _require_case(project, case_id)


def delete_preview(project: Project, case_id: str) -> dict[str, Any]:
    """Read-only summary of what deleting a case subtree would remove."""
    case = _require_case(project, case_id)
    subtree = items_svc.subtree_ids(project, case_id)
    ph = ",".join("?" for _ in subtree)
    child_cases = int(project.scalar(
        f"SELECT COUNT(*) FROM items WHERE type = 'case' "
        f"AND id IN ({ph}) AND id != ?", [*subtree, case_id]) or 0)
    explicit_links = int(project.scalar(
        f"SELECT COUNT(*) FROM case_source_links "
        f"WHERE case_id IN ({ph}) OR source_id IN ({ph})",
        [*subtree, *subtree]) or 0)
    legacy_sources: set[str] = set()
    for cid in subtree:
        crow = project.query_one("SELECT type FROM items WHERE id = ?", (cid,))
        if crow is not None and crow["type"] == "case":
            for entry in _legacy_attachments(project, cid):
                legacy_sources.add(entry["source_id"])
    legacy_links = len(legacy_sources)
    descendant_text_items = int(project.scalar(
        f"SELECT COUNT(*) FROM items WHERE type IN ('source', 'memo') "
        f"AND id IN ({ph}) AND id != ?", [*subtree, case_id]) or 0)
    attribute_values = int(project.scalar(
        f"SELECT COUNT(*) FROM attribute_values WHERE item_id IN ({ph})",
        subtree) or 0)
    memberships = int(project.scalar(
        f"SELECT COUNT(*) FROM classifications_members WHERE item_id IN ({ph})",
        subtree) or 0)
    dataset_rows = int(project.scalar(
        f"SELECT COUNT(*) FROM dataset_rows WHERE case_id IN ({ph})",
        subtree) or 0)
    consent_links = int(project.scalar(
        f"SELECT COUNT(*) FROM consent_cases WHERE case_id IN ({ph})",
        subtree) or 0)
    source_consent_links = int(project.scalar(
        f"SELECT COUNT(*) FROM source_consents WHERE source_id IN ({ph})",
        subtree) or 0)
    framework_summaries = int(project.scalar(
        f"SELECT COUNT(*) FROM framework_summaries WHERE row_item_id IN ({ph})",
        subtree) or 0)
    blockers: list[str] = []
    if consent_links:
        blockers.append("consent_linked_case")
    if source_consent_links:
        blockers.append("consent_linked_source")
    return {
        "case": {"id": case["id"], "name": case["name"]},
        "counts": {
            "child_cases": child_cases,
            "explicit_source_links": explicit_links,
            "legacy_source_links": legacy_links,
            "descendant_sources": descendant_text_items,
            "source_consent_links": source_consent_links,
            "attribute_values": attribute_values,
            "classification_memberships": memberships,
            "dataset_rows": dataset_rows,
            "consent_links": consent_links,
            "framework_summaries": framework_summaries,
        },
        "blockers": blockers,
        "can_delete": not blockers,
    }


def create_classification(project: Project, name: str, *, kind: str = "case",
                          parent_id: str | None = None,
                          created_by: str | None = None) -> dict[str, Any]:
    """Create a case or file classification."""
    if kind not in ("case", "file"):
        raise ValueError("kind must be 'case' or 'file'")
    return items_svc.create(
        project, type=ItemType.CLASSIFICATION, subtype=kind, name=name,
        parent_id=parent_id, created_by=created_by,
    )


def create_attribute(project: Project, classification_id: str, name: str, *,
                     data_type: str = DataType.TEXT,
                     description: str = "") -> dict[str, Any]:
    cls = items_svc.require(project, classification_id)
    if cls["type"] != ItemType.CLASSIFICATION:
        raise ValueError("attributes belong to a classification item")
    if data_type not in {
        DataType.TEXT, DataType.NUMBER, DataType.INTEGER, DataType.DATE,
        DataType.BOOLEAN, DataType.SINGLE_SELECT, DataType.MULTI_SELECT,
    }:
        raise ValueError(f"unknown attribute data type: {data_type}")
    row = project.query_one(
        "SELECT COALESCE(MAX(ordinal), -1) + 1 AS n FROM attributes WHERE classification_id = ?",
        (classification_id,),
    )
    ordinal = int(row["n"])
    now = utcnow()
    item = items_svc.create(
        project, type=ItemType.ATTRIBUTE, name=name, parent_id=classification_id,
        ordinal=ordinal, description=description, commit=False,
    )
    attr_id = new_id()
    project.execute(
        """INSERT INTO attributes
           (id, classification_id, name, data_type, ordinal, description, created_at, modified_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (attr_id, classification_id, name, data_type, ordinal, description, now, now),
    )
    project.touch()
    item_row = dict(project.query_one("SELECT * FROM items WHERE id = ?", (item["id"],)))
    attr_row = dict(project.query_one("SELECT * FROM attributes WHERE id = ?", (attr_id,)))
    audit_svc.record_command(
        project, "attribute.create", event_type="attribute.created",
        item_id=attr_id,
        detail={"classification_id": classification_id, "name": name,
                "data_type": data_type},
        forward={"ops": [
            {"op": "insert_rows", "table": "items", "rows": [item_row]},
            {"op": "insert_rows", "table": "attributes", "rows": [attr_row]},
        ]},
        inverse={"ops": [
            {"op": "delete_rows", "table": "attributes", "where": {"id": attr_id}},
            {"op": "delete_rows", "table": "items", "where": {"id": item["id"]}},
        ]},
    )
    project.commit()
    return get_attribute(project, attr_id)  # type: ignore[return-value]


def get_attribute(project: Project, attribute_id: str) -> dict[str, Any] | None:
    row = project.query_one("SELECT * FROM attributes WHERE id = ?", (attribute_id,))
    return None if row is None else dict(row)


def list_attributes(project: Project, classification_id: str) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in project.query(
            "SELECT * FROM attributes WHERE classification_id = ? ORDER BY ordinal",
            (classification_id,),
        )
    ]


def assign(project: Project, classification_id: str, item_id: str) -> None:
    cls = items_svc.require(project, classification_id)
    if cls["type"] != ItemType.CLASSIFICATION:
        raise ValueError("not a classification")
    items_svc.require(project, item_id)
    exists = project.query_one(
        "SELECT 1 FROM classifications_members WHERE classification_id = ? AND item_id = ?",
        (classification_id, item_id))
    if exists is not None:
        return
    now = utcnow()
    project.execute(
        """INSERT OR IGNORE INTO classifications_members
           (classification_id, item_id, created_at) VALUES (?,?,?)""",
        (classification_id, item_id, now),
    )
    project.touch()
    row = dict(project.query_one(
        "SELECT * FROM classifications_members WHERE classification_id = ? AND item_id = ?",
        (classification_id, item_id)))
    audit_svc.record_command(
        project, "classification.assign", event_type="classification.assigned",
        item_id=item_id,
        detail={"classification_id": classification_id},
        forward={"ops": [
            {"op": "insert_rows", "table": "classifications_members", "rows": [row]},
        ]},
        inverse={"op": "delete_rows", "table": "classifications_members",
                 "where": {"classification_id": classification_id,
                           "item_id": item_id}},
    )
    project.commit()


def unassign(project: Project, classification_id: str, item_id: str) -> None:
    before_members = [dict(r) for r in project.query(
        "SELECT * FROM classifications_members WHERE classification_id = ? AND item_id = ?",
        (classification_id, item_id))]
    before_values = [dict(r) for r in project.query(
        """SELECT v.* FROM attribute_values v JOIN attributes a ON a.id = v.attribute_id
           WHERE v.item_id = ? AND a.classification_id = ?""",
        (item_id, classification_id))]
    project.execute(
        "DELETE FROM classifications_members WHERE classification_id = ? AND item_id = ?",
        (classification_id, item_id),
    )
    project.execute(
        """DELETE FROM attribute_values WHERE item_id = ? AND attribute_id IN
           (SELECT id FROM attributes WHERE classification_id = ?)""",
        (item_id, classification_id),
    )
    forward_ops = []
    inverse_ops = []
    if before_members:
        forward_ops.append({"op": "delete_rows", "table": "classifications_members",
                            "where": {"classification_id": classification_id,
                                      "item_id": item_id}})
        inverse_ops.append({"op": "insert_rows",
                            "table": "classifications_members",
                            "rows": before_members})
    if before_values:
        forward_ops.append({"op": "delete_rows", "table": "attribute_values",
                            "where": {"id": [v["id"] for v in before_values]}})
        inverse_ops.append({"op": "insert_rows", "table": "attribute_values",
                            "rows": before_values})
    if forward_ops:
        audit_svc.record_command(
            project, "classification.unassign",
            event_type="classification.unassigned", item_id=item_id,
            detail={"classification_id": classification_id,
                    "removed_values": len(before_values)},
            forward={"ops": forward_ops},
            inverse={"ops": inverse_ops},
        )
    project.commit()


def classifications_of(project: Project, item_id: str) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in project.query(
            """SELECT c.* FROM classifications_members m
               JOIN items c ON c.id = m.classification_id
               WHERE m.item_id = ? ORDER BY c.name""",
            (item_id,),
        )
    ]


def set_value(project: Project, attribute_id: str, item_id: str,
              value: Any, *, ordinal: int = 0,
              carry_provenance: bool = True) -> dict[str, Any]:
    """Set (replace) an attribute value for an item.

    For multi-select attributes, call :func:`add_value` repeatedly instead.
    """
    attr = get_attribute(project, attribute_id)
    if attr is None:
        raise KeyError(f"attribute not found: {attribute_id}")
    items_svc.require(project, item_id)
    cls_id = attr["classification_id"]
    with project.transaction():
        if not project.scalar(
            "SELECT 1 FROM classifications_members WHERE classification_id = ? AND item_id = ?",
            (cls_id, item_id),
        ):
            assign(project, cls_id, item_id)

        now = utcnow()
        before = [dict(r) for r in project.query(
            "SELECT * FROM attribute_values WHERE attribute_id = ? AND item_id = ? "
            "AND ordinal = ?", (attribute_id, item_id, ordinal))]
        project.execute(
            "DELETE FROM attribute_values WHERE attribute_id = ? AND item_id = ? AND ordinal = ?",
            (attribute_id, item_id, ordinal),
        )
        vid = new_id()
        cols: dict[str, Any] = {
            "value_text": None, "value_number": None, "value_date": None,
            "value_bool": None, "value_item_id": None, "option_id": None,
        }
        dt = attr["data_type"]
        if value is None:
            pass
        elif dt == DataType.NUMBER:
            try:
                number = float(value)
            except (TypeError, ValueError):
                raise ValueError(
                    f"invalid number attribute value: {value!r}") from None
            if not math.isfinite(number):
                raise ValueError(
                    f"invalid number attribute value: {value!r}")
            cols["value_number"] = number
            cols["value_text"] = str(value)
        elif dt == DataType.INTEGER:
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                raise ValueError(f"invalid integer attribute value: {value!r}")
            text_int = str(value).strip()
            if not re.fullmatch(r"[+-]?\d+", text_int):
                raise ValueError(f"invalid integer attribute value: {value!r}")
            ival = int(text_int)
            cols["value_text"] = str(ival)
            cols["value_number"] = (
                float(ival) if abs(ival) <= 2 ** 53 else None)
        elif dt == DataType.BOOLEAN:
            b = _coerce_bool(value)
            cols["value_bool"] = 1 if b else 0
            cols["value_text"] = "true" if b else "false"
        elif dt == DataType.DATE:
            if not isinstance(value, str) or not re.fullmatch(
                    r"\d{4}-\d{1,2}-\d{1,2}", value.strip()):
                raise ValueError(
                    f"invalid date attribute value: {value!r}; "
                    "expected YYYY-MM-DD")
            try:
                _date.fromisoformat(value.strip())
            except ValueError:
                raise ValueError(
                    f"invalid date attribute value: {value!r}; "
                    "expected YYYY-MM-DD") from None
            text_date = value.strip()
            cols["value_date"] = text_date
            cols["value_text"] = text_date
        else:
            all_opts = list(project.query(
                "SELECT id, label, value_key, active FROM attribute_options "
                "WHERE attribute_id = ? ORDER BY ordinal, id", (attribute_id,)))
            active_opts = [o for o in all_opts if int(o["active"] or 0) == 1]
            label = str(value)
            want = _norm_option(label)
            if all_opts:
                match = next(
                    (o for o in active_opts
                     if _norm_option(o["label"]) == want
                     or (o["value_key"] is not None
                         and _norm_option(o["value_key"]) == want)), None)
                if match is None:
                    retired = next(
                        (o for o in all_opts
                         if int(o["active"] or 0) != 1
                         and (_norm_option(o["label"]) == want
                              or (o["value_key"] is not None
                                  and _norm_option(o["value_key"]) == want))),
                        None)
                    if retired is not None:
                        raise ValueError(
                            f"option {retired['label']!r} is retired for "
                            f"attribute {attr['name']!r}")
                    allowed = ", ".join(o["label"] for o in active_opts)
                    raise ValueError(
                        f"invalid option value {label!r} for attribute "
                        f"{attr['name']!r}; allowed: {allowed}")
                cols["option_id"] = match["id"]
                label = match["label"]
            cols["value_text"] = label
        project.execute(
            """INSERT INTO attribute_values
               (id, attribute_id, item_id, value_text, value_number, value_date,
                value_bool, value_item_id, option_id, ordinal, created_at,
                modified_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                vid, attribute_id, item_id, cols["value_text"], cols["value_number"],
                cols["value_date"], cols["value_bool"], cols["value_item_id"],
                cols["option_id"], ordinal, now, now,
            ),
        )
        project.touch()
        after = [dict(r) for r in project.query(
            "SELECT * FROM attribute_values WHERE attribute_id = ? AND item_id = ? "
            "AND ordinal = ?", (attribute_id, item_id, ordinal))]
        where = {"attribute_id": attribute_id, "item_id": item_id,
                 "ordinal": ordinal}
        # Replacing a survey-derived value (even with the identical value)
        # must keep row provenance on the replacement value id, recorded in
        # the SAME undoable command as the value replacement.
        prov_rows: list[dict[str, Any]] = []
        if before and carry_provenance:
            copied = copy_value_provenance(
                project, [r.get("id") for r in before], [vid],
                item_id=item_id, record=False)
            prov_rows = copied if isinstance(copied, list) else []
        fwd_ops: list[dict[str, Any]] = [{
            "op": "replace_rows", "table": "attribute_values",
            "where": where, "rows": after}]
        inv_ops: list[dict[str, Any]] = [{
            "op": "replace_rows", "table": "attribute_values",
            "where": where, "rows": before}]
        if prov_rows:
            fwd_ops.append({"op": "insert_rows",
                            "table": "dataset_row_attributes",
                            "rows": prov_rows})
            inv_ops.append({"op": "delete_rows",
                            "table": "dataset_row_attributes",
                            "where": {"value_id": [vid]}})
        audit_svc.record_command(
            project, "attribute_value.set", event_type="attribute_value.set",
            item_id=item_id,
            detail={"attribute_id": attribute_id, "value": value,
                    "ordinal": ordinal, "replaced": len(before)},
            forward={"ops": fwd_ops} if prov_rows else fwd_ops[0],
            inverse={"ops": inv_ops} if prov_rows else inv_ops[0],
        )
    row = project.query_one("SELECT * FROM attribute_values WHERE id = ?", (vid,))
    return dict(row) if row else {}


def clear_value(project: Project, attribute_id: str, item_id: str,
                *, ordinal: int = 0) -> dict[str, Any]:
    """Remove stored value(s) for an attribute/item/ordinal (undoable)."""
    attr = get_attribute(project, attribute_id)
    if attr is None:
        raise KeyError(f"attribute not found: {attribute_id}")
    items_svc.require(project, item_id)
    with project.transaction():
        before = [dict(r) for r in project.query(
            "SELECT * FROM attribute_values WHERE attribute_id = ? "
            "AND item_id = ? AND ordinal = ? ORDER BY id",
            (attribute_id, item_id, ordinal))]
        if not before:
            return {"cleared": 0, "attribute_id": attribute_id,
                    "item_id": item_id, "ordinal": ordinal}
        ids = [r["id"] for r in before]
        project.execute(
            f"DELETE FROM attribute_values WHERE id IN ({','.join('?' for _ in ids)})",
            ids)
        project.touch()
        audit_svc.record_command(
            project, "attribute_value.clear",
            event_type="attribute_value.cleared", item_id=item_id,
            detail={"attribute_id": attribute_id, "ordinal": ordinal,
                    "cleared": len(before)},
            forward={"op": "delete_rows", "table": "attribute_values",
                     "where": {"id": ids}},
            inverse={"op": "insert_rows", "table": "attribute_values",
                     "rows": before},
        )
    return {"cleared": len(before), "attribute_id": attribute_id,
            "item_id": item_id, "ordinal": ordinal}


def values_for_item(project: Project, item_id: str) -> list[dict[str, Any]]:
    rows = project.query(
        """SELECT v.*, a.name AS attribute_name, a.data_type,
                  a.classification_id
           FROM attribute_values v JOIN attributes a ON a.id = v.attribute_id
           WHERE v.item_id = ? ORDER BY a.ordinal, v.ordinal""",
        (item_id,),
    )
    return [dict(r) for r in rows]


def value_as_display(v: dict[str, Any]) -> str | None:
    if v.get("value_text") is not None:
        return v["value_text"]
    for k in ("value_number", "value_date", "value_bool"):
        if v.get(k) is not None:
            return str(v[k])
    return None


def distinct_values(project: Project, attribute_id: str) -> list[str]:
    rows = project.query(
        "SELECT DISTINCT value_text FROM attribute_values WHERE attribute_id = ? AND value_text IS NOT NULL ORDER BY value_text",
        (attribute_id,),
    )
    return [r["value_text"] for r in rows]


# -- Case <-> source/memo bindings (GAP-CASE-02) ---------------------------

LINK_KINDS = ("whole", "span", "row")


def _require_case(project: Project, case_id: str) -> dict[str, Any]:
    item = items_svc.get(project, case_id)
    if item is None or item["type"] != ItemType.CASE:
        raise KeyError(f"case not found: {case_id}")
    return item


def _require_text_target(project: Project, source_id: str) -> dict[str, Any]:
    item = items_svc.get(project, source_id)
    if item is None:
        raise KeyError(f"source not found: {source_id}")
    if item["type"] not in ("source", "memo"):
        raise ValueError("target must be a source or memo")
    return item


def _source_plain(project: Project, source_id: str) -> str:
    return project.scalar(
        "SELECT plain_text FROM sources WHERE item_id = ?", (source_id,)) or ""


def _dataset_bounds(project: Project, source_id: str) -> dict[str, Any]:
    raw = project.scalar(
        "SELECT metadata FROM sources WHERE item_id = ?", (source_id,)) or "{}"
    try:
        meta = json.loads(raw)
    except (TypeError, ValueError):
        meta = None
    out: dict[str, Any] = {"row_count": None, "column_count": None}
    if not isinstance(meta, dict):
        return out
    for key in ("row_count", "n_rows", "num_rows"):
        value = meta.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            out["row_count"] = value
            break
    rows = meta.get("rows")
    if out["row_count"] is None and isinstance(rows, list):
        out["row_count"] = len(rows)
    headers = meta.get("headers")
    if out["column_count"] is None and isinstance(headers, list):
        out["column_count"] = len(headers)
    for key in ("column_count", "n_cols", "num_cols"):
        value = meta.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            out["column_count"] = value
            break
    return out


def dataset_row_source(project: Project, dataset_source_id: str,
                       row_index: int) -> str | None:
    """Response source id for a per-response dataset row (None when absent)."""
    if not project.scalar(
            "SELECT 1 FROM datasets WHERE source_id = ?", (dataset_source_id,)):
        return None
    row = project.query_one(
        "SELECT source_id FROM dataset_rows WHERE dataset_id = ? AND row_index = ?",
        (dataset_source_id, int(row_index)))
    return row["source_id"] if row and row["source_id"] else None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _normalise_span_range(entry: Any) -> tuple[int, int]:
    if isinstance(entry, dict):
        start = entry.get("start_x", entry.get("start"))
        length = entry.get("length_x", entry.get("length"))
    elif isinstance(entry, (list, tuple)) and len(entry) == 2:
        start, length = entry
    else:
        raise ValueError("span entries must be {start_x, length_x} or [start, length]")
    if not _is_int(start) or not _is_int(length):
        raise ValueError("span start_x and length_x must be integers")
    if start < 0:
        raise ValueError("span start must be non-negative")
    if length <= 0:
        raise ValueError("span length must be positive")
    return start, length


def _normalise_row_range(entry: Any) -> tuple[int, int, int | None, int | None]:
    if not isinstance(entry, dict):
        raise ValueError("row entries must be objects")
    sy = entry.get("start_y")
    ly = entry.get("length_y")
    sz = entry.get("start_z")
    lz = entry.get("length_z")
    if not _is_int(sy) or not _is_int(ly):
        raise ValueError("row start_y and length_y must be integers")
    if sy < 0:
        raise ValueError("row start_y must be non-negative")
    if ly <= 0:
        raise ValueError("row length_y must be positive")
    if (sz is None) != (lz is None):
        raise ValueError("row start_z and length_z must be provided together")
    if sz is not None:
        if not _is_int(sz) or not _is_int(lz):
            raise ValueError("row start_z and length_z must be integers")
        if sz < 0 or lz <= 0:
            raise ValueError("row column range must be non-negative with positive length")
    return sy, ly, sz, lz


def _range_entries(raw: Any, source_ids: list[str], source_id: str,
                   *, single_key: bool) -> list[Any]:
    if isinstance(raw, dict):
        if "source_id" in raw and source_id in raw:
            return list(raw[source_id])
        if single_key and (
                "start_x" in raw or "start" in raw
                or "start_y" in raw or "length_y" in raw):
            return [raw]
        if source_id in raw:
            return list(raw[source_id])
        return []
    if isinstance(raw, list):
        if not raw:
            return []
        tagged = [x for x in raw if isinstance(x, dict) and "source_id" in x]
        if tagged:
            out = []
            for entry in tagged:
                if entry.get("source_id") == source_id:
                    item = dict(entry)
                    item.pop("source_id", None)
                    out.append(item)
            return out
        if len(source_ids) == 1:
            return list(raw)
        if len(raw) == len(source_ids):
            idx = source_ids.index(source_id)
            value = raw[idx]
            if isinstance(value, list):
                return list(value)
            return [value]
        return list(raw)
    return []


def _link_row(project: Project, case_id: str, source_id: str,
              link_kind: str, *, start_x: int | None = None,
              length_x: int | None = None, start_y: int | None = None,
              length_y: int | None = None, start_z: int | None = None,
              length_z: int | None = None, created_by: str | None = None,
              now: str | None = None) -> dict[str, Any]:
    now = now or utcnow()
    return {
        "id": new_id(), "case_id": case_id, "source_id": source_id,
        "link_kind": link_kind,
        "start_x": start_x, "length_x": length_x,
        "start_y": start_y, "length_y": length_y,
        "start_z": start_z, "length_z": length_z,
        "created_at": now, "modified_at": now,
        "created_by": created_by, "modified_by": created_by,
    }


def _link_tuple(row: dict[str, Any]) -> tuple:
    return (
        row["case_id"], row["source_id"], row["link_kind"],
        row.get("start_x"), row.get("length_x"),
        row.get("start_y"), row.get("length_y"),
        row.get("start_z"), row.get("length_z"),
    )


def link_sources(project: Project, case_id: str, source_ids: list[str], *,
                 link_kind: str = "whole", spans: Any = None,
                 rows: Any = None, created_by: str | None = None,
                 skip_duplicates: bool = True) -> dict[str, Any]:
    """Attach sources/memos to a case with explicit whole/span/row bindings."""
    _require_case(project, case_id)
    if link_kind not in LINK_KINDS:
        raise ValueError("link_kind must be one of: " + ", ".join(LINK_KINDS))
    if not isinstance(source_ids, list) or not source_ids:
        raise ValueError("source_ids must be a non-empty list")
    if len(source_ids) > 1000:
        raise ValueError("too many sources in one request (max 1000)")
    if len(set(source_ids)) != len(source_ids):
        source_ids = list(dict.fromkeys(source_ids))
    if link_kind == "span" and rows:
        raise ValueError("spans and rows cannot be combined")
    if link_kind == "row" and spans:
        raise ValueError("spans and rows cannot be combined")
    if link_kind == "whole" and (spans or rows):
        raise ValueError("spans/rows are only valid for span/row links")
    if link_kind == "span" and spans is None:
        raise ValueError("spans are required for span links")
    if link_kind == "row" and rows is None:
        raise ValueError("rows are required for row links")
    for sid in source_ids:
        _require_text_target(project, sid)

    existing = {
        _link_tuple(dict(r)): dict(r) for r in project.query(
            "SELECT * FROM case_source_links WHERE case_id = ?", (case_id,))
    }
    created: list[dict[str, Any]] = []
    duplicates: list[dict[str, Any]] = []
    now = utcnow()
    for sid in source_ids:
        entries: list[dict[str, Any]] = []
        if link_kind == "whole":
            entries.append(_link_row(
                project, case_id, sid, "whole", created_by=created_by, now=now))
        elif link_kind == "span":
            text_len = len(_source_plain(project, sid))
            raw_entries = _range_entries(spans, source_ids, sid,
                                         single_key=True)
            if not raw_entries:
                raise ValueError("spans are required for span links")
            for entry in raw_entries:
                start_x, length_x = _normalise_span_range(entry)
                if start_x + length_x > text_len:
                    raise ValueError("span exceeds source text bounds")
                entries.append(_link_row(
                    project, case_id, sid, "span", start_x=start_x,
                    length_x=length_x, created_by=created_by, now=now))
        else:
            bounds = _dataset_bounds(project, sid)
            raw_entries = _range_entries(rows, source_ids, sid,
                                         single_key=True)
            if not raw_entries:
                raise ValueError("rows are required for row links")
            for entry in raw_entries:
                sy, ly, sz, lz = _normalise_row_range(entry)
                if bounds["row_count"] is not None \
                        and sy + ly > bounds["row_count"]:
                    raise ValueError("row range exceeds dataset rows")
                if bounds["column_count"] is not None and sz is not None \
                        and sz + lz > bounds["column_count"]:
                    raise ValueError("row column range exceeds dataset columns")
                entries.append(_link_row(
                    project, case_id, sid, "row", start_y=sy, length_y=ly,
                    start_z=sz, length_z=lz, created_by=created_by, now=now))
        for row in entries:
            key = _link_tuple(row)
            if key in existing and skip_duplicates:
                duplicates.append(existing[key])
                continue
            created.append(row)
            existing[key] = row

    if created:
        with project.transaction():
            for row in created:
                project.execute(
                    """INSERT INTO case_source_links
                       (id, case_id, source_id, link_kind, start_x, length_x,
                        start_y, length_y, start_z, length_z, created_at,
                        modified_at, created_by, modified_by)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (row["id"], row["case_id"], row["source_id"],
                     row["link_kind"], row["start_x"], row["length_x"],
                     row["start_y"], row["length_y"], row["start_z"],
                     row["length_z"], row["created_at"], row["modified_at"],
                     row["created_by"], row["modified_by"]))
            project.touch()
            audit_svc.record_command(
                project, "case.link", event_type="case.linked",
                item_id=case_id,
                detail={"case_id": case_id, "created": len(created),
                        "duplicates": len(duplicates),
                        "link_kind": link_kind},
                forward={"ops": [{"op": "insert_rows",
                                  "table": "case_source_links",
                                  "rows": created}]},
                inverse={"ops": [{"op": "delete_rows",
                                  "table": "case_source_links",
                                  "where": {"id": [r["id"] for r in created]}}]},
            )
    return {"links": created, "created": len(created),
            "duplicates": len(duplicates)}


def unlink_sources(project: Project, case_id: str, *,
                   link_ids: list[str] | None = None,
                   source_ids: list[str] | None = None,
                   _allow_legacy_reactivation: bool = False) -> dict[str, Any]:
    _require_case(project, case_id)
    if not link_ids and not source_ids:
        raise ValueError("specify link_ids or source_ids")
    clauses: list[str] = ["case_id = ?"]
    params: list[Any] = [case_id]
    if link_ids:
        if any(not isinstance(v, str) or not v.strip() for v in link_ids):
            raise ValueError("link_ids must contain non-empty strings")
        ph = ",".join("?" for _ in link_ids)
        clauses.append(f"id IN ({ph})")
        params.extend(link_ids)
    if source_ids:
        if any(not isinstance(v, str) or not v.strip() for v in source_ids):
            raise ValueError("source_ids must contain non-empty strings")
        ph = ",".join("?" for _ in source_ids)
        clauses.append(f"source_id IN ({ph})")
        params.extend(source_ids)
    rows = [dict(r) for r in project.query(
        f"SELECT * FROM case_source_links WHERE {' AND '.join(clauses)} "
        "ORDER BY id", params)]
    if not rows:
        return {"unlinked": 0, "links": []}
    ids = [r["id"] for r in rows]
    if not _allow_legacy_reactivation:
        remaining = [dict(r) for r in project.query(
            "SELECT id FROM case_source_links WHERE case_id = ? "
            f"AND id NOT IN ({','.join('?' for _ in ids)})",
            [case_id, *ids])]
        if not remaining:
            legacy = _legacy_attachments(project, case_id)
            legacy_ids = [entry["source_id"] for entry in legacy]
            licensed: list[str] = []
            if legacy_ids:
                ph = ",".join("?" for _ in legacy_ids)
                licensed = [r["source_id"] for r in project.query(
                    f"SELECT DISTINCT source_id FROM source_consents "
                    f"WHERE source_id IN ({ph})", legacy_ids)]
            if licensed:
                names = []
                for source_id in licensed:
                    item = items_svc.get(project, source_id)
                    names.append((item or {}).get("name") or source_id)
                raise ConflictError(
                    "unlink would reactivate ignored legacy consent for: "
                    + ", ".join(sorted(set(names)))
                    + "; materialize or remove the legacy binding first")
    with project.transaction():
        project.execute(
            f"DELETE FROM case_source_links WHERE id IN ({','.join('?' for _ in ids)})",
            ids)
        project.touch()
        audit_svc.record_command(
            project, "case.unlink", event_type="case.unlinked", item_id=case_id,
            detail={"case_id": case_id, "unlinked": len(rows)},
            forward={"ops": [{"op": "delete_rows", "table": "case_source_links",
                              "where": {"id": ids}}]},
            inverse={"ops": [{"op": "insert_rows", "table": "case_source_links",
                              "rows": rows}]},
        )
    return {"unlinked": len(rows), "links": rows}


def _source_summary(project: Project, source_id: str) -> dict[str, Any]:
    row = project.query_one(
        """SELECT i.id, i.name, i.type, i.hierarchical_name, i.description,
                  s.format, s.word_count, s.char_count, s.metadata
           FROM items i LEFT JOIN sources s ON s.item_id = i.id
           WHERE i.id = ?""", (source_id,))
    if row is None:
        return {"id": source_id, "name": "", "path": "", "type": None}
    d = dict(row)
    return {
        "id": d["id"], "name": d["name"], "path": d["hierarchical_name"],
        "item_type": d["type"], "format": d["format"],
        "word_count": d["word_count"], "char_count": d["char_count"],
        "item_type": d["type"],
    }


def _legacy_attachments(project: Project, case_id: str) -> list[dict[str, Any]]:
    rows = project.query("SELECT id, parent_id, type FROM items")
    parents = {r["id"]: r["parent_id"] for r in rows}
    text_types = {r["id"] for r in rows if r["type"] in ("source", "memo")}
    suppressed: set[str] = set()
    props_row = project.query_one(
        "SELECT props FROM items WHERE id = ?", (case_id,))
    if props_row is not None and props_row["props"]:
        try:
            props_obj = json.loads(props_row["props"])
        except (TypeError, ValueError):
            props_obj = None
        if isinstance(props_obj, dict):
            raw_supp = props_obj.get("privacy_suppressed_legacy_ids")
            if isinstance(raw_supp, list):
                suppressed = {str(x) for x in raw_supp if isinstance(x, str)}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for source_id in sorted(text_types):
        if source_id in suppressed:
            continue
        seen_chain: set[str] = {source_id}
        parent = parents.get(source_id)
        while parent and parent not in seen_chain:
            if parent == case_id:
                out.append({"source_id": source_id, "kind": "whole",
                            "origin": "legacy_parent", "legacy": True})
                seen.add(source_id)
                break
            seen_chain.add(parent)
            parent = parents.get(parent)
    for link in project.query(
            "SELECT from_item_id, to_item_id FROM links "
            "WHERE kind = 'relationship' ORDER BY id"):
        a, b = link["from_item_id"], link["to_item_id"]
        other = None
        if a == case_id and b in text_types:
            other = b
        elif b == case_id and a in text_types:
            other = a
        if other is not None and other not in seen and other not in suppressed:
            out.append({"source_id": other, "kind": "whole",
                        "origin": "legacy_relationship", "legacy": True})
            seen.add(other)
    return out


def list_source_links(project: Project, case_id: str) -> dict[str, Any]:
    _require_case(project, case_id)
    explicit_rows = [dict(r) for r in project.query(
        "SELECT * FROM case_source_links WHERE case_id = ? "
        "ORDER BY source_id, link_kind, start_x, start_y, id", (case_id,))]
    explicit_sources = {r["source_id"] for r in explicit_rows}
    links = []
    for row in explicit_rows:
        links.append({**row, "source": _source_summary(project, row["source_id"])})
    legacy = []
    for entry in _legacy_attachments(project, case_id):
        legacy.append({
            **entry,
            "ignored": bool(explicit_sources),
            "source": _source_summary(project, entry["source_id"]),
        })
    effective = (set(explicit_sources) if explicit_sources
                 else {x["source_id"] for x in legacy})
    # Imported case-target coding references are first-class attachments too
    # (they appear as case_ref entries in attachment_map).
    case_refs = {r["source_id"] for r in project.query(
        "SELECT DISTINCT source_id FROM coding_references WHERE code_id = ?",
        (case_id,))}
    return {"case_id": case_id, "links": links, "legacy_links": legacy,
            "explicit_count": len(links),
            "legacy_count": len(legacy),
            "case_ref_sources": sorted(case_refs),
            "effective_sources": sorted(effective | case_refs)}


def source_links_for(project: Project, source_id: str) -> list[dict[str, Any]]:
    items_svc.require(project, source_id)
    rows = [dict(r) for r in project.query(
        """SELECT l.*, i.name AS case_name,
                  i.hierarchical_name AS case_path
           FROM case_source_links l JOIN items i ON i.id = l.case_id
           WHERE l.source_id = ? ORDER BY i.hierarchical_name, l.id""",
        (source_id,))]
    return rows


def attachment_map(project: Project, case_ids: list[str]) -> dict[str, Any]:
    """Canonical resolver for case attachments (explicit > legacy + case refs)."""
    out: dict[str, Any] = {}
    for case_id in case_ids:
        _require_case(project, case_id)
        warnings: list[str] = []
        attachments: list[dict[str, Any]] = []
        explicit_rows = [dict(r) for r in project.query(
            "SELECT * FROM case_source_links WHERE case_id = ? ORDER BY id",
            (case_id,))]
        explicit_sources = {r["source_id"] for r in explicit_rows}
        if explicit_rows:
            for row in explicit_rows:
                kind = row["link_kind"]
                ranges: list[dict[str, Any]] = []
                if kind == "whole":
                    text_len = len(_source_plain(project, row["source_id"]))
                    ranges = ([{"start": 0, "length": text_len}] if text_len
                              else [])
                elif kind == "span":
                    ranges = [{"start": row["start_x"],
                               "length": row["length_x"]}]
                else:
                    ranges = [{"start_y": row["start_y"],
                               "length_y": row["length_y"],
                               "start_z": row["start_z"],
                               "length_z": row["length_z"]}]
                attachments.append({
                    "id": row["id"], "kind": kind,
                    "source_id": row["source_id"], "ranges": ranges,
                    "origin": "explicit", "legacy": False})
                if kind == "whole" and not _source_plain(project, row["source_id"]):
                    warnings.append(f"source_has_no_text:{row['source_id']}")
            legacy = _legacy_attachments(project, case_id)
            ignored = [x for x in legacy
                       if x["source_id"] not in explicit_sources]
            if ignored or legacy:
                if legacy:
                    warnings.append("ignored_legacy_bindings")
        else:
            for entry in _legacy_attachments(project, case_id):
                kind = "whole"
                text_len = len(_source_plain(project, entry["source_id"]))
                ranges = ([{"start": 0, "length": text_len}] if text_len
                          else [])
                attachments.append({
                    "kind": kind, "source_id": entry["source_id"],
                    "ranges": ranges, "origin": entry["origin"],
                    "legacy": True})
                if not text_len:
                    warnings.append(f"source_has_no_text:{entry['source_id']}")
        # Direct case-target coding references are always part of the map.
        refs = [dict(r) for r in project.query(
            """SELECT * FROM coding_references WHERE code_id = ?
               ORDER BY source_id, start_x, start_y, id""", (case_id,))]
        for ref in refs:
            if ref.get("start_y") is not None:
                rz = ref.get("start_z")
                attachments.append({
                    "kind": "row", "source_id": ref["source_id"],
                    "ranges": [{"start_y": ref.get("start_y"),
                                "length_y": ref.get("length_y") or 1,
                                "start_z": rz,
                                "length_z": 1 if rz is not None else None,
                                "region_id": ref.get("region_id"),
                                "reference_id": ref["id"]}],
                    "origin": "case_ref", "legacy": False})
            else:
                attachments.append({
                    "kind": "span", "source_id": ref["source_id"],
                    "ranges": [{"start": ref["start_x"],
                                "length": ref["length_x"],
                                "start_y": None,
                                "region_id": ref.get("region_id"),
                                "reference_id": ref["id"]}],
                    "origin": "case_ref", "legacy": False})
        out[case_id] = {
            "attachments": attachments,
            "warnings": sorted(set(warnings)),
            "sources": sorted({a["source_id"] for a in attachments}),
        }
    return out


def linked_sources(project: Project, case_id: str) -> list[str]:
    mapping = attachment_map(project, [case_id])
    return list(mapping[case_id]["sources"])


def create_cases_from_sources(project: Project, source_ids: list[str], *,
                              classification_id: str | None = None,
                              parent_id: str | None = None,
                              naming: str = "source_name",
                              link_kind: str = "whole",
                              existing: str = "skip",
                              create_missing_classification: bool = False,
                              created_by: str | None = None) -> dict[str, Any]:
    """Create one case per source and bind it explicitly (one undo group)."""
    if not isinstance(source_ids, list) or not source_ids:
        raise ValueError("source_ids must be a non-empty list")
    if len(source_ids) > 1000:
        raise ValueError("too many sources in one request (max 1000)")
    if naming not in ("source_name", "source_title"):
        raise ValueError("naming must be source_name or source_title")
    if existing not in ("skip", "reuse", "error"):
        raise ValueError("existing must be skip, reuse or error")
    if link_kind != "whole":
        raise ValueError("create_cases_from_sources supports whole links only")
    if parent_id is not None:
        parent = items_svc.require(project, parent_id)
        if parent["type"] != ItemType.FOLDER:
            raise ValueError("a case parent must be a folder")
    if classification_id is not None:
        cls = items_svc.require(project, classification_id)
        if cls["type"] != ItemType.CLASSIFICATION:
            raise ValueError("classification not found or not a classification")
    for sid in source_ids:
        _require_text_target(project, sid)

    # Existing whole binding: explicit link to any case, or legacy parent case.
    existing_by_source: dict[str, str] = {}
    for row in project.query(
            "SELECT case_id, source_id FROM case_source_links "
            "WHERE link_kind = 'whole' ORDER BY id"):
        existing_by_source.setdefault(row["source_id"], row["case_id"])
    items_rows = {r["id"]: dict(r) for r in project.query(
        "SELECT id, parent_id, type FROM items")}
    for sid in source_ids:
        if sid in existing_by_source:
            continue
        cur = items_rows.get(sid)
        seen: set[str] = {sid}
        parent = cur.get("parent_id") if cur else None
        while parent and parent not in seen:
            prow = items_rows.get(parent)
            if prow is None:
                break
            if prow["type"] == "case":
                existing_by_source[sid] = parent
                break
            seen.add(parent)
            parent = prow.get("parent_id")
    conflicts = [sid for sid in source_ids if sid in existing_by_source]
    if conflicts and existing == "error":
        raise ConflictError(
            "source(s) already bound to a case: " + ", ".join(conflicts))

    created: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    with project.transaction():
        with audit_svc.command_group(
                project, "case.create_from_sources", target_id=parent_id) as _g:
            for sid in source_ids:
                if sid in existing_by_source:
                    case_id = existing_by_source[sid]
                    if existing == "reuse":
                        links = [dict(r) for r in project.query(
                            "SELECT * FROM case_source_links WHERE case_id = ? "
                            "AND source_id = ? AND link_kind = 'whole'",
                            (case_id, sid))]
                        if not links:
                            linked = link_sources(
                                project, case_id, [sid], link_kind="whole",
                                created_by=created_by)
                            links = linked["links"]
                        created.append({
                            "case": items_svc.get(project, case_id),
                            "link": links[0] if links else None,
                            "reused": True})
                    else:
                        skipped.append({"source_id": sid, "case_id": case_id})
                    continue
                source_item = items_svc.get(project, sid) or {}
                cname = source_item.get("name") or sid
                if naming == "source_title":
                    stem = cname.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
                    if "." in stem:
                        stem = stem.rsplit(".", 1)[0]
                    if stem.strip():
                        cname = stem
                # Ensure a unique sibling case name for generated cases.
                base = cname.strip() or "Case"
                candidate = base
                suffix = 2
                siblings = {unicodedata.normalize("NFC", (r["name"] or "")).casefold()
                            for r in project.query(
                                "SELECT name FROM items WHERE type = 'case' "
                                "AND parent_id IS ?", (parent_id,))}
                while unicodedata.normalize("NFC", candidate).casefold() in siblings:
                    candidate = f"{base} ({suffix})"
                    suffix += 1
                case = create_case(project, candidate, parent_id=parent_id,
                                   created_by=created_by)
                if classification_id is not None:
                    assign(project, classification_id, case["id"])
                linked = link_sources(
                    project, case["id"], [sid], link_kind="whole",
                    created_by=created_by)
                created.append({"case": case,
                                "link": linked["links"][0] if linked["links"] else None})
    return {"created": created, "skipped": skipped}


def backfill_legacy_links(project: Project, *, dry_run: bool = False) -> dict[str, Any]:
    """Materialize legacy whole-source attachments into explicit links.

    Idempotent: cases with existing explicit links are skipped, and sources
    attached to more than one legacy case are reported rather than guessed.
    """
    cases = items_svc.list_by_type(project, ItemType.CASE)
    candidates: dict[tuple[str, str], str] = {}
    source_cases: dict[str, list[str]] = {}
    for case in cases:
        case_id = case["id"]
        has_explicit = project.query_one(
            "SELECT 1 FROM case_source_links WHERE case_id = ? LIMIT 1",
            (case_id,)) is not None
        if has_explicit:
            continue
        for entry in _legacy_attachments(project, case_id):
            sid = entry["source_id"]
            candidates[(case_id, sid)] = entry["origin"]
            source_cases.setdefault(sid, []).append(case_id)
    ambiguous = {sid for sid, cids in source_cases.items() if len(cids) > 1}
    planned = [{"case_id": cid, "source_id": sid, "origin": origin}
               for (cid, sid), origin in sorted(candidates.items())
               if sid not in ambiguous]
    skipped = [{"source_id": sid, "case_ids": sorted(cids),
                "reason": "multi_case_legacy_attachment"}
               for sid, cids in sorted(source_cases.items())
               if sid in ambiguous]
    if dry_run:
        return {"dry_run": True, "links": planned, "would_create": len(planned),
                "skipped": skipped}
    created: list[dict[str, Any]] = []
    with project.transaction():
        with audit_svc.command_group(
                project, "case.link.backfill", target_id=None) as _g:
            for entry in planned:
                result = link_sources(project, entry["case_id"],
                                      [entry["source_id"]], link_kind="whole")
                created.extend(result["links"])
    return {"dry_run": False, "links": created, "created": len(created),
            "skipped": skipped}


# -- Classification sheet export / import (GAP-CASE-09) -------------------

SHEET_FORMATS = ("csv", "tsv", "xlsx")


_SHEET_MAX_ROWS = 50_000
_SHEET_MAX_COLS = 500


def _sheet_parse(project: Project, data: bytes, filename: str) -> list[list[str]]:
    """Parse an uploaded CSV/TSV/XLSX sheet into a rectangular string grid."""
    name = (filename or "").lower()
    if "-sheet-masked" in name or "-sheet-consented" in name:
        raise ValueError(
            "masked/consented sheet exports cannot be re-imported safely; "
            "export without masking for editing")
    if name.endswith(".xlsx"):
        from . import datasets as datasets_svc
        try:
            rows, _sheet_name, _names, _warnings = datasets_svc._xlsx_sheets(data, None)
        except Exception as exc:
            raise ValueError(f"could not read XLSX sheet: {exc}") from exc
        grid = [[str(c) if c is not None else "" for c in row] for row in rows]
    elif name.endswith(".xls"):
        raise ValueError("legacy .xls is not supported; save as .xlsx or CSV")
    else:
        text = data.decode("utf-8-sig", errors="replace")
        delimiter = "\t" if name.endswith(".tsv") else ","
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
            delimiter = dialect.delimiter
        except csv.Error:
            pass
        old_limit = csv.field_size_limit()
        try:
            csv.field_size_limit(max(old_limit, 2_000_000))
            reader = csv.reader(io.StringIO(text), delimiter=delimiter)
            grid = []
            for idx, row in enumerate(reader, start=1):
                if idx > _SHEET_MAX_ROWS:
                    raise ValueError(
                        f"sheet exceeds maximum row limit ({_SHEET_MAX_ROWS})")
                grid.append([_sheet_unprotect_csv_cell(str(cell))
                             for cell in row])
        except csv.Error as exc:
            raise ValueError(f"could not parse delimited sheet: {exc}") from exc
        finally:
            csv.field_size_limit(old_limit)
    if grid and any(str(h).strip().casefold() == "__qualix_redaction"
                    for h in grid[0]):
        raise ValueError(
            "masked/consented sheet exports cannot be re-imported safely; "
            "export without masking for editing")
    if len(grid) > _SHEET_MAX_ROWS:
        raise ValueError(f"sheet exceeds maximum row limit ({_SHEET_MAX_ROWS})")
    if any(len(row) > _SHEET_MAX_COLS for row in grid):
        raise ValueError(f"sheet exceeds maximum column limit ({_SHEET_MAX_COLS})")
    return grid


_SHEET_CSV_DANGEROUS = "=+-@\t\r"


def _sheet_safe_csv_cell(value: str) -> str:
    if re.fullmatch(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", value):
        return value
    if value and value[0] in _SHEET_CSV_DANGEROUS:
        return "'" + value
    # Escape genuine leading apostrophes that would otherwise be
    # indistinguishable from the formula-safety prefix below.
    if len(value) >= 2 and value[0] == "'" \
            and value[1] in _SHEET_CSV_DANGEROUS + "'":
        return "'" + value
    return value


def _sheet_unprotect_csv_cell(value: str) -> str:
    """Undo the spreadsheet formula-safety prefix added by sheet export."""
    if len(value) >= 2 and value[0] == "'" \
            and value[1] in _SHEET_CSV_DANGEROUS + "'":
        return value[1:]
    return value


def _sheet_xlsx_cell(ref: str, value: Any, esc: Any) -> str:
    if value is None:
        return f'<c r="{ref}"/>'
    if isinstance(value, bool):
        value = "true" if value else "false"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not (isinstance(value, float) and not math.isfinite(value)):
            return f'<c r="{ref}"><v>{value}</v></c>'
    text = str(value)
    if len(text) > 32767:
        raise ValueError(
            "export cell exceeds Excel's 32,767 character limit; "
            "export CSV/JSON or split the source")
    # Inline strings are never evaluated as formulas, so sheet values are
    # written verbatim (no leading apostrophe) for lossless round-trips.
    return (f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">'
            f'{esc(text)}</t></is></c>')


def _sheet_col_letter(index: int) -> str:
    out = ""
    while index > 0:
        index, rem = divmod(index - 1, 26)
        out = chr(65 + rem) + out
    return out


def _sheet_xlsx_sheet_xml(rows: list[list[Any]], esc: Any) -> bytes:
    body = []
    for r_idx, row in enumerate(rows, 1):
        cells = "".join(
            _sheet_xlsx_cell(f"{_sheet_col_letter(c_idx)}{r_idx}", value, esc)
            for c_idx, value in enumerate(row, 1))
        body.append(f'<row r="{r_idx}">{cells}</row>')
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData>' + "".join(body) + '</sheetData></worksheet>')
    return xml.encode("utf-8")


def _sheet_xlsx_bytes(rows: list[list[Any]]) -> bytes:
    from . import exports as exports_svc
    esc = exports_svc._xml_escape
    parts: list[tuple[str, bytes]] = []
    parts.append(("[Content_Types].xml", (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '</Types>').encode("utf-8")))
    parts.append(("_rels/.rels", (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>').encode("utf-8")))
    parts.append(("xl/workbook.xml", (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>'
    ).encode("utf-8")))
    parts.append(("xl/_rels/workbook.xml.rels", (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '</Relationships>').encode("utf-8")))
    parts.append(("xl/worksheets/sheet1.xml",
                  _sheet_xlsx_sheet_xml(rows, esc)))
    return exports_svc._zip_bytes(parts)


def _sheet_encode_multiselect(labels: list[str],
                              option_keys: set[str],
                              separator: str = ";") -> str:
    """Encode multi-select values without losing option labels containing ';'."""
    if not labels:
        return ""
    plain = f"{separator} ".join(labels)
    ambiguous = any(
        separator in lab or '"' in lab or lab != lab.strip()
        for lab in labels)
    if not ambiguous and len(labels) > 1 \
            and _norm_option(plain) in option_keys:
        # A single option may legitimately have the same text as the joined
        # plain cell (e.g. options "A; B" vs selections A and B).
        ambiguous = True
    if not ambiguous:
        return plain
    parts: list[str] = []
    for lab in labels:
        parts.append('"' + lab.replace('"', '""') + '"')
    return f"{separator} ".join(parts)


def _split_multiselect_cell(text: str, separator: str) -> list[str]:
    """Split a multi-select cell, honouring quoted option labels."""
    stripped = text.strip()
    if stripped.startswith('"'):
        labels: list[str] = []
        i = 0
        n = len(stripped)
        sep = separator or ";"
        while i < n:
            while i < n and stripped[i].isspace():
                i += 1
            if i >= n:
                break
            if stripped[i] == '"':
                i += 1
                buf: list[str] = []
                while i < n:
                    if stripped[i] == '"':
                        if i + 1 < n and stripped[i + 1] == '"':
                            buf.append('"')
                            i += 2
                            continue
                        i += 1
                        break
                    buf.append(stripped[i])
                    i += 1
                labels.append("".join(buf))
                while i < n and stripped[i].isspace():
                    i += 1
                if i < n:
                    if stripped.startswith(sep, i):
                        i += len(sep)
                    elif stripped[i] == ";":
                        i += 1
                    elif stripped[i] == sep[0]:
                        i += 1
                    else:
                        # Unexpected trailing text: treat rest as a label.
                        start = i
                        while i < n and not stripped.startswith(sep, i):
                            i += 1
                        tok = stripped[start:i].strip()
                        if tok:
                            labels.append(tok)
            else:
                start = i
                while i < n and not stripped.startswith(sep, i):
                    i += 1
                tok = stripped[start:i].strip()
                if tok:
                    labels.append(tok)
                if i < n and stripped.startswith(sep, i):
                    i += len(sep)
        return [lab for lab in labels if lab != ""]
    return [t.strip() for t in text.split(separator) if t.strip()]


def _sheet_display_value(value: dict[str, Any] | None) -> str:
    if not value:
        return ""
    if value.get("value_text") is not None:
        return str(value["value_text"])
    for key in ("value_number", "value_date", "value_bool"):
        if value.get(key) is not None:
            return str(value[key])
    return ""


def export_sheet(project: Project, classification_id: str, *,
                 format: str = "csv", redaction: str = "none") -> tuple[bytes, str, str]:
    """Export a classification sheet as CSV/TSV/XLSX.

    Returns ``(payload, filename, media_type)``.
    """
    fmt = (format or "csv").strip().lower()
    if fmt not in SHEET_FORMATS:
        raise ValueError("format must be one of: " + ", ".join(SHEET_FORMATS))
    red = (redaction or "none").strip().lower()
    if red not in ("none", "masked", "consented"):
        raise ValueError("redaction must be none, masked or consented")
    cls = items_svc.require(project, classification_id)
    if cls["type"] != ItemType.CLASSIFICATION:
        raise ValueError(f"item {classification_id} is not a classification")
    kind = cls.get("subtype") or "case"
    attrs = list_attributes(project, classification_id)
    members = [r["item_id"] for r in project.query(
        "SELECT item_id FROM classifications_members WHERE classification_id = ?",
        (classification_id,))]
    wanted_type = ItemType.CASE if kind == "case" else ItemType.SOURCE
    if not members:
        members = [r["id"] for r in project.query(
            "SELECT id FROM items WHERE type = ? ORDER BY hierarchical_name, id",
            (wanted_type,))]
    items = [items_svc.get(project, iid) for iid in members]
    items = [it for it in items if it is not None and it["type"] == wanted_type]
    # Preserve deterministic sheet order by hierarchy/name.
    items.sort(key=lambda it: (it.get("hierarchical_name") or it.get("name") or "", it["id"]))
    from . import privacy as privacy_svc
    masking = red in ("masked", "consented")
    masker = privacy_svc.build_masker(project) if masking else (lambda v: v)
    case_tokens: dict[str, str] = {}
    source_tokens: dict[str, str] = {}
    if masking:
        case_tokens, _ = privacy_svc.case_pseudonym_map(project, masker=masker)
        source_tokens = {r["source_id"]: privacy_svc.mask_pseudonym(r["pseudonym"])
                         for r in privacy_svc.pseudonym_map(project)}
    if red == "consented":
        now_ts = utcnow()

        def _consent_purposes(raw: Any) -> set[str]:
            try:
                value = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                return set()
            return ({p for p in value if isinstance(p, str)}
                    if isinstance(value, list) else set())

        # A sheet leaves the project, so the consent must cover "sharing"
        # (an analysis/ai_processing-only grant does not licence the export).
        active_consents = {r["id"] for r in project.query(
            "SELECT id, status, expires_at, purposes FROM consent_records")
            if r["status"] == "granted"
            and (not r["expires_at"] or r["expires_at"] > now_ts)
            and "sharing" in _consent_purposes(r["purposes"])}
        active_sources = {r["source_id"] for r in project.query(
            "SELECT DISTINCT source_id FROM source_consents")
            if any(project.query_one(
                "SELECT 1 FROM source_consents sc JOIN consent_records c "
                "ON c.id = sc.consent_id WHERE sc.source_id = ? AND sc.consent_id = ?",
                (r["source_id"], cid)) for cid in active_consents)}
        kept: list[dict[str, Any]] = []
        for it in items:
            if kind == "case":
                direct = any(project.query_one(
                    "SELECT 1 FROM consent_cases WHERE case_id = ? AND consent_id = ?",
                    (it["id"], cid)) for cid in active_consents)
                if direct:
                    kept.append(it)
                    continue
                # The source-consent fallback only applies to cases with no
                # direct consent of their own; a case whose own grant lacks
                # "sharing" (e.g. ai_processing-only) must never inherit a
                # neighbouring case's source consent.
                own_consent = project.query_one(
                    "SELECT 1 FROM consent_cases WHERE case_id = ? LIMIT 1",
                    (it["id"],))
                if own_consent:
                    continue
                # Only EFFECTIVE attachments count: explicit links override
                # legacy bindings (an ignored legacy relationship to a
                # consented source must not license the export).
                effective = set(attachment_map(project, [it["id"]])[it["id"]]
                                .get("sources") or [])
                if effective & active_sources:
                    kept.append(it)
            elif it["id"] in active_sources:
                kept.append(it)
        items = kept
    alias_rules: list[tuple[str, str]] = []
    if masking:
        for row in project.query("SELECT id, props FROM items WHERE type = 'case'"):
            try:
                props_row = json.loads(row["props"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(props_row, dict):
                continue
            token = case_tokens.get(row["id"], "CASE")
            if isinstance(props_row.get("alias"), str) \
                    and props_row["alias"].strip():
                alias_rules.append((
                    unicodedata.normalize("NFC", props_row["alias"].strip()),
                    token))
            # Identities of cases merged into this one are retained on the
            # target props; keep masking their names/aliases in copied text.
            for entry in props_row.get("merged_identities") or []:
                if not isinstance(entry, dict):
                    continue
                for key in ("name", "alias"):
                    val = entry.get(key)
                    if isinstance(val, str) and val.strip():
                        alias_rules.append((
                            unicodedata.normalize("NFC", val.strip()), token))
        if alias_rules:
            # Merge aliases into the same longest-first literal rule list as
            # case/participant names so a longer alias wins over a shorter
            # case-name prefix and PII patterns still run before short
            # literals.
            masker = privacy_svc.build_masker(
                project, extra_literals=alias_rules)

    def _mask_text(text: str) -> str:
        # Compare in composed form so visually identical decomposed text
        # (for example "Zoe\u0308") cannot bypass name/alias masking.
        return masker(unicodedata.normalize("NFC", text))
    headers = ["item_id", "name", "alias"] + [a["name"] for a in attrs]
    if masking:
        # Column headers can embed identifying text (attribute names such as
        # "Contact helen@example.org"); mask them like cell values.
        headers = [_mask_text(h) if isinstance(h, str) else h for h in headers]
    if red != "none":
        headers = headers + ["__qualix_redaction"]
    rows: list[list[Any]] = [headers]
    multiselect_keys: dict[str, set[str]] = {}
    for attr in attrs:
        if attr["data_type"] == DataType.MULTI_SELECT:
            keys: set[str] = set()
            for opt in project.query(
                    "SELECT label, value_key FROM attribute_options "
                    "WHERE attribute_id = ?", (attr["id"],)):
                for val in (opt["label"], opt["value_key"]):
                    if val:
                        keys.add(_norm_option(val))
            multiselect_keys[attr["id"]] = keys
    for it in items:
        iid = it["id"]
        props = it.get("props") if isinstance(it.get("props"), dict) else {}
        alias = props.get("alias") if isinstance(props.get("alias"), str) else ""
        display_name = it.get("name") or ""
        if masking:
            if kind == "case":
                display_name = case_tokens.get(iid, "CASE")
            else:
                display_name = source_tokens.get(iid, "S01")
            # Aliases are identifying labels; never export them in masked sheets.
            alias = ""
        values_by_attr: dict[str, list[str]] = {}
        for v in values_for_item(project, iid):
            text = _sheet_display_value(v)
            if text:
                values_by_attr.setdefault(v["attribute_id"], []).append(text)
        row: list[Any] = [iid, display_name, alias]
        for attr in attrs:
            vals = values_by_attr.get(attr["id"], [])
            if attr["data_type"] == DataType.MULTI_SELECT:
                text = _sheet_encode_multiselect(
                    vals, multiselect_keys.get(attr["id"], set()))
            else:
                text = "; ".join(vals)
            if masking and text:
                text = _mask_text(text)
            if fmt == "xlsx" and attr["data_type"] == DataType.NUMBER and text:
                try:
                    num = float(text)
                    if math.isfinite(num):
                        row.append(num)
                        continue
                except ValueError:
                    pass
            row.append(text)
        if red != "none":
            row.append(red)
        rows.append(row)
    raw_name = cls.get("name") or "sheet"
    if masking:
        raw_name = _mask_text(raw_name)
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name)
    suffix = "" if red == "none" else f"-{red}"
    filename = f"{safe_name or 'sheet'}-sheet{suffix}.{fmt}"
    if fmt == "xlsx":
        return _sheet_xlsx_bytes(rows), filename, (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter="\t" if fmt == "tsv" else ",",
                        lineterminator="\r\n")
    for row in rows:
        writer.writerow([
            _sheet_safe_csv_cell(cell) if isinstance(cell, str) else cell
            for cell in row])
    return buf.getvalue().encode("utf-8-sig"), filename, (
        "text/tab-separated-values; charset=utf-8" if fmt == "tsv"
        else "text/csv; charset=utf-8")


def _sheet_plan(project: Project, classification_id: str, grid: list[list[str]],
                *, create_missing: bool = True,
                unknown_option: str = "error",
                separator: str = ";",
                strict_types: dict[str, str] | None = None) -> dict[str, Any]:
    cls = items_svc.require(project, classification_id)
    if cls["type"] != ItemType.CLASSIFICATION:
        raise ValueError(f"item {classification_id} is not a classification")
    if unknown_option not in ("error", "create", "clear"):
        raise ValueError("unknown_option must be error, create or clear")
    if not isinstance(separator, str) or not separator.strip() or len(separator) > 8:
        raise ValueError("separator must be a non-empty string (1-8 characters)")
    if not grid:
        raise ValueError("sheet is empty")
    headers = [str(h).strip() for h in grid[0]]
    if not any(headers):
        raise ValueError("sheet header row is empty")
    kind = cls.get("subtype") or "case"
    wanted_type = ItemType.CASE if kind == "case" else ItemType.SOURCE
    attrs = list_attributes(project, classification_id)
    attrs_by_exact: dict[str, list[dict[str, Any]]] = {}
    attrs_by_fold: dict[str, list[dict[str, Any]]] = {}
    for a in attrs:
        key = unicodedata.normalize("NFC", a["name"].strip())
        attrs_by_exact.setdefault(key, []).append(a)
        attrs_by_fold.setdefault(key.casefold(), []).append(a)
    norm_headers = [unicodedata.normalize("NFC", h) for h in headers]
    lower_headers = [h.casefold() for h in norm_headers]
    for reserved in ("item_id", "name", "alias"):
        if lower_headers.count(reserved) > 1:
            raise ValueError(f"sheet has duplicate {reserved} columns")
    id_col = lower_headers.index("item_id") if "item_id" in lower_headers else None
    name_col = lower_headers.index("name") if "name" in lower_headers else None
    alias_col = lower_headers.index("alias") if "alias" in lower_headers else None
    if id_col is None and name_col is None:
        raise ValueError("sheet must include an item_id or name column")
    attr_cols: list[tuple[int, dict[str, Any]]] = []
    ignored_columns: list[str] = []
    seen_attr_ids: set[str] = set()
    for idx, header in enumerate(headers):
        if idx in (id_col, name_col, alias_col):
            continue
        key = norm_headers[idx]
        candidates = attrs_by_exact.get(key)
        if not candidates:
            candidates = attrs_by_fold.get(key.casefold(), [])
        attr: dict[str, Any] | None = None
        if len(candidates) > 1:
            raise ValueError(
                f"ambiguous attribute column header: {header!r} matches "
                "multiple attributes; rename headers to exact attribute names")
        elif len(candidates) == 1:
            attr = candidates[0]
        if attr is None:
            if header:
                ignored_columns.append(header)
        elif attr["id"] in seen_attr_ids:
            raise ValueError(
                f"duplicate attribute column: {header!r} maps to attribute "
                f"{attr['name']!r} more than once")
        else:
            seen_attr_ids.add(attr["id"])
            attr_cols.append((idx, attr))
    existing_items = [dict(r) for r in project.query(
        "SELECT id, name, props FROM items WHERE type = ?", (wanted_type,))]
    by_id = {r["id"]: r for r in existing_items}
    by_name: dict[str, list[dict[str, Any]]] = {}
    for r in existing_items:
        by_name.setdefault((r["name"] or "").casefold(), []).append(r)
    options: dict[str, list[dict[str, Any]]] = {}
    retired_options: dict[str, set[str]] = {}
    for attr in attrs:
        if attr["data_type"] in (DataType.SINGLE_SELECT, DataType.MULTI_SELECT):
            all_opts = [dict(r) for r in project.query(
                "SELECT id, label, value_key, active FROM attribute_options "
                "WHERE attribute_id = ? ORDER BY ordinal, id", (attr["id"],))]
            options[attr["id"]] = [o for o in all_opts
                                   if int(o["active"] or 0) == 1]
            retired_options[attr["id"]] = {
                _norm_option(part)
                for o in all_opts if int(o["active"] or 0) != 1
                for part in (o["label"], o["value_key"]) if part}
    strict_int = {k.casefold() for k, v in (strict_types or {}).items()
                  if str(v or "").strip().lower() in ("integer", "int")}
    rows_plan: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    planned_new_names: set[str] = set()
    for r_idx, raw in enumerate(grid[1:], start=2):
        if not any(str(c).strip() for c in raw):
            continue
        row = [str(c) if c is not None else "" for c in raw]
        row += [""] * (len(headers) - len(row))
        item_id = row[id_col].strip() if id_col is not None else ""
        name = row[name_col].strip() if name_col is not None else ""
        alias = row[alias_col].strip() if alias_col is not None else None
        if alias is not None and len(alias) > 200:
            errors.append({"row": r_idx, "column": "alias",
                           "error": "alias must be at most 200 characters"})
            continue
        target = None
        if item_id:
            target = by_id.get(item_id)
            if target is None:
                errors.append({"row": r_idx, "column": "item_id",
                               "error": f"item not found: {item_id}"})
                continue
            if target["id"] in seen_ids:
                errors.append({"row": r_idx, "column": "item_id",
                               "error": f"duplicate row for item: {item_id}"})
                continue
        elif name:
            matches = by_name.get(name.casefold(), [])
            if len(matches) > 1:
                errors.append({"row": r_idx, "column": "name",
                               "error": f"ambiguous name (use item_id): {name}"})
                continue
            if len(matches) == 1:
                target = matches[0]
            elif not create_missing:
                errors.append({"row": r_idx, "column": "name",
                               "error": f"unknown item: {name}"})
                continue
            elif name.casefold() in planned_new_names:
                errors.append({"row": r_idx, "column": "name",
                               "error": f"duplicate new item row: {name}"})
                continue
            else:
                planned_new_names.add(name.casefold())
        else:
            errors.append({"row": r_idx, "column": "item_id",
                           "error": "row has neither item_id nor name"})
            continue
        if target is not None:
            if target["id"] in seen_ids:
                errors.append({"row": r_idx, "column": "name",
                               "error": f"duplicate row for item: {target['name']}"})
                continue
            seen_ids.add(target["id"])
        values: list[dict[str, Any]] = []
        for col_idx, attr in attr_cols:
            raw_text = row[col_idx]
            text = raw_text.strip()
            if text == "":
                continue
            dt = attr["data_type"]
            parsed: Any = raw_text if dt == DataType.TEXT else text
            if dt == DataType.INTEGER:
                if not re.fullmatch(r"[+-]?\d+", text):
                    errors.append({"row": r_idx, "column": attr["name"],
                                   "error": f"invalid integer: {text}"})
                    continue
                try:
                    parsed = int(text)
                except ValueError:
                    errors.append({"row": r_idx, "column": attr["name"],
                                   "error": f"invalid integer: {text}"})
                    continue
            elif dt == DataType.NUMBER:
                if (attr["name"] or "").casefold() in strict_int \
                        or attr["id"] in (strict_types or {}) \
                        and str((strict_types or {}).get(attr["id"]) or "").lower() \
                        in ("integer", "int"):
                    if not re.fullmatch(r"[+-]?\d+", text):
                        errors.append({"row": r_idx, "column": attr["name"],
                                       "error": f"invalid integer: {text}"})
                        continue
                try:
                    parsed = float(text)
                except ValueError:
                    errors.append({"row": r_idx, "column": attr["name"],
                                   "error": f"invalid number: {text}"})
                    continue
                if not math.isfinite(parsed):
                    errors.append({"row": r_idx, "column": attr["name"],
                                   "error": f"invalid number: {text}"})
                    continue
            elif dt == DataType.DATE:
                ok_date = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", text))
                if ok_date:
                    try:
                        _date.fromisoformat(text)
                    except ValueError:
                        ok_date = False
                if not ok_date:
                    errors.append({"row": r_idx, "column": attr["name"],
                                   "error": f"invalid date: {text}"})
                    continue
                parsed = text
            elif dt == DataType.BOOLEAN:
                low = text.casefold()
                if low in ("true", "1", "yes"):
                    parsed = True
                elif low in ("false", "0", "no"):
                    parsed = False
                else:
                    errors.append({"row": r_idx, "column": attr["name"],
                                   "error": f"invalid boolean: {text}"})
                    continue
            elif dt in (DataType.SINGLE_SELECT, DataType.MULTI_SELECT):
                opts = options.get(attr["id"], [])
                retired_keys = retired_options.get(attr["id"], set())

                def _opt_key_match(o: dict[str, Any], key: str) -> bool:
                    if _norm_option(o["label"]) == key:
                        return True
                    return (o["value_key"] is not None
                            and _norm_option(o["value_key"]) == key)

                if dt == DataType.MULTI_SELECT:
                    if text.startswith('"'):
                        # Quoted encoding written by _sheet_encode_multiselect.
                        labels = _split_multiselect_cell(text, separator)
                    else:
                        whole_key = _norm_option(text)
                        exact_opt = any(_opt_key_match(o, whole_key)
                                        for o in opts) \
                            or whole_key in retired_keys
                        if exact_opt:
                            # A single option label may legitimately contain
                            # the separator (e.g. "A;B"): match the whole cell
                            # first.
                            labels = [text]
                        else:
                            labels = [t.strip() for t in text.split(separator)
                                      if t.strip()]
                else:
                    labels = [text]
                pending: list[dict[str, Any]] = []
                clear_cell = False
                for label in labels:
                    key = _norm_option(label)
                    match = next((o for o in opts
                                  if _opt_key_match(o, key)), None)
                    if match is not None:
                        pending.append({"attribute": attr, "label": match["label"]})
                        continue
                    if key in retired_keys:
                        errors.append({"row": r_idx, "column": attr["name"],
                                       "error": f"option {label} is retired"})
                        continue
                    if unknown_option == "create":
                        new_opt = {"id": new_id(), "label": label,
                                   "value_key": label, "active": 1}
                        opts.append(new_opt)
                        options[attr["id"]] = opts
                        pending.append({"attribute": attr, "label": label,
                                        "_create_option": new_opt})
                    elif unknown_option == "error":
                        errors.append({"row": r_idx, "column": attr["name"],
                                       "error": f"unknown option: {label}"})
                    else:
                        clear_cell = True
                        break
                if clear_cell:
                    values.append({"attribute": attr, "label": None,
                                   "clear": True})
                else:
                    values.extend(pending)
                continue
            values.append({"attribute": attr, "label": parsed})
        rows_plan.append({
            "row": r_idx, "item_id": target["id"] if target else None,
            "name": target["name"] if target else name,
            "create": target is None, "alias": alias,
            "values": values,
        })
    return {
        "classification": {"id": cls["id"], "name": cls.get("name"),
                           "kind": kind},
        "headers": headers,
        "ignored_columns": ignored_columns,
        "rows": len(rows_plan),
        "create_items": sum(1 for r in rows_plan if r["create"]),
        "update_items": sum(1 for r in rows_plan if not r["create"]),
        "planned_values": sum(len(r["values"]) for r in rows_plan),
        "new_options": sum(1 for r in rows_plan for v in r["values"]
                           if "_create_option" in v),
        "errors": errors,
        "plan": rows_plan,
    }


def sheet_preview(project: Project, classification_id: str, data: bytes,
                  filename: str, *, create_missing: bool = True,
                  unknown_option: str = "error",
                  separator: str = ";",
                  strict_types: dict[str, str] | None = None) -> dict[str, Any]:
    grid = _sheet_parse(project, data, filename)
    result = _sheet_plan(project, classification_id, grid,
                         create_missing=create_missing,
                         unknown_option=unknown_option,
                         separator=separator,
                         strict_types=strict_types)
    # Strip non-JSON internals from the preview payload.
    preview_plan = [
        {**{k: v for k, v in row.items() if k != "values"},
         "values": [{"attribute_id": v["attribute"]["id"],
                     "attribute": v["attribute"]["name"],
                     "value": "(clear)" if v.get("clear") else v["label"]}
                    for v in row["values"]]}
        for row in result["plan"]]
    result = dict(result)
    result["plan"] = preview_plan
    result["can_apply"] = not result["errors"]
    return result


def _clear_attr_values(project: Project, attr_id: str, item_id: str) -> int:
    before = [dict(r) for r in project.query(
        "SELECT * FROM attribute_values WHERE attribute_id = ? AND item_id = ? "
        "ORDER BY ordinal, id", (attr_id, item_id))]
    if not before:
        return 0
    ids = [r["id"] for r in before]
    project.execute(
        f"DELETE FROM attribute_values WHERE id IN ({','.join('?' for _ in ids)})",
        ids)
    audit_svc.record_command(
        project, "attribute_value.clear", event_type="attribute_value.cleared",
        item_id=item_id,
        detail={"attribute_id": attr_id, "cleared": len(before),
                "source": "classification_sheet"},
        forward={"op": "delete_rows", "table": "attribute_values",
                 "where": {"id": ids}},
        inverse={"op": "insert_rows", "table": "attribute_values",
                 "rows": before},
    )
    return len(before)


def apply_sheet(project: Project, classification_id: str, data: bytes,
                filename: str, *, create_missing: bool = True,
                unknown_option: str = "error",
                separator: str = ";",
                strict_types: dict[str, str] | None = None,
                expected_privacy_revision: Any = None,
                draft_started_at: Any = None,
                user_id: str | None = None) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    from . import privacy_guard as privacy_guard_svc
    privacy_guard_svc.check_privacy(
        project, expected_privacy_revision, draft_started_at,
        subject="classification sheet import")
    grid = _sheet_parse(project, data, filename)
    plan = _sheet_plan(project, classification_id, grid,
                       create_missing=create_missing,
                       unknown_option=unknown_option,
                       separator=separator,
                       strict_types=strict_types)
    if plan["errors"]:
        raise ValueError(
            "sheet has validation errors: " + "; ".join(
                f"row {e['row']} {e['column']}: {e['error']}"
                for e in plan["errors"][:10]))
    cls = items_svc.require(project, classification_id)
    kind = cls.get("subtype") or "case"
    wanted_type = ItemType.CASE if kind == "case" else ItemType.SOURCE
    created_items = 0
    updated_items = 0
    updated_values = 0
    created_options = 0
    with project.transaction():
        with audit_svc.command_group(
                project, "classification.sheet_import",
                target_id=classification_id):
            for row in plan["plan"]:
                item_id = row["item_id"]
                if row["create"]:
                    if wanted_type == ItemType.CASE:
                        created = create_case(
                            project, row["name"], description="",
                            alias=row["alias"], created_by=user_id)
                        item_id = created["id"]
                    else:
                        if cls.get("subtype") != "file":
                            raise ValueError("unsupported classification target")
                        from . import sources as sources_svc
                        created = sources_svc.add_text(
                            project, row["name"], "", subtype="text",
                            created_by=user_id)
                        item_id = created["item_id"]
                    created_items += 1
                else:
                    if row["alias"] is not None and kind == "case":
                        update_case(project, item_id, alias=row["alias"])
                    updated_items += 1
                # Every imported row belongs to the classification even when
                # it carries no attribute values.
                assign(project, classification_id, item_id)
                ordinal_counters: dict[str, int] = {}
                # Remember survey provenance tied to values about to be
                # replaced, keyed by value identity, so each replacement
                # keeps only the provenance of the value it replaced.
                def _prov_key(rec: dict[str, Any]) -> tuple:
                    vt = rec.get("value_text")
                    if vt is not None:
                        return ("t", str(vt))
                    return ("v", rec.get("value_number"),
                            rec.get("value_date"), rec.get("value_bool"))
                old_rows_by_attr: dict[str, list[dict[str, Any]]] = {}
                for v in row["values"]:
                    aid = v["attribute"]["id"]
                    if aid not in old_rows_by_attr:
                        old_rows_by_attr[aid] = [
                            dict(r) for r in project.query(
                                "SELECT id, value_text, value_number, "
                                "value_date, value_bool, option_id "
                                "FROM attribute_values "
                                "WHERE attribute_id = ? AND item_id = ? "
                                "ORDER BY ordinal, id", (aid, item_id))]
                # Clear existing multi-select / explicit-clear cells first.
                attrs_to_clear: set[str] = set()
                for v in row["values"]:
                    attr = v["attribute"]
                    if v.get("clear") or attr["data_type"] == DataType.MULTI_SELECT:
                        attrs_to_clear.add(attr["id"])
                for attr_id in sorted(attrs_to_clear):
                    _clear_attr_values(project, attr_id, item_id)
                for v in row["values"]:
                    attr = v["attribute"]
                    if v.get("clear"):
                        updated_values += 1
                        continue
                    label = v["label"]
                    if "_create_option" in v:
                        opt = v["_create_option"]
                        now_opt = utcnow()
                        opt_row = {
                            "id": opt["id"], "attribute_id": attr["id"],
                            "label": label, "value_key": opt["value_key"],
                            "ordinal": len([o for o in project.query(
                                "SELECT id FROM attribute_options WHERE attribute_id = ?",
                                (attr["id"],))]),
                            "option_kind": "value", "active": 1,
                            "created_at": now_opt, "modified_at": now_opt,
                        }
                        project.execute(
                            """INSERT INTO attribute_options
                               (id, attribute_id, label, value_key, ordinal,
                                option_kind, active, created_at, modified_at)
                               VALUES (?,?,?,?,?, 'value', 1, ?, ?)""",
                            (opt_row["id"], opt_row["attribute_id"],
                             opt_row["label"], opt_row["value_key"],
                             opt_row["ordinal"], now_opt, now_opt))
                        audit_svc.record_command(
                            project, "attribute_option.create",
                            event_type="attribute_option.created",
                            item_id=attr["id"],
                            detail={"attribute_id": attr["id"],
                                    "label": label,
                                    "source": "classification_sheet"},
                            forward={"op": "insert_rows",
                                     "table": "attribute_options",
                                     "rows": [opt_row]},
                            inverse={"op": "delete_rows",
                                     "table": "attribute_options",
                                     "where": {"id": opt["id"]}},
                        )
                        created_options += 1
                    if attr["data_type"] == DataType.MULTI_SELECT:
                        ordinal = ordinal_counters.get(attr["id"], 0)
                        ordinal_counters[attr["id"]] = ordinal + 1
                        set_value(project, attr["id"], item_id, label,
                                  ordinal=ordinal)
                    else:
                        set_value(project, attr["id"], item_id, label)
                    updated_values += 1
                for aid, old_rows in old_rows_by_attr.items():
                    if not old_rows:
                        continue
                    new_rows = [dict(r) for r in project.query(
                        "SELECT id, value_text, value_number, value_date, "
                        "value_bool, option_id FROM attribute_values "
                        "WHERE attribute_id = ? AND item_id = ? "
                        "ORDER BY ordinal, id", (aid, item_id))]
                    by_key: dict[tuple, list[str]] = {}
                    for old in old_rows:
                        by_key.setdefault(_prov_key(old), []).append(old["id"])
                    for new in new_rows:
                        key = _prov_key(new)
                        old_ids = by_key.get(key)
                        if old_ids:
                            copy_value_provenance(
                                project, old_ids, [new["id"]], item_id=item_id)
    return {
        "classification_id": classification_id,
        "rows": plan["rows"],
        "created_items": created_items,
        "updated_items": updated_items,
        "updated_values": updated_values,
        "created_options": created_options,
        "new_options": plan["new_options"],
    }



# -- Attribute definitions and option lists (CLI/management helpers) -------

_OPTION_KINDS = ("value", "unassigned", "not_applicable")


def add_attribute_option(project: Project, attribute_id: str, label: str, *,
                         option_kind: str = "value",
                         value_key: str | None = None,
                         color_argb: int | None = None) -> dict[str, Any]:
    """Append an option to a single_select/multi_select attribute (undoable)."""
    if project.readonly:
        raise PermissionError("project is opened read-only")
    attr = get_attribute(project, attribute_id)
    if attr is None:
        raise KeyError(f"attribute not found: {attribute_id}")
    if attr["data_type"] not in (DataType.SINGLE_SELECT, DataType.MULTI_SELECT):
        raise ValueError(
            "options are only allowed for single_select and multi_select "
            "attributes")
    clean = unicodedata.normalize("NFC", str(label or "").strip())
    if not clean:
        raise ValueError("option label must be a non-empty string")
    if option_kind not in _OPTION_KINDS:
        raise ValueError("option kind must be one of: " + ", ".join(_OPTION_KINDS))
    existing = [dict(r) for r in project.query(
        "SELECT id, label, value_key, active FROM attribute_options "
        "WHERE attribute_id = ?", (attribute_id,))]
    folded = _norm_option(clean)
    for opt in existing:
        if _norm_option(opt["label"]) == folded:
            raise ConflictError(f"option already exists: {clean!r}")
        if value_key and _norm_option(opt["value_key"]) == _norm_option(value_key):
            raise ConflictError(f"option value_key already exists: {value_key!r}")
    if value_key is not None and not isinstance(value_key, str):
        raise ValueError("value_key must be a string or null")
    if color_argb is not None and (
            isinstance(color_argb, bool) or not isinstance(color_argb, int)
            or color_argb < 0 or color_argb > 0xFFFFFFFF):
        raise ValueError("color_argb must be an integer 0..4294967295")
    ordinal = len(existing)
    now = utcnow()
    opt_id = new_id()
    row = {
        "id": opt_id, "attribute_id": attribute_id, "label": clean,
        "value_key": value_key, "ordinal": ordinal,
        "color_argb": color_argb, "option_kind": option_kind, "active": 1,
        "created_at": now, "modified_at": now,
    }
    with project.transaction():
        project.execute(
            """INSERT INTO attribute_options
               (id, attribute_id, label, value_key, ordinal, color_argb,
                option_kind, active, created_at, modified_at)
               VALUES (?,?,?,?,?,?,?,1,?,?)""",
            (opt_id, attribute_id, clean, value_key, ordinal, color_argb,
             option_kind, now, now))
        project.touch()
        audit_svc.record_command(
            project, "attribute_option.create",
            event_type="attribute_option.created", item_id=attribute_id,
            detail={"attribute_id": attribute_id, "label": clean,
                    "option_kind": option_kind, "source": "cli"},
            forward={"op": "insert_rows", "table": "attribute_options",
                     "rows": [row]},
            inverse={"op": "delete_rows", "table": "attribute_options",
                     "where": {"id": opt_id}},
        )
    return row


def find_attribute_option(project: Project, attribute_id: str,
                          ref: str) -> dict[str, Any] | None:
    needle = unicodedata.normalize("NFC", str(ref or "").strip())
    rows = [dict(r) for r in project.query(
        "SELECT * FROM attribute_options WHERE attribute_id = ? "
        "ORDER BY ordinal, id", (attribute_id,))]
    exact = [r for r in rows if r["id"] == ref or r["label"] == needle]
    if exact:
        return exact[0]
    folded = _norm_option(needle)
    loose = [r for r in rows
             if _norm_option(r["label"]) == folded
             or _norm_option(r["value_key"]) == folded]
    if len(loose) == 1:
        return loose[0]
    if len(loose) > 1:
        raise ValueError(f"ambiguous option: {ref}")
    return None


def remove_attribute_option(project: Project, attribute_id: str, ref: str, *,
                            on_in_use: str = "retire") -> dict[str, Any]:
    """Retire, reject or clear-and-delete an attribute option (undoable)."""
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if on_in_use not in ("retire", "reject", "clear"):
        raise ValueError("on_in_use must be retire, reject or clear")
    attr = get_attribute(project, attribute_id)
    if attr is None:
        raise KeyError(f"attribute not found: {attribute_id}")
    opt = find_attribute_option(project, attribute_id, ref)
    if opt is None:
        raise KeyError(f"option not found: {ref}")
    values = [dict(r) for r in project.query(
        "SELECT * FROM attribute_values WHERE attribute_id = ? AND ("
        "option_id = ? OR value_text = ?) ORDER BY id",
        (attribute_id, opt["id"], opt["label"]))]
    in_use = len(values)
    if in_use and on_in_use == "reject":
        raise ConflictError(
            f"option {opt['label']!r} is in use by {in_use} value(s); "
            "use --on-in-use retire or clear")
    with project.transaction():
        with audit_svc.command_group(
                project, "attribute_option.remove", target_id=attribute_id):
            return _remove_attribute_option_inner(
                project, attribute_id, opt, values, in_use, on_in_use)


def _remove_attribute_option_inner(project: Project, attribute_id: str,
                               opt: dict[str, Any],
                               values: list[dict[str, Any]], in_use: int,
                               on_in_use: str) -> dict[str, Any]:
    if in_use and on_in_use == "clear":
        ids = [v["id"] for v in values]
        project.execute(
            f"DELETE FROM attribute_values WHERE id IN ({','.join('?' for _ in ids)})",
            ids)
        audit_svc.record_command(
            project, "attribute_value.clear",
            event_type="attribute_value.cleared", item_id=attribute_id,
            detail={"attribute_id": attribute_id, "cleared": len(values),
                    "reason": "option_removed"},
            forward={"op": "delete_rows", "table": "attribute_values",
                     "where": {"id": ids}},
            inverse={"op": "insert_rows", "table": "attribute_values",
                     "rows": values},
        )
        before = [opt]
        now = utcnow()
        project.execute(
            "DELETE FROM attribute_options WHERE id = ?", (opt["id"],))
        project.touch()
        audit_svc.record_command(
            project, "attribute_option.delete",
            event_type="attribute_option.deleted", item_id=attribute_id,
            detail={"attribute_id": attribute_id, "label": opt["label"],
                    "cleared_values": len(values)},
            forward={"op": "delete_rows", "table": "attribute_options",
                     "where": {"id": opt["id"]}},
            inverse={"op": "insert_rows", "table": "attribute_options",
                     "rows": before},
        )
        outcome = "cleared"
    elif in_use:
        before = [dict(r) for r in project.query(
            "SELECT * FROM attribute_options WHERE id = ?", (opt["id"],))]
        now = utcnow()
        project.execute(
            "UPDATE attribute_options SET active = 0, modified_at = ? "
            "WHERE id = ?", (now, opt["id"]))
        project.touch()
        after = [dict(r) for r in project.query(
            "SELECT * FROM attribute_options WHERE id = ?", (opt["id"],))]
        audit_svc.record_command(
            project, "attribute_option.retire",
            event_type="attribute_option.retired", item_id=attribute_id,
            detail={"attribute_id": attribute_id, "label": opt["label"],
                    "in_use": in_use},
            forward={"op": "restore_rows", "table": "attribute_options",
                     "rows": after},
            inverse={"op": "restore_rows", "table": "attribute_options",
                     "rows": before},
        )
        outcome = "retired"
    else:
        before = [opt]
        project.execute(
            "DELETE FROM attribute_options WHERE id = ?", (opt["id"],))
        project.touch()
        audit_svc.record_command(
            project, "attribute_option.delete",
            event_type="attribute_option.deleted", item_id=attribute_id,
            detail={"attribute_id": attribute_id, "label": opt["label"]},
            forward={"op": "delete_rows", "table": "attribute_options",
                     "where": {"id": opt["id"]}},
            inverse={"op": "insert_rows", "table": "attribute_options",
                     "rows": before},
        )
        outcome = "deleted"
    return {"id": opt["id"], "attribute_id": attribute_id,
        "label": opt["label"], "outcome": outcome, "in_use": in_use}


def _attribute_item(project: Project, attr: dict[str, Any]) -> dict[str, Any] | None:
    """Find the items-row backing an attributes-row (ids differ)."""
    row = project.query_one(
        "SELECT * FROM items WHERE type = 'attribute' AND parent_id = ? "
        "AND name = ? ORDER BY created_at, id LIMIT 1",
        (attr["classification_id"], attr["name"]))
    if row is not None:
        return dict(row)
    row = project.query_one(
        "SELECT * FROM items WHERE type = 'attribute' AND parent_id = ? "
        "ORDER BY ordinal, created_at, id LIMIT 1 OFFSET ?",
        (attr["classification_id"], int(attr.get("ordinal") or 0)))
    return None if row is None else dict(row)


def update_attribute(project: Project, attribute_id: str, *,
                     name: Any = None, data_type: Any = None,
                     description: Any = None) -> dict[str, Any]:
    """Update an attribute's name, description or data type (undoable)."""
    if project.readonly:
        raise PermissionError("project is opened read-only")
    attr = get_attribute(project, attribute_id)
    if attr is None:
        raise KeyError(f"attribute not found: {attribute_id}")
    item = _attribute_item(project, attr)
    if item is None:
        raise KeyError(f"attribute item not found: {attribute_id}")
    item_id = item["id"]
    if item.get("readonly") or item.get("system"):
        raise PermissionError("attribute is read-only")
    updates_attr: dict[str, Any] = {}
    if name is not None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("attribute name must be a non-empty string")
        clean = unicodedata.normalize("NFC", name.strip())
        if "/" in clean or "\\" in clean:
            raise ValueError("attribute name must not contain '/' or '\\'")
        if len(clean) > 500:
            raise ValueError("attribute name must be at most 500 characters")
        items_svc.check_sibling_name(project, attr["classification_id"], clean,
                                     exclude_id=item_id)
        updates_attr["name"] = clean
    if description is not None:
        if not isinstance(description, str):
            raise ValueError("description must be a string")
        updates_attr["description"] = description
    if data_type is not None:
        if data_type not in {
            DataType.TEXT, DataType.NUMBER, DataType.INTEGER, DataType.DATE,
            DataType.BOOLEAN, DataType.SINGLE_SELECT, DataType.MULTI_SELECT,
        }:
            raise ValueError(f"unknown attribute data type: {data_type}")
        if data_type != attr["data_type"]:
            values = int(project.scalar(
                "SELECT COUNT(*) FROM attribute_values WHERE attribute_id = ?",
                (attribute_id,)) or 0)
            if values:
                raise ConflictError(
                    f"cannot change data type of attribute with {values} "
                    "existing value(s); clear them first")
            updates_attr["data_type"] = data_type
    if not updates_attr:
        return {**attr, "id": attr["id"]}
    before_attr = [dict(r) for r in project.query(
        "SELECT * FROM attributes WHERE id = ?", (attribute_id,))]
    before_item = [dict(r) for r in project.query(
        "SELECT * FROM items WHERE id = ?", (item_id,))]
    now = utcnow()
    columns = ", ".join(f"{k} = ?" for k in updates_attr)
    item_updates: dict[str, Any] = {"modified_at": now}
    if "name" in updates_attr:
        item_updates["name"] = updates_attr["name"]
    if "description" in updates_attr:
        item_updates["description"] = updates_attr["description"]
    item_cols = ", ".join(f"{k} = ?" for k in item_updates)
    with project.transaction():
        project.execute(
            f"UPDATE attributes SET {columns}, modified_at = ? WHERE id = ?",
            (*updates_attr.values(), now, attribute_id))
        project.execute(
            f"UPDATE items SET {item_cols} WHERE id = ?",
            (*item_updates.values(), item_id))
        project.touch()
        after_attr = [dict(r) for r in project.query(
            "SELECT * FROM attributes WHERE id = ?", (attribute_id,))]
        after_item = [dict(r) for r in project.query(
            "SELECT * FROM items WHERE id = ?", (item_id,))]
        audit_svc.record_command(
            project, "attribute.update", event_type="attribute.updated",
            item_id=attribute_id,
            detail={"attribute_id": attribute_id,
                    "fields": sorted(updates_attr)},
            forward={"ops": [
                {"op": "restore_rows", "table": "attributes",
                 "rows": after_attr},
                {"op": "restore_rows", "table": "items", "rows": after_item},
            ]},
            inverse={"ops": [
                {"op": "restore_rows", "table": "attributes",
                 "rows": before_attr},
                {"op": "restore_rows", "table": "items", "rows": before_item},
            ]},
        )
    return {**get_attribute(project, attribute_id), "id": attribute_id}


def attribute_delete_preview(project: Project, attribute_id: str) -> dict[str, Any]:
    attr = get_attribute(project, attribute_id)
    if attr is None:
        raise KeyError(f"attribute not found: {attribute_id}")
    values = int(project.scalar(
        "SELECT COUNT(*) FROM attribute_values WHERE attribute_id = ?",
        (attribute_id,)) or 0)
    options = int(project.scalar(
        "SELECT COUNT(*) FROM attribute_options WHERE attribute_id = ?",
        (attribute_id,)) or 0)
    return {
        "id": attribute_id,
        "attribute": {"id": attribute_id, "name": attr["name"],
                      "data_type": attr["data_type"]},
        "counts": {"values": values, "options": options},
        "blockers": [],
        "can_delete": True,
    }


def delete_attribute(project: Project, attribute_id: str) -> dict[str, Any]:
    """Delete an attribute definition, its options and values (undoable)."""
    if project.readonly:
        raise PermissionError("project is opened read-only")
    attr = get_attribute(project, attribute_id)
    if attr is None:
        raise KeyError(f"attribute not found: {attribute_id}")
    item = _attribute_item(project, attr)
    if item is None:
        raise KeyError(f"attribute item not found: {attribute_id}")
    item_id = item["id"]
    if item.get("readonly") or item.get("system"):
        raise PermissionError("attribute is read-only")
    values = [dict(r) for r in project.query(
        "SELECT * FROM attribute_values WHERE attribute_id = ? ORDER BY id",
        (attribute_id,))]
    options = [dict(r) for r in project.query(
        "SELECT * FROM attribute_options WHERE attribute_id = ? ORDER BY ordinal, id",
        (attribute_id,))]
    attribute_rows = [dict(r) for r in project.query(
        "SELECT * FROM attributes WHERE id = ?", (attribute_id,))]
    item_rows = [dict(r) for r in project.query(
        "SELECT * FROM items WHERE id = ?", (item_id,))]
    with project.transaction():
        project.execute(
            "DELETE FROM attribute_values WHERE attribute_id = ?",
            (attribute_id,))
        project.execute(
            "DELETE FROM attribute_options WHERE attribute_id = ?",
            (attribute_id,))
        project.execute("DELETE FROM attributes WHERE id = ?", (attribute_id,))
        project.execute("DELETE FROM items WHERE id = ?", (item_id,))
        project.touch()
        inverse_ops: list[dict[str, Any]] = []
        if item_rows:
            inverse_ops.append({"op": "insert_rows", "table": "items",
                                "rows": item_rows})
        if attribute_rows:
            inverse_ops.append({"op": "insert_rows", "table": "attributes",
                                "rows": attribute_rows})
        if options:
            inverse_ops.append({"op": "insert_rows",
                                "table": "attribute_options",
                                "rows": options})
        if values:
            inverse_ops.append({"op": "insert_rows",
                                "table": "attribute_values", "rows": values})
        audit_svc.record_command(
            project, "attribute.delete", event_type="attribute.deleted",
            item_id=attribute_id,
            detail={"attribute_id": attribute_id, "values": len(values),
                    "options": len(options)},
            forward={"ops": [
                {"op": "delete_rows", "table": "attribute_values",
                 "where": {"id": [v["id"] for v in values]}},
                {"op": "delete_rows", "table": "attribute_options",
                 "where": {"id": [o["id"] for o in options]}},
                {"op": "delete_rows", "table": "attributes",
                 "where": {"id": attribute_id}},
                {"op": "delete_rows", "table": "items",
                 "where": {"id": item_id}},
            ]},
            inverse={"ops": inverse_ops},
        )
    return {"deleted": True, "id": attribute_id, "values": len(values),
            "options": len(options)}


# -- Case-count metric helpers (span-aware, shared by CLI and matrices) ----

def _att_matches_ref(att: dict[str, Any], ref: dict[str, Any]) -> bool:
    """Whether one reference row falls inside one attachment/link.

    Rules: whole links cover every ref on the source; row links only match
    row references by start_y/length_y/start_z (a row-only reference covers
    all columns; an attachment without a column range covers the whole row);
    text-span links only match text references (not row refs) and ignore
    region-bound references unless the attachment itself is a case_ref bound
    to that region.
    """
    if att.get("source_id") != ref.get("source_id"):
        return False
    kind = att.get("kind")
    if kind == "whole":
        return True
    ranges = att.get("ranges") or []
    if kind == "row":
        ry = ref.get("start_y")
        if ry is None:
            return False
        r_region = ref.get("region_id")
        is_case_ref = att.get("origin") == "case_ref"
        if r_region is not None and not is_case_ref:
            # A region-bound reference is exclusive to its region and never
            # matches a plain row attachment.
            return False
        r_ly = int(ref.get("length_y") or 0) or 1
        r_sz = ref.get("start_z")
        for rg in ranges:
            if rg.get("start_y") is None:
                continue
            rg_region = rg.get("region_id")
            if rg_region is not None and r_region != rg_region:
                continue
            if r_region is not None and rg_region is None and not is_case_ref:
                continue
            a_sy = int(rg.get("start_y") or 0)
            a_ly = int(rg.get("length_y") or 0)
            if not (int(ry) < a_sy + a_ly and a_sy < int(ry) + r_ly):
                continue
            a_sz = rg.get("start_z")
            if a_sz is None or r_sz is None:
                return True
            a_lz = int(rg.get("length_z") or 0) or 1
            r_lz = int(ref.get("length_z") or 0) or 1
            if int(r_sz) < int(a_sz) + a_lz and int(a_sz) < int(r_sz) + r_lz:
                return True
        return False
    # span (explicit span link or imported case-target ref attachment)
    if ref.get("start_y") is not None:
        return False  # a row reference never matches a text-span link
    r_region = ref.get("region_id")
    is_case_ref = att.get("origin") == "case_ref"
    if r_region is not None and not is_case_ref:
        return False
    r_start = int(ref.get("start_x") or 0)
    r_len = int(ref.get("length_x") or 0)
    for rg in ranges:
        if rg.get("start_y") is not None:
            continue
        rng_region = rg.get("region_id")
        if rng_region:
            if rng_region != r_region:
                continue
        elif r_region is not None:
            continue
        a = int(rg.get("start") or 0)
        al = int(rg.get("length") or 0)
        if al <= 0:
            return True
        if r_len <= 0 or (r_start < a + al and a < r_start + r_len):
            return True
    return False


def _object_attachments(project: Project, object_ids: list[str]
                        ) -> dict[str, list[dict[str, Any]]]:
    case_ids = [oid for oid in object_ids
                if (items_svc.get(project, oid) or {}).get("type") == ItemType.CASE]
    mapping = attachment_map(project, case_ids) if case_ids else {}
    out: dict[str, list[dict[str, Any]]] = {}
    for oid in object_ids:
        item = items_svc.get(project, oid)
        if item is None:
            out[oid] = []
        elif item["type"] == ItemType.CASE:
            out[oid] = mapping[oid]["attachments"]
        elif item["type"] in (ItemType.SOURCE, ItemType.MEMO):
            out[oid] = [{"kind": "whole", "source_id": oid, "ranges": []}]
        else:
            out[oid] = []
    return out


def scope_restriction(project: Project, scope_ids: list[str] | None
                      ) -> dict[str, Any] | None:
    """Resolve scope ids into unrestricted sources + case attachment ranges.

    Non-case scope items (folders, sources, codes) include every reference in
    their sources.  A case scope is stricter: only references that overlap
    that case's attachment ranges are in scope, so a source shared with
    another case never leaks that other case's exclusive evidence.
    """
    if not scope_ids:
        return None
    from . import queries as queries_svc

    unrestricted: set[str] = set()
    attachments: list[dict[str, Any]] = []
    case_ids: set[str] = set()

    def _expand(scope_id: str, seen: set[str]) -> list[str]:
        item = items_svc.get(project, scope_id)
        if item is None or scope_id in seen:
            return []
        if item["type"] == ItemType.SET:
            seen.add(scope_id)
            from . import sets as sets_svc
            out: list[str] = []
            for member_id in sets_svc.member_ids(project, scope_id):
                out.extend(_expand(member_id, seen))
            return out
        seen.add(scope_id)
        return [scope_id]

    expanded_seen: set[str] = set()
    for raw_sid in scope_ids:
        for sid in _expand(raw_sid, expanded_seen):
            item = items_svc.get(project, sid)
            if item is None:
                continue
            if item["type"] == ItemType.CASE:
                if sid in case_ids:
                    continue
                case_ids.add(sid)
                mapping = attachment_map(project, [sid])[sid]
                attachments.extend(mapping.get("attachments") or [])
            else:
                unrestricted.update(
                    queries_svc.sources_for_scope(project, [sid]))
    all_sources = set(unrestricted) | {
        a.get("source_id") for a in attachments if a.get("source_id")}
    return {"unrestricted_sources": unrestricted,
            "attachments": attachments, "all_sources": all_sources,
            "case_ids": case_ids}


def object_in_scope(project: Project, object_id: str,
                    restriction: dict[str, Any] | None) -> bool:
    """Whether a comparison object belongs to the scoped evidence set.

    A case scope includes only the scoped case object(s) themselves: another
    case attached to the same shared source must not contribute when the
    scope names a single case.  Non-case (source/memo) objects follow the
    scope's source set.
    """
    if restriction is None:
        return True
    item = items_svc.get(project, object_id)
    if item is None:
        return False
    if item["type"] == ItemType.CASE:
        if restriction.get("case_disjoint"):
            return False
        case_ids = restriction.get("case_ids") or set()
        if object_id in case_ids:
            return True
        mapping = attachment_map(project, [object_id])[object_id]
        atts = mapping.get("attachments") or []
        # A case explicitly covered by a source/folder scope stays included
        # even when a case scope is also present.
        unscoped = restriction.get("unrestricted_sources") or set()
        if unscoped and any(a.get("source_id") in unscoped for a in atts):
            return True
        if not case_ids:
            return any(a.get("source_id") in restriction["all_sources"]
                       for a in atts)
        return False
    return object_id in restriction["all_sources"]


def ref_matches_scope(ref: dict[str, Any],
                      restriction: dict[str, Any] | None) -> bool:
    if restriction is None:
        return True
    if not isinstance(ref, dict):
        ref = dict(ref)
    if ref.get("source_id") in restriction["unrestricted_sources"]:
        return True
    return any(_att_matches_ref(att, ref)
               for att in restriction["attachments"])


def attachment_overlap_objects(project: Project, object_ids: list[str],
                               refs: list[dict[str, Any]], *,
                               scope_sources: set[str] | None = None
                               ) -> set[str]:
    """Objects whose attachments overlap at least one coding reference."""
    attachments_by_obj = _object_attachments(project, list(object_ids))
    out: set[str] = set()
    for oid in object_ids:
        for att in attachments_by_obj.get(oid, []):
            if scope_sources is not None \
                    and att.get("source_id") not in scope_sources:
                continue
            if any(_att_matches_ref(att, ref) for ref in refs):
                out.add(oid)
                break
    return out


def objects_in_scope(project: Project, object_ids: list[str],
                     scope_sources: set[str] | None) -> set[str]:
    """Objects attached (at least partly) to sources inside *scope_sources*."""
    if scope_sources is None:
        return set(object_ids)
    attachments_by_obj = _object_attachments(project, list(object_ids))
    out: set[str] = set()
    for oid in object_ids:
        item = items_svc.get(project, oid)
        if item is None:
            continue
        if item["type"] == ItemType.CASE:
            if any(att.get("source_id") in scope_sources
                   for att in attachments_by_obj.get(oid, [])):
                out.add(oid)
        elif oid in scope_sources:
            out.add(oid)
    return out


def _descriptor_attr_item_sets(project: Project, desc: dict[str, Any]
                               ) -> dict[str, list[str]]:
    """Backward-compatible wrapper: value -> matching object ids."""
    return {desc.get("value"): _descriptor_attr_objects(project, desc)}


def _descriptor_attr_objects(project: Project, desc: dict[str, Any]
                             ) -> list[str]:
    """Objects matching an attribute_value descriptor's predicate.

    Delegates to the canonical resolver so operators, value lists, unassigned
    predicates and typed JSON values (e.g. boolean true) behave identically
    across every comparison metric.
    """
    from . import queries as queries_svc
    return queries_svc._matching_object_ids(project, desc)


def _descriptor_code_ids(project: Project, desc: dict[str, Any]) -> list[str]:
    """Resolve a code descriptor to codable code ids.

    Categories are never directly codable and always expand to their code
    descendants; other codes expand only with ``include_children``.
    """
    ids: list[str] = []
    if desc.get("id"):
        ids = [desc["id"]]
    elif isinstance(desc.get("ids"), list):
        ids = list(desc["ids"])
    expanded_ids: list[str] = []
    for cid in ids:
        item = items_svc.get(project, cid)
        if item is None or item["type"] != ItemType.CODE:
            continue
        if desc.get("include_children") or (item.get("code_role") or "theme") == "category":
            for sid in items_svc.subtree_ids(project, cid):
                sub = items_svc.get(project, sid)
                if sub is not None and sub["type"] == ItemType.CODE \
                        and sid not in expanded_ids:
                    expanded_ids.append(sid)
        elif cid not in expanded_ids:
            expanded_ids.append(cid)
    return expanded_ids


def _refs_for_descriptor(project: Project, desc: dict[str, Any],
                         restriction: dict[str, Any] | None,
                         hidden: set[str] | None = None
                         ) -> list[dict[str, Any]]:
    ids = _descriptor_code_ids(project, desc)
    if hidden:
        ids = [i for i in ids if i not in hidden]
    if not ids:
        return []
    ph = ",".join("?" for _ in ids)
    rows = [dict(r) for r in project.query(
        f"SELECT id, code_id, source_id, region_id, ref_type, start_x, "
        f"length_x, start_y, length_y, start_z FROM coding_references "
        f"WHERE code_id IN ({ph})", ids)]
    if hidden:
        rows = [r for r in rows
                if r["source_id"] not in hidden and r["code_id"] not in hidden]
    if restriction is not None:
        from . import queries as queries_svc
        rows = [r for r in rows if ref_matches_scope(r, restriction)]
        clipped: list[dict[str, Any]] = []
        for r in rows:
            clipped.extend(
                dict(x) if not isinstance(x, dict) else x
                for x in queries_svc._scope_clip_ref(r, restriction))
        rows = clipped
    return rows


def case_metric_cells(project: Project, rows: list[dict[str, Any]],
                      columns: list[dict[str, Any]], *,
                      scope_sources: set[str] | None = None,
                      scope_ids: list[str] | None = None,
                      restriction_override: dict[str, Any] | None = None
                      ) -> list[list[int]]:
    """Span-aware object counts for ``cases``/``items`` comparison metrics."""
    restriction = (restriction_override
                   if restriction_override is not None
                   else (scope_restriction(project, scope_ids)
                         if scope_ids else None))
    if restriction is not None:
        scope_sources = restriction["all_sources"]

    def attr_objs(desc: dict[str, Any]) -> list[str]:
        return _descriptor_attr_objects(project, desc)

    cells: list[list[int]] = []
    for row in rows:
        line: list[int] = []
        for col in columns:
            rk, ck = row.get("kind"), col.get("kind")
            if rk == "attribute_value" and ck == "attribute_value":
                rset = set(attr_objs(row))
                cset = set(attr_objs(col))
                inter = rset & cset
                if restriction is not None:
                    inter = {o for o in inter
                             if object_in_scope(project, o, restriction)}
                line.append(len(inter))
            elif rk == "code" and ck == "attribute_value":
                objs = attr_objs(col)
                if restriction is not None:
                    objs = [o for o in objs
                            if object_in_scope(project, o, restriction)]
                line.append(len(attachment_overlap_objects(
                    project, objs,
                    _refs_for_descriptor(project, row, restriction),
                    scope_sources=scope_sources)))
            elif rk == "attribute_value" and ck == "code":
                objs = attr_objs(row)
                if restriction is not None:
                    objs = [o for o in objs
                            if object_in_scope(project, o, restriction)]
                line.append(len(attachment_overlap_objects(
                    project, objs,
                    _refs_for_descriptor(project, col, restriction),
                    scope_sources=scope_sources)))
            else:
                raise ValueError(
                    "cases/items metrics require attribute_value descriptors; "
                    "code descriptors may only be paired with attribute_value")
        cells.append(line)
    return cells


def crosstab_reference_cells(project: Project, rows: list[dict[str, Any]],
                             columns: list[dict[str, Any]], *,
                             scope_ids: list[str] | None = None,
                             hidden: set[str] | None = None,
                             restriction_override: dict[str, Any] | None = None,
                             source_ids: set[str] | None = None
                             ) -> list[list[int]]:
    """Distinct-reference counts for code x attribute crosstabs.

    Each cell counts distinct ``coding_references`` rows (identity, not merged
    intervals) of the row code(s) overlapping any attachment of the objects
    holding the column attribute value.  Categories expand to descendants;
    case scopes restrict references to that case's attachment ranges.
    """
    restriction = (restriction_override
                   if restriction_override is not None
                   else (scope_restriction(project, scope_ids)
                         if scope_ids else None))
    col_maps: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    for col in columns:
        if col.get("kind") != "attribute_value":
            raise ValueError(
                "crosstab reference metric requires attribute_value columns")
        objs = _descriptor_attr_objects(project, col)
        if hidden:
            objs = [o for o in objs if o not in hidden]
        if restriction is not None:
            objs = [o for o in objs
                    if object_in_scope(project, o, restriction)]
        col_maps.append((col, _object_attachments(project, objs)))
    cells: list[list[int]] = []
    for row in rows:
        refs = _refs_for_descriptor(project, row, restriction, hidden)
        if source_ids is not None:
            refs = [r for r in refs if r.get("source_id") in source_ids]
        line: list[int] = []
        for _col, attachments_by_obj in col_maps:
            ref_ids: set[str] = set()
            for atts in attachments_by_obj.values():
                for ref in refs:
                    if ref["id"] in ref_ids:
                        continue
                    if any(_att_matches_ref(att, ref) for att in atts):
                        ref_ids.add(ref["id"])
            line.append(len(ref_ids))
        cells.append(line)
    return cells


def compare_reference_cells(project: Project, rows: list[dict[str, Any]],
                            columns: list[dict[str, Any]], *,
                            scope_ids: list[str] | None = None
                            ) -> list[list[int]]:
    """Distinct-reference counts for compare matrices of any shape.

    Code x attribute-value cells use the same distinct-reference identity
    rule as the crosstab references metric, in either orientation, so adding
    or transposing other operands never changes an unchanged cell.
    """
    from . import queries as queries_svc
    cells: list[list[int]] = []
    for row in rows:
        line: list[int] = []
        for col in columns:
            rk, ck = row.get("kind"), col.get("kind")
            if rk == "code" and ck == "attribute_value":
                line.append(crosstab_reference_cells(
                    project, [row], [col], scope_ids=scope_ids)[0][0])
            elif rk == "attribute_value" and ck == "code":
                line.append(crosstab_reference_cells(
                    project, [col], [row], scope_ids=scope_ids)[0][0])
            else:
                line.append(queries_svc.matrix_coding(
                    project, [row], [col], scope_ids=scope_ids,
                    count="references")["cells"][0][0])
        cells.append(line)
    return cells
