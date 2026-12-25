"""Consent-withdrawal purge engine for AI-10 (kept separate from privacy API).

Withdrawal is intentionally irreversible:
* all affected sources (including nested child sources and transitively linked
  memos) are deleted with ``PRAGMA secure_delete = ON``;
* derived snapshot stores are invalidated: every saved report's content is
  cleared and its config stripped of free text while restrictive redaction
  settings/scopes survive; all query-result snapshots, saved matrices and
  models are invalidated (children are re-parented, never cascade-deleted);
  framework configs drop removed rows and cells for removed rows and ancestor
  rows connected to withdrawn sources are cleared;
* undo/redo journal entries holding snapshots of removed data or globally
  invalidated tables are deleted, and any pending audit group is cleared;
* audit events that carry removed ids/names/literals are redacted; the hash
  chain is re-sealed only if it was valid before redaction (a pre-existing
  broken chain stays broken), then the withdrawal event is appended;
* the full-text index is dropped and rebuilt from surviving sources, and after
  commit the WAL is checkpointed and the database VACUUMed.  If truncation
  fails (e.g. an open reader), the tombstone stays ``vacuumed = 0`` with
  ``maintenance_error`` and can be retried with ``complete_pending_vacuum``.

Backups, exports and copies made before withdrawal are outside this database
and must be destroyed separately.
"""

from __future__ import annotations

import copy
import difflib
import html as html_lib
import itertools
import json
import re
import sqlite3
import time
import unicodedata
from datetime import datetime, timezone
from typing import Any

from ..db import ConflictError, Project, new_id, utcnow
from . import audit as audit_svc
from . import items as items_svc

# Tables whose complete contents are invalidated by any material withdrawal.
# Journal snapshots touching these tables are always purged; framework tables
# are only purged when their snapshot rows match withdrawn ids/literals.
_GLOBAL_INVALIDATED_TABLES = {"reports", "query_results", "matrices", "models",
                              "datasets", "dataset_columns", "dataset_rows",
                              "dataset_row_payloads"}
_REDACTED_DETAIL = '{"redacted":"consent_withdrawn"}'
_BACKUP_NOTE = (
    "Secure deletion covers this project database after WAL checkpoint "
    "and VACUUM. Backups, exported files and copies made before the "
    "withdrawal are outside this file and must be destroyed separately."
)
_FTS_DDL = ("CREATE VIRTUAL TABLE source_fts USING fts5("
            "item_id UNINDEXED, text, "
            "tokenize = 'unicode61 remove_diacritics 2')")
_EVENT_TRIGGER_DDL = (
    "CREATE TRIGGER IF NOT EXISTS event_log_no_update "
    "BEFORE UPDATE ON event_log BEGIN "
    "SELECT RAISE(ABORT, 'event_log is append-only'); END")


def _ph(ids: list[str]) -> str:
    return ",".join("?" for _ in ids)


def _canonical_identifier(value: Any) -> str:
    text = unicodedata.normalize("NFC", str(value or "")).strip()
    if re.fullmatch(r"[+-]?\d+\.0+", text):
        text = text.split(".", 1)[0]
    return text


def _spec_touches_summary_keys(spec: Any,
                              keys: set[tuple[str, str]]) -> bool:
    if not keys:
        return False

    def walk(node: Any) -> bool:
        if isinstance(node, dict):
            if node.get("table") in ("framework_summaries",
                                    "framework_summary_links"):
                for row in node.get("rows") or []:
                    if isinstance(row, dict) and (
                            (row.get("row_item_id"),
                             row.get("col_item_id")) in keys):
                        return True
                where = node.get("where") or {}
                if isinstance(where, dict):
                    rids = where.get("row_item_id")
                    cids = where.get("col_item_id")
                    if isinstance(rids, str) and isinstance(cids, str) \
                            and (rids, cids) in keys:
                        return True
                    if isinstance(rids, list) and isinstance(cids, list):
                        if any((r, c) in keys for r in rids for c in cids):
                            return True
            for value in node.values():
                if walk(value):
                    return True
        elif isinstance(node, list):
            for value in node:
                if walk(value):
                    return True
        return False

    return walk(spec)


def _journal_summary_link_keys(
        project: Project, source_ids: set[str], region_ids: set[str],
        ref_ids: set[str], closure_ids: set[str]) -> set[tuple[str, str]]:
    """Summary cells historically linked to withdrawn material via journal.

    A link may be deleted (uncode), pruned (shortened summary) or moved to a
    different column (code reassignment) before withdrawal, so live
    framework_summary_links no longer reveal the cell.  Journal snapshots
    hold the link and removed references; cells co-occurring in one journal
    entry (e.g. summary moved old column -> new column) are connected so the
    surviving moved cell is cleared too.
    """
    hist_sources = set(source_ids) | set(closure_ids)
    hist_regions = set(region_ids)
    hist_refs = set(ref_ids)
    link_rows: list[dict[str, Any]] = []
    move_pairs: list[tuple[tuple[str, str], tuple[str, str]]] = []

    def key_of(row: Any) -> tuple[str, str] | None:
        if isinstance(row, dict):
            rid, cid = row.get("row_item_id"), row.get("col_item_id")
            if isinstance(rid, str) and isinstance(cid, str):
                return (rid, cid)
        return None

    def op_keys(op: dict[str, Any]) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for row in op.get("rows") or []:
            k = key_of(row)
            if k and k not in out:
                out.append(k)
        k = key_of(op.get("values"))
        if k and k not in out:
            out.append(k)
        return out

    def collect_move_pairs(node: Any) -> None:
        if isinstance(node, dict):
            ops = node.get("ops")
            if isinstance(ops, list):
                pending: list[tuple[str, str]] = []
                for op in ops:
                    if not isinstance(op, dict):
                        continue
                    if op.get("table") == "framework_summaries":
                        if op.get("op") in ("delete_rows", "replace_rows"):
                            wk = key_of(op.get("where"))
                            if wk:
                                pending.append(wk)
                        else:
                            new_keys = op_keys(op)
                            for pk in pending:
                                for nk in new_keys:
                                    if nk != pk and nk[0] == pk[0]:
                                        move_pairs.append((pk, nk))
                            if new_keys:
                                pending = []
                    collect_move_pairs(op)
            for value in node.values():
                collect_move_pairs(value)
        elif isinstance(node, list):
            for value in node:
                collect_move_pairs(value)

    def add_key(container: set[tuple[str, str]], row: Any) -> None:
        if isinstance(row, dict):
            rid, cid = row.get("row_item_id"), row.get("col_item_id")
            if isinstance(rid, str) and isinstance(cid, str):
                container.add((rid, cid))

    def collect_summary_keys(node: Any, out: set[tuple[str, str]]) -> None:
        if isinstance(node, dict):
            if node.get("table") in ("framework_summaries",
                                     "framework_summary_links"):
                for row in node.get("rows") or []:
                    add_key(out, row)
                add_key(out, node.get("values"))
                where = node.get("where")
                if isinstance(where, dict):
                    rid, cid = where.get("row_item_id"), where.get("col_item_id")
                    if isinstance(rid, str) and isinstance(cid, str):
                        out.add((rid, cid))
                    elif isinstance(rid, list) and isinstance(cid, list):
                        for r in rid:
                            for c in cid:
                                if isinstance(r, str) and isinstance(c, str):
                                    out.add((r, c))
            for value in node.values():
                collect_summary_keys(value, out)
        elif isinstance(node, list):
            for value in node:
                collect_summary_keys(value, out)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            table = node.get("table")
            if table == "coding_references":
                for row in node.get("rows") or []:
                    if not isinstance(row, dict):
                        continue
                    rid = row.get("id")
                    if isinstance(rid, str) and (
                            row.get("source_id") in hist_sources
                            or row.get("code_id") in closure_ids):
                        hist_refs.add(rid)
            elif table == "regions":
                for row in node.get("rows") or []:
                    if isinstance(row, dict) and isinstance(row.get("id"), str) \
                            and row.get("source_id") in hist_sources:
                        hist_regions.add(row["id"])
            elif table == "framework_summary_links":
                for row in node.get("rows") or []:
                    if isinstance(row, dict):
                        link_rows.append(row)
                vals = node.get("values")
                if isinstance(vals, dict) and vals.get("row_item_id") \
                        and vals.get("col_item_id"):
                    link_rows.append(vals)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for jr in project.query("SELECT forward, inverse FROM command_journal"):
        for raw in (jr["forward"], jr["inverse"]):
            try:
                obj = json.loads(raw or "{}")
            except (TypeError, ValueError):
                continue
            walk(obj)
            collect_move_pairs(obj)
    # Second pass: links could reference rows discovered later in the log.
    tainted: set[tuple[str, str]] = set()
    for row in link_rows:
        rid = row.get("row_item_id")
        cid = row.get("col_item_id")
        if not isinstance(rid, str) or not isinstance(cid, str):
            continue
        if (row.get("source_id") in hist_sources
                or row.get("region_id") in hist_regions
                or row.get("coding_reference_id") in hist_refs):
            tainted.add((rid, cid))
    if not tainted:
        return set()
    parent: dict[tuple[str, str], tuple[str, str]] = {}

    def find(k: tuple[str, str]) -> tuple[str, str]:
        while parent.setdefault(k, k) != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    def union(a: tuple[str, str], b: tuple[str, str]) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for old_key, new_key in move_pairs:
        union(old_key, new_key)
    tainted_roots = {find(k) for k in tainted}
    return {k for k in list(parent) if find(k) in tainted_roots} | tainted


def _journal_dataset_rows(project: Project) -> list[dict[str, Any]]:
    """Dataset row snapshots from undo/redo history (for historical purge)."""
    rows: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("table") == "dataset_rows":
                for row in node.get("rows") or []:
                    if isinstance(row, dict):
                        rows.append(row)
                vals = node.get("values")
                if isinstance(vals, dict) and "dataset_id" in vals \
                        and "row_index" in vals:
                    rows.append(vals)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for jr in project.query("SELECT forward, inverse FROM command_journal"):
        for raw in (jr["forward"], jr["inverse"]):
            try:
                walk(json.loads(raw or "{}"))
            except (TypeError, ValueError):
                continue
    return rows


def _ops_tables(spec_text: Any) -> set[str]:
    try:
        obj = json.loads(spec_text or "{}")
    except (TypeError, ValueError):
        return set()
    out: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if isinstance(node.get("table"), str) and (
                    "op" in node or "rows" in node):
                out.add(node["table"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(obj)
    return out


def _memo_closure(project: Project, base_ids: set[str]) -> set[str]:
    """Transitively add memo items linked (memo_link) to any removed item."""
    removed = set(base_ids)
    changed = True
    while changed:
        changed = False
        if not removed:
            break
        ids = sorted(removed)
        ph = _ph(ids)
        rows = project.query(
            f"""SELECT from_item_id, to_item_id FROM links
                WHERE kind = 'memo_link'
                  AND (from_item_id IN ({ph}) OR to_item_id IN ({ph}))""",
            ids + ids)
        for link in rows:
            for a, b in ((link["from_item_id"], link["to_item_id"]),
                         (link["to_item_id"], link["from_item_id"])):
                if a in removed and b not in removed:
                    other = project.query_one(
                        "SELECT type FROM items WHERE id = ?", (b,))
                    if other is not None and other["type"] == "memo":
                        removed.update(items_svc.subtree_ids(project, b))
                        changed = True
        # Memos generated by chat carry source ids in their body.  Even if a
        # command undo removed the memo_link, the provenance id keeps the
        # memo inside the withdrawal closure.
        for row in project.query(
                """SELECT s.item_id, s.plain_text, s.metadata FROM sources s
                   JOIN items i ON i.id = s.item_id
                   WHERE i.type = 'memo'"""):
            mid = row["item_id"]
            if mid in removed:
                continue
            text = row["plain_text"] or ""
            meta_text = row["metadata"] or ""
            if any(rid and rid in text for rid in removed) or any(
                    rid and rid in meta_text for rid in removed):
                removed.update(items_svc.subtree_ids(project, mid))
                changed = True
    return removed


def _ancestors_and_related_cases(
        project: Project, source_ids: list[str]) -> tuple[set[str], set[str]]:
    """Ancestor item ids (folders/cases) and related case ids."""
    ancestors: set[str] = set()
    cases: set[str] = set()
    if not source_ids:
        return ancestors, cases
    for sid in source_ids:
        row = project.query_one("SELECT parent_id FROM items WHERE id = ?", (sid,))
        seen = {sid}
        parent = row["parent_id"] if row is not None else None
        while parent and parent not in seen:
            seen.add(parent)
            prow = project.query_one(
                "SELECT id, type, parent_id FROM items WHERE id = ?", (parent,))
            if prow is None:
                break
            if prow["type"] != "source":
                ancestors.add(prow["id"])
            if prow["type"] == "case":
                cases.add(prow["id"])
            parent = prow["parent_id"]
    ph = _ph(source_ids)
    for link in project.query(
            f"""SELECT l.from_item_id, l.to_item_id, a.type AS from_type,
                       b.type AS to_type
                FROM links l
                JOIN items a ON a.id = l.from_item_id
                JOIN items b ON b.id = l.to_item_id
                WHERE l.kind = 'relationship'
                  AND (l.from_item_id IN ({ph}) OR l.to_item_id IN ({ph}))""",
            source_ids + source_ids):
        if link["from_item_id"] in source_ids and link["to_type"] == "case":
            cases.add(link["to_item_id"])
        if link["to_item_id"] in source_ids and link["from_type"] == "case":
            cases.add(link["from_item_id"])
    for row in project.query(
            f"""SELECT DISTINCT r.code_id FROM coding_references r
                JOIN items c ON c.id = r.code_id
                WHERE c.type = 'case' AND r.source_id IN ({ph})""",
            source_ids):
        cases.add(row["code_id"])
    # Explicit case <-> source bindings are authoritative attachments too;
    # withdrawal must clear paraphrased framework cells for those cases.
    for row in project.query(
            f"""SELECT DISTINCT case_id FROM case_source_links
                WHERE source_id IN ({ph})""", source_ids):
        cases.add(row["case_id"])
    # A binding may have been unlinked before withdrawal; its journal snapshot
    # still reveals the case whose framework summaries may paraphrase the
    # withdrawn material.  Only case ids that still exist are relevant.
    source_set = set(source_ids)

    def _walk_journal_for_cases(node: Any) -> None:
        if isinstance(node, dict):
            cid = node.get("case_id")
            sid = node.get("source_id")
            if isinstance(cid, str) and isinstance(sid, str) \
                    and sid in source_set:
                row = project.query_one(
                    "SELECT type FROM items WHERE id = ?", (cid,))
                if row is not None and row["type"] == "case":
                    cases.add(cid)
            for value in node.values():
                _walk_journal_for_cases(value)
        elif isinstance(node, list):
            for value in node:
                _walk_journal_for_cases(value)

    for jr in project.query("SELECT forward, inverse FROM command_journal"):
        for raw in (jr["forward"], jr["inverse"]):
            try:
                _walk_journal_for_cases(json.loads(raw or "{}"))
            except (TypeError, ValueError):
                continue
    return ancestors, cases


def _safe_delete_items(project: Project, item_ids: list[str]) -> None:
    """Delete derived items without cascade-deleting any unrelated children."""
    for iid in item_ids:
        row = project.query_one("SELECT id, parent_id FROM items WHERE id = ?", (iid,))
        if row is None:
            continue
        children = [r["id"] for r in project.query(
            "SELECT id FROM items WHERE parent_id = ? ORDER BY ordinal, id", (iid,))]
        for cid in children:
            project.execute(
                "UPDATE items SET parent_id = ? WHERE id = ?",
                (row["parent_id"], cid))
            items_svc._refresh_descendant_paths(project, cid)
        project.execute("DELETE FROM items WHERE id = ?", (iid,))


def _rebuild_fts_clean(project: Project) -> None:
    """Drop/recreate FTS5 so stale segments cannot survive deletion+VACUUM."""
    project.execute("DROP TABLE IF EXISTS source_fts")
    project.execute(_FTS_DDL)
    for row in project.query(
            "SELECT item_id, plain_text FROM sources ORDER BY item_id"):
        project.execute(
            "INSERT INTO source_fts(item_id, text) VALUES (?, ?)",
            (row["item_id"], row["plain_text"] or ""))


def _json_string_values(text: Any, depth: int = 0) -> list[str] | None:
    try:
        obj = json.loads(text) if isinstance(text, str) else None
    except (TypeError, ValueError):
        return None
    out: list[str] = []

    def walk(node: Any, level: int) -> None:
        if isinstance(node, str):
            out.append(node)
            if level < 8 and node.lstrip().startswith(("{", "[", '"')):
                nested = _json_string_values(node, level + 1)
                if nested:
                    out.extend(nested)
        elif isinstance(node, dict):
            for key, value in node.items():
                # Top-level JSON keys are structural (event/row fields); keys
                # inside nested JSON string values may be user data.
                if level >= 1 and isinstance(key, str):
                    out.append(key)
                walk(value, level)
        elif isinstance(node, list):
            for value in node:
                walk(value, level)

    walk(obj, depth)
    return out


def _literal_hit(text: str, literal: str) -> bool:
    if not text or not literal:
        return False
    # Canonical NFC comparison plus HTML-entity decoding so composed,
    # decomposed and HTML-escaped contact/name spellings all match.
    norm_literal = unicodedata.normalize("NFC", literal)
    candidates = [text]
    if "&" in text:
        candidates.append(html_lib.unescape(text))
    for candidate in candidates:
        norm_text = unicodedata.normalize("NFC", candidate)
        pattern = (r"(?<![A-Za-z0-9_])" + re.escape(norm_literal)
                   + r"(?![A-Za-z0-9_])")
        if re.search(pattern, norm_text, re.IGNORECASE) is not None:
            return True
    return False


def _decoded_json_strings(text: str, depth: int = 0) -> list[str] | None:
    """All decoded string keys and values, recursively decoding JSON strings."""
    stripped = text.lstrip()
    if depth > 8 or not stripped.startswith(("{", "[", '"')):
        return None
    try:
        obj = json.loads(text)
    except (TypeError, ValueError):
        return None
    out: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, str):
            out.append(node)
            nested = _decoded_json_strings(node, depth + 1)
            if nested:
                out.extend(nested)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            for k, v in node.items():
                if isinstance(k, str):
                    out.append(k)
                    nested_key = _decoded_json_strings(k, depth + 1)
                    if nested_key:
                        out.extend(nested_key)
                walk(v)

    walk(obj)
    return out


def _normalized_key_match(key: Any, literals: list[str]) -> bool:
    """Token-aware matching for slugs/identifiers and free text.

    Tokens are split on non-alphanumerics so ``Ann Lee`` matches
    ``ann_lee_notes`` and ``Sam`` matches ``sam_notes``, while ``Sam`` does
    NOT match the unrelated word ``samples``.
    """
    if not isinstance(key, str) or not key or not literals:
        return False
    key_tokens = [
        token for token in re.split(r"[^a-z0-9]+", key.casefold()) if token]
    if not key_tokens:
        return False
    for literal in literals:
        lit_tokens = [
            token for token in re.split(r"[^a-z0-9]+", literal.casefold())
            if token]
        if not lit_tokens:
            continue
        if len(lit_tokens) == 1:
            if lit_tokens[0] in key_tokens:
                return True
            continue
        n = len(lit_tokens)
        if any(key_tokens[i:i + n] == lit_tokens
               for i in range(len(key_tokens) - n + 1)):
            return True
    return False


def _raw_literal_match(text: Any, literals: list[str]) -> bool:
    """Match free text on raw spelling or decoded JSON keys/values."""
    if not isinstance(text, str) or not text or not literals:
        return False
    if any(_literal_hit(text, literal) for literal in literals):
        return True
    decoded = _decoded_json_strings(text)
    if decoded:
        for value in decoded:
            if any(_literal_hit(value, literal) for literal in literals):
                return True
    return False


_STRUCTURAL_KEYS = frozenset({
    "decision_source", "decision", "status", "resolution", "reason",
    "kind", "action",
})
_CONFIG_PROTECT_KEYS = frozenset({
    "excluded_source_ids", "scope_ids", "redaction", "dataset",
    "template", "include_project_level", "type",
})
_ID_KEYS = frozenset({
    "id", "item_id", "source_id", "code_id", "reference_id",
    "coding_reference_id", "ai_suggestion_id", "suggestion_id", "run_id",
    "parent_id", "region_id", "target_id", "event_id", "command_id",
    "decided_by", "created_by", "modified_by", "user_id", "triggered_by",
    "actor", "locked_by", "full_auto_authorized_by",
})
_JOURNAL_PROTECT_KEYS = _STRUCTURAL_KEYS | _ID_KEYS | frozenset({
    "table", "op", "where", "id", "item_id", "source_id", "code_id",
    "reference_id", "coding_reference_id", "ai_suggestion_id", "parent_id",
    "region_id", "target_id", "event_id", "command_id", "run_id",
    "suggestion_id", "template", "format", "type", "subtype", "ref_type",
    "created_by", "modified_by", "user_id", "ordinal", "start_x",
    "length_x", "start_y", "length_y", "start_z", "cluster_id", "of_x",
    "confidence", "grounded", "created_at", "modified_at", "updated_at",
    "mode", "match_case", "whole_words", "wildcards", "include_children",
    "max_hits", "distance", "within", "query_type",
    "scope_ids", "children", "codes",
    "query", "expression", "legacy_options_xml",
})
_PROTECTED_FREETEXT_KEYS = frozenset({
    "query", "expression", "legacy_options_xml",
})


def _html_literal_variants(literal: str) -> set[str]:
    choices: list[list[str]] = []
    for ch in literal:
        if (not ch.isalnum() and not ch.isspace()) or not ch.isascii():
            named = ({"'": "apos", '"': "quot"}.get(ch)
                     or html_lib.entities.codepoint2name.get(ord(ch)))
            opts = [ch, f"&#{ord(ch)};", f"&#{ord(ch):03d};",
                    f"&#{ord(ch):04d};", f"&#{ord(ch):05d};",
                    f"&#x{ord(ch):x};", html_lib.escape(ch, quote=True)]
            if named:
                opts.append(f"&{named};")
            unique: list[str] = []
            for opt in opts:
                if opt not in unique:
                    unique.append(opt)
            choices.append(unique)
        else:
            choices.append([ch])
    count = 1
    for opts in choices:
        count *= len(opts)
    if count > 128:
        return {literal, html_lib.escape(literal)}
    return {"".join(parts) for parts in itertools.product(*choices)}


def _replace_sensitive_literals(text: str, literals: list[str]) -> str:
    out = unicodedata.normalize("NFC", text)
    for literal in literals:
        if not literal:
            continue
        variants = _html_literal_variants(literal)
        variants.add(literal)
        for variant in variants:
            if not variant:
                continue
            norm = unicodedata.normalize("NFC", variant)
            if len(norm) <= 3 and norm.isascii():
                pattern = (r"(?<![A-Za-z0-9_])" + re.escape(norm)
                           + r"(?![A-Za-z0-9_])")
                out = re.sub(pattern, "[redacted]", out, flags=re.IGNORECASE)
            else:
                out = re.sub(re.escape(norm), "[redacted]", out,
                             flags=re.IGNORECASE)
    return out


def _casefold_expanded_literal(literal: str) -> str:
    """Regex matching *literal* case-insensitively incl. casefold expansions.

    Handles e.g. ``Straße`` matching ``STRASSE`` (where ``str.casefold``
    expands ß→ss but ``re.IGNORECASE`` alone does not).
    """
    parts: list[str] = []
    i = 0
    ligatures = (
        ("ffi", ("ffi", "\ufb03", "\ufb00i")),
        ("ffl", ("ffl", "\ufb04", "\ufb00l")),
        ("ff", ("ff", "\ufb00")),
        ("fi", ("fi", "\ufb01")),
        ("fl", ("fl", "\ufb02")),
        ("st", ("st", "\ufb06")),
    )
    while i < len(literal):
        ch = literal[i]
        matched_lig = False
        for seq, variants in ligatures:
            chunk = literal[i:i + len(seq)]
            if (len(chunk) == len(seq) and chunk.isascii()
                    and chunk.casefold() == seq):
                parts.append("(?:" + "|".join(
                    re.escape(v) for v in variants) + ")")
                i += len(seq)
                matched_lig = True
                break
        if matched_lig:
            continue
        # German ß casefolds to "ss": allow either spelling in both directions.
        if literal[i:i + 2].casefold() == "ss" and literal[i:i + 2].isascii():
            parts.append("(?:ss|\u00df|\u1e9e)")
            i += 2
            continue
        folded = ch.casefold()
        if len(folded) == 1 and folded == ch.lower():
            parts.append(re.escape(ch))
            i += 1
            continue
        variants = {ch, ch.lower(), ch.upper(), folded, folded.upper()}
        choices = sorted((v for v in variants if v), key=len, reverse=True)
        parts.append("(?:" + "|".join(re.escape(v) for v in choices) + ")")
        i += 1
    return "".join(parts)


def _flexible_literal_pattern(literal: str, *, word_boundary: bool = False) -> str:
    """Whitespace-flexible, casefold-aware pattern for a literal."""
    tokens = [t for t in re.split(r"\s+", literal.strip()) if t]
    body = r"\s+".join(_casefold_expanded_literal(t) for t in tokens)
    if word_boundary:
        body = (r"(?<![A-Za-z0-9_])" + body + r"(?![A-Za-z0-9_])")
    return body


def _literal_present_flexible(text: str, literal: str, *,
                              word_boundary: bool = True) -> bool:
    lit = unicodedata.normalize("NFC", literal or "").strip()
    if not lit:
        return False
    boundary = word_boundary or (len(lit) <= 3 and lit.isascii())
    pattern = _flexible_literal_pattern(lit, word_boundary=boundary)
    norm = unicodedata.normalize("NFC", text or "")
    return re.search(pattern, norm, re.IGNORECASE) is not None


def _replace_literal_with(text: str, literal: str, replacement: str) -> str:
    """Case-insensitive literal replacement preserving HTML/Unicode variants."""
    out = unicodedata.normalize("NFC", text)
    lit = unicodedata.normalize("NFC", literal)
    if not lit or lit.casefold() == replacement.casefold():
        return out
    variants = _html_literal_variants(lit)
    variants.add(lit)

    def apply(target: str, variant: str) -> str:
        norm_variant = unicodedata.normalize("NFC", variant)
        if not norm_variant.strip():
            return target
        pattern = _flexible_literal_pattern(
            norm_variant, word_boundary=True)
        return re.sub(pattern, lambda _m: replacement, target,
                      flags=re.IGNORECASE)

    for variant in sorted(variants, key=len, reverse=True):
        out = apply(out, variant)
    # Character-level HTML entities (e.g. j&#97;ne@example.org) are not
    # enumerable by _html_literal_variants; match against the unescaped text
    # and return that text when the normal forms left a literal hit.
    if _literal_hit(out, literal):
        decoded = html_lib.unescape(out)
        for variant in sorted(variants | {lit}, key=len, reverse=True):
            decoded = apply(decoded, variant)
        out = decoded
    return out


def _participant_replacement_rules(
        consent_rows: dict[str, Any]) -> list[tuple[str, str]]:
    """Ordered (literal, replacement) rules for participant identity fields."""
    rules: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for row in consent_rows.values():
        try:
            raw_code = row["participant_code"] or "[redacted]"
        except (KeyError, TypeError):
            raw_code = "[redacted]"
        from . import privacy as privacy_svc
        code = privacy_svc.mask_pseudonym(raw_code) or "[redacted]"
        fields: list[tuple[str, str, bool]] = []
        try:
            fields.append((row["participant_name"] or "", code, True))
            fields.append((row["contact"] or "", code, False))
            fields.append((row["notes"] or "", "[redacted]", False))
        except (KeyError, TypeError):
            pass
        for raw_value, replacement, split_tokens in fields:
            value = (raw_value or "").strip()
            if not value:
                continue
            candidates = [value]
            if split_tokens:
                candidates.extend(
                    token.strip() for token in re.split(r"[\s\-]+", value)
                    if token.strip())
            for literal in candidates:
                if len(literal) < 2 and literal.isascii():
                    continue
                if literal.casefold() == replacement.casefold():
                    continue
                key = (literal.casefold(), replacement)
                if key not in seen:
                    seen.add(key)
                    rules.append((literal, replacement))
    rules.sort(key=lambda item: -len(item[0]))
    return rules


def _in_vivo_target_ids(project: Project,
                        purged_source_ids: list[str] | set[str] | None) -> set[str]:
    """In-vivo codes whose origin source is being withdrawn."""
    purged_sources = set(purged_source_ids or [])
    targets: set[str] = set()
    for row in project.query(
            "SELECT id, props FROM items WHERE type = 'code'"):
        try:
            props = json.loads(row["props"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(props, dict) or not props.get("in_vivo"):
            continue
        source_id = props.get("in_vivo_source_id")
        if isinstance(source_id, str) and source_id:
            if source_id in purged_sources:
                targets.add(row["id"])
            continue
        if purged_sources:
            ph = ",".join("?" for _ in purged_sources)
            hit = project.query_one(
                f"SELECT 1 FROM coding_references WHERE code_id = ? "
                f"AND source_id IN ({ph}) LIMIT 1",
                [row["id"], *sorted(purged_sources)])
            if hit is not None:
                targets.add(row["id"])
    return targets


def _scrub_surviving_item_text(
    project: Project, *,
    sensitive_literals: list[str],
    consent_rows: dict[str, Any],
    counts: dict[str, Any],
    now: str,
    case_identifiers: dict[str, list[str]] | None = None,
    tracked_case_ids: set[str] | None = None,
    purged_source_ids: list[str] | None = None,
    force_redact_ids: set[str] | None = None,
) -> None:
    """Scrub withdrawn literals from surviving codebook/free-text items.

    Withdrawal deletes linked sources and derived snapshots, but code names
    (including in-vivo names), descriptions, props/nicknames, annotations and
    link labels can survive on unrelated items.  Replace participant identity
    literals with their pseudonym, other sensitive literals with ``[redacted]``
    and refresh materialised paths.
    """
    rules = _participant_replacement_rules(consent_rows)
    # In-vivo codes are named from a selected passage.  Redact only the
    # specific code records whose origin source is being withdrawn (tracked by
    # props.in_vivo_source_id); never turn those names into project-wide
    # literals that could corrupt unrelated surviving items.
    if force_redact_ids is None:
        force_redact_ids = _in_vivo_target_ids(project, purged_source_ids)
    if not rules and not sensitive_literals and not case_identifiers \
            and not force_redact_ids:
        return

    def scrub_value(value: Any) -> Any:
        if not isinstance(value, str) or not value:
            return value
        out = unicodedata.normalize("NFC", value)
        changed = False
        for literal, replacement in rules:
            if (_literal_present_flexible(out, literal)
                    or _literal_hit(out, literal)):
                new = _replace_literal_with(out, literal, replacement)
                if new != out:
                    out = new
                    changed = True
        for literal in sensitive_literals:
            if not literal:
                continue
            if (_literal_present_flexible(out, literal)
                    or _literal_hit(out, literal)):
                new = _replace_literal_with(out, literal, "[redacted]")
                if new != out:
                    out = new
                    changed = True
        if changed:
            out = re.sub(r"\s+", " ", out).strip()
        return out

    def scrub_json(value: Any) -> Any:
        if isinstance(value, str):
            return scrub_value(value)
        if isinstance(value, list):
            return [scrub_json(v) for v in value]
        if isinstance(value, dict):
            return {(scrub_value(k) if isinstance(k, str) else k): scrub_json(v)
                    for k, v in value.items()}
        return value

    def unique_sibling_name(row: Any, candidate: str) -> str:
        siblings = project.query(
            """SELECT name FROM items WHERE type = ?
               AND COALESCE(parent_id, '') = COALESCE(?, '')
               AND id != ?""",
            (row["type"], row["parent_id"], row["id"]))
        taken = {(s["name"] or "").casefold() for s in siblings}
        if candidate.casefold() not in taken:
            return candidate
        n = 2
        while f"{candidate} ({n})".casefold() in taken:
            n += 1
        return f"{candidate} ({n})"

    def scrub_embedded(text: str,
                       literals: list[str]) -> str:
        out = unicodedata.normalize("NFC", text or "")
        sentinel = "\x00"
        for literal in sorted(literals, key=len, reverse=True):
            lit = unicodedata.normalize("NFC", literal or "")
            if not lit:
                continue
            if lit in out:
                out = out.replace(lit, sentinel)
            # Case-name templates may be truncated inside the identifier;
            # scrub the longest remaining prefix (>=3 chars) outside already
            # redacted sentinel spans. Replace once per literal (no loop that
            # could re-match the replacement text).
            for plen in range(len(lit) - 1, 2, -1):
                prefix = lit[:plen]
                segments = out.split(sentinel)
                if any(prefix in seg for seg in segments):
                    out = sentinel.join(
                        seg.replace(prefix, sentinel) for seg in segments)
                    break
        return out.replace(sentinel, "[redacted]")

    _EMBED_PROTECTED_KEYS = {
        "id", "ids", "item_id", "source_id", "parent_id", "dataset_id",
        "code_id", "value_id", "identifiers", "privacy_source_ids",
        "privacy_suppressed_legacy_ids", "privacy_merged_case_ids",
        "in_vivo_source_id", "region_id", "case_id", "reference_id",
    }

    def scrub_embedded_json(value: Any, literals: list[str]) -> Any:
        if isinstance(value, str):
            return scrub_embedded(value, literals)
        if isinstance(value, list):
            return [scrub_embedded_json(v, literals) for v in value]
        if isinstance(value, dict):
            return {
                k: (v if k in _EMBED_PROTECTED_KEYS
                    else scrub_embedded_json(v, literals))
                for k, v in value.items()}
        return value

    before_paths = {
        r["id"]: r["hierarchical_name"] or ""
        for r in project.query("SELECT id, hierarchical_name FROM items")}

    changed_ids: set[str] = set()
    tracked_ids = set(tracked_case_ids or ())
    tracked_changed: set[str] = set()
    for row in project.query(
            """SELECT id, type, parent_id, name, description, nickname, props,
                      system
               FROM items ORDER BY id"""):
        if row["system"] or row["type"] == "report":
            # Saved reports have dedicated scrub logic in both purge branches
            # (content/config cleared, title set to "Redacted report").
            continue
        updates: dict[str, Any] = {}
        target_lits = (case_identifiers or {}).get(row["id"]) or []
        old_name = row["name"] or ""
        if row["id"] in force_redact_ids:
            new_name = "[redacted]"
            if new_name == old_name:
                new_name = "[redacted code]"
        else:
            new_name = scrub_value(old_name)
        if target_lits:
            new_name = scrub_embedded(new_name, target_lits)
        if new_name != old_name:
            if not new_name:
                new_name = "[redacted code]" if row["type"] == "code" \
                    else "[redacted]"
            if row["type"] == "code":
                new_name = unique_sibling_name(row, new_name)
                counts["code_names_redacted"] = counts.get(
                    "code_names_redacted", 0) + 1
            else:
                counts["item_names_redacted"] = counts.get(
                    "item_names_redacted", 0) + 1
            updates["name"] = new_name
        old_desc = row["description"] or ""
        new_desc = scrub_value(old_desc)
        if target_lits:
            new_desc = scrub_embedded(new_desc, target_lits)
        if new_desc != old_desc:
            updates["description"] = new_desc
            if row["type"] == "code":
                counts["code_descriptions_redacted"] = counts.get(
                    "code_descriptions_redacted", 0) + 1
            else:
                counts["item_descriptions_redacted"] = counts.get(
                    "item_descriptions_redacted", 0) + 1
        old_nick = row["nickname"] or ""
        new_nick = scrub_value(old_nick)
        if target_lits:
            new_nick = scrub_embedded(new_nick, target_lits)
        if new_nick != old_nick:
            updates["nickname"] = new_nick
            counts["item_nicknames_redacted"] = counts.get(
                "item_nicknames_redacted", 0) + 1
        raw_props = row["props"] or "{}"
        if raw_props and raw_props != "{}":
            try:
                props_obj = json.loads(raw_props)
            except (TypeError, ValueError):
                props_obj = None
            if isinstance(props_obj, (dict, list)):
                new_props_obj = scrub_json(props_obj)
                if target_lits:
                    new_props_obj = scrub_embedded_json(
                        new_props_obj, target_lits)
                if isinstance(new_props_obj, dict) \
                        and isinstance(new_props_obj.get("merged_identities"),
                                       list):
                    all_withdrawn_ids = [
                        v for vals in (case_identifiers or {}).values()
                        for v in vals if isinstance(v, str) and v]
                    orig_idents = (props_obj.get("merged_identities")
                                   if isinstance(props_obj, dict) else None)
                    orig_idents = orig_idents if isinstance(orig_idents, list) else []
                    kept_identities: list[Any] = []
                    all_withdrawn_cf = {
                        wid.strip().casefold()
                        for wid in all_withdrawn_ids
                        if isinstance(wid, str) and wid.strip()}
                    for idx, ident in enumerate(
                            new_props_obj["merged_identities"]):
                        bad = False
                        source_ident = (orig_idents[idx]
                                        if idx < len(orig_idents)
                                        and isinstance(orig_idents[idx], dict)
                                        else ident)
                        if isinstance(source_ident, dict):
                            entry_ids = {
                                str(x).strip().casefold()
                                for x in (source_ident.get("identifiers") or [])
                                if isinstance(x, str) and x.strip()}
                            if entry_ids:
                                # Merge/split records carry the withdrawn
                                # dataset identifiers they originated from.
                                bad = bool(entry_ids & all_withdrawn_cf)
                            else:
                                for key in ("name", "alias"):
                                    val = source_ident.get(key)
                                    if not isinstance(val, str) or not val:
                                        continue
                                    cleaned = scrub_value(val)
                                    if cleaned != val:
                                        bad = True
                                    if val.strip().casefold() in all_withdrawn_cf:
                                        bad = True
                        if not bad:
                            kept_identities.append(ident)
                    if kept_identities:
                        new_props_obj["merged_identities"] = kept_identities
                    else:
                        new_props_obj.pop("merged_identities", None)
                if new_props_obj != props_obj:
                    updates["props"] = json.dumps(
                        new_props_obj, ensure_ascii=False, sort_keys=True)
                    counts["item_props_redacted"] = counts.get(
                        "item_props_redacted", 0) + 1
        if updates:
            sets = ", ".join(f"{column} = ?" for column in updates)
            project.execute(
                f"UPDATE items SET {sets}, modified_at = ? WHERE id = ?",
                (*updates.values(), now, row["id"]))
            changed_ids.add(row["id"])
            if row["type"] == "case" and row["id"] in tracked_ids:
                tracked_changed.add(row["id"])

    for iid in sorted(changed_ids):
        try:
            items_svc._refresh_descendant_paths(project, iid)
        except KeyError:
            pass
    after_paths = {
        r["id"]: r["hierarchical_name"] or ""
        for r in project.query("SELECT id, hierarchical_name FROM items")}
    path_changes = sum(
        1 for iid, old in before_paths.items()
        if after_paths.get(iid, old) != old)
    if path_changes:
        counts["item_paths_refreshed"] = counts.get(
            "item_paths_refreshed", 0) + path_changes

    # Select-option dictionaries may have been created from participant
    # values; scrub labels/value keys and keep dependent value text in sync.
    option_changed = 0
    option_rows = [dict(r) for r in project.query(
        "SELECT id, attribute_id, label, value_key FROM attribute_options "
        "ORDER BY attribute_id, ordinal, id")]
    taken_labels: dict[str, set[str]] = {}
    taken_keys: dict[str, set[str]] = {}
    for row in option_rows:
        aid = row["attribute_id"]
        taken_labels.setdefault(aid, set()).add(row["label"] or "")
        if isinstance(row["value_key"], str) and row["value_key"]:
            taken_keys.setdefault(aid, set()).add(row["value_key"])
    for row in option_rows:
        aid = row["attribute_id"]
        old_label = row["label"] or ""
        new_label = scrub_value(old_label)
        if not new_label:
            new_label = "[redacted]"
        old_key = row["value_key"]
        new_key = scrub_value(old_key) if isinstance(old_key, str) else old_key
        if new_label != old_label or new_key != old_key:
            # Preserve both unique label and unambiguous value_key lookup: if
            # the scrubbed label/key collides with another option, suffix both
            # consistently so selecting the original pseudonym stays stable.
            taken_l = taken_labels.setdefault(aid, set())
            taken_k = taken_keys.setdefault(aid, set())
            if new_label != old_label and (new_label in taken_l
                                           or new_label in taken_k):
                candidate = new_label
                n = 2
                while candidate in taken_l or candidate in taken_k:
                    candidate = f"{new_label} ({n})"
                    n += 1
                new_label = candidate
                new_key = candidate
            elif isinstance(new_key, str) and new_key:
                if new_key != old_key and (new_key in taken_l
                                           or new_key in taken_k):
                    taken_l.discard(old_label)
                    taken_k.discard(old_key)
                    candidate = new_label
                    n = 2
                    while candidate in taken_l or candidate in taken_k:
                        candidate = f"{new_label} ({n})"
                        n += 1
                    new_key = candidate
            taken_l.discard(old_label)
            if isinstance(old_key, str) and old_key:
                taken_k.discard(old_key)
            taken_l.add(new_label)
            if isinstance(new_key, str) and new_key:
                taken_k.add(new_key)
            project.execute(
                "UPDATE attribute_options SET label = ?, value_key = ?, "
                "modified_at = ? WHERE id = ?",
                (new_label, new_key, now, row["id"]))
            affected_items = {r["item_id"] for r in project.query(
                "SELECT item_id FROM attribute_values WHERE option_id = ?",
                (row["id"],))}
            project.execute(
                "UPDATE attribute_values SET value_text = ?, modified_at = ? "
                "WHERE option_id = ?", (new_label, now, row["id"]))
            option_changed += 1
            if tracked_ids:
                tracked_changed.update(affected_items & tracked_ids)
    if option_changed:
        counts["attribute_options_redacted"] = counts.get(
            "attribute_options_redacted", 0) + option_changed

    # Scrub attribute values (case and file classifications) whose free text
    # carries a withdrawn participant literal or sensitive literal.
    av_changed = 0
    for row in project.query(
            "SELECT id, item_id, value_text FROM attribute_values "
            "WHERE value_text IS NOT NULL AND value_text != '' ORDER BY id"):
        old_val = row["value_text"]
        new_val = scrub_value(old_val)
        if new_val == old_val:
            continue
        project.execute(
            "UPDATE attribute_values SET value_text = ?, modified_at = ? "
            "WHERE id = ?", (new_val, now, row["id"]))
        av_changed += 1
        if row["item_id"] in tracked_ids:
            tracked_changed.add(row["item_id"])
    if av_changed:
        counts["attribute_values_scrubbed"] = counts.get(
            "attribute_values_scrubbed", 0) + av_changed
    if tracked_ids:
        counts["cases_scrubbed"] = counts.get("cases_scrubbed", 0) + len(
            tracked_changed)

    # Annotations and link labels on surviving items.
    ann_changed = 0
    for row in project.query("SELECT id, text FROM annotations"):
        old = row["text"] or ""
        new = scrub_value(old)
        if new != old:
            project.execute(
                "UPDATE annotations SET text = ?, modified_at = ? WHERE id = ?",
                (new, now, row["id"]))
            ann_changed += 1
    if ann_changed:
        counts["item_annotations_redacted"] = counts.get(
            "item_annotations_redacted", 0) + ann_changed
    link_changed = 0
    for row in project.query("SELECT id, name, description FROM links"):
        updates = {}
        old_name = row["name"] or ""
        new_name = scrub_value(old_name)
        if new_name != old_name:
            updates["name"] = new_name
        old_desc = row["description"] or ""
        new_desc = scrub_value(old_desc)
        if new_desc != old_desc:
            updates["description"] = new_desc
        if updates:
            sets = ", ".join(f"{column} = ?" for column in updates)
            project.execute(
                f"UPDATE links SET {sets}, modified_at = ? WHERE id = ?",
                (*updates.values(), now, row["id"]))
            link_changed += 1
    if link_changed:
        counts["item_links_redacted"] = counts.get(
            "item_links_redacted", 0) + link_changed


def _remap_spans_after_redaction(project: Project, item_id: str,
                                 old: str, new: str, now: str) -> None:
    """Keep surviving anchors valid when residual sentence redaction edits text."""
    if old == new:
        return
    opcodes = difflib.SequenceMatcher(
        None, old, new, autojunk=False).get_opcodes()

    def map_pos(pos: int) -> int:
        pos = max(0, min(len(old), pos))
        for tag, i1, i2, j1, j2 in opcodes:
            if tag == "equal":
                if i1 <= pos <= i2:
                    return j1 + (pos - i1)
            elif i1 <= pos <= i2:
                if tag == "delete":
                    return j1
                if i2 == i1:
                    return j1
                if pos <= i1:
                    return j1
                if pos >= i2:
                    return j2
                ratio = (pos - i1) / float(i2 - i1)
                return j1 + int(round(ratio * (j2 - j1)))
        return len(new)

    def mapped(start: int, length: int) -> tuple[int, int]:
        ns = map_pos(start)
        ne = map_pos(start + length)
        ns = max(0, min(len(new), ns))
        ne = max(ns, min(len(new), ne))
        if ne == ns and len(new) > 0 and length > 0:
            if ns < len(new):
                ne = ns + 1
            else:
                ns = max(0, len(new) - 1)
                ne = ns + 1
        return ns, ne - ns

    for row in project.query(
            "SELECT id, start_x, length_x FROM coding_references "
            "WHERE source_id = ? AND region_id IS NULL", (item_id,)):
        ns, nl = mapped(int(row["start_x"] or 0), int(row["length_x"] or 0))
        if ns != row["start_x"] or nl != row["length_x"]:
            project.execute(
                "UPDATE coding_references SET start_x = ?, length_x = ?, "
                "modified_at = ? WHERE id = ?", (ns, nl, now, row["id"]))
    for row in project.query(
            "SELECT id, start_x, length_x FROM annotations "
            "WHERE item_id = ? AND region_id IS NULL", (item_id,)):
        ns, nl = mapped(int(row["start_x"] or 0), int(row["length_x"] or 0))
        if ns != row["start_x"] or nl != row["length_x"]:
            project.execute(
                "UPDATE annotations SET start_x = ?, length_x = ?, "
                "modified_at = ? WHERE id = ?", (ns, nl, now, row["id"]))
    for row in project.query(
            "SELECT id, start_x, length_x FROM regions WHERE source_id = ?",
            (item_id,)):
        ns, nl = mapped(int(row["start_x"] or 0), int(row["length_x"] or 0))
        if ns != row["start_x"] or nl != row["length_x"]:
            project.execute(
                "UPDATE regions SET start_x = ?, length_x = ?, "
                "modified_at = ? WHERE id = ?", (ns, nl, now, row["id"]))
    for row in project.query(
            "SELECT id, start_x, length_x FROM case_source_links "
            "WHERE source_id = ? AND link_kind = 'span'", (item_id,)):
        ns, nl = mapped(int(row["start_x"] or 0), int(row["length_x"] or 0))
        if new and nl <= 0:
            ns, nl = max(0, min(len(new) - 1, ns)), 1
        if not new or nl <= 0:
            project.execute(
                "DELETE FROM case_source_links WHERE id = ?", (row["id"],))
            continue
        if ns != row["start_x"] or nl != row["length_x"]:
            project.execute(
                "UPDATE case_source_links SET start_x = ?, length_x = ?, "
                "modified_at = ? WHERE id = ?", (ns, nl, now, row["id"]))
    for side, item_col, region_col, start_col, len_col in (
        ("from", "from_item_id", "from_region_id", "from_start_x", "from_length_x"),
        ("to", "to_item_id", "to_region_id", "to_start_x", "to_length_x"),
    ):
        for row in project.query(
                f"SELECT id, {start_col} AS start_x, {len_col} AS length_x "
                f"FROM links WHERE {item_col} = ? AND {region_col} IS NULL "
                f"AND {len_col} > 0", (item_id,)):
            ns, nl = mapped(int(row["start_x"] or 0), int(row["length_x"] or 0))
            if ns != row["start_x"] or nl != row["length_x"]:
                project.execute(
                    f"UPDATE links SET {start_col} = ?, {len_col} = ?, "
                    "modified_at = ? WHERE id = ?", (ns, nl, now, row["id"]))
    for row in project.query(
            "SELECT id, start_x, length_x FROM ai_suggestions "
            "WHERE source_id = ?", (item_id,)):
        ns, nl = mapped(int(row["start_x"] or 0), int(row["length_x"] or 0))
        if ns != row["start_x"] or nl != row["length_x"]:
            project.execute(
                "UPDATE ai_suggestions SET start_x = ?, length_x = ?, "
                "updated_at = ? WHERE id = ?", (ns, nl, now, row["id"]))


def _redact_question_source_rows(project: Project,
                                  ds_rows_by_key: dict[tuple[str, int], dict[str, Any]],
                                  dataset_row_keys: set[tuple[str, int]],
                                  now: str) -> None:
    """Redact withdrawn respondent blocks from shared per-question sources.

    Uses recorded cell-region spans so multiline / multi-paragraph answers are
    removed as whole blocks (not just their first line), while other
    respondents' text is retained and spans remapped.
    """
    removed: dict[str, set[int]] = {}
    identifiers: dict[str, set[str]] = {}
    for key in dataset_row_keys:
        drow = ds_rows_by_key.get(key) or {}
        ds_id, row_idx = key
        removed.setdefault(ds_id, set()).add(int(row_idx))
        ident = drow.get("identifier")
        if isinstance(ident, str) and ident:
            identifiers.setdefault(ds_id, set()).add(ident)
    for ds_id, row_idxs in removed.items():
        try:
            qcols = [dict(r) for r in project.query(
                "SELECT source_id FROM dataset_columns WHERE dataset_id = ? "
                "AND source_id IS NOT NULL", (ds_id,))]
        except sqlite3.DatabaseError:
            qcols = []
        q_sids = {r["source_id"] for r in qcols if r.get("source_id")}
        if not q_sids:
            for srow in project.query(
                    "SELECT s.item_id, s.metadata, i.props AS props "
                    "FROM sources s JOIN items i ON i.id = s.item_id"):
                try:
                    meta = json.loads(srow["metadata"] or "{}")
                except (TypeError, ValueError):
                    meta = None
                if not isinstance(meta, dict):
                    continue
                if meta.get("dataset_id") == ds_id and (
                        meta.get("origin") == "survey_question"
                        or (isinstance(srow["props"], str)
                            and '"survey_question"' in srow["props"])):
                    q_sids.add(srow["item_id"])
        row_idents = identifiers.get(ds_id, set())
        for sid in sorted(q_sids):
            row = project.query_one(
                "SELECT plain_text FROM sources WHERE item_id = ?", (sid,))
            if row is None:
                continue
            old = row["plain_text"] or ""
            if not old:
                continue
            region_rows = [dict(r) for r in project.query(
                "SELECT id, start_x, length_x, properties FROM regions "
                "WHERE source_id = ?", (sid,))]
            removed_regions: list[dict[str, Any]] = []
            removed_region_ids: list[str] = []
            for reg in region_rows:
                try:
                    props_obj = json.loads(reg.get("properties") or "{}")
                except (TypeError, ValueError):
                    props_obj = None
                if not isinstance(props_obj, dict):
                    continue
                if props_obj.get("dataset_id") not in (None, ds_id):
                    continue
                try:
                    ridx = props_obj.get("row_index")
                    if ridx is not None and int(ridx) in row_idxs:
                        removed_regions.append(reg)
                        removed_region_ids.append(reg["id"])
                except (TypeError, ValueError):
                    continue
            spans: list[tuple[int, int]] = []
            for reg in removed_regions:
                rx = int(reg.get("start_x") or 0)
                rl = int(reg.get("length_x") or 0)
                if rl <= 0:
                    continue
                line_start = old.rfind("\n", 0, rx) + 1
                start = line_start if old[line_start:line_start + 1] == "[" else rx
                spans.append((start, min(len(old), rx + rl)))
            # Empty-answer rows have no region; remove their [identifier] line.
            # Lines inside another respondent's recorded answer region (for
            # example a multiline answer containing "[A] ...") must be kept.
            def _inside_any_region(pos: int) -> bool:
                for reg in region_rows:
                    try:
                        props_obj = json.loads(reg.get("properties") or "{}")
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(props_obj, dict):
                        continue
                    if props_obj.get("dataset_id") not in (None, ds_id):
                        continue
                    rs = int(reg.get("start_x") or 0)
                    rl = int(reg.get("length_x") or 0)
                    if rl > 0 and rs <= pos < rs + rl:
                        return True
                return False
            for m in re.finditer(
                    r"(?m)(?:^|\n\n)\[([^\]\n]*)\][^\n]*", old):
                ident = m.group(1).strip()
                if ident not in row_idents:
                    continue
                s0 = m.start()
                if old.startswith("\n\n", s0):
                    s0 += 2
                e0 = m.end()
                if any(a <= s0 < b for a, b in spans):
                    continue
                if _inside_any_region(s0):
                    continue
                spans.append((s0, e0))
            if not spans:
                continue
            spans.sort()
            merged: list[tuple[int, int]] = []
            for a, b in spans:
                if b <= a:
                    continue
                if merged and a <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], b))
                else:
                    merged.append((a, b))
            parts: list[str] = []
            pos = 0
            for a, b in merged:
                parts.append(old[pos:a])
                parts.append("[redacted]")
                pos = b
            parts.append(old[pos:])
            new = "".join(parts)
            if new != old:
                project.execute(
                    "UPDATE sources SET plain_text = ?, modified_at = ? "
                    "WHERE item_id = ?", (new, now, sid))
                _remap_spans_after_redaction(project, sid, old, new, now)
            if removed_region_ids:
                project.execute(
                    f"DELETE FROM regions WHERE id IN ({_ph(removed_region_ids)})",
                    removed_region_ids)


def _redact_single_layout_rows(project: Project,
                               ds_rows_by_key: dict[tuple[str, int], dict[str, Any]],
                               dataset_row_keys: set[tuple[str, int]],
                               now: str) -> None:
    """Remove withdrawn records (including duplicate merged rows) from a
    single-layout survey anchor text and stored original bytes."""
    import csv
    import io
    removed: dict[str, set[int]] = {}
    removed_idents: dict[str, set[str]] = {}
    for key in dataset_row_keys:
        ds_id, row_idx = key
        removed.setdefault(ds_id, set()).add(int(row_idx))
        drow = ds_rows_by_key.get(key) or {}
        ident = drow.get("identifier")
        if isinstance(ident, str) and ident.strip():
            removed_idents.setdefault(ds_id, set()).add(
                _canonical_identifier(ident).casefold())
    from . import datasets as datasets_svc
    from . import sources as sources_svc

    def _ident_key(value: Any) -> str:
        return _canonical_identifier(value).casefold()

    for ds_id, row_idxs in removed.items():
        ds_row = project.query_one(
            "SELECT layout, id_column FROM datasets WHERE source_id = ?",
            (ds_id,))
        if ds_row is None or ds_row["layout"] != "single":
            continue
        id_col = ds_row["id_column"]
        src_row = project.query_one(
            "SELECT item_id, metadata, plain_text FROM sources WHERE item_id = ?",
            (ds_id,))
        if src_row is None:
            continue
        old_text = src_row["plain_text"] or ""
        try:
            meta = json.loads(src_row["metadata"] or "{}")
        except (TypeError, ValueError):
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        try:
            row_indices_all = [int(r["row_index"]) for r in project.query(
                "SELECT row_index FROM dataset_rows WHERE dataset_id = ? "
                "ORDER BY row_index", (ds_id,))]
        except sqlite3.DatabaseError:
            row_indices_all = []
        target_positions = {
            pos for pos, ridx in enumerate(row_indices_all)
            if ridx in row_idxs}
        content = None
        try:
            content = sources_svc.get_content(project, ds_id)
        except Exception:
            content = None
        idents = removed_idents.get(ds_id, set())
        headers: list[str] | None = None
        body: list[list[str]] = []
        new_bytes: bytes | None = None
        encoding = meta.get("encoding") or "utf-8-sig"
        delimiter = meta.get("delimiter") or ","
        if content is not None:
            try:
                decoded = content.decode(encoding if encoding != "utf-8"
                                         else "utf-8-sig")
                parsed = list(csv.reader(
                    io.StringIO(decoded, newline=""), delimiter=delimiter))
            except Exception:
                parsed = []
            if parsed:
                headers = parsed[0]
                data_rows = parsed[1:]
                if len(data_rows) == len(row_indices_all):
                    kept = [row for i, row in enumerate(data_rows)
                            if i not in target_positions]
                else:
                    # merge_rows / skipped-empty layouts: physical rows can
                    # outnumber dataset rows; remove rows by identifier value
                    # (and positional fallback for any unmatched target).
                    id_idx = (int(id_col) if id_col is not None
                              and 0 <= int(id_col) < len(headers) else None)
                    kept = []
                    matched = False
                    for row in data_rows:
                        raw = (row[id_idx] if id_idx is not None
                               and id_idx < len(row) else "")
                        if id_idx is not None and _ident_key(raw) in idents:
                            matched = True
                            continue
                        kept.append(row)
                    if not matched and target_positions:
                        # suffix-like identifier rewrites: fall back to
                        # positions among dataset rows.
                        kept = [row for i, row in enumerate(data_rows)
                                if i not in target_positions]
                buf = io.StringIO(newline="")
                writer = csv.writer(buf, delimiter=delimiter,
                                    lineterminator="\r\n")
                writer.writerow(headers)
                writer.writerows(kept)
                try:
                    new_bytes = buf.getvalue().encode(encoding)
                except Exception:
                    new_bytes = buf.getvalue().encode("utf-8")
                ignored = set(meta.get("ignored_columns") or [])
                included = [i for i, h in enumerate(headers)
                            if h not in ignored]
                body = [[row[i] if i < len(row) else "" for i in included]
                        for row in kept]
                flat_headers = [headers[i] for i in included]
        if headers is None:
            meta_headers = list(meta.get("columns") or [])
            flat_headers = list(meta_headers)
            markers = list(re.finditer(r"(?m)^\[Row (\d+)\] ", old_text))
            kept_chunks: list[str] = []
            if markers:
                chunks = []
                for i, marker in enumerate(markers):
                    end_pos = (markers[i + 1].start()
                               if i + 1 < len(markers) else len(old_text))
                    chunks.append(old_text[marker.start():end_pos].rstrip("\n"))
                if len(chunks) == len(row_indices_all):
                    kept_chunks = [c for i, c in enumerate(chunks)
                                   if i not in target_positions]
                else:
                    header_name = None
                    if id_col is not None and 0 <= int(id_col) < len(meta_headers):
                        header_name = meta_headers[int(id_col)]
                    for chunk in chunks:
                        drop = False
                        if header_name:
                            mval = re.search(
                                r"(?:^|; |\n)" + re.escape(header_name)
                                + r": ([^;\n]*)", chunk)
                            if mval is not None and idents:
                                drop = _ident_key(mval.group(1)) in idents
                        if not drop:
                            kept_chunks.append(chunk)
                    if not kept_chunks and target_positions:
                        kept_chunks = [c for i, c in enumerate(chunks)
                                       if i not in target_positions]
            else:
                kept_chunks = [old_text]
            new_text = "\n".join(kept_chunks)
        else:
            new_text = datasets_svc._flatten_table(flat_headers, body)
        sources_svc.rewrite_dataset_anchor_content(
            project, ds_id, plain_text=new_text,
            content_bytes=new_bytes)
        if new_text != old_text:
            _remap_spans_after_redaction(project, ds_id, old_text, new_text, now)


def _redact_residual_stores(project: Project, literals: list[str],
                            counts: dict[str, Any], now: str) -> None:
    """Sentence-redact withdrawn literals/PII left in surviving free-text stores."""
    from . import privacy as privacy_svc

    def redact_text(value: str) -> str:
        if not value:
            return value
        out = _redact_statement_sentences(value, literals)
        # Also blank sentences containing pattern PII (email/phone/etc.) that
        # does not appear verbatim in the withdrawn literal list.
        findings = privacy_svc._scan_text(out, [])
        if not findings:
            return out
        ranges = [(f["start"], f["end"]) for f in findings]
        parts: list[str] = []
        pos = 0
        for seg in re.finditer(r"[^.!?。！？\n]+[.!?。！？]*", out):
            start, end = seg.span()
            parts.append(out[pos:start])
            if any(ms < end + 1 and me > start for ms, me in ranges):
                parts.append("[redacted]")
            else:
                parts.append(seg.group(0))
            pos = end
        parts.append(out[pos:])
        return "".join(parts)

    def redact_obj(value: Any) -> tuple[Any, bool]:
        if isinstance(value, str):
            new = redact_text(value)
            return new, new != value
        if isinstance(value, list):
            changed = False
            out = []
            for item in value:
                new_item, ch = redact_obj(item)
                out.append(new_item)
                changed = changed or ch
            return out, changed
        if isinstance(value, dict):
            changed = False
            out: dict[Any, Any] = {}
            for k, v in value.items():
                new_k, ch_k = redact_obj(k) if isinstance(k, str) else (k, False)
                new_v, ch_v = redact_obj(v)
                out[new_k] = new_v
                changed = changed or ch_k or ch_v
            return out, changed
        return value, False

    text_changed_fts = False
    memo_n = source_n = 0
    for row in project.query(
            "SELECT s.item_id, s.plain_text, i.type FROM sources s "
            "JOIN items i ON i.id = s.item_id ORDER BY s.item_id"):
        old = row["plain_text"] or ""
        new = redact_text(old)
        if new != old:
            project.execute(
                "UPDATE sources SET plain_text = ?, modified_at = ? "
                "WHERE item_id = ?", (new, now, row["item_id"]))
            _remap_spans_after_redaction(
                project, row["item_id"], old, new, now)
            text_changed_fts = True
            if row["type"] == "memo":
                memo_n += 1
            else:
                source_n += 1
    if text_changed_fts:
        _rebuild_fts_clean(project)
        counts["fts_rebuilt"] = 1
    if memo_n:
        counts["residual_memos_redacted"] = memo_n
    if source_n:
        counts["residual_sources_redacted"] = source_n

    meta_n = 0
    for row in project.query("SELECT item_id, metadata FROM sources"):
        raw = row["metadata"] or "{}"
        try:
            obj = json.loads(raw)
        except (TypeError, ValueError):
            continue
        new_obj, changed = redact_obj(obj)
        if changed:
            project.execute(
                "UPDATE sources SET metadata = ?, modified_at = ? "
                "WHERE item_id = ?",
                (json.dumps(new_obj, ensure_ascii=False), now, row["item_id"]))
            meta_n += 1
    if meta_n:
        counts["residual_metadata_redacted"] = meta_n

    ann_n = 0
    for row in project.query("SELECT id, text FROM annotations"):
        old = row["text"] or ""
        new = redact_text(old)
        if new != old:
            project.execute(
                "UPDATE annotations SET text = ?, modified_at = ? WHERE id = ?",
                (new, now, row["id"]))
            ann_n += 1
    if ann_n:
        counts["residual_annotations_redacted"] = ann_n

    # Settings-backed stores: logbook, chat, statement, prompts.
    settings = project.settings()
    settings_changed = False
    for key, count_key in (
            ("logbook", "residual_logbook_redacted"),
            ("ai_chat_sessions", "residual_chat_redacted"),
            ("ai_use_statement", "residual_statement_redacted"),
            ("ai_prompts", "residual_prompts_redacted")):
        if key not in settings:
            continue
        new_val, changed = redact_obj(settings[key])
        if changed:
            settings[key] = new_val
            settings_changed = True
            counts[count_key] = counts.get(count_key, 0) + 1
    if settings_changed:
        project.update_settings(**{
            key: settings[key] for key in
            ("logbook", "ai_chat_sessions", "ai_use_statement", "ai_prompts")
            if key in settings})

    report_n = 0
    for row in project.query("SELECT item_id, content, config FROM reports"):
        old_content = row["content"] or ""
        new_content = redact_text(old_content)
        try:
            cfg = json.loads(row["config"] or "{}")
        except (TypeError, ValueError):
            cfg = {}
        new_cfg, cfg_changed = redact_obj(cfg)
        if new_content != old_content or cfg_changed:
            project.execute(
                "UPDATE reports SET content = ?, config = ?, modified_at = ? "
                "WHERE item_id = ?",
                (new_content, json.dumps(new_cfg, ensure_ascii=False), now,
                 row["item_id"]))
            report_n += 1
    if report_n:
        counts["residual_reports_redacted"] = report_n

    fw_n = 0
    for row in project.query(
            "SELECT row_item_id, col_item_id, summary FROM framework_summaries"):
        old = row["summary"] or ""
        new = redact_text(old)
        if new != old:
            project.execute(
                "UPDATE framework_summaries SET summary = ?, char_count = ?, "
                "updated_at = ? WHERE row_item_id = ? AND col_item_id = ?",
                (new, len(new), now, row["row_item_id"], row["col_item_id"]))
            fw_n += 1
    if fw_n:
        counts["residual_framework_cells_redacted"] = fw_n

    fw_link_n = 0
    for row in project.query(
            "SELECT id, anchor_quote, summary_quote, note "
            "FROM framework_summary_links"):
        updates: dict[str, str] = {}
        for col in ("anchor_quote", "summary_quote", "note"):
            old = row[col] or ""
            new = redact_text(old)
            if new != old:
                updates[col] = new
        if updates:
            sets = ", ".join(f"{k} = ?" for k in updates)
            project.execute(
                f"UPDATE framework_summary_links SET {sets} WHERE id = ?",
                (*updates.values(), row["id"]))
            fw_link_n += 1
    if fw_link_n:
        counts["residual_framework_links_redacted"] = fw_link_n

    query_n = 0
    for row in project.query("SELECT item_id, criteria FROM queries"):
        try:
            crit = json.loads(row["criteria"] or "{}")
        except (TypeError, ValueError):
            continue
        new_crit, changed = redact_obj(crit)
        if changed:
            project.execute(
                "UPDATE queries SET criteria = ?, modified_at = ? "
                "WHERE item_id = ?",
                (json.dumps(new_crit, ensure_ascii=False), now, row["item_id"]))
            query_n += 1
    if query_n:
        counts["residual_queries_redacted"] = query_n

    matrix_n = 0
    for row in project.query("SELECT item_id, config, layout FROM matrices"):
        try:
            cfg = json.loads(row["config"] or "{}")
            layout = json.loads(row["layout"] or "{}")
        except (TypeError, ValueError):
            continue
        new_cfg, c1 = redact_obj(cfg)
        new_layout, c2 = redact_obj(layout)
        if c1 or c2:
            project.execute(
                "UPDATE matrices SET config = ?, layout = ?, modified_at = ? "
                "WHERE item_id = ?",
                (json.dumps(new_cfg, ensure_ascii=False),
                 json.dumps(new_layout, ensure_ascii=False), now, row["item_id"]))
            matrix_n += 1
    if matrix_n:
        counts["residual_matrices_redacted"] = matrix_n

    opt_n = 0
    opt_rows = [dict(r) for r in project.query(
        "SELECT id, attribute_id, label, value_key FROM attribute_options "
        "ORDER BY attribute_id, ordinal, id")]
    opt_taken: dict[str, set[str]] = {}
    opt_keys: dict[str, set[str]] = {}
    for row in opt_rows:
        aid = row["attribute_id"]
        opt_taken.setdefault(aid, set()).add(row["label"] or "")
        if isinstance(row["value_key"], str) and row["value_key"]:
            opt_keys.setdefault(aid, set()).add(row["value_key"])
    for row in opt_rows:
        aid = row["attribute_id"]
        old_label = row["label"] or ""
        new_label = redact_text(old_label) or "[redacted]"
        old_key = row["value_key"]
        new_key = redact_text(old_key) if isinstance(old_key, str) else old_key
        if new_label != old_label or new_key != old_key:
            taken_l = opt_taken.setdefault(aid, set())
            taken_k = opt_keys.setdefault(aid, set())
            if new_label != old_label and (new_label in taken_l
                                           or new_label in taken_k):
                candidate = new_label
                n = 2
                while candidate in taken_l or candidate in taken_k:
                    candidate = f"{new_label} ({n})"
                    n += 1
                new_label = candidate
                new_key = candidate
            elif isinstance(new_key, str) and new_key:
                if new_key != old_key and (new_key in taken_l
                                           or new_key in taken_k):
                    taken_l.discard(old_label)
                    taken_k.discard(old_key)
                    candidate = new_label
                    n = 2
                    while candidate in taken_l or candidate in taken_k:
                        candidate = f"{new_label} ({n})"
                        n += 1
                    new_key = candidate
            taken_l.discard(old_label)
            if isinstance(old_key, str) and old_key:
                taken_k.discard(old_key)
            taken_l.add(new_label)
            if isinstance(new_key, str) and new_key:
                taken_k.add(new_key)
            project.execute(
                "UPDATE attribute_options SET label = ?, value_key = ?, "
                "modified_at = ? WHERE id = ?",
                (new_label, new_key, now, row["id"]))
            project.execute(
                "UPDATE attribute_values SET value_text = ?, modified_at = ? "
                "WHERE option_id = ?", (new_label, now, row["id"]))
            opt_n += 1
    if opt_n:
        counts["residual_attribute_options_redacted"] = opt_n

    av_n = 0
    for row in project.query(
            "SELECT id, value_text FROM attribute_values "
            "WHERE value_text IS NOT NULL AND value_text != ''"):
        old = row["value_text"]
        new = redact_text(old)
        if new != old:
            project.execute(
                "UPDATE attribute_values SET value_text = ?, modified_at = ? "
                "WHERE id = ?", (new, now, row["id"]))
            av_n += 1
    if av_n:
        counts["residual_attribute_values_redacted"] = av_n


def _redact_statement_sentences(text: str, literals: list[str]) -> str:
    """Redact only sentences that mention withdrawn literals.

    Literals are matched across the whole narrative with whitespace-flexible
    patterns BEFORE sentence segmentation, so contacts such as
    ``Unit 3.\\nMain Road`` or names split by line breaks are still caught.
    Unaffected sentences survive; any sentence overlapping a match becomes
    ``[redacted]``.
    """
    norm = unicodedata.normalize("NFC", text or "")
    matches: list[tuple[int, int]] = []
    for literal in literals:
        lit = unicodedata.normalize("NFC", literal or "").strip()
        if not lit:
            continue
        boundary = len(lit) <= 3 and lit.isascii()
        pattern = _flexible_literal_pattern(lit, word_boundary=boundary)
        for match in re.finditer(pattern, norm, re.IGNORECASE):
            matches.append((match.start(), match.end()))
    if not matches:
        if (_raw_literal_match(norm, literals)
                or _matches_literals(norm, literals)):
            return "[redacted]"
        return norm
    out: list[str] = []
    pos = 0
    # A sentence includes its trailing punctuation; newlines separate blocks.
    for seg in re.finditer(r"[^.!?。！？\n]+[.!?。！？]*", norm):
        start, end = seg.span()
        out.append(norm[pos:start])
        if any(ms < end and me > start for ms, me in matches):
            out.append("[redacted]")
        else:
            out.append(seg.group(0))
        pos = end
    out.append(norm[pos:])
    result = "".join(out)
    if (_raw_literal_match(result, literals)
            or _matches_literals(result, literals)):
        return "[redacted]"
    return result


def _scrub_string(value: str, purge_ids: set[str],
                  literals: list[str]) -> str:
    # Whole-field redaction for any string touching a sensitive literal keeps
    # surrounding free text from surviving a short-name match (e.g. "Li" in
    # "li VIA interview"); ids embedded in longer values are removed in place.
    if literals and _matches_literals(value, literals):
        return "[redacted]"
    out = value
    for pid in purge_ids:
        if pid and pid in out:
            out = out.replace(pid, "[redacted]")
    return out


def _scrub_json_value(value: Any, purge_ids: set[str],
                      literals: list[str], *, key: str | None = None,
                      protect_keys: frozenset[str] = frozenset(),
                      config_mode: bool = False,
                      scrub_keys: bool = False) -> tuple[Any, bool]:
    """Recursively scrub ids/literals from JSON string values, keeping schema."""
    if isinstance(value, str):
        if config_mode and key == "blocks":
            return value, False
        if (not scrub_keys) and key in protect_keys:
            if key in _PROTECTED_FREETEXT_KEYS:
                new = _scrub_string(value, purge_ids, literals)
                return new, new != value
            return value, False
        if (not scrub_keys) and key in _ID_KEYS:
            out = value
            for pid in purge_ids:
                if pid and pid in out:
                    out = out.replace(pid, "[redacted]")
            return out, out != value
        if (not scrub_keys) and key in _STRUCTURAL_KEYS:
            return value, False
        if key == "hierarchical_name":
            new = _replace_sensitive_literals(value, literals)
            for pid in purge_ids:
                if pid and pid in new:
                    new = new.replace(pid, "[redacted]")
            return new, new != value
        stripped = value.lstrip()
        if stripped.startswith(("{", "[")):
            try:
                nested = json.loads(value)
            except (TypeError, ValueError):
                nested = None
            if isinstance(nested, (dict, list)):
                is_config = ((config_mode or (
                    key == "config" and not scrub_keys))
                    and key != "title")
                if key == "criteria" and protect_keys:
                    # Saved-query/journal criteria JSON keeps structural keys
                    # (mode/booleans/distance) while free-text values scrub.
                    nested_protect = protect_keys
                    nested_scrub_keys = not is_config
                elif is_config:
                    nested_protect = _CONFIG_PROTECT_KEYS
                    nested_scrub_keys = False
                else:
                    nested_protect = frozenset()
                    nested_scrub_keys = True
                scrubbed_nested, nested_changed = _scrub_json_value(
                    nested, purge_ids, literals,
                    protect_keys=nested_protect,
                    config_mode=is_config,
                    scrub_keys=nested_scrub_keys)
                if nested_changed:
                    return json.dumps(
                        scrubbed_nested, ensure_ascii=False, sort_keys=True), True
                return value, False
        new = _scrub_string(value, purge_ids, literals)
        return new, new != value
    if isinstance(value, list):
        changed = False
        out_list: list[Any] | None = None
        for index, item in enumerate(value):
            new_item, item_changed = _scrub_json_value(
                item, purge_ids, literals, key=key,
                protect_keys=protect_keys, config_mode=config_mode,
                scrub_keys=scrub_keys)
            if item_changed:
                if out_list is None:
                    out_list = list(value)
                out_list[index] = new_item
                changed = True
        return (out_list if out_list is not None else value), changed
    if isinstance(value, dict):
        changed = False
        out_dict: dict[str, Any] | None = None
        for k, v in value.items():
            new_key = k
            if (scrub_keys and k not in protect_keys
                    and isinstance(k, str)
                    and _raw_literal_match(k, literals)):
                new_key = "[redacted]"
                changed = True
            if k in protect_keys:
                if k in _PROTECTED_FREETEXT_KEYS:
                    new_v, v_changed = _scrub_json_value(
                        v, purge_ids, literals, key=k,
                        protect_keys=protect_keys, config_mode=config_mode,
                        scrub_keys=False)
                    if v_changed or new_key != k:
                        if out_dict is None:
                            out_dict = dict(value)
                        if new_key != k:
                            out_dict.pop(k, None)
                        out_dict[new_key] = new_v
                        changed = True
                elif new_key != k:
                    if out_dict is None:
                        out_dict = dict(value)
                    out_dict.pop(k, None)
                    out_dict[new_key] = v
                    changed = True
                continue
            if (not scrub_keys) and k in _STRUCTURAL_KEYS:
                if new_key != k:
                    if out_dict is None:
                        out_dict = dict(value)
                    out_dict.pop(k, None)
                    out_dict[new_key] = v
                    changed = True
                continue
            new_v, v_changed = _scrub_json_value(
                v, purge_ids, literals, key=k,
                protect_keys=protect_keys, config_mode=config_mode,
                scrub_keys=scrub_keys)
            if v_changed or new_key != k:
                if out_dict is None:
                    out_dict = dict(value)
                if new_key != k:
                    out_dict.pop(k, None)
                out_dict[new_key] = new_v
                changed = True
        return (out_dict if out_dict is not None else value), changed
    return value, False


_FREETEXT_KEYS = frozenset({
    "note", "decision_note", "rationale", "comment", "comments", "text",
    "quote", "search",
})


def _redact_json_keys(value: Any, keys: frozenset[str]
                      ) -> tuple[Any, bool]:
    """Replace free-text values under the given keys with [redacted]."""
    if isinstance(value, list):
        changed = False
        out_list = []
        for item in value:
            new_item, item_changed = _redact_json_keys(item, keys)
            out_list.append(new_item)
            changed = changed or item_changed
        return out_list, changed
    if isinstance(value, dict):
        changed = False
        out_dict: dict[str, Any] = {}
        for k, v in value.items():
            if k in keys and isinstance(v, str) and v != "[redacted]":
                out_dict[k] = "[redacted]"
                changed = True
            else:
                new_v, v_changed = _redact_json_keys(v, keys)
                out_dict[k] = new_v
                changed = changed or v_changed
        return out_dict, changed
    return value, False


def _scrub_journal_spec(text: Any, purge_ids: set[str],
                        literals: list[str]) -> tuple[str | None, bool]:
    raw = text or ""
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None, bool(_matches_literals(raw, literals)
                          or any(pid in raw for pid in purge_ids))
    new, changed = _scrub_json_value(
        parsed, purge_ids, literals, protect_keys=_JOURNAL_PROTECT_KEYS)
    if not changed:
        return raw, False
    return json.dumps(new, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")), True


def _matches_literals(text: Any, literals: list[str]) -> bool:
    if not literals:
        return False
    raw = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)
    parsed_values = None
    if raw.lstrip().startswith(("{", "[", '"')):
        parsed_values = _json_string_values(raw)
    # Valid JSON is matched only on decoded string values (never object keys,
    # so a source named "id" does not match every journal snapshot).  A plain
    # string that merely starts with "[" (e.g. "[Private] Jane Smith") is not
    # JSON and is matched as raw text.
    values = parsed_values if parsed_values is not None else [raw]
    for literal in literals:
        for value in values:
            if _literal_hit(value, literal):
                return True
    return False


def _qql_quoted_literal_match(expression: str,
                             literals: list[str]) -> bool:
    """Only quoted code names are free text in a QQL expression."""
    import html as _html
    for match in re.finditer(r'"((?:\\.|[^"\\])*)"|\'((?:\\.|[^\'\\])*)\'',
                             expression):
        raw = match.group(1) if match.group(1) is not None else match.group(2)
        raw = raw.replace('\\"', '"').replace("\\'", "'").replace(
            "\\\\", "\\")
        if _raw_literal_match(_html.unescape(raw), literals):
            return True
    return False


def _scrub_saved_queries(project: Project, literals: list[str],
                         removed_ids: set[str], counts: dict[str, Any]) -> None:
    """Scrub saved-query names/descriptions/free-text criteria and dead scopes.

    Structural fields (mode, booleans, ids, operators) are never treated as
    free text, so withdrawing a source named "All" or "Case notes" cannot break
    unrelated query definitions.
    """
    rows = [dict(r) for r in project.query(
        "SELECT i.id, i.name, i.description, q.criteria, q.query_type "
        "FROM items i JOIN queries q ON q.item_id = i.id "
        "WHERE i.type = 'query'")]
    scrubbed = 0
    for row in rows:
        changed = False
        name = row.get("name") or ""
        description = row.get("description") or ""
        new_name = "Redacted query" if (
            literals and name and _raw_literal_match(name, literals)) else name
        new_desc = "[redacted]" if (
            literals and description
            and _raw_literal_match(description, literals)) else description
        if new_name != name or new_desc != description:
            changed = True
        try:
            criteria = json.loads(row.get("criteria") or "{}")
        except (TypeError, ValueError):
            criteria = None
        new_criteria = copy.deepcopy(criteria) if isinstance(criteria, dict) else criteria
        if isinstance(new_criteria, dict):
            scopes = new_criteria.get("scope_ids")
            if isinstance(scopes, list):
                kept = [sid for sid in scopes
                        if not (isinstance(sid, str) and sid in removed_ids)]
                if kept != scopes:
                    new_criteria["scope_ids"] = kept
                    changed = True
            qtype = row.get("query_type")
            if qtype == "text_search":
                value = new_criteria.get("query")
                if (literals and isinstance(value, str)
                        and _raw_literal_match(value, literals)):
                    new_criteria["query"] = "[redacted]"
                    changed = True
            elif qtype == "qql":
                value = new_criteria.get("expression")
                if (literals and isinstance(value, str)
                        and _qql_quoted_literal_match(value, literals)):
                    new_criteria["expression"] = "[redacted]"
                    changed = True
            # Legacy imported query options XML is free text regardless of the
            # advertised query type; scrub it whenever a literal appears.
            legacy = new_criteria.get("legacy_options_xml")
            if (literals and isinstance(legacy, str)
                    and _raw_literal_match(legacy, literals)):
                new_criteria["legacy_options_xml"] = "[redacted]"
                changed = True
        if not changed:
            continue
        if new_name != name:
            project.execute("UPDATE items SET name = ?, modified_at = ? WHERE id = ?",
                            (new_name, utcnow(), row["id"]))
            try:
                items_svc._refresh_descendant_paths(project, row["id"])
            except KeyError:
                pass
        if new_desc != description:
            project.execute("UPDATE items SET description = ?, modified_at = ? WHERE id = ?",
                            (new_desc, utcnow(), row["id"]))
        if new_criteria != criteria:
            project.execute(
                "UPDATE queries SET criteria = ?, modified_at = ? WHERE item_id = ?",
                (json.dumps(new_criteria, ensure_ascii=False, sort_keys=True),
                 utcnow(), row["id"]))
        scrubbed += 1
    if scrubbed:
        counts["saved_queries_scrubbed"] = counts.get(
            "saved_queries_scrubbed", 0) + scrubbed


def _scrub_ai_settings(project: Project, closure: set[str],
                       sensitive_literals: list[str],
                       counts: dict[str, Any], *,
                       removed_link_ids: set[str] | None = None,
                       chat_literals: list[str] | None = None) -> None:
    """Revoke outstanding AI state and scrub participant data from settings."""
    link_removed = closure if removed_link_ids is None else removed_link_ids
    settings = project.settings()
    builtin_keys = {"general", "text", "code", "code_critic", "topic", "agent"}
    ai_cfg = settings.get("ai")
    revoked = 0
    changed = False
    if isinstance(ai_cfg, dict):
        for key in ("consents", "idempotency"):
            if ai_cfg.get(key):
                ai_cfg[key] = {}
                revoked += 1
                changed = True
        auto_cfg = ai_cfg.get("autonomy")
        if isinstance(auto_cfg, dict):
            changed_auto = False
            auto_copy = dict(auto_cfg)
            for list_key in ("exceptions", "decisions"):
                entries = auto_copy.get(list_key)
                if isinstance(entries, list):
                    # Entries from surviving sources survive even when their
                    # code parent was withdrawn: removing them would reset
                    # cumulative caps for still-live suggestions/runs.
                    kept = [
                        entry for entry in entries
                        if isinstance(entry, dict)
                        and entry.get("source_id") not in closure]
                    if len(kept) != len(entries):
                        auto_copy[list_key] = kept
                        changed_auto = True
            policy = auto_copy.get("policy")
            if isinstance(policy, dict):
                new_policy = dict(policy)
                # Removing allowed ids would broaden an allowlist to
                # "unrestricted"; keep them (dead ids are harmless). Removing
                # denied ids is safe because the code no longer exists.
                denied = new_policy.get("denied_code_ids")
                if isinstance(denied, list):
                    kept_denied = [item for item in denied
                                   if item not in closure]
                    if kept_denied != denied:
                        new_policy["denied_code_ids"] = kept_denied
                        changed_auto = True
                # Policy ids must be UUID code ids, but legacy/synthetic
                # settings may hold arbitrary strings that match a withdrawn
                # participant literal. Scrub those values in place: replacing
                # with a dead id cannot broaden an allowlist or weaken a deny.
                for key in ("allowed_code_ids", "denied_code_ids"):
                    values = new_policy.get(key)
                    if not isinstance(values, list):
                        continue
                    cleaned: list[str] = []
                    list_changed = False
                    for item in values:
                        if (isinstance(item, str)
                                and _matches_literals(
                                    item, sensitive_literals)):
                            cleaned.append("[redacted]")
                            list_changed = True
                        else:
                            cleaned.append(item)
                    if list_changed:
                        new_policy[key] = cleaned
                        changed_auto = True
                if changed_auto:
                    auto_copy["policy"] = new_policy
            for field in ("locked_reason", "locked_by",
                          "full_auto_authorized_by"):
                value = auto_copy.get(field)
                if (isinstance(value, str) and value
                        and _matches_literals(value, sensitive_literals)):
                    auto_copy[field] = "[redacted]"
                    changed_auto = True
            if changed_auto:
                ai_cfg["autonomy"] = auto_copy
                revoked += 1
                changed = True
        if changed:
            settings["ai"] = ai_cfg
    if settings.get("ai_chat_provider_consents"):
        settings["ai_chat_provider_consents"] = {}
        revoked += 1
        changed = True
    decision_log = settings.get("ai_decisions")
    if isinstance(decision_log, list):
        kept_log = [
            entry for entry in decision_log
            if isinstance(entry, dict)
            and entry.get("source_id") not in closure]
        if len(kept_log) != len(decision_log):
            settings["ai_decisions"] = kept_log
            changed = True
            revoked += 1
    logbook = settings.get("logbook")
    if isinstance(logbook, list):
        new_logbook: list[Any] = []
        log_changed = False
        entries_redacted = 0
        for entry in logbook:
            if not isinstance(entry, dict):
                new_logbook.append(entry)
                continue
            updated = dict(entry)
            entry_changed = False
            links = updated.get("links")
            if isinstance(links, list):
                kept_links = [x for x in links
                              if not (isinstance(x, str)
                                      and x in link_removed)]
                if kept_links != links:
                    updated["links"] = kept_links
                    entry_changed = True
            if sensitive_literals:
                if _raw_literal_match(updated.get("title"),
                                      sensitive_literals):
                    updated["title"] = "[redacted]"
                    entry_changed = True
                if _raw_literal_match(updated.get("body"),
                                      sensitive_literals):
                    updated["body"] = "[redacted]"
                    entry_changed = True
                tags = updated.get("tags")
                if isinstance(tags, list):
                    kept_tags = [x for x in tags
                                 if not (isinstance(x, str)
                                         and _raw_literal_match(
                                             x, sensitive_literals))]
                    if kept_tags != tags:
                        updated["tags"] = kept_tags
                        entry_changed = True
            if entry_changed:
                prev_rev = updated.get("revision")
                updated["revision"] = prev_rev + 1 if isinstance(
                    prev_rev, int) and not isinstance(prev_rev, bool) else 1
                updated["redacted"] = True
                entries_redacted += 1
                log_changed = True
            new_logbook.append(updated)
        if log_changed:
            settings["logbook"] = new_logbook
            counts["logbook_entries_redacted"] = counts.get(
                "logbook_entries_redacted", 0) + entries_redacted
            changed = True
    # Editable prompt library and chat transcripts (settings-stored).
    prompt_lib = settings.get("ai_prompts")
    prompts_redacted = 0
    if isinstance(prompt_lib, dict):
        all_lists: list[Any] = []
        for scope in ("global", "project"):
            items = prompt_lib.get(scope)
            if isinstance(items, list):
                all_lists.append(items)
        users = prompt_lib.get("users")
        if isinstance(users, dict):
            for items in users.values():
                if isinstance(items, list):
                    all_lists.append(items)
        for records in all_lists:
            for rec in records:
                if not isinstance(rec, dict):
                    continue
                rec_changed = False
                for field in ("name", "body"):
                    value = rec.get(field)
                    if (sensitive_literals and isinstance(value, str)
                            and _raw_literal_match(value, sensitive_literals)):
                        rec[field] = "[redacted]"
                        rec_changed = True
                key_value = rec.get("key")
                if (sensitive_literals and isinstance(key_value, str)
                        and key_value not in builtin_keys
                        and (_raw_literal_match(key_value, sensitive_literals)
                             or _normalized_key_match(
                                 key_value, sensitive_literals))):
                    rid = rec.get("id")
                    suffix = re.sub(
                        r"[^a-z0-9]", "",
                        str(rid or "").lower())[-8:] or "x"
                    rec["key"] = f"redacted_prompt_{suffix}"[:64]
                    rec_changed = True
                versions = rec.get("versions")
                if isinstance(versions, list):
                    for ver in versions:
                        if not isinstance(ver, dict):
                            continue
                        for field in ("body", "note"):
                            value = ver.get(field)
                            if (sensitive_literals and isinstance(value, str)
                                    and _raw_literal_match(
                                        value, sensitive_literals)):
                                ver[field] = "[redacted]"
                                rec_changed = True
                if rec_changed:
                    prompts_redacted += 1
                    # Advance the prompt revision so a stale editor holding
                    # the pre-withdrawal expected_version cannot write the
                    # old body back over the redacted version.
                    old_ver = rec.get("version")
                    new_ver = (old_ver + 1 if isinstance(old_ver, int)
                               and not isinstance(old_ver, bool) else 2)
                    rec["version"] = new_ver
                    rid_value = rec.get("id")
                    if (isinstance(rid_value, str)
                            and rid_value.startswith("builtin:")):
                        meta = prompt_lib.get("meta")
                        if not isinstance(meta, dict):
                            meta = {}
                            prompt_lib["meta"] = meta
                        counters = meta.get("builtin_versions")
                        if not isinstance(counters, dict):
                            counters = {}
                            meta["builtin_versions"] = counters
                        prev_last = counters.get(rid_value)
                        if (isinstance(prev_last, bool)
                                or not isinstance(prev_last, int)
                                or prev_last < new_ver):
                            counters[rid_value] = new_ver
                    if isinstance(versions, list):
                        versions.append({
                            "version": new_ver,
                            "body": rec.get("body") if isinstance(
                                rec.get("body"), str) else "[redacted]",
                            "note": "Privacy redaction",
                            "created_at": datetime.now(timezone.utc).strftime(
                                "%Y-%m-%dT%H:%M:%S.%fZ"),
                            "created_by": "system",
                        })
                        rec["versions"] = versions[-50:]
        if prompts_redacted:
            counts["prompts_redacted"] = counts.get(
                "prompts_redacted", 0) + prompts_redacted
            changed = True
    chat_sessions = settings.get("ai_chat_sessions")
    if isinstance(chat_sessions, list):
        chat_lits = chat_literals if chat_literals is not None else sensitive_literals
        sessions_redacted = 0
        messages_redacted = 0
        for sess in chat_sessions:
            if not isinstance(sess, dict):
                continue
            sess_changed = False
            attached_removed = False
            title = sess.get("title")
            if (chat_lits and isinstance(title, str)
                    and (_raw_literal_match(title, chat_lits)
                         or _normalized_key_match(title, chat_lits))):
                sess["title"] = "[redacted]"
                sess_changed = True
            messages = sess.get("messages")
            if isinstance(messages, list):
                user_matched = False
                for msg in messages:
                    if not isinstance(msg, dict):
                        continue
                    msg_changed = False
                    content_redacted = False
                    kept_source_ids: list[Any] = []
                    source_ids = msg.get("source_ids")
                    if isinstance(source_ids, list):
                        kept_source_ids = [
                            sid for sid in source_ids
                            if not (isinstance(sid, str) and sid in closure)]
                        if len(kept_source_ids) != len(source_ids):
                            msg["source_ids"] = kept_source_ids
                            # Preserve the fact that this turn originally had
                            # other attached sources so consent-scoped AI-use
                            # disclosures cannot include it after withdrawal.
                            msg["source_ids_redacted"] = True
                            msg_changed = True
                            attached_removed = True
                            if msg.get("role") == "assistant":
                                msg["content"] = "[redacted]"
                                content_redacted = True
                    kept_ids_set = {
                        sid for sid in kept_source_ids if isinstance(sid, str)}
                    hashes = msg.get("source_hashes")
                    if isinstance(hashes, dict):
                        kept_hashes = {
                            k: v for k, v in hashes.items()
                            if isinstance(k, str) and k in kept_ids_set
                            and k not in closure}
                        if len(kept_hashes) != len(hashes):
                            msg["source_hashes"] = kept_hashes
                            msg_changed = True
                    source_names = msg.get("source_names")
                    if isinstance(source_names, dict):
                        kept_names: dict[str, Any] = {}
                        names_changed = False
                        for k, v in source_names.items():
                            if not isinstance(k, str) or k not in kept_ids_set \
                                    or k in closure:
                                names_changed = True
                                continue
                            if isinstance(v, str) and chat_lits and (
                                    _raw_literal_match(v, chat_lits)
                                    or _normalized_key_match(v, chat_lits)):
                                kept_names[k] = "[redacted]"
                                names_changed = True
                            else:
                                kept_names[k] = v
                        if names_changed:
                            msg["source_names"] = kept_names
                            msg_changed = True
                    pkey = msg.get("prompt_key")
                    prompt_id = msg.get("prompt_id")
                    builtin_prompt = (
                        isinstance(prompt_id, str)
                        and prompt_id.startswith("builtin:")
                        and msg.get("prompt_version") in (1, None))
                    content_value = msg.get("content")
                    content_literal = bool(
                        chat_lits and isinstance(content_value, str)
                        and (_raw_literal_match(content_value, chat_lits)
                             or _normalized_key_match(
                                 content_value, chat_lits)))
                    if msg.get("role") == "user" and content_literal:
                        user_matched = True
                    # Built-in v1 prompt boilerplate can contain generic words
                    # (e.g. a source named "General" vs "General assistant").
                    # For assistant turns only match content when the prompt is
                    # custom, a source was withdrawn, or the user turn matched.
                    if (content_literal and isinstance(content_value, str)
                            and (msg.get("role") != "assistant"
                                 or not builtin_prompt or user_matched
                                 or bool(kept_source_ids))):
                        msg["content"] = "[redacted]"
                        msg_changed = True
                        content_redacted = True
                    if (chat_lits and isinstance(pkey, str)
                            and pkey not in builtin_keys
                            and (_raw_literal_match(pkey, chat_lits)
                                 or _normalized_key_match(pkey, chat_lits))):
                        msg["prompt_key"] = "[redacted]"
                        msg_changed = True
                    citations = msg.get("citations")
                    if isinstance(citations, list):
                        kept = []
                        citations_removed = False
                        for c in citations:
                            if not isinstance(c, dict):
                                citations_removed = True
                                continue
                            if (c.get("source_id") in closure
                                    or c.get("source_id") not in kept_ids_set):
                                citations_removed = True
                                continue
                            if sensitive_literals and (
                                    _raw_literal_match(
                                        c.get("text"), sensitive_literals)
                                    or _raw_literal_match(
                                        c.get("source_name"), sensitive_literals)):
                                citations_removed = True
                                continue
                            kept.append(c)
                        if len(kept) != len(citations):
                            msg["citations"] = kept
                            msg_changed = True
                        if citations_removed:
                            if not content_redacted:
                                msg["content"] = "[redacted]"
                            msg_changed = True
                    if msg_changed:
                        messages_redacted += 1
                        sess_changed = True
            if attached_removed and isinstance(title, str) and (
                    _raw_literal_match(title, sensitive_literals)
                    or _normalized_key_match(title, sensitive_literals)):
                sess["title"] = "[redacted]"
                sess_changed = True
            if sess_changed:
                sessions_redacted += 1
        if sessions_redacted:
            counts["chat_sessions_redacted"] = counts.get(
                "chat_sessions_redacted", 0) + sessions_redacted
            counts["chat_messages_redacted"] = counts.get(
                "chat_messages_redacted", 0) + messages_redacted
            changed = True
    draft = settings.get("ai_use_statement")
    if isinstance(draft, dict) and sensitive_literals:
        draft_copy = dict(draft)
        draft_changed = False
        text_value = draft_copy.get("text")
        if isinstance(text_value, str) and sensitive_literals:
            # Redact only the sentences mentioning the withdrawn literal;
            # blanking the whole methodological narrative made the statement
            # unusable after one participant withdrew.  The helper matches
            # whitespace-flexibly across line breaks and checks variants.
            scrubbed = _redact_statement_sentences(
                text_value, sensitive_literals)
            if scrubbed != text_value:
                draft_copy["text"] = scrubbed
                draft_changed = True
                counts["statement_narrative_redacted"] = counts.get(
                    "statement_narrative_redacted", 0) + 1
        if draft_changed:
            settings["ai_use_statement"] = draft_copy
            changed = True
            revoked += 1
    # Bump a monotonic privacy generation on every withdrawal so optimistic
    # statement-draft revisions change even when the draft was not modified.
    prev_gen = settings.get("privacy_revision")
    gen = prev_gen + 1 if isinstance(prev_gen, int) and not isinstance(
        prev_gen, bool) else 1
    settings["privacy_revision"] = gen
    settings["privacy_changed_at"] = datetime.now(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ")
    # Mark the cutoff as not-yet-final; the post-commit callback finalizes it
    # (or a racing writer finalizes it before validation).  Any pending draft
    # older than the finalized cutoff is rejected.
    settings["privacy_cutoff_pending"] = True
    changed = True
    if changed:
        project.execute(
            "UPDATE project SET settings = ?", (json.dumps(settings),))
    counts["ai_token_stores_revoked"] = revoked


def _scrub_option_event_detail(
        detail: Any, purge_ids: set[str], literals: list[str],
        protected_pairs: set[tuple[str, str]] | None = None
) -> tuple[Any, bool]:
    """Exact-label scrub for option audit events/snapshots.

    Option labels are categorical values; substring replacement would corrupt
    surviving labels ("North Sydney" when "North" is withdrawn). JSON-shaped
    labels must also be compared as plain strings, not parsed as JSON. Labels
    still backing a surviving option value for that same attribute are kept.
    """
    literal_keys = {unicodedata.normalize("NFC", str(lit)).casefold()
                    for lit in literals if lit}
    protected = protected_pairs or set()

    def scrub_label_list(labels: list[Any],
                         aid: str | None = None) -> tuple[list[Any], bool]:
        out: list[Any] = []
        changed = False
        for item in labels:
            if isinstance(item, str):
                key = unicodedata.normalize("NFC", item).casefold()
                if key in literal_keys and (
                        aid is None or (aid, key) not in protected):
                    out.append("[redacted]")
                    changed = True
                    continue
            out.append(item)
        return out, changed

    def walk(node: Any, key: str | None = None) -> tuple[Any, bool]:
        if isinstance(node, list):
            changed = False
            out = []
            for item in node:
                new_item, ch = walk(item, key)
                out.append(new_item)
                changed = changed or ch
            return out, changed
        if isinstance(node, dict):
            changed = False
            out: dict[str, Any] = {}
            aid = str(node.get("attribute_id")) \
                if node.get("attribute_id") else None
            for k, v in node.items():
                if k in ("choices", "labels") and isinstance(v, list):
                    nv, ch = scrub_label_list(v, aid)
                    out[k] = nv
                    changed = changed or ch
                elif k == "option_provenance" and isinstance(v, dict):
                    prov: dict[str, Any] = {}
                    for paid, labels in v.items():
                        if isinstance(labels, list):
                            nv, ch = scrub_label_list(labels, str(paid))
                            prov[paid] = nv
                            changed = changed or ch
                        else:
                            nv, ch = walk(labels, str(paid))
                            prov[paid] = nv
                            changed = changed or ch
                    out[k] = prov
                else:
                    nv, ch = walk(v, k)
                    out[k] = nv
                    changed = changed or ch
            return out, changed
        if isinstance(node, str):
            return _scrub_json_value(node, purge_ids, literals, key=key)
        return node, False

    return walk(detail)


def _audit_value_token(value: Any) -> str | None:
    """Typed, typed-normalized token for withdrawn attribute-value events."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "b:1" if value else "b:0"
    if isinstance(value, (int, float)):
        try:
            num = float(value)
        except (TypeError, ValueError):
            return None
        if num.is_integer():
            return "n:" + str(int(num))
        return "n:" + repr(num)
    if isinstance(value, str):
        return "s:" + unicodedata.normalize("NFC", value).strip()
    return None


def _row_withdrawn_tokens(row: dict[str, Any],
                          boolean_attr: bool = False) -> set[str]:
    tokens: set[str] = set()
    if boolean_attr and row.get("value_bool") is not None:
        tokens.add("b:1" if int(row.get("value_bool") or 0) else "b:0")
    for key in ("value_text", "value_number", "value_bool", "value_date"):
        if key in row:
            if key == "value_bool" and boolean_attr:
                continue
            tok = _audit_value_token(row.get(key))
            if tok is not None:
                tokens.add(tok)
    return tokens


def _redact_audit_events(project: Project, purge_ids: set[str],
                         literals: list[str], *,
                         extra_item_ids: set[str] | None = None,
                         withdrawn_values: set[str] | None = None) -> tuple[int, bool]:
    rows = [dict(r) for r in project.query(
        "SELECT id, seq, occurred_at, user_id, event_type, item_id, detail, "
        "prev_hash, hash FROM event_log ORDER BY seq")]
    chain_ok = bool(audit_svc.verify_chain_rows(rows).get("ok"))
    # Autonomy telemetry events carry ids/enums only (no free text); a source
    # literally named "Cruise" must not scrub mode:"cruise" provenance from an
    # unrelated run. Lock events carry free-text reason/actor and stay
    # redactable.
    safe_autonomy_events = {
        "ai.autonomy.auto_confirmed", "ai.autonomy.auto_rejected",
        "ai.autonomy.exception_queued", "ai.autonomy.evaluated",
        "ai.autonomy.exception_resolved", "ai.autonomy.changed",
        "ai.autonomy.expired",
    }
    structured_events = safe_autonomy_events | {
        "ai.suggestion_confirmed", "ai.suggestion_rejected",
        "prompt.created", "prompt.updated", "prompt.deleted",
        "ai_chat.session_created", "ai_chat.session_deleted",
        "ai_chat.message_sent", "ai_chat.saved_memo",
        "attribute_options.created", "undo", "redo",
    }
    protected_option_pairs: set[tuple[str, str]] = set()
    try:
        for prow in project.query(
                "SELECT DISTINCT ao.attribute_id, ao.label FROM "
                "attribute_options ao JOIN attribute_values av "
                "ON av.option_id = ao.id"):
            if isinstance(prow[0], str) and isinstance(prow[1], str):
                protected_option_pairs.add(
                    (prow[0], unicodedata.normalize(
                        "NFC", prow[1]).casefold()))
    except Exception:
        protected_option_pairs = set()
    updates: dict[str, str] = {}
    redacted_count = 0
    for row in rows:
        detail = row["detail"]
        if detail == _REDACTED_DETAIL:
            continue
        protect_ids = purge_ids | (extra_item_ids or set())
        id_match = (row["item_id"] in protect_ids
                    or any(pid in (detail or "") for pid in protect_ids))
        literal_match = _matches_literals(detail, literals)
        if not literal_match and withdrawn_values \
                and row["event_type"] in ("attribute_value.set",
                                          "attribute_value.add"):
            try:
                parsed_value_event = json.loads(detail or "{}")
            except (TypeError, ValueError):
                parsed_value_event = None
            if isinstance(parsed_value_event, dict):
                raw_value = parsed_value_event.get("value")
                tok = _audit_value_token(raw_value)
                if tok is not None and tok in withdrawn_values:
                    literal_match = True
        if not literal_match and row["event_type"].startswith(
                ("prompt.", "ai_chat.")) and literals and detail:
            try:
                parsed_probe = json.loads(detail)
            except (TypeError, ValueError):
                parsed_probe = None
            if isinstance(parsed_probe, dict):
                for key_name in ("key", "prompt_key"):
                    if _normalized_key_match(
                            parsed_probe.get(key_name), literals):
                        literal_match = True
                        break
        if not (id_match or literal_match):
            continue
        if row["event_type"] in structured_events:
            # Structured autonomy/decision telemetry keeps its ids, outcome
            # and actor while free-text notes and policy strings are scrubbed
            # value-by-value. A whole-detail redaction would destroy run/cap
            # accounting and human-vs-autonomy attribution.
            try:
                parsed = json.loads(detail or "{}")
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, (dict, list)):
                if row["event_type"] in (
                        "attribute_options.created", "undo", "redo"):
                    scrubbed, changed = _scrub_option_event_detail(
                        parsed, purge_ids, literals, protected_option_pairs)
                else:
                    scrubbed, changed = _scrub_json_value(
                        parsed, purge_ids, literals)
                if id_match:
                    # Any event tied to removed ids must not retain free-text
                    # decision notes/rationales, even when the note itself
                    # does not repeat a participant name literal.
                    scrubbed, text_changed = _redact_json_keys(
                        scrubbed, _FREETEXT_KEYS)
                    changed = changed or text_changed
                if isinstance(scrubbed, dict) and literals and row[
                        "event_type"].startswith(("prompt.", "ai_chat.")):
                    for key_name in ("key", "prompt_key"):
                        if _normalized_key_match(
                                scrubbed.get(key_name), literals):
                            scrubbed[key_name] = "[redacted]"
                            changed = True
                if changed:
                    updates[row["id"]] = json.dumps(
                        scrubbed, ensure_ascii=False, sort_keys=True,
                        separators=(",", ":"))
                    redacted_count += 1
                continue
        updates[row["id"]] = _REDACTED_DETAIL
        redacted_count += 1
    if not updates:
        return 0, chain_ok
    project.execute("DROP TRIGGER IF EXISTS event_log_no_update")
    try:
        for eid, new_detail in updates.items():
            project.execute(
                "UPDATE event_log SET detail = ? WHERE id = ?",
                (new_detail, eid))
        if chain_ok:
            # Deterministically re-seal only a previously valid chain, keeping
            # each row's original detail value (including empty strings).
            prev = audit_svc.GENESIS_HASH
            for row in project.query(
                    "SELECT id, seq, occurred_at, user_id, event_type, item_id, detail "
                    "FROM event_log ORDER BY seq"):
                digest = audit_svc.chain_hash(
                    prev, row["seq"], row["occurred_at"], row["user_id"],
                    row["event_type"], row["item_id"], row["detail"])
                project.execute(
                    "UPDATE event_log SET prev_hash = ?, hash = ? WHERE id = ?",
                    (prev, digest, row["id"]))
                prev = digest
        # If the incoming chain was already broken, leave existing hashes
        # untouched so tamper evidence is never legitimised.
    finally:
        project.execute(_EVENT_TRIGGER_DDL)
    return redacted_count, chain_ok


def _secure_vacuum(project: Project, tombstone_ids: list[str]) -> None:
    """Checkpoint + VACUUM after commit; never claim vacuumed on failure."""
    ids = sorted(set(tombstone_ids))
    if not ids:
        return
    errors: list[str] = []
    checkpoint_ok = False
    try:
        previous_timeout = int(project.conn.execute(
            "PRAGMA busy_timeout").fetchone()[0])
    except Exception:
        previous_timeout = 30000
    try:
        project.conn.execute("PRAGMA busy_timeout = 150")
        for attempt in range(4):
            try:
                row = project.conn.execute(
                    "PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            except Exception as exc:
                errors.append(f"wal_checkpoint_error:{type(exc).__name__}")
                break
            if row is None or int(row[0]) == 0:
                checkpoint_ok = True
                break
            if attempt < 3:
                time.sleep(0.05)
        if not checkpoint_ok:
            errors.append("wal_checkpoint_busy")
        else:
            try:
                if project.conn.in_transaction:
                    project.conn.commit()
                project.conn.execute("VACUUM")
                row = project.conn.execute(
                    "PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                if row is not None and int(row[0]) != 0:
                    errors.append("post_vacuum_checkpoint_busy")
            except Exception as exc:
                errors.append(f"vacuum_failed:{type(exc).__name__}")
    finally:
        try:
            project.conn.execute(f"PRAGMA busy_timeout = {int(previous_timeout)}")
        except Exception:
            pass
    vacuumed = 1 if not errors else 0
    message = "; ".join(dict.fromkeys(errors))
    try:
        if project.conn.in_transaction:
            project.conn.commit()
        ph = _ph(ids)
        project.conn.execute(
            f"UPDATE consent_tombstones SET vacuumed = ?, maintenance_error = ? "
            f"WHERE id IN ({ph}) AND vacuumed = 0",
            (vacuumed, message, *ids))
        project.conn.commit()
    except Exception:
        try:
            project.conn.rollback()
        except Exception:
            pass


def complete_pending_vacuum(project: Project) -> dict[str, Any]:
    """Retry secure maintenance for tombstones whose VACUUM did not finish."""
    from .privacy import _tombstone_dict

    if project.readonly:
        raise PermissionError("project is opened read-only")
    rows = project.query(
        "SELECT id FROM consent_tombstones WHERE vacuumed = 0 "
        "ORDER BY purged_at, id")
    ids = [r["id"] for r in rows]
    if not ids:
        return {"pending": 0, "completed": 0, "tombstones": []}
    project.execute("PRAGMA secure_delete = ON")
    if project._tx_depth > 0 or project.conn.in_transaction:
        snapshot = list(ids)

        def _callback(p: Project) -> None:
            _secure_vacuum(p, snapshot)

        project.after_commit(_callback)
    else:
        _secure_vacuum(project, ids)
    ph = _ph(ids)
    after = [_tombstone_dict(r) for r in project.query(
        f"SELECT * FROM consent_tombstones WHERE id IN ({ph}) ORDER BY purged_at, id",
        ids)]
    return {
        "pending": sum(1 for t in after if not t["vacuumed"]),
        "completed": sum(1 for t in after if t["vacuumed"]),
        "tombstones": after,
    }


def _sanitize_report_config(raw: Any, *,
                            invalidated_ids: set[str] | None = None,
                            existing_ids: set[str] | None = None) -> dict[str, Any]:
    """Keep only structural/masking policy fields; drop all free-text values.

    If any saved scope/exclusion points at an invalidated or missing item, the
    report is pinned to a sentinel scope so re-export cannot silently broaden
    sharing to sources that were previously excluded through that item.
    """
    try:
        cfg = json.loads(raw) if isinstance(raw, str) and raw else {}
    except (TypeError, ValueError):
        return {}
    if not isinstance(cfg, dict):
        return {}
    out: dict[str, Any] = {}
    invalid = invalidated_ids or set()
    existing = existing_ids if existing_ids is not None else None
    unsafe = False
    for key in ("scope_ids", "excluded_source_ids"):
        value = cfg.get(key)
        if isinstance(value, list):
            cleaned = [v for v in value if isinstance(v, str)]
            if len(cleaned) != len(value):
                unsafe = True
            for ident in cleaned:
                if ident in invalid or (existing is not None and ident not in existing):
                    unsafe = True
            out[key] = cleaned
    if unsafe:
        out.pop("excluded_source_ids", None)
        out["scope_ids"] = ["__privacy_invalidated__"]
    for key in ("redaction", "dataset"):
        if isinstance(cfg.get(key), str):
            out[key] = cfg[key]
    if isinstance(cfg.get("include_project_level"), bool):
        out["include_project_level"] = cfg["include_project_level"]
    blocks = cfg.get("blocks")
    if isinstance(blocks, list):
        clean_blocks: list[Any] = []
        for spec in blocks:
            if isinstance(spec, str):
                clean_blocks.append(spec)
            elif isinstance(spec, dict) and isinstance(spec.get("type"), str):
                # Custom block titles are free text; keep only the block type.
                clean_blocks.append({"type": spec["type"]})
        if clean_blocks:
            out["blocks"] = clean_blocks
    return out


def _purge_locked(
    project: Project, requested_sources: list[str], *,
    reason: str,
    user_id: str | None,
    primary_consent: Any | None,
    historical_consent_id: str | None,
    include_historical: bool,
    purge_unlinked_memos: bool = False,
    redact_residual: bool = False,
    purge_consent_cases: bool = False,
) -> dict[str, Any]:
    """Run the full purge inside the caller's open transaction."""
    now = utcnow()
    requested = list(dict.fromkeys(requested_sources))
    for sid in requested:
        row = project.query_one("SELECT type FROM items WHERE id = ?", (sid,))
        if row is None or row["type"] != "source":
            raise ValueError(f"item is not a source: {sid}")

    base: set[str] = set()
    for sid in requested:
        base.update(items_svc.subtree_ids(project, sid))

    primary_history: set[str] = set()
    primary_live_links: set[str] = set()
    if historical_consent_id:
        primary_history = {r["source_id"] for r in project.query(
            "SELECT source_id FROM consent_source_history WHERE consent_id = ?",
            (historical_consent_id,))}
        primary_live_links = {r["source_id"] for r in project.query(
            "SELECT source_id FROM source_consents WHERE consent_id = ?",
            (historical_consent_id,))}
        # Explicit unlink removes consent_source_history, but link/unlink audit
        # events retain the source id so withdrawal can still purge deleted
        # source snapshots and survey mappings for that historical participant.
        for ev in project.query(
                "SELECT detail FROM event_log WHERE event_type IN "
                "('privacy.consent_sources_linked', "
                "'privacy.consent_source_unlinked')"):
            try:
                detail = json.loads(ev["detail"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(detail, dict) \
                    or detail.get("consent_id") != historical_consent_id:
                continue
            candidates: list[str] = []
            sid = detail.get("source_id")
            if isinstance(sid, str) and sid:
                candidates.append(sid)
            ids = detail.get("source_ids")
            if isinstance(ids, list):
                candidates.extend(x for x in ids
                                  if isinstance(x, str) and x)
            for sid in candidates:
                # Only deleted sources: an explicitly unlinked live source
                # keeps its existing "survives withdrawal" semantics.
                if project.scalar(
                        "SELECT 1 FROM items WHERE id = ?", (sid,)) is None:
                    primary_history.add(sid)
    builtin_keys = {"general", "text", "code", "code_critic", "topic", "agent"}
    raw_stop = project.settings().get("stop_words") or []
    stop_words = {w.strip().casefold() for w in raw_stop
                  if isinstance(w, str) and w.strip()}

    def _sensitive_len_ok(value: str) -> bool:
        return len(value) >= 2 or (
            len(value) == 1 and not value.isascii())

    def _collect_literals(raw_value: str, split_tokens: bool,
                          apply_stopwords: bool, dest: list[str],
                          seen: set[str]) -> None:
        value = raw_value.strip()
        if _sensitive_len_ok(value):
            key = value.casefold()
            if key not in seen:
                seen.add(key)
                dest.append(value)
            if split_tokens:
                parts = re.split(r"[\s\-]+", value)
                if len(parts) > 1:
                    for token in parts:
                        token = token.strip()
                        if not _sensitive_len_ok(token):
                            continue
                        if apply_stopwords and token.casefold() in stop_words:
                            continue
                        if token.casefold() not in seen:
                            seen.add(token.casefold())
                            dest.append(token)

    def _compute_literals(cl_list: list[str], cl_ph: str | None,
                          crows: dict[str, Any]
                          ) -> tuple[list[str], list[str]]:
        raw_literals: list[tuple[str, bool, bool]] = []
        # Source/memo titles are not used as project-wide literals: titles
        # often contain common words that would collaterally redact unrelated
        # surviving items.  Participant identity literals from consent
        # metadata below cover the identifying part of withdrawn material.
        for c in crows.values():
            raw_literals.append((c["participant_name"] or "", True, False))
            raw_literals.append((c["contact"] or "", False, False))
            raw_literals.append((c["notes"] or "", False, False))
        sensitive: list[str] = []
        participant: list[str] = []
        seen_lit: set[str] = set()
        seen_person: set[str] = set()
        for raw_value, split_tokens, apply_stopwords in raw_literals:
            _collect_literals(raw_value, split_tokens, apply_stopwords,
                              sensitive, seen_lit)
        for c in crows.values():
            for raw_value, split_tokens, apply_stopwords in (
                    (c["participant_name"] or "", True, False),
                    (c["contact"] or "", False, False),
                    (c["notes"] or "", False, False)):
                _collect_literals(raw_value, split_tokens, apply_stopwords,
                                  participant, seen_person)
        return sensitive, participant

    def _memo_visible_text(plain: str, row_name: str,
                           meta: dict[str, Any]) -> str:
        """Text in a chat memo that is not built-in prompt boilerplate."""
        prompt_id = meta.get("prompt_id")
        pkey = meta.get("prompt_key")
        pver = meta.get("prompt_version")
        if not isinstance(pver, int) or isinstance(pver, bool):
            m = re.search(r"^- Prompt: .* v(\d+)\s*$", plain, re.MULTILINE)
            pver = int(m.group(1)) if m else None
        if isinstance(prompt_id, str):
            builtin_prompt = (prompt_id.startswith("builtin:")
                              and pver in (1, None))
        else:
            builtin_prompt = (isinstance(pkey, str) and pkey in builtin_keys
                              and pver in (1, None))
        plain = plain.replace(
            "\n\n(No source citations were attached to this turn.)", "")
        plain = plain.replace(
            "\n\n(_Stale citations omitted; re-run chat for fresh evidence._)",
            "")
        lines = plain.splitlines()
        heading = lines[0][2:] if lines and lines[0].startswith("# ") else ""
        stripped_name = re.sub(r"^Chat:\s*", "", row_name or "", count=1)
        is_user_role = bool(re.search(r"^- Role: user\s*$", plain,
                                      re.MULTILINE))
        message_part = ""
        for idx, line in enumerate(lines):
            if line.startswith("- Role:"):
                j = idx + 1
                while j < len(lines) and lines[j].startswith("- "):
                    j += 1
                while j < len(lines) and not lines[j].strip():
                    j += 1
                message_part = "\n".join(lines[j:])
                break
        pieces = [heading, stripped_name]
        attached_in_meta = meta.get("source_ids")
        has_attached_meta = isinstance(attached_in_meta, list) and any(
            isinstance(sid, str) and sid for sid in attached_in_meta)
        if builtin_prompt:
            if has_attached_meta:
                # Rendered source_text snapshots are user data; scan the
                # whole memo rather than only the user-input tail.
                pieces.append(plain)
            elif not is_user_role and "\n---\n" in plain:
                user_part = plain.rsplit("\n---\n", 1)[1]
                pieces.append(user_part)
            elif message_part:
                pieces.append(message_part)
        else:
            pieces.append(plain)
        return "\n".join(piece for piece in pieces if piece)

    def _detect_chat_memos(closure_set: set[str], all_ids: set[str],
                           chat_lits: list[str]) -> set[str]:
        found: set[str] = set()
        if not chat_lits:
            return found
        for row in project.query(
                """SELECT s.item_id, s.plain_text, s.metadata, i.name
                   FROM sources s JOIN items i ON i.id = s.item_id
                   WHERE i.type = 'memo'"""):
            try:
                meta = json.loads(row["metadata"] or "{}")
            except (TypeError, ValueError):
                meta = None
            if not (isinstance(meta, dict)
                    and meta.get("origin") == "ai_chat"):
                continue
            prov_sources = meta.get("source_ids")
            if isinstance(prov_sources, list) and any(
                    isinstance(sid, str)
                    and (sid in closure_set or sid in all_ids)
                    for sid in prov_sources):
                found.add(row["item_id"])
                continue
            prov_key = meta.get("prompt_key")
            if (isinstance(prov_key, str) and prov_key not in builtin_keys
                    and (_raw_literal_match(prov_key, chat_lits)
                         or _normalized_key_match(prov_key, chat_lits))):
                found.add(row["item_id"])
                continue
            plain = row["plain_text"] or ""
            visible = _memo_visible_text(plain, row["name"], meta)
            if (_raw_literal_match(visible, chat_lits)
                    or _normalized_key_match(visible, chat_lits)):
                found.add(row["item_id"])
        return found

    closure = _memo_closure(project, base)
    consent_rows: dict[str, Any] = {}
    sensitive_literals: list[str] = []
    participant_literals: list[str] = []
    chat_memo_ids: set[str] = set()
    closure_list: list[str] = []
    ph: str | None = None
    purged_source_ids: list[str] = []
    purged_set: set[str] = set()
    historical_sources: set[str] = set()
    all_purged_ids: set[str] = set()
    chat_literals: list[str] = []
    for _round in range(10000):
        closure_list = sorted(closure)
        ph = _ph(closure_list) if closure_list else None
        purged_source_ids = sorted(r["id"] for r in project.query(
            f"SELECT id FROM items WHERE type = 'source' AND id IN ({ph})",
            closure_list)) if closure_list else []
        purged_set = set(purged_source_ids)
        if include_historical and historical_consent_id:
            historical_sources = primary_history - primary_live_links - purged_set
        else:
            historical_sources = set()
        new_closure = _memo_closure(
            project, base | historical_sources | closure)
        all_purged_ids = set(purged_source_ids) | historical_sources
        consent_rows = {}
        if purged_source_ids:
            phs = _ph(purged_source_ids)
            for row in project.query(
                    f"""SELECT DISTINCT c.* FROM consent_records c
                        JOIN source_consents sc ON sc.consent_id = c.id
                        WHERE sc.source_id IN ({phs})""", purged_source_ids):
                consent_rows[row["id"]] = row
        if all_purged_ids:
            pha = _ph(sorted(all_purged_ids))
            for row in project.query(
                    f"""SELECT DISTINCT c.* FROM consent_records c
                        JOIN consent_source_history h ON h.consent_id = c.id
                        WHERE h.source_id IN ({pha})""", sorted(all_purged_ids)):
                consent_rows.setdefault(row["id"], row)
        if primary_consent is not None:
            consent_rows.setdefault(primary_consent["id"], primary_consent)
        sensitive_literals, participant_literals = _compute_literals(
            closure_list, ph, consent_rows)
        chat_literals = sensitive_literals
        chat_memo_ids = _detect_chat_memos(
            new_closure, all_purged_ids, chat_literals or sensitive_literals)
        added = False
        for mid in chat_memo_ids:
            sub = set(items_svc.subtree_ids(project, mid))
            if not sub <= new_closure:
                new_closure.update(sub)
                added = True
        # Withdrawing a dataset anchor must also withdraw every generated
        # response/question source so respondent answers do not survive.
        if new_closure:
            ncl = sorted(new_closure)
            phn = _ph(ncl)
            ds_generated: set[str] = set()
            for tbl in ("dataset_rows", "dataset_columns",
                        "dataset_row_history", "dataset_column_history"):
                try:
                    for row in project.query(
                            f"SELECT source_id FROM {tbl} "
                            f"WHERE dataset_id IN ({phn}) "
                            f"AND source_id IS NOT NULL", ncl):
                        ds_generated.add(row["source_id"])
                except sqlite3.DatabaseError:
                    pass
            for hrow in _journal_dataset_rows(project):
                if hrow.get("dataset_id") in new_closure \
                        and hrow.get("source_id"):
                    ds_generated.add(str(hrow["source_id"]))
            # Live generated sources carry dataset_id in metadata; this
            # survives deleted anchors even without journal history.
            for srow in project.query(
                    "SELECT item_id, metadata FROM sources"):
                try:
                    smeta = json.loads(srow["metadata"] or "{}")
                except (TypeError, ValueError):
                    continue
                if isinstance(smeta, dict) and smeta.get("dataset_id") \
                        in new_closure:
                    ds_generated.add(srow["item_id"])
            for sid in ds_generated:
                if sid in new_closure:
                    continue
                sub = set(items_svc.subtree_ids(project, sid))
                if sub and not sub <= new_closure:
                    new_closure.update(sub)
                    added = True
        if new_closure == closure and not added:
            closure = new_closure
            break
        closure = new_closure
    closure_list = sorted(closure)
    ph = _ph(closure_list) if closure_list else None
    purged_source_ids = sorted(r["id"] for r in project.query(
        f"SELECT id FROM items WHERE type = 'source' AND id IN ({ph})",
        closure_list)) if closure_list else []
    purged_set = set(purged_source_ids)
    if include_historical and historical_consent_id:
        historical_sources = primary_history - primary_live_links - purged_set
    else:
        historical_sources = set()
    all_purged_ids = set(purged_source_ids) | historical_sources
    has_material = bool(all_purged_ids) or bool(chat_memo_ids)
    # Recompute final consent rows/literals/chat memo ids against final closure.
    consent_rows = {}
    if purged_source_ids:
        phs = _ph(purged_source_ids)
        for row in project.query(
                f"""SELECT DISTINCT c.* FROM consent_records c
                    JOIN source_consents sc ON sc.consent_id = c.id
                    WHERE sc.source_id IN ({phs})""", purged_source_ids):
            consent_rows[row["id"]] = row
    if all_purged_ids:
        pha = _ph(sorted(all_purged_ids))
        for row in project.query(
                f"""SELECT DISTINCT c.* FROM consent_records c
                    JOIN consent_source_history h ON h.consent_id = c.id
                    WHERE h.source_id IN ({pha})""", sorted(all_purged_ids)):
            consent_rows.setdefault(row["id"], row)
    if primary_consent is not None:
        consent_rows.setdefault(primary_consent["id"], primary_consent)
    sensitive_literals, participant_literals = _compute_literals(
        closure_list, ph, consent_rows)
    chat_literals = sensitive_literals
    chat_memo_ids = _detect_chat_memos(
        closure, all_purged_ids, chat_literals or sensitive_literals)
    unlinked_purged_memo_ids: list[str] = []
    if purge_unlinked_memos:
        from . import privacy as _privacy_for_purge
        pattern_literals = bool(sensitive_literals)
        for row in project.query(
                "SELECT s.item_id, s.plain_text, i.name FROM sources s "
                "JOIN items i ON i.id = s.item_id WHERE i.type = 'memo' "
                "ORDER BY i.id"):
            mid = row["item_id"]
            if mid in closure:
                continue
            linked_kept = project.query_one(
                "SELECT 1 FROM links WHERE kind = 'memo_link' "
                "AND ((from_item_id = ? AND to_item_id NOT IN ({ph})) "
                "OR (to_item_id = ? AND from_item_id NOT IN ({ph})))".format(
                    ph=ph or "NULL"),
                [mid, *closure_list, mid, *closure_list]) if closure_list else \
                project.query_one(
                    "SELECT 1 FROM links WHERE kind = 'memo_link' "
                    "AND (from_item_id = ? OR to_item_id = ?)", (mid, mid))
            if linked_kept is not None:
                continue
            text = row["plain_text"] or ""
            name = row["name"] or ""
            matched = False
            if pattern_literals and (
                    _raw_literal_match(text, sensitive_literals)
                    or _matches_literals(text, sensitive_literals)):
                matched = True
            if not matched and _privacy_for_purge._scan_text(text, []):
                matched = True
            if not matched:
                continue
            sub = set(items_svc.subtree_ids(project, mid))
            if sub <= closure:
                continue
            closure.update(sub)
            unlinked_purged_memo_ids.append(mid)
        if unlinked_purged_memo_ids:
            closure_list = sorted(closure)
            ph = _ph(closure_list) if closure_list else None
            has_material = True

    # -- case binding closure (GAP-CASE-05) --------------------------------
    from . import cases as cases_for_purge
    purged_binding_set = set(closure_list) | set(all_purged_ids)
    consent_case_ids: set[str] = set()
    if purge_consent_cases and primary_consent is not None:
        consent_case_ids = {r["case_id"] for r in project.query(
            """SELECT cc.case_id FROM consent_cases cc
               JOIN items i ON i.id = cc.case_id
               WHERE cc.consent_id = ? AND i.type = 'case'""",
            (primary_consent["id"],))}
    explicit_by_case: dict[str, set[str]] = {}
    for row in project.query(
            """SELECT l.case_id, l.source_id FROM case_source_links l
               JOIN items i ON i.id = l.case_id AND i.type = 'case'
               ORDER BY l.case_id"""):
        explicit_by_case.setdefault(row["case_id"], set()).add(row["source_id"])
    # Imported case-target coding references are first-class attachments for
    # sharing/export; they ADD evidence but must not suppress legacy bindings.
    case_ref_by_case: dict[str, set[str]] = {}
    try:
        for row in project.query(
                """SELECT DISTINCT r.code_id AS case_id, r.source_id
                   FROM coding_references r
                   JOIN items c ON c.id = r.code_id AND c.type = 'case'
                   JOIN items s ON s.id = r.source_id
                   ORDER BY r.code_id, r.source_id"""):
            case_ref_by_case.setdefault(row["case_id"], set()).add(
                row["source_id"])
    except sqlite3.DatabaseError:
        pass
    # Split records privacy-only source associations on both copies so a
    # detached copy (or origin whose link moved) still follows withdrawal.
    marker_by_case: dict[str, set[str]] = {}
    for row in project.query(
            "SELECT id, props FROM items WHERE type = 'case' "
            "AND props IS NOT NULL AND props LIKE '%privacy_source_ids%'"):
        try:
            props_obj = json.loads(row["props"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(props_obj, dict):
            continue
        for sid in props_obj.get("privacy_source_ids") or []:
            if isinstance(sid, str) and sid:
                marker_by_case.setdefault(row["id"], set()).add(sid)
    # Survey rows map a case to its generated response source even without an
    # explicit case_source_link; include that source when deciding whether a
    # case is fully bound or still has retained survey evidence.
    dataset_ref_by_case: dict[str, set[str]] = {}
    try:
        for row in project.query(
                """SELECT DISTINCT case_id, source_id FROM dataset_rows
                   WHERE case_id IS NOT NULL AND source_id IS NOT NULL
                   UNION SELECT DISTINCT case_id, source_id
                   FROM dataset_row_history
                   WHERE case_id IS NOT NULL AND source_id IS NOT NULL"""):
            dataset_ref_by_case.setdefault(row["case_id"], set()).add(
                row["source_id"])
    except sqlite3.DatabaseError:
        pass
    all_bound_ids: set[str] = set()
    cases_to_scrub: set[str] = set()
    candidate_cases = (set(explicit_by_case) | set(case_ref_by_case)
                       | set(marker_by_case) | set(dataset_ref_by_case))
    related_cases: set[str] = set()
    if purged_binding_set:
        _anc, related_cases = _ancestors_and_related_cases(
            project, sorted(purged_binding_set))
        candidate_cases |= set(related_cases)
    for cid in sorted(candidate_cases):
        if cid in consent_case_ids:
            continue
        # Cases unrelated to the withdrawn closure cannot become all-bound or
        # need scrubbing; skip expensive legacy-attachment discovery for them.
        if cid not in related_cases:
            known = (explicit_by_case.get(cid, set())
                     | case_ref_by_case.get(cid, set())
                     | marker_by_case.get(cid, set())
                     | dataset_ref_by_case.get(cid, set()))
            if not (known & purged_binding_set):
                continue
        crow = project.query_one(
            "SELECT id, type FROM items WHERE id = ?", (cid,))
        if crow is None or crow["type"] != "case":
            continue
        linked = set(explicit_by_case.get(cid, set()))
        refs = set(case_ref_by_case.get(cid, set()))
        markers = set(marker_by_case.get(cid, set()))
        if linked:
            legacy_srcs: set[str] = set()
        else:
            try:
                legacy_srcs = {e["source_id"] for e in
                               cases_for_purge._legacy_attachments(project, cid)}
            except Exception:
                legacy_srcs = set()
        # Previously withdrawn marker ids are pruned after each withdrawal so
        # sequential withdrawals can finish purging a case.
        active_markers = markers - purged_binding_set
        # Survey response sources only PROTECT a case when they survive this
        # withdrawal; a withdrawn response source must not purge the case
        # itself (only its survey-derived attributes/rows are removed).
        survey_refs = (set(dataset_ref_by_case.get(cid, set()))
                       - purged_binding_set)
        bound = linked | refs | legacy_srcs | active_markers | survey_refs
        if not (bound & purged_binding_set) \
                and not (markers & purged_binding_set):
            continue
        if bound <= purged_binding_set:
            all_bound_ids.add(cid)
        else:
            cases_to_scrub.add(cid)

    def _case_bound_sources(cid: str) -> set[str]:
        out: set[str] = set()
        if cid in explicit_by_case:
            out |= set(explicit_by_case[cid])
        else:
            try:
                out |= {e["source_id"]
                        for e in cases_for_purge._legacy_attachments(project, cid)}
            except Exception:
                pass
        out |= set(case_ref_by_case.get(cid, set()))
        out |= (set(dataset_ref_by_case.get(cid, set()))
                - purged_binding_set)
        out |= (set(marker_by_case.get(cid, set())) - purged_binding_set)
        return out

    consent_links_by_case: dict[str, set[str]] = {}
    for row in project.query(
            "SELECT case_id, consent_id FROM consent_cases ORDER BY case_id"):
        consent_links_by_case.setdefault(row["case_id"], set()).add(
            row["consent_id"])
    withdrawn_consent_ids = (
        {primary_consent["id"]}
        if (primary_consent is not None and purge_consent_cases) else set())
    child_cases_moved = 0
    cases_to_purge: set[str] = set(consent_case_ids)
    if consent_case_ids or all_bound_ids:
        # Traverse the case hierarchy top-down.  A protected branch (a child
        # bound to surviving sources or linked to another consent) shields its
        # entire subtree, including cases that were independently seeded as
        # all-bound purge candidates.
        parent_and_type: dict[str, tuple[str | None, str]] = {}
        all_case_ids: set[str] = set()
        for row in project.query("SELECT id, parent_id, type FROM items"):
            parent_and_type[row["id"]] = (row["parent_id"], row["type"])
            if row["type"] == "case":
                all_case_ids.add(row["id"])

        def _nearest_case_parent(cid: str) -> str | None:
            seen: set[str] = {cid}
            parent = parent_and_type.get(cid, (None, ""))[0]
            while parent and parent not in seen:
                seen.add(parent)
                ptype = parent_and_type.get(parent, (None, ""))[1]
                if ptype == "case":
                    return parent
                parent = parent_and_type.get(parent, (None, ""))[0]
            return None

        children_by_case_parent: dict[str | None, list[str]] = {}
        for cid in all_case_ids:
            children_by_case_parent.setdefault(
                _nearest_case_parent(cid), []).append(cid)
        for kids in children_by_case_parent.values():
            kids.sort()
        roots = list(children_by_case_parent.get(None, []))
        stack: list[tuple[str, bool, bool]] = [
            (cid, False, False) for cid in reversed(roots)]
        while stack:
            cid, ancestor_purged, branch_protected = stack.pop()
            children = children_by_case_parent.get(cid, [])
            if branch_protected and cid not in consent_case_ids:
                for child in reversed(children):
                    stack.append((child, False, True))
                continue
            if cid in consent_case_ids:
                purged = True
            elif ancestor_purged:
                protected = bool(
                    _case_bound_sources(cid) - purged_binding_set)
                if not protected:
                    other_consents = (
                        consent_links_by_case.get(cid, set())
                        - withdrawn_consent_ids)
                    if other_consents:
                        protected = True
                if protected:
                    child_cases_moved += 1
                    for child in reversed(children):
                        stack.append((child, False, True))
                    continue
                purged = True
            else:
                purged = cid in all_bound_ids
            if purged:
                cases_to_purge.add(cid)
                for child in reversed(children):
                    stack.append((child, True, False))
            else:
                for child in reversed(children):
                    stack.append((child, False, branch_protected))
    cases_to_scrub -= cases_to_purge
    if cases_to_purge:
        seen_lit = {lit.casefold() for lit in sensitive_literals}
        phe_names = _ph(sorted(cases_to_purge))
        for row in project.query(
                f"SELECT name FROM items WHERE type = 'case' AND id IN ({phe_names})",
                sorted(cases_to_purge)):
            _collect_literals(row["name"] or "", True, True,
                              sensitive_literals, seen_lit)
        # A directly linked case can own generated per-response survey sources
        # even with no source_consents link.  Pull those response sources into
        # the purge closure so the answer text is deleted, not just its row map.
        try:
            extra_response_sources = {
                r["source_id"] for r in project.query(
                    f"SELECT source_id FROM dataset_rows WHERE case_id IN "
                    f"({phe_names}) AND source_id IS NOT NULL "
                    f"UNION SELECT source_id FROM dataset_row_history "
                    f"WHERE case_id IN ({phe_names}) "
                    f"AND source_id IS NOT NULL",
                    sorted(cases_to_purge) + sorted(cases_to_purge))}
        except sqlite3.DatabaseError:
            extra_response_sources = set()
        # Keep generated response sources that are still licensed by a
        # surviving consent (for example a partial withdrawal of another
        # source linked to the same consent).
        protected_extra: set[str] = set()
        for rsid in extra_response_sources:
            links = [dict(r) for r in project.query(
                "SELECT sc.consent_id FROM source_consents sc "
                "JOIN consent_records c ON c.id = sc.consent_id "
                "WHERE sc.source_id = ?", (rsid,))]
            for link in links:
                cid = link["consent_id"]
                if primary_consent is not None \
                        and cid == primary_consent["id"]:
                    survives = not include_historical
                else:
                    survives = True
                if survives:
                    protected_extra.add(rsid)
                    break
        extra_response_sources -= protected_extra
        extra_response_sources -= set(closure_list)
        if extra_response_sources:
            closure.update(extra_response_sources)
            closure_list = sorted(closure)
            ph = _ph(closure_list) if closure_list else None
            purged_source_ids = sorted(
                set(purged_source_ids) | extra_response_sources)
            purged_set |= extra_response_sources
            all_purged_ids = set(purged_source_ids) | set(historical_sources)
            purged_binding_set |= extra_response_sources
        # Memos linked directly to a purged case (not only to its sources)
        # must also join the purge closure.
        memo_expanded = _memo_closure(
            project, closure | set(cases_to_purge)) - set(cases_to_purge)
        if memo_expanded != closure:
            added = memo_expanded - closure
            closure = memo_expanded
            closure_list = sorted(closure)
            ph = _ph(closure_list) if closure_list else None
            added_sources: set[str] = set()
            for iid in added:
                irow = project.query_one(
                    "SELECT type FROM items WHERE id = ?", (iid,))
                if irow is not None and irow["type"] == "source":
                    added_sources.add(iid)
            if added_sources:
                purged_source_ids = sorted(
                    set(purged_source_ids) | added_sources)
                purged_set |= added_sources
                all_purged_ids = set(purged_source_ids) | set(historical_sources)
                purged_binding_set |= added_sources
    has_material = bool(has_material or cases_to_purge or consent_case_ids
                        or purged_source_ids)
    case_stats = {
        "cases": 0, "case_source_links": 0,
        "classification_memberships": 0, "case_attribute_values": 0,
        "case_target_references": 0, "child_cases_moved": child_cases_moved,
    }
    if purged_binding_set:
        php = _ph(sorted(purged_binding_set))
        # Every link from a surviving case (mixed, protected or otherwise) to
        # a withdrawn binding disappears; count all of them once.
        surviving_links = int(project.scalar(
            f"SELECT COUNT(*) FROM case_source_links WHERE source_id IN ({php}) "
            f"AND case_id NOT IN (SELECT id FROM items WHERE type = 'case' "
            f"AND id IN ({_ph(sorted(cases_to_purge))}) )",
            sorted(purged_binding_set) + sorted(cases_to_purge)
            if cases_to_purge else sorted(purged_binding_set)) or 0) \
            if cases_to_purge else int(project.scalar(
                f"SELECT COUNT(*) FROM case_source_links WHERE source_id IN ({php})",
                sorted(purged_binding_set)) or 0)
        case_stats["case_source_links"] += surviving_links
    if cases_to_scrub:
        marker_withdraw_ids = set(purged_binding_set)
        phm = _ph(sorted(cases_to_scrub))
        mixed_links: list[dict[str, Any]] = []
        if purged_binding_set:
            php = _ph(sorted(purged_binding_set))
            mixed_links = [dict(r) for r in project.query(
                f"SELECT id, case_id FROM case_source_links "
                f"WHERE case_id IN ({phm}) "
                f"AND source_id IN ({php})",
                sorted(cases_to_scrub) + sorted(purged_binding_set))]
        if mixed_links:
            # Removing the last explicit link could reactivate a previously
            # ignored legacy binding (e.g. a relationship to a shared source).
            # Suppress those legacy bindings on the case before unlinking.
            for cid in sorted({r["case_id"] for r in mixed_links}):
                try:
                    legacy_all = cases_for_purge._legacy_attachments(project, cid)
                except Exception:
                    legacy_all = []
                explicit_before = set(explicit_by_case.get(cid, set()))
                suppressed_now = sorted(
                    {e["source_id"] for e in legacy_all
                     if e["source_id"] not in explicit_before})
                if not suppressed_now:
                    continue
                row = project.query_one(
                    "SELECT props FROM items WHERE id = ?", (cid,))
                if row is None:
                    continue
                try:
                    props_obj = json.loads(row["props"] or "{}")
                except (TypeError, ValueError):
                    props_obj = None
                if not isinstance(props_obj, dict):
                    props_obj = {}
                merged_supp = sorted(
                    {str(x) for x in
                     (props_obj.get("privacy_suppressed_legacy_ids") or [])
                     if isinstance(x, str) and x} | set(suppressed_now))
                props_obj["privacy_suppressed_legacy_ids"] = merged_supp
                project.execute(
                    "UPDATE items SET props = ?, modified_at = ? WHERE id = ?",
                    (json.dumps(props_obj, ensure_ascii=False, sort_keys=True),
                     now, cid))
            project.execute(
                f"DELETE FROM case_source_links WHERE id IN ({_ph([r['id'] for r in mixed_links])})",
                [r["id"] for r in mixed_links])
        # Prune already-withdrawn ids from split privacy markers on surviving
        # cases so a later withdrawal can classify the case as fully purged.
        for cid in sorted(cases_to_scrub):
            row = project.query_one(
                "SELECT props FROM items WHERE id = ?", (cid,))
            if row is None:
                continue
            try:
                props_obj = json.loads(row["props"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(props_obj, dict):
                continue
            raw_marks = props_obj.get("privacy_source_ids")
            if not isinstance(raw_marks, list):
                continue
            kept_marks = [x for x in raw_marks
                          if not (isinstance(x, str) and x in marker_withdraw_ids)]
            if len(kept_marks) == len(raw_marks):
                continue
            if kept_marks:
                props_obj["privacy_source_ids"] = kept_marks
            else:
                props_obj.pop("privacy_source_ids", None)
            project.execute(
                "UPDATE items SET props = ?, modified_at = ? WHERE id = ?",
                (json.dumps(props_obj, ensure_ascii=False, sort_keys=True),
                 now, cid))
    if cases_to_purge:
        phe = _ph(sorted(cases_to_purge))
        cp = sorted(cases_to_purge)
        case_stats["cases"] = len(cp)
        case_stats["case_source_links"] += int(project.scalar(
            f"SELECT COUNT(*) FROM case_source_links WHERE case_id IN ({phe})",
            cp) or 0)
        case_stats["classification_memberships"] = int(project.scalar(
            f"SELECT COUNT(*) FROM classifications_members "
            f"WHERE item_id IN ({phe})", cp) or 0)
        case_stats["case_attribute_values"] = int(project.scalar(
            f"SELECT COUNT(*) FROM attribute_values WHERE item_id IN ({phe})",
            cp) or 0)
        case_stats["case_target_references"] = int(project.scalar(
            f"SELECT COUNT(*) FROM coding_references "
            f"WHERE code_id IN ({phe})", cp) or 0)
    links_by_consent: dict[str, list[str]] = {}
    history_by_consent: dict[str, list[str]] = {}
    if consent_rows:
        phc = _ph(list(consent_rows))
        for row in project.query(
                f"SELECT consent_id, source_id FROM source_consents "
                f"WHERE consent_id IN ({phc}) ORDER BY source_id", list(consent_rows)):
            links_by_consent.setdefault(row["consent_id"], []).append(row["source_id"])
        for row in project.query(
                f"SELECT consent_id, source_id FROM consent_source_history "
                f"WHERE consent_id IN ({phc}) ORDER BY source_id", list(consent_rows)):
            history_by_consent.setdefault(row["consent_id"], []).append(row["source_id"])

    # -- ids / counts of all direct rows that disappear ---------------------
    # Ancestors of every removed item (sources and linked memos) may hold
    # framework summaries quoting the withdrawn material.
    ancestors, affected_cases = _ancestors_and_related_cases(project, closure_list)
    affected_row_ids = ancestors | affected_cases
    region_ids = [r["id"] for r in project.query(
        f"SELECT id FROM regions WHERE source_id IN ({ph})", closure_list)] \
        if closure_list else []
    ref_ids = [r["id"] for r in project.query(
        f"""SELECT id FROM coding_references WHERE source_id IN ({ph})
            OR code_id IN ({ph})""", closure_list + closure_list)] \
        if closure_list else []
    if region_ids and closure_list:
        phr = _ph(region_ids)
        extra_refs = [r["id"] for r in project.query(
            f"SELECT id FROM coding_references WHERE region_id IN ({phr}) "
            f"AND source_id NOT IN ({ph})", region_ids + closure_list)]
        ref_ids = sorted(set(ref_ids) | set(extra_refs))
    linked_summary_keys: set[tuple[str, str]] = set()
    link_source_ids = sorted(set(closure_list) | set(all_purged_ids))
    if has_material and (link_source_ids or region_ids or ref_ids):
        conditions: list[str] = []
        params: list[Any] = []
        if link_source_ids:
            phl = _ph(link_source_ids)
            conditions.append(f"source_id IN ({phl})")
            params.extend(link_source_ids)
        if region_ids:
            phr = _ph(region_ids)
            conditions.append(f"region_id IN ({phr})")
            params.extend(region_ids)
        if ref_ids:
            phf = _ph(ref_ids)
            conditions.append(f"coding_reference_id IN ({phf})")
            params.extend(ref_ids)
        if conditions:
            for ls in project.query(
                    "SELECT DISTINCT row_item_id, col_item_id "
                    "FROM framework_summary_links WHERE "
                    + " OR ".join(conditions), params):
                linked_summary_keys.add(
                    (ls["row_item_id"], ls["col_item_id"]))
        linked_summary_keys |= _journal_summary_link_keys(
            project, set(link_source_ids), set(region_ids), set(ref_ids),
            set(closure_list))
    # Dataset mappings tied to withdrawn sources/anchors/cases (including
    # deleted anchors / historical responses found in journal snapshots):
    # delete their rows and participant attribute values carried by cases.
    withdraw_source_ids = set(closure_list) | set(all_purged_ids)
    dataset_rows_touched: list[dict[str, Any]] = []
    dataset_row_keys: set[tuple[str, int]] = set()
    # Only cases actually being purged may drive dataset-row/attribute purge;
    # mixed cases that merely get scrubbed keep their survey data intact.
    purge_case_ids_all = set(cases_to_purge)
    if withdraw_source_ids or closure_list or purge_case_ids_all:
        cond_parts: list[str] = []
        cond_params: list[Any] = []
        if withdraw_source_ids:
            wis = sorted(withdraw_source_ids)
            phw = _ph(wis)
            cond_parts.append(f"source_id IN ({phw})")
            cond_params.extend(wis)
        if closure_list:
            phc = _ph(closure_list)
            cond_parts.append(f"dataset_id IN ({phc})")
            cond_params.extend(closure_list)
            cond_parts.append(f"case_id IN ({phc})")
            cond_params.extend(closure_list)
        if purge_case_ids_all:
            phk = _ph(sorted(purge_case_ids_all))
            cond_parts.append(f"case_id IN ({phk})")
            cond_params.extend(sorted(purge_case_ids_all))
        live_ds_rows = [dict(r) for r in project.query(
            "SELECT * FROM dataset_rows WHERE " + " OR ".join(cond_parts),
            cond_params)]
        dataset_rows_touched.extend(live_ds_rows)
        for r in live_ds_rows:
            dataset_row_keys.add((r["dataset_id"], int(r["row_index"])))
        for hrow in _journal_dataset_rows(project):
            if (hrow.get("source_id") in withdraw_source_ids
                    or hrow.get("dataset_id") in closure_list
                    or hrow.get("case_id") in closure_list
                    or hrow.get("case_id") in purge_case_ids_all):
                dataset_row_keys.add((str(hrow["dataset_id"]),
                                      int(hrow["row_index"])))
                dataset_rows_touched.append(hrow)
        # Immutable archive survives journal invalidation and anchor/source
        # deletion; use it for later withdrawals and historical responses.
        try:
            hist_conds: list[str] = []
            hist_params: list[Any] = []
            if withdraw_source_ids:
                wis = sorted(withdraw_source_ids)
                phw = _ph(wis)
                hist_conds.append(f"source_id IN ({phw})")
                hist_params.extend(wis)
            if closure_list:
                phc = _ph(closure_list)
                hist_conds.append(f"dataset_id IN ({phc})")
                hist_params.extend(closure_list)
                hist_conds.append(f"case_id IN ({phc})")
                hist_params.extend(closure_list)
            if purge_case_ids_all:
                phk = _ph(sorted(purge_case_ids_all))
                hist_conds.append(f"case_id IN ({phk})")
                hist_params.extend(sorted(purge_case_ids_all))
            if hist_conds:
                for hrow in project.query(
                        "SELECT * FROM dataset_row_history WHERE "
                        + " OR ".join(hist_conds), hist_params):
                    dict_h = dict(hrow)
                    dataset_row_keys.add((str(dict_h["dataset_id"]),
                                          int(dict_h["row_index"])))
                    dataset_rows_touched.append(dict_h)
        except sqlite3.DatabaseError:
            pass
        # Live rows matched by historical keys may have source_id NULL now.
        for key in sorted(dataset_row_keys):
            if any((r["dataset_id"], int(r["row_index"])) == key
                   for r in live_ds_rows):
                continue
            row = project.query_one(
                "SELECT * FROM dataset_rows WHERE dataset_id = ? "
                "AND row_index = ?", key)
            if row is not None:
                dataset_rows_touched.append(dict(row))
    # Merge duplicate row snapshots (live/archive/journal) by dataset row key.
    ds_rows_by_key: dict[tuple[str, int], dict[str, Any]] = {}
    for drow in dataset_rows_touched:
        if drow.get("dataset_id") is None or drow.get("row_index") is None:
            continue
        key = (str(drow["dataset_id"]), int(drow["row_index"]))
        cur = ds_rows_by_key.setdefault(key, dict(drow))
        if not cur.get("case_id") and drow.get("case_id"):
            cur["case_id"] = drow["case_id"]
        if not cur.get("source_id") and drow.get("source_id"):
            cur["source_id"] = drow["source_id"]
        if not cur.get("identifier") and drow.get("identifier"):
            cur["identifier"] = drow["identifier"]
    dataset_ids_touched = sorted({key[0] for key in dataset_row_keys}
                                 | {str(r["dataset_id"])
                                    for r in ds_rows_by_key.values()})
    attrs_by_dataset: dict[str, set[str]] = {}
    try:
        if dataset_ids_touched:
            pdi = _ph(dataset_ids_touched)
            for row in project.query(
                    f"SELECT dataset_id, attribute_id FROM dataset_columns "
                    f"WHERE dataset_id IN ({pdi}) "
                    f"AND attribute_id IS NOT NULL", dataset_ids_touched):
                attrs_by_dataset.setdefault(row["dataset_id"], set()).add(
                    row["attribute_id"])
            for row in project.query(
                    f"SELECT dataset_id, attribute_id FROM "
                    f"dataset_column_history WHERE dataset_id IN ({pdi})",
                    dataset_ids_touched):
                attrs_by_dataset.setdefault(row["dataset_id"], set()).add(
                    row["attribute_id"])
        # Columns whose generated question source is being withdrawn purge
        # their attribute for every row in that dataset.
        question_attr_pairs: list[tuple[str, str]] = []
        for row in project.query(
                "SELECT dataset_id, attribute_id, source_id "
                "FROM dataset_columns WHERE attribute_id IS NOT NULL"):
            if row["source_id"] is not None \
                    and row["source_id"] in withdraw_source_ids:
                question_attr_pairs.append(
                    (row["dataset_id"], row["attribute_id"]))
    except sqlite3.DatabaseError:
        question_attr_pairs = []
    tracked_ids: set[str] = set()
    row_attrs_map: dict[tuple[str, int], dict[str, set[str]]] = {}
    try:
        if dataset_ids_touched:
            pdi = _ph(dataset_ids_touched)
            tracked_ids = {r["dataset_id"] for r in project.query(
                f"SELECT dataset_id FROM dataset_value_tracking "
                f"WHERE dataset_id IN ({pdi})", dataset_ids_touched)}
            if tracked_ids:
                pdi = _ph(sorted(tracked_ids))
                for row in project.query(
                        f"SELECT dataset_id, row_index, attribute_id, value_id "
                        f"FROM dataset_row_attributes "
                        f"WHERE dataset_id IN ({pdi})", sorted(tracked_ids)):
                    key = (row["dataset_id"], int(row["row_index"]))
                    entry = row_attrs_map.setdefault(key, {})
                    vids = entry.setdefault(row["attribute_id"], set())
                    if row["value_id"]:
                        vids.add(row["value_id"])
    except sqlite3.DatabaseError:
        pass
    dataset_attr_ids: set[str] = set()
    purge_pairs: set[tuple[str, str]] = set()
    purge_value_ids: set[str] = set()
    # Attributes touched by this withdrawal, used for inferred-option cleanup
    # even when no value was written (skip_existing/replaced values).
    option_attr_ids: set[str] = set()
    for ds_id in dataset_ids_touched:
        option_attr_ids |= attrs_by_dataset.get(ds_id, set())
    for key, drow in ds_rows_by_key.items():
        ds_id, row_idx = key
        case_id = drow.get("case_id")
        if ds_id in tracked_ids:
            attr_value_map = row_attrs_map.get(key, {})
            attrs = set(attr_value_map)
            option_attr_ids |= attrs
            for attr_id, vids in attr_value_map.items():
                if vids:
                    purge_value_ids.update(vids)
                elif isinstance(case_id, str) and case_id:
                    # Rebuilt legacy row provenance lacks value ids; fall back
                    # to exact (case, attribute) removal.
                    purge_pairs.add((case_id, attr_id))
        else:
            # Pre-tracking builds: fall back to dataset-column provenance.
            attrs = set(attrs_by_dataset.get(ds_id, set()))
            option_attr_ids |= attrs
            if isinstance(case_id, str) and case_id:
                for attr_id in attrs:
                    purge_pairs.add((case_id, attr_id))
    # Question-source withdrawal purges its attribute across dataset rows.
    extra_case_ids: set[str] = set()
    for ds_id, attr_id in question_attr_pairs:
        rows = [dict(r) for r in project.query(
            "SELECT row_index, case_id FROM dataset_rows WHERE dataset_id = ?",
            (ds_id,))]
        for row in rows:
            case_id = row.get("case_id")
            if isinstance(case_id, str) and case_id:
                purge_pairs.add((case_id, attr_id))
                extra_case_ids.add(case_id)
        option_attr_ids.add(attr_id)
    dataset_attr_ids = option_attr_ids
    dataset_case_ids = sorted(
        {r["case_id"] for r in ds_rows_by_key.values() if r.get("case_id")}
        | extra_case_ids)
    dataset_attr_rows: list[dict[str, Any]] = []
    seen_value_ids: set[str] = set()
    if purge_value_ids:
        vids = sorted(purge_value_ids)
        for chunk_start in range(0, len(vids), 500):
            chunk = vids[chunk_start:chunk_start + 500]
            for row in project.query(
                    f"SELECT * FROM attribute_values "
                    f"WHERE id IN ({_ph(chunk)})", chunk):
                if row["id"] not in seen_value_ids:
                    seen_value_ids.add(row["id"])
                    dataset_attr_rows.append(dict(row))
    if dataset_case_ids and purge_pairs:
        pdc = _ph(dataset_case_ids)
        for row in project.query(
                f"SELECT * FROM attribute_values "
                f"WHERE item_id IN ({pdc})", dataset_case_ids):
            if (row["item_id"], row["attribute_id"]) in purge_pairs \
                    and row["id"] not in seen_value_ids:
                seen_value_ids.add(row["id"])
                dataset_attr_rows.append(dict(row))
    # Survey identifiers are participant data in case names; scrub only the
    # specific case items tied to withdrawn dataset rows (raw + numeric
    # canonical forms) so short identifiers cannot corrupt unrelated items.
    case_identifiers: dict[str, list[str]] = {}
    for drow in ds_rows_by_key.values():
        cid = drow.get("case_id")
        ident = drow.get("identifier")
        if not isinstance(cid, str) or not cid \
                or not isinstance(ident, str) or not ident.strip():
            continue
        for val in (ident.strip(), _canonical_identifier(ident)):
            if val and val not in case_identifiers.setdefault(cid, []):
                case_identifiers[cid].append(val)

    # Withdrawn participant identities survive in surviving cases as
    # merged_identities and copied attribute text.  Collect those identity
    # literals into sensitive_literals so residual stores and props are
    # scrubbed with boundary-aware matching (short identifiers cannot corrupt
    # unrelated names such as Joanne when withdrawing Ann).
    ident_lit_seen = {lit.casefold() for lit in sensitive_literals}

    def _add_identity_literal(value: Any) -> None:
        if isinstance(value, str) and value.strip():
            _collect_literals(value.strip(), True, False,
                              sensitive_literals, ident_lit_seen)

    withdrawn_case_ids_for_scrub = set(cases_to_purge) | set(cases_to_scrub)
    for cid in sorted(withdrawn_case_ids_for_scrub):
        row = project.query_one(
            "SELECT name, props FROM items WHERE id = ?", (cid,))
        if row is None:
            continue
        _add_identity_literal(row["name"])
        try:
            prow = json.loads(row["props"] or "{}")
        except (TypeError, ValueError):
            prow = None
        if isinstance(prow, dict):
            _add_identity_literal(prow.get("alias"))
            for entry in prow.get("merged_identities") or []:
                if isinstance(entry, dict):
                    _add_identity_literal(entry.get("name"))
                    _add_identity_literal(entry.get("alias"))
    withdrawn_ident_cf = {
        v.strip().casefold()
        for vals in case_identifiers.values() for v in vals
        if isinstance(v, str) and v.strip()}
    if withdrawn_ident_cf:
        for row in project.query(
                "SELECT id, props FROM items WHERE type = 'case' "
                "AND props IS NOT NULL AND props LIKE '%merged_identities%'"):
            try:
                prow = json.loads(row["props"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(prow, dict):
                continue
            for entry in prow.get("merged_identities") or []:
                if not isinstance(entry, dict):
                    continue
                entry_ids = {
                    str(x).strip().casefold()
                    for x in (entry.get("identifiers") or [])
                    if isinstance(x, str) and x.strip()}
                if not (entry_ids & withdrawn_ident_cf):
                    continue
                _add_identity_literal(entry.get("name"))
                _add_identity_literal(entry.get("alias"))
    suggestion_ids = [r["id"] for r in project.query(
        f"SELECT id FROM ai_suggestions WHERE source_id IN ({ph})", closure_list)] \
        if closure_list else []
    run_ids = [r["id"] for r in project.query(
        f"SELECT id FROM ai_runs WHERE source_id IN ({ph})", closure_list)] \
        if closure_list else []
    if closure_list:
        annotation_ids = [r["id"] for r in project.query(
            f"""SELECT id FROM annotations WHERE item_id IN ({ph})
                OR region_id IN ({_ph(region_ids) if region_ids else 'NULL'})""",
            closure_list + region_ids)]
    else:
        annotation_ids = [r["id"] for r in project.query(
            f"SELECT id FROM annotations WHERE region_id IN ({_ph(region_ids)})",
            region_ids)] if region_ids else []
    report_ids = [r["item_id"] for r in project.query(
        "SELECT item_id FROM reports")]
    qresult_items = [r["id"] for r in project.query(
        "SELECT id FROM items WHERE type = 'query_result'")]
    matrix_items = [r["id"] for r in project.query(
        "SELECT id FROM items WHERE type = 'matrix'")]
    model_items = [r["id"] for r in project.query(
        "SELECT id FROM items WHERE type = 'model'")]
    fw_rows = [dict(r) for r in project.query(
        "SELECT fm.item_id, fm.config FROM framework_matrices fm "
        "JOIN items i ON i.id = fm.item_id")]
    memo_names = [r["name"] for r in project.query(
        f"SELECT name FROM items WHERE type = 'memo' AND id IN ({ph})",
        closure_list)] if closure_list else []
    counts: dict[str, int] = {
        "sources": len(purged_source_ids),
        "historical_sources_recorded": len(historical_sources),
        "memos": len(memo_names),
        "regions": len(region_ids),
        "coding_references": len(ref_ids),
        "annotations": len(annotation_ids),
        "ai_suggestions": len(suggestion_ids),
        "ai_runs": len(run_ids),
        "dataset_rows": len(dataset_rows_touched),
        "case_attribute_values": len(dataset_attr_rows),
        "embeddings": 0,
    }
    if unlinked_purged_memo_ids:
        counts["memos_unlinked_purged"] = len(unlinked_purged_memo_ids)
    counts["cases"] = case_stats["cases"]
    counts["case_source_links"] = case_stats["case_source_links"]
    counts["classification_memberships"] = case_stats[
        "classification_memberships"]
    counts["case_attribute_values"] = counts.get(
        "case_attribute_values", 0) + case_stats["case_attribute_values"]
    counts["case_target_references"] = case_stats["case_target_references"]
    counts["child_cases_moved"] = case_stats["child_cases_moved"]

    delete_ids = set(closure_list) | set(region_ids) | set(ref_ids) \
        | set(suggestion_ids) | set(run_ids) | set(annotation_ids) \
        | set(report_ids) | set(qresult_items) | set(matrix_items) \
        | set(model_items) | set(cases_to_purge)
    purge_match = set(delete_ids) | set(affected_row_ids) | set(consent_rows) \
        | set(all_purged_ids) | set(dataset_case_ids) | set(cases_to_purge) \
        | set(cases_to_scrub) | set(purge_value_ids) \
        | {r["id"] for r in dataset_attr_rows}
    if historical_consent_id:
        purge_match.add(historical_consent_id)
    # A zero-source withdrawal removes no items/reports; only the consent id
    # itself is purged.  Keeping report ids out of this set prevents journal
    # where-clauses and item ids from being replaced during scrub.
    if has_material:
        withdraw_purge_ids = purge_match
    else:
        withdraw_purge_ids = set(consent_rows)
        if historical_consent_id:
            withdraw_purge_ids.add(historical_consent_id)

    # Logbook links must also be pruned for derived items deleted below
    # (saved matrices/query results/models); they are not part of the source
    # memo closure used for AI decision/autonomy reconciliation.
    removed_link_ids = (set(closure) | set(all_purged_ids)
                        | set(cases_to_purge))
    if has_material:
        # Only a material withdrawal deletes these derived items; a zero-source
        # consent withdrawal leaves them intact and must not strip log links.
        removed_link_ids |= (set(qresult_items) | set(matrix_items)
                             | set(model_items))
    _scrub_ai_settings(
        project, set(closure) | set(all_purged_ids), sensitive_literals,
        counts, removed_link_ids=removed_link_ids,
        chat_literals=chat_literals)
    _scrub_saved_queries(project, sensitive_literals, removed_link_ids,
                         counts)
    in_vivo_target_ids = _in_vivo_target_ids(project, purged_source_ids)
    _scrub_surviving_item_text(
        project, sensitive_literals=sensitive_literals,
        consent_rows=consent_rows, counts=counts, now=now,
        case_identifiers=case_identifiers,
        tracked_case_ids=cases_to_scrub,
        purged_source_ids=purged_source_ids,
        force_redact_ids=in_vivo_target_ids)

    plans: list[dict[str, Any]] = []
    withdrawn_values: set[str] = set()
    if has_material:
        # -- reports: clear content, retain only structural/redaction policy --
        cur = project.execute(
            "UPDATE reports SET content = '', modified_at = ? WHERE content != ''",
            (now,))
        counts["saved_reports_scrubbed"] = cur.rowcount or 0
        counts["saved_reports_invalidated"] = len(report_ids)
        invalidated_items = set(closure_list) | set(qresult_items) \
            | set(matrix_items) | set(model_items)
        existing_items = {r["id"] for r in project.query("SELECT id FROM items")}
        for rep in project.query("SELECT item_id, config FROM reports"):
            sanitized = _sanitize_report_config(
                rep["config"], invalidated_ids=invalidated_items,
                existing_ids=existing_items)
            project.execute(
                "UPDATE reports SET config = ? WHERE item_id = ?",
                (json.dumps(sanitized), rep["item_id"]))
        # Report item names are free text too (used as export filename/title).
        title_redacted = 0
        for rep in project.query(
                "SELECT r.item_id, i.name FROM reports r "
                "JOIN items i ON i.id = r.item_id"):
            if rep["name"] and _raw_literal_match(
                    rep["name"], sensitive_literals):
                project.execute(
                    "UPDATE items SET name = ? WHERE id = ?",
                    ("Redacted report", rep["item_id"]))
                try:
                    items_svc._refresh_descendant_paths(project, rep["item_id"])
                except KeyError:
                    pass
                title_redacted += 1
        counts["saved_report_titles_redacted"] = title_redacted

        # -- derived snapshot stores: invalidate, re-parenting children ------
        counts["query_results_scrubbed"] = int(project.scalar(
            "SELECT COUNT(*) FROM query_results") or 0)
        counts["matrices_invalidated"] = len(matrix_items)
        counts["models_invalidated"] = len(model_items)
        _safe_delete_items(project, qresult_items)
        _safe_delete_items(project, matrix_items)
        _safe_delete_items(project, model_items)

        # -- framework matrices: prune configs, clear affected summaries ----
        fw_invalidated = set(closure_list) | set(qresult_items) \
            | set(matrix_items) | set(model_items)
        for fw in fw_rows:
            try:
                cfg = json.loads(fw["config"] or "{}")
            except (TypeError, ValueError):
                cfg = None
            if not isinstance(cfg, dict):
                continue
            changed = False
            for key in ("rows", "columns"):
                if isinstance(cfg.get(key), list):
                    kept = [x for x in cfg[key] if x not in fw_invalidated]
                    if kept != cfg[key]:
                        cfg[key] = kept
                        changed = True
            if changed:
                project.execute(
                    "UPDATE framework_matrices SET config = ?, config_revision = "
                    "config_revision + 1, modified_at = ? WHERE item_id = ?",
                    (json.dumps(cfg), now, fw["item_id"]))
        fw_cells_scrubbed = 0
        if affected_row_ids:
            phc = _ph(sorted(affected_row_ids))
            cur = project.execute(
                f"DELETE FROM framework_summaries WHERE row_item_id IN ({phc})",
                sorted(affected_row_ids))
            fw_cells_scrubbed += cur.rowcount or 0
        if closure_list:
            cur = project.execute(
                f"DELETE FROM framework_summaries WHERE row_item_id IN ({ph}) "
                f"OR col_item_id IN ({ph})", closure_list * 2)
            fw_cells_scrubbed += cur.rowcount or 0
        for rk, ck in sorted(linked_summary_keys):
            cur = project.execute(
                "DELETE FROM framework_summaries WHERE row_item_id = ? "
                "AND col_item_id = ?", (rk, ck))
            fw_cells_scrubbed += cur.rowcount or 0
        counts["framework_cells_scrubbed"] = fw_cells_scrubbed

        # Dataset rows and case attributes tied to withdrawn survey rows.
        _redact_question_source_rows(
            project, ds_rows_by_key, dataset_row_keys, now)
        _redact_single_layout_rows(
            project, ds_rows_by_key, dataset_row_keys, now)
        for ds_id, row_idx in sorted(dataset_row_keys):
            project.execute(
                "DELETE FROM dataset_rows WHERE dataset_id = ? AND row_index = ?",
                (ds_id, row_idx))
            try:
                project.execute(
                    "DELETE FROM dataset_row_history WHERE dataset_id = ? "
                    "AND row_index = ?", (ds_id, row_idx))
                project.execute(
                    "DELETE FROM dataset_row_attributes WHERE dataset_id = ? "
                    "AND row_index = ?", (ds_id, row_idx))
                project.execute(
                    "DELETE FROM dataset_row_payloads WHERE dataset_id = ? "
                    "AND row_index = ?", (ds_id, row_idx))
            except sqlite3.DatabaseError:
                pass
        if closure_list:
            try:
                phc = _ph(closure_list)
                project.execute(
                    f"DELETE FROM dataset_column_history WHERE dataset_id "
                    f"IN ({phc})", closure_list)
            except sqlite3.DatabaseError:
                pass
        if dataset_attr_rows:
            av_ids = [r["id"] for r in dataset_attr_rows]
            project.execute(
                f"DELETE FROM attribute_values WHERE id IN ({_ph(av_ids)})",
                av_ids)
        withdrawn_values = set()
        try:
            bool_attr_ids = {
                r["id"] for r in project.query(
                    "SELECT id FROM attributes WHERE data_type = 'boolean'")}
        except sqlite3.DatabaseError:
            bool_attr_ids = set()
        for r in dataset_attr_rows:
            withdrawn_values |= _row_withdrawn_tokens(
                r, r.get("attribute_id") in bool_attr_ids)
        # Values cleared before withdrawal no longer exist as attribute rows;
        # recover their typed values from the value-set audit events so text,
        # numeric and boolean events can still be redacted by exact token.
        covered_pairs = {
            (r.get("item_id"), r.get("attribute_id"))
            for r in dataset_attr_rows}
        event_pairs = set(purge_pairs)
        merged_case_history_ids: set[str] = set()
        for (ds_id, row_idx), drow in ds_rows_by_key.items():
            case_id = drow.get("case_id")
            if isinstance(case_id, str) and case_id:
                mrow = project.query_one(
                    "SELECT props FROM items WHERE id = ?", (case_id,))
                if mrow is not None and mrow["props"]:
                    try:
                        mprops = json.loads(mrow["props"] or "{}")
                    except (TypeError, ValueError):
                        mprops = None
                    if isinstance(mprops, dict):
                        for old_cid in mprops.get(
                                "privacy_merged_case_ids") or []:
                            if isinstance(old_cid, str) and old_cid:
                                merged_case_history_ids.add(old_cid)
            if not isinstance(case_id, str) or not case_id:
                continue
            attrs = set(row_attrs_map.get((ds_id, row_idx), {}))
            attrs |= set(attrs_by_dataset.get(ds_id, set()))
            for attr_id in attrs:
                event_pairs.add((case_id, attr_id))
        if merged_case_history_ids:
            all_attrs: set[str] = set()
            for attr_map in row_attrs_map.values():
                all_attrs |= set(attr_map)
            for _ds_id, _set in attrs_by_dataset.items():
                all_attrs |= set(_set)
            for old_cid in merged_case_history_ids:
                for attr_id in all_attrs:
                    event_pairs.add((old_cid, attr_id))
        # Scan every prior value-set event for the withdrawn case/attribute
        # pairs, not just pairs whose current value was cleared: edited or
        # replaced survey values (and original values deleted by replacement)
        # still appear in the audit history and must be redacted too.
        del covered_pairs
        if event_pairs:
            for ev in project.query(
                    "SELECT item_id, detail FROM event_log WHERE event_type "
                    "IN ('attribute_value.set', 'attribute_value.add')"):
                try:
                    parsed_ev = json.loads(ev["detail"] or "{}")
                except (TypeError, ValueError):
                    continue
                if not isinstance(parsed_ev, dict):
                    continue
                if (ev["item_id"], parsed_ev.get("attribute_id")) \
                        not in event_pairs:
                    continue
                tok = _audit_value_token(parsed_ev.get("value"))
                if tok is not None:
                    withdrawn_values.add(tok)
        # Inferred choice dictionaries may outlive their values (case deleted
        # or selection replaced). Remove only inferred labels with no
        # surviving option reference; explicitly configured choices are kept.
        if dataset_attr_ids:
            # Labels from deleted classifications/options can survive only in
            # audit events; collect withdrawn value labels for exact scrub.
            withdrawn_value_keys = {
                unicodedata.normalize("NFC", str(r.get("value_text"))).casefold()
                for r in dataset_attr_rows
                if str(r.get("value_text") or "").strip()}
            existing_attr_ids = {str(r["id"]) for r in project.query(
                "SELECT id FROM attributes")}
            for ev in project.query(
                    "SELECT detail FROM event_log WHERE event_type = "
                    "'attribute_options.created'"):
                try:
                    det = json.loads(ev["detail"] or "{}")
                except (TypeError, ValueError):
                    continue
                if not isinstance(det, dict) or det.get("attribute_id") \
                        not in dataset_attr_ids:
                    continue
                attr_deleted = str(det.get("attribute_id")) \
                    not in existing_attr_ids
                raw_labels = det.get("labels")
                if not isinstance(raw_labels, list):
                    raw_labels = det.get("choices")
                for lab in raw_labels or []:
                    if not isinstance(lab, str):
                        continue
                    if attr_deleted:
                        if lab not in sensitive_literals:
                            sensitive_literals.append(lab)
                    elif unicodedata.normalize(
                            "NFC", lab).casefold() in withdrawn_value_keys:
                        # Keep shared labels that still back a surviving option
                        # value (and therefore surviving migration provenance).
                        surviving = project.scalar(
                            "SELECT 1 FROM attribute_options ao JOIN "
                            "attribute_values av ON av.option_id = ao.id "
                            "WHERE ao.attribute_id = ? AND ao.label = ? LIMIT 1",
                            (str(det.get("attribute_id")), lab))
                        if surviving is None and lab not in sensitive_literals:
                            sensitive_literals.append(lab)
            pda = _ph(sorted(dataset_attr_ids))
            try:
                inferred_rows = [dict(r) for r in project.query(
                    f"SELECT attribute_id, label FROM dataset_inferred_options "
                    f"WHERE attribute_id IN ({pda})", sorted(dataset_attr_ids))]
            except sqlite3.DatabaseError:
                inferred_rows = []
            if inferred_rows:
                options_by_attr: dict[str, list[dict[str, Any]]] = {}
                for opt in project.query(
                        f"SELECT id, attribute_id, label, value_key FROM "
                        f"attribute_options WHERE attribute_id IN ({pda})",
                        sorted(dataset_attr_ids)):
                    options_by_attr.setdefault(opt["attribute_id"], []).append(
                        dict(opt))
                purged_opts = 0
                for inf in inferred_rows:
                    aid = inf["attribute_id"]
                    want = (inf["label"] or "").casefold()
                    matches = [o for o in options_by_attr.get(aid, [])
                               if (o["label"] or "").casefold() == want
                               or (isinstance(o["value_key"], str)
                                   and o["value_key"].casefold() == want)]
                    removed_record = False
                    for opt in matches:
                        ref = project.scalar(
                            "SELECT 1 FROM attribute_values WHERE option_id = ? "
                            "LIMIT 1", (opt["id"],))
                        if ref is None:
                            project.execute(
                                "DELETE FROM attribute_options WHERE id = ?",
                                (opt["id"],))
                            options_by_attr[aid].remove(opt)
                            purged_opts += 1
                            removed_record = True
                    if removed_record or not matches:
                        project.execute(
                            "DELETE FROM dataset_inferred_options WHERE "
                            "attribute_id = ? AND label = ?",
                            (aid, inf["label"]))
                        label_text = str(inf["label"] or "")
                        if label_text and label_text not in sensitive_literals:
                            sensitive_literals.append(label_text)
                if purged_opts:
                    counts["attribute_options_purged"] = purged_opts

        # -- AI runs / direct rows / items -----------------------------------
        # Surviving suggestions whose code/coding reference disappears with the
        # withdrawn subtree must be paused as stale (never left confirmed
        # without a reference, which would fail self_check/backup validation).
        if closure_list:
            code_ids = [r["id"] for r in project.query(
                f"SELECT id FROM items WHERE type = 'code' AND id IN ({ph})",
                closure_list)]
            conditions: list[str] = []
            cond_params: list[Any] = []
            if code_ids:
                conditions.append(f"code_id IN ({_ph(code_ids)})")
                cond_params.extend(code_ids)
            if ref_ids:
                conditions.append(f"coding_reference_id IN ({_ph(sorted(ref_ids))})")
                cond_params.extend(sorted(ref_ids))
            stale_events: list[dict[str, Any]] = []
            if conditions:
                stale_rows = project.query(
                    f"SELECT * FROM ai_suggestions WHERE source_id NOT IN ({ph}) "
                    f"AND ({' OR '.join(conditions)})",
                    closure_list + cond_params)
                for before_row in stale_rows:
                    before = dict(before_row)
                    new_status = ("rejected" if before["status"] == "rejected"
                                  else "stale")
                    project.execute(
                        "UPDATE ai_suggestions SET status = ?, coding_reference_id = NULL, "
                        "updated_at = ? WHERE id = ?",
                        (new_status, now, before["id"]))
                    if new_status == "stale":
                        stale_events.append({
                            "suggestion_id": before["id"],
                            "reason": ("code_deleted: code or coding reference deleted; "
                                       "review required"),
                            "preserved_decision": {
                                "decided_by": before.get("decided_by"),
                                "decided_at": before.get("decided_at"),
                                "decision_note": before.get("decision_note"),
                            },
                        })
            counts["stale_ai_suggestions"] = len(stale_events)
            for ev in stale_events:
                audit_svc.record_event(
                    project, "ai.suggestion_stale", item_id=None, detail=ev,
                    user_id=user_id)
        if run_ids:
            project.execute(
                f"DELETE FROM ai_runs WHERE id IN ({_ph(sorted(run_ids))})",
                sorted(run_ids))
        # Defensive: orphan AI runs with no source may still carry withdrawn
        # text in output/params (e.g. legacy state before delete was blocked).
        if sensitive_literals:
            orphan_runs = [r["id"] for r in project.query(
                "SELECT id, output, params FROM ai_runs WHERE source_id IS NULL")
                if _matches_literals(r["output"], sensitive_literals)
                or _matches_literals(r["params"], sensitive_literals)]
            if orphan_runs:
                project.execute(
                    f"DELETE FROM ai_runs WHERE id IN ({_ph(orphan_runs)})",
                    orphan_runs)
                counts["ai_orphan_runs_purged"] = len(orphan_runs)
        # Redact surviving AI run raw output that mentions withdrawn
        # participants/sources (the run belongs to another source but its raw
        # provider output may quote a name that is now withdrawn).
        if sensitive_literals:
            redacted_runs = 0
            for row in project.query(
                    "SELECT id, output, params FROM ai_runs"):
                if _matches_literals(row["output"], sensitive_literals) \
                        or _matches_literals(row["params"], sensitive_literals):
                    project.execute(
                        "UPDATE ai_runs SET output = ?, params = ? WHERE id = ?",
                        ('{"redacted":"privacy_withdrawal"}', "{}", row["id"]))
                    redacted_runs += 1
            if redacted_runs:
                counts["ai_run_output_redacted"] = redacted_runs
        # Redact surviving AI decision notes/rationales that mention withdrawn
        # participants or sources (they live on suggestions of other sources).
        if sensitive_literals:
            scrubbed_notes = 0
            for row in project.query(
                    "SELECT id, rationale, decision_note FROM ai_suggestions"):
                updates: dict[str, str] = {}
                for col in ("rationale", "decision_note"):
                    if row[col] and _raw_literal_match(
                            row[col], sensitive_literals):
                        updates[col] = "[redacted]"
                if updates:
                    sets = ", ".join(f"{k} = ?" for k in updates)
                    project.execute(
                        f"UPDATE ai_suggestions SET {sets} WHERE id = ?",
                        (*updates.values(), row["id"]))
                    scrubbed_notes += 1
            counts["ai_suggestion_text_redacted"] = scrubbed_notes
        if annotation_ids:
            project.execute(
                f"DELETE FROM annotations WHERE id IN ({_ph(sorted(annotation_ids))})",
                sorted(annotation_ids))
        if ref_ids:
            # Reference-only summary links cannot survive ON DELETE SET NULL
            # (the link CHECK needs a source span or a reference); drop them
            # before the reference deletion so withdrawal never fails.
            phr = _ph(sorted(ref_ids))
            project.execute(
                f"DELETE FROM framework_summary_links "
                f"WHERE coding_reference_id IN ({phr}) "
                f"AND (source_id IS NULL OR length_x <= 0)",
                sorted(ref_ids))
            project.execute(
                f"DELETE FROM coding_references WHERE id IN ({phr})",
                sorted(ref_ids))
        if closure_list:
            project.execute(
                f"DELETE FROM items WHERE id IN ({ph})", closure_list)
        if cases_to_purge:
            _safe_delete_items(project, sorted(cases_to_purge))
        # Drop + recreate FTS5 so stale segments cannot retain withdrawn tokens.
        _rebuild_fts_clean(project)
        counts["fts_rebuilt"] = 1

        # -- clear any pending (not-yet-journaled) command group --------------
        group = getattr(project, "_audit_group", None)
        if isinstance(group, dict):
            group["forward"].clear()
            group["inverse"].clear()
            group["event_ids"].clear()

        # -- undo/redo journal -----------------------------------------------
        journal_purged = 0
        journal_sanitized = 0
        for jr in project.query(
                "SELECT id, target_id, forward, inverse FROM command_journal"):
            blob = (jr["forward"] or "") + "\n" + (jr["inverse"] or "")
            tables_touched = (_ops_tables(jr["forward"])
                              | _ops_tables(jr["inverse"]))
            try:
                jf = json.loads(jr["forward"] or "{}")
                ji = json.loads(jr["inverse"] or "{}")
            except (TypeError, ValueError):
                jf, ji = {}, {}
            if ((jr["target_id"] is not None and jr["target_id"] in purge_match)
                    or any(pid in blob for pid in purge_match)
                    or bool(tables_touched & _GLOBAL_INVALIDATED_TABLES)
                    or _spec_touches_summary_keys(jf, linked_summary_keys)
                    or _spec_touches_summary_keys(ji, linked_summary_keys)):
                project.execute(
                    "DELETE FROM command_journal WHERE id = ?", (jr["id"],))
                journal_purged += 1
                continue
            new_forward, changed_f = _scrub_journal_spec(
                jr["forward"], withdraw_purge_ids, sensitive_literals)
            new_inverse, changed_i = _scrub_journal_spec(
                jr["inverse"], withdraw_purge_ids, sensitive_literals)
            if new_forward is None or new_inverse is None:
                project.execute(
                    "DELETE FROM command_journal WHERE id = ?", (jr["id"],))
                journal_purged += 1
            elif changed_f or changed_i:
                # Scrub sensitive values while keeping unrelated undo/redo
                # chains (e.g. an autonomy confirm whose generated note names
                # the mode "cruise") intact.
                project.execute(
                    "UPDATE command_journal SET forward = ?, inverse = ? "
                    "WHERE id = ?", (new_forward, new_inverse, jr["id"]))
                journal_sanitized += 1
                journal_purged += 1
        counts["command_journal_purged"] = journal_purged
        counts["command_journal_sanitized"] = journal_sanitized

        # -- content-addressed source blobs no surviving row/journal needs ---
        from . import sources as sources_svc
        counts["source_blobs_gc"] = sources_svc.gc_source_blobs(project)

        # -- audit metadata redaction + conditional chain re-seal ------------
        redacted, chain_ok = _redact_audit_events(
            project, withdraw_purge_ids, sensitive_literals,
            extra_item_ids=in_vivo_target_ids,
            withdrawn_values=withdrawn_values)
        counts["audit_events_redacted"] = redacted
        counts["audit_chain_valid_after_purge"] = 1 if chain_ok else 0

        # -- reconcile consents and plan tombstones (inserted after counts) --
        ordered = sorted(
            consent_rows.values(),
            key=lambda r: (0 if (primary_consent is not None
                                 and r["id"] == primary_consent["id"]) else 1,
                           r["participant_code"], r["id"]))
        covered: set[str] = set()
        for consent in ordered:
            linked_here = links_by_consent.get(consent["id"], [])
            purged_linked = sorted(s for s in linked_here if s in purged_set)
            remaining = [s for s in linked_here if s not in purged_set]
            hist_here = history_by_consent.get(consent["id"], [])
            purged_hist = sorted(s for s in hist_here if s in all_purged_ids)
            unpurged_history = [s for s in hist_here if s not in all_purged_ids]
            drop_history_ids = sorted(set(purged_linked) | set(purged_hist))
            if remaining or unpurged_history:
                if purged_linked:
                    project.execute(
                        f"DELETE FROM source_consents WHERE consent_id = ? "
                        f"AND source_id IN ({_ph(purged_linked)})",
                        [consent["id"], *purged_linked])
                if drop_history_ids:
                    project.execute(
                        f"DELETE FROM consent_source_history WHERE consent_id = ? "
                        f"AND source_id IN ({_ph(drop_history_ids)})",
                        [consent["id"], *drop_history_ids])
                if purged_linked or drop_history_ids:
                    project.execute(
                        "UPDATE consent_records SET updated_at = ? WHERE id = ?",
                        (now, consent["id"]))
                scope = "source"
            else:
                project.execute(
                    "DELETE FROM consent_records WHERE id = ?", (consent["id"],))
                project.execute(
                    "DELETE FROM consent_source_history WHERE consent_id = ?",
                    (consent["id"],))
                scope = "consent"
            tsources = sorted(set(purged_linked) | set(purged_hist))
            covered.update(purged_linked)
            plans.append({
                "id": new_id(), "consent_id": consent["id"],
                "participant_code": consent["participant_code"],
                "source_ids": tsources, "scope": scope,
            })
        unlinked = [s for s in purged_source_ids if s not in covered]
        if unlinked:
            plans.append({
                "id": new_id(), "consent_id": "", "participant_code": "",
                "source_ids": unlinked, "scope": "source",
            })
    else:
        # Withdrawal of a consent with no live or historical sources still
        # deletes the consent record (erasing names/contacts), scrubs any
        # sensitive literals from unrelated AI notes/events/journal snapshots,
        # and records a tombstone.
        _scrub_surviving_item_text(
            project, sensitive_literals=sensitive_literals,
            consent_rows=consent_rows, counts=counts, now=now,
            case_identifiers=case_identifiers)
        if sensitive_literals:
            redacted_runs = 0
            for row in project.query(
                    "SELECT id, output, params FROM ai_runs"):
                if _matches_literals(row["output"], sensitive_literals) \
                        or _matches_literals(row["params"], sensitive_literals):
                    project.execute(
                        "UPDATE ai_runs SET output = ?, params = ? WHERE id = ?",
                        ('{"redacted":"privacy_withdrawal"}', "{}", row["id"]))
                    redacted_runs += 1
            if redacted_runs:
                counts["ai_run_output_redacted"] = redacted_runs
            scrubbed_notes = 0
            for row in project.query(
                    "SELECT id, rationale, decision_note FROM ai_suggestions"):
                updates: dict[str, str] = {}
                for col in ("rationale", "decision_note"):
                    if row[col] and _raw_literal_match(
                            row[col], sensitive_literals):
                        updates[col] = "[redacted]"
                if updates:
                    sets = ", ".join(f"{k} = ?" for k in updates)
                    project.execute(
                        f"UPDATE ai_suggestions SET {sets} WHERE id = ?",
                        (*updates.values(), row["id"]))
                    scrubbed_notes += 1
            if scrubbed_notes:
                counts["ai_suggestion_text_redacted"] = scrubbed_notes
            # Saved reports may quote the withdrawn participant even when the
            # consent had no linked sources; clear matching content and scrub
            # matching report/config names.
            scrubbed_reports = 0
            for rep in project.query(
                    "SELECT r.item_id, r.content, r.config, i.name, "
                    "i.hierarchical_name FROM reports r "
                    "JOIN items i ON i.id = r.item_id"):
                content = rep["content"] or ""
                new_content = content
                if content and _raw_literal_match(
                        content, sensitive_literals):
                    new_content = ""
                raw_cfg = rep["config"] or "{}"
                new_cfg = raw_cfg
                try:
                    cfg_obj = json.loads(raw_cfg)
                except (TypeError, ValueError):
                    cfg_obj = None
                if isinstance(cfg_obj, (dict, list)):
                    cfg_scrubbed, cfg_changed = _scrub_json_value(
                        cfg_obj, withdraw_purge_ids, sensitive_literals,
                        protect_keys=_CONFIG_PROTECT_KEYS, config_mode=True)
                    if cfg_changed:
                        new_cfg = json.dumps(
                            cfg_scrubbed, ensure_ascii=False, sort_keys=True)
                elif raw_cfg and _raw_literal_match(
                        raw_cfg, sensitive_literals):
                    new_cfg = "{}"
                name = rep["name"] or ""
                new_name = ("[redacted]" if name and _raw_literal_match(
                    name, sensitive_literals) else name)
                if (new_content != content or new_cfg != raw_cfg):
                    project.execute(
                        "UPDATE reports SET content = ?, config = ?, "
                        "modified_at = ? WHERE item_id = ?",
                        (new_content, new_cfg, now, rep["item_id"]))
                if new_name != name:
                    project.execute(
                        "UPDATE items SET name = ? WHERE id = ?",
                        ("[redacted]", rep["item_id"]))
                if (new_content != content or new_cfg != raw_cfg
                        or new_name != name):
                    scrubbed_reports += 1
            # Materialised descendant paths may carry a scrubbed ancestor name.
            path_updates = 0
            for it in project.query(
                    "SELECT id, hierarchical_name FROM items "
                    "WHERE hierarchical_name IS NOT NULL "
                    "AND hierarchical_name != ''"):
                old_path = it["hierarchical_name"]
                if _raw_literal_match(old_path, sensitive_literals):
                    new_path = _replace_sensitive_literals(
                        old_path, sensitive_literals)
                    project.execute(
                        "UPDATE items SET hierarchical_name = ? WHERE id = ?",
                        (new_path, it["id"]))
                    path_updates += 1
            if path_updates:
                scrubbed_reports += path_updates
            if scrubbed_reports:
                counts["saved_reports_scrubbed"] = scrubbed_reports
                project.touch()
            group = getattr(project, "_audit_group", None)
            if isinstance(group, dict):
                group["forward"].clear()
                group["inverse"].clear()
                group["event_ids"].clear()
            journal_purged = 0
            journal_sanitized = 0
            for jr in project.query(
                    "SELECT id, target_id, forward, inverse FROM command_journal"):
                new_forward, changed_f = _scrub_journal_spec(
                    jr["forward"], withdraw_purge_ids, sensitive_literals)
                new_inverse, changed_i = _scrub_journal_spec(
                    jr["inverse"], withdraw_purge_ids, sensitive_literals)
                if new_forward is None or new_inverse is None:
                    project.execute(
                        "DELETE FROM command_journal WHERE id = ?", (jr["id"],))
                    journal_purged += 1
                elif changed_f or changed_i:
                    project.execute(
                        "UPDATE command_journal SET forward = ?, inverse = ? "
                        "WHERE id = ?", (new_forward, new_inverse, jr["id"]))
                    journal_sanitized += 1
                    journal_purged += 1
            counts["command_journal_purged"] = journal_purged
            counts["command_journal_sanitized"] = journal_sanitized
            redacted, chain_ok = _redact_audit_events(
                project, withdraw_purge_ids, sensitive_literals,
                withdrawn_values=withdrawn_values)
            counts["audit_events_redacted"] = redacted
            counts["audit_chain_valid_after_purge"] = 1 if chain_ok else 0
        for consent in consent_rows.values():
            project.execute(
                "DELETE FROM consent_records WHERE id = ?", (consent["id"],))
            project.execute(
                "DELETE FROM consent_source_history WHERE consent_id = ?",
                (consent["id"],))
            plans.append({
                "id": new_id(), "consent_id": consent["id"],
                "participant_code": consent["participant_code"],
                "source_ids": [], "scope": "consent",
            })

    if redact_residual and sensitive_literals:
        _redact_residual_stores(project, sensitive_literals, counts, now)
    from . import privacy as privacy_svc
    residual = privacy_svc.residual_pii(project, sensitive_literals)
    counts["residual_pii_findings"] = residual["total"]
    project.touch()
    if not plans:
        plans.append({
            "id": new_id(), "consent_id": "", "participant_code": "",
            "source_ids": [], "scope": "source",
        })
    tombstone_ids: list[str] = []
    # Assign the full batch counts to the primary/first tombstone; secondary
    # tombstones from a shared-source batch get a compact summary.
    for index, plan in enumerate(plans):
        payload = counts if index == 0 else {
            "sources": len(plan["source_ids"]),
            "shared_with_tombstone": plans[0]["id"],
        }
        project.execute(
            """INSERT INTO consent_tombstones
               (id, consent_id, participant_code, source_ids, reason,
                removed_counts, method, vacuumed, maintenance_error, purged_at,
                purge_scope, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (plan["id"], plan["consent_id"], plan["participant_code"],
             json.dumps(plan["source_ids"], ensure_ascii=False), reason,
             json.dumps(payload, ensure_ascii=False, sort_keys=True),
             "secure_delete+vacuum", 0, "", now, plan["scope"], now))
        tombstone_ids.append(plan["id"])
    primary_tombstone_id = tombstone_ids[0] if tombstone_ids else None
    primary_plan = plans[0] if plans else None
    audit_svc.record_event(
        project, "privacy.consent_withdrawn", detail={
            "tombstone_id": primary_tombstone_id,
            "tombstone_ids": tombstone_ids,
            "participant_code": primary_plan["participant_code"] if primary_plan else "",
            "purge_scope": primary_plan["scope"] if primary_plan else "source",
            "sources_removed": counts["sources"],
            "full_withdrawal": bool(primary_plan and primary_plan["scope"] == "consent"),
            "vacuumed": False,
            "audit_events_redacted": counts.get("audit_events_redacted", 0),
            "residual_pii_findings": residual["total"],
            "residual_pii_containers": residual["containers"],
        }, user_id=user_id)
    return {
        "counts": counts,
        "residual_pii": residual,
        "tombstone_ids": list(tombstone_ids),
        "primary_tombstone_id": primary_tombstone_id,
        "purged_source_ids": purged_source_ids,
        "historical_source_ids": sorted(historical_sources),
        "has_material": has_material,
    }


def _reload_tombstones(project: Project, ids: list[str]) -> dict[str, dict[str, Any]]:
    from .privacy import _tombstone_dict

    if not ids:
        return {}
    ph = _ph(ids)
    return {r["id"]: _tombstone_dict(r) for r in project.query(
        f"SELECT * FROM consent_tombstones WHERE id IN ({ph})", ids)}


def _stamp_privacy_changed(project: Project) -> None:
    """Persist the withdrawal cutoff just after the purge commits.

    Recording the timestamp post-commit ensures any draft begun before the
    purge transaction became visible is strictly older than the cutoff.
    """
    with project.transaction():
        settings = project.settings()
        if not settings.get("privacy_cutoff_pending"):
            return
        settings["privacy_changed_at"] = datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ")
        settings["privacy_cutoff_pending"] = False
        project.execute(
            "UPDATE project SET settings = ?, modified_at = ?",
            (json.dumps(settings), utcnow()))
        project.touch()


def withdraw_consent(
    project: Project, consent_id: str, *,
    source_ids: list[str] | None = None,
    reason: str = "",
    user_id: str | None = None,
    purge_unlinked_memos: bool = False,
    redact_residual: bool = False,
    expected_source_ids: list[str] | None = None,
    expected_case_ids: list[str] | None = None,
) -> dict[str, Any]:
    from . import privacy as privacy_svc

    if project.readonly:
        raise PermissionError("project is opened read-only")
    user_id = privacy_svc._validate_user_id(project, user_id)
    reason_text = privacy_svc._clean_text(reason, "reason", max_len=1000)
    if source_ids is not None:
        if not isinstance(source_ids, list) or not source_ids or any(
                not isinstance(v, str) or not v.strip() for v in source_ids):
            raise ValueError("source_ids must be a non-empty list of strings")
        requested_ids: list[str] | None = list(dict.fromkeys(source_ids))
    else:
        requested_ids = None

    project.execute("PRAGMA secure_delete = ON")
    with project.transaction():
        consent = privacy_svc._require_consent_row(project, consent_id)
        linked = [r["source_id"] for r in project.query(
            "SELECT source_id FROM source_consents WHERE consent_id = ? "
            "ORDER BY source_id", (consent_id,))]
        if expected_source_ids is not None and sorted(
                set(expected_source_ids)) != sorted(linked):
            raise ConflictError(
                "consent links changed; reload before withdrawing")
        if expected_case_ids is not None:
            linked_cases = sorted(
                r["case_id"] for r in project.query(
                    "SELECT case_id FROM consent_cases WHERE consent_id = ? "
                    "ORDER BY case_id", (consent_id,)))
            if sorted(set(expected_case_ids)) != linked_cases:
                raise ConflictError(
                    "consent links changed; reload before withdrawing")
        if requested_ids is not None:
            unknown = [s for s in requested_ids if s not in linked]
            if unknown:
                raise ValueError(
                    "source(s) are not linked to this consent: " + ", ".join(unknown))
            requested = requested_ids
        else:
            requested = list(linked)
        info = _purge_locked(
            project, requested, reason=reason_text, user_id=user_id,
            primary_consent=consent, historical_consent_id=consent_id,
            include_historical=requested_ids is None,
            purge_unlinked_memos=bool(purge_unlinked_memos),
            redact_residual=bool(redact_residual),
            purge_consent_cases=requested_ids is None)
        project.after_commit(_stamp_privacy_changed)
        tombstone_ids = list(info["tombstone_ids"])
        if tombstone_ids:
            snapshot = list(tombstone_ids)
            project.after_commit(lambda p, ids=snapshot: _secure_vacuum(p, ids))

    tombstones = _reload_tombstones(project, tombstone_ids)
    primary_id = info["primary_tombstone_id"] or tombstone_ids[0]
    primary = tombstones[primary_id]
    return {
        "tombstone": primary,
        "tombstone_id": primary["id"],
        "tombstone_ids": list(tombstone_ids),
        "consent_id": consent_id,
        "participant_code": primary["participant_code"],
        "source_ids": list(primary["source_ids"]),
        "purged_source_ids": list(info["purged_source_ids"]),
        "historical_source_ids": list(info["historical_source_ids"]),
        "full_withdrawal": primary["purge_scope"] == "consent",
        "purge_scope": primary["purge_scope"],
        "counts": dict(info["counts"]),
        "residual_pii": info.get("residual_pii") or {},
        "vacuumed": bool(primary["vacuumed"]),
        "maintenance_error": primary["maintenance_error"],
        "secure_delete": True,
        "backup_note": _BACKUP_NOTE,
    }


def withdraw_sources(
    project: Project, source_ids: list[str], *,
    reason: str = "",
    user_id: str | None = None,
    purge_unlinked_memos: bool = False,
    redact_residual: bool = False,
) -> list[dict[str, Any]]:
    from . import privacy as privacy_svc

    if project.readonly:
        raise PermissionError("project is opened read-only")
    user_id = privacy_svc._validate_user_id(project, user_id)
    reason_text = privacy_svc._clean_text(reason, "reason", max_len=1000)
    if not isinstance(source_ids, list) or not source_ids or any(
            not isinstance(v, str) or not v.strip() for v in source_ids):
        raise ValueError("source_ids must be a non-empty list of strings")
    requested = list(dict.fromkeys(source_ids))
    project.execute("PRAGMA secure_delete = ON")
    with project.transaction():
        for sid in requested:
            row = project.query_one("SELECT type FROM items WHERE id = ?", (sid,))
            if row is None:
                raise KeyError(f"source not found: {sid}")
            if row["type"] != "source":
                raise ValueError(f"item is not a source: {sid}")
        info = _purge_locked(
            project, requested, reason=reason_text, user_id=user_id,
            primary_consent=None, historical_consent_id=None,
            include_historical=False,
            purge_unlinked_memos=bool(purge_unlinked_memos),
            redact_residual=bool(redact_residual))
        project.after_commit(_stamp_privacy_changed)
        tombstone_ids = list(info["tombstone_ids"])
        if tombstone_ids:
            snapshot = list(tombstone_ids)
            project.after_commit(lambda p, ids=snapshot: _secure_vacuum(p, ids))

    tombstones = _reload_tombstones(project, tombstone_ids)
    results: list[dict[str, Any]] = []
    for tid in tombstone_ids:
        t = tombstones[tid]
        results.append({
            "tombstone": t,
            "tombstone_id": t["id"],
            "tombstone_ids": [t["id"]],
            "consent_id": t["consent_id"],
            "participant_code": t["participant_code"],
            "source_ids": list(t["source_ids"]),
            "full_withdrawal": t["purge_scope"] == "consent",
            "purge_scope": t["purge_scope"],
            "counts": dict(t["removed_counts"]),
            "batch_counts": dict(info["counts"]),
            "residual_pii": info.get("residual_pii") or {},
            "vacuumed": bool(t["vacuumed"]),
            "maintenance_error": t["maintenance_error"],
            "secure_delete": True,
            "backup_note": _BACKUP_NOTE,
        })
    return results
