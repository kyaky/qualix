"""Editable, versioned Markdown prompt library (AI-02).

Three layers resolve with precedence: user > project > global > built-in.
Built-in prompts live in code; edits create versioned stored overrides in
project settings (no schema migration).
"""

from __future__ import annotations

import json

import copy
import re
from typing import Any

from ..db import ConflictError, Project, new_id, utcnow
from . import privacy_guard

SCOPES = ("global", "project", "user")
TASKS = ("general", "text", "code", "code_critic", "topic", "agent")
MAX_NAME = 200
MAX_BODY = 50_000
MAX_NOTE = 1000
_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_VAR_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")

_BUILTINS: list[dict[str, str]] = [
    {
        "key": "general",
        "name": "General assistant",
        "task": "general",
        "body": (
            "You are a careful qualitative research assistant. Answer using "
            "only the supplied material, flag uncertainty, and never invent "
            "participant quotes or sources.\n\nUser input:\n{{input}}"
        ),
    },
    {
        "key": "text",
        "name": "Text analysis",
        "task": "text",
        "body": (
            "Analyse the source text for recurring ideas, tensions and "
            "context. Distinguish observations from interpretation and quote "
            "exact passages when citing.\n\nSource:\n{{source_text}}\n\n"
            "Focus:\n{{input}}"
        ),
    },
    {
        "key": "code",
        "name": "Code suggestion",
        "task": "code",
        "body": (
            "Propose coding suggestions grounded in exact verbatim quotes "
            "from the source. Use only code ids/names from the provided "
            "codebook and explain briefly why each quote fits.\n\n"
            "Codebook:\n{{codebook}}\n\nSource:\n{{source_text}}\n\n"
            "Instructions:\n{{input}}"
        ),
    },
    {
        "key": "code_critic",
        "name": "Code Critic",
        "task": "code_critic",
        "body": (
            "Critically review existing coding decisions. Identify missing "
            "evidence, over-coding, overlapping codes and inconsistent "
            "application. Return concrete, quotable fixes.\n\n"
            "Extracts:\n{{extracts}}\n\nCodebook:\n{{codebook}}\n\n"
            "Review request:\n{{input}}"
        ),
    },
    {
        "key": "topic",
        "name": "Topic & theme explorer",
        "task": "topic",
        "body": (
            "Group evidence into candidate topics/themes with short labels, "
            "supporting exact quotes and counter-examples. Mark every theme "
            "as provisional.\n\nSource material:\n{{source_text}}\n\n"
            "Prompt:\n{{input}}"
        ),
    },
    {
        "key": "agent",
        "name": "Analysis agent",
        "task": "agent",
        "body": (
            "Plan a short, deterministic multi-step qualitative analysis. "
            "List each step, input, expected evidence and stop condition. "
            "Do not write findings without evidence.\n\nGoal:\n{{input}}\n\n"
            "Context:\n{{context}}"
        ),
    },
]


def _builtin_public(task_def: dict[str, str]) -> dict[str, Any]:
    now = utcnow()
    return {
        "id": f"builtin:{task_def['key']}",
        "key": task_def["key"],
        "name": task_def["name"],
        "task": task_def["task"],
        "scope": "global",
        "owner_id": None,
        "body": task_def["body"],
        "version": 1,
        "versions": [{
            "version": 1, "body": task_def["body"], "note": "Built-in template",
            "created_at": now, "created_by": None,
        }],
        "created_at": now,
        "created_by": None,
        "updated_at": now,
        "updated_by": None,
        "builtin": True,
    }


_BUILTIN_PUBLIC = {b["key"]: _builtin_public(b) for b in _BUILTINS}


def _default_library() -> dict[str, Any]:
    return {"global": [], "project": [], "users": {},
            "meta": {"builtin_versions": {}}}


def _clean_library(raw: Any) -> dict[str, Any]:
    lib = _default_library()
    if not isinstance(raw, dict):
        return lib
    for scope in ("global", "project"):
        items = raw.get(scope)
        if isinstance(items, list):
            lib[scope] = copy.deepcopy(items)
    users = raw.get("users")
    if isinstance(users, dict):
        for uid, items in users.items():
            if isinstance(uid, str) and isinstance(items, list):
                lib["users"][uid] = copy.deepcopy(items)
    meta = raw.get("meta")
    if isinstance(meta, dict):
        versions = meta.get("builtin_versions")
        if isinstance(versions, dict):
            clean_versions: dict[str, int] = {}
            for key, val in versions.items():
                if (isinstance(key, str)
                        and isinstance(val, int) and not isinstance(val, bool)
                        and val >= 1):
                    clean_versions[key] = val
            lib["meta"]["builtin_versions"] = clean_versions
    return lib


def _library(project: Project) -> dict[str, Any]:
    return _clean_library(project.settings().get("ai_prompts"))


def _save_library(project: Project, lib: dict[str, Any]) -> None:
    project.update_settings(ai_prompts=lib)


def _check_user(project: Project, user_id: Any) -> str | None:
    if user_id is None:
        return None
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("user_id must be a non-empty string")
    uid = user_id.strip()
    if project.query_one("SELECT 1 FROM users WHERE id = ?", (uid,)) is None:
        raise ValueError(f"user_id not found: {uid}")
    return uid


def _clean_name(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("name must be a non-empty string")
    name = value.strip()
    if len(name) > MAX_NAME:
        raise ValueError(f"name must be <= {MAX_NAME} characters")
    return name


def _clean_body(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("body must be a non-empty Markdown string")
    if len(value) > MAX_BODY:
        raise ValueError(f"body must be <= {MAX_BODY} characters")
    return value


def _clean_note(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("note must be a string")
    if len(value) > MAX_NOTE:
        raise ValueError(f"note must be <= {MAX_NOTE} characters")
    return value.strip()


def _slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")[:48]
    return slug or "prompt"


def _sanitize_record(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    pid = raw.get("id")
    key = raw.get("key")
    name = raw.get("name")
    task = raw.get("task")
    scope = raw.get("scope")
    body = raw.get("body")
    if (not isinstance(pid, str) or not pid or not isinstance(key, str)
            or not _KEY_RE.fullmatch(key) or not isinstance(name, str)
            or task not in TASKS or scope not in SCOPES
            or not isinstance(body, str)):
        return None
    version = raw.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        version = 1
    versions = raw.get("versions")
    if not isinstance(versions, list) or not versions:
        versions = [{
            "version": version, "body": body, "note": "",
            "created_at": raw.get("created_at") or "",
            "created_by": raw.get("created_by"),
        }]
    return {
        "id": pid, "key": key, "name": name[:MAX_NAME], "task": task,
        "scope": scope, "owner_id": raw.get("owner_id")
        if isinstance(raw.get("owner_id"), str) else None,
        "body": body[:MAX_BODY], "version": version,
        "versions": copy.deepcopy(versions[-50:]),
        "created_at": raw.get("created_at") if isinstance(
            raw.get("created_at"), str) else "",
        "created_by": raw.get("created_by") if isinstance(
            raw.get("created_by"), str) else None,
        "updated_at": raw.get("updated_at") if isinstance(
            raw.get("updated_at"), str) else "",
        "updated_by": raw.get("updated_by") if isinstance(
            raw.get("updated_by"), str) else None,
        "builtin": False,
    }


def _scope_list(lib: dict[str, Any], scope: str, owner_id: str | None,
                *, create: bool = False) -> list[dict[str, Any]]:
    if scope == "user":
        if owner_id is None:
            return []
        users = lib.setdefault("users", {}) if create else lib.get("users", {})
        if create:
            items = users.setdefault(owner_id, [])
        else:
            items = users.get(owner_id, [])
        return items if isinstance(items, list) else []
    if scope in ("global", "project"):
        if create:
            items = lib.setdefault(scope, [])
        else:
            items = lib.get(scope, [])
        return items if isinstance(items, list) else []
    return []


def _iter_records(lib: dict[str, Any]):
    for scope in ("global", "project"):
        for raw in lib.get(scope) or []:
            rec = _sanitize_record(raw)
            if rec is not None:
                yield rec, lib[scope], raw
    users = lib.get("users") or {}
    for uid, items in users.items():
        if not isinstance(items, list):
            continue
        for raw in items:
            rec = _sanitize_record(raw)
            if rec is not None:
                yield rec, items, raw


def list_prompts(project: Project, *, user_id: str | None = None,
                 task: str | None = None, scope: str | None = None,
                 include_builtin: bool = True) -> list[dict[str, Any]]:
    if task is not None and task not in TASKS:
        raise ValueError("task must be one of: " + ", ".join(TASKS))
    if scope is not None and scope not in SCOPES:
        raise ValueError("scope must be one of: " + ", ".join(SCOPES))
    uid = _check_user(project, user_id)
    effective: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    if include_builtin:
        for key, rec in _BUILTIN_PUBLIC.items():
            effective[key] = copy.deepcopy(rec)
            order.append(key)
    lib = _library(project)
    layers = [("global", None), ("project", None)]
    if uid:
        layers.append(("user", uid))
    for layer_scope, owner in layers:
        for rec, _lst, _raw in _iter_records(lib):
            if rec["scope"] != layer_scope or rec.get("owner_id") != owner:
                continue
            if rec["key"] not in effective:
                order.append(rec["key"])
            effective[rec["key"]] = rec
    out = []
    for key in order:
        rec = effective[key]
        if task is not None and rec["task"] != task:
            continue
        if scope is not None and rec["scope"] != scope:
            continue
        public = {k: v for k, v in rec.items() if k != "versions"}
        public["version_count"] = len(rec.get("versions") or [])
        out.append(public)
    return out


def get_prompt(project: Project, prompt_id: str, *,
               user_id: str | None = None) -> dict[str, Any]:
    if not isinstance(prompt_id, str) or not prompt_id:
        raise ValueError("prompt_id must be a non-empty string")
    if prompt_id.startswith("builtin:"):
        key = prompt_id.split(":", 1)[1]
        lib = _library(project)
        for rec, _lst, _raw in _iter_records(lib):
            if rec["id"] == prompt_id and rec["scope"] == "global":
                return copy.deepcopy(rec)
        builtin = _BUILTIN_PUBLIC.get(key)
        if builtin is None:
            raise KeyError(f"prompt not found: {prompt_id}")
        return copy.deepcopy(builtin)
    lib = _library(project)
    for rec, _lst, _raw in _iter_records(lib):
        if rec["id"] == prompt_id:
            if rec["scope"] == "user" and (
                    user_id is None or rec.get("owner_id") != user_id):
                raise KeyError(f"prompt not found: {prompt_id}")
            return copy.deepcopy(rec)
    raise KeyError(f"prompt not found: {prompt_id}")


def _validate_scope_owner(project: Project, scope: Any, owner_id: Any,
                          actor: str | None) -> tuple[str, str | None]:
    if scope not in SCOPES:
        raise ValueError("scope must be one of: " + ", ".join(SCOPES))
    if scope == "user":
        uid = _check_user(project, owner_id if owner_id is not None else actor)
        if uid is None:
            raise ValueError("user-scoped prompts require owner_id/user_id")
        return scope, uid
    if owner_id is not None:
        raise ValueError("owner_id is only valid for user-scoped prompts")
    return scope, None


def create_prompt(project: Project, *, name: Any, task: Any, body: Any,
                  scope: Any = "project", key: Any = None,
                  owner_id: Any = None, note: Any = "",
                  user_id: Any = None,
                  expected_privacy_revision: Any = None,
                  draft_started_at: Any = None) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    actor = _check_user(project, user_id)
    clean_name = _clean_name(name)
    if task not in TASKS:
        raise ValueError("task must be one of: " + ", ".join(TASKS))
    clean_body = _clean_body(body)
    clean_note = _clean_note(note)
    clean_scope, clean_owner = _validate_scope_owner(
        project, scope, owner_id, actor)
    if key is None:
        clean_key = _slug(clean_name)
        if clean_key in {b["key"] for b in _BUILTINS}:
            clean_key = f"{clean_key}_custom"
    else:
        if not isinstance(key, str) or not _KEY_RE.fullmatch(key.strip()):
            raise ValueError("key must match lowercase letters, digits, '_' or '-'")
        clean_key = key.strip()
    now = utcnow()
    privacy_guard.finalize_privacy_cutoff(project)
    privacy_guard.check_privacy(
        project, expected_privacy_revision, draft_started_at,
        subject="prompt draft")
    record = {
        "id": new_id(), "key": clean_key, "name": clean_name, "task": task,
        "scope": clean_scope, "owner_id": clean_owner, "body": clean_body,
        "version": 1,
        "versions": [{
            "version": 1, "body": clean_body, "note": clean_note,
            "created_at": now, "created_by": actor,
        }],
        "created_at": now, "created_by": actor, "updated_at": now,
        "updated_by": actor, "builtin": False,
    }
    with project.transaction():
        privacy_guard.check_privacy(
            project, expected_privacy_revision, draft_started_at,
            subject="prompt draft")
        lib = _library(project)
        items = _scope_list(lib, clean_scope, clean_owner, create=True)
        for rec, _lst, _raw in _iter_records(lib):
            if (rec["scope"] == clean_scope
                    and rec.get("owner_id") == clean_owner
                    and rec["key"] == clean_key):
                raise ValueError(
                    f"prompt key already exists in scope: {clean_key}")
        items.append(record)
        _save_library(project, lib)
        from . import audit as audit_svc

        audit_svc.record_event(
            project, "prompt.created", item_id=record["id"], user_id=actor,
            detail={"prompt_id": record["id"], "task": task,
                    "scope": clean_scope, "version": 1})
    return get_prompt(
        project, record["id"],
        user_id=clean_owner if clean_scope == "user" else actor)


def _find_stored(project: Project, prompt_id: str
                 ) -> tuple[dict[str, Any], list[Any], dict[str, Any], dict[str, Any]]:
    lib = _library(project)
    for rec, items, raw in _iter_records(lib):
        if rec["id"] == prompt_id:
            return rec, items, lib, raw
    return {}, [], lib, {}


def update_prompt(project: Project, prompt_id: str, *, name: Any = None,
                  body: Any = None, note: Any = "", user_id: Any = None,
                  expected_version: Any = None,
                  expected_privacy_revision: Any = None,
                  draft_started_at: Any = None) -> dict[str, Any]:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if not isinstance(prompt_id, str) or not prompt_id:
        raise ValueError("prompt_id must be a non-empty string")
    if name is None and body is None:
        raise ValueError("at least one of name or body is required")
    actor = _check_user(project, user_id)
    if expected_version is not None and (
            isinstance(expected_version, bool)
            or not isinstance(expected_version, int) or expected_version < 0):
        raise ValueError("expected_version must be a non-negative integer")
    clean_note = _clean_note(note)
    privacy_guard.finalize_privacy_cutoff(project)
    privacy_guard.check_privacy(
        project, expected_privacy_revision, draft_started_at,
        subject="prompt draft")
    with project.transaction():
        privacy_guard.check_privacy(
            project, expected_privacy_revision, draft_started_at,
            subject="prompt draft")
        rec, items, lib, raw = _find_stored(project, prompt_id)
        if not rec:
            if prompt_id.startswith("builtin:"):
                key = prompt_id.split(":", 1)[1]
                builtin = _BUILTIN_PUBLIC.get(key)
                if builtin is None:
                    raise KeyError(f"prompt not found: {prompt_id}")
                if expected_version is not None and expected_version != builtin["version"]:
                    raise ConflictError("prompt version mismatch; reload and retry")
                new_name = builtin["name"] if name is None else _clean_name(name)
                new_body = builtin["body"] if body is None else _clean_body(body)
                if new_body == builtin["body"] and new_name == builtin["name"]:
                    return builtin
                now = utcnow()
                meta = lib.setdefault("meta", {})
                if not isinstance(meta, dict):
                    meta = {}
                    lib["meta"] = meta
                counters = meta.get("builtin_versions")
                if not isinstance(counters, dict):
                    counters = {}
                    meta["builtin_versions"] = counters
                prev_last = counters.get(prompt_id)
                if (isinstance(prev_last, bool)
                        or not isinstance(prev_last, int)
                        or prev_last < builtin["version"]):
                    prev_last = builtin["version"]
                # Recover the true highwater from any stored override/version
                # history and from prior prompt.* audit events, so a
                # pre-hardening override (v3 with counter still at 2) cannot
                # be recreated at an already-used revision.
                for rec, _lst, _raw in _iter_records(lib):
                    if rec.get("id") == prompt_id:
                        prev_last = max(prev_last, rec.get("version") or 1)
                        for ver in rec.get("versions") or []:
                            if isinstance(ver, dict) and isinstance(
                                    ver.get("version"), int) and not isinstance(
                                    ver.get("version"), bool):
                                prev_last = max(prev_last, ver["version"])
                try:
                    audit_rows = project.query(
                        "SELECT detail FROM event_log WHERE item_id = ? "
                        "AND event_type IN ('prompt.updated', 'prompt.created')",
                        (prompt_id,))
                except Exception:
                    audit_rows = []
                for arow in audit_rows:
                    try:
                        adetail = json.loads(arow["detail"] or "{}")
                    except (TypeError, ValueError):
                        continue
                    av = adetail.get("version") if isinstance(adetail, dict) else None
                    if isinstance(av, int) and not isinstance(av, bool):
                        prev_last = max(prev_last, av)
                new_version = prev_last + 1
                counters[prompt_id] = new_version
                override = {
                    **copy.deepcopy(builtin), "name": new_name,
                    "body": new_body, "version": new_version,
                    "versions": copy.deepcopy(builtin["versions"]) + [{
                        "version": new_version, "body": new_body,
                        "note": clean_note, "created_at": now,
                        "created_by": actor,
                    }],
                    "updated_at": now, "updated_by": actor,
                    "builtin": False, "created_by": actor,
                }
                lib["global"] = lib.get("global") or []
                lib["global"].append(override)
                _save_library(project, lib)
                from . import audit as audit_svc

                audit_svc.record_event(
                    project, "prompt.updated", item_id=override["id"],
                    user_id=actor,
                    detail={"prompt_id": override["id"],
                            "version": override["version"],
                            "override": True})
                return get_prompt(project, override["id"])
            raise KeyError(f"prompt not found: {prompt_id}")
        if rec["scope"] == "user" and (actor is None
                                       or rec.get("owner_id") != actor):
            raise PermissionError("user-scoped prompt requires its owner")
        if expected_version is not None and rec["version"] != expected_version:
            raise ConflictError("prompt version mismatch; reload and retry")
        new_name = rec["name"] if name is None else _clean_name(name)
        new_body = rec["body"] if body is None else _clean_body(body)
        now = utcnow()
        body_changed = new_body != rec["body"]
        name_changed = new_name != rec["name"]
        updated_raw = copy.deepcopy(raw)
        updated_raw["name"] = new_name
        updated_raw["body"] = new_body
        updated_raw["updated_at"] = now
        updated_raw["updated_by"] = actor
        if body_changed or name_changed:
            # Any edit advances the revision so a stale editor holding the
            # previous version cannot silently restore an old name or body.
            new_version = rec["version"] + 1
            versions = copy.deepcopy(rec.get("versions") or [])
            versions.append({
                "version": new_version, "body": new_body, "note": clean_note,
                "created_at": now, "created_by": actor,
            })
            updated_raw["version"] = new_version
            updated_raw["versions"] = versions[-50:]
            if isinstance(rec.get("id"), str) and rec["id"].startswith("builtin:"):
                meta = lib.setdefault("meta", {})
                if not isinstance(meta, dict):
                    meta = {}
                    lib["meta"] = meta
                counters = meta.get("builtin_versions")
                if not isinstance(counters, dict):
                    counters = {}
                    meta["builtin_versions"] = counters
                prev_last = counters.get(rec["id"])
                if (isinstance(prev_last, bool)
                        or not isinstance(prev_last, int)
                        or prev_last < new_version):
                    counters[rec["id"]] = new_version
        replaced = False
        for idx, raw_item in enumerate(items):
            if isinstance(raw_item, dict) and raw_item.get("id") == prompt_id:
                items[idx] = updated_raw
                replaced = True
                break
        if not replaced:
            raise KeyError(f"prompt not found: {prompt_id}")
        _save_library(project, lib)
        from . import audit as audit_svc

        audit_svc.record_event(
            project, "prompt.updated", item_id=prompt_id, user_id=actor,
            detail={"prompt_id": prompt_id,
                    "version": updated_raw["version"],
                    "body_changed": body_changed})
        owner = rec.get("owner_id") if rec["scope"] == "user" else actor
    return get_prompt(project, prompt_id, user_id=owner)


def delete_prompt(project: Project, prompt_id: str, *,
                  user_id: Any = None, restore: bool = False) -> bool:
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if not isinstance(prompt_id, str) or not prompt_id:
        raise ValueError("prompt_id must be a non-empty string")
    actor = _check_user(project, user_id)
    with project.transaction():
        rec, items, lib, raw = _find_stored(project, prompt_id)
        if not rec:
            if prompt_id.startswith("builtin:") and prompt_id.split(":", 1)[1] in _BUILTIN_PUBLIC:
                raise ValueError("built-in prompt cannot be deleted; override it instead")
            raise KeyError(f"prompt not found: {prompt_id}")
        if rec["scope"] == "user" and (actor is None
                                       or rec.get("owner_id") != actor):
            raise PermissionError("user-scoped prompt requires its owner")
        if isinstance(rec.get("id"), str) and rec["id"].startswith("builtin:"):
            max_ver = rec.get("version") if isinstance(
                rec.get("version"), int) and not isinstance(
                rec.get("version"), bool) else 1
            for ver in rec.get("versions") or []:
                if isinstance(ver, dict) and isinstance(
                        ver.get("version"), int) and not isinstance(
                        ver.get("version"), bool):
                    max_ver = max(max_ver, ver["version"])
            meta = lib.setdefault("meta", {})
            if not isinstance(meta, dict):
                meta = {}
                lib["meta"] = meta
            counters = meta.get("builtin_versions")
            if not isinstance(counters, dict):
                counters = {}
                meta["builtin_versions"] = counters
            prev = counters.get(rec["id"])
            if (isinstance(prev, bool) or not isinstance(prev, int)
                    or prev < max_ver):
                counters[rec["id"]] = max_ver
        for scope in ("global", "project"):
            lib[scope] = [item for item in (lib.get(scope) or [])
                          if not (isinstance(item, dict)
                                  and item.get("id") == prompt_id)]
        users = lib.get("users") or {}
        for uid, user_items in list(users.items()):
            if isinstance(user_items, list):
                users[uid] = [item for item in user_items
                              if not (isinstance(item, dict)
                                      and item.get("id") == prompt_id)]
        _save_library(project, lib)
        from . import audit as audit_svc

        audit_svc.record_event(
            project, "prompt.deleted", item_id=prompt_id, user_id=actor,
            detail={"prompt_id": prompt_id, "scope": rec["scope"]})
    return True


def render_prompt(project: Project, prompt_id: str, *,
                  variables: Any = None, user_id: str | None = None
                  ) -> dict[str, Any]:
    prompt = get_prompt(project, prompt_id, user_id=user_id)
    if variables is None:
        variables = {}
    if not isinstance(variables, dict):
        raise ValueError("variables must be an object")
    template_vars = set(_VAR_RE.findall(prompt["body"]))
    clean_vars: dict[str, str] = {}
    for key, value in variables.items():
        if not isinstance(key, str) or not re.fullmatch(
                r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError("variable names must be identifiers")
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise ValueError(f"variable {key} must be a string or number")
        text = str(value)
        if key in template_vars and len(text) > 100_000:
            raise ValueError(f"variable {key} is too large")
        clean_vars[key] = text

    def repl(match: re.Match[str]) -> str:
        name = match.group(1)
        return clean_vars.get(name, match.group(0))

    rendered = _VAR_RE.sub(repl, prompt["body"])
    return {
        "prompt": prompt,
        "rendered": rendered,
        "variables": sorted(clean_vars.keys()),
        "unresolved_variables": sorted(template_vars - set(clean_vars)),
    }
