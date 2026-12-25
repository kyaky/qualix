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
        grid = datasets.dataset_grid(p, anchor, limit=50)
        assert grid["supported"] is True and grid["total_rows"] == 519
        assert len(grid["columns"]) == 25
        assert len(grid["rows"]) == 50 and grid["has_more"] is True
        cols = {c["ordinal"]: c for c in grid["columns"]}
        assert cols[0]["is_identifier"] is True
        assert cols[15]["role"] == "codable"
        assert cols[15]["whole_column_refs"] == 1
        row0 = grid["rows"][0]
        assert row0["row_mode"] == "not_recorded"
        assert row0["navigation_allowed"] is True
        cell15 = [c for c in row0["cells"] if c["ordinal"] == 15][0]
        assert cell15["state"] == "value" and cell15["display_value"]
        assert cell15["code_refs"] >= 0 and cell15["case_refs"] >= 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()

def _payload_with_attributes():
    import copy
    from qualix.namecodec import encode_text
    payload = copy.deepcopy(_payload())
    cls = _guid(2)
    case, case2 = _guid(10), _guid(11)
    attr = _guid(40)
    note_attr = _guid(43)
    score_vals = [_guid(41), _guid(42)]
    note_val = _guid(44)
    payload["items"].extend([
        {"Id": attr, "TypeId": "20", "Name": encode_text("Score"),
         "HierarchicalName": "Classifications\\Respondents\\Score",
         "CreatedDate": "2023-01-01T00:00:00",
         "ModifiedDate": "2023-01-01T00:00:00"},
        {"Id": note_attr, "TypeId": "20", "Name": encode_text("Note"),
         "HierarchicalName": "Classifications\\Respondents\\Note",
         "CreatedDate": "2023-01-01T00:00:00",
         "ModifiedDate": "2023-01-01T00:00:00"},
        {"Id": score_vals[0], "TypeId": "21", "Name": encode_text("5"),
         "HierarchicalName": "S", "CreatedDate": "2023-01-01T00:00:00",
         "ModifiedDate": "2023-01-01T00:00:00"},
        {"Id": score_vals[1], "TypeId": "21", "Name": encode_text("7"),
         "HierarchicalName": "S", "CreatedDate": "2023-01-01T00:00:00",
         "ModifiedDate": "2023-01-01T00:00:00"},
        {"Id": note_val, "TypeId": "21", "Name": encode_text("keep me"),
         "HierarchicalName": "N", "CreatedDate": "2023-01-01T00:00:00",
         "ModifiedDate": "2023-01-01T00:00:00"},
    ])
    payload["extended_items"].extend([
        {"Item_Id": attr,
         "Properties": ('<Properties xmlns="http://qsr.com.au/XMLSchema.xsd">'
                        '<Property Key="DataType" Value="1"/></Properties>')},
    ])
    payload["roles"].extend([
        {"Item1_Id": attr, "TypeId": "13", "Item2_Id": cls, "Tag": 0},
        {"Item1_Id": note_attr, "TypeId": "13", "Item2_Id": cls, "Tag": 1},
        {"Item1_Id": attr, "TypeId": "6", "Item2_Id": score_vals[0], "Tag": 0},
        {"Item1_Id": attr, "TypeId": "6", "Item2_Id": score_vals[1], "Tag": 1},
        {"Item1_Id": note_attr, "TypeId": "6", "Item2_Id": note_val, "Tag": 0},
        {"Item1_Id": case, "TypeId": "7", "Item2_Id": score_vals[0], "Tag": 0},
        {"Item1_Id": case2, "TypeId": "7", "Item2_Id": score_vals[1], "Tag": 0},
        {"Item1_Id": case, "TypeId": "7", "Item2_Id": note_val, "Tag": 0},
    ])
    payload["sources"][0]["MetaData"] = (
        '<DatasetColumns xmlns="http://qsr.com.au/XMLSchema.xsd">'
        '<Column><Property Key="DisplayName" Value="Respondent ID"/>'
        '<Property Key="DisplayOrder" Value="0"/>'
        '<Property Key="DataType" Value="String"/></Column>'
        '<Column><Property Key="DisplayName" Value="Score"/>'
        '<Property Key="DisplayOrder" Value="1"/>'
        '<Property Key="DataType" Value="Integer"/></Column>'
        '<Column><Property Key="DisplayName" Value="Answer"/>'
        '<Property Key="DisplayOrder" Value="2"/>'
        '<Property Key="DataType" Value="CodeableString"/></Column>'
        "</DatasetColumns>")
    payload["sources"][0]["LengthZ"] = "3"
    entry = payload["datasets"][0]
    entry["columns"] = ["RowId", "Column0", "Column1", "Column2", "ModifiedDate"]
    entry["column_info"] = [
        {"name": "RowId", "data_type": "int"},
        {"name": "Column0", "data_type": "nvarchar"},
        {"name": "Column1", "data_type": "int"},
        {"name": "Column2", "data_type": "nvarchar"},
        {"name": "ModifiedDate", "data_type": "datetime"},
    ]
    rows = [
        {"RowId": 1, "Column0": "1001", "Column1": "5", "Column2": "Great service"},
        {"RowId": 2, "Column0": "1002", "Column1": "7", "Column2": None},
    ]
    entry["rows"] = rows
    entry["sample_rows"] = rows
    # Cell references now target codable Column2.
    for ref in payload["coding_references"]:
        if ref.get("StartZ") == 1:
            ref["StartZ"] = 2
    return payload


def test_typed_attributes_and_dataset_row_provenance(tmp_path):
    p = Project.create(tmp_path / "attrs.qlx", "Attrs")
    try:
        rep = import_legacy_export(p, _payload_with_attributes())
        assert rep["attributes_typed"] == 1
        assert rep.get("attributes_special_value_fallback", 0) == 0
        assert rep["dataset_row_attributes"] == 2
        assert rep["dataset_direct_attribute_matches"] == 1
        attrs = {r["name"]: r for r in p.query(
            "SELECT name, data_type, id FROM attributes")}
        assert attrs["Score"]["data_type"] == "integer"
        assert attrs["Note"]["data_type"] == "text"
        vals = {r["value_text"]: r for r in p.query(
            "SELECT value_text, value_number, item_id FROM attribute_values")}
        assert vals["5"]["value_number"] == 5.0
        assert vals["7"]["value_number"] == 7.0
        prov = [dict(r) for r in p.query(
            "SELECT dataset_id, row_index, attribute_id, value_id "
            "FROM dataset_row_attributes ORDER BY row_index")]
        assert [r["row_index"] for r in prov] == [0, 1]
        assert all(r["attribute_id"] == attrs["Score"]["id"] for r in prov)
        diags = rep["dataset_diagnostics"]
        assert any(d.get("code") == "dataset_attribute_provenance_incomplete"
                   and d.get("count") == 1 for d in diags)
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_withdrawal_removes_response_derived_value_but_keeps_case_and_unrelated(tmp_path):
    from qualix.services import privacy
    p = Project.create(tmp_path / "attrs-withdraw.qlx", "Withdraw")
    try:
        import_legacy_export(p, _payload_with_attributes())
        case_a, case_b = _guid(10), _guid(11)
        resp = p.scalar("SELECT source_id FROM dataset_rows WHERE row_index = 0")
        resp2 = p.scalar("SELECT source_id FROM dataset_rows WHERE row_index = 1")
        # Keep case_a alive through a surviving explicit link to the other
        # response so withdrawal must remove only response-derived values.
        now = "2023-01-02T00:00:00Z"
        p.execute(
            "INSERT INTO case_source_links(id, case_id, source_id, link_kind, "
            "created_at, modified_at) VALUES (?,?,?,?,?,?)",
            ("link-keep-case", case_a, resp2, "whole", now, now))
        privacy.withdraw_sources(p, [resp], reason="withdraw response")
        assert p.scalar("SELECT COUNT(*) FROM items WHERE id = ?", (case_a,)) == 1
        remaining = {(r["item_id"], r["value_text"]) for r in p.query(
            "SELECT item_id, value_text FROM attribute_values")}
        # Response-derived Score value for the withdrawn row is gone; the
        # surviving case's unrelated Note value and the other row survive.
        assert (case_a, "5") not in remaining
        assert (case_b, "7") in remaining
        assert (case_a, "keep me") in remaining
        assert p.scalar("SELECT COUNT(*) FROM dataset_row_attributes") == 1
        assert p.scalar("SELECT COUNT(*) FROM dataset_row_payloads") == 1
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_resolve_cell_span_units_and_narrow_overhang():
    from qualix.importers.nvp_datasets import DatasetSpanError, resolve_cell_span
    plain = "abcdef"
    assert resolve_cell_span(plain, start_x=1, length_x=2, of_x=6) == {
        "start_x": 1, "length_x": 2, "unit": "cp", "adjusted": False, "of_x": 6}
    # Verified +4 whole-cell overhang only when OfX is explicit and exact.
    adj = resolve_cell_span(plain, start_x=0, length_x=10, of_x=6)
    assert adj["adjusted"] is True and adj["length_x"] == 6
    for bad_len, of_x in ((7, 6), (11, 6), (10, None)):
        with pytest.raises(DatasetSpanError):
            resolve_cell_span(plain, start_x=0, length_x=bad_len, of_x=of_x)
    # Astral text: native UTF-16 boundaries convert to code points.
    text = "a\U0001F600b"  # cp len 3, utf16 len 4
    span = resolve_cell_span(text, start_x=1, length_x=2, of_x=4)
    assert span["unit"] == "utf16"
    assert text[span["start_x"]:span["start_x"] + span["length_x"]] == "\U0001F600"
    # Missing OfX cannot distinguish units on astral text.
    with pytest.raises(DatasetSpanError) as exc:
        resolve_cell_span(text, start_x=0, length_x=1, of_x=None)
    assert exc.value.reason == "dataset_offset_unit_ambiguous"
    # Boundary splitting a surrogate pair is rejected.
    with pytest.raises(DatasetSpanError) as exc:
        resolve_cell_span(text, start_x=2, length_x=1, of_x=4)
    assert exc.value.reason == "dataset_offset_splits_surrogate"


def test_dataset_validation_failures_unavailable_or_unbound(tmp_path):
    import copy
    # Duplicate native RowId rejects the complete dataset; references do not
    # fall through to the generic anchor importer.
    bad = copy.deepcopy(_payload())
    bad["datasets"][0]["rows"][1]["RowId"] = 1
    p = Project.create(tmp_path / "dup-row.qlx", "Dup row")
    try:
        rep = import_legacy_export(p, bad)
        assert rep["datasets_created"] == 0
        assert rep["skipped_datasets"] == 1
        assert rep["skipped_reference_reasons"].get("dataset_unavailable") == 3
        assert p.scalar("SELECT COUNT(*) FROM datasets") == 0
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()
    # Duplicate respondent identifiers leave every occurrence unbound.
    dup_id = copy.deepcopy(_payload())
    dup_id["datasets"][0]["rows"][1]["Column0"] = "1001"
    p = Project.create(tmp_path / "dup-id.qlx", "Dup id")
    try:
        rep = import_legacy_export(p, dup_id)
        assert rep["dataset_duplicate_identifiers"] == 2
        assert rep["dataset_cases_matched"] == 0
        assert p.scalar("SELECT COUNT(*) FROM dataset_rows WHERE case_id IS NOT NULL") == 0
    finally:
        p.close()
    # Missing classification membership never widens to all project cases.
    no_members = copy.deepcopy(_payload())
    no_members["roles"] = []
    p = Project.create(tmp_path / "no-members.qlx", "No members")
    try:
        rep = import_legacy_export(p, no_members)
        assert rep["dataset_cases_matched"] == 0
        assert any(d.get("code") == "dataset_classification_members_missing"
                   for d in rep["dataset_diagnostics"])
        assert p.scalar("SELECT COUNT(*) FROM dataset_rows WHERE case_id IS NOT NULL") == 0
    finally:
        p.close()

def test_dataset_grid_privacy_states_pagination_and_withdrawal(tmp_path):
    from qualix.services import datasets as datasets_svc, privacy
    p = Project.create(tmp_path / "grid.qlx", "Grid")
    try:
        import_legacy_export(p, _payload_with_attributes())
        anchor = p.scalar("SELECT source_id FROM datasets")
        grid = datasets_svc.dataset_grid(p, anchor)
        assert grid["supported"] is True
        assert grid["layout"] == "per_response"
        assert grid["total_rows"] == 2 and grid["has_more"] is False
        cols = {c["ordinal"]: c for c in grid["columns"]}
        assert cols[0]["is_identifier"] is True
        assert cols[1]["role"] == "classifying"
        assert cols[2]["role"] == "codable"
        assert cols[2]["whole_column_refs"] == 1
        assert "values_json" not in str(grid)
        row0 = grid["rows"][0]
        assert row0["row_index"] == 0 and row0["label"] == "Row 1"
        assert row0["row_mode"] == "not_recorded"
        assert row0["navigation_allowed"] is True
        cells0 = {c["ordinal"]: c for c in row0["cells"]}
        # Identifier and snapshot-derived classifying values are withheld
        # without an active analysis consent; live codable evidence is shown.
        assert cells0[0]["state"] == "restricted" and cells0[0]["display_value"] == ""
        assert cells0[1]["state"] == "restricted" and cells0[1]["display_value"] == ""
        assert cells0[2]["state"] == "value"
        assert cells0[2]["display_value"] == "Great service"
        assert cells0[2]["code_refs"] == 1 and cells0[2]["case_refs"] == 1
        assert cells0[2]["navigation_allowed"] is True
        assert cells0[2]["region_id"]

        # Active analysis consent unlocks masked snapshot values.
        resp0 = p.scalar("SELECT source_id FROM dataset_rows WHERE row_index = 0")
        privacy.create_consent(
            p, participant_code="P01", participant_name="Alice Secret",
            purposes=["analysis"], source_ids=[resp0])
        grid = datasets_svc.dataset_grid(p, anchor)
        row0 = grid["rows"][0]
        assert row0["row_mode"] == "consented"
        cells0 = {c["ordinal"]: c for c in row0["cells"]}
        assert cells0[1]["state"] == "value" and cells0[1]["display_value"] == "5"
        assert cells0[0]["state"] == "restricted"
        # Pagination keeps stable row indices.
        page = datasets_svc.dataset_grid(p, anchor, limit=1, offset=1)
        assert page["total_rows"] == 2 and page["has_more"] is False
        assert [r["row_index"] for r in page["rows"]] == [1]
        assert datasets_svc.dataset_grid(p, anchor, limit=1, offset=0)["has_more"] is True
        with pytest.raises(ValueError):
            datasets_svc.dataset_grid(p, anchor, limit=500)

        # Pending consent restricts values and disables navigation.
        privacy.update_consent(p, privacy.list_consents(p)[0]["id"],
                               status="pending")
        grid = datasets_svc.dataset_grid(p, anchor)
        row0 = grid["rows"][0]
        assert row0["row_mode"] == "pending"
        assert row0["navigation_allowed"] is False
        assert row0["source_id"] is None and row0["case_id"] is None
        assert all(c["state"] == "restricted" for c in row0["cells"])

        # Withdrawal removes the row entirely.
        privacy.withdraw_sources(p, [resp0], reason="withdraw")
        grid = datasets_svc.dataset_grid(p, anchor)
        assert grid["total_rows"] == 1
        assert [r["row_index"] for r in grid["rows"]] == [1]
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_dataset_grid_unsupported_layout(tmp_path):
    from qualix.services import datasets as datasets_svc
    p = Project.create(tmp_path / "grid-single.qlx", "Grid single")
    try:
        import_legacy_export(p, _payload())
        anchor = p.scalar("SELECT source_id FROM datasets")
        p.execute("UPDATE datasets SET layout = 'single' WHERE source_id = ?", (anchor,))
        grid = datasets_svc.dataset_grid(p, anchor)
        assert grid["supported"] is False and grid["layout"] == "single"
        assert grid["rows"] == []
    finally:
        p.close()



def test_dataset_grid_api_is_no_store_and_paginated(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app
    path = tmp_path / "grid-api.qlx"
    p = Project.create(path, "Grid API")
    try:
        import_legacy_export(p, _payload_with_attributes())
        anchor = p.scalar("SELECT source_id FROM datasets")
    finally:
        p.close()
    client = TestClient(create_app(path))
    r = client.get(f"/api/v1/datasets/{anchor}/grid?limit=1&offset=0")
    assert r.status_code == 200, r.text
    assert r.headers.get("cache-control") == "no-store"
    body = r.json()
    assert body["supported"] is True and body["total_rows"] == 2
    assert body["has_more"] is True and len(body["rows"]) == 1
    assert body["privacy_revision"] == 0
    assert "values_json" not in r.text
    r2 = client.get(f"/api/datasets/{anchor}/grid?limit=1&offset=1")
    assert r2.status_code == 200
    assert [row["row_index"] for row in r2.json()["rows"]] == [1]
    assert client.get(f"/api/v1/datasets/{anchor}/grid?limit=500").status_code == 400

    # Column pagination preserves original ordinals and reports totals.
    full = client.get(f"/api/v1/datasets/{anchor}/grid").json()
    total_cols = full["total_columns"]
    assert total_cols >= 2 and full["has_more_columns"] is False
    c0 = client.get(
        f"/api/v1/datasets/{anchor}/grid?column_offset=0&column_limit=1").json()
    assert len(c0["columns"]) == 1 and c0["has_more_columns"] is True
    assert c0["total_columns"] == total_cols
    assert c0["columns"][0]["ordinal"] == full["columns"][0]["ordinal"]
    assert [c["ordinal"] for c in c0["rows"][0]["cells"]] == [c0["columns"][0]["ordinal"]]
    c1 = client.get(
        f"/api/v1/datasets/{anchor}/grid?column_offset=1&column_limit=1").json()
    assert c1["has_more_columns"] is (total_cols > 2)
    assert c1["columns"][0]["ordinal"] == full["columns"][1]["ordinal"]
    assert [c["ordinal"] for c in c1["rows"][0]["cells"]] == [c1["columns"][0]["ordinal"]]
    # Invalid column parameters are rejected, not coerced.
    for query in ("column_offset=-1", "column_offset=2147483648",
                  "column_limit=0", "column_limit=201",
                  "column_offset=x", "column_limit=x"):
        assert client.get(
            f"/api/v1/datasets/{anchor}/grid?{query}").status_code == 400, query
    assert client.get(
        f"/api/v1/datasets/{anchor}/grid?column_limit=").status_code == 200

def test_dataset_grid_rejects_inconsistent_row_mapping_under_other_consent(tmp_path):
    from qualix.services import datasets as datasets_svc, privacy
    p = Project.create(tmp_path / "grid-consent-owner.qlx", "Grid owner")
    try:
        import_legacy_export(p, _payload_with_attributes())
        anchor = p.scalar("SELECT source_id FROM datasets")
        resp1 = p.scalar("SELECT source_id FROM dataset_rows WHERE row_index = 1")
        privacy.create_consent(
            p, participant_code="P99", purposes=["analysis"], source_ids=[resp1])
        # Corrupt row 0 to point at row 1's response: its own snapshot value
        # must not be revealed under another respondent's consent.
        p.execute("UPDATE dataset_rows SET source_id = ? WHERE dataset_id = ? "
                  "AND row_index = 0", (resp1, anchor))
        grid = datasets_svc.dataset_grid(p, anchor)
        row0 = grid["rows"][0]
        assert row0["row_mode"] == "unavailable"
        assert row0["navigation_allowed"] is False
        assert row0["source_id"] is None and row0["case_id"] is None
        assert all(c["state"] == "unavailable" for c in row0["cells"])
        assert "5" not in [c["display_value"] for c in row0["cells"]]
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_dataset_grid_changed_text_duplicate_regions_and_limits(tmp_path):
    from qualix.services import datasets as datasets_svc
    p = Project.create(tmp_path / "grid-edge.qlx", "Grid edge")
    try:
        import_legacy_export(p, _payload_with_attributes())
        anchor = p.scalar("SELECT source_id FROM datasets")
        resp0 = p.scalar("SELECT source_id FROM dataset_rows WHERE row_index = 0")
        # Forced source edit makes the stored cell region inconsistent.
        p.execute("UPDATE sources SET plain_text = ? WHERE item_id = ?",
                  ("Other opinion answer", resp0))
        grid = datasets_svc.dataset_grid(p, anchor)
        row0 = grid["rows"][0]
        codable = [c for c in row0["cells"] if c["ordinal"] == 2][0]
        assert codable["state"] == "unavailable"
        assert codable["display_value"] == ""
        # Oversized offsets are rejected instead of reaching SQLite.
        with pytest.raises(ValueError):
            datasets_svc.dataset_grid(p, anchor, offset=2 ** 70)
        with pytest.raises(ValueError):
            datasets_svc.dataset_grid(p, anchor, limit=0)
        # A missing source binding leaves the row unavailable without links.
        p.execute("UPDATE dataset_rows SET source_id = NULL WHERE dataset_id = ? "
                  "AND row_index = 1", (anchor,))
        grid = datasets_svc.dataset_grid(p, anchor)
        row1 = grid["rows"][1]
        assert row1["row_mode"] == "unavailable"
        assert row1["source_id"] is None and row1["case_id"] is None
        assert all(c["state"] == "unavailable" for c in row1["cells"])
    finally:
        p.close()
    # Duplicate cell regions with identical coordinates make that cell
    # ambiguous instead of racing on SQLite scan order.
    p2 = Project.create(tmp_path / "grid-dup-region.qlx", "Grid dup")
    try:
        import_legacy_export(p2, _payload_with_attributes())
        anchor = p2.scalar("SELECT source_id FROM datasets")
        reg = p2.query_one(
            "SELECT * FROM regions WHERE kind = 'cell' "
            "AND source_id = (SELECT source_id FROM dataset_rows WHERE row_index = 0)")
        p2.execute(
            "INSERT INTO regions(id, source_id, ordinal, kind, start_x, length_x, "
            "start_y, length_y, start_z, text, properties, entire, created_at, "
            "modified_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("dup-cell-region", reg["source_id"], 99, "cell", reg["start_x"],
             reg["length_x"], reg["start_y"], reg["length_y"], reg["start_z"],
             reg["text"], reg["properties"], 0, reg["created_at"], reg["modified_at"]))
        grid = datasets_svc.dataset_grid(p2, anchor)
        codable = [c for c in grid["rows"][0]["cells"] if c["ordinal"] == 2][0]
        assert codable["state"] == "unavailable"
    finally:
        p2.close()



def test_dataset_anchor_delete_undo_restores_payloads_and_withdrawal(tmp_path):
    from qualix.services import audit, items as items_svc, privacy
    p = Project.create(tmp_path / "delete-undo.qlx", "Delete undo")
    try:
        rep = import_legacy_export(p, _payload_with_attributes())
        anchor = p.scalar("SELECT source_id FROM datasets")
        before_payloads = [dict(r) for r in p.query(
            "SELECT * FROM dataset_row_payloads ORDER BY row_index")]
        before_rows = p.scalar("SELECT COUNT(*) FROM dataset_rows")
        assert len(before_payloads) == 2
        for _cycle in range(3):
            items_svc.delete(p, anchor)
            assert p.scalar("SELECT COUNT(*) FROM dataset_row_payloads") == 0
            assert audit.undo_last(p)["undone"] is True
            assert [dict(r) for r in p.query(
                "SELECT * FROM dataset_row_payloads ORDER BY row_index")] == before_payloads
            assert p.scalar("SELECT COUNT(*) FROM dataset_rows") == before_rows
            assert p.scalar("SELECT COUNT(*) FROM dataset_row_attributes") == 2
            assert p.self_check()["ok"] is True
            assert audit.redo_last(p)["redone"] is True
            assert p.scalar("SELECT COUNT(*) FROM dataset_row_payloads") == 0
            assert audit.undo_last(p)["undone"] is True
        # Withdrawal after restoration still removes the payload and journal.
        resp0 = p.scalar("SELECT source_id FROM dataset_rows WHERE row_index = 0")
        privacy.withdraw_sources(p, [resp0], reason="withdraw")
        remaining = [dict(r) for r in p.query(
            "SELECT row_index, values_json FROM dataset_row_payloads")]
        assert [r["row_index"] for r in remaining] == [1]
        assert "Great service" not in (p.scalar(
            "SELECT group_concat(forward || inverse, '') FROM command_journal") or "")
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_legacy_delete_replay_augmentation_keeps_payloads_once(tmp_path):
    from qualix.services import audit, items as items_svc
    p = Project.create(tmp_path / "replay.qlx", "Replay")
    try:
        import_legacy_export(p, _payload_with_attributes())
        anchor = p.scalar("SELECT source_id FROM datasets")
        applying = {"ops": [{"op": "delete_rows", "table": "items",
                              "where": {"id": [anchor]}}]}
        aug, changed = audit._augment_opposite_for_item_deletes(
            p, applying, {"ops": []})
        assert changed is True
        assert any(op.get("table") == "dataset_row_payloads"
                   for op in audit._iter_spec_ops(aug))
        # Repeated augmentation must recognize existing payload keys and not
        # duplicate them.
        aug2, changed2 = audit._augment_opposite_for_item_deletes(
            p, applying, aug)
        assert changed2 is False
    finally:
        p.close()


def test_dataset_provenance_diagnostics_and_evidence_only_repair(tmp_path):
    from qualix.services import audit
    p = Project.create(tmp_path / "provenance.qlx", "Provenance")
    try:
        import_legacy_export(p, _payload_with_attributes())
        anchor = p.scalar("SELECT source_id FROM datasets")
        p.execute("DELETE FROM dataset_row_attributes WHERE dataset_id = ?", (anchor,))
        diag = datasets.diagnose_dataset_provenance(p, anchor)["datasets"][0]
        assert diag["status"] == "incomplete"
        assert diag["tracked"] is True
        assert diag["total_rows"] == 2 and diag["matched_rows"] == 2
        assert diag["expected_value_links"] == 2
        assert diag["verified_value_links"] == 0
        assert diag["repairable_values"] == 2
        assert diag["ambiguous_values"] == 0
        dry = datasets.repair_dataset_provenance(p, anchor)
        assert dry["applied"] is False and dry["would_insert"] == 2
        assert p.scalar("SELECT COUNT(*) FROM dataset_row_attributes") == 0
        repaired = datasets.repair_dataset_provenance(p, anchor, apply=True)
        assert repaired["applied"] is True and repaired["inserted"] == 2
        assert repaired["status"] == "complete"
        assert repaired["verified_value_links"] == 2
        assert p.scalar("SELECT COUNT(*) FROM dataset_row_attributes") == 2
        assert audit.verify_chain(p)["ok"]
        # A subsequently edited attribute value no longer matches the native
        # snapshot text and must never be claimed by matching alone.
        p.execute("DELETE FROM dataset_row_attributes WHERE dataset_id = ?", (anchor,))
        case_a = _guid(10)
        p.execute("UPDATE attribute_values SET value_text = '99', "
                  "value_number = 99 WHERE item_id = ?", (case_a,))
        diag2 = datasets.diagnose_dataset_provenance(p, anchor)["datasets"][0]
        assert diag2["repairable_values"] == 1
        rep2 = datasets.repair_dataset_provenance(p, anchor, apply=True)
        assert rep2["inserted"] == 1
        linked_cases = {r["item_id"] for r in p.query(
            "SELECT av.item_id FROM dataset_row_attributes dra "
            "JOIN attribute_values av ON av.id = dra.value_id")}
        assert linked_cases == {_guid(11)}
        assert p.self_check()["ok"] is True
    finally:
        p.close()
