"""Regression tests for the dataset/source-blob Codex audit findings."""

from __future__ import annotations

import sqlite3

import pytest

from qualix import db
from qualix.db import ConflictError, Project, restore_backup
from qualix.services import (audit, cases, codebook, coding, datasets, framework,
                             items, privacy, sources)


CSV = (b"RespondentID,AgeGroup,Consent,Comment,Followup\n"
       b"P01,30-39,TRUE,Great service,More parks\n"
       b"P02,40-49,false,,Need transit\n"
       b"P03,50-59,Yes,Loved it,\n")


def _plan(**overrides):
    plan = {
        "name": "Estuary survey", "layout": "per_response", "id_column": 0,
        "case_policy": "create_or_link",
        "case_name_template": "{identifier} - Estuary survey",
        "classification": {"name": "Survey respondents", "kind": "case"},
        "columns": [
            {"ordinal": 0, "role": "classifying", "name": "RespondentID",
             "data_type": "text", "attribute_name": "Respondent ID"},
            {"ordinal": 1, "role": "classifying", "name": "AgeGroup",
             "data_type": "single_select", "choices": ["30-39", "40-49", "50-59"],
             "attribute_name": "Age Group"},
            {"ordinal": 2, "role": "classifying", "name": "Consent",
             "data_type": "boolean", "attribute_name": "Consent"},
            {"ordinal": 3, "role": "codable", "name": "Comment",
             "question_text": "What matters most?"},
            {"ordinal": 4, "role": "codable", "name": "Followup",
             "question_text": "Any other comment?"},
        ],
    }
    plan.update(overrides)
    return plan


def test_p0_withdraw_anchor_purges_generated_sources_and_attributes(tmp_path):
    p = Project.create(tmp_path / "anchor.qlx", "Anchor")
    try:
        res = datasets.import_survey(p, CSV, "survey.csv", _plan(),
                                     expected_privacy_revision=0)
        anchor_id = res["dataset"]["source_id"]
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[anchor_id])
        privacy.withdraw_consent(p, consent["id"])
        assert sources.get(p, anchor_id) is None
        names = [r["name"] for r in p.query(
            "SELECT i.name FROM items i JOIN sources s ON s.item_id=i.id")]
        assert not any("Estuary survey" == n or "P01 - " in n
                       or "P02 - " in n for n in names)
        assert p.scalar("SELECT COUNT(*) FROM regions") == 0
        assert p.scalar("SELECT COUNT(*) FROM dataset_rows") == 0
        assert p.scalar("SELECT COUNT(*) FROM attribute_values") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_anchor_deleted_before_withdrawal_purges_attributes(tmp_path):
    p = Project.create(tmp_path / "anchor-deleted.qlx", "Anchor Deleted")
    try:
        res = datasets.import_survey(p, CSV, "survey.csv", _plan(),
                                     expected_privacy_revision=0)
        anchor_id = res["dataset"]["source_id"]
        ds = datasets.get_dataset(p, anchor_id)
        row = next(r for r in ds["rows"] if r["identifier"] == "P02")
        items.delete(p, anchor_id)
        assert p.scalar("SELECT COUNT(*) FROM datasets") == 0
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_values WHERE item_id = ?",
            (row["case_id"],)) > 0
        consent = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"],
            source_ids=[row["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
        assert sources.get(p, row["source_id"]) is None
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_values WHERE item_id = ?",
            (row["case_id"],)) == 0
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_values WHERE item_id != ?",
            (row["case_id"],)) > 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_historical_withdrawal_purges_deleted_response_mapping(tmp_path):
    p = Project.create(tmp_path / "historical.qlx", "Historical")
    try:
        res = datasets.import_survey(p, CSV, "survey.csv", _plan(),
                                     expected_privacy_revision=0)
        anchor_id = res["dataset"]["source_id"]
        ds = datasets.get_dataset(p, anchor_id)
        row = next(r for r in ds["rows"] if r["identifier"] == "P02")
        consent = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"],
            source_ids=[row["source_id"]])
        privacy.unlink_source(p, consent["id"], row["source_id"])
        items.delete(p, row["source_id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM dataset_rows WHERE identifier='P02'") == 1
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM dataset_rows WHERE identifier='P02'") == 0
        assert p.scalar("SELECT COUNT(*) FROM dataset_rows") == 2
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_values WHERE item_id = ?",
            (row["case_id"],)) == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_single_layout_excludes_ignored_columns_and_raw_bytes(tmp_path):
    p = Project.create(tmp_path / "single-ignore.qlx", "Single Ignore")
    try:
        data = b"ID,Secret,Comment\nP1,TOP-SECRET-VALUE,public answer\n"
        plan = {
            "name": "Study", "layout": "single", "id_column": 0,
            "case_policy": "create_or_link",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "ignore", "name": "Secret"},
                {"ordinal": 2, "role": "codable", "question_text": "Comment"},
            ],
        }
        res = datasets.import_survey(p, data, "study.csv", plan,
                                     expected_privacy_revision=0)
        anchor_id = res["dataset"]["source_id"]
        anchor = sources.get(p, anchor_id)
        assert anchor["has_content"] is False
        assert sources.get_content(p, anchor_id) is None
        assert "TOP-SECRET-VALUE" not in anchor["plain_text"]
        assert "public answer" in anchor["plain_text"]
        assert anchor["metadata"]["retained_source_bytes"] is False
        assert any(w["code"] == "ignored_columns_excluded"
                   for w in res["warnings"])
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_taint_propagation_does_not_clear_unrelated_summaries(tmp_path):
    p = Project.create(tmp_path / "taint.qlx", "Taint")
    try:
        a1 = sources.add_text(p, "A1", "row one")
        a2 = sources.add_text(p, "A2", "row two")
        b = sources.add_text(p, "B", "private text")
        old = coding.create_code(p, "Old")
        new = coding.create_code(p, "New")
        ref = coding.code_span(p, old["id"], b["item_id"], 0, 7)
        fw = framework.create(p, "FW", row_ids=[a1["item_id"], a2["item_id"]],
                              column_ids=[old["id"], new["id"]])
        framework.set_summary(p, fw["item_id"], a1["item_id"], old["id"],
                              "tainted summary")
        framework.set_summary(p, fw["item_id"], a2["item_id"], old["id"],
                              "unrelated summary")
        now = "2026-01-01T00:00:00Z"
        p.execute(
            "INSERT INTO framework_summary_links(id, row_item_id, col_item_id, "
            "coding_reference_id, source_id, start_x, length_x, summary_start, "
            "summary_length, created_at) VALUES (?,?,?,?,?,0,0,0,4,?)",
            ("link-b", a1["item_id"], old["id"], ref["id"], None, now))
        p.commit()
        codebook.delete_code(p, old["id"], strategy="promote_children",
                             reassign_to=new["id"])
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[b["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        view = framework.view(p, fw["item_id"])
        cells = view["cells"]
        assert cells[f"{a1['item_id']}|{new['id']}"]["summary"] == ""
        assert cells[f"{a2['item_id']}|{new['id']}"]["summary"] == "unrelated summary"
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_per_question_region_offsets_match_plain_text(tmp_path):
    p = Project.create(tmp_path / "offsets.qlx", "Offsets")
    try:
        data = b"ID,Comment\nP1,first answer\nP2,other\n"
        plan = {
            "name": "Survey", "layout": "per_question", "id_column": 0,
            "case_policy": "create_or_link",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "codable", "question_text": "Q1"},
            ],
        }
        res = datasets.import_survey(p, data, "survey.csv", plan,
                                     expected_privacy_revision=0)
        ds = datasets.get_dataset(p, res["dataset"]["source_id"])
        src_id = next(c for c in ds["columns"] if c["ordinal"] == 1)["source_id"]
        text = sources.get_text(p, src_id)
        regions = list(p.query(
            "SELECT * FROM regions WHERE source_id = ? ORDER BY ordinal", (src_id,)))
        assert [r["text"] for r in regions] == ["first answer", "other"]
        for reg in regions:
            assert text[reg["start_x"]:reg["start_x"] + reg["length_x"]] == reg["text"]
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_replace_blocks_dataset_mapped_source(tmp_path):
    p = Project.create(tmp_path / "replace-ds.qlx", "Replace DS")
    try:
        data = b"ID,Comment\nP1,answer\n"
        plan = {
            "name": "Study", "layout": "single", "id_column": 0,
            "case_policy": "create_or_link",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "codable", "question_text": "Comment"},
            ],
        }
        res = datasets.import_survey(p, data, "study.csv", plan,
                                     expected_privacy_revision=0)
        anchor_id = res["dataset"]["source_id"]
        f = tmp_path / "Study"
        f.write_text("unrelated text", encoding="utf-8")
        with pytest.raises(ConflictError, match="REPLACE_BLOCKED_REFERENCES"):
            sources.import_file(p, f, duplicate_policy="replace")
        row = p.query_one("SELECT format FROM sources WHERE item_id = ?", (anchor_id,))
        assert row["format"] == "dataset"
        assert p.scalar("SELECT COUNT(*) FROM dataset_rows") == 1
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_partial_v5_repair_rejects_contradictory_dataset_evidence(tmp_path):
    # (a) framework_cells + dataset marker/partial dataset tables is damage.
    path = tmp_path / "contradictory.qlx"
    Project.create(path, "Contradictory").close()
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript(
            """
            DROP INDEX IF EXISTS idx_dataset_rows_case;
            DROP INDEX IF EXISTS idx_dataset_rows_source;
            DROP TABLE dataset_rows;
            DROP INDEX IF EXISTS idx_fw_summaries_col;
            DROP TABLE framework_summary_links;
            DROP TABLE framework_summaries;
            CREATE TABLE framework_cells (
                matrix_id TEXT NOT NULL, row_item_id TEXT NOT NULL,
                col_item_id TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL, updated_by TEXT);
            """)
        assert db._v5_missing_additive(conn) is False
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match="not a valid qualix project"):
        restore_backup(path, tmp_path / "restored-a.qlx")

    # (b) removing datasets tables + marker from an imported survey project
    # leaves survey sources/metadata/journal evidence and is damage.
    path2 = tmp_path / "imported-dropped.qlx"
    p = Project.create(path2, "Imported Dropped")
    try:
        datasets.import_survey(p, CSV, "survey.csv", _plan(),
                               expected_privacy_revision=0)
    finally:
        p.close()
    conn = sqlite3.connect(path2)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript(
            """
            DROP INDEX IF EXISTS idx_dataset_rows_case;
            DROP INDEX IF EXISTS idx_dataset_rows_source;
            DROP INDEX IF EXISTS idx_dataset_columns_attr;
            DROP TABLE dataset_rows;
            DROP TABLE dataset_columns;
            DROP TABLE datasets;
            DELETE FROM meta WHERE key = 'schema.v5.datasets';
            """)
        assert db._v5_missing_additive(conn) is False
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match="not a valid qualix project"):
        restore_backup(path2, tmp_path / "restored-b.qlx")


def test_p1_multi_select_reimport_replaces_obsolete_selections(tmp_path):
    p = Project.create(tmp_path / "multi.qlx", "Multi")
    try:
        plan = {
            "name": "Survey", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "classifying", "data_type": "multi_select",
                 "choices": ["A", "B", "C"], "attribute_name": "Tags"},
                {"ordinal": 2, "role": "codable"},
            ],
        }
        datasets.import_survey(p, b"ID,Tags,Note\nP1,A;B,first\n", "s.csv",
                               plan, expected_privacy_revision=0)
        attr = p.query_one("SELECT id FROM attributes WHERE name='Tags'")["id"]
        case_id = p.scalar("SELECT id FROM items WHERE type='case' LIMIT 1")
        assert {r["value_text"] for r in p.query(
            "SELECT value_text FROM attribute_values WHERE attribute_id=? "
            "AND item_id=?", (attr, case_id))} == {"A", "B"}
        datasets.import_survey(p, b"ID,Tags,Note\nP1,C,second\n", "s.csv",
                               plan, expected_privacy_revision=0)
        assert [r["value_text"] for r in p.query(
            "SELECT value_text FROM attribute_values WHERE attribute_id=? "
            "AND item_id=? ORDER BY ordinal", (attr, case_id))] == ["C"]
        # Undo the second import restores the prior A;B selections.
        audit.undo_last(p)
        assert {r["value_text"] for r in p.query(
            "SELECT value_text FROM attribute_values WHERE attribute_id=? "
            "AND item_id=?", (attr, case_id))} == {"A", "B"}
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_inferred_multi_select_choices_split_values(tmp_path):
    p = Project.create(tmp_path / "infer-multi.qlx", "Infer Multi")
    try:
        plan = {
            "name": "Survey", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "classifying", "data_type": "multi_select",
                 "attribute_name": "Tags"},
                {"ordinal": 2, "role": "codable"},
            ],
        }
        data = b"ID,Tags,Note\nP1,A;B,one\nP2,A, two\n"
        res = datasets.import_survey(p, data, "s.csv", plan,
                                     expected_privacy_revision=0)
        labels = [r["label"] for r in p.query(
            "SELECT label FROM attribute_options ORDER BY ordinal")]
        assert labels == ["A", "B"]
        attr = p.query_one("SELECT id FROM attributes WHERE name='Tags'")["id"]
        rows = [r["value_text"] for r in p.query(
            "SELECT value_text FROM attribute_values WHERE attribute_id=? "
            "ORDER BY ordinal", (attr,))]
        assert "A" in rows and "B" in rows
        assert any(w["code"] == "choices_inferred" for w in res["warnings"])
    finally:
        p.close()


def test_p1_distinct_identifiers_do_not_share_one_case(tmp_path):
    p = Project.create(tmp_path / "cases.qlx", "Cases")
    try:
        data = b"ID,Comment\nP01,first answer\nP02,second answer\n"
        plan = {
            "name": "Estuary survey", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link", "case_name_template": "{name}",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "codable", "question_text": "Comment"},
            ],
        }
        res = datasets.import_survey(p, data, "survey.csv", plan,
                                     expected_privacy_revision=0)
        assert res["counts"]["cases_created"] == 2
        assert p.scalar("SELECT COUNT(*) FROM items WHERE type='case'") == 2
        case_ids = {r["case_id"] for r in res["rows"]}
        assert len(case_ids) == 2
        attr = p.query_one("SELECT id FROM attributes WHERE name='ID'")["id"]
        values = {r["item_id"]: r["value_text"] for r in p.query(
            "SELECT item_id, value_text FROM attribute_values WHERE attribute_id=?",
            (attr,))}
        assert set(values.values()) == {"P01", "P02"}
        assert any(w["code"] == "case_name_collision_renamed"
                   for w in res["warnings"])
        # Truncation-induced collisions are also disambiguated.
        long_template = "X" * 210
        plan["case_name_template"] = long_template
        data2 = b"ID,Comment\nQ01,first\nQ02,second\n"
        res2 = datasets.import_survey(p, data2, "survey.csv", plan,
                                      expected_privacy_revision=0)
        assert res2["counts"]["cases_created"] == 2
        assert len({r["case_id"] for r in res2["rows"]}) == 2
        assert p.self_check()["ok"] is True
    finally:
        p.close()
