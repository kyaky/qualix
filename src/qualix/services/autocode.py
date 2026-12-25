"""Simple local auto-coding helpers.

Implemented locally (no external NLP/cloud):
* :func:`autocode_paragraphs` — code every paragraph under numbered codes
  ("Paragraph 1", "Paragraph 2", ...).
* :func:`autocode_speakers` — detect ``Speaker: text`` transcript lines and
  code each utterance under a code named after the speaker.
* :func:`autocode_headings` — code the body of Markdown headings under codes
  named by the heading text (a lightweight analogue of Paragraph Style
  auto-coding for imported Markdown).
"""

from __future__ import annotations

import re
from typing import Any

from ..constants import ItemType
from ..db import Project
from ..text import paragraph_spans
from . import coding as coding_svc
from . import items as items_svc
from . import sources as sources_svc

_SPEAKER_RE = re.compile(r"(?m)^[ \t]*([A-Z][A-Za-z0-9.'\- ]{1,39}?):[ \t]*")
_HEADING_RE = re.compile(r"(?m)^(#{1,6})[ \t]+(.+?)[ \t]*$")


def _ensure_code(project: Project, name: str, parent_id: str | None,
                 creation: dict[str, str], created_by: str | None) -> str:
    if name in creation:
        return creation[name]
    existing = project.query_one(
        "SELECT id FROM items WHERE type = 'code' AND parent_id IS ? AND name = ?",
        (parent_id, name))
    if existing is not None:
        creation[name] = existing["id"]
        return existing["id"]
    code = coding_svc.create_code(project, name, parent_id=parent_id,
                                  created_by=created_by)
    creation[name] = code["id"]
    return code["id"]


def autocode_paragraphs(
    project: Project,
    source_ids: list[str],
    *,
    parent_id: str | None = None,
    code_prefix: str = "Paragraph",
    created_by: str | None = None,
) -> dict[str, Any]:
    """Code each paragraph of the selected sources as ``<prefix> <n>``."""
    created: dict[str, str] = {}
    refs = 0
    for sid in source_ids:
        text = sources_svc.get_text(project, sid)
        for idx, span in enumerate(paragraph_spans(text), start=1):
            name = f"{code_prefix} {idx}"
            code_id = _ensure_code(project, name, parent_id, created, created_by)
            coding_svc.code_span(project, code_id, sid, span.start, span.length,
                                 created_by=created_by)
            refs += 1
    return {"codes_created": len(created), "references": refs}


def autocode_speakers(
    project: Project,
    source_ids: list[str],
    *,
    parent_id: str | None = None,
    created_by: str | None = None,
) -> dict[str, Any]:
    """Detect ``Speaker: ...`` turns and code each turn under the speaker code."""
    created: dict[str, str] = {}
    refs = 0
    for sid in source_ids:
        text = sources_svc.get_text(project, sid)
        markers = list(_SPEAKER_RE.finditer(text))
        for i, m in enumerate(markers):
            speaker = m.group(1).strip()
            start = m.end()
            end = markers[i + 1].start() if i + 1 < len(markers) else len(text)
            while start < end and text[start].isspace():
                start += 1
            while end > start and text[end - 1].isspace():
                end -= 1
            if end <= start:
                continue
            code_id = _ensure_code(project, speaker, parent_id, created, created_by)
            coding_svc.code_span(project, code_id, sid, start, end - start,
                                 created_by=created_by)
            refs += 1
    return {"speakers": len(created), "references": refs}


def autocode_headings(
    project: Project,
    source_ids: list[str],
    *,
    parent_id: str | None = None,
    created_by: str | None = None,
) -> dict[str, Any]:
    """Code the content beneath each Markdown heading under a code named after
    the heading (nested headings are included in the parent heading's range)."""
    created: dict[str, str] = {}
    refs = 0
    for sid in source_ids:
        text = sources_svc.get_text(project, sid)
        heads = list(_HEADING_RE.finditer(text))
        if not heads:
            continue
        for i, m in enumerate(heads):
            level = len(m.group(1))
            end = len(text)
            for nxt in heads[i + 1:]:
                if len(nxt.group(1)) <= level:
                    end = nxt.start()
                    break
            start = m.end()
            while start < end and text[start] == "\n":
                start += 1
            while end > start and text[end - 1].isspace():
                end -= 1
            if end <= start:
                continue
            name = m.group(2).strip()[:256] or f"Heading {i + 1}"
            code_id = _ensure_code(project, name, parent_id, created, created_by)
            coding_svc.code_span(project, code_id, sid, start, end - start,
                                 created_by=created_by)
            refs += 1
    return {"codes_created": len(created), "references": refs}
