"""Regression tests for the second dataset/source-blob Codex re-audit."""

from __future__ import annotations

import sqlite3

import pytest

from qualix import db
from qualix.db import ConflictError, Project, restore_backup
from qualix.services import (audit, cases, datasets, items, privacy, sources)


CSV = (b"RespondentID,AgeGroup,Comment\n"
       b"P01,30-39,Great service\n"
       b"P02,40-49,Need transit\n")


def _plan(**overrides):
    plan = {
        "name": "Estuary survey", "layout": "per_response", "id_column": 0,
        "case_policy": "create_or_link",
        "case_name_template": "{identifier} - Estuary survey",
        "classification": {"name": "Survey respondents", "kind": "case"},
        "columns": [
            {"ordinal": 0, "role": "classifying", "attribute_name": "Respondent ID"},
            {"ordinal": 1, "role": "classifying", "data_type": "single_select",
             "choices": ["30-39", "40-49"], "attribute_name": "Age Group"},
            {"ordinal": 2, "role": "codable", "question_text": "Comment"},
        ],
    }
    plan.update(overrides)
    return plan


def _drop_dataset_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        DROP INDEX IF EXISTS idx_dataset_rows_case;
        DROP INDEX IF EXISTS idx_dataset_rows_source;
        DROP INDEX IF EXISTS idx_dataset_columns_attr;
        DROP INDEX IF EXISTS idx_ds_row_history_source;
        DROP INDEX IF EXISTS idx_ds_row_history_case;
        DROP INDEX IF EXISTS idx_ds_col_history_attr;
        DROP TABLE IF EXISTS dataset_row_attributes;
        DROP TABLE IF EXISTS dataset_value_tracking;
        DROP TABLE IF EXISTS dataset_inferred_options;
        DROP TABLE IF EXISTS dataset_row_history;
        DROP TABLE IF EXISTS dataset_column_history;
        DROP TABLE IF EXISTS dataset_rows;
        DROP TABLE IF EXISTS dataset_columns;
        DROP TABLE IF EXISTS datasets;
        DELETE FROM meta WHERE key = 'schema.v5.datasets';
        """)


def test_p0_deleted_anchor_withdraw_purges_generated_sources(tmp_path):
    p = Project.create(tmp_path / "deleted-anchor.qlx", "Deleted Anchor")
    try:
        res = datasets.import_survey(p, CSV, "survey.csv", _plan(),
                                     expected_privacy_revision=0)
        anchor_id = res["dataset"]["source_id"]
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[anchor_id])
        privacy.unlink_source(p, consent["id"], anchor_id)
        items.delete(p, anchor_id)
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM items WHERE name LIKE 'P01 - %' "
            "OR name LIKE 'P02 - %'") == 0
        assert p.scalar("SELECT COUNT(*) FROM regions") == 0
        assert p.scalar("SELECT COUNT(*) FROM dataset_rows") == 0
        assert p.scalar("SELECT COUNT(*) FROM attribute_values") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_sequential_withdrawals_keep_archive_evidence(tmp_path):
    p = Project.create(tmp_path / "sequential.qlx", "Sequential")
    try:
        res = datasets.import_survey(p, CSV, "survey.csv", _plan(),
                                     expected_privacy_revision=0)
        anchor_id = res["dataset"]["source_id"]
        ds = datasets.get_dataset(p, anchor_id)
        r1 = next(r for r in ds["rows"] if r["identifier"] == "P01")
        r2 = next(r for r in ds["rows"] if r["identifier"] == "P02")
        items.delete(p, anchor_id)
        c1 = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[r1["source_id"]])
        privacy.withdraw_consent(p, c1["id"])
        assert p.scalar("SELECT COUNT(*) FROM attribute_values WHERE item_id = ?",
                        (r1["case_id"],)) == 0
        c2 = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"],
            source_ids=[r2["source_id"]])
        privacy.withdraw_consent(p, c2["id"])
        assert p.scalar("SELECT COUNT(*) FROM attribute_values WHERE item_id = ?",
                        (r2["case_id"],)) == 0
        assert p.scalar("SELECT COUNT(*) FROM regions") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_withdrawal_scrubs_identifier_from_case_names(tmp_path):
    p = Project.create(tmp_path / "ident-case.qlx", "Ident Case")
    try:
        email = "alice@example.org"
        data = f"RespondentID,Comment\n{email},hello\n".encode()
        plan = {
            "name": "Study", "layout": "single", "id_column": 0,
            "case_policy": "create_or_link", "case_name_template": "{identifier}",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "codable", "question_text": "Comment"},
            ],
        }
        res = datasets.import_survey(p, data, "study.csv", plan,
                                     expected_privacy_revision=0)
        assert p.scalar("SELECT COUNT(*) FROM items WHERE name = ?", (email,)) == 1
        anchor_id = res["dataset"]["source_id"]
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[anchor_id])
        privacy.withdraw_consent(p, consent["id"])
        names = [r["name"] for r in p.query("SELECT name FROM items")]
        assert not any(email in n for n in names)
        assert p.self_check()["ok"] is True
    finally:
        p.close()
    # Historical deleted-response withdrawal scrubs the case name too.
    p2 = Project.create(tmp_path / "ident-hist.qlx", "Ident Hist")
    try:
        email = "bob@example.org"
        data = f"RespondentID,Comment\n{email},hello\n".encode()
        plan["layout"] = "per_response"
        res = datasets.import_survey(p2, data, "study.csv", plan,
                                     expected_privacy_revision=0)
        source_id = res["rows"][0]["source_id"]
        consent = privacy.create_consent(
            p2, participant_code="P01", purposes=["analysis"],
            source_ids=[source_id])
        privacy.unlink_source(p2, consent["id"], source_id)
        items.delete(p2, source_id)
        privacy.withdraw_consent(p2, consent["id"])
        names = [r["name"] for r in p2.query("SELECT name FROM items")]
        assert not any(email in n for n in names)
        assert p2.self_check()["ok"] is True
    finally:
        p2.close()


def test_p0_inferred_multi_select_options_purged_on_withdrawal(tmp_path):
    p = Project.create(tmp_path / "options.qlx", "Options")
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
        res = datasets.import_survey(p, b"ID,Tags,Note\nP1,SEKRET,answer\n",
                                     "s.csv", plan, expected_privacy_revision=0)
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_options WHERE label = 'SEKRET'") == 1
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[res["dataset"]["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_options WHERE label = 'SEKRET' "
            "OR value_key = 'SEKRET'") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_ignored_id_column_is_rejected(tmp_path):
    p = Project.create(tmp_path / "ignored-id.qlx", "Ignored ID")
    try:
        plan = {
            "name": "Survey", "layout": "single", "id_column": 0,
            "columns": [
                {"ordinal": 0, "role": "ignore", "name": "SecretID"},
                {"ordinal": 1, "role": "codable", "question_text": "Comment"},
            ],
        }
        with pytest.raises(ValueError, match="id_column cannot be an ignored"):
            datasets.import_survey(p, b"SecretID,Comment\nSECRET,hello\n",
                                   "s.csv", plan, expected_privacy_revision=0)
        assert p.scalar("SELECT COUNT(*) FROM items") == 0
        assert p.scalar("SELECT COUNT(*) FROM datasets") == 0
    finally:
        p.close()


def test_p1_distinct_respondents_across_imports_do_not_overwrite(tmp_path):
    p = Project.create(tmp_path / "cross-import.qlx", "Cross Import")
    try:
        plan = {
            "name": "Study", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link", "case_name_template": "{name}",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "codable", "question_text": "ID"},
                {"ordinal": 1, "role": "codable", "question_text": "Comment"},
            ],
        }
        r1 = datasets.import_survey(p, b"ID,Comment\nP1,first\n", "s.csv", plan,
                                    expected_privacy_revision=0)
        r2 = datasets.import_survey(p, b"ID,Comment\nP2,second\n", "s.csv", plan,
                                    expected_privacy_revision=0)
        assert p.scalar("SELECT COUNT(*) FROM items WHERE type='case'") == 2
        assert r1["rows"][0]["case_id"] != r2["rows"][0]["case_id"]
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_repeat_import_links_existing_cases_and_numeric_ids(tmp_path):
    p = Project.create(tmp_path / "repeat.qlx", "Repeat")
    try:
        plan = {
            "name": "Study", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link", "case_name_template": "{name}",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "data_type": "integer",
                 "attribute_name": "ID"},
                {"ordinal": 1, "role": "codable", "question_text": "Comment"},
            ],
        }
        data = b"ID,Comment\n101,hello\n102,world\n"
        first = datasets.import_survey(p, data, "s.csv", plan,
                                       expected_privacy_revision=0)
        assert first["counts"]["cases_created"] == 2
        first_cases = {r["identifier"]: r["case_id"] for r in first["rows"]}
        attr = p.query_one("SELECT id FROM attributes WHERE name='ID'")["id"]
        id_values = {r["value_text"] for r in p.query(
            "SELECT value_text FROM attribute_values WHERE attribute_id=?",
            (attr,))}
        assert id_values == {"101", "102"}
        second = datasets.import_survey(p, data, "s.csv", plan,
                                        expected_privacy_revision=0)
        assert second["counts"]["cases_created"] == 0
        assert second["counts"]["cases_linked"] == 2
        assert p.scalar("SELECT COUNT(*) FROM items WHERE type='case'") == 2
        second_cases = {r["identifier"]: r["case_id"] for r in second["rows"]}
        assert second_cases == first_cases
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_withdrawal_preserves_unrelated_case_attribute(tmp_path):
    p = Project.create(tmp_path / "unrelated-attr.qlx", "Unrelated Attr")
    try:
        res = datasets.import_survey(p, CSV, "survey.csv", _plan(),
                                     expected_privacy_revision=0)
        ds = datasets.get_dataset(p, res["dataset"]["source_id"])
        row = next(r for r in ds["rows"] if r["identifier"] == "P01")
        cls = cases.create_classification(p, "Clinical", kind="case")
        attr = cases.create_attribute(p, cls["id"], "Score", data_type="number")
        cases.set_value(p, attr["id"], row["case_id"], 5)
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[row["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_values WHERE attribute_id = ? "
            "AND item_id = ?", (attr["id"], row["case_id"])) == 1
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_values WHERE item_id = ? "
            "AND attribute_id != ?", (row["case_id"], attr["id"])) == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_legacy_framework_evidence_does_not_hide_survey_damage(tmp_path):
    path = tmp_path / "legacy-survey.qlx"
    p = Project.create(path, "Legacy Survey")
    try:
        datasets.import_survey(p, CSV, "survey.csv", _plan(),
                               expected_privacy_revision=0)
    finally:
        p.close()
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        _drop_dataset_schema(conn)
        conn.executescript(
            """
            DROP INDEX IF EXISTS idx_fw_summaries_col;
            DROP INDEX IF EXISTS idx_fw_summaries_updated;
            DROP TABLE IF EXISTS framework_summary_links;
            DROP TABLE IF EXISTS framework_summaries;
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
        restore_backup(path, tmp_path / "restored.qlx")


def test_p1_plain_csv_dataset_metadata_upgrades_as_pre_dataset_v5(tmp_path):
    path = tmp_path / "plain-csv.qlx"
    csv_path = tmp_path / "people.csv"
    csv_path.write_bytes(b"Name,Age\nAlice,30\n")
    p = Project.create(path, "Plain CSV")
    try:
        src = sources.import_file(p, csv_path)
        assert src["metadata"]["dataset"] is True
        assert "layout" not in src["metadata"]
    finally:
        p.close()
    conn = sqlite3.connect(path)
    try:
        _drop_dataset_schema(conn)
        assert db._v5_missing_additive(conn) is True
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match="older v5 build"):
        Project.open(path, readonly=True)
    p = Project.open(path)
    try:
        assert p.scalar("SELECT COUNT(*) FROM datasets") == 0
        assert p.scalar("SELECT COUNT(*) FROM sources") == 1
        assert p.self_check()["ok"] is True
    finally:
        p.close()
