"""Deterministic synthetic benchmark for native dataset import scale.

Builds a complete bridge-equivalent payload (rows x columns, codable cells and
coding references), runs the shared legacy importer, and reports phase timings,
JSON/journal/database sizes and traced peak memory.

Examples:
    PYTHONPATH=src python scripts/bench_nvivo_datasets.py
    PYTHONPATH=src python scripts/bench_nvivo_datasets.py --rows 10000 --refs 100000 --json
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from qualix.db import Project  # noqa: E402
from qualix.importers.legacy_project import import_legacy_export  # noqa: E402
from qualix.namecodec import encode_text  # noqa: E402

ANCHOR = "13a2528d-d07e-4694-a2d7-1cd677eb5fc1"
CLS = "00000000-0000-0000-0000-000000000002"


def _build_payload(rows: int, columns: int, codable: int, refs: int) -> dict:
    if columns < 1 or codable < 1 or codable > columns:
        raise SystemExit("require 1 <= codable <= columns")
    codable_ordinals = list(range(columns - codable, columns))
    meta_parts = []
    column_info = [{"name": "RowId", "data_type": "int"}]
    col_names = []
    for i in range(columns):
        name = f"Column{i}"
        col_names.append(name)
        column_info.append({
            "name": name,
            "data_type": "nvarchar" if i >= columns - codable else "nvarchar",
        })
        dtype = "CodeableString" if i >= columns - codable else "String"
        meta_parts.append(
            f'<Column><Property Key="DisplayName" Value="Question {i}"/>'
            f'<Property Key="DisplayOrder" Value="{i}"/>'
            f'<Property Key="DataType" Value="{dtype}"/></Column>')
    column_info.append({"name": "ModifiedDate", "data_type": "datetime"})

    dataset_rows = []
    answer_text = "Synthetic answer cell text for benchmark coverage. " * 2
    for idx in range(1, rows + 1):
        row = {"RowId": idx, "Column0": f"R{idx:06d}"}
        for i in range(1, columns):
            row[f"Column{i}"] = answer_text if i in codable_ordinals else f"v{i}"
        row["ModifiedDate"] = "2023-01-01T00:00:00.000"
        dataset_rows.append(row)

    refs_list = []
    per_row = refs // max(1, rows)
    remainder = refs % max(1, rows)
    r = 0
    target = "00000000-0000-0000-0000-000000000020"
    for idx in range(1, rows + 1):
        row_quota = max(1, per_row + (1 if idx <= remainder else 0)) if refs else 0
        for k in range(row_quota):
            if r >= refs:
                break
            z = codable_ordinals[k % len(codable_ordinals)]
            cell = dataset_rows[idx - 1][f"Column{z}"]
            start = 0 if k % 2 == 0 else 5
            length = min(20, len(cell) - start)
            refs_list.append({
                "Id": f"10000000-0000-0000-0000-{r:012d}",
                "Node_Item_Id": target, "Source_Item_Id": ANCHOR,
                "ReferenceTypeId": 0, "StartX": start, "LengthX": length,
                "EndX": start + length, "StartY": idx, "LengthY": 0,
                "EndY": idx, "StartZ": z, "OfX": len(cell),
                "CreatedDate": "2023-01-01T00:00:00",
                "ModifiedDate": "2023-01-01T00:00:00",
            })
            r += 1
        if r >= refs:
            break
    items = [
        {"Id": "00000000-0000-0000-0000-000000000001", "TypeId": "0",
         "Name": "Files", "HierarchicalName": "Files",
         "CreatedDate": "2023-01-01T00:00:00",
         "ModifiedDate": "2023-01-01T00:00:00"},
        {"Id": CLS, "TypeId": "52", "Name": "Respondents",
         "HierarchicalName": "Classifications\\Respondents",
         "CreatedDate": "2023-01-01T00:00:00",
         "ModifiedDate": "2023-01-01T00:00:00"},
        {"Id": target, "TypeId": "16", "Name": "Theme",
         "HierarchicalName": "Codes\\Theme",
         "CreatedDate": "2023-01-01T00:00:00",
         "ModifiedDate": "2023-01-01T00:00:00"},
        {"Id": ANCHOR, "TypeId": "48", "Name": "Benchmark survey",
         "HierarchicalName": "Files\\Benchmark survey",
         "CreatedDate": "2023-01-01T00:00:00",
         "ModifiedDate": "2023-01-01T00:00:00"},
    ]
    for idx in range(1, rows + 1):
        items.append({
            "Id": f"20000000-0000-0000-0000-{idx:012d}", "TypeId": "62",
            "Name": encode_text(f"R{idx:06d}"),
            "HierarchicalName": encode_text(f"Cases\\R{idx:06d}"),
            "CreatedDate": "2023-01-01T00:00:00",
            "ModifiedDate": "2023-01-01T00:00:00"})
    roles = [
        {"Item1_Id": f"20000000-0000-0000-0000-{idx:012d}", "TypeId": "14",
         "Item2_Id": CLS, "Tag": None}
        for idx in range(1, rows + 1)]
    return {
        "project": [{"Id": "p", "Title": "Benchmark"}],
        "users": [], "items": items,
        "sources": [{
            "Item_Id": ANCHOR, "TypeId": "48", "PlainText": None,
            "LengthX": "0", "LengthY": str(rows), "LengthZ": str(columns),
            "ModifiedDate": "2023-01-01T00:00:00",
            "MetaData": (
                '<DatasetColumns xmlns="http://qsr.com.au/XMLSchema.xsd">'
                + "".join(meta_parts) + "</DatasetColumns>"),
        }],
        "extended_items": [{
            "Item_Id": ANCHOR,
            "Properties": (
                '<Properties xmlns="http://qsr.com.au/XMLSchema.xsd">'
                '<Property Key="SurveyImportClassificationId" Value="'
                f'{CLS.upper()}"/>'
                '<Property Key="SurveyImportRespondentColumnIndex" Value="0"/>'
                "</Properties>")}],
        "coding_references": refs_list, "roles": roles, "links": [],
        "annotations": [], "queries": [], "matrices": [], "regions": [],
        "categories": [], "search_folders": [], "framework_matrices": [],
        "event_log": [],
        "datasets": [{
            "name": f"Dataset_{ANCHOR}", "source_id": ANCHOR,
            "row_count": rows, "complete": True,
            "columns": ["RowId", *col_names, "ModifiedDate"],
            "column_info": column_info,
            "rows": dataset_rows, "sample_rows": dataset_rows[:5],
        }],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--rows", type=int, default=10000)
    ap.add_argument("--columns", type=int, default=25)
    ap.add_argument("--codable", type=int, default=6)
    ap.add_argument("--refs", type=int, default=100000)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-trace", action="store_true",
                    help="skip tracemalloc allocation tracing (for untraced timing)")
    args = ap.parse_args()
    t0 = time.perf_counter()

    def progress(label: str) -> None:
        if os.environ.get("QUALIX_BENCH_PROGRESS"):
            print(f"[bench {time.perf_counter() - t0:.1f}s] {label}",
                  file=sys.stderr, flush=True)
    payload = _build_payload(args.rows, args.columns, args.codable, args.refs)
    t_build = time.perf_counter() - t0
    compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    json_bytes = len(compact.encode("utf-8"))
    del compact
    with tempfile.TemporaryDirectory(prefix="qualix-bench-") as td:
        path = Path(td) / "bench.qlx"
        proj = Project.create(path, "Benchmark")
        def fingerprint():
            rows = {}
            for tbl in ("items", "sources", "regions", "coding_references",
                        "datasets", "dataset_rows", "dataset_row_payloads",
                        "dataset_row_attributes"):
                rows[tbl] = int(proj.scalar(
                    f"SELECT COUNT(*) FROM {tbl}") or 0)
            return rows

        sqlite_limit = None
        try:
            sqlite_limit = proj.conn.getlimit(
                sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
        except Exception:
            pass
        try:
            baseline = fingerprint()
            tracing = not args.no_trace
            if tracing:
                tracemalloc.start()
            t1 = time.perf_counter()
            report = import_legacy_export(proj, payload)
            t_import = time.perf_counter() - t1
            progress("import complete")
            if tracing:
                current, peak = tracemalloc.get_traced_memory()
                tracemalloc.stop()
            else:
                peak = 0
            journal_bytes = int(proj.scalar(
                "SELECT COALESCE(SUM(length(CAST(forward AS BLOB)) + "
                "length(CAST(inverse AS BLOB))), 0) FROM command_journal") or 0)
            db_bytes = path.stat().st_size
            ok = proj.self_check()["ok"]
            imported = fingerprint()
            from qualix.services import audit, items as items_svc, privacy
            t_undo = time.perf_counter()
            undo = audit.undo_last(proj)
            undo_seconds = time.perf_counter() - t_undo
            after_undo = fingerprint()
            progress("import undo complete")
            t_redo = time.perf_counter()
            redo = audit.redo_last(proj)
            redo_seconds = time.perf_counter() - t_redo
            after_redo = fingerprint()
            progress("import redo complete")
            # Explicit dataset-anchor deletion (separate from import undo).
            t_del = time.perf_counter()
            items_svc.delete(proj, ANCHOR)
            delete_seconds = time.perf_counter() - t_del
            after_delete = fingerprint()
            progress("dataset delete complete")
            t_del_undo = time.perf_counter()
            delete_undo = audit.undo_last(proj)
            delete_undo_seconds = time.perf_counter() - t_del_undo
            after_delete_undo = fingerprint()
            t_del_redo = time.perf_counter()
            delete_redo = audit.redo_last(proj)
            delete_redo_seconds = time.perf_counter() - t_del_redo
            after_delete_redo = fingerprint()
            final_undo = audit.undo_last(proj)
            after_final_undo = fingerprint()
            progress("delete undo/redo/undo complete")
            # Withdraw one restored response: its row/payload and journal
            # content must disappear while the rest of the dataset survives.
            resp0 = proj.scalar(
                "SELECT source_id FROM dataset_rows WHERE dataset_id = ? "
                "AND row_index = 0", (ANCHOR,))
            withdrawn_payload = proj.scalar(
                "SELECT values_json FROM dataset_row_payloads WHERE dataset_id = ? "
                "AND row_index = 0", (ANCHOR,)) or ""
            t_withdraw = time.perf_counter()
            privacy.withdraw_sources(
                proj, [resp0] if resp0 else [], reason="benchmark")
            withdraw_seconds = time.perf_counter() - t_withdraw
            after_withdraw = fingerprint()
            progress("withdrawal complete")
            journal_scrubbed = True
            if withdrawn_payload:
                hits = proj.scalar(
                    "SELECT COUNT(*) FROM command_journal "
                    "WHERE instr(forward, ?) > 0 OR instr(inverse, ?) > 0",
                    (withdrawn_payload, withdrawn_payload)) or 0
                journal_scrubbed = int(hits) == 0
            audit_ok = bool(audit.verify_chain(proj)["ok"])
            check_after = proj.self_check()["ok"]
        finally:
            proj.close()
    out = {
        "params": {"rows": args.rows, "columns": args.columns,
                   "codable": args.codable, "refs": args.refs},
        "build_seconds": round(t_build, 3),
        "import_seconds": round(t_import, 3),
        "undo_seconds": round(undo_seconds, 3),
        "redo_seconds": round(redo_seconds, 3),
        "undo_redo_seconds": round(undo_seconds + redo_seconds, 3),
        "delete_seconds": round(delete_seconds, 3),
        "delete_undo_seconds": round(delete_undo_seconds, 3),
        "delete_redo_seconds": round(delete_redo_seconds, 3),
        "withdraw_seconds": round(withdraw_seconds, 3),
        "sqlite_variable_limit": sqlite_limit,
        "payload_json_bytes": json_bytes,
        "journal_bytes": journal_bytes,
        "db_bytes": db_bytes,
        "traced_peak_bytes": peak,
        "tracemalloc_enabled": tracing,
        "counts": {
            "dataset_rows": report.get("dataset_rows"),
            "dataset_cell_regions": report.get("dataset_cell_regions"),
            "dataset_cell_references": report.get("dataset_cell_references"),
            "dataset_cases_matched": report.get("dataset_cases_matched"),
        },
        "self_check_ok": ok and check_after,
        "audit_chain_ok": audit_ok,
        "undo_ok": bool(undo and undo.get("undone")),
        "redo_ok": bool(redo and redo.get("redone")),
        "undo_matches_baseline": after_undo == baseline,
        "redo_matches_import": after_redo == imported,
        "delete_ok": bool(
            delete_seconds >= 0
            and after_delete.get("dataset_rows") == 0
            and after_delete.get("dataset_row_payloads") == 0
            and after_delete.get("dataset_row_attributes") == 0),
        "delete_undo_ok": bool(delete_undo and delete_undo.get("undone")),
        "delete_redo_ok": bool(delete_redo and delete_redo.get("redone")),
        "delete_undo_matches_import": after_delete_undo == imported,
        "delete_redo_matches_deleted": after_delete_redo == after_delete,
        "final_restore_matches_import": bool(final_undo and final_undo.get("undone"))
            and after_final_undo == imported,
        "withdraw_ok": bool(
            resp0
            and after_withdraw.get("dataset_rows") == args.rows - 1
            and after_withdraw.get("dataset_row_payloads") == args.rows - 1
            and journal_scrubbed),
        "withdraw_journal_scrubbed": journal_scrubbed,
        "counts_match": imported.get("dataset_rows") == args.rows
            and imported.get("regions") == args.rows * args.codable
            and imported.get("coding_references") == args.refs
            and imported.get("dataset_row_payloads") == args.rows,
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))
    if not (out["self_check_ok"] and out["audit_chain_ok"] and out["undo_ok"]
            and out["redo_ok"] and out["undo_matches_baseline"]
            and out["redo_matches_import"] and out["delete_ok"]
            and out["delete_undo_ok"] and out["delete_redo_ok"]
            and out["delete_undo_matches_import"]
            and out["delete_redo_matches_deleted"]
            and out["final_restore_matches_import"]
            and out["withdraw_ok"]
            and out["counts_match"]):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
