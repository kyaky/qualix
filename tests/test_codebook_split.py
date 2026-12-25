"""Codebook split preview/apply contracts (GAP-CBOOK-06)."""

from __future__ import annotations

import json

import pytest
from starlette.testclient import TestClient

from qualix.constants import ItemType
from qualix.db import Project
from qualix.services import audit, coding, items, sources
from qualix.web.app import create_app

TEXT1 = "The quota changed after the storm. Quota again."
TEXT2 = "Another quota note about the storm."


@pytest.fixture()
def setup(tmp_path):
    path = tmp_path / "split.qlx"
    p = Project.create(path, "Split")
    s1 = sources.add_text(p, "Interview one", TEXT1)
    s2 = sources.add_text(p, "Field note", TEXT2)
    trust = coding.create_code(p, "Trust")
    other = coding.create_code(p, "Other")
    r1 = coding.assign_reference(p, trust["id"], s1["item_id"], 4, 5)["reference"]
    r2 = coding.assign_reference(p, trust["id"], s1["item_id"], 28, 5)["reference"]
    r3 = coding.assign_reference(p, trust["id"], s2["item_id"], 8, 5)["reference"]
    p.commit()
    p.close()
    return {
        "path": path, "s1": s1["item_id"], "s2": s2["item_id"],
        "trust": trust["id"], "other": other["id"],
        "refs": [r1["id"], r2["id"], r3["id"]],
    }


def _client(path):
    return TestClient(create_app(path))


def _preview(client, data):
    r = client.post("/api/v1/codebook/split/preview", json=data)
    assert r.status_code == 200, r.text
    return r.json()


def test_split_category_children_assignment_unassigned_and_single_undo(setup):
    path = setup["path"]
    client = _client(path)
    try:
        body = {
            "code_id": setup["trust"], "mode": "category",
            "default": "unassigned",
            "new_codes": [{"name": "Trust A"}, {"name": "Trust B"}],
        }
        preview = _preview(client, body)
        assert preview["can_split"] is True
        assert preview["blockers"] == []
        assert preview["refs"]["total"] == 3
        assert [c["ref"] for c in preview["new_codes"]] == ["n1", "n2"]
        assert preview["fingerprint"]

        apply_body = {
            **body,
            "assignments": [
                {"ref_id": setup["refs"][0], "to": ["n1"]},
                {"ref_id": setup["refs"][1], "to": ["n1", "n2"]},
            ],
            "expected_fingerprint": preview["fingerprint"],
            "expected_privacy_revision": 0,
        }
        r = client.post("/api/v1/codebook/split", json=apply_body)
        assert r.status_code == 200, r.text
        result = r.json()
        assert result["refs_created"] == 4
        assert result["refs_removed"] == 3
        assert result["duplicates_skipped"] == 0

        p = Project.open(path)
        try:
            src = items.require(p, setup["trust"])
            assert src["code_role"] == "category"
            assert int(src["aggregate"]) == 1
            kids = {r["name"]: r for r in p.query(
                "SELECT * FROM items WHERE parent_id = ? AND type = 'code'",
                (setup["trust"],))}
            assert {"Trust A", "Trust B", "Unassigned"} <= set(kids)
            assert kids["Trust A"]["parent_id"] == setup["trust"]
            assert kids["Unassigned"]["code_role"] == "theme"

            def refs_for(code_id):
                return [dict(r) for r in p.query(
                    "SELECT * FROM coding_references WHERE code_id = ? "
                    "ORDER BY id", (code_id,))]

            assert refs_for(setup["trust"]) == []
            na = refs_for(kids["Trust A"]["id"])
            nb = refs_for(kids["Trust B"]["id"])
            nu = refs_for(kids["Unassigned"]["id"])
            assert len(na) == 2 and len(nb) == 1 and len(nu) == 1
            assert nu[0]["source_id"] == setup["s2"]
            assert {r["start_x"] for r in na} == {4, 28}
            assert audit.verify_chain(p)["ok"] is True
            assert p.self_check()["ok"] is True
        finally:
            p.close()

        # One undo restores the original theme code and all three references;
        # the newly created codes/bucket disappear.
        r = client.post("/api/v1/undo")
        assert r.status_code == 200, r.text
        p = Project.open(path)
        try:
            src = items.require(p, setup["trust"])
            assert src["code_role"] == "theme"
            assert int(src["aggregate"]) == 0
            refs = [r["id"] for r in p.query(
                "SELECT id FROM coding_references WHERE code_id = ? "
                "ORDER BY id", (setup["trust"],))]
            assert sorted(refs) == sorted(setup["refs"])
            assert p.scalar(
                "SELECT COUNT(*) FROM items WHERE parent_id = ?",
                (setup["trust"],)) == 0
            assert audit.verify_chain(p)["ok"] is True
        finally:
            p.close()

        # Redo applies the split again.
        assert client.post("/api/v1/redo").status_code == 200
        p = Project.open(path)
        try:
            assert items.require(p, setup["trust"])["code_role"] == "category"
            assert p.scalar(
                "SELECT COUNT(*) FROM coding_references WHERE code_id = ?",
                (setup["trust"],)) == 0
        finally:
            p.close()
    finally:
        client.close()


def test_split_independent_keep_copy_move_defaults(setup):
    path = setup["path"]
    client = _client(path)
    try:
        body = {
            "code_id": setup["trust"], "mode": "independent",
            "default": "keep",
            "new_codes": [{"name": "Move target"}, {"name": "Copy target"}],
            "assignments": [
                {"ref_id": setup["refs"][0], "to": ["n1"]},
                {"ref_id": setup["refs"][1], "to": ["original", "n2"]},
            ],
        }
        preview_body = {k: v for k, v in body.items() if k != "assignments"}
        preview = _preview(client, preview_body)
        r = client.post("/api/v1/codebook/split", json={
            **body, "expected_fingerprint": preview["fingerprint"],
            "expected_privacy_revision": 0})
        assert r.status_code == 200, r.text
        p = Project.open(path)
        try:
            trust = items.require(p, setup["trust"])
            assert trust["code_role"] == "theme"
            new_codes = {r["name"]: r["id"] for r in p.query(
                "SELECT id, name FROM items WHERE type = 'code' "
                "AND name IN ('Move target', 'Copy target')")}
            assert set(new_codes) == {"Move target", "Copy target"}
            # New codes are siblings at root in independent mode.
            for cid in new_codes.values():
                assert items.require(p, cid)["parent_id"] is None

            def refs_for(code_id):
                return [dict(r) for r in p.query(
                    "SELECT * FROM coding_references WHERE code_id = ? "
                    "ORDER BY start_x", (code_id,))]

            keep = refs_for(setup["trust"])
            assert sorted(r["id"] for r in keep) == sorted(
                [setup["refs"][1], setup["refs"][2]])
            moved = refs_for(new_codes["Move target"])
            assert [r["start_x"] for r in moved] == [4]
            copied = refs_for(new_codes["Copy target"])
            assert [r["start_x"] for r in copied] == [28]
            assert copied[0]["id"] != setup["refs"][1]
            assert audit.verify_chain(p)["ok"] is True
        finally:
            p.close()
        assert client.post("/api/v1/undo").status_code == 200
        p = Project.open(path)
        try:
            refs = {r["id"] for r in p.query(
                "SELECT id FROM coding_references WHERE code_id = ?",
                (setup["trust"],))}
            assert refs == set(setup["refs"])
            assert p.scalar(
                "SELECT COUNT(*) FROM items WHERE name IN "
                "('Move target', 'Copy target')") == 0
        finally:
            p.close()
    finally:
        client.close()


def _make_ai_ref(p, source_id, code_id, suggestion_id="sug-split"):
    now = "2026-01-01T00:00:00Z"
    p.execute("INSERT INTO ai_runs (id, source_id, created_at) VALUES (?,?,?)",
              ("run-split", source_id, now))
    ref = coding.assign_reference(p, code_id, source_id, 0, 3)["reference"]
    p.execute(
        """INSERT INTO ai_suggestions
           (id, run_id, source_id, code_id, start_x, length_x, quote, status,
            grounded, coding_reference_id, created_at, updated_at)
           VALUES (?,?,?,?,0,3,'The','confirmed',1,?,?,?)""",
        (suggestion_id, "run-split", source_id, code_id, ref["id"], now, now))
    p.execute(
        """INSERT INTO ai_grounding_checks
           (id, suggestion_id, method, matched, coverage, detail, checked_at)
           VALUES (?,?,?,?,?,?,?)""",
        ("ground-split", suggestion_id, "exact", 1, 1.0, "{}", now))
    p.execute("UPDATE coding_references SET ai_suggestion_id = ? WHERE id = ?",
              (suggestion_id, ref["id"]))
    p.commit()
    return ref["id"]


def test_split_ai_reference_single_target_and_multi_target_error(tmp_path):
    path = tmp_path / "split-ai.qlx"
    p = Project.create(path, "Split AI")
    try:
        src = sources.add_text(p, "Interview", TEXT1)
        code = coding.create_code(p, "Trust")["id"]
        ai_ref = _make_ai_ref(p, src["item_id"], code)
    finally:
        p.close()
    client = _client(path)
    try:
        body = {
            "code_id": code, "mode": "category", "default": "unassigned",
            "new_codes": [{"name": "A"}, {"name": "B"}],
        }
        preview = _preview(client, body)
        assert preview["refs"]["ai_count"] == 1
        r = client.post("/api/v1/codebook/split", json={
            **body, "assignments": [{"ref_id": ai_ref, "to": ["n1", "n2"]}]})
        assert r.status_code == 400, r.text
        assert "split_ai_multi_target" in r.text
        r = client.post("/api/v1/codebook/split", json={
            **body, "assignments": [{"ref_id": ai_ref, "to": ["n1"]}]})
        assert r.status_code == 200, r.text
        p = Project.open(path)
        try:
            row = dict(p.query_one(
                "SELECT * FROM coding_references WHERE id = ?", (ai_ref,)))
            sug = dict(p.query_one(
                "SELECT * FROM ai_suggestions WHERE id = 'sug-split'"))
            target = p.query_one(
                "SELECT id FROM items WHERE name = 'A' AND type = 'code'")
            assert row["code_id"] == target["id"]
            assert row["ai_suggestion_id"] == "sug-split"
            assert sug["code_id"] == target["id"]
            assert p.query_one(
                "SELECT id FROM coding_references WHERE code_id = ?",
                (code,)) is None
        finally:
            p.close()
        assert client.post("/api/v1/undo").status_code == 200
        p = Project.open(path)
        try:
            row = dict(p.query_one(
                "SELECT * FROM coding_references WHERE id = ?", (ai_ref,)))
            sug = dict(p.query_one(
                "SELECT * FROM ai_suggestions WHERE id = 'sug-split'"))
            assert row["code_id"] == code and sug["code_id"] == code
        finally:
            p.close()
    finally:
        client.close()


def test_split_validation_blockers_and_stale_conflicts(setup):
    path = setup["path"]
    client = _client(path)
    try:
        base = {
            "code_id": setup["trust"], "mode": "category",
            "default": "unassigned",
            "new_codes": [{"name": "A"}, {"name": "B"}],
        }
        preview = _preview(client, base)
        # Duplicate names, wrong default, unknown ref, duplicate ref rows.
        r = client.post("/api/v1/codebook/split/preview", json={
            **base, "new_codes": [{"name": "A"}, {"name": "a"}]})
        assert r.status_code == 400
        r = client.post("/api/v1/codebook/split/preview", json={
            **base, "mode": "independent", "default": "unassigned"})
        assert r.status_code == 400
        r = client.post("/api/v1/codebook/split", json={
            **base, "assignments": [{"ref_id": "missing", "to": ["n1"]}]})
        assert r.status_code == 400
        r = client.post("/api/v1/codebook/split", json={
            **base, "assignments": [
                {"ref_id": setup["refs"][0], "to": ["n1"]},
                {"ref_id": setup["refs"][0], "to": ["n2"]}]})
        assert r.status_code == 400
        r = client.post("/api/v1/codebook/split", json={
            **base, "assignments": [
                {"ref_id": setup["refs"][0], "to": ["original"]}]})
        assert r.status_code == 400
        # Duplicate targets, reserved refs/names are rejected.
        r = client.post("/api/v1/codebook/split", json={
            **base, "assignments": [
                {"ref_id": setup["refs"][0], "to": ["n1", "n1"]}]})
        assert r.status_code == 400
        r = client.post("/api/v1/codebook/split/preview", json={
            **base, "mode": "independent", "default": "keep",
            "new_codes": [{"name": "A", "ref": "original"}, {"name": "B"}]})
        assert r.status_code == 400
        r = client.post("/api/v1/codebook/split/preview", json={
            **base, "mode": "category", "default": "first",
            "new_codes": [{"name": "Unassigned"}, {"name": "B"}]})
        assert r.status_code == 400
        # Privacy draft cutoff rejects a pre-withdrawal draft even with the
        # current expected revision.
        from qualix.services import privacy as privacy_svc
        p = Project.open(path)
        try:
            consent = privacy_svc.create_consent(
                p, participant_code="P1", purposes=["analysis"],
                source_ids=[setup["s1"]])
            p.commit()
            privacy_svc.withdraw_consent(p, consent["id"], reason="withdrawn")
        finally:
            p.close()
        fresh = _preview(client, base)
        r = client.post("/api/v1/codebook/split", json={
            **base, "expected_fingerprint": fresh["fingerprint"],
            "expected_privacy_revision": fresh["privacy_revision"],
            "draft_started_at": "2000-01-01T00:00:00Z"})
        assert r.status_code == 409, r.text
        # Stale fingerprint and stale privacy revision are 409.
        r = client.post("/api/v1/codebook/split", json={
            **base, "expected_fingerprint": "deadbeef"})
        assert r.status_code == 409, r.text
        r = client.post("/api/v1/codebook/split", json={
            **base, "expected_fingerprint": preview["fingerprint"],
            "expected_privacy_revision": 99})
        assert r.status_code == 409, r.text
        # A category source cannot be split again.
        p = Project.open(path)
        try:
            cat = coding.create_code(p, "Themes", code_role="category")
        finally:
            p.close()
        cat_preview = _preview(client, {
            "code_id": cat["id"], "mode": "category", "default": "unassigned",
            "new_codes": [{"name": "X"}, {"name": "X2"}]})
        assert cat_preview["can_split"] is False
        assert "source_is_category" in cat_preview["blockers"]
        r = client.post("/api/v1/codebook/split", json={
            "code_id": cat["id"], "mode": "category", "default": "unassigned",
            "new_codes": [{"name": "Y"}, {"name": "Z"}]})
        assert r.status_code == 409, r.text
    finally:
        client.close()


def test_split_zero_refs_and_new_codes_siblings_conflict(tmp_path):
    path = tmp_path / "split-zero.qlx"
    p = Project.create(path, "Split Zero")
    try:
        code = coding.create_code(p, "Empty")["id"]
        coding.create_code(p, "Taken")
    finally:
        p.close()
    client = _client(path)
    try:
        body = {"code_id": code, "mode": "independent", "default": "keep",
                "new_codes": [{"name": "X"}, {"name": "Taken"}]}
        r = client.post("/api/v1/codebook/split/preview", json=body)
        assert r.status_code == 400, r.text
        body["new_codes"] = [{"name": "X"}, {"name": "Y"}]
        preview = _preview(client, body)
        r = client.post("/api/v1/codebook/split", json={
            **body, "expected_fingerprint": preview["fingerprint"]})
        assert r.status_code == 200, r.text
        result = r.json()
        assert result["refs_created"] == 0
        assert result["unassigned_code"] is None
        p = Project.open(path)
        try:
            assert p.scalar(
                "SELECT COUNT(*) FROM items WHERE name IN ('X', 'Y')") == 2
        finally:
            p.close()
    finally:
        client.close()


def test_split_category_rewrites_dependent_matrix_and_query_with_undo(tmp_path):
    path = tmp_path / "split-deps.qlx"
    p = Project.create(path, "Split Deps")
    try:
        src = sources.add_text(p, "Interview", TEXT1)
        code = coding.create_code(p, "Trust")["id"]
        coding.assign_reference(p, code, src["item_id"], 4, 5)
        matrix = items.create(p, type=ItemType.MATRIX, name="Matrix one")
        query = items.create(p, type=ItemType.QUERY, name="Query one")
        p.execute(
            "INSERT INTO matrices (item_id, matrix_type, config, layout, data, "
            "modified_at) VALUES (?, 'coding', ?, '{}', '{}', 't')",
            (matrix["id"], json.dumps({"rows": [{"kind": "code", "id": code}],
                                       "columns": [{"kind": "code", "id": code}]})))
        p.execute(
            "INSERT INTO queries (item_id, query_type, criteria, modified_at) "
            "VALUES (?, 'coding', ?, 't')",
            (query["id"], json.dumps({
                "criteria": {"code_id": code, "include_children": False}})))
        p.commit()
    finally:
        p.close()
    client = _client(path)
    try:
        body = {
            "code_id": code, "mode": "category", "default": "first",
            "new_codes": [{"name": "A"}, {"name": "B"}],
        }
        preview = _preview(client, body)
        r = client.post("/api/v1/codebook/split", json={
            **body, "expected_fingerprint": preview["fingerprint"],
            "expected_privacy_revision": 0})
        assert r.status_code == 200, r.text
        result = r.json()
        assert result["dependents_updated"]["matrices"] == [matrix["id"]]
        assert result["dependents_updated"]["queries"] == [query["id"]]
        p = Project.open(path)
        try:
            cfg = json.loads(p.query_one(
                "SELECT config FROM matrices WHERE item_id = ?",
                (matrix["id"],))["config"])
            assert len(cfg["rows"][0]["ids"]) > 1
            assert code in cfg["rows"][0]["ids"]
            assert len(cfg["columns"][0]["ids"]) > 1
            crit = json.loads(p.query_one(
                "SELECT criteria FROM queries WHERE item_id = ?",
                (query["id"],))["criteria"])["criteria"]
            # The original becomes a category, so the rewritten exact leaf
            # routes straight to the new subcodes (all refs moved there).
            assert crit["include_children"] is False
            assert code not in crit["codes"]
            assert len(crit["codes"]) >= 2
        finally:
            p.close()
        assert client.post("/api/v1/undo").status_code == 200
        p = Project.open(path)
        try:
            cfg = json.loads(p.query_one(
                "SELECT config FROM matrices WHERE item_id = ?",
                (matrix["id"],))["config"])
            assert cfg["rows"][0] == {"kind": "code", "id": code}
            crit = json.loads(p.query_one(
                "SELECT criteria FROM queries WHERE item_id = ?",
                (query["id"],))["criteria"])
            assert crit == {"criteria": {
                "code_id": code, "include_children": False}}
        finally:
            p.close()
        assert client.post("/api/v1/redo").status_code == 200
        p = Project.open(path)
        try:
            cfg = json.loads(p.query_one(
                "SELECT config FROM matrices WHERE item_id = ?",
                (matrix["id"],))["config"])
            assert len(cfg["rows"][0]["ids"]) > 1
        finally:
            p.close()
    finally:
        client.close()


def test_split_fingerprint_changes_when_passage_text_changes(tmp_path):
    path = tmp_path / "split-fp.qlx"
    p = Project.create(path, "Split FP")
    try:
        src = sources.add_text(p, "Interview", TEXT1)
        code = coding.create_code(p, "Trust")["id"]
        coding.assign_reference(p, code, src["item_id"], 4, 5)
        p.commit()
    finally:
        p.close()
    client = _client(path)
    try:
        body = {"code_id": code, "mode": "category", "default": "first",
                "new_codes": [{"name": "A"}, {"name": "B"}]}
        first = _preview(client, body)
        # Edit the source text within the same timestamp resolution.
        p = Project.open(path)
        try:
            p.execute("UPDATE sources SET plain_text = ? WHERE item_id = ?",
                      ("The price changed after the storm. Quota again.",
                       src["item_id"]))
            p.execute("UPDATE items SET modified_at = ? WHERE id = ?",
                      ("same-second", src["item_id"]))
            p.execute("UPDATE coding_references SET modified_at = ? "
                      "WHERE code_id = ?", ("same-second", code))
            p.commit()
        finally:
            p.close()
        second = _preview(client, body)
        assert second["fingerprint"] != first["fingerprint"]
        r = client.post("/api/v1/codebook/split", json={
            **body, "expected_fingerprint": first["fingerprint"]})
        assert r.status_code == 409, r.text
    finally:
        client.close()


def test_split_rewrites_ids_only_matrix_and_multicode_query_per_code(tmp_path):
    path = tmp_path / "split-deps2.qlx"
    p = Project.create(path, "Split Deps 2")
    try:
        src = sources.add_text(p, "Interview", TEXT1)
        code = coding.create_code(p, "Trust")["id"]
        other = coding.create_code(p, "Other")["id"]
        coding.assign_reference(p, code, src["item_id"], 4, 5)
        coding.assign_reference(p, other, src["item_id"], 28, 5)
        matrix = items.create(p, type=ItemType.MATRIX, name="Matrix ids")
        query = items.create(p, type=ItemType.QUERY, name="Query multi")
        p.execute(
            "INSERT INTO matrices (item_id, matrix_type, config, layout, data, "
            "modified_at) VALUES (?, 'coding', ?, '{}', '{}', 't')",
            (matrix["id"], json.dumps({
                "rows": [{"kind": "code", "ids": [code]}, {"id": code},
                         {"kind": "code", "id": code, "ids": [code]}],
                "columns": [{"kind": "code", "ids": [other, code]}],
            })))
        p.execute(
            "INSERT INTO queries (item_id, query_type, criteria, modified_at) "
            "VALUES (?, 'coding', ?, 't')",
            (query["id"], json.dumps({"criteria": {
                "codes": [code, other], "include_children": False}})))
        p.commit()
    finally:
        p.close()
    client = _client(path)
    try:
        body = {"code_id": code, "mode": "category", "default": "first",
                "new_codes": [{"name": "A"}, {"name": "B"}]}
        preview = _preview(client, body)
        r = client.post("/api/v1/codebook/split", json={
            **body, "expected_fingerprint": preview["fingerprint"],
            "expected_privacy_revision": 0})
        assert r.status_code == 200, r.text
        p = Project.open(path)
        try:
            cfg = json.loads(p.query_one(
                "SELECT config FROM matrices WHERE item_id = ?",
                (matrix["id"],))["config"])
            assert len(cfg["rows"][0]["ids"]) > 1
            assert code in cfg["rows"][0]["ids"]
            assert "id" not in cfg["rows"][1]
            assert len(cfg["rows"][1]["ids"]) > 1
            assert "id" not in cfg["rows"][2]
            assert len(cfg["rows"][2]["ids"]) > 1
            col_ids = cfg["columns"][0]["ids"]
            assert code in col_ids and other in col_ids
            # Split descendants are now included for the split code only.
            assert len(col_ids) > 2
            crit = json.loads(p.query_one(
                "SELECT criteria FROM queries WHERE item_id = ?",
                (query["id"],))["criteria"])["criteria"]
            # Existing exact codes are preserved; the split code expands to
            # its new subcodes (code itself is now a category).
            assert crit["include_children"] is False
            assert other in crit["codes"]
            assert code not in crit["codes"]
            assert len(crit["codes"]) > 2
        finally:
            p.close()
        assert client.post("/api/v1/undo").status_code == 200
        p = Project.open(path)
        try:
            cfg = json.loads(p.query_one(
                "SELECT config FROM matrices WHERE item_id = ?",
                (matrix["id"],))["config"])
            assert cfg["columns"][0]["ids"] == [other, code]
            crit = json.loads(p.query_one(
                "SELECT criteria FROM queries WHERE item_id = ?",
                (query["id"],))["criteria"])["criteria"]
            assert crit["codes"] == [code, other]
            assert crit["include_children"] is False
        finally:
            p.close()
    finally:
        client.close()


def test_split_rewrites_exact_qql_queries(tmp_path):
    from qualix.services import saved_queries
    path = tmp_path / "split-qql.qlx"
    p = Project.create(path, "Split QQL")
    try:
        src = sources.add_text(p, "S", "The quota changed after the storm.")
        code = coding.create_code(p, "Trust")["id"]
        coding.assign_reference(p, code, src["item_id"], 4, 5)
        queries = [
            saved_queries.create_query(
                p, name="Q1", query_type="qql",
                criteria={"expression": 'code_exact("Trust")'})["item_id"],
            saved_queries.create_query(
                p, name="Q2", query_type="qql",
                criteria={"expression": 'code("Trust", false)'})["item_id"],
            saved_queries.create_query(
                p, name="Q3", query_type="qql",
                criteria={"expression": "code_exact('Trust')"})["item_id"],
            saved_queries.create_query(
                p, name="Q4", query_type="qql",
                criteria={"expression": f'code("{code}")'})["item_id"],
        ]
        p.commit()
    finally:
        p.close()
    client = _client(path)
    try:
        body = {"code_id": code, "mode": "category", "default": "first",
                "new_codes": [{"name": "A"}, {"name": "B"}]}
        preview = _preview(client, body)
        r = client.post("/api/v1/codebook/split", json={
            **body, "expected_fingerprint": preview["fingerprint"],
            "expected_privacy_revision": 0})
        assert r.status_code == 200, r.text
        p = Project.open(path)
        try:
            for qid in queries:
                assert saved_queries.run_query(p, qid)["total"] == 1
            crit = json.loads(p.query_one(
                "SELECT criteria FROM queries WHERE item_id = ?",
                (queries[0],))["criteria"])
            assert crit["expression"].count("code_exact") == 2
        finally:
            p.close()
        assert client.post("/api/v1/undo").status_code == 200
        p = Project.open(path)
        try:
            crit = json.loads(p.query_one(
                "SELECT criteria FROM queries WHERE item_id = ?",
                (queries[0],))["criteria"])
            assert crit["expression"] == 'code_exact("Trust")'
        finally:
            p.close()
    finally:
        client.close()


def test_split_preview_blocks_qql_rewrite_over_limits(tmp_path):
    from qualix.services import saved_queries
    path = tmp_path / "split-qql-limit.qlx"
    p = Project.create(path, "Split QQL Limit")
    try:
        src = sources.add_text(p, "S", "The quota changed after the storm.")
        code = coding.create_code(p, "Trust")["id"]
        coding.assign_reference(p, code, src["item_id"], 4, 5)
        saved_queries.create_query(
            p, name="Deep", query_type="qql",
            criteria={"expression": "(" * 50 + 'code_exact("Trust")' + ")" * 50})
        p.commit()
    finally:
        p.close()
    client = _client(path)
    try:
        preview = _preview(client, {
            "code_id": code, "mode": "category", "default": "first",
            "new_codes": [{"name": "A"}, {"name": "B"}]})
        assert preview["can_split"] is False
        assert "saved_query_rewrite_limit" in preview["blockers"]
        r = client.post("/api/v1/codebook/split", json={
            "code_id": code, "mode": "category", "default": "first",
            "new_codes": [{"name": "A"}, {"name": "B"}]})
        assert r.status_code == 400, r.text
    finally:
        client.close()
