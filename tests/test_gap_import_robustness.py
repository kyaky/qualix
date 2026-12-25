"""Regression tests for import robustness (audit P0-2).

These cover signature-first format detection, RTF/ODT extraction, friendly
failures for legacy/corrupt/empty files and actionable CLI errors.
"""

from __future__ import annotations

import io
import zipfile

import pytest
from typer.testing import CliRunner

from qualix.cli import app as cli_app
from qualix.db import Project
from qualix.services import sources


@pytest.fixture()
def proj(tmp_path):
    p = Project.create(tmp_path / "imports.qlx", "Imports")
    yield p
    p.close()


# -- RTF ------------------------------------------------------------------

def test_basic_rtf_is_converted_not_stored_as_markup(tmp_path, proj):
    rtf = (
        b"{\\rtf1\\ansi\\deff0{\\fonttbl{\\f0 Times New Roman;}}"
        b"{\\colortbl;\\red0\\green0\\blue0;}"
        b"\\f0\\fs24 Hello \\b world\\b0.\\par Second paragraph\\par}"
    )
    f = tmp_path / "interview.rtf"
    f.write_bytes(rtf)
    src = sources.import_file(proj, f)
    text = sources.get_text(proj, src["item_id"])
    assert text == "Hello world.\nSecond paragraph"
    assert "{\\rtf" not in text
    assert "Times New Roman" not in text
    assert src["metadata"]["original_format"] == "rtf"
    assert src["format"] == "text"


def test_rtf_handles_hex_unicode_and_tabs(tmp_path, proj):
    rtf = (
        b"{\\rtf1\\ansi\\uc1 Caf\\'e9\\par "
        b"Chinese: \\u30740?\\u31350?\\par "
        b"A\\tab B\\par}"
    )
    f = tmp_path / "enc.rtf"
    f.write_bytes(rtf)
    src = sources.import_file(proj, f)
    text = sources.get_text(proj, src["item_id"])
    assert "Café" in text
    assert "研究" in text
    assert "A\tB" in text


def test_rtf_detected_by_signature_even_with_wrong_suffix(tmp_path, proj):
    f = tmp_path / "mislabelled.txt"
    f.write_bytes(b"{\\rtf1\\ansi Plain from RTF\\par}")
    src = sources.import_file(proj, f)
    assert sources.get_text(proj, src["item_id"]) == "Plain from RTF"


# -- ODT ------------------------------------------------------------------

def _minimal_odt(body_xml: str) -> bytes:
    content = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
        f"<office:body><office:text>{body_xml}</office:text></office:body>"
        "</office:document-content>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        zf.writestr("content.xml", content)
    return buf.getvalue()


def test_odt_is_extracted_not_rejected(tmp_path, proj):
    data = _minimal_odt(
        "<text:p>First <text:span>styled</text:span> line</text:p>"
        "<text:p>Second<text:tab/>column</text:p>"
    )
    f = tmp_path / "notes.odt"
    f.write_bytes(data)
    src = sources.import_file(proj, f)
    text = sources.get_text(proj, src["item_id"])
    assert "First styled line" in text
    assert "Second\tcolumn" in text
    assert src["metadata"]["original_format"] == "odt"


# -- friendly failures ----------------------------------------------------

def test_empty_file_is_rejected_with_clear_message(tmp_path, proj):
    f = tmp_path / "empty.txt"
    f.write_bytes(b"")
    with pytest.raises(ValueError, match="file is empty"):
        sources.import_file(proj, f)


def test_whitespace_only_file_is_rejected(tmp_path, proj):
    f = tmp_path / "blank.md"
    f.write_text("   \n\t\n", encoding="utf-8")
    with pytest.raises(ValueError, match="no extractable text"):
        sources.import_file(proj, f)


def test_legacy_ole_doc_is_rejected_with_actionable_message(tmp_path, proj):
    f = tmp_path / "old.doc"
    f.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64)
    with pytest.raises(ValueError, match="legacy binary Office format") as exc:
        sources.import_file(proj, f)
    assert "Save it as .docx" in str(exc.value)


def test_corrupt_docx_is_rejected_without_leaking_zipfile_error(tmp_path, proj):
    f = tmp_path / "broken.docx"
    f.write_bytes(b"not a zip at all")
    with pytest.raises(ValueError, match="not a valid .docx"):
        sources.import_file(proj, f)


def test_corrupt_pdf_is_rejected_with_clear_error(tmp_path, proj):
    f = tmp_path / "broken.pdf"
    f.write_bytes(b"%PDF-1.7\nthis is not really a pdf")
    with pytest.raises(ValueError, match="could not read PDF"):
        sources.import_file(proj, f)


def test_image_only_pdf_reports_no_extractable_text(tmp_path, proj):
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    f = tmp_path / "scan.pdf"
    f.write_bytes(buf.getvalue())
    with pytest.raises(ValueError, match="no extractable text") as exc:
        sources.import_file(proj, f)
    assert "OCR" in str(exc.value)


def test_unknown_binary_extension_is_rejected(tmp_path, proj):
    f = tmp_path / "data.bin"
    f.write_bytes(b"\x00\x01\x02\x03")
    with pytest.raises(ValueError, match="unsupported binary"):
        sources.import_file(proj, f)


def test_unknown_text_extension_imports_with_warning(tmp_path, proj):
    f = tmp_path / "notes.xyz"
    f.write_text("plain words", encoding="utf-8")
    src = sources.import_file(proj, f)
    assert sources.get_text(proj, src["item_id"]) == "plain words"
    assert "unknown extension" in src["metadata"]["import_warning"]


def test_html_title_is_separated_and_stored_in_metadata(tmp_path, proj):
    f = tmp_path / "page.html"
    f.write_text(
        "<html><head><title>Estuary News</title></head>"
        "<body><h1>River pollution report</h1><p>Body text.</p></body></html>",
        encoding="utf-8")
    src = sources.import_file(proj, f)
    text = sources.get_text(proj, src["item_id"])
    assert text.splitlines()[0] == "River pollution report"
    assert "Estuary News" not in text
    assert "Estuary News\nRiver" not in text
    assert src["metadata"]["html_title"] == "Estuary News"


def test_encrypted_office_ole_gets_distinct_message(tmp_path, proj):
    f = tmp_path / "secret.docx"
    payload = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 32 \
        + "EncryptedPackage".encode("utf-16le")
    f.write_bytes(payload)
    with pytest.raises(ValueError, match="password-protected"):
        sources.import_file(proj, f)


def test_zip_bomb_like_docx_is_rejected(tmp_path, proj):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", b"A" * (40 * 1024 * 1024))
    f = tmp_path / "bomb.docx"
    f.write_bytes(buf.getvalue())
    with pytest.raises(ValueError, match="safety limits"):
        sources.import_file(proj, f)


def test_csv_large_field_and_duplicate_headers(tmp_path, proj):
    big = "x" * (300 * 1024)
    f = tmp_path / "survey.csv"
    f.write_text(
        f"Name,Name,,Notes\nAlice,A2,{big}\n", encoding="utf-8")
    src = sources.import_file(proj, f)
    meta = src["metadata"]
    assert meta["headers"] == ["Name", "Name (2)", "Col3", "Notes"]
    assert meta["row_count"] == 1
    assert big in sources.get_text(proj, src["item_id"])


def test_xlsx_multiple_sheets_records_warning(tmp_path, proj):
    shared = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<si><t>Name</t></si><si><t>Alice</t></si></sst>"
    )
    sheet = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        '<row r="1"><c r="A1" t="s"><v>0</v></c></row>'
        '<row r="2"><c r="A2" t="s"><v>1</v></c></row>'
        "</sheetData></worksheet>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheets>"
        '<sheet name="Main" sheetId="1"/>'
        '<sheet name="Extra" sheetId="2"/>'
        "</sheets></workbook>"
    )
    f = tmp_path / "multi.xlsx"
    with zipfile.ZipFile(f, "w") as zf:
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/sharedStrings.xml", shared)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)
    src = sources.import_file(proj, f)
    meta = src["metadata"]
    assert meta["sheet_name"] == "Main"
    assert meta["sheet_count"] == 2
    assert meta["ignored_sheets"] == ["Extra"]
    assert "only the first worksheet" in meta["dataset_warning"]


def test_utf16_bom_text_is_not_rejected_as_binary(tmp_path, proj):
    f = tmp_path / "wide.txt"
    f.write_bytes("Hello UTF-16 访谈".encode("utf-16"))
    src = sources.import_file(proj, f)
    assert sources.get_text(proj, src["item_id"]) == "Hello UTF-16 访谈"


def test_utf32_bom_text_decodes_correctly(tmp_path, proj):
    f = tmp_path / "wide32.txt"
    f.write_bytes("Hello UTF-32 访谈".encode("utf-32"))
    src = sources.import_file(proj, f)
    assert sources.get_text(proj, src["item_id"]) == "Hello UTF-32 访谈"


def test_rtf_with_utf8_bom_is_parsed_as_rtf(tmp_path, proj):
    f = tmp_path / "bom.rtf"
    f.write_bytes(b"\xef\xbb\xbf{\\rtf1\\ansi BOM rich text\\par}")
    src = sources.import_file(proj, f)
    assert sources.get_text(proj, src["item_id"]) == "BOM rich text"
    assert src["metadata"]["original_format"] == "rtf"


def test_invalid_rtf_and_odt_are_rejected_not_imported_as_text(tmp_path, proj):
    bad_rtf = tmp_path / "fake.rtf"
    bad_rtf.write_text("just plain words", encoding="utf-8")
    with pytest.raises(ValueError, match="not a valid \\.rtf"):
        sources.import_file(proj, bad_rtf)

    bad_odt = tmp_path / "fake.odt"
    bad_odt.write_text("just plain words", encoding="utf-8")
    with pytest.raises(ValueError, match="not a valid \\.odt"):
        sources.import_file(proj, bad_odt)


def test_xlsx_uses_workbook_sheet_order_not_sorted_filename(tmp_path, proj):
    shared = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<si><t>FirstHeader</t></si><si><t>FirstValue</t></si>"
        "<si><t>SecondSheet</t></si></sst>"
    )
    sheet_first = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        '<row r="1"><c r="A1" t="s"><v>0</v></c></row>'
        '<row r="2"><c r="A2" t="s"><v>1</v></c></row>'
        "</sheetData></worksheet>"
    )
    sheet_second = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        '<row r="1"><c r="A1" t="s"><v>2</v></c></row>'
        "</sheetData></worksheet>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<sheets>"
        '<sheet name="First" sheetId="1" r:id="rId1"/>'
        '<sheet name="Second" sheetId="2" r:id="rId2"/>'
        "</sheets></workbook>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    f = tmp_path / "reordered.xlsx"
    with zipfile.ZipFile(f, "w") as zf:
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", rels)
        zf.writestr("xl/sharedStrings.xml", shared)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_second)
        zf.writestr("xl/worksheets/sheet2.xml", sheet_first)
    src = sources.import_file(proj, f)
    assert src["metadata"]["sheet_name"] == "First"
    assert "FirstHeader: FirstValue" in sources.get_text(proj, src["item_id"])
    assert "SecondSheet" not in sources.get_text(proj, src["item_id"])


def test_xlsx_missing_first_relationship_is_rejected(tmp_path, proj):
    shared = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<si><t>H</t></si><si><t>V</t></si></sst>"
    )
    sheet = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        '<row r="1"><c r="A1" t="s"><v>0</v></c></row>'
        '<row r="2"><c r="A2" t="s"><v>1</v></c></row>'
        "</sheetData></worksheet>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<sheets>"
        '<sheet name="First" sheetId="1" r:id="rId1"/>'
        '<sheet name="Second" sheetId="2" r:id="rId2"/>'
        "</sheets></workbook>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/missing.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    f = tmp_path / "broken-rel.xlsx"
    with zipfile.ZipFile(f, "w") as zf:
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", rels)
        zf.writestr("xl/sharedStrings.xml", shared)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)
    with pytest.raises(ValueError, match="missing first worksheet relationship"):
        sources.import_file(proj, f)


def test_xlsx_without_rels_and_lone_sheet2_is_rejected(tmp_path, proj):
    shared = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<si><t>H</t></si><si><t>V</t></si></sst>"
    )
    sheet = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        '<row r="1"><c r="A1" t="s"><v>0</v></c></row>'
        '<row r="2"><c r="A2" t="s"><v>1</v></c></row>'
        "</sheetData></worksheet>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheets>"
        '<sheet name="First" sheetId="1"/>'
        '<sheet name="Second" sheetId="2"/>'
        "</sheets></workbook>"
    )
    f = tmp_path / "lone-sheet2.xlsx"
    with zipfile.ZipFile(f, "w") as zf:
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/sharedStrings.xml", shared)
        zf.writestr("xl/worksheets/sheet2.xml", sheet)
    with pytest.raises(ValueError, match="missing first worksheet"):
        sources.import_file(proj, f)


def test_import_name_with_path_separators_is_sanitized(tmp_path, proj):
    f = tmp_path / "note.txt"
    f.write_text("hello", encoding="utf-8")
    src = sources.import_file(proj, f, name="a/b\\c")
    assert src["name"] == "a_b_c"
    assert src["metadata"]["original_name"] == "a/b\\c"
    assert "a_b_c" in [s["name"] for s in sources.list_sources(proj)]


# -- CLI friendliness -----------------------------------------------------

def test_cli_import_reports_error_not_traceback(tmp_path):
    project_path = tmp_path / "cli.qlx"
    Project.create(project_path, "CLI").close()
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"%PDF-1.7\nbroken")
    runner = CliRunner()
    result = runner.invoke(
        cli_app, ["--project", str(project_path), "--json", "import", str(bad)],
        catch_exceptions=False,
    )
    assert result.exit_code == 1
    assert '"error"' in result.output
    assert "Traceback" not in result.output
    assert "could not read PDF" in result.output
