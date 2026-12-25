"""Regression tests for Codex schema v5 PR-1 / GAP-CASE-02 alignment findings."""

from __future__ import annotations

import json
import sqlite3

import pytest

from qualix.db import Project, restore_backup
from qualix.services import (
    audit, cases, coding, exports, framework, memos, privacy, privacy_purge,
    qdpx, queries, relations, sources,
)


def _select_attr(p, name="Role"):
    case = cases.create_case(p, "P1")
    cls = cases.create_classification(p, "Demo", kind="case")
    attr = cases.create_attribute(p, cls["id"], name, data_type="single_select")
    return case, cls, attr


def test_consented_export_excludes_memo_bound_to_private_case(tmp_path):
    p = Project.create(tmp_path / "consent-case.qlx", "Consent Case")
    try:
        src = sources.add_text(p, "Consented", "alpha beta gamma")
        privacy.create_consent(
            p, participant_code="P01", purposes=["quotation", "sharing"],
            source_ids=[src["item_id"]])
        memo = memos.create(p, "Linked memo", "secret snapshot text")
        relations.link_memo(p, memo["item_id"], src["item_id"])
        private_case = cases.create_case(p, "Private case")
        cases.link_sources(p, private_case["id"], [memo["item_id"]])
        data = exports.build_export(
            p, "json", config={"blocks": ["memos", "extracts"],
                               "redaction": "consented"}).data
        payload = json.loads(data)
        assert payload["memos"] == []
        assert all(m["name"] != "Linked memo" for m in payload.get("memos", []))
        qdpx_file = tmp_path / "consent.qdpx"
        qdpx.export_qdpx(p, qdpx_file, redaction="consented")
        import zipfile
        with zipfile.ZipFile(qdpx_file) as zf:
            xml = zf.read("project.qde").decode("utf-8")
            assert "Linked memo" not in xml
    finally:
        p.close()


def test_withdrawal_clears_framework_summary_for_explicit_case_link(tmp_path):
    p = Project.create(tmp_path / "fw-withdraw.qlx", "FW Withdraw")
    try:
        src = sources.add_text(p, "Interview", "private quote")
        case = cases.create_case(p, "Participant")
        code = coding.create_code(p, "Theme")
        cases.link_sources(p, case["id"], [src["item_id"]], link_kind="whole")
        fw = framework.create(p, "FW", row_ids=[case["id"]],
                              column_ids=[code["id"]])
        framework.set_summary(p, fw["item_id"], case["id"], code["id"],
                              "Paraphrased summary")
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[src["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar("SELECT COUNT(*) FROM framework_summaries") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_withdrawal_scrubs_migrated_option_dictionary(tmp_path):
    path = tmp_path / "option-withdraw.qlx"
    p = Project.create(path, "Option Withdraw")
    try:
        case, cls, attr = _select_attr(p)
        cases.set_value(p, attr["id"], case["id"], "Jane Doe")
        src = sources.add_text(p, "Interview", "ordinary text")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Jane Doe",
            purposes=["analysis"], source_ids=[src["item_id"]])
    finally:
        p.close()
    # Simulate v4 -> v5 migration materialising the option dictionary.
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.executescript(
        """
        DROP INDEX idx_attr_values_option;
        DROP INDEX idx_attr_values_lookup;
        DROP INDEX idx_case_source_links_case;
        DROP INDEX idx_case_source_links_source;
        DROP TABLE case_source_links;
        DROP INDEX idx_attribute_options_label;
        DROP INDEX idx_attribute_options_order;
        DROP TABLE attribute_options;
        DROP INDEX idx_consent_cases_case;
        DROP TABLE consent_cases;
        ALTER TABLE attribute_values DROP COLUMN option_id;
        PRAGMA user_version = 4;
        """)
    conn.commit()
    conn.close()
    p = Project.open(path)
    try:
        opts = p.query("SELECT label, value_key FROM attribute_options")
        assert any(o["label"] == "Jane Doe" for o in opts)
        privacy.withdraw_consent(p, consent["id"])
        blob = json.dumps({
            "options": [dict(r) for r in p.query(
                "SELECT label, value_key FROM attribute_options")],
            "values": [dict(r) for r in p.query(
                "SELECT value_text FROM attribute_values")],
        })
        assert "Jane Doe" not in blob
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_options WHERE label LIKE '%Jane%'") == 0
        residual = privacy.residual_pii(p, ["Jane Doe"])
        assert "attribute_option" not in residual["containers"]
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_span_binding_clips_overlapping_reference_in_matrix(tmp_path):
    p = Project.create(tmp_path / "clip.qlx", "Clip")
    try:
        src = sources.add_text(p, "S", "alpha beta gamma")
        case = cases.create_case(p, "Case")
        cls = cases.create_classification(p, "Demo", kind="case")
        attr = cases.create_attribute(p, cls["id"], "Group", data_type="text")
        cases.set_value(p, attr["id"], case["id"], "G")
        code_a = coding.create_code(p, "A")
        code_b = coding.create_code(p, "B")
        coding.code_span(p, code_a["id"], src["item_id"], 6, 4)  # beta
        cases.link_sources(p, case["id"], [src["item_id"]],
                           link_kind="span",
                           spans=[{"start_x": 0, "length_x": 5}])
        res = queries.matrix_coding(
            p, [{"kind": "code", "id": code_a["id"]}],
            [{"kind": "attribute_value", "attribute_id": attr["id"],
              "value": "G"}])
        assert res["cells"][0][0] == 0
        coding.code_span(p, code_b["id"], src["item_id"], 0, 10)
        res = queries.matrix_coding(
            p, [{"kind": "code", "id": code_a["id"]}],
            [{"kind": "attribute_value", "attribute_id": attr["id"],
              "value": "G"}])
        assert res["cells"][0][0] == 0
        res = queries.matrix_coding(
            p, [{"kind": "code", "id": code_b["id"]}],
            [{"kind": "attribute_value", "attribute_id": attr["id"],
              "value": "G"}])
        assert res["cells"][0][0] == 1
    finally:
        p.close()


def test_export_and_framework_scope_use_explicit_case_links(tmp_path):
    p = Project.create(tmp_path / "scope.qlx", "Scope")
    try:
        case = cases.create_case(p, "Case")
        legacy = sources.add_text(p, "Legacy", "legacy alpha", parent_id=case["id"])
        external = sources.add_text(p, "External", "external beta")
        cases.link_sources(p, case["id"], [external["item_id"]],
                           link_kind="whole")
        code = coding.create_code(p, "Theme")
        coding.code_span(p, code["id"], legacy["item_id"], 0, 6)
        coding.code_span(p, code["id"], external["item_id"], 0, 8)
        data = json.loads(exports.build_export(
            p, "json", config={"blocks": ["extracts"],
                               "scope_ids": [case["id"]]}).data)
        sources_seen = {e["source_name"] for e in data["extracts"]}
        assert "External" in sources_seen
        assert "Legacy" not in sources_seen
        data = json.loads(exports.build_export(
            p, "json", config={"blocks": ["extracts"],
                               "excluded_source_ids": [case["id"]]}).data)
        assert all(e["source_name"] != "External"
                   for e in data["extracts"])
        refs = framework.references_in_cell(p, case["id"], code["id"])
        assert {r["source_id"] for r in refs} == {external["item_id"]}
    finally:
        p.close()


def test_extract_case_labels_follow_reference_coordinates(tmp_path):
    p = Project.create(tmp_path / "labels.qlx", "Labels")
    try:
        src = sources.add_text(p, "S", "alpha beta gamma")
        case = cases.create_case(p, "Case")
        code = coding.create_code(p, "Theme")
        coding.code_span(p, code["id"], src["item_id"], 0, 5)   # alpha
        coding.code_span(p, code["id"], src["item_id"], 6, 4)   # beta
        cases.link_sources(p, case["id"], [src["item_id"]],
                           link_kind="span",
                           spans=[{"start_x": 0, "length_x": 5}])
        data = json.loads(exports.build_export(
            p, "json", config={"blocks": ["extracts"]}).data)
        by_quote = {e["quote"]: e["case"] for e in data["extracts"]}
        assert by_quote["alpha"] == "Case"
        assert by_quote["beta"] == ""
    finally:
        p.close()


def test_undo_redo_of_migrated_select_value_keeps_option_id(tmp_path):
    path = tmp_path / "migrated-undo.qlx"
    p = Project.create(path, "Migrated Undo")
    try:
        case, cls, attr = _select_attr(p)
        cases.set_value(p, attr["id"], case["id"], "Old")
        cases.set_value(p, attr["id"], case["id"], "New")
    finally:
        p.close()
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.executescript(
        """
        DROP INDEX idx_attr_values_option;
        DROP INDEX idx_attr_values_lookup;
        DROP INDEX idx_case_source_links_case;
        DROP INDEX idx_case_source_links_source;
        DROP TABLE case_source_links;
        DROP INDEX idx_attribute_options_label;
        DROP INDEX idx_attribute_options_order;
        DROP TABLE attribute_options;
        DROP INDEX idx_consent_cases_case;
        DROP TABLE consent_cases;
        ALTER TABLE attribute_values DROP COLUMN option_id;
        PRAGMA user_version = 4;
        """)
    conn.commit()
    conn.close()
    p = Project.open(path)
    try:
        assert p.scalar("PRAGMA user_version") == 5
        # Historical journal contains "Old"; migration created its option.
        audit.undo_last(p)
        row = p.query_one("SELECT value_text, option_id FROM attribute_values")
        assert row["value_text"] == "Old"
        assert row["option_id"] is not None
        audit.redo_last(p)
        row = p.query_one("SELECT value_text, option_id FROM attribute_values")
        assert row["value_text"] == "New"
        assert row["option_id"] is not None
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_partial_v5_table_or_index_is_rejected_on_migration(tmp_path):
    # Partial case_source_links table without CHECK constraints.
    path = tmp_path / "partial-table.qlx"
    Project.create(path, "Partial Table").close()
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        DROP TABLE case_source_links;
        CREATE TABLE case_source_links (
            id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
            source_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
            link_kind TEXT NOT NULL DEFAULT 'whole',
            start_x INTEGER, length_x INTEGER,
            start_y INTEGER, length_y INTEGER,
            start_z INTEGER, length_z INTEGER,
            created_at TEXT NOT NULL, modified_at TEXT NOT NULL,
            created_by TEXT REFERENCES users(id),
            modified_by TEXT REFERENCES users(id)
        );
        PRAGMA user_version = 4;
        """)
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="v5 schema"):
        Project.open(path)
    raw = sqlite3.connect(path)
    try:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 4
    finally:
        raw.close()

    # Partial unique index on option labels.
    path2 = tmp_path / "partial-index.qlx"
    Project.create(path2, "Partial Index").close()
    conn = sqlite3.connect(path2)
    conn.executescript(
        """
        DROP INDEX idx_attribute_options_label;
        CREATE UNIQUE INDEX idx_attribute_options_label
            ON attribute_options(attribute_id, label) WHERE active = 1;
        PRAGMA user_version = 4;
        """)
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="v5 schema"):
        Project.open(path2)


def test_out_of_bounds_case_links_fail_consistency_and_restore(tmp_path):
    path = tmp_path / "bounds.qlx"
    p = Project.create(path, "Bounds")
    try:
        src = sources.add_text(p, "S", "0123456789")
        case = cases.create_case(p, "Case")
        now = "2026-01-01T00:00:00Z"
        p.execute(
            "INSERT INTO case_source_links "
            "(id, case_id, source_id, link_kind, start_x, length_x, "
            "created_at, modified_at) VALUES (?,?,?,'span',0,9999,?,?)",
            ("bad-span", case["id"], src["item_id"], now, now))
        p.commit()
        chk = p.self_check()
        assert chk["ok"] is False
        codes = {e["code"] for e in chk["v5_consistency_errors"]}
        assert "case_source_link_span_out_of_bounds" in codes
    finally:
        p.close()
    import shutil
    bad = tmp_path / "bad-bounds.bak"
    shutil.copyfile(path, bad)
    with pytest.raises(ValueError):
        restore_backup(bad, tmp_path / "out.qlx")


def test_unlinked_case_framework_summary_cleared_by_withdrawal_history(tmp_path):
    p = Project.create(tmp_path / "unlinked.qlx", "Unlinked")
    try:
        src = sources.add_text(p, "Interview", "private quote")
        case = cases.create_case(p, "Participant")
        code = coding.create_code(p, "Theme")
        cases.link_sources(p, case["id"], [src["item_id"]], link_kind="whole")
        cases.unlink_sources(p, case["id"], source_ids=[src["item_id"]])
        fw = framework.create(p, "FW", row_ids=[case["id"]],
                              column_ids=[code["id"]])
        framework.set_summary(p, fw["item_id"], case["id"], code["id"],
                              "Paraphrased summary")
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[src["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        assert p.scalar("SELECT COUNT(*) FROM framework_summaries") == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_option_scrub_collision_keeps_original_pseudonym_selectable(tmp_path):
    p = Project.create(tmp_path / "collision.qlx", "Collision")
    try:
        case, cls, attr = _select_attr(p)
        now = "2026-01-01T00:00:00Z"
        p.execute(
            "INSERT INTO attribute_options "
            "(id, attribute_id, label, value_key, ordinal, option_kind, "
            "active, created_at, modified_at) VALUES (?,?,?,?,0,'value',1,?,?)",
            ("opt-real", attr["id"], "Jane Doe", "Jane Doe", now, now))
        p.execute(
            "INSERT INTO attribute_options "
            "(id, attribute_id, label, value_key, ordinal, option_kind, "
            "active, created_at, modified_at) VALUES (?,?,?,?,1,'value',1,?,?)",
            ("opt-pseudo", attr["id"], "P01", "P01", now, now))
        cases.set_value(p, attr["id"], case["id"], "Jane Doe")
        src = sources.add_text(p, "Interview", "ordinary")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Jane Doe",
            purposes=["analysis"], source_ids=[src["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        labels = [r["label"] for r in p.query(
            "SELECT label FROM attribute_options ORDER BY ordinal")]
        assert "Jane Doe" not in labels
        assert "P01" in labels
        value = cases.set_value(p, attr["id"], case["id"], "P01")
        assert value["value_text"] == "P01"
        assert value["option_id"] == "opt-pseudo"
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_explicit_span_does_not_suppress_direct_case_target_reference(tmp_path):
    p = Project.create(tmp_path / "case-target.qlx", "Case Target")
    try:
        src = sources.add_text(p, "S", "alpha beta gamma")
        case = cases.create_case(p, "Case")
        cls = cases.create_classification(p, "Demo", kind="case")
        attr = cases.create_attribute(p, cls["id"], "Group", data_type="text")
        cases.set_value(p, attr["id"], case["id"], "G")
        code = coding.create_code(p, "Theme")
        coding.code_span(p, code["id"], src["item_id"], 6, 4)  # beta
        # Direct case-target reference on beta.
        now = "2026-01-01T00:00:00Z"
        p.execute(
            "INSERT INTO coding_references "
            "(id, code_id, source_id, ref_type, start_x, length_x, "
            "created_at, modified_at) VALUES (?,?,?,'coding',6,4,?,?)",
            ("case-ref-beta", case["id"], src["item_id"], now, now))
        p.commit()
        cases.link_sources(p, case["id"], [src["item_id"]],
                           link_kind="span",
                           spans=[{"start_x": 0, "length_x": 5}])
        res = queries.matrix_coding(
            p, [{"kind": "code", "id": code["id"]}],
            [{"kind": "attribute_value", "attribute_id": attr["id"],
              "value": "G"}])
        assert res["cells"][0][0] == 1
    finally:
        p.close()


def test_case_exclusion_covers_legacy_relationship_sources(tmp_path):
    p = Project.create(tmp_path / "legacy-excl.qlx", "Legacy Exclusion")
    try:
        case = cases.create_case(p, "Case")
        src = sources.add_text(p, "External", "external beta")
        relations.create_relationship(p, case["id"], src["item_id"])
        code = coding.create_code(p, "Theme")
        coding.code_span(p, code["id"], src["item_id"], 0, 8)
        full = json.loads(exports.build_export(
            p, "json", config={"blocks": ["extracts"]}).data)
        assert full["extracts"]
        excluded = json.loads(exports.build_export(
            p, "json", config={"blocks": ["extracts"],
                               "excluded_source_ids": [case["id"]]}).data)
        assert excluded["extracts"] == []
    finally:
        p.close()


def test_duplicate_case_names_do_not_defeat_coordinate_labels(tmp_path):
    p = Project.create(tmp_path / "dup-labels.qlx", "Dup Labels")
    try:
        src = sources.add_text(p, "S", "alpha beta")
        c1 = cases.create_case(p, "Same")
        c2 = cases.create_case(p, "Same")
        code = coding.create_code(p, "Theme")
        coding.code_span(p, code["id"], src["item_id"], 0, 5)
        coding.code_span(p, code["id"], src["item_id"], 6, 4)
        cases.link_sources(p, c1["id"], [src["item_id"]],
                           link_kind="span",
                           spans=[{"start_x": 0, "length_x": 5}])
        data = json.loads(exports.build_export(
            p, "json", config={"blocks": ["extracts"]}).data)
        by_quote = {e["quote"]: e["case"] for e in data["extracts"]}
        assert c1["id"] in by_quote["alpha"]
        assert by_quote["beta"] == ""
    finally:
        p.close()


def test_structural_validation_rejects_non_nullable_option_id(tmp_path):
    path = tmp_path / "notnull-option.qlx"
    Project.create(path, "Not Null Option").close()
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        PRAGMA foreign_keys = OFF;
        DROP INDEX idx_attr_values_option;
        DROP INDEX idx_attr_values_lookup;
        DROP TABLE attribute_values;
        CREATE TABLE attribute_values (
            id TEXT PRIMARY KEY,
            attribute_id TEXT NOT NULL REFERENCES attributes(id) ON DELETE CASCADE,
            item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
            value_text TEXT, value_number REAL, value_date TEXT,
            value_bool INTEGER,
            value_item_id TEXT REFERENCES items(id) ON DELETE SET NULL,
            option_id TEXT NOT NULL REFERENCES attribute_options(id) ON DELETE SET NULL,
            ordinal INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, modified_at TEXT NOT NULL
        );
        CREATE INDEX idx_attr_values_option ON attribute_values(option_id);
        CREATE INDEX idx_attr_values_lookup ON attribute_values(attribute_id, value_text, item_id);
        PRAGMA user_version = 5;
        """)
    conn.commit()
    conn.close()
    p = Project.open(path)
    try:
        chk = p.self_check()
        assert chk["ok"] is False
        details = " ".join(str(e.get("detail", ""))
                           for e in chk["v5_consistency_errors"])
        assert "nullable:attribute_values.option_id" in details
    finally:
        p.close()


def test_partial_table_missing_pk_and_check_rejected(tmp_path):
    path = tmp_path / "no-pk.qlx"
    Project.create(path, "No PK").close()
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        DROP TABLE consent_cases;
        CREATE TABLE consent_cases (
            consent_id TEXT NOT NULL REFERENCES consent_records(id) ON DELETE CASCADE,
            case_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL
        );
        PRAGMA user_version = 4;
        """)
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="v5 schema"):
        Project.open(path)


def test_residual_redaction_remaps_case_spans_and_keeps_valid(tmp_path):
    p = Project.create(tmp_path / "remap.qlx", "Remap")
    try:
        # Consent record with a name that appears in a surviving source.
        src = sources.add_text(p, "Withdrawn", "private")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Jane Doe",
            purposes=["analysis"], source_ids=[src["item_id"]])
        surviving = sources.add_text(
            p, "Surviving", "Jane Doe called. Alpha beta gamma.")
        case = cases.create_case(p, "Case")
        start = surviving_text = "Jane Doe called. Alpha beta gamma."
        span_start = surviving_text.index("Alpha")
        cases.link_sources(
            p, case["id"], [surviving["item_id"]], link_kind="span",
            spans=[{"start_x": span_start, "length_x": 10}])
        code = coding.create_code(p, "Theme")
        coding.code_span(p, code["id"], surviving["item_id"], span_start, 5)
        privacy.withdraw_consent(p, consent["id"], redact_residual=True)
        chk = p.self_check()
        assert chk["ok"] is True
        row = p.query_one("SELECT plain_text FROM sources WHERE item_id = ?",
                          (surviving["item_id"],))
        assert "Jane Doe" not in row["plain_text"]
        assert "Alpha" in row["plain_text"]
        link = p.query_one(
            "SELECT start_x, length_x FROM case_source_links WHERE case_id = ? "
            "AND source_id = ?", (case["id"], surviving["item_id"]))
        assert link is not None
        assert link["start_x"] + link["length_x"] <= len(row["plain_text"])
        assert row["plain_text"][link["start_x"]:link["start_x"] + link["length_x"]] \
            .startswith("Alpha")
    finally:
        p.close()


def test_span_case_scope_limits_framework_and_export_refs(tmp_path):
    p = Project.create(tmp_path / "span-scope.qlx", "Span Scope")
    try:
        src = sources.add_text(p, "S", "alpha beta gamma")
        case = cases.create_case(p, "Case")
        code = coding.create_code(p, "Theme")
        coding.code_span(p, code["id"], src["item_id"], 0, 5)   # alpha
        coding.code_span(p, code["id"], src["item_id"], 6, 4)   # beta
        cases.link_sources(p, case["id"], [src["item_id"]],
                           link_kind="span",
                           spans=[{"start_x": 0, "length_x": 5}])
        refs = framework.references_in_cell(p, case["id"], code["id"])
        assert [r["start_x"] for r in refs] == [0]
        data = json.loads(exports.build_export(
            p, "json", config={"blocks": ["extracts"],
                               "scope_ids": [case["id"]]}).data)
        assert [e["quote"] for e in data["extracts"]] == ["alpha"]
    finally:
        p.close()
