"""Regression tests for the fourth dataset/source-blob Codex re-audit."""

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


def test_p0_skipped_survey_value_inferred_option_is_purged(tmp_path):
    p = Project.create(tmp_path / "skip-leak.qlx", "Skip Leak")
    try:
        cls = cases.create_classification(p, "Survey respondents", kind="case")
        attr = cases.create_attribute(
            p, cls["id"], "Tags", data_type="single_select")
        case = cases.create_case(p, "P1")
        cases.assign(p, cls["id"], case["id"])
        cases.set_value(p, attr["id"], case["id"], "OLD VALUE")
        plan = {
            "name": "Survey", "layout": "per_response", "id_column": 0,
            "case_policy": "skip_existing", "case_name_template": "{identifier}",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "classifying", "data_type": "single_select",
                 "attribute_name": "Tags"},
                {"ordinal": 2, "role": "codable"},
            ],
        }
        res = datasets.import_survey(
            p, b"ID,Tags,Note\nP1,SECRET,hello\n", "s.csv", plan,
            expected_privacy_revision=0)
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_options WHERE label='SECRET'") == 1
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[res["dataset"]["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_options WHERE label='SECRET' "
            "OR value_key='SECRET'") == 0
        assert p.scalar(
            "SELECT COUNT(*) FROM dataset_inferred_options WHERE label='SECRET'") == 0
        vals = [r["value_text"] for r in p.query(
            "SELECT value_text FROM attribute_values WHERE attribute_id = ? "
            "AND item_id = ?", (attr["id"], case["id"]))]
        assert "OLD VALUE" in vals
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_upgraded_deleted_anchor_backfills_inferred_options(tmp_path):
    path = tmp_path / "upgrade-deleted.qlx"
    p = Project.create(path, "Upgrade Deleted")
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
        anchor_id = res["dataset"]["source_id"]
        source_id = res["rows"][0]["source_id"]
        items.delete(p, anchor_id)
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


def test_p0_truncated_case_name_scrubs_partial_identifier(tmp_path):
    p = Project.create(tmp_path / "truncated.qlx", "Truncated")
    try:
        identifier = "PATIENT123456789"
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
            p, f"ID,Comment\n{identifier},hello\n".encode(), "study.csv", plan,
            expected_privacy_revision=0)
        before = p.scalar("SELECT name FROM items WHERE type='case'")
        assert "PATIENT123" in before and len(before) == 200
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[res["dataset"]["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
        names = [r["name"] for r in p.query("SELECT name FROM items")]
        assert not any("PATIENT123" in n or identifier in n for n in names)
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_previous_layout_missing_only_row_tracking_upgrades(tmp_path):
    path = tmp_path / "prev-row.qlx"
    p = Project.create(path, "Prev Row")
    try:
        res = datasets.import_survey(p, CSV, "survey.csv", _plan(),
                                     expected_privacy_revision=0)
        anchor_id = res["dataset"]["source_id"]
    finally:
        p.close()
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            "DROP TABLE dataset_row_attributes; DROP TABLE dataset_value_tracking;")
        assert db._v5_missing_additive(conn) is True
        conn.commit()
    finally:
        conn.close()
    p = Project.open(path)
    try:
        assert p.scalar("SELECT COUNT(*) FROM dataset_row_attributes") > 0
        assert p.scalar("SELECT COUNT(*) FROM dataset_value_tracking") > 0
        assert p.self_check()["ok"] is True
        # A new import works after repair.
        r2 = datasets.import_survey(p, b"ID,Age,Comment\nP03,30-39,ok\n",
                                    "survey.csv", _plan(),
                                    expected_privacy_revision=0)
        assert r2["counts"]["rows"] == 1
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[anchor_id])
        privacy.withdraw_consent(p, consent["id"])
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_upgrade_keeps_explicit_options(tmp_path):
    path = tmp_path / "upgrade-explicit.qlx"
    p = Project.create(path, "Upgrade Explicit")
    try:
        res = datasets.import_survey(p, CSV, "survey.csv", _plan(),
                                     expected_privacy_revision=0)
        source_id = res["rows"][0]["source_id"]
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
            source_ids=[source_id])
        privacy.withdraw_consent(p, consent["id"])
        labels = {r["label"] for r in p.query(
            "SELECT label FROM attribute_options WHERE label IN ('30-39','40-49')")}
        assert labels == {"30-39", "40-49"}
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_withdrawing_older_response_keeps_newer_value(tmp_path):
    p = Project.create(tmp_path / "newer-value.qlx", "Newer Value")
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
        age_attr = p.query_one("SELECT id FROM attributes WHERE name='Age Group'")["id"]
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


def test_p1_upgraded_skip_existing_preserves_independent_value(tmp_path):
    path = tmp_path / "upgrade-skip.qlx"
    p = Project.create(path, "Upgrade Skip")
    try:
        cls = cases.create_classification(p, "Survey respondents", kind="case")
        age_attr = cases.create_attribute(p, cls["id"], "Age Group", data_type="text")
        case = cases.create_case(p, "P1")
        cases.assign(p, cls["id"], case["id"])
        cases.set_value(p, age_attr["id"], case["id"], "original value")
        plan = {
            "name": "Survey", "layout": "per_response", "id_column": 0,
            "case_policy": "skip_existing", "case_name_template": "{identifier}",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "Respondent ID"},
                {"ordinal": 1, "role": "classifying", "attribute_name": "Age Group"},
                {"ordinal": 2, "role": "codable", "question_text": "Comment"},
            ],
        }
        res = datasets.import_survey(
            p, b"ID,Age,Comment\nP1,new value,hello\n", "s.csv", plan,
            expected_privacy_revision=0)
        source_id = res["rows"][0]["source_id"]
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
        assert p.scalar("SELECT COUNT(*) FROM dataset_value_tracking") > 0
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[source_id])
        privacy.withdraw_consent(p, consent["id"])
        vals = [r["value_text"] for r in p.query(
            "SELECT value_text FROM attribute_values WHERE attribute_id = ? "
            "AND item_id = ?", (age_attr["id"], case["id"]))]
        assert vals == ["original value"]
        assert p.self_check()["ok"] is True
    finally:
        p.close()
