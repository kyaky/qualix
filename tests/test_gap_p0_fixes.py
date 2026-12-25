"""Regression tests for audit P0/P1 data-correctness fixes (gap batch)."""

from __future__ import annotations

import time

import pytest

from qualix.constants import ItemType
from qualix.db import Project
from qualix.services import cases, coding, items, queries, relations, sources, visualization


@pytest.fixture()
def proj(tmp_path):
    p = Project.create(tmp_path / "gap.qlx", "Gap")
    yield p
    p.close()


def test_hierarchy_includes_codes_nested_in_folders(proj):
    folder = items.create(proj, type=ItemType.FOLDER, name="Codes")
    sub = items.create(proj, type=ItemType.FOLDER, name="Environment", parent_id=folder["id"])
    parent_code = coding.create_code(proj, "Nature", parent_id=folder["id"])
    child_code = coding.create_code(proj, "Fishing", parent_id=parent_code["id"])
    other = coding.create_code(proj, "Other", parent_id=sub["id"])

    roots = visualization.hierarchy_data(proj)["roots"]
    by_id = {r["id"]: r for r in roots}
    assert set(by_id) == {parent_code["id"], other["id"]}
    assert by_id[parent_code["id"]]["children"][0]["id"] == child_code["id"]
    assert by_id[parent_code["id"]]["children"][0]["name"] == "Fishing"


def test_hierarchy_handles_code_folder_cycle_without_hanging(proj):
    a = items.create(proj, type=ItemType.FOLDER, name="A")
    b = items.create(proj, type=ItemType.FOLDER, name="B", parent_id=a["id"])
    code = coding.create_code(proj, "Code", parent_id=b["id"])
    # Introduce an invalid cycle in the raw table; hierarchy_data must still
    # return a finite tree rather than recursing forever.
    proj.execute("UPDATE items SET parent_id = ? WHERE id = ?", (code["id"], a["id"]))
    proj.commit()
    roots = visualization.hierarchy_data(proj)["roots"]
    assert any(r["id"] == code["id"] for r in roots)


def test_code_by_case_attribute_matrix_counts_linked_sources(proj):
    cls = cases.create_classification(proj, "Participant")
    attr = cases.create_attribute(proj, cls["id"], "Community",
                                  data_type="single_select")
    code = coding.create_code(proj, "Quota")["id"]
    other_code = coding.create_code(proj, "Weather")["id"]

    # Case A: source attached via the item hierarchy.
    case_a = cases.create_case(proj, "Ken")
    cases.set_value(proj, attr["id"], case_a["id"], "Fishing")
    src_a = sources.add_text(
        proj, "Ken interview", "Quota changed after storm. Weather was calm.",
        parent_id=case_a["id"])
    coding.code_span(proj, code, src_a["item_id"], 0, 13)

    # Case B: source attached via a relationship link.
    case_b = cases.create_case(proj, "Wanda")
    cases.set_value(proj, attr["id"], case_b["id"], "Fishing")
    src_b = sources.add_text(
        proj, "Wanda interview", "The quota was fair to everyone.")
    relations.create_relationship(proj, case_b["id"], src_b["item_id"],
                                  name="source")
    coding.code_span(proj, code, src_b["item_id"], 4, 5)
    coding.code_span(proj, other_code, src_b["item_id"], 0, 11)

    # Case C: different attribute value, should not be counted.
    case_c = cases.create_case(proj, "Helen")
    cases.set_value(proj, attr["id"], case_c["id"], "Tourism")
    src_c = sources.add_text(proj, "Helen interview", "Quota rules are strict.")
    coding.code_span(proj, code, src_c["item_id"], 0, 5)

    res = queries.matrix_coding(
        proj,
        rows=[{"kind": "code", "id": code}, {"kind": "code", "id": other_code}],
        columns=[{"kind": "attribute_value", "attribute_id": attr["id"],
                  "value": "Fishing"}],
        count="references",
    )
    assert res["cells"] == [[2], [1]]

    # Scope resolution agrees with the matrix attachment semantics: scoping to
    # a case includes relationship-linked sources as well as nested ones.
    assert set(queries.sources_for_scope(proj, [case_a["id"]])) == {src_a["item_id"]}
    assert set(queries.sources_for_scope(proj, [case_b["id"]])) == {src_b["item_id"]}
    scoped = queries.matrix_coding(
        proj,
        rows=[{"kind": "code", "id": code}],
        columns=[{"kind": "code", "id": code}],
        count="references",
        scope_ids=[case_b["id"]],
    )
    # Matrix self-cells count overlapping spans; case B has one Quota ref.
    assert scoped["cells"] == [[1]]

    # Drill-down returns the contributors for linked-case cells (code x
    # attribute and attribute x attribute) rather than an empty cell.
    drill = queries.matrix_cell_references(
        proj,
        rows=[{"kind": "code", "id": code}],
        columns=[{"kind": "attribute_value", "attribute_id": attr["id"],
                  "value": "Fishing"}],
        row_index=0, column_index=0)
    assert drill["contributing_references"] == 2
    drill_attr = queries.matrix_cell_references(
        proj,
        rows=[{"kind": "attribute_value", "attribute_id": attr["id"],
               "value": "Fishing"}],
        columns=[{"kind": "attribute_value", "attribute_id": attr["id"],
                  "value": "Fishing"}],
        row_index=0, column_index=0)
    assert drill_attr["contributing_references"] == 3

    # Mismatch in both directions: rows as attribute values, columns as codes.
    flipped = queries.matrix_coding(
        proj,
        rows=[{"kind": "attribute_value", "attribute_id": attr["id"],
               "value": "Fishing"}],
        columns=[{"kind": "code", "id": code}],
        count="references",
    )
    assert flipped["cells"] == [[2]]


def test_attribute_value_on_source_classification_still_works(proj):
    cls = cases.create_classification(proj, "File", kind="file")
    attr = cases.create_attribute(proj, cls["id"], "Type", data_type="text")
    src = sources.add_text(proj, "Note", "Quota changed after storm.")
    cases.set_value(proj, attr["id"], src["item_id"], "Interview")
    code = coding.create_code(proj, "Quota")["id"]
    coding.code_span(proj, code, src["item_id"], 0, 5)
    res = queries.matrix_coding(
        proj,
        rows=[{"kind": "code", "id": code}],
        columns=[{"kind": "attribute_value", "attribute_id": attr["id"],
                  "value": "Interview"}],
        count="references",
    )
    assert res["cells"] == [[1]]


def test_legacy_case_target_attribute_drilldown_returns_code_refs(proj):
    # Mimics imported dataset-row bindings: a case-target reference with the
    # same (source, start_y) key links the case to the coded dataset row.
    survey = sources.add_text(proj, "Survey", "alpha beta gamma")
    code = coding.create_code(proj, "Issue")["id"]
    ref = coding.code_span(proj, code, survey["item_id"], 0, 5, start_y=1)
    cls = cases.create_classification(proj, "Person")
    attr = cases.create_attribute(proj, cls["id"], "Role", data_type="text")
    case = cases.create_case(proj, "Respondent")
    cases.set_value(proj, attr["id"], case["id"], "Fisher")
    now = "2026-01-01T00:00:00Z"
    proj.execute(
        """INSERT INTO coding_references
           (id, code_id, source_id, ref_type, start_x, length_x, start_y,
            created_at, modified_at)
           VALUES (?,?,?,'coding',0,5,1,?,?)""",
        ("legacy-case-target-ref", case["id"], survey["item_id"], now, now))
    proj.commit()
    desc_r = [{"kind": "code", "id": code}]
    desc_c = [{"kind": "attribute_value", "attribute_id": attr["id"],
               "value": "Fisher"}]
    matrix = queries.matrix_coding(proj, desc_r, desc_c, count="references")
    assert matrix["cells"] == [[1]]
    drill = queries.matrix_cell_references(proj, desc_r, desc_c, 0, 0)
    assert drill["contributing_references"] >= 1
    assert ref["id"] in {r["reference_id"] for r in drill["references"]}


def test_legacy_drilldown_does_not_include_refs_with_different_y(proj):
    survey = sources.add_text(proj, "Survey", "alpha beta gamma delta")
    code = coding.create_code(proj, "Issue")["id"]
    # One proper text ref (NULL y) and an unrelated row-bound ref (y=7).
    good = coding.code_span(proj, code, survey["item_id"], 0, 5)
    bad = coding.code_span(proj, code, survey["item_id"], 0, 5, start_y=7)
    cls = cases.create_classification(proj, "Person")
    attr = cases.create_attribute(proj, cls["id"], "Role", data_type="text")
    case = cases.create_case(proj, "Respondent")
    cases.set_value(proj, attr["id"], case["id"], "Fisher")
    now = "2026-01-01T00:00:00Z"
    proj.execute(
        """INSERT INTO coding_references
           (id, code_id, source_id, ref_type, start_x, length_x,
            created_at, modified_at)
           VALUES (?,?,?,'coding',0,5,?,?)""",
        ("legacy-target-null", case["id"], survey["item_id"], now, now))
    proj.commit()
    desc_r = [{"kind": "code", "id": code}]
    desc_c = [{"kind": "attribute_value", "attribute_id": attr["id"],
               "value": "Fisher"}]
    drill = queries.matrix_cell_references(proj, desc_r, desc_c, 0, 0)
    ids = {r["reference_id"] for r in drill["references"]}
    assert good["id"] in ids
    assert bad["id"] not in ids
    # Flipped orientation uses the same NULL-Y key.
    flip = queries.matrix_cell_references(proj, desc_c, desc_r, 0, 0)
    flip_ids = {r["reference_id"] for r in flip["references"]}
    assert good["id"] in flip_ids and bad["id"] not in flip_ids


def test_project_modified_at_advances_on_mutation(proj):
    # Ensure a measurable timestamp difference even on coarse clocks.
    before = proj.info()["modified_at"]
    time.sleep(1.05)  # utcnow() has one-second resolution
    sources.add_text(proj, "Note", "Some text")
    after = proj.info()["modified_at"]
    assert after != before
    assert after >= before
