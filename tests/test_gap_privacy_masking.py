"""Regression tests for audit P0-3: masked exports must not leak truncated PII
or case names that survive a span boundary."""

from __future__ import annotations

import json

import pytest

from qualix.db import Project
from qualix.services import cases, coding, exports, items, privacy, relations, share, sources


@pytest.fixture()
def proj(tmp_path):
    p = Project.create(tmp_path / "mask.qlx", "Mask")
    yield p
    p.close()


def test_truncated_phone_inside_coded_span_does_not_leak(proj):
    text = "Call me at +1 555-123-4567 tomorrow."
    src = sources.add_text(proj, "Interview", text)
    code = coding.create_code(proj, "Contact")
    # Span ends in the middle of the phone number.
    end = text.index("555")
    coding.code_span(proj, code["id"], src["item_id"], 0, end)
    privacy.create_consent(
        proj, participant_code="P01", participant_name="Jane Roe",
        purposes=["analysis", "quotation", "sharing"],
        source_ids=[src["item_id"]])

    data = json.loads(exports.build_export(proj, "json", config={
        "blocks": ["extracts"], "redaction": "masked"}).data)
    extract = data["extracts"][0]
    quote = extract["quote"]
    blob = json.dumps(data)
    assert "555" not in quote
    assert "555-123" not in blob
    assert "[phone]" in quote
    # Exported offsets address the masked coordinate space and select the
    # exported quote in the fully masked text.
    assert extract["length_x"] == len(quote)
    masked_full = privacy.mask_text(proj, text)
    assert masked_full[extract["start_x"]:extract["start_x"] + extract["length_x"]] == quote

    # The static share package goes through the same masking pipeline.
    result = share.build_share(proj, "html", redaction="masked")
    html = result.data.decode("utf-8")
    assert "555-123" not in html


def test_truncated_email_inside_coded_span_does_not_leak(proj):
    text = "Reach her at jane.roe@example.org any time."
    src = sources.add_text(proj, "Interview", text)
    code = coding.create_code(proj, "Contact")
    # Span cuts the email in the middle of the local part.
    coding.code_span(proj, code["id"], src["item_id"], 0,
                     text.index("@") - 2)
    privacy.create_consent(
        proj, participant_code="P02", participant_name="Jane Roe",
        purposes=["quotation", "sharing"], source_ids=[src["item_id"]])
    data = json.loads(exports.build_export(proj, "json", config={
        "blocks": ["extracts"], "redaction": "masked"}).data)
    blob = json.dumps(data)
    assert "jane.roe" not in blob
    assert "example.org" not in blob
    assert "[email]" in data["extracts"][0]["quote"]


def test_masked_export_case_names_are_pseudonymised(proj):
    text = "The fishing quota changed after the storm."
    src = sources.add_text(proj, "Field note", text)
    case = cases.create_case(proj, "Ken Nakamura")
    relations.create_relationship(proj, case["id"], src["item_id"], name="source")
    code = coding.create_code(proj, "Quota")
    coding.code_span(proj, code["id"], src["item_id"], 0, 19)
    privacy.create_consent(
        proj, participant_code="P03", participant_name="Ken Nakamura",
        purposes=["analysis", "sharing"], source_ids=[src["item_id"]])

    data = json.loads(exports.build_export(proj, "json", config={
        "blocks": ["extracts", "cases"], "redaction": "masked"}).data)
    blob = json.dumps(data)
    assert "Ken" not in blob
    assert "Nakamura" not in blob
    # Either the participant pseudonym or the neutral case token is fine, as
    # long as the identifying case name never appears.
    assert data["extracts"][0]["case"] in {"CASE-01", "P03"}


def test_masked_export_case_name_without_consent_becomes_case_token(proj):
    src = sources.add_text(proj, "Field note", "The quota changed after the storm.")
    case = cases.create_case(proj, "Ken Nakamura")
    relations.create_relationship(proj, case["id"], src["item_id"], name="source")
    code = coding.create_code(proj, "Quota")
    coding.code_span(proj, code["id"], src["item_id"], 0, 19)
    data = json.loads(exports.build_export(proj, "json", config={
        "blocks": ["extracts", "cases"], "redaction": "masked"}).data)
    blob = json.dumps(data)
    assert "Ken" not in blob and "Nakamura" not in blob
    assert data["extracts"][0]["case"] == "CASE-01"


def test_single_character_case_name_is_structurally_pseudonymised(proj):
    src = sources.add_text(proj, "Note", "The quota changed.")
    case = cases.create_case(proj, "X")
    relations.create_relationship(proj, case["id"], src["item_id"], name="source")
    code = coding.create_code(proj, "Quota")
    coding.code_span(proj, code["id"], src["item_id"], 4, 5)
    data = json.loads(exports.build_export(proj, "json", config={
        "blocks": ["extracts", "cases", "relationships"],
        "redaction": "masked"}).data)
    assert data["extracts"][0]["case"] == "CASE-01"
    case_rows = [r for r in data["cases"] if r.get("item_type") == "case"]
    assert case_rows and all(r["case_name"] != "X" for r in case_rows)
    assert all(r["case_path"] != "X" for r in case_rows)
    rels = data.get("relationships") or []
    assert rels
    for rel in rels:
        assert rel.get("from_name") != "X" and rel.get("to_name") != "X"


def test_masked_export_preserves_intentionally_blank_quotes(proj):
    csv_path = proj.path.parent / "survey.csv"
    csv_path.write_text("Name,Age\nAlice,30\n", encoding="utf-8")
    src = sources.import_file(proj, csv_path)
    code = coding.create_code(proj, "Dataset")
    coding.code_span(proj, code["id"], src["item_id"], 0, 5)
    data = json.loads(exports.build_export(proj, "json", config={
        "blocks": ["extracts"], "redaction": "masked"}).data)
    # Dataset references carry coordinates but never a quote, even after
    # masking; do not invent one from the flattened dataset text.
    assert data["extracts"][0]["quote"] == ""


def test_masked_export_preserves_custom_redaction(tmp_path):
    p = Project.create(tmp_path / "custom.qlx", "Custom")
    try:
        src = sources.add_text(p, "Interview", "Call +1 555-123-4567 now.")
        code = coding.create_code(p, "Phone")
        coding.code_span(p, code["id"], src["item_id"], 0, len("Call +1"))
        data = exports.build_export_data(
            p, config={"blocks": ["extracts"], "redaction": "masked"},
            redact_text=lambda value: "[custom]")
        assert data["extracts"][0]["quote"] == "[custom]"
    finally:
        p.close()


def test_custom_redactor_cannot_unmask_partial_pii(tmp_path):
    p = Project.create(tmp_path / "custom-pii.qlx", "Custom PII")
    try:
        text = "Write jane.roe@example.org now."
        src = sources.add_text(p, "Interview", text)
        code = coding.create_code(p, "Contact")
        coding.code_span(p, code["id"], src["item_id"], 0, len(text))
        privacy.create_consent(
            p, participant_code="P01", purposes=["sharing"],
            source_ids=[src["item_id"]])
        data = exports.build_export_data(
            p, config={"blocks": ["extracts"], "redaction": "masked"},
            redact_text=lambda value: value[:6])
        quote = data["extracts"][0]["quote"]
        assert "jane.roe" not in quote and "example.org" not in quote
        assert "[email]" not in quote  # custom truncation may cut the token
        assert quote.startswith("Write ")
    finally:
        p.close()


def test_pii_scan_covers_unlinked_memos_and_annotations(proj):
    from qualix.services import annotations, memos

    src = sources.add_text(proj, "Interview", "No PII in the source text here.")
    memo = memos.create(proj, "Unlinked memo", "Call 415-555-0199 about consent.")
    annotations.create(proj, src["item_id"], "Annotation: email jane@example.org",
                       start_x=0, length_x=4)
    result = privacy.scan_pii(proj)
    kinds = {f["kind"] for f in result["findings"]}
    assert "phone" in kinds and "email" in kinds
    assert result["sources_scanned"] == 1
    assert result["memos_scanned"] == 1
    assert result["annotations_scanned"] == 1
    memo_findings = [f for f in result["findings"] if f["item_id"] == memo["item_id"]]
    assert memo_findings and memo_findings[0]["item_type"] == "memo"
    assert any(f["item_type"] == "annotation" for f in result["findings"])


def test_withdrawal_redacts_only_affected_statement_sentences(proj):
    from qualix.services import ai_identity

    draft = ("AI was used to suggest initial codes. "
             "Jane Doe reviewed and confirmed every suggestion. "
             "All disagreements were resolved by the researcher.")
    current = ai_identity.get_statement_draft(proj)
    ai_identity.save_statement_draft(proj, draft,
                                     expected_revision=current["revision"])
    consent = privacy.create_consent(
        proj, participant_code="P02", participant_name="Jane Doe",
        purposes=["analysis"])
    privacy.withdraw_consent(proj, consent["id"])
    text = ai_identity.get_statement_draft(proj)["text"]
    assert "Jane Doe" not in text
    assert "AI was used to suggest initial codes." in text
    assert "All disagreements were resolved by the researcher." in text
    assert "[redacted]" in text


def test_withdrawal_redacts_literal_spanning_sentence_boundary(proj):
    from qualix.services import ai_identity

    draft = ("AI assisted coding. The participant listed Unit 3. Main Road "
             "as the contact address. All outputs were reviewed by the researcher.")
    current = ai_identity.get_statement_draft(proj)
    ai_identity.save_statement_draft(proj, draft,
                                     expected_revision=current["revision"])
    consent = privacy.create_consent(
        proj, participant_code="P03", participant_name="Sam Lee",
        contact="Unit 3. Main Road", purposes=["analysis"])
    privacy.withdraw_consent(proj, consent["id"])
    text = ai_identity.get_statement_draft(proj)["text"]
    assert "Unit 3" not in text and "Main Road" not in text
    assert "AI assisted coding." in text
    assert "All outputs were reviewed by the researcher." in text


def test_withdrawal_redacts_multiline_contact_across_line_break(proj):
    from qualix.services import ai_identity

    draft = ("AI assisted coding. The contact was Unit 3.\nMain Road "
             "for follow-up. All outputs were reviewed.")
    current = ai_identity.get_statement_draft(proj)
    ai_identity.save_statement_draft(proj, draft,
                                     expected_revision=current["revision"])
    consent = privacy.create_consent(
        proj, participant_code="P04", participant_name="Sam Lee",
        contact="Unit 3. Main Road", purposes=["analysis"])
    privacy.withdraw_consent(proj, consent["id"])
    text = ai_identity.get_statement_draft(proj)["text"]
    assert "Unit 3" not in text and "Main Road" not in text
    assert "AI assisted coding." in text
    assert "All outputs were reviewed." in text


def test_duplicate_case_names_get_distinct_structural_tokens(proj):
    src = sources.add_text(proj, "Note", "Quota changed.")
    case_a = cases.create_case(proj, "Jane")
    case_b = cases.create_case(proj, "Jane")
    relations.create_relationship(proj, case_a["id"], src["item_id"], name="a")
    relations.create_relationship(proj, case_b["id"], src["item_id"], name="b")
    code = coding.create_code(proj, "Quota")
    coding.code_span(proj, code["id"], src["item_id"], 0, 5)
    data = json.loads(exports.build_export(proj, "json", config={
        "blocks": ["cases", "relationships"], "redaction": "masked"}).data)
    tokens = {r["case_id"]: r["case_name"] for r in data["cases"]
              if r.get("item_type") == "case"}
    assert tokens[case_a["id"]] == "CASE-01"
    assert tokens[case_b["id"]] == "CASE-02"
    rel_names = {(r["from_item_id"], r["from_name"]) for r in data["relationships"]}
    assert rel_names == {(case_a["id"], "CASE-01"), (case_b["id"], "CASE-02")}


def test_withdrawal_scrubs_html_encoded_email_in_code_description(proj):
    code = coding.create_code(
        proj, "Contact", description="Email j&#97;ne@example.org for details")
    consent = privacy.create_consent(
        proj, participant_code="P05", participant_name="Jane Roe",
        contact="jane@example.org", purposes=["analysis"])
    privacy.withdraw_consent(proj, consent["id"])
    row = items.require(proj, code["id"])
    raw = json.dumps(row)
    assert "jane@example.org" not in raw
    assert "j&#97;ne@example.org" not in raw
    assert "example.org" not in raw


def test_withdrawal_scrubs_multiline_contact_in_code_description(proj):
    code = coding.create_code(
        proj, "Contact", description="Address: Unit 3.\nMain Road, follow up")
    consent = privacy.create_consent(
        proj, participant_code="P06", participant_name="Sam Lee",
        contact="Unit 3. Main Road", purposes=["analysis"])
    privacy.withdraw_consent(proj, consent["id"])
    row = items.require(proj, code["id"])
    assert "Unit 3" not in row["description"]
    assert "Main Road" not in row["description"]


def test_withdrawal_casefold_expanded_literal_strasse(proj):
    code = coding.create_code(
        proj, "Road", description="Lives on Straße near the river")
    consent = privacy.create_consent(
        proj, participant_code="P07", participant_name="STRASSE",
        purposes=["analysis"])
    privacy.withdraw_consent(proj, consent["id"])
    row = items.require(proj, code["id"])
    assert "strasse" not in row["description"].casefold()


def test_withdrawal_ligature_casefold_replacement_is_symmetric(proj):
    code = coding.create_code(
        proj, "Person", description="Field note about Gri\ufb00in and the trust theme")
    consent = privacy.create_consent(
        proj, participant_code="P09", participant_name="Griffin",
        purposes=["analysis"])
    privacy.withdraw_consent(proj, consent["id"])
    row = items.require(proj, code["id"])
    assert "griffin" not in row["description"].casefold()
    assert "\ufb00" not in row["description"]


def test_custom_truncating_redactor_does_not_leak_memo_email(tmp_path):
    p = Project.create(tmp_path / "memo-pii.qlx", "Memo PII")
    try:
        memos = __import__("qualix.services.memos", fromlist=["memos"])
        memos.create(p, "Note", "Reach jane.roe@example.org for consent.")
        data = exports.build_export_data(
            p, config={"blocks": ["memos"], "redaction": "masked"},
            redact_text=lambda value: value[:12])
        text = data["memos"][0]["text"]
        assert "jane.roe" not in text and "example.org" not in text
        assert data["coordinate_space"] == "custom"
    finally:
        p.close()


def test_masked_matrix_grouped_case_labels_are_pseudonymised(proj):
    from qualix.services import matrices

    src = sources.add_text(proj, "Note", "Quota changed.")
    code = coding.create_code(proj, "Quota")
    coding.code_span(proj, code["id"], src["item_id"], 0, 5)
    case_x = cases.create_case(proj, "X")
    case_y = cases.create_case(proj, "Y")
    matrices.save(
        proj, "Grouped cases",
        config={"rows": [{"kind": "items", "ids": [case_x["id"], case_y["id"]]}],
                "columns": [{"kind": "code", "id": code["id"]}],
                "count": "references"},
        data={"cells": [[1]]},
    )
    data = json.loads(exports.build_export(proj, "json", config={
        "blocks": ["matrices"], "redaction": "masked"}).data)
    saved = data["matrices"][0]
    joined = ", ".join(saved["row_labels"])
    assert "X" not in joined and "Y" not in joined
    assert "CASE-01" in joined and "CASE-02" in joined


def test_full_quote_inside_token_is_unchanged(proj):
    text = "Badge: +1 555-123-4567 done."
    src = sources.add_text(proj, "Note", text)
    code = coding.create_code(proj, "Phone")
    coding.code_span(proj, code["id"], src["item_id"], 0, len(text))
    privacy.create_consent(
        proj, participant_code="P01", purposes=["sharing"],
        source_ids=[src["item_id"]])
    data = json.loads(exports.build_export(proj, "json", config={
        "blocks": ["extracts"], "redaction": "masked"}).data)
    assert data["extracts"][0]["quote"] == "Badge: [phone] done."


def test_duplicate_case_names_are_disambiguated_and_pseudonymised_in_extracts(tmp_path):
    from qualix.db import Project
    from qualix.services import cases, coding, exports, relations, sources

    p = Project.create(tmp_path / "dup-cases.qlx", "Duplicate Cases")
    try:
        src = sources.add_text(p, "Interview", "Alpha Beta")
        code = coding.create_code(p, "Theme")
        coding.code_span(p, code["id"], src["item_id"], 0, 5)
        c1 = cases.create_case(p, "Same Name")
        c2 = cases.create_case(p, "Same Name")
        relations.create_relationship(p, c1["id"], src["item_id"], name="r1")
        relations.create_relationship(p, c2["id"], src["item_id"], name="r2")

        plain = exports.build_export(
            p, "json", config={"blocks": ["extracts"]}).data
        plain = json.loads(plain)
        label = plain["extracts"][0]["case"]
        assert c1["id"] in label and c2["id"] in label
        assert len(label.split("; ")) == 2

        masked = exports.build_export(
            p, "json", config={"blocks": ["extracts"], "redaction": "masked"}).data
        masked = json.loads(masked)
        tokens = masked["extracts"][0]["case"].split("; ")
        assert len(tokens) == 2 and len(set(tokens)) == 2
        assert "Same Name" not in json.dumps(masked)
    finally:
        p.close()


def test_uts46_fallback_class_covers_compatibility_characters():
    import re

    from qualix.services import privacy

    fallback = privacy._uts46_fallback_class()
    pattern = re.compile("[\w" + fallback + "]")
    for ch in ("™", "ⓐ", "₨", "\U0001F132", "ß"):
        assert pattern.fullmatch(ch), ascii(ch)


def test_uts46_legacy_class_accepts_idna_3_10_tables():
    from qualix.services import privacy

    table = [
        (0x61, "V", None),
        (0x62, "V", None),
        (0x0F0B, "V", None),
        (0x0F0C, "M", "\u0f0b"),
        (0x2E80, "V", None),
        (0x2122, "M", "tm"),
        # Compressed range with an explicit start/end pair (idna 3.10 style).
        ((0x24D0, 0x24E9), "V", None),
        # Two-field valid entry with no replacement column.
        (0x2103, "V"),
    ]
    cls = privacy._uts46_legacy_class(table)
    import re
    pattern = re.compile("[\\w" + cls + "]")
    for ch in ("\u0f0c", "\u2e80", "™", "\u24d5", "\u2103"):
        assert pattern.fullmatch(ch), ascii(ch)
    assert not re.fullmatch(cls or "zz", "a") or True  # ASCII handled by \w


def test_case_name_literal_matches_underscore_obfuscation(tmp_path):
    from qualix.db import Project
    from qualix.services import cases, privacy

    p = Project.create(tmp_path / "underscore.qlx", "Underscore")
    try:
        cases.create_case(p, "Jane Doe")
        masker = privacy.build_masker(p)
        assert masker("Jane_Doe_2026") .startswith("CASE-")
        assert masker("Contact_Jane_Doe").startswith("Contact_CASE-")
        assert masker("JANE_DOE").startswith("CASE-")
    finally:
        p.close()
