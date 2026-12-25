"""Native dataset materialization from complete bridge payloads.

Unit tests build a synthetic ``complete`` dataset entry (same contract the
PowerShell bridge emits).  The optional real-sample test runs when
``QUALIX_NVIVO_SAMPLE`` points at a real ``.nvp`` file.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from qualix.db import Project
from qualix.importers.legacy_project import import_legacy_export
from qualix.services import coding, datasets, queries
from qualix.namecodec import encode_text


def _guid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _payload():
    cls = _guid(2)
    case = _guid(10)
    case2 = _guid(11)
    code = _guid(20)
    anchor = "13a2528d-d07e-4694-a2d7-1cd677eb5fc1"
    items = [
        {"Id": _guid(1), "TypeId": "0", "Name": "Files",
         "HierarchicalName": "Files", "CreatedDate": "2023-01-01T00:00:00",
         "ModifiedDate": "2023-01-01T00:00:00"},
        {"Id": case, "TypeId": "62", "Name": encode_text("1001"),
         "ParentItem_Id": "", "HierarchicalName": "Cases\\1001",
         "CreatedDate": "2023-01-01T00:00:00",
         "ModifiedDate": "2023-01-01T00:00:00"},
        {"Id": case2, "TypeId": "62", "Name": encode_text("1002"),
         "ParentItem_Id": "", "HierarchicalName": "Cases\\1002",
         "CreatedDate": "2023-01-01T00:00:00",
         "ModifiedDate": "2023-01-01T00:00:00"},
        {"Id": code, "TypeId": "16", "Name": "Theme",
         "HierarchicalName": "Codes\\Theme",
         "CreatedDate": "2023-01-01T00:00:00",
         "ModifiedDate": "2023-01-01T00:00:00"},
        {"Id": anchor, "TypeId": "48", "Name": "Native survey",
         "HierarchicalName": "Files\\Native survey",
         "CreatedDate": "2023-01-01T00:00:00",
         "ModifiedDate": "2023-01-01T00:00:00"},
        {"Id": _guid(90), "TypeId": "14", "Name": "Result node",
         "HierarchicalName": "Results\\Result node",
         "CreatedDate": "2023-01-01T00:00:00",
         "ModifiedDate": "2023-01-01T00:00:00"},
    ]
    sources = [
        {"Item_Id": anchor, "TypeId": "48", "PlainText": None, "LengthX": "0",
         "LengthY": "2", "LengthZ": "2", "ModifiedDate": "2023-01-01T00:00:00",
         "MetaData": (
             '<DatasetColumns xmlns="http://qsr.com.au/XMLSchema.xsd">'
             '<Column><Property Key="DisplayName" Value="Respondent ID"/>'
             '<Property Key="DisplayOrder" Value="0"/>'
             '<Property Key="DataType" Value="String"/></Column>'
             '<Column><Property Key="DisplayName" Value="Answer"/>'
             '<Property Key="DisplayOrder" Value="1"/>'
             '<Property Key="DataType" Value="CodeableString"/></Column>'
             "</DatasetColumns>")},
    ]
    extended = [
        {"Item_Id": anchor,
         "Properties": (
             '<Properties xmlns="http://qsr.com.au/XMLSchema.xsd">'
             '<Property Key="SurveyImportClassificationId" Value="'
             f'{cls.upper()}'
             '"/><Property Key="SurveyImportCaseLocationId" Value=""/>'
             '<Property Key="SurveyImportRespondentColumnIndex" Value="0"/>'
             "</Properties>")},
    ]
    rows = [
        {"RowId": 1, "Column0": "1001", "Column1": "Great service"},
        {"RowId": 2, "Column0": "1002", "Column1": None},
    ]
    datasets_entry = {
        "name": f"Dataset_{anchor}", "source_id": anchor, "row_count": 2,
        "complete": True,
        "columns": ["RowId", "Column0", "Column1", "ModifiedDate"],
        "column_info": [
            {"name": "RowId", "data_type": "int"},
            {"name": "Column0", "data_type": "nvarchar"},
            {"name": "Column1", "data_type": "nvarchar"},
            {"name": "ModifiedDate", "data_type": "datetime"},
        ],
        "rows": rows,
        "sample_rows": rows[:50],
    }
    cls_item = {
        "Id": cls, "TypeId": "52", "Name": "Respondents",
        "HierarchicalName": "Classifications\\Respondents",
        "CreatedDate": "2023-01-01T00:00:00",
        "ModifiedDate": "2023-01-01T00:00:00"}
    items.append(cls_item)
    roles = [
        {"Item1_Id": case, "TypeId": "14", "Item2_Id": cls, "Tag": None},
        {"Item1_Id": case2, "TypeId": "14", "Item2_Id": cls, "Tag": None},
    ]
    refs = [
        {"Id": _guid(30), "Node_Item_Id": code, "Source_Item_Id": anchor,
         "ReferenceTypeId": 0, "StartX": 0, "LengthX": 13, "EndX": 13,
         "StartY": 1, "LengthY": 0, "EndY": 1, "StartZ": 1, "OfX": 13,
         "CreatedDate": "2023-01-01T00:00:00",
         "ModifiedDate": "2023-01-01T00:00:00"},
        {"Id": _guid(31), "Node_Item_Id": case, "Source_Item_Id": anchor,
         "ReferenceTypeId": 0, "StartX": 0, "LengthX": 13, "EndX": 13,
         "StartY": 1, "LengthY": 0, "EndY": 1, "StartZ": 1, "OfX": 13,
         "CreatedDate": "2023-01-01T00:00:00",
         "ModifiedDate": "2023-01-01T00:00:00"},
        {"Id": _guid(32), "Node_Item_Id": code, "Source_Item_Id": anchor,
         "ReferenceTypeId": 4, "StartX": -1, "LengthX": 0, "EndX": -1,
         "StartY": -1, "LengthY": 0, "EndY": -1, "StartZ": 1, "OfX": None,
         "CreatedDate": "2023-01-01T00:00:00",
         "ModifiedDate": "2023-01-01T00:00:00"},
        {"Id": _guid(33), "Node_Item_Id": _guid(90), "Source_Item_Id": anchor,
         "ReferenceTypeId": 0, "StartX": 0, "LengthX": 5, "EndX": 5,
         "StartY": 1, "LengthY": 0, "EndY": 1, "StartZ": 1, "OfX": 13,
         "CreatedDate": "2023-01-01T00:00:00",
         "ModifiedDate": "2023-01-01T00:00:00"},
    ]
    return {
        "project": [{"Id": "proj", "Title": "Native datasets"}],
        "users": [{"Id": _guid(99), "Name": "Researcher"}],
        "items": items, "sources": sources, "extended_items": extended,
        "coding_references": refs, "roles": roles, "links": [],
        "annotations": [], "queries": [], "matrices": [],
        "regions": [], "categories": [], "search_folders": [],
        "framework_matrices": [], "event_log": [], "datasets": [datasets_entry],
    }


def test_complete_dataset_materializes_response_sources_cases_and_refs(tmp_path):
    p = Project.create(tmp_path / "native-ds.qlx", "Native")
    try:
        rep = import_legacy_export(p, _payload())
        assert rep["datasets_created"] == 1
        assert rep["dataset_rows"] == 2
        assert rep["dataset_columns"] == 2
        assert rep["dataset_codable_columns"] == 1
        assert rep["dataset_classifying_columns"] == 1
        assert rep["dataset_response_sources"] == 2
        assert rep["dataset_cell_regions"] == 1  # row 2 answer is null
        assert rep["dataset_cases_matched"] == 2
        assert rep["dataset_cases_unmatched_rows"] == 0
        assert rep["dataset_direct_attribute_matches"] == 0  # no attributes here
        assert rep["dataset_cell_references"] == 2
        assert rep["dataset_whole_column_references"] == 1
        assert rep["dataset_row_payloads"] == 2
        assert rep["skipped_references"] == 1
        assert rep["skipped_reference_reasons"] == {
            "unmapped_target_type:14": 1}
        assert p.self_check()["ok"] is True

        anchor = p.scalar("SELECT source_id FROM datasets")
        ds = datasets.get_dataset(p, anchor)
        assert ds["layout"] == "per_response"
        assert ds["row_count"] == 2 and ds["column_count"] == 2
        assert [r["identifier"] for r in ds["rows"]] == ["1001", "1002"]
        assert all(r["case_id"] and r["source_id"] for r in ds["rows"])
        cols = {c["name"]: c for c in ds["columns"]}
        assert cols["Column0"]["role"] == "classifying"
        assert cols["Column1"]["role"] == "codable"
        assert cols["Column1"]["question_text"] == "Answer"
        payloads = [dict(r) for r in p.query(
            "SELECT row_index, native_row_id, values_json FROM dataset_row_payloads "
            "ORDER BY row_index")]
        assert [r["native_row_id"] for r in payloads] == ["1", "2"]
        import json as _json
        assert _json.loads(payloads[0]["values_json"]) == ["1001", "Great service"]
        assert _json.loads(payloads[1]["values_json"]) == ["1002", None]

        row0 = ds["rows"][0]
        text = p.scalar(
            "SELECT plain_text FROM sources WHERE item_id = ?",
            (row0["source_id"],))
        assert text == "Answer: Great service"
        regions = list(p.query(
            "SELECT * FROM regions WHERE source_id = ? ORDER BY start_x",
            (row0["source_id"],)))
        assert len(regions) == 1 and regions[0]["kind"] == "cell"
        assert regions[0]["text"] == "Great service"

        # Cell references resolve on the response source/region.
        ref = p.query_one(
            "SELECT * FROM coding_references WHERE id = ?", (_guid(30),))
        assert ref["source_id"] == row0["source_id"]
        assert ref["region_id"] == regions[0]["id"]
        assert ref["ref_type"] == "coding"
        assert coding.coded_text(p, dict(ref)) == "Great service"
        # Case reference keeps the case as target on the same cell.
        case_ref = p.query_one(
            "SELECT * FROM coding_references WHERE id = ?", (_guid(31),))
        assert case_ref["code_id"] == _guid(10)
        assert case_ref["source_id"] == row0["source_id"]
        # Whole-column structural reference stays on the anchor.
        wc = p.query_one(
            "SELECT * FROM coding_references WHERE id = ?", (_guid(32),))
        assert wc["source_id"] == anchor
        assert wc["ref_type"] == "rows"
        assert wc["region_id"] is None and wc["start_y"] is None
        assert wc["start_z"] == 1
        # Undo/redo restores datasets exactly (payloads serialize fine).
        from qualix.services import audit
        assert audit.undo_last(p)["undone"] is True
        assert p.scalar("SELECT COUNT(*) FROM datasets") == 0
        assert p.scalar("SELECT COUNT(*) FROM dataset_rows") == 0
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 0
        assert p.self_check()["ok"] is True
        assert audit.redo_last(p)["redone"] is True
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 3
        assert p.self_check()["ok"] is True

        # Dataset anchor scope resolves response sources.
        scoped = queries.sources_for_scope(p, [anchor])
        assert len(scoped) == 2
        # Row coding via the canonical cases service resolves the response.
        from qualix.services import cases as cases_svc
        row_source = cases_svc.dataset_row_source(p, anchor, 1)
        assert row_source == ds["rows"][1]["source_id"]
    finally:
        p.close()


def test_preview_only_dataset_keeps_legacy_import_path(tmp_path):
    payload = _payload()
    entry = payload["datasets"][0]
    entry.pop("complete")
    entry.pop("rows")
    payload["coding_references"] = [
        r for r in payload["coding_references"] if r["Id"] == _guid(30)]
    p = Project.create(tmp_path / "preview.qlx", "Preview")
    try:
        rep = import_legacy_export(p, payload)
        assert rep.get("datasets_created", 0) == 0
        assert p.scalar("SELECT COUNT(*) FROM datasets") == 0
        # Historical path: the reference stays on the dataset anchor as-is.
        ref = p.query_one(
            "SELECT source_id, start_y FROM coding_references WHERE id = ?",
            (_guid(30),))
        assert ref["start_y"] == 1
        assert ref["source_id"] == payload["datasets"][0]["source_id"].lower()
    finally:
        p.close()


def test_qdpx_projects_cell_and_whole_column_references(tmp_path):
    from qualix.services import qdpx
    src = Project.create(tmp_path / "qdpx-src.qlx", "QDPX src")
    try:
        import_legacy_export(src, _payload())
        report = qdpx.export_loss_report(src)
        by = {x["entity"]: x for x in report["items"]}
        assert by["coding_references.cell_projected"]["count"] == 1
        assert by["coding_references.region_bound"]["count"] == 1
        assert by["coding_references.extension_only"]["count"] == 1
        archive = tmp_path / "native-ds.qdpx"
        qdpx.export_qdpx(src, archive)
        dst = Project.create(tmp_path / "qdpx-dst.qlx", "QDPX dst")
        try:
            counts = qdpx.import_qdpx(dst, archive)
            assert counts["coding_references"] == 3
            assert counts["codes"] >= 1
            assert dst.self_check()["ok"] is True
            # Standard projected code reference keeps its readable quote.
            std = dst.query_one(
                "SELECT r.*, s.plain_text FROM coding_references r "
                "JOIN sources s ON s.item_id = r.source_id "
                "JOIN items i ON i.id = r.code_id WHERE i.type = 'code' "
                "AND r.ref_type = 'coding' AND r.start_z IS NULL LIMIT 1")
            assert std["plain_text"][std["start_x"]:std["start_x"] + std["length_x"]] == "Great service"
            # Case-target cell evidence and the structural whole-column
            # reference round-trip through the extension.
            assert dst.scalar(
                "SELECT COUNT(*) FROM coding_references r JOIN items i "
                "ON i.id = r.code_id WHERE i.type = 'case'") == 1
            whole = dst.query_one(
                "SELECT * FROM coding_references WHERE ref_type = 'rows'")
            assert whole["start_y"] is None and whole["start_z"] == 1
        finally:
            dst.close()
    finally:
        src.close()


def test_dataset_row_payloads_are_purged_on_withdrawal(tmp_path):
    from qualix.services import privacy
    p = Project.create(tmp_path / "withdraw.qlx", "Withdraw")
    try:
        import_legacy_export(p, _payload())
        assert p.scalar("SELECT COUNT(*) FROM dataset_row_payloads") == 2
        sid = p.scalar("SELECT source_id FROM dataset_rows WHERE row_index = 0")
        privacy.withdraw_sources(p, [sid], reason="test withdrawal")
        remaining = [dict(r) for r in p.query(
            "SELECT row_index, values_json FROM dataset_row_payloads")]
        assert [r["row_index"] for r in remaining] == [1]
        assert "Great service" not in remaining[0]["values_json"]
        assert "Great service" not in (p.scalar(
            "SELECT group_concat(forward || inverse, '') FROM command_journal") or "")
        assert p.scalar(
            "SELECT COUNT(*) FROM dataset_rows WHERE row_index = 0") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


@pytest.mark.skipif(not os.environ.get("QUALIX_NVIVO_SAMPLE"),
                    reason="set QUALIX_NVIVO_SAMPLE to a real .nvp file")
def test_real_sample_dataset_gates(tmp_path):
    from qualix.importers.nvp_project import import_nvp_project
    src = Path(os.environ["QUALIX_NVIVO_SAMPLE"])
    p = Project.create(tmp_path / "real-ds.qlx", "Placeholder")
    try:
        rep = import_nvp_project(p, src)
        assert rep["dataset_rows"] == 519
        assert rep["dataset_columns"] == 25
        assert rep["dataset_codable_columns"] == 6
        assert rep["dataset_classifying_columns"] == 19
        assert rep["dataset_response_sources"] == 519
        assert rep["dataset_cases_matched"] == 519
        assert rep["dataset_cases_unmatched_rows"] == 0
        assert rep["dataset_cell_references"] == 6312
        assert rep["dataset_whole_column_references"] == 6
        assert rep["dataset_span_adjusted"] == 52
        assert rep["coding_references"] == 6318
        assert rep["skipped_reference_reasons"] == {"unmapped_target_type:14": 11147}
        anchor = p.scalar("SELECT source_id FROM datasets")
        scoped = queries.sources_for_scope(p, [anchor])
        assert len(scoped) == 519
        assert p.self_check()["ok"] is True
    finally:
        p.close()
