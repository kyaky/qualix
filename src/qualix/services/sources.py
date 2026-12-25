"""Sources: importing files/text, plain-text storage, transcript regions and FTS."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import unicodedata
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from ..constants import ItemType, SourceFormat, TEXT_FORMATS
from ..db import ConflictError, Project, new_id, utcnow
from ..text import word_count
from . import audit as audit_svc
from . import items as items_svc

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


ORIGINAL_MEDIA_FORMATS = {
    SourceFormat.PDF, SourceFormat.PICTURE, SourceFormat.AUDIO,
    SourceFormat.VIDEO,
}
PREVIEWABLE_FORMATS = ORIGINAL_MEDIA_FORMATS
DEFAULT_MAX_SOURCE_ORIGINAL_BYTES = 64 * 1024 * 1024

_FORMAT_MIME = {
    SourceFormat.PDF: "application/pdf",
    SourceFormat.PICTURE: "image/*",
    SourceFormat.AUDIO: "audio/mpeg",
    SourceFormat.VIDEO: "video/mp4",
    SourceFormat.HTML: "application/octet-stream",
    SourceFormat.DOCX: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}

_CONTAINER_MIME = {
    "pdf": "application/pdf",
    "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif",
    "bmp": "image/bmp", "tiff": "image/tiff", "webp": "image/webp",
    "mp3": "audio/mpeg", "wav": "audio/wav", "ogg": "audio/ogg",
    "flac": "audio/flac", "m4a": "audio/mp4",
    "mp4": "video/mp4", "webm": "video/webm", "avi": "video/x-msvideo",
    "ogv": "video/ogg", "mov": "video/quicktime", "mpeg": "video/mpeg",
    "flv": "video/x-flv",
}
_CONTAINER_SUFFIX = {
    "pdf": ".pdf", "jpeg": ".jpg", "png": ".png", "gif": ".gif",
    "bmp": ".bmp", "tiff": ".tif", "webp": ".webp",
    "mp3": ".mp3", "wav": ".wav", "ogg": ".ogg", "flac": ".flac",
    "m4a": ".m4a", "mp4": ".mp4", "webm": ".webm", "avi": ".avi",
    "ogv": ".ogv", "mov": ".mov", "mpeg": ".mpeg", "flv": ".flv",
}


def _format_mime(fmt: str | None) -> str:
    return _FORMAT_MIME.get(str(fmt or ""), "application/octet-stream")


def sniff_media_container(fmt: str, head: bytes) -> tuple[str, str] | None:
    """Validate media bytes against a source format; return (container, mime)."""
    h = bytes(head[:32])
    container: str | None = None
    if fmt == SourceFormat.PDF:
        container = "pdf" if h.startswith(b"%PDF-") else None
    elif fmt == SourceFormat.PICTURE:
        if h.startswith(b"\xff\xd8\xff"):
            container = "jpeg"
        elif h.startswith(b"\x89PNG\r\n\x1a\n"):
            container = "png"
        elif h.startswith(b"GIF87a") or h.startswith(b"GIF89a"):
            container = "gif"
        elif h.startswith(b"BM"):
            container = "bmp"
        elif h.startswith(b"II*\x00") or h.startswith(b"MM\x00*"):
            container = "tiff"
        elif h.startswith(b"RIFF") and h[8:12] == b"WEBP":
            container = "webp"
    elif fmt == SourceFormat.AUDIO:
        if h.startswith(b"ID3") or h[:2] in (
                b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
            container = "mp3"
        elif h.startswith(b"RIFF") and h[8:12] == b"WAVE":
            container = "wav"
        elif h.startswith(b"OggS"):
            container = "ogg"
        elif h.startswith(b"fLaC"):
            container = "flac"
        elif h[4:8] == b"ftyp":
            container = "m4a"
    elif fmt == SourceFormat.VIDEO:
        if h.startswith(b"\x1aE\xdf\xa3"):
            container = "webm"
        elif h.startswith(b"RIFF") and h[8:12] == b"AVI ":
            container = "avi"
        elif h.startswith(b"OggS"):
            container = "ogv"
        elif h[4:8] == b"ftyp":
            container = "mp4"
        elif h[4:8] in (b"moov", b"mdat", b"wide"):
            container = "mov"
        elif h.startswith(b"\x00\x00\x01\xba"):
            container = "mpeg"
        elif h.startswith(b"FLV\x01"):
            container = "flv"
    if container is None:
        return None
    return container, _CONTAINER_MIME[container]


def original_byte_limit() -> int:
    raw = os.environ.get("QUALIX_MAX_SOURCE_ORIGINAL_BYTES", "").strip()
    if not raw:
        return DEFAULT_MAX_SOURCE_ORIGINAL_BYTES
    try:
        value = int(raw, 10)
    except ValueError:
        raise ValueError(
            "QUALIX_MAX_SOURCE_ORIGINAL_BYTES must be a positive integer") from None
    if value <= 0:
        raise ValueError(
            "QUALIX_MAX_SOURCE_ORIGINAL_BYTES must be a positive integer")
    return value


def original_mime_type(fmt: str | None, metadata: Any = None) -> str:
    if isinstance(metadata, dict):
        media = metadata.get("media")
        if isinstance(media, dict):
            mime = media.get("mime_type")
            if isinstance(mime, str) and mime.strip():
                return mime.strip()
    return _format_mime(fmt)


def original_extension(fmt: str | None, metadata: Any = None) -> str:
    if isinstance(metadata, dict):
        media = metadata.get("media")
        if isinstance(media, dict):
            container = media.get("container")
            if isinstance(container, str) and container in _CONTAINER_SUFFIX:
                return _CONTAINER_SUFFIX[container]
    return {
        SourceFormat.PDF: ".pdf", SourceFormat.PICTURE: ".img",
        SourceFormat.AUDIO: ".audio", SourceFormat.VIDEO: ".video",
        SourceFormat.HTML: ".html", SourceFormat.MARKDOWN: ".md",
        SourceFormat.DOCX: ".docx", SourceFormat.DATASET: ".csv",
    }.get(str(fmt or ""), ".bin")


def get(project: Project, item_id: str) -> dict[str, Any] | None:
    """Return the JSON-safe source record.

    The raw original file bytes (``content``) are deliberately excluded: they
    are not JSON-serialisable and can be large.  Use :func:`get_content` when
    the bytes are actually needed.
    """
    row = project.query_one(
        """SELECT s.*, i.name, i.hierarchical_name, i.description, i.created_at,
                  i.modified_at AS item_modified_at, i.created_by
           FROM sources s JOIN items i ON i.id = s.item_id
           WHERE s.item_id = ?""",
        (item_id,),
    )
    if row is None:
        return None
    d = dict(row)
    raw_content = d.pop("content", None)
    d["has_content"] = (raw_content is not None
                        or d.get("blob_sha256") is not None)
    for key in ("metadata",):
        try:
            d[key] = json.loads(d.get(key) or "{}")
        except json.JSONDecodeError:
            d[key] = {}
    original = {"available": False, "format": d.get("format") or "text"}
    if d["has_content"]:
        size = None
        if d.get("blob_sha256"):
            size = project.scalar(
                "SELECT size_bytes FROM source_blobs WHERE sha256 = ?",
                (d["blob_sha256"],))
        if size is None and raw_content is not None:
            size = len(raw_content)
        media = d["metadata"].get("media") if isinstance(d["metadata"], dict) else None
        media = media if isinstance(media, dict) else {}
        original = {
            "available": size is not None,
            "format": d.get("format") or "text",
            "byte_length": int(size) if size is not None else None,
            "sha256": d.get("blob_sha256") or d.get("sha256"),
            "container": media.get("container"),
            "mime_type": media.get("mime_type") or _format_mime(d.get("format")),
            "filename": media.get("filename"),
        }
    d["original"] = original
    return d


def get_content(project: Project, item_id: str) -> bytes | None:
    """Raw imported file bytes for a source (``None`` for text-only sources)."""
    row = project.query_one(
        """SELECT s.content, s.blob_sha256, b.data AS blob_data
           FROM sources s LEFT JOIN source_blobs b
             ON b.sha256 = s.blob_sha256
           WHERE s.item_id = ?""", (item_id,)
    )
    if row is None:
        raise KeyError(f"source not found: {item_id}")
    if row["blob_sha256"] is not None and row["blob_data"] is not None:
        return bytes(row["blob_data"])
    return row["content"]


SOURCE_ORIGINS = (
    "local", "pasted", "url", "email", "qdpx", "legacy",
    "survey_response", "survey_question",
)

IMPORT_DEFAULTS: dict[str, Any] = {
    "consent_policy": "unlinked",
    "consent_id": None,
    "duplicate_policy": "rename",
    "create_case_per_source": False,
    "scan_pii_on_import": False,
    "pii_warn_threshold": 1,
}


def get_import_defaults(project: Project) -> dict[str, Any]:
    raw = project.settings().get("import_defaults")
    out = dict(IMPORT_DEFAULTS)
    if isinstance(raw, dict):
        for key in IMPORT_DEFAULTS:
            if key in raw:
                out[key] = raw[key]
    if out.get("consent_policy") not in ("unlinked", "link_existing"):
        out["consent_policy"] = "unlinked"
    if out.get("duplicate_policy") not in ("rename", "skip", "replace", "fail"):
        out["duplicate_policy"] = "rename"
    if not isinstance(out.get("consent_id"), str):
        out["consent_id"] = None
    for key in ("create_case_per_source", "scan_pii_on_import"):
        out[key] = bool(out.get(key))
    thr = out.get("pii_warn_threshold")
    if isinstance(thr, bool) or not isinstance(thr, int) or thr < 1:
        out["pii_warn_threshold"] = 1
    return out


def set_import_defaults(project: Project, updates: dict[str, Any], *,
                        user_id: str | None = None) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if not isinstance(updates, dict):
        raise ValueError("import_defaults updates must be an object")
    unknown = sorted(set(updates) - set(IMPORT_DEFAULTS))
    if unknown:
        raise ValueError(
            "unknown import_defaults field(s): " + ", ".join(unknown))
    current = get_import_defaults(project)
    if "consent_policy" in updates:
        policy = updates["consent_policy"]
        if policy not in ("unlinked", "link_existing"):
            raise ValueError(
                "consent_policy must be 'unlinked' or 'link_existing'")
        current["consent_policy"] = policy
    if "consent_id" in updates:
        cid = updates["consent_id"]
        if cid is not None and (not isinstance(cid, str) or not cid.strip()):
            raise ValueError("consent_id must be a consent record id or null")
        current["consent_id"] = cid.strip() if isinstance(cid, str) else None
    if "duplicate_policy" in updates:
        policy = updates["duplicate_policy"]
        if policy not in DUPLICATE_POLICIES:
            raise ValueError("duplicate_policy must be one of: "
                             + ", ".join(DUPLICATE_POLICIES))
        current["duplicate_policy"] = policy
    for key in ("create_case_per_source", "scan_pii_on_import"):
        if key in updates:
            if not isinstance(updates[key], bool):
                raise ValueError(f"{key} must be a boolean")
            current[key] = updates[key]
    if "pii_warn_threshold" in updates:
        thr = updates["pii_warn_threshold"]
        if isinstance(thr, bool) or not isinstance(thr, int)                 or not (1 <= thr <= 1000):
            raise ValueError("pii_warn_threshold must be an integer 1..1000")
        current["pii_warn_threshold"] = thr
    if current["consent_policy"] == "link_existing":
        if not current["consent_id"]:
            raise ValueError(
                "consent_id is required when consent_policy is link_existing")
        row = project.query_one(
            "SELECT status FROM consent_records WHERE id = ?",
            (current["consent_id"],))
        if row is None:
            raise KeyError(f"consent not found: {current['consent_id']}")
        if row["status"] == "declined":
            raise ValueError("CONSENT_DECLINED: consent is declined")
    with project.transaction():
        settings = project.settings()
        settings["import_defaults"] = current
        project.execute(
            "UPDATE project SET settings = ?, modified_at = ?",
            (json.dumps(settings, ensure_ascii=False), utcnow()))
        project.touch()
        audit_svc.record_event(
            project, "import.defaults_updated",
            detail={"import_defaults": current}, user_id=user_id)
    return current


def _validate_link_consent(project: Project,
                           consent_id: str | None) -> dict[str, Any] | None:
    if consent_id is None:
        return None
    if not isinstance(consent_id, str) or not consent_id.strip():
        raise ValueError("consent_id must be a non-empty string")
    cid = consent_id.strip()
    row = project.query_one(
        "SELECT id, status FROM consent_records WHERE id = ?", (cid,))
    if row is None:
        raise KeyError(f"consent not found: {cid}")
    if row["status"] == "declined":
        raise ValueError(
            "CONSENT_DECLINED: consent is declined and cannot be linked")
    return dict(row)


def compute_text_sha256(text: str) -> str:
    """Content fingerprint for text-only sources (NFC UTF-8)."""
    return hashlib.sha256(
        unicodedata.normalize("NFC", text or "").encode("utf-8")).hexdigest()


def _store_blob(project: Project, data: bytes) -> str:
    blob = bytes(data)
    digest = hashlib.sha256(blob).hexdigest()
    existing = project.query_one(
        "SELECT size_bytes, data FROM source_blobs WHERE sha256 = ?",
        (digest,))
    if existing is not None:
        if int(existing["size_bytes"]) != len(blob) \
                or bytes(existing["data"]) != blob:
            raise ValueError("source blob store hash collision")
        return digest
    project.execute(
        "INSERT INTO source_blobs(sha256, data, size_bytes, created_at) "
        "VALUES (?,?,?,?)", (digest, blob, len(blob), utcnow()))
    return digest


def store_blob_path(project: Project, path: Path, *, sha256: str,
                    byte_length: int | None = None) -> str:
    """Stream a private temporary file into the content-addressed blob store.

    The bytes actually read from the stream are hashed again while writing (or
    comparing against an existing row), and both the final digest and length
    must match the caller's validated metadata.  This closes the window where
    a staging file changes between validation and storage.
    """
    digest = sha256.lower()
    expected = int(byte_length if byte_length is not None else path.stat().st_size)
    existing = project.query_one(
        "SELECT rowid, size_bytes FROM source_blobs WHERE sha256 = ?",
        (digest,))
    if existing is not None:
        if int(existing["size_bytes"]) != expected:
            raise ValueError("source blob store hash collision")
        actual = hashlib.sha256()
        offset = 0
        if hasattr(project.conn, "blobopen"):
            with project.conn.blobopen(
                    "source_blobs", "data", int(existing["rowid"]),
                    readonly=True) as blob:
                with path.open("rb") as handle:
                    while True:
                        chunk = handle.read(1024 * 1024)
                        if not chunk:
                            break
                        if bytes(blob[offset:offset + len(chunk)]) != chunk:
                            raise ValueError("source blob store hash collision")
                        actual.update(chunk)
                        offset += len(chunk)
        else:
            existing_data = bytes(project.conn.execute(
                "SELECT data FROM source_blobs WHERE sha256 = ?",
                (digest,)).fetchone()[0])
            with path.open("rb") as handle:
                while True:
                    chunk = handle.read(1024 * 1024)
                    if not chunk:
                        break
                    if existing_data[offset:offset + len(chunk)] != chunk:
                        raise ValueError("source blob store hash collision")
                    actual.update(chunk)
                    offset += len(chunk)
        if offset != expected or actual.hexdigest() != digest:
            raise ValueError("source blob content changed while storing")
        return digest
    if hasattr(project.conn, "blobopen"):
        project.execute(
            "INSERT INTO source_blobs(sha256, data, size_bytes, created_at) "
            "VALUES (?, zeroblob(?), ?, ?)",
            (digest, expected, expected, utcnow()))
        row = project.query_one(
            "SELECT rowid FROM source_blobs WHERE sha256 = ?", (digest,))
        actual = hashlib.sha256()
        offset = 0
        try:
            with project.conn.blobopen(
                    "source_blobs", "data", int(row["rowid"]),
                    readonly=False) as blob:
                with path.open("rb") as handle:
                    while True:
                        chunk = handle.read(1024 * 1024)
                        if not chunk:
                            break
                        blob[offset:offset + len(chunk)] = chunk
                        actual.update(chunk)
                        offset += len(chunk)
            if offset != expected or actual.hexdigest() != digest:
                raise ValueError("source blob content changed while storing")
        except Exception:
            # The surrounding legacy import transaction rolls back the row;
            # if called standalone, remove the incomplete row explicitly.
            try:
                project.execute(
                    "DELETE FROM source_blobs WHERE sha256 = ?", (digest,))
            except Exception:
                pass
            raise
    else:
        # Python 3.10 lacks Connection.blobopen; the per-object media limit
        # bounds this fallback allocation and we still verify the exact
        # stream length and digest before accepting the row.
        data = path.read_bytes()
        if len(data) != expected or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("source blob content changed while storing")
        project.execute(
            "INSERT INTO source_blobs(sha256, data, size_bytes, created_at) "
            "VALUES (?,?,?,?)", (digest, data, expected, utcnow()))
    return digest

def _journal_blob_refs(project: Project) -> set[str]:
    """Actual ``sources.blob_sha256`` values held in undo/redo snapshots."""
    refs: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("table") == "sources":
                for row in node.get("rows") or []:
                    if isinstance(row, dict) and row.get("blob_sha256"):
                        refs.add(str(row["blob_sha256"]))
                vals = node.get("values")
                if isinstance(vals, dict) and vals.get("blob_sha256"):
                    refs.add(str(vals["blob_sha256"]))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for row in project.query("SELECT forward, inverse FROM command_journal"):
        for raw in (row["forward"], row["inverse"]):
            try:
                walk(json.loads(raw or "{}"))
            except (TypeError, ValueError):
                continue
    return refs


def gc_source_blobs(project: Project) -> int:
    """Delete content-addressed blobs no source or journal snapshot needs."""
    referenced = {r["blob_sha256"] for r in project.query(
        "SELECT blob_sha256 FROM sources WHERE blob_sha256 IS NOT NULL")}
    referenced |= _journal_blob_refs(project)
    removed = 0
    for row in project.query("SELECT sha256 FROM source_blobs"):
        sha = row["sha256"]
        if sha in referenced:
            continue
        project.execute("DELETE FROM source_blobs WHERE sha256 = ?", (sha,))
        removed += 1
    return removed


def find_duplicates(project: Project, parent_id: str | None,
                    name: str | None, sha256: str | None) -> list[dict[str, Any]]:
    """Find exact/content/name duplicates for an incoming source."""
    norm_name = unicodedata.normalize("NFC", name) if name else None
    out: list[dict[str, Any]] = []
    rows = project.query(
        """SELECT i.id, i.name, i.parent_id, s.sha256, s.blob_sha256
           FROM sources s JOIN items i ON i.id = s.item_id
           WHERE i.type = 'source' ORDER BY i.rowid""")
    for row in rows:
        row_name = unicodedata.normalize("NFC", row["name"] or "")
        # Original-file comparisons must prefer the binary blob digest; a
        # legacy media source keeps the extracted plain-text digest in
        # ``sha256`` while ``blob_sha256`` fingerprints the preserved bytes.
        row_sha = row["blob_sha256"] or row["sha256"]
        same_parent = (row["parent_id"] or None) == (parent_id or None)
        matches_sha = bool(sha256 and row_sha == sha256)
        if matches_sha and same_parent and norm_name is not None \
                and row_name == norm_name:
            out.append({"item_id": row["id"], "name": row["name"],
                        "parent_id": row["parent_id"], "sha256": row_sha,
                        "kind": "exact"})
        else:
            if matches_sha:
                out.append({"item_id": row["id"], "name": row["name"],
                            "parent_id": row["parent_id"], "sha256": row_sha,
                            "kind": "same_content"})
            if same_parent and norm_name is not None and row_name == norm_name:
                out.append({"item_id": row["id"], "name": row["name"],
                            "parent_id": row["parent_id"], "sha256": row_sha,
                            "kind": "same_name"})
    return out


def get_text(project: Project, item_id: str) -> str:
    row = project.query_one(
        "SELECT plain_text FROM sources WHERE item_id = ?", (item_id,)
    )
    if row is None:
        raise KeyError(f"source not found: {item_id}")
    return row["plain_text"] or ""


def list_sources(project: Project) -> list[dict[str, Any]]:
    rows = project.query(
        """SELECT s.item_id, s.format, s.word_count, s.char_count, s.metadata,
                  i.name, i.hierarchical_name, i.modified_at
           FROM sources s JOIN items i ON i.id = s.item_id
           WHERE i.type = 'source'
           ORDER BY i.hierarchical_name"""
    )
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["metadata"] = json.loads(d.get("metadata") or "{}")
        except json.JSONDecodeError:
            d["metadata"] = {}
        out.append(d)
    return out


def add_text(
    project: Project,
    name: str,
    text: str,
    *,
    parent_id: str | None = None,
    subtype: str = SourceFormat.TEXT,
    metadata: dict[str, Any] | None = None,
    content: bytes | None = None,
    created_by: str | None = None,
    item_id: str | None = None,
    origin: str | None = None,
    sha256: str | None = None,
    import_batch_id: str | None = None,
    props: dict[str, Any] | None = None,
    consent_id: str | None = None,
    expected_privacy_revision: int | None = None,
) -> dict[str, Any]:
    """Create a source item whose text is already known.

    Original bytes are stored once in ``source_blobs`` (content-addressed) so
    journal snapshots carry only ``blob_sha256`` rather than base64 file data.
    """
    if not name or not name.strip():
        raise ValueError("source name must not be empty")
    # Canonical Unicode (NFC) keeps offsets and searches identical on Windows
    # and macOS (where file names and clipboards may arrive as NFD).
    text = unicodedata.normalize("NFC", text or "")
    name = unicodedata.normalize("NFC", name)
    meta = dict(metadata or {})
    if origin is None:
        origin = "local" if (content is not None
                             or meta.get("source_file")) else "pasted"
    if origin not in SOURCE_ORIGINS:
        raise ValueError(
            "origin must be one of: " + ", ".join(SOURCE_ORIGINS))
    if sha256 is not None and (not isinstance(sha256, str)
                               or len(sha256) != 64
                               or any(c not in "0123456789abcdef"
                                      for c in sha256.lower())):
        raise ValueError("sha256 must be a 64-character hex digest")
    with project.transaction():
        from . import privacy_guard as privacy_guard_svc
        if expected_privacy_revision is not None or project._tx_depth <= 1:
            privacy_guard_svc.check_privacy(
                project, expected_privacy_revision, None, subject="import")
        consent_row = _validate_link_consent(project, consent_id)
        if consent_row is not None:
            consent_id = consent_row["id"]
        text = text or ""
        blob_sha: str | None = None
        digest = sha256.lower() if isinstance(sha256, str) else None
        if content is not None:
            blob_sha = _store_blob(project, content)
            if digest is None:
                digest = blob_sha
        elif digest is None and subtype != SourceFormat.EXTERNAL:
            digest = compute_text_sha256(text)
        if digest is not None:
            meta.setdefault("sha256", digest)
        item = items_svc.create(
            project,
            type=ItemType.SOURCE,
            subtype=subtype,
            name=name,
            parent_id=parent_id,
            created_by=created_by,
            item_id=item_id,
            props=props,
            commit=False,
        )
        now = utcnow()
        project.execute(
            """INSERT INTO sources
               (item_id, format, plain_text, content, metadata, word_count,
                char_count, modified_at, sha256, origin, import_batch_id,
                blob_sha256)
               VALUES (?,?,?,NULL,?,?,?,?,?,?,?,?)""",
            (
                item["id"], subtype, text,
                json.dumps(meta, ensure_ascii=False),
                word_count(text), len(text), now,
                digest, origin, import_batch_id, blob_sha,
            ),
        )
        _fts_replace(project, item["id"], text)
        consent_ops_forward: list[dict[str, Any]] = []
        consent_ops_inverse: list[dict[str, Any]] = []
        if consent_row is not None:
            project.execute(
                "INSERT OR IGNORE INTO source_consents"
                "(consent_id, source_id, created_at) VALUES (?,?,?)",
                (consent_id, item["id"], now))
            project.execute(
                "INSERT OR IGNORE INTO consent_source_history"
                "(consent_id, source_id, created_at) VALUES (?,?,?)",
                (consent_id, item["id"], now))
            sc_row = dict(project.query_one(
                "SELECT * FROM source_consents WHERE consent_id = ? "
                "AND source_id = ?", (consent_id, item["id"])))
            hist_row = dict(project.query_one(
                "SELECT * FROM consent_source_history WHERE consent_id = ? "
                "AND source_id = ?", (consent_id, item["id"])))
            # History survives undo/redo (like source deletion history) so a
            # later withdrawal can discover deleted/undone source snapshots.
            # Redo only restores source_consents when history still exists and
            # the pair was not explicitly unlinked.
            consent_ops_forward = [
                {"op": "insert_rows", "table": "source_consents",
                 "rows": [sc_row]},
            ]
            consent_ops_inverse = [
                {"op": "delete_rows", "table": "source_consents",
                 "where": {"consent_id": consent_id, "source_id": item["id"]}},
            ]
        project.touch()
        item_row = dict(project.query_one("SELECT * FROM items WHERE id = ?", (item["id"],)))
        source_row = dict(project.query_one(
            "SELECT * FROM sources WHERE item_id = ?", (item["id"],)))
        audit_svc.record_command(
            project, "source.create", event_type="source.created",
            item_id=item["id"], user_id=created_by,
            detail={"name": name, "format": subtype, "chars": len(text),
                    "imported_file": bool(metadata and metadata.get("source_file")),
                    "consent_id": consent_id},
            forward={"ops": [
                {"op": "insert_rows", "table": "items", "rows": [item_row]},
                {"op": "insert_rows", "table": "sources", "rows": [source_row]},
                {"op": "insert_rows", "table": "source_fts",
                 "rows": [{"item_id": item["id"], "text": text}]},
                *consent_ops_forward,
            ]},
            inverse={"ops": [
                {"op": "delete_rows", "table": "source_fts",
                 "where": {"item_id": item["id"]}},
                *consent_ops_inverse,
                {"op": "delete_rows", "table": "items", "where": {"id": item["id"]}},
            ]},
        )
    return get(project, item["id"])  # type: ignore[return-value]


def _common_affixes(old: str, new: str) -> tuple[int, int]:
    """Length of common prefix and (non-overlapping) common suffix."""
    limit = min(len(old), len(new))
    prefix = 0
    while prefix < limit and old[prefix] == new[prefix]:
        prefix += 1
    suffix = 0
    while (suffix < limit - prefix
           and old[len(old) - 1 - suffix] == new[len(new) - 1 - suffix]):
        suffix += 1
    return prefix, suffix


def _map_span(start: int, length: int, old_len: int, new_len: int,
              prefix: int, suffix: int) -> tuple[int, int]:
    """Best-effort re-anchoring of a character span across a text edit."""
    end = start + length
    old_mid_end = old_len - suffix
    delta = new_len - old_len
    if end <= prefix:
        return start, length
    if start >= old_mid_end:
        return start + delta, length
    # The span overlaps the edited region: clamp it inside the new text.
    new_start = start if start <= prefix else prefix
    if end >= old_mid_end:
        new_end = end + delta
    else:
        new_end = new_len - suffix
    new_start = max(0, min(new_len, new_start))
    new_end = max(new_start, min(new_len, new_end))
    return new_start, new_end - new_start


def _reanchor_for_edit(project: Project, item_id: str, old: str, new: str,
                       now: str) -> None:
    prefix, suffix = _common_affixes(old, new)
    for row in project.query(
        "SELECT id, start_x, length_x FROM coding_references "
        "WHERE source_id = ? AND region_id IS NULL", (item_id,)
    ):
        ns, nl = _map_span(int(row["start_x"]), int(row["length_x"]),
                           len(old), len(new), prefix, suffix)
        old_quote = old[int(row["start_x"]):int(row["start_x"]) + int(row["length_x"])]
        new_quote = new[ns:ns + nl]
        if ns != row["start_x"] or nl != row["length_x"] \
                or old_quote != new_quote:
            project.execute(
                "UPDATE coding_references SET start_x = ?, length_x = ?, "
                "anchor_state = 'review', "
                "anchor_note = 'source text edited; span re-anchored', "
                "modified_at = ? WHERE id = ?", (ns, nl, now, row["id"]),
            )
    for row in project.query(
        "SELECT id, start_x, length_x FROM case_source_links "
        "WHERE source_id = ? AND link_kind = 'span'", (item_id,)
    ):
        ns, nl = _map_span(int(row["start_x"] or 0), int(row["length_x"] or 0),
                           len(old), len(new), prefix, suffix)
        if ns != row["start_x"] or nl != row["length_x"]:
            project.execute(
                "UPDATE case_source_links SET start_x = ?, length_x = ?, "
                "modified_at = ? WHERE id = ?", (ns, nl, now, row["id"]))
    for row in project.query(
        "SELECT id, start_x, length_x FROM annotations "
        "WHERE item_id = ? AND region_id IS NULL", (item_id,)
    ):
        ns, nl = _map_span(int(row["start_x"] or 0), int(row["length_x"] or 0),
                           len(old), len(new), prefix, suffix)
        if ns != row["start_x"] or nl != row["length_x"]:
            project.execute(
                "UPDATE annotations SET start_x = ?, length_x = ?, modified_at = ? "
                "WHERE id = ?", (ns, nl, now, row["id"]),
            )
    for row in project.query(
        "SELECT id, start_x, length_x FROM regions WHERE source_id = ?", (item_id,)
    ):
        ns, nl = _map_span(int(row["start_x"] or 0), int(row["length_x"] or 0),
                           len(old), len(new), prefix, suffix)
        if ns != row["start_x"] or nl != row["length_x"]:
            project.execute(
                "UPDATE regions SET start_x = ?, length_x = ?, modified_at = ? "
                "WHERE id = ?", (ns, nl, now, row["id"]),
            )
    for side, item_col, region_col, start_col, len_col in (
        ("from", "from_item_id", "from_region_id", "from_start_x", "from_length_x"),
        ("to", "to_item_id", "to_region_id", "to_start_x", "to_length_x"),
    ):
        for row in project.query(
            f"SELECT id, {start_col} AS start_x, {len_col} AS length_x FROM links "
            f"WHERE {item_col} = ? AND {region_col} IS NULL AND {len_col} > 0",
            (item_id,),
        ):
            ns, nl = _map_span(int(row["start_x"] or 0), int(row["length_x"] or 0),
                               len(old), len(new), prefix, suffix)
            if ns != row["start_x"] or nl != row["length_x"]:
                project.execute(
                    f"UPDATE links SET {start_col} = ?, {len_col} = ?, modified_at = ? "
                    "WHERE id = ?", (ns, nl, now, row["id"]),
                )


def update_text(project: Project, item_id: str, text: str,
                *, metadata: dict[str, Any] | None = None,
                force: bool = False) -> dict[str, Any]:
    """Replace a source's plain text.

    If the source already has coding references, annotations or regions, a
    plain edit would silently shift every stored offset.  We therefore refuse
    with :class:`ConflictError` unless the caller passes ``force=True``, in
    which case offsets are re-anchored where the edit is local (common
    prefix/suffix) and clamped where it overlaps a span.
    """
    src = get(project, item_id)
    if src is None:
        raise KeyError(f"source not found: {item_id}")
    if items_svc.require(project, item_id)["readonly"]:
        raise PermissionError("source is read-only")
    text = unicodedata.normalize("NFC", text or "")
    old_text = get_text(project, item_id)
    now = utcnow()
    meta = dict(src["metadata"])
    if metadata:
        meta.update(metadata)
    with project.transaction():
        if text != old_text:
            ref_count = int(project.scalar(
                "SELECT COUNT(*) FROM coding_references WHERE source_id = ?", (item_id,)) or 0)
            ann_count = int(project.scalar(
                "SELECT COUNT(*) FROM annotations WHERE item_id = ?", (item_id,)) or 0)
            reg_count = int(project.scalar(
                "SELECT COUNT(*) FROM regions WHERE source_id = ?", (item_id,)) or 0)
            link_count = int(project.scalar(
                "SELECT COUNT(*) FROM links WHERE "
                "(from_item_id = ? AND from_region_id IS NULL AND from_length_x > 0) OR "
                "(to_item_id = ? AND to_region_id IS NULL AND to_length_x > 0)",
                (item_id, item_id)) or 0)
            case_link_count = int(project.scalar(
                "SELECT COUNT(*) FROM case_source_links WHERE source_id = ? "
                "AND link_kind = 'span'", (item_id,)) or 0)
            if ref_count or ann_count or reg_count or link_count or case_link_count:
                if not force:
                    raise ConflictError(
                        f"source has {ref_count} coding reference(s), {ann_count} "
                        f"annotation(s), {reg_count} region(s), {link_count} linked "
                        f"span(s) and {case_link_count} case span link(s); editing "
                        "the text would shift their offsets. "
                        "Pass force=true to re-anchor offsets.")
        # Snapshot rows touched by this edit (for undo/redo).  The original
        # file bytes are never changed by update_text, so exclude the BLOB to
        # avoid duplicating large media in every journal entry.
        before_source = [dict(project.query_one(
            "SELECT * FROM sources WHERE item_id = ?", (item_id,)))]
        before_source[0].pop("content", None)
        before_item = [dict(project.query_one(
            "SELECT * FROM items WHERE id = ?", (item_id,)))]
        before_refs = [dict(r) for r in project.query(
            "SELECT * FROM coding_references WHERE source_id = ?", (item_id,))]
        before_anns = [dict(r) for r in project.query(
            "SELECT * FROM annotations WHERE item_id = ?", (item_id,))]
        before_regions = [dict(r) for r in project.query(
            "SELECT * FROM regions WHERE source_id = ?", (item_id,))]
        before_links = [dict(r) for r in project.query(
            "SELECT * FROM links WHERE from_item_id = ? OR to_item_id = ?",
            (item_id, item_id))]
        before_ai = [dict(r) for r in project.query(
            "SELECT * FROM ai_suggestions WHERE source_id = ?", (item_id,))]
        before_case_links = [dict(r) for r in project.query(
            "SELECT * FROM case_source_links WHERE source_id = ?", (item_id,))]
        if text != old_text and (before_refs or before_anns or before_regions
                                 or before_links or before_case_links):
            _reanchor_for_edit(project, item_id, old_text, text, now)
        new_sha = None
        if text != old_text and not before_source[0].get("blob_sha256") \
                and src.get("format") != SourceFormat.EXTERNAL:
            new_sha = compute_text_sha256(text)
            meta["sha256"] = new_sha
        if new_sha is not None:
            project.execute(
                """UPDATE sources SET plain_text = ?, metadata = ?,
                          word_count = ?, char_count = ?, modified_at = ?,
                          sha256 = ? WHERE item_id = ?""",
                (text, json.dumps(meta, ensure_ascii=False), word_count(text),
                 len(text), now, new_sha, item_id),
            )
        else:
            project.execute(
                """UPDATE sources SET plain_text = ?, metadata = ?,
                          word_count = ?, char_count = ?, modified_at = ?
                   WHERE item_id = ?""",
                (text, json.dumps(meta, ensure_ascii=False), word_count(text),
                 len(text), now, item_id),
            )
        project.execute(
            "UPDATE items SET modified_at = ? WHERE id = ?", (now, item_id)
        )
        _fts_replace(project, item_id, text)
        project.touch()
        if text != old_text:
            from . import ai as ai_svc
            ai_svc.reconcile_after_text_edit(project, item_id)
        after_source = [dict(project.query_one(
            "SELECT * FROM sources WHERE item_id = ?", (item_id,)))]
        after_source[0].pop("content", None)
        after_item = [dict(project.query_one(
            "SELECT * FROM items WHERE id = ?", (item_id,)))]
        after_refs = [dict(r) for r in project.query(
            "SELECT * FROM coding_references WHERE source_id = ?", (item_id,))]
        after_anns = [dict(r) for r in project.query(
            "SELECT * FROM annotations WHERE item_id = ?", (item_id,))]
        after_regions = [dict(r) for r in project.query(
            "SELECT * FROM regions WHERE source_id = ?", (item_id,))]
        after_links = [dict(r) for r in project.query(
            "SELECT * FROM links WHERE from_item_id = ? OR to_item_id = ?",
            (item_id, item_id))]
        after_ai = [dict(r) for r in project.query(
            "SELECT * FROM ai_suggestions WHERE source_id = ?", (item_id,))]
        after_case_links = [dict(r) for r in project.query(
            "SELECT * FROM case_source_links WHERE source_id = ?", (item_id,))]

        def ops(source_rows, item_rows, refs, anns, regions, links, ai_rows,
                fts_text, case_links=()):
            spec: list[dict[str, Any]] = [
                {"op": "restore_rows", "table": "sources", "key": "item_id",
                 "rows": source_rows},
                {"op": "restore_rows", "table": "items", "key": "id",
                 "rows": item_rows},
                {"op": "replace_rows", "table": "source_fts",
                 "where": {"item_id": item_id},
                 "rows": [{"item_id": item_id, "text": fts_text}]},
                # replace_rows also removes AI references retracted by the edit
                # (and re-inserts them on undo/redo).
                {"op": "replace_rows", "table": "coding_references",
                 "where": {"source_id": item_id}, "rows": refs},
            ]
            for table, rows in (
                ("annotations", anns),
                ("regions", regions),
                ("links", links),
            ):
                if rows:
                    spec.append({"op": "restore_rows", "table": table,
                                 "key": "id", "rows": rows})
            if ai_rows:
                spec.append({"op": "restore_rows", "table": "ai_suggestions",
                             "key": "id", "rows": ai_rows})
            if case_links:
                spec.append({"op": "restore_rows", "table": "case_source_links",
                             "key": "id", "rows": list(case_links)})
            return {"ops": spec}

        audit_svc.record_command(
            project, "source.update", event_type="source.updated",
            item_id=item_id,
            detail={"chars_before": len(old_text), "chars_after": len(text),
                    "text_changed": text != old_text, "force": bool(force)},
            forward=ops(after_source, after_item, after_refs, after_anns,
                        after_regions, after_links, after_ai, text,
                        after_case_links),
            inverse=ops(before_source, before_item, before_refs, before_anns,
                        before_regions, before_links, before_ai, old_text,
                        before_case_links),
        )
    return get(project, item_id)  # type: ignore[return-value]


# -- import ---------------------------------------------------------------

FORMAT_BY_SUFFIX = {
    ".txt": SourceFormat.TEXT,
    ".text": SourceFormat.TEXT,
    ".log": SourceFormat.TEXT,
    ".md": SourceFormat.MARKDOWN,
    ".markdown": SourceFormat.MARKDOWN,
    ".docx": SourceFormat.DOCX,
    ".pdf": SourceFormat.PDF,
    ".html": SourceFormat.HTML,
    ".htm": SourceFormat.HTML,
    ".csv": SourceFormat.DATASET,
    ".tsv": SourceFormat.DATASET,
    ".xlsx": SourceFormat.DATASET,
    ".rtf": SourceFormat.TEXT,
    ".odt": SourceFormat.TEXT,
    ".mp3": SourceFormat.AUDIO,
    ".wav": SourceFormat.AUDIO,
    ".m4a": SourceFormat.AUDIO,
    ".mp4": SourceFormat.VIDEO,
    ".mov": SourceFormat.VIDEO,
    ".png": SourceFormat.PICTURE,
    ".jpg": SourceFormat.PICTURE,
    ".jpeg": SourceFormat.PICTURE,
    ".gif": SourceFormat.PICTURE,
}

_MEDIA_FORMATS = {SourceFormat.AUDIO, SourceFormat.VIDEO, SourceFormat.PICTURE}
_LEGACY_OFFICE_SUFFIXES = {".doc", ".xls", ".ppt"}
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_SUPPORTED_HINT = (
    ".txt, .md, .docx, .pdf, .html, .csv, .tsv, .xlsx, .rtf, .odt "
    "or media files (.mp3, .wav, .m4a, .mp4, .mov, .png, .jpg, .jpeg, .gif)"
)


def _looks_like_rtf(data: bytes) -> bool:
    probe = data.lstrip()
    for bom in (b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff"):
        if probe.startswith(bom):
            probe = probe[len(bom):].lstrip()
            break
    return probe[:5].lower() == b"{\\rtf"


def _looks_like_pdf(data: bytes) -> bool:
    return data.lstrip()[:5] == b"%PDF-"


def _has_unicode_bom(data: bytes) -> bool:
    return data[:4] in (b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00") or \
        data[:2] in (b"\xff\xfe", b"\xfe\xff") or data[:3] == b"\xef\xbb\xbf"


_ZIP_MAX_ENTRIES = 5000
_ZIP_MAX_ENTRY_BYTES = 256 * 1024 * 1024
_ZIP_MAX_TOTAL_BYTES = 512 * 1024 * 1024
_ZIP_MAX_RATIO = 100


def _safe_zip(data: bytes) -> zipfile.ZipFile:
    """Open a document archive while enforcing basic zip-bomb limits."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise ValueError("not a valid document archive (corrupt or not a zip)") from e
    try:
        infos = zf.infolist()
        if len(infos) > _ZIP_MAX_ENTRIES:
            raise ValueError(
                "document archive exceeds safety limits (too many entries)")
        total_size = 0
        total_compressed = 0
        for info in infos:
            size = int(info.file_size or 0)
            if size > _ZIP_MAX_ENTRY_BYTES:
                raise ValueError(
                    "document archive exceeds safety limits (entry too large)")
            total_size += size
            total_compressed += int(info.compress_size or 0)
        if total_size > _ZIP_MAX_TOTAL_BYTES:
            raise ValueError(
                "document archive exceeds safety limits (uncompressed size)")
        # Reject extreme compression ratios once the payload is non-trivial.
        if total_size > 32 * 1024 * 1024 and total_compressed > 0:
            if total_size / total_compressed > _ZIP_MAX_RATIO:
                raise ValueError(
                    "document archive exceeds safety limits (compression ratio)")
    except Exception:
        zf.close()
        raise
    return zf


def _detect_zip_kind(data: bytes) -> str:
    """Classify a ZIP-based Office/ODT container from its member names."""
    with _safe_zip(data) as zf:
        names = set(zf.namelist())
    if "word/document.xml" in names:
        return "docx"
    if "xl/workbook.xml" in names or any(
            re.match(r"xl/worksheets/sheet\d+\.xml$", n) for n in names):
        return "xlsx"
    if "content.xml" in names and (
            "mimetype" in names or any("opendocument" in n for n in names)):
        return "odt"
    raise ValueError(
        "unsupported zip-based document (not .docx, .xlsx or .odt)")


DUPLICATE_POLICIES = ("rename", "skip", "replace", "fail")


def _unique_source_name(project: Project, parent_id: str | None,
                        display_name: str) -> str:
    existing = {r["name"] for r in project.query(
        "SELECT name FROM items WHERE type = 'source' AND parent_id IS ?",
        (parent_id,))}
    name = unicodedata.normalize("NFC", display_name)
    if name not in existing:
        return name
    path = Path(name)
    stem = path.stem if path.suffix else name
    suffix = path.suffix if path.suffix else ""
    if stem in ("", "."):
        stem, suffix = name, ""
    counter = 2
    while True:
        candidate = f"{stem} ({counter}){suffix}"
        if candidate not in existing:
            return unicodedata.normalize("NFC", candidate)
        counter += 1


def rewrite_dataset_anchor_content(project: Project, source_id: str, *,
                                   plain_text: str,
                                   content_bytes: bytes | None) -> None:
    """Rewrite a surviving dataset anchor after some survey rows are purged.

    Bypasses dependency-based replace blockers because this is an internal
    privacy-purge update that intentionally keeps the dataset mapping.
    """
    row = project.query_one(
        "SELECT s.metadata, s.blob_sha256, s.content FROM sources s "
        "WHERE s.item_id = ?", (source_id,))
    if row is None:
        return
    now = utcnow()
    try:
        meta = json.loads(row["metadata"] or "{}")
    except (TypeError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    blob_sha = row["blob_sha256"]
    digest = None
    if content_bytes is not None:
        digest = hashlib.sha256(content_bytes).hexdigest()
        meta["sha256"] = digest
        blob_sha = _store_blob(project, content_bytes)
    project.execute(
        """UPDATE sources SET plain_text = ?, content = NULL, metadata = ?,
                  word_count = ?, char_count = ?, modified_at = ?,
                  sha256 = COALESCE(?, sha256), blob_sha256 = ?
           WHERE item_id = ?""",
        (plain_text, json.dumps(meta, ensure_ascii=False),
         word_count(plain_text), len(plain_text), now, digest,
         blob_sha if content_bytes is not None else None, source_id))
    _fts_replace(project, source_id, plain_text)
    project.touch()


def _replace_imported_source(project: Project, item_id: str, name: str,
                             text: str, metadata: dict[str, Any], data: bytes,
                             *, source_format: str,
                             created_by: str | None = None,
                             consent_id: str | None = None) -> dict[str, Any]:
    item = items_svc.require(project, item_id)
    if item["readonly"]:
        raise PermissionError("source is read-only")
    checks = {
        "coding_references": "SELECT COUNT(*) FROM coding_references WHERE source_id = ?",
        "annotations": "SELECT COUNT(*) FROM annotations WHERE item_id = ?",
        "regions": "SELECT COUNT(*) FROM regions WHERE source_id = ?",
        "source_links": ("SELECT COUNT(*) FROM links WHERE "
                         "(from_item_id = ? AND from_length_x > 0) OR "
                         "(to_item_id = ? AND to_length_x > 0)"),
        "case_links": ("SELECT COUNT(*) FROM case_source_links WHERE "
                       "source_id = ? AND link_kind IN ('span','row')"),
        "consents": "SELECT COUNT(*) FROM source_consents WHERE source_id = ?",
        "summary_links": "SELECT COUNT(*) FROM framework_summary_links WHERE source_id = ?",
    }
    blocked: dict[str, int] = {}
    for key, sql in checks.items():
        args = (item_id, item_id) if key == "source_links" else (item_id,)
        count = int(project.scalar(sql, args) or 0)
        if count:
            blocked[key] = count
    dataset_refs = int(project.scalar(
        "SELECT (SELECT COUNT(*) FROM datasets WHERE source_id = ?) + "
        "(SELECT COUNT(*) FROM dataset_columns WHERE source_id = ?) + "
        "(SELECT COUNT(*) FROM dataset_rows WHERE source_id = ?)",
        (item_id, item_id, item_id)) or 0)
    if dataset_refs:
        blocked["dataset_mapping"] = dataset_refs
    if blocked:
        raise ConflictError(
            "REPLACE_BLOCKED_REFERENCES: source has dependent data ("
            + ", ".join(f"{k}={v}" for k, v in blocked.items())
            + "); keep both or remove dependencies first")
    meta = dict(metadata or {})
    blob = bytes(data)
    digest = hashlib.sha256(blob).hexdigest()
    meta["sha256"] = digest
    now = utcnow()
    consent_row = _validate_link_consent(project, consent_id)
    with project.transaction():
        before_row = dict(project.query_one(
            "SELECT * FROM sources WHERE item_id = ?", (item_id,)))
        old_text = before_row.get("plain_text") or ""
        old_item = dict(project.query_one(
            "SELECT * FROM items WHERE id = ?", (item_id,)))
        blob_sha = _store_blob(project, blob)
        project.execute(
            """UPDATE sources SET format = ?, plain_text = ?, content = NULL,
                      metadata = ?, word_count = ?, char_count = ?,
                      modified_at = ?, sha256 = ?, origin = 'local',
                      blob_sha256 = ? WHERE item_id = ?""",
            (source_format, text, json.dumps(meta, ensure_ascii=False),
             word_count(text), len(text), now, digest, blob_sha, item_id))
        project.execute(
            "UPDATE items SET name = ?, subtype = ?, modified_at = ? WHERE id = ?",
            (unicodedata.normalize("NFC", name), source_format, now, item_id))
        _fts_replace(project, item_id, text)
        consent_link_new = False
        sc_link_row = None
        hist_link_row = None
        if consent_row is not None:
            existing_link = project.query_one(
                "SELECT 1 FROM source_consents WHERE consent_id = ? "
                "AND source_id = ?", (consent_row["id"], item_id))
            if existing_link is None:
                project.execute(
                    "INSERT OR IGNORE INTO consent_source_history"
                    "(consent_id, source_id, created_at) VALUES (?,?,?)",
                    (consent_row["id"], item_id, now))
                project.execute(
                    "INSERT OR IGNORE INTO source_consents"
                    "(consent_id, source_id, created_at) VALUES (?,?,?)",
                    (consent_row["id"], item_id, now))
                sc_link_row = dict(project.query_one(
                    "SELECT * FROM source_consents WHERE consent_id = ? "
                    "AND source_id = ?", (consent_row["id"], item_id)))
                hist_link_row = dict(project.query_one(
                    "SELECT * FROM consent_source_history WHERE consent_id = ? "
                    "AND source_id = ?", (consent_row["id"], item_id)))
                consent_link_new = True
                audit_svc.record_event(
                    project, "privacy.consent_sources_linked",
                    detail={"consent_id": consent_row["id"], "added": 1,
                            "source_ids": [item_id]}, user_id=created_by)
        project.touch()
        before_row.pop("content", None)
        after_row = dict(project.query_one(
            "SELECT * FROM sources WHERE item_id = ?", (item_id,)))
        after_row.pop("content", None)
        after_item = dict(project.query_one(
            "SELECT * FROM items WHERE id = ?", (item_id,)))
        def ops(srow, irow, fts_text, forward: bool = True):
            if consent_link_new and sc_link_row is not None:
                fwd = [
                    {"op": "restore_rows", "table": "sources",
                     "key": "item_id", "rows": [srow]},
                    {"op": "restore_rows", "table": "items", "key": "id",
                     "rows": [irow]},
                    {"op": "replace_rows", "table": "source_fts",
                     "where": {"item_id": item_id},
                     "rows": [{"item_id": item_id, "text": fts_text}]},
                    {"op": "insert_rows", "table": "source_consents",
                     "rows": [sc_link_row]},
                ]
                inv = [
                    {"op": "restore_rows", "table": "sources",
                     "key": "item_id", "rows": [srow]},
                    {"op": "restore_rows", "table": "items", "key": "id",
                     "rows": [irow]},
                    {"op": "replace_rows", "table": "source_fts",
                     "where": {"item_id": item_id},
                     "rows": [{"item_id": item_id, "text": fts_text}]},
                    {"op": "delete_rows", "table": "source_consents",
                     "where": {"consent_id": consent_row["id"],
                               "source_id": item_id}},
                ]
                return {"ops": fwd if forward else inv}
            return {"ops": [
                {"op": "restore_rows", "table": "sources", "key": "item_id",
                 "rows": [srow]},
                {"op": "restore_rows", "table": "items", "key": "id",
                 "rows": [irow]},
                {"op": "replace_rows", "table": "source_fts",
                 "where": {"item_id": item_id},
                 "rows": [{"item_id": item_id, "text": fts_text}]},
            ]}
        audit_svc.record_command(
            project, "source.replace", event_type="source.replaced",
            item_id=item_id, user_id=created_by,
            detail={"name": name, "format": source_format, "chars": len(text),
                    "sha256": digest},
            forward=ops(after_row, after_item, text, True),
            inverse=ops(before_row, old_item, old_text, False))
    return get(project, item_id)  # type: ignore[return-value]


def import_file(
    project: Project,
    path: str | Path,
    *,
    name: str | None = None,
    parent_id: str | None = None,
    created_by: str | None = None,
    duplicate_policy: str = "rename",
    consent_id: str | None = None,
    expected_privacy_revision: int | None = None,
    source_filename: str | None = None,
) -> dict[str, Any]:
    """Import a file on disk into the project as a source.

    Format detection is deliberately defensive: signatures (PDF, RTF, ZIP,
    OLE) are checked before trusting the suffix, unknown binary formats are
    refused with an actionable message, and empty/scanned documents fail
    instead of silently creating an unusable source.
    """
    if duplicate_policy not in DUPLICATE_POLICIES:
        raise ValueError(
            "duplicate_policy must be one of: "
            + ", ".join(DUPLICATE_POLICIES))
    from . import privacy_guard as privacy_guard_svc
    if expected_privacy_revision is not None or project._tx_depth <= 1:
        privacy_guard_svc.check_privacy(
            project, expected_privacy_revision, None, subject="import")
    validated_consent = _validate_link_consent(project, consent_id)
    if validated_consent is not None:
        consent_id = validated_consent["id"]
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"file not found: {p}")
    source_filename = source_filename or p.name
    suffix = Path(source_filename).suffix.lower()
    data = p.read_bytes()
    if not data:
        raise ValueError(f"file is empty; nothing to import: {p.name}")
    display_name = name or p.name

    metadata: dict[str, Any] = {"source_file": source_filename,
                                 "size_bytes": len(data)}
    original_name = display_name
    display_name = display_name.replace("/", "_").replace("\\", "_").strip() \
        or "Source"
    if len(display_name) > 500:
        display_name = display_name[:500]
    if display_name != original_name:
        metadata["original_name"] = original_name
    original_format: str | None = None
    zip_kind: str | None = None

    # Signature-first dispatch.  A mislabeled file (e.g. .doc that is really
    # RTF, or .txt that is really PDF) is handled by what it actually is.
    if _looks_like_pdf(data):
        fmt = SourceFormat.PDF
    elif _looks_like_rtf(data):
        fmt = SourceFormat.TEXT
        original_format = "rtf"
    elif data[:8] == _OLE_MAGIC:
        encrypted = (
            b"EncryptedPackage" in data
            or "EncryptedPackage".encode("utf-16le") in data
            or b"EncryptionInfo" in data
            or "EncryptionInfo".encode("utf-16le") in data)
        if encrypted:
            raise ValueError(
                f"Office file is password-protected and cannot be imported: {p.name}. "
                f"Remove the password in its original app, then import again.")
        raise ValueError(
            f"legacy binary Office format is not supported ({p.suffix or 'no extension'}): "
            f"{p.name}. Save it as .docx/.xlsx or plain text, then import again.")
    elif data[:4] == b"PK\x03\x04":
        zip_kind = _detect_zip_kind(data)
        if zip_kind == "docx":
            fmt = SourceFormat.DOCX
        elif zip_kind == "xlsx":
            fmt = SourceFormat.DATASET
        else:
            fmt = SourceFormat.TEXT
            original_format = "odt"
    elif suffix in _LEGACY_OFFICE_SUFFIXES:
        raise ValueError(
            f"legacy binary Office format is not supported ({suffix}): {p.name}. "
            f"Save it as .docx/.xlsx or plain text, then import again.")
    elif suffix == ".rtf":
        raise ValueError(
            f"not a valid .rtf (missing {{\\rtf header): {p.name}")
    elif suffix == ".odt":
        raise ValueError(
            f"not a valid .odt (corrupt or not a zip archive): {p.name}")
    elif suffix in FORMAT_BY_SUFFIX:
        fmt = FORMAT_BY_SUFFIX[suffix]
    elif not suffix:
        _reject_binary(data, p)
        fmt = SourceFormat.TEXT
    else:
        # Unknown suffix: accept only if it clearly decodes as text, otherwise
        # refuse rather than silently importing binary garbage as a source.
        _reject_binary(data, p)
        decoded = decode_text_bytes(data)
        if not decoded.strip():
            raise ValueError(f"file contains no text: {p.name}")
        metadata["import_warning"] = (
            f"unknown extension {suffix!r}; imported as plain text")
        fmt = SourceFormat.TEXT

    try:
        if fmt in _MEDIA_FORMATS:
            text = ""
        elif fmt == SourceFormat.DOCX:
            text = extract_docx(data)
        elif fmt == SourceFormat.PDF:
            text = extract_pdf(data)
        elif fmt == SourceFormat.HTML:
            _reject_binary(data, p)
            text, html_title = extract_html_document(data)
            if html_title:
                metadata["html_title"] = html_title
        elif fmt == SourceFormat.DATASET:
            if zip_kind == "xlsx" or (zip_kind is None and suffix == ".xlsx"):
                text, ds_meta = extract_xlsx(data)
            else:
                _reject_binary(data, p)
                text, ds_meta = extract_dataset(data, suffix)
            metadata.update(ds_meta)
        elif original_format == "rtf":
            text = extract_rtf(data)
        elif original_format == "odt":
            text = extract_odt(data)
        else:
            _reject_binary(data, p)
            text = decode_text_bytes(data)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(
            f"could not import {p.name}: {type(exc).__name__}: {exc}") from exc

    if original_format:
        metadata["original_format"] = original_format
    if fmt in _MEDIA_FORMATS:
        if not data:
            raise ValueError(f"file is empty; nothing to import: {p.name}")
    elif not (text or "").strip():
        hint = " (scanned PDFs need OCR, which is not supported)" \
            if fmt == SourceFormat.PDF else ""
        raise ValueError(
            f"no extractable text found in {p.name}{hint}")

    digest = hashlib.sha256(data).hexdigest()
    metadata["sha256"] = digest
    duplicates = find_duplicates(project, parent_id, display_name, digest)
    exact = [d for d in duplicates if d["kind"] == "exact"]
    content_dup = [d for d in duplicates if d["kind"] == "same_content"]
    same_name = [d for d in duplicates
                 if d["kind"] == "same_name"
                 and (d.get("parent_id") or None) == (parent_id or None)]
    if duplicate_policy == "fail" and (exact or content_dup):
        target = (exact or content_dup)[0]
        raise ConflictError(
            f"IMPORT_DUPLICATE: {target['kind']} duplicate of source "
            f"{target['item_id']} ({target['name']})")
    if duplicate_policy == "skip":
        target = (exact or content_dup or [None])[0]
        if target is not None:
            existing = get(project, target["item_id"])
            if existing is not None:
                existing = dict(existing)
                existing["status"] = "skipped_duplicate"
                existing["duplicate_of"] = target["item_id"]
                existing["duplicate_kind"] = target["kind"]
                return existing
    if duplicate_policy == "replace":
        candidates = {d["item_id"]: d for d in (exact + same_name)}
        if len(candidates) > 1:
            raise ConflictError(
                "ambiguous replacement: multiple sources share the name "
                f"{display_name!r}; rename or remove them first")
        target = next(iter(candidates.values()), None)
        if target is not None:
            return _replace_imported_source(
                project, target["item_id"], display_name, text, metadata, data,
                source_format=fmt, created_by=created_by,
                consent_id=consent_id)
    if duplicate_policy == "rename" and (exact or same_name):
        display_name = _unique_source_name(project, parent_id, display_name)
    return add_text(
        project, display_name, text,
        parent_id=parent_id, subtype=fmt, metadata=metadata,
        content=data, created_by=created_by, origin="local",
        sha256=digest, consent_id=consent_id,
        expected_privacy_revision=expected_privacy_revision,
    )


def import_bytes(project: Project, data: bytes, filename: str, *,
                 name: str | None = None,
                 parent_id: str | None = None,
                 created_by: str | None = None,
                 duplicate_policy: str = "rename",
                 consent_id: str | None = None,
                 expected_privacy_revision: int | None = None) -> dict[str, Any]:
    """Import uploaded bytes through the same parser/validation as files."""
    import tempfile
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError("data must be bytes")
    safe_name = (name or filename or "upload.txt").replace("\\", "_").replace("/", "_")
    suffix = Path(filename or safe_name).suffix or ".txt"
    fd, tmp_name = tempfile.mkstemp(prefix=".qualix-upload.", suffix=suffix)
    try:
        with __import__("os").fdopen(fd, "wb") as fh:
            fh.write(bytes(data))
        return import_file(
            project, tmp_name, name=safe_name, parent_id=parent_id,
            created_by=created_by, duplicate_policy=duplicate_policy,
            consent_id=consent_id,
            expected_privacy_revision=expected_privacy_revision,
            source_filename=filename or safe_name)
    finally:
        try:
            Path(tmp_name).unlink(missing_ok=True)
        except OSError:
            pass


def _reject_binary(data: bytes, path: Path) -> None:
    """Refuse to decode binary payloads as plain text with a clear error."""
    # UTF-16/UTF-32 text legitimately contains NUL bytes; BOM identifies it.
    if _has_unicode_bom(data):
        return
    if b"\x00" in data[:8192]:
        raise ValueError(
            f"unsupported binary file for text import: {path.name} "
            f"({path.suffix or 'no extension'})")


def decode_text_bytes(data: bytes) -> str:
    """Decode text bytes (UTF-8 / BOM UTF-16 / GB18030 / Western).

    UTF-16 is only attempted when a BOM is present (otherwise arbitrary byte
    pairs decode to garbage).  GB18030 is preferred over cp1252/latin-1 when
    the result actually contains CJK ideographs, so Chinese exports work
    without corrupting ordinary Western text.
    """
    if data[:4] in (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff"):
        try:
            return data.decode("utf-32")
        except (UnicodeDecodeError, UnicodeError):
            pass
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            return data.decode("utf-16")
        except (UnicodeDecodeError, UnicodeError):
            pass
    for enc in ("utf-8-sig", "utf-8"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, UnicodeError):
            continue
    gb: str | None = None
    try:
        gb = data.decode("gb18030")
    except (UnicodeDecodeError, UnicodeError):
        gb = None
    if gb is not None and any("\u4e00" <= ch <= "\u9fff" for ch in gb):
        return gb
    for enc in ("cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, UnicodeError):
            continue
    if gb is not None:
        return gb
    return data.decode("utf-8", errors="replace")


def extract_docx(data: bytes) -> str:
    """Extract paragraph text from a .docx word processing document."""
    try:
        with _safe_zip(data) as zf:
            try:
                xml = zf.read("word/document.xml")
            except KeyError as e:
                raise ValueError("not a valid .docx (no word/document.xml)") from e
        root = ET.fromstring(xml)
    except ValueError as e:
        if "safety limits" in str(e):
            raise
        raise ValueError("not a valid .docx (corrupt or not a zip archive)") from e
    except ET.ParseError as e:
        raise ValueError("not a valid .docx (document.xml is malformed)") from e
    body = root.find(f"{{{_W_NS}}}body")
    if body is None:
        return ""
    lines: list[str] = []

    def para_text(p: ET.Element) -> str:
        parts: list[str] = []
        for node in p.iter():
            tag = node.tag.rsplit("}", 1)[-1]
            if tag == "t" and node.text:
                parts.append(node.text)
            elif tag == "tab":
                parts.append("\t")
            elif tag in ("br", "cr"):
                parts.append("\n")
        return "".join(parts)

    for child in body:
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            lines.append(para_text(child))
        elif tag == "tbl":
            for row in child.findall(f"{{{_W_NS}}}tr"):
                cells = []
                for cell in row.findall(f"{{{_W_NS}}}tc"):
                    cell_paras = [para_text(p) for p in cell.findall(f"{{{_W_NS}}}p")]
                    cells.append(" ".join(x for x in cell_paras if x))
                lines.append("\t".join(cells))
    return "\n".join(lines).replace("\r\n", "\n")


def extract_pdf(data: bytes) -> str:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        if getattr(reader, "is_encrypted", False):
            # Empty user password is common for "protected" PDFs; try it, but
            # give an actionable error when a real password is required.
            try:
                reader.decrypt("")
            except Exception as e:
                raise ValueError(
                    "PDF is password-protected and cannot be imported") from e
        pages = [(page.extract_text() or "") for page in reader.pages]
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(
            f"could not read PDF (corrupt, encrypted or unsupported): {e}") from e
    return "\n\f\n".join(pages)


_RTF_SKIP_DESTINATIONS = {
    "fonttbl", "colortbl", "stylesheet", "info", "pict", "object",
    "objdata", "header", "headerl", "headerr", "headerf", "footer",
    "footerl", "footerr", "footerf", "listtable", "listoverridetable",
    "listtext", "generator", "xmlnstbl", "themedata", "colorschememapping",
    "datastore", "latentstyles", "rsidtbl", "mmathPr", "filetbl", "revtbl",
    "fldinst", "datafield", "bkmkstart", "bkmkend", "pntext", "pn", "pntxta",
    "pntxtb", "shptxt", "nonshppict", "ftnsep", "ftnsepc", "ftncn",
}
_RTF_SYMBOLS = {
    "par": "\n", "line": "\n", "sect": "\n", "page": "\n", "row": "\n",
    "tab": "\t", "emdash": "\u2014", "endash": "\u2013",
    "lquote": "\u2018", "rquote": "\u2019",
    "ldblquote": "\u201c", "rdblquote": "\u201d",
    "bullet": "\u2022", "emspace": " ", "enspace": " ", "qmspace": " ",
    "cell": "\t",
}


def extract_rtf(data: bytes) -> str:
    """Convert common rich-text (.rtf) documents to plain text.

    This is a focused parser for prose documents exported by word processors:
    it handles groups, escaped characters, hex escapes, Unicode ``\\uN``
    escapes and paragraph/tab controls, and skips non-text destinations such
    as font tables, stylesheets, images and field instructions.  Complex RTF
    features (embedded objects, tables beyond cell separators) are flattened.
    """
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    raw = data.decode("latin-1", errors="replace")
    out: list[str] = []
    # Stack of [skipping, group_uc_skip, uc_skip_default].
    stack: list[list[int]] = []
    skipping = 0
    uc_skip = 1
    hex_pending = ""
    i = 0
    n = len(raw)

    def emit(text: str) -> None:
        if not skipping and text:
            out.append(text)

    def flush_hex() -> None:
        nonlocal hex_pending
        if hex_pending and not skipping:
            try:
                out.append(bytes.fromhex(hex_pending).decode("cp1252", errors="replace"))
            except ValueError:
                out.append("?")
        hex_pending = ""

    while i < n:
        ch = raw[i]
        if ch == "{":
            flush_hex()
            stack.append([skipping, uc_skip])
            i += 1
            continue
        if ch == "}":
            flush_hex()
            if stack:
                skipping, uc_skip = stack.pop()
            i += 1
            continue
        if ch == "\\":
            flush_hex()
            if i + 1 >= n:
                break
            nxt = raw[i + 1]
            if nxt in "\\{}":
                if not skipping:
                    out.append(nxt)
                i += 2
                continue
            if nxt == "'":
                hx = raw[i + 2:i + 4]
                if len(hx) == 2 and all(c in "0123456789abcdefABCDEF" for c in hx):
                    hex_pending += hx
                    i += 4
                    continue
                i += 2
                continue
            if nxt == "*":
                # Ignorable destination: skip the rest of this group.
                skipping += 1
                i += 2
                continue
            if nxt in "\r\n":
                emit("\n")
                i += 2
                continue
            # Control word: letters (optional hyphen/minus) + optional number
            # + optional single space delimiter.
            j = i + 1
            while j < n and raw[j].isalpha():
                j += 1
            word = raw[i + 1:j]
            k = j
            if k < n and raw[k] in "-+":
                k += 1
            while k < n and raw[k].isdigit():
                k += 1
            arg = raw[j:k]
            if k < n and raw[k] == " ":
                k += 1
            i = k
            if word == "uc":
                try:
                    uc_skip = max(0, int(arg or "1"))
                except ValueError:
                    uc_skip = 1
            elif word == "ansicpg":
                continue
            elif word in _RTF_SKIP_DESTINATIONS:
                skipping += 1
            elif word == "u":
                try:
                    code = int(arg)
                except ValueError:
                    code = 0
                if code < 0:
                    code += 65536
                if not skipping and 0 < code <= 0x10FFFF:
                    if 0xD800 <= code <= 0xDFFF:
                        out.append("\ufffd")
                    else:
                        out.append(chr(code))
                # Skip the fallback character(s) following \uN.
                skipped = 0
                while skipped < uc_skip and i < n:
                    if raw[i] == "\\":
                        # A control sequence counts as one fallback token.
                        m = re.match(r"\\(?:'[0-9a-fA-F]{2}|[a-zA-Z]+-?\d* ?|.)", raw[i:])
                        i += len(m.group(0)) if m else 1
                        skipped += 1
                        continue
                    if raw[i] == "{":
                        break
                    i += 1
                    skipped += 1
            elif word in _RTF_SYMBOLS:
                emit(_RTF_SYMBOLS[word])
            elif word and not skipping:
                # Unknown control words are formatting switches (bold, size…).
                pass
            continue
        if ch in "\r\n":
            i += 1
            continue
        if ch == "\t":
            flush_hex()
            emit("\t")
            i += 1
            continue
        flush_hex()
        if not skipping:
            out.append(ch)
        i += 1
    flush_hex()
    text = "".join(out)
    # Normalize line endings and collapse excessive blank lines left by RTF
    # paragraph groups, but keep intentional paragraph spacing.
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


_ODT_NS = {
    "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0",
}


def extract_odt(data: bytes) -> str:
    """Extract paragraph text from an OpenDocument Text (.odt) file."""
    try:
        with _safe_zip(data) as zf:
            try:
                xml = zf.read("content.xml")
            except KeyError as e:
                raise ValueError("not a valid .odt (no content.xml)") from e
        root = ET.fromstring(xml)
    except ValueError as e:
        if "safety limits" in str(e):
            raise
        raise ValueError("not a valid .odt (corrupt or not a zip archive)") from e
    except ET.ParseError as e:
        raise ValueError("not a valid .odt (content.xml is malformed)") from e

    def element_text(el: ET.Element) -> str:
        parts: list[str] = []

        def walk(node: ET.Element) -> None:
            if node.text:
                parts.append(node.text)
            tag = node.tag.rsplit("}", 1)[-1]
            if tag == "s":
                try:
                    parts.append(" " * int(node.get(
                        "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}c", "1")))
                except ValueError:
                    parts.append(" ")
            elif tag == "tab":
                parts.append("\t")
            elif tag == "line-break":
                parts.append("\n")
            for child in node:
                walk(child)
            if node.tail:
                parts.append(node.tail)

        walk(el)
        return "".join(parts)

    lines: list[str] = []
    for el in root.iter():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag in ("p", "h") and el.tag.startswith(
                "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"):
            lines.append(element_text(el))
        elif tag == "table-cell" and el.text:
            pass
    return "\n".join(lines)


def extract_html_document(data: bytes) -> tuple[str, str]:
    """Return ``(body_text, document_title)`` for an HTML file.

    ``<head>``/``<title>`` content is removed from the codable text so the
    page title does not glue onto the first heading, while the title is
    exposed separately in source metadata.
    """
    from lxml import html as lxml_html

    raw = decode_text_bytes(data)
    doc = lxml_html.fromstring(raw)
    title = ""
    title_nodes = doc.xpath("//title")
    if title_nodes:
        title = (title_nodes[0].text_content() or "").strip()
    for bad in doc.xpath("//head|//script|//style|//noscript"):
        bad.drop_tree()
    for br in doc.xpath("//br"):
        br.tail = "\n" + (br.tail or "")
    for block in doc.xpath("//p|//div|//li|//h1|//h2|//h3|//h4|//h5|//h6|//tr"):
        block.tail = "\n" + (block.tail or "")
    text = doc.text_content()
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip(), title


def extract_html(data: bytes) -> str:
    return extract_html_document(data)[0]


def extract_dataset(data: bytes, suffix: str) -> tuple[str, dict[str, Any]]:
    """Turn a CSV/TSV file into plain text plus metadata used by datasets."""
    raw = decode_text_bytes(data)
    delimiter = "\t" if suffix == ".tsv" else ","
    try:
        dialect = csv.Sniffer().sniff(raw[:4096], delimiters=",;\t")
        delimiter = dialect.delimiter if suffix != ".csv" else delimiter
    except csv.Error:
        pass
    try:
        # Allow large free-text cells (default is only 128 KiB).
        csv.field_size_limit(max(csv.field_size_limit(), 10 * 1024 * 1024))
    except OverflowError:
        pass
    reader = csv.reader(io.StringIO(raw), delimiter=delimiter)
    try:
        rows = [r for r in reader]
    except csv.Error as e:
        raise ValueError(f"could not parse tabular file: {e}") from e
    plain, meta = _dataset_from_rows(rows, delimiter=delimiter, fallback=raw)
    meta["delimiter"] = delimiter
    return plain, meta


def _dataset_from_rows(rows: list[list[str]], *, delimiter: str = ",",
                       fallback: str = "") -> tuple[str, dict[str, Any]]:
    raw_headers = rows[0] if rows else []
    headers: list[str] = []
    seen: dict[str, int] = {}
    for j, raw_name in enumerate(raw_headers):
        name = (raw_name or "").strip() or f"Col{j + 1}"
        key = name.casefold()
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1:
            name = f"{name} ({seen[key]})"
        headers.append(name)
    body = rows[1:] if len(rows) > 1 else []
    # Plain text: each row becomes "Header: value" lines so it can be coded/read.
    chunks: list[str] = []
    for i, row in enumerate(body, 1):
        pairs = [f"{headers[j] if j < len(headers) else f'Col{j}'}: {val}"
                 for j, val in enumerate(row)]
        chunks.append(f"[Row {i}] " + "; ".join(pairs))
    plain = "\n".join(chunks) if chunks else fallback
    meta = {
        "delimiter": delimiter,
        "headers": headers,
        "row_count": len(body),
        "dataset": True,
    }
    return plain, meta


def _xlsx_col_index(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - ord("A") + 1)
    return n - 1


def extract_xlsx(data: bytes) -> tuple[str, dict[str, Any]]:
    """Read the first worksheet of an .xlsx workbook into dataset text/metadata."""
    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1]

    try:
        zf = _safe_zip(data)
    except ValueError as e:
        raise ValueError(f"not a valid .xlsx ({e})") from e
    with zf:
        names = zf.namelist()
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root:
                if local(si.tag) != "si":
                    continue
                shared.append("".join(
                    t.text or "" for t in si.iter() if local(t.tag) == "t"))
        sheets = sorted(
            n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
        if not sheets:
            raise ValueError("not a valid .xlsx (no worksheets)")
        sheet_entries: list[tuple[str, str]] = []
        raw_sheet_names: list[str] = []
        rels_present = "xl/_rels/workbook.xml.rels" in names
        if "xl/workbook.xml" in names:
            try:
                wb = ET.fromstring(zf.read("xl/workbook.xml"))
                rels: dict[str, str] = {}
                if "xl/_rels/workbook.xml.rels" in names:
                    rel_root = ET.fromstring(
                        zf.read("xl/_rels/workbook.xml.rels"))
                    for rel in rel_root.iter():
                        if local(rel.tag) != "Relationship":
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
                    if local(el.tag) != "sheet":
                        continue
                    sname = str(el.get("name") or "")
                    raw_sheet_names.append(sname)
                    rid = ""
                    for key, val in el.attrib.items():
                        if key.rsplit("}", 1)[-1] == "id":
                            rid = val
                            break
                    path = rels.get(rid)
                    if path:
                        sheet_entries.append((sname, path))
            except ET.ParseError:
                sheet_entries = []
                raw_sheet_names = []
        if (rels_present and raw_sheet_names
                and (not sheet_entries
                     or sheet_entries[0][0] != raw_sheet_names[0])):
            raise ValueError(
                "not a valid .xlsx (missing first worksheet relationship)")
        if not sheet_entries and raw_sheet_names and not rels_present:
            # Synthetic/minimal workbooks without relationship metadata: pair
            # workbook sheet names with worksheet files in sorted order.  A
            # lone sheet2.xml means the first worksheet was removed/lost and
            # must not be mislabelled as the first declared sheet.
            if sheets and Path(sheets[0]).name != "sheet1.xml":
                raise ValueError(
                    "not a valid .xlsx (missing first worksheet)")
            sheet_entries = list(zip(raw_sheet_names, sheets))
        # Fall back to sorted filenames only for sheets not described by the
        # workbook.
        mapped_paths = {path for _name, path in sheet_entries}
        for path in sheets:
            if path not in mapped_paths:
                sheet_entries.append((Path(path).stem, path))
        if raw_sheet_names:
            sheet_names = list(raw_sheet_names)
            for name, _path in sheet_entries:
                if name not in sheet_names:
                    sheet_names.append(name)
        else:
            sheet_names = [name for name, _path in sheet_entries]
        root = ET.fromstring(zf.read(sheet_entries[0][1]))
    rows: list[list[str]] = []
    for row_el in root.iter():
        if local(row_el.tag) != "row":
            continue
        cells: dict[int, str] = {}
        next_col = 0
        for c in row_el:
            if local(c.tag) != "c":
                continue
            ref = c.get("r") or ""
            m = re.match(r"([A-Z]+)", ref)
            col = _xlsx_col_index(m.group(1)) if m else next_col
            next_col = col + 1
            ctype = c.get("t")
            val = ""
            if ctype == "inlineStr":
                val = "".join(
                    t.text or "" for t in c.iter() if local(t.tag) == "t")
            else:
                v = next((x for x in c if local(x.tag) == "v"), None)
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
    plain, meta = _dataset_from_rows(rows, delimiter="\t")
    sheet_count = max(len(sheets), len(sheet_names))
    meta["sheet_count"] = sheet_count
    if sheet_names:
        meta["sheet_name"] = sheet_names[0]
        meta["ignored_sheets"] = sheet_names[1:]
    elif sheet_count > 1:
        meta["ignored_sheets"] = [f"Sheet {i}" for i in range(2, sheet_count + 1)]
    if sheet_count > 1:
        meta["dataset_warning"] = (
            f"{sheet_count} worksheets found; only the first worksheet was imported")
    return plain, meta


# -- regions ---------------------------------------------------------------

def add_region(
    project: Project,
    source_id: str,
    text: str,
    *,
    kind: str = "transcript",
    start_x: int = 0,
    length_x: int | None = None,
    start_y: int | None = None,
    length_y: int | None = None,
    start_z: int | None = None,
    properties: dict[str, Any] | None = None,
    ordinal: int | None = None,
    created_by: str | None = None,
) -> dict[str, Any]:
    items_svc.require(project, source_id)
    if ordinal is None:
        row = project.query_one(
            "SELECT COALESCE(MAX(ordinal), -1) + 1 AS n FROM regions WHERE source_id = ?",
            (source_id,),
        )
        ordinal = int(row["n"])
    if length_x is None:
        length_x = len(text)
    rid = new_id()
    now = utcnow()
    project.execute(
        """INSERT INTO regions
           (id, source_id, ordinal, kind, start_x, length_x, start_y, length_y,
            start_z, text, properties, entire, created_at, modified_at,
            created_by, modified_by)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            rid, source_id, ordinal, kind, start_x, length_x, start_y, length_y,
            start_z, text, json.dumps(properties or {}, ensure_ascii=False),
            1 if kind == "embedded" else 0, now, now, created_by, created_by,
        ),
    )
    project.touch()
    region_row = dict(project.query_one("SELECT * FROM regions WHERE id = ?", (rid,)))
    audit_svc.record_command(
        project, "region.create", event_type="region.created",
        item_id=source_id,
        detail={"region_id": rid, "kind": kind, "start_x": start_x,
                "length_x": length_x},
        forward={"op": "insert_rows", "table": "regions", "rows": [region_row]},
        inverse={"op": "delete_rows", "table": "regions", "where": {"id": rid}},
    )
    project.commit()
    return get_region(project, rid)  # type: ignore[return-value]


def get_region(project: Project, region_id: str) -> dict[str, Any] | None:
    row = project.query_one("SELECT * FROM regions WHERE id = ?", (region_id,))
    if row is None:
        return None
    d = dict(row)
    try:
        d["properties"] = json.loads(d.get("properties") or "{}")
    except json.JSONDecodeError:
        d["properties"] = {}
    return d


def list_regions(project: Project, source_id: str) -> list[dict[str, Any]]:
    rows = project.query(
        "SELECT * FROM regions WHERE source_id = ? ORDER BY ordinal", (source_id,)
    )
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["properties"] = json.loads(d.get("properties") or "{}")
        except json.JSONDecodeError:
            d["properties"] = {}
        out.append(d)
    return out


# -- full-text index ------------------------------------------------------

def _fts_replace(project: Project, item_id: str, text: str) -> None:
    project.execute("DELETE FROM source_fts WHERE item_id = ?", (item_id,))
    project.execute(
        "INSERT INTO source_fts(item_id, text) VALUES (?, ?)", (item_id, text or "")
    )


def reindex_fts(project: Project) -> int:
    project.execute("DELETE FROM source_fts")
    rows = project.query("SELECT item_id, plain_text FROM sources")
    for r in rows:
        project.execute(
            "INSERT INTO source_fts(item_id, text) VALUES (?, ?)",
            (r["item_id"], r["plain_text"] or ""),
        )
    project.commit()
    return len(rows)

def attach_original_path(project: Project, item_id: str, path: str | Path, *,
                         filename: str | None = None,
                         expected_privacy_revision: int | None = None) -> dict[str, Any]:
    """Attach an explicitly chosen local original to an existing media source.

    The selected path is never persisted; only validated bytes, container,
    length and digest are stored.  The operation is journaled and undone by
    restoring the prior ``sources`` row metadata and blob reference.
    """
    if project.readonly:
        raise PermissionError("project is opened read-only")
    file_path = Path(path)
    if not file_path.is_file():
        raise ValueError("selected original file does not exist")
    src = get(project, item_id)
    if src is None:
        raise KeyError(f"source not found: {item_id}")
    fmt = str(src.get("format") or "")
    if fmt not in ORIGINAL_MEDIA_FORMATS:
        raise ValueError(
            "original attachment is supported only for pdf, picture, audio "
            "and video sources")
    limit = original_byte_limit()
    size = file_path.stat().st_size
    if size < 1:
        raise ValueError("selected original file is empty")
    if size > limit:
        raise ValueError(
            f"selected original exceeds the {limit} byte limit")
    try:
        with file_path.open("rb") as handle:
            head = handle.read(32)
            digest_hash = hashlib.sha256(head)
            read_total = len(head)
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                digest_hash.update(chunk)
                read_total += len(chunk)
    except OSError as exc:
        raise ValueError(f"cannot read selected original file: {exc}") from exc
    if read_total != size:
        raise ValueError("selected original file changed while reading")
    detected = sniff_media_container(fmt, head)
    if detected is None:
        raise ValueError(
            f"selected file content does not match source format '{fmt}'")
    container, mime_type = detected
    digest = digest_hash.hexdigest()
    from . import privacy_guard as privacy_guard_svc
    with project.transaction():
        privacy_guard_svc.check_privacy(
            project, expected_privacy_revision, None,
            subject="source original")
        before_source = dict(project.query_one(
            "SELECT * FROM sources WHERE item_id = ?", (item_id,)))
        try:
            stored = store_blob_path(
                project, file_path, sha256=digest, byte_length=size)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        meta = src.get("metadata") if isinstance(src.get("metadata"), dict) else {}
        meta = dict(meta)
        meta["media"] = {
            "extracted": True,
            "subtype": fmt,
            "container": container,
            "mime_type": mime_type,
            "byte_length": size,
            "sha256": stored,
            "origin": "relinked",
        }
        now = utcnow()
        project.execute(
            "UPDATE sources SET blob_sha256 = ?, metadata = ?, modified_at = ? "
            "WHERE item_id = ?",
            (stored, json.dumps(meta, ensure_ascii=False), now, item_id))
        after_source = dict(project.query_one(
            "SELECT * FROM sources WHERE item_id = ?", (item_id,)))
        audit_svc.record_command(
            project, "source.original.attach",
            event_type="source.original_attached", item_id=item_id,
            detail={"format": fmt, "container": container,
                    "byte_length": size, "sha256": stored},
            forward={"op": "restore_rows", "table": "sources",
                     "key": "item_id", "rows": [after_source]},
            inverse={"op": "restore_rows", "table": "sources",
                     "key": "item_id", "rows": [before_source]})
        project.touch()
    return get(project, item_id)  # type: ignore[return-value]

