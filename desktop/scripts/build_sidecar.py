"""Build the frozen qualix Python engine sidecar for the desktop shell.

Usage:
    python desktop/scripts/build_sidecar.py

Outputs a host-platform executable into `desktop/src-tauri/resources/`:
- Windows: `qualix-engine.exe`
- macOS/Linux: `qualix-engine`
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path


def main() -> int:
    desktop = Path(__file__).resolve().parents[1]
    repo = desktop.parent
    src = repo / "src"
    resources = desktop / "src-tauri" / "resources"
    resources.mkdir(parents=True, exist_ok=True)
    work = desktop / "build" / "pyinstaller"
    dist = desktop / "sidecar-dist"
    work.mkdir(parents=True, exist_ok=True)
    dist.mkdir(parents=True, exist_ok=True)

    sep = os.pathsep
    web_static = src / "qualix" / "web" / "static"
    web_static_next = src / "qualix" / "web" / "static_next"
    pyinstaller = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile",
        "--name", "qualix-engine",
        "--paths", str(src),
        "--distpath", str(dist),
        "--workpath", str(work),
        "--specpath", str(work),
        "--collect-all", "uvicorn",
        "--collect-all", "reportlab",
        "--collect-all", "charset_normalizer",
        "--collect-all", "bidi",
        "--collect-submodules", "qualix",
        "--collect-data", "starlette",
        "--add-data", f"{src / 'qualix' / 'schema.sql'}{sep}qualix",
        "--add-data", f"{web_static}{sep}qualix/web/static",
        "--add-data", f"{web_static_next}{sep}qualix/web/static_next",
        "--hidden-import", "qualix.web.app",
        "--hidden-import", "uvicorn.logging",
        "--hidden-import", "uvicorn.loops.auto",
        "--hidden-import", "uvicorn.protocols.http.auto",
        "--hidden-import", "uvicorn.lifespan.on",
        str(desktop / "sidecar" / "qualix_engine.py"),
    ]
    # Optional macOS .nvpx driver: collect only when installed; the adapter
    # still requires an installed SQL Anywhere runtime at execution time.
    import importlib.util
    if importlib.util.find_spec("sqlanydb") is not None:
        pyinstaller[1:1] = ["--collect-submodules", "sqlanydb", "--hidden-import", "sqlanydb"]
    print("running:", " ".join(pyinstaller))
    subprocess.check_call(pyinstaller, cwd=str(desktop))

    exe_name = "qualix-engine.exe" if os.name == "nt" else "qualix-engine"
    built = dist / exe_name
    if not built.is_file():
        raise SystemExit(f"PyInstaller output missing: {built}")
    target = resources / exe_name
    shutil.copy2(built, target)
    print(f"sidecar ready: {target} ({target.stat().st_size / 1024 / 1024:.1f} MiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
