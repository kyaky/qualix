"""Single-writer project lock and sync-folder detection.

A project file ``study.qlx`` is guarded by a sibling lock file
``study.qlx.lock`` written with O_CREAT|O_EXCL.  The lock contains pid/host/
timestamp so a stale lock left by a dead local process can be reclaimed.
Read-only opens never take the lock.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from pathlib import Path

_REGISTRY_LOCK = threading.Lock()
# In-process handles to the same project share one lock file (ref-counted).
_LOCK_REGISTRY: dict[str, int] = {}


def lock_path_for(project_path: str | os.PathLike) -> Path:
    p = Path(project_path)
    return p.with_name(p.name + ".lock")


def _key(project_path: str | os.PathLike) -> str:
    return os.path.normcase(str(Path(project_path).resolve()))


def pid_alive(pid: int) -> bool:
    """Best-effort check whether a local process id still exists."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                code = wintypes.DWORD()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == 259  # STILL_ACTIVE
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True  # cannot verify -> be conservative
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True


def _read_lock(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def acquire_lock(project_path: str | os.PathLike) -> None:
    """Acquire the single-writer lock, or raise PermissionError if held."""
    key = _key(project_path)
    with _REGISTRY_LOCK:
        if key in _LOCK_REGISTRY:
            _LOCK_REGISTRY[key] += 1
            return
        lp = lock_path_for(project_path)
        lp.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "acquired_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "project": str(Path(project_path).resolve()),
        }
        for attempt in (0, 1):
            try:
                fd = os.open(str(lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                info = _read_lock(lp)
                stale = (
                    info.get("host") == payload["host"]
                    and info.get("pid") is not None
                    and not pid_alive(int(info.get("pid") or 0))
                )
                if stale and attempt == 0:
                    try:
                        lp.unlink()
                    except FileNotFoundError:
                        pass
                    continue
                raise PermissionError(
                    "project is locked by process "
                    f"{info.get('pid', '?')} on {info.get('host', '?')} "
                    f"since {info.get('acquired_at', '?')} ({lp})"
                )
            else:
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        json.dump(payload, fh)
                except Exception:
                    try:
                        lp.unlink()
                    except OSError:
                        pass
                    raise
                _LOCK_REGISTRY[key] = 1
                return
        raise PermissionError(f"could not acquire project lock: {lp}")


def release_lock(project_path: str | os.PathLike) -> None:
    key = _key(project_path)
    with _REGISTRY_LOCK:
        count = _LOCK_REGISTRY.get(key, 0)
        if count > 1:
            _LOCK_REGISTRY[key] = count - 1
            return
        _LOCK_REGISTRY.pop(key, None)
        try:
            lock_path_for(project_path).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def lock_info(project_path: str | os.PathLike) -> dict | None:
    lp = lock_path_for(project_path)
    if not lp.exists():
        return None
    return _read_lock(lp)


_SYNC_SEGMENTS = (
    ("onedrive", "OneDrive"),
    ("dropbox", "Dropbox"),
    ("google drive", "Google Drive"),
    ("google-drive", "Google Drive"),
    ("googledrive", "Google Drive"),
    ("icloud drive", "iCloud Drive"),
    ("icloud", "iCloud Drive"),
    ("box sync", "Box"),
    ("nextcloud", "Nextcloud"),
    ("owncloud", "Nextcloud"),
    ("syncthing", "Syncthing"),
    ("sharepoint", "SharePoint"),
)


def detect_sync_provider(project_path: str | os.PathLike) -> str | None:
    """Return a known cloud-sync provider name if the path lives inside one."""
    p = Path(project_path)
    try:
        resolved = p.resolve()
    except OSError:
        resolved = p
    parts = [part.lower() for part in resolved.parts]
    for seg, label in _SYNC_SEGMENTS:
        if any(part == seg or part.startswith(seg + " ") or part.startswith(seg + "-")
               for part in parts):
            return label
    # Environment hints (Windows/macOS/Linux)
    for var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        root = os.environ.get(var)
        if root and _is_relative_to(resolved, Path(root)):
            return "OneDrive"
    root = os.environ.get("Dropbox") or os.environ.get("DROPBOX_PATH")
    if root and _is_relative_to(resolved, Path(root)):
        return "Dropbox"
    for root in (Path.home() / "Dropbox", Path.home() / "Library" / "Mobile Documents" / "com~apple~CloudDocs"):
        try:
            if root.exists() and _is_relative_to(resolved, root.resolve()):
                return "Dropbox" if root.name == "Dropbox" else "iCloud Drive"
        except OSError:
            continue
    return None


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False
