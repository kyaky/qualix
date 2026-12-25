"""AI-06: AI coder identity, coder filtering, and editable AI-use statement.

The AI coder is a virtual coder projected from AI-linked coding references
(``ai_suggestion_id IS NOT NULL``).  Human confirmation/autonomy provenance
stays on the suggestion/decision log, so existing references and exports keep
their human confirmer while AI-originated spans can be badged, hidden,
filtered, and compared side by side with human coding.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from ..constants import AICoder
from ..db import ConflictError, Project, utcnow
from . import audit as audit_svc

AI_CODER_ID = AICoder.ID
_AI_CODER_KEY = "ai_coder"
_STATEMENT_KEY = "ai_use_statement"
STATEMENT_MAX_CHARS = 20_000
STATEMENT_EXPORT_FORMATS = ("md", "html", "docx", "xlsx", "json", "pdf")


def _ai_coder_settings(project: Project) -> dict[str, Any]:
    settings = project.settings()
    raw = settings.get(_AI_CODER_KEY) if isinstance(settings, dict) else None
    out = {"visible": True, "updated_at": None, "updated_by": None}
    if isinstance(raw, dict):
        if isinstance(raw.get("visible"), bool):
            out["visible"] = raw["visible"]
        if isinstance(raw.get("updated_at"), str):
            out["updated_at"] = raw["updated_at"]
        if isinstance(raw.get("updated_by"), str):
            out["updated_by"] = raw["updated_by"]
    return out


def ai_coder_profile(project: Project) -> dict[str, Any]:
    """Public metadata for the virtual AI coder (badge/colour/visibility)."""
    cfg = _ai_coder_settings(project)
    reference_count = int(project.scalar(
        "SELECT COUNT(*) FROM coding_references "
        "WHERE ai_suggestion_id IS NOT NULL") or 0)
    return {
        "id": AI_CODER_ID,
        "name": AICoder.NAME,
        "initials": AICoder.INITIALS,
        "color_argb": AICoder.COLOR_ARGB,
        "color_hex": f"#{AICoder.COLOR_ARGB & 0xFFFFFF:06X}",
        "badge": AICoder.BADGE,
        "is_ai": True,
        "visible": cfg["visible"],
        "updated_at": cfg["updated_at"],
        "updated_by": cfg["updated_by"],
        "reference_count": reference_count,
    }


def _validate_user(project: Project, user_id: str | None) -> str | None:
    if user_id is None:
        return None
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("user_id must be a non-empty string")
    if project.query_one(
            "SELECT 1 FROM users WHERE id = ?", (user_id,)) is None:
        raise ValueError(f"user_id not found: {user_id}")
    return user_id


def set_ai_coder_visibility(project: Project, visible: bool, *,
                            user_id: str | None = None) -> dict[str, Any]:
    """Show or hide AI-originated coding in default reference listings."""
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if not isinstance(visible, bool):
        raise ValueError("visible must be a boolean")
    actor = _validate_user(project, user_id)
    with project.transaction():
        now = utcnow()
        cfg = {"visible": visible, "updated_at": now, "updated_by": actor}
        project.update_settings(**{_AI_CODER_KEY: cfg})
        audit_svc.record_event(
            project, "ai.coder.updated", user_id=actor,
            detail={"visible": visible, "actor": actor or "system"})
    return ai_coder_profile(project)


def list_coders(project: Project) -> list[dict[str, Any]]:
    """Human coders plus the virtual AI coder with reference counts.

    v5 profiles: merged aliases collapse into their canonical target and
    disabled profiles are hidden from default selectors.
    """
    from . import users as users_svc

    ai_profile = ai_coder_profile(project)
    alias = users_svc.effective_alias_map(project)
    human_counts: dict[str, int] = {}
    for row in project.query(
            "SELECT created_by, COUNT(*) AS n FROM coding_references "
            "WHERE ai_suggestion_id IS NULL AND created_by IS NOT NULL "
            "GROUP BY created_by"):
        target = alias.get(row["created_by"], row["created_by"])
        human_counts[target] = human_counts.get(target, 0) + int(row["n"])
    merged_from: dict[str, list[str]] = {}
    for src, target in alias.items():
        merged_from.setdefault(target, []).append(src)
    out: list[dict[str, Any]] = []
    for row in project.query(
            "SELECT id, name, initials, color_argb, disabled, merged_into_id "
            "FROM users ORDER BY created_at, id"):
        if row["id"] == AI_CODER_ID:
            # Never list a legacy imported user under the reserved AI id.
            continue
        if row["merged_into_id"] is not None or row["id"] in alias:
            continue
        if int(row["disabled"] or 0):
            continue
        out.append({
            "id": row["id"],
            "name": row["name"],
            "initials": row["initials"] or "",
            "color_argb": row["color_argb"],
            "color_hex": (f"#{(int(row['color_argb']) & 0xFFFFFF):06X}"
                          if row["color_argb"] is not None else None),
            "badge": None,
            "is_ai": False,
            "visible": True,
            "reference_count": human_counts.get(row["id"], 0),
            "merged_from": sorted(merged_from.get(row["id"], [])),
        })
    out.append(ai_profile)
    return out


def confirmation_provenance(
        project: Project, suggestion_ids: set[str] | list[str],
        users: dict[str, dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Original confirmation source/actor per AI suggestion.

    Reads append-only confirmation events first (later dispute/reject actions
    mutate ``ai_suggestions.decided_by``), then the ordered decision logs.
    """
    wanted = set(suggestion_ids)
    out: dict[str, dict[str, Any]] = {}
    if not wanted:
        return out
    if users is None:
        users = {r["id"]: dict(r) for r in project.query(
            "SELECT id, name, initials, color_argb FROM users")}
    for row in project.query(
            "SELECT detail FROM event_log "
            "WHERE event_type = 'ai.suggestion_confirmed' ORDER BY seq ASC"):
        try:
            detail = json.loads(row["detail"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(detail, dict):
            continue
        sid = detail.get("suggestion_id")
        if sid not in wanted:
            continue
        source = detail.get("decision_source")
        source = source if source in ("human", "autonomy") else "human"
        actor = detail.get("decided_by")
        actor = actor if isinstance(actor, str) and actor and (
            source == "human") else None
        out[sid] = {
            "source": source,
            "confirmed_by": actor,
            "confirmed_by_name": (users[actor]["name"]
                                  if actor in users else ""),
        }
    missing = wanted - set(out)
    if missing:
        settings = project.settings()
        top_log = (settings.get("ai_decisions")
                   if isinstance(settings, dict) else None)
        ai_cfg = (settings.get("ai") if isinstance(settings, dict) else None)
        auto_cfg = (ai_cfg.get("autonomy")
                    if isinstance(ai_cfg, dict) else None)
        legacy_log = (auto_cfg.get("decisions")
                      if isinstance(auto_cfg, dict) else None)
        for log in (legacy_log, top_log):
            for entry in (log if isinstance(log, list) else []):
                if not isinstance(entry, dict):
                    continue
                sid = entry.get("suggestion_id")
                if sid not in missing or entry.get("decision") != "confirmed":
                    continue
                source = entry.get("decision_source")
                source = source if source in ("human", "autonomy") else "human"
                actor = entry.get("decided_by") or entry.get("user_id")
                actor = actor if isinstance(actor, str) and actor and (
                    source == "human") else None
                if source == "human" and actor is None:
                    continue
                out[sid] = {
                    "source": source,
                    "confirmed_by": actor,
                    "confirmed_by_name": (users[actor]["name"]
                                          if actor in users else ""),
                }
    return out


def annotate_references(project: Project, refs: list[dict[str, Any]]
                        ) -> list[dict[str, Any]]:
    """Attach projected coder identity fields to reference dictionaries."""
    users = {
        r["id"]: dict(r) for r in project.query(
            "SELECT id, name, initials, color_argb FROM users")}
    ai_ids = sorted({
        r.get("ai_suggestion_id") for r in refs
        if r.get("ai_suggestion_id")})
    ai_confirmer = confirmation_provenance(project, ai_ids, users)
    out: list[dict[str, Any]] = []
    for ref in refs:
        item = dict(ref)
        sid = item.get("ai_suggestion_id")
        if sid:
            prov = ai_confirmer.get(sid, {})
            confirmer_id = prov.get("confirmed_by")
            confirmer_name = prov.get("confirmed_by_name") or ""
            confirmation_source = prov.get("source") or "unknown"
            item.update({
                "is_ai": True,
                "coder_id": AI_CODER_ID,
                "coder_name": AICoder.NAME,
                "coder_initials": AICoder.INITIALS,
                "coder_color_argb": AICoder.COLOR_ARGB,
                "coder_color_hex": f"#{AICoder.COLOR_ARGB & 0xFFFFFF:06X}",
                "coder_kind": "ai",
                "coder_badge": AICoder.BADGE,
                "ai_confirmation_source": confirmation_source,
                "ai_confirmed_by": confirmer_id,
                "ai_confirmed_by_name": confirmer_name,
            })
        else:
            cid = item.get("created_by")
            user = users.get(cid) if cid else None
            item.update({
                "is_ai": False,
                "coder_id": cid,
                "coder_name": user["name"] if user else "",
                "coder_initials": user["initials"] if user else "",
                "coder_color_argb": user["color_argb"] if user else None,
                "coder_color_hex": (
                    f"#{(int(user['color_argb']) & 0xFFFFFF):06X}"
                    if user and user.get("color_argb") is not None else None),
                "coder_kind": "human" if cid else "unknown",
                "coder_badge": None,
                "ai_confirmation_source": None,
                "ai_confirmed_by": None,
                "ai_confirmed_by_name": "",
            })
        out.append(item)
    return out


def filter_references(project: Project, refs: list[dict[str, Any]],
                      coder: str | None = None) -> list[dict[str, Any]]:
    """Annotate and filter refs by coder selector.

    ``None``/empty applies default visibility (hidden AI coder excluded);
    ``all`` returns everything; ``ai``/AI coder id selects AI spans;
    ``human`` selects non-AI spans; any user id selects that human coder.
    """
    annotated = annotate_references(project, refs)
    profile = ai_coder_profile(project)
    if coder is None or coder == "":
        if profile["visible"]:
            return annotated
        return [r for r in annotated if not r["is_ai"]]
    if not isinstance(coder, str) or len(coder) > 200:
        raise ValueError("coder must be a coder selector string")
    selector = coder.strip()
    if selector == "all":
        return annotated
    if selector in ("ai", AI_CODER_ID):
        return [r for r in annotated if r["is_ai"]]
    if selector == "human":
        return [r for r in annotated if not r["is_ai"]]
    if selector == "unattributed":
        return [r for r in annotated
                if not r["is_ai"] and r.get("created_by") is None]
    from . import users as users_svc
    if selector.startswith("group:"):
        group_ref = selector[len("group:"):].strip()
        try:
            members = set(users_svc.resolve_group(
                project, group_ref, require_members=True))
        except users_svc.UserNotFoundError:
            raise ValueError(f"unknown coder selector: {selector}") from None
        except ValueError as exc:
            if "no active members" in str(exc):
                raise ValueError(
                    f"group has no active members: {group_ref}") from None
            raise
        return [r for r in annotated if not r["is_ai"]
                and users_svc.canonical_user_id(
                    project, r.get("created_by")) in members]
    user = users_svc.resolve_user_ref(project, selector)
    if int(user.get("disabled") or 0):
        raise ValueError(f"user {user['name']} is disabled")
    target = user["id"]
    return [r for r in annotated
            if not r["is_ai"]
            and users_svc.canonical_user_id(project, r.get("created_by")) == target]


def _sanitize_statement(raw: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "text": "", "updated_at": None, "updated_by": None}
    if not isinstance(raw, dict):
        return out
    text = raw.get("text")
    if isinstance(text, str):
        out["text"] = text[:STATEMENT_MAX_CHARS]
    if isinstance(raw.get("updated_at"), str):
        out["updated_at"] = raw["updated_at"]
    if isinstance(raw.get("updated_by"), str):
        out["updated_by"] = raw["updated_by"]
    return out


def _privacy_generation(settings: Any) -> int:
    raw = settings.get("privacy_revision") if isinstance(settings, dict) else 0
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else 0


def _draft_revision(draft: dict[str, Any], privacy_generation: int = 0) -> str:
    payload = json.dumps(
        {"text": draft.get("text") or "",
         "updated_at": draft.get("updated_at"),
         "updated_by": draft.get("updated_by"),
         "privacy_revision": privacy_generation},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def _public_draft(project: Project, raw: Any,
                  settings: Any = None) -> dict[str, Any]:
    draft = _sanitize_statement(raw)
    if settings is None:
        settings = project.settings()
    draft["revision"] = _draft_revision(draft, _privacy_generation(settings))
    return draft


def get_statement_draft(project: Project) -> dict[str, Any]:
    settings = project.settings()
    raw = settings.get(_STATEMENT_KEY) if isinstance(settings, dict) else None
    return _public_draft(project, raw, settings)


def save_statement_draft(project: Project, text: Any, *,
                         user_id: str | None = None,
                         expected_revision: str | None = None
                         ) -> dict[str, Any]:
    """Persist the editable methodological appendix narrative.

    ``expected_revision`` is mandatory optimistic-concurrency protection: a
    stale editor open across a withdrawal scrub cannot restore old personal
    text because the server-side draft revision has changed.
    """
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    if len(text) > STATEMENT_MAX_CHARS:
        raise ValueError(
            f"text exceeds {STATEMENT_MAX_CHARS} characters")
    if (not isinstance(expected_revision, str)
            or not expected_revision.strip()):
        raise ValueError("expected_revision is required")
    actor = _validate_user(project, user_id)
    with project.transaction():
        settings = project.settings()
        current = _public_draft(
            project, settings.get(_STATEMENT_KEY)
            if isinstance(settings, dict) else None, settings)
        if expected_revision.strip() != current["revision"]:
            raise ConflictError(
                "statement draft revision is stale; reload before saving")
        draft = {
            "text": text,
            "updated_at": utcnow(),
            "updated_by": actor,
        }
        project.update_settings(**{_STATEMENT_KEY: draft})
        audit_svc.record_event(
            project, "ai.use_statement.updated", user_id=actor,
            detail={"characters": len(text),
                    "actor": actor or "system"})
    from . import ai as ai_svc

    return ai_svc.use_statement(project)


def render_use_statement_markdown(project: Project,
                                  statement: dict[str, Any] | None = None
                                  ) -> str:
    """Deterministic Markdown rendering of the AI-use statement appendix."""
    if statement is None:
        from . import ai as ai_svc

        statement = ai_svc.use_statement(project)
    s = statement.get("suggestions") or {}
    providers = statement.get("providers") or []
    lines = [
        "# AI use statement",
        "",
        f"Generated: {statement.get('generated_at') or ''}",
        "",
        f"Total AI runs: {statement.get('runs', 0)}",
        f"Total provider chat turns: {statement.get('provider_chat_turns', 0)}",
        "",
        "## Providers",
    ]
    if providers:
        for p in providers:
            parts = [f"{p.get('runs', 0)} run(s)"]
            if p.get("chat_turns"):
                parts.append(f"{p.get('chat_turns')} chat turn(s)")
            if p.get("prompt_tokens") or p.get("completion_tokens"):
                parts.append(
                    f"{p.get('prompt_tokens', 0)} prompt / "
                    f"{p.get('completion_tokens', 0)} completion tokens")
            if p.get("cost_usd"):
                parts.append(f"cost ${float(p.get('cost_usd') or 0):.4f}")
            lines.append(
                f"- {p.get('provider', '')} / {p.get('model', '')}: "
                + ", ".join(parts))
    else:
        lines.append("- None")
    lines += [
        "", "## Suggestion outcomes", "",
        f"- Suggested (awaiting decision): {s.get('suggested', 0)}",
        "- Confirmed coding references: "
        f"{statement.get('active_confirmed_references', s.get('confirmed', 0))}",
        f"- Confirmed by human: {statement.get('confirmed_by_human', 0)}",
        "- Confirmed by autonomy policy: "
        f"{statement.get('confirmed_by_autonomy', 0)}",
        f"- Disputed: {s.get('disputed', 0)}",
        f"- Rejected: {s.get('rejected', 0)}",
        "- Stale (requires review after source edit): "
        f"{s.get('stale', 0)}",
        f"- Ungrounded suggestions: {statement.get('ungrounded', 0)}",
        "- Human-confirmed only: "
        + ("yes" if statement.get("human_confirmed_only")
           else "no (see autonomy policy confirmations)"),
        "",
        "## Draft narrative",
        "",
    ]
    draft = statement.get("draft") or {}
    text = draft.get("text") if isinstance(draft, dict) else ""
    lines.append(text.strip() if isinstance(text, str) and text.strip()
                 else "_No custom narrative supplied._")
    lines.append("")
    return "\n".join(lines)


def export_use_statement(project: Project, format: str):
    """Build a read-only AI-use statement export in md/html/docx/xlsx/json/pdf."""
    from . import exports as exports_svc

    raw = str(format or "").strip().lower()
    alias = {"markdown": "md", "htm": "html", "word": "docx",
             "excel": "xlsx"}.get(raw, raw)
    if alias not in STATEMENT_EXPORT_FORMATS:
        raise ValueError(
            "unsupported statement export format: "
            f"{format} (choose md, html, docx, xlsx, json, pdf)")
    return exports_svc.build_export(
        project, alias, config={"blocks": ["ai_statement"]})
