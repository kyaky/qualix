"""Regression tests for the framework PR-4 re-audit findings."""

from __future__ import annotations

import json
import sqlite3

import pytest

from qualix.db import ConflictError, Project, restore_backup
from qualix.services import (audit, cases, codebook, coding, exports, framework,
                             items, privacy, sources)


NOW = "2026-01-01T00:00:00Z"


def _insert_link(project, link_id, row_id, col_id, *, source_id=None,
                 ref_id=None, start_x=0, length_x=5, summary_start=0,
                 summary_length=4):
    project.execute(
        "INSERT INTO framework_summary_links(id, row_item_id, col_item_id, "
        "coding_reference_id, source_id, start_x, length_x, summary_start, "
        "summary_length, summary_quote, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (link_id, row_id, col_id, ref_id, source_id, start_x, length_x,
         summary_start, summary_length, "conf", NOW))
    project.commit()


def _withdraw_source(project, source_id, *, code="P01"):
    consent = privacy.create_consent(
        project, participant_code=code, purposes=["analysis"],
        source_ids=[source_id])
    return privacy.withdraw_consent(project, consent["id"])


def test_p0_uncoding_reference_only_link_then_withdraw_scrubs_summary(tmp_path):
    p = Project.create(tmp_path / "uncode-withdraw.qlx", "Uncode Withdraw")
    try:
        a = sources.add_text(p, "A", "public summary row")
        b = sources.add_text(p, "B", "private participant text")
        code = coding.create_code(p, "Theme")
        ref = coding.code_span(p, code["id"], b["item_id"], 0, 7)
        fw = framework.create(p, "FW", row_ids=[a["item_id"]],
                              column_ids=[code["id"]])
        framework.set_summary(p, fw["item_id"], a["item_id"], code["id"],
                              "paraphrase of B private material")
        _insert_link(p, "link-ref", a["item_id"], code["id"], ref_id=ref["id"])
        coding.delete_reference(p, ref["id"])
        assert p.scalar("SELECT COUNT(*) FROM framework_summary_links") == 0
        _withdraw_source(p, b["item_id"])
        assert p.scalar("SELECT COUNT(*) FROM framework_summaries") == 0
        blob = str(p.scalar(
            "SELECT GROUP_CONCAT(forward || inverse, ' ') "
            "FROM command_journal") or "")
        assert "paraphrase of B private material" not in blob
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_pruned_link_undo_redo_cannot_resurrect_withdrawn_summary(tmp_path):
    p = Project.create(tmp_path / "prune-withdraw.qlx", "Prune Withdraw")
    try:
        a = sources.add_text(p, "A", "public summary row")
        b = sources.add_text(p, "B", "private participant text")
        code = coding.create_code(p, "Theme")
        fw = framework.create(p, "FW", row_ids=[a["item_id"]],
                              column_ids=[code["id"]])
        framework.set_summary(p, fw["item_id"], a["item_id"], code["id"],
                              "confidential paraphrase of B")
        _insert_link(p, "link-span", a["item_id"], code["id"],
                     source_id=b["item_id"], summary_start=5,
                     summary_length=4)
        # Shortening prunes the anchor (start 5 >= length 1).
        framework.set_summary(p, fw["item_id"], a["item_id"], code["id"], "x")
        assert p.scalar("SELECT COUNT(*) FROM framework_summary_links") == 0
        _withdraw_source(p, b["item_id"])
        assert p.scalar("SELECT COUNT(*) FROM framework_summaries") == 0
        blob = str(p.scalar(
            "SELECT GROUP_CONCAT(forward || inverse, ' ') "
            "FROM command_journal") or "")
        assert "confidential paraphrase of B" not in blob
        audit.undo_last(p)
        audit.redo_last(p)
        view = framework.view(p, fw["item_id"])
        assert view["cells"][f"{a['item_id']}|{code['id']}"]["summary"] == ""
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p0_excluded_source_export_hides_linked_summary(tmp_path):
    p = Project.create(tmp_path / "export-link.qlx", "Export Link")
    try:
        a = sources.add_text(p, "A", "public summary row")
        b = sources.add_text(p, "B", "private participant text")
        code = coding.create_code(p, "Theme")
        fw = framework.create(p, "FW", row_ids=[a["item_id"]],
                              column_ids=[code["id"]])
        framework.set_summary(p, fw["item_id"], a["item_id"], code["id"],
                              "secret linked paraphrase")
        _insert_link(p, "link-span", a["item_id"], code["id"],
                     source_id=b["item_id"])
        bundle = json.loads(exports.build_export(
            p, "json",
            config={"blocks": ["frameworks"],
                    "excluded_source_ids": [b["item_id"]]}).data)
        fws = bundle.get("frameworks") or []
        assert fws and fws[0]["cells"] == [[""]]
        # Without exclusion the summary remains available.
        full = json.loads(exports.build_export(
            p, "json", config={"blocks": ["frameworks"]}).data)
        assert full["frameworks"][0]["cells"] == [["secret linked paraphrase"]]
    finally:
        p.close()


def test_p1_damaged_current_v5_backup_is_not_additively_repaired(tmp_path):
    path = tmp_path / "damaged.qlx"
    p = Project.create(path, "Damaged")
    try:
        src = sources.add_text(p, "S", "alpha beta")
        code = coding.create_code(p, "Theme")
        fw = framework.create(p, "FW", row_ids=[src["item_id"]],
                              column_ids=[code["id"]])
        framework.set_summary(p, fw["item_id"], src["item_id"], code["id"], "S")
        _insert_link(p, "link", src["item_id"], code["id"],
                     source_id=src["item_id"])
    finally:
        p.close()
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript(
            "DROP TABLE framework_summary_links; DROP TABLE code_recent;")
        conn.commit()
    finally:
        conn.close()
    target = tmp_path / "restored.qlx"
    with pytest.raises(ValueError, match="not a valid qualix project"):
        restore_backup(path, target)
    assert not target.exists()


def test_p1_reassign_redo_keeps_references_and_links(tmp_path):
    p = Project.create(tmp_path / "reassign-redo.qlx", "Reassign Redo")
    try:
        src = sources.add_text(p, "S", "alpha beta")
        a = coding.create_code(p, "A")
        b = coding.create_code(p, "B")
        ref = coding.code_span(p, a["id"], src["item_id"], 0, 5)
        fw = framework.create(p, "FW", row_ids=[src["item_id"]],
                              column_ids=[a["id"], b["id"]])
        framework.set_summary(p, fw["item_id"], src["item_id"], a["id"], "Old")
        _insert_link(p, "link-span", src["item_id"], a["id"],
                     source_id=src["item_id"], ref_id=ref["id"])
        _insert_link(p, "link-ref", src["item_id"], a["id"], ref_id=ref["id"],
                     start_x=0, length_x=0)
        codebook.delete_code(p, a["id"], strategy="promote_children",
                             reassign_to=b["id"])
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 1
        audit.undo_last(p)
        audit.redo_last(p)
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 1
        assert p.scalar("SELECT COUNT(*) FROM framework_summary_links") == 2
        assert p.scalar(
            "SELECT code_id FROM coding_references LIMIT 1") == b["id"]
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_source_delete_with_reference_only_link_is_undoable(tmp_path):
    p = Project.create(tmp_path / "delete-link.qlx", "Delete Link")
    try:
        a = sources.add_text(p, "A", "surviving summary row")
        b = sources.add_text(p, "B", "to delete text")
        code = coding.create_code(p, "Theme")
        ref = coding.code_span(p, code["id"], b["item_id"], 0, 4)
        fw = framework.create(p, "FW", row_ids=[a["item_id"]],
                              column_ids=[code["id"]])
        framework.set_summary(p, fw["item_id"], a["item_id"], code["id"], "S")
        _insert_link(p, "link-ref", a["item_id"], code["id"], ref_id=ref["id"],
                     start_x=0, length_x=0)
        items.delete(p, b["item_id"])
        assert p.scalar("SELECT COUNT(*) FROM framework_summary_links") == 0
        assert p.self_check()["ok"] is True
        audit.undo_last(p)
        assert p.scalar("SELECT COUNT(*) FROM framework_summary_links") == 1
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_duplicate_reassign_relinks_reference_only_anchor(tmp_path):
    p = Project.create(tmp_path / "dup-relink.qlx", "Dup Relink")
    try:
        src = sources.add_text(p, "S", "alpha beta")
        a = coding.create_code(p, "A")
        b = coding.create_code(p, "B")
        ref_a = coding.code_span(p, a["id"], src["item_id"], 0, 5)
        ref_b = coding.code_span(p, b["id"], src["item_id"], 0, 5)
        fw = framework.create(p, "FW", row_ids=[src["item_id"]],
                              column_ids=[a["id"], b["id"]])
        framework.set_summary(p, fw["item_id"], src["item_id"], a["id"], "S")
        _insert_link(p, "link-ref", src["item_id"], a["id"], ref_id=ref_a["id"],
                     start_x=0, length_x=0)
        codebook.delete_code(p, a["id"], strategy="promote_children",
                             reassign_to=b["id"])
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 1
        link = p.query_one("SELECT * FROM framework_summary_links WHERE id = 'link-ref'")
        assert link is not None and link["coding_reference_id"] == ref_b["id"]
        assert p.self_check()["ok"] is True
        audit.undo_last(p)
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 2
        restored = p.query_one("SELECT * FROM framework_summary_links WHERE id = 'link-ref'")
        assert restored["coding_reference_id"] == ref_a["id"]
        audit.redo_last(p)
        assert p.query_one("SELECT * FROM framework_summary_links WHERE id = 'link-ref'")[
            "coding_reference_id"] == ref_b["id"]
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_summary_revision_not_reused_after_undo(tmp_path):
    p = Project.create(tmp_path / "rev-undo.qlx", "Revision Undo")
    try:
        src = sources.add_text(p, "S", "alpha")
        code = coding.create_code(p, "Theme")
        fw = framework.create(p, "FW", row_ids=[src["item_id"]],
                              column_ids=[code["id"]])
        rid, cid = src["item_id"], code["id"]
        framework.set_summary(p, fw["item_id"], rid, cid, "one")
        framework.set_summary(p, fw["item_id"], rid, cid, "two",
                              expected_revision=1)
        assert framework.view(p, fw["item_id"])["cells"][f"{rid}|{cid}"]["revision"] == 2
        audit.undo_last(p)
        assert framework.view(p, fw["item_id"])["cells"][f"{rid}|{cid}"]["summary"] == "one"
        framework.set_summary(p, fw["item_id"], rid, cid, "three",
                              expected_revision=1)
        assert framework.view(p, fw["item_id"])["cells"][f"{rid}|{cid}"]["revision"] == 3
        with pytest.raises(ConflictError, match="revision changed"):
            framework.set_summary(p, fw["item_id"], rid, cid, "stale",
                                  expected_revision=2)
        framework.set_summary(p, fw["item_id"], rid, cid, "four",
                              expected_revision=3)
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_p1_classic_framework_save_uses_revision_and_privacy_guards(tmp_path):
    from pathlib import Path
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    p = Project.create(tmp_path / "classic.qlx", "Classic")
    try:
        src = sources.add_text(p, "A", "surviving row")
        other = sources.add_text(p, "B", "withdrawn row")
        code = coding.create_code(p, "Theme")
        fw = framework.create(p, "FW", row_ids=[src["item_id"]],
                              column_ids=[code["id"]])
        framework.set_summary(p, fw["item_id"], src["item_id"], code["id"], "S")
        _withdraw_source(p, other["item_id"])
    finally:
        p.close()
    js = (Path(__file__).resolve().parents[1] / "src" / "qualix" / "web" /
          "static" / "app.js").read_text(encoding="utf-8")
    assert "expected_privacy_revision: expectedPrivacy" in js
    assert "expected_revision: parseInt(ta.dataset.rev" in js
    client = TestClient(create_app(tmp_path / "classic.qlx"))
    try:
        view = client.get(f"/api/frameworks/{fw['item_id']}")
        assert view.status_code == 200, view.text
        data = view.json()
        rid, cid = src["item_id"], code["id"]
        cell = data["cells"][f"{rid}|{cid}"]
        # A freshly opened editor after withdrawal can still save using the
        # current privacy generation, while a stale revision is rejected.
        ok = client.post(f"/api/frameworks/{fw['item_id']}/cells", json={
            "row_item_id": rid, "col_item_id": cid, "summary": "fresh",
            "expected_revision": cell["revision"],
            "expected_privacy_revision": data["privacy_revision"]})
        assert ok.status_code == 200, ok.text
        stale = client.post(f"/api/frameworks/{fw['item_id']}/cells", json={
            "row_item_id": rid, "col_item_id": cid, "summary": "stale",
            "expected_revision": cell["revision"],
            "expected_privacy_revision": data["privacy_revision"]})
        assert stale.status_code == 409, stale.text
    finally:
        client.close()


def test_p1_case_target_span_does_not_match_region_relative_ref(tmp_path):
    p = Project.create(tmp_path / "region-coverage.qlx", "Region Coverage")
    try:
        src = sources.add_text(p, "S", "alpha beta gamma")
        case = cases.create_case(p, "Case")
        code = coding.create_code(p, "Theme")
        region = sources.add_region(p, src["item_id"], "beta", start_x=6,
                                    length_x=4)
        region_ref = coding.code_span(p, code["id"], src["item_id"], 0, 4,
                                      region_id=region["id"])
        p.execute(
            "INSERT INTO coding_references(id, code_id, source_id, ref_type, "
            "start_x, length_x, created_at, modified_at) VALUES "
            "(?,?,?,'coding',0,5,?,?)",
            ("case-target", case["id"], src["item_id"], NOW, NOW))
        p.commit()
        refs = framework.references_in_cell(p, case["id"], code["id"])
        assert [r["id"] for r in refs] == []
        # A case-target coding inside the same region still matches itself.
        p.execute(
            "INSERT INTO coding_references(id, code_id, source_id, region_id, "
            "ref_type, start_x, length_x, created_at, modified_at) VALUES "
            "(?,?,?,?, 'coding',0,4,?,?)",
            ("case-target-region", case["id"], src["item_id"],
             region["id"], NOW, NOW))
        p.commit()
        refs = framework.references_in_cell(p, case["id"], code["id"])
        assert [r["id"] for r in refs] == [region_ref["id"]]
    finally:
        p.close()
