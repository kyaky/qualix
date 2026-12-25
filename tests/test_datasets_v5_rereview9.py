"""Regression tests for the ninth dataset/source-blob Codex re-audit."""

from __future__ import annotations

import sqlite3

import pytest

from qualix.db import Project
from qualix.services import audit, datasets, privacy, sources


def _withdraw_unrelated(p):
    src = sources.add_text(p, "Unrelated", "unrelated text")
    consent = privacy.create_consent(
        p, participant_code="UNREL", purposes=["analysis"],
        source_ids=[src["item_id"]])
    privacy.withdraw_consent(p, consent["id"])


def test_p0_shared_label_event_preserved_and_purged_after_both_withdrawn(tmp_path):
    path = tmp_path / "shared.qlx"
    p = Project.create(path, "Shared")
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
            p, b"ID,Tag,Note\nP01,SECRET,one\nP02,SECRET,two\n", "s.csv",
            plan, expected_privacy_revision=0)
        r1 = res["rows"][0]
        r2 = res["rows"][1]
        c1 = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[r1["source_id"]])
        privacy.withdraw_consent(p, c1["id"])
        events = "\n".join(r["detail"] or "" for r in p.query(
            "SELECT detail FROM event_log WHERE event_type="
            "'attribute_options.created'"))
        assert "SECRET" in events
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
        assert p.scalar(
            "SELECT COUNT(*) FROM dataset_inferred_options WHERE label='SECRET'") == 1
        c2 = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"],
            source_ids=[r2["source_id"]])
        privacy.withdraw_consent(p, c2["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_options WHERE label='SECRET' "
            "OR value_key='SECRET'") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_repeated_migration_does_not_mark_untracked_dataset(tmp_path):
    path = tmp_path / "repeat-migrate.qlx"
    p = Project.create(path, "Repeat Migrate")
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
        res = datasets.import_survey(p, b"ID,Tag,Note\nP01,PRIVATE,one\n",
                                     "s.csv", plan, expected_privacy_revision=0)
        row = res["rows"][0]
        _withdraw_unrelated(p)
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
        assert p.scalar("SELECT COUNT(*) FROM dataset_value_tracking") == 0
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[row["source_id"]])
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_values WHERE item_id = ?",
            (row["case_id"],)) == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_legitimate_redacted_substring_label_survives_migration(tmp_path):
    path = tmp_path / "legit-redacted.qlx"
    p = Project.create(path, "Legit Redacted")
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
        label = "PRIVATE [redacted] NOTE"
        res = datasets.import_survey(
            p, f"ID,Tag,Note\nP01,{label},one\n".encode(), "s.csv", plan,
            expected_privacy_revision=0)
        source_id = res["rows"][0]["source_id"]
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
        assert p.scalar(
            "SELECT COUNT(*) FROM dataset_inferred_options WHERE label = ?",
            ("PRIVATE [redacted] NOTE",)) == 1
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[source_id])
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_options WHERE label = ?",
            ("PRIVATE [redacted] NOTE",)) == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_legacy_undo_event_falls_back_to_journal_provenance(tmp_path):
    path = tmp_path / "legacy-undo.qlx"
    p = Project.create(path, "Legacy Undo")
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
    finally:
        p.close()
    # Strip option_provenance from the undo event to simulate an older build
    # and re-seal the audit hash chain so upgrade validation passes.
    conn = sqlite3.connect(path)
    try:
        conn.execute("DROP TRIGGER IF EXISTS event_log_no_update")
        rows = conn.execute(
            "SELECT id, seq, occurred_at, user_id, event_type, item_id, detail "
            "FROM event_log ORDER BY seq").fetchall()
        prev = "0" * 64
        for row in rows:
            eid, seq, occurred, uid, etype, item_id, detail = row
            if etype == "undo":
                import json
                obj = json.loads(detail or "{}")
                obj.pop("option_provenance", None)
                detail = json.dumps(obj, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"))
            digest = audit.chain_hash(prev, seq, occurred, uid, etype,
                                      item_id, detail)
            conn.execute(
                "UPDATE event_log SET detail = ?, prev_hash = ?, hash = ? "
                "WHERE id = ?", (detail, prev, digest, eid))
            prev = digest
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS event_log_no_update BEFORE UPDATE "
            "ON event_log BEGIN SELECT RAISE(ABORT, "
            "'event_log is append-only'); END")
        conn.execute("DROP TABLE dataset_inferred_options")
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
