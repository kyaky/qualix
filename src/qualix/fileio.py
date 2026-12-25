"""Safe local file output helpers shared by CLI and export services."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from .lock import lock_path_for


def _norm(path: Path) -> str:
    """Canonical path key; on Windows collapse trailing dots/spaces per segment."""
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    if os.name == "nt":
        raw = str(resolved)
        if raw.startswith("\\\\?\\UNC\\"):
            raw = "\\\\" + raw[8:]
        elif raw.startswith("\\\\?\\") or raw.startswith("\\\\.\\"):
            raw = raw[4:]
        drive, rest = os.path.splitdrive(raw)
        parts = [part.rstrip(" .") or part
                 for part in rest.replace("/", "\\").split("\\") if part]
        return os.path.normcase(drive + "\\" + "\\".join(parts))
    return os.path.normcase(str(resolved))


def same_output_path(a: str | os.PathLike, b: str | os.PathLike) -> bool:
    """True when two output paths refer to the same file (incl. Windows aliases)."""
    pa, pb = Path(a), Path(b)
    if _norm(pa) == _norm(pb):
        return True
    if pa.exists() and pb.exists():
        try:
            return os.path.samefile(pa, pb)
        except OSError:
            return False
    return False


def protect_project_output(project_path: str | os.PathLike,
                           out_path: str | os.PathLike) -> Path:
    """Refuse output paths that would touch the project DB or its sidecars.

    Protects the project file, its WAL/SHM files, the sibling ``.lock`` file
    and any path nested under a directory named as the lock path (creating
    such a directory would permanently block future write opens).
    """
    project = Path(project_path)
    out = Path(out_path)
    project_res = project.resolve()
    out_res = out.resolve()
    lock_res = lock_path_for(project_res).resolve()
    forbidden = [
        project_res,
        Path(str(project_res) + "-wal").resolve(),
        Path(str(project_res) + "-shm").resolve(),
        lock_res,
    ]
    out_key = _norm(out_res)
    lock_key = _norm(lock_res)
    sep = "\\" if os.name == "nt" else os.sep
    for candidate in forbidden:
        fkey = _norm(candidate)
        if out_key == fkey:
            raise ValueError(
                f"refusing to overwrite project/lock file: {out}")
        if out_key.startswith(fkey + sep):
            if fkey == lock_key:
                raise ValueError(
                    f"refusing to write inside project lock path: {out}")
            raise ValueError(
                f"refusing to write inside project sidecar path: {out}")
        if out_res.exists() and candidate.exists():
            try:
                if os.path.samefile(out_res, candidate):
                    raise ValueError(
                        f"refusing to overwrite project/lock file: {out}")
            except OSError:
                pass
    return out


def atomic_write_bytes(path: str | os.PathLike, data: bytes) -> Path:
    """Write *data* to a sibling temp file, fsync, then atomically replace."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=out.name + ".", suffix=".tmp", dir=str(out.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, out)
        tmp = None
    finally:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass
            except Exception:
                pass
    return out


def atomic_write_text(path: str | os.PathLike, text: str,
                      encoding: str = "utf-8") -> Path:
    return atomic_write_bytes(path, text.encode(encoding))


def temp_file_for(path: str | os.PathLike) -> tuple[int, Path]:
    """Create a sibling temp file for callers that stream (e.g. zip) into it."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=out.name + ".", suffix=".tmp", dir=str(out.parent))
    return fd, Path(tmp_name)
