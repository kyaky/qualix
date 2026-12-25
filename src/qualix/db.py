"""SQLite storage layer for qualix.

A project is a single SQLite file (conventionally ``*.qlx``).  The schema lives
in ``schema.sql`` and is versioned with ``PRAGMA user_version`` so that future
releases can migrate a project in place on open.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator

from .lock import (
    acquire_lock,
    detect_sync_provider,
    lock_info,
    pid_alive,
    release_lock,
)

SCHEMA_VERSION = 5
_SCHEMA_FILE = Path(__file__).with_name("schema.sql")

_REQUIRED_PRAGMAS = ("foreign_keys",)

CONSENT_STATUSES = ("granted", "pending", "declined")
CONSENT_PURPOSES = ("analysis", "quotation", "sharing", "ai_processing")
DEFAULT_CONSENT_PURPOSES = ("analysis", "quotation", "sharing")
TOMBSTONE_SCOPES = ("consent", "source")

_BASE_TABLES = {
    "meta", "project", "users", "items", "sources", "regions",
    "coding_references", "annotations", "links", "attributes",
    "classifications_members", "attribute_values", "sets", "set_members",
    "queries", "query_results", "matrices", "framework_matrices",
    "framework_cells", "models", "reports", "event_log", "source_fts",
}
_V2_TABLES = _BASE_TABLES | {"command_journal"}
_AI_TABLES = {"ai_runs", "ai_suggestions", "ai_grounding_checks"}
_V3_TABLES = _V2_TABLES | _AI_TABLES
_PRIVACY_TABLES = {"consent_records", "source_consents", "consent_tombstones",
                   "consent_source_history"}
_V4_TABLES = _V3_TABLES | _PRIVACY_TABLES
_V5_TABLES_ADDED = {"case_source_links", "attribute_options", "consent_cases",
                    "user_groups", "user_group_members", "merge_runs",
                    "code_recent", "code_favorites", "code_shortcuts",
                    "framework_summaries", "framework_summary_links",
                    "source_blobs", "datasets", "dataset_columns",
                    "dataset_rows", "dataset_row_history",
                    "dataset_column_history", "dataset_inferred_options",
                    "dataset_row_attributes", "dataset_value_tracking",
                    "dataset_row_payloads"}
_V5_TABLES = (_V4_TABLES - {"framework_cells"}) | _V5_TABLES_ADDED
_REQUIRED_FKS: dict[str, dict[str, tuple[str, str, str]]] = {
    "source_consents": {
        "consent_id": ("consent_records", "id", "CASCADE"),
        "source_id": ("items", "id", "CASCADE"),
    },
    "ai_grounding_checks": {
        "suggestion_id": ("ai_suggestions", "id", "CASCADE"),
    },
    "ai_runs": {
        "created_by": ("users", "id", "NO ACTION"),
        "source_id": ("items", "id", "SET NULL"),
    },
    "ai_suggestions": {
        "code_id": ("items", "id", "SET NULL"),
        "coding_reference_id": ("coding_references", "id", "SET NULL"),
        "decided_by": ("users", "id", "NO ACTION"),
        "run_id": ("ai_runs", "id", "CASCADE"),
        "source_id": ("items", "id", "CASCADE"),
    },
    "annotations": {
        "created_by": ("users", "id", "NO ACTION"),
        "item_id": ("items", "id", "CASCADE"),
        "modified_by": ("users", "id", "NO ACTION"),
        "region_id": ("regions", "id", "SET NULL"),
    },
    "attribute_values": {
        "attribute_id": ("attributes", "id", "CASCADE"),
        "item_id": ("items", "id", "CASCADE"),
        "value_item_id": ("items", "id", "SET NULL"),
    },
    "attributes": {
        "classification_id": ("items", "id", "CASCADE"),
    },
    "classifications_members": {
        "classification_id": ("items", "id", "CASCADE"),
        "item_id": ("items", "id", "CASCADE"),
    },
    "coding_references": {
        "ai_suggestion_id": ("ai_suggestions", "id", "SET NULL"),
        "code_id": ("items", "id", "CASCADE"),
        "created_by": ("users", "id", "NO ACTION"),
        "modified_by": ("users", "id", "NO ACTION"),
        "region_id": ("regions", "id", "SET NULL"),
        "source_id": ("items", "id", "CASCADE"),
    },
    "command_journal": {
        "event_id": ("event_log", "id", "NO ACTION"),
    },
    "framework_cells": {
        "col_item_id": ("items", "id", "CASCADE"),
        "matrix_id": ("items", "id", "CASCADE"),
        "row_item_id": ("items", "id", "CASCADE"),
        "updated_by": ("users", "id", "NO ACTION"),
    },
    "framework_matrices": {
        "item_id": ("items", "id", "CASCADE"),
    },
    "items": {
        "created_by": ("users", "id", "NO ACTION"),
        "modified_by": ("users", "id", "NO ACTION"),
        "parent_id": ("items", "id", "CASCADE"),
    },
    "links": {
        "created_by": ("users", "id", "NO ACTION"),
        "from_item_id": ("items", "id", "CASCADE"),
        "from_region_id": ("regions", "id", "SET NULL"),
        "modified_by": ("users", "id", "NO ACTION"),
        "to_item_id": ("items", "id", "CASCADE"),
        "to_region_id": ("regions", "id", "SET NULL"),
        "type_item_id": ("items", "id", "SET NULL"),
    },
    "matrices": {"item_id": ("items", "id", "CASCADE")},
    "models": {"item_id": ("items", "id", "CASCADE")},
    "queries": {"item_id": ("items", "id", "CASCADE")},
    "query_results": {
        "item_id": ("items", "id", "CASCADE"),
        "query_item_id": ("items", "id", "SET NULL"),
    },
    "regions": {
        "created_by": ("users", "id", "NO ACTION"),
        "modified_by": ("users", "id", "NO ACTION"),
        "source_id": ("items", "id", "CASCADE"),
    },
    "reports": {"item_id": ("items", "id", "CASCADE")},
    "set_members": {
        "item_id": ("items", "id", "CASCADE"),
        "set_id": ("items", "id", "CASCADE"),
    },
    "sets": {"item_id": ("items", "id", "CASCADE")},
    "sources": {"item_id": ("items", "id", "CASCADE")},
}

# v5 FK/column additions are version-gated so v1-v4 backups still validate
# and restore against their original shape.
_V5_FKS: dict[str, dict[str, tuple[str, str, str]]] = {
    "attribute_values": {
        "option_id": ("attribute_options", "id", "SET NULL"),
    },
    "attribute_options": {
        "attribute_id": ("attributes", "id", "CASCADE"),
    },
    "case_source_links": {
        "case_id": ("items", "id", "CASCADE"),
        "source_id": ("items", "id", "CASCADE"),
        "created_by": ("users", "id", "NO ACTION"),
        "modified_by": ("users", "id", "NO ACTION"),
    },
    "consent_cases": {
        "consent_id": ("consent_records", "id", "CASCADE"),
        "case_id": ("items", "id", "CASCADE"),
    },
    "users": {
        "merged_into_id": ("users", "id", "SET NULL"),
    },
    "user_groups": {
        "created_by": ("users", "id", "NO ACTION"),
    },
    "user_group_members": {
        "group_id": ("user_groups", "id", "CASCADE"),
        "user_id": ("users", "id", "CASCADE"),
    },
    "merge_runs": {
        "created_by": ("users", "id", "NO ACTION"),
    },
    "code_recent": {
        "user_id": ("users", "id", "CASCADE"),
        "code_id": ("items", "id", "CASCADE"),
    },
    "code_favorites": {
        "user_id": ("users", "id", "CASCADE"),
        "code_id": ("items", "id", "CASCADE"),
    },
    "code_shortcuts": {
        "user_id": ("users", "id", "CASCADE"),
        "code_id": ("items", "id", "CASCADE"),
    },
    "framework_summaries": {
        "row_item_id": ("items", "id", "CASCADE"),
        "col_item_id": ("items", "id", "CASCADE"),
        "updated_by": ("users", "id", "NO ACTION"),
        "ai_run_id": ("ai_runs", "id", "SET NULL"),
        "ai_confirmed_by": ("users", "id", "NO ACTION"),
    },
    "framework_summary_links": {
        "row_item_id": ("framework_summaries", "row_item_id", "CASCADE"),
        "col_item_id": ("framework_summaries", "col_item_id", "CASCADE"),
        "coding_reference_id": ("coding_references", "id", "SET NULL"),
        "source_id": ("items", "id", "CASCADE"),
        "region_id": ("regions", "id", "SET NULL"),
        "created_by": ("users", "id", "NO ACTION"),
    },
    "sources": {
        "blob_sha256": ("source_blobs", "sha256", "RESTRICT"),
    },
    "datasets": {
        "source_id": ("items", "id", "CASCADE"),
    },
    "dataset_columns": {
        "dataset_id": ("datasets", "source_id", "CASCADE"),
        "attribute_id": ("attributes", "id", "SET NULL"),
        "source_id": ("items", "id", "SET NULL"),
    },
    "dataset_rows": {
        "dataset_id": ("datasets", "source_id", "CASCADE"),
        "case_id": ("items", "id", "SET NULL"),
        "source_id": ("items", "id", "SET NULL"),
    },
    "dataset_row_payloads": {
        "dataset_id": ("dataset_rows", "dataset_id", "CASCADE"),
        "row_index": ("dataset_rows", "row_index", "CASCADE"),
    },
    "dataset_inferred_options": {
        "attribute_id": ("attributes", "id", "CASCADE"),
    },
}


def _required_fks_for_version(version: int) -> dict[str, dict[str, tuple[str, str, str]]]:
    out = {table: dict(cols) for table, cols in _REQUIRED_FKS.items()}
    if version >= 5:
        for table, cols in _V5_FKS.items():
            out.setdefault(table, {}).update(cols)
    return out


_REQUIRED_COLUMNS: dict[str, set[str]] = {
    "meta": {"key", "value"},
    "project": {"id", "title", "description", "created_at", "modified_at", "settings"},
    "users": {"id", "name", "initials", "account_name", "color_argb",
              "role", "locale", "disabled", "merged_into_id", "created_at"},
    "items": {"id", "type", "subtype", "parent_id", "ordinal", "name",
              "description", "hierarchical_name", "system", "readonly",
              "aggregate", "nickname", "code_role", "color_argb", "props",
              "created_at", "modified_at", "created_by", "modified_by"},
    "sources": {"item_id", "format", "plain_text", "content", "metadata",
                "word_count", "char_count", "modified_at", "sha256", "origin",
                "import_batch_id", "blob_sha256"},
    "source_blobs": {"sha256", "data", "size_bytes", "created_at"},
    "datasets": {"source_id", "name", "layout", "row_count", "column_count",
                 "id_column", "delimiter", "encoding", "created_at",
                 "modified_at"},
    "dataset_columns": {"id", "dataset_id", "ordinal", "name", "display_name",
                        "data_type", "role", "question_text", "attribute_id",
                        "source_id"},
    "dataset_rows": {"dataset_id", "row_index", "identifier", "case_id",
                     "source_id"},
    "dataset_row_payloads": {"dataset_id", "row_index", "native_row_id",
                             "values_json", "modified_at"},
    "dataset_row_history": {"dataset_id", "row_index", "identifier",
                            "case_id", "source_id", "archived_at"},
    "dataset_column_history": {"dataset_id", "attribute_id", "source_id",
                               "archived_at"},
    "dataset_inferred_options": {"attribute_id", "label", "created_at"},
    "dataset_row_attributes": {"dataset_id", "row_index", "attribute_id",
                               "value_id"},
    "dataset_value_tracking": {"dataset_id", "tracked_at"},
    "regions": {"id", "source_id", "ordinal", "kind", "start_x", "length_x",
                "start_y", "length_y", "start_z", "text", "properties", "entire",
                "created_at", "modified_at", "created_by", "modified_by"},
    "coding_references": {"id", "code_id", "source_id", "region_id", "ref_type",
                          "start_x", "length_x", "start_y", "length_y", "start_z",
                          "cluster_id", "of_x", "anchor_state", "anchor_note",
                          "ai_suggestion_id", "created_at", "modified_at",
                          "created_by", "modified_by"},
    "ai_runs": {"id", "provider", "model", "prompt_name", "prompt_hash",
                "params", "source_id", "source_hash", "output", "tokens_in",
                "tokens_out", "cost_usd", "status", "created_at", "created_by"},
    "ai_suggestions": {"id", "run_id", "source_id", "code_id", "start_x",
                       "length_x", "quote", "rationale", "confidence", "status",
                       "grounded", "source_hash", "coding_reference_id",
                       "created_at", "updated_at", "decided_by", "decided_at",
                       "decision_note"},
    "ai_grounding_checks": {"id", "suggestion_id", "method", "matched",
                            "coverage", "detail", "checked_at"},
    "consent_records": {"id", "participant_code", "participant_name", "contact",
                        "status", "purposes", "consent_reference", "granted_at",
                        "expires_at", "notes", "created_at", "updated_at"},
    "source_consents": {"consent_id", "source_id", "created_at"},
    "consent_tombstones": {"id", "consent_id", "participant_code", "source_ids",
                           "reason", "removed_counts", "method", "vacuumed",
                           "maintenance_error", "purged_at", "purge_scope",
                           "created_at"},
    "consent_source_history": {"consent_id", "source_id", "created_at"},
    "annotations": {"id", "item_id", "region_id", "text", "start_x", "length_x",
                    "start_y", "length_y", "created_at", "modified_at",
                    "created_by", "modified_by"},
    "links": {"id", "kind", "from_item_id", "to_item_id", "type_item_id",
              "from_region_id", "to_region_id", "from_start_x", "from_length_x",
              "to_start_x", "to_length_x", "name", "description", "created_at",
              "modified_at", "created_by", "modified_by"},
    "attributes": {"id", "classification_id", "name", "data_type", "ordinal",
                   "description", "created_at", "modified_at"},
    "classifications_members": {"classification_id", "item_id", "created_at"},
    "attribute_values": {"id", "attribute_id", "item_id", "value_text",
                         "value_number", "value_date", "value_bool",
                         "value_item_id", "option_id", "ordinal", "created_at",
                         "modified_at"},
    "attribute_options": {"id", "attribute_id", "label", "value_key",
                          "ordinal", "color_argb", "option_kind", "active",
                          "created_at", "modified_at"},
    "case_source_links": {"id", "case_id", "source_id", "link_kind",
                          "start_x", "length_x", "start_y", "length_y",
                          "start_z", "length_z", "created_at", "modified_at",
                          "created_by", "modified_by"},
    "consent_cases": {"consent_id", "case_id", "created_at"},
    "user_groups": {"id", "name", "description", "created_at", "updated_at",
                    "created_by"},
    "user_group_members": {"group_id", "user_id", "added_at"},
    "merge_runs": {"id", "source_project_id", "source_title",
                   "package_sha256", "content_sha256", "source_actor_id",
                   "policy", "summary", "conflicts", "journal_command_id",
                   "backup_path", "created_at", "created_by"},
    "code_recent": {"user_id", "code_id", "last_used_at", "use_count"},
    "code_favorites": {"user_id", "code_id", "ordinal", "added_at"},
    "code_shortcuts": {"user_id", "slot", "code_id", "updated_at"},
    "sets": {"item_id", "kind", "criteria", "modified_at"},
    "set_members": {"set_id", "item_id", "ordinal", "added_at"},
    "queries": {"item_id", "query_type", "criteria", "modified_at"},
    "query_results": {"item_id", "query_item_id", "result", "modified_at"},
    "matrices": {"item_id", "matrix_type", "config", "layout", "data", "modified_at"},
    "framework_matrices": {"item_id", "config", "config_revision",
                           "modified_at"},
    "framework_cells": {"matrix_id", "row_item_id", "col_item_id", "summary",
                        "updated_at", "updated_by"},
    "framework_summaries": {
        "row_item_id", "col_item_id", "summary", "summary_format",
        "char_count", "revision", "updated_at", "updated_by", "origin",
        "ai_run_id", "ai_confirmed_by", "ai_confirmed_at", "human_edited"},
    "framework_summary_links": {
        "id", "row_item_id", "col_item_id", "coding_reference_id",
        "source_id", "region_id", "start_x", "length_x", "summary_start",
        "summary_length", "summary_quote", "anchor_quote", "note",
        "created_at", "created_by"},
    "models": {"item_id", "model", "groups", "modified_at"},
    "reports": {"item_id", "format", "template", "content", "config", "modified_at"},
    "event_log": {"id", "seq", "occurred_at", "user_id", "event_type", "item_id",
                  "detail", "prev_hash", "hash"},
    "command_journal": {"id", "seq", "event_id", "occurred_at", "command_type",
                        "target_id", "forward", "inverse", "status",
                        "undoing_seq", "updated_at"},
    "source_fts": {"item_id", "text"},
}


class ConflictError(Exception):
    """A write would silently invalidate existing data (e.g. shifted offsets)."""


def utcnow() -> str:
    """ISO-8601 UTC timestamp with second precision (sortable as text)."""
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id() -> str:
    import uuid

    return str(uuid.uuid4())


class Project:
    """Handle to an open qualix project database."""

    def __init__(self, conn: sqlite3.Connection, path: Path, *,
                 readonly: bool = False, lock_held: bool = False):
        self.conn = conn
        self.path = path
        self.readonly = readonly
        self._lock_held = lock_held
        self._tx_depth = 0
        # Callbacks run once the outermost transaction commits (e.g. secure
        # VACUUM after a consent-withdrawal purge).  Cleared on rollback.
        self._after_commit: list[Any] = []
        self.sync_provider = detect_sync_provider(path)
        self.actor_id: str | None = None
        self.actor_role: str | None = None
        self._resolve_actor()

    def _resolve_actor(self) -> None:
        """Resolve the active identity profile for authoring/attribution."""
        try:
            tables = {r[0] for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
            if "users" not in tables:
                return
            cols = {r[1] for r in self.conn.execute(
                "PRAGMA table_info('users')").fetchall()}
            if "role" not in cols:
                return
            active_id = None
            if "project" in tables:
                row = self.conn.execute(
                    "SELECT settings FROM project LIMIT 1").fetchone()
                if row is not None:
                    try:
                        settings = json.loads(row[0] or "{}")
                        identity = settings.get("identity") if isinstance(settings, dict) else None
                        if isinstance(identity, dict):
                            active_id = identity.get("active_user_id")
                    except (TypeError, ValueError):
                        pass
            reserved_ai = "00000000-0000-0000-0000-0000000000a1"
            user_row = None
            if isinstance(active_id, str) and active_id:
                user_row = self.conn.execute(
                    "SELECT id, role FROM users WHERE id = ? AND disabled = 0 "
                    "AND merged_into_id IS NULL AND id != ?",
                    (active_id, reserved_ai)).fetchone()
            if user_row is None:
                user_row = self.conn.execute(
                    "SELECT id, role FROM users WHERE disabled = 0 "
                    "AND merged_into_id IS NULL AND id != ? "
                    "ORDER BY created_at, id LIMIT 1", (reserved_ai,)
                ).fetchone()
            if user_row is not None:
                self.actor_id = user_row[0]
                self.actor_role = user_row[1]
        except sqlite3.DatabaseError:
            return

    def after_commit(self, callback: Any) -> None:
        """Queue *callback(project)* to run after the outermost commit."""
        if self.readonly:
            raise PermissionError("project is opened read-only")
        self._after_commit.append(callback)

    def _run_after_commit(self) -> None:
        callbacks = self._after_commit
        self._after_commit = []
        for callback in callbacks:
            try:
                callback(self)
            except Exception:
                # A committed mutation must not be reported as failed because
                # post-commit maintenance (VACUUM) could not run.
                pass

    # -- construction ---------------------------------------------------
    @classmethod
    def create(cls, path: str | os.PathLike, title: str = "Untitled Project",
               description: str = "") -> "Project":
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        acquire_lock(p)
        conn: sqlite3.Connection | None = None
        try:
            conn = _connect(p)
            schema = _SCHEMA_FILE.read_text(encoding="utf-8")
            conn.executescript(schema)
            now = utcnow()
            conn.execute(
                "INSERT INTO meta(key, value) VALUES ('created_at', ?), ('modified_at', ?),"
                " ('app_version', '0.1.3')",
                (now, now),
            )
            settings = _default_settings()
            owner_id = "00000000-0000-0000-0000-000000000001"
            settings["identity"] = {
                "active_user_id": owner_id,
                "owner_user_id": owner_id,
                "prompt_on_launch": False,
                "configured": False,
                "onboarding": {"tour_version": 0, "dismissed": False},
            }
            conn.execute(
                "INSERT INTO project(id, title, description, created_at, modified_at, settings)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (new_id(), title, description, now, now,
                 json.dumps(settings, ensure_ascii=False, sort_keys=True)),
            )
            conn.execute(
                "INSERT INTO users(id, name, initials, color_argb, role, "
                "locale, disabled, created_at)"
                " VALUES (?, 'Default User', 'DU', ?, 'owner', '', 0, ?)",
                (owner_id, 0xFF4472C4, now),
            )
            conn.execute("PRAGMA user_version = %d" % SCHEMA_VERSION)
            conn.commit()
        except BaseException:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            release_lock(p)
            raise
        return cls(conn, p, lock_held=True)

    @classmethod
    def open(cls, path: str | os.PathLike, *, readonly: bool = False,
             actor_id: str | None = None) -> "Project":
        p = Path(path)
        if not p.is_file():
            raise FileNotFoundError(f"project not found: {p}")
        lock_held = False
        if not readonly:
            acquire_lock(p)
            lock_held = True
        conn: sqlite3.Connection | None = None
        try:
            conn = _connect(p, readonly=readonly)
            ver = conn.execute("PRAGMA user_version").fetchone()[0]
            if ver == 0:
                raise ValueError(f"{p} is not a qualix project (user_version=0)")
            if ver > SCHEMA_VERSION:
                raise ValueError(
                    f"{p} was written by a newer qualix (schema {ver} > {SCHEMA_VERSION})"
                )
            if ver < SCHEMA_VERSION:
                if readonly:
                    raise ValueError(
                        f"project needs migration from schema {ver} to "
                        f"{SCHEMA_VERSION}; open it read-write once first"
                    )
                _pre_migration_backup(conn, p, ver)
                _migrate(conn, ver)
            elif ver == SCHEMA_VERSION and _v5_missing_additive(conn):
                if readonly:
                    raise ValueError(
                        "project is an older v5 build missing additive v5 "
                        "structures; open it read-write once to repair it")
                _pre_migration_backup(conn, p, ver)
                _upgrade_partial_v5(conn)
            elif ver == SCHEMA_VERSION and _v5_missing_performance_indexes(conn):
                if readonly:
                    raise ValueError(
                        "project is an older v5 build missing additive v5 "
                        "indexes; open it read-write once to repair it")
                _ensure_performance_indexes(conn)
        except BaseException:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            if lock_held:
                release_lock(p)
            raise
        obj = cls(conn, p, readonly=readonly, lock_held=lock_held)
        if actor_id is not None:
            if not isinstance(actor_id, str) or not actor_id.strip():
                obj.close()
                raise ValueError("actor_id must be a non-empty string")
            try:
                row = conn.execute(
                    "SELECT id, role FROM users WHERE id = ? AND disabled = 0 "
                    "AND merged_into_id IS NULL AND id != ?",
                    (actor_id.strip(), "00000000-0000-0000-0000-0000000000a1")
                ).fetchone()
            except sqlite3.DatabaseError:
                row = None
            if row is None:
                obj.close()
                raise ValueError(f"unknown or inactive user: {actor_id}")
            obj.actor_id = row[0]
            obj.actor_role = row[1]
        return obj

    @classmethod
    def open_or_create(cls, path: str | os.PathLike, title: str | None = None) -> "Project":
        p = Path(path)
        if p.exists():
            return cls.open(p)
        return cls.create(p, title=title or p.stem)

    def close(self) -> None:
        """Close the connection. Uncommitted work is rolled back, never committed.

        Service functions call :meth:`commit` (or run inside
        :meth:`transaction`) when their work is complete, so closing a handle
        can never publish a half-finished operation by accident.
        """
        try:
            if not self.readonly and self.conn.in_transaction:
                self.conn.rollback()
        finally:
            try:
                self.conn.close()
            finally:
                if self._lock_held:
                    self._lock_held = False
                    release_lock(self.path)

    # -- transactions / helpers ----------------------------------------
    @contextmanager
    def transaction(self) -> Iterator["Project"]:
        """Atomic unit of work. Nested calls become SQLite savepoints.

        Any exception rolls back the whole outermost unit; on success the
        outermost unit is committed exactly once. Service functions use
        :meth:`commit`, which is a no-op while a transaction is active, so
        they compose into a single atomic write.
        """
        if self.readonly:
            raise PermissionError("project is opened read-only")
        self._tx_depth += 1
        saved_callbacks = len(self._after_commit)
        name = f"qx_sp_{self._tx_depth}"
        if self._tx_depth == 1 and not self.conn.in_transaction:
            # Serialize writers before the first read (event seq/hash chain).
            self.conn.execute("BEGIN IMMEDIATE")
        self.conn.execute(f"SAVEPOINT {name}")
        try:
            yield self
        except BaseException:
            try:
                self.conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
                self.conn.execute(f"RELEASE SAVEPOINT {name}")
            finally:
                del self._after_commit[saved_callbacks:]
                if self._tx_depth == 1:
                    self.conn.rollback()
                    self._after_commit = []
            raise
        else:
            try:
                self.conn.execute(f"RELEASE SAVEPOINT {name}")
                if self._tx_depth == 1:
                    self.conn.commit()
            except BaseException:
                try:
                    if self.conn.in_transaction:
                        self.conn.rollback()
                except Exception:
                    pass
                self._after_commit = []
                raise
        finally:
            self._tx_depth -= 1
        if self._tx_depth == 0 and not self.conn.in_transaction \
                and self._after_commit:
            self._run_after_commit()

    def commit(self) -> None:
        """Commit unless inside :meth:`transaction` (the outer unit commits)."""
        if self.readonly:
            return
        if self._tx_depth == 0:
            self.conn.commit()

    def integrity_check(self) -> dict[str, Any]:
        """Run SQLite structural + foreign-key checks (used by doctor/self-check)."""
        return {
            "integrity": self.scalar("PRAGMA integrity_check"),
            "foreign_key_violations": [dict(r) for r in self.query("PRAGMA foreign_key_check")],
        }

    def self_check(self) -> dict[str, Any]:
        """Full read-only health report for this open project."""
        report = _validate_connection(self.conn)
        return {
            "schema_version": report["schema_version"],
            "expected_schema_version": SCHEMA_VERSION,
            "integrity": report["integrity"],
            "foreign_key_violations": len(report["foreign_key_violations"]),
            "missing_tables": report["missing_tables"],
            "missing_columns": report["missing_columns"],
            "project_records": report["project_records"],
            "foreign_key_error": report["foreign_key_error"],
            "audit_chain_ok": (report["audit_chain"]["ok"]
                               if report["audit_chain"] is not None else None),
            "ai_consistency_ok": report["ai_consistency"]["ok"],
            "ai_consistency_errors": report["ai_consistency"]["errors"],
            "region_consistency_ok": report["region_consistency"]["ok"],
            "region_consistency_errors": report["region_consistency"]["errors"],
            "privacy_consistency_ok": report["privacy_consistency"]["ok"],
            "privacy_consistency_errors": report["privacy_consistency"]["errors"],
            "v5_consistency_ok": report["v5_consistency"]["ok"],
            "v5_consistency_errors": report["v5_consistency"]["errors"],
            "sync_provider": self.sync_provider,
            "ok": report["ok"],
        }

    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, tuple(params))

    def executemany(self, sql: str, seq: Iterable[Iterable[Any]]) -> sqlite3.Cursor:
        return self.conn.executemany(sql, seq)

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, tuple(params)).fetchall()

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, tuple(params)).fetchone()

    def scalar(self, sql: str, params: Iterable[Any] = ()) -> Any:
        row = self.conn.execute(sql, tuple(params)).fetchone()
        return None if row is None else row[0]

    def touch(self) -> None:
        now = utcnow()
        self.conn.execute(
            "UPDATE meta SET value = ? WHERE key = 'modified_at'", (now,)
        )
        # Keep the public project row in sync: exports/reports read it as the
        # project's last-modified timestamp.
        self.conn.execute(
            "UPDATE project SET modified_at = ?", (now,)
        )

    def backup(self, dest: str | os.PathLike) -> Path:
        """Consistent online backup to *dest* (protected atomic implementation)."""
        return backup_database(self.path, dest)

    # -- project metadata ----------------------------------------------
    def info(self) -> dict[str, Any]:
        row = self.conn.execute("SELECT * FROM project LIMIT 1").fetchone()
        if row is None:
            return {}
        d = dict(row)
        settings = json.loads(d.get("settings") or "{}")
        # Consent tokens (even hashed) and idempotency records are internal
        # authorization state; generic project/info/report APIs expose only
        # safe toggles such as ai.enabled.
        if isinstance(settings, dict) and isinstance(settings.get("ai"), dict):
            ai_cfg = dict(settings["ai"])
            ai_cfg.pop("consents", None)
            ai_cfg.pop("idempotency", None)
            if isinstance(ai_cfg.get("autonomy"), dict):
                auto_cfg = dict(ai_cfg["autonomy"])
                auto_cfg.pop("decisions", None)
                ai_cfg["autonomy"] = auto_cfg
            settings["ai"] = ai_cfg
        if isinstance(settings, dict) and isinstance(settings.get("mcp"), dict):
            mcp_cfg = dict(settings["mcp"])
            mcp_cfg.pop("tokens", None)
            settings["mcp"] = mcp_cfg
        if isinstance(settings, dict):
            settings.pop("ai_decisions", None)
            settings.pop("ai_use_statement", None)
            settings.pop("privacy_revision", None)
            settings.pop("privacy_changed_at", None)
            settings.pop("privacy_cutoff_pending", None)
            settings.pop("logbook", None)
            settings.pop("ai_prompts", None)
            settings.pop("ai_chat_sessions", None)
            settings.pop("ai_chat_provider_consents", None)
        d["settings"] = settings
        return d

    def settings(self) -> dict[str, Any]:
        row = self.conn.execute("SELECT settings FROM project LIMIT 1").fetchone()
        return json.loads(row["settings"]) if row and row["settings"] else _default_settings()

    def update_settings(self, **kwargs: Any) -> dict[str, Any]:
        # Read-modify-write inside the write transaction so a concurrent
        # update to another settings section (e.g. an autonomy lock) is not
        # overwritten by a stale pre-transaction snapshot.
        with self.transaction():
            s = self.settings()
            s.update(kwargs)
            self.conn.execute(
                "UPDATE project SET settings = ?, modified_at = ?",
                (json.dumps(s), utcnow()),
            )
            self.touch()
            from .services import audit as audit_svc

            audit_svc.record_event(self, "settings.updated",
                                   detail={"keys": sorted(kwargs.keys())})
        return s


def _survey_evidence_exists(conn: sqlite3.Connection,
                            tables: set[str]) -> bool:
    """True when live survey mappings or journal snapshots existed."""
    if "sources" in tables:
        try:
            rows = conn.execute(
                "SELECT origin, metadata FROM sources").fetchall()
        except sqlite3.DatabaseError:
            rows = []
        for row in rows:
            if (row[0] or "") in ("survey_response",
                                  "survey_question"):
                return True
            try:
                meta = json.loads(row[1] or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(meta, dict) and meta.get("dataset") is True \
                    and ("layout" in meta or "dataset_id" in meta):
                return True
    if "command_journal" in tables:
        try:
            rows = conn.execute(
                "SELECT forward, inverse FROM command_journal").fetchall()
        except sqlite3.DatabaseError:
            rows = []
        for row in rows:
            blob = str(row[0] or "") + str(row[1] or "")
            if any(token in blob for token in (
                    '"table": "datasets"', '"table": "dataset_columns"',
                    '"table": "dataset_rows"',
                    '"table": "dataset_row_history"',
                    '"table": "dataset_column_history"')):
                return True
    return False


def _v5_missing_additive(conn: sqlite3.Connection) -> bool:
    """True when a v5 file positively matches an earlier additive v5 layout.

    A current-shape file missing tables/columns is damage, not an older build,
    and must not be silently recreated.
    """
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table','view')").fetchall()}
    has_summaries = "framework_summaries" in tables
    has_cells = "framework_cells" in tables
    if not has_summaries and not has_cells:
        return False

    def _cols(table: str) -> set[str]:
        if table not in tables:
            return set()
        return {r[1] for r in conn.execute(
            f"PRAGMA table_info('{table}')").fetchall()}

    if "dataset_row_attributes" in tables \
            and "value_id" not in _cols("dataset_row_attributes"):
        return True

    # dataset_row_payloads is a dependent slice: an orphan copy left behind by
    # an older upgrade/test simulation must not count as dataset evidence on
    # its own (the marker + core tables branch below detects a current-shape
    # project that merely lacks the payload table).
    dataset_tables = {"datasets", "dataset_columns", "dataset_rows",
                      "dataset_row_history", "dataset_column_history",
                      "dataset_inferred_options", "dataset_row_attributes",
                      "dataset_value_tracking"}
    orig_dataset = {"datasets", "dataset_columns", "dataset_rows"}
    new_dataset = {"dataset_row_history", "dataset_column_history",
                   "dataset_inferred_options", "dataset_row_attributes",
                   "dataset_value_tracking", "dataset_row_payloads"}
    has_ds_marker = False
    if "meta" in tables:
        has_ds_marker = conn.execute(
            "SELECT 1 FROM meta WHERE key = 'schema.v5.datasets'"
        ).fetchone() is not None
    present_ds = dataset_tables & tables
    dataset_evidence = bool(has_ds_marker or present_ds)

    if has_cells and not has_summaries:
        # Legacy framework_cells proves an earlier build only when no later
        # dataset-schema or survey evidence contradicts it.
        return not (dataset_evidence or _survey_evidence_exists(conn, tables))

    # Current framework shape. All tables/columns created through the
    # framework slice must already exist; a missing one is damage.
    required_tables = {
        "case_source_links", "attribute_options", "consent_cases",
        "user_groups", "user_group_members", "merge_runs",
        "code_recent", "code_favorites", "code_shortcuts",
        "framework_summaries", "framework_summary_links"}
    if any(t not in tables for t in required_tables):
        return False
    expected_cols = {
        "users": {"role", "locale", "disabled", "merged_into_id"},
        "items": {"nickname", "code_role"},
        "coding_references": {"anchor_state", "anchor_note"},
        "attribute_values": {"option_id"},
    }
    for table, cols in expected_cols.items():
        if not cols <= _cols(table):
            return False

    source_new = {"sha256", "origin", "import_batch_id", "blob_sha256"}
    scols = _cols("sources")
    present = scols & source_new
    if "source_blobs" not in tables:
        # Source slice absent. Dataset/survey evidence or partial source
        # columns make this damage rather than a pre-blob build.
        if dataset_evidence or present or _survey_evidence_exists(conn, tables):
            return False
        return True
    if not source_new <= scols:
        return False

    if has_ds_marker and orig_dataset <= tables:
        # Dataset-enabled v5 builds may predate any of the additive archive,
        # provenance or tracking tables; upgrade creates the missing ones.
        return not (new_dataset <= tables)
    if dataset_evidence:
        return False
    # A wholly absent dataset slice is an earlier PR-5a build only if there is
    # no surviving survey/dataset data or journal evidence.
    if _survey_evidence_exists(conn, tables):
        return False
    return True


_V5_PERF_INDEXES = (
    "idx_ref_identity", "idx_ref_source_region", "idx_items_code_tree",
    "idx_items_parent_type", "idx_fw_summaries_pair", "idx_suggestions_code",
    "idx_set_members_item",
)


def _v5_missing_performance_indexes(conn: sqlite3.Connection) -> bool:
    """True when a current v5 file lacks a CBOOK-12 performance index.

    Only indexes whose table exists are considered, so intentionally damaged
    tables are still reported as damage rather than silently repaired.
    """
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    indexes = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()}
    for name in _V5_PERF_INDEXES:
        table = _V5_INDEX_SPECS[name][0]
        if table in tables and name not in indexes:
            return True
    return False


def _ensure_performance_indexes(conn: sqlite3.Connection) -> None:
    """Create CBOOK-12 indexes on an existing v5 file without full migration."""
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        for name in _V5_PERF_INDEXES:
            table, cols, unique = _V5_INDEX_SPECS[name]
            uniq = "UNIQUE " if unique else ""
            conn.execute(
                f"CREATE {uniq}INDEX IF NOT EXISTS {name} "
                f"ON {table}({', '.join(cols)})")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _upgrade_partial_v5(conn: sqlite3.Connection) -> None:
    """Add missing additive v5 structures to an already-v5 project."""
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        _migrate_4_to_5(conn)
        report = _validate_connection(conn)
        if not report["ok"]:
            raise ValueError(
                "partial v5 schema repair did not produce a valid project")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _connect(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        uri = path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA query_only = ON")
        return conn
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


# Forward-only SQL migrations for versions >= 3 (v1 -> v2 needs Python for
# hash-chain backfill and lives in _migrate_1_to_2).  Each entry upgrades from
# the previous version inside one transaction.
MIGRATIONS: dict[int, list[str]] = {}


_EVENT_LOG_V2_DDL = """
CREATE TABLE IF NOT EXISTS event_log (
    id          TEXT PRIMARY KEY,
    seq         INTEGER NOT NULL,
    occurred_at TEXT NOT NULL,
    user_id     TEXT,
    event_type  TEXT NOT NULL,
    item_id     TEXT,
    detail      TEXT NOT NULL DEFAULT '{}',
    prev_hash   TEXT NOT NULL DEFAULT '',
    hash        TEXT NOT NULL DEFAULT ''
)"""

_COMMAND_JOURNAL_DDL = """
CREATE TABLE IF NOT EXISTS command_journal (
    id           TEXT PRIMARY KEY,
    seq          INTEGER NOT NULL,
    event_id     TEXT REFERENCES event_log(id),
    occurred_at  TEXT NOT NULL,
    command_type TEXT NOT NULL,
    target_id    TEXT,
    forward      TEXT NOT NULL DEFAULT '{}',
    inverse      TEXT NOT NULL DEFAULT '{}',
    status       TEXT NOT NULL DEFAULT 'applied',
    undoing_seq  INTEGER,
    updated_at   TEXT NOT NULL
)"""


_AI_V3_DDL = [
    """CREATE TABLE IF NOT EXISTS ai_runs (
        id TEXT PRIMARY KEY,
        provider TEXT NOT NULL DEFAULT 'fake',
        model TEXT NOT NULL DEFAULT 'fake',
        prompt_name TEXT NOT NULL DEFAULT '',
        prompt_hash TEXT NOT NULL DEFAULT '',
        params TEXT NOT NULL DEFAULT '{}',
        source_id TEXT REFERENCES items(id) ON DELETE SET NULL,
        source_hash TEXT NOT NULL DEFAULT '',
        output TEXT NOT NULL DEFAULT '',
        tokens_in INTEGER NOT NULL DEFAULT 0,
        tokens_out INTEGER NOT NULL DEFAULT 0,
        cost_usd REAL NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'completed',
        created_at TEXT NOT NULL,
        created_by TEXT REFERENCES users(id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_ai_runs_created ON ai_runs(created_at)",
    """CREATE TABLE IF NOT EXISTS ai_suggestions (
        id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES ai_runs(id) ON DELETE CASCADE,
        source_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        code_id TEXT REFERENCES items(id) ON DELETE SET NULL,
        start_x INTEGER NOT NULL DEFAULT 0,
        length_x INTEGER NOT NULL DEFAULT 0,
        quote TEXT NOT NULL DEFAULT '',
        rationale TEXT NOT NULL DEFAULT '',
        confidence REAL,
        status TEXT NOT NULL DEFAULT 'suggested',
        grounded INTEGER NOT NULL DEFAULT 0,
        source_hash TEXT NOT NULL DEFAULT '',
        coding_reference_id TEXT REFERENCES coding_references(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        decided_by TEXT REFERENCES users(id),
        decided_at TEXT,
        decision_note TEXT NOT NULL DEFAULT ''
    )""",
    "CREATE INDEX IF NOT EXISTS idx_ai_suggestions_source ON ai_suggestions(source_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_ai_suggestions_run ON ai_suggestions(run_id)",
    """CREATE TABLE IF NOT EXISTS ai_grounding_checks (
        id TEXT PRIMARY KEY,
        suggestion_id TEXT NOT NULL REFERENCES ai_suggestions(id) ON DELETE CASCADE,
        method TEXT NOT NULL DEFAULT 'exact',
        matched INTEGER NOT NULL DEFAULT 0,
        coverage REAL NOT NULL DEFAULT 0,
        detail TEXT NOT NULL DEFAULT '{}',
        checked_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_ai_grounding_suggestion ON ai_grounding_checks(suggestion_id)",
]

_AI_REF_INDEX_DDL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_ref_ai_suggestion "
    "ON coding_references(ai_suggestion_id) WHERE ai_suggestion_id IS NOT NULL"
)


def _missing_or_extra_fks(conn: sqlite3.Connection,
                          tables: set[str], *,
                          version: int = SCHEMA_VERSION) -> list[str]:
    issues: list[str] = []
    for table, expected in _required_fks_for_version(version).items():
        if table not in tables:
            continue
        actual = {(r[3], r[2], r[4], (r[6] or "").upper())
                  for r in conn.execute(
                      f"PRAGMA foreign_key_list('{table}')").fetchall()}
        if version < 5:
            # A fixture downgraded from a newer schema may already carry v5
            # columns/FKs; older-version validation ignores those additions.
            v5_cols = set(_V5_FKS.get(table, {}))
            actual = {fk for fk in actual if fk[0] not in v5_cols}
        exp = {(col, target_table, target_col, on_delete)
               for col, (target_table, target_col, on_delete)
               in expected.items()}
        for col, target_table, target_col, on_delete in sorted(exp - actual):
            issues.append(
                f"fk:{table}.{col}->{target_table}.{target_col} "
                f"ON DELETE {on_delete}")
        for col, target_table, target_col, on_delete in sorted(actual - exp):
            issues.append(
                f"unexpected fk:{table}.{col}->{target_table}.{target_col} "
                f"ON DELETE {on_delete}")
    return issues


def _missing_ai_foreign_keys(conn: sqlite3.Connection,
                             tables: set[str]) -> list[str]:
    # Backwards-compatible alias: full FK validation supersedes AI-only checks.
    return _missing_or_extra_fks(conn, tables)


def _ai_index_issues(conn: sqlite3.Connection) -> list[str]:
    """Validate the partial unique AI link index exactly (name + semantics)."""
    issues: list[str] = []
    rows = list(conn.execute("PRAGMA index_list('coding_references')").fetchall())
    found = [r for r in rows if r["name"] == "idx_ref_ai_suggestion"]
    if not found:
        return ["missing index idx_ref_ai_suggestion"]
    row = found[0]
    if int(row["unique"]) != 1:
        issues.append("idx_ref_ai_suggestion must be UNIQUE")
    if "partial" in row.keys() and int(row["partial"]) != 1:
        issues.append("idx_ref_ai_suggestion must be a partial index")
    key_cols = [(int(r["cid"]), r["name"]) for r in conn.execute(
        "PRAGMA index_xinfo('idx_ref_ai_suggestion')").fetchall()
        if int(r["key"]) == 1]
    if (len(key_cols) != 1 or key_cols[0][0] < 0
            or key_cols[0][1] != "ai_suggestion_id"):
        issues.append(
            "idx_ref_ai_suggestion must index only ai_suggestion_id "
            f"(found {key_cols})")
    sql_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'index' "
        "AND name = 'idx_ref_ai_suggestion'").fetchone()
    sql_norm = " ".join((sql_row[0] if sql_row and sql_row[0] else "").split())
    for ch in ('"', "`", "[", "]"):
        sql_norm = sql_norm.replace(ch, "")
    sql_norm = sql_norm.upper().replace("IF NOT EXISTS ", "")
    sql_norm = sql_norm.replace(" (", "(")
    expected_sql = (
        "CREATE UNIQUE INDEX IDX_REF_AI_SUGGESTION ON "
        "CODING_REFERENCES(AI_SUGGESTION_ID) WHERE AI_SUGGESTION_ID IS NOT NULL")
    if sql_norm != expected_sql:
        issues.append(
            "idx_ref_ai_suggestion SQL must be exactly "
            f"`{expected_sql}` (found `{sql_norm}`)")
    return issues


def _validate_ai_schema(conn: sqlite3.Connection, *,
                        version: int = SCHEMA_VERSION) -> None:
    """Raise if the v3 AI tables/columns/links/FKs are incomplete."""
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    missing: list[str] = []
    if "coding_references" in tables:
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info(coding_references)").fetchall()}
        if "ai_suggestion_id" not in cols:
            missing.append("coding_references.ai_suggestion_id")
        missing.extend(_ai_index_issues(conn))
    for table in sorted(_AI_TABLES):
        if table not in tables:
            missing.append(f"table:{table}")
            continue
        actual = {r[1] for r in conn.execute(
            f"PRAGMA table_info('{table}')").fetchall()}
        for col in sorted(_REQUIRED_COLUMNS[table] - actual):
            missing.append(f"{table}.{col}")
    missing.extend(_missing_or_extra_fks(conn, tables, version=version))
    if missing:
        raise ValueError(
            "migration did not produce a complete AI schema: "
            + ", ".join(missing[:8]))


def _ensure_v3_index(conn: sqlite3.Connection) -> None:
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'index' "
        "AND name = 'idx_ref_ai_suggestion'").fetchone() is not None:
        return
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    if "coding_references" not in tables:
        return
    cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(coding_references)").fetchall()}
    if "ai_suggestion_id" not in cols:
        return
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(_AI_REF_INDEX_DDL)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


_PRIVACY_V4_DDL = [
    """CREATE TABLE IF NOT EXISTS consent_records (
        id TEXT PRIMARY KEY,
        participant_code TEXT NOT NULL,
        participant_name TEXT NOT NULL DEFAULT '',
        contact TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'granted',
        purposes TEXT NOT NULL DEFAULT '["analysis","quotation","sharing"]',
        consent_reference TEXT NOT NULL DEFAULT '',
        granted_at TEXT,
        expires_at TEXT,
        notes TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_consent_participant "
    "ON consent_records(participant_code)",
    """CREATE TABLE IF NOT EXISTS source_consents (
        consent_id TEXT NOT NULL REFERENCES consent_records(id) ON DELETE CASCADE,
        source_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        created_at TEXT NOT NULL,
        PRIMARY KEY (consent_id, source_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_source_consents_source "
    "ON source_consents(source_id)",
    """CREATE TABLE IF NOT EXISTS consent_source_history (
        consent_id TEXT NOT NULL,
        source_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (consent_id, source_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_consent_source_history_source "
    "ON consent_source_history(source_id)",
    """CREATE TABLE IF NOT EXISTS consent_tombstones (
        id TEXT PRIMARY KEY,
        consent_id TEXT NOT NULL,
        participant_code TEXT NOT NULL DEFAULT '',
        source_ids TEXT NOT NULL DEFAULT '[]',
        reason TEXT NOT NULL DEFAULT '',
        removed_counts TEXT NOT NULL DEFAULT '{}',
        method TEXT NOT NULL DEFAULT 'secure_delete',
        vacuumed INTEGER NOT NULL DEFAULT 0,
        maintenance_error TEXT NOT NULL DEFAULT '',
        purged_at TEXT NOT NULL,
        purge_scope TEXT NOT NULL DEFAULT 'consent',
        created_at TEXT NOT NULL
    )""",
    "CREATE TRIGGER IF NOT EXISTS consent_tombstones_insert_guard "
    "BEFORE INSERT ON consent_tombstones "
    "WHEN NEW.id IS NULL OR NEW.id = '' "
    "OR EXISTS (SELECT 1 FROM consent_tombstones t WHERE t.id = NEW.id) "
    "BEGIN SELECT RAISE(ABORT, 'consent_tombstones is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS consent_tombstones_no_delete "
    "BEFORE DELETE ON consent_tombstones "
    "BEGIN SELECT RAISE(ABORT, 'consent_tombstones is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS consent_tombstones_immutable "
    "BEFORE UPDATE ON consent_tombstones "
    "WHEN NEW.id IS NOT OLD.id OR NEW.consent_id IS NOT OLD.consent_id "
    "OR NEW.participant_code IS NOT OLD.participant_code "
    "OR NEW.source_ids IS NOT OLD.source_ids OR NEW.reason IS NOT OLD.reason "
    "OR NEW.removed_counts IS NOT OLD.removed_counts OR NEW.method IS NOT OLD.method "
    "OR NEW.purged_at IS NOT OLD.purged_at OR NEW.purge_scope IS NOT OLD.purge_scope "
    "OR NEW.created_at IS NOT OLD.created_at OR NEW.vacuumed IS NULL "
    "OR NEW.vacuumed NOT IN (0, 1) "
    "OR (OLD.vacuumed = 1 AND (NEW.vacuumed IS NOT 1 "
    "OR NEW.maintenance_error IS NOT OLD.maintenance_error)) "
    "BEGIN SELECT RAISE(ABORT, 'consent_tombstones is immutable except vacuumed'); END",
]


_PRIVACY_TRIGGERS = ("consent_tombstones_insert_guard",
                     "consent_tombstones_no_delete",
                     "consent_tombstones_immutable")
_PRIVACY_INDEX_SQL = (
    "CREATE UNIQUE INDEX idx_consent_participant "
    "ON consent_records(participant_code)")
_PRIVACY_TRIGGER_SQL = {
    "consent_tombstones_insert_guard": (
        "CREATE TRIGGER consent_tombstones_insert_guard BEFORE INSERT "
        "ON consent_tombstones WHEN NEW.id IS NULL OR NEW.id = '' "
        "OR EXISTS (SELECT 1 FROM consent_tombstones t WHERE t.id = NEW.id) "
        "BEGIN SELECT RAISE(ABORT, 'consent_tombstones is append-only'); END"),
    "consent_tombstones_no_delete": (
        "CREATE TRIGGER consent_tombstones_no_delete BEFORE DELETE "
        "ON consent_tombstones BEGIN SELECT RAISE(ABORT, "
        "'consent_tombstones is append-only'); END"),
    "consent_tombstones_immutable": (
        "CREATE TRIGGER consent_tombstones_immutable BEFORE UPDATE "
        "ON consent_tombstones WHEN NEW.id IS NOT OLD.id "
        "OR NEW.consent_id IS NOT OLD.consent_id OR NEW.participant_code IS NOT OLD.participant_code "
        "OR NEW.source_ids IS NOT OLD.source_ids OR NEW.reason IS NOT OLD.reason "
        "OR NEW.removed_counts IS NOT OLD.removed_counts OR NEW.method IS NOT OLD.method "
        "OR NEW.purged_at IS NOT OLD.purged_at OR NEW.purge_scope IS NOT OLD.purge_scope "
        "OR NEW.created_at IS NOT OLD.created_at OR NEW.vacuumed IS NULL "
        "OR NEW.vacuumed NOT IN (0, 1) OR (OLD.vacuumed = 1 AND (NEW.vacuumed IS NOT 1 "
        "OR NEW.maintenance_error IS NOT OLD.maintenance_error)) "
        "BEGIN SELECT RAISE(ABORT, 'consent_tombstones is immutable except vacuumed'); END"),
}


def _norm_sql(sql: Any) -> str:
    text = str(sql or "")
    for ch in ('"', "`", "[", "]"):
        text = text.replace(ch, "")
    return " ".join(text.split()).upper().rstrip(";").strip()


def _privacy_structure_issues(conn: sqlite3.Connection,
                              tables: set[str] | None = None) -> list[str]:
    """Privacy-only index and tombstone trigger definitions must be exact."""
    issues: list[str] = []
    if tables is None:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    if "consent_records" in tables:
        idx = [r for r in conn.execute("PRAGMA index_list('consent_records')")
               if r["name"] == "idx_consent_participant"]
        if not idx:
            issues.append("missing index idx_consent_participant")
        else:
            row = idx[0]
            if int(row["unique"]) != 1:
                issues.append("idx_consent_participant must be UNIQUE")
            if "partial" in row.keys() and int(row["partial"]) != 0:
                issues.append("idx_consent_participant must not be partial")
            key_cols = [(int(r["cid"]), r["name"]) for r in conn.execute(
                "PRAGMA index_xinfo('idx_consent_participant')").fetchall()
                if int(r["key"]) == 1]
            if (len(key_cols) != 1 or key_cols[0][0] < 0
                    or key_cols[0][1] != "participant_code"):
                issues.append(
                    "idx_consent_participant must index only participant_code "
                    f"(found {key_cols})")
            sql_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' "
                "AND name = 'idx_consent_participant'").fetchone()
            stored = sql_row[0] if sql_row is not None else ""
            if _norm_sql(stored) != _norm_sql(_PRIVACY_INDEX_SQL):
                issues.append(
                    "idx_consent_participant SQL must be exactly "
                    f"`{_PRIVACY_INDEX_SQL}` (found `{stored}`)")
    if "consent_tombstones" in tables:
        for trigger in _PRIVACY_TRIGGERS:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = ?",
                (trigger,)).fetchone()
            if row is None:
                issues.append(f"missing trigger {trigger}")
            elif _norm_sql(row[0]) != _norm_sql(_PRIVACY_TRIGGER_SQL[trigger]):
                issues.append(f"trigger {trigger} SQL does not match the required definition")
    return issues


def _validate_privacy_schema(conn: sqlite3.Connection, *,
                             version: int = SCHEMA_VERSION) -> None:
    """Raise if the v4 consent/privacy tables/columns/links are incomplete."""
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    missing: list[str] = []
    for table in sorted(_PRIVACY_TABLES):
        if table not in tables:
            missing.append(f"table:{table}")
            continue
        actual = {r[1] for r in conn.execute(
            f"PRAGMA table_info('{table}')").fetchall()}
        for col in sorted(_REQUIRED_COLUMNS[table] - actual):
            missing.append(f"{table}.{col}")
    missing.extend(_privacy_structure_issues(conn, tables))
    missing.extend(_missing_or_extra_fks(conn, tables, version=version))
    if missing:
        raise ValueError(
            "migration did not produce a complete privacy schema: "
            + ", ".join(missing[:8]))


_V5_DDL = [
    """CREATE TABLE IF NOT EXISTS source_blobs (
        sha256 TEXT PRIMARY KEY,
        data BLOB NOT NULL,
        size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS case_source_links (
        id TEXT PRIMARY KEY,
        case_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        source_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        link_kind TEXT NOT NULL DEFAULT 'whole' CHECK (link_kind IN ('whole','span','row')),
        start_x INTEGER, length_x INTEGER,
        start_y INTEGER, length_y INTEGER,
        start_z INTEGER, length_z INTEGER,
        created_at TEXT NOT NULL, modified_at TEXT NOT NULL,
        created_by TEXT REFERENCES users(id),
        modified_by TEXT REFERENCES users(id),
        CHECK (
          (link_kind='whole' AND start_x IS NULL AND length_x IS NULL
           AND start_y IS NULL AND length_y IS NULL AND start_z IS NULL AND length_z IS NULL)
          OR (link_kind='span' AND start_x IS NOT NULL AND length_x IS NOT NULL
              AND start_x >= 0 AND length_x > 0
              AND start_y IS NULL AND length_y IS NULL AND start_z IS NULL AND length_z IS NULL)
          OR (link_kind='row' AND start_x IS NULL AND length_x IS NULL
              AND start_y IS NOT NULL AND start_y >= 0
              AND length_y IS NOT NULL AND length_y > 0
              AND ((start_z IS NULL AND length_z IS NULL)
                   OR (start_z IS NOT NULL AND length_z IS NOT NULL AND start_z >= 0 AND length_z > 0)))
        )
    )""",
    "CREATE INDEX IF NOT EXISTS idx_case_source_links_case ON case_source_links(case_id, source_id)",
    "CREATE INDEX IF NOT EXISTS idx_case_source_links_source ON case_source_links(source_id, case_id)",
    """CREATE TABLE IF NOT EXISTS attribute_options (
        id TEXT PRIMARY KEY,
        attribute_id TEXT NOT NULL REFERENCES attributes(id) ON DELETE CASCADE,
        label TEXT NOT NULL,
        value_key TEXT,
        ordinal INTEGER NOT NULL DEFAULT 0,
        color_argb INTEGER,
        option_kind TEXT NOT NULL DEFAULT 'value' CHECK (option_kind IN ('value','unassigned','not_applicable')),
        active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1)),
        created_at TEXT NOT NULL, modified_at TEXT NOT NULL
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_attribute_options_label ON attribute_options(attribute_id, label)",
    "CREATE INDEX IF NOT EXISTS idx_attribute_options_order ON attribute_options(attribute_id, ordinal)",
    """CREATE TABLE IF NOT EXISTS consent_cases (
        consent_id TEXT NOT NULL REFERENCES consent_records(id) ON DELETE CASCADE,
        case_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        created_at TEXT NOT NULL,
        PRIMARY KEY (consent_id, case_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_consent_cases_case ON consent_cases(case_id)",
    """CREATE TABLE IF NOT EXISTS user_groups (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        created_by TEXT REFERENCES users(id)
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_user_groups_name ON user_groups(name COLLATE NOCASE)",
    """CREATE TABLE IF NOT EXISTS user_group_members (
        group_id TEXT NOT NULL REFERENCES user_groups(id) ON DELETE CASCADE,
        user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        added_at TEXT NOT NULL,
        PRIMARY KEY (group_id, user_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_user_group_members_user ON user_group_members(user_id)",
    """CREATE TABLE IF NOT EXISTS merge_runs (
        id TEXT PRIMARY KEY,
        source_project_id TEXT,
        source_title TEXT NOT NULL DEFAULT '',
        package_sha256 TEXT NOT NULL,
        content_sha256 TEXT NOT NULL DEFAULT '',
        source_actor_id TEXT,
        policy TEXT NOT NULL DEFAULT '{}',
        summary TEXT NOT NULL DEFAULT '{}',
        conflicts TEXT NOT NULL DEFAULT '[]',
        journal_command_id TEXT,
        backup_path TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        created_by TEXT REFERENCES users(id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_merge_runs_identity ON merge_runs(source_project_id, content_sha256, created_at)",
    """CREATE TABLE IF NOT EXISTS code_recent (
        user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        code_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        last_used_at TEXT NOT NULL,
        use_count INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY (user_id, code_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_code_recent_user ON code_recent(user_id, last_used_at DESC)",
    """CREATE TABLE IF NOT EXISTS code_favorites (
        user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        code_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        ordinal INTEGER NOT NULL DEFAULT 0,
        added_at TEXT NOT NULL,
        PRIMARY KEY (user_id, code_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_code_favorites_user ON code_favorites(user_id, ordinal)",
    """CREATE TABLE IF NOT EXISTS code_shortcuts (
        user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        slot INTEGER NOT NULL CHECK (typeof(slot) = 'integer' AND slot BETWEEN 1 AND 9),
        code_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (user_id, slot),
        UNIQUE (user_id, code_id)
    )""",
    """CREATE TABLE IF NOT EXISTS framework_summaries (
        row_item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        col_item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        summary TEXT NOT NULL DEFAULT '',
        summary_format TEXT NOT NULL DEFAULT 'plain'
            CHECK (summary_format IN ('plain','markdown')),
        char_count INTEGER NOT NULL DEFAULT 0 CHECK (char_count >= 0),
        revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
        updated_at TEXT NOT NULL,
        updated_by TEXT REFERENCES users(id) ON DELETE NO ACTION,
        origin TEXT NOT NULL DEFAULT 'human'
            CHECK (origin IN ('human','ai')),
        ai_run_id TEXT REFERENCES ai_runs(id) ON DELETE SET NULL,
        ai_confirmed_by TEXT REFERENCES users(id) ON DELETE NO ACTION,
        ai_confirmed_at TEXT,
        human_edited INTEGER NOT NULL DEFAULT 0 CHECK (human_edited IN (0,1)),
        PRIMARY KEY (row_item_id, col_item_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_fw_summaries_col ON framework_summaries(col_item_id)",
    "CREATE INDEX IF NOT EXISTS idx_fw_summaries_updated ON framework_summaries(updated_at)",
    """CREATE TABLE IF NOT EXISTS framework_summary_links (
        id TEXT PRIMARY KEY,
        row_item_id TEXT NOT NULL,
        col_item_id TEXT NOT NULL,
        coding_reference_id TEXT REFERENCES coding_references(id) ON DELETE SET NULL,
        source_id TEXT REFERENCES items(id) ON DELETE CASCADE,
        region_id TEXT REFERENCES regions(id) ON DELETE SET NULL,
        start_x INTEGER NOT NULL DEFAULT 0 CHECK (start_x >= 0),
        length_x INTEGER NOT NULL DEFAULT 0 CHECK (length_x >= 0),
        summary_start INTEGER NOT NULL DEFAULT 0 CHECK (summary_start >= 0),
        summary_length INTEGER NOT NULL DEFAULT 0 CHECK (summary_length >= 0),
        summary_quote TEXT NOT NULL DEFAULT '',
        anchor_quote TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        created_by TEXT REFERENCES users(id) ON DELETE NO ACTION,
        FOREIGN KEY (row_item_id, col_item_id)
            REFERENCES framework_summaries(row_item_id, col_item_id) ON DELETE CASCADE,
        CHECK (coding_reference_id IS NOT NULL OR (source_id IS NOT NULL AND length_x > 0))
    )""",
    "CREATE INDEX IF NOT EXISTS idx_fw_links_cell ON framework_summary_links(row_item_id, col_item_id)",
    "CREATE INDEX IF NOT EXISTS idx_fw_links_source ON framework_summary_links(source_id)",
    "CREATE INDEX IF NOT EXISTS idx_fw_links_ref ON framework_summary_links(coding_reference_id)",
    "CREATE INDEX IF NOT EXISTS idx_fw_links_region ON framework_summary_links(region_id)",
    """CREATE TABLE IF NOT EXISTS datasets (
        source_id TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        layout TEXT NOT NULL DEFAULT 'single'
               CHECK (layout IN ('single','per_response','per_question')),
        row_count INTEGER NOT NULL DEFAULT 0 CHECK (row_count >= 0),
        column_count INTEGER NOT NULL DEFAULT 0 CHECK (column_count >= 0),
        id_column INTEGER,
        delimiter TEXT NOT NULL DEFAULT ',',
        encoding TEXT NOT NULL DEFAULT 'utf-8',
        created_at TEXT NOT NULL,
        modified_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS dataset_columns (
        id TEXT PRIMARY KEY,
        dataset_id TEXT NOT NULL REFERENCES datasets(source_id) ON DELETE CASCADE,
        ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
        name TEXT NOT NULL,
        display_name TEXT NOT NULL DEFAULT '',
        data_type TEXT NOT NULL DEFAULT 'text'
                  CHECK (data_type IN ('text','integer','number','date','boolean','single_select','multi_select')),
        role TEXT NOT NULL DEFAULT 'classifying'
             CHECK (role IN ('codable','classifying','ignore')),
        question_text TEXT NOT NULL DEFAULT '',
        attribute_id TEXT REFERENCES attributes(id) ON DELETE SET NULL,
        source_id TEXT REFERENCES items(id) ON DELETE SET NULL,
        UNIQUE (dataset_id, ordinal)
    )""",
    """CREATE TABLE IF NOT EXISTS dataset_rows (
        dataset_id TEXT NOT NULL REFERENCES datasets(source_id) ON DELETE CASCADE,
        row_index INTEGER NOT NULL CHECK (row_index >= 0),
        identifier TEXT NOT NULL DEFAULT '',
        case_id TEXT REFERENCES items(id) ON DELETE SET NULL,
        source_id TEXT REFERENCES items(id) ON DELETE SET NULL,
        PRIMARY KEY (dataset_id, row_index)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_dataset_rows_case ON dataset_rows(case_id)",
    "CREATE INDEX IF NOT EXISTS idx_dataset_rows_source ON dataset_rows(source_id)",
    "CREATE INDEX IF NOT EXISTS idx_dataset_columns_attr ON dataset_columns(attribute_id)",
    """CREATE TABLE IF NOT EXISTS dataset_row_payloads (
        dataset_id TEXT NOT NULL,
        row_index INTEGER NOT NULL CHECK (row_index >= 0),
        native_row_id TEXT NOT NULL,
        values_json TEXT NOT NULL,
        modified_at TEXT,
        PRIMARY KEY (dataset_id, row_index),
        UNIQUE (dataset_id, native_row_id),
        FOREIGN KEY (dataset_id, row_index)
            REFERENCES dataset_rows(dataset_id, row_index) ON DELETE CASCADE
    )""",
    """CREATE TABLE IF NOT EXISTS dataset_row_history (
        dataset_id TEXT NOT NULL,
        row_index INTEGER NOT NULL,
        identifier TEXT NOT NULL DEFAULT '',
        case_id TEXT,
        source_id TEXT,
        archived_at TEXT NOT NULL,
        PRIMARY KEY (dataset_id, row_index)
    )""",
    """CREATE TABLE IF NOT EXISTS dataset_column_history (
        dataset_id TEXT NOT NULL,
        attribute_id TEXT NOT NULL,
        source_id TEXT,
        archived_at TEXT NOT NULL,
        PRIMARY KEY (dataset_id, attribute_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_ds_row_history_source ON dataset_row_history(source_id)",
    "CREATE INDEX IF NOT EXISTS idx_ds_row_history_case ON dataset_row_history(case_id)",
    "CREATE INDEX IF NOT EXISTS idx_ds_col_history_attr ON dataset_column_history(attribute_id)",
    """CREATE TABLE IF NOT EXISTS dataset_inferred_options (
        attribute_id TEXT NOT NULL REFERENCES attributes(id) ON DELETE CASCADE,
        label TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (attribute_id, label)
    )""",
    """CREATE TABLE IF NOT EXISTS dataset_row_attributes (
        dataset_id TEXT NOT NULL,
        row_index INTEGER NOT NULL,
        attribute_id TEXT NOT NULL,
        value_id TEXT NOT NULL,
        PRIMARY KEY (dataset_id, row_index, attribute_id, value_id)
    )""",
    """CREATE TABLE IF NOT EXISTS dataset_value_tracking (
        dataset_id TEXT PRIMARY KEY,
        tracked_at TEXT NOT NULL
    )""",
]


_V5_INDEXES = [
    "idx_case_source_links_case", "idx_case_source_links_source",
    "idx_attribute_options_label", "idx_attribute_options_order",
    "idx_attr_values_option", "idx_attr_values_lookup",
    "idx_consent_cases_case", "idx_users_identity", "idx_users_merged",
    "idx_user_groups_name", "idx_user_group_members_user",
    "idx_merge_runs_identity", "idx_code_recent_user",
    "idx_code_favorites_user", "idx_fw_summaries_col",
    "idx_fw_summaries_updated", "idx_fw_links_cell", "idx_fw_links_source",
    "idx_fw_links_ref", "idx_fw_links_region", "idx_ref_source_code",
    "idx_ref_code_source", "idx_ref_identity", "idx_ref_source_region",
    "idx_items_code_tree", "idx_items_parent_type",
    "idx_fw_summaries_pair", "idx_suggestions_code",
    "idx_set_members_item",
]


_V5_INDEX_SPECS = {
    "idx_case_source_links_case": ("case_source_links", ["case_id", "source_id"], False),
    "idx_case_source_links_source": ("case_source_links", ["source_id", "case_id"], False),
    "idx_attribute_options_label": ("attribute_options", ["attribute_id", "label"], True),
    "idx_attribute_options_order": ("attribute_options", ["attribute_id", "ordinal"], False),
    "idx_attr_values_option": ("attribute_values", ["option_id"], False),
    "idx_attr_values_lookup": ("attribute_values", ["attribute_id", "value_text", "item_id"], False),
    "idx_consent_cases_case": ("consent_cases", ["case_id"], False),
    "idx_users_identity": ("users", ["name", "initials"], False),
    "idx_users_merged": ("users", ["merged_into_id"], False),
    "idx_user_groups_name": ("user_groups", ["name"], True),
    "idx_user_group_members_user": ("user_group_members", ["user_id"], False),
    "idx_merge_runs_identity": (
        "merge_runs", ["source_project_id", "content_sha256", "created_at"], False),
    "idx_code_recent_user": ("code_recent", ["user_id", "last_used_at"], False),
    "idx_code_favorites_user": ("code_favorites", ["user_id", "ordinal"], False),
    "idx_fw_summaries_col": ("framework_summaries", ["col_item_id"], False),
    "idx_fw_summaries_updated": ("framework_summaries", ["updated_at"], False),
    "idx_fw_links_cell": ("framework_summary_links", ["row_item_id", "col_item_id"], False),
    "idx_fw_links_source": ("framework_summary_links", ["source_id"], False),
    "idx_fw_links_ref": ("framework_summary_links", ["coding_reference_id"], False),
    "idx_fw_links_region": ("framework_summary_links", ["region_id"], False),
    "idx_ref_source_code": ("coding_references", ["source_id", "code_id"], False),
    "idx_ref_code_source": ("coding_references", ["code_id", "source_id"], False),
    "idx_sources_sha256": ("sources", ["sha256"], False),
    "idx_sources_origin": ("sources", ["origin"], False),
    "idx_sources_batch": ("sources", ["import_batch_id"], False),
    "idx_dataset_rows_case": ("dataset_rows", ["case_id"], False),
    "idx_dataset_rows_source": ("dataset_rows", ["source_id"], False),
    "idx_dataset_columns_attr": ("dataset_columns", ["attribute_id"], False),
    "idx_ds_row_history_source": ("dataset_row_history", ["source_id"], False),
    "idx_ds_row_history_case": ("dataset_row_history", ["case_id"], False),
    "idx_ds_col_history_attr": ("dataset_column_history", ["attribute_id"], False),
    "idx_ref_identity": (
        "coding_references",
        ["code_id", "source_id", "start_x", "length_x", "ref_type"], False),
    "idx_ref_source_region": (
        "coding_references", ["source_id", "region_id", "start_x"], False),
    "idx_items_code_tree": ("items", ["type", "parent_id", "ordinal"], False),
    "idx_items_parent_type": ("items", ["parent_id", "type", "ordinal"], False),
    "idx_fw_summaries_pair": (
        "framework_summaries", ["row_item_id", "col_item_id"], False),
    "idx_suggestions_code": ("ai_suggestions", ["code_id", "status"], False),
    "idx_set_members_item": ("set_members", ["item_id"], False),
}

_V5_PK_SPECS = {
    "case_source_links": ["id"],
    "attribute_options": ["id"],
    "consent_cases": ["consent_id", "case_id"],
    "attribute_values": ["id"],
    "user_groups": ["id"],
    "user_group_members": ["group_id", "user_id"],
    "merge_runs": ["id"],
    "code_recent": ["user_id", "code_id"],
    "code_favorites": ["user_id", "code_id"],
    "code_shortcuts": ["user_id", "slot"],
    "framework_summaries": ["row_item_id", "col_item_id"],
    "framework_summary_links": ["id"],
    "source_blobs": ["sha256"],
    "datasets": ["source_id"],
    "dataset_columns": ["id"],
    "dataset_rows": ["dataset_id", "row_index"],
    "dataset_row_payloads": ["dataset_id", "row_index"],
    "dataset_row_history": ["dataset_id", "row_index"],
    "dataset_column_history": ["dataset_id", "attribute_id"],
    "dataset_inferred_options": ["attribute_id", "label"],
    "dataset_row_attributes": ["dataset_id", "row_index", "attribute_id",
                              "value_id"],
    "dataset_value_tracking": ["dataset_id"],
}

_V5_NOT_NULL_SPECS = {
    "case_source_links": ["case_id", "source_id", "link_kind", "created_at", "modified_at"],
    "attribute_options": ["attribute_id", "label", "ordinal", "option_kind", "active", "created_at", "modified_at"],
    "consent_cases": ["consent_id", "case_id", "created_at"],
    "attribute_values": ["attribute_id", "item_id", "ordinal", "created_at", "modified_at"],
    "user_groups": ["name", "description", "created_at", "updated_at"],
    "user_group_members": ["group_id", "user_id", "added_at"],
    "merge_runs": ["source_title", "package_sha256", "content_sha256",
                   "policy", "summary", "conflicts", "backup_path", "created_at"],
    "code_recent": ["user_id", "code_id", "last_used_at", "use_count"],
    "code_favorites": ["user_id", "code_id", "ordinal", "added_at"],
    "code_shortcuts": ["user_id", "slot", "code_id", "updated_at"],
    "framework_summaries": ["row_item_id", "col_item_id", "summary",
                            "summary_format", "char_count", "revision",
                            "updated_at", "origin", "human_edited"],
    "framework_summary_links": ["id", "row_item_id", "col_item_id",
                                "start_x", "length_x", "summary_start",
                                "summary_length", "summary_quote",
                                "anchor_quote", "note", "created_at"],
    "source_blobs": ["sha256", "data", "size_bytes", "created_at"],
    "datasets": ["source_id", "name", "layout", "row_count", "column_count",
                 "delimiter", "encoding", "created_at", "modified_at"],
    "dataset_columns": ["id", "dataset_id", "ordinal", "name",
                        "display_name", "data_type", "role", "question_text"],
    "dataset_rows": ["dataset_id", "row_index", "identifier"],
    "dataset_row_payloads": ["dataset_id", "row_index", "native_row_id",
                             "values_json"],
    "dataset_row_history": ["dataset_id", "row_index", "identifier",
                            "archived_at"],
    "dataset_column_history": ["dataset_id", "attribute_id", "archived_at"],
    "dataset_inferred_options": ["attribute_id", "label", "created_at"],
    "dataset_row_attributes": ["dataset_id", "row_index", "attribute_id",
                              "value_id"],
    "dataset_value_tracking": ["dataset_id", "tracked_at"],
}

_V5_CHECK_TOKENS = {
    "case_source_links": [
        "CHECK (LINK_KIND IN ('WHOLE','SPAN','ROW'))",
        "LINK_KIND='WHOLE' AND START_X IS NULL AND LENGTH_X IS NULL AND START_Y IS NULL AND LENGTH_Y IS NULL AND START_Z IS NULL AND LENGTH_Z IS NULL",
        "LINK_KIND='SPAN' AND START_X IS NOT NULL AND LENGTH_X IS NOT NULL AND START_X >= 0 AND LENGTH_X > 0 AND START_Y IS NULL AND LENGTH_Y IS NULL AND START_Z IS NULL AND LENGTH_Z IS NULL",
        "LINK_KIND='ROW' AND START_X IS NULL AND LENGTH_X IS NULL AND START_Y IS NOT NULL AND START_Y >= 0 AND LENGTH_Y IS NOT NULL AND LENGTH_Y > 0 AND ((START_Z IS NULL AND LENGTH_Z IS NULL) OR (START_Z IS NOT NULL AND LENGTH_Z IS NOT NULL AND START_Z >= 0 AND LENGTH_Z > 0))",
    ],
    "attribute_options": [
        "CHECK (OPTION_KIND IN ('VALUE','UNASSIGNED','NOT_APPLICABLE'))",
        "CHECK (ACTIVE IN (0,1))",
    ],
    "code_shortcuts": [
        "CHECK (TYPEOF(SLOT) = 'INTEGER' AND SLOT BETWEEN 1 AND 9)"],
    "framework_summaries": [
        "CHECK (SUMMARY_FORMAT IN ('PLAIN','MARKDOWN'))",
        "CHECK (CHAR_COUNT >= 0)", "CHECK (REVISION >= 0)",
        "CHECK (ORIGIN IN ('HUMAN','AI'))",
        "CHECK (HUMAN_EDITED IN (0,1))"],
    "framework_summary_links": [
        "CHECK (START_X >= 0)", "CHECK (LENGTH_X >= 0)",
        "CHECK (SUMMARY_START >= 0)", "CHECK (SUMMARY_LENGTH >= 0)",
        "CHECK (CODING_REFERENCE_ID IS NOT NULL OR (SOURCE_ID IS NOT NULL AND LENGTH_X > 0))"],
    "source_blobs": ["CHECK (SIZE_BYTES >= 0)"],
    "datasets": [
        "CHECK (LAYOUT IN ('SINGLE','PER_RESPONSE','PER_QUESTION'))",
        "CHECK (ROW_COUNT >= 0)", "CHECK (COLUMN_COUNT >= 0)"],
    "dataset_columns": [
        "CHECK (ORDINAL >= 0)",
        "CHECK (DATA_TYPE IN ('TEXT','INTEGER','NUMBER','DATE','BOOLEAN','SINGLE_SELECT','MULTI_SELECT'))",
        "CHECK (ROLE IN ('CODABLE','CLASSIFYING','IGNORE'))"],
    "dataset_rows": ["CHECK (ROW_INDEX >= 0)"],
    "dataset_row_payloads": ["CHECK (ROW_INDEX >= 0)"],
}


def _v5_structure_issues(conn: sqlite3.Connection) -> list[str]:
    issues: list[str] = []
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table','view')").fetchall()}
    if "framework_cells" in tables:
        issues.append("table:framework_cells must not exist in schema v5")
    check_tables = set(_V5_TABLES_ADDED)
    if "attribute_values" in tables:
        check_tables.add("attribute_values")
    if "users" in tables:
        uinfo = list(conn.execute("PRAGMA table_info('users')").fetchall())
        ucols = {r[1] for r in uinfo}
        for col in ("role", "locale", "disabled", "merged_into_id"):
            if col not in ucols:
                issues.append(f"users.{col}")
        unotnull = {r[1] for r in uinfo if int(r[3]) == 1 or int(r[5]) > 0}
        for col in ("role", "locale", "disabled"):
            if col in ucols and col not in unotnull:
                issues.append(f"notnull:users.{col}")
        if "merged_into_id" in unotnull:
            issues.append("nullable:users.merged_into_id")
        urow = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'users'"
        ).fetchone()
        usql = " ".join((urow[0] if urow and urow[0] else "").split()).upper()
        for token in (
                "CHECK (ROLE IN ('OWNER','EDITOR','VIEWER'))",
                "CHECK (DISABLED IN (0, 1))"):
            if token not in usql:
                issues.append(f"check:users:{token}")
    for table in sorted(check_tables):
        if table not in tables:
            issues.append(f"table:{table}")
            continue
        info = list(conn.execute(f"PRAGMA table_info('{table}')").fetchall())
        actual = {r[1] for r in info}
        for col in sorted(_REQUIRED_COLUMNS[table] - actual):
            issues.append(f"{table}.{col}")
        pk = [r[1] for r in sorted(
            [r for r in info if int(r[5]) > 0], key=lambda r: int(r[5]))]
        if table in _V5_PK_SPECS and pk != _V5_PK_SPECS[table]:
            issues.append(
                f"pk:{table} expected {_V5_PK_SPECS[table]} found {pk}")
        notnull = {r[1] for r in info if int(r[3]) == 1 or int(r[5]) > 0}
        expected_notnull = set(_V5_NOT_NULL_SPECS.get(table, [])) | set(pk)
        for col in sorted(expected_notnull - notnull):
            issues.append(f"notnull:{table}.{col}")
        for col in sorted(notnull - expected_notnull):
            issues.append(f"unexpected_notnull:{table}.{col}")
        if table == "attribute_values":
            option_col = next((r for r in info if r[1] == "option_id"), None)
            if option_col is not None and int(option_col[3]) == 1:
                issues.append("nullable:attribute_values.option_id")
            continue
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,)).fetchone()
        sql_norm = " ".join((row[0] if row and row[0] else "").split()).upper()
        for token in _V5_CHECK_TOKENS.get(table, []):
            if token not in sql_norm:
                issues.append(f"check:{table}:{token}")
    for table, cols_req, tokens in (
            ("items", ("nickname", "code_role"),
             ("CHECK (CODE_ROLE IN ('THEME', 'CATEGORY'))",)),
            ("coding_references", ("anchor_state", "anchor_note"),
             ("CHECK (ANCHOR_STATE IN ('OK', 'REVIEW'))",))):
        if table not in tables:
            continue
        info = list(conn.execute(f"PRAGMA table_info('{table}')").fetchall())
        actual_cols = {r[1] for r in info}
        for col in cols_req:
            if col not in actual_cols:
                issues.append(f"{table}.{col}")
        trow = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,)).fetchone()
        tsql = " ".join((trow[0] if trow and trow[0] else "").split()).upper()
        for token in tokens:
            if token not in tsql:
                issues.append(f"check:{table}:{token}")
        notnull_cols = {r[1] for r in info if int(r[3]) == 1}
        for col in cols_req:
            if col in actual_cols and col not in notnull_cols:
                issues.append(f"notnull:{table}.{col}")
        expected_defaults = (
            {"nickname": "''", "code_role": "'theme'"}
            if table == "items" else
            {"anchor_state": "'ok'", "anchor_note": "''"})
        defaults = {r[1]: (r[4] if r[4] is not None else None) for r in info}
        for col, expected in expected_defaults.items():
            actual = defaults.get(col)
            if actual is None:
                issues.append(f"default:{table}.{col} missing")
            elif str(actual).strip() != expected:
                issues.append(
                    f"default:{table}.{col} expected {expected} "
                    f"found {actual}")
    if "code_shortcuts" in tables:
        unique_pair = False
        for idx in conn.execute(
                "PRAGMA index_list('code_shortcuts')").fetchall():
            if int(idx["unique"]) != 1:
                continue
            if "partial" in idx.keys() and int(idx["partial"]) != 0:
                continue
            cols = [r[2] for r in conn.execute(
                f"PRAGMA index_xinfo('{idx['name']}')").fetchall()
                if int(r[5]) == 1]
            if cols == ["user_id", "code_id"]:
                unique_pair = True
                break
        if not unique_pair:
            issues.append("unique:code_shortcuts(user_id,code_id)")
    if "framework_matrices" in tables:
        fm_info = list(conn.execute(
            "PRAGMA table_info('framework_matrices')").fetchall())
        fm_cols = {r[1] for r in fm_info}
        if "config_revision" not in fm_cols:
            issues.append("framework_matrices.config_revision")
        fm_defaults = {r[1]: r[4] for r in fm_info}
        if fm_defaults.get("config_revision") != "0":
            issues.append(
                f"default:framework_matrices.config_revision expected 0 "
                f"found {fm_defaults.get('config_revision')}")
        for row in conn.execute(
                "SELECT item_id FROM framework_matrices WHERE config_revision < 0"):
            issues.append(f"framework_config_revision_invalid:{row['item_id']}")
    if "sources" in tables:
        sinfo = list(conn.execute("PRAGMA table_info('sources')").fetchall())
        scols = {r[1] for r in sinfo}
        for col in ("sha256", "origin", "import_batch_id", "blob_sha256"):
            if col not in scols:
                issues.append(f"sources.{col}")
        snotnull = {r[1] for r in sinfo if int(r[3]) == 1 or int(r[5]) > 0}
        if "origin" in scols and "origin" not in snotnull:
            issues.append("notnull:sources.origin")
        for col in ("sha256", "import_batch_id", "blob_sha256"):
            if col in snotnull:
                issues.append(f"nullable:sources.{col}")
        srow = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'sources'"
        ).fetchone()
        ssql = " ".join((srow[0] if srow and srow[0] else "").split()).upper()
        token = ("CHECK (ORIGIN IN ('LOCAL','PASTED','URL','EMAIL','QDPX',"
                 "'LEGACY','SURVEY_RESPONSE','SURVEY_QUESTION'))")
        if token not in ssql:
            issues.append(f"check:sources:{token}")
        sdefaults = {r[1]: r[4] for r in sinfo}
        if str(sdefaults.get("origin")).strip() != "'local'":
            issues.append(
                f"default:sources.origin expected 'local' "
                f"found {sdefaults.get('origin')}")
    if "source_blobs" in tables:
        for row in conn.execute(
                "SELECT sha256, data, size_bytes FROM source_blobs"):
            data = row["data"]
            size = int(row["size_bytes"] or 0)
            if len(data) != size:
                issues.append(f"source_blob_size_mismatch:{row['sha256']}")
            if hashlib.sha256(bytes(data)).hexdigest() != row["sha256"]:
                issues.append(f"source_blob_sha_mismatch:{row['sha256']}")
    if "framework_summaries" in tables:
        for row in conn.execute(
                "SELECT row_item_id, col_item_id, summary, char_count, revision "
                "FROM framework_summaries ORDER BY row_item_id, col_item_id"):
            if int(row["char_count"] or 0) != len(row["summary"] or ""):
                issues.append(
                    "framework_char_count_mismatch:"
                    f"{row['row_item_id']}|{row['col_item_id']}")
            if int(row["revision"] or 0) < 0:
                issues.append("framework_revision_invalid")
    indexes = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()}
    for name, (table, cols, must_unique) in _V5_INDEX_SPECS.items():
        if table not in tables:
            continue
        if name not in indexes:
            issues.append(f"index:{name}")
            continue
        listed = list(conn.execute(f"PRAGMA index_list('{table}')").fetchall())
        entry = next((r for r in listed if r["name"] == name), None)
        if entry is None:
            issues.append(f"index_owner:{name} not on {table}")
            continue
        if int(entry["unique"]) != (1 if must_unique else 0):
            issues.append(f"index_unique:{name}")
        if "partial" in entry.keys() and int(entry["partial"]) != 0:
            issues.append(f"index_partial:{name}")
        info = list(conn.execute(f"PRAGMA index_xinfo('{name}')").fetchall())
        numeric = [r[2] for r in info if int(r[5]) == 1]
        if numeric != cols:
            issues.append(f"index_columns:{name} expected {cols} found {numeric}")
    return issues


def _validate_v5_schema(conn: sqlite3.Connection, *,
                        version: int = SCHEMA_VERSION) -> None:
    """Raise if the v5 cases/options/consent tables, columns or FKs are missing."""
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    problems = _v5_structure_issues(conn)
    problems.extend(_missing_or_extra_fks(
        conn, tables, version=max(version, 5)))
    if problems:
        raise ValueError(
            "migration did not produce a complete v5 schema: "
            + ", ".join(problems[:8]))

def _validate_identity_schema(conn: sqlite3.Connection, *,
                              version: int = SCHEMA_VERSION) -> None:
    """Validate v5 identity/collaboration tables and invariants."""
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    problems: list[str] = []
    for table in ("user_groups", "user_group_members", "merge_runs"):
        if table not in tables:
            problems.append(f"table:{table}")
            continue
        cols = {r[1] for r in conn.execute(
            f"PRAGMA table_info('{table}')").fetchall()}
        for col in sorted(_REQUIRED_COLUMNS[table] - cols):
            problems.append(f"{table}.{col}")
    if "users" in tables:
        ucols = {r[1] for r in conn.execute(
            "PRAGMA table_info('users')").fetchall()}
        for col in ("role", "locale", "disabled", "merged_into_id"):
            if col not in ucols:
                problems.append(f"users.{col}")
        users = [dict(r) for r in conn.execute(
            "SELECT id, name, role, disabled, merged_into_id FROM users "
            "ORDER BY created_at, id").fetchall()]
        if users:
            owners = [u for u in users
                      if u["id"] != "00000000-0000-0000-0000-0000000000a1"
                      and u["role"] == "owner"
                      and not int(u["disabled"] or 0)
                      and u["merged_into_id"] is None]
            if not owners:
                problems.append("identity:no_active_owner")
        merged = {u["id"]: u["merged_into_id"] for u in users
                  if u["merged_into_id"]}
        for uid, target in merged.items():
            if uid == target:
                problems.append(f"identity:merge_self:{uid}")
                continue
            seen = {uid}
            cur = target
            while cur:
                if cur in seen:
                    problems.append(f"identity:merge_cycle:{uid}")
                    break
                seen.add(cur)
                nxt = merged.get(cur)
                if nxt is None:
                    if cur not in {u["id"] for u in users}:
                        problems.append(f"identity:merge_missing:{uid}")
                    break
                cur = nxt
        if "user_groups" in tables:
            names: dict[str, str] = {}
            for row in conn.execute("SELECT id, name FROM user_groups"):
                key = (row["name"] or "").casefold()
                if key in names:
                    problems.append("identity:group_name_duplicate")
                names[key] = row["id"]
    problems.extend(_missing_or_extra_fks(
        conn, tables, version=max(version, 5)))
    if problems:
        raise ValueError(
            "migration did not produce a complete identity schema: "
            + ", ".join(problems[:8]))


def _strip_legacy_framework_journal(conn: sqlite3.Connection) -> None:
    """Retire journal operations that referenced dropped framework_cells.

    Migration cannot replay per-matrix cell snapshots against the shared
    summary library; remove those operations (and entries with no remaining
    operations) so Undo/Redo stays safe.  The live summary copies are already
    in framework_summaries and remain normal database state.
    """
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    if "command_journal" not in tables:
        return

    def clean(node: Any) -> Any:
        if isinstance(node, dict):
            if node.get("table") == "framework_cells":
                return None
            if "ops" in node and isinstance(node.get("ops"), list):
                ops = []
                for sub in node["ops"]:
                    cleaned = clean(sub)
                    if cleaned is None:
                        continue
                    if isinstance(cleaned, dict) and not cleaned.get("ops") \
                            and "op" not in cleaned and "rows" not in cleaned:
                        continue
                    ops.append(cleaned)
                out = dict(node)
                out["ops"] = ops
                return out
            return {k: clean(v) if k in ("forward", "inverse") else v
                    for k, v in node.items()}
        if isinstance(node, list):
            return [clean(v) for v in node]
        return node

    for row in conn.execute(
            "SELECT id, forward, inverse FROM command_journal").fetchall():
        try:
            forward = clean(json.loads(row["forward"] or "{}"))
            inverse = clean(json.loads(row["inverse"] or "{}"))
        except (TypeError, ValueError):
            continue
        f_ops = forward.get("ops") if isinstance(forward, dict) else None
        i_ops = inverse.get("ops") if isinstance(inverse, dict) else None

        def _empty_spec(spec: Any) -> bool:
            if spec is None:
                return True
            if not isinstance(spec, dict):
                return False
            if "op" in spec or "table" in spec:
                return False
            ops = spec.get("ops")
            return isinstance(ops, list) and not ops

        if _empty_spec(forward) and _empty_spec(inverse):
            conn.execute("DELETE FROM command_journal WHERE id = ?",
                         (row["id"],))
            continue
        conn.execute(
            "UPDATE command_journal SET forward = ?, inverse = ? WHERE id = ?",
            (json.dumps(forward, ensure_ascii=False, sort_keys=True),
             json.dumps(inverse, ensure_ascii=False, sort_keys=True),
             row["id"]))


def _validate_framework_schema(conn: sqlite3.Connection, *,
                               version: int = SCHEMA_VERSION) -> None:
    """Validate v5 framework summary library structure/invariants."""
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    problems: list[str] = []
    if "framework_cells" in tables:
        problems.append("table:framework_cells must not exist in schema v5")
    for table in ("framework_summaries", "framework_summary_links"):
        if table not in tables:
            problems.append(f"table:{table}")
            continue
        cols = {r[1] for r in conn.execute(
            f"PRAGMA table_info('{table}')").fetchall()}
        for col in sorted(_REQUIRED_COLUMNS[table] - cols):
            problems.append(f"{table}.{col}")
    if "framework_matrices" in tables:
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info('framework_matrices')").fetchall()}
        if "config_revision" not in cols:
            problems.append("framework_matrices.config_revision")
    if "framework_summaries" in tables:
        for row in conn.execute(
                "SELECT row_item_id, col_item_id, summary, char_count "
                "FROM framework_summaries"):
            if int(row["char_count"] or 0) != len(row["summary"] or ""):
                problems.append(
                    f"framework_char_count_mismatch:"
                    f"{row['row_item_id']}|{row['col_item_id']}")
    problems.extend(_missing_or_extra_fks(
        conn, tables, version=max(version, 5)))
    if problems:
        raise ValueError(
            "migration did not produce a complete framework schema: "
            + ", ".join(problems[:8]))


def _backfill_dataset_history(conn: sqlite3.Connection,
                              preexisting_tables: set[str] | None = None) -> None:
    """Backfill archive/provenance tables for upgraded dataset-enabled v5."""
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    # Rebuild the immediately preceding 3-column row-attributes schema.
    if "dataset_row_attributes" in tables:
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info('dataset_row_attributes')").fetchall()}
        if "value_id" not in cols:
            old_rows = [tuple(r) for r in conn.execute(
                "SELECT dataset_id, row_index, attribute_id "
                "FROM dataset_row_attributes").fetchall()]
            conn.execute("DROP TABLE dataset_row_attributes")
            conn.execute(
                """CREATE TABLE dataset_row_attributes (
                    dataset_id TEXT NOT NULL, row_index INTEGER NOT NULL,
                    attribute_id TEXT NOT NULL, value_id TEXT NOT NULL,
                    PRIMARY KEY (dataset_id, row_index, attribute_id, value_id))""")
            for ds_id, row_idx, attr_id in old_rows:
                conn.execute(
                    "INSERT OR IGNORE INTO dataset_row_attributes("
                    "dataset_id, row_index, attribute_id, value_id) "
                    "VALUES (?,?,?,'')", (ds_id, row_idx, attr_id))
    if "dataset_row_history" not in tables \
            and "dataset_column_history" not in tables:
        return
    row_archive: dict[tuple[str, int], dict[str, Any]] = {}
    col_archive: dict[tuple[str, str], dict[str, Any]] = {}
    survey_writes: list[tuple[set[str], str, str, str]] = []
    survey_dataset_ids: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            table = node.get("table")
            if table == "dataset_rows":
                for row in node.get("rows") or []:
                    if isinstance(row, dict) and row.get("dataset_id") is not None \
                            and row.get("row_index") is not None:
                        key = (str(row["dataset_id"]), int(row["row_index"]))
                        prev = row_archive.get(key, {})
                        merged = {**prev, **row}
                        for fld in ("identifier", "case_id", "source_id"):
                            if not merged.get(fld) and prev.get(fld):
                                merged[fld] = prev[fld]
                        row_archive[key] = merged
            elif table == "dataset_columns":
                for row in node.get("rows") or []:
                    if isinstance(row, dict) and row.get("attribute_id") \
                            and row.get("dataset_id") is not None:
                        key = (str(row["dataset_id"]), str(row["attribute_id"]))
                        prev = col_archive.get(key, {})
                        merged = {**prev, **row}
                        if not merged.get("source_id") and prev.get("source_id"):
                            merged["source_id"] = prev["source_id"]
                        col_archive[key] = merged
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    def collect_nodes(node: Any, table: str, out: list[dict[str, Any]]) -> None:
        if isinstance(node, dict):
            if node.get("table") == table:
                for row in node.get("rows") or []:
                    if isinstance(row, dict):
                        out.append(row)
                if isinstance(node.get("values"), dict):
                    out.append(node["values"])
            for value in node.values():
                collect_nodes(value, table, out)
        elif isinstance(node, list):
            for value in node:
                collect_nodes(value, table, out)

    if "command_journal" in tables:
        try:
            jrows = conn.execute(
                "SELECT command_type, forward, inverse FROM command_journal"
            ).fetchall()
        except sqlite3.DatabaseError:
            jrows = []
        for jr in jrows:
            is_survey = str(jr[0]) == "survey.import"
            ds_in_entry: set[str] = set()
            if is_survey:
                ds_rows: list[dict[str, Any]] = []
                try:
                    fwd_obj = json.loads(jr[1] or "{}")
                except (TypeError, ValueError):
                    fwd_obj = {}
                collect_nodes(fwd_obj, "datasets", ds_rows)
                ds_in_entry = {str(r.get("source_id"))
                               for r in ds_rows if r.get("source_id")}
                survey_dataset_ids |= ds_in_entry
                av_rows: list[dict[str, Any]] = []
                collect_nodes(fwd_obj, "attribute_values", av_rows)
                for row in av_rows:
                    if row.get("id") and row.get("attribute_id") \
                            and row.get("item_id"):
                        survey_writes.append((
                            set(ds_in_entry), str(row["item_id"]),
                            str(row["attribute_id"]), str(row["id"])))
            for raw in (jr[1], jr[2]):
                try:
                    walk(json.loads(raw or "{}"))
                except (TypeError, ValueError):
                    continue
    now = utcnow()
    for (ds_id, r_idx), row in row_archive.items():
        conn.execute(
            "INSERT INTO dataset_row_history(dataset_id, row_index, "
            "identifier, case_id, source_id, archived_at) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(dataset_id, row_index) DO UPDATE SET "
            "identifier = CASE WHEN excluded.identifier != '' THEN "
            "excluded.identifier ELSE dataset_row_history.identifier END, "
            "case_id = COALESCE(excluded.case_id, dataset_row_history.case_id), "
            "source_id = COALESCE(excluded.source_id, "
            "dataset_row_history.source_id), archived_at = excluded.archived_at",
            (ds_id, r_idx, str(row.get("identifier") or ""),
             row.get("case_id"), row.get("source_id"), now))
    for (ds_id, attr_id), col in col_archive.items():
        conn.execute(
            "INSERT INTO dataset_column_history(dataset_id, attribute_id, "
            "source_id, archived_at) VALUES (?,?,?,?) "
            "ON CONFLICT(dataset_id, attribute_id) DO UPDATE SET "
            "source_id = COALESCE(excluded.source_id, "
            "dataset_column_history.source_id), archived_at = excluded.archived_at",
            (ds_id, attr_id, col.get("source_id"), now))
    # Reconstruct inferred-option provenance per attribute. Applied journal
    # operations are authoritative for attributes they touched (correct across
    # undo/redo and explicit revocations); attributes absent from the journal
    # fall back to chronological event/undo-snapshot replay.
    attr_ids = {str(r[0]) for r in conn.execute(
        "SELECT id FROM attributes").fetchall()} \
        if "attributes" in tables else set()
    journal_state: dict[str, dict[str, str]] = {}
    journal_seen_attrs: set[str] = set()
    event_state: dict[str, dict[str, str]] = {}
    legacy_undo_seen = False

    def mark_seen(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("table") in ("dataset_inferred_options",
                                     "attribute_options"):
                for row in node.get("rows") or []:
                    if isinstance(row, dict) and row.get("attribute_id"):
                        journal_seen_attrs.add(str(row["attribute_id"]))
                vals = node.get("values")
                if isinstance(vals, dict) and vals.get("attribute_id"):
                    journal_seen_attrs.add(str(vals["attribute_id"]))
                where = node.get("where")
                if isinstance(where, dict):
                    aid = where.get("attribute_id")
                    if isinstance(aid, str):
                        journal_seen_attrs.add(aid)
                    elif isinstance(aid, list):
                        journal_seen_attrs.update(
                            str(x) for x in aid if isinstance(x, str))
            for value in node.values():
                mark_seen(value)
        elif isinstance(node, list):
            for value in node:
                mark_seen(value)

    def apply_inferred_op(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("table") == "dataset_inferred_options":
                op = node.get("op")
                if op in ("insert_rows", "replace_rows", "restore_rows"):
                    for row in node.get("rows") or []:
                        if isinstance(row, dict) and row.get("attribute_id") \
                                and row.get("label"):
                            label = str(row["label"])
                            if label and label != "[redacted]":
                                journal_state.setdefault(
                                    str(row["attribute_id"]), {})[
                                    label.casefold()] = label
                elif op == "delete_rows":
                    where = node.get("where") or {}
                    if isinstance(where, dict) and where.get("attribute_id"):
                        aid = str(where["attribute_id"])
                        raw_labels = where.get("label")
                        labels = ([raw_labels] if isinstance(raw_labels, str)
                                  else list(raw_labels or []))
                        bucket = journal_state.get(aid, {})
                        for lab in labels:
                            bucket.pop(str(lab).casefold(), None)
            for value in node.values():
                apply_inferred_op(value)
        elif isinstance(node, list):
            for value in node:
                apply_inferred_op(value)

    if "command_journal" in tables:
        try:
            jrows = conn.execute(
                "SELECT status, forward FROM command_journal ORDER BY seq"
            ).fetchall()
        except sqlite3.DatabaseError:
            jrows = []
        for jr in jrows:
            try:
                fwd = json.loads(jr[1] or "{}")
            except (TypeError, ValueError):
                continue
            mark_seen(fwd)
            if str(jr[0]) == "applied":
                apply_inferred_op(fwd)

    if "event_log" in tables:
        try:
            events = conn.execute(
                "SELECT id, seq, event_type, detail FROM event_log "
                "WHERE event_type IN ('attribute_options.created', 'undo', "
                "'redo') ORDER BY seq"
            ).fetchall()
        except sqlite3.DatabaseError:
            events = []
        option_before: dict[str, dict[str, dict[str, str]]] = {}
        option_detail: dict[str, dict[str, Any]] = {}
        option_seq: dict[str, int] = {}
        option_stack: list[str] = []
        undone_option_stack: list[str] = []
        group_option_events: dict[str, list[str]] = {}

        def clone_state() -> dict[str, dict[str, str]]:
            return {aid: dict(bucket) for aid, bucket in event_state.items()}

        def apply_created_event(detail: dict[str, Any]) -> bool:
            aid = detail.get("attribute_id")
            inferred = detail.get("inferred")
            if not isinstance(aid, str) or not isinstance(inferred, bool):
                return False
            if inferred:
                raw = detail.get("labels")
                labels = raw if isinstance(raw, list) else detail.get("choices")
            else:
                raw = detail.get("choices")
                labels = raw if isinstance(raw, list) else detail.get("labels")
            if not isinstance(labels, list):
                return False
            clean = [str(x) for x in labels
                     if isinstance(x, str) and x and x != "[redacted]"]
            bucket = event_state.setdefault(aid, {})
            if inferred:
                for label in clean:
                    bucket[label.casefold()] = label
            else:
                for label in clean:
                    bucket.pop(label.casefold(), None)
            return True

        for ev in events:
            eid, seq, etype, raw_detail = (
                str(ev[0] or ""), int(ev[1] or 0), str(ev[2]),
                ev[3])
            try:
                detail = json.loads(raw_detail or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(detail, dict):
                continue
            if etype in ("undo", "redo"):
                if "option_provenance" not in detail:
                    ids = detail.get("option_event_ids")
                    if not isinstance(ids, list):
                        # Older histories without explicit event ids: find the
                        # command's option events via command_group_id on the
                        # original (last child) event.
                        orig_id = detail.get("original_event_id")
                        derived: list[str] | None = None
                        if isinstance(orig_id, str) and orig_id:
                            try:
                                orow = conn.execute(
                                    "SELECT seq, detail FROM event_log "
                                    "WHERE id = ?", (orig_id,)).fetchone()
                            except sqlite3.DatabaseError:
                                orow = None
                            if orow is not None:
                                try:
                                    odet = json.loads(orow[1] or "{}")
                                except (TypeError, ValueError):
                                    odet = {}
                                gid = odet.get("command_group_id") \
                                    if isinstance(odet, dict) else None
                                if isinstance(gid, str) and gid:
                                    derived = list(
                                        group_option_events.get(gid, []))
                                else:
                                    # Genuine pre-grouping histories: survey
                                    # import option events lie after the
                                    # previous dataset.imported boundary and
                                    # at/before this command's original event.
                                    orig_seq = int(orow[0] or 0)
                                    try:
                                        prow = conn.execute(
                                            "SELECT MAX(seq) FROM event_log "
                                            "WHERE event_type = "
                                            "'dataset.imported' AND seq < ?",
                                            (orig_seq,)).fetchone()
                                    except sqlite3.DatabaseError:
                                        prow = None
                                    prev_seq = int(prow[0] or 0) \
                                        if prow is not None else 0
                                    derived = sorted(
                                        (eid for eid, eseq
                                         in option_seq.items()
                                         if prev_seq < eseq <= orig_seq),
                                        key=lambda e: option_seq[e])
                        if derived is not None:
                            ids = derived
                    if isinstance(ids, list):
                        if etype == "undo":
                            relevant = [str(e) for e in ids
                                        if str(e) in option_before
                                        and str(e) in option_stack]
                            if relevant:
                                earliest = min(relevant,
                                               key=lambda e: option_seq[e])
                                event_state = {
                                    aid: dict(bucket) for aid, bucket
                                    in option_before[earliest].items()}
                                option_stack = [e for e in option_stack
                                                if e not in relevant]
                                undone_option_stack.extend(relevant)
                        else:
                            relevant = sorted(
                                (str(e) for e in ids
                                 if str(e) in undone_option_stack),
                                key=lambda e: option_seq.get(e, 0))
                            for reid in relevant:
                                before_state = clone_state()
                                if apply_created_event(
                                        option_detail[reid]):
                                    option_before[reid] = before_state
                                    option_stack.append(reid)
                                if reid in undone_option_stack:
                                    undone_option_stack.remove(reid)
                        continue
                    cmd_type = str(detail.get("command_type") or "")
                    if cmd_type == "survey.import":
                        if etype == "undo" and option_stack:
                            last_id = option_stack.pop()
                            undone_option_stack.append(last_id)
                            event_state = {
                                aid: dict(bucket) for aid, bucket
                                in option_before[last_id].items()}
                        elif etype == "redo" and undone_option_stack:
                            redo_id = undone_option_stack.pop()
                            before_state = clone_state()
                            if apply_created_event(option_detail[redo_id]):
                                option_before[redo_id] = before_state
                                option_stack.append(redo_id)
                        else:
                            legacy_undo_seen = True
                    continue
                prov = detail.get("option_provenance")
                if isinstance(prov, dict):
                    event_state.clear()
                    for aid, labels in prov.items():
                        if not isinstance(aid, str) or not isinstance(labels, list):
                            continue
                        bucket = event_state.setdefault(aid, {})
                        for label in labels:
                            if isinstance(label, str) and label \
                                    and label != "[redacted]":
                                bucket[label.casefold()] = label
                    option_stack.clear()
                    undone_option_stack.clear()
                continue
            if etype == "attribute_options.created":
                before_state = clone_state()
                if apply_created_event(detail):
                    option_before[eid] = before_state
                    option_detail[eid] = detail
                    option_seq[eid] = seq
                    option_stack.append(eid)
                    gid = detail.get("command_group_id")
                    if isinstance(gid, str) and gid:
                        group_option_events.setdefault(gid, []).append(eid)

    # Event replay is chronological and includes undo snapshots, so it is
    # primary; journal ops fill attributes with no event provenance.
    inferred_state: dict[str, dict[str, str]] = {
        aid: dict(bucket) for aid, bucket in event_state.items()}
    for aid, bucket in journal_state.items():
        if aid not in inferred_state:
            inferred_state[aid] = dict(bucket)
    if legacy_undo_seen:
        # Undo/redo events from older builds lack snapshots; trust applied
        # journal operations for every attribute they touched.
        for aid in journal_seen_attrs:
            inferred_state[aid] = dict(journal_state.get(aid, {}))
    if "dataset_inferred_options" in tables and inferred_state:
        for aid, labels in inferred_state.items():
            if aid not in attr_ids:
                continue
            for label in sorted(labels.values()):
                conn.execute(
                    "INSERT OR IGNORE INTO dataset_inferred_options("
                    "attribute_id, label, created_at) VALUES (?,?,?)",
                    (aid, label, now))
    # Reconstruct per-row written-attribute provenance from survey.import
    # journal snapshots; only datasets with provenance evidence are tracked.
    case_to_keys: dict[str, set[tuple[str, int]]] = {}

    def add_case_key(case_id: Any, key: tuple[str, int]) -> None:
        if isinstance(case_id, str) and case_id:
            case_to_keys.setdefault(case_id, set()).add(key)

    for key, row in row_archive.items():
        add_case_key(row.get("case_id"), key)
    if "dataset_rows" in tables:
        for row in conn.execute(
                "SELECT dataset_id, row_index, case_id FROM dataset_rows"):
            add_case_key(row[2], (str(row[0]), int(row[1])))
    if "dataset_row_history" in tables:
        for row in conn.execute(
                "SELECT dataset_id, row_index, case_id FROM dataset_row_history"):
            add_case_key(row[2], (str(row[0]), int(row[1])))
    tracked: set[str] = set()
    pre = preexisting_tables or set()
    row_attrs_preexisting = "dataset_row_attributes" in pre
    if "dataset_row_attributes" in tables:
        try:
            tracked |= {str(r[0]) for r in conn.execute(
                "SELECT DISTINCT dataset_id FROM dataset_row_attributes").fetchall()}
        except sqlite3.DatabaseError:
            pass
    existing_tracked: set[str] = set()
    if "dataset_value_tracking" in tables:
        existing_tracked = {str(r[0]) for r in conn.execute(
            "SELECT dataset_id FROM dataset_value_tracking").fetchall()}
    untracked_known: set[str] = set()
    if "meta" in tables:
        try:
            meta_row = conn.execute(
                "SELECT value FROM meta WHERE key = 'schema.v5.untracked_datasets'"
            ).fetchone()
            if meta_row and meta_row[0]:
                parsed_untracked = json.loads(meta_row[0])
                if isinstance(parsed_untracked, list):
                    untracked_known = {str(x) for x in parsed_untracked
                                       if isinstance(x, str)}
        except (TypeError, ValueError, sqlite3.DatabaseError):
            untracked_known = set()
    if row_attrs_preexisting:
        # Existing tracking markers are valid (including zero-write surveys)
        # when the row-attributes table survived. Recover zero-write dataset
        # anchors from immutable dataset.imported events, unless a prior
        # migration explicitly cleared their stale tracking.
        tracked |= existing_tracked
        if "event_log" in tables:
            try:
                recovered = {str(r[0]) for r in conn.execute(
                    "SELECT DISTINCT item_id FROM event_log WHERE "
                    "event_type = 'dataset.imported' AND item_id IS NOT NULL"
                ).fetchall()}
                tracked |= (recovered - untracked_known)
            except sqlite3.DatabaseError:
                pass
    tracked |= survey_dataset_ids
    if "dataset_row_attributes" in tables:
        for ds_ids, item_id, attr_id, value_id in survey_writes:
            for key in sorted(case_to_keys.get(item_id, set())):
                if ds_ids and key[0] not in ds_ids:
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO dataset_row_attributes("
                    "dataset_id, row_index, attribute_id, value_id) "
                    "VALUES (?,?,?,?)", (key[0], key[1], attr_id, value_id))
                tracked.add(key[0])
    if "dataset_value_tracking" in tables:
        if not row_attrs_preexisting:
            stale = existing_tracked - tracked
            # Also remember dataset anchors recovered only from events so a
            # later migration (with row_attributes present) does not trust
            # them without row-level provenance.
            try:
                event_anchors = {str(r[0]) for r in conn.execute(
                    "SELECT DISTINCT item_id FROM event_log WHERE "
                    "event_type = 'dataset.imported' AND item_id IS NOT NULL"
                ).fetchall()} if "event_log" in tables else set()
            except sqlite3.DatabaseError:
                event_anchors = set()
            stale |= (event_anchors - tracked)
            untracked_known |= stale
            for ds_id in sorted(stale):
                conn.execute(
                    "DELETE FROM dataset_value_tracking WHERE dataset_id = ?",
                    (ds_id,))
            if "meta" in tables and untracked_known:
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES "
                    "('schema.v5.untracked_datasets', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (json.dumps(sorted(untracked_known)),))
        for ds_id in sorted(tracked):
            conn.execute(
                "INSERT OR IGNORE INTO dataset_value_tracking("
                "dataset_id, tracked_at) VALUES (?,?)", (ds_id, now))


def _migrate_4_to_5(conn: sqlite3.Connection) -> None:
    """v4 -> v5: case links, options, consent, identity and codebook slices."""
    pre_tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    pre_attr_cols = ({r[1] for r in conn.execute(
        "PRAGMA table_info('attribute_values')").fetchall()}
        if "attribute_values" in pre_tables else set())
    legacy_options_missing = (
        "attribute_options" not in pre_tables
        or "option_id" not in pre_attr_cols)
    for stmt in _V5_DDL:
        conn.execute(stmt)
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    # CBOOK-12 performance indexes: only when their (base) tables exist so
    # incomplete legacy files still fail validation cleanly instead of
    # raising an OperationalError mid-migration.
    for _pname in _V5_PERF_INDEXES:
        _ptable, _pcols, _puniq = _V5_INDEX_SPECS[_pname]
        if _ptable in tables:
            conn.execute(
                f"CREATE {'UNIQUE ' if _puniq else ''}INDEX IF NOT EXISTS "
                f"{_pname} ON {_ptable}({', '.join(_pcols)})")
    if "meta" in tables:
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) "
            "VALUES ('schema.v5.datasets', '1')")
    _backfill_dataset_history(conn, pre_tables)
    if "sources" in tables:
        scols = {r[1] for r in conn.execute(
            "PRAGMA table_info('sources')").fetchall()}
        for col, ddl in (
                ("sha256", "TEXT"),
                ("origin", "TEXT NOT NULL DEFAULT 'local' CHECK (origin IN "
                 "('local','pasted','url','email','qdpx','legacy',"
                 "'survey_response','survey_question'))"),
                ("import_batch_id", "TEXT"),
                ("blob_sha256", "TEXT REFERENCES source_blobs(sha256) "
                 "ON DELETE RESTRICT")):
            if col not in scols:
                conn.execute(f"ALTER TABLE sources ADD COLUMN {col} {ddl}")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sources_sha256 ON sources(sha256)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sources_origin ON sources(origin)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sources_batch "
            "ON sources(import_batch_id)")
        rows = [dict(r) for r in conn.execute(
            "SELECT item_id, plain_text, content, metadata, sha256, origin, "
            "blob_sha256 FROM sources").fetchall()]
        for row in rows:
            data = row["content"]
            digest = row["sha256"]
            if data is not None:
                data = bytes(data)
                computed = hashlib.sha256(data).hexdigest()
                if not digest:
                    digest = computed
                if not row["blob_sha256"]:
                    conn.execute(
                        "INSERT OR IGNORE INTO source_blobs(sha256, data, "
                        "size_bytes, created_at) VALUES (?,?,?,?)",
                        (computed, data, len(data), utcnow()))
                    conn.execute(
                        "UPDATE sources SET blob_sha256 = ?, content = NULL, "
                        "sha256 = ? WHERE item_id = ?",
                        (computed, digest or computed, row["item_id"]))
                    row["blob_sha256"] = computed
                    row["content"] = None
            if not digest and row["blob_sha256"] is None:
                try:
                    meta = json.loads(row["metadata"] or "{}")
                except (TypeError, ValueError):
                    meta = {}
                if meta.get("origin") in ("external", "url"):
                    continue
                text = unicodedata.normalize("NFC", row["plain_text"] or "")
                digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
                try:
                    origin = row["origin"] or "local"
                except KeyError:
                    origin = "local"
                conn.execute(
                    "UPDATE sources SET sha256 = ? WHERE item_id = ?",
                    (digest, row["item_id"]))
            try:
                meta = json.loads(row["metadata"] or "{}")
            except (TypeError, ValueError):
                meta = {}
            if isinstance(meta, dict) and digest and not meta.get("sha256"):
                meta["sha256"] = digest
                conn.execute(
                    "UPDATE sources SET metadata = ? WHERE item_id = ?",
                    (json.dumps(meta, ensure_ascii=False), row["item_id"]))
    if "users" in tables:
        ucols = {r[1] for r in conn.execute(
            "PRAGMA table_info('users')").fetchall()}
        for col, ddl in (
                ("role", "TEXT NOT NULL DEFAULT 'editor' CHECK (role IN ('owner','editor','viewer'))"),
                ("locale", "TEXT NOT NULL DEFAULT ''"),
                ("disabled", "INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0, 1))"),
                ("merged_into_id", "TEXT REFERENCES users(id) ON DELETE SET NULL")):
            if col not in ucols:
                conn.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_users_identity "
            "ON users(name COLLATE NOCASE, initials COLLATE NOCASE)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_users_merged "
            "ON users(merged_into_id)")
        rows = [dict(r) for r in conn.execute(
            "SELECT id, name, initials, role, disabled, merged_into_id "
            "FROM users ORDER BY created_at, id").fetchall()]
        if any(r["id"] == "00000000-0000-0000-0000-0000000000a1"
               for r in rows):
            raise ValueError(
                "users table contains the reserved AI coder profile id; "
                "remove or remap that legacy profile before migrating")
        if not rows:
            conn.execute(
                "INSERT INTO users(id, name, initials, color_argb, role, "
                "locale, disabled, created_at) VALUES (?, 'Default User', "
                "'DU', ?, 'owner', '', 0, ?)",
                ("00000000-0000-0000-0000-000000000001",
                 0xFF4472C4, utcnow()))
            rows = [dict(r) for r in conn.execute(
                "SELECT id, name, initials, role, disabled, merged_into_id "
                "FROM users ORDER BY created_at, id").fetchall()]
        owners = [u for u in rows if u["role"] == "owner"
                  and not int(u["disabled"] or 0)
                  and u["merged_into_id"] is None]
        if rows and not owners:
            conn.execute("UPDATE users SET role = 'owner' WHERE id = ?",
                         (rows[0]["id"],))
            rows[0]["role"] = "owner"
            owners = [rows[0]]
        if rows:
            owner_id = owners[0]["id"] if owners else rows[0]["id"]
            proj_row = conn.execute(
                "SELECT id, settings FROM project LIMIT 1").fetchone()
            if proj_row is not None:
                raw_settings = proj_row["settings"]
                if not isinstance(raw_settings, str) or not raw_settings.strip():
                    raise ValueError(
                        "project settings are malformed JSON; refusing to "
                        "overwrite them during v5 migration")
                try:
                    settings = json.loads(raw_settings)
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        "project settings are malformed JSON; refusing to "
                        "overwrite them during v5 migration") from exc
                if not isinstance(settings, dict):
                    raise ValueError(
                        "project settings must be a JSON object; refusing to "
                        "overwrite them during v5 migration")
                identity = settings.get("identity")
                if not isinstance(identity, dict):
                    identity = {}
                identity.setdefault("active_user_id", owner_id)
                identity.setdefault("owner_user_id", owner_id)
                identity.setdefault("prompt_on_launch", False)
                sole_seed = (len(rows) == 1
                             and rows[0]["id"] == "00000000-0000-0000-0000-000000000001"
                             and rows[0]["name"] == "Default User")
                identity.setdefault("configured", not sole_seed)
                onboard = identity.get("onboarding")
                if not isinstance(onboard, dict):
                    identity["onboarding"] = {"tour_version": 0,
                                              "dismissed": False}
                else:
                    onboard.setdefault("tour_version", 0)
                    onboard.setdefault("dismissed", False)
                    identity["onboarding"] = onboard
                settings["identity"] = identity
                conn.execute(
                    "UPDATE project SET settings = ? WHERE id = ?",
                    (json.dumps(settings, ensure_ascii=False, sort_keys=True),
                     proj_row["id"]))
    if "items" in tables:
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info(items)").fetchall()}
        if "nickname" not in cols:
            conn.execute(
                "ALTER TABLE items ADD COLUMN nickname TEXT NOT NULL DEFAULT ''")
        if "code_role" not in cols:
            conn.execute(
                "ALTER TABLE items ADD COLUMN code_role TEXT NOT NULL DEFAULT "
                "'theme' CHECK (code_role IN ('theme', 'category'))")
    if "coding_references" in tables:
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info(coding_references)").fetchall()}
        if "anchor_state" not in cols:
            conn.execute(
                "ALTER TABLE coding_references ADD COLUMN anchor_state TEXT "
                "NOT NULL DEFAULT 'ok' CHECK (anchor_state IN ('ok', 'review'))")
        if "anchor_note" not in cols:
            conn.execute(
                "ALTER TABLE coding_references ADD COLUMN anchor_note TEXT "
                "NOT NULL DEFAULT ''")
    if "coding_references" in tables:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ref_source_code "
            "ON coding_references(source_id, code_id)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ref_code_source "
            "ON coding_references(code_id, source_id)")
    if "framework_matrices" in tables:
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info(framework_matrices)").fetchall()}
        if "config_revision" not in cols:
            conn.execute(
                "ALTER TABLE framework_matrices ADD COLUMN config_revision "
                "INTEGER NOT NULL DEFAULT 0")
    if "framework_cells" in tables:
        merged = int(conn.execute(
            "SELECT COUNT(*) FROM (SELECT row_item_id, col_item_id "
            "FROM framework_cells GROUP BY row_item_id, col_item_id "
            "HAVING COUNT(*) > 1)").fetchone()[0] or 0)
        conn.execute(
            """INSERT INTO framework_summaries
               (row_item_id, col_item_id, summary, summary_format, char_count,
                revision, updated_at, updated_by, origin, human_edited)
               SELECT row_item_id, col_item_id, summary, 'plain',
                      length(summary), 1, updated_at, updated_by, 'human', 0
               FROM (
                 SELECT fc.*, ROW_NUMBER() OVER (
                     PARTITION BY fc.row_item_id, fc.col_item_id
                     ORDER BY fc.updated_at DESC, fc.matrix_id ASC) AS rn
                 FROM framework_cells fc
                 WHERE fc.summary <> ''
               ) WHERE rn = 1
               ON CONFLICT(row_item_id, col_item_id) DO NOTHING""")
        conn.execute("DROP TABLE framework_cells")
        conn.execute(
            "INSERT INTO meta(key, value) VALUES "
            "('migration.framework_summaries_merged', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(merged),))
        _strip_legacy_framework_journal(conn)
    if "attribute_values" in tables:
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info(attribute_values)").fetchall()}
        if "option_id" not in cols:
            conn.execute(
                "ALTER TABLE attribute_values ADD COLUMN option_id TEXT "
                "REFERENCES attribute_options(id) ON DELETE SET NULL")
    if "attribute_values" in tables:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_attr_values_option "
            "ON attribute_values(option_id)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_attr_values_lookup "
            "ON attribute_values(attribute_id, value_text, item_id)")
    # Backfill ordered option lists for existing select attributes.  The
    # first-seen order is stable by value rowid; no case links are invented.
    now = utcnow()
    if legacy_options_missing and "attributes" in tables \
            and "attribute_values" in tables:
        # Historical journal snapshots can reference select values that are no
        # longer live; include them in the option dictionary so Undo/Redo can
        # restore option identity instead of NULL.
        journal_values: dict[str, list[str]] = {}
        if "command_journal" in tables:
            seen_journal: dict[str, set[str]] = {}

            def _collect_journal_values(node: Any) -> None:
                if isinstance(node, dict):
                    aid = node.get("attribute_id")
                    val = node.get("value_text")
                    if isinstance(aid, str) and isinstance(val, str) \
                            and val.strip():
                        bucket = seen_journal.setdefault(aid, set())
                        if val not in bucket:
                            bucket.add(val)
                            journal_values.setdefault(aid, []).append(val)
                    for value in node.values():
                        _collect_journal_values(value)
                elif isinstance(node, list):
                    for value in node:
                        _collect_journal_values(value)

            for jr in conn.execute(
                    "SELECT forward, inverse FROM command_journal"):
                for raw in (jr["forward"], jr["inverse"]):
                    try:
                        _collect_journal_values(json.loads(raw or "{}"))
                    except (TypeError, ValueError):
                        continue
        attrs = conn.execute(
            "SELECT id, data_type FROM attributes "
            "WHERE data_type IN ('single_select','multi_select') "
            "ORDER BY id").fetchall()
        for attr in attrs:
            aid = attr["id"]
            rows = conn.execute(
                "SELECT value_text, MIN(rowid) AS first_row "
                "FROM attribute_values WHERE attribute_id = ? "
                "AND value_text IS NOT NULL AND TRIM(value_text) != '' "
                "GROUP BY value_text ORDER BY first_row, value_text",
                (aid,)).fetchall()
            labels: list[str] = [row["value_text"] for row in rows]
            seen_labels = set(labels)
            for extra in journal_values.get(aid, []):
                if extra not in seen_labels:
                    seen_labels.add(extra)
                    labels.append(extra)
            for ordinal, label in enumerate(labels):
                existing = conn.execute(
                    "SELECT id FROM attribute_options "
                    "WHERE attribute_id = ? AND label = ?",
                    (aid, label)).fetchone()
                if existing is not None:
                    option_id = existing["id"]
                else:
                    option_id = new_id()
                    conn.execute(
                        "INSERT INTO attribute_options "
                        "(id, attribute_id, label, value_key, ordinal, "
                        "color_argb, option_kind, active, created_at, "
                        "modified_at) VALUES (?,?,?,?,?,?,'value',1,?,?)",
                        (option_id, aid, label, label, ordinal, None,
                         now, now))
                conn.execute(
                    "UPDATE attribute_values SET option_id = ? "
                    "WHERE attribute_id = ? AND value_text = ?",
                    (option_id, aid, label))
    _validate_identity_schema(conn, version=5)
    _validate_framework_schema(conn, version=5)
    _validate_v5_schema(conn, version=5)


def _migrate_3_to_4(conn: sqlite3.Connection) -> None:
    """v3 -> v4: participant consent registry, source links and tombstones."""
    # Early v3 files may predate the partial unique AI link index; add it
    # inside the same transaction before validating the final schema.
    if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' "
            "AND name = 'idx_ref_ai_suggestion'").fetchone() is None:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
        if "coding_references" in tables:
            cols = {r[1] for r in conn.execute(
                "PRAGMA table_info(coding_references)").fetchall()}
            if "ai_suggestion_id" in cols:
                conn.execute(_AI_REF_INDEX_DDL)
    for stmt in _PRIVACY_V4_DDL:
        conn.execute(stmt)
    _validate_privacy_schema(conn, version=4)


def _migrate_2_to_3(conn: sqlite3.Connection) -> None:
    """v2 -> v3: AI runs/suggestions/grounding + coding_references.ai_suggestion_id."""
    for stmt in _AI_V3_DDL:
        conn.execute(stmt)
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    if "coding_references" in tables:
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info(coding_references)").fetchall()}
        if "ai_suggestion_id" not in cols:
            conn.execute(
                "ALTER TABLE coding_references ADD COLUMN ai_suggestion_id TEXT "
                "REFERENCES ai_suggestions(id) ON DELETE SET NULL")
        conn.execute(_AI_REF_INDEX_DDL)
    _validate_ai_schema(conn, version=3)


def _migrate_1_to_2(conn: sqlite3.Connection) -> None:
    """v1 -> v2: hash-chained append-only event_log + command_journal."""
    from .services.audit import GENESIS_HASH, canonical_detail, chain_hash

    cols = {r[1] for r in conn.execute("PRAGMA table_info(event_log)").fetchall()}
    if not cols:
        conn.execute(_EVENT_LOG_V2_DDL)
        cols = {"id", "seq", "occurred_at", "user_id", "event_type", "item_id",
                "detail", "prev_hash", "hash"}
    else:
        for col, ddl in (
            ("seq", "INTEGER NOT NULL DEFAULT 0"),
            ("prev_hash", "TEXT NOT NULL DEFAULT ''"),
            ("hash", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in cols:
                conn.execute(f"ALTER TABLE event_log ADD COLUMN {col} {ddl}")

    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='command_journal'"
    ).fetchone() is None:
        conn.execute(_COMMAND_JOURNAL_DDL)

    # Backfill existing (v1) rows into a consistent chain.  Triggers are
    # created only after this update so the backfill itself is allowed.
    rows = conn.execute(
        "SELECT rowid, id, occurred_at, user_id, event_type, item_id, detail "
        "FROM event_log ORDER BY seq, occurred_at, id"
    ).fetchall()
    prev = GENESIS_HASH
    seq = 0
    for r in rows:
        seq += 1
        detail_text = canonical_detail(r["detail"])
        h = chain_hash(prev, seq, r["occurred_at"], r["user_id"],
                       r["event_type"], r["item_id"], detail_text)
        conn.execute(
            "UPDATE event_log SET seq = ?, detail = ?, prev_hash = ?, hash = ? "
            "WHERE rowid = ?", (seq, detail_text, prev, h, r["rowid"]),
        )
        prev = h

    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_event_log_seq ON event_log(seq)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_event_log_time ON event_log(occurred_at)")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_command_journal_seq ON command_journal(seq)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_command_journal_status "
        "ON command_journal(status, undoing_seq)")
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS event_log_no_update BEFORE UPDATE ON event_log "
        "BEGIN SELECT RAISE(ABORT, 'event_log is append-only'); END")
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS event_log_no_delete BEFORE DELETE ON event_log "
        "BEGIN SELECT RAISE(ABORT, 'event_log is append-only'); END")


def _pre_migration_backup(conn: sqlite3.Connection, path: Path,
                          from_version: int) -> Path:
    """Write a consistent pre-migration backup beside the project file."""
    base = path.with_name(f"{path.name}.v{from_version}.bak")
    candidate = base
    n = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.v{from_version}.{n}.bak")
        n += 1
    out = sqlite3.connect(candidate)
    try:
        conn.backup(out)
        out.commit()
    finally:
        out.close()
    return candidate


def _migrate(conn: sqlite3.Connection, from_version: int) -> None:
    """Upgrade *conn* from ``from_version`` to :data:`SCHEMA_VERSION` atomically."""
    ver = from_version
    if conn.in_transaction:
        conn.commit()
    # Explicit transaction makes SQLite DDL (ALTER/CREATE/DROP) rollbackable.
    conn.execute("BEGIN IMMEDIATE")
    try:
        if ver < 2 <= SCHEMA_VERSION:
            _migrate_1_to_2(conn)
            conn.execute("PRAGMA user_version = 2")
            ver = 2
        if ver < 3 <= SCHEMA_VERSION:
            _migrate_2_to_3(conn)
            conn.execute("PRAGMA user_version = 3")
            ver = 3
        if ver < 4 <= SCHEMA_VERSION:
            _migrate_3_to_4(conn)
            conn.execute("PRAGMA user_version = 4")
            ver = 4
        if ver < 5 <= SCHEMA_VERSION:
            _migrate_4_to_5(conn)
            conn.execute("PRAGMA user_version = 5")
            ver = 5
        for target in sorted(MIGRATIONS):
            if target <= ver:
                continue
            if target > SCHEMA_VERSION:
                break
            for stmt in MIGRATIONS[target]:
                conn.execute(stmt)
            conn.execute(f"PRAGMA user_version = {target}")
            ver = target
        if ver != SCHEMA_VERSION:
            raise ValueError(
                f"no migration path from schema {from_version} to {SCHEMA_VERSION}"
            )
        if SCHEMA_VERSION >= 3:
            # Validate the final structure before publishing the migration;
            # any failure rolls the whole DDL transaction back.
            _validate_ai_schema(conn, version=SCHEMA_VERSION)
        if SCHEMA_VERSION >= 4:
            _validate_privacy_schema(conn, version=SCHEMA_VERSION)
        if SCHEMA_VERSION >= 5:
            _validate_identity_schema(conn, version=SCHEMA_VERSION)
            _validate_framework_schema(conn, version=SCHEMA_VERSION)
            _validate_v5_schema(conn, version=SCHEMA_VERSION)
        report = _validate_connection(conn)
        if not report["ok"]:
            problems: list[str] = []
            if report["missing_tables"]:
                problems.append("missing tables: " + ", ".join(report["missing_tables"]))
            if report["missing_columns"]:
                problems.append("missing columns: " + ", ".join(report["missing_columns"][:8]))
            if report["foreign_key_error"]:
                problems.append("foreign keys: " + report["foreign_key_error"])
            if report["foreign_key_violations"]:
                problems.append("foreign-key violations")
            if report["integrity"] != "ok":
                problems.append("integrity: " + report["integrity"])
            if report["project_records"] != 1:
                problems.append(f"project rows: {report['project_records']}")
            if report["audit_chain"] is not None and not report["audit_chain"].get("ok"):
                problems.append("audit chain invalid")
            if not report["ai_consistency"]["ok"]:
                codes = sorted({e.get("code", "ai error")
                                for e in report["ai_consistency"]["errors"]})
                problems.append("AI consistency: " + ", ".join(codes[:5]))
            if not report["region_consistency"]["ok"]:
                codes = sorted({e.get("code", "region error")
                                for e in report["region_consistency"]["errors"]})
                problems.append("region consistency: " + ", ".join(codes[:5]))
            if not report["privacy_consistency"]["ok"]:
                codes = sorted({e.get("code", "privacy error")
                                for e in report["privacy_consistency"]["errors"]})
                problems.append("privacy consistency: " + ", ".join(codes[:5]))
            if not report["v5_consistency"]["ok"]:
                codes = sorted({e.get("code", "v5 error")
                                for e in report["v5_consistency"]["errors"]})
                problems.append("v5 consistency: " + ", ".join(codes[:5]))
            raise ValueError(
                "migration produced an invalid project: "
                + ("; ".join(problems) or "validation failed"))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _ai_consistency_report(conn: sqlite3.Connection, *,
                           version: int = SCHEMA_VERSION) -> dict[str, Any]:
    """Verify AI suggestion, run, grounding and human-confirmed evidence links."""
    errors: list[dict[str, Any]] = []

    def add(code: str, **ids: Any) -> None:
        errors.append({"code": code, **ids})

    for issue in _ai_index_issues(conn):
        add("invalid_ai_index", detail=issue)
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    for fk in _missing_or_extra_fks(conn, tables, version=version):
        add("missing_foreign_key", detail=fk)
    for row in conn.execute(
        "SELECT r.id FROM coding_references r "
        "LEFT JOIN ai_suggestions s ON s.id = r.ai_suggestion_id "
        "WHERE r.ai_suggestion_id IS NOT NULL AND s.id IS NULL"
    ).fetchall():
        add("orphan_ai_reference", reference_id=row[0])
    for row in conn.execute(
        "SELECT ai_suggestion_id, COUNT(*) FROM coding_references "
        "WHERE ai_suggestion_id IS NOT NULL GROUP BY ai_suggestion_id "
        "HAVING COUNT(*) > 1"
    ).fetchall():
        add("duplicate_ai_reference", suggestion_id=row[0])
    for row in conn.execute(
        "SELECT s.id, s.status FROM ai_suggestions s "
        "LEFT JOIN coding_references r ON r.id = s.coding_reference_id "
        "WHERE s.coding_reference_id IS NOT NULL AND s.status != 'confirmed' "
        "AND (r.id IS NULL OR r.ai_suggestion_id IS NOT s.id)"
    ).fetchall():
        add("suggestion_reference_pointer_mismatch",
            suggestion_id=row[0], status=row[1])
    grounding_counts = {row[0]: int(row[1]) for row in conn.execute(
        "SELECT suggestion_id, COUNT(*) FROM ai_grounding_checks "
        "GROUP BY suggestion_id").fetchall()}
    text_cache: dict[str, str | None] = {}
    cursor = conn.execute(
        """SELECT s.id AS suggestion_id, s.status, s.grounded, s.quote,
                  s.start_x AS s_start, s.length_x AS s_len,
                  s.source_id AS s_source, s.code_id AS s_code,
                  s.source_hash AS s_hash, s.run_id AS s_run,
                  s.coding_reference_id AS s_ref,
                  run.source_id AS run_source, run.source_hash AS run_hash,
                  r.id AS r_id, r.source_id AS r_source, r.code_id AS r_code,
                  r.start_x AS r_start, r.length_x AS r_len,
                  r.ref_type AS r_type, r.region_id AS r_region
           FROM ai_suggestions s
           LEFT JOIN ai_runs run ON run.id = s.run_id
           LEFT JOIN coding_references r ON r.ai_suggestion_id = s.id
           ORDER BY s.id, r.id""")
    def strict_int(value: Any) -> int | None:
        # SQLite numeric affinity may still store floats/text/blobs in INTEGER
        # columns; int() coercion would silently accept 0.5/-0.5/X'30'.
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return int(value)

    for row in cursor:
        sid = row["suggestion_id"]
        if grounding_counts.get(sid, 0) == 0:
            add("missing_grounding_check", suggestion_id=sid)
        if (row["run_source"] != row["s_source"]
                or row["run_hash"] != row["s_hash"]):
            add("ai_run_mismatch", suggestion_id=sid)
        s_start = strict_int(row["s_start"])
        s_len = strict_int(row["s_len"])
        if row["r_id"] is None:
            if (s_start is None or s_len is None
                    or s_start < 0 or s_len < 0):
                add("ai_suggestion_invalid_coordinates", suggestion_id=sid)
                continue
            if row["status"] == "confirmed":
                add("confirmed_without_reference", suggestion_id=sid)
                if not row["grounded"]:
                    add("confirmed_ungrounded", suggestion_id=sid)
            continue
        rid = row["r_id"]
        if row["status"] not in ("confirmed", "disputed"):
            add("ai_reference_status_mismatch",
                suggestion_id=sid, reference_id=rid, status=row["status"])
        if not row["grounded"]:
            add("ai_reference_ungrounded", suggestion_id=sid, reference_id=rid)
        if row["s_ref"] != rid:
            add("ai_reference_link_mismatch", suggestion_id=sid, reference_id=rid)
        if row["r_region"] is not None:
            add("ai_reference_region_bound", suggestion_id=sid, reference_id=rid)
        if row["r_type"] != "coding":
            add("ai_reference_type_mismatch",
                suggestion_id=sid, reference_id=rid, ref_type=row["r_type"])
        r_start = strict_int(row["r_start"])
        r_len = strict_int(row["r_len"])
        if (s_start is None or s_len is None
                or r_start is None or r_len is None):
            add("ai_reference_invalid_coordinates",
                suggestion_id=sid, reference_id=rid)
            continue
        if (row["s_source"] != row["r_source"]
                or row["s_code"] != row["r_code"]
                or s_start != r_start or s_len != r_len):
            add("ai_reference_span_mismatch", suggestion_id=sid, reference_id=rid)
            continue
        if row["s_source"] not in text_cache:
            src_row = conn.execute(
                "SELECT plain_text FROM sources WHERE item_id = ?",
                (row["s_source"],)).fetchone()
            text_cache[row["s_source"]] = (
                src_row[0] if src_row is not None else None)
        text = text_cache[row["s_source"]]
        quote = row["quote"]
        if (not isinstance(text, str) or not isinstance(quote, str)
                or not quote or r_start < 0 or r_len <= 0
                or r_start + r_len > len(text)
                or text[r_start:r_start + r_len] != quote):
            add("ai_reference_quote_mismatch", suggestion_id=sid,
                reference_id=rid)
    return {"ok": not errors, "errors": errors}


def _privacy_consistency_report(conn: sqlite3.Connection) -> dict[str, Any]:
    """Validate consent registry values, source links and immutable tombstones."""
    errors: list[dict[str, Any]] = []

    def add(code: str, **ids: Any) -> None:
        errors.append({"code": code, **ids})

    def valid_ts(value: Any) -> bool:
        if not isinstance(value, str):
            return False
        try:
            parsed = _dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return False
        return parsed.strftime("%Y-%m-%dT%H:%M:%SZ") == value

    tables_now = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    for issue in _privacy_structure_issues(conn, tables_now):
        add("privacy_schema_issue", detail=issue)
    for row in conn.execute("SELECT * FROM consent_records ORDER BY id"):
        cid = row["id"]
        if not isinstance(row["participant_code"], str) \
                or not row["participant_code"].strip():
            add("empty_participant_code", consent_id=cid)
        if row["status"] not in CONSENT_STATUSES:
            add("invalid_consent_status", consent_id=cid,
                status=row["status"])
        try:
            purposes = json.loads(row["purposes"])
        except (TypeError, ValueError):
            purposes = None
        if (not isinstance(purposes, list) or not purposes
                or any(not isinstance(p, str) or p not in CONSENT_PURPOSES
                       for p in purposes)
                or len(set(purposes)) != len(purposes)):
            add("invalid_consent_purposes", consent_id=cid)
        if row["granted_at"] is not None and not valid_ts(row["granted_at"]):
            add("invalid_consent_timestamp", consent_id=cid,
                field="granted_at")
        if row["expires_at"] is not None and not valid_ts(row["expires_at"]):
            add("invalid_consent_timestamp", consent_id=cid,
                field="expires_at")
        if not valid_ts(row["created_at"]) or not valid_ts(row["updated_at"]):
            add("invalid_consent_timestamp", consent_id=cid,
                field="created_at/updated_at")
    for row in conn.execute(
            """SELECT sc.consent_id, sc.source_id, sc.created_at, i.type AS item_type
               FROM source_consents sc LEFT JOIN items i ON i.id = sc.source_id
               ORDER BY sc.consent_id, sc.source_id"""):
        if row["item_type"] != "source":
            add("consent_source_not_source", consent_id=row["consent_id"],
                source_id=row["source_id"], item_type=row["item_type"])
        if not valid_ts(row["created_at"]):
            add("invalid_source_consent_timestamp", consent_id=row["consent_id"],
                source_id=row["source_id"])
    for row in conn.execute(
            "SELECT consent_id, source_id, created_at FROM consent_source_history "
            "ORDER BY consent_id, source_id"):
        if not valid_ts(row["created_at"]):
            add("invalid_consent_history_timestamp",
                consent_id=row["consent_id"], source_id=row["source_id"])
    for row in conn.execute("SELECT * FROM consent_tombstones ORDER BY id"):
        tid = row["id"]
        if isinstance(row["vacuumed"], bool) or row["vacuumed"] not in (0, 1):
            add("invalid_tombstone_vacuumed", tombstone_id=tid)
        if row["purge_scope"] not in TOMBSTONE_SCOPES:
            add("invalid_tombstone_scope", tombstone_id=tid,
                scope=row["purge_scope"])
        try:
            source_ids = json.loads(row["source_ids"])
        except (TypeError, ValueError):
            source_ids = None
        if (not isinstance(source_ids, list)
                or any(not isinstance(s, str) or not s for s in source_ids)):
            add("invalid_tombstone_sources", tombstone_id=tid)
        try:
            counts = json.loads(row["removed_counts"])
        except (TypeError, ValueError):
            counts = None
        if not isinstance(counts, dict):
            add("invalid_tombstone_counts", tombstone_id=tid)
        if not valid_ts(row["purged_at"]) or not valid_ts(row["created_at"]):
            add("invalid_tombstone_timestamp", tombstone_id=tid)
        if not isinstance(row["method"], str) or not row["method"].strip():
            add("invalid_tombstone_method", tombstone_id=tid)
        if not isinstance(row["maintenance_error"], str):
            add("invalid_tombstone_maintenance", tombstone_id=tid)
        elif row["vacuumed"] == 1 and row["maintenance_error"]:
            add("vacuumed_tombstone_with_error", tombstone_id=tid)
    return {"ok": not errors, "errors": errors}


def _v5_consistency_report(conn: sqlite3.Connection) -> dict[str, Any]:
    """Validate cross-table invariants introduced by schema v5."""
    errors: list[dict[str, Any]] = []

    def add(code: str, **ids: Any) -> None:
        errors.append({"code": code, **ids})

    for row in conn.execute(
            """SELECT l.id, l.case_id, l.source_id, ci.type AS case_type,
                      si.type AS source_type
               FROM case_source_links l
               LEFT JOIN items ci ON ci.id = l.case_id
               LEFT JOIN items si ON si.id = l.source_id
               ORDER BY l.id"""):
        if row["case_type"] != "case":
            add("case_source_link_not_case", link_id=row["id"],
                case_id=row["case_id"], item_type=row["case_type"])
        if row["source_type"] not in ("source", "memo"):
            add("case_source_link_not_text", link_id=row["id"],
                source_id=row["source_id"], item_type=row["source_type"])
    for row in conn.execute(
            "SELECT id, link_kind, start_x, length_x, start_y, length_y, "
            "start_z, length_z FROM case_source_links ORDER BY id"):
        kind = row["link_kind"]
        bad = False
        if kind == "span":
            bad = (row["start_x"] is None or row["length_x"] is None
                   or row["start_x"] < 0 or row["length_x"] <= 0
                   or any(row[c] is not None for c in
                          ("start_y", "length_y", "start_z", "length_z")))
        elif kind == "row":
            bad = (row["start_x"] is not None or row["length_x"] is not None
                   or row["start_y"] is None or row["length_y"] is None
                   or row["start_y"] < 0 or row["length_y"] <= 0
                   or ((row["start_z"] is None) != (row["length_z"] is None))
                   or (row["start_z"] is not None
                       and (row["start_z"] < 0 or row["length_z"] <= 0)))
        elif kind == "whole":
            bad = any(row[c] is not None for c in
                      ("start_x", "length_x", "start_y", "length_y",
                       "start_z", "length_z"))
        else:
            bad = True
        if bad:
            add("case_source_link_span_invalid", link_id=row["id"],
                link_kind=kind)
    for row in conn.execute(
            """SELECT v.id, v.attribute_id, v.option_id,
                      o.attribute_id AS option_attribute_id
               FROM attribute_values v
               JOIN attribute_options o ON o.id = v.option_id
               WHERE v.attribute_id != o.attribute_id
               ORDER BY v.id"""):
        add("attribute_option_attr_mismatch", value_id=row["id"],
            attribute_id=row["attribute_id"], option_id=row["option_id"])
    for row in conn.execute(
            """SELECT cc.consent_id, cc.case_id, i.type AS item_type
               FROM consent_cases cc LEFT JOIN items i ON i.id = cc.case_id
               ORDER BY cc.consent_id, cc.case_id"""):
        if row["item_type"] != "case":
            add("consent_case_not_case", consent_id=row["consent_id"],
                case_id=row["case_id"], item_type=row["item_type"])
    # Text span bounds and known dataset row/column bounds.
    text_len_cache: dict[str, int | None] = {}
    bounds_cache: dict[str, dict[str, int | None]] = {}

    def _text_len(sid: str) -> int | None:
        if sid not in text_len_cache:
            row = conn.execute(
                "SELECT plain_text FROM sources WHERE item_id = ?", (sid,)).fetchone()
            text_len_cache[sid] = len(row[0] or "") if row is not None else None
        return text_len_cache[sid]

    def _row_bounds(sid: str) -> dict[str, int | None]:
        if sid in bounds_cache:
            return bounds_cache[sid]
        out: dict[str, int | None] = {"rows": None, "cols": None}
        row = conn.execute(
            "SELECT metadata FROM sources WHERE item_id = ?", (sid,)).fetchone()
        meta = None
        if row is not None:
            try:
                meta = json.loads(row[0] or "{}")
            except (TypeError, ValueError):
                meta = None
        if isinstance(meta, dict):
            for key in ("row_count", "n_rows", "num_rows"):
                val = meta.get(key)
                if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                    out["rows"] = val
                    break
            if out["rows"] is None and isinstance(meta.get("rows"), list):
                out["rows"] = len(meta["rows"])
            for key in ("column_count", "n_cols", "num_cols"):
                val = meta.get(key)
                if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                    out["cols"] = val
                    break
            if out["cols"] is None and isinstance(meta.get("headers"), list):
                out["cols"] = len(meta["headers"])
        bounds_cache[sid] = out
        return out

    for row in conn.execute(
            "SELECT id, source_id, link_kind, start_x, length_x, "
            "start_y, length_y, start_z, length_z FROM case_source_links "
            "ORDER BY id").fetchall():
        kind = row["link_kind"]
        sid = row["source_id"]
        if kind == "span":
            tlen = _text_len(sid)
            if tlen is not None and row["start_x"] is not None \
                    and row["length_x"] is not None \
                    and (row["start_x"] < 0
                         or row["start_x"] + row["length_x"] > tlen):
                add("case_source_link_span_out_of_bounds", link_id=row["id"],
                    source_id=sid, start_x=row["start_x"],
                    length_x=row["length_x"], text_length=tlen)
        elif kind == "row":
            bounds = _row_bounds(sid)
            if bounds["rows"] is not None and row["start_y"] is not None \
                    and row["length_y"] is not None \
                    and (row["start_y"] < 0
                         or row["start_y"] + row["length_y"] > bounds["rows"]):
                add("case_source_link_row_out_of_bounds", link_id=row["id"],
                    source_id=sid, start_y=row["start_y"],
                    length_y=row["length_y"], row_count=bounds["rows"])
            if bounds["cols"] is not None and row["start_z"] is not None \
                    and row["length_z"] is not None \
                    and (row["start_z"] < 0
                         or row["start_z"] + row["length_z"] > bounds["cols"]):
                add("case_source_link_column_out_of_bounds", link_id=row["id"],
                    source_id=sid, start_z=row["start_z"],
                    length_z=row["length_z"], column_count=bounds["cols"])
    # Identity invariants (v5 identity slice).
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    users_tbl = "users" in tables
    if users_tbl:
        try:
            users = [dict(r) for r in conn.execute(
                "SELECT id, role, disabled, merged_into_id FROM users").fetchall()]
        except sqlite3.DatabaseError:
            users = []
        if users:
            owners = [u for u in users
                      if u["id"] != "00000000-0000-0000-0000-0000000000a1"
                      and u["role"] == "owner"
                      and not int(u["disabled"] or 0)
                      and u["merged_into_id"] is None]
            if not owners:
                add("identity_owner_missing")
            merged = {u["id"]: u["merged_into_id"] for u in users
                      if u["merged_into_id"]}
            for uid, target in merged.items():
                if uid == target:
                    add("identity_merge_cycle", user_id=uid)
                    continue
                seen = {uid}
                cur = target
                while cur:
                    if cur in seen:
                        add("identity_merge_cycle", user_id=uid)
                        break
                    seen.add(cur)
                    nxt = merged.get(cur)
                    if nxt is None:
                        if cur not in {u["id"] for u in users}:
                            add("identity_merge_missing", user_id=uid,
                                target=cur)
                        break
                    cur = nxt

    for row in conn.execute(
            "SELECT user_id, slot FROM code_shortcuts ORDER BY user_id, slot"):
        if not isinstance(row["slot"], int) or not (1 <= row["slot"] <= 9):
            add("code_shortcut_slot_invalid", user_id=row["user_id"],
                slot=row["slot"])
    for row in conn.execute(
            """SELECT r.id AS reference_id, r.code_id, c.code_role
               FROM coding_references r JOIN items c ON c.id = r.code_id
               WHERE c.type = 'code' AND c.code_role = 'category'
                 AND r.ai_suggestion_id IS NULL LIMIT 1000"""):
        add("category_direct_reference", reference_id=row["reference_id"],
            code_id=row["code_id"])

    # Journal snapshots may reference blobs by sha256 only (undo/redo for a
    # deleted or not-yet-redone source). A backup missing such a blob must
    # fail validation rather than failing later on redo.
    if "source_blobs" in tables and "command_journal" in tables:
        blob_shas = {r[0] for r in conn.execute(
            "SELECT sha256 FROM source_blobs").fetchall()}
        journal_refs: set[str] = set()

        def _walk_blob_refs(node: Any) -> None:
            if isinstance(node, dict):
                if node.get("table") == "sources":
                    for row in node.get("rows") or []:
                        if isinstance(row, dict) and row.get("blob_sha256"):
                            journal_refs.add(str(row["blob_sha256"]))
                    vals = node.get("values")
                    if isinstance(vals, dict) and vals.get("blob_sha256"):
                        journal_refs.add(str(vals["blob_sha256"]))
                for value in node.values():
                    _walk_blob_refs(value)
            elif isinstance(node, list):
                for value in node:
                    _walk_blob_refs(value)

        for jr in conn.execute(
                "SELECT forward, inverse FROM command_journal").fetchall():
            for raw in (jr["forward"], jr["inverse"]):
                try:
                    _walk_blob_refs(json.loads(raw or "{}"))
                except (TypeError, ValueError):
                    continue
        for missing_sha in sorted(journal_refs - blob_shas):
            add("source_blob_missing", sha256=missing_sha)

    # Structural checks (tables/columns/PK/nullability/CHECK/indexes) are
    # part of self_check/restore validation so a dropped or malformed v5
    # object cannot silently pass health checks.
    for issue in _v5_structure_issues(conn):
        add("v5_schema_issue", detail=issue)
    return {"ok": not errors, "errors": errors}


def _validate_connection(conn: sqlite3.Connection) -> dict[str, Any]:
    """Check that *conn* is a structurally valid qualix project."""
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    try:
        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
            ).fetchall()
        }
    except sqlite3.DatabaseError as exc:
        return {
            "ok": False, "schema_version": version, "integrity": f"error: {exc}",
            "foreign_key_violations": [], "foreign_key_error": None,
            "missing_tables": [], "missing_columns": [],
            "project_records": 0, "audit_chain": None,
            "ai_consistency": {"ok": True, "errors": []},
            "region_consistency": {"ok": True, "errors": []},
            "privacy_consistency": {"ok": True, "errors": []},
            "v5_consistency": {"ok": True, "errors": []},
        }
    if version >= 5:
        required = _V5_TABLES
    elif version >= 4:
        required = _V4_TABLES
    elif version >= 3:
        required = _V3_TABLES
    elif version >= 2:
        required = _V2_TABLES
    else:
        required = _BASE_TABLES
    missing = sorted(required - tables)
    if version < 5 and "framework_cells" in missing \
            and "framework_summaries" in tables:
        # Synthetic downgraded fixtures may already carry the v5 summary
        # library; a real v4 backup has framework_cells instead.
        missing.remove("framework_cells")
    missing_columns: list[str] = []
    for table, expected in _REQUIRED_COLUMNS.items():
        if table not in tables:
            continue
        if table in _AI_TABLES and version < 3:
            continue
        if table in _PRIVACY_TABLES and version < 4:
            continue
        if table in _V5_TABLES_ADDED and version < 5:
            continue
        if table == "command_journal" and version < 2:
            continue
        if table == "event_log" and version < 2:
            expected = {"id", "occurred_at", "user_id", "event_type", "item_id", "detail"}
        if table == "coding_references" and version < 3:
            expected = expected - {"ai_suggestion_id"}
        if table == "attribute_values" and version < 5:
            expected = expected - {"option_id"}
        if table == "users" and version < 5:
            expected = expected - {"role", "locale", "disabled",
                                   "merged_into_id"}
        if table == "items" and version < 5:
            expected = expected - {"nickname", "code_role"}
        if table == "coding_references" and version < 5:
            expected = expected - {"anchor_state", "anchor_note"}
        if table == "framework_matrices" and version < 5:
            expected = expected - {"config_revision"}
        if table == "sources" and version < 5:
            expected = expected - {"sha256", "origin", "import_batch_id",
                                   "blob_sha256"}
        actual = {r[1] for r in conn.execute(f"PRAGMA table_info('{table}')").fetchall()}
        for col in sorted(expected - actual):
            missing_columns.append(f"{table}.{col}")
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    except sqlite3.DatabaseError as exc:
        integrity = f"error: {exc}"
    fk_error: str | None = None
    try:
        fk = [dict(r) for r in conn.execute("PRAGMA foreign_key_check").fetchall()]
    except sqlite3.DatabaseError as exc:
        fk = []
        fk_error = str(exc)
    project_records = 0
    if "project" in tables:
        try:
            project_records = int(
                conn.execute("SELECT COUNT(*) FROM project").fetchone()[0])
        except sqlite3.DatabaseError:
            project_records = 0
    ai_consistency: dict[str, Any] = {"ok": True, "errors": []}
    if version >= 3 and not missing and not missing_columns:
        try:
            ai_consistency = _ai_consistency_report(conn, version=version)
        except sqlite3.DatabaseError as exc:
            ai_consistency = {"ok": False,
                              "errors": [{"code": "ai_check_failed",
                                          "detail": str(exc)}]}
    region_consistency: dict[str, Any] = {"ok": True, "errors": []}
    if version >= 2 and not missing and not missing_columns \
            and "coding_references" in tables and "regions" in tables:
        try:
            bad_regions = conn.execute(
                """SELECT r.id AS reference_id, r.source_id, r.region_id,
                          reg.source_id AS region_source_id, reg.id AS reg_id
                   FROM coding_references r
                   LEFT JOIN regions reg ON reg.id = r.region_id
                   WHERE r.region_id IS NOT NULL
                     AND (reg.id IS NULL OR reg.source_id != r.source_id)
                   ORDER BY r.id""").fetchall()
            if bad_regions:
                region_consistency = {
                    "ok": False,
                    "errors": [
                        {
                            "code": ("region_missing" if r["reg_id"] is None
                                     else "region_source_mismatch"),
                            "reference_id": r["reference_id"],
                            "source_id": r["source_id"],
                            "region_id": r["region_id"],
                            "region_source_id": r["region_source_id"],
                        }
                        for r in bad_regions
                    ],
                }
        except sqlite3.DatabaseError as exc:
            region_consistency = {
                "ok": False,
                "errors": [{"code": "region_check_failed", "detail": str(exc)}],
            }
    privacy_consistency: dict[str, Any] = {"ok": True, "errors": []}
    if version >= 4 and not missing and not missing_columns:
        try:
            privacy_consistency = _privacy_consistency_report(conn)
        except sqlite3.DatabaseError as exc:
            privacy_consistency = {
                "ok": False,
                "errors": [{"code": "privacy_check_failed",
                            "detail": str(exc)}],
            }
    v5_consistency: dict[str, Any] = {"ok": True, "errors": []}
    if version >= 5 and not missing and not missing_columns:
        try:
            v5_consistency = _v5_consistency_report(conn)
        except sqlite3.DatabaseError as exc:
            v5_consistency = {
                "ok": False,
                "errors": [{"code": "v5_check_failed", "detail": str(exc)}],
            }
    audit_chain: dict[str, Any] | None = None
    if version >= 2 and not missing and not missing_columns and "event_log" in tables:
        try:
            rows = conn.execute(
                "SELECT id, seq, occurred_at, user_id, event_type, item_id, detail, "
                "prev_hash, hash FROM event_log ORDER BY seq").fetchall()
            from .services.audit import verify_chain_rows

            audit_chain = verify_chain_rows(rows)
        except sqlite3.DatabaseError as exc:
            audit_chain = {"ok": False, "events": 0,
                           "errors": [{"reason": str(exc)}]}
    ok = (
        integrity == "ok"
        and not fk
        and fk_error is None
        and not missing
        and not missing_columns
        and project_records == 1
        and (audit_chain is None or bool(audit_chain.get("ok")))
        and bool(ai_consistency.get("ok"))
        and bool(region_consistency.get("ok"))
        and bool(privacy_consistency.get("ok"))
        and bool(v5_consistency.get("ok"))
    )
    return {
        "ok": ok,
        "schema_version": version,
        "integrity": integrity,
        "foreign_key_violations": fk,
        "foreign_key_error": fk_error,
        "missing_tables": missing,
        "missing_columns": missing_columns,
        "project_records": project_records,
        "audit_chain": audit_chain,
        "ai_consistency": ai_consistency,
        "region_consistency": region_consistency,
        "privacy_consistency": privacy_consistency,
        "v5_consistency": v5_consistency,
    }

def _active_lock_for_restore(target: Path) -> dict | None:
    info = lock_info(target)
    if not info:
        return None
    try:
        pid = int(info.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    if info.get("host") == __import__("socket").gethostname() and not pid_alive(pid):
        return None
    return info


def _tombstone_ids(conn: sqlite3.Connection) -> set[str]:
    """Tombstone ids in *conn*; raises sqlite3.DatabaseError if unreadable."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' "
        "AND name = 'consent_tombstones'").fetchone()
    if exists is None:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version >= 4:
            raise sqlite3.DatabaseError(
                "consent_tombstones table is missing in a schema v4 project")
        return set()
    return {str(r[0]) for r in conn.execute(
        "SELECT id FROM consent_tombstones").fetchall()}


def _guard_privacy_rollback(target: Path, backup_conn: sqlite3.Connection,
                            allow_privacy_rollback: bool) -> None:
    """Refuse to overwrite newer withdrawal tombstones (fails closed)."""
    if allow_privacy_rollback or not target.exists():
        return
    target_conn: sqlite3.Connection | None = None
    try:
        target_conn = sqlite3.connect(
            target.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
        target_tombs = _tombstone_ids(target_conn)
    except sqlite3.DatabaseError:
        raise PermissionError(
            "cannot verify withdrawal tombstones on the target project; "
            "refusing to restore without allow_privacy_rollback") from None
    finally:
        if target_conn is not None:
            try:
                target_conn.close()
            except Exception:
                pass
    try:
        backup_tombs = _tombstone_ids(backup_conn)
    except sqlite3.DatabaseError:
        raise PermissionError(
            "cannot verify withdrawal tombstones in the backup; "
            "refusing to restore without allow_privacy_rollback") from None
    if target_tombs - backup_tombs:
        raise PermissionError(
            "target project contains consent withdrawal tombstones that "
            "are absent from the backup; restoring would resurrect "
            "withdrawn data (pass allow_privacy_rollback=true to override)")


def restore_backup(backup_path: str | os.PathLike,
                   target_path: str | os.PathLike, *,
                   overwrite: bool = False,
                   allow_privacy_rollback: bool = False) -> Path:
    """Validate *backup_path* and atomically replace *target_path* with it.

    The backup is read through SQLite's backup API (so uncheckpointed WAL pages
    are included) and must pass structural, project-identity, foreign-key and
    audit-chain validation before replacing the target.
    """
    src = Path(backup_path)
    target = Path(target_path)
    if not src.is_file():
        raise FileNotFoundError(f"backup not found: {src}")
    src_conn: sqlite3.Connection | None = None
    upgrade_tmp: Path | None = None
    try:
        try:
            src_conn = sqlite3.connect(
                src.resolve().as_uri() + "?mode=ro", uri=True, timeout=10.0)
            src_conn.row_factory = sqlite3.Row
            report = _validate_connection(src_conn)
        except sqlite3.DatabaseError as exc:
            raise ValueError(f"backup is not a readable SQLite database: {exc}") from exc
        ver = report["schema_version"]
        if ver < 1 or ver > SCHEMA_VERSION:
            raise ValueError(
                "backup schema version "
                f"{ver} is not supported (supported: 1..{SCHEMA_VERSION})")
        if not report["ok"] and ver == SCHEMA_VERSION \
                and (_v5_missing_additive(src_conn)
                     or _v5_missing_performance_indexes(src_conn)):
            # Earlier v5 backups may predate additive v5 slices.  Upgrade a
            # temporary copy before validation; the original backup is never
            # mutated and the privacy rollback guard still runs on the copy.
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, up_name = tempfile.mkstemp(
                prefix=".v5-upgrade.", suffix=".qlx", dir=str(target.parent))
            os.close(fd)
            upgrade_tmp = Path(up_name)
            dst_conn = sqlite3.connect(upgrade_tmp)
            try:
                src_conn.backup(dst_conn)
                dst_conn.commit()
            finally:
                dst_conn.close()
            up_conn = sqlite3.connect(upgrade_tmp)
            up_conn.row_factory = sqlite3.Row
            try:
                _upgrade_partial_v5(up_conn)
            finally:
                up_conn.close()
            src_conn.close()
            src_conn = sqlite3.connect(
                upgrade_tmp.resolve().as_uri() + "?mode=ro", uri=True,
                timeout=10.0)
            src_conn.row_factory = sqlite3.Row
            report = _validate_connection(src_conn)
        if not report["ok"]:
            if report["integrity"] != "ok":
                reason = f"integrity_check={report['integrity']}"
            elif report["missing_tables"]:
                reason = f"missing tables: {', '.join(report['missing_tables'])}"
            elif report["missing_columns"]:
                reason = f"missing columns: {', '.join(report['missing_columns'][:5])}"
            elif report["project_records"] != 1:
                reason = f"project table has {report['project_records']} rows"
            elif report["foreign_key_error"]:
                reason = f"foreign-key check failed: {report['foreign_key_error']}"
            elif report["foreign_key_violations"]:
                reason = "foreign-key violations"
            elif report["ai_consistency"]["errors"]:
                codes = sorted({e.get("code", "ai error")
                                for e in report["ai_consistency"]["errors"]})
                reason = "AI consistency violations: " + ", ".join(codes[:5])
            elif report["region_consistency"]["errors"]:
                codes = sorted({e.get("code", "region error")
                                for e in report["region_consistency"]["errors"]})
                reason = "region consistency violations: " + ", ".join(codes[:5])
            elif report["privacy_consistency"]["errors"]:
                codes = sorted({e.get("code", "privacy error")
                                for e in report["privacy_consistency"]["errors"]})
                reason = "privacy consistency violations: " + ", ".join(codes[:5])
            elif report["v5_consistency"]["errors"]:
                codes = sorted({e.get("code", "v5 error")
                                for e in report["v5_consistency"]["errors"]})
                reason = "v5 consistency violations: " + ", ".join(codes[:5])
            else:
                reason = "audit hash chain is broken"
            raise ValueError(f"backup is not a valid qualix project ({reason})")
        if target.exists() and not overwrite:
            raise FileExistsError(
                f"target project already exists: {target} (pass overwrite=true to replace it)")
        _guard_privacy_rollback(target, src_conn, allow_privacy_rollback)
        active = _active_lock_for_restore(target)
        if active is not None:
            raise PermissionError(
                f"target project is locked by process {active.get('pid', '?')} on "
                f"{active.get('host', '?')}")
        acquire_lock(target)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=target.name + ".", suffix=".restore", dir=str(target.parent))
            os.close(fd)
            tmp = Path(tmp_name)
            try:
                dst_conn = sqlite3.connect(tmp)
                try:
                    src_conn.backup(dst_conn)
                    dst_conn.commit()
                finally:
                    dst_conn.close()
                verify_conn = sqlite3.connect(
                    tmp.resolve().as_uri() + "?mode=ro", uri=True, timeout=10.0)
                verify_conn.row_factory = sqlite3.Row
                try:
                    copy_report = _validate_connection(verify_conn)
                finally:
                    verify_conn.close()
                if not copy_report["ok"]:
                    raise ValueError(
                        "restored backup copy failed validation: "
                        f"integrity={copy_report['integrity']}, "
                        f"missing={copy_report['missing_tables'] + copy_report['missing_columns']}")
                # Re-check under the lock immediately before replacement so a
                # withdrawal completing during restore cannot be reversed.
                _guard_privacy_rollback(target, src_conn, allow_privacy_rollback)
                os.replace(tmp, target)
            except BaseException:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise
            for suffix in ("-wal", "-shm"):
                side = Path(str(target) + suffix)
                if side.exists():
                    try:
                        side.unlink()
                    except OSError:
                        pass
        finally:
            release_lock(target)
    finally:
        if src_conn is not None:
            try:
                src_conn.close()
            except Exception:
                pass
        if upgrade_tmp is not None:
            for suffix in ("", "-wal", "-shm"):
                try:
                    Path(str(upgrade_tmp) + suffix).unlink(missing_ok=True)
                except OSError:
                    pass
    return target


def backup_database(source_path: str | os.PathLike,
                    dest_path: str | os.PathLike) -> Path:
    """Consistent online backup without opening/migrating the source project."""
    from . import fileio
    src = Path(source_path)
    if not src.is_file():
        raise FileNotFoundError(f"project not found: {src}")
    dest = fileio.protect_project_output(src, dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = fileio.temp_file_for(dest)
    os.close(fd)
    tmp = Path(tmp_name)
    src_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(
            src.resolve().as_uri() + "?mode=ro", uri=True, timeout=10.0)
        out = sqlite3.connect(tmp)
        try:
            src_conn.backup(out)
            out.commit()
        finally:
            out.close()
        os.replace(tmp, dest)
        tmp = None
    finally:
        if src_conn is not None:
            src_conn.close()
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass
    return dest


def rescue_database(source_path: str | os.PathLike,
                    out_path: str | os.PathLike) -> dict[str, Any]:
    """Best-effort row export of whatever tables are readable in *source_path*."""
    from .services.audit import jsonable

    from . import fileio
    src = Path(source_path)
    if not src.is_file():
        raise FileNotFoundError(f"database not found: {src}")
    out = fileio.protect_project_output(src, out_path)
    conn = sqlite3.connect(src.resolve().as_uri() + "?mode=ro", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        try:
            table_rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
        except sqlite3.DatabaseError as exc:
            raise ValueError(f"cannot read sqlite_master: {exc}") from exc
        tables: dict[str, list[dict[str, Any]]] = {}
        errors: list[dict[str, str]] = []
        for r in table_rows:
            name = r["name"]
            if name.startswith("source_fts_"):
                continue
            quoted = '"' + name.replace('"', '""') + '"'
            try:
                rows = conn.execute(f"SELECT * FROM {quoted}").fetchall()
                tables[name] = [jsonable(dict(x)) for x in rows]
            except sqlite3.DatabaseError as exc:
                errors.append({"table": name, "error": str(exc)})
    finally:
        conn.close()
    # Rescue output is an explicit user export, so restore blob data into
    # the deprecated sources.content field for downstream readers.
    blob_rows = tables.get("source_blobs") or []
    if blob_rows and tables.get("sources"):
        blob_map = {row.get("sha256"): row.get("data") for row in blob_rows}
        for source_row in tables["sources"]:
            sha = source_row.get("blob_sha256")
            if source_row.get("content") is None and sha in blob_map:
                source_row["content"] = blob_map[sha]
    payload = {"source": str(src), "tables": tables, "errors": errors}
    fileio.atomic_write_text(
        out, json.dumps(payload, ensure_ascii=False, indent=2))
    return {
        "written": str(out),
        "tables": len(tables),
        "rows": sum(len(v) for v in tables.values()),
        "errors": errors,
    }


def _default_settings() -> dict[str, Any]:
    return {
        "stop_words": [
            "a", "an", "the", "and", "or", "but", "if", "then", "else", "of",
            "to", "in", "on", "at", "by", "for", "with", "as", "is", "are",
            "was", "were", "be", "been", "being", "it", "its", "this", "that",
            "these", "those", "i", "you", "he", "she", "we", "they", "them",
            "his", "her", "their", "our", "my", "your", "from", "not", "no",
        ],
        "unassigned_label": "Unassigned",
        "not_applicable_label": "Not Applicable",
        "index_language": "en",
        "auto_save": True,
        "import_defaults": {
            "consent_policy": "unlinked",
            "consent_id": None,
            "duplicate_policy": "rename",
            "create_case_per_source": False,
            "scan_pii_on_import": False,
            "pii_warn_threshold": 1,
        },
    }
