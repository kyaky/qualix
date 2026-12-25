"""Regression tests for the eleventh dataset/source-blob Codex re-audit."""

from __future__ import annotations

import json
import sqlite3

import pytest

from qualix.db import Project
from qualix.services import audit, datasets, privacy, sources


def _strip_undo_snapshots_and_reseal(path):
    conn = sqlite3.connect(path)
    try:
        conn.execute("DROP TRIGGER IF EXISTS event_log_no_update")
        rows = conn.execute(
            "SELECT id, seq, occurred_at, user_id, event_type, item_id, detail "
            "FROM event_log ORDER BY seq").fetchall()
        prev = "0" * 64
        for row in rows:
            eid, seq, occurred, uid, etype, item_id, detail = row
            if etype in ("undo", "redo"):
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
        conn.commit()
    finally:
        conn.close()


def _withdraw_unrelated(p):
    src = sources.add_text(p, "Unrelated", "unrelated text")
    consent = privacy.create_consent(
        p, participant_code="UNREL", purposes=["analysis"],
        source_ids=[src["item_id"]])
    privacy.withdraw_consent(p, consent["id"])


def test_p0_legacy_undo_with_no_option_change_keeps_prior_provenance(tmp_path):
    path = tmp_path / "legacy-noopt.qlx"
    p = Project.create(path, "Legacy No Opt")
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
        # Second import reuses the existing SECRET option; no option event.
        datasets.import_survey(p, b"ID,Tag,Note\nP02,SECRET,two\n",
                               "s.csv", plan, expected_privacy_revision=0)
        audit.undo_last(p)
    finally:
        p.close()
    _strip_undo_snapshots_and_reseal(path)
    p = Project.open(path)
    try:
        _withdraw_unrelated(p)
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


def test_p0_legacy_undo_multi_attribute_restores_state_before_command(tmp_path):
    path = tmp_path / "legacy-multi.qlx"
    p = Project.create(path, "Legacy Multi")
    try:
        first_plan = {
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
                                       "s.csv", first_plan,
                                       expected_privacy_revision=0)
        source1 = first["rows"][0]["source_id"]
        second_plan = {
            "name": "Survey B", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "classifying", "data_type": "single_select",
                 "choices": ["SECRET", "OTHER"], "attribute_name": "TagA"},
                {"ordinal": 2, "role": "classifying", "data_type": "single_select",
                 "attribute_name": "TagB"},
                {"ordinal": 3, "role": "codable"},
            ],
        }
        datasets.import_survey(
            p, b"ID,TagA,TagB,Note\nP02,OTHER,MORE,two\n", "s.csv",
            second_plan, expected_privacy_revision=0)
        audit.undo_last(p)
    finally:
        p.close()
    _strip_undo_snapshots_and_reseal(path)
    p = Project.open(path)
    try:
        _withdraw_unrelated(p)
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
        assert "SECRET" in labels and "MORE" not in labels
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


def _strip_legacy_ids_and_reseal(path):
    conn = sqlite3.connect(path)
    try:
        conn.execute("DROP TRIGGER IF EXISTS event_log_no_update")
        # Remove _event_ids from journal snapshots (legacy journal format).
        def strip_event_ids(node):
            if isinstance(node, dict):
                node.pop("_event_ids", None)
                for v in list(node.values()):
                    strip_event_ids(v)
            elif isinstance(node, list):
                for v in node:
                    strip_event_ids(v)

        for jid, fwd, inv in conn.execute(
                "SELECT id, forward, inverse FROM command_journal").fetchall():
            try:
                fobj = json.loads(fwd or "{}")
                iobj = json.loads(inv or "{}")
            except (TypeError, ValueError):
                continue
            strip_event_ids(fobj)
            strip_event_ids(iobj)
            conn.execute(
                "UPDATE command_journal SET forward = ?, inverse = ? WHERE id = ?",
                (json.dumps(fobj, ensure_ascii=False, sort_keys=True),
                 json.dumps(iobj, ensure_ascii=False, sort_keys=True), jid))
        rows = conn.execute(
            "SELECT id, seq, occurred_at, user_id, event_type, item_id, detail "
            "FROM event_log ORDER BY seq").fetchall()
        prev = "0" * 64
        for row in rows:
            eid, seq, occurred, uid, etype, item_id, detail = row
            obj = json.loads(detail or "{}")
            if isinstance(obj, dict):
                obj.pop("command_group_id", None)
                if etype in ("undo", "redo"):
                    obj.pop("option_provenance", None)
                    obj.pop("option_event_ids", None)
                detail = json.dumps(obj, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"))
            digest = audit.chain_hash(prev, seq, occurred, uid, etype,
                                      item_id, detail)
            conn.execute(
                "UPDATE event_log SET detail = ?, prev_hash = ?, hash = ? "
                "WHERE id = ?", (detail, prev, digest, eid))
            prev = digest
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS trigger_placeholder BEFORE UPDATE "
            "ON event_log BEGIN SELECT 1; END")
        conn.execute("DROP TRIGGER IF EXISTS trigger_placeholder")
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS event_log_no_update BEFORE UPDATE "
            "ON event_log BEGIN SELECT RAISE(ABORT, "
            "'event_log is append-only'); END")
        conn.commit()
    finally:
        conn.close()


def test_p0_fully_legacy_undo_no_option_change_keeps_prior_provenance(tmp_path):
    path = tmp_path / "legacy-ids-none.qlx"
    p = Project.create(path, "Legacy IDs None")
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
        datasets.import_survey(p, b"ID,Tag,Note\nP02,SECRET,two\n",
                               "s.csv", plan, expected_privacy_revision=0)
        audit.undo_last(p)
    finally:
        p.close()
    _strip_legacy_ids_and_reseal(path)
    p = Project.open(path)
    try:
        _withdraw_unrelated(p)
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


def test_p0_fully_legacy_undo_multi_attribute_restores_before_command(tmp_path):
    path = tmp_path / "legacy-ids-multi.qlx"
    p = Project.create(path, "Legacy IDs Multi")
    try:
        first_plan = {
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
                                       "s.csv", first_plan,
                                       expected_privacy_revision=0)
        source1 = first["rows"][0]["source_id"]
        second_plan = {
            "name": "Survey B", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "classifying", "data_type": "single_select",
                 "choices": ["SECRET", "OTHER"], "attribute_name": "TagA"},
                {"ordinal": 2, "role": "classifying", "data_type": "single_select",
                 "attribute_name": "TagB"},
                {"ordinal": 3, "role": "codable"},
            ],
        }
        datasets.import_survey(
            p, b"ID,TagA,TagB,Note\nP02,OTHER,MORE,two\n", "s.csv",
            second_plan, expected_privacy_revision=0)
        audit.undo_last(p)
    finally:
        p.close()
    _strip_legacy_ids_and_reseal(path)
    p = Project.open(path)
    try:
        _withdraw_unrelated(p)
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
        assert "SECRET" in labels and "MORE" not in labels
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
