"""Static read-only share packages (COL-03): HTML viewer, zip bundle, API/CLI."""

from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from qualix.cli import app as cli_app
from qualix.db import Project
from qualix.services import ai_chat, audit, coding, items, memos, privacy, share, sources
from qualix.web.app import create_app


def _project(tmp_path, name="share.qlx"):
    p = Project.create(tmp_path / name, "Community Study")
    src_a = sources.add_text(
        p, "<img src=x onerror=alert(1)>", "Trust & care <tag> \u2028 line.")
    src_b = sources.add_text(p, "Private B", "SECRET-B unconsented quote")
    privacy.create_consent(
        p, participant_code="P1", participant_name="Alice",
        purposes=["quotation"], source_ids=[src_a["item_id"]])
    privacy.create_consent(
        p, participant_code="P2", participant_name="Bob",
        purposes=["analysis"], source_ids=[src_b["item_id"]])
    code = coding.create_code(p, "Trust")["id"]
    coding.code_span(p, code, src_a["item_id"], 0, 5)
    coding.code_span(p, code, src_b["item_id"], 0, 8)
    return p, src_a["item_id"], src_b["item_id"]


def _embedded(html_text: str) -> dict:
    m = re.search(
        r'<script id="qualix-share-data" type="application/json">(.*?)</script>',
        html_text, re.S)
    assert m is not None
    return json.loads(m.group(1))


def test_share_html_self_contained_escaped_and_safe(tmp_path):
    p, _a, _b = _project(tmp_path)
    try:
        result = share.build_share(p, "html", redaction="none", title="Safe <Share>")
        assert result.format == "html"
        assert result.filename.endswith(".html")
        assert result.media_type.startswith("text/html")
        text = result.data.decode("utf-8")
        assert text.startswith("<!doctype html>")
        assert "default-src 'none'" in text
        assert "innerHTML" not in text
        assert "textContent" in text
        # Raw markup from project strings never appears in the HTML document.
        assert "<img src=x onerror=alert(1)>" not in text
        assert "\\u003cimg" in text
        assert "<Share>" not in text  # HTML title escaped
        assert "&lt;Share&gt;" in text
        data = _embedded(text)
        assert data["format"] == "qualix-share-viewer"
        assert data["redaction"] == "none"
        assert data["title"] == "Safe <Share>"
        forbidden = {"settings", "event_log", "ai_prompts", "ai_chat_sessions"}
        assert forbidden.isdisjoint(data.keys())
        assert forbidden.isdisjoint(data["project"].keys())
        assert set(data["project"].keys()) <= {
            "id", "title", "description", "created_at", "modified_at"}
        # Offline only: no external script/style/image URLs in the viewer.
        assert not re.search(r'(?:src|href)\s*=\s*["\']https?://', text)
        before = p.scalar("SELECT COUNT(*) FROM event_log")
        share.build_share(p, "html", redaction="none")
        assert p.scalar("SELECT COUNT(*) FROM event_log") == before
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_share_zip_manifest_redaction_and_determinism(tmp_path):
    p, _a, b = _project(tmp_path)
    try:
        r1 = share.build_share(p, "zip", redaction="consented")
        r2 = share.build_share(p, "zip", redaction="consented")
        assert r1.data == r2.data
        assert r1.media_type == "application/zip"
        assert r1.filename.endswith(".zip")
        zf = zipfile.ZipFile(io.BytesIO(r1.data))
        assert zf.namelist() == ["index.html", "data.json", "manifest.json", "README.txt"]
        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["format"] == "qualix-share-package"
        assert manifest["redaction"] == "consented"
        files = {f["path"]: f for f in manifest["files"]}
        for name in ("index.html", "data.json"):
            payload = zf.read(name)
            assert files[name]["bytes"] == len(payload)
            assert files[name]["sha256"] == hashlib.sha256(payload).hexdigest()
        data_bytes = zf.read("data.json")
        data = json.loads(data_bytes)
        blob = data_bytes.decode("utf-8")
        assert data["redaction"] == "consented"
        assert "SECRET-B" not in blob
        assert "Private B" not in blob
        assert "Trust" in blob
        assert "settings" not in data
        # The zip's index.html embeds the same viewer data.
        embedded = _embedded(zf.read("index.html").decode("utf-8"))
        assert embedded == data
        assert "agent" not in zf.read("README.txt").decode("utf-8").lower()

        # Masked mode runs through the shared masking pipeline.
        masked = share.build_share(p, "zip", redaction="masked")
        mdata = json.loads(zipfile.ZipFile(io.BytesIO(masked.data)).read("data.json"))
        assert mdata["redaction"] == "masked"
        mblob = json.dumps(mdata)
        assert "Alice" not in mblob
        assert "Private B" not in mblob
        # Masked shares keep all sources but pseudonymise their names.
        assert "SECRET-B" in mblob
    finally:
        p.close()


def test_share_api_cli_and_openapi(tmp_path):
    path = tmp_path / "share-api.qlx"
    p, _a, _b = _project(tmp_path, "share-api.qlx")
    p.close()
    client = TestClient(create_app(path))
    r = client.post("/api/v1/share", json={"format": "html", "redaction": "masked"})
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "attachment; filename=" in r.headers["content-disposition"]
    assert "<!doctype html>" in r.text
    z = client.post("/api/share", json={"format": "zip", "redaction": "consented"})
    assert z.status_code == 200, z.text
    assert z.headers["content-type"].startswith("application/zip")
    assert zipfile.ZipFile(io.BytesIO(z.content)).namelist()[0] == "index.html"
    alias = client.post("/api/v1/exports/share", json={"format": "html"})
    assert alias.status_code == 200
    assert client.post("/api/v1/share", json={"format": "bogus"}).status_code == 400
    assert client.post("/api/v1/share", json={}).status_code == 400
    assert client.post("/api/v1/share", json={
        "format": "html", "redaction": "secret"}).status_code == 400
    assert client.post("/api/v1/share", json={
        "format": "html", "unknown": 1}).status_code == 400
    assert client.post("/api/v1/share", json={
        "format": "html", "config": []}).status_code == 400
    assert client.post("/api/v1/share", json={
        "format": "html", "redaction": None}).status_code == 400
    assert client.post("/api/v1/share", json={
        "format": "html", "config": {"redaction": None}}).status_code == 400
    openapi = client.get("/api/v1/openapi.json").json()["paths"]
    assert "/api/v1/share" in openapi
    assert "/api/v1/exports/share" in openapi
    schema = openapi["/api/v1/share"]["post"]["requestBody"]["content"][
        "application/json"]["schema"]
    assert schema["properties"]["format"]["enum"] == ["html", "zip"]
    assert schema["properties"]["redaction"]["enum"] == [
        "none", "masked", "consented"]
    assert "text/html" in openapi["/api/v1/share"]["post"]["responses"]["200"][
        "content"]
    assert "application/zip" in openapi["/api/v1/share"]["post"]["responses"]["200"][
        "content"]

    runner = CliRunner()
    out_html = tmp_path / "share.html"
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "share", "--format", "html",
        "--redaction", "masked", "--out", str(out_html)])
    assert res.exit_code == 0, res.output
    info = json.loads(res.output)
    assert info["format"] == "html" and info["bytes"] == out_html.stat().st_size
    assert "<!doctype html>" in out_html.read_text(encoding="utf-8")
    out_zip = tmp_path / "share.zip"
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "share", "--format", "zip",
        "--redaction", "consented", "--out", str(out_zip)])
    assert res.exit_code == 0, res.output
    assert "data.json" in zipfile.ZipFile(out_zip).namelist()
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "share", "--format", "pdf",
        "--out", str(tmp_path / "bad.html")])
    assert res.exit_code == 1 and "unsupported share format" in res.output
    # Output protection refuses overwriting the project file.
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "share", "--format", "html",
        "--out", str(path)])
    assert res.exit_code == 1



def test_share_memo_provenance_paths_duplicates_and_disclosure(tmp_path):
    # A later consented turn saved from a session that started with a private
    # turn must not carry the earlier turn's prompt/heading text.
    p = Project.create(tmp_path / "turns.qlx", "Turns")
    try:
        a = sources.add_text(p, "A", "Trust public")["item_id"]
        b = sources.add_text(p, "B", "SECRET-B private")["item_id"]
        privacy.create_consent(
            p, participant_code="P1", participant_name="Alice",
            purposes=["quotation"], source_ids=[a])
        privacy.create_consent(
            p, participant_code="P2", participant_name="Bob",
            purposes=["analysis"], source_ids=[b])
        one = ai_chat.send_message(
            p, "Review SECRET-B from Private B", source_ids=[b],
            prompt_id="builtin:text")
        two = ai_chat.send_message(
            p, "Summarize Trust", session_id=one["session"]["id"],
            source_ids=[a])
        ai_chat.save_message_as_memo(
            p, two["session"]["id"], two["message"]["id"],
            name="Public findings")
        z = zipfile.ZipFile(io.BytesIO(
            share.build_share(p, "zip", redaction="consented").data))
        view = json.loads(z.read("data.json"))
        assert "SECRET-B" not in z.read("data.json").decode("utf-8")
        assert [m["name"] for m in view["memos"]] == ["Public findings"]
        # Mixed-source memo excluded when one source is excluded from a share.
        turn = ai_chat.send_message(
            p, "summarize", title="Mixed", source_ids=[a, b],
            prompt_id="builtin:text")
        ai_chat.save_message_as_memo(
            p, turn["session"]["id"], turn["message"]["id"],
            name="Mixed findings")
        masked = json.loads(zipfile.ZipFile(io.BytesIO(share.build_share(
            p, "zip", redaction="masked",
            config={"excluded_source_ids": [b]}).data)).read("data.json"))
        assert "SECRET-B" not in json.dumps(masked)
        assert "Mixed findings" not in [m["name"] for m in masked["memos"]]
        # Codebook-only shares omit source identities.
        only_code = json.loads(zipfile.ZipFile(io.BytesIO(share.build_share(
            p, "zip", config={"blocks": ["codebook"]}).data)).read("data.json"))
        assert only_code["sources"] == []
        assert "SECRET-B" not in json.dumps(only_code)
        # Consented viewer HTML always includes AI-disclosure metric rendering.
        html_text = share.build_share(
            p, "html", redaction="consented").data.decode("utf-8")
        assert "Confirmed by autonomy" in html_text
        assert "suggestions" in html_text
    finally:
        p.close()

    # Masked memo extracts drop private ancestor paths.
    p = Project.create(tmp_path / "memo-path.qlx", "Memo Path")
    try:
        folder = items.create(p, type="folder", name="Family notes")
        x = sources.add_text(p, "X", "public statement",
                             parent_id=folder["id"])["item_id"]
        privacy.create_consent(
            p, participant_code="P01", source_ids=[x],
            purposes=["quotation"])
        memo = memos.create(p, "Memo", "coded memo", parent_id=x)
        coding.code_span(
            p, coding.create_code(p, "Context")["id"], memo["item_id"], 0, 5)
        view = json.loads(zipfile.ZipFile(io.BytesIO(share.build_share(
            p, "zip", redaction="masked").data)).read("data.json"))
        assert view["memos"][0]["path"] == "Memo"
        assert all(e["source_path"] != "Family notes\\X\\Memo"
                   for e in view["extracts"])
        assert any(e.get("source_type") == "memo" for e in view["extracts"])
        for e in view["extracts"]:
            if e.get("source_type") == "memo":
                assert "Family notes" not in (e.get("source_path") or "")
    finally:
        p.close()

    # Same-named sources in different folders stay distinguishable by source_id.
    p = Project.create(tmp_path / "dupes.qlx", "Dupes")
    try:
        f1 = items.create(p, type="folder", name="F1")
        f2 = items.create(p, type="folder", name="F2")
        s1 = sources.add_text(p, "Interview", "one", parent_id=f1["id"])["item_id"]
        s2 = sources.add_text(p, "Interview", "two", parent_id=f2["id"])["item_id"]
        code = coding.create_code(p, "C")["id"]
        coding.code_span(p, code, s1, 0, 3)
        coding.code_span(p, code, s2, 0, 3)
        privacy.create_consent(
            p, participant_code="P1", participant_name="One",
            purposes=["quotation"], source_ids=[s1])
        privacy.create_consent(
            p, participant_code="P2", participant_name="Two",
            purposes=["quotation"], source_ids=[s2])
        view = json.loads(zipfile.ZipFile(io.BytesIO(share.build_share(
            p, "zip", redaction="consented").data)).read("data.json"))
        assert len(view["sources"]) == 2
        sids = {e.get("source_id") for e in view["extracts"]}
        assert sids == {s1, s2}
    finally:
        p.close()
