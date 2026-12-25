"""Trusted AI foundation: runs, suggestions, grounding and human decisions.

AI output is never written directly into business tables.  A provider returns
suggested codings; each quote is verified verbatim against the source text and
stored in ``ai_suggestions`` as ``suggested``.  Only an explicit human
``confirm`` creates a coding reference, after re-checking the source hash so
stale suggestions cannot be applied.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import secrets
import time
from typing import Any

from ..constants import ItemType
from ..db import ConflictError, Project, new_id, utcnow
from . import audit as audit_svc
from . import coding as coding_svc
from . import items as items_svc
from . import providers as provider_svc
from . import sources as sources_svc


def source_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def prompt_hash(prompt: str) -> str:
    return hashlib.sha256((prompt or "").encode("utf-8")).hexdigest()


def _codebook_context(project: Project) -> list[dict[str, Any]]:
    """Deterministic codable-codebook payload sent to AI providers.

    Categories are excluded as suggestion targets.  Role and nickname are
    always included; descriptions are included only when the project opted in
    via ``ai.include_code_descriptions`` (default false) because they may
    contain participant text.
    """
    cfg = _ai_cfg(project)
    include_desc = cfg.get("include_code_descriptions") is True
    rows = project.query(
        "SELECT id, name, hierarchical_name, description, nickname, "
        "COALESCE(code_role, 'theme') AS code_role, aggregate FROM items "
        "WHERE type = 'code' AND COALESCE(code_role, 'theme') <> 'category' "
        "ORDER BY hierarchical_name, id")
    out: list[dict[str, Any]] = []
    for r in rows:
        entry: dict[str, Any] = {
            "id": r["id"], "name": r["name"],
            "path": r["hierarchical_name"] or r["name"],
            "role": r["code_role"] or "theme",
            "nickname": r["nickname"] or "",
            "aggregate": bool(r["aggregate"]),
        }
        if include_desc:
            entry["description"] = r["description"] or ""
        out.append(entry)
    return out


_CONSENT_TTL_SECONDS = 600
_CONSENT_KEEP_USED_SECONDS = 24 * 3600
_IDEMPOTENCY_KEEP_SECONDS = 7 * 24 * 3600
_MAX_PENDING_CONSENTS = 64
_MAX_IDEMPOTENCY_ENTRIES = 5000
# Private sentinel: only ai_autonomy.evaluate_run may record decisions with
# decision_source="autonomy". Callers cannot manufacture policy provenance.
_AUTONOMY_TOKEN = object()


def _check_decision_source(project: Project, decision_source: str,
                           autonomy_token: object | None) -> None:
    if decision_source not in ("human", "autonomy"):
        raise ValueError("decision_source must be 'human' or 'autonomy'")
    if decision_source != "autonomy":
        return
    if autonomy_token is not _AUTONOMY_TOKEN:
        raise PermissionError(
            "decision_source='autonomy' is reserved for AI autonomy policy "
            "evaluation")
    from . import ai_autonomy as auto_svc

    auto = auto_svc._autonomy(project)
    if auto["locked"]:
        raise PermissionError("AI autonomy is locked by an administrator")
    owner = auto_svc._owner_id(project)
    if auto_svc._effective_mode(auto, owner_id=owner) not in (
            "cruise", "full_auto"):
        raise PermissionError(
            "autonomous decisions require an active autonomy mode")


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _ai_cfg(project: Project) -> dict[str, Any]:
    settings = project.settings()
    cfg = settings.get("ai")
    return dict(cfg) if isinstance(cfg, dict) else {}


def ai_settings(project: Project) -> dict[str, Any]:
    """Safe AI settings summary for UI/API (never exposes secrets/tokens)."""
    cfg = _ai_cfg(project)
    now = time.time()
    pending = 0
    for rec in (cfg.get("consents") or {}).values():
        if (isinstance(rec, dict) and not rec.get("used_at")
                and float(rec.get("expires_at") or 0) > now):
            pending += 1
    from . import ai_autonomy as auto_svc

    autonomy = auto_svc._sanitize_autonomy(cfg.get("autonomy"))
    mode = auto_svc._effective_mode(
        autonomy, owner_id=auto_svc._owner_id(project))
    expires = autonomy.get("full_auto_expires_at")
    expired = autonomy.get("mode") == "full_auto" and mode == "review"
    return {
        "enabled": bool(cfg.get("enabled")),
        "include_code_descriptions": cfg.get("include_code_descriptions") is True,
        "autonomy_mode": mode,
        "autonomy_locked": autonomy.get("locked") is True,
        "full_auto_expired": expired,
        "full_auto_expires_at": expires
        if isinstance(expires, str) else None,
        "pending_consents": pending,
        "provider_kinds": ["fake", "openai_compatible", "ollama", "n1s"],
        "env_api_key_configured": {
            "OPENAI_API_KEY": bool(os.environ.get("OPENAI_API_KEY")),
            "N1S_API_KEY": bool(os.environ.get("N1S_API_KEY")),
        },
    }


def set_ai_enabled(project: Project, enabled: bool) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be a boolean")
    with project.transaction():
        cfg = _ai_cfg(project)
        autonomy = cfg.get("autonomy")
        if (isinstance(autonomy, dict) and autonomy.get("locked") is True
                and bool(cfg.get("enabled")) != enabled):
            raise PermissionError(
                "AI settings are locked by an administrator")
        cfg["enabled"] = enabled
        project.update_settings(ai=cfg)
    return ai_settings(project)


def set_ai_code_descriptions(project: Project, include: bool) -> dict[str, Any]:
    """Opt in/out of sending code descriptions to AI providers (default off)."""
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if not isinstance(include, bool):
        raise ValueError("include_code_descriptions must be a boolean")
    with project.transaction():
        cfg = _ai_cfg(project)
        autonomy = cfg.get("autonomy")
        if (isinstance(autonomy, dict) and autonomy.get("locked") is True
                and bool(cfg.get("include_code_descriptions")) != include):
            raise PermissionError(
                "AI settings are locked by an administrator")
        cfg["include_code_descriptions"] = include
        project.update_settings(ai=cfg)
        audit_svc.record_event(
            project, "ai.settings.code_descriptions",
            detail={"include_code_descriptions": include})
    return ai_settings(project)


def _prune_consents(cfg: dict[str, Any], now: float) -> dict[str, Any]:
    consents = cfg.get("consents")
    if not isinstance(consents, dict):
        return {}
    kept: dict[str, Any] = {}
    for token_hash, rec in consents.items():
        if not isinstance(rec, dict):
            continue
        expires = float(rec.get("expires_at") or 0)
        if expires <= now:
            continue
        used_at = rec.get("used_at")
        if used_at is not None and now - float(used_at) > _CONSENT_KEEP_USED_SECONDS:
            continue
        kept[str(token_hash)] = rec
    return kept


def _prune_idempotency(raw: Any, now: float) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    kept: dict[str, Any] = {}
    for key, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        created = float(entry.get("created_at") or 0)
        if entry.get("status") == "completed":
            keep = _IDEMPOTENCY_KEEP_SECONDS
            stamp = float(entry.get("completed_at") or created)
        else:
            keep = 3600.0
            stamp = created
        if now - stamp <= keep:
            kept[str(key)] = entry
    if len(kept) > _MAX_IDEMPOTENCY_ENTRIES:
        ordered = sorted(kept.items(), key=lambda kv: float(
            (kv[1].get("completed_at") or kv[1].get("created_at") or 0)))
        kept = dict(ordered[-_MAX_IDEMPOTENCY_ENTRIES:])
    return kept


def _consent_fingerprint(
    source_id: str, text: str, codebook: list[dict[str, str]], *,
    config: provider_svc.ProviderConfig, prompt_name: str,
    prompt_template: str, params: dict[str, Any],
) -> str:
    _, effective_prompt_hash = provider_svc.build_messages({
        "source_id": source_id, "source_text": text, "codebook": codebook,
        "prompt_name": prompt_name, "prompt_template": prompt_template,
        "params": params,
    })
    payload = {
        "provider": config.destination_fingerprint(),
        "source_id": source_id,
        "source_hash": source_hash(text),
        "prompt_hash": effective_prompt_hash,
        "params": params,
    }
    return hashlib.sha256(json.dumps(
        payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def _source_snapshot(project: Project, source_id: str) -> tuple[dict[str, Any], str, list[dict[str, str]]]:
    src = sources_svc.get(project, source_id)
    if src is None:
        raise KeyError(f"source not found: {source_id}")
    text = sources_svc.get_text(project, source_id)
    codebook = _codebook_context(project)
    return src, text, codebook


def preview_provider_run(
    project: Project, source_id: str, config: dict[str, Any] | None,
    *,
    prompt_name: str = "coding",
    prompt_template: str = "",
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Describe exactly what would be sent and issue a short-lived consent token.

    No network request is made here.  The returned raw token is shown once to
    the caller; project settings store only its SHA-256 digest plus the bound
    fingerprint (source hash, prompt hash, params, and full destination config).
    """
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if not isinstance(prompt_name, str):
        raise ValueError("prompt_name must be a string")
    if not isinstance(prompt_template, str):
        raise ValueError("prompt_template must be a string")
    if not _ai_cfg(project).get("enabled"):
        raise PermissionError(
            "AI is disabled for this project; enable it explicitly first")
    src, text, codebook = _source_snapshot(project, source_id)
    from . import privacy as privacy_svc

    privacy_svc.require_ai_consent(project, source_id, require_recorded=True)
    cfg_provider = provider_svc.parse_provider_config(config)
    if cfg_provider.kind == "fake":
        raise ValueError("preview/consent applies to real providers; use /api/ai/runs for fake")
    clean_params = provider_svc.sanitize_params(params)
    fingerprint = _consent_fingerprint(
        source_id, text, codebook, config=cfg_provider,
        prompt_name=prompt_name, prompt_template=prompt_template,
        params=clean_params)
    messages, effective_prompt_hash = provider_svc.build_messages({
        "source_id": source_id, "source_text": text, "codebook": codebook,
        "prompt_name": prompt_name, "prompt_template": prompt_template,
        "params": clean_params,
    })
    now = time.time()
    token = secrets.token_urlsafe(24)
    # Store the token atomically against the latest AI settings: re-read the
    # settings inside the write transaction and re-check the source/consent so
    # a concurrent withdrawal cannot be undone by a stale preview write.
    from . import privacy as privacy_svc

    with project.transaction():
        if project.query_one(
                "SELECT 1 FROM items i JOIN sources s ON s.item_id = i.id "
                "WHERE i.id = ? AND i.type = 'source'", (source_id,)) is None:
            raise PermissionError(
                "source was withdrawn or deleted; preview again")
        privacy_svc.require_ai_consent(project, source_id, require_recorded=True)
        cfg_ai = _ai_cfg(project)
        consents = _prune_consents(cfg_ai, now)
        if len(consents) >= _MAX_PENDING_CONSENTS:
            ordered = sorted(consents.items(), key=lambda kv: float(
                (kv[1].get("created_at") if isinstance(kv[1], dict) else 0) or 0))
            for old_key, _ in ordered[:len(consents) - _MAX_PENDING_CONSENTS + 1]:
                consents.pop(old_key, None)
        consents[_token_hash(token)] = {
            "source_id": source_id,
            "fingerprint": fingerprint,
            "prompt_hash": effective_prompt_hash,
            "created_at": now,
            "expires_at": now + _CONSENT_TTL_SECONDS,
        }
        cfg_ai["consents"] = consents
        project.update_settings(ai=cfg_ai)
    preview_limit = 600
    user_payload = {
        "task": prompt_name,
        "source_text": text,
        "codebook": codebook,
        "params": clean_params,
    }
    credential_source = cfg_provider.credential_source
    include_desc = bool(_ai_cfg(project).get("include_code_descriptions"))
    desc_count = sum(1 for c in codebook if c.get("description"))
    codebook_fields = ["id", "name", "path", "role", "nickname", "aggregate"]
    if include_desc:
        codebook_fields.append("description")
    return {
        "provider": cfg_provider.safe_dict(),
        "credential_source": credential_source,
        "outside_localhost": not cfg_provider.is_local,
        "requires_consent": True,
        "consent_token": token,
        "expires_at": now + _CONSENT_TTL_SECONDS,
        "expires_in_seconds": _CONSENT_TTL_SECONDS,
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
            "local_run_params": clean_params,
            "credential_source": credential_source,
        },
        "effective_prompt_hash": effective_prompt_hash,
        "data_scope": {
            "fields_sent": [
                "messages (task/source_text/codebook/params"
                + ("; codebook includes descriptions)" if include_desc else ")"),
                "model", "temperature", "max_tokens", "stream"],
            "codebook_fields": codebook_fields,
            "code_description_included": include_desc,
            "code_descriptions_sent": desc_count if include_desc else 0,
            "disclosure": (
                "Code descriptions are included in the codebook sent to the "
                "provider because ai.include_code_descriptions is enabled."
                if include_desc else
                "Code descriptions are NOT sent to the provider "
                "(ai.include_code_descriptions is disabled)."),
            "local_run_params": clean_params,
            "source_id": source_id,
            "source_name": src["name"],
            "source_chars": len(text),
            "source_preview": text[:preview_limit],
            "source_text": text,
            "preview_truncated": len(text) > preview_limit,
            "codebook_entries": len(codebook),
            "codebook": codebook,
            "prompt_name": prompt_name,
            "prompt_template": prompt_template,
            "prompt_template_chars": len(prompt_template),
            "effective_instructions": messages[0]["content"],
            "user_payload": user_payload,
            "params": clean_params,
        },
    }


def _reserve_submission(
    project: Project, *, token: str, source_id: str, fingerprint: str,
    idempotency_key: str | None,
) -> tuple[str, str | None]:
    """Atomically validate/consume consent and reserve an idempotency key.

    The transaction starts with BEGIN IMMEDIATE, so concurrent submissions are
    serialized and a token/idempotency key can only be claimed once.
    """
    with project.transaction():
        from . import privacy as privacy_svc

        # Revalidate existence inside the write transaction: a consent
        # withdrawal may have deleted the source since the preview.
        if project.query_one(
                "SELECT 1 FROM items i JOIN sources s ON s.item_id = i.id "
                "WHERE i.id = ? AND i.type = 'source'", (source_id,)) is None:
            raise PermissionError(
                "source was withdrawn or deleted; preview consent again")
        privacy_svc.require_ai_consent(project, source_id, require_recorded=True)
        cfg = _ai_cfg(project)
        now = time.time()
        consents = _prune_consents(cfg, now)
        token_hash = _token_hash(token)
        rec = consents.get(token_hash)
        if (not isinstance(rec, dict)
                or float(rec.get("expires_at") or 0) <= now
                or rec.get("source_id") != source_id
                or rec.get("fingerprint") != fingerprint):
            raise PermissionError(
                "consent token is missing, expired, or does not match this "
                "source/provider/prompt; preview again")
        idem = _prune_idempotency(cfg.get("idempotency"), now)
        if idempotency_key:
            entry = idem.get(idempotency_key)
            if isinstance(entry, dict):
                if entry.get("fingerprint") != fingerprint:
                    raise ConflictError(
                        "idempotency_key was already used for a different request")
                if entry.get("status") == "pending":
                    raise ConflictError(
                        "a request with this idempotency_key is already in progress")
                if entry.get("status") == "completed" and entry.get("run_id"):
                    run_id = str(entry["run_id"])
                    run_row = project.query_one(
                        "SELECT source_id FROM ai_runs WHERE id = ?", (run_id,))
                    if run_row is not None and run_row["source_id"] == source_id:
                        return "replay", run_id
                    idem.pop(idempotency_key, None)
        if rec.get("used_at") is not None:
            raise PermissionError("consent token was already used; preview again")
        rec = dict(rec)
        rec["used_at"] = now
        consents[token_hash] = rec
        cfg["consents"] = consents
        if idempotency_key:
            idem[idempotency_key] = {
                "fingerprint": fingerprint,
                "source_id": source_id,
                "status": "pending",
                "created_at": now,
            }
            cfg["idempotency"] = idem
        project.update_settings(ai=cfg)
        return "claimed", None


def _complete_idempotency(project: Project, key: str | None, run_id: str,
                          fingerprint: str | None = None,
                          source_id: str | None = None) -> None:
    if not key:
        return
    with project.transaction():
        cfg = _ai_cfg(project)
        now = time.time()
        idem = _prune_idempotency(cfg.get("idempotency"), now)
        entry = idem.get(key)
        if isinstance(entry, dict) and entry.get("status") == "pending" \
                and (fingerprint is None
                     or entry.get("fingerprint") == fingerprint) \
                and (source_id is None
                     or entry.get("source_id") in (None, source_id)):
            entry = dict(entry)
            entry["status"] = "completed"
            entry["run_id"] = run_id
            entry["completed_at"] = now
            idem[key] = entry
            cfg["idempotency"] = idem
            cfg["consents"] = _prune_consents(cfg, now)
            project.update_settings(ai=cfg)


def _release_idempotency(project: Project, key: str | None,
                         fingerprint: str | None = None) -> None:
    if not key:
        return
    try:
        with project.transaction():
            cfg = _ai_cfg(project)
            now = time.time()
            idem = _prune_idempotency(cfg.get("idempotency"), now)
            entry = idem.get(key)
            if isinstance(entry, dict) and entry.get("status") == "pending" \
                    and (fingerprint is None
                         or entry.get("fingerprint") == fingerprint):
                idem.pop(key, None)
                cfg["idempotency"] = idem
                cfg["consents"] = _prune_consents(cfg, now)
                project.update_settings(ai=cfg)
    except Exception:
        pass


def run_provider_suggestions(
    project: Project, source_id: str, config: dict[str, Any] | None,
    *,
    consent_token: str,
    prompt_name: str = "coding",
    prompt_template: str = "",
    params: dict[str, Any] | None = None,
    created_by: str | None = None,
    idempotency_key: str | None = None,
    cancel_event: Any | None = None,
) -> dict[str, Any]:
    """Run a consent-gated real provider; provider output never writes coding."""
    _check_user(project, created_by)
    if project.readonly:
        raise PermissionError("project is opened read-only")
    cfg_ai = _ai_cfg(project)
    if not cfg_ai.get("enabled"):
        raise PermissionError("AI is disabled for this project; enable it explicitly first")
    if not isinstance(prompt_name, str) or not isinstance(prompt_template, str):
        raise ValueError("prompt_name and prompt_template must be strings")
    if not isinstance(consent_token, str) or not consent_token:
        raise PermissionError("explicit preview consent is required before calling a provider")
    if idempotency_key is not None:
        if (not isinstance(idempotency_key, str)
                or not idempotency_key.strip() or len(idempotency_key) > 200):
            raise ValueError("idempotency_key must be a non-empty string up to 200 chars")
    _src, text, codebook = _source_snapshot(project, source_id)
    from . import privacy as privacy_svc

    privacy_svc.require_ai_consent(project, source_id, require_recorded=True)
    cfg_provider = provider_svc.parse_provider_config(config)
    if cfg_provider.kind == "fake":
        raise ValueError("use the offline fake endpoint for FakeProvider")
    clean_params = provider_svc.sanitize_params(params)
    fingerprint = _consent_fingerprint(
        source_id, text, codebook, config=cfg_provider,
        prompt_name=prompt_name, prompt_template=prompt_template,
        params=clean_params)
    from . import logbook as logbook_svc
    privacy_rev_before_reserve = logbook_svc.privacy_revision(project)
    outcome, existing_id = _reserve_submission(
        project, token=consent_token, source_id=source_id,
        fingerprint=fingerprint, idempotency_key=idempotency_key)
    if outcome == "replay" and existing_id:
        return {
            "run": _public_run_dict(_run_dict(project, existing_id)),
            "suggestions": list_suggestions(project, run_id=existing_id),
        }
    provider = provider_svc.OpenAICompatibleProvider(cfg_provider)
    run_params: dict[str, Any] = dict(clean_params)
    run_params["provider"] = cfg_provider.safe_dict()
    if idempotency_key:
        run_params["idempotency_key"] = idempotency_key
    try:
        result = _execute_provider_run(
            project, source_id, provider, source_text=text, codebook=codebook,
            model=cfg_provider.model, prompt_name=prompt_name,
            prompt_template=prompt_template, params=run_params,
            created_by=created_by, upstream_error=True,
            cancel_event=cancel_event, context_params=clean_params,
            privacy_rev_start=privacy_rev_before_reserve,
        )
    except BaseException:
        _release_idempotency(project, idempotency_key, fingerprint)
        raise
    _complete_idempotency(project, idempotency_key, result["run"]["id"],
                          fingerprint, source_id)
    return result


def ground_quote(source_text: str, quote: str) -> dict[str, Any]:
    """Verbatim grounding of a suggested quote against current source text."""
    quote = quote or ""
    if not quote or not source_text:
        return {"grounded": False, "method": "exact", "start_x": 0,
                "length_x": 0, "coverage": 0.0,
                "detail": {"reason": "empty quote or source"}}
    idx = source_text.find(quote)
    if idx >= 0:
        return {"grounded": True, "method": "exact", "start_x": idx,
                "length_x": len(quote), "coverage": 1.0,
                "detail": {"occurrences": source_text.count(quote)}}
    return {"grounded": False, "method": "exact", "start_x": 0,
            "length_x": 0, "coverage": 0.0,
            "detail": {"reason": "quote not found verbatim"}}


class FakeProvider:
    """Deterministic provider for tests and UI demos (no network)."""

    name = "fake"

    def __init__(self, suggestions: list[dict[str, Any]] | None = None,
                 model: str = "fake"):
        self.suggestions = list(suggestions or [])
        self.model = model

    def suggest(self, context: dict[str, Any]) -> list[dict[str, Any]]:
        return [dict(s) for s in self.suggestions]


def _resolve_code(project: Project, item: dict[str, Any]) -> str | None:
    code_id = item.get("code_id")
    if code_id:
        code = items_svc.get(project, str(code_id))
        if code is not None and code["type"] == ItemType.CODE:
            return code["id"]
    name = item.get("code_name")
    if name:
        row = project.query_one(
            "SELECT id FROM items WHERE type = 'code' AND (name = ? OR hierarchical_name = ?) "
            "ORDER BY hierarchical_name LIMIT 1", (str(name), str(name)))
        if row is not None:
            return row["id"]
    return None


def _run_dict(project: Project, run_id: str) -> dict[str, Any]:
    row = project.query_one("SELECT * FROM ai_runs WHERE id = ?", (run_id,))
    if row is None:
        raise KeyError(f"AI run not found: {run_id}")
    d = dict(row)
    for key in ("params", "output"):
        try:
            d[key] = json.loads(d.get(key) or "{}")
        except (TypeError, ValueError):
            pass
    return d


def _public_run_dict(d: dict[str, Any]) -> dict[str, Any]:
    """Strip internal run-time markers from params before public exposure."""
    out = dict(d)
    params = out.get("params")
    if isinstance(params, dict):
        out["params"] = {
            key: value for key, value in params.items()
            if not (isinstance(key, str) and key.startswith("_qualix_"))
        }
    return out


def _suggestion_dict(project: Project, suggestion_id: str) -> dict[str, Any]:
    row = project.query_one(
        """SELECT s.*, c.name AS code_name, c.hierarchical_name AS code_path,
                  i.name AS source_name, i.hierarchical_name AS source_path,
                  u.name AS decided_by_name
           FROM ai_suggestions s
           JOIN items i ON i.id = s.source_id
           LEFT JOIN items c ON c.id = s.code_id
           LEFT JOIN users u ON u.id = s.decided_by
           WHERE s.id = ?""", (suggestion_id,))
    if row is None:
        raise KeyError(f"AI suggestion not found: {suggestion_id}")
    d = dict(row)
    check = project.query_one(
        "SELECT * FROM ai_grounding_checks WHERE suggestion_id = ? "
        "ORDER BY checked_at DESC, rowid DESC LIMIT 1", (suggestion_id,))
    if check is not None:
        gd = dict(check)
        try:
            gd["detail"] = json.loads(gd.get("detail") or "{}")
        except (TypeError, ValueError):
            pass
        d["grounding"] = gd
    return d


def get_suggestion(project: Project, suggestion_id: str) -> dict[str, Any]:
    return _suggestion_dict(project, suggestion_id)


def get_run(project: Project, run_id: str) -> dict[str, Any]:
    return _public_run_dict(_run_dict(project, run_id))


def list_runs(project: Project, *, limit: int = 100) -> list[dict[str, Any]]:
    rows = project.query(
        "SELECT * FROM ai_runs ORDER BY created_at DESC, rowid DESC LIMIT ?",
        (int(limit),))
    out = []
    for r in rows:
        d = dict(r)
        for key in ("params", "output"):
            try:
                d[key] = json.loads(d.get(key) or "{}")
            except (TypeError, ValueError):
                pass
        out.append(_public_run_dict(d))
    return out


def list_suggestions(project: Project, *, source_id: str | None = None,
                     status: str | None = None,
                     run_id: str | None = None) -> list[dict[str, Any]]:
    where: list[str] = []
    params: list[Any] = []
    if source_id:
        where.append("s.source_id = ?")
        params.append(source_id)
    if status:
        where.append("s.status = ?")
        params.append(status)
    if run_id:
        where.append("s.run_id = ?")
        params.append(run_id)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    rows = project.query(
        f"""SELECT s.id FROM ai_suggestions s{clause}
            ORDER BY s.created_at, s.start_x, s.id""", params)
    return [_suggestion_dict(project, r["id"]) for r in rows]


def get_run_detail(project: Project, run_id: str) -> dict[str, Any]:
    """Run, suggestions and internal hash-scope marker from one snapshot."""
    own_tx = not project.conn.in_transaction
    if own_tx:
        project.conn.execute("BEGIN DEFERRED")
    try:
        raw = _run_dict(project, run_id)
        params = raw.get("params")
        marker = (params.get("_qualix_prompt_hash_scope")
                  if isinstance(params, dict) else None)
        suggestions = list_suggestions(project, run_id=run_id)
        return {"run": _public_run_dict(raw), "suggestions": suggestions,
                "prompt_hash_scope_marker": marker}
    finally:
        if own_tx and project.conn.in_transaction:
            try:
                project.conn.rollback()
            except Exception:
                pass


def _prepare_suggestions(
    raw: list[Any], source_text: str,
    codebook: list[dict[str, Any]], *,
    error_cls: type[Exception],
    category_ids: set[str] | None = None,
    category_names: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Strictly validate provider output before any database write.

    Every quote must be verbatim in the source snapshot, every code must
    resolve uniquely (and agree when both code_id/code_name are present), and
    confidence must be absent or a finite number in [0, 1].  Any invalid entry
    rejects the entire batch.
    """
    def fail(message: str) -> None:
        raise error_cls(message)

    by_id = {c["id"]: c for c in codebook}
    by_name: dict[str, set[str]] = {}
    for c in codebook:
        by_name.setdefault(c["name"], set()).add(c["id"])
        by_name.setdefault(c["path"], set()).add(c["id"])
    prepared: list[dict[str, Any]] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            fail(f"suggestion #{idx} must be an object")
        quote = item.get("quote")
        if not isinstance(quote, str) or not quote:
            fail(f"suggestion #{idx} quote must be a non-empty string")
        rationale = item.get("rationale")
        if rationale is None:
            rationale = ""
        if not isinstance(rationale, str):
            fail(f"suggestion #{idx} rationale must be a string")
        confidence: float | None = None
        if "confidence" in item:
            raw_conf = item["confidence"]
            if (raw_conf is None or isinstance(raw_conf, bool)
                    or not isinstance(raw_conf, (int, float))):
                fail("confidence must be a finite number between 0 and 1")
            try:
                confidence = float(raw_conf)
            except (OverflowError, ValueError):
                fail("confidence must be a finite number between 0 and 1")
            if (confidence is None or not math.isfinite(confidence)
                    or not 0 <= confidence <= 1):
                fail("confidence must be a finite number between 0 and 1")
        ground = ground_quote(source_text, quote)
        if not ground["grounded"]:
            fail(f"suggestion #{idx} quote is not verbatim in the source")
        code_id = item.get("code_id")
        code_name = item.get("code_name")
        category_ids = category_ids or set()
        category_names = category_names or set()
        if code_id is not None:
            if isinstance(code_id, str) and code_id in category_ids:
                fail(
                    f"suggestion #{idx} references a category "
                    "(category_not_codable); choose a subcode")
            if not isinstance(code_id, str) or code_id not in by_id:
                fail(f"suggestion #{idx} references unknown code_id")
            entry = by_id[code_id]
            if code_name is not None:
                if (not isinstance(code_name, str)
                        or code_name not in {entry["name"], entry["path"]}):
                    fail(f"suggestion #{idx} code_id and code_name conflict")
            resolved: str = code_id
        elif code_name is not None:
            if not isinstance(code_name, str) or not code_name.strip():
                fail(f"suggestion #{idx} code_name must be a non-empty string")
            matches = by_name.get(code_name) or set()
            if not matches:
                if code_name in category_names:
                    fail(
                        f"suggestion #{idx} references a category "
                        "(category_not_codable); choose a subcode")
                fail(f"suggestion #{idx} references unknown code_name")
            if len(matches) > 1:
                fail(f"suggestion #{idx} code_name is ambiguous")
            resolved = next(iter(matches))
        else:
            fail(f"suggestion #{idx} must include a known code_id or code_name")
        prepared.append({
            "quote": quote,
            "rationale": rationale,
            "confidence": confidence,
            "ground": ground,
            "code_id": resolved,
        })
    return prepared


def _execute_provider_run(
    project: Project, source_id: str, prov: Any, *,
    source_text: str, codebook: list[dict[str, str]],
    model: str | None, prompt_name: str, prompt_template: str,
    params: dict[str, Any], created_by: str | None, upstream_error: bool,
    cancel_event: Any | None = None,
    context_params: dict[str, Any] | None = None,
    privacy_rev_start: Any | None = None,
) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if cancel_event is not None and cancel_event.is_set():
        raise provider_svc.ProviderCancelled("provider request was cancelled")
    from . import logbook as logbook_svc
    if privacy_rev_start is None:
        privacy_rev_start = logbook_svc.privacy_revision(project)
    original_params = copy.deepcopy(params or {})
    pname = str(getattr(prov, "name", prov.__class__.__name__.lower()))
    pmodel = model or str(getattr(prov, "model", "fake"))
    before_request: Any | None = None
    if upstream_error:
        # Real providers: re-check existence, source hash and participant
        # consent immediately before every transport attempt (withdrawal may
        # race with the preview or happen during a retry backoff).
        from . import privacy as privacy_svc

        def _before_request() -> None:
            # One short write transaction makes source existence, text hash,
            # consent and the outgoing codebook a single consistent snapshot:
            # a withdrawal on another connection cannot interleave between the
            # individual checks (it waits for this commit, then the next
            # request attempt's guard sees it).
            with project.transaction():
                fresh_row = project.query_one(
                    "SELECT s.plain_text FROM sources s JOIN items i "
                    "ON i.id = s.item_id WHERE s.item_id = ? AND i.type = 'source'",
                    (source_id,))
                if fresh_row is None:
                    raise PermissionError(
                        "source was withdrawn or deleted; nothing was sent to the provider")
                if not _ai_cfg(project).get("enabled"):
                    raise PermissionError(
                        "AI is disabled for this project; enable it explicitly first")
                if source_hash(fresh_row["plain_text"] or "") != source_hash(source_text):
                    raise ConflictError(
                        "source text changed before the provider request")
                privacy_svc.require_ai_consent(project, source_id, require_recorded=True)
                if _codebook_context(project) != codebook:
                    raise ConflictError(
                        "codebook or linked sources changed before the provider request; "
                        "preview again")
                if logbook_svc.privacy_revision(project) != privacy_rev_start:
                    raise PermissionError(
                        "privacy state changed (withdrawal or consent change) "
                        "during the provider request; preview again")

        before_request = _before_request
    context = {
        "source_id": source_id,
        "source_text": source_text,
        "prompt_name": prompt_name,
        "prompt_template": prompt_template,
        # Providers receive defensive copies: in-place mutation of codebook
        # entries or params must not affect validation, hashing or persisted
        # suggestions.
        "codebook": copy.deepcopy(codebook),
        "params": copy.deepcopy(
            context_params if context_params is not None else params) or {},
        "cancel_event": cancel_event,
        "before_request": before_request,
    }
    # Hash a defensive copy of the original outgoing context BEFORE the
    # provider sees it: a buggy/offline provider that mutates context cannot
    # silently shrink or corrupt the recorded effective-message hash.
    hash_context = {
        "source_id": source_id,
        "source_text": source_text,
        "prompt_name": prompt_name,
        "prompt_template": prompt_template,
        "codebook": copy.deepcopy(codebook),
        "params": copy.deepcopy(
            context_params if context_params is not None else params) or {},
    }
    precomputed_hash: str | None = None
    if not upstream_error:
        try:
            _messages, precomputed_hash = provider_svc.build_messages(hash_context)
        except Exception:
            precomputed_hash = None
    raw = prov.suggest(context)
    if cancel_event is not None and cancel_event.is_set():
        raise provider_svc.ProviderCancelled("provider request was cancelled")
    error_cls: type[Exception] = (
        provider_svc.ProviderResponseError if upstream_error else ValueError)
    if not isinstance(raw, list):
        raise error_cls("provider.suggest() must return a list of suggestions")
    if len(raw) > 200:
        raise error_cls("provider returned too many suggestions (> 200)")
    _category_ids: set[str] = set()
    _category_names: set[str] = set()
    try:
        for _crow in project.query(
                "SELECT id, name, hierarchical_name FROM items "
                "WHERE type = 'code' AND COALESCE(code_role, 'theme') = 'category'"):
            _category_ids.add(_crow["id"])
            _category_names.add(_crow["name"])
            _category_names.add(_crow["hierarchical_name"] or _crow["name"])
    except Exception:
        pass
    prepared = _prepare_suggestions(
        raw, source_text, codebook, error_cls=error_cls,
        category_ids=_category_ids, category_names=_category_names)
    usage = getattr(prov, "last_usage", None) or {}
    try:
        tokens_in = max(0, int(usage.get("prompt_tokens") or 0))
        tokens_out = max(0, int(usage.get("completion_tokens") or 0))
    except (TypeError, ValueError):
        tokens_in = tokens_out = 0
    if tokens_in > 10_000_000 or tokens_out > 10_000_000:
        raise error_cls("provider usage exceeds supported bounds")
    try:
        cost_usd = float(getattr(prov, "last_cost_usd", 0.0) or 0.0)
    except (TypeError, ValueError):
        cost_usd = 0.0
    if not math.isfinite(cost_usd) or cost_usd < 0:
        raise error_cls("provider cost calculation is not finite")
    if upstream_error:
        effective_prompt_hash = getattr(prov, "last_prompt_hash", None)
        hash_scope = "effective_messages" if effective_prompt_hash else None
    else:
        # Offline providers never control the recorded hash: use the
        # defensive effective-message digest computed from the original
        # context copy, regardless of any last_prompt_hash they set.
        effective_prompt_hash = precomputed_hash
        hash_scope = "effective_messages" if effective_prompt_hash else None
    if not effective_prompt_hash:
        effective_prompt_hash = prompt_hash(prompt_template or prompt_name)
        hash_scope = "template_or_name_only"
    raw_content = getattr(prov, "last_raw_content", None)
    if raw_content is not None:
        output_obj: Any = {
            "raw": raw_content,
            "suggestions": raw,
            "normalized": [
                {k: v for k, v in item.items() if k != "ground"}
                for item in prepared
            ],
            "parse_version": 1,
        }
    else:
        output_obj = raw
    stored_params = dict(original_params)
    stored_params["_qualix_prompt_hash_scope"] = hash_scope
    params_json = json.dumps(stored_params, ensure_ascii=False, allow_nan=False)
    output_json = json.dumps(output_obj, ensure_ascii=False, allow_nan=False)
    now = utcnow()
    run_id = new_id()
    created: list[str] = []
    with project.transaction():
        if cancel_event is not None and cancel_event.is_set():
            raise provider_svc.ProviderCancelled("provider request was cancelled")
        fresh = project.query_one(
            "SELECT plain_text FROM sources WHERE item_id = ?", (source_id,))
        if fresh is None:
            raise KeyError(f"source not found: {source_id}")
        if source_hash(fresh["plain_text"] or "") != source_hash(source_text):
            raise ConflictError(
                "source text changed while AI suggestions were being generated")
        # A concurrent withdrawal may scrub code descriptions or remove codes
        # while the provider call is in flight.  Never persist suggestions or
        # raw output built from an outdated codebook payload.
        if _codebook_context(project) != codebook:
            raise ConflictError(
                "codebook or linked sources changed while AI suggestions were "
                "being generated; preview again")
        if logbook_svc.privacy_revision(project) != privacy_rev_start:
            raise PermissionError(
                "privacy state changed (withdrawal or consent change) while "
                "AI suggestions were being generated; nothing was saved")
        cur = project.execute(
            """INSERT INTO ai_runs
               (id, provider, model, prompt_name, prompt_hash, params, source_id,
                source_hash, output, tokens_in, tokens_out, cost_usd, status,
                created_at, created_by)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (run_id, pname, pmodel, prompt_name, effective_prompt_hash,
             params_json, source_id, source_hash(source_text), output_json,
             tokens_in, tokens_out, cost_usd, "completed", now, created_by),
        )
        if cur.rowcount != 1:
            raise ConflictError("AI run insert did not apply; rolled back")
        for item in prepared:
            sid = new_id()
            ground = item["ground"]
            cur = project.execute(
                """INSERT INTO ai_suggestions
                   (id, run_id, source_id, code_id, start_x, length_x, quote,
                    rationale, confidence, status, grounded, source_hash,
                    created_at, updated_at, decision_note)
                   VALUES (?,?,?,?,?,?,?,?,?, 'suggested', ?, ?, ?, ?, '')""",
                (sid, run_id, source_id, item["code_id"],
                 ground["start_x"], ground["length_x"], item["quote"],
                 item["rationale"], item["confidence"],
                 1 if ground["grounded"] else 0, source_hash(source_text),
                 now, now),
            )
            if cur.rowcount != 1:
                raise ConflictError(
                    "AI suggestion insert did not apply; rolled back")
            cur = project.execute(
                """INSERT INTO ai_grounding_checks
                   (id, suggestion_id, method, matched, coverage, detail, checked_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (new_id(), sid, ground["method"],
                 1 if ground["grounded"] else 0, ground["coverage"],
                 json.dumps(ground["detail"], ensure_ascii=False), now),
            )
            if cur.rowcount != 1:
                raise ConflictError(
                    "AI grounding insert did not apply; rolled back")
            audit_svc.record_event(
                project, "ai.suggestion_created", item_id=source_id,
                detail={"run_id": run_id, "suggestion_id": sid,
                        "grounded": ground["grounded"]},
                user_id=created_by,
            )
            created.append(sid)
        if project.scalar(
                "SELECT COUNT(*) FROM ai_runs WHERE id = ?", (run_id,)) != 1:
            raise ConflictError("AI run verification failed; rolled back")
        if project.scalar(
                "SELECT COUNT(*) FROM ai_suggestions WHERE run_id = ?",
                (run_id,)) != len(created):
            raise ConflictError("AI suggestion verification failed; rolled back")
        if created:
            phs = ",".join("?" for _ in created)
            checks = int(project.scalar(
                f"SELECT COUNT(*) FROM ai_grounding_checks "
                f"WHERE suggestion_id IN ({phs})", created) or 0)
            if checks != len(created):
                raise ConflictError(
                    "AI grounding verification failed; rolled back")
        run_row = dict(project.query_one(
            "SELECT * FROM ai_runs WHERE id = ?", (run_id,)))
        sug_rows = [dict(r) for r in project.query(
            "SELECT * FROM ai_suggestions WHERE run_id = ? "
            "ORDER BY created_at, start_x, id", (run_id,))]
        check_rows: list[dict[str, Any]] = []
        if sug_rows:
            sids = [r["id"] for r in sug_rows]
            phs = ",".join("?" for _ in sids)
            check_rows = [dict(r) for r in project.query(
                f"SELECT * FROM ai_grounding_checks WHERE suggestion_id IN ({phs})",
                sids)]
        forward_ops: list[dict[str, Any]] = [
            {"op": "insert_rows", "table": "ai_runs", "rows": [run_row]},
        ]
        inverse_ops: list[dict[str, Any]] = []
        if check_rows:
            inverse_ops.append({
                "op": "delete_rows", "table": "ai_grounding_checks",
                "where": {"suggestion_id": [r["id"] for r in sug_rows]},
            })
        if sug_rows:
            forward_ops.append({
                "op": "insert_rows", "table": "ai_suggestions",
                "rows": sug_rows,
            })
            inverse_ops.append({
                "op": "delete_rows", "table": "ai_suggestions",
                "where": {"run_id": run_id},
            })
        if check_rows:
            forward_ops.append({
                "op": "insert_rows", "table": "ai_grounding_checks",
                "rows": check_rows,
            })
        inverse_ops.append({
            "op": "delete_rows", "table": "ai_runs", "where": {"id": run_id},
        })
        audit_svc.record_command(
            project, "ai.run", event_type="ai.run_completed",
            item_id=source_id, user_id=created_by,
            detail={"run_id": run_id, "provider": pname, "model": pmodel,
                    "suggestions": len(created)},
            forward={"ops": forward_ops}, inverse={"ops": inverse_ops},
        )
        project.touch()
    return {
        "run": _public_run_dict(_run_dict(project, run_id)),
        "suggestions": [_suggestion_dict(project, sid) for sid in created],
    }


def run_fake_suggestions(
    project: Project,
    source_id: str,
    *,
    suggestions: list[dict[str, Any]] | None = None,
    provider: Any | None = None,
    model: str | None = None,
    prompt_name: str = "coding",
    prompt_template: str = "",
    params: dict[str, Any] | None = None,
    created_by: str | None = None,
    cancel_event: Any | None = None,
) -> dict[str, Any]:
    """Offline FakeProvider run (real providers must use run_provider_suggestions)."""
    _check_user(project, created_by)
    if project.readonly:
        raise PermissionError("project is opened read-only")
    params = provider_svc.sanitize_params(params)
    prov = provider if provider is not None else FakeProvider(suggestions or [])
    if (provider is not None and not isinstance(provider, FakeProvider)
            and not getattr(provider, "offline_only", False)):
        raise PermissionError(
            "real/external providers must be executed through "
            "run_provider_suggestions with explicit preview consent")
    _src, text, codebook = _source_snapshot(project, source_id)
    return _execute_provider_run(
        project, source_id, prov, source_text=text, codebook=codebook,
        model=model, prompt_name=prompt_name, prompt_template=prompt_template,
        params=params, created_by=created_by, upstream_error=False,
        cancel_event=cancel_event,
    )


def _check_user(project: Project, user_id: str | None) -> None:
    if user_id and project.query_one(
            "SELECT 1 FROM users WHERE id = ?", (user_id,)) is None:
        raise ValueError(f"unknown user: {user_id}")


def _require_suggestion(project: Project, suggestion_id: str) -> dict[str, Any]:
    row = project.query_one("SELECT * FROM ai_suggestions WHERE id = ?",
                            (suggestion_id,))
    if row is None:
        raise KeyError(f"AI suggestion not found: {suggestion_id}")
    return dict(row)


def _record_ai_decision(project: Project, *, suggestion_id: str,
                        run_id: str | None, source_id: str | None,
                        code_id: str | None, decision_source: str,
                        decision: str, at: str,
                        decided_by: str | None = None) -> None:
    """Append an ordered decision record to internal project settings.

    Kept outside the mutable ``ai`` config so later autonomy config writes
    cannot drop it, and so withdrawal literal-redaction of audit details does
    not reverse human/autonomy attribution or cumulative policy caps.
    """
    if project.readonly:
        return
    settings = project.settings()
    log = settings.get("ai_decisions")
    if not isinstance(log, list):
        log = []
    log.append({
        "decision_id": new_id(),
        "suggestion_id": suggestion_id,
        "run_id": run_id,
        "source_id": source_id,
        "code_id": code_id,
        "decision_source": decision_source,
        "decision": decision,
        "at": at,
        "decided_by": decided_by,
    })
    project.update_settings(ai_decisions=log)


def confirm_suggestion(project: Project, suggestion_id: str, *,
                       user_id: str | None = None, note: str = "",
                       raise_on_stale: bool = True,
                       decision_source: str = "human",
                       _autonomy_token: object | None = None) -> dict[str, Any]:
    """Confirm a grounded, non-stale suggestion and create its coding reference.

    ``raise_on_stale=False`` lets an outer transaction commit the recorded
    stale state (used by the web layer, which then returns HTTP 409).
    """
    _check_decision_source(project, decision_source, _autonomy_token)
    _check_user(project, user_id)
    stale = False
    stale_reason: str | None = None
    result: dict[str, Any] | None = None
    with project.transaction():
        s = _require_suggestion(project, suggestion_id)
        if s["status"] != "suggested":
            if s["status"] == "stale":
                raise ConflictError(
                    "suggestion is stale: source text changed since generation")
            raise ConflictError(
                f"suggestion is {s['status']}, not suggested")
        if not s["grounded"]:
            raise ValueError("cannot confirm an ungrounded suggestion")
        text = sources_svc.get_text(project, s["source_id"])
        now = utcnow()
        if source_hash(text) != s["source_hash"]:
            stale_reason = "source text changed since generation"
            project.execute(
                "UPDATE ai_suggestions SET status = 'stale', updated_at = ?, "
                "decision_note = ? WHERE id = ?",
                (now, stale_reason, suggestion_id),
            )
            audit_svc.record_event(
                project, "ai.suggestion_stale", item_id=s["source_id"],
                detail={"suggestion_id": suggestion_id,
                        "reason": "source text changed"},
                user_id=user_id,
            )
            project.touch()
            stale = True
            result = {"suggestion": _suggestion_dict(project, suggestion_id),
                      "reference": None, "stale": True,
                      "reason": stale_reason}
        else:
            start_x = int(s["start_x"])
            length_x = int(s["length_x"])
            current = text[start_x:start_x + length_x]
            if (start_x < 0 or length_x <= 0
                    or start_x + length_x > len(text)
                    or current != s["quote"]):
                stale_reason = "grounded quote no longer matches current span"
                project.execute(
                    "UPDATE ai_suggestions SET status = 'stale', updated_at = ?, "
                    "decision_note = ? WHERE id = ?",
                    (now, stale_reason, suggestion_id),
                )
                audit_svc.record_event(
                    project, "ai.suggestion_stale", item_id=s["source_id"],
                    detail={"suggestion_id": suggestion_id,
                            "reason": "quote mismatch"},
                    user_id=user_id,
                )
                project.touch()
                stale = True
                result = {"suggestion": _suggestion_dict(project, suggestion_id),
                          "reference": None, "stale": True,
                          "reason": stale_reason}
            else:
                if not s["code_id"]:
                    raise ValueError("suggestion has no code; create a code first")
                code = items_svc.require(project, s["code_id"])
                if code["type"] != ItemType.CODE:
                    raise ValueError("suggestion code no longer exists")
                if (code.get("code_role") == "category"
                        or code.get("subtype") == "category"):
                    raise ValueError(
                        f"code_is_category: code {code['name']!r} is a "
                        "category; choose a subcode")
                token = object()
                project._ai_confirm_token = (suggestion_id, token)
                try:
                    ref = coding_svc._insert_ai_reference(
                        project, suggestion_id, created_by=user_id, note=note,
                        decided_at=now, confirm_token=token)
                finally:
                    project._ai_confirm_token = None
                ref_row = dict(project.query_one(
                    "SELECT * FROM coding_references WHERE id = ?", (ref["id"],)))
                after_sug = dict(project.query_one(
                    "SELECT * FROM ai_suggestions WHERE id = ?", (suggestion_id,)))
                audit_svc.record_command(
                    project, "ai.confirm",
                    event_type="ai.suggestion_confirmed",
                    item_id=s["source_id"], user_id=user_id,
                    detail={"suggestion_id": suggestion_id,
                            "reference_id": ref["id"],
                            "code_id": s["code_id"],
                            "from_status": s["status"],
                            "to_status": "confirmed",
                            "decided_by": user_id,
                            "decided_at": now,
                            "note": note,
                            "decision_note": note,
                            "decision_source": decision_source},
                    forward={"ops": [
                        {"op": "insert_rows", "table": "coding_references",
                         "rows": [ref_row]},
                        {"op": "restore_rows", "table": "ai_suggestions",
                         "rows": [after_sug]},
                    ]},
                    inverse={"ops": [
                        {"op": "delete_rows", "table": "coding_references",
                         "where": {"id": ref["id"]}},
                        {"op": "restore_rows", "table": "ai_suggestions",
                         "rows": [s]},
                    ]},
                )
                _record_ai_decision(
                    project, suggestion_id=suggestion_id, run_id=s["run_id"],
                    source_id=s["source_id"], code_id=s["code_id"],
                    decision_source=decision_source, decision="confirmed",
                    at=now, decided_by=user_id)
                project.touch()
                result = {"suggestion": _suggestion_dict(project, suggestion_id),
                          "reference": ref}
    if stale:
        if raise_on_stale:
            raise ConflictError(
                f"{stale_reason}; suggestion marked stale")
        assert result is not None
        return result
    assert result is not None
    return result

def reject_suggestion(project: Project, suggestion_id: str, *,
                      user_id: str | None = None, note: str = "",
                      decision_source: str = "human",
                      _autonomy_token: object | None = None) -> dict[str, Any]:
    _check_decision_source(project, decision_source, _autonomy_token)
    _check_user(project, user_id)
    with project.transaction():
        s = _require_suggestion(project, suggestion_id)
        if s["status"] not in ("suggested", "disputed"):
            raise ConflictError(f"suggestion is {s['status']}, cannot reject")
        now = utcnow()
        ref_id = s.get("coding_reference_id")
        ref_by_ptr = None
        if ref_id:
            row = project.query_one(
                "SELECT * FROM coding_references WHERE id = ?", (ref_id,))
            if row is None:
                raise ConflictError(
                    "suggestion points to a missing coding reference; "
                    "run self-check before rejecting")
            ref_by_ptr = dict(row)
            if ref_by_ptr.get("ai_suggestion_id") != suggestion_id:
                raise ConflictError(
                    "suggestion reference pointer does not match its AI link; "
                    "run self-check before rejecting")
        row = project.query_one(
            "SELECT * FROM coding_references WHERE ai_suggestion_id = ?",
            (suggestion_id,))
        ref_by_link = dict(row) if row is not None else None
        if ref_by_link is not None and s.get("coding_reference_id") != ref_by_link["id"]:
            raise ConflictError(
                "AI coding reference link is inconsistent; "
                "run self-check before rejecting")
        ref_row = ref_by_link or ref_by_ptr
        if ref_row is not None:
            project.execute(
                "DELETE FROM coding_references WHERE id = ?", (ref_row["id"],))
            project.execute(
                "UPDATE items SET modified_at = ? WHERE id IN (?, ?)",
                (now, ref_row["source_id"], ref_row["code_id"]))
        project.execute(
            """UPDATE ai_suggestions
               SET status = 'rejected', coding_reference_id = NULL,
                   updated_at = ?, decided_by = ?, decided_at = ?,
                   decision_note = ?
               WHERE id = ?""",
            (now, user_id, now, note, suggestion_id),
        )
        after = _require_suggestion(project, suggestion_id)
        fwd: list[dict[str, Any]] = []
        inv: list[dict[str, Any]] = []
        if ref_row is not None:
            fwd.append({"op": "delete_rows", "table": "coding_references",
                        "where": {"id": ref_row["id"]}})
            inv.append({"op": "insert_rows", "table": "coding_references",
                        "rows": [ref_row]})
        fwd.append({"op": "restore_rows", "table": "ai_suggestions", "rows": [after]})
        inv.append({"op": "restore_rows", "table": "ai_suggestions", "rows": [s]})
        audit_svc.record_command(
            project, "ai.reject", event_type="ai.suggestion_rejected",
            item_id=s["source_id"], user_id=user_id,
            detail={"suggestion_id": suggestion_id, "note": note,
                    "from_status": s["status"], "to_status": "rejected",
                    "decided_by": user_id, "decided_at": now,
                    "reference_id": ref_id,
                    "retracted_reference_id": ref_row["id"] if ref_row else None,
                    "decision_source": decision_source},
            forward={"ops": fwd}, inverse={"ops": inv},
        )
        _record_ai_decision(
            project, suggestion_id=suggestion_id, run_id=s["run_id"],
            source_id=s["source_id"], code_id=s["code_id"],
            decision_source=decision_source, decision="rejected", at=now,
            decided_by=user_id)
        project.touch()
    return _suggestion_dict(project, suggestion_id)

def dispute_suggestion(project: Project, suggestion_id: str, *,
                       user_id: str | None = None, note: str = "") -> dict[str, Any]:
    _check_user(project, user_id)
    with project.transaction():
        s = _require_suggestion(project, suggestion_id)
        if s["status"] not in ("suggested", "confirmed"):
            raise ConflictError(f"suggestion is {s['status']}, cannot dispute")
        now = utcnow()
        project.execute(
            """UPDATE ai_suggestions
               SET status = 'disputed', updated_at = ?, decided_by = ?,
                   decided_at = ?, decision_note = ?
               WHERE id = ?""",
            (now, user_id, now, note, suggestion_id),
        )
        after = _require_suggestion(project, suggestion_id)
        audit_svc.record_command(
            project, "ai.dispute", event_type="ai.suggestion_disputed",
            item_id=s["source_id"], user_id=user_id,
            detail={"suggestion_id": suggestion_id, "note": note,
                    "from_status": s["status"], "to_status": "disputed",
                    "decided_by": user_id, "decided_at": now,
                    "reference_id": s.get("coding_reference_id")},
            forward={"op": "restore_rows", "table": "ai_suggestions", "rows": [after]},
            inverse={"op": "restore_rows", "table": "ai_suggestions", "rows": [s]},
        )
        project.touch()
    return _suggestion_dict(project, suggestion_id)


def reconcile_after_text_edit(project: Project, source_id: str, *,
                              user_id: str | None = None) -> dict[str, Any]:
    """Re-check AI suggestions and confirmed references after a text edit.

    * Open suggestions become stale (their generated offset/hash may no longer
      match the edited text).
    * A suggestion that still owns a coding reference is re-grounded against
      the edited text.  If its span, code or verbatim quote no longer match,
      the reference is retracted and the suggestion is paused as ``stale`` for
      human review.  The original decision fields (``decided_by``,
      ``decided_at``, ``decision_note``) are preserved as confirmation history.
    """
    text = sources_svc.get_text(project, source_id)
    now = utcnow()
    stale_ids: list[str] = []
    retracted: list[str] = []
    with project.transaction():
        rows = [dict(r) for r in project.query(
            "SELECT * FROM ai_suggestions WHERE source_id = ?", (source_id,))]
        for s in rows:
            ref = project.query_one(
                "SELECT * FROM coding_references WHERE ai_suggestion_id = ?",
                (s["id"],))
            if ref is None and s.get("coding_reference_id"):
                ref = project.query_one(
                    "SELECT * FROM coding_references WHERE id = ?",
                    (s["coding_reference_id"],))
                if ref is not None and ref["ai_suggestion_id"] != s["id"]:
                    ref = None
            if ref is None and s["status"] != "confirmed":
                if s["status"] in ("suggested", "disputed"):
                    project.execute(
                        "UPDATE ai_suggestions SET status = 'stale', "
                        "updated_at = ? WHERE id = ?", (now, s["id"]))
                    audit_svc.record_event(
                        project, "ai.suggestion_stale", item_id=source_id,
                        detail={"suggestion_id": s["id"],
                                "reason": "source text changed"},
                        user_id=user_id)
                    stale_ids.append(s["id"])
                continue
            try:
                ref_start = int(ref["start_x"]) if ref is not None else 0
                ref_len = int(ref["length_x"]) if ref is not None else 0
            except (TypeError, ValueError):
                ref_start = -1
                ref_len = 0
            evidence_ok = (
                ref is not None
                and s["status"] in ("confirmed", "disputed")
                and bool(s["grounded"])
                and bool(s["quote"])
                and ref["source_id"] == s["source_id"]
                and ref["code_id"] == s["code_id"]
                and 0 <= ref_start and ref_len > 0
                and ref_start + ref_len <= len(text)
                and text[ref_start:ref_start + ref_len] == s["quote"]
            )
            if not evidence_ok and ref is not None:
                # Coarse prefix/suffix re-anchoring can mis-map both ends of an
                # edit.  If the original quote still sits intact at the
                # suggestion's last valid span, keep the evidence and re-anchor
                # the reference back to it.
                try:
                    orig_start = int(s["start_x"])
                    orig_len = int(s["length_x"])
                except (TypeError, ValueError):
                    orig_start, orig_len = -1, 0
                if (s["status"] in ("confirmed", "disputed")
                        and bool(s["grounded"]) and bool(s["quote"])
                        and ref["source_id"] == s["source_id"]
                        and ref["code_id"] == s["code_id"]
                        and 0 <= orig_start and orig_len > 0
                        and orig_start + orig_len <= len(text)
                        and text[orig_start:orig_start + orig_len] == s["quote"]):
                    if ref_start != orig_start or ref_len != orig_len:
                        project.execute(
                            "UPDATE coding_references SET start_x = ?, "
                            "length_x = ?, modified_at = ? WHERE id = ?",
                            (orig_start, orig_len, now, ref["id"]))
                        ref = project.query_one(
                            "SELECT * FROM coding_references WHERE id = ?",
                            (ref["id"],))
                        ref_start, ref_len = orig_start, orig_len
                    evidence_ok = True
            if evidence_ok:
                # The confirmed quote survived the edit (possibly re-anchored):
                # keep the suggestion's cached span aligned with the reference.
                if (int(s["start_x"]) != int(ref["start_x"])
                        or int(s["length_x"]) != int(ref["length_x"])):
                    project.execute(
                        "UPDATE ai_suggestions SET start_x = ?, length_x = ?, "
                        "updated_at = ? WHERE id = ?",
                        (int(ref["start_x"]), int(ref["length_x"]), now, s["id"]))
                continue
            if ref is not None:
                project.execute(
                    "DELETE FROM coding_references WHERE id = ?", (ref["id"],))
                project.execute(
                    "UPDATE items SET modified_at = ? WHERE id IN (?, ?)",
                    (now, ref["source_id"], ref["code_id"]))
                retracted.append(ref["id"])
            new_status = s["status"] if s["status"] == "rejected" else "stale"
            project.execute(
                "UPDATE ai_suggestions SET status = ?, coding_reference_id = NULL, "
                "updated_at = ? WHERE id = ?", (new_status, now, s["id"]))
            audit_svc.record_event(
                project, "ai.suggestion_stale", item_id=source_id,
                detail={
                    "suggestion_id": s["id"],
                    "reason": ("source text changed; confirmed evidence no "
                               "longer matches"),
                    "retracted_reference_id": ref["id"] if ref else None,
                    "quote_still_present": bool(s["quote"]) and s["quote"] in text,
                    "preserved_decision": {
                        "decided_by": s.get("decided_by"),
                        "decided_at": s.get("decided_at"),
                        "decision_note": s.get("decision_note"),
                    },
                },
                user_id=user_id)
            if new_status == "stale":
                stale_ids.append(s["id"])
    return {
        "stale": len(stale_ids),
        "stale_ids": stale_ids,
        "retracted_references": len(retracted),
        "retracted_reference_ids": retracted,
    }


def mark_stale_for_source(project: Project, source_id: str, *,
                          user_id: str | None = None) -> int:
    """Compatibility helper: reconcile suggestions after a text edit."""
    return int(reconcile_after_text_edit(
        project, source_id, user_id=user_id)["stale"])


def provider_chat_usage(project: Project, *,
                        allowed_source_ids: set[str] | None = None
                        ) -> dict[str, Any]:
    """Aggregate provider-backed chat turns for AI-use disclosures."""
    settings = project.settings()
    raw = settings.get("ai_chat_sessions") if isinstance(settings, dict) else None
    turns = 0
    by_provider: dict[tuple[str, str], dict[str, Any]] = {}
    if not isinstance(raw, list):
        return {"turns": 0, "prompt_tokens": 0, "completion_tokens": 0,
                "cost_usd": 0.0, "providers": []}
    for session in raw:
        if not isinstance(session, dict):
            continue
        for msg in session.get("messages") or []:
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                continue
            if msg.get("mode") != "provider":
                continue
            source_ids = msg.get("source_ids")
            if allowed_source_ids is not None:
                ids = source_ids if isinstance(source_ids, list) else []
                if msg.get("source_ids_redacted") is True:
                    continue
                if any(not isinstance(sid, str)
                       or sid not in allowed_source_ids for sid in ids):
                    continue
            meta = msg.get("provider")
            if not isinstance(meta, dict):
                meta = {}
            kind = meta.get("kind") if isinstance(meta.get("kind"), str) else "provider"
            model = meta.get("model") if isinstance(meta.get("model"), str) else ""
            usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
            pt = usage.get("prompt_tokens")
            ct = usage.get("completion_tokens")
            pt = pt if isinstance(pt, int) and not isinstance(pt, bool) and pt >= 0 else 0
            ct = ct if isinstance(ct, int) and not isinstance(ct, bool) and ct >= 0 else 0
            cost = meta.get("cost_usd")
            cost = float(cost) if (isinstance(cost, (int, float))
                                   and not isinstance(cost, bool)
                                   and math.isfinite(float(cost))) else 0.0
            key = (kind, model)
            entry = by_provider.setdefault(key, {
                "provider": kind, "model": model, "chat_turns": 0,
                "prompt_tokens": 0, "completion_tokens": 0,
                "cost_usd": 0.0})
            entry["chat_turns"] += 1
            entry["prompt_tokens"] += pt
            entry["completion_tokens"] += ct
            entry["cost_usd"] += cost
            turns += 1
    total_cost = round(sum(p["cost_usd"] for p in by_provider.values()), 6)
    for p in by_provider.values():
        p["cost_usd"] = round(p["cost_usd"], 6)
    providers = sorted(by_provider.values(),
                       key=lambda p: (-p["chat_turns"], p["provider"], p["model"]))
    return {
        "turns": turns,
        "prompt_tokens": sum(p["prompt_tokens"] for p in providers),
        "completion_tokens": sum(p["completion_tokens"] for p in providers),
        "cost_usd": total_cost,
        "providers": providers,
    }


def _merge_statement_providers(run_providers: list[dict[str, Any]],
                               chat_usage: dict[str, Any]
                               ) -> list[dict[str, Any]]:
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for p in run_providers:
        key = (str(p.get("provider") or ""), str(p.get("model") or ""))
        entry = merged.setdefault(key, {
            "provider": key[0], "model": key[1], "runs": 0,
            "chat_turns": 0, "prompt_tokens": 0, "completion_tokens": 0,
            "cost_usd": 0.0})
        entry["runs"] += int(p.get("runs") or 0)
        entry["prompt_tokens"] += int(p.get("prompt_tokens") or 0)
        entry["completion_tokens"] += int(p.get("completion_tokens") or 0)
        entry["cost_usd"] += float(p.get("cost_usd") or 0.0)
    for p in chat_usage.get("providers") or []:
        key = (str(p.get("provider") or ""), str(p.get("model") or ""))
        entry = merged.setdefault(key, {
            "provider": key[0], "model": key[1], "runs": 0,
            "chat_turns": 0, "prompt_tokens": 0, "completion_tokens": 0,
            "cost_usd": 0.0})
        entry["chat_turns"] += int(p.get("chat_turns") or 0)
        entry["prompt_tokens"] += int(p.get("prompt_tokens") or 0)
        entry["completion_tokens"] += int(p.get("completion_tokens") or 0)
        entry["cost_usd"] = round(
            float(entry.get("cost_usd") or 0.0) + float(p.get("cost_usd") or 0.0),
            6)
    for p in merged.values():
        p["cost_usd"] = round(float(p.get("cost_usd") or 0.0), 6)
    return sorted(
        merged.values(),
        key=lambda p: (-(p["runs"] + p["chat_turns"]), -p["runs"],
                       p["provider"], p["model"]))


def use_statement(project: Project) -> dict[str, Any]:
    """AI-use disclosure counters from one consistent read snapshot."""
    own_tx = not project.conn.in_transaction
    if own_tx:
        project.conn.execute("BEGIN DEFERRED")
    try:
        return _use_statement_inner(project)
    finally:
        if own_tx and project.conn.in_transaction:
            try:
                project.conn.rollback()
            except Exception:
                pass


def _use_statement_inner(project: Project) -> dict[str, Any]:
    """Summary data for an editable AI-use disclosure appendix."""
    status_counts = {
        "suggested": int(project.scalar(
            "SELECT COUNT(*) FROM ai_suggestions WHERE status='suggested'") or 0),
        "confirmed": int(project.scalar(
            "SELECT COUNT(*) FROM ai_suggestions WHERE status='confirmed'") or 0),
        "rejected": int(project.scalar(
            "SELECT COUNT(*) FROM ai_suggestions WHERE status='rejected'") or 0),
        "disputed": int(project.scalar(
            "SELECT COUNT(*) FROM ai_suggestions WHERE status='disputed'") or 0),
        "stale": int(project.scalar(
            "SELECT COUNT(*) FROM ai_suggestions WHERE status='stale'") or 0),
    }
    ungrounded = int(project.scalar(
        "SELECT COUNT(*) FROM ai_suggestions WHERE grounded = 0") or 0)
    runs = int(project.scalar("SELECT COUNT(*) FROM ai_runs") or 0)
    run_providers = [
        dict(r) for r in project.query(
            "SELECT provider, model, COUNT(*) AS runs, "
            "COALESCE(SUM(tokens_in), 0) AS prompt_tokens, "
            "COALESCE(SUM(tokens_out), 0) AS completion_tokens, "
            "COALESCE(SUM(cost_usd), 0) AS cost_usd FROM ai_runs "
            "GROUP BY provider, model ORDER BY runs DESC")
    ]
    chat_usage = provider_chat_usage(project)
    providers = _merge_statement_providers(run_providers, chat_usage)
    decision_counts = audit_svc.confirmed_decision_counts(project)
    from . import ai_identity as identity_svc

    draft = identity_svc.get_statement_draft(project)
    return {
        "generated_at": utcnow(),
        "runs": runs,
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
        "draft": draft,
        "narrative": draft["text"],
    }
