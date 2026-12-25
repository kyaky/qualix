"""Research logbook/diary service, API, CLI, export and privacy tests."""

from __future__ import annotations

import json

import pytest
from starlette.testclient import TestClient

from qualix.db import Project
from qualix.services import audit, coding, logbook, privacy, sources
from qualix.web.app import create_app


def _owner(p: Project) -> str:
    return p.scalar("SELECT id FROM users ORDER BY created_at, id LIMIT 1")


def test_logbook_crud_filters_links_tags_and_audit(tmp_path):
    p = Project.create(tmp_path / "log.qlx", "Logbook")
    try:
        src = sources.add_text(p, "Interview", "trust matters")
        code = coding.create_code(p, "Trust")
        owner = _owner(p)
        created = logbook.create_entry(
            p, title="Coding decision", body="Code trust in context.",
            kind="decision", tags=["Coding", "trust", "coding"],
            links=[src["item_id"], code["id"]], occurred_at="2026-01-02",
            user_id=owner)
        assert created["tags"] == ["Coding", "trust"]
        assert created["occurred_at"] == "2026-01-02T00:00:00Z"
        assert created["created_by"] == owner
        assert logbook.get_entry(p, created["id"])["title"] == "Coding decision"

        second = logbook.create_entry(
            p, title="Reflection", body="Revisit recruitment.",
            kind="reflection", tags=["recruitment"])
        assert second["occurred_at"].endswith("Z")
        entries = logbook.list_entries(p)
        assert [e["id"] for e in entries][0] in (created["id"], second["id"])
        assert len(logbook.list_entries(p, search="revisit")) == 1
        assert len(logbook.list_entries(p, tag="TRUST")) == 1
        assert len(logbook.list_entries(p, linked_item_id=src["item_id"])) == 1
        assert len(logbook.list_entries(p, kind="reflection")) == 1
        assert logbook.list_entries(p, search="zzz") == []
        tags = {t["tag"].casefold(): t["count"]
                for t in logbook.tags_summary(p)}
        assert tags["trust"] == 1 and tags["coding"] == 1

        updated = logbook.update_entry(
            p, created["id"], body="Updated context.",
            tags=["method"], links=[src["item_id"]], user_id=owner)
        assert updated["body"] == "Updated context."
        assert updated["tags"] == ["method"]
        assert updated["links"] == [src["item_id"]]
        assert updated["updated_by"] == owner
        with pytest.raises(ValueError):
            logbook.update_entry(p, created["id"])
        with pytest.raises(KeyError):
            logbook.update_entry(p, "missing", title="x")
        assert logbook.delete_entry(p, second["id"]) is True
        with pytest.raises(KeyError):
            logbook.get_entry(p, second["id"])
        events = [r["event_type"] for r in p.query(
            "SELECT event_type FROM event_log")]
        assert {"logbook.created", "logbook.updated",
                "logbook.deleted"} <= set(events)
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_logbook_validation_and_limits(tmp_path):
    p = Project.create(tmp_path / "log-validation.qlx", "Validation")
    try:
        src = sources.add_text(p, "S", "text")
        for kwargs in (
            {"title": ""}, {"title": "x" * 201}, {"title": "x", "body": 5},
            {"title": "x", "body": "b" * 20001}, {"title": "x", "kind": "bad"},
            {"title": "x", "tags": "not-list"},
            {"title": "x", "tags": [""]},
            {"title": "x", "tags": ["t"] * 21},
            {"title": "x", "links": ["missing-item"]},
            {"title": "x", "occurred_at": "2026-13-01"},
            {"title": "x", "user_id": "missing-user"},
        ):
            with pytest.raises(ValueError):
                logbook.create_entry(p, **kwargs)
        with pytest.raises(ValueError):
            logbook.list_entries(p, kind="bad")
        with pytest.raises(ValueError):
            logbook.list_entries(p, limit=0)
        with pytest.raises(ValueError):
            logbook.list_entries(p, offset=-1)
        ok = logbook.create_entry(
            p, title="Linked", body="", links=[src["item_id"]],
            tags=[" a ", "A", "b"], occurred_at="2026-02-03T04:05:06Z")
        assert ok["tags"] == ["a", "b"]
        assert ok["occurred_at"] == "2026-02-03T04:05:06Z"
    finally:
        p.close()


def test_logbook_api_strict_validation_export_and_openapi(tmp_path):
    path = tmp_path / "log-api.qlx"
    p = Project.create(path, "Log API")
    try:
        src = sources.add_text(p, "S", "text")
        owner = _owner(p)
        p.close()
        client = TestClient(create_app(path))
        r = client.post("/api/logbook", json={
            "title": "API entry", "body": "Body <tag> & text",
            "kind": "note", "tags": ["api"],
            "links": [src["item_id"]], "occurred_at": "2026-03-04",
            "user_id": owner})
        assert r.status_code == 200, r.text
        entry = r.json()["entry"]
        assert entry["title"] == "API entry" and entry["tags"] == ["api"]
        assert client.post("/api/logbook", json={"title": 5}).status_code == 400
        assert client.post("/api/logbook", json={
            "title": "x", "bogus": 1}).status_code == 400
        assert client.get("/api/logbook").json()["count"] == 1
        assert client.get("/api/logbook?search=API").json()["count"] == 1
        assert client.get("/api/logbook?bogus=1").status_code == 400
        assert client.get("/api/logbook?limit=bad").status_code == 400
        assert client.get(f"/api/logbook/{entry['id']}").status_code == 200
        r = client.patch(f"/api/logbook/{entry['id']}",
                         json={"body": "Updated", "user_id": owner})
        assert r.status_code == 200
        assert r.json()["entry"]["body"] == "Updated"
        assert client.patch(f"/api/logbook/{entry['id']}",
                            json={"user_id": ""}).status_code == 400
        r = client.get("/api/logbook/export?format=md")
        assert r.status_code == 200
        assert b"# Logbook" in r.content
        assert "no-store" in r.headers.get("cache-control", "")
        html = client.get("/api/logbook/export?format=html")
        assert html.status_code == 200
        assert b"&lt;tag&gt;" in html.content or b"Updated" in html.content
        js = client.get("/api/logbook/export?format=json")
        assert json.loads(js.content)["entries"][0]["body"] == "Updated"
        assert client.get(
            "/api/logbook/export?format=exe").status_code == 400
        assert client.get("/api/logbook/export").status_code == 400
        assert client.delete(
            f"/api/logbook/{entry['id']}").json()["deleted"] is True
        openapi = client.get("/api/v1/openapi.json").json()["paths"]
        for key in ("/api/v1/logbook", "/api/v1/logbook/{entry_id}",
                    "/api/v1/logbook/export"):
            assert key in openapi
        assert "post" in openapi["/api/v1/logbook"]
        assert "patch" in openapi["/api/v1/logbook/{entry_id}"]
    finally:
        try:
            p.close()
        except Exception:
            pass


def test_logbook_cli_flow_and_errors(tmp_path):
    from typer.testing import CliRunner

    from qualix.cli import app as cli_app

    path = tmp_path / "log-cli.qlx"
    p = Project.create(path, "Log CLI")
    try:
        src = sources.add_text(p, "S", "text")
        uid = _owner(p)
        p.close()
        runner = CliRunner()
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "logbook", "add",
            "--title", "CLI entry", "--body", "hello 中文",
            "--kind", "decision", "--tags", "one,two",
            "--link", src["item_id"], "--user", uid])
        assert res.exit_code == 0, res.output
        entry = json.loads(res.output)["entry"]
        assert entry["tags"] == ["one", "two"]
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "logbook", "list",
            "--tag", "one", "--search", "hello"])
        assert res.exit_code == 0, res.output
        assert len(json.loads(res.output)["entries"]) == 1
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "logbook", "show", entry["id"]])
        assert res.exit_code == 0 and json.loads(res.output)["entry"]["title"] == "CLI entry"
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "logbook", "edit", entry["id"],
            "--title", "Edited", "--tags", "three"])
        assert res.exit_code == 0, res.output
        assert json.loads(res.output)["entry"]["tags"] == ["three"]
        out = tmp_path / "logbook.md"
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "logbook", "export",
            "--format", "md", "--out", str(out)])
        assert res.exit_code == 0, res.output
        assert "Edited" in out.read_text(encoding="utf-8")
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "logbook", "delete", entry["id"]])
        assert res.exit_code == 0, res.output
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "logbook", "show", entry["id"]])
        assert res.exit_code == 1 and "error" in json.loads(res.output)
        res = runner.invoke(cli_app, [
            "--project", str(tmp_path / "missing.qlx"), "--json",
            "logbook", "list"])
        assert res.exit_code == 1 and "error" in json.loads(res.output)
    finally:
        try:
            p.close()
        except Exception:
            pass


def test_logbook_privacy_scrub_and_info_hide(tmp_path):
    path = tmp_path / "log-privacy.qlx"
    p = Project.create(path, "Log privacy")
    try:
        target = sources.add_text(p, "Target", "target text")
        keep = sources.add_text(p, "Keep", "keep text")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Alice Smith",
            purposes=["analysis"], source_ids=[target["item_id"]])
        linked = logbook.create_entry(
            p, title="Alice Smith interview", body="Alice Smith discussed trust.",
            tags=["Alice Smith", "method"], links=[target["item_id"], keep["item_id"]])
        other = logbook.create_entry(
            p, title="Neutral", body="Keep this entry.", tags=["other"],
            links=[keep["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        got = logbook.get_entry(p, linked["id"])
        assert got["title"] == "[redacted]"
        assert got["body"] == "[redacted]"
        assert got["tags"] == ["method"]
        assert got["links"] == [keep["item_id"]]
        assert logbook.get_entry(p, other["id"])["body"] == "Keep this entry."
        assert "Alice Smith" not in json.dumps(p.info())
        assert audit.verify_chain(p)["ok"] is True
        p.close()
        raw = path.read_bytes()
        # After VACUUM/secure_delete the withdrawn text is not in the file.
        assert b"Alice Smith discussed trust" not in raw
    finally:
        try:
            p.close()
        except Exception:
            pass


def test_logbook_optimistic_revision_and_dangling_links(tmp_path):
    from qualix.db import ConflictError
    from qualix.services import items

    p = Project.create(tmp_path / "log-rev.qlx", "Log revisions")
    try:
        src = sources.add_text(p, "S", "text")
        created = logbook.create_entry(
            p, title="Linked", body="b", links=[src["item_id"]])
        assert created["revision"] == 0
        items.delete(p, src["item_id"])
        # Editing an entry whose link was deleted must not fail; the dangling
        # link is retained unless explicitly removed.
        edited = logbook.update_entry(
            p, created["id"], title="Edited", expected_revision=0)
        assert edited["revision"] == 1
        assert edited["links"] == [src["item_id"]]
        with pytest.raises(ConflictError):
            logbook.update_entry(
                p, created["id"], body="stale", expected_revision=0)
        cleared = logbook.update_entry(
            p, created["id"], links=[], expected_revision=1)
        assert cleared["links"] == [] and cleared["revision"] == 2
        with pytest.raises(ValueError):
            logbook.update_entry(
                p, created["id"], body="b", expected_revision=True)
        with pytest.raises(ValueError):
            logbook.update_entry(
                p, created["id"], body="b", expected_revision=-1)
    finally:
        p.close()


def test_logbook_export_all_entries_and_filters(tmp_path):
    p = Project.create(tmp_path / "log-export.qlx", "Log export")
    try:
        for i in range(1001):
            logbook.create_entry(
                p, title=f"Entry {i}", body="body",
                tags=["public" if i == 1000 else "private"],
                occurred_at="2026-01-01")
        data, _, _ = logbook.export_logbook(p, "json")
        assert len(json.loads(data)["entries"]) == 1001
        filtered, _, _ = logbook.export_logbook(p, "json", tag="public")
        payload = json.loads(filtered)["entries"]
        assert len(payload) == 1 and payload[0]["title"] == "Entry 1000"
        with pytest.raises(ValueError):
            logbook.export_logbook(p, "json", kind="bad")
        page0 = logbook.list_entries(p, limit=200)
        page1 = logbook.list_entries(p, limit=200, offset=200)
        assert len(page0) == len(page1) == 200
        assert not ({e["id"] for e in page0} & {e["id"] for e in page1})
        assert logbook.count_entries(p) == 1001
    finally:
        p.close()


def test_logbook_api_pagination_filters_and_revision(tmp_path):
    path = tmp_path / "log-page.qlx"
    p = Project.create(path, "Log page")
    src = sources.add_text(p, "S", "text")
    p.close()
    client = TestClient(create_app(path))
    created = []
    for i, tag in enumerate(("public", "private", "private")):
        r = client.post("/api/logbook", json={
            "title": f"Entry {i}", "tags": [tag],
            "links": [src["item_id"]] if i == 0 else []})
        assert r.status_code == 200, r.text
        created.append(r.json()["entry"])
    page_resp = client.get("/api/logbook?limit=2&offset=0")
    assert page_resp.headers.get("cache-control") == "no-store"
    page = page_resp.json()
    assert page["count"] == 2 and page["total"] == 3 and page["has_more"] is True
    one_resp = client.get(f"/api/logbook/{created[0]['id']}")
    assert one_resp.headers.get("cache-control") == "no-store"
    assert one_resp.json()["privacy_revision"] == 0
    rest = client.get("/api/logbook?limit=2&offset=2").json()
    assert rest["count"] == 1 and rest["total"] == 3 and rest["has_more"] is False
    exp = client.get("/api/logbook/export?format=json&tag=public")
    assert exp.status_code == 200
    assert len(json.loads(exp.content)["entries"]) == 1
    assert client.get(
        "/api/logbook/export?format=json&bogus=1").status_code == 400
    entry = created[0]
    r = client.patch(f"/api/logbook/{entry['id']}", json={
        "title": "Revised", "expected_revision": 0})
    assert r.status_code == 200 and r.json()["entry"]["revision"] == 1
    r = client.patch(f"/api/logbook/{entry['id']}", json={
        "title": "Stale", "expected_revision": 0})
    assert r.status_code == 409
    assert client.patch(f"/api/logbook/{entry['id']}", json={
        "expected_revision": "bad"}).status_code == 400


def test_logbook_privacy_counts_multiple_entries(tmp_path):
    p = Project.create(tmp_path / "log-count.qlx", "Log counts")
    try:
        target = sources.add_text(p, "Target", "target text")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Alice Smith",
            purposes=["analysis"], source_ids=[target["item_id"]])
        entries = [
            logbook.create_entry(
                p, title=f"Alice Smith {i}",
                body="Alice Smith discussed trust.", tags=["method"])
            for i in range(3)
        ]
        privacy.withdraw_consent(p, consent["id"])
        for entry in entries:
            got = logbook.get_entry(p, entry["id"])
            assert got["title"] == "[redacted]" and got["body"] == "[redacted]"
            assert got["revision"] == 1
        from qualix.db import ConflictError
        with pytest.raises(ConflictError):
            logbook.update_entry(
                p, entries[0]["id"], body="Alice Smith discussed trust.")
        counts = privacy.list_tombstones(p)[0]["removed_counts"]
        assert counts["logbook_entries_redacted"] == 3
        assert counts["ai_token_stores_revoked"] == 0
    finally:
        p.close()


def test_logbook_privacy_scrubs_links_to_deleted_derived_items(tmp_path):
    from qualix.services import items

    p = Project.create(tmp_path / "log-derived.qlx", "Log derived links")
    try:
        target = sources.add_text(p, "Target", "target text")
        matrix = items.create(p, type="matrix", name="Saved matrix")
        report = items.create(p, type="report", name="Report")
        consent = privacy.create_consent(
            p, participant_code="P02", participant_name="Bob Jones",
            purposes=["analysis"], source_ids=[target["item_id"]])
        entry = logbook.create_entry(
            p, title="Linked derived", body="Neutral",
            links=[matrix["id"], report["id"]])
        privacy.withdraw_consent(p, consent["id"])
        got = logbook.get_entry(p, entry["id"])
        assert matrix["id"] not in got["links"]
        assert report["id"] in got["links"]  # report item survives (scrubbed)
        assert got["revision"] == 1 and got["redacted"] is True
        counts = privacy.list_tombstones(p)[0]["removed_counts"]
        # Link-only scrub still counts the affected entry.
        assert counts["logbook_entries_redacted"] == 1
    finally:
        p.close()


def test_logbook_zero_source_withdrawal_keeps_derived_links(tmp_path):
    from qualix.services import matrices

    p = Project.create(tmp_path / "log-zero-src.qlx", "Log zero source")
    try:
        src = sources.add_text(p, "Doc", "abcde")
        matrix = matrices.save(
            p, "Sample matrix", config={"scope_ids": [src["item_id"]]})
        consent = privacy.create_consent(
            p, participant_code="P03", participant_name="Carol Lee",
            purposes=["analysis"])
        entry = logbook.create_entry(
            p, title="Methods", body="Neutral", links=[matrix["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        assert matrices.get(p, matrix["item_id"]) is not None
        got = logbook.get_entry(p, entry["id"])
        assert got["links"] == [matrix["item_id"]]
        assert got["revision"] == 0 and got["redacted"] is False
    finally:
        p.close()


def test_logbook_cli_clear_dangling_links_and_filtered_export(tmp_path):
    from typer.testing import CliRunner

    from qualix.cli import app as cli_app
    from qualix.services import items

    path = tmp_path / "log-cli-clear.qlx"
    p = Project.create(path, "Log CLI clear")
    try:
        src = sources.add_text(p, "S", "text")
        src2 = sources.add_text(p, "S2", "text")
        entry = logbook.create_entry(
            p, title="Dangling", links=[src["item_id"]], tags=["public"])
        logbook.create_entry(p, title="Private", tags=["private"])
        items.delete(p, src["item_id"])
        p.close()
        runner = CliRunner()
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "logbook", "edit", entry["id"],
            "--title", "Still editable"])
        assert res.exit_code == 0, res.output
        assert json.loads(res.output)["entry"]["links"] == [src["item_id"]]
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "logbook", "edit", entry["id"],
            "--link", src["item_id"], "--link", src2["item_id"],
            "--expected-revision", "1"])
        assert res.exit_code == 0, res.output
        assert json.loads(res.output)["entry"]["links"] == [
            src["item_id"], src2["item_id"]]
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "logbook", "edit", entry["id"],
            "--clear-links", "--expected-revision", "2"])
        assert res.exit_code == 0, res.output
        assert json.loads(res.output)["entry"]["links"] == []
        out = tmp_path / "public.json"
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "logbook", "export",
            "--format", "json", "--tag", "public", "--out", str(out)])
        assert res.exit_code == 0, res.output
        payload = json.loads(out.read_text(encoding="utf-8"))["entries"]
        assert [e["title"] for e in payload] == ["Still editable"]
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "logbook", "edit", entry["id"],
            "--clear-links", "--link", src["item_id"]])
        assert res.exit_code == 1 and "error" in json.loads(res.output)
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "logbook", "edit", entry["id"],
            "--link", "no-such-item"])
        assert res.exit_code == 1 and "error" in json.loads(res.output)
    finally:
        try:
            p.close()
        except Exception:
            pass


def test_logbook_api_rejects_null_expected_revision(tmp_path):
    p = Project.create(tmp_path / "log-null-rev.qlx", "Log null rev")
    try:
        entry = logbook.create_entry(p, title="Entry")
    finally:
        p.close()
    client = TestClient(create_app(tmp_path / "log-null-rev.qlx"))
    r = client.patch(f"/api/logbook/{entry['id']}",
                     json={"expected_revision": None})
    assert r.status_code == 400


def test_logbook_pending_edit_cannot_restore_withdrawn_name(tmp_path):
    from qualix.db import ConflictError

    p = Project.create(tmp_path / "log-pending.qlx", "Log pending")
    try:
        target = sources.add_text(p, "Target", "target text")
        consent = privacy.create_consent(
            p, participant_code="P04", participant_name="Alice Smith",
            purposes=["analysis"], source_ids=[target["item_id"]])
        entry = logbook.create_entry(p, title="Neutral", body="Original")
        privacy.withdraw_consent(p, consent["id"])
        # Stale client has not reloaded: revision still 0 and it never saw
        # privacy generation 1.  Its pending body must not be accepted.
        with pytest.raises(ConflictError):
            logbook.update_entry(
                p, entry["id"], body="Alice Smith pending edit",
                expected_revision=0)
        with pytest.raises(ConflictError):
            logbook.update_entry(
                p, entry["id"], body="Alice Smith pending edit",
                expected_revision=0, expected_privacy_revision=0)
        fresh = logbook.update_entry(
            p, entry["id"], body="Clean reloaded edit",
            expected_revision=0, expected_privacy_revision=1)
        assert fresh["body"] == "Clean reloaded edit"
        # A pending NEW entry draft is guarded the same way.
        with pytest.raises(ConflictError):
            logbook.create_entry(
                p, title="Draft", body="Alice Smith pending new entry")
        with pytest.raises(ConflictError):
            logbook.create_entry(
                p, title="Draft", body="Alice Smith pending new entry",
                expected_privacy_revision=0)
        created = logbook.create_entry(
            p, title="Fresh", body="Clean new entry",
            expected_privacy_revision=1)
        assert created["body"] == "Clean new entry"
    finally:
        p.close()


def test_logbook_api_privacy_generation_blocks_stale_patch(tmp_path):
    path = tmp_path / "log-stale-api.qlx"
    p = Project.create(path, "Log stale API")
    target = sources.add_text(p, "Target", "target text")
    consent = privacy.create_consent(
        p, participant_code="P05", participant_name="Alice Smith",
        purposes=["analysis"], source_ids=[target["item_id"]])
    entry = logbook.create_entry(p, title="Neutral", body="Original")
    privacy.withdraw_consent(p, consent["id"])
    p.close()
    client = TestClient(create_app(path))
    r = client.get(f"/api/logbook/{entry['id']}").json()
    assert r["privacy_revision"] == 1
    stale = client.patch(f"/api/logbook/{entry['id']}", json={
        "body": "Alice Smith pending", "expected_revision": 0,
        "expected_privacy_revision": 0})
    assert stale.status_code == 409
    missing = client.patch(f"/api/logbook/{entry['id']}", json={
        "body": "Alice Smith pending", "expected_revision": 0})
    assert missing.status_code == 409
    fresh = client.patch(f"/api/logbook/{entry['id']}", json={
        "body": "Fresh edit", "expected_revision": 0,
        "expected_privacy_revision": 1})
    assert fresh.status_code == 200 and fresh.json()["entry"]["body"] == "Fresh edit"
    assert client.post("/api/logbook", json={
        "title": "Draft", "body": "Alice Smith pending"}).status_code == 409
    assert client.post("/api/logbook", json={
        "title": "Draft", "body": "Alice Smith pending",
        "expected_privacy_revision": 0}).status_code == 409
    created = client.post("/api/logbook", json={
        "title": "Fresh", "body": "Clean",
        "expected_privacy_revision": 1})
    assert created.status_code == 200, created.text


def test_logbook_openapi_export_parameters_and_content(tmp_path):
    path = tmp_path / "log-openapi.qlx"
    p = Project.create(path, "Log openapi")
    p.close()
    client = TestClient(create_app(path))
    op = client.get("/api/v1/openapi.json").json()["paths"][
        "/api/v1/logbook/export"]["get"]
    params = {x["name"]: x for x in op["parameters"]}
    assert params["format"]["required"] is True
    assert set(params["format"]["schema"]["enum"]) == {"md", "html", "json", "pdf"}
    for name in ("search", "tag", "link", "kind"):
        assert params[name]["in"] == "query"
    assert "application/json" in op["responses"]["200"]["content"]
    assert "text/markdown" in op["responses"]["200"]["content"]
    assert "text/html" in op["responses"]["200"]["content"]
    assert "application/pdf" in op["responses"]["200"]["content"]
    assert "400" in op["responses"]
    patch_schema = client.get("/api/v1/openapi.json").json()["paths"][
        "/api/v1/logbook/{entry_id}"]["patch"]
    assert "expected_privacy_revision" in patch_schema["requestBody"][
        "content"]["application/json"]["schema"]["properties"]


def test_logbook_cli_post_withdrawal_requires_explicit_generation(tmp_path):
    from typer.testing import CliRunner

    from qualix.cli import app as cli_app

    path = tmp_path / "log-cli-gen.qlx"
    p = Project.create(path, "Log CLI gen")
    target = sources.add_text(p, "Target", "target text")
    consent = privacy.create_consent(
        p, participant_code="P06", participant_name="Alice Smith",
        purposes=["analysis"], source_ids=[target["item_id"]])
    entry = logbook.create_entry(p, title="Neutral", body="Original")
    privacy.withdraw_consent(p, consent["id"])
    p.close()
    runner = CliRunner()
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "logbook", "edit", entry["id"],
        "--body", "Alice Smith pending"])
    assert res.exit_code == 1 and "privacy revision" in json.loads(res.output)["error"]
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "logbook", "edit", entry["id"],
        "--body", "Clean", "--expected-privacy-revision", "1"])
    assert res.exit_code == 0, res.output
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "logbook", "add",
        "--title", "Draft", "--body", "Alice Smith pending"])
    assert res.exit_code == 1 and "privacy revision" in json.loads(res.output)["error"]
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "logbook", "add",
        "--title", "Clean new", "--expected-privacy-revision", "1"])
    assert res.exit_code == 0, res.output


def test_logbook_snapshot_consistency_during_concurrent_withdrawal(tmp_path):
    from unittest.mock import patch

    path = tmp_path / "log-snapshot.qlx"
    p = Project.create(path, "Log snapshot")
    try:
        target = sources.add_text(p, "Target", "target text")
        consent = privacy.create_consent(
            p, participant_code="P07", participant_name="Alice Smith",
            purposes=["analysis"], source_ids=[target["item_id"]])
        entry = logbook.create_entry(
            p, title="Alice Smith note", body="Alice Smith body")
        orig_list = logbook.list_entries

        def list_then_withdraw(project, *args, **kwargs):
            result = orig_list(project, *args, **kwargs)
            p2 = Project.open(path)
            try:
                privacy.withdraw_consent(p2, consent["id"])
            finally:
                p2.close()
            return result

        with patch.object(logbook, "list_entries", list_then_withdraw):
            page = logbook.snapshot_page(p)
        # Entries and generation come from one pre-withdrawal snapshot: the
        # returned old title must not be paired with the new generation.
        assert page["entries"][0]["title"] == "Alice Smith note"
        assert page["privacy_revision"] == 0
        late = logbook.snapshot_entry(p, entry["id"])
        assert late["entry"]["title"] == "[redacted]"
        assert late["privacy_revision"] == 1
    finally:
        p.close()


def test_logbook_draft_started_at_fences_withdrawal_timeline(tmp_path):
    from datetime import datetime, timedelta, timezone
    from qualix.db import ConflictError

    p = Project.create(tmp_path / "log-timeline.qlx", "Log timeline")
    try:
        target = sources.add_text(p, "Target", "target text")
        consent = privacy.create_consent(
            p, participant_code="P08", participant_name="Alice Smith",
            purposes=["analysis"], source_ids=[target["item_id"]])
        entry = logbook.create_entry(p, title="Neutral", body="Original")
        privacy.withdraw_consent(p, consent["id"])
        changed_raw = logbook.privacy_changed_at(p)
        assert changed_raw is not None
        changed = datetime.fromisoformat(changed_raw.replace("Z", "+00:00"))
        before = (changed - timedelta(seconds=1)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ")
        after = (changed + timedelta(seconds=1)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ")
        # A draft begun before the withdrawal is rejected even when it later
        # presents the current privacy generation.
        with pytest.raises(ConflictError):
            logbook.update_entry(
                p, entry["id"], body="Alice Smith pending",
                expected_revision=0, expected_privacy_revision=1,
                draft_started_at=before)
        with pytest.raises(ConflictError):
            logbook.create_entry(
                p, title="Alice Smith pending", expected_privacy_revision=1,
                draft_started_at=changed_raw)
        # A fresh draft begun after the withdrawal is accepted without relying
        # on generation state, and edits still bump revision.
        edited = logbook.update_entry(
            p, entry["id"], body="Fresh after withdrawal",
            expected_revision=0, draft_started_at=after)
        assert edited["body"] == "Fresh after withdrawal"
        created = logbook.create_entry(
            p, title="Fresh new", draft_started_at=after)
        assert created["title"] == "Fresh new"
        with pytest.raises(ValueError):
            logbook.create_entry(
                p, title="Bad", draft_started_at="2026-01-01")
        with pytest.raises(ValueError):
            logbook.update_entry(
                p, created["id"], title="Bad", draft_started_at=5)
    finally:
        p.close()


def test_logbook_rejects_writes_until_privacy_cutoff_finalizes(tmp_path):
    from datetime import datetime, timedelta
    from unittest.mock import patch
    from qualix.db import ConflictError
    from qualix.services import privacy_purge

    p = Project.create(tmp_path / "log-cutoff.qlx", "Log cutoff")
    try:
        target = sources.add_text(p, "Target", "target text")
        consent = privacy.create_consent(
            p, participant_code="P09", participant_name="Alice Smith",
            purposes=["analysis"], source_ids=[target["item_id"]])
        entry = logbook.create_entry(p, title="Neutral", body="Original")
        # Simulate the post-commit finalizer failing/delaying so the cutoff
        # remains pending while a racing client submits a draft.
        with patch.object(privacy_purge, "_stamp_privacy_changed",
                          side_effect=RuntimeError("delayed")):
            privacy.withdraw_consent(p, consent["id"])
        pre = p.settings()
        assert pre.get("privacy_cutoff_pending") is True
        changed = datetime.fromisoformat(
            pre["privacy_changed_at"].replace("Z", "+00:00"))
        draft_stamp = (changed + timedelta(microseconds=1)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ")
        # If a purge commits after this request's preflight, the under-lock
        # pending check rejects rather than trusting the provisional cutoff.
        with patch.object(logbook, "finalize_privacy_cutoff",
                          lambda _project: None):
            with pytest.raises(ConflictError, match="finalizing"):
                logbook.create_entry(
                    p, title="Alice Smith pending",
                    draft_started_at=draft_stamp)
        with pytest.raises(ConflictError):
            logbook.create_entry(
                p, title="Alice Smith pending", draft_started_at=draft_stamp)
        # The racing write finalized the cutoff; retrying with a fresh draft
        # timestamp after finalization succeeds.
        assert p.settings()["privacy_cutoff_pending"] is False
        fresh = logbook.create_entry(
            p, title="Fresh", draft_started_at=utc_future())
        assert fresh["title"] == "Fresh"
    finally:
        p.close()


def utc_now_micro() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def test_logbook_api_finalizes_cutoff_outside_request_transaction(tmp_path):
    from unittest.mock import patch
    from qualix.db import ConflictError  # noqa: F401
    from qualix.services import privacy_purge

    path = tmp_path / "log-api-cutoff.qlx"
    p = Project.create(path, "Log API cutoff")
    target = sources.add_text(p, "Target", "target text")
    consent = privacy.create_consent(
        p, participant_code="P10", participant_name="Alice Smith",
        purposes=["analysis"], source_ids=[target["item_id"]])
    entry = logbook.create_entry(p, title="Neutral", body="Original")
    with patch.object(privacy_purge, "_stamp_privacy_changed",
                      side_effect=RuntimeError("delayed")):
        privacy.withdraw_consent(p, consent["id"])
    assert p.settings()["privacy_cutoff_pending"] is True
    pre = p.settings()["privacy_changed_at"]
    p.close()
    client = TestClient(create_app(path))
    stale = client.patch(f"/api/logbook/{entry['id']}", json={
        "body": "Alice Smith pending", "expected_revision": 0,
        "expected_privacy_revision": 1, "draft_started_at": pre})
    assert stale.status_code == 409
    # The finalization committed outside the request transaction, so a fresh
    # retry works and the cutoff is no longer stuck pending.
    fresh = client.patch(f"/api/logbook/{entry['id']}", json={
        "body": "Fresh edit", "expected_revision": 0,
        "draft_started_at": utc_future()})
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["entry"]["body"] == "Fresh edit"
    assert client.get(f"/api/logbook/{entry['id']}").json()[
        "entry"]["body"] == "Fresh edit"


def utc_future() -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) + timedelta(seconds=1)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ")
