"""Regression tests for the first P0 reliability batch."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from qualix.db import ConflictError, Project
from qualix.services import coding, items, sources
from qualix.web.app import create_app


@pytest.fixture()
def proj(tmp_path):
    p = Project.create(tmp_path / "p0.qlx", "P0")
    yield p
    p.close()


# -- JSON-serialisable source DTOs ----------------------------------------

def test_source_get_is_json_safe_and_content_is_separate(tmp_path, proj):
    src = sources.add_text(proj, "Notes", "plain text")
    assert src["has_content"] is False
    assert "content" not in src
    json.dumps(src)  # must not raise

    f = tmp_path / "file.txt"
    f.write_text("hello from disk", encoding="utf-8")
    imported = sources.import_file(proj, f)
    assert imported["has_content"] is True
    assert "content" not in imported
    json.dumps(imported)
    assert sources.get_content(proj, imported["item_id"]) == b"hello from disk"


# -- text encodings / formats ---------------------------------------------

def test_gb18030_text_is_imported_correctly(tmp_path, proj):
    text = "中文访谈：河流很美。"
    f = tmp_path / "访谈.txt"
    f.write_bytes(text.encode("gb18030"))
    src = sources.import_file(proj, f)
    assert sources.get_text(proj, src["item_id"]) == text


def test_western_cp1252_still_decodes_as_western(proj):
    assert sources.decode_text_bytes("café".encode("cp1252")) == "café"


def test_binary_file_rejected_with_clear_error(tmp_path, proj):
    f = tmp_path / "blob.txt"
    f.write_bytes(b"\x00\x01\x02binary")
    with pytest.raises(ValueError, match="unsupported binary"):
        sources.import_file(proj, f)


def test_xlsx_is_parsed_as_dataset(tmp_path, proj):
    shared = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<si><t>Name</t></si><si><t>Age</t></si>"
        "<si><t>Alice</t></si><si><t>30</t></si></sst>"
    )
    sheet = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
        '<row r="2"><c r="A2" t="s"><v>2</v></c><c r="B2"><v>30</v></c></row>'
        "</sheetData></worksheet>"
    )
    f = tmp_path / "survey.xlsx"
    with zipfile.ZipFile(f, "w") as zf:
        zf.writestr("xl/sharedStrings.xml", shared)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)
    src = sources.import_file(proj, f)
    assert src["format"] == "dataset"
    assert src["metadata"]["headers"] == ["Name", "Age"]
    assert src["metadata"]["row_count"] == 1
    assert "Name: Alice; Age: 30" in sources.get_text(proj, src["item_id"])


# -- Unicode coordinates ---------------------------------------------------

def test_astral_characters_do_not_shift_offsets(proj):
    src = sources.add_text(proj, "Emoji", "A\U0001f642BC")
    code = coding.create_code(proj, "Letter B")
    ref = coding.code_span(proj, code["id"], src["item_id"], 2, 1)
    assert coding.coded_text(proj, ref) == "B"


# -- revision drift protection on text edits ------------------------------

def test_update_text_rejects_coded_source_without_force(proj):
    src = sources.add_text(proj, "Doc", "The river is clean.")
    code = coding.create_code(proj, "River")
    coding.code_span(proj, code["id"], src["item_id"], 4, 5)
    with pytest.raises(ConflictError):
        sources.update_text(proj, src["item_id"], "The river is very clean.")
    assert sources.get_text(proj, src["item_id"]) == "The river is clean."


def test_update_text_force_reanchors_local_edit(proj):
    src = sources.add_text(proj, "Doc", "The river is clean.")
    code = coding.create_code(proj, "River")
    r1 = coding.code_span(proj, code["id"], src["item_id"], 0, 3)   # The
    r2 = coding.code_span(proj, code["id"], src["item_id"], 13, 6)  # clean.
    sources.update_text(proj, src["item_id"], "The river is very clean.", force=True)
    assert coding.coded_text(proj, coding.get_reference(proj, r1["id"])) == "The"
    assert coding.coded_text(proj, coding.get_reference(proj, r2["id"])) == "clean."


# -- unified transactions --------------------------------------------------

def test_transaction_rolls_back_outer_and_nested(proj):
    with pytest.raises(RuntimeError):
        with proj.transaction():
            coding.create_code(proj, "Rolled back")
            raise RuntimeError("boom")
    assert proj.scalar("SELECT COUNT(*) FROM items WHERE name='Rolled back'") == 0

    with proj.transaction():
        coding.create_code(proj, "Kept")
        try:
            with proj.transaction():
                coding.create_code(proj, "Nested rolled back")
                raise ValueError("nested")
        except ValueError:
            pass
    names = {r["name"] for r in proj.query("SELECT name FROM items WHERE type='code'")}
    assert names == {"Kept"}


def test_close_rolls_back_uncommitted_work(tmp_path):
    path = tmp_path / "rollback.qlx"
    p = Project.create(path, "Rollback")
    p.execute("INSERT INTO meta(key, value) VALUES ('uncommitted', 'yes')")
    p.close()
    p2 = Project.open(path)
    try:
        assert p2.scalar("SELECT value FROM meta WHERE key='uncommitted'") is None
    finally:
        p2.close()


def test_web_request_is_one_transaction(tmp_path):
    path = tmp_path / "api.qlx"
    p = Project.create(path, "API")
    parent = items.create(p, type="folder", name="Parent")
    child = items.create(p, type="folder", name="Child", parent_id=parent["id"])
    p.close()

    client = TestClient(create_app(path))
    # Rename works, then an invalid move fails; the whole request must roll back.
    r = client.patch(f"/api/items/{parent['id']}",
                     json={"name": "Renamed", "parent_id": child["id"]})
    assert r.status_code == 400
    p2 = Project.open(path)
    try:
        assert items.require(p2, parent["id"])["name"] == "Parent"
    finally:
        p2.close()


# -- web API: source JSON, 409 conflict, Unicode offsets, content endpoint --

def test_web_source_endpoints_and_conflict(tmp_path):
    path = tmp_path / "web.qlx"
    p = Project.create(path, "Web")
    src = sources.add_text(p, "Emoji", "A\U0001f642BC")
    code = coding.create_code(p, "Letter")
    ref = coding.code_span(p, code["id"], src["item_id"], 2, 1)
    f = tmp_path / "disk.txt"
    f.write_bytes(b"disk bytes")
    imported = sources.import_file(p, f)
    p.close()

    client = TestClient(create_app(path))
    r = client.get(f"/api/sources/{src['item_id']}")
    assert r.status_code == 200
    body = r.json()
    assert body["source"]["has_content"] is False
    assert body["references"][0]["coded_text"] == "B"
    assert body["references"][0]["start_x"] == 2

    r = client.get(f"/api/sources/{imported['item_id']}/content")
    assert r.status_code == 200 and r.content == b"disk bytes"

    # Editing coded text is rejected with 409 until explicitly forced.
    r = client.patch(f"/api/sources/{src['item_id']}", json={"text": "A\U0001f642BXC"})
    assert r.status_code == 409
    r = client.patch(f"/api/sources/{src['item_id']}",
                     json={"text": "A\U0001f642BXC", "force": True})
    assert r.status_code == 200
    detail = client.get(f"/api/sources/{src['item_id']}").json()
    assert detail["references"][0]["coded_text"] == "B"


# -- CLI contract documented in README ------------------------------------

def test_cli_import_emits_valid_json(tmp_path):
    from typer.testing import CliRunner

    from qualix.cli import app

    path = tmp_path / "cli.qlx"
    Project.create(path, "CLI").close()
    f = tmp_path / "note.txt"
    f.write_text("hello cli", encoding="utf-8")
    result = CliRunner().invoke(app, ["--project", str(path), "import", str(f)])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["name"] == "note.txt"
    assert "content" not in payload
