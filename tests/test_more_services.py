import pytest

from qualix.db import Project
from qualix.services import (
    cases, coding, framework, memos, relations, reports, sets, sources,
    visualization,
)


@pytest.fixture()
def proj(tmp_path):
    p = Project.create(tmp_path / "more.qlx", "More")
    yield p
    p.close()


def test_memos_relationships_sets(proj):
    src = sources.add_text(proj, "Interview", "Hello world. Fishing is life.")
    memo = memos.create(proj, "Reflection", "I should revisit this interview.")
    assert memo["format"] == "text"
    assert memo["plain_text"].startswith("I should")
    assert memos.list_memos(proj)[0]["name"] == "Reflection"
    relations.link_memo(proj, memo["item_id"], src["item_id"])

    rtype = relations.create_relationship_type(proj, "mentions")
    rel = relations.create_relationship(proj, src["item_id"], memo["item_id"],
                                        type_item_id=rtype["id"])
    assert rel["kind"] == "relationship"
    assert len(relations.list_relationships(proj)) == 1
    assert len(relations.links_of(proj, src["item_id"])) == 2
    graph = visualization.relationship_graph(proj)
    assert len(graph["nodes"]) == 2 and len(graph["edges"]) == 1

    code = coding.create_code(proj, "Life")
    coding.code_span(proj, code["id"], src["item_id"], 14, 15)
    s = sets.create_static(proj, "Coded sources", members=[src["item_id"]])
    assert [m["item_id"] for m in sets.members(proj, s["item_id"])] == [src["item_id"]]
    dyn = sets.create_dynamic(proj, "Codes used", {"type": "code", "min_references": 1})
    assert [m["item_id"] for m in sets.members(proj, dyn["item_id"])] == [code["id"]]


def test_framework_matrix_view(proj):
    s1 = sources.add_text(proj, "Int 1", "I love fishing. The river is clean.")
    s2 = sources.add_text(proj, "Int 2", "Fishing is hard. The river floods.")
    code = coding.create_code(proj, "River")
    coding.code_span(proj, code["id"], s1["item_id"], 16, 19)  # The river is clean.
    coding.code_span(proj, code["id"], s2["item_id"], 17, 17)  # The river floods.
    fw = framework.create(proj, "FW", row_ids=[s1["item_id"], s2["item_id"]],
                          column_ids=[code["id"]])
    framework.set_summary(proj, fw["item_id"], s1["item_id"], code["id"], "Clean river")
    v = framework.view(proj, fw["item_id"])
    cell = v["cells"][f"{s1['item_id']}|{code['id']}"]
    assert cell["summary"] == "Clean river"
    assert cell["reference_count"] == 1
    assert v["cells"][f"{s2['item_id']}|{code['id']}"]["reference_count"] == 1
    refs = framework.references_in_cell(proj, s1["item_id"], code["id"])
    assert refs[0]["text"] == "The river is clean."


def test_report_summary(proj):
    src = sources.add_text(proj, "Doc", "One two three four.")
    code = coding.create_code(proj, "Numbers")
    coding.code_span(proj, code["id"], src["item_id"], 0, 3)
    md = reports.project_summary_markdown(proj)
    assert "Project Summary: More" in md
    assert "| Numbers | Numbers | 1 |" in md
    d = reports.project_summary_data(proj)
    assert d["counts"]["coding_references"] == 1
    rep = reports.save_report(proj, "Summary", md)
    assert reports.get_report(proj, rep["item_id"])["content"] == md


def test_hierarchy_and_centrality(proj):
    s1 = sources.add_text(proj, "S1", "alpha beta gamma delta")
    s2 = sources.add_text(proj, "S2", "alpha beta")
    s3 = sources.add_text(proj, "S3", "gamma delta")
    c1 = coding.create_code(proj, "A")
    c2 = coding.create_code(proj, "B", parent_id=c1["id"])
    c3 = coding.create_code(proj, "C")
    for cid, s in [(c1["id"], s1), (c2["id"], s1), (c3["id"], s2)]:
        coding.code_span(proj, cid, s["item_id"], 0, 5)
    h = visualization.hierarchy_data(proj)
    assert len(h["roots"]) == 2
    assert h["roots"][0]["children"][0]["name"] == "B"
    g = visualization.cooccurrence_graph(proj)
    ids = {n["label"]: n for n in g["nodes"]}
    assert ids["A"]["degree"] == 1  # A and B share s1
    assert ids["B"]["degree"] == 1
    assert ids["C"]["degree"] == 0
