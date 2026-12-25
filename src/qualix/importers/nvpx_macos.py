"""Experimental SQL Anywhere bridge for native ``.nvpx`` project files.

Native projects saved by the macOS desktop application use a SAP/Sybase SQL
Anywhere database (4 KiB pages; SQL Anywhere 12/16).  This module is the
platform adapter skeleton for reading a *temporary copy* through a locally
installed SQL Anywhere engine (``dbeng16`` / ``dbsrv16``) and the optional
``sqlanydb`` DB-API driver.

Safety rules:
- disabled unless ``QUALIX_ENABLE_NVPX=1`` and a real SQL Anywhere runtime is
  discoverable (never bundled or downloaded by qualix);
- the user's original file is only hashed/copied, never opened by the engine;
- the engine is started with explicit shared-memory-only, read-only options and
  no shell; the owned child process is terminated/reaped in ``finally``;
- missing credentials, encryption/recovery states or incompatible engines fail
  closed with an actionable message;
- schema extraction only reads an allowlisted table set, filtering soft-deleted
  rows (``Deleted = 0``) where that column exists.

The Windows LocalDB adapter lives in :mod:`qualix.importers.nvp_project`.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import platform
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable

from ..db import Project
from .legacy_project import import_legacy_export
from .nvp_project import NvpFormatError

# Candidate SQL Anywhere signatures documented for macOS .nvpx files.
_NVPX_SIGNATURES = (
    b"\x00\x00\x00\x00\x00\x00\x09\x00",
    b"\x03\x00\x00\x00\x5e\xba\x7a\xda",
)
_VENDOR_MARKERS = (b"SQL Anywhere", b"Sybase", b"SAP AG", b"SAP")
_SCHEMA_OWNER = "wiwalisataob2aaf"

# Tables mapped to the shared bridge payload contract.  Each entry maps the
# payload key to the DB table name; optional tables are reported when absent.
_CORE_TABLES = {
    "project": "Project",
    "users": "UserProfile",
    "items": "Item",
    "sources": "Source",
    "roles": "Role",
    "coding_references": "NodeReference",
}
_OPTIONAL_TABLES = {
    "extended_items": "ExtendedItem",
    "regions": "CompoundSourceRegion",
    "links": "Link",
    "annotations": "Annotation",
    "queries": "Query",
    "matrices": "Matrix",
    "categories": "Category",
    "search_folders": "SearchFolder",
    "framework_matrices": "FrameworkMatrix",
    "dataset_tracking": "DatasetTracking",
    "event_log": "EventLog",
    "models": "Model",
    "styles": "Style",
    "item_authorisation": "ItemAuthorisation",
    "user_groups": "UserGroup",
    "members": "Member",
}
_PAYLOAD_ORDER = (
    "project", "users", "items", "sources", "extended_items",
    "coding_references", "regions", "roles", "links", "annotations",
    "queries", "matrices", "categories", "search_folders",
    "framework_matrices", "dataset_tracking", "event_log", "models",
    "styles", "item_authorisation", "user_groups", "members", "datasets",
)
_BINARY_TYPES = ("binary", "image", "varbinary", "long binary", "bitmap")


def _flag_enabled() -> bool:
    return os.environ.get("QUALIX_ENABLE_NVPX", "").strip().lower() in {
        "1", "true", "yes", "on"}


def _engine_names() -> tuple[str, ...]:
    if platform.system() == "Windows":
        return ("dbeng16.exe", "dbsrv16.exe", "dbeng17.exe", "dbsrv17.exe")
    return ("dbeng16", "dbsrv16", "dbeng17", "dbsrv17")


def _library_names() -> tuple[str, ...]:
    if platform.system() == "Windows":
        return ("dbcapi.dll", "libdbcapi.dll")
    if platform.system() == "Darwin":
        return ("libdbcapi_r.dylib", "libdbcapi.dylib", "libdbcapi.so")
    return ("libdbcapi.so", "libdbcapi_r.so")


def _runtime_roots() -> list[Path]:
    roots: list[Path] = []
    for env_name in ("QUALIX_SQLANY_HOME", "SQLANYSHOME", "SQLANY_ROOT"):
        raw = os.environ.get(env_name, "").strip()
        if raw:
            roots.append(Path(raw))
    system = platform.system()
    if system == "Darwin":
        for base in (Path("/Applications"), Path.home() / "Applications"):
            try:
                for app in sorted(base.glob("NVivo*.app")):
                    roots.append(app / "Contents")
            except OSError:
                pass
        roots.extend([
            Path("/Applications/SQLAnywhere16"), Path("/Applications/SQLAnywhere17"),
            Path("/opt/sqlanywhere16"), Path("/opt/sqlanywhere17"),
            Path("/Library/SQLAnywhere16"), Path("/Library/SQLAnywhere17"),
        ])
    elif system == "Windows":
        for base in (Path(r"C:\Program Files"), Path(r"C:\Program Files (x86)")):
            for pat in ("SQL Anywhere 1*", "SQL Anywhere*", "SAP\\SQL Anywhere*"):
                try:
                    roots.extend(sorted(base.glob(pat)))
                except OSError:
                    pass
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            roots.append(Path(local) / "Programs" / "SQL Anywhere")
    else:
        roots.extend([Path("/opt/sqlanywhere16"), Path("/opt/sqlanywhere17")])
    return roots


class SqlAnywhereRuntime:
    def __init__(self, engine: Path, library: Path | None = None) -> None:
        self.engine = engine
        self.library = library
        self.kind = "dbeng" if engine.name.lower().startswith("dbeng") else "dbsrv"

    @property
    def available(self) -> bool:
        return self.engine.is_file() and os.access(self.engine, os.X_OK) if (
            platform.system() != "Windows") else self.engine.is_file()

    def describe(self) -> dict[str, Any]:
        return {
            "engine": str(self.engine),
            "kind": self.kind,
            "library": str(self.library) if self.library else None,
            "sqlanydb_installed": importlib.util.find_spec("sqlanydb") is not None,
        }


def discover_sqlany_runtime() -> SqlAnywhereRuntime | None:
    """Find a trusted locally installed SQL Anywhere engine + dbcapi library."""
    explicit = os.environ.get("QUALIX_SQLANY_ENGINE", "").strip()
    candidates: list[Path] = []
    if explicit:
        p = Path(explicit)
        if p.is_dir():
            for name in _engine_names():
                candidates.append(p / name)
        else:
            candidates.append(p)
    for root in _runtime_roots():
        if root.is_file() and root.name.lower().startswith(("dbeng", "dbsrv")):
            candidates.append(root)
            continue
        if not root.is_dir():
            continue
        for name in _engine_names():
            candidates.append(root / name)
            candidates.append(root / "bin" / name)
            candidates.append(root / "bin64" / name)
            # NVivo application bundles nest frameworks deeply.
            try:
                candidates.extend(sorted(root.glob(f"**/{name}"))[:4])
            except OSError:
                pass
    for cand in candidates:
        try:
            if not cand.is_file():
                continue
            library: Path | None = None
            lib_env = os.environ.get("SQLANY_API_DLL", "").strip()
            if lib_env and Path(lib_env).is_file():
                library = Path(lib_env)
            else:
                search_dirs = [cand.parent, cand.parent / "..", cand.parent / "lib",
                               cand.parent / "lib64"]
                for d in search_dirs:
                    for lname in _library_names():
                        lp = (d / lname)
                        if lp.is_file():
                            library = lp.resolve()
                            break
                    if library is not None:
                        break
            if platform.system() == "Windows" and cand.name.lower().startswith("dbsrv"):
                # Client/server engine is only acceptable with explicit env opt-in.
                if not os.environ.get("QUALIX_SQLANY_ALLOW_DBSRV"):
                    continue
            return SqlAnywhereRuntime(cand.resolve(), library)
        except OSError:
            continue
    return None


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _prefix(path: Path, limit: int = 65536) -> bytes:
    with path.open("rb") as fh:
        return fh.read(limit)


def is_nvpx_content(prefix: bytes) -> bool:
    if prefix[:8] in _NVPX_SIGNATURES:
        return True
    # No public magic: accept vendor markers paired with SQL Anywhere page
    # alignment hints, but never treat arbitrary binary data as a project.
    return len(prefix) >= 4096 and any(
        marker in prefix for marker in _VENDOR_MARKERS)


def _quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _normalize_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        # Binary payloads are intentionally not moved through JSON; callers
        # report them as unsupported media rather than guessing encodings.
        return None
    if hasattr(value, "isoformat"):
        try:
            text = value.isoformat()
            if len(text) == 19 and text[10] == "T":
                return text + "Z"
            if len(text) > 19 and text[10] in ("T", " "):
                return text.replace(" ", "T", 1) + ("" if text.endswith("Z") else "Z")
            return text
        except Exception:
            return str(value)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, str)):
        return value
    if isinstance(value, uuid.UUID):
        return str(value)
    return str(value)


def _table_columns(conn: Any, table: str, owner: str = _SCHEMA_OWNER) -> list[str]:
    """Return column names via DB-API description without reading rows."""
    cur = conn.cursor()
    try:
        cur.execute(
            f"SELECT * FROM {_quote_ident(owner)}.{_quote_ident(table)} WHERE 1 = 0")
        desc = cur.description or []
        return [str(d[0]) for d in desc]
    except Exception:
        return []
    finally:
        try:
            cur.close()
        except Exception:
            pass


def _select_table(conn: Any, table: str, owner: str = _SCHEMA_OWNER) -> list[dict[str, Any]]:
    cur = conn.cursor()
    try:
        cur.execute(
            f"SELECT * FROM {_quote_ident(owner)}.{_quote_ident(table)} WHERE 1 = 0")
        desc = cur.description or []
        names = [str(d[0]) for d in desc]
    finally:
        try:
            cur.close()
        except Exception:
            pass
    if not names:
        return []
    has_deleted = any(n.lower() == "deleted" for n in names)
    sel = ", ".join(_quote_ident(n) for n in names)
    sql = f"SELECT {sel} FROM {_quote_ident(owner)}.{_quote_ident(table)}"
    if has_deleted:
        # Soft-deleted rows are filtered via the trigger-maintained column.
        del_col = next(n for n in names if n.lower() == "deleted")
        sql += f" WHERE {_quote_ident(del_col)} = 0"
    cur = conn.cursor()
    try:
        cur.execute(sql)
        rows = cur.fetchall()
    finally:
        cur.close()
    out: list[dict[str, Any]] = []
    for row in rows:
        out.append({names[i]: _normalize_value(row[i]) for i in range(len(names))})
    return out


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.time() > deadline:
        raise NvpFormatError(
            "native .nvpx extraction timed out before all tables were read")


def extract_sqlany_payload(
        conn: Any, *, owner: str = _SCHEMA_OWNER,
        dataset_tables: Iterable[str] | None = None,
        deadline: float | None = None) -> dict[str, Any]:
    """Extract the shared bridge payload using an open DB-API connection."""
    payload: dict[str, Any] = {}
    available_tables: set[str] = set()
    table_map = {**_CORE_TABLES, **_OPTIONAL_TABLES}
    for key, table in table_map.items():
        _check_deadline(deadline)
        cols = _table_columns(conn, table, owner)
        if cols:
            available_tables.add(table)
        payload[key] = _select_table(conn, table, owner) if cols else []
    missing_core = [t for t in _CORE_TABLES.values() if t not in available_tables]
    if missing_core:
        raise NvpFormatError(
            "unsupported native Mac project schema: missing core table(s) "
            + ", ".join(missing_core))
    payload["_missing_optional_tables"] = sorted(
        t for t in _OPTIONAL_TABLES.values() if t not in available_tables)
    if dataset_tables is None:
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT TABLE_NAME FROM SYS.SYSTABLE "
                "WHERE UPPER(TABLE_NAME) LIKE 'DATASET[_]%' "
                "ORDER BY TABLE_NAME")
            dataset_tables = [str(r[0]) for r in cur.fetchall()]
        except Exception:
            dataset_tables = []
        finally:
            cur.close()
    datasets: list[dict[str, Any]] = []
    for table in sorted(dataset_tables or []):
        _check_deadline(deadline)
        rows = _select_table(conn, table, owner)
        datasets.append({
            "name": table,
            "row_count": len(rows),
            "columns": list(rows[0].keys()) if rows else [],
            "sample_rows": rows,
        })
    payload["datasets"] = datasets
    payload["_schema_owner"] = owner
    payload["_runtime"] = "sqlanywhere"
    return payload


def _connect(connection_string: str | None = None) -> Any:
    """Open an optional SQL Anywhere DB-API connection (fails closed)."""
    cs = connection_string or os.environ.get("QUALIX_SQLANY_CONNECT", "").strip()
    if not cs:
        raise NvpFormatError(
            "native Mac .nvpx loading requires explicit SQL Anywhere "
            "connection/credentials via QUALIX_SQLANY_CONNECT (for example "
            "ServerName=<server>;DBN=<db>;LINKS=ShMem;AutoStart=NO;"
            "UID=<user>;PWD=<password>); qualix never guesses credentials")
    try:
        import sqlanydb  # type: ignore[import-not-found]
    except Exception as exc:
        raise NvpFormatError(
            "SQL Anywhere Python driver 'sqlanydb' is not installed; install "
            "the optional 'nvpx' dependency on macOS (requires the SQL Anywhere "
            "client library dbcapi) or export QDPX/QDC from the desktop app") from exc
    lib = os.environ.get("SQLANY_API_DLL", "").strip()
    if lib and not Path(lib).is_file():
        raise NvpFormatError(
            "SQLANY_API_DLL does not point to a readable dbcapi library")
    try:
        return sqlanydb.create_connection(None, **{
            part.split("=", 1)[0].strip(): part.split("=", 1)[1].strip()
            for part in cs.split(";") if "=" in part
        })
    except Exception as exc:
        # Driver messages may contain sensitive paths; keep them bounded.
        raise NvpFormatError(
            "could not connect to the temporary SQL Anywhere database "
            f"({type(exc).__name__}); verify credentials, read-only options "
            "and that the project is not encrypted") from exc


def _engine_args(runtime: SqlAnywhereRuntime, copy_path: Path, server: str,
                 dbname: str) -> list[str]:
    # Candidate SA16 read-only/shared-memory-only invocation (validated against
    # the installed build during the macOS probe milestone).
    return [
        str(runtime.engine),
        "-n", server,
        "-x", "none", "-xs", "none",
        "-r", "-sf", "all", "-ga",
        str(copy_path),
        "-n", dbname,
        "-sbx+",
    ]


def _stop_process(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
    except Exception:
        pass


def _bound_connection_string(base: str, server: str,
                             dbname: str) -> str:
    """Force the connection onto the freshly launched temporary engine/db.

    ServerName/DBN/LINKS/AutoStart are controlled by qualix rather than
    trusted from the environment; credentials and optional driver parameters
    are preserved.  This prevents connecting to an unrelated SQL Anywhere
    server or database.
    """
    parts: list[str] = []
    for raw in base.split(";"):
        if "=" not in raw:
            continue
        key, value = raw.split("=", 1)
        if key.strip().lower() in {
                "servername", "dbn", "database", "databasename", "links",
                "autostart"}:
            continue
        parts.append(f"{key.strip()}={value.strip()}")
    parts.extend([
        f"ServerName={server}", f"DBN={dbname}",
        "LINKS=ShMem", "AutoStart=NO",
    ])
    return ";".join(parts)


def _extract_with_deadline(conn: Any, timeout: float) -> dict[str, Any]:
    """Run extraction behind a hard deadline even if a DB call blocks."""
    deadline = time.time() + max(0.1, timeout)
    result: dict[str, Any] = {}
    error: list[BaseException] = []

    def worker() -> None:
        try:
            result["payload"] = extract_sqlany_payload(conn, deadline=deadline)
        except BaseException as exc:  # propagate to caller thread
            error.append(exc)

    thread = threading.Thread(
        target=worker, name="qualix-nvpx-extract", daemon=True)
    thread.start()
    thread.join(max(0.1, timeout))
    if thread.is_alive():
        raise NvpFormatError(
            "native .nvpx extraction timed out while reading the temporary "
            "database")
    if error:
        if isinstance(error[0], NvpFormatError):
            raise error[0]
        raise error[0]
    return result.get("payload", {})


def run_nvpx_bridge(
        path: str | Path, *, timeout: int = 600,
        runtime: SqlAnywhereRuntime | None = None,
        popen: Callable[..., subprocess.Popen[Any]] | None = None,
        connector: Callable[[str | None], Any] | None = None,
) -> dict[str, Any]:
    """Read a macOS .nvpx project through a temporary SQL Anywhere engine."""
    p = Path(path)
    if not _flag_enabled():
        raise NvpFormatError(
            "native macOS .nvpx loading is experimental and disabled by "
            "default; set QUALIX_ENABLE_NVPX=1 after installing a compatible "
            "SQL Anywhere 16 runtime (bundled with the macOS desktop app), or "
            "export QDPX/QDC from that app instead")
    prefix = _prefix(p)
    if prefix[:4] == b"\x01\x0f\x00\x00":
        raise NvpFormatError(
            "file has a SQL Server .nvp header, not a SQL Anywhere .nvpx "
            "database; use the Windows .nvp / LocalDB adapter instead")
    if not is_nvpx_content(prefix):
        raise NvpFormatError(
            "file does not look like a SQL Anywhere .nvpx project database")
    if runtime is None:
        runtime = discover_sqlany_runtime()
    if runtime is None or not runtime.available:
        raise NvpFormatError(
            "no SQL Anywhere runtime found; install/open the macOS desktop "
            "application (which bundles SQL Anywhere 16) or set "
            "QUALIX_SQLANY_ENGINE to a trusted dbeng16 executable; "
            "alternatively export QDPX/QDC")
    try:
        sha_before = _sha256(p)
        mtime_before = p.stat().st_mtime_ns
    except OSError as exc:
        raise NvpFormatError(f"cannot read project file: {exc}") from exc
    connect = connector or _connect
    if connector is None and not os.environ.get("QUALIX_SQLANY_CONNECT", "").strip():
        raise NvpFormatError(
            "native Mac .nvpx loading requires explicit SQL Anywhere "
            "connection/credentials via QUALIX_SQLANY_CONNECT; qualix never "
            "guesses credentials")
    server = "qualix_srv_" + uuid.uuid4().hex[:10]
    dbname = "qualix_db_" + uuid.uuid4().hex[:10]
    proc: subprocess.Popen[Any] | None = None
    conn: Any = None
    with tempfile.TemporaryDirectory(prefix="qualix-nvpx-") as td:
        copy_path = Path(td) / "project.nvpx"
        try:
            shutil.copy2(p, copy_path)
        except OSError as exc:
            raise NvpFormatError(f"cannot prepare temporary project copy: {exc}") from exc
        launch = popen or subprocess.Popen
        try:
            env = dict(os.environ)
            if runtime.library is not None:
                env["SQLANY_API_DLL"] = str(runtime.library)
            proc = launch(
                _engine_args(runtime, copy_path, server, dbname),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, env=env, shell=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if platform.system() == "Windows" else 0,
            )
            # Give the personal database server a bounded window to start.
            started = time.time()
            while time.time() - started < min(30.0, float(timeout)):
                if proc.poll() is not None:
                    raise NvpFormatError(
                        "SQL Anywhere engine exited before the temporary "
                        "database became available")
                break
            connect_cs = os.environ.get("QUALIX_SQLANY_CONNECT", "").strip()
            bound_cs = (_bound_connection_string(connect_cs, server, dbname)
                        if connect_cs else None)
            last_exc: Exception | None = None
            connect_deadline = time.time() + min(20.0, float(timeout))
            while time.time() < connect_deadline:
                if proc.poll() is not None:
                    raise NvpFormatError(
                        "SQL Anywhere engine exited before accepting the "
                        "temporary connection")
                try:
                    conn = connect(bound_cs)
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    time.sleep(0.5)
            if conn is None:
                raise NvpFormatError(
                    "could not connect to the temporary SQL Anywhere "
                    f"database ({type(last_exc).__name__ if last_exc else 'startup timeout'}); "
                    "verify SQL Anywhere runtime compatibility and credentials") from last_exc
            remaining = max(0.1, float(timeout) - (time.time() - started))
            payload = _extract_with_deadline(conn, remaining)
        except NvpFormatError:
            raise
        except Exception as exc:
            raise NvpFormatError(
                "could not extract the temporary .nvpx database "
                f"({type(exc).__name__})") from exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            _stop_process(proc)
    try:
        if _sha256(p) != sha_before or p.stat().st_mtime_ns != mtime_before:
            raise NvpFormatError(
                "native project file changed while it was being read; "
                "aborting import")
    except OSError as exc:
        raise NvpFormatError(f"cannot verify source file integrity: {exc}") from exc
    return payload


def import_nvpx_project(project: Project, path: str | Path, *,
                        timeout: int = 600) -> dict[str, Any]:
    """Load a native macOS ``.nvpx`` project into *project* (experimental)."""
    p = Path(path)
    sha_before = _sha256(p)
    payload = run_nvpx_bridge(p, timeout=timeout)
    report = import_legacy_export(project, payload)
    report = dict(report)
    rows = payload.get("project") or []
    version = rows[0].get("Version") if rows else None
    report.update({
        "format": "nvpx-project",
        "source_file": p.name,
        "source_sha256": sha_before,
        "nvivo_version": str(version) if version else "",
        "native_entities": {
            "items": len(payload.get("items") or []),
            "sources": len(payload.get("sources") or []),
            "coding_references": len(payload.get("coding_references") or []),
            "roles": len(payload.get("roles") or []),
            "users": len(payload.get("users") or []),
            "event_log": len(payload.get("event_log") or []),
            "datasets": len(payload.get("datasets") or []),
        },
        "schema_missing_optional_tables": list(
            payload.get("_missing_optional_tables") or []),
    })
    return report


def import_native_project(project: Project, path: str | Path, *,
                          timeout: int = 600) -> dict[str, Any]:
    """Dispatch an already-detected native .nvpx project to this adapter."""
    return import_nvpx_project(project, path, timeout=timeout)
