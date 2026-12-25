"""Regression tests for the fifth dataset/source-blob Codex re-audit."""

from __future__ import annotations

import sqlite3

import pytest

from qualix import db
from qualix.db import Project
from qualix.services import cases, datasets, items, privacy, sources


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


def _drop_new_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        DROP INDEX IF EXISTS idx_ds_row_history_source;
        DROP INDEX IF EXISTS idx_ds_row_history_case;
        DROP INDEX IF EXISTS idx_ds_col_history_attr;
        DROP TABLE IF EXISTS dataset_row_history;
        DROP TABLE IF EXISTS dataset_column_history;
        DROP TABLE IF EXISTS dataset_row_attributes;
        DROP TABLE IF EXISTS dataset_value_tracking;
        DROP TABLE IF EXISTS dataset_inferred_options;
        """)


def test_p0_old_three_column_row_attributes_schema_upgrades(tmp_path):
    path = tmp_path / "old-row-attrs.qlx"
    p = Project.create(path, "Old Row Attrs")
    try:
        res = datasets.import_survey(p, CSV, "survey.csv", _plan(),
                                     expected_privacy_revision=0)
        source_id = res["rows"][0]["source_id"]
        case_id = res["rows"][0]["case_id"]
        age_attr = p.query_one(
            "SELECT id FROM attributes WHERE name='Age Group'")["id"]
    finally:
        p.close()
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE row_attrs_old (
                dataset_id TEXT NOT NULL, row_index INTEGER NOT NULL,
                attribute_id TEXT NOT NULL,
                PRIMARY KEY (dataset_id, row_index, attribute_id));
            INSERT INTO row_attrs_old
            SELECT DISTINCT dataset_id, row_index, attribute_id
            FROM dataset_row_attributes;
            DROP TABLE dataset_row_attributes;
            ALTER TABLE row_attrs_old RENAME TO dataset_row_attributes;
            """)
        assert db._v5_missing_additive(conn) is True
        conn.commit()
    finally:
        conn.close()
    p = Project.open(path)
    try:
        cols = {r["name"] for r in p.query(
            "PRAGMA table_info('dataset_row_attributes')")}
        assert "value_id" in cols
        assert p.self_check()["ok"] is True
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[source_id])
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_values WHERE attribute_id = ? "
            "AND item_id = ?", (age_attr, case_id)) == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_upgrade_without_journal_evidence_does_not_mark_tracked(tmp_path):
    path = tmp_path / "no-journal.qlx"
    p = Project.create(path, "No Journal")
    try:
        res = datasets.import_survey(p, CSV, "survey.csv", _plan(),
                                     expected_privacy_revision=0)
        r1 = next(r for r in res["rows"] if r["identifier"] == "P01")
        r2 = next(r for r in res["rows"] if r["identifier"] == "P02")
        c1 = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[r1["source_id"]])
        privacy.withdraw_consent(p, c1["id"])
    finally:
        p.close()
    conn = sqlite3.connect(path)
    try:
        conn.execute("DROP TABLE dataset_row_attributes")
        conn.execute("DROP TABLE dataset_value_tracking")
        conn.commit()
    finally:
        conn.close()
    p = Project.open(path)
    try:
        assert p.self_check()["ok"] is True
        c2 = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"],
            source_ids=[r2["source_id"]])
        privacy.withdraw_consent(p, c2["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_values WHERE item_id = ?",
            (r2["case_id"],)) == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_preprovenance_project_restores_inferred_from_event_log(tmp_path):
    path = tmp_path / "preprov.qlx"
    p = Project.create(path, "Preprov")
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
        res = datasets.import_survey(p, b"ID,Tags,Note\nP1,SECRET,answer\n",
                                     "s.csv", plan, expected_privacy_revision=0)
        source_id = res["rows"][0]["source_id"]
    finally:
        p.close()
    conn = sqlite3.connect(path)
    try:
        _drop_new_tables(conn)
        # Simulate an older build that did not journal provenance operations.
        for row in conn.execute(
                "SELECT id, command_type FROM command_journal").fetchall():
            pass
        conn.execute(
            "DELETE FROM command_journal WHERE command_type = 'survey.import'")
        conn.commit()
    finally:
        conn.close()
    p = Project.open(path)
    try:
        assert p.scalar(
            "SELECT COUNT(*) FROM dataset_inferred_options WHERE label='SECRET'") == 1
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[source_id])
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_options WHERE label='SECRET' "
            "OR value_key='SECRET'") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_truncated_identifier_occurrences_and_long_prefixes_scrubbed(tmp_path):
    p = Project.create(tmp_path / "trunc-multi.qlx", "Trunc Multi")
    try:
        identifier = "PATIENT123456789"
        template = "{identifier}" + "X" * 174 + "{identifier}"
        plan = {
            "name": "Study", "layout": "single", "id_column": 0,
            "case_policy": "create_or_link", "case_name_template": template,
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "codable", "question_text": "Comment"},
            ],
        }
        res = datasets.import_survey(
            p, f"ID,Comment\n{identifier},hello\n".encode(), "study.csv", plan,
            expected_privacy_revision=0)
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[res["dataset"]["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
        names = [r["name"] for r in p.query("SELECT name FROM items")]
        assert not any("PATIENT" in n for n in names)
        assert p.self_check()["ok"] is True
    finally:
        p.close()
    # Long identifiers (>64 chars) truncated inside the identifier.
    p2 = Project.create(tmp_path / "trunc-long.qlx", "Trunc Long")
    try:
        ident = "Z" * 40 + "SECRETTAIL1234567890"
        template = "X" * 190 + "{identifier}"
        plan = {
            "name": "Study", "layout": "single", "id_column": 0,
            "case_policy": "create_or_link", "case_name_template": template,
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "codable", "question_text": "Comment"},
            ],
        }
        res = datasets.import_survey(
            p2, f"ID,Comment\n{ident},hello\n".encode(), "study.csv", plan,
            expected_privacy_revision=0)
        consent = privacy.create_consent(
            p2, participant_code="P01", purposes=["analysis"],
            source_ids=[res["dataset"]["source_id"]])
        privacy.withdraw_consent(p2, consent["id"])
        names = [r["name"] for r in p2.query("SELECT name FROM items")]
        assert not any("ZZZZ" in n for n in names)
        assert p2.self_check()["ok"] is True
    finally:
        p2.close()


def test_p1_upgrade_assigns_values_to_correct_response(tmp_path):
    path = tmp_path / "upgrade-values.qlx"
    p = Project.create(path, "Upgrade Values")
    try:
        plan = {
            "name": "Survey", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link", "case_name_template": "{identifier}",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "classifying", "data_type": "single_select",
                 "choices": ["30-39", "40-49"], "attribute_name": "Age Group"},
                {"ordinal": 2, "role": "codable"},
            ],
        }
        first = datasets.import_survey(p, b"ID,Age,Note\nP01,30-39,first\n",
                                       "s.csv", plan, expected_privacy_revision=0)
        second = datasets.import_survey(p, b"ID,Age,Note\nP01,40-49,second\n",
                                        "s.csv", plan, expected_privacy_revision=0)
        source1 = first["rows"][0]["source_id"]
        source2 = second["rows"][0]["source_id"]
        case_id = first["rows"][0]["case_id"]
        age_attr = p.query_one(
            "SELECT id FROM attributes WHERE name='Age Group'")["id"]
    finally:
        p.close()
    conn = sqlite3.connect(path)
    try:
        _drop_new_tables(conn)
        conn.commit()
    finally:
        conn.close()
    p = Project.open(path)
    try:
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[source1])
        privacy.withdraw_consent(p, consent["id"])
        assert sources.get(p, source1) is None
        assert sources.get(p, source2) is not None
        vals = [r["value_text"] for r in p.query(
            "SELECT value_text FROM attribute_values WHERE attribute_id = ? "
            "AND item_id = ?", (age_attr, case_id))]
        assert vals == ["40-49"]
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_upgrade_does_not_resurrect_revoked_inferred_options(tmp_path):
    path = tmp_path / "upgrade-revoked.qlx"
    p = Project.create(path, "Upgrade Revoked")
    try:
        base = {
            "name": "Survey", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "classifying", "data_type": "single_select",
                 "attribute_name": "Age Group"},
                {"ordinal": 2, "role": "codable"},
            ],
        }
        first = datasets.import_survey(p, b"ID,Age,Note\nP01,30-39,one\n",
                                       "s.csv", base, expected_privacy_revision=0)
        explicit = {**base, "columns": [
            {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
            {"ordinal": 1, "role": "classifying", "data_type": "single_select",
             "choices": ["30-39", "40-49"], "attribute_name": "Age Group"},
            {"ordinal": 2, "role": "codable"},
        ]}
        datasets.import_survey(p, b"ID,Age,Note\nP02,40-49,two\n",
                               "s.csv", explicit, expected_privacy_revision=0)
        source1 = first["rows"][0]["source_id"]
    finally:
        p.close()
    conn = sqlite3.connect(path)
    try:
        _drop_new_tables(conn)
        conn.commit()
    finally:
        conn.close()
    p = Project.open(path)
    try:
        assert p.scalar("SELECT COUNT(*) FROM dataset_inferred_options") == 0
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[source1])
        privacy.withdraw_consent(p, consent["id"])
        labels = {r["label"] for r in p.query(
            "SELECT label FROM attribute_options WHERE label IN ('30-39','40-49')")}
        assert labels == {"30-39", "40-49"}
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_deleted_classification_does_not_block_upgrade(tmp_path):
    path = tmp_path / "deleted-cls-upgrade.qlx"
    p = Project.create(path, "Deleted Cls Upgrade")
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
        datasets.import_survey(p, b"ID,Tags,Note\nP1,SECRET,answer\n",
                               "s.csv", plan, expected_privacy_revision=0)
        cls_id = p.query_one(
            "SELECT classification_id FROM attributes WHERE name='Tags'")[
            "classification_id"]
        items.delete(p, cls_id)
    finally:
        p.close()
    conn = sqlite3.connect(path)
    try:
        _drop_new_tables(conn)
        conn.commit()
    finally:
        conn.close()
    p = Project.open(path)
    try:
        assert p.self_check()["ok"] is True
        assert p.scalar("SELECT COUNT(*) FROM dataset_inferred_options") == 0
    finally:
        p.close()
