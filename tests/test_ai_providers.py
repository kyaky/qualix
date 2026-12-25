"""Consent-gated AI provider adapters (OpenAI-compatible local stub server)."""

from __future__ import annotations

import json
import socket
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from starlette.testclient import TestClient

from qualix.db import ConflictError, Project
from qualix.services import ai, audit, coding, providers, qdpx, sources
from qualix.web.app import create_app


def _chat_response(content: str, *, prompt_tokens: int = 10,
                   completion_tokens: int = 5) -> dict:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content},
            "finish_reason": "stop",
        }],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        },
    }


class StubProvider:
    """Tiny local OpenAI-compatible HTTP server on an ephemeral port."""

    def __init__(self):
        self.requests: list[dict] = []
        self.queue: list[dict] = []
        self.default = _chat_response("[]")
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw.decode("utf-8"))
                except ValueError:
                    body = None
                stub.requests.append({
                    "path": self.path,
                    "headers": {k: v for k, v in self.headers.items()},
                    "body": body,
                })
                item = stub.queue.pop(0) if stub.queue else {"body": stub.default}
                delay = float(item.get("delay") or 0)
                if delay:
                    time.sleep(delay)
                status = int(item.get("status") or 200)
                if "raw" in item:
                    payload = item["raw"].encode("utf-8")
                else:
                    payload = json.dumps(item["body"]).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                for key, value in (item.get("headers") or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address
        return f"http://{host}:{port}/v1"

    def enqueue_content(self, content: str, **kwargs) -> None:
        item = {"body": _chat_response(content, **{
            k: v for k, v in kwargs.items()
            if k in ("prompt_tokens", "completion_tokens")})}
        for key in ("status", "delay", "headers"):
            if key in kwargs:
                item[key] = kwargs[key]
        self.queue.append(item)

    def close(self) -> None:
        try:
            self.server.shutdown()
        finally:
            self.server.server_close()
            self.thread.join(timeout=3)


@pytest.fixture()
def stub():
    server = StubProvider()
    yield server
    server.close()


@pytest.fixture()
def proj(tmp_path):
    p = Project.create(tmp_path / "provider.qlx", "Provider")
    yield p
    p.close()


def _config(stub: StubProvider, **overrides) -> dict:
    cfg = {
        "kind": "openai_compatible",
        "base_url": stub.base_url,
        "model": "local-test-model",
        "timeout": 5.0,
        "temperature": 0.2,
        "max_tokens": 128,
    }
    cfg.update(overrides)
    return cfg


def _setup(proj: Project):
    from qualix.services import privacy
    src = sources.add_text(proj, "Interview", "I love fishing. The river is calm.")
    code = coding.create_code(proj, "Fishing")
    privacy.create_consent(
        proj, participant_code="P01", purposes=["ai_processing"],
        source_ids=[src["item_id"]])
    ai.set_ai_enabled(proj, True)
    return src, code


def _preview(proj: Project, source_id: str, cfg: dict, **kwargs) -> dict:
    return ai.preview_provider_run(proj, source_id, cfg, **kwargs)


def test_openai_compatible_contract_grounding_usage_and_no_direct_writes(proj, stub):
    src, code = _setup(proj)
    stub.enqueue_content(json.dumps([
        {"quote": "fishing", "code_name": "Fishing",
         "rationale": "explicit mention", "confidence": 0.9,
         "extra_field_from_model": "kept in raw output"},
    ]))
    cfg = _config(stub, cost_per_1k_in=1.0, cost_per_1k_out=2.0)
    preview = _preview(proj, src["item_id"], cfg,
                       prompt_template="Focus on activities.",
                       params={"language": "en"})
    assert preview["requires_consent"] is True
    assert preview["outside_localhost"] is False
    scope = preview["data_scope"]
    assert scope["source_chars"] == len("I love fishing. The river is calm.")
    assert "fishing" in scope["source_preview"]
    assert scope["source_text"] == "I love fishing. The river is calm."
    assert scope["codebook_entries"] == 1
    assert scope["codebook"][0]["name"] == "Fishing"
    assert "Focus on activities." in scope["effective_instructions"]
    assert preview["credential_source"] == "none"
    req_preview = preview["request_preview"]
    assert req_preview["model"] == "local-test-model"
    assert req_preview["sent_fields"] == [
        "messages", "model", "temperature", "max_tokens", "stream"]
    assert req_preview["messages"][1]["role"] == "user"
    token = preview["consent_token"]
    assert stub.requests == []
    # Raw token is returned once and never stored in project settings/info.
    assert token not in json.dumps(proj.settings())
    assert token not in json.dumps(proj.info())
    assert "api_key" not in preview["provider"] and "sk-" not in json.dumps(preview)

    # Passing a real adapter through the offline entry point is rejected.
    real_provider = providers.OpenAICompatibleProvider(
        providers.parse_provider_config(cfg))
    with pytest.raises(PermissionError, match="run_provider_suggestions"):
        ai.run_fake_suggestions(proj, src["item_id"], provider=real_provider)
    assert stub.requests == []

    res = ai.run_provider_suggestions(
        proj, src["item_id"], cfg, consent_token=token,
        prompt_template="Focus on activities.", params={"language": "en"})
    assert len(stub.requests) == 1
    req = stub.requests[0]
    assert req["path"] == "/v1/chat/completions"
    assert req["body"]["model"] == preview["request_preview"]["model"]
    assert req["body"]["temperature"] == preview["request_preview"]["temperature"]
    assert req["body"]["max_tokens"] == preview["request_preview"]["max_tokens"]
    assert req["body"]["messages"] == preview["request_preview"]["messages"]
    assert "Focus on activities." in req["body"]["messages"][0]["content"]
    user_payload = json.loads(req["body"]["messages"][1]["content"])
    assert user_payload["source_text"] == "I love fishing. The river is calm."
    assert user_payload["codebook"][0]["name"] == "Fishing"
    assert user_payload["params"] == {"language": "en"}

    run = res["run"]
    assert run["provider"] == "openai_compatible"
    assert run["model"] == "local-test-model"
    assert run["status"] == "completed"
    assert run["tokens_in"] == 10 and run["tokens_out"] == 5
    assert run["cost_usd"] == pytest.approx(10 / 1000 * 1.0 + 5 / 1000 * 2.0)
    assert run["source_hash"] == ai.source_hash(
        "I love fishing. The river is calm.")
    assert run["prompt_hash"] == preview["effective_prompt_hash"]
    assert run["params"]["provider"]["model"] == "local-test-model"
    assert isinstance(run["output"], dict)
    assert run["output"]["parse_version"] == 1
    assert "extra_field_from_model" in run["output"]["raw"]
    assert run["output"]["suggestions"][0]["quote"] == "fishing"
    sug = res["suggestions"][0]
    assert sug["status"] == "suggested" and sug["grounded"] == 1
    assert sug["code_id"] == code["id"] and sug["quote"] == "fishing"
    assert proj.scalar("SELECT COUNT(*) FROM coding_references") == 0
    assert proj.self_check()["ok"] is True
    assert audit.verify_chain(proj)["ok"] is True

    # Consent tokens are strictly one-shot.
    with pytest.raises(PermissionError, match="already used"):
        ai.run_provider_suggestions(
            proj, src["item_id"], cfg, consent_token=token,
            prompt_template="Focus on activities.", params={"language": "en"})
    assert len(stub.requests) == 1


def test_provider_requires_enabled_switch_consent_and_matching_request(proj, stub):
    src, _ = _setup(proj)
    cfg = _config(stub)
    ai.set_ai_enabled(proj, False)
    with pytest.raises(PermissionError, match="disabled"):
        _preview(proj, src["item_id"], cfg)
    assert stub.requests == []
    with pytest.raises(PermissionError, match="disabled"):
        ai.run_provider_suggestions(proj, src["item_id"], cfg,
                                    consent_token="not-a-token")
    assert stub.requests == []

    ai.set_ai_enabled(proj, True)
    preview = _preview(proj, src["item_id"], cfg)
    with pytest.raises(PermissionError, match="consent"):
        ai.run_provider_suggestions(proj, src["item_id"], cfg,
                                    consent_token="not-a-token")
    assert stub.requests == []

    # Editing the source invalidates the preview consent (token is not consumed).
    sources.update_text(proj, src["item_id"], "I love fishing. The river is deep.")
    with pytest.raises(PermissionError, match="preview again"):
        ai.run_provider_suggestions(proj, src["item_id"], cfg,
                                    consent_token=preview["consent_token"])
    assert stub.requests == []

    # Changing request-affecting config (temperature/max_tokens/model) also
    # invalidates consent.
    preview2 = _preview(proj, src["item_id"], cfg)
    for changed in (
        dict(cfg, model="different-model"),
        dict(cfg, temperature=0.9),
        dict(cfg, max_tokens=64),
        dict(cfg, max_retries=1),
    ):
        with pytest.raises(PermissionError, match="preview again"):
            ai.run_provider_suggestions(proj, src["item_id"], changed,
                                        consent_token=preview2["consent_token"])
        assert stub.requests == []

    # Params are part of the consent fingerprint too.
    preview3 = _preview(proj, src["item_id"], cfg, params={"language": "en"})
    with pytest.raises(PermissionError, match="preview again"):
        ai.run_provider_suggestions(proj, src["item_id"], cfg,
                                    consent_token=preview3["consent_token"],
                                    params={"language": "zh"})


def test_provider_readonly_rejects_before_network(tmp_path, stub):
    from qualix.services import privacy
    path = tmp_path / "readonly-provider.qlx"
    p = Project.create(path, "Readonly")
    src = sources.add_text(p, "Doc", "alpha beta")
    privacy.create_consent(
        p, participant_code="P01", purposes=["ai_processing"],
        source_ids=[src["item_id"]])
    coding.create_code(p, "A")
    ai.set_ai_enabled(p, True)
    cfg = _config(stub)
    token_preview = _preview(p, src["item_id"], cfg)
    p.close()
    ro = Project.open(path, readonly=True)
    try:
        with pytest.raises(PermissionError, match="read-only"):
            _preview(ro, src["item_id"], cfg)
        with pytest.raises(PermissionError, match="read-only"):
            ai.run_provider_suggestions(
                ro, src["item_id"], cfg,
                consent_token=token_preview["consent_token"])
        with pytest.raises(PermissionError, match="read-only"):
            ai.run_fake_suggestions(ro, src["item_id"], suggestions=[])
        assert stub.requests == []
    finally:
        ro.close()


def test_invalid_provider_outputs_reject_whole_run(proj, stub):
    src, code = _setup(proj)
    cfg = _config(stub)
    bad_outputs = [
        "this is not json",
        "Here is the JSON: " + json.dumps([
            {"quote": "fishing", "code_id": code["id"]}]),
        "```json\n[]\n```",
        json.dumps([{"quote": "fishing", "code_id": code["id"],
                     "confidence": None}]),
        json.dumps([{"quote": "fishing", "code_id": code["id"],
                     "confidence": 2.0}]),
        json.dumps([
            {"quote": "fishing", "code_id": code["id"], "confidence": 0.9},
            {"quote": "ocean", "code_id": code["id"], "confidence": 0.8},
        ]),
        json.dumps([{"quote": "fishing", "code_id": "missing-id",
                     "code_name": "Fishing"}]),
        json.dumps([{"quote": "fishing", "code_name": "No Such Code"}]),
        json.dumps([{"quote": "fishing"}]),
        json.dumps({"not": "a list"}),
    ]
    for idx, content in enumerate(bad_outputs):
        stub.enqueue_content(content)
        preview = _preview(proj, src["item_id"], cfg)
        with pytest.raises(providers.ProviderResponseError):
            ai.run_provider_suggestions(
                proj, src["item_id"], cfg,
                consent_token=preview["consent_token"])
        assert proj.scalar("SELECT COUNT(*) FROM ai_runs") == 0
        assert proj.scalar("SELECT COUNT(*) FROM ai_suggestions") == 0
        assert proj.scalar("SELECT COUNT(*) FROM ai_grounding_checks") == 0
        assert proj.scalar("SELECT COUNT(*) FROM coding_references") == 0
        assert proj.self_check()["ok"] is True
        if idx == 0:
            # The token was atomically consumed before the network call even
            # though the provider returned invalid output.
            with pytest.raises(PermissionError, match="already used"):
                ai.run_provider_suggestions(
                    proj, src["item_id"], cfg,
                    consent_token=preview["consent_token"])
            assert len(stub.requests) == 1
    # Oversized token usage is rejected as invalid upstream output.
    stub.enqueue_content("[]", prompt_tokens=20_000_000)
    preview_usage = _preview(proj, src["item_id"], cfg)
    with pytest.raises(providers.ProviderResponseError, match="usage"):
        ai.run_provider_suggestions(
            proj, src["item_id"], cfg,
            consent_token=preview_usage["consent_token"])
    assert proj.scalar("SELECT COUNT(*) FROM ai_runs") == 0


def test_provider_timeout_retry_and_redirects_rejected(proj, stub):
    src, _ = _setup(proj)
    timeout_cfg = _config(stub, timeout=0.1)
    preview = _preview(proj, src["item_id"], timeout_cfg)
    stub.enqueue_content("[]", delay=0.5)
    with pytest.raises(providers.ProviderTimeout):
        ai.run_provider_suggestions(
            proj, src["item_id"], timeout_cfg,
            consent_token=preview["consent_token"])
    assert proj.scalar("SELECT COUNT(*) FROM ai_runs") == 0
    assert proj.self_check()["ok"] is True

    retry_cfg = _config(stub, max_retries=1)
    preview2 = _preview(proj, src["item_id"], retry_cfg)
    stub.queue.append({"status": 500, "raw": "boom"})
    stub.enqueue_content("[]")
    res = ai.run_provider_suggestions(
        proj, src["item_id"], retry_cfg,
        consent_token=preview2["consent_token"])
    assert res["run"]["status"] == "completed"
    # One timed-out request from the first case + two attempts for the retry.
    assert len(stub.requests) == 3
    assert proj.self_check()["ok"] is True

    # Redirects are refused without following a second hop.
    target = StubProvider()
    try:
        redirect_cfg = _config(stub)
        preview3 = _preview(proj, src["item_id"], redirect_cfg)
        stub.queue.append({
            "status": 302, "raw": "",
            "headers": {"Location": target.base_url + "/chat/completions"},
        })
        with pytest.raises(providers.ProviderError, match="redirect"):
            ai.run_provider_suggestions(
                proj, src["item_id"], redirect_cfg,
                consent_token=preview3["consent_token"])
        assert target.requests == []
        assert stub.requests[-1]["path"] == "/v1/chat/completions"
    finally:
        target.close()

    # Malformed HTTP JSON envelope is rejected.
    invalid_cfg = _config(stub)
    preview4 = _preview(proj, src["item_id"], invalid_cfg)
    stub.queue.append({"status": 200, "raw": "not-json"})
    with pytest.raises(providers.ProviderResponseError):
        ai.run_provider_suggestions(
            proj, src["item_id"], invalid_cfg,
            consent_token=preview4["consent_token"])

    for bad in (
        {"kind": "unknown", "base_url": stub.base_url, "model": "m"},
        {"kind": False, "base_url": stub.base_url, "model": "m"},
        {"kind": "openai_compatible", "base_url": stub.base_url, "model": "m",
         "unknown_field": 1},
        {"kind": "openai_compatible", "base_url": stub.base_url, "model": None},
        {"kind": "openai_compatible", "base_url": None, "model": "m"},
        {"kind": "openai_compatible", "base_url": "", "model": "m"},
        {"kind": "openai_compatible", "base_url": stub.base_url, "model": "m",
         "api_key_env": ""},
        {"kind": "openai_compatible", "base_url": stub.base_url, "model": "m",
         "api_key": ""},
        {"kind": "openai_compatible", "base_url": "http://example.com/v1", "model": "m"},
        {"kind": "openai_compatible", "base_url": "https://user:pass@example.com/v1", "model": "m"},
        {"kind": "openai_compatible", "base_url": "https://example.com/v1?x=1", "model": "m"},
        {"kind": "openai_compatible", "base_url": "https://example.com/v1#frag", "model": "m"},
        {"kind": "openai_compatible", "base_url": stub.base_url, "model": ""},
        {"kind": "openai_compatible", "base_url": stub.base_url, "model": "m",
         "timeout": 0},
        {"kind": "openai_compatible", "base_url": stub.base_url, "model": "m",
         "cost_per_1k_in": 1e308},
        {"kind": "openai_compatible", "base_url": stub.base_url, "model": "m",
         "api_key_env": "AWS_SECRET_ACCESS_KEY"},
        {"kind": "openai_compatible", "base_url": stub.base_url, "model": "m",
         "api_key_env": "BAD-NAME"},
    ):
        with pytest.raises(ValueError):
            providers.parse_provider_config(bad)
    for params in (
        {"nested": {"api_key": "leak"}},
        {"api-key": "leak"},
        {"x-api-key": "leak"},
        {"accessToken": "leak"},
        {"token": "leak"},
    ):
        with pytest.raises(ValueError, match="sensitive"):
            providers.sanitize_params(params)
    with pytest.raises(ValueError, match="sensitive"):
        _preview(proj, src["item_id"], _config(stub), params={"token": "leak"})


def test_provider_secret_projection_echo_and_qdpx_scan(tmp_path, stub):
    path = tmp_path / "secret.qlx"
    p = Project.create(path, "Secret")
    secret = "sk-super-secret-xyz"
    try:
        src, code = _setup(p)
        remote = {"kind": "openai_compatible", "base_url": "http://10.0.0.5/v1",
                  "model": "m", "api_key": secret}
        with pytest.raises(ValueError, match="HTTPS"):
            _preview(p, src["item_id"], remote)
        stub.enqueue_content(json.dumps([
            {"quote": "fishing", "code_id": code["id"], "confidence": 0.8},
        ]))
        cfg = _config(stub, api_key=secret)
        preview = _preview(p, src["item_id"], cfg)
        assert preview["credential_source"] == "inline"
        assert secret not in json.dumps(preview)
        assert stub.requests == []
        res = ai.run_provider_suggestions(
            p, src["item_id"], cfg, consent_token=preview["consent_token"])
        assert stub.requests[-1]["headers"]["Authorization"] == f"Bearer {secret}"
        assert secret not in json.dumps(res)
        assert secret not in json.dumps(res["run"]["params"])
        assert secret not in json.dumps(res["run"]["output"])
        rows = p.query("SELECT * FROM event_log ORDER BY seq")
        assert secret not in json.dumps([dict(r) for r in rows], default=str)
        rows = p.query("SELECT * FROM command_journal")
        assert secret not in json.dumps([dict(r) for r in rows], default=str)
        assert secret not in json.dumps(p.settings())
        assert secret not in json.dumps(p.info())
        # Raw consent token must not appear through generic project/report APIs.
        assert preview["consent_token"] not in json.dumps(p.info())
        backup = tmp_path / "secret-backup.qlx"
        p.backup(backup)
        assert secret.encode() not in backup.read_bytes()
        out = tmp_path / "secret.qdpx"
        qdpx.export_qdpx(p, out)
        with zipfile.ZipFile(out) as zf:
            for name in zf.namelist():
                assert secret.encode() not in zf.read(name), name
        # Echoing the credential in model content rejects the whole response.
        preview_echo = _preview(p, src["item_id"], cfg)
        stub.enqueue_content(json.dumps([
            {"quote": "fishing", "code_id": code["id"], "rationale": secret},
        ]))
        with pytest.raises(providers.ProviderResponseError, match="credential"):
            ai.run_provider_suggestions(
                p, src["item_id"], cfg,
                consent_token=preview_echo["consent_token"])
        assert p.scalar("SELECT COUNT(*) FROM ai_runs") == 1
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_provider_idempotency_store_beyond_500_runs(proj, stub):
    src, code = _setup(proj)
    cfg = _config(stub)
    stub.enqueue_content(json.dumps([
        {"quote": "fishing", "code_id": code["id"]},
    ]))
    preview = _preview(proj, src["item_id"], cfg)
    first = ai.run_provider_suggestions(
        proj, src["item_id"], cfg, consent_token=preview["consent_token"],
        idempotency_key="run-key-1")
    second = ai.run_provider_suggestions(
        proj, src["item_id"], cfg, consent_token=preview["consent_token"],
        idempotency_key="run-key-1")
    assert len(stub.requests) == 1
    assert second["run"]["id"] == first["run"]["id"]
    assert [s["id"] for s in second["suggestions"]] == [
        s["id"] for s in first["suggestions"]]

    # Invalid token must not replay an existing idempotent result.
    with pytest.raises(PermissionError, match="consent token"):
        ai.run_provider_suggestions(
            proj, src["item_id"], cfg, consent_token="bogus",
            idempotency_key="run-key-1")

    # Same key with a different source/request is a conflict, not a replay.
    from qualix.services import privacy
    src2 = sources.add_text(proj, "Other", "I love fishing too.")
    privacy.create_consent(
        proj, participant_code="P02", purposes=["ai_processing"],
        source_ids=[src2["item_id"]])
    preview_b = _preview(proj, src2["item_id"], cfg)
    with pytest.raises(ConflictError, match="different request"):
        ai.run_provider_suggestions(
            proj, src2["item_id"], cfg,
            consent_token=preview_b["consent_token"],
            idempotency_key="run-key-1")

    # More than 500 unrelated runs must not evict the idempotency record.
    now = "2026-01-01T00:00:00Z"
    proj.executemany(
        """INSERT INTO ai_runs
           (id, provider, model, prompt_name, prompt_hash, params, source_id,
            source_hash, output, tokens_in, tokens_out, cost_usd, status,
            created_at)
           VALUES (?, 'fake', 'fake', 'coding', '', '{}', ?, '', '[]', 0, 0, 0,
                   'completed', ?)""",
        [(f"filler-{i}", src["item_id"], now) for i in range(505)])
    proj.commit()
    preview_again = _preview(proj, src["item_id"], cfg)
    replay = ai.run_provider_suggestions(
        proj, src["item_id"], cfg,
        consent_token=preview_again["consent_token"],
        idempotency_key="run-key-1")
    assert replay["run"]["id"] == first["run"]["id"]
    assert len(stub.requests) == 1
    assert proj.scalar("SELECT COUNT(*) FROM ai_runs WHERE id = ?",
                       (first["run"]["id"],)) == 1

    # A new key creates a second real run.
    preview2 = _preview(proj, src["item_id"], cfg)
    stub.enqueue_content("[]")
    third = ai.run_provider_suggestions(
        proj, src["item_id"], cfg,
        consent_token=preview2["consent_token"],
        idempotency_key="run-key-2")
    assert len(stub.requests) == 2
    assert third["run"]["id"] != first["run"]["id"]
    assert proj.self_check()["ok"] is True

    # Failed pending submissions release the idempotency key for a retry.
    timeout_cfg = _config(stub, timeout=0.1)
    preview3 = _preview(proj, src["item_id"], timeout_cfg)
    stub.enqueue_content("[]", delay=0.4)
    with pytest.raises(providers.ProviderTimeout):
        ai.run_provider_suggestions(
            proj, src["item_id"], timeout_cfg,
            consent_token=preview3["consent_token"],
            idempotency_key="run-key-3")
    preview4 = _preview(proj, src["item_id"], timeout_cfg)
    stub.enqueue_content("[]")
    ok = ai.run_provider_suggestions(
        proj, src["item_id"], timeout_cfg,
        consent_token=preview4["consent_token"],
        idempotency_key="run-key-3")
    assert ok["run"]["status"] == "completed"


def test_provider_cancellation_is_wired_through_retries(proj, stub):
    src, _ = _setup(proj)
    cfg = _config(stub)
    preview = _preview(proj, src["item_id"], cfg)
    event = threading.Event()
    event.set()
    with pytest.raises(providers.ProviderCancelled):
        ai.run_provider_suggestions(
            proj, src["item_id"], cfg,
            consent_token=preview["consent_token"], cancel_event=event)
    assert stub.requests == []
    assert proj.scalar("SELECT COUNT(*) FROM ai_runs") == 0

    # Cancellation raised during the first failed attempt prevents retries.
    cfg_retry = providers.ProviderConfig(
        kind="openai_compatible", base_url=stub.base_url, model="m",
        timeout=0.1, max_retries=1)
    cancel_event = threading.Event()
    calls = {"n": 0}

    class CancellingOpener:
        def __call__(self, req, timeout):
            calls["n"] += 1
            cancel_event.set()
            raise socket.timeout("simulated timeout")

    provider = providers.OpenAICompatibleProvider(
        cfg_retry, opener=CancellingOpener())
    with pytest.raises(providers.ProviderCancelled):
        provider.suggest({"source_text": "x", "codebook": [],
                          "cancel_event": cancel_event})
    assert calls["n"] == 1

    # Pre-cancelled adapter never makes a request.
    provider2 = providers.OpenAICompatibleProvider(cfg_retry)
    preset = threading.Event()
    preset.set()
    with pytest.raises(providers.ProviderCancelled):
        provider2.suggest({"source_text": "x", "codebook": [],
                           "cancel_event": preset})
    assert stub.requests == []


def test_provider_snapshot_race_and_source_recheck(proj, stub, monkeypatch):
    src, code = _setup(proj)
    cfg = _config(stub)
    stub.enqueue_content(json.dumps([
        {"quote": "fishing", "code_id": code["id"]},
    ]))
    preview = _preview(proj, src["item_id"], cfg)
    orig_reserve = ai._reserve_submission

    def racing_reserve(project, **kwargs):
        outcome = orig_reserve(project, **kwargs)
        # Mutate the source after consent claim but before provider context
        # construction.  The pre-send recheck must detect the drift and refuse
        # to send the stale snapshot to the provider.
        conn = __import__("sqlite3").connect(project.path)
        try:
            conn.execute("UPDATE sources SET plain_text = ? WHERE item_id = ?",
                         ("changed text", src["item_id"]))
            conn.commit()
        finally:
            conn.close()
        return outcome

    monkeypatch.setattr(ai, "_reserve_submission", racing_reserve)
    with pytest.raises(ConflictError, match="source text changed"):
        ai.run_provider_suggestions(
            proj, src["item_id"], cfg,
            consent_token=preview["consent_token"])
    assert stub.requests == []
    assert proj.scalar("SELECT COUNT(*) FROM ai_runs") == 0
    assert proj.scalar("SELECT COUNT(*) FROM ai_suggestions") == 0
    assert proj.self_check()["ok"] is True


def test_provider_grounding_ignore_trigger_rolls_back_run(proj, stub):
    src, code = _setup(proj)
    cfg = _config(stub)
    preview = _preview(proj, src["item_id"], cfg)
    proj.execute(
        "CREATE TRIGGER ignore_grounding BEFORE INSERT ON ai_grounding_checks "
        "BEGIN SELECT RAISE(IGNORE); END")
    proj.commit()
    stub.enqueue_content(json.dumps([
        {"quote": "fishing", "code_id": code["id"]},
    ]))
    with pytest.raises(ConflictError, match="grounding"):
        ai.run_provider_suggestions(
            proj, src["item_id"], cfg,
            consent_token=preview["consent_token"])
    assert proj.scalar("SELECT COUNT(*) FROM ai_runs") == 0
    assert proj.scalar("SELECT COUNT(*) FROM ai_suggestions") == 0
    assert proj.scalar("SELECT COUNT(*) FROM ai_grounding_checks") == 0
    proj.execute("DROP TRIGGER ignore_grounding")
    proj.commit()
    assert proj.self_check()["ok"] is True
    assert audit.verify_chain(proj)["ok"] is True


def test_provider_api_endpoints_errors_cancel_and_openapi(tmp_path, stub):
    path = tmp_path / "provider-web.qlx"
    p = Project.create(path, "Provider Web")
    src = sources.add_text(p, "Doc", "I love fishing.")
    from qualix.services import privacy
    privacy.create_consent(
        p, participant_code="P01", purposes=["ai_processing"],
        source_ids=[src["item_id"]])
    code = coding.create_code(p, "Fishing")
    p.close()
    client = TestClient(create_app(path))
    settings = client.get("/api/v1/ai/settings").json()
    assert settings["enabled"] is False
    assert "pending_consents" in settings
    assert "consent_token" not in json.dumps(settings)
    assert client.post("/api/v1/ai/settings",
                       json={"enabled": "yes"}).status_code == 400
    assert client.post("/api/v1/ai/settings",
                       json={"enabled": True, "extra": 1}).status_code == 400
    r = client.post("/api/v1/ai/settings", json={"enabled": True})
    assert r.status_code == 200 and r.json()["enabled"] is True

    provider = _config(stub)
    r = client.post("/api/v1/ai/providers/preview", json={
        "source_id": src["item_id"], "provider": provider,
        "prompt_template": "Find codes", "params": {"language": "en"},
    })
    assert r.status_code == 200, r.text
    preview = r.json()
    token = preview["consent_token"]
    assert "fishing" in preview["data_scope"]["source_preview"]
    assert preview["data_scope"]["source_text"] == "I love fishing."
    assert preview["request_preview"]["messages"]
    assert stub.requests == []
    project_api = client.get("/api/v1/project").text
    assert token not in project_api
    assert '"consents"' not in project_api and '"idempotency"' not in project_api
    summary_api = client.get("/api/v1/reports/summary").text
    assert token not in summary_api

    r = client.post("/api/v1/ai/providers/run", json={
        "source_id": src["item_id"], "provider": provider,
        "prompt_template": "Find codes", "params": {"language": "en"},
    })
    assert r.status_code == 409 and "consent" in r.json()["error"]
    assert stub.requests == []
    r = client.post("/api/v1/ai/providers/run", json={
        "source_id": src["item_id"], "provider": provider,
        "consent_token": token, "idempotency_key": "",
    })
    assert r.status_code == 400
    r = client.post("/api/v1/ai/providers/run", json={
        "source_id": src["item_id"], "provider": provider,
        "consent_token": token, "request_id": "",
    })
    assert r.status_code == 400
    r = client.post("/api/v1/ai/providers/run", json={
        "source_id": src["item_id"],
        "provider": dict(provider, kind=False),
        "consent_token": token,
    })
    assert r.status_code == 400

    stub.enqueue_content(json.dumps([
        {"quote": "fishing", "code_name": "Fishing", "confidence": 0.7},
    ]))
    r = client.post("/api/v1/ai/providers/run", json={
        "source_id": src["item_id"], "provider": provider,
        "prompt_template": "Find codes", "params": {"language": "en"},
        "consent_token": token, "idempotency_key": "api-key-1",
        "request_id": "req-1",
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["run"]["provider"] == "openai_compatible"
    assert body["suggestions"][0]["grounded"] == 1
    assert len(stub.requests) == 1
    assert body["run"]["id"] == client.post("/api/v1/ai/providers/run", json={
        "source_id": src["item_id"], "provider": provider,
        "prompt_template": "Find codes", "params": {"language": "en"},
        "consent_token": token, "idempotency_key": "api-key-1",
    }).json()["run"]["id"]
    assert len(stub.requests) == 1

    # Upstream provider errors are mapped to JSON statuses, never 500 text.
    timeout_cfg = _config(stub, timeout=0.1)
    r = client.post("/api/v1/ai/providers/preview", json={
        "source_id": src["item_id"], "provider": timeout_cfg})
    token_t = r.json()["consent_token"]
    stub.enqueue_content("[]", delay=0.4)
    r = client.post("/api/v1/ai/providers/run", json={
        "source_id": src["item_id"], "provider": timeout_cfg,
        "consent_token": token_t})
    assert r.status_code == 504 and r.headers["content-type"].startswith("application/json")
    assert "timed out" in r.json()["error"]

    r = client.post("/api/v1/ai/providers/preview", json={
        "source_id": src["item_id"], "provider": provider})
    token_bad = r.json()["consent_token"]
    stub.enqueue_content("not json")
    r = client.post("/api/v1/ai/providers/run", json={
        "source_id": src["item_id"], "provider": provider,
        "consent_token": token_bad})
    assert r.status_code == 502 and "JSON" in r.json()["error"]

    # Cancel endpoint rejects unknown request ids; active cancellation stops
    # before persistence (the stub delay is short).
    r = client.post("/api/v1/ai/providers/cancel", json={"request_id": "missing"})
    assert r.status_code == 404 and r.json()["cancelled"] is False
    r = client.post("/api/v1/ai/providers/preview", json={
        "source_id": src["item_id"], "provider": provider})
    token_cancel = r.json()["consent_token"]
    stub.enqueue_content("[]", delay=0.5)
    results = {}

    def run_in_thread():
        c = TestClient(create_app(path))
        results["r"] = c.post("/api/v1/ai/providers/run", json={
            "source_id": src["item_id"], "provider": provider,
            "consent_token": token_cancel, "request_id": "cancel-me"})

    thread = threading.Thread(target=run_in_thread)
    thread.start()
    time.sleep(0.15)
    r = client.post("/api/v1/ai/providers/cancel",
                    json={"request_id": "cancel-me"})
    assert r.status_code == 200 and r.json()["cancelled"] is True
    thread.join(timeout=5)
    assert results["r"].status_code == 409
    assert "cancel" in results["r"].json()["error"].lower()

    # Unknown request fields/types are rejected.
    for path_name in ("/api/v1/ai/providers/preview",):
        r = client.post(path_name, json={
            "source_id": src["item_id"], "provider": provider, "extra": 1})
        assert r.status_code == 400
        r = client.post(path_name, json={
            "source_id": src["item_id"], "provider": "not-an-object"})
        assert r.status_code == 400
        r = client.post(path_name, json={
            "source_id": src["item_id"],
            "provider": {"kind": "openai_compatible",
                         "base_url": "http://example.com/v1", "model": "m"}})
        assert r.status_code == 400

    spec = client.get("/api/v1/openapi.json").json()
    for path_name, required in (
        ("/api/v1/ai/providers/preview", ["source_id"]),
        ("/api/v1/ai/providers/run", ["source_id", "consent_token"]),
        ("/api/v1/ai/settings", ["enabled"]),
        ("/api/v1/ai/providers/cancel", ["request_id"]),
    ):
        op = spec["paths"][path_name]["post"]
        rb = op["requestBody"]
        assert rb["required"] is True
        assert rb["content"]["application/json"]["schema"]["required"] == required
    assert "/api/v1/ai/providers/cancel" in spec["paths"]

    p = Project.open(path)
    try:
        assert p.self_check()["ok"] is True
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 0
    finally:
        p.close()


def test_provider_env_key_resolution_and_cancel_preset(monkeypatch, stub):
    monkeypatch.setenv("QUALIX_AI_TEST_KEY", "env-secret-key")
    cfg2 = providers.parse_provider_config({
        "kind": "openai_compatible", "base_url": stub.base_url, "model": "m",
        "api_key_env": "QUALIX_AI_TEST_KEY",
    })
    assert cfg2.api_key == "env-secret-key"
    assert cfg2.credential_source == "env:QUALIX_AI_TEST_KEY"
    assert "env-secret-key" not in json.dumps(cfg2.safe_dict())
    assert "env-secret-key" not in repr(cfg2)
    # Provider kind default/aliases still validate.
    assert providers.parse_provider_config(
        {"kind": "ollama", "model": "llama3"},
        use_env=False).base_url == "http://127.0.0.1:11434/v1"
    assert providers.parse_provider_config(
        {"kind": "n1s", "model": "deepseek"}, use_env=False).base_url == \
        "https://api.n1s.ai/v1"

def test_idempotency_record_after_undo_creates_fresh_run(proj, stub):
    src, code = _setup(proj)
    cfg = _config(stub)
    stub.enqueue_content(json.dumps([{"quote": "fishing", "code_id": code["id"]}]))
    preview = _preview(proj, src["item_id"], cfg)
    first = ai.run_provider_suggestions(
        proj, src["item_id"], cfg, consent_token=preview["consent_token"],
        idempotency_key="undo-key")
    audit.undo_last(proj)  # undo the ai.run command
    assert proj.query_one("SELECT 1 FROM ai_runs WHERE id = ?",
                          (first["run"]["id"],)) is None
    preview2 = _preview(proj, src["item_id"], cfg)
    stub.enqueue_content(json.dumps([{"quote": "fishing", "code_id": code["id"]}]))
    second = ai.run_provider_suggestions(
        proj, src["item_id"], cfg, consent_token=preview2["consent_token"],
        idempotency_key="undo-key")
    assert second["run"]["id"] != first["run"]["id"]
    assert len(stub.requests) == 2
    assert proj.scalar("SELECT COUNT(*) FROM ai_runs") == 1
    assert proj.scalar("SELECT COUNT(*) FROM ai_suggestions") == 1
    assert proj.self_check()["ok"] is True
    assert audit.verify_chain(proj)["ok"] is True

