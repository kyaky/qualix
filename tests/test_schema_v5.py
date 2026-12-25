"""GAP-DB-01 PR-1: unified schema v5 infrastructure and cases/options slice."""

from __future__ import annotations

import json
import sqlite3

import pytest

from qualix import db
from qualix.constants import ItemType
from qualix.db import Project, restore_backup
from qualix.services import (
    audit, cases, coding, items, privacy, sources,
)


def _downgrade_to_v4(path) -> None:
    """Turn a fresh v5 file into a genuine v4 file (no v5 objects)."""
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript(
            """
            DROP INDEX IF EXISTS idx_attr_values_option;
            DROP INDEX IF EXISTS idx_attr_values_lookup;
            DROP INDEX IF EXISTS idx_case_source_links_case;
            DROP INDEX IF EXISTS idx_case_source_links_source;
            DROP TABLE IF EXISTS case_source_links;
            DROP INDEX IF EXISTS idx_attribute_options_label;
            DROP INDEX IF EXISTS idx_attribute_options_order;
            DROP TABLE IF EXISTS attribute_options;
            DROP INDEX IF EXISTS idx_consent_cases_case;
            DROP TABLE IF EXISTS consent_cases;
            ALTER TABLE attribute_values DROP COLUMN option_id;
            PRAGMA user_version = 4;
            """
        )
        conn.commit()
    finally:
        conn.close()


def _seed_select_v4(tmp_path):
    path = tmp_path / "v4-backfill.qlx"
    p = Project.create(path, "V4 Backfill")
    try:
        case = cases.create_case(p, "P1")
        other = cases.create_case(p, "P2")
        cls = cases.create_classification(p, "Demographics", kind="case")
        attr = cases.create_attribute(p, cls["id"], "Role",
                                      data_type="single_select")
        cases.assign(p, cls["id"], case["id"])
        cases.assign(p, cls["id"], other["id"])
        cases.set_value(p, attr["id"], case["id"], "Leader")
        cases.set_value(p, attr["id"], other["id"], "Member")
        # Direct SQL adds a second row so both distinct values are backfilled.
        p.execute(
            "INSERT INTO attribute_values "
            "(id, attribute_id, item_id, value_text, ordinal, created_at, modified_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("av-extra", attr["id"], other["id"], "Leader", 1,
             "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
        p.commit()
    finally:
        p.close()
    _downgrade_to_v4(path)
    return path, case, other, cls, attr


def test_fresh_v5_schema_tables_indexes_constraints_and_self_check(tmp_path):
    path = tmp_path / "fresh-v5.qlx"
    p = Project.create(path, "Fresh V5")
    try:
        assert db.SCHEMA_VERSION == 5
        assert p.scalar("PRAGMA user_version") == 5
        assert p.scalar("PRAGMA foreign_keys") == 1
        chk = p.self_check()
        assert chk["ok"] is True
        assert chk["schema_version"] == 5
        assert chk["expected_schema_version"] == 5
        assert chk["v5_consistency_ok"] is True
        tables = {r[0] for r in p.query(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"case_source_links", "attribute_options", "consent_cases"} <= tables
        indexes = {r[0] for r in p.query(
            "SELECT name FROM sqlite_master WHERE type = 'index'")}
        assert {"idx_case_source_links_case", "idx_case_source_links_source",
                "idx_attribute_options_label", "idx_attribute_options_order",
                "idx_attr_values_option", "idx_attr_values_lookup",
                "idx_consent_cases_case"} <= indexes
        # CHECK constraints reject malformed link coordinates.
        case = cases.create_case(p, "C")
        src = sources.add_text(p, "S", "hello")
        with pytest.raises(sqlite3.IntegrityError):
            p.execute(
                "INSERT INTO case_source_links "
                "(id, case_id, source_id, link_kind, start_x, length_x, "
                "created_at, modified_at) VALUES (?,?,?,'whole',0,2,?,?)",
                ("bad-whole", case["id"], src["item_id"],
                 "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
        with pytest.raises(sqlite3.IntegrityError):
            p.execute(
                "INSERT INTO case_source_links "
                "(id, case_id, source_id, link_kind, start_x, length_x, "
                "created_at, modified_at) VALUES (?,?,?,'span',-1,2,?,?)",
                ("bad-span", case["id"], src["item_id"],
                 "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
        p.commit()
        chk = p.self_check()
        assert chk["ok"] is True
    finally:
        p.close()


def test_v4_migrates_to_v5_with_backup_and_option_backfill(tmp_path, monkeypatch):
    path, case, other, cls, attr = _seed_select_v4(tmp_path)
    # Read-only open must refuse until a read-write migration runs.
    with pytest.raises(ValueError, match="needs migration"):
        Project.open(path, readonly=True)
    p = Project.open(path)
    try:
        assert p.scalar("PRAGMA user_version") == 5
        assert p.self_check()["ok"] is True
        backup = tmp_path / "v4-backfill.qlx.v4.bak"
        assert backup.is_file()
        # Backup validates as v4 without requiring v5 objects.
        raw = sqlite3.connect(backup)
        try:
            raw.row_factory = sqlite3.Row
            report = db._validate_connection(raw)
            assert report["schema_version"] == 4
            assert report["ok"] is True
            assert raw.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='attribute_options'").fetchone() is None
        finally:
            raw.close()
        opts = [dict(r) for r in p.query(
            "SELECT id, label, value_key, ordinal, option_kind, active "
            "FROM attribute_options WHERE attribute_id = ? ORDER BY ordinal",
            (attr["id"],))]
        assert [o["label"] for o in opts] == ["Leader", "Member"]
        assert [o["value_key"] for o in opts] == ["Leader", "Member"]
        assert [o["ordinal"] for o in opts] == [0, 1]
        assert all(o["option_kind"] == "value" and o["active"] == 1
                   for o in opts)
        vals = p.query(
            "SELECT id, value_text, option_id FROM attribute_values "
            "WHERE attribute_id = ? ORDER BY id", (attr["id"],))
        assert len(vals) == 3
        assert all(v["option_id"] for v in vals)
        by_label = {o["label"]: o["id"] for o in opts}
        assert all(v["option_id"] == by_label[v["value_text"]] for v in vals)
        # Migration never invents explicit case links.
        assert p.scalar("SELECT COUNT(*) FROM case_source_links") == 0
        assert p.scalar("SELECT COUNT(*) FROM consent_cases") == 0
        # New tables are usable after migration.
        p.execute(
            "INSERT INTO case_source_links "
            "(id, case_id, source_id, link_kind, start_x, length_x, "
            "created_at, modified_at) VALUES (?,?,?,'span',0,3,?,?)",
            ("link-1", case["id"],
             sources.add_text(p, "After", "abc")["item_id"],
             "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
        p.commit()
        assert p.self_check()["ok"] is True
    finally:
        p.close()

    # Restore the pre-migration v4 backup to a new path; it validates and can
    # be migrated again without losing data.
    restored = tmp_path / "restored.qlx"
    restore_backup(tmp_path / "v4-backfill.qlx.v4.bak", restored)
    p2 = Project.open(restored)
    try:
        assert p2.scalar("PRAGMA user_version") == 5
        assert p2.scalar("SELECT COUNT(*) FROM attribute_options") == 2
        assert p2.self_check()["ok"] is True
    finally:
        p2.close()


def test_v4_to_v5_failed_validation_rolls_back_ddl_and_keeps_backup(
        tmp_path, monkeypatch):
    path, case, other, cls, attr = _seed_select_v4(tmp_path)

    def boom(*args, **kwargs):
        raise RuntimeError("injected v5 validation failure")

    monkeypatch.setattr(db, "_validate_v5_schema", boom)
    with pytest.raises(RuntimeError, match="injected"):
        Project.open(path)
    assert (tmp_path / "v4-backfill.qlx.v4.bak").is_file()
    raw = sqlite3.connect(path)
    try:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 4
        tables = {r[0] for r in raw.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert not ({"case_source_links", "attribute_options",
                     "consent_cases"} & tables)
        cols = {r[1] for r in raw.execute("PRAGMA table_info(attribute_values)")}
        assert "option_id" not in cols
    finally:
        raw.close()
    # After removing the fault, opening migrates cleanly.
    monkeypatch.undo()
    p = Project.open(path)
    try:
        assert p.scalar("PRAGMA user_version") == 5
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_v5_consistency_report_flags_mismatched_option_and_links(tmp_path):
    path = tmp_path / "v5-consistency.qlx"
    p = Project.create(path, "V5 Consistency")
    try:
        case = cases.create_case(p, "Case")
        src = sources.add_text(p, "Source", "text")
        cls = cases.create_classification(p, "C", kind="case")
        attr_a = cases.create_attribute(p, cls["id"], "A",
                                        data_type="single_select")
        attr_b = cases.create_attribute(p, cls["id"], "B",
                                        data_type="single_select")
        now = "2026-01-01T00:00:00Z"
        p.execute(
            "INSERT INTO attribute_options "
            "(id, attribute_id, label, value_key, ordinal, option_kind, "
            "active, created_at, modified_at) VALUES (?,?,?,?,0,'value',1,?,?)",
            ("opt-a", attr_a["id"], "One", "One", now, now))
        # Value belongs to attribute B but points at A's option.
        p.execute(
            "INSERT INTO attribute_values "
            "(id, attribute_id, item_id, value_text, option_id, ordinal, "
            "created_at, modified_at) VALUES (?,?,?,?,?,0,?,?)",
            ("val-bad", attr_b["id"], case["id"], "One", "opt-a", now, now))
        # Consent case link to a non-case item (bypass service validation).
        consent = privacy.create_consent(p, participant_code="P01",
                                         source_ids=[src["item_id"]])
        p.execute(
            "INSERT INTO consent_cases(consent_id, case_id, created_at) "
            "VALUES (?,?,?)", (consent["id"], src["item_id"], now))
        p.commit()
        report = p.self_check()
        assert report["ok"] is False
        codes = {e["code"] for e in report["v5_consistency_errors"]}
        assert "attribute_option_attr_mismatch" in codes
        assert "consent_case_not_case" in codes
    finally:
        p.close()


def test_v5_item_snapshot_restores_case_links_options_and_consent_cases(tmp_path):
    path = tmp_path / "v5-undo.qlx"
    p = Project.create(path, "V5 Undo")
    try:
        case = cases.create_case(p, "Case A")
        src = sources.add_text(p, "Source A", "alpha beta")
        now = "2026-01-01T00:00:00Z"
        p.execute(
            "INSERT INTO case_source_links "
            "(id, case_id, source_id, link_kind, start_x, length_x, "
            "created_at, modified_at) VALUES (?,?,?,'span',0,5,?,?)",
            ("csl-1", case["id"], src["item_id"], now, now))
        p.commit()
        # Deleting the case snapshots its explicit link and Undo restores it.
        items.delete(p, case["id"])
        assert p.scalar("SELECT COUNT(*) FROM case_source_links") == 0
        audit.undo_last(p)
        assert items.get(p, case["id"]) is not None
        assert p.scalar("SELECT COUNT(*) FROM case_source_links") == 1

        # Classification/attribute delete snapshots attribute_options.
        cls = cases.create_classification(p, "Demo", kind="case")
        attr = cases.create_attribute(p, cls["id"], "Role",
                                      data_type="single_select")
        p.execute(
            "INSERT INTO attribute_options "
            "(id, attribute_id, label, value_key, ordinal, option_kind, "
            "active, created_at, modified_at) VALUES (?,?,?,?,0,'value',1,?,?)",
            ("opt-1", attr["id"], "Lead", "Lead", now, now))
        cases.assign(p, cls["id"], case["id"])
        p.execute(
            "INSERT INTO attribute_values "
            "(id, attribute_id, item_id, value_text, option_id, ordinal, "
            "created_at, modified_at) VALUES (?,?,?,?,?,0,?,?)",
            ("av-opt", attr["id"], case["id"], "Lead", "opt-1", now, now))
        p.commit()
        items.delete(p, cls["id"])
        assert p.scalar("SELECT COUNT(*) FROM attribute_options") == 0
        assert p.scalar("SELECT COUNT(*) FROM attribute_values") == 0
        audit.undo_last(p)
        assert p.scalar("SELECT COUNT(*) FROM attribute_options") == 1
        restored = p.query_one(
            "SELECT value_text, option_id FROM attribute_values WHERE id = 'av-opt'")
        assert restored["value_text"] == "Lead"
        assert restored["option_id"] == "opt-1"
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_select_value_uses_option_id_and_rejects_unknown_option(tmp_path):
    p = Project.create(tmp_path / "options.qlx", "Options")
    try:
        case = cases.create_case(p, "P1")
        cls = cases.create_classification(p, "Demo", kind="case")
        attr = cases.create_attribute(p, cls["id"], "Role",
                                      data_type="single_select")
        now = "2026-01-01T00:00:00Z"
        p.execute(
            "INSERT INTO attribute_options "
            "(id, attribute_id, label, value_key, ordinal, option_kind, "
            "active, created_at, modified_at) VALUES (?,?,?,?,0,'value',1,?,?)",
            ("opt-lead", attr["id"], "Leader", "leader", now, now))
        p.commit()
        value = cases.set_value(p, attr["id"], case["id"], "leader")
        assert value["value_text"] == "Leader"
        assert value["option_id"] == "opt-lead"
        with pytest.raises(ValueError, match="invalid option value"):
            cases.set_value(p, attr["id"], case["id"], "Other")
    finally:
        p.close()


def test_dropped_v5_index_fails_self_check_and_restore(tmp_path):
    from qualix.db import restore_backup
    path = tmp_path / "drop-index.qlx"
    p = Project.create(path, "Drop Index")
    try:
        p.execute("DROP INDEX idx_case_source_links_case")
        p.execute("DROP INDEX idx_attribute_options_label")
        p.commit()
        check = p.self_check()
        assert check["ok"] is False
        codes = {e["code"] for e in check["v5_consistency_errors"]}
        assert "v5_schema_issue" in codes
    finally:
        p.close()
    bad_backup = tmp_path / "bad-v5.bak"
    import shutil
    shutil.copyfile(path, bad_backup)
    target = tmp_path / "restore-target.qlx"
    with pytest.raises(ValueError, match="v5 consistency"):
        restore_backup(bad_backup, target)
