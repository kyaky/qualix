"""Query evaluation: coding queries, matrix coding, crosstabs, coding comparison.

Semantics follow the reference desktop QDA project model:
* coding references are half-open coordinate ranges grouped by
  ``(source, region, reference type, start_y, start_z)``;
* ``AND`` intersects compatible ranges and returns the overlapping pieces;
* ``OR`` unions; ``NOT`` subtracts from a neighbouring positive operand;
* ``NEAR`` keeps first-operand ranges within *distance* characters of the
  second; ``PRECEDING`` keeps first-operand ranges before the second;
  ``SURROUNDING`` keeps first-operand ranges that contain the second;
* matrix cells are the merged intersection of the row's and column's
  reference sets; an attribute-value operand resolves to the references
  coded at the classified items (cases/files) holding that value.
"""

from __future__ import annotations

from typing import Any

from ..constants import ItemType
from ..db import Project
from ..text import merge_spans
from . import cases as cases_svc
from . import items as items_svc
from . import sources as sources_svc


def _kv(row: Any) -> tuple[str, str, str, str, str]:
    return (
        str(row["source_id"]),
        str(row["region_id"] or ""),
        str(row["ref_type"] or "coding"),
        "" if row["start_y"] is None else str(row["start_y"]),
        "" if row["start_z"] is None else str(row["start_z"]),
    )


# -- interval helpers -----------------------------------------------------

def _merge_spans_pairs(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    return merge_spans(spans)


def _intersect(a: list[tuple[int, int]], b: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for s, e in sorted(a):
        for bs, be in sorted(b):
            lo, hi = max(s, bs), min(e, be)
            if lo < hi:
                out.append((lo, hi))
    return merge_spans(out)


def _union(a: list[tuple[int, int]], b: list[tuple[int, int]]) -> list[tuple[int, int]]:
    return merge_spans(a + b)


def _subtract(a: list[tuple[int, int]], b: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    b = merge_spans(b)
    for s, e in merge_spans(a):
        cur = s
        for bs, be in b:
            if be <= cur:
                continue
            if bs >= e:
                break
            if bs > cur:
                out.append((cur, bs))
            cur = max(cur, be)
            if cur >= e:
                break
        if cur < e:
            out.append((cur, e))
    return out


def _near(a: list[tuple[int, int]], b: list[tuple[int, int]], distance: int,
          *, within: bool = False) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for s, e in a:
        for bs, be in b:
            gap = max(bs - e, s - be, 0)
            if gap <= distance:
                out.append((min(s, bs), max(e, be)) if within else (s, e))
    return merge_spans(out)


def _preceding(a: list[tuple[int, int]], b: list[tuple[int, int]],
               distance: int | None = None) -> list[tuple[int, int]]:
    out = []
    for s, e in a:
        for bs, be in b:
            if e <= bs and (distance is None or bs - e <= distance):
                out.append((s, e))
                break
    return merge_spans(out)


def _surrounding(a: list[tuple[int, int]], b: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out = []
    for s, e in a:
        for bs, be in b:
            if s <= bs and be <= e:
                out.append((s, e))
                break
    return merge_spans(out)


# -- coding query ---------------------------------------------------------

def _ref_rows_for_codes(project: Project, code_ids: list[str]) -> list[Any]:
    if not code_ids:
        return []
    ph = ",".join("?" for _ in code_ids)
    return project.query(
        f"""SELECT code_id, source_id, region_id, ref_type, start_y, start_z,
                   start_x, length_x, length_y
            FROM coding_references WHERE code_id IN ({ph})""", code_ids)


def _ref_rows_to_map(rows) -> dict[tuple[str, str, str, str, str], list[tuple[int, int]]]:
    out: dict[tuple[str, str, str, str, str], list[tuple[int, int]]] = {}
    for r in rows:
        key = _kv(r)
        out.setdefault(key, []).append((int(r["start_x"]), int(r["start_x"]) + int(r["length_x"])))
    return {k: merge_spans(v) for k, v in out.items()}


def _code_spans(project: Project, code_id: str, include_children: bool
                ) -> dict[tuple[str, str, str, str, str], list[tuple[int, int]]]:
    item = items_svc.get(project, code_id)
    if (item is not None and item.get("type") == ItemType.CODE
            and (item.get("code_role") or "theme") == "category"
            and not include_children):
        raise ValueError(
            f"“{item['name']}” is a category; query its subcodes with "
            "include_children=true.")
    ids = [code_id]
    if include_children:
        ids = [i for i in items_svc.subtree_ids(project, code_id)
               if (items_svc.get(project, i) or {}).get("type") == ItemType.CODE]
    return _ref_rows_to_map(_ref_rows_for_codes(project, ids))


def _combine_maps(maps: list[dict], op: str, node: dict[str, Any]) -> dict:
    if op == "OR":
        result: dict = {}
        for part in maps:
            for k, v in part.items():
                result[k] = _union(result.get(k, []), v)
        return result
    if op == "AND":
        keys = set(maps[0])
        for p in maps[1:]:
            keys &= set(p)
        result = {}
        for k in keys:
            spans = maps[0][k]
            for p in maps[1:]:
                spans = _intersect(spans, p[k])
            if spans:
                result[k] = spans
        return result
    if op == "ANDNOT":
        a = maps[0]
        b: dict = {}
        for part in maps[1:]:
            for k, spans in part.items():
                b[k] = _union(b.get(k, []), spans)
        result = {}
        for k, spans in a.items():
            got = _subtract(spans, b.get(k, []))
            if got:
                result[k] = got
        return result
    if op == "NEAR":
        distance = int(node.get("distance", 100))
        within = bool(node.get("within", False))
        keys = set(maps[0])
        for p in maps[1:]:
            keys &= set(p)
        result = {}
        for k in keys:
            spans = maps[0][k]
            for p in maps[1:]:
                spans = _near(spans, p[k], distance, within=within)
            if spans:
                result[k] = spans
        return result
    if op == "PRECEDING":
        distance = node.get("distance")
        distance = int(distance) if distance is not None else None
        keys = set(maps[0])
        for p in maps[1:]:
            keys &= set(p)
        result = {}
        for k in keys:
            spans = maps[0][k]
            for p in maps[1:]:
                spans = _preceding(spans, p[k], distance)
            if spans:
                result[k] = spans
        return result
    if op == "SURROUNDING":
        keys = set(maps[0])
        for p in maps[1:]:
            keys &= set(p)
        result = {}
        for k in keys:
            spans = maps[0][k]
            for p in maps[1:]:
                spans = _surrounding(spans, p[k])
            if spans:
                result[k] = spans
        return result
    raise ValueError(f"unknown operator: {op}")


def _complement_map(spans: dict, universe: dict) -> dict:
    out: dict = {}
    for key, full in universe.items():
        remaining = _subtract(full, spans.get(key, []))
        if remaining:
            out[key] = remaining
    return out


def _contains_not(node: dict[str, Any]) -> bool:
    op = (node.get("op") or "").upper()
    if op == "NOT":
        return True
    return any(_contains_not(c) for c in node.get("children", [])
               if isinstance(c, dict))


def _collect_positive_atoms(node: dict[str, Any], negated: bool = False,
                            out: list[dict[str, Any]] | None = None
                            ) -> list[dict[str, Any]]:
    if out is None:
        out = []
    op = (node.get("op") or "").upper()
    if op == "NOT":
        children = node.get("children") or []
        if children and isinstance(children[0], dict):
            _collect_positive_atoms(children[0], not negated, out)
        return out
    children = node.get("children") or []
    if children:
        for child in children:
            if isinstance(child, dict):
                _collect_positive_atoms(child, negated, out)
        return out
    if not negated:
        out.append(node)
    return out


def _universe_for(project: Project, nodes: list[dict[str, Any]]) -> dict:
    """Full-text ranges for keys touched by positive operands (NOT universe)."""
    positive_maps: list[dict] = []
    keys: set[tuple[str, str, str, str, str]] = set()
    for node in nodes:
        part = _eval_criteria(project, node, {})
        positive_maps.append(part)
        keys.update(part.keys())
    lengths: dict[tuple[str, str], int] = {}
    universe: dict = {}
    for key in sorted(keys):
        source_id, region_id = key[0], key[1]
        cache_key = (source_id, region_id)
        if cache_key not in lengths:
            if region_id:
                region = sources_svc.get_region(project, region_id)
                text = (region or {}).get("text") or ""
            else:
                text = sources_svc.get_text(project, source_id)
            lengths[cache_key] = len(text or "")
        if lengths[cache_key] > 0:
            universe[key] = [(0, lengths[cache_key])]
        else:
            # Coordinate-only media/transcripts have no character text: use
            # the union of positive spans as the complement domain so double
            # negation still round-trips those references.
            spans: list[tuple[int, int]] = []
            for part in positive_maps:
                spans.extend(part.get(key, []))
            if spans:
                universe[key] = merge_spans(spans)
    return universe


def _eval_criteria(project: Project, node: dict[str, Any],
                   universe: dict | None = None) -> dict:
    if universe is None:
        universe = {}
    op = (node.get("op") or "").upper()
    if not op:
        if "code_id" in node:
            return _code_spans(project, node["code_id"],
                               bool(node.get("include_children", True)))
        if "codes" in node:
            result: dict = {}
            include_children = bool(node.get("include_children", True))
            for cid in node["codes"]:
                part = _code_spans(project, cid, include_children)
                for k, v in part.items():
                    result[k] = _union(result.get(k, []), v)
            return result
        raise ValueError("criteria node needs 'code_id', 'codes' or 'op'")
    children = node.get("children") or []
    if not children:
        return {}
    if op == "NOT":
        child = children[0]
        part = _eval_criteria(project, child, universe) if isinstance(child, dict) else {}
        return _complement_map(part, universe)
    parts = [_eval_criteria(project, c, universe) for c in children]
    return _combine_maps(parts, op, node)


def _expand_andnot(node: dict[str, Any]) -> dict[str, Any]:
    """Rewrite AND[...] containing NOT[...] children into ANDNOT, recursively."""
    op = (node.get("op") or "").upper()
    has_children = isinstance(node.get("children"), list)
    children = [_expand_andnot(c) for c in node.get("children", [])] if has_children else []
    if op != "AND":
        if has_children:
            return {**node, "children": children}
        return node
    nots = [c for c in children if (c.get("op") or "").upper() == "NOT"]
    if nots:
        rest = [c for c in children if c not in nots]
        neg = [c["children"][0] for c in nots if c.get("children")]
        positive = rest[0] if len(rest) == 1 else {"op": "AND", "children": rest}
        return {"op": "ANDNOT", "children": [positive, {"op": "OR", "children": neg}]}
    return {"op": "AND", "children": children}


def coding_query(
    project: Project,
    criteria: dict[str, Any],
    *,
    scope_ids: list[str] | None = None,
    include_text: bool = True,
) -> dict[str, Any]:
    """Evaluate a coding query criteria tree and return matching segments."""
    universe = ({}
                if not _contains_not(criteria)
                else _universe_for(project, _collect_positive_atoms(criteria)))
    spans_by_key = _eval_criteria(project, criteria, universe)
    scope_sources: set[str] | None = None
    if scope_ids:
        scope_sources = set(sources_for_scope(project, scope_ids))

    # Collect spans from each compatibility group; spans are already merged
    # within a group, so different rows/columns of a dataset are not collapsed
    # into one range.  Exact duplicates are removed for display.
    grouped: dict[tuple[str, str], list[tuple[str, str, str, int, int]]] = {}
    for key, spans in spans_by_key.items():
        source_id, region_id = key[0], key[1]
        if scope_sources is not None and source_id not in scope_sources:
            continue
        target = grouped.setdefault((source_id, region_id), [])
        for s, e in spans:
            target.append((key[2], key[3], key[4], s, e))

    results: list[dict[str, Any]] = []
    total = 0
    for (source_id, region_id), entries in sorted(grouped.items()):
        # Deduplicate identical (compatibility key, span) results only; two
        # dataset rows with the same character range remain separate hits.
        entries = sorted(set(entries), key=lambda t: (t[3], t[4], t[0], t[1], t[2]))
        if not entries:
            continue
        src_item = items_svc.require(project, source_id)
        if region_id:
            region = sources_svc.get_region(project, region_id)
            text = (region or {}).get("text") or ""
        else:
            text = sources_svc.get_text(project, source_id)
        segs = []
        for _rt, _y, _z, s, e in entries:
            seg: dict[str, Any] = {"start": s, "length": e - s}
            if include_text:
                seg["text"] = text[s:e]
            segs.append(seg)
        total += len(segs)
        results.append({
            "source_id": source_id,
            "source_name": src_item["hierarchical_name"],
            "region_id": region_id or None,
            "segments": segs,
        })
    return {"sources": results, "total_segments": total,
            "source_count": len({r["source_id"] for r in results})}


# -- scope helpers --------------------------------------------------------

def sources_for_scope(project: Project, scope_ids: list[str] | None) -> list[str]:
    """All source ids inside scope items (folders, codes' coded sources, cases)."""
    if not scope_ids:
        return [r["item_id"] for r in project.query(
            """SELECT s.item_id FROM sources s JOIN items i ON i.id = s.item_id
               WHERE i.type = 'source'""")]
    found: list[str] = []
    seen: set[str] = set()

    def add(sid: str) -> None:
        if sid not in seen:
            seen.add(sid)
            found.append(sid)

    for sid in scope_ids:
        item = items_svc.get(project, sid)
        if item is None:
            continue
        if item["type"] == "code":
            code_ids = [i for i in items_svc.subtree_ids(project, sid)
                        if (items_svc.get(project, i) or {}).get("type")
                        == ItemType.CODE]
            if code_ids:
                ph = ",".join("?" for _ in code_ids)
                for row in project.query(
                        f"""SELECT DISTINCT r.source_id FROM coding_references r
                            JOIN sources s ON s.item_id = r.source_id
                            WHERE r.code_id IN ({ph}) ORDER BY r.source_id""",
                        code_ids):
                    add(row["source_id"])
            continue
        if item["type"] == "set":
            from . import sets as sets_svc
            queue = list(sets_svc.member_ids(project, sid))
            seen_sets = {sid}
            while queue:
                mid = queue.pop(0)
                sub_item = items_svc.get(project, mid)
                if sub_item is None:
                    continue
                if sub_item["type"] == "set":
                    if mid in seen_sets:
                        continue
                    seen_sets.add(mid)
                    queue.extend(sets_svc.member_ids(project, mid))
                    continue
                for sub_source in sources_for_scope(project, [mid]):
                    add(sub_source)
            continue
        if item["type"] == "case":
            # Explicit case links override legacy parent/relationship bindings,
            # so resolve the case through the canonical attachment map rather
            # than blindly including every source nested beneath it.
            mapping = cases_svc.attachment_map(project, [sid])[sid]
            for linked in mapping.get("sources") or []:
                if project.scalar("SELECT 1 FROM sources WHERE item_id = ?",
                                  (linked,)):
                    add(linked)
            continue
        ds_row = project.query_one(
            "SELECT layout FROM datasets WHERE source_id = ?", (sid,))
        if ds_row is not None and ds_row["layout"] == "per_response":
            # Dataset scope covers the generated response sources, not the
            # metadata-only anchor summary.
            for row in project.query(
                    "SELECT source_id FROM dataset_rows WHERE dataset_id = ? "
                    "AND source_id IS NOT NULL ORDER BY row_index", (sid,)):
                add(row["source_id"])
            continue
        subtree_has_case = False
        for iid in items_svc.subtree_ids(project, sid):
            sub_row = items_svc.get(project, iid)
            if sub_row is not None and sub_row["type"] == "case":
                subtree_has_case = True
            if project.scalar("SELECT 1 FROM sources WHERE item_id = ?", (iid,)):
                add(iid)
        if subtree_has_case:
            # A folder containing cases must include sources attached through
            # explicit links, legacy relationships and direct case refs.
            case_ids = [iid for iid in items_svc.subtree_ids(project, sid)
                        if (items_svc.get(project, iid) or {}).get("type") == "case"]
            for linked in _linked_sources_for_cases(
                    project, case_ids, include_case_refs=True):
                if project.scalar("SELECT 1 FROM sources WHERE item_id = ?",
                                  (linked,)):
                    add(linked)
    return found


# -- matrix coding --------------------------------------------------------

def _linked_sources_for_cases(project: Project, item_ids: list[str], *,
                              include_case_refs: bool = False) -> list[str]:
    """Return source/memo ids attached to case ids via the canonical resolver.

    Explicit ``case_source_links`` override legacy parent/relationship links per
    case.  Direct case-target refs are not whole-source attachments: callers
    such as attribute_value already match those refs by their span/row key via
    ``code_id IN (case_ids)``; scope expansion can opt in to include them.
    Non-case ids are ignored (callers combine this list with subtree sources).
    """
    case_ids = [
        iid for iid in item_ids
        if (items_svc.get(project, iid) or {}).get("type") == ItemType.CASE]
    if not case_ids:
        return []
    mapping = cases_svc.attachment_map(project, case_ids)
    linked: set[str] = set()
    for entry in mapping.values():
        for attachment in entry.get("attachments") or []:
            if attachment.get("origin") == "case_ref" and not include_case_refs:
                continue
            sid = attachment.get("source_id")
            if isinstance(sid, str):
                linked.add(sid)
    return sorted(linked)


def _attachment_covers_ref(attachment: dict[str, Any],
                           ref: Any) -> bool:
    kind = attachment.get("kind")
    if kind == "whole":
        return True
    ranges = attachment.get("ranges") or []
    if kind == "span":
        keys = ref.keys() if hasattr(ref, "keys") else ()
        # A row/dataset reference never matches a text-span binding.
        if "start_y" in keys and ref["start_y"] is not None:
            return False
        r_start = int(ref["start_x"] or 0)
        r_end = r_start + int(ref["length_x"] or 0)
        ref_region = ref["region_id"] if "region_id" in keys else None
        for rng in ranges:
            rng_region = rng.get("region_id")
            if rng_region:
                if rng_region != ref_region:
                    continue
            elif ref_region is not None:
                continue
            s = int(rng.get("start") or 0)
            e = s + int(rng.get("length") or 0)
            if r_start < e and r_end > s:
                return True
        return False
    if kind == "row":
        keys = ref.keys() if hasattr(ref, "keys") else ()
        ref_region = ref["region_id"] if "region_id" in keys else None
        if ref_region is not None and attachment.get("origin") != "case_ref":
            # Region-bound evidence never matches a plain row binding.
            return False
        ry = ref["start_y"]
        rz = ref["start_z"]
        if ry is None:
            return False
        ry_int = int(ry)
        ry_end = ry_int + (int(ref["length_y"] or 0) if "length_y" in keys
                           and ref["length_y"] else 1)
        rz_int = int(rz) if rz is not None else None
        for rng in ranges:
            rng_region = rng.get("region_id")
            if rng_region is not None and ref_region != rng_region:
                continue
            if ref_region is not None and rng_region is None \
                    and attachment.get("origin") != "case_ref":
                continue
            sy = int(rng.get("start_y") or 0)
            ly = int(rng.get("length_y") or 0)
            if not (sy < ry_end and ry_int < sy + ly):
                continue
            sz = rng.get("start_z")
            lz = rng.get("length_z")
            if sz is None or lz is None:
                return True
            if rz_int is None:
                # A row-only reference covers every column of the row.
                return True
            if int(sz) <= rz_int < int(sz) + int(lz):
                return True
        return False
    return True


def _clip_ref_rows_by_attachments(ref: Any,
                                  attachments: list[dict[str, Any]]) -> list[Any]:
    """Return ref row(s) clipped to the union of explicit case bindings.

    Span bindings must not broaden a reference to its full interval: a code
    ref crossing the case span contributes only the overlapping piece, so an
    unrelated long reference cannot bridge a disjoint code ref into a cell.
    Whole bindings keep the reference unchanged; row bindings match by
    dataset row/column coordinates.
    """
    if any(a.get("kind") == "whole" for a in attachments):
        return [ref]
    out: list[Any] = []
    span_intervals: list[tuple[int, int]] = []
    keys = ref.keys() if hasattr(ref, "keys") else ()
    ref_region = ref["region_id"] if "region_id" in keys else None
    ref_is_row = "start_y" in keys and ref["start_y"] is not None
    for att in attachments:
        if att.get("kind") == "span" and not ref_is_row:
            for rng in att.get("ranges") or []:
                rng_region = rng.get("region_id")
                if rng_region:
                    if rng_region != ref_region:
                        continue
                elif ref_region is not None:
                    continue
                s = int(rng.get("start") or 0)
                e = s + int(rng.get("length") or 0)
                if e > s:
                    span_intervals.append((s, e))
        elif att.get("kind") == "row":
            if _attachment_covers_ref(att, ref):
                out.append(ref)
    if span_intervals:
        r_start = int(ref["start_x"] or 0)
        r_end = r_start + int(ref["length_x"] or 0)
        for lo, hi in _intersect([(r_start, r_end)], span_intervals):
            row = dict(ref)
            row["start_x"] = lo
            row["length_x"] = hi - lo
            out.append(row)
    return out


def _scope_clip_ref(ref: Any,
                    restriction: dict[str, Any] | None) -> list[Any]:
    """Clip one reference row to the scoped case attachment ranges."""
    if restriction is None:
        return [ref]
    sid = str(ref["source_id"])
    if sid in restriction.get("unrestricted_sources", set()):
        return [ref]
    atts = [a for a in restriction.get("attachments") or []
            if a.get("source_id") == sid]
    if not atts:
        return [ref]
    return _clip_ref_rows_by_attachments(ref, atts)


def _resolve_operand(project: Project, desc: dict[str, Any],
                     hidden_item_ids: set[str] | None = None,
                     ref_filter: Any = None,
                     restriction: dict[str, Any] | None = None) -> dict:
    """Turn a row/column descriptor into a reference map (see module docstring)."""
    hidden = hidden_item_ids or set()
    kind = desc.get("kind", "code")
    if kind == "code":
        ids = desc.get("ids")
        # Matrix coding resolves a theme code row to its own references
        # (aggregate expansion is opt-in here via include_children).  A
        # category node is never directly codable, so it always expands to its
        # subtree, and category ids in a multi-code descriptor expand too.
        include_children = bool(desc.get("include_children", False))
        if desc.get("id"):
            item = items_svc.get(project, desc["id"])
            is_category = (item is not None
                           and item.get("type") == ItemType.CODE
                           and (item.get("code_role") or "theme") == "category")
            if is_category:
                include_children = True
            if include_children:
                # Expanded code operands resolve to codable descendants;
                # nested cases/case-target refs are not part of the code.
                ids = [t for t in items_svc.subtree_ids(project, desc["id"])
                       if (items_svc.get(project, t) or {}).get("type")
                       == ItemType.CODE]
            else:
                ids = [desc["id"]]
        expanded: list[str] = []
        seen_ids: set[str] = set()
        for i in (ids or []):
            item = items_svc.get(project, i)
            is_cat = (item is not None and item.get("type") == ItemType.CODE
                      and (item.get("code_role") or "theme") == "category")
            if is_cat or (include_children and item is not None
                          and item.get("type") == ItemType.CODE):
                targets = [t for t in items_svc.subtree_ids(project, i)
                           if (items_svc.get(project, t) or {}).get("type")
                           == ItemType.CODE]
            else:
                targets = [i]
            for tid in targets:
                if tid not in seen_ids:
                    seen_ids.add(tid)
                    expanded.append(tid)
        ids = [i for i in expanded
               if i not in hidden
               and (items_svc.get(project, i) or {}).get("type") in (ItemType.CODE, ItemType.CASE)]
        ref_rows = _ref_rows_for_codes(project, ids)
        if hidden:
            ref_rows = [r for r in ref_rows
                        if r["source_id"] not in hidden
                        and r["code_id"] not in hidden]
        if ref_filter is not None:
            ref_rows = [r for r in ref_rows if ref_filter(r)]
        if restriction is not None:
            clipped: list[Any] = []
            for r in ref_rows:
                clipped.extend(_scope_clip_ref(r, restriction))
            ref_rows = clipped
        refmap = _ref_rows_to_map(ref_rows)
        return {"kind": "code", "refmap": refmap, "ids": ids,
                "allowed_code_ids": set(ids), "allowed_source_ids": set()}
    if kind in ("attribute_value", "case"):
        if kind == "case":
            raw_ids: list[str] = []
            if desc.get("id"):
                raw_ids = [desc["id"]]
            else:
                raw_ids = list(desc.get("ids") or [])
            include = bool(desc.get("include_children", True))
            expanded_cases: list[str] = []
            for cid in raw_ids:
                if include:
                    for t in items_svc.subtree_ids(project, cid):
                        it = items_svc.get(project, t)
                        if (it is not None and it.get("type") == ItemType.CASE
                                and t not in expanded_cases):
                            expanded_cases.append(t)
                else:
                    it = items_svc.get(project, cid)
                    if (it is not None and it.get("type") == ItemType.CASE
                            and cid not in expanded_cases):
                        expanded_cases.append(cid)
            object_ids = [c for c in expanded_cases if c not in hidden]
        else:
            object_ids = _matching_object_ids(project, desc, hidden)
        if restriction is not None:
            object_ids = [oid for oid in object_ids
                          if cases_svc.object_in_scope(project, oid, restriction)]
        refmap: dict = {}
        linked_sources: list[str] = []
        if object_ids:
            # Cases have no code ids of their own in native projects: a case
            # groups source material through explicit links, legacy hierarchy/
            # relationship links or direct case-target refs.  Include refs in
            # those linked sources so code x case-attribute matrices count them
            # (instead of silently returning zero).  Explicit span/row links
            # restrict which refs in a linked source belong to the case.
            linked_sources = _linked_sources_for_cases(
                project, object_ids, include_case_refs=True)
            case_object_ids = [
                oid for oid in object_ids
                if (items_svc.get(project, oid) or {}).get("type") == ItemType.CASE]
            attachments_by_source: dict[str, list[dict[str, Any]]] = {}
            if case_object_ids:
                mapping = cases_svc.attachment_map(project, case_object_ids)
                for entry in mapping.values():
                    for attachment in entry.get("attachments") or []:
                        sid = attachment.get("source_id")
                        if isinstance(sid, str):
                            attachments_by_source.setdefault(sid, []).append(attachment)
            query_ids = list(dict.fromkeys([*object_ids, *linked_sources]))
            ph = ",".join("?" for _ in query_ids)
            rows = project.query(
                f"""SELECT code_id, source_id, region_id, ref_type, start_y,
                           start_z, start_x, length_x, length_y
                    FROM coding_references
                    WHERE code_id IN ({ph})
                       OR source_id IN ({ph})""",
                query_ids + query_ids)
            if hidden:
                rows = [r for r in rows
                        if r["code_id"] not in hidden
                        and r["source_id"] not in hidden]
            direct_objects = set(object_ids)
            filtered_rows = []
            for r in rows:
                sid = r["source_id"]
                # Direct case-target refs (code_id = case) are part of the
                # object's own content union; explicit source span links must
                # not suppress them.
                if r["code_id"] in direct_objects:
                    filtered_rows.append(r)
                elif sid in linked_sources and sid not in direct_objects:
                    attachments = attachments_by_source.get(sid) or []
                    if not attachments:
                        continue
                    filtered_rows.extend(
                        _clip_ref_rows_by_attachments(r, attachments))
                else:
                    filtered_rows.append(r)
            if ref_filter is not None:
                filtered_rows = [r for r in filtered_rows if ref_filter(r)]
            if restriction is not None:
                clipped_rows: list[Any] = []
                for r in filtered_rows:
                    clipped_rows.extend(_scope_clip_ref(r, restriction))
                filtered_rows = clipped_rows
            refmap = _ref_rows_to_map(filtered_rows)
        return {"kind": kind, "refmap": refmap, "ids": object_ids,
                "allowed_code_ids": set(object_ids),
                "allowed_source_ids": set(object_ids) | set(linked_sources)}
    if kind in ("source", "sources"):
        raw_sources: list[str] = []
        if desc.get("id"):
            raw_sources = [desc["id"]]
        else:
            raw_sources = list(desc.get("ids") or [])
        source_ids: list[str] = []
        for sid in raw_sources:
            if desc.get("include_folders"):
                for x in sources_for_scope(project, [sid]):
                    if x not in source_ids:
                        source_ids.append(x)
            elif sid not in source_ids:
                source_ids.append(sid)
        source_ids = [x for x in source_ids if x not in hidden]
        refmap = {}
        for sid in source_ids:
            text = sources_svc.get_text(project, sid) or ""
            if len(text) > 0:
                refmap[(sid, "", "coding", "", "")] = [(0, len(text))]
            else:
                rows = project.query(
                    "SELECT region_id, start_x, length_x FROM coding_references "
                    "WHERE source_id = ?", (sid,))
                spans: list[tuple[int, int]] = []
                for r in rows:
                    sx = int(r["start_x"] or 0)
                    lx = int(r["length_x"] or 0)
                    if lx > 0:
                        spans.append((sx, sx + lx))
                if spans:
                    refmap[(sid, "", "coding", "", "")] = _merge_spans_pairs(spans)
        return {"kind": "source", "refmap": refmap, "ids": source_ids,
                "allowed_code_ids": set(),
                "allowed_source_ids": set(source_ids)}
    if kind == "items":
        raw_ids = [i for i in desc.get("ids", []) if i not in hidden]
        kept_ids: list[str] = []
        all_rows: list[Any] = []
        for iid in raw_ids:
            item = items_svc.get(project, iid)
            if item is None:
                continue
            itype = item.get("type")
            if itype == ItemType.CODE:
                # A code item descriptor resolves its own coding references
                # (scoped/clipped below), never filtered out as a non-source.
                kept_ids.append(iid)
                all_rows.extend(project.query(
                    """SELECT code_id, source_id, region_id, ref_type, start_y,
                              start_z, start_x, length_x, length_y
                       FROM coding_references WHERE code_id = ?""", (iid,)))
            elif itype in (ItemType.SOURCE, "memo"):
                if restriction is not None and not cases_svc.object_in_scope(
                        project, iid, restriction):
                    continue
                kept_ids.append(iid)
                all_rows.extend(project.query(
                    """SELECT code_id, source_id, region_id, ref_type, start_y,
                              start_z, start_x, length_x, length_y
                       FROM coding_references WHERE source_id = ?""", (iid,)))
            elif itype == ItemType.CASE:
                if restriction is not None and not cases_svc.object_in_scope(
                        project, iid, restriction):
                    continue
                kept_ids.append(iid)
                mapping = cases_svc.attachment_map(project, [iid])[iid]
                atts = mapping.get("attachments") or []
                linked = sorted({a.get("source_id") for a in atts
                                 if isinstance(a.get("source_id"), str)})
                case_rows: list[Any] = []
                if linked:
                    ph_i = ",".join("?" for _ in linked)
                    case_rows = [dict(r) for r in project.query(
                        f"""SELECT code_id, source_id, region_id, ref_type,
                                   start_y, start_z, start_x, length_x, length_y
                            FROM coding_references
                            WHERE source_id IN ({ph_i}) OR code_id = ?""",
                        [*linked, iid])]
                else:
                    case_rows = [dict(r) for r in project.query(
                        """SELECT code_id, source_id, region_id, ref_type,
                                  start_y, start_z, start_x, length_x, length_y
                           FROM coding_references WHERE code_id = ?""", (iid,))]
                for r in case_rows:
                    if r["code_id"] == iid:
                        all_rows.append(r)
                        continue
                    src_atts = [a for a in atts
                                if a.get("source_id") == r["source_id"]]
                    if not src_atts:
                        continue
                    all_rows.extend(
                        _clip_ref_rows_by_attachments(r, src_atts))
            else:
                kept_ids.append(iid)
                all_rows.extend(project.query(
                    """SELECT code_id, source_id, region_id, ref_type, start_y,
                              start_z, start_x, length_x, length_y
                       FROM coding_references
                       WHERE code_id = ? OR source_id = ?""", (iid, iid)))
        rows = all_rows
        if hidden:
            rows = [r for r in rows
                    if r["code_id"] not in hidden
                    and r["source_id"] not in hidden]
        if ref_filter is not None:
            rows = [r for r in rows if ref_filter(r)]
        if restriction is not None:
            clipped_items: list[Any] = []
            for r in rows:
                clipped_items.extend(_scope_clip_ref(r, restriction))
            rows = clipped_items
        refmap = _ref_rows_to_map(rows)
        refmap_sources = {key[0] for key in refmap}
        return {"kind": "items", "refmap": refmap, "ids": kept_ids,
                "allowed_code_ids": set(kept_ids),
                "allowed_source_ids": set(kept_ids) | refmap_sources}
    raise ValueError(f"unsupported matrix descriptor kind: {kind}")


def _cell_intersection(row_map: dict, col_map: dict,
                       scope_sources: set[str] | None) -> dict:
    """Intersect two reference maps; returns counts by metric."""
    refs = 0
    sources: set[str] = set()
    chars = 0
    for key, rspans in row_map.items():
        if key not in col_map:
            continue
        if scope_sources is not None and key[0] not in scope_sources:
            continue
        inter = _intersect(rspans, col_map[key])
        if inter:
            refs += len(inter)
            chars += sum(e - s for s, e in inter)
            sources.add(key[0])
    return {"references": refs, "sources": len(sources), "characters": chars}


MATRIX_COUNTS = ("references", "sources", "characters")
MATRIX_TRANSFORMS = ("none", "row_percent", "column_percent", "table_percent",
                     "binarize", "normalize_row", "normalize_column")
_MAX_OPERANDS = 500
_OPERAND_KEYS = {
    "code": {"kind", "id", "ids", "include_children"},
    "items": {"kind", "ids"},
    "attribute_value": {"kind", "attribute_id", "value", "values",
                        "unassigned", "op"},
    "case": {"kind", "id", "ids", "include_children"},
    "source": {"kind", "id"},
    "sources": {"kind", "ids", "include_folders"},
}
_ATTR_OPS = ("=", "eq", "!=", "<>", "ne", "<", "<=", ">", ">=", "in")


def _attr_value_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _matching_object_ids(project: Project, desc: dict[str, Any],
                         hidden: set[str] | None = None) -> list[str]:
    """Items (cases/sources) whose attribute matches an attribute_value desc."""
    hidden = hidden or set()
    attr_id = desc["attribute_id"]
    rows = [dict(r) for r in project.query(
        "SELECT item_id, value_text, value_number, value_date, value_bool "
        "FROM attribute_values WHERE attribute_id = ?", (attr_id,))]
    op = desc.get("op", "=")
    op_map = {"eq": "=", "ne": "!=", "<>": "!="}
    op = op_map.get(op, op)

    from decimal import Decimal, InvalidOperation

    def _decimal(value: Any) -> Decimal | None:
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, (int, float)):
            return Decimal(str(value))
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            try:
                return Decimal(text)
            except (InvalidOperation, ValueError):
                return None
        return None

    def _eq(row: dict[str, Any], target: Any) -> bool:
        if isinstance(target, bool):
            if row.get("value_bool") is not None:
                return bool(int(row.get("value_bool") or 0)) is target
            return _attr_value_text(row.get("value_text")).casefold() \
                == _attr_value_text(target)
        if isinstance(target, (int, float)) and not isinstance(target, bool):
            if row.get("value_number") is not None:
                return _decimal(row.get("value_number")) == _decimal(target)
            dec = _decimal(row.get("value_text"))
            if dec is not None:
                return dec == _decimal(target)
            return False
        actual = row.get("value_text")
        if actual is None:
            for k in ("value_number", "value_date", "value_bool"):
                if row.get(k) is not None:
                    actual = row[k]
                    break
        return actual == target or _attr_value_text(actual) == _attr_value_text(target)

    def _cmp(row: dict[str, Any], target: Any) -> bool:
        actual = row.get("value_text")
        if actual is None:
            for k in ("value_number", "value_date", "value_bool"):
                if row.get(k) is not None:
                    actual = row[k]
                    break
        if op == "=":
            return _eq(row, target)
        if op == "!=":
            return not _eq(row, target)
        # Ordered comparisons use exact decimals when both sides are numeric
        # so large integers do not lose precision through float conversion.
        a_num = _decimal(actual)
        t_num = _decimal(target)
        if a_num is not None and t_num is not None:
            a: Any = a_num
            b: Any = t_num
        else:
            a, b = str(actual), str(target)
        if op == "<":
            return a < b
        if op == "<=":
            return a <= b
        if op == ">":
            return a > b
        if op == ">=":
            return a >= b
        return False

    if desc.get("unassigned"):
        assigned = {r["item_id"] for r in rows}
        out: list[str] = []
        cls_row = project.query_one(
            "SELECT c.subtype AS kind FROM attributes a "
            "JOIN items c ON c.id = a.classification_id WHERE a.id = ?",
            (attr_id,))
        cls_kind = (cls_row["kind"] if cls_row is not None else None) or "case"
        object_type = "case" if cls_kind == "case" else "source"
        for item_row in project.query(
                "SELECT id FROM items WHERE type = ? ORDER BY id",
                (object_type,)):
            iid = item_row["id"]
            if iid not in assigned and iid not in hidden:
                out.append(iid)
        return out
    targets = desc.get("values")
    if targets is not None:
        if op in ("!=", "<>", "ne"):
            out = [r["item_id"] for r in rows
                   if r["item_id"] not in hidden
                   and not any(_eq(r, v) for v in targets)]
        elif op in ("=", "eq", "in"):
            out = [r["item_id"] for r in rows
                   if r["item_id"] not in hidden
                   and any(_eq(r, v) for v in targets)]
        else:
            out = [r["item_id"] for r in rows
                   if r["item_id"] not in hidden
                   and any(_cmp(r, v) for v in targets)]
        return list(dict.fromkeys(out))
    target = desc.get("value")
    out = [r["item_id"] for r in rows
           if r["item_id"] not in hidden and _cmp(r, target)]
    return list(dict.fromkeys(out))


def operand_label(project: Project, desc: dict[str, Any]) -> str:
    """Human label for a matrix/crosstab operand descriptor."""
    if not isinstance(desc, dict):
        return str(desc)
    kind = desc.get("kind", "code")
    if kind in ("code", "case"):
        if desc.get("id"):
            row = items_svc.get(project, str(desc["id"]))
            if row:
                return row.get("hierarchical_name") or row["name"]
        names = []
        for cid in desc.get("ids") or []:
            row = items_svc.get(project, str(cid))
            if row:
                names.append(row.get("hierarchical_name") or row["name"])
        return ", ".join(names) or kind
    if kind in ("source", "sources"):
        ids = [desc["id"]] if desc.get("id") else list(desc.get("ids") or [])
        names = []
        for sid in ids:
            row = items_svc.get(project, str(sid))
            if row:
                names.append(row.get("hierarchical_name") or row["name"])
        return ", ".join(names) or "source"
    if kind == "items":
        names = []
        for iid in desc.get("ids") or []:
            row = items_svc.get(project, str(iid))
            if row:
                names.append(row.get("hierarchical_name") or row["name"])
        return ", ".join(names) or "items"
    if kind == "attribute_value":
        attr = project.query_one(
            "SELECT a.name, c.name AS class_name FROM attributes a "
            "JOIN items c ON c.id = a.classification_id WHERE a.id = ?",
            (desc.get("attribute_id"),))
        label = attr["name"] if attr else "attribute"
        if desc.get("unassigned"):
            return f"{label} = Unassigned"
        if desc.get("values") is not None:
            return f"{label} = " + ", ".join(
                _attr_value_text(v) for v in desc["values"])
        value = desc.get("value", "")
        op = desc.get("op", "=")
        return f"{label} {op} {_attr_value_text(value)}"
    import json as _json
    return _json.dumps(desc, ensure_ascii=False, sort_keys=True)


def descriptor_label(project: Project, desc: dict[str, Any]) -> str:
    """Compact label used by compare/rerun stored matrices."""
    if not isinstance(desc, dict):
        return str(desc)
    kind = desc.get("kind")
    if kind == "code":
        ids = desc.get("ids")
        if ids and not desc.get("id"):
            names = []
            for i in ids:
                item = items_svc.get(project, i)
                if item:
                    names.append(item.get("hierarchical_name") or item["name"])
            return " + ".join(names)
        item = items_svc.get(project, desc.get("id")) if desc.get("id") else None
        return ((item.get("hierarchical_name") or item["name"])
                if item else str(desc.get("id")))
    if kind == "attribute_value":
        attr = cases_svc.get_attribute(project, desc.get("attribute_id"))
        name = attr["name"] if attr else str(desc.get("attribute_id"))
        if desc.get("unassigned"):
            return f"{name}=Unassigned"
        if desc.get("values") is not None:
            return f"{name}=" + ", ".join(
                _attr_value_text(v) for v in desc.get("values") or [])
        op = desc.get("op", "=")
        op_text = {"eq": "=", "ne": "!=", "<>": "!="}.get(op, op or "=")
        value_text = _attr_value_text(desc.get("value"))
        if op_text == "=":
            return f"{name}={value_text}"
        return f"{name}{op_text}{value_text}"
    if kind in ("source", "sources"):
        ids = ([desc["id"]] if desc.get("id")
               else list(desc.get("ids") or []))
        names = []
        for i in ids:
            item = items_svc.get(project, i)
            if item:
                names.append(item.get("hierarchical_name") or item["name"])
        return " + ".join(names)
    if kind == "items":
        names = []
        for i in desc.get("ids") or []:
            item = items_svc.get(project, i)
            if item:
                names.append(item.get("hierarchical_name") or item["name"])
        return " + ".join(names)
    return str(desc)


def _require_item(project: Project, ident: Any, kinds: tuple[str, ...],
                  message: str) -> str:
    if not isinstance(ident, str) or not ident.strip():
        raise ValueError(message + ": empty id")
    ident = ident.strip()
    row = items_svc.get(project, ident)
    if row is None or row.get("type") not in kinds:
        raise ValueError(f"{message}: {ident}")
    return ident


def validate_operand(project: Project, desc: Any,
                     hidden_item_ids: set[str] | None = None,
                     allow_long_values: bool = False) -> dict[str, Any]:
    """Strictly validate a matrix/crosstab operand descriptor."""
    if not isinstance(desc, dict):
        raise ValueError("matrix operands must be objects")
    kind = desc.get("kind", "code")
    if not isinstance(kind, str) or kind not in _OPERAND_KEYS:
        raise ValueError(f"unknown matrix operand kind: {kind!r}")
    allowed = _OPERAND_KEYS[kind]
    extra = set(desc.keys()) - allowed
    if extra:
        raise ValueError(
            "unknown operand field(s): " + ", ".join(sorted(extra)))
    hidden = hidden_item_ids or set()

    def _check_exists(ident: str, kinds: tuple[str, ...], msg: str) -> None:
        if hidden and ident in hidden:
            return
        row = items_svc.get(project, ident)
        if row is None or row.get("type") not in kinds:
            raise ValueError(f"{msg}: {ident}")

    out: dict[str, Any] = {"kind": kind}
    if kind in ("code", "case"):
        has_id = "id" in desc and desc.get("id") is not None
        has_ids = "ids" in desc and desc.get("ids") is not None
        if has_id == has_ids:
            raise ValueError(f"{kind} operand requires exactly one of id or ids")
        if has_id:
            ident = desc["id"]
            if not isinstance(ident, str) or not ident.strip():
                raise ValueError(f"{kind} operand id must be a non-empty string")
            ident = ident.strip()
            if kind == "code":
                _check_exists(ident, (ItemType.CODE, ItemType.CASE),
                              "code or case not found")
            else:
                _check_exists(ident, (ItemType.CASE,), "case not found")
            out["id"] = ident
        else:
            raw = desc["ids"]
            if not isinstance(raw, list) or not raw:
                raise ValueError(f"{kind} operand ids must be a non-empty list")
            cleaned: list[str] = []
            for ident in raw:
                if not isinstance(ident, str) or not ident.strip():
                    raise ValueError(f"{kind} operand ids must be non-empty strings")
                ident = ident.strip()
                if kind == "code":
                    _check_exists(ident, (ItemType.CODE, ItemType.CASE),
                                  "code or case not found")
                else:
                    _check_exists(ident, (ItemType.CASE,), "case not found")
                if ident not in cleaned:
                    cleaned.append(ident)
            out["ids"] = cleaned
        if "include_children" in desc:
            if not isinstance(desc["include_children"], bool):
                raise ValueError("include_children must be a boolean")
            out["include_children"] = desc["include_children"]
        return out
    if kind == "items":
        raw = desc.get("ids")
        if not isinstance(raw, list) or not raw:
            raise ValueError("items operand ids must be a non-empty list")
        cleaned = []
        for ident in raw:
            if not isinstance(ident, str) or not ident.strip():
                raise ValueError("items operand ids must be non-empty strings")
            ident = ident.strip()
            _check_exists(ident, (ItemType.SOURCE, ItemType.CASE,
                                  ItemType.CODE, ItemType.FOLDER,
                                  "memo", ItemType.SET), "item not found")
            if ident not in cleaned:
                cleaned.append(ident)
        out["ids"] = cleaned
        return out
    if kind == "attribute_value":
        attr_id = desc.get("attribute_id")
        if not isinstance(attr_id, str) or not attr_id.strip():
            raise ValueError("attribute_id must be a non-empty string")
        attr_id = attr_id.strip()
        if project.query_one(
                "SELECT 1 FROM attributes WHERE id = ?", (attr_id,)) is None:
            raise ValueError(f"attribute not found: {attr_id}")
        out["attribute_id"] = attr_id
        unassigned = bool(desc.get("unassigned", False))
        if "unassigned" in desc and not isinstance(desc["unassigned"], bool):
            raise ValueError("unassigned must be a boolean")
        has_value = "value" in desc and desc.get("value") is not None
        has_values = "values" in desc and desc.get("values") is not None
        if unassigned and (has_value or has_values):
            raise ValueError(
                "unassigned cannot be combined with value or values")
        if not (unassigned or has_value or has_values):
            raise ValueError("attribute_value requires value, values or unassigned")
        if unassigned:
            out["unassigned"] = True
        if has_value:
            val = desc["value"]
            if not isinstance(val, (str, int, float, bool)):
                raise ValueError("attribute value must be a string or number")
            if isinstance(val, str) and len(val) > 200 \
                    and not allow_long_values:
                raise ValueError("attribute value must be <= 200 characters")
            out["value"] = val
        if has_values:
            vals = desc["values"]
            if not isinstance(vals, list) or not vals:
                raise ValueError("attribute values must be a non-empty list")
            cleaned_vals = []
            for val in vals:
                if not isinstance(val, (str, int, float, bool)):
                    raise ValueError("attribute values must be strings or numbers")
                if isinstance(val, str) and len(val) > 200 \
                        and not allow_long_values:
                    raise ValueError("attribute value must be <= 200 characters")
                cleaned_vals.append(val)
            out["values"] = cleaned_vals
        op = desc.get("op", "=")
        if op not in _ATTR_OPS:
            raise ValueError(f"unknown attribute operator: {op!r}")
        out["op"] = op
        return out
    if kind == "source":
        ident = desc.get("id")
        if not isinstance(ident, str) or not ident.strip():
            raise ValueError("source operand id must be a non-empty string")
        ident = ident.strip()
        _check_exists(ident, (ItemType.SOURCE,), "source not found")
        out["id"] = ident
        return out
    # sources
    raw = desc.get("ids")
    if not isinstance(raw, list) or not raw:
        raise ValueError("sources operand ids must be a non-empty list")
    include_folders = bool(desc.get("include_folders", False))
    if "include_folders" in desc and not isinstance(desc["include_folders"], bool):
        raise ValueError("include_folders must be a boolean")
    if include_folders:
        out["include_folders"] = True
    allowed_kinds: tuple[str, ...] = ((ItemType.SOURCE, ItemType.FOLDER,
                                       ItemType.SET, ItemType.CASE)
                                      if include_folders
                                      else (ItemType.SOURCE,))
    cleaned = []
    for ident in raw:
        if not isinstance(ident, str) or not ident.strip():
            raise ValueError("sources operand ids must be non-empty strings")
        ident = ident.strip()
        if not (hidden and ident in hidden):
            row = items_svc.get(project, ident)
            if row is None or row.get("type") not in allowed_kinds:
                raise ValueError(f"source not found: {ident}")
        if ident not in cleaned:
            cleaned.append(ident)
    out["ids"] = cleaned
    return out


def _validate_scope_ids(project: Project, scope_ids: Any, *,
                        strict_empty: bool) -> list[str] | None:
    if scope_ids is None:
        return None
    if not isinstance(scope_ids, list):
        raise ValueError("scope_ids must be an array of item ids")
    if not scope_ids:
        if strict_empty:
            raise ValueError(
                "scope_ids must not be empty; omit to run unscoped")
        return []
    if len(scope_ids) > 500:
        raise ValueError("scope_ids must not exceed 500 ids")
    cleaned: list[str] = []
    for value in scope_ids:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("scope_ids must contain non-empty item ids")
        ident = value.strip()
        if items_svc.get(project, ident) is None:
            raise ValueError(f"scope item not found: {ident}")
        if ident not in cleaned:
            cleaned.append(ident)
    return cleaned


def validate_matrix_config(project: Project, config: Any, *,
                           hidden_item_ids: set[str] | None = None,
                           allow_long_values: bool = False
                           ) -> dict[str, Any]:
    """Validate and normalize a matrix-coding config."""
    if not isinstance(config, dict):
        raise ValueError("matrix config must be an object")
    extra = set(config.keys()) - {
        "engine", "rows", "columns", "count", "transform", "coefficient",
        "scope_ids"}
    if extra:
        raise ValueError(
            "unknown matrix config field(s): " + ", ".join(sorted(extra)))
    rows = config.get("rows")
    columns = config.get("columns")
    if not isinstance(rows, list) or not rows:
        raise ValueError("rows must be a non-empty array of operands")
    if not isinstance(columns, list) or not columns:
        raise ValueError("columns must be a non-empty array of operands")
    if len(rows) > _MAX_OPERANDS:
        raise ValueError("matrix rows must not exceed 500 operands")
    if len(columns) > _MAX_OPERANDS:
        raise ValueError("matrix columns must not exceed 500 operands")
    norm_rows = [validate_operand(project, d, hidden_item_ids,
                                  allow_long_values=allow_long_values)
                 for d in rows]
    norm_cols = [validate_operand(project, d, hidden_item_ids,
                                  allow_long_values=allow_long_values)
                 for d in columns]
    count = config.get("count", "references")
    if count is None:
        count = "references"
    if count not in MATRIX_COUNTS:
        raise ValueError("count must be references, sources or characters")
    transform = config.get("transform", "none")
    if transform is None:
        transform = "none"
    if transform not in MATRIX_TRANSFORMS:
        raise ValueError(
            "transform must be one of: " + ", ".join(MATRIX_TRANSFORMS))
    coefficient = config.get("coefficient")
    if coefficient in (None, False, "none", ""):
        coeff = False
    elif coefficient is True or coefficient == "c":
        if not all(d["kind"] == "code" for d in [*norm_rows, *norm_cols]):
            raise ValueError(
                "c-coefficient requires code rows and code columns")
        coeff = True
    else:
        raise ValueError("coefficient must be true, 'c' or null")
    scope_ids = _validate_scope_ids(
        project, config.get("scope_ids"), strict_empty=False)
    return {
        "engine": "matrix",
        "rows": norm_rows,
        "columns": norm_cols,
        "count": count,
        "transform": transform,
        "coefficient": coeff,
        "scope_ids": scope_ids,
    }


def _apply_transform(cells: list[list[int]], transform: str
                     ) -> dict[str, Any]:
    nrows = len(cells)
    ncols = len(cells[0]) if nrows else 0
    row_totals = [sum(r) for r in cells]
    col_totals = [sum(cells[i][j] for i in range(nrows))
                  for j in range(ncols)]
    grand_total = sum(row_totals)
    out: dict[str, Any] = {
        "row_totals": row_totals,
        "column_totals": col_totals,
        "grand_total": grand_total,
    }
    if transform == "none":
        return out
    max_row = max(row_totals) if row_totals else 0
    max_col = max(col_totals) if col_totals else 0
    transformed: list[list[float]] = []
    for i in range(nrows):
        line: list[float] = []
        for j in range(ncols):
            cell = cells[i][j]
            if transform == "row_percent":
                val = (cell / row_totals[i] * 100.0) if row_totals[i] else 0.0
            elif transform == "column_percent":
                val = (cell / col_totals[j] * 100.0) if col_totals[j] else 0.0
            elif transform == "table_percent":
                val = (cell / grand_total * 100.0) if grand_total else 0.0
            elif transform == "binarize":
                val = 1.0 if cell > 0 else 0.0
            elif transform == "normalize_row":
                val = (cell / max_row * 100.0) if max_row else 0.0
            elif transform == "normalize_column":
                val = (cell / max_col * 100.0) if max_col else 0.0
            else:
                val = float(cell)
            line.append(val)
        transformed.append(line)
    out["transformed_cells"] = transformed
    return out


def _raw_refs_for_operand(project: Project, desc: dict[str, Any],
                          scope_sources: set[str] | None,
                          restriction: dict[str, Any] | None = None
                          ) -> dict[str, list[Any]]:
    """Raw reference rows keyed by operand id (for c-coefficient n1/n2/n12)."""
    out: dict[str, list[Any]] = {}
    kind = desc.get("kind", "code")
    ids: list[str] = []
    if kind == "code":
        ident = desc.get("id")
        if ident:
            include = bool(desc.get("include_children", False))
            row = items_svc.get(project, ident)
            is_cat = (row is not None and row.get("type") == ItemType.CODE
                      and (row.get("code_role") or "theme") == "category")
            if include or is_cat:
                ids = [t for t in items_svc.subtree_ids(project, ident)
                       if (items_svc.get(project, t) or {}).get("type")
                       == ItemType.CODE]
            else:
                ids = [ident]
        else:
            for ident in desc.get("ids") or []:
                ids.append(ident)
    for cid in ids:
        rows = project.query(
            "SELECT source_id, region_id, ref_type, start_y, start_z, "
            "start_x, length_x FROM coding_references WHERE code_id = ?",
            (cid,))
        kept = []
        for r in rows:
            if (scope_sources is not None
                    and r["source_id"] not in scope_sources):
                continue
            entry = dict(r)
            if restriction is not None:
                if not cases_svc.ref_matches_scope(entry, restriction):
                    continue
                fragments = [dict(f) for f in
                             _scope_clip_ref(dict(entry), restriction)]
                if not fragments:
                    continue
                entry["_fragments"] = fragments
            else:
                entry["_fragments"] = [entry]
            kept.append(entry)
        out[cid] = kept
    return out


def _c_coefficients(project: Project, rows: list[dict[str, Any]],
                    columns: list[dict[str, Any]],
                    scope_sources: set[str] | None,
                    restriction: dict[str, Any] | None = None
                    ) -> list[list[dict[str, Any]]]:
    row_refs = [_raw_refs_for_operand(project, d, scope_sources, restriction)
                for d in rows]
    col_refs = [_raw_refs_for_operand(project, d, scope_sources, restriction)
                for d in columns]
    matrix: list[list[dict[str, Any]]] = []
    for r_idx, row_desc in enumerate(rows):
        line: list[dict[str, Any]] = []
        for c_idx, col_desc in enumerate(columns):
            def _ids(d: dict[str, Any]) -> list[str]:
                if d.get("id"):
                    return [k for k in
                            (_raw_refs_for_operand(project, d, None)).keys()]
                return list(d.get("ids") or [])
            r_ids = _ids(row_desc)
            c_ids = _ids(col_desc)
            r_all = [ref for k in r_ids for ref in row_refs[r_idx].get(k, [])]
            c_all = [ref for k in c_ids for ref in col_refs[c_idx].get(k, [])]
            n1, n2 = len(r_all), len(c_all)

            def _key(ref: dict[str, Any]) -> tuple[Any, ...]:
                return (ref["source_id"], ref["region_id"], ref["ref_type"],
                        ref["start_y"], ref["start_z"])

            n12 = 0
            for ra in r_all:
                fa_list = ra.get("_fragments") or [ra]
                for rb in c_all:
                    fb_list = rb.get("_fragments") or [rb]
                    overlapped = False
                    for fa in fa_list:
                        sa = int(fa["start_x"] or 0)
                        ea = sa + int(fa["length_x"] or 0)
                        for fb in fb_list:
                            if _key(fa) != _key(fb):
                                continue
                            sb = int(fb["start_x"] or 0)
                            eb = sb + int(fb["length_x"] or 0)
                            if max(sa, sb) < min(ea, eb):
                                overlapped = True
                                break
                        if overlapped:
                            break
                    if overlapped:
                        n12 += 1
            denom = n1 + n2 - n12
            c_val = (n12 / denom) if denom > 0 else None
            flags: list[str] = []
            if c_val is not None and c_val > 1:
                flags.append("red_c_gt_1")
            lo = min(n1, n2)
            hi = max(n1, n2)
            if lo > 0 and hi > 5 * lo:
                flags.append("yellow_frequency_ratio")
            if len(flags) == 2:
                flags.append("both")
            line.append({"c": c_val, "n1": n1, "n2": n2, "n12": n12,
                         "flags": flags})
        matrix.append(line)
    return matrix


def matrix_coding(
    project: Project,
    rows: list[dict[str, Any]],
    columns: list[dict[str, Any]],
    *,
    scope_ids: list[str] | None = None,
    count: str = "references",
    transform: str = "none",
    coefficient: Any = None,
    exact_source_ids: list[str] | set[str] | None = None,
    hidden_item_ids: set[str] | None = None,
    validate: bool = True,
    allow_long_values: bool = False,
    restriction_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Matrix coding query.  ``count`` is references | sources | characters.

    ``scope_ids`` expand folders/cases to their source descendants;
    ``exact_source_ids`` is an already-resolved exact source id set and never
    expands subtrees (an empty list means "no sources", not "unscoped").
    """
    if count is None:
        count = "references"
    if count not in MATRIX_COUNTS:
        raise ValueError("count must be references, sources or characters")
    if transform is None:
        transform = "none"
    if transform not in MATRIX_TRANSFORMS:
        raise ValueError(
            "transform must be one of: " + ", ".join(MATRIX_TRANSFORMS))
    if validate:
        cfg = validate_matrix_config(project, {
            "rows": rows, "columns": columns, "count": count,
            "transform": "none", "coefficient": coefficient,
            "scope_ids": scope_ids}, hidden_item_ids=hidden_item_ids,
            allow_long_values=allow_long_values)
        rows, columns = cfg["rows"], cfg["columns"]
        coefficient = cfg["coefficient"]
    elif hidden_item_ids is None:
        # Internal callers passing hidden ids may still carry legacy shapes.
        pass
    restriction: dict[str, Any] | None = None
    if restriction_override is not None:
        restriction = restriction_override
        scope_sources = set(restriction["all_sources"])
    elif exact_source_ids is not None:
        scope_sources: set[str] | None = set(exact_source_ids)
    elif scope_ids:
        # Case scopes are span-aware: only references overlapping the case's
        # attachment ranges are in scope (a shared source must not leak
        # another case's exclusive evidence).
        restriction = cases_svc.scope_restriction(project, scope_ids)
        scope_sources = (set(restriction["all_sources"])
                         if restriction is not None
                         else set(sources_for_scope(project, scope_ids)))
    else:
        scope_sources = None
    ref_filter = ((lambda r: cases_svc.ref_matches_scope(r, restriction))
                  if restriction is not None else None)
    resolved_rows = [
        _resolve_operand(project, d, hidden_item_ids, ref_filter=ref_filter,
                         restriction=restriction)
        for d in rows]
    resolved_cols = [
        _resolve_operand(project, d, hidden_item_ids, ref_filter=ref_filter,
                         restriction=restriction)
        for d in columns]
    cells: list[list[int]] = []
    for row_desc, row in zip(rows, resolved_rows):
        line: list[int] = []
        for col_desc, col in zip(columns, resolved_cols):
            rk, ck = row_desc.get("kind"), col_desc.get("kind")
            if count == "references" and {rk, ck} == {"code", "attribute_value"}:
                # Distinct reference identities for code x attribute cells in
                # either orientation (crosstab rule, hidden-aware).
                exact = (set(exact_source_ids)
                         if exact_source_ids is not None else None)
                if rk == "code":
                    val = cases_svc.crosstab_reference_cells(
                        project, [row_desc], [col_desc], scope_ids=scope_ids,
                        hidden=hidden_item_ids,
                        restriction_override=restriction,
                        source_ids=exact)[0][0]
                else:
                    val = cases_svc.crosstab_reference_cells(
                        project, [col_desc], [row_desc], scope_ids=scope_ids,
                        hidden=hidden_item_ids,
                        restriction_override=restriction,
                        source_ids=exact)[0][0]
                line.append(val)
                continue
            res = _cell_intersection(row["refmap"], col["refmap"], scope_sources)
            line.append(res[count])
        cells.append(line)
    totals = _apply_transform(cells, transform)
    out: dict[str, Any] = {
        "row_count": len(rows),
        "column_count": len(columns),
        "cells": cells,
        "count": count,
        "row_labels": [operand_label(project, d) for d in rows],
        "column_labels": [operand_label(project, d) for d in columns],
        **totals,
    }
    if transform != "none":
        out["transform"] = transform
    warnings: list[str] = []
    if rows and columns and totals["grand_total"] == 0:
        warnings.append("all_cells_zero")
    if scope_ids and scope_sources is not None and not scope_sources:
        warnings.append("scope_empty")
    out["warnings"] = warnings
    if coefficient is True or coefficient == "c":
        out["coefficients"] = _c_coefficients(
            project, rows, columns, scope_sources, restriction)
    return out


# -- crosstab -------------------------------------------------------------

def crosstab(
    project: Project,
    row_attribute_id: str,
    col_attribute_id: str,
    *,
    row_values: list[str] | None = None,
    col_values: list[str] | None = None,
) -> dict[str, Any]:
    """Case crosstab: rows and columns are values of two attributes."""
    rows = row_values or cases_svc.distinct_values(project, row_attribute_id)
    cols = col_values or cases_svc.distinct_values(project, col_attribute_id)
    rrows = project.query(
        "SELECT item_id, value_text FROM attribute_values WHERE attribute_id = ?",
        (row_attribute_id,))
    crows = project.query(
        "SELECT item_id, value_text FROM attribute_values WHERE attribute_id = ?",
        (col_attribute_id,))
    row_map: dict[str, set[str]] = {}
    col_map: dict[str, set[str]] = {}
    for r in rrows:
        row_map.setdefault(r["value_text"], set()).add(r["item_id"])
    for r in crows:
        col_map.setdefault(r["value_text"], set()).add(r["item_id"])
    cells = [
        [len(row_map.get(rv, set()) & col_map.get(cv, set())) for cv in cols]
        for rv in rows
    ]
    return {"rows": rows, "columns": cols, "cells": cells, "count": "cases"}


def validate_crosstab_config(project: Project, config: Any, *,
                             hidden_item_ids: set[str] | None = None,
                             allow_long_values: bool = False
                             ) -> dict[str, Any]:
    """Validate and normalize a (new-shape) crosstab config."""
    if not isinstance(config, dict):
        raise ValueError("crosstab config must be an object")
    extra = set(config.keys()) - {
        "engine", "rows", "columns", "count", "transform",
        "include_unassigned", "scope_ids"}
    if extra:
        raise ValueError(
            "unknown crosstab config field(s): " + ", ".join(sorted(extra)))
    if "row_attribute_id" in config or "col_attribute_id" in config:
        raise ValueError(
            "legacy crosstab configs must use rows and columns axes")
    rows = config.get("rows")
    columns = config.get("columns")
    if not isinstance(rows, list) or not rows:
        raise ValueError("rows must be a non-empty array of operands")
    if not isinstance(columns, list) or not columns:
        raise ValueError("columns must be a non-empty array of operands")
    if len(rows) > _MAX_OPERANDS:
        raise ValueError("matrix rows must not exceed 500 operands")
    if len(columns) > _MAX_OPERANDS:
        raise ValueError("matrix columns must not exceed 500 operands")
    expanded_rows: list[tuple[dict[str, Any], str]] = []
    expanded_cols: list[tuple[dict[str, Any], str]] = []
    for axis_desc in rows:
        expanded_rows.extend(_expand_axis(
            project, axis_desc, hidden_item_ids,
            allow_long_values=allow_long_values))
    for axis_desc in columns:
        expanded_cols.extend(_expand_axis(
            project, axis_desc, hidden_item_ids,
            allow_long_values=allow_long_values))
    if len(expanded_rows) > _MAX_OPERANDS:
        raise ValueError("matrix rows must not exceed 500 operands")
    if len(expanded_cols) > _MAX_OPERANDS:
        raise ValueError("matrix columns must not exceed 500 operands")
    matrix_kinds = {"code", "source", "sources", "items"}
    is_matrix = any(
        d["kind"] in matrix_kinds for d, _ in [*expanded_rows, *expanded_cols])
    count = config.get("count")
    if is_matrix:
        if count is None:
            count = "references"
        if count not in MATRIX_COUNTS:
            raise ValueError("count must be references, sources or characters")
        engine = "matrix"
    else:
        if count is None:
            count = "cases"
        if count != "cases":
            raise ValueError("count must be cases for attribute/case crosstabs")
        engine = "cases"
    transform = config.get("transform", "none")
    if transform is None:
        transform = "none"
    if transform not in MATRIX_TRANSFORMS:
        raise ValueError(
            "transform must be one of: " + ", ".join(MATRIX_TRANSFORMS))
    include_unassigned = config.get("include_unassigned", False)
    if not isinstance(include_unassigned, bool):
        raise ValueError("include_unassigned must be a boolean")
    scope_ids = _validate_scope_ids(
        project, config.get("scope_ids"), strict_empty=False)
    return {
        "engine": engine,
        "rows": [d for d, _ in expanded_rows],
        "columns": [d for d, _ in expanded_cols],
        "count": count,
        "transform": transform,
        "include_unassigned": include_unassigned,
        "scope_ids": scope_ids,
    }


def _expand_axis(project: Project, axis: Any,
                 hidden_item_ids: set[str] | None = None,
                 *, allow_long_values: bool = False
                 ) -> list[tuple[dict[str, Any], str]]:
    """Expand one crosstab axis descriptor into concrete matrix operands."""
    if not isinstance(axis, dict):
        raise ValueError("crosstab axis entries must be objects")
    kind = axis.get("kind", "code")
    hidden = hidden_item_ids or set()
    if kind == "attribute":
        allowed = {"kind", "attribute_id", "values", "include_unassigned", "op"}
        extra = set(axis.keys()) - allowed
        if extra:
            raise ValueError(
                "unknown operand field(s): " + ", ".join(sorted(extra)))
        attr_id = axis.get("attribute_id")
        if not isinstance(attr_id, str) or not attr_id.strip():
            raise ValueError("attribute_id must be a non-empty string")
        attr_id = attr_id.strip()
        attr = project.query_one(
            "SELECT a.id, a.name FROM attributes a WHERE a.id = ?",
            (attr_id,))
        if attr is None:
            raise ValueError(f"attribute not found: {attr_id}")
        values = axis.get("values")
        if values is None:
            values = cases_svc.distinct_values(project, attr_id)
        elif not isinstance(values, list):
            raise ValueError("attribute values must be a list")
        include_unassigned = bool(
            axis.get("include_unassigned")
            or (axis.get("include_unassigned") is None
                and False))
        out: list[tuple[dict[str, Any], str]] = []
        op = axis.get("op", "=")
        for val in values:
            desc = {"kind": "attribute_value", "attribute_id": attr_id,
                    "value": val}
            if op != "=":
                desc["op"] = op
            desc = validate_operand(project, desc, hidden_item_ids,
                                    allow_long_values=allow_long_values)
            out.append((desc, f"{attr['name']} = {_attr_value_text(val)}"))
        if include_unassigned:
            desc = validate_operand(
                project, {"kind": "attribute_value", "attribute_id": attr_id,
                          "unassigned": True}, hidden_item_ids,
                allow_long_values=allow_long_values)
            out.append((desc, f"{attr['name']} = Unassigned"))
        return out
    if kind in ("cases", "code", "sources"):
        allowed = {"kind", "id", "ids", "include_children", "include_folders"}
        extra = set(axis.keys()) - allowed
        if extra:
            raise ValueError(
                "unknown operand field(s): " + ", ".join(sorted(extra)))
        raw_ids: list[str] = []
        if axis.get("id") is not None:
            raw_ids = [axis["id"]]
        elif axis.get("ids") is not None:
            raw = axis["ids"]
            if not isinstance(raw, list) or not raw:
                raise ValueError(f"{kind} operand ids must be a non-empty list")
            raw_ids = list(raw)
        else:
            raise ValueError(f"{kind} operand requires id or ids")
        out = []
        for ident in raw_ids:
            if kind == "cases":
                desc: dict[str, Any] = {"kind": "case", "id": ident,
                                        "include_children": bool(
                                            axis.get("include_children", False))}
                single = validate_operand(project, desc, hidden_item_ids)
            elif kind == "code":
                desc = {"kind": "code", "id": ident}
                if "include_children" in axis:
                    desc["include_children"] = bool(
                        axis.get("include_children"))
                single = validate_operand(project, desc, hidden_item_ids)
            else:
                desc = {"kind": "source", "id": ident}
                single = validate_operand(project, desc, hidden_item_ids)
            out.append((single, operand_label(project, single)))
        return out
    # Concrete operand.
    single = validate_operand(project, axis, hidden_item_ids,
                              allow_long_values=allow_long_values)
    return [(single, operand_label(project, single))]


def _case_ids_in_scope(project: Project, scope_ids: list[str] | None
                       ) -> set[str] | None:
    if not scope_ids:
        return None
    allowed: set[str] = set()
    for sid in scope_ids:
        item = items_svc.get(project, sid)
        if item is None:
            continue
        if item["type"] == ItemType.CASE:
            for t in items_svc.subtree_ids(project, sid):
                it = items_svc.get(project, t)
                if it is not None and it.get("type") == ItemType.CASE:
                    allowed.add(t)
        elif item["type"] == ItemType.FOLDER:
            for t in items_svc.subtree_ids(project, sid):
                it = items_svc.get(project, t)
                if it is not None and it.get("type") == ItemType.CASE:
                    allowed.add(t)
        elif item["type"] == ItemType.SET:
            from . import sets as sets_svc
            seen_sets = {sid}
            queue = list(sets_svc.member_ids(project, sid))
            while queue:
                mid = queue.pop(0)
                mitem = items_svc.get(project, mid)
                if mitem is None:
                    continue
                mtype = mitem.get("type")
                if mtype == ItemType.CASE:
                    allowed.add(mid)
                elif mtype == ItemType.FOLDER:
                    for t in items_svc.subtree_ids(project, mid):
                        it = items_svc.get(project, t)
                        if it is not None and it.get("type") == ItemType.CASE:
                            allowed.add(t)
                elif mtype == ItemType.SET and mid not in seen_sets:
                    seen_sets.add(mid)
                    queue.extend(sets_svc.member_ids(project, mid))
        elif item["type"] == ItemType.SOURCE:
            for r in project.query(
                    "SELECT case_id FROM case_source_links WHERE source_id = ?",
                    (sid,)):
                allowed.add(r["case_id"])
    return allowed


def _case_ids_for_operand(project: Project, desc: dict[str, Any]) -> set[str]:
    kind = desc.get("kind")
    if kind == "attribute_value":
        ids = _matching_object_ids(project, desc)
        return {i for i in ids
                if (items_svc.get(project, i) or {}).get("type")
                == ItemType.CASE}
    if kind == "case":
        raw: list[str] = []
        if desc.get("id"):
            raw = [desc["id"]]
        else:
            raw = list(desc.get("ids") or [])
        include = bool(desc.get("include_children", True))
        out: set[str] = set()
        for cid in raw:
            if include:
                for t in items_svc.subtree_ids(project, cid):
                    it = items_svc.get(project, t)
                    if it is not None and it.get("type") == ItemType.CASE:
                        out.add(t)
            else:
                it = items_svc.get(project, cid)
                if it is not None and it.get("type") == ItemType.CASE:
                    out.add(cid)
        return out
    return set()


def crosstab_matrix(
    project: Project,
    rows: list[dict[str, Any]],
    columns: list[dict[str, Any]],
    *,
    scope_ids: list[str] | None = None,
    count: str | None = None,
    include_unassigned: bool = False,
    transform: str = "none",
    hidden_item_ids: set[str] | None = None,
    allow_long_values: bool = False,
    restriction_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generalized crosstab (attribute cases engine or matrix engine)."""
    cfg = validate_crosstab_config(project, {
        "rows": rows, "columns": columns, "count": count,
        "transform": "none", "include_unassigned": include_unassigned,
        "scope_ids": scope_ids}, hidden_item_ids=hidden_item_ids,
        allow_long_values=allow_long_values)
    row_pairs = _expand_axis_list(project, rows, hidden_item_ids,
                                  allow_long_values=allow_long_values)
    col_pairs = _expand_axis_list(project, columns, hidden_item_ids,
                                  allow_long_values=allow_long_values)
    if transform is not None and transform != "none" and \
            transform not in MATRIX_TRANSFORMS:
        raise ValueError(
            "transform must be one of: " + ", ".join(MATRIX_TRANSFORMS))
    scope_ids = cfg["scope_ids"]
    scope_clean = scope_ids or None
    if cfg["engine"] == "matrix":
        row_descs = [d for d, _ in row_pairs]
        col_descs = [d for d, _ in col_pairs]
        base = matrix_coding(
            project, row_descs, col_descs,
            scope_ids=scope_clean, count=cfg["count"], transform=transform,
            validate=True, hidden_item_ids=hidden_item_ids,
            allow_long_values=allow_long_values,
            restriction_override=restriction_override)
        cells = base["cells"]
        totals = _apply_transform(cells, transform or "none")
        result: dict[str, Any] = {
            "kind": "crosstab",
            "engine": "matrix",
            "rows": [
                {"id": f"row-{i}", "label": lbl, "kind": d["kind"],
                 "descriptor": d}
                for i, (d, lbl) in enumerate(row_pairs)],
            "columns": [
                {"id": f"col-{i}", "label": lbl, "kind": d["kind"],
                 "descriptor": d}
                for i, (d, lbl) in enumerate(col_pairs)],
            "row_labels": [lbl for _, lbl in row_pairs],
            "column_labels": [lbl for _, lbl in col_pairs],
            "cells": cells,
            "row_totals": totals["row_totals"],
            "column_totals": totals["column_totals"],
            "grand_total": totals["grand_total"],
            "count": cfg["count"],
            "scope_ids": scope_ids,
            "include_unassigned": include_unassigned,
            "warnings": list(base.get("warnings") or []),
        }
        if "transformed_cells" in totals:
            result["transformed_cells"] = totals["transformed_cells"]
            result["transform"] = transform
        if "coefficient" in base:
            result["coefficients"] = base["coefficient"]
        return result
    # Cases engine: count cases matching row & column operands.
    allowed_cases = _case_ids_in_scope(project, scope_clean)
    row_sets = [_case_ids_for_operand(project, d) for d, _ in row_pairs]
    col_sets = [_case_ids_for_operand(project, d) for d, _ in col_pairs]
    if allowed_cases is not None:
        row_sets = [s & allowed_cases for s in row_sets]
        col_sets = [s & allowed_cases for s in col_sets]
    cells = [[len(rs & cs) for cs in col_sets] for rs in row_sets]
    totals = _apply_transform(cells, transform or "none")
    warnings: list[str] = []
    if row_pairs and col_pairs and totals["grand_total"] == 0:
        warnings.append("all_cells_zero")
    if not row_pairs or not col_pairs:
        warnings.append("no_axis_values")
    result = {
        "kind": "crosstab",
        "engine": "cases",
        "rows": [
            {"id": f"row-{i}", "label": lbl, "kind": d["kind"],
             "descriptor": d}
            for i, (d, lbl) in enumerate(row_pairs)],
        "columns": [
            {"id": f"col-{i}", "label": lbl, "kind": d["kind"],
             "descriptor": d}
            for i, (d, lbl) in enumerate(col_pairs)],
        "row_labels": [lbl for _, lbl in row_pairs],
        "column_labels": [lbl for _, lbl in col_pairs],
        "cells": cells,
        "row_totals": totals["row_totals"],
        "column_totals": totals["column_totals"],
        "grand_total": totals["grand_total"],
        "count": "cases",
        "scope_ids": scope_ids,
        "include_unassigned": include_unassigned,
        "warnings": warnings,
    }
    if "transformed_cells" in totals:
        result["transformed_cells"] = totals["transformed_cells"]
        result["transform"] = transform
    return result


def _expand_axis_list(project: Project, axis_list: list[dict[str, Any]],
                      hidden_item_ids: set[str] | None = None,
                      *, allow_long_values: bool = False
                      ) -> list[tuple[dict[str, Any], str]]:
    out: list[tuple[dict[str, Any], str]] = []
    for axis_desc in axis_list:
        out.extend(_expand_axis(project, axis_desc, hidden_item_ids,
                                allow_long_values=allow_long_values))
    return out


def crosstab_cell_references(
    project: Project,
    rows: list[dict[str, Any]],
    columns: list[dict[str, Any]],
    row_index: int,
    column_index: int,
    *,
    scope_ids: list[str] | None = None,
    count: str | None = None,
    hidden_item_ids: set[str] | None = None,
    allow_long_values: bool = True,
) -> dict[str, Any]:
    """Drill-down for one generalized crosstab cell."""
    row_pairs = _expand_axis_list(project, rows, hidden_item_ids,
                                  allow_long_values=allow_long_values)
    col_pairs = _expand_axis_list(project, columns, hidden_item_ids,
                                  allow_long_values=allow_long_values)
    if not (0 <= row_index < len(row_pairs)):
        raise ValueError(f"row index out of range: {row_index}")
    if not (0 <= column_index < len(col_pairs)):
        raise ValueError(f"column index out of range: {column_index}")
    cfg = validate_crosstab_config(project, {
        "rows": rows, "columns": columns, "count": count,
        "scope_ids": scope_ids}, hidden_item_ids=hidden_item_ids,
        allow_long_values=allow_long_values)
    row_desc, row_label = row_pairs[row_index]
    col_desc, col_label = col_pairs[column_index]
    if cfg["engine"] == "matrix":
        res = matrix_cell_references(
            project, [row_desc], [col_desc], 0, 0,
            scope_ids=cfg["scope_ids"] or None)
        res.update({
            "engine": "matrix", "row_index": row_index,
            "column_index": column_index, "row_label": row_label,
            "column_label": col_label, "cases": [],
        })
        return res
    allowed = _case_ids_in_scope(project, cfg["scope_ids"] or None)
    rset = _case_ids_for_operand(project, row_desc)
    cset = _case_ids_for_operand(project, col_desc)
    ids = rset & cset
    if allowed is not None:
        ids &= allowed
    cases_out: list[dict[str, Any]] = []
    for cid in sorted(ids):
        row = items_svc.get(project, cid)
        if row is None:
            continue
        cases_out.append({
            "case_id": cid, "name": row["name"],
            "path": row.get("hierarchical_name") or row["name"],
            "attribute_value_row": row_label,
            "attribute_value_col": col_label,
        })
    return {
        "engine": "cases", "row_index": row_index,
        "column_index": column_index, "row_label": row_label,
        "column_label": col_label, "cases": cases_out,
        "references": [], "contributing_references": len(cases_out),
    }


# -- coding comparison ----------------------------------------------------

def coding_comparison(
    project: Project,
    code_a: str,
    code_b: str,
    *,
    by_user: bool = False,
    source_ids: list[str] | None = None,
    include_children: bool = False,
) -> dict[str, Any]:
    """Cohen's kappa and percentage agreement between two codings.

    Matches the reference coding-comparison formula:
      Po = (AandB + T - A - B + AandB) / T
      Pe*T = A*B/T + (T-A)*(T-B)/T
      Kappa = (Po*T - Pe*T) / (T - Pe*T)
    Computed at the character level over text sources.
    """
    all_sources = {
        r["item_id"] for r in project.query(
            "SELECT s.item_id FROM sources s JOIN items i ON i.id = s.item_id "
            "WHERE i.type = 'source'")
    }
    # Denominator population: every source in the requested scope (or every
    # text source in the project).  Sources neither coder touched still count
    # as "neither" and contribute to the false-positive/false-negative base.
    if source_ids is not None:
        scope: set[str] = {sid for sid in source_ids if sid in all_sources}
    else:
        scope = set(all_sources)
    def _compatible(r: Any) -> bool:
        # Character-level kappa only compares plain-text coding spans in the
        # same coordinate space.  Region-bound, non-character and row/column
        # (dataset, start_y/length_y) references are not directly comparable.
        return (
            not r["region_id"]
            and (r["ref_type"] or "coding") == "coding"
            and int(r["start_y"] or 0) == 0
            and int(r["length_y"] or 0) == 0
            and int(r["start_z"] or 0) == 0
        )

    text_lens = {
        sid: len(sources_svc.get_text(project, sid)) for sid in scope}

    def _span_valid(r: Any) -> bool:
        text_len = text_lens.get(r["source_id"], 0)
        start = int(r["start_x"] or 0)
        length = int(r["length_x"] or 0)
        return 0 <= start < text_len and length > 0 \
            and start + length <= text_len

    def _comparison_code_ids(code_id: str) -> list[str]:
        item = items_svc.get(project, code_id)
        is_category = (item is not None
                       and item.get("type") == ItemType.CODE
                       and (item.get("code_role") or "theme") == "category")
        if is_category or include_children:
            return [i for i in items_svc.subtree_ids(project, code_id)
                    if (items_svc.get(project, i) or {}).get("type") == ItemType.CODE]
        return [code_id]

    def _comparison_refs(ids: list[str]) -> list[Any]:
        if not ids:
            return []
        ph = ",".join("?" for _ in ids)
        return [r for r in project.query(
            "SELECT source_id, region_id, ref_type, start_y, length_y, "
            "start_z, start_x, length_x, created_by FROM coding_references "
            f"WHERE code_id IN ({ph})", ids)
            if r["source_id"] in scope]

    raw_a = _comparison_refs(_comparison_code_ids(code_a))
    raw_b = _comparison_refs(_comparison_code_ids(code_b))
    rows_a = [r for r in raw_a if _compatible(r) and _span_valid(r)]
    rows_b = [r for r in raw_b if _compatible(r) and _span_valid(r)]
    excluded_references = (len(raw_a) - len(rows_a)) + (len(raw_b) - len(rows_b))
    if by_user:
        # The old overload treated code_b as a user id and silently produced
        # meaningless agreement numbers.  Refuse it explicitly until the
        # dedicated coder-comparison service (coder groups/scope/alpha) lands.
        raise ValueError(
            "coding_comparison(by_user=True) is not supported: this function "
            "compares two codes, not two coders. Request coder comparison "
            "explicitly once a coder-group comparison is configured.")
    by_source_a: dict[str, list[tuple[int, int]]] = {}
    by_source_b: dict[str, list[tuple[int, int]]] = {}
    for r in rows_a:
        by_source_a.setdefault(r["source_id"], []).append(
            (r["start_x"], r["start_x"] + r["length_x"]))
    for r in rows_b:
        by_source_b.setdefault(r["source_id"], []).append(
            (r["start_x"], r["start_x"] + r["length_x"]))
    sources = set(scope) | set(by_source_a) | set(by_source_b)
    results = []
    tp = fp = fn = tn = 0
    for sid in sorted(sources):
        text_len = text_lens.get(sid, 0)
        a = merge_spans(by_source_a.get(sid, []))
        b = merge_spans(by_source_b.get(sid, []))
        inter = _intersect(a, b)
        agree = sum(e - s for s, e in inter)
        a_chars = sum(e - s for s, e in a)
        b_chars = sum(e - s for s, e in b)
        only_a = a_chars - agree
        only_b = b_chars - agree
        neither = max(0, text_len - agree - only_a - only_b)
        total = agree + only_a + only_b + neither
        if total:
            po = (agree + neither) / total
            pa1 = (agree + only_a) / total
            pb1 = (agree + only_b) / total
            pe = pa1 * pb1 + (1 - pa1) * (1 - pb1)
            kappa = (po - pe) / (1 - pe) if abs(1 - pe) > 1e-12 else None
        else:
            po = 0.0
            kappa = None
        tp += agree; fp += only_a; fn += only_b; tn += neither
        results.append({
            "source_id": sid,
            "source_name": items_svc.require(project, sid)["hierarchical_name"],
            "agreement": po, "kappa": kappa,
            "kappa_undefined_reason": (
                None if kappa is not None
                else "no variance in this source (expected agreement = 1)"
            ),
            "chars_a": a_chars, "chars_b": b_chars, "chars_agreed": agree,
        })
    total = tp + fp + fn + tn
    reason: str | None = None
    if total:
        po = (tp + tn) / total
        pa1 = (tp + fp) / total
        pb1 = (tp + fn) / total
        pe = pa1 * pb1 + (1 - pa1) * (1 - pb1)
        if abs(1 - pe) > 1e-12:
            overall_kappa = (po - pe) / (1 - pe)
        else:
            overall_kappa = None
            reason = "expected agreement is 1 (no variance between coders)"
    else:
        po = 0.0
        overall_kappa = None
        reason = "no text characters in the comparison scope"
    return {
        "sources": results,
        "agreement": po,
        "kappa": overall_kappa,
        "kappa_undefined_reason": reason,
        "chars_agreed": tp,
        "chars_only_a": fp,
        "chars_only_b": fn,
        "chars_neither": tn,
        "excluded_references": excluded_references,
    }


# -- matrix cell drill-down -------------------------------------------------

def matrix_cell_references(
    project: Project,
    rows: list[dict[str, Any]],
    columns: list[dict[str, Any]],
    row_index: int,
    column_index: int,
    *,
    scope_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Contributing coding references/segments for one matrix cell."""
    if not (0 <= row_index < len(rows)):
        raise ValueError(f"row index out of range: {row_index}")
    if not (0 <= column_index < len(columns)):
        raise ValueError(f"column index out of range: {column_index}")
    restriction = (cases_svc.scope_restriction(project, scope_ids)
                   if scope_ids else None)
    scope_sources = (set(restriction["all_sources"])
                     if restriction is not None else None)
    ref_filter = ((lambda r: cases_svc.ref_matches_scope(r, restriction))
                  if restriction is not None else None)
    row_info = _resolve_operand(project, rows[row_index], ref_filter=ref_filter,
                                restriction=restriction)
    col_info = _resolve_operand(project, columns[column_index],
                                ref_filter=ref_filter,
                                restriction=restriction)
    row_map, col_map = row_info["refmap"], col_info["refmap"]

    out: list[dict[str, Any]] = []
    for key in sorted(set(row_map) & set(col_map)):
        source_id, region_id, ref_type, start_y, start_z = key
        if scope_sources is not None and source_id not in scope_sources:
            continue
        inter = _intersect(row_map[key], col_map[key])
        if not inter:
            continue
        where = ["r.source_id = ?"]
        params: list[Any] = [source_id]
        if region_id:
            where.append("r.region_id = ?")
            params.append(region_id)
        else:
            where.append("r.region_id IS NULL")
        if ref_type:
            where.append("COALESCE(r.ref_type, 'coding') = ?")
            params.append(ref_type)
        if start_y in (None, ""):
            where.append("r.start_y IS NULL")
        else:
            where.append("r.start_y = ?")
            params.append(int(start_y))
        if start_z in (None, ""):
            where.append("r.start_z IS NULL")
        else:
            where.append("r.start_z = ?")
            params.append(int(start_z))
        refs = project.query(
            f"""SELECT r.*, c.name AS code_name, c.hierarchical_name AS code_path,
                       i.hierarchical_name AS source_path, u.name AS author_name
                FROM coding_references r
                JOIN items c ON c.id = r.code_id
                JOIN items i ON i.id = r.source_id
                LEFT JOIN users u ON u.id = r.created_by
                WHERE {' AND '.join(where)}
                ORDER BY r.start_x, c.hierarchical_name""",
            params,
        )
        if region_id:
            reg = sources_svc.get_region(project, region_id)
            text = (reg or {}).get("text") or ""
        else:
            text = sources_svc.get_text(project, source_id)
        row_allowed_codes = row_info.get("allowed_code_ids", set())
        row_allowed_sources = row_info.get("allowed_source_ids", set())
        col_allowed_codes = col_info.get("allowed_code_ids", set())
        col_allowed_sources = col_info.get("allowed_source_ids", set())
        pure_code_pair = (row_info.get("kind") == "code"
                          and col_info.get("kind") == "code")
        row_code_col_attr = (row_info.get("kind") == "code"
                             and col_info.get("kind") == "attribute_value")
        row_attr_col_code = (row_info.get("kind") == "attribute_value"
                             and col_info.get("kind") == "code")
        for ref in refs:
            in_row = (ref["code_id"] in row_allowed_codes
                      or source_id in row_allowed_sources)
            in_col = (ref["code_id"] in col_allowed_codes
                      or source_id in col_allowed_sources)
            if pure_code_pair:
                # For code x code, both codes' references contribute to the
                # overlapping spans of the cell.
                if not (in_row or in_col):
                    continue
            elif row_code_col_attr:
                # Legacy attribute operands bind cases to dataset rows through
                # case-target refs with the same key; the contributing code
                # references are the row code's refs for that matched key.
                if not in_row:
                    continue
            elif row_attr_col_code:
                if not in_col:
                    continue
            else:
                # With a source/object operand, only references that belong to
                # both operands (row code AND column source/case, etc.) belong
                # to the cell; otherwise unrelated codes overlapping the same
                # characters would appear in the drill-down.
                if not (in_row and in_col):
                    continue
            rs = int(ref["start_x"])
            re_ = rs + int(ref["length_x"])
            segments = []
            for s, e in inter:
                lo, hi = max(rs, s), min(re_, e)
                if lo < hi:
                    segments.append({"start": lo, "length": hi - lo,
                                     "text": text[lo:hi]})
            if not segments:
                continue
            out.append({
                "reference_id": ref["id"],
                "code_id": ref["code_id"],
                "code_name": ref["code_name"],
                "code_path": ref["code_path"],
                "source_id": source_id,
                "source_path": ref["source_path"],
                "region_id": ref["region_id"],
                "ref_type": ref["ref_type"],
                "start_x": rs,
                "length_x": int(ref["length_x"]),
                "created_by": ref["created_by"],
                "author_name": ref["author_name"],
                "coded_text": "".join(seg["text"] for seg in segments),
                "segments": segments,
            })
    return {
        "row_index": row_index,
        "column_index": column_index,
        "references": out,
        "contributing_references": len(out),
        "intervals": [
            {"key": list(key), "spans": [
                {"start": s, "length": e - s}
                for s, e in _intersect(row_map[key], col_map[key])
            ]}
            for key in sorted(set(row_map) & set(col_map))
            if scope_sources is None or key[0] in scope_sources
        ],
    }


# -- human vs AI coder comparison (AI-06) ---------------------------------

def _hai_span_list(text: str, spans: list[tuple[int, int]]
                   ) -> list[dict[str, Any]]:
    return [{"start": s, "length": e - s, "text": text[s:e]}
            for s, e in spans]


def _hai_compare_unit(project: Project, source_id: str,
                      ai_intervals: list[tuple[int, int]],
                      human_intervals: list[tuple[int, int]],
                      text_len: int) -> dict[str, Any]:
    ai_merged = merge_spans(ai_intervals)
    human_merged = merge_spans(human_intervals)
    inter = _intersect(ai_merged, human_merged)
    agree = sum(e - s for s, e in inter)
    ai_chars = sum(e - s for s, e in ai_merged)
    human_chars = sum(e - s for s, e in human_merged)
    only_ai = ai_chars - agree
    only_human = human_chars - agree
    neither = max(0, text_len - agree - only_ai - only_human)
    total = agree + only_ai + only_human + neither
    if total:
        po = (agree + neither) / total
        pa = (agree + only_ai) / total
        pb = (agree + only_human) / total
        pe = pa * pb + (1 - pa) * (1 - pb)
        kappa = (po - pe) / (1 - pe) if abs(1 - pe) > 1e-12 else None
    else:
        po = 0.0
        kappa = None
    return {
        "agreement": po,
        "kappa": kappa,
        "kappa_undefined_reason": (
            None if kappa is not None
            else "no variance in this source (expected agreement = 1)"),
        "chars_agreed": agree,
        "chars_only_ai": only_ai,
        "chars_only_human": only_human,
        "chars_neither": neither,
        "chars_ai": ai_chars,
        "chars_human": human_chars,
        "ai_spans": ai_merged,
        "human_spans": human_merged,
        "agreed_spans": inter,
    }


def human_ai_comparison(
        project: Project,
        *,
        code_id: str | None = None,
        source_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Single-snapshot wrapper for human-vs-AI comparison."""
    own_tx = not project.conn.in_transaction
    if own_tx:
        project.conn.execute("BEGIN DEFERRED")
    try:
        return _human_ai_comparison_inner(
            project, code_id=code_id, source_ids=source_ids)
    finally:
        if own_tx and project.conn.in_transaction:
            try:
                project.conn.rollback()
            except Exception:
                pass


def _human_ai_comparison_inner(
        project: Project,
        *,
        code_id: str | None = None,
        source_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Compare AI-originated vs human coding side by side (Cohen's kappa).

    AI references are those with ``ai_suggestion_id`` (regardless of whether a
    human or autonomy policy confirmed them); human references are manual ones.
    Metrics use the same character-level formula as :func:`coding_comparison`.
    With ``code_id`` the comparison is for that code; without it, per-code
    comparisons are returned in ``by_code`` and the top-level figures pool the
    ``(code, source)`` units.
    """
    from ..constants import AICoder

    comparison_ids: set[str] | None = None
    if code_id is not None:
        if not isinstance(code_id, str) or not code_id.strip():
            raise ValueError("code_id must be a non-empty string")
        code_id = code_id.strip()
        item = items_svc.get(project, code_id)
        if item is None or item["type"] != "code":
            raise KeyError(f"code not found: {code_id}")
        comparison_ids = {code_id}
        if (item.get("code_role") or "theme") == "category":
            comparison_ids = {
                i for i in items_svc.subtree_ids(project, code_id)
                if (items_svc.get(project, i) or {}).get("type") == "code"}
    if source_ids is not None:
        if (not isinstance(source_ids, list) or not source_ids
                or any(not isinstance(s, str) or not s.strip()
                       for s in source_ids)):
            raise ValueError(
                "source_ids must be a non-empty list of source ids")
        if len({s.strip() for s in source_ids}) != len(source_ids):
            raise ValueError("source_ids must not contain duplicates")
        source_ids = [s.strip() for s in source_ids]
    all_sources = {
        r["item_id"] for r in project.query(
            "SELECT s.item_id FROM sources s JOIN items i ON i.id = s.item_id "
            "WHERE i.type = 'source'")
    }
    if source_ids is not None:
        unknown = [sid for sid in source_ids if sid not in all_sources]
        if unknown:
            raise ValueError(
                f"unknown or non-source source_id: {unknown[0]}")
        scope: set[str] = set(source_ids)
    else:
        scope = set(all_sources)

    def _compatible(r: Any) -> bool:
        return (
            not r["region_id"]
            and (r["ref_type"] or "coding") == "coding"
            and int(r["start_y"] or 0) == 0
            and int(r["length_y"] or 0) == 0
            and int(r["start_z"] or 0) == 0
        )

    text_cache: dict[str, str] = {}

    def _text(sid: str) -> str:
        if sid not in text_cache:
            text_cache[sid] = sources_svc.get_text(project, sid)
        return text_cache[sid]

    def _span_valid(r: Any) -> bool:
        text_len = len(_text(r["source_id"]))
        start = int(r["start_x"] or 0)
        length = int(r["length_x"] or 0)
        return 0 <= start < text_len and length > 0 \
            and start + length <= text_len

    raw_all = [dict(r) for r in project.query(
        """SELECT r.source_id, r.code_id, r.region_id, r.ref_type,
                  r.start_x, r.length_x, r.start_y, r.length_y, r.start_z,
                  r.ai_suggestion_id, c.name AS code_name,
                  c.hierarchical_name AS code_path
           FROM coding_references r JOIN items c ON c.id = r.code_id
           WHERE c.type = 'code'
           ORDER BY c.hierarchical_name, c.id, r.source_id, r.start_x, r.id""")
        if r["source_id"] in scope
        and (code_id is None or r["code_id"] in comparison_ids)]
    if code_id is None:
        # Aggregate comparison covers codes that actually have AI coding;
        # incompatible human refs in unrelated codes are not part of its scope.
        ai_code_ids = {r["code_id"] for r in raw_all
                       if r["ai_suggestion_id"] and _compatible(r)
                       and _span_valid(r)}
        raw = [r for r in raw_all if r["code_id"] in ai_code_ids]
    else:
        raw = raw_all
    compatible = [r for r in raw if _compatible(r) and _span_valid(r)]
    excluded = len(raw) - len(compatible)
    ai_rows = [r for r in compatible if r["ai_suggestion_id"]]
    human_rows = [r for r in compatible if not r["ai_suggestion_id"]]
    available_codes: dict[str, dict[str, Any]] = {}
    for row in compatible:
        available_codes.setdefault(row["code_id"], {
            "code_name": row["code_name"],
            "code_path": row["code_path"] or row["code_name"]})
    if code_id is not None:
        chosen = [code_id]
    else:
        chosen = sorted(
            {r["code_id"] for r in ai_rows},
            key=lambda cid: (
                (available_codes.get(cid) or {}).get("code_path") or "", cid))

    def _build_code_result(cid: str) -> dict[str, Any]:
        meta = available_codes.get(cid)
        if meta is None:
            item = items_svc.require(project, cid)
            meta = {"code_name": item["name"],
                    "code_path": item["hierarchical_name"] or item["name"]}
        members = (comparison_ids
                   if code_id is not None and cid == code_id else {cid})
        c_ai = [r for r in ai_rows if r["code_id"] in members]
        c_human = [r for r in human_rows if r["code_id"] in members]
        by_ai: dict[str, list[tuple[int, int]]] = {}
        by_human: dict[str, list[tuple[int, int]]] = {}
        for r in c_ai:
            by_ai.setdefault(r["source_id"], []).append(
                (r["start_x"], r["start_x"] + r["length_x"]))
        for r in c_human:
            by_human.setdefault(r["source_id"], []).append(
                (r["start_x"], r["start_x"] + r["length_x"]))
        results = []
        tp = fp = fn = tn = 0
        for sid in sorted(scope):
            text = _text(sid)
            unit = _hai_compare_unit(
                project, sid, by_ai.get(sid, []), by_human.get(sid, []),
                len(text))
            tp += unit["chars_agreed"]
            fp += unit["chars_only_ai"]
            fn += unit["chars_only_human"]
            tn += unit["chars_neither"]
            results.append({
                "source_id": sid,
                "source_name": items_svc.require(
                    project, sid)["hierarchical_name"],
                "agreement": unit["agreement"],
                "kappa": unit["kappa"],
                "kappa_undefined_reason": unit["kappa_undefined_reason"],
                "chars_agreed": unit["chars_agreed"],
                "chars_only_ai": unit["chars_only_ai"],
                "chars_only_human": unit["chars_only_human"],
                "chars_neither": unit["chars_neither"],
                "chars_ai": unit["chars_ai"],
                "chars_human": unit["chars_human"],
                "spans_ai": _hai_span_list(text, unit["ai_spans"]),
                "spans_human": _hai_span_list(text, unit["human_spans"]),
                "spans_agreed": _hai_span_list(text, unit["agreed_spans"]),
            })
        total = tp + fp + fn + tn
        reason: str | None = None
        if total:
            po = (tp + tn) / total
            pa = (tp + fp) / total
            pb = (tp + fn) / total
            pe = pa * pb + (1 - pa) * (1 - pb)
            if abs(1 - pe) > 1e-12:
                kappa = (po - pe) / (1 - pe)
            else:
                kappa = None
                reason = "expected agreement is 1 (no variance between coders)"
        else:
            po = 0.0
            kappa = None
            reason = "no text characters in the comparison scope"
        return {
            "code_id": cid,
            "code_name": meta["code_name"],
            "code_path": meta["code_path"],
            "agreement": po,
            "kappa": kappa,
            "kappa_undefined_reason": reason,
            "chars_agreed": tp,
            "chars_only_ai": fp,
            "chars_only_human": fn,
            "chars_neither": tn,
            "ai_references": len(c_ai),
            "human_references": len(c_human),
            "sources": results,
            "_totals": (tp, fp, fn, tn),
        }

    by_code = [_build_code_result(cid) for cid in chosen]
    pooled = (0, 0, 0, 0)
    for entry in by_code:
        t = entry.pop("_totals")
        pooled = tuple(a + b for a, b in zip(pooled, t))  # type: ignore[assignment]
    tp, fp, fn, tn = pooled
    total = tp + fp + fn + tn
    overall_reason: str | None = None
    if total:
        po = (tp + tn) / total
        pa = (tp + fp) / total
        pb = (tp + fn) / total
        pe = pa * pb + (1 - pa) * (1 - pb)
        if abs(1 - pe) > 1e-12:
            overall_kappa = (po - pe) / (1 - pe)
        else:
            overall_kappa = None
            overall_reason = "expected agreement is 1 (no variance between coders)"
    else:
        po = 0.0
        overall_kappa = None
        overall_reason = ("no AI-coded references in the comparison scope"
                          if code_id is None
                          else "no text characters in the comparison scope")
    out: dict[str, Any] = {
        "comparison": "human_vs_ai",
        "code_id": code_id,
        "ai_coder": {
            "id": AICoder.ID, "name": AICoder.NAME,
            "initials": AICoder.INITIALS, "color_argb": AICoder.COLOR_ARGB,
            "badge": AICoder.BADGE,
        },
        "agreement": po,
        "kappa": overall_kappa,
        "kappa_undefined_reason": overall_reason,
        "chars_agreed": tp,
        "chars_only_ai": fp,
        "chars_only_human": fn,
        "chars_neither": tn,
        "ai_references": sum(e["ai_references"] for e in by_code),
        "human_references": sum(e["human_references"] for e in by_code),
        "excluded_references": excluded,
        "by_code": by_code,
    }
    if code_id is not None:
        selected = dict(by_code[0])
        out.update(selected)
        out["by_code"] = by_code
        out["comparison"] = "human_vs_ai"
        out["ai_coder"] = {
            "id": AICoder.ID, "name": AICoder.NAME,
            "initials": AICoder.INITIALS, "color_argb": AICoder.COLOR_ARGB,
            "badge": AICoder.BADGE,
        }
        out["excluded_references"] = excluded
    return out
