"""Codebook referential integrity: dependency preview and delete cleanup.

Focused subset of GAP-CBOOK-01: preview what references a code before deletion
and clean dangling JSON references out of surviving matrices/framework matrices
when a code is deleted (with journal snapshots so Undo restores them).
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Any

from ..constants import ItemType
from ..db import ConflictError, Project, new_id, utcnow
from . import audit as audit_svc
from . import items as items_svc


def _descriptor_code_ids(desc: Any) -> set[str]:
    found: set[str] = set()
    if not isinstance(desc, dict):
        return found
    kind = desc.get("kind")
    if kind in ("code", "codes"):
        if isinstance(desc.get("id"), str):
            found.add(desc["id"])
        ids = desc.get("ids")
        if isinstance(ids, list):
            found.update(x for x in ids if isinstance(x, str))
    return found


def _config_code_ids(config: Any) -> set[str]:
    found: set[str] = set()
    if not isinstance(config, dict):
        return found
    for key in ("rows", "columns"):
        for desc in config.get(key) or []:
            found.update(_descriptor_code_ids(desc))
    return found


def _query_code_ids(project: Project, criteria: Any, query_type: str,
                    errors: list[str] | None = None) -> set[str]:
    found: set[str] = set()

    def walk(node: Any, key: str | None = None) -> None:
        if isinstance(node, dict):
            cid = node.get("code_id") or node.get("id")
            if isinstance(cid, str) and (key in ("codes", None)
                                         or "code_id" in node):
                found.add(cid)
            for k, value in node.items():
                if k == "codes" and isinstance(value, list):
                    for item in value:
                        if isinstance(item, str):
                            found.add(item)
                        elif isinstance(item, dict):
                            iid = item.get("code_id") or item.get("id")
                            if isinstance(iid, str):
                                found.add(iid)
                    continue
                walk(value, k)
        elif isinstance(node, list):
            for value in node:
                walk(value, key)

    walk(criteria)
    if query_type == "qql" and isinstance(criteria, dict):
        expr = criteria.get("expression")
        if isinstance(expr, str) and expr:
            try:
                from . import qql as qql_svc
                parsed = qql_svc.parse_qql(project, expr)
                for code in parsed.get("codes") or []:
                    if isinstance(code, dict) and isinstance(code.get("id"), str):
                        found.add(code["id"])
            except Exception as exc:
                if errors is not None:
                    errors.append(str(exc) or exc.__class__.__name__)
    return found


def _json_contains_any(value: Any, ids: set[str]) -> bool:
    if isinstance(value, str):
        return value in ids
    if isinstance(value, list):
        return any(_json_contains_any(v, ids) for v in value)
    if isinstance(value, dict):
        return any(_json_contains_any(k, ids) or _json_contains_any(v, ids)
                   for k, v in value.items())
    return False


def _prune_json_ids(value: Any, ids: set[str]) -> tuple[Any, bool]:
    if isinstance(value, list):
        out = []
        changed = False
        for v in value:
            if isinstance(v, str) and v in ids:
                changed = True
                continue
            cleaned, sub = _prune_json_ids(v, ids)
            out.append(cleaned)
            changed = changed or sub
        return out, changed
    if isinstance(value, dict):
        out_dict: dict[str, Any] = {}
        changed = False
        for k, v in value.items():
            if isinstance(k, str) and k in ids:
                changed = True
                continue
            if isinstance(v, str) and v in ids:
                changed = True
                continue
            cleaned, sub = _prune_json_ids(v, ids)
            out_dict[k] = cleaned
            changed = changed or sub
        return out_dict, changed
    return value, False


def _policy_sources(project: Project) -> list[tuple[str, dict[str, Any]]]:
    """Return mutable policy dicts under ai.autonomy and ai.autonomy.policy."""
    ai_cfg = project.settings().get("ai")
    if not isinstance(ai_cfg, dict):
        return []
    autonomy = ai_cfg.get("autonomy")
    if not isinstance(autonomy, dict):
        return []
    out: list[tuple[str, dict[str, Any]]] = []
    for label, source in (("autonomy", autonomy), ("autonomy.policy", autonomy.get("policy"))):
        if isinstance(source, dict):
            out.append((label, source))
    return out


def _policy_hits(project: Project, ids: set[str]) -> dict[str, list[str]]:
    hits: dict[str, set[str]] = {}
    for _label, source in _policy_sources(project):
        for key in ("allowed_code_ids", "denied_code_ids"):
            vals = source.get(key)
            if isinstance(vals, list):
                found = {v for v in vals if isinstance(v, str) and v in ids}
                if found:
                    hits.setdefault(key, set()).update(found)
    return {k: sorted(v) for k, v in hits.items()}


def cleanup_autonomy_policy(project: Project, deleted_ids: list[str], *,
                            allow: bool = False,
                            user_id: str | None = None) -> dict[str, Any]:
    """Block or remove deleted code ids from autonomy allow/deny lists.

    Returns ``{"changed": bool, "removed": {...}, "warnings": [...]}``.  The
    policy change is intentionally not restored by Undo (matching the spec);
    callers record an ``ai.autonomy.changed`` audit event.
    """
    ids = set(deleted_ids)
    hits = _policy_hits(project, ids)
    if not hits:
        return {"changed": False, "removed": {}, "warnings": []}
    if not allow:
        detail = "; ".join(f"{k}={','.join(v)}" for k, v in hits.items())
        raise ConflictError(
            f"dependency_blocked: autonomy policy references codes ({detail}); "
            "pass update_autonomy_policy=true to remove them explicitly")
    settings = project.settings()
    ai_cfg = dict(settings.get("ai") or {})
    autonomy = dict(ai_cfg.get("autonomy") or {})
    from . import ai_autonomy as ai_auto_svc
    auto_view = ai_auto_svc._sanitize_autonomy(autonomy)
    if auto_view.get("locked") is True:
        raise PermissionError(
            "AI autonomy is locked by an administrator; policy cannot be "
            "updated until it is explicitly unlocked")
    owner = ai_auto_svc._owner_id(project)
    if ai_auto_svc._effective_mode(auto_view, owner_id=owner) == "full_auto" \
            and (user_id is None or user_id != owner):
        raise PermissionError(
            "removing codes from AI autonomy policy in full_auto mode "
            "requires the project owner")
    policy = autonomy.get("policy")
    policy_copy = dict(policy) if isinstance(policy, dict) else None
    removed: dict[str, list[str]] = {}
    warnings: list[str] = []
    for label, source in (("autonomy", autonomy),
                          ("autonomy.policy", policy_copy)):
        if not isinstance(source, dict):
            continue
        for key in ("allowed_code_ids", "denied_code_ids"):
            vals = source.get(key)
            if not isinstance(vals, list):
                continue
            kept = [v for v in vals if not (isinstance(v, str) and v in ids)]
            went = [v for v in vals if isinstance(v, str) and v in ids]
            if went:
                removed.setdefault(key, []).extend(went)
                source[key] = kept
                if (key == "allowed_code_ids" and vals
                        and not kept):
                    source["allowed_code_ids_exhausted"] = True
                    warnings.append("allowed_list_now_unrestricted")
    if policy_copy is not None:
        autonomy["policy"] = policy_copy
    ai_cfg["autonomy"] = autonomy
    project.update_settings(ai=ai_cfg)
    # Deduplicate removed id lists.
    removed = {k: sorted(set(v)) for k, v in removed.items()}
    return {"changed": True, "removed": removed, "warnings": warnings}


def fingerprint(project: Project, code_ids: list[str], *,
                include_children: bool = False,
                reassign_to: str | None = None) -> str:
    """Deterministic dependency fingerprint for optimistic delete checks."""
    deps = dependencies(project, code_ids, include_children=include_children)
    ids = deps["code_ids"]
    ref_ids_query = list(ids)
    if reassign_to is not None and reassign_to not in ref_ids_query:
        ref_ids_query.append(reassign_to)
    ref_rows = project.query(
        "SELECT id FROM coding_references WHERE code_id IN ({}) ORDER BY id".format(
            ",".join("?" for _ in ref_ids_query) or "NULL"), ref_ids_query)
    payload = {
        "ids": ids,
        "reassign_to": reassign_to,
        "counts": deps["counts"],
        "details": deps["details"],
        "blockers": deps["blockers"],
        "ref_ids": [r["id"] for r in ref_rows],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def dependencies(project: Project, code_ids: list[str], *,
                 include_children: bool = False) -> dict[str, Any]:
    """Return a read-only dependency report for deleting *code_ids*."""
    target: list[str] = []
    seen: set[str] = set()
    for cid in code_ids:
        item = items_svc.get(project, cid)
        if item is None or item.get("type") != ItemType.CODE:
            raise KeyError(f"code not found: {cid}")
        ids = items_svc.subtree_ids(project, cid) if include_children else [cid]
        for iid in ids:
            if iid not in seen:
                seen.add(iid)
                target.append(iid)
    target_set = set(target)
    details: dict[str, Any] = {
        "matrices": [], "framework_matrices": [], "saved_queries": [],
        "qql_queries": [], "sets": [], "ai_policy": {}, "models": [],
        "query_errors": [], "links": {"count": 0, "ids": []},
        "annotations": 0,
        "ai_suggestions": {}, "query_results": [], "reports": [],
    }
    # Matrices
    for row in project.query("SELECT item_id, config FROM matrices"):
        try:
            cfg = json.loads(row["config"] or "{}")
        except (TypeError, ValueError):
            continue
        hits = _config_code_ids(cfg) & target_set
        if hits:
            details["matrices"].append({
                "item_id": row["item_id"], "code_ids": sorted(hits)})
    # Framework matrices
    for row in project.query("SELECT item_id, config FROM framework_matrices"):
        try:
            cfg = json.loads(row["config"] or "{}")
        except (TypeError, ValueError):
            continue
        cols = [c for c in (cfg.get("columns") or []) if isinstance(c, str)]
        hits = set(cols) & target_set
        if hits:
            details["framework_matrices"].append({
                "item_id": row["item_id"], "code_ids": sorted(hits)})
    # Saved queries
    for row in project.query(
            "SELECT q.item_id, q.query_type, q.criteria, i.name "
            "FROM queries q JOIN items i ON i.id = q.item_id"):
        try:
            criteria = json.loads(row["criteria"] or "{}")
        except (TypeError, ValueError):
            criteria = {}
        parse_errors: list[str] = []
        hits = _query_code_ids(
            project, criteria, row["query_type"], parse_errors) & target_set
        if hits:
            details["saved_queries"].append({
                "item_id": row["item_id"], "name": row["name"],
                "query_type": row["query_type"]})
            if row["query_type"] == "qql":
                details["qql_queries"].append({
                    "item_id": row["item_id"], "name": row["name"]})
        if parse_errors:
            details["query_errors"].append({
                "item_id": row["item_id"], "name": row["name"],
                "query_type": row["query_type"],
                "error": parse_errors[0]})
    # Static sets
    for row in project.query(
            """SELECT sm.set_id, i.name, COUNT(*) AS n
               FROM set_members sm JOIN items i ON i.id = sm.set_id
               WHERE sm.item_id IN ({}) GROUP BY sm.set_id""".format(
                   ",".join("?" for _ in target) or "NULL"),
            target):
        details["sets"].append({
            "item_id": row["set_id"], "name": row["name"],
            "kind": "static", "members": int(row["n"])})
    # Dynamic sets whose criteria pin a deleted parent code.
    for row in project.query(
            "SELECT s.item_id, s.criteria, i.name FROM sets s "
            "JOIN items i ON i.id = s.item_id WHERE s.kind = 'dynamic'"):
        try:
            crit = json.loads(row["criteria"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(crit, dict) and crit.get("parent_id") in target_set:
            details["sets"].append({
                "item_id": row["item_id"], "name": row["name"],
                "kind": "dynamic", "members": 0,
                "parent_id": crit.get("parent_id")})
    # Models containing deleted ids anywhere in JSON.
    for row in project.query("SELECT item_id, model, groups FROM models"):
        if any(iid in (row["model"] or "") or iid in (row["groups"] or "")
               for iid in target):
            details["models"].append({"item_id": row["item_id"]})
    # Links and annotations directly attached to the deleted codes.
    link_ids = [r["id"] for r in project.query(
        "SELECT id FROM links WHERE from_item_id IN ({}) OR to_item_id IN ({})".format(
            ",".join("?" for _ in target) or "NULL",
            ",".join("?" for _ in target) or "NULL"),
        target + target)]
    details["links"] = {"count": len(link_ids), "ids": link_ids[:50]}
    details["annotations"] = int(project.scalar(
        "SELECT COUNT(*) FROM annotations WHERE item_id IN ({})".format(
            ",".join("?" for _ in target) or "NULL"), target) or 0)
    for row in project.query(
            "SELECT status, COUNT(*) AS n FROM ai_suggestions "
            "WHERE code_id IN ({}) GROUP BY status".format(
                ",".join("?" for _ in target) or "NULL"), target):
        details["ai_suggestions"][row["status"]] = int(row["n"])
    for row in project.query("SELECT item_id, result FROM query_results"):
        try:
            result_obj = json.loads(row["result"] or "{}")
        except (TypeError, ValueError):
            continue
        if _json_contains_any(result_obj, target_set):
            details["query_results"].append({"item_id": row["item_id"]})
    for row in project.query(
            "SELECT item_id FROM reports WHERE content LIKE '%code%' OR "
            "config LIKE '%code%' LIMIT 50"):
        # Reports are informational only; keep counts bounded.
        if any(iid in (row["item_id"] or "") for iid in target):
            details["reports"].append({"item_id": row["item_id"]})
    # Autonomy policy lists
    ai_cfg = project.settings().get("ai")
    autonomy = ai_cfg.get("autonomy") if isinstance(ai_cfg, dict) else None
    if isinstance(autonomy, dict):
        policy_source = autonomy.get("policy")
        for source in (autonomy, policy_source if isinstance(policy_source, dict) else {}):
            for key in ("allowed_code_ids", "denied_code_ids"):
                vals = source.get(key)
                if isinstance(vals, list):
                    hits = sorted({v for v in vals if isinstance(v, str)
                                   and v in target_set})
                    if hits:
                        details["ai_policy"][key] = hits
    refs = project.scalar(
        "SELECT COUNT(*) FROM coding_references WHERE code_id IN ({})".format(
            ",".join("?" for _ in target) or "NULL"), target) if target else 0
    counts = {"codes": len(target), "references": int(refs or 0)}
    blockers = []
    warnings = []
    if details["ai_policy"]:
        blockers.append("autonomy_policy_references_codes")
    if details["saved_queries"]:
        warnings.append("saved_queries_reference_codes")
    if details["query_errors"]:
        warnings.append("saved_query_parse_failed")
    if details["sets"]:
        warnings.append("sets_reference_codes")
    if any(x.get("kind") == "dynamic" for x in details["sets"]):
        warnings.append("dynamic_set_parent_will_be_cleared")
    if details["query_results"]:
        # Snapshots are immutable: deleting/merging codes never erases their
        # captured payload; freshness checks surface failed recomputation.
        warnings.append("query_result_snapshots_will_remain_stale")
    return {
        "code_ids": target,
        "counts": counts,
        "details": details,
        "blockers": blockers,
        "warnings": warnings,
        "can_delete": not blockers,
    }


def merge_ai_suggestion_conflicts(
    project: Project, code_id: str, target_id: str,
) -> list[dict[str, Any]]:
    """Duplicate references where both sides own confirmed AI suggestions."""
    conflicts: list[dict[str, Any]] = []
    for ref_row in project.query(
            "SELECT * FROM coding_references WHERE code_id = ? ORDER BY id",
            (code_id,)):
        ref = dict(ref_row)
        sug = project.query_one(
            "SELECT id FROM ai_suggestions WHERE coding_reference_id = ? "
            "AND status = 'confirmed' ORDER BY id LIMIT 1", (ref["id"],))
        if sug is None:
            continue
        dup = project.query_one(
            """SELECT id, ai_suggestion_id FROM coding_references
               WHERE code_id = ? AND source_id = ? AND ref_type = ?
                 AND start_x = ? AND length_x = ?
                 AND COALESCE(region_id, '') = COALESCE(?, '')
                 AND COALESCE(start_y, -1) = COALESCE(?, -1)
                 AND COALESCE(length_y, -1) = COALESCE(?, -1)
                 AND COALESCE(start_z, -1) = COALESCE(?, -1)
                 AND COALESCE(created_by, '') = COALESCE(?, '')
               LIMIT 1""",
            (target_id, ref["source_id"], ref["ref_type"],
             ref["start_x"], ref["length_x"], ref.get("region_id"),
             ref.get("start_y"), ref.get("length_y"),
             ref.get("start_z"), ref.get("created_by")))
        if dup is not None and dup["ai_suggestion_id"] is not None:
            conflicts.append({
                "reference_id": ref["id"],
                "suggestion_id": sug["id"],
                "duplicate_reference_id": dup["id"],
                "duplicate_suggestion_id": dup["ai_suggestion_id"],
            })
    return conflicts


def _merge_rewrite_qql_expression(
    project: Project, expression: Any, mapping: dict[str, str],
    labels: dict[str, str] | None = None,
) -> Any:
    """Rewrite QQL code references from merged source ids to the target."""
    if not isinstance(expression, str) or not mapping:
        return expression
    labels = labels or {}
    needles: dict[str, str] = {}
    for old_id, new_id in mapping.items():
        target = items_svc.get(project, new_id)
        if target is None:
            continue
        target_path = target.get("hierarchical_name") or target["name"]
        escaped = target_path.replace("\\", "\\\\").replace('"', '\\"')
        label = (labels.get(old_id) or "").strip()
        keys = {old_id.casefold()}
        if label:
            keys.add(label.casefold())
            keys.add(label.split("\\")[-1].casefold())
        for key in keys:
            if key:
                needles.setdefault(key, escaped)

    def unescape(raw: str) -> str:
        out: list[str] = []
        i = 0
        while i < len(raw):
            if raw[i] == "\\" and i + 1 < len(raw) \
                    and raw[i + 1] in "\\\"'":
                out.append(raw[i + 1])
                i += 2
            else:
                out.append(raw[i])
                i += 1
        return "".join(out)

    def repl(match: Any) -> str:
        fn = match.group(1).lower()
        raw = match.group(2) if match.group(2) is not None else match.group(3)
        arg = match.group(4)
        exact = fn == "code_exact" or (
            arg is not None and arg.lower() == "false")
        needle = unescape(raw or "")
        target_path = needles.get(needle.strip().casefold())
        if target_path is None:
            return match.group(0)
        return (f'code_exact("{target_path}")' if exact
                else f'code("{target_path}")')

    return _QQL_CODE_RE.sub(repl, expression)


def _merge_rewrite_criteria(
    node: Any, mapping: dict[str, str],
) -> tuple[Any, bool]:
    """Rewrite saved coding-query/criteria leaves from merged ids to target."""
    changed = False
    if isinstance(node, dict):
        if isinstance(node.get("code_id"), str) \
                and node["code_id"] in mapping:
            node["code_id"] = mapping[node["code_id"]]
            changed = True
        codes = node.get("codes")
        if isinstance(codes, list):
            new_codes: list[str] = []
            touched = False
            for cid in codes:
                if isinstance(cid, str) and cid in mapping:
                    touched = True
                    replacement = mapping[cid]
                    if replacement not in new_codes:
                        new_codes.append(replacement)
                elif cid not in new_codes:
                    new_codes.append(cid)
            if touched:
                node["codes"] = new_codes
                changed = True
        for key in list(node.keys()):
            if key in ("code_id", "codes"):
                continue
            new_value, child_changed = _merge_rewrite_criteria(
                node[key], mapping)
            if child_changed:
                node[key] = new_value
                changed = True
    elif isinstance(node, list):
        for idx, child in enumerate(node):
            new_value, child_changed = _merge_rewrite_criteria(child, mapping)
            if child_changed:
                node[idx] = new_value
                changed = True
    return node, changed


def cleanup_dependents(project: Project, deleted_ids: list[str], *,
                       now: str | None = None,
                       reassign_map: dict[str, str] | None = None,
                       reassign_labels: dict[str, str] | None = None
                       ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """Remove dangling code references from surviving analysis objects.

    Returns ``(forward_ops, inverse_ops, summary)`` suitable for inclusion in
    an item-delete command journal entry so Undo restores the prior configs.
    """
    if not deleted_ids:
        return [], [], {}
    ids = set(deleted_ids)
    now = now or utcnow()
    forward: list[dict[str, Any]] = []
    inverse: list[dict[str, Any]] = []
    summary = {"matrices": 0, "framework_matrices": 0,
               "framework_cells": 0, "sets": 0, "models": 0,
               "query_results": 0}
    reassign_map = reassign_map or {}
    reassign_labels = reassign_labels or {}

    def clean_descriptors(descs: Any) -> tuple[Any, bool]:
        if not isinstance(descs, list):
            return descs, False
        out: list[Any] = []
        seen_desc: set[str] = set()
        changed = False

        def _key(desc: Any) -> str:
            try:
                return json.dumps(desc, sort_keys=True, ensure_ascii=False)
            except (TypeError, ValueError):
                return repr(desc)

        for desc in descs:
            if not isinstance(desc, dict):
                out.append(desc)
                continue
            kind = desc.get("kind")
            mapped: dict[str, Any] | None = None
            if kind == "code" and isinstance(desc.get("id"), str) \
                    and desc["id"] in ids:
                changed = True
                replacement = reassign_map.get(desc["id"])
                if replacement is None:
                    continue
                mapped = dict(desc, id=replacement)
            elif kind == "code" and isinstance(desc.get("ids"), list):
                new_ids: list[str] = []
                touched = False
                for x in desc["ids"]:
                    if x in ids:
                        touched = True
                        replacement = reassign_map.get(x)
                        if replacement is not None \
                                and replacement not in new_ids:
                            new_ids.append(replacement)
                    elif x not in new_ids:
                        new_ids.append(x)
                if touched:
                    changed = True
                    if not new_ids:
                        continue
                    mapped = dict(desc, ids=new_ids)
            candidate = mapped if mapped is not None else desc
            key = _key(candidate)
            if key in seen_desc:
                changed = True
                continue
            seen_desc.add(key)
            out.append(candidate)
        return out, changed

    for row in project.query("SELECT * FROM matrices"):
        if row["item_id"] in ids:
            continue
        try:
            cfg = json.loads(row["config"] or "{}")
        except (TypeError, ValueError):
            continue
        if not _config_code_ids(cfg) & ids:
            continue
        before = dict(row)
        for key in ("rows", "columns"):
            cleaned, _changed = clean_descriptors(cfg.get(key))
            cfg[key] = cleaned
        project.execute(
            "UPDATE matrices SET config = ?, data = ?, modified_at = ? "
            "WHERE item_id = ?",
            (json.dumps(cfg, ensure_ascii=False), "{}", now, row["item_id"]))
        after = dict(project.query_one(
            "SELECT * FROM matrices WHERE item_id = ?", (row["item_id"],)))
        forward.append({"op": "restore_rows", "table": "matrices",
                        "key": "item_id", "rows": [after]})
        inverse.append({"op": "restore_rows", "table": "matrices",
                        "key": "item_id", "rows": [before]})
        summary["matrices"] += 1

    for row in project.query("SELECT * FROM framework_matrices"):
        if row["item_id"] in ids:
            continue
        try:
            cfg = json.loads(row["config"] or "{}")
        except (TypeError, ValueError):
            continue
        changed = False
        for key in ("rows", "columns"):
            vals = cfg.get(key)
            if isinstance(vals, list):
                mapped_vals: list[Any] = []
                for v in vals:
                    if isinstance(v, str) and v in ids:
                        replacement = reassign_map.get(v)
                        if replacement is not None \
                                and replacement not in mapped_vals:
                            mapped_vals.append(replacement)
                    elif v not in mapped_vals:
                        mapped_vals.append(v)
                if mapped_vals != vals:
                    cfg[key] = mapped_vals
                    changed = True
        if isinstance(cfg.get("column_options"), dict):
            opts: dict[str, Any] = {}
            for k, v in cfg["column_options"].items():
                if isinstance(k, str) and k in ids:
                    replacement = reassign_map.get(k)
                    if replacement is None or replacement in cfg["column_options"]:
                        continue
                    opts[replacement] = v
                else:
                    opts[k] = v
            if opts != cfg["column_options"]:
                cfg["column_options"] = opts
                changed = True
        if not changed:
            continue
        before_cfg = dict(row)
        new_rev = int(row["config_revision"] or 0) + 1
        cfg["schema"] = 2
        cfg["config_revision"] = new_rev
        project.execute(
            "UPDATE framework_matrices SET config = ?, config_revision = ?, "
            "modified_at = ? WHERE item_id = ?",
            (json.dumps(cfg, ensure_ascii=False), new_rev, now,
             row["item_id"]))
        after_cfg = dict(project.query_one(
            "SELECT * FROM framework_matrices WHERE item_id = ?",
            (row["item_id"],)))
        forward.append({"op": "restore_rows", "table": "framework_matrices",
                        "key": "item_id", "rows": [after_cfg]})
        inverse.append({"op": "restore_rows", "table": "framework_matrices",
                        "key": "item_id", "rows": [before_cfg]})
        summary["framework_matrices"] += 1

    # Models: remove node/edge entries that reference deleted ids.
    for row in project.query("SELECT * FROM models"):
        if row["item_id"] in ids:
            continue
        try:
            model = json.loads(row["model"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(model, dict):
            continue
        nodes = model.get("nodes")
        edges = model.get("edges")
        changed = False
        if isinstance(nodes, list):
            kept = [n for n in nodes if not (
                isinstance(n, dict) and n.get("id") in ids)]
            if len(kept) != len(nodes):
                model["nodes"] = kept
                changed = True
        if isinstance(edges, list):
            kept = [e for e in edges if not (
                isinstance(e, dict) and (e.get("from") in ids
                                         or e.get("to") in ids))]
            if len(kept) != len(edges):
                model["edges"] = kept
                changed = True
        try:
            groups = json.loads(row["groups"] or "{}")
        except (TypeError, ValueError):
            groups = None
        if groups is not None:
            cleaned_groups, groups_changed = _prune_json_ids(groups, ids)
            if groups_changed:
                groups = cleaned_groups
                changed = True
        if not changed:
            continue
        before = dict(row)
        project.execute(
            "UPDATE models SET model = ?, groups = ?, modified_at = ? "
            "WHERE item_id = ?",
            (json.dumps(model, ensure_ascii=False),
             json.dumps(groups, ensure_ascii=False), now, row["item_id"]))
        after = dict(project.query_one(
            "SELECT * FROM models WHERE item_id = ?", (row["item_id"],)))
        forward.append({"op": "restore_rows", "table": "models",
                        "key": "item_id", "rows": [after]})
        inverse.append({"op": "restore_rows", "table": "models",
                        "key": "item_id", "rows": [before]})
        summary["models"] += 1

    # Saved queries: when a merge target is known, rewrite references to the
    # merged code so saved coding/QQL queries keep running (GAP-CBOOK-05).
    if reassign_map:
        for row in [dict(r) for r in project.query(
                "SELECT * FROM queries ORDER BY item_id")]:
            if row["item_id"] in ids:
                continue
            try:
                criteria = json.loads(row["criteria"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(criteria, dict):
                continue
            original = json.dumps(criteria, ensure_ascii=False, sort_keys=True)
            query_type = row.get("query_type")
            if isinstance(criteria.get("expression"), str):
                new_expression = _merge_rewrite_qql_expression(
                    project, criteria["expression"], reassign_map,
                    reassign_labels)
                if new_expression == criteria["expression"]:
                    continue
                criteria["expression"] = new_expression
                from . import qql as qql_svc
                try:
                    qql_svc.parse_qql(project, new_expression)
                except Exception:
                    continue
            else:
                new_criteria, q_changed = _merge_rewrite_criteria(
                    criteria, reassign_map)
                if not q_changed:
                    continue
                from . import saved_queries as saved_queries_svc
                try:
                    saved_queries_svc.validate_criteria(
                        project, query_type, new_criteria)
                except Exception:
                    continue
                criteria = new_criteria
            if json.dumps(criteria, ensure_ascii=False, sort_keys=True) \
                    == original:
                continue
            project.execute(
                "UPDATE queries SET criteria = ?, modified_at = ? "
                "WHERE item_id = ?",
                (json.dumps(criteria, ensure_ascii=False), now, row["item_id"]))
            after = dict(project.query_one(
                "SELECT * FROM queries WHERE item_id = ?", (row["item_id"],)))
            forward.append({"op": "restore_rows", "table": "queries",
                            "key": "item_id", "rows": [after]})
            inverse.append({"op": "restore_rows", "table": "queries",
                            "key": "item_id", "rows": [row]})
        # Static set memberships and dynamic set parent filters follow the
        # merge target; identical members collapse.
        member_rows = [dict(r) for r in project.query(
            """SELECT sm.set_id, sm.item_id, sm.ordinal, sm.added_at,
                      s.kind AS set_kind
               FROM set_members sm JOIN sets s ON s.item_id = sm.set_id
               WHERE sm.item_id IN ({}) ORDER BY sm.set_id, sm.ordinal, sm.item_id"""
            .format(",".join("?" for _ in reassign_map)),
            list(reassign_map))]
        for member in member_rows:
            if member.get("set_kind") != "static":
                continue
            replacement = reassign_map.get(member["item_id"])
            if replacement is None or replacement == member["item_id"]:
                continue
            existing = project.query_one(
                "SELECT * FROM set_members WHERE set_id = ? AND item_id = ?",
                (member["set_id"], replacement))
            if existing is not None:
                project.execute(
                    "DELETE FROM set_members WHERE set_id = ? AND item_id = ?",
                    (member["set_id"], member["item_id"]))
                forward.append({
                    "op": "delete_rows", "table": "set_members",
                    "where": {"set_id": member["set_id"],
                              "item_id": member["item_id"]}})
                inverse.append({"op": "insert_rows", "table": "set_members",
                                "rows": [{
                                    "set_id": member["set_id"],
                                    "item_id": member["item_id"],
                                    "ordinal": member["ordinal"],
                                    "added_at": member["added_at"]}]})
            else:
                project.execute(
                    "UPDATE set_members SET item_id = ? WHERE set_id = ? AND item_id = ?",
                    (replacement, member["set_id"], member["item_id"]))
                after = {"set_id": member["set_id"], "item_id": replacement,
                         "ordinal": member["ordinal"],
                         "added_at": member["added_at"]}
                forward.append({"op": "restore_rows", "table": "set_members",
                                "rows": [after]})
                inverse.append({"op": "restore_rows", "table": "set_members",
                                "rows": [{
                                    "set_id": member["set_id"],
                                    "item_id": member["item_id"],
                                    "ordinal": member["ordinal"],
                                    "added_at": member["added_at"]}]})
    for row in project.query(
            "SELECT * FROM sets WHERE kind = 'dynamic'"):
        if row["item_id"] in ids:
            continue
        try:
            crit = json.loads(row["criteria"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(crit, dict):
            continue
        parent_val = crit.get("parent_id")
        if reassign_map and isinstance(parent_val, str) \
                and parent_val in reassign_map:
            before = dict(row)
            crit["parent_id"] = reassign_map[parent_val]
            project.execute(
                "UPDATE sets SET criteria = ?, modified_at = ? WHERE item_id = ?",
                (json.dumps(crit, ensure_ascii=False), now, row["item_id"]))
            after = dict(project.query_one(
                "SELECT * FROM sets WHERE item_id = ?", (row["item_id"],)))
            forward.append({"op": "restore_rows", "table": "sets",
                            "key": "item_id", "rows": [after]})
            inverse.append({"op": "restore_rows", "table": "sets",
                            "key": "item_id", "rows": [before]})
            summary["sets"] = summary.get("sets", 0) + 1
            continue
        if parent_val not in ids:
            continue
        before = dict(row)
        crit.pop("parent_id", None)
        project.execute(
            "UPDATE sets SET criteria = ?, modified_at = ? WHERE item_id = ?",
            (json.dumps(crit, ensure_ascii=False), now, row["item_id"]))
        after = dict(project.query_one(
            "SELECT * FROM sets WHERE item_id = ?", (row["item_id"],)))
        forward.append({"op": "restore_rows", "table": "sets",
                        "key": "item_id", "rows": [after]})
        inverse.append({"op": "restore_rows", "table": "sets",
                        "key": "item_id", "rows": [before]})
        summary["sets"] += 1

    # Saved query-result snapshots are immutable: deleting a referenced code
    # or query must not erase their captured payload.  Freshness checks
    # recompute against live data (missing ids surface as recompute_failed).
    return forward, inverse, summary


def _merge_framework_cells_before_reassign(
        project: Project, old_id: str, target_id: str, old_label: str,
        now: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Merge library summaries (and their anchors) into target column."""
    from . import framework as framework_svc
    forward: list[dict[str, Any]] = []
    inverse: list[dict[str, Any]] = []
    merged = 0
    old_rows = [dict(r) for r in project.query(
        "SELECT * FROM framework_summaries WHERE col_item_id = ? "
        "ORDER BY row_item_id", (old_id,))]
    for old in old_rows:
        existing = project.query_one(
            "SELECT * FROM framework_summaries WHERE row_item_id = ? "
            "AND col_item_id = ?", (old["row_item_id"], target_id))
        old_links = [dict(r) for r in project.query(
            "SELECT * FROM framework_summary_links WHERE row_item_id = ? "
            "AND col_item_id = ? ORDER BY id",
            (old["row_item_id"], old_id))]
        old_key = {"row_item_id": old["row_item_id"], "col_item_id": old_id}
        target_key = {"row_item_id": old["row_item_id"],
                      "col_item_id": target_id}
        if existing is not None:
            before_target = dict(existing)
            old_summary = old.get("summary") or ""
            target_summary = before_target.get("summary") or ""
            if target_summary and old_summary:
                new_summary = (target_summary
                               + f"\n\n[Merged from “{old_label}”]\n"
                               + old_summary)
                shift = len(new_summary) - len(old_summary)
            else:
                new_summary = target_summary or old_summary
                shift = (len(new_summary) - len(old_summary)
                         if target_summary and old_summary else
                         (0 if new_summary == old_summary else len(new_summary)))
            new_rev = framework_svc._next_summary_revision(
                project, old["row_item_id"], target_id,
                max(int(before_target.get("revision") or 0),
                    int(old.get("revision") or 0)))
            project.execute(
                "UPDATE framework_summaries SET summary = ?, char_count = ?, "
                "revision = ?, updated_at = ?, updated_by = NULL, "
                "human_edited = 1 WHERE row_item_id = ? AND col_item_id = ?",
                (new_summary, len(new_summary), new_rev, now,
                 old["row_item_id"], target_id))
            after_target = dict(project.query_one(
                "SELECT * FROM framework_summaries WHERE row_item_id = ? "
                "AND col_item_id = ?", (old["row_item_id"], target_id)))
            project.execute(
                "DELETE FROM framework_summaries WHERE row_item_id = ? "
                "AND col_item_id = ?", (old["row_item_id"], old_id))
            forward.append({"op": "delete_rows", "table": "framework_summaries",
                            "where": old_key})
            forward.append({"op": "update_rows", "table": "framework_summaries",
                            "values": after_target, "where": target_key})
            inverse.append({"op": "update_rows", "table": "framework_summaries",
                            "values": before_target, "where": target_key})
            inverse.append({"op": "insert_rows", "table": "framework_summaries",
                            "rows": [old]})
            moved_links = []
            for link in old_links:
                lk = dict(link)
                lk["col_item_id"] = target_id
                st = int(lk.get("summary_start") or 0) + shift
                st = max(0, min(len(new_summary), st))
                lk["summary_start"] = st
                ln = int(lk.get("summary_length") or 0)
                lk["summary_length"] = max(0, min(ln, len(new_summary) - st))
                lk["summary_quote"] = new_summary[st:st + lk["summary_length"]]
                moved_links.append(lk)
            if old_links:
                for lk in moved_links:
                    project.execute(
                        """INSERT INTO framework_summary_links
                           (id, row_item_id, col_item_id, coding_reference_id,
                            source_id, region_id, start_x, length_x,
                            summary_start, summary_length, summary_quote,
                            anchor_quote, note, created_at, created_by)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (lk["id"], lk["row_item_id"], lk["col_item_id"],
                         lk.get("coding_reference_id"), lk.get("source_id"),
                         lk.get("region_id"), lk["start_x"], lk["length_x"],
                         lk["summary_start"], lk["summary_length"],
                         lk.get("summary_quote") or "",
                         lk.get("anchor_quote") or "", lk.get("note") or "",
                         lk["created_at"], lk.get("created_by")))
                ids = [link["id"] for link in old_links]
                forward.append({"op": "delete_rows",
                                "table": "framework_summary_links",
                                "where": {"id": ids}})
                forward.append({"op": "insert_rows",
                                "table": "framework_summary_links",
                                "rows": moved_links})
                inverse.insert(0, {"op": "delete_rows",
                                   "table": "framework_summary_links",
                                   "where": {"id": ids}})
                inverse.append({"op": "insert_rows",
                                "table": "framework_summary_links",
                                "rows": old_links})
        else:
            project.execute(
                "DELETE FROM framework_summaries WHERE row_item_id = ? "
                "AND col_item_id = ?", (old["row_item_id"], old_id))
            moved = dict(old)
            moved["col_item_id"] = target_id
            moved["updated_at"] = now
            moved["revision"] = framework_svc._next_summary_revision(
                project, old["row_item_id"], target_id,
                int(old.get("revision") or 0))
            project.execute(
                """INSERT INTO framework_summaries
                   (row_item_id, col_item_id, summary, summary_format,
                    char_count, revision, updated_at, updated_by, origin,
                    ai_run_id, ai_confirmed_by, ai_confirmed_at, human_edited)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (moved["row_item_id"], target_id, moved["summary"],
                 moved["summary_format"], moved["char_count"],
                 moved["revision"], now, moved["updated_by"],
                 moved["origin"], moved["ai_run_id"],
                 moved["ai_confirmed_by"], moved["ai_confirmed_at"],
                 moved["human_edited"]))
            after_target = dict(project.query_one(
                "SELECT * FROM framework_summaries WHERE row_item_id = ? "
                "AND col_item_id = ?", (old["row_item_id"], target_id)))
            forward.append({"op": "delete_rows", "table": "framework_summaries",
                            "where": old_key})
            forward.append({"op": "insert_rows", "table": "framework_summaries",
                            "rows": [after_target]})
            inverse.append({"op": "delete_rows", "table": "framework_summaries",
                            "where": target_key})
            inverse.append({"op": "insert_rows", "table": "framework_summaries",
                            "rows": [old]})
            moved_links = []
            for link in old_links:
                lk = dict(link)
                lk["col_item_id"] = target_id
                moved_links.append(lk)
            if old_links:
                for lk in moved_links:
                    project.execute(
                        """INSERT INTO framework_summary_links
                           (id, row_item_id, col_item_id, coding_reference_id,
                            source_id, region_id, start_x, length_x,
                            summary_start, summary_length, summary_quote,
                            anchor_quote, note, created_at, created_by)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (lk["id"], lk["row_item_id"], lk["col_item_id"],
                         lk.get("coding_reference_id"), lk.get("source_id"),
                         lk.get("region_id"), lk["start_x"], lk["length_x"],
                         lk["summary_start"], lk["summary_length"],
                         lk.get("summary_quote") or "",
                         lk.get("anchor_quote") or "", lk.get("note") or "",
                         lk["created_at"], lk.get("created_by")))
                ids = [link["id"] for link in old_links]
                forward.append({"op": "delete_rows",
                                "table": "framework_summary_links",
                                "where": {"id": ids}})
                forward.append({"op": "insert_rows",
                                "table": "framework_summary_links",
                                "rows": moved_links})
                inverse.insert(0, {"op": "delete_rows",
                                   "table": "framework_summary_links",
                                   "where": {"id": ids}})
                inverse.append({"op": "insert_rows",
                                "table": "framework_summary_links",
                                "rows": old_links})
        merged += 1
    return forward, inverse, merged




def delete_code(project: Project, code_id: str, *,
                strategy: str = "delete_subtree",
                child_conflict: str = "fail",
                reassign_to: str | None = None,
                update_dependents: bool = True,
                update_autonomy_policy: bool = False,
                expected_fingerprint: str | None = None,
                user_id: str | None = None) -> dict[str, Any]:
    """Delete a code with explicit subtree/promote and reassignment semantics.

    All mutations run in one outer transaction and produce one ``code.delete``
    journal entry so Undo restores rows, configs and framework cells.  AI
    autonomy policy cleanup is explicit and intentionally not restored by Undo.
    """
    if strategy not in ("delete_subtree", "promote_children"):
        raise ValueError("strategy must be delete_subtree or promote_children")
    if child_conflict not in ("fail", "rename"):
        raise ValueError("child_conflict must be fail or rename")
    if reassign_to is not None and strategy != "promote_children":
        raise ValueError("reassign_to is only supported with promote_children")
    with project.transaction():
        code = items_svc.require(project, code_id)
        if code["type"] != ItemType.CODE:
            raise ValueError(f"item {code_id} is not a code")
        if code["system"] or code["readonly"]:
            raise PermissionError("code is read-only or system protected")
        include_children = strategy == "delete_subtree"
        target_ids = (items_svc.subtree_ids(project, code_id)
                      if include_children else [code_id])
        actual_fp = fingerprint(project, [code_id],
                                include_children=include_children,
                                reassign_to=reassign_to)
        if expected_fingerprint is not None and expected_fingerprint != actual_fp:
            raise ConflictError(
                "dependency fingerprint changed; reload preview before deleting")
        deps = dependencies(project, [code_id],
                            include_children=include_children)
        if update_dependents and deps.get("details", {}).get("ai_policy")                 and not update_autonomy_policy:
            detail = "; ".join(
                f"{k}={','.join(v)}"
                for k, v in deps["details"]["ai_policy"].items())
            raise ConflictError(
                f"dependency_blocked: autonomy policy references codes ({detail}); "
                "pass update_autonomy_policy=true to remove them explicitly")
        target: dict[str, Any] | None = None
        if reassign_to is not None:
            target = items_svc.require(project, reassign_to)
            if target["type"] != ItemType.CODE:
                raise ValueError("reassign_to must reference an existing code")
            if target.get("code_role") == "category":
                raise ValueError(
                    "code_is_category: reassign_to cannot be a category; "
                    "choose a codable theme code")
            if target["id"] in target_ids or target["id"] == code_id:
                raise ValueError("reassign_to must not be in the deleted subtree")
            if merge_ai_suggestion_conflicts(project, code_id, target["id"]):
                raise ConflictError(
                    "merge_ai_suggestion_conflict: both codes have confirmed AI "
                    "suggestions for the same passage; resolve or reject one "
                    "suggestion before merging")

        extra_forward: list[dict[str, Any]] = []
        extra_inverse: list[dict[str, Any]] = []
        reassign_map: dict[str, str] = {}
        reassign_labels: dict[str, str] = {}
        now = utcnow()
        promoted: list[str] = []
        renamed_children: list[str] = []
        reassigned_refs = 0
        deleted_duplicate_refs = 0

        if strategy == "promote_children":
            direct = items_svc.children(project, code_id)
            parent_id = code["parent_id"]
            # Existing siblings at destination, excluding the code itself.
            existing: set[str] = set()
            for sib in items_svc.children(project, parent_id):
                if sib["id"] == code_id:
                    continue
                if sib["type"] in items_svc.CODE_NAMESPACE:
                    existing.add(unicodedata.normalize(
                        "NFC", sib["name"]).casefold())
            before_rows = [dict(r) for r in project.query(
                "SELECT * FROM items WHERE parent_id = ? ORDER BY ordinal",
                (code_id,))]
            ord_row = project.query_one(
                "SELECT COALESCE(MAX(ordinal), -1) + 1 AS n FROM items "
                "WHERE parent_id IS ?", (parent_id,))
            next_ord = int(ord_row["n"])
            plans: list[tuple[dict[str, Any], str]] = []
            for child in direct:
                name = child["name"]
                folded = unicodedata.normalize("NFC", name).casefold()
                if folded in existing:
                    if child_conflict == "fail":
                        raise ConflictError(
                            "merge_child_conflict: promoted child "
                            f"{name!r} conflicts with a sibling at destination")
                    base = f"{name} (from {code['name']})"
                    candidate = base
                    counter = 2
                    while unicodedata.normalize(
                            "NFC", candidate).casefold() in existing:
                        candidate = f"{base} {counter}"
                        counter += 1
                    name = items_svc.normalize_name(candidate, kind="code")
                    folded = name.casefold()
                    renamed_children.append(name)
                existing.add(folded)
                plans.append((child, name))
            for idx, (child, name) in enumerate(plans):
                project.execute(
                    "UPDATE items SET parent_id = ?, ordinal = ?, name = ?, "
                    "modified_at = ? WHERE id = ?",
                    (parent_id, next_ord + idx, name, now, child["id"]))
                items_svc._refresh_descendant_paths(project, child["id"])
                promoted.append(child["id"])
            after_rows = [dict(r) for r in project.query(
                "SELECT * FROM items WHERE id IN ({}) ORDER BY id".format(
                    ",".join("?" for _ in before_rows)),
                [r["id"] for r in before_rows])] if before_rows else []
            if before_rows:
                extra_forward.append({
                    "op": "restore_rows", "table": "items", "rows": after_rows})
                extra_inverse.append({
                    "op": "restore_rows", "table": "items", "rows": before_rows})

        if target is not None:
            reassign_map[code_id] = target["id"]
            reassign_labels[code_id] = (code.get("hierarchical_name")
                                        or code["name"])
            fw_fwd, fw_inv, _fw_merged = \
                _merge_framework_cells_before_reassign(
                    project, code_id, target["id"],
                    reassign_labels[code_id], now)
            extra_forward.extend(fw_fwd)
            # Restore moved summaries/links only after duplicate references
            # have been reinserted and relinked rows removed during Undo.
            fw_inverse_ops = list(fw_inv)
            own_refs = [dict(r) for r in project.query(
                "SELECT * FROM coding_references WHERE code_id = ? ORDER BY id",
                (code_id,))]
            ref_before = [dict(r) for r in own_refs]
            updated_refs: list[dict[str, Any]] = []
            duplicate_ref_ids: list[str] = []
            relink_forward: list[dict[str, Any]] = []
            relink_inverse: list[dict[str, Any]] = []
            dup_suggestion_restore: list[dict[str, Any]] = []

            def _ref_identity(r: dict[str, Any]) -> tuple:
                return (r.get("source_id"), r.get("ref_type"),
                        int(r.get("start_x") or 0), int(r.get("length_x") or 0),
                        r.get("region_id") or "",
                        -1 if r.get("start_y") is None else int(r["start_y"]),
                        -1 if r.get("length_y") is None else int(r["length_y"]),
                        -1 if r.get("start_z") is None else int(r["start_z"]),
                        r.get("created_by") or "")

            # Existing target refs keyed once in memory: avoids one SQL query
            # per merged reference (CBOOK-12 large-codebook merge).
            target_ref_map: dict[tuple, dict[str, Any]] = {}
            target_ref_ai_ids: set[str] = set()
            for tr in project.query(
                    "SELECT * FROM coding_references WHERE code_id = ?",
                    (target["id"],)):
                td = dict(tr)
                target_ref_map.setdefault(_ref_identity(td), td)
                if td.get("ai_suggestion_id"):
                    target_ref_ai_ids.add(td["id"])
            _target_ids = [r["id"] for r in target_ref_map.values()]
            for _si in range(0, len(_target_ids), 400):
                _chunk = _target_ids[_si:_si + 400]
                _ph = ",".join("?" for _ in _chunk)
                for _row in project.query(
                        f"SELECT DISTINCT coding_reference_id FROM ai_suggestions "
                        f"WHERE coding_reference_id IN ({_ph})", _chunk):
                    target_ref_ai_ids.add(_row["coding_reference_id"])
            simple_update_ids: list[str] = []
            # References that own AI provenance (reverse link or suggestion
            # pointer) must never be collapsed into another reference: each
            # suggestion/status needs its own reverse-linked row.
            own_ref_ai_ids = {
                r["id"] for r in own_refs if r.get("ai_suggestion_id")}
            _own_ids = [r["id"] for r in own_refs]
            for _si in range(0, len(_own_ids), 400):
                _chunk = _own_ids[_si:_si + 400]
                _ph = ",".join("?" for _ in _chunk)
                for _row in project.query(
                        f"SELECT DISTINCT coding_reference_id FROM ai_suggestions "
                        f"WHERE coding_reference_id IN ({_ph})", _chunk):
                    own_ref_ai_ids.add(_row["coding_reference_id"])
            # Fast path when no duplicate ref has framework links, AI
            # suggestions or an AI provenance pointer to move.
            dup_needs_special = bool(
                project.scalar(
                    "SELECT 1 FROM framework_summary_links l "
                    "JOIN coding_references r ON r.id = l.coding_reference_id "
                    "WHERE r.code_id = ? LIMIT 1", (code_id,))
                or project.scalar(
                    "SELECT 1 FROM ai_suggestions s "
                    "JOIN coding_references r ON r.id = s.coding_reference_id "
                    "WHERE r.code_id = ? LIMIT 1", (code_id,))
                or project.scalar(
                    "SELECT 1 FROM coding_references WHERE code_id = ? "
                    "AND ai_suggestion_id IS NOT NULL LIMIT 1", (code_id,)))
            for ref in own_refs:
                dup = target_ref_map.get(_ref_identity(ref))
                if dup is not None and (
                        ref["id"] in own_ref_ai_ids
                        or dup["id"] in target_ref_ai_ids):
                    # Keep AI-provenance references (and independent manual
                    # evidence next to an AI-linked target) separate so
                    # rejecting a suggestion cannot delete the human coding.
                    simple_update_ids.append(ref["id"])
                    if ref["id"] in own_ref_ai_ids:
                        target_ref_ai_ids.add(ref["id"])
                    reassigned_refs += 1
                    continue
                if dup is not None and not dup_needs_special:
                    duplicate_ref_ids.append(ref["id"])
                    deleted_duplicate_refs += 1
                    continue
                if dup is not None:
                    dup_ref_before = dup
                    # Re-point summary anchors to the surviving duplicate so a
                    # reference-only link cannot trip its CHECK on delete.
                    link_before = [dict(r) for r in project.query(
                        "SELECT * FROM framework_summary_links "
                        "WHERE coding_reference_id = ? ORDER BY id",
                        (ref["id"],))]
                    if link_before:
                        project.execute(
                            "UPDATE framework_summary_links "
                            "SET coding_reference_id = ? "
                            "WHERE coding_reference_id = ?",
                            (dup["id"], ref["id"]))
                        link_after = [dict(r) for r in project.query(
                            "SELECT * FROM framework_summary_links WHERE id IN "
                            "({})".format(",".join("?" for _ in link_before)),
                            [r["id"] for r in link_before])]
                        relink_forward.append({
                            "op": "restore_rows",
                            "table": "framework_summary_links",
                            "key": "id", "rows": link_after})
                        relink_inverse.append({
                            "op": "restore_rows",
                            "table": "framework_summary_links",
                            "key": "id", "rows": link_before})
                    dup_sug_before = [dict(r) for r in project.query(
                        "SELECT * FROM ai_suggestions "
                        "WHERE coding_reference_id = ? ORDER BY id",
                        (ref["id"],))]
                    project.execute(
                        "UPDATE ai_suggestions SET coding_reference_id = ?, "
                        "code_id = ?, updated_at = ? "
                        "WHERE coding_reference_id = ?",
                        (dup["id"], target["id"], now, ref["id"]))
                    if dup_sug_before:
                        dup_sug_after = [dict(r) for r in project.query(
                            "SELECT * FROM ai_suggestions WHERE id IN ({})"
                            .format(",".join("?" for _ in dup_sug_before)),
                            [r["id"] for r in dup_sug_before])]
                        extra_forward.append({
                            "op": "restore_rows",
                            "table": "ai_suggestions",
                            "key": "id", "rows": dup_sug_after})
                        dup_suggestion_restore.extend(dup_sug_before)
                        linked_sug_ids = [
                            r["id"] for r in dup_sug_before
                            if r.get("status") == "confirmed"
                            and r.get("grounded")]
                        if linked_sug_ids and dup_ref_before.get(
                                "ai_suggestion_id") is None:
                            # Free the unique ai_suggestion_id from the
                            # reference being deleted before assigning it to
                            # the surviving duplicate (also replayed on redo).
                            project.execute(
                                "UPDATE coding_references SET ai_suggestion_id = NULL, "
                                "modified_at = ? WHERE id = ?", (now, ref["id"]))
                            extra_forward.append({
                                "op": "update_rows",
                                "table": "coding_references",
                                "values": {"ai_suggestion_id": None},
                                "where": {"id": ref["id"]}})
                            project.execute(
                                "UPDATE coding_references SET ai_suggestion_id = ?, "
                                "modified_at = ? WHERE id = ?",
                                (linked_sug_ids[0], now, dup["id"]))
                            dup_ref_after = dict(project.query_one(
                                "SELECT * FROM coding_references WHERE id = ?",
                                (dup["id"],)))
                            extra_forward.append({
                                "op": "restore_rows",
                                "table": "coding_references", "key": "id",
                                "rows": [dup_ref_after]})
                            extra_inverse.append({
                                "op": "restore_rows",
                                "table": "coding_references", "key": "id",
                                "rows": [dup_ref_before]})
                    project.execute(
                        "DELETE FROM coding_references WHERE id = ?",
                        (ref["id"],))
                    duplicate_ref_ids.append(ref["id"])
                    deleted_duplicate_refs += 1
                else:
                    simple_update_ids.append(ref["id"])
                    if ref["id"] in own_ref_ai_ids:
                        target_ref_ai_ids.add(ref["id"])
                    target_ref_map.setdefault(_ref_identity(ref), ref)
                    reassigned_refs += 1
            if duplicate_ref_ids and not dup_needs_special:
                for start_i in range(0, len(duplicate_ref_ids), 400):
                    chunk = duplicate_ref_ids[start_i:start_i + 400]
                    project.conn.executemany(
                        "DELETE FROM coding_references WHERE id = ?",
                        [(rid,) for rid in chunk])
            # Bulk UPDATE + one read per chunk (avoids per-row round trips).
            for start_i in range(0, len(simple_update_ids), 400):
                chunk = simple_update_ids[start_i:start_i + 400]
                project.conn.executemany(
                    "UPDATE coding_references SET code_id = ?, "
                    "modified_at = ? WHERE id = ?",
                    [(target["id"], now, rid) for rid in chunk])
                ph = ",".join("?" for _ in chunk)
                updated_refs.extend(dict(r) for r in project.query(
                    f"SELECT * FROM coding_references WHERE id IN ({ph})",
                    chunk))
            if updated_refs:
                extra_forward.append({
                    "op": "restore_rows", "table": "coding_references",
                    "key": "id", "rows": updated_refs})
            if relink_forward:
                extra_forward.extend(relink_forward)
            if duplicate_ref_ids:
                extra_forward.append({
                    "op": "delete_rows", "table": "coding_references",
                    "where": {"id": duplicate_ref_ids}})
                dup_rows = [r for r in ref_before
                            if r["id"] in set(duplicate_ref_ids)]
                extra_inverse.append({
                    "op": "insert_rows", "table": "coding_references",
                    "rows": dup_rows})
                if relink_inverse:
                    extra_inverse.extend(relink_inverse)
                # Restore duplicate-ref AI suggestions only after the deleted
                # reference row has been reinserted (FK integrity on Undo).
                if dup_suggestion_restore:
                    extra_inverse.append({
                        "op": "restore_rows", "table": "ai_suggestions",
                        "key": "id", "rows": dup_suggestion_restore})
            # Restore the pre-delete code_id of surviving (non-duplicate)
            # references during Undo.
            survivor_before = [r for r in ref_before
                               if r["id"] not in set(duplicate_ref_ids)]
            if survivor_before:
                extra_inverse.append({
                    "op": "restore_rows", "table": "coding_references",
                    "key": "id", "rows": survivor_before})
            # AI suggestions, annotations and links follow the reassignment.
            sug_before = [dict(r) for r in project.query(
                "SELECT * FROM ai_suggestions WHERE code_id = ?", (code_id,))]
            if sug_before:
                project.execute(
                    "UPDATE ai_suggestions SET code_id = ?, updated_at = ? "
                    "WHERE code_id = ?", (target["id"], now, code_id))
                sug_after = [dict(r) for r in project.query(
                    "SELECT * FROM ai_suggestions WHERE id IN ({})".format(
                        ",".join("?" for _ in sug_before)),
                    [r["id"] for r in sug_before])]
                extra_forward.append({
                    "op": "restore_rows", "table": "ai_suggestions",
                    "rows": sug_after})
                extra_inverse.append({
                    "op": "restore_rows", "table": "ai_suggestions",
                    "rows": sug_before})
            ann_before = [dict(r) for r in project.query(
                "SELECT * FROM annotations WHERE item_id = ?", (code_id,))]
            if ann_before:
                project.execute(
                    "UPDATE annotations SET item_id = ?, modified_at = ? "
                    "WHERE item_id = ?", (target["id"], now, code_id))
                ann_after = [dict(r) for r in project.query(
                    "SELECT * FROM annotations WHERE id IN ({})".format(
                        ",".join("?" for _ in ann_before)),
                    [r["id"] for r in ann_before])]
                extra_forward.append({
                    "op": "restore_rows", "table": "annotations",
                    "key": "id", "rows": ann_after})
                extra_inverse.append({
                    "op": "restore_rows", "table": "annotations",
                    "key": "id", "rows": ann_before})
            link_before = [dict(r) for r in project.query(
                "SELECT * FROM links WHERE from_item_id = ? OR to_item_id = ?",
                (code_id, code_id))]
            if link_before:
                project.execute(
                    "UPDATE links SET from_item_id = ?, modified_at = ? "
                    "WHERE from_item_id = ?", (target["id"], now, code_id))
                project.execute(
                    "UPDATE links SET to_item_id = ?, modified_at = ? "
                    "WHERE to_item_id = ?", (target["id"], now, code_id))
                link_after = [dict(r) for r in project.query(
                    "SELECT * FROM links WHERE id IN ({})".format(
                        ",".join("?" for _ in link_before)),
                    [r["id"] for r in link_before])]
                extra_forward.append({
                    "op": "restore_rows", "table": "links",
                    "key": "id", "rows": link_after})
                extra_inverse.append({
                    "op": "restore_rows", "table": "links",
                    "key": "id", "rows": link_before})
            if fw_inverse_ops:
                extra_inverse.extend(fw_inverse_ops)

        if strategy == "delete_subtree":
            deleted_reference_count = int(project.scalar(
                "SELECT COUNT(*) FROM coding_references WHERE code_id IN ({})".format(
                    ",".join("?" for _ in target_ids)), target_ids) or 0)
        elif target is not None:
            deleted_reference_count = 0
        else:
            deleted_reference_count = int(project.scalar(
                "SELECT COUNT(*) FROM coding_references WHERE code_id = ?",
                (code_id,)) or 0)
        if target is not None and update_autonomy_policy:
            # Merge/reassign keeps the policy meaningful: ids of the merged
            # code are rewritten to the surviving target (deny wins on
            # conflict) instead of silently disappearing.
            from . import ai_autonomy as ai_auto_svc
            ai_auto_svc.rewrite_code_references(
                project, {code_id: target["id"]}, user_id=user_id,
                denied_wins=True)
        result = items_svc.delete(
            project, code_id,
            update_autonomy_policy=update_autonomy_policy,
            user_id=user_id,
            extra_forward_ops=extra_forward if update_dependents else None,
            extra_inverse_ops=extra_inverse if update_dependents else None,
            extra_detail={
                "strategy": strategy,
                "child_conflict": child_conflict,
                "promoted_children": promoted,
                "renamed_children": renamed_children,
                "reassigned_to": target["id"] if target else None,
                "reassigned_references": reassigned_refs,
                "deleted_duplicate_references": deleted_duplicate_refs,
                "saved_queries_untouched": len(deps["details"]["saved_queries"]),
                "user_id": user_id,
            },
            command_type="code.delete",
            event_type="code.deleted",
            reassign_map=reassign_map if update_dependents else None,
            reassign_labels=reassign_labels if update_dependents else None,
        )
        return {
            **result,
            "strategy": strategy,
            "deleted_codes": result.get("deleted_ids") or [],
            "deleted_references": deleted_reference_count,
        }


def preview_delete(project: Project, code_id: str, *,
                   strategy: str = "delete_subtree",
                   reassign_to: str | None = None,
                   child_conflict: str = "fail") -> dict[str, Any]:
    """Read-only delete preview used by API/CLI/UI confirmation dialogs."""
    code = items_svc.require(project, code_id)
    if code["type"] != ItemType.CODE:
        raise ValueError(f"item {code_id} is not a code")
    if strategy not in ("delete_subtree", "promote_children"):
        raise ValueError("strategy must be delete_subtree or promote_children")
    if child_conflict not in ("fail", "rename"):
        raise ValueError("child_conflict must be fail or rename")
    if reassign_to is not None and strategy != "promote_children":
        raise ValueError("reassign_to is only supported with promote_children")
    if reassign_to is not None:
        target = items_svc.require(project, reassign_to)
        if target["type"] != ItemType.CODE:
            raise ValueError("reassign_to must reference an existing code")
        if target.get("code_role") == "category":
            raise ValueError(
                "code_is_category: reassign_to cannot be a category; "
                "choose a codable theme code")
        if target["id"] == code_id:
            raise ValueError("reassign_to must not be the same code")
    include_children = strategy == "delete_subtree"
    target = (items_svc.subtree_ids(project, code_id)
              if include_children else [code_id])
    deps = dependencies(project, [code_id], include_children=include_children)
    fp = fingerprint(project, [code_id], include_children=include_children,
                     reassign_to=reassign_to)
    children = items_svc.children(project, code_id)
    warnings = list(deps.get("warnings") or [])
    blockers = list(deps.get("blockers") or [])
    if reassign_to is not None and strategy == "promote_children":
        if merge_ai_suggestion_conflicts(project, code_id, reassign_to):
            blockers.append("merge_ai_suggestion_conflict")
    if strategy == "promote_children" and reassign_to is None:
        warnings.append("own_references_will_be_deleted")
    return {
        "code": {
            "id": code["id"], "name": code["name"],
            "hierarchical_name": code.get("hierarchical_name"),
        },
        "strategy": strategy,
        "child_conflict": child_conflict,
        "reassign_to": reassign_to,
        "counts": {
            **deps["counts"],
            "sources": int(project.scalar(
                "SELECT COUNT(DISTINCT source_id) FROM coding_references "
                "WHERE code_id IN ({})".format(
                    ",".join("?" for _ in target) or "NULL"),
                target) or 0) if target else 0,
            "children": len(children),
            "links": deps["details"]["links"]["count"],
            "annotations": deps["details"]["annotations"],
            "saved_queries": len(deps["details"]["saved_queries"]),
            "sets": len(deps["details"]["sets"]),
            "matrices": len(deps["details"]["matrices"]),
            "framework_matrices": len(deps["details"]["framework_matrices"]),
        },
        "dependents": deps["details"],
        "warnings": sorted(set(warnings)),
        "blockers": blockers,
        "can_delete": not blockers,
        "fingerprint": fp,
    }


# -- Split code (GAP-CBOOK-06) ---------------------------------------------

_SPLIT_MAX_CODES = 20
_SPLIT_QUOTE_CAP = 500


def _split_refs(project: Project, code_id: str) -> list[dict[str, Any]]:
    return [dict(r) for r in project.query(
        """SELECT * FROM coding_references WHERE code_id = ?
           ORDER BY source_id, COALESCE(start_x, 0), COALESCE(start_y, 0),
                    COALESCE(start_z, 0), id""", (code_id,))]


def _split_plan_payload(ctx: dict[str, Any]) -> dict[str, Any]:
    return {
        "new_codes": [
            {"ref": c.get("ref"), "name": c.get("name"),
             "description": c.get("description") or "",
             "color_argb": c.get("color_argb")}
            for c in ctx.get("new_codes") or []],
        "mode": ctx.get("mode"), "default": ctx.get("default"),
        "parent_id": ctx.get("parent_id"),
    }


def _split_fingerprint(project: Project, code: dict[str, Any],
                       refs: list[dict[str, Any]],
                       *, plan: dict[str, Any] | None = None) -> str:
    from . import privacy_guard as privacy_guard_svc
    source_hashes: dict[str, str] = {}
    for sid in sorted({r["source_id"] for r in refs}):
        row = project.query_one(
            "SELECT plain_text FROM sources WHERE item_id = ?", (sid,))
        source_hashes[sid] = hashlib.sha256(
            ((row["plain_text"] if row else "") or "").encode("utf-8")
        ).hexdigest()
    region_hashes: dict[str, str] = {}
    for rid in sorted({r["region_id"] for r in refs if r.get("region_id")}):
        row = project.query_one(
            "SELECT text FROM regions WHERE id = ?", (rid,))
        region_hashes[rid] = hashlib.sha256(
            ((row["text"] if row else "") or "").encode("utf-8")
        ).hexdigest()
    payload = {
        "code": {
            "id": code["id"], "name": code["name"],
            "code_role": code.get("code_role") or "theme",
            "parent_id": code.get("parent_id"),
            "description": code.get("description") or "",
            "modified_at": code.get("modified_at") or "",
        },
        "refs": sorted(
            [r["id"], r.get("modified_at") or "", r["code_id"],
             r["source_id"], r.get("region_id") or "",
             r.get("ref_type") or "coding", r.get("start_x", 0),
             r.get("length_x", 0), r.get("start_y"), r.get("length_y"),
             r.get("start_z"), r.get("created_by") or "",
             r.get("ai_suggestion_id") or ""] for r in refs),
        "sources": source_hashes,
        "regions": region_hashes,
        "privacy_revision": privacy_guard_svc.privacy_revision(project),
    }
    if plan is not None:
        # The proposed split plan is part of what the user reviewed: renaming
        # or recolouring a target after preview must invalidate confirmation.
        payload["plan"] = plan
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _split_context(
    project: Project, code_id: str, new_codes: Any, *,
    mode: str, default: str | None, parent_id: str | None,
) -> dict[str, Any]:
    if not isinstance(code_id, str) or not code_id.strip():
        raise ValueError("code_id must be a non-empty string")
    code = items_svc.require(project, code_id)
    if code.get("type") != ItemType.CODE:
        raise ValueError(f"item {code_id} is not a code")
    if mode not in ("category", "independent"):
        raise ValueError("mode must be 'category' or 'independent'")
    if default is None:
        default = "unassigned" if mode == "category" else "keep"
    if mode == "category":
        if default not in ("unassigned", "first"):
            raise ValueError("default must be 'unassigned' or 'first' in category mode")
        dest_parent: str | None = code_id
    else:
        if default not in ("keep", "first"):
            raise ValueError("default must be 'keep' or 'first' in independent mode")
        dest_parent = parent_id or code.get("parent_id")
        if parent_id is not None:
            if not isinstance(parent_id, str) or not parent_id.strip():
                raise ValueError("parent_id must be a non-empty string or null")
            parent = items_svc.require(project, parent_id)
            if parent.get("type") not in (ItemType.FOLDER, ItemType.CODE):
                raise ValueError("a code's parent must be a folder or another code")
            if parent_id in set(items_svc.subtree_ids(project, code_id)):
                raise ValueError("cannot place new codes inside the source code's subtree")
    blockers: list[str] = []
    if code.get("code_role") == "category":
        blockers.append("source_is_category")
    if code.get("system") or code.get("readonly"):
        blockers.append("source_readonly_or_system")

    if not isinstance(new_codes, (list, tuple)):
        raise ValueError("new_codes must be a list")
    if not _SPLIT_MAX_CODES >= len(new_codes) >= 2:
        raise ValueError(
            f"new_codes must contain between 2 and {_SPLIT_MAX_CODES} codes")
    sibling_rows = project.query(
        "SELECT name FROM items WHERE parent_id IS ? AND type IN ('code', 'folder')",
        (dest_parent,))
    sibling_names = {(r["name"] or "").casefold() for r in sibling_rows}
    normalized: list[dict[str, Any]] = []
    used_refs: set[str] = set()
    used_names: set[str] = set()
    for idx, raw in enumerate(new_codes):
        if not isinstance(raw, dict):
            raise ValueError("each new code must be an object")
        unknown = sorted(set(raw.keys()) - {"ref", "name", "description", "color_argb"})
        if unknown:
            raise ValueError("unknown new code field(s): " + ", ".join(unknown))
        name = items_svc.normalize_name(raw.get("name") or "", kind="code")
        folded = name.casefold()
        if folded in used_names:
            raise ValueError(f"duplicate new code name: {name}")
        if folded in sibling_names:
            raise ValueError(f"code_name_duplicate: {name!r} already exists at the destination")
        if mode == "category" and folded == "unassigned":
            raise ValueError("code name 'Unassigned' is reserved for the default bucket")
        used_names.add(folded)
        ref = raw.get("ref")
        if ref is None:
            ref = f"n{idx + 1}"
        if not isinstance(ref, str) or not ref.strip():
            raise ValueError("new code ref must be a non-empty string")
        ref = ref.strip()
        if ref in used_refs:
            raise ValueError(f"duplicate new code ref: {ref}")
        if ref.casefold() in ("original", "unassigned"):
            raise ValueError(f"new code ref is reserved: {ref}")
        used_refs.add(ref)
        description = raw.get("description", "")
        if description is None:
            description = ""
        if not isinstance(description, str):
            raise ValueError("description must be a string")
        if len(description) > 20000:
            raise ValueError("description must be at most 20000 characters")
        color = raw.get("color_argb")
        if color is not None and (isinstance(color, bool)
                or not isinstance(color, int) or not 0 <= color <= 0xFFFFFFFF):
            raise ValueError("color_argb must be an integer 0..4294967295 or null")
        normalized.append({
            "ref": ref, "name": name, "description": description,
            "color_argb": color,
        })
    refs = _split_refs(project, code_id)
    return {
        "code": code, "refs": refs, "new_codes": normalized,
        "mode": mode, "default": default, "parent_id": dest_parent,
        "blockers": blockers,
    }


def _split_dependency_summary(project: Project, code_id: str) -> dict[str, Any]:
    deps = dependencies(project, [code_id], include_children=False)
    details = deps.get("details") or {}
    return {
        key: len(details.get(key) or [])
        for key in ("matrices", "framework_matrices", "saved_queries",
                    "sets", "query_results", "reports")
        if details.get(key)
    }


def preview_split(
    project: Project, code_id: str, new_codes: Any, *,
    mode: str = "category", default: str | None = None,
    parent_id: str | None = None, page: int = 1, page_size: int = 200,
) -> dict[str, Any]:
    """Read-only validation and passage listing for splitting a code."""
    from . import ai_identity as identity_svc
    from . import coding as coding_svc
    from . import privacy_guard as privacy_guard_svc
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise ValueError("page must be a positive integer")
    if isinstance(page_size, bool) or not isinstance(page_size, int) \
            or not 1 <= page_size <= 1000:
        raise ValueError("page_size must be an integer 1..1000")
    ctx = _split_context(project, code_id, new_codes, mode=mode,
                         default=default, parent_id=parent_id)
    code = ctx["code"]
    refs = ctx["refs"]
    annotated = identity_svc.filter_references(project, refs, "all")
    items_out: list[dict[str, Any]] = []
    start = (page - 1) * page_size
    for ref in annotated[start:start + page_size]:
        full_text = coding_svc.coded_text(project, ref)
        items_out.append({
            "id": ref["id"], "source_id": ref["source_id"],
            "source_name": ref.get("source_name"),
            "source_path": ref.get("source_path"),
            "region_id": ref.get("region_id"),
            "ref_type": ref.get("ref_type") or "coding",
            "start_x": ref.get("start_x", 0), "length_x": ref.get("length_x", 0),
            "start_y": ref.get("start_y"), "length_y": ref.get("length_y"),
            "start_z": ref.get("start_z"),
            "coded_text": full_text[:_SPLIT_QUOTE_CAP],
            "quote_truncated": len(full_text) > _SPLIT_QUOTE_CAP,
            "created_by": ref.get("created_by"),
            "coder_name": ref.get("coder_name") or "",
            "is_ai": bool(ref.get("is_ai")),
            "created_at": ref.get("created_at"),
            "anchor_state": ref.get("anchor_state") or "ok",
        })
    by_coder: dict[str, int] = {}
    for ref in annotated:
        label = ref.get("coder_name") or ("AI coder" if ref.get("is_ai") else "Unattributed")
        by_coder[label] = by_coder.get(label, 0) + 1
    blockers = list(ctx["blockers"])
    if mode == "category":
        from . import qql as qql_svc
        source_path = code.get("hierarchical_name") or code["name"]
        preview_refs: list[str] = []
        preview_names: set[str] = set()
        for spec in ctx["new_codes"]:
            path = f"{source_path}\\{spec['name']}" if source_path else spec["name"]
            preview_refs.append(path.replace("\\", "\\\\").replace('"', '\\"'))
            preview_names.add(path.casefold())
        if ctx["default"] == "unassigned":
            taken = {r["name"].casefold() for r in project.query(
                "SELECT name FROM items WHERE parent_id = ? "
                "AND type IN ('code', 'folder')", (code_id,))}
            taken.update(spec["name"].casefold() for spec in ctx["new_codes"])
            uname = "Unassigned"
            n = 2
            while uname.casefold() in taken:
                uname = f"Unassigned {n}"
                n += 1
            upath = f"{source_path}\\{uname}" if source_path else uname
            preview_refs.append(upath.replace("\\", "\\\\").replace('"', '\\"'))
            preview_names.add(upath.casefold())
        synthetic = (preview_refs, preview_names)
        fake_children = ["0" * 36] * (
            len(ctx["new_codes"])
            + (1 if ctx["default"] == "unassigned" else 0))
        for qrow in project.query(
                "SELECT q.item_id, i.name, q.query_type, q.criteria "
                "FROM queries q JOIN items i ON i.id = q.item_id"):
            try:
                qcrit = json.loads(qrow["criteria"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(qcrit, dict):
                continue
            if qrow["query_type"] == "qql":
                if not isinstance(qcrit.get("expression"), str):
                    continue
                new_expr = _split_rewrite_qql_expression(
                    project, qcrit["expression"], code_id, [],
                    qql_children=synthetic)
                if new_expr == qcrit["expression"]:
                    continue
                try:
                    qql_svc._tokenize(new_expr)
                    depth = 0
                    max_depth = 0
                    in_quote: str | None = None
                    escaped = False
                    for ch in new_expr:
                        if in_quote is not None:
                            if escaped:
                                escaped = False
                            elif ch == "\\":
                                escaped = True
                            elif ch == in_quote:
                                in_quote = None
                            continue
                        if ch in ("\"", "'"):
                            in_quote = ch
                        elif ch == "(":
                            depth += 1
                            max_depth = max(max_depth, depth)
                        elif ch == ")":
                            depth -= 1
                    if max_depth > 50 or depth != 0:
                        raise ValueError("QQL nesting exceeds limit")
                except Exception:
                    if "saved_query_rewrite_limit" not in blockers:
                        blockers.append("saved_query_rewrite_limit")
                continue
            new_crit, ch = _split_rewrite_criteria(
                qcrit, code_id, fake_children)
            if ch and not _split_criteria_within_limits(new_crit):
                if "saved_query_rewrite_limit" not in blockers:
                    blockers.append("saved_query_rewrite_limit")
    dep_summary = _split_dependency_summary(project, code_id)
    warnings: list[str] = []
    if dep_summary:
        warnings.append(
            "dependent_analyses_rollup" if mode == "category"
            else "source_used_in_saved_analyses")
    return {
        "code": {
            "id": code["id"], "name": code["name"],
            "path": code.get("hierarchical_name") or code["name"],
            "role": code.get("code_role") or "theme",
            "parent_id": code.get("parent_id"),
            "description": code.get("description") or "",
            "ref_counts": {"own": len(refs)},
        },
        "new_codes": ctx["new_codes"],
        "mode": ctx["mode"], "default": ctx["default"],
        "parent_id": ctx["parent_id"],
        "refs": {
            "total": len(refs), "page": page, "page_size": page_size,
            "items": items_out,
            "ai_count": sum(1 for r in annotated if r.get("is_ai")),
            "coders": sorted(by_coder), "by_coder": by_coder,
        },
        "dependents": dep_summary,
        "can_split": not blockers,
        "blockers": blockers,
        "warnings": warnings,
        "fingerprint": _split_fingerprint(
            project, code, refs, plan=_split_plan_payload(ctx)),
        "privacy_revision": privacy_guard_svc.privacy_revision(project),
    }


def _resolve_split_targets(
    to: Any, *, mode: str, new_codes: list[dict[str, Any]],
) -> list[Any]:
    if not isinstance(to, list) or not to:
        raise ValueError("assignment target list must not be empty")
    refs = [spec["ref"] for spec in new_codes]
    out: list[Any] = []
    for raw in to:
        if isinstance(raw, bool):
            raise ValueError("invalid assignment target")
        if isinstance(raw, int):
            if not 0 <= raw < len(new_codes):
                raise ValueError(f"assignment target index out of range: {raw}")
            target: Any = raw
        elif isinstance(raw, str):
            value = raw.strip()
            if value == "original":
                if mode == "category":
                    raise ValueError(
                        "original is not a valid target in category mode")
                target = "original"
            elif value == "unassigned":
                if mode != "category":
                    raise ValueError(
                        "unassigned is not a valid target in independent mode")
                target = "unassigned"
            elif value in refs:
                target = refs.index(value)
            else:
                raise ValueError(f"unknown assignment target: {raw!r}")
        else:
            raise ValueError("invalid assignment target")
        if target in out:
            raise ValueError("duplicate assignment target")
        out.append(target)
    return out


def _split_duplicate_exists(
    project: Project, code_id: str, ref: dict[str, Any],
) -> bool:
    params = (
        code_id, ref["source_id"], ref.get("region_id"),
        ref.get("ref_type") or "coding", ref.get("start_x", 0),
        ref.get("length_x", 0), ref.get("start_y"), ref.get("length_y"),
        ref.get("start_z"), ref.get("created_by"),
    )
    row = project.query_one(
        """SELECT id FROM coding_references
           WHERE code_id = ? AND source_id = ?
             AND COALESCE(region_id, '') = COALESCE(?, '')
             AND COALESCE(ref_type, 'coding') = ?
             AND start_x = ? AND length_x = ?
             AND COALESCE(start_y, -2147483648) = COALESCE(?, -2147483648)
             AND COALESCE(length_y, -2147483648) = COALESCE(?, -2147483648)
             AND COALESCE(start_z, -2147483648) = COALESCE(?, -2147483648)
             AND COALESCE(created_by, '') = COALESCE(?, '')
             AND ai_suggestion_id IS NULL
           LIMIT 1""", params)
    return row is not None


def _split_expand_ids(ids: list[str], code_id: str,
                      child_ids: list[str]) -> list[str]:
    out: list[str] = []
    for cid in ids:
        candidates = [cid, *child_ids] if cid == code_id else [cid]
        for candidate in candidates:
            if candidate not in out:
                out.append(candidate)
    return out


def _split_rewrite_config(
    node: Any, code_id: str, child_ids: list[str],
) -> tuple[Any, bool]:
    """Route exact references to the split code through its new subcodes.

    Existing descendants are never pulled into analyses that previously
    excluded them; descriptors that already included subcodes stay unchanged
    so their existing roll-up semantics continue.
    """
    changed = False
    if isinstance(node, dict):
        kind = node.get("kind")
        if kind in (None, "code", "codes"):
            raw_ids = node.get("ids")
            id_match = node.get("id") == code_id
            ids_match = isinstance(raw_ids, list) and code_id in raw_ids
            if id_match or ids_match:
                include_children = bool(node.get("include_children", False))
                if id_match and include_children:
                    # Singular id with subtree expansion already includes
                    # pre-existing descendants and will include new subcodes.
                    pass
                elif id_match:
                    # id is authoritative when include_children is false; ignore
                    # any stale ids list (it may include unrelated codes).
                    node.pop("id", None)
                    node["ids"] = _split_expand_ids(
                        [code_id], code_id, child_ids)
                    changed = True
                elif isinstance(raw_ids, list) and ids_match:
                    # ids-only descriptors are exact in the matrix resolver;
                    # route references through the split code's new subcodes.
                    new_ids = _split_expand_ids(raw_ids, code_id, child_ids)
                    if new_ids != raw_ids:
                        node["ids"] = new_ids
                        changed = True
        for key in list(node.keys()):
            new_value, child_changed = _split_rewrite_config(
                node[key], code_id, child_ids)
            if child_changed:
                node[key] = new_value
                changed = True
    elif isinstance(node, list):
        for idx, child in enumerate(node):
            new_value, child_changed = _split_rewrite_config(
                child, code_id, child_ids)
            if child_changed:
                node[idx] = new_value
                changed = True
    return node, changed


def _split_rewrite_criteria(
    node: Any, code_id: str, child_ids: list[str],
) -> tuple[Any, bool]:
    """Route exact coding-query references to the split code's new subcodes.

    Other codes and pre-existing descendants stay exact; nodes that already
    included children are left untouched.
    """
    changed = False
    if isinstance(node, dict):
        if node.get("code_id") == code_id:
            if node.get("include_children", True) is False and child_ids:
                # After a category split the original code is a non-codable
                # category; its references all live on the new subcodes
                # (including the Unassigned bucket), so route the leaf
                # directly to them instead of keeping an invalid exact leaf.
                extra = {k: v for k, v in node.items()
                         if k not in ("code_id", "include_children")}
                return {
                    **extra,
                    "codes": list(child_ids),
                    "include_children": False,
                }, True
        codes = node.get("codes")
        if isinstance(codes, list) and code_id in codes and child_ids:
            changed_children = bool(node.get("include_children", True))
            if not changed_children:
                others = [cid for cid in codes if cid != code_id]
                expanded: list[str] = []
                for cid in others:
                    if cid not in expanded:
                        expanded.append(cid)
                for ch in child_ids:
                    if ch not in expanded:
                        expanded.append(ch)
                extra = {k: v for k, v in node.items()
                         if k not in ("codes", "include_children")}
                if len(expanded) <= 1000:
                    return {
                        **extra,
                        "codes": expanded,
                        "include_children": False,
                    }, True
                # Keep each leaf <=1000 codes by splitting the exact query
                # into OR(existing-others leaf, new child codes leaf).
                children = list(child_ids)
                if others:
                    return {
                        "op": "OR",
                        "children": [
                            {"codes": others, "include_children": False},
                            {"codes": children, "include_children": False},
                        ],
                    }, True
                return {
                    **extra,
                    "codes": children,
                    "include_children": False,
                }, True
        for key in list(node.keys()):
            new_value, child_changed = _split_rewrite_criteria(
                node[key], code_id, child_ids)
            if child_changed:
                node[key] = new_value
                changed = True
    elif isinstance(node, list):
        for idx, child in enumerate(node):
            new_value, child_changed = _split_rewrite_criteria(
                child, code_id, child_ids)
            if child_changed:
                node[idx] = new_value
                changed = True
    return node, changed


_QQL_CODE_RE = re.compile(
    r"(?i)\b(code_exact|code)\s*\(\s*"
    + r'(?:"((?:[^"\\]|\\.)*)"'
    + r"|'((?:[^'\\]|\\.)*)')"
    + r"(?:\s*,\s*(true|false))?\s*\)"
)


def _split_resolve_qql_code(project: Project, needle: str,
                            child_ids: list[str]) -> str | None:
    """Resolve a QQL code reference against the pre-split codebook."""
    needle = needle.strip()
    if not needle:
        return None
    excluded = set(child_ids)
    rows = [dict(r) for r in project.query(
        "SELECT id, name, hierarchical_name FROM items WHERE type = 'code'")
        if r["id"] not in excluded]
    if re.fullmatch(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
            r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", needle):
        matches = [r for r in rows if r["id"].casefold() == needle.casefold()]
        return matches[0]["id"] if len(matches) == 1 else None
    exact = [r for r in rows if r["name"] == needle
             or (r["hierarchical_name"] or "") == needle]
    if exact:
        return exact[0]["id"] if len(exact) == 1 else None
    folded = needle.casefold()
    matches = [r for r in rows if r["name"].casefold() == folded
               or (r["hierarchical_name"] or "").casefold() == folded]
    if len(matches) == 1:
        return matches[0]["id"]
    return None


def _split_qql_child_conflict(needle: str, child_names: set[str]) -> bool:
    folded = needle.strip().casefold()
    return bool(folded) and folded in child_names


def _split_qql_inputs_actual(
    project: Project, child_ids: list[str],
) -> tuple[list[str], set[str]]:
    refs: list[str] = []
    names: set[str] = set()
    for cid in child_ids:
        item = items_svc.get(project, cid)
        if item is None:
            continue
        path = item.get("hierarchical_name") or item["name"]
        escaped = path.replace("\\", "\\\\").replace('"', '\\"')
        if escaped not in refs:
            refs.append(escaped)
        names.add((item.get("name") or "").casefold())
        names.add(path.casefold())
    return refs, names


def _split_rewrite_qql_expression(
    project: Project, expression: str, code_id: str,
    child_ids: list[str], *,
    qql_children: tuple[list[str], set[str]] | None = None,
    mode: str = "category",
) -> str:
    if not child_ids and qql_children is None:
        return expression
    if not isinstance(expression, str):
        return expression
    if qql_children is not None:
        child_refs, child_names = qql_children
    else:
        child_refs, child_names = _split_qql_inputs_actual(project, child_ids)
    if not child_refs:
        return expression

    def unescape(raw: str) -> str:
        out: list[str] = []
        i = 0
        while i < len(raw):
            if raw[i] == "\\" and i + 1 < len(raw) \
                    and raw[i + 1] in "\\\"'":
                out.append(raw[i + 1])
                i += 2
            else:
                out.append(raw[i])
                i += 1
        return "".join(out)

    def repl(match: Any) -> str:
        fn = match.group(1).lower()
        raw = match.group(2) if match.group(2) is not None else match.group(3)
        arg = match.group(4)
        exact = fn == "code_exact" or (
            arg is not None and arg.lower() == "false")
        needle = unescape(raw or "")
        target = _split_resolve_qql_code(
            project, needle, [] if qql_children is not None else child_ids)
        if target is None:
            return match.group(0)
        if target != code_id:
            if _split_qql_child_conflict(needle, child_names):
                return (f'code_exact("{target}")' if exact
                        else f'code("{target}")')
            return match.group(0)
        if mode == "independent":
            return (f'code_exact("{code_id}")' if exact
                    else f'code("{code_id}")')
        if not exact:
            return f'code("{code_id}")'
        return "(" + " OR ".join(
            f'code_exact("{ref}")' for ref in child_refs) + ")"

    return _QQL_CODE_RE.sub(repl, expression)


def _split_criteria_within_limits(criteria: Any) -> bool:
    """Structural mirror of saved-query limits (size/nodes/depth/leaf size)."""
    from . import saved_queries as saved_queries_svc
    try:
        raw = json.dumps(criteria, ensure_ascii=False)
    except (TypeError, ValueError):
        return False
    if len(raw) > saved_queries_svc.MAX_CRITERIA_BYTES:
        return False
    if isinstance(criteria, dict) and isinstance(
            criteria.get("criteria"), dict):
        criteria = criteria["criteria"]

    def walk(node: Any, depth: int) -> int | None:
        if depth > saved_queries_svc.MAX_CRITERIA_DEPTH:
            return None
        if not isinstance(node, dict):
            return None
        count = 1
        if node.get("op") is not None:
            children = node.get("children")
            if not isinstance(children, list) or not children \
                    or len(children) > 1000:
                return None
            for child in children:
                child_count = walk(child, depth + 1)
                if child_count is None:
                    return None
                count += child_count
        else:
            codes = node.get("codes")
            if isinstance(codes, list) and len(codes) > 1000:
                return None
        if count > saved_queries_svc.MAX_CRITERIA_NODES:
            return None
        return count

    total = walk(criteria, 0)
    return total is not None and total <= saved_queries_svc.MAX_CRITERIA_NODES


def _split_rewrite_dependents(
    project: Project, code_id: str, child_ids: list[str], now: str,
    forward_ops: list[dict[str, Any]],
    inverse_ops: list[dict[str, Any]], *, mode: str = "category",
) -> dict[str, list[str]]:
    """Keep saved matrix/coding-query analyses showing the same references
    after the original code becomes a category (roll-ups include children)."""
    updated: dict[str, list[str]] = {"matrices": [], "queries": []}
    matrix_rows = ([dict(r) for r in project.query(
        "SELECT * FROM matrices ORDER BY item_id")]
        if mode == "category" else [])
    for row in matrix_rows:
        try:
            config = json.loads(row["config"] or "{}")
        except (TypeError, ValueError):
            continue
        new_config, changed = _split_rewrite_config(
            config, code_id, child_ids)
        if not changed:
            continue
        project.execute(
            "UPDATE matrices SET config = ?, modified_at = ? WHERE item_id = ?",
            (json.dumps(new_config, ensure_ascii=False), now, row["item_id"]))
        after = [dict(project.query_one(
            "SELECT * FROM matrices WHERE item_id = ?", (row["item_id"],)))]
        forward_ops.append({
            "op": "restore_rows", "table": "matrices",
            "key": "item_id", "rows": after})
        inverse_ops.append({
            "op": "restore_rows", "table": "matrices",
            "key": "item_id", "rows": [row]})
        updated["matrices"].append(row["item_id"])
    for row in [dict(r) for r in project.query(
            "SELECT * FROM queries ORDER BY item_id")]:
        try:
            criteria = json.loads(row["criteria"] or "{}")
        except (TypeError, ValueError):
            continue
        if row.get("query_type") == "qql" and isinstance(criteria, dict) \
                and isinstance(criteria.get("expression"), str):
            original_expression = criteria["expression"]
            new_expression = _split_rewrite_qql_expression(
                project, original_expression, code_id, child_ids,
                mode=mode)
            if new_expression != original_expression:
                from . import qql as qql_svc
                try:
                    qql_svc.parse_qql(project, new_expression)
                except Exception as exc:
                    raise ValueError(
                        "split_qql_limit: saved query "
                        f"{row.get('name') or row['item_id']!r} cannot be "
                        f"rewritten within QQL limits; edit or delete the "
                        f"query before splitting ({exc})") from exc
                criteria["expression"] = new_expression
                changed = True
            else:
                changed = False
            new_criteria = criteria
        elif mode == "category":
            new_criteria, changed = _split_rewrite_criteria(
                criteria, code_id, child_ids)
        else:
            new_criteria, changed = criteria, False
        if not changed:
            continue
        if row.get("query_type") != "qql":
            from . import saved_queries as saved_queries_svc
            try:
                saved_queries_svc.validate_criteria(
                    project, row.get("query_type"), new_criteria)
            except Exception as exc:
                raise ValueError(
                    "split_query_limit: saved query "
                    f"{row.get('name') or row['item_id']!r} cannot be "
                    f"rewritten within saved-query limits; edit or delete "
                    f"the query before splitting ({exc})") from exc
        project.execute(
            "UPDATE queries SET criteria = ?, modified_at = ? WHERE item_id = ?",
            (json.dumps(new_criteria, ensure_ascii=False), now, row["item_id"]))
        after = [dict(project.query_one(
            "SELECT * FROM queries WHERE item_id = ?", (row["item_id"],)))]
        forward_ops.append({
            "op": "restore_rows", "table": "queries",
            "key": "item_id", "rows": after})
        inverse_ops.append({
            "op": "restore_rows", "table": "queries",
            "key": "item_id", "rows": [row]})
        updated["queries"].append(row["item_id"])
    return updated


def split_code(
    project: Project, code_id: str, new_codes: Any, *,
    mode: str = "category", default: str | None = None,
    assignments: Any = None, copy_description: bool = False,
    parent_id: str | None = None,
    expected_fingerprint: str | None = None,
    expected_privacy_revision: Any = None,
    draft_started_at: Any = None,
    user_id: str | None = None,
) -> dict[str, Any]:
    """Split a code into new codes atomically with one undo journal entry."""
    from . import coding as coding_svc
    from . import privacy_guard as privacy_guard_svc
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if not isinstance(copy_description, bool):
        raise ValueError("copy_description must be a boolean")
    if draft_started_at is not None and not isinstance(draft_started_at, str):
        raise ValueError("draft_started_at must be a UTC timestamp string")
    ctx = _split_context(project, code_id, new_codes, mode=mode,
                         default=default, parent_id=parent_id)
    if ctx["blockers"]:
        raise ConflictError(
            "split_blocked: " + ", ".join(ctx["blockers"]))
    if expected_privacy_revision is not None or draft_started_at is not None:
        privacy_guard_svc.check_privacy(
            project, expected_privacy_revision, draft_started_at,
            subject="code split")
    source = ctx["code"]
    refs = ctx["refs"]
    fingerprint = _split_fingerprint(
        project, source, refs, plan=_split_plan_payload(ctx))
    if expected_fingerprint is not None and expected_fingerprint != fingerprint:
        raise ConflictError(
            "split_stale_preview: references or code changed; reload preview")
    refs_by_id = {r["id"]: r for r in refs}
    explicit: dict[str, list[Any]] = {}
    if assignments is not None:
        if not isinstance(assignments, list):
            raise ValueError("assignments must be a list")
        for entry in assignments:
            if not isinstance(entry, dict):
                raise ValueError("each assignment must be an object")
            unknown = sorted(set(entry.keys()) - {"ref_id", "to"})
            if unknown:
                raise ValueError("unknown assignment field(s): "
                                 + ", ".join(unknown))
            ref_id = entry.get("ref_id")
            if not isinstance(ref_id, str) or ref_id not in refs_by_id:
                raise ValueError(f"unknown reference for this code: {ref_id!r}")
            if ref_id in explicit:
                raise ValueError(f"duplicate assignment for reference: {ref_id}")
            explicit[ref_id] = _resolve_split_targets(
                entry.get("to"), mode=mode, new_codes=ctx["new_codes"])
    if ctx["default"] == "first":
        default_targets: list[Any] = [0]
    elif ctx["default"] == "unassigned":
        default_targets = ["unassigned"]
    else:
        default_targets = ["original"]
    plan: dict[str, list[Any]] = {}
    for ref in refs:
        targets = explicit.get(ref["id"], default_targets)
        if ref.get("ai_suggestion_id") and len(targets) > 1:
            raise ValueError(
                "split_ai_multi_target: an AI-linked reference can be "
                "assigned to at most one target")
        plan[ref["id"]] = list(targets)
    now = utcnow()
    created_codes: list[dict[str, Any]] = []
    unassigned_item: dict[str, Any] | None = None
    refs_created = 0
    refs_removed = 0
    refs_kept = 0
    refs_moved = 0
    duplicates_skipped = 0
    forward_ops: list[dict[str, Any]] = []
    inverse_ops: list[dict[str, Any]] = []
    dep_updated: dict[str, list[str]] = {"matrices": [], "queries": []}
    with project.transaction():
        with audit_svc.command_group(project, "code.split", target_id=code_id):
            create_parent = code_id if mode == "category" else ctx["parent_id"]
            for spec in ctx["new_codes"]:
                description = spec["description"]
                if not description and copy_description:
                    description = source.get("description") or ""
                created = coding_svc.create_code(
                    project, spec["name"], parent_id=create_parent,
                    description=description, color_argb=spec["color_argb"],
                    created_by=user_id)
                created_codes.append(created)

            def ensure_unassigned() -> dict[str, Any]:
                nonlocal unassigned_item
                if unassigned_item is not None:
                    return unassigned_item
                # Always create a fresh bucket so pre-existing "Unassigned"
                # references (and existing queries targeting that child)
                # are never folded into this split's analyses.
                name = "Unassigned"
                n = 2
                taken = {r["name"].casefold() for r in project.query(
                    "SELECT name FROM items WHERE parent_id = ? "
                    "AND type IN ('code', 'folder')", (code_id,))}
                while name.casefold() in taken:
                    name = f"Unassigned {n}"
                    n += 1
                unassigned_item = coding_svc.create_code(
                    project, name, parent_id=code_id, description="",
                    created_by=user_id)
                return unassigned_item

            def resolve_target(target: Any) -> str:
                if target == "unassigned":
                    return ensure_unassigned()["id"]
                if target == "original":
                    return code_id
                return created_codes[target]["id"]

            for ref in refs:
                targets = plan[ref["id"]]
                is_ai = bool(ref.get("ai_suggestion_id"))
                keep_original = "original" in targets
                concrete = [t for t in targets if t != "original"]
                if keep_original:
                    refs_kept += 1
                if is_ai:
                    if not concrete:
                        continue
                    target_id = resolve_target(concrete[0])
                    before_ref = dict(ref)
                    project.execute(
                        "UPDATE coding_references SET code_id = ?, "
                        "modified_at = ? WHERE id = ?",
                        (target_id, now, ref["id"]))
                    after_ref = dict(project.query_one(
                        "SELECT * FROM coding_references WHERE id = ?",
                        (ref["id"],)))
                    forward_ops.append({
                        "op": "restore_rows", "table": "coding_references",
                        "rows": [after_ref]})
                    inverse_ops.append({
                        "op": "restore_rows", "table": "coding_references",
                        "rows": [before_ref]})
                    sug = project.query_one(
                        "SELECT * FROM ai_suggestions WHERE id = ?",
                        (ref["ai_suggestion_id"],))
                    if sug is not None:
                        before_sug = dict(sug)
                        project.execute(
                            "UPDATE ai_suggestions SET code_id = ?, "
                            "updated_at = ? WHERE id = ?",
                            (target_id, now, ref["ai_suggestion_id"]))
                        after_sug = dict(project.query_one(
                            "SELECT * FROM ai_suggestions WHERE id = ?",
                            (ref["ai_suggestion_id"],)))
                        forward_ops.append({
                            "op": "restore_rows", "table": "ai_suggestions",
                            "rows": [after_sug]})
                        inverse_ops.append({
                            "op": "restore_rows", "table": "ai_suggestions",
                            "rows": [before_sug]})
                    refs_moved += 1
                    continue
                for target in concrete:
                    target_id = resolve_target(target)
                    if _split_duplicate_exists(project, target_id, ref):
                        duplicates_skipped += 1
                        continue
                    new_row = dict(ref)
                    new_row["id"] = new_id()
                    new_row["code_id"] = target_id
                    new_row["ai_suggestion_id"] = None
                    new_row["modified_at"] = now
                    new_row["modified_by"] = ref.get("modified_by") or user_id
                    project.execute(
                        """INSERT INTO coding_references
                           (id, code_id, source_id, region_id, ref_type,
                            start_x, length_x, start_y, length_y, start_z,
                            cluster_id, of_x, anchor_state, anchor_note,
                            ai_suggestion_id, created_at, modified_at,
                            created_by, modified_by)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,?,?)""",
                        (new_row["id"], new_row["code_id"], new_row["source_id"],
                         new_row.get("region_id"), new_row.get("ref_type") or "coding",
                         new_row.get("start_x", 0), new_row.get("length_x", 0),
                         new_row.get("start_y"), new_row.get("length_y"),
                         new_row.get("start_z"), new_row.get("cluster_id"),
                         new_row.get("of_x"), new_row.get("anchor_state") or "ok",
                         new_row.get("anchor_note") or "",
                         new_row.get("created_at") or now, now,
                         new_row.get("created_by"), new_row.get("modified_by")))
                    forward_ops.append({
                        "op": "insert_rows", "table": "coding_references",
                        "rows": [new_row]})
                    inverse_ops.append({
                        "op": "delete_rows", "table": "coding_references",
                        "where": {"id": new_row["id"]}})
                    refs_created += 1
                if not keep_original:
                    project.execute(
                        "DELETE FROM coding_references WHERE id = ?",
                        (ref["id"],))
                    forward_ops.append({
                        "op": "delete_rows", "table": "coding_references",
                        "where": {"id": ref["id"]}})
                    inverse_ops.append({
                        "op": "insert_rows", "table": "coding_references",
                        "rows": [dict(ref)]})
                    refs_removed += 1

            if mode == "category":
                before_code = [dict(project.query_one(
                    "SELECT * FROM items WHERE id = ?", (code_id,)))]
                project.execute(
                    "UPDATE items SET code_role = 'category', aggregate = 1, "
                    "modified_at = ? WHERE id = ?", (now, code_id))
                after_code = [dict(project.query_one(
                    "SELECT * FROM items WHERE id = ?", (code_id,)))]
                forward_ops.append({
                    "op": "restore_rows", "table": "items", "rows": after_code})
                inverse_ops.append({
                    "op": "restore_rows", "table": "items", "rows": before_code})
                # A category is not directly codable: prune user coding prefs.
                for table, key_cols in (
                        ("code_favorites", ("user_id", "code_id")),
                        ("code_recent", ("user_id", "code_id")),
                        ("code_shortcuts", ("user_id", "slot"))):
                    rows = [dict(r) for r in project.query(
                        f"SELECT * FROM {table} WHERE code_id = ?", (code_id,))]
                    for row in rows:
                        where = {col: row[col] for col in key_cols}
                        project.execute(
                            f"DELETE FROM {table} WHERE "
                            + " AND ".join(f"{k} = ?" for k in where),
                            list(where.values()))
                        forward_ops.append({
                            "op": "delete_rows", "table": table,
                            "where": where})
                        inverse_ops.append({
                            "op": "insert_rows", "table": table,
                            "rows": [row]})
            split_child_ids = [c["id"] for c in created_codes]
            if unassigned_item is not None:
                split_child_ids.append(unassigned_item["id"])
            dep_updated = _split_rewrite_dependents(
                project, code_id, split_child_ids, now,
                forward_ops, inverse_ops, mode=mode)
            if forward_ops:
                audit_svc.record_command(
                    project, "reference.split", event_type="reference.split",
                    item_id=code_id, user_id=user_id,
                    detail={
                        "source_code_id": code_id, "mode": mode,
                        "new_code_ids": [c["id"] for c in created_codes],
                        "unassigned_code_id": (
                            unassigned_item["id"] if unassigned_item else None),
                        "refs_created": refs_created,
                        "refs_removed": refs_removed,
                        "refs_kept": refs_kept, "refs_moved": refs_moved,
                        "duplicates_skipped": duplicates_skipped,
                    },
                    forward={"ops": forward_ops},
                    inverse={"ops": list(reversed(inverse_ops))},
                )
            project.touch()
    return {
        "code": items_svc.require(project, code_id),
        "new_codes": created_codes,
        "unassigned_code": unassigned_item,
        "refs_created": refs_created,
        "refs_removed": refs_removed,
        "refs_kept": refs_kept,
        "refs_moved": refs_moved,
        "duplicates_skipped": duplicates_skipped,
        "dependents_updated": dep_updated,
        "warnings": (["dependent_analyses_rollup_updated"]
                    if dep_updated["matrices"] or dep_updated["queries"]
                    else []),
        "command_type": "code.split",
    }


# -- Codebook tree and roll-ups (GAP-CBOOK-08) ------------------------------

_TREE_SORTS = ("path", "name", "references")


def tree(project: Project, *, include_folders: bool = True,
         coder: str | None = None, sort: str = "path",
         include_empty: bool = True) -> dict[str, Any]:
    """Return the codebook hierarchy with own and roll-up counts.

    Only code items and folders that contain codes (directly or through
    subfolders) are returned.  Folder nodes carry zero own counts and roll up
    the codes underneath them.  ``coder`` accepts the same selectors as the
    coding workspace; counts respect that filter.  An optional ``sort`` of
    ``path`` (natural ordinal order), ``name`` or ``references`` (roll-up
    references, descending) controls sibling order.
    """
    from . import coding as coding_svc
    if sort not in _TREE_SORTS:
        raise ValueError("sort must be one of: " + ", ".join(_TREE_SORTS))
    if not isinstance(include_folders, bool):
        raise ValueError("include_folders must be a boolean")
    if not isinstance(include_empty, bool):
        raise ValueError("include_empty must be a boolean")
    if coder is not None and not isinstance(coder, str):
        raise ValueError("coder must be a string or null")

    rows = [dict(r) for r in project.query(
        "SELECT id, type, name, parent_id, ordinal, hierarchical_name, "
        "description, nickname, code_role, aggregate, color_argb, system, "
        "readonly, created_at, modified_at FROM items "
        "WHERE type IN ('code', 'folder')")]
    by_id = {r["id"]: r for r in rows}
    node_ids = set(by_id)
    code_ids = {r["id"] for r in rows if r["type"] == "code"}
    children_all: dict[str | None, list[str]] = {}
    warnings: list[str] = []
    orphan_warned = False
    for r in rows:
        pid = r["parent_id"]
        if pid is None:
            children_all.setdefault(None, []).append(r["id"])
        elif pid in node_ids:
            children_all.setdefault(pid, []).append(r["id"])
        else:
            # A code stored under a non-code/folder item (legacy or damaged
            # data) is attached at the root rather than hidden.
            children_all.setdefault(None, []).append(r["id"])
            if r["type"] == "code" and not orphan_warned:
                warnings.append("orphan_codes_attached_to_root")
                orphan_warned = True

    # Counts always respect coder visibility: the default selector hides AI
    # spans when the AI coder is hidden, ``all`` includes everything.
    from . import ai_identity as identity_svc
    refs = [dict(r) for r in project.query("SELECT * FROM coding_references")]
    filtered = identity_svc.filter_references(project, refs, coder)
    # filter_references annotates rows; keep only keys stats needs.
    slim = [{k: r.get(k) for k in (
        "code_id", "source_id", "region_id", "ref_type", "start_x",
        "length_x", "start_y", "length_y", "start_z")} for r in filtered]
    stats = coding_svc.codebook_stats(project, slim)

    def rollup_refs(nid: str) -> int:
        return int((stats.get(nid) or {}).get("rollup", {}).get(
            "references", 0))

    # Effective structural parent/children for the requested view.
    eff_children: dict[str | None, list[str]] = {}
    eff_parent: dict[str, str | None] = {}
    if include_folders:
        for pid, kids in children_all.items():
            for kid in kids:
                eff_parent[kid] = pid
                eff_children.setdefault(pid, []).append(kid)
    else:
        def nearest_code(nid: str) -> str | None:
            seen = {nid}
            pid = by_id[nid]["parent_id"]
            while pid is not None and pid not in seen:
                if pid in code_ids:
                    return pid
                seen.add(pid)
                row = by_id.get(pid)
                if row is None:
                    return None
                pid = row["parent_id"]
            return None
        for nid in node_ids:
            if nid not in code_ids:
                continue
            p = nearest_code(nid)
            eff_parent[nid] = p
            eff_children.setdefault(p, []).append(nid)

    included: dict[str, bool] = {}

    def is_included(nid: str) -> bool:
        if nid in included:
            return included[nid]
        if nid in code_ids:
            val = include_empty or rollup_refs(nid) > 0
        else:
            val = False
            if include_folders:
                # Keep folders that contain codes and leaf folders that are
                # still empty so newly created folders stay visible/selectable.
                val = (any(is_included(ch) for ch in eff_children.get(nid, []))
                       or not eff_children.get(nid))
        included[nid] = val
        return val

    for nid in node_ids:
        is_included(nid)

    # Restrict effective children to included nodes for folder mode.
    if include_folders:
        eff_children = {}
        for nid in node_ids:
            if not included[nid]:
                continue
            p = eff_parent[nid]
            if p is not None and not included.get(p, False):
                p = None
            eff_parent[nid] = p
            eff_children.setdefault(p, []).append(nid)
    else:
        eff_children = {p: [c for c in kids if included[c]]
                        for p, kids in eff_children.items()}

    def sort_key(nid: str):
        r = by_id[nid]
        nm = (r["name"] or "").casefold()
        if sort == "name":
            return (nm, int(r["ordinal"] or 0), nid)
        if sort == "references":
            return (-rollup_refs(nid), nm, nid)
        return (int(r["ordinal"] or 0), nm, nid)

    def make_node(nid: str, depth: int) -> dict[str, Any]:
        r = by_id[nid]
        st = stats.get(nid) or {
            "own": {"references": 0, "sources": 0, "coded_chars": 0,
                    "chars_total": 0, "coverage": 0.0},
            "rollup": {"references": 0, "sources": 0, "coded_chars": 0,
                       "chars_total": 0, "coverage": 0.0,
                       "descendant_codes": 0, "categories_included": 0},
        }
        is_code = nid in code_ids
        kids = sorted(eff_children.get(nid, []), key=sort_key)
        return {
            "id": nid,
            "type": "code" if is_code else "folder",
            "name": r["name"],
            "path": r["hierarchical_name"] or r["name"],
            "parent_id": r["parent_id"],
            "ordinal": int(r["ordinal"] or 0),
            "depth": depth,
            "role": ((r["code_role"] or "theme") if is_code else None),
            "aggregate": bool(r["aggregate"]) if is_code else False,
            "color_argb": r["color_argb"] if is_code else None,
            "nickname": (r["nickname"] or "") if is_code else "",
            "description": (r["description"] or "") if is_code else "",
            "system": bool(r["system"]),
            "readonly": bool(r["readonly"]),
            "created_at": r["created_at"],
            "modified_at": r["modified_at"],
            "counts": {"own": dict(st["own"]), "rollup": dict(st["rollup"])},
            "children": [make_node(ch, depth + 1) for ch in kids],
        }

    root_ids = sorted(eff_children.get(None, []), key=sort_key)
    roots = [make_node(nid, 0) for nid in root_ids]

    flat: list[dict[str, Any]] = []

    def walk(node: dict[str, Any]) -> None:
        entry = {k: v for k, v in node.items() if k != "children"}
        entry["has_children"] = bool(node["children"])
        flat.append(entry)
        for ch in node["children"]:
            walk(ch)

    for node in roots:
        walk(node)
    total_codes = sum(1 for n in flat if n["type"] == "code")
    folders = sum(1 for n in flat if n["type"] == "folder")
    return {
        "roots": roots,
        "flat": flat,
        "total": total_codes,
        "codes_total": len(code_ids),
        "folders": folders,
        "folders_included": include_folders,
        "sort": sort,
        "warnings": warnings,
        "privacy_revision": _privacy_revision(project),
    }


def flat_codes(project: Project, *, coder: str | None = None) -> list[dict[str, Any]]:
    """Depth-first flat list of code nodes (no folder nodes)."""
    return [n for n in tree(project, include_folders=False, coder=coder)["flat"]
            if n["type"] == "code"]


def _privacy_revision(project: Project) -> int:
    from . import privacy_guard as privacy_guard_svc
    return privacy_guard_svc.privacy_revision(project)


# -- Codebook move (GAP-CBOOK-04) -------------------------------------------

def move_code(project: Project, code_id: str, *,
              parent_id: str | None = None,
              before: str | None = None,
              after: str | None = None) -> dict[str, Any]:
    """Move a code (or folder) under *parent_id* and/or reorder it.

    ``before``/``after`` name a sibling item in the destination; the moved
    node takes the sibling's ordinal position.  One journal entry covers the
    reparenting and every affected sibling ordinal so Undo restores both the
    path and the order.
    """
    if project.readonly:
        raise PermissionError("project is opened read-only")
    if before is not None and after is not None:
        raise ValueError("provide either before or after, not both")
    item = items_svc.require(project, code_id)
    if item["type"] not in (ItemType.CODE, ItemType.FOLDER):
        raise ValueError("only codes and folders can be moved here")
    if item["system"] or item["readonly"]:
        raise PermissionError("item is read-only or system protected")

    dest_parent = parent_id
    if before is not None or after is not None:
        sibling_id = before or after
        sibling = items_svc.require(project, str(sibling_id))
        if sibling["id"] == code_id:
            raise ValueError("the moved item cannot be its own sibling")
        if dest_parent is not None and dest_parent != sibling["parent_id"]:
            raise ValueError("parent_id does not match the sibling's parent")
        dest_parent = sibling["parent_id"]

    with project.transaction():
        with audit_svc.command_group(project, "code.move", target_id=code_id):
            # Validation (cycle/type/depth/name/limits) lives in items.move;
            # it also journals the moved subtree snapshot into this group.
            items_svc.move(project, code_id, dest_parent)
            siblings = [dict(r) for r in project.query(
                "SELECT id, ordinal FROM items WHERE parent_id IS ? "
                "AND id != ? ORDER BY ordinal, name, id",
                (dest_parent, code_id))]
            if before is not None or after is not None:
                sibling_id = before or after
                index = next(
                    (i for i, sib in enumerate(siblings)
                     if sib["id"] == sibling_id), None)
                if index is None:
                    raise ValueError(
                        "sibling is not in the destination parent")
                if after is not None:
                    index += 1
            else:
                index = len(siblings)
            order = [sib["id"] for sib in siblings]
            order.insert(index, code_id)
            affected = [sib["id"] for sib in siblings] + [code_id]
            before_rows = [dict(r) for r in project.query(
                "SELECT * FROM items WHERE id IN (%s)"
                % ",".join("?" for _ in affected), affected)] if affected else []
            for pos, iid in enumerate(order):
                project.execute(
                    "UPDATE items SET ordinal = ?, modified_at = ? "
                    "WHERE id = ?", (pos, utcnow(), iid))
            after_rows = [dict(r) for r in project.query(
                "SELECT * FROM items WHERE id IN (%s)"
                % ",".join("?" for _ in affected), affected)] if affected else []
            if affected:
                audit_svc.record_command(
                    project, "code.reorder", event_type="item.reordered",
                    item_id=code_id,
                    detail={"parent_id": dest_parent,
                            "position": index,
                            "siblings": len(affected)},
                    forward={"op": "restore_rows", "table": "items",
                             "rows": after_rows},
                    inverse={"op": "restore_rows", "table": "items",
                             "rows": before_rows},
                )
            project.touch()
    return items_svc.require(project, code_id)
