import zipfile
from pathlib import Path

import pytest

from qualix.db import Project
from qualix.services import cases, coding, items, memos, qdpx, relations, sets, sources

XSD = Path(__file__).parent / "fixtures" / "Project.xsd"


def _seed(proj):
    folder = items.create(proj, type="folder", name="Files")
    s1 = sources.add_text(proj, "Interview 1", "I love fishing. The river is clean.",
                          parent_id=folder["id"])
    s2 = sources.add_text(proj, "Interview 2", "Fishing is hard. The river floods.")
    env = coding.create_code(proj, "Environment")
    fish = coding.create_code(proj, "Fishing", parent_id=env["id"])
    r1 = coding.code_span(proj, fish["id"], s1["item_id"], 7, 7)   # fishing
    r2 = coding.code_span(proj, env["id"], s1["item_id"], 16, 19)  # The river is clean.
    r3 = coding.code_span(proj, fish["id"], s2["item_id"], 0, 7)   # Fishing
    cls = cases.create_classification(proj, "Person", kind="case")
    age = cases.create_attribute(proj, cls["id"], "Age", data_type="number")
    for nm, age_v in [("Ken", 52), ("Wanda", 44)]:
        c = cases.create_case(proj, nm)
        cases.set_value(proj, age["id"], c["id"], age_v)
    memo = memos.create(proj, "Protocol", "Keep coding consistent.")
    sets.create_static(proj, "Coded", members=[s1["item_id"], fish["id"]])
    relations.create_relationship(proj, s1["item_id"], s2["item_id"], name="follows")
    return {"s1": s1, "s2": s2, "env": env, "fish": fish, "age": age}


def test_qdpx_roundtrip_and_xsd_validation(tmp_path):
    proj = Project.create(tmp_path / "src.qlx", "QDPX Test")
    seeded = _seed(proj)
    out = qdpx.export_qdpx(proj, tmp_path / "out.qdpx")
    assert out.is_file()
    with zipfile.ZipFile(out) as zf:
        assert "project.qde" in zf.namelist()
        qde = zf.read("project.qde")
    proj.close()

    # Validate against the REFI QDA-XML schema if lxml + the XSD are available.
    if XSD.is_file():
        from lxml import etree
        schema = etree.XMLSchema(etree.parse(str(XSD)))
        doc = etree.fromstring(qde)
        # The REFI QDA-XML Project.xsd has no targetNamespace; validate a
        # namespace-stripped copy of the document against it.
        if not etree.parse(str(XSD)).getroot().get("targetNamespace"):
            for el in doc.iter():
                el.tag = etree.QName(el).localname
        assert schema.validate(doc), str(schema.error_log)

    dst = Project.create(tmp_path / "dst.qlx", "Imported")
    counts = qdpx.import_qdpx(dst, out)
    assert counts["codes"] == 2
    assert counts["sources"] == 2
    assert counts["coding_references"] == 3
    assert counts["cases"] == 2
    assert counts["variables"] == 1
    assert counts["sets"] == 1
    assert counts["links"] == 1
    assert counts["notes"] == 1

    # Check content and spans survived.
    srcs = {s["name"]: s for s in sources.list_sources(dst)}
    assert sources.get_text(dst, srcs["Interview 1"]["item_id"]) == (
        "I love fishing. The river is clean.")
    refs = coding.references_for_source(dst, srcs["Interview 1"]["item_id"])
    texts = sorted(coding.coded_text(dst, r) for r in refs)
    assert texts == ["The river is clean.", "fishing"]

    codes = {c["name"] for c in items.list_by_type(dst, "code")}
    assert codes == {"Environment", "Fishing"}
    # nested code relationship preserved
    fish_item = next(c for c in items.list_by_type(dst, "code") if c["name"] == "Fishing")
    parent = items.require(dst, fish_item["parent_id"])
    assert parent["name"] == "Environment"

    # case values
    case_rows = cases.values_for_item(
        dst, next(c["id"] for c in items.list_by_type(dst, "case") if c["name"] == "Ken"))
    assert case_rows[0]["value_number"] == 52.0
    dst.close()
