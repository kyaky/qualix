"""Offline chat mode with prompt selection, exact citations and save-to-memo (AI-02).

Sessions persist in project settings (no schema migration).  The deterministic
offline assistant never performs network calls; it produces prompt-versioned
responses and exact source-span citations that can be saved as memos.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import secrets
import time
from typing import Any

from ..db import ConflictError, Project, new_id, utcnow
from . import ai_prompts as prompts_svc
from . import privacy as privacy_svc
from . import privacy_guard
from . import providers as provider_svc
from . import audit as audit_svc
from . import items as items_svc
from . import memos as memos_svc
from . import relations as relations_svc
from . import sources as sources_svc

MAX_SESSIONS = 200
MAX_MESSAGES = 500
MAX_TITLE = 200
MAX_CONTENT = 20_000
MAX_SOURCE_IDS = 20
MAX_CITATIONS = 20
_SETTINGS_KEY = "ai_chat_sessions"
_PROVIDER_CONSENTS_KEY = "ai_chat_provider_consents"
_PROVIDER_CONSENT_TTL = 600
_MAX_PENDING_CONSENTS = 64


def _clean_provider_meta(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for key in ("kind", "model", "destination"):
        if isinstance(raw.get(key), str):
            out[key] = raw[key]
    if isinstance(raw.get("local"), bool):
        out["local"] = raw["local"]
    usage = raw.get("usage")
    if isinstance(usage, dict):
        clean_usage = {}
        for key in ("prompt_tokens", "completion_tokens"):
            val = usage.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                clean_usage[key] = val
        out["usage"] = clean_usage
    cost = raw.get("cost_usd")
    if (isinstance(cost, (int, float)) and not isinstance(cost, bool)
            and math.isfinite(float(cost))):
        out["cost_usd"] = float(cost)
    return out


def _check_user(project: Project, user_id: Any) -> str | None:
    if user_id is None:
        return None
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("user_id must be a non-empty string")
    uid = user_id.strip()
    if project.query_one("SELECT 1 FROM users WHERE id = ?", (uid,)) is None:
        raise ValueError(f"user_id not found: {uid}")
    return uid


def _clean_title(value: Any, *, default: str) -> str:
    from ..db import utcnow as _now

    if value is None:
        text = default.strip() or "Chat session"
    elif not isinstance(value, str) or not value.strip():
        raise ValueError("title must be a non-empty string")
    else:
        text = value.strip()
    text = text.replace("\r", " ").replace("\n", " ")
    return text[:MAX_TITLE] or "Chat session"


def _clean_content(value: Any, *, name: str = "message") -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    if len(value) > MAX_CONTENT:
        raise ValueError(f"{name} must be <= {MAX_CONTENT} characters")
    return value


def _clean_source_ids(project: Project, raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_SOURCE_IDS:
        raise ValueError(f"source_ids must be a list of up to {MAX_SOURCE_IDS} ids")
    out: list[str] = []
    for value in raw:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("source_ids must contain non-empty item ids")
        sid = value.strip()
        info = items_svc.get(project, sid)
        if info is None or info["type"] != "source":
            raise ValueError(f"source not found: {sid}")
        if sid not in out:
            out.append(sid)
    return out


def _load(project: Project) -> list[dict[str, Any]]:
    raw = project.settings().get(_SETTINGS_KEY)
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        sid = item.get("id")
        if not isinstance(sid, str) or not sid:
            continue
        messages_raw = item.get("messages")
        messages: list[dict[str, Any]] = []
        if isinstance(messages_raw, list):
            for m in messages_raw:
                if not isinstance(m, dict):
                    continue
                mid = m.get("id")
                role = m.get("role")
                content = m.get("content")
                if (not isinstance(mid, str) or role not in ("user", "assistant")
                        or not isinstance(content, str)):
                    continue
                citations_raw = m.get("citations")
                citations = []
                if isinstance(citations_raw, list):
                    for c in citations_raw[:MAX_CITATIONS]:
                        if (isinstance(c, dict)
                                and isinstance(c.get("source_id"), str)
                                and isinstance(c.get("source_name"), str)
                                and isinstance(c.get("start"), int)
                                and isinstance(c.get("length"), int)
                                and isinstance(c.get("text"), str)):
                            citations.append({
                                "source_id": c["source_id"],
                                "source_name": c["source_name"],
                                "start": c["start"], "length": c["length"],
                                "text": c["text"],
                            })
                msg_source_ids: list[str] = []
                raw_source_ids = m.get("source_ids")
                if isinstance(raw_source_ids, list):
                    msg_source_ids = [
                        x for x in raw_source_ids[:MAX_SOURCE_IDS]
                        if isinstance(x, str) and x]
                msg_hashes: dict[str, str] = {}
                raw_hashes = m.get("source_hashes")
                if isinstance(raw_hashes, dict):
                    for hsid, hval in list(raw_hashes.items())[:MAX_SOURCE_IDS]:
                        if isinstance(hsid, str) and isinstance(hval, str):
                            msg_hashes[hsid] = hval
                msg_names: dict[str, str] = {}
                raw_names = m.get("source_names")
                if isinstance(raw_names, dict):
                    for nsid, nval in list(raw_names.items())[:MAX_SOURCE_IDS]:
                        if isinstance(nsid, str) and isinstance(nval, str):
                            msg_names[nsid] = nval
                # Persisted provenance invariants: names/hashes/citations may
                # only reference sources actually attached to this message.
                source_set = set(msg_source_ids)
                msg_hashes = {k: v for k, v in msg_hashes.items()
                              if k in source_set}
                msg_names = {k: v for k, v in msg_names.items()
                             if k in source_set}
                citations = [c for c in citations
                             if c.get("source_id") in source_set]
                messages.append({
                    "id": mid, "role": role, "content": content,
                    "citations": citations, "source_ids": msg_source_ids,
                    "source_hashes": msg_hashes, "source_names": msg_names,
                    "created_at": m.get("created_at") if isinstance(
                        m.get("created_at"), str) else "",
                    "prompt_id": m.get("prompt_id") if isinstance(
                        m.get("prompt_id"), str) else None,
                    "prompt_key": m.get("prompt_key") if isinstance(
                        m.get("prompt_key"), str) else None,
                    "prompt_version": m.get("prompt_version") if isinstance(
                        m.get("prompt_version"), int)
                    and not isinstance(m.get("prompt_version"), bool) else None,
                    "mode": m.get("mode") if m.get("mode") in (
                        "offline", "provider") else "offline",
                    "provider": _clean_provider_meta(m.get("provider")),
                    "source_ids_redacted": m.get("source_ids_redacted") is True,
                })
        out.append({
            "id": sid,
            "title": item.get("title") if isinstance(
                item.get("title"), str) else "Chat session",
            "prompt_id": item.get("prompt_id") if isinstance(
                item.get("prompt_id"), str) else None,
            "user_id": item.get("user_id") if isinstance(
                item.get("user_id"), str) else None,
            "messages": messages,
            "created_at": item.get("created_at") if isinstance(
                item.get("created_at"), str) else "",
            "updated_at": item.get("updated_at") if isinstance(
                item.get("updated_at"), str) else "",
        })
    return out


def _public_session(session: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(session)
    out["message_count"] = len(out.get("messages") or [])
    return out


def _normalize_sessions_for_save(
        sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Canonicalise provenance before every settings write."""
    out: list[dict[str, Any]] = []
    for sess in sessions:
        if not isinstance(sess, dict):
            continue
        sess_copy = copy.deepcopy(sess)
        for msg in sess_copy.get("messages") or []:
            if not isinstance(msg, dict):
                continue
            ids = msg.get("source_ids")
            source_set = {x for x in ids if isinstance(x, str)} \
                if isinstance(ids, list) else set()
            for key in ("source_hashes", "source_names"):
                value = msg.get(key)
                if isinstance(value, dict):
                    msg[key] = {k: v for k, v in value.items()
                                if k in source_set}
            cites = msg.get("citations")
            if isinstance(cites, list):
                msg["citations"] = [
                    c for c in cites
                    if not isinstance(c, dict)
                    or c.get("source_id") in source_set]
        out.append(sess_copy)
    return out


def _save(project: Project, sessions: list[dict[str, Any]]) -> None:
    project.update_settings(
        **{_SETTINGS_KEY: _normalize_sessions_for_save(sessions)})


def scrub_sources(project: Project, source_ids: list[str]) -> dict[str, int]:
    """Remove deleted/withdrawn source provenance from chat sessions/memos.

    Called by normal item deletion (withdrawal has its own stronger purge).
    Does not commit; caller owns the surrounding transaction.
    """
    removed = {sid for sid in source_ids if isinstance(sid, str) and sid}
    counts = {"sessions": 0, "messages": 0, "memos": 0}
    if not removed:
        return counts
    settings = project.settings()
    sessions = settings.get(_SETTINGS_KEY)
    changed_sessions = False
    if isinstance(sessions, list):
        for sess in sessions:
            if not isinstance(sess, dict):
                continue
            sess_changed = False
            for msg in sess.get("messages") or []:
                if not isinstance(msg, dict):
                    continue
                msg_changed = False
                ids = msg.get("source_ids")
                if isinstance(ids, list):
                    kept = [sid for sid in ids if sid not in removed]
                    if len(kept) != len(ids):
                        msg["source_ids"] = kept
                        msg["source_ids_redacted"] = True
                        msg_changed = True
                        if msg.get("role") == "assistant":
                            msg["content"] = "[redacted]"
                kept_set = {
                    sid for sid in (msg.get("source_ids") or [])
                    if isinstance(sid, str)}
                for key in ("source_hashes", "source_names"):
                    value = msg.get(key)
                    if isinstance(value, dict):
                        kept_map = {k: v for k, v in value.items()
                                    if isinstance(k, str) and k in kept_set}
                        if len(kept_map) != len(value):
                            msg[key] = kept_map
                            msg_changed = True
                cites = msg.get("citations")
                if isinstance(cites, list):
                    kept_cites = [c for c in cites if isinstance(c, dict)
                                  and c.get("source_id") in kept_set]
                    if len(kept_cites) != len(cites):
                        msg["citations"] = kept_cites
                        msg_changed = True
                if msg_changed:
                    counts["messages"] += 1
                    sess_changed = True
            if sess_changed:
                counts["sessions"] += 1
                changed_sessions = True
    if changed_sessions:
        settings[_SETTINGS_KEY] = sessions
        project.execute(
            "UPDATE project SET settings = ?, modified_at = ?",
            (json.dumps(settings, ensure_ascii=False), utcnow()))
        project.touch()
    # Saved chat-memo provenance metadata referencing deleted sources.
    for row in project.query(
            "SELECT s.item_id, s.metadata FROM sources s "
            "JOIN items i ON i.id = s.item_id WHERE i.type = 'memo'"):
        try:
            meta = json.loads(row["metadata"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(meta, dict) or meta.get("origin") != "ai_chat":
            continue
        changed = False
        ids = meta.get("source_ids")
        if isinstance(ids, list):
            kept = [sid for sid in ids if sid not in removed]
            if len(kept) != len(ids):
                meta["source_ids"] = kept
                meta["source_ids_redacted"] = True
                changed = True
        kept_set = {sid for sid in (meta.get("source_ids") or [])
                    if isinstance(sid, str)}
        for key in ("source_hashes", "source_names"):
            value = meta.get(key)
            if isinstance(value, dict):
                kept_map = {k: v for k, v in value.items()
                            if isinstance(k, str) and k in kept_set}
                if len(kept_map) != len(value):
                    meta[key] = kept_map
                    changed = True
        if changed:
            project.execute(
                "UPDATE sources SET metadata = ? WHERE item_id = ?",
                (json.dumps(meta, ensure_ascii=False, sort_keys=True),
                 row["item_id"]))
            counts["memos"] += 1
    return counts


def _find(sessions: list[dict[str, Any]], session_id: str) -> dict[str, Any]:
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("session_id must be a non-empty string")
    for session in sessions:
        if session["id"] == session_id:
            return session
    raise KeyError(f"chat session not found: {session_id}")


def list_sessions(project: Project, *, user_id: str | None = None,
                  limit: int = 100) -> list[dict[str, Any]]:
    uid = _check_user(project, user_id)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise ValueError("limit must be an integer between 1 and 200")
    sessions = _load(project)
    if uid is not None:
        sessions = [s for s in sessions
                    if not s.get("user_id") or s["user_id"] == uid]
    sessions.sort(key=lambda s: (s.get("updated_at") or "",
                                 s.get("created_at") or "", s["id"]),
                  reverse=True)
    return [_public_session(s) for s in sessions[:limit]]


def get_session(project: Project, session_id: str) -> dict[str, Any]:
    return _public_session(_find(_load(project), session_id))


def create_session(project: Project, *, title: Any = None,
                   prompt_id: Any = None, user_id: Any = None,
                   expected_privacy_revision: Any = None,
                   draft_started_at: Any = None) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    actor = _check_user(project, user_id)
    clean_title = _clean_title(title, default="New chat")
    if prompt_id is not None:
        if not isinstance(prompt_id, str) or not prompt_id:
            raise ValueError("prompt_id must be a non-empty string")
        prompts_svc.get_prompt(project, prompt_id, user_id=actor)
    privacy_guard.finalize_privacy_cutoff(project)
    privacy_guard.check_privacy(
        project, expected_privacy_revision, draft_started_at,
        subject="chat draft")
    now = utcnow()
    with project.transaction():
        privacy_guard.check_privacy(
            project, expected_privacy_revision, draft_started_at,
            subject="chat draft")
        sessions = _load(project)
        if len(sessions) >= MAX_SESSIONS:
            raise ValueError(f"chat session limit reached ({MAX_SESSIONS})")
        session = {
            "id": new_id(), "title": clean_title, "prompt_id": prompt_id,
            "user_id": actor, "messages": [], "created_at": now,
            "updated_at": now,
        }
        sessions.append(session)
        _save(project, sessions)
        audit_svc.record_event(
            project, "ai_chat.session_created", item_id=session["id"],
            user_id=actor,
            detail={"session_id": session["id"],
                    "prompt_id": prompt_id})
    return _public_session(session)


def delete_session(project: Project, session_id: str) -> bool:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    with project.transaction():
        sessions = _load(project)
        _find(sessions, session_id)
        kept = [s for s in sessions if s["id"] != session_id]
        _save(project, kept)
        audit_svc.record_event(
            project, "ai_chat.session_deleted", item_id=session_id,
            detail={"session_id": session_id})
    return True


def _collect_citations(project: Project, message: str,
                       source_ids: list[str],
                       extra_instruction: str = "") -> list[dict[str, Any]]:
    tokens = []
    seen: set[str] = set()
    token_text = message
    instruction = re.sub(r"\{\{[^}]*\}\}", " ", extra_instruction or "")
    if instruction.strip():
        token_text = message + " " + instruction
    for token in re.findall(r"[A-Za-z0-9_\u00c0-\uffff]{3,}", token_text):
        folded = token.casefold()
        if folded not in seen:
            seen.add(folded)
            tokens.append(token)
    citations: list[dict[str, Any]] = []
    for sid in source_ids:
        if len(citations) >= MAX_CITATIONS:
            break
        info = items_svc.get(project, sid)
        if info is None or info["type"] != "source":
            continue
        text = sources_svc.get_text(project, sid)
        if not text:
            continue
        used: list[tuple[int, int]] = []
        for token in tokens:
            if len(citations) >= MAX_CITATIONS:
                break
            match = re.search(re.escape(token), text, flags=re.IGNORECASE)
            if match is None:
                continue
            # Rendered prompt variables are truncated at 99k characters; never
            # cite material beyond the portion that could have been sent.
            if match.start() >= 99_000:
                continue
            start = max(0, match.start() - 30)
            # Snap to a word/sentence boundary so citations never start in the
            # middle of a word (e.g. "er.\n\nThe community...").
            while (start > 0 and start < len(text)
                   and text[start - 1].isalnum() and text[start].isalnum()):
                start -= 1
            if start > 0 and text[start].isalnum():
                # Prefer a sentence boundary when it is close (<= 80 chars).
                boundary = max(
                    text.rfind(".", 0, match.start()),
                    text.rfind("!", 0, match.start()),
                    text.rfind("?", 0, match.start()),
                    text.rfind("\n", 0, match.start()))
                if boundary >= 0 and match.start() - (boundary + 1) <= 80:
                    start = boundary + 1
                    while start < len(text) and text[start].isspace():
                        start += 1
            length = min(160, len(text) - start)
            if match.end() > start + length:
                length = min(len(text) - start, match.end() - start)
            end = start + length
            if any(not (end <= a or start >= b) for a, b in used):
                continue
            used.append((start, end))
            citations.append({
                "source_id": sid,
                "source_name": info["name"],
                "start": start, "length": length,
                "text": text[start:end],
            })
            if len(used) >= 3:
                break
    return citations


def _filter_citations_for_rendered(
        project: Project, citations: list[dict[str, Any]],
        source_ids: list[str], rendered: str) -> list[dict[str, Any]]:
    """Keep only citations whose source-specific span was rendered.

    A substring check anywhere in the prompt can match an unrelated block
    (another source, the question, or a citation list), which is not
    provenance.  For each source we reconstruct the exact ``## name\ntext``
    block sent to the model (including the 99k variable truncation), and
    accept a citation only when its offset/length lands on that quote inside
    the included block.  The explicit extracts line (source name + offset +
    quote) is also accepted because it is source-specific and present.
    """
    if not citations or not rendered:
        return []
    ordered: list[tuple[str, str, str]] = []
    for sid in source_ids:
        info = items_svc.get(project, sid)
        if info is None or info["type"] != "source":
            continue
        text = sources_svc.get_text(project, sid) or ""
        if not text:
            continue
        name = info["name"]
        ordered.append((sid, name, f"## {name}\n{text}"))
    allowed_prefix: dict[str, str] = {}
    offset = 0
    for sid, _name, block in ordered:
        remain = 99_000 - offset
        if remain <= 0:
            break
        allowed_prefix[sid] = block[:remain]
        offset += len(block) + 2
    verified: list[dict[str, Any]] = []
    for c in citations:
        if not isinstance(c, dict):
            continue
        sid = c.get("source_id")
        quote = c.get("text") or ""
        if not isinstance(sid, str) or not quote:
            continue
        prefix = allowed_prefix.get(sid)
        if not prefix:
            continue
        info = items_svc.get(project, sid)
        name = info["name"] if info else c.get("source_name")
        header = f"## {name}\n"
        start = c.get("start")
        length = c.get("length")
        ok = False
        if isinstance(start, int) and isinstance(length, int) and start >= 0 and length > 0:
            qstart = len(header) + start
            qend = qstart + length
            if (qend <= len(prefix)
                    and prefix[qstart:qend] == quote
                    and prefix in rendered):
                ok = True
        if not ok:
            marker = (f"] {c.get('source_name')} @{start} "
                      f"(+{length}): {quote}")
            if marker in rendered:
                ok = True
        if ok:
            verified.append(c)
    return verified


def _render_prompt_for_turn(project: Project, prompt: dict[str, Any],
                            message: str, source_ids: list[str],
                            citations: list[dict[str, Any]],
                            actor: str | None) -> str:
    source_parts: list[str] = []
    for sid in source_ids:
        info = items_svc.get(project, sid)
        if info is None or info["type"] != "source":
            continue
        text = sources_svc.get_text(project, sid)
        if text:
            name = info["name"]
            source_parts.append(f"## {name}\n{text}")
    code_rows = project.query(
        "SELECT name FROM items WHERE type = 'code' "
        "ORDER BY hierarchical_name, id LIMIT 200")
    codebook = "\n".join(
        f"- {row['name']}" for row in code_rows if row["name"])
    extracts = "\n".join(
        f"- [{idx}] {c['source_name']} @{c['start']} (+{c['length']}): "
        f"{c['text']}" for idx, c in enumerate(citations, start=1))
    context = "\n\n".join(part for part in (
        "Sources attached: " + ", ".join(
            (items_svc.get(project, sid) or {}).get("name", sid)
            for sid in source_ids),
        extracts,
    ) if part)
    all_variables = {
        "input": message,
        "source_text": "\n\n".join(source_parts),
        "codebook": codebook,
        "extracts": extracts,
        "context": context,
    }
    used = set(re.findall(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}",
                          prompt.get("body", "")))
    variables: dict[str, str] = {}
    for key in used:
        if key not in all_variables:
            continue
        value = all_variables[key]
        if len(value) > 99_000:
            value = value[:99_000] + "\n[truncated]"
        variables[key] = value
    rendered = prompts_svc.render_prompt(
        project, prompt["id"], variables=variables, user_id=actor)
    text = rendered["rendered"]
    # Citation/prompt alignment: if sources are attached but the prompt does
    # not reference source_text/context/extracts, append the attached source
    # material explicitly.  Otherwise the model would receive citations to
    # text that was never sent in its request.
    if source_parts and not ({"source_text", "context", "extracts"} & used):
        extra = ("## Attached source material\n\n"
                 + "\n\n".join(source_parts))
        if len(extra) > 99_000:
            extra = extra[:99_000] + "\n[truncated]"
        text = text.rstrip() + "\n\n" + extra
    return text


def _offline_reply(prompt: dict[str, Any], message: str,
                   rendered_prompt: str, citation_count: int) -> str:
    reply = (
        f"[offline · {prompt['name']} ({prompt['key']} v{prompt['version']})]"
        f"\n\n{rendered_prompt.strip()}\n\n---\n{message.strip()}"
    )
    if not citation_count:
        reply += "\n\n(No source citations were attached to this turn.)"
    return reply


def _provider_ai_enabled(project: Project) -> bool:
    cfg = project.settings().get("ai")
    return bool(isinstance(cfg, dict) and cfg.get("enabled"))


def _require_provider_ai_enabled(project: Project) -> None:
    if not _provider_ai_enabled(project):
        raise PermissionError(
            "AI is disabled for this project; enable it explicitly first")


def _require_chat_source_consents(project: Project,
                                  clean_sources: list[str]) -> None:
    """Provider chat requires recorded, active ai_processing consent per source."""
    for sid in clean_sources:
        state = privacy_svc.require_ai_consent(project, sid)
        if (state.get("state") != "consented"
                or "ai_processing" not in (state.get("purposes") or [])):
            raise PermissionError(
                "attached sources need recorded participant consent covering "
                "'ai_processing' before provider chat")


def _prune_provider_consents(raw: Any, now: float) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    kept: dict[str, Any] = {}
    for token_hash, rec in raw.items():
        if not isinstance(rec, dict):
            continue
        expires = rec.get("expires_at")
        try:
            exp = float(expires)
        except (TypeError, ValueError):
            continue
        if exp > now:
            kept[str(token_hash)] = rec
    if len(kept) > _MAX_PENDING_CONSENTS:
        ordered = sorted(
            kept.items(),
            key=lambda kv: float((kv[1].get("created_at") or 0)
                                 if isinstance(kv[1], dict) else 0))
        kept = dict(ordered[-_MAX_PENDING_CONSENTS:])
    return kept


def _chat_source_state(project: Project, clean_sources: list[str]
                       ) -> tuple[dict[str, str], dict[str, str]]:
    hashes: dict[str, str] = {}
    names: dict[str, str] = {}
    for sid in clean_sources:
        info = items_svc.get(project, sid)
        if info is None or info["type"] != "source":
            raise ValueError(f"source not found: {sid}")
        text = sources_svc.get_text(project, sid) or ""
        hashes[sid] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        names[sid] = info["name"]
    return hashes, names


def _provider_messages(project: Project, prompt: dict[str, Any],
                       content: str, clean_sources: list[str],
                       actor: str | None) -> tuple[str, list[dict[str, str]]]:
    instruction_text = "" if prompt.get("builtin") else prompt.get("body", "")
    citations = _collect_citations(
        project, content, clean_sources, instruction_text)
    rendered = _render_prompt_for_turn(
        project, prompt, content, clean_sources, citations, actor)
    messages = [
        {"role": "system", "content": (
            "You are a careful qualitative research assistant. Follow the "
            "rendered prompt and answer using only the supplied material; "
            "never invent participant quotes or sources.")},
        {"role": "user", "content": rendered},
    ]
    return rendered, messages


def _provider_fingerprint(project: Project, *, content: str,
                          clean_sources: list[str], prompt: dict[str, Any],
                          session_id: str | None, session_stamp: str,
                          cfg_provider: provider_svc.ProviderConfig,
                          messages: list[dict[str, str]]) -> str:
    hashes, names = _chat_source_state(project, clean_sources)
    payload = {
        "message": content,
        "source_ids": list(clean_sources),
        "source_hashes": hashes,
        "source_names": names,
        "prompt_id": prompt["id"],
        "prompt_key": prompt["key"],
        "prompt_version": prompt["version"],
        "prompt_hash": hashlib.sha256(
            (prompt.get("body") or "").encode("utf-8")).hexdigest(),
        "session_id": session_id,
        "session_stamp": session_stamp,
        "privacy_revision": privacy_guard.privacy_revision(project),
        "provider": cfg_provider.destination_fingerprint(),
        "messages_hash": hashlib.sha256(
            json.dumps(messages, ensure_ascii=False, sort_keys=True)
            .encode("utf-8")).hexdigest(),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _resolve_provider_prompt(project: Project, prompt_id: Any,
                             session_id: Any, actor: str | None,
                             sessions: list[dict[str, Any]]
                             ) -> tuple[dict[str, Any], dict[str, Any] | None]:
    if prompt_id is not None and (not isinstance(prompt_id, str)
                                  or not prompt_id):
        raise ValueError("prompt_id must be a non-empty string")
    session = None
    if session_id is not None:
        session = _find(sessions, session_id)
        owner = session.get("user_id")
        if owner is not None and actor != owner:
            raise PermissionError("chat session belongs to another user")
    effective_prompt_id = prompt_id or (
        session.get("prompt_id") if session is not None else None)
    if not effective_prompt_id:
        effective = prompts_svc.list_prompts(
            project, user_id=actor, include_builtin=True)
        general = next(
            (p for p in effective if p.get("key") == "general"), None)
        effective_prompt_id = general["id"] if general else "builtin:general"
    prompt = prompts_svc.get_prompt(
        project, effective_prompt_id, user_id=actor)
    return prompt, session


def preview_provider_chat(project: Project, message: Any, *,
                          session_id: Any = None, prompt_id: Any = None,
                          source_ids: Any = None, title: Any = None,
                          provider: Any = None, user_id: Any = None,
                          expected_privacy_revision: Any = None,
                          draft_started_at: Any = None) -> dict[str, Any]:
    """Preview an external provider chat request and issue a one-use token."""
    if project.readonly:
        raise PermissionError("project is opened read-only")
    actor = _check_user(project, user_id)
    content = _clean_content(message)
    clean_sources = _clean_source_ids(project, source_ids)
    privacy_guard.finalize_privacy_cutoff(project)
    privacy_guard.check_privacy(
        project, expected_privacy_revision, draft_started_at,
        subject="chat draft")
    _require_provider_ai_enabled(project)
    if title is not None:
        _clean_title(title, default=content[:80])
    cfg_provider = provider_svc.parse_provider_config(provider)
    if cfg_provider.kind == "fake":
        raise ValueError(
            "offline chat is the default; omit provider for the local preview")
    _require_chat_source_consents(project, clean_sources)
    with project.transaction():
        privacy_guard.check_privacy(
            project, expected_privacy_revision, draft_started_at,
            subject="chat draft")
        _require_provider_ai_enabled(project)
        _require_chat_source_consents(project, clean_sources)
        sessions = _load(project)
        prompt, session = _resolve_provider_prompt(
            project, prompt_id, session_id, actor, sessions)
        session_stamp = (
            f"{len(session['messages'])}:{session.get('updated_at') or ''}"
            if session is not None else "")
        rendered, messages = _provider_messages(
            project, prompt, content, clean_sources, actor)
        fingerprint = _provider_fingerprint(
            project, content=content, clean_sources=clean_sources,
            prompt=prompt, session_id=session_id,
            session_stamp=session_stamp, cfg_provider=cfg_provider,
            messages=messages)
        hashes, names = _chat_source_state(project, clean_sources)
        now = time.time()
        token = secrets.token_urlsafe(24)
        settings = project.settings()
        consents = _prune_provider_consents(
            settings.get(_PROVIDER_CONSENTS_KEY), now)
        consents[hashlib.sha256(token.encode("utf-8")).hexdigest()] = {
            "fingerprint": fingerprint,
            "created_at": now,
            "expires_at": now + _PROVIDER_CONSENT_TTL,
            "source_ids": list(clean_sources),
            "privacy_revision": privacy_guard.privacy_revision(project),
        }
        project.update_settings(**{_PROVIDER_CONSENTS_KEY: consents})
    source_previews = []
    for sid in clean_sources:
        text = sources_svc.get_text(project, sid) or ""
        source_previews.append({
            "source_id": sid,
            "source_name": names[sid],
            "chars": len(text),
            "sha256": hashes[sid],
            "preview": text[:600],
            "preview_truncated": len(text) > 600,
        })
    return {
        "provider": cfg_provider.safe_dict(),
        "credential_source": cfg_provider.credential_source,
        "outside_localhost": not cfg_provider.is_local,
        "requires_consent": True,
        "consent_token": token,
        "expires_at": now + _PROVIDER_CONSENT_TTL,
        "expires_in_seconds": _PROVIDER_CONSENT_TTL,
        "prompt": {
            "id": prompt["id"], "key": prompt["key"],
            "name": prompt["name"], "version": prompt["version"],
        },
        "request_preview": {
            "method": "POST",
            "url": cfg_provider.endpoint(),
            "model": cfg_provider.model,
            "temperature": cfg_provider.temperature,
            "max_tokens": cfg_provider.max_tokens,
            "stream": False,
            "messages": messages,
            "sent_fields": ["messages", "model", "temperature",
                            "max_tokens", "stream"],
            "credential_source": cfg_provider.credential_source,
        },
        "data_scope": {
            "message": content,
            "source_ids": list(clean_sources),
            "sources": source_previews,
            "rendered_prompt_chars": len(rendered),
            "session_id": session_id,
            "session_stamp": session_stamp,
        },
    }


def _send_provider_message(project: Project, content: str, *,
                           clean_sources: list[str], session_id: Any,
                           prompt_id: Any, title: Any, actor: str | None,
                           provider: Any, consent_token: Any,
                           expected_privacy_revision: Any,
                           draft_started_at: Any) -> dict[str, Any]:
    if not isinstance(consent_token, str) or not consent_token:
        raise PermissionError(
            "explicit provider chat preview consent is required")
    if project.conn.in_transaction or getattr(project, "_tx_depth", 0) > 0:
        # A provider call must own its short claim/save transactions; an open
        # outer transaction could roll back the one-use token claim after the
        # network request and allow a replay.
        raise ConflictError(
            "provider chat cannot run inside an active transaction")
    cfg_provider = provider_svc.parse_provider_config(provider)
    if cfg_provider.kind == "fake":
        raise ValueError(
            "offline chat is the default; omit provider for offline replies")
    privacy_guard.finalize_privacy_cutoff(project)
    privacy_guard.check_privacy(
        project, expected_privacy_revision, draft_started_at,
        subject="chat draft")
    _require_provider_ai_enabled(project)
    if title is not None:
        _clean_title(title, default=content[:80])
    _require_chat_source_consents(project, clean_sources)
    now = utcnow()
    token_hash = hashlib.sha256(consent_token.encode("utf-8")).hexdigest()
    claimed: dict[str, Any] = {}
    with project.transaction():
        privacy_guard.check_privacy(
            project, expected_privacy_revision, draft_started_at,
            subject="chat draft")
        _require_provider_ai_enabled(project)
        _require_chat_source_consents(project, clean_sources)
        sessions = _load(project)
        prompt, session = _resolve_provider_prompt(
            project, prompt_id, session_id, actor, sessions)
        if session is not None and len(session["messages"]) >= MAX_MESSAGES:
            raise ValueError(
                f"chat session message limit reached ({MAX_MESSAGES})")
        if session is None and session_id is None and len(sessions) >= MAX_SESSIONS:
            raise ValueError(f"chat session limit reached ({MAX_SESSIONS})")
        session_stamp = (
            f"{len(session['messages'])}:{session.get('updated_at') or ''}"
            if session is not None else "")
        rendered, messages = _provider_messages(
            project, prompt, content, clean_sources, actor)
        fingerprint = _provider_fingerprint(
            project, content=content, clean_sources=clean_sources,
            prompt=prompt, session_id=session_id,
            session_stamp=session_stamp, cfg_provider=cfg_provider,
            messages=messages)
        settings = project.settings()
        consents = _prune_provider_consents(
            settings.get(_PROVIDER_CONSENTS_KEY), time.time())
        rec = consents.get(token_hash)
        if not isinstance(rec, dict):
            raise PermissionError(
                "provider chat consent is missing, used or expired; preview again")
        if rec.get("fingerprint") != fingerprint:
            raise ConflictError(
                "chat request changed since preview; preview again")
        if rec.get("privacy_revision") != privacy_guard.privacy_revision(project):
            raise ConflictError(
                "privacy state changed since preview; preview again")
        consents.pop(token_hash, None)
        project.update_settings(**{_PROVIDER_CONSENTS_KEY: consents})
        hashes, names = _chat_source_state(project, clean_sources)
        claimed = {
            "prompt": prompt, "session": session, "messages": messages,
            "source_hashes": hashes, "source_names": names,
            "session_stamp": session_stamp,
            "messages_hash": hashlib.sha256(
                json.dumps(messages, ensure_ascii=False, sort_keys=True)
                .encode("utf-8")).hexdigest(),
            "privacy_revision": privacy_guard.privacy_revision(project),
        }

    def _guard() -> None:
        if not _provider_ai_enabled(project):
            raise PermissionError(
                "AI was disabled before the provider request")
        if privacy_guard.privacy_revision(project) != claimed["privacy_revision"]:
            raise ConflictError(
                "privacy state changed before the provider request")
        hashes, names = _chat_source_state(project, clean_sources)
        if hashes != claimed["source_hashes"] or names != claimed["source_names"]:
            raise ConflictError(
                "source changed before the provider request")
        _require_chat_source_consents(project, clean_sources)
        current_prompt = prompts_svc.get_prompt(
            project, claimed["prompt"]["id"], user_id=actor)
        if (current_prompt["version"] != claimed["prompt"]["version"]
                or current_prompt.get("body") != claimed["prompt"].get("body")):
            raise ConflictError(
                "prompt changed before the provider request")
        _, messages_now = _provider_messages(
            project, current_prompt, content, clean_sources, actor)
        if hashlib.sha256(
                json.dumps(messages_now, ensure_ascii=False, sort_keys=True)
                .encode("utf-8")).hexdigest() != claimed["messages_hash"]:
            raise ConflictError(
                "codebook or rendered prompt changed before the provider request")
        if session_id is not None:
            sessions_now = _load(project)
            sess_now = _find(sessions_now, session_id)
            stamp_now = f"{len(sess_now['messages'])}:{sess_now.get('updated_at') or ''}"
            if stamp_now != claimed["session_stamp"]:
                raise ConflictError(
                    "chat session changed before the provider request")

    provider_obj = provider_svc.OpenAICompatibleProvider(cfg_provider)
    result = provider_obj.complete_chat(claimed["messages"], guard=_guard)
    reply_text = result["content"]
    if not reply_text.strip():
        raise provider_svc.ProviderResponseError(
            "provider returned empty chat content")

    with project.transaction():
        privacy_guard.check_privacy(
            project, expected_privacy_revision, draft_started_at,
            subject="chat draft")
        _require_provider_ai_enabled(project)
        if privacy_guard.privacy_revision(project) != claimed["privacy_revision"]:
            raise ConflictError(
                "privacy state changed while waiting for the provider")
        current_prompt = prompts_svc.get_prompt(
            project, claimed["prompt"]["id"], user_id=actor)
        if (current_prompt["version"] != claimed["prompt"]["version"]
                or current_prompt.get("body") != claimed["prompt"].get("body")):
            raise ConflictError(
                "prompt changed while waiting for the provider; preview again")
        hashes, names = _chat_source_state(project, clean_sources)
        if hashes != claimed["source_hashes"] or names != claimed["source_names"]:
            raise ConflictError(
                "source changed while waiting for the provider; preview again")
        _require_chat_source_consents(project, clean_sources)
        _, messages_final = _provider_messages(
            project, current_prompt, content, clean_sources, actor)
        if hashlib.sha256(
                json.dumps(messages_final, ensure_ascii=False, sort_keys=True)
                .encode("utf-8")).hexdigest() != claimed["messages_hash"]:
            raise ConflictError(
                "codebook or rendered prompt changed while waiting for the provider")
        sessions = _load(project)
        created = False
        now2 = utcnow()
        if session_id is None:
            if len(sessions) >= MAX_SESSIONS:
                raise ValueError(f"chat session limit reached ({MAX_SESSIONS})")
            session = {
                "id": new_id(),
                "title": _clean_title(title, default=content[:80]),
                "prompt_id": claimed["prompt"]["id"], "user_id": actor,
                "messages": [], "created_at": now2, "updated_at": now2,
            }
            sessions.append(session)
            created = True
        else:
            session = _find(sessions, session_id)
            owner = session.get("user_id")
            if owner is not None and actor != owner:
                raise PermissionError("chat session belongs to another user")
            if session.get("user_id") is None and actor is not None:
                session["user_id"] = actor
            stamp = f"{len(session['messages'])}:{session.get('updated_at') or ''}"
            if stamp != claimed["session_stamp"]:
                raise ConflictError(
                    "chat session changed while waiting for the provider; preview again")
        session["prompt_id"] = claimed["prompt"]["id"]
        rendered_for_citations = (
            messages_final[1]["content"] if len(messages_final) > 1 else "")
        citations = _filter_citations_for_rendered(
            project,
            _collect_citations(project, reply_text, clean_sources),
            clean_sources, rendered_for_citations)
        provider_meta = {
            "kind": result.get("provider") or cfg_provider.kind,
            "model": result.get("model") or cfg_provider.model,
            "local": cfg_provider.is_local,
            "destination": result.get("destination")
            or cfg_provider.destination_fingerprint(),
            "usage": result.get("usage") or {},
            "cost_usd": result.get("cost_usd", 0.0),
        }
        user_message = {
            "id": new_id(), "role": "user", "content": content,
            "citations": [], "source_ids": list(clean_sources),
            "source_hashes": dict(claimed["source_hashes"]),
            "source_names": dict(claimed["source_names"]),
            "created_at": now, "mode": "provider",
            "provider": provider_meta,
            "prompt_id": claimed["prompt"]["id"],
            "prompt_key": claimed["prompt"]["key"],
            "prompt_version": claimed["prompt"]["version"],
        }
        assistant_message = {
            "id": new_id(), "role": "assistant", "content": reply_text,
            "citations": citations, "source_ids": list(clean_sources),
            "source_hashes": dict(claimed["source_hashes"]),
            "source_names": dict(claimed["source_names"]),
            "created_at": utcnow(), "mode": "provider",
            "provider": provider_meta,
            "prompt_id": claimed["prompt"]["id"],
            "prompt_key": claimed["prompt"]["key"],
            "prompt_version": claimed["prompt"]["version"],
        }
        session["messages"].extend([user_message, assistant_message])
        session["updated_at"] = assistant_message["created_at"]
        _save(project, sessions)
        audit_svc.record_event(
            project, "ai_chat.message_sent", item_id=session["id"],
            user_id=actor,
            detail={"session_id": session["id"],
                    "message_id": assistant_message["id"],
                    "prompt_id": claimed["prompt"]["id"],
                    "prompt_version": claimed["prompt"]["version"],
                    "citation_count": len(citations),
                    "mode": "provider",
                    "provider": provider_meta["kind"],
                    "model": provider_meta["model"],
                    "prompt_tokens": provider_meta["usage"].get(
                        "prompt_tokens", 0),
                    "completion_tokens": provider_meta["usage"].get(
                        "completion_tokens", 0),
                    "created_session": created})
        result_session = _public_session(session)
        result_message = copy.deepcopy(assistant_message)
        result_prompt = copy.deepcopy(claimed["prompt"])
    return {
        "session": result_session,
        "message": result_message,
        "prompt": result_prompt,
        "provider": provider_meta,
    }


def send_message(project: Project, message: Any, *,
                 session_id: Any = None, prompt_id: Any = None,
                 source_ids: Any = None, title: Any = None,
                 user_id: Any = None,
                 expected_privacy_revision: Any = None,
                 draft_started_at: Any = None,
                 provider: Any = None,
                 consent_token: Any = None) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    actor = _check_user(project, user_id)
    content = _clean_content(message)
    clean_sources = _clean_source_ids(project, source_ids)
    if provider is not None or consent_token is not None:
        if provider is None:
            raise ValueError("provider config is required for provider chat")
        return _send_provider_message(
            project, content, clean_sources=clean_sources,
            session_id=session_id, prompt_id=prompt_id, title=title,
            actor=actor, provider=provider, consent_token=consent_token,
            expected_privacy_revision=expected_privacy_revision,
            draft_started_at=draft_started_at)
    if prompt_id is not None and (not isinstance(prompt_id, str)
                                  or not prompt_id):
        raise ValueError("prompt_id must be a non-empty string")
    privacy_guard.finalize_privacy_cutoff(project)
    privacy_guard.check_privacy(
        project, expected_privacy_revision, draft_started_at,
        subject="chat draft")
    now = utcnow()
    with project.transaction():
        privacy_guard.check_privacy(
            project, expected_privacy_revision, draft_started_at,
            subject="chat draft")
        sessions = _load(project)
        created = False
        if session_id is None:
            if len(sessions) >= MAX_SESSIONS:
                raise ValueError(f"chat session limit reached ({MAX_SESSIONS})")
            session = {
                "id": new_id(),
                "title": _clean_title(title, default=content[:80]),
                "prompt_id": prompt_id, "user_id": actor,
                "messages": [], "created_at": now, "updated_at": now,
            }
            sessions.append(session)
            created = True
        else:
            session = _find(sessions, session_id)
            owner = session.get("user_id")
            if owner is not None and actor != owner:
                raise PermissionError(
                    "chat session belongs to another user")
            # Title is set at creation.  Ignore stale title values sent by an
            # already-open client so a withdrawal-redacted title cannot be
            # restored on the next turn.
            if prompt_id is not None:
                session["prompt_id"] = prompt_id
        if session.get("user_id") is None and actor is not None:
            session["user_id"] = actor
        if len(session["messages"]) >= MAX_MESSAGES:
            raise ValueError(
                f"chat session message limit reached ({MAX_MESSAGES})")
        effective_prompt_id = prompt_id or session.get("prompt_id")
        if not effective_prompt_id:
            effective = prompts_svc.list_prompts(
                project, user_id=actor, include_builtin=True)
            general = next(
                (p for p in effective if p.get("key") == "general"), None)
            effective_prompt_id = general["id"] if general else "builtin:general"
        prompt = prompts_svc.get_prompt(
            project, effective_prompt_id, user_id=actor)
        session["prompt_id"] = prompt["id"]
        instruction_text = "" if prompt.get("builtin") else prompt.get("body", "")
        citations = _collect_citations(
            project, content, clean_sources, instruction_text)
        rendered_prompt = _render_prompt_for_turn(
            project, prompt, content, clean_sources, citations, actor)
        citations = _filter_citations_for_rendered(
            project, citations, clean_sources, rendered_prompt)
        reply = _offline_reply(prompt, content, rendered_prompt, len(citations))
        source_hashes = {
            sid: hashlib.sha256(
                (sources_svc.get_text(project, sid) or "").encode("utf-8")
            ).hexdigest()
            for sid in clean_sources
        }
        source_names = {}
        for sid in clean_sources:
            sinfo = items_svc.get(project, sid)
            if sinfo is not None and sinfo["type"] == "source":
                source_names[sid] = sinfo["name"]
        user_message = {
            "id": new_id(), "role": "user", "content": content,
            "citations": [], "source_ids": list(clean_sources),
            "source_hashes": dict(source_hashes),
            "source_names": dict(source_names),
            "created_at": now,
            "prompt_id": prompt["id"], "prompt_key": prompt["key"],
            "prompt_version": prompt["version"], "mode": "offline",
            "provider": None,
        }
        assistant_message = {
            "id": new_id(), "role": "assistant", "content": reply,
            "citations": citations, "source_ids": list(clean_sources),
            "source_hashes": dict(source_hashes),
            "source_names": dict(source_names),
            "created_at": utcnow(),
            "prompt_id": prompt["id"], "prompt_key": prompt["key"],
            "prompt_version": prompt["version"], "mode": "offline",
            "provider": None,
        }
        session["messages"].extend([user_message, assistant_message])
        session["updated_at"] = assistant_message["created_at"]
        _save(project, sessions)
        audit_svc.record_event(
            project, "ai_chat.message_sent", item_id=session["id"],
            user_id=actor,
            detail={"session_id": session["id"], "message_id":
                    assistant_message["id"], "prompt_id": prompt["id"],
                    "prompt_version": prompt["version"],
                    "citation_count": len(citations),
                    "created_session": created})
        result_session = _public_session(session)
        result_message = copy.deepcopy(assistant_message)
    return {
        "session": result_session,
        "message": result_message,
        "prompt": prompt,
    }


def _sanitize_stale_content(content: str,
                             stale: list[dict[str, Any]]) -> str:
    if not stale:
        return content
    text = content
    span_tokens: list[str] = []
    for c in stale:
        start = c.get("start")
        length = c.get("length")
        quote = c.get("text")
        if isinstance(start, int) and isinstance(length, int):
            span_tokens.append(f"@{start} (+{length})")
        if isinstance(quote, str) and quote:
            # Replace before line filtering so multiline quotes are removed
            # across newline boundaries.
            text = text.replace(quote, "[stale citation omitted]")
    if span_tokens:
        kept_lines = []
        for line in text.splitlines():
            if any(token in line for token in span_tokens):
                continue
            kept_lines.append(line)
        text = "\n".join(kept_lines)
    return text


def save_message_as_memo(project: Project, session_id: str, message_id: str,
                         *, name: str | None = None,
                         user_id: Any = None) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    actor = _check_user(project, user_id)
    if not isinstance(message_id, str) or not message_id:
        raise ValueError("message_id must be a non-empty string")
    if name is not None and (not isinstance(name, str) or not name.strip()):
        raise ValueError("name must be a non-empty string")
    with project.transaction():
        sessions = _load(project)
        session = _find(sessions, session_id)
        message = next((m for m in session["messages"]
                        if m["id"] == message_id), None)
        if message is None:
            raise KeyError(f"chat message not found: {message_id}")
        if name is None:
            raw_name = "Chat memo"
        else:
            raw_name = name.strip()[:MAX_TITLE]
        memo_name = re.sub(r"[/\\]+", "-", raw_name).strip() or "Chat memo"
        valid_citations: list[dict[str, Any]] = []
        stale_citations: list[dict[str, Any]] = []
        stale_omitted = 0
        for citation in message.get("citations") or []:
            sid = citation.get("source_id")
            info = items_svc.get(project, sid) if isinstance(sid, str) else None
            if info is None or info["type"] != "source":
                stale_omitted += 1
                stale_citations.append(citation)
                continue
            text = sources_svc.get_text(project, sid)
            start = citation.get("start")
            length = citation.get("length")
            if (not isinstance(text, str) or not isinstance(start, int)
                    or isinstance(start, bool) or not isinstance(length, int)
                    or isinstance(length, bool) or start < 0 or length <= 0
                    or start + length > len(text)
                    or text[start:start + length] != citation.get("text")):
                stale_omitted += 1
                stale_citations.append(citation)
                continue
            checked = dict(citation)
            checked["source_name"] = info["name"]
            valid_citations.append(checked)
        snapshot_changed = False
        snapshot_hashes = message.get("source_hashes")
        if isinstance(snapshot_hashes, dict):
            for hsid, old_hash in snapshot_hashes.items():
                hinfo = items_svc.get(project, hsid) if isinstance(hsid, str) else None
                if hinfo is None or hinfo["type"] != "source":
                    snapshot_changed = True
                    break
                current_hash = hashlib.sha256(
                    (sources_svc.get_text(project, hsid) or "").encode("utf-8")
                ).hexdigest()
                if current_hash != old_hash:
                    snapshot_changed = True
                    break
        attached_source_ids: list[str] = []
        raw_attached = message.get("source_ids")
        if isinstance(raw_attached, list):
            for sid in raw_attached:
                if isinstance(sid, str) and sid and sid not in attached_source_ids:
                    attached_source_ids.append(sid)
        for citation in message.get("citations") or []:
            sid = citation.get("source_id")
            if isinstance(sid, str) and sid and sid not in attached_source_ids:
                attached_source_ids.append(sid)
        snapshot_names = message.get("source_names")
        if isinstance(snapshot_names, dict):
            for nsid, old_name in snapshot_names.items():
                ninfo = items_svc.get(project, nsid) if isinstance(nsid, str) else None
                if ninfo is None or ninfo["type"] != "source" \
                        or ninfo.get("name") != old_name:
                    snapshot_changed = True
                    break
        # Legacy turns without snapshot hashes cannot prove their rendered
        # source_text is still current; omit the snapshot conservatively.
        if attached_source_ids and not snapshot_hashes:
            snapshot_changed = True
        if snapshot_changed:
            stale_citations = list(message.get("citations") or [])
            stale_omitted = max(stale_omitted, len(stale_citations))
            valid_citations = []
        if (stale_omitted or snapshot_changed) and message.get("role") == "assistant":
            # A rendered prompt may embed the full old source_text (possibly
            # multiline), so individual span replacement is insufficient.
            # Keep only the user's question and mark the stale reply omitted.
            raw_content = message.get("content") or ""
            if message.get("mode") == "provider":
                question_part = ""
            elif "\n---\n" in raw_content:
                question_part = raw_content.rsplit("\n---\n", 1)[1]
            else:
                question_part = ""
            question_part = question_part.split("\n\n## Citations", 1)[0]
            question_part = _sanitize_stale_content(
                question_part, stale_citations).strip()
            memo_content = (question_part + "\n\n" if question_part else "") + (
                "(_Stale citations omitted; re-run chat for fresh evidence._)")
        else:
            memo_content = _sanitize_stale_content(
                message["content"], stale_citations)
        parts = [
            f"# {memo_name}",
            "",
            f"- Role: {message['role']}",
            f"- Created: {message.get('created_at') or ''}",
        ]
        if message.get("prompt_key"):
            parts.append(
                f"- Prompt: {message['prompt_key']} "
                f"v{message.get('prompt_version')}")
        parts += ["", memo_content]
        if valid_citations:
            parts += ["", "## Citations"]
            for idx, c in enumerate(valid_citations, start=1):
                parts.append(
                    f"{idx}. [{c['source_id']}] {c['source_name']} "
                    f"@{c['start']} (+{c['length']}): {c['text']}")
        elif stale_omitted:
            parts += ["", "(_Stale citations omitted; re-run chat for fresh evidence._)"]
        memo_source_names: dict[str, str] = {}
        for sid in attached_source_ids:
            sinfo = items_svc.get(project, sid)
            if sinfo is not None and sinfo["type"] == "source":
                memo_source_names[sid] = sinfo["name"]
        memo = memos_svc.create(
            project, memo_name, "\n".join(parts).rstrip() + "\n",
            created_by=actor,
            metadata={
                "origin": "ai_chat",
                "chat_session_id": session_id,
                "chat_message_id": message_id,
                "prompt_key": message.get("prompt_key"),
                "prompt_id": message.get("prompt_id"),
                "prompt_version": message.get("prompt_version"),
                "source_ids": sorted(attached_source_ids),
                "source_names": memo_source_names,
            })
        linked: set[str] = set()
        for sid in attached_source_ids:
            if sid in linked:
                continue
            linked.add(sid)
            info = items_svc.get(project, sid)
            if info is None or info["type"] != "source":
                continue
            try:
                relations_svc.link_memo(project, memo["item_id"], sid)
            except KeyError:
                pass
        audit_svc.record_event(
            project, "ai_chat.saved_memo", item_id=session_id, user_id=actor,
            detail={"session_id": session_id, "message_id": message_id,
                    "memo_id": memo["item_id"]})
    return {"memo": memo, "session_id": session_id,
            "message_id": message_id,
            "stale_citations_omitted": stale_omitted}


