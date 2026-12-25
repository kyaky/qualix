"""QDPX media source types, original bytes packaging and transcript selections."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

from qualix.constants import SourceFormat
from qualix.db import Project
from qualix.services import coding, qdpx, sources

XSD = Path(__file__).parent / "fixtures" / "Project.xsd"


def _validate(qde: bytes) -> None:
    if not XSD.is_file():
        return
    from lxml import etree

    schema = etree.XMLSchema(etree.parse(str(XSD)))
    doc = etree.fromstring(qde)
    if not etree.parse(str(XSD)).getroot().get("targetNamespace"):
        for el in doc.iter():
            el.tag = etree.QName(el).localname
    assert schema.validate(doc), str(schema.error_log)


def test_media_sources_roundtrip_with_bytes_and_selections(tmp_path):
    proj = Project.create(tmp_path / "media.qlx", "Media")
    code = coding.create_code(proj, "Theme")

    pdf = sources.add_text(
        proj, "Paper", "This is a sample PDF text.", subtype=SourceFormat.PDF,
        content=b"%PDF-1.4 fake pdf bytes",
        metadata={"source_file": "paper.pdf", "size_bytes": 23})
    pic = sources.add_text(
        proj, "Photo", "", subtype=SourceFormat.PICTURE,
        content=b"\x89PNG fake image", metadata={"source_file": "photo.png"})
    audio = sources.add_text(
        proj, "Talk", "Speaker: hello world", subtype=SourceFormat.AUDIO,
        content=b"ID3 fake audio", metadata={"source_file": "talk.mp3"})
    video = sources.add_text(
        proj, "Clip", "Intro clip transcript", subtype=SourceFormat.VIDEO,
        content=b"fake mp4", metadata={"source_file": "clip.mp4"})
    notes = sources.add_text(
        proj, "Notes", "note text", subtype=SourceFormat.DOCX,
        content=b"PK fake docx", metadata={"source_file": "notes.docx"})

    r_pdf = coding.code_span(proj, code["id"], pdf["item_id"], 10, 6)   # sample
    r_audio = coding.code_span(proj, code["id"], audio["item_id"], 9, 5)  # hello
    r_video = coding.code_span(proj, code["id"], video["item_id"], 0, 5)  # Intro

    out = tmp_path / "media.qdpx"
    qdpx.export_qdpx(proj, out)
    with zipfile.ZipFile(out) as zf:
        names = zf.namelist()
        qde = zf.read("project.qde")
        ext = json.loads(zf.read("qualix-extension.json"))
        loss = json.loads(zf.read("qualix-loss-report.json"))
        for f in ext["files"]:
            assert f["path"] in names
        assert len(ext["files"]) == 5
        assert "PDFSource" in qde.decode("utf-8")
        assert "PictureSource" in qde.decode("utf-8")
        assert "AudioSource" in qde.decode("utf-8")
        assert "VideoSource" in qde.decode("utf-8")
        assert all(x["entity"] != "sources.original_bytes" for x in loss["items"])
    _validate(qde)
    proj.close()

    dst = Project.create(tmp_path / "imported.qlx", "Imported")
    counts = qdpx.import_qdpx(dst, out)
    assert counts["sources"] == 5
    assert counts["coding_references"] == 3
    assert not any(x["entity"].startswith("source:") for x in counts["losses"])

    by_name = {s["name"]: s for s in sources.list_sources(dst)}
    assert {n: s["format"] for n, s in by_name.items()} == {
        "Paper": SourceFormat.PDF,
        "Photo": SourceFormat.PICTURE,
        "Talk": SourceFormat.AUDIO,
        "Clip": SourceFormat.VIDEO,
        "Notes": SourceFormat.DOCX,
    }
    assert sources.get_content(dst, by_name["Paper"]["item_id"]) == b"%PDF-1.4 fake pdf bytes"
    assert sources.get_content(dst, by_name["Photo"]["item_id"]) == b"\x89PNG fake image"
    assert sources.get_content(dst, by_name["Talk"]["item_id"]) == b"ID3 fake audio"
    assert sources.get_content(dst, by_name["Clip"]["item_id"]) == b"fake mp4"
    assert sources.get_content(dst, by_name["Notes"]["item_id"]) == b"PK fake docx"
    assert by_name["Paper"]["metadata"]["source_file"] == "paper.pdf"
    assert by_name["Notes"]["metadata"]["source_file"] == "notes.docx"

    assert sources.get_text(dst, by_name["Paper"]["item_id"]) == "This is a sample PDF text."
    assert sources.get_text(dst, by_name["Talk"]["item_id"]) == "Speaker: hello world"
    assert sources.get_text(dst, by_name["Clip"]["item_id"]) == "Intro clip transcript"

    pdf_refs = coding.references_for_source(dst, by_name["Paper"]["item_id"])
    assert [coding.coded_text(dst, r) for r in pdf_refs] == ["sample"]
    audio_refs = coding.references_for_source(dst, by_name["Talk"]["item_id"])
    assert [coding.coded_text(dst, r) for r in audio_refs] == ["hello"]
    video_refs = coding.references_for_source(dst, by_name["Clip"]["item_id"])
    assert [coding.coded_text(dst, r) for r in video_refs] == ["Intro"]
    dst.close()


def test_imported_code_undo_redo_keeps_guid_and_no_duplicate(tmp_path):
    from qualix.services import audit, items

    qdpx_file = tmp_path / "onecode.qdpx"
    gid = "11111111-1111-4111-8111-111111111111"
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Project xmlns="urn:QDA-XML:project:1.0" name="OneCode">'
        f'<CodeBook><Codes><Code guid="{gid}" name="Theme"/></Codes></CodeBook>'
        "</Project>"
    )
    with zipfile.ZipFile(qdpx_file, "w") as zf:
        zf.writestr("project.qde", xml)

    p = Project.create(tmp_path / "undo.qlx", "Undo")
    counts = qdpx.import_qdpx(p, qdpx_file)
    assert counts["codes"] == 1
    assert items.get(p, gid)["name"] == "Theme"

    undo = audit.undo_last(p)
    assert undo["undone"] is True
    assert items.get(p, gid) is None
    assert items.list_by_type(p, "code") == []

    redo = audit.redo_last(p)
    assert redo["redone"] is True
    codes = items.list_by_type(p, "code")
    assert [c["id"] for c in codes] == [gid]
    assert audit.verify_chain(p)["ok"] is True
    p.close()


def test_crlf_text_and_spans_survive_roundtrip(tmp_path):
    text = "Line one.\r\nLine two.\r\nLine three."
    proj = Project.create(tmp_path / "crlf.qlx", "CRLF")
    src = sources.add_text(proj, "CRLF Doc", text)
    code = coding.create_code(proj, "Second")
    start = text.index("Line two.")
    coding.code_span(proj, code["id"], src["item_id"], start, len("Line two."))

    out = tmp_path / "crlf.qdpx"
    qdpx.export_qdpx(proj, out)
    with zipfile.ZipFile(out) as zf:
        qde = zf.read("project.qde")
    _validate(qde)
    proj.close()

    dst = Project.create(tmp_path / "crlf-imported.qlx", "CRLF Imported")
    qdpx.import_qdpx(dst, out)
    imported = {s["name"]: s for s in sources.list_sources(dst)}["CRLF Doc"]
    assert sources.get_text(dst, imported["item_id"]) == text
    refs = coding.references_for_source(dst, imported["item_id"])
    assert [coding.coded_text(dst, r) for r in refs] == ["Line two."]
    dst.close()
