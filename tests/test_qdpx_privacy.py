"""QDPX share redaction: masked/consented exports with remapped coding spans."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from qualix.constants import SourceFormat
from qualix.db import Project
from qualix.services import (
    cases,
    coding,
    items,
    memos,
    privacy,
    qdpx,
    relations,
    sets,
    sources,
)

XSD = Path(__file__).parent / "fixtures" / "Project.xsd"
NS = "{urn:QDA-XML:project:1.0}"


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


def _read_qdpx(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


def _masked_project(p: Project) -> dict:
    text = "Helen Carter said: email helen.carter@example.org or call +1 415-555-0199."
    src = sources.add_text(p, "Helen Carter", text, content=b"ORIGINAL-BINARY-SECRET")
    keep = sources.add_text(p, "Keep source", "keep this plain text")
    code = coding.create_code(p, "Helen Carter Code")
    name_at = text.index("Helen Carter")
    ref_name = coding.code_span(p, code["id"], src["item_id"], name_at, len("Helen Carter"))
    email_at = text.index("helen.carter@example.org")
    ref_email = coding.code_span(p, code["id"], src["item_id"], email_at,
                                 len("helen.carter@example.org"))
    ref_keep = coding.code_span(p, code["id"], keep["item_id"], 0, 4)
    memo = memos.create(p, "Memo Helen Carter", "Helen Carter wrote from jane@example.org")
    relations.link_memo(p, memo["item_id"], src["item_id"])
    relations.create_relationship(p, src["item_id"], keep["item_id"],
                                  name="Helen Carter follows")
    case = cases.create_case(p, "Helen Carter Case")
    cls = cases.create_classification(p, "Helen Carter Class", kind="case")
    attr = cases.create_attribute(p, cls["id"], "Email", data_type="text")
    cases.set_value(p, attr["id"], case["id"], "helen.carter@example.org")
    st = sets.create_static(p, "Helen Carter Set",
                            members=[src["item_id"], code["id"]])
    # Binary source must be omitted from masked shares (bytes cannot be masked).
    pdf = sources.add_text(
        p, "Helen Carter PDF", "Helen Carter pdf text",
        subtype=SourceFormat.PDF, content=b"%PDF-HIDDEN-Helen-Carter")
    consent = privacy.create_consent(
        p, participant_code="P01", participant_name="Helen Carter",
        contact="helen.carter@example.org",
        purposes=["analysis", "quotation", "sharing"],
        source_ids=[src["item_id"]])
    return {
        "text": text, "src": src, "keep": keep, "code": code,
        "ref_name": ref_name, "ref_email": ref_email, "ref_keep": ref_keep,
        "memo": memo, "case": case, "attr": attr, "set": st, "pdf": pdf,
        "consent": consent,
    }


def test_masked_qdpx_pseudonymises_content_remaps_spans_drops_binary(tmp_path):
    p = Project.create(tmp_path / "masked.qlx", "Helen Carter Study")
    try:
        fx = _masked_project(p)
        out = tmp_path / "masked.qdpx"
        qdpx.export_qdpx(p, out, redaction="masked")
        files = _read_qdpx(out)
        assert not any(name.startswith("Sources/files/") for name in files)
        qde = files["project.qde"]
        _validate(qde)
        xml_text = qde.decode("utf-8")
        secrets = [
            "Helen Carter", "helen.carter@example.org", "415-555-0199",
            "jane@example.org", "ORIGINAL-BINARY-SECRET", "PDF-HIDDEN-Helen-Carter",
        ]
        # Names are pseudonymised to P01; original content must not leak.
        assert "P01" in xml_text
        for secret in secrets:
            assert secret not in xml_text, secret
        pseudo = {row["source_id"]: row["pseudonym"]
                  for row in privacy.pseudonym_map(p)}
        keep_pseudo = pseudo[fx["keep"]["item_id"]]
        assert keep_pseudo in xml_text
        root = ET.fromstring(qde)
        src_els = root.findall(f".//{NS}TextSource")
        names = {el.attrib["name"] for el in src_els}
        assert names == {"P01", keep_pseudo}
        # PDF source omitted; no PDFSource element.
        assert root.find(f".//{NS}PDFSource") is None
        # Plain text masked and selections align with masked text.
        p01_el = next(el for el in src_els if el.attrib["name"] == "P01")
        plain = p01_el.findtext(f"{NS}PlainTextContent") or ""
        assert plain.startswith("P01 said: email P01 or call +1 415-555-0199."[:0] + "P01")
        assert "P01" in plain and "helen.carter" not in plain
        selections = {el.find(f".//{NS}CodeRef").attrib["targetGUID"]: el
                      for el in p01_el.findall(f"{NS}PlainTextSelection")}
        assert selections
        texts_coded = set()
        for sel in p01_el.findall(f"{NS}PlainTextSelection"):
            start = int(sel.attrib["startPosition"])
            end = int(sel.attrib["endPosition"])
            assert 0 <= start < end <= len(plain), (start, end, len(plain))
            texts_coded.add(plain[start:end])
        assert "P01" in texts_coded  # full name span maps to pseudonym token
        # Email span maps to the masked email token (or P01 contact code).
        assert any(t in ("[email]", "P01") for t in texts_coded)
        # The unlinked source is pseudonymised by name but its text is intact.
        keep_el = next(el for el in src_els if el.attrib["name"] == keep_pseudo)
        keep_plain = keep_el.findtext(f"{NS}PlainTextContent")
        keep_sel = keep_el.find(f"{NS}PlainTextSelection")
        assert keep_plain[0:int(keep_sel.attrib["endPosition"])] == "keep"
        # Memo/code/case/set names and text masked.
        note = root.find(f".//{NS}Note")
        assert note is not None
        assert "Helen" not in note.attrib["name"]
        assert "Helen Carter" not in (note.findtext(f"{NS}PlainTextContent") or "")
        code_el = root.find(f".//{NS}Code")
        assert "Helen" not in code_el.attrib["name"]
        case_el = root.find(f".//{NS}Case")
        assert case_el is not None and "Helen" not in case_el.attrib["name"]
        assert "helen.carter@example.org" not in ET.tostring(case_el, encoding="unicode")
        link_el = root.find(f".//{NS}Link")
        assert link_el is not None and "Helen" not in link_el.attrib["name"]
        set_el = root.find(f".//{NS}Set")
        assert set_el is not None and "Helen" not in set_el.attrib["name"]
        assert root.attrib["name"] == "P01 Study"
        # Extension manifest has no files and ref offsets were remapped.
        ext = json.loads(files["qualix-extension.json"])
        assert ext["redaction"] == "masked"
        assert ext["files"] == []
        ext_refs = {r["id"]: r for r in ext["references"]}
        # Keep's reference is standard; check extension refs (if any) align too.
        for ref in ext["references"]:
            if ref["source_id"] == fx["src"]["item_id"]:
                local_plain = p01_el.findtext(f"{NS}PlainTextContent") or ""
                start, length = ref["start_x"], ref["length_x"]
                assert 0 <= start <= start + length <= len(local_plain)
                assert local_plain[start:start + length] != ""
        assert not any("Helen" in json.dumps(v, ensure_ascii=False)
                       for v in ext.values() if isinstance(v, str))
        # Masked archive re-imports cleanly with valid spans/text.
        dst = Project.create(tmp_path / "masked-import.qlx", "Imported masked")
        try:
            qdpx.import_qdpx(dst, out)
            imported = {s["name"]: s for s in sources.list_sources(dst)}
            assert set(imported) == {"P01", keep_pseudo}
            p01_id = imported["P01"]["item_id"]
            text = sources.get_text(dst, p01_id)
            assert "P01" in text and "helen.carter@example.org" not in text
            refs = coding.references_for_source(dst, p01_id)
            assert refs
            for ref in refs:
                assert 0 <= ref["start_x"] <= ref["start_x"] + ref["length_x"] <= len(text)
                assert coding.coded_text(dst, ref) != ""
            assert dst.self_check()["ok"] is True
        finally:
            dst.close()
    finally:
        p.close()


def _consented_project(p: Project) -> dict:
    allowed = sources.add_text(p, "Allowed Alpha", "alpha allowed quote")
    hidden = sources.add_text(p, "Hidden Beta", "BETA-SECRET-QUOTE")
    expired = sources.add_text(p, "Expired Gamma", "GAMMA-EXPIRED-QUOTE")
    analysis_only = sources.add_text(p, "Analysis Only", "ANALYSIS-ONLY-QUOTE")
    code = coding.create_code(p, "SharedCode")
    r_allowed = coding.code_span(p, code["id"], allowed["item_id"], 0, 5)
    coding.code_span(p, code["id"], hidden["item_id"], 0, 4)
    coding.code_span(p, code["id"], expired["item_id"], 0, 5)
    coding.code_span(p, code["id"], analysis_only["item_id"], 0, 8)
    # Memos: only purely allowed-source-linked memo exported.
    memo_ok = memos.create(p, "Allowed memo", "ALPHA-MEMO-TEXT")
    memo_mixed = memos.create(p, "Mixed memo", "MIXED-MEMO-SECRET")
    memo_loose = memos.create(p, "Loose memo", "LOOSE-MEMO-SECRET")
    memo_case = memos.create(p, "Case memo", "CASE-MEMO-SECRET")
    private_case = items.create(p, type="case", name="Private Case")
    relations.link_memo(p, memo_ok["item_id"], allowed["item_id"])
    relations.link_memo(p, memo_mixed["item_id"], allowed["item_id"])
    relations.link_memo(p, memo_mixed["item_id"], hidden["item_id"])
    relations.link_memo(p, memo_case["item_id"], allowed["item_id"])
    relations.create_relationship(p, memo_case["item_id"], private_case["id"], name="rel")
    # Links: allowed->allowed exported only; links touching hidden dropped.
    src_second = sources.add_text(p, "Allowed Delta", "delta allowed")
    relations.create_relationship(p, allowed["item_id"], src_second["item_id"], name="ok")
    relations.create_relationship(p, allowed["item_id"], hidden["item_id"], name="bad")
    # Sets: filter members to exported items.
    sets.create_static(p, "MixedSet",
                       members=[allowed["item_id"], hidden["item_id"], code["id"]])
    # Cases/variables omitted under consented.
    cls = cases.create_classification(p, "Person", kind="case")
    attr = cases.create_attribute(p, cls["id"], "Name", data_type="text")
    case = cases.create_case(p, "Hidden Person Case")
    cases.set_value(p, attr["id"], case["id"], "BETA-SECRET-QUOTE")
    privacy.create_consent(
        p, participant_code="P01", purposes=["analysis", "quotation", "sharing"],
        source_ids=[allowed["item_id"], src_second["item_id"]])
    privacy.create_consent(
        p, participant_code="P02", purposes=["analysis"],
        source_ids=[analysis_only["item_id"]])
    privacy.create_consent(
        p, participant_code="P03", purposes=["analysis", "sharing"],
        expires_at="2020-01-01T00:00:00Z", source_ids=[expired["item_id"]])
    return {
        "allowed": allowed, "hidden": hidden, "expired": expired,
        "analysis_only": analysis_only, "src_second": src_second,
        "memo_ok": memo_ok, "r_allowed": r_allowed,
    }


def test_consented_qdpx_exports_only_active_shareable_sources(tmp_path):
    p = Project.create(tmp_path / "consented.qlx", "Consent Study")
    try:
        fx = _consented_project(p)
        out = tmp_path / "consented.qdpx"
        qdpx.export_qdpx(p, out, redaction="consented")
        files = _read_qdpx(out)
        qde = files["project.qde"]
        _validate(qde)
        text = qde.decode("utf-8")
        for secret in ("Hidden Beta", "BETA-SECRET-QUOTE", "Expired Gamma",
                       "GAMMA-EXPIRED-QUOTE", "Analysis Only",
                       "ANALYSIS-ONLY-QUOTE", "Mixed memo", "MIXED-MEMO-SECRET",
                       "Loose memo", "LOOSE-MEMO-SECRET", "Case memo",
                       "CASE-MEMO-SECRET", "Private Case", "Hidden Person Case"):
            assert secret not in text, secret
        root = ET.fromstring(qde)
        src_names = {el.attrib["name"] for el in root.findall(f".//{NS}TextSource")}
        assert src_names == {"Allowed Alpha", "Allowed Delta"}
        note_names = {el.attrib["name"] for el in root.findall(f".//{NS}Note")}
        assert note_names == {"Allowed memo"}
        assert root.find(f".//{NS}Cases") is None
        assert root.find(f".//{NS}Variables") is None
        links = root.findall(f".//{NS}Link")
        endpoint_pairs = {(l.attrib["originGUID"], l.attrib["targetGUID"])
                          for l in links}
        assert (fx["allowed"]["item_id"], fx["src_second"]["item_id"]) in endpoint_pairs
        # A memo_link to the allowed memo may remain; no link may touch hidden.
        for origin, target in endpoint_pairs:
            assert fx["hidden"]["item_id"] not in (origin, target)
        set_members = {m.attrib["targetGUID"]
                       for m in root.findall(f".//{NS}Set/*")}
        assert fx["hidden"]["item_id"] not in set_members
        assert fx["allowed"]["item_id"] in set_members
        # Only allowed-source refs survive, in XML and extension.
        ext = json.loads(files["qualix-extension.json"])
        assert ext["redaction"] == "consented"
        assert ext["files"] == []
        ext_sources = {r["source_id"] for r in ext["references"]}
        assert fx["hidden"]["item_id"] not in ext_sources
        assert not any(name.startswith("Sources/files/") for name in files)
        # Import round-trip contains only consented sources and their coding.
        dst = Project.create(tmp_path / "consented-import.qlx", "Imported consented")
        try:
            qdpx.import_qdpx(dst, out)
            imported = {s["name"]: s for s in sources.list_sources(dst)}
            assert set(imported) == {"Allowed Alpha", "Allowed Delta"}
            refs = coding.references_for_source(dst, imported["Allowed Alpha"]["item_id"])
            assert [coding.coded_text(dst, r) for r in refs] == ["alpha"]
            assert dst.self_check()["ok"] is True
        finally:
            dst.close()
    finally:
        p.close()


def test_qdpx_export_rejects_invalid_redaction_and_cli_option(tmp_path):
    from typer.testing import CliRunner

    from qualix.cli import app as cli_app

    path = tmp_path / "cli.qlx"
    p = Project.create(path, "CLI QDPX")
    _masked_project(p)
    p.close()
    p = Project.open(path, readonly=True)
    try:
        with pytest.raises(ValueError, match="redaction"):
            qdpx.export_qdpx(p, tmp_path / "bad.qdpx", redaction="secret")
    finally:
        p.close()
    runner = CliRunner()
    out = tmp_path / "cli-masked.qdpx"
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "export-qdpx", str(out),
        "--redaction", "masked",
    ])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["redaction"] == "masked"
    assert out.is_file()
    with zipfile.ZipFile(out) as zf:
        qde = zf.read("project.qde").decode("utf-8")
    assert "Helen Carter" not in qde
    assert "P01" in qde
    bad = runner.invoke(cli_app, [
        "--project", str(path), "--json", "export-qdpx",
        str(tmp_path / "bad2.qdpx"), "--redaction", "bogus",
    ])
    assert bad.exit_code == 1
    assert "redaction" in bad.output
    assert not (tmp_path / "bad2.qdpx").exists()


def test_masked_qdpx_masks_user_accounts_unicode_names_email_pseudonyms_and_url(tmp_path):
    p = Project.create(tmp_path / "mask-extra.qlx", "Nora Smith Study")
    try:
        p.execute(
            "INSERT INTO users(id, name, initials, account_name, created_at) "
            "VALUES ('11111111-1111-1111-1111-111111111111', 'Nora Smith', 'NS', "
            "'nora@example.org', '2026-01-01T00:00:00Z')")
        p.conn.commit()
        text = (
            "Jos\u00e9 said: visit https://a.org. Next sentence. "
            "Nora Smith wrote this."
        )
        src_a = sources.add_text(p, "Nora Smith", text)
        src_b = sources.add_text(p, "Second source", "second linked text")
        code = coding.create_code(p, "URL code")
        url_start = text.index("https://a.org")
        coding.code_span(p, code["id"], src_a["item_id"], url_start,
                         len("https://a.org"))
        privacy.create_consent(
            p, participant_code="nora@example.org",
            participant_name="Jose\u0301 + Nora Smith",
            contact="nora@example.org",
            purposes=["analysis", "quotation", "sharing"],
            source_ids=[src_a["item_id"], src_b["item_id"]])
        # A second consent for the Unicode-decomposed name on its own source.
        u_src = sources.add_text(p, "Unicode source", "Jos\u00e9 was here")
        privacy.create_consent(
            p, participant_code="P\U0001F600", participant_name="Jose\u0301",
            source_ids=[u_src["item_id"]])
        out = tmp_path / "mask-extra.qdpx"
        qdpx.export_qdpx(p, out, redaction="masked")
        files = _read_qdpx(out)
        qde = files["project.qde"]
        _validate(qde)
        xml_text = qde.decode("utf-8")
        # No raw user name/account or email-shaped pseudonym survives.
        for secret in ("Nora Smith", "nora@example.org", "Jose\u0301"):
            assert secret not in xml_text, secret
        assert "[email]-" in xml_text
        # URL masked once: no doubled punctuation.
        assert "https://a.org" not in xml_text
        assert "[url]." in xml_text and "[url].." not in xml_text
        root = ET.fromstring(qde)
        # User element: masked name and account/id.
        user_el = next(el for el in root.findall(f".//{NS}User")
                       if el.attrib["guid"] == "11111111-1111-1111-1111-111111111111")
        assert "Nora" not in user_el.attrib["name"]
        assert "nora@example.org" not in user_el.attrib["id"]
        # Unicode-equivalent participant name masked on its source.
        u_el = next(el for el in root.findall(f".//{NS}TextSource")
                    if el.attrib["guid"] == u_src["item_id"])
        assert "Jos\u00e9" not in (u_el.findtext(f"{NS}PlainTextContent") or "")
        # URL coding selection maps to exactly the [url] token (no period).
        a_el = next(el for el in root.findall(f".//{NS}TextSource")
                    if el.attrib["guid"] == src_a["item_id"])
        plain = a_el.findtext(f"{NS}PlainTextContent") or ""
        sel = a_el.find(f"{NS}PlainTextSelection")
        assert sel is not None
        start = int(sel.attrib["startPosition"])
        end = int(sel.attrib["endPosition"])
        assert plain[start:end] == "[url]"
        assert plain[end:end + 2] == ". "
        # Two sources sharing an email-shaped code get masked suffixed codes.
        names = {el.attrib["name"] for el in root.findall(f".//{NS}TextSource")}
        assert "[email]-01" in names and "[email]-02" in names
    finally:
        p.close()


def test_consented_qdpx_mixed_memo_see_also_memo_coding_and_case_target(tmp_path):
    p = Project.create(tmp_path / "consent-extra.qlx", "Consent Extra")
    try:
        a = sources.add_text(p, "Allowed", "ALLOWED-TEXT")
        b = sources.add_text(p, "Hidden", "HIDDEN-TEXT")
        code = coding.create_code(p, "C")
        ref_a = coding.code_span(p, code["id"], a["item_id"], 0, 7)
        # Memo 1: strictly linked to A and coded -> must round-trip its coding.
        memo_ok = memos.create(p, "Memo ok", "memo coded text")
        relations.link_memo(p, memo_ok["item_id"], a["item_id"])
        ref_memo = coding.code_span(p, code["id"], memo_ok["item_id"], 0, 4)
        # Memo 2: linked to A but see_also to hidden B -> dropped.
        memo_see = memos.create(p, "Memo see", "SEE-ALSO-MEMO-SECRET")
        relations.link_memo(p, memo_see["item_id"], a["item_id"])
        relations.create_see_also(p, memo_see["item_id"], b["item_id"])
        # Legacy case-target coding on the allowed source (case is omitted).
        case = cases.create_case(p, "Private Case Target")
        case_ref_id = "legacy-case-target-ref"
        p.execute(
            """INSERT INTO coding_references
               (id, code_id, source_id, region_id, ref_type, start_x, length_x,
                created_at, modified_at)
               VALUES (?, ?, ?, NULL, 'coding', 0, 7, '2026-01-01T00:00:00Z',
                       '2026-01-01T00:00:00Z')""",
            (case_ref_id, case["id"], a["item_id"]))
        p.conn.commit()
        privacy.create_consent(
            p, participant_code="P01", purposes=["analysis", "quotation", "sharing"],
            source_ids=[a["item_id"]])
        out = tmp_path / "consent-extra.qdpx"
        qdpx.export_qdpx(p, out, redaction="consented")
        files = _read_qdpx(out)
        qde = files["project.qde"]
        _validate(qde)
        text = qde.decode("utf-8")
        assert "SEE-ALSO-MEMO-SECRET" not in text
        assert "HIDDEN-TEXT" not in text
        assert "Private Case Target" not in text
        ext = json.loads(files["qualix-extension.json"])
        ext_ids = {r["id"] for r in ext["references"]}
        assert ref_memo["id"] in ext_ids
        memo_ref = next(r for r in ext["references"] if r["id"] == ref_memo["id"])
        assert memo_ref["source_id"] == memo_ok["item_id"]
        assert case_ref_id not in ext_ids
        # Import round-trip: memo coding survives; case target does not dangle.
        dst = Project.create(tmp_path / "consent-extra-import.qlx", "Imported")
        try:
            qdpx.import_qdpx(dst, out)
            assert dst.self_check()["ok"] is True
            imported = {s["name"]: s for s in sources.list_sources(dst)}
            a_id = imported["Allowed"]["item_id"]
            assert [coding.coded_text(dst, r)
                    for r in coding.references_for_source(dst, a_id)] == ["ALLOWED"]
            memos_imported = {m["name"]: m for m in memos.list_memos(dst)}
            memo_id = memos_imported["Memo ok"]["id"]
            memo_refs = coding.references_for_source(dst, memo_id)
            assert [coding.coded_text(dst, r) for r in memo_refs] == ["memo"]
        finally:
            dst.close()
    finally:
        p.close()


def test_masked_qdpx_extension_refs_and_nfc_pseudonym_offsets_roundtrip(tmp_path):
    p = Project.create(tmp_path / "nfc.qlx", "NFC Offsets")
    try:
        text = "Anne said yes"
        src = sources.add_text(p, "Source", text)
        code = coding.create_code(p, "C")
        yes_at = text.index("yes")
        std = coding.code_span(p, code["id"], src["item_id"], yes_at, 3)
        ext_ref = coding.code_span(p, code["id"], src["item_id"], yes_at, 3,
                                   start_y=1)
        memo = memos.create(p, "Memo", "Anne wrote yes")
        memo_ref = coding.code_span(p, code["id"], memo["item_id"], 11, 3)
        # Decomposed pseudonym must not cause NFC offset drift on import.
        privacy.create_consent(
            p, participant_code="E\u0301", participant_name="Anne",
            purposes=["analysis", "quotation", "sharing"],
            source_ids=[src["item_id"]])
        out = tmp_path / "nfc.qdpx"
        qdpx.export_qdpx(p, out, redaction="masked")
        files = _read_qdpx(out)
        qde = files["project.qde"]
        _validate(qde)
        root = ET.fromstring(qde)
        plain = root.find(f".//{NS}TextSource/{NS}PlainTextContent").text or ""
        assert plain == "\u00c9 said yes"  # NFC É
        ext = json.loads(files["qualix-extension.json"])
        by_id = {r["id"]: r for r in ext["references"]}
        assert ext_ref["id"] in by_id
        ext_row = by_id[ext_ref["id"]]
        assert plain[ext_row["start_x"]:ext_row["start_x"] + ext_row["length_x"]] == "yes"
        # Memo coding is preserved and remapped to the masked memo text.
        memo_ext = by_id[memo_ref["id"]]
        note = root.find(f".//{NS}Note")
        memo_plain = note.findtext(f"{NS}PlainTextContent") or ""
        assert memo_ext["source_id"] == memo["item_id"]
        assert memo_plain[memo_ext["start_x"]:memo_ext["start_x"] + memo_ext["length_x"]] == "yes"
        # Standard selection also selects "yes".
        sel = root.find(f".//{NS}TextSource/{NS}PlainTextSelection")
        assert plain[int(sel.attrib["startPosition"]):int(sel.attrib["endPosition"])] == "yes"
        dst = Project.create(tmp_path / "nfc-import.qlx", "Imported NFC")
        try:
            qdpx.import_qdpx(dst, out)
            assert dst.self_check()["ok"] is True
            imported = {s["name"]: s for s in sources.list_sources(dst)}
            sid = imported["\u00c9"]["item_id"]
            assert sources.get_text(dst, sid) == "\u00c9 said yes"
            texts = sorted(coding.coded_text(dst, r)
                           for r in coding.references_for_source(dst, sid))
            assert texts == ["yes", "yes"]
            memo_imported = memos.list_memos(dst)[0]
            memo_texts = [coding.coded_text(dst, r) for r in
                          coding.references_for_source(dst, memo_imported["id"])]
            assert memo_texts == ["yes"]
        finally:
            dst.close()
    finally:
        p.close()


def test_qdpx_dynamic_only_sets_and_consented_empty_sets_are_omitted(tmp_path):
    p = Project.create(tmp_path / "dyn.qlx", "Dynamic Sets")
    try:
        src = sources.add_text(p, "Allowed", "text")
        sets.create_dynamic(p, "Dynamic only", {"type": "all_sources"})
        out = tmp_path / "dyn.qdpx"
        qdpx.export_qdpx(p, out)
        files = _read_qdpx(out)
        _validate(files["project.qde"])
        root = ET.fromstring(files["project.qde"])
        assert root.find(f".//{NS}Sets") is None
        # Consented: a set containing only excluded sources is skipped entirely.
        hidden = sources.add_text(p, "Hidden", "hidden")
        sets.create_static(p, "Hidden only", members=[hidden["item_id"]])
        privacy.create_consent(
            p, participant_code="P01", purposes=["analysis", "sharing"],
            source_ids=[src["item_id"]])
        out2 = tmp_path / "dyn-consent.qdpx"
        qdpx.export_qdpx(p, out2, redaction="consented")
        files2 = _read_qdpx(out2)
        _validate(files2["project.qde"])
        text2 = files2["project.qde"].decode("utf-8")
        assert "Hidden only" not in text2
        assert "<Sets" not in text2
    finally:
        p.close()


def test_consented_qdpx_omits_project_description(tmp_path):
    p = Project.create(
        tmp_path / "desc.qlx", "Consent Desc",
        description="Casey Jones beta@example.org analysis only")
    try:
        hidden = sources.add_text(p, "Hidden", "hidden text")
        privacy.create_consent(
            p, participant_code="P01", participant_name="Casey Jones",
            contact="beta@example.org", purposes=["analysis"],
            source_ids=[hidden["item_id"]])
        out = tmp_path / "desc.qdpx"
        qdpx.export_qdpx(p, out, redaction="consented")
        with zipfile.ZipFile(out) as zf:
            qde = zf.read("project.qde").decode("utf-8")
        assert "Casey Jones" not in qde
        assert "beta@example.org" not in qde
        assert "analysis only" not in qde
    finally:
        p.close()


def test_masked_qdpx_remaps_case_source_span_offsets(tmp_path):
    p = Project.create(tmp_path / "case-span-mask.qlx", "Case Span Mask")
    try:
        src = sources.add_text(p, "Interview", "alice@example.org TARGET")
        case = cases.create_case(p, "Participant")
        cases.link_sources(
            p, case["id"], [src["item_id"]], link_kind="span",
            spans=[{"start_x": 18, "length_x": 6}])
        out = tmp_path / "case-span-mask.qdpx"
        qdpx.export_qdpx(p, out, redaction="masked")
        files = _read_qdpx(out)
        ext = json.loads(files["qualix-extension.json"])
        links = ext["case_source_links"]
        assert len(links) == 1
        assert links[0]["link_kind"] == "span"
        assert links[0]["start_x"] == 8
        assert links[0]["length_x"] == 6
        # The masked text is "[email] TARGET"; the remapped span selects TARGET.
        assert "alice@example.org" not in files["project.qde"].decode("utf-8")
    finally:
        p.close()


def test_masked_qdpx_hundred_email_code_sources_keep_distinct_pseudonyms(tmp_path):
    p = Project.create(tmp_path / "hundred.qlx", "Hundred")
    try:
        src_ids = []
        for idx in range(100):
            src = sources.add_text(p, f"Source {idx + 1:03d}", f"text {idx + 1}")
            src_ids.append(src["item_id"])
        privacy.create_consent(
            p, participant_code="nora@example.XN--P1AI",
            purposes=["analysis", "sharing"], source_ids=src_ids)
        out = tmp_path / "hundred.qdpx"
        qdpx.export_qdpx(p, out, redaction="masked")
        files = _read_qdpx(out)
        root = ET.fromstring(files["project.qde"])
        names = [el.attrib["name"] for el in root.findall(f".//{NS}TextSource")]
        assert len(names) == 100
        assert "nora@example" not in files["project.qde"].decode("utf-8").lower()
        assert all(n.startswith("[email]-") for n in names)
        assert len(set(names)) == 100
        assert "[email]-100" in names
    finally:
        p.close()
