"""API contract for the React QDPX import/export workspace."""

from __future__ import annotations

import io
import zipfile

from qualix.db import Project
from qualix.services import cases, coding, qdpx, sources


def test_qdpx_workspace_http_contract(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    path = tmp_path / "qdpx-ui.qlx"
    p = Project.create(path, "QDPX UI")
    try:
        src = sources.add_text(p, "Interview", "The quota changed.")
        case = cases.create_case(p, "Ken")
        cases.link_sources(p, case["id"], [src["item_id"]])
        code = coding.create_code(p, "Quota")
        coding.code_span(p, code["id"], src["item_id"], 4, 5)
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.get("/api/v1/qdpx/loss-report")
        assert r.status_code == 200, r.text
        report = r.json()
        assert report["format"].startswith("QDPX")
        assert report["privacy_revision"] == 0
        assert "items" in report and "total_count" in report

        r = client.post("/api/v1/qdpx/export", json={"redaction": "masked"})
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("application/zip")
        assert "attachment" in r.headers["content-disposition"]
        assert r.headers["x-qdpx-redaction"] == "masked"
        # Redacted exports use a neutral filename (project title must not leak).
        assert "QDPX_UI" not in r.headers["content-disposition"]
        assert "qualix-export.qdpx" in r.headers["content-disposition"]
        assert r.content[:2] == b"PK"
        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            names = set(zf.namelist())
            assert "project.qde" in names
            assert "qualix-loss-report.json" in names
            xml = zf.read("project.qde").decode("utf-8")
            assert "QDPX UI" in xml

        r = client.post("/api/v1/qdpx/export", json={"redaction": "bogus"})
        assert r.status_code == 400, r.text

        # Import into the existing non-empty project requires merge.
        r = client.post("/api/v1/qdpx/import",
                        files={"file": ("upload.qdpx", b"bad", "application/zip")},
                        data={"merge": "true", "duplicate_policy": "skip"})
        assert r.status_code == 400, r.text

        exported = client.post("/api/v1/qdpx/export",
                               json={"redaction": "none"}).content
        r = client.post("/api/v1/qdpx/import",
                        files={"file": ("upload.qdpx", exported, "application/zip")},
                        data={"merge": "true", "duplicate_policy": "skip"})
        assert r.status_code == 200, r.text
        result = r.json()
        assert isinstance(result, dict)
        assert result.get("losses") is not None or result.get("counts") is not None

        r = client.post("/api/v1/qdpx/import", files={
            "file": ("upload.qdpx", exported, "application/zip")})
        assert r.status_code == 400, r.text
        r = client.post("/api/v1/qdpx/import", json={"path": 42, "merge": True})
        assert r.status_code == 400, r.text
    finally:
        client.close()
