"""GAP-CBOOK-11: AI/autonomy/MCP codebook integration."""

from __future__ import annotations

import json
import re

import pytest

from qualix.db import ConflictError, Project
from qualix.services import ai, ai_autonomy, audit, codebook, coding, mcp, privacy, sources

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _seed(project: Project, **kwargs) -> dict:
    src = sources.add_text(
        project, "Interview", "I love fishing.\nThe river is calm and blue.")
    cat = coding.create_code(project, "Themes", role="category")
    fish = coding.create_code(
        project, "Fishing", parent_id=cat["id"], nickname="fish",
        description="Angling mentions bob@example.com")
    river = coding.create_code(
        project, "River", parent_id=cat["id"], description="Waterway")
    privacy.create_consent(
        project, participant_code="P01", purposes=["ai_processing"],
        source_ids=[src["item_id"]])
    ai.set_ai_enabled(project, True)
    return {"src": src, "cat": cat, "fish": fish, "river": river}


def _tool(project, name, arguments=None, *, token_meta=None):
    return mcp.handle_message(project, {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {}}},
        transport="stdio", token_meta=token_meta)


def _payload(response):
    result = response["result"]
    assert result["isError"] is False, result
    return json.loads(result["content"][0]["text"])


def _error_text(response):
    result = response["result"]
    assert result["isError"] is True, result
    return result["content"][0]["text"]


def test_codebook_context_excludes_categories_and_gates_descriptions(tmp_path):
    p = Project.create(tmp_path / "ctx.qlx", "Ctx")
    ids = _seed(p)
    try:
        ctx = ai._codebook_context(p)
        assert [c["name"] for c in ctx] == ["Fishing", "River"]
        assert ids["cat"]["id"] not in {c["id"] for c in ctx}
        fish = next(c for c in ctx if c["id"] == ids["fish"]["id"])
        assert fish["path"].endswith("Fishing")
        assert fish["role"] == "theme"
        assert fish["nickname"] == "fish"
        assert fish["aggregate"] is False
        assert "description" not in fish
        assert "bob@example.com" not in json.dumps(ctx)
        # Deterministic ordering/payload.
        assert ctx == ai._codebook_context(p)
        # Opt in to descriptions.
        st = ai.set_ai_code_descriptions(p, True)
        assert st["include_code_descriptions"] is True
        ctx2 = ai._codebook_context(p)
        fish2 = next(c for c in ctx2 if c["id"] == ids["fish"]["id"])
        assert fish2["description"] == "Angling mentions bob@example.com"
        # Context drift is visible when descriptions are enabled and edited.
        coding.update_code(p, ids["river"]["id"], description="Changed")
        ctx3 = ai._codebook_context(p)
        assert ctx3 != ctx2
        # Turning the setting off again hides descriptions and avoids drift.
        ai.set_ai_code_descriptions(p, False)
        ctx4 = ai._codebook_context(p)
        assert all("description" not in c for c in ctx4)
        coding.update_code(p, ids["river"]["id"], description="Changed again")
        assert ai._codebook_context(p) == ctx4
        assert audit.verify_chain(p)["ok"]
    finally:
        p.close()


def test_preview_discloses_code_descriptions_only_when_enabled(tmp_path):
    p = Project.create(tmp_path / "preview.qlx", "Preview")
    ids = _seed(p)
    try:
        cfg = {"kind": "openai_compatible", "base_url": "http://127.0.0.1:9/v1",
               "model": "local-model"}
        pv = ai.preview_provider_run(p, ids["src"]["item_id"], cfg)
        scope = pv["data_scope"]
        assert scope["code_description_included"] is False
        assert scope["code_descriptions_sent"] == 0
        assert "NOT sent" in scope["disclosure"]
        assert "description" not in (scope["codebook_fields"] or [])
        assert "bob@example.com" not in json.dumps(pv)
        ai.set_ai_code_descriptions(p, True)
        pv2 = ai.preview_provider_run(p, ids["src"]["item_id"], cfg)
        scope2 = pv2["data_scope"]
        assert scope2["code_description_included"] is True
        assert scope2["code_descriptions_sent"] == 2
        assert "description" in scope2["codebook_fields"]
        assert "included in the codebook" in scope2["disclosure"]
        assert scope2["codebook"][0]["description"].startswith("Angling")
        # Changing the setting changes the outgoing context and consent
        # fingerprint.
        assert ai.set_ai_code_descriptions(p, False)[
            "include_code_descriptions"] is False
        pv3 = ai.preview_provider_run(p, ids["src"]["item_id"], cfg)
        assert pv3["effective_prompt_hash"] != pv2["effective_prompt_hash"]
    finally:
        p.close()


def test_model_suggesting_category_is_rejected_with_clear_reason(tmp_path):
    p = Project.create(tmp_path / "cat.qlx", "Cat")
    ids = _seed(p)
    try:
        # Category as code_id
        with pytest.raises(ValueError, match="category_not_codable"):
            ai.run_fake_suggestions(p, ids["src"]["item_id"], suggestions=[
                {"code_id": ids["cat"]["id"], "quote": "fishing"}])
        # Category as code_name
        with pytest.raises(ValueError, match="category_not_codable"):
            ai.run_fake_suggestions(p, ids["src"]["item_id"], suggestions=[
                {"code_name": "Themes", "quote": "fishing"}])
        # Child theme still works and schemas accept the context fields.
        run = ai.run_fake_suggestions(p, ids["src"]["item_id"], suggestions=[
            {"code_name": "Fishing", "quote": "fishing"}])
        assert len(run["suggestions"]) == 1
    finally:
        p.close()


def test_policy_validation_names_codes_and_rejects_category(tmp_path):
    p = Project.create(tmp_path / "pol.qlx", "Policy")
    ids = _seed(p)
    try:
        owner = ai_autonomy._owner_id(p)
        # Category rejected with name, not raw UUID.
        with pytest.raises(ValueError) as ei:
            ai_autonomy.set_autonomy(
                p, mode="cruise", user_id=owner, confirm="ENABLE CRUISE",
                policy={"allowed_code_ids": [ids["cat"]["id"]]})
        msg = str(ei.value)
        assert "Themes" in msg and "category" in msg
        assert ids["cat"]["id"] not in msg
        # Unknown id mentions the id itself clearly.
        unknown = "99999999-9999-4999-8999-999999999999"
        with pytest.raises(ValueError) as ei:
            ai_autonomy.set_autonomy(
                p, mode="cruise", user_id=owner, confirm="ENABLE CRUISE",
                policy={"denied_code_ids": [unknown]})
        assert unknown in str(ei.value) and "unknown" in str(ei.value)
        # Overlap names both codes and leaks no UUIDs.
        with pytest.raises(ValueError) as ei:
            ai_autonomy.set_autonomy(
                p, mode="cruise", user_id=owner, confirm="ENABLE CRUISE",
                policy={"allowed_code_ids": [ids["fish"]["id"]],
                        "denied_code_ids": [ids["fish"]["id"]]})
        msg = str(ei.value)
        assert "Fishing" in msg
        assert not UUID_RE.search(msg)
        # Valid policy saves.
        st = ai_autonomy.set_autonomy(
            p, mode="cruise", user_id=owner, confirm="ENABLE CRUISE",
            policy={"allowed_code_ids": [ids["fish"]["id"]],
                    "denied_code_ids": [ids["river"]["id"]]})
        assert st["policy"]["allowed_code_ids"] == [ids["fish"]["id"]]
    finally:
        p.close()


def test_rewrite_code_references_denied_wins_and_audit(tmp_path):
    p = Project.create(tmp_path / "rewrite.qlx", "Rewrite")
    ids = _seed(p)
    try:
        p.update_settings(ai={"enabled": True, "autonomy": {
            "mode": "cruise",
            "policy": {"allowed_code_ids": [ids["fish"]["id"]],
                       "denied_code_ids": [ids["river"]["id"]]}}})
        # Merge Fish -> River: River is denied, so deny wins and Fish is
        # removed from allowed.
        res = ai_autonomy.rewrite_code_references(
            p, {ids["fish"]["id"]: ids["river"]["id"]}, denied_wins=True)
        assert res["changed"] is True
        assert res["policy"]["allowed_code_ids"] == []
        assert res["policy"]["denied_code_ids"] == [ids["river"]["id"]]
        events = [e for e in audit.query_page(p, limit=100)["events"]
                  if e["event_type"] == "ai.autonomy.changed"]
        assert events
        edetail = events[0]["detail"]
        if isinstance(edetail, str):
            edetail = json.loads(edetail)
        assert edetail["reason"] == "code_rewrite"
        # Mapping to None removes the id entirely.
        res2 = ai_autonomy.rewrite_code_references(
            p, {ids["river"]["id"]: None})
        assert res2["policy"]["denied_code_ids"] == []
        # No-op rewrite reports unchanged and emits no event.
        before = len(audit.query_page(p, limit=500)["events"])
        res3 = ai_autonomy.rewrite_code_references(p, {})
        assert res3["changed"] is False
        assert len(audit.query_page(p, limit=500)["events"]) == before
        assert audit.verify_chain(p)["ok"]
    finally:
        p.close()


def test_merge_policy_auto_rewrite_with_explicit_update(tmp_path):
    p = Project.create(tmp_path / "merge-pol.qlx", "MergePolicy")
    ids = _seed(p)
    try:
        p.update_settings(ai={"enabled": True, "autonomy": {
            "mode": "cruise",
            "policy": {"allowed_code_ids": [ids["fish"]["id"]]}}})
        with pytest.raises(ConflictError, match="dependency_blocked"):
            codebook.delete_code(
                p, ids["fish"]["id"], strategy="promote_children",
                reassign_to=ids["river"]["id"])
        res = codebook.delete_code(
            p, ids["fish"]["id"], strategy="promote_children",
            reassign_to=ids["river"]["id"], update_autonomy_policy=True)
        policy = p.settings()["ai"]["autonomy"]["policy"]
        assert policy["allowed_code_ids"] == [ids["river"]["id"]]
        assert res["warnings"] is not None
        assert any(e["event_type"] == "ai.autonomy.changed"
                   for e in audit.query_page(p, limit=100)["events"])
        assert audit.verify_chain(p)["ok"]
    finally:
        p.close()


def test_mcp_codebook_tools_and_write_authorization(tmp_path):
    p = Project.create(tmp_path / "mcp.qlx", "MCP")
    ids = _seed(p)
    try:
        mcp.update_policy(p, enabled=True, mode="read_only")
        # New read tool available without write authorization.
        tree = _payload(_tool(p, "list_codebook_tree", {}))
        assert tree["codes_total"] >= 3
        assert tree["truncated"] is False
        assert tree["roots"]
        # Bounded tree.
        small = _payload(_tool(p, "list_codebook_tree",
                               {"max_depth": 1, "max_nodes": 1}))
        assert small["returned"] <= 1 and small["truncated"] is True

        writes = ["rename_code", "move_code", "merge_codes"]
        for wtool, args in (
                ("rename_code", {"code_id": ids["fish"]["id"], "name": "X"}),
                ("move_code", {"code_id": ids["fish"]["id"], "parent_id": None}),
                ("merge_codes", {"source_code_id": ids["fish"]["id"],
                                 "target_code_id": ids["river"]["id"]})):
            assert "Permission denied" in _error_text(_tool(p, wtool, args))

        mcp.update_policy(p, mode="sandboxed", write_tools=writes + ["create_code"])
        created = _payload(_tool(p, "create_code", {
            "name": "Weather", "role": "theme", "aggregate": True,
            "nickname": "wx", "color": "#112233", "description": "sky"}))
        assert created["code"]["role"] == "theme"
        assert created["code"]["aggregate"] is True
        assert created["code"]["nickname"] == "wx"
        assert created["code"]["color_argb"] == 0xFF112233
        cat = _payload(_tool(p, "create_code", {"name": "Category2",
                                                 "role": "category"}))
        assert cat["code"]["role"] == "category"
        renamed = _payload(_tool(p, "rename_code", {
            "code_id": ids["fish"]["id"], "name": "Angling"}))
        assert renamed["code"]["name"] == "Angling"
        moved = _payload(_tool(p, "move_code", {
            "code_id": ids["river"]["id"], "parent_id": None}))
        assert moved["code"]["parent_id"] is None
        # Add a reference to the source code then merge it into the target.
        coding.code_span(p, ids["fish"]["id"], ids["src"]["item_id"], 7, 7)
        merged = _payload(_tool(p, "merge_codes", {
            "source_code_id": ids["fish"]["id"],
            "target_code_id": ids["river"]["id"]}))
        assert merged["merged"] is True
        assert merged["reassigned_references"] == 1
        assert p.scalar("SELECT COUNT(*) FROM coding_references WHERE code_id = ?",
                        (ids["river"]["id"],)) == 1
        assert p.scalar("SELECT COUNT(*) FROM items WHERE id = ?",
                        (ids["fish"]["id"],)) == 0
        # list_codes exposes role/nickname; resources reflect the extended list.
        listed = _payload(_tool(p, "list_codes", {}))
        row = next(c for c in listed["codes"] if c["id"] == ids["river"]["id"])
        assert row["role"] == "theme"
        assert "nickname" in row
        summary = _payload(_tool(p, "coding_summary", {}))
        assert any(c["code_id"] == ids["river"]["id"] for c in summary["codes"])
        assert audit.verify_chain(p)["ok"]
    finally:
        p.close()
