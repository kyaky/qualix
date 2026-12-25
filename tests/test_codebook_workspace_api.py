"""API contract for codebook code properties and merge workflows."""

from __future__ import annotations

from qualix.db import Project
from qualix.services import coding, sources


def _seed(tmp_path):
    path = tmp_path / "codebook-ui.qlx"
    p = Project.create(path, "Codebook UI")
    try:
        src = sources.add_text(p, "Interview", "alpha beta quota")
        parent = coding.create_code(p, "Themes")
        child = coding.create_code(p, "Quota", parent_id=parent["id"])
        target = coding.create_code(p, "Prices")
        coding.code_span(p, child["id"], src["item_id"], 12, 5)
    finally:
        p.close()
    return path, child, target, parent, src


def test_code_properties_and_merge_http_contract(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    path, child, target, parent, src = _seed(tmp_path)
    client = TestClient(create_app(path))
    try:
        r = client.get("/api/v1/codes")
        rows = r.json()["codes"]
        child_row = next(c for c in rows if c["code_id"] == child["id"])
        assert child_row["nickname"] == ""
        assert child_row["code_role"] == "theme"
        assert child_row["description"] == ""
        assert child_row["aggregate"] is False

        r = client.patch(f"/api/v1/codes/{child['id']}", json={
            "nickname": "Price quota", "description": "Quota rules",
            "aggregate": True})
        assert r.status_code == 200, r.text
        code = r.json()["code"]
        assert code["nickname"] == "Price quota"
        assert code["description"] == "Quota rules"
        assert code["aggregate"] == 1

        r = client.patch(f"/api/v1/codes/{target['id']}",
                         json={"nickname": "Prices"})
        assert r.status_code == 200, r.text
        r = client.patch(f"/api/v1/codes/{child['id']}",
                         json={"nickname": "Prices"})
        assert r.status_code == 409, r.text
        r = client.patch(f"/api/v1/codes/{child['id']}", json={"bogus": 1})
        assert r.status_code == 400
        r = client.patch(f"/api/v1/codes/{child['id']}", json={})
        assert r.status_code == 400

        r = client.post("/api/v1/codebook/delete/preview", json={
            "code_id": child["id"], "strategy": "promote_children",
            "reassign_to": target["id"], "child_conflict": "rename"})
        assert r.status_code == 200, r.text
        preview = r.json()
        assert preview["can_delete"] is True
        assert preview["fingerprint"]

        r = client.delete(f"/api/v1/codes/{child['id']}?strategy=promote_children"
                          f"&reassign_to={target['id']}&child_conflict=rename"
                          f"&fingerprint={preview['fingerprint']}")
        assert r.status_code == 200, r.text
        detail = r.json()
        assert detail.get("strategy") == "promote_children"
        assert detail.get("deleted_references") == 0

        # The merged reference now points at the target; source code deleted.
        r = client.get(f"/api/v1/codes/{target['id']}")
        refs = r.json()["references"]
        assert refs and refs[0]["source_id"] == src["item_id"]
        r = client.get("/api/v1/codes")
        assert not any(c["code_id"] == child["id"] for c in r.json()["codes"])

        # Undo restores the deleted code, its child position and reference.
        r = client.post("/api/v1/undo")
        assert r.status_code == 200 and r.json()["undone"] is True
        r = client.get(f"/api/v1/codes/{child['id']}")
        assert r.status_code == 200
        assert r.json()["references"]
        # Redo and undo again must remain replayable (no duplicate inserts).
        r = client.post("/api/v1/redo")
        assert r.status_code == 200 and r.json()["redone"] is True
        r = client.post("/api/v1/undo")
        assert r.status_code == 200 and r.json()["undone"] is True
        r = client.get(f"/api/v1/codes/{child['id']}")
        assert r.status_code == 200 and r.json()["references"]
    finally:
        client.close()


def test_category_conversion_blocked_and_allowed(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    path, child, target, parent, src = _seed(tmp_path)
    client = TestClient(create_app(path))
    try:
        r = client.patch(f"/api/v1/codes/{child['id']}", json={"code_role": "category"})
        assert r.status_code == 409, r.text
        r = client.patch(f"/api/v1/codes/{parent['id']}",
                         json={"description": "Theme root"})
        assert r.status_code == 200, r.text
        assert r.json()["code"]["description"] == "Theme root"
    finally:
        client.close()


def test_merge_duplicate_reference_restores_ai_suggestion_on_undo(tmp_path):
    from starlette.testclient import TestClient
    from qualix.db import Project
    from qualix.web.app import create_app

    path, child, target, parent, src = _seed(tmp_path)
    p = Project.open(path)
    try:
        coding.code_span(p, target["id"], src["item_id"], 12, 5)
        p.commit()
        ref = p.query_one(
            "SELECT id FROM coding_references WHERE code_id = ?", (child["id"],))
        now = "2026-01-01T00:00:00Z"
        p.execute(
            "INSERT INTO ai_runs (id, source_id, created_at) VALUES (?,?,?)",
            ("run-merge", src["item_id"], now))
        p.execute(
            """INSERT INTO ai_suggestions
               (id, run_id, source_id, code_id, start_x, length_x, quote, status,
                grounded, coding_reference_id, created_at, updated_at)
               VALUES (?,?,?,?,12,4,'uota','confirmed',1,?,?,?)""",
            ("sug-merge", "run-merge", src["item_id"], child["id"], ref["id"],
             now, now))
        p.execute(
            """INSERT INTO ai_grounding_checks
               (id, suggestion_id, method, matched, coverage, detail, checked_at)
               VALUES (?,?,?,?,?,?,?)""",
            ("ground-merge", "sug-merge", "exact", 1, 1.0, "{}", now))
        p.execute(
            "UPDATE coding_references SET ai_suggestion_id = ? WHERE id = ?",
            ("sug-merge", ref["id"]))
        p.commit()
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.post("/api/v1/codebook/delete/preview", json={
            "code_id": child["id"], "strategy": "promote_children",
            "reassign_to": target["id"], "child_conflict": "rename"})
        preview = r.json()
        r = client.delete(f"/api/v1/codes/{child['id']}?strategy=promote_children"
                          f"&reassign_to={target['id']}&child_conflict=rename"
                          f"&fingerprint={preview['fingerprint']}")
        assert r.status_code == 200, r.text
        # After merge the duplicate reference was removed and the suggestion
        # follows the surviving target reference.
        p2 = Project.open(path)
        try:
            sug = p2.query_one("SELECT * FROM ai_suggestions WHERE id = ?", ("sug-merge",))
            target_refs = [r["id"] for r in p2.query(
                "SELECT id FROM coding_references WHERE code_id = ?", (target["id"],))]
            assert sug["code_id"] == target["id"]
            assert sug["coding_reference_id"] in target_refs
        finally:
            p2.close()
        r = client.post("/api/v1/undo")
        assert r.status_code == 200, r.text
        p3 = Project.open(path)
        try:
            sug = p3.query_one("SELECT * FROM ai_suggestions WHERE id = ?", ("sug-merge",))
            ref = p3.query_one("SELECT * FROM coding_references WHERE code_id = ?",
                               (child["id"],))
            assert ref is not None
            assert sug["code_id"] == child["id"]
            assert sug["coding_reference_id"] == ref["id"]
            sc = p3.self_check()
            assert sc["ok"] is True, sc.get("ai_consistency_errors")
        finally:
            p3.close()
    finally:
        client.close()


def test_merge_blocks_when_both_duplicate_references_have_confirmed_ai(tmp_path):
    from starlette.testclient import TestClient
    from qualix.db import Project
    from qualix.web.app import create_app

    path, child, target, parent, src = _seed(tmp_path)
    p = Project.open(path)
    try:
        coding.code_span(p, target["id"], src["item_id"], 12, 5)
        p.commit()
        refs = {r["code_id"]: r["id"] for r in p.query(
            "SELECT id, code_id FROM coding_references")}
        now = "2026-01-01T00:00:00Z"
        for idx, (code_id, ref_id) in enumerate((
                (child["id"], refs[child["id"]]),
                (target["id"], refs[target["id"]]))):
            rid = f"run-{idx}"
            sid = f"sug-{idx}"
            p.execute("INSERT INTO ai_runs (id, source_id, created_at) VALUES (?,?,?)",
                      (rid, src["item_id"], now))
            p.execute(
                """INSERT INTO ai_suggestions
                   (id, run_id, source_id, code_id, start_x, length_x, quote,
                    status, grounded, coding_reference_id, created_at, updated_at)
                   VALUES (?,?,?,?,12,4,'uota','confirmed',1,?,?,?)""",
                (sid, rid, src["item_id"], code_id, ref_id, now, now))
            p.execute(
                """INSERT INTO ai_grounding_checks
                   (id, suggestion_id, method, matched, coverage, detail, checked_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (f"ground-{idx}", sid, "exact", 1, 1.0, "{}", now))
            p.execute(
                "UPDATE coding_references SET ai_suggestion_id = ? WHERE id = ?",
                (sid, ref_id))
        p.commit()
        assert p.self_check()["ok"] is True
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.post("/api/v1/codebook/delete/preview", json={
            "code_id": child["id"], "strategy": "promote_children",
            "reassign_to": target["id"], "child_conflict": "rename"})
        assert r.status_code == 200, r.text
        preview = r.json()
        assert preview["can_delete"] is False
        assert "merge_ai_suggestion_conflict" in preview["blockers"]
        r = client.delete(f"/api/v1/codes/{child['id']}?strategy=promote_children"
                          f"&reassign_to={target['id']}&child_conflict=rename"
                          f"&fingerprint={preview['fingerprint']}")
        assert r.status_code == 409, r.text
        assert "merge_ai_suggestion_conflict" in r.text
    finally:
        client.close()
    p = Project.open(path)
    try:
        assert p.self_check()["ok"] is True
        assert p.query_one("SELECT id FROM items WHERE id = ?", (child["id"],))
    finally:
        p.close()
