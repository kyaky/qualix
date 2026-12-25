"""Consent-gated provider-backed chat interface (AI-02 provider extension)."""

from __future__ import annotations

import json

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from qualix.cli import app as cli_app
from qualix.db import ConflictError, Project
from qualix.services import ai, ai_chat, ai_identity, audit, exports, privacy, providers, sources
from qualix.web.app import create_app


PROVIDER = {
    "kind": "openai_compatible",
    "base_url": "https://api.example.com/v1",
    "model": "test-chat-model",
    "temperature": 0.0,
    "max_tokens": 128,
}


class _MockProvider:
    calls: list[dict] = []
    fail: Exception | None = None
    reply = "Trust matters here."

    def __init__(self, config):
        self.config = config

    def complete_chat(self, messages, *, cancel_event=None, guard=None):
        if guard is not None:
            guard()
        type(self).calls.append({
            "messages": messages, "model": self.config.model,
            "base_url": self.config.base_url,
        })
        if type(self).fail is not None:
            raise type(self).fail
        return {
            "content": type(self).reply,
            "model": self.config.model,
            "provider": self.config.kind,
            "usage": {"prompt_tokens": 11, "completion_tokens": 7},
            "cost_usd": 0.0,
            "destination": self.config.destination_fingerprint(),
        }


@pytest.fixture
def provider_chat(tmp_path, monkeypatch):
    _MockProvider.calls = []
    _MockProvider.fail = None
    monkeypatch.setattr(
        providers, "OpenAICompatibleProvider", _MockProvider)
    path = tmp_path / "provider-chat.qlx"
    p = Project.create(path, "Provider Chat")
    ai.set_ai_enabled(p, True)
    src = sources.add_text(p, "Interview", "Trust matters here deeply.")
    consent = privacy.create_consent(
        p, participant_code="P1", participant_name="Alice",
        purposes=["analysis", "ai_processing", "quotation"],
        source_ids=[src["item_id"]])
    p.close()
    return {
        "path": path, "source_id": src["item_id"],
        "consent_id": consent["id"],
    }


def _open_preview(p, sid, **extra):
    kwargs = {
        "message": "What about trust?", "source_ids": [sid],
        "provider": PROVIDER, "title": "Provider turn",
        "prompt_id": "builtin:text",
    }
    kwargs.update(extra)
    return ai_chat.preview_provider_chat(p, **kwargs)


def test_provider_preview_consent_gating_and_send(provider_chat):
    path = provider_chat["path"]
    sid = provider_chat["source_id"]
    p = Project.open(path)
    try:
        # Disabled AI blocks preview.
        ai.set_ai_enabled(p, False)
        with pytest.raises(PermissionError):
            _open_preview(p, sid)
        ai.set_ai_enabled(p, True)
        # Fake provider is rejected; offline chat is the default.
        with pytest.raises(ValueError):
            _open_preview(p, sid, provider={"kind": "fake"})
        unlinked = sources.add_text(p, "Unlinked", "no consent recorded")
        with pytest.raises(PermissionError):
            _open_preview(p, unlinked["item_id"])
        preview = _open_preview(p, sid)
        assert preview["requires_consent"] is True
        assert preview["consent_token"]
        assert preview["provider"]["model"] == "test-chat-model"
        assert preview["data_scope"]["source_ids"] == [sid]
        assert preview["data_scope"]["sources"][0]["sha256"]
        msgs = preview["request_preview"]["messages"]
        assert msgs[0]["role"] == "system"
        assert msgs[1]["role"] == "user"
        assert "Trust matters here" in msgs[1]["content"]
        assert "api_key" not in json.dumps(preview["provider"])
        token = preview["consent_token"]
        sent = ai_chat.send_message(
            p, "What about trust?", source_ids=[sid], provider=PROVIDER,
            consent_token=token, title="Provider turn",
            prompt_id="builtin:text")
        assert _MockProvider.calls and _MockProvider.calls[0]["model"] == "test-chat-model"
        msg = sent["message"]
        assert msg["mode"] == "provider"
        assert msg["content"] == "Trust matters here."
        assert msg["citations"][0]["source_id"] == sid
        assert msg["provider"]["usage"] == {
            "prompt_tokens": 11, "completion_tokens": 7}
        assert sent["session"]["messages"][0]["mode"] == "provider"
        loaded = ai_chat.get_session(p, sent["session"]["id"])
        assert loaded["messages"][1]["provider"]["model"] == "test-chat-model"
        assert "api_key" not in json.dumps(loaded)
        # One-use token cannot be replayed.
        with pytest.raises(PermissionError):
            ai_chat.send_message(
                p, "What about trust?", source_ids=[sid], provider=PROVIDER,
                consent_token=token, title="Provider turn",
                prompt_id="builtin:text")
        # Token required.
        with pytest.raises(PermissionError):
            ai_chat.send_message(
                p, "hi", provider=PROVIDER, consent_token="")
        # Save as memo works with provider replies and provenance.
        saved = ai_chat.save_message_as_memo(
            p, sent["session"]["id"], msg["id"], name="Provider memo")
        assert saved["memo"]["name"] == "Provider memo"
        memo_text = p.scalar(
            "SELECT plain_text FROM sources WHERE item_id = ?",
            (saved["memo"]["item_id"],))
        assert "Trust matters here." in memo_text
        # Provider chat turns flow into AI-use disclosures and share/export
        # statement snapshots (with source-scope filtering for consented shares).
        stmt = ai.use_statement(p)
        assert stmt["provider_chat_turns"] == 1
        assert stmt["provider_chat_prompt_tokens"] == 11
        assert stmt["provider_chat_completion_tokens"] == 7
        entry = next(x for x in stmt["providers"]
                     if x["provider"] == "openai_compatible"
                     and x["model"] == "test-chat-model")
        assert entry["chat_turns"] == 1 and entry["runs"] == 0
        md = ai_identity.render_use_statement_markdown(p)
        assert "Total provider chat turns: 1" in md
        assert "1 chat turn(s)" in md
        bundle = exports.build_export_data(
            p, config={"redaction": "consented", "blocks": ["ai_statement"]},
            format="json")
        assert bundle["ai_statement"]["provider_chat_turns"] == 1
        assert any(x.get("chat_turns") == 1
                   for x in bundle["ai_statement"]["providers"])
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_provider_preview_staleness_withdrawal_and_disable(provider_chat):
    path = provider_chat["path"]
    sid = provider_chat["source_id"]
    p = Project.open(path)
    try:
        # Source edit after preview invalidates the token fingerprint.
        preview = _open_preview(p, sid)
        sources.update_text(p, sid, "Changed text")
        with pytest.raises(ConflictError):
            ai_chat.send_message(
                p, "What about trust?", source_ids=[sid], provider=PROVIDER,
                consent_token=preview["consent_token"],
                prompt_id="builtin:text")
        assert _MockProvider.calls == []
        # AI disabled after preview blocks before network.
        preview2 = _open_preview(p, sid)
        ai.set_ai_enabled(p, False)
        with pytest.raises(PermissionError):
            ai_chat.send_message(
                p, "What about trust?", source_ids=[sid], provider=PROVIDER,
                consent_token=preview2["consent_token"],
                prompt_id="builtin:text")
        ai.set_ai_enabled(p, True)
        # Provider failure surfaces the error and sends no message.
        preview3 = _open_preview(p, sid)
        _MockProvider.fail = providers.ProviderResponseError("bad upstream")
        with pytest.raises(providers.ProviderResponseError):
            ai_chat.send_message(
                p, "What about trust?", source_ids=[sid], provider=PROVIDER,
                consent_token=preview3["consent_token"],
                prompt_id="builtin:text")
        assert ai_chat.list_sessions(p) == []
        _MockProvider.fail = None
        _MockProvider.calls = []
        # Provider chat cannot run inside an outer transaction (rollback would
        # restore a consumed token after the network call).
        preview5 = _open_preview(p, sid)
        with p.transaction():
            with pytest.raises(ConflictError):
                ai_chat.send_message(
                    p, "What about trust?", source_ids=[sid],
                    provider=PROVIDER,
                    consent_token=preview5["consent_token"],
                    prompt_id="builtin:text")
        assert _MockProvider.calls == []
        ok = ai_chat.send_message(
            p, "What about trust?", source_ids=[sid], provider=PROVIDER,
            consent_token=preview5["consent_token"],
            prompt_id="builtin:text")
        assert ok["message"]["mode"] == "provider"
        assert len(_MockProvider.calls) == 1
        # Withdrawal revokes outstanding provider chat consents.
        preview4 = _open_preview(p, sid)
        assert p.settings().get("ai_chat_provider_consents")
        privacy.withdraw_consent(p, provider_chat["consent_id"])
        assert "ai_chat_provider_consents" not in p.info()["settings"]
        p.close()
        p2 = Project.open(path)
        try:
            gen = p2.settings().get("privacy_revision", 0)
            with pytest.raises((PermissionError, ConflictError, ValueError)):
                ai_chat.send_message(
                    p2, "What about trust?", source_ids=[sid],
                    provider=PROVIDER,
                    consent_token=preview4["consent_token"],
                    prompt_id="builtin:text",
                    expected_privacy_revision=gen)
        finally:
            p2.close()
    finally:
        try:
            p.close()
        except Exception:
            pass


def test_provider_chat_api_and_cli(provider_chat, monkeypatch):
    path = provider_chat["path"]
    sid = provider_chat["source_id"]
    client = TestClient(create_app(path))
    preview = client.post("/api/v1/chat/provider/preview", json={
        "message": "What about trust?", "source_ids": [sid],
        "provider": PROVIDER, "title": "API provider"})
    assert preview.status_code == 200, preview.text
    assert preview.headers.get("cache-control") == "no-store"
    pv = preview.json()
    assert pv["consent_token"] and pv["request_preview"]["messages"]
    assert "api_key" not in json.dumps(pv["provider"])
    missing = client.post("/api/v1/chat/provider/send", json={
        "message": "What about trust?", "source_ids": [sid],
        "provider": PROVIDER})
    assert missing.status_code == 409
    bad = client.post("/api/v1/chat/provider/preview", json={
        "message": "x", "provider": {"kind": "fake"}})
    assert bad.status_code == 400
    sent = client.post("/api/v1/chat/provider/send", json={
        "message": "What about trust?", "source_ids": [sid],
        "provider": PROVIDER, "consent_token": pv["consent_token"],
        "title": "API provider"})
    assert sent.status_code == 200, sent.text
    body = sent.json()
    assert body["message"]["mode"] == "provider"
    assert body["message"]["provider"]["model"] == "test-chat-model"
    # Provider errors map to 502 and persist nothing.
    pv2 = client.post("/api/v1/chat/provider/preview", json={
        "message": "Another question", "source_ids": [sid],
        "provider": PROVIDER}).json()
    _MockProvider.fail = providers.ProviderError("upstream down")
    failed = client.post("/api/v1/chat/provider/send", json={
        "message": "Another question", "source_ids": [sid],
        "provider": PROVIDER, "consent_token": pv2["consent_token"]})
    assert failed.status_code == 502
    _MockProvider.fail = None
    openapi = client.get("/api/v1/openapi.json").json()["paths"]
    assert "/api/v1/chat/provider/preview" in openapi
    assert "/api/v1/chat/provider/send" in openapi
    schema = openapi["/api/v1/chat/provider/send"]["post"]["requestBody"][
        "content"]["application/json"]["schema"]
    assert "consent_token" in schema["properties"]

    runner = CliRunner()
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "chat", "preview",
        "CLI question about trust", "--source", sid,
        "--provider", json.dumps(PROVIDER)])
    assert res.exit_code == 0, res.output
    cli_token = json.loads(res.output)["consent_token"]
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "chat", "send",
        "CLI question about trust", "--source", sid,
        "--provider", json.dumps(PROVIDER),
        "--consent-token", cli_token])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["message"]["mode"] == "provider"



def test_openai_compatible_complete_chat_parses_and_rejects_echo():
    import io as _io
    cfg = providers.ProviderConfig(
        kind="openai_compatible", base_url="https://api.example.com/v1",
        model="chat-model", api_key="sekret-key",
        cost_per_1k_in=0.001, cost_per_1k_out=0.002)
    seen: list[dict] = []
    guards: list[int] = []

    class _Resp:
        def __init__(self, payload):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, n=-1):
            return self.payload

    def opener(req, timeout):
        seen.append({
            "url": req.full_url, "headers": dict(req.headers),
            "body": json.loads(req.data.decode("utf-8")),
        })
        return _Resp(json.dumps({
            "choices": [{"message": {"content": "Trust matters here."}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10},
        }).encode("utf-8"))

    prov = providers.OpenAICompatibleProvider(cfg, opener=opener)
    result = prov.complete_chat(
        [{"role": "system", "content": "Sys"},
         {"role": "user", "content": "Hello"}],
        guard=lambda: guards.append(1))
    assert result["content"] == "Trust matters here."
    assert result["usage"] == {"prompt_tokens": 20, "completion_tokens": 10}
    assert result["cost_usd"] == pytest.approx(0.00004)
    assert result["model"] == "chat-model" and result["provider"] == "openai_compatible"
    assert seen[0]["url"] == "https://api.example.com/v1/chat/completions"
    assert seen[0]["headers"]["Authorization"] == "Bearer sekret-key"
    assert seen[0]["body"]["messages"][0]["role"] == "system"
    assert seen[0]["body"]["stream"] is False
    assert guards == [1]

    def echo_opener(req, timeout):
        return _Resp(json.dumps({
            "choices": [{"message": {"content": "echo sekret-key"}}],
        }).encode("utf-8"))

    prov_echo = providers.OpenAICompatibleProvider(cfg, opener=echo_opener)
    with pytest.raises(providers.ProviderResponseError):
        prov_echo.complete_chat([{"role": "user", "content": "x"}])
    with pytest.raises(ValueError):
        prov.complete_chat([])
    with pytest.raises(ValueError):
        prov.complete_chat([{"role": "tool", "content": "x"}])
