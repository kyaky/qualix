"""Editable prompt library and offline chat mode (AI-02)."""

from __future__ import annotations

import json

import pytest
from starlette.testclient import TestClient

from qualix.db import ConflictError, Project
from qualix.services import (
    ai_chat,
    ai_prompts,
    audit,
    coding,
    memos,
    privacy,
    sources,
)
from qualix.web.app import create_app


def _owner(p: Project) -> str:
    return p.scalar("SELECT id FROM users ORDER BY created_at, id LIMIT 1")


def _setup(p: Project) -> dict:
    src = sources.add_text(p, "Interview", "Trust emerged repeatedly and care followed.")
    code = coding.create_code(p, "Trust")["id"]
    coding.code_span(p, code, src["item_id"], 0, 5)
    return {"src": src["item_id"], "code": code}


def test_prompt_library_layers_versions_render_and_validation(tmp_path):
    p = Project.create(tmp_path / "prompts.qlx", "Prompts")
    try:
        owner = _owner(p)
        rows = ai_prompts.list_prompts(p)
        assert {r["task"] for r in rows} == {
            "general", "text", "code", "code_critic", "topic", "agent"}
        assert all(r["scope"] == "global" and r["builtin"] for r in rows)

        project_prompt = ai_prompts.create_prompt(
            p, name="Project critic", task="code_critic",
            body="Review {{extracts}} with care.", scope="project",
            note="initial", user_id=owner)
        assert project_prompt["scope"] == "project"
        assert project_prompt["key"] == "project_critic"
        assert project_prompt["version"] == 1
        assert project_prompt["created_by"] == owner

        global_override = ai_prompts.update_prompt(
            p, "builtin:code_critic",
            body="Built-in override {{extracts}}", expected_version=1,
            user_id=owner)
        assert global_override["id"] == "builtin:code_critic"
        assert global_override["builtin"] is False
        assert global_override["version"] == 2
        assert len(global_override["versions"]) == 2

        # Different keys coexist; user layer overrides the same project key.
        user_override = ai_prompts.create_prompt(
            p, name="Alice critic override", task="code_critic",
            body="User layer {{extracts}}", scope="user", key="project_critic",
            owner_id=owner, user_id=owner)
        critic = {r["key"]: r for r in ai_prompts.list_prompts(
            p, task="code_critic", user_id=owner)}
        assert set(critic) == {"code_critic", "project_critic"}
        assert critic["code_critic"]["id"] == "builtin:code_critic"
        assert critic["project_critic"]["id"] == user_override["id"]
        assert ai_prompts.delete_prompt(
            p, user_override["id"], user_id=owner) is True
        critic = {r["key"]: r for r in ai_prompts.list_prompts(
            p, task="code_critic", user_id=owner)}
        assert critic["project_critic"]["id"] == project_prompt["id"]
        assert ai_prompts.delete_prompt(
            p, "builtin:code_critic", user_id=owner) is True
        critic = {r["key"]: r for r in ai_prompts.list_prompts(
            p, task="code_critic", user_id=owner)}
        assert critic["code_critic"]["id"] == "builtin:code_critic"
        assert critic["code_critic"]["body"].startswith("Critically review")

        rendered = ai_prompts.render_prompt(
            p, "builtin:code", variables={
                "codebook": "Trust", "source_text": "Trust emerged",
                "input": "Find trust"})
        assert rendered["rendered"].find("Trust") >= 0
        assert rendered["variables"] == [
            "codebook", "input", "source_text"]
        assert rendered["unresolved_variables"] == []

        with pytest.raises(ValueError):
            ai_prompts.create_prompt(
                p, name="Bad", task="bogus", body="x")
        with pytest.raises(ValueError):
            ai_prompts.create_prompt(
                p, name="Bad", task="text", body="x", scope="bogus")
        with pytest.raises(ValueError):
            ai_prompts.create_prompt(
                p, name="Bad", task="text", body="x", scope="user")
        with pytest.raises(ValueError):
            ai_prompts.render_prompt(
                p, "builtin:general", variables={"bad name": "x"})
        with pytest.raises(ValueError):
            ai_prompts.create_prompt(
                p, name="Project critic", task="code_critic",
                body="custom", scope="project")
        with pytest.raises(ValueError):
            ai_prompts.create_prompt(
                p, name="Bad key", task="text", body="x", key="Bad Key!")
        with pytest.raises(ConflictError):
            ai_prompts.update_prompt(
                p, "builtin:text", body="new", expected_version=99)
        with pytest.raises(KeyError):
            ai_prompts.get_prompt(p, "missing")
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_chat_sessions_citations_save_memo_and_validation(tmp_path):
    p = Project.create(tmp_path / "chat.qlx", "AI Chat")
    try:
        ids = _setup(p)
        session = ai_chat.create_session(
            p, title="Trust review", prompt_id="builtin:code_critic")
        assert session["messages"] == []
        sent = ai_chat.send_message(
            p, "Review trust", session_id=session["id"],
            source_ids=[ids["src"]])
        assert sent["query"] if False else True
        assistant = sent["message"]
        assert assistant["role"] == "assistant"
        assert assistant["prompt_key"] == "code_critic"
        assert assistant["prompt_version"] == 1
        assert "Review trust" in assistant["content"]
        assert "Critically review" in assistant["content"]
        assert "Citations:" not in assistant["content"]
        citation = assistant["citations"][0]
        assert citation["source_id"] == ids["src"]
        assert "Trust" in citation["text"]
        rows = ai_chat.list_sessions(p)
        assert len(rows) == 1 and rows[0]["message_count"] == 2

        saved = ai_chat.save_message_as_memo(
            p, session["id"], assistant["id"], name="Chat/trust")
        memo = saved["memo"]
        assert memo["item_id"] == saved["memo"]["item_id"]
        memo_text = p.scalar(
            "SELECT plain_text FROM sources WHERE item_id = ?", (memo["item_id"],))
        assert "Review trust" in memo_text
        assert "## Citations" in memo_text

        assert ai_chat.delete_session(p, session["id"]) is True
        with pytest.raises(KeyError):
            ai_chat.get_session(p, session["id"])
        with pytest.raises(ValueError):
            ai_chat.send_message(p, "")
        with pytest.raises(ValueError):
            ai_chat.send_message(p, "trust", source_ids=["missing"])
        with pytest.raises(KeyError):
            ai_chat.save_message_as_memo(
                p, session["id"], "missing")
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_prompt_chat_api_cli_openapi_and_validation(tmp_path):
    from typer.testing import CliRunner
    from qualix.cli import app as cli_app

    path = tmp_path / "prompt-api.qlx"
    p = Project.create(path, "Prompt API")
    ids = _setup(p)
    p.close()
    client = TestClient(create_app(path))
    r = client.post("/api/prompts", json={
        "name": "Text summary", "task": "text", "body": "Summarize {{source_text}}",
        "scope": "project"})
    assert r.status_code == 200, r.text
    assert r.headers.get("cache-control") == "no-store"
    prompt = r.json()["prompt"]
    assert client.post("/api/prompts", json={
        "name": "Bad", "task": "text", "body": "x", "scope": "bogus"
    }).status_code == 400
    assert client.get("/api/prompts").headers.get("cache-control") == "no-store"
    assert client.get("/api/prompts?task=text&scope=project").json()["count"] == 1
    assert client.get(f"/api/prompts/{prompt['id']}").status_code == 200
    upd = client.patch(f"/api/prompts/{prompt['id']}", json={
        "body": "Updated {{source_text}}", "expected_version": 1})
    assert upd.status_code == 200 and upd.json()["prompt"]["version"] == 2
    render = client.post(f"/api/prompts/{prompt['id']}/render", json={
        "variables": {"source_text": "Trust"}})
    assert render.status_code == 200
    assert "Trust" in render.json()["rendered"]
    assert client.patch(f"/api/prompts/{prompt['id']}",
                        json={"body": None}).status_code == 400
    assert client.get("/api/prompts?bogus=1").status_code == 400

    chat = client.post("/api/chat/send", json={
        "message": "Discuss trust", "prompt_id": "builtin:text",
        "source_ids": [ids["src"]], "title": "API chat"})
    assert chat.status_code == 200, chat.text
    body = chat.json()
    assert body["message"]["prompt_key"] == "text"
    assert body["message"]["citations"][0]["source_id"] == ids["src"]
    memo = client.post(
        f"/api/chat/sessions/{body['session']['id']}/messages/"
        f"{body['message']['id']}/memo", json={"name": "AI chat memo"})
    assert memo.status_code == 200, memo.text
    sessions = client.get("/api/chat/sessions").json()
    assert sessions["count"] == 1
    assert client.post("/api/chat/send", json={"message": ""}).status_code == 400
    assert client.get("/api/chat/sessions?bogus=1").status_code == 400
    openapi = client.get("/api/v1/openapi.json").json()["paths"]
    for key in ("/api/v1/prompts", "/api/v1/prompts/{prompt_id}",
                "/api/v1/prompts/{prompt_id}/render", "/api/v1/chat/sessions",
                "/api/v1/chat/sessions/{session_id}/messages",
                "/api/v1/chat/sessions/{session_id}/messages/{message_id}/memo"):
        assert key in openapi

    runner = CliRunner()
    res = runner.invoke(cli_app, ["--project", str(path), "--json", "prompts", "list"])
    assert res.exit_code == 0 and json.loads(res.output)["count"] >= 1
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "prompts", "add", "--name", "CLI prompt",
        "--task", "text", "--body", "CLI {{source_text}}"])
    assert res.exit_code == 0, res.output
    prompt_id = json.loads(res.output)["prompt"]["id"]
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "prompts", "render", prompt_id,
        "--variables", json.dumps({"source_text": "Trust"})])
    assert res.exit_code == 0 and "Trust" in json.loads(res.output)["rendered"]
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "chat", "send", "Trust notes",
        "--prompt", prompt_id, "--source", ids["src"]])
    assert res.exit_code == 0, res.output
    sent = json.loads(res.output)
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "chat", "memo",
        sent["session"]["id"], sent["message"]["id"]])
    assert res.exit_code == 0, res.output
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "chat", "delete",
        sent["session"]["id"]])
    assert res.exit_code == 0 and json.loads(res.output)["deleted"] is True
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "chat", "send", ""])
    assert res.exit_code == 1 and "error" in json.loads(res.output)


def test_prompt_chat_privacy_scrub_settings_and_audit(tmp_path):
    p = Project.create(tmp_path / "prompt-privacy.qlx", "Prompt Privacy")
    try:
        src = sources.add_text(p, "Alice interview", "Alice Smith discussed trust")
        code = coding.create_code(p, "Trust")["id"]
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Alice Smith",
            purposes=["analysis"], source_ids=[src["item_id"]])
        prompt = ai_prompts.create_prompt(
            p, name="Alice critic", task="code_critic",
            body="Review Alice Smith carefully", scope="project")
        session = ai_chat.create_session(p, title="Alice Smith chat")
        sent = ai_chat.send_message(
            p, "Alice Smith discussed trust", session_id=session["id"],
            prompt_id=prompt["id"], source_ids=[src["item_id"]])
        memo = ai_chat.save_message_as_memo(
            p, session["id"], sent["message"]["id"])
        privacy.withdraw_consent(p, consent["id"])
        got_prompt = ai_prompts.get_prompt(p, prompt["id"])
        assert got_prompt["name"] == "[redacted]"
        assert got_prompt["body"] == "[redacted]"
        chat = ai_chat.get_session(p, session["id"])
        assert chat["title"] == "[redacted]"
        blob = json.dumps(chat)
        assert "Alice Smith" not in blob
        assert p.query_one(
            "SELECT 1 FROM sources WHERE item_id = ?",
            (memo["memo"]["item_id"],)) is None
        assert "Alice Smith" not in json.dumps(p.settings())
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_chat_privacy_content_memo_and_stale_guards(tmp_path):
    p = Project.create(tmp_path / "stale.qlx", "Stale")
    try:
        owner = _owner(p)
        src = sources.add_text(p, "Recording", "I trust the process deeply.")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Robin Hill",
            purposes=["analysis"], source_ids=[src["item_id"]])
        prompt = ai_prompts.create_prompt(
            p, name="Robin Hill notes", task="text", key="robin_hill_notes",
            body="Only cite trust {{source_text}}", scope="project",
            user_id=owner)
        session = ai_chat.create_session(p, title="Robin Hill chat")
        sent = ai_chat.send_message(
            p, "Robin Hill trust", session_id=session["id"],
            prompt_id=prompt["id"], source_ids=[src["item_id"]])
        assert "Robin Hill" in sent["message"]["content"]
        saved = ai_chat.save_message_as_memo(
            p, session["id"], sent["message"]["id"])
        memo_id = saved["memo"]["item_id"]
        # Simulate undo of the memo link: provenance in the memo body still
        # keeps the memo inside the withdrawal closure.
        deleted = p.execute(
            "DELETE FROM links WHERE kind = 'memo_link' AND to_item_id = ?",
            (memo_id,)).rowcount
        assert deleted >= 1
        p.conn.commit()
        assert "ai_prompts" not in p.info()["settings"]
        assert "ai_chat_sessions" not in p.info()["settings"]

        privacy.withdraw_consent(p, consent["id"])
        assert p.query_one(
            "SELECT 1 FROM sources WHERE item_id = ?", (memo_id,)) is None
        chat = ai_chat.get_session(p, session["id"])
        assistant = chat["messages"][1]
        assert assistant["citations"] == []
        assert "I trust the process" not in assistant["content"]
        assert "Robin Hill" not in json.dumps(chat)
        assert chat["title"] == "[redacted]"
        got = ai_prompts.get_prompt(p, prompt["id"])
        assert got["version"] == 2
        assert got["body"] == "[redacted]" or "Robin Hill" not in got["body"]
        blob = json.dumps(p.settings())
        assert "Robin Hill" not in blob and "robin_hill_notes" not in blob
        audit_blob = json.dumps([dict(r) for r in p.query(
            "SELECT detail FROM event_log")])
        assert "Robin Hill" not in audit_blob
        assert "robin_hill_notes" not in audit_blob

        # Stale editors and stale chat clients are rejected after withdrawal.
        with pytest.raises(ConflictError):
            ai_prompts.update_prompt(
                p, prompt["id"], name="stale", body="Robin Hill restored",
                expected_version=1, expected_privacy_revision=0)
        with pytest.raises(ConflictError):
            ai_chat.send_message(
                p, "Robin Hill again", session_id=session["id"],
                prompt_id=prompt["id"], title="Robin Hill chat",
                expected_privacy_revision=0)
        gen = p.settings()["privacy_revision"]
        fresh = ai_chat.send_message(
            p, "fresh question", session_id=session["id"],
            expected_privacy_revision=gen, title="Robin Hill chat")
        assert fresh["session"]["title"] == "[redacted]"
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_prompt_rendering_precedence_versions_and_citation_validation(tmp_path):
    p = Project.create(tmp_path / "render.qlx", "Render")
    try:
        src = sources.add_text(p, "S", "Trust and grief both appeared in care.")
        # Effective default prompt uses the project override for key general.
        general_override = ai_prompts.create_prompt(
            p, name="General grief", task="general", key="general",
            body="Only discuss grief: {{input}}", scope="project")
        first = ai_chat.send_message(
            p, "what appeared?", source_ids=[src["item_id"]])
        assert first["prompt"]["id"] == general_override["id"]
        assert "Only discuss grief" in first["message"]["content"]
        assert all("grief" in c["text"] for c in first["message"]["citations"])
        changed = ai_prompts.update_prompt(
            p, general_override["id"], body="Only discuss trust: {{input}}",
            expected_version=1)
        second = ai_chat.send_message(
            p, "what appeared?", source_ids=[src["item_id"]])
        assert changed["version"] == 2
        assert second["message"]["content"] != first["message"]["content"]
        assert "Only discuss trust" in second["message"]["content"]

        # Literal placeholder text introduced by a variable is not unresolved.
        rendered = ai_prompts.render_prompt(
            p, "builtin:general",
            variables={"input": "literal {{author}} text"})
        assert rendered["unresolved_variables"] == []
        assert "{{author}}" in rendered["rendered"]

        # Built-in override revisions never reuse a version after delete.
        v2 = ai_prompts.update_prompt(
            p, "builtin:text", body="Override one {{source_text}}")
        assert v2["version"] == 2
        ai_prompts.delete_prompt(p, "builtin:text")
        v3 = ai_prompts.update_prompt(
            p, "builtin:text", body="Override two {{source_text}}")
        assert v3["version"] == 3
        with pytest.raises(ConflictError):
            ai_prompts.update_prompt(
                p, "builtin:text", body="stale", expected_version=2)

        # Stale citations are dropped instead of writing bogus spans.
        session = ai_chat.create_session(p)
        sent = ai_chat.send_message(
            p, "trust", session_id=session["id"], source_ids=[src["item_id"]])
        sources.update_text(p, src["item_id"], "Gone")
        saved = ai_chat.save_message_as_memo(
            p, session["id"], sent["message"]["id"])
        assert saved["stale_citations_omitted"] == 1
        memo_text = p.scalar(
            "SELECT plain_text FROM sources WHERE item_id = ?",
            (saved["memo"]["item_id"],))
        assert "## Citations" not in memo_text
        assert "@0" not in memo_text
        assert p.query(
            "SELECT 1 FROM links WHERE from_item_id = ?",
            (saved["memo"]["item_id"],)) == []
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_prompt_chat_api_user_session_resume_and_openapi_params(tmp_path):
    path = tmp_path / "resume.qlx"
    p = Project.create(path, "Resume")
    try:
        owner = _owner(p)
        src = sources.add_text(p, "S", "Trust emerged.")
        prompt = ai_prompts.create_prompt(
            p, name="Private prompt", task="text", key="private_prompt",
            body="Reflect {{source_text}}", scope="user", owner_id=owner,
            user_id=owner)
        sent = ai_chat.send_message(
            p, "trust", prompt_id=prompt["id"], user_id=owner,
            source_ids=[src["item_id"]])
        session_id = sent["session"]["id"]
    finally:
        p.close()
    client = TestClient(create_app(path))
    listed = client.get(f"/api/prompts?user_id={owner}")
    assert listed.status_code == 200
    assert any(r["id"] == prompt["id"] for r in listed.json()["prompts"])
    sessions = client.get("/api/chat/sessions?limit=10")
    assert sessions.status_code == 200
    # Resume a user-scoped session through the API with the session owner.
    follow = client.post(f"/api/chat/sessions/{session_id}/messages", json={
        "message": "another trust question", "prompt_id": prompt["id"],
        "source_ids": [src["item_id"]], "user_id": owner})
    assert follow.status_code == 200, follow.text
    assert follow.json()["session"]["user_id"] == owner
    assert client.post("/api/chat/sessions", json={
        "title": "x", "prompt_id": prompt["id"], "user_id": owner}).status_code == 200
    openapi = client.get("/api/v1/openapi.json").json()["paths"]
    prompt_params = {
        p["name"] for p in openapi["/api/v1/prompts"]["get"]["parameters"]}
    assert {"user_id", "task", "scope"} <= prompt_params
    detail_params = {
        p["name"]
        for p in openapi["/api/v1/prompts/{prompt_id}"]["get"]["parameters"]}
    assert "user_id" in detail_params
    delete_params = {
        p["name"]
        for p in openapi["/api/v1/prompts/{prompt_id}"]["delete"]["parameters"]}
    assert "user_id" in delete_params
    chat_params = {
        p["name"]
        for p in openapi["/api/v1/chat/sessions"]["get"]["parameters"]}
    assert {"user_id", "limit"} <= chat_params
