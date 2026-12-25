"""API contracts for the React coding workspace (batch coding, resize, recode,
preferences)."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from qualix.db import Project
from qualix.services import audit, coding, sources
from qualix.web.app import create_app

TEXT = "The quota changed after the storm. Quota again."


@pytest.fixture()
def setup(tmp_path):
    path = tmp_path / "coding.qlx"
    p = Project.create(path, "Coding")
    src = sources.add_text(p, "Interview", TEXT)
    quota = coding.create_code(p, "Quota", color_argb=0xFF336699)
    storm = coding.create_code(p, "Storm", color_argb=0xFF996633)
    category = coding.create_code(p, "Themes", code_role="category")
    p.close()
    return path, src["item_id"], quota["id"], storm["id"], category["id"]


def test_batch_assign_whole_source_idempotent_and_undo(tmp_path, setup):
    path, sid, quota, storm, category = setup
    client = TestClient(create_app(path))
    try:
        body = {"code_ids": [quota, storm], "source_id": sid,
                "start_x": 4, "length_x": 5}
        r = client.post("/api/v1/references/batch", json=body)
        assert r.status_code == 200, r.text
        result = r.json()
        assert result["created_count"] == 2
        assert result["duplicate_count"] == 0
        assert [x["reference"]["coded_text"] for x in result["references"]] == [
            "quota", "quota"]
        assert all(x["created"] is True for x in result["references"])

        # Repeating the same batch is idempotent and writes no journal entry.
        p = Project.open(path)
        try:
            events_before = p.scalar("SELECT COUNT(*) FROM event_log")
        finally:
            p.close()
        r = client.post("/api/v1/references/batch", json=body)
        assert r.status_code == 200
        assert r.json()["created_count"] == 0
        assert r.json()["duplicate_count"] == 2
        p = Project.open(path)
        try:
            assert p.scalar("SELECT COUNT(*) FROM event_log") == events_before
            assert p.scalar("SELECT COUNT(*) FROM coding_references") == 2
        finally:
            p.close()

        # Whole-source range coding for a third code, then one undo removes
        # the whole batch.
        body3 = {"code_ids": [quota, storm], "source_id": sid,
                 "start_x": 0, "length_x": len(TEXT)}
        r = client.post("/api/v1/references/batch", json=body3)
        assert r.status_code == 200
        assert r.json()["created_count"] == 2
        r = client.post("/api/v1/undo")
        assert r.status_code == 200, r.text
        p = Project.open(path)
        try:
            assert p.scalar("SELECT COUNT(*) FROM coding_references") == 2
            assert audit.verify_chain(p)["ok"] is True
            assert p.self_check()["ok"] is True
        finally:
            p.close()
        r = client.post("/api/v1/redo")
        assert r.status_code == 200, r.text
        p = Project.open(path)
        try:
            assert p.scalar("SELECT COUNT(*) FROM coding_references") == 4
        finally:
            p.close()

        # Stale privacy generation is rejected before writing anything.
        r = client.post("/api/v1/references/batch", json={
            "code_ids": [storm], "source_id": sid, "start_x": 0,
            "length_x": 3, "expected_privacy_revision": 99})
        assert r.status_code == 409, r.text
        r = client.post("/api/v1/references", json={
            "code_id": storm, "source_id": sid, "start_x": 0,
            "length_x": 3, "expected_privacy_revision": 99})
        assert r.status_code == 409, r.text

        # Category codes are rejected before anything is written.
        r = client.post("/api/v1/references/batch", json={
            "code_ids": [storm, category], "source_id": sid,
            "start_x": 0, "length_x": len(TEXT)})
        assert r.status_code == 400, r.text
        assert "code_is_category" in r.text
        p = Project.open(path)
        try:
            assert p.scalar("SELECT COUNT(*) FROM coding_references") == 4
        finally:
            p.close()

        # Validation: empty list, duplicate ids, unknown field, overlong span.
        r = client.post("/api/v1/references/batch", json={
            "code_ids": [], "source_id": sid, "start_x": 0, "length_x": 1})
        assert r.status_code == 400
        r = client.post("/api/v1/references/batch", json={
            "code_ids": [quota, quota], "source_id": sid,
            "start_x": 0, "length_x": 1})
        assert r.status_code == 200
        r = client.post("/api/v1/references/batch", json={
            "code_ids": [quota], "source_id": sid, "start_x": 0,
            "length_x": 1, "bogus": 1})
        assert r.status_code == 400
        r = client.post("/api/v1/references/batch", json={
            "code_ids": [quota], "source_id": sid, "start_x": 0,
            "length_x": len(TEXT) + 5})
        assert r.status_code == 400
    finally:
        client.close()


def test_reference_patch_resize_recode_and_journal(tmp_path, setup):
    path, sid, quota, storm, category = setup
    client = TestClient(create_app(path))
    try:
        r = client.post("/api/v1/references", json={
            "code_id": quota, "source_id": sid, "start_x": 4, "length_x": 5})
        assert r.status_code == 200, r.text
        ref_id = r.json()["reference"]["id"]

        # Resize: "quota" -> "storm".
        r = client.patch(f"/api/v1/references/{ref_id}",
                         json={"start_x": 28, "length_x": 5})
        assert r.status_code == 200, r.text
        assert r.json()["reference"]["coded_text"] == "storm"
        assert r.json()["reference"]["start_x"] == 28

        # Undo restores the original span.
        assert client.post("/api/v1/undo").status_code == 200
        r = client.get(f"/api/v1/sources/{sid}")
        assert r.status_code == 200
        ref = next(x for x in r.json()["references"] if x["id"] == ref_id)
        assert ref["start_x"] == 4 and ref["length_x"] == 5

        # Recode to storm, then resize and recode together.
        r = client.post("/api/v1/redo")
        assert r.status_code == 200
        r = client.patch(f"/api/v1/references/{ref_id}",
                         json={"code_id": storm})
        assert r.status_code == 200, r.text
        assert r.json()["reference"]["code_id"] == storm
        assert r.json()["reference"]["code_name"] == "Storm"
        r = client.patch(f"/api/v1/references/{ref_id}", json={
            "code_id": quota, "start_x": 0, "length_x": 3})
        assert r.status_code == 200, r.text
        assert r.json()["reference"]["coded_text"] == "The"
        assert r.json()["reference"]["code_id"] == quota
        p = Project.open(path)
        try:
            assert p.scalar("SELECT COUNT(*) FROM coding_references") == 1
            assert audit.verify_chain(p)["ok"] is True
        finally:
            p.close()

        # Undo the combined edit returns both fields.
        assert client.post("/api/v1/undo").status_code == 200
        r = client.get(f"/api/v1/sources/{sid}")
        ref = next(x for x in r.json()["references"] if x["id"] == ref_id)
        assert ref["code_id"] == storm and ref["start_x"] == 28

        # Validation and category rejection.
        assert client.patch(f"/api/v1/references/{ref_id}",
                            json={}).status_code == 400
        assert client.patch(f"/api/v1/references/{ref_id}",
                            json={"start_x": 0}).status_code == 400
        assert client.patch(f"/api/v1/references/{ref_id}",
                            json={"start_x": 0, "length_x": 0}).status_code == 400
        assert client.patch(f"/api/v1/references/{ref_id}",
                            json={"code_id": category}).status_code == 400
        assert client.patch(f"/api/v1/references/{ref_id}",
                            json={"start_x": 0, "length_x": 1,
                                  "bogus": 1}).status_code == 400
        assert client.patch("/api/v1/references/missing",
                            json={"code_id": quota}).status_code == 404
    finally:
        client.close()


def test_coding_preferences_endpoints(tmp_path, setup):
    path, sid, quota, storm, category = setup
    client = TestClient(create_app(path))
    try:
        # Workspace bootstrap endpoints expose a privacy revision for the
        # React panel's generation guard.
        assert client.get("/api/v1/sources").json()["privacy_revision"] == 0
        assert client.get("/api/v1/codes").json()["privacy_revision"] == 0
        assert client.get(f"/api/v1/sources/{sid}").json()["privacy_revision"] == 0
        r = client.get("/api/v1/coding/prefs")
        assert r.status_code == 200, r.text
        prefs = r.json()
        assert prefs["privacy_revision"] == 0
        assert prefs["recent"] == [] and prefs["favorites"] == []
        assert set(prefs["shortcuts"].keys()) == {str(i) for i in range(1, 10)}

        r = client.post("/api/v1/coding/recent", json={
            "code_ids": [quota, storm]})
        assert r.status_code == 200, r.text
        assert {x["code_id"] for x in r.json()["recent"]} == {quota, storm}
        r = client.post("/api/v1/coding/recent", json={
            "code_ids": [quota], "bogus": 1})
        assert r.status_code == 400

        r = client.post(f"/api/v1/coding/favorites/{quota}", json={})
        assert r.status_code == 200 and r.json()["favorite"] is True
        r = client.get("/api/v1/coding/prefs")
        assert [x["code_id"] for x in r.json()["favorites"]] == [quota]
        r = client.post(f"/api/v1/coding/favorites/{quota}",
                        json={"favorite": False})
        assert r.status_code == 200 and r.json()["favorite"] is False
        r = client.post(f"/api/v1/coding/favorites/{category}", json={})
        assert r.status_code == 400, r.text
        assert "code_is_category" in r.text

        r = client.put("/api/v1/coding/shortcuts/1", json={"code_id": storm})
        assert r.status_code == 200, r.text
        r = client.get("/api/v1/coding/prefs")
        assert r.json()["shortcuts"]["1"]["code_id"] == storm
        r = client.put("/api/v1/coding/shortcuts/1", json={"code_id": None})
        assert r.status_code == 200
        r = client.get("/api/v1/coding/prefs")
        assert r.json()["shortcuts"]["1"] is None
        assert client.put("/api/v1/coding/shortcuts/10",
                          json={"code_id": storm}).status_code == 400
        assert client.put("/api/v1/coding/shortcuts/1",
                          json={"code_id": category}).status_code == 400
        assert client.put("/api/v1/coding/shortcuts/1",
                          json={"bogus": 1}).status_code == 400
    finally:
        client.close()


def test_in_vivo_atomic_endpoint_and_privacy_guard(tmp_path, setup):
    path, sid, quota, storm, _category = setup
    client = TestClient(create_app(path))
    try:
        body = {
            "name": "New theme", "source_id": sid, "start_x": 4, "length_x": 5,
            "code_ids": [storm], "expected_privacy_revision": 0,
        }
        r = client.post("/api/v1/references/in-vivo", json=body)
        assert r.status_code == 200, r.text
        result = r.json()
        assert result["code"]["name"] == "New theme"
        assert result["created_count"] == 2
        assert {x["code_id"] for x in result["references"]} == {
            result["code"]["id"], storm}
        # One undo removes the new code and both references.
        assert client.post("/api/v1/undo").status_code == 200
        p = Project.open(path)
        try:
            assert p.query_one(
                "SELECT id FROM items WHERE name = 'New theme'") is None
            assert p.scalar(
                "SELECT COUNT(*) FROM coding_references WHERE source_id = ?",
                (sid,)) == 0
        finally:
            p.close()
        # Stale revision or invalid span write nothing (no orphan code).
        r = client.post("/api/v1/references/in-vivo", json={
            **body, "name": "Withdrawn", "expected_privacy_revision": 99})
        assert r.status_code == 409, r.text
        r = client.post("/api/v1/references/in-vivo", json={
            **body, "name": "Overlong", "length_x": 9999})
        assert r.status_code == 400, r.text
        p = Project.open(path)
        try:
            names = {r["name"] for r in p.query(
                "SELECT name FROM items WHERE type = 'code'")}
            assert "Withdrawn" not in names and "Overlong" not in names
            assert p.scalar("SELECT COUNT(*) FROM coding_references") == 0
        finally:
            p.close()
    finally:
        client.close()


def test_in_vivo_code_name_scrubbed_on_source_withdrawal(tmp_path):
    from qualix.services import privacy, privacy_purge
    path = tmp_path / "in-vivo-purge.qlx"
    p = Project.create(path, "In vivo purge")
    try:
        src = sources.add_text(
            p, "Interview", "The hidden passage about the river happened.")
        consent = privacy.create_consent(
            p, participant_code="P1", purposes=["analysis", "quotation"],
            source_ids=[src["item_id"]])
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.post("/api/v1/references/in-vivo", json={
            "name": "hidden passage about the river",
            "source_id": src["item_id"], "start_x": 4, "length_x": 31,
            "expected_privacy_revision": 0,
        })
        assert r.status_code == 200, r.text
        p = Project.open(path)
        try:
            privacy.withdraw_consent(p, consent["id"], reason="withdrawn")
            privacy_purge.complete_pending_vacuum(p)
            names = [row["name"] for row in p.query(
                "SELECT name FROM items WHERE type = 'code'")]
            assert names and all("hidden passage" not in n for n in names)
            assert any("[redacted]" in n for n in names)
        finally:
            p.close()
        r = client.get("/api/v1/codes")
        assert r.status_code == 200
        assert "hidden passage" not in r.text
    finally:
        client.close()


def test_in_vivo_purge_scrubs_origin_code_only_not_unrelated(tmp_path):
    from qualix.services import privacy, privacy_purge
    path = tmp_path / "in-vivo-origin.qlx"
    p = Project.create(path, "In vivo origin")
    try:
        a = sources.add_text(p, "A", "secret passage about the river happened")
        b = sources.add_text(p, "B", "surviving other text")
        ca = privacy.create_consent(
            p, participant_code="P1", purposes=["analysis"],
            source_ids=[a["item_id"]])
        res = coding.create_code_and_assign(
            p, "secret passage about the river", a["item_id"], 4, 20,
            code_ids=[])
        code_id = res["code"]["id"]
        coding.assign_reference(p, code_id, b["item_id"], 0, 5)
        ref_a = p.query_one(
            "SELECT id FROM coding_references WHERE code_id = ? AND source_id = ?",
            (code_id, a["item_id"]))
        coding.delete_reference(p, ref_a["id"])
        p.commit()
        privacy.withdraw_consent(p, ca["id"], reason="withdrawn")
        privacy_purge.complete_pending_vacuum(p)
        row = p.query_one("SELECT name FROM items WHERE id = ?", (code_id,))
        assert "secret passage" not in (row["name"] or "")
        events = [dict(r) for r in p.query(
            "SELECT detail FROM event_log")]
        assert all("secret passage" not in (e["detail"] or "")
                   for e in events)
        assert b"secret passage" not in p.path.read_bytes()
    finally:
        p.close()

    path2 = tmp_path / "in-vivo-unrelated.qlx"
    p = Project.create(path2, "In vivo unrelated")
    try:
        x = sources.add_text(p, "X", "unrelated data")
        y = sources.add_text(p, "Y", "another source")
        cy = privacy.create_consent(
            p, participant_code="P2", purposes=["analysis"],
            source_ids=[y["item_id"]])
        res = coding.create_code_and_assign(
            p, "Health", x["item_id"], 0, 5, code_ids=[])
        for r in p.query("SELECT id FROM coding_references WHERE code_id = ?",
                         (res["code"]["id"],)):
            coding.delete_reference(p, r["id"])
        coding.create_code(p, "Health policy")
        p.commit()
        privacy.withdraw_consent(p, cy["id"], reason="withdrawn")
        privacy_purge.complete_pending_vacuum(p)
        names = {r["name"] for r in p.query(
            "SELECT name FROM items WHERE type = 'code'")}
        assert "Health" in names
        assert "Health policy" in names
        source_names = {r["name"] for r in p.query(
            "SELECT name FROM items WHERE type = 'source'")}
        assert "X" in source_names
    finally:
        p.close()


def test_withdrawal_keeps_shared_source_title_words(tmp_path):
    from qualix.services import privacy, privacy_purge
    path = tmp_path / "title-words.qlx"
    p = Project.create(path, "Title words")
    try:
        s1 = sources.add_text(p, "Health interview 01", "one")
        sources.add_text(p, "Health interview 02", "two")
        coding.create_code(p, "Health policy")
        coding.create_code(p, "Interview technique")
        consent = privacy.create_consent(
            p, participant_code="P2", purposes=["analysis"],
            source_ids=[s1["item_id"]])
        p.commit()
        privacy.withdraw_consent(p, consent["id"], reason="withdrawn")
        privacy_purge.complete_pending_vacuum(p)
        names = {(r["type"], r["name"]) for r in p.query(
            "SELECT type, name FROM items WHERE type IN ('code', 'source')")}
        assert ("source", "Health interview 02") in names
        assert ("code", "Health policy") in names
        assert ("code", "Interview technique") in names
    finally:
        p.close()


def test_withdrawal_common_title_prefixes_keep_unrelated_items(tmp_path):
    from qualix.services import privacy, privacy_purge
    path = tmp_path / "title-single.qlx"
    p = Project.create(path, "Title single")
    try:
        s1 = sources.add_text(p, "Health interview", "one")
        sources.add_text(p, "Health interview 02", "two")
        coding.create_code(p, "Health interview techniques")
        s_other = sources.add_text(p, "Interview", "three")
        coding.create_code(p, "Interview technique")
        _ = s_other
        consent = privacy.create_consent(
            p, participant_code="P3", purposes=["analysis"],
            source_ids=[s1["item_id"]])
        p.commit()
        privacy.withdraw_consent(p, consent["id"], reason="withdrawn")
        privacy_purge.complete_pending_vacuum(p)
        names = {(r["type"], r["name"]) for r in p.query(
            "SELECT type, name FROM items WHERE type IN ('code', 'source')")}
        assert ("source", "Health interview 02") in names
        assert ("code", "Health interview techniques") in names
        assert ("code", "Interview technique") in names
    finally:
        p.close()
