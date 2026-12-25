"""AI provider adapters with explicit local/network and consent boundaries.

Providers only *suggest* codings; this module never writes project business
tables.  The service layer grounds quotes and stores suggestions until a human
confirms them.  API keys are resolved at call time from a caller-supplied value
or an environment variable and are never included in safe config snapshots.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any


class ProviderError(Exception):
    """Base class for provider transport/availability errors."""


class ProviderTimeout(ProviderError):
    """The provider did not answer within the configured timeout."""


class ProviderCancelled(ProviderError):
    """The caller cancelled the provider request."""


class ProviderResponseError(ProviderError):
    """The provider returned malformed or invalid structured output."""


_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_SENSITIVE_PARAM_PARTS = (
    "api_key", "apikey", "secret", "password", "authorization", "bearer",
)
_SENSITIVE_PARAM_KEYS = {
    "token", "access_token", "auth_token", "refresh_token", "id_token",
    "bearer_token",
}


def _finite_float(value: Any, name: str, *, minimum: float | None = None,
                  maximum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        out = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(out):
        raise ValueError(f"{name} must be a finite number")
    if minimum is not None and out < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and out > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return out


def _strict_int(value: Any, name: str, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return int(value)


def is_local_base_url(base_url: str) -> bool:
    parsed = urllib.parse.urlparse(base_url)
    host = (parsed.hostname or "").strip().lower()
    if host in _LOCAL_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class ProviderConfig:
    kind: str = "fake"
    base_url: str = ""
    model: str = ""
    api_key: str | None = field(default=None, repr=False)
    api_key_env: str | None = None
    timeout: float = 30.0
    max_tokens: int = 512
    temperature: float = 0.0
    cost_per_1k_in: float = 0.0
    cost_per_1k_out: float = 0.0
    max_retries: int = 0
    credential_source: str = "none"

    @property
    def is_local(self) -> bool:
        return self.kind == "fake" or is_local_base_url(self.base_url)

    def endpoint(self) -> str:
        base = self.base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return base + "/chat/completions"

    def safe_dict(self) -> dict[str, Any]:
        """Config safe for runs/audit/preview (never contains the API key)."""
        return {
            "kind": self.kind,
            "base_url": self.base_url,
            "model": self.model,
            "credential_env": self.api_key_env,
            "timeout": self.timeout,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "cost_per_1k_in": self.cost_per_1k_in,
            "cost_per_1k_out": self.cost_per_1k_out,
            "max_retries": self.max_retries,
            "local": self.is_local,
        }

    def destination_fingerprint(self) -> str:
        raw = json.dumps(self.safe_dict(), ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def parse_provider_config(raw: dict[str, Any] | None, *,
                          use_env: bool = True) -> ProviderConfig:
    """Validate a provider config dict and resolve an API key if available."""
    if raw is None:
        raw = {"kind": "fake"}
    if not isinstance(raw, dict):
        raise ValueError("provider config must be an object")
    allowed_keys = {
        "kind", "provider", "base_url", "model", "api_key", "api_key_env",
        "timeout", "max_tokens", "temperature", "cost_per_1k_in",
        "cost_per_1k_out", "max_retries",
    }
    unknown = sorted(set(raw.keys()) - allowed_keys)
    if unknown:
        raise ValueError(f"unknown provider config field(s): {', '.join(unknown)}")
    for key, value in raw.items():
        if value is None:
            raise ValueError(f"provider {key} must not be null")
    raw_kind = raw.get("kind", raw.get("provider"))
    if raw_kind is None:
        kind_raw = "openai_compatible"
    elif not isinstance(raw_kind, str) or not raw_kind.strip():
        raise ValueError("provider kind must be a non-empty string")
    else:
        kind_raw = raw_kind.strip().lower()
    kind = kind_raw
    if kind in ("fake", "offline"):
        return ProviderConfig(kind="fake")
    if kind in ("n1s", "n1s.ai"):
        kind = "openai_compatible"
        default_base = "https://api.n1s.ai/v1"
        default_key_env = "N1S_API_KEY"
        default_model_env = "N1S_MODEL"
    elif kind in ("openai", "openai_compatible", "openai-compatible"):
        kind = "openai_compatible"
        default_base = ""
        default_key_env = "OPENAI_API_KEY"
        default_model_env = "QUALIX_AI_MODEL"
    elif kind == "ollama":
        kind = "openai_compatible"
        default_base = "http://127.0.0.1:11434/v1"
        default_key_env = ""
        default_model_env = "QUALIX_AI_MODEL"
    else:
        raise ValueError(f"unsupported provider kind: {kind}")

    if "base_url" in raw:
        base_url = raw["base_url"]
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("provider base_url must be a non-empty string")
    else:
        base_url = None
        if use_env:
            base_url = (os.environ.get("QUALIX_AI_BASE_URL")
                        or (os.environ.get("OPENAI_BASE_URL")
                            if default_base == "" else default_base))
        if base_url is None:
            base_url = default_base
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("provider base_url is required")
    base_url = base_url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("provider base_url must be an http(s) URL")
    if parsed.username or parsed.password:
        raise ValueError("provider base_url must not contain embedded credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("provider base_url must not contain query string or fragment")
    if parsed.scheme == "http" and not is_local_base_url(base_url):
        raise ValueError(
            "provider base_url must use HTTPS unless it targets localhost/loopback")

    if "model" in raw:
        model = raw["model"]
        if not isinstance(model, str) or not model.strip():
            raise ValueError("provider model must be a non-empty string")
    else:
        model = None
        if use_env:
            model = (os.environ.get("QUALIX_AI_MODEL")
                     or (os.environ.get(default_model_env) if default_model_env else None))
        if not isinstance(model, str) or not model.strip():
            raise ValueError("provider model is required")
    model = model.strip()

    if "api_key_env" in raw:
        key_env = raw["api_key_env"]
        if not isinstance(key_env, str) or not key_env.strip():
            raise ValueError("provider api_key_env must be a non-empty string")
    else:
        key_env = default_key_env or None
    if key_env is not None and (not isinstance(key_env, str) or not key_env.strip()):
        raise ValueError("provider api_key_env must be a non-empty string")
    if key_env is not None:
        key_env = key_env.strip()
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key_env):
            raise ValueError("provider api_key_env has an invalid environment variable name")
        if not (key_env in {"OPENAI_API_KEY", "N1S_API_KEY"}
                or key_env.startswith("QUALIX_AI_")):
            raise ValueError(
                "provider api_key_env must be OPENAI_API_KEY, N1S_API_KEY, "
                "or QUALIX_AI_* to prevent reading unrelated secrets")
    api_key = raw.get("api_key")
    if "api_key" in raw and (not isinstance(api_key, str) or not api_key.strip()):
        raise ValueError("provider api_key must be a non-empty string")
    credential_source = "inline" if api_key else "none"
    if api_key is None and use_env and key_env:
        api_key = os.environ.get(key_env) or None
        if api_key:
            credential_source = f"env:{key_env}"

    timeout = _finite_float(raw.get("timeout", 30.0), "timeout",
                            minimum=0.05, maximum=600.0)
    max_tokens = _strict_int(raw.get("max_tokens", 512), "max_tokens",
                             minimum=1, maximum=32768)
    temperature = _finite_float(raw.get("temperature", 0.0), "temperature",
                                minimum=0.0, maximum=2.0)
    cost_in = _finite_float(raw.get("cost_per_1k_in", 0.0),
                            "cost_per_1k_in", minimum=0.0, maximum=1_000_000.0)
    cost_out = _finite_float(raw.get("cost_per_1k_out", 0.0),
                             "cost_per_1k_out", minimum=0.0, maximum=1_000_000.0)
    max_retries = _strict_int(raw.get("max_retries", 0), "max_retries",
                              minimum=0, maximum=3)
    return ProviderConfig(
        kind=kind, base_url=base_url, model=model, api_key=api_key,
        api_key_env=key_env, timeout=timeout, max_tokens=max_tokens,
        temperature=temperature, cost_per_1k_in=cost_in,
        cost_per_1k_out=cost_out, max_retries=max_retries,
        credential_source=credential_source,
    )


def sanitize_params(params: dict[str, Any] | None) -> dict[str, Any]:
    """Return JSON-safe params, rejecting credential-looking keys."""
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise ValueError("params must be an object")

    def _sensitive_key(key: str) -> bool:
        low = key.lower()
        norm = re.sub(r"[^a-z0-9]", "", low)
        if (norm in {"token", "tokens"} or norm.endswith("token")
                or norm.startswith("token")
                or any(part in norm for part in (
                    "apikey", "secret", "password", "authorization", "bearer",
                    "credential"))):
            return True
        return False

    def walk(value: Any, path: str = "params") -> Any:
        if isinstance(value, dict):
            out = {}
            for key, item in value.items():
                key_str = str(key)
                if key_str.lower().startswith("_qualix_"):
                    raise ValueError(
                        f"reserved parameter key is not allowed in "
                        f"{path}.{key_str}")
                if _sensitive_key(key_str):
                    raise ValueError(
                        f"sensitive value is not allowed in {path}.{key_str}; "
                        "pass API keys via provider.api_key/api_key_env")
                out[key_str] = walk(item, f"{path}.{key_str}")
            return out
        if isinstance(value, (list, tuple)):
            return [walk(item, f"{path}[{i}]") for i, item in enumerate(value)]
        if isinstance(value, (str, int, float, bool)) or value is None:
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError(f"{path} must be finite")
            return value
        raise ValueError(f"unsupported value in {path}")

    return walk(params)


def _default_instructions() -> str:
    return (
        "You are assisting with qualitative coding. Identify evidence for "
        "codes from the provided codebook. Return ONLY a JSON array of "
        "objects with keys: quote (an exact verbatim substring of the source "
        "text), code_id (one of the provided code ids) or code_name, "
        "rationale (short), confidence (number from 0 to 1). Do not invent "
        "quotes or codes. If nothing matches, return []."
    )


def build_messages(context: dict[str, Any]) -> tuple[list[dict[str, str]], str]:
    """Build deterministic chat messages + prompt hash for the provider."""
    source_text = str(context.get("source_text") or "")
    codebook = context.get("codebook") or []
    prompt_name = str(context.get("prompt_name") or "coding")
    template = str(context.get("prompt_template") or "").strip()
    system = _default_instructions()
    if template:
        system = system + "\n\nAdditional project instructions:\n" + template
    payload = {
        "task": prompt_name,
        "source_text": source_text,
        "codebook": codebook,
        "params": context.get("params") or {},
    }
    user = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    prompt_hash = hashlib.sha256(
        (system + "\n\n" + user).encode("utf-8")).hexdigest()
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ], prompt_hash


def _extract_suggestions(content: str, *, limit: int = 200) -> list[dict[str, Any]]:
    text = (content or "").strip()
    if not text:
        raise ProviderResponseError("provider returned empty content")

    def _reject_constant(value: str) -> None:
        raise ProviderResponseError(f"non-finite JSON constant: {value}")

    try:
        parsed = json.loads(text, parse_constant=_reject_constant)
    except ProviderResponseError:
        raise
    except ValueError as exc:
        raise ProviderResponseError("provider returned invalid JSON") from exc
    if isinstance(parsed, dict) and isinstance(parsed.get("suggestions"), list):
        parsed = parsed["suggestions"]
    if not isinstance(parsed, list):
        raise ProviderResponseError("provider output must be a JSON array")
    if len(parsed) > limit:
        raise ProviderResponseError(
            f"provider returned too many suggestions (> {limit})")
    cleaned: list[dict[str, Any]] = []
    for idx, item in enumerate(parsed):
        if not isinstance(item, dict):
            raise ProviderResponseError(
                f"provider suggestion #{idx} must be an object")
        quote = item.get("quote")
        if not isinstance(quote, str):
            raise ProviderResponseError(
                f"provider suggestion #{idx} quote must be a string")
        for key in ("code_id", "code_name", "rationale"):
            value = item.get(key)
            if value is not None and not isinstance(value, str):
                raise ProviderResponseError(
                    f"provider suggestion #{idx} {key} must be a string")
        confidence = None
        if "confidence" in item:
            raw_conf = item["confidence"]
            if (raw_conf is None or isinstance(raw_conf, bool)
                    or not isinstance(raw_conf, (int, float))):
                raise ProviderResponseError(
                    f"provider suggestion #{idx} confidence must be a number")
            try:
                confidence = float(raw_conf)
            except (OverflowError, ValueError) as exc:
                raise ProviderResponseError(
                    f"provider suggestion #{idx} confidence must be finite") from exc
            if not math.isfinite(confidence) or not 0 <= confidence <= 1:
                raise ProviderResponseError(
                    f"provider suggestion #{idx} confidence must be 0..1")
        entry: dict[str, Any] = {
            "quote": quote,
            "rationale": item.get("rationale") or "",
        }
        if item.get("code_id") is not None:
            entry["code_id"] = item.get("code_id")
        if item.get("code_name") is not None:
            entry["code_name"] = item.get("code_name")
        if confidence is not None:
            entry["confidence"] = confidence
        cleaned.append(entry)
    return cleaned


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so credentials/data never follow an unapproved hop."""

    def _refuse(self, req, fp, code, msg, headers):
        try:
            fp.close()
        except Exception:
            pass
        raise ProviderError(f"provider redirects are not allowed ({code})")

    http_error_301 = _refuse
    http_error_302 = _refuse
    http_error_303 = _refuse
    http_error_307 = _refuse
    http_error_308 = _refuse


class OpenAICompatibleProvider:
    """Minimal OpenAI-compatible ``/chat/completions`` adapter (stdlib only)."""

    def __init__(self, config: ProviderConfig, *,
                 opener: Any | None = None):
        if config.kind != "openai_compatible":
            raise ValueError("OpenAICompatibleProvider requires an openai_compatible config")
        self.config = config
        self.name = config.kind
        self.model = config.model
        self._opener = opener or urllib.request.build_opener(_NoRedirectHandler()).open
        self.last_usage: dict[str, int] = {}
        self.last_cost_usd: float = 0.0
        self.last_prompt_hash: str | None = None
        self.last_raw_content: str | None = None

    def _request(self, messages: list[dict[str, str]],
                 cancel_event: Any | None = None,
                 guard: Any | None = None) -> dict[str, Any]:
        cfg = self.config
        body = json.dumps({
            "model": cfg.model,
            "messages": messages,
            "temperature": cfg.temperature,
            "max_tokens": cfg.max_tokens,
            "stream": False,
        }, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "qualix/0.1 (local QDA)",
        }
        if cfg.api_key:
            headers["Authorization"] = f"Bearer {cfg.api_key}"
        req = urllib.request.Request(cfg.endpoint(), data=body,
                                     headers=headers, method="POST")
        last_exc: Exception | None = None

        def _check_cancel() -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise ProviderCancelled("provider request was cancelled")

        for attempt in range(cfg.max_retries + 1):
            if guard is not None:
                # Re-validate source existence, hash and participant consent
                # immediately before every transport attempt (including retries).
                guard()
            _check_cancel()
            try:
                with self._opener(req, timeout=cfg.timeout) as resp:
                    _check_cancel()
                    raw = resp.read(8 * 1024 * 1024 + 1)
                    if len(raw) > 8 * 1024 * 1024:
                        raise ProviderResponseError("provider response too large")
                    try:
                        data = json.loads(raw.decode("utf-8", "replace"))
                    except ValueError as exc:
                        raise ProviderResponseError(
                            "provider returned invalid JSON envelope") from exc
                    if not isinstance(data, dict):
                        raise ProviderResponseError(
                            "provider response must be a JSON object")
                    return data
            except urllib.error.HTTPError as exc:
                try:
                    exc.read(2048)
                except Exception:
                    pass
                if exc.code in (429, 500, 502, 503, 504) and attempt < cfg.max_retries:
                    _check_cancel()
                    last_exc = exc
                    continue
                raise ProviderError(f"provider HTTP error {exc.code}") from exc
            except (socket.timeout, TimeoutError) as exc:
                _check_cancel()
                if attempt < cfg.max_retries:
                    last_exc = exc
                    continue
                raise ProviderTimeout("provider request timed out") from exc
            except urllib.error.URLError as exc:
                reason = getattr(exc, "reason", None)
                _check_cancel()
                if isinstance(reason, (socket.timeout, TimeoutError)):
                    if attempt < cfg.max_retries:
                        last_exc = exc
                        continue
                    raise ProviderTimeout("provider request timed out") from exc
                if attempt < cfg.max_retries:
                    last_exc = exc
                    continue
                raise ProviderError(f"provider network error: {reason}") from exc
            except ProviderError:
                raise
        raise ProviderError(f"provider request failed: {last_exc}")

    def suggest(self, context: dict[str, Any]) -> list[dict[str, Any]]:
        cancel_event = context.get("cancel_event")
        if cancel_event is not None and cancel_event.is_set():
            raise ProviderCancelled("provider request was cancelled")
        messages, prompt_hash = build_messages(context)
        self.last_prompt_hash = prompt_hash
        data = self._request(messages, cancel_event,
                             guard=context.get("before_request"))
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProviderResponseError("provider response missing choices")
        first = choices[0]
        message = first.get("message") if isinstance(first, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise ProviderResponseError("provider response missing message content")
        if cancel_event is not None and cancel_event.is_set():
            raise ProviderCancelled("provider request was cancelled")
        self.last_raw_content = content
        if self.config.api_key and self.config.api_key in content:
            raise ProviderResponseError(
                "provider response echoed credential material; response rejected")
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        tokens_in = usage.get("prompt_tokens") or usage.get("input_tokens") or 0
        tokens_out = usage.get("completion_tokens") or usage.get("output_tokens") or 0
        try:
            tokens_in = max(0, int(tokens_in))
            tokens_out = max(0, int(tokens_out))
        except (TypeError, ValueError):
            tokens_in = tokens_out = 0
        if tokens_in > 10_000_000 or tokens_out > 10_000_000:
            raise ProviderResponseError("provider usage exceeds supported bounds")
        self.last_usage = {
            "prompt_tokens": tokens_in,
            "completion_tokens": tokens_out,
        }
        cfg = self.config
        cost = (tokens_in / 1000.0 * cfg.cost_per_1k_in
                + tokens_out / 1000.0 * cfg.cost_per_1k_out)
        if not math.isfinite(cost):
            raise ProviderResponseError("provider cost calculation is not finite")
        self.last_cost_usd = cost
        return _extract_suggestions(content)

    def complete_chat(self, messages: list[dict[str, str]], *,
                      cancel_event: Any | None = None,
                      guard: Any | None = None) -> dict[str, Any]:
        """Generic language-model chat completion (plain text, no coding writes)."""
        clean_messages: list[dict[str, str]] = []
        for msg in messages:
            if (not isinstance(msg, dict)
                    or msg.get("role") not in ("system", "user", "assistant")
                    or not isinstance(msg.get("content"), str)):
                raise ValueError("chat messages must have role and content")
            clean_messages.append(
                {"role": msg["role"], "content": msg["content"]})
        if not clean_messages:
            raise ValueError("at least one chat message is required")
        if cancel_event is not None and cancel_event.is_set():
            raise ProviderCancelled("provider request was cancelled")
        data = self._request(clean_messages, cancel_event, guard=guard)
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProviderResponseError("provider response missing choices")
        first = choices[0]
        message = first.get("message") if isinstance(first, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise ProviderResponseError("provider response missing message content")
        if len(content) > 200_000:
            raise ProviderResponseError("provider response too large")
        if cancel_event is not None and cancel_event.is_set():
            raise ProviderCancelled("provider request was cancelled")
        if self.config.api_key and self.config.api_key in content:
            raise ProviderResponseError(
                "provider response echoed credential material; response rejected")
        self.last_raw_content = content
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        tokens_in = usage.get("prompt_tokens") or usage.get("input_tokens") or 0
        tokens_out = usage.get("completion_tokens") or usage.get("output_tokens") or 0
        try:
            tokens_in = max(0, int(tokens_in))
            tokens_out = max(0, int(tokens_out))
        except (TypeError, ValueError):
            tokens_in = tokens_out = 0
        if tokens_in > 10_000_000 or tokens_out > 10_000_000:
            raise ProviderResponseError("provider usage exceeds supported bounds")
        cfg = self.config
        cost = (tokens_in / 1000.0 * cfg.cost_per_1k_in
                + tokens_out / 1000.0 * cfg.cost_per_1k_out)
        if not math.isfinite(cost):
            raise ProviderResponseError("provider cost calculation is not finite")
        self.last_usage = {
            "prompt_tokens": tokens_in, "completion_tokens": tokens_out}
        self.last_cost_usd = cost
        return {
            "content": content,
            "model": cfg.model,
            "provider": cfg.kind,
            "usage": dict(self.last_usage),
            "cost_usd": cost,
            "destination": cfg.destination_fingerprint(),
        }
