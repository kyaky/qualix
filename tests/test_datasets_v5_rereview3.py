"""Regression tests for the third dataset/source-blob Codex re-audit."""

from __future__ import annotations

import sqlite3

import pytest

from qualix import db
from qualix.db import Project
from qualix.services import audit, cases, datasets, items, privacy, sources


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


CSV = (b"RespondentID,AgeGroup,Comment\n"
       b"P01,30-39,Great service\n"
       b"P02,40-49,Need transit\n")


def test_p0_repeated_deletions_preserve_archive_source_links(tmp_path):
    p = Project.create(tmp_path / "archive-upsert.qlx", "Archive Upsert")
    try:
        res = datasets.import_survey(p, CSV, "survey.csv", _plan(),
                                     expected_privacy_revision=0)
        anchor_id = res["dataset"]["source_id"]
        ds = datasets.get_dataset(p, anchor_id)
        r1 = next(r for r in ds["rows"] if r["identifier"] == "P01")
        r2 = next(r for r in ds["rows"] if r["identifier"] == "P02")
        c1 = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[r1["source_id"]])
        c2 = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"],
            source_ids=[r2["source_id"]])
        privacy.unlink_source(p, c2["id"], r2["source_id"])
        items.delete(p, r2["source_id"])
        items.delete(p, anchor_id)
        arch = p.query_one(
            "SELECT source_id FROM dataset_row_history WHERE identifier = 'P02'")
        assert arch is not None and arch["source_id"] == r2["source_id"]
        privacy.withdraw_consent(p, c1["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_values WHERE item_id = ?",
            (r1["case_id"],)) == 0
        privacy.withdraw_consent(p, c2["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_values WHERE item_id = ?",
            (r2["case_id"],)) == 0
        assert p.scalar("SELECT COUNT(*) FROM attribute_values") == 0
        assert p.scalar("SELECT COUNT(*) FROM dataset_row_history") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_orphaned_inferred_options_purged_after_case_delete(tmp_path):
    p = Project.create(tmp_path / "orphan-opts.qlx", "Orphan Options")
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
        res = datasets.import_survey(p, b"ID,Tags,Note\nP1,CONFIDENTIAL,answer\n",
                                     "s.csv", plan, expected_privacy_revision=0)
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_options WHERE label='CONFIDENTIAL'") == 1
        case_id = res["rows"][0]["case_id"]
        items.delete(p, case_id)
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[res["dataset"]["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_options WHERE label='CONFIDENTIAL' "
            "OR value_key='CONFIDENTIAL'") == 0
        assert p.scalar(
            "SELECT COUNT(*) FROM dataset_inferred_options WHERE "
            "label='CONFIDENTIAL'") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_short_identifier_embedded_in_case_name_is_scrubbed(tmp_path):
    p = Project.create(tmp_path / "short-id.qlx", "Short ID")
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
            p, b"ID,Comment\nP01,first\nP02,second\n", "study.csv", plan,
            expected_privacy_revision=0)
        names = [r["name"] for r in p.query("SELECT name FROM items WHERE type='case'")]
        assert {"PatientP01", "PatientP02"} <= set(names)
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[res["dataset"]["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
        names = [r["name"] for r in p.query("SELECT name FROM items")]
        assert not any("P01" in n for n in names)
        assert not any("P02" in n for n in names)
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_codable_only_survey_preserves_independent_attributes(tmp_path):
    p = Project.create(tmp_path / "codable-only.qlx", "Codable Only")
    try:
        plan = {
            "name": "Survey", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "codable", "question_text": "ID"},
                {"ordinal": 1, "role": "codable", "question_text": "Comment"},
            ],
        }
        res = datasets.import_survey(p, b"ID,Comment\nP1,hello\n", "s.csv", plan,
                                     expected_privacy_revision=0)
        row = res["rows"][0]
        cls = cases.create_classification(p, "Clinical", kind="case")
        attr = cases.create_attribute(p, cls["id"], "Score", data_type="number")
        cases.set_value(p, attr["id"], row["case_id"], 5)
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[row["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_values WHERE attribute_id=? "
            "AND item_id=?", (attr["id"], row["case_id"])) == 1
        assert sources.get(p, row["source_id"]) is None
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_case_sensitive_identifiers_do_not_merge(tmp_path):
    p = Project.create(tmp_path / "case-sensitive.qlx", "Case Sensitive")
    try:
        plan = {
            "name": "Study", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link", "case_name_template": "{name}",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "classifying", "attribute_name": "Group"},
                {"ordinal": 2, "role": "codable"},
            ],
        }
        data = b"ID,Group,Comment\nABCD,one,first\nabcd,two,second\n"
        res = datasets.import_survey(p, data, "s.csv", plan,
                                     expected_privacy_revision=0)
        assert res["counts"]["cases_created"] == 2
        assert len({r["case_id"] for r in res["rows"]}) == 2
        id_attr = p.query_one("SELECT id FROM attributes WHERE name='ID'")["id"]
        values = {r["value_text"] for r in p.query(
            "SELECT value_text FROM attribute_values WHERE attribute_id=?",
            (id_attr,))}
        assert values == {"ABCD", "abcd"}
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_numeric_identifier_forms_link_same_case(tmp_path):
    p = Project.create(tmp_path / "numeric-id.qlx", "Numeric ID")
    try:
        plan = {
            "name": "Study", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link", "case_name_template": "{identifier}",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "data_type": "integer",
                 "attribute_name": "ID"},
                {"ordinal": 1, "role": "codable", "question_text": "Comment"},
            ],
        }
        r1 = datasets.import_survey(p, b"ID,Comment\n101,first\n", "s.csv", plan,
                                    expected_privacy_revision=0)
        r2 = datasets.import_survey(p, b"ID,Comment\n101.0,second\n", "s.csv", plan,
                                    expected_privacy_revision=0)
        assert r1["counts"]["cases_created"] == 1
        assert r2["counts"]["cases_linked"] == 1
        assert p.scalar("SELECT COUNT(*) FROM items WHERE type='case'") == 1
        assert r1["rows"][0]["case_id"] == r2["rows"][0]["case_id"]
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_explicit_classification_options_survive_withdrawal(tmp_path):
    p = Project.create(tmp_path / "explicit-opts.qlx", "Explicit Options")
    try:
        res = datasets.import_survey(p, CSV, "survey.csv", _plan(),
                                     expected_privacy_revision=0)
        ds = datasets.get_dataset(p, res["dataset"]["source_id"])
        row = next(r for r in ds["rows"] if r["identifier"] == "P01")
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[row["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
        labels = {r["label"] for r in p.query(
            "SELECT label FROM attribute_options WHERE label IN ('30-39','40-49')")}
        assert labels == {"30-39", "40-49"}
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_previous_dataset_v5_layout_upgrades_with_archive_tables(tmp_path):
    path = tmp_path / "prev-dataset.qlx"
    p = Project.create(path, "Prev Dataset")
    try:
        res = datasets.import_survey(p, CSV, "survey.csv", _plan(),
                                     expected_privacy_revision=0)
        source_id = res["rows"][0]["source_id"]
    finally:
        p.close()
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            DROP INDEX IF EXISTS idx_ds_row_history_source;
            DROP INDEX IF EXISTS idx_ds_row_history_case;
            DROP INDEX IF EXISTS idx_ds_col_history_attr;
            DROP TABLE dataset_row_history;
            DROP TABLE dataset_column_history;
            DROP TABLE dataset_row_attributes;
            DROP TABLE dataset_value_tracking;
            DROP TABLE dataset_inferred_options;
            """)
        assert db._v5_missing_additive(conn) is True
        conn.commit()
    finally:
        conn.close()
    p = Project.open(path)
    try:
        assert p.scalar("SELECT COUNT(*) FROM datasets") == 1
        assert p.scalar("SELECT COUNT(*) FROM dataset_rows") == 2
        assert p.self_check()["ok"] is True
        items.delete(p, source_id)
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_anchor_withdrawal_closure_terminates_quickly(tmp_path, monkeypatch):
    p = Project.create(tmp_path / "closure.qlx", "Closure")
    try:
        res = datasets.import_survey(p, CSV, "survey.csv", _plan(),
                                     expected_privacy_revision=0)
        anchor_id = res["dataset"]["source_id"]
        ds = datasets.get_dataset(p, anchor_id)
        r1 = ds["rows"][0]
        items.delete(p, r1["source_id"])
        calls = {"n": 0}
        original = items.subtree_ids

        def counting_subtree(project, root):
            calls["n"] += 1
            return original(project, root)

        monkeypatch.setattr(items, "subtree_ids", counting_subtree)
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[anchor_id])
        privacy.withdraw_consent(p, consent["id"])
        assert calls["n"] < 100
        assert p.scalar("SELECT COUNT(*) FROM regions") == 0
        assert p.scalar("SELECT COUNT(*) FROM attribute_values") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def _drop_new_dataset_tables(path):
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            DROP INDEX IF EXISTS idx_ds_row_history_source;
            DROP INDEX IF EXISTS idx_ds_row_history_case;
            DROP INDEX IF EXISTS idx_ds_col_history_attr;
            DROP TABLE dataset_row_history;
            DROP TABLE dataset_column_history;
            DROP TABLE dataset_row_attributes;
            DROP TABLE dataset_value_tracking;
            DROP TABLE dataset_inferred_options;
            """)
        conn.commit()
    finally:
        conn.close()


def test_p0_classification_delete_undo_restores_inferred_provenance(tmp_path):
    p = Project.create(tmp_path / "undo-inferred.qlx", "Undo Inferred")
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
        cls_id = p.query_one(
            "SELECT classification_id FROM attributes WHERE name='Tags'")[
            "classification_id"]
        items.delete(p, cls_id)
        assert p.scalar(
            "SELECT COUNT(*) FROM dataset_inferred_options WHERE label='SECRET'") == 0
        audit.undo_last(p)
        assert p.scalar(
            "SELECT COUNT(*) FROM dataset_inferred_options WHERE label='SECRET'") == 1
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[res["dataset"]["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_options WHERE label='SECRET' "
            "OR value_key='SECRET'") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_upgraded_project_purges_prior_inferred_options(tmp_path):
    path = tmp_path / "upgrade-opts.qlx"
    p = Project.create(path, "Upgrade Options")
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
    finally:
        p.close()
    _drop_new_dataset_tables(path)
    p = Project.open(path)
    try:
        assert p.scalar(
            "SELECT COUNT(*) FROM dataset_inferred_options WHERE label='SECRET'") == 1
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[anchor_id])
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_options WHERE label='SECRET' "
            "OR value_key='SECRET'") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_upgraded_project_backfills_deleted_anchor_history(tmp_path):
    path = tmp_path / "upgrade-anchor.qlx"
    p = Project.create(path, "Upgrade Anchor")
    try:
        res = datasets.import_survey(p, CSV, "survey.csv", _plan(),
                                     expected_privacy_revision=0)
        anchor_id = res["dataset"]["source_id"]
        ds = datasets.get_dataset(p, anchor_id)
        row = next(r for r in ds["rows"] if r["identifier"] == "P01")
        items.delete(p, anchor_id)
    finally:
        p.close()
    _drop_new_dataset_tables(path)
    p = Project.open(path)
    try:
        assert p.scalar("SELECT COUNT(*) FROM dataset_column_history") > 0
        assert p.scalar("SELECT COUNT(*) FROM dataset_row_history") == 2
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[row["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_values WHERE item_id = ?",
            (row["case_id"],)) == 0
        names = [r["name"] for r in p.query("SELECT name FROM items")]
        assert not any("P01" in n for n in names)
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_later_explicit_configuration_protects_option(tmp_path):
    p = Project.create(tmp_path / "explicit-later.qlx", "Explicit Later")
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
        r1 = datasets.import_survey(p, b"ID,Age,Note\nP1,30-39,one\n",
                                    "s.csv", base, expected_privacy_revision=0)
        explicit = {**base, "columns": [
            {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
            {"ordinal": 1, "role": "classifying", "data_type": "single_select",
             "choices": ["30-39", "40-49"], "attribute_name": "Age Group"},
            {"ordinal": 2, "role": "codable"},
        ]}
        datasets.import_survey(p, b"ID,Age,Note\nP2,40-49,two\n",
                               "s.csv", explicit, expected_privacy_revision=0)
        assert p.scalar(
            "SELECT COUNT(*) FROM dataset_inferred_options WHERE label='30-39'") == 0
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[r1["rows"][0]["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
        labels = {r["label"] for r in p.query(
            "SELECT label FROM attribute_options WHERE label IN ('30-39','40-49')")}
        assert labels == {"30-39", "40-49"}
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_skip_existing_value_survives_withdrawal(tmp_path):
    p = Project.create(tmp_path / "skip-existing.qlx", "Skip Existing")
    try:
        cls = cases.create_classification(p, "Survey respondents", kind="case")
        age_attr = cases.create_attribute(
            p, cls["id"], "Age Group", data_type="text")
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
        vals = [r["value_text"] for r in p.query(
            "SELECT value_text FROM attribute_values WHERE attribute_id = ? "
            "AND item_id = ?", (age_attr["id"], case["id"]))]
        assert vals == ["original value"]
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[res["rows"][0]["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
        vals = [r["value_text"] for r in p.query(
            "SELECT value_text FROM attribute_values WHERE attribute_id = ? "
            "AND item_id = ?", (age_attr["id"], case["id"]))]
        assert vals == ["original value"]
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_canonical_numeric_identifier_in_template_is_scrubbed(tmp_path):
    p = Project.create(tmp_path / "canonical-id.qlx", "Canonical ID")
    try:
        plan = {
            "name": "Study", "layout": "single", "id_column": 0,
            "case_policy": "create_or_link",
            "case_name_template": "Patient{identifier}",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "data_type": "integer",
                 "attribute_name": "ID"},
                {"ordinal": 1, "role": "codable", "question_text": "Comment"},
            ],
        }
        res = datasets.import_survey(p, b"ID,Comment\n101.0,hello\n",
                                     "study.csv", plan, expected_privacy_revision=0)
        assert p.scalar(
            "SELECT COUNT(*) FROM items WHERE name = 'Patient101'") == 1
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[res["dataset"]["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM items WHERE name LIKE '%101%'") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_short_identifier_scrub_does_not_corrupt_unrelated_items(tmp_path):
    p = Project.create(tmp_path / "short-scope.qlx", "Short Scope")
    try:
        plan = {
            "name": "Study", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link",
            "case_name_template": "Patient{identifier}",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "codable", "question_text": "Comment"},
            ],
        }
        res = datasets.import_survey(
            p, b"ID,Comment\n1,one\n101,two\n", "study.csv", plan,
            expected_privacy_revision=0)
        independent = cases.create_case(p, "Clinic 2019")
        row1 = next(r for r in res["rows"] if r["identifier"] == "1")
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[row1["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
        names = {r["id"]: r["name"] for r in p.query(
            "SELECT id, name FROM items WHERE type='case'")}
        assert names[row1["case_id"]] in ("[redacted]", "Patient[redacted]")
        assert "1" not in names[row1["case_id"]]
        row2 = next(r for r in res["rows"] if r["identifier"] == "101")
        assert names[row2["case_id"]] == "Patient101"
        assert names[independent["id"]] == "Clinic 2019"
        assert p.self_check()["ok"] is True
    finally:
        p.close()
