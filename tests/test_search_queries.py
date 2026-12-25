import pytest

from qualix.db import Project
from qualix.services import cases, coding, queries, search, sources


@pytest.fixture()
def proj(tmp_path):
    p = Project.create(tmp_path / "q.qlx", "Queries")
    yield p
    p.close()


def _two_sources(proj):
    s1 = sources.add_text(proj, "Interview 1", "I love fishing. The river is beautiful. Fishing is life.")
    s2 = sources.add_text(proj, "Interview 2", "The fishing village is quiet. I love the river.")
    return s1, s2


def test_text_search_modes(proj):
    _two_sources(proj)
    r = search.text_search(proj, "fishing", mode="all")
    assert r["total"] == 3
    r = search.text_search(proj, "fishing river", mode="all")
    assert r["total"] == 5  # both terms present in both sources -> all occurrences
    r = search.text_search(proj, "quiet", mode="any")
    assert r["total"] == 1
    r = search.text_search(proj, "I love fishing", mode="phrase")
    assert r["total"] == 1 and r["hits"][0]["text"] == "I love fishing"
    r = search.text_search(proj, "FISHING", mode="all", match_case=True)
    assert r["total"] == 0
    r = search.text_search(proj, "fish*", mode="all", wildcards=True)
    assert r["total"] == 3
    r = search.text_search(proj, "fish", mode="all", whole_words=False)
    assert r["total"] == 3


def test_text_search_boolean(proj):
    _two_sources(proj)
    r = search.text_search(proj, "fishing AND village", mode="boolean")
    assert r["total"] == 2  # only Interview 2 qualifies: fishing + village
    r = search.text_search(proj, "fishing OR village", mode="boolean")
    assert r["total"] == 4
    r = search.text_search(proj, "fishing NOT village", mode="boolean")
    assert r["total"] == 2  # Interview 1 only
    r = search.text_search(proj, '"fishing village" OR quiet', mode="boolean")
    assert r["total"] == 2
    r = search.text_search(proj, "(fishing OR quiet) AND river", mode="boolean")
    assert r["total"] == 6  # both interviews qualify; all positive term hits


def test_word_frequency(proj):
    sources.add_text(proj, "Text", "The cat sat on the mat. The cat is happy.")
    res = search.word_frequency(proj, use_stop_words=True)
    words = {w["word"]: w["count"] for w in res["words"]}
    assert words["cat"] == 2
    assert "the" not in words
    res2 = search.word_frequency(proj, use_stop_words=False)
    words2 = {w["word"]: w["count"] for w in res2["words"]}
    assert words2["the"] == 3


def test_coding_query_logic(proj):
    s1, s2 = _two_sources(proj)
    a = coding.create_code(proj, "Positive")
    b = coding.create_code(proj, "Nature")
    # s1: "I love fishing." [0,15) coded Positive; "The river is beautiful." [16,39) coded Nature
    coding.code_span(proj, a["id"], s1["item_id"], 0, 15)
    coding.code_span(proj, b["id"], s1["item_id"], 16, 23)
    # overlapping coding in s1: code a also on [0,10), code b on [4,15)
    r = queries.coding_query(proj, {"op": "AND", "children": [
        {"code_id": a["id"]}, {"code_id": b["id"]}]})
    assert r["total_segments"] == 0  # no overlap between a and b as coded above
    # add overlapping refs
    coding.code_span(proj, a["id"], s1["item_id"], 20, 10)   # inside Nature
    r = queries.coding_query(proj, {"op": "AND", "children": [
        {"code_id": a["id"]}, {"code_id": b["id"]}]})
    assert r["total_segments"] == 1
    assert r["sources"][0]["segments"][0]["start"] == 20
    assert r["sources"][0]["segments"][0]["length"] == 10

    r = queries.coding_query(proj, {"op": "OR", "children": [
        {"code_id": a["id"]}, {"code_id": b["id"]}]})
    segs = r["sources"][0]["segments"]
    assert len(segs) == 2  # [0,15) and [16,39) merged (20..30 inside 16..39)

    # AND NOT: Nature but not Positive -> [16,20) and [30,39)
    r = queries.coding_query(proj, {"op": "AND", "children": [
        {"code_id": b["id"]}, {"op": "NOT", "children": [{"code_id": a["id"]}]}]})
    segs = r["sources"][0]["segments"]
    assert [(s["start"], s["length"]) for s in segs] == [(16, 4), (30, 9)]

    r = queries.coding_query(proj, {"op": "NEAR", "distance": 2, "children": [
        {"code_id": a["id"]}, {"code_id": b["id"]}]})
    assert r["total_segments"] == 2  # both Positive spans lie near Nature


def test_crosstab_and_cases(proj):
    cls = cases.create_classification(proj, "Person", kind="case")
    age = cases.create_attribute(proj, cls["id"], "Age Group")
    gender = cases.create_attribute(proj, cls["id"], "Gender")
    for name, age_v, gender_v in [("A", "young", "F"), ("B", "young", "M"),
                                   ("C", "old", "F"), ("D", "old", "F")]:
        case = cases.create_case(proj, name)
        cases.set_value(proj, age["id"], case["id"], age_v)
        cases.set_value(proj, gender["id"], case["id"], gender_v)
    res = queries.crosstab(proj, age["id"], gender["id"])
    assert res["rows"] == ["old", "young"]
    assert res["columns"] == ["F", "M"]
    grid = dict(zip(res["rows"], res["cells"]))
    assert grid == {"old": [2, 0], "young": [1, 1]}
    a_id = proj.query_one("SELECT id FROM items WHERE name='A'")["id"]
    vals = cases.values_for_item(proj, a_id)
    assert {v["attribute_name"]: v["value_text"] for v in vals} == {
        "Age Group": "young", "Gender": "F"}


def test_coding_comparison(proj):
    s1 = sources.add_text(proj, "Doc", "0123456789" * 5)
    a = coding.create_code(proj, "A")
    b = coding.create_code(proj, "B")
    u1 = proj.scalar("SELECT id FROM users LIMIT 1")
    coding.code_span(proj, a["id"], s1["item_id"], 0, 20, created_by=u1)
    coding.code_span(proj, b["id"], s1["item_id"], 10, 20, created_by=u1)
    res = queries.coding_comparison(proj, a["id"], b["id"])
    assert res["chars_agreed"] == 10
    assert res["chars_only_a"] == 10
    assert res["chars_only_b"] == 10
    assert 0 < res["agreement"] < 1
