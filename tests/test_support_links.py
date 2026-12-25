"""Contract tests for the Buy Me a Coffee support button in the README.

The support button is intentionally README-only - it must not appear in the
application UI or desktop shell.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SUPPORT_URL = "https://buymeacoffee.com/kyaky"


def test_support_button_asset_is_bundled_for_readme():
    path = ROOT / "docs" / "assets" / "buy-me-a-coffee.png"
    assert path.is_file(), "missing README support button asset"
    assert path.stat().st_size > 500, "support asset looks empty"
    assert path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_readme_has_local_support_button():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert SUPPORT_URL in readme
    assert "docs/assets/buy-me-a-coffee.png" in readme
    assert "cdn.buymeacoffee.com" not in readme
    # Header placement (like the author's other project) + a short support section.
    assert 'alt="Buy Me A Coffee"' in readme
    assert "## Support Qualix" in readme


def test_support_button_is_not_in_the_app_or_desktop_shell():
    checked = [
        "frontend/src/App.tsx",
        "frontend/src/styles.css",
        "src/qualix/web/static/index.html",
        "src/qualix/web/static/app.js",
        "src/qualix/web/static/style.css",
        "desktop/src-tauri/src/main.rs",
    ]
    for rel in checked:
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "buymeacoffee" not in text.lower(), f"support link leaked into {rel}"
        assert "sidebar-support" not in text, f"support CSS leaked into {rel}"
        assert "titlebar-support" not in text, f"support CSS leaked into {rel}"
    assert not (ROOT / "frontend" / "src" / "assets" / "buy-me-a-coffee.png").exists()
    assert not (ROOT / "src" / "qualix" / "web" / "static" / "buy-me-a-coffee.png").exists()


def test_third_party_notices_cover_support_asset():
    text = (ROOT / "THIRD-PARTY-NOTICES.md").read_text(encoding="utf-8")
    assert "Buy Me a Coffee" in text
    assert "buy-me-a-coffee.png" in text
    assert "docs/assets/" in text
