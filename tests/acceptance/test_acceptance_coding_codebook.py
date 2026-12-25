"""End-to-end acceptance tests for the coding workspace and codebook.

Each test reproduces a researcher workflow through the HTTP API (Starlette
TestClient) or the Typer CLI and asserts the behaviour designed in
research/gap-backlog/03-coding-codebook.md (GAP-CODE-01..11, GAP-CBOOK-01..09).
"""

from __future__ import annotations

import csv
import io
import json
import zipfile
from xml.etree import ElementTree as ET

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from qualix.cli import app as cli_app
from qualix.constants import ItemType
from qualix.db import Project
from qualix.services import (
    annotations,
    audit,
    coding,
    framework,
    items,
    matrices,
    relations,
    saved_queries,
    sets as sets_svc,
    sources as sources_svc,
    users as users_svc,
)
from qualix.web.app import create_app

TEXT = "The quota changed after the storm."
TEXT_FULL = "The quota changed after the storm. Quota again."


@pytest.fixture()
def client(tmp_path):
    path = tmp_path / "study.qlx"
    Project.create(path, "River study").close()
    c = TestClient(create_app(path))
    try:
        yield path, c
    finally:
        c.close()


# -- helpers ---------------------------------------------------------------

def _create_source(client: TestClient, name: str, text: str,
                   subtype: str | None = None) -> str:
    body: dict = {"name": name, "text": text}
    if subtype:
        body["subtype"] = subtype
    r = client.post("/api/v1/sources", json=body)
    assert r.status_code == 200, r.text
    return r.json()["source"]["item_id"]


def _create_item(client: TestClient, type_: str, name: str, **fields) -> dict:
    r = client.post("/api/v1/items", json={"type": type_, "name": name, **fields})
    assert r.status_code == 200, r.text
    return r.json()["item"]


def _create_code(client: TestClient, name: str, **fields) -> dict:
    return _create_item(client, "code", name, **fields)


def _create_folder(client: TestClient, name: str, **fields) -> dict:
    return _create_item(client, "folder", name, **fields)


def _healthy(client: TestClient, path) -> None:
    r = client.get("/api/v1/audit/verify")
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True, r.json()
    p = Project.open(path)
    try:
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def _table_counts(path) -> tuple[int, int, int]:
    """(coding_references, code items, event_log rows) for no-write checks."""
    p = Project.open(path)
    try:
        return (
            int(p.scalar("SELECT COUNT(*) FROM coding_references")),
            int(p.scalar("SELECT COUNT(*) FROM items WHERE type = 'code'")),
            int(p.scalar("SELECT COUNT(*) FROM event_log")),
        )
    finally:
        p.close()


def _result_total(payload: dict) -> int:
    for key in ("total", "total_segments", "segments"):
        if key in payload:
            return int(payload[key])
    raise AssertionError(f"no total in query result: {sorted(payload)}")


def _seed_codebook_project(p: Project, *, unused: bool = False) -> dict:
    """A small but full-featured codebook used by export/import tests."""
    src = sources_svc.add_text(p, "Interview", TEXT)
    folder = items.create(p, type=ItemType.FOLDER, name="Themes folder")
    cat = coding.create_code(p, "Sentiment", code_role="category")
    trust = coding.create_code(
        p, "Trust", parent_id=folder["id"], color_argb=0xFF336699,
        description="Core concept")
    sub = coding.create_code(
        p, "Sub code", parent_id=trust["id"],
        description="=formula-like description", aggregate=True,
        nickname="SubNick")
    coding.assign_reference(p, trust["id"], src["item_id"], 4, 5)
    coding.assign_reference(p, sub["id"], src["item_id"], 28, 5)
    blank = coding.create_code(p, "Unused") if unused else None
    p.commit()
    return {
        "src": src, "folder": folder, "cat": cat, "trust": trust,
        "sub": sub, "unused": blank,
    }


# -- 1. Coding workspace lifecycle -----------------------------------------

def test_http_coding_lifecycle_assign_batch_edit_uncode_undo_redo_persist(client):
    path, c = client
    sid = _create_source(c, "Interview", TEXT)
    quota = _create_code(c, "Quota")["id"]
    storm = _create_code(c, "Storm")["id"]
    q_start, q_len = 4, len("quota")
    s_start, s_len = 28, len("storm")

    # Single manual coding with duplicate detection and explicit duplicate.
    body = {"code_id": quota, "source_id": sid,
            "start_x": q_start, "length_x": q_len}
    r = c.post("/api/v1/references", json=body)
    assert r.status_code == 200, r.text
    first = r.json()
    assert first["duplicate"] is False
    ref = first["reference"]
    assert ref["coded_text"] == "quota"
    assert ref["anchor_state"] == "ok"
    ref_id = ref["id"]

    again = c.post("/api/v1/references", json=body)
    assert again.status_code == 200, again.text
    assert again.json()["duplicate"] is True
    assert again.json()["reference"]["id"] == ref_id

    forced = c.post("/api/v1/references", json={**body, "allow_duplicate": True})
    assert forced.status_code == 200, forced.text
    assert forced.json()["duplicate"] is False
    assert forced.json()["reference"]["id"] != ref_id
    dup_id = forced.json()["reference"]["id"]

    # Batch: two codes on one passage, one journal entry for the whole gesture.
    batch = c.post("/api/v1/references/batch", json={
        "code_ids": [quota, storm], "source_id": sid,
        "start_x": s_start, "length_x": s_len})
    assert batch.status_code == 200, batch.text
    b = batch.json()
    assert b["created_count"] == 2 and b["duplicate_count"] == 0
    assert [x["reference"]["coded_text"] for x in b["references"]] == [
        "storm", "storm"]
    batch_ids = {x["reference"]["id"] for x in b["references"]}

    assert c.post("/api/v1/undo").json()["undone"] is True
    ids = {x["id"] for x in c.get(f"/api/v1/sources/{sid}").json()["references"]}
    assert ids == {ref_id, dup_id}  # both batch refs removed together
    assert c.post("/api/v1/redo").json()["redone"] is True
    assert len(c.get(f"/api/v1/sources/{sid}").json()["references"]) == 4

    # Resize + recode in one PATCH is one undoable operation.
    r = c.patch(f"/api/v1/references/{ref_id}", json={
        "start_x": s_start, "length_x": s_len, "code_id": storm})
    assert r.status_code == 200, r.text
    edited = r.json()["reference"]
    assert edited["coded_text"] == "storm"
    assert edited["code_id"] == storm and edited["code_name"] == "Storm"
    assert c.post("/api/v1/undo").json()["undone"] is True
    old = next(x for x in c.get(f"/api/v1/sources/{sid}").json()["references"]
               if x["id"] == ref_id)
    assert (old["start_x"], old["length_x"], old["code_id"]) == (
        q_start, q_len, quota)
    assert c.post("/api/v1/redo").json()["redone"] is True

    # Uncode one reference, then restore with one Undo.
    victim = next(x for x in c.get(f"/api/v1/sources/{sid}").json()["references"]
                  if x["id"] in batch_ids and x["code_id"] == storm)["id"]
    r = c.delete(f"/api/v1/references/{victim}")
    assert r.status_code == 200 and r.json()["deleted"] is True
    assert len(c.get(f"/api/v1/sources/{sid}").json()["references"]) == 3
    assert c.post("/api/v1/undo").json()["undone"] is True
    refs = c.get(f"/api/v1/sources/{sid}").json()["references"]
    assert len(refs) == 4 and victim in {x["id"] for x in refs}

    _healthy(c, path)

    # Reopen: references, edits and the audit chain survive persistence.
    c2 = TestClient(create_app(path))
    try:
        reopened = c2.get(f"/api/v1/sources/{sid}").json()["references"]
        assert len(reopened) == 4
        edited_ref = next(x for x in reopened if x["id"] == ref_id)
        assert edited_ref["coded_text"] == "storm"
        assert edited_ref["code_id"] == storm
        assert c2.get("/api/v1/audit/verify").json()["ok"] is True
    finally:
        c2.close()


# -- 2. Strict span validation ---------------------------------------------

def test_strict_span_validation_no_writes_media_and_unicode(client):
    path, c = client
    sid = _create_source(c, "Interview", TEXT)
    quota = _create_code(c, "Quota")["id"]
    cat = _create_code(c, "Sentiment", role="category")["id"]
    limit = len(TEXT)
    base = {"code_id": quota, "source_id": sid, "start_x": 4, "length_x": 5}

    before = _table_counts(path)
    overlong_start = limit - 3
    bad_cases = [
        ({**base, "start_x": overlong_start, "length_x": 10}, 400,
         "Selection ends at character"),
        ({**base, "start_x": True}, 400, "must be an integer"),
        ({**base, "length_x": "5"}, 400, "must be an integer"),
        ({**base, "length_x": 2.5}, 400, "must be an integer"),
        ({**base, "length_x": 0}, 400, "length must be > 0"),
        ({**base, "start_x": -1}, 400, "non-negative"),
        ({**base, "bogus": 1}, 400, "unknown request field"),
        ({**base, "code_id": cat}, 400, "code_is_category"),
        ({**base, "code_id": "missing"}, 404, "not found"),
        ({**base, "source_id": "missing"}, 404, "not found"),
        ({**base, "created_by": "no-such-user"}, 400,
         "created_by user not found"),
        ({k: v for k, v in base.items() if k != "length_x"}, 400,
         "length_x is required"),
        ({k: v for k, v in base.items() if k != "start_x"}, 400,
         "start_x is required"),
        ({**base, "ref_type": "arbitrary"}, 400, "unsupported ref_type"),
        ({**base, "code_id": ""}, 400, "non-empty string"),
    ]
    for body, expected, fragment in bad_cases:
        r = c.post("/api/v1/references", json=body)
        assert r.status_code == expected, (body, r.status_code, r.text)
        assert fragment in r.text, (body, r.text)
        assert "error" in r.json()
    assert f"this source has {limit} characters" in c.post(
        "/api/v1/references",
        json={**base, "start_x": overlong_start, "length_x": 10}).text
    assert _table_counts(path) == before  # nothing coded, no audit noise

    # Empty text source is refused; media coordinate references stay possible.
    empty = _create_source(c, "Empty", "")
    r = c.post("/api/v1/references", json={
        "code_id": quota, "source_id": empty, "start_x": 0, "length_x": 1})
    assert r.status_code == 400 and "no text to code" in r.text
    audio = _create_source(c, "Audio", "", subtype="audio")
    r = c.post("/api/v1/references", json={
        "code_id": quota, "source_id": audio, "start_x": 0, "length_x": 0,
        "ref_type": "entire"})
    assert r.status_code == 200, r.text
    assert r.json()["reference"]["ref_type"] == "entire"
    img = _create_source(c, "Image", "", subtype="image")
    r = c.post("/api/v1/references", json={
        "code_id": quota, "source_id": img, "start_x": 1, "length_x": 99,
        "ref_type": "image"})
    assert r.status_code == 200, r.text
    r = c.post("/api/v1/references", json={
        "code_id": quota, "source_id": audio, "start_x": -1, "length_x": 2})
    assert r.status_code == 400

    # Unicode offsets are code points (CJK and emoji boundaries).
    cjk = _create_source(c, "CJK", "研究 😀 data")
    r = c.post("/api/v1/references", json={
        "code_id": quota, "source_id": cjk, "start_x": 0, "length_x": 2})
    assert r.status_code == 200 and r.json()["reference"]["coded_text"] == "研究"
    r = c.post("/api/v1/references", json={
        "code_id": quota, "source_id": cjk, "start_x": 3, "length_x": 1})
    assert r.status_code == 200 and r.json()["reference"]["coded_text"] == "😀"

    _healthy(c, path)


# -- 3. CLI coding workflow ------------------------------------------------

def test_cli_coding_workflow_and_friendly_errors(tmp_path):
    runner = CliRunner()
    path = tmp_path / "cli-study.qlx"

    res = runner.invoke(cli_app, ["--json", "init", str(path),
                                  "--title", "CLI Study"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["title"] == "CLI Study"

    res = runner.invoke(cli_app, ["--project", str(path), "--json", "add-text",
                                  "Interview", "--text", TEXT])
    assert res.exit_code == 0, res.output
    source = json.loads(res.output)
    sid = source["item_id"]

    res = runner.invoke(cli_app, ["--project", str(path), "--json",
                                  "add-code", "Quota", "--description",
                                  "Price quota"])
    assert res.exit_code == 0, res.output
    quota = json.loads(res.output)["id"]
    assert quota

    res = runner.invoke(cli_app, ["--project", str(path), "--json",
                                  "add-code", "Storm"])
    assert res.exit_code == 0, res.output

    res = runner.invoke(cli_app, ["--project", str(path), "--json", "code",
                                  "Quota", "Interview", "4", "5"])
    assert res.exit_code == 0, res.output
    ref = json.loads(res.output)
    assert ref["coded_text"] == "quota" and ref["duplicate"] is False
    ref_id = ref["id"]

    res = runner.invoke(cli_app, ["--project", str(path), "--json", "code",
                                  "Quota", "Interview", "4", "5"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["duplicate"] is True
    assert json.loads(res.output)["id"] == ref_id

    res = runner.invoke(cli_app, ["--project", str(path), "--json", "code",
                                  "Quota", "Interview", "4", "5",
                                  "--allow-duplicate"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["duplicate"] is False
    assert json.loads(res.output)["id"] != ref_id

    # Overlong span is a friendly error with no traceback and no rows written.
    res = runner.invoke(cli_app, ["--project", str(path), "--json", "code",
                                  "Storm", "Interview", "20", "999"])
    assert res.exit_code == 1, res.output
    assert "Traceback" not in res.output
    assert "Selection ends at character" in res.output
    err = json.loads(res.output)
    assert err["error_type"] == "ValueError"
    assert _table_counts(path)[0] == 2

    res = runner.invoke(cli_app, ["--project", str(path), "--json", "code",
                                  "Storm", "Interview", "28", "5"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["coded_text"] == "storm"

    res = runner.invoke(cli_app, ["--project", str(path), "--json", "codes"])
    assert res.exit_code == 0, res.output
    rows = {row["name"]: row for row in json.loads(res.output)}
    assert rows["Quota"]["reference_count"] == 2
    assert rows["Storm"]["reference_count"] == 1
    assert rows["Quota"]["description"] == "Price quota"

    # Local --json after a subcommand works for codebook tree.
    res = runner.invoke(cli_app, ["--project", str(path), "codebook", "tree",
                                  "--json"])
    assert res.exit_code == 0, res.output
    tree = json.loads(res.output)
    nodes = {n["name"]: n for n in tree["flat"]}
    assert nodes["Quota"]["counts"]["own"]["references"] == 2
    assert nodes["Storm"]["counts"]["own"]["references"] == 1

    res = runner.invoke(cli_app, ["--project", str(path), "--json",
                                  "audit-verify"])
    assert res.exit_code == 0 and json.loads(res.output)["ok"] is True

    res = runner.invoke(cli_app, ["--project", str(path), "--json", "undo"])
    assert res.exit_code == 0 and json.loads(res.output)["undone"] is True
    assert _table_counts(path)[0] == 2
    res = runner.invoke(cli_app, ["--project", str(path), "--json", "redo"])
    assert res.exit_code == 0 and json.loads(res.output)["redone"] is True
    assert _table_counts(path)[0] == 3

    p = Project.open(path)
    try:
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()
    assert sid


# -- 4. CLI codebook integrity workflow ------------------------------------

def test_cli_codebook_tree_dependencies_delete_dry_run_apply_undo(tmp_path):
    runner = CliRunner()
    path = tmp_path / "cb-cli.qlx"
    p = Project.create(path, "CB CLI")
    try:
        src = sources_svc.add_text(p, "Interview", "alpha beta gamma")
        a = coding.create_code(p, "Theme A")
        b = coding.create_code(p, "Theme B")
        coding.code_span(p, a["id"], src["item_id"], 0, 5)
        coding.code_span(p, b["id"], src["item_id"], 6, 4)
        fw = framework.create(p, "FW", row_ids=[src["item_id"]],
                              column_ids=[a["id"], b["id"]])
        framework.set_summary(p, fw["item_id"], src["item_id"], a["id"],
                              "Summary A")
        p.commit()
    finally:
        p.close()

    res = runner.invoke(cli_app, ["--project", str(path), "codebook", "tree",
                                  "--json", "--no-empty", "--sort", "references"])
    assert res.exit_code == 0, res.output
    tree = json.loads(res.output)
    assert [n["name"] for n in tree["roots"]] == ["Theme A", "Theme B"]
    assert tree["roots"][0]["counts"]["own"]["references"] == 1

    res = runner.invoke(cli_app, ["--project", str(path), "codebook",
                                  "dependencies", "Theme A", "--children",
                                  "--json"])
    assert res.exit_code == 0, res.output
    deps = json.loads(res.output)
    assert deps["counts"]["references"] == 1
    assert any(m["item_id"] == fw["item_id"]
               for m in deps["details"]["framework_matrices"])

    res = runner.invoke(cli_app, ["--project", str(path), "--json", "codebook",
                                  "delete", "Theme A", "--dry-run"])
    assert res.exit_code == 0, res.output
    preview = json.loads(res.output)
    assert preview["can_delete"] is True
    assert preview["counts"]["references"] == 1
    assert preview["counts"]["framework_matrices"] == 1
    assert preview["fingerprint"]
    p = Project.open(path)
    try:
        assert items.get(p, a["id"]) is not None  # dry-run made no change
    finally:
        p.close()

    res = runner.invoke(cli_app, ["--project", str(path), "--json", "codebook",
                                  "delete", "Theme A", "--strategy",
                                  "delete_subtree", "--fingerprint",
                                  preview["fingerprint"]])
    assert res.exit_code == 0, res.output
    result = json.loads(res.output)
    assert result["deleted"] is True
    p = Project.open(path)
    try:
        assert items.get(p, a["id"]) is None
        view = framework.view(p, fw["item_id"])
        assert [c["id"] for c in view["columns"]] == [b["id"]]
    finally:
        p.close()

    res = runner.invoke(cli_app, ["--project", str(path), "--json", "undo"])
    assert res.exit_code == 0 and json.loads(res.output)["undone"] is True
    p = Project.open(path)
    try:
        assert items.get(p, a["id"]) is not None
        view = framework.view(p, fw["item_id"])
        assert {c["id"] for c in view["columns"]} == {a["id"], b["id"]}
        assert view["cells"][f"{src['item_id']}|{a['id']}"]["summary"] == "Summary A"
    finally:
        p.close()

    res = runner.invoke(cli_app, ["--project", str(path), "--json",
                                  "audit-verify"])
    assert res.exit_code == 0 and json.loads(res.output)["ok"] is True


# -- 5. Designed CLI command family (GAP-CODE-11) ---------------------------

def test_cli_coding_and_codebook_command_families_follow_spec(tmp_path):
    """GAP-CODE-11: a full `coding` and `codebook` CLI family with local JSON."""
    runner = CliRunner()
    path = tmp_path / "cli-spec.qlx"
    p = Project.create(path, "CLI Spec")
    try:
        sources_svc.add_text(p, "Interview", TEXT)
        coding.create_code(p, "Theme A")
        coding.create_code(p, "Theme B")
        p.commit()
    finally:
        p.close()

    issues: list[str] = []

    res = runner.invoke(cli_app, ["coding", "--help"])
    if res.exit_code != 0:
        issues.append("no `coding` command group")
    else:
        for sub in ("assign", "in-vivo", "resize", "recode", "uncode",
                    "prefs", "recent", "favorites", "shortcut"):
            if sub not in res.output:
                issues.append(f"`coding {sub}` missing")

    res = runner.invoke(cli_app, ["codebook", "--help"])
    if res.exit_code != 0:
        issues.append("`codebook --help` failed")
    else:
        for sub in ("merge", "split", "export", "import", "add", "edit",
                    "move", "show"):
            if sub not in res.output:
                issues.append(f"`codebook {sub}` missing")

    attempts = [
        ("coding assign", ["--project", str(path), "--json", "coding",
                           "assign", "--code", "Theme A", "--source",
                           "Interview", "--whole"]),
        ("coding prefs", ["--project", str(path), "coding", "prefs", "--json"]),
        ("codebook merge", ["--project", str(path), "codebook", "merge",
                            "Theme B", "--into", "Theme A", "--dry-run",
                            "--json"]),
        ("codebook export", ["--project", str(path), "codebook", "export",
                             "--format", "csv", "--out",
                             str(tmp_path / "cb.csv"), "--json"]),
    ]
    for label, args in attempts:
        res = runner.invoke(cli_app, args)
        if res.exit_code != 0:
            issues.append(f"`{label}` unavailable (exit {res.exit_code})")

    res = runner.invoke(cli_app, [
        "--project", str(path), "add-code", "Quota 2", "--nickname", "Q2",
        "--role", "theme", "--color", "#336699", "--aggregate", "--json"])
    if res.exit_code != 0:
        issues.append("`add-code` lacks property options and/or local --json")

    res = runner.invoke(cli_app, ["--project", str(path), "codes", "--json"])
    if res.exit_code != 0:
        issues.append("`codes --json` (local option) failed")

    try:
        res = runner.invoke(cli_app, ["--project", str(path), "add-code",
                                      "Bad/Name"], catch_exceptions=False)
        if res.exit_code == 0 or "error" not in res.output.lower():
            issues.append("`add-code` invalid name did not report a friendly error")
    except Exception as exc:  # raw traceback/exception rather than _fail
        issues.append(
            f"`add-code` invalid name raised raw {type(exc).__name__} "
            "instead of a friendly error")

    assert not issues, (
        "Designed CLI coding/codebook command family (GAP-CODE-11) is "
        "incomplete: " + "; ".join(issues))


# -- 6. Coder attribution --------------------------------------------------

def test_coder_attribution_filters_codes_tree_source_and_coders_endpoint(client):
    path, c = client
    sid = _create_source(c, "Interview", TEXT)
    quota = _create_code(c, "Quota")["id"]
    storm = _create_code(c, "Storm")["id"]
    alice = c.post("/api/v1/users", json={"name": "Alice", "initials": "AL"}
                   ).json()["user"]
    bob = c.post("/api/v1/users", json={"name": "Bob", "initials": "BO"}
                 ).json()["user"]

    # Same span coded by two different people is inter-coder evidence, not a dup.
    r = c.post("/api/v1/references", json={
        "code_id": quota, "source_id": sid, "start_x": 4, "length_x": 5,
        "created_by": alice["id"]})
    assert r.status_code == 200 and r.json()["duplicate"] is False
    r = c.post("/api/v1/references", json={
        "code_id": quota, "source_id": sid, "start_x": 4, "length_x": 5,
        "created_by": bob["id"]})
    assert r.status_code == 200 and r.json()["duplicate"] is False
    r = c.post("/api/v1/references", json={
        "code_id": storm, "source_id": sid, "start_x": 28, "length_x": 5,
        "created_by": alice["id"]})
    assert r.status_code == 200
    r = c.post("/api/v1/references", json={
        "code_id": storm, "source_id": sid, "start_x": 0, "length_x": 3})
    assert r.status_code == 200

    coders = {x["name"]: x for x in c.get("/api/v1/coders").json()["coders"]}
    assert coders["Alice"]["reference_count"] == 2
    assert coders["Bob"]["reference_count"] == 1
    assert "AI Agent" in coders

    detail = c.get(f"/api/v1/codes/{quota}?coder={alice['id']}").json()
    assert detail["total_references"] == 2
    assert [r["created_by"] for r in detail["references"]] == [alice["id"]]
    assert detail["references"][0]["coded_text"] == "quota"
    assert detail["counts"]["own"]["references"] == 1

    def tree_counts(coder: str | None) -> dict[str, tuple[int, int]]:
        qs = "" if coder is None else f"?coder={coder}"
        r = c.get("/api/v1/codebook/tree" + qs)
        assert r.status_code == 200, r.text
        return {
            n["name"]: (n["counts"]["own"]["references"],
                        n["counts"]["rollup"]["references"])
            for n in r.json()["flat"] if n["type"] == "code"
        }

    assert tree_counts(None) == {"Quota": (2, 2), "Storm": (2, 2)}
    assert tree_counts("human") == {"Quota": (2, 2), "Storm": (2, 2)}
    assert tree_counts("ai") == {"Quota": (0, 0), "Storm": (0, 0)}
    assert tree_counts("unattributed") == {"Quota": (0, 0), "Storm": (1, 1)}
    assert tree_counts(alice["id"]) == {"Quota": (1, 1), "Storm": (1, 1)}
    assert tree_counts("Alice") == {"Quota": (1, 1), "Storm": (1, 1)}
    assert c.get("/api/v1/codebook/tree?coder=nope").status_code == 400

    src = c.get(f"/api/v1/sources/{sid}?coder={alice['id']}").json()
    assert len(src["references"]) == 2 and src["total_references"] == 4
    bad = c.post("/api/v1/references", json={
        "code_id": quota, "source_id": sid, "start_x": 0, "length_x": 3,
        "created_by": "nope"})
    assert bad.status_code == 400 and "created_by user not found" in bad.text

    _healthy(c, path)
    c2 = TestClient(create_app(path))
    try:
        detail = c2.get(f"/api/v1/codes/{quota}?coder={bob['id']}").json()
        assert detail["references"][0]["created_by"] == bob["id"]
    finally:
        c2.close()


# -- 7. Coding preferences ------------------------------------------------

def test_coding_preferences_explicit_endpoints_persist_and_are_not_journaled(client):
    path, c = client
    sid = _create_source(c, "Interview", TEXT)
    quota = _create_code(c, "Quota")["id"]
    storm = _create_code(c, "Storm")["id"]
    cat = _create_code(c, "Sentiment", role="category")["id"]

    prefs = c.get("/api/v1/coding/prefs").json()
    assert prefs["recent"] == [] and prefs["favorites"] == []
    assert set(prefs["shortcuts"]) == {str(i) for i in range(1, 10)}
    assert prefs["privacy_revision"] == 0

    r = c.post("/api/v1/coding/recent", json={"code_ids": [quota, cat, quota]})
    assert r.status_code == 200, r.text
    assert [x["code_id"] for x in r.json()["recent"]] == [quota]
    assert r.json()["last_code_id"] == quota
    assert r.json()["recent"][0]["use_count"] == 1
    r = c.post("/api/v1/coding/recent", json={"code_ids": [storm]})
    assert r.status_code == 200
    assert {x["name"] for x in r.json()["recent"]} == {"Quota", "Storm"}
    assert len(c.get("/api/v1/coding/prefs?recent_limit=1").json()["recent"]) == 1
    for qs in ("recent_limit=0", "recent_limit=101", "recent_limit=abc",
               "bogus=1"):
        assert c.get("/api/v1/coding/prefs?" + qs).status_code == 400
    assert c.post("/api/v1/coding/recent", json={
        "code_ids": [quota], "bogus": 1}).status_code == 400

    # Favourites are ordered and reject categories and bad input.
    assert c.post(f"/api/v1/coding/favorites/{storm}",
                  json={"ordinal": 1}).json()["favorite"] is True
    assert c.post(f"/api/v1/coding/favorites/{quota}",
                  json={"ordinal": 0}).json()["favorite"] is True
    favs = c.get("/api/v1/coding/prefs").json()["favorites"]
    assert [x["code_id"] for x in favs] == [quota, storm]
    assert c.post(f"/api/v1/coding/favorites/{quota}",
                  json={"favorite": False}).json()["favorite"] is False
    assert [x["code_id"] for x in
            c.get("/api/v1/coding/prefs").json()["favorites"]] == [storm]
    assert c.post(f"/api/v1/coding/favorites/{cat}", json={}).status_code == 400
    assert c.post(f"/api/v1/coding/favorites/{storm}",
                  json={"bogus": 1}).status_code == 400
    assert c.post(f"/api/v1/coding/favorites/{storm}",
                  json={"favorite": "yes"}).status_code == 400

    # Shortcut slots: one slot per code, clear, range and category validation.
    assert c.put("/api/v1/coding/shortcuts/3",
                 json={"code_id": storm}).status_code == 200
    assert c.put("/api/v1/coding/shortcuts/5",
                 json={"code_id": storm}).status_code == 200
    shortcuts = c.get("/api/v1/coding/prefs").json()["shortcuts"]
    assert shortcuts["3"] is None
    assert shortcuts["5"]["code_id"] == storm
    assert c.put("/api/v1/coding/shortcuts/5",
                 json={"code_id": None}).json()["code_id"] is None
    for slot, body in (("10", {"code_id": storm}), ("0", {"code_id": storm}),
                       ("x", {"code_id": storm}),
                       ("2", {"code_id": cat}),
                       ("2", {"bogus": 1}),
                       ("2", {"code_id": ""})):
        assert c.put("/api/v1/coding/shortcuts/" + slot,
                     json=body).status_code == 400

    # Persist favourites/shortcuts/recents across reopen.
    assert c.post(f"/api/v1/coding/favorites/{quota}", json={}).status_code == 200
    assert c.put("/api/v1/coding/shortcuts/2",
                 json={"code_id": quota}).status_code == 200
    c2 = TestClient(create_app(path))
    try:
        prefs = c2.get("/api/v1/coding/prefs").json()
        assert [x["code_id"] for x in prefs["favorites"]] == [storm, quota]
        assert prefs["shortcuts"]["2"]["code_id"] == quota
        assert {x["name"] for x in prefs["recent"]} == {"Quota", "Storm"}

        # Preference writes are not journaled: Undo reverts the coding action.
        r = c2.post("/api/v1/references", json={
            "code_id": quota, "source_id": sid, "start_x": 4, "length_x": 5})
        assert r.status_code == 200
        assert c2.put("/api/v1/coding/shortcuts/1",
                      json={"code_id": quota}).status_code == 200
        r = c2.post("/api/v1/undo")
        assert r.status_code == 200 and r.json()["undone"] is True
        assert c2.get(f"/api/v1/sources/{sid}").json()["references"] == []
        prefs = c2.get("/api/v1/coding/prefs").json()
        assert prefs["shortcuts"]["1"]["code_id"] == quota
        assert prefs["shortcuts"]["2"] is None
        assert [x["code_id"] for x in prefs["favorites"]] == [storm, quota]
        assert {x["name"] for x in prefs["recent"]} == {"Quota", "Storm"}
    finally:
        c2.close()
    _healthy(c, path)


# -- 8. Recents update on coding (GAP-CODE-05) ------------------------------

def test_coding_action_updates_recent_codes_automatically(client):
    """GAP-CODE-05 R1/R3: user-facing coding updates recent/last preferences."""
    path, c = client
    sid = _create_source(c, "Interview", TEXT)
    quota = _create_code(c, "Quota")["id"]
    storm = _create_code(c, "Storm")["id"]
    issues: list[str] = []

    r = c.post("/api/v1/references", json={
        "code_id": quota, "source_id": sid, "start_x": 4, "length_x": 5})
    assert r.status_code == 200, r.text
    prefs = c.get("/api/v1/coding/prefs").json()
    if [x["code_id"] for x in prefs["recent"]] != [quota]:
        issues.append(
            "POST /references did not record the code in recent "
            f"(got {[x['code_id'] for x in prefs['recent']]})")
    if prefs["last_code_id"] != quota:
        issues.append("last_code_id was not updated by POST /references")

    r = c.post("/api/v1/references/batch", json={
        "code_ids": [storm], "source_id": sid, "start_x": 28, "length_x": 5})
    assert r.status_code == 200, r.text
    prefs = c.get("/api/v1/coding/prefs").json()
    if storm not in {x["code_id"] for x in prefs["recent"]}:
        issues.append("batch coding did not record the code in recent")

    r = c.post("/api/v1/references/in-vivo", json={
        "name": "Storm theme", "source_id": sid, "start_x": 28, "length_x": 5})
    assert r.status_code == 200, r.text
    invivo_id = r.json()["code"]["id"]
    prefs = c.get("/api/v1/coding/prefs").json()
    if invivo_id not in {x["code_id"] for x in prefs["recent"]}:
        issues.append("in-vivo coding did not record the new code in recent")

    assert not issues, (
        "Successful user-facing coding did not update recent/last-code "
        "preferences as designed (GAP-CODE-05 R1/R3): " + "; ".join(issues))


# -- 9. In-vivo coding -----------------------------------------------------

def test_in_vivo_creates_code_and_references_atomically_with_undo(client):
    path, c = client
    text = "The river matters to residents."
    sid = _create_source(c, "Interview", text)
    folder = _create_folder(c, "Themes")["id"]
    storm = _create_code(c, "Storm")["id"]
    cat = _create_code(c, "Sentiment", role="category")["id"]
    alice = c.post("/api/v1/users", json={"name": "Alice", "initials": "AL"}
                   ).json()["user"]["id"]
    before = _table_counts(path)

    base = {
        "name": "river matters", "source_id": sid,
        "start_x": text.index("river"), "length_x": len("river matters"),
        "parent_id": folder, "code_ids": [storm],
        "created_by": alice, "expected_privacy_revision": 0,
    }
    bad_cases = [
        ({**base, "expected_privacy_revision": 99}, 409, "privacy revision"),
        ({**base, "length_x": 999}, 400, "Selection ends at character"),
        ({**base, "code_ids": [storm, cat]}, 400, "code_is_category"),
        ({**base, "name": "Bad/Name"}, 400, "code name must not contain"),
        ({**base, "parent_id": sid}, 400, "parent must be"),
        ({**base, "bogus": 1}, 400, "unknown request field"),
    ]
    for body, expected, fragment in bad_cases:
        r = c.post("/api/v1/references/in-vivo", json=body)
        assert r.status_code == expected, (body, r.status_code, r.text)
        assert fragment in r.text, (body, r.text)
    assert _table_counts(path) == before  # no orphan codes or references

    r = c.post("/api/v1/references/in-vivo", json=base)
    assert r.status_code == 200, r.text
    result = r.json()
    code = result["code"]
    assert code["name"] == "river matters"
    assert code["parent_id"] == folder
    assert code["hierarchical_name"].startswith("Themes")
    assert result["created_count"] == 2 and result["duplicate_count"] == 0
    assert {x["code_id"] for x in result["references"]} == {code["id"], storm}
    assert all(x["reference"]["coded_text"] == "river matters"
               for x in result["references"])
    assert all(x["reference"]["created_by"] == alice
               for x in result["references"])
    tree = c.get("/api/v1/codebook/tree").json()
    node = next(n for n in tree["flat"] if n["id"] == code["id"])
    assert node["counts"]["own"]["references"] == 1

    # One Undo removes the new code and both references.
    assert c.post("/api/v1/undo").json()["undone"] is True
    assert c.get(f"/api/v1/codes/{code['id']}").status_code == 404
    assert c.get(f"/api/v1/sources/{sid}").json()["references"] == []
    assert c.post("/api/v1/redo").json()["redone"] is True
    assert c.get(f"/api/v1/codes/{code['id']}").status_code == 200
    assert len(c.get(f"/api/v1/sources/{sid}").json()["references"]) == 2
    _healthy(c, path)


# -- 10. In-vivo reuse existing sibling (GAP-CODE-03) -----------------------

def test_in_vivo_reuses_existing_sibling_code_by_default(client):
    """GAP-CODE-03: re-coding the same passage reuses the existing code."""
    _path, c = client
    text = "The river matters to residents."
    sid = _create_source(c, "Interview", text)
    body = {"name": "river matters", "source_id": sid,
            "start_x": text.index("river"),
            "length_x": len("river matters")}
    first = c.post("/api/v1/references/in-vivo", json=body)
    assert first.status_code == 200, first.text
    existing_id = first.json()["code"]["id"]

    second = c.post("/api/v1/references/in-vivo", json=body)
    assert second.status_code == 200, (
        "Second in-vivo coding of the same selection should reuse the "
        f"existing sibling code (GAP-CODE-03), got {second.status_code}: "
        f"{second.text}")
    data = second.json()
    assert data["code"]["id"] == existing_id
    assert data.get("code_created") is False
    assert any(x["duplicate"] for x in data["references"])
    count = Project.open(_path)
    try:
        assert count.scalar(
            "SELECT COUNT(*) FROM items WHERE type = 'code' AND name = ?",
            ("river matters",)) == 1
    finally:
        count.close()


# -- 11. Code properties ----------------------------------------------------

def test_code_properties_full_roundtrip_role_and_undo(client):
    path, c = client
    folder = _create_folder(c, "Themes")["id"]
    storm = _create_code(c, "Storm", parent_id=folder, nickname="ST")["id"]
    _create_code(c, "Sentiment", role="category")
    quota_item = _create_code(
        c, "Quota", parent_id=folder, nickname="Q", description="old",
        color_argb=0xFF112233, aggregate=True)
    quota = quota_item["id"]
    sub = _create_code(c, "Sub", parent_id=quota)["id"]
    assert quota_item["hierarchical_name"] == "Themes\\Quota"

    r = c.patch(f"/api/v1/codes/{quota}", json={
        "name": "Quota rules", "nickname": "Quo",
        "description": "Line1\nLine2", "aggregate": False,
        "color_argb": 0xFF336699, "role": "theme"})
    assert r.status_code == 200, r.text
    code = r.json()["code"]
    assert code["name"] == "Quota rules"
    assert code["nickname"] == "Quo"
    assert code["description"] == "Line1\nLine2"
    assert int(code["aggregate"]) == 0
    assert code["color_argb"] == 0xFF336699
    assert code["hierarchical_name"] == "Themes\\Quota rules"
    assert c.get(f"/api/v1/codes/{sub}").json()["code"]["hierarchical_name"] == \
        "Themes\\Quota rules\\Sub"
    row = next(x for x in c.get("/api/v1/codes").json()["codes"]
               if x["code_id"] == quota)
    assert row["nickname"] == "Quo" and row["description"] == "Line1\nLine2"
    assert row["aggregate"] is False and row["color_argb"] == 0xFF336699

    # The whole PATCH is one journal entry; undo restores paths and fields.
    assert c.post("/api/v1/undo").json()["command_type"] == "code.update"
    restored = c.get(f"/api/v1/codes/{quota}").json()["code"]
    assert restored["name"] == "Quota" and restored["nickname"] == "Q"
    assert restored["description"] == "old"
    assert int(restored["aggregate"]) == 1
    assert restored["color_argb"] == 0xFF112233
    assert restored["hierarchical_name"] == "Themes\\Quota"
    assert c.get(f"/api/v1/codes/{sub}").json()["code"]["hierarchical_name"] == \
        "Themes\\Quota\\Sub"
    assert c.post("/api/v1/redo").json()["redone"] is True

    # Duplicate sibling names and duplicate nicknames conflict case-folded.
    assert c.patch(f"/api/v1/codes/{quota}",
                   json={"name": "STORM"}).status_code == 409
    assert c.patch(f"/api/v1/codes/{storm}",
                   json={"nickname": "NICK"}).status_code == 200
    assert c.patch(f"/api/v1/codes/{quota}",
                   json={"nickname": "nick"}).status_code == 409

    bad_cases = [
        {"bogus": 1}, {}, {"name": ""}, {"name": "a/b"}, {"name": "a\\b"},
        {"name": "x" * 256}, {"nickname": "x" * 65}, {"nickname": "a/b"},
        {"description": 123}, {"role": "bogus"}, {"code_role": "bogus"},
        {"aggregate": 1}, {"aggregate": "yes"},
        {"color_argb": True}, {"color_argb": -1},
        {"color_argb": 4294967296}, {"color_argb": "red"},
    ]
    for body in bad_cases:
        r = c.patch(f"/api/v1/codes/{quota}", json=body)
        assert r.status_code == 400, (body, r.status_code, r.text)
    assert c.patch("/api/v1/codes/missing",
                   json={"name": "X"}).status_code == 404
    assert c.patch(f"/api/v1/codes/{storm}",
                   json={"color_argb": 0}).json()["code"]["color_argb"] == 0

    # A code with own references cannot become a category; after removing
    # them it can, is then refused for coding, and can be converted back.
    sid = _create_source(c, "Interview", "alpha beta quota")
    r = c.post("/api/v1/references", json={
        "code_id": quota, "source_id": sid, "start_x": 11, "length_x": 5})
    assert r.status_code == 200, r.text
    ref_id = r.json()["reference"]["id"]
    r = c.patch(f"/api/v1/codes/{quota}", json={"role": "category"})
    assert r.status_code == 409 and "own coding reference" in r.text
    assert c.delete(f"/api/v1/references/{ref_id}").json()["deleted"] is True
    assert c.patch(f"/api/v1/codes/{quota}",
                   json={"role": "category"}).json()["code"]["code_role"] == \
        "category"
    r = c.post("/api/v1/references", json={
        "code_id": quota, "source_id": sid, "start_x": 0, "length_x": 5})
    assert r.status_code == 400 and "code_is_category" in r.text
    assert c.patch(f"/api/v1/codes/{quota}",
                   json={"code_role": "theme"}).json()["code"]["code_role"] == \
        "theme"
    assert c.post("/api/v1/references", json={
        "code_id": quota, "source_id": sid, "start_x": 0,
        "length_x": 5}).status_code == 200
    _healthy(c, path)


# -- 12. Codebook tree and roll-ups -----------------------------------------

def test_codebook_tree_folders_own_rollup_counts_coder_filter_and_include_empty(client):
    path, c = client
    text = "alpha beta quota gamma delta"
    sid = _create_source(c, "Interview", text)
    fieldwork = _create_folder(c, "Fieldwork")["id"]
    env = _create_code(
        c, "Environment", parent_id=fieldwork, nickname="Env", aggregate=True,
        color_argb=0xFF336699, description="Places")["id"]
    alpha = _create_code(c, "Alpha", parent_id=env)["id"]
    quota = _create_code(c, "Quota", parent_id=env)["id"]
    sent = _create_code(c, "Sentiment", role="category")["id"]
    pos = _create_code(c, "Positive", parent_id=sent)["id"]
    _create_code(c, "Unused")
    _create_folder(c, "Empty folder")
    empty_parent = _create_folder(c, "Empty parent")["id"]
    _create_code(c, "Gone", parent_id=empty_parent)
    alice = c.post("/api/v1/users", json={"name": "Alice", "initials": "AL"}
                   ).json()["user"]["id"]

    refs = [(env, 6, 4), (alpha, 0, 5), (alpha, 11, 5), (quota, 0, 5),
            (quota, 17, 5), (pos, 17, 5)]
    for cid, st, ln in refs:
        r = c.post("/api/v1/references", json={
            "code_id": cid, "source_id": sid, "start_x": st, "length_x": ln})
        assert r.status_code == 200, r.text
    r = c.post("/api/v1/references", json={
        "code_id": alpha, "source_id": sid, "start_x": 23, "length_x": 5,
        "created_by": alice})
    assert r.status_code == 200, r.text

    tree = c.get("/api/v1/codebook/tree").json()
    assert tree["total"] == 7 and tree["folders"] == 3
    nodes = {n["name"]: n for n in tree["flat"]}
    env_node = nodes["Environment"]
    assert env_node["depth"] == 1 and env_node["role"] == "theme"
    assert env_node["aggregate"] is True and env_node["nickname"] == "Env"
    assert env_node["color_argb"] == 0xFF336699
    assert env_node["description"] == "Places"
    assert env_node["counts"]["own"]["references"] == 1
    assert env_node["counts"]["own"]["coded_chars"] == 4
    assert env_node["counts"]["rollup"]["references"] == 6
    assert env_node["counts"]["rollup"]["coded_chars"] == 24
    assert env_node["counts"]["rollup"]["descendant_codes"] == 2
    assert env_node["counts"]["rollup"]["chars_total"] == len(text)
    field_node = nodes["Fieldwork"]
    assert field_node["type"] == "folder" and field_node["role"] is None
    assert field_node["counts"]["own"]["references"] == 0
    assert field_node["counts"]["rollup"]["references"] == 6
    assert field_node["counts"]["rollup"]["descendant_codes"] == 3
    assert nodes["Alpha"]["counts"]["own"]["references"] == 3
    assert nodes["Quota"]["counts"]["own"]["references"] == 2
    sent_node = nodes["Sentiment"]
    assert sent_node["role"] == "category"
    assert sent_node["counts"]["own"] == {
        "references": 0, "sources": 0, "coded_chars": 0,
        "chars_total": 0, "coverage": 0.0}
    assert sent_node["counts"]["rollup"]["references"] == 1
    assert sent_node["counts"]["rollup"]["descendant_codes"] == 1
    assert sent_node["counts"]["rollup"]["categories_included"] == 1
    assert nodes["Positive"]["counts"]["own"]["references"] == 1
    assert nodes["Unused"]["counts"]["rollup"]["references"] == 0

    # Coder filter restricts both own and roll-up counts.
    def coder_counts(coder: str):
        r = c.get("/api/v1/codebook/tree?coder=" + coder)
        assert r.status_code == 200, r.text
        return {n["name"]: n["counts"] for n in r.json()["flat"]}

    alice_counts = coder_counts(alice)
    assert alice_counts["Alpha"]["own"]["references"] == 1
    assert alice_counts["Environment"]["rollup"]["references"] == 1
    assert alice_counts["Environment"]["rollup"]["coded_chars"] == 5
    assert alice_counts["Quota"]["rollup"]["references"] == 0
    assert alice_counts["Positive"]["rollup"]["references"] == 0
    assert coder_counts("unattributed")["Environment"]["rollup"] == {
        **alice_counts["Environment"]["rollup"],
        "references": 5, "coded_chars": 19, "coverage": 19 / len(text),
    }
    assert coder_counts("ai")["Environment"]["rollup"]["references"] == 0
    assert coder_counts("human")["Environment"]["rollup"]["references"] == 6
    assert coder_counts("Alice")["Alpha"]["own"]["references"] == 1

    # include_folders=false flattens folders; include_empty=false drops empty
    # codes and parents whose children are all empty (leaf folders stay).
    flat_tree = c.get("/api/v1/codebook/tree?include_folders=false").json()
    assert flat_tree["folders"] == 0
    flat_by_name = {n["name"]: n for n in flat_tree["flat"]}
    assert flat_by_name["Environment"]["depth"] == 0
    assert flat_by_name["Alpha"]["depth"] == 1

    non_empty = c.get("/api/v1/codebook/tree?include_empty=false").json()
    names = {n["name"] for n in non_empty["flat"]}
    assert {"Unused", "Gone", "Empty parent"}.isdisjoint(names)
    assert {"Environment", "Sentiment", "Positive", "Fieldwork",
            "Empty folder"} <= names

    by_name = c.get("/api/v1/codebook/tree?sort=name").json()
    assert [n["name"] for n in by_name["roots"]] == sorted(
        [n["name"] for n in by_name["roots"]], key=str.casefold)
    by_refs = c.get("/api/v1/codebook/tree?sort=references").json()
    assert [n["name"] for n in by_refs["roots"]][:2] == [
        "Fieldwork", "Sentiment"]

    for qs in ("bogus=1", "include_folders=maybe", "sort=bogus",
               "coder=nope"):
        r = c.get("/api/v1/codebook/tree?" + qs)
        assert r.status_code == 400, (qs, r.status_code, r.text)
    _healthy(c, path)


# -- 13. Merge codes via reassign -------------------------------------------

def _seed_merge_project(path) -> dict:
    p = Project.create(path, "Merge study")
    try:
        text = TEXT
        src = sources_svc.add_text(p, "Interview", text)
        a = coding.create_code(p, "Theme A")
        b = coding.create_code(p, "Theme B")
        child = coding.create_code(p, "Child A", parent_id=a["id"])
        items.create(p, type=ItemType.FOLDER, name="Child A")
        alice = users_svc.create_user(p, "Alice", initials="AL")
        bob = users_svc.create_user(p, "Bob", initials="BO")
        coding.assign_reference(p, a["id"], src["item_id"], 4, 5)
        coding.assign_reference(p, a["id"], src["item_id"], 28, 5)
        coding.assign_reference(p, a["id"], src["item_id"], 10, 7,
                                created_by=alice["id"])
        coding.assign_reference(p, b["id"], src["item_id"], 4, 5)
        coding.assign_reference(p, b["id"], src["item_id"], 0, 3)
        coding.assign_reference(p, b["id"], src["item_id"], 10, 7,
                                created_by=bob["id"])
        fw = framework.create(p, "FW", row_ids=[src["item_id"]],
                              column_ids=[a["id"], b["id"]])
        framework.set_summary(p, fw["item_id"], src["item_id"], a["id"],
                              "Summary A")
        framework.set_summary(p, fw["item_id"], src["item_id"], b["id"],
                              "Summary B")
        ann = annotations.create(p, a["id"], "note on A")
        link = relations.create_relationship(p, a["id"], src["item_id"],
                                             name="related")
        p.commit()
        return {"src": src, "a": a, "b": b, "child": child, "fw": fw,
                "alice": alice, "bob": bob, "ann": ann, "link": link}
    finally:
        p.close()


def test_merge_codes_preview_dedupe_children_annotations_framework_and_undo(tmp_path):
    path = tmp_path / "merge.qlx"
    seed = _seed_merge_project(path)
    a_id, b_id, child_id = seed["a"]["id"], seed["b"]["id"], seed["child"]["id"]
    c = TestClient(create_app(path))
    try:
        body = {"code_id": a_id, "strategy": "promote_children",
                "reassign_to": b_id, "child_conflict": "rename"}
        r = c.post("/api/v1/codebook/delete/preview", json=body)
        assert r.status_code == 200, r.text
        preview = r.json()
        assert preview["can_delete"] is True and preview["blockers"] == []
        assert preview["counts"]["codes"] == 1
        assert preview["counts"]["references"] == 3
        assert preview["counts"]["sources"] == 1
        assert preview["counts"]["children"] == 1
        assert preview["counts"]["annotations"] == 1
        assert preview["counts"]["links"] == 1
        assert preview["counts"]["framework_matrices"] == 1
        assert preview["fingerprint"]
        # Preview is read-only.
        p = Project.open(path)
        try:
            assert items.get(p, a_id) is not None
            assert len(coding.references_for_code(p, a_id)) == 3
            assert len(coding.references_for_code(p, b_id)) == 3
        finally:
            p.close()

        cat = _create_code(c, "Category", role="category")["id"]
        for bad, expected, fragment in (
            ({**body, "reassign_to": a_id}, 400, "same code"),
            ({**body, "reassign_to": cat}, 400, "code_is_category"),
            ({**body, "strategy": "delete_subtree"}, 400,
             "only supported with promote_children"),
            ({**body, "strategy": "bogus"}, 400, "strategy must be"),
            ({**body, "bogus": 1}, 400, "unknown request field"),
            ({"strategy": "promote_children"}, 400, "code_id must be"),
        ):
            r = c.post("/api/v1/codebook/delete/preview", json=bad)
            assert r.status_code == expected, (bad, r.status_code, r.text)
            assert fragment in r.text, (bad, r.text)

        qs = ("?strategy=promote_children&reassign_to=" + b_id +
              "&child_conflict=rename")
        r = c.delete(f"/api/v1/codes/{a_id}{qs}&fingerprint=deadbeef")
        assert r.status_code == 409 and "fingerprint" in r.text
        # Child conflict under the strict policy is rejected before any write.
        fail_body = {**body, "child_conflict": "fail"}
        fail_prev = c.post("/api/v1/codebook/delete/preview",
                           json=fail_body).json()
        r = c.delete(f"/api/v1/codes/{a_id}?strategy=promote_children"
                     f"&reassign_to={b_id}&child_conflict=fail"
                     f"&fingerprint={fail_prev['fingerprint']}")
        assert r.status_code == 409 and "merge_child_conflict" in r.text
        assert c.get(f"/api/v1/codes/{a_id}").status_code == 200

        r = c.delete(f"/api/v1/codes/{a_id}{qs}&fingerprint={preview['fingerprint']}")
        assert r.status_code == 200, r.text
        result = r.json()
        assert result["deleted"] is True and result["strategy"] == "promote_children"
        assert result["deleted_codes"] == [a_id]
        detail = result["detail"]
        assert detail["reassigned_references"] == 2
        assert detail["deleted_duplicate_references"] == 1
        assert detail["renamed_children"] == ["Child A (from Theme A)"]
        assert detail["promoted_children"] == [child_id]
        assert c.get(f"/api/v1/codes/{a_id}").status_code == 404

        p = Project.open(path)
        try:
            promoted = items.get(p, child_id)
            assert promoted is not None and promoted["parent_id"] is None
            assert promoted["name"] == "Child A (from Theme A)"
            refs_b = [dict(r) for r in p.query(
                "SELECT * FROM coding_references WHERE code_id = ? "
                "ORDER BY start_x", (b_id,))]
            assert len(refs_b) == 5
            # Same-coder duplicate dropped; cross-coder identical kept.
            assert sum(1 for r in refs_b
                       if r["start_x"] == 4 and r["length_x"] == 5) == 1
            changed = [r for r in refs_b
                       if r["start_x"] == 10 and r["length_x"] == 7]
            assert {r["created_by"] for r in changed} == {
                seed["alice"]["id"], seed["bob"]["id"]}
            assert p.query_one("SELECT 1 FROM annotations WHERE item_id = ?",
                               (b_id,)) is not None
            link = dict(p.query_one("SELECT * FROM links WHERE id = ?",
                                    (seed["link"]["id"],)))
            assert link["from_item_id"] == b_id
            view = framework.view(p, seed["fw"]["item_id"])
            assert [col["id"] for col in view["columns"]] == [b_id]
            summary = view["cells"][f"{seed['src']['item_id']}|{b_id}"]["summary"]
            assert "Summary B" in summary and "Summary A" in summary
            assert "Theme A" in summary
        finally:
            p.close()
        _healthy(c, path)

        assert c.post("/api/v1/undo").json()["undone"] is True
        p = Project.open(path)
        try:
            assert items.get(p, a_id) is not None
            restored = items.get(p, child_id)
            assert restored["parent_id"] == a_id and restored["name"] == "Child A"
            assert len(coding.references_for_code(p, a_id)) == 3
            assert len(coding.references_for_code(p, b_id)) == 3
            assert p.query_one("SELECT 1 FROM annotations WHERE item_id = ?",
                               (a_id,)) is not None
            link = dict(p.query_one("SELECT * FROM links WHERE id = ?",
                                    (seed["link"]["id"],)))
            assert link["from_item_id"] == a_id
            view = framework.view(p, seed["fw"]["item_id"])
            assert {col["id"] for col in view["columns"]} == {a_id, b_id}
            assert view["cells"][f"{seed['src']['item_id']}|{a_id}"]["summary"] == \
                "Summary A"
        finally:
            p.close()
        _healthy(c, path)
        assert c.post("/api/v1/redo").json()["redone"] is True
        assert c.get(f"/api/v1/codes/{a_id}").status_code == 404
        _healthy(c, path)
    finally:
        c.close()


# -- 14. Merge dependent rewrites (GAP-CBOOK-05) ----------------------------

def test_merge_codes_rewrites_dependent_analyses_and_keeps_them_runnable(tmp_path):
    """GAP-CBOOK-05 R2/R3: merge rewrites matrices, framework, queries and QQL."""
    path = tmp_path / "merge-deps.qlx"
    p = Project.create(path, "Merge deps")
    try:
        src = sources_svc.add_text(p, "Interview", TEXT)
        a = coding.create_code(p, "Theme A")
        b = coding.create_code(p, "Theme B")
        coding.assign_reference(p, a["id"], src["item_id"], 4, 5)
        mat = matrices.save(
            p, "Theme matrix",
            config={"rows": [{"kind": "code", "id": a["id"]}],
                    "columns": [{"kind": "code", "id": a["id"]}],
                    "count": "references"},
            data={"cells": [[1]]})
        fw = framework.create(p, "FW", row_ids=[src["item_id"]],
                              column_ids=[a["id"]])
        q_coding = saved_queries.create_query(
            p, name="Coding leaf", query_type="coding",
            criteria={"criteria": {"code_id": a["id"],
                                   "include_children": False}})
        q_qql = saved_queries.create_query(
            p, name="QQL exact", query_type="qql",
            criteria={"expression": 'code_exact("Theme A")'})
        p.commit()
        ids = {"src": src, "a": a, "b": b, "mat": mat, "fw": fw,
               "q_coding": q_coding, "q_qql": q_qql}
    finally:
        p.close()

    c = TestClient(create_app(path))
    try:
        # Baseline analyses run successfully before the merge.
        for qkey in ("q_coding", "q_qql"):
            r = c.post(f"/api/v1/saved-queries/{ids[qkey]['item_id']}/run")
            assert r.status_code == 200, (qkey, r.text)
            assert _result_total(r.json()) >= 1

        r = c.post("/api/v1/codebook/delete/preview", json={
            "code_id": ids["a"]["id"], "strategy": "promote_children",
            "reassign_to": ids["b"]["id"], "child_conflict": "rename"})
        assert r.status_code == 200, r.text
        preview = r.json()
        assert preview["can_delete"] is True
        assert preview["dependents"]["matrices"]
        assert preview["dependents"]["framework_matrices"]
        assert len(preview["dependents"]["saved_queries"]) >= 2

        r = c.delete(
            f"/api/v1/codes/{ids['a']['id']}?strategy=promote_children"
            f"&reassign_to={ids['b']['id']}&child_conflict=rename"
            f"&fingerprint={preview['fingerprint']}")
        assert r.status_code == 200, r.text

        issues: list[str] = []
        p = Project.open(path)
        try:
            cfg = json.loads(p.query_one(
                "SELECT config FROM matrices WHERE item_id = ?",
                (ids["mat"]["item_id"],))["config"])
            expected = [{"kind": "code", "id": ids["b"]["id"]}]
            if cfg.get("rows") != expected or cfg.get("columns") != expected:
                issues.append(
                    "matrix rows/columns were not rewritten to the target "
                    f"(got rows={cfg.get('rows')}, columns={cfg.get('columns')})")
            fw_cfg = json.loads(p.query_one(
                "SELECT config FROM framework_matrices WHERE item_id = ?",
                (ids["fw"]["item_id"],))["config"])
            if fw_cfg.get("columns") != [ids["b"]["id"]]:
                issues.append(
                    "framework columns were not rewritten to the target "
                    f"(got {fw_cfg.get('columns')})")
        finally:
            p.close()

        r_code = c.post(
            f"/api/v1/saved-queries/{ids['q_coding']['item_id']}/run")
        if r_code.status_code != 200:
            issues.append(
                "saved coding query broke after merge "
                f"(HTTP {r_code.status_code}: {r_code.text[:120]})")
        r_qql = c.post(f"/api/v1/saved-queries/{ids['q_qql']['item_id']}/run")
        if r_qql.status_code != 200:
            issues.append(
                "saved QQL query broke after merge "
                f"(HTTP {r_qql.status_code}: {r_qql.text[:120]})")

        # Undo must restore the original dependent configurations.
        assert c.post("/api/v1/undo").json()["undone"] is True
        p = Project.open(path)
        try:
            cfg = json.loads(p.query_one(
                "SELECT config FROM matrices WHERE item_id = ?",
                (ids["mat"]["item_id"],))["config"])
            if cfg.get("rows") != [{"kind": "code", "id": ids["a"]["id"]}]:
                issues.append("undo did not restore the matrix configuration")
            fw_cfg = json.loads(p.query_one(
                "SELECT config FROM framework_matrices WHERE item_id = ?",
                (ids["fw"]["item_id"],))["config"])
            if fw_cfg.get("columns") != [ids["a"]["id"]]:
                issues.append("undo did not restore the framework column")
        finally:
            p.close()
        for qkey in ("q_coding", "q_qql"):
            r = c.post(f"/api/v1/saved-queries/{ids[qkey]['item_id']}/run")
            if r.status_code != 200:
                issues.append(f"undo did not restore saved query {qkey}")

        assert not issues, (
            "Merging codes did not rewrite dependent analyses and keep them "
            "runnable as designed (GAP-CBOOK-05 R2/R3): " + "; ".join(issues))
        _healthy(c, path)
    finally:
        c.close()


# -- 15. Split code: category mode ------------------------------------------

def _make_ai_ref(p: Project, source_id: str, code_id: str) -> str:
    now = "2026-01-01T00:00:00Z"
    p.execute("INSERT INTO ai_runs (id, source_id, created_at) VALUES (?,?,?)",
              ("run-split", source_id, now))
    ref = coding.assign_reference(p, code_id, source_id, 0, 3)["reference"]
    p.execute(
        """INSERT INTO ai_suggestions
           (id, run_id, source_id, code_id, start_x, length_x, quote, status,
            grounded, coding_reference_id, created_at, updated_at)
           VALUES (?,?,?,?,0,3,'The','confirmed',1,?,?,?)""",
        ("sug-split", "run-split", source_id, code_id, ref["id"], now, now))
    p.execute(
        """INSERT INTO ai_grounding_checks
           (id, suggestion_id, method, matched, coverage, detail, checked_at)
           VALUES (?,?,?,?,?,?,?)""",
        ("ground-split", "sug-split", "exact", 1, 1.0, "{}", now))
    p.execute("UPDATE coding_references SET ai_suggestion_id = ? WHERE id = ?",
              ("sug-split", ref["id"]))
    return ref["id"]


def test_split_code_category_mode_assignments_ai_refs_dependents_undo_redo(tmp_path):
    path = tmp_path / "split-category.qlx"
    p = Project.create(path, "Split category")
    try:
        src = sources_svc.add_text(p, "Interview", TEXT_FULL)
        code = coding.create_code(p, "Trust")["id"]
        other = coding.create_code(p, "Other")["id"]
        r1 = coding.assign_reference(p, code, src["item_id"], 4, 5)["reference"]["id"]
        r2 = coding.assign_reference(p, code, src["item_id"], 28, 5)["reference"]["id"]
        r3 = coding.assign_reference(p, code, src["item_id"], 35, 5)["reference"]["id"]
        ai_ref = _make_ai_ref(p, src["item_id"], code)
        mat = matrices.save(
            p, "Matrix one",
            config={"rows": [{"kind": "code", "id": code}],
                    "columns": [{"kind": "code", "id": code}],
                    "count": "references"},
            data={"cells": [[2]]})
        q_coding = saved_queries.create_query(
            p, name="Coding query", query_type="coding",
            criteria={"criteria": {"code_id": code,
                                   "include_children": False}})
        q_qql1 = saved_queries.create_query(
            p, name="QQL exact", query_type="qql",
            criteria={"expression": 'code_exact("Trust")'})
        q_qql2 = saved_queries.create_query(
            p, name="QQL broad", query_type="qql",
            criteria={"expression": 'code("Trust", false)'})
        cat2 = coding.create_code(p, "Empty category", code_role="category")
        p.commit()
        ids = {"src": src, "code": code, "other": other,
               "refs": [r1, r2, r3, ai_ref], "mat": mat,
               "q_coding": q_coding, "q_qql1": q_qql1, "q_qql2": q_qql2,
               "cat2": cat2}
    finally:
        p.close()

    c = TestClient(create_app(path))
    try:
        body = {"code_id": ids["code"], "mode": "category",
                "default": "unassigned",
                "new_codes": [{"name": "Trust A"}, {"name": "Trust B"}]}
        r = c.post("/api/v1/codebook/split/preview", json=body)
        assert r.status_code == 200, r.text
        preview = r.json()
        assert preview["can_split"] is True and preview["blockers"] == []
        assert "dependent_analyses_rollup" in preview["warnings"]
        assert preview["refs"]["total"] == 4
        assert preview["refs"]["ai_count"] == 1
        assert set(preview["refs"]["coders"]) == {"AI Agent", "Unattributed"}
        assert preview["privacy_revision"] == 0 and preview["fingerprint"]
        assert preview["dependents"]["matrices"] == 1
        assert preview["dependents"]["saved_queries"] >= 2

        # Stale fingerprint and privacy revision reject without writing.
        r = c.post("/api/v1/codebook/split", json={
            **body, "expected_fingerprint": "deadbeef"})
        assert r.status_code == 409 and "split_stale_preview" in r.text
        r = c.post("/api/v1/codebook/split", json={
            **body, "expected_fingerprint": preview["fingerprint"],
            "expected_privacy_revision": 99})
        assert r.status_code == 409 and "privacy revision" in r.text
        # An AI reference may only move to a single target.
        r = c.post("/api/v1/codebook/split", json={
            **body, "assignments": [{"ref_id": ids["refs"][3],
                                     "to": ["n1", "n2"]}]})
        assert r.status_code == 400 and "split_ai_multi_target" in r.text
        r = c.post("/api/v1/codebook/split", json={
            **body, "assignments": [{"ref_id": "missing", "to": ["n1"]}]})
        assert r.status_code == 400
        r = c.post("/api/v1/codebook/split", json={
            **body, "assignments": [
                {"ref_id": ids["refs"][0], "to": ["n1"]},
                {"ref_id": ids["refs"][0], "to": ["n2"]}]})
        assert r.status_code == 400
        assert c.get(f"/api/v1/codes/{ids['code']}").json()["code"]["code_role"] \
            == "theme"

        # A category has no direct references to split again.
        cat_preview = c.post("/api/v1/codebook/split/preview", json={
            "code_id": ids["cat2"]["id"], "mode": "category",
            "default": "unassigned",
            "new_codes": [{"name": "X"}, {"name": "Y"}]}).json()
        assert cat_preview["can_split"] is False
        assert "source_is_category" in cat_preview["blockers"]

        apply_body = {
            **body,
            "assignments": [
                {"ref_id": ids["refs"][0], "to": ["n1"]},
                {"ref_id": ids["refs"][1], "to": ["n1", "n2"]},
                {"ref_id": ids["refs"][3], "to": ["n2"]},
            ],
            "expected_fingerprint": preview["fingerprint"],
            "expected_privacy_revision": preview["privacy_revision"],
        }
        r = c.post("/api/v1/codebook/split", json=apply_body)
        assert r.status_code == 200, r.text
        result = r.json()
        assert result["code"]["code_role"] == "category"
        assert int(result["code"]["aggregate"]) == 1
        assert [x["name"] for x in result["new_codes"]] == ["Trust A", "Trust B"]
        assert result["unassigned_code"]["name"] == "Unassigned"
        assert result["refs_created"] == 4
        assert result["refs_removed"] == 3
        assert result["refs_moved"] == 1
        assert result["duplicates_skipped"] == 0
        child_ids = [x["id"] for x in result["new_codes"]] + [
            result["unassigned_code"]["id"]]

        tree = c.get("/api/v1/codebook/tree").json()
        nodes = {n["name"]: n for n in tree["flat"]}
        assert nodes["Trust"]["role"] == "category"
        assert nodes["Trust"]["counts"]["own"]["references"] == 0
        assert nodes["Trust"]["counts"]["rollup"]["references"] == 5
        assert nodes["Trust A"]["counts"]["own"]["references"] == 2
        assert nodes["Trust B"]["counts"]["own"]["references"] == 2
        assert nodes["Unassigned"]["counts"]["own"]["references"] == 1

        p = Project.open(path)
        try:
            ai_row = dict(p.query_one(
                "SELECT * FROM coding_references WHERE id = ?",
                (ids["refs"][3],)))
            trust_b = next(x["id"] for x in result["new_codes"]
                           if x["name"] == "Trust B")
            assert ai_row["code_id"] == trust_b
            assert ai_row["ai_suggestion_id"] == "sug-split"
            sug = dict(p.query_one(
                "SELECT * FROM ai_suggestions WHERE id = 'sug-split'"))
            assert sug["code_id"] == trust_b and sug["status"] == "confirmed"
        finally:
            p.close()

        # Saved matrix and coding query were rewritten for category roll-up.
        r = c.get(f"/api/v1/matrices/{ids['mat']['item_id']}")
        assert r.status_code == 200, r.text
        cfg = r.json()["config"]
        assert set(cfg["rows"][0]["ids"]) == {ids["code"], *child_ids}
        assert set(cfg["columns"][0]["ids"]) == {ids["code"], *child_ids}
        p = Project.open(path)
        try:
            crit = json.loads(p.query_one(
                "SELECT criteria FROM queries WHERE item_id = ?",
                (ids["q_coding"]["item_id"],))["criteria"])["criteria"]
            # The original code becomes a category; its exact query routes
            # straight to the new subcodes (all refs moved there).
            assert crit == {"codes": sorted(child_ids),
                            "include_children": False} or (
                crit.get("include_children") is False
                and set(crit.get("codes") or []) == set(child_ids))
            # And the rewritten saved coding query still runs.
            r = c.post(f"/api/v1/saved-queries/{ids['q_coding']['item_id']}/run")
            assert r.status_code == 200, r.text
            assert _result_total(r.json()) == 4
        finally:
            p.close()
        # QQL analyses keep running and find the same passages.
        for qkey in ("q_qql1", "q_qql2"):
            r = c.post(f"/api/v1/saved-queries/{ids[qkey]['item_id']}/run")
            assert r.status_code == 200, (qkey, r.text)
            assert _result_total(r.json()) == 4

        # One Undo restores the theme code, original refs, analyses and AI link.
        assert c.post("/api/v1/undo").json()["undone"] is True
        p = Project.open(path)
        try:
            restored = items.require(p, ids["code"])
            assert restored["code_role"] == "theme"
            assert int(restored["aggregate"]) == 0
            ref_ids = {r["id"] for r in p.query(
                "SELECT id FROM coding_references WHERE code_id = ?",
                (ids["code"],))}
            assert ref_ids == set(ids["refs"])
            assert p.scalar("SELECT COUNT(*) FROM items WHERE id IN ({})".format(
                ",".join("?" for _ in child_ids)), child_ids) == 0
            cfg = json.loads(p.query_one(
                "SELECT config FROM matrices WHERE item_id = ?",
                (ids["mat"]["item_id"],))["config"])
            assert cfg["rows"] == [{"kind": "code", "id": ids["code"]}]
            assert cfg["columns"] == [{"kind": "code", "id": ids["code"]}]
            crit = json.loads(p.query_one(
                "SELECT criteria FROM queries WHERE item_id = ?",
                (ids["q_coding"]["item_id"],))["criteria"])
            assert crit == {"criteria": {"code_id": ids["code"],
                                         "include_children": False}}
            exp = json.loads(p.query_one(
                "SELECT criteria FROM queries WHERE item_id = ?",
                (ids["q_qql1"]["item_id"],))["criteria"])
            assert exp["expression"] == 'code_exact("Trust")'
            sug = dict(p.query_one(
                "SELECT * FROM ai_suggestions WHERE id = 'sug-split'"))
            assert sug["code_id"] == ids["code"]
            assert sug["coding_reference_id"] == ids["refs"][3]
        finally:
            p.close()
        _healthy(c, path)
        assert c.post("/api/v1/redo").json()["redone"] is True
        p = Project.open(path)
        try:
            assert items.require(p, ids["code"])["code_role"] == "category"
            assert c.get(f"/api/v1/codes/{ids['code']}").json()["counts"][
                "rollup"]["references"] == 5
        finally:
            p.close()
        _healthy(c, path)
    finally:
        c.close()


# -- 16. Split category keeps saved coding queries runnable (GAP-CBOOK-06) --

def test_split_category_rewrite_keeps_saved_coding_query_runnable(tmp_path):
    """GAP-CBOOK-06: a saved coding query must keep working after a split."""
    path = tmp_path / "split-query.qlx"
    p = Project.create(path, "Split query")
    try:
        src = sources_svc.add_text(p, "Interview", TEXT)
        code = coding.create_code(p, "Trust")["id"]
        coding.assign_reference(p, code, src["item_id"], 4, 5)
        query = saved_queries.create_query(
            p, name="Trust passages", query_type="coding",
            criteria={"criteria": {"code_id": code,
                                   "include_children": False}})
        p.commit()
        ids = {"src": src, "code": code, "query": query}
    finally:
        p.close()

    c = TestClient(create_app(path))
    try:
        before = c.post(f"/api/v1/saved-queries/{ids['query']['item_id']}/run")
        assert before.status_code == 200, before.text
        assert _result_total(before.json()) == 1

        body = {"code_id": ids["code"], "mode": "category", "default": "first",
                "new_codes": [{"name": "A"}, {"name": "B"}]}
        preview = c.post("/api/v1/codebook/split/preview", json=body).json()
        r = c.post("/api/v1/codebook/split", json={
            **body, "expected_fingerprint": preview["fingerprint"],
            "expected_privacy_revision": preview["privacy_revision"]})
        assert r.status_code == 200, r.text

        after = c.post(f"/api/v1/saved-queries/{ids['query']['item_id']}/run")
        assert after.status_code == 200, (
            "Saved coding query became unrunnable after the category split "
            f"(GAP-CBOOK-06 dependent rewrite, GAP-CBOOK-05 saved queries keep "
            f"working): HTTP {after.status_code}: {after.text}")
        assert _result_total(after.json()) == 1
        _healthy(c, path)
    finally:
        c.close()


# -- 17. Split code: independent mode --------------------------------------

def test_split_code_independent_mode_pagination_validation_assignments_undo(tmp_path):
    path = tmp_path / "split-independent.qlx"
    p = Project.create(path, "Split independent")
    try:
        src = sources_svc.add_text(p, "Interview", "alpha beta gamma delta")
        code = coding.create_code(p, "Trust")["id"]
        r1 = coding.assign_reference(p, code, src["item_id"], 0, 5)["reference"]["id"]
        r2 = coding.assign_reference(p, code, src["item_id"], 6, 4)["reference"]["id"]
        r3 = coding.assign_reference(p, code, src["item_id"], 11, 5)["reference"]["id"]
        p.commit()
        ids = {"src": src, "code": code, "refs": [r1, r2, r3]}
    finally:
        p.close()

    c = TestClient(create_app(path))
    try:
        folder = _create_folder(c, "Archive")["id"]
        body = {"code_id": ids["code"], "mode": "independent",
                "default": "keep",
                "new_codes": [{"name": "Trust one"}, {"name": "Trust two"}],
                "parent_id": folder}
        r = c.post("/api/v1/codebook/split/preview",
                   json={**body, "page": 1, "page_size": 2})
        assert r.status_code == 200, r.text
        preview = r.json()
        assert preview["can_split"] is True and preview["blockers"] == []
        assert preview["refs"]["total"] == 3
        assert len(preview["refs"]["items"]) == 2
        assert [c_["ref"] for c_ in preview["new_codes"]] == ["n1", "n2"]
        page2 = c.post("/api/v1/codebook/split/preview",
                       json={**body, "page": 2, "page_size": 2}).json()
        assert len(page2["refs"]["items"]) == 1
        assert page2["fingerprint"] == preview["fingerprint"]

        for bad in (
            {**body, "new_codes": [{"name": "Only one"}]},
            {**body, "new_codes": [{"name": "A"}, {"name": "a"}]},
            {**body, "default": "unassigned"},
            {**body, "mode": "category", "default": "keep"},
            {**body, "page_size": 0},
        ):
            r = c.post("/api/v1/codebook/split/preview", json=bad)
            assert r.status_code == 400, (bad, r.status_code, r.text)

        assignments = [
            {"ref_id": ids["refs"][0], "to": ["n1"]},
            {"ref_id": ids["refs"][1], "to": ["original", "n2"]},
        ]
        r = c.post("/api/v1/codebook/split", json={
            **body, "assignments": assignments,
            "expected_fingerprint": "deadbeef"})
        assert r.status_code == 409 and "split_stale_preview" in r.text
        r = c.post("/api/v1/codebook/split", json={
            **body, "assignments": assignments,
            "expected_fingerprint": preview["fingerprint"],
            "expected_privacy_revision": 99})
        assert r.status_code == 409 and "privacy revision" in r.text
        assert c.get(f"/api/v1/codes/{ids['code']}").json()["code"]["code_role"] \
            == "theme"

        r = c.post("/api/v1/codebook/split", json={
            **body, "assignments": assignments,
            "expected_fingerprint": preview["fingerprint"],
            "expected_privacy_revision": 0})
        assert r.status_code == 200, r.text
        result = r.json()
        assert result["refs_created"] == 2
        assert result["refs_removed"] == 1
        assert result["refs_kept"] == 2
        assert result["unassigned_code"] is None
        assert result["code"]["code_role"] == "theme"
        assert int(result["code"]["aggregate"]) == 0
        new_by_name = {x["name"]: x["id"] for x in result["new_codes"]}
        assert set(new_by_name) == {"Trust one", "Trust two"}
        for cid in new_by_name.values():
            assert c.get(f"/api/v1/codes/{cid}").json()["code"]["parent_id"] == \
                folder

        # r1 moved to Trust one; r2 copied while kept; r3 stayed on original.
        assert [x["start_x"] for x in c.get(
            f"/api/v1/codes/{new_by_name['Trust one']}").json()["references"]] == [0]
        assert [x["start_x"] for x in c.get(
            f"/api/v1/codes/{new_by_name['Trust two']}").json()["references"]] == [6]
        trust_refs = c.get(f"/api/v1/codes/{ids['code']}").json()["references"]
        assert sorted(x["id"] for x in trust_refs) == sorted(
            [ids["refs"][1], ids["refs"][2]])
        # The original code remains directly codable in independent mode.
        r = c.post("/api/v1/references", json={
            "code_id": ids["code"], "source_id": ids["src"]["item_id"],
            "start_x": 0, "length_x": 5})
        assert r.status_code == 200, r.text
        assert _table_counts(path)[0] == 5
        # Undo the new coding, then one more Undo reverts the whole split.
        assert c.post("/api/v1/undo").json()["undone"] is True
        assert _table_counts(path)[0] == 4
        assert c.post("/api/v1/undo").json()["undone"] is True
        p = Project.open(path)
        try:
            refs = {r["id"] for r in p.query(
                "SELECT id FROM coding_references WHERE code_id = ?",
                (ids["code"],))}
            assert refs == set(ids["refs"])
            assert p.scalar(
                "SELECT COUNT(*) FROM items WHERE name IN "
                "('Trust one', 'Trust two') AND type = 'code'") == 0
        finally:
            p.close()
        _healthy(c, path)
    finally:
        c.close()


# -- 18. Codebook export ----------------------------------------------------

def test_codebook_export_formats_scoped_counts_and_masked_privacy(client):
    path, c = client
    sid = _create_source(c, "Interview", TEXT)
    folder = _create_folder(c, "Themes folder")["id"]
    _create_code(c, "Sentiment", role="category")
    trust = _create_code(
        c, "Trust", parent_id=folder, color_argb=0xFF336699,
        description="Core concept")["id"]
    _create_code(
        c, "Sub code", parent_id=trust, description="=formula-like description",
        aggregate=True, nickname="SubNick")
    _create_code(c, "Unused")
    for cid, st, ln in ((trust, 4, 5),):
        r = c.post("/api/v1/references", json={
            "code_id": cid, "source_id": sid, "start_x": st, "length_x": ln})
        assert r.status_code == 200, r.text
    sub_id = next(x["code_id"] for x in c.get("/api/v1/codes").json()["codes"]
                  if x["name"] == "Sub code")
    r = c.post("/api/v1/references", json={
        "code_id": sub_id, "source_id": sid, "start_x": 28, "length_x": 5})
    assert r.status_code == 200, r.text

    expected_headers = [
        "Code ID", "Parent ID", "Path", "Depth", "Name", "Nickname", "Role",
        "Aggregate", "Color", "Description", "References (own)", "Sources (own)",
        "Coded Characters (own)", "References (incl. subcodes)",
        "Sources (incl. subcodes)", "Coded Characters (incl. subcodes)",
        "Created At", "Modified At", "Created By"]

    # CSV: UTF-8 BOM, canonical columns and formula-injection neutralisation.
    r = c.post("/api/v1/codebook/export", json={"format": "csv"})
    assert r.status_code == 200, r.text
    assert r.content.startswith(b"\xef\xbb\xbf")
    assert "attachment" in r.headers["content-disposition"]
    assert r.headers["content-disposition"].endswith('.csv"')
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert rows[0] == expected_headers
    by_name = {row[4]: dict(zip(expected_headers, row)) for row in rows[1:]}
    trust_row = by_name["Trust"]
    assert trust_row["Role"] == "theme" and trust_row["Color"] == "#FF336699"
    assert trust_row["Description"] == "Core concept"
    assert trust_row["References (own)"] == "1"
    assert trust_row["References (incl. subcodes)"] == "2"
    assert trust_row["Coded Characters (own)"] == "5"
    assert trust_row["Coded Characters (incl. subcodes)"] == "10"
    assert by_name["Sub code"]["Description"] == "'=formula-like description"
    assert by_name["Sub code"]["Aggregate"] == "true"
    assert by_name["Sub code"]["Nickname"] == "SubNick"

    # CSV counts=own leaves roll-up columns blank.
    own_rows = list(csv.DictReader(io.StringIO(
        c.post("/api/v1/codebook/export",
               json={"format": "csv", "counts": "own"}).content.decode("utf-8-sig"))))
    own_trust = next(x for x in own_rows if x["Name"] == "Trust")
    assert own_trust["References (own)"] == "1"
    assert own_trust["References (incl. subcodes)"] == ""

    # JSON scoped to the folder includes its subtree and folder context only.
    r = c.post("/api/v1/codebook/export",
               json={"format": "json", "scope_ids": [folder]})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/json")
    payload = json.loads(r.content)
    assert payload["format"] == "qualix-codebook" and payload["version"] == 1
    codes = {x["name"]: x for x in payload["codes"]}
    assert set(codes) == {"Trust", "Sub code"}
    assert [f["name"] for f in payload["folders"]] == ["Themes folder"]
    assert codes["Trust"]["counts"]["own"]["refs"] == 1
    assert codes["Trust"]["counts"]["rollup"]["refs"] == 2
    assert codes["Sub code"]["aggregate"] is True
    assert codes["Sub code"]["nickname"] == "SubNick"

    full = json.loads(c.post("/api/v1/codebook/export",
                             json={"format": "json"}).content)
    assert "Unused" in {x["name"] for x in full["codes"]}
    non_empty = json.loads(c.post(
        "/api/v1/codebook/export",
        json={"format": "json", "include_empty": False}).content)
    assert "Unused" not in {x["name"] for x in non_empty["codes"]}

    # QDC: REFI-QDA structure, category isCodable=false, RGB colour, warnings.
    QDC = "urn:QDA-XML:codebook:1.0"
    r = c.post("/api/v1/codebook/export", json={"format": "qdc"})
    assert r.status_code == 200, r.text
    root = ET.fromstring(r.content)
    assert root.tag == f"{{{QDC}}}CodeBook"
    qdc_codes = {el.attrib["name"]: el for el in root.findall(f".//{{{QDC}}}Code")}
    assert qdc_codes["Trust"].attrib["isCodable"] == "true"
    assert qdc_codes["Trust"].attrib["color"] == "#336699"
    assert qdc_codes["Sentiment"].attrib["isCodable"] == "false"
    assert qdc_codes["Themes folder"].attrib["isCodable"] == "false"
    assert qdc_codes["Trust"].find(f"{{{QDC}}}Description").text == "Core concept"
    warnings = json.loads(r.headers.get("x-qualix-codebook-warnings", "[]"))
    assert "qdc_drops_nickname_or_aggregate" in warnings
    assert "folder_exported_as_noncodable_code" in warnings

    # XLSX and DOCX are valid zip packages carrying the definitions.
    for fmt, member, content_type, needles in (
        ("xlsx", "xl/worksheets/sheet1.xml", "spreadsheetml",
         (b"Trust", b"Core concept", b"formula-like")),
        ("docx", "word/document.xml", "wordprocessingml",
         (b"Codebook", b"Trust", b"Core concept")),
    ):
        r = c.post("/api/v1/codebook/export", json={"format": fmt})
        assert r.status_code == 200, r.text
        assert content_type in r.headers["content-type"]
        assert r.headers["content-disposition"].endswith(f'.{fmt}"')
        zf = zipfile.ZipFile(io.BytesIO(r.content))
        assert member in zf.namelist()
        blob = zf.read(member)
        for needle in needles:
            assert needle in blob, (fmt, needle)

    for body, expected in (
        ({"format": "pdf"}, 400),
        ({"format": "json", "bogus": 1}, 400),
        ({"format": "json", "scope_ids": ["missing-scope"]}, 404),
        ({"format": "json", "scope_ids": [sid]}, 400),
    ):
        r = c.post("/api/v1/codebook/export", json=body)
        assert r.status_code == expected, (body, r.status_code, r.text)

    # Masked export hides case/participant names in definitions.
    case = c.post("/api/v1/cases", json={"name": "Jane Secret"}).json()["item"]
    assert case["name"] == "Jane Secret"
    r = c.patch(f"/api/v1/codes/{trust}",
                json={"description": "Discussed with Jane Secret"})
    assert r.status_code == 200
    plain = c.post("/api/v1/codebook/export", json={"format": "json"})
    assert b"Jane Secret" in plain.content
    masked = c.post("/api/v1/codebook/export",
                    json={"format": "json", "redaction": "masked"})
    assert masked.status_code == 200
    assert masked.headers["content-disposition"].endswith('-masked.json"')
    assert b"Jane Secret" not in masked.content
    for fmt in ("csv", "qdc"):
        out = c.post("/api/v1/codebook/export",
                     json={"format": fmt, "redaction": "masked"})
        assert out.status_code == 200 and b"Jane Secret" not in out.content
    _healthy(c, path)


# -- 19. Codebook JSON import, conflicts and frozen previews ----------------

def test_codebook_json_import_roundtrip_conflicts_frozen_preview_and_undo(tmp_path):
    src_path = tmp_path / "import-src.qlx"
    p = Project.create(src_path, "Import Study")
    try:
        _seed_codebook_project(p)
    finally:
        p.close()
    src = TestClient(create_app(src_path))
    try:
        json_content = src.post(
            "/api/v1/codebook/export", json={"format": "json"}).content.decode("utf-8")
    finally:
        src.close()

    dst_path = tmp_path / "import-dst.qlx"
    Project.create(dst_path, "JSON Copy").close()
    c = TestClient(create_app(dst_path))
    try:
        r = c.post("/api/v1/codebook/import/preview", json={
            "content": json_content, "filename": "cb.json", "on_conflict": "reuse"})
        assert r.status_code == 200, r.text
        prev = r.json()
        assert prev["format"] == "json" and prev["has_blockers"] is False
        assert prev["counts"]["create"] == 4
        assert prev["counts"]["category"] == 1
        assert prev["fingerprint"] and prev["privacy_revision"] == 0

        r = c.post("/api/v1/codebook/import", json={
            "content": json_content, "filename": "cb.json",
            "on_conflict": "reuse", "expected_fingerprint": prev["fingerprint"],
            "expected_privacy_revision": prev["privacy_revision"]})
        assert r.status_code == 200, r.text
        result = r.json()
        assert result["created_count"] == 4
        assert result["categories_created"] == 1
        assert result["folders_created"] == 1
        assert result["errors"] == []

        def _items_by_name():
            p = Project.open(dst_path)
            try:
                return {r["name"]: dict(r) for r in p.query(
                    "SELECT * FROM items WHERE type IN ('code', 'folder')")}
            finally:
                p.close()

        rows = _items_by_name()
        assert set(rows) == {"Themes folder", "Sentiment", "Trust", "Sub code"}
        assert rows["Themes folder"]["type"] == "folder"
        assert rows["Sentiment"]["code_role"] == "category"
        assert rows["Trust"]["color_argb"] == 0xFF336699
        assert rows["Trust"]["description"] == "Core concept"
        assert rows["Sub code"]["nickname"] == "SubNick"
        assert int(rows["Sub code"]["aggregate"]) == 1
        assert rows["Sub code"]["parent_id"] == rows["Trust"]["id"]
        assert rows["Trust"]["parent_id"] == rows["Themes folder"]["id"]

        # One Undo removes every imported item; Redo restores them.
        assert c.post("/api/v1/undo").json()["undone"] is True
        assert _items_by_name() == {}
        assert c.post("/api/v1/redo").json()["redone"] is True
        assert len(_items_by_name()) == 4

        # Conflict policies: reuse, skip, fail, rename.
        reuse = c.post("/api/v1/codebook/import/preview", json={
            "content": json_content, "filename": "cb.json",
            "on_conflict": "reuse"}).json()
        assert reuse["has_blockers"] is False and reuse["counts"]["reuse"] == 4
        r = c.post("/api/v1/codebook/import", json={
            "content": json_content, "filename": "cb.json", "on_conflict": "reuse",
            "expected_fingerprint": reuse["fingerprint"]})
        assert r.status_code == 200 and r.json()["created_count"] == 0

        skip = c.post("/api/v1/codebook/import/preview", json={
            "content": json_content, "filename": "cb.json",
            "on_conflict": "skip"}).json()
        assert skip["has_blockers"] is False and skip["counts"]["skip"] == 4
        r = c.post("/api/v1/codebook/import", json={
            "content": json_content, "filename": "cb.json", "on_conflict": "skip",
            "expected_fingerprint": skip["fingerprint"]})
        assert r.status_code == 200 and r.json()["created_count"] == 0

        fail = c.post("/api/v1/codebook/import/preview", json={
            "content": json_content, "filename": "cb.json",
            "on_conflict": "fail"}).json()
        assert fail["has_blockers"] is True and fail["errors"]
        r = c.post("/api/v1/codebook/import", json={
            "content": json_content, "filename": "cb.json", "on_conflict": "fail",
            "expected_fingerprint": fail["fingerprint"]})
        assert r.status_code == 400 and "import_parse_error" in r.text

        rename = c.post("/api/v1/codebook/import/preview", json={
            "content": json_content, "filename": "cb.json",
            "on_conflict": "rename"}).json()
        assert rename["has_blockers"] is False
        assert rename["counts"]["rename"] == 2
        assert rename["counts"]["create"] == 2
        r = c.post("/api/v1/codebook/import", json={
            "content": json_content, "filename": "cb.json",
            "on_conflict": "rename", "expected_fingerprint": rename["fingerprint"]})
        assert r.status_code == 200, r.text
        assert r.json()["created_count"] == 4 and r.json()["renamed"] == 2
        names = {x["name"] for x in _items_by_name().values()}
        assert "Themes folder (2)" in names and "Sentiment (2)" in names
        p = Project.open(dst_path)
        try:
            full_paths = [r["hierarchical_name"] for r in p.query(
                "SELECT hierarchical_name FROM items "
                "WHERE type IN ('code', 'folder')")]
        finally:
            p.close()
        assert len(full_paths) == len(set(full_paths))

        # Frozen preview: destination change after preview -> 409, re-preview.
        custom = "Path,Name,Role,Description\nAlpha,Alpha,theme,First\n"
        p_alpha = c.post("/api/v1/codebook/import/preview", json={
            "content": custom, "filename": "new.csv",
            "on_conflict": "rename"}).json()
        assert p_alpha["counts"]["create"] == 1
        _create_code(c, "Alpha")
        r = c.post("/api/v1/codebook/import", json={
            "content": custom, "filename": "new.csv", "on_conflict": "rename",
            "expected_fingerprint": p_alpha["fingerprint"]})
        assert r.status_code == 409 and "import_stale_preview" in r.text
        p_alpha2 = c.post("/api/v1/codebook/import/preview", json={
            "content": custom, "filename": "new.csv",
            "on_conflict": "rename"}).json()
        assert p_alpha2["counts"]["rename"] == 1
        r = c.post("/api/v1/codebook/import", json={
            "content": custom, "filename": "new.csv", "on_conflict": "rename",
            "expected_fingerprint": p_alpha2["fingerprint"],
            "expected_privacy_revision": 99})
        assert r.status_code == 409 and "privacy revision" in r.text
        r = c.post("/api/v1/codebook/import", json={
            "content": custom, "filename": "new.csv", "on_conflict": "rename",
            "expected_fingerprint": p_alpha2["fingerprint"],
            "expected_privacy_revision": p_alpha2["privacy_revision"]})
        assert r.status_code == 200 and r.json()["renamed"] == 1

        # Invalid content and body validation.
        bad = c.post("/api/v1/codebook/import/preview", json={
            "content": "{not valid json", "filename": "bad.json"})
        assert bad.status_code == 200 and bad.json()["has_blockers"] is True
        assert bad.json()["errors"]
        r = c.post("/api/v1/codebook/import", json={
            "content": "{not valid json", "filename": "bad.json"})
        assert r.status_code == 400 and "import_parse_error" in r.text
        for body, expected in (
            ({"content": custom, "filename": "x.csv", "bogus": 1}, 400),
            ({"content": custom, "filename": "x.csv",
              "expected_fingerprint": ""}, 400),
            ({"filename": "x.csv"}, 400),
        ):
            assert c.post("/api/v1/codebook/import", json=body).status_code == expected

        # Withdrawal advances privacy revision; stale or pre-withdrawal drafts fail.
        src_id = _create_source(c, "Withdrawn source", "some text")
        consent = c.post("/api/v1/privacy/consents", json={
            "participant_code": "P01", "purposes": ["analysis"],
            "source_ids": [src_id]}).json()
        r = c.post(f"/api/v1/privacy/consents/{consent['id']}/withdraw",
                   json={"reason": "withdrawn"})
        assert r.status_code == 200, r.text
        custom2 = "Path,Name,Role,Description\nBeta,Beta,theme,Second\n"
        fresh = c.post("/api/v1/codebook/import/preview", json={
            "content": custom2, "filename": "b.csv"}).json()
        assert fresh["privacy_revision"] == 1
        r = c.post("/api/v1/codebook/import", json={
            "content": custom2, "filename": "b.csv",
            "expected_fingerprint": fresh["fingerprint"],
            "expected_privacy_revision": 0})
        assert r.status_code == 409
        r = c.post("/api/v1/codebook/import", json={
            "content": custom2, "filename": "b.csv",
            "expected_fingerprint": fresh["fingerprint"],
            "expected_privacy_revision": 1,
            "draft_started_at": "2000-01-01T00:00:00Z"})
        assert r.status_code == 409
        r = c.post("/api/v1/codebook/import", json={
            "content": custom2, "filename": "b.csv",
            "expected_fingerprint": fresh["fingerprint"],
            "expected_privacy_revision": 1})
        assert r.status_code == 200 and r.json()["created_count"] == 1
        _healthy(c, dst_path)
    finally:
        c.close()


# -- 20. CSV and QDC round-trips, XML safety --------------------------------

def test_codebook_csv_and_qdc_roundtrip_xml_safety_and_invalid_inputs(tmp_path):
    src_path = tmp_path / "io-src.qlx"
    p = Project.create(src_path, "IO Study")
    try:
        _seed_codebook_project(p)
    finally:
        p.close()
    src = TestClient(create_app(src_path))
    try:
        csv_content = src.post(
            "/api/v1/codebook/export", json={"format": "csv"}).content.decode(
                "utf-8-sig")
        qdc_content = src.post(
            "/api/v1/codebook/export", json={"format": "qdc"}).content.decode(
                "utf-8")
    finally:
        src.close()

    # CSV round-trip.
    csv_path = tmp_path / "csv-copy.qlx"
    Project.create(csv_path, "CSV Copy").close()
    cc = TestClient(create_app(csv_path))
    try:
        prev = cc.post("/api/v1/codebook/import/preview", json={
            "content": csv_content, "filename": "cb.csv"}).json()
        assert prev["format"] == "csv" and prev["has_blockers"] is False
        r = cc.post("/api/v1/codebook/import", json={
            "content": csv_content, "filename": "cb.csv",
            "expected_fingerprint": prev["fingerprint"]})
        assert r.status_code == 200, r.text
        assert r.json()["created_count"] == 4
        assert r.json()["categories_created"] == 1
        p = Project.open(csv_path)
        try:
            rows = {x["name"]: dict(x) for x in p.query(
                "SELECT * FROM items WHERE type = 'code'")}
            assert rows["Sentiment"]["code_role"] == "category"
            assert rows["Trust"]["hierarchical_name"].endswith("Themes folder\\Trust")
            assert rows["Trust"]["color_argb"] == 0xFF336699
            assert rows["Trust"]["description"] == "Core concept"
            assert rows["Sub code"]["nickname"] == "SubNick"
            assert int(rows["Sub code"]["aggregate"]) == 1
            assert rows["Sub code"]["description"] == "'=formula-like description"
            assert audit.verify_chain(p)["ok"] is True
        finally:
            p.close()
        assert cc.post("/api/v1/undo").json()["undone"] is True
        p = Project.open(csv_path)
        try:
            assert p.scalar("SELECT COUNT(*) FROM items WHERE type = 'code'") == 0
        finally:
            p.close()

        # A partially invalid CSV is previewed with line errors; skip_invalid
        # applies only the valid rows.
        bad_csv = "Name,Role\nGood,theme\nBadRole,bogus\n"
        pr_bad = cc.post("/api/v1/codebook/import/preview", json={
            "content": bad_csv, "filename": "x.csv", "skip_invalid": True}).json()
        assert pr_bad["has_blockers"] is False and pr_bad["errors"]
        r = cc.post("/api/v1/codebook/import", json={
            "content": bad_csv, "filename": "x.csv", "skip_invalid": True,
            "expected_fingerprint": pr_bad["fingerprint"]})
        assert r.status_code == 200 and r.json()["created_count"] == 1
    finally:
        cc.close()

    # QDC round-trip.
    qdc_path = tmp_path / "qdc-copy.qlx"
    Project.create(qdc_path, "QDC Copy").close()
    qc = TestClient(create_app(qdc_path))
    try:
        prev = qc.post("/api/v1/codebook/import/preview", json={
            "content": qdc_content, "filename": "cb.qdc"}).json()
        assert prev["format"] == "qdc" and prev["has_blockers"] is False
        r = qc.post("/api/v1/codebook/import", json={
            "content": qdc_content, "filename": "cb.qdc",
            "expected_fingerprint": prev["fingerprint"]})
        assert r.status_code == 200, r.text
        p = Project.open(qdc_path)
        try:
            rows = {x["name"]: dict(x) for x in p.query(
                "SELECT * FROM items WHERE type = 'code'")}
            assert rows["Trust"]["code_role"] == "theme"
            assert rows["Trust"]["color_argb"] == 0xFF336699
            assert rows["Trust"]["description"] == "Core concept"
            assert rows["Sentiment"]["code_role"] == "category"
            assert rows["Sub code"]["parent_id"] == rows["Trust"]["id"]
            assert rows["Trust"]["parent_id"] == rows["Themes folder"]["id"]
        finally:
            p.close()

        dtd = ('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e "boom">]>'
               "<CodeBook/>")
        pr_dtd = qc.post("/api/v1/codebook/import/preview", json={
            "content": dtd, "filename": "bad.qdc"}).json()
        assert pr_dtd["has_blockers"] is True
        assert any("DTD" in e["error"] for e in pr_dtd["errors"])
        r = qc.post("/api/v1/codebook/import", json={
            "content": dtd, "filename": "bad.qdc"})
        assert r.status_code == 400 and "import_parse_error" in r.text
        broken = qc.post("/api/v1/codebook/import/preview", json={
            "content": "<CodeBook><oops>", "filename": "broken.qdc"}).json()
        assert broken["has_blockers"] is True
        assert any("invalid QDC XML" in e["error"] for e in broken["errors"])
        _healthy(qc, qdc_path)
    finally:
        qc.close()


# -- 21. Delete preview, cleanup, undo and autonomy blocker -----------------

def test_delete_code_preview_dependency_cleanup_undo_and_autonomy_blocker(tmp_path):
    path = tmp_path / "delete.qlx"
    p = Project.create(path, "Delete study")
    try:
        src = sources_svc.add_text(p, "Interview", "alpha beta gamma delta")
        a = coding.create_code(p, "Theme A")
        b = coding.create_code(p, "Theme B")
        child = coding.create_code(p, "Child A", parent_id=a["id"])
        coding.code_span(p, a["id"], src["item_id"], 0, 5)
        coding.code_span(p, child["id"], src["item_id"], 6, 4)
        coding.code_span(p, b["id"], src["item_id"], 11, 5)
        mat = matrices.save(
            p, "Theme matrix",
            config={"rows": [{"kind": "code", "id": a["id"]}],
                    "columns": [{"kind": "code", "id": b["id"]}],
                    "count": "references"},
            data={"cells": [[7]]})
        fw = framework.create(p, "FW", row_ids=[src["item_id"]],
                              column_ids=[a["id"], b["id"]])
        framework.set_summary(p, fw["item_id"], src["item_id"], a["id"],
                              "Summary A")
        framework.set_summary(p, fw["item_id"], src["item_id"], b["id"],
                              "Summary B")
        st = sets_svc.create_static(p, "Starred", members=[a["id"], b["id"]])
        ann = annotations.create(p, a["id"], "note on code")
        link = relations.create_relationship(p, a["id"], src["item_id"],
                                             name="related")
        qql = saved_queries.create_query(
            p, name="QQL A", query_type="qql",
            criteria={"expression": 'code_exact("Theme A")'})
        p.commit()
        ids = {"src": src, "a": a, "b": b, "child": child, "mat": mat,
               "fw": fw, "st": st, "ann": ann, "link": link, "qql": qql}
    finally:
        p.close()

    c = TestClient(create_app(path))
    try:
        deps = c.get(f"/api/v1/codes/{ids['a']['id']}/dependencies"
                     "?include_children=true")
        assert deps.status_code == 200, deps.text
        dep = deps.json()
        assert dep["counts"] == {"codes": 2, "references": 2}
        assert [m["item_id"] for m in dep["details"]["matrices"]] == [
            ids["mat"]["item_id"]]
        assert [m["item_id"] for m in dep["details"]["framework_matrices"]] == [
            ids["fw"]["item_id"]]
        assert [x["item_id"] for x in dep["details"]["saved_queries"]] == [
            ids["qql"]["item_id"]]
        assert dep["details"]["annotations"] == 1 and dep["details"]["sets"]

        # Baseline QQL runs.
        r = c.post(f"/api/v1/saved-queries/{ids['qql']['item_id']}/run")
        assert r.status_code == 200 and _result_total(r.json()) == 1

        r = c.post("/api/v1/codebook/delete/preview", json={
            "code_id": ids["a"]["id"], "strategy": "delete_subtree"})
        assert r.status_code == 200, r.text
        preview = r.json()
        assert preview["can_delete"] is True and preview["blockers"] == []
        assert preview["counts"]["codes"] == 2
        assert preview["counts"]["references"] == 2
        assert preview["counts"]["sources"] == 1
        assert preview["counts"]["children"] == 1
        assert preview["counts"]["matrices"] == 1
        assert preview["counts"]["framework_matrices"] == 1
        assert preview["counts"]["sets"] == 1
        assert preview["counts"]["annotations"] == 1
        assert "saved_queries_reference_codes" in preview["warnings"]
        assert preview["fingerprint"]

        for bad, expected in (
            ({"code_id": ids["a"]["id"], "bogus": 1}, 400),
            ({"code_id": ids["a"]["id"], "strategy": "bogus"}, 400),
            ({"code_id": ids["a"]["id"], "strategy": "promote_children",
              "reassign_to": ids["b"]["id"], "child_conflict": "bogus"}, 400),
            ({"code_id": "missing"}, 404),
        ):
            r = c.post("/api/v1/codebook/delete/preview", json=bad)
            assert r.status_code == expected, (bad, r.status_code, r.text)
        r = c.delete(f"/api/v1/codes/{ids['a']['id']}?fingerprint=deadbeef")
        assert r.status_code == 409 and "fingerprint" in r.text
        assert c.get(f"/api/v1/codes/{ids['a']['id']}").status_code == 200

        r = c.delete(f"/api/v1/codes/{ids['a']['id']}"
                     f"?fingerprint={preview['fingerprint']}")
        assert r.status_code == 200, r.text
        result = r.json()
        assert result["deleted"] is True
        assert result["strategy"] == "delete_subtree"
        assert result["deleted_references"] == 2
        assert set(result["deleted_codes"]) == {ids["a"]["id"], ids["child"]["id"]}
        assert c.get(f"/api/v1/codes/{ids['a']['id']}").status_code == 404

        # Dependents are cleaned without breaking the surviving analyses.
        p = Project.open(path)
        try:
            assert items.get(p, ids["child"]["id"]) is None
            assert items.get(p, ids["b"]["id"]) is not None
            mrow = p.query_one("SELECT config, data FROM matrices WHERE item_id = ?",
                               (ids["mat"]["item_id"],))
            cfg = json.loads(mrow["config"])
            assert cfg["rows"] == []
            assert cfg["columns"] == [{"kind": "code", "id": ids["b"]["id"]}]
            assert mrow["data"] == "{}"
            assert [c_["id"] for c_ in framework.view(
                p, ids["fw"]["item_id"])["columns"]] == [ids["b"]["id"]]
            assert framework.view(p, ids["fw"]["item_id"])["cells"][
                f"{ids['src']['item_id']}|{ids['b']['id']}"]["summary"] == "Summary B"
            assert [m["item_id"] for m in p.query(
                "SELECT item_id FROM set_members WHERE set_id = ?",
                (ids["st"]["item_id"],))] == [ids["b"]["id"]]
            assert p.query_one("SELECT 1 FROM annotations WHERE id = ?",
                               (ids["ann"]["id"],)) is None
            assert p.query_one("SELECT 1 FROM links WHERE id = ?",
                               (ids["link"]["id"],)) is None
            assert audit.verify_chain(p)["ok"] is True
        finally:
            p.close()
        assert c.get(f"/api/v1/matrices/{ids['mat']['item_id']}").status_code == 200
        r = c.post(f"/api/v1/saved-queries/{ids['qql']['item_id']}/run")
        assert r.status_code == 409 and "code not found" in r.text

        # One Undo restores everything; Redo cleans again.
        assert c.post("/api/v1/undo").json()["undone"] is True
        p = Project.open(path)
        try:
            assert items.get(p, ids["a"]["id"]) is not None
            assert items.get(p, ids["child"]["id"]) is not None
            assert len(coding.references_for_code(p, ids["a"]["id"])) == 1
            assert len(coding.references_for_code(p, ids["child"]["id"])) == 1
            mrow = p.query_one("SELECT config, data FROM matrices WHERE item_id = ?",
                               (ids["mat"]["item_id"],))
            assert json.loads(mrow["config"])["rows"] == [
                {"kind": "code", "id": ids["a"]["id"]}]
            assert json.loads(mrow["data"]) == {"cells": [[7]]}
            view = framework.view(p, ids["fw"]["item_id"])
            assert {c_["id"] for c_ in view["columns"]} == {
                ids["a"]["id"], ids["b"]["id"]}
            assert view["cells"][f"{ids['src']['item_id']}|{ids['a']['id']}"][
                "summary"] == "Summary A"
            assert p.query_one("SELECT 1 FROM annotations WHERE id = ?",
                               (ids["ann"]["id"],)) is not None
            assert p.query_one("SELECT 1 FROM links WHERE id = ?",
                               (ids["link"]["id"],)) is not None
            assert audit.verify_chain(p)["ok"] is True
        finally:
            p.close()
        r = c.post(f"/api/v1/saved-queries/{ids['qql']['item_id']}/run")
        assert r.status_code == 200 and _result_total(r.json()) == 1
        assert c.post("/api/v1/redo").json()["redone"] is True
        assert c.get(f"/api/v1/codes/{ids['a']['id']}").status_code == 404
        assert c.post("/api/v1/undo").json()["undone"] is True

        # AI autonomy policy blocks delete until explicitly cleaned up.
        p = Project.open(path)
        try:
            p.update_settings(ai={"enabled": True, "autonomy": {
                "mode": "cruise",
                "policy": {"allowed_code_ids": [ids["a"]["id"]]}}})
            p.commit()
        finally:
            p.close()
        prev2 = c.post("/api/v1/codebook/delete/preview", json={
            "code_id": ids["a"]["id"]}).json()
        assert prev2["can_delete"] is False
        assert "autonomy_policy_references_codes" in prev2["blockers"]
        r = c.delete(f"/api/v1/codes/{ids['a']['id']}")
        assert r.status_code == 409 and "dependency_blocked" in r.text
        r = c.delete(f"/api/v1/codes/{ids['a']['id']}"
                     "?update_autonomy_policy=true"
                     f"&fingerprint={prev2['fingerprint']}")
        assert r.status_code == 200, r.text
        assert r.json()["ai_autonomy_cleaned"]["allowed_code_ids"] == [
            ids["a"]["id"]]
        assert "allowed_list_now_unrestricted" in r.json()["warnings"]
        p = Project.open(path)
        try:
            assert p.settings()["ai"]["autonomy"]["policy"] == {
                "allowed_code_ids": [],
                "allowed_code_ids_exhausted": True}
        finally:
            p.close()
        _healthy(c, path)
    finally:
        c.close()


# -- 22. Privacy withdrawal scrubs surviving codebook text ------------------

def test_privacy_withdrawal_scrubs_codebook_text_prefs_and_audit_chain(client):
    path, c = client
    sid = _create_source(c, "Jane Doe interview",
                         "Jane Doe talked about the quota.")
    consent = c.post("/api/v1/privacy/consents", json={
        "participant_code": "P01", "participant_name": "Jane Doe",
        "purposes": ["analysis"], "source_ids": [sid]}).json()
    assert consent["active"] is True

    # In-vivo code name and surviving codebook text carry the participant name.
    r = c.post("/api/v1/references/in-vivo", json={
        "name": "Jane Doe", "source_id": sid, "start_x": 0, "length_x": 8,
        "expected_privacy_revision": 0})
    assert r.status_code == 200, r.text
    code_id = r.json()["code"]["id"]
    assert c.patch(f"/api/v1/codes/{code_id}", json={
        "description": "Notes from Jane Doe", "nickname": "Jane D"}
    ).status_code == 200
    quota = _create_code(c, "Quota")["id"]
    assert c.patch(f"/api/v1/codes/{quota}", json={
        "description": "Mentioned by Jane Doe"}).status_code == 200
    r = c.post("/api/v1/annotations", json={
        "item_id": quota, "text": "Jane Doe said this",
        "start_x": 0, "length_x": 8})
    assert r.status_code == 200, r.text
    assert c.post(f"/api/v1/coding/favorites/{code_id}",
                  json={}).json()["favorite"] is True

    before = c.get("/api/v1/codebook/tree").json()
    assert any("Jane Doe" in n["name"] or "Jane Doe" in n["description"]
               for n in before["flat"])
    assert c.post("/api/v1/codebook/export",
                  json={"format": "json", "redaction": "masked"}
                  ).status_code == 200

    r = c.post(f"/api/v1/privacy/consents/{consent['id']}/withdraw",
               json={"reason": "withdrawn"})
    assert r.status_code == 200, r.text
    tomb = r.json()["tombstone"]
    counts = tomb["removed_counts"]
    assert counts["code_names_redacted"] == 1
    assert counts["code_descriptions_redacted"] == 2
    assert counts["item_nicknames_redacted"] == 1
    assert counts["item_annotations_redacted"] == 1
    assert counts["item_paths_refreshed"] >= 1
    assert counts["audit_chain_valid_after_purge"] == 1

    # Source is gone; no surviving codebook field or export leaks the name.
    assert c.get("/api/v1/sources").json()["sources"] == []
    tree = c.get("/api/v1/codebook/tree").json()
    for node in tree["flat"]:
        assert "Jane Doe" not in node["name"]
        assert "Jane Doe" not in node["description"]
        assert "Jane Doe" not in node["nickname"]
        assert "Jane Doe" not in node["path"]
    invivo_node = next(n for n in tree["flat"] if n["id"] == code_id)
    assert invivo_node["name"] and invivo_node["name"] != "Jane Doe"
    for fmt in ("json", "csv", "qdc"):
        for redaction in ("none", "masked"):
            out = c.post("/api/v1/codebook/export",
                         json={"format": fmt, "redaction": redaction})
            assert out.status_code == 200, (fmt, redaction, out.text)
            assert b"Jane Doe" not in out.content, (fmt, redaction)

    # Preferences only store IDs; names resolve live to scrubbed values.
    prefs = c.get("/api/v1/coding/prefs").json()
    assert prefs["privacy_revision"] == 1
    fav = next(x for x in prefs["favorites"] if x["code_id"] == code_id)
    assert "Jane Doe" not in fav["name"] and fav["name"]

    # Audit/event tables and the file itself no longer contain the literal.
    assert c.get("/api/v1/audit/verify").json()["ok"] is True
    p = Project.open(path)
    try:
        assert p.self_check()["ok"] is True
        assert audit.verify_chain(p)["ok"] is True
        hits = p.query(
            "SELECT name, description, nickname, hierarchical_name FROM items "
            "WHERE name LIKE '%Jane Doe%' OR description LIKE '%Jane Doe%' "
            "OR nickname LIKE '%Jane Doe%' "
            "OR hierarchical_name LIKE '%Jane Doe%'")
        assert [dict(h) for h in hits] == []
        for row in p.query("SELECT detail FROM event_log"):
            assert "Jane Doe" not in (row["detail"] or "")
        for row in p.query("SELECT forward, inverse FROM command_journal"):
            assert "Jane Doe" not in (row["forward"] or "")
            assert "Jane Doe" not in (row["inverse"] or "")
    finally:
        p.close()
    assert b"Jane Doe" not in path.read_bytes()

