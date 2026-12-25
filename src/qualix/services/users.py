"""Profiles, active-user resolution and user groups (v5 identity slice)."""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

from ..constants import AICoder
from ..db import ConflictError, Project, new_id, utcnow
from . import audit as audit_svc

DEFAULT_USER_ID = "00000000-0000-0000-0000-000000000001"
SYSTEM_ACTOR = "system"
ROLES = ("owner", "editor", "viewer")
LOCALES = ("", "en", "zh-CN")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class UserNotFoundError(ValueError):
    """Requested user/group reference does not exist."""


def _require_writable(project: Project) -> None:
    if project.readonly:
        raise PermissionError("project is opened read-only")


def _validate_actor(project: Project, actor_id: Any) -> str | None:
    if actor_id is None:
        return resolve_actor(project)
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("actor_id must be a non-empty string or null")
    return resolve_actor(project, actor_id.strip())


def _clean_name(value: Any, *, kind: str = "user") -> str:
    if not isinstance(value, str):
        raise ValueError(f"{kind} name must be a string")
    name = unicodedata.normalize("NFC", value).strip()
    if not name:
        raise ValueError(f"{kind} name must not be empty")
    if _CONTROL_RE.search(name):
        raise ValueError(f"{kind} name must not contain control characters")
    if len(name) > 200:
        raise ValueError(f"{kind} name must be <= 200 characters")
    return name


def _derive_initials(name: str) -> str:
    if not name:
        return "?"
    first = name.strip()[0]
    if ord(first) > 127:
        return first.upper()[:8]
    words = [w for w in re.split(r"\s+", name.strip()) if w]
    if len(words) >= 2:
        return (words[0][0] + words[1][0]).upper()
    return name.strip()[:2].upper()


def _clean_initials(value: Any, name: str) -> str:
    if value is None:
        value = _derive_initials(name)
    if not isinstance(value, str):
        raise ValueError("initials must be a string")
    initials = unicodedata.normalize("NFC", value).strip()
    if not initials:
        raise ValueError("initials must not be empty")
    if _CONTROL_RE.search(initials):
        raise ValueError("initials must not contain control characters")
    if len(initials) > 8:
        raise ValueError("initials must be <= 8 characters")
    return initials


def _clean_color(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) \
            or value < 0 or value > 0xFFFFFFFF:
        raise ValueError("color_argb must be an integer 0..4294967295")
    return value


def _clean_role(value: Any) -> str:
    if not isinstance(value, str) or value not in ROLES:
        raise ValueError("role must be one of: " + ", ".join(ROLES))
    return value


def _clean_locale(value: Any) -> str:
    if not isinstance(value, str) or value not in LOCALES:
        raise ValueError("locale must be one of: " + ", ".join(
            repr(v) for v in LOCALES))
    return value


def _clean_account_name(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("account_name must be a string or null")
    value = value.strip()
    if len(value) > 200:
        raise ValueError("account_name must be <= 200 characters")
    if _CONTROL_RE.search(value):
        raise ValueError("account_name must not contain control characters")
    return value or None


def _color_hex(value: int | None) -> str | None:
    if value is None:
        return None
    return f"#{int(value) & 0xFFFFFF:06X}"


def _user_dict(project: Project, row: Any, *,
               counts: dict[str, int] | None = None) -> dict[str, Any]:
    d = dict(row)
    d["color_hex"] = _color_hex(d.get("color_argb"))
    d["active"] = bool(not int(d.get("disabled") or 0)
                       and d.get("merged_into_id") is None)
    d["role"] = d.get("role") or "editor"
    d["locale"] = d.get("locale") or ""
    if counts is not None:
        d["counts"] = counts
    return d


def _all_user_rows(project: Project) -> list[dict[str, Any]]:
    return [dict(r) for r in project.query(
        "SELECT * FROM users ORDER BY created_at, id")]


def effective_alias_map(project: Project) -> dict[str, str]:
    rows = {r["id"]: r["merged_into_id"] for r in project.query(
        "SELECT id, merged_into_id FROM users")}
    out: dict[str, str] = {}
    for uid in rows:
        cur = uid
        seen = {uid}
        while rows.get(cur):
            nxt = rows[cur]
            if nxt in seen:
                break
            seen.add(nxt)
            cur = nxt
        if cur != uid:
            out[uid] = cur
    return out


def canonical_user_id(project: Project, user_id: str | None) -> str | None:
    if not isinstance(user_id, str) or not user_id:
        return None
    row = project.query_one("SELECT id FROM users WHERE id = ?", (user_id,))
    if row is None:
        return None
    alias = effective_alias_map(project)
    return alias.get(user_id, user_id)


def _count_by(project: Project, table: str, column: str) -> dict[str, int]:
    try:
        rows = project.query(
            f"SELECT {column} AS uid, COUNT(*) AS n FROM {table} "
            f"WHERE {column} IS NOT NULL GROUP BY {column}")
    except Exception:
        return {}
    return {r["uid"]: int(r["n"]) for r in rows}


def _canonical_counts(project: Project) -> dict[str, dict[str, int]]:
    alias = effective_alias_map(project)
    sources = {
        "coding_references": _count_by(project, "coding_references", "created_by"),
        "annotations": _count_by(project, "annotations", "created_by"),
        "items": _count_by(project, "items", "created_by"),
        "events": _count_by(project, "event_log", "user_id"),
        "decisions": _count_by(project, "ai_suggestions", "decided_by"),
    }
    out: dict[str, dict[str, int]] = {}
    for key, mapping in sources.items():
        merged: dict[str, int] = {}
        for uid, n in mapping.items():
            target = alias.get(uid, uid)
            merged[target] = merged.get(target, 0) + int(n)
        out[key] = merged
    return out


def list_users(project: Project, *, include_disabled: bool = False,
               include_merged: bool = False) -> list[dict[str, Any]]:
    alias = effective_alias_map(project)
    counts = _canonical_counts(project)
    out: list[dict[str, Any]] = []
    for row in _all_user_rows(project):
        if row["id"] == AICoder.ID:
            continue
        d = _user_dict(project, row)
        is_merged = row["id"] in alias or row.get("merged_into_id") is not None
        if is_merged and not include_merged:
            continue
        if int(row.get("disabled") or 0) and not include_disabled \
                and not is_merged:
            continue
        d["counts"] = {k: v.get(row["id"], 0) for k, v in counts.items()}
        out.append(d)
    return out


def get_user(project: Project, user_id: str) -> dict[str, Any] | None:
    if not isinstance(user_id, str) or not user_id:
        return None
    row = project.query_one("SELECT * FROM users WHERE id = ?", (user_id,))
    if row is None:
        return None
    counts = _canonical_counts(project)
    return _user_dict(project, row,
                      counts={k: v.get(row["id"], 0) for k, v in counts.items()})


def active_user(project: Project) -> dict[str, Any] | None:
    settings = project.settings()
    identity = settings.get("identity") if isinstance(settings, dict) else None
    active_id = identity.get("active_user_id") if isinstance(identity, dict) else None
    if isinstance(active_id, str) and active_id:
        canon = canonical_user_id(project, active_id)
        if canon:
            row = project.query_one(
                "SELECT * FROM users WHERE id = ? AND disabled = 0 "
                "AND merged_into_id IS NULL AND id != ?",
                (canon, AICoder.ID))
            if row is not None:
                return _user_dict(project, row)
    row = project.query_one(
        "SELECT * FROM users WHERE disabled = 0 AND merged_into_id IS NULL "
        "AND id != ? ORDER BY created_at, id LIMIT 1", (AICoder.ID,))
    return _user_dict(project, row) if row is not None else None


def resolve_user_ref(project: Project, ref: str, *,
                     follow_merged: bool = True,
                     allow_disabled: bool = False) -> dict[str, Any]:
    if not isinstance(ref, str) or not ref.strip():
        raise UserNotFoundError("user reference must be a non-empty string")
    raw = ref.strip()
    all_rows = [dict(r) for r in project.query(
        "SELECT * FROM users ORDER BY created_at, id")]
    if raw.casefold() in ("me", "active"):
        if not follow_merged:
            clash = [r for r in all_rows
                     if r["id"] != AICoder.ID and (
                         (r["name"] or "").casefold() == raw.casefold()
                         or (r["initials"] or "").casefold() == raw.casefold())]
            if clash:
                raise ValueError(
                    f"user reference is ambiguous: {raw!r} matches both the "
                    "active-user alias and a profile name/initials")
        user = active_user(project)
        if user is None:
            raise UserNotFoundError("no active user")
        return user
    row = next((r for r in all_rows if r["id"] == raw), None)
    if row is None:
        name_matches = [
            r for r in all_rows
            if (r["name"] or "").casefold() == raw.casefold()]
        if name_matches:
            if len(name_matches) == 1:
                row = name_matches[0]
            else:
                active_canon = [
                    r for r in name_matches
                    if r["merged_into_id"] is None
                    and not int(r["disabled"] or 0)]
                if len(active_canon) == 1:
                    row = active_canon[0]
                else:
                    names = ", ".join(r["name"] for r in name_matches)
                    raise ValueError(f"user reference is ambiguous: {names}")
        else:
            init_matches = [
                r for r in all_rows
                if r["merged_into_id"] is None
                and (r["initials"] or "").casefold() == raw.casefold()]
            if len(init_matches) == 1:
                row = init_matches[0]
            elif len(init_matches) > 1:
                names = ", ".join(r["name"] for r in init_matches)
                raise ValueError(f"user reference is ambiguous: {names}")
    if row is None:
        raise UserNotFoundError(f"user not found: {raw}")
    uid = row["id"]
    if uid == AICoder.ID:
        raise ValueError(
            "reserved AI coder profile cannot be used as a human user")
    alias = effective_alias_map(project)
    if not follow_merged and (uid in alias
                              or row["merged_into_id"] is not None):
        raise ConflictError(
            f"user {row['name']} is merged into another profile")
    if uid in alias:
        uid = alias[uid]
        row = next((r for r in all_rows if r["id"] == uid), None)
        if row is None:
            raise UserNotFoundError(f"user not found: {raw}")
    d = _user_dict(project, row)
    if int(d.get("disabled") or 0) and not allow_disabled:
        raise ValueError(f"user {d['name']} is disabled")
    return d


def resolve_actor(project: Project, explicit: str | None = None, *,
                  allow_disabled: bool = False) -> str | None:
    if explicit is not None:
        if allow_disabled:
            row = project.query_one("SELECT * FROM users WHERE id = ?", (explicit,))
            if row is None:
                row = project.query_one(
                    "SELECT * FROM users WHERE name = ? COLLATE NOCASE "
                    "AND merged_into_id IS NULL LIMIT 1", (explicit,))
            if row is None:
                raise UserNotFoundError(f"user not found: {explicit}")
            return canonical_user_id(project, row["id"]) or row["id"]
        return resolve_user_ref(project, explicit)["id"]
    user = active_user(project)
    return user["id"] if user is not None else None


def set_active_user(project: Project, ref: str, *,
                    actor_id: str | None = None) -> dict[str, Any]:
    _require_writable(project)
    actor = _validate_actor(project, actor_id)
    target = resolve_user_ref(project, ref)
    if target["id"] == AICoder.ID:
        raise ConflictError("reserved AI coder profile cannot be active human user")
    settings = project.settings()
    identity = settings.get("identity") if isinstance(settings, dict) else None
    if not isinstance(identity, dict):
        identity = {}
    previous = identity.get("active_user_id")
    if previous == target["id"]:
        project.actor_id = target["id"]
        project.actor_role = target["role"]
        return target
    with project.transaction():
        identity = dict(identity)
        identity["active_user_id"] = target["id"]
        project.update_settings(identity=identity)
        audit_svc.record_event(
            project, "identity.active_user_changed", user_id=actor,
            detail={"from": previous, "to": target["id"]})
    project.actor_id = target["id"]
    project.actor_role = target["role"]
    return target


def create_user(project: Project, name: str, initials: str | None = None, *,
                color_argb: int | None = None, role: str = "editor",
                locale: str = "", account_name: str | None = None,
                actor_id: str | None = None) -> dict[str, Any]:
    _require_writable(project)
    clean_name = _clean_name(name)
    clean_initials = _clean_initials(initials, clean_name)
    color = _clean_color(color_argb)
    clean_role = _clean_role(role)
    clean_locale = _clean_locale(locale)
    clean_account = _clean_account_name(account_name)
    actor = _validate_actor(project, actor_id)
    rows = _all_user_rows(project)
    if not rows:
        clean_role = "owner"
    for existing in rows:
        if existing.get("merged_into_id") is not None:
            continue
        if (existing["name"] or "").casefold() == clean_name.casefold() \
                and (existing["initials"] or "").casefold() == clean_initials.casefold():
            raise ConflictError(
                f"user already exists: {clean_name} ({clean_initials})")
    uid = new_id()
    if uid == AICoder.ID:
        uid = new_id()
    now = utcnow()
    row = {
        "id": uid, "name": clean_name, "initials": clean_initials,
        "account_name": clean_account, "color_argb": color,
        "role": clean_role, "locale": clean_locale, "disabled": 0,
        "merged_into_id": None, "created_at": now,
    }
    with project.transaction():
        project.execute(
            """INSERT INTO users(id, name, initials, account_name, color_argb,
                   role, locale, disabled, merged_into_id, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (uid, clean_name, clean_initials, clean_account, color,
             clean_role, clean_locale, 0, None, now))
        project.touch()
        audit_svc.record_command(
            project, "user.created", event_type="user.created", item_id=uid,
            user_id=actor, detail={"user_id": uid, "name": clean_name,
                                   "role": clean_role},
            forward={"op": "insert_rows", "table": "users", "rows": [row]},
            inverse={"op": "delete_rows", "table": "users",
                     "where": {"id": uid}},
        )
    return get_user(project, uid) or _user_dict(project, row)


def _require_user(project: Project, user_id: str) -> dict[str, Any]:
    if user_id == AICoder.ID:
        raise ConflictError("reserved AI coder profile cannot be modified")
    if not isinstance(user_id, str) or not user_id:
        raise UserNotFoundError("user_id must be a non-empty string")
    row = project.query_one("SELECT * FROM users WHERE id = ?", (user_id,))
    if row is None:
        raise UserNotFoundError(f"user not found: {user_id}")
    return dict(row)


def _active_owners(project: Project, *, excluding: str | None = None) -> list[dict[str, Any]]:
    rows = [dict(r) for r in project.query(
        "SELECT * FROM users WHERE role = 'owner' AND disabled = 0 "
        "AND merged_into_id IS NULL AND id != ? ORDER BY created_at, id",
        (AICoder.ID,))]
    return [r for r in rows if r["id"] != excluding]


def update_user(project: Project, user_id: str, *, name: Any = None,
                initials: Any = None, color_argb: Any = None,
                role: Any = None, locale: Any = None,
                account_name: Any = None,
                actor_id: str | None = None) -> dict[str, Any]:
    _require_writable(project)
    if user_id == AICoder.ID:
        raise ConflictError("reserved AI coder profile cannot be modified")
    if all(v is None for v in (name, initials, color_argb, role, locale,
                               account_name)):
        raise ValueError("at least one field must be provided")
    actor = _validate_actor(project, actor_id)
    before = _require_user(project, user_id)
    updates: dict[str, Any] = {}
    if name is not None:
        updates["name"] = _clean_name(name)
    if initials is not None:
        updates["initials"] = _clean_initials(
            initials, updates.get("name", before["name"]))
    if color_argb is not None:
        updates["color_argb"] = _clean_color(color_argb)
    if role is not None:
        updates["role"] = _clean_role(role)
    if locale is not None:
        updates["locale"] = _clean_locale(locale)
    if account_name is not None:
        updates["account_name"] = _clean_account_name(account_name)
    new_name = updates.get("name", before["name"])
    new_initials = updates.get("initials", before["initials"])
    for row in _all_user_rows(project):
        if row["id"] == user_id or row.get("merged_into_id") is not None:
            continue
        if (row["name"] or "").casefold() == new_name.casefold() \
                and (row["initials"] or "").casefold() == new_initials.casefold():
            raise ConflictError(
                f"user already exists: {new_name} ({new_initials})")
    if before["role"] == "owner" and updates.get("role") not in (None, "owner"):
        if not _active_owners(project, excluding=user_id):
            raise ConflictError("cannot demote the last active owner")
    if updates.get("role") == "owner" and int(before.get("disabled") or 0):
        raise ConflictError("cannot promote a disabled user")
    if not updates:
        return get_user(project, user_id) or _user_dict(project, before)
    with project.transaction():
        sets = ", ".join(f"{k} = ?" for k in updates)
        project.execute(f"UPDATE users SET {sets} WHERE id = ?",
                        (*updates.values(), user_id))
        project.touch()
        after = dict(project.query_one(
            "SELECT * FROM users WHERE id = ?", (user_id,)))
        audit_svc.record_command(
            project, "user.updated", event_type="user.updated", item_id=user_id,
            user_id=actor, detail={"user_id": user_id, "fields": sorted(updates)},
            forward={"op": "restore_rows", "table": "users", "key": "id",
                     "rows": [after]},
            inverse={"op": "restore_rows", "table": "users", "key": "id",
                     "rows": [before]},
        )
    return get_user(project, user_id) or _user_dict(project, after)


def disable_user(project: Project, user_id: str, *,
                 actor_id: str | None = None) -> dict[str, Any]:
    _require_writable(project)
    actor = _validate_actor(project, actor_id)
    before = _require_user(project, user_id)
    if int(before.get("disabled") or 0):
        return get_user(project, user_id) or _user_dict(project, before)
    if before["role"] == "owner" and not _active_owners(project, excluding=user_id):
        raise ConflictError("cannot disable the last active owner")
    active = active_user(project)
    if active is not None and active["id"] == user_id:
        raise ConflictError(
            "cannot disable the active user; switch to another active user first")
    with project.transaction():
        project.execute("UPDATE users SET disabled = 1 WHERE id = ?", (user_id,))
        project.touch()
        after = dict(project.query_one(
            "SELECT * FROM users WHERE id = ?", (user_id,)))
        audit_svc.record_command(
            project, "user.disabled", event_type="user.disabled",
            item_id=user_id, user_id=actor, detail={"user_id": user_id},
            forward={"op": "restore_rows", "table": "users", "key": "id",
                     "rows": [after]},
            inverse={"op": "restore_rows", "table": "users", "key": "id",
                     "rows": [before]},
        )
    return get_user(project, user_id) or _user_dict(project, after)


def enable_user(project: Project, user_id: str, *,
                actor_id: str | None = None) -> dict[str, Any]:
    _require_writable(project)
    actor = _validate_actor(project, actor_id)
    before = _require_user(project, user_id)
    if before.get("merged_into_id"):
        raise ConflictError("cannot enable a merged user profile")
    if not int(before.get("disabled") or 0):
        return get_user(project, user_id) or _user_dict(project, before)
    with project.transaction():
        project.execute("UPDATE users SET disabled = 0 WHERE id = ?", (user_id,))
        project.touch()
        after = dict(project.query_one(
            "SELECT * FROM users WHERE id = ?", (user_id,)))
        audit_svc.record_command(
            project, "user.enabled", event_type="user.enabled",
            item_id=user_id, user_id=actor, detail={"user_id": user_id},
            forward={"op": "restore_rows", "table": "users", "key": "id",
                     "rows": [after]},
            inverse={"op": "restore_rows", "table": "users", "key": "id",
                     "rows": [before]},
        )
    return get_user(project, user_id) or _user_dict(project, after)


def merge_profiles(project: Project, source_id: str, target_id: str, *,
                   actor_id: str | None = None) -> dict[str, Any]:
    _require_writable(project)
    actor = _validate_actor(project, actor_id)
    if source_id == target_id:
        raise ConflictError("cannot merge a user into itself")
    source = _require_user(project, source_id)
    target = _require_user(project, target_id)
    if source.get("merged_into_id") or int(source.get("disabled") or 0):
        raise ConflictError("source user is already disabled or merged")
    if target.get("merged_into_id"):
        raise ConflictError("target user is already merged")
    if int(target.get("disabled") or 0):
        raise ConflictError("target user is disabled")
    now = utcnow()
    target_memberships_before = [dict(r) for r in project.query(
        "SELECT group_id, user_id, added_at FROM user_group_members "
        "WHERE user_id = ? ORDER BY group_id", (target_id,))]
    settings_before = project.settings()
    identity_before = (dict(settings_before.get("identity"))
                       if isinstance(settings_before.get("identity"), dict)
                       else None)
    with project.transaction():
        source_before = dict(source)
        target_before = dict(target)
        # Sole active owner: promote target before disabling source.
        owners = _active_owners(project, excluding=source_id)
        target_promoted = False
        if source["role"] == "owner" and not owners and target["role"] != "owner":
            project.execute("UPDATE users SET role = 'owner' WHERE id = ?",
                            (target_id,))
            target_promoted = True
        memberships = [dict(r) for r in project.query(
            "SELECT group_id, user_id, added_at FROM user_group_members "
            "WHERE user_id = ? ORDER BY group_id", (source_id,))]
        moved = len(memberships)
        for m in memberships:
            exists = project.query_one(
                "SELECT 1 FROM user_group_members WHERE group_id = ? AND user_id = ?",
                (m["group_id"], target_id))
            if exists is None:
                project.execute(
                    "INSERT INTO user_group_members(group_id, user_id, added_at) "
                    "VALUES (?,?,?)", (m["group_id"], target_id, m["added_at"]))
        project.execute(
            "DELETE FROM user_group_members WHERE user_id = ?", (source_id,))
        project.execute(
            "UPDATE users SET merged_into_id = ?, disabled = 1 WHERE id = ?",
            (target_id, source_id))
        settings = project.settings()
        identity = settings.get("identity") if isinstance(settings, dict) else None
        settings_changed = False
        identity_after = None
        if isinstance(identity, dict):
            identity = dict(identity)
            if identity.get("active_user_id") == source_id:
                identity["active_user_id"] = target_id
                settings_changed = True
            # Determine the effective primary owner after merging source,
            # matching ai_autonomy's earliest-active-owner authorization.
            if target_promoted or identity.get("owner_user_id") == source_id \
                    or source["role"] == "owner":
                eff = project.query_one(
                    "SELECT id FROM users WHERE role = 'owner' AND disabled = 0 "
                    "AND merged_into_id IS NULL AND id != ? "
                    "ORDER BY created_at, id LIMIT 1", (AICoder.ID,))
                if eff is not None:
                    new_owner_id = eff["id"]
                elif target["role"] == "owner" or target_promoted:
                    new_owner_id = target_id
                else:
                    new_owner_id = identity.get("owner_user_id")
            else:
                new_owner_id = identity.get("owner_user_id")
            if new_owner_id and identity.get("owner_user_id") != new_owner_id:
                identity["owner_user_id"] = new_owner_id
                settings_changed = True
            if settings_changed:
                project.update_settings(identity=identity)
                identity_after = dict(identity)
        if settings_changed and project.actor_id == source_id:
            project.actor_id = target_id
            project.actor_role = "owner" if target_promoted else project.actor_role
        project.touch()
        source_after = dict(project.query_one(
            "SELECT * FROM users WHERE id = ?", (source_id,)))
        target_after = dict(project.query_one(
            "SELECT * FROM users WHERE id = ?", (target_id,)))
        forward_ops: list[dict[str, Any]] = [
            {"op": "restore_rows", "table": "users", "key": "id",
             "rows": [source_after, target_after]},
            {"op": "delete_rows", "table": "user_group_members",
             "where": {"user_id": source_id}},
        ]
        if settings_changed and identity_before is not None \
                and identity_after is not None:
            forward_ops.append({"op": "patch_settings",
                                "values": {"identity": identity_after}})
        if moved:
            moved_rows = [dict(r) for r in project.query(
                "SELECT group_id, user_id, added_at FROM user_group_members "
                "WHERE user_id = ?", (target_id,))]
            forward_ops.append({"op": "replace_rows",
                                "table": "user_group_members",
                                "where": {"user_id": target_id},
                                "rows": moved_rows})
        inverse_ops: list[dict[str, Any]] = [
            {"op": "restore_rows", "table": "users", "key": "id",
             "rows": [source_before, target_before]},
            {"op": "delete_rows", "table": "user_group_members",
             "where": {"user_id": source_id}},
        ]
        if settings_changed and identity_before is not None \
                and identity_after is not None:
            inverse_ops.append({"op": "patch_settings",
                                "values": {"identity": identity_before}})
        if memberships:
            inverse_ops.append({"op": "insert_rows",
                                "table": "user_group_members",
                                "rows": memberships})
        # Remove any memberships created by transfer on undo, then restore original.
        inverse_ops.append({"op": "delete_rows", "table": "user_group_members",
                            "where": {"user_id": target_id}})
        if target_memberships_before:
            inverse_ops.append({"op": "insert_rows",
                                "table": "user_group_members",
                                "rows": target_memberships_before})
        audit_svc.record_command(
            project, "identity.users_merge",
            event_type="identity.users_merged", item_id=source_id,
            user_id=actor,
            detail={"source_id": source_id, "target_id": target_id,
                    "groups_moved": moved,
                    "target_promoted_owner": target_promoted},
            forward={"ops": forward_ops}, inverse={"ops": inverse_ops})
    return {"source": get_user(project, source_id) or _user_dict(project, source_after),
            "target": get_user(project, target_id) or _user_dict(project, target_after),
            "groups_moved": moved, "target_promoted_owner": target_promoted}


def _validate_group_name(project: Project, name: Any, *,
                         exclude_id: str | None = None) -> str:
    clean = _clean_name(name, kind="group")
    for row in project.query("SELECT id, name FROM user_groups"):
        if row["id"] == exclude_id:
            continue
        if (row["name"] or "").casefold() == clean.casefold():
            raise ConflictError(f"group already exists: {clean}")
    return clean


def _clean_description(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("description must be a string")
    if len(value) > 2000:
        raise ValueError("description must be <= 2000 characters")
    return value


def _clean_member_ids(project: Project, member_ids: Any) -> list[str]:
    if member_ids is None:
        return []
    if not isinstance(member_ids, (list, tuple)):
        raise ValueError("member_ids must be a list of user ids")
    out: list[str] = []
    for raw in member_ids:
        if raw == AICoder.ID:
            raise ValueError("AI coder cannot be a group member")
        user = resolve_user_ref(project, raw, follow_merged=False)
        if user["id"] == AICoder.ID:
            raise ValueError("AI coder cannot be a group member")
        if user["id"] not in out:
            out.append(user["id"])
    return out


def _group_dict(project: Project, row: Any) -> dict[str, Any]:
    members = []
    for m in project.query(
            """SELECT u.id, u.name, u.initials, u.color_argb, u.disabled,
                      u.merged_into_id
               FROM user_group_members gm JOIN users u ON u.id = gm.user_id
               WHERE gm.group_id = ? ORDER BY u.name COLLATE NOCASE, u.id""",
            (row["id"],)):
        members.append({
            "id": m["id"], "name": m["name"], "initials": m["initials"],
            "color_hex": _color_hex(m["color_argb"])})
    return {
        "id": row["id"], "name": row["name"],
        "description": row["description"], "members": members,
        "member_ids": [m["id"] for m in members],
        "created_at": row["created_at"], "updated_at": row["updated_at"],
    }


def list_groups(project: Project) -> list[dict[str, Any]]:
    rows = project.query(
        "SELECT * FROM user_groups ORDER BY name COLLATE NOCASE, id")
    return [_group_dict(project, r) for r in rows]


def _get_group_row(project: Project, group_id: str) -> dict[str, Any]:
    row = project.query_one(
        "SELECT * FROM user_groups WHERE id = ?", (group_id,))
    if row is None:
        raise UserNotFoundError(f"group not found: {group_id}")
    return dict(row)


def create_group(project: Project, name: str, member_ids: Any = (),
                 description: str = "", *,
                 actor_id: str | None = None) -> dict[str, Any]:
    _require_writable(project)
    actor = _validate_actor(project, actor_id)
    clean_name = _validate_group_name(project, name)
    desc = _clean_description(description)
    members = _clean_member_ids(project, list(member_ids or []))
    gid = new_id()
    now = utcnow()
    group_row = {"id": gid, "name": clean_name, "description": desc,
                 "created_at": now, "updated_at": now, "created_by": actor}
    member_rows = [{"group_id": gid, "user_id": uid, "added_at": now}
                   for uid in members]
    with project.transaction():
        project.execute(
            "INSERT INTO user_groups(id, name, description, created_at, "
            "updated_at, created_by) VALUES (?,?,?,?,?,?)",
            (gid, clean_name, desc, now, now, actor))
        for mr in member_rows:
            project.execute(
                "INSERT INTO user_group_members(group_id, user_id, added_at) "
                "VALUES (?,?,?)", (mr["group_id"], mr["user_id"], mr["added_at"]))
        project.touch()
        forward = [{"op": "insert_rows", "table": "user_groups",
                    "rows": [group_row]}]
        inverse = [{"op": "delete_rows", "table": "user_groups",
                    "where": {"id": gid}}]
        if member_rows:
            forward.append({"op": "insert_rows",
                            "table": "user_group_members", "rows": member_rows})
            inverse.insert(0, {"op": "delete_rows",
                               "table": "user_group_members",
                               "where": {"group_id": gid}})
        audit_svc.record_command(
            project, "group.created", event_type="group.created", item_id=gid,
            user_id=actor, detail={"group_id": gid, "name": clean_name,
                                   "members": len(member_rows)},
            forward={"ops": forward}, inverse={"ops": inverse})
    return _group_dict(project, _get_group_row(project, gid))


def update_group(project: Project, group_id: str, *, name: Any = None,
                 description: Any = None, member_ids: Any = None,
                 actor_id: str | None = None) -> dict[str, Any]:
    _require_writable(project)
    actor = _validate_actor(project, actor_id)
    if all(v is None for v in (name, description, member_ids)):
        raise ValueError("at least one field must be provided")
    before = _get_group_row(project, group_id)
    new_name = (_validate_group_name(project, name, exclude_id=group_id)
                if name is not None else before["name"])
    new_desc = (_clean_description(description)
                if description is not None else before["description"])
    members = None
    if member_ids is not None:
        members = _clean_member_ids(project, member_ids)
    before_members = [dict(r) for r in project.query(
        "SELECT group_id, user_id, added_at FROM user_group_members "
        "WHERE group_id = ? ORDER BY user_id", (group_id,))]
    now = utcnow()
    with project.transaction():
        project.execute(
            "UPDATE user_groups SET name = ?, description = ?, updated_at = ? "
            "WHERE id = ?", (new_name, new_desc, now, group_id))
        if members is not None:
            project.execute(
                "DELETE FROM user_group_members WHERE group_id = ?", (group_id,))
            for uid in members:
                project.execute(
                    "INSERT INTO user_group_members(group_id, user_id, added_at) "
                    "VALUES (?,?,?)", (group_id, uid, now))
        project.touch()
        after = _get_group_row(project, group_id)
        after_members = [dict(r) for r in project.query(
            "SELECT group_id, user_id, added_at FROM user_group_members "
            "WHERE group_id = ? ORDER BY user_id", (group_id,))]
        forward: list[dict[str, Any]] = [
            {"op": "restore_rows", "table": "user_groups", "key": "id",
             "rows": [after]}]
        inverse: list[dict[str, Any]] = [
            {"op": "restore_rows", "table": "user_groups", "key": "id",
             "rows": [before]}]
        if members is not None:
            forward.append({"op": "delete_rows", "table": "user_group_members",
                            "where": {"group_id": group_id}})
            if after_members:
                forward.append({"op": "insert_rows",
                                "table": "user_group_members",
                                "rows": after_members})
            inverse.append({"op": "delete_rows", "table": "user_group_members",
                            "where": {"group_id": group_id}})
            if before_members:
                inverse.append({"op": "insert_rows",
                                "table": "user_group_members",
                                "rows": before_members})
        audit_svc.record_command(
            project, "group.updated", event_type="group.updated",
            item_id=group_id, user_id=actor,
            detail={"group_id": group_id, "name": new_name},
            forward={"ops": forward}, inverse={"ops": inverse})
    return _group_dict(project, _get_group_row(project, group_id))


def set_group_members(project: Project, group_id: str, member_ids: Any, *,
                      actor_id: str | None = None) -> dict[str, Any]:
    return update_group(project, group_id, member_ids=member_ids,
                        actor_id=actor_id)


def delete_group(project: Project, group_id: str, *,
                 actor_id: str | None = None) -> bool:
    _require_writable(project)
    actor = _validate_actor(project, actor_id)
    before = _get_group_row(project, group_id)
    members = [dict(r) for r in project.query(
        "SELECT group_id, user_id, added_at FROM user_group_members "
        "WHERE group_id = ? ORDER BY user_id", (group_id,))]
    with project.transaction():
        project.execute(
            "DELETE FROM user_group_members WHERE group_id = ?", (group_id,))
        project.execute("DELETE FROM user_groups WHERE id = ?", (group_id,))
        project.touch()
        forward = [{"op": "delete_rows", "table": "user_groups",
                    "where": {"id": group_id}}]
        inverse = [{"op": "insert_rows", "table": "user_groups",
                    "rows": [before]}]
        if members:
            inverse.append({"op": "insert_rows",
                            "table": "user_group_members", "rows": members})
        audit_svc.record_command(
            project, "group.deleted", event_type="group.deleted",
            item_id=group_id, user_id=actor,
            detail={"group_id": group_id, "name": before["name"]},
            forward={"ops": forward}, inverse={"ops": inverse})
    return True


def resolve_group(project: Project, ref: str, *,
                  require_members: bool = False) -> list[str]:
    if not isinstance(ref, str) or not ref.strip():
        raise UserNotFoundError("group reference must be a non-empty string")
    raw = ref.strip()
    row = project.query_one("SELECT * FROM user_groups WHERE id = ?", (raw,))
    if row is None:
        rows = [dict(r) for r in project.query("SELECT * FROM user_groups")]
        matches = [r for r in rows
                   if (r["name"] or "").casefold() == raw.casefold()]
        if len(matches) == 1:
            row = matches[0]
        elif len(matches) > 1:
            raise ValueError("group reference is ambiguous")
    if row is None:
        raise UserNotFoundError(f"group not found: {raw}")
    alias = effective_alias_map(project)
    out: list[str] = []
    for m in project.query(
            "SELECT u.id, u.disabled FROM user_group_members gm "
            "JOIN users u ON u.id = gm.user_id WHERE gm.group_id = ? "
            "ORDER BY u.name COLLATE NOCASE, u.id", (row["id"],)):
        if int(m["disabled"] or 0):
            continue
        uid = alias.get(m["id"], m["id"])
        if uid in out:
            continue
        target = project.query_one(
            "SELECT id, disabled FROM users WHERE id = ?", (uid,))
        if target is None or int(target["disabled"] or 0):
            continue
        out.append(uid)
    if require_members and not out:
        raise ValueError(f"group has no active members: {row['name']}")
    return out


def _resolve_group_row(project: Project, ref: str) -> dict[str, Any]:
    if not isinstance(ref, str) or not ref.strip():
        raise UserNotFoundError("group reference must be a non-empty string")
    raw = ref.strip()
    row = project.query_one("SELECT * FROM user_groups WHERE id = ?", (raw,))
    if row is None:
        rows = [dict(r) for r in project.query("SELECT * FROM user_groups")]
        matches = [r for r in rows
                   if (r["name"] or "").casefold() == raw.casefold()]
        if len(matches) == 1:
            row = matches[0]
        elif len(matches) > 1:
            raise ValueError("group reference is ambiguous")
    if row is None:
        raise UserNotFoundError(f"group not found: {raw}")
    return dict(row)


def resolve_coder_selector(project: Project, selector: Any) -> dict[str, Any]:
    """Resolve a coder selector for filters/IRR into canonical member ids."""
    from . import ai_identity as identity_svc

    if selector is None or (isinstance(selector, str) and not selector.strip()):
        raw = "all"
    elif not isinstance(selector, str) or len(selector) > 200:
        raise ValueError("coder must be a coder selector string")
    else:
        raw = selector.strip()
    if raw == "all":
        return {"kind": "all", "id": "all", "label": "All coders",
                "member_ids": [], "include_ai": True}
    if raw == "human":
        return {"kind": "human", "id": "human", "label": "Human coders",
                "member_ids": [], "include_ai": False}
    if raw in ("ai", AICoder.ID):
        profile = identity_svc.ai_coder_profile(project)
        return {"kind": "ai", "id": AICoder.ID,
                "label": profile.get("name") or "AI Agent",
                "member_ids": [], "include_ai": True}
    if raw == "unattributed":
        return {"kind": "unattributed", "id": "unattributed",
                "label": "Unattributed", "member_ids": [], "include_ai": False}
    if raw.startswith("group:"):
        group_ref = raw[len("group:"):].strip()
        try:
            group = _resolve_group_row(project, group_ref)
        except UserNotFoundError:
            raise ValueError(f"unknown coder selector: {raw}") from None
        try:
            members = resolve_group(project, group["id"], require_members=True)
        except ValueError as exc:
            if "no active members" in str(exc):
                raise ValueError(
                    f"group has no active members: {group_ref}") from None
            raise
        return {"kind": "group", "id": group["id"], "label": group["name"],
                "member_ids": members, "include_ai": False}
    try:
        user = resolve_user_ref(project, raw, follow_merged=False)
    except (UserNotFoundError, ValueError, ConflictError):
        raise ValueError(f"unknown coder selector: {raw}") from None
    return {"kind": "user", "id": user["id"], "label": user["name"],
            "member_ids": [user["id"]], "include_ai": False}


def coder_selector_options(project: Project) -> list[dict[str, Any]]:
    """Selector options for coder filters and IRR (users + groups + AI)."""
    from . import ai_identity as identity_svc

    alias = effective_alias_map(project)
    human: dict[str, int] = {}
    unattributed = 0
    ai_count = 0
    for row in project.query(
            "SELECT created_by, ai_suggestion_id FROM coding_references"):
        if row["ai_suggestion_id"] is not None:
            ai_count += 1
            continue
        uid = row["created_by"]
        if uid is None:
            unattributed += 1
        else:
            target = alias.get(uid, uid)
            human[target] = human.get(target, 0) + 1
    total = sum(human.values()) + unattributed + ai_count
    profile = identity_svc.ai_coder_profile(project)
    options: list[dict[str, Any]] = [
        {"kind": "all", "id": "all", "label": "All coders",
         "member_ids": [], "include_ai": True, "ref_count": total},
        {"kind": "human", "id": "human", "label": "Human coders",
         "member_ids": [], "include_ai": False,
         "ref_count": sum(human.values())},
        {"kind": "unattributed", "id": "unattributed",
         "label": "Unattributed", "member_ids": [], "include_ai": False,
         "ref_count": unattributed},
        {"kind": "ai", "id": AICoder.ID,
         "label": profile.get("name") or "AI Agent", "member_ids": [],
         "include_ai": True, "ref_count": ai_count},
    ]
    for user in list_users(project):
        options.append({
            "kind": "user", "id": user["id"], "label": user["name"],
            "member_ids": [user["id"]], "include_ai": False,
            "ref_count": human.get(user["id"], 0)})
    for group in list_groups(project):
        try:
            members = resolve_group(project, group["id"])
        except Exception:
            members = []
        options.append({
            "kind": "group", "id": group["id"], "label": group["name"],
            "member_ids": members, "include_ai": False,
            "ref_count": sum(human.get(uid, 0) for uid in members)})
    return options
