"""Regression tests for acceptance gaps in coding/codebook (GAP-CODE-03/05,
GAP-CBOOK-05/06)."""

from __future__ import annotations

import json

from starlette.testclient import TestClient

from qualix.db import Project
from qualix.services import (
    audit,
    coding,
    framework,
    matrices,
    saved_queries,
    sources,
)
from qualix.web.app import create_app

TEXT = "The quick brown fox jumps over the lazy dog near the river."


def _client(path):
    return TestClient(create_app(path))


def test_coding_actions_update_recent_codes(tmp_path):
    path = tmp_path / "recents.qlx"
    p = Project.create(path, "Recents")
    src = sources.add_text(p, "Interview", TEXT)
    a = coding.create_code(p, "Alpha")
    b = coding.create_code(p, "Beta")
    sid = src["item_id"]
    p.close()

    c = _client(path)
    try:
        r = c.post("/api/v1/references", json={
            "code_id": a["id"], "source_id": sid,
            "start_x": 4, "length_x": 5})
        assert r.status_code == 200, r.text
        prefs = c.get("/api/v1/coding/prefs").json()
        assert [x["code_id"] for x in prefs["recent"]] == [a["id"]]
        assert prefs["last_code_id"] == a["id"]

        # A duplicate coding call (created=false) must not bump use_count.
        use_before = prefs["recent"][0]["use_count"]
        r = c.post("/api/v1/references", json={
            "code_id": a["id"], "source_id": sid,
            "start_x": 4, "length_x": 5})
        assert r.status_code == 200 and r.json()["duplicate"] is True
        prefs = c.get("/api/v1/coding/prefs").json()
        assert prefs["recent"][0]["use_count"] == use_before

        r = c.post("/api/v1/references/batch", json={
            "code_ids": [b["id"]], "source_id": sid,
            "start_x": 10, "length_x": 3})
        assert r.status_code == 200, r.text
        prefs = c.get("/api/v1/coding/prefs").json()
        assert b["id"] in {x["code_id"] for x in prefs["recent"]}

        r = c.post("/api/v1/references/in-vivo", json={
            "name": "River theme", "source_id": sid,
            "start_x": 48, "length_x": 5})
        assert r.status_code == 200, r.text
        created = r.json()["code"]["id"]
        assert r.json()["code_created"] is True
        prefs = c.get("/api/v1/coding/prefs").json()
        assert created in {x["code_id"] for x in prefs["recent"]}
        assert prefs["last_code_id"] == created
        # Undo removes the coding action; recents are preferences (not rolled
        # back) and remain readable.
        assert c.post("/api/v1/undo").json()["undone"] is True
        assert c.get(f"/api/v1/codes/{created}").status_code == 404
        assert audit.verify_chain(Project.open(path))["ok"]
    finally:
        c.close()


def test_in_vivo_reuse_existing_sibling_and_options(tmp_path):
    path = tmp_path / "invivo.qlx"
    p = Project.create(path, "In vivo")
    src = sources.add_text(p, "Interview", "The river matters to residents.")
    cat = coding.create_code(p, "Topics", role="category")
    elsewhere = coding.create_code(p, "Shared name")
    p.close()
    sid = src["item_id"]
    body = {"name": "river matters", "source_id": sid,
            "start_x": 4, "length_x": 13}

    c = _client(path)
    try:
        first = c.post("/api/v1/references/in-vivo", json=body)
        assert first.status_code == 200, first.text
        assert first.json()["code_created"] is True
        code_id = first.json()["code"]["id"]

        second = c.post("/api/v1/references/in-vivo", json=body)
        assert second.status_code == 200, second.text
        data = second.json()
        assert data["code"]["id"] == code_id
        assert data["code_created"] is False
        assert data["created_count"] == 0
        assert data["duplicate_count"] == 1
        p2 = Project.open(path)
        try:
            assert p2.scalar(
                "SELECT COUNT(*) FROM items WHERE type = 'code' AND name = ?",
                ("river matters",)) == 1
        finally:
            p2.close()

        # reuse_existing=false restores the duplicate-name conflict.
        p3 = Project.open(path)
        p3.close()
        bad = c.post("/api/v1/references/in-vivo", json={
            **body, "reuse_existing": False})
        assert bad.status_code == 409 and "code_name_duplicate" in bad.text
        assert c.post("/api/v1/references/in-vivo", json={
            **body, "reuse_existing": "no"}).status_code == 400

        # A category with the same name is never reused.
        cat_body = {"name": "Topics", "source_id": sid,
                    "start_x": 4, "length_x": 5}
        r = c.post("/api/v1/references/in-vivo", json=cat_body)
        assert r.status_code == 409 and "code_is_category" in r.text
        # A theme with the same name elsewhere yields a warning path.
        warn = c.post("/api/v1/references/in-vivo", json={
            "name": "Shared name", "source_id": sid,
            "start_x": 4, "length_x": 5,
            "parent_id": cat["id"]})
        assert warn.status_code == 200, warn.text
        codes = [w.get("code") for w in warn.json().get("warnings", [])]
        assert "similar_code_elsewhere" in codes
        assert elsewhere["id"] not in (code_id, warn.json()["code"]["id"])
    finally:
        c.close()


def test_merge_rewrites_dependents_and_undo_restores(tmp_path):
    path = tmp_path / "merge.qlx"
    p = Project.create(path, "Merge deps")
    src = sources.add_text(p, "Interview", TEXT)
    a = coding.create_code(p, "Theme A")
    b = coding.create_code(p, "Theme B")
    coding.assign_reference(p, a["id"], src["item_id"], 4, 5)
    mat = matrices.save(
        p, "Matrix", config={
            "rows": [{"kind": "code", "id": a["id"]}],
            "columns": [{"kind": "code", "ids": [a["id"], b["id"]]}],
            "count": "references"}, data={"cells": [[1]]})
    fw = framework.create(p, "FW", row_ids=[src["item_id"]],
                          column_ids=[a["id"]])
    q_coding = saved_queries.create_query(
        p, name="Coding", query_type="coding",
        criteria={"criteria": {"codes": [a["id"]], "include_children": False}})
    q_qql = saved_queries.create_query(
        p, name="QQL", query_type="qql",
        criteria={"expression": 'code_exact("Theme A")'})
    p.commit()
    ids = {"src": src, "a": a, "b": b, "mat": mat, "fw": fw,
           "q_coding": q_coding, "q_qql": q_qql}
    p.close()

    c = _client(path)
    try:
        for key in ("q_coding", "q_qql"):
            r = c.post(f"/api/v1/saved-queries/{ids[key]['item_id']}/run")
            assert r.status_code == 200, (key, r.text)
        preview = c.post("/api/v1/codebook/delete/preview", json={
            "code_id": a["id"], "strategy": "promote_children",
            "reassign_to": b["id"], "child_conflict": "rename"}).json()
        assert preview["can_delete"] is True
        r = c.delete(
            f"/api/v1/codes/{a['id']}?strategy=promote_children"
            f"&reassign_to={b['id']}&child_conflict=rename"
            f"&fingerprint={preview['fingerprint']}")
        assert r.status_code == 200, r.text

        p2 = Project.open(path)
        try:
            cfg = json.loads(p2.query_one(
                "SELECT config FROM matrices WHERE item_id = ?",
                (mat["item_id"],))["config"])
            assert cfg["rows"] == [{"kind": "code", "id": b["id"]}]
            assert cfg["columns"] == [{"kind": "code", "ids": [b["id"]]}]
            fw_cfg = json.loads(p2.query_one(
                "SELECT config FROM framework_matrices WHERE item_id = ?",
                (fw["item_id"],))["config"])
            assert fw_cfg["columns"] == [b["id"]]
            qcrit = json.loads(p2.query_one(
                "SELECT criteria FROM queries WHERE item_id = ?",
                (q_coding["item_id"],))["criteria"])
            assert qcrit["criteria"]["codes"] == [b["id"]]
            qqql = json.loads(p2.query_one(
                "SELECT criteria FROM queries WHERE item_id = ?",
                (q_qql["item_id"],))["criteria"])
            assert 'code_exact("Theme B")' in qqql["expression"]
        finally:
            p2.close()

        for key in ("q_coding", "q_qql"):
            r = c.post(f"/api/v1/saved-queries/{ids[key]['item_id']}/run")
            assert r.status_code == 200, (key, r.text)

        assert c.post("/api/v1/undo").json()["undone"] is True
        p3 = Project.open(path)
        try:
            cfg = json.loads(p3.query_one(
                "SELECT config FROM matrices WHERE item_id = ?",
                (mat["item_id"],))["config"])
            assert cfg["rows"] == [{"kind": "code", "id": a["id"]}]
            fw_cfg = json.loads(p3.query_one(
                "SELECT config FROM framework_matrices WHERE item_id = ?",
                (fw["item_id"],))["config"])
            assert fw_cfg["columns"] == [a["id"]]
        finally:
            p3.close()
        for key in ("q_coding", "q_qql"):
            r = c.post(f"/api/v1/saved-queries/{ids[key]['item_id']}/run")
            assert r.status_code == 200, (key, r.text)
        assert audit.verify_chain(Project.open(path))["ok"]
    finally:
        c.close()


def test_category_split_rewrites_saved_coding_query_runnable(tmp_path):
    path = tmp_path / "splitq.qlx"
    p = Project.create(path, "Split query")
    src = sources.add_text(p, "Interview", TEXT)
    code = coding.create_code(p, "Trust")
    coding.assign_reference(p, code["id"], src["item_id"], 4, 5)
    query = saved_queries.create_query(
        p, name="Trust", query_type="coding",
        criteria={"criteria": {"code_id": code["id"],
                               "include_children": False}})
    p.commit()
    qid = query["item_id"]
    p.close()

    c = _client(path)
    try:
        before = c.post(f"/api/v1/saved-queries/{qid}/run")
        assert before.status_code == 200, before.text
        body = {"code_id": code["id"], "mode": "category", "default": "first",
                "new_codes": [{"name": "A"}, {"name": "B"}]}
        preview = c.post("/api/v1/codebook/split/preview", json=body).json()
        r = c.post("/api/v1/codebook/split", json={
            **body, "expected_fingerprint": preview["fingerprint"],
            "expected_privacy_revision": preview["privacy_revision"]})
        assert r.status_code == 200, r.text
        after = c.post(f"/api/v1/saved-queries/{qid}/run")
        assert after.status_code == 200, after.text
        def _total(payload: dict) -> int:
            for key in ("total", "total_segments", "segments"):
                if key in payload:
                    return int(payload[key])
            raise AssertionError(sorted(payload))

        assert _total(after.json()) == _total(before.json()) == 1
        assert audit.verify_chain(Project.open(path))["ok"]
    finally:
        c.close()
