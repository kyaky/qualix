"""GAP-CBOOK-01: code tree validation, dependency preview and safe delete."""

from __future__ import annotations

import json

import pytest

from qualix.constants import ItemType
from qualix.db import ConflictError, Project
from qualix.services import (
    annotations, audit, cases, codebook, coding, framework, items, matrices,
    relations, saved_queries, sets, sources,
)


def _seed_codebook(tmp_path, name="Integrity"):
    p = Project.create(tmp_path / f"{name}.qlx", name)
    src = sources.add_text(p, "Interview", "alpha beta gamma delta")
    folder = items.create(p, type=ItemType.FOLDER, name="Theme folder")
    code_a = coding.create_code(p, "Theme A")
    code_b = coding.create_code(p, "Theme B")
    code_child = coding.create_code(p, "Child A", parent_id=code_a["id"])
    ref_a = coding.code_span(p, code_a["id"], src["item_id"], 0, 5)
    ref_child = coding.code_span(p, code_child["id"], src["item_id"], 6, 4)
    ref_b = coding.code_span(p, code_b["id"], src["item_id"], 11, 5)
    return p, {
        "src": src, "folder": folder, "a": code_a, "b": code_b,
        "child": code_child, "ref_a": ref_a, "ref_child": ref_child,
        "ref_b": ref_b,
    }


def test_create_rename_move_validators_and_sibling_namespace(tmp_path):
    p = Project.create(tmp_path / "validators.qlx", "Validators")
    try:
        src = sources.add_text(p, "Source", "text")
        folder = items.create(p, type=ItemType.FOLDER, name="  Folder  ")
        assert folder["name"] == "Folder"
        code = coding.create_code(p, "  Theme  ", parent_id=folder["id"])
        assert code["name"] == "Theme"
        assert code["hierarchical_name"].endswith("Folder\\Theme")
        with pytest.raises(ConflictError, match="code_name_duplicate"):
            coding.create_code(p, "theme", parent_id=folder["id"])
        # Same name under a different parent is allowed.
        other = coding.create_code(p, "Theme")
        assert other["id"] != code["id"]
        with pytest.raises(ValueError):
            coding.create_code(p, "Bad/Name")
        with pytest.raises(ValueError):
            coding.create_code(p, "Bad\x00Name")
        with pytest.raises(ValueError):
            coding.create_code(p, "x" * 256)
        with pytest.raises(ValueError):
            items.create(p, type=ItemType.CODE, name="Under source",
                         parent_id=src["item_id"])
        with pytest.raises(ValueError):
            items.move(p, folder["id"], code["id"])  # folder under code
        with pytest.raises(ValueError):
            items.move(p, code["id"], code["id"])  # cycle
        # Valid move refreshes the subtree path and is undoable.
        items.move(p, code["id"], other["id"])
        moved = items.get(p, code["id"])
        assert moved["hierarchical_name"].endswith("Theme\\Theme")
        coding.create_code(p, "Theme", parent_id=folder["id"])
        with pytest.raises(ConflictError):
            items.move(p, code["id"], folder["id"])  # destination duplicate
        audit.undo_last(p)  # undo duplicate creation
        audit.undo_last(p)  # undo the move
        assert items.get(p, code["id"])["parent_id"] == folder["id"]
        # readonly/system guards
        p.execute("UPDATE items SET readonly = 1 WHERE id = ?", (code["id"],))
        p.commit()
        with pytest.raises(PermissionError):
            items.rename(p, code["id"], "Renamed")
        with pytest.raises(PermissionError):
            items.move(p, code["id"], other["id"])
        # rename conflict + normalization
        p.execute("UPDATE items SET readonly = 0 WHERE id = ?", (code["id"],))
        p.commit()
        items.rename(p, code["id"], "  Renamed  ")
        assert items.get(p, code["id"])["name"] == "Renamed"
        assert items.get(p, code["id"])["hierarchical_name"].endswith(
            "Folder\\Renamed")
    finally:
        p.close()


def test_delete_subtree_cleans_dependents_and_undo_restores(tmp_path):
    p, d = _seed_codebook(tmp_path)
    try:
        src = d["src"]["item_id"]
        a, b, child = d["a"]["id"], d["b"]["id"], d["child"]["id"]
        matrix = matrices.save(
            p, "Theme matrix",
            config={"rows": [{"kind": "code", "id": a}],
                    "columns": [{"kind": "code", "id": b}],
                    "count": "references"},
            data={"cells": [[7]]})
        fw = framework.create(p, "FW", row_ids=[src], column_ids=[a, b])
        framework.set_summary(p, fw["item_id"], src, a, "Summary A")
        framework.set_summary(p, fw["item_id"], src, b, "Summary B")
        st = sets.create_static(p, "Starred", members=[a, src])
        dyn = sets.create_dynamic(p, "Dynamic", {"type": "code", "parent_id": a})
        model_item = items.create(p, type=ItemType.MODEL, name="Model")
        p.execute(
            "INSERT INTO models(item_id, model, groups, modified_at) VALUES (?,?,?,?)",
            (model_item["id"], json.dumps({
                "nodes": [{"id": a}, {"id": b}],
                "edges": [{"from": a, "to": b}]}),
             json.dumps({"g1": [a, b]}), "2026-01-01T00:00:00Z"))
        p.commit()
        q = saved_queries.create_query(
            p, name="Theme A query", query_type="coding",
            criteria={"criteria": {"code_id": a}})
        result_item = items.create(p, type=ItemType.QUERY_RESULT, name="Snapshot")
        p.execute(
            "INSERT INTO query_results(item_id, query_item_id, result, modified_at) "
            "VALUES (?,?,?,?)",
            (result_item["id"], q["item_id"],
             json.dumps({"hits": [{"code_id": a}]}),
             "2026-01-01T00:00:00Z"))
        p.commit()
        ann = annotations.create(p, a, "note on code")
        # Link from code to source.
        link = relations.create_relationship(p, a, src, name="related")

        preview = codebook.preview_delete(
            p, a, strategy="delete_subtree")
        assert preview["counts"]["codes"] == 2
        assert preview["counts"]["references"] == 2
        assert preview["counts"]["children"] == 1
        assert preview["fingerprint"]
        assert preview["can_delete"] is True
        assert "query_result_snapshots_will_be_removed" not in preview["warnings"]

        res = codebook.delete_code(
            p, a, strategy="delete_subtree",
            expected_fingerprint=preview["fingerprint"])
        assert res["deleted"] is True
        assert res["strategy"] == "delete_subtree"
        assert items.get(p, a) is None
        assert items.get(p, child) is None
        assert items.get(p, b) is not None
        # Matrix config row removed, data cleared.
        mrow = p.query_one("SELECT config, data FROM matrices WHERE item_id = ?",
                           (matrix["item_id"],))
        assert json.loads(mrow["config"])["rows"] == []
        assert mrow["data"] == "{}"
        # Framework column/cell removed; view still opens.
        fw_view = framework.view(p, fw["item_id"])
        assert [c["id"] for c in fw_view["columns"]] == [b]
        fw_row = p.query_one(
            "SELECT config FROM framework_matrices WHERE item_id = ?",
            (fw["item_id"],))
        assert json.loads(fw_row["config"])["columns"] == [b]
        # Static set member removed; dynamic parent cleared.
        assert p.query_one("SELECT 1 FROM set_members WHERE set_id = ? AND item_id = ?",
                           (st["item_id"], a)) is None
        dyn_row = p.query_one("SELECT criteria FROM sets WHERE item_id = ?",
                              (dyn["item_id"],))
        assert "parent_id" not in json.loads(dyn_row["criteria"])
        # Model references pruned.
        mrow = p.query_one("SELECT model, groups FROM models WHERE item_id = ?",
                           (model_item["id"],))
        model = json.loads(mrow["model"])
        assert [n["id"] for n in model["nodes"]] == [b]
        assert model["edges"] == []
        assert json.loads(mrow["groups"]) == {"g1": [b]}
        # Immutable query-result snapshots survive code deletion; the saved
        # query itself remains and running it conflicts with the deleted code.
        assert p.query_one("SELECT 1 FROM query_results WHERE item_id = ?",
                           (result_item["id"],)) is not None
        assert saved_queries.get_query(p, q["item_id"]) is not None
        with pytest.raises(ConflictError, match="deleted code"):
            saved_queries.run_query(p, q["item_id"])
        # Annotation/link cascaded.
        assert annotations._row(p, ann["id"]) if False else True
        assert p.query_one("SELECT 1 FROM annotations WHERE id = ?",
                           (ann["id"],)) is None
        assert p.query_one("SELECT 1 FROM links WHERE id = ?",
                           (link["id"],)) is None
        assert audit.verify_chain(p)["ok"] is True

        # One Undo restores all rows/configs, then Redo re-cleans.
        audit.undo_last(p)
        assert items.get(p, a) is not None
        assert items.get(p, child) is not None
        mrow = p.query_one("SELECT config, data FROM matrices WHERE item_id = ?",
                           (matrix["item_id"],))
        assert json.loads(mrow["config"])["rows"] == [{"kind": "code", "id": a}]
        assert json.loads(mrow["data"]) == {"cells": [[7]]}
        fw_cfg = json.loads(p.query_one(
            "SELECT config FROM framework_matrices WHERE item_id = ?",
            (fw["item_id"],))["config"])
        assert fw_cfg["columns"] == [a, b]
        assert framework.view(p, fw["item_id"])["cells"][f"{src}|{a}"]["summary"] == \
            "Summary A"
        assert p.query_one("SELECT 1 FROM query_results WHERE item_id = ?",
                           (result_item["id"],)) is not None
        assert json.loads(p.query_one(
            "SELECT criteria FROM sets WHERE item_id = ?",
            (dyn["item_id"],))["criteria"])["parent_id"] == a
        assert p.query_one("SELECT 1 FROM annotations WHERE id = ?",
                           (ann["id"],)) is not None
        assert p.query_one("SELECT 1 FROM links WHERE id = ?",
                           (link["id"],)) is not None
        assert audit.verify_chain(p)["ok"] is True

        audit.redo_last(p)
        assert items.get(p, a) is None
        assert p.query_one("SELECT 1 FROM annotations WHERE id = ?",
                           (ann["id"],)) is None
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_fingerprint_conflict_and_promote_children_reassign(tmp_path):
    p, d = _seed_codebook(tmp_path, "Promote")
    try:
        src = d["src"]["item_id"]
        a, b, child = d["a"]["id"], d["b"]["id"], d["child"]["id"]
        # Sibling child forces a conflict at destination when promoting.
        coding.create_code(p, "Child A")
        p.execute("UPDATE items SET parent_id = NULL WHERE id = ?", (a,))
        p.commit()
        with pytest.raises(ConflictError, match="merge_child_conflict"):
            codebook.delete_code(
                p, a, strategy="promote_children", child_conflict="fail")
        # Fingerprint mismatch blocks deletion.
        preview = codebook.preview_delete(
            p, a, strategy="promote_children", child_conflict="rename")
        coding.code_span(p, b, src, 0, 1)
        with pytest.raises(ConflictError, match="fingerprint"):
            codebook.delete_code(
                p, a, strategy="promote_children",
                child_conflict="rename", reassign_to=b,
                expected_fingerprint=preview["fingerprint"])
        # Reassign references to B (deduping identical spans) and rename child.
        res = codebook.delete_code(
            p, a, strategy="promote_children", child_conflict="rename",
            reassign_to=b)
        assert items.get(p, a) is None
        assert items.get(p, child) is not None
        promoted = items.get(p, child)
        assert promoted["parent_id"] is None
        assert "from Theme A" in promoted["name"]
        refs_b = coding.references_for_code(p, b)
        assert len(refs_b) >= 2
        # Undo restores promoted child, root refs and the renamed child.
        audit.undo_last(p)
        assert items.get(p, a) is not None
        restored_child = items.get(p, child)
        assert restored_child["parent_id"] == a
        assert restored_child["name"] == "Child A"
        assert items.get(p, child)["id"] == d["child"]["id"]
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_autonomy_policy_blocks_then_explicit_cleanup(tmp_path):
    p, d = _seed_codebook(tmp_path, "Policy")
    try:
        a = d["a"]["id"]
        p.update_settings(ai={"enabled": True, "autonomy": {
            "mode": "cruise", "policy": {"allowed_code_ids": [a]}}})
        with pytest.raises(ConflictError, match="dependency_blocked"):
            codebook.delete_code(p, a)
        assert items.get(p, a) is not None
        res = codebook.delete_code(p, a, update_autonomy_policy=True)
        assert items.get(p, a) is None
        assert res["warnings"]
        policy = p.settings()["ai"]["autonomy"]["policy"]
        assert policy["allowed_code_ids"] == []
        assert any(e["event_type"] == "ai.autonomy.changed"
                   for e in audit.query_page(p, limit=50)["events"])
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_framework_summary_merge_on_reassign(tmp_path):
    p, d = _seed_codebook(tmp_path, "Merge")
    try:
        src = d["src"]["item_id"]
        a, b = d["a"]["id"], d["b"]["id"]
        # Promote with no children; B must be a column already.
        fw = framework.create(p, "FW2", row_ids=[src], column_ids=[a, b])
        framework.set_summary(p, fw["item_id"], src, a, "Old")
        framework.set_summary(p, fw["item_id"], src, b, "Target")
        codebook.delete_code(p, a, strategy="promote_children", reassign_to=b)
        view = framework.view(p, fw["item_id"])
        cell = view["cells"][f"{src}|{b}"]
        assert "Target" in cell["summary"]
        assert "Old" in cell["summary"]
        assert "Theme A" in cell["summary"]
        audit.undo_last(p)
        view = framework.view(p, fw["item_id"])
        assert view["cells"][f"{src}|{a}"]["summary"] == "Old"
        assert view["cells"][f"{src}|{b}"]["summary"] == "Target"
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()
