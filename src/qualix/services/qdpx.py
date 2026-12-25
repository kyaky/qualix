"""REFI-QDA QDPX (QDA-XML) import and export.

A ``.qdpx`` file is a ZIP archive containing a ``project.qde`` XML document
(namespace ``urn:QDA-XML:project:1.0``) plus optional source files under
``Sources/``.  This module implements a practical subset of QDA-XML 1.0:
users, code book (nested codes), variables, cases with variable values,
text sources with plain-text content and coding selections, notes (memos),
sets, and links.
"""

from __future__ import annotations

import hashlib
import json
import os
import unicodedata
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from ..constants import AICoder, DataType, ItemType, SourceFormat
from ..db import Project, new_id, utcnow
from . import audit as audit_svc
from . import cases as cases_svc
from . import coding as coding_svc
from . import items as items_svc
from . import memos as memos_svc
from . import relations as relations_svc
from . import sets as sets_svc
from . import sources as sources_svc

QDA_NS = "urn:QDA-XML:project:1.0"


def _q(tag: str) -> str:
    return f"{{{QDA_NS}}}{tag}"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _rgb(color_argb: int | None) -> str | None:
    if not color_argb:
        return None
    return f"#{color_argb & 0xFFFFFF:06X}"


def _parse_iso(value: str | None) -> str:
    if not value:
        return utcnow()
    return value


_SAFE_SLASH = "\u2215"       # division slash: reversible stand-in for '/'
_SAFE_BACKSLASH = "\u2216"    # set minus: reversible stand-in for '\\'


def _safe_name(name: str) -> str:
    return str(name).replace("/", _SAFE_SLASH).replace("\\", _SAFE_BACKSLASH)


def _restore_name(name: str) -> str:
    return str(name).replace(_SAFE_SLASH, "/").replace(_SAFE_BACKSLASH, "\\")


def _nfc_span_mapper(raw: str):
    """Map character offsets in *raw* to offsets in NFC-normalized text."""
    if unicodedata.is_normalized("NFC", raw):
        def identity(start: int, end: int) -> tuple[int, int]:
            return start, end
        return identity
    map_b = [0] * (len(raw) + 1)
    out_len = 0
    i = 0
    n = len(raw)
    while i < n:
        j = i + 1
        while j < n:
            _prev = unicodedata.normalize("NFC", raw[i:j])
            if unicodedata.normalize("NFC", raw[i:j + 1]) != _prev + raw[j]:
                j += 1
            else:
                break
        cluster = raw[i:j]
        cnorm = unicodedata.normalize("NFC", cluster)
        if cnorm == cluster and len(cnorm) == len(cluster):
            for k in range(len(cluster)):
                map_b[i + k] = out_len + k
        else:
            for k in range(len(cluster)):
                map_b[i + k] = out_len if k == 0 else out_len + len(cnorm)
        out_len += len(cnorm)
        i = j
    map_b[n] = out_len

    def mapper(start: int, end: int) -> tuple[int, int]:
        s = max(0, min(n, int(start)))
        e = max(s, min(n, int(end)))
        ns, ne = map_b[s], map_b[e]
        if ne < ns:
            ne = ns
        return ns, ne
    return mapper


def _normalize_archive_path(path: str) -> str:
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


_MEDIA_CONTAINER_SUFFIX = {
    "pdf": ".pdf",
    "jpeg": ".jpg", "png": ".png", "gif": ".gif", "bmp": ".bmp",
    "tiff": ".tif", "webp": ".webp",
    "mp3": ".mp3", "wav": ".wav", "ogg": ".ogg", "flac": ".flac",
    "m4a": ".m4a",
    "mp4": ".mp4", "webm": ".webm", "avi": ".avi", "ogv": ".ogv",
    "mov": ".mov", "mpeg": ".mpeg", "flv": ".flv",
}


def _sniff_media_container(fmt: str, head: bytes) -> str | None:
    h = head[:32]
    if fmt == SourceFormat.PDF:
        return "pdf" if h.startswith(b"%PDF-") else None
    if fmt == SourceFormat.PICTURE:
        if h.startswith(b"\xff\xd8\xff"):
            return "jpeg"
        if h.startswith(b"\x89PNG\r\n\x1a\n"):
            return "png"
        if h.startswith(b"GIF87a") or h.startswith(b"GIF89a"):
            return "gif"
        if h.startswith(b"BM"):
            return "bmp"
        if h.startswith(b"II*\x00") or h.startswith(b"MM\x00*"):
            return "tiff"
        if h.startswith(b"RIFF") and h[8:12] == b"WEBP":
            return "webp"
        return None
    if fmt == SourceFormat.AUDIO:
        if h.startswith(b"ID3") or h[:2] in (
                b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
            return "mp3"
        if h.startswith(b"RIFF") and h[8:12] == b"WAVE":
            return "wav"
        if h.startswith(b"OggS"):
            return "ogg"
        if h.startswith(b"fLaC"):
            return "flac"
        if h[4:8] == b"ftyp":
            return "m4a"
        return None
    if fmt == SourceFormat.VIDEO:
        if h.startswith(b"\x1aE\xdf\xa3"):
            return "webm"
        if h.startswith(b"RIFF") and h[8:12] == b"AVI ":
            return "avi"
        if h.startswith(b"OggS"):
            return "ogv"
        if h[4:8] == b"ftyp":
            return "mp4"
        if h[4:8] in (b"moov", b"mdat", b"wide"):
            return "mov"
        if h.startswith(b"\x00\x00\x01\xba"):
            return "mpeg"
        if h.startswith(b"FLV\x01"):
            return "flv"
        return None
    return None


def _qdpx_asset_extension(fmt: str, content: bytes, meta: dict[str, Any],
                          filename: str | None) -> tuple[str, str | None]:
    """Return (suffix, validated container) for an exported source asset.

    Media/PDF suffixes come from the actual bytes, then validated import
    metadata.  A filename alone is never used to invent a media type; unknown
    containers stay explicit as ``.bin`` with a loss-report entry.
    """
    media_fmts = {SourceFormat.PDF, SourceFormat.PICTURE,
                  SourceFormat.AUDIO, SourceFormat.VIDEO}
    if fmt in media_fmts:
        container = _sniff_media_container(fmt, bytes(content[:32]))
        if container is None and isinstance(meta, dict):
            media = meta.get("media")
            if isinstance(media, dict):
                cand = media.get("container")
                if isinstance(cand, str) and cand in _MEDIA_CONTAINER_SUFFIX:
                    container = cand
        if container and container in _MEDIA_CONTAINER_SUFFIX:
            return _MEDIA_CONTAINER_SUFFIX[container], container
        return ".bin", None
    suffix = Path(filename).suffix.lower() if filename else ""
    if suffix:
        return suffix, None
    suffix = {
        SourceFormat.PDF: ".pdf", SourceFormat.PICTURE: ".png",
        SourceFormat.AUDIO: ".mp3", SourceFormat.VIDEO: ".mp4",
        SourceFormat.DOCX: ".docx", SourceFormat.HTML: ".html",
        SourceFormat.DATASET: ".csv", SourceFormat.MARKDOWN: ".md",
    }.get(fmt, ".bin")
    return suffix, None


def export_loss_report(project: Project, *, redaction: str = "none",
                       extension: bool = True) -> dict[str, Any]:
    """Describe project data the QDPX export does not carry in standard QDA-XML.

    Entries are grouped by entity with a count, reason and disposition:
    ``not_representable`` (dropped), ``privacy_omitted`` (deliberately excluded
    for privacy), ``preserved_extension`` (round-trips only through
    qualix-extension.json / qualix-specific standard extensions) or ``partial``.
    No item names or values are included, so the report is safe with masked
    exports.
    """
    losses: list[dict[str, Any]] = []

    def add(entity: str, count: int, reason: str,
            disposition: str = "not_representable") -> None:
        if count:
            losses.append({"entity": entity, "count": int(count),
                           "reason": reason, "disposition": disposition})

    def count(sql: str, params: tuple = ()) -> int:
        return int(project.scalar(sql, params) or 0)

    def _ext(d: str) -> str:
        return d if extension else "not_representable"

    def _ext_c(d: str) -> str:
        if redaction == "consented":
            return "privacy_omitted"
        return d if extension else "not_representable"

    _binary_fmt = "('pdf', 'picture', 'audio', 'video')"
    _ann_total = count("SELECT COUNT(*) FROM annotations")
    _reg_total = count("SELECT COUNT(*) FROM regions")
    if redaction == "masked":
        _ann_out = count(
            """SELECT COUNT(*) FROM annotations a
               JOIN sources s ON s.item_id = a.item_id
               WHERE a.region_id IS NULL
                 AND COALESCE(s.format, 'text') NOT IN """ + _binary_fmt)
        _reg_out = count(
            """SELECT COUNT(*) FROM regions r
               JOIN sources s ON s.item_id = r.source_id
               WHERE COALESCE(s.format, 'text') NOT IN """ + _binary_fmt)
    elif redaction == "consented":
        from . import privacy as privacy_svc
        _allowed = (
            privacy_svc.consented_source_ids(project, purpose="quotation")
            | privacy_svc.consented_source_ids(project, purpose="sharing"))
        _allowed_memos = _qdpx_allowed_memos(project, _allowed)
        _bin = {"pdf", "picture", "audio", "video"}
        _text_sources = sorted(
            r["item_id"] for r in project.query(
                "SELECT s.item_id, s.format FROM sources s "
                "JOIN items i ON i.id = s.item_id WHERE i.type = 'source'")
            if r["item_id"] in _allowed
            and (r["format"] or "text") not in _bin)
        _ann_items = sorted(set(_text_sources) | set(_allowed_memos))
        _ann_out = 0
        for _si in range(0, len(_ann_items), 400):
            _ch = _ann_items[_si:_si + 400]
            _ph = ",".join("?" for _ in _ch)
            _ann_out += count(
                f"SELECT COUNT(*) FROM annotations WHERE region_id IS NULL "
                f"AND item_id IN ({_ph})", tuple(_ch))
        _reg_out = 0
        for _si in range(0, len(_text_sources), 400):
            _ch = _text_sources[_si:_si + 400]
            _ph = ",".join("?" for _ in _ch)
            _reg_out += count(
                f"SELECT COUNT(*) FROM regions WHERE source_id IN ({_ph})",
                tuple(_ch))
    else:
        _ann_out = count(
            "SELECT COUNT(*) FROM annotations WHERE region_id IS NULL")
        _reg_out = _reg_total
    add("annotations", _ann_out,
        "text annotations travel as standard Notes/PlainTextSelection plus "
        "qualix-extension.json; region-bound/excluded annotations are omitted",
        "privacy_omitted" if redaction == "consented" else _ext("preserved_extension"))
    add("annotations.excluded", max(0, _ann_total - _ann_out),
        "annotations on excluded binary/withdrawn items or region-bound "
        "annotations are not exported")
    add("regions", _reg_out,
        "transcript/embedded region boundaries and properties travel only in "
        "qualix-extension.json",
        "privacy_omitted" if redaction == "consented" else _ext("preserved_extension"))
    add("regions.excluded", max(0, _reg_total - _reg_out),
        "regions on excluded binary sources are not exported")
    total_refs = count("SELECT COUNT(*) FROM coding_references")
    region_refs = count(
        "SELECT COUNT(*) FROM coding_references WHERE region_id IS NOT NULL")
    cell_standard_refs = count(
        """SELECT COUNT(*) FROM coding_references r
           JOIN regions reg ON reg.id = r.region_id AND reg.kind = 'cell'
           JOIN items ci ON ci.id = r.code_id AND ci.type = 'code'
           JOIN items si ON si.id = r.source_id AND si.type = 'source'
           WHERE COALESCE(r.ref_type, 'coding') = 'coding'
             AND r.start_x >= 0 AND r.length_x > 0
             AND r.start_x + r.length_x <= reg.length_x""")
    plain_standard_refs = count(
        """SELECT COUNT(*) FROM coding_references r
           JOIN items ci ON ci.id = r.code_id AND ci.type = 'code'
           JOIN items si ON si.id = r.source_id AND si.type = 'source'
           WHERE r.region_id IS NULL
             AND COALESCE(r.ref_type, 'coding') = 'coding'
             AND r.start_y IS NULL
             AND r.length_y IS NULL
             AND r.start_z IS NULL""")
    standard_refs = plain_standard_refs + cell_standard_refs
    add("coding_references.cell_projected", cell_standard_refs,
        "cell-region selections are projected onto generated response source "
        "text; native dataset row/column coordinates stay in source metadata",
        "partial")
    add("coding_references.region_bound", max(0, region_refs - cell_standard_refs),
        "non-cell region-bound coding selections are not projected onto text",
        _ext("preserved_extension"))
    add("coding_references.extension_only",
        max(0, total_refs - region_refs - plain_standard_refs),
        "preserved only in qualix-extension.json; not a standard QDA-XML selection",
        _ext("preserved_extension"))
    add("codebook.folders_as_categories",
        count("""SELECT COUNT(*) FROM items WHERE type = 'folder' AND id IN
                 (SELECT parent_id FROM items WHERE type = 'code')"""),
        "code folders are exported as isCodable=false categories; "
        "qualix preserves them through the extension sidecar",
        _ext("preserved_extension"))
    add("codebook.metadata_extension_only",
        count("""SELECT COUNT(*) FROM items WHERE type = 'code' AND (
                 COALESCE(nickname, '') <> '' OR COALESCE(aggregate, 0) <> 0
                 OR COALESCE(code_role, 'theme') = 'category')"""),
        "code role/aggregate/nickname/ordinal travel only in "
        "qualix-extension.json", _ext("preserved_extension"))
    add("queries",
        count("SELECT COUNT(*) FROM queries"),
        "saved query criteria are not part of QDA-XML export")
    add("query_results",
        count("SELECT COUNT(*) FROM query_results"),
        "query result snapshots are not exported")
    add("matrices",
        count("SELECT COUNT(*) FROM matrices"),
        "persisted analysis matrices are not exported")
    add("framework_matrices",
        count("SELECT COUNT(*) FROM framework_matrices"),
        "framework matrices and cell summaries are not exported")
    add("framework_cells",
        count("SELECT COUNT(*) FROM framework_summaries"),
        "framework summaries are not exported by standard QDA-XML")
    add("framework_summary_links",
        count("SELECT COUNT(*) FROM framework_summary_links"),
        "framework summary anchors are not exported")
    add("sets.dynamic",
        count("SELECT COUNT(*) FROM sets WHERE kind = 'dynamic'"),
        "only static sets are exported")
    add("models",
        count("SELECT COUNT(*) FROM models"),
        "diagrams and sociograms are not exported")
    add("reports",
        count("SELECT COUNT(*) FROM reports"),
        "saved reports are not exported")
    add("event_log",
        count("SELECT COUNT(*) FROM event_log"),
        "audit trail is not part of QDPX")
    add("command_journal",
        count("SELECT COUNT(*) FROM command_journal"),
        "undo/redo journal is not part of QDPX")
    ai_runs_total = count("SELECT COUNT(*) FROM ai_runs")
    ai_sugg_total = count("SELECT COUNT(*) FROM ai_suggestions")
    ai_ground_total = count("SELECT COUNT(*) FROM ai_grounding_checks")
    _ai_exportable = extension and redaction != "consented"
    if redaction == "consented":
        add("ai_runs", ai_runs_total,
            "AI runs are omitted from consented/redacted exports",
            "privacy_omitted")
        add("ai_suggestions", ai_sugg_total,
            "AI suggestions are omitted from consented/redacted exports",
            "privacy_omitted")
        add("ai_grounding_checks", ai_ground_total,
            "AI grounding checks are omitted from consented/redacted exports",
            "privacy_omitted")
        ai_sugg_linked = ai_runs_linked = ai_ground_linked = 0
    else:
        _src_filter = (
            " AND COALESCE(src.format, 'text') NOT IN "
            "('pdf', 'picture', 'audio', 'video')" if redaction == "masked"
            else "")
        _src_join = (" JOIN sources src ON src.item_id = r.source_id"
                     if redaction == "masked" else "")
        ai_sugg_linked = count(
            """SELECT COUNT(*) FROM ai_suggestions s
               JOIN coding_references r ON r.id = s.coding_reference_id"""
            + _src_join + " WHERE r.region_id IS NULL" + _src_filter)
        ai_runs_linked = count(
            """SELECT COUNT(DISTINCT s.run_id) FROM ai_suggestions s
               JOIN coding_references r ON r.id = s.coding_reference_id"""
            + _src_join + " WHERE r.region_id IS NULL" + _src_filter)
        ai_ground_linked = count(
            """SELECT COUNT(*) FROM ai_grounding_checks g
               JOIN ai_suggestions s ON s.id = g.suggestion_id
               JOIN coding_references r ON r.id = s.coding_reference_id"""
            + _src_join + " WHERE r.region_id IS NULL" + _src_filter)
        if not _ai_exportable:
            ai_sugg_linked = ai_runs_linked = ai_ground_linked = 0
    add("ai_runs", ai_runs_linked,
        "AI runs linked to exported references travel in "
        "qualix-extension.json (non-standard)",
        "preserved_extension" if _ai_exportable else "not_representable")
    if redaction != "consented":
        add("ai_runs.unlinked", max(0, ai_runs_total - ai_runs_linked),
            "AI runs without exported references (pending/rejected/withdrawn/"
            "excluded by redaction) are not exported")
    add("ai_suggestions", ai_sugg_linked,
        "Confirmed AI suggestion provenance linked to exported references "
        "travels in qualix-extension.json",
        "preserved_extension" if _ai_exportable else "not_representable")
    if redaction != "consented":
        add("ai_suggestions.unlinked", max(0, ai_sugg_total - ai_sugg_linked),
            "Pending/rejected/unlinked AI suggestions or those excluded by "
            "redaction are not exported")
    add("ai_grounding_checks", ai_ground_linked,
        "Grounding checks for exported suggestions travel in "
        "qualix-extension.json",
        "preserved_extension" if _ai_exportable else "not_representable")
    if redaction != "consented":
        add("ai_grounding_checks.unlinked",
            max(0, ai_ground_total - ai_ground_linked),
            "Grounding checks for unexported suggestions are not exported")
    settings = project.settings()

    def _settings_len(key: str) -> int:
        val = settings.get(key)
        if isinstance(val, list):
            return len(val)
        if isinstance(val, dict):
            return len(val)
        return 0

    add("logbook",
        _settings_len("logbook"),
        "logbook entries are not part of QDA-XML export")
    prompts_val = settings.get("ai_prompts")
    add("prompts",
        len(prompts_val) if isinstance(prompts_val, (list, dict)) else 0,
        "custom AI prompts are not exported to QDPX")
    chat_val = settings.get("ai_chat_sessions")
    chat_sessions_count = len(chat_val) if isinstance(chat_val, (list, dict)) else 0
    chat_messages_count = 0
    if isinstance(chat_val, list):
        for sess in chat_val:
            if isinstance(sess, dict) and isinstance(sess.get("messages"), list):
                chat_messages_count += len(sess["messages"])
    elif isinstance(chat_val, dict):
        for sess in chat_val.values():
            if isinstance(sess, dict) and isinstance(sess.get("messages"), list):
                chat_messages_count += len(sess["messages"])
    add("chat_sessions", chat_sessions_count,
        "AI chat sessions are not exported to QDPX")
    add("chat_messages", chat_messages_count,
        "AI chat messages are not exported to QDPX")
    statement = settings.get("ai_use_statement")

    def _has_statement(val: Any) -> bool:
        if isinstance(val, str):
            return bool(val.strip())
        if isinstance(val, dict):
            return any(_has_statement(val.get(k)) for k in (
                "text", "narrative", "draft", "body", "content"))
        return False

    if _has_statement(statement):
        add("ai_use_statement", 1,
            "AI-use statement is not exported to QDPX")
    add("consent_records",
        count("SELECT COUNT(*) FROM consent_records"),
        "consent registry metadata is never exported to QDPX",
        "privacy_omitted")
    add("source_consents",
        count("SELECT COUNT(*) FROM source_consents"),
        "source consent links are never exported to QDPX",
        "privacy_omitted")
    add("consent_source_history",
        count("SELECT COUNT(*) FROM consent_source_history"),
        "consent source history is never exported to QDPX",
        "privacy_omitted")
    add("consent_tombstones",
        count("SELECT COUNT(*) FROM consent_tombstones"),
        "withdrawal tombstones are never exported to QDPX",
        "privacy_omitted")
    add("consent_cases",
        count("SELECT COUNT(*) FROM consent_cases"),
        "consent-to-case links are never exported to QDPX",
        "privacy_omitted")
    add("classifications",
        count("SELECT COUNT(*) FROM items WHERE type = 'classification'"),
        "classification kind/name grouping travels in qualix-extension.json",
        _ext_c("preserved_extension"))
    add("classification_members",
        count("SELECT COUNT(*) FROM classifications_members"),
        "classification memberships travel in qualix-extension.json",
        _ext_c("preserved_extension"))
    add("attribute_options",
        count("SELECT COUNT(*) FROM attribute_options"),
        "select option dictionaries travel in qualix-extension.json",
        _ext_c("preserved_extension"))
    add("attributes.select_types",
        count("""SELECT COUNT(*) FROM attributes
                 WHERE data_type IN ('single_select', 'multi_select',
                                     'integer')"""),
        "select/integer data types are flattened to Text/Float in Variables",
        _ext("partial"))
    add("relationship_types",
        count("SELECT COUNT(*) FROM items WHERE type = 'relationship_type'"),
        "typed relationship definitions travel in qualix-extension.json",
        _ext_c("preserved_extension"))
    add("links.typed",
        count("""SELECT COUNT(*) FROM links WHERE kind = 'relationship'
                 AND COALESCE(type_item_id, '') <> ''"""),
        "typed link identity travels in qualix-extension.json",
        ("partial" if redaction == "consented" and extension
         else _ext("preserved_extension")))
    add("links.see_also",
        count("SELECT COUNT(*) FROM links WHERE kind NOT IN ('relationship', 'memo_link')"),
        "see-also link kinds and anchor coordinates travel in qualix-extension.json",
        ("partial" if redaction == "consented" and extension
         else _ext("preserved_extension")))
    add("datasets",
        count("SELECT COUNT(*) FROM datasets"),
        "dataset layout/column mapping/row index is reduced to source text")
    add("dataset_columns",
        count("SELECT COUNT(*) FROM dataset_columns"),
        "dataset column roles and question metadata are not exported")
    add("dataset_rows",
        count("SELECT COUNT(*) FROM dataset_rows"),
        "dataset row/case/source index is not exported")
    add("dataset_row_attributes",
        count("SELECT COUNT(*) FROM dataset_row_attributes"),
        "dataset row provenance attributes are not exported")
    add("dataset_value_tracking",
        count("SELECT COUNT(*) FROM dataset_value_tracking"),
        "dataset value provenance tracking is not exported")
    add("dataset_inferred_options",
        count("SELECT COUNT(*) FROM dataset_inferred_options"),
        "dataset inferred option dictionaries are not exported")
    add("source.metadata",
        count("""SELECT COUNT(*) FROM sources WHERE
                 COALESCE(metadata, '{}') NOT IN ('{}', '')
                 OR format IN ('dataset', 'html', 'docx', 'markdown')"""),
        "source metadata travels in qualix-extension.json (masked where needed)",
        _ext("partial"))
    add("source_folders",
        count("""SELECT COUNT(*) FROM items WHERE type = 'folder'
                 AND id IN (SELECT parent_id FROM items WHERE type = 'source')"""),
        "source folder hierarchy is flattened in standard QDA-XML")
    add("items.flags",
        count("""SELECT COUNT(*) FROM items WHERE type IN ('code', 'source')
                 AND (COALESCE(system, 0) <> 0 OR COALESCE(readonly, 0) <> 0)"""),
        "system/readonly item flags are not exported")
    add("user_groups",
        count("SELECT COUNT(*) FROM user_groups"),
        "user groups and roles are not exported")
    add("user_group_members",
        count("SELECT COUNT(*) FROM user_group_members"),
        "user group memberships are not exported")
    add("merge_runs",
        count("SELECT COUNT(*) FROM merge_runs"),
        "merge history is not exported")
    add("code_recent",
        count("SELECT COUNT(*) FROM code_recent"),
        "per-user recent-code preferences are not exported")
    add("code_favorites",
        count("SELECT COUNT(*) FROM code_favorites"),
        "per-user code favorites are not exported")
    add("code_shortcuts",
        count("SELECT COUNT(*) FROM code_shortcuts"),
        "per-user code shortcuts are not exported")
    add("settings.workspace",
        1 if any(k in settings for k in (
            "share", "mcp", "privacy", "ai", "labels", "backup",
            "stop_words", "import_defaults")) else 0,
        "workspace/privacy/sharing/AI settings are not exported")
    # Source-region / annotation / dataset content included in the loss report
    # must never leak names; this report intentionally carries counts only.
    return {
        "format": "QDPX (QDA-XML 1.0)",
        "format_version": 2,
        "policy_version": "qualix-qdpx-extension-v2",
        "redaction": redaction,
        "extension": bool(extension),
        "generated_at": utcnow(),
        "project_modified_at": project.info().get("modified_at"),
        "items": losses,
        "total_count": sum(x["count"] for x in losses),
        "loss_total": sum(x["count"] for x in losses),
        "intentional_exclusions": [
            "consent_registry", "audit_trail", "command_journal",
            "per_user_preferences"],
    }

def _qdpx_allowed_memos(project: Project, allowed_source_ids: set[str]) -> set[str]:
    """Strict consented-share memo closure (mirrors exports.consented rules)."""
    memo_ids = [r["id"] for r in project.query(
        "SELECT id FROM items WHERE type = 'memo'")]
    memo_links: dict[str, set[str]] = {}
    for link in project.query(
            "SELECT from_item_id, to_item_id FROM links WHERE kind = 'memo_link'"):
        memo_links.setdefault(link["from_item_id"], set()).add(link["to_item_id"])
        memo_links.setdefault(link["to_item_id"], set()).add(link["from_item_id"])
    current_source_names = {
        r["id"]: r["name"] for r in project.query(
            "SELECT id, name FROM items WHERE type = 'source'")}
    allowed: set[str] = set()
    for mid in memo_ids:
        prov: set[str] = set()
        stale_name = False
        row = project.query_one(
            "SELECT s.metadata FROM sources s WHERE s.item_id = ?", (mid,))
        if row is not None:
            try:
                meta = json.loads(row["metadata"] or "{}")
            except (TypeError, ValueError):
                meta = None
            if isinstance(meta, dict) and meta.get("origin") == "ai_chat":
                raw_ids = meta.get("source_ids")
                if isinstance(raw_ids, list):
                    prov.update(sid for sid in raw_ids
                                if isinstance(sid, str) and sid)
                raw_names = meta.get("source_names")
                if isinstance(raw_names, dict):
                    for nsid, old_name in raw_names.items():
                        if not isinstance(nsid, str) or not isinstance(
                                old_name, str):
                            continue
                        if current_source_names.get(nsid) != old_name:
                            stale_name = True
                            break
        linked = memo_links.get(mid, set()) | prov
        if stale_name or not linked or not linked <= allowed_source_ids:
            continue
        cur = project.query_one("SELECT parent_id FROM items WHERE id = ?", (mid,))
        ok = True
        seen: set[str] = set()
        while cur is not None and cur["parent_id"] and cur["parent_id"] not in seen:
            pid = cur["parent_id"]
            seen.add(pid)
            prow = project.query_one(
                "SELECT id, type, parent_id FROM items WHERE id = ?", (pid,))
            if prow is None:
                break
            if prow["type"] in ("source", "memo", "case") \
                    and pid not in allowed_source_ids:
                ok = False
                break
            cur = prow
        if not ok:
            continue
        related = project.query(
            "SELECT from_item_id, to_item_id, kind FROM links "
            "WHERE kind != 'memo_link' AND (from_item_id = ? OR to_item_id = ?)",
            (mid, mid))
        for link in related:
            other = (link["to_item_id"] if link["from_item_id"] == mid
                     else link["from_item_id"])
            if other not in allowed_source_ids:
                ok = False
                break
        if ok:
            bound = project.query(
                "SELECT case_id FROM case_source_links WHERE source_id = ?",
                (mid,))
            for row in bound:
                if row["case_id"] not in allowed_source_ids:
                    ok = False
                    break
        if ok:
            allowed.add(mid)
    return allowed


def export_qdpx(project: Project, path: str | Path, *,
                loss_report_path: str | Path | None = None,
                redaction: str = "none") -> Path:
    """Write the project to a .qdpx (QDA-XML) archive.

    The archive includes ``qualix-loss-report.json`` describing data the codec
    cannot represent; pass *loss_report_path* to also write it beside the file.

    ``redaction`` supports ``none`` (full project), ``masked`` (pseudonymised
    names + PII patterns, remapped coding offsets, no original binary assets)
    and ``consented`` (only sources with active quotation/sharing consent plus
    strictly linked memos/codes; cases/variables omitted, no binary assets).
    """
    from .. import fileio
    from . import privacy as privacy_svc

    if not isinstance(redaction, str) or redaction.strip().lower() not in (
            "none", "masked", "consented"):
        raise ValueError("redaction must be one of: none, masked, consented")
    redaction = redaction.strip().lower()
    direct = redaction == "none"
    masked = redaction == "masked"
    consented = redaction == "consented"
    masker = privacy_svc.build_masker(project) if masked else (lambda v: v)

    def M(value: Any) -> Any:
        return masker(value) if isinstance(value, str) and value else value

    pseudo_by_id: dict[str, str] = {}
    if masked:
        pseudo_by_id = {
            row["source_id"]: privacy_svc.mask_pseudonym(row["pseudonym"])
            for row in privacy_svc.pseudonym_map(project)}
    allowed_sources: set[str] | None = None
    allowed_memo_ids: set[str] | None = None
    if consented:
        allowed_sources = (
            privacy_svc.consented_source_ids(project, purpose="quotation")
            | privacy_svc.consented_source_ids(project, purpose="sharing"))
        allowed_memo_ids = _qdpx_allowed_memos(project, allowed_sources)

    out = fileio.protect_project_output(project.path, path)
    loss_out = (fileio.protect_project_output(project.path, loss_report_path)
                if loss_report_path is not None else None)
    if loss_out is not None and fileio.same_output_path(loss_out, out):
        raise ValueError("loss report path must differ from the QDPX output path")

    info = project.info()
    users = project.query("SELECT * FROM users ORDER BY created_at")
    root = ET.Element(_q("Project"), {
        "name": M(info.get("title") or "Untitled"),
        "origin": "qualix",
        "creationDateTime": _parse_iso(info.get("created_at")),
        "modifyingUserGUID": users[0]["id"] if users else new_id(),
        "modifiedDateTime": _parse_iso(info.get("modified_at")),
    })
    if users:
        users_el = ET.SubElement(root, _q("Users"))
        for u in users:
            ET.SubElement(users_el, _q("User"), {
                "guid": u["id"], "name": M(u["name"] or "User"),
                "id": (M(u["account_name"]) if masked and u["account_name"]
                       else (u["account_name"] if direct and u["account_name"]
                             else (M(u["initials"]) if direct and u["initials"]
                                   else (u["initials"] if consented and u["initials"]
                                         else u["id"][:8])))),
            })

    # -- CodeBook -------------------------------------------------------
    codes = project.query(
        "SELECT * FROM items WHERE type = 'code' ORDER BY hierarchical_name")
    if consented and allowed_sources is not None:
        # Only codes actually used by the consented sources travel; an in-vivo
        # code named from an unconsented quotation must not leak through the
        # codebook.
        _src_list = sorted(allowed_sources)
        _used_codes: set[str] = set()
        for _si in range(0, len(_src_list), 400):
            _ch = _src_list[_si:_si + 400]
            _ph = ",".join("?" for _ in _ch)
            for _row in project.query(
                    f"SELECT DISTINCT code_id FROM coding_references "
                    f"WHERE source_id IN ({_ph}) AND code_id IS NOT NULL", _ch):
                _used_codes.add(_row["code_id"])
        _all_cb = {r["id"]: r["parent_id"] for r in project.query(
            "SELECT id, parent_id FROM items WHERE type IN ('code', 'folder')")}
        _include_codes: set[str] = set()
        for _cid in _used_codes:
            _cur: str | None = _cid
            while _cur and _cur in _all_cb and _cur not in _include_codes:
                _include_codes.add(_cur)
                _cur = _all_cb.get(_cur)
        codes = [c for c in codes if c["id"] in _include_codes]
        # An in-vivo code derived from an unconsented source must never leak
        # through the codebook, even when reused on a consented source or as
        # an ancestor of a consented code.
        _filtered_invivo: list[Any] = []
        for c in codes:
            try:
                _props = json.loads(c["props"] or "{}")
            except (TypeError, ValueError):
                _props = {}
            if isinstance(_props, dict) and _props.get("in_vivo"):
                _vs = _props.get("in_vivo_source_id")
                if _vs and _vs not in allowed_sources:
                    continue
            _filtered_invivo.append(c)
        codes = _filtered_invivo
    # Folder ancestors that contain codes (directly or via subfolders) are
    # exported as isCodable="false" nodes; REFI has no folder concept, and the
    # qualix extension sidecar preserves the folder/code distinction.
    codebook_nodes: list[dict[str, Any]] = []
    exported_node_ids: set[str] = set()
    if codes:
        code_ids = {c["id"] for c in codes}
        folders = [dict(r) for r in project.query(
            "SELECT * FROM items WHERE type = 'folder' "
            "ORDER BY hierarchical_name")]
        folder_ids = {f["id"] for f in folders}
        node_by_id: dict[str, dict[str, Any]] = {
            **{c["id"]: dict(c) for c in codes},
            **{f["id"]: f for f in folders},
        }
        children: dict[str | None, list[str]] = {}
        for nid, node in node_by_id.items():
            parent = node["parent_id"]
            if parent not in node_by_id:
                parent = None
            children.setdefault(parent, []).append(nid)

        def has_code_descendant(nid: str) -> bool:
            for kid in children.get(nid, []):
                if kid in code_ids or has_code_descendant(kid):
                    return True
            return False

        relevant_folders = {f["id"] for f in folders
                            if has_code_descendant(f["id"])}
        cb = ET.SubElement(root, _q("CodeBook"))
        codes_el = ET.SubElement(cb, _q("Codes"))

        def add_node(el: ET.Element, nid: str) -> None:
            node = node_by_id[nid]
            is_folder = nid not in code_ids
            attrs = {
                "guid": node["id"],
                "name": M(_restore_name(node["name"])),
                "isCodable": (
                    "false" if is_folder
                    else ("false" if (node.get("code_role") or "theme")
                          == "category" else "true")),
            }
            rgb = _rgb(node["color_argb"]) if not is_folder else None
            if rgb:
                attrs["color"] = rgb
            exported_node_ids.add(nid)
            node["_is_folder"] = is_folder
            codebook_nodes.append(node)
            xml_node = ET.SubElement(el, _q("Code"), attrs)
            if not is_folder and node["description"]:
                ET.SubElement(xml_node, _q("Description")).text = M(
                    node["description"])
            for kid in children.get(nid, []):
                if kid in code_ids or kid in relevant_folders:
                    add_node(xml_node, kid)

        for top in children.get(None, []):
            if top in code_ids or top in relevant_folders:
                add_node(codes_el, top)

    # -- Variables (classifications/attributes) -------------------------
    attrs = project.query("SELECT * FROM attributes ORDER BY classification_id, ordinal")
    var_type_map = {
        DataType.TEXT: "Text", DataType.NUMBER: "Float", DataType.BOOLEAN: "Boolean",
        DataType.DATE: "Date", DataType.SINGLE_SELECT: "Text",
        DataType.MULTI_SELECT: "Text",
    }
    var_el = None
    if attrs and not consented:
        var_el = ET.SubElement(root, _q("Variables"))
        for a in attrs:
            ET.SubElement(var_el, _q("Variable"), {
                "guid": a["id"], "name": M(_restore_name(a["name"])),
                "typeOfVariable": var_type_map.get(a["data_type"], "Text"),
            })

    # -- Cases ----------------------------------------------------------
    case_items = project.query(
        "SELECT * FROM items WHERE type = 'case' ORDER BY hierarchical_name")
    if case_items and not consented:
        case_tokens: dict[str, str] = {}
        if masked:
            case_tokens, _case_name_tokens = privacy_svc.case_pseudonym_map(
                project, masker=masker)
        cases_el = ET.SubElement(root, _q("Cases"))
        for c in case_items:
            case_name = (case_tokens.get(c["id"])
                         or M(_restore_name(c["name"])))
            case_el = ET.SubElement(cases_el, _q("Case"), {
                "guid": c["id"], "name": case_name})
            if c["description"]:
                ET.SubElement(case_el, _q("Description")).text = M(c["description"])
            for v in cases_svc.values_for_item(project, c["id"]):
                _add_variable_value(case_el, v, masker if masked else None)

    # -- Sources --------------------------------------------------------
    src_rows = project.query(
        """SELECT s.*, i.name, i.description, i.created_at AS item_created,
                  i.modified_at AS item_modified, i.created_by, i.modified_by
           FROM sources s JOIN items i ON i.id = s.item_id
           WHERE i.type = 'source' ORDER BY i.hierarchical_name""")
    archive_files: dict[str, bytes] = {}
    manifest_files: list[dict[str, Any]] = []
    unknown_media_containers = 0
    standard_ref_ids: set[str] = set()
    remapped_by_ref: dict[str, tuple[int, int]] = {}
    remapped_by_link: dict[str, tuple[int, int]] = {}
    remapped_link_anchors: dict[str, list[int | None]] = {}

    def _see_also_anchor_specs(item_id: str) -> list[tuple[str, str, int, int]]:
        specs: list[tuple[str, str, int, int]] = []
        for lrow in project.query(
                "SELECT * FROM links WHERE kind = 'see_also' "
                "AND (from_item_id = ? OR to_item_id = ?) ORDER BY id",
                (item_id, item_id)):
            if lrow["from_item_id"] == item_id and int(
                    lrow["from_length_x"] or 0) > 0:
                specs.append((lrow["id"], "from",
                              int(lrow["from_start_x"] or 0),
                              int(lrow["from_length_x"] or 0)))
            if lrow["to_item_id"] == item_id and int(
                    lrow["to_length_x"] or 0) > 0:
                specs.append((lrow["id"], "to",
                              int(lrow["to_start_x"] or 0),
                              int(lrow["to_length_x"] or 0)))
        return specs
    current_remap: dict[str, tuple[int, int]] = {}
    _binary_formats = {
        SourceFormat.PDF, SourceFormat.PICTURE,
        SourceFormat.AUDIO, SourceFormat.VIDEO,
    }
    if allowed_sources is not None:
        src_rows = [row for row in src_rows
                    if row["item_id"] in allowed_sources]
    if not direct:
        # Original binary assets cannot be masked; export text-bearing sources
        # only (their plain text is masked/consented as configured).
        src_rows = [row for row in src_rows
                    if (row["format"] or SourceFormat.TEXT) not in _binary_formats]
    exported_source_ids = [row["item_id"] for row in src_rows]
    _annotation_text_items = {
        r["item_id"] for r in project.query(
            "SELECT s.item_id FROM sources s JOIN items i "
            "ON i.id = s.item_id WHERE COALESCE(s.plain_text, '') <> ''")}
    _all_annotations = [
        dict(r) for r in project.query(
            "SELECT * FROM annotations ORDER BY item_id, start_x, id")
        if (not r["region_id"] if False else True)]
    _annotation_note_guid: dict[str, str] = {}
    for _ann in _all_annotations:
        aid = str(_ann.get("id") or "")
        _annotation_note_guid[aid] = (
            aid if _looks_like_uuid(aid) else new_id())
    remapped_by_annotation: dict[str, tuple[int, int]] = {}
    masked_text_by_source: dict[str, str] = {}

    def _source_annotations(item_id: str) -> list[dict[str, Any]]:
        if item_id not in _annotation_text_items:
            return []
        return [a for a in _all_annotations
                if a.get("item_id") == item_id
                and not a.get("region_id")]

    def _annotation_selection(container: ET.Element, ann: dict[str, Any],
                              object_id: str) -> None:
        start = int(ann.get("start_x") or 0)
        length = int(ann.get("length_x") or 0)
        if masked and ann["id"] in remapped_by_annotation:
            start, length = remapped_by_annotation[ann["id"]]
        end = start + max(0, length)
        sel_attrs: dict[str, str] = {
            "guid": new_id(), "name": "",
            "startPosition": str(start), "endPosition": str(end),
        }
        if ann.get("created_at"):
            sel_attrs["creationDateTime"] = str(ann["created_at"])
        if ann.get("created_by"):
            sel_attrs["creatingUser"] = str(ann["created_by"])
        sel = ET.SubElement(container, _q("PlainTextSelection"), sel_attrs)
        ET.SubElement(sel, _q("NoteRef"), {
            "targetGUID": _annotation_note_guid[ann["id"]]})

    def _standard_ref_rows(source_id: str):
        rows = [dict(r) for r in project.query(
            """SELECT r.* FROM coding_references r
               JOIN items ci ON ci.id = r.code_id AND ci.type = 'code'
               JOIN items si ON si.id = r.source_id AND si.type = 'source'
               WHERE r.source_id = ? AND r.region_id IS NULL
                 AND COALESCE(r.ref_type, 'coding') = 'coding'
                 AND r.start_y IS NULL
                 AND r.length_y IS NULL
                 AND r.start_z IS NULL
               ORDER BY r.start_x""", (source_id,))]
        # Project cell-region code references onto the readable response text.
        for r in project.query(
                """SELECT r.*, reg.start_x AS region_start
                   FROM coding_references r
                   JOIN regions reg ON reg.id = r.region_id AND reg.kind = 'cell'
                   JOIN items ci ON ci.id = r.code_id AND ci.type = 'code'
                   JOIN items si ON si.id = r.source_id AND si.type = 'source'
                   WHERE r.source_id = ?
                     AND COALESCE(r.ref_type, 'coding') = 'coding'
                     AND r.start_x >= 0 AND r.length_x > 0
                     AND r.start_x + r.length_x <= reg.length_x
                   ORDER BY reg.start_x + r.start_x, r.id""", (source_id,)):
            item = dict(r)
            item["start_x"] = int(r["region_start"] or 0) + int(r["start_x"] or 0)
            item["length_x"] = int(r["length_x"] or 0)
            rows.append(item)
        rows.sort(key=lambda r: (int(r["start_x"]), str(r["id"])))
        if not masked:
            return rows
        out = []
        for row in rows:
            item = dict(row)
            mapped = current_remap.get(row["id"])
            if mapped is not None:
                item["start_x"] = mapped[0]
                item["length_x"] = mapped[1]
            out.append(item)
        return out

    def _group_refs(refs):
        grouped: dict[tuple[int, int], list[Any]] = {}
        for r in refs:
            grouped.setdefault((r["start_x"], r["start_x"] + r["length_x"]), []).append(r)
        return sorted(grouped.items())

    def _add_codings(sel_el: ET.Element, group) -> None:
        for r in group:
            attrs = {"guid": r["id"], "creationDateTime": r["created_at"]}
            if r["created_by"]:
                attrs["creatingUser"] = r["created_by"]
            coding_el = ET.SubElement(sel_el, _q("Coding"), attrs)
            ET.SubElement(coding_el, _q("CodeRef"), {"targetGUID": r["code_id"]})

    def _add_plain_selections(container: ET.Element, source_id: str) -> None:
        refs = _standard_ref_rows(source_id)
        standard_ref_ids.update(r["id"] for r in refs)
        for (start, end), group in _group_refs(refs):
            sel = ET.SubElement(container, _q("PlainTextSelection"), {
                "guid": new_id(), "name": "",
                "startPosition": str(start), "endPosition": str(end),
            })
            _add_codings(sel, group)

    def _add_transcript_selections(container: ET.Element, source_id: str) -> None:
        refs = _standard_ref_rows(source_id)
        standard_ref_ids.update(r["id"] for r in refs)
        grouped = _group_refs(refs)
        positions = sorted({p for (start, end), _g in grouped for p in (start, end)})
        sync: dict[int, str] = {}
        for pos in positions:
            guid = new_id()
            sync[pos] = guid
            ET.SubElement(container, _q("SyncPoint"), {
                "guid": guid, "position": str(pos),
            })
        for (start, end), group in grouped:
            sel = ET.SubElement(container, _q("TranscriptSelection"), {
                "guid": new_id(), "name": "",
                "fromSyncPoint": sync[start], "toSyncPoint": sync[end],
            })
            _add_codings(sel, group)

    def _source_attrs(s: Any, asset_path: str | None = None) -> dict[str, str]:
        attrs = {
            "guid": s["item_id"], "name": _restore_name(s["name"]),
            "creationDateTime": s["item_created"],
            "modifiedDateTime": s["item_modified"],
        }
        if s["created_by"]:
            attrs["creatingUser"] = s["created_by"]
        if s["modified_by"]:
            attrs["modifyingUser"] = s["modified_by"]
        if asset_path:
            attrs["path"] = asset_path
            attrs["currentPath"] = asset_path
        return attrs

    if src_rows:
        sources_el = ET.SubElement(root, _q("Sources"))
        for src_row in src_rows:
            s = dict(src_row)
            fmt = s["format"] or SourceFormat.TEXT
            try:
                meta = json.loads(s["metadata"] or "{}")
            except (TypeError, ValueError):
                meta = {}
            filename = meta.get("source_file") if isinstance(meta, dict) else None
            asset_path = None
            content = s["content"]
            if content is None and s.get("blob_sha256"):
                blob_row = project.query_one(
                    "SELECT data FROM source_blobs WHERE sha256 = ?",
                    (s["blob_sha256"],))
                if blob_row is not None:
                    content = blob_row["data"]
            plain_out = s["plain_text"] or ""
            current_remap = {}
            if masked:
                raw_text = s["plain_text"] or ""
                all_refs = [dict(r) for r in project.query(
                    "SELECT id, start_x, length_x FROM coding_references "
                    "WHERE source_id = ? AND region_id IS NULL "
                    "ORDER BY start_x, id", (s["item_id"],))]
                all_refs.extend(dict(r) for r in project.query(
                    """SELECT r.id,
                              reg.start_x + r.start_x AS start_x,
                              r.length_x AS length_x
                       FROM coding_references r
                       JOIN regions reg ON reg.id = r.region_id
                            AND reg.kind = 'cell'
                       WHERE r.source_id = ?
                         AND COALESCE(r.ref_type, 'coding') = 'coding'
                         AND r.start_x >= 0 AND r.length_x > 0
                         AND r.start_x + r.length_x <= reg.length_x
                       ORDER BY start_x, r.id""", (s["item_id"],)))
                all_refs.sort(key=lambda r: (int(r["start_x"]), str(r["id"])))
                span_links = project.query(
                    "SELECT id, start_x, length_x FROM case_source_links "
                    "WHERE source_id = ? AND link_kind = 'span' "
                    "AND start_x IS NOT NULL AND length_x IS NOT NULL "
                    "ORDER BY id", (s["item_id"],))
                spans = [(int(r["start_x"] or 0),
                          int(r["start_x"] or 0) + int(r["length_x"] or 0))
                         for r in all_refs]
                spans.extend(
                    (int(r["start_x"] or 0),
                     int(r["start_x"] or 0) + int(r["length_x"] or 0))
                    for r in span_links)
                ann_for_mask = _source_annotations(s["item_id"])
                spans.extend(
                    (int(a.get("start_x") or 0),
                     int(a.get("start_x") or 0) + int(a.get("length_x") or 0))
                    for a in ann_for_mask)
                se_specs = _see_also_anchor_specs(s["item_id"])
                spans.extend((st, st + ln) for _lid, _side, st, ln in se_specs)
                plain_out, mapped_spans = privacy_svc.mask_text_with_positions(
                    project, raw_text, spans)
                spans_now = [(ms, max(0, me - ms)) for ms, me in mapped_spans]
                if not unicodedata.is_normalized("NFC", plain_out):
                    nfc_map = _nfc_span_mapper(plain_out)
                    plain_out = unicodedata.normalize("NFC", plain_out)
                    spans_now = [
                        (lambda r: (r[0], max(0, r[1] - r[0])))(
                            nfc_map(ms, ms + ml))
                        for ms, ml in spans_now]
                ref_count = len(all_refs)
                for ref_row, (ms, width) in zip(all_refs, spans_now[:ref_count]):
                    width = max(0, int(width))
                    current_remap[ref_row["id"]] = (ms, width)
                    remapped_by_ref[ref_row["id"]] = (ms, width)
                link_count = len(span_links)
                for link_row, (ms, width) in zip(
                        span_links, spans_now[ref_count:ref_count + link_count]):
                    remapped_by_link[link_row["id"]] = (ms, max(0, int(width)))
                _ann_end = ref_count + link_count + len(ann_for_mask)
                for ann_row, (ms, width) in zip(
                        ann_for_mask,
                        spans_now[ref_count + link_count:_ann_end]):
                    remapped_by_annotation[ann_row["id"]] = (
                        ms, max(0, int(width)))
                for (lid, side, _st, _ln), (ms, width) in zip(
                        se_specs, spans_now[_ann_end:_ann_end + len(se_specs)]):
                    arr = remapped_link_anchors.setdefault(
                        lid, [None, None, None, None])
                    if side == "from":
                        arr[0] = ms
                        arr[1] = max(0, int(width))
                    else:
                        arr[2] = ms
                        arr[3] = max(0, int(width))
                masked_text_by_source[s["item_id"]] = plain_out
                s["name"] = pseudo_by_id.get(s["item_id"], M(s["name"]))
                s["description"] = M(s["description"])
            if content is not None and direct:
                raw = bytes(content)
                suffix, container = _qdpx_asset_extension(fmt, raw, meta, filename)
                if container is None and fmt in (
                        SourceFormat.PDF, SourceFormat.PICTURE,
                        SourceFormat.AUDIO, SourceFormat.VIDEO):
                    unknown_media_containers += 1
                asset_path = f"Sources/files/{s['item_id']}{suffix.lower()}"
                archive_files[asset_path] = raw
                manifest_entry = {
                    "source_id": s["item_id"],
                    "format": fmt,
                    "filename": filename or f"{s['name']}{suffix}",
                    "path": asset_path,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "size": len(raw),
                }
                if container:
                    manifest_entry["container"] = container
                manifest_files.append(manifest_entry)

            if fmt == SourceFormat.PDF:
                el = ET.SubElement(sources_el, _q("PDFSource"), _source_attrs(s, asset_path))
                if s["description"]:
                    ET.SubElement(el, _q("Description")).text = s["description"]
                rep_attrs = {"guid": new_id(), "name": s["name"]}
                if s["created_by"]:
                    rep_attrs["creatingUser"] = s["created_by"]
                rep = ET.SubElement(el, _q("Representation"), rep_attrs)
                ET.SubElement(rep, _q("PlainTextContent")).text = plain_out
                _add_plain_selections(rep, s["item_id"])
                for ann in _source_annotations(s["item_id"]):
                    _annotation_selection(rep, ann, s["item_id"])
            elif fmt == SourceFormat.PICTURE:
                el = ET.SubElement(sources_el, _q("PictureSource"), _source_attrs(s, asset_path))
                if s["description"]:
                    ET.SubElement(el, _q("Description")).text = s["description"]
                td_attrs = {"guid": new_id(), "name": s["name"]}
                if s["created_by"]:
                    td_attrs["creatingUser"] = s["created_by"]
                td = ET.SubElement(el, _q("TextDescription"), td_attrs)
                ET.SubElement(td, _q("PlainTextContent")).text = plain_out
                _add_plain_selections(td, s["item_id"])
                for ann in _source_annotations(s["item_id"]):
                    _annotation_selection(td, ann, s["item_id"])
            elif fmt in (SourceFormat.AUDIO, SourceFormat.VIDEO):
                tag = "AudioSource" if fmt == SourceFormat.AUDIO else "VideoSource"
                el = ET.SubElement(sources_el, _q(tag), _source_attrs(s, asset_path))
                if s["description"]:
                    ET.SubElement(el, _q("Description")).text = s["description"]
                tr_attrs = {"guid": new_id(), "name": "Transcript"}
                tr = ET.SubElement(el, _q("Transcript"), tr_attrs)
                ET.SubElement(tr, _q("PlainTextContent")).text = plain_out
                _add_transcript_selections(tr, s["item_id"])
            else:
                el = ET.SubElement(sources_el, _q("TextSource"), _source_attrs(s))
                if s["description"]:
                    ET.SubElement(el, _q("Description")).text = s["description"]
                ET.SubElement(el, _q("PlainTextContent")).text = plain_out
                _add_plain_selections(el, s["item_id"])
                for ann in _source_annotations(s["item_id"]):
                    _annotation_selection(el, ann, s["item_id"])
            if not consented:
                for v in cases_svc.values_for_item(project, s["item_id"]):
                    _add_variable_value(el, v, masker if masked else None)

    # -- Notes (memos) --------------------------------------------------
    memos = project.query(
        """SELECT s.*, i.name, i.description, i.created_at AS item_created,
                  i.modified_at AS item_modified, i.created_by, i.modified_by
           FROM sources s JOIN items i ON i.id = s.item_id
           WHERE i.type = 'memo' ORDER BY i.hierarchical_name""")
    if allowed_memo_ids is not None:
        memos = [m for m in memos if m["item_id"] in allowed_memo_ids]
    exported_memo_ids = [m["item_id"] for m in memos]
    exported_case_ids = ([c["id"] for c in case_items] if not consented else [])
    exported_guids = (
        {c["id"] for c in codes} | set(exported_source_ids)
        | set(exported_memo_ids) | set(exported_case_ids))
    _exported_annotation_rows: list[dict[str, Any]] = []
    for _ann in _all_annotations:
        _item = _ann.get("item_id")
        if _item not in _annotation_text_items:
            continue
        if _item in exported_source_ids or _item in exported_memo_ids \
                or (not consented and _item in exported_guids):
            if _ann.get("region_id"):
                continue
            _exported_annotation_rows.append(_ann)
    if memos or _exported_annotation_rows:
        notes_el = ET.SubElement(root, _q("Notes"))
        for m in memos:
            nattrs = {
                "guid": m["item_id"], "name": M(_restore_name(m["name"])),
                "creationDateTime": m["item_created"],
                "modifiedDateTime": m["item_modified"],
            }
            if m["created_by"]:
                nattrs["creatingUser"] = m["created_by"]
            if m["modified_by"]:
                nattrs["modifyingUser"] = m["modified_by"]
            note = ET.SubElement(notes_el, _q("Note"), nattrs)
            memo_text = m["plain_text"] or ""
            if masked:
                memo_refs = project.query(
                    "SELECT id, start_x, length_x FROM coding_references "
                    "WHERE source_id = ? AND region_id IS NULL "
                    "ORDER BY start_x, id", (m["item_id"],))
                spans = [(int(r["start_x"] or 0),
                          int(r["start_x"] or 0) + int(r["length_x"] or 0))
                         for r in memo_refs]
                memo_ann_for_mask = _source_annotations(m["item_id"])
                spans.extend(
                    (int(a.get("start_x") or 0),
                     int(a.get("start_x") or 0) + int(a.get("length_x") or 0))
                    for a in memo_ann_for_mask)
                memo_se_specs = _see_also_anchor_specs(m["item_id"])
                spans.extend((st, st + ln)
                             for _lid, _side, st, ln in memo_se_specs)
                memo_text, mapped_spans = privacy_svc.mask_text_with_positions(
                    project, memo_text, spans)
                spans_now = [(ms, max(0, me - ms)) for ms, me in mapped_spans]
                if not unicodedata.is_normalized("NFC", memo_text):
                    nfc_map = _nfc_span_mapper(memo_text)
                    memo_text = unicodedata.normalize("NFC", memo_text)
                    spans_now = [
                        (lambda r: (r[0], max(0, r[1] - r[0])))(
                            nfc_map(ms, ms + ml))
                        for ms, ml in spans_now]
                for ref_row, (ms, width) in zip(
                        memo_refs, spans_now[:len(memo_refs)]):
                    remapped_by_ref[ref_row["id"]] = (ms, max(0, int(width)))
                _memo_ann_end = len(memo_refs) + len(memo_ann_for_mask)
                for ann_row, (ms, width) in zip(
                        memo_ann_for_mask,
                        spans_now[len(memo_refs):_memo_ann_end]):
                    remapped_by_annotation[ann_row["id"]] = (
                        ms, max(0, int(width)))
                for (lid, side, _st, _ln), (ms, width) in zip(
                        memo_se_specs,
                        spans_now[_memo_ann_end:_memo_ann_end + len(memo_se_specs)]):
                    arr = remapped_link_anchors.setdefault(
                        lid, [None, None, None, None])
                    if side == "from":
                        arr[0] = ms
                        arr[1] = max(0, int(width))
                    else:
                        arr[2] = ms
                        arr[3] = max(0, int(width))
            ET.SubElement(note, _q("PlainTextContent")).text = memo_text
            for ann in _source_annotations(m["item_id"]):
                _annotation_selection(note, ann, m["item_id"])
        for _ann in _exported_annotation_rows:
            _note_guid = _annotation_note_guid[str(_ann["id"])]
            nattrs = {"guid": _note_guid, "name": "Annotation",
                      "creationDateTime": str(_ann.get("created_at") or utcnow()),
                      "modifiedDateTime": str(_ann.get("modified_at") or _ann.get("created_at") or utcnow())}
            if _ann.get("created_by"):
                nattrs["creatingUser"] = str(_ann["created_by"])
            if _ann.get("modified_by"):
                nattrs["modifyingUser"] = str(_ann["modified_by"])
            anote = ET.SubElement(notes_el, _q("Note"), nattrs)
            atext = str(_ann.get("text") or "")
            if masked:
                atext = M(atext)
            ET.SubElement(anote, _q("PlainTextContent")).text = atext

    # -- Links (relationships + see-also) -------------------------------
    extension_links: list[dict[str, Any]] = []
    link_rows = project.query("SELECT * FROM links ORDER BY created_at")
    if not direct:
        link_rows = [l for l in link_rows
                     if l["from_item_id"] in exported_guids
                     and l["to_item_id"] in exported_guids]
    if link_rows:
        links_el = ET.SubElement(root, _q("Links"))
        for l in link_rows:
            name = l["name"] or ""
            if not name and l["type_item_id"]:
                rt = items_svc.get(project, l["type_item_id"])
                name = rt["name"] if rt else ""
            ET.SubElement(links_el, _q("Link"), {
                "guid": l["id"], "name": M(name), "direction": "OneWay",
                "originGUID": l["from_item_id"], "targetGUID": l["to_item_id"],
            })
            if l["type_item_id"] or l["kind"] != "relationship":
                _la = remapped_link_anchors.get(l["id"]) if masked else None
                def _lc(idx: int, col: str) -> int:
                    if _la is not None and _la[idx] is not None:
                        return int(_la[idx] or 0)
                    return int(l[col] or 0)
                extension_links.append({
                    "from_guid": l["from_item_id"],
                    "to_guid": l["to_item_id"],
                    "name": M(l["name"] or ""),
                    "effective_name": M(name),
                    "kind": l["kind"],
                    "type_guid": l["type_item_id"],
                    "description": M(l["description"] or ""),
                    "from_start_x": _lc(0, "from_start_x"),
                    "from_length_x": _lc(1, "from_length_x"),
                    "to_start_x": _lc(2, "to_start_x"),
                    "to_length_x": _lc(3, "to_length_x"),
                })

    # -- Sets -----------------------------------------------------------
    set_rows = project.query(
        "SELECT s.*, i.name FROM sets s JOIN items i ON i.id = s.item_id ORDER BY i.name")
    if set_rows:
        sets_el: ET.Element | None = None
        for st in set_rows:
            if st["kind"] != "static":
                continue
            members = project.query(
                """SELECT m.item_id, i.type FROM set_members m
                   JOIN items i ON i.id = m.item_id
                   WHERE m.set_id = ? ORDER BY m.ordinal""", (st["item_id"],))
            visible_members = [r for r in members
                               if r["type"] in ("code", "source", "memo")
                               and (direct or r["item_id"] in exported_guids)]
            if not direct and not visible_members:
                continue
            if sets_el is None:
                sets_el = ET.SubElement(root, _q("Sets"))
            set_el = ET.SubElement(sets_el, _q("Set"), {
                "guid": st["item_id"], "name": M(_restore_name(st["name"]))})
            for kind, tag in (("code", "MemberCode"), ("source", "MemberSource"),
                              ("memo", "MemberNote")):
                for r in visible_members:
                    if r["type"] == kind:
                        ET.SubElement(set_el, _q(tag), {"targetGUID": r["item_id"]})

    if info.get("description") and not consented:
        ET.SubElement(root, _q("Description")).text = M(info["description"])

    report = export_loss_report(
        project, redaction=redaction, extension=True)
    if unknown_media_containers:
        report["items"].append({
            "entity": "source_media_container",
            "count": int(unknown_media_containers),
            "reason": "unknown_container",
            "disposition": "not_representable",
        })
        report["total_count"] = sum(x["count"] for x in report["items"])
        report["loss_total"] = report["total_count"]
    report_bytes = json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8")

    ET.register_namespace("", QDA_NS)
    xml_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    # XML parsers normalize literal CR/CRLF to LF.  Escape CR as a character
    # reference so CRLF source text (and therefore all coded spans) survives
    # a QDPX round-trip byte-for-byte.
    xml_bytes = xml_bytes.replace(b"\r", b"&#13;")

    extension_refs: list[dict[str, Any]] = []
    exported_source_set = set(exported_source_ids)
    for r in project.query(
            """SELECT r.*, reg.start_x AS region_start,
                      reg.kind AS region_kind, reg.source_id AS region_source_id
               FROM coding_references r
               LEFT JOIN regions reg ON reg.id = r.region_id
               ORDER BY r.source_id, r.start_x, r.id"""):
        if r["id"] in standard_ref_ids:
            continue
        source_guid = r["source_id"]
        if r["region_id"] is not None:
            # Cell-region references not exported as standard selections
            # (for example case-target evidence) are projected onto the
            # readable response source and round-trip through the extension.
            if r["region_kind"] != "cell":
                continue
            source_guid = r["region_source_id"] or source_guid
            proj_x = int(r["region_start"] or 0) + int(r["start_x"] or 0)
            proj_len = int(r["length_x"] or 0)
            if proj_x < 0 or proj_len <= 0:
                continue
        else:
            proj_x, proj_len = r["start_x"], r["length_x"]
        if not direct and (source_guid not in exported_guids
                           or r["code_id"] not in exported_guids):
            continue
        start_x, length_x = proj_x, proj_len
        if masked and r["id"] in remapped_by_ref:
            start_x, length_x = remapped_by_ref[r["id"]]
        extension_refs.append({
            "id": r["id"],
            "source_guid": source_guid,
            "code_guid": r["code_id"],
            "source_id": source_guid,
            "code_id": r["code_id"],
            "region_id": None,
            "ref_type": r["ref_type"],
            "start_x": start_x, "length_x": length_x,
            "start_y": r["start_y"], "length_y": r["length_y"],
            "start_z": r["start_z"], "cluster_id": r["cluster_id"],
            "of_x": r["of_x"],
            "created_at": r["created_at"], "modified_at": r["modified_at"],
            "created_by": r["created_by"], "modified_by": r["modified_by"],
            "ai_suggestion_id": r["ai_suggestion_id"],
        })
    code_authors = {
        c["id"]: c["created_by"] for c in codes if c["created_by"]
    }
    extension_case_links: list[dict[str, Any]] = []
    for row in project.query(
            "SELECT * FROM case_source_links ORDER BY id"):
        if not direct and (row["case_id"] not in exported_guids
                           or row["source_id"] not in exported_guids):
            continue
        link_start, link_length = row["start_x"], row["length_x"]
        if masked and row["id"] in remapped_by_link:
            link_start, link_length = remapped_by_link[row["id"]]
        extension_case_links.append({
            "id": row["id"],
            "case_guid": row["case_id"],
            "source_guid": row["source_id"],
            "link_kind": row["link_kind"],
            "start_x": link_start, "length_x": link_length,
            "start_y": row["start_y"], "length_y": row["length_y"],
            "start_z": row["start_z"], "length_z": row["length_z"],
            "created_at": row["created_at"], "modified_at": row["modified_at"],
        })
    code_metadata: dict[str, dict[str, Any]] = {}
    for node in codebook_nodes:
        is_folder = bool(node.get("_is_folder"))
        meta: dict[str, Any] = {
            "kind": "folder" if is_folder else "code",
        }
        if is_folder:
            meta["role"] = None
            meta["aggregate"] = False
            meta["nickname"] = ""
        else:
            meta["role"] = node.get("code_role") or "theme"
            meta["aggregate"] = bool(node.get("aggregate"))
            nickname = node.get("nickname") or ""
            meta["nickname"] = M(nickname) if masked and nickname else nickname
        meta["ordinal"] = int(node.get("ordinal") or 0)
        meta["color_argb"] = node.get("color_argb")
        code_metadata[node["id"]] = meta
    extension_annotations = []
    for ann in _exported_annotation_rows:
        ann_text = str(ann.get("text") or "")
        if masked:
            ann_text = M(ann_text)
        start_x = int(ann.get("start_x") or 0)
        length_x = int(ann.get("length_x") or 0)
        if masked and ann["id"] in remapped_by_annotation:
            start_x, length_x = remapped_by_annotation[ann["id"]]
        extension_annotations.append({
            "id": ann["id"],
            "note_guid": _annotation_note_guid[str(ann["id"])],
            "item_guid": ann.get("item_id"),
            "text": ann_text,
            "region_id": ann.get("region_id"),
            "start_x": start_x, "length_x": length_x,
            "created_at": ann.get("created_at"),
            "modified_at": ann.get("modified_at"),
            "created_by": ann.get("created_by"),
            "modified_by": ann.get("modified_by"),
        })
    exported_ref_ids = set(standard_ref_ids) | {r["id"] for r in extension_refs}
    extension_ai_runs: list[dict[str, Any]] = []
    extension_ai_suggestions: list[dict[str, Any]] = []
    if not consented:
        ai_sugg_rows = [dict(r) for r in project.query(
            "SELECT * FROM ai_suggestions ORDER BY created_at, id")]
        _ref_creator_rows = project.query(
            "SELECT id, created_by FROM coding_references")
        _ref_creators = {r["id"]: r["created_by"] for r in _ref_creator_rows}
        wanted_runs: set[str] = set()
        for sg in ai_sugg_rows:
            if sg.get("coding_reference_id") not in exported_ref_ids:
                continue
            sug_start = int(sg.get("start_x") or 0)
            sug_length = int(sg.get("length_x") or 0)
            sug_quote = sg.get("quote") or ""
            if masked:
                mapped_sug = remapped_by_ref.get(sg.get("coding_reference_id"))
                masked_source = masked_text_by_source.get(sg["source_id"])
                if mapped_sug is None or masked_source is None:
                    # No safely masked span is available for this provenance
                    # row; omit it rather than leak an unmasked quote fragment.
                    continue
                sug_start, sug_length = mapped_sug
                sug_quote = masked_source[
                    sug_start:sug_start + max(0, sug_length)]
            wanted_runs.add(sg["run_id"])
            extension_ai_suggestions.append({
                "id": sg["id"], "run_id": sg["run_id"],
                "source_guid": sg["source_id"],
                "code_guid": sg.get("code_id"),
                "start_x": sug_start, "length_x": sug_length,
                "quote": sug_quote,
                "rationale": M(sg.get("rationale") or "") if masked else (sg.get("rationale") or ""),
                "confidence": sg.get("confidence"),
                "status": sg.get("status"), "grounded": sg.get("grounded"),
                "source_hash": sg.get("source_hash"),
                "coding_reference_guid": sg.get("coding_reference_id"),
                "linked_ref_created_by": _ref_creators.get(
                    sg.get("coding_reference_id")),
                "created_at": sg.get("created_at"),
                "updated_at": sg.get("updated_at"),
                "decided_by": sg.get("decided_by"),
                "decided_at": sg.get("decided_at"),
                "decision_note": M(sg.get("decision_note") or "") if masked else (sg.get("decision_note") or ""),
            })
        if wanted_runs:
            ph = ",".join("?" for _ in wanted_runs)
            for run in project.query(
                    f"SELECT * FROM ai_runs WHERE id IN ({ph}) ORDER BY created_at, id",
                    sorted(wanted_runs)):
                rd = dict(run)
                extension_ai_runs.append({
                    "id": rd["id"],
                    "provider": ("[masked]" if masked
                                 else rd.get("provider")),
                    "model": ("[masked]" if masked else rd.get("model")),
                    "prompt_name": M(rd.get("prompt_name") or "") if masked else rd.get("prompt_name"),
                    "prompt_hash": rd.get("prompt_hash"),
                    "params": "{}", "source_id": rd.get("source_id"),
                    "source_hash": rd.get("source_hash"),
                    "output": "{}" if masked else (rd.get("output") or ""),
                    "tokens_in": rd.get("tokens_in"),
                    "tokens_out": rd.get("tokens_out"),
                    "cost_usd": rd.get("cost_usd"), "status": rd.get("status"),
                    "created_at": rd.get("created_at"), "created_by": rd.get("created_by"),
                })
    def _mask_json(value: Any) -> Any:
        if not masked:
            return value
        if isinstance(value, str):
            return M(value)
        if isinstance(value, list):
            return [_mask_json(x) for x in value]
        if isinstance(value, dict):
            return {(M(k) if isinstance(k, str) else k): _mask_json(v)
                    for k, v in value.items()}
        return value

    # Source metadata and regions: preserved for qualix round-trips, while
    # never leaking masked strings into standard QDA-XML.
    extension_source_ext: list[dict[str, Any]] = []
    for src_row in src_rows:
        srow = dict(src_row)
        try:
            smeta = json.loads(srow["metadata"] or "{}")
        except (TypeError, ValueError):
            smeta = {}
        if not isinstance(smeta, dict):
            smeta = {}
        region_rows = [dict(r) for r in project.query(
            "SELECT kind, ordinal, start_x, length_x, start_y, length_y, "
            "start_z, text, properties, entire FROM regions "
            "WHERE source_id = ? ORDER BY ordinal, id", (srow["item_id"],))]
        regions_out: list[dict[str, Any]] = []
        for rr in region_rows:
            try:
                props = json.loads(rr.get("properties") or "{}")
            except (TypeError, ValueError):
                props = {}
            regions_out.append({
                "kind": rr.get("kind") or "transcript",
                "ordinal": rr.get("ordinal") or 0,
                "start_x": rr.get("start_x") or 0,
                "length_x": rr.get("length_x") or 0,
                "start_y": rr.get("start_y"),
                "length_y": rr.get("length_y"),
                "start_z": rr.get("start_z"),
                "text": M(rr.get("text") or "") if masked else (rr.get("text") or ""),
                "properties": _mask_json(props),
                "entire": bool(rr.get("entire")),
            })
        extension_source_ext.append({
            "source_guid": srow["item_id"],
            "format": srow["format"],
            "metadata": _mask_json(smeta),
            "regions": regions_out,
        })

    extension_classifications: list[dict[str, Any]] = []
    extension_attributes: list[dict[str, Any]] = []
    extension_relationship_types: list[dict[str, Any]] = []
    if not consented:
        for cls in project.query(
                "SELECT * FROM items WHERE type = 'classification' "
                "ORDER BY hierarchical_name, id"):
            members = [r["item_id"] for r in project.query(
                "SELECT item_id FROM classifications_members "
                "WHERE classification_id = ? ORDER BY item_id", (cls["id"],))
                if r["item_id"] in exported_guids]
            extension_classifications.append({
                "id": cls["id"],
                "name": M(_restore_name(cls["name"])) if masked else _restore_name(cls["name"]),
                "kind": cls["subtype"] or "case",
                "description": M(cls["description"] or "") if masked else (cls["description"] or ""),
                "ordinal": cls["ordinal"],
                "created_at": cls["created_at"], "modified_at": cls["modified_at"],
                "created_by": cls["created_by"],
                "members": members,
            })
        for attr in project.query(
                "SELECT * FROM attributes ORDER BY classification_id, ordinal, id"):
            opts = []
            for opt in project.query(
                    "SELECT * FROM attribute_options WHERE attribute_id = ? "
                    "ORDER BY ordinal, id", (attr["id"],)):
                opts.append({
                    "id": opt["id"],
                    "label": M(opt["label"]) if masked else opt["label"],
                    "value_key": (M(opt["value_key"])
                                  if masked and opt["value_key"] is not None
                                  else opt["value_key"]),
                    "ordinal": opt["ordinal"],
                    "color_argb": opt["color_argb"],
                    "option_kind": opt["option_kind"],
                    "active": opt["active"],
                })
            extension_attributes.append({
                "id": attr["id"],
                "classification_id": attr["classification_id"],
                "name": M(_restore_name(attr["name"])) if masked else _restore_name(attr["name"]),
                "data_type": attr["data_type"],
                "ordinal": attr["ordinal"],
                "description": M(attr["description"] or "") if masked else (attr["description"] or ""),
                "options": opts,
            })
        for rt in project.query(
                "SELECT * FROM items WHERE type = 'relationship_type' "
                "ORDER BY hierarchical_name, id"):
            extension_relationship_types.append({
                "id": rt["id"], "name": M(rt["name"]) if masked else rt["name"],
                "description": M(rt["description"] or "") if masked else (rt["description"] or ""),
                "parent_id": rt["parent_id"], "ordinal": rt["ordinal"],
            })

    extension_ai_grounding: list[dict[str, Any]] = []
    extension_ai_decisions: list[dict[str, Any]] = []
    if extension_ai_suggestions and not consented:
        _exported_sids = {str(x["id"]) for x in extension_ai_suggestions}
        _sug_meta = {str(x["id"]): x for x in extension_ai_suggestions}
        _exported_settings = project.settings()
        _decision_logs: list[Any] = []
        if isinstance(_exported_settings.get("ai_decisions"), list):
            _decision_logs.append(_exported_settings["ai_decisions"])
        _legacy_auto = (_exported_settings.get("ai") or {}).get("autonomy") \
            if isinstance(_exported_settings.get("ai"), dict) else None
        if isinstance(_legacy_auto, dict) and isinstance(
                _legacy_auto.get("decisions"), list):
            _decision_logs.append(_legacy_auto["decisions"])
        _covered_confirmed: set[str] = set()
        for _dec_log in _decision_logs:
            for dec in _dec_log:
                if not isinstance(dec, dict) or str(
                        dec.get("suggestion_id") or "") not in _exported_sids:
                    continue
                _sid = str(dec.get("suggestion_id"))
                if dec.get("decision") == "confirmed":
                    _covered_confirmed.add(_sid)
                extension_ai_decisions.append({
                    "decision_id": dec.get("decision_id") or dec.get("id"),
                    "suggestion_id": _sid,
                    "run_id": dec.get("run_id") or _sug_meta.get(
                        _sid, {}).get("run_id"),
                    "source_id": dec.get("source_id") or _sug_meta.get(
                        _sid, {}).get("source_guid"),
                    "code_id": dec.get("code_id") or _sug_meta.get(
                        _sid, {}).get("code_guid"),
                    "decision_source": dec.get("decision_source"),
                    "decision": dec.get("decision"),
                    "at": dec.get("at"),
                    "decided_by": dec.get("decided_by") or dec.get("user_id"),
                })
        # Legacy projects may only have append-only audit confirmation
        # events; carry those confirmation sources across a round-trip.
        for _ev in project.query(
                "SELECT id, occurred_at, user_id, item_id, detail FROM event_log "
                "WHERE event_type = 'ai.suggestion_confirmed' ORDER BY seq ASC"):
            try:
                _det = json.loads(_ev["detail"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(_det, dict):
                continue
            _sid = str(_det.get("suggestion_id") or "")
            if _sid not in _exported_sids or _sid in _covered_confirmed:
                continue
            _meta = _sug_meta.get(_sid, {})
            extension_ai_decisions.append({
                "decision_id": _ev["id"],
                "suggestion_id": _sid,
                "run_id": _meta.get("run_id"),
                "source_id": _meta.get("source_guid") or _ev["item_id"],
                "code_id": _det.get("code_id") or _meta.get("code_guid"),
                "decision_source": _det.get("decision_source") or "human",
                "decision": "confirmed",
                "at": _ev["occurred_at"],
                "decided_by": _det.get("decided_by") or _ev["user_id"],
            })
    if extension_ai_suggestions and not consented:
        wanted_sids = {str(x["id"]) for x in extension_ai_suggestions}
        if wanted_sids:
            ph = ",".join("?" for _ in wanted_sids)
            for gc in project.query(
                    f"SELECT * FROM ai_grounding_checks "
                    f"WHERE suggestion_id IN ({ph}) ORDER BY checked_at, id",
                    sorted(wanted_sids)):
                gcd = dict(gc)
                extension_ai_grounding.append({
                    "id": gcd["id"], "suggestion_id": gcd["suggestion_id"],
                    "method": gcd.get("method") or "exact",
                    "matched": bool(gcd.get("matched")),
                    "coverage": gcd.get("coverage", 0),
                    "detail": (M(gcd.get("detail") or "{}")
                               if masked else (gcd.get("detail") or "{}")),
                    "checked_at": gcd.get("checked_at"),
                })

    extension = {
        "version": 2,
        "origin": "qualix",
        "redaction": redaction,
        "files": manifest_files,
        "references": extension_refs,
        "case_source_links": extension_case_links,
        "code_authors": code_authors,
        "code_metadata": code_metadata,
        "annotations": extension_annotations,
        "ai_runs": extension_ai_runs,
        "ai_suggestions": extension_ai_suggestions,
        "ai_grounding_checks": extension_ai_grounding,
        "ai_decisions": extension_ai_decisions,
        "classifications": extension_classifications,
        "attributes": extension_attributes,
        "relationship_types": extension_relationship_types,
        "links_ext": extension_links,
        "source_extensions": extension_source_ext,
    }
    extension_bytes = json.dumps(extension, ensure_ascii=False, indent=2).encode("utf-8")

    # Keep the conventional QDA-XML element order (Project/CodeBook/...);
    # zip project.qde plus a Sources/ folder entry for interop tools that
    # expect it.
    fd, tmp_name = fileio.temp_file_for(out)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("project.qde", xml_bytes)
            zf.writestr("Sources/", b"")
            for path, data in sorted(archive_files.items()):
                zf.writestr(path, data)
            zf.writestr("qualix-extension.json", extension_bytes)
            zf.writestr("qualix-loss-report.json", report_bytes)
        os.replace(tmp, out)
        tmp = None
    finally:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass
    # Write the optional loss report only after the main archive is committed,
    # so a failed archive build never leaves a misleading fresh loss report.
    if loss_out is not None:
        fileio.atomic_write_bytes(loss_out, report_bytes)
    return out


def _add_variable_value(parent: ET.Element, v: dict[str, Any],
                        masker: Any | None = None) -> None:
    def _m(value: Any) -> Any:
        return masker(value) if masker is not None and isinstance(value, str) else value

    # A row with no value is a missing value, not boolean false.
    if not any(v.get(k) is not None for k in (
            "value_text", "value_number", "value_date", "value_bool",
            "value_item_id")):
        return
    vv = ET.SubElement(parent, _q("VariableValue"))
    ET.SubElement(vv, _q("VariableRef"), {"targetGUID": v["attribute_id"]})
    dt = v.get("data_type") or DataType.TEXT
    if dt == DataType.BOOLEAN:
        ET.SubElement(vv, _q("BooleanValue")).text = (
            "true" if v.get("value_bool") else "false")
    elif dt == DataType.NUMBER and v.get("value_number") is not None:
        ET.SubElement(vv, _q("FloatValue")).text = str(v["value_number"])
    elif dt == DataType.DATE and v.get("value_date"):
        ET.SubElement(vv, _q("DateValue")).text = str(v["value_date"])[:10]
    else:
        ET.SubElement(vv, _q("TextValue")).text = _m(v.get("value_text") or "")


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------

_QDPX_MAX_MEMBERS = 5000
_QDPX_MAX_MEMBER_BYTES = 512 * 1024 * 1024
_QDPX_MAX_TOTAL_BYTES = 1024 * 1024 * 1024


def validate_qdpx(path: str | Path) -> dict[str, int]:
    """Validate a .qdpx archive (structure, bounds and member CRCs).

    Reads every member once so corrupt secondary entries are detected before
    any project/database mutation.  Returns archive-level counts.  Raises
    ValueError with an actionable message for unreadable/corrupt/non-QDPX
    files.
    """
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"QDPX file not found: {p}")
    try:
        with zipfile.ZipFile(p) as zf:
            infos = zf.infolist()
            if len(infos) > _QDPX_MAX_MEMBERS:
                raise ValueError(
                    "QDPX archive exceeds safety limits (too many members)")
            total = 0
            for info in infos:
                size = int(info.file_size or 0)
                if size > _QDPX_MAX_MEMBER_BYTES:
                    raise ValueError(
                        "QDPX archive exceeds safety limits (member too large)")
                total += size
                if total > _QDPX_MAX_TOTAL_BYTES:
                    raise ValueError(
                        "QDPX archive exceeds safety limits (uncompressed size)")
            names = [info.filename for info in infos]
            qde_name = next(
                (n for n in names if n.lower().endswith(".qde")), None)
            if qde_name is None:
                raise ValueError(
                    "not a QDPX archive: no .qde project file inside the zip")
            raw = zf.read(qde_name)
            # Verify every other member now so CRC/truncation problems do not
            # surface after the destination project has been created.
            member_files: dict[str, bytes] = {}
            for info in infos:
                if info.is_dir() or info.filename == qde_name:
                    continue
                if ".." in info.filename.replace("\\", "/").split("/"):
                    raise ValueError(
                        "QDPX archive contains an unsafe member path")
                member_files[info.filename] = zf.read(info)
    except zipfile.BadZipFile as e:
        raise ValueError(
            f"not a valid QDPX archive (not a readable zip): {p.name}") from e
    except ValueError:
        raise
    except (OSError, RuntimeError, NotImplementedError) as e:
        raise ValueError(
            f"could not read QDPX archive {p.name}: {e}") from e
    try:
        parsed_root = ET.fromstring(raw)
    except ET.ParseError as e:
        raise ValueError(
            f"not a valid QDPX archive ({p.name}: project file is not valid XML)") from e
    if _local(parsed_root.tag) != "Project":
        raise ValueError(
            f"not a valid QDPX archive ({p.name}: root element is not Project)")
    # Internal text payloads referenced by the project XML must exist; a
    # missing member would otherwise silently become an empty source.
    normalized_members = {
        n.replace("\\", "/").lstrip("/"): data
        for n, data in member_files.items()}
    for el in parsed_root.iter():
        for attr in ("plainTextPath", "richTextPath"):
            value = el.get(attr)
            if not value:
                continue
            raw = value.strip()
            if "://" in raw:
                scheme, rest = raw.split("://", 1)
                if scheme.lower() in ("internal", "file", "relative", "qlx"):
                    raw = rest
            key = raw.replace("\\", "/").lstrip("/")
            while key.startswith("./"):
                key = key[2:]
            if key not in normalized_members and not (
                    not key.startswith("Sources/")
                    and ("Sources/" + key) in normalized_members):
                raise ValueError(
                    f"not a valid QDPX archive ({p.name}: referenced text "
                    f"member is missing: {value})")
    return {"members": len(names)}


def _record_source_alias(project: Project, gid: str, local_id: str) -> None:
    """Append a durable imported-GUID -> local-source-id alias (history kept)."""
    key = f"import_source_guid:{gid}"
    existing = project.scalar("SELECT value FROM meta WHERE key = ?", (key,))
    values: list[str] = []
    if isinstance(existing, str) and existing:
        try:
            parsed = json.loads(existing)
            if isinstance(parsed, list):
                values = [str(v) for v in parsed if v]
            elif isinstance(parsed, str):
                values = [parsed]
        except (TypeError, ValueError):
            values = [existing]
    if local_id not in values:
        values.append(local_id)
    project.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
        (key, json.dumps(values)))


def _withdrawn_source_ids(project: Project) -> set[str]:
    """Withdrawn local source ids + their durable imported-GUID aliases."""
    tombstoned: set[str] = set()
    try:
        rows = project.query("SELECT source_ids FROM consent_tombstones")
    except Exception:
        return tombstoned
    for row in rows:
        try:
            ids = json.loads(row["source_ids"] or "[]")
        except (TypeError, ValueError):
            continue
        if isinstance(ids, list):
            for sid in ids:
                if isinstance(sid, str) and sid:
                    tombstoned.add(sid.casefold())
    out = set(tombstoned)
    try:
        mappings = project.query(
            "SELECT key, value FROM meta WHERE key LIKE 'import_source_guid:%'")
    except Exception:
        mappings = []
    for row in mappings:
        key = str(row["key"] or "")
        raw_value = str(row["value"] or "")
        if not key.startswith("import_source_guid:"):
            continue
        try:
            parsed = json.loads(raw_value)
            values = [str(v) for v in parsed] \
                if isinstance(parsed, list) else [raw_value]
        except (TypeError, ValueError):
            values = [raw_value]
        if any(v.casefold() in tombstoned for v in values):
            alias = key.split(":", 1)[1]
            if alias:
                out.add(alias.casefold())
    return out


def _project_content_counts(project: Project) -> dict[str, int]:
    """Count user-visible content that a QDPX merge could collide with."""
    out: dict[str, int] = {}
    for key, sql in (
            ("items", "SELECT COUNT(*) FROM items"),
            ("coding_references", "SELECT COUNT(*) FROM coding_references"),
            ("links", "SELECT COUNT(*) FROM links"),
            ("queries", "SELECT COUNT(*) FROM queries"),
            ("matrices", "SELECT COUNT(*) FROM matrices"),
            ("framework_cells", "SELECT COUNT(*) FROM framework_summaries"),
            ("reports", "SELECT COUNT(*) FROM reports")):
        try:
            n = int(project.scalar(sql) or 0)
        except Exception:
            n = 0
        if n:
            out[key] = n
    return out


def import_qdpx(project: Project, path: str | Path, *,
                parent_id: str | None = None,
                merge: bool = False,
                duplicate_policy: str = "skip",
                title: str | None = None,
                description: str | None = None) -> dict[str, Any]:
    """Atomically import a .qdpx archive as one undoable command group.

    Importing into a non-empty project is refused unless ``merge=True`` is
    explicit.  In merge mode, ``duplicate_policy`` controls entities whose
    name already exists: ``skip`` (reuse/report skipped) or ``rename`` (import
    under a unique name).  Default ``skip`` is idempotent on repeated imports.
    """
    if duplicate_policy not in ("skip", "rename", "fail"):
        raise ValueError("duplicate_policy must be 'skip', 'rename' or 'fail'")
    if title is not None and (not isinstance(title, str)
                              or not title.strip()):
        raise ValueError("title override must be a non-empty string")
    if description is not None and not isinstance(description, str):
        raise ValueError("description override must be a string")
    validate_qdpx(path)
    if not merge:
        content = _project_content_counts(project)
        if content:
            summary = ", ".join(f"{v} {k}" for k, v in content.items())
            raise ValueError(
                "target project is not empty (" + summary + "); "
                "import into a new project or pass merge=True with an explicit "
                "duplicate_policy ('skip' or 'rename')")
    with project.transaction():
        with audit_svc.command_group(project, "qdpx.import"):
            return _import_qdpx_impl(
                project, path, parent_id=parent_id,
                merge=merge, duplicate_policy=duplicate_policy,
                title=title, description=description)


def _import_qdpx_impl(project: Project, path: str | Path, *,
                      parent_id: str | None = None,
                      merge: bool = False,
                      duplicate_policy: str = "skip",
                      title: str | None = None,
                      description: str | None = None) -> dict[str, Any]:
    """Import a .qdpx archive into *project*.  Returns imported counts plus ``losses``."""
    p = Path(path)
    try:
        with zipfile.ZipFile(p) as zf:
            names = zf.namelist()
            qde_name = next(
                (n for n in names if n.lower().endswith(".qde")), None)
            if qde_name is None:
                raise ValueError("not a QDPX archive: no .qde project file")
            root = ET.fromstring(zf.read(qde_name))
            files = {n: zf.read(n) for n in names if not n.endswith("/")}
    except zipfile.BadZipFile as e:
        raise ValueError(
            f"not a valid QDPX archive (corrupt member or archive): {p.name}") from e
    except ET.ParseError as e:
        raise ValueError(
            f"not a valid QDPX archive ({p.name}: invalid project XML)") from e
    withdrawn_guids = _withdrawn_source_ids(project)

    counts: dict[str, Any] = {
        "codes": 0, "sources": 0, "coding_references": 0, "cases": 0,
        "variables": 0, "sets": 0, "links": 0, "notes": 0,
        "case_source_links": 0,
    }
    skipped: dict[str, int] = {}
    losses: list[dict[str, Any]] = []
    # Duplicate detection in merge mode must compare against content that
    # existed BEFORE this import.  Two entities inside the same archive (e.g.
    # duplicate attributes, links or two coders' identical span refs) are
    # distinct inbound data and must be preserved as a fresh import would.
    preexisting_item_ids = {
        r["id"] for r in project.query("SELECT id FROM items")}
    preexisting_ref_ids = {
        r["id"] for r in project.query("SELECT id FROM coding_references")}
    preexisting_attr_ids = {
        r["id"] for r in project.query("SELECT id FROM attributes")}
    preexisting_link_ids = {
        r["id"] for r in project.query("SELECT id FROM links")}

    def note_skip(kind: str) -> None:
        skipped[kind] = skipped.get(kind, 0) + 1

    def _unique_name(base: str, taken: set[str]) -> str:
        if base not in taken:
            return base
        n = 2
        while f"{base} (imported {n})" in taken:
            n += 1
        return f"{base} (imported {n})"

    def _duplicate_target(item_type: str, name: str,
                          parent: str | None, taken: set[str]) -> str | None:
        """Return an existing id to reuse (skip) or None (create)."""
        if not merge:
            return None
        if duplicate_policy in ("skip", "fail"):
            row = project.query_one(
                """SELECT id FROM items WHERE type = ? AND name = ?
                   AND COALESCE(parent_id, '') = COALESCE(?, '')
                   ORDER BY created_at, id LIMIT 1""",
                (item_type, name, parent))
            if row is not None and row["id"] in preexisting_item_ids:
                if duplicate_policy == "fail":
                    raise ValueError(
                        f"merge conflict: {item_type} {name!r} already exists; "
                        f"duplicate_policy is 'fail'")
                return row["id"]
        return None

    def note_loss(entity: str, reason: str, count: int = 1) -> None:
        losses.append({"entity": entity, "count": int(count), "reason": reason})

    # Optional qualix extension sidecar: original file bytes + non-standard refs.
    ext_files: dict[str, dict[str, Any]] = {}
    ext_refs: list[dict[str, Any]] = []
    ext_case_links: list[dict[str, Any]] = []
    ext_code_authors: dict[str, str] = {}
    ext_code_metadata: dict[str, dict[str, Any]] = {}
    ext_annotations: list[dict[str, Any]] = []
    ext_ai_runs: list[dict[str, Any]] = []
    ext_ai_suggestions: list[dict[str, Any]] = []
    ext_ai_grounding: list[dict[str, Any]] = []
    ext_ai_decisions: list[dict[str, Any]] = []
    ext_classifications: list[dict[str, Any]] = []
    ext_attributes: list[dict[str, Any]] = []
    ext_relationship_types: list[dict[str, Any]] = []
    ext_links: list[dict[str, Any]] = []
    ext_source_ext: dict[str, dict[str, Any]] = {}
    ext_redaction = "none"
    ext_name = next((n for n in files if n.lower() == "qualix-extension.json"), None)
    if ext_name:
        try:
            ext = json.loads(files[ext_name].decode("utf-8"))
            if not isinstance(ext, dict):
                raise ValueError("extension manifest must be a JSON object")
            if isinstance(ext.get("redaction"), str):
                ext_redaction = ext["redaction"]
            raw_files = ext.get("files")
            if isinstance(raw_files, list):
                for f in raw_files:
                    if isinstance(f, dict) and f.get("source_id"):
                        ext_files[str(f["source_id"])] = f
            raw_refs = ext.get("references")
            if isinstance(raw_refs, list):
                ext_refs = [x for x in raw_refs if isinstance(x, dict)]
            raw_case_links = ext.get("case_source_links")
            if isinstance(raw_case_links, list):
                ext_case_links = [
                    x for x in raw_case_links if isinstance(x, dict)]
            raw_authors = ext.get("code_authors")
            if isinstance(raw_authors, dict):
                ext_code_authors = {
                    str(k): str(v) for k, v in raw_authors.items()}
            raw_meta = ext.get("code_metadata")
            if isinstance(raw_meta, dict):
                ext_code_metadata = {
                    str(k): v for k, v in raw_meta.items()
                    if isinstance(v, dict)}
            raw_ann = ext.get("annotations")
            if isinstance(raw_ann, list):
                ext_annotations = [x for x in raw_ann if isinstance(x, dict)]
            raw_ai_runs = ext.get("ai_runs")
            if isinstance(raw_ai_runs, list):
                ext_ai_runs = [x for x in raw_ai_runs if isinstance(x, dict)]
            raw_ai_sugg = ext.get("ai_suggestions")
            if isinstance(raw_ai_sugg, list):
                ext_ai_suggestions = [
                    x for x in raw_ai_sugg if isinstance(x, dict)]
            raw_ai_ground = ext.get("ai_grounding_checks")
            if isinstance(raw_ai_ground, list):
                ext_ai_grounding = [
                    x for x in raw_ai_ground if isinstance(x, dict)]
            raw_ai_dec = ext.get("ai_decisions")
            if isinstance(raw_ai_dec, list):
                ext_ai_decisions = [
                    x for x in raw_ai_dec if isinstance(x, dict)]
            for key, dest in (
                    ("classifications", "ext_classifications"),
                    ("attributes", "ext_attributes"),
                    ("relationship_types", "ext_relationship_types"),
                    ("links_ext", "ext_links")):
                raw = ext.get(key)
                if isinstance(raw, list):
                    if dest == "ext_classifications":
                        ext_classifications = [x for x in raw if isinstance(x, dict)]
                    elif dest == "ext_attributes":
                        ext_attributes = [x for x in raw if isinstance(x, dict)]
                    elif dest == "ext_relationship_types":
                        ext_relationship_types = [x for x in raw if isinstance(x, dict)]
                    elif dest == "ext_links":
                        ext_links = [x for x in raw if isinstance(x, dict)]
            raw_src_ext = ext.get("source_extensions")
            if isinstance(raw_src_ext, list):
                for item_ext in raw_src_ext:
                    if isinstance(item_ext, dict) and item_ext.get("source_guid"):
                        ext_source_ext[str(item_ext["source_guid"]).strip("{}")] = item_ext
        except (ValueError, UnicodeDecodeError, AttributeError):
            note_loss("extension:invalid_manifest",
                      "qualix-extension.json could not be parsed")

    # Locate the major containers regardless of namespace prefix.
    sections: dict[str, ET.Element] = {}
    for child in root:
        sections.setdefault(_local(child.tag).lower(), child)

    # Apply archive project title/description on a fresh import; an existing
    # project keeps its metadata unless an explicit override is supplied.
    _has_existing_content = bool(_project_content_counts(project))
    _cur_info = project.info()
    _archive_title = (root.get("name") or "").strip()
    _archive_description = _child_text(root, "Description")
    _new_title = _cur_info.get("title") or ""
    _new_description = _cur_info.get("description") or ""
    if title is not None:
        _new_title = title
    elif not _has_existing_content and _archive_title:
        _new_title = _archive_title
    if description is not None:
        _new_description = description
    elif not _has_existing_content and _archive_description is not None:
        _new_description = _archive_description
    _title_applied = _new_title != (_cur_info.get("title") or "")
    _description_applied = _new_description != (_cur_info.get("description") or "")
    if _title_applied or _description_applied:
        _old_title = _cur_info.get("title") or ""
        _old_description = _cur_info.get("description") or ""
        _pid = _cur_info.get("id")
        project.execute(
            "UPDATE project SET title = ?, description = ?",
            (_new_title, _new_description))
        project.touch()
        audit_svc.record_command(
            project, "project.metadata.update",
            event_type="qdpx.metadata_updated", item_id=_pid,
            detail={"title_applied": _title_applied,
                    "description_applied": _description_applied,
                    "via": "qdpx.import",
                    "fields": ([x for x, ok in (
                        ("title", _title_applied),
                        ("description", _description_applied)) if ok])},
            forward={"op": "update_rows", "table": "project",
                     "values": {"title": _new_title,
                                "description": _new_description},
                     "where": {"id": _pid}},
            inverse={"op": "update_rows", "table": "project",
                     "values": {"title": _old_title,
                                "description": _old_description},
                     "where": {"id": _pid}})

    # Users
    users_sec = sections.get("users")
    user_elements = [
        u for u in (list(users_sec) if users_sec is not None else [])
        if _local(u.tag) == "User"]
    # The reserved virtual AI-coder id must never be occupied by an imported
    # human user; remap such a GUID consistently across QDE and extension data.
    user_remap: dict[str, str] = {}
    for u in user_elements:
        gid = (u.get("guid") or "").strip("{}")
        if gid == AICoder.ID and gid not in user_remap:
            user_remap[gid] = new_id()
    if user_remap:
        for el in root.iter():
            for attr, value in list(el.attrib.items()):
                key = (value or "").strip("{}")
                if key in user_remap:
                    el.set(attr, user_remap[key])
        def _remap_user(value: Any) -> Any:
            if isinstance(value, str):
                return user_remap.get(value.strip("{}"), value)
            return value
        ext_code_authors = {
            k: _remap_user(v) for k, v in ext_code_authors.items()}
        for er in ext_refs:
            if not isinstance(er, dict):
                continue
            for key in ("created_by", "modified_by"):
                if isinstance(er.get(key), str):
                    er[key] = _remap_user(er[key])
        for f in ext_files.values():
            if not isinstance(f, dict):
                continue
            for key in ("created_by", "modified_by"):
                if isinstance(f.get(key), str):
                    f[key] = _remap_user(f[key])
    for u in user_elements:
        gid = (u.get("guid") or new_id()).strip("{}")
        gid = user_remap.get(gid, gid)
        if project.query_one("SELECT 1 FROM users WHERE id = ?", (gid,)):
            continue
        name = u.get("name") or "User"
        initials = "".join(w[0] for w in name.split()[:2]).upper() or name[:2].upper()
        now = utcnow()
        project.execute(
            "INSERT INTO users(id, name, initials, created_at) VALUES (?,?,?,?)",
            (gid, name, initials, now),
        )
        user_row = dict(project.query_one("SELECT * FROM users WHERE id = ?", (gid,)))
        audit_svc.record_command(
            project, "user.create", event_type="user.created", item_id=gid,
            detail={"user_id": gid, "name": name},
            forward={"op": "insert_rows", "table": "users", "rows": [user_row]},
            inverse={"op": "delete_rows", "table": "users", "where": {"id": gid}},
        )

    # A pre-withdrawal archive merged into a project that already has
    # withdrawal tombstones must not restore code names/descriptions (in-vivo
    # code names may quote withdrawn participant text).
    _project_has_tombstones = project.query_one(
        "SELECT 1 FROM consent_tombstones LIMIT 1") is not None
    _archive_withdrawn_guids: set[str] = set()
    _sources_sec_pre = sections.get("sources")
    if _sources_sec_pre is not None:
        for _src_el in _sources_sec_pre:
            _sg = (_src_el.get("guid") or "").strip("{}")
            if _sg and _sg.casefold() in withdrawn_guids:
                _archive_withdrawn_guids.add(_sg.casefold())
    _skip_codebook_for_withdrawal = bool(
        _project_has_tombstones and (merge or _archive_withdrawn_guids))
    _skip_notes_for_withdrawal = bool(
        _project_has_tombstones and (merge or _archive_withdrawn_guids))
    if _skip_codebook_for_withdrawal:
        note_loss("codebook:withdrawn_source_archive",
                  "codebook names/descriptions not restored from an archive "
                  "merged into a project with withdrawal history")
    if _project_has_tombstones and (
            ext_ai_runs or ext_ai_suggestions or ext_ai_grounding
            or ext_ai_decisions):
        note_loss("ai_provenance:withdrawn_history",
                  "AI provenance/output skipped because the project has "
                  "withdrawal tombstones")
        ext_ai_runs = []
        ext_ai_suggestions = []
        ext_ai_grounding = []
        ext_ai_decisions = []

    # CodeBook → codes (nested)
    code_map: dict[str, str] = {}

    def import_code(el: ET.Element, parent_code: str | None) -> None:
        gid = (el.get("guid") or new_id()).strip("{}")
        meta = ext_code_metadata.get(gid) or {}
        ext_kind = meta.get("kind")
        is_codable = (el.get("isCodable") or "true").strip().lower() \
            not in ("false", "0")
        is_folder = ext_kind == "folder"
        is_category = (not is_folder and not is_codable) or (
            ext_kind == "code" and meta.get("role") == "category")
        expected_type = ItemType.FOLDER if is_folder else ItemType.CODE
        existing = None if (merge and duplicate_policy == "rename") \
            else items_svc.get(project, gid)
        if existing is not None:
            if (merge and duplicate_policy == "fail"
                    and gid in preexisting_item_ids):
                raise ValueError(
                    f"merge conflict: code GUID {gid!r} already exists; "
                    f"duplicate_policy is 'fail'")
            if existing["type"] != expected_type:
                # A folder GUID colliding with an existing code (or vice
                # versa) cannot be reused: reusing it would place children
                # under the wrong item type or move whole subtrees.
                note_loss("codes:guid_type_conflict",
                          "archive node GUID already exists with a "
                          "different item type; node skipped")
                note_skip("codes")
                return
            code_map[gid] = gid
            note_skip("codes")
        else:
            name = _safe_name(el.get("name") or "Code")
            # Sibling duplicates are matched case-insensitively across BOTH
            # codes and folders (creation uses casefold, so an exact-only
            # lookup would let a later uniqueness check abort the import).
            siblings = [dict(r) for r in project.query(
                """SELECT id, type, name FROM items
                   WHERE type IN ('code', 'folder')
                   AND COALESCE(parent_id, '') = COALESCE(?, '')""",
                (parent_code,))]
            fold = unicodedata.normalize("NFKC", name).casefold().strip()
            duplicate = next((r["id"] for r in siblings
                              if (r["name"] or "") == name), None)
            if duplicate is None:
                duplicate = next((r["id"] for r in siblings
                                  if unicodedata.normalize(
                                      "NFKC", r["name"] or "")
                                  .casefold().strip() == fold), None)
            if duplicate is not None:
                if merge and duplicate_policy == "fail" \
                        and duplicate in preexisting_item_ids:
                    raise ValueError(
                        f"merge conflict: code name {name!r} already "
                        "exists; duplicate_policy is 'fail'")
                dup_item = items_svc.get(project, duplicate)
                if dup_item is None or dup_item["type"] != expected_type:
                    note_loss("codes:type_conflict",
                              "name collision with a different item type; "
                              "node skipped")
                    note_skip("codes")
                    return
                rename_wanted = merge and duplicate_policy == "rename"
                if merge and duplicate_policy == "fail" \
                        and duplicate in preexisting_item_ids:
                    raise ValueError(
                        f"merge conflict: code name {name!r} already "
                        "exists; duplicate_policy is 'fail'")
                if not rename_wanted:
                    note_loss("codes:name_collision_deduped",
                              "distinct sibling nodes collapsed onto the "
                              "existing node (case-insensitive, masked-name "
                              "or Unicode-normalized match)")
                    code_map[gid] = duplicate
                    note_skip("codes")
                    for sub in el:
                        if _local(sub.tag) == "Code":
                            import_code(sub, code_map[gid])
                    return
            if merge and duplicate_policy == "rename":
                taken = {r["name"] for r in siblings}
                name = _unique_name(name, taken)
                fold_name = unicodedata.normalize(
                    "NFKC", name).casefold().strip()
                n = 1
                while any(unicodedata.normalize(
                        "NFKC", r["name"] or "").casefold().strip()
                        == fold_name for r in siblings) or len(name) > 255:
                    stem = name if len(name) <= 250 else name[:250]
                    name = f"{stem}-{n}"
                    fold_name = unicodedata.normalize(
                        "NFKC", name).casefold().strip()
                    n += 1
            color = el.get("color")
            argb = None
            if color and color.startswith("#"):
                try:
                    argb = 0xFF000000 | int(color[1:], 16)
                except ValueError:
                    argb = None
            # Preserve the external GUID as the local id when it is a valid
            # UUID (and unused) so cross-references stay readable; create the
            # item under that id directly so audit/undo journal entries match.
            keep_id = gid if (_looks_like_uuid(gid)
                              and items_svc.get(project, gid) is None) else None
            author = ext_code_authors.get(gid)
            if author and project.query_one(
                    "SELECT 1 FROM users WHERE id = ?", (author,)) is None:
                author = None
            ordinal = meta.get("ordinal")
            ordinal = ordinal if isinstance(ordinal, int) and ordinal >= 0 else None
            if is_folder:
                item = items_svc.create(
                    project, type=ItemType.FOLDER, name=name,
                    parent_id=parent_code, item_id=keep_id,
                    ordinal=ordinal, created_by=author,
                )
            else:
                nickname = meta.get("nickname")
                nickname = nickname if isinstance(nickname, str) else ""
                if len(nickname) > 64 or "/" in nickname or "\\" in nickname:
                    note_loss("codes:nickname_ignored",
                              "extension nickname was invalid and was dropped")
                    nickname = ""
                if nickname:
                    fold_nick = unicodedata.normalize(
                        "NFKC", nickname).casefold().strip()
                    clash = next((r for r in project.query(
                        "SELECT id, nickname FROM items WHERE type = 'code' "
                        "AND nickname != '' AND id != ?",
                        (keep_id or "",))
                        if unicodedata.normalize(
                            "NFKC", r["nickname"] or "").casefold().strip()
                        == fold_nick),
                        None)
                    dup_masked = (ext_redaction == "masked"
                                  and nickname.startswith("[")
                                  and nickname.endswith("]"))
                    if clash is not None or dup_masked:
                        note_loss("codes:nickname_dropped",
                                  "nickname collides with another code "
                                  "(or was masked to a shared token) and "
                                  "was dropped")
                        nickname = ""
                aggregate = bool(meta.get("aggregate")) and not is_category
                item = coding_svc.create_code(
                    project, name, parent_id=parent_code,
                    color_argb=argb, description=_child_text(el, "Description") or "",
                    nickname=nickname,
                    aggregate=aggregate,
                    code_role="category" if is_category else "theme",
                    item_id=keep_id, created_by=author,
                    ordinal=ordinal,
                )
            code_map[gid] = item["id"]
            if is_folder:
                counts["folders"] = counts.get("folders", 0) + 1
            else:
                counts["codes"] += 1
        for sub in el:
            if _local(sub.tag) == "Code":
                import_code(sub, code_map[gid])

    cb = sections.get("codebook")
    if cb is not None and not _skip_codebook_for_withdrawal:
        for codes_el in cb:
            if _local(codes_el.tag) != "Codes":
                continue
            for code_el in codes_el:
                if _local(code_el.tag) == "Code":
                    import_code(code_el, None)

    # Classifications / variables.  The extension carries grouping, select
    # options and memberships; external archives fall back to one variables
    # classification from the standard <Variables> block.
    var_map: dict[str, tuple[str, str]] = {}  # qd guid -> (attribute_id, name)
    ext_cls_map: dict[str, str] = {}
    _valid_dtypes = {DataType.TEXT, DataType.NUMBER, DataType.INTEGER,
                     DataType.DATE, DataType.BOOLEAN,
                     DataType.SINGLE_SELECT, DataType.MULTI_SELECT}
    _valid_opt_kinds = {"value", "unassigned", "not_applicable"}

    def _find_or_create_classification(name: str, kind: str) -> str:
        if kind not in ("case", "file"):
            kind = "case"
        existing = None
        if merge:
            existing = project.query_one(
                "SELECT id FROM items WHERE type = 'classification' "
                "AND name = ? AND COALESCE(subtype, 'case') = ?",
                (name, kind))
        if existing is not None:
            return existing["id"]
        return cases_svc.create_classification(
            project, name, kind=kind)["id"]

    if ext_attributes or ext_classifications:
        # Extension classes (masked strings are already masked by the exporter).
        for ec in ext_classifications:
            cgid = str(ec.get("id") or "")
            cname = _safe_name(ec.get("name") or "Classification")
            ckind = str(ec.get("kind") or "case")
            existed = bool(merge and project.query_one(
                "SELECT 1 FROM items WHERE type = 'classification' "
                "AND name = ? AND COALESCE(subtype, 'case') = ?",
                (cname, ckind if ckind in ("case", "file") else "case")))
            cid = _find_or_create_classification(cname, ckind)
            ext_cls_map[cgid] = cid
            if not existed:
                counts["classifications"] = counts.get("classifications", 0) + 1
        for ea in ext_attributes:
            attr_gid = str(ea.get("id") or "")
            cls_gid = str(ea.get("classification_id") or "")
            cls_id = ext_cls_map.get(cls_gid)
            if not cls_id:
                note_loss("variable:unknown_classification",
                          "extension attribute classification was not imported")
                continue
            aname = _safe_name(ea.get("name") or "Variable")
            dtype = str(ea.get("data_type") or DataType.TEXT)
            if dtype not in _valid_dtypes:
                note_loss("variable:invalid_type",
                          "extension attribute data type is not valid")
                dtype = DataType.TEXT
            existing_attr = None
            if merge and duplicate_policy in ("skip", "fail"):
                existing_attr = project.query_one(
                    "SELECT id FROM attributes WHERE classification_id = ? AND name = ?",
                    (cls_id, aname))
                if existing_attr is not None and duplicate_policy == "fail" \
                        and existing_attr["id"] in preexisting_attr_ids:
                    raise ValueError(
                        f"merge conflict: variable {aname!r} already exists; "
                        f"duplicate_policy is 'fail'")
            if existing_attr is not None:
                attr_id = existing_attr["id"]
                note_skip("variables")
            else:
                if merge and duplicate_policy == "rename":
                    taken = {r["name"] for r in project.query(
                        "SELECT name FROM attributes WHERE classification_id = ?",
                        (cls_id,))}
                    aname = _unique_name(aname, taken)
                a = cases_svc.create_attribute(
                    project, cls_id, aname, data_type=dtype,
                    description=str(ea.get("description") or ""))
                attr_id = a["id"]
                counts["variables"] += 1
            var_map[attr_gid] = (attr_id, str(ea.get("name") or aname))
            # Ordered option dictionaries (single/multi-select).
            existing_labels = set()
            if merge:
                existing_labels = {
                    (r["label"] or "").casefold()
                    for r in project.query(
                        "SELECT label FROM attribute_options "
                        "WHERE attribute_id = ?", (attr_id,))}
            for opt in (ea.get("options") or []):
                if not isinstance(opt, dict):
                    continue
                olabel = str(opt.get("label") or "").strip()
                if not olabel:
                    continue
                if olabel.casefold() in existing_labels:
                    continue
                okind = str(opt.get("option_kind") or "value")
                if okind not in _valid_opt_kinds:
                    okind = "value"
                vkey = opt.get("value_key")
                if vkey is not None and not isinstance(vkey, str):
                    vkey = str(vkey)
                color = opt.get("color_argb")
                if isinstance(color, bool) or not isinstance(color, int):
                    color = None
                try:
                    cases_svc.add_attribute_option(
                        project, attr_id, olabel, option_kind=okind,
                        value_key=vkey, color_argb=color)
                    existing_labels.add(olabel.casefold())
                    counts["attribute_options"] = counts.get(
                        "attribute_options", 0) + 1
                except (ValueError, ConflictError) as exc:
                    note_loss("attribute_option:invalid",
                              f"option not restored: {exc}")
        # External max: extension listed memberships for items without values.
        ext_classification_members = [
            (c.get("id"), m) for c in ext_classifications
            if isinstance(c.get("members"), list)
            for m in c["members"] if isinstance(m, str)]
    else:
        ext_classification_members = []
        var_el = sections.get("variables")
        if var_el is not None:
            variables = [v for v in var_el if _local(v.tag) == "Variable"]
            if variables:
                existing_cls = project.query_one(
                    "SELECT id FROM items WHERE type = 'classification' "
                    "AND name = 'Imported variables'")
                if merge and existing_cls is not None:
                    cls_id = existing_cls["id"]
                else:
                    cls_id = cases_svc.create_classification(
                        project, "Imported variables", kind="case")["id"]
                tmap = {"Text": DataType.TEXT, "Boolean": DataType.BOOLEAN,
                        "Integer": DataType.NUMBER, "Float": DataType.NUMBER,
                        "Date": DataType.DATE, "DateTime": DataType.DATE}
                for v in variables:
                    gid = (v.get("guid") or new_id()).strip("{}")
                    vname = _safe_name(v.get("name") or "Variable")
                    existing_attr = None
                    if merge and duplicate_policy in ("skip", "fail"):
                        existing_attr = project.query_one(
                            "SELECT id FROM attributes WHERE classification_id = ? AND name = ?",
                            (cls_id, vname))
                        if (existing_attr is not None
                                and existing_attr["id"] not in preexisting_attr_ids):
                            existing_attr = None
                        if existing_attr is not None and duplicate_policy == "fail":
                            raise ValueError(
                                f"merge conflict: variable {vname!r} already exists; "
                                f"duplicate_policy is 'fail'")
                    if existing_attr is not None:
                        var_map[gid] = (existing_attr["id"], v.get("name") or "")
                        note_skip("variables")
                        continue
                    if merge and duplicate_policy == "rename":
                        taken = {r["name"] for r in project.query(
                            "SELECT name FROM attributes WHERE classification_id = ?",
                            (cls_id,))}
                        vname = _unique_name(vname, taken)
                    a = cases_svc.create_attribute(
                        project, cls_id, vname,
                        data_type=tmap.get(v.get("typeOfVariable"), DataType.TEXT))
                    var_map[gid] = (a["id"], v.get("name") or "")
                    counts["variables"] += 1

    def apply_variable_values(target_id: str, el: ET.Element) -> None:
        ordinals: dict[str, int] = {}
        for vv in el:
            if _local(vv.tag) != "VariableValue":
                continue
            ref = next((c for c in vv if _local(c.tag) == "VariableRef"), None)
            if ref is None:
                continue
            vg = (ref.get("targetGUID") or "").strip("{}")
            if vg not in var_map:
                continue
            attr_id, _ = var_map[vg]
            value = None
            skip = False
            for c in vv:
                tag = _local(c.tag)
                if tag == "VariableRef":
                    continue
                raw = c.text or ""
                if tag == "BooleanValue":
                    if not raw.strip():
                        skip = True
                        break
                    try:
                        value = cases_svc._coerce_bool(raw)
                    except ValueError:
                        note_loss("variable:invalid_boolean",
                                  f"invalid BooleanValue: {raw!r}")
                        skip = True
                        break
                elif tag in ("IntegerValue", "FloatValue"):
                    try:
                        value = float(raw) if tag == "FloatValue" else int(raw)
                    except ValueError:
                        value = raw
                else:
                    value = raw
                break
            if value is not None and not skip:
                ordinal = ordinals.get(attr_id, 0)
                try:
                    cases_svc.set_value(
                        project, attr_id, target_id, value, ordinal=ordinal)
                    ordinals[attr_id] = ordinal + 1
                except (ValueError, KeyError) as exc:
                    note_loss("variable:invalid_value",
                              f"variable value not restored: {exc}")

    source_span_maps: dict[str, Any] = {}
    # Cases
    item_map: dict[str, str] = {}  # qd guid -> local item id
    cases_el = sections.get("cases")
    if cases_el is not None:
        for c in cases_el:
            if _local(c.tag) != "Case":
                continue
            gid = (c.get("guid") or new_id()).strip("{}")
            existing_case = project.query_one(
                "SELECT id FROM items WHERE id = ? AND type = 'case'", (gid,))
            if merge and existing_case is not None \
                    and gid in preexisting_item_ids:
                if duplicate_policy == "fail":
                    raise ValueError(
                        f"merge conflict: case GUID {gid!r} already exists; "
                        f"duplicate_policy is 'fail'")
                if duplicate_policy == "skip":
                    item_map[gid] = gid
                    note_skip("cases")
                    continue
            cname = _safe_name(c.get("name") or "Case")
            duplicate = _duplicate_target("case", cname, parent_id, set())
            if duplicate is not None:
                item_map[gid] = duplicate
                note_skip("cases")
                continue
            if merge and duplicate_policy == "rename":
                taken = {r["name"] for r in project.query(
                    """SELECT name FROM items WHERE type = 'case'
                       AND COALESCE(parent_id, '') = COALESCE(?, '')""",
                    (parent_id,))}
                cname = _unique_name(cname, taken)
            keep_id = gid if (_looks_like_uuid(gid)
                              and items_svc.get(project, gid) is None) else None
            case = cases_svc.create_case(
                project, cname, parent_id=parent_id,
                description=_child_text(c, "Description") or "",
                item_id=keep_id)
            item_map[gid] = case["id"]
            counts["cases"] += 1
            apply_variable_values(case["id"], c)
            for ref in c:
                if _local(ref.tag) == "CodeRef":
                    cg = (ref.get("targetGUID") or "").strip("{}")
                    if cg in code_map:
                        # case-level coding (no source span): recorded as a loss
                        note_loss("case_coding",
                                  "case-level CodeRef has no source span and is not imported")

    # External standard annotation Notes (no qualix extension sidecar):
    # collect PlainTextSelection/NoteRef anchors pointing at annotation notes.
    external_annotation_refs: dict[str, list[tuple[str, int, int]]] = {}
    _source_tags = {"TextSource", "PDFSource", "PictureSource",
                    "AudioSource", "VideoSource"}

    def _walk_annotation_refs(el: ET.Element, source_guid: str | None) -> None:
        tag = _local(el.tag)
        if tag in _source_tags or tag == "Note":
            source_guid = (el.get("guid") or "").strip("{}") or source_guid
        if tag == "PlainTextSelection":
            try:
                sx = int(el.get("startPosition") or 0)
                ex = int(el.get("endPosition") or 0)
            except (TypeError, ValueError):
                sx, ex = 0, 0
            for child in el:
                if _local(child.tag) == "NoteRef":
                    ng = (child.get("targetGUID") or "").strip("{}")
                    if ng and source_guid:
                        external_annotation_refs.setdefault(ng, []).append(
                            (source_guid, min(sx, ex), max(sx, ex)))
        for child in el:
            _walk_annotation_refs(child, source_guid)

    _walk_annotation_refs(root, None)
    pending_external_annotations: list[dict[str, Any]] = []

    # Memos linked (via Link elements) to a withdrawn source were purged by
    # the withdrawal closure; never recreate them from a pre-withdrawal archive.
    _note_guids_in_archive = {
        (n.get("guid") or "").strip("{}")
        for n in (list(sections.get("notes")) if sections.get("notes") is not None else [])
        if _local(n.tag) == "Note"}
    withdrawn_note_guids: set[str] = set(withdrawn_guids)
    _archive_link_pairs: list[tuple[str, str]] = []
    for _links_sec in (
            [sections.get("links")] if sections.get("links") is not None else []):
        for _lk in _links_sec:
            if _local(_lk.tag) != "Link":
                continue
            _archive_link_pairs.append((
                (_lk.get("originGUID") or "").strip("{}"),
                (_lk.get("targetGUID") or "").strip("{}")))
    _note_guid_fold = {g.casefold(): g for g in _note_guids_in_archive}
    _changed = True
    while _changed:
        _changed = False
        for _og, _tg in _archive_link_pairs:
            for _a, _b in ((_og, _tg), (_tg, _og)):
                if not _b or _b.casefold() not in _note_guid_fold:
                    continue
                if _a.casefold() in withdrawn_note_guids \
                        and _b.casefold() not in withdrawn_note_guids:
                    withdrawn_note_guids.add(_b.casefold())
                    _changed = True

    # Notes (memos)
    notes_el = sections.get("notes")
    if notes_el is not None:
        _annotation_note_guids = {
            str(a.get("note_guid") or "").strip("{}")
            for a in ext_annotations if a.get("note_guid")}
        for note in notes_el:
            if _local(note.tag) != "Note":
                continue
            gid = (note.get("guid") or new_id()).strip("{}")
            if gid in _annotation_note_guids:
                # Standard annotation note (also described in extension).
                continue
            if gid.casefold() in withdrawn_note_guids:
                note_loss("note:withdrawn_guid",
                          "note/memo belongs to a withdrawn source and was not restored")
                continue
            if _skip_notes_for_withdrawal:
                note_loss("note:withdrawn_archive",
                          "memo/annotation notes are not restored from an "
                          "archive merged into a project with withdrawal "
                          "history")
                continue
            if gid in external_annotation_refs:
                note_text = _child_text(note, "PlainTextContent")
                if note_text is None:
                    pth = note.get("plainTextPath")
                    note_text = _read_zip_text(files, pth) if pth else ""
                pending_external_annotations.append({
                    "note_guid": gid,
                    "text": note_text or "",
                    "created_by": note.get("creatingUser"),
                })
                continue
            text = _child_text(note, "PlainTextContent")
            if text is None:
                path_val = note.get("plainTextPath")
                text = _read_zip_text(files, path_val) if path_val else ""
            memo_author = note.get("creatingUser")
            if memo_author and project.query_one(
                    "SELECT 1 FROM users WHERE id = ?", (memo_author,)) is None:
                memo_author = None
            nname = _safe_name(note.get("name") or "Note")
            existing_note = project.query_one(
                "SELECT id FROM items WHERE id = ? AND type = 'memo'", (gid,))
            if merge and existing_note is not None \
                    and gid in preexisting_item_ids:
                if duplicate_policy == "fail":
                    raise ValueError(
                        f"merge conflict: memo GUID {gid!r} already exists; "
                        f"duplicate_policy is 'fail'")
                if duplicate_policy == "skip":
                    item_map[gid] = gid
                    note_skip("notes")
                    continue
            duplicate = _duplicate_target("memo", nname, parent_id, set())
            if duplicate is not None:
                existing_text = project.scalar(
                    "SELECT plain_text FROM sources WHERE item_id = ?",
                    (duplicate,)) or ""
                if (unicodedata.normalize("NFC", existing_text)
                        != (text or "")):
                    raise ValueError(
                        f"merge conflict: memo {nname!r} already exists with "
                        f"different text; use duplicate_policy='rename'")
                item_map[gid] = duplicate
                note_skip("notes")
                continue
            if merge and duplicate_policy == "rename":
                taken = {r["name"] for r in project.query(
                    """SELECT name FROM items WHERE type = 'memo'
                       AND COALESCE(parent_id, '') = COALESCE(?, '')""",
                    (parent_id,))}
                nname = _unique_name(nname, taken)
            keep_id = gid if (_looks_like_uuid(gid)
                              and items_svc.get(project, gid) is None) else None
            memo = memos_svc.create(project, nname, text or "",
                                    parent_id=parent_id, created_by=memo_author,
                                    item_id=keep_id)
            item_map[gid] = memo["item_id"]
            counts["notes"] += 1

    # Sources: Text, PDF, Picture, Audio and Video; original bytes from the
    # archive (path/currentPath) or the qualix extension manifest.
    def _source_plain_text(el: ET.Element | None) -> str:
        if el is None:
            return ""
        text = _child_text(el, "PlainTextContent")
        if text is not None:
            return text or ""
        pth = el.get("plainTextPath") or el.get("richTextPath")
        return _read_zip_text(files, pth) if pth else ""

    ext_ai_ref_guids: set[str] = {
        str(sg.get("coding_reference_guid") or "").strip("{}")
        for sg in ext_ai_suggestions
        if str(sg.get("coding_reference_guid") or "").strip("{}")}
    ext_ai_sg_by_ref: dict[str, dict[str, Any]] = {}
    for _sg in ext_ai_suggestions:
        _rg = str(_sg.get("coding_reference_guid") or "").strip("{}")
        if _rg and _rg not in ext_ai_sg_by_ref:
            ext_ai_sg_by_ref[_rg] = _sg
    imported_ref_by_ext_guid: dict[str, str] = {}

    def _apply_coding(cod: ET.Element, source_id: str, start: int, end: int) -> None:
        ref = next((x for x in cod if _local(x.tag) == "CodeRef"), None)
        if ref is None:
            return
        cg = (ref.get("targetGUID") or "").strip("{}")
        code_id = code_map.get(cg)
        if code_id is None:
            note_loss("coding:unknown_code",
                      "CodeRef target GUID was not in the code book")
            return
        target_code = project.query_one(
            "SELECT type, code_role FROM items WHERE id = ?", (code_id,))
        if target_code is None or target_code["type"] != ItemType.CODE \
                or target_code["code_role"] == "category":
            note_loss("coding:category_target",
                      "CodeRef target is a category and cannot hold references")
            return
        cod_ext_guid = (cod.get("guid") or "").strip("{}")
        force_ai_ref = cod_ext_guid in ext_ai_ref_guids
        if force_ai_ref and merge and duplicate_policy == "skip":
            _sg0 = ext_ai_sg_by_ref.get(cod_ext_guid) or {}
            _ext_sid0 = str(_sg0.get("id") or "").strip("{}")
            _already = None
            if _ext_sid0 and _looks_like_uuid(_ext_sid0):
                _already = project.query_one(
                    "SELECT 1 FROM ai_suggestions WHERE id = ?",
                    (_ext_sid0,))
            else:
                _run0 = str(_sg0.get("run_id") or "").strip("{}")
                if _run0 and project.query_one(
                        "SELECT 1 FROM ai_runs WHERE id = ?", (_run0,)):
                    _already = project.query_one(
                        """SELECT 1 FROM ai_suggestions
                           WHERE run_id = ? AND start_x = ? AND length_x = ?
                             AND quote = ? AND COALESCE(code_id, '') = ?
                             AND COALESCE(decided_by, '') = COALESCE(?, '')
                           LIMIT 1""",
                        (_run0, int(_sg0.get("start_x") or 0),
                         int(_sg0.get("length_x") or 0),
                         str(_sg0.get("quote") or ""), code_id,
                         cod.get("creatingUser") or ''))
            if _already is not None:
                # The exact archived AI suggestion already exists locally (its
                # reference may have been rejected/deleted by the user); never
                # recreate an orphan ordinary coding reference, and never
                # collapse a distinct new suggestion from the same run.
                note_skip("coding_references")
                return
        if merge and not force_ai_ref:
            # Identical spans by different coders are independent evidence and
            # must both be retained; only the same coder's repeat is skipped.
            creator = cod.get("creatingUser")
            duplicate_ref = project.query_one(
                """SELECT id FROM coding_references
                   WHERE code_id = ? AND source_id = ? AND start_x = ?
                     AND length_x = ? AND COALESCE(region_id, '') = ''
                     AND COALESCE(ref_type, 'coding') = 'coding'
                     AND start_y IS NULL AND length_y IS NULL
                     AND start_z IS NULL
                     AND COALESCE(created_by, '') = COALESCE(?, '')
                   LIMIT 1""",
                (code_id, source_id, int(start), int(end - start), creator))
            if (duplicate_ref is not None
                    and duplicate_ref["id"] in preexisting_ref_ids):
                note_skip("coding_references")
                return
        try:
            created_ref = coding_svc.code_span(
                project, code_id, source_id, start, end - start,
                created_by=cod.get("creatingUser"))
            if cod_ext_guid:
                imported_ref_by_ext_guid[cod_ext_guid] = created_ref["id"]
            counts["coding_references"] += 1
        except ValueError as exc:
            note_loss("coding:invalid_span", str(exc))

    def _import_plain_selections(parent: ET.Element, source_id: str,
                                 span_map=None) -> None:
        for sel in parent:
            sel_tag = _local(sel.tag)
            if sel_tag != "PlainTextSelection":
                if sel_tag == "Coding":
                    note_loss("source_coding",
                              "direct Coding without a selection span is not imported")
                continue
            try:
                start = int(sel.get("startPosition") or 0)
                end = int(sel.get("endPosition") or 0)
            except ValueError:
                note_loss("selection:invalid_position",
                          "selection start/end could not be parsed")
                continue
            if end < start:
                start, end = end, start
            if span_map is not None:
                start, end = span_map(start, end)
            if end <= start:
                continue
            for cod in sel:
                if _local(cod.tag) == "Coding":
                    _apply_coding(cod, source_id, start, end)

    def _import_transcript_selections(transcript: ET.Element, source_id: str,
                                      span_map=None) -> None:
        sync: dict[str, int] = {}
        for c in transcript:
            if _local(c.tag) == "SyncPoint":
                sg = (c.get("guid") or "").strip("{}")
                raw_pos = c.get("position")
                if raw_pos is None:
                    # timeStamp alone cannot be mapped to transcript character
                    # offsets; leave it out so selections using it are reported
                    # as losses instead of silently collapsing to offset 0.
                    continue
                try:
                    sync[sg] = int(raw_pos)
                except ValueError:
                    continue
        for sel in transcript:
            if _local(sel.tag) != "TranscriptSelection":
                continue
            fg = (sel.get("fromSyncPoint") or "").strip("{}")
            tg = (sel.get("toSyncPoint") or "").strip("{}")
            if fg not in sync or tg not in sync:
                note_loss("transcript_selection",
                          "TranscriptSelection sync points missing character position")
                continue
            start, end = sync[fg], sync[tg]
            if end < start:
                start, end = end, start
            if span_map is not None:
                start, end = span_map(start, end)
            if end <= start:
                continue
            for cod in sel:
                if _local(cod.tag) == "Coding":
                    _apply_coding(cod, source_id, start, end)

    sources_el = sections.get("sources")
    if sources_el is not None:
        fmt_map = {
            "TextSource": SourceFormat.TEXT,
            "PDFSource": SourceFormat.PDF,
            "PictureSource": SourceFormat.PICTURE,
            "AudioSource": SourceFormat.AUDIO,
            "VideoSource": SourceFormat.VIDEO,
        }
        for s in sources_el:
            tag = _local(s.tag)
            if not tag.endswith("Source"):
                continue
            fmt = fmt_map.get(tag)
            if fmt is None:
                note_loss(f"source:{tag}",
                          "unsupported QDA-XML source element")
                continue
            gid = (s.get("guid") or new_id()).strip("{}")
            if gid.casefold() in withdrawn_guids:
                # A withdrawn source must never be resurrected by re-importing
                # an old archive (privacy withdrawal is irreversible).
                note_loss("source:withdrawn_guid",
                          "source GUID belongs to a withdrawn/deleted source")
                continue
            ext = ext_files.get(gid)
            # Preserve qualix's finer source format (docx/markdown/dataset/...)
            # from the extension manifest; QDA-XML only distinguishes five types.
            if ext:
                ext_fmt = str(ext.get("format") or "")
                if ext_fmt in {
                    SourceFormat.TEXT, SourceFormat.MARKDOWN, SourceFormat.DOCX,
                    SourceFormat.PDF, SourceFormat.HTML, SourceFormat.AUDIO,
                    SourceFormat.VIDEO, SourceFormat.PICTURE,
                    SourceFormat.DATASET, SourceFormat.EXTERNAL,
                }:
                    fmt = ext_fmt
            plain_el: ET.Element | None = None
            transcript_el: ET.Element | None = None
            if tag == "TextSource":
                text = _source_plain_text(s)
                plain_el = s
            elif tag == "PDFSource":
                plain_el = next(
                    (c for c in s if _local(c.tag) == "Representation"), None)
                text = _source_plain_text(plain_el)
            elif tag == "PictureSource":
                plain_el = next(
                    (c for c in s if _local(c.tag) == "TextDescription"), None)
                text = _source_plain_text(plain_el)
            else:
                transcript_el = next(
                    (c for c in s if _local(c.tag) == "Transcript"), None)
                text = _source_plain_text(transcript_el)
            span_map = _nfc_span_mapper(text or "")
            text = unicodedata.normalize("NFC", text or "")

            asset_bytes: bytes | None = None
            asset_name: str | None = None
            for attr in ("path", "currentPath"):
                pth = s.get(attr)
                if pth:
                    b = _read_zip_asset(files, pth)
                    if b is not None:
                        asset_bytes = b
                        asset_name = Path(pth.replace("\\", "/")).name
                        break
            if asset_bytes is None and ext:
                ext_path = str(ext.get("path") or "")
                b = _read_zip_asset(files, ext_path) if ext_path else None
                if b is None:
                    note_loss("asset:missing",
                              "extension manifest references a missing archive file")
                else:
                    asset_bytes = b
                    asset_name = str(ext.get("filename") or Path(ext_path).name)
            if ext and asset_bytes is not None:
                expected_size = ext.get("size")
                if expected_size is not None:
                    try:
                        size_ok = int(expected_size) == len(asset_bytes)
                    except (TypeError, ValueError):
                        size_ok = False
                    if not size_ok:
                        note_loss("asset:size_mismatch",
                                  f"expected {expected_size} bytes, got {len(asset_bytes)}")
                        asset_bytes = None
                expected_sha = ext.get("sha256")
                if asset_bytes is not None and expected_sha:
                    actual = hashlib.sha256(asset_bytes).hexdigest()
                    if actual.lower() != str(expected_sha).lower():
                        note_loss("asset:checksum_mismatch",
                                  "asset SHA-256 does not match extension manifest")
                        asset_bytes = None
                if asset_bytes is not None and ext.get("filename"):
                    asset_name = str(ext.get("filename"))

            if asset_bytes is None and not ext and (s.get("path") or s.get("currentPath")):
                note_loss("asset:missing",
                          "source path/currentPath was not found in the archive")

            metadata = None
            ext_src = ext_source_ext.get(gid) or {}
            if asset_bytes is not None:
                metadata = {"source_file": asset_name or "source.bin",
                            "size_bytes": len(asset_bytes)}
            ext_meta = ext_src.get("metadata")
            if isinstance(ext_meta, dict) and ext_meta:
                if metadata is None:
                    metadata = {}
                for mk, mv in ext_meta.items():
                    if mk == "size_bytes" and asset_bytes is not None:
                        continue
                    metadata[mk] = mv
            sname = _safe_name(s.get("name") or "Source")
            duplicate = _duplicate_target("source", sname, parent_id, set())
            # Same GUID already present in this project (e.g. merging an
            # originating archive back under folders): match by identity, not
            # only by name/parent, so self-merge is idempotent.
            guid_existing = None
            if merge and gid in preexisting_item_ids:
                row = project.query_one(
                    "SELECT i.id FROM items i JOIN sources s ON s.item_id = i.id "
                    "WHERE i.id = ? AND i.type = 'source'", (gid,))
                if row is not None:
                    guid_existing = row["id"]
            if guid_existing is not None and duplicate_policy == "fail":
                raise ValueError(
                    f"merge conflict: source GUID {gid!r} already exists; "
                    f"duplicate_policy is 'fail'")
            if guid_existing is not None and duplicate_policy == "skip":
                # GUID identity wins over a same-name local source; otherwise
                # incoming codings would attach to the wrong asset.
                duplicate = guid_existing
            if duplicate is not None:
                existing_row = project.query_one(
                    "SELECT s.plain_text, s.content, b.data AS blob_data, "
                    "s.format FROM sources s LEFT JOIN source_blobs b "
                    "ON b.sha256 = s.blob_sha256 WHERE s.item_id = ?",
                    (duplicate,))
                existing_text = (existing_row["plain_text"] or "") \
                    if existing_row is not None else ""
                existing_content = (
                    (existing_row["blob_data"]
                     if existing_row["blob_data"] is not None
                     else existing_row["content"])
                    if existing_row is not None else None)
                existing_fmt = str(existing_row["format"] or "") \
                    if existing_row is not None else ""
                same_text = (unicodedata.normalize("NFC", existing_text)
                             == (text or ""))
                # Media assets with transcripts must still match binary
                # content; identical transcripts do not make two different
                # audio/picture files the same source.
                incoming_media = str(fmt or "") in {"audio", "video", "picture"}
                existing_media = existing_fmt in {"audio", "video", "picture"}
                if incoming_media or existing_media:
                    identical = same_text and existing_content == asset_bytes
                else:
                    identical = same_text
                if not identical:
                    raise ValueError(
                        f"merge conflict: source {sname!r} already exists with "
                        f"different content; use duplicate_policy='rename'")
                item_map[gid] = duplicate
                if duplicate != gid:
                    _record_source_alias(project, gid, duplicate)
                note_skip("sources")
                if tag in ("TextSource", "PDFSource", "PictureSource"):
                    if plain_el is not None:
                        _import_plain_selections(plain_el, duplicate, span_map)
                elif transcript_el is not None:
                    _import_transcript_selections(transcript_el, duplicate, span_map)
                continue
            if merge and duplicate_policy == "rename":
                taken = {r["name"] for r in project.query(
                    """SELECT name FROM items WHERE type = 'source'
                       AND COALESCE(parent_id, '') = COALESCE(?, '')""",
                    (parent_id,))}
                sname = _unique_name(sname, taken)
            keep_id = gid if (_looks_like_uuid(gid)
                              and items_svc.get(project, gid) is None) else None
            src = sources_svc.add_text(
                project, sname, text or "",
                parent_id=parent_id, subtype=fmt, metadata=metadata,
                content=asset_bytes, created_by=s.get("creatingUser"),
                item_id=keep_id)
            item_map[gid] = src["item_id"]
            source_span_maps[src["item_id"]] = span_map
            if src["item_id"] != gid:
                _record_source_alias(project, gid, src["item_id"])
            counts["sources"] += 1
            for reg in (ext_src.get("regions") or []):
                if not isinstance(reg, dict):
                    continue
                try:
                    reg_kind = str(reg.get("kind") or "transcript")
                    reg_props = reg.get("properties")
                    if not isinstance(reg_props, dict):
                        reg_props = {}
                    start_y = reg.get("start_y")
                    length_y = reg.get("length_y")
                    start_z = reg.get("start_z")
                    sources_svc.add_region(
                        project, src["item_id"],
                        str(reg.get("text") or ""),
                        kind=reg_kind,
                        start_x=int(reg.get("start_x") or 0),
                        length_x=int(reg.get("length_x") or 0),
                        start_y=(int(start_y) if start_y is not None else None),
                        length_y=(int(length_y) if length_y is not None else None),
                        start_z=(int(start_z) if start_z is not None else None),
                        properties=reg_props,
                        ordinal=int(reg.get("ordinal") or 0))
                    counts["regions"] = counts.get("regions", 0) + 1
                except (ValueError, TypeError, KeyError) as exc:
                    note_loss("region:invalid",
                              f"source region not restored: {exc}")
            apply_variable_values(src["item_id"], s)
            if tag in ("TextSource", "PDFSource", "PictureSource"):
                if plain_el is not None:
                    _import_plain_selections(plain_el, src["item_id"], span_map)
            elif transcript_el is not None:
                _import_transcript_selections(transcript_el, src["item_id"], span_map)
            # Direct Coding children have no span and are not imported.
            for child in s:
                if _local(child.tag) == "Coding":
                    note_loss("source_coding",
                              "direct Coding without a selection span is not imported")

    # External standard annotation Notes: create annotations at the
    # NoteRef-anchored spans now that sources exist.
    if pending_external_annotations:
        from . import annotations as annotations_svc_ext
        counts["annotations"] = counts.get("annotations", 0)
        for ann in pending_external_annotations:
            ng = ann["note_guid"]
            anchors = external_annotation_refs.get(ng) or []
            if not anchors:
                note_loss("annotation:unknown_source",
                          "annotation note has no source selection anchor")
                continue
            for source_guid, start_x, end_x in anchors:
                local_src = item_map.get(source_guid)
                if source_guid.casefold() in (
                        withdrawn_guids | withdrawn_note_guids):
                    local_src = None
                elif not local_src and project.query_one(
                        "SELECT 1 FROM items WHERE id = ? AND type = 'source'",
                        (source_guid,)) is not None:
                    local_src = source_guid
                if not local_src:
                    note_loss("annotation:unknown_source",
                              "annotation source GUID was not imported")
                    continue
                span_map = source_span_maps.get(local_src)
                sx, ex = start_x, end_x
                if span_map is not None:
                    sx, ex = span_map(sx, ex)
                length = int(ex) - int(sx)
                if length <= 0:
                    note_loss("annotation:invalid_span",
                              "annotation selection span was empty or invalid")
                    continue
                creator = ann.get("created_by")
                if creator and project.query_one(
                        "SELECT 1 FROM users WHERE id = ?", (creator,)) is None:
                    creator = None
                try:
                    annotations_svc_ext.create(
                        project, local_src, ann.get("text") or "",
                        start_x=int(sx), length_x=length,
                        created_by=creator)
                    counts["annotations"] += 1
                except (ValueError, KeyError) as exc:
                    note_loss("annotation:invalid",
                              f"annotation not restored: {exc}")

    # Extension classification memberships (assignments without values).
    for cls_gid, member_gid in ext_classification_members:
        if not isinstance(cls_gid, str) or not isinstance(member_gid, str):
            continue
        local_cls = ext_cls_map.get(cls_gid)
        mg = member_gid.strip("{}")
        local_item = item_map.get(mg) or code_map.get(mg)
        if not local_cls or not local_item:
            continue
        try:
            before = project.scalar(
                "SELECT 1 FROM classifications_members "
                "WHERE classification_id = ? AND item_id = ?",
                (local_cls, local_item))
            if not before:
                cases_svc.assign(project, local_cls, local_item)
                counts["classification_members"] = counts.get(
                    "classification_members", 0) + 1
        except (ValueError, KeyError) as exc:
            note_loss("classification_member:invalid",
                      f"classification membership not restored: {exc}")

    # Sets
    sets_el = sections.get("sets")
    if sets_el is not None:
        for st in sets_el:
            if _local(st.tag) != "Set":
                continue
            members: list[str] = []
            for m in st:
                mt = _local(m.tag)
                if mt in ("MemberCode", "MemberSource", "MemberNote"):
                    g = (m.get("targetGUID") or "").strip("{}")
                    if g in code_map:
                        members.append(code_map[g])
                    elif g in item_map:
                        members.append(item_map[g])
            set_name = _safe_name(st.get("name") or "Set")
            existing_set = None
            if merge and duplicate_policy in ("skip", "fail"):
                existing_set = project.query_one(
                    """SELECT id FROM items WHERE type = 'set' AND name = ?
                       AND COALESCE(parent_id, '') = COALESCE(?, '')""",
                    (set_name, parent_id))
            if (existing_set is not None
                    and existing_set["id"] in preexisting_item_ids):
                if duplicate_policy == "fail":
                    raise ValueError(
                        f"merge conflict: set {set_name!r} already exists; "
                        f"duplicate_policy is 'fail'")
                note_skip("sets")
                continue
            if merge and duplicate_policy == "rename":
                taken = {r["name"] for r in project.query(
                    """SELECT name FROM items WHERE type = 'set'
                       AND COALESCE(parent_id, '') = COALESCE(?, '')""",
                    (parent_id,))}
                set_name = _unique_name(set_name, taken)
            sets_svc.create_static(project, set_name,
                                   parent_id=parent_id, members=members)
            counts["sets"] += 1

    # Extension relationship types (typed links).
    ext_rt_map: dict[str, str] = {}
    for rt in ext_relationship_types:
        rt_gid = str(rt.get("id") or "")
        rt_name = _safe_name(rt.get("name") or "Relationship")
        existing_rt = None
        if merge:
            existing_rt = project.query_one(
                "SELECT id FROM items WHERE type = 'relationship_type' "
                "AND name = ?", (rt_name,))
        if existing_rt is not None:
            ext_rt_map[rt_gid] = existing_rt["id"]
            continue
        parent_ext = rt.get("parent_id")
        parent_local = ext_rt_map.get(str(parent_ext)) if parent_ext else None
        try:
            created_rt = relations_svc.create_relationship_type(
                project, rt_name,
                description=str(rt.get("description") or ""),
                parent_id=parent_local)
            ext_rt_map[rt_gid] = created_rt["id"]
            counts["relationship_types"] = counts.get(
                "relationship_types", 0) + 1
        except (ValueError, KeyError, ConflictError) as exc:
            note_loss("relationship_type:invalid",
                      f"relationship type not restored: {exc}")

    ext_link_map: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for el_ext in ext_links:
        key = (str(el_ext.get("from_guid") or "").strip("{}"),
               str(el_ext.get("to_guid") or "").strip("{}"),
               str(el_ext.get("effective_name") or el_ext.get("name") or ""))
        ext_link_map.setdefault(key, []).append(el_ext)

    # Links
    links_el = sections.get("links")
    if links_el is not None:
        for l in links_el:
            if _local(l.tag) != "Link":
                continue
            og = (l.get("originGUID") or "").strip("{}")
            tg = (l.get("targetGUID") or "").strip("{}")
            a = item_map.get(og) or code_map.get(og)
            b = item_map.get(tg) or code_map.get(tg)
            if not a or not b:
                note_loss("link:unknown_endpoint",
                          "Link origin/target GUID was not imported")
                continue
            link_name = l.get("name") or ""
            _ext_queue = ext_link_map.get((og, tg, link_name))
            el_ext = _ext_queue.pop(0) if _ext_queue else None
            link_kind = "relationship"
            type_local = None
            create_name = link_name
            create_desc = ""
            if el_ext is not None:
                link_kind = str(el_ext.get("kind") or "relationship")
                create_name = str(el_ext.get("name") or "")
                create_desc = str(el_ext.get("description") or "")
                tg_rt = el_ext.get("type_guid")
                if tg_rt:
                    type_local = ext_rt_map.get(str(tg_rt))
                    if type_local is None:
                        note_loss("link:unknown_relationship_type",
                                  "typed link relationship type was not restored")
            def _anchor(v: Any) -> int:
                try:
                    return max(0, int(v or 0))
                except (TypeError, ValueError):
                    return 0
            _see_coords = (
                _anchor(el_ext.get("from_start_x") if el_ext else 0),
                _anchor(el_ext.get("from_length_x") if el_ext else 0),
                _anchor(el_ext.get("to_start_x") if el_ext else 0),
                _anchor(el_ext.get("to_length_x") if el_ext else 0))
            existing_link = None
            if merge:
                if link_kind == "see_also":
                    existing_link = project.query_one(
                        """SELECT id FROM links
                           WHERE kind = 'see_also' AND from_item_id = ?
                             AND to_item_id = ? AND COALESCE(name, '') = ?
                             AND COALESCE(from_start_x, 0) = ?
                             AND COALESCE(from_length_x, 0) = ?
                             AND COALESCE(to_start_x, 0) = ?
                             AND COALESCE(to_length_x, 0) = ?""",
                        (a, b, create_name, _see_coords[0], _see_coords[1],
                         _see_coords[2], _see_coords[3]))
                else:
                    existing_link = project.query_one(
                        """SELECT id FROM links
                           WHERE kind = ? AND from_item_id = ?
                             AND to_item_id = ? AND COALESCE(name, '') = ?
                             AND COALESCE(type_item_id, '') = COALESCE(?, '')""",
                        (link_kind, a, b, create_name, type_local))
            if (existing_link is not None
                    and existing_link["id"] in preexisting_link_ids):
                if duplicate_policy == "fail":
                    raise ValueError(
                        f"merge conflict: link {link_name!r} already exists; "
                        f"duplicate_policy is 'fail'")
                note_skip("links")
                continue
            if link_kind == "see_also":
                relations_svc.create_see_also(
                    project, a, b, name=create_name,
                    description=create_desc,
                    from_start_x=_see_coords[0],
                    from_length_x=_see_coords[1],
                    to_start_x=_see_coords[2],
                    to_length_x=_see_coords[3])
            elif link_kind == "memo_link":
                a_row = items_svc.get(project, a)
                b_row = items_svc.get(project, b)
                if a_row is not None and a_row.get("type") == ItemType.MEMO:
                    relations_svc.link_memo(project, a, b)
                elif b_row is not None and b_row.get("type") == ItemType.MEMO:
                    relations_svc.link_memo(project, b, a)
                else:
                    note_loss("link:memo_endpoint_missing",
                              "memo link endpoint is not a memo; imported as relationship")
                    relations_svc.create_relationship(project, a, b,
                                                      name=create_name,
                                                      description=create_desc)
            else:
                relations_svc.create_relationship(
                    project, a, b, type_item_id=type_local,
                    name=create_name, description=create_desc)
            counts["links"] += 1

    # Qualix extension references (case-target codings, memo codings, dataset
    # row coordinates, non-character ref types) restore under the same command
    # group so one Undo still removes the whole import.
    for er in ext_refs:
        source_guid = str(er.get("source_guid") or er.get("source_id") or "").strip("{}")
        code_guid = str(er.get("code_guid") or er.get("code_id") or "").strip("{}")
        source_id = item_map.get(source_guid) or code_map.get(source_guid)
        code_id = code_map.get(code_guid) or item_map.get(code_guid)
        if not source_id or not code_id:
            note_loss("reference:unknown_endpoint",
                      "extension reference source/code GUID was not imported")
            continue
        target_code = project.query_one(
            "SELECT type, code_role FROM items WHERE id = ?", (code_id,))
        if target_code is not None and target_code["type"] == ItemType.CODE \
                and target_code["code_role"] == "category":
            note_loss("reference:category_target",
                      "extension reference targets a category and cannot hold references")
            continue
        if er.get("region_id"):
            note_loss("reference:region_bound",
                      "extension reference with region_id is not restored")
            continue
        ref_type = str(er.get("ref_type") or "coding")
        raw_coords = {
            "start_x": er.get("start_x"), "length_x": er.get("length_x"),
            "start_y": er.get("start_y"), "length_y": er.get("length_y"),
            "start_z": er.get("start_z"),
        }
        for cname, cval in raw_coords.items():
            if cval is not None and (
                    isinstance(cval, bool) or not isinstance(cval, int)):
                raise ValueError(
                    f"invalid extension reference coordinate {cname}: "
                    f"expected an integer or null, got {type(cval).__name__}")
        ref_start_x = int(er.get("start_x") or 0)
        ref_length_x = int(er.get("length_x") or 0)
        ref_start_y = er.get("start_y")
        ref_start_z = er.get("start_z")
        if merge:
            # Extension-only references (entire/dataset-row/case-target) do not
            # travel through _apply_coding, so dedupe them here too; otherwise
            # repeated merge-skip imports silently duplicate them.
            existing = project.query_one(
                """SELECT id FROM coding_references
                   WHERE code_id = ? AND source_id = ?
                     AND COALESCE(region_id, '') = ''
                     AND COALESCE(ref_type, 'coding') = ?
                     AND start_x = ? AND length_x = ?
                     AND COALESCE(start_y, -2147483648) = COALESCE(?, -2147483648)
                     AND COALESCE(length_y, -2147483648) = COALESCE(?, -2147483648)
                     AND COALESCE(start_z, -2147483648) = COALESCE(?, -2147483648)
                     AND COALESCE(created_by, '') = COALESCE(?, '')
                   LIMIT 1""",
                (code_id, source_id, ref_type, ref_start_x, ref_length_x,
                 ref_start_y, er.get("length_y"), ref_start_z,
                 er.get("created_by")))
            if existing is not None and existing["id"] in preexisting_ref_ids:
                note_skip("coding_references")
                continue
        rid = str(er.get("id") or "")
        if not _looks_like_uuid(rid) or project.query_one(
                "SELECT 1 FROM coding_references WHERE id = ?", (rid,)) is not None:
            rid = new_id()
        now = utcnow()
        row = {
            "id": rid, "code_id": code_id, "source_id": source_id,
            "region_id": None,
            "ref_type": ref_type,
            "start_x": ref_start_x,
            "length_x": ref_length_x,
            "start_y": ref_start_y, "length_y": er.get("length_y"),
            "start_z": ref_start_z,
            "cluster_id": er.get("cluster_id"), "of_x": er.get("of_x"),
            "created_at": str(er.get("created_at") or now),
            "modified_at": str(er.get("modified_at") or now),
            "created_by": er.get("created_by"), "modified_by": er.get("modified_by"),
            "ai_suggestion_id": None,  # AI links are project-local provenance
        }
        project.execute(
            """INSERT INTO coding_references
               (id, code_id, source_id, region_id, ref_type, start_x, length_x,
                start_y, length_y, start_z, cluster_id, of_x, created_at,
                modified_at, created_by, modified_by)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (row["id"], row["code_id"], row["source_id"], row["region_id"],
             row["ref_type"], row["start_x"], row["length_x"], row["start_y"],
             row["length_y"], row["start_z"], row["cluster_id"], row["of_x"],
             row["created_at"], row["modified_at"], row["created_by"],
             row["modified_by"]),
        )
        project.execute(
            "UPDATE items SET modified_at = ? WHERE id IN (?, ?)",
            (now, code_id, source_id),
        )
        project.touch()
        audit_svc.record_command(
            project, "reference.create", event_type="reference.created",
            item_id=source_id, user_id=row["created_by"],
            detail={"reference_id": rid, "code_id": code_id,
                    "source_id": source_id, "via": "qualix-extension"},
            forward={"op": "insert_rows", "table": "coding_references",
                     "rows": [row]},
            inverse={"op": "delete_rows", "table": "coding_references",
                     "where": {"id": rid}},
        )
        counts["coding_references"] += 1

    # Qualix extension case<->source links (whole/span/row bindings).
    for cl in ext_case_links:
        case_guid = str(cl.get("case_guid") or "").strip("{}")
        source_guid = str(cl.get("source_guid") or "").strip("{}")
        case_id = item_map.get(case_guid)
        source_id = item_map.get(source_guid)
        if not case_id or not source_id:
            note_loss("case_source_link:unknown_endpoint",
                      "extension case/source link endpoint was not imported")
            continue
        case_row = project.query_one(
            "SELECT type FROM items WHERE id = ?", (case_id,))
        source_row = project.query_one(
            "SELECT type FROM items WHERE id = ?", (source_id,))
        if case_row is None or case_row["type"] != ItemType.CASE \
                or source_row is None \
                or source_row["type"] not in (ItemType.SOURCE, ItemType.MEMO):
            note_loss("case_source_link:invalid_endpoint",
                      "extension case/source link endpoint has wrong item type")
            continue
        kind = cl.get("link_kind") or "whole"
        try:
            if kind == "whole":
                result = cases_svc.link_sources(
                    project, case_id, [source_id], link_kind="whole")
            elif kind == "span":
                if cl.get("start_x") is None or cl.get("length_x") is None:
                    raise ValueError("span link missing coordinates")
                result = cases_svc.link_sources(
                    project, case_id, [source_id], link_kind="span",
                    spans=[{"start_x": int(cl["start_x"]),
                            "length_x": int(cl["length_x"])}])
            elif kind == "row":
                if cl.get("start_y") is None or cl.get("length_y") is None:
                    raise ValueError("row link missing coordinates")
                result = cases_svc.link_sources(
                    project, case_id, [source_id], link_kind="row",
                    rows=[{"start_y": int(cl["start_y"]),
                           "length_y": int(cl["length_y"]),
                           "start_z": (int(cl["start_z"])
                                       if cl.get("start_z") is not None else None),
                           "length_z": (int(cl["length_z"])
                                        if cl.get("length_z") is not None else None)}])
            else:
                raise ValueError(f"unknown link_kind: {kind!r}")
            counts["case_source_links"] += int(result.get("created") or 0)
        except (ValueError, TypeError) as exc:
            note_loss("case_source_link:invalid",
                      f"extension case/source link was not restored: {exc}")

    # Extension annotations (standard notes/selections otherwise look like
    # memos to an external reader).
    if ext_annotations:
        from . import annotations as annotations_svc
        counts["annotations"] = 0
        for ann in ext_annotations:
            item_guid = str(ann.get("item_guid") or ann.get("source_guid")
                            or "").strip("{}")
            if item_guid.casefold() in (
                    withdrawn_guids | withdrawn_note_guids):
                note_loss("annotation:withdrawn_item",
                          "annotation target belongs to a withdrawn source/memo")
                continue
            item_id = item_map.get(item_guid)
            if not item_id and project.query_one(
                    "SELECT 1 FROM items WHERE id = ?", (item_guid,)):
                item_id = item_guid
            if not item_id:
                note_loss("annotation:unknown_item",
                          "annotation target item was not imported")
                continue
            if ann.get("region_id"):
                note_loss("annotation:region_bound",
                          "region-bound annotation is not restored")
                continue
            try:
                start_x = int(ann.get("start_x") or 0)
                length_x = int(ann.get("length_x") or 0)
            except (TypeError, ValueError):
                note_loss("annotation:invalid_span",
                          "annotation coordinates were invalid")
                continue
            span_map = source_span_maps.get(item_id)
            if span_map is not None:
                ms, me = span_map(start_x, start_x + max(0, length_x))
                start_x = ms
                length_x = max(0, int(me) - int(ms))
            creator = ann.get("created_by")
            if creator and project.query_one(
                    "SELECT 1 FROM users WHERE id = ?", (creator,)) is None:
                creator = None
            if merge:
                dup_ann = project.query_one(
                    """SELECT id FROM annotations
                       WHERE item_id = ? AND start_x = ? AND length_x = ?
                         AND text = ? AND COALESCE(created_by, '') = COALESCE(?, '')
                       LIMIT 1""",
                    (item_id, start_x, length_x, str(ann.get("text") or ""),
                     creator))
                if dup_ann is not None:
                    note_skip("annotations")
                    continue
            try:
                annotations_svc.create(
                    project, item_id, str(ann.get("text") or ""),
                    start_x=start_x, length_x=length_x,
                    created_by=creator)
                counts["annotations"] += 1
            except (ValueError, KeyError) as exc:
                note_loss("annotation:invalid", f"annotation not restored: {exc}")

    # Extension AI provenance: restore runs, suggestions, grounding checks,
    # decisions and ref back-links.  A project with withdrawal tombstones must
    # never ingest archived provider output (it may contain revoked text).
    if ((ext_ai_runs or ext_ai_suggestions) and project.query_one(
            "SELECT 1 FROM consent_tombstones LIMIT 1") is not None):
        note_loss("ai_provenance:withdrawn_history",
                  "AI provenance/output skipped because the project has "
                  "withdrawal tombstones")
        ext_ai_runs = []
        ext_ai_suggestions = []
        ext_ai_grounding = []
        ext_ai_decisions = []
    if ext_ai_runs or ext_ai_suggestions or ext_ai_decisions:
        now_ts = utcnow()
        rename_mode = bool(merge and duplicate_policy == "rename")
        ai_run_map: dict[str, str] = {}
        ai_sid_map: dict[str, str] = {}

        def _journal_ai_run(rid: str) -> None:
            run_row = dict(project.query_one(
                "SELECT * FROM ai_runs WHERE id = ?", (rid,)))
            audit_svc.record_command(
                project, "ai_run.import", event_type="ai_run.imported",
                item_id=rid,
                detail={"run_id": rid, "via": "qualix-extension"},
                forward={"op": "insert_rows", "table": "ai_runs",
                         "rows": [run_row]},
                inverse={"op": "delete_rows", "table": "ai_runs",
                         "where": {"id": rid}})

        def _insert_fallback_run(orig_run: str | None) -> str:
            cand = orig_run if (orig_run and _looks_like_uuid(orig_run)
                                and project.query_one(
                                    "SELECT 1 FROM ai_runs WHERE id = ?",
                                    (orig_run,)) is None) else new_id()
            project.execute(
                """INSERT INTO ai_runs
                   (id, provider, model, prompt_name, prompt_hash, params,
                    source_id, source_hash, output, tokens_in, tokens_out,
                    cost_usd, status, created_at, created_by)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (cand, "imported", "imported", "", "", "{}", None, "",
                 "{}", 0, 0, 0, "completed", now_ts, None))
            _journal_ai_run(cand)
            if orig_run:
                ai_run_map[orig_run] = cand
            return cand

        for run in ext_ai_runs:
            orig_rid = str(run.get("id") or "").strip("{}")
            rid = orig_rid
            if orig_rid and project.query_one(
                    "SELECT 1 FROM ai_runs WHERE id = ?", (orig_rid,)) is not None:
                if not rename_mode:
                    continue
                rid = new_id()
            if not rid:
                rid = new_id()
            source_guid = str(run.get("source_id") or "").strip("{}")
            source_id = item_map.get(source_guid) if source_guid else None
            if source_guid.casefold() in withdrawn_guids:
                note_loss("ai_run:withdrawn_source",
                          "AI run source GUID belongs to a withdrawn source")
                continue
            if source_guid and not source_id and project.query_one(
                    "SELECT 1 FROM items WHERE id = ? AND type = 'source'",
                    (source_guid,)) is not None:
                source_id = source_guid
            if source_guid and not source_id:
                # The source was withdrawn/tombstoned or otherwise not
                # imported: never persist a run (or its raw output/quotes)
                # without its source.
                note_loss("ai_run:unknown_source",
                          "AI run source was not imported or was withdrawn")
                continue
            creator = run.get("created_by")
            if creator and project.query_one(
                    "SELECT 1 FROM users WHERE id = ?", (creator,)) is None:
                creator = None
            project.execute(
                """INSERT INTO ai_runs
                   (id, provider, model, prompt_name, prompt_hash, params,
                    source_id, source_hash, output, tokens_in, tokens_out,
                    cost_usd, status, created_at, created_by)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (rid, str(run.get("provider") or "imported"),
                 str(run.get("model") or "imported"),
                 str(run.get("prompt_name") or ""),
                 str(run.get("prompt_hash") or ""),
                 json.dumps(run.get("params") if isinstance(
                     run.get("params"), dict) else {}),
                 source_id, str(run.get("source_hash") or ""),
                 str(run.get("output") or "{}"),
                 int(run.get("tokens_in") or 0),
                 int(run.get("tokens_out") or 0),
                 float(run.get("cost_usd") or 0),
                 str(run.get("status") or "completed"),
                 str(run.get("created_at") or now_ts), creator))
            _journal_ai_run(rid)
            if orig_rid:
                ai_run_map[orig_rid] = rid
            project.touch()
            counts["ai_runs"] = counts.get("ai_runs", 0) + 1
        for sg in ext_ai_suggestions:
            ext_sid = str(sg.get("id") or "").strip("{}")
            if (merge and not rename_mode and ext_sid
                    and _looks_like_uuid(ext_sid)
                    and project.query_one(
                        "SELECT 1 FROM ai_suggestions WHERE id = ?",
                        (ext_sid,)) is not None):
                ai_sid_map[ext_sid] = ext_sid
                note_skip("ai_suggestions")
                continue
            sid = ext_sid
            if sid and (not _looks_like_uuid(sid) or project.query_one(
                    "SELECT 1 FROM ai_suggestions WHERE id = ?",
                    (sid,)) is not None):
                sid = new_id()
            if not sid:
                sid = new_id()
            source_guid = str(sg.get("source_guid") or "").strip("{}")
            source_id = item_map.get(source_guid) if source_guid else None
            if source_guid.casefold() in withdrawn_guids:
                note_loss("ai_suggestion:withdrawn_source",
                          "AI suggestion source GUID belongs to a withdrawn "
                          "source")
                continue
            if source_guid and not source_id and project.query_one(
                    "SELECT 1 FROM items WHERE id = ? AND type = 'source'",
                    (source_guid,)) is not None:
                source_id = source_guid
            if not source_id or not project.query_one(
                    "SELECT 1 FROM items WHERE id = ?", (source_id,)):
                note_loss("ai_suggestion:unknown_source",
                          "AI suggestion source was not imported")
                continue
            orig_run = str(sg.get("run_id") or "").strip("{}")
            run_id = ai_run_map.get(orig_run) if orig_run else None
            if run_id is None and orig_run and not rename_mode \
                    and project.query_one(
                        "SELECT 1 FROM ai_runs WHERE id = ?", (orig_run,)) \
                    is not None:
                run_id = orig_run
            if run_id is None:
                run_id = _insert_fallback_run(orig_run or None)
            code_guid = str(sg.get("code_guid") or "").strip("{}")
            code_id = code_map.get(code_guid)
            if code_id is None and code_guid and project.query_one(
                    "SELECT 1 FROM items WHERE id = ?", (code_guid,)):
                code_id = code_guid
            try:
                sx = int(sg.get("start_x") or 0)
                lx = int(sg.get("length_x") or 0)
            except (TypeError, ValueError):
                sx, lx = 0, 0
            if merge and not rename_mode and not (
                    ext_sid and _looks_like_uuid(ext_sid)):
                dup_sg = project.query_one(
                    """SELECT s.id FROM ai_suggestions s
                       LEFT JOIN coding_references r ON r.ai_suggestion_id = s.id
                       WHERE s.run_id = ? AND s.source_id = ?
                         AND COALESCE(s.code_id, '') = COALESCE(?, '')
                         AND s.start_x = ? AND s.length_x = ? AND s.quote = ?
                         AND (
                           (r.id IS NOT NULL AND COALESCE(r.created_by, '') = COALESCE(?, ''))
                           OR (r.id IS NULL AND (
                                 COALESCE(s.decided_by, '') = COALESCE(?, '')
                                 OR s.status IN ('rejected', 'stale', 'suggested')))
                         )
                       LIMIT 1""",
                    (run_id, source_id, code_id, sx, lx,
                     str(sg.get("quote") or ""),
                     sg.get("linked_ref_created_by") or '', 
                     sg.get("linked_ref_created_by") or sg.get("decided_by") or ''))
                if dup_sg is not None:
                    if ext_sid:
                        ai_sid_map[ext_sid] = dup_sg["id"]
                    note_skip("ai_suggestions")
                    continue
            decided_by_raw = sg.get("decided_by")
            if "linked_ref_created_by" in sg:
                match_actor = sg.get("linked_ref_created_by")
            else:
                match_actor = decided_by_raw
            ref_guid = str(sg.get("coding_reference_guid") or "").strip("{}")
            ref_id = imported_ref_by_ext_guid.get(ref_guid) if ref_guid else None
            if ref_guid and ref_id is None:
                ref_row = project.query_one(
                    "SELECT * FROM coding_references WHERE id = ?",
                    (ref_guid,))
                if ref_row is not None \
                        and ref_row["source_id"] == source_id \
                        and (not code_id or ref_row["code_id"] == code_id) \
                        and (ref_row["ai_suggestion_id"] in (None, "", sid)):
                    ref_id = ref_guid
            if ref_id is None:
                # Match only the same coder's unlinked reference (AI
                # confirmation records created_by = deciding user).  This
                # prevents identical human and AI codings from swapping
                # provenance on re-import.
                match = project.query_one(
                    """SELECT id FROM coding_references
                       WHERE source_id = ? AND COALESCE(code_id, '') = COALESCE(?, '')
                         AND start_x = ?
                         AND COALESCE(created_by, '') = COALESCE(?, '')
                         AND (ai_suggestion_id IS NULL OR ai_suggestion_id = ?)
                       ORDER BY ABS(length_x - ?), id LIMIT 1""",
                    (source_id, code_id, sx, match_actor or '', sid, lx))
                if match is not None:
                    ref_id = match["id"]
            decided_by = decided_by_raw
            if decided_by and project.query_one(
                    "SELECT 1 FROM users WHERE id = ?", (decided_by,)) is None:
                decided_by = None
            status_val = str(sg.get("status") or "suggested")
            if status_val == "confirmed" and ref_id is None:
                note_loss("ai_suggestion:confirmed_without_reference",
                          "confirmed AI suggestion had no matching imported "
                          "reference; imported as suggested")
                status_val = "suggested"
            if ref_id is not None:
                ref_existing = project.query_one(
                    "SELECT ai_suggestion_id FROM coding_references WHERE id = ?",
                    (ref_id,))
                if ref_existing is not None and ref_existing[
                        "ai_suggestion_id"] not in (None, "", sid):
                    note_loss("ai_provenance:reference_already_linked",
                              "reference already carries another AI "
                              "suggestion; suggestion imported unlinked")
                    ref_id = None
                    if status_val == "confirmed":
                        status_val = "suggested"
            project.execute(
                """INSERT INTO ai_suggestions
                   (id, run_id, source_id, code_id, start_x, length_x, quote,
                    rationale, confidence, status, grounded, source_hash,
                    coding_reference_id, created_at, updated_at, decided_by,
                    decided_at, decision_note)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (sid, run_id, source_id, code_id, sx, lx,
                 str(sg.get("quote") or ""), str(sg.get("rationale") or ""),
                 sg.get("confidence"), status_val,
                 1 if sg.get("grounded") else 0,
                 str(sg.get("source_hash") or ""), ref_id,
                 str(sg.get("created_at") or now_ts),
                 str(sg.get("updated_at") or now_ts), decided_by,
                 sg.get("decided_at"), str(sg.get("decision_note") or "")))
            if ext_sid:
                ai_sid_map[ext_sid] = sid
            sug_row = dict(project.query_one(
                "SELECT * FROM ai_suggestions WHERE id = ?", (sid,)))
            audit_svc.record_command(
                project, "ai_suggestion.import",
                event_type="ai_suggestion.imported", item_id=source_id,
                detail={"suggestion_id": sid, "via": "qualix-extension"},
                forward={"op": "insert_rows", "table": "ai_suggestions",
                         "rows": [sug_row]},
                inverse={"op": "delete_rows", "table": "ai_suggestions",
                         "where": {"id": sid}})
            if ref_id is not None:
                ref_before = dict(project.query_one(
                    "SELECT * FROM coding_references WHERE id = ?", (ref_id,)))
                project.execute(
                    "UPDATE coding_references SET ai_suggestion_id = ? "
                    "WHERE id = ?", (sid, ref_id))
                ref_after = dict(project.query_one(
                    "SELECT * FROM coding_references WHERE id = ?", (ref_id,)))
                audit_svc.record_command(
                    project, "reference.link_ai",
                    event_type="reference.ai_linked", item_id=source_id,
                    detail={"reference_id": ref_id, "suggestion_id": sid},
                    forward={"op": "restore_rows",
                             "table": "coding_references", "key": "id",
                             "rows": [ref_after]},
                    inverse={"op": "restore_rows",
                             "table": "coding_references", "key": "id",
                             "rows": [ref_before]})
            project.touch()
            counts["ai_suggestions"] = counts.get("ai_suggestions", 0) + 1
        # Restore grounding checks (or synthesize one so the consistency
        # invariant holds for grounded imported suggestions).
        gc_by_sid: dict[str, list[dict[str, Any]]] = {}
        for gc in ext_ai_grounding:
            gsid = str(gc.get("suggestion_id") or "").strip("{}")
            if gsid:
                gc_by_sid.setdefault(gsid, []).append(gc)
        for sg in ext_ai_suggestions:
            ext_sid = str(sg.get("id") or "").strip("{}")
            local_sid = ai_sid_map.get(ext_sid)
            if local_sid is None and ext_sid and project.query_one(
                    "SELECT 1 FROM ai_suggestions WHERE id = ?", (ext_sid,)):
                local_sid = ext_sid
            if local_sid is None:
                continue
            existing_gc = project.scalar(
                "SELECT COUNT(*) FROM ai_grounding_checks WHERE suggestion_id = ?",
                (local_sid,))
            if existing_gc:
                continue
            rows_gc = gc_by_sid.get(ext_sid) or []
            if not rows_gc:
                if not sg.get("grounded"):
                    continue
                rows_gc = [{"method": "imported", "matched": True,
                            "coverage": 1.0, "detail": "{}",
                            "checked_at": utcnow()}]
            for gc in rows_gc:
                gid = str(gc.get("id") or "")
                if not _looks_like_uuid(gid) or project.query_one(
                        "SELECT 1 FROM ai_grounding_checks WHERE id = ?",
                        (gid,)) is not None:
                    gid = new_id()
                try:
                    cov = float(gc.get("coverage") or 0)
                except (TypeError, ValueError):
                    cov = 0.0
                project.execute(
                    """INSERT INTO ai_grounding_checks
                       (id, suggestion_id, method, matched, coverage, detail,
                        checked_at)
                       VALUES (?,?,?,?,?,?,?)""",
                    (gid, local_sid, str(gc.get("method") or "exact"),
                     1 if gc.get("matched") else 0, cov,
                     str(gc.get("detail") or "{}"),
                     str(gc.get("checked_at") or utcnow())))
                gc_row = dict(project.query_one(
                    "SELECT * FROM ai_grounding_checks WHERE id = ?", (gid,)))
                audit_svc.record_command(
                    project, "ai_grounding.import",
                    event_type="ai_grounding.imported", item_id=local_sid,
                    detail={"grounding_id": gid, "via": "qualix-extension"},
                    forward={"op": "insert_rows",
                             "table": "ai_grounding_checks",
                             "rows": [gc_row]},
                    inverse={"op": "delete_rows",
                             "table": "ai_grounding_checks",
                             "where": {"id": gid}})
                counts["ai_grounding_checks"] = counts.get(
                    "ai_grounding_checks", 0) + 1
        # Restore confirmation provenance as append-only confirmation events
        # (the same source identity_svc.confirmation_provenance reads first).
        # No project-settings mutation/journal is made, so Undo can never roll
        # back privacy_revision, consent tokens or an autonomy lock.
        if ext_ai_decisions:
            _existing_confirmed: set[str] = set()
            for _ev in project.query(
                    "SELECT detail FROM event_log "
                    "WHERE event_type = 'ai.suggestion_confirmed'"):
                try:
                    _det = json.loads(_ev["detail"] or "{}")
                except (TypeError, ValueError):
                    continue
                if isinstance(_det, dict) and isinstance(
                        _det.get("suggestion_id"), str):
                    _existing_confirmed.add(_det["suggestion_id"])
            _preexisting_confirmed = set(_existing_confirmed)
            for dec in ext_ai_decisions:
                if str(dec.get("decision") or "") != "confirmed":
                    continue
                old_sid = str(dec.get("suggestion_id") or "").strip("{}")
                local_sid = ai_sid_map.get(old_sid)
                if not local_sid:
                    continue
                if merge and local_sid in _preexisting_confirmed:
                    continue
                source = str(dec.get("decision_source") or "human")
                if source not in ("human", "autonomy"):
                    source = "human"
                old_run = str(dec.get("run_id") or "").strip("{}")
                local_run = ai_run_map.get(old_run, old_run) if old_run else None
                old_src = str(dec.get("source_id") or "").strip("{}")
                local_src = (item_map.get(old_src) or (
                    old_src if old_src and project.query_one(
                        "SELECT 1 FROM items WHERE id = ?", (old_src,)) else None))
                old_code = str(dec.get("code_id") or "").strip("{}")
                local_code = (code_map.get(old_code) or (
                    old_code if old_code and project.query_one(
                        "SELECT 1 FROM items WHERE id = ?", (old_code,)) else None))
                actor = dec.get("decided_by")
                if actor and project.query_one(
                        "SELECT 1 FROM users WHERE id = ?", (actor,)) is None:
                    actor = None
                audit_svc.record_event(
                    project, "ai.suggestion_confirmed", item_id=local_src,
                    user_id=actor if source == "human" else None,
                    occurred_at=str(dec.get("at") or now_ts),
                    detail={"suggestion_id": local_sid,
                            "run_id": local_run, "code_id": local_code,
                            "decision_source": source,
                            "decided_by": actor,
                            "decided_at": str(dec.get("at") or now_ts),
                            "from_status": "suggested",
                            "to_status": "confirmed",
                            "via": "qualix-extension"})
                _existing_confirmed.add(local_sid)

    if skipped:
        counts["skipped"] = skipped
    counts["title_applied"] = bool(_title_applied)
    counts["description_applied"] = bool(_description_applied)
    counts["losses"] = losses
    project.touch()
    audit_svc.record_event(project, "qdpx.imported",
                           detail={"file": p.name,
                                   "counts": {k: v for k, v in counts.items()
                                              if k != "losses"},
                                   "loss_count": len(losses)})
    project.commit()
    return counts


def _child_text(el: ET.Element, local_name: str) -> str | None:
    for c in el:
        if _local(c.tag) == local_name:
            return c.text or ""
    return None


def _read_zip_bytes(files: dict[str, bytes], path: str) -> bytes | None:
    if not path:
        return None
    raw = path.strip()
    if "://" in raw:
        scheme, rest = raw.split("://", 1)
        if scheme.lower() in ("internal", "file", "relative", "qlx"):
            raw = rest
    key = _normalize_archive_path(raw)
    norm_files = {_normalize_archive_path(n): data for n, data in files.items()}
    if key in norm_files:
        return norm_files[key]
    if not key:
        return None
    suffix_matches = [data for n, data in norm_files.items()
                      if n.endswith("/" + key)]
    if len(suffix_matches) == 1:
        return suffix_matches[0]
    base = key.rsplit("/", 1)[-1]
    base_matches = [data for n, data in norm_files.items()
                    if n.rsplit("/", 1)[-1] == base]
    if len(base_matches) == 1:
        return base_matches[0]
    return None

def _read_zip_asset(files: dict[str, bytes], path: str) -> bytes | None:
    """Resolve an asset path strictly; no cross-folder basename guesswork.

    A path with directories must match that exact normalized member.  Only a
    bare filename may match a unique member at any depth (convenience for
    external archives that store files under a packaging folder).
    """
    if not path:
        return None
    raw = str(path).strip()
    if "://" in raw:
        scheme, rest = raw.split("://", 1)
        if scheme.lower() in ("internal", "file", "relative", "qlx"):
            raw = rest
    key = raw.replace("\\", "/").lstrip("/")
    while key.startswith("./"):
        key = key[2:]
    normalized = {
        _normalize_archive_path(n): data
        for n, data in files.items()}
    if key in normalized:
        return normalized[key]
    if not key:
        return None
    if "/" in key:
        # Relative paths such as ``internal://B/doc.txt`` are allowed to
        # resolve under the archive's standard Sources/ prefix, but only by
        # full relative suffix.  Never fall back to a basename match, which
        # could silently substitute an unrelated asset from another folder.
        suffix_matches = [data for n, data in normalized.items()
                          if n.endswith("/" + key)]
        return suffix_matches[0] if len(suffix_matches) == 1 else None
    matches = [data for n, data in normalized.items()
               if n.rsplit("/", 1)[-1] == key]
    return matches[0] if len(matches) == 1 else None


def _read_zip_text(files: dict[str, bytes], path: str) -> str:
    data = _read_zip_bytes(files, path)
    return sources_svc.decode_text_bytes(data) if data is not None else ""


def _looks_like_uuid(value: str) -> bool:
    import re

    return bool(re.fullmatch(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
        value))
