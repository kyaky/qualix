"""Global UI preferences persisted outside any single project.

The desktop shell changes the local engine port whenever it opens or switches
projects, so browser localStorage alone cannot carry preferences across those
origins.  A small user-scoped JSON file, shared by the engine HTTP API, the
classic workspace and the Tauri menu code, keeps the selected locale stable.
"""

from __future__ import annotations

import datetime
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

SUPPORTED_LOCALES = ("en", "zh-CN")
DEFAULT_LOCALE = "en"
APP_DIR_NAME = "com.qualix.desktop"
MAX_PREFERENCES_BYTES = 16 * 1024


def preferences_path() -> Path:
    override = os.environ.get("QUALIX_PREFERENCES_PATH", "").strip()
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        base = os.environ.get("APPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Roaming"
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        base = os.environ.get("XDG_DATA_HOME")
        root = Path(base) if base else Path.home() / ".local" / "share"
    return root / APP_DIR_NAME / "preferences.json"


def _read(preferences_file: Path | None = None) -> dict[str, Any]:
    path = preferences_file or preferences_path()
    try:
        if path.stat().st_size > MAX_PREFERENCES_BYTES:
            return {}
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _normalise_locale(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("locale must be a string")
    value = value.strip()
    if value not in SUPPORTED_LOCALES:
        raise ValueError(
            "unsupported locale; expected one of: " + ", ".join(SUPPORTED_LOCALES))
    return value


def get_ui_preferences(preferences_file: Path | None = None) -> dict[str, Any]:
    raw = _read(preferences_file)
    locale = raw.get("locale", DEFAULT_LOCALE)
    if locale not in SUPPORTED_LOCALES:
        locale = DEFAULT_LOCALE
    return {
        "locale": locale,
        "supported_locales": list(SUPPORTED_LOCALES),
        "source": "desktop-preferences",
    }


def set_ui_preferences(data: dict[str, Any],
                       preferences_file: Path | None = None) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("request body must be a JSON object")
    locale = _normalise_locale(data.get("locale"))
    path = preferences_file or preferences_path()
    raw = _read(path)
    raw["locale"] = locale
    raw["updated_at"] = datetime.datetime.now(
        datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    serialized = json.dumps(raw, ensure_ascii=False, indent=2) + "\n"
    if len(serialized.encode("utf-8")) > MAX_PREFERENCES_BYTES:
        raise ValueError("preferences file would exceed the size limit")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".preferences-", suffix=".json", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
            os.replace(tmp_name, path)
        finally:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    except OSError as exc:
        raise ValueError(f"could not save UI preferences: {exc}") from exc
    return {
        "locale": locale,
        "supported_locales": list(SUPPORTED_LOCALES),
        "source": "desktop-preferences",
        "saved": True,
    }
