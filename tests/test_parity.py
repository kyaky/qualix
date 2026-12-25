"""Parity tests: qualix vs ground truth from a reference desktop QDA sample project.

Fixture: `fixtures/sample_project_export.json` - a read-only export of the
reference sample project database, produced by the workspace bridge script.
The tests compare what qualix imports and computes with what the reference
application itself stored.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path

import pytest

from qualix.db import Project
from qualix.importers.legacy_project import import_legacy_export
from qualix.namecodec import decode_text
from qualix.services import coding, queries
from qualix.services import items as items_svc
from qualix.text import merge_spans

FIXTURE = Path(__file__).parent / "fixtures" / "sample_project_export.json"
# The real commercial-sample export is large, contains plaintext source text
# and is not redistributed with the public repository.  These parity tests run
# when the fixture is present locally (see tests/fixtures/README.md).
pytestmark = pytest.mark.skipif(
    not FIXTURE.is_file(),
    reason="local-only fixture sample_project_export.json not present")
SOURCE_TYPE_IDS = {2, 3, 4, 31, 32, 33, 34, 48}
CODE_TYPE_IDS = {16, 66}
NODE_TYPE_IDS = {16, 66, 62}


def _dec(s):
    try:
        return decode_text(s) if s else s
    except ValueError:
        return s


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    proj = Project.create(tmp_path_factory.mktemp("sample_project") / "sample.qlx",
                          "Sample Project")
    report = import_legacy_export(proj, payload)
    yield proj, payload, report
    proj.close()


# ---- 1. import fidelity --------------------------------------------------

def test_import_counts_match_source_database(sample):
    proj, payload, report = sample
    types = Counter(int(i["TypeId"]) for i in payload["items"])
    raw_type = {str(i["Id"]).lower(): int(i["TypeId"]) for i in payload["items"]}

    assert report["codes"] == types[16] + types[66]
    assert proj.scalar(
        "SELECT COUNT(*) FROM items WHERE type='code' AND subtype IS NULL") == types[16] == 128
    assert proj.scalar(
        "SELECT COUNT(*) FROM items WHERE type='code' AND subtype='sentiment'") == types[66] == 6
    assert report["sources"] == sum(types[t] for t in SOURCE_TYPE_IDS if t != 3) == 72
    assert report["memos"] == types[3] == 16
    assert report["cases"] == types[62] == 186
    assert report["classifications"] == types[51] + types[52] == 7
    assert report["attributes"] == types[20] == 63
    assert report["regions"] == len(payload["regions"]) == 43
    assert report["annotations"] == len(payload["annotations"]) == 24
    assert report["queries"] == len(payload["queries"]) == 40
    assert report["matrices"] == len(payload["matrices"]) == 4
    assert report["sets"] == 15
    assert report["set_members"] == 113
    assert report["relationships"] == 86
    assert report["attribute_values"] == 2353

    # Every NodeReference whose node and source were imported is present.
    expected_refs = sum(
        1 for nr in payload["coding_references"]
        if raw_type.get(str(nr["Node_Item_Id"]).lower()) in NODE_TYPE_IDS
        and raw_type.get(str(nr["Source_Item_Id"]).lower()) in SOURCE_TYPE_IDS)
    assert report["coding_references"] == expected_refs == 4357


def test_decoded_names_match_stored_names(sample):
    proj, payload, _ = sample
    raw = {str(i["Id"]).lower(): i for i in payload["items"]}
    # The imported code "Mixed" is stored in the reference DB as the shifted "ΜχξϜδ".
    item = proj.query_one(
        "SELECT name, hierarchical_name FROM items WHERE type='code' AND name='Mixed'")
    assert item is not None
    raw_mixed = [i for i in payload["items"]
                 if i["TypeId"] == 16 and _dec(i["Name"]) == "Mixed"]
    assert raw_mixed
    assert _dec(raw_mixed[0]["Name"]) == "Mixed"


# ---- 2. hierarchy parity -------------------------------------------------

def test_hierarchy_matches_reference_for_content_items(sample):
    proj, payload, _ = sample
    raw = {str(i["Id"]).lower(): i for i in payload["items"]}
    mismatches = []
    for r in proj.query(
            "SELECT id, type, name, hierarchical_name FROM items "
            "WHERE type IN ('folder','code','case','source','memo')"):
        orig = (raw.get(r["id"]) or {}).get("HierarchicalName")
        if not orig:
            continue
        # The reference format separates path components with two backslashes.
        norm = str(orig).replace("\\\\", "\\").strip("\\")
        if norm != (r["hierarchical_name"] or "").strip("\\"):
            mismatches.append((r["type"], r["name"], norm, r["hierarchical_name"]))
    assert mismatches == []

    # Nested code hierarchy survives: Attitude > Mixed.
    mixed = proj.query_one("SELECT parent_id FROM items WHERE name='Mixed' AND type='code'")
    parent = items_svc.require(proj, mixed["parent_id"])
    assert parent["name"] == "Attitude"


# ---- 3. coding references & spans ---------------------------------------

def test_text_spans_match_reference_spans(sample):
    proj, payload, _ = sample
    raw_type = {str(i["Id"]).lower(): int(i["TypeId"]) for i in payload["items"]}
    raw_text = {}
    for nr in payload["coding_references"]:
        if int(nr["ReferenceTypeId"]) != 0:
            continue
        nid = str(nr["Node_Item_Id"]).lower()
        sid = str(nr["Source_Item_Id"]).lower()
        if raw_type.get(nid) in NODE_TYPE_IDS and raw_type.get(sid) in SOURCE_TYPE_IDS:
            raw_text[str(nr["Id"]).lower()] = (
                nid, sid, int(nr["StartX"] or 0), int(nr["LengthX"] or 0))
    db_rows = proj.query(
        "SELECT id, code_id, source_id, region_id, start_x, length_x FROM coding_references "
        "WHERE ref_type='coding'")
    assert len(db_rows) == len(raw_text) == 4214
    # Verify all 4214 imported references against the raw export.
    for row in db_rows:
        exp = raw_text[row["id"]]
        assert (row["code_id"], row["source_id"], row["start_x"], row["length_x"]) == exp
    # Spot-check 200 source-level references (deterministic slice) against the
    # source text itself as an independent slicing sanity check.
    plain_rows = [r for r in db_rows if r["region_id"] is None]
    raw_source_text = {str(s["Item_Id"]).lower(): (s.get("PlainText") or "")
                       for s in payload["sources"]}
    checked = 0
    for row in plain_rows[:200]:
        text = raw_source_text.get(row["source_id"], "")
        coded = text[row["start_x"]:row["start_x"] + row["length_x"]]
        assert coding.coded_text(proj, dict(row)) == coded
        checked += 1
    assert checked == 200

    # Reference-type distribution matches the stored reference-type enum.
    dist = {r["ref_type"]: r["n"] for r in proj.query(
        "SELECT ref_type, COUNT(*) AS n FROM coding_references GROUP BY ref_type")}
    assert dist["stream"] == 52
    assert dist["image"] == 51
    assert dist["entire"] == 35
    assert dist["rows"] == 5


def test_coverage_matches_independent_merge(sample):
    proj, payload, _ = sample
    raw_type = {str(i["Id"]).lower(): int(i["TypeId"]) for i in payload["items"]}
    # Pick a text-heavy code whose references are all plain text ranges
    # (ReferenceTypeId=0) so coverage is defined over plain_text characters.
    per_code: dict[str, list] = defaultdict(list)
    other_types: set[str] = set()
    for nr in payload["coding_references"]:
        nid = str(nr["Node_Item_Id"]).lower()
        if raw_type.get(nid) != 16:
            continue
        if int(nr["ReferenceTypeId"]) != 0:
            other_types.add(nid)
            continue
        if (int(nr.get("StartY") or 0) != 0
                or int(nr.get("LengthY") or 0) != 0
                or int(nr.get("StartZ") or 0) != 0):
            continue
        per_code[nid].append((str(nr["Source_Item_Id"]).lower(),
                              int(nr["StartX"] or 0), int(nr["LengthX"] or 0)))
    for nid in other_types:
        per_code.pop(nid, None)
    code_id, refs = max(per_code.items(), key=lambda kv: len(kv[1]))
    assert len(refs) >= 10

    by_src: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for sid, start, length in refs:
        by_src[sid].append((start, start + length))
    expected_chars = sum(e - s for spans in by_src.values()
                         for s, e in merge_spans(spans))
    cov = coding.coverage_for_code(proj, code_id)
    assert cov["reference_count"] == len(refs)
    assert cov["source_count"] == len(by_src)
    assert cov["chars_coded"] == expected_chars
    # Character coverage can never exceed 100% for any code in the sample.
    for item in items_svc.list_by_type(proj, "code"):
        assert coding.coverage_for_code(proj, item["id"])["coverage"] <= 1.0


# ---- 4. coding query aggregation ----------------------------------------

def test_coding_query_aggregation_follows_role15(sample):
    proj, payload, _ = sample
    raw_type = {str(i["Id"]).lower(): int(i["TypeId"]) for i in payload["items"]}
    agg = [str(i["Id"]).lower() for i in payload["items"]
           if i["TypeId"] == 16
           and _dec(i["Name"]) == "Fishing industry decline"]
    assert len(agg) == 1
    agg_id = agg[0]
    # Role 15 children of the aggregate node (excluding self).
    child_ids = {str(r["Item2_Id"]).lower() for r in payload["roles"]
                 if int(r["TypeId"]) == 15
                 and str(r["Item1_Id"]).lower() == agg_id
                 and str(r["Item2_Id"]).lower() != agg_id}
    assert child_ids  # aggregate node has Role 15 children
    raw_refs = [nr for nr in payload["coding_references"]
                if str(nr["Node_Item_Id"]).lower() in ({agg_id} | child_ids)]
    own_refs = [nr for nr in payload["coding_references"]
                if str(nr["Node_Item_Id"]).lower() == agg_id]

    res = queries.coding_query(proj, {"code_id": agg_id, "include_children": True})
    res_own = queries.coding_query(proj, {"code_id": agg_id, "include_children": False})

    def expected_len(code_ids):
        ph = ",".join("?" for _ in code_ids)
        rows = proj.query(
            f"""SELECT source_id, region_id, ref_type, start_y, start_z, start_x, length_x
                FROM coding_references WHERE code_id IN ({ph})""", list(code_ids))
        spans = defaultdict(list)
        for r in rows:
            key = (r["source_id"], r["region_id"] or "", r["ref_type"],
                   str(r["start_y"]), str(r["start_z"]))
            spans[key].append((r["start_x"], r["start_x"] + r["length_x"]))
        return sum(e - s for v in spans.values()
                   for s, e in merge_spans(v))

    # Compare the total coded length across all result sources with the
    # independent merge of the subtree (self + Role 15 children) references.
    one_len = sum(s["length"] for src in res["sources"] for s in src["segments"])
    own_len = sum(s["length"] for src in res_own["sources"] for s in src["segments"])
    assert one_len == expected_len({agg_id} | child_ids)
    assert own_len == expected_len({agg_id})
    # Role 15 child references genuinely contribute to the aggregate result.
    assert len(raw_refs) > len(own_refs)
    assert one_len > own_len


# ---- 5. matrix coding parity --------------------------------------------

def _sample_matrix(proj, payload, matrix_prefix: str):
    raw = {str(i["Id"]).lower(): i for i in payload["items"]}
    mid = next(k for k, v in raw.items()
               if v["TypeId"] == 17 and v["HierarchicalName"].startswith(matrix_prefix))
    children = defaultdict(list)
    for r in payload["roles"]:
        if int(r["TypeId"]) == 1 and str(r["Item1_Id"]).lower() == mid:
            children[mid].append((str(r["Item2_Id"]).lower(), int(r["Tag"])))
    own = defaultdict(int)
    for nr in payload["coding_references"]:
        own[str(nr["Node_Item_Id"]).lower()] += 1
    cell_counts = {(tag // 65536, tag % 65536): own[cid] for cid, tag in children[mid]}
    matrix = next(m for m in payload["matrices"]
                  if str(m["Item_Id"]).lower() == mid)
    return mid, matrix, cell_counts


def test_matrix_coding_matches_reference_cells(sample):
    proj, payload, _ = sample
    mid, matrix, cell_counts = _sample_matrix(
        proj, payload, "Coding Matrices\\\\Views on fishing decline")
    layout = matrix["Layout"]
    rows = re.findall(r'<Row Name="([^"]*)" Id="(\d+)"', layout)
    cols = re.findall(r'<Column Name="([^"]*)"[^>]*Id="(\d+)"', layout)
    assert len(rows) == 8 and len(cols) == 4

    row_desc = []
    for name, _ in rows:
        code = next(i for i in items_svc.list_by_type(proj, "code")
                    if i["name"] == name)
        row_desc.append({"kind": "code", "id": code["id"]})
    attrs = {a["name"].strip(): a for a in proj.query("SELECT * FROM attributes")}
    col_desc = []
    for cname, _ in cols:
        _, attr_name, val_name = re.match(r"(\w+):(.+?) = (.+)", cname).groups()
        col_desc.append({
            "kind": "attribute_value",
            "attribute_id": attrs[attr_name.strip()]["id"],
            "value": val_name.strip(),
        })

    survey = proj.query_one(
        "SELECT s.item_id FROM sources s JOIN items i ON i.id = s.item_id "
        "WHERE i.hierarchical_name LIKE '%Survey Responses%'")["item_id"]
    res = queries.matrix_coding(proj, row_desc, col_desc,
                                scope_ids=[survey], count="references")
    expected = [[cell_counts.get((ri, ci), 0) for ci in range(len(cols))]
                for ri in range(len(rows))]

    # Live result: 30 of 32 cells match the saved matrix.  Row 5
    # ("Due to regulations") differs by +1 on columns 0 and 2 because the
    # saved matrix was generated on 2010-06-28 while one coding for that row
    # was added on 2010-07-22 (0830792c-8ee1-46f6-94cc-f7ad23542805).
    # Live query semantics stay unchanged; see the historical assertion below
    # and docs/PARITY.md.
    for ri, (ours, theirs) in enumerate(zip(res["cells"], expected)):
        if ri == 5:
            assert ours == [2, 2, 3, 1]
            assert theirs == [1, 2, 2, 1]
            assert ours[1] == theirs[1] and ours[3] == theirs[3]
            continue
        assert ours == theirs, f"row {ri}: qualix {ours} vs reference {theirs}"

    # Historical assertion: reconstruct the matrix with only references that
    # existed when the matrix item was created.  All 32/32 cells match.
    matrix_item = proj.query_one(
        "SELECT created_at FROM items WHERE id = ?", (mid,))
    cutoff = matrix_item["created_at"]
    newer = [dict(r) for r in proj.query(
        "SELECT * FROM coding_references WHERE created_at > ?", (cutoff,))]
    later = proj.query_one(
        "SELECT created_at FROM coding_references WHERE id = ?",
        ("0830792c-8ee1-46f6-94cc-f7ad23542805",))
    assert later is not None and later["created_at"] > cutoff
    try:
        proj.execute("DELETE FROM coding_references WHERE created_at > ?",
                     (cutoff,))
        hist = queries.matrix_coding(proj, row_desc, col_desc,
                                     scope_ids=[survey], count="references")
        assert hist["cells"] == expected, "historical matrix must match 32/32"
    finally:
        if newer:
            cols = list(newer[0].keys())
            ph = ",".join("?" for _ in cols)
            proj.executemany(
                f"INSERT INTO coding_references ({','.join(cols)}) VALUES ({ph})",
                [tuple(r[c] for c in cols) for r in newer])


# ---- 6. crosstab parity --------------------------------------------------

def test_crosstab_matches_reference_matrix_totals(sample):
    proj, payload, _ = sample
    # Reference crosstab result matrix for Age Group x Gender.
    matrix = next(m for m in payload["matrices"]
                  if str(m["Item_Id"]).lower().startswith("2044374b"))
    data_xml = matrix["Data"] or ""
    layout_xml = matrix["Layout"] or ""
    layout_cols = re.findall(
        r'<Column Name="([^"]*)" GroupLabel="([^"]*)" Id="(\d+)"', layout_xml)
    totals = {}
    for cid, total_assigned, total_unique in re.findall(
            r'<Column ColumnId="(\d+)" TotalAssignedObjectCount="(\d+)" '
            r'TotalUniqueCodedAssignedObjectCount="(\d+)"', data_xml):
        totals[int(cid)] = (int(total_assigned), int(total_unique))
    assert len(totals) == 12

    age = proj.query_one("SELECT id FROM attributes WHERE name = 'Age Group'")["id"]
    gender = proj.query_one("SELECT id FROM attributes WHERE name = 'Gender'")["id"]
    ct = queries.crosstab(proj, age, gender)
    our = {(rv, cv): cell
           for rv, row in zip(ct["rows"], ct["cells"])
           for cv, cell in zip(ct["columns"], row)}

    for idx, (col_name, group_label, col_id) in enumerate(layout_cols):
        age_val = group_label.split(" = ", 1)[1]
        gender_val = col_name.split(" = ", 1)[1]
        total_assigned, total_unique = totals[idx]
        assert our[(age_val, gender_val)] == total_assigned, (age_val, gender_val)
        assert total_unique <= total_assigned
    # The 30-39 Female column is the one verified manually: 3 assigned, all coded.
    assert totals[0] == (3, 3)
    assert our[("30 - 39", "Female")] == 3


def test_sample_qdpx_roundtrip_preserves_non_region_codings(sample, tmp_path):
    from qualix.services import qdpx

    proj, _payload, _report = sample
    total_refs = proj.scalar("SELECT COUNT(*) FROM coding_references")
    region_refs = proj.scalar(
        "SELECT COUNT(*) FROM coding_references WHERE region_id IS NOT NULL")
    out = tmp_path / "sample-roundtrip.qdpx"
    qdpx.export_qdpx(proj, out)
    dst = Project.create(tmp_path / "sample-roundtrip.qlx", "Roundtrip")
    try:
        counts = qdpx.import_qdpx(dst, out)
        assert counts["coding_references"] == total_refs - region_refs == 4276
        assert counts["codes"] == 134
        assert counts["sources"] == 72
        assert counts["cases"] == 186
        assert counts["variables"] == 63
        assert counts["notes"] == 16
        assert not any(x["entity"].startswith("source:") for x in counts["losses"])
    finally:
        dst.close()


def test_survey_matrix_all_positive_cells_have_drilldown_contributors(sample):
    """Every positive commercial survey matrix cell must expose contributors."""
    proj, payload, _ = sample
    raw = {str(i["Id"]).lower(): i for i in payload["items"]}
    mid = next(k for k, v in raw.items()
               if v["TypeId"] == 17 and v["HierarchicalName"].startswith(
                   "Coding Matrices\\\\Views on fishing decline"))
    matrix = next(m for m in payload["matrices"]
                  if str(m["Item_Id"]).lower() == mid)
    layout = matrix["Layout"]
    rows = re.findall(r'<Row Name="([^"]*)" Id="(\d+)"', layout)
    cols = re.findall(r'<Column Name="([^"]*)"[^>]*Id="(\d+)"', layout)
    row_desc = []
    for name, _ in rows:
        code = next(i for i in items_svc.list_by_type(proj, "code")
                    if i["name"] == name)
        row_desc.append({"kind": "code", "id": code["id"]})
    attrs = {a["name"].strip(): a for a in proj.query("SELECT * FROM attributes")}
    col_desc = []
    for cname, _ in cols:
        _, attr_name, val_name = re.match(r"(\w+):(.+?) = (.+)", cname).groups()
        col_desc.append({
            "kind": "attribute_value",
            "attribute_id": attrs[attr_name.strip()]["id"],
            "value": val_name.strip(),
        })
    survey = proj.query_one(
        "SELECT s.item_id FROM sources s JOIN items i ON i.id = s.item_id "
        "WHERE i.hierarchical_name LIKE '%Survey Responses%'")["item_id"]
    res = queries.matrix_coding(proj, row_desc, col_desc,
                                scope_ids=[survey], count="references")
    positive = 0
    for ri, row in enumerate(res["cells"]):
        for ci, value in enumerate(row):
            if value <= 0:
                continue
            positive += 1
            cell = queries.matrix_cell_references(
                proj, row_desc, col_desc, ri, ci, scope_ids=[survey])
            assert cell["contributing_references"] > 0, (ri, ci, value)
    assert positive == 22
