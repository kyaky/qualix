"""Shared UI locale catalogs and cross-origin preference persistence."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from qualix.db import Project
from qualix.services import preferences as prefs_svc

ROOT = Path(__file__).resolve().parents[1]
CATALOG_DIR = ROOT / "src" / "qualix" / "web" / "static" / "i18n"
PLACEHOLDER = re.compile(r"\{([a-zA-Z0-9_]+)\}")


def _catalog(locale: str) -> dict[str, str]:
    data = json.loads((CATALOG_DIR / f"{locale}.json").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_catalogs_are_complete_and_interpolation_parity():
    en = _catalog("en")
    zh = _catalog("zh-CN")
    assert en and set(en) == set(zh), (
        f"missing in zh: {sorted(set(en) - set(zh))}; "
        f"extra in zh: {sorted(set(zh) - set(en))}")
    for key, value in en.items():
        assert isinstance(value, str) and value.strip(), key
        assert isinstance(zh[key], str) and zh[key].strip(), key
        assert "\u2014" not in value and "\u2013" not in value, key
        assert "\u2014" not in zh[key] and "\u2013" not in zh[key], key
    for key in en:
        assert set(PLACEHOLDER.findall(en[key])) == set(PLACEHOLDER.findall(zh[key])), key
    # Shared keys required by the desktop menu, React shell, dataset grid and
    # classic workspace must exist in both catalogs.
    required = {
        "menu.openProject", "menu.file", "menu.about",
        "app.nav.overview", "app.nav.privacy", "app.language",
        "dataset.title", "dataset.openCoding", "dataset.privacyChanged",
        "addSource.discardTitle", "errors.codingNotReady",
        "classic.welcome.lead", "classic.views.sources",
    }
    assert required <= set(en)


def test_preferences_round_trip_and_validation(tmp_path, monkeypatch):
    pref = tmp_path / "config" / "preferences.json"
    monkeypatch.setenv("QUALIX_PREFERENCES_PATH", str(pref))
    assert prefs_svc.get_ui_preferences()["locale"] == "en"
    saved = prefs_svc.set_ui_preferences({"locale": "zh-CN"})
    assert saved["saved"] is True and saved["locale"] == "zh-CN"
    assert prefs_svc.get_ui_preferences()["locale"] == "zh-CN"
    raw = json.loads(pref.read_text(encoding="utf-8"))
    assert raw["locale"] == "zh-CN" and "updated_at" in raw
    # Other keys survive a locale change and invalid values are rejected.
    raw["theme"] = "dark"
    pref.write_text(json.dumps(raw), encoding="utf-8")
    prefs_svc.set_ui_preferences({"locale": "en"})
    assert json.loads(pref.read_text(encoding="utf-8"))["theme"] == "dark"
    for bad in ({"locale": "fr"}, {"locale": 1}, {}, {"locale": None}):
        with pytest.raises(ValueError):
            prefs_svc.set_ui_preferences(bad)
    # Corrupt or oversized files fail closed to the default locale.
    pref.write_text("{not json", encoding="utf-8")
    assert prefs_svc.get_ui_preferences()["locale"] == "en"
    pref.write_text("{" + " " * (prefs_svc.MAX_PREFERENCES_BYTES + 1) + "}",
                    encoding="utf-8")
    assert prefs_svc.get_ui_preferences()["locale"] == "en"


def test_preferences_api_persists_across_app_instances(tmp_path, monkeypatch):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app
    pref = tmp_path / "preferences.json"
    monkeypatch.setenv("QUALIX_PREFERENCES_PATH", str(pref))
    project = tmp_path / "i18n.qlx"
    p = Project.create(project, "I18n")
    p.close()
    client = TestClient(create_app(project))
    r = client.get("/api/v1/preferences/ui")
    assert r.status_code == 200 and r.json()["locale"] == "en"
    assert r.json()["supported_locales"] == ["en", "zh-CN"]
    put = client.put("/api/v1/preferences/ui", json={"locale": "zh-CN"})
    assert put.status_code == 200 and put.json()["locale"] == "zh-CN"
    assert put.json()["saved"] is True
    # A fresh app instance (as after a desktop sidecar port change) sees it.
    client2 = TestClient(create_app(project))
    assert client2.get("/api/v1/preferences/ui").json()["locale"] == "zh-CN"
    assert client2.put("/api/v1/preferences/ui",
                       json={"locale": "de"}).status_code == 400
    assert client2.put("/api/v1/preferences/ui",
                       json={"locale": ["zh-CN"]}).status_code == 400
    assert client2.get("/api/v1/preferences/ui").json()["locale"] == "zh-CN"


def test_every_referenced_key_exists_in_both_catalogs():
    en = _catalog("en")
    zh = _catalog("zh-CN")
    keys: set[str] = set()
    for path in sorted((ROOT / "frontend" / "src").rglob("*.tsx")):
        text = path.read_text(encoding="utf-8")
        keys.update(re.findall(r'\bt\("([a-zA-Z0-9_.]+)"', text))
    static = ROOT / "src" / "qualix" / "web" / "static"
    keys.update(re.findall(
        r'\bT\("([a-zA-Z0-9_.]+)"',
        (static / "app.js").read_text(encoding="utf-8")))
    keys.update(re.findall(
        r'data-i18n(?:-placeholder|-title|-aria-label)?="([a-zA-Z0-9_.]+)"',
        (static / "index.html").read_text(encoding="utf-8")))
    keys.update(re.findall(
        r'data-i18n(?:-placeholder|-title|-aria-label)?="([a-zA-Z0-9_.]+)"',
        (static / "i18n.js").read_text(encoding="utf-8")))
    rust = (ROOT / "desktop" / "src-tauri" / "src" / "main.rs").read_text(
        encoding="utf-8")
    keys.update(re.findall(r'menu_text(?:_for)?\([^,]+,\s*"([a-zA-Z0-9_.]+)"', rust))
    keys.update(re.findall(r'\btext\("([a-zA-Z0-9_.]+)"', rust))
    missing_en = sorted(k for k in keys if k not in en)
    missing_zh = sorted(k for k in keys if k not in zh)
    assert not missing_en, f"missing from en: {missing_en}"
    assert not missing_zh, f"missing from zh-CN: {missing_zh}"


def test_shared_catalog_consumers_are_wired():
    html = (ROOT / "src" / "qualix" / "web" / "static" / "index.html").read_text(
        encoding="utf-8")
    assert '/static/i18n.js' in html
    assert 'id="locale-select"' in html
    assert 'data-i18n="classic.welcome.lead"' in html
    adapter = (ROOT / "src" / "qualix" / "web" / "static" / "i18n.js").read_text(
        encoding="utf-8")
    assert "qualix.ui.locale" in adapter
    assert "/api/v1/preferences/ui" in adapter
    main_tsx = (ROOT / "frontend" / "src" / "main.tsx").read_text(encoding="utf-8")
    assert "I18nProvider" in main_tsx
    modal = (ROOT / "frontend" / "src" / "components" / "Modal.tsx").read_text(
        encoding="utf-8")
    assert "useI18n" in modal and 't("modal.close")' in modal
    assert 'id="status-left" data-i18n' not in html
    app_tsx = (ROOT / "frontend" / "src" / "App.tsx").read_text(encoding="utf-8")
    assert "useI18n" in app_tsx and "app.language" in app_tsx
    rust = (ROOT / "desktop" / "src-tauri" / "src" / "main.rs").read_text(
        encoding="utf-8")
    assert "preferences.json" in rust
    assert "zh-CN.json" in rust and "menu.openProject" in rust
