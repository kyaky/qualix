"""Regression tests for the seventh dataset/source-blob Codex re-audit."""

from __future__ import annotations

import sqlite3

import pytest

from qualix.db import Project
from qualix.services import audit, cases, datasets, items, privacy, privacy_guard, sources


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


def _withdraw_unrelated(p):
    src = sources.add_text(p, "Unrelated", "unrelated text")
    consent = privacy.create_consent(
        p, participant_code="UNREL", purposes=["analysis"],
        source_ids=[src["item_id"]])
    privacy.withdraw_consent(p, consent["id"])


def test_p0_event_redaction_preserves_surviving_provenance(tmp_path):
    path = tmp_path / "survive-provenance.qlx"
    p = Project.create(path, "Survive Provenance")
    try:
        plan = {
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
        res = datasets.import_survey(
            p, b"ID,Tag,Note\nP01,FIRSTPRIVATE,one\nP02,SECONDPRIVATE,two\n",
            "s.csv", plan, expected_privacy_revision=0)
        r1 = next(r for r in res["rows"] if r["identifier"] == "P01")
        r2 = next(r for r in res["rows"] if r["identifier"] == "P02")
        c1 = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[r1["source_id"]])
        privacy.withdraw_consent(p, c1["id"])
        events = "\n".join(r["detail"] or "" for r in p.query(
            "SELECT detail FROM event_log"))
        assert "FIRSTPRIVATE" not in events
        assert "SECONDPRIVATE" in events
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
        labels = {r["label"] for r in p.query(
            "SELECT label FROM dataset_inferred_options")}
        assert "SECONDPRIVATE" in labels
        c2 = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"],
            source_ids=[r2["source_id"]])
        privacy.withdraw_consent(p, c2["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_options WHERE "
            "label='SECONDPRIVATE' OR value_key='SECONDPRIVATE'") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_event_fallback_covers_attributes_missing_from_new_journal(tmp_path):
    path = tmp_path / "old-and-new.qlx"
    p = Project.create(path, "Old And New")
    try:
        plan_a = {
            "name": "Survey A", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "classifying", "data_type": "single_select",
                 "attribute_name": "TagA"},
                {"ordinal": 2, "role": "codable"},
            ],
        }
        first = datasets.import_survey(p, b"ID,TagA,Note\nP01,SECRET,one\n",
                                       "s.csv", plan_a, expected_privacy_revision=0)
        source1 = first["rows"][0]["source_id"]
        _withdraw_unrelated(p)
        plan_b = {
            "name": "Survey B", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "classifying", "data_type": "single_select",
                 "attribute_name": "TagB"},
                {"ordinal": 2, "role": "codable"},
            ],
        }
        rev = privacy_guard.privacy_revision(p)
        datasets.import_survey(p, b"ID,TagB,Note\nP02,THIRD,two\n",
                               "s.csv", plan_b, expected_privacy_revision=rev)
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
        labels = {r["label"] for r in p.query(
            "SELECT label FROM dataset_inferred_options")}
        assert {"SECRET", "THIRD"} <= labels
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


def test_p0_event_fallback_honors_undone_explicit_via_undo_snapshot(tmp_path):
    path = tmp_path / "undo-snapshot.qlx"
    p = Project.create(path, "Undo Snapshot")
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
        source1 = first["rows"][0]["source_id"]
        _withdraw_unrelated(p)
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


def test_p1_event_fallback_does_not_mark_existing_explicit_inferred(tmp_path):
    path = tmp_path / "explicit-existing.qlx"
    p = Project.create(path, "Explicit Existing")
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
        first = datasets.import_survey(p, b"ID,Age,Note\nP01,30-39,one\n",
                                       "s.csv", explicit, expected_privacy_revision=0)
        first_source = first["rows"][0]["source_id"]
        inferred = {**explicit, "columns": [
            {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
            {"ordinal": 1, "role": "classifying", "data_type": "single_select",
             "attribute_name": "Age Group"},
            {"ordinal": 2, "role": "codable"},
        ]}
        second = datasets.import_survey(
            p, b"ID,Age,Note\nP02,40-49,two\nP03,OTHER,three\n",
            "s.csv", inferred, expected_privacy_revision=0)
        source_p02 = next(r for r in second["rows"]
                          if r["identifier"] == "P02")["source_id"]
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[first_source])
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
        labels = {r["label"] for r in p.query(
            "SELECT label FROM dataset_inferred_options")}
        assert "OTHER" in labels and "40-49" not in labels
        consent2 = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"],
            source_ids=[source_p02])
        privacy.withdraw_consent(p, consent2["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_options WHERE label='40-49'") == 1
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_zero_write_survey_keeps_valid_tracking_marker(tmp_path):
    path = tmp_path / "zero-write.qlx"
    p = Project.create(path, "Zero Write")
    try:
        cls = cases.create_classification(p, "Survey respondents", kind="case")
        age = cases.create_attribute(p, cls["id"], "Age Group", data_type="text")
        case = cases.create_case(p, "P1")
        cases.assign(p, cls["id"], case["id"])
        cases.set_value(p, age["id"], case["id"], "original value")
        plan = {
            "name": "Survey", "layout": "per_response", "id_column": 0,
            "case_policy": "skip_existing", "case_name_template": "{identifier}",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "codable", "question_text": "ID"},
                {"ordinal": 1, "role": "classifying", "attribute_name": "Age Group"},
                {"ordinal": 2, "role": "codable"},
            ],
        }
        res = datasets.import_survey(
            p, b"ID,Age,Note\nP1,new value,hello\n", "s.csv", plan,
            expected_privacy_revision=0)
        source_id = res["rows"][0]["source_id"]
        assert p.scalar("SELECT COUNT(*) FROM dataset_row_attributes") == 0
        _withdraw_unrelated(p)  # clears survey journal entries
    finally:
        p.close()
    conn = sqlite3.connect(path)
    try:
        conn.execute("DROP TABLE dataset_inferred_options")
        conn.commit()
    finally:
        conn.close()
    p = Project.open(path)
    try:
        assert p.scalar("SELECT COUNT(*) FROM dataset_value_tracking") == 1
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[source_id])
        privacy.withdraw_consent(p, consent["id"])
        vals = [r["value_text"] for r in p.query(
            "SELECT value_text FROM attribute_values WHERE attribute_id = ? "
            "AND item_id = ?", (age["id"], case["id"]))]
        assert vals == ["original value"]
        assert p.self_check()["ok"] is True
    finally:
        p.close()
