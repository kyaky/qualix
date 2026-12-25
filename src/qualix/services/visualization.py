"""Sociograms (relationship / co-occurrence graphs) and hierarchy data."""

from __future__ import annotations

from collections import deque
from typing import Any

from ..constants import ItemType
from ..db import Project
from . import items as items_svc


def _brandes_betweenness(nodes: list[str], adj: dict[str, set[str]]) -> dict[str, float]:
    """Brandes' algorithm for unweighted, undirected betweenness centrality."""
    cb = {v: 0.0 for v in nodes}
    for s in nodes:
        stack: list[str] = []
        pred: dict[str, list[str]] = {w: [] for w in nodes}
        sigma = {w: 0.0 for w in nodes}
        sigma[s] = 1.0
        dist = {w: -1 for w in nodes}
        dist[s] = 0
        q: deque[str] = deque([s])
        while q:
            v = q.popleft()
            stack.append(v)
            for w in adj.get(v, ()):
                if dist[w] < 0:
                    q.append(w)
                    dist[w] = dist[v] + 1
                if dist[w] == dist[v] + 1:
                    sigma[w] += sigma[v]
                    pred[w].append(v)
        delta = {w: 0.0 for w in nodes}
        while stack:
            w = stack.pop()
            for v in pred[w]:
                if sigma[w]:
                    delta[v] += (sigma[v] / sigma[w]) * (1.0 + delta[w])
            if w != s:
                cb[w] += delta[w]
    # undirected graph: each pair counted twice
    return {v: cb[v] / 2.0 for v in nodes}


def _closeness(nodes: list[str], adj: dict[str, set[str]]) -> dict[str, float]:
    out = {}
    n = len(nodes)
    for s in nodes:
        seen = {s: 0}
        q: deque[str] = deque([s])
        while q:
            v = q.popleft()
            for w in adj.get(v, ()):
                if w not in seen:
                    seen[w] = seen[v] + 1
                    q.append(w)
        total = sum(seen.values())
        reachable = len(seen) - 1
        out[s] = (reachable / total) if total else 0.0
    return out


def relationship_graph(project: Project, scope_ids: list[str] | None = None) -> dict[str, Any]:
    """Graph of ``relationship`` links among items (optionally scoped)."""
    scope: set[str] | None = None
    if scope_ids:
        scope = set()
        for sid in scope_ids:
            scope.update(items_svc.subtree_ids(project, sid))
    rows = project.query("SELECT * FROM links WHERE kind = 'relationship'")
    adj: dict[str, set[str]] = {}
    edges: list[dict[str, Any]] = []
    nodes_set: set[str] = set()
    for r in rows:
        a, b = r["from_item_id"], r["to_item_id"]
        if scope is not None and (a not in scope or b not in scope):
            continue
        nodes_set.update((a, b))
        adj.setdefault(a, set()).add(b)
        adj.setdefault(b, set()).add(a)
        edges.append({
            "id": r["id"], "source": a, "target": b,
            "type_item_id": r["type_item_id"], "name": r["name"],
        })
    nodes = sorted(nodes_set)
    between = _brandes_betweenness(nodes, adj)
    close = _closeness(nodes, adj)
    out_nodes = []
    for nid in nodes:
        it = items_svc.require(project, nid)
        out_nodes.append({
            "id": nid, "label": it["name"], "path": it["hierarchical_name"],
            "type": it["type"],
            "degree": len(adj.get(nid, ())),
            "betweenness": between.get(nid, 0.0),
            "closeness": close.get(nid, 0.0),
        })
    return {"nodes": out_nodes, "edges": edges}


def cooccurrence_graph(project: Project, *, min_shared_sources: int = 1,
                       scope_ids: list[str] | None = None,
                       exact_source_ids: list[str] | set[str] | None = None
                       ) -> dict[str, Any]:
    """Undirected code-code graph: an edge when both codes occur in the same source.

    ``exact_source_ids`` restricts to an already-resolved exact source/memo id
    set without expanding subtree descendants (empty set means no sources).
    """
    raw_ref_rows = project.query(
        "SELECT code_id, source_id FROM coding_references")
    scope: set[str] | None = None
    if exact_source_ids is not None:
        scope = set(exact_source_ids)
    elif scope_ids:
        src_scope: set[str] = set()
        for sid in scope_ids:
            for iid in items_svc.subtree_ids(project, sid):
                src_scope.add(iid)
        scope = src_scope
    by_code: dict[str, set[str]] = {}
    ref_counts: dict[str, int] = {}
    for r in raw_ref_rows:
        if scope is not None and r["source_id"] not in scope:
            continue
        by_code.setdefault(r["code_id"], set()).add(r["source_id"])
        ref_counts[r["code_id"]] = ref_counts.get(r["code_id"], 0) + 1
    codes = sorted(by_code)
    adj: dict[str, set[str]] = {c: set() for c in codes}
    shared: dict[tuple[str, str], int] = {}
    for i, a in enumerate(codes):
        for b in codes[i + 1:]:
            n = len(by_code[a] & by_code[b])
            if n >= min_shared_sources and n > 0:
                adj[a].add(b)
                adj[b].add(a)
                shared[(a, b)] = n
    between = _brandes_betweenness(codes, adj)
    close = _closeness(codes, adj)
    nodes = []
    for cid in codes:
        it = items_svc.require(project, cid)
        nodes.append({
            "id": cid, "label": it["name"], "path": it["hierarchical_name"],
            "type": it["type"], "references": ref_counts.get(cid, 0),
            "degree": len(adj.get(cid, ())),
            "betweenness": between.get(cid, 0.0),
            "closeness": close.get(cid, 0.0),
        })
    edges = [
        {"source": a, "target": b, "weight": n}
        for (a, b), n in sorted(shared.items(), key=lambda kv: -kv[1])
    ]
    return {"nodes": nodes, "edges": edges}


def hierarchy_data(project: Project,
                   scope_ids: list[str] | None = None) -> dict[str, Any]:
    """Code hierarchy with reference/source counts, for a hierarchy chart."""
    codes = items_svc.list_by_type(project, ItemType.CODE)
    # Codes are commonly stored inside folders.  A hierarchy chart should show
    # the code tree (and not silently drop folder-nested codes), so walk up
    # through any folder ancestors to the nearest code parent.
    code_ids = {c["id"] for c in codes}
    parents = {
        r["id"]: r["parent_id"]
        for r in project.query("SELECT id, parent_id FROM items")
    }

    def nearest_code_parent(code_id: str) -> str | None:
        seen: set[str] = {code_id}
        parent = parents.get(code_id)
        while parent and parent not in seen:
            if parent in code_ids:
                return parent
            seen.add(parent)
            parent = parents.get(parent)
        return None

    children: dict[str | None, list[dict[str, Any]]] = {}
    for c in codes:
        children.setdefault(nearest_code_parent(c["id"]), []).append(c)
    scoped_refs: list[dict[str, Any]] | None = None
    if scope_ids:
        from . import cases as cases_svc
        restriction = cases_svc.scope_restriction(project, scope_ids)
        scoped_refs = []
        if restriction is not None:
            scope_sources = restriction["all_sources"]
            for row in project.query("SELECT * FROM coding_references"):
                r = dict(row)
                if r.get("source_id") not in scope_sources:
                    continue
                if cases_svc.ref_matches_scope(r, restriction):
                    scoped_refs.append(r)
    if scoped_refs is None:
        counts = {
            r["code_id"]: (r["refs"], r["sources"])
            for r in project.query(
                """SELECT code_id, COUNT(*) AS refs, COUNT(DISTINCT source_id) AS sources
                   FROM coding_references GROUP BY code_id"""
            )
        }
    else:
        by_code: dict[str, tuple[int, set[str]]] = {}
        for r in scoped_refs:
            refs_n, srcs_n = by_code.get(r["code_id"], (0, set()))
            srcs_n.add(r["source_id"])
            by_code[r["code_id"]] = (refs_n + 1, srcs_n)
        counts = {cid: (n, len(srcs))
                  for cid, (n, srcs) in by_code.items()}
    from . import coding as coding_svc
    stats = coding_svc.codebook_stats(project, refs=scoped_refs)

    def build(parent_id: str | None) -> list[dict[str, Any]]:
        out = []
        for c in children.get(parent_id, []):
            refs, srcs = counts.get(c["id"], (0, 0))
            st = stats.get(c["id"]) or {}
            own = st.get("own") or {}
            roll = st.get("rollup") or {}
            out.append({
                "id": c["id"], "name": c["name"],
                "references": own.get("references", refs),
                "sources": own.get("sources", srcs),
                "role": c.get("code_role") or "theme",
                "aggregate": bool(c.get("aggregate")),
                "rollup_references": roll.get("references", refs),
                "rollup_sources": roll.get("sources", srcs),
                "children": build(c["id"]),
            })
        return out

    return {"roots": build(None)}


# -- Visualization API foundation (GAP-VIZ-02/08/09) ----------------------

VIZ_VERSION = 1
VIZ_LIMITS = {
    "max_nodes": 200, "max_rows": 200, "max_cols": 200,
    "max_excerpts": 200, "max_cluster_items": 100,
    "max_word_tree_nodes": 500, "max_word_tree_hits": 5000,
    "max_context_chars": 500,
}
VIZ_METRICS = ("references", "sources", "characters", "coverage")
VIZ_KINDS = (
    "code_frequency", "code_by_group", "hierarchy", "cooccurrence", "cluster",
    "word_cloud", "word_tree", "network", "compare",
)


def _audit_seq(project: Project) -> int:
    try:
        value = project.scalar("SELECT COALESCE(MAX(seq), 0) FROM event_log")
        return int(value or 0)
    except Exception:  # noqa: BLE001
        return 0


def viz_envelope(project: Project, kind: str, *, title: str,
                 data: dict[str, Any],
                 table: dict[str, Any] | None = None,
                 metric: str | None = None,
                 warnings: list[str] | None = None,
                 semantics: dict[str, Any] | None = None,
                 extra_meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build the shared visualisation response envelope (§7.1)."""
    from . import privacy_guard as privacy_guard_svc
    meta: dict[str, Any] = {
        "title": title,
        "semantics": semantics or {"scope": "project"},
        "coder": "all",
        "privacy_revision": privacy_guard_svc.privacy_revision(project),
        "audit_seq": _audit_seq(project),
        "truncated": False,
        "omitted_count": 0,
        "warnings": list(warnings or []),
        "limits": {"max_rows": VIZ_LIMITS["max_rows"],
                   "max_cols": VIZ_LIMITS["max_cols"],
                   "max_nodes": VIZ_LIMITS["max_nodes"]},
    }
    if metric is not None:
        meta["metric"] = metric
    if extra_meta:
        meta.update(extra_meta)
    if table is None:
        table = {"caption": title, "columns": [], "rows": []}
    return {"kind": kind, "version": VIZ_VERSION, "meta": meta,
            "table": table, "data": data}


def _flatten_tree(nodes: list[dict[str, Any]], depth: int = 0
                  ) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for node in nodes:
        rows.append({"id": node.get("id"), "label": node.get("name"),
                     "depth": depth,
                     "references": node.get("references"),
                     "sources": node.get("sources"),
                     "rollup_references": node.get("rollup_references"),
                     "rollup_sources": node.get("rollup_sources")})
        rows.extend(_flatten_tree(node.get("children") or [], depth + 1))
    return rows


def hierarchy_envelope(project: Project, *, scope_ids: list[str] | None = None
                       ) -> dict[str, Any]:
    raw = hierarchy_data(project, scope_ids=scope_ids)
    flat = _flatten_tree(raw.get("roots") or [])
    totals = {
        "codes": len(flat),
        "references": sum(int(r.get("references") or 0) for r in flat),
        "sources": sum(int(r.get("sources") or 0) for r in flat),
    }
    data = {"roots": raw.get("roots") or [], "flat": flat, "totals": totals}
    table = {
        "caption": "Code hierarchy",
        "columns": [
            {"key": "label", "label": "Code", "kind": "text"},
            {"key": "depth", "label": "Depth", "kind": "number"},
            {"key": "references", "label": "References", "kind": "number"},
            {"key": "sources", "label": "Sources", "kind": "number"},
        ],
        "rows": [{k: r.get(k) for k in
                  ("id", "label", "depth", "references", "sources")}
                 for r in flat],
    }
    return viz_envelope(
        project, "hierarchy", title="Code hierarchy", data=data, table=table,
        metric="references",
        semantics={"scope": "project" if not scope_ids else "selection",
                   "rollup": "tree"})


def cooccurrence_envelope(project: Project, *,
                          scope_ids: list[str] | None = None
                          ) -> dict[str, Any]:
    raw = cooccurrence_graph(project, scope_ids=scope_ids)
    nodes = raw.get("nodes") or []
    edges = raw.get("edges") or []
    table = {
        "caption": "Code co-occurrence pairs",
        "columns": [
            {"key": "source", "label": "Code A", "kind": "text"},
            {"key": "target", "label": "Code B", "kind": "text"},
            {"key": "weight", "label": "Shared sources", "kind": "number"},
        ],
        "rows": [{"source": e.get("source"), "target": e.get("target"),
                  "weight": e.get("weight")} for e in edges],
    }
    return viz_envelope(
        project, "cooccurrence", title="Code co-occurrence",
        data={"nodes": nodes, "edges": edges,
              "totals": {"nodes": len(nodes), "edges": len(edges)}},
        table=table,
        semantics={"scope": "project" if not scope_ids else "selection",
                   "level": "document"})


def network_envelope(project: Project, *, mode: str = "relationships",
                     scope_ids: list[str] | None = None) -> dict[str, Any]:
    if mode == "cooccurrence":
        raw = cooccurrence_graph(project, scope_ids=scope_ids)
        kind = "network"
        title = "Code co-occurrence network"
    elif mode == "relationships":
        raw = relationship_graph(project, scope_ids=scope_ids)
        kind = "network"
        title = "Relationship network"
    else:
        raise ValueError(
            "mode must be one of: relationships, cooccurrence")
    nodes = raw.get("nodes") or []
    edges = raw.get("edges") or []
    table = {
        "caption": title,
        "columns": [
            {"key": "id", "label": "Node", "kind": "text"},
            {"key": "label", "label": "Label", "kind": "text"},
            {"key": "degree", "label": "Degree", "kind": "number"},
            {"key": "betweenness", "label": "Betweenness", "kind": "number"},
            {"key": "closeness", "label": "Closeness", "kind": "number"},
        ],
        "rows": [{k: n.get(k) for k in
                  ("id", "label", "degree", "betweenness", "closeness")}
                 for n in nodes],
    }
    return viz_envelope(
        project, kind, title=title,
        data={"mode": mode, "nodes": nodes, "edges": edges,
              "totals": {"nodes": len(nodes), "edges": len(edges)}},
        table=table,
        semantics={"mode": mode,
                   "scope": "project" if not scope_ids else "selection"},
        extra_meta={"mode": mode})


def word_cloud(project: Project, *, scope_ids: list[str] | None = None,
               min_length: int = 1, max_words: int = 100,
               use_stop_words: bool = True) -> dict[str, Any]:
    from . import search as search_svc
    if isinstance(min_length, bool) or not isinstance(min_length, int) \
            or not 1 <= min_length <= 100:
        raise ValueError("min_length must be an integer between 1 and 100")
    if isinstance(max_words, bool) or not isinstance(max_words, int) \
            or not 1 <= max_words <= 5000:
        raise ValueError("max_words must be an integer between 1 and 5000")
    wf = search_svc.word_frequency(
        project, scope_ids=scope_ids, min_length=min_length,
        max_words=max_words, use_stop_words=use_stop_words)
    words = [dict(w) for w in wf["words"]]
    max_count = max((w["count"] for w in words), default=0)
    for w in words:
        w["scale"] = (w["count"] / max_count) if max_count else 0.0
    data = {"words": words, "total_words": wf["total_words"],
            "distinct_words": wf["distinct_words"],
            "source_count": wf["source_count"]}
    table = {
        "caption": "Word frequency",
        "columns": [
            {"key": "word", "label": "Word", "kind": "text"},
            {"key": "count", "label": "Count", "kind": "number"},
            {"key": "percent", "label": "Percent", "kind": "number"},
        ],
        "rows": [{"word": w["word"], "count": w["count"],
                  "percent": w.get("percent", 0.0)} for w in words],
    }
    return viz_envelope(
        project, "word_cloud", title="Word cloud",
        data=data, table=table, metric="word_count",
        semantics={"scope": "project" if not scope_ids else "selection",
                   "min_length": min_length},
        extra_meta={"min_length": min_length, "max_words": max_words})


def options(project: Project) -> dict[str, Any]:
    from . import privacy_guard as privacy_guard_svc
    return {
        "kinds": list(VIZ_KINDS),
        "metrics": list(VIZ_METRICS),
        "limits": dict(VIZ_LIMITS),
        "chart_notes": {
            "cooccurrence": "Co-occurrence counts shared sources per code pair.",
            "cluster": "Cluster analysis is exploratory similarity grouping only.",
            "coverage": "Coverage is coded characters divided by scope characters.",
        },
        "envelope_version": VIZ_VERSION,
        "privacy_revision": privacy_guard_svc.privacy_revision(project),
        "audit_seq": _audit_seq(project),
    }
