"""Codebook export/import with definitions (GAP-CBOOK-07).

Supports CSV, JSON, XLSX and DOCX export and CSV, JSON and REFI-QDA Codebook
Exchange (QDC) import.  The legacy ``exports`` codebook dataset remains
unchanged for byte compatibility.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from typing import Any

from ..constants import ItemType
from ..db import ConflictError, Project, new_id, utcnow
from . import audit as audit_svc
from . import coding as coding_svc
from . import items as items_svc
from . import privacy as privacy_svc
from . import privacy_guard as privacy_guard_svc
from .exports import (
    ExportResult,
    _docx_para,
    _docx_table,
    _safe_cell,
    _safe_filename,
    _xlsx_sheet_xml,
    _xml_escape,
    _zip_bytes,
)

EXPORT_FORMATS = ("csv", "json", "qdc", "xlsx", "docx")
IMPORT_FORMATS = ("csv", "json", "qdc")
MAX_IMPORT_BYTES = 10 * 1024 * 1024
MAX_CODES = 10000
MAX_DEPTH = 64
MAX_DESC = 20000

CSV_HEADERS = [
    "Code ID", "Parent ID", "Path", "Depth", "Name", "Nickname", "Role",
    "Aggregate", "Color", "Description", "References (own)", "Sources (own)",
    "Coded Characters (own)", "References (incl. subcodes)",
    "Sources (incl. subcodes)", "Coded Characters (incl. subcodes)",
    "Created At", "Modified At", "Created By",
]
QDC_NS = "urn:QDA-XML:codebook:1.0"


# -- export ----------------------------------------------------------------

def _color_hex(argb: Any) -> str:
    if not isinstance(argb, int) or isinstance(argb, bool):
        return ""
    return f"#{argb & 0xFFFFFFFF:08X}"


def _color_rgb(argb: Any) -> str:
    if not isinstance(argb, int) or isinstance(argb, bool):
        return ""
    return f"#{argb & 0xFFFFFF:06X}"


def _direct_counts(project: Project) -> tuple[dict[str, dict[str, Any]],
                                              dict[str, set[str]]]:
    counts: dict[str, dict[str, Any]] = {}
    sources: dict[str, set[str]] = {}
    for row in project.query(
            """SELECT code_id, source_id, ref_type, region_id, length_x
               FROM coding_references"""):
        cid = row["code_id"]
        bucket = counts.setdefault(
            cid, {"refs": 0, "chars": 0})
        bucket["refs"] += 1
        if (row["ref_type"] or "coding") == "coding" \
                and row["region_id"] is None \
                and int(row["length_x"] or 0) > 0:
            bucket["chars"] += int(row["length_x"] or 0)
        sources.setdefault(cid, set()).add(row["source_id"])
    return counts, sources


def _rollup_for(project: Project, code_id: str,
                direct: dict[str, dict[str, Any]],
                direct_sources: dict[str, set[str]]) -> dict[str, Any]:
    ids = [i for i in items_svc.subtree_ids(project, code_id)]
    code_ids = []
    for iid in ids:
        row = project.query_one("SELECT type FROM items WHERE id = ?", (iid,))
        if row is not None and row["type"] == ItemType.CODE:
            code_ids.append(iid)
    refs = sum(int((direct.get(cid) or {}).get("refs", 0)) for cid in code_ids)
    chars = sum(int((direct.get(cid) or {}).get("chars", 0)) for cid in code_ids)
    srcs: set[str] = set()
    for cid in code_ids:
        srcs |= direct_sources.get(cid, set())
    return {"refs": refs, "sources": len(srcs), "chars": chars}


def _resolve_scope(project: Project, scope_ids: list[str] | None) -> set[str] | None:
    if not scope_ids:
        return None
    if not isinstance(scope_ids, (list, tuple)):
        raise ValueError("scope_ids must be a list of code or folder ids")
    included: set[str] = set()
    for sid in scope_ids:
        if not isinstance(sid, str) or not sid.strip():
            raise ValueError("scope_ids must contain non-empty strings")
        item = items_svc.get(project, sid)
        if item is None:
            raise KeyError(f"scope item not found: {sid}")
        if item.get("type") not in (ItemType.CODE, ItemType.FOLDER):
            raise ValueError(f"scope item is not a code or folder: {sid}")
        included.update(items_svc.subtree_ids(project, sid))
    return included


def _codebook_payload(
    project: Project, *, scope_ids: list[str] | None = None,
    counts: str = "both", include_empty: bool = True,
    redaction: str = "none",
) -> dict[str, Any]:
    if counts not in ("both", "own", "rollup"):
        raise ValueError("counts must be 'both', 'own' or 'rollup'")
    if redaction not in ("none", "masked"):
        raise ValueError("redaction must be 'none' or 'masked'")
    included = _resolve_scope(project, scope_ids)
    from . import privacy as privacy_svc
    masker = privacy_svc.build_masker(project) if redaction == "masked" else None

    def M(value: str) -> str:
        return masker(value) if masker and isinstance(value, str) else value

    rows = []
    for r in project.query(
            """SELECT i.*, p.type AS parent_type, u.name AS creator_name
               FROM items i
               LEFT JOIN items p ON p.id = i.parent_id
               LEFT JOIN users u ON u.id = i.created_by
               WHERE i.type = 'code'
               ORDER BY i.hierarchical_name COLLATE NOCASE, i.ordinal, i.id"""):
        if included is not None and r["id"] not in included:
            continue
        rows.append(dict(r))
    direct, direct_sources = _direct_counts(project)
    codes: list[dict[str, Any]] = []
    for r in rows:
        cid = r["id"]
        own = {
            "refs": int((direct.get(cid) or {}).get("refs", 0)),
            "sources": len(direct_sources.get(cid, set())),
            "chars": int((direct.get(cid) or {}).get("chars", 0)),
        }
        rollup = _rollup_for(project, cid, direct, direct_sources)
        if not include_empty and rollup["refs"] == 0:
            continue
        path = r.get("hierarchical_name") or r["name"]
        codes.append({
            "id": cid,
            "parent_id": r.get("parent_id"),
            "parent_is_folder": r.get("parent_type") == ItemType.FOLDER,
            "path": M(path),
            "depth": len([p for p in path.split("\\") if p]),
            "ordinal": int(r.get("ordinal") or 0),
            "name": M(r["name"]),
            "nickname": M(r.get("nickname") or ""),
            "role": r.get("code_role") or "theme",
            "aggregate": bool(r.get("aggregate")),
            "color_argb": r.get("color_argb"),
            "description": M(r.get("description") or ""),
            "counts": {"own": own, "rollup": rollup},
            "created_at": r.get("created_at"),
            "modified_at": r.get("modified_at"),
            "created_by": r.get("created_by"),
            "created_by_name": M(r.get("creator_name") or ""),
            "is_system": bool(r.get("system")),
            "is_readonly": bool(r.get("readonly")),
        })
    info = project.info()
    ancestors: dict[str, tuple[str | None, str]] = {
        r["id"]: (r["parent_id"], r["type"]) for r in project.query(
            "SELECT id, parent_id, type FROM items")}
    ancestor_folder_ids: set[str] = set()
    for c in codes:
        parent_id = ancestors.get(c["id"], (None, ""))[0]
        seen: set[str] = set()
        while parent_id and parent_id not in seen:
            seen.add(parent_id)
            pentry = ancestors.get(parent_id)
            if pentry is None:
                break
            p_parent, p_type = pentry
            if p_type == ItemType.FOLDER:
                ancestor_folder_ids.add(parent_id)
            parent_id = p_parent
    folders: list[dict[str, Any]] = []
    for f in project.query(
            "SELECT i.id, i.name, i.parent_id, i.ordinal, i.hierarchical_name "
            "FROM items i WHERE i.type = 'folder' "
            "ORDER BY i.hierarchical_name COLLATE NOCASE, i.ordinal, i.id"):
        fdict = dict(f)
        raw_folder_path = fdict.get("hierarchical_name") or fdict["name"] or ""
        folder_path = M(raw_folder_path)
        if fdict["id"] not in ancestor_folder_ids:
            continue
        folders.append({
            "id": fdict["id"], "parent_id": fdict.get("parent_id"),
            "path": folder_path, "name": M(fdict["name"] or ""),
            "ordinal": int(fdict.get("ordinal") or 0),
        })
    return {
        "format": "qualix-codebook",
        "version": 1,
        "exported_at": utcnow(),
        "project": {"id": info.get("id"), "title": M(info.get("title") or "")},
        "scope_ids": list(scope_ids or []),
        "counts": counts,
        "include_empty": include_empty,
        "redaction": redaction,
        "privacy_revision": privacy_guard_svc.privacy_revision(project),
        "folders": folders,
        "codes": codes,
    }


def _csv_rows(payload: dict[str, Any]) -> list[list[Any]]:
    mode = payload["counts"]
    rows: list[list[Any]] = [list(CSV_HEADERS)]
    for c in payload["codes"]:
        own = c["counts"]["own"]
        roll = c["counts"]["rollup"]
        own_r = own["refs"] if mode in ("both", "own") else ""
        own_s = own["sources"] if mode in ("both", "own") else ""
        own_c = own["chars"] if mode in ("both", "own") else ""
        roll_r = roll["refs"] if mode in ("both", "rollup") else ""
        roll_s = roll["sources"] if mode in ("both", "rollup") else ""
        roll_c = roll["chars"] if mode in ("both", "rollup") else ""
        row: list[Any] = [
            c["id"], c["parent_id"] or "", c["path"], c["depth"], c["name"],
            c["nickname"], c["role"],
            "true" if c["aggregate"] else "false",
            _color_hex(c["color_argb"]), c["description"],
            own_r, own_s, own_c, roll_r, roll_s, roll_c,
            c["created_at"] or "", c["modified_at"] or "",
            c["created_by_name"] or c["created_by"] or "",
        ]
        for idx in (2, 4, 5, 9, 18):
            if isinstance(row[idx], str):
                row[idx] = _safe_cell(row[idx])
        rows.append(row)
    return rows


def _qdc_tree(project: Project, codes: list[dict[str, Any]],
              masker: Any | None) -> tuple[ET.Element, list[str]]:
    warnings: list[str] = []
    selected_ids = {c["id"] for c in codes}
    rows = {}
    for r in project.query(
            "SELECT id, type, parent_id, name, description, color_argb, "
            "code_role, aggregate, nickname, ordinal FROM items "
            "WHERE type IN ('code', 'folder')"):
        rows[r["id"]] = dict(r)
    included: set[str] = set(selected_ids)
    for cid in selected_ids:
        cur = rows.get(cid)
        parent = cur.get("parent_id") if cur else None
        while parent and parent in rows:
            # Include ancestor folders (and ancestor codes only when selected
            # via subtree logic; ancestors outside scope become root context).
            if rows[parent]["type"] == ItemType.FOLDER:
                included.add(parent)
            parent = rows[parent].get("parent_id")
    folders_with_codes: set[str] = set()
    for iid in included:
        cur = rows.get(iid)
        parent = cur.get("parent_id") if cur else None
        while parent:
            p = rows.get(parent)
            if p and p["type"] == ItemType.FOLDER:
                folders_with_codes.add(parent)
            parent = p.get("parent_id") if p else None
    included |= folders_with_codes
    children: dict[str | None, list[str]] = {}
    for iid in included:
        row = rows.get(iid)
        if row is None:
            continue
        parent = row.get("parent_id")
        if parent not in included:
            parent = None
        children.setdefault(parent, []).append(iid)
    for parent in children:
        children[parent].sort(key=lambda iid: (
            int(rows[iid].get("ordinal") or 0),
            (rows[iid]["name"] or "").casefold(), iid))
    root = ET.Element(f"{{{QDC_NS}}}CodeBook", {
        "origin": "qualix", "name": "qualix codebook"})
    codes_el = ET.SubElement(root, f"{{{QDC_NS}}}Codes")

    def M(value: str) -> str:
        return masker(value) if masker and isinstance(value, str) else value

    def emit(parent_el: ET.Element, iid: str) -> None:
        row = rows[iid]
        is_folder = row["type"] == ItemType.FOLDER
        if is_folder:
            warnings.append("folder_exported_as_noncodable_code")
        if row.get("nickname") or (not is_folder and row.get("aggregate")):
            warnings.append("qdc_drops_nickname_or_aggregate")
        attrs = {
            "guid": iid, "name": M(row["name"] or ""),
            "isCodable": "false" if (is_folder or row.get("code_role") == "category")
                         else "true",
        }
        rgb = _color_rgb(row.get("color_argb"))
        if rgb:
            attrs["color"] = rgb
        el = ET.SubElement(parent_el, f"{{{QDC_NS}}}Code", attrs)
        if row.get("description"):
            desc = ET.SubElement(el, f"{{{QDC_NS}}}Description")
            desc.text = M(row["description"])
        for child in children.get(iid, []):
            emit(el, child)

    for iid in children.get(None, []):
        emit(codes_el, iid)
    sets_el = ET.SubElement(root, f"{{{QDC_NS}}}Sets")
    _ = sets_el
    return root, sorted(set(warnings))


def _render_xlsx(rows: list[list[Any]]) -> bytes:
    parts: list[tuple[str, bytes]] = []
    parts.append(("[Content_Types].xml", (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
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
        '<sheets><sheet name="Codebook" sheetId="1" r:id="rId2"/></sheets>'
        '</workbook>').encode("utf-8")))
    parts.append(("xl/_rels/workbook.xml.rels", (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '</Relationships>').encode("utf-8")))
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
        'defaultPivotStyle="PivotStyleLight16"/></styleSheet>').encode("utf-8")))
    parts.append(("xl/worksheets/sheet1.xml", _xlsx_sheet_xml(rows)))
    return _zip_bytes(parts)


ET.register_namespace("", QDC_NS)


def _render_docx(payload: dict[str, Any]) -> bytes:
    title = payload["project"].get("title") or "Codebook"
    body = [
        _docx_para(f"Codebook — {title}", bold=True),
        _docx_para(f"Exported {payload['exported_at']} · "
                   f"{len(payload['codes'])} code(s) · redaction: {payload['redaction']}"),
    ]
    headers = ["Code / Path", "Role", "Description", "Refs (own)",
               "Refs incl. subcodes", "Sources", "Chars"]
    rows = []
    for c in payload["codes"]:
        rows.append([
            c["path"], c["role"], c["description"],
            c["counts"]["own"]["refs"], c["counts"]["rollup"]["refs"],
            c["counts"]["rollup"]["sources"],
            c["counts"]["rollup"]["chars"],
        ])
    if rows:
        body.append(_docx_table(headers, rows))
    else:
        body.append(_docx_para("No codes."))
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:body>' + "".join(body) +
        '<w:sectPr><w:pgSz w:w="16838" w:h="11906" w:orient="landscape"/>'
        '<w:pgMar w:top="1000" w:right="1000" w:bottom="1000" w:left="1000" '
        'w:header="720" w:footer="720" w:gutter="0"/></w:sectPr>'
        '</w:body></w:document>')
    parts = [
        ("[Content_Types].xml", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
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
            '</Relationships>').encode("utf-8")),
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


def build_codebook_export(
    project: Project, fmt: str, *, scope_ids: list[str] | None = None,
    counts: str = "both", include_empty: bool = True,
    redaction: str = "none",
) -> ExportResult:
    """Export the codebook with definitions in the requested format."""
    fmt = (fmt or "").strip().lower()
    if fmt not in EXPORT_FORMATS:
        raise ValueError("format must be one of: " + ", ".join(EXPORT_FORMATS))
    payload = _codebook_payload(
        project, scope_ids=scope_ids, counts=counts,
        include_empty=include_empty, redaction=redaction)
    title = payload["project"].get("title") or "codebook"
    safe = _safe_filename(title, fmt)
    masks = [f"-{redaction}"] if redaction != "none" else []
    base = f"codebook-{safe}"
    if masks:
        base = base[:-len(fmt) - 1] + masks[0] + "." + fmt
    warnings: list[str] = []
    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\r\n")
        for row in _csv_rows(payload):
            writer.writerow(row)
        data = buf.getvalue().encode("utf-8-sig")
        media = "text/csv; charset=utf-8"
    elif fmt == "json":
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        media = "application/json"
    elif fmt == "qdc":
        masker = (privacy_svc.build_masker(project)
                  if redaction == "masked" else None)
        root, warnings = _qdc_tree(project, payload["codes"], masker)
        data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        media = "application/xml"
    elif fmt == "xlsx":
        data = _render_xlsx(_csv_rows(payload))
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        data = _render_docx(payload)
        media = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    return ExportResult(
        data=data, filename=base, media_type=media, format=fmt,
        warnings=warnings)


# -- import parsing --------------------------------------------------------

class CodebookImportError(ValueError):
    pass


def _clean_name(value: Any) -> str:
    text = unicodedata.normalize("NFC", str(value or "")).strip()
    text = text.replace("/", "\u2215").replace("\\", "\u29F5")
    return text


def _diag(line: int | None, column: str, error: str) -> dict[str, Any]:
    return {"line": line, "column": column, "error": error}


def _parse_color(value: Any) -> int | None:
    if value is None:
        return None
    text = str(value).strip().lstrip("#")
    if not text:
        return None
    if not re.fullmatch(r"[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?", text):
        raise ValueError(f"invalid colour: {value!r}")
    if len(text) == 6:
        return int("FF" + text, 16)
    return int(text, 16)


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None or str(value).strip() == "":
        return False
    low = str(value).strip().lower()
    if low in ("true", "1", "yes", "y"):
        return True
    if low in ("false", "0", "no", "n"):
        return False
    raise ValueError(f"invalid boolean: {value!r}")


def _split_path_text(
    raw: str, *, allow_qualcoder: bool = True,
) -> tuple[list[str], list[str]]:
    """Return (segments, default roles) supporting backslash/slash and >>."""
    text = unicodedata.normalize("NFC", raw or "").strip()
    if allow_qualcoder and ">>" in text and "\\" not in text and "/" not in text:
        if ">>>" in text:
            head, tail = text.split(">>>", 1)
            segs = [s for s in head.split(">>") if s.strip()]
            segs.append(tail)
            roles = ["category"] * (len(segs) - 1) + ["theme", "theme"]
            segs = [s for s in re.split(r">>", tail) if s.strip()]
            head_segs = [s for s in head.split(">>") if s.strip()]
            segs = head_segs + segs
            roles = ["category"] * len(head_segs) + ["theme"] * len(segs[len(head_segs):])
            return [s.strip() for s in segs], roles[:len(segs)]
        segs = [s.strip() for s in text.split(">>") if s.strip()]
        roles = ["category"] * (len(segs) - 1) + ["theme"]
        return segs, roles
    parts = [p.strip() for p in re.split(r"[\\/]+", text) if p.strip()]
    return parts, ["theme"] * len(parts)


def _parse_csv(content: str) -> dict[str, Any]:
    text = content.lstrip("\ufeff")
    if not text.strip():
        return {"format": "csv", "nodes": [], "errors": [
            _diag(1, "content", "CSV content is empty")], "warnings": []}
    first_line = text.splitlines()[0] if text.splitlines() else ""
    delimiter = "\t" if first_line.count("\t") > first_line.count(",") else ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    raw_rows = list(reader)
    if not raw_rows:
        return {"format": "csv", "nodes": [], "errors": [
            _diag(1, "content", "CSV content is empty")], "warnings": []}
    header_map = {
        "path": "path", "code path": "path", "full path": "path",
        "name": "name", "code": "name", "code name": "name",
        "parent": "parent", "parent path": "parent",
        "description": "description", "memo": "description",
        "code memo": "description", "definition": "description",
        "color": "color", "colour": "color",
        "nickname": "nickname", "alias": "nickname",
        "role": "role", "aggregate": "aggregate",
        "order": "ordinal", "ordinal": "ordinal",
    }
    ignored = {
        "code id", "parent id", "depth", "created at", "modified at",
        "created by", "created by name", "references (own)", "sources (own)",
        "coded characters (own)", "references (incl. subcodes)",
        "sources (incl. subcodes)", "coded characters (incl. subcodes)",
        "references", "sources", "coded characters",
    }
    headers = [str(c).strip() for c in raw_rows[0]]
    lower = [h.casefold() for h in headers]
    has_header = any(h in header_map or h in ignored for h in lower)
    errors: list[dict[str, Any]] = []
    warnings: list[str] = []
    col_map: dict[str, int] = {}
    data_rows: list[tuple[int, list[str]]] = []
    if has_header:
        for idx, low in enumerate(lower):
            if low in header_map:
                target = header_map[low]
                if target in col_map:
                    errors.append(_diag(
                        1, headers[idx], "duplicate column header"))
                else:
                    col_map[target] = idx
            elif low and low not in ignored:
                warnings.append(f"ignored_column:{headers[idx]}")
        if "path" not in col_map and "name" not in col_map:
            return {"format": "csv", "nodes": [], "errors": errors + [
                _diag(1, "header", "CSV needs a Path or Name column")],
                "warnings": sorted(set(warnings))}
        data_rows = [(idx, row) for idx, row in enumerate(raw_rows[1:], 2)]
    else:
        col_map = {"path": 0, "description": 1}
        data_rows = [(idx, row) for idx, row in enumerate(raw_rows, 2)]
    raw_nodes: list[dict[str, Any]] = []
    overrides: list[dict[str, Any]] = []

    def cell(row: list[str], key: str) -> str:
        idx = col_map.get(key)
        if idx is None or idx >= len(row):
            return ""
        return row[idx].strip()

    for line_no, row in data_rows:
        if not any(str(c).strip() for c in row):
            continue
        if len(raw_nodes) >= MAX_CODES:
            errors.append(_diag(line_no, "row", "too many codes in import"))
            break
        try:
            raw_path = cell(row, "path")
            name = cell(row, "name")
            parent = cell(row, "parent")
            if raw_path:
                segs, default_roles = _split_path_text(raw_path)
            elif name:
                segs = ([p for p in _split_path_text(parent)[0]] if parent else []) + [name]
                default_roles = ["theme"] * len(segs)
            else:
                errors.append(_diag(line_no, "path", "row has no Path or Name"))
                continue
            if not segs or len(segs) > MAX_DEPTH:
                errors.append(_diag(line_no, "path", "invalid path depth"))
                continue
            if any(len(seg) > 255 for seg in segs):
                errors.append(_diag(line_no, "name",
                                    "code name must be <= 255 characters"))
                continue
            role_raw = cell(row, "role").casefold()
            if role_raw and role_raw not in ("theme", "category"):
                errors.append(_diag(line_no, "role",
                                    f"invalid role: {cell(row, 'role')}"))
                continue
            desc = cell(row, "description")
            if len(desc) > MAX_DESC:
                errors.append(_diag(line_no, "description",
                                    "description exceeds 20000 characters"))
                continue
            color = _parse_color(cell(row, "color") or None)
            aggregate = _parse_bool(cell(row, "aggregate") or None)
            nickname = cell(row, "nickname")
            if len(nickname) > 64:
                errors.append(_diag(line_no, "nickname",
                                    "nickname must be <= 64 characters"))
                continue
            node = {
                "path": tuple(segs), "line": line_no, "name": segs[-1],
                "description": desc, "color_argb": color,
                "aggregate": aggregate, "nickname": nickname,
                "role": role_raw or "theme",
                "default_roles": default_roles,
            }
            raw_nodes.append(node)
            overrides.append(node)
        except ValueError as exc:
            errors.append(_diag(line_no, "row", str(exc)))
    # Build final node frontier: explicit rows declare roles and metadata;
    # implicit intermediate segments get default roles from separators.
    by_path: dict[tuple[str, ...], dict[str, Any]] = {}
    for node in raw_nodes:
        path = node["path"]
        for i in range(1, len(path)):
            prefix = path[:i]
            if prefix not in by_path:
                role = "category" if path[i - 1] == "category" or True else "theme"
                # Intermediates default to category only in >> mode; the
                # parser's default_roles capture that decision.
                role = node["default_roles"][i - 1] if i - 1 < len(node["default_roles"]) else "theme"
                by_path[prefix] = {
                    "path": prefix, "line": node["line"], "name": path[-1] if False else path[i - 1],
                    "description": "", "color_argb": None, "aggregate": False,
                    "nickname": "", "role": role, "implicit": True,
                }
        if path in by_path:
            existing = by_path[path]
            if not existing.get("implicit"):
                errors.append(_diag(node["line"], "path",
                                    f"duplicate path: {node['name']}"))
                continue
            by_path[path] = {**existing, **node, "implicit": False}
        else:
            node["implicit"] = False
            by_path[path] = node
    if len(by_path) > MAX_CODES:
        errors.append(_diag(None, "content", "too many items in import"))
    nodes = sorted(by_path.values(), key=lambda n: (len(n["path"]), n["line"] or 0))
    return {"format": "csv", "nodes": nodes, "errors": errors,
            "warnings": sorted(set(warnings))}


def _parse_json(content: str) -> dict[str, Any]:
    errors: list[dict[str, Any]] = []
    try:
        obj = json.loads(content.lstrip("\ufeff"))
    except (ValueError, TypeError) as exc:
        return {"format": "json", "nodes": [], "errors": [
            _diag(None, "content", f"invalid JSON: {exc}")], "warnings": []}
    warnings: list[str] = []
    entries: list[dict[str, Any]]
    folders_raw: list[Any] = []
    if isinstance(obj, dict):
        fmt = obj.get("format")
        version = obj.get("version")
        if fmt is not None and fmt != "qualix-codebook":
            return {"format": "json", "nodes": [], "errors": [
                _diag(None, "format", "unsupported codebook JSON format")],
                "warnings": []}
        if version is not None and version != 1:
            return {"format": "json", "nodes": [], "errors": [
                _diag(None, "version",
                      f"unsupported codebook JSON version: {version}")],
                "warnings": []}
        raw = obj.get("codes")
        if not isinstance(raw, list):
            return {"format": "json", "nodes": [], "errors": [
                _diag(None, "codes", "JSON needs a codes list")], "warnings": []}
        entries = raw
        raw_folders = obj.get("folders")
        if isinstance(raw_folders, list):
            folders_raw = raw_folders
        elif raw_folders is not None:
            errors.append(_diag(None, "folders", "folders must be a list"))
    elif isinstance(obj, list):
        entries = obj
        warnings.append("generic_json_list")
    else:
        return {"format": "json", "nodes": [], "errors": [
            _diag(None, "content", "JSON must be an object or list")], "warnings": []}
    by_path: dict[tuple[str, ...], dict[str, Any]] = {}

    def ensure_ancestors(segs: list[str], *, kind: str, line: int | None) -> None:
        for i in range(1, len(segs)):
            prefix = tuple(segs[:i])
            if prefix not in by_path:
                by_path[prefix] = {
                    "path": prefix, "line": line, "name": segs[i - 1],
                    "description": "", "color_argb": None,
                    "aggregate": False, "nickname": "",
                    "role": "theme", "kind": kind, "implicit": True,
                }

    for fidx, fraw in enumerate(folders_raw):
        if len(by_path) >= MAX_CODES:
            errors.append(_diag(fidx + 1, "folder",
                                "too many items in import"))
            break
        if not isinstance(fraw, dict):
            errors.append(_diag(fidx + 1, "folder",
                                "folder entry must be an object"))
            continue
        fpath_raw = fraw.get("path")
        if not isinstance(fpath_raw, str) or not fpath_raw.strip():
            fname = fraw.get("name")
            if not isinstance(fname, str) or not fname.strip():
                errors.append(_diag(fidx + 1, "folder", "folder needs a name"))
                continue
            fpath_raw = _clean_name(fname)
        fsegs, _froles = _split_path_text(
            fpath_raw, allow_qualcoder=False)
        if not fsegs or len(fsegs) > MAX_DEPTH:
            errors.append(_diag(fidx + 1, "folder", "invalid folder path"))
            continue
        if any(len(seg) > 255 for seg in fsegs):
            errors.append(_diag(fidx + 1, "folder",
                                "folder name must be <= 255 characters"))
            continue
        ensure_ancestors(fsegs, kind="folder", line=fidx + 1)
        prefix = tuple(fsegs)
        if prefix in by_path and not by_path[prefix].get("implicit"):
            errors.append(_diag(fidx + 1, "folder",
                                f"duplicate path: {fsegs[-1]}"))
            continue
        by_path[prefix] = {
            "path": prefix, "line": fidx + 1, "name": fsegs[-1],
            "description": "", "color_argb": None, "aggregate": False,
            "nickname": "", "role": "theme", "kind": "folder",
            "implicit": False,
        }
    for idx, raw in enumerate(entries):
        if not isinstance(raw, dict):
            errors.append(_diag(idx + 1, "row", "code entry must be an object"))
            continue
        if len(by_path) >= MAX_CODES:
            errors.append(_diag(idx + 1, "row", "too many codes in import"))
            break
        try:
            name_raw = raw.get("name")
            path_raw = raw.get("path")
            if isinstance(path_raw, str) and path_raw.strip():
                segs, roles = _split_path_text(path_raw, allow_qualcoder=False)
                if isinstance(name_raw, str) and name_raw.strip() \
                        and _clean_name(name_raw) != segs[-1]:
                    segs[-1] = _clean_name(name_raw)
            elif isinstance(name_raw, str) and name_raw.strip():
                segs = [_clean_name(name_raw)]
                roles = ["theme"]
            else:
                errors.append(_diag(idx + 1, "name", "code entry needs a name"))
                continue
            if not segs or len(segs) > MAX_DEPTH:
                errors.append(_diag(idx + 1, "path", "invalid path depth"))
                continue
            if any(len(seg) > 255 for seg in segs):
                errors.append(_diag(idx + 1, "name",
                                    "code name must be <= 255 characters"))
                continue
            role = str(raw.get("role") or raw.get("code_role") or "theme").casefold()
            if role not in ("theme", "category"):
                raise ValueError(f"invalid role: {role}")
            desc = raw.get("description") or ""
            if not isinstance(desc, str):
                raise ValueError("description must be a string")
            if len(desc) > MAX_DESC:
                raise ValueError("description exceeds 20000 characters")
            nickname = raw.get("nickname") or ""
            if not isinstance(nickname, str):
                raise ValueError("nickname must be a string")
            nickname = unicodedata.normalize("NFC", nickname).strip()
            if len(nickname) > 64:
                raise ValueError("nickname must be <= 64 characters")
            color_val = raw.get("color_argb")
            if color_val is None and raw.get("color"):
                color_val = _parse_color(raw.get("color"))
            elif color_val is not None:
                if isinstance(color_val, bool) or not isinstance(color_val, int) \
                        or not 0 <= color_val <= 0xFFFFFFFF:
                    raise ValueError("color_argb must be an integer")
            aggregate = raw.get("aggregate", False)
            if not isinstance(aggregate, bool):
                aggregate = _parse_bool(aggregate)
            node = {
                "path": tuple(segs), "line": idx + 1, "name": segs[-1],
                "description": desc, "color_argb": color_val,
                "aggregate": aggregate, "nickname": nickname,
                "role": role, "kind": "code",
            }
            for i in range(1, len(segs)):
                prefix = tuple(segs[:i])
                if prefix not in by_path:
                    by_path[prefix] = {
                        "path": prefix, "line": idx + 1, "name": segs[i - 1],
                        "description": "", "color_argb": None,
                        "aggregate": False, "nickname": "",
                        "role": roles[i - 1], "kind": "code",
                        "implicit": True,
                    }
            existing_node = by_path.get(tuple(segs))
            if existing_node is not None:
                if not existing_node.get("implicit"):
                    errors.append(_diag(idx + 1, "path",
                                        f"duplicate path: {segs[-1]}"))
                    continue
                if existing_node.get("kind") == "folder" \
                        and node.get("kind") != "folder":
                    errors.append(_diag(
                        idx + 1, "path",
                        f"path conflict: {segs[-1]} is a folder ancestor"))
                    continue
                node = {**existing_node, **node}
            node["implicit"] = False
            by_path[tuple(segs)] = node
        except ValueError as exc:
            errors.append(_diag(idx + 1, "row", str(exc)))
    if len(by_path) > MAX_CODES:
        errors.append(_diag(None, "content", "too many items in import"))
    nodes = sorted(by_path.values(), key=lambda n: (len(n["path"]), n["line"] or 0))
    return {"format": "json", "nodes": nodes, "errors": errors,
            "warnings": warnings}


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _parse_qdc(content: str) -> dict[str, Any]:
    text = content.lstrip("\ufeff")
    low = text.lower()
    if "<!doctype" in low or "<!entity" in low:
        return {"format": "qdc", "nodes": [], "errors": [
            _diag(None, "content", "DTD/entities are not allowed in QDC XML")],
            "warnings": []}
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        return {"format": "qdc", "nodes": [], "errors": [
            _diag(None, "content", f"invalid QDC XML: {exc}")], "warnings": []}
    codebook = root if _local(root.tag) == "CodeBook" else None
    if codebook is None:
        for el in root.iter():
            if _local(el.tag) == "CodeBook":
                codebook = el
                break
    if codebook is None:
        return {"format": "qdc", "nodes": [], "errors": [
            _diag(None, "content", "QDC XML has no CodeBook element")],
            "warnings": []}
    errors: list[dict[str, Any]] = []
    warnings: list[str] = []
    nodes: list[dict[str, Any]] = []

    def walk(code_el: ET.Element, parent_path: tuple[str, ...]) -> None:
        if len(nodes) >= MAX_CODES:
            errors.append(_diag(None, "code", "too many codes in import"))
            return
        raw_name = code_el.attrib.get("name")
        if raw_name is None or not str(raw_name).strip():
            errors.append(_diag(None, "name", "Code element has no name"))
            return
        name = _clean_name(raw_name)
        if len(name) > 255:
            errors.append(_diag(None, "name",
                                "code name must be <= 255 characters"))
            return
        if name != unicodedata.normalize("NFC", str(raw_name)).strip():
            warnings.append("name_sanitized")
        path = parent_path + (name,)
        if len(path) > MAX_DEPTH:
            errors.append(_diag(None, "path", "QDC nesting exceeds max depth"))
            return
        codable = str(code_el.attrib.get("isCodable", "true")).strip().lower()
        role = "theme" if codable not in ("false", "0", "no") else "category"
        desc = ""
        for child in list(code_el):
            if _local(child.tag) == "Description":
                desc = "".join(child.itertext())
                break
        if len(desc) > MAX_DESC:
            errors.append(_diag(None, "description",
                                "description exceeds 20000 characters"))
            return
        try:
            color = _parse_color(code_el.attrib.get("color"))
        except ValueError:
            color = None
            warnings.append("invalid_color_ignored")
        node = {
            "path": path, "line": None, "name": name,
            "description": desc.strip("\n"), "color_argb": color,
            "aggregate": False, "nickname": "", "role": role,
            "implicit": False,
        }
        if any(n["path"] == path for n in nodes):
            warnings.append("duplicate_qdc_path_skipped")
            return
        nodes.append(node)
        for child in list(code_el):
            if _local(child.tag) == "Code":
                walk(child, path)

    for codes_el in list(codebook):
        if _local(codes_el.tag) != "Codes":
            continue
        for code_el in list(codes_el):
            if _local(code_el.tag) == "Code":
                walk(code_el, ())
    nodes.sort(key=lambda n: len(n["path"]))
    return {"format": "qdc", "nodes": nodes, "errors": errors,
            "warnings": sorted(set(warnings))}


def _detect_format(content: str, fmt: str, filename: str | None) -> str:
    fmt = (fmt or "auto").strip().lower()
    if fmt not in ("auto",) + IMPORT_FORMATS:
        raise ValueError("format must be auto, csv, json or qdc")
    if fmt != "auto":
        return fmt
    name = (filename or "").lower()
    if name.endswith(".json"):
        return "json"
    if name.endswith((".qdc", ".xml")):
        return "qdc"
    if name.endswith((".csv", ".tsv", ".txt")):
        return "csv"
    stripped = content.lstrip("\ufeff \t\r\n")
    if stripped.startswith(("{", "[")):
        return "json"
    if stripped.startswith("<"):
        return "qdc"
    return "csv"


def _parse_codebook(content: str, fmt: str, filename: str | None) -> dict[str, Any]:
    if not isinstance(content, str):
        raise CodebookImportError("content must be a string")
    if len(content.encode("utf-8")) > MAX_IMPORT_BYTES:
        raise CodebookImportError("codebook import exceeds 10 MB limit")
    detected = _detect_format(content, fmt, filename)
    if detected == "csv":
        return _parse_csv(content)
    if detected == "json":
        return _parse_json(content)
    return _parse_qdc(content)


# -- conflict resolution ---------------------------------------------------

def _plan_import(project: Project, parsed: dict[str, Any], *,
                 on_conflict: str, skip_invalid: bool) -> dict[str, Any]:
    if on_conflict not in ("reuse", "rename", "skip", "fail"):
        raise ValueError("on_conflict must be reuse, rename, skip or fail")
    errors = list(parsed["errors"])
    warnings = list(parsed["warnings"])
    nodes = parsed["nodes"]
    existing_children: dict[str | None, dict[str, dict[str, Any]]] = {}
    existing_nicknames: set[str] = set()
    existing_paths: dict[str, str] = {}
    for row in project.query(
            "SELECT id, name, type, parent_id, hierarchical_name, code_role, "
            "description, color_argb, nickname, aggregate FROM items "
            "WHERE type IN ('code', 'folder')"):
        existing_children.setdefault(row["parent_id"], {})[
            unicodedata.normalize("NFC", row["name"] or "").casefold()] = dict(row)
        existing_paths[row["id"]] = row["hierarchical_name"] or row["name"] or ""
        if row["type"] == ItemType.CODE and row["nickname"]:
            existing_nicknames.add(row["nickname"].casefold())
    resolved: dict[tuple[str, ...], dict[str, Any]] = {}
    plan_rows: list[dict[str, Any]] = []
    counts = {"create": 0, "category": 0, "reuse": 0, "rename": 0,
              "skip": 0, "error": 0}
    planned_siblings: dict[Any, set[str]] = {}
    planned_nicknames: set[str] = set()

    def anchor_key(parent_anchor: Any, parent_existing: str | None) -> Any:
        if parent_anchor is not None:
            return parent_anchor
        return "existing:" + parent_existing if parent_existing else "root"

    def unique_name(anchor: Any, parent_existing: str | None,
                    base: str) -> str:
        taken = set(planned_siblings.setdefault(anchor, set()))
        if anchor == "root":
            taken |= set(existing_children.get(None, {}).keys())
        elif isinstance(anchor, str) and anchor.startswith("existing:"):
            taken |= set(existing_children.get(parent_existing, {}).keys())
        if base.casefold() not in taken:
            planned_siblings[anchor].add(base.casefold())
            return base
        n = 2
        while True:
            suffix = f" ({n})"
            candidate = base[:max(1, 255 - len(suffix))].rstrip() + suffix
            if candidate.casefold() not in taken:
                planned_siblings[anchor].add(candidate.casefold())
                return candidate
            n += 1

    def unique_nickname(base: str) -> str:
        if base.casefold() not in existing_nicknames \
                and base.casefold() not in planned_nicknames:
            planned_nicknames.add(base.casefold())
            return base
        n = 2
        while True:
            suffix = f" {n}"
            candidate = base[:max(1, 64 - len(suffix))] + suffix
            if candidate.casefold() not in existing_nicknames \
                    and candidate.casefold() not in planned_nicknames:
                planned_nicknames.add(candidate.casefold())
                return candidate
            n += 1

    for node in nodes:
        path = node["path"]
        parent_path = path[:-1]
        line = node.get("line")
        kind = node.get("kind", "code")
        if parent_path:
            parent_res = resolved.get(parent_path)
            if parent_res is None or parent_res["action"] in ("skip", "error"):
                counts["skip"] += 1
                resolved[path] = {"action": "skip", "parent_anchor": None,
                                  "parent_existing_id": None}
                plan_rows.append({
                    "line": line, "path": "\\".join(path),
                    "name": node["name"], "role": node["role"],
                    "action": "skip", "existing_id": None,
                    "messages": ["parent skipped or invalid"]})
                continue
            parent_anchor = parent_res.get("anchor")
            parent_existing = parent_res.get("existing_id")
        else:
            parent_anchor = None
            parent_existing = None
        existing = None
        if parent_anchor is None:
            existing = existing_children.get(parent_existing, {}).get(
                node["name"].casefold())
        messages: list[str] = []
        action = "create"
        existing_id = None
        if existing is not None:
            existing_id = existing["id"]
            folder_conflict = (
                (kind == "code" and existing["type"] == ItemType.FOLDER
                 and not (node.get("implicit")
                          and not node.get("description")
                          and node.get("color_argb") is None
                          and not node.get("nickname")
                          and not node.get("aggregate")))
                or (kind == "folder"
                    and existing["type"] == ItemType.CODE))
            if folder_conflict:
                if on_conflict in ("reuse", "fail"):
                    action = "error"
                    errors.append(_diag(
                        line, "path",
                        "folder_conflict: existing item of another type at "
                        f"{'\\'.join(path)}; choose rename"))
                elif on_conflict == "rename":
                    action = "rename"
                else:
                    action = "skip"
            elif on_conflict == "reuse":
                action = "reuse"
                if existing["type"] == ItemType.FOLDER:
                    messages.append("folder_context_reused")
                if (existing.get("code_role") or "theme") != node["role"] \
                        and existing["type"] == ItemType.CODE \
                        and kind == "code":
                    messages.append("role_differs_existing_kept")
            elif on_conflict == "rename":
                action = "rename"
            elif on_conflict == "skip":
                action = "skip"
            else:
                action = "error"
                errors.append(_diag(
                    line, "path",
                    f"code already exists: {'\\'.join(path)}"))
        if action == "create":
            anchor = anchor_key(parent_anchor, parent_existing)
            taken_planned = planned_siblings.get(anchor, set())
            if node["name"].casefold() in taken_planned \
                    and on_conflict != "rename":
                action = "error"
                errors.append(_diag(
                    line, "path",
                    f"duplicate path (case-insensitive): {'\\'.join(path)}"))
        if action in ("create", "rename"):
            anchor = anchor_key(parent_anchor, parent_existing)
            final_name = unique_name(
                anchor, parent_existing if parent_anchor is None else None,
                node["name"])
            if parent_path and parent_anchor is not None:
                parent_final = resolved.get(parent_path, {}).get(
                    "final_path", "")
            elif parent_existing is not None:
                parent_final = existing_paths.get(parent_existing, "")
            else:
                parent_final = ""
            full_path = (parent_final + "\\" if parent_final else "") + final_name
            if len(full_path) > 2048:
                action = "error"
                errors.append(_diag(
                    line, "path",
                    "hierarchical path exceeds 2048 characters"))
        if action in ("create", "rename"):
            final_node = dict(node)
            final_node["name"] = final_name
            final_node["kind"] = kind
            if kind == "code" and final_node.get("nickname"):
                final_node["nickname"] = unique_nickname(
                    final_node["nickname"])
            counts[action] += 1
            if kind == "code" and node["role"] == "category":
                counts["category"] += 1
            entry = {
                "action": action, "anchor": path,
                "parent_anchor": parent_anchor,
                "parent_existing_id": parent_existing,
                "existing_id": None, "node": final_node,
                "name": final_name, "final_path": full_path,
            }
            resolved[path] = entry
            plan_rows.append({
                "line": line, "path": "\\".join(path),
                "name": final_name, "role": node["role"],
                "action": action, "existing_id": None, "messages": messages})
        elif action == "reuse":
            counts["reuse"] += 1
            resolved[path] = {
                "action": "reuse", "anchor": None,
                "existing_id": existing_id, "parent_anchor": parent_anchor,
                "parent_existing_id": parent_existing,
                "final_path": existing_paths.get(existing_id, ""),
            }
            plan_rows.append({
                "line": line, "path": "\\".join(path),
                "name": existing["name"], "role": node["role"],
                "action": "reuse", "existing_id": existing_id,
                "messages": messages})
        elif action == "skip":
            counts["skip"] += 1
            resolved[path] = {
                "action": "skip", "anchor": None,
                "existing_id": existing_id,
                "parent_anchor": parent_anchor,
                "parent_existing_id": parent_existing,
            }
            plan_rows.append({
                "line": line, "path": "\\".join(path),
                "name": node["name"], "role": node["role"],
                "action": "skip", "existing_id": existing_id,
                "messages": messages})
        else:
            counts["error"] += 1
            resolved[path] = {
                "action": "error", "anchor": None,
                "existing_id": existing_id,
                "parent_anchor": parent_anchor,
                "parent_existing_id": parent_existing,
            }
            plan_rows.append({
                "line": line, "path": "\\".join(path),
                "name": node["name"], "role": node["role"],
                "action": "error", "existing_id": existing_id,
                "messages": messages})
    limit_error = any(
        "too many items" in str(e.get("error") or "")
        or "too many codes" in str(e.get("error") or "")
        for e in errors)
    blockers = (bool(errors) and not skip_invalid) or limit_error or (
        on_conflict == "fail" and counts["error"] > 0)
    return {
        "format": parsed["format"], "counts": counts,
        "rows": plan_rows[:500], "rows_total": len(plan_rows),
        "errors": errors[:200], "errors_total": len(errors),
        "warnings": sorted(set(warnings)),
        "has_blockers": blockers, "can_apply": not blockers,
        "on_conflict": on_conflict, "skip_invalid": skip_invalid,
        "_resolved": resolved, "_plan_rows": plan_rows,
    }


def _plan_signature(plan: dict[str, Any]) -> list[Any]:
    rows = []
    for path, entry in sorted(
            ((path, entry) for path, entry in plan["_resolved"].items()),
            key=lambda item: (len(item[0]), item[0])):
        node = entry.get("node") or {}
        rows.append([
            "\\".join(path), entry.get("action"),
            entry.get("existing_id"), entry.get("parent_anchor"),
            entry.get("parent_existing_id"), entry.get("name"),
            node.get("kind"), node.get("role"), node.get("description"),
            node.get("color_argb"), node.get("aggregate"),
            node.get("nickname"),
        ])
    return rows


def _import_fingerprint(content: str, fmt: str, filename: str | None,
                        on_conflict: str, skip_invalid: bool,
                        privacy_revision: int,
                        plan: dict[str, Any] | None = None) -> str:
    payload = {
        "content": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "format": fmt, "filename": filename or "",
        "on_conflict": on_conflict, "skip_invalid": bool(skip_invalid),
        "privacy_revision": privacy_revision,
        "plan": _plan_signature(plan) if plan is not None else [],
    }
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _public_plan(plan: dict[str, Any], fingerprint: str,
                 privacy_revision: int) -> dict[str, Any]:
    return {
        key: value for key, value in plan.items()
        if not key.startswith("_")
    } | {"fingerprint": fingerprint, "privacy_revision": privacy_revision}


def preview_codebook_import(
    project: Project, content: str, fmt: str = "auto", *,
    filename: str | None = None, on_conflict: str = "reuse",
    skip_invalid: bool = False,
) -> dict[str, Any]:
    parsed = _parse_codebook(content, fmt, filename)
    plan = _plan_import(project, parsed, on_conflict=on_conflict,
                        skip_invalid=skip_invalid)
    detected = parsed["format"]
    revision = privacy_guard_svc.privacy_revision(project)
    fingerprint = _import_fingerprint(
        content, detected, filename, on_conflict, skip_invalid, revision,
        plan)
    return _public_plan(plan, fingerprint, revision)


def import_codebook(
    project: Project, content: str, fmt: str = "auto", *,
    filename: str | None = None, on_conflict: str = "reuse",
    skip_invalid: bool = False, expected_fingerprint: str | None = None,
    expected_privacy_revision: Any = None, draft_started_at: Any = None,
    user_id: str | None = None,
) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if draft_started_at is not None and not isinstance(draft_started_at, str):
        raise ValueError("draft_started_at must be a UTC timestamp string")
    parsed = _parse_codebook(content, fmt, filename)
    plan = _plan_import(project, parsed, on_conflict=on_conflict,
                        skip_invalid=skip_invalid)
    revision = privacy_guard_svc.privacy_revision(project)
    fingerprint = _import_fingerprint(
        content, parsed["format"], filename, on_conflict, skip_invalid,
        revision, plan)
    if expected_fingerprint is not None \
            and expected_fingerprint != fingerprint:
        raise ConflictError(
            "import_stale_preview: codebook content changed; reload preview")
    if expected_privacy_revision is not None or draft_started_at is not None:
        privacy_guard_svc.check_privacy(
            project, expected_privacy_revision, draft_started_at,
            subject="codebook import")
    if plan["has_blockers"]:
        first = plan["errors"][0] if plan["errors"] else {}
        raise ValueError(
            "import_parse_error: " + str(first.get("error") or "invalid codebook"))
    resolved = plan["_resolved"]
    created: list[dict[str, Any]] = []
    created_by_path: dict[tuple[str, ...], str] = {}
    with project.transaction():
        with audit_svc.command_group(project, "codebook.import"):
            for path, entry in resolved.items():
                if entry["action"] not in ("create", "rename"):
                    continue
                node = entry["node"]
                parent_id = None
                pa = entry.get("parent_anchor")
                if pa is not None:
                    parent_id = created_by_path.get(pa)
                elif entry.get("parent_existing_id"):
                    parent_id = entry["parent_existing_id"]
                if node.get("kind") == "folder":
                    created_item = items_svc.create(
                        project, type=ItemType.FOLDER, name=node["name"],
                        parent_id=parent_id, created_by=user_id)
                else:
                    created_item = coding_svc.create_code(
                        project, node["name"], parent_id=parent_id,
                        description=node.get("description") or "",
                        color_argb=node.get("color_argb"),
                        aggregate=bool(node.get("aggregate")),
                        nickname=node.get("nickname") or "",
                        role=node["role"], created_by=user_id)
                created_by_path[path] = created_item["id"]
                created.append(created_item)
            project.touch()
    return {
        "format": parsed["format"], "created": created,
        "created_count": len(created),
        "categories_created": sum(
            1 for item in created if item.get("code_role") == "category"),
        "folders_created": sum(
            1 for item in created if item.get("type") == ItemType.FOLDER),
        "reused": plan["counts"]["reuse"],
        "renamed": plan["counts"]["rename"],
        "skipped": plan["counts"]["skip"],
        "errors": plan["errors"],
        "warnings": plan["warnings"],
        "command_type": "codebook.import",
    }
