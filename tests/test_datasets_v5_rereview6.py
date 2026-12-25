"""Regression tests for the sixth dataset/source-blob Codex re-audit."""

from __future__ import annotations

import sqlite3

import pytest

from qualix.db import Project
from qualix.services import audit, datasets, items, privacy, sources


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


def test_p0_identifier_scrub_terminates_on_prefix_matching_redacted(tmp_path):
    p = Project.create(tmp_path / "red-loop.qlx", "Red Loop")
    try:
        plan = {
            "name": "Study", "layout": "single", "id_column": 0,
            "case_policy": "create_or_link",
            "case_name_template": "Patient{identifier}",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "codable", "question_text": "Comment"},
            ],
        }
        res = datasets.import_survey(
            p, b"ID,Comment\nred123,hello\n", "study.csv", plan,
            expected_privacy_revision=0)
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[res["dataset"]["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
        names = [r["name"] for r in p.query("SELECT name FROM items")]
        assert all(len(n) < 200 for n in names)
        assert not any("red123" in n for n in names)
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_withdrawn_inferred_label_scrubbed_from_events_and_migration(tmp_path):
    path = tmp_path / "event-leak.qlx"
    p = Project.create(path, "Event Leak")
    try:
        plan = {
            "name": "Survey", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "classifying", "data_type": "single_select",
                 "attribute_name": "Diagnosis"},
                {"ordinal": 2, "role": "codable"},
            ],
        }
        res = datasets.import_survey(
            p, b"ID,Diagnosis,Note\nP1,CONFIDENTIAL-DIAGNOSIS-12345,answer\n",
            "s.csv", plan, expected_privacy_revision=0)
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[res["rows"][0]["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
        events = "\n".join(r["detail"] or "" for r in p.query(
            "SELECT detail FROM event_log"))
        assert "CONFIDENTIAL-DIAGNOSIS-12345" not in events
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_options WHERE "
            "label LIKE '%CONFIDENTIAL%'") == 0
    finally:
        p.close()
    conn = sqlite3.connect(path)
    try:
        conn.execute("DROP TABLE dataset_row_attributes")
        conn.commit()
    finally:
        conn.close()
    p = Project.open(path)
    try:
        assert p.scalar(
            "SELECT COUNT(*) FROM dataset_inferred_options WHERE "
            "label LIKE '%CONFIDENTIAL%'") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_partial_migration_clears_stale_tracking_markers(tmp_path):
    path = tmp_path / "stale-tracking.qlx"
    p = Project.create(path, "Stale Tracking")
    try:
        plan = {
            "name": "Survey", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "classifying", "data_type": "single_select",
                 "choices": ["30-39", "40-49"], "attribute_name": "Age Group"},
                {"ordinal": 2, "role": "codable"},
            ],
        }
        data = b"ID,Age,Note\nP01,30-39,one\nP02,40-49,two\n"
        res = datasets.import_survey(p, data, "s.csv", plan,
                                     expected_privacy_revision=0)
        r1 = next(r for r in res["rows"] if r["identifier"] == "P01")
        r2 = next(r for r in res["rows"] if r["identifier"] == "P02")
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[r1["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
    finally:
        p.close()
    conn = sqlite3.connect(path)
    try:
        conn.execute("DROP TABLE dataset_row_attributes")
        conn.commit()
    finally:
        conn.close()
    p = Project.open(path)
    try:
        assert p.scalar("SELECT COUNT(*) FROM dataset_value_tracking") == 0
        consent2 = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"],
            source_ids=[r2["source_id"]])
        privacy.withdraw_consent(p, consent2["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_values WHERE item_id = ?",
            (r2["case_id"],)) == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_migration_honors_undone_explicit_configuration(tmp_path):
    path = tmp_path / "undone-explicit.qlx"
    p = Project.create(path, "Undone Explicit")
    try:
        base = {
            "name": "Survey", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "classifying", "data_type": "single_select",
                 "attribute_name": "Tag"},
                {"ordinal": 2, "role": "codable"},
            ],
        }
        first = datasets.import_survey(p, b"ID,Tag,Note\nP01,SECRET,one\n",
                                       "s.csv", base, expected_privacy_revision=0)
        explicit = {**base, "columns": [
            {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
            {"ordinal": 1, "role": "classifying", "data_type": "single_select",
             "choices": ["SECRET", "OTHER"], "attribute_name": "Tag"},
            {"ordinal": 2, "role": "codable"},
        ]}
        datasets.import_survey(p, b"ID,Tag,Note\nP02,OTHER,two\n",
                               "s.csv", explicit, expected_privacy_revision=0)
        audit.undo_last(p)
        assert p.scalar(
            "SELECT COUNT(*) FROM dataset_inferred_options WHERE label='SECRET'") == 1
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
        assert p.scalar(
            "SELECT COUNT(*) FROM dataset_inferred_options WHERE label='SECRET'") == 1
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[source1])
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_options WHERE label='SECRET' "
            "OR value_key='SECRET'") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_migration_keeps_existing_explicit_choices_explicit(tmp_path):
    path = tmp_path / "mixed-explicit.qlx"
    p = Project.create(path, "Mixed Explicit")
    try:
        explicit = {
            "name": "Survey", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "classifying", "data_type": "single_select",
                 "choices": ["30-39", "40-49"], "attribute_name": "Age Group"},
                {"ordinal": 2, "role": "codable"},
            ],
        }
        datasets.import_survey(p, b"ID,Age,Note\nP01,30-39,one\n",
                               "s.csv", explicit, expected_privacy_revision=0)
        inferred = {**explicit, "columns": [
            {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
            {"ordinal": 1, "role": "classifying", "data_type": "single_select",
             "attribute_name": "Age Group"},
            {"ordinal": 2, "role": "codable"},
        ]}
        res = datasets.import_survey(
            p, b"ID,Age,Note\nP02,40-49,two\nP03,OTHER,three\n",
            "s.csv", inferred, expected_privacy_revision=0)
        source_p02 = next(r for r in res["rows"]
                          if r["identifier"] == "P02")["source_id"]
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
        inferred_labels = {r["label"] for r in p.query(
            "SELECT label FROM dataset_inferred_options")}
        assert "OTHER" in inferred_labels
        assert "40-49" not in inferred_labels
        consent = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"],
            source_ids=[source_p02])
        privacy.withdraw_consent(p, consent["id"])
        labels = {r["label"] for r in p.query(
            "SELECT label FROM attribute_options WHERE label IN ('30-39','40-49')")}
        assert labels == {"30-39", "40-49"}
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_migration_case_insensitive_explicit_revocation(tmp_path):
    path = tmp_path / "case-revoke.qlx"
    p = Project.create(path, "Case Revoke")
    try:
        base = {
            "name": "Survey", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "classifying", "data_type": "single_select",
                 "attribute_name": "Tag"},
                {"ordinal": 2, "role": "codable"},
            ],
        }
        first = datasets.import_survey(p, b"ID,Tag,Note\nP01,SECRET,one\n",
                                       "s.csv", base, expected_privacy_revision=0)
        explicit = {**base, "columns": [
            {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
            {"ordinal": 1, "role": "classifying", "data_type": "single_select",
             "choices": ["secret", "OTHER"], "attribute_name": "Tag"},
            {"ordinal": 2, "role": "codable"},
        ]}
        datasets.import_survey(p, b"ID,Tag,Note\nP02,OTHER,two\n",
                               "s.csv", explicit, expected_privacy_revision=0)
        assert p.scalar(
            "SELECT COUNT(*) FROM dataset_inferred_options WHERE "
            "label='SECRET'") == 0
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
        assert p.scalar(
            "SELECT COUNT(*) FROM dataset_inferred_options WHERE "
            "label='SECRET'") == 0
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[source1])
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_options WHERE label='SECRET' "
            "OR value_key='SECRET'") == 1
        assert p.self_check()["ok"] is True
    finally:
        p.close()
