"""GAP-CBOOK-01 API/CLI integration tests."""

from __future__ import annotations

import json

from starlette.testclient import TestClient
from typer.testing import CliRunner

from qualix.cli import app as cli_app
from qualix.db import Project
from qualix.services import audit, coding, framework, items, sources
from qualix.web.app import create_app


def test_codebook_preview_delete_api_and_undo(tmp_path):
    path = tmp_path / "cb-api.qlx"
    p = Project.create(path, "CB API")
    src = sources.add_text(p, "Interview", "alpha beta gamma")
    code = coding.create_code(p, "Theme")
    other = coding.create_code(p, "Other")
    coding.code_span(p, code["id"], src["item_id"], 0, 5)
    fw = framework.create(p, "FW", row_ids=[src["item_id"]],
                          column_ids=[code["id"], other["id"]])
    framework.set_summary(p, fw["item_id"], src["item_id"], code["id"], "S")
    p.close()

    client = TestClient(create_app(path))
    try:
        deps = client.get(f"/api/v1/codes/{code['id']}/dependencies")
        assert deps.status_code == 200
        assert deps.json()["counts"]["references"] == 1
        assert deps.json()["details"]["framework_matrices"]

        prev = client.post("/api/v1/codebook/delete/preview", json={
            "code_id": code["id"], "strategy": "delete_subtree"})
        assert prev.status_code == 200, prev.text
        body = prev.json()
        assert body["can_delete"] is True
        assert body["counts"]["references"] == 1
        assert body["fingerprint"]

        # Unknown fields rejected.
        bad = client.post("/api/v1/codebook/delete/preview", json={
            "code_id": code["id"], "nope": True})
        assert bad.status_code == 400

        # Stale fingerprint is a 409 and writes nothing.
        r = client.delete(
            f"/api/v1/codes/{code['id']}?fingerprint=deadbeef")
        assert r.status_code == 409
        assert "fingerprint" in r.json()["error"]

        r = client.delete(
            f"/api/v1/codes/{code['id']}?fingerprint={body['fingerprint']}")
        assert r.status_code == 200, r.text
        assert r.json()["deleted"] is True
        assert r.json()["strategy"] == "delete_subtree"
        assert client.get(f"/api/v1/codes/{code['id']}/dependencies").status_code == 404

        # Full framework still opens through the API and Undo restores.
        fw_view = client.get(f"/api/v1/frameworks/{fw['item_id']}")
        assert fw_view.status_code == 200, fw_view.text
        assert [c["id"] for c in fw_view.json()["columns"]] == [other["id"]]
        assert client.post("/api/v1/undo").json()["undone"] is True
        fw_view = client.get(f"/api/v1/frameworks/{fw['item_id']}").json()
        assert {c["id"] for c in fw_view["columns"]} == {code["id"], other["id"]}
        assert fw_view["cells"][f"{src['item_id']}|{code['id']}"]["summary"] == "S"

        # Generic item DELETE delegates to the code-safe path.
        r = client.delete(f"/api/v1/items/{code['id']}")
        assert r.status_code == 200, r.text
        assert r.json()["strategy"] == "delete_subtree"
    finally:
        client.close()

    p = Project.open(path)
    try:
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_codebook_autonomy_block_api_and_cli_dry_run(tmp_path):
    from typer.testing import CliRunner

    path = tmp_path / "cb-cli.qlx"
    p = Project.create(path, "CB CLI")
    code = coding.create_code(p, "Blocked Theme")
    p.update_settings(ai={"enabled": True, "autonomy": {
        "mode": "cruise", "policy": {"denied_code_ids": [code["id"]]}}})
    p.close()

    client = TestClient(create_app(path))
    try:
        preview = client.post("/api/v1/codebook/delete/preview", json={
            "code_id": code["id"]}).json()
        assert preview["can_delete"] is False
        r = client.delete(f"/api/v1/codes/{code['id']}")
        assert r.status_code == 409
        assert "dependency_blocked" in r.json()["error"]
        r = client.delete(
            f"/api/v1/codes/{code['id']}?update_autonomy_policy=true")
        assert r.status_code == 200, r.text
        assert r.json()["ai_autonomy_cleaned"]["denied_code_ids"] == [code["id"]]
        assert any(w == "allowed_list_now_unrestricted"
                   for w in r.json().get("warnings") or []) is False
    finally:
        client.close()

    # CLI dry-run on a fresh project with a code reference.
    path2 = tmp_path / "cb-cli2.qlx"
    p = Project.create(path2, "CB CLI 2")
    src = sources.add_text(p, "S", "alpha beta")
    c = coding.create_code(p, "CLI Theme")
    coding.code_span(p, c["id"], src["item_id"], 0, 5)
    p.close()
    runner = CliRunner()
    res = runner.invoke(cli_app, [
        "--project", str(path2), "--json", "codebook", "delete", c["id"],
        "--strategy", "delete_subtree", "--dry-run"])
    assert res.exit_code == 0, res.output
    preview = json.loads(res.output)
    assert preview["counts"]["references"] == 1
    p = Project.open(path2)
    try:
        assert items.get(p, c["id"]) is not None
    finally:
        p.close()
    res = runner.invoke(cli_app, [
        "--project", str(path2), "--json", "codebook", "delete", c["id"]])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["deleted"] is True
    res = runner.invoke(cli_app, [
        "--project", str(path2), "codebook", "dependencies", c["id"]])
    assert res.exit_code != 0
