"""Reduced-scale regression for the native dataset benchmark and replay."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_benchmark_import_delete_undo_redo_flags(tmp_path):
    out = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "bench_nvivo_datasets.py"),
         "--rows", "400", "--columns", "25", "--codable", "6",
         "--refs", "4000", "--json"],
        capture_output=True, text=True, cwd=str(ROOT), timeout=120,
        env={**__import__("os").environ, "PYTHONPATH": str(ROOT / "src")},
    )
    assert out.returncode == 0, out.stderr[-2000:]
    data = json.loads(out.stdout)
    assert data["counts_match"] is True
    assert data["self_check_ok"] is True
    assert data["audit_chain_ok"] is True
    assert data["undo_ok"] is True and data["redo_ok"] is True
    assert data["undo_matches_baseline"] is True
    assert data["redo_matches_import"] is True
    assert data["delete_ok"] is True
    assert data["delete_undo_ok"] is True and data["delete_redo_ok"] is True
    assert data["delete_undo_matches_import"] is True
    assert data["delete_redo_matches_deleted"] is True
    assert data["final_restore_matches_import"] is True
    assert data["withdraw_ok"] is True
    assert data["withdraw_journal_scrubbed"] is True
    assert data["counts"]["dataset_rows"] == 400
    assert data["counts"]["dataset_cell_regions"] == 2400
    assert data["counts"]["dataset_cell_references"] == 4000
    assert data["counts"]["dataset_cases_matched"] == 400
