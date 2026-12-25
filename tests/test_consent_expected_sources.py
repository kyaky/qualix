"""Withdrawal dialog snapshot guard: concurrent consent links must 409."""

from __future__ import annotations

from starlette.testclient import TestClient

from qualix.db import Project
from qualix.services import privacy, sources
from qualix.web.app import create_app


def test_withdraw_expected_sources_guard(tmp_path):
    path = tmp_path / "expected.qlx"
    p = Project.create(path, "Expected sources")
    try:
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Pat",
            purposes=["sharing"])
        src = sources.add_text(p, "Interview", "sensitive transcript")
        # Another client links the source after the dialog snapshot.
        privacy.link_sources(p, consent["id"], [src["item_id"]])
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.post(f"/api/v1/privacy/consents/{consent['id']}/withdraw", json={
            "reason": "withdrawn", "expected_source_ids": []})
        assert r.status_code == 409, r.text
        assert "changed" in r.json()["error"]
        # Nothing purged by the refused withdrawal.
        r = client.get(f"/api/v1/sources/{src['item_id']}")
        assert r.status_code == 200, r.text
        # With the refreshed snapshot the withdrawal pruges as confirmed.
        r = client.post(f"/api/v1/privacy/consents/{consent['id']}/withdraw", json={
            "reason": "withdrawn", "expected_source_ids": [src["item_id"]]})
        assert r.status_code == 200, r.text
        assert src["item_id"] in r.json()["purged_source_ids"]
    finally:
        pass


def test_withdraw_expected_cases_guard(tmp_path):
    from qualix.services import cases

    path = tmp_path / "expected-cases.qlx"
    p = Project.create(path, "Expected cases")
    try:
        consent = privacy.create_consent(
            p, participant_code="P02", purposes=["sharing"])
        case = cases.create_case(p, "Pat")
        # Another client links the case after the dialog showed zero cases.
        privacy.link_cases(p, consent["id"], [case["id"]])
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.post(
            f"/api/v1/privacy/consents/{consent['id']}/withdraw", json={
                "reason": "withdrawn", "expected_source_ids": [],
                "expected_case_ids": []})
        assert r.status_code == 409, r.text
        assert "changed" in r.json()["error"]
        r = client.get("/api/v1/cases")
        assert r.status_code == 200, r.text
        assert any(row["item"]["id"] == case["id"]
                   for row in r.json()["cases"])
        r = client.post(
            f"/api/v1/privacy/consents/{consent['id']}/withdraw", json={
                "reason": "withdrawn", "expected_source_ids": [],
                "expected_case_ids": [case["id"]]})
        assert r.status_code == 200, r.text
    finally:
        pass
