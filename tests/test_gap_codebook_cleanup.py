"""GAP-CBOOK-01 subset: dependency preview + delete cleanup with undo."""

from __future__ import annotations

import json

from qualix.db import Project
from qualix.services import audit, codebook, coding, framework, items, matrices, sources


def test_dependencies_and_delete_cleanup_with_undo(tmp_path):
    p = Project.create(tmp_path / "codebook.qlx", "Codebook cleanup")
    try:
        src = sources.add_text(p, "Interview", "alpha beta gamma")
        code_a = coding.create_code(p, "Theme A")
        code_b = coding.create_code(p, "Theme B")
        coding.code_span(p, code_a["id"], src["item_id"], 0, 5)
        coding.code_span(p, code_b["id"], src["item_id"], 6, 4)

        matrix = matrices.save(
            p, "Actions by theme",
            config={"rows": [{"kind": "code", "id": code_a["id"]}],
                    "columns": [{"kind": "code", "id": code_b["id"]}],
                    "count": "references"},
            data={"cells": [[1]]},
        )
        fw = framework.create(
            p, "Framework", row_ids=[src["item_id"]],
            column_ids=[code_a["id"], code_b["id"]])
        framework.set_summary(p, fw["item_id"], src["item_id"], code_a["id"],
                              "Summary for A")
        framework.set_summary(p, fw["item_id"], src["item_id"], code_b["id"],
                              "Summary for B")

        deps = codebook.dependencies(p, [code_a["id"]])
        assert deps["counts"]["references"] == 1
        assert [x["item_id"] for x in deps["details"]["matrices"]] == [
            matrix["item_id"]]
        assert [x["item_id"] for x in deps["details"]["framework_matrices"]] == [
            fw["item_id"]]

        items.delete(p, code_a["id"])
        assert items.get(p, code_a["id"]) is None
        matrix_row = p.query_one(
            "SELECT config, data FROM matrices WHERE item_id = ?",
            (matrix["item_id"],))
        cfg = json.loads(matrix_row["config"])
        assert cfg["rows"] == []
        assert cfg["columns"] == [{"kind": "code", "id": code_b["id"]}]
        assert matrix_row["data"] == "{}"
        fw_row = p.query_one(
            "SELECT config FROM framework_matrices WHERE item_id = ?", (fw["item_id"],))
        fw_cfg = json.loads(fw_row["config"])
        assert fw_cfg["columns"] == [code_b["id"]]
        view = framework.view(p, fw["item_id"])  # must not crash
        assert [c["id"] for c in view["columns"]] == [code_b["id"]]
        assert f"{src['item_id']}|{code_b['id']}" in view["cells"]
        assert view["cells"][f"{src['item_id']}|{code_b['id']}"]["summary"] == \
            "Summary for B"
        assert audit.verify_chain(p)["ok"] is True

        # Undo restores the code, matrix config/data and framework column/cell.
        audit.undo_last(p)
        assert items.get(p, code_a["id"]) is not None
        matrix_row = p.query_one(
            "SELECT config, data FROM matrices WHERE item_id = ?",
            (matrix["item_id"],))
        cfg = json.loads(matrix_row["config"])
        assert cfg["rows"] == [{"kind": "code", "id": code_a["id"]}]
        assert json.loads(matrix_row["data"]) == {"cells": [[1]]}
        view = framework.view(p, fw["item_id"])
        assert {c["id"] for c in view["columns"]} == {code_a["id"], code_b["id"]}
        assert view["cells"][f"{src['item_id']}|{code_a['id']}"]["summary"] == \
            "Summary for A"
        assert audit.verify_chain(p)["ok"] is True
        # Stored autonomy policy lists live under ai.autonomy.policy.
        p.update_settings(ai={"enabled": True, "autonomy": {
            "mode": "cruise", "policy": {
                "allowed_code_ids": [code_a["id"]]}}})
        deps_policy = codebook.dependencies(p, [code_a["id"]])
        assert deps_policy["details"]["ai_policy"] == {
            "allowed_code_ids": [code_a["id"]]}
        assert deps_policy["can_delete"] is False
        assert "autonomy_policy_references_codes" in deps_policy["blockers"]
    finally:
        p.close()


def test_dependencies_detect_codes_array_and_report_qql_parse_failures(tmp_path):
    from qualix.services import saved_queries

    p = Project.create(tmp_path / "codebook-qql.qlx", "Codebook QQL")
    try:
        code_a = coding.create_code(p, "Theme A")
        code_b = coding.create_code(p, "Theme B")
        q = saved_queries.create_query(
            p, name="A or B", query_type="coding",
            criteria={"criteria": {"op": "OR", "children": [
                {"codes": [code_a["id"], code_b["id"]]}]}})
        deps = codebook.dependencies(p, [code_a["id"]])
        assert [x["item_id"] for x in deps["details"]["saved_queries"]] == [q["item_id"]]
        assert "saved_queries_reference_codes" in deps["warnings"]

        qql = saved_queries.create_query(
            p, name="Broken QQL", query_type="qql",
            criteria={"expression": 'code("Theme A")'})
        # Corrupt the stored expression to simulate a query that cannot be
        # parsed during dependency preview; preview must surface a warning
        # rather than silently treating it as dependency-free.
        p.execute("UPDATE queries SET criteria = ? WHERE item_id = ?",
                  (json.dumps({"expression": "code("}), qql["item_id"]))
        p.commit()
        deps = codebook.dependencies(p, [code_a["id"]])
        assert any(x["item_id"] == qql["item_id"]
                   for x in deps["details"]["query_errors"])
        assert "saved_query_parse_failed" in deps["warnings"]
    finally:
        p.close()
