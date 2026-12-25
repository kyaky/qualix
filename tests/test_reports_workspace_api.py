"""API contract for the React Reports workspace."""

from __future__ import annotations

from qualix.db import Project
from qualix.services import coding, sources


def test_reports_workspace_http_contract(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    path = tmp_path / "reports-ui.qlx"
    p = Project.create(path, "Reports UI")
    try:
        src = sources.add_text(p, "Interview", "The quota changed after the storm.")
        code = coding.create_code(p, "Quota")
        coding.code_span(p, code["id"], src["item_id"], 4, 5)
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.get("/api/v1/reports/summary")
        assert r.status_code == 200, r.text
        summary = r.json()
        assert "markdown" in summary and "data" in summary
        assert "Quota" in summary["markdown"] or summary["data"]
        assert summary["privacy_revision"] == 0

        r = client.get("/api/v1/reports")
        assert r.status_code == 200
        assert r.json() == {"reports": [], "privacy_revision": 0}

        r = client.post("/api/v1/reports", json={
            "name": "Synthesis report",
            "format": "markdown",
            "config": {"blocks": ["summary", "codebook", "extracts"],
                       "redaction": "masked"},
        })
        assert r.status_code == 200, r.text
        report = r.json()["report"]
        rid = report["item_id"]
        assert report["format"] == "markdown"
        assert report["template"] == "project_summary"

        r = client.get("/api/v1/reports")
        rows = r.json()["reports"]
        assert [x["name"] for x in rows] == ["Synthesis report"]
        assert rows[0]["item_id"] == rid
        assert rows[0]["format"] == "markdown"

        r = client.get(f"/api/v1/reports/{rid}")
        assert r.status_code == 200, r.text
        detail = r.json()["report"]
        assert detail["name"] == "Synthesis report"
        assert "Quota" in detail["content"]
        assert r.json()["privacy_revision"] == 0

        r = client.get("/api/v1/reports/missing-report")
        assert r.status_code == 404

        r = client.delete(f"/api/v1/items/{rid}")
        assert r.status_code == 200, r.text
        r = client.get("/api/v1/reports")
        assert r.json()["reports"] == []
    finally:
        client.close()
