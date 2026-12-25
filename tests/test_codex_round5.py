"""Regression tests for Codex verification round 5 findings."""

from __future__ import annotations

import json
import sqlite3
import zipfile

import pytest

from qualix.constants import DataType, SourceFormat
from qualix.db import Project, restore_backup
from qualix.services import (
    annotations, audit, cases, coding, items, memos, qdpx, queries, sources,
)


def _qde_import(tmp_path, xml, name="pkg.qdpx", extra_files=None):
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("project.qde", xml)
        for fname, data in (extra_files or {}).items():
            zf.writestr(fname, data)
    dst = Project.create(tmp_path / (name + ".qlx"), "Imported")
    counts = qdpx.import_qdpx(dst, path)
    return dst, counts


def test_coverage_excludes_region_and_media_coordinates(tmp_path):
    p = Project.create(tmp_path / "cov.qlx", "Cov")
    try:
        src = sources.add_text(p, "Doc", "X")
        code = coding.create_code(p, "C")
        reg = sources.add_region(p, src["item_id"], "0123456789", length_x=10)
        coding.code_span(p, code["id"], src["item_id"], 0, 10, region_id=reg["id"])
        cov = coding.coverage_for_code(p, code["id"])
        assert cov["coverage"] <= 1.0
        assert cov["chars_coded"] == 0
        assert coding.coverage_for_source(p, src["item_id"])["coverage"] <= 1.0
        summary = {s["name"]: s for s in coding.code_summary(p)}
        assert summary["C"]["coded_chars"] == 0
    finally:
        p.close()


def test_nested_not_query_rewrites_inside_or(tmp_path):
    p = Project.create(tmp_path / "not.qlx", "Not")
    try:
        src = sources.add_text(p, "Doc", "0123456789")
        a = coding.create_code(p, "A")
        b = coding.create_code(p, "B")
        c = coding.create_code(p, "C")
        coding.code_span(p, a["id"], src["item_id"], 0, 5)
        coding.code_span(p, b["id"], src["item_id"], 2, 2)
        coding.code_span(p, c["id"], src["item_id"], 2, 1)
        res = queries.coding_query(p, {
            "op": "OR", "children": [
                {"op": "AND", "children": [
                    {"code_id": a["id"]},
                    {"op": "NOT", "children": [{"code_id": b["id"]}]},
                ]},
                {"code_id": c["id"]},
            ],
        })
        segs = [(s["start"], s["start"] + s["length"])
                for src_row in res["sources"] for s in src_row["segments"]]
        assert segs == [(0, 3), (4, 5)]
    finally:
        p.close()


def test_kappa_undefined_without_variance_and_excludes_incompatible_refs(tmp_path):
    p = Project.create(tmp_path / "k.qlx", "K")
    try:
        s1 = sources.add_text(p, "S1", "0123456789")
        s2 = sources.add_text(p, "S2", "abcdefghij")
        a = coding.create_code(p, "A")
        b = coding.create_code(p, "B")
        res = queries.coding_comparison(p, a["id"], b["id"])
        assert res["agreement"] == 1.0
        assert res["kappa"] is None
        assert "no variance" in res["kappa_undefined_reason"]

        coding.code_span(p, a["id"], s1["item_id"], 0, 3)
        coding.code_span(p, a["id"], s1["item_id"], 0, 3, start_y=1)
        coding.code_span(p, b["id"], s1["item_id"], 0, 3, start_y=2)
        res = queries.coding_comparison(p, a["id"], b["id"])
        assert res["excluded_references"] == 2
        assert res["chars_agreed"] == 0
        assert res["chars_only_a"] == 3
        assert res["agreement"] != 1.0
    finally:
        p.close()


def test_qdpx_boolean_semantics_and_safe_attribute_names(tmp_path):
    var = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    c1 = "11111111-1111-4111-8111-111111111111"
    c2 = "22222222-2222-4222-8222-222222222222"
    c3 = "33333333-3333-4333-8333-333333333333"
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Project xmlns="urn:QDA-XML:project:1.0" name="Bool">'
        "<Variables>"
        f'<Variable guid="{var}" name="ISBN/ISSN" typeOfVariable="Boolean"/>'
        "</Variables><Cases>"
        f'<Case guid="{c1}" name="One"><VariableValue><VariableRef targetGUID="{var}"/>'
        "<BooleanValue>1</BooleanValue></VariableValue></Case>"
        f'<Case guid="{c2}" name="Zero"><VariableValue><VariableRef targetGUID="{var}"/>'
        "<BooleanValue>0</BooleanValue></VariableValue></Case>"
        f'<Case guid="{c3}" name="Missing"/>'
        "</Cases></Project>"
    )
    dst, counts = _qde_import(tmp_path, xml)
    try:
        assert counts["variables"] == 1
        by_case = {c["name"]: c["id"] for c in items.list_by_type(dst, "case")}
        one = cases.values_for_item(dst, by_case["One"])
        zero = cases.values_for_item(dst, by_case["Zero"])
        assert one[0]["value_bool"] == 1 and one[0]["value_text"] == "true"
        assert zero[0]["value_bool"] == 0 and zero[0]["value_text"] == "false"
        assert cases.values_for_item(dst, by_case["Missing"]) == []

        attrs = {a["name"]: a for a in dst.query("SELECT * FROM attributes")}
        assert "ISBN\u2215ISSN" in attrs
        out = tmp_path / "bool-roundtrip.qdpx"
        qdpx.export_qdpx(dst, out)
        with zipfile.ZipFile(out) as zf:
            assert b'name="ISBN/ISSN"' in zf.read("project.qde")
    finally:
        dst.close()


def test_qdpx_nfd_selection_offsets_are_mapped_to_nfc(tmp_path):
    code_guid = "11111111-1111-4111-8111-111111111111"
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Project xmlns="urn:QDA-XML:project:1.0" name="NFD">'
        f'<CodeBook><Codes><Code guid="{code_guid}" name="C"/></Codes></CodeBook>'
        "<Sources><TextSource guid=\"s1\" name=\"NFD\">"
        "<PlainTextContent>e\u0301AB</PlainTextContent>"
        '<PlainTextSelection guid="sel" startPosition="2" endPosition="3">'
        f'<Coding guid="c1"><CodeRef targetGUID="{code_guid}"/></Coding>'
        "</PlainTextSelection></TextSource></Sources></Project>"
    )
    dst, counts = _qde_import(tmp_path, xml)
    try:
        src = sources.list_sources(dst)[0]
        assert sources.get_text(dst, src["item_id"]) == "\u00e9AB"
        refs = coding.references_for_source(dst, src["item_id"])
        assert [coding.coded_text(dst, r) for r in refs] == ["A"]
        assert counts["losses"] == []
    finally:
        dst.close()


def test_qdpx_archive_path_resolution_prefers_full_path_and_rejects_ambiguous(tmp_path):
    code_guid = "11111111-1111-4111-8111-111111111111"
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Project xmlns="urn:QDA-XML:project:1.0" name="Paths">'
        f'<CodeBook><Codes><Code guid="{code_guid}" name="C"/></Codes></CodeBook>'
        "<Sources>"
        '<PictureSource guid="p1" name="PicB" path="internal://B/doc.txt"/>'
        '<PictureSource guid="p2" name="PicAmbiguous" path="doc.txt"/>'
        "</Sources></Project>"
    )
    dst, counts = _qde_import(tmp_path, xml, extra_files={
        "Sources/A/doc.txt": b"AAA",
        "Sources/B/doc.txt": b"BBB",
    })
    try:
        by_name = {s["name"]: s for s in sources.list_sources(dst)}
        assert sources.get_content(dst, by_name["PicB"]["item_id"]) == b"BBB"
        assert sources.get_content(dst, by_name["PicAmbiguous"]["item_id"]) is None
        assert any(x["entity"] == "asset:missing" for x in counts["losses"])
    finally:
        dst.close()


def test_qdpx_extension_preserves_dataset_rows_and_memo_codings(tmp_path):
    p = Project.create(tmp_path / "ext.qlx", "Ext")
    closed = False
    try:
        src = sources.add_text(p, "Table", "alpha beta")
        code_a = coding.create_code(p, "A")
        code_b = coding.create_code(p, "B")
        # Row-indexed (dataset-style) references: same x-range on different rows.
        coding.code_span(p, code_a["id"], src["item_id"], 0, 3, start_y=1)
        coding.code_span(p, code_b["id"], src["item_id"], 0, 3, start_y=2)
        before = queries.matrix_coding(
            p, [{"kind": "code", "id": code_a["id"]}],
            [{"kind": "code", "id": code_b["id"]}])
        assert before["cells"] == [[0]]

        memo = memos.create(p, "Memo", "memo text here")
        coding.code_span(p, code_a["id"], memo["item_id"], 0, 4)

        report = qdpx.export_loss_report(p)
        ext = {x["entity"]: x["count"] for x in report["items"]}
        assert ext.get("coding_references.extension_only", 0) >= 3

        out = tmp_path / "ext.qdpx"
        qdpx.export_qdpx(p, out)
        p.close()
        closed = True
        with zipfile.ZipFile(out) as zf:
            manifest = json.loads(zf.read("qualix-extension.json"))
        assert len(manifest["references"]) >= 3
    finally:
        if not closed:
            p.close()

    dst = Project.create(tmp_path / "ext-dst.qlx", "ExtDst")
    try:
        counts = qdpx.import_qdpx(dst, out)
        assert counts["coding_references"] == 3
        assert counts["losses"] == []

        # Row-indexed refs stay separate: no fabricated A×B intersection.
        imported_src = next(s for s in sources.list_sources(dst) if s["name"] == "Table")
        refs = coding.references_for_source(dst, imported_src["item_id"])
        assert sorted((r["start_x"], r["start_y"]) for r in refs) == [(0, 1), (0, 2)]

        codes = {c["name"]: c["id"] for c in items.list_by_type(dst, "code")}
        assert {"A", "B"} <= set(codes)
        matrix = queries.matrix_coding(
            dst, [{"kind": "code", "id": codes["A"]}],
            [{"kind": "code", "id": codes["B"]}])
        assert matrix["cells"] == [[0]]
        imported_memo = next(m for m in memos.list_memos(dst) if m["name"] == "Memo")
        memo_refs = coding.references_for_source(dst, imported_memo["id"])
        assert [coding.coded_text(dst, r) for r in memo_refs] == ["memo"]

        # One Undo removes all imported refs (including extension refs).
        audit.undo_last(dst)
        assert dst.scalar("SELECT COUNT(*) FROM coding_references") == 0
    finally:
        dst.close()


def test_classification_delete_redo_keeps_unrelated_value_item_id(tmp_path):
    p = Project.create(tmp_path / "cls.qlx", "Cls")
    try:
        cls1 = cases.create_classification(p, "First")
        attr1 = cases.create_attribute(p, cls1["id"], "A", data_type="text")
        cls2 = cases.create_classification(p, "Second")
        attr2 = cases.create_attribute(p, cls2["id"], "B", data_type="text")
        case = cases.create_case(p, "Case")
        target = cases.create_case(p, "Target")
        cases.set_value(p, attr1["id"], case["id"], "x")
        cases.set_value(p, attr2["id"], case["id"], "target")
        # Simulate a reference-valued attribute row pointing at another item.
        p.execute("UPDATE attribute_values SET value_item_id = ? "
                  "WHERE attribute_id = ? AND item_id = ?",
                  (target["id"], attr2["id"], case["id"]))
        p.conn.commit()

        items.delete(p, cls1["id"])
        audit.undo_last(p)
        audit.redo_last(p)
        row = p.query_one(
            "SELECT value_item_id FROM attribute_values WHERE attribute_id = ? AND item_id = ?",
            (attr2["id"], case["id"]))
        assert row["value_item_id"] == target["id"]
    finally:
        p.close()


def test_matrix_drilldown_returns_only_operand_contributors(tmp_path):
    p = Project.create(tmp_path / "drill.qlx", "Drill")
    try:
        src = sources.add_text(p, "Doc", "alpha beta")
        a = coding.create_code(p, "A")
        b = coding.create_code(p, "B")
        c = coding.create_code(p, "C")
        for code in (a, b, c):
            coding.code_span(p, code["id"], src["item_id"], 0, 10)
        cell = queries.matrix_cell_references(
            p, [{"kind": "code", "id": a["id"]}],
            [{"kind": "code", "id": b["id"]}], 0, 0)
        assert {r["code_name"] for r in cell["references"]} == {"A", "B"}
        assert "C" not in {r["code_name"] for r in cell["references"]}
    finally:
        p.close()


def test_region_annotation_not_reanchored_and_span_validated(tmp_path):
    p = Project.create(tmp_path / "ann-region.qlx", "AnnRegion")
    try:
        src = sources.add_text(p, "Doc", "hello")
        other = sources.add_text(p, "Other", "hello")
        reg = sources.add_region(p, src["item_id"], "0123456789", length_x=10)
        ann = annotations.create(
            p, src["item_id"], "region note", region_id=reg["id"],
            start_x=1, length_x=2)
        sources.update_text(p, src["item_id"], "new hello", force=True)
        row = p.query_one("SELECT start_x, length_x FROM annotations WHERE id = ?",
                          (ann["id"],))
        assert (row["start_x"], row["length_x"]) == (1, 2)

        with pytest.raises(ValueError, match="region does not belong"):
            annotations.create(p, other["item_id"], "bad", region_id=reg["id"],
                               start_x=0, length_x=1)
        with pytest.raises(ValueError, match="exceeds region"):
            annotations.create(p, src["item_id"], "bad", region_id=reg["id"],
                               start_x=9, length_x=5)
        with pytest.raises(ValueError, match="exceeds source"):
            annotations.create(p, src["item_id"], "bad", start_x=0, length_x=99)
    finally:
        p.close()


def test_restore_rejects_missing_critical_column(tmp_path):
    path = tmp_path / "src.qlx"
    backup = tmp_path / "broken-backup.qlx"
    target = tmp_path / "target.qlx"
    p = Project.create(path, "Src")
    sources.add_text(p, "Doc", "text")
    p.backup(backup)
    p.close()
    Project.create(target, "Existing").close()

    conn = sqlite3.connect(backup)
    conn.execute("ALTER TABLE sources DROP COLUMN plain_text")
    conn.commit()
    conn.close()

    with pytest.raises(ValueError, match="not a valid qualix project"):
        restore_backup(backup, target, overwrite=True)
    # Target was not overwritten.
    tp = Project.open(target)
    try:
        assert tp.info()["title"] == "Existing"
    finally:
        tp.close()


def test_qdpx_imported_users_are_part_of_undo_group(tmp_path):
    user_guid = "99999999-9999-4999-8999-999999999999"
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Project xmlns="urn:QDA-XML:project:1.0" name="Users">'
        f'<Users><User guid="{user_guid}" name="Alice Agent" id="alice"/></Users>'
        "</Project>"
    )
    p = Project.create(tmp_path / "users-undo.qlx", "UsersUndo")
    try:
        mine = coding.create_code(p, "Mine")
        qdpx_file = tmp_path / "users.qdpx"
        with zipfile.ZipFile(qdpx_file, "w") as zf:
            zf.writestr("project.qde", xml)
        qdpx.import_qdpx(p, qdpx_file, merge=True, duplicate_policy="skip")
        assert p.query_one("SELECT 1 FROM users WHERE id = ?", (user_guid,))
        audit.undo_last(p)
        assert p.query_one("SELECT 1 FROM users WHERE id = ?", (user_guid,)) is None
        assert items.get(p, mine["id"]) is not None
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_qdpx_missing_boolean_value_roundtrip_is_not_false(tmp_path):
    p = Project.create(tmp_path / "bool-missing.qlx", "BoolMissing")
    try:
        cls = cases.create_classification(p, "Cohort")
        attr = cases.create_attribute(p, cls["id"], "Consent", data_type="boolean")
        case = cases.create_case(p, "MissingCase")
        cases.set_value(p, attr["id"], case["id"], None)
        assert cases.values_for_item(p, case["id"])[0]["value_bool"] is None

        out = tmp_path / "bool-missing.qdpx"
        qdpx.export_qdpx(p, out)
        with zipfile.ZipFile(out) as zf:
            qde = zf.read("project.qde").decode("utf-8")
        assert "BooleanValue" not in qde
    finally:
        p.close()

    dst = Project.create(tmp_path / "bool-missing-dst.qlx", "BoolMissingDst")
    try:
        qdpx.import_qdpx(dst, out)
        imported_case = items.list_by_type(dst, "case")[0]
        assert cases.values_for_item(dst, imported_case["id"]) == []
    finally:
        dst.close()


def test_annotation_update_validates_region_and_bounds(tmp_path):
    p = Project.create(tmp_path / "ann-update.qlx", "AnnUpdate")
    try:
        src = sources.add_text(p, "Doc", "hello")
        reg = sources.add_region(p, src["item_id"], "0123456789", length_x=10)
        ann = annotations.create(
            p, src["item_id"], "note", region_id=reg["id"], start_x=0, length_x=2)
        updated = annotations.update(p, ann["id"], start_x=2, length_x=3)
        assert (updated["start_x"], updated["length_x"]) == (2, 3)
        with pytest.raises(ValueError, match="exceeds region"):
            annotations.update(p, ann["id"], start_x=9, length_x=5)
        with pytest.raises(ValueError, match="non-negative"):
            annotations.update(p, ann["id"], start_x=-1, length_x=1)
    finally:
        p.close()
