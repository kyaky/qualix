"""Regression tests for audit P0-4: QDPX merge safety, validation, CLI cleanup."""

from __future__ import annotations

import json
import zipfile

import pytest
from typer.testing import CliRunner

from qualix.cli import app as cli_app
from qualix.db import Project
from qualix.services import cases, coding, items, memos, qdpx, sources


def _sample_qdpx(tmp_path):
    """Export a small project to a .qdpx archive and return its path."""
    src_project = Project.create(tmp_path / "src.qlx", "Source")
    try:
        src = sources.add_text(src_project, "Interview", "alpha beta gamma delta")
        code = coding.create_code(src_project, "Theme")
        coding.code_span(src_project, code["id"], src["item_id"], 0, 5)
        cases.create_case(src_project, "Participant A")
        memos.create(src_project, "Note", "memo text")
        out = tmp_path / "sample.qdpx"
        qdpx.export_qdpx(src_project, out)
        return out
    finally:
        src_project.close()


def test_import_into_non_empty_project_requires_explicit_merge(tmp_path):
    archive = _sample_qdpx(tmp_path)
    dst = Project.create(tmp_path / "dst.qlx", "Existing")
    try:
        coding.create_code(dst, "Already here")
        with pytest.raises(ValueError, match="not empty") as exc:
            qdpx.import_qdpx(dst, archive)
        assert "merge=True" in str(exc.value)
        # Nothing was imported by the refused attempt.
        assert len(items.list_by_type(dst, "code")) == 1
        assert sources.list_sources(dst) == []
    finally:
        dst.close()


def test_merge_skip_is_idempotent_on_second_import(tmp_path):
    archive = _sample_qdpx(tmp_path)
    dst = Project.create(tmp_path / "dst.qlx", "Destination")
    try:
        first = qdpx.import_qdpx(dst, archive)
        assert first["codes"] == 1 and first["sources"] == 1
        assert first["coding_references"] == 1
        counts_before = {
            "codes": len(items.list_by_type(dst, "code")),
            "sources": len(sources.list_sources(dst)),
            "cases": len(items.list_by_type(dst, "case")),
            "memos": len(items.list_by_type(dst, "memo")),
        }
        second = qdpx.import_qdpx(dst, archive, merge=True, duplicate_policy="skip")
        assert second["codes"] == 0
        assert second["sources"] == 0
        assert second["coding_references"] == 0
        assert second["cases"] == 0
        assert second["notes"] == 0
        assert second["skipped"]["codes"] == 1
        assert second["skipped"]["sources"] == 1
        counts_after = {
            "codes": len(items.list_by_type(dst, "code")),
            "sources": len(sources.list_sources(dst)),
            "cases": len(items.list_by_type(dst, "case")),
            "memos": len(items.list_by_type(dst, "memo")),
        }
        assert counts_after == counts_before
    finally:
        dst.close()


def test_merge_rename_creates_unique_names(tmp_path):
    archive = _sample_qdpx(tmp_path)
    dst = Project.create(tmp_path / "dst.qlx", "Destination")
    try:
        qdpx.import_qdpx(dst, archive)
        merged = qdpx.import_qdpx(dst, archive, merge=True, duplicate_policy="rename")
        assert merged["codes"] == 1 and merged["sources"] == 1
        code_names = sorted(c["name"] for c in items.list_by_type(dst, "code"))
        assert code_names == ["Theme", "Theme (imported 2)"]
        source_names = sorted(s["name"] for s in sources.list_sources(dst))
        assert source_names == ["Interview", "Interview (imported 2)"]
    finally:
        dst.close()


def test_qdpx_roundtrip_preserves_explicit_zero_coordinates(tmp_path):
    p = Project.create(tmp_path / "coords.qlx", "Coords")
    try:
        src = sources.add_text(p, "Doc", "alpha beta gamma delta")
        code = coding.create_code(p, "Theme")["id"]
        original = coding.code_span(
            p, code, src["item_id"], 0, 5, start_y=0, start_z=0)
        archive = tmp_path / "coords.qdpx"
        qdpx.export_qdpx(p, archive)
    finally:
        p.close()
    dst = Project.create(tmp_path / "coords-dst.qlx", "Coords Dst")
    try:
        counts = qdpx.import_qdpx(dst, archive)
        assert counts["coding_references"] == 1
        row = dst.query_one(
            "SELECT start_y, length_y, start_z FROM coding_references LIMIT 1")
        assert row["start_y"] == 0
        assert row["length_y"] is None
        assert row["start_z"] == 0
        assert original["start_z"] == 0
    finally:
        dst.close()


def test_merged_external_guid_alias_blocks_withdrawal_resurrection(tmp_path):
    from qualix.services import privacy
    foreign = "33333333-3333-4333-8333-333333333333"
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Project xmlns="urn:QDA-XML:project:1.0" name="Alias">'
        f'<Sources><TextSource guid="{foreign}" name="Doc">'
        "<PlainTextContent>Private body</PlainTextContent>"
        "</TextSource></Sources></Project>"
    )
    archive = tmp_path / "alias.qdpx"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("project.qde", xml)
    p = Project.create(tmp_path / "alias.qlx", "Alias")
    try:
        local = sources.add_text(p, "Doc", "Private body")
        merged = qdpx.import_qdpx(p, archive, merge=True,
                                  duplicate_policy="skip")
        assert merged["sources"] == 0
        assert len(sources.list_sources(p)) == 1
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[local["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        assert sources.list_sources(p) == []
        again = qdpx.import_qdpx(p, archive, merge=True, duplicate_policy="skip")
        assert again["sources"] == 0
        assert sources.list_sources(p) == []
        assert any(x["entity"] == "source:withdrawn_guid"
                   for x in again["losses"])
    finally:
        p.close()


def test_invalid_extension_reference_coordinate_raises_valueerror(tmp_path):
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Project xmlns="urn:QDA-XML:project:1.0" name="BadExt">'
        '<CodeBook><Codes><Code guid="c1" name="Theme"/></Codes></CodeBook>'
        "<Sources><TextSource guid=\"s1\" name=\"Doc\">"
        "<PlainTextContent>alpha beta</PlainTextContent>"
        "</TextSource></Sources></Project>"
    )
    ext = {"version": 1, "references": [{
        "source_guid": "s1", "code_guid": "c1",
        "ref_type": "coding", "start_x": [1], "length_x": 4,
    }]}
    archive = tmp_path / "bad-elements.qdpx"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("project.qde", xml)
        zf.writestr("qualix-extension.json", json.dumps(ext))
    dst = Project.create(tmp_path / "bad-ext-dst.qlx", "Bad Ext")
    try:
        with pytest.raises(ValueError, match="invalid extension reference coordinate"):
            qdpx.import_qdpx(dst, archive)
        assert sources.list_sources(dst) == []
    finally:
        dst.close()


def test_merge_guid_identity_beats_same_name_local_source(tmp_path):
    guid = "44444444-4444-4444-8444-444444444444"
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Project xmlns="urn:QDA-XML:project:1.0" name="Identity">'
        '<CodeBook><Codes><Code guid="code-1" name="Theme"/></Codes></CodeBook>'
        "<Sources>"
        f'<TextSource guid="{guid}" name="Doc">'
        "<PlainTextContent>alpha beta</PlainTextContent>"
        '<PlainTextSelection guid="sel-1" name="" startPosition="0" endPosition="5">'
        '<Coding guid="cod-1"><CodeRef targetGUID="code-1"/></Coding>'
        "</PlainTextSelection>"
        "</TextSource></Sources></Project>"
    )
    archive = tmp_path / "identity.qdpx"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("project.qde", xml)
    p = Project.create(tmp_path / "identity.qlx", "Identity")
    try:
        first = qdpx.import_qdpx(p, archive)
        assert first["sources"] == 1
        guid_source = p.query_one(
            "SELECT item_id FROM sources WHERE item_id = ?", (guid,))["item_id"]
        refs_before = p.query(
            "SELECT id, source_id FROM coding_references ORDER BY id")
        # A different local source shares the same name as the GUID source.
        same_name = sources.add_text(p, "Doc", "alpha beta")
        again = qdpx.import_qdpx(p, archive, merge=True, duplicate_policy="skip")
        assert again["sources"] == 0
        assert again["coding_references"] == 0
        refs_after = p.query(
            "SELECT id, source_id FROM coding_references ORDER BY id")
        assert [(r["id"], r["source_id"]) for r in refs_after] == \
            [(r["id"], r["source_id"]) for r in refs_before]
        assert all(r["source_id"] == guid_source for r in refs_after)
        assert same_name["item_id"] != guid_source
    finally:
        p.close()


def test_qdpx_asset_path_does_not_cross_folders(tmp_path):
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Project xmlns="urn:QDA-XML:project:1.0" name="Asset">'
        '<Sources><AudioSource guid="a1" name="Audio" path="a/missing.mp3">'
        "<Transcript><PlainTextContent>hello</PlainTextContent></Transcript>"
        "</AudioSource></Sources></Project>"
    )
    archive = tmp_path / "asset.qdpx"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("project.qde", xml)
        zf.writestr("b/missing.mp3", b"WRONG-AUDIO")
    dst = Project.create(tmp_path / "asset.qlx", "Asset")
    try:
        counts = qdpx.import_qdpx(dst, archive)
        assert counts["sources"] == 1
        assert any(x["entity"] == "asset:missing" for x in counts["losses"])
        src_id = sources.list_sources(dst)[0]["item_id"]
        assert sources.get_content(dst, src_id) is None
    finally:
        dst.close()


def test_masked_qdpx_structural_case_tokens_are_unique(tmp_path):
    p = Project.create(tmp_path / "case-tokens.qlx", "Case Tokens")
    try:
        cases.create_case(p, "X")
        cases.create_case(p, "Jane")
        cases.create_case(p, "Jane")
        out = tmp_path / "masked.qdpx"
        qdpx.export_qdpx(p, out, redaction="masked")
        with zipfile.ZipFile(out) as zf:
            qde = zf.read("project.qde").decode("utf-8")
        import re as _re
        names = _re.findall(r'<Case[^>]*name="([^"]+)"', qde)
        assert len(names) == 3
        assert set(names) == {"CASE-01", "CASE-02", "CASE-03"}
        assert "Jane" not in qde
    finally:
        p.close()


def test_merge_skip_dedupes_extension_only_references(tmp_path):
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Project xmlns="urn:QDA-XML:project:1.0" name="Ext">'
        "<CodeBook><Codes>"
        '<Code guid="c1" name="Theme"/>'
        "</Codes></CodeBook>"
        "<Sources>"
        '<TextSource guid="s1" name="Doc">'
        "<PlainTextContent>Hello world</PlainTextContent>"
        "</TextSource>"
        "</Sources></Project>"
    )
    extension = {
        "version": 1,
        "references": [{
            "source_guid": "s1", "code_guid": "c1",
            "ref_type": "entire", "start_x": 0, "length_x": 0,
            "start_y": 0,
        }],
    }
    archive = tmp_path / "ext.qdpx"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("project.qde", xml)
        zf.writestr("qualix-extension.json", json.dumps(extension))
    dst = Project.create(tmp_path / "ext-dst.qlx", "Destination")
    try:
        first = qdpx.import_qdpx(dst, archive)
        assert first["coding_references"] == 1
        total_before = dst.scalar("SELECT COUNT(*) FROM coding_references")
        again = qdpx.import_qdpx(dst, archive, merge=True, duplicate_policy="skip")
        assert again["coding_references"] == 0
        assert again["skipped"]["coding_references"] == 1
        assert dst.scalar("SELECT COUNT(*) FROM coding_references") == total_before
    finally:
        dst.close()


def test_foreign_guid_source_cannot_be_resurrected_after_withdrawal(tmp_path):
    from qualix.services import privacy
    guid = "22222222-2222-4222-8222-222222222222"
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Project xmlns="urn:QDA-XML:project:1.0" name="Foreign">'
        f'<Sources><TextSource guid="{guid}" name="Interview">'
        "<PlainTextContent>Foreign private text</PlainTextContent>"
        "</TextSource></Sources></Project>"
    )
    archive = tmp_path / "foreign.qdpx"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("project.qde", xml)
    p = Project.create(tmp_path / "foreign.qlx", "Foreign")
    try:
        first = qdpx.import_qdpx(p, archive)
        assert first["sources"] == 1
        src_id = sources.list_sources(p)[0]["item_id"]
        assert src_id == guid  # external GUID preserved as stable local id
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Jane",
            purposes=["analysis"], source_ids=[src_id])
        privacy.withdraw_consent(p, consent["id"])
        assert sources.list_sources(p) == []
        again = qdpx.import_qdpx(p, archive)
        assert again["sources"] == 0
        assert sources.list_sources(p) == []
        assert any(x["entity"] == "source:withdrawn_guid"
                   for x in again["losses"])
    finally:
        p.close()


def test_withdrawn_source_guid_cannot_be_reimported(tmp_path):
    from qualix.services import privacy
    p = Project.create(tmp_path / "withdraw.qlx", "Withdraw")
    try:
        src = sources.add_text(p, "Interview", "Private transcript")
        archive = tmp_path / "withdraw.qdpx"
        qdpx.export_qdpx(p, archive)
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Jane Doe",
            purposes=["analysis"], source_ids=[src["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        assert sources.list_sources(p) == []
        # Even when no live content remains and merge is not requested, the
        # tombstoned source GUID cannot be resurrected from an old archive.
        again = qdpx.import_qdpx(p, archive)
        assert again["sources"] == 0
        assert sources.list_sources(p) == []
        assert any(item["entity"] == "source:withdrawn_guid"
                   for item in again["losses"])
    finally:
        p.close()


def test_merge_skip_rejects_same_name_different_source_content(tmp_path):
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Project xmlns="urn:QDA-XML:project:1.0" name="Conflict">'
        "<Sources>"
        '<TextSource guid="s1" name="Interview">'
        "<PlainTextContent>Incoming text</PlainTextContent>"
        "</TextSource></Sources></Project>"
    )
    archive = tmp_path / "conflict.qdpx"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("project.qde", xml)
    dst = Project.create(tmp_path / "conflict.qlx", "Existing")
    try:
        sources.add_text(dst, "Interview", "Local text is different")
        with pytest.raises(ValueError, match="merge conflict.*different content"):
            qdpx.import_qdpx(dst, archive, merge=True, duplicate_policy="skip")
        # rename policy keeps both instead of conflating them.
        renamed = qdpx.import_qdpx(dst, archive, merge=True,
                                   duplicate_policy="rename")
        assert renamed["sources"] == 1
        names = sorted(s["name"] for s in sources.list_sources(dst))
        assert names == ["Interview", "Interview (imported 2)"]
    finally:
        dst.close()


def test_merge_retains_distinct_coders_on_identical_spans(tmp_path):
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Project xmlns="urn:QDA-XML:project:1.0" name="Coders">'
        '<Users><User guid="u1" name="Alice"/><User guid="u2" name="Bob"/></Users>'
        '<CodeBook><Codes><Code guid="c1" name="Theme"/></Codes></CodeBook>'
        "<Sources>"
        '<TextSource guid="s1" name="Doc">'
        "<PlainTextContent>alpha beta</PlainTextContent>"
        "</TextSource></Sources></Project>"
    )
    extension = {
        "version": 1,
        "references": [
            {"source_guid": "s1", "code_guid": "c1", "ref_type": "coding",
             "start_x": 0, "length_x": 5, "created_by": "u1"},
            {"source_guid": "s1", "code_guid": "c1", "ref_type": "coding",
             "start_x": 0, "length_x": 5, "created_by": "u2"},
        ],
    }
    archive = tmp_path / "coders.qdpx"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("project.qde", xml)
        zf.writestr("qualix-extension.json", json.dumps(extension))
    dst = Project.create(tmp_path / "coders.qlx", "Coders")
    try:
        first = qdpx.import_qdpx(dst, archive)
        assert first["coding_references"] == 2
        assert dst.scalar("SELECT COUNT(*) FROM coding_references") == 2
        again = qdpx.import_qdpx(dst, archive, merge=True,
                                 duplicate_policy="skip")
        assert again["coding_references"] == 0
        assert again["skipped"]["coding_references"] == 2
        assert dst.scalar("SELECT COUNT(*) FROM coding_references") == 2
    finally:
        dst.close()


def test_validate_detects_corrupt_secondary_member(tmp_path):
    good = tmp_path / "good.qdpx"
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Project xmlns="urn:QDA-XML:project:1.0" name="CRC"/>'
    )
    with zipfile.ZipFile(good, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("project.qde", xml)
        zf.writestr("extra.bin", b"HELLO-CRC-DATA")
    data = bytearray(good.read_bytes())
    pos = data.find(b"HELLO-CRC-DATA")
    assert pos >= 0
    data[pos] = ord("X")
    bad = tmp_path / "bad-member.qdpx"
    bad.write_bytes(bytes(data))
    with pytest.raises(ValueError, match="could not read QDPX archive|not a valid QDPX"):
        qdpx.validate_qdpx(bad)


def test_duplicate_policy_is_validated(tmp_path):
    archive = _sample_qdpx(tmp_path)
    dst = Project.create(tmp_path / "dst.qlx", "Destination")
    try:
        with pytest.raises(ValueError, match="duplicate_policy"):
            qdpx.import_qdpx(dst, archive, merge=True, duplicate_policy="replace")
    finally:
        dst.close()


def test_validate_rejects_missing_qde_and_corrupt_zip(tmp_path):
    no_qde = tmp_path / "no-qde.qdpx"
    with zipfile.ZipFile(no_qde, "w") as zf:
        zf.writestr("readme.txt", "hello")
    with pytest.raises(ValueError, match="no .qde"):
        qdpx.validate_qdpx(no_qde)

    bad_zip = tmp_path / "bad.qdpx"
    bad_zip.write_bytes(b"not a zip")
    with pytest.raises(ValueError, match="not a valid QDPX archive"):
        qdpx.validate_qdpx(bad_zip)

    bad_xml = tmp_path / "bad-xml.qdpx"
    with zipfile.ZipFile(bad_xml, "w") as zf:
        zf.writestr("project.qde", "<Project><unclosed>")
    with pytest.raises(ValueError, match="not valid XML"):
        qdpx.validate_qdpx(bad_xml)

    wrong_root = tmp_path / "wrong-root.qdpx"
    with zipfile.ZipFile(wrong_root, "w") as zf:
        zf.writestr("project.qde", "<NotAProject/>")
    with pytest.raises(ValueError, match="root element is not Project"):
        qdpx.validate_qdpx(wrong_root)

    missing_member = tmp_path / "missing-member.qdpx"
    with zipfile.ZipFile(missing_member, "w") as zf:
        zf.writestr(
            "project.qde",
            '<Project xmlns="urn:QDA-XML:project:1.0">'
            '<Sources><TextSource guid="s" name="Doc" plainTextPath="Sources/missing.txt">'
            "</TextSource></Sources></Project>")
    with pytest.raises(ValueError, match="referenced text member is missing"):
        qdpx.validate_qdpx(missing_member)

    # A same-basename member in a different folder must not satisfy an
    # internal path reference.
    wrong_folder = tmp_path / "wrong-folder.qdpx"
    with zipfile.ZipFile(wrong_folder, "w") as zf:
        zf.writestr(
            "project.qde",
            '<Project xmlns="urn:QDA-XML:project:1.0">'
            '<Sources><TextSource guid="s" name="Doc" '
            'plainTextPath="internal://a/missing.txt"/>'
            "</Sources></Project>")
        zf.writestr("b/missing.txt", "wrong text")
    with pytest.raises(ValueError, match="referenced text member is missing"):
        qdpx.validate_qdpx(wrong_folder)


def test_cli_bad_qdpx_fails_cleanly_without_orphan_project(tmp_path):
    bad = tmp_path / "bad.qdpx"
    bad.write_bytes(b"not a zip")
    project_path = tmp_path / "new.qlx"
    runner = CliRunner()
    result = runner.invoke(
        cli_app,
        ["--project", str(project_path), "--json", "import-qdpx", str(bad)],
        catch_exceptions=False,
    )
    assert result.exit_code == 1
    assert "not a valid QDPX archive" in result.output
    assert "Traceback" not in result.output
    assert not project_path.exists()
    assert not (tmp_path / "new.qlx-wal").exists()


def test_cli_requires_merge_flag_for_non_empty_project(tmp_path):
    archive = _sample_qdpx(tmp_path)
    project_path = tmp_path / "cli.qlx"
    p = Project.create(project_path, "CLI")
    try:
        coding.create_code(p, "Existing")
    finally:
        p.close()
    runner = CliRunner()
    refused = runner.invoke(
        cli_app,
        ["--project", str(project_path), "--json", "import-qdpx", str(archive)],
        catch_exceptions=False,
    )
    assert refused.exit_code == 1
    assert "not empty" in refused.output
    merged = runner.invoke(
        cli_app,
        ["--project", str(project_path), "--json", "import-qdpx", str(archive),
         "--merge"],
        catch_exceptions=False,
    )
    assert merged.exit_code == 0, merged.output
    payload = json.loads(merged.output)
    assert payload["codes"] == 1 and payload["sources"] == 1
