"""Shared optimistic privacy-generation and draft-cutoff checks.

A withdrawal bumps ``privacy_revision`` and marks a pending cutoff that is
finalized after commit.  Editable drafts capture ``draft_started_at`` so a
draft written before the withdrawal cannot be submitted later merely because
the client refreshed its privacy generation.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from ..db import ConflictError, Project, utcnow

_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$")


def privacy_revision(project: Project) -> int:
    value = project.settings().get("privacy_revision")
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def privacy_changed_at(project: Project) -> str | None:
    value = project.settings().get("privacy_changed_at")
    return value if isinstance(value, str) and value else None


def parse_utc(value: Any, *, name: str) -> datetime:
    if not isinstance(value, str) or not _TS_RE.fullmatch(value):
        raise ValueError(f"{name} must be a UTC timestamp ending in Z")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{name} must be a valid UTC timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise ValueError(f"{name} must be a UTC timestamp")
    return parsed


def finalize_privacy_cutoff(project: Project) -> None:
    """Finalize a committed withdrawal cutoff before validating drafts."""
    if getattr(project, "_tx_depth", 0) > 0 or project.conn.in_transaction:
        return
    if not project.settings().get("privacy_cutoff_pending"):
        return
    with project.transaction():
        settings = project.settings()
        if not settings.get("privacy_cutoff_pending"):
            return
        settings["privacy_changed_at"] = datetime.now(
            timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        settings["privacy_cutoff_pending"] = False
        project.execute(
            "UPDATE project SET settings = ?, modified_at = ?",
            (json.dumps(settings), utcnow()))
        project.touch()


def check_privacy(project: Project, expected_privacy_revision: Any,
                  draft_started_at: Any, *, subject: str = "draft") -> None:
    """Reject writes whose pending draft predates the latest withdrawal."""
    if project.settings().get("privacy_cutoff_pending"):
        raise ConflictError(
            "privacy withdrawal cutoff is finalizing; retry the write")
    current = privacy_revision(project)
    # An explicitly supplied revision is always authoritative: a fresh
    # draft_started_at must not bypass a stale expected_privacy_revision.
    if expected_privacy_revision is not None:
        if (isinstance(expected_privacy_revision, bool)
                or not isinstance(expected_privacy_revision, int)
                or expected_privacy_revision != current):
            raise ConflictError("privacy revision changed; reload and retry")
    if draft_started_at is not None:
        started = parse_utc(draft_started_at, name="draft_started_at")
        changed_raw = privacy_changed_at(project)
        if changed_raw is not None:
            changed = parse_utc(changed_raw, name="privacy_changed_at")
            if started <= changed:
                raise ConflictError(
                    f"{subject} started before the latest privacy withdrawal; "
                    "reload and retry")
            return
        if current == 0:
            return
    if current > 0 and expected_privacy_revision is None:
        raise ConflictError(
            "privacy revision changed; reload and provide "
            "expected_privacy_revision")
