"""Materialize complete native survey datasets into the qualix v5 model.

Complete datasets come from the native bridge only when the dataset entry
carries ``complete: true`` plus every ordered row (legacy preview-only
``sample_rows`` exports keep the historical import path).  The materializer:

* creates one generated response source per dataset row with cell regions
  (``kind='cell'``) for nonempty codable answers, mirroring survey import;
* records datasets / dataset_columns / dataset_rows / tracking markers;
* binds existing native cases through classification-scoped identifier
  matching (no duplicate cases);
* returns the context needed to resolve cell-bound coding references.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
import uuid
from typing import Any
from xml.etree import ElementTree as ET

from ..db import new_id, utcnow
from ..namecodec import decode_text
from .nvp_attributes import (NATIVE_DATASET_COLUMN_TYPES, parse_properties_xml)

DATASET_NAMESPACE = uuid.UUID("3f2c8e0a-4f6e-5b7a-9d1c-2a8b6c4d0e1f")


def _dec(value: Any) -> str:
    if value is None:
        return ""
    s = str(value)
    try:
        return decode_text(s) if s else s
    except ValueError:
        return s


def _nfc(value: Any) -> str:
    return unicodedata.normalize("NFC", "" if value is None else str(value)).strip()


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_dataset_columns(meta_xml: str | None) -> list[dict[str, Any]]:
    """Parse ``<DatasetColumns>`` metadata in physical column order."""
    out: list[dict[str, Any]] = []
    if not meta_xml:
        return out
    try:
        root = ET.fromstring(meta_xml)
    except ET.ParseError:
        return out
    index = 0
    for node in root.iter():
        if _local(node.tag) != "Column":
            continue
        props: dict[str, str] = {}
        for child in node.iter():
            if _local(child.tag) == "Property" and child.attrib.get("Key"):
                props[child.attrib["Key"]] = child.attrib.get("Value", "")
        native_type = props.get("DataType", "String")
        data_type, role = NATIVE_DATASET_COLUMN_TYPES.get(
            native_type, ("text", "classifying"))
        out.append({
            "physical_ordinal": index,
            "display_name": props.get("DisplayName", f"Column {index}"),
            "display_order": _int_or_none(props.get("DisplayOrder")),
            "native_type": native_type,
            "data_type": data_type,
            "role": role,
            "visible": props.get("Visible", "1") not in ("0", "false", "False"),
            "width": _int_or_none(props.get("Width")),
            "precision": _int_or_none(props.get("DataPrecision")),
        })
        index += 1
    return out


def _int_or_none(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


class DatasetSpanError(ValueError):
    """Native cell span cannot be resolved without guessing."""

    def __init__(self, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.reason = reason


def _utf16_boundaries(text: str) -> tuple[dict[int, int], int]:
    boundaries: dict[int, int] = {0: 0}
    units = 0
    for index, ch in enumerate(text):
        units += 2 if ord(ch) > 0xFFFF else 1
        boundaries[units] = index + 1
    return boundaries, units


def resolve_cell_span(text: str, *, start_x: Any, length_x: Any,
                      of_x: Any) -> dict[str, Any]:
    """Resolve a native cell-local span against the selected unit contract.

    Returns code-point ``start_x``/``length_x`` plus the detected unit and
    whether the verified native ``+4`` whole-cell overhang was applied.
    Raises :class:`DatasetSpanError` with a stable reason code on ambiguity.
    """
    if isinstance(start_x, bool) or isinstance(length_x, bool):
        raise DatasetSpanError("dataset_invalid_coordinates")
    try:
        sx = int(start_x)
        lx = int(length_x)
    except (TypeError, ValueError):
        raise DatasetSpanError("dataset_invalid_coordinates")
    ofx: int | None
    if of_x is None or str(of_x).strip() == "":
        ofx = None
    else:
        try:
            ofx = int(of_x)
        except (TypeError, ValueError):
            raise DatasetSpanError("dataset_ofx_invalid")
    cp_len = len(text)
    u16_boundaries, u16_len = _utf16_boundaries(text)
    if ofx is not None:
        if ofx == cp_len:
            unit = "cp"
        elif ofx == u16_len:
            unit = "utf16"
        else:
            raise DatasetSpanError("dataset_ofx_mismatch")
    else:
        if cp_len != u16_len:
            raise DatasetSpanError("dataset_offset_unit_ambiguous")
        unit = "cp"
    if sx < 0 or lx <= 0:
        raise DatasetSpanError("dataset_span_out_of_bounds")
    # Verified native exception: NVivo auto-code references that cover the
    # whole cell may carry exactly four extra units while OfX records the true
    # cell length.  This is intentionally narrow (no general tolerance).
    if (sx == 0 and ofx is not None and lx == ofx + 4
            and unit == "cp"):
        return {"start_x": 0, "length_x": cp_len, "unit": "cp",
                "adjusted": True, "of_x": ofx}
    if (sx == 0 and ofx is not None and lx == ofx + 4
            and unit == "utf16" and ofx == u16_len):
        return {"start_x": 0, "length_x": cp_len, "unit": "utf16",
                "adjusted": True, "of_x": ofx}
    if unit == "utf16":
        if sx not in u16_boundaries or (sx + lx) not in u16_boundaries:
            raise DatasetSpanError("dataset_offset_splits_surrogate")
        start_cp = u16_boundaries[sx]
        end_cp = u16_boundaries[sx + lx]
        if end_cp <= start_cp:
            raise DatasetSpanError("dataset_span_out_of_bounds")
        return {"start_x": start_cp, "length_x": end_cp - start_cp,
                "unit": "utf16", "adjusted": False, "of_x": ofx}
    if sx + lx > cp_len:
        raise DatasetSpanError("dataset_span_out_of_bounds")
    return {"start_x": sx, "length_x": lx, "unit": "cp",
            "adjusted": False, "of_x": ofx}


def _physical_columns(entry: dict[str, Any]) -> list[dict[str, Any]]:
    info = entry.get("column_info")
    if isinstance(info, list) and info:
        cols = [c for c in info if isinstance(c, dict) and c.get("name")]
        return cols
    names = entry.get("columns") or []
    return [{"name": n} for n in names if isinstance(n, str)]


def is_complete_dataset(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and entry.get("complete") is True
        and isinstance(entry.get("rows"), list)
        and isinstance(entry.get("row_count"), int)
    )


def dataset_source_id(entry: dict[str, Any]) -> str:
    sid = entry.get("source_id")
    if sid:
        return str(sid).strip("{}").lower()
    name = str(entry.get("name") or "")
    return name[8:].lower() if name.lower().startswith("dataset_") else ""


def complete_entries(payload: dict[str, Any], mapped: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for entry in payload.get("datasets") or []:
        if not is_complete_dataset(entry):
            continue
        sid = dataset_source_id(entry)
        if sid in mapped:
            out.append(entry)
    return out


def prepare_dataset(
    entry: dict[str, Any],
    *,
    anchor_id: str,
    anchor_name: str,
    anchor_props: dict[str, str],
    meta_xml: str | None,
    mapped: dict[str, Any],
    by_id: dict[str, dict[str, Any]],
    class_members: list[tuple[str, str]],
    item_value_assign: list[tuple[str, str, Any]],
    attr_class: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Validate a complete dataset and build its import context."""
    rows_in = entry["rows"]
    row_count = int(entry["row_count"])
    if len(rows_in) != row_count:
        raise ValueError(
            f"native dataset {anchor_id} is incomplete: expected {row_count} "
            f"rows, got {len(rows_in)}")
    if row_count > 100000:
        raise ValueError(
            f"native dataset {anchor_id} has {row_count} rows, exceeding the supported limit 100000")
    phys_cols = _physical_columns(entry)
    if not phys_cols:
        raise ValueError(f"native dataset {anchor_id} has no columns")
    col_names = [str(c["name"]) for c in phys_cols]
    meta = parse_dataset_columns(meta_xml)
    # Metadata <Column> entries are in physical order; pair by ColumnN suffix
    # when available, otherwise by physical position.
    meta_by_physical: dict[int, dict[str, Any]] = {}
    for idx, m in enumerate(meta):
        m = dict(m)
        m["physical_ordinal"] = idx
        meta_by_physical[idx] = m
    columns: list[dict[str, Any]] = []
    for pos, info in enumerate(phys_cols):
        name = col_names[pos]
        suffix = None
        if name.startswith("Column"):
            try:
                suffix = int(name[6:])
            except ValueError:
                suffix = None
        if suffix is None:
            continue  # RowId / ModifiedDate / metadata helpers
        m = meta_by_physical.get(suffix) or meta_by_physical.get(pos) or {}
        native_type = m.get("native_type", "String")
        data_type, role = NATIVE_DATASET_COLUMN_TYPES.get(
            native_type, ("text", "classifying"))
        columns.append({
            "ordinal": suffix,
            "physical_position": pos,
            "name": name,
            "display_name": m.get("display_name") or name,
            "display_order": m.get("display_order"),
            "native_type": native_type,
            "data_type": data_type,
            "role": role,
            "question_text": (m.get("display_name") or name) if role == "codable" else "",
            "visible": m.get("visible", True),
            "width": m.get("width"),
            "precision": m.get("precision"),
            "attribute_id": None,
        })
    if not columns:
        raise ValueError(f"native dataset {anchor_id} has no ColumnN physical columns")
    if len(columns) > 500:
        raise ValueError(
            f"native dataset {anchor_id} has {len(columns)} columns, exceeding the supported limit 500")
    ordinals = [c["ordinal"] for c in columns]
    if len(set(ordinals)) != len(ordinals):
        raise ValueError(
            f"native dataset {anchor_id} has duplicate physical column ordinals")
    max_ordinal = max(ordinals)
    if min(ordinals) < 0 or max_ordinal > 10000 or row_count * (max_ordinal + 1) > 50_000_000:
        raise ValueError(
            f"native dataset {anchor_id} has unsupported sparse/extreme column ordinals")
    col_by_ordinal = {c["ordinal"]: c for c in columns}
    unsupported_columns = [
        str(c["name"]) for c in phys_cols
        if str(c["name"]) not in ("RowId", "ModifiedDate")
        and not (str(c["name"]).startswith("Column")
                 and str(c["name"])[6:].isdigit())]

    # Anchor scope: original native chain, classification and respondent index.
    diagnostics: list[dict[str, Any]] = []
    raw_id_col = anchor_props.get("SurveyImportRespondentColumnIndex")
    id_column: int | None
    if raw_id_col is None or str(raw_id_col).strip() == "":
        id_column = 0 if 0 in col_by_ordinal else None
        diagnostics.append({"code": "dataset_respondent_column_missing",
                            "fallback": id_column})
    else:
        id_column = _int_or_none(raw_id_col)
        if id_column is None or id_column not in col_by_ordinal:
            diagnostics.append({"code": "dataset_respondent_column_invalid",
                                "value": str(raw_id_col)})
            id_column = None
    classification_id = str(
        anchor_props.get("SurveyImportClassificationId") or "").strip("{}").lower() or None
    case_location_id = str(
        anchor_props.get("SurveyImportCaseLocationId") or "").strip("{}").lower() or None

    # Verified, classification-scoped case identifier matching.  Never widen
    # to all project cases when membership metadata is missing or empty.
    candidate_cases: set[str] = set()
    if classification_id:
        for item_id, cls_id in class_members:
            if cls_id == classification_id and item_id in mapped \
                    and mapped[item_id][0] == "case":
                candidate_cases.add(item_id)
        if not candidate_cases:
            diagnostics.append({"code": "dataset_classification_members_missing",
                                "classification_id": classification_id})
    else:
        diagnostics.append({"code": "dataset_classification_missing"})
    if case_location_id:
        candidate_cases.discard(case_location_id)
    for name in unsupported_columns:
        diagnostics.append({"code": "dataset_unsupported_column",
                            "column": name})
    name_counts: dict[str, int] = {}
    name_to_case: dict[str, str] = {}
    for cid in candidate_cases:
        key = _nfc(_dec(by_id[cid].get("Name")))
        name_counts[key] = name_counts.get(key, 0) + 1
        name_to_case.setdefault(key, cid)
    case_by_identifier = {
        key: name_to_case[key] for key in name_counts if name_counts[key] == 1}

    rows: list[dict[str, Any]] = []
    row_by_native_id: dict[int, int] = {}
    seen_row_ids: set[int] = set()
    unmatched_rows = 0
    matched_case_ids: set[str] = set()
    prepared_inputs: list[dict[str, Any]] = []
    for idx, raw in enumerate(rows_in):
        if not isinstance(raw, dict):
            raise ValueError(f"native dataset {anchor_id} row {idx} is not an object")
        raw_row_id = raw.get("RowId")
        if isinstance(raw_row_id, bool) or not isinstance(raw_row_id, int) \
                or raw_row_id < 1:
            raise ValueError(
                f"native dataset {anchor_id} row {idx} has missing or invalid RowId")
        if raw_row_id in seen_row_ids:
            raise ValueError(
                f"native dataset {anchor_id} has duplicate native RowId {raw_row_id}")
        seen_row_ids.add(raw_row_id)
        values: dict[int, Any] = {}
        for c in columns:
            values[c["ordinal"]] = raw.get(c["name"])
        ident_raw = values.get(id_column) if id_column is not None else None
        identifier = "" if ident_raw is None else str(ident_raw)
        prepared_inputs.append({
            "row_index": idx, "native_row_id": raw_row_id, "values": values,
            "identifier": identifier,
            "modified_at": raw.get("ModifiedDate"),
        })
    ident_counts: dict[str, int] = {}
    for item in prepared_inputs:
        key = _nfc(item["identifier"])
        if key:
            ident_counts[key] = ident_counts.get(key, 0) + 1
    duplicate_keys = {k for k, n in ident_counts.items() if n > 1}
    duplicate_identifiers = sum(ident_counts[k] for k in duplicate_keys)
    for item in prepared_inputs:
        key = _nfc(item["identifier"])
        case_id = (case_by_identifier.get(key)
                   if key and key not in duplicate_keys else None)
        if case_id:
            matched_case_ids.add(case_id)
        else:
            unmatched_rows += 1
        item["case_id"] = case_id
        rows.append(item)
        row_by_native_id[item["native_row_id"]] = item["row_index"]
    direct_attr_matches = 0
    attr_counts: dict[str, int] = {}
    attr_by_name: dict[str, str] = {}
    # Resolve attribute ids by decoded name in the anchor classification;
    # ambiguous names stay unbound with a diagnostic.
    for nid, spec in mapped.items():
        if spec[0] != "attribute":
            continue
        if classification_id and attr_class is not None \
                and attr_class.get(nid) != classification_id:
            continue
        aname = _nfc(_dec(by_id[nid].get("Name"))).casefold()
        if aname:
            attr_counts[aname] = attr_counts.get(aname, 0) + 1
            attr_by_name.setdefault(aname, nid)
    unique_attrs = {k: v for k, v in attr_by_name.items() if attr_counts.get(k) == 1}
    for c in columns:
        if c["role"] == "classifying":
            key = _nfc(c["display_name"]).casefold()
            if attr_counts.get(key, 0) > 1:
                diagnostics.append({"code": "dataset_attribute_name_ambiguous",
                                    "column": c["name"],
                                    "display_name": c["display_name"]})
            hit = unique_attrs.get(key)
            if hit:
                c["attribute_id"] = hit
                direct_attr_matches += 1
    for c in columns:
        if c["role"] == "classifying" and c["attribute_id"] is None:
            diagnostics.append({
                "code": "dataset_column_attribute_unmatched",
                "column": c["name"],
                "display_name": c["display_name"],
            })
    bound_attr_ids = {c["attribute_id"] for c in columns if c.get("attribute_id")}
    unbound_attrs = [nid for nid in unique_attrs.values()
                     if nid not in bound_attr_ids]
    if unbound_attrs:
        diagnostics.append({
            "code": "dataset_attribute_provenance_incomplete",
            "count": len(unbound_attrs),
        })
    return {
        "source_id": anchor_id,
        "name": anchor_name,
        "anchor_props": anchor_props,
        "classification_id": classification_id,
        "case_location_id": case_location_id,
        "columns": columns,
        "columns_by_ordinal": col_by_ordinal,
        "id_column": id_column,
        "rows": rows,
        "row_by_native_id": row_by_native_id,
        "response_sources": {},
        "cells": {},
        "counts": {
            "dataset_rows": len(rows),
            "dataset_columns": len(columns),
            "dataset_codable_columns": sum(1 for c in columns if c["role"] == "codable"),
            "dataset_classifying_columns": sum(1 for c in columns if c["role"] == "classifying"),
            "dataset_cases_matched": len(matched_case_ids),
            "dataset_cases_unmatched_rows": unmatched_rows,
            "dataset_duplicate_identifiers": duplicate_identifiers,
            "dataset_direct_attribute_matches": direct_attr_matches,
        },
        "diagnostics": diagnostics,
        "matched_case_ids": matched_case_ids,
        "candidate_cases": candidate_cases,
    }


def _response_name(anchor_name: str, row_index: int) -> str:
    base = f"Response {row_index + 1:03d}"
    suffix = f" - {anchor_name}" if anchor_name else ""
    return (base + suffix)[:200]


def materialize_dataset(
    project: Any,
    ctx: dict[str, Any],
    *,
    anchor_parent_id: str | None,
    report: dict[str, Any],
    imported_attr_values: dict[tuple[str, str], list[str]] | None = None,
) -> None:
    """Create response sources, cell regions and dataset mapping rows."""
    from ..text import word_count
    from ..services.items import _refresh_descendant_paths  # noqa: F401 (api)

    anchor_id = ctx["source_id"]
    now = utcnow()
    parent_hier = ""
    if anchor_parent_id:
        row = project.query_one(
            "SELECT hierarchical_name FROM items WHERE id = ?", (anchor_parent_id,))
        parent_hier = (row["hierarchical_name"] if row else "") or ""
    next_ordinal = int(project.scalar(
        "SELECT COALESCE(MAX(ordinal), -1) + 1 FROM items WHERE parent_id IS ?",
        (anchor_parent_id,)) or 0)
    existing_names = {
        r["name"] for r in project.query(
            "SELECT name FROM items WHERE parent_id IS ?", (anchor_parent_id,))}
    cols = ctx["columns"]
    codable = [c for c in cols if c["role"] == "codable"]
    for r in ctx["rows"]:
        row_index = r["row_index"]
        blocks: list[str] = []
        pending: list[dict[str, Any]] = []
        cursor = 0
        for c in codable:
            ordinal = c["ordinal"]
            raw = r["values"].get(ordinal)
            answer = "" if raw is None else str(raw)
            if not answer:
                continue
            heading = c["question_text"] or c["display_name"] or c["name"]
            if blocks:
                cursor += 2
            start_answer = cursor + len(heading) + 2
            block = f"{heading}: {answer}"
            blocks.append(block)
            cursor += len(block)
            pending.append({
                "ordinal": ordinal,
                "column_name": c["name"],
                "column_display_name": c["display_name"],
                "start_x": start_answer,
                "length_x": len(answer),
                "text": answer,
            })
        text = "\n\n".join(blocks)
        src_id = str(uuid.uuid5(
            DATASET_NAMESPACE, f"{anchor_id}:row:{row_index}"))
        base_name = _response_name(ctx["name"], row_index)
        name = base_name
        n = 2
        while name in existing_names:
            name = f"{base_name[:190]} ({n})"
            n += 1
        existing_names.add(name)
        hier = f"{parent_hier}\\{name}" if parent_hier else name
        props = {"dataset_id": anchor_id, "row_index": row_index,
                 "kind": "survey_response"}
        project.execute(
            """INSERT INTO items
               (id, type, subtype, parent_id, ordinal, name, description,
                hierarchical_name, system, readonly, aggregate, color_argb, props,
                created_at, modified_at, created_by, modified_by)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (src_id, "source", "text", anchor_parent_id, next_ordinal, name,
             "", hier, 0, 0, 0, None, json.dumps(props), now, now, None, None),
        )
        next_ordinal += 1
        digest = hashlib.sha256(
            unicodedata.normalize("NFC", text).encode("utf-8")).hexdigest()
        meta = {
            "dataset_id": anchor_id,
            "row_index": row_index,
            "identifier": r["identifier"],
            "native_row_id": r["native_row_id"],
            "native_dataset": ctx["name"],
        }
        project.execute(
            """INSERT INTO sources
               (item_id, format, plain_text, content, metadata, word_count,
                char_count, modified_at, sha256, origin)
               VALUES (?,?,?,NULL,?,?,?,?,?,'survey_response')""",
            (src_id, "text", text, json.dumps(meta), word_count(text),
             len(text), now, digest),
        )
        project.execute("DELETE FROM source_fts WHERE item_id = ?", (src_id,))
        project.execute("INSERT INTO source_fts(item_id, text) VALUES (?,?)",
                        (src_id, text))
        ctx["response_sources"][row_index] = src_id
        report["sources"] += 1
        report["dataset_response_sources"] = report.get(
            "dataset_response_sources", 0) + 1
        for idx, cell in enumerate(pending):
            rid = str(uuid.uuid5(
                DATASET_NAMESPACE,
                f"{anchor_id}:row:{row_index}:col:{cell['ordinal']}"))
            region_props = {
                "dataset_id": anchor_id,
                "row_index": row_index,
                "column_ordinal": cell["ordinal"],
                "column_name": cell["column_name"],
                "native_row_id": r["native_row_id"],
                "identifier": r["identifier"],
            }
            project.execute(
                """INSERT INTO regions
                   (id, source_id, ordinal, kind, start_x, length_x, start_y,
                    length_y, start_z, text, properties, entire, created_at,
                    modified_at, created_by, modified_by)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (rid, src_id, idx, "cell", cell["start_x"], cell["length_x"],
                 row_index, 1, cell["ordinal"], cell["text"],
                 json.dumps(region_props), 0, now, now, None, None),
            )
            ctx["cells"][(row_index, cell["ordinal"])] = {
                "region_id": rid,
                "source_id": src_id,
                "start_x": cell["start_x"],
                "length_x": cell["length_x"],
                "text": cell["text"],
            }
            report["regions"] += 1
            report["dataset_cell_regions"] = report.get(
                "dataset_cell_regions", 0) + 1

    cols = ctx["columns"]
    project.execute(
        """INSERT INTO datasets
           (source_id, name, layout, row_count, column_count, id_column,
            delimiter, encoding, created_at, modified_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (anchor_id, ctx["name"][:2048], "per_response", len(ctx["rows"]),
         len(cols), ctx["id_column"], ",", "utf-8", now, now),
    )
    for c in cols:
        cid = str(uuid.uuid5(
            DATASET_NAMESPACE, f"{anchor_id}:column:{c['ordinal']}"))
        c["id"] = cid
        meta_extra = {
            "native_type": c["native_type"],
            "display_order": c["display_order"],
            "visible": c["visible"],
            "width": c["width"],
            "precision": c["precision"],
        }
        project.execute(
            """INSERT INTO dataset_columns
               (id, dataset_id, ordinal, name, display_name, data_type, role,
                question_text, attribute_id, source_id)
               VALUES (?,?,?,?,?,?,?,?,?,NULL)""",
            (cid, anchor_id, c["ordinal"], c["name"], c["display_name"][:512],
             c["data_type"], c["role"], c["question_text"][:512],
             c["attribute_id"]),
        )
    for r in ctx["rows"]:
        project.execute(
            """INSERT INTO dataset_rows
               (dataset_id, row_index, identifier, case_id, source_id)
               VALUES (?,?,?,?,?)""",
            (anchor_id, r["row_index"], r["identifier"],
             r["case_id"], ctx["response_sources"].get(r["row_index"])),
        )
        # Immutable original lexical values, ordinal-indexed (null preserved).
        max_ordinal = max(c["ordinal"] for c in cols)
        ordered = [r["values"].get(i) for i in range(max_ordinal + 1)]
        project.execute(
            """INSERT INTO dataset_row_payloads
               (dataset_id, row_index, native_row_id, values_json, modified_at)
               VALUES (?,?,?,?,?)""",
            (anchor_id, r["row_index"], str(r["native_row_id"]),
             json.dumps(ordered, ensure_ascii=False), r.get("modified_at")),
        )
        report["dataset_row_payloads"] = report.get(
            "dataset_row_payloads", 0) + 1
        # Provenance: claim only values actually inserted by this import for
        # this matched case and a uniquely mapped classifying column.
        if imported_attr_values and r.get("case_id"):
            for c in cols:
                if c["role"] != "classifying" or not c.get("attribute_id"):
                    continue
                for value_row_id in imported_attr_values.get(
                        (r["case_id"], c["attribute_id"]), []):
                    project.execute(
                        """INSERT OR IGNORE INTO dataset_row_attributes
                           (dataset_id, row_index, attribute_id, value_id)
                           VALUES (?,?,?,?)""",
                        (anchor_id, r["row_index"], c["attribute_id"],
                         value_row_id),
                    )
                    report["dataset_row_attributes"] = report.get(
                        "dataset_row_attributes", 0) + 1
    project.execute(
        "INSERT OR REPLACE INTO dataset_value_tracking(dataset_id, tracked_at) "
        "VALUES (?,?)", (anchor_id, now))
    # Metadata-only survey summary on the anchor (never participant answers).
    summary = (
        f"Survey dataset: {ctx['name']}\nLayout: per_response\n"
        f"Rows: {len(ctx['rows'])}\nColumns: "
        + ", ".join(c["name"] for c in cols))
    row = project.query_one(
        "SELECT metadata FROM sources WHERE item_id = ?", (anchor_id,))
    try:
        anchor_meta = json.loads((row["metadata"] if row else None) or "{}")
    except ValueError:
        anchor_meta = {}
    anchor_meta.update({
        "dataset": True, "layout": "per_response",
        "row_count": len(ctx["rows"]), "column_count": len(cols),
        "columns": [c["name"] for c in cols],
    })
    digest = hashlib.sha256(
        unicodedata.normalize("NFC", summary).encode("utf-8")).hexdigest()
    project.execute(
        """UPDATE sources SET plain_text = ?, char_count = ?, word_count = ?,
           modified_at = ?, sha256 = ?, metadata = ? WHERE item_id = ?""",
        (summary, len(summary), word_count(summary), now, digest,
         json.dumps(anchor_meta), anchor_id),
    )
    project.execute("DELETE FROM source_fts WHERE item_id = ?", (anchor_id,))
    project.execute("INSERT INTO source_fts(item_id, text) VALUES (?,?)",
                    (anchor_id, summary))
    report["datasets_created"] = report.get("datasets_created", 0) + 1
    for key, val in ctx["counts"].items():
        report[key] = report.get(key, 0) + int(val)
    report.setdefault("dataset_diagnostics", []).extend(ctx["diagnostics"])
