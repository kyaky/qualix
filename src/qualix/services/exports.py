"""Export & Report Pack: portable project reports and analysis workbooks.

All formats are generated from one read-only data snapshot using only the
Python standard library (ZIP/XML/CSV/JSON).  Exports never mutate the project
and never include unconfirmed AI suggestions, API keys, consent tokens or
internal audit/idempotency state.
"""

from __future__ import annotations

import base64
import csv
import datetime as _dt
import io
import json
import math
import re
import zipfile
from dataclasses import dataclass
from typing import Any, Callable

from ..db import Project, utcnow
from . import (
    ai as ai_svc,
    audit as audit_svc,
    cases as cases_svc,
    framework as framework_svc,
    items as items_svc,
    matrices as matrices_svc,
    queries as queries_svc,
    reports as reports_svc,
    visualization as viz_svc,
)


FORMAT_ALIASES = {
    "xlsx": "xlsx",
    "excel": "xlsx",
    "docx": "docx",
    "word": "docx",
    "pdf": "pdf",
    "html": "html",
    "htm": "html",
    "md": "md",
    "markdown": "md",
    "csv": "csv",
    "tsv": "tsv",
    "json": "json",
    "graphml": "graphml",
}
MEDIA_TYPES = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pdf": "application/pdf",
    "html": "text/html; charset=utf-8",
    "md": "text/markdown; charset=utf-8",
    "csv": "text/csv; charset=utf-8",
    "tsv": "text/tab-separated-values; charset=utf-8",
    "json": "application/json; charset=utf-8",
    "graphml": "application/xml; charset=utf-8",
}
EXTENSIONS = {fmt: fmt for fmt in MEDIA_TYPES}

DEFAULT_BLOCKS = [
    "summary", "codebook", "extracts", "code_by_document", "memos",
    "cases", "matrices", "frameworks", "ai_statement", "relationships",
]
VALID_BLOCKS = set(DEFAULT_BLOCKS)
BLOCK_ALIASES = {
    "quotes": "extracts",
    "matrix": "matrices",
    "framework": "frameworks",
    "use_statement": "ai_statement",
    "code_document": "code_by_document",
    "code_x_document": "code_by_document",
}
_XLSX_SHEET_BLOCKS: list[tuple[str, str]] = [
    ("Summary", "summary"),
    ("Codebook", "codebook"),
    ("Extracts", "extracts"),
    ("Code x Document", "code_by_document"),
    ("Memos", "memos"),
    ("Cases & Attributes", "cases"),
    ("AI Use Statement", "ai_statement"),
]
_ALLOWED_CONFIG_KEYS = {
    "blocks", "title", "excluded_source_ids", "scope_ids", "redaction",
    "dataset", "include_project_level", "schema_version",
}
VALID_DATASETS = {"extracts", "codebook", "cases", "memos"}
VALID_REDACTIONS = ("none", "masked", "consented")
_XLSX_BLOCKS = {
    "summary", "codebook", "extracts", "code_by_document", "memos",
    "cases", "ai_statement",
}
_DELIMITED_BLOCKS = {"extracts"} | VALID_DATASETS


class ExportResult:
    def __init__(self, *, data: bytes, filename: str, media_type: str,
                 format: str, warnings: list[str] | None = None,
                 pii_preflight: dict[str, Any] | None = None):
        self.data = data
        self.filename = filename
        self.media_type = media_type
        self.format = format
        self.warnings = list(warnings or [])
        self.pii_preflight = dict(pii_preflight or {})


@dataclass
class _Prepared:
    config: dict[str, Any]
    data: dict[str, Any]


# XML 1.0 legal characters only: tab/LF/CR, #x20-#xD7FF, #xE000-#xFFFD,
# #x10000-#x10FFFF.  This removes C0 controls, lone surrogates and U+FFFE/U+FFFF.
_XML_INVALID_RE = re.compile(
    "[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _clean(value: Any) -> str:
    return _XML_INVALID_RE.sub("", "" if value is None else str(value))


def _normalize_cell(value: Any) -> Any:
    """Boundary conversion for values written into export cells."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None or isinstance(value, (str, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"[binary {len(value)} bytes]"
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    return str(value)


def _json_default(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"__bytes_b64__": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    return _normalize_cell(value)


def _xml_escape(value: Any, *, attr: bool = False) -> str:
    text = _clean(value)
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    if attr:
        text = text.replace('"', "&quot;").replace("'", "&apos;")
    else:
        text = text.replace('"', "&quot;")
    # Preserve CR through XML parsers (XML normalizes literal CR/CRLF).
    return text.replace("\r", "&#13;")


def _safe_cell(value: Any) -> Any:
    """Neutralize spreadsheet formula injection for tabular string cells."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


_WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {
    f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}


def _safe_filename(title: str, ext: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", title or "qualix-export").strip(" ._")
    slug = (slug or "qualix-export")[:80].rstrip(" ._")
    if slug.upper().split(".")[0] in _WINDOWS_RESERVED:
        slug = "qualix-" + slug
    return f"{slug}.{ext}"


def available_formats() -> list[dict[str, Any]]:
    return [
        {"format": fmt, "media_type": MEDIA_TYPES[fmt],
         "extension": EXTENSIONS[fmt]}
        for fmt in ("xlsx", "docx", "pdf", "html", "md", "csv", "tsv", "json", "graphml")
    ]


def _normalize_block_specs(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return [{"type": b, "title": None} for b in DEFAULT_BLOCKS]
    if not isinstance(raw, list):
        raise ValueError("config.blocks must be a list")
    specs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            kind, title = item, None
        elif isinstance(item, dict):
            kind = item.get("type")
            title = item.get("title")
            if "title" in item and not isinstance(title, str):
                raise ValueError("block title must be a string")
            if isinstance(title, str) and not title.strip():
                raise ValueError("block title must be a non-empty string")
            extra = set(item.keys()) - {"type", "title", "options"}
            if extra:
                raise ValueError(
                    f"unknown block field(s): {', '.join(sorted(extra))}")
            if "options" in item and not isinstance(item["options"], dict):
                raise ValueError("block options must be an object")
        else:
            raise ValueError("config.blocks entries must be strings or objects")
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError("block type must be a non-empty string")
        kind = kind.strip().lower()
        kind = BLOCK_ALIASES.get(kind, kind)
        if kind not in VALID_BLOCKS:
            raise ValueError(f"unsupported report block: {kind}")
        if kind in seen:
            continue
        seen.add(kind)
        spec: dict[str, Any] = {"type": kind, "title": title}
        if isinstance(item, dict) and item.get("options"):
            spec["options"] = dict(item["options"])
        specs.append(spec)
    if not specs:
        raise ValueError("config.blocks must contain at least one block")
    return specs


def _normalize_config(
    project: Project, config: dict[str, Any] | None, report_id: str | None,
) -> dict[str, Any]:
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise ValueError("config must be an object")
    for key, value in config.items():
        if value is None:
            raise ValueError(f"config.{key} must not be null")
    base: dict[str, Any] = {}
    saved_name: str | None = None
    if report_id is not None:
        if not isinstance(report_id, str) or not report_id:
            raise ValueError("report_id must be a non-empty string")
        row = project.query_one(
            """SELECT r.*, i.name AS report_name FROM reports r
               JOIN items i ON i.id = r.item_id WHERE r.item_id = ?""",
            (report_id,))
        if row is None:
            raise KeyError(f"report not found: {report_id}")
        saved_name = row["report_name"]
        raw_saved_cfg = row["config"]
        if raw_saved_cfg is None or not str(raw_saved_cfg).strip():
            raise ValueError(
                f"saved report config is missing/invalid JSON: {report_id}")
        try:
            saved_cfg = json.loads(str(raw_saved_cfg))
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"saved report config is invalid JSON: {report_id}: {exc}") from None
        if not isinstance(saved_cfg, dict):
            raise ValueError(
                f"saved report config must be a JSON object: {report_id}")
        null_fields = sorted(k for k, v in saved_cfg.items() if v is None)
        if null_fields:
            raise ValueError(
                "saved report config JSON fields must not be null: "
                + ", ".join(null_fields))
        base.update(saved_cfg)
    base.update(config)
    unknown = sorted(set(base.keys()) - _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ValueError(f"unknown export config field(s): {', '.join(unknown)}")
    schema_version = base.get("schema_version")
    if schema_version is not None and (
            isinstance(schema_version, bool)
            or not isinstance(schema_version, int)
            or schema_version not in (1, 2)):
        raise ValueError("config.schema_version must be 1 or 2")
    explicit_blocks = "blocks" in base
    title = base.get("title", saved_name)
    if title is None:
        title = project.info().get("title") or "Untitled Project"
    if not isinstance(title, str) or not title.strip():
        raise ValueError("export title must be a non-empty string")
    specs = _normalize_block_specs(base.get("blocks"))

    def string_list(key: str) -> list[str]:
        val = base.get(key)
        if val is None:
            return []
        if not isinstance(val, list) or any(
                not isinstance(v, str) or not v for v in val):
            raise ValueError(f"config.{key} must be a list of non-empty strings")
        return list(dict.fromkeys(val))

    redaction = base.get("redaction")
    if redaction is not None:
        if not isinstance(redaction, str) \
                or redaction.strip().lower() not in VALID_REDACTIONS:
            raise ValueError(
                "config.redaction must be one of: " + ", ".join(VALID_REDACTIONS))
        redaction = redaction.strip().lower()
    dataset = base.get("dataset")
    if dataset is not None:
        if not isinstance(dataset, str) or dataset.strip().lower() not in VALID_DATASETS:
            raise ValueError(
                "config.dataset must be one of: " + ", ".join(sorted(VALID_DATASETS)))
        dataset = dataset.strip().lower()
    include_project = base.get("include_project_level", False)
    if not isinstance(include_project, bool):
        raise ValueError("config.include_project_level must be a boolean")
    return {
        "title": title.strip(),
        "blocks": specs,
        "explicit_blocks": explicit_blocks,
        "excluded_source_ids": string_list("excluded_source_ids"),
        "scope_ids": string_list("scope_ids"),
        "redaction": redaction,
        "dataset": dataset,
        "include_project_level": include_project,
    }


def _operand_label(project: Project, desc: dict[str, Any]) -> str:
    kind = desc.get("kind", "code")
    if kind == "code":
        if desc.get("id"):
            row = items_svc.get(project, str(desc["id"]))
            if row:
                return row.get("hierarchical_name") or row["name"]
        ids = desc.get("ids") or []
        names = []
        for cid in ids:
            row = items_svc.get(project, str(cid))
            if row:
                names.append(row.get("hierarchical_name") or row["name"])
        return ", ".join(names) or "code"
    if kind == "items":
        names = []
        for iid in desc.get("ids") or []:
            row = items_svc.get(project, str(iid))
            if row:
                names.append(row.get("hierarchical_name") or row["name"])
        return ", ".join(names) or "items"
    if kind == "attribute_value":
        attr = project.query_one(
            "SELECT a.name, c.name AS class_name FROM attributes a "
            "JOIN items c ON c.id = a.classification_id WHERE a.id = ?",
            (desc.get("attribute_id"),))
        label = attr["name"] if attr else "attribute"
        return f"{label} = {desc.get('value', '')}"
    return json.dumps(desc, ensure_ascii=False, sort_keys=True)


def _chunks(seq: Any, size: int = 500):
    values = list(seq)
    for i in range(0, len(values), size):
        yield values[i:i + size]


def _case_relations(
    project: Project, allowed_ids: set[str],
    excluded_ids: set[str] | None = None,
) -> tuple[dict[str, list[str]], set[str], set[str]]:
    """Return case names per allowed source, allowed case ids, all case ids."""
    excluded = excluded_ids or set()
    items = {r["id"]: dict(r) for r in project.query(
        "SELECT id, parent_id, type, name FROM items")}
    all_case_ids = {iid for iid, row in items.items() if row["type"] == "case"}
    case_name_counts: dict[str, int] = {}
    for case_id in all_case_ids:
        case_name = items[case_id]["name"]
        case_name_counts[case_name] = case_name_counts.get(case_name, 0) + 1

    def case_label(case_id: str) -> str:
        row = items[case_id]
        name = row["name"]
        # Duplicate case names must not collapse to one indistinguishable label
        # in extracts.  Unique names keep their historical plain label.
        if case_name_counts.get(name, 0) > 1:
            return f"{name} [{case_id}]"
        return name

    names_by_source: dict[str, set[str]] = {}
    allowed_case_ids: set[str] = set()
    explicit_rows = [dict(r) for r in project.query(
        "SELECT case_id, source_id, link_kind FROM case_source_links "
        "ORDER BY case_id, id")]
    cases_with_explicit = {r["case_id"] for r in explicit_rows}
    for link in explicit_rows:
        cid, sid = link["case_id"], link["source_id"]
        if cid in excluded or cid not in all_case_ids or sid not in allowed_ids:
            continue
        if items.get(sid, {}).get("type") not in ("source", "memo"):
            continue
        names_by_source.setdefault(sid, set()).add(case_label(cid))
        allowed_case_ids.add(cid)
    for source_id in allowed_ids:
        cur = items.get(source_id)
        if cur is None or cur["type"] not in ("source", "memo"):
            continue
        seen: set[str] = {source_id}
        parent = cur.get("parent_id")
        while parent and parent not in seen:
            seen.add(parent)
            prow = items.get(parent)
            if prow is None:
                break
            if prow["type"] == "case" and parent not in excluded \
                    and parent not in cases_with_explicit:
                names_by_source.setdefault(source_id, set()).add(case_label(parent))
                allowed_case_ids.add(parent)
            parent = prow.get("parent_id")
    for link in project.query(
            "SELECT from_item_id, to_item_id FROM links WHERE kind = 'relationship'"):
        a, b = link["from_item_id"], link["to_item_id"]
        if a in excluded or b in excluded:
            continue
        if a in cases_with_explicit or b in cases_with_explicit:
            continue
        if (a in all_case_ids and b in allowed_ids
                and items.get(b, {}).get("type") in ("source", "memo")):
            names_by_source.setdefault(b, set()).add(case_label(a))
            allowed_case_ids.add(a)
        elif (b in all_case_ids and a in allowed_ids
                and items.get(a, {}).get("type") in ("source", "memo")):
            names_by_source.setdefault(a, set()).add(case_label(b))
            allowed_case_ids.add(b)
    # Legacy/imported case-target coding references: Node_Item_Id is a case.
    for ref in project.query(
            """SELECT r.code_id, r.source_id FROM coding_references r
               JOIN items c ON c.id = r.code_id WHERE c.type = 'case'"""):
        case_id, sid = ref["code_id"], ref["source_id"]
        if (case_id in all_case_ids and case_id not in excluded
                and sid in allowed_ids
                and items.get(sid, {}).get("type") in ("source", "memo")):
            names_by_source.setdefault(sid, set()).add(case_label(case_id))
            allowed_case_ids.add(case_id)
    return {sid: sorted(names) for sid, names in names_by_source.items()}, \
        allowed_case_ids, all_case_ids


def _case_label_map(project: Project, case_ids: set[str]) -> dict[str, str]:
    rows = {r["id"]: r["name"] for r in project.query(
        "SELECT id, name FROM items WHERE type = 'case'")}
    # Duplicate detection must consider ALL cases (including out-of-scope or
    # excluded same-name cases), matching _case_relations labelling.
    counts: dict[str, int] = {}
    for name in rows.values():
        counts[name] = counts.get(name, 0) + 1
    out: dict[str, str] = {}
    for cid in case_ids:
        name = rows.get(cid) or cid
        out[cid] = f"{name} [{cid}]" if counts.get(name, 0) > 1 else name
    return out


def _attachment_covers_ref(attachment: dict[str, Any],
                           ref: dict[str, Any]) -> bool:
    kind = attachment.get("kind")
    ranges = attachment.get("ranges") or []
    if kind == "whole":
        return True
    if kind == "span":
        r_start = int(ref.get("start_x") or 0)
        r_end = r_start + int(ref.get("length_x") or 0)
        for rng in ranges:
            rng_region = rng.get("region_id")
            ref_region = ref.get("region_id")
            if rng_region:
                if rng_region != ref_region:
                    continue
            elif ref_region is not None:
                continue
            s = int(rng.get("start") or 0)
            e = s + int(rng.get("length") or 0)
            if r_start < e and r_end > s:
                return True
        return False
    if kind == "row":
        ry = ref.get("start_y")
        rz = ref.get("start_z")
        if ry is None:
            return False
        ry_int = int(ry)
        rz_int = int(rz) if rz is not None else None
        for rng in ranges:
            sy = int(rng.get("start_y") or 0)
            ly = int(rng.get("length_y") or 0)
            if not (sy <= ry_int < sy + ly):
                continue
            sz = rng.get("start_z")
            lz = rng.get("length_z")
            if sz is None or lz is None:
                return True
            if rz_int is not None and int(sz) <= rz_int < int(sz) + int(lz):
                return True
        return False
    return True


def _explicit_case_attachments(
        project: Project, allowed_case_ids: set[str],
        excluded_case_ids: set[str]) -> tuple[dict[str, list[tuple[str, dict]]],
                                              dict[str, set[str]], dict[str, str]]:
    labels = _case_label_map(project, allowed_case_ids)
    attachments: dict[str, list[tuple[str, dict]]] = {}
    labels_by_source: dict[str, set[str]] = {}
    for cid in sorted(allowed_case_ids - excluded_case_ids):
        has_explicit = project.query_one(
            "SELECT 1 FROM case_source_links WHERE case_id = ? LIMIT 1",
            (cid,)) is not None
        if not has_explicit:
            continue
        mapping = cases_svc.attachment_map(project, [cid])[cid]
        for att in mapping.get("attachments") or []:
            sid = att.get("source_id")
            if not isinstance(sid, str):
                continue
            attachments.setdefault(sid, []).append((cid, att))
            labels_by_source.setdefault(sid, set()).add(labels.get(cid, cid))
    return attachments, labels_by_source, labels


def _fetch_text_map(project: Project, ids: set[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for chunk in _chunks(sorted(ids)):
        ph = ",".join("?" for _ in chunk)
        for row in project.query(
                f"SELECT item_id, plain_text FROM sources WHERE item_id IN ({ph})",
                chunk):
            out[row["item_id"]] = row["plain_text"] or ""
    return out


def _extract_headers() -> list[str]:
    return [
        "Reference ID", "Source Type", "Source", "Source Path", "Case",
        "Code", "Code Path", "Ref Type", "Region ID", "Start", "Length",
        "Start Y", "Length Y", "Start Z", "Coder", "AI-Assisted", "Quote",
        "AI Confirmation Source", "AI Confirmed By",
    ]


def _extract_row(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "reference_id": r["id"],
        "source_type": r.get("source_type") or "source",
        "source_name": r["source_name"],
        "source_path": r["source_path"],
        "case": r.get("case", ""),
        "code_id": r.get("code_id"),
        "code_name": r["code_name"],
        "code_path": r["code_path"],
        "ref_type": r.get("ref_type") or "coding",
        "region_id": r.get("region_id"),
        "start_x": int(r["start_x"] or 0),
        "length_x": int(r["length_x"] or 0),
        "start_y": r.get("start_y"),
        "length_y": r.get("length_y"),
        "start_z": r.get("start_z"),
        "coder": ("AI Agent" if r.get("ai_suggestion_id")
                  else (r.get("coder") or "")),
        "ai_assisted": bool(r.get("ai_suggestion_id")),
        "coder_kind": ("ai" if r.get("ai_suggestion_id")
                       else ("human" if r.get("coder") else "unknown")),
        "coder_identity": "AI Agent" if r.get("ai_suggestion_id") else "",
        "coder_badge": "AI" if r.get("ai_suggestion_id") else None,
        "ai_confirmation_source": r.get("ai_confirmation_source"),
        "ai_confirmed_by": r.get("ai_confirmed_by"),
        "ai_confirmed_by_name": r.get("ai_confirmed_by_name") or "",
        "quote": r.get("quote") or "",
    }


_QUOTE_TEXT_FORMATS = {"text", "markdown", "docx", "html", "pdf", "external"}


def _ref_quote(row: dict[str, Any], meta: dict[str, Any],
               text_map: dict[str, str],
               region_text: dict[str, tuple[str, str]]) -> str:
    """Return an exact quote only when coordinates are known text offsets.

    Image/stream/media rectangles and row coordinates are not character
    offsets; their Quote is left empty while all coordinates/ref_type fields
    are preserved in the extract row.
    """
    if (row.get("ref_type") or "coding") != "coding":
        return ""
    start = int(row.get("start_x") or 0)
    length = int(row.get("length_x") or 0)
    if row.get("region_id"):
        reg = region_text.get(str(row["region_id"]))
        if reg is None or reg[0] != row.get("source_id"):
            return ""
        text = reg[1]
        if length <= 0 or start < 0 or start + length > len(text):
            return ""
        return text[start:start + length]
    fmt = (meta.get("format") or "").lower()
    if fmt not in _QUOTE_TEXT_FORMATS:
        return ""
    if row.get("start_y") not in (None, 0) or row.get("length_y") not in (None, 0):
        return ""
    if row.get("start_z") not in (None, 0):
        return ""
    text = text_map.get(str(row.get("source_id")), "")
    if length <= 0 or start < 0 or start + length > len(text):
        return ""
    return text[start:start + length]


def _build_cases_rows(project: Project) -> list[dict[str, Any]]:
    cases = items_svc.list_by_type(project, "case")
    rows: list[dict[str, Any]] = []
    for case in cases:
        values = cases_svc.values_for_item(project, case["id"])
        memberships = [
            dict(r) for r in project.query(
                """SELECT c.id, c.name FROM classifications_members m
                   JOIN items c ON c.id = m.classification_id
                   WHERE m.item_id = ? ORDER BY c.hierarchical_name""",
                (case["id"],))]
        class_names = {m["id"]: m["name"] for m in memberships}
        if not values:
            rows.append({
                "case_id": case["id"], "item_type": "case",
                "case_name": case["name"],
                "case_path": case["hierarchical_name"] or case["name"],
                "classification": ", ".join(m["name"] for m in memberships),
                "attribute": "", "data_type": "", "value": "",
            })
            continue
        for value in values:
            display = cases_svc.value_as_display(value)
            if display is None and value.get("value_item_id"):
                item = items_svc.get(project, value["value_item_id"])
                display = item["name"] if item else value["value_item_id"]
            rows.append({
                "case_id": case["id"], "item_type": "case",
                "case_name": case["name"],
                "case_path": case["hierarchical_name"] or case["name"],
                "classification": class_names.get(
                    value.get("classification_id"), ""),
                "attribute": value.get("attribute_name") or "",
                "data_type": value.get("data_type") or "",
                "value": display if display is not None else "",
            })
    return rows


def _scoped_ai_statement(
    project: Project, allowed_ids: set[str], generated_at: str,
) -> dict[str, Any]:
    runs = [dict(r) for r in project.query(
        "SELECT provider, model, source_id, tokens_in, tokens_out, cost_usd "
        "FROM ai_runs")
        if r["source_id"] in allowed_ids]
    suggestions = [dict(r) for r in project.query(
        "SELECT source_id, status, grounded FROM ai_suggestions "
        "WHERE source_id IS NOT NULL") if r["source_id"] in allowed_ids]
    status_counts = {k: 0 for k in (
        "suggested", "confirmed", "rejected", "disputed", "stale")}
    ungrounded = 0
    for row in suggestions:
        if row["status"] in status_counts:
            status_counts[row["status"]] += 1
        if not row["grounded"]:
            ungrounded += 1
    providers_map: dict[tuple[str, str], dict[str, Any]] = {}
    for run in runs:
        key = (run["provider"] or "", run["model"] or "")
        entry = providers_map.setdefault(key, {
            "provider": key[0], "model": key[1], "runs": 0,
            "chat_turns": 0, "prompt_tokens": 0, "completion_tokens": 0,
            "cost_usd": 0.0})
        entry["runs"] += 1
        entry["prompt_tokens"] += int(run.get("tokens_in") or 0)
        entry["completion_tokens"] += int(run.get("tokens_out") or 0)
        entry["cost_usd"] += float(run.get("cost_usd") or 0.0)
    chat_usage = ai_svc.provider_chat_usage(
        project, allowed_source_ids=allowed_ids)
    for p in chat_usage.get("providers") or []:
        key = (p.get("provider") or "", p.get("model") or "")
        entry = providers_map.setdefault(key, {
            "provider": key[0], "model": key[1], "runs": 0,
            "chat_turns": 0, "prompt_tokens": 0, "completion_tokens": 0,
            "cost_usd": 0.0})
        entry["chat_turns"] += int(p.get("chat_turns") or 0)
        entry["prompt_tokens"] += int(p.get("prompt_tokens") or 0)
        entry["completion_tokens"] += int(p.get("completion_tokens") or 0)
        entry["cost_usd"] = round(
            float(entry.get("cost_usd") or 0) + float(p.get("cost_usd") or 0),
            6)
    for p in providers_map.values():
        p["cost_usd"] = round(float(p.get("cost_usd") or 0.0), 6)
    providers = sorted(
        providers_map.values(),
        key=lambda p: (-(p["runs"] + p["chat_turns"]), -p["runs"],
                       p["provider"], p["model"]))
    decision_counts = audit_svc.confirmed_decision_counts(
        project, source_ids=allowed_ids)
    return {
        "generated_at": generated_at,
        "runs": len(runs),
        "provider_chat_turns": chat_usage["turns"],
        "provider_chat_prompt_tokens": chat_usage["prompt_tokens"],
        "provider_chat_completion_tokens": chat_usage["completion_tokens"],
        "provider_chat_cost_usd": chat_usage["cost_usd"],
        "providers": providers,
        "suggestions": status_counts,
        "ungrounded": ungrounded,
        "confirmed_by_human": decision_counts["human"],
        "confirmed_by_autonomy": decision_counts["autonomy"],
        "active_confirmed_references": (
            decision_counts["human"] + decision_counts["autonomy"]),
        "human_confirmed_only": decision_counts["autonomy"] == 0,
        # A global free-text narrative is omitted from consent-scoped shares.
        "draft": {"text": "", "updated_at": None, "updated_by": None},
        "narrative": "",
    }


def _statement_narrative(data: dict[str, Any]) -> str:
    stmt = data.get("ai_statement") or {}
    narrative = stmt.get("narrative")
    if isinstance(narrative, str) and narrative.strip():
        return narrative
    draft = stmt.get("draft")
    if isinstance(draft, dict) and isinstance(draft.get("text"), str):
        return draft["text"]
    return ""


def _effective_blocks(format: str | None, cfg: dict[str, Any]) -> list[str]:
    selected = [b["type"] for b in cfg["blocks"]]
    explicit = bool(cfg.get("explicit_blocks"))
    if cfg.get("dataset") and format not in ("csv", "tsv"):
        raise ValueError(
            "config.dataset is only supported for CSV/TSV exports")
    if format is None:
        return selected
    if format == "xlsx":
        if explicit:
            unsupported = [b for b in selected if b not in _XLSX_BLOCKS]
            if unsupported:
                raise ValueError(
                    "XLSX export does not support block(s): "
                    + ", ".join(unsupported)
                    + "; supported: " + ", ".join(sorted(_XLSX_BLOCKS)))
            return selected
        return [b for b in selected if b in _XLSX_BLOCKS]
    if format in ("csv", "tsv"):
        if cfg.get("dataset"):
            if explicit:
                raise ValueError(
                    "CSV/TSV export cannot combine config.blocks with config.dataset")
            return [cfg["dataset"]]
        if explicit:
            unsupported = [b for b in selected if b != "extracts"]
            if unsupported or "extracts" not in selected:
                raise ValueError(
                    "CSV/TSV export supports only the extracts block; use "
                    "config.dataset for codebook/cases/memos (unsupported: "
                    + ", ".join(unsupported or selected) + ")")
        return ["extracts"]
    if format == "graphml":
        if explicit and selected != ["relationships"]:
            raise ValueError(
                "GraphML export supports only the relationships block "
                "(it renders relationship and co-occurrence graph data); "
                "omit blocks for defaults or select relationships")
        return ["relationships"]
    return selected


def _intersect_attachments(
    atts1: list[dict[str, Any]], atts2: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for a1 in atts1:
        for a2 in atts2:
            if a1.get("kind") == "whole":
                out.append(dict(a2))
                continue
            if a2.get("kind") == "whole":
                out.append(dict(a1))
                continue
            if a1.get("kind") != a2.get("kind"):
                continue
            ranges: list[dict[str, Any]] = []
            for r1 in a1.get("ranges") or []:
                for r2 in a2.get("ranges") or []:
                    if r1.get("region_id") and r2.get("region_id") \
                            and r1.get("region_id") != r2.get("region_id"):
                        continue
                    if a1.get("kind") == "span":
                        s = max(int(r1.get("start") or 0),
                                int(r2.get("start") or 0))
                        e = min(int(r1.get("start") or 0)
                                + int(r1.get("length") or 0),
                                int(r2.get("start") or 0)
                                + int(r2.get("length") or 0))
                        if e > s:
                            merged_range = dict(r1)
                            merged_range["start"] = s
                            merged_range["length"] = e - s
                            merged_range["region_id"] = (
                                r1.get("region_id") or r2.get("region_id"))
                            ranges.append(merged_range)
                    else:
                        sy = max(int(r1.get("start_y") or 0),
                                 int(r2.get("start_y") or 0))
                        ey = min(int(r1.get("start_y") or 0)
                                 + int(r1.get("length_y") or 0),
                                 int(r2.get("start_y") or 0)
                                 + int(r2.get("length_y") or 0))
                        if ey > sy:
                            merged_range = dict(r1)
                            merged_range["start_y"] = sy
                            merged_range["length_y"] = ey - sy
                            ranges.append(merged_range)
            if ranges:
                entry = dict(a1)
                entry["ranges"] = ranges
                out.append(entry)
    return out


def _intersect_scope_restrictions(project: Project,
                                  scope_a: list[str],
                                  scope_b: list[str]) -> dict[str, Any] | None:
    """Intersection of two resolved scopes, preserving case span ranges."""
    r1 = cases_svc.scope_restriction(project, scope_a)
    r2 = cases_svc.scope_restriction(project, scope_b)
    if r1 is None or r2 is None:
        return r1 or r2
    all_sources = set(r1["all_sources"]) & set(r2["all_sources"])
    unrestricted: set[str] = set()
    attachments: list[dict[str, Any]] = []
    for sid in sorted(all_sources):
        a1 = [a for a in r1["attachments"] if a.get("source_id") == sid]
        a2 = [a for a in r2["attachments"] if a.get("source_id") == sid]
        restricted1 = sid not in r1["unrestricted_sources"] and bool(a1)
        restricted2 = sid not in r2["unrestricted_sources"] and bool(a2)
        if not restricted1 and not restricted2:
            unrestricted.add(sid)
        elif restricted1 and not restricted2:
            attachments.extend(a1)
        elif restricted2 and not restricted1:
            attachments.extend(a2)
        else:
            attachments.extend(_intersect_attachments(a1, a2))
    c1 = set(r1.get("case_ids") or set())
    c2 = set(r2.get("case_ids") or set())
    # A source-only scope does not restrict which cases are visible; combine
    # it with a case scope by keeping the case restriction.  Two case scopes
    # intersect their case sets.
    case_ids = (c1 & c2) if (c1 and c2) else (c1 | c2)
    return {
        "unrestricted_sources": unrestricted,
        "attachments": attachments,
        "all_sources": all_sources,
        "case_ids": case_ids,
        "case_disjoint": bool(c1 and c2 and not (c1 & c2)),
    }


def _matrix_with_scope(
    project: Project, rows: list[dict[str, Any]], cols: list[dict[str, Any]],
    count: str, exact_source_ids: list[str] | set[str] | None,
    hidden_item_ids: set[str] | None = None,
    *,
    scope_ids: list[str] | None = None,
    is_crosstab: bool = False,
    restriction_override: dict[str, Any] | None = None,
) -> list[list[int]]:
    if restriction_override is not None:
        if is_crosstab:
            res = queries_svc.crosstab_matrix(
                project, rows, cols, count=count,
                hidden_item_ids=hidden_item_ids,
                restriction_override=restriction_override)
            return res["cells"]
        res = queries_svc.matrix_coding(
            project, rows, cols, count=count,
            hidden_item_ids=hidden_item_ids, validate=False,
            restriction_override=restriction_override)
        return res["cells"]
    if scope_ids:
        if is_crosstab:
            res = queries_svc.crosstab_matrix(
                project, rows, cols, scope_ids=scope_ids, count=count,
                hidden_item_ids=hidden_item_ids)
            return res["cells"]
        res = queries_svc.matrix_coding(
            project, rows, cols, count=count, scope_ids=scope_ids,
            hidden_item_ids=hidden_item_ids, validate=False)
        return res["cells"]
    res = queries_svc.matrix_coding(
        project, rows, cols, count=count,
        exact_source_ids=exact_source_ids,
        hidden_item_ids=hidden_item_ids)
    return res["cells"]


def _matrix_desc_visible(desc: dict[str, Any], hidden: set[str]) -> dict[str, Any] | None:
    """Hide matrix operand descriptors that reference excluded/out-of-scope items."""
    if not hidden or not isinstance(desc, dict):
        return desc
    kind = desc.get("kind", "code")
    if kind == "items":
        ids = desc.get("ids") or []
        kept = [i for i in ids if i not in hidden]
        if not kept:
            return None
        if len(kept) == len(ids):
            return desc
        out = dict(desc)
        out["ids"] = kept
        return out
    if kind == "code":
        if desc.get("id"):
            return None if desc["id"] in hidden else desc
        ids = desc.get("ids") or []
        kept = [i for i in ids if i not in hidden]
        if ids and not kept:
            return None
        if ids and len(kept) != len(ids):
            out = dict(desc)
            out["ids"] = kept
            return out
    return desc


def build_export_data(
    project: Project, *,
    config: dict[str, Any] | None = None,
    report_id: str | None = None,
    redact_text: Callable[[str], str] | None = None,
    format: str | None = None,
) -> dict[str, Any]:
    """Build one consistent read snapshot used by every export renderer."""
    own_tx = not project.conn.in_transaction
    if own_tx:
        project.conn.execute("BEGIN DEFERRED")
    try:
        return _build_export_data_inner(
            project, config=config, report_id=report_id,
            redact_text=redact_text, format=format)
    finally:
        if own_tx and project.conn.in_transaction:
            try:
                project.conn.rollback()
            except Exception:
                pass


def _build_export_data_inner(
    project: Project, *,
    config: dict[str, Any] | None,
    report_id: str | None,
    redact_text: Callable[[str], str] | None,
    format: str | None,
) -> dict[str, Any]:
    cfg = _normalize_config(project, config, report_id)
    effective_blocks = _effective_blocks(format, cfg)
    needed = set(effective_blocks)
    if cfg.get("dataset"):
        needed.add(cfg["dataset"])
    info = project.info()
    summary = reports_svc.project_summary_data(project)
    generated_at = info.get("modified_at") or ""

    text_meta = [dict(r) for r in project.query(
        """SELECT s.item_id, i.name, i.hierarchical_name AS path, s.format,
                  i.type AS item_type
           FROM sources s JOIN items i ON i.id = s.item_id
           WHERE i.type IN ('source', 'memo')
           ORDER BY i.hierarchical_name, i.id""")]
    meta_by_id = {r["item_id"]: r for r in text_meta}
    all_text_ids = set(meta_by_id)
    scope_item_ids: set[str] | None = None
    valid_scope_ids: list[str] = []
    direct_scope_ids: set[str] = set()
    case_scope_item_ids: set[str] = set()
    case_scope_attachments: dict[str, list[tuple[str, dict]]] = {}
    if cfg["scope_ids"]:
        scope = set()
        from . import sets as sets_svc

        def _scope_items(raw_sid: str, seen: set[str]) -> list[str]:
            """Expand set members (static and dynamic) into concrete items."""
            if raw_sid in seen:
                return []
            seen.add(raw_sid)
            item = items_svc.get(project, raw_sid)
            if item is None:
                return []
            if item.get("type") == "set":
                out: list[str] = []
                for mid in sets_svc.member_ids(project, raw_sid):
                    out.extend(_scope_items(mid, seen))
                return out
            return [raw_sid]

        for sid in cfg["scope_ids"]:
            sid_item = items_svc.get(project, sid)
            if sid_item is None:
                continue
            for expanded in _scope_items(sid, set()):
                exp_item = items_svc.get(project, expanded)
                if exp_item is None:
                    continue
                if exp_item.get("type") == "case":
                    case_scope_item_ids.add(expanded)
                    mapping = cases_svc.attachment_map(project, [expanded])[expanded]
                    scope.add(expanded)
                    scope.update(mapping.get("sources") or [])
                    for att in mapping.get("attachments") or []:
                        att_sid = att.get("source_id")
                        if isinstance(att_sid, str):
                            case_scope_attachments.setdefault(
                                att_sid, []).append((expanded, att))
                else:
                    sub = set(items_svc.subtree_ids(project, expanded))
                    scope.update(sub)
                    direct_scope_ids.update(sub)
            valid_scope_ids.append(sid)
        scope_item_ids = scope
    else:
        scope = set(all_text_ids)
    # Exclusions may name a source/memo directly, a folder subtree, or a case.
    # A case with explicit bindings overrides legacy nesting: exclude the
    # effective attached sources (including external explicit links).
    excluded: set[str] = set()
    for sid in cfg["excluded_source_ids"]:
        item = items_svc.get(project, sid)
        if item is not None and item.get("type") == "case":
            has_explicit = project.query_one(
                "SELECT 1 FROM case_source_links WHERE case_id = ? LIMIT 1",
                (sid,)) is not None
            mapping = cases_svc.attachment_map(project, [sid])[sid]
            # Direct case-target refs are not whole-source bindings; excluding
            # the case hides those refs via hidden_ref_ids but must not remove
            # the unrelated coding content of the source itself.
            attached_sources = {
                att.get("source_id") for att in mapping.get("attachments") or []
                if att.get("origin") != "case_ref"
                and isinstance(att.get("source_id"), str)}
            if has_explicit:
                excluded.add(sid)
                excluded.update(attached_sources)
            else:
                excluded.update(items_svc.subtree_ids(project, sid))
                # Legacy relationship links can attach sources outside the
                # case subtree; excluding the case must exclude them too.
                excluded.update(attached_sources)
        else:
            try:
                excluded.update(items_svc.subtree_ids(project, sid))
            except KeyError:
                excluded.add(sid)
    redaction = cfg.get("redaction")
    all_source_ids = {m["item_id"] for m in text_meta
                      if m["item_type"] == "source"}
    if redaction == "consented":
        # Share only sources whose active consent covers quotation/sharing.
        from . import privacy as privacy_svc

        permitted = (privacy_svc.consented_source_ids(project, purpose="quotation")
                     | privacy_svc.consented_source_ids(project, purpose="sharing"))
        excluded.update(all_source_ids - permitted)
    candidate_text_ids = (scope & all_text_ids) - excluded
    source_meta = [m for m in text_meta if m["item_type"] == "source"]
    allowed_source_ids = {
        m["item_id"] for m in source_meta if m["item_id"] in candidate_text_ids
    }
    candidate_memo_ids = {
        m["item_id"] for m in text_meta
        if m["item_type"] == "memo" and m["item_id"] in candidate_text_ids
    }
    filtered = bool(cfg["scope_ids"] or cfg["excluded_source_ids"]
                    or redaction == "consented")
    include_project = bool(cfg.get("include_project_level", False))
    consented_strict = redaction == "consented"

    # Provisional case set is needed to resolve memo links; recompute after
    # final memo filtering so source/memo/case/matrix/framework sets agree.
    cases_by_source, initial_case_ids, all_case_ids = _case_relations(
        project, allowed_source_ids, excluded)
    if consented_strict:
        # Shared cases may include non-consented participants: hide them in
        # extracts/descriptors too, not only in the cases block.
        cases_by_source = {}
        initial_case_ids = set()
    if cfg["scope_ids"] and scope_item_ids:
        initial_case_ids.update(
            iid for iid in scope_item_ids
            if iid in all_case_ids and iid not in excluded)

    memo_links: dict[str, set[str]] = {}
    for link in project.query(
            "SELECT from_item_id, to_item_id FROM links WHERE kind = 'memo_link'"):
        memo_links.setdefault(link["from_item_id"], set()).add(link["to_item_id"])
        memo_links.setdefault(link["to_item_id"], set()).add(link["from_item_id"])

    memo_provenance: dict[str, set[str]] = {}
    memo_stale_names: set[str] = set()
    current_source_names = {
        m["item_id"]: m["name"] for m in text_meta
        if m["item_type"] == "source"}
    for mid in candidate_memo_ids:
        row = project.query_one(
            "SELECT s.metadata FROM sources s WHERE s.item_id = ?", (mid,))
        if row is None:
            continue
        try:
            meta = json.loads(row["metadata"] or "{}")
        except (TypeError, ValueError):
            meta = None
        if isinstance(meta, dict) and meta.get("origin") == "ai_chat":
            raw_ids = meta.get("source_ids")
            if isinstance(raw_ids, list):
                prov = {sid for sid in raw_ids
                        if isinstance(sid, str) and sid}
                if prov:
                    memo_provenance[mid] = prov
            raw_names = meta.get("source_names")
            if isinstance(raw_names, dict):
                for nsid, old_name in raw_names.items():
                    if not isinstance(nsid, str) or not isinstance(old_name, str):
                        continue
                    if current_source_names.get(nsid) != old_name:
                        memo_stale_names.add(mid)
                        break

    allowed_memo_ids: set[str] = set()
    endpoints = allowed_source_ids | initial_case_ids
    for mid in candidate_memo_ids:
        linked = memo_links.get(mid, set()) | memo_provenance.get(mid, set())
        if consented_strict:
            if mid in memo_stale_names:
                # A source renamed after this rendered memo was saved would
                # retain its former name in the snapshot; drop it.
                continue
            # Consented shares only include memos whose entire linked provenance
            # is consented sources: mixed, case-linked or unlinked memos are
            # ambiguous and dropped.  Memos nested under a non-consented
            # source/memo/case ancestor are dropped too.
            if not linked or not linked <= allowed_source_ids:
                continue
            cur = project.query_one(
                "SELECT parent_id FROM items WHERE id = ?", (mid,))
            ancestor_ok = True
            seen_anc: set[str] = set()
            while cur is not None and cur["parent_id"] and cur["parent_id"] not in seen_anc:
                pid = cur["parent_id"]
                seen_anc.add(pid)
                prow = project.query_one(
                    "SELECT id, type, parent_id FROM items WHERE id = ?", (pid,))
                if prow is None:
                    break
                if prow["type"] in ("source", "memo", "case") \
                        and pid not in allowed_source_ids:
                    ancestor_ok = False
                    break
                cur = prow
            if ancestor_ok:
                # A relationship link (e.g. to a case) with any non-consented
                # endpoint also makes the memo ambiguous for consented shares.
                related = project.query(
                    "SELECT from_item_id, to_item_id FROM links "
                    "WHERE kind != 'memo_link' AND (from_item_id = ? OR to_item_id = ?)",
                    (mid, mid))
                for link in related:
                    other = (link["to_item_id"] if link["from_item_id"] == mid
                             else link["from_item_id"])
                    if other not in allowed_source_ids:
                        ancestor_ok = False
                        break
                # Explicit case bindings are legacy-equivalent for consent:
                # a memo attached to a case (whose case may belong to another
                # participant) is ambiguous unless that case is allowed.
                if ancestor_ok:
                    for row in project.query(
                            "SELECT case_id FROM case_source_links "
                            "WHERE source_id = ?", (mid,)):
                        if row["case_id"] not in allowed_source_ids:
                            ancestor_ok = False
                            break
            if not ancestor_ok:
                continue
            allowed_memo_ids.add(mid)
            continue
        related_denied = False
        if filtered and not consented_strict:
            related = project.query(
                "SELECT from_item_id, to_item_id FROM links "
                "WHERE kind != 'memo_link' AND (from_item_id = ? OR to_item_id = ?)",
                (mid, mid))
            for rlink in related:
                other = (rlink["to_item_id"] if rlink["from_item_id"] == mid
                         else rlink["from_item_id"])
                if other in excluded or (
                        other in all_source_ids
                        and other not in allowed_source_ids):
                    related_denied = True
                    break
        if not filtered:
            allowed_memo_ids.add(mid)
        elif related_denied:
            continue
        elif linked:
            # A filtered share must not keep a memo whose provenance includes
            # an excluded or out-of-scope source: its rendered snapshot may
            # still contain that source's text.  Deleted provenance IDs are
            # denied too (they are no longer in the live source set).
            denied_linked = {
                sid for sid in linked
                if sid in excluded or (
                    sid in all_source_ids and sid not in allowed_source_ids)}
            prov_denied = any(
                sid not in allowed_source_ids
                for sid in memo_provenance.get(mid, set()))
            if ((linked & endpoints) and not denied_linked
                    and not prov_denied):
                allowed_memo_ids.add(mid)
        elif cfg["scope_ids"] or include_project:
            allowed_memo_ids.add(mid)

    allowed_text_ids = allowed_source_ids | allowed_memo_ids
    cases_by_source, allowed_case_ids, all_case_ids = _case_relations(
        project, allowed_text_ids, excluded)
    if cfg["scope_ids"]:
        for sid in cfg["scope_ids"]:
            try:
                for iid in items_svc.subtree_ids(project, sid):
                    if iid in all_case_ids and iid not in excluded:
                        allowed_case_ids.add(iid)
            except KeyError:
                continue
    if case_scope_item_ids and not include_project:
        allowed_case_ids = allowed_case_ids & case_scope_item_ids
    excluded_case_ids = excluded & all_case_ids
    if consented_strict:
        # Cases may mix consented and non-consented sources: omit them (and
        # case-level derived blocks) from consented shares.
        cases_by_source = {}
        excluded_case_ids = set(all_case_ids)
        allowed_case_ids = set()
        dropped_case_ids = set(all_case_ids)
    elif filtered and not include_project:
        dropped_case_ids = (all_case_ids - allowed_case_ids) | excluded_case_ids
    else:
        dropped_case_ids = excluded_case_ids
    hidden_text_ids = all_text_ids - allowed_text_ids
    dropped_ids = excluded | dropped_case_ids | hidden_text_ids
    hidden_ref_ids = excluded | dropped_case_ids
    if consented_strict:
        explicit_attachments, explicit_labels_by_source, _case_labels = \
            {}, {}, {}
    else:
        explicit_attachments, explicit_labels_by_source, _case_labels = \
            _explicit_case_attachments(
                project, allowed_case_ids, excluded_case_ids)
    source_rows = [m for m in source_meta if m["item_id"] in allowed_source_ids]

    need_extracts = ("extracts" in needed
                     or cfg.get("dataset") == "extracts")
    need_codebook = ("codebook" in needed or "code_by_document" in needed
                     or cfg.get("dataset") == "codebook")
    need_code_by_doc = "code_by_document" in needed
    need_any_refs = need_extracts or need_codebook
    extracts: list[dict[str, Any]] = []
    extract_source_ids: dict[str, str] = {}
    codebook: list[dict[str, Any]] = []
    code_by_document: dict[str, Any] = {"columns": [], "rows": []}
    refs_by_source: dict[str, int] = {}
    ref_ids_by_source: dict[str, set] = {}
    if need_any_refs:
        refs_by_code: dict[str, list[dict[str, Any]]] = {}
        if need_extracts:
            text_map = _fetch_text_map(project, allowed_text_ids)
            all_region_ids = [r["region_id"] for r in project.query(
                "SELECT DISTINCT region_id FROM coding_references "
                "WHERE region_id IS NOT NULL")]
            region_text: dict[str, tuple[str, str]] = {}
            for chunk in _chunks(all_region_ids):
                ph = ",".join("?" for _ in chunk)
                region_text.update({
                    r["id"]: (r["source_id"], r["text"] or "")
                    for r in project.query(
                        f"SELECT id, source_id, text FROM regions "
                        f"WHERE id IN ({ph})", chunk)})
            ref_rows = [dict(r) for r in project.query(
                """SELECT r.*, c.name AS code_name,
                          c.hierarchical_name AS code_path,
                          COALESCE(u.name, r.created_by, '') AS coder
                   FROM coding_references r
                   JOIN items c ON c.id = r.code_id
                   LEFT JOIN users u ON u.id = r.created_by
                   ORDER BY r.source_id, r.start_x, r.id""")]
            from . import ai_identity as identity_svc

            ai_sids = {row["ai_suggestion_id"] for row in ref_rows
                       if row.get("ai_suggestion_id")}
            provenance = identity_svc.confirmation_provenance(
                project, ai_sids)
            for row in ref_rows:
                sid = row.get("ai_suggestion_id")
                if sid:
                    prov = provenance.get(sid) or {}
                    row["coder"] = "AI Agent"
                    row["ai_confirmation_source"] = (
                        prov.get("source") or "unknown")
                    row["ai_confirmed_by"] = prov.get("confirmed_by")
                    row["ai_confirmed_by_name"] = (
                        prov.get("confirmed_by_name") or "")
                else:
                    row["ai_confirmation_source"] = None
                    row["ai_confirmed_by"] = None
                    row["ai_confirmed_by_name"] = ""
                source_id = row["source_id"]
                if (source_id not in allowed_text_ids
                        or row["code_id"] in hidden_ref_ids):
                    continue
                scoped_atts: list[dict[str, Any]] | None = None
                scope_case_ids_here: set[str] = set()
                if case_scope_attachments and source_id not in direct_scope_ids:
                    scoped_pairs = case_scope_attachments.get(source_id) or []
                    scoped_atts = [att for _cid, att in scoped_pairs]
                    scope_case_ids_here = {cid for cid, _att in scoped_pairs}
                    if not any(_attachment_covers_ref(att, row)
                               for att in scoped_atts):
                        continue
                    clipped_pieces = queries_svc._clip_ref_rows_by_attachments(
                        row, scoped_atts)
                    if not clipped_pieces:
                        continue
                else:
                    clipped_pieces = [row]
                seen_pieces: set[tuple] = set()
                for piece in clipped_pieces:
                    row2 = row if piece is row else {**row, **piece}
                    piece_key = (
                        row2.get("reference_id"), row2.get("start_x"),
                        row2.get("length_x"), row2.get("region_id"))
                    if piece_key in seen_pieces:
                        continue
                    seen_pieces.add(piece_key)
                    meta = meta_by_id.get(source_id, {})
                    row2["source_name"] = meta.get("name") or source_id
                    row2["source_path"] = meta.get("path") or row2["source_name"]
                    row2["source_type"] = meta.get("item_type") or "source"
                    if scoped_atts is not None:
                        # A case-scoped export only attributes the passage to
                        # the scoped case(s), never every case sharing S.
                        base_labels: list[str] = []
                        covered_labels = [
                            _case_labels.get(cid, cid)
                            for cid, attachment in
                            explicit_attachments.get(source_id, [])
                            if cid in scope_case_ids_here
                            and _attachment_covers_ref(attachment, row2)]
                    else:
                        base_labels = [
                            label for label in
                            cases_by_source.get(source_id, [])
                            if label not in
                            explicit_labels_by_source.get(source_id, set())]
                        covered_labels = []
                        for cid, attachment in explicit_attachments.get(
                                source_id, []):
                            if _attachment_covers_ref(attachment, row2):
                                covered_labels.append(_case_labels.get(cid, cid))
                    row2["case"] = "; ".join(
                        sorted(set(base_labels + covered_labels)))
                    quote = _ref_quote(row2, meta, text_map, region_text)
                    if redact_text is not None and redaction != "masked":
                        # For masked exports the custom redactor runs after
                        # full-text masking inside mask_export_data.
                        quote = redact_text(quote)
                    row2["quote"] = quote
                    if need_codebook:
                        refs_by_code.setdefault(row2["code_id"], []).append(row2)
                    ref_ids_by_source.setdefault(source_id, set()).add(
                        row2["id"])
                    extract_source_ids[row2["id"]] = source_id
                    extracts.append(_extract_row(row2))
        else:
            # Codebook-only exports need counts, not source text or quotes.
            ref_rows = project.query(
                """SELECT r.id, r.code_id, r.source_id, r.ref_type, r.region_id,
                          r.start_x, r.length_x, r.start_y, r.length_y,
                          r.start_z
                   FROM coding_references r
                   JOIN items c ON c.id = r.code_id
                   ORDER BY r.source_id, r.start_x, r.id""")
            for row in ref_rows:
                row_d = dict(row)
                source_id = row["source_id"]
                if (source_id not in allowed_text_ids
                        or row["code_id"] in hidden_ref_ids):
                    continue
                pieces: list[dict[str, Any]] = [row_d]
                if case_scope_attachments and source_id not in direct_scope_ids:
                    atts = [att for _cid, att in
                            (case_scope_attachments.get(source_id) or [])]
                    if not any(_attachment_covers_ref(att, row_d)
                               for att in atts):
                        continue
                    pieces = queries_svc._clip_ref_rows_by_attachments(
                        row_d, atts)
                    if not pieces:
                        continue
                for piece in pieces:
                    refs_by_code.setdefault(
                        row["code_id"], []).append(dict(piece))
                    ref_ids_by_source.setdefault(source_id, set()).add(
                        row["id"])
        if need_any_refs:
            refs_by_source = {
                sid: len(ids) for sid, ids in ref_ids_by_source.items()}

        if need_codebook:
            source_lens = {
                r["item_id"]: len(r["plain_text"] or "")
                for r in project.query(
                    "SELECT item_id, plain_text FROM sources")}
            codes = [dict(r) for r in project.query(
                "SELECT id, name, hierarchical_name FROM items WHERE type = 'code' "
                "ORDER BY hierarchical_name, id")]
            for code in codes:
                if code["id"] in hidden_ref_ids:
                    continue
                mine = refs_by_code.get(code["id"], [])
                coded_chars = 0
                for r in mine:
                    if ((r.get("ref_type") or "coding") != "coding"
                            or r.get("region_id") is not None
                            or int(r.get("start_y") or 0) != 0
                            or int(r.get("length_y") or 0) != 0
                            or int(r.get("start_z") or 0) != 0):
                        continue
                    length = int(r.get("length_x") or 0)
                    start = int(r.get("start_x") or 0)
                    text_len = source_lens.get(r.get("source_id"), 0)
                    if (0 <= start < text_len and length > 0
                            and start + length <= text_len):
                        coded_chars += length
                def _ref_key(r: dict[str, Any]) -> tuple:
                    if r.get("id"):
                        return ("id", str(r["id"]))
                    return ("coords", r.get("source_id"), r.get("start_x"),
                            r.get("length_x"), r.get("start_y"),
                            r.get("region_id"))
                codebook.append({
                    "id": code["id"], "name": code["name"],
                    "path": code["hierarchical_name"] or code["name"],
                    "references": len({_ref_key(r) for r in mine}),
                    "sources": len({r["source_id"] for r in mine}),
                    "coded_chars": coded_chars,
                })
            if need_code_by_doc:
                # Document counts must use the same scoped/clipped reference
                # set as the codebook (out-of-scope evidence is excluded).
                cells_by_code: dict[str, list[int]] = {}
                for code in codebook:
                    mine = refs_by_code.get(code["id"], [])
                    per_source: dict[str, set] = {}
                    for r in mine:
                        per_source.setdefault(r["source_id"], set()).add(
                            _ref_key(r))
                    cells_by_code[code["id"]] = [
                        len(per_source.get(s["item_id"], set()))
                        for s in source_rows
                    ]
                code_by_document = {
                    "columns": [
                        {"id": s["item_id"], "name": s["name"], "path": s["path"]}
                        for s in source_rows
                    ],
                    "rows": [
                        {"id": c["id"], "name": c["name"], "path": c["path"],
                         "cells": cells_by_code.get(c["id"], [])}
                        for c in codebook
                    ],
                }

    memos: list[dict[str, Any]] = []
    need_memo_rows = "memos" in needed or cfg.get("dataset") == "memos"
    if need_memo_rows and allowed_memo_ids:
        memo_texts = _fetch_text_map(project, allowed_memo_ids)
        for row in project.query(
                """SELECT i.id, i.name, i.hierarchical_name, i.modified_at
                   FROM items i JOIN sources s ON s.item_id = i.id
                   WHERE i.type = 'memo' ORDER BY i.hierarchical_name, i.id"""):
            if row["id"] not in allowed_memo_ids:
                continue
            text = memo_texts.get(row["id"], "")
            if (case_scope_attachments
                    and row["id"] in case_scope_attachments
                    and row["id"] not in direct_scope_ids):
                atts = [att for _cid, att in
                        case_scope_attachments.get(row["id"]) or []]
                fake = {"source_id": row["id"], "region_id": None,
                        "start_y": None, "start_x": 0, "length_x": len(text)}
                pieces = queries_svc._clip_ref_rows_by_attachments(fake, atts)
                text = " ".join(
                    text[int(pc.get("start_x") or 0):
                         int(pc.get("start_x") or 0)
                         + int(pc.get("length_x") or 0)]
                    for pc in pieces)
            if redact_text is not None and redaction != "masked":
                text = redact_text(text)
            memos.append({
                "id": row["id"], "name": row["name"],
                "path": row["hierarchical_name"] or row["name"],
                "text": text, "modified_at": row["modified_at"],
            })

    cases_rows: list[dict[str, Any]] = []
    need_case_rows = ("cases" in needed or cfg.get("dataset") == "cases") \
        and not consented_strict
    if need_case_rows:
        cases_rows = _build_cases_rows(project)
        if filtered:
            cases_rows = [
                r for r in cases_rows
                if r.get("case_id") not in excluded_case_ids
                and (include_project
                     or r.get("case_id") in allowed_case_ids)
            ]

    saved_matrices: list[dict[str, Any]] = []
    hidden_matrix_ids = dropped_ids if filtered else set()
    if "matrices" in needed and not consented_strict:
        for row in matrices_svc.list_matrices(project):
            item_id = row["item_id"]
            name = row.get("name") or item_id
            path = row.get("hierarchical_name") or name
            count_type = "references"
            try:
                m = matrices_svc.get(project, item_id)
                if m is None:
                    continue
                name = m.get("name") or item_id
                path = m.get("hierarchical_name") or name
                raw_cfg = project.query_one(
                    "SELECT config FROM matrices WHERE item_id = ?", (item_id,))
                if raw_cfg is None:
                    raise ValueError("matrix row missing")
                try:
                    mcfg = json.loads(raw_cfg["config"] or "{}")
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        f"matrix config is invalid JSON: {exc}") from None
                if not isinstance(mcfg, dict):
                    raise ValueError("matrix config must be a JSON object")
                raw_count = mcfg.get("count", "references")
                if raw_count not in ("references", "sources", "characters",
                                     "cases", "items"):
                    raise ValueError(
                        f"unsupported matrix count: {raw_count!r}")
                count_type = raw_count
                if "rows" not in mcfg or "columns" not in mcfg:
                    raise ValueError(
                        "matrix is not recomputable (missing rows/columns config)")
                rdesc_raw = mcfg.get("rows")
                cdesc_raw = mcfg.get("columns")
                if not isinstance(rdesc_raw, list) or not isinstance(cdesc_raw, list):
                    raise ValueError("matrix rows/columns must be arrays")
                if any(not isinstance(d, dict) for d in rdesc_raw) or any(
                        not isinstance(d, dict) for d in cdesc_raw):
                    raise ValueError("matrix descriptors must be objects")
                if filtered:
                    rdesc = [d for d in (_matrix_desc_visible(x, hidden_matrix_ids)
                                         for x in rdesc_raw) if d is not None]
                    cdesc = [d for d in (_matrix_desc_visible(x, hidden_matrix_ids)
                                         for x in cdesc_raw) if d is not None]
                else:
                    rdesc, cdesc = rdesc_raw, cdesc_raw
                try:
                    if filtered:
                        saved_scope_ids = mcfg.get("scope_ids") or None
                        export_scope_ids = cfg.get("scope_ids") or None
                        is_crosstab = (
                            mcfg.get("kind") == "crosstab"
                            or mcfg.get("engine") in ("crosstab", "cases")
                            or m.get("matrix_type") == "crosstab")
                        effective_scope_ids = None
                        merged_restriction = None
                        if export_scope_ids and saved_scope_ids:
                            if set(export_scope_ids) == set(saved_scope_ids):
                                effective_scope_ids = export_scope_ids
                            else:
                                merged_restriction = _intersect_scope_restrictions(
                                    project, export_scope_ids, saved_scope_ids)
                        elif export_scope_ids or saved_scope_ids:
                            effective_scope_ids = (export_scope_ids
                                                   or saved_scope_ids)
                        if count_type in ("cases", "items"):
                            base_restriction = merged_restriction
                            if base_restriction is None:
                                if effective_scope_ids:
                                    base_restriction = \
                                        cases_svc.scope_restriction(
                                            project, effective_scope_ids)
                                else:
                                    base_restriction = None
                            allowed_sources = set(allowed_text_ids)
                            if base_restriction is None:
                                metric_restriction = {
                                    "unrestricted_sources": allowed_sources,
                                    "attachments": [],
                                    "all_sources": allowed_sources,
                                    "case_ids": set(),
                                }
                            else:
                                keep_sources = (set(base_restriction["all_sources"])
                                                & allowed_sources)
                                keep_cases = {
                                    cid for cid in
                                    (base_restriction.get("case_ids") or set())
                                    if cid in allowed_case_ids
                                    and cid not in excluded_case_ids}
                                metric_restriction = {
                                    "unrestricted_sources": (
                                        set(base_restriction[
                                            "unrestricted_sources"])
                                        & keep_sources),
                                    "attachments": [
                                        a for a in base_restriction[
                                            "attachments"]
                                        if a.get("source_id") in keep_sources],
                                    "all_sources": keep_sources,
                                    "case_ids": keep_cases,
                                    "case_disjoint": bool(
                                        base_restriction.get("case_disjoint")),
                                }
                            cells = cases_svc.case_metric_cells(
                                project, rdesc, cdesc,
                                restriction_override=metric_restriction)
                        elif merged_restriction is not None:
                            cells = _matrix_with_scope(
                                project, rdesc, cdesc, count_type, None,
                                hidden_matrix_ids,
                                is_crosstab=is_crosstab,
                                restriction_override=merged_restriction)
                        elif effective_scope_ids:
                            # Preserve case attachment ranges and reference
                            # identity when the export narrows a saved matrix.
                            cells = _matrix_with_scope(
                                project, rdesc, cdesc, count_type, None,
                                hidden_matrix_ids,
                                scope_ids=effective_scope_ids,
                                is_crosstab=is_crosstab)
                        else:
                            if mcfg.get("scope_ids"):
                                saved_scope = set(
                                    queries_svc.sources_for_scope(
                                        project, mcfg.get("scope_ids")))
                            else:
                                saved_scope = set(all_text_ids)
                            effective_scope = sorted(
                                saved_scope & allowed_text_ids)
                            cells = _matrix_with_scope(
                                project, rdesc, cdesc, count_type,
                                effective_scope, hidden_matrix_ids)
                    else:
                        cells = matrices_svc.rerun(project, item_id)[
                            "recomputed"].get("cells") or []
                except Exception as exc:
                    raise ValueError(
                        f"matrix recompute failed: {type(exc).__name__}: {exc}"
                    ) from exc
                row_labels = [_operand_label(project, d) for d in rdesc]
                column_labels = [_operand_label(project, d) for d in cdesc]
                saved_matrices.append({
                    "id": item_id, "name": name, "path": path,
                    "count": count_type,
                    "row_labels": row_labels,
                    "column_labels": column_labels,
                    "cells": cells,
                })
            except Exception as exc:
                saved_matrices.append({
                    "id": item_id, "name": name, "path": path,
                    "count": count_type,
                    "row_labels": [], "column_labels": [], "cells": [],
                    "error": f"matrix unavailable: {type(exc).__name__}: {exc}",
                })

    frameworks: list[dict[str, Any]] = []
    _mask_source_pseudonyms: dict[str, str] = {}
    _mask_case_tokens: dict[str, str] = {}
    _mask_text = None
    if redaction in ("masked", "consented"):
        from . import privacy as privacy_svc

        _mask_source_pseudonyms = {
            row["source_id"]: privacy_svc.mask_pseudonym(row["pseudonym"])
            for row in privacy_svc.pseudonym_map(project)}
        if redaction == "masked":
            _mask_text = privacy_svc.build_masker(project)
            _mask_case_tokens, _ = privacy_svc.case_pseudonym_map(
                project, masker=_mask_text)
    blocked_summary_keys: set[tuple[str, str]] = set()
    if filtered and "frameworks" in needed and not consented_strict:
        # A summary on an allowed row may paraphrase excluded material via a
        # source-span or reference-only anchor; hide the whole cell summary.
        for link in project.query(
                """SELECT l.row_item_id, l.col_item_id, l.source_id,
                          l.coding_reference_id,
                          r.source_id AS ref_source_id,
                          r.code_id AS ref_code_id
                   FROM framework_summary_links l
                   LEFT JOIN coding_references r
                     ON r.id = l.coding_reference_id"""):
            sid = link["source_id"]
            ref_sid = link["ref_source_id"]
            blocked = (
                (isinstance(sid, str)
                 and (sid in dropped_ids or sid not in allowed_text_ids))
                or (isinstance(ref_sid, str)
                    and (ref_sid in dropped_ids
                         or ref_sid not in allowed_text_ids))
                or (link["ref_code_id"] in hidden_ref_ids)
                or (link["coding_reference_id"] is not None
                    and ref_sid is None))
            if blocked:
                blocked_summary_keys.add(
                    (link["row_item_id"], link["col_item_id"]))
    if "frameworks" in needed and not consented_strict:
        items_meta = {r["id"]: dict(r) for r in project.query(
            "SELECT id, type, name, hierarchical_name FROM items")}
        for fw in items_svc.list_by_type(project, "framework_matrix"):
            try:
                view = framework_svc.view(project, fw["id"])
            except Exception as exc:
                frameworks.append({
                    "id": fw["id"], "name": fw["name"],
                    "path": fw.get("hierarchical_name") or fw["name"],
                    "error": f"framework unavailable: {type(exc).__name__}",
                    "row_labels": [], "column_labels": [], "cells": [],
                })
                continue
            rows = view["rows"]
            if filtered:
                kept_rows = []
                for r in rows:
                    meta = items_meta.get(r["id"], {})
                    typ = meta.get("type")
                    if r["id"] in excluded or r["id"] in dropped_ids:
                        continue
                    if typ in ("source", "memo"):
                        if r["id"] not in allowed_text_ids:
                            continue
                    elif typ == "case":
                        if r["id"] in excluded_case_ids:
                            continue
                        if not include_project and (
                                r["id"] not in allowed_case_ids
                                or r["id"] in dropped_case_ids):
                            continue
                    kept_rows.append(r)
                rows = kept_rows
            cols = [
                c for c in (view.get("columns") or [])
                if items_meta.get(c.get("id"), {}).get("type") == "code"
                and c.get("id") not in excluded
                and c.get("id") not in dropped_ids
            ]
            cells = []
            for row in rows:
                line = []
                for col in cols:
                    key = (row["id"], col["id"])
                    cell = view["cells"].get(f"{key[0]}|{key[1]}", {})
                    line.append("" if key in blocked_summary_keys
                                else (cell.get("summary") or ""))
                cells.append(line)
            frameworks.append({
                "id": view["id"], "name": view["name"],
                "path": view.get("hierarchical_name") or view.get("path") or view["name"],
                "row_labels": [
                    ((_mask_case_tokens.get(r["id"])
                      or _mask_source_pseudonyms.get(r["id"])
                      or (_mask_text(r["path"] or r["name"])
                          if _mask_text is not None else (r["path"] or r["name"])))
                     if redaction == "masked" else
                     (r["name"] if consented_strict else (r["path"] or r["name"])))
                    for r in rows],
                "column_labels": [
                    ((_mask_text(c["path"] or c["name"])
                      if _mask_text is not None else (c["path"] or c["name"]))
                     if redaction == "masked" else (c["path"] or c["name"]))
                    for c in cols],
                "cells": cells,
            })

    relationships: list[dict[str, Any]] = []
    need_relationships = "relationships" in needed or (
        filtered and "summary" in needed)
    if need_relationships:
        for row in project.query(
                """SELECT l.id, l.name, l.description, l.from_item_id,
                          l.to_item_id, l.type_item_id, a.name AS from_name,
                          b.name AS to_name, t.name AS type_name
                   FROM links l
                   JOIN items a ON a.id = l.from_item_id
                   JOIN items b ON b.id = l.to_item_id
                   LEFT JOIN items t ON t.id = l.type_item_id
                   WHERE l.kind = 'relationship'
                   ORDER BY a.hierarchical_name, b.hierarchical_name, l.id"""):
            if filtered:
                if (row["from_item_id"] in dropped_ids
                        or row["to_item_id"] in dropped_ids):
                    continue
                if consented_strict and (
                        row["from_item_id"] not in allowed_text_ids
                        or row["to_item_id"] not in allowed_text_ids):
                    continue
                if scope_item_ids is not None and (
                        row["from_item_id"] not in scope_item_ids
                        or row["to_item_id"] not in scope_item_ids):
                    continue
            relationships.append(dict(row))

    need_ai = "ai_statement" in needed
    if need_ai:
        if filtered:
            ai_statement = _scoped_ai_statement(
                project, allowed_text_ids, generated_at)
        else:
            ai_statement = dict(ai_svc.use_statement(project))
            ai_statement["generated_at"] = generated_at
    else:
        ai_statement = {
            "generated_at": generated_at, "runs": 0, "providers": [],
            "suggestions": {k: 0 for k in (
                "suggested", "confirmed", "rejected", "disputed", "stale")},
            "ungrounded": 0, "confirmed_by_human": 0,
            "confirmed_by_autonomy": 0, "human_confirmed_only": True,
        }

    cooccurrence: dict[str, Any] = {"nodes": [], "edges": []}
    relationship_graph: dict[str, Any] = {"nodes": [], "edges": []}
    need_graphs = format == "graphml" or (
        format is None and "relationships" in needed)
    if need_graphs:
        if filtered:
            cooccurrence = viz_svc.cooccurrence_graph(
                project, exact_source_ids=sorted(allowed_text_ids))
            co_edges = [
                e for e in cooccurrence.get("edges") or []
                if e["source"] not in dropped_ids
                and e["target"] not in dropped_ids]
            cooccurrence = {
                "nodes": [n for n in cooccurrence.get("nodes") or []
                          if n["id"] not in dropped_ids],
                "edges": co_edges,
            }
        else:
            cooccurrence = viz_svc.cooccurrence_graph(
                project, scope_ids=valid_scope_ids or None)
        relationship_graph = viz_svc.relationship_graph(
            project, scope_ids=valid_scope_ids or None)
        if filtered:
            rel_edges = []
            for e in relationship_graph.get("edges") or []:
                if e["source"] in dropped_ids or e["target"] in dropped_ids:
                    continue
                if consented_strict and (
                        e["source"] not in allowed_text_ids
                        or e["target"] not in allowed_text_ids):
                    continue
                if scope_item_ids is not None and (
                        e["source"] not in scope_item_ids
                        or e["target"] not in scope_item_ids):
                    continue
                rel_edges.append(e)
            kept_ids = {i for e in rel_edges
                        for i in (e["source"], e["target"])}
            relationship_graph = {
                "nodes": [n for n in relationship_graph.get("nodes") or []
                          if n["id"] in kept_ids],
                "edges": rel_edges,
            }

    # Scoped summary counts so exclusions/scopes are consistent everywhere.
    scoped_counts = dict(summary["counts"])
    ref_counts = dict(refs_by_source)
    def _scoped_ref_ok(row: dict[str, Any]) -> bool:
        sid_r = row["source_id"]
        if (case_scope_attachments and sid_r not in direct_scope_ids):
            atts = [att for _cid, att in
                    case_scope_attachments.get(sid_r) or []]
            if not any(_attachment_covers_ref(att, row) for att in atts):
                return False
        return True

    if not need_any_refs:
        ref_counts = {}
        for row in project.query(
                "SELECT code_id, source_id, region_id, ref_type, start_x, "
                "length_x, start_y, length_y, start_z "
                "FROM coding_references"):
            rd = dict(row)
            if (rd["source_id"] in allowed_text_ids
                    and rd["code_id"] not in hidden_ref_ids
                    and _scoped_ref_ok(rd)):
                sid = rd["source_id"]
                ref_counts[sid] = ref_counts.get(sid, 0) + 1
    scoped_counts["sources_coded"] = sum(
        1 for sid in allowed_source_ids if ref_counts.get(sid, 0) > 0)
    if filtered:
        scoped_counts["sources"] = len(source_rows)
        scoped_counts["sources_by_format"] = {}
        for s in source_rows:
            scoped_counts["sources_by_format"][s["format"]] = \
                scoped_counts["sources_by_format"].get(s["format"], 0) + 1
        scoped_counts["coding_references"] = sum(
            ref_counts.get(i, 0) for i in allowed_text_ids)
        if need_case_rows:
            scoped_counts["cases"] = len(
                {r.get("case_id") for r in cases_rows if r.get("case_id")})
        elif include_project:
            scoped_counts["cases"] = len(all_case_ids - excluded_case_ids)
        else:
            scoped_counts["cases"] = len(
                allowed_case_ids - excluded_case_ids)
        if need_memo_rows:
            scoped_counts["memos"] = len(memos)
        else:
            scoped_counts["memos"] = len(allowed_memo_ids)
        scoped_counts["relationships"] = len(relationships)
        visible_annotations = allowed_text_ids | allowed_case_ids
        scoped_counts["annotations"] = sum(
            1 for row in project.query("SELECT item_id FROM annotations")
            if row["item_id"] in visible_annotations)
        if "matrices" in needed:
            scoped_counts["matrices"] = len(saved_matrices)
        elif consented_strict:
            scoped_counts["matrices"] = 0
        if "frameworks" in needed:
            scoped_counts["framework_matrices"] = len(
                [f for f in frameworks if not f.get("error")])
        elif consented_strict:
            scoped_counts["framework_matrices"] = 0
    if not filtered:
        summary_codes = summary.get("codes", [])
    elif need_codebook:
        summary_codes = [
            {"id": c["id"], "name": c["name"], "path": c["path"],
             "references": c["references"]}
            for c in codebook
        ]
    else:
        filtered_code_counts: dict[str, int] = {}
        for row in project.query(
                "SELECT code_id, source_id, region_id, ref_type, start_x, "
                "length_x, start_y, length_y, start_z "
                "FROM coding_references"):
            rd = dict(row)
            if (rd["source_id"] in allowed_text_ids
                    and rd["code_id"] not in hidden_ref_ids
                    and _scoped_ref_ok(rd)):
                filtered_code_counts[rd["code_id"]] = \
                    filtered_code_counts.get(rd["code_id"], 0) + 1
        summary_codes = [
            {"id": c["id"], "name": c["name"], "path": c["path"],
             "references": filtered_code_counts.get(c["id"], 0)}
            for c in project.query(
                "SELECT id, name, hierarchical_name AS path FROM items "
                "WHERE type = 'code' ORDER BY hierarchical_name, id")
            if c["id"] not in hidden_ref_ids
        ]
    if filtered:
        scoped_counts["codes"] = len(summary_codes)
    summary_out = {
        "project": info,
        "counts": scoped_counts,
        "codes": summary_codes,
    }

    result = {
        "config": cfg,
        "format": "bundle",
        "generated_from_modified_at": generated_at,
        "project": {
            "id": info.get("id"), "title": info.get("title") or "",
            "description": info.get("description") or "",
            "created_at": info.get("created_at") or "",
            "modified_at": info.get("modified_at") or "",
        },
        "title": cfg["title"],
        "blocks": [b["type"] for b in cfg["blocks"]],
        "effective_blocks": effective_blocks,
        "counts": scoped_counts,
        "sources": [
            {"id": s["item_id"], "name": s["name"], "path": s["path"],
             "format": s["format"]}
            for s in source_rows
        ],
        "codebook": codebook,
        "extracts": extracts,
        "code_by_document": code_by_document,
        "memos": memos,
        "cases": cases_rows,
        "matrices": saved_matrices,
        "frameworks": frameworks,
        "ai_statement": ai_statement,
        "relationships": relationships,
        "graphs": {
            "cooccurrence": cooccurrence,
            "relationships": relationship_graph,
        },
        "summary": summary_out,
    }
    if consented_strict:
        # Project descriptions are free text and may name participants whose
        # consent was not granted; never carry it into consented exports.
        result["project"]["description"] = ""
        if isinstance(result.get("summary"), dict):
            summary_project = result["summary"].get("project")
            if isinstance(summary_project, dict):
                summary_project["description"] = ""
        # Never disclose ancestor hierarchy (folders/cases/parent sources) in
        # consented shares; export only leaf names.
        for src in result.get("sources") or []:
            src["path"] = src["name"]
        for extract in result.get("extracts") or []:
            extract["source_path"] = extract["source_name"]
            extract["code_path"] = extract["code_name"]
        for col in (result.get("code_by_document") or {}).get("columns") or []:
            col["path"] = col["name"]
        for row in (result.get("code_by_document") or {}).get("rows") or []:
            row["path"] = row["name"]
        for item in result.get("codebook") or []:
            item["path"] = item["name"]
        for item in (result.get("summary") or {}).get("codes") or []:
            item["path"] = item["name"]
        for memo in result.get("memos") or []:
            memo["path"] = memo["name"]
        for graph_name in ("cooccurrence", "relationships"):
            graph = (result.get("graphs") or {}).get(graph_name) or {}
            for node in graph.get("nodes") or []:
                node["path"] = node.get("label") or ""
    if redaction == "masked":
        from . import privacy as privacy_svc

        result = privacy_svc.mask_export_data(
            project, result, extract_source_ids=extract_source_ids,
            recompute_quotes=True, quote_redactor=redact_text)
    from . import privacy as privacy_svc
    registry = privacy_svc._registry_names(project)
    counts: dict[str, int] = {}

    def _scan_obj(value: Any) -> None:
        if isinstance(value, str):
            if not value:
                return
            for finding in privacy_svc._scan_text(value, registry):
                k = finding["kind"]
                counts[k] = counts.get(k, 0) + 1
        elif isinstance(value, (dict, list)):
            iterable = value.values() if isinstance(value, dict) else value
            for v in iterable:
                _scan_obj(v)

    visible_keys = {
        "sources", "codebook", "extracts", "code_by_document", "memos",
        "cases", "matrices", "frameworks", "relationships", "graphs",
        "project", "title", "ai_statement", "codebook", "summary",
    }
    for key in visible_keys:
        if key in result:
            _scan_obj(result[key])
    total = sum(counts.values())
    # An unlinked memo is a memo with no memo_link to any surviving item.
    unlinked_memos = 0
    for row in project.query("SELECT id FROM items WHERE type = 'memo'"):
        mid = row["id"]
        linked = project.query_one(
            "SELECT 1 FROM links WHERE kind = 'memo_link' "
            "AND (from_item_id = ? OR to_item_id = ?) LIMIT 1", (mid, mid))
        if linked is None:
            unlinked_memos += 1
    preflight = {
        "total": total,
        "counts": counts,
        "includes_unlinked": unlinked_memos > 0,
        "unlinked_memos": unlinked_memos,
        "redaction": redaction or "none",
    }
    warnings: list[str] = []
    if redaction in (None, "none") and total:
        warnings.append(
            f"PII preflight found {total} potential finding(s) in this "
            "unredacted export/share")
    elif redaction == "consented":
        warnings.append(
            "consented export/share retains identifiable text for consented "
            "sources and is not anonymised")
        if total:
            warnings.append(
                f"PII preflight found {total} potential finding(s) after "
                "consented filtering")
    elif redaction == "masked" and total:
        warnings.append(
            f"masked export/share still has {total} potential PII finding(s); "
            "review before sharing")
    result["pii_preflight"] = preflight
    result["warnings"] = warnings
    return result


# -- tabular helpers ------------------------------------------------------

def _extract_rows(data: dict[str, Any]) -> list[list[Any]]:
    return [[
        e["reference_id"], e["source_type"], e["source_name"],
        e["source_path"], e["case"], e["code_name"], e["code_path"],
        e["ref_type"], e["region_id"] or "", e["start_x"], e["length_x"],
        "" if e.get("start_y") is None else e["start_y"],
        "" if e.get("length_y") is None else e["length_y"],
        "" if e.get("start_z") is None else e["start_z"],
        e["coder"], "true" if e["ai_assisted"] else "false", e["quote"],
        e.get("ai_confirmation_source") or "",
        e.get("ai_confirmed_by_name") or "",
    ] for e in data["extracts"]]


def _codebook_headers() -> list[str]:
    return ["Code ID", "Code", "Path", "References", "Sources",
            "Coded Characters"]


def _codebook_rows(data: dict[str, Any]) -> list[list[Any]]:
    return [[c["id"], c["name"], c["path"], c["references"], c["sources"],
             c["coded_chars"]] for c in data["codebook"]]


def _summary_rows(data: dict[str, Any]) -> list[list[Any]]:
    rows: list[list[Any]] = [
        ["Metric", "Value"],
        ["Project", data["title"]],
        ["Description", data["project"].get("description") or ""],
        ["Created", data["project"].get("created_at") or ""],
        ["Modified", data["project"].get("modified_at") or ""],
    ]
    labels = [
        ("sources", "Sources"), ("sources_coded", "Sources coded"),
        ("codes", "Codes"), ("coding_references", "Coding references"),
        ("cases", "Cases"), ("memos", "Memos"),
        ("classifications", "Classifications"),
        ("attributes", "Attributes"), ("relationships", "Relationships"),
        ("sets", "Sets"), ("queries", "Queries"), ("matrices", "Matrices"),
        ("framework_matrices", "Framework matrices"),
        ("annotations", "Annotations"),
    ]
    for key, label in labels:
        rows.append([label, data["counts"].get(key, 0)])
    for fmt, n in sorted((data["counts"].get("sources_by_format") or {}).items()):
        rows.append([f"Source format: {fmt}", n])
    return rows


def _memo_headers() -> list[str]:
    return ["ID", "Name", "Path", "Text", "Modified"]


def _memo_rows(data: dict[str, Any]) -> list[list[Any]]:
    return [[m["id"], m["name"], m["path"], m["text"], m["modified_at"]]
            for m in data["memos"]]


def _case_headers() -> list[str]:
    return ["Item Type", "Case", "Case Path", "Classification", "Attribute",
            "Data Type", "Value"]


def _case_rows(data: dict[str, Any]) -> list[list[Any]]:
    return [[c["item_type"], c["case_name"], c["case_path"],
             c["classification"], c["attribute"], c["data_type"], c["value"]]
            for c in data["cases"]]


def _ai_statement_rows(data: dict[str, Any]) -> list[list[Any]]:
    stmt = data["ai_statement"]
    counts = stmt.get("suggestions") or {}
    rows: list[list[Any]] = [
        ["Metric", "Value"],
        ["Runs", stmt.get("runs", 0)],
        ["Provider chat turns", stmt.get("provider_chat_turns", 0)],
        ["Provider chat prompt tokens",
         stmt.get("provider_chat_prompt_tokens", 0)],
        ["Provider chat completion tokens",
         stmt.get("provider_chat_completion_tokens", 0)],
        ["Provider chat cost USD", stmt.get("provider_chat_cost_usd", 0.0)],
        ["Suggested", counts.get("suggested", 0)],
        ["Confirmed", counts.get("confirmed", 0)],
        ["Active AI coding references",
         stmt.get("active_confirmed_references", counts.get("confirmed", 0))],
        ["Disputed", counts.get("disputed", 0)],
        ["Rejected", counts.get("rejected", 0)],
        ["Stale", counts.get("stale", 0)],
        ["Ungrounded", stmt.get("ungrounded", 0)],
        ["Confirmed by human", stmt.get("confirmed_by_human", 0)],
        ["Confirmed by autonomy policy",
         stmt.get("confirmed_by_autonomy", 0)],
        ["Human confirmed only", stmt.get("human_confirmed_only", True)],
    ]
    for p in stmt.get("providers") or []:
        label = f"{p.get('provider')}/{p.get('model')}"
        rows.append([f"Provider: {label}", p.get("runs", 0)])
        if p.get("chat_turns"):
            rows.append([f"Provider chat: {label}", p.get("chat_turns", 0)])
        if p.get("prompt_tokens") or p.get("completion_tokens"):
            rows.append([f"Provider tokens: {label}",
                         f"{p.get('prompt_tokens', 0)} prompt / "
                         f"{p.get('completion_tokens', 0)} completion"])
        if p.get("cost_usd"):
            rows.append([f"Provider cost: {label}",
                         f"${float(p.get('cost_usd') or 0):.4f}"])
    return rows


def _code_doc_rows(data: dict[str, Any]) -> tuple[list[str], list[list[Any]]]:
    mat = data["code_by_document"]
    headers = ["Code"] + [c["path"] or c["name"] for c in mat["columns"]]
    rows = []
    for row in mat["rows"]:
        rows.append([row["path"] or row["name"]] + list(row["cells"]))
    return headers, rows


# -- CSV/TSV --------------------------------------------------------------

def _render_delimited(data: dict[str, Any], delimiter: str) -> bytes:
    dataset = (data["config"].get("dataset") or "extracts")
    if dataset == "codebook":
        headers, rows = _codebook_headers(), _codebook_rows(data)
    elif dataset == "cases":
        headers, rows = _case_headers(), _case_rows(data)
    elif dataset == "memos":
        headers, rows = _memo_headers(), _memo_rows(data)
    else:
        headers, rows = _extract_headers(), _extract_rows(data)
    out = io.StringIO(newline="")
    writer = csv.writer(out, delimiter=delimiter, lineterminator="\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow([_safe_cell(_normalize_cell(v)) for v in row])
    return out.getvalue().encode("utf-8")


# -- Markdown -------------------------------------------------------------

def _md_inline(value: Any) -> str:
    """Escape raw HTML/Markdown and preserve line breaks inside table cells."""
    text = _clean(_normalize_cell(value))
    text = text.replace("\\", "\\\\")
    for ch in ("*", "_", "`", "[", "]"):
        text = text.replace(ch, "\\" + ch)
    text = (text.replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;"))
    text = text.replace("|", "\\|")
    return (text.replace("\r\n", "<br>").replace("\r", "<br>")
                .replace("\n", "<br>"))


def _md_cell(value: Any) -> str:
    return _md_inline(value)


def _md_heading(value: Any) -> str:
    return _md_inline(value).replace("&#13;", " ")


def _md_table(headers: list[str], rows: list[list[Any]]) -> str:
    lines = ["| " + " | ".join(_md_cell(h) for h in headers) + " |",
             "| " + " | ".join("---" for _ in headers) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(_md_cell(v) for v in row) + " |")
    return "\n".join(lines)


_BLOCK_TITLES = {
    "summary": "Project Summary",
    "codebook": "Codebook",
    "extracts": "Extracts",
    "code_by_document": "Code x Document",
    "memos": "Memos",
    "cases": "Cases & Attributes",
    "matrices": "Saved Matrices",
    "frameworks": "Framework Matrices",
    "ai_statement": "AI Use Statement",
    "relationships": "Relationships",
}


def _block_heading(spec: dict[str, Any], default: str | None = None) -> str:
    return spec.get("title") or default or _BLOCK_TITLES.get(spec.get("type"), str(spec.get("type")))


def _render_markdown(data: dict[str, Any]) -> bytes:
    lines = [f"# {_md_heading(data['title'])}", ""]
    if data["project"].get("description"):
        lines += [_md_heading(data["project"]["description"]), ""]
    lines += [f"_Exported from project snapshot: {data['project'].get('modified_at', '')}_", ""]
    for spec in data["config"]["blocks"]:
        kind = spec["type"]
        if kind == "summary":
            lines += [f"## {_md_heading(_block_heading(spec, 'Project Summary'))}", ""]
            lines.append(_md_table(["Metric", "Value"], _summary_rows(data)[1:]))
            lines.append("")
        elif kind == "codebook":
            lines += [f"## {_md_heading(_block_heading(spec, 'Codebook'))}", ""]
            lines.append(_md_table(_codebook_headers(), _codebook_rows(data)))
            lines.append("")
        elif kind == "extracts":
            lines += [f"## {_md_heading(_block_heading(spec, 'Extracts'))}", ""]
            lines.append(_md_table(_extract_headers(), _extract_rows(data)))
            lines.append("")
        elif kind == "code_by_document":
            headers, rows = _code_doc_rows(data)
            lines += [f"## {_md_heading(_block_heading(spec, 'Code x Document'))}", ""]
            lines.append(_md_table(headers, rows))
            lines.append("")
        elif kind == "memos":
            lines += [f"## {_md_heading(_block_heading(spec, 'Memos'))}", ""]
            if data["memos"]:
                lines.append(_md_table(_memo_headers(), _memo_rows(data)))
            else:
                lines.append("_No memos._")
            lines.append("")
        elif kind == "cases":
            lines += [f"## {_md_heading(_block_heading(spec, 'Cases & Attributes'))}", ""]
            if data["cases"]:
                lines.append(_md_table(_case_headers(), _case_rows(data)))
            else:
                lines.append("_No cases._")
            lines.append("")
        elif kind == "matrices":
            lines += [f"## {_md_heading(_block_heading(spec, 'Saved Matrices'))}", ""]
            if not data["matrices"]:
                lines.append("_No saved matrices._")
            for matrix in data["matrices"]:
                lines += [f"### {_md_heading(matrix['name'])} ({_md_heading(matrix['count'])})", ""]
                if matrix.get("error"):
                    lines.append(f"_{_md_heading(matrix['error'])}_")
                else:
                    lines.append(_md_table(
                        [""] + matrix["column_labels"],
                        [[rl] + list(cells) for rl, cells in zip(
                            matrix["row_labels"], matrix["cells"])]))
                lines.append("")
        elif kind == "frameworks":
            lines += [f"## {_md_heading(_block_heading(spec, 'Framework Matrices'))}", ""]
            if not data["frameworks"]:
                lines.append("_No framework matrices._")
            for fw in data["frameworks"]:
                lines += [f"### {_md_heading(fw['name'])}", ""]
                if fw.get("error"):
                    lines.append(f"_{_md_heading(fw['error'])}_")
                else:
                    lines.append(_md_table(
                        [""] + fw["column_labels"],
                        [[rl] + list(cells) for rl, cells in zip(
                            fw["row_labels"], fw["cells"])]))
                lines.append("")
        elif kind == "ai_statement":
            lines += [f"## {_md_heading(_block_heading(spec, 'AI Use Statement'))}", ""]
            lines.append(_md_table(["Metric", "Value"],
                                   _ai_statement_rows(data)[1:]))
            narrative = _statement_narrative(data).strip()
            if narrative:
                lines += ["", "### Draft narrative", "", narrative]
            lines.append("")
        elif kind == "relationships":
            lines += [f"## {_md_heading(_block_heading(spec, 'Relationships'))}", ""]
            if data["relationships"]:
                lines.append(_md_table(
                    ["From", "To", "Type", "Name", "Description"],
                    [[r["from_name"], r["to_name"], r["type_name"] or "",
                      r["name"], r["description"]]
                     for r in data["relationships"]]))
            else:
                lines.append("_No relationships._")
            lines.append("")
    return ("\n".join(lines).rstrip() + "\n").encode("utf-8")


# -- PDF ------------------------------------------------------------------

def _pdf_cell(value: Any) -> str:
    return _clean(_normalize_cell(value))


def _pdf_table(headers: list[str], rows: list[list[Any]],
               *, widths: list[float] | None = None,
               font_size: float = 7.5) -> dict[str, Any]:
    block: dict[str, Any] = {
        "type": "table",
        "headers": [str(h) for h in headers],
        "rows": [[_pdf_cell(v) for v in row] for row in rows],
        "font_size": font_size,
    }
    if widths:
        block["widths"] = widths
    return block


def _pdf_matrix_blocks(headers: list[str], rows: list[list[Any]]) -> list[dict[str, Any]]:
    """Render a matrix as a table when narrow, else transposed row blocks.

    Very wide/huge-label matrices become unreadable and overflow page frames
    in a fixed-width PDF table; each row is then shown as a two-column
    label/value table with chunked continuation rows.
    """
    from . import pdf as pdf_svc

    rendered_headers = [pdf_svc.display_text(h) for h in headers]
    narrow = (len(headers) <= 8
              and all(len(h) <= 80 and "\n" not in h
                      for h in rendered_headers))
    if narrow:
        cols = max(1, len(headers))
        widths = ([0.34] + [0.66 / max(1, cols - 1)] * (cols - 1)
                  if cols > 1 else [1.0])
        return [_pdf_table(headers, rows, widths=widths, font_size=7.0)]
    blocks: list[dict[str, Any]] = []
    for row in rows:
        label = _pdf_cell(row[0]) if row else ""
        blocks.append({"type": "heading3", "text": label or "(row)"})
        pairs = []
        for idx in range(1, len(headers)):
            value = row[idx] if idx < len(row) else ""
            pairs.append([_pdf_cell(headers[idx]), _pdf_cell(value)])
        if pairs:
            blocks.append(_pdf_table(["Column", "Value"], pairs,
                                     widths=[0.58, 0.42], font_size=7.0))
    return blocks


def _render_pdf(data: dict[str, Any]) -> bytes:
    from . import pdf as pdf_svc

    blocks: list[dict[str, Any]] = []
    subtitle_parts = []
    if data["project"].get("description"):
        subtitle_parts.append(_clean(data["project"]["description"]))
    subtitle_parts.append(
        "Exported from project snapshot: "
        + _clean(data["project"].get("modified_at", "")))
    for spec in data["config"]["blocks"]:
        kind = spec["type"]
        if kind == "summary":
            blocks.append({"type": "heading2",
                           "text": _block_heading(spec, "Project Summary")})
            blocks.append(_pdf_table(
                ["Metric", "Value"], _summary_rows(data)[1:],
                widths=[0.32, 0.68], font_size=8))
        elif kind == "codebook":
            blocks.append({"type": "heading2",
                           "text": _block_heading(spec, "Codebook")})
            rows = _codebook_rows(data)
            if rows:
                blocks.append(_pdf_table(
                    _codebook_headers(), rows, font_size=7.2,
                    widths=[0.24, 0.16, 0.30, 0.1, 0.1, 0.1]))
            else:
                blocks.append({"type": "paragraph", "text": "No codes."})
        elif kind == "extracts":
            blocks.append({"type": "heading2",
                           "text": _block_heading(spec, "Extracts")})
            if not data["extracts"]:
                blocks.append({"type": "paragraph", "text": "No extracts."})
            for idx, e in enumerate(data["extracts"], start=1):
                label = (f"{idx}. {_pdf_cell(e.get('source_name'))} · "
                         f"{_pdf_cell(e.get('code_name'))} · "
                         f"{_pdf_cell(e.get('coder'))}")
                meta_bits = []
                if e.get("source_path"):
                    meta_bits.append(_pdf_cell(e["source_path"]))
                if e.get("region_id"):
                    meta_bits.append(f"region {_pdf_cell(e['region_id'])}")
                start = e.get("start_x", "")
                length = e.get("length_x", "")
                coords = f"start {start}, length {length}"
                for key, axis_name in (("start_y", "y"),
                                       ("length_y", "length_y"),
                                       ("start_z", "z")):
                    if e.get(key) is not None:
                        coords += f", {axis_name} {_pdf_cell(e[key])}"
                meta_bits.append(coords)
                if e.get("ai_assisted"):
                    confirmation = "AI-assisted"
                    source = e.get("ai_confirmation_source")
                    if source:
                        confirmation += f" ({_pdf_cell(source)})"
                    by = e.get("ai_confirmed_by_name")
                    if by:
                        confirmation += f" by {_pdf_cell(by)}"
                    meta_bits.append(confirmation)
                blocks.append({"type": "label", "text": label})
                blocks.append({"type": "meta", "text": " · ".join(meta_bits)})
                quote = _pdf_cell(e.get("quote") or "")
                if quote.strip():
                    blocks.append({"type": "paragraph", "text": quote})
        elif kind == "code_by_document":
            headers, rows = _code_doc_rows(data)
            blocks.append({"type": "heading2",
                           "text": _block_heading(spec, "Code x Document")})
            if rows:
                blocks.extend(_pdf_matrix_blocks(headers, rows))
            else:
                blocks.append({"type": "paragraph", "text": "No coding data."})
        elif kind == "memos":
            blocks.append({"type": "heading2",
                           "text": _block_heading(spec, "Memos")})
            if not data["memos"]:
                blocks.append({"type": "paragraph", "text": "No memos."})
            for memo in data["memos"]:
                blocks.append({"type": "heading3",
                               "text": _pdf_cell(memo["name"])})
                meta = _pdf_cell(memo.get("path") or "")
                if memo.get("modified_at"):
                    meta += f" · {_pdf_cell(memo['modified_at'])}"
                blocks.append({"type": "meta", "text": meta})
                blocks.append({"type": "paragraph",
                               "text": _pdf_cell(memo.get("text") or "")})
        elif kind == "cases":
            blocks.append({"type": "heading2",
                           "text": _block_heading(spec, "Cases & Attributes")})
            if data["cases"]:
                blocks.append(_pdf_table(
                    _case_headers(), _case_rows(data), font_size=7.0,
                    widths=[0.12, 0.15, 0.23, 0.16, 0.14, 0.1, 0.1]))
            else:
                blocks.append({"type": "paragraph", "text": "No cases."})
        elif kind == "matrices":
            blocks.append({"type": "heading2",
                           "text": _block_heading(spec, "Saved Matrices")})
            if not data["matrices"]:
                blocks.append({"type": "paragraph", "text": "No saved matrices."})
            for matrix in data["matrices"]:
                blocks.append({
                    "type": "heading3",
                    "text": f"{_pdf_cell(matrix['name'])} ({_pdf_cell(matrix['count'])})"})
                if matrix.get("error"):
                    blocks.append({"type": "paragraph",
                                   "text": _pdf_cell(matrix["error"])})
                else:
                    rows = [[rl] + list(cells) for rl, cells in zip(
                        matrix["row_labels"], matrix["cells"])]
                    blocks.extend(_pdf_matrix_blocks(
                        [""] + matrix["column_labels"], rows))
        elif kind == "frameworks":
            blocks.append({"type": "heading2",
                           "text": _block_heading(spec, "Framework Matrices")})
            if not data["frameworks"]:
                blocks.append({"type": "paragraph",
                               "text": "No framework matrices."})
            for fw in data["frameworks"]:
                blocks.append({"type": "heading3",
                               "text": _pdf_cell(fw["name"])})
                if fw.get("error"):
                    blocks.append({"type": "paragraph",
                                   "text": _pdf_cell(fw["error"])})
                else:
                    rows = [[rl] + list(cells) for rl, cells in zip(
                        fw["row_labels"], fw["cells"])]
                    blocks.extend(_pdf_matrix_blocks(
                        [""] + fw["column_labels"], rows))
        elif kind == "ai_statement":
            blocks.append({"type": "heading2",
                           "text": _block_heading(spec, "AI Use Statement")})
            blocks.append(_pdf_table(
                ["Metric", "Value"], _ai_statement_rows(data)[1:],
                widths=[0.55, 0.45], font_size=8))
            narrative = _statement_narrative(data).strip()
            if narrative:
                blocks.append({"type": "heading3", "text": "Draft narrative"})
                blocks.append({"type": "paragraph",
                               "text": _pdf_cell(narrative)})
        elif kind == "relationships":
            blocks.append({"type": "heading2",
                           "text": _block_heading(spec, "Relationships")})
            if data["relationships"]:
                rows = [[r["from_name"], r["to_name"], r["type_name"] or "",
                         r["name"], r["description"]]
                        for r in data["relationships"]]
                blocks.append(_pdf_table(
                    ["From", "To", "Type", "Name", "Description"], rows,
                    font_size=7.0, widths=[0.18, 0.18, 0.14, 0.18, 0.32]))
            else:
                blocks.append({"type": "paragraph",
                               "text": "No relationships."})
    return pdf_svc.render_pdf(
        title=_clean(data["title"]), subtitle=" · ".join(subtitle_parts),
        blocks=blocks)


# -- HTML -----------------------------------------------------------------

def _html_table(headers: list[str], rows: list[list[Any]]) -> str:
    head = "".join(
        f"<th>{_xml_escape(_normalize_cell(h))}</th>" for h in headers)
    body = "".join(
        "<tr>" + "".join(
            f"<td>{_xml_escape(_normalize_cell(v))}</td>" for v in row)
        + "</tr>"
        for row in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _render_html(data: dict[str, Any]) -> bytes:
    title = _clean(data["title"])
    sections: list[str] = []
    for spec in data["config"]["blocks"]:
        kind = spec["type"]
        if kind == "summary":
            sections.append(
                f"<section><h2>{_xml_escape(_block_heading(spec, 'Project Summary'))}</h2>"
                + _html_table(["Metric", "Value"], _summary_rows(data)[1:])
                + "</section>")
        elif kind == "codebook":
            sections.append(
                f"<section><h2>{_xml_escape(_block_heading(spec, 'Codebook'))}</h2>"
                + _html_table(_codebook_headers(), _codebook_rows(data))
                + "</section>")
        elif kind == "extracts":
            sections.append(
                f"<section><h2>{_xml_escape(_block_heading(spec, 'Extracts'))}</h2>"
                + _html_table(_extract_headers(), _extract_rows(data))
                + "</section>")
        elif kind == "code_by_document":
            headers, rows = _code_doc_rows(data)
            sections.append(
                f"<section><h2>{_xml_escape(_block_heading(spec, 'Code x Document'))}</h2>"
                + _html_table(headers, rows) + "</section>")
        elif kind == "memos":
            content = _html_table(_memo_headers(), _memo_rows(data)) \
                if data["memos"] else "<p><em>No memos.</em></p>"
            sections.append(
                f"<section><h2>{_xml_escape(_block_heading(spec, 'Memos'))}</h2>"
                + content + "</section>")
        elif kind == "cases":
            content = _html_table(_case_headers(), _case_rows(data)) \
                if data["cases"] else "<p><em>No cases.</em></p>"
            sections.append(
                f"<section><h2>{_xml_escape(_block_heading(spec, 'Cases & Attributes'))}</h2>"
                + content + "</section>")
        elif kind == "matrices":
            parts = []
            for matrix in data["matrices"]:
                rows = [[rl] + list(cells) for rl, cells in zip(
                    matrix["row_labels"], matrix["cells"])]
                if matrix.get("error"):
                    body_html = f"<p><em>{_xml_escape(matrix['error'])}</em></p>"
                else:
                    body_html = _html_table(
                        [""] + matrix["column_labels"], rows)
                parts.append(
                    f"<h3>{_xml_escape(matrix['name'])} ({_xml_escape(matrix['count'])})</h3>"
                    + body_html)
            body = "".join(parts) or "<p><em>No saved matrices.</em></p>"
            sections.append(
                f"<section><h2>{_xml_escape(_block_heading(spec, 'Saved Matrices'))}</h2>"
                + body + "</section>")
        elif kind == "frameworks":
            parts = []
            for fw in data["frameworks"]:
                if fw.get("error"):
                    parts.append(
                        f"<h3>{_xml_escape(fw['name'])}</h3>"
                        f"<p><em>{_xml_escape(fw['error'])}</em></p>")
                    continue
                rows = [[rl] + list(cells) for rl, cells in zip(
                    fw["row_labels"], fw["cells"])]
                parts.append(f"<h3>{_xml_escape(fw['name'])}</h3>" +
                             _html_table([""] + fw["column_labels"], rows))
            body = "".join(parts) or "<p><em>No framework matrices.</em></p>"
            sections.append(
                f"<section><h2>{_xml_escape(_block_heading(spec, 'Framework Matrices'))}</h2>"
                + body + "</section>")
        elif kind == "ai_statement":
            narrative = _statement_narrative(data).strip()
            draft_html = (
                "<h3>Draft narrative</h3><p>"
                + _xml_escape(narrative).replace("\n", "<br>")
                + "</p>"
                if narrative else "")
            sections.append(
                f"<section><h2>{_xml_escape(_block_heading(spec, 'AI Use Statement'))}</h2>"
                + _html_table(["Metric", "Value"], _ai_statement_rows(data)[1:])
                + draft_html
                + "</section>")
        elif kind == "relationships":
            content = _html_table(
                ["From", "To", "Type", "Name", "Description"],
                [[r["from_name"], r["to_name"], r["type_name"] or "",
                  r["name"], r["description"]]
                 for r in data["relationships"]]) \
                if data["relationships"] else "<p><em>No relationships.</em></p>"
            sections.append(
                f"<section><h2>{_xml_escape(_block_heading(spec, 'Relationships'))}</h2>"
                + content + "</section>")
    css = """
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif;max-width:1100px;margin:32px auto;padding:0 20px;color:#1f2933;line-height:1.5}
h1{color:#3a1148;border-bottom:2px solid #5c1b6b;padding-bottom:8px}
h2{color:#3a1148;margin-top:28px}
table{border-collapse:collapse;width:100%;margin:10px 0 18px;font-size:12px}
th,td{border:1px solid #d9dde3;padding:6px 8px;text-align:left;vertical-align:top;white-space:pre-wrap;overflow-wrap:anywhere}
th{background:#f4eff7}
section{page-break-inside:avoid}
@media print{body{max-width:none;margin:0;padding:0}h2{page-break-after:avoid}}
"""
    html = (
        "<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        f"<title>{_xml_escape(title)}</title><style>{css}</style></head>"
        f"<body><h1>{_xml_escape(title)}</h1>"
        + (f"<p>{_xml_escape(data['project'].get('description') or '')}</p>"
           if data["project"].get("description") else "")
        + "".join(sections) + "</body></html>\n")
    return html.encode("utf-8")


# -- ZIP/XML helpers ------------------------------------------------------

def _zip_bytes(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, payload in entries:
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            zf.writestr(info, payload)
    return buf.getvalue()


def _col_letter(index: int) -> str:
    out = ""
    while index > 0:
        index, rem = divmod(index - 1, 26)
        out = chr(65 + rem) + out
    return out


# -- XLSX -----------------------------------------------------------------

def _xlsx_cell(ref: str, value: Any) -> str:
    value = _normalize_cell(value)
    if value is None:
        return f'<c r="{ref}"/>'
    if isinstance(value, bool):
        value = "true" if value else "false"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f'<c r="{ref}"><v>{value}</v></c>'
    text = _safe_cell(str(value))
    if len(text) > 32767:
        raise ValueError(
            "export cell exceeds Excel's 32,767 character limit; "
            "export CSV/JSON or split the source")
    return (f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">'
            f'{_xml_escape(text)}</t></is></c>')


def _xlsx_sheet_xml(rows: list[list[Any]]) -> bytes:
    if len(rows) > 1_048_576:
        raise ValueError("export exceeds Excel's 1,048,576 row limit")
    if any(len(row) > 16_384 for row in rows):
        raise ValueError("export exceeds Excel's 16,384 column limit")
    body = []
    for r_idx, row in enumerate(rows, 1):
        cells = "".join(
            _xlsx_cell(f"{_col_letter(c_idx)}{r_idx}", value)
            for c_idx, value in enumerate(row, 1))
        body.append(f'<row r="{r_idx}">{cells}</row>')
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData>' + "".join(body) + '</sheetData></worksheet>')
    return xml.encode("utf-8")


_XLSX_DEFAULT_SHEETS = dict((b, name) for name, b in _XLSX_SHEET_BLOCKS)


def _xlsx_sheet_name(custom: str | None, default: str) -> str:
    if not custom:
        return default
    cleaned = re.sub(r"[\[\]:*?/\\]+", "_", _clean(custom)).strip().strip("'")
    cleaned = cleaned[:31].strip().strip("'") or default
    if cleaned.lower() == "history":
        cleaned = cleaned[:24] + "_"
    return cleaned


def _xlsx_rows_for_block(data: dict[str, Any], block: str) -> list[list[Any]]:
    if block == "summary":
        return _summary_rows(data)
    if block == "codebook":
        return [_codebook_headers()] + _codebook_rows(data)
    if block == "extracts":
        return [_extract_headers()] + _extract_rows(data)
    if block == "code_by_document":
        headers, body = _code_doc_rows(data)
        return [headers] + body
    if block == "memos":
        return [_memo_headers()] + _memo_rows(data)
    if block == "cases":
        return [_case_headers()] + _case_rows(data)
    if block == "ai_statement":
        rows = _ai_statement_rows(data)
        narrative = _statement_narrative(data)
        if narrative.strip():
            rows.append(["Draft narrative", narrative])
        return rows
    return _ai_statement_rows(data)


def _render_xlsx(data: dict[str, Any]) -> bytes:
    specs_by_type = {b["type"]: b for b in data["config"]["blocks"]}
    blocks = data.get("effective_blocks") or [
        b for b in (s["type"] for s in data["config"]["blocks"])
        if b in _XLSX_BLOCKS]
    sheets: list[tuple[str, list[list[Any]]]] = []
    used_names: set[str] = set()
    for block in blocks:
        if block not in _XLSX_BLOCKS:
            continue
        spec = specs_by_type.get(block, {"type": block, "title": None})
        name = _xlsx_sheet_name(spec.get("title"),
                                _XLSX_DEFAULT_SHEETS.get(block, block[:31]))
        base = name
        n = 2
        while name.lower() in used_names:
            suffix = f"_{n}"
            name = base[:31 - len(suffix)] + suffix
            n += 1
        used_names.add(name.lower())
        sheets.append((name, _xlsx_rows_for_block(data, block)))
    if not sheets:
        sheets.append(("Summary", _summary_rows(data)))

    parts: list[tuple[str, bytes]] = []
    content = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
    ]
    for i in range(1, len(sheets) + 1):
        content.append(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>')
    content.append("</Types>")
    parts.append(("[Content_Types].xml", "".join(content).encode("utf-8")))

    parts.append(("_rels/.rels", (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>').encode("utf-8")))

    wb_sheets = "".join(
        f'<sheet name="{_xml_escape(name, attr=True)}" sheetId="{i}" '
        f'r:id="rId{i + 1}"/>'
        for i, (name, _) in enumerate(sheets, 1))
    parts.append(("xl/workbook.xml", (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets>{wb_sheets}</sheets></workbook>').encode("utf-8")))

    wb_rels = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>',
    ]
    for i in range(1, len(sheets) + 1):
        wb_rels.append(
            f'<Relationship Id="rId{i + 1}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{i}.xml"/>')
    wb_rels.append("</Relationships>")
    parts.append(("xl/_rels/workbook.xml.rels",
                  "".join(wb_rels).encode("utf-8")))

    parts.append(("xl/styles.xml", (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
        '<fills count="2"><fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill></fills>'
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>'
        '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
        '<dxfs count="0"/><tableStyles count="0" defaultTableStyle="TableStyleMedium2" '
        'defaultPivotStyle="PivotStyleLight16"/>'
        '</styleSheet>').encode("utf-8")))

    for i, (_, rows) in enumerate(sheets, 1):
        parts.append((f"xl/worksheets/sheet{i}.xml", _xlsx_sheet_xml(rows)))
    return _zip_bytes(parts)


# -- DOCX -----------------------------------------------------------------

def _docx_run(text: Any, *, bold: bool = False) -> str:
    rpr = "<w:rPr><w:b/></w:rPr>" if bold else ""
    value = _normalize_cell(text)
    if value is None:
        value = ""
    return (f'<w:r>{rpr}<w:t xml:space="preserve">{_xml_escape(value)}</w:t></w:r>')


def _docx_para(text: Any, *, bold: bool = False) -> str:
    return f"<w:p>{_docx_run(text, bold=bold)}</w:p>"


_DOCX_MAX_TABLE_COLS = 63


def _docx_table(headers: list[str] | None, rows: list[list[Any]]) -> str:
    all_rows = ([headers] if headers else []) + rows
    ncols = max((len(r) for r in all_rows), default=1) or 1
    if ncols <= _DOCX_MAX_TABLE_COLS:
        chunks = [list(range(ncols))]
    else:
        # Word tables are limited to 63 columns. Split wide tables horizontally,
        # repeating the leading label column in each continuation table.
        chunks = [[0] + list(range(1, _DOCX_MAX_TABLE_COLS))]
        start = _DOCX_MAX_TABLE_COLS
        while start < ncols:
            chunks.append(
                [0] + list(range(start, min(start + _DOCX_MAX_TABLE_COLS - 1,
                                             ncols))))
            start += _DOCX_MAX_TABLE_COLS - 1
    tables: list[str] = []
    for chunk in chunks:
        chunk_all = [
            [row[i] if i < len(row) else "" for i in chunk]
            for row in all_rows
        ]
        chunk_headers = chunk_all[0] if headers else None
        chunk_rows = chunk_all[1:] if headers else chunk_all
        cn = len(chunk)
        grid = "".join(f'<w:gridCol w:w="{max(120, 9000 // cn)}"/>'
                       for _ in range(cn))
        out = [
            '<w:tbl><w:tblPr><w:tblW w:w="0" w:type="auto"/>'
            '<w:tblBorders>'
            '<w:top w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>'
            '<w:left w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>'
            '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>'
            '<w:right w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>'
            '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>'
            '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>'
            '</w:tblBorders></w:tblPr>',
            f"<w:tblGrid>{grid}</w:tblGrid>",
        ]
        if chunk_headers is not None:
            cells = "".join(
                f'<w:tc><w:tcPr><w:tcW w:w="0" w:type="auto"/></w:tcPr>'
                f'{_docx_para(h, bold=True)}</w:tc>' for h in chunk_headers)
            out.append(f"<w:tr>{cells}</w:tr>")
        for row in chunk_rows:
            cells = "".join(
                f'<w:tc><w:tcPr><w:tcW w:w="0" w:type="auto"/></w:tcPr>'
                f'{_docx_para(v)}</w:tc>' for v in row)
            out.append(f"<w:tr>{cells}</w:tr>")
        out.append("</w:tbl>")
        tables.append("".join(out))
    return "".join(tables)


def _render_docx(data: dict[str, Any]) -> bytes:
    body: list[str] = [_docx_para(data["title"], bold=True)]
    if data["project"].get("description"):
        body.append(_docx_para(data["project"]["description"]))
    body.append(_docx_para(
        f"Exported from project snapshot: {data['project'].get('modified_at', '')}"))
    for spec in data["config"]["blocks"]:
        kind = spec["type"]
        heading = _block_heading(spec)
        body.append(_docx_para(heading, bold=True))
        if kind == "summary":
            body.append(_docx_table(["Metric", "Value"], _summary_rows(data)[1:]))
        elif kind == "codebook":
            body.append(_docx_table(_codebook_headers(), _codebook_rows(data)))
        elif kind == "extracts":
            body.append(_docx_table(_extract_headers(), _extract_rows(data)))
        elif kind == "code_by_document":
            headers, rows = _code_doc_rows(data)
            body.append(_docx_table(headers, rows))
        elif kind == "memos":
            if data["memos"]:
                body.append(_docx_table(_memo_headers(), _memo_rows(data)))
            else:
                body.append(_docx_para("No memos."))
        elif kind == "cases":
            if data["cases"]:
                body.append(_docx_table(_case_headers(), _case_rows(data)))
            else:
                body.append(_docx_para("No cases."))
        elif kind == "matrices":
            if not data["matrices"]:
                body.append(_docx_para("No saved matrices."))
            for matrix in data["matrices"]:
                body.append(_docx_para(
                    f"{matrix['name']} ({matrix['count']})", bold=True))
                if matrix.get("error"):
                    body.append(_docx_para(matrix["error"]))
                    continue
                rows = [[rl] + list(cells) for rl, cells in zip(
                    matrix["row_labels"], matrix["cells"])]
                body.append(_docx_table([""] + matrix["column_labels"], rows))
        elif kind == "frameworks":
            if not data["frameworks"]:
                body.append(_docx_para("No framework matrices."))
            for fw in data["frameworks"]:
                body.append(_docx_para(fw["name"], bold=True))
                if fw.get("error"):
                    body.append(_docx_para(fw["error"]))
                    continue
                rows = [[rl] + list(cells) for rl, cells in zip(
                    fw["row_labels"], fw["cells"])]
                body.append(_docx_table([""] + fw["column_labels"], rows))
        elif kind == "ai_statement":
            body.append(_docx_table(["Metric", "Value"],
                                    _ai_statement_rows(data)[1:]))
            narrative = _statement_narrative(data).strip()
            if narrative:
                body.append(_docx_para("Draft narrative", bold=True))
                for paragraph in narrative.splitlines():
                    if paragraph.strip():
                        body.append(_docx_para(paragraph))
        elif kind == "relationships":
            if data["relationships"]:
                body.append(_docx_table(
                    ["From", "To", "Type", "Name", "Description"],
                    [[r["from_name"], r["to_name"], r["type_name"] or "",
                      r["name"], r["description"]]
                     for r in data["relationships"]]))
            else:
                body.append(_docx_para("No relationships."))
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:body>' + "".join(body) +
        '<w:sectPr><w:pgSz w:w="12240" w:h="15840"/>'
        '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" '
        'w:header="720" w:footer="720" w:gutter="0"/></w:sectPr>'
        '</w:body></w:document>')
    parts = [
        ("[Content_Types].xml", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '<Override PartName="/word/styles.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
            '</Types>').encode("utf-8")),
        ("_rels/.rels", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            '</Relationships>').encode("utf-8")),
        ("word/document.xml", document.encode("utf-8")),
        ("word/_rels/document.xml.rels", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            '</Relationships>'
        ).encode("utf-8")),
        ("word/styles.xml", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri"/>'
            '<w:sz w:val="22"/><w:szCs w:val="22"/></w:rPr></w:rPrDefault>'
            '<w:pPrDefault><w:pPr><w:spacing w:after="100"/></w:pPr></w:pPrDefault>'
            '</w:docDefaults>'
            '<w:style w:type="paragraph" w:default="1" w:styleId="Normal">'
            '<w:name w:val="Normal"/><w:qFormat/></w:style>'
            '</w:styles>').encode("utf-8")),
    ]
    return _zip_bytes(parts)


# -- GraphML --------------------------------------------------------------

def _render_graphml(data: dict[str, Any]) -> bytes:
    co = data["graphs"]["cooccurrence"]
    rel = data["graphs"]["relationships"]
    nodes: dict[str, dict[str, Any]] = {}
    for node in co.get("nodes") or []:
        nodes[node["id"]] = dict(node)
    for node in rel.get("nodes") or []:
        if node["id"] not in nodes:
            nodes[node["id"]] = dict(node)
        else:
            # Merge useful attributes from the second graph without losing type/path.
            for key in ("label", "path", "type"):
                if not nodes[node["id"]].get(key) and node.get(key):
                    nodes[node["id"]][key] = node[key]
    degrees: dict[str, int] = {nid: 0 for nid in nodes}
    for edge in co.get("edges") or []:
        degrees[edge["source"]] = degrees.get(edge["source"], 0) + 1
        degrees[edge["target"]] = degrees.get(edge["target"], 0) + 1
    for edge in rel.get("edges") or []:
        degrees[edge["source"]] = degrees.get(edge["source"], 0) + 1
        degrees[edge["target"]] = degrees.get(edge["target"], 0) + 1
    for nid, node in nodes.items():
        node["degree"] = degrees.get(nid, 0)
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<graphml xmlns="http://graphml.graphdrawing.org/xmlns">',
        '<key id="label" for="node" attr.name="label" attr.type="string"/>',
        '<key id="path" for="node" attr.name="path" attr.type="string"/>',
        '<key id="type" for="node" attr.name="type" attr.type="string"/>',
        '<key id="degree" for="node" attr.name="degree" attr.type="int"/>',
        '<key id="weight" for="edge" attr.name="weight" attr.type="int"/>',
        '<key id="kind" for="edge" attr.name="kind" attr.type="string"/>',
        '<graph id="qualix" edgedefault="directed">',
    ]
    for nid, node in sorted(nodes.items()):
        lines.append(f'<node id="{_xml_escape(nid, attr=True)}">')
        lines.append(f'<data key="label">{_xml_escape(node.get("label", ""))}</data>')
        lines.append(f'<data key="path">{_xml_escape(node.get("path", ""))}</data>')
        lines.append(f'<data key="type">{_xml_escape(node.get("type", ""))}</data>')
        lines.append(f'<data key="degree">{int(node.get("degree") or 0)}</data>')
        lines.append('</node>')
    edge_id = 0
    for edge in co.get("edges") or []:
        edge_id += 1
        lines.append(
            f'<edge id="e{edge_id}" source="{_xml_escape(edge["source"], attr=True)}" '
            f'target="{_xml_escape(edge["target"], attr=True)}">'
            f'<data key="weight">{int(edge.get("weight") or 0)}</data>'
            '<data key="kind">cooccurrence</data></edge>')
    for edge in rel.get("edges") or []:
        edge_id += 1
        lines.append(
            f'<edge id="e{edge_id}" source="{_xml_escape(edge["source"], attr=True)}" '
            f'target="{_xml_escape(edge["target"], attr=True)}">'
            '<data key="kind">relationship</data>'
            f'<data key="weight">1</data></edge>')
    lines.append("</graph></graphml>")
    return ("\n".join(lines) + "\n").encode("utf-8")


# -- JSON -----------------------------------------------------------------

def _render_json(data: dict[str, Any]) -> bytes:
    selected = [b["type"] for b in data["config"]["blocks"]]
    public_cfg: dict[str, Any] = {
        "title": data["config"]["title"],
        "blocks": [
            ({"type": b["type"], "title": b["title"]}
             if b.get("title") else {"type": b["type"]})
            for b in data["config"]["blocks"]
        ],
        "excluded_source_ids": list(data["config"]["excluded_source_ids"]),
        "scope_ids": list(data["config"]["scope_ids"]),
        "include_project_level": bool(
            data["config"].get("include_project_level", False)),
    }
    if data["config"].get("redaction") is not None:
        public_cfg["redaction"] = data["config"]["redaction"]
    if data["config"].get("dataset") is not None:
        public_cfg["dataset"] = data["config"]["dataset"]
    payload: dict[str, Any] = {
        "format": "json",
        "title": data["title"],
        "project": data["project"],
        "generated_from_modified_at": data["generated_from_modified_at"],
        "config": public_cfg,
        "blocks": selected,
        "pii_preflight": data.get("pii_preflight") or {},
        "warnings": data.get("warnings") or [],
    }
    mapping = {
        "summary": "summary",
        "codebook": "codebook",
        "extracts": "extracts",
        "code_by_document": "code_by_document",
        "memos": "memos",
        "cases": "cases",
        "matrices": "matrices",
        "frameworks": "frameworks",
        "ai_statement": "ai_statement",
        "relationships": "relationships",
    }
    for kind in selected:
        key = mapping.get(kind)
        if key:
            payload[key] = data[key]
    return (json.dumps(payload, ensure_ascii=False, indent=2,
                       allow_nan=False, default=_json_default) + "\n").encode("utf-8")


# -- public API -----------------------------------------------------------

def render_export(data: dict[str, Any], format: str) -> bytes:
    fmt = FORMAT_ALIASES.get(str(format or "").strip().lower())
    if fmt is None:
        raise ValueError(
            f"unsupported export format: {format} (choose xlsx, docx, pdf, "
            "html, md, csv, tsv, json, graphml)")
    if fmt == "xlsx":
        return _render_xlsx(data)
    if fmt == "docx":
        return _render_docx(data)
    if fmt == "pdf":
        return _render_pdf(data)
    if fmt == "html":
        return _render_html(data)
    if fmt == "md":
        return _render_markdown(data)
    if fmt == "csv":
        return _render_delimited(data, ",")
    if fmt == "tsv":
        return _render_delimited(data, "\t")
    if fmt == "json":
        return _render_json(data)
    if fmt == "graphml":
        return _render_graphml(data)
    raise ValueError(f"unsupported export format: {format}")


def build_export(
    project: Project, format: str, *,
    config: dict[str, Any] | None = None, report_id: str | None = None,
    redact_text: Callable[[str], str] | None = None,
) -> ExportResult:
    fmt = FORMAT_ALIASES.get(str(format or "").strip().lower())
    if fmt is None:
        raise ValueError(
            f"unsupported export format: {format} (choose xlsx, docx, pdf, "
            "html, md, csv, tsv, json, graphml)")
    data = build_export_data(project, config=config, report_id=report_id,
                             redact_text=redact_text, format=fmt)
    payload = render_export(data, fmt)
    return ExportResult(
        data=payload,
        filename=_safe_filename(data["title"], EXTENSIONS[fmt]),
        media_type=MEDIA_TYPES[fmt],
        format=fmt,
        warnings=list(data.get("warnings") or []),
        pii_preflight=dict(data.get("pii_preflight") or {}),
    )
