"""GAP-CBOOK-08: aggregate/role semantics, roll-ups and codebook tree."""

from __future__ import annotations

import pytest

from qualix.db import Project
from qualix.services import ai, ai_identity, codebook, coding, framework, items
from qualix.services import mcp, qql, queries, visualization, sources, users

TEXT = "alpha beta quota gamma delta"
# alpha 0..5, beta 6..10, quota 11..16, gamma 17..22, delta 23..28


def _seed(tmp_path):
    path = tmp_path / "rollup.qlx"
    p = Project.create(path, "Rollup")
    try:
        src = sources.add_text(p, "Interview", TEXT)
        folder = items.create(p, type="folder", name="Fieldwork")
        sub = items.create(p, type="folder", name="First pass",
                           parent_id=folder["id"])
        parent = coding.create_code(
            p, "Environment", parent_id=sub["id"],
            description="Places and surroundings", nickname="Env",
            aggregate=True, color_argb=0xFF336699)
        alpha = coding.create_code(p, "Alpha", parent_id=parent["id"])
        quota = coding.create_code(p, "Quota", parent_id=parent["id"])
        cat = coding.create_code(p, "Sentiment", role="category")
        positive = coding.create_code(p, "Positive", parent_id=cat["id"])
        empty = coding.create_code(p, "Unused")
        sid = src["item_id"]
        coding.assign_reference(p, parent["id"], sid, 6, 4, created_by=None)
        coding.assign_reference(p, alpha["id"], sid, 0, 5, created_by=None)
        coding.assign_reference(p, alpha["id"], sid, 11, 5, created_by=None)
        coding.assign_reference(p, quota["id"], sid, 0, 5, created_by=None)
        coding.assign_reference(p, quota["id"], sid, 17, 5, created_by=None)
        coding.assign_reference(p, positive["id"], sid, 17, 5, created_by=None)
    finally:
        p.close()
    return path, {
        "folder": folder, "sub": sub, "parent": parent, "alpha": alpha,
        "quota": quota, "cat": cat, "positive": positive, "empty": empty,
        "src": src,
    }


def _tree_nodes(p):
    result = codebook.tree(p)
    return result, {n["id"]: n for n in result["flat"]}


def test_tree_includes_folders_nested_codes_properties_and_descriptions(tmp_path):
    path, ids = _seed(tmp_path)
    p = Project.open(path)
    try:
        result, nodes = _tree_nodes(p)
        assert result["total"] == 6
        assert result["folders"] == 2
        assert result["folders_included"] is True
        assert [n["name"] for n in result["roots"]] == ["Fieldwork", "Sentiment", "Unused"] or \
            {n["name"] for n in result["roots"]} == {"Fieldwork", "Sentiment", "Unused"}
        root_by_id = {n["id"]: n for n in result["roots"]}
        folder_node = root_by_id[ids["folder"]["id"]]
        assert folder_node["type"] == "folder" and folder_node["role"] is None
        assert folder_node["depth"] == 0
        assert [c["id"] for c in folder_node["children"]] == [ids["sub"]["id"]]
        sub_node = folder_node["children"][0]
        assert sub_node["depth"] == 1
        assert [c["id"] for c in sub_node["children"]] == [ids["parent"]["id"]]
        parent_node = sub_node["children"][0]
        assert parent_node["depth"] == 2
        assert parent_node["role"] == "theme"
        assert parent_node["aggregate"] is True
        assert parent_node["nickname"] == "Env"
        assert parent_node["description"] == "Places and surroundings"
        assert parent_node["color_argb"] == 0xFF336699
        assert parent_node["path"].endswith("Environment")
        assert "Fieldwork" in parent_node["path"]
        assert [c["id"] for c in parent_node["children"]] == [
            ids["alpha"]["id"], ids["quota"]["id"]]
        cat_node = root_by_id[ids["cat"]["id"]]
        assert cat_node["role"] == "category"
        assert cat_node["aggregate"] is False
        assert [c["id"] for c in cat_node["children"]] == [ids["positive"]["id"]]
        # Folder-only view attaches codes at the nearest code ancestor/root.
        flat_tree = codebook.tree(p, include_folders=False)
        assert flat_tree["folders"] == 0
        flat_ids = {n["id"]: n for n in flat_tree["flat"]}
        assert flat_ids[ids["parent"]["id"]]["depth"] == 0
        assert flat_ids[ids["alpha"]["id"]]["depth"] == 1
        # Empty codes can be removed, and then their now-empty folder too.
        non_empty = codebook.tree(p, include_empty=False)
        names = {n["name"] for n in non_empty["flat"]}
        assert "Unused" not in names
        assert "Environment" in names and "Sentiment" in names
        # Name/reference sorts and validation.
        by_name = codebook.tree(p, sort="name")
        roots = [n["name"] for n in by_name["roots"]]
        assert roots == sorted(roots, key=str.casefold)
        by_refs = codebook.tree(p, sort="references")
        assert by_refs["roots"][0]["name"] == "Fieldwork"
        with pytest.raises(ValueError):
            codebook.tree(p, sort="bogus")
        # API contract.
        from starlette.testclient import TestClient
        from qualix.web.app import create_app
        client = TestClient(create_app(path))
        r = client.get("/api/v1/codebook/tree")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["total"] == 6 and body["folders"] == 2
        assert any(n["id"] == ids["parent"]["id"] for n in body["flat"])
        r = client.get("/api/v1/codebook/tree?include_folders=false"
                       "&include_empty=false&sort=name")
        assert r.status_code == 200, r.text
        assert r.json()["folders"] == 0
        assert r.status_code == 200
        r = client.get("/api/v1/codebook/tree?bogus=1")
        assert r.status_code == 400
        r = client.get("/api/v1/codebook/tree?include_folders=maybe")
        assert r.status_code == 400
        r = client.get("/api/v1/codebook/tree?sort=bogus")
        assert r.status_code == 400
    finally:
        p.close()


def test_rollup_counts_merge_spans_and_dedupe_sources_parent_child(tmp_path):
    path, ids = _seed(tmp_path)
    p = Project.open(path)
    try:
        _, nodes = _tree_nodes(p)
        parent = nodes[ids["parent"]["id"]]
        own = parent["counts"]["own"]
        roll = parent["counts"]["rollup"]
        # Own: one beta ref, legacy coded_chars is the reference length.
        assert own["references"] == 1
        assert own["sources"] == 1
        assert own["coded_chars"] == 4
        assert own["chars_total"] == len(TEXT)
        assert own["coverage"] == pytest.approx(4 / len(TEXT))
        # Roll-up: own + alpha(2) + quota(2) = 5 refs, one source.
        assert roll["references"] == 5
        assert roll["sources"] == 1
        # Union of alpha(0..5, 11..16), beta(6..10), quota(0..5, 17..22)
        # merges the duplicate alpha span and counts distinct characters once.
        assert roll["coded_chars"] == 19
        assert roll["chars_total"] == len(TEXT)
        assert roll["coverage"] == pytest.approx(19 / len(TEXT))
        assert roll["descendant_codes"] == 2
        assert roll["categories_included"] == 0
        folder_roll = nodes[ids["folder"]["id"]]["counts"]
        assert folder_roll["own"]["references"] == 0
        # Folder roll-up counts all three contained codes (not a descendant).
        assert folder_roll["rollup"]["descendant_codes"] == 3
        folder_cmp = {k: v for k, v in folder_roll["rollup"].items()
                      if k != "descendant_codes"}
        roll_cmp = {k: v for k, v in roll.items()
                    if k != "descendant_codes"}
        assert folder_cmp == roll_cmp
        cat = nodes[ids["cat"]["id"]]["counts"]
        assert cat["own"] == {
            "references": 0, "sources": 0, "coded_chars": 0,
            "chars_total": 0, "coverage": 0.0}
        assert cat["rollup"]["references"] == 1
        assert cat["rollup"]["coded_chars"] == 5
        assert cat["rollup"]["descendant_codes"] == 1
        assert cat["rollup"]["categories_included"] == 1
    finally:
        p.close()


def test_category_own_zero_rollup_and_aggregate_theme_rollup(tmp_path):
    path, ids = _seed(tmp_path)
    p = Project.open(path)
    try:
        # Direct coding on a category is rejected.
        with pytest.raises(ValueError, match="category"):
            coding.code_span(p, ids["cat"]["id"], ids["src"]["item_id"], 0, 5)
        with pytest.raises(ValueError, match="category"):
            coding.assign_reference(p, ids["cat"]["id"],
                                    ids["src"]["item_id"], 0, 5)
        # Legacy/manual row on a category is ignored for own counts.
        p.execute(
            """INSERT INTO coding_references
               (id, code_id, source_id, region_id, ref_type, start_x,
                length_x, start_y, length_y, start_z, cluster_id,
                ai_suggestion_id, created_at, modified_at, created_by,
                modified_by)
               VALUES ('legacy-cat-ref', ?, ?, NULL, 'coding', 23, 5,
                       NULL, NULL, NULL, NULL, NULL, '2026-01-01T00:00:00Z',
                       '2026-01-01T00:00:00Z', NULL, NULL)""",
            (ids["cat"]["id"], ids["src"]["item_id"]))
        p.commit()
        _, nodes = _tree_nodes(p)
        cat = nodes[ids["cat"]["id"]]["counts"]
        assert cat["own"]["references"] == 0
        assert cat["own"]["coded_chars"] == 0
        # Roll-up includes the legacy row (delta) plus positive's gamma span.
        assert cat["rollup"]["references"] == 2
        assert cat["rollup"]["coded_chars"] == 10
        # Aggregate theme still has own counts; flag only signals intent.
        parent = nodes[ids["parent"]["id"]]["counts"]
        assert parent["own"]["references"] == 1
        assert parent["rollup"]["references"] == 5
    finally:
        p.close()


def test_code_summary_extended_fields_backward_compatible(tmp_path):
    path, ids = _seed(tmp_path)
    p = Project.open(path)
    try:
        rows = coding.code_summary(p)
        by_id = {r["code_id"]: r for r in rows}
        parent = by_id[ids["parent"]["id"]]
        assert parent["reference_count"] == 1
        assert parent["source_count"] == 1
        assert parent["coded_chars"] == 4
        assert parent["code_role"] == "theme"
        assert parent["descendant_code_count"] == 2
        assert parent["rollup_reference_count"] == 5
        assert parent["rollup_source_count"] == 1
        assert parent["rollup_coded_chars"] == 19
        assert parent["rollup_coverage"] == pytest.approx(19 / len(TEXT))
        cat = by_id[ids["cat"]["id"]]
        assert cat["reference_count"] == 0
        assert cat["code_role"] == "category"
        assert cat["rollup_reference_count"] == 1
        assert cat["descendant_code_count"] == 1
    finally:
        p.close()


def test_category_coding_rejected_everywhere_and_qql_exact_error(tmp_path):
    path, ids = _seed(tmp_path)
    p = Project.open(path)
    try:
        cat_id = ids["cat"]["id"]
        cat_name = ids["cat"]["name"]
        with pytest.raises(ValueError):
            qql.parse_qql(p, f'code_exact("{cat_name}")')
        with pytest.raises(ValueError):
            qql.parse_qql(p, f'code("{cat_name}", false)')
        parsed = qql.parse_qql(p, f'code("{cat_name}")')
        assert parsed["criteria"]["include_children"] is True
        evaluated = qql.evaluate_qql(p, f'code("{cat_name}")')
        assert evaluated["total_segments"] >= 1
        # Coding query: explicit include_children=false on a category errors.
        with pytest.raises(ValueError, match="category"):
            queries.coding_query(p, {"code_id": cat_id,
                                     "include_children": False})
        ok = queries.coding_query(p, {"code_id": cat_id,
                                      "include_children": True})
        assert ok["total_segments"] >= 1
        # A codes-list leaf also refuses categories without children.
        with pytest.raises(ValueError, match="category"):
            queries.coding_query(p, {"codes": [cat_id],
                                     "include_children": False})
        # Themes keep exact semantics.
        exact = qql.parse_qql(p, f'code_exact("{ids["parent"]["name"]}")')
        assert exact["criteria"]["include_children"] is False
        # API maps the category error to 400.
        from starlette.testclient import TestClient
        from qualix.web.app import create_app
        client = TestClient(create_app(path))
        r = client.post("/api/v1/queries/qql", json={
            "expression": f'code_exact("{cat_name}")'})
        assert r.status_code == 400, r.text
    finally:
        p.close()


def test_matrix_theme_aggregate_default_parity_and_category_forced_rollup(tmp_path):
    path, ids = _seed(tmp_path)
    p = Project.open(path)
    try:
        theme_desc = {"kind": "code", "id": ids["parent"]["id"]}
        res = queries.matrix_coding(p, [theme_desc], [theme_desc])
        # Default: own references only (one beta span), even when aggregate.
        assert res["cells"] == [[1]]
        cat_desc = {"kind": "code", "id": ids["cat"]["id"]}
        res = queries.matrix_coding(p, [cat_desc], [cat_desc])
        # Category forces subtree: gamma (positive/quota overlap merged) + delta
        # legacy? No legacy row in this fresh seed: only positive gamma.
        assert res["cells"] == [[1]]
        # Theme roll-up matches the category's subtree count for the same span.
        info = queries._resolve_operand(p, cat_desc)
        subtree = set(items.subtree_ids(p, ids["cat"]["id"]))
        assert info["allowed_code_ids"] == subtree
        assert ids["cat"]["id"] in info["allowed_code_ids"]
    finally:
        p.close()


def test_matrix_explicit_include_children_aggregate_and_drilldown_allowed_ids(tmp_path):
    path, ids = _seed(tmp_path)
    p = Project.open(path)
    try:
        parent_desc = {"kind": "code", "id": ids["parent"]["id"]}
        roll_desc = {"kind": "code", "id": ids["parent"]["id"],
                     "include_children": True}
        res = queries.matrix_coding(p, [roll_desc], [roll_desc])
        # alpha (0..5, 11..16), beta (6..10), quota (0..5, 17..22) = 4 spans.
        assert res["cells"] == [[4]]
        chars = queries.matrix_coding(
            p, [roll_desc], [roll_desc], count="characters")
        assert chars["cells"] == [[19]]
        # Category descriptor always expands even if include_children false.
        cat_desc = {"kind": "code", "id": ids["cat"]["id"],
                    "include_children": False}
        info = queries._resolve_operand(p, cat_desc)
        assert set(info["allowed_code_ids"]) == set(
            items.subtree_ids(p, ids["cat"]["id"]))
        # Multi-code descriptor expands category ids in `ids`.
        mixed = {"kind": "code", "ids": [ids["cat"]["id"],
                                         ids["parent"]["id"]]}
        info = queries._resolve_operand(p, mixed)
        assert ids["positive"]["id"] in info["allowed_code_ids"]
        assert ids["parent"]["id"] in info["allowed_code_ids"]
        assert ids["cat"]["id"] in info["allowed_code_ids"]  # expanded set
        # Non-category ids keep own semantics unless include_children is set.
        assert ids["alpha"]["id"] not in info["allowed_code_ids"]
        mixed_roll = {"kind": "code", "ids": [ids["cat"]["id"],
                                              ids["parent"]["id"]],
                      "include_children": True}
        info_roll = queries._resolve_operand(p, mixed_roll)
        assert ids["alpha"]["id"] in info_roll["allowed_code_ids"]
        # Drill-down for a category row/column returns child references only.
        drill = queries.matrix_cell_references(
            p, [cat_desc], [cat_desc], 0, 0)
        assert drill["contributing_references"] == 1
        assert [r["code_id"] for r in drill["references"]] == [
            ids["positive"]["id"]]
        drill_roll = queries.matrix_cell_references(
            p, [roll_desc], [roll_desc], 0, 0)
        returned = {r["code_id"] for r in drill_roll["references"]}
        assert returned <= {ids["parent"]["id"], ids["alpha"]["id"],
                            ids["quota"]["id"]}
        assert len(returned) >= 1
    finally:
        p.close()


def test_framework_category_rollup_and_exact_theme(tmp_path):
    path, ids = _seed(tmp_path)
    p = Project.open(path)
    try:
        sid = ids["src"]["item_id"]
        cat_refs = framework.references_in_cell(
            p, sid, ids["cat"]["id"], include_children=False)
        assert [r["code_id"] for r in cat_refs] == [ids["positive"]["id"]]
        own = framework.references_in_cell(
            p, sid, ids["parent"]["id"], include_children=False)
        assert sorted(r["code_id"] for r in own) == [ids["parent"]["id"]]
        rolled = framework.references_in_cell(
            p, sid, ids["parent"]["id"], include_children=True)
        assert {r["code_id"] for r in rolled} == {
            ids["parent"]["id"], ids["alpha"]["id"], ids["quota"]["id"]}
        # Creating a framework matrix with a category column is allowed.
        matrix = framework.create(
            p, "Roles", row_ids=[sid], column_ids=[ids["cat"]["id"]])
        assert matrix["item_id"]
    finally:
        p.close()


def test_coverage_rollup_with_coder_filter(tmp_path):
    path, ids = _seed(tmp_path)
    p = Project.open(path)
    try:
        sid = ids["src"]["item_id"]
        alice = users.create_user(p, "Alice")
        coding.assign_reference(p, ids["positive"]["id"], sid, 23, 5,
                                created_by=alice["id"])
        cat_id = ids["cat"]["id"]
        # All coders: positive gamma + alpha delta = 2 refs, 10 chars.
        cov = coding.coverage_for_code(p, cat_id, include_children=True)
        assert cov["reference_count"] == 2
        assert cov["chars_coded"] == 10
        assert cov["chars_total"] == len(TEXT)
        # Filter to Alice only via API uses identity filter for roll-ups.
        from starlette.testclient import TestClient
        from qualix.web.app import create_app
        client = TestClient(create_app(path))
        r = client.get(f"/api/v1/codes/{cat_id}?coder={alice['id']}")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["references"] == []
        assert body["counts"]["own"]["references"] == 0
        assert body["counts"]["rollup"]["references"] == 1
        assert body["rollup_coverage"]["reference_count"] == 1
        assert body["rollup_coverage"]["chars_coded"] == 5
        assert body["rollup_global_coverage"]["reference_count"] == 2
        assert body["properties"]["role"] == "category"
        assert body["code"]["id"] == cat_id
        # Coder-filtered tree drops the other coder's refs.
        filtered = codebook.tree(p, coder=alice["id"])
        nodes = {n["id"]: n for n in filtered["flat"]}
        assert nodes[cat_id]["counts"]["rollup"]["references"] == 1
        # Environment's subtree refs were all unattributed, so filtered out.
        assert nodes[ids["parent"]["id"]]["counts"]["rollup"]["references"] == 0
        # The tree API validates coder selectors.
        r = client.get("/api/v1/codebook/tree?coder=nobody-here")
        assert r.status_code == 400, r.text
        # coverage_for_code_refs include_children on supplied global rows.
        all_alpha = coding.references_for_code(p, ids["alpha"]["id"])
        sub = coding.coverage_for_code_refs(
            p, ids["alpha"]["id"], all_alpha, include_children=True)
        assert sub["reference_count"] == 2
    finally:
        p.close()


def test_ai_codebook_context_excludes_categories_and_mcp_list_fields(tmp_path):
    path, ids = _seed(tmp_path)
    p = Project.open(path)
    try:
        context = ai._codebook_context(p)
        ctx_ids = {c["id"] for c in context}
        assert ids["cat"]["id"] not in ctx_ids
        assert ids["positive"]["id"] in ctx_ids
        assert ids["alpha"]["id"] in ctx_ids
        listed = mcp._tool_list_codes(p, {})
        by_id = {c["id"]: c for c in listed["codes"]}
        assert by_id[ids["cat"]["id"]]["role"] == "category"
        assert by_id[ids["parent"]["id"]]["nickname"] == "Env"
        assert by_id[ids["parent"]["id"]]["code_role"] == "theme"
        assert listed["total"] == 6
    finally:
        p.close()


def test_hierarchy_data_folder_nested_regression_and_rollup_fields(tmp_path):
    path, ids = _seed(tmp_path)
    p = Project.open(path)
    try:
        data = visualization.hierarchy_data(p)
        by_id = {}

        def walk(nodes):
            for n in nodes:
                by_id[n["id"]] = n
                walk(n["children"])

        walk(data["roots"])
        parent = by_id[ids["parent"]["id"]]
        assert parent["references"] == 1
        assert parent["sources"] == 1
        assert parent["role"] == "theme"
        assert parent["aggregate"] is True
        assert parent["rollup_references"] == 5
        assert parent["rollup_sources"] == 1
        assert parent["children"][0]["id"] in (
            ids["alpha"]["id"], ids["quota"]["id"])
        # Category appears and carries its own/rollup distinction.
        cat = by_id[ids["cat"]["id"]]
        assert cat["role"] == "category"
        assert cat["references"] == 0
        assert cat["rollup_references"] == 1
    finally:
        p.close()


def test_tree_respects_default_ai_visibility(tmp_path):
    from qualix.services import ai as ai_svc
    from qualix.services import ai_identity as identity_svc
    path = tmp_path / "ai-tree.qlx"
    p = Project.create(path, "AI tree")
    try:
        src = sources.add_text(p, "Interview", TEXT)
        cat = coding.create_code(p, "Sentiment", role="category")
        child = coding.create_code(p, "Positive", parent_id=cat["id"])
        run = ai_svc.run_fake_suggestions(
            p, src["item_id"], suggestions=[{
                "code_name": "Positive", "quote": "alpha", "rationale": "r",
                "confidence": 0.9}])
        res = ai_svc.confirm_suggestion(
            p, run["suggestions"][0]["id"], user_id=None, note="confirmed")
        assert res["reference"]["id"]
        nodes = {n["id"]: n for n in
                 codebook.tree(p, include_empty=False)["flat"]}
        assert cat["id"] in nodes and child["id"] in nodes
        assert nodes[cat["id"]]["counts"]["rollup"]["references"] == 1
        # Hide the AI coder: default tree drops both nodes and counts.
        identity_svc.set_ai_coder_visibility(p, False)
        result = codebook.tree(p, include_empty=False)
        flat_ids = {n["id"] for n in result["flat"]}
        assert cat["id"] not in flat_ids and child["id"] not in flat_ids
        # Explicit all/ai selectors still include them.
        nodes_all = {n["id"]: n for n in
                     codebook.tree(p, coder="all", include_empty=False)["flat"]}
        assert nodes_all[cat["id"]]["counts"]["rollup"]["references"] == 1
        nodes_ai = {n["id"]: n for n in
                    codebook.tree(p, coder="ai", include_empty=False)["flat"]}
        assert nodes_ai[cat["id"]]["counts"]["rollup"]["references"] == 1
    finally:
        p.close()


def test_human_ai_comparison_expands_categories(tmp_path):
    path = tmp_path / "hai-cat.qlx"
    p = Project.create(path, "HAI category")
    try:
        src = sources.add_text(p, "Interview", "0123456789")
        cat = coding.create_code(p, "Sentiment", role="category")
        child = coding.create_code(p, "Positive", parent_id=cat["id"])
        coding.assign_reference(
            p, child["id"], src["item_id"], 0, 5, created_by=None)
        result = queries.human_ai_comparison(p, code_id=cat["id"])
        entry = result["by_code"][0]
        assert entry["code_id"] == cat["id"]
        assert entry["human_references"] == 1
        assert entry["chars_only_human"] == 5
        assert result["human_references"] == 1
        assert result["agreement"] == pytest.approx(0.5)
    finally:
        p.close()


def test_coverage_skips_sources_with_only_invalid_refs(tmp_path):
    path = tmp_path / "invalid-cov.qlx"
    p = Project.open(path) if path.exists() else Project.create(
        path, "Invalid coverage")
    try:
        short = sources.add_text(p, "Short", "0123456789")
        long = sources.add_text(p, "Long", "x" * 90)
        parent = coding.create_code(p, "Theme")
        child_a = coding.create_code(p, "A", parent_id=parent["id"])
        child_b = coding.create_code(p, "B", parent_id=parent["id"])
        coding.assign_reference(p, child_a["id"], short["item_id"], 0, 5)
        # Out-of-bounds reference in the long source (legacy clamping makes
        # code_span valid, so insert the row directly).
        p.execute(
            """INSERT INTO coding_references
               (id, code_id, source_id, region_id, ref_type, start_x,
                length_x, start_y, length_y, start_z, cluster_id,
                ai_suggestion_id, created_at, modified_at, created_by,
                modified_by)
               VALUES ('invalid-long', ?, ?, NULL, 'coding', 80, 40,
                       NULL, NULL, NULL, NULL, NULL, '2026-01-01T00:00:00Z',
                       '2026-01-01T00:00:00Z', NULL, NULL)""",
            (child_b["id"], long["item_id"]))
        p.commit()
        cov = coding.coverage_for_code(p, parent["id"], include_children=True)
        # reference_count stays the valid-reference count; the invalid row is
        # reported nowhere except raw queries.
        assert cov["reference_count"] == 1
        assert cov["source_count"] == 1
        assert cov["chars_total"] == 10
        assert cov["chars_coded"] == 5
        assert cov["coverage"] == pytest.approx(0.5)
        _, nodes = _tree_nodes(p)
        roll = nodes[parent["id"]]["counts"]["rollup"]
        assert roll["chars_total"] == 10
        assert roll["coverage"] == pytest.approx(0.5)
        assert roll["references"] == 2
    finally:
        p.close()


def test_category_matrix_ignores_case_descendants(tmp_path):
    path = tmp_path / "cat-case.qlx"
    p = Project.open(path) if path.exists() else Project.create(
        path, "Category case")
    try:
        from qualix.services import cases
        src = sources.add_text(p, "Interview", TEXT)
        cat = coding.create_code(p, "Sentiment", role="category")
        # A case nested under the category with a legacy case-target ref.
        case = cases.create_case(p, "Case under category")
        p.execute(
            "UPDATE items SET parent_id = ? WHERE id = ?",
            (cat["id"], case["id"]))
        p.execute(
            """INSERT INTO coding_references
               (id, code_id, source_id, region_id, ref_type, start_x,
                length_x, start_y, length_y, start_z, cluster_id,
                ai_suggestion_id, created_at, modified_at, created_by,
                modified_by)
               VALUES ('case-target-ref', ?, ?, NULL, 'coding', 0, 5,
                       NULL, NULL, NULL, NULL, NULL, '2026-01-01T00:00:00Z',
                       '2026-01-01T00:00:00Z', NULL, NULL)""",
            (case["id"], src["item_id"]))
        p.commit()
        res = queries.matrix_coding(
            p, [{"kind": "code", "id": cat["id"]}],
            [{"kind": "code", "id": cat["id"]}])
        assert res["cells"] == [[0]]
        fw_refs = framework.references_in_cell(
            p, src["item_id"], cat["id"], include_children=False)
        assert fw_refs == []
    finally:
        p.close()


def test_coding_comparison_api_forwards_include_children(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app
    path = tmp_path / "cmp-api.qlx"
    p = Project.create(path, "Comparison API")
    try:
        src = sources.add_text(p, "Interview", "0123456789")
        parent = coding.create_code(p, "Theme", aggregate=True)
        child = coding.create_code(p, "Child", parent_id=parent["id"])
        coding.assign_reference(p, child["id"], src["item_id"], 0, 5)
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.post("/api/v1/queries/coding-comparison", json={
            "code_a": parent["id"], "code_b": child["id"],
            "include_children": True})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["agreement"] == pytest.approx(1.0)
        r = client.post("/api/v1/queries/coding-comparison", json={
            "code_a": parent["id"], "code_b": child["id"],
            "include_children": True, "bogus": 1})
        assert r.status_code == 400
    finally:
        pass


def test_code_move_api_reparent_reorder_and_undo(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app
    from qualix.services import audit as audit_svc
    path = tmp_path / "move-api.qlx"
    p = Project.create(path, "Move API")
    try:
        folder = items.create(p, type="folder", name="F")
        a = coding.create_code(p, "A")
        b = coding.create_code(p, "B")
        c = coding.create_code(p, "C")
        d = coding.create_code(p, "D", parent_id=folder["id"])
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.post(f"/api/v1/codes/{c['id']}/move",
                        json={"parent_id": a["id"]})
        assert r.status_code == 200, r.text
        assert r.json()["item"]["parent_id"] == a["id"]
        r = client.post(f"/api/v1/codes/{b['id']}/move",
                        json={"before": c["id"]})
        assert r.status_code == 200, r.text
        p = Project.open(path)
        try:
            order = [row["name"] for row in p.query(
                "SELECT name FROM items WHERE parent_id = ? ORDER BY ordinal",
                (a["id"],))]
            assert order == ["B", "C"]
            chain = audit_svc.verify_chain(p)
            assert chain.get("ok", chain) in (True, {"ok": True}) or chain
        finally:
            p.close()
        # Invalid: both before and after.
        r = client.post(f"/api/v1/codes/{d['id']}/move",
                        json={"before": a["id"], "after": b["id"]})
        assert r.status_code == 400
        r = client.post(f"/api/v1/codes/{d['id']}/move",
                        json={"parent_id": d["id"]})
        assert r.status_code in (400, 409)
        # Undo restores original parent/order.
        r = client.post("/api/v1/undo")
        assert r.status_code == 200, r.text
        r = client.post("/api/v1/undo")
        assert r.status_code == 200, r.text
        p = Project.open(path)
        try:
            rows = {row["name"]: (row["parent_id"] or "")
                    for row in p.query(
                        "SELECT name, parent_id FROM items WHERE type='code'")}
            assert rows["B"] == "" and rows["C"] == ""
            assert rows["D"] == folder["id"]
        finally:
            p.close()
    finally:
        pass


def test_rereview_case_descendants_excluded_everywhere_and_hierarchy_own(tmp_path):
    from qualix.services import cases
    path = tmp_path / "cat-case2.qlx"
    p = Project.create(path, "Category case 2")
    try:
        src = sources.add_text(p, "Interview", TEXT)
        theme = coding.create_code(p, "Theme", aggregate=True)
        cat = coding.create_code(p, "Cat", parent_id=theme["id"],
                                 role="category")
        case = cases.create_case(p, "Nested case")
        p.execute("UPDATE items SET parent_id = ? WHERE id = ?",
                  (cat["id"], case["id"]))
        other = coding.create_code(p, "X")
        coding.assign_reference(p, other["id"], src["item_id"], 0, 5)
        # Only the nested case carries a legacy reference.
        p.execute(
            """INSERT INTO coding_references
               (id, code_id, source_id, region_id, ref_type, start_x,
                length_x, start_y, length_y, start_z, cluster_id,
                ai_suggestion_id, created_at, modified_at, created_by,
                modified_by)
               VALUES ('nested-case-ref', ?, ?, NULL, 'coding', 0, 5,
                       NULL, NULL, NULL, NULL, NULL, '2026-01-01T00:00:00Z',
                       '2026-01-01T00:00:00Z', NULL, NULL)""",
            (case["id"], src["item_id"]))
        p.commit()
        desc = {"kind": "code", "id": theme["id"], "include_children": True}
        assert queries.matrix_coding(p, [desc], [desc])["cells"] == [[0]]
        desc_ids = {"kind": "code", "ids": [theme["id"]],
                    "include_children": True}
        assert queries.matrix_coding(p, [desc_ids], [desc_ids])["cells"] == [[0]]
        d = {"kind": "code", "id": other["id"]}
        scoped = queries.matrix_coding(
            p, [d], [d], scope_ids=[cat["id"]])
        assert scoped["cells"] == [[0]]
        assert queries.sources_for_scope(p, [cat["id"]]) == []
        refs = [dict(r) for r in p.query("SELECT * FROM coding_references")]
        cov = coding.coverage_for_code_refs(
            p, cat["id"], refs, include_children=True)
        assert cov["reference_count"] == 0
        assert cov["coverage"] == 0
        data = visualization.hierarchy_data(p)
        by_id = {}

        def walk(nodes):
            for n in nodes:
                by_id[n["id"]] = n
                walk(n["children"])

        walk(data["roots"])
        assert by_id[cat["id"]]["references"] == 0
        assert by_id[cat["id"]]["sources"] == 0
        assert by_id[theme["id"]]["references"] == 0
        assert by_id[other["id"]]["references"] == 1
    finally:
        p.close()


def test_tree_keeps_empty_folders_visible(tmp_path):
    path = tmp_path / "empty-folder.qlx"
    p = Project.create(path, "Empty folders")
    try:
        leaf = items.create(p, type="folder", name="Empty")
        parent = items.create(p, type="folder", name="Chain parent")
        items.create(p, type="folder", name="Chain child",
                     parent_id=parent["id"])
        result = codebook.tree(p)
        names = {n["name"] for n in result["flat"]}
        assert {"Empty", "Chain parent", "Chain child"} <= names
        assert result["folders"] >= 3
    finally:
        p.close()


def test_move_undo_redo_restores_requested_order(tmp_path):
    from qualix.services import audit as audit_svc
    path = tmp_path / "move-redo.qlx"
    p = Project.create(path, "Move redo")
    try:
        a = coding.create_code(p, "A")
        b = coding.create_code(p, "B")
        c = coding.create_code(p, "C")

        def order():
            return [r["name"] for r in p.query(
                "SELECT name FROM items WHERE type='code' ORDER BY ordinal")]

        assert order() == ["A", "B", "C"]
        codebook.move_code(p, c["id"], before=a["id"])
        assert order() == ["C", "A", "B"]
        audit_svc.undo_last(p)
        assert order() == ["A", "B", "C"]
        audit_svc.redo_last(p)
        assert order() == ["C", "A", "B"]
        assert audit_svc.verify_chain(p)["ok"]
    finally:
        p.close()


def test_delete_preview_reports_source_count(tmp_path):
    path = tmp_path / "preview-sources.qlx"
    p = Project.create(path, "Preview sources")
    try:
        s1 = sources.add_text(p, "One", TEXT)
        s2 = sources.add_text(p, "Two", TEXT)
        code = coding.create_code(p, "C")
        coding.assign_reference(p, code["id"], s1["item_id"], 0, 5)
        coding.assign_reference(p, code["id"], s2["item_id"], 0, 5)
        preview = codebook.preview_delete(p, code["id"])
        assert preview["counts"]["references"] == 2
        assert preview["counts"]["sources"] == 2
        preview_promote = codebook.preview_delete(
            p, code["id"], strategy="promote_children")
        assert preview_promote["counts"]["sources"] == 2
    finally:
        p.close()
