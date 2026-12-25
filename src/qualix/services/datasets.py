"""Survey/questionnaire tabular inspection and import (GAP-INGEST-05)."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import unicodedata
from datetime import date
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from ..constants import DataType, ItemType, SourceFormat
from ..db import ConflictError, Project, new_id, utcnow
from . import audit as audit_svc
from . import cases as cases_svc
from . import items as items_svc
from . import privacy_guard as privacy_guard_svc
from . import sources as sources_svc

DATA_TYPES = ("text", "integer", "number", "date", "boolean",
              "single_select", "multi_select")
ROLES = ("codable", "classifying", "ignore")
LAYOUTS = ("single", "per_response", "per_question")
CASE_POLICIES = ("create_or_link", "create_only", "skip_existing")
EMPTY_CELL_POLICIES = ("skip", "store_empty")
DUPLICATE_IDENTIFIER_POLICIES = ("fail", "merge_rows", "suffix")
MAX_SURVEY_ROWS = 100_000
MAX_SURVEY_COLUMNS = 500


def _nfc(value: Any) -> str:
    return unicodedata.normalize("NFC", "" if value is None else str(value))


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _decode_text(data: bytes, encoding: str | None) -> tuple[str, str]:
    if encoding:
        try:
            return data.decode(encoding), encoding
        except (LookupError, UnicodeDecodeError) as exc:
            raise ValueError(f"could not decode using {encoding}: {exc}") from exc
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return data.decode("utf-16"), "utf-16"
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig"), "utf-8-sig"
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace"), "cp1252"


def _parse_csv_rows(data: bytes, suffix: str, encoding: str | None
                    ) -> tuple[list[list[str]], str, str, list[dict[str, Any]]]:
    raw, enc = _decode_text(data, encoding)
    delimiter = "\t" if suffix == ".tsv" else ","
    if suffix == ".csv":
        try:
            delimiter = csv.Sniffer().sniff(raw[:4096], delimiters=",;\t").delimiter
        except csv.Error:
            pass
    try:
        csv.field_size_limit(max(csv.field_size_limit(), 10 * 1024 * 1024))
    except OverflowError:
        pass
    try:
        rows = [list(r) for r in csv.reader(io.StringIO(raw), delimiter=delimiter)]
    except csv.Error as exc:
        raise ValueError(f"could not parse tabular file: {exc}") from exc
    return rows, delimiter, enc, []


def _xlsx_sheets(data: bytes, sheet: str | int | None
                 ) -> tuple[list[list[str]], str | None, list[str],
                            list[dict[str, Any]]]:
    try:
        zf = sources_svc._safe_zip(data)
    except ValueError as exc:
        raise ValueError(f"not a valid .xlsx ({exc})") from exc
    with zf:
        names = zf.namelist()
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root:
                if _local(si.tag) != "si":
                    continue
                shared.append("".join(
                    t.text or "" for t in si.iter() if _local(t.tag) == "t"))
        sheet_files = sorted(
            n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
        if not sheet_files:
            raise ValueError("not a valid .xlsx (no worksheets)")
        entries: list[tuple[str, str]] = []
        declared: list[str] = []
        if "xl/workbook.xml" in names:
            try:
                wb = ET.fromstring(zf.read("xl/workbook.xml"))
                rels: dict[str, str] = {}
                if "xl/_rels/workbook.xml.rels" in names:
                    rel_root = ET.fromstring(
                        zf.read("xl/_rels/workbook.xml.rels"))
                    for rel in rel_root.iter():
                        if _local(rel.tag) != "Relationship":
                            continue
                        rid = rel.get("Id") or ""
                        target = (rel.get("Target") or "").replace("\\", "/")
                        if target.startswith("/"):
                            full = target.lstrip("/")
                        elif target.startswith("xl/"):
                            full = target
                        else:
                            full = "xl/" + target.lstrip("./")
                        if rid and full in names:
                            rels[rid] = full
                for el in wb.iter():
                    if _local(el.tag) != "sheet":
                        continue
                    sname = _nfc(el.get("name") or "")
                    declared.append(sname)
                    rid = ""
                    for key, val in el.attrib.items():
                        if key.rsplit("}", 1)[-1] == "id":
                            rid = val
                            break
                    path = rels.get(rid)
                    if path:
                        entries.append((sname, path))
            except ET.ParseError:
                entries, declared = [], []
        if not entries:
            if declared and len(sheet_files) != len(declared):
                if Path(sheet_files[0]).name != "sheet1.xml":
                    raise ValueError("not a valid .xlsx (missing first worksheet)")
            entries = list(zip(declared or
                               [f"Sheet{i + 1}" for i in range(len(sheet_files))],
                               sheet_files))
            if not declared:
                entries = [(Path(p).stem, p) for p in sheet_files]
        sheet_names = [name for name, _p in entries]
        chosen = entries[0]
        if sheet is not None:
            if isinstance(sheet, int) and not isinstance(sheet, bool):
                if not (0 <= sheet < len(entries)):
                    raise ValueError(f"worksheet index out of range: {sheet}")
                chosen = entries[sheet]
            else:
                s = _nfc(sheet)
                if s.isdigit() and s not in sheet_names:
                    idx = int(s)
                    if not (0 <= idx < len(entries)):
                        raise ValueError(f"worksheet index out of range: {sheet}")
                    chosen = entries[idx]
                else:
                    match = next((e for e in entries if e[0] == s
                                  or e[0].casefold() == s.casefold()), None)
                    if match is None:
                        raise ValueError(
                            f"worksheet not found: {sheet!r}; available: "
                            + ", ".join(sheet_names))
                    chosen = match
        root = ET.fromstring(zf.read(chosen[1]))
    rows: list[list[str]] = []
    for row_el in root.iter():
        if _local(row_el.tag) != "row":
            continue
        cells: dict[int, str] = {}
        next_col = 0
        for c in row_el:
            if _local(c.tag) != "c":
                continue
            ref = c.get("r") or ""
            m = re.match(r"([A-Z]+)", ref)
            col = sources_svc._xlsx_col_index(m.group(1)) if m else next_col
            next_col = col + 1
            ctype = c.get("t")
            val = ""
            if ctype == "inlineStr":
                val = "".join(t.text or "" for t in c.iter()
                              if _local(t.tag) == "t")
            else:
                v = next((x for x in c if _local(x.tag) == "v"), None)
                if v is not None and v.text is not None:
                    if ctype == "s":
                        try:
                            val = shared[int(v.text)]
                        except (ValueError, IndexError):
                            val = v.text
                    elif ctype == "b":
                        val = "TRUE" if v.text == "1" else "FALSE"
                    else:
                        val = v.text
            cells[col] = val
        if cells:
            width = max(cells) + 1
            rows.append([cells.get(i, "") for i in range(width)])
    return rows, chosen[0], sheet_names, []


def _prepare_table(rows: list[list[str]], *,
                   encoding: str = "utf-8", delimiter: str = ","
                   ) -> tuple[list[str], list[list[str]], list[dict[str, Any]]]:
    warnings: list[dict[str, Any]] = []
    if not rows:
        raise ValueError("tabular file is empty")
    raw_headers = rows[0] if rows else []
    if not raw_headers or all(not str(v).strip() for v in raw_headers):
        raw_headers = [f"Col{i + 1}" for i in range(len(raw_headers))]
    headers: list[str] = []
    seen: dict[str, int] = {}
    for j, raw_name in enumerate(raw_headers):
        name = _nfc(raw_name).strip() or f"Col{j + 1}"
        key = name.casefold()
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1:
            warnings.append({"row": None, "column": j, "code": "duplicate_header",
                             "message": f"duplicate header {name!r} renamed"})
            name = f"{name} ({seen[key]})"
        headers.append(name)
    width = len(headers)
    if width > MAX_SURVEY_COLUMNS:
        raise ValueError(
            f"SURVEY_TOO_LARGE: {width} columns exceed the {MAX_SURVEY_COLUMNS} limit")
    body: list[list[str]] = []
    for r_idx, raw_row in enumerate(rows[1:], start=1):
        values = [_nfc(v) for v in raw_row]
        if not any(v.strip() for v in values):
            continue
        if len(values) > width:
            warnings.append({"row": r_idx, "column": None, "code": "ragged_row",
                             "message": f"row has {len(values)} cells; extra cells ignored"})
            values = values[:width]
        elif len(values) < width:
            warnings.append({"row": r_idx, "column": None, "code": "ragged_row",
                             "message": f"row has {len(values)} cells; padded empty"})
            values = values + [""] * (width - len(values))
        body.append(values)
    if len(body) > MAX_SURVEY_ROWS:
        raise ValueError(
            f"SURVEY_TOO_LARGE: {len(body)} rows exceed the {MAX_SURVEY_ROWS} limit")
    return headers, body, warnings


_BOOL_TRUE = {"true", "yes", "y", "1"}
_BOOL_FALSE = {"false", "no", "n", "0"}
_INT_RE = re.compile(r"^[+-]?\d+$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _infer_type(values: list[str]) -> str:
    vals = [v.strip() for v in values if v.strip()]
    if not vals:
        return "text"
    low = [v.casefold() for v in vals]
    if all(v in _BOOL_TRUE or v in _BOOL_FALSE for v in low) \
            and any(v in {"true", "false", "yes", "no", "y", "n"} for v in low):
        return "boolean"
    if all(_INT_RE.match(v) for v in vals):
        return "integer"
    try:
        for v in vals:
            float(v.replace(",", ""))
        return "number"
    except ValueError:
        pass
    if all(_DATE_RE.match(v) for v in vals):
        try:
            for v in vals:
                date.fromisoformat(v)
            return "date"
        except ValueError:
            pass
    return "text"


def inspect_tabular(data: bytes, filename: str, *,
                    sheet: str | int | None = None,
                    encoding: str | None = None) -> dict[str, Any]:
    """Inspect a CSV/TSV/XLSX file without modifying the project."""
    suffix = Path(filename).suffix.lower()
    sheets: list[str] = []
    warnings: list[dict[str, Any]] = []
    if suffix == ".xlsx":
        rows, chosen_sheet, sheets, w = _xlsx_sheets(data, sheet)
        warnings.extend(w)
        delimiter, enc = "\t", "utf-8"
    elif suffix in (".csv", ".tsv"):
        rows, delimiter, enc, w = _parse_csv_rows(data, suffix, encoding)
        warnings.extend(w)
        chosen_sheet = None
    else:
        raise ValueError("survey import expects a .csv, .tsv or .xlsx file")
    headers, body, tw = _prepare_table(rows, encoding=enc, delimiter=delimiter)
    warnings.extend(tw)
    columns = []
    for j, header in enumerate(headers):
        vals = [row[j].strip() for row in body if row[j].strip()]
        columns.append({
            "ordinal": j,
            "name": header,
            "inferred_type": _infer_type(vals),
            "distinct_sample": sorted(set(vals))[:10],
            "missing_count": sum(1 for row in body if not row[j].strip()),
        })
    return {
        "sheet": chosen_sheet,
        "sheets": sheets,
        "columns": columns,
        "row_count": len(body),
        "sample_rows": [[v[:200] for v in row[:50]] for row in body[:20]],
        "delimiter": delimiter,
        "encoding": enc,
        "warnings": warnings,
    }


def _clean_name(value: Any, fallback: str) -> str:
    name = _nfc(value).strip()
    name = re.sub(r"[/\\\x00-\x1f\x7f]", "_", name)
    name = re.sub(r"\s+", " ", name).strip()
    return (name or fallback)[:200]


def _normalize_plan(plan: dict[str, Any], headers: list[str],
                    body: list[list[str]],
                    warnings: list[dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(plan, dict):
        raise ValueError("survey plan must be a JSON object")
    name = _clean_name(plan.get("name"), "Survey dataset")
    layout = plan.get("layout", "per_response")
    if layout not in LAYOUTS:
        raise ValueError("layout must be one of: " + ", ".join(LAYOUTS))
    id_column = plan.get("id_column")
    if id_column is not None:
        if isinstance(id_column, bool) or not isinstance(id_column, int) \
                or not (0 <= id_column < len(headers)):
            raise ValueError("id_column must be a valid column ordinal")
    if layout == "per_response" and id_column is None:
        raise ValueError("id_column is required for per_response layout")
    raw_columns = plan.get("columns")
    if not isinstance(raw_columns, list):
        raise ValueError("plan.columns must be an array")
    by_ordinal: dict[int, dict[str, Any]] = {}
    for entry in raw_columns:
        if not isinstance(entry, dict):
            raise ValueError("each plan column must be an object")
        ordinal = entry.get("ordinal")
        if isinstance(ordinal, bool) or not isinstance(ordinal, int) \
                or not (0 <= ordinal < len(headers)):
            raise ValueError(f"invalid column ordinal: {ordinal!r}")
        if ordinal in by_ordinal:
            raise ValueError(f"duplicate plan column ordinal: {ordinal}")
        role = entry.get("role", "classifying")
        if role not in ROLES:
            raise ValueError(f"column {ordinal} role must be one of: "
                             + ", ".join(ROLES))
        data_type = entry.get("data_type", "text")
        if data_type not in DATA_TYPES:
            raise ValueError(f"column {ordinal} data_type must be one of: "
                             + ", ".join(DATA_TYPES))
        if role == "codable" and data_type != "text":
            raise ValueError(f"column {ordinal} codable responses must be text")
        choices = entry.get("choices")
        if choices is not None:
            if not isinstance(choices, list) or any(
                    not isinstance(c, (str, int, float)) for c in choices):
                raise ValueError(f"column {ordinal} choices must be a string array")
            choices = [_nfc(c).strip() for c in choices if _nfc(c).strip()]
            if data_type in ("single_select", "multi_select") and not choices:
                raise ValueError(f"column {ordinal} choices must not be empty")
        by_ordinal[ordinal] = {**entry, "role": role, "data_type": data_type,
                               "choices": choices}
    columns: list[dict[str, Any]] = []
    attr_names: set[str] = set()
    for ordinal, header in enumerate(headers):
        spec = by_ordinal.get(ordinal, {})
        role = spec.get("role", "classifying")
        col_name = _clean_name(spec.get("name") or header, f"Col{ordinal + 1}")
        display_name = _clean_name(spec.get("display_name") or col_name,
                                   f"Col{ordinal + 1}")
        question_text = _nfc(spec.get("question_text") or "").strip()
        vals = [row[ordinal].strip() for row in body if row[ordinal].strip()]
        inferred = _infer_type(vals)
        data_type = spec.get("data_type") or inferred if role != "codable" else "text"
        if data_type not in DATA_TYPES:
            data_type = "text"
        choices = spec.get("choices")
        inferred_choices = False
        if data_type in ("single_select", "multi_select") and not choices:
            inferred_choices = True
            if data_type == "multi_select":
                tokens: set[str] = set()
                for raw_val in vals:
                    for token in raw_val.split(";"):
                        if token.strip():
                            tokens.add(token.strip())
                distinct = sorted(tokens)
            else:
                distinct = sorted(set(vals))
            if len(distinct) > 50:
                raise ValueError(
                    f"column {ordinal} {col_name!r} needs explicit choices "
                    f"({len(distinct)} distinct values found)")
            choices = distinct
            warnings.append({
                "row": None, "column": ordinal, "code": "choices_inferred",
                "message": f"choices inferred for {col_name!r}: "
                           + ", ".join(choices[:10])})
        if role == "classifying":
            base = _clean_name(spec.get("attribute_name")
                               or spec.get("display_name") or col_name,
                               f"Column {ordinal + 1}")
            candidate = base
            counter = 2
            while candidate.casefold() in attr_names:
                candidate = f"{base} ({counter})"
                counter += 1
            if candidate != base:
                warnings.append({
                    "row": None, "column": ordinal, "code": "attribute_renamed",
                    "message": f"attribute {base!r} renamed to {candidate!r}"})
            attr_names.add(candidate.casefold())
            attribute_name = candidate
        else:
            attribute_name = None
        columns.append({
            "ordinal": ordinal, "name": col_name, "display_name": display_name,
            "question_text": question_text, "role": role,
            "data_type": data_type, "choices": choices or [],
            "choices_inferred": inferred_choices,
            "attribute_name": attribute_name,
        })
    if id_column is not None and columns[id_column]["role"] == "ignore":
        raise ValueError("id_column cannot be an ignored column")
    if not any(c["role"] == "codable" for c in columns):
        raise ValueError("at least one codable column is required")
    duplicate_policy = plan.get("duplicate_identifiers", "fail")
    if duplicate_policy not in DUPLICATE_IDENTIFIER_POLICIES:
        raise ValueError("duplicate_identifiers must be one of: "
                         + ", ".join(DUPLICATE_IDENTIFIER_POLICIES))
    case_policy = plan.get("case_policy", "create_only")
    if case_policy not in CASE_POLICIES:
        raise ValueError("case_policy must be one of: " + ", ".join(CASE_POLICIES))
    empty_cell = plan.get("empty_cell", "skip")
    if empty_cell not in EMPTY_CELL_POLICIES:
        raise ValueError("empty_cell must be one of: "
                         + ", ".join(EMPTY_CELL_POLICIES))
    template = plan.get("case_name_template") or "{identifier}"
    if not isinstance(template, str):
        raise ValueError("case_name_template must be a string")
    classification = plan.get("classification")
    if isinstance(classification, str):
        classification = {"name": classification, "kind": "case"}
    if classification is None:
        classification = {"name": "Survey respondents", "kind": "case"}
    if not isinstance(classification, dict):
        raise ValueError("classification must be an object or string")
    cls_name = _clean_name(classification.get("name"), "Survey respondents")
    cls_kind = classification.get("kind", "case")
    if cls_kind not in ("case", "file"):
        raise ValueError("classification.kind must be 'case' or 'file'")

    # Resolve identifiers and duplicate-row policies before any DB writes.
    rows: list[dict[str, Any]] = []
    seen_ident: dict[str, int] = {}
    for idx, raw in enumerate(body):
        identifier = _nfc(raw[id_column]).strip() if id_column is not None else f"row-{idx + 1}"
        if id_column is not None and not identifier:
            warnings.append({
                "row": idx, "column": id_column, "code": "empty_identifier",
                "message": "row skipped because its identifier is empty"})
            continue
        ident_key = _identifier_key(identifier)
        if ident_key in seen_ident:
            existing_i = seen_ident[ident_key]
            if duplicate_policy == "fail":
                raise ValueError(
                    f"duplicate identifiers in file: {identifier!r} "
                    f"(rows {existing_i + 1} and {idx + 1})")
            if duplicate_policy == "suffix":
                n = 2
                candidate = f"{identifier}-{n}"
                while _identifier_key(candidate) in seen_ident:
                    n += 1
                    candidate = f"{identifier}-{n}"
                warnings.append({
                    "row": idx, "column": id_column, "code": "identifier_suffixed",
                    "message": f"duplicate identifier {identifier!r} renamed to {candidate!r}"})
                identifier = candidate
                ident_key = _identifier_key(identifier)
            elif duplicate_policy == "merge_rows":
                warnings.append({
                    "row": idx, "column": id_column, "code": "rows_merged",
                    "message": f"duplicate identifier {identifier!r} merged into earlier row"})
                target = rows[existing_i]
                for c in columns:
                    o = c["ordinal"]
                    value = _nfc(raw[o]).strip()
                    if not value:
                        continue
                    if c["role"] == "codable":
                        prev = target["values"][o]
                        target["values"][o] = (prev + "\n" + value) if prev else value
                    elif not target["values"][o]:
                        target["values"][o] = value
                continue
        seen_ident[ident_key] = len(rows)
        rows.append({"row_index": idx, "identifier": identifier,
                     "values": [_nfc(v).strip() for v in raw]})
    if not rows:
        raise ValueError("no importable rows found (all rows empty or no identifier)")
    return {
        "name": name, "layout": layout, "id_column": id_column,
        "columns": columns, "rows": rows, "case_policy": case_policy,
        "empty_cell": empty_cell,
        "case_name_template": template,
        "include_header_lines": bool(plan.get("include_header_lines", True)),
        "classification_name": cls_name, "classification_kind": cls_kind,
        "duplicate_identifiers": duplicate_policy,
        "strict_types": bool(plan.get("strict_types", False)),
    }


def _coerce(raw: str, data_type: str, choices: list[str],
            warnings: list[dict[str, Any]], row_idx: int, ordinal: int
            ) -> tuple[Any, bool]:
    value = _nfc(raw).strip()
    if not value:
        return None, True
    if data_type == "text":
        return value, True
    if data_type in ("integer", "number"):
        cleaned = value.replace(",", "")
        if data_type == "integer" and _INT_RE.match(cleaned):
            try:
                return int(cleaned), True
            except ValueError:
                pass
        try:
            number = float(cleaned)
        except ValueError:
            warnings.append({"row": row_idx, "column": ordinal,
                             "code": "invalid_number",
                             "message": f"invalid numeric value {raw!r} set to null"})
            return None, False
        if data_type == "integer" and number.is_integer():
            return int(number), True
        return number, True
    if data_type == "date":
        if not _DATE_RE.match(value):
            warnings.append({"row": row_idx, "column": ordinal,
                             "code": "invalid_date",
                             "message": f"invalid ISO date {raw!r} set to null"})
            return None, False
        try:
            date.fromisoformat(value)
        except ValueError:
            warnings.append({"row": row_idx, "column": ordinal,
                             "code": "invalid_date",
                             "message": f"invalid date {raw!r} set to null"})
            return None, False
        return value, True
    if data_type == "boolean":
        low = value.casefold()
        if low in _BOOL_TRUE:
            return True, True
        if low in _BOOL_FALSE:
            return False, True
        warnings.append({"row": row_idx, "column": ordinal,
                         "code": "invalid_boolean",
                         "message": f"invalid boolean value {raw!r} set to null"})
        return None, False
    if data_type in ("single_select", "multi_select"):
        tokens = ([value] if data_type == "single_select"
                  else [t.strip() for t in value.split(";") if t.strip()])
        if not tokens:
            return None, True
        valid = {c.casefold(): c for c in choices}
        out = []
        for token in tokens:
            if valid and token.casefold() not in valid:
                warnings.append({"row": row_idx, "column": ordinal,
                                 "code": "invalid_option",
                                 "message": f"value {token!r} is not an allowed choice"})
                continue
            out.append(valid.get(token.casefold(), token))
        if not out:
            return None, False
        return (out[0] if data_type == "single_select" else out), True
    return value, True


def _find_case_classification(project: Project, name: str,
                              kind: str) -> dict[str, Any] | None:
    row = project.query_one(
        "SELECT * FROM items WHERE type = 'classification' AND subtype = ? "
        "AND name = ? ORDER BY created_at, id LIMIT 1",
        (kind, _nfc(name)))
    return dict(row) if row is not None else None


def _find_attribute(project: Project, classification_id: str,
                    name: str) -> dict[str, Any] | None:
    row = project.query_one(
        "SELECT * FROM attributes WHERE classification_id = ? AND name = ? "
        "ORDER BY ordinal, id LIMIT 1",
        (classification_id, _nfc(name)))
    return dict(row) if row is not None else None


def _identifier_key(value: Any) -> str:
    text = _nfc(value).strip()
    if re.fullmatch(r"[+-]?\d+\.0+", text):
        text = text.split(".", 1)[0]
    return text


def _identifiers_match(a: Any, b: Any) -> bool:
    return _identifier_key(a) == _identifier_key(b)


def _case_belongs_to_identifier(project: Project, case_id: str,
                                identifier: str,
                                id_attr_id: str | None) -> bool | None:
    """Whether *case_id* is known to belong to *identifier*.

    Returns None when there is no evidence either way.
    """
    seen = False
    try:
        for row in project.query(
                "SELECT identifier FROM dataset_rows WHERE case_id = ?",
                (case_id,)):
            if row["identifier"]:
                seen = True
                if _identifiers_match(row["identifier"], identifier):
                    return True
        for row in project.query(
                "SELECT identifier FROM dataset_row_history WHERE case_id = ?",
                (case_id,)):
            if row["identifier"]:
                seen = True
                if _identifiers_match(row["identifier"], identifier):
                    return True
    except Exception:
        pass
    if id_attr_id is not None:
        for row in project.query(
                "SELECT value_text, value_number FROM attribute_values "
                "WHERE attribute_id = ? AND item_id = ?",
                (id_attr_id, case_id)):
            vals = [row["value_text"]]
            if row["value_number"] is not None:
                vals.append(row["value_number"])
            for val in vals:
                if val is None or (isinstance(val, str) and not val.strip()):
                    continue
                seen = True
                if _identifiers_match(val, identifier):
                    return True
    return False if seen else None


def _find_case_by_name(project: Project, name: str) -> dict[str, Any] | None:
    row = project.query_one(
        "SELECT * FROM items WHERE type = 'case' AND name = ? "
        "ORDER BY created_at, id LIMIT 1", (_nfc(name),))
    return dict(row) if row is not None else None


def _unique_case_name(project: Project, base: str) -> str:
    name = base[:200]
    existing = {r["name"] for r in project.query(
        "SELECT name FROM items WHERE type = 'case'")}
    if name not in existing:
        return name
    stem = name[:196]
    counter = 2
    while f"{stem} ({counter})" in existing:
        counter += 1
    return f"{stem} ({counter})"


def _insert_options(project: Project, attribute_id: str,
                    choices: list[str], created_by: str | None,
                    *, inferred: bool = False) -> int:
    if not choices:
        return 0
    existing = {r["label"].casefold() for r in project.query(
        "SELECT label FROM attribute_options WHERE attribute_id = ?",
        (attribute_id,))}
    now = utcnow()
    rows = []
    ordinal = len(existing)
    for idx, label in enumerate(choices):
        if label.casefold() in existing:
            continue
        rows.append({
            "id": new_id(), "attribute_id": attribute_id,
            "label": label, "value_key": label, "ordinal": ordinal + idx,
            "color_argb": None, "option_kind": "value", "active": 1,
            "created_at": now, "modified_at": now})
    explicit_removed: list[dict[str, Any]] = []
    if not inferred:
        choice_keys = {c.casefold() for c in choices}
        for row in project.query(
                "SELECT attribute_id, label, created_at "
                "FROM dataset_inferred_options WHERE attribute_id = ?",
                (attribute_id,)):
            if (row["label"] or "").casefold() in choice_keys:
                explicit_removed.append(dict(row))
        for rec in explicit_removed:
            project.execute(
                "DELETE FROM dataset_inferred_options WHERE attribute_id = ? "
                "AND label = ?", (rec["attribute_id"], rec["label"]))
    if not rows and not explicit_removed:
        return 0
    for row in rows:
        project.execute(
            "INSERT INTO attribute_options(id, attribute_id, label, value_key, "
            "ordinal, color_argb, option_kind, active, created_at, modified_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (row["id"], row["attribute_id"], row["label"], row["value_key"],
             row["ordinal"], row["color_argb"], row["option_kind"],
             row["active"], row["created_at"], row["modified_at"]))
    inf_rows: list[dict[str, Any]] = []
    if inferred:
        for row in rows:
            project.execute(
                "INSERT OR IGNORE INTO dataset_inferred_options("
                "attribute_id, label, created_at) VALUES (?,?,?)",
                (attribute_id, row["label"], now))
            inf_rows.append({"attribute_id": attribute_id,
                             "label": row["label"], "created_at": now})
    forward_ops: list[dict[str, Any]] = []
    inverse_ops: list[dict[str, Any]] = []
    if rows:
        forward_ops.append({"op": "insert_rows",
                            "table": "attribute_options", "rows": rows})
        inverse_ops.append({"op": "delete_rows",
                            "table": "attribute_options",
                            "where": {"id": [r["id"] for r in rows]}})
    if inf_rows:
        forward_ops.append({"op": "insert_rows",
                            "table": "dataset_inferred_options",
                            "rows": inf_rows})
        inverse_ops.append({
            "op": "delete_rows", "table": "dataset_inferred_options",
            "where": {"attribute_id": attribute_id,
                      "label": [r["label"] for r in inf_rows]}})
    if explicit_removed:
        forward_ops.append({
            "op": "delete_rows", "table": "dataset_inferred_options",
            "where": {"attribute_id": attribute_id,
                      "label": [r["label"] for r in explicit_removed]}})
        inverse_ops.append({
            "op": "insert_rows", "table": "dataset_inferred_options",
            "rows": explicit_removed})
    audit_svc.record_command(
        project, "attribute.options", event_type="attribute_options.created",
        item_id=attribute_id,
        detail={"attribute_id": attribute_id, "count": len(rows),
                "inferred": bool(inferred), "choices": list(choices),
                "labels": [r["label"] for r in rows],
                "user_id": created_by},
        forward={"ops": forward_ops}, inverse={"ops": inverse_ops})
    return len(rows)


def _replace_multi_values(project: Project, attribute_id: str,
                          item_id: str, tokens: list[str]) -> list[str]:
    """Replace all selections for a multi-select attribute with undo."""
    before = [dict(r) for r in project.query(
        "SELECT * FROM attribute_values WHERE attribute_id = ? AND item_id = ? "
        "ORDER BY ordinal, id", (attribute_id, item_id))]
    options = {r["label"].casefold(): dict(r) for r in project.query(
        "SELECT id, label FROM attribute_options WHERE attribute_id = ? "
        "ORDER BY ordinal, id", (attribute_id,))}
    now = utcnow()
    after: list[dict[str, Any]] = []
    for idx, token in enumerate(tokens):
        match = options.get(token.casefold())
        label = match["label"] if match else token
        after.append({
            "id": new_id(), "attribute_id": attribute_id, "item_id": item_id,
            "value_text": label, "value_number": None, "value_date": None,
            "value_bool": None, "value_item_id": None,
            "option_id": match["id"] if match else None,
            "ordinal": idx, "created_at": now, "modified_at": now,
        })
    where = {"attribute_id": attribute_id, "item_id": item_id}
    project.execute(
        "DELETE FROM attribute_values WHERE attribute_id = ? AND item_id = ?",
        (attribute_id, item_id))
    for row in after:
        project.execute(
            "INSERT INTO attribute_values(id, attribute_id, item_id, value_text, "
            "value_number, value_date, value_bool, value_item_id, option_id, "
            "ordinal, created_at, modified_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (row["id"], row["attribute_id"], row["item_id"], row["value_text"],
             row["value_number"], row["value_date"], row["value_bool"],
             row["value_item_id"], row["option_id"], row["ordinal"],
             row["created_at"], row["modified_at"]))
    audit_svc.record_command(
        project, "attribute_value.set", event_type="attribute_value.set",
        item_id=item_id,
        detail={"attribute_id": attribute_id, "multi_select": True,
                "count": len(after), "replaced": len(before)},
        forward={"op": "replace_rows", "table": "attribute_values",
                 "where": where, "rows": after},
        inverse={"op": "replace_rows", "table": "attribute_values",
                 "where": where, "rows": before})
    return [row["id"] for row in after]


def _flatten_table(headers: list[str], body: list[list[str]]) -> str:
    chunks = []
    for i, row in enumerate(body, 1):
        pairs = [f"{headers[j]}: {row[j]}" if j < len(row) else
                 f"{headers[j]}: " for j in range(len(headers))]
        chunks.append(f"[Row {i}] " + "; ".join(pairs))
    return "\n".join(chunks)


def import_survey(project: Project, data: bytes, filename: str,
                  plan: dict[str, Any], *,
                  parent_id: str | None = None,
                  batch_id: str | None = None,
                  created_by: str | None = None,
                  expected_privacy_revision: int | None = None,
                  dry_run: bool = False) -> dict[str, Any]:
    """Validate *plan* and import a survey dataset as one undoable command."""
    suffix = Path(filename).suffix.lower()
    sheets: list[str] = []
    warnings: list[dict[str, Any]] = []
    if suffix == ".xlsx":
        rows_raw, chosen_sheet, sheets, w = _xlsx_sheets(
            data, plan.get("sheet") if isinstance(plan, dict) else None)
        warnings.extend(w)
        delimiter, encoding = "\t", "utf-8"
    elif suffix in (".csv", ".tsv"):
        rows_raw, delimiter, encoding, w = _parse_csv_rows(
            data, suffix, plan.get("encoding") if isinstance(plan, dict) else None)
        warnings.extend(w)
        chosen_sheet = None
    else:
        raise ValueError("survey import expects a .csv, .tsv or .xlsx file")
    headers, body, tw = _prepare_table(rows_raw, encoding=encoding,
                                       delimiter=delimiter)
    warnings.extend(tw)
    normalized = _normalize_plan(plan, headers, body, warnings)
    columns = normalized["columns"]
    rows = normalized["rows"]
    layout = normalized["layout"]
    codable_cols = [c for c in columns if c["role"] == "codable"]
    classifying_cols = [c for c in columns if c["role"] == "classifying"]
    file_sha = hashlib.sha256(data).hexdigest()
    if dry_run:
        return {
            "dry_run": True, "dataset": {"name": normalized["name"],
                                         "layout": layout,
                                         "row_count": len(rows),
                                         "column_count": len(columns)},
            "counts": {
                "rows": len(rows), "columns": len(columns),
                "codable_columns": len(codable_cols),
                "classifying_columns": len(classifying_cols),
                "cases_estimated": len(rows) if normalized["id_column"] is not None else 0,
                "sources_estimated": (len(rows) if layout == "per_response"
                                      else len(codable_cols)
                                      if layout == "per_question" else 1),
            },
            "plan": normalized, "warnings": warnings,
            "inspection": {"sheet": chosen_sheet, "sheets": sheets,
                           "headers": headers, "delimiter": delimiter,
                           "encoding": encoding},
        }
    with project.transaction():
        privacy_guard_svc.check_privacy(
            project, expected_privacy_revision, None, subject="survey import")
        from . import audit as audit_mod
        with audit_mod.command_group(
                project, "survey.import", target_id=None) as _group:
            now = utcnow()
            anchor_name = _unique_source_name_for_anchor(
                project, parent_id, normalized["name"])
            summary_text = (
                f"Survey dataset: {normalized['name']}\n"
                f"File: {_nfc(Path(filename).name)}\n"
                f"Layout: {layout}\nRows: {len(rows)}\n"
                f"Columns: " + ", ".join(c["name"] for c in columns))
            meta = {
                "dataset": True, "layout": layout,
                "row_count": len(rows), "column_count": len(columns),
                "columns": headers, "original_filename": Path(filename).name,
                "sha256_of_file": file_sha, "encoding": encoding,
                "delimiter": delimiter, "sheet": chosen_sheet,
            }
            if layout == "single":
                included = [c for c in columns if c["role"] != "ignore"]
                ignored = [c["name"] for c in columns if c["role"] == "ignore"]
                flat_body = [[r["values"][c["ordinal"]] for c in included]
                             for r in rows]
                flat_text = _flatten_table(
                    [c["name"] for c in included], flat_body)
                if ignored:
                    meta["ignored_columns"] = ignored
                    meta["retained_source_bytes"] = False
                    warnings.append({
                        "row": None, "column": None,
                        "code": "ignored_columns_excluded",
                        "message": "ignored columns are excluded from the "
                                   "single-layout document and raw file bytes "
                                   "are not retained"})
                anchor = sources_svc.add_text(
                    project, anchor_name, flat_text, parent_id=parent_id,
                    subtype=SourceFormat.DATASET, metadata=meta,
                    content=(None if ignored else data),
                    created_by=created_by, origin="local", sha256=file_sha,
                    import_batch_id=batch_id,
                    props={"dataset": True, "layout": layout})
            else:
                anchor = sources_svc.add_text(
                    project, anchor_name, summary_text, parent_id=parent_id,
                    subtype=SourceFormat.DATASET, metadata=meta,
                    content=None, created_by=created_by,
                    origin="survey_response", sha256=file_sha,
                    import_batch_id=batch_id,
                    props={"dataset": True, "layout": layout})
            anchor_id = anchor["item_id"]
            project.execute(
                "INSERT OR REPLACE INTO dataset_value_tracking(dataset_id, "
                "tracked_at) VALUES (?,?)", (anchor_id, now))

            # Classification and attributes.
            classification_id = None
            attribute_ids: dict[int, str | None] = {}
            attribute_types: dict[int, str] = {}
            counts = {
                "cases_created": 0, "cases_linked": 0,
                "attributes_created": 0, "attributes_reused": 0,
                "values_set": 0, "sources_created": 0, "regions_created": 0,
                "rows": len(rows), "options_created": 0,
            }
            cls_name = normalized["classification_name"]
            cls_kind = normalized["classification_kind"]
            if classifying_cols:
                cls = _find_case_classification(project, cls_name, cls_kind)
                if cls is None:
                    cls = cases_svc.create_classification(
                        project, cls_name, kind=cls_kind, created_by=created_by)
                classification_id = cls["id"]
                for col in classifying_cols:
                    ordinal = col["ordinal"]
                    # Preserve integer columns as exact integers (large IDs
                    # must not round through floating-point number storage).
                    want_type = col["data_type"]
                    existing_attr = _find_attribute(
                        project, classification_id, col["attribute_name"])
                    if existing_attr is not None:
                        if existing_attr["data_type"] != want_type:
                            warnings.append({
                                "row": None, "column": ordinal,
                                "code": "attribute_type_mismatch",
                                "message": (
                                    f"existing attribute {col['attribute_name']!r} "
                                    f"has type {existing_attr['data_type']}; "
                                    f"values for {col['data_type']} skipped")})
                            attribute_ids[ordinal] = None
                            continue
                        attribute_ids[ordinal] = existing_attr["id"]
                        attribute_types[ordinal] = existing_attr["data_type"]
                        counts["attributes_reused"] += 1
                        if col["data_type"] in ("single_select", "multi_select"):
                            counts["options_created"] += _insert_options(
                                project, existing_attr["id"], col["choices"],
                                created_by,
                                inferred=bool(col.get("choices_inferred")))
                        continue
                    try:
                        attr = cases_svc.create_attribute(
                            project, classification_id, col["attribute_name"],
                            data_type=want_type,
                            description=col["question_text"])
                    except ValueError as exc:
                        warnings.append({
                            "row": None, "column": ordinal,
                            "code": "attribute_create_failed",
                            "message": str(exc)})
                        attribute_ids[ordinal] = None
                        continue
                    attribute_ids[ordinal] = attr["id"]
                    attribute_types[ordinal] = want_type
                    counts["attributes_created"] += 1
                    if col["data_type"] in ("single_select", "multi_select"):
                        counts["options_created"] += _insert_options(
                            project, attr["id"], col["choices"], created_by,
                            inferred=bool(col.get("choices_inferred")))

            # Cases and classifying values.
            row_case_ids: dict[int, str] = {}
            row_sources: dict[int, str] = {}
            case_policy = normalized["case_policy"]
            template = normalized["case_name_template"]
            used_case_ids: dict[str, str] = {}
            id_attr_id = (attribute_ids.get(normalized["id_column"])
                          if normalized["id_column"] is not None else None)
            for rinfo in rows:
                row_idx = rinfo["row_index"]
                identifier = rinfo["identifier"]
                if normalized["id_column"] is None:
                    continue
                template_ident = _identifier_key(identifier)
                case_name = template.replace("{identifier}", template_ident)
                case_name = (case_name.replace("{name}", normalized["name"])
                             .strip() or identifier)
                if len(case_name) > 200:
                    warnings.append({
                        "row": row_idx, "column": None, "code": "case_name_truncated",
                        "message": "case name truncated to 200 characters"})
                    case_name = case_name[:200]
                existing_case = _find_case_by_name(project, case_name)
                if existing_case is not None:
                    existing_id = existing_case["id"]
                    prior = used_case_ids.get(existing_id)
                    belongs = _case_belongs_to_identifier(
                        project, existing_id, identifier, id_attr_id)
                    collide = (prior is not None
                               and not _identifiers_match(prior, identifier)) \
                        or belongs is False
                    if collide and case_policy != "create_only":
                        suffix = f" - {template_ident}"
                        base = case_name[:max(1, 200 - len(suffix))]
                        desired = base + suffix
                        target = _find_case_by_name(project, desired)
                        linked_target = False
                        new_name = desired
                        if target is not None:
                            target_prior = used_case_ids.get(target["id"])
                            target_belongs = _case_belongs_to_identifier(
                                project, target["id"], identifier, id_attr_id)
                            if ((target_prior is None
                                 or _identifiers_match(target_prior, identifier))
                                    and target_belongs is not False):
                                existing_case = target
                                case_name = desired
                                linked_target = True
                            else:
                                new_name = _unique_case_name(project, desired)
                                existing_case = _find_case_by_name(
                                    project, new_name)
                        else:
                            existing_case = None
                        if not linked_target:
                            case_name = new_name
                            warnings.append({
                                "row": row_idx, "column": None,
                                "code": "case_name_collision_renamed",
                                "message": f"case name collision for "
                                           f"{identifier!r}; using {case_name!r}"})
                if existing_case is not None:
                    if case_policy == "create_only":
                        raise ValueError(
                            f"case already exists: {case_name!r} "
                            "(use case_policy create_or_link or skip_existing)")
                    case_id = existing_case["id"]
                    counts["cases_linked"] += 1
                else:
                    case_name = _unique_case_name(project, case_name)
                    case = cases_svc.create_case(
                        project, case_name, created_by=created_by)
                    case_id = case["id"]
                    counts["cases_created"] += 1
                used_case_ids.setdefault(case_id, identifier)
                row_case_ids[row_idx] = case_id
                if classification_id is not None:
                    cases_svc.assign(project, classification_id, case_id)
                for col in classifying_cols:
                    ordinal = col["ordinal"]
                    attr_id = attribute_ids.get(ordinal)
                    if attr_id is None:
                        continue
                    raw_value = rinfo["values"][ordinal]
                    if not raw_value.strip():
                        continue
                    if case_policy == "skip_existing" and existing_case is not None:
                        has = project.query_one(
                            "SELECT 1 FROM attribute_values WHERE attribute_id = ? "
                            "AND item_id = ? LIMIT 1", (attr_id, case_id))
                        if has is not None:
                            continue
                    coerce_type = attribute_types.get(ordinal, col["data_type"])
                    coerced, ok = _coerce(raw_value, col["data_type"],
                                          col["choices"], warnings,
                                          row_idx, ordinal)
                    if not ok or coerced is None:
                        continue
                    try:
                        written_ids: list[str]
                        if col["data_type"] == "multi_select":
                            written_ids = _replace_multi_values(
                                project, attr_id, case_id, list(coerced))
                            counts["values_set"] += len(written_ids)
                        else:
                            value = coerced
                            if coerce_type == DataType.NUMBER \
                                    and not (col["data_type"] == "integer"
                                             and isinstance(coerced, int)):
                                value = float(coerced)
                            saved = cases_svc.set_value(
                                project, attr_id, case_id, value,
                                carry_provenance=False)
                            written_ids = [saved["id"]]
                            counts["values_set"] += 1
                        for value_id in written_ids:
                            project.execute(
                                "INSERT OR IGNORE INTO dataset_row_attributes("
                                "dataset_id, row_index, attribute_id, value_id) "
                                "VALUES (?,?,?,?)",
                                (anchor_id, row_idx, attr_id, value_id))
                    except ValueError as exc:
                        warnings.append({
                            "row": row_idx, "column": ordinal,
                            "code": "value_invalid",
                            "message": str(exc)})

            # Generated response/question sources and cell regions.
            dataset_columns_rows: list[dict[str, Any]] = []
            dataset_row_rows: list[dict[str, Any]] = []
            column_source_ids: dict[int, str] = {}
            used_source_names: set[str] = set()
            if layout == "per_question":
                for col in codable_cols:
                    ordinal = col["ordinal"]
                    heading = col["question_text"] or col["display_name"]
                    lines: list[str] = []
                    pending_regions: list[tuple[str, int, int, dict[str, Any], str]] = []
                    cursor = 0
                    for rinfo in rows:
                        answer = rinfo["values"][ordinal]
                        if not answer:
                            if normalized["empty_cell"] == "skip":
                                continue
                            answer = ""
                        line = f"[{rinfo['identifier']}] {answer}"
                        if lines:
                            lines.append("")
                            cursor += 2
                        start_answer = cursor + len(f"[{rinfo['identifier']}] ")
                        lines.append(line)
                        cursor += len(line)
                        if answer:
                            pending_regions.append((
                                rinfo["identifier"], start_answer, len(answer),
                                {"dataset_id": anchor_id,
                                 "column_ordinal": ordinal,
                                 "column_name": col["name"],
                                 "row_index": rinfo["row_index"],
                                 "identifier": rinfo["identifier"]},
                                answer))
                    text = "\n".join(lines)
                    src_name = _unique_tracked_name(
                        project, parent_id,
                        f"{heading} - {normalized['name']}", used_source_names)
                    src = sources_svc.add_text(
                        project, src_name, text, parent_id=parent_id,
                        subtype=SourceFormat.TEXT, created_by=created_by,
                        origin="survey_question", import_batch_id=batch_id,
                        metadata={"dataset_id": anchor_id,
                                  "column_ordinal": ordinal,
                                  "column_name": col["name"]},
                        props={"dataset_id": anchor_id,
                               "column_ordinal": ordinal,
                               "kind": "survey_question"})
                    column_source_ids[ordinal] = src["item_id"]
                    counts["sources_created"] += 1
                    for _ident, start, length, props, answer in pending_regions:
                        sources_svc.add_region(
                            project, src["item_id"], answer, kind="cell",
                            start_x=start, length_x=length,
                            properties=props, created_by=created_by)
                        counts["regions_created"] += 1
            elif layout == "per_response":
                for rinfo in rows:
                    row_idx = rinfo["row_index"]
                    identifier = rinfo["identifier"]
                    blocks: list[str] = []
                    pending: list[tuple[int, int, dict[str, Any], str]] = []
                    cursor = 0
                    for col in codable_cols:
                        ordinal = col["ordinal"]
                        heading = col["question_text"] or col["display_name"]
                        answer = rinfo["values"][ordinal]
                        if not answer and normalized["empty_cell"] == "skip":
                            continue
                        block = f"{heading}: {answer}" if answer else f"{heading}:"
                        if blocks:
                            cursor += 2
                        start_answer = cursor + len(heading) + 2
                        blocks.append(block)
                        cursor += len(block)
                        if answer:
                            pending.append((start_answer, len(answer), {
                                "dataset_id": anchor_id,
                                "column_ordinal": ordinal,
                                "column_name": col["name"],
                                "row_index": row_idx,
                                "identifier": identifier}, answer))
                    text = "\n\n".join(blocks)
                    base_name = (template.replace(
                                     "{identifier}", _identifier_key(identifier))
                                 .replace("{name}", normalized["name"]).strip()
                                 or identifier)
                    src_name = _unique_tracked_name(
                        project, parent_id, base_name[:200], used_source_names)
                    src = sources_svc.add_text(
                        project, src_name, text, parent_id=parent_id,
                        subtype=SourceFormat.TEXT, created_by=created_by,
                        origin="survey_response", import_batch_id=batch_id,
                        metadata={"dataset_id": anchor_id,
                                  "row_index": row_idx,
                                  "identifier": identifier},
                        props={"dataset_id": anchor_id, "row_index": row_idx,
                               "kind": "survey_response"})
                    row_sources[row_idx] = src["item_id"]
                    counts["sources_created"] += 1
                    for start, length, props, answer in pending:
                        sources_svc.add_region(
                            project, src["item_id"], answer, kind="cell",
                            start_x=start, length_x=length,
                            properties=props, created_by=created_by)
                        counts["regions_created"] += 1
            # Dataset mapping tables.
            for col in columns:
                ordinal = col["ordinal"]
                dataset_columns_rows.append({
                    "id": new_id(), "dataset_id": anchor_id,
                    "ordinal": ordinal, "name": col["name"],
                    "display_name": col["display_name"],
                    "data_type": col["data_type"], "role": col["role"],
                    "question_text": col["question_text"],
                    "attribute_id": attribute_ids.get(ordinal),
                    "source_id": column_source_ids.get(ordinal),
                })
            for rinfo in rows:
                row_idx = rinfo["row_index"]
                dataset_row_rows.append({
                    "dataset_id": anchor_id, "row_index": row_idx,
                    "identifier": rinfo["identifier"],
                    "case_id": row_case_ids.get(row_idx),
                    "source_id": row_sources.get(row_idx),
                })
            dataset_row = {
                "source_id": anchor_id, "name": normalized["name"],
                "layout": layout, "row_count": len(rows),
                "column_count": len(columns),
                "id_column": normalized["id_column"],
                "delimiter": delimiter, "encoding": encoding,
                "created_at": now, "modified_at": now,
            }
            project.execute(
                "INSERT INTO datasets(source_id, name, layout, row_count, "
                "column_count, id_column, delimiter, encoding, created_at, "
                "modified_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (dataset_row["source_id"], dataset_row["name"],
                 dataset_row["layout"], dataset_row["row_count"],
                 dataset_row["column_count"], dataset_row["id_column"],
                 dataset_row["delimiter"], dataset_row["encoding"],
                 dataset_row["created_at"], dataset_row["modified_at"]))
            for row in dataset_columns_rows:
                project.execute(
                    "INSERT INTO dataset_columns(id, dataset_id, ordinal, name, "
                    "display_name, data_type, role, question_text, attribute_id, "
                    "source_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (row["id"], row["dataset_id"], row["ordinal"], row["name"],
                     row["display_name"], row["data_type"], row["role"],
                     row["question_text"], row["attribute_id"], row["source_id"]))
            for row in dataset_row_rows:
                project.execute(
                    "INSERT INTO dataset_rows(dataset_id, row_index, identifier, "
                    "case_id, source_id) VALUES (?,?,?,?,?)",
                    (row["dataset_id"], row["row_index"], row["identifier"],
                     row["case_id"], row["source_id"]))
            project.touch()
            audit_svc.record_command(
                project, "dataset.create", event_type="dataset.imported",
                item_id=anchor_id,
                detail={"name": normalized["name"], "layout": layout,
                        "rows": len(rows), "columns": len(columns),
                        "warnings": len(warnings), "user_id": created_by},
                forward={"ops": [
                    {"op": "insert_rows", "table": "datasets",
                     "rows": [dataset_row]},
                    {"op": "insert_rows", "table": "dataset_columns",
                     "rows": dataset_columns_rows},
                    {"op": "insert_rows", "table": "dataset_rows",
                     "rows": dataset_row_rows},
                ]},
                inverse={"ops": [
                    {"op": "delete_rows", "table": "datasets",
                     "where": {"source_id": anchor_id}},
                ]})
            if normalized["strict_types"]:
                failed = [w for w in warnings if w.get("code") in (
                    "invalid_number", "invalid_date", "invalid_boolean",
                    "invalid_option")]
                if rows and failed and len(failed) > len(rows) * 0.1:
                    raise ValueError(
                        f"strict_types: {len(failed)} row/column value errors "
                        f"exceed 10% of {len(rows)} rows; import aborted")
            return {
                "dataset": dataset_row,
                "columns": columns,
                "rows": dataset_row_rows,
                "counts": counts,
                "warnings": warnings,
                "source_ids": [anchor_id, *row_sources.values()],
            }


def _unique_tracked_name(project: Project, parent_id: str | None,
                         base: str, used: set[str]) -> str:
    existing = {r["name"] for r in project.query(
        "SELECT name FROM items WHERE type = 'source' AND parent_id IS ?",
        (parent_id,))} | used
    name = _nfc(base)[:200] or "Survey source"
    candidate = name
    counter = 2
    while candidate in existing:
        suffix = f" ({counter})"
        candidate = name[:200 - len(suffix)] + suffix
        counter += 1
    used.add(candidate)
    return candidate


def _unique_source_name_for_anchor(project: Project, parent_id: str | None,
                                   name: str) -> str:
    return _unique_tracked_name(project, parent_id, name, set())


def get_dataset(project: Project, source_id: str, *, limit: int = 100,
                offset: int = 0) -> dict[str, Any]:
    row = project.query_one(
        "SELECT * FROM datasets WHERE source_id = ?", (source_id,))
    if row is None:
        raise KeyError(f"dataset not found: {source_id}")
    columns = [dict(r) for r in project.query(
        "SELECT * FROM dataset_columns WHERE dataset_id = ? ORDER BY ordinal",
        (source_id,))]
    limit = max(0, min(int(limit), 1000))
    offset = max(0, int(offset))
    rows = [dict(r) for r in project.query(
        "SELECT * FROM dataset_rows WHERE dataset_id = ? "
        "ORDER BY row_index LIMIT ? OFFSET ?", (source_id, limit, offset))]
    total = int(project.scalar(
        "SELECT COUNT(*) FROM dataset_rows WHERE dataset_id = ?",
        (source_id,)) or 0)
    out = dict(row)
    out["columns"] = columns
    out["rows"] = rows
    out["total_rows"] = total
    out["limit"] = limit
    out["offset"] = offset
    out["has_more"] = offset + len(rows) < total
    return out


# -- dataset grid projection (trusted local workbench, privacy-aware) -------

def _grid_truncate(masker: Any, value: str, max_cp: int = 256) -> tuple[str, bool]:
    masked = masker(value) if value else value
    if len(masked) <= max_cp:
        return masked, False
    return masked[:max_cp], True


def _consent_mode_from_rows(rows: list[Any], now: str) -> str:
    """Classify batched consent rows for one response/case pair."""
    from . import privacy as privacy_svc
    if not rows:
        return "not_recorded"
    active_rows = [r for r in rows if privacy_svc._consent_active(r, now)]
    if active_rows:
        for r in active_rows:
            try:
                purposes = privacy_svc._parse_purposes(r["purposes"])
            except Exception:
                purposes = []
            if "analysis" in purposes:
                return "consented"
        return "restricted"
    if any(r["status"] == "pending" for r in rows):
        return "pending"
    if any(r["status"] == "granted"
           and privacy_svc._is_expired(r["expires_at"], now) for r in rows):
        return "expired"
    return "declined"


def _grid_scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def dataset_grid(project: Project, source_id: str, *, limit: int = 50,
                 offset: int = 0, column_offset: int = 0,
                 column_limit: int | None = None,
                 now: str | None = None) -> dict[str, Any]:
    """Privacy-aware page projection for the trusted local dataset workspace.

    Never returns ``values_json`` arrays, native row identifiers or raw source
    metadata.  Cell previews are masked before truncation; the identifier
    column is always suppressed and rows use neutral labels.
    """
    from . import privacy as privacy_svc
    row = project.query_one(
        "SELECT * FROM datasets WHERE source_id = ?", (source_id,))
    if row is None:
        raise KeyError(f"dataset not found: {source_id}")
    dataset = dict(row)
    limit = int(limit)
    offset = int(offset)
    if limit < 1 or limit > 200:
        raise ValueError("limit must be between 1 and 200")
    if offset < 0 or offset > 2_147_483_647:
        raise ValueError("offset out of supported range")
    column_offset = int(column_offset)
    if column_offset < 0 or column_offset > 2_147_483_647:
        raise ValueError("column_offset out of supported range")
    if column_limit is not None:
        column_limit = int(column_limit)
        if column_limit < 1 or column_limit > 200:
            raise ValueError("column_limit must be between 1 and 200")
    base = {
        "source_id": source_id, "layout": dataset["layout"],
        "supported": False, "columns": [], "rows": [],
        "total_rows": 0, "limit": limit, "offset": offset, "has_more": False,
        "total_columns": 0, "column_offset": column_offset,
        "column_limit": column_limit, "has_more_columns": False,
    }
    if dataset["layout"] != "per_response":
        return base
    now_ts = now or utcnow()
    masker = privacy_svc.build_masker(project, now=now_ts)
    columns = [dict(c) for c in project.query(
        "SELECT * FROM dataset_columns WHERE dataset_id = ? ORDER BY ordinal",
        (source_id,))]
    if not columns:
        base["supported"] = True
        return base
    max_ordinal = max(int(c["ordinal"]) for c in columns)
    total_columns = len(columns)
    if column_limit is not None:
        shown_columns = columns[column_offset:column_offset + column_limit]
    else:
        shown_columns = columns[column_offset:]
    has_more_columns = column_offset + len(shown_columns) < total_columns
    id_col = dataset.get("id_column")
    whole_counts = {
        int(r["start_z"]): int(r["n"]) for r in project.query(
            """SELECT start_z, COUNT(*) AS n FROM coding_references
               WHERE source_id = ? AND COALESCE(ref_type, 'coding') = 'rows'
                 AND start_y IS NULL AND start_z IS NOT NULL
               GROUP BY start_z""", (source_id,))}
    total_rows = int(project.scalar(
        "SELECT COUNT(*) FROM dataset_rows WHERE dataset_id = ?",
        (source_id,)) or 0)
    page_rows = [dict(r) for r in project.query(
        "SELECT * FROM dataset_rows WHERE dataset_id = ? "
        "ORDER BY row_index LIMIT ? OFFSET ?",
        (source_id, limit, offset))]
    indices = [int(r["row_index"]) for r in page_rows]
    case_ids_page = sorted({r["case_id"] for r in page_rows if r.get("case_id")})
    # Batch-load payload snapshots with strict scalar element validation.
    payloads: dict[int, list[Any] | None] = {}
    if indices:
        ph = ",".join("?" for _ in indices)
        for r in project.query(
                f"SELECT row_index, values_json FROM dataset_row_payloads "
                f"WHERE dataset_id = ? AND row_index IN ({ph})",
                [source_id, *indices]):
            try:
                parsed = json.loads(r["values_json"] or "null")
            except (TypeError, ValueError):
                parsed = None
            payloads[int(r["row_index"])] = (
                parsed if isinstance(parsed, list)
                and len(parsed) > max_ordinal
                and all(_grid_scalar(v) for v in parsed) else None)
    # Batch-load live sources and validate row ownership from source metadata.
    source_rows: dict[str, dict[str, Any]] = {}
    page_source_ids = sorted({r["source_id"] for r in page_rows if r.get("source_id")})
    if page_source_ids:
        phs = ",".join("?" for _ in page_source_ids)
        for s in project.query(
                f"SELECT s.item_id, s.plain_text, s.metadata, s.format, "
                f"i.name, i.type FROM sources s JOIN items i ON i.id = s.item_id "
                f"WHERE s.item_id IN ({phs})", page_source_ids):
            source_rows[s["item_id"]] = dict(s)
    case_rows: dict[str, dict[str, Any]] = {}
    if case_ids_page:
        phc = ",".join("?" for _ in case_ids_page)
        for c in project.query(
                f"SELECT id, type, name FROM items WHERE id IN ({phc})",
                case_ids_page):
            case_rows[c["id"]] = dict(c)
    ownership_ok: dict[int, bool] = {}
    for pr in page_rows:
        ri = int(pr["row_index"])
        src_id = pr.get("source_id")
        ok = bool(src_id) and src_id in source_rows \
            and source_rows[src_id].get("type") == "source"
        if ok:
            try:
                meta = json.loads(source_rows[src_id]["metadata"] or "{}")
            except (TypeError, ValueError):
                meta = None
            try:
                meta_row = int(meta.get("row_index")) if isinstance(meta, dict) \
                    and meta.get("row_index") is not None else None
            except (TypeError, ValueError):
                meta_row = None
            ok = (isinstance(meta, dict) and meta.get("dataset_id") == source_id
                  and meta_row == ri)
        if ok and pr.get("case_id"):
            crow = case_rows.get(pr["case_id"])
            ok = bool(crow and crow.get("type") == "case")
        ownership_ok[ri] = ok
    valid_source_ids = sorted({pr["source_id"] for pr in page_rows
                               if ownership_ok[int(pr["row_index"])]
                               and pr.get("source_id")})
    valid_case_ids = sorted({pr["case_id"] for pr in page_rows
                             if ownership_ok[int(pr["row_index"])]
                             and pr.get("case_id")})
    # Batch-load consent links for valid page identities (no per-row queries).
    consents_by_source: dict[str, list[dict[str, Any]]] = {}
    consents_by_case: dict[str, list[dict[str, Any]]] = {}
    if valid_source_ids:
        phs = ",".join("?" for _ in valid_source_ids)
        for r in project.query(
                f"""SELECT sc.source_id AS link_id, c.* FROM source_consents sc
                    JOIN consent_records c ON c.id = sc.consent_id
                    WHERE sc.source_id IN ({phs})""", valid_source_ids):
            consents_by_source.setdefault(r["link_id"], []).append(dict(r))
    if valid_case_ids:
        phc = ",".join("?" for _ in valid_case_ids)
        for r in project.query(
                f"""SELECT cc.case_id AS link_id, c.* FROM consent_cases cc
                    JOIN consent_records c ON c.id = cc.consent_id
                    WHERE cc.case_id IN ({phc})""", valid_case_ids):
            consents_by_case.setdefault(r["link_id"], []).append(dict(r))
    # Batch-load live cell regions for the page sources; detect duplicates and
    # validate each region against the current source text span.
    cells_by_key: dict[tuple[str, int, int], dict[str, Any]] = {}
    ambiguous_keys: set[tuple[str, int, int]] = set()
    invalid_keys: set[tuple[str, int, int]] = set()
    if valid_source_ids:
        phs = ",".join("?" for _ in valid_source_ids)
        for reg in project.query(
                f"SELECT source_id, id, start_x, length_x, start_y, start_z, "
                f"text, properties FROM regions WHERE kind = 'cell' "
                f"AND source_id IN ({phs})", valid_source_ids):
            try:
                props = json.loads(reg["properties"] or "{}")
            except (TypeError, ValueError):
                props = {}
            if not isinstance(props, dict):
                props = {}
            ri = props.get("row_index", reg["start_y"])
            co = props.get("column_ordinal", reg["start_z"])
            try:
                ri = int(ri)
                co = int(co)
            except (TypeError, ValueError):
                continue
            key = (reg["source_id"], ri, co)
            if key in cells_by_key or key in ambiguous_keys:
                ambiguous_keys.add(key)
                cells_by_key.pop(key, None)
                continue
            start_x = int(reg["start_x"] or 0)
            length_x = int(reg["length_x"] or 0)
            plain = source_rows.get(reg["source_id"], {}).get("plain_text") or ""
            text = reg["text"] or ""
            if (start_x < 0 or length_x <= 0
                    or start_x + length_x > len(plain)
                    or plain[start_x:start_x + length_x] != text):
                invalid_keys.add(key)
                continue
            cells_by_key[key] = {
                "region_id": reg["id"], "source_id": reg["source_id"],
                "start_x": start_x, "length_x": length_x, "text": text,
            }
    ref_counts: dict[str, dict[str, int]] = {}
    if valid_source_ids:
        phs = ",".join("?" for _ in valid_source_ids)
        for r in project.query(
                f"""SELECT r.region_id,
                           SUM(CASE WHEN i.type = 'code' THEN 1 ELSE 0 END) AS code_refs,
                           SUM(CASE WHEN i.type = 'case' THEN 1 ELSE 0 END) AS case_refs
                    FROM coding_references r
                    JOIN regions reg ON reg.id = r.region_id AND reg.kind = 'cell'
                    JOIN items i ON i.id = r.code_id
                    WHERE reg.source_id IN ({phs})
                    GROUP BY r.region_id""", valid_source_ids):
            ref_counts[r["region_id"]] = {
                "code_refs": int(r["code_refs"] or 0),
                "case_refs": int(r["case_refs"] or 0)}
    out_rows: list[dict[str, Any]] = []
    for r in page_rows:
        row_index = int(r["row_index"])
        raw_src_id = r.get("source_id")
        raw_case_id = r.get("case_id")
        consistent = ownership_ok[row_index]
        src_id = raw_src_id if consistent else None
        case_id = raw_case_id if consistent else None
        if not consistent:
            mode = "unavailable"
        else:
            mode = _consent_mode_from_rows(
                consents_by_source.get(src_id, [])
                + consents_by_case.get(case_id, []), now_ts)
        nav_allowed = bool(consistent and src_id) and mode in (
            "consented", "not_recorded")
        payload = payloads.get(row_index) if consistent else None
        row_cells: list[dict[str, Any]] = []
        for c in shown_columns:
            ordinal = int(c["ordinal"])
            cell: dict[str, Any] = {
                "ordinal": ordinal, "state": "unavailable",
                "display_value": "", "truncated": False,
            }
            if not consistent or mode == "unavailable":
                cell["state"] = "unavailable"
            elif id_col is not None and ordinal == int(id_col):
                cell["state"] = "restricted"
            elif mode in ("pending", "declined", "expired", "restricted"):
                cell["state"] = "restricted"
            elif c["role"] == "codable":
                key = (src_id, row_index, ordinal)
                live = cells_by_key.get(key)
                if key in ambiguous_keys or key in invalid_keys:
                    cell["state"] = "unavailable"
                elif live is not None:
                    disp, trunc = _grid_truncate(masker, live["text"])
                    refs = ref_counts.get(live["region_id"], {})
                    cell.update({
                        "state": "value", "display_value": disp,
                        "truncated": trunc, "region_id": live["region_id"],
                        "start_x": live["start_x"], "length_x": live["length_x"],
                        "code_refs": refs.get("code_refs", 0),
                        "case_refs": refs.get("case_refs", 0),
                        "navigation_allowed": nav_allowed,
                    })
                else:
                    # No live evidence: never synthesize null/empty from a
                    # private snapshot for codable cells.
                    cell["state"] = "unavailable"
            else:  # classifying or ignore
                if mode == "consented" and payload is not None:
                    raw = payload[ordinal]
                    if raw is None:
                        cell["state"] = "null"
                    elif raw == "":
                        cell["state"] = "empty"
                    elif not _grid_scalar(raw):
                        cell["state"] = "unavailable"
                    else:
                        disp, trunc = _grid_truncate(masker, str(raw))
                        cell.update({"state": "value", "display_value": disp,
                                     "truncated": trunc})
                elif mode == "not_recorded":
                    cell["state"] = "restricted"
                else:
                    cell["state"] = "unavailable"
            row_cells.append(cell)
        out_rows.append({
            "row_index": row_index,
            "label": f"Row {row_index + 1}",
            "row_mode": mode,
            "navigation_allowed": nav_allowed,
            "source_id": src_id if nav_allowed else None,
            "case_id": case_id if nav_allowed else None,
            "cells": row_cells,
        })
    out_cols = [{
        "ordinal": int(c["ordinal"]), "name": c["name"],
        "display_name": c["display_name"] or c["name"],
        "role": c["role"], "data_type": c["data_type"],
        "question_text": c["question_text"],
        "is_identifier": bool(id_col is not None and int(c["ordinal"]) == int(id_col)),
        "whole_column_refs": whole_counts.get(int(c["ordinal"]), 0),
    } for c in shown_columns]
    return {
        "source_id": source_id, "layout": dataset["layout"],
        "supported": True, "columns": out_cols, "rows": out_rows,
        "total_rows": total_rows, "limit": limit, "offset": offset,
        "has_more": offset + len(out_rows) < total_rows,
        "total_columns": total_columns, "column_offset": column_offset,
        "column_limit": column_limit, "has_more_columns": has_more_columns,
    }


# -- native dataset provenance diagnostics / evidence-only repair ----------

def _journal_imported_attribute_rows(project: Project) -> dict[str, dict[str, Any]]:
    """Attribute_value rows inserted by legacy.import journal commands."""
    out: dict[str, dict[str, Any]] = {}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("table") == "attribute_values" and \
                    node.get("op") in ("insert_rows", "restore_rows"):
                for row in node.get("rows") or []:
                    if isinstance(row, dict) and row.get("id"):
                        out[str(row["id"])] = row
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    try:
        rows = project.query(
            "SELECT forward FROM command_journal "
            "WHERE command_type = 'legacy.import'")
    except sqlite3.DatabaseError:
        return out
    for jr in rows:
        try:
            walk(json.loads(jr["forward"] or "{}"))
        except (TypeError, ValueError):
            continue
    return out


def _provenance_plan(project: Project, dataset_id: str) -> tuple[dict[str, Any], list[tuple[str, int, str, str]]]:
    row = project.query_one(
        "SELECT * FROM datasets WHERE source_id = ?", (dataset_id,))
    if row is None:
        raise KeyError(f"dataset not found: {dataset_id}")
    tracked = bool(project.scalar(
        "SELECT 1 FROM dataset_value_tracking WHERE dataset_id = ?",
        (dataset_id,)))
    rows = [dict(r) for r in project.query(
        "SELECT row_index, case_id FROM dataset_rows WHERE dataset_id = ? "
        "ORDER BY row_index", (dataset_id,))]
    cols = [dict(c) for c in project.query(
        "SELECT ordinal, attribute_id FROM dataset_columns "
        "WHERE dataset_id = ? AND role = 'classifying' "
        "AND attribute_id IS NOT NULL ORDER BY ordinal", (dataset_id,))]
    payloads: dict[int, list[Any] | None] = {}
    for r in project.query(
            "SELECT row_index, values_json FROM dataset_row_payloads "
            "WHERE dataset_id = ?", (dataset_id,)):
        try:
            parsed = json.loads(r["values_json"] or "null")
        except (TypeError, ValueError):
            parsed = None
        payloads[int(r["row_index"])] = parsed if isinstance(parsed, list) else None
    links = [dict(r) for r in project.query(
        "SELECT row_index, attribute_id, value_id FROM dataset_row_attributes "
        "WHERE dataset_id = ?", (dataset_id,))]
    linked = {(int(r["row_index"]), str(r["attribute_id"])): set()
              for r in links}
    for r in links:
        linked.setdefault((int(r["row_index"]), str(r["attribute_id"])),
                          set()).add(str(r["value_id"]))
    matched_rows = sum(1 for r in rows if r.get("case_id"))
    expected = matched_rows * len(cols)
    verified = len({(int(r["row_index"]), str(r["attribute_id"]), str(r["value_id"]))
                    for r in links})
    journal_rows = _journal_imported_attribute_rows(project)
    live_vals = {r["id"]: dict(r) for r in project.query(
        "SELECT id, item_id, attribute_id, value_text, value_number, "
        "value_date, value_bool FROM attribute_values")}
    # Index live values by (item, attr) for candidate lookup.
    by_item_attr: dict[tuple[str, str], list[str]] = {}
    for vid, vr in live_vals.items():
        if vr["item_id"] and vr["attribute_id"]:
            by_item_attr.setdefault(
                (str(vr["item_id"]), str(vr["attribute_id"])), []).append(vid)
    repairs: list[tuple[str, int, str, str]] = []
    ambiguous = 0
    for r in rows:
        ri = int(r["row_index"])
        case_id = r.get("case_id")
        payload = payloads.get(ri)
        if not isinstance(case_id, str) or not case_id:
            continue
        for c in cols:
            ordinal = int(c["ordinal"])
            attr_id = str(c["attribute_id"])
            existing = linked.get((ri, attr_id), set())
            if existing:
                continue
            if payload is None or ordinal >= len(payload):
                continue
            raw = payload[ordinal]
            if raw is None or isinstance(raw, (dict, list)):
                continue
            want = str(raw)
            candidates: list[str] = []
            for vid in by_item_attr.get((case_id, attr_id), []):
                vr = live_vals[vid]
                jr = journal_rows.get(vid)
                if jr is None:
                    continue
                if str(vr.get("value_text") or "") != want:
                    continue
                if str(jr.get("item_id") or "") != case_id:
                    continue
                if str(jr.get("attribute_id") or "") != attr_id:
                    continue
                if str(jr.get("value_text") or "") != want:
                    continue
                candidates.append(vid)
            if len(candidates) == 1:
                repairs.append((dataset_id, ri, attr_id, candidates[0]))
            elif len(candidates) > 1:
                ambiguous += 1
    if not tracked and verified == 0:
        status = "untracked"
    elif expected == 0 or verified >= expected:
        status = "complete"
    elif verified == 0:
        status = "incomplete"
    else:
        status = "partial"
    diag = {
        "dataset_id": dataset_id,
        "status": status,
        "tracked": tracked,
        "total_rows": len(rows),
        "matched_rows": matched_rows,
        "expected_value_links": expected,
        "verified_value_links": verified,
        "ambiguous_values": ambiguous,
        "repairable_values": len(repairs),
        "payloads": sum(1 for v in payloads.values() if v is not None),
    }
    return diag, repairs


def diagnose_dataset_provenance(project: Project,
                                dataset_id: str | None = None) -> dict[str, Any]:
    """Read-only report on dataset_row_attributes provenance coverage."""
    if dataset_id:
        diag, _repairs = _provenance_plan(project, dataset_id)
        return {"datasets": [diag]}
    out = []
    for r in project.query(
            "SELECT source_id FROM datasets ORDER BY source_id"):
        diag, _repairs = _provenance_plan(project, r["source_id"])
        out.append(diag)
    return {"datasets": out}


def repair_dataset_provenance(project: Project, dataset_id: str, *,
                              apply: bool = False) -> dict[str, Any]:
    """Evidence-only repair: link values proven by legacy.import journal rows.

    Never reconstructs ownership from matching display names or equal current
    values alone; dry-run by default (``apply=False`` records nothing).
    """
    diag, repairs = _provenance_plan(project, dataset_id)
    if not apply:
        return {"applied": False, "would_insert": len(repairs), **diag}
    if not repairs:
        return {"applied": True, "inserted": 0, **diag}
    if project.readonly:
        raise PermissionError("project is opened read-only")
    from . import audit as audit_svc
    now = utcnow()
    with project.transaction():
        for ds_id, row_index, attr_id, value_id in repairs:
            project.execute(
                "INSERT OR IGNORE INTO dataset_row_attributes"
                "(dataset_id, row_index, attribute_id, value_id) "
                "VALUES (?,?,?,?)", (ds_id, row_index, attr_id, value_id))
        audit_svc.record_event(
            project, "dataset.provenance_repaired", item_id=dataset_id,
            detail={"inserted": len(repairs)})
        project.touch()
    after, _remaining = _provenance_plan(project, dataset_id)
    return {"applied": True, "inserted": len(repairs), **after}
