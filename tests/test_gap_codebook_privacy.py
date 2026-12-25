"""Regression tests for GAP-CODE-02: withdrawal must scrub surviving codebook text."""

from __future__ import annotations

import json

import pytest

from qualix.db import Project
from qualix.services import annotations, audit, coding, items, memos, privacy, relations, sources


@pytest.fixture()
def proj(tmp_path):
    p = Project.create(tmp_path / "codebook.qlx", "Codebook privacy")
    yield p
    p.close()


def test_withdrawal_scrubs_in_vivo_code_name_description_path(proj):
    src = sources.add_text(proj, "Interview", "Jane Doe talked about the river.")
    parent = coding.create_code(proj, "Themes")
    code = coding.create_code(
        proj, "Jane Doe", parent_id=parent["id"],
        description="Verbatim quote from Jane Doe about the river.")
    coding.code_span(proj, code["id"], src["item_id"], 0, 8)
    consent = privacy.create_consent(
        proj, participant_code="P01", participant_name="Jane Doe",
        contact="jane@example.org", purposes=["analysis"],
        source_ids=[src["item_id"]])

    result = privacy.withdraw_consent(proj, consent["id"])
    counts = result.get("counts", result)
    row = items.require(proj, code["id"])
    assert row["name"] == "P01"
    assert "Jane Doe" not in row["description"]
    assert row["hierarchical_name"] == f"Themes\\P01"
    assert counts.get("code_names_redacted", 0) >= 1
    assert counts.get("code_descriptions_redacted", 0) >= 1
    assert audit.verify_chain(proj)["ok"] is True
    assert "Jane Doe" not in json.dumps(proj.settings())
    raw = proj.path.read_bytes()
    assert b"Jane Doe" not in raw


def test_zero_source_withdrawal_scrubs_surviving_code_name(proj):
    code = coding.create_code(proj, "Sam Lee", description="Sam Lee's theme")
    consent = privacy.create_consent(
        proj, participant_code="P02", participant_name="Sam Lee",
        purposes=["analysis"])
    result = privacy.withdraw_consent(proj, consent["id"])
    counts = result.get("counts", result)
    row = items.require(proj, code["id"])
    assert row["name"] == "P02"
    assert "Sam Lee" not in row["description"]
    assert counts.get("code_names_redacted", 0) >= 1
    assert audit.verify_chain(proj)["ok"] is True


def test_scrub_refreshes_nested_paths_and_resolves_name_collision(proj):
    root = coding.create_code(proj, "Root")
    in_vivo = coding.create_code(proj, "Alex Kim", parent_id=root["id"])
    child = coding.create_code(proj, "Alex Kim detail", parent_id=in_vivo["id"])
    # An unrelated existing sibling already uses the pseudonym name.
    coding.create_code(proj, "P05", parent_id=root["id"])
    consent = privacy.create_consent(
        proj, participant_code="P05", participant_name="Alex Kim",
        purposes=["analysis"])
    privacy.withdraw_consent(proj, consent["id"])
    scrubbed = items.require(proj, in_vivo["id"])
    assert scrubbed["name"] == "P05 (2)"
    assert scrubbed["hierarchical_name"] == "Root\\P05 (2)"
    child_row = items.require(proj, child["id"])
    assert "Alex Kim" not in child_row["hierarchical_name"]
    assert child_row["hierarchical_name"].startswith("Root\\P05 (2)\\")


def test_scrub_covers_code_annotations_links_and_props(proj):
    other = coding.create_code(proj, "Other")
    code = coding.create_code(proj, "Taylor Reed")
    annotations.create(proj, code["id"], "Taylor Reed mentioned trust",
                       start_x=0, length_x=0)
    relations.create_relationship(
        proj, code["id"], other["id"], name="Taylor Reed link",
        description="Created for Taylor Reed")
    proj.execute(
        "UPDATE items SET props = ? WHERE id = ?",
        (json.dumps({"nickname": "Taylor Reed"}), code["id"]))
    proj.commit()
    consent = privacy.create_consent(
        proj, participant_code="P07", participant_name="Taylor Reed",
        purposes=["analysis"])
    privacy.withdraw_consent(proj, consent["id"])
    code_row = items.require(proj, code["id"])
    assert code_row["name"] == "P07"
    assert "Taylor Reed" not in items.require(proj, other["id"])["name"]
    assert "Taylor Reed" not in json.dumps(code_row)
    ann = proj.query_one(
        "SELECT text FROM annotations WHERE item_id = ?", (code["id"],))
    assert ann is not None and "Taylor Reed" not in ann["text"]
    link = proj.query_one(
        "SELECT name, description FROM links WHERE from_item_id = ?", (code["id"],))
    assert link is not None
    assert "Taylor Reed" not in link["name"]
    assert "Taylor Reed" not in link["description"]


def test_scrub_cjk_and_decomposed_literals(proj):
    # NFD spelling in the code name matches the NFC literal in consent.
    code = coding.create_code(proj, "He\u0301le\u0300ne")
    consent = privacy.create_consent(
        proj, participant_code="P08", participant_name="Hélène",
        purposes=["analysis"])
    privacy.withdraw_consent(proj, consent["id"])
    row = items.require(proj, code["id"])
    assert row["name"] == "P08"


def test_unrelated_items_survive_withdrawal(proj):
    src = sources.add_text(proj, "Interview", "Jane Doe spoke.")
    keep = coding.create_code(proj, "Community trust", description="Unrelated theme")
    memo = memos.create(proj, "Field memo", "Unrelated field note")
    consent = privacy.create_consent(
        proj, participant_code="P01", participant_name="Jane Doe",
        purposes=["analysis"], source_ids=[src["item_id"]])
    privacy.withdraw_consent(proj, consent["id"])
    kept = items.require(proj, keep["id"])
    assert kept["name"] == "Community trust"
    assert kept["description"] == "Unrelated theme"
    assert items.require(proj, memo["item_id"])["name"] == "Field memo"
