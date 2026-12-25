"""Starlette web UI + JSON API for a qualix project."""

from __future__ import annotations

import json
import re
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from ..constants import ItemType
from ..db import SCHEMA_VERSION, ConflictError, Project, utcnow
from ..services import (
    ai as ai_svc,
    ai_autonomy as autonomy_svc,
    ai_eval as ai_eval_svc,
    ai_identity as identity_svc,
    annotations as annotations_svc,
    audit as audit_svc,
    audit_export as audit_export_svc,
    cases as cases_svc,
    codebook as codebook_svc,
    codebook_io as codebook_io_svc,
    coding as coding_svc,
    datasets as datasets_svc,
    exports as exports_svc,
    framework as framework_svc,
    items as items_svc,
    logbook as logbook_svc,
    matrices as matrices_svc,
    mcp as mcp_svc,
    preferences as preferences_svc,
    privacy as privacy_svc,
    privacy_guard as privacy_guard_svc,
    providers as providers_svc,
    memos as memos_svc,
    queries as queries_svc,
    qql as qql_svc,
    saved_queries as saved_queries_svc,
    query_results as query_results_svc,
    ai_prompts as prompts_svc,
    ai_chat as chat_svc,
    relations as relations_svc,
    reports as reports_svc,
    search as search_svc,
    sets as sets_svc,
    share as share_svc,
    sources as sources_svc,
    users as users_svc,
    visualization as viz_svc,
    scope as scope_svc,
)

STATIC_DIR = Path(__file__).with_name("static")
NEXT_DIR = Path(__file__).with_name("static_next")


def _str_field(data: dict[str, Any], key: str, default: str = "") -> str:
    if key not in data:
        return default
    value = data[key]
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    return value


def _opt_str_field(data: dict[str, Any], key: str) -> str | None:
    if key not in data:
        return None
    value = data[key]
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    return value or None


def _as_bool(value: Any, default: bool = False) -> bool:
    """Strict-ish JSON/query boolean parsing (``"false"`` is False)."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off", ""}:
        return False
    return default


class WebApp:
    def __init__(self, project_path: str | Path):
        self.project_path = Path(project_path)

    def project(self, *, readonly: bool = False) -> Project:
        if not readonly:
            return Project.open(self.project_path)
        try:
            return Project.open(self.project_path, readonly=True)
        except ValueError as exc:
            if ("needs migration" not in str(exc)
                    and "older v5 build" not in str(exc)):
                raise
            # Perform the one-time migration, then serve reads read-only.
            migration = Project.open(self.project_path)
            migration.close()
            return Project.open(self.project_path, readonly=True)

    # -- helpers --------------------------------------------------------
    @staticmethod
    def ok(data: Any, status: int = 200) -> JSONResponse:
        return JSONResponse(data, status_code=status)

    @staticmethod
    async def body(request: Request) -> dict[str, Any]:
        raw = await request.body()
        if not raw or not raw.strip():
            raise ValueError("request body must be a JSON object")
        try:
            data = json.loads(
                raw, parse_constant=lambda c: (_ for _ in ()).throw(
                    ValueError(f"invalid JSON constant: {c}")))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError(f"invalid JSON body: {exc}") from None
        if not isinstance(data, dict):
            raise ValueError("request body must be a JSON object")
        return data

    @staticmethod
    def fail(message: str, status: int = 400) -> JSONResponse:
        return JSONResponse({"error": message}, status_code=status)


# -- page -----------------------------------------------------------------

async def index(request: Request) -> Response:
    return FileResponse(STATIC_DIR / "index.html")


@contextmanager
def _read_snapshot(proj: Project):
    """Keep payload and privacy_revision reads on one SQLite snapshot."""
    own_tx = not proj.conn.in_transaction
    if own_tx:
        proj.conn.execute("BEGIN DEFERRED")
    try:
        yield proj
    finally:
        if own_tx and proj.conn.in_transaction:
            try:
                proj.conn.rollback()
            except Exception:
                pass


def _wrap(fn):
    """Open a project for the duration of a request, turn errors into JSON.

    Each request runs inside one database transaction: any exception rolls the
    whole request back, and a successful response commits it atomically.
    """
    async def handler(request: Request) -> Response:
        app: WebApp = request.app.state.qualix
        proj = None
        try:
            is_read = request.method in ("GET", "HEAD", "OPTIONS")
            proj = app.project(readonly=is_read)
            if is_read:
                result = await fn(proj, request, app)
                if isinstance(result, Response):
                    return result
                return WebApp.ok(result)
            # Finalize any committed-withdrawal cutoff outside the request
            # transaction so a 409 rollback cannot leave it pending forever.
            logbook_svc.finalize_privacy_cutoff(proj)
            with proj.transaction():
                result = await fn(proj, request, app)
                if isinstance(result, Response):
                    return result
                return WebApp.ok(result)
        except KeyError as e:
            return WebApp.fail(str(e), 404)
        except (ConflictError, PermissionError) as e:
            return WebApp.fail(str(e), 409)
        except providers_svc.ProviderCancelled as e:
            return WebApp.fail(str(e), 409)
        except providers_svc.ProviderTimeout as e:
            return WebApp.fail(str(e), 504)
        except providers_svc.ProviderResponseError as e:
            return WebApp.fail(str(e), 502)
        except providers_svc.ProviderError as e:
            return WebApp.fail(str(e), 502)
        except qql_svc.QQLError as e:
            return JSONResponse(e.to_dict(), status_code=400)
        except ValueError as e:
            return WebApp.fail(str(e), 400)
        finally:
            if proj is not None:
                try:
                    proj.close()
                except Exception:
                    pass
    return handler


_AUDIT_FILTER_PARAMS = (
    "type", "types", "user_id", "item_id", "since", "until", "search",
    "order",
)


def _audit_query_args(request: Request, *, paging: bool,
                      extra_allowed: set[str] | None = None
                      ) -> tuple[dict[str, Any], int, int]:
    allowed = set(_AUDIT_FILTER_PARAMS)
    if paging:
        allowed |= {"limit", "offset"}
    allowed |= set(extra_allowed or ())
    unknown = sorted(set(request.query_params.keys()) - allowed)
    if unknown:
        raise ValueError(
            f"unknown query parameter(s): {', '.join(unknown)}")

    def single(name: str) -> str | None:
        values = request.query_params.getlist(name)
        if len(values) > 1:
            raise ValueError(f"{name} must be supplied at most once")
        if not values:
            return None
        if not values[0].strip():
            raise ValueError(f"{name} must not be empty")
        return values[0].strip()

    raw = {name: single(name) for name in _AUDIT_FILTER_PARAMS}
    event_types: list[str] = []
    if raw["type"] is not None:
        event_types.append(raw["type"])
    if raw["types"] is not None:
        parts = [part.strip() for part in raw["types"].split(",")]
        if not parts or any(not part for part in parts):
            raise ValueError(
                "types must be a comma-separated list of event types")
        event_types.extend(parts)
    kwargs: dict[str, Any] = {
        "event_types": event_types or None,
        "user_id": raw["user_id"],
        "item_id": raw["item_id"],
        "since": raw["since"],
        "until": raw["until"],
        "search": raw["search"],
        "order": raw["order"] or "asc",
    }
    limit, offset = 200, 0
    if paging:
        raw_limit = single("limit")
        if raw_limit is not None:
            try:
                limit = int(raw_limit)
            except ValueError:
                raise ValueError("limit must be an integer") from None
            if limit < 1 or limit > 1000:
                raise ValueError("limit must be between 1 and 1000")
        raw_offset = single("offset")
        if raw_offset is not None:
            try:
                offset = int(raw_offset)
            except ValueError:
                raise ValueError("offset must be an integer") from None
            if offset < 0:
                raise ValueError("offset must be non-negative")
            if offset > audit_svc.MAX_QUERY_OFFSET:
                raise ValueError(
                    f"offset must be at most {audit_svc.MAX_QUERY_OFFSET}")
    return kwargs, limit, offset


@_wrap
async def api_audit(proj: Project, request: Request, app: WebApp):
    kwargs, limit, offset = _audit_query_args(request, paging=True)
    result = audit_svc.query_page(
        proj, limit=limit, offset=offset, **kwargs)
    return {"events": result["events"],
            "stack": result["stack"],
            "total": result["total"],
            "limit": result["limit"],
            "offset": result["offset"],
            "order": result["order"],
            "filters": result["filters"]}


@_wrap
async def api_audit_verify(proj: Project, request: Request, app: WebApp):
    return audit_svc.verify_chain(proj)


@_wrap
async def api_audit_stats(proj: Project, request: Request, app: WebApp):
    if request.query_params:
        raise ValueError("audit stats accepts no query parameters")
    return audit_svc.stats(proj)


@_wrap
async def api_audit_event_types(proj: Project, request: Request, app: WebApp):
    if request.query_params:
        raise ValueError("audit event-types accepts no query parameters")
    return {"event_types": audit_svc.event_types(proj)}


def _audit_export_worker(project_path: str, fmt: str,
                         filters: dict[str, Any]):
    proj = Project.open(project_path, readonly=True)
    try:
        return audit_export_svc.build_audit_export(proj, fmt, **filters)
    finally:
        proj.close()


def _audit_export_error(message: str, status: int) -> Response:
    return JSONResponse(
        {"error": message}, status_code=status,
        headers={"Cache-Control": "no-store",
                 "X-Content-Type-Options": "nosniff"})


async def api_audit_export(request: Request) -> Response:
    """Read-only audit export (JSON/CSV/HTML/Markdown) in a worker thread."""
    app: WebApp = request.app.state.qualix
    try:
        formats = request.query_params.getlist("format")
        if len(formats) > 1:
            raise ValueError("format must be supplied at most once")
        raw_format = formats[0].strip() if formats else "json"
        fmt = audit_export_svc.normalize_format(raw_format)
        kwargs, _limit, _offset = _audit_query_args(
            request, paging=False, extra_allowed={"format"})
    except ValueError as exc:
        return _audit_export_error(str(exc), 400)
    try:
        result = await run_in_threadpool(
            _audit_export_worker, str(app.project_path), fmt, kwargs)
    except FileNotFoundError as exc:
        return _audit_export_error(str(exc), 404)
    except KeyError as exc:
        return _audit_export_error(str(exc), 404)
    except ValueError as exc:
        if ("needs migration" in str(exc)
                or "older v5 build" in str(exc)):
            return _audit_export_error(str(exc), 409)
        return _audit_export_error(str(exc), 400)
    except PermissionError as exc:
        return _audit_export_error(str(exc), 409)
    except Exception as exc:
        return _audit_export_error(
            f"audit export failed: {type(exc).__name__}", 500)
    headers = {
        "Content-Disposition": f'attachment; filename="{result.filename}"',
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    return Response(content=result.data, media_type=result.media_type,
                    headers=headers)


@_wrap
async def api_undo(proj: Project, request: Request, app: WebApp):
    return audit_svc.undo_last(proj)


@_wrap
async def api_redo(proj: Project, request: Request, app: WebApp):
    return audit_svc.redo_last(proj)


@_wrap
async def api_ai_runs(proj: Project, request: Request, app: WebApp):
    limit = int(request.query_params.get("limit", "100") or 100)
    return {"runs": ai_svc.list_runs(proj, limit=limit)}


@_wrap
async def api_ai_run_detail(proj: Project, request: Request, app: WebApp):
    run_id = request.path_params["run_id"]
    detail = ai_svc.get_run_detail(proj, run_id)
    run = detail["run"]
    suggestions = detail["suggestions"]
    provider = run.get("provider")
    stored_hash = run.get("prompt_hash")
    params = run.get("params")
    scope_marker = detail.get("prompt_hash_scope_marker")
    if scope_marker == "effective_messages":
        effective_hash = stored_hash
        hash_scope = ("effective messages (prompt template + source text + "
                      "codebook + parameters)")
        hash_scope_known = True
        hash_covers_source: bool | None = True
    elif scope_marker == "template_or_name_only":
        effective_hash = None
        hash_scope = (
            "template/name-only hash (effective message build failed; source "
            "text, codebook and parameters are NOT covered)")
        hash_scope_known = True
        hash_covers_source = False
    else:
        # Legacy runs created before scope markers were stored: cannot prove
        # whether only the template/name or the effective messages were hashed.
        effective_hash = None
        hash_scope = (
            "stored prompt hash from a legacy run; scope unknown (may be "
            "template/name-only and may not cover source text)")
        hash_scope_known = False
        hash_covers_source = None
    return {
        "run": run,
        "suggestions": suggestions,
        "replay": {
            "provider": provider,
            "model": run.get("model"),
            "prompt_name": run.get("prompt_name"),
            "prompt_hash": stored_hash,
            "effective_prompt_hash": effective_hash,
            "hash_scope": hash_scope,
            "hash_scope_known": hash_scope_known,
            "hash_covers_source": hash_covers_source,
            "params": params,
            "output": run.get("output"),
            "tokens_in": run.get("tokens_in"),
            "tokens_out": run.get("tokens_out"),
            "cost_usd": run.get("cost_usd"),
            "note": "Stored run metadata for audit/replay; AI output is "
                    "non-binding by default. Every human or autonomous-policy "
                    "confirmation is audited with decision_source and remains "
                    "reversible through the undo journal.",
        },
    }


@_wrap
async def api_ai_run_create(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    source_id = _str_field(data, "source_id")
    if not source_id:
        raise ValueError("source_id is required")
    suggestions = data.get("suggestions", [])
    if not isinstance(suggestions, list) or any(
            not isinstance(item, dict) for item in suggestions):
        raise ValueError("suggestions must be a list of objects")
    for item in suggestions:
        if "quote" in item and not isinstance(item["quote"], str):
            raise ValueError("suggestion quote must be a string")
        for key in ("code_id", "code_name", "rationale"):
            value = item.get(key)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"suggestion {key} must be a string")
    params = data.get("params", {})
    if not isinstance(params, dict):
        raise ValueError("params must be an object")
    res = ai_svc.run_fake_suggestions(
        proj, source_id,
        suggestions=suggestions,
        provider=None,
        model=_str_field(data, "model", "fake") or "fake",
        prompt_name=_str_field(data, "prompt_name", "coding") or "coding",
        prompt_template=_str_field(data, "prompt_template", ""),
        params=params,
        created_by=_opt_str_field(data, "created_by"),
    )
    return res


@_wrap
async def api_ai_suggestions(proj: Project, request: Request, app: WebApp):
    q = request.query_params
    return {"suggestions": ai_svc.list_suggestions(
        proj, source_id=q.get("source_id") or None,
        status=q.get("status") or None,
        run_id=q.get("run_id") or None,
    )}


@_wrap
async def api_ai_suggestion_confirm(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    res = ai_svc.confirm_suggestion(
        proj, request.path_params["suggestion_id"],
        user_id=_opt_str_field(data, "user_id"),
        note=_str_field(data, "note", ""),
        raise_on_stale=False,
    )
    if res.get("stale"):
        # The stale state is a normal committed outcome; return 409 after the
        # outer request transaction commits it.
        return JSONResponse(
            {"error": res.get("reason", "suggestion is stale"),
             "stale": True, "suggestion": res.get("suggestion")},
            status_code=409)
    return res


@_wrap
async def api_ai_suggestion_reject(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    return {"suggestion": ai_svc.reject_suggestion(
        proj, request.path_params["suggestion_id"],
        user_id=_opt_str_field(data, "user_id"),
        note=_str_field(data, "note", ""))}


@_wrap
async def api_ai_suggestion_dispute(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    return {"suggestion": ai_svc.dispute_suggestion(
        proj, request.path_params["suggestion_id"],
        user_id=_opt_str_field(data, "user_id"),
        note=_str_field(data, "note", ""))}


@_wrap
async def api_ai_use_statement(proj: Project, request: Request, app: WebApp):
    return ai_svc.use_statement(proj)


@_wrap
async def api_ai_use_statement_save(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {"text", "user_id",
                                         "expected_revision"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    if "text" not in data:
        raise ValueError("text is required")
    if not isinstance(data["text"], str):
        raise ValueError("text must be a string")
    if "user_id" in data and (
            not isinstance(data["user_id"], str)
            or not data["user_id"].strip()):
        raise ValueError("user_id must be a non-empty string")
    if ("expected_revision" not in data
            or not isinstance(data["expected_revision"], str)
            or not data["expected_revision"].strip()):
        raise ValueError("expected_revision is required")
    return identity_svc.save_statement_draft(
        proj, data["text"], user_id=_opt_str_field(data, "user_id"),
        expected_revision=data["expected_revision"])


async def api_ai_use_statement_export(request: Request) -> Response:
    app: WebApp = request.app.state.qualix
    values = request.query_params.getlist("format")
    if len(values) != 1 or not values[0].strip():
        return WebApp.fail("format is required (choose md, html, docx, xlsx, json, pdf)", 400)
    fmt = values[0].strip()
    try:
        result = await run_in_threadpool(
            _statement_export_worker, str(app.project_path), fmt)
    except KeyError as exc:
        return WebApp.fail(str(exc), 404)
    except FileNotFoundError as exc:
        return WebApp.fail(str(exc), 404)
    except ValueError as exc:
        if ("needs migration" in str(exc)
                or "older v5 build" in str(exc)):
            return WebApp.fail(str(exc), 409)
        return WebApp.fail(str(exc), 400)
    except PermissionError as exc:
        return WebApp.fail(str(exc), 409)
    except Exception as exc:
        return WebApp.fail(f"export failed: {type(exc).__name__}", 500)
    headers = {
        "Content-Disposition": f'attachment; filename="{result.filename}"',
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    return Response(content=result.data, media_type=result.media_type,
                    headers=headers)


@_wrap
async def api_coders(proj: Project, request: Request, app: WebApp):
    profile = identity_svc.ai_coder_profile(proj)
    return {"coders": identity_svc.list_coders(proj), "ai_coder": profile}


@_wrap
async def api_ai_coder_update(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {"visible", "user_id"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    if "visible" not in data or not isinstance(data["visible"], bool):
        raise ValueError("visible must be a boolean")
    if "user_id" in data and (
            not isinstance(data["user_id"], str)
            or not data["user_id"].strip()):
        raise ValueError("user_id must be a non-empty string")
    return identity_svc.set_ai_coder_visibility(
        proj, data["visible"], user_id=_opt_str_field(data, "user_id"))


@_wrap
async def api_users(proj: Project, request: Request, app: WebApp):
    if request.method == "GET":
        unknown = sorted(set(request.query_params.keys()) - {
            "include_disabled", "include_merged"})
        if unknown:
            raise ValueError(
                "unknown query parameter(s): " + ", ".join(unknown))

        def flag(name: str) -> bool:
            raw = request.query_params.get(name, "false").lower()
            if raw not in ("true", "false", "1", "0"):
                raise ValueError(f"{name} must be true or false")
            return raw in ("true", "1")

        return {
            "users": users_svc.list_users(
                proj, include_disabled=flag("include_disabled"),
                include_merged=flag("include_merged")),
            "active_user_id": (users_svc.active_user(proj) or {}).get("id"),
            "alias_map": users_svc.effective_alias_map(proj),
        }
    data = await app.body(request)
    allowed = {"name", "initials", "color_argb", "role", "locale",
               "account_name", "actor_id"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    user = users_svc.create_user(
        proj, data.get("name"), initials=data.get("initials"),
        color_argb=data.get("color_argb"), role=data.get("role", "editor"),
        locale=data.get("locale", ""), account_name=data.get("account_name"),
        actor_id=data.get("actor_id"))
    return {"user": user}


@_wrap
async def api_user_update(proj: Project, request: Request, app: WebApp):
    user_id = request.path_params["user_id"]
    data = await app.body(request)
    allowed = {"name", "initials", "color_argb", "role", "locale",
               "account_name", "actor_id"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    user = users_svc.update_user(
        proj, user_id,
        name=data.get("name") if "name" in data else None,
        initials=data.get("initials") if "initials" in data else None,
        color_argb=data.get("color_argb") if "color_argb" in data else None,
        role=data.get("role") if "role" in data else None,
        locale=data.get("locale") if "locale" in data else None,
        account_name=(data.get("account_name")
                      if "account_name" in data else None),
        actor_id=data.get("actor_id"))
    return {"user": user}


@_wrap
async def api_user_action(proj: Project, request: Request, app: WebApp):
    user_id = request.path_params["user_id"]
    action = request.path_params["action"]
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {"actor_id", "target_id"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    actor_id = data.get("actor_id")
    if action == "disable":
        return {"user": users_svc.disable_user(proj, user_id, actor_id=actor_id)}
    if action == "enable":
        return {"user": users_svc.enable_user(proj, user_id, actor_id=actor_id)}
    if action == "merge":
        target = data.get("target_id")
        if not isinstance(target, str) or not target.strip():
            raise ValueError("target_id is required")
        return users_svc.merge_profiles(proj, user_id, target.strip(),
                                        actor_id=actor_id)
    raise ValueError(f"unknown user action: {action}")


@_wrap
async def api_identity_active(proj: Project, request: Request, app: WebApp):
    if request.method == "GET":
        return {
            "active_user": users_svc.active_user(proj),
            "actor_id": proj.actor_id,
        }
    data = await app.body(request)
    allowed = {"user_id", "ref", "actor_id"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    ref = data.get("user_id") or data.get("ref")
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError("user_id is required")
    user = users_svc.set_active_user(proj, ref.strip(),
                                     actor_id=data.get("actor_id"))
    proj.actor_id = user["id"]
    proj.actor_role = user["role"]
    return {"active_user": user, "actor_id": proj.actor_id}


@_wrap
async def api_users_me(proj: Project, request: Request, app: WebApp):
    if request.query_params:
        raise ValueError("users/me accepts no query parameters")
    user = users_svc.active_user(proj)
    return {"user": user, "active_user": user, "actor_id": proj.actor_id}


@_wrap
async def api_users_active(proj: Project, request: Request, app: WebApp):
    if request.method == "GET":
        if request.query_params:
            raise ValueError("users active accepts no query parameters")
        user = users_svc.active_user(proj)
        return {"user": user, "active_user": user, "actor_id": proj.actor_id}
    data = await app.body(request)
    allowed = {"user_id", "ref", "actor_id"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    ref = data.get("user_id") or data.get("ref")
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError("user_id is required")
    user = users_svc.set_active_user(proj, ref.strip(),
                                     actor_id=data.get("actor_id"))
    proj.actor_id = user["id"]
    proj.actor_role = user["role"]
    return {"user": user, "active_user": user, "actor_id": proj.actor_id,
            "active_user_id": user["id"]}


@_wrap
async def api_user_group_members(proj: Project, request: Request, app: WebApp):
    group_id = request.path_params["group_id"]
    data = await app.body(request)
    allowed = {"member_ids", "actor_id"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    if "member_ids" not in data:
        raise ValueError("member_ids is required")
    group = users_svc.set_group_members(
        proj, group_id, data.get("member_ids"),
        actor_id=data.get("actor_id"))
    return {"group": group}


@_wrap
async def api_user_groups(proj: Project, request: Request, app: WebApp):
    if request.method == "GET":
        if request.query_params:
            raise ValueError("user groups accepts no query parameters")
        return {"groups": users_svc.list_groups(proj),
                "alias_map": users_svc.effective_alias_map(proj)}
    data = await app.body(request)
    allowed = {"name", "description", "member_ids", "actor_id"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    group = users_svc.create_group(
        proj, data.get("name"), data.get("member_ids", []),
        description=data.get("description", ""), actor_id=data.get("actor_id"))
    return {"group": group}


@_wrap
async def api_user_group_update(proj: Project, request: Request, app: WebApp):
    group_id = request.path_params["group_id"]
    if request.method == "DELETE":
        if request.query_params:
            raise ValueError("group delete accepts no query parameters")
        users_svc.delete_group(proj, group_id)
        return {"deleted": True}
    data = await app.body(request)
    allowed = {"name", "description", "member_ids", "actor_id"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    group = users_svc.update_group(
        proj, group_id,
        name=data.get("name") if "name" in data else None,
        description=(data.get("description")
                     if "description" in data else None),
        member_ids=(data.get("member_ids")
                    if "member_ids" in data else None),
        actor_id=data.get("actor_id"))
    return {"group": group}


def _coder_query(request: Request) -> str | None:
    values = request.query_params.getlist("coder")
    if len(values) > 1:
        raise ValueError("coder must be provided at most once")
    return values[0] if values else None


def _logbook_export_worker(project_path: str, fmt: str,
                           search: str | None = None, tag: str | None = None,
                           linked_item_id: str | None = None,
                           kind: str | None = None):
    proj = Project.open(project_path, readonly=True)
    try:
        return logbook_svc.export_logbook(
            proj, fmt, search=search, tag=tag,
            linked_item_id=linked_item_id, kind=kind)
    finally:
        proj.close()


def _logbook_query_int(request: Request, key: str, default: int) -> int:
    values = request.query_params.getlist(key)
    if not values:
        return default
    if len(values) != 1 or not values[0].strip():
        raise ValueError(f"{key} must be provided once")
    try:
        return int(values[0])
    except ValueError as exc:
        raise ValueError(f"{key} must be an integer") from exc


def _logbook_query_single(request: Request, key: str) -> str | None:
    values = request.query_params.getlist(key)
    if not values:
        return None
    if len(values) != 1:
        raise ValueError(f"{key} must be provided at most once")
    return values[0]


_LOGBOOK_JSON_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}


def _logbook_json(data: dict[str, Any]) -> JSONResponse:
    return JSONResponse(data, headers=_LOGBOOK_JSON_HEADERS)


@_wrap
async def api_logbook(proj: Project, request: Request, app: WebApp):
    unknown = sorted(set(request.query_params.keys()) - {
        "search", "tag", "link", "kind", "limit", "offset"})
    if unknown:
        raise ValueError(f"unknown query parameter(s): {', '.join(unknown)}")
    page = logbook_svc.snapshot_page(
        proj,
        search=_logbook_query_single(request, "search"),
        tag=_logbook_query_single(request, "tag"),
        linked_item_id=_logbook_query_single(request, "link"),
        kind=_logbook_query_single(request, "kind"),
        limit=_logbook_query_int(request, "limit", 200),
        offset=_logbook_query_int(request, "offset", 0))
    return _logbook_json(page)


async def api_logbook_export(request: Request) -> Response:
    app: WebApp = request.app.state.qualix
    values = request.query_params.getlist("format")
    if len(values) != 1 or not values[0].strip():
        return WebApp.fail("format is required (choose md, html, json, pdf)", 400)
    unknown = sorted(set(request.query_params.keys()) - {
        "format", "search", "tag", "link", "kind"})
    if unknown:
        return WebApp.fail(
            f"unknown query parameter(s): {', '.join(unknown)}", 400)
    try:
        search = _logbook_query_single(request, "search")
        tag = _logbook_query_single(request, "tag")
        link = _logbook_query_single(request, "link")
        kind = _logbook_query_single(request, "kind")
        data, media_type, filename = await run_in_threadpool(
            _logbook_export_worker, str(app.project_path), values[0].strip(),
            search, tag, link, kind)
    except (KeyError, FileNotFoundError) as exc:
        return WebApp.fail(str(exc), 404)
    except ValueError as exc:
        if ("needs migration" in str(exc)
                or "older v5 build" in str(exc)):
            return WebApp.fail(str(exc), 409)
        return WebApp.fail(str(exc), 400)
    except PermissionError as exc:
        return WebApp.fail(str(exc), 409)
    except Exception as exc:
        return WebApp.fail(f"logbook export failed: {type(exc).__name__}", 500)
    return Response(content=data, media_type=media_type, headers={
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    })


@_wrap
async def api_logbook_create(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "title", "body", "kind", "tags", "links", "occurred_at", "user_id",
        "expected_privacy_revision", "draft_started_at"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    if "title" not in data:
        raise ValueError("title is required")
    if "user_id" in data and (
            not isinstance(data["user_id"], str)
            or not data["user_id"].strip()):
        raise ValueError("user_id must be a non-empty string")
    if ("expected_privacy_revision" in data
            and data["expected_privacy_revision"] is None):
        raise ValueError(
            "expected_privacy_revision must be a non-negative integer")
    if "draft_started_at" in data and data["draft_started_at"] is None:
        raise ValueError("draft_started_at must be a UTC timestamp string")
    return _logbook_json({
        "entry": logbook_svc.create_entry(
            proj, title=data.get("title"), body=data.get("body", ""),
            kind=data.get("kind", "note"),
            tags=data.get("tags"), links=data.get("links"),
            occurred_at=data.get("occurred_at"),
            user_id=data.get("user_id"),
            expected_privacy_revision=(
                data.get("expected_privacy_revision")
                if "expected_privacy_revision" in data else None),
            draft_started_at=(data.get("draft_started_at")
                              if "draft_started_at" in data else None)),
        "privacy_revision": logbook_svc.privacy_revision(proj),
        "tags": logbook_svc.tags_summary(proj),
    })


@_wrap
async def api_logbook_get(proj: Project, request: Request, app: WebApp):
    return _logbook_json(logbook_svc.snapshot_entry(
        proj, request.path_params["entry_id"]))


@_wrap
async def api_logbook_update(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "title", "body", "kind", "tags", "links", "occurred_at", "user_id",
        "expected_revision", "expected_privacy_revision",
        "draft_started_at"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    if "user_id" in data and (
            not isinstance(data["user_id"], str)
            or not data["user_id"].strip()):
        raise ValueError("user_id must be a non-empty string")
    if "expected_revision" in data and data["expected_revision"] is None:
        raise ValueError("expected_revision must be a non-negative integer")
    if ("expected_privacy_revision" in data
            and data["expected_privacy_revision"] is None):
        raise ValueError(
            "expected_privacy_revision must be a non-negative integer")
    if "draft_started_at" in data and data["draft_started_at"] is None:
        raise ValueError("draft_started_at must be a UTC timestamp string")
    return _logbook_json({
        "entry": logbook_svc.update_entry(
            proj, request.path_params["entry_id"],
            title=data.get("title") if "title" in data else None,
            body=data.get("body") if "body" in data else None,
            kind=data.get("kind") if "kind" in data else None,
            tags=data.get("tags") if "tags" in data else None,
            links=data.get("links") if "links" in data else None,
            occurred_at=data.get("occurred_at") if "occurred_at" in data else None,
            user_id=data.get("user_id"),
            expected_revision=(data.get("expected_revision")
                               if "expected_revision" in data else None),
            expected_privacy_revision=(
                data.get("expected_privacy_revision")
                if "expected_privacy_revision" in data else None),
            draft_started_at=(data.get("draft_started_at")
                              if "draft_started_at" in data else None)),
        "privacy_revision": logbook_svc.privacy_revision(proj),
        "tags": logbook_svc.tags_summary(proj),
    })


@_wrap
async def api_logbook_delete(proj: Project, request: Request, app: WebApp):
    expected_raw = request.query_params.get("expected_revision")
    expected_revision = None
    if expected_raw is not None and expected_raw != "":
        try:
            expected_revision = int(expected_raw)
        except ValueError as exc:
            raise ValueError(
                "expected_revision must be a non-negative integer") from exc
        if expected_revision < 0:
            raise ValueError(
                "expected_revision must be a non-negative integer")
    deleted = logbook_svc.delete_entry(
        proj, request.path_params["entry_id"],
        expected_revision=expected_revision)
    return _logbook_json({
        "deleted": deleted,
        "tags": logbook_svc.tags_summary(proj),
        "privacy_revision": logbook_svc.privacy_revision(proj),
    })


@_wrap
async def api_ai_settings(proj: Project, request: Request, app: WebApp):
    return ai_svc.ai_settings(proj)


@_wrap
async def api_ai_settings_update(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {"enabled",
                                         "include_code_descriptions"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    if not data:
        raise ValueError("enabled or include_code_descriptions is required")
    if "enabled" in data and not isinstance(data["enabled"], bool):
        raise ValueError("enabled must be a boolean")
    if "include_code_descriptions" in data and not isinstance(
            data["include_code_descriptions"], bool):
        raise ValueError("include_code_descriptions must be a boolean")
    if "enabled" in data:
        ai_svc.set_ai_enabled(proj, data["enabled"])
    if "include_code_descriptions" in data:
        ai_svc.set_ai_code_descriptions(
            proj, data["include_code_descriptions"])
    return ai_svc.ai_settings(proj)


def _autonomy_body(data: dict[str, Any], allowed: set[str],
                   required: tuple[str, ...] = ()) -> None:
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    for key in required:
        if key not in data:
            raise ValueError(f"{key} is required")


@_wrap
async def api_ai_autonomy(proj: Project, request: Request, app: WebApp):
    return autonomy_svc.settings(proj)


@_wrap
async def api_ai_autonomy_update(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    _autonomy_body(
        data,
        {"mode", "policy", "confirm", "expires_at", "user_id"},
    )
    if "mode" not in data and "policy" not in data:
        raise ValueError("mode or policy is required")
    if "mode" in data and (not isinstance(data["mode"], str)
                           or not data["mode"].strip()):
        raise ValueError("mode must be a non-empty string")
    if "policy" in data and not isinstance(data["policy"], dict):
        raise ValueError("policy must be an object")
    if "confirm" in data and (not isinstance(data["confirm"], str)
                              or not data["confirm"].strip()):
        raise ValueError("confirm must be a non-empty string")
    if "expires_at" in data and (not isinstance(data["expires_at"], str)
                                 or not data["expires_at"].strip()):
        raise ValueError("expires_at must be a non-empty string")
    if "user_id" not in data or not isinstance(data["user_id"], str) \
            or not data["user_id"].strip():
        raise ValueError("user_id is required")
    return autonomy_svc.set_autonomy(
        proj, mode=data.get("mode"), policy=data.get("policy"),
        confirm=data.get("confirm"), expires_at=data.get("expires_at"),
        user_id=data.get("user_id"))


@_wrap
async def api_ai_autonomy_evaluate(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    _autonomy_body(data, {"run_id", "user_id"})
    if "run_id" in data and (not isinstance(data["run_id"], str)
                             or not data["run_id"].strip()):
        raise ValueError("run_id must be a non-empty string")
    if "user_id" in data and (not isinstance(data["user_id"], str)
                              or not data["user_id"].strip()):
        raise ValueError("user_id must be a non-empty string")
    return autonomy_svc.evaluate_run(
        proj, run_id=data.get("run_id"), user_id=data.get("user_id"))


@_wrap
async def api_ai_autonomy_exceptions(proj: Project, request: Request, app: WebApp):
    unknown = sorted(set(request.query_params.keys()) - {"status"})
    if unknown:
        raise ValueError(f"unknown query parameter(s): {', '.join(unknown)}")
    status = request.query_params.get("status", "open")
    if not status or not status.strip():
        raise ValueError("status must not be empty")
    return {"exceptions": autonomy_svc.list_exceptions(
        proj, status=status.strip())}


@_wrap
async def api_ai_autonomy_resolve(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    _autonomy_body(data, {"action", "user_id", "note"},
                   ("action", "user_id"))
    if not isinstance(data["action"], str):
        raise ValueError("action must be a string")
    if "user_id" in data and (not isinstance(data["user_id"], str)
                              or not data["user_id"].strip()):
        raise ValueError("user_id must be a non-empty string")
    if "note" in data and not isinstance(data["note"], str):
        raise ValueError("note must be a string")
    result = autonomy_svc.resolve_exception(
        proj, request.path_params["exception_id"], data["action"],
        user_id=data.get("user_id"), note=data.get("note") or "")
    if result.get("stale"):
        return JSONResponse(
            {"error": "suggestion is stale; exception marked stale",
             "stale": True, "exception": result["exception"],
             "suggestion": result.get("suggestion")},
            status_code=409)
    return result


@_wrap
async def api_ai_autonomy_lock(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    _autonomy_body(data, {"locked", "actor", "reason", "confirm", "user_id"},
                   ("locked", "user_id"))
    if not isinstance(data["locked"], bool):
        raise ValueError("locked must be a boolean")
    if not isinstance(data["user_id"], str) or not data["user_id"].strip():
        raise ValueError("user_id is required")
    for key in ("actor", "reason", "confirm"):
        if key in data and not isinstance(data[key], str):
            raise ValueError(f"{key} must be a string")
    return autonomy_svc.lock_autonomy(
        proj, locked=data["locked"], actor=data.get("actor"),
        reason=data.get("reason") or "", confirm=data.get("confirm"),
        user_id=data.get("user_id"))


_PROVIDER_CANCEL_EVENTS: dict[str, threading.Event] = {}
_PROVIDER_CANCEL_LOCK = threading.Lock()


def _provider_request_parts(data: dict[str, Any], *,
                            allowed: set[str]) -> dict[str, Any]:
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    source_id = _str_field(data, "source_id")
    if not source_id:
        raise ValueError("source_id is required")
    provider = data.get("provider", {})
    if not isinstance(provider, dict):
        raise ValueError("provider must be an object")
    params = data.get("params", {})
    if not isinstance(params, dict):
        raise ValueError("params must be an object")
    return {
        "source_id": source_id,
        "provider": provider,
        "prompt_name": _str_field(data, "prompt_name", "coding") or "coding",
        "prompt_template": _str_field(data, "prompt_template", ""),
        "params": params,
    }


def _strict_idempotency_key(data: dict[str, Any]) -> str | None:
    if "idempotency_key" not in data:
        return None
    value = data["idempotency_key"]
    if not isinstance(value, str) or not value.strip():
        raise ValueError("idempotency_key must be a non-empty string")
    if len(value) > 200:
        raise ValueError("idempotency_key must be at most 200 characters")
    return value


@_wrap
async def api_ai_provider_preview(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    parts = _provider_request_parts(
        data, allowed={"source_id", "provider", "prompt_name",
                       "prompt_template", "params"})
    return ai_svc.preview_provider_run(
        proj, parts["source_id"], parts["provider"],
        prompt_name=parts["prompt_name"],
        prompt_template=parts["prompt_template"], params=parts["params"])


def _provider_run_worker(
    project_path: str, parts: dict[str, Any], token: str,
    created_by: str | None, idempotency_key: str | None,
    cancel_event: threading.Event,
) -> dict[str, Any]:
    proj = Project.open(project_path)
    try:
        return ai_svc.run_provider_suggestions(
            proj, parts["source_id"], parts["provider"],
            consent_token=token,
            prompt_name=parts["prompt_name"],
            prompt_template=parts["prompt_template"],
            params=parts["params"], created_by=created_by,
            idempotency_key=idempotency_key, cancel_event=cancel_event,
        )
    finally:
        proj.close()


def _provider_failure(exc: BaseException) -> JSONResponse:
    if isinstance(exc, KeyError):
        return WebApp.fail(str(exc), 404)
    if isinstance(exc, (ConflictError, PermissionError,
                        providers_svc.ProviderCancelled)):
        return WebApp.fail(str(exc), 409)
    if isinstance(exc, providers_svc.ProviderTimeout):
        return WebApp.fail(str(exc), 504)
    if isinstance(exc, (providers_svc.ProviderResponseError,
                        providers_svc.ProviderError)):
        return WebApp.fail(str(exc), 502)
    if isinstance(exc, ValueError):
        return WebApp.fail(str(exc), 400)
    return WebApp.fail("provider run failed", 500)


async def api_ai_provider_run(request: Request) -> Response:
    """Run a real provider outside any DB transaction / event-loop block.

    Consent claim, provider network call (worker thread) and result persistence
    each use short transactions via the service layer; cancellation is wired
    through a per-request event.
    """
    app: WebApp = request.app.state.qualix
    try:
        data = await app.body(request)
        parts = _provider_request_parts(
            data, allowed={"source_id", "provider", "prompt_name",
                           "prompt_template", "params", "consent_token",
                           "created_by", "idempotency_key", "request_id"})
        token = _str_field(data, "consent_token")
        if not token:
            raise PermissionError(
                "explicit preview consent is required before calling a provider")
        created_by = _opt_str_field(data, "created_by")
        idempotency_key = _strict_idempotency_key(data)
        if "request_id" in data:
            request_id = data["request_id"]
            if (not isinstance(request_id, str) or not request_id.strip()
                    or len(request_id) > 100):
                raise ValueError("request_id must be a non-empty string up to 100 chars")
        else:
            request_id = None
    except KeyError as exc:
        return WebApp.fail(str(exc), 404)
    except (ConflictError, PermissionError) as exc:
        return WebApp.fail(str(exc), 409)
    except ValueError as exc:
        return WebApp.fail(str(exc), 400)

    cancel_event = threading.Event()
    if request_id:
        with _PROVIDER_CANCEL_LOCK:
            if request_id in _PROVIDER_CANCEL_EVENTS:
                return WebApp.fail(
                    "a provider request with this request_id is already running", 409)
            _PROVIDER_CANCEL_EVENTS[request_id] = cancel_event
    try:
        result = await run_in_threadpool(
            _provider_run_worker, str(app.project_path), parts, token,
            created_by, idempotency_key, cancel_event)
        return WebApp.ok(result)
    except BaseException as exc:  # map provider/service failures to JSON
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return _provider_failure(exc)
    finally:
        if request_id:
            with _PROVIDER_CANCEL_LOCK:
                if _PROVIDER_CANCEL_EVENTS.get(request_id) is cancel_event:
                    _PROVIDER_CANCEL_EVENTS.pop(request_id, None)


async def api_ai_provider_cancel(request: Request) -> Response:
    app: WebApp = request.app.state.qualix
    try:
        data = await app.body(request)
        if set(data.keys()) - {"request_id"}:
            raise ValueError("unknown request field(s)")
        request_id = _str_field(data, "request_id")
        if not request_id:
            raise ValueError("request_id is required")
    except ValueError as exc:
        return WebApp.fail(str(exc), 400)
    with _PROVIDER_CANCEL_LOCK:
        event = _PROVIDER_CANCEL_EVENTS.get(request_id)
        if event is not None:
            event.set()
    if event is None:
        return JSONResponse({"cancelled": False, "error": "request not active"},
                            status_code=404)
    return JSONResponse({"cancelled": True, "request_id": request_id})


# Evaluation endpoints never open (or migrate) the caller's project: the
# benchmark runs exclusively inside its own throw-away temporary project.
_EVAL_HEADERS = {"Cache-Control": "no-store",
                 "X-Content-Type-Options": "nosniff"}


def _eval_format(request: Request) -> str:
    values = request.query_params.getlist("format")
    if len(values) > 1:
        raise ValueError("format must be supplied at most once")
    unknown = sorted(set(request.query_params.keys()) - {"format"})
    if unknown:
        raise ValueError(f"unknown query parameter(s): {', '.join(unknown)}")
    if not values:
        return "json"
    fmt = values[0].strip().lower()
    if not fmt or fmt not in ("json", "md", "markdown"):
        raise ValueError("format must be 'json' or 'md'")
    return "md" if fmt in ("md", "markdown") else "json"


async def api_ai_eval_fixtures(request: Request) -> Response:
    return JSONResponse(
        {"fixtures": ai_eval_svc.list_fixtures(),
         "prompt_golden_cases": len(ai_eval_svc.PROMPT_GOLDEN)},
        headers=_EVAL_HEADERS)


async def api_ai_eval_benchmark(request: Request) -> Response:
    try:
        fmt = _eval_format(request)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400,
                            headers=_EVAL_HEADERS)
    report = await run_in_threadpool(ai_eval_svc.benchmark)
    if fmt == "md":
        return Response(
            content=ai_eval_svc.benchmark_markdown(report),
            media_type="text/markdown; charset=utf-8",
            headers=_EVAL_HEADERS)
    return JSONResponse(report, headers=_EVAL_HEADERS)


# -- API: built-in MCP server (AI-07) --------------------------------------

_MCP_HEADERS = {"Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff"}


@_wrap
async def api_mcp_status(proj: Project, request: Request, app: WebApp):
    return mcp_svc.status(proj)


@_wrap
async def api_mcp_settings_update(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "enabled", "mode", "write_tools", "tool_allowlist"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    if not data:
        raise ValueError("no MCP setting provided")
    for key in ("write_tools", "tool_allowlist"):
        if key in data and not isinstance(data[key], list):
            raise ValueError(f"{key} must be a list of tool names")
    return mcp_svc.update_policy(
        proj,
        enabled=data["enabled"] if "enabled" in data else None,
        mode=data["mode"] if "mode" in data else None,
        write_tools=data["write_tools"] if "write_tools" in data else None,
        tool_allowlist=(data["tool_allowlist"]
                        if "tool_allowlist" in data else None),
    )


async def api_mcp_rpc(request: Request) -> Response:
    """Local HTTP MCP endpoint: JSON-RPC 2.0 with a project bearer token."""
    app: WebApp = request.app.state.qualix
    auth = request.headers.get("authorization") or ""
    token = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
    if not token:
        return JSONResponse({"error": "missing bearer token"},
                            status_code=401, headers=_MCP_HEADERS)
    raw = await request.body()
    try:
        payload = json.loads(raw) if raw and raw.strip() else None
    except (ValueError, UnicodeDecodeError):
        payload = None
    if payload is None:
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None,
             "error": {"code": -32700, "message": "Parse error"}},
            status_code=400, headers=_MCP_HEADERS)

    def run() -> tuple[str, Any]:
        try:
            proj = app.project(readonly=False)
        except PermissionError as exc:
            # Project lock / access errors are not authentication failures.
            return "project_error", str(exc)
        try:
            try:
                meta = mcp_svc.authenticate_token(proj, token)
            except PermissionError:
                mcp_svc.record_auth_failure(proj, transport="http")
                raise
            return "result", mcp_svc.handle_message(
                proj, payload, transport="http", token_meta=meta)
        finally:
            proj.close()

    try:
        kind, result = await run_in_threadpool(run)
    except PermissionError as exc:
        return JSONResponse({"error": str(exc)}, status_code=401,
                            headers=_MCP_HEADERS)
    except (ValueError, KeyError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400,
                            headers=_MCP_HEADERS)
    if kind == "project_error":
        return JSONResponse({"error": result}, status_code=409,
                            headers=_MCP_HEADERS)
    if result is None:
        return Response(status_code=202, headers=_MCP_HEADERS)
    return JSONResponse(result, headers=_MCP_HEADERS)


# -- API: privacy / consent / PII (AI-10) ----------------------------------

def _privacy_fields(data: dict[str, Any], allowed: set[str],
                    required: tuple[str, ...] = ()) -> None:
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    for key in required:
        if key not in data:
            raise ValueError(f"{key} is required")


@_wrap
async def api_privacy_consents(proj: Project, request: Request, app: WebApp):
    return {"consents": privacy_svc.list_consents(proj)}


@_wrap
async def api_privacy_consent_create(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    _privacy_fields(
        data,
        {"participant_code", "participant_name", "contact", "status",
         "purposes", "consent_reference", "granted_at", "expires_at", "notes",
         "source_ids", "user_id"},
        ("participant_code",),
    )
    if "purposes" in data and data["purposes"] is None:
        raise ValueError("purposes must be a non-empty list of purposes")
    if "source_ids" in data and data["source_ids"] is None:
        raise ValueError("source_ids must be a list of non-empty strings")
    return privacy_svc.create_consent(
        proj,
        participant_code=data.get("participant_code"),
        participant_name=data.get("participant_name", ""),
        contact=data.get("contact", ""),
        status=data.get("status", "granted"),
        purposes=data.get("purposes"),
        consent_reference=data.get("consent_reference", ""),
        granted_at=data.get("granted_at"),
        expires_at=data.get("expires_at"),
        notes=data.get("notes", ""),
        source_ids=data.get("source_ids"),
        user_id=data.get("user_id"),
    )


@_wrap
async def api_privacy_consent_get(proj: Project, request: Request, app: WebApp):
    return privacy_svc.get_consent(proj, request.path_params["consent_id"])


@_wrap
async def api_privacy_consent_update(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    allowed = {"participant_name", "contact", "status", "purposes",
               "consent_reference", "granted_at", "expires_at", "notes"}
    _privacy_fields(data, allowed)
    kwargs = {key: data[key] for key in allowed if key in data}
    return privacy_svc.update_consent(
        proj, request.path_params["consent_id"], **kwargs)


@_wrap
async def api_privacy_consent_link_sources(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    _privacy_fields(data, {"source_ids"}, ("source_ids",))
    return privacy_svc.link_sources(
        proj, request.path_params["consent_id"], data.get("source_ids"))


@_wrap
async def api_privacy_consent_unlink_source(proj: Project, request: Request, app: WebApp):
    return privacy_svc.unlink_source(
        proj, request.path_params["consent_id"], request.path_params["source_id"])


@_wrap
async def api_privacy_consent_cases(proj: Project, request: Request, app: WebApp):
    return {"cases": privacy_svc.list_consent_cases(
        proj, request.path_params["consent_id"])}


@_wrap
async def api_privacy_consent_link_cases(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    _privacy_fields(data, {"case_ids", "allow_shared"}, ("case_ids",))
    return privacy_svc.link_cases(
        proj, request.path_params["consent_id"], data.get("case_ids"),
        allow_shared=data.get("allow_shared", False))


@_wrap
async def api_privacy_consent_unlink_case(proj: Project, request: Request, app: WebApp):
    return privacy_svc.unlink_case(
        proj, request.path_params["consent_id"], request.path_params["case_id"])


def _withdraw_consent_worker(project_path: str, consent_id: str,
                             source_ids: list[str] | None, reason: str,
                             purge_unlinked_memos: bool = False,
                             redact_residual: bool = False,
                             expected_source_ids: list[str] | None = None,
                             expected_case_ids: list[str] | None = None):
    proj = Project.open(project_path)
    try:
        # The confirmation dialog listed a specific set of linked sources and
        # cases (possibly none).  Snapshots are re-validated inside the purge
        # transaction so links added by another client after the dialog was
        # shown are never silently purged.
        return privacy_svc.withdraw_consent(
            proj, consent_id, source_ids=source_ids, reason=reason,
            purge_unlinked_memos=purge_unlinked_memos,
            redact_residual=redact_residual,
            expected_source_ids=expected_source_ids,
            expected_case_ids=expected_case_ids)
    finally:
        proj.close()


async def api_privacy_consent_withdraw(request: Request) -> Response:
    """Permanent withdrawal; runs outside _wrap so VACUUM can follow commit."""
    app: WebApp = request.app.state.qualix
    try:
        data = await app.body(request)
        _privacy_fields(data, {"source_ids", "reason",
                               "purge_unlinked_memos", "redact_residual",
                               "expected_source_ids", "expected_case_ids"})
        source_ids = data.get("source_ids")
        if source_ids is not None and (
                not isinstance(source_ids, list)
                or any(not isinstance(v, str) or not v.strip() for v in source_ids)):
            raise ValueError("source_ids must be null or a list of non-empty strings")
        expected_source_ids = data.get("expected_source_ids")
        if expected_source_ids is not None and (
                not isinstance(expected_source_ids, list)
                or any(not isinstance(v, str) or not v.strip()
                       for v in expected_source_ids)):
            raise ValueError(
                "expected_source_ids must be null or a list of non-empty strings")
        expected_case_ids = data.get("expected_case_ids")
        if expected_case_ids is not None and (
                not isinstance(expected_case_ids, list)
                or any(not isinstance(v, str) or not v.strip()
                       for v in expected_case_ids)):
            raise ValueError(
                "expected_case_ids must be null or a list of non-empty strings")
        reason = data.get("reason", "")
        if not isinstance(reason, str):
            raise ValueError("reason must be a string")
        for flag in ("purge_unlinked_memos", "redact_residual"):
            if flag in data and not isinstance(data[flag], bool):
                raise ValueError(f"{flag} must be a boolean")
    except ValueError as exc:
        return WebApp.fail(str(exc), 400)
    try:
        result = await run_in_threadpool(
            _withdraw_consent_worker, str(app.project_path),
            request.path_params["consent_id"], source_ids, reason,
            bool(data.get("purge_unlinked_memos", False)),
            bool(data.get("redact_residual", False)),
            expected_source_ids, expected_case_ids)
    except KeyError as exc:
        return WebApp.fail(str(exc), 404)
    except (ConflictError, PermissionError) as exc:
        return WebApp.fail(str(exc), 409)
    except ValueError as exc:
        return WebApp.fail(str(exc), 400)
    except Exception as exc:
        return WebApp.fail(f"withdrawal failed: {type(exc).__name__}", 500)
    return JSONResponse(result)


def _withdraw_sources_worker(project_path: str, source_ids: list[str],
                             reason: str,
                             purge_unlinked_memos: bool = False,
                             redact_residual: bool = False):
    proj = Project.open(project_path)
    try:
        return privacy_svc.withdraw_sources(
            proj, source_ids, reason=reason,
            purge_unlinked_memos=purge_unlinked_memos,
            redact_residual=redact_residual)
    finally:
        proj.close()


async def api_privacy_sources_withdraw(request: Request) -> Response:
    app: WebApp = request.app.state.qualix
    try:
        data = await app.body(request)
        _privacy_fields(data, {"source_ids", "reason",
                               "purge_unlinked_memos", "redact_residual"},
                        ("source_ids",))
        source_ids = data.get("source_ids")
        if not isinstance(source_ids, list) or not source_ids or any(
                not isinstance(v, str) or not v.strip() for v in source_ids):
            raise ValueError("source_ids must be a non-empty list of strings")
        reason = data.get("reason", "")
        if not isinstance(reason, str):
            raise ValueError("reason must be a string")
        for flag in ("purge_unlinked_memos", "redact_residual"):
            if flag in data and not isinstance(data[flag], bool):
                raise ValueError(f"{flag} must be a boolean")
    except ValueError as exc:
        return WebApp.fail(str(exc), 400)
    try:
        results = await run_in_threadpool(
            _withdraw_sources_worker, str(app.project_path), source_ids, reason,
            bool(data.get("purge_unlinked_memos", False)),
            bool(data.get("redact_residual", False)))
    except KeyError as exc:
        return WebApp.fail(str(exc), 404)
    except (ConflictError, PermissionError) as exc:
        return WebApp.fail(str(exc), 409)
    except ValueError as exc:
        return WebApp.fail(str(exc), 400)
    except Exception as exc:
        return WebApp.fail(f"withdrawal failed: {type(exc).__name__}", 500)
    return JSONResponse({"withdrawals": results})


@_wrap
async def api_privacy_consent_states(proj: Project, request: Request, app: WebApp):
    states = privacy_svc.source_consent_states(proj)
    names = {r["id"]: r["name"] for r in proj.query(
        "SELECT id, name FROM items WHERE type = 'source'")}
    return {"sources": [
        {"name": names.get(sid, ""), **state}
        for sid, state in sorted(states.items())
    ]}


@_wrap
async def api_privacy_tombstones(proj: Project, request: Request, app: WebApp):
    return {"tombstones": privacy_svc.list_tombstones(proj)}


@_wrap
async def api_privacy_pii_scan(proj: Project, request: Request, app: WebApp):
    scope = "content"
    item_types = None
    limit = 1000
    if request.method == "POST":
        data = await app.body(request)
        _privacy_fields(data, {"source_id", "scope", "item_types", "limit"})
        source_id = data.get("source_id")
        if source_id is not None and (
                not isinstance(source_id, str) or not source_id.strip()):
            raise ValueError("source_id must be a non-empty string")
        if "scope" in data:
            scope = data["scope"]
            if not isinstance(scope, str):
                raise ValueError("scope must be content or all")
        if "item_types" in data:
            item_types = data["item_types"]
            if item_types is not None and (
                    not isinstance(item_types, list)
                    or any(not isinstance(t, str) for t in item_types)):
                raise ValueError("item_types must be a list of strings")
        if "limit" in data:
            limit = data["limit"]
            if isinstance(limit, bool) or not isinstance(limit, int):
                raise ValueError("limit must be an integer")
    else:
        params = request.query_params
        source_id = None
        if "source_id" in params:
            source_id = params["source_id"]
            if not source_id.strip():
                raise ValueError("source_id must be a non-empty string")
        if "scope" in params:
            scope = params["scope"]
        if "item_types" in params:
            item_types = [t for t in params["item_types"].split(",") if t]
        if "limit" in params:
            try:
                limit = int(params["limit"])
            except ValueError:
                raise ValueError("limit must be an integer") from None
    return privacy_svc.scan_pii(
        proj, source_id, scope=scope, item_types=item_types, limit=limit)


@_wrap
async def api_privacy_pseudonyms(proj: Project, request: Request, app: WebApp):
    fmt = (request.query_params.get("format") or "json").strip().lower()
    if fmt == "json":
        return JSONResponse(
            {"sources": privacy_svc.pseudonym_map(proj)},
            headers={"Cache-Control": "no-store",
                     "X-Content-Type-Options": "nosniff"})
    if fmt == "csv":
        text, media_type, ext = privacy_svc.pseudonym_map_text(proj, "csv")
        return Response(
            content=text, media_type=media_type,
            headers={
                "Content-Disposition":
                    f'attachment; filename="qualix-pseudonym-map.{ext}"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            })
    raise ValueError("format must be 'json' or 'csv'")


def _vacuum_worker(project_path: str):
    proj = Project.open(project_path)
    try:
        return privacy_svc.complete_pending_vacuum(proj)
    finally:
        proj.close()


async def api_privacy_maintenance_vacuum(request: Request) -> Response:
    app: WebApp = request.app.state.qualix
    try:
        result = await run_in_threadpool(
            _vacuum_worker, str(app.project_path))
    except (ConflictError, PermissionError) as exc:
        return WebApp.fail(str(exc), 409)
    except ValueError as exc:
        return WebApp.fail(str(exc), 400)
    except Exception as exc:
        return WebApp.fail(f"maintenance failed: {type(exc).__name__}", 500)
    return JSONResponse(result)


@_wrap
async def api_privacy_settings(proj: Project, request: Request, app: WebApp):
    return {"settings": privacy_svc.privacy_settings(proj),
            "retention": privacy_svc.retention_status(proj)}


@_wrap
async def api_privacy_settings_update(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    allowed = {"retention_days", "require_consent_for_ai"}
    _privacy_fields(data, allowed)
    if not data:
        raise ValueError("at least one settings field is required")
    kwargs = {key: data[key] for key in allowed if key in data}
    kwargs["user_id"] = None
    return {"settings": privacy_svc.set_privacy_settings(proj, **kwargs),
            "retention": privacy_svc.retention_status(proj)}


# -- API: project & tree --------------------------------------------------

@_wrap
async def api_project(proj: Project, request: Request, app: WebApp):
    info = proj.info()
    return {
        "project": info,
        "summary": reports_svc.project_summary_data(proj),
        "privacy_revision": logbook_svc.privacy_revision(proj),
        "import_defaults": sources_svc.get_import_defaults(proj),
    }


@_wrap
async def api_tree(proj: Project, request: Request, app: WebApp):
    parent = request.query_params.get("parent") or None
    type_ = request.query_params.get("type") or None
    if parent == "root":
        parent = None
    kids = items_svc.children(proj, parent, type_)
    # counts for codes / sources on tree nodes
    out = []
    for k in kids:
        d = {
            "id": k["id"], "type": k["type"], "subtype": k["subtype"],
            "name": k["name"], "parent_id": k["parent_id"], "ordinal": k["ordinal"],
            "hierarchical_name": k["hierarchical_name"], "system": k["system"],
            "has_children": bool(proj.scalar(
                "SELECT 1 FROM items WHERE parent_id = ? LIMIT 1", (k["id"],))),
            "refs": 0,
        }
        if k["type"] == ItemType.CODE:
            d["refs"] = proj.scalar(
                "SELECT COUNT(*) FROM coding_references WHERE code_id = ?", (k["id"],)) or 0
        out.append(d)
    return {"items": out}


@_wrap
async def api_tree_search(proj: Project, request: Request, app: WebApp):
    q = (request.query_params.get("q") or "").strip()
    if not q:
        return {"items": []}
    like = f"%{q}%"
    rows = proj.query(
        """SELECT id, type, subtype, name, hierarchical_name FROM items
           WHERE name LIKE ? OR hierarchical_name LIKE ?
           ORDER BY hierarchical_name LIMIT 80""", (like, like))
    return {"items": [dict(r) for r in rows]}


@_wrap
async def api_item_create(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    allowed = {"type", "name", "parent_id", "subtype", "description",
               "nickname", "role", "code_role", "color_argb", "aggregate",
               "expected_privacy_revision", "draft_started_at"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    if "expected_privacy_revision" in data \
            and data["expected_privacy_revision"] is not None:
        expected = data["expected_privacy_revision"]
        if isinstance(expected, bool) or not isinstance(expected, int) \
                or expected < 0:
            raise ValueError(
                "expected_privacy_revision must be a non-negative integer")
    if "draft_started_at" in data and data["draft_started_at"] is not None \
            and not isinstance(data["draft_started_at"], str):
        raise ValueError("draft_started_at must be a UTC timestamp string")
    privacy_guard_svc.check_privacy(
        proj, data.get("expected_privacy_revision"),
        data.get("draft_started_at"), subject="item create")
    type_ = data.get("type")
    if not type_:
        raise ValueError("type is required")
    name = data.get("name") or ""
    parent_id = data.get("parent_id") or None
    if type_ == ItemType.CODE:
        if "role" in data and "code_role" in data \
                and data.get("role") != data.get("code_role"):
            raise ValueError("conflicting role and code_role")
        role = data.get("code_role", data.get("role"))
        aggregate = data.get("aggregate", False)
        if not isinstance(aggregate, bool):
            raise ValueError("aggregate must be a boolean")
        item = coding_svc.create_code(
            proj, name, parent_id=parent_id,
            description=data.get("description", ""),
            nickname=data.get("nickname", ""), role=role,
            color_argb=data.get("color_argb"), aggregate=aggregate)
    elif type_ == ItemType.CASE:
        item = cases_svc.create_case(proj, name, parent_id=parent_id)
    elif type_ == ItemType.FOLDER:
        item = items_svc.create(proj, type=ItemType.FOLDER, name=name, parent_id=parent_id)
    else:
        item = items_svc.create(proj, type=type_, name=name, parent_id=parent_id,
                                subtype=data.get("subtype"))
    return {"item": item}


@_wrap
async def api_item_update(proj: Project, request: Request, app: WebApp):
    item_id = request.path_params["item_id"]
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "name", "parent_id", "description",
        "expected_privacy_revision", "draft_started_at"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    if not data:
        raise ValueError("at least one field must be provided")
    privacy_guard_svc.check_privacy(
        proj, data.get("expected_privacy_revision"),
        data.get("draft_started_at"), subject="item properties")
    if "name" in data and not isinstance(data["name"], str):
        raise ValueError("name must be a string")
    if "parent_id" in data and data["parent_id"] is not None \
            and not isinstance(data["parent_id"], str):
        raise ValueError("parent_id must be a string or null")
    if "description" in data and not isinstance(data["description"], str):
        raise ValueError("description must be a string")
    if "name" in data:
        items_svc.rename(proj, item_id, data["name"])
    if "parent_id" in data:
        items_svc.move(proj, item_id, data["parent_id"] or None)
    if "description" in data:
        item = items_svc.require(proj, item_id)
        if item["readonly"] or item["system"]:
            raise PermissionError("item is read-only")
        before = [dict(proj.query_one("SELECT * FROM items WHERE id = ?", (item_id,)))]
        proj.execute(
            "UPDATE items SET description = ?, modified_at = ? WHERE id = ?",
            (data["description"], utcnow(), item_id))
        after = [dict(proj.query_one("SELECT * FROM items WHERE id = ?", (item_id,)))]
        audit_svc.record_command(
            proj, "item.update", event_type="item.updated", item_id=item_id,
            detail={"field": "description"},
            forward={"op": "restore_rows", "table": "items", "rows": after},
            inverse={"op": "restore_rows", "table": "items", "rows": before},
        )
        proj.commit()
    return {"item": items_svc.require(proj, item_id)}


@_wrap
async def api_item_delete(proj: Project, request: Request, app: WebApp):
    item_id = request.path_params["item_id"]
    item = items_svc.require(proj, item_id)
    if item["type"] == ItemType.CODE:
        result = codebook_svc.delete_code(
            proj, item_id, strategy="delete_subtree",
            update_dependents=True, update_autonomy_policy=False)
        return result
    subtree = items_svc.subtree_ids(proj, item_id)
    if len(subtree) > 1 and item["type"] in (
            ItemType.SOURCE, "memo", "report"):
        raise ConflictError(
            "item has nested items; delete or move the nested items first")
    items_svc.delete(proj, item_id)
    return {"deleted": True}


# -- API: sources ---------------------------------------------------------

@_wrap
async def api_sources(proj: Project, request: Request, app: WebApp):
    with _read_snapshot(proj):
        items = sources_svc.list_sources(proj)
        revision = logbook_svc.privacy_revision(proj)
    return {"sources": items, "privacy_revision": revision}


def _parse_privacy_revision(raw: Any) -> int | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, bool):
        raise ValueError("expected_privacy_revision must be a non-negative integer")
    try:
        number = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "expected_privacy_revision must be a non-negative integer") from exc
    if number < 0:
        raise ValueError("expected_privacy_revision must be non-negative")
    return number


def _import_pii_scan(proj: Project, source: dict[str, Any],
                     defaults: dict[str, Any],
                     requested: Any = None) -> dict[str, Any] | None:
    should = (defaults.get("scan_pii_on_import", False)
              if requested is None else bool(requested))
    if not should:
        return None
    sid = source.get("item_id")
    if not isinstance(sid, str):
        return None
    text_len = len(source.get("plain_text") or "")
    if text_len > 5_000_000:
        return {"skipped": True, "reason": "too_large",
                "threshold": 5_000_000}
    try:
        result = privacy_svc.scan_pii(
            proj, source_id=sid, scope="content", limit=20)
    except Exception as exc:
        return {"skipped": True, "reason": f"scan_failed:{type(exc).__name__}"}
    threshold = int(defaults.get("pii_warn_threshold", 1) or 1)
    counts = {
        "email": int(result["counts"].get("email", 0)),
        "phone": int(result["counts"].get("phone", 0)),
        "url": int(result["counts"].get("url", 0)),
        "ip": int(result["counts"].get("ip", 0)),
        "name": int(result["counts"].get("name", 0)),
    }
    total = int(result.get("total", 0))
    return {
        "total": total,
        "counts": counts,
        "threshold": threshold,
        "warns": total >= threshold,
        "findings": result.get("findings", [])[:20],
        "truncated": bool(result.get("truncated") or total > 20),
        "skipped": False,
    }


@_wrap
async def api_source_create(proj: Project, request: Request, app: WebApp):
    content_type = request.headers.get("content-type", "").lower()
    multipart = content_type.startswith("multipart/form-data")
    upload_bytes: bytes | None = None
    upload_name: str | None = None
    if multipart:
        form = await request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise ValueError("file is required (multipart field 'file')")
        upload_bytes = bytes(await upload.read())
        upload_name = (getattr(upload, "filename", None)
                       or str(form.get("filename") or "") or "upload.txt")
        data: dict[str, Any] = {}
        for key in ("parent_id", "name", "text", "subtype",
                    "duplicate_policy", "consent_id",
                    "expected_privacy_revision", "scan_pii",
                    "draft_started_at"):
            value = form.get(key)
            if value is not None:
                data[key] = str(value)
    else:
        data = await app.body(request)
    defaults = sources_svc.get_import_defaults(proj)
    parent_id = data.get("parent_id") or None
    expected_rev = _parse_privacy_revision(
        data.get("expected_privacy_revision"))
    duplicate_policy = data.get("duplicate_policy")
    if duplicate_policy in (None, ""):
        duplicate_policy = defaults["duplicate_policy"]
    if "consent_id" in data:
        consent_id = data.get("consent_id") or None
    elif defaults["consent_policy"] == "link_existing":
        consent_id = defaults.get("consent_id")
    else:
        consent_id = None
    scan_raw = data.get("scan_pii")
    scan_requested = None if scan_raw in (None, "") else _as_bool(scan_raw)
    draft_started_at = data.get("draft_started_at")
    if draft_started_at is not None and not isinstance(draft_started_at, str):
        raise ValueError("draft_started_at must be a UTC timestamp string")
    # The request wrapper opens an outer transaction; enforce the privacy
    # generation explicitly before any import write.
    privacy_guard_svc.check_privacy(
        proj, expected_rev, draft_started_at, subject="import")
    if upload_bytes is not None:
        src = sources_svc.import_bytes(
            proj, upload_bytes, upload_name or "upload.txt", parent_id=parent_id,
            name=data.get("name"), duplicate_policy=str(duplicate_policy),
            consent_id=consent_id,
            expected_privacy_revision=expected_rev)
    elif data.get("path"):
        src = sources_svc.import_file(
            proj, data["path"], parent_id=parent_id,
            name=data.get("name"),
            duplicate_policy=str(duplicate_policy),
            consent_id=consent_id,
            expected_privacy_revision=expected_rev)
    else:
        name = data.get("name")
        text = data.get("text", "")
        if not name:
            raise ValueError("name is required")
        src = sources_svc.add_text(
            proj, name, text, parent_id=parent_id,
            subtype=data.get("subtype", "text"),
            consent_id=consent_id,
            expected_privacy_revision=expected_rev)
    result: dict[str, Any] = {"source": src}
    if isinstance(src.get("item_id"), str):
        result["consent_state"] = privacy_svc.consent_state(
            proj, src["item_id"])["state"]
    pii_scan = _import_pii_scan(proj, src, defaults, scan_requested)
    if pii_scan is not None:
        result["pii_scan"] = pii_scan
    return result


@_wrap
async def api_import_defaults_get(proj: Project, request: Request, app: WebApp):
    return {"import_defaults": sources_svc.get_import_defaults(proj)}


@_wrap
async def api_import_defaults_update(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    if not isinstance(data, dict):
        raise ValueError("request body must be an object")
    defaults = sources_svc.set_import_defaults(proj, data)
    return {"import_defaults": defaults}


def _survey_form_int(value: Any, *, name: str) -> int | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        number = int(str(value).strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if number < 0:
        raise ValueError(f"{name} must be non-negative")
    return number


async def _survey_upload_form(request: Request) -> tuple[bytes, str, Any]:
    form = await request.form()
    upload = form.get("file")
    if upload is None or not hasattr(upload, "read"):
        raise ValueError("file is required (multipart field 'file')")
    data = await upload.read()
    filename = getattr(upload, "filename", None) or form.get("filename") or "survey.csv"
    return bytes(data), str(filename), form


@_wrap
async def api_survey_inspect(proj: Project, request: Request, app: WebApp):
    data, filename, form = await _survey_upload_form(request)
    sheet_raw = form.get("sheet")
    sheet: str | int | None = None
    if sheet_raw is not None and str(sheet_raw).strip() != "":
        text = str(sheet_raw).strip()
        sheet = int(text) if text.isdigit() else text
    encoding = str(form.get("encoding") or "").strip() or None
    return datasets_svc.inspect_tabular(
        data, filename, sheet=sheet, encoding=encoding)


@_wrap
async def api_survey_import(proj: Project, request: Request, app: WebApp):
    data, filename, form = await _survey_upload_form(request)
    raw_plan = form.get("plan")
    if raw_plan is None or not str(raw_plan).strip():
        raise ValueError("plan is required (JSON form field 'plan')")
    try:
        plan = json.loads(str(raw_plan))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"plan is not valid JSON: {exc}") from exc
    sheet_raw = form.get("sheet")
    if sheet_raw is not None and str(sheet_raw).strip() != "" \
            and isinstance(plan, dict) and "sheet" not in plan:
        text = str(sheet_raw).strip()
        plan["sheet"] = int(text) if text.isdigit() else text
    if isinstance(plan, dict) and form.get("expected_privacy_revision") is not None:
        # The explicit request field wins over a plan copy.
        expected = _survey_form_int(form.get("expected_privacy_revision"),
                                    name="expected_privacy_revision")
    else:
        expected = None
    dry_run = _as_bool(form.get("dry_run"), False)
    parent_id = str(form.get("parent_id") or "").strip() or None
    return datasets_svc.import_survey(
        proj, data, filename, plan, parent_id=parent_id,
        created_by=proj.actor_id, expected_privacy_revision=expected,
        dry_run=dry_run)


@_wrap
async def api_dataset_get(proj: Project, request: Request, app: WebApp):
    source_id = request.path_params["source_id"]
    limit_raw = request.query_params.get("limit", "100")
    offset_raw = request.query_params.get("offset", "0")
    try:
        limit = int(limit_raw)
        offset = int(offset_raw)
    except ValueError as exc:
        raise ValueError("limit and offset must be integers") from exc
    return datasets_svc.get_dataset(proj, source_id, limit=limit, offset=offset)


@_wrap
async def api_dataset_grid(proj: Project, request: Request, app: WebApp):
    source_id = request.path_params["source_id"]
    try:
        limit = int(request.query_params.get("limit", "50"))
        offset = int(request.query_params.get("offset", "0"))
        column_offset = int(request.query_params.get("column_offset", "0"))
        raw_col_limit = request.query_params.get("column_limit")
        column_limit = int(raw_col_limit) if raw_col_limit not in (None, "") else None
    except ValueError as exc:
        raise ValueError(
            "limit, offset, column_offset and column_limit must be integers") from exc
    with _read_snapshot(proj):
        data = datasets_svc.dataset_grid(
            proj, source_id, limit=limit, offset=offset,
            column_offset=column_offset, column_limit=column_limit)
        data["privacy_revision"] = logbook_svc.privacy_revision(proj)
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@_wrap
async def api_source_get(proj: Project, request: Request, app: WebApp):
    sid = request.path_params["source_id"]
    with _read_snapshot(proj):
        src = sources_svc.get(proj, sid)
        if src is None:
            raise KeyError(f"source not found: {sid}")
        all_refs = coding_svc.references_for_source(proj, sid)
        refs = identity_svc.filter_references(
            proj, all_refs, _coder_query(request))
        region_rows = sources_svc.list_regions(proj, sid)
        region_map = {r["id"]: r for r in region_rows}
        for r in refs:
            r["coded_text"] = coding_svc.coded_text(proj, r)
            if r.get("region_id") and r["region_id"] in region_map:
                reg = region_map[r["region_id"]]
                r["region_start_x"] = reg["start_x"]
                r["region_kind"] = reg.get("kind")
        payload = {
            "source": src,
            "references": refs,
            "total_references": len(all_refs),
            "ai_coder": identity_svc.ai_coder_profile(proj),
            "regions": region_rows,
            "coverage": coding_svc.coverage_for_source_refs(proj, sid, refs),
            "global_coverage": coding_svc.coverage_for_source_refs(
                proj, sid, all_refs),
            "annotations": annotations_svc.list_for_item(proj, sid),
            "privacy_revision": logbook_svc.privacy_revision(proj),
        }
    return payload


@_wrap
async def api_source_update(proj: Project, request: Request, app: WebApp):
    sid = request.path_params["source_id"]
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "text", "force", "expected_privacy_revision", "draft_started_at"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    privacy_guard_svc.check_privacy(
        proj, data.get("expected_privacy_revision"),
        data.get("draft_started_at"), subject="source text")
    if "force" in data and not isinstance(data["force"], bool):
        raise ValueError("force must be a boolean")
    if "text" in data:
        text_value = data["text"]
        if not isinstance(text_value, str):
            raise ValueError("text must be a string")
        src = sources_svc.update_text(
            proj, sid, text_value, force=bool(data.get("force", False)))
    else:
        src = sources_svc.get(proj, sid)
    return {"source": src}


def _content_range(header: str, total: int) -> tuple[int, int] | None:
    """Parse a single HTTP byte range; None means invalid/unsatisfiable."""
    if not header.startswith("bytes=") or "," in header:
        return None
    spec = header[6:].strip()
    if not spec or "-" not in spec:
        return None
    start_raw, end_raw = spec.split("-", 1)
    try:
        if start_raw == "":
            suffix = int(end_raw)
            if suffix <= 0:
                return None
            start = max(0, total - suffix)
            end = total - 1
        else:
            start = int(start_raw)
            end = int(end_raw) if end_raw else total - 1
    except ValueError:
        return None
    if start < 0 or end < start or start >= total:
        return None
    return start, min(end, total - 1)


def _safe_content_disposition(fmt: str, name: str, metadata: dict[str, Any],
                              inline: bool) -> str:
    from urllib.parse import quote
    base = ""
    source_file = metadata.get("source_file")
    if isinstance(source_file, str) and source_file.strip():
        base = Path(source_file.replace("\\", "/")).name
    if not base:
        base = name or "source"
    base = re.sub(r"[\x00-\x1f\x7f\"\\/]", "_", base).strip() or "source"
    if not Path(base).suffix:
        base += sources_svc.original_extension(fmt, metadata)
    ascii_name = base.encode("ascii", "ignore").decode("ascii").strip() or "source"
    ascii_name = ascii_name.replace('"', "_")[:120]
    disposition = "inline" if inline else "attachment"
    return f'{disposition}; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(base[:200])}'


async def api_source_content(request: Request):
    """Stream a stored source original with privacy, range and safe headers."""
    app: WebApp = request.app.state.qualix
    sid = request.path_params["source_id"]
    no_store = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    proj = None
    try:
        proj = app.project(readonly=True)
        row = proj.query_one(
            "SELECT s.format, s.metadata, s.blob_sha256, s.content, s.sha256, "
            "i.name FROM sources s JOIN items i ON i.id = s.item_id "
            "WHERE s.item_id = ?", (sid,))
        if row is None:
            return JSONResponse(
                {"error": f"source not found: {sid}"}, status_code=404,
                headers=no_store)
        try:
            expected = _parse_privacy_revision(
                request.query_params.get("expected_privacy_revision")
                or request.query_params.get("rev"))
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400, headers=no_store)
        current_rev = logbook_svc.privacy_revision(proj)
        if expected is not None and expected != current_rev:
            return JSONResponse(
                {"error": "source privacy state changed; reload the source"},
                status_code=409, headers=no_store)
        fmt = str(row["format"] or "text")
        try:
            metadata = json.loads(row["metadata"] or "{}")
            if not isinstance(metadata, dict):
                metadata = {}
        except (TypeError, ValueError):
            metadata = {}
        blob_sha = row["blob_sha256"]
        raw_content = row["content"]
        content_bytes: bytes | None = None
        if blob_sha:
            total = proj.scalar(
                "SELECT size_bytes FROM source_blobs WHERE sha256 = ?",
                (blob_sha,))
            if total is None:
                return JSONResponse(
                    {"error": f"source original blob is missing: {sid}"},
                    status_code=404, headers=no_store)
            total = int(total)
            head_row = proj.query_one(
                "SELECT substr(data, 1, 32) AS head FROM source_blobs "
                "WHERE sha256 = ?", (blob_sha,))
            head = bytes(head_row["head"] or b"") if head_row else b""
        elif raw_content is not None:
            content_bytes = bytes(raw_content)
            total = len(content_bytes)
            head = content_bytes[:32]
        else:
            return JSONResponse(
                {"error": f"source has no imported file content: {sid}"},
                status_code=404, headers=no_store)
        if total <= 0:
            return JSONResponse(
                {"error": f"source original is empty: {sid}"},
                status_code=404, headers=no_store)
        mime = sources_svc.original_mime_type(fmt, metadata)
        if fmt in sources_svc.ORIGINAL_MEDIA_FORMATS:
            detected = sources_svc.sniff_media_container(fmt, head)
            if detected is not None:
                mime = detected[1]
            elif mime.endswith("/*"):
                mime = "application/octet-stream"
        previewable = fmt in sources_svc.PREVIEWABLE_FORMATS
        if not previewable:
            mime = "application/octet-stream"
        start, end = 0, total - 1
        status = 200
        range_header = request.headers.get("range")
        if range_header:
            parsed = _content_range(range_header, total)
            if parsed is None:
                return JSONResponse(
                    {"error": "unsatisfiable byte range"}, status_code=416,
                    headers={**no_store, "Content-Range": f"bytes */{total}"})
            start, end = parsed
            status = 206
        length = end - start + 1
        headers = {
            **no_store,
            "Accept-Ranges": "bytes",
            "Content-Length": str(length),
            "Content-Disposition": _safe_content_disposition(
                fmt, str(row["name"] or "source"), metadata, previewable),
        }
        if status == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{total}"

        def stream_chunks():
            project2 = None
            try:
                project2 = Project.open(app.project_path, readonly=True)
                if expected is not None \
                        and logbook_svc.privacy_revision(project2) != expected:
                    return
                if blob_sha:
                    current = project2.scalar(
                        "SELECT blob_sha256 FROM sources WHERE item_id = ?", (sid,))
                    if current != blob_sha:
                        return
                    rowid = project2.scalar(
                        "SELECT rowid FROM source_blobs WHERE sha256 = ?",
                        (blob_sha,))
                    if rowid is None:
                        return
                    if hasattr(project2.conn, "blobopen"):
                        with project2.conn.blobopen(
                                "source_blobs", "data", int(rowid),
                                readonly=True) as blob:
                            pos, remaining = start, length
                            while remaining > 0:
                                chunk = bytes(blob[pos:pos + min(1048576, remaining)])
                                if not chunk:
                                    break
                                yield chunk
                                pos += len(chunk)
                                remaining -= len(chunk)
                    else:
                        data = project2.scalar(
                            "SELECT data FROM source_blobs WHERE sha256 = ?",
                            (blob_sha,))
                        data = bytes(data or b"")
                        pos, remaining = start, length
                        while remaining > 0:
                            chunk = data[pos:pos + min(1048576, remaining)]
                            if not chunk:
                                break
                            yield chunk
                            pos += len(chunk)
                            remaining -= len(chunk)
                elif content_bytes is not None:
                    pos, remaining = start, length
                    while remaining > 0:
                        chunk = content_bytes[pos:pos + min(1048576, remaining)]
                        if not chunk:
                            break
                        yield chunk
                        pos += len(chunk)
                        remaining -= len(chunk)
            except Exception:
                return
            finally:
                if project2 is not None:
                    try:
                        project2.close()
                    except Exception:
                        pass

        return StreamingResponse(
            stream_chunks(), status_code=status, media_type=mime,
            headers=headers)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=no_store)
    finally:
        if proj is not None:
            try:
                proj.close()
            except Exception:
                pass


@_wrap
async def api_source_original_attach(proj: Project, request: Request, app: WebApp):
    sid = request.path_params["source_id"]
    content_type = request.headers.get("content-type", "").lower()
    if not content_type.startswith("multipart/form-data"):
        raise ValueError("original attachment requires multipart/form-data")
    form = await request.form()
    upload = form.get("file")
    if upload is None or not hasattr(upload, "read"):
        raise ValueError("file is required (multipart field 'file')")
    expected_rev = _parse_privacy_revision(
        form.get("expected_privacy_revision") or None)
    limit = sources_svc.original_byte_limit()
    with tempfile.TemporaryDirectory(prefix="qualix-original-") as td:
        temp_path = Path(td) / "original.bin"
        total = 0
        with temp_path.open("wb") as handle:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                if not isinstance(chunk, (bytes, bytearray)):
                    raise ValueError("uploaded file chunk must be bytes")
                total += len(chunk)
                if total > limit:
                    raise ValueError(
                        f"selected original exceeds the {limit} byte limit")
                handle.write(chunk)
        if total == 0:
            raise ValueError("selected original file is empty")
        src = sources_svc.attach_original_path(
            proj, sid, temp_path,
            filename=getattr(upload, "filename", None),
            expected_privacy_revision=expected_rev)
    return {"source": src}


# -- API: references ------------------------------------------------------

def _validate_selected_text(proj: Project, source_id: str, start_x: int,
                            length_x: int, selected_text: Any,
                            *, region_id: str | None = None) -> None:
    """Reject coding requests whose passage no longer matches the stored text."""
    if selected_text is None:
        return
    if not isinstance(selected_text, str):
        raise ValueError("selected_text must be a string")
    if region_id is not None:
        region = sources_svc.get_region(proj, region_id)
        if region is None:
            raise ValueError("region not found")
        if region["source_id"] != source_id:
            raise ValueError("region does not belong to this source")
        text = region.get("text") or ""
    else:
        text = sources_svc.get_text(proj, source_id)
    if (start_x < 0 or length_x <= 0 or start_x + length_x > len(text)
            or text[start_x:start_x + length_x] != selected_text):
        raise ConflictError(
            "source text changed; reload and reselect the passage")


@_wrap
async def api_reference_create(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    allowed = {"code_id", "source_id", "start_x", "length_x", "region_id",
               "ref_type", "allow_duplicate", "created_by",
               "expected_privacy_revision", "draft_started_at",
               "selected_text"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    if "expected_privacy_revision" in data or "draft_started_at" in data:
        privacy_guard_svc.check_privacy(
            proj, data.get("expected_privacy_revision"),
            data.get("draft_started_at"), subject="coding")
    for key in ("code_id", "source_id"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise ValueError(f"{key} must be a non-empty string")
    for key in ("start_x", "length_x"):
        if key not in data:
            raise ValueError(f"{key} is required")
        value = data[key]
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{key} must be an integer")
    allow_duplicate = data.get("allow_duplicate", False)
    if not isinstance(allow_duplicate, bool):
        raise ValueError("allow_duplicate must be a boolean")
    region_id = data.get("region_id") or None
    if region_id is not None and not isinstance(region_id, str):
        raise ValueError("region_id must be a string")
    ref_type = data.get("ref_type") or "coding"
    if not isinstance(ref_type, str):
        raise ValueError("ref_type must be a string")
    created_by = data.get("created_by")
    if created_by is not None and not isinstance(created_by, str):
        raise ValueError("created_by must be a string")
    if created_by is not None and proj.query_one(
            "SELECT 1 FROM users WHERE id = ?", (created_by,)) is None:
        raise ValueError(f"created_by user not found: {created_by!r}")
    _validate_selected_text(
        proj, data["source_id"], data["start_x"], data["length_x"],
        data.get("selected_text"), region_id=region_id)
    result = coding_svc.assign_reference(
        proj, data["code_id"], data["source_id"],
        data["start_x"], data["length_x"],
        region_id=region_id, ref_type=ref_type, created_by=created_by,
        on_duplicate="allow" if allow_duplicate else "ignore",
    )
    ref = result["reference"]
    ref["coded_text"] = coding_svc.coded_text(proj, ref)
    return {"reference": ref, "duplicate": result["duplicate"]}


@_wrap
async def api_reference_update(proj: Project, request: Request, app: WebApp):
    ref_id = request.path_params["reference_id"]
    data = await app.body(request)
    allowed = {"start_x", "length_x", "code_id", "created_by",
               "expected_code_id", "expected_start_x",
               "expected_length_x", "selected_text"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    resize = "start_x" in data or "length_x" in data
    recode = "code_id" in data
    if not resize and not recode:
        raise ValueError("provide start_x/length_x and/or code_id")
    if resize:
        for key in ("start_x", "length_x"):
            if key not in data:
                raise ValueError(f"{key} is required when resizing")
            value = data[key]
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{key} must be an integer")
    if recode:
        code_id = data["code_id"]
        if not isinstance(code_id, str) or not code_id.strip():
            raise ValueError("code_id must be a non-empty string")
    created_by = data.get("created_by")
    if created_by is not None:
        if not isinstance(created_by, str) or not created_by.strip():
            raise ValueError("created_by must be a non-empty string")
        if proj.query_one("SELECT 1 FROM users WHERE id = ?",
                          (created_by,)) is None:
            raise ValueError(f"created_by user not found: {created_by!r}")
    current_ref = coding_svc.get_reference(proj, ref_id)
    if current_ref is None:
        raise KeyError(f"reference not found: {ref_id}")
    if data.get("expected_code_id") is not None \
            and current_ref.get("code_id") != data.get("expected_code_id"):
        raise ConflictError("reference changed; reload before editing")
    if ("expected_start_x" in data
            and current_ref.get("start_x") != data.get("expected_start_x")) \
            or ("expected_length_x" in data
                and current_ref.get("length_x") != data.get("expected_length_x")):
        raise ConflictError("reference changed; reload before editing")
    if data.get("selected_text") is not None and resize \
            and not current_ref.get("region_id"):
        # Validate the snapshot the editor started from (the original span),
        # not the newly requested offsets, so a valid resize to a different
        # passage succeeds while a concurrently rewritten passage is rejected.
        old_start = data.get("expected_start_x")
        old_len = data.get("expected_length_x")
        if old_start is None:
            old_start = int(current_ref.get("start_x") or 0)
        if old_len is None:
            old_len = int(current_ref.get("length_x") or 0)
        _validate_selected_text(
            proj, current_ref["source_id"], int(old_start), int(old_len),
            data.get("selected_text"), region_id=current_ref.get("region_id"))
    with proj.transaction():
        with audit_svc.command_group(
                proj, "reference.update", target_id=ref_id):
            if resize:
                coding_svc.update_reference(
                    proj, ref_id, start_x=data["start_x"],
                    length_x=data["length_x"])
            if recode:
                coding_svc.recode_reference(
                    proj, ref_id, data["code_id"], created_by=created_by)
    ref = coding_svc.get_reference(proj, ref_id)
    if ref is None:
        raise KeyError(f"reference not found: {ref_id}")
    ref["coded_text"] = coding_svc.coded_text(proj, ref)
    return {"reference": ref}


@_wrap
async def api_reference_batch(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    allowed = {"code_ids", "source_id", "start_x", "length_x", "region_id",
               "ref_type", "allow_duplicate", "created_by",
               "expected_privacy_revision", "draft_started_at",
               "selected_text", "whole_source"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    if "expected_privacy_revision" in data or "draft_started_at" in data:
        privacy_guard_svc.check_privacy(
            proj, data.get("expected_privacy_revision"),
            data.get("draft_started_at"), subject="coding")
    code_ids = data.get("code_ids")
    if not isinstance(code_ids, list) or not code_ids:
        raise ValueError("code_ids must be a non-empty list")
    for cid in code_ids:
        if not isinstance(cid, str) or not cid.strip():
            raise ValueError("code_ids must contain non-empty strings")
    source_id = data.get("source_id")
    if not isinstance(source_id, str) or not source_id.strip():
        raise ValueError("source_id must be a non-empty string")
    for key in ("start_x", "length_x"):
        if key not in data:
            raise ValueError(f"{key} is required")
        value = data[key]
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{key} must be an integer")
    allow_duplicate = data.get("allow_duplicate", False)
    if not isinstance(allow_duplicate, bool):
        raise ValueError("allow_duplicate must be a boolean")
    region_id = data.get("region_id") or None
    if region_id is not None and not isinstance(region_id, str):
        raise ValueError("region_id must be a string")
    ref_type = data.get("ref_type") or "coding"
    if not isinstance(ref_type, str):
        raise ValueError("ref_type must be a string")
    created_by = data.get("created_by")
    if created_by is not None:
        if not isinstance(created_by, str) or not created_by.strip():
            raise ValueError("created_by must be a non-empty string")
        if proj.query_one("SELECT 1 FROM users WHERE id = ?",
                          (created_by,)) is None:
            raise ValueError(f"created_by user not found: {created_by!r}")
    _validate_selected_text(
        proj, source_id, data["start_x"], data["length_x"],
        data.get("selected_text"), region_id=region_id)
    if data.get("whole_source"):
        text = sources_svc.get_text(proj, source_id) or ""
        if (data["start_x"] != 0 or data["length_x"] != len(text)):
            raise ConflictError(
                "source text changed; reload before coding the whole source")
    result = coding_svc.assign_many(
        proj, code_ids, source_id, data["start_x"], data["length_x"],
        region_id=region_id, ref_type=ref_type, created_by=created_by,
        on_duplicate="allow" if allow_duplicate else "ignore",
    )
    for item in result["references"]:
        item["reference"]["coded_text"] = coding_svc.coded_text(
            proj, item["reference"])
    return result


@_wrap
async def api_reference_in_vivo(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    allowed = {"name", "source_id", "start_x", "length_x", "parent_id",
               "code_ids", "created_by", "expected_privacy_revision",
               "draft_started_at", "reuse_existing", "selected_text"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a non-empty string")
    source_id = data.get("source_id")
    if not isinstance(source_id, str) or not source_id.strip():
        raise ValueError("source_id must be a non-empty string")
    for key in ("start_x", "length_x"):
        if key not in data:
            raise ValueError(f"{key} is required")
        value = data[key]
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{key} must be an integer")
    parent_id = data.get("parent_id")
    if parent_id is not None and (not isinstance(parent_id, str)
                                  or not parent_id.strip()):
        raise ValueError("parent_id must be a non-empty string or null")
    code_ids = data.get("code_ids", [])
    if not isinstance(code_ids, list):
        raise ValueError("code_ids must be a list of code ids")
    created_by = data.get("created_by")
    if created_by is not None:
        if not isinstance(created_by, str) or not created_by.strip():
            raise ValueError("created_by must be a non-empty string")
        if proj.query_one("SELECT 1 FROM users WHERE id = ?",
                          (created_by,)) is None:
            raise ValueError(f"created_by user not found: {created_by!r}")
    reuse_existing = data.get("reuse_existing", True)
    if not isinstance(reuse_existing, bool):
        raise ValueError("reuse_existing must be a boolean")
    _validate_selected_text(
        proj, source_id, data["start_x"], data["length_x"],
        data.get("selected_text"))
    result = coding_svc.create_code_and_assign(
        proj, name, source_id, data["start_x"], data["length_x"],
        parent_id=parent_id, code_ids=code_ids, created_by=created_by,
        expected_privacy_revision=data.get("expected_privacy_revision"),
        draft_started_at=data.get("draft_started_at"),
        reuse_existing=reuse_existing,
    )
    for item in result["references"]:
        item["reference"]["coded_text"] = coding_svc.coded_text(
            proj, item["reference"])
    return result


@_wrap
async def api_coding_prefs(proj: Project, request: Request, app: WebApp):
    params = request.query_params
    unknown = sorted(set(params.keys()) - {"user_id", "recent_limit"})
    if unknown:
        raise ValueError(
            "unknown query parameter(s): " + ", ".join(unknown))
    user_id = params.get("user_id") or None
    recent_limit = 20
    if "recent_limit" in params:
        try:
            recent_limit = int(params["recent_limit"])
        except ValueError as exc:
            raise ValueError("recent_limit must be an integer 1..100") from exc
    with _read_snapshot(proj):
        payload = coding_svc.get_prefs(
            proj, user_id=user_id, recent_limit=recent_limit)
        payload["privacy_revision"] = logbook_svc.privacy_revision(proj)
    return payload


@_wrap
async def api_coding_recent(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {"code_ids", "user_id"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    code_ids = data.get("code_ids")
    if not isinstance(code_ids, list) or any(
            not isinstance(cid, str) for cid in code_ids):
        raise ValueError("code_ids must be a list of strings")
    user_id = data.get("user_id")
    if user_id is not None and (not isinstance(user_id, str)
                                or not user_id.strip()):
        raise ValueError("user_id must be a non-empty string or null")
    coding_svc.record_recent(proj, code_ids, user_id=user_id)
    return coding_svc.get_prefs(proj, user_id=user_id)


@_wrap
async def api_coding_favorite(proj: Project, request: Request, app: WebApp):
    code_id = request.path_params["code_id"]
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {"favorite", "ordinal", "user_id"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    favorite = data.get("favorite")
    if favorite is not None and not isinstance(favorite, bool):
        raise ValueError("favorite must be a boolean or null")
    ordinal = data.get("ordinal")
    if ordinal is not None and (isinstance(ordinal, bool)
                                or not isinstance(ordinal, int)
                                or ordinal < 0):
        raise ValueError("ordinal must be a non-negative integer")
    user_id = data.get("user_id")
    if user_id is not None and (not isinstance(user_id, str)
                                or not user_id.strip()):
        raise ValueError("user_id must be a non-empty string or null")
    return coding_svc.toggle_favorite(
        proj, code_id, favorite=favorite, user_id=user_id, ordinal=ordinal)


@_wrap
async def api_coding_shortcut(proj: Project, request: Request, app: WebApp):
    raw_slot = request.path_params["slot"]
    if not raw_slot.isdigit():
        raise ValueError("slot must be an integer 1..9")
    slot = int(raw_slot)
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {"code_id", "user_id"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    if "code_id" not in data:
        raise ValueError("code_id is required (string or null)")
    code_id = data["code_id"]
    if code_id is not None and (not isinstance(code_id, str)
                                or not code_id.strip()):
        raise ValueError("code_id must be a non-empty string or null")
    user_id = data.get("user_id")
    if user_id is not None and (not isinstance(user_id, str)
                                or not user_id.strip()):
        raise ValueError("user_id must be a non-empty string or null")
    return coding_svc.set_code_shortcut(
        proj, slot, code_id, user_id=user_id)


@_wrap
async def api_reference_delete(proj: Project, request: Request, app: WebApp):
    ref_id = request.path_params["reference_id"]
    ref = coding_svc.get_reference(proj, ref_id)
    if ref is not None:
        expected_code = request.query_params.get("expected_code_id")
        if expected_code is not None and ref.get("code_id") != expected_code:
            raise ConflictError(
                "reference changed; reload before removing")
        for param, key in (("expected_start_x", "start_x"),
                           ("expected_length_x", "length_x")):
            raw = request.query_params.get(param)
            if raw is None:
                continue
            try:
                expected_val = int(raw)
            except ValueError as exc:
                raise ValueError(f"{param} must be an integer") from exc
            if int(ref.get(key) or 0) != expected_val:
                raise ConflictError(
                    "reference changed; reload before removing")
    ok = coding_svc.delete_reference(proj, ref_id)
    return {"deleted": ok}


@_wrap
async def api_codes_summary(proj: Project, request: Request, app: WebApp):
    with _read_snapshot(proj):
        summary = coding_svc.code_summary(proj)
        tree = viz_svc.hierarchy_data(proj)
        revision = logbook_svc.privacy_revision(proj)
    return {"codes": summary, "hierarchy": tree,
            "privacy_revision": revision}


@_wrap
async def api_code_refs(proj: Project, request: Request, app: WebApp):
    cid = request.path_params["code_id"]
    coder = _coder_query(request)
    item = items_svc.require(proj, cid)
    all_refs = coding_svc.references_for_code(proj, cid)
    refs = identity_svc.filter_references(proj, all_refs, coder)
    for r in refs:
        r["coded_text"] = coding_svc.coded_text(proj, r)
    subtree_ids = [
        i for i in items_svc.subtree_ids(proj, cid)
        if (items_svc.get(proj, i) or {}).get("type") == "code"]
    ph = ",".join("?" for _ in subtree_ids)
    rollup_all = [dict(r) for r in proj.query(
        """SELECT r.*, s.name AS source_name, s.hierarchical_name AS source_path
           FROM coding_references r JOIN items s ON s.id = r.source_id
           WHERE r.code_id IN (""" + ph + """)
           ORDER BY s.hierarchical_name, r.start_x""", subtree_ids)]
    rollup_refs = identity_svc.filter_references(proj, rollup_all, coder)
    tree = codebook_svc.tree(proj, coder=coder)
    node = next((n for n in tree["flat"] if n["id"] == cid), None)
    counts = node["counts"] if node is not None else None
    properties = {
        "id": item["id"], "name": item["name"],
        "path": item.get("hierarchical_name") or item["name"],
        "description": item.get("description") or "",
        "nickname": item.get("nickname") or "",
        "role": item.get("code_role") or "theme",
        "aggregate": bool(item.get("aggregate")),
        "color_argb": item.get("color_argb"),
        "system": bool(item.get("system")),
        "readonly": bool(item.get("readonly")),
        "created_at": item.get("created_at"),
        "modified_at": item.get("modified_at"),
    }
    return {"code": item, "references": refs,
            "total_references": len(all_refs),
            "ai_coder": identity_svc.ai_coder_profile(proj),
            "coverage": coding_svc.coverage_for_code_refs(proj, cid, refs),
            "global_coverage": coding_svc.coverage_for_code_refs(
                proj, cid, all_refs),
            "rollup_coverage": coding_svc.coverage_for_code_refs(
                proj, cid, rollup_refs, include_children=True),
            "rollup_global_coverage": coding_svc.coverage_for_code_refs(
                proj, cid, rollup_all, include_children=True),
            "counts": counts,
            "properties": properties}


@_wrap
async def api_code_move(proj: Project, request: Request, app: WebApp):
    code_id = request.path_params["code_id"]
    data = await app.body(request)
    allowed = {"parent_id", "before", "after"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    for key in allowed:
        value = data.get(key)
        if value is not None and (not isinstance(value, str)
                                  or not value.strip()):
            raise ValueError(f"{key} must be a non-empty string or null")
    return {"item": codebook_svc.move_code(
        proj, code_id,
        parent_id=(data.get("parent_id") or None),
        before=(data.get("before") or None),
        after=(data.get("after") or None))}


@_wrap
async def api_codebook_tree(proj: Project, request: Request, app: WebApp):
    params = request.query_params
    unknown = sorted(set(params.keys()) - {
        "include_folders", "coder", "sort", "include_empty"})
    if unknown:
        raise ValueError(
            "unknown query parameter(s): " + ", ".join(unknown))

    def parse_bool(name: str, default: bool) -> bool:
        if name not in params:
            return default
        value = params.get(name, "").lower()
        if value not in ("true", "false", "1", "0"):
            raise ValueError(f"{name} must be true or false")
        return value in ("true", "1")

    sort = params.get("sort", "path")
    coder = _coder_query(request)
    with _read_snapshot(proj):
        return codebook_svc.tree(
            proj,
            include_folders=parse_bool("include_folders", True),
            coder=coder, sort=sort,
            include_empty=parse_bool("include_empty", True))


@_wrap
async def api_code_dependencies(proj: Project, request: Request, app: WebApp):
    cid = request.path_params["code_id"]
    params = request.query_params
    unknown = sorted(set(params.keys()) - {"include_children", "detail_limit"})
    if unknown:
        raise ValueError(
            "unknown query parameter(s): " + ", ".join(unknown))
    include_children = params.get("include_children", "false").lower()
    if include_children not in ("true", "false", "1", "0"):
        raise ValueError("include_children must be true or false")
    return codebook_svc.dependencies(
        proj, [cid], include_children=include_children in ("true", "1"))


@_wrap
async def api_codebook_export(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    allowed = {"format", "scope_ids", "counts", "include_empty", "redaction"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    fmt = data.get("format")
    if not isinstance(fmt, str) or not fmt.strip():
        raise ValueError("format is required")
    scope_ids = data.get("scope_ids")
    if scope_ids is not None and not isinstance(scope_ids, list):
        raise ValueError("scope_ids must be a list of ids or null")
    include_empty = data.get("include_empty", True)
    if not isinstance(include_empty, bool):
        raise ValueError("include_empty must be a boolean")
    result = codebook_io_svc.build_codebook_export(
        proj, fmt, scope_ids=scope_ids, counts=data.get("counts", "both"),
        include_empty=include_empty, redaction=data.get("redaction", "none"))
    headers = {
        "Content-Disposition": f'attachment; filename="{result.filename}"',
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if result.warnings:
        headers["X-Qualix-Codebook-Warnings"] = json.dumps(result.warnings)
    return Response(content=result.data, media_type=result.media_type,
                    headers=headers)


def _codebook_import_fields(data: dict, *, apply: bool) -> dict:
    allowed = {"content", "format", "filename", "on_conflict", "skip_invalid"}
    if apply:
        allowed |= {"expected_fingerprint", "expected_privacy_revision",
                    "draft_started_at", "user_id"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    content = data.get("content")
    if not isinstance(content, str):
        raise ValueError("content must be a string")
    fmt = data.get("format", "auto")
    if not isinstance(fmt, str):
        raise ValueError("format must be a string")
    filename = data.get("filename")
    if filename is not None and not isinstance(filename, str):
        raise ValueError("filename must be a string or null")
    on_conflict = data.get("on_conflict", "reuse")
    if not isinstance(on_conflict, str):
        raise ValueError("on_conflict must be a string")
    skip_invalid = data.get("skip_invalid", False)
    if not isinstance(skip_invalid, bool):
        raise ValueError("skip_invalid must be a boolean")
    return {"content": content, "format": fmt, "filename": filename,
            "on_conflict": on_conflict, "skip_invalid": skip_invalid}


@_wrap
async def api_codebook_import_preview(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    fields = _codebook_import_fields(data, apply=False)
    return codebook_io_svc.preview_codebook_import(
        proj, fields["content"], fields["format"],
        filename=fields["filename"], on_conflict=fields["on_conflict"],
        skip_invalid=fields["skip_invalid"])


@_wrap
async def api_codebook_import(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    fields = _codebook_import_fields(data, apply=True)
    fingerprint = data.get("expected_fingerprint")
    if fingerprint is not None and (not isinstance(fingerprint, str)
                                    or not fingerprint.strip()):
        raise ValueError("expected_fingerprint must be a non-empty string or null")
    user_id = data.get("user_id")
    if user_id is not None:
        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError("user_id must be a non-empty string or null")
        if proj.query_one("SELECT 1 FROM users WHERE id = ?",
                          (user_id,)) is None:
            raise ValueError(f"user_id not found: {user_id!r}")
    expected_rev = data.get("expected_privacy_revision")
    if expected_rev is not None and (isinstance(expected_rev, bool)
                                     or not isinstance(expected_rev, int)
                                     or expected_rev < 0):
        raise ValueError(
            "expected_privacy_revision must be a non-negative integer")
    draft = data.get("draft_started_at")
    if draft is not None and not isinstance(draft, str):
        raise ValueError("draft_started_at must be a UTC timestamp string")
    return codebook_io_svc.import_codebook(
        proj, fields["content"], fields["format"],
        filename=fields["filename"], on_conflict=fields["on_conflict"],
        skip_invalid=fields["skip_invalid"],
        expected_fingerprint=fingerprint,
        expected_privacy_revision=expected_rev, draft_started_at=draft,
        user_id=user_id)


@_wrap
async def api_codebook_delete_preview(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    allowed = {"code_id", "strategy", "reassign_to", "child_conflict"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    code_id = data.get("code_id")
    if not isinstance(code_id, str) or not code_id.strip():
        raise ValueError("code_id must be a non-empty string")
    strategy = data.get("strategy", "delete_subtree")
    child_conflict = data.get("child_conflict", "fail")
    reassign_to = data.get("reassign_to")
    if reassign_to is not None and (
            not isinstance(reassign_to, str) or not reassign_to.strip()):
        raise ValueError("reassign_to must be a non-empty string or null")
    return codebook_svc.preview_delete(
        proj, code_id.strip(), strategy=strategy,
        reassign_to=reassign_to, child_conflict=child_conflict)


@_wrap
async def api_code_update(proj: Project, request: Request, app: WebApp):
    code_id = request.path_params["code_id"]
    data = await app.body(request)
    allowed = {"name", "description", "nickname", "color_argb",
               "aggregate", "role", "code_role",
               "expected_privacy_revision", "draft_started_at"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    if not data:
        raise ValueError("at least one field must be provided")
    privacy_guard_svc.check_privacy(
        proj, data.get("expected_privacy_revision"),
        data.get("draft_started_at"), subject="code properties")
    kwargs: dict[str, Any] = {}
    for key in ("name", "description", "nickname", "role", "code_role"):
        if key in data:
            kwargs[key] = data[key]
    if "aggregate" in data:
        value = data["aggregate"]
        if value is not None and not isinstance(value, bool):
            raise ValueError("aggregate must be a boolean")
        kwargs["aggregate"] = value
    if "color_argb" in data:
        value = data["color_argb"]
        if value is not None and (isinstance(value, bool)
                or not isinstance(value, int)):
            raise ValueError("color_argb must be an integer 0..4294967295")
        kwargs["color_argb"] = value
    result = coding_svc.update_code(proj, code_id, **kwargs)
    return {"code": result}


@_wrap
async def api_codebook_split_preview(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    allowed = {"code_id", "new_codes", "mode", "default", "parent_id",
               "page", "page_size"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    code_id = data.get("code_id")
    if not isinstance(code_id, str) or not code_id.strip():
        raise ValueError("code_id must be a non-empty string")
    parent_id = data.get("parent_id")
    if parent_id is not None and (not isinstance(parent_id, str)
                                  or not parent_id.strip()):
        raise ValueError("parent_id must be a non-empty string or null")
    mode = data.get("mode", "category")
    default = data.get("default")
    return codebook_svc.preview_split(
        proj, code_id, data.get("new_codes"), mode=mode, default=default,
        parent_id=parent_id, page=data.get("page", 1),
        page_size=data.get("page_size", 200))


@_wrap
async def api_codebook_split_apply(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    allowed = {"code_id", "new_codes", "mode", "default", "assignments",
               "copy_description", "parent_id", "expected_fingerprint",
               "expected_privacy_revision", "draft_started_at", "user_id"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    code_id = data.get("code_id")
    if not isinstance(code_id, str) or not code_id.strip():
        raise ValueError("code_id must be a non-empty string")
    parent_id = data.get("parent_id")
    if parent_id is not None and (not isinstance(parent_id, str)
                                  or not parent_id.strip()):
        raise ValueError("parent_id must be a non-empty string or null")
    fingerprint = data.get("expected_fingerprint")
    if fingerprint is not None and (not isinstance(fingerprint, str)
                                    or not fingerprint.strip()):
        raise ValueError("expected_fingerprint must be a non-empty string or null")
    user_id = data.get("user_id")
    if user_id is not None and (not isinstance(user_id, str)
                                or not user_id.strip()):
        raise ValueError("user_id must be a non-empty string or null")
    mode = data.get("mode", "category")
    default = data.get("default")
    return codebook_svc.split_code(
        proj, code_id, data.get("new_codes"), mode=mode, default=default,
        assignments=data.get("assignments"),
        copy_description=data.get("copy_description", False),
        parent_id=parent_id, expected_fingerprint=fingerprint,
        expected_privacy_revision=data.get("expected_privacy_revision"),
        draft_started_at=data.get("draft_started_at"), user_id=user_id)


@_wrap
async def api_code_delete(proj: Project, request: Request, app: WebApp):
    code_id = request.path_params["code_id"]
    params = request.query_params
    allowed = {"strategy", "reassign_to", "child_conflict",
               "update_autonomy_policy", "fingerprint"}
    unknown = sorted(set(params.keys()) - allowed)
    if unknown:
        raise ValueError(
            "unknown query parameter(s): " + ", ".join(unknown))
    strategy = params.get("strategy", "delete_subtree")
    child_conflict = params.get("child_conflict", "fail")
    reassign_to = params.get("reassign_to") or None
    policy_flag = params.get("update_autonomy_policy", "false").lower()
    if policy_flag not in ("true", "false", "1", "0"):
        raise ValueError("update_autonomy_policy must be true or false")
    fingerprint = params.get("fingerprint") or None
    return codebook_svc.delete_code(
        proj, code_id, strategy=strategy, child_conflict=child_conflict,
        reassign_to=reassign_to, update_dependents=True,
        update_autonomy_policy=policy_flag in ("true", "1"),
        expected_fingerprint=fingerprint)


# -- API: annotations -----------------------------------------------------

@_wrap
async def api_annotation_create(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    allowed = {"item_id", "text", "region_id", "start_x", "length_x",
               "created_by", "expected_privacy_revision",
               "draft_started_at", "selected_text"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    privacy_guard_svc.check_privacy(
        proj, data.get("expected_privacy_revision"),
        data.get("draft_started_at"), subject="annotation")
    item_id = data.get("item_id")
    if not isinstance(item_id, str) or not item_id.strip():
        raise ValueError("item_id must be a non-empty string")
    region_id = data.get("region_id") or None
    start_x = int(data.get("start_x", 0))
    length_x = int(data.get("length_x", 0))
    if region_id is None and data.get("selected_text") is not None:
        _validate_selected_text(proj, item_id, start_x, length_x,
                                data.get("selected_text"))
    ann = annotations_svc.create(
        proj, item_id, data.get("text", ""),
        region_id=region_id,
        start_x=start_x,
        length_x=length_x,
        created_by=data.get("created_by"),
    )
    return {"annotation": ann}


@_wrap
async def api_annotation_update(proj: Project, request: Request, app: WebApp):
    aid = request.path_params["annotation_id"]
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "text", "start_x", "length_x", "expected_privacy_revision",
        "draft_started_at"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    privacy_guard_svc.check_privacy(
        proj, data.get("expected_privacy_revision"),
        data.get("draft_started_at"), subject="annotation")
    ann = annotations_svc.update(
        proj, aid,
        text=data.get("text") if "text" in data else None,
        start_x=int(data["start_x"]) if "start_x" in data else None,
        length_x=int(data["length_x"]) if "length_x" in data else None,
    )
    return {"annotation": ann}


@_wrap
async def api_annotation_delete(proj: Project, request: Request, app: WebApp):
    ok = annotations_svc.delete(proj, request.path_params["annotation_id"])
    return {"deleted": ok}


# -- API: queries ---------------------------------------------------------

@_wrap
async def api_text_search(proj: Project, request: Request, app: WebApp):
    q = request.query_params.get("q", "")
    mode = request.query_params.get("mode", "all")
    match_case = request.query_params.get("match_case") == "1"
    whole_words = request.query_params.get("whole_words", "1") == "1"
    wildcards = request.query_params.get("wildcards") == "1"
    scope_ids = request.query_params.get("scope")
    scope = [s for s in scope_ids.split(",") if s] if scope_ids else None
    include_children = request.query_params.get("include_children", "1") != "0"
    raw_max = request.query_params.get("max_hits")
    max_hits = 5000
    if raw_max is not None:
        try:
            max_hits = int(raw_max)
        except ValueError as exc:
            raise ValueError("max_hits must be an integer") from exc
        if not 1 <= max_hits <= 50_000:
            raise ValueError("max_hits must be between 1 and 50000")
    return search_svc.text_search(
        proj, q, mode=mode, match_case=match_case, whole_words=whole_words,
        wildcards=wildcards, scope_ids=scope,
        include_children=include_children, max_hits=max_hits,
    )


@_wrap
async def api_word_frequency(proj: Project, request: Request, app: WebApp):
    min_len = int(request.query_params.get("min_length", "1") or 1)
    use_stop = request.query_params.get("stop_words", "1") == "1"
    scope_ids = request.query_params.get("scope")
    scope = [s for s in scope_ids.split(",") if s] if scope_ids else None
    return search_svc.word_frequency(
        proj, scope_ids=scope, min_length=min_len, use_stop_words=use_stop,
    )


@_wrap
async def api_coding_query(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    return queries_svc.coding_query(proj, data.get("criteria", {}),
                                    scope_ids=data.get("scope_ids"))


def _matrix_scope_arg(data: dict[str, Any]) -> list[str] | None:
    if "scope_ids" not in data or data.get("scope_ids") is None:
        return None
    scope_ids = data["scope_ids"]
    if not isinstance(scope_ids, list):
        raise ValueError("scope_ids must be an array of item ids")
    if not scope_ids:
        raise ValueError("scope_ids must not be empty; omit to run unscoped")
    return scope_ids


def _validate_save_block(save: Any) -> dict[str, Any]:
    if not isinstance(save, dict):
        raise ValueError("save must be an object with a name")
    unknown = sorted(set(save.keys()) - {"name", "description", "parent_id"})
    if unknown:
        raise ValueError(f"unknown save field(s): {', '.join(unknown)}")
    name = save.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a non-empty string")
    if len(name.strip()) > 200:
        raise ValueError("name must be <= 200 characters")
    description = save.get("description", "")
    if description is None:
        description = ""
    if not isinstance(description, str):
        raise ValueError("description must be a string")
    parent_id = save.get("parent_id")
    if parent_id is not None and (
            not isinstance(parent_id, str) or not parent_id.strip()):
        raise ValueError("parent_id must be a non-empty string")
    return {"name": name.strip(), "description": description,
            "parent_id": parent_id}


@_wrap
async def api_matrix_query(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "rows", "columns", "scope_ids", "count", "transform", "coefficient",
        "save"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    scope_ids = _matrix_scope_arg(data)
    raw_cfg = {
        "rows": data.get("rows"), "columns": data.get("columns"),
        "count": data.get("count", "references"),
        "transform": "none",
        "coefficient": data.get("coefficient"),
        "scope_ids": scope_ids,
    }
    cfg = queries_svc.validate_matrix_config(proj, raw_cfg)
    transform = data.get("transform", "none")
    if transform is None:
        transform = "none"
    if transform not in queries_svc.MATRIX_TRANSFORMS:
        raise ValueError(
            "transform must be one of: "
            + ", ".join(queries_svc.MATRIX_TRANSFORMS))
    result = queries_svc.matrix_coding(
        proj, cfg["rows"], cfg["columns"], scope_ids=cfg["scope_ids"],
        count=cfg["count"], transform=transform)
    if "save" in data and data["save"] is not None:
        save = _validate_save_block(data["save"])
        stored_cfg = {**cfg, "transform": transform}
        item = matrices_svc.save(
            proj, save["name"], matrix_type="coding", config=stored_cfg,
            layout={"transform": transform, "transpose": False,
                    "show_totals": True},
            data=result, parent_id=save["parent_id"],
            description=save["description"],
        )
        result["matrix_id"] = item["item_id"]
    return result


@_wrap
async def api_crosstab(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    if "row_attribute_id" in data or "col_attribute_id" in data:
        unknown = sorted(set(data.keys()) - {
            "row_attribute_id", "col_attribute_id", "row_values",
            "col_values"})
        if unknown:
            raise ValueError(
                f"unknown request field(s): {', '.join(unknown)}")
        if "row_attribute_id" not in data or "col_attribute_id" not in data:
            raise ValueError(
                "row_attribute_id and col_attribute_id are required")
        return queries_svc.crosstab(
            proj, data["row_attribute_id"], data["col_attribute_id"],
            row_values=data.get("row_values"),
            col_values=data.get("col_values"))
    unknown = sorted(set(data.keys()) - {
        "rows", "columns", "scope_ids", "count", "include_unassigned",
        "transform", "save"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    scope_ids = _matrix_scope_arg(data)
    raw_cfg = {
        "rows": data.get("rows"), "columns": data.get("columns"),
        "count": data.get("count"),
        "transform": "none",
        "include_unassigned": data.get("include_unassigned", False),
        "scope_ids": scope_ids,
    }
    cfg = queries_svc.validate_crosstab_config(proj, raw_cfg)
    transform = data.get("transform", "none")
    if transform is None:
        transform = "none"
    if transform not in queries_svc.MATRIX_TRANSFORMS:
        raise ValueError(
            "transform must be one of: "
            + ", ".join(queries_svc.MATRIX_TRANSFORMS))
    result = queries_svc.crosstab_matrix(
        proj, data.get("rows"), data.get("columns"),
        scope_ids=cfg["scope_ids"], count=cfg["count"],
        include_unassigned=cfg["include_unassigned"], transform=transform)
    if "save" in data and data["save"] is not None:
        save = _validate_save_block(data["save"])
        # Persist the original dynamic axis definitions (e.g. kind=attribute
        # without an explicit value list) so reruns re-expand new values.
        stored_cfg = {**cfg, "rows": data.get("rows"),
                      "columns": data.get("columns"), "transform": transform}
        item = matrices_svc.save(
            proj, save["name"], matrix_type="crosstab", config=stored_cfg,
            layout={"transform": transform, "transpose": False,
                    "show_totals": True},
            data=result, parent_id=save["parent_id"],
            description=save["description"],
        )
        result["matrix_id"] = item["item_id"]
    return result


@_wrap
async def api_coding_comparison(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "code_a", "code_b", "by_user", "source_ids", "include_children"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    include_children = data.get("include_children", False)
    if not isinstance(include_children, bool):
        raise ValueError("include_children must be a boolean")
    return queries_svc.coding_comparison(
        proj, data["code_a"], data["code_b"],
        by_user=_as_bool(data.get("by_user")),
        source_ids=data.get("source_ids"),
        include_children=include_children,
    )


@_wrap
async def api_qql_query(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(
        set(data.keys()) - {"expression", "scope_ids", "parse_only"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    if "expression" not in data or not isinstance(data["expression"], str):
        raise ValueError("expression must be a string")
    if "parse_only" in data and not isinstance(data["parse_only"], bool):
        raise ValueError("parse_only must be a boolean")
    scope_ids = data.get("scope_ids") if "scope_ids" in data else None
    if "scope_ids" in data:
        if not isinstance(scope_ids, list) or any(
                not isinstance(s, str) or not s.strip() for s in scope_ids):
            raise ValueError("scope_ids must be an array of non-empty strings")
    if data.get("parse_only"):
        return qql_svc.parse_only_qql(
            proj, data["expression"], scope_ids=scope_ids)
    return qql_svc.evaluate_qql(
        proj, data["expression"], scope_ids=scope_ids)


@_wrap
async def api_qql_help(proj: Project, request: Request, app: WebApp):
    return qql_svc.QQL_HELP


def _ai_text_json(data: Any) -> JSONResponse:
    return JSONResponse(data, headers=_LOGBOOK_JSON_HEADERS)


def _query_one_str(request: Request, key: str) -> str | None:
    values = request.query_params.getlist(key)
    if not values:
        return None
    if len(values) != 1:
        raise ValueError(f"{key} must be provided at most once")
    return values[0]


@_wrap
async def api_prompts(proj: Project, request: Request, app: WebApp):
    unknown = sorted(set(request.query_params.keys()) - {
        "user_id", "task", "scope"})
    if unknown:
        raise ValueError(f"unknown query parameter(s): {', '.join(unknown)}")
    items = prompts_svc.list_prompts(
        proj, user_id=_query_one_str(request, "user_id"),
        task=_query_one_str(request, "task"),
        scope=_query_one_str(request, "scope"))
    return _ai_text_json({"prompts": items, "count": len(items)})


@_wrap
async def api_prompt_create(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "name", "task", "body", "scope", "key", "owner_id", "note", "user_id",
        "expected_privacy_revision", "draft_started_at"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    for required in ("name", "task", "body"):
        if required not in data:
            raise ValueError(f"{required} is required")
    result = prompts_svc.create_prompt(
        proj, name=data["name"], task=data["task"], body=data["body"],
        scope=data.get("scope", "project"), key=data.get("key"),
        owner_id=data.get("owner_id"), note=data.get("note", ""),
        user_id=data.get("user_id"),
        expected_privacy_revision=data.get("expected_privacy_revision"),
        draft_started_at=data.get("draft_started_at"))
    return _ai_text_json({"prompt": result})


@_wrap
async def api_prompt_get(proj: Project, request: Request, app: WebApp):
    unknown = sorted(set(request.query_params.keys()) - {"user_id"})
    if unknown:
        raise ValueError(f"unknown query parameter(s): {', '.join(unknown)}")
    return _ai_text_json({"prompt": prompts_svc.get_prompt(
        proj, request.path_params["prompt_id"],
        user_id=_query_one_str(request, "user_id"))})


@_wrap
async def api_prompt_update(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "name", "body", "note", "user_id", "expected_version",
        "expected_privacy_revision", "draft_started_at"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    for key in ("name", "body"):
        if key in data and data[key] is None:
            raise ValueError(f"{key} must not be null")
    result = prompts_svc.update_prompt(
        proj, request.path_params["prompt_id"],
        name=data.get("name") if "name" in data else None,
        body=data.get("body") if "body" in data else None,
        note=data.get("note", ""), user_id=data.get("user_id"),
        expected_version=(data.get("expected_version")
                          if "expected_version" in data else None),
        expected_privacy_revision=(
            data.get("expected_privacy_revision")
            if "expected_privacy_revision" in data else None),
        draft_started_at=data.get("draft_started_at"))
    return _ai_text_json({"prompt": result})


@_wrap
async def api_prompt_delete(proj: Project, request: Request, app: WebApp):
    deleted = prompts_svc.delete_prompt(
        proj, request.path_params["prompt_id"],
        user_id=_query_one_str(request, "user_id"))
    return _ai_text_json({"deleted": deleted})


@_wrap
async def api_prompt_render(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {"variables", "user_id"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    return _ai_text_json(prompts_svc.render_prompt(
        proj, request.path_params["prompt_id"],
        variables=data.get("variables"), user_id=data.get("user_id")))


@_wrap
async def api_chat_sessions(proj: Project, request: Request, app: WebApp):
    unknown = sorted(set(request.query_params.keys()) - {"user_id", "limit"})
    if unknown:
        raise ValueError(f"unknown query parameter(s): {', '.join(unknown)}")
    raw_limit = _query_one_str(request, "limit")
    try:
        limit = int(raw_limit) if raw_limit is not None else 100
    except ValueError as exc:
        raise ValueError("limit must be an integer") from exc
    rows = chat_svc.list_sessions(
        proj, user_id=_query_one_str(request, "user_id"), limit=limit)
    return _ai_text_json({"sessions": rows, "count": len(rows)})


@_wrap
async def api_chat_session_create(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "title", "prompt_id", "user_id", "expected_privacy_revision",
        "draft_started_at"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    return _ai_text_json({"session": chat_svc.create_session(
        proj, title=data.get("title"), prompt_id=data.get("prompt_id"),
        user_id=data.get("user_id"),
        expected_privacy_revision=data.get("expected_privacy_revision"),
        draft_started_at=data.get("draft_started_at"))})


@_wrap
async def api_chat_session_get(proj: Project, request: Request, app: WebApp):
    return _ai_text_json({"session": chat_svc.get_session(
        proj, request.path_params["session_id"])})


@_wrap
async def api_chat_session_delete(proj: Project, request: Request, app: WebApp):
    return _ai_text_json({"deleted": chat_svc.delete_session(
        proj, request.path_params["session_id"])})


@_wrap
async def api_chat_message_send(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "message", "prompt_id", "source_ids", "title", "user_id",
        "expected_privacy_revision", "draft_started_at"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    if "message" not in data:
        raise ValueError("message is required")
    return _ai_text_json(chat_svc.send_message(
        proj, data["message"],
        session_id=request.path_params.get("session_id"),
        prompt_id=data.get("prompt_id"), source_ids=data.get("source_ids"),
        title=data.get("title"), user_id=data.get("user_id"),
        expected_privacy_revision=data.get("expected_privacy_revision"),
        draft_started_at=data.get("draft_started_at")))


@_wrap
async def api_chat_send(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "message", "session_id", "prompt_id", "source_ids", "title",
        "user_id", "expected_privacy_revision", "draft_started_at"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    if "message" not in data:
        raise ValueError("message is required")
    return _ai_text_json(chat_svc.send_message(
        proj, data["message"], session_id=data.get("session_id"),
        prompt_id=data.get("prompt_id"), source_ids=data.get("source_ids"),
        title=data.get("title"), user_id=data.get("user_id"),
        expected_privacy_revision=data.get("expected_privacy_revision"),
        draft_started_at=data.get("draft_started_at")))


@_wrap
async def api_chat_save_memo(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {"name", "user_id"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    return _ai_text_json(chat_svc.save_message_as_memo(
        proj, request.path_params["session_id"],
        request.path_params["message_id"],
        name=data.get("name"), user_id=data.get("user_id")))


@_wrap
async def api_chat_provider_preview(proj: Project, request: Request,
                                    app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "message", "session_id", "prompt_id", "source_ids", "title",
        "provider", "user_id", "expected_privacy_revision",
        "draft_started_at"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    if "message" not in data:
        raise ValueError("message is required")
    if "provider" not in data or not isinstance(data["provider"], dict):
        raise ValueError("provider must be an object")
    return _ai_text_json(chat_svc.preview_provider_chat(
        proj, data["message"], session_id=data.get("session_id"),
        prompt_id=data.get("prompt_id"), source_ids=data.get("source_ids"),
        title=data.get("title"), provider=data["provider"],
        user_id=data.get("user_id"),
        expected_privacy_revision=data.get("expected_privacy_revision"),
        draft_started_at=data.get("draft_started_at")))


def _provider_chat_send_worker(project_path: str, payload: dict[str, Any]):
    proj = Project.open(project_path)
    try:
        return chat_svc.send_message(
            proj, payload["message"],
            session_id=payload.get("session_id"),
            prompt_id=payload.get("prompt_id"),
            source_ids=payload.get("source_ids"),
            title=payload.get("title"), user_id=payload.get("user_id"),
            expected_privacy_revision=payload.get("expected_privacy_revision"),
            draft_started_at=payload.get("draft_started_at"),
            provider=payload["provider"],
            consent_token=payload.get("consent_token"))
    finally:
        proj.close()


async def api_chat_provider_send(request: Request) -> Response:
    """Run a consent-gated external chat provider outside DB transactions."""
    app: WebApp = request.app.state.qualix
    try:
        data = await app.body(request)
        unknown = sorted(set(data.keys()) - {
            "message", "session_id", "prompt_id", "source_ids", "title",
            "provider", "consent_token", "user_id",
            "expected_privacy_revision", "draft_started_at"})
        if unknown:
            raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
        if "message" not in data:
            raise ValueError("message is required")
        if "provider" not in data or not isinstance(data["provider"], dict):
            raise ValueError("provider must be an object")
        if "consent_token" not in data or not isinstance(
                data["consent_token"], str) or not data["consent_token"]:
            raise PermissionError(
                "explicit provider chat preview consent is required")
    except PermissionError as exc:
        return WebApp.fail(str(exc), 409)
    except ValueError as exc:
        return WebApp.fail(str(exc), 400)
    try:
        result = await run_in_threadpool(
            _provider_chat_send_worker, str(app.project_path), data)
    except KeyError as exc:
        return WebApp.fail(str(exc), 404)
    except FileNotFoundError as exc:
        return WebApp.fail(str(exc), 404)
    except (ConflictError, PermissionError,
            providers_svc.ProviderCancelled) as exc:
        return WebApp.fail(str(exc), 409)
    except providers_svc.ProviderTimeout as exc:
        return WebApp.fail(str(exc), 504)
    except (providers_svc.ProviderResponseError,
            providers_svc.ProviderError) as exc:
        return WebApp.fail(str(exc), 502)
    except ValueError as exc:
        return WebApp.fail(str(exc), 400)
    except Exception as exc:
        return WebApp.fail(
            f"provider chat failed: {type(exc).__name__}", 500)
    return _ai_text_json(result)


def _saved_query_json(data: Any) -> JSONResponse:
    return JSONResponse(data, headers=_LOGBOOK_JSON_HEADERS)


def _saved_query_param(request: Request, key: str) -> str | None:
    values = request.query_params.getlist(key)
    if not values:
        return None
    if len(values) != 1:
        raise ValueError(f"{key} must be provided at most once")
    return values[0]


@_wrap
async def api_saved_queries(proj: Project, request: Request, app: WebApp):
    unknown = sorted(set(request.query_params.keys()) - {"type"})
    if unknown:
        raise ValueError(f"unknown query parameter(s): {', '.join(unknown)}")
    qtype = _saved_query_param(request, "type")
    queries = saved_queries_svc.list_queries(proj, query_type=qtype)
    return _saved_query_json({"queries": queries, "count": len(queries)})


@_wrap
async def api_saved_query_create(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "name", "query_type", "criteria", "description", "user_id"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    for required in ("name", "query_type", "criteria"):
        if required not in data:
            raise ValueError(f"{required} is required")
    if "user_id" in data and (
            not isinstance(data["user_id"], str)
            or not data["user_id"].strip()):
        raise ValueError("user_id must be a non-empty string")
    if "description" in data and data["description"] is None:
        raise ValueError("description must be a string")
    result = saved_queries_svc.create_query(
        proj, name=data["name"], query_type=data["query_type"],
        criteria=data["criteria"], description=data.get("description", ""),
        user_id=data.get("user_id"))
    return _saved_query_json({"query": result})


@_wrap
async def api_saved_query_get(proj: Project, request: Request, app: WebApp):
    return _saved_query_json({"query": saved_queries_svc.get_query(
        proj, request.path_params["query_id"])})


@_wrap
async def api_saved_query_update(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "name", "description", "criteria", "user_id"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    if "user_id" in data and (
            not isinstance(data["user_id"], str)
            or not data["user_id"].strip()):
        raise ValueError("user_id must be a non-empty string")
    for key in ("name", "description", "criteria"):
        if key in data and data[key] is None:
            raise ValueError(f"{key} must not be null")
    result = saved_queries_svc.update_query(
        proj, request.path_params["query_id"],
        name=data.get("name") if "name" in data else None,
        description=data.get("description") if "description" in data else None,
        criteria=data.get("criteria") if "criteria" in data else None,
        user_id=data.get("user_id"))
    return _saved_query_json({"query": result})


@_wrap
async def api_saved_query_delete(proj: Project, request: Request, app: WebApp):
    deleted = saved_queries_svc.delete_query(
        proj, request.path_params["query_id"], user_id=None)
    return _saved_query_json({"deleted": deleted})


@_wrap
async def api_saved_query_run(proj: Project, request: Request, app: WebApp):
    result = saved_queries_svc.run_query(
        proj, request.path_params["query_id"])
    return _saved_query_json(result)


@_wrap
async def api_saved_query_results(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "name", "description", "parent_id", "mode"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    result = query_results_svc.create_result(
        proj, name=data.get("name"),
        saved_query_id=request.path_params["query_id"],
        description=data.get("description", ""),
        parent_id=data.get("parent_id"), mode=data.get("mode", "snapshot"))
    return _saved_query_json(result)


@_wrap
async def api_query_results(proj: Project, request: Request, app: WebApp):
    unknown = sorted(set(request.query_params.keys()) - {"type"})
    if unknown:
        raise ValueError(f"unknown query parameter(s): {', '.join(unknown)}")
    qtype = _saved_query_param(request, "type")
    results = query_results_svc.list_results(proj, query_type=qtype)
    return _saved_query_json({"results": results, "count": len(results)})


@_wrap
async def api_query_result_create(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "name", "description", "parent_id", "saved_query_id", "query_type",
        "criteria", "mode"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    if "name" not in data:
        raise ValueError("name must be a non-empty string")
    if "description" in data and data["description"] is None:
        raise ValueError("description must be a string")
    result = query_results_svc.create_result(
        proj, name=data.get("name"),
        saved_query_id=data.get("saved_query_id"),
        query_type=data.get("query_type"), criteria=data.get("criteria"),
        description=data.get("description", ""),
        parent_id=data.get("parent_id"), mode=data.get("mode", "snapshot"))
    return _saved_query_json(result)


@_wrap
async def api_query_result_get(proj: Project, request: Request, app: WebApp):
    unknown = sorted(set(request.query_params.keys()) - {"check"})
    if unknown:
        raise ValueError(f"unknown query parameter(s): {', '.join(unknown)}")
    check = _as_bool(request.query_params.get("check"), False)
    result = query_results_svc.get_result(
        proj, request.path_params["result_id"], check=check)
    payload: dict[str, Any] = {
        "result": result,
        "source_query_exists": result["source_query_exists"],
        "source_query_missing": not result["source_query_exists"],
    }
    if check:
        payload["check"] = result.get("check")
    return _saved_query_json(payload)


@_wrap
async def api_query_result_check(proj: Project, request: Request, app: WebApp):
    return _saved_query_json(query_results_svc.check_result(
        proj, request.path_params["result_id"]))


@_wrap
async def api_query_result_delete(proj: Project, request: Request, app: WebApp):
    deleted = query_results_svc.delete_result(
        proj, request.path_params["result_id"])
    return _saved_query_json({"deleted": deleted})


@_wrap
async def api_human_ai_comparison(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {"code_id", "source_ids"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    code_id: str | None = None
    if "code_id" in data:
        raw_code = data["code_id"]
        if not isinstance(raw_code, str) or not raw_code.strip():
            raise ValueError("code_id must be a non-empty string")
        code_id = raw_code.strip()
    source_ids: list[str] | None = None
    if "source_ids" in data:
        raw_sources = data["source_ids"]
        if not isinstance(raw_sources, list) or any(
                not isinstance(s, str) or not s.strip()
                for s in raw_sources):
            raise ValueError(
                "source_ids must be an array of non-empty strings")
        cleaned = [s.strip() for s in raw_sources]
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("source_ids must not contain duplicates")
        source_ids = cleaned
    return queries_svc.human_ai_comparison(
        proj, code_id=code_id, source_ids=source_ids)


@_wrap
async def api_matrices(proj: Project, request: Request, app: WebApp):
    return {"matrices": matrices_svc.list_saved(proj)}


@_wrap
async def api_matrix_get(proj: Project, request: Request, app: WebApp):
    mid = request.path_params["matrix_id"]
    return matrices_svc.rerun(proj, mid)


@_wrap
async def api_matrix_cell(proj: Project, request: Request, app: WebApp):
    mid = request.path_params["matrix_id"]
    saved = matrices_svc.get(proj, mid)
    if saved is None:
        raise KeyError(f"matrix not found: {mid}")
    matrices_svc.require_executable(saved)
    cfg = saved.get("config") or {}
    q = request.query_params
    try:
        row_index = int(q.get("row", "0"))
        col_index = int(q.get("col", "0"))
    except ValueError as exc:
        raise ValueError("row and col must be integers") from exc
    is_crosstab = (
        saved.get("matrix_type") == "crosstab"
        or cfg.get("kind") == "crosstab"
        or cfg.get("engine") in ("crosstab", "cases"))
    result = None
    if is_crosstab:
        try:
            result = queries_svc.crosstab_cell_references(
                proj, cfg.get("rows", []), cfg.get("columns", []),
                row_index, col_index, scope_ids=cfg.get("scope_ids"),
                count=cfg.get("count"))
        except ValueError:
            # Legacy code/attribute case-metric crosstabs drill down through
            # the span-aware reference endpoint.
            result = None
    if result is None:
        result = queries_svc.matrix_cell_references(
            proj, cfg.get("rows", []), cfg.get("columns", []),
            row_index, col_index, scope_ids=cfg.get("scope_ids"),
        )
    result["matrix_id"] = mid
    result["config"] = cfg
    return result


# -- API: cases & classifications -----------------------------------------

@_wrap
async def api_cases(proj: Project, request: Request, app: WebApp):
    with _read_snapshot(proj):
        return _api_cases_snapshot(proj)


def _api_cases_snapshot(proj: Project) -> dict[str, Any]:
    case_items = items_svc.list_by_type(proj, ItemType.CASE)
    out = []
    for c in case_items:
        out.append({"item": c, "values": cases_svc.values_for_item(proj, c["id"])})
    classes = items_svc.list_by_type(proj, ItemType.CLASSIFICATION)
    cl_out = []
    for cls in classes:
        cl_out.append({
            "item": cls,
            "attributes": cases_svc.list_attributes(proj, cls["id"]),
            "members": [
                dict(r) for r in proj.query(
                    "SELECT item_id FROM classifications_members WHERE classification_id = ?",
                    (cls["id"],))
            ],
        })
    attr_values = [dict(r) for r in proj.query(
        "SELECT attribute_id, item_id, value_text FROM attribute_values "
        "ORDER BY attribute_id, item_id, ordinal, id")]
    return {"cases": out, "classifications": cl_out,
            "attribute_values": attr_values,
            "privacy_revision": privacy_guard_svc.privacy_revision(proj)}


@_wrap
async def api_case_create(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    allowed = {"name", "parent_id", "description", "alias",
               "expected_privacy_revision", "draft_started_at"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    privacy_guard_svc.check_privacy(
        proj, data.get("expected_privacy_revision"),
        data.get("draft_started_at"), subject="case")
    if "name" not in data:
        raise ValueError("name is required")
    item = cases_svc.create_case(
        proj, data["name"], parent_id=data.get("parent_id"),
        description=data.get("description", "") or "",
        alias=data.get("alias"))
    return {"item": item}


@_wrap
async def api_case_update(proj: Project, request: Request, app: WebApp):
    case_id = request.path_params["case_id"]
    data = await app.body(request)
    allowed = {"name", "description", "alias", "parent_id",
               "expected_privacy_revision", "draft_started_at"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    privacy_guard_svc.check_privacy(
        proj, data.get("expected_privacy_revision"),
        data.get("draft_started_at"), subject="case edit")
    if not set(data) - {"expected_privacy_revision", "draft_started_at"}:
        raise ValueError("at least one field must be provided")
    kwargs: dict[str, Any] = {}
    for key in ("name", "description", "alias", "parent_id"):
        if key in data:
            kwargs[key] = data[key]
    return {"case": cases_svc.update_case(proj, case_id, **kwargs)}


@_wrap
async def api_case_delete_preview(proj: Project, request: Request, app: WebApp):
    with _read_snapshot(proj):
        return cases_svc.delete_preview(proj, request.path_params["case_id"])


@_wrap
async def api_case_sources(proj: Project, request: Request, app: WebApp):
    case_id = request.path_params["case_id"]
    if request.method == "GET":
        if request.query_params:
            raise ValueError("case sources accepts no query parameters")
        return cases_svc.list_source_links(proj, case_id)
    data = await app.body(request)
    allowed = {"source_ids", "link_kind", "spans", "rows",
               "skip_duplicates", "created_by"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    source_ids = data.get("source_ids")
    if not isinstance(source_ids, list) or not source_ids or any(
            not isinstance(v, str) or not v.strip() for v in source_ids):
        raise ValueError("source_ids must be a non-empty list of strings")
    skip = data.get("skip_duplicates", True)
    if not isinstance(skip, bool):
        raise ValueError("skip_duplicates must be a boolean")
    created_by = data.get("created_by")
    if created_by is not None and (
            not isinstance(created_by, str) or not created_by.strip()):
        raise ValueError("created_by must be a non-empty string")
    return cases_svc.link_sources(
        proj, case_id, source_ids, link_kind=data.get("link_kind", "whole"),
        spans=data.get("spans"), rows=data.get("rows"),
        created_by=created_by, skip_duplicates=skip)


@_wrap
async def api_case_source_unlink(proj: Project, request: Request, app: WebApp):
    case_id = request.path_params["case_id"]
    source_id = request.path_params["source_id"]
    params = request.query_params
    unknown = sorted(set(params.keys()) - {"link_id"})
    if unknown:
        raise ValueError(
            "unknown query parameter(s): " + ", ".join(unknown))
    link_id = params.get("link_id")
    if link_id is not None and not link_id.strip():
        raise ValueError("link_id must be a non-empty string")
    if link_id:
        result = cases_svc.unlink_sources(
            proj, case_id, link_ids=[link_id], source_ids=[source_id])
    else:
        result = cases_svc.unlink_sources(proj, case_id, source_ids=[source_id])
    return {"unlinked": result["unlinked"]}


@_wrap
async def api_case_from_sources(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    allowed = {"source_ids", "classification_id", "parent_id", "naming",
               "link_kind", "existing", "create_missing_classification",
               "created_by", "expected_privacy_revision", "draft_started_at"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    privacy_guard_svc.check_privacy(
        proj, data.get("expected_privacy_revision"),
        data.get("draft_started_at"), subject="case")
    source_ids = data.get("source_ids")
    if not isinstance(source_ids, list) or not source_ids or any(
            not isinstance(v, str) or not v.strip() for v in source_ids):
        raise ValueError("source_ids must be a non-empty list of strings")
    for key in ("classification_id", "parent_id"):
        value = data.get(key)
        if value is not None and (
                not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{key} must be a non-empty string or null")
    return cases_svc.create_cases_from_sources(
        proj, source_ids,
        classification_id=data.get("classification_id"),
        parent_id=data.get("parent_id"),
        naming=data.get("naming", "source_name"),
        link_kind=data.get("link_kind", "whole"),
        existing=data.get("existing", "skip"),
        create_missing_classification=bool(
            data.get("create_missing_classification", False)),
        created_by=data.get("created_by"))


@_wrap
async def api_classification_create(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    allowed = {"name", "kind", "attributes",
               "expected_privacy_revision", "draft_started_at"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    privacy_guard_svc.check_privacy(
        proj, data.get("expected_privacy_revision"),
        data.get("draft_started_at"), subject="classification")
    if "name" not in data:
        raise ValueError("name is required")
    raw_attrs = data.get("attributes", [])
    if raw_attrs is None:
        raw_attrs = []
    if not isinstance(raw_attrs, list):
        raise ValueError("attributes must be a list")
    # Validate every attribute definition before creating anything so a bad
    # entry never leaves a partial classification behind.
    for index, a in enumerate(raw_attrs):
        if not isinstance(a, dict):
            raise ValueError(f"attributes[{index}] must be an object")
        if "name" not in a or not isinstance(a["name"], str) \
                or not a["name"].strip():
            raise ValueError(f"attributes[{index}].name is required")
    cls = cases_svc.create_classification(proj, data["name"], kind=data.get("kind", "case"))
    attrs = []
    for a in raw_attrs:
        attrs.append(cases_svc.create_attribute(proj, cls["id"], a["name"],
                                                data_type=a.get("data_type", "text")))
    return {"classification": cls, "attributes": attrs}


@_wrap
async def api_classification_sheet_export(proj: Project, request: Request, app: WebApp):
    cls_id = request.path_params["classification_id"]
    fmt = request.query_params.get("format", "csv")
    redaction = request.query_params.get("redaction", "none")
    payload, filename, media_type = cases_svc.export_sheet(
        proj, cls_id, format=fmt, redaction=redaction)
    return Response(content=payload, media_type=media_type, headers={
        "Content-Disposition": f'attachment; filename="{filename}"',
        "X-Sheet-Format": fmt.strip().lower(),
        "X-Sheet-Redaction": redaction.strip().lower(),
    })


async def _sheet_upload(request: Request) -> tuple[bytes, str, dict[str, Any]]:
    content_type = request.headers.get("content-type", "").lower()
    if not content_type.startswith("multipart/form-data"):
        raise ValueError("sheet upload must be multipart/form-data with a file field")
    form = await request.form()
    try:
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise ValueError("file is required (multipart field 'file')")
        data = bytes(await upload.read())
        if len(data) > 20 * 1024 * 1024:
            raise ValueError("sheet upload exceeds 20 MB limit")
        filename = getattr(upload, "filename", None) or "sheet.csv"
        fields: dict[str, Any] = {}
        for key in ("create_missing", "unknown_option",
                    "expected_privacy_revision", "draft_started_at"):
            value = form.get(key)
            if value is not None:
                fields[key] = str(value)
        return data, str(filename), fields
    finally:
        close_form = getattr(form, "close", None)
        if close_form is not None:
            await close_form()


def _sheet_options(fields: dict[str, Any]) -> tuple[bool, str]:
    raw = fields.get("create_missing", "true")
    if isinstance(raw, bool):
        create_missing = raw
    else:
        low = str(raw).strip().lower()
        if low in ("true", "1", "yes"):
            create_missing = True
        elif low in ("false", "0", "no"):
            create_missing = False
        else:
            raise ValueError("create_missing must be true or false")
    unknown_option = str(fields.get("unknown_option", "error")).strip().lower()
    if unknown_option not in ("error", "create", "clear"):
        raise ValueError("unknown_option must be error, create or clear")
    return create_missing, unknown_option


@_wrap
async def api_classification_sheet_preview(proj: Project, request: Request, app: WebApp):
    cls_id = request.path_params["classification_id"]
    data, filename, fields = await _sheet_upload(request)
    create_missing, unknown_option = _sheet_options(fields)
    return cases_svc.sheet_preview(
        proj, cls_id, data, filename, create_missing=create_missing,
        unknown_option=unknown_option)


@_wrap
async def api_classification_sheet_import(proj: Project, request: Request, app: WebApp):
    cls_id = request.path_params["classification_id"]
    data, filename, fields = await _sheet_upload(request)
    create_missing, unknown_option = _sheet_options(fields)
    expected = _parse_privacy_revision(fields.get("expected_privacy_revision"))
    draft_started = fields.get("draft_started_at")
    privacy_guard_svc.check_privacy(
        proj, expected, draft_started, subject="classification sheet import")
    return cases_svc.apply_sheet(
        proj, cls_id, data, filename, create_missing=create_missing,
        unknown_option=unknown_option, expected_privacy_revision=expected,
        draft_started_at=draft_started)


@_wrap
async def api_attribute_value_set(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    allowed = {"attribute_id", "item_id", "value", "ordinal",
               "expected_privacy_revision", "draft_started_at"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    privacy_guard_svc.check_privacy(
        proj, data.get("expected_privacy_revision"),
        data.get("draft_started_at"), subject="attribute value")
    ordinal = data.get("ordinal", 0)
    if isinstance(ordinal, bool) or not isinstance(ordinal, int) or ordinal < 0:
        raise ValueError("ordinal must be a non-negative integer")
    if "value" not in data:
        raise ValueError("value is required (use null to clear)")
    if data.get("value") is None:
        return {"value": None, "cleared": cases_svc.clear_value(
            proj, data["attribute_id"], data["item_id"], ordinal=ordinal)}
    v = cases_svc.set_value(
        proj, data["attribute_id"], data["item_id"], data.get("value"),
        ordinal=ordinal)
    return {"value": v}


# -- API: framework matrices ----------------------------------------------

@_wrap
async def api_frameworks(proj: Project, request: Request, app: WebApp):
    rows = proj.query(
        "SELECT item_id, config FROM framework_matrices ORDER BY item_id")
    out = []
    for r in rows:
        it = items_svc.require(proj, r["item_id"])
        out.append({"id": r["item_id"], "name": it["name"],
                    "hierarchical_name": it["hierarchical_name"],
                    "config": json.loads(r["config"] or "{}")})
    return {"frameworks": out}


@_wrap
async def api_framework_create(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    allowed = {"name", "row_ids", "column_ids", "parent_id",
               "expected_privacy_revision", "draft_started_at"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    privacy_guard_svc.check_privacy(
        proj, data.get("expected_privacy_revision"),
        data.get("draft_started_at"), subject="framework")
    row_ids = data.get("row_ids")
    if row_ids is not None:
        if not isinstance(row_ids, list) or any(
                not isinstance(v, str) or not v.strip() for v in row_ids):
            raise ValueError("row_ids must be a list of non-empty strings")
        for rid in row_ids:
            items_svc.require(proj, rid)
    fw = framework_svc.create(
        proj, data["name"], row_ids=row_ids,
        column_ids=data.get("column_ids"), parent_id=data.get("parent_id"),
    )
    return {"framework": fw}


@_wrap
async def api_framework_get(proj: Project, request: Request, app: WebApp):
    with _read_snapshot(proj):
        return framework_svc.view(proj, request.path_params["framework_id"])


@_wrap
async def api_framework_add_row(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    fid = request.path_params["framework_id"]
    kind = data.get("kind", "row")
    if kind not in ("row", "column"):
        raise ValueError("kind must be 'row' or 'column'")
    if kind == "column":
        framework_svc.add_column(proj, fid, data["item_id"])
    else:
        framework_svc.add_row(proj, fid, data["item_id"])
    return framework_svc.view(proj, fid)


@_wrap
async def api_framework_cell(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    allowed = {"row_item_id", "col_item_id", "summary", "summary_format",
               "expected_privacy_revision", "draft_started_at",
               "expected_revision", "user_id"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    fid = request.path_params["framework_id"]
    framework_svc.set_summary(
        proj, fid, data.get("row_item_id"), data.get("col_item_id"),
        data.get("summary", ""), summary_format=data.get("summary_format", "plain"),
        user_id=data.get("user_id"),
        expected_privacy_revision=data.get("expected_privacy_revision"),
        draft_started_at=data.get("draft_started_at"),
        expected_revision=data.get("expected_revision"))
    return framework_svc.view(proj, fid)


def _fw_cell_params(request: Request) -> tuple[str, str]:
    row_item_id = request.query_params.get("row_item_id")
    col_item_id = request.query_params.get("col_item_id")
    if not row_item_id or not col_item_id:
        raise ValueError("row_item_id and col_item_id are required")
    return row_item_id, col_item_id


@_wrap
async def api_framework_cell_detail(proj: Project, request: Request,
                                    app: WebApp):
    row_item_id, col_item_id = _fw_cell_params(request)
    with _read_snapshot(proj):
        return framework_svc.cell_detail(
            proj, request.path_params["framework_id"], row_item_id,
            col_item_id)


@_wrap
async def api_framework_cell_excerpts(proj: Project, request: Request,
                                      app: WebApp):
    row_item_id, col_item_id = _fw_cell_params(request)
    with _read_snapshot(proj):
        return framework_svc.cell_excerpts(
            proj, request.path_params["framework_id"], row_item_id,
            col_item_id)


@_wrap
async def api_framework_cell_links(proj: Project, request: Request,
                                   app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "row_item_id", "col_item_id", "coding_reference_id", "summary_start",
        "summary_length", "note", "source_id", "user_id"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    for required in ("row_item_id", "col_item_id", "coding_reference_id"):
        if required not in data:
            raise ValueError(f"{required} is required")
    link = framework_svc.create_link(
        proj, request.path_params["framework_id"],
        data.get("row_item_id"), data.get("col_item_id"),
        coding_reference_id=data.get("coding_reference_id"),
        summary_start=data.get("summary_start", 0),
        summary_length=data.get("summary_length"),
        note=data.get("note", ""), source_id=data.get("source_id"),
        user_id=data.get("user_id"))
    return {"link": link}


@_wrap
async def api_framework_cell_link_update(proj: Project, request: Request,
                                         app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {"note", "user_id"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    link = framework_svc.update_link(
        proj, request.path_params["framework_id"],
        request.path_params["link_id"], note=data.get("note"),
        user_id=data.get("user_id"))
    return {"link": link}


@_wrap
async def api_framework_cell_link_delete(proj: Project, request: Request,
                                         app: WebApp):
    deleted = framework_svc.delete_link(
        proj, request.path_params["framework_id"],
        request.path_params["link_id"])
    return {"deleted": deleted}


# -- API: memos, relationships, sets --------------------------------------

@_wrap
async def api_memos(proj: Project, request: Request, app: WebApp):
    return {"memos": memos_svc.list_memos(proj)}


@_wrap
async def api_memo_create(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    privacy_guard_svc.check_privacy(
        proj, data.get("expected_privacy_revision"),
        data.get("draft_started_at"), subject="memo")
    memo = memos_svc.create(proj, data["name"], data.get("text", ""),
                            parent_id=data.get("parent_id"))
    return {"memo": memo}


@_wrap
async def api_relationships(proj: Project, request: Request, app: WebApp):
    return {"relationships": relations_svc.list_relationships(proj)}


@_wrap
async def api_relationship_create(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    rel = relations_svc.create_relationship(
        proj, data["from_item_id"], data["to_item_id"],
        type_item_id=data.get("type_item_id"), name=data.get("name", ""),
        description=data.get("description", ""),
    )
    return {"relationship": rel}


@_wrap
async def api_sets(proj: Project, request: Request, app: WebApp):
    unknown = sorted(set(request.query_params.keys()) - {"include_system"})
    if unknown:
        raise ValueError(f"unknown query parameter(s): {', '.join(unknown)}")
    # System sets are listed by default; include_system=0 excludes them.
    include_system = _as_bool(
        request.query_params.get("include_system"), True)
    items = sets_svc.list_sets(proj, include_system=include_system)
    return {"sets": items, "count": len(items)}


@_wrap
async def api_set_create(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "kind", "name", "members", "criteria", "parent_id", "description"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    kind = data.get("kind")
    if kind not in ("static", "dynamic"):
        raise ValueError("kind must be static or dynamic")
    if "name" not in data or not isinstance(data["name"], str) \
            or not data["name"].strip():
        raise ValueError("name must be a non-empty string")
    if kind == "dynamic":
        if "members" in data and data["members"]:
            raise ValueError("dynamic sets do not accept members")
        raw_criteria = data.get("criteria")
        if raw_criteria is None:
            raise ValueError(
                "dynamic set criteria must be a non-empty object with a type")
        s = sets_svc.create_dynamic(
            proj, data["name"], raw_criteria,
            parent_id=data.get("parent_id"))
    else:
        raw_members = data.get("members")
        if raw_members is None:
            raw_members = []
        if not isinstance(raw_members, list) or any(
                not isinstance(m, str) or not m.strip() for m in raw_members):
            raise ValueError("members must be an array of item ids")
        s = sets_svc.create_static(
            proj, data["name"], parent_id=data.get("parent_id"),
            members=[m.strip() for m in raw_members])
    return {"set": sets_svc.public_set(proj, s)}


@_wrap
async def api_set_get(proj: Project, request: Request, app: WebApp):
    s = sets_svc.get(proj, request.path_params["set_id"])
    if s is None:
        raise KeyError(f"set not found: {request.path_params['set_id']}")
    out = sets_svc.public_set(proj, s)
    members = (sets_svc.members(proj, s["item_id"])
               if out.get("executable", True) else [])
    return {"set": out, "members": members}


@_wrap
async def api_set_update(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {"name", "criteria"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    updated = sets_svc.update_set(
        proj, request.path_params["set_id"],
        name=data.get("name") if "name" in data else None,
        criteria=data.get("criteria") if "criteria" in data else None)
    return {"set": sets_svc.public_set(proj, updated)}


@_wrap
async def api_set_delete(proj: Project, request: Request, app: WebApp):
    deleted = sets_svc.delete_set(proj, request.path_params["set_id"])
    return {"deleted": deleted}


@_wrap
async def api_set_members(proj: Project, request: Request, app: WebApp):
    rows = sets_svc.members(proj, request.path_params["set_id"])
    return {"members": rows, "count": len(rows)}


@_wrap
async def api_set_member_add(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {"item_id"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    item_id = data.get("item_id")
    if not isinstance(item_id, str) or not item_id.strip():
        raise ValueError("item_id must be a non-empty string")
    added = sets_svc.add_member(
        proj, request.path_params["set_id"], item_id.strip())
    return {"added": added,
            "members": sets_svc.members(proj, request.path_params["set_id"])}


@_wrap
async def api_set_member_remove(proj: Project, request: Request, app: WebApp):
    removed = sets_svc.remove_member(
        proj, request.path_params["set_id"], request.path_params["item_id"])
    return {"removed": removed}


@_wrap
async def api_scopes_resolve(proj: Project, request: Request, app: WebApp):
    unknown = sorted(set(request.query_params.keys()) - {"ids"})
    if unknown:
        raise ValueError(f"unknown query parameter(s): {', '.join(unknown)}")
    raw_values = request.query_params.getlist("ids")
    if not raw_values:
        raise ValueError("ids query parameter is required")
    ids: list[str] = []
    for raw in raw_values:
        for part in raw.split(","):
            ident = part.strip()
            if ident and ident not in ids:
                ids.append(ident)
    for ident in ids:
        if items_svc.get(proj, ident) is None:
            raise ValueError(f"scope item not found: {ident}")
    source_ids = queries_svc.sources_for_scope(proj, ids)
    return {"ids": ids, "source_ids": source_ids,
            "count": len(source_ids)}


# -- API: reports & visualizations ----------------------------------------

@_wrap
async def api_report_summary(proj: Project, request: Request, app: WebApp):
    unknown = sorted(set(request.query_params.keys()) - {"scope"})
    if unknown:
        raise ValueError(f"unknown query parameter(s): {', '.join(unknown)}")
    scope_raw = request.query_params.getlist("scope")
    scope_ids: list[str] | None = None
    if scope_raw:
        scope_ids = []
        for raw in scope_raw:
            for part in raw.split(","):
                ident = part.strip()
                if ident and ident not in scope_ids:
                    scope_ids.append(ident)
        for ident in scope_ids:
            if items_svc.get(proj, ident) is None:
                raise ValueError(f"scope item not found: {ident}")
        if not scope_ids:
            scope_ids = None
    with _read_snapshot(proj):
        return {
            "data": reports_svc.project_summary_data(proj, scope_ids=scope_ids),
            "markdown": reports_svc.project_summary_markdown(
                proj, scope_ids=scope_ids),
            "scope_ids": scope_ids,
            "privacy_revision": privacy_guard_svc.privacy_revision(proj),
        }


@_wrap
async def api_reports(proj: Project, request: Request, app: WebApp):
    with _read_snapshot(proj):
        return {"reports": reports_svc.list_reports(proj),
                "privacy_revision": privacy_guard_svc.privacy_revision(proj)}


@_wrap
async def api_report_get(proj: Project, request: Request, app: WebApp):
    rid = request.path_params["report_id"]
    with _read_snapshot(proj):
        report = reports_svc.get_report(proj, rid)
        if report is None:
            raise KeyError(f"report not found: {rid}")
        return {"report": report,
                "privacy_revision": privacy_guard_svc.privacy_revision(proj)}


@_wrap
async def api_report_save(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "name", "config", "template", "format",
        "expected_privacy_revision", "draft_started_at"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    privacy_guard_svc.check_privacy(
        proj, data.get("expected_privacy_revision"),
        data.get("draft_started_at"), subject="report")
    cfg = data.get("config")
    if "config" in data and not isinstance(cfg, dict):
        raise ValueError("config must be an object")
    if cfg is not None and any(v is None for v in cfg.values()):
        raise ValueError("config fields must not be null")
    name = data.get("name", "Project Summary")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a non-empty string")
    raw_fmt = data.get("format", "markdown")
    if not isinstance(raw_fmt, str) or not raw_fmt.strip():
        raise ValueError("format must be a non-empty string")
    fmt_key = raw_fmt.strip().lower()
    if fmt_key == "markdown":
        export_fmt, stored_fmt = "md", "markdown"
    elif fmt_key in ("md", "html", "csv", "tsv", "json", "graphml"):
        export_fmt = "md" if fmt_key == "md" else fmt_key
        stored_fmt = fmt_key
    else:
        raise ValueError(
            f"unsupported saved report format: {raw_fmt} "
            "(use markdown/md/html/csv/tsv/json/graphml)")
    template = data.get("template", "project_summary")
    if not isinstance(template, str) or not template.strip():
        raise ValueError("template must be a non-empty string")
    template = template.strip()
    if template not in reports_svc.REPORT_TEMPLATES:
        raise ValueError(f"unsupported report template: {template}")
    if cfg is not None:
        cfg_obj = dict(cfg)
    elif template == "extracts_by_code":
        cfg_obj = reports_svc.template_default_config(
            template, title=name.strip())
    else:
        cfg_obj = {}
    export_cfg = dict(cfg_obj)
    export_cfg.setdefault("title", name.strip())
    result = exports_svc.build_export(proj, export_fmt, config=export_cfg)
    content = result.data.decode("utf-8")
    r = reports_svc.save_report(
        proj, name, content, format=stored_fmt, template=template,
        config=cfg_obj)
    return {"report": r}


@_wrap
async def api_report_templates(proj: Project, request: Request, app: WebApp):
    if request.query_params:
        raise ValueError("unknown query parameter(s): "
                         + ", ".join(sorted(request.query_params.keys())))
    return {"templates": reports_svc.list_templates()}


@_wrap
async def api_report_preview(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {"config", "max_rows", "format"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    if "config" not in data or not isinstance(data["config"], dict):
        raise ValueError("config must be an object")
    max_rows = data.get("max_rows")
    if max_rows is not None:
        if isinstance(max_rows, bool) or not isinstance(max_rows, int) \
                or not 1 <= max_rows <= 10000:
            raise ValueError("max_rows must be an integer between 1 and 10000")
    raw_fmt = data.get("format", "markdown")
    if not isinstance(raw_fmt, str) or not raw_fmt.strip():
        raise ValueError("format must be a non-empty string")
    fmt_key = raw_fmt.strip().lower()
    if fmt_key in ("markdown", "md"):
        result = exports_svc.build_export(
            proj, "md", config=dict(data["config"]))
        return {"format": "markdown",
                "markdown": result.data.decode("utf-8")}
    if fmt_key == "html":
        result = exports_svc.build_export(
            proj, "html", config=dict(data["config"]))
        return {"format": "html", "html": result.data.decode("utf-8")}
    raise ValueError("format must be markdown or html")


@_wrap
async def api_report_update(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {
        "name", "config", "expected_privacy_revision", "draft_started_at"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    privacy_guard_svc.check_privacy(
        proj, data.get("expected_privacy_revision"),
        data.get("draft_started_at"), subject="report")
    updated = reports_svc.update_report(
        proj, request.path_params["report_id"],
        name=data.get("name") if "name" in data else None,
        config=data.get("config") if "config" in data else None)
    return {"report": updated}


@_wrap
async def api_report_duplicate(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {"name"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    copied = reports_svc.duplicate_report(
        proj, request.path_params["report_id"], name=data.get("name"))
    return {"report": copied}


@_wrap
async def api_report_export(proj: Project, request: Request, app: WebApp):
    data = await app.body(request)
    unknown = sorted(set(data.keys()) - {"format"})
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    raw_fmt = data.get("format", "md")
    if not isinstance(raw_fmt, str) or not raw_fmt.strip():
        raise ValueError("format must be a non-empty string")
    fmt = raw_fmt.strip().lower()
    if fmt == "markdown":
        fmt = "md"
    allowed = {f["format"] for f in exports_svc.available_formats()}
    if fmt not in allowed:
        raise ValueError(
            "unsupported export format: " + raw_fmt
            + " (choose " + ", ".join(sorted(allowed)) + ")")
    rid = request.path_params["report_id"]
    report = reports_svc.get_report(proj, rid)
    if report is None:
        raise KeyError(f"report not found: {rid}")
    result = exports_svc.build_export(proj, fmt, report_id=rid)
    from starlette.responses import Response
    return Response(
        content=result.data, media_type=result.media_type,
        headers={
            "Content-Disposition":
                f'attachment; filename="{result.filename}"',
            "Cache-Control": "no-store",
        })


@_wrap
async def api_qdpx_loss_report(proj: Project, request: Request, app: WebApp):
    from ..services import qdpx as qdpx_svc
    unknown = sorted(set(request.query_params.keys()) - {"redaction"})
    if unknown:
        raise ValueError(f"unknown query parameter(s): {', '.join(unknown)}")
    redaction = request.query_params.get("redaction", "none")
    if redaction not in ("none", "masked", "consented"):
        raise ValueError("redaction must be one of: none, masked, consented")
    with _read_snapshot(proj):
        report = qdpx_svc.export_loss_report(proj, redaction=redaction)
        report = dict(report)
        report["privacy_revision"] = privacy_guard_svc.privacy_revision(proj)
        return report


@_wrap
async def api_qdpx_export(proj: Project, request: Request, app: WebApp):
    from ..services import qdpx as qdpx_svc
    data = await app.body(request)
    allowed = {"redaction"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    redaction = data.get("redaction", "none")
    if not isinstance(redaction, str):
        raise ValueError("redaction must be a string")
    with tempfile.TemporaryDirectory(prefix="qualix-qdpx-") as tmp:
        out = Path(tmp) / "export.qdpx"
        qdpx_svc.export_qdpx(proj, out, redaction=redaction)
        payload = out.read_bytes()
    redaction_key = redaction.strip().lower()
    if redaction_key == "none":
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", proj.info().get("title") or "project")
        filename = f"{stem or 'project'}.qdpx"
    else:
        # Never leak the project title through the filename of a redacted
        # archive (the archive body itself uses masked/pseudonymous names).
        filename = "qualix-export.qdpx"
    return Response(content=payload, media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="{filename}"',
        "X-QDPX-Redaction": redaction_key,
    })


@_wrap
async def api_qdpx_import(proj: Project, request: Request, app: WebApp):
    from ..services import qdpx as qdpx_svc
    content_type = request.headers.get("content-type", "").lower()
    upload_bytes: bytes | None = None
    data: dict[str, Any] = {}
    if content_type.startswith("multipart/form-data"):
        form = await request.form()
        try:
            upload = form.get("file")
            if upload is None or not hasattr(upload, "read"):
                raise ValueError("file is required (multipart field 'file')")
            upload_bytes = bytes(await upload.read())
            for key in ("merge", "duplicate_policy", "parent_id"):
                value = form.get(key)
                if value is not None:
                    data[key] = str(value)
        finally:
            close_form = getattr(form, "close", None)
            if close_form is not None:
                await close_form()
    else:
        data = await app.body(request)
        allowed = {"path", "merge", "duplicate_policy", "parent_id"}
        unknown = sorted(set(data.keys()) - allowed)
        if unknown:
            raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
    merge = _as_bool(data.get("merge", False))
    duplicate_policy = data.get("duplicate_policy", "skip")
    if not isinstance(duplicate_policy, str):
        raise ValueError("duplicate_policy must be a string")
    parent_id = data.get("parent_id") or None
    if parent_id is not None and not isinstance(parent_id, str):
        raise ValueError("parent_id must be a string or null")
    if upload_bytes is not None:
        with tempfile.TemporaryDirectory(prefix="qualix-qdpx-") as tmp:
            upload_path = Path(tmp) / "import.qdpx"
            upload_path.write_bytes(upload_bytes)
            result = qdpx_svc.import_qdpx(
                proj, upload_path, parent_id=parent_id, merge=merge,
                duplicate_policy=duplicate_policy)
    elif "path" in data:
        raw_path = data.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError("path must be a non-empty string")
        result = qdpx_svc.import_qdpx(
            proj, raw_path.strip(), parent_id=parent_id, merge=merge,
            duplicate_policy=duplicate_policy)
    else:
        raise ValueError("file is required (multipart field 'file') or path")
    return result


def _viz_scope_param(request: Request) -> list[str] | None:
    raw = request.query_params.get("scope")
    if not raw:
        return None
    ids = [s.strip() for s in raw.split(",") if s.strip()]
    return ids or None


@_wrap
async def api_viz_options(proj: Project, request: Request, app: WebApp):
    if request.query_params:
        raise ValueError("unknown query parameter(s): "
                         + ", ".join(sorted(request.query_params.keys())))
    with _read_snapshot(proj):
        return _saved_query_json(viz_svc.options(proj))


@_wrap
async def api_viz_hierarchy(proj: Project, request: Request, app: WebApp):
    unknown = sorted(set(request.query_params.keys()) - {"scope"})
    if unknown:
        raise ValueError(f"unknown query parameter(s): {', '.join(unknown)}")
    scope = _viz_scope_param(request)
    with _read_snapshot(proj):
        return _saved_query_json(
            viz_svc.hierarchy_envelope(proj, scope_ids=scope))


@_wrap
async def api_viz_cooccurrence(proj: Project, request: Request, app: WebApp):
    unknown = sorted(set(request.query_params.keys()) - {"scope"})
    if unknown:
        raise ValueError(f"unknown query parameter(s): {', '.join(unknown)}")
    scope = _viz_scope_param(request)
    with _read_snapshot(proj):
        return _saved_query_json(
            viz_svc.cooccurrence_envelope(proj, scope_ids=scope))


@_wrap
async def api_viz_network(proj: Project, request: Request, app: WebApp):
    unknown = sorted(set(request.query_params.keys()) - {"mode", "scope"})
    if unknown:
        raise ValueError(f"unknown query parameter(s): {', '.join(unknown)}")
    mode = request.query_params.get("mode", "relationships")
    if mode not in ("relationships", "cooccurrence"):
        raise ValueError("mode must be one of: relationships, cooccurrence")
    scope = _viz_scope_param(request)
    with _read_snapshot(proj):
        return _saved_query_json(
            viz_svc.network_envelope(proj, mode=mode, scope_ids=scope))


@_wrap
async def api_viz_word_cloud(proj: Project, request: Request, app: WebApp):
    unknown = sorted(set(request.query_params.keys()) - {
        "scope", "min_length", "max_words", "stop_words"})
    if unknown:
        raise ValueError(f"unknown query parameter(s): {', '.join(unknown)}")
    scope = _viz_scope_param(request)
    try:
        min_length = int(request.query_params.get("min_length", "1"))
        max_words = int(request.query_params.get("max_words", "100"))
    except ValueError as exc:
        raise ValueError(
            "min_length and max_words must be integers") from exc
    use_stop = _as_bool(request.query_params.get("stop_words"), True)
    with _read_snapshot(proj):
        return _saved_query_json(viz_svc.word_cloud(
            proj, scope_ids=scope, min_length=min_length,
            max_words=max_words, use_stop_words=use_stop))


@_wrap
async def api_scope(proj: Project, request: Request, app: WebApp):
    if request.query_params:
        raise ValueError("unknown query parameter(s): "
                         + ", ".join(sorted(request.query_params.keys())))
    return _saved_query_json(scope_svc.scope_manifest(proj))


@_wrap
async def api_graph(proj: Project, request: Request, app: WebApp):
    mode = request.query_params.get("mode", "relationships")
    scope_ids = request.query_params.get("scope")
    scope = [s for s in scope_ids.split(",") if s] if scope_ids else None
    with _read_snapshot(proj):
        if mode == "cooccurrence":
            result = viz_svc.cooccurrence_graph(proj, scope_ids=scope)
        elif mode == "hierarchy":
            result = viz_svc.hierarchy_data(proj)
        else:
            result = viz_svc.relationship_graph(proj, scope_ids=scope)
        result = dict(result)
        result["privacy_revision"] = privacy_guard_svc.privacy_revision(proj)
        return result


def _export_worker(project_path: str, fmt: str,
                   config: dict[str, Any], report_id: str | None):
    proj = Project.open(project_path, readonly=True)
    try:
        return exports_svc.build_export(
            proj, fmt, config=config, report_id=report_id)
    finally:
        proj.close()


def _statement_export_worker(project_path: str, fmt: str):
    proj = Project.open(project_path, readonly=True)
    try:
        return identity_svc.export_use_statement(proj, fmt)
    finally:
        proj.close()


async def api_export(request: Request) -> Response:
    """Render a project export in a worker thread from a read-only snapshot."""
    app: WebApp = request.app.state.qualix
    try:
        data = await app.body(request)
    except ValueError as exc:
        return WebApp.fail(str(exc), 400)
    try:
        unknown = sorted(set(data.keys()) - {"format", "config", "report_id"})
        if unknown:
            raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
        fmt = _str_field(data, "format")
        if not fmt:
            raise ValueError("format is required")
        if "config" in data:
            config = data["config"]
            if not isinstance(config, dict):
                raise ValueError("config must be an object")
        else:
            config = {}
        if "report_id" in data:
            report_id = data["report_id"]
            if (not isinstance(report_id, str) or not report_id.strip()
                    or len(report_id) > 200):
                raise ValueError("report_id must be a non-empty string")
        else:
            report_id = None
    except ValueError as exc:
        return WebApp.fail(str(exc), 400)
    try:
        result = await run_in_threadpool(
            _export_worker, str(app.project_path), fmt, config, report_id)
    except KeyError as exc:
        return WebApp.fail(str(exc), 404)
    except FileNotFoundError as exc:
        return WebApp.fail(str(exc), 404)
    except ValueError as exc:
        if ("needs migration" in str(exc)
                or "older v5 build" in str(exc)):
            return WebApp.fail(str(exc), 409)
        return WebApp.fail(str(exc), 400)
    except PermissionError as exc:
        return WebApp.fail(str(exc), 409)
    except Exception as exc:
        return WebApp.fail(f"export failed: {type(exc).__name__}", 500)
    headers = {
        "Content-Disposition": f'attachment; filename="{result.filename}"',
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    preflight = getattr(result, "pii_preflight", None) or {}
    if preflight:
        headers["X-Qualix-PII-Findings"] = str(int(preflight.get("total") or 0))
    warnings = getattr(result, "warnings", None) or []
    if warnings:
        headers["X-Qualix-Warnings"] = " | ".join(str(w) for w in warnings)
    return Response(content=result.data, media_type=result.media_type,
                    headers=headers)


def _share_worker(project_path: str, fmt: str, config: dict[str, Any],
                  redaction: str | None, title: str | None):
    proj = Project.open(project_path, readonly=True)
    try:
        return share_svc.build_share(
            proj, fmt, config=config, redaction=redaction, title=title)
    finally:
        proj.close()


async def api_share(request: Request) -> Response:
    """Build a self-contained read-only static share package."""
    app: WebApp = request.app.state.qualix
    try:
        data = await app.body(request)
    except ValueError as exc:
        return WebApp.fail(str(exc), 400)
    try:
        unknown = sorted(set(data.keys()) - {
            "format", "config", "redaction", "title"})
        if unknown:
            raise ValueError(f"unknown request field(s): {', '.join(unknown)}")
        fmt = _str_field(data, "format").strip().lower()
        if not fmt:
            raise ValueError("format is required (html or zip)")
        if "config" in data:
            config = data["config"]
            if not isinstance(config, dict):
                raise ValueError("config must be an object")
        else:
            config = {}
        if "redaction" in data:
            redaction = data["redaction"]
            if not isinstance(redaction, str) or not redaction.strip():
                raise ValueError("redaction must be a non-empty string")
        else:
            redaction = share_svc.UNSET
        title = data.get("title") if "title" in data else None
        if title is not None and (not isinstance(title, str)
                                  or not title.strip() or len(title) > 200):
            raise ValueError("title must be a non-empty string <= 200 characters")
    except ValueError as exc:
        return WebApp.fail(str(exc), 400)
    try:
        result = await run_in_threadpool(
            _share_worker, str(app.project_path), fmt, config, redaction,
            title)
    except KeyError as exc:
        return WebApp.fail(str(exc), 404)
    except FileNotFoundError as exc:
        return WebApp.fail(str(exc), 404)
    except ValueError as exc:
        if ("needs migration" in str(exc)
                or "older v5 build" in str(exc)):
            return WebApp.fail(str(exc), 409)
        return WebApp.fail(str(exc), 400)
    except PermissionError as exc:
        return WebApp.fail(str(exc), 409)
    except Exception as exc:
        return WebApp.fail(f"share failed: {type(exc).__name__}", 500)
    headers = {
        "Content-Disposition": f'attachment; filename="{result.filename}"',
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    preflight = getattr(result, "pii_preflight", None) or {}
    if preflight:
        headers["X-Qualix-PII-Findings"] = str(int(preflight.get("total") or 0))
    warnings = getattr(result, "warnings", None) or []
    if warnings:
        headers["X-Qualix-Warnings"] = " | ".join(str(w) for w in warnings)
    return Response(content=result.data, media_type=result.media_type,
                    headers=headers)


async def api_export_formats(request: Request) -> Response:
    return JSONResponse({"formats": exports_svc.available_formats(),
                         "share_formats": list(share_svc.SHARE_FORMATS)})


# -- routing --------------------------------------------------------------

async def api_version(request: Request) -> Response:
    return JSONResponse({
        "app": "qualix",
        "version": "0.1.4",
        "api": "v1",
        "schema_version": SCHEMA_VERSION,
        "legacy_prefix": "/api",
        "docs": "/api/v1/openapi.json",
    })


async def api_ui_preferences(request: Request) -> Response:
    return JSONResponse(preferences_svc.get_ui_preferences())


async def api_ui_preferences_update(request: Request) -> Response:
    try:
        body = await WebApp.body(request)
        result = preferences_svc.set_ui_preferences(body)
    except ValueError as exc:
        return WebApp.fail(str(exc), 400)
    return JSONResponse(result)


def _export_block_enum() -> list[str]:
    return sorted(set(exports_svc.VALID_BLOCKS) | set(exports_svc.BLOCK_ALIASES))


def _export_config_schema() -> dict[str, Any]:
    blocks = _export_block_enum()
    return {
        "type": "object",
        "properties": {
            "blocks": {
                "type": "array", "minItems": 1,
                "items": {"oneOf": [
                    {"type": "string", "enum": blocks},
                    {"type": "object", "properties": {
                        "type": {"type": "string", "enum": blocks},
                        "title": {"type": "string", "minLength": 1},
                    }, "required": ["type"], "additionalProperties": False},
                ]},
            },
            "title": {"type": "string", "minLength": 1},
            "excluded_source_ids": {
                "type": "array", "uniqueItems": True,
                "items": {"type": "string", "minLength": 1}},
            "scope_ids": {
                "type": "array", "uniqueItems": True,
                "items": {"type": "string", "minLength": 1}},
            "redaction": {"type": "string",
                          "enum": list(exports_svc.VALID_REDACTIONS)},
            "dataset": {"type": "string",
                        "enum": ["extracts", "codebook", "cases", "memos"]},
            "include_project_level": {"type": "boolean"},
        },
        "additionalProperties": False,
    }


def _export_format_enum() -> list[str]:
    return sorted(exports_svc.FORMAT_ALIASES)


_OPENAPI_REQUEST_BODIES: dict[tuple[str, str], dict[str, Any]] = {
    ("POST", "/api/v1/ai/settings"): {
        "type": "object",
        "properties": {"enabled": {"type": "boolean"}},
        "required": ["enabled"], "additionalProperties": False,
    },
    ("POST", "/api/v1/ai/use-statement"): {
        "type": "object",
        "properties": {
            "text": {"type": "string", "maxLength": 20000},
            "user_id": {"type": "string", "minLength": 1},
            "expected_revision": {"type": "string", "minLength": 1},
        },
        "required": ["text", "expected_revision"],
        "additionalProperties": False,
    },
    ("PATCH", "/api/v1/ai/coder"): {
        "type": "object",
        "properties": {
            "visible": {"type": "boolean"},
            "user_id": {"type": "string", "minLength": 1},
        },
        "required": ["visible"], "additionalProperties": False,
    },
    ("POST", "/api/v1/prompts"): {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1, "maxLength": 200},
            "task": {"type": "string", "enum": [
                "general", "text", "code", "code_critic", "topic", "agent"]},
            "body": {"type": "string", "minLength": 1, "maxLength": 50000},
            "scope": {"type": "string",
                      "enum": ["global", "project", "user"]},
            "key": {"type": "string", "minLength": 1, "maxLength": 64},
            "owner_id": {"type": "string", "minLength": 1},
            "note": {"type": "string", "maxLength": 1000},
            "user_id": {"type": "string", "minLength": 1},
            "expected_privacy_revision": {"type": "integer", "minimum": 0},
            "draft_started_at": {"type": "string", "minLength": 1},
        },
        "required": ["name", "task", "body"],
        "additionalProperties": False,
    },
    ("PATCH", "/api/v1/prompts/{prompt_id}"): {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1, "maxLength": 200},
            "body": {"type": "string", "minLength": 1, "maxLength": 50000},
            "note": {"type": "string", "maxLength": 1000},
            "user_id": {"type": "string", "minLength": 1},
            "expected_version": {"type": "integer", "minimum": 0},
            "expected_privacy_revision": {"type": "integer", "minimum": 0},
            "draft_started_at": {"type": "string", "minLength": 1},
        },
        "minProperties": 1,
        "additionalProperties": False,
    },
    ("POST", "/api/v1/prompts/{prompt_id}/render"): {
        "type": "object",
        "properties": {
            "variables": {"type": "object"},
            "user_id": {"type": "string", "minLength": 1},
        },
        "additionalProperties": False,
    },
    ("POST", "/api/v1/chat/sessions"): {
        "type": "object",
        "properties": {
            "title": {"type": "string", "minLength": 1, "maxLength": 200},
            "prompt_id": {"type": "string", "minLength": 1},
            "user_id": {"type": "string", "minLength": 1},
            "expected_privacy_revision": {"type": "integer", "minimum": 0},
            "draft_started_at": {"type": "string", "minLength": 1},
        },
        "additionalProperties": False,
    },
    ("POST", "/api/v1/chat/sessions/{session_id}/messages"): {
        "type": "object",
        "properties": {
            "message": {"type": "string", "minLength": 1, "maxLength": 20000},
            "prompt_id": {"type": "string", "minLength": 1},
            "source_ids": {"type": "array", "maxItems": 20,
                           "uniqueItems": True,
                           "items": {"type": "string", "minLength": 1}},
            "title": {"type": "string", "minLength": 1, "maxLength": 200},
            "user_id": {"type": "string", "minLength": 1},
            "expected_privacy_revision": {"type": "integer", "minimum": 0},
            "draft_started_at": {"type": "string", "minLength": 1},
        },
        "required": ["message"], "additionalProperties": False,
    },
    ("POST", "/api/v1/chat/send"): {
        "type": "object",
        "properties": {
            "message": {"type": "string", "minLength": 1, "maxLength": 20000},
            "session_id": {"type": "string", "minLength": 1},
            "prompt_id": {"type": "string", "minLength": 1},
            "source_ids": {"type": "array", "maxItems": 20,
                           "uniqueItems": True,
                           "items": {"type": "string", "minLength": 1}},
            "title": {"type": "string", "minLength": 1, "maxLength": 200},
            "user_id": {"type": "string", "minLength": 1},
            "expected_privacy_revision": {"type": "integer", "minimum": 0},
            "draft_started_at": {"type": "string", "minLength": 1},
        },
        "required": ["message"], "additionalProperties": False,
    },
    ("POST", "/api/v1/chat/sessions/{session_id}/messages/{message_id}/memo"): {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1, "maxLength": 200},
            "user_id": {"type": "string", "minLength": 1},
        },
        "additionalProperties": False,
    },
    ("POST", "/api/v1/share"): {
        "type": "object",
        "properties": {
            "format": {"type": "string", "enum": ["html", "zip"]},
            "redaction": {"type": "string",
                          "enum": ["none", "masked", "consented"]},
            "title": {"type": "string", "minLength": 1, "maxLength": 200},
            "config": {"type": "object"},
        },
        "required": ["format"],
        "additionalProperties": False,
    },
    ("POST", "/api/v1/exports/share"): {
        "type": "object",
        "properties": {
            "format": {"type": "string", "enum": ["html", "zip"]},
            "redaction": {"type": "string",
                          "enum": ["none", "masked", "consented"]},
            "title": {"type": "string", "minLength": 1, "maxLength": 200},
            "config": {"type": "object"},
        },
        "required": ["format"],
        "additionalProperties": False,
    },
    ("POST", "/api/v1/chat/provider/preview"): {
        "type": "object",
        "properties": {
            "message": {"type": "string", "minLength": 1, "maxLength": 20000},
            "session_id": {"type": "string", "minLength": 1},
            "prompt_id": {"type": "string", "minLength": 1},
            "source_ids": {"type": "array", "maxItems": 20,
                           "uniqueItems": True,
                           "items": {"type": "string", "minLength": 1}},
            "title": {"type": "string", "minLength": 1, "maxLength": 200},
            "provider": {"type": "object"},
            "user_id": {"type": "string", "minLength": 1},
            "expected_privacy_revision": {"type": "integer", "minimum": 0},
            "draft_started_at": {"type": "string", "minLength": 1},
        },
        "required": ["message", "provider"],
        "additionalProperties": False,
    },
    ("POST", "/api/v1/chat/provider/send"): {
        "type": "object",
        "properties": {
            "message": {"type": "string", "minLength": 1, "maxLength": 20000},
            "session_id": {"type": "string", "minLength": 1},
            "prompt_id": {"type": "string", "minLength": 1},
            "source_ids": {"type": "array", "maxItems": 20,
                           "uniqueItems": True,
                           "items": {"type": "string", "minLength": 1}},
            "title": {"type": "string", "minLength": 1, "maxLength": 200},
            "provider": {"type": "object"},
            "consent_token": {"type": "string", "minLength": 1},
            "user_id": {"type": "string", "minLength": 1},
            "expected_privacy_revision": {"type": "integer", "minimum": 0},
            "draft_started_at": {"type": "string", "minLength": 1},
        },
        "required": ["message", "provider", "consent_token"],
        "additionalProperties": False,
    },
    ("POST", "/api/v1/saved-queries"): {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1, "maxLength": 200},
            "query_type": {"type": "string",
                           "enum": ["text_search", "coding", "qql"]},
            "criteria": {"type": "object"},
            "description": {"type": "string", "maxLength": 2000},
            "user_id": {"type": "string", "minLength": 1},
        },
        "required": ["name", "query_type", "criteria"],
        "additionalProperties": False,
    },
    ("PATCH", "/api/v1/saved-queries/{query_id}"): {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1, "maxLength": 200},
            "description": {"type": "string", "maxLength": 2000},
            "criteria": {"type": "object"},
            "user_id": {"type": "string", "minLength": 1},
        },
        "minProperties": 1,
        "additionalProperties": False,
    },
    ("POST", "/api/v1/queries/qql"): {
        "type": "object",
        "properties": {
            "expression": {"type": "string", "minLength": 1,
                           "maxLength": 5000},
            "scope_ids": {"type": "array", "uniqueItems": True,
                          "items": {"type": "string", "minLength": 1}},
        },
        "required": ["expression"], "additionalProperties": False,
    },
    ("POST", "/api/v1/queries/human-ai-comparison"): {
        "type": "object",
        "properties": {
            "code_id": {"type": "string", "minLength": 1},
            "source_ids": {
                "type": "array", "minItems": 1, "uniqueItems": True,
                "items": {"type": "string", "minLength": 1}},
        },
        "additionalProperties": False,
    },
    ("PATCH", "/api/v1/ai/autonomy"): {
        "type": "object",
        "properties": {
            "mode": {"type": "string",
                     "enum": ["review", "cruise", "full_auto"]},
            "confirm": {"type": "string"},
            "expires_at": {"type": "string"},
            "user_id": {"type": "string"},
            "policy": {
                "type": "object",
                "properties": {
                    "min_confidence": {"type": "number",
                                       "minimum": 0, "maximum": 1},
                    "max_auto_confirms_per_run": {
                        "type": "integer", "minimum": 1, "maximum": 1000},
                    "max_auto_confirms_per_source": {
                        "type": "integer", "minimum": 1, "maximum": 1000},
                    "allowed_code_ids": {
                        "type": "array", "uniqueItems": True,
                        "items": {"type": "string", "minLength": 1}},
                    "denied_code_ids": {
                        "type": "array", "uniqueItems": True,
                        "items": {"type": "string", "minLength": 1}},
                    "require_consent": {"type": "boolean"},
                },
                "additionalProperties": False,
            },
        },
        "required": ["user_id"],
        "additionalProperties": False,
    },
    ("POST", "/api/v1/ai/autonomy/evaluate"): {
        "type": "object",
        "properties": {
            "run_id": {"type": "string", "minLength": 1},
            "user_id": {"type": "string", "minLength": 1},
        },
        "additionalProperties": False,
    },
    ("POST", "/api/v1/ai/autonomy/exceptions/{exception_id}/resolve"): {
        "type": "object",
        "properties": {
            "action": {"type": "string",
                       "enum": ["confirm", "reject", "dismiss"]},
            "user_id": {"type": "string"},
            "note": {"type": "string", "maxLength": 4000},
        },
        "required": ["action", "user_id"], "additionalProperties": False,
    },
    ("POST", "/api/v1/ai/autonomy/lock"): {
        "type": "object",
        "properties": {
            "locked": {"type": "boolean"},
            "actor": {"type": "string", "maxLength": 200},
            "reason": {"type": "string", "maxLength": 500},
            "confirm": {"type": "string"},
            "user_id": {"type": "string"},
        },
        "required": ["locked", "user_id"], "additionalProperties": False,
    },
    ("POST", "/api/v1/ai/providers/preview"): {
        "type": "object",
        "properties": {
            "source_id": {"type": "string", "minLength": 1},
            "provider": {"type": "object"},
            "prompt_name": {"type": "string"},
            "prompt_template": {"type": "string"},
            "params": {"type": "object"},
        },
        "required": ["source_id"], "additionalProperties": False,
    },
    ("POST", "/api/v1/ai/providers/run"): {
        "type": "object",
        "properties": {
            "source_id": {"type": "string", "minLength": 1},
            "provider": {"type": "object"},
            "consent_token": {"type": "string", "minLength": 1},
            "prompt_name": {"type": "string"},
            "prompt_template": {"type": "string"},
            "params": {"type": "object"},
            "created_by": {"type": "string"},
            "idempotency_key": {"type": "string", "minLength": 1,
                                "maxLength": 200},
            "request_id": {"type": "string", "minLength": 1,
                           "maxLength": 100},
        },
        "required": ["source_id", "consent_token"],
        "additionalProperties": False,
    },
    ("POST", "/api/v1/ai/providers/cancel"): {
        "type": "object",
        "properties": {
            "request_id": {"type": "string", "minLength": 1,
                           "maxLength": 100},
        },
        "required": ["request_id"], "additionalProperties": False,
    },
    ("POST", "/api/v1/logbook"): {
        "type": "object",
        "properties": {
            "title": {"type": "string", "minLength": 1, "maxLength": 200},
            "body": {"type": "string", "maxLength": 20000},
            "kind": {"type": "string", "enum": [
                "note", "decision", "reflection", "method", "event"]},
            "tags": {"type": "array", "maxItems": 20, "uniqueItems": True,
                     "items": {"type": "string", "minLength": 1,
                               "maxLength": 40}},
            "links": {"type": "array", "maxItems": 50, "uniqueItems": True,
                      "items": {"type": "string", "minLength": 1}},
            "occurred_at": {"type": "string"},
            "user_id": {"type": "string", "minLength": 1},
            "expected_privacy_revision": {"type": "integer", "minimum": 0},
            "draft_started_at": {"type": "string", "format": "date-time"},
        },
        "required": ["title"], "additionalProperties": False,
    },
    ("PATCH", "/api/v1/logbook/{entry_id}"): {
        "type": "object",
        "properties": {
            "title": {"type": "string", "minLength": 1, "maxLength": 200},
            "body": {"type": "string", "maxLength": 20000},
            "kind": {"type": "string", "enum": [
                "note", "decision", "reflection", "method", "event"]},
            "tags": {"type": "array", "maxItems": 20, "uniqueItems": True,
                     "items": {"type": "string", "minLength": 1,
                               "maxLength": 40}},
            "links": {"type": "array", "maxItems": 50, "uniqueItems": True,
                      "items": {"type": "string", "minLength": 1}},
            "occurred_at": {"type": "string"},
            "user_id": {"type": "string", "minLength": 1},
            "expected_revision": {"type": "integer", "minimum": 0},
            "expected_privacy_revision": {"type": "integer", "minimum": 0},
            "draft_started_at": {"type": "string", "format": "date-time"},
        },
        "minProperties": 1,
        "additionalProperties": False,
    },
    ("POST", "/api/v1/privacy/consents"): {
        "type": "object",
        "properties": {
            "participant_code": {"type": "string", "minLength": 1, "maxLength": 80},
            "participant_name": {"type": "string", "maxLength": 300},
            "contact": {"type": "string", "maxLength": 300},
            "status": {"type": "string",
                       "enum": ["granted", "pending", "declined"]},
            "purposes": {"type": "array", "minItems": 1,
                         "items": {"type": "string", "enum": [
                             "analysis", "quotation", "sharing", "ai_processing"]}},
            "consent_reference": {"type": "string", "maxLength": 500},
            "granted_at": {"type": ["string", "null"]},
            "expires_at": {"type": ["string", "null"]},
            "notes": {"type": "string", "maxLength": 4000},
            "source_ids": {"type": "array", "uniqueItems": True,
                           "items": {"type": "string", "minLength": 1}},
            "user_id": {"type": ["string", "null"]},
        },
        "required": ["participant_code"], "additionalProperties": False,
    },
    ("PATCH", "/api/v1/privacy/consents/{consent_id}"): {
        "type": "object",
        "properties": {
            "participant_name": {"type": "string", "maxLength": 300},
            "contact": {"type": "string", "maxLength": 300},
            "status": {"type": "string",
                       "enum": ["granted", "pending", "declined"]},
            "purposes": {"type": "array", "minItems": 1,
                         "items": {"type": "string", "enum": [
                             "analysis", "quotation", "sharing", "ai_processing"]}},
            "consent_reference": {"type": "string", "maxLength": 500},
            "granted_at": {"type": ["string", "null"]},
            "expires_at": {"type": ["string", "null"]},
            "notes": {"type": "string", "maxLength": 4000},
        },
        "additionalProperties": False,
    },
    ("POST", "/api/v1/privacy/consents/{consent_id}/sources"): {
        "type": "object",
        "properties": {
            "source_ids": {"type": "array", "minItems": 1, "uniqueItems": True,
                           "items": {"type": "string", "minLength": 1}},
        },
        "required": ["source_ids"], "additionalProperties": False,
    },
    ("POST", "/api/v1/privacy/consents/{consent_id}/withdraw"): {
        "type": "object",
        "properties": {
            "source_ids": {"type": ["array", "null"], "minItems": 1,
                           "uniqueItems": True,
                           "items": {"type": "string", "minLength": 1}},
            "reason": {"type": "string", "maxLength": 1000},
        },
        "additionalProperties": False,
    },
    ("POST", "/api/v1/privacy/sources/withdraw"): {
        "type": "object",
        "properties": {
            "source_ids": {"type": "array", "minItems": 1, "uniqueItems": True,
                           "items": {"type": "string", "minLength": 1}},
            "reason": {"type": "string", "maxLength": 1000},
        },
        "required": ["source_ids"], "additionalProperties": False,
    },
    ("POST", "/api/v1/privacy/pii/scan"): {
        "type": "object",
        "properties": {"source_id": {"type": ["string", "null"], "minLength": 1}},
        "additionalProperties": False,
    },
    ("PATCH", "/api/v1/privacy/settings"): {
        "type": "object",
        "properties": {
            "retention_days": {"type": ["integer", "null"], "minimum": 1,
                               "maximum": 36500},
            "require_consent_for_ai": {"type": "boolean"},
        },
        "additionalProperties": False,
    },
    ("PATCH", "/api/v1/mcp/settings"): {
        "type": "object",
        "properties": {
            "enabled": {"type": "boolean"},
            "mode": {"type": "string",
                     "enum": ["read_only", "sandboxed", "full"]},
            "write_tools": {"type": "array", "uniqueItems": True,
                            "items": {"type": "string", "enum": [
                                "create_code", "create_memo", "code_span",
                                "rename_code", "move_code",
                                "merge_codes"]}},
            "tool_allowlist": {"type": "array", "uniqueItems": True,
                               "items": {"type": "string", "enum": [
                                   "project_info", "list_sources", "get_source",
                                   "search_text", "list_codes",
                                   "coding_summary", "list_codebook_tree",
                                   "list_memos", "get_memo",
                                   "consent_state", "audit_verify",
                                   "create_code", "create_memo",
                                   "code_span", "rename_code", "move_code",
                                   "merge_codes"]}},
        },
        "minProperties": 1,
        "additionalProperties": False,
    },
    ("POST", "/api/v1/exports"): {
        "type": "object",
        "properties": {
            "format": {"type": "string", "enum": _export_format_enum()},
            "config": _export_config_schema(),
            "report_id": {"type": "string", "minLength": 1,
                          "maxLength": 200},
        },
        "required": ["format"], "additionalProperties": False,
    },
}


async def api_openapi(request: Request) -> Response:
    """Small machine-readable OpenAPI 3.1 description of the v1 API surface."""
    paths: dict[str, dict[str, Any]] = {}
    seen_operation_ids: set[str] = set()
    for r in request.app.routes:
        path = getattr(r, "path", "")
        if not path.startswith("/api/v1/") or path == "/api/v1/openapi.json":
            continue
        if isinstance(r, Mount):
            continue
        entry = paths.setdefault(path, {})
        methods = getattr(r, "methods", None) or {"GET"}
        slug = re.sub(r"[^A-Za-z0-9]+", "_",
                      path[len("/api/v1/"):]).strip("_").lower() or "root"
        param_names = re.findall(r"\{([^}]+)\}", path)
        for method in sorted(methods):
            if method in ("HEAD", "OPTIONS"):
                continue
            op_id = f"{method.lower()}_{slug}"
            if op_id in seen_operation_ids:
                suffix = 2
                while f"{op_id}_{suffix}" in seen_operation_ids:
                    suffix += 1
                op_id = f"{op_id}_{suffix}"
            seen_operation_ids.add(op_id)
            op: dict[str, Any] = {
                "operationId": op_id,
                "summary": getattr(r, "name", "") or "qualix API endpoint",
                "tags": [path[len("/api/v1/"):].split("/")[0]],
                "responses": {
                    "200": {
                        "description": "OK",
                        "content": {"application/json": {
                            "schema": {"type": "object"}}},
                    },
                    "default": {
                        "description": "Error",
                        "content": {"application/json": {
                            "schema": {"$ref": "#/components/schemas/Error"}}},
                    },
                },
            }
            if path == "/api/v1/exports" and method == "POST":
                op["responses"]["200"] = {
                    "description": "Export file bytes",
                    "headers": {
                        "Content-Disposition": {
                            "schema": {"type": "string"},
                            "description": "attachment; filename=…",
                        },
                        "Cache-Control": {"schema": {"type": "string"}},
                    },
                    "content": {
                        media_type: {
                            "schema": {"type": "string", "format": "binary"}}
                        for media_type in (
                            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                            "application/pdf", "text/html", "text/markdown",
                            "text/csv", "text/tab-separated-values",
                            "application/json", "application/xml",
                        )
                    },
                }
                for status in ("400", "404", "409", "500"):
                    op["responses"][status] = {
                        "description": "Error",
                        "content": {"application/json": {
                            "schema": {"$ref": "#/components/schemas/Error"}}},
                    }
            if path in ("/api/v1/share", "/api/v1/exports/share") and method == "POST":
                op["responses"]["200"] = {
                    "description": "Static read-only share package",
                    "headers": {
                        "Content-Disposition": {
                            "schema": {"type": "string"},
                            "description": "attachment; filename=…",
                        },
                        "Cache-Control": {"schema": {"type": "string"}},
                        "X-Content-Type-Options": {"schema": {"type": "string"}},
                    },
                    "content": {
                        "text/html": {"schema": {"type": "string"}},
                        "application/zip": {"schema": {
                            "type": "string", "format": "binary"}},
                    },
                }
                for status in ("400", "404", "409", "500"):
                    op["responses"][status] = {
                        "description": "Error",
                        "content": {"application/json": {
                            "schema": {"$ref": "#/components/schemas/Error"}}},
                    }
            if path == "/api/v1/exports/formats" and method == "GET":
                op["responses"]["200"] = {
                    "description": "Supported export formats",
                    "content": {"application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "formats": {
                                    "type": "array",
                                    "items": {"$ref": "#/components/schemas/ExportFormatInfo"},
                                },
                            },
                            "required": ["formats"],
                        }}},
                }
            if path == "/api/v1/ai/eval/benchmark" and method == "GET":
                op["parameters"] = [{
                    "name": "format", "in": "query", "required": False,
                    "description": "Report format: json (default), md or markdown",
                    "schema": {"type": "string",
                               "enum": ["json", "md", "markdown"],
                               "default": "json"},
                }]
                op["responses"]["200"] = {
                    "description": "AI quality benchmark report",
                    "headers": {
                        "Cache-Control": {"schema": {"type": "string"}},
                        "X-Content-Type-Options": {"schema": {"type": "string"}},
                    },
                    "content": {
                        "application/json": {"schema": {"type": "object"}},
                        "text/markdown": {"schema": {"type": "string"}},
                    },
                }
                op["responses"]["400"] = {
                    "description": "Invalid format",
                    "content": {"application/json": {
                        "schema": {"$ref": "#/components/schemas/Error"}}},
                }
            if path == "/api/v1/ai/eval/fixtures" and method == "GET":
                op["responses"]["200"] = {
                    "description": "Built-in benchmark fixtures",
                    "headers": {
                        "Cache-Control": {"schema": {"type": "string"}},
                        "X-Content-Type-Options": {"schema": {"type": "string"}},
                    },
                    "content": {"application/json": {"schema": {
                        "type": "object",
                        "properties": {
                            "fixtures": {"type": "array",
                                         "items": {"type": "object"}},
                            "prompt_golden_cases": {"type": "integer"},
                        },
                        "required": ["fixtures", "prompt_golden_cases"],
                    }}},
                }
            if path == "/api/v1/mcp" and method == "POST":
                op["security"] = [{"bearerAuth": []}]
                op["responses"]["200"] = {
                    "description": "JSON-RPC 2.0 response",
                    "headers": {
                        "Cache-Control": {"schema": {"type": "string"}},
                        "X-Content-Type-Options": {"schema": {"type": "string"}},
                    },
                    "content": {"application/json": {
                        "schema": {"type": "object"}}},
                }
                op["responses"]["202"] = {
                    "description": "Notification accepted (no response body)"}
                op["responses"]["401"] = {
                    "description": "Missing/invalid/expired bearer token",
                    "content": {"application/json": {
                        "schema": {"$ref": "#/components/schemas/Error"}}},
                }
            if path == "/api/v1/prompts" and method == "GET":
                op["parameters"] = [
                    {"name": "user_id", "in": "query", "required": False,
                     "schema": {"type": "string"}},
                    {"name": "task", "in": "query", "required": False,
                     "schema": {"type": "string", "enum": [
                         "general", "text", "code", "code_critic",
                         "topic", "agent"]}},
                    {"name": "scope", "in": "query", "required": False,
                     "schema": {"type": "string",
                                "enum": ["global", "project", "user"]}},
                ]
            if (path == "/api/v1/prompts/{prompt_id}"
                    and method in ("GET", "DELETE")):
                op["parameters"] = [{
                    "name": "user_id", "in": "query", "required": False,
                    "schema": {"type": "string"},
                }]
            if path == "/api/v1/chat/sessions" and method == "GET":
                op["parameters"] = [
                    {"name": "user_id", "in": "query", "required": False,
                     "schema": {"type": "string"}},
                    {"name": "limit", "in": "query", "required": False,
                     "schema": {"type": "integer", "minimum": 1,
                                "maximum": 200, "default": 100}},
                ]
            audit_filter_params = [
                {"name": "type", "in": "query", "required": False,
                 "schema": {"type": "string"}},
                {"name": "types", "in": "query", "required": False,
                 "description": "Comma-separated event types",
                 "schema": {"type": "string"}},
                {"name": "user_id", "in": "query", "required": False,
                 "schema": {"type": "string"}},
                {"name": "item_id", "in": "query", "required": False,
                 "schema": {"type": "string"}},
                {"name": "since", "in": "query", "required": False,
                 "description": "YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ",
                 "schema": {"type": "string"}},
                {"name": "until", "in": "query", "required": False,
                 "description": "YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ",
                 "schema": {"type": "string"}},
                {"name": "search", "in": "query", "required": False,
                 "schema": {"type": "string"}},
                {"name": "order", "in": "query", "required": False,
                 "schema": {"type": "string", "enum": ["asc", "desc"],
                            "default": "asc"}},
            ]
            if path == "/api/v1/audit" and method == "GET":
                op["parameters"] = audit_filter_params + [
                    {"name": "limit", "in": "query", "required": False,
                     "schema": {"type": "integer", "minimum": 1,
                                "maximum": 1000, "default": 200}},
                    {"name": "offset", "in": "query", "required": False,
                     "schema": {"type": "integer", "minimum": 0,
                                "default": 0}},
                ]
            if path == "/api/v1/audit/export" and method == "GET":
                op["parameters"] = [{
                    "name": "format", "in": "query", "required": False,
                    "description": "json (default), csv, html or md",
                    "schema": {"type": "string",
                               "enum": ["json", "csv", "html", "md",
                                        "markdown"],
                               "default": "json"},
                }] + audit_filter_params
                op["responses"]["200"] = {
                    "description": "Audit export file",
                    "headers": {
                        "Content-Disposition": {
                            "schema": {"type": "string"}},
                        "Cache-Control": {"schema": {"type": "string"}},
                        "X-Content-Type-Options": {
                            "schema": {"type": "string"}},
                    },
                    "content": {
                        "application/json": {"schema": {
                            "type": "object"}},
                        "text/csv": {"schema": {"type": "string"}},
                        "text/html": {"schema": {"type": "string"}},
                        "text/markdown": {"schema": {"type": "string"}},
                    },
                }
                op["responses"]["400"] = {
                    "description": "Invalid format or filters",
                    "content": {"application/json": {
                        "schema": {"$ref": "#/components/schemas/Error"}}},
                }
            if path == "/api/v1/saved-queries" and method == "GET":
                op["parameters"] = [{
                    "name": "type", "in": "query", "required": False,
                    "schema": {"type": "string",
                               "enum": ["text_search", "coding", "qql"]},
                }]
                op["responses"]["200"] = {
                    "description": "Saved queries",
                    "headers": {
                        "Cache-Control": {"schema": {"type": "string"}},
                        "X-Content-Type-Options": {"schema": {"type": "string"}},
                    },
                    "content": {"application/json": {"schema": {
                        "type": "object",
                        "properties": {
                            "queries": {"type": "array",
                                        "items": {"type": "object"}},
                            "count": {"type": "integer"},
                        },
                        "required": ["queries", "count"],
                    }}},
                }
            if path == "/api/v1/saved-queries/{query_id}/run" and method == "POST":
                op["responses"]["200"] = {
                    "description": "Saved query result",
                    "headers": {
                        "Cache-Control": {"schema": {"type": "string"}},
                        "X-Content-Type-Options": {"schema": {"type": "string"}},
                    },
                    "content": {"application/json": {"schema": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "object"},
                            "query_type": {"type": "string"},
                            "result": {"type": "object"},
                            "total": {"type": "integer"},
                        },
                        "required": ["query", "query_type", "result", "total"],
                    }}},
                }
            if path == "/api/v1/ai/use-statement/export" and method == "GET":
                op["parameters"] = [{
                    "name": "format", "in": "query", "required": True,
                    "description": "md, html, docx, xlsx, json or pdf",
                    "schema": {"type": "string",
                               "enum": ["md", "html", "docx", "xlsx", "json",
                                        "pdf"]},
                }]
                op["responses"]["200"] = {
                    "description": "AI-use statement export file",
                    "headers": {
                        "Content-Disposition": {"schema": {"type": "string"}},
                        "Cache-Control": {"schema": {"type": "string"}},
                        "X-Content-Type-Options": {
                            "schema": {"type": "string"}},
                    },
                    "content": {
                        "application/pdf": {
                            "schema": {"type": "string",
                                       "format": "binary"}},
                        "application/json": {"schema": {"type": "object"}},
                        "text/html": {"schema": {"type": "string"}},
                        "text/markdown": {"schema": {"type": "string"}},
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": {
                            "schema": {"type": "string",
                                       "format": "binary"}},
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": {
                            "schema": {"type": "string",
                                       "format": "binary"}},
                    },
                }
                op["responses"]["400"] = {
                    "description": "Invalid format",
                    "content": {"application/json": {
                        "schema": {"$ref": "#/components/schemas/Error"}}},
                }
            if path == "/api/v1/logbook" and method == "GET":
                op["parameters"] = [
                    {"name": name, "in": "query", "required": False,
                     "schema": {"type": "string"}}
                    for name in ("search", "tag", "link", "kind")
                ] + [
                    {"name": "limit", "in": "query", "required": False,
                     "schema": {"type": "integer", "minimum": 1,
                                "maximum": 1000, "default": 200}},
                    {"name": "offset", "in": "query", "required": False,
                     "schema": {"type": "integer", "minimum": 0,
                                "default": 0}},
                ]
                op["responses"]["200"] = {
                    "description": "Logbook entries page",
                    "headers": {
                        "Cache-Control": {"schema": {"type": "string"}},
                        "X-Content-Type-Options": {"schema": {"type": "string"}},
                    },
                    "content": {"application/json": {"schema": {
                        "type": "object",
                        "properties": {
                            "entries": {"type": "array",
                                        "items": {"type": "object"}},
                            "tags": {"type": "array",
                                     "items": {"type": "object"}},
                            "count": {"type": "integer"},
                            "total": {"type": "integer"},
                            "has_more": {"type": "boolean"},
                            "privacy_revision": {"type": "integer"},
                        },
                        "required": ["entries", "tags", "count", "total",
                                     "has_more", "privacy_revision"],
                    }}},
                }
            if path == "/api/v1/logbook/export" and method == "GET":
                op["parameters"] = [
                    {"name": "format", "in": "query", "required": True,
                     "description": "md, html, json or pdf",
                     "schema": {"type": "string",
                                "enum": ["md", "html", "json", "pdf"]}},
                ] + [
                    {"name": name, "in": "query", "required": False,
                     "schema": {"type": "string"}}
                    for name in ("search", "tag", "link", "kind")
                ]
                op["responses"]["200"] = {
                    "description": "Logbook export file",
                    "headers": {
                        "Content-Disposition": {"schema": {"type": "string"}},
                        "Cache-Control": {"schema": {"type": "string"}},
                        "X-Content-Type-Options": {
                            "schema": {"type": "string"}},
                    },
                    "content": {
                        "application/json": {"schema": {"type": "object"}},
                        "application/pdf": {"schema": {"type": "string",
                                                       "format": "binary"}},
                        "text/markdown": {"schema": {"type": "string"}},
                        "text/html": {"schema": {"type": "string"}},
                    },
                }
                op["responses"]["400"] = {
                    "description": "Invalid format or filters",
                    "content": {"application/json": {
                        "schema": {"$ref": "#/components/schemas/Error"}}},
                }
            if param_names:
                existing_params = [
                    item for item in op.get("parameters", [])
                    if item.get("in") != "path"]
                op["parameters"] = [
                    {"name": name, "in": "path", "required": True,
                     "schema": {"type": "string"}}
                    for name in param_names
                ] + existing_params
            if method in ("POST", "PATCH", "PUT"):
                schema = _OPENAPI_REQUEST_BODIES.get((method, path))
                if schema is not None:
                    op["requestBody"] = {
                        "required": True,
                        "content": {"application/json": {"schema": schema}},
                    }
                    if path.startswith("/api/v1/ai/providers") or path.endswith("/ai/settings"):
                        for status in ("400", "409", "502", "504"):
                            op["responses"][status] = {
                                "description": "Error",
                                "content": {"application/json": {
                                    "schema": {"$ref": "#/components/schemas/Error"}}},
                            }
                else:
                    op["requestBody"] = {
                        "required": method != "POST",
                        "content": {"application/json": {
                            "schema": {"type": "object"}}},
                    }
            entry[method.lower()] = op
    return JSONResponse({
        "openapi": "3.1.0",
        "info": {
            "title": "qualix local API",
            "version": "1.0.0",
            "description": "Local-first QDA project API. Legacy routes under "
                           "/api remain available as aliases during migration.",
        },
        "servers": [{"url": "http://127.0.0.1:8765"}],
        "paths": paths,
        "components": {
            "schemas": {
                "Error": {
                    "type": "object",
                    "properties": {"error": {"type": "string"}},
                    "required": ["error"],
                },
                "ExportFormatInfo": {
                    "type": "object",
                    "properties": {
                        "format": {"type": "string"},
                        "media_type": {"type": "string"},
                        "extension": {"type": "string"},
                    },
                    "required": ["format", "media_type", "extension"],
                },
                "ExportConfig": _export_config_schema(),
            },
            "securitySchemes": {
                "bearerAuth": {
                    "type": "http", "scheme": "bearer",
                    "description": "Project MCP token (qmx_...) with read/write scope",
                },
            },
        },
    })


def create_app(project_path: str | Path) -> Starlette:
    qualix = WebApp(project_path)
    api_routes = [
        Route("/api/project", api_project),
        Route("/api/audit", api_audit),
        Route("/api/audit/verify", api_audit_verify),
        Route("/api/audit/stats", api_audit_stats),
        Route("/api/audit/event-types", api_audit_event_types),
        Route("/api/audit/export", api_audit_export),
        Route("/api/ai/runs/{run_id}", api_ai_run_detail),
        Route("/api/undo", api_undo, methods=["POST"]),
        Route("/api/redo", api_redo, methods=["POST"]),
        Route("/api/tree", api_tree),
        Route("/api/tree-search", api_tree_search),
        Route("/api/items", api_item_create, methods=["POST"]),
        Route("/api/items/{item_id}", api_item_update, methods=["PATCH"]),
        Route("/api/items/{item_id}", api_item_delete, methods=["DELETE"]),
        Route("/api/sources", api_sources),
        Route("/api/sources", api_source_create, methods=["POST"]),
        Route("/api/sources/{source_id}", api_source_get),
        Route("/api/imports/defaults", api_import_defaults_get),
        Route("/api/imports/defaults", api_import_defaults_update,
              methods=["PATCH"]),
        Route("/api/sources/{source_id}", api_source_update, methods=["PATCH"]),
        Route("/api/sources/{source_id}/content", api_source_content),
        Route("/api/sources/{source_id}/original", api_source_original_attach,
              methods=["POST"]),
        Route("/api/references", api_reference_create, methods=["POST"]),
        Route("/api/references/in-vivo", api_reference_in_vivo, methods=["POST"]),
        Route("/api/references/batch", api_reference_batch, methods=["POST"]),
        Route("/api/references/{reference_id}", api_reference_update, methods=["PATCH"]),
        Route("/api/references/{reference_id}", api_reference_delete, methods=["DELETE"]),
        Route("/api/coding/prefs", api_coding_prefs),
        Route("/api/coding/recent", api_coding_recent, methods=["POST"]),
        Route("/api/coding/favorites/{code_id}", api_coding_favorite, methods=["POST"]),
        Route("/api/coding/shortcuts/{slot}", api_coding_shortcut, methods=["PUT"]),
        Route("/api/codes", api_codes_summary),
        Route("/api/codebook/tree", api_codebook_tree),
        Route("/api/codes/{code_id}/move", api_code_move, methods=["POST"]),
        Route("/api/codes/{code_id}/dependencies", api_code_dependencies),
        Route("/api/codes/{code_id}", api_code_refs),
        Route("/api/codes/{code_id}", api_code_update, methods=["PATCH"]),
        Route("/api/codes/{code_id}", api_code_delete, methods=["DELETE"]),
        Route("/api/codebook/export", api_codebook_export, methods=["POST"]),
        Route("/api/codebook/import/preview", api_codebook_import_preview, methods=["POST"]),
        Route("/api/codebook/import", api_codebook_import, methods=["POST"]),
        Route("/api/codebook/split/preview", api_codebook_split_preview, methods=["POST"]),
        Route("/api/codebook/split", api_codebook_split_apply, methods=["POST"]),
        Route("/api/codebook/delete/preview", api_codebook_delete_preview,
              methods=["POST"]),
        Route("/api/coders", api_coders),
        Route("/api/users", api_users, methods=["GET", "POST"]),
        Route("/api/users/me", api_users_me),
        Route("/api/users/active", api_users_active, methods=["GET", "POST"]),
        Route("/api/users/{user_id}", api_user_update, methods=["PATCH"]),
        Route("/api/users/{user_id}/{action}", api_user_action,
              methods=["POST"]),
        Route("/api/identity/active-user", api_identity_active,
              methods=["GET", "POST"]),
        Route("/api/user-groups", api_user_groups, methods=["GET", "POST"]),
        Route("/api/user-groups/{group_id}", api_user_group_update,
              methods=["PATCH", "DELETE"]),
        Route("/api/user-groups/{group_id}/members", api_user_group_members,
              methods=["PUT"]),
        Route("/api/cases", api_cases),
        Route("/api/cases", api_case_create, methods=["POST"]),
        Route("/api/cases/{case_id}", api_case_update, methods=["PATCH"]),
        Route("/api/cases/{case_id}/delete-preview", api_case_delete_preview),
        Route("/api/cases/from-sources", api_case_from_sources,
              methods=["POST"]),
        Route("/api/cases/{case_id}/sources", api_case_sources,
              methods=["GET", "POST"]),
        Route("/api/cases/{case_id}/sources/{source_id}",
              api_case_source_unlink, methods=["DELETE"]),
        Route("/api/classifications", api_classification_create, methods=["POST"]),
        Route("/api/classifications/{classification_id}/sheet",
              api_classification_sheet_export),
        Route("/api/classifications/{classification_id}/sheet/preview",
              api_classification_sheet_preview, methods=["POST"]),
        Route("/api/classifications/{classification_id}/sheet/import",
              api_classification_sheet_import, methods=["POST"]),
        Route("/api/attribute-values", api_attribute_value_set, methods=["POST"]),
        Route("/api/annotations", api_annotation_create, methods=["POST"]),
        Route("/api/annotations/{annotation_id}", api_annotation_update, methods=["PATCH"]),
        Route("/api/annotations/{annotation_id}", api_annotation_delete, methods=["DELETE"]),
        Route("/api/queries/text-search", api_text_search),
        Route("/api/queries/word-frequency", api_word_frequency),
        Route("/api/queries/coding", api_coding_query, methods=["POST"]),
        Route("/api/queries/matrix", api_matrix_query, methods=["POST"]),
        Route("/api/queries/crosstab", api_crosstab, methods=["POST"]),
        Route("/api/queries/coding-comparison", api_coding_comparison, methods=["POST"]),
        Route("/api/queries/human-ai-comparison", api_human_ai_comparison, methods=["POST"]),
        Route("/api/queries/qql", api_qql_query, methods=["POST"]),
        Route("/api/queries/qql/help", api_qql_help, methods=["GET"]),
        Route("/api/saved-queries", api_saved_queries),
        Route("/api/saved-queries", api_saved_query_create, methods=["POST"]),
        Route("/api/saved-queries/{query_id}", api_saved_query_get),
        Route("/api/saved-queries/{query_id}", api_saved_query_update,
              methods=["PATCH"]),
        Route("/api/saved-queries/{query_id}", api_saved_query_delete,
              methods=["DELETE"]),
        Route("/api/saved-queries/{query_id}/run", api_saved_query_run,
              methods=["POST"]),
        Route("/api/saved-queries/{query_id}/results",
              api_saved_query_results, methods=["POST"]),
        Route("/api/query-results", api_query_results),
        Route("/api/query-results", api_query_result_create, methods=["POST"]),
        Route("/api/query-results/{result_id}", api_query_result_get),
        Route("/api/query-results/{result_id}", api_query_result_delete,
              methods=["DELETE"]),
        Route("/api/query-results/{result_id}/check", api_query_result_check),
        Route("/api/prompts", api_prompts),
        Route("/api/prompts", api_prompt_create, methods=["POST"]),
        Route("/api/prompts/{prompt_id}", api_prompt_get),
        Route("/api/prompts/{prompt_id}", api_prompt_update, methods=["PATCH"]),
        Route("/api/prompts/{prompt_id}", api_prompt_delete, methods=["DELETE"]),
        Route("/api/prompts/{prompt_id}/render", api_prompt_render,
              methods=["POST"]),
        Route("/api/chat/sessions", api_chat_sessions),
        Route("/api/chat/sessions", api_chat_session_create, methods=["POST"]),
        Route("/api/chat/sessions/{session_id}", api_chat_session_get),
        Route("/api/chat/sessions/{session_id}", api_chat_session_delete,
              methods=["DELETE"]),
        Route("/api/chat/sessions/{session_id}/messages",
              api_chat_message_send, methods=["POST"]),
        Route("/api/chat/send", api_chat_send, methods=["POST"]),
        Route("/api/chat/provider/preview", api_chat_provider_preview,
              methods=["POST"]),
        Route("/api/v1/chat/provider/preview", api_chat_provider_preview,
              methods=["POST"]),
        Route("/api/chat/provider/send", api_chat_provider_send,
              methods=["POST"]),
        Route("/api/v1/chat/provider/send", api_chat_provider_send,
              methods=["POST"]),
        Route("/api/chat/sessions/{session_id}/messages/{message_id}/memo",
              api_chat_save_memo, methods=["POST"]),
        Route("/api/ai/runs", api_ai_runs),
        Route("/api/ai/runs", api_ai_run_create, methods=["POST"]),
        Route("/api/ai/suggestions", api_ai_suggestions),
        Route("/api/ai/suggestions/{suggestion_id}/confirm", api_ai_suggestion_confirm, methods=["POST"]),
        Route("/api/ai/suggestions/{suggestion_id}/reject", api_ai_suggestion_reject, methods=["POST"]),
        Route("/api/ai/suggestions/{suggestion_id}/dispute", api_ai_suggestion_dispute, methods=["POST"]),
        Route("/api/ai/use-statement", api_ai_use_statement),
        Route("/api/ai/use-statement", api_ai_use_statement_save, methods=["POST"]),
        Route("/api/ai/use-statement/export", api_ai_use_statement_export),
        Route("/api/ai/coder", api_ai_coder_update, methods=["PATCH"]),
        Route("/api/ai/settings", api_ai_settings, methods=["GET"]),
        Route("/api/ai/settings", api_ai_settings_update, methods=["POST"]),
        Route("/api/ai/autonomy", api_ai_autonomy),
        Route("/api/ai/autonomy", api_ai_autonomy_update, methods=["PATCH"]),
        Route("/api/ai/autonomy/evaluate", api_ai_autonomy_evaluate,
              methods=["POST"]),
        Route("/api/ai/autonomy/exceptions", api_ai_autonomy_exceptions),
        Route("/api/ai/autonomy/exceptions/{exception_id}/resolve",
              api_ai_autonomy_resolve, methods=["POST"]),
        Route("/api/ai/autonomy/lock", api_ai_autonomy_lock, methods=["POST"]),
        Route("/api/ai/providers/preview", api_ai_provider_preview, methods=["POST"]),
        Route("/api/ai/providers/run", api_ai_provider_run, methods=["POST"]),
        Route("/api/ai/providers/cancel", api_ai_provider_cancel, methods=["POST"]),
        Route("/api/ai/eval/fixtures", api_ai_eval_fixtures),
        Route("/api/ai/eval/benchmark", api_ai_eval_benchmark),
        Route("/api/mcp/status", api_mcp_status),
        Route("/api/mcp/settings", api_mcp_settings_update, methods=["PATCH"]),
        Route("/api/mcp", api_mcp_rpc, methods=["POST"]),
        Route("/api/logbook", api_logbook),
        Route("/api/logbook", api_logbook_create, methods=["POST"]),
        Route("/api/logbook/export", api_logbook_export),
        Route("/api/logbook/{entry_id}", api_logbook_get),
        Route("/api/logbook/{entry_id}", api_logbook_update, methods=["PATCH"]),
        Route("/api/logbook/{entry_id}", api_logbook_delete, methods=["DELETE"]),
        Route("/api/privacy/consents", api_privacy_consents),
        Route("/api/privacy/consents", api_privacy_consent_create, methods=["POST"]),
        Route("/api/privacy/consents/{consent_id}", api_privacy_consent_get),
        Route("/api/privacy/consents/{consent_id}", api_privacy_consent_update,
              methods=["PATCH"]),
        Route("/api/privacy/consents/{consent_id}/sources",
              api_privacy_consent_link_sources, methods=["POST"]),
        Route("/api/privacy/consents/{consent_id}/sources/{source_id}",
              api_privacy_consent_unlink_source, methods=["DELETE"]),
        Route("/api/privacy/consents/{consent_id}/cases",
              api_privacy_consent_cases),
        Route("/api/privacy/consents/{consent_id}/cases",
              api_privacy_consent_link_cases, methods=["POST"]),
        Route("/api/privacy/consents/{consent_id}/cases/{case_id}",
              api_privacy_consent_unlink_case, methods=["DELETE"]),
        Route("/api/privacy/consents/{consent_id}/withdraw",
              api_privacy_consent_withdraw, methods=["POST"]),
        Route("/api/privacy/sources/withdraw", api_privacy_sources_withdraw,
              methods=["POST"]),
        Route("/api/privacy/source-states", api_privacy_consent_states),
        Route("/api/privacy/tombstones", api_privacy_tombstones),
        Route("/api/privacy/maintenance/vacuum",
              api_privacy_maintenance_vacuum, methods=["POST"]),
        Route("/api/privacy/pii/scan", api_privacy_pii_scan,
              methods=["GET", "POST"]),
        Route("/api/privacy/pseudonyms", api_privacy_pseudonyms),
        Route("/api/privacy/settings", api_privacy_settings),
        Route("/api/privacy/settings", api_privacy_settings_update,
              methods=["PATCH"]),
        Route("/api/exports", api_export, methods=["POST"]),
        Route("/api/exports/formats", api_export_formats),
        Route("/api/share", api_share, methods=["POST"]),
        Route("/api/v1/share", api_share, methods=["POST"]),
        Route("/api/v1/exports/share", api_share, methods=["POST"]),
        Route("/api/imports/survey/inspect", api_survey_inspect,
              methods=["POST"]),
        Route("/api/imports/survey", api_survey_import, methods=["POST"]),
        Route("/api/datasets/{source_id}", api_dataset_get),
        Route("/api/datasets/{source_id}/columns", api_dataset_get),
        Route("/api/datasets/{source_id}/grid", api_dataset_grid),
        Route("/api/v1/datasets/{source_id}/grid", api_dataset_grid),
        Route("/api/matrices", api_matrices),
        Route("/api/matrices/{matrix_id}", api_matrix_get),
        Route("/api/matrices/{matrix_id}/cell", api_matrix_cell),
        Route("/api/frameworks", api_frameworks),
        Route("/api/frameworks", api_framework_create, methods=["POST"]),
        Route("/api/frameworks/{framework_id}", api_framework_get),
        Route("/api/frameworks/{framework_id}/items", api_framework_add_row, methods=["POST"]),
        Route("/api/frameworks/{framework_id}/cells", api_framework_cell, methods=["POST"]),
        Route("/api/frameworks/{framework_id}/cells/detail",
              api_framework_cell_detail),
        Route("/api/frameworks/{framework_id}/cells/excerpts",
              api_framework_cell_excerpts),
        Route("/api/frameworks/{framework_id}/cells/links",
              api_framework_cell_links, methods=["POST"]),
        Route("/api/frameworks/{framework_id}/cells/links/{link_id}",
              api_framework_cell_link_update, methods=["PATCH"]),
        Route("/api/frameworks/{framework_id}/cells/links/{link_id}",
              api_framework_cell_link_delete, methods=["DELETE"]),
        Route("/api/reports/summary", api_report_summary),
        Route("/api/reports/templates", api_report_templates),
        Route("/api/reports/preview", api_report_preview, methods=["POST"]),
        Route("/api/reports", api_reports),
        Route("/api/reports", api_report_save, methods=["POST"]),
        Route("/api/reports/{report_id}", api_report_get),
        Route("/api/reports/{report_id}", api_report_update,
              methods=["PATCH"]),
        Route("/api/reports/{report_id}/duplicate", api_report_duplicate,
              methods=["POST"]),
        Route("/api/reports/{report_id}/export", api_report_export,
              methods=["POST"]),
        Route("/api/graph", api_graph),
        Route("/api/visualizations/options", api_viz_options),
        Route("/api/visualizations/hierarchy", api_viz_hierarchy),
        Route("/api/visualizations/cooccurrence", api_viz_cooccurrence),
        Route("/api/visualizations/network", api_viz_network),
        Route("/api/visualizations/word-cloud", api_viz_word_cloud),
        Route("/api/scope", api_scope),
        Route("/api/qdpx/loss-report", api_qdpx_loss_report),
        Route("/api/qdpx/export", api_qdpx_export, methods=["POST"]),
        Route("/api/qdpx/import", api_qdpx_import, methods=["POST"]),
        Route("/api/memos", api_memos),
        Route("/api/memos", api_memo_create, methods=["POST"]),
        Route("/api/relationships", api_relationships),
        Route("/api/relationships", api_relationship_create, methods=["POST"]),
        Route("/api/sets", api_sets),
        Route("/api/sets", api_set_create, methods=["POST"]),
        Route("/api/sets/{set_id}", api_set_get),
        Route("/api/sets/{set_id}", api_set_update, methods=["PATCH"]),
        Route("/api/sets/{set_id}", api_set_delete, methods=["DELETE"]),
        Route("/api/sets/{set_id}/members", api_set_members),
        Route("/api/sets/{set_id}/members", api_set_member_add,
              methods=["POST"]),
        Route("/api/sets/{set_id}/members/{item_id}",
              api_set_member_remove, methods=["DELETE"]),
        Route("/api/scopes/resolve", api_scopes_resolve),
    ]
    # Versioned v1 aliases share the same service-backed handlers; the old
    # /api paths stay as compatibility aliases during the SPA migration.
    v1_routes = [
        Route("/api/v1" + r.path[len("/api"):], r.endpoint,
              methods=sorted(r.methods or {"GET"}))
        for r in api_routes
    ]
    routes = [
        Route("/", index),
        *api_routes,
        *v1_routes,
        Route("/api/version", api_version),
        Route("/api/v1/version", api_version),
        Route("/api/v1/preferences/ui", api_ui_preferences),
        Route("/api/v1/preferences/ui", api_ui_preferences_update,
              methods=["PUT"]),
        Route("/api/openapi.json", api_openapi),
        Route("/api/v1/openapi.json", api_openapi),
        Mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static"),
    ]
    if (NEXT_DIR / "index.html").is_file():
        routes.append(Mount(
            "/app", StaticFiles(directory=str(NEXT_DIR), html=True), name="next",
        ))
    app = Starlette(routes=routes)
    app.state.qualix = qualix
    return app


def serve(project_path: str | Path, host: str = "127.0.0.1", port: int = 8765) -> None:
    import uvicorn

    app = create_app(project_path)
    print(f"qualix: http://{host}:{port}/  (project: {project_path})")
    uvicorn.run(app, host=host, port=port, log_level="warning")
