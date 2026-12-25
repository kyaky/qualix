"""Regression tests for GAP-CODE-01 strict spans and idempotent coding."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from qualix.cli import app as cli_app
from qualix.db import Project
from qualix.services import audit, coding, sources
from qualix.web.app import create_app


@pytest.fixture()
def setup(tmp_path):
    path = tmp_path / "spans.qlx"
    p = Project.create(path, "Spans")
    src = sources.add_text(p, "Interview", "The quota changed after the storm.")
    code = coding.create_code(p, "Quota")
    p.close()
    client = TestClient(create_app(path))
    yield path, client, src["item_id"], code["id"]
    client.close()


def test_api_rejects_overlong_span_without_writes_or_audit(setup):
    path, client, sid, cid = setup
    p = Project.open(path)
    try:
        before_refs = p.scalar("SELECT COUNT(*) FROM coding_references")
        before_events = p.scalar("SELECT COUNT(*) FROM event_log")
    finally:
        p.close()
    r = client.post("/api/v1/references", json={
        "code_id": cid, "source_id": sid, "start_x": 20, "length_x": 50})
    assert r.status_code == 400
    assert "Selection ends at character 70" in r.text
    p = Project.open(path)
    try:
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == before_refs
        assert p.scalar("SELECT COUNT(*) FROM event_log") == before_events
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_api_repeat_coding_is_idempotent_and_allow_duplicate_works(setup):
    path, client, sid, cid = setup
    body = {"code_id": cid, "source_id": sid, "start_x": 4, "length_x": 5}
    first = client.post("/api/v1/references", json=body)
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["duplicate"] is False
    assert first_body["reference"]["coded_text"] == "quota"

    second = client.post("/api/v1/references", json=body)
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert second.json()["reference"]["id"] == first_body["reference"]["id"]

    allowed = client.post("/api/v1/references", json={**body, "allow_duplicate": True})
    assert allowed.status_code == 200
    assert allowed.json()["duplicate"] is False
    assert allowed.json()["reference"]["id"] != first_body["reference"]["id"]

    p = Project.open(path)
    try:
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 2
    finally:
        p.close()


def test_api_rejects_bool_string_and_unknown_coordinates(setup):
    path, client, sid, cid = setup
    base = {"code_id": cid, "source_id": sid, "start_x": 0, "length_x": 5}
    for bad in (
        {**base, "start_x": True},
        {**base, "length_x": "5"},
        {**base, "length_x": 0},
        {**base, "length_x": -2},
        {**base, "unexpected": 1},
    ):
        r = client.post("/api/v1/references", json=bad)
        assert r.status_code == 400, (bad, r.text)


def test_api_rejects_empty_text_source_but_media_coordinates_stay_possible(setup):
    path, client, sid, cid = setup
    p = Project.open(path)
    try:
        empty = sources.add_text(p, "Empty", "")
        media = sources.add_text(p, "Audio", "", subtype="audio")
        from qualix.services import coding as coding_svc
        ok = coding_svc.code_span(p, cid, media["item_id"], 0, 0,
                                  ref_type="entire")
    finally:
        p.close()
    r = client.post("/api/v1/references", json={
        "code_id": cid, "source_id": empty["item_id"],
        "start_x": 0, "length_x": 1})
    assert r.status_code == 400
    assert "no text to code" in r.text
    r = client.post("/api/v1/references", json={
        "code_id": cid, "source_id": media["item_id"],
        "start_x": 0, "length_x": 0, "ref_type": "entire"})
    assert r.status_code == 200, r.text


def test_api_unicode_offsets_are_code_points(setup):
    path, client, _sid, cid = setup
    p = Project.open(path)
    try:
        src = sources.add_text(p, "CJK", "研究 😀 data")
    finally:
        p.close()
    r = client.post("/api/v1/references", json={
        "code_id": cid, "source_id": src["item_id"],
        "start_x": 0, "length_x": 2})
    assert r.status_code == 200, r.text
    assert r.json()["reference"]["coded_text"] == "研究"
    r = client.post("/api/v1/references", json={
        "code_id": cid, "source_id": src["item_id"],
        "start_x": 3, "length_x": 1})
    assert r.status_code == 200, r.text
    assert r.json()["reference"]["coded_text"] == "😀"


def test_coordinate_refs_are_not_clamped_and_repeat_is_idempotent(setup):
    path, client, _sid, cid = setup
    p = Project.open(path)
    try:
        img = sources.add_text(p, "Image", "", subtype="image")
    finally:
        p.close()
    body = {"code_id": cid, "source_id": img["item_id"], "start_x": 1,
            "length_x": 99, "ref_type": "image"}
    first = client.post("/api/v1/references", json=body)
    assert first.status_code == 200, first.text
    assert first.json()["reference"]["length_x"] == 99
    second = client.post("/api/v1/references", json=body)
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert second.json()["reference"]["id"] == first.json()["reference"]["id"]
    bad_type = client.post("/api/v1/references", json={
        **body, "ref_type": "arbitrary"})
    assert bad_type.status_code == 400
    audio = None
    p = Project.open(path)
    try:
        audio = sources.add_text(p, "Audio", "", subtype="audio")
    finally:
        p.close()
    negative = client.post("/api/v1/references", json={
        "code_id": cid, "source_id": audio["item_id"],
        "start_x": -1, "length_x": 2})
    assert negative.status_code == 400


def test_api_rejects_unknown_created_by_instead_of_500(setup):
    _path, client, sid, cid = setup
    for bad_author in ("no-such-user", ""):
        r = client.post("/api/v1/references", json={
            "code_id": cid, "source_id": sid, "start_x": 0, "length_x": 5,
            "created_by": bad_author})
        assert r.status_code == 400
        assert "created_by user not found" in r.text


def test_service_code_span_remains_lenient_for_legacy_importers(setup):
    path, _client, sid, cid = setup
    p = Project.open(path)
    try:
        ref = coding.code_span(p, cid, sid, 20, 999)
        assert ref["start_x"] == 20
        assert ref["length_x"] == len("The quota changed after the storm.") - 20
    finally:
        p.close()


def test_cli_code_rejects_overlong_span_with_friendly_error(setup):
    path, _client, sid, cid = setup
    runner = CliRunner()
    bad = runner.invoke(
        cli_app,
        ["--project", str(path), "--json", "code", "Quota", "Interview", "20", "999"],
        catch_exceptions=False)
    assert bad.exit_code == 1
    assert "Selection ends at character" in bad.output
    assert "Traceback" not in bad.output
    ok = runner.invoke(
        cli_app,
        ["--project", str(path), "--json", "code", "Quota", "Interview", "4", "5"],
        catch_exceptions=False)
    assert ok.exit_code == 0, ok.output
    again = runner.invoke(
        cli_app,
        ["--project", str(path), "--json", "code", "Quota", "Interview", "4", "5"],
        catch_exceptions=False)
    assert again.exit_code == 0, again.output
    assert '"duplicate": true' in again.output
