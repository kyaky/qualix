"""GAP-CBOOK-12: codebook/coding scale indexes, query plans and benchmarks."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from qualix.db import Project, new_id
from qualix.services import audit, codebook

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "bench_codebook.py"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _plan(project: Project, sql: str, params: tuple = ()) -> str:
    return " ".join(str(r["detail"]) for r in project.query(
        "EXPLAIN QUERY PLAN " + sql, params))


def test_performance_indexes_exist_and_query_plans(tmp_path):
    p = Project.create(tmp_path / "idx.qlx", "Indexes")
    try:
        idx = {r["name"] for r in p.query(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        for name in ("idx_ref_identity", "idx_ref_source_region",
                     "idx_items_code_tree", "idx_items_parent_type",
                     "idx_fw_summaries_pair", "idx_suggestions_code",
                     "idx_set_members_item"):
            assert name in idx, f"missing index {name}"
        assert "idx_ref_identity" in _plan(
            p, "SELECT * FROM coding_references WHERE code_id=? AND "
               "source_id=? AND start_x=? AND length_x=? AND ref_type='coding'",
            ("c", "s", 0, 1))
        assert "idx_ref_source_region" in _plan(
            p, "SELECT * FROM coding_references WHERE source_id=? AND "
               "region_id=? ORDER BY start_x", ("s", "r"))
        assert "idx_items_parent_type" in _plan(
            p, "SELECT * FROM items WHERE parent_id=? AND type='code' "
               "ORDER BY ordinal", ("p",))
        assert "idx_suggestions_code" in _plan(
            p, "SELECT * FROM ai_suggestions WHERE code_id=? AND status='suggested'",
            ("c",))
        assert "idx_set_members_item" in _plan(
            p, "SELECT * FROM set_members WHERE item_id=?", ("i",))
    finally:
        p.close()


def test_missing_performance_index_is_repaired_on_write_open(tmp_path):
    path = tmp_path / "repair.qlx"
    p = Project.create(path, "Repair")
    p.execute("DROP INDEX idx_ref_identity")
    p.conn.commit()
    p.close()
    with pytest.raises(ValueError, match="indexes"):
        Project.open(path, readonly=True)
    p = Project.open(path)
    try:
        idx = {r["name"] for r in p.query(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        assert "idx_ref_identity" in idx
        assert p.self_check()["ok"] is True
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 0
    finally:
        p.close()


def _seed_scale(path: Path, codes: int, refs: int, sources: int = 40):
    from scripts.bench_codebook import build_scale_project
    return build_scale_project(path, codes=codes, refs=refs, sources=sources)


def test_tree_summary_and_merge_at_modest_scale(tmp_path):
    p, source_code, target_code = _seed_scale(
        tmp_path / "scale.qlx", codes=300, refs=2000, sources=40)
    try:
        t = time.perf_counter()
        tree = codebook.tree(p)
        elapsed = time.perf_counter() - t
        assert tree["total"] == 300
        assert tree["codes_total"] == 300
        assert elapsed < 5.0, f"tree too slow at 300 codes/2k refs: {elapsed:.2f}s"
        t = time.perf_counter()
        from qualix.services import coding
        summary = coding.code_summary(p)
        assert len(summary) == 300
        assert time.perf_counter() - t < 5.0
        # Merge source into target; references reassign in bulk.
        target_before = p.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE code_id = ?",
            (target_code,))
        t = time.perf_counter()
        res = codebook.delete_code(
            p, source_code, strategy="promote_children",
            reassign_to=target_code, child_conflict="rename")
        merge_elapsed = time.perf_counter() - t
        assert res["detail"]["reassigned_references"] > 0
        assert merge_elapsed < 10.0, f"merge too slow: {merge_elapsed:.2f}s"
        moved = p.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE code_id = ?",
            (target_code,))
        assert moved == target_before + res["detail"]["reassigned_references"]
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_split_dedupe_bulk_contract(tmp_path):
    # A split of a code with duplicate/overlapping refs still produces valid
    # clones after the performance refactor (correctness lock).
    p = Project.create(tmp_path / "split.qlx", "Split")
    try:
        from qualix.services import coding, codebook as cb, sources
        src = sources.add_text(p, "S", "alpha beta gamma delta")
        parent = coding.create_code(p, "Parent")
        coding.code_span(p, parent["id"], src["item_id"], 0, 5)
        coding.code_span(p, parent["id"], src["item_id"], 6, 4)
        res = cb.split_code(
            p, parent["id"],
            new_codes=[{"name": "Child A"}, {"name": "Child B"}],
            mode="category", default="first")
        assert res.get("created") is not None or res.get("new_codes")
        code_names = {r["name"] for r in p.query(
            "SELECT name FROM items WHERE type='code'")}
        assert {"Parent", "Child A", "Child B"} <= code_names
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_benchmark_script_json_output(tmp_path):
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--codes", "40", "--refs", "200",
         "--sources", "8", "--no-split", "--json"],
        capture_output=True, text=True, timeout=120,
        cwd=str(ROOT))
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["codes"] == 40
    assert data["references"] == 200
    assert data["tree_nodes"] == 40
    assert data["tree_seconds"] >= 0
    assert "merge_seconds" in data
    assert "summary_codes" in data


def test_frontend_virtualization_and_highlight_optimization_contracts():
    cb = (ROOT / "frontend" / "src" / "CodebookPanel.tsx").read_text(
        encoding="utf-8")
    assert "tableVirtual" in cb and "treeVirtual" in cb
    assert "sortedTableRows.length > 200" in cb
    assert "filteredFlat.length <= 300" in cb
    assert "codebook-table-virtual" in cb and "codebook-tree-virtual" in cb
    assert "OVERSCAN" in cb and "cb-spacer" in cb
    cp = (ROOT / "frontend" / "src" / "CodingPanel.tsx").read_text(
        encoding="utf-8")
    assert "const hasAstral" in cp
    assert "bmap" in cp and "toU16" in cp
    assert "const readerNodes = useMemo" in cp
    # The old per-offset Array.from conversion must not be used inside render.
    start = cp.index("function renderHighlighted(")
    end = cp.index("function errorText(", start)
    body = cp[start:end]
    assert "Array.from(text)" not in body
    ai = (ROOT / "frontend" / "src" / "AIPanel.tsx").read_text(encoding="utf-8")
    assert "CodePicker" in ai and "policy-allowed-codes" in ai
    assert "include_code_descriptions" in ai
