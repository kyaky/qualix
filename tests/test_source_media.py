"""Source original media streaming, range, privacy and explicit relinking."""

from __future__ import annotations

import json

from starlette.testclient import TestClient

from qualix.constants import SourceFormat
from qualix.db import Project
from qualix.services import audit, logbook, privacy
from qualix.services import sources as sources_svc
from qualix.web.app import create_app

PDF = b"%PDF-1.7\n" + bytes(range(256)) * 40
PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 4096
MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"v" * 2048


def _client(tmp_path):
    path = tmp_path / "media-api.qlx"
    p = Project.create(path, "Media API")
    pdf = sources_svc.add_text(
        p, "paper.pdf", "hello pdf", subtype=SourceFormat.PDF, content=PDF)
    png = sources_svc.add_text(
        p, "photo.png", "hello png", subtype=SourceFormat.PICTURE, content=PNG)
    html = sources_svc.add_text(
        p, "page.html", "hello html", subtype=SourceFormat.HTML,
        content=b"<html><script>alert(1)</script></html>")
    video = sources_svc.add_text(
        p, "clip.mp4", "", subtype=SourceFormat.VIDEO)
    text = sources_svc.add_text(p, "notes.txt", "plain text")
    p.close()
    return TestClient(create_app(path)), {
        "pdf": pdf["item_id"], "png": png["item_id"],
        "html": html["item_id"], "video": video["item_id"],
        "text": text["item_id"],
    }


def test_source_content_headers_ranges_and_formats(tmp_path):
    client, ids = _client(tmp_path)
    base = f"/api/v1/sources/{ids['pdf']}/content"
    r = client.get(base + "?expected_privacy_revision=0")
    assert r.status_code == 200
    assert r.content == PDF
    assert r.headers["content-type"].startswith("application/pdf")
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["accept-ranges"] == "bytes"
    assert "inline" in r.headers["content-disposition"]
    assert "paper.pdf" in r.headers["content-disposition"]

    r = client.get(base + "?expected_privacy_revision=0",
                   headers={"Range": "bytes=0-9"})
    assert r.status_code == 206
    assert r.content == PDF[:10]
    assert r.headers["content-range"] == f"bytes 0-9/{len(PDF)}"
    assert r.headers["content-length"] == "10"

    r = client.get(base, headers={"Range": "bytes=-5"})
    assert r.status_code == 206 and r.content == PDF[-5:]

    r = client.get(base, headers={"Range": "bytes=999999-"})
    assert r.status_code == 416
    assert r.headers["content-range"] == f"bytes */{len(PDF)}"
    assert r.headers["cache-control"] == "no-store"

    # HTML originals are download-only, never served as renderable HTML.
    r = client.get(f"/api/v1/sources/{ids['html']}/content")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/octet-stream")
    assert "attachment" in r.headers["content-disposition"]

    r = client.get(f"/api/v1/sources/{ids['png']}/content")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/png")
    assert "inline" in r.headers["content-disposition"]

    # Revision fence.
    r = client.get(base + "?expected_privacy_revision=9")
    assert r.status_code == 409 and r.headers["cache-control"] == "no-store"
    r = client.get(f"/api/v1/sources/{ids['video']}/content")
    assert r.status_code == 404
    r = client.get(f"/api/v1/sources/{ids['text']}/content")
    assert r.status_code == 404


def test_source_original_relinking_is_validated_undoable_and_not_path_persisted(
        tmp_path, monkeypatch):
    client, ids = _client(tmp_path)
    attach_url = f"/api/v1/sources/{ids['video']}/original"
    # Wrong content type for the declared source format.
    bad = client.post(attach_url, data={"expected_privacy_revision": "0"},
                      files={"file": ("bad.mp4", PDF, "video/mp4")})
    assert bad.status_code == 400
    # Non-media source cannot be relinked through this endpoint.
    text_attach = f"/api/v1/sources/{ids['text']}/original"
    text_res = client.post(text_attach,
                           files={"file": ("notes.txt", b"plain", "text/plain")})
    assert text_res.status_code == 400
    # Privacy revision fence.
    stale = client.post(attach_url, data={"expected_privacy_revision": "7"},
                        files={"file": ("clip.mp4", MP4, "video/mp4")})
    assert stale.status_code == 409
    # Size limit.
    monkeypatch.setenv("QUALIX_MAX_SOURCE_ORIGINAL_BYTES", "5")
    too_big = client.post(attach_url, files={"file": ("clip.mp4", MP4, "video/mp4")})
    assert too_big.status_code == 400
    monkeypatch.delenv("QUALIX_MAX_SOURCE_ORIGINAL_BYTES")

    monkeypatch.setenv("QUALIX_MAX_SOURCE_ORIGINAL_BYTES", str(len(MP4) + 10))
    res = client.post(attach_url, data={"expected_privacy_revision": "0"},
                      files={"file": ("clip.mp4", MP4, "video/mp4")})
    assert res.status_code == 200, res.text
    src = res.json()["source"]
    assert src["original"]["available"] is True
    assert src["original"]["byte_length"] == len(MP4)
    assert src["original"]["container"] == "mp4"
    assert src["original"]["mime_type"] == "video/mp4"
    meta_text = json.dumps(src["metadata"])
    assert "clip.mp4" not in meta_text  # selected filename/path not stored
    assert "original.bin" not in meta_text
    assert src["metadata"]["media"]["origin"] == "relinked"
    p = Project.open(tmp_path / "media-api.qlx")
    try:
        assert sources_svc.get_content(p, ids["video"]) == MP4
        events = [r["event_type"] for r in p.query("SELECT event_type FROM event_log")]
        assert "source.original_attached" in events
        assert p.self_check()["ok"] is True
        # Undo restores the unavailable state; redo restores the media.
        assert audit.undo_last(p)["undone"] is True
        assert sources_svc.get_content(p, ids["video"]) is None
        assert audit.redo_last(p)["redone"] is True
        assert sources_svc.get_content(p, ids["video"]) == MP4
        assert p.self_check()["ok"] is True
    finally:
        p.close()
    r = client.get(f"/api/v1/sources/{ids['video']}/content",
                   headers={"Range": "bytes=0-15"})
    assert r.status_code == 206
    assert r.content == MP4[:16]
    assert r.headers["content-type"].startswith("video/mp4")


def test_withdrawal_invalidates_source_content_requests(tmp_path):
    client, ids = _client(tmp_path)
    p = Project.open(tmp_path / "media-api.qlx")
    try:
        old_rev = logbook.privacy_revision(p)
        privacy.withdraw_sources(p, [ids["pdf"]], reason="withdraw")
        new_rev = logbook.privacy_revision(p)
        assert new_rev > old_rev
    finally:
        p.close()
    r = client.get(f"/api/v1/sources/{ids['pdf']}/content")
    assert r.status_code in (404, 409)
    r = client.get(
        f"/api/v1/sources/{ids['png']}/content?expected_privacy_revision={old_rev}")
    assert r.status_code == 409
