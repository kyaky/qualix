#!/usr/bin/env python3
"""Benchmark codebook scale operations (GAP-CBOOK-12).

Builds a synthetic project directly in a temporary directory (never in the
repository) with N codes, M sources and K coding references, then times the
codebook tree, summary, merge and split hot paths.

Examples:
    python scripts/bench_codebook.py
    python scripts/bench_codebook.py --codes 2000 --refs 100000 --json
    python scripts/bench_codebook.py --codes 300 --refs 5000 --json
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
try:
    sys.path.insert(0, str(ROOT))
except Exception:
    pass

from qualix.db import Project  # noqa: E402
from qualix.services import codebook, coding  # noqa: E402

NOW = "2026-01-01T00:00:00Z"


def build_scale_project(path: Path, *, codes: int, refs: int,
                        sources: int = 100) -> tuple[Project, str, str]:
    p = Project.create(path, "Codebook benchmark")
    code_ids: list[str] = []
    roots: list[str] = []
    n_roots = max(1, min(20, codes))
    for i in range(n_roots):
        cid = str(uuid.uuid4())
        roots.append(cid)
        code_ids.append(cid)
        p.execute(
            "INSERT INTO items(id,type,name,parent_id,ordinal,"
            "hierarchical_name,created_at,modified_at,code_role) "
            "VALUES (?, 'code', ?, NULL, ?, ?, ?, ?, 'theme')",
            (cid, f"Root {i}", i, f"Root {i}", NOW, NOW))
    for i in range(n_roots, codes):
        cid = str(uuid.uuid4())
        parent = roots[i % n_roots]
        code_ids.append(cid)
        p.execute(
            "INSERT INTO items(id,type,name,parent_id,ordinal,"
            "hierarchical_name,created_at,modified_at,code_role) "
            "VALUES (?, 'code', ?, ?, ?, ?, ?, ?, 'theme')",
            (cid, f"Code {i}", parent, i,
             f"Root {i % n_roots}\\Code {i}", NOW, NOW))
    src_ids: list[str] = []
    for i in range(sources):
        sid = str(uuid.uuid4())
        src_ids.append(sid)
        p.execute(
            "INSERT INTO items(id,type,name,created_at,modified_at) "
            "VALUES (?, 'source', ?, ?, ?)",
            (sid, f"Source {i}", NOW, NOW))
        p.execute(
            "INSERT INTO sources(item_id,format,plain_text,metadata,"
            "word_count,char_count,modified_at) "
            "VALUES (?, 'text', ?, '{}', 10, 2400, ?)",
            (sid, "x" * 2400, NOW))
    rows = []
    for i in range(refs):
        # Unique (source, start_x) identity so the merge benchmark exercises
        # the non-duplicate bulk path.
        src = src_ids[i % sources]
        start = (i // sources) % 500 + (i % 3) * 600
        rows.append((str(uuid.uuid4()), code_ids[i % max(1, codes)],
                     src, start, NOW, NOW))
    if rows:
        p.conn.executemany(
            "INSERT INTO coding_references(id,code_id,source_id,ref_type,"
            "start_x,length_x,created_at,modified_at) "
            "VALUES (?,?,?, 'coding', ?, 20, ?, ?)", rows)
    p.conn.commit()
    return p, code_ids[0], code_ids[min(1, len(code_ids) - 1)]


def run_benchmark(*, codes: int, refs: int, sources: int,
                  do_merge: bool = True, do_split: bool = True) -> dict:
    results: dict = {"codes": codes, "references": refs, "sources": sources}
    with tempfile.TemporaryDirectory(prefix="qualix-bench-") as td:
        path = Path(td) / "bench.qlx"
        p, source_code, target_code = build_scale_project(
            path, codes=codes, refs=refs, sources=sources)
        try:
            t = time.perf_counter()
            tree = codebook.tree(p)
            results["tree_seconds"] = round(time.perf_counter() - t, 4)
            results["tree_nodes"] = tree["total"]
            t = time.perf_counter()
            summary = coding.code_summary(p)
            results["summary_seconds"] = round(time.perf_counter() - t, 4)
            results["summary_codes"] = len(summary)
            if do_merge and target_code and source_code != target_code:
                t = time.perf_counter()
                res = codebook.delete_code(
                    p, source_code, strategy="promote_children",
                    reassign_to=target_code, child_conflict="rename")
                results["merge_seconds"] = round(time.perf_counter() - t, 4)
                results["merge_reassigned"] = int(
                    (res.get("detail") or {}).get("reassigned_references", 0))
                results["merge_duplicates"] = int(
                    (res.get("detail") or {}).get(
                        "deleted_duplicate_references", 0))
            if do_split and codes > 2:
                # Split a small sample of references from a surviving code.
                import sqlite3
                victim = p.query_one(
                    "SELECT id FROM items WHERE type='code' AND id != ? "
                    "ORDER BY id LIMIT 1", (target_code,))
                if victim is not None:
                    try:
                        t = time.perf_counter()
                        codebook.split_code(
                            p, victim["id"],
                            new_codes=[{"name": "Bench child A"},
                                       {"name": "Bench child B"}],
                            mode="category", default="first")
                        results["split_seconds"] = round(
                            time.perf_counter() - t, 4)
                    except Exception as exc:  # report, do not hide benchmark error
                        results["split_error"] = type(exc).__name__ + ": " + str(exc)
        finally:
            p.close()
    return results


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--codes", type=int, default=300)
    ap.add_argument("--refs", type=int, default=5000)
    ap.add_argument("--sources", type=int, default=100)
    ap.add_argument("--no-merge", action="store_true")
    ap.add_argument("--no-split", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    out = run_benchmark(
        codes=args.codes, refs=args.refs, sources=args.sources,
        do_merge=not args.no_merge, do_split=not args.no_split)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        for key, value in out.items():
            print(f"{key}: {value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
