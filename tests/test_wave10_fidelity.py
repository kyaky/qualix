"""Native fidelity guards: protected projects and imported matrix capabilities."""

from __future__ import annotations

from starlette.testclient import TestClient

from qualix.db import Project
from qualix.importers.legacy_project import import_legacy_export
from qualix.services import matrices as matrices_svc
from qualix.web.app import create_app


def _minimal_payload(*, project=None, items=None, matrices=None):
    return {
        "project": project or [{"Title": "Fidelity"}],
        "users": [], "items": items or [], "sources": [],
        "roles": [], "coding_references": [], "links": [],
        "queries": [], "matrices": matrices or [], "categories": [],
        "search_folders": [], "framework_matrices": [],
        "datasets": [], "media": [],
    }


def test_password_protected_native_project_is_refused_without_writes(tmp_path):
    p = Project.create(tmp_path / "protected.qlx", "Protected")
    try:
        before_items = p.scalar("SELECT COUNT(*) FROM items")
        payload = _minimal_payload(
            project=[{"Title": "Secret", "ReadPassword": "hash",
                      "WritePassword": "hash"}],
            items=[{"Id": "11111111-1111-4111-8111-111111111111",
                    "TypeId": 16, "Name": "code"}])
        try:
            import_legacy_export(p, payload)
            raise AssertionError("expected password-protected refusal")
        except ValueError as exc:
            assert "password-protected" in str(exc)
        assert p.scalar("SELECT COUNT(*) FROM items") == before_items
        assert p.info()["title"] == "Protected"
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_imported_legacy_matrix_is_non_executable_and_explicit(tmp_path):
    p = Project.create(tmp_path / "matrix.qlx", "Matrix")
    mid = "22222222-2222-4222-8222-222222222222"
    try:
        rep = import_legacy_export(p, _minimal_payload(
            items=[{"Id": mid, "TypeId": 17, "Name": "Imported matrix"}],
            matrices=[{"Item_Id": mid, "Options": "<Options/>",
                       "Layout": "<Layout/>", "Data": "<Data/>"}]))
        assert rep["matrices"] == 1
        saved = matrices_svc.list_saved(p)
        row = next(r for r in saved if r["item_id"] == mid)
        assert row["executable"] is False
        assert row["execution_reason"] == "legacy_options_unsupported"
        listed = next(r for r in matrices_svc.list_matrices(p)
                      if r["item_id"] == mid)
        assert listed["executable"] is False
        assert listed["execution_reason"] == "legacy_options_unsupported"
        try:
            matrices_svc.rerun(p, mid)
            raise AssertionError("expected legacy matrix refusal")
        except ValueError as exc:
            assert "legacy_options_unsupported" in str(exc)
    finally:
        p.close()
    client = TestClient(create_app(tmp_path / "matrix.qlx"))
    assert client.get(f"/api/v1/matrices/{mid}").status_code == 400
    assert client.get(f"/api/v1/matrices/{mid}/cell?row=0&col=0").status_code == 400
    listed_api = client.get("/api/v1/matrices").json()["matrices"]
    assert next(r for r in listed_api if r["item_id"] == mid)["executable"] is False


def test_qdpx_loss_report_preflight_accepts_redaction(tmp_path):
    p = Project.create(tmp_path / "loss.qlx", "Loss")
    p.close()
    client = TestClient(create_app(tmp_path / "loss.qlx"))
    for redaction in ("none", "masked", "consented"):
        r = client.get(f"/api/v1/qdpx/loss-report?redaction={redaction}")
        assert r.status_code == 200
        assert r.json()["redaction"] == redaction
        assert "items" in r.json()
    assert client.get("/api/v1/qdpx/loss-report?redaction=bad").status_code == 400
    assert client.get("/api/v1/qdpx/loss-report?extra=1").status_code == 400
