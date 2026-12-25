"""Regression tests for the eighth dataset/source-blob Codex re-audit."""

from __future__ import annotations

import sqlite3

import pytest

from qualix.db import Project
from qualix.services import (audit, cases, datasets, items, privacy,
                             privacy_guard, sources)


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


def test_p0_older_and_new_provenance_same_attribute_both_restored(tmp_path):
    path = tmp_path / "same-attr.qlx"
    p = Project.create(path, "Same Attr")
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
        first = datasets.import_survey(p, b"ID,Tag,Note\nP01,SECRET,one\n",
                                       "s.csv", plan, expected_privacy_revision=0)
        source1 = first["rows"][0]["source_id"]
        _withdraw_unrelated(p)
        rev = privacy_guard.privacy_revision(p)
        datasets.import_survey(p, b"ID,Tag,Note\nP02,THIRD,two\n",
                               "s.csv", plan, expected_privacy_revision=rev)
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


def test_p0_overlapping_labels_preserve_surviving_provenance(tmp_path):
    path = tmp_path / "overlap.qlx"
    p = Project.create(path, "Overlap")
    try:
        plan = {
            "name": "Survey", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "classifying", "data_type": "single_select",
                 "attribute_name": "Place"},
                {"ordinal": 2, "role": "codable"},
            ],
        }
        res = datasets.import_survey(
            p, b"ID,Place,Note\nP01,North,one\nP02,North Sydney,two\n",
            "s.csv", plan, expected_privacy_revision=0)
        r1 = res["rows"][0]
        r2 = res["rows"][1]
        c1 = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[r1["source_id"]])
        privacy.withdraw_consent(p, c1["id"])
        events = "\n".join(r["detail"] or "" for r in p.query(
            "SELECT detail FROM event_log"))
        assert "North Sydney" in events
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
        assert "North Sydney" in labels
        c2 = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"],
            source_ids=[r2["source_id"]])
        privacy.withdraw_consent(p, c2["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_options WHERE "
            "label='North Sydney' OR value_key='North Sydney'") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_json_shaped_label_scrubbed_from_events_and_redo_snapshot(tmp_path):
    p = Project.create(tmp_path / "json-label.qlx", "JSON Label")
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
            p, b'ID,Tag,Note\nP01,"[123456789]",hello\n', "s.csv", plan,
            expected_privacy_revision=0)
        audit.undo_last(p)
        audit.redo_last(p)
        source_id = res["rows"][0]["source_id"]
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[source_id])
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_options WHERE "
            "label='[123456789]' OR value_key='[123456789]'") == 0
        events = "\n".join(r["detail"] or "" for r in p.query(
            "SELECT detail FROM event_log"))
        assert "[123456789]" not in events
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_deleted_classification_still_scrubs_option_events(tmp_path):
    p = Project.create(tmp_path / "deleted-cls-opt.qlx", "Deleted Cls Opt")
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
        first = datasets.import_survey(
            p, b"ID,Tag,Note\nP01,PRIVATESECRET,hello\n", "s.csv", plan,
            expected_privacy_revision=0)
        source_id = first["rows"][0]["source_id"]
        audit.undo_last(p)
        audit.redo_last(p)
        cls_id = p.query_one(
            "SELECT classification_id FROM attributes WHERE name='Tag'")[
            "classification_id"]
        items.delete(p, cls_id)
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[source_id])
        privacy.withdraw_consent(p, consent["id"])
        events = "\n".join(r["detail"] or "" for r in p.query(
            "SELECT detail FROM event_log"))
        assert "PRIVATESECRET" not in events
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_missing_tracking_table_keeps_zero_write_marker(tmp_path):
    path = tmp_path / "zero-write-track.qlx"
    p = Project.create(path, "Zero Write Track")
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
        _withdraw_unrelated(p)
    finally:
        p.close()
    conn = sqlite3.connect(path)
    try:
        conn.execute("DROP TABLE dataset_value_tracking")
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
