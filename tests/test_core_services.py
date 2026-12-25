import io
import zipfile
from pathlib import Path

import pytest

from qualix.constants import ItemType, SourceFormat
from qualix.db import Project
from qualix.services import coding, items, sources


@pytest.fixture()
def proj(tmp_path):
    p = Project.create(tmp_path / "test.qlx", "Test Project")
    yield p
    p.close()


def test_tree_create_rename_move_delete(proj):
    files = items.create(proj, type=ItemType.FOLDER, name="Files")
    interviews = items.create(proj, type=ItemType.FOLDER, name="Interviews", parent_id=files["id"])
    src = items.create(
        proj, type=ItemType.SOURCE, subtype=SourceFormat.TEXT, name="Ken",
        parent_id=interviews["id"],
    )
    assert src["hierarchical_name"] == "Files\\Interviews\\Ken"
    items.rename(proj, interviews["id"], "Participants")
    src = items.require(proj, src["id"])
    assert src["hierarchical_name"] == "Files\\Participants\\Ken"
    assert items.find_by_path(proj, "Files/Participants/Ken")["id"] == src["id"]

    with pytest.raises(ValueError):
        items.move(proj, files["id"], interviews["id"])  # into a descendant

    codes = items.create(proj, type=ItemType.FOLDER, name="Codes")
    items.move(proj, interviews["id"], codes["id"])
    src = items.require(proj, src["id"])
    assert src["hierarchical_name"] == "Codes\\Participants\\Ken"

    items.delete(proj, codes["id"])
    assert items.get(proj, src["id"]) is None


def test_source_text_and_fts(proj):
    folder = items.create(proj, type=ItemType.FOLDER, name="Files")
    src = sources.add_text(
        proj, "Interview 1", "I love fishing.\n\nThe river is beautiful.",
        parent_id=folder["id"],
    )
    assert src["word_count"] == 7
    assert src["char_count"] == len("I love fishing.\n\nThe river is beautiful.")
    hits = proj.query("SELECT item_id FROM source_fts WHERE source_fts MATCH 'beautiful'")
    assert [h["item_id"] for h in hits] == [src["item_id"]]
    sources.update_text(proj, src["item_id"], "Completely different text now.")
    hits = proj.query("SELECT item_id FROM source_fts WHERE source_fts MATCH 'beautiful'")
    assert hits == []


def test_coding_span_coverage_and_summary(proj):
    src = sources.add_text(proj, "Interview 1", "I love fishing. The river is beautiful.")
    nut = coding.create_code(proj, "Nature", description="Natural environment")
    fish = coding.create_code(proj, "Fishing", parent_id=nut["id"])
    r1 = coding.code_span(proj, nut["id"], src["item_id"], 0, 14)
    r2 = coding.code_span(proj, fish["id"], src["item_id"], 16, 23)
    assert coding.coded_text(proj, r1) == "I love fishing"
    assert coding.coded_text(proj, r2) == "The river is beautiful."
    cov = coding.coverage_for_source(proj, src["item_id"])
    assert cov["chars_coded"] == 37
    assert cov["reference_count"] == 2
    # overlaps are merged for coverage
    coding.code_span(proj, nut["id"], src["item_id"], 5, 10)
    cov = coding.coverage_for_source(proj, src["item_id"])
    assert cov["chars_coded"] == 38
    summary = {s["name"]: s for s in coding.code_summary(proj)}
    assert summary["Nature"]["reference_count"] == 2
    assert summary["Fishing"]["source_count"] == 1
    with pytest.raises(ValueError):
        coding.code_span(proj, nut["id"], src["item_id"], 100, 5)
    with pytest.raises(ValueError):
        coding.get_code(proj, src["item_id"])


def test_import_docx(tmp_path, proj):
    # Build a tiny valid .docx in memory.
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>Hello </w:t></w:r><w:r><w:t>world</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>Second paragraph.</w:t></w:r></w:p></w:body></w:document>"
    )
    p = tmp_path / "note.docx"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("word/document.xml", doc_xml)
    src = sources.import_file(proj, p)
    assert src["format"] == SourceFormat.DOCX
    text = sources.get_text(proj, src["item_id"])
    assert text == "Hello world\nSecond paragraph."


def test_import_csv_dataset(tmp_path, proj):
    p = tmp_path / "survey.csv"
    p.write_text("Name,Age\nAlice,30\nBob,41\n", encoding="utf-8")
    src = sources.import_file(proj, p)
    assert src["format"] == SourceFormat.DATASET
    assert src["metadata"]["headers"] == ["Name", "Age"]
    assert src["metadata"]["row_count"] == 2
    text = sources.get_text(proj, src["item_id"])
    assert "Name: Alice; Age: 30" in text


def test_regions_and_region_coding(proj):
    src = sources.add_text(proj, "Interview A", "Speaker 1: Hello there. Speaker 2: Hi!")
    reg = sources.add_region(
        proj, src["item_id"], "Hello there.", kind="transcript",
        start_x=0, length_x=3000, properties={"speaker": "Speaker 1"},
    )
    ref = coding.code_span(
        proj, coding.create_code(proj, "Greeting")["id"], src["item_id"],
        0, 5, region_id=reg["id"],
    )
    assert coding.coded_text(proj, ref) == "Hello"
    with pytest.raises(ValueError):
        coding.code_span(proj, ref["code_id"], src["item_id"], 0, 5, region_id="nope")
