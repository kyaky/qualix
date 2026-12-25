"""Packaging checks: wheel includes runtime static assets and catalogs."""

from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _wheel(tmp_path: Path) -> Path:
    out = tmp_path / "wheel"
    out.mkdir()
    proc = subprocess.run(
        [sys.executable, "-m", "pip", "wheel", "--no-deps",
         "--no-build-isolation", "--wheel-dir", str(out), str(ROOT)],
        capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    wheels = list(out.glob("qualix-*.whl"))
    assert len(wheels) == 1
    return wheels[0]


def test_wheel_contains_static_assets_catalogs_and_schema(tmp_path):
    wheel = _wheel(tmp_path)
    with zipfile.ZipFile(wheel) as z:
        names = set(z.namelist())
    required = {
        "qualix/schema.sql",
        "qualix/web/static/index.html",
        "qualix/web/static/app.js",
        "qualix/web/static/i18n.js",
        "qualix/web/static/i18n/en.json",
        "qualix/web/static/i18n/zh-CN.json",
        "qualix/web/static/style.css",
    }
    missing = sorted(required - names)
    assert not missing, missing
    assert any(n.startswith("qualix/web/static_next/assets/index-")
               and n.endswith(".js") for n in names)
    assert any(n.startswith("qualix/web/static_next/assets/index-")
               and n.endswith(".css") for n in names)
