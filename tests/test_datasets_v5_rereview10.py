"""Regression tests for the tenth dataset/source-blob Codex re-audit."""

from __future__ import annotations

import json
import sqlite3

import pytest

from qualix.db import Project
from qualix.services import audit, datasets, privacy, privacy_guard, sources


def _withdraw_unrelated(p):
    src = sources.add_text(p, "Unrelated", "unrelated text")
    consent = privacy.create_consent(
        p, participant_code="UNREL", purposes=["analysis"],
        source_ids=[src["item_id"]])
    privacy.withdraw_consent(p, consent["id"])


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


def test_p0_shared_label_across_attributes_preserves_surviving_event(tmp_path):
    path = tmp_path / "cross-attr.qlx"
    p = Project.create(path, "Cross Attr")
    try:
        plan = {
            "name": "Survey", "layout": "per_response", "id_column": 0,
            "case_policy": "create_or_link",
            "classification": {"name": "Survey respondents"},
            "columns": [
                {"ordinal": 0, "role": "classifying", "attribute_name": "ID"},
                {"ordinal": 1, "role": "classifying", "data_type": "single_select",
                 "attribute_name": "TagA"},
                {"ordinal": 2, "role": "classifying", "data_type": "single_select",
                 "attribute_name": "TagB"},
                {"ordinal": 3, "role": "codable"},
            ],
        }
        res = datasets.import_survey(
            p, b"ID,TagA,TagB,Note\nP01,SECRET,,one\nP02,,SECRET,two\n",
            "s.csv", plan, expected_privacy_revision=0)
        r1 = res["rows"][0]
        r2 = res["rows"][1]
        c2 = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"],
            source_ids=[r2["source_id"]])
        privacy.withdraw_consent(p, c2["id"])
        attr_a = p.query_one("SELECT id FROM attributes WHERE name='TagA'")["id"]
        events = [json.loads(r["detail"]) for r in p.query(
            "SELECT detail FROM event_log WHERE event_type="
            "'attribute_options.created'")]
        ev_a = next(e for e in events if e["attribute_id"] == attr_a)
        assert "SECRET" in ev_a["labels"]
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
            "SELECT COUNT(*) FROM dataset_inferred_options WHERE "
            "attribute_id = ? AND label='SECRET'", (attr_a,)) == 1
        c1 = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[r1["source_id"]])
        privacy.withdraw_consent(p, c1["id"])
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_options WHERE label='SECRET' "
            "OR value_key='SECRET'") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_legacy_undo_recovery_after_journal_clearance(tmp_path):
    path = tmp_path / "legacy-clear.qlx"
    p = Project.create(path, "Legacy Clear")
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


def test_p0_unrelated_legacy_undo_does_not_discard_older_provenance(tmp_path):
    path = tmp_path / "unrelated-legacy-undo.qlx"
    p = Project.create(path, "Unrelated Legacy Undo")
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
        # Legacy undo of an unrelated source creation (no option_provenance).
        temp = sources.add_text(p, "Temp", "temp text")
        audit.undo_last(p)
        assert sources.get(p, temp["item_id"]) is None
        _withdraw_unrelated(p)
        rev = privacy_guard.privacy_revision(p)
        datasets.import_survey(p, b"ID,Tag,Note\nP02,NEW,two\n",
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
        assert {"SECRET", "NEW"} <= labels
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
