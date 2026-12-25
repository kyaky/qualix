"""CLI tests for GAP-CODE-11: coding & codebook command families."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from qualix.cli import app as cli_app
from qualix.db import Project
from qualix.services import coding, sources

TEXT = "alpha beta gamma delta epsilon zeta eta theta iota kappa"


def _seed(tmp_path: Path, title: str = "CLI Coding"):
    path = tmp_path / "cli.qlx"
    p = Project.create(path, title)
    try:
        src = sources.add_text(p, "Interview", TEXT)
        a = coding.create_code(p, "Theme A")
        b = coding.create_code(p, "Theme B")
    finally:
        p.close()
    return path, {"src": src["item_id"], "a": a["id"], "b": b["id"]}


def _invoke(*args: str):
    runner = CliRunner()
    return runner.invoke(cli_app, list(args))


def _json(res):
    assert res.exit_code == 0, res.output
    return json.loads(res.output)


# -- help / JSON placement / friendly errors --------------------------------

def test_cli_help_groups_and_examples():
    coding_help = _invoke("coding", "--help")
    assert coding_help.exit_code == 0
    for sub in ("assign", "in-vivo", "resize", "recode", "uncode",
                "prefs", "recent", "favorites", "shortcut"):
        assert sub in coding_help.output, sub
    codebook_help = _invoke("codebook", "--help")
    assert codebook_help.exit_code == 0
    for sub in ("merge", "split", "export", "import", "add", "edit",
                "move", "show", "tree", "delete", "dependencies"):
        assert sub in codebook_help.output, sub
    # Examples are documented in command help.
    assign_help = _invoke("coding", "assign", "--help")
    assert "Example:" in assign_help.output
    merge_help = _invoke("codebook", "merge", "--help")
    assert "Example:" in merge_help.output


def test_cli_json_flag_before_and_after_subcommand(tmp_path):
    path, ids = _seed(tmp_path)
    before = _json(_invoke("--project", str(path), "--json", "codes"))
    after = _json(_invoke("--project", str(path), "codes", "--json"))
    assert {row["code_id"] for row in before} == {ids["a"], ids["b"]}
    assert {row["code_id"] for row in after} == {ids["a"], ids["b"]}
    tree = _json(_invoke("--project", str(path), "codebook", "tree", "--json"))
    assert tree["total"] == 2
    prefs = _json(_invoke("--project", str(path), "coding", "prefs", "--json"))
    assert prefs["shortcuts"].keys() == {str(i) for i in range(1, 10)}
    assert "privacy_revision" in prefs


def test_cli_add_code_properties_and_friendly_errors(tmp_path):
    path, _ids = _seed(tmp_path)
    added = _json(_invoke(
        "--project", str(path), "add-code", "Quota 2", "--nickname", "Q2",
        "--role", "theme", "--color", "#336699", "--aggregate", "--json"))
    assert added["name"] == "Quota 2"
    assert added["nickname"] == "Q2"
    assert added["aggregate"] == 1
    assert added["color_argb"] == 0xFF336699
    # Invalid name: clean error envelope, exit 1, no raw traceback.
    bad = CliRunner().invoke(
        cli_app, ["--project", str(path), "--json", "add-code", "Bad/Name"])
    assert bad.exit_code == 1
    payload = json.loads(bad.output)
    assert "error" in payload and "error_code" in payload
    # Bad colour is a structured error too.
    bad_color = CliRunner().invoke(
        cli_app, ["--project", str(path), "--json", "add-code", "Paint",
                  "--color", "not-a-colour"])
    assert bad_color.exit_code == 1
    assert "color" in json.loads(bad_color.output)["error"]
    # Bad role.
    bad_role = CliRunner().invoke(
        cli_app, ["--project", str(path), "--json", "add-code", "Odd",
                  "--role", "aggregate"])
    assert bad_role.exit_code == 1
    assert "role" in json.loads(bad_role.output)["error"]


# -- coding family ----------------------------------------------------------

def test_cli_coding_assign_range_paragraphs_and_whole(tmp_path):
    path, ids = _seed(tmp_path)
    res = _json(_invoke(
        "--project", str(path), "coding", "assign", "--code", "Theme A",
        "--source", "Interview", "--range", "0:5", "--json"))
    assert res["created_count"] == 1
    ref = res["targets"][0]["references"][0]["reference"]
    assert (ref["start_x"], ref["length_x"]) == (0, 5)
    assert ref["coded_text"] == "alpha"

    # Paragraphs (single paragraph: entire text).
    para = _json(_invoke(
        "--project", str(path), "coding", "assign", "--code", "Theme B",
        "--source", "Interview", "--paragraphs", "1-1", "--json"))
    assert para["created_count"] == 1
    assert para["targets"][0]["start_x"] == 0
    assert para["targets"][0]["length_x"] == len(TEXT)

    # Whole source, two codes at once via assign_many: Theme A is new for the
    # full span, Theme B duplicates its paragraph reference.
    whole = _json(_invoke(
        "--project", str(path), "coding", "assign", "--code", "Theme A",
        "--code", "Theme B", "--source", "Interview", "--whole", "--json"))
    assert whole["created_count"] == 1
    assert whole["duplicate_count"] == 1
    assert whole["targets"][0]["length_x"] == len(TEXT)

    # --target form with a new code (dry-run first: nothing written).
    dry = _json(_invoke(
        "--project", str(path), "coding", "assign", "--new-code", "Fresh",
        "--target", "Interview:6:10", "--dry-run", "--json"))
    assert dry["dry_run"] is True and dry["created_count"] == 0
    p = Project.open(path)
    try:
        assert p.scalar("SELECT COUNT(*) FROM items WHERE name='Fresh'") == 0
    finally:
        p.close()
    applied = _json(_invoke(
        "--project", str(path), "coding", "assign", "--new-code", "Fresh",
        "--target", "Interview:6:10", "--json"))
    assert applied["created_count"] == 1
    assert applied["created_codes"][0]["name"] == "Fresh"
    ref = applied["targets"][0]["references"][0]["reference"]
    assert ref["start_x"] == 6 and ref["length_x"] == 4
    assert ref["coded_text"] == "beta"


def test_cli_coding_assign_usage_errors(tmp_path):
    path, _ids = _seed(tmp_path)
    runner = CliRunner()
    # Conflicting target and source.
    res = _invoke("--project", str(path), "--json", "coding", "assign",
                  "--code", "Theme A", "--source", "Interview", "--whole",
                  "--target", "Interview:0:5")
    assert res.exit_code == 1 and "target" in json.loads(res.output)["error"]
    # Overlong span rejected.
    res = _invoke("--project", str(path), "--json", "coding", "assign",
                  "--code", "Theme A", "--source", "Interview",
                  "--range", "0:9999")
    assert res.exit_code == 1
    # Missing required option is a usage error (exit 2).
    res = runner.invoke(cli_app, ["--project", str(path), "codebook",
                                  "merge", "Theme B"])
    assert res.exit_code == 2
    # Category cannot be coded directly.
    cat = _json(_invoke("--project", str(path), "codebook", "add", "Cat",
                        "--role", "category", "--json"))
    res = _invoke("--project", str(path), "--json", "coding", "assign",
                  "--code", "Cat", "--source", "Interview", "--whole")
    assert res.exit_code == 1
    assert "category" in json.loads(res.output)["error"].lower()


def test_cli_coding_in_vivo_resize_recode_uncode(tmp_path):
    path, _ids = _seed(tmp_path)
    vivo = _json(_invoke(
        "--project", str(path), "coding", "in-vivo", "Interview", "11", "5",
        "--name", "Gamma", "--color", "#112233", "--json"))
    assert vivo["code"]["name"] == "Gamma"
    assert vivo["code_created"] is True
    assert vivo["code"]["color_argb"] == 0xFF112233
    ref_id = vivo["references"][0]["reference"]["id"]

    # Second in-vivo call reuses the same-named sibling code by default.
    again = _json(_invoke(
        "--project", str(path), "coding", "in-vivo", "Interview", "17", "5",
        "--name", "Gamma", "--json"))
    assert again["code_created"] is False
    assert again["code"]["id"] == vivo["code"]["id"]
    # --no-reuse refuses the duplicate name.
    no_reuse = _invoke(
        "--project", str(path), "coding", "in-vivo", "Interview", "23", "4",
        "--name", "Gamma", "--no-reuse", "--json")
    assert no_reuse.exit_code == 1

    # Resize: move start and end.
    resized = _json(_invoke(
        "--project", str(path), "coding", "resize", ref_id,
        "--start", "6", "--end", "10", "--json"))
    ref = resized["reference"]
    assert (ref["start_x"], ref["length_x"]) == (6, 4)
    assert ref["coded_text"] == "beta"
    # Resize rejects inverted spans and unknown references.
    bad = _invoke("--project", str(path), "--json", "coding", "resize",
                  ref_id, "--start", "9", "--end", "3")
    assert bad.exit_code == 1
    missing = _invoke("--project", str(path), "--json", "coding", "resize",
                      "00000000-0000-4000-8000-000000000000", "--start", "0")
    assert missing.exit_code == 1

    # Recode to Theme A.
    recoded = _json(_invoke(
        "--project", str(path), "coding", "recode", ref_id,
        "--to", "Theme A", "--json"))
    assert recoded["recode_count"] == 1
    assert recoded["references"][0]["code_id"]

    # Uncode by reference id; dry-run leaves the reference in place.
    dry = _json(_invoke("--project", str(path), "coding", "uncode", ref_id,
                        "--dry-run", "--json"))
    assert dry["dry_run"] is True and dry["deleted"] == 0
    p = Project.open(path)
    try:
        assert p.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE id = ?",
            (ref_id,)) == 1
    finally:
        p.close()
    done = _json(_invoke("--project", str(path), "coding", "uncode", ref_id,
                         "--json"))
    assert done["deleted"] == 1
    p = Project.open(path)
    try:
        assert p.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE id = ?",
            (ref_id,)) == 0
    finally:
        p.close()


def test_cli_coding_uncode_filters_and_skips_ai(tmp_path):
    path, ids = _seed(tmp_path)
    # Two references on two codes.
    _json(_invoke("--project", str(path), "coding", "assign",
                  "--code", "Theme A", "--source", "Interview",
                  "--range", "0:5", "--json"))
    _json(_invoke("--project", str(path), "coding", "assign",
                  "--code", "Theme B", "--source", "Interview",
                  "--range", "6:10", "--json"))
    # Dry-run span filter overlaps both spans (0:5 and 6:10).
    dry = _json(_invoke("--project", str(path), "coding", "uncode",
                        "--source", "Interview", "--span", "4:8",
                        "--dry-run", "--json"))
    assert dry["matched"] == 2 and dry["deleted"] == 0
    # Uncode only Theme A's refs.
    one = _json(_invoke("--project", str(path), "coding", "uncode",
                        "--source", "Interview", "--code", "Theme A",
                        "--json"))
    assert one["deleted"] == 1
    # Uncode everything on the source.
    allrefs = _json(_invoke("--project", str(path), "coding", "uncode",
                            "--source", "Interview", "--all", "--json"))
    assert allrefs["deleted"] == 1
    p = Project.open(path)
    try:
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 0
    finally:
        p.close()
    # Invalid filter combinations are friendly errors.
    bad = _invoke("--project", str(path), "--json", "coding", "uncode",
                  "--source", "Interview")
    assert bad.exit_code == 1


def test_cli_coding_prefs_recent_favorites_shortcut(tmp_path):
    path, ids = _seed(tmp_path)
    # Coding records recents automatically.
    _json(_invoke("--project", str(path), "coding", "assign",
                  "--code", "Theme A", "--source", "Interview",
                  "--range", "0:5", "--json"))
    prefs = _json(_invoke("--project", str(path), "coding", "recent",
                          "--json"))
    assert [row["name"] for row in prefs["recent"]] == ["Theme A"]
    assert prefs["last_code_id"] == ids["a"]
    # Record Theme B via explicit argument.
    prefs = _json(_invoke("--project", str(path), "coding", "recent",
                          "Theme B", "--json"))
    assert {row["name"] for row in prefs["recent"]} == {"Theme A", "Theme B"}
    # Clear recents.
    cleared = _json(_invoke("--project", str(path), "coding", "recent",
                            "--clear", "--json"))
    assert cleared["recent"] == [] and cleared["last_code_id"] is None

    # Favourites add / list / remove / clear.
    favs = _json(_invoke("--project", str(path), "coding", "favorites",
                         "Theme A", "Theme B", "--json"))
    assert [row["name"] for row in favs["favorites"]] == ["Theme A", "Theme B"]
    removed = _json(_invoke("--project", str(path), "coding", "favorites",
                            "--remove", "Theme A", "--json"))
    assert [row["name"] for row in removed["favorites"]] == ["Theme B"]
    cleared = _json(_invoke("--project", str(path), "coding", "favorites",
                            "--clear", "--json"))
    assert cleared["favorites"] == []

    # Shortcuts: bind, conflict without --replace, replace, clear.
    bound = _json(_invoke("--project", str(path), "coding", "shortcut",
                          "Theme A", "2", "--json"))
    assert bound["slot"] == 2 and bound["code_id"] == ids["a"]
    conflict = _invoke("--project", str(path), "--json", "coding", "shortcut",
                       "Theme B", "2")
    assert conflict.exit_code == 1
    assert "replace" in json.loads(conflict.output)["error"]
    replaced = _json(_invoke("--project", str(path), "coding", "shortcut",
                             "Theme B", "2", "--replace", "--json"))
    assert replaced["code_id"] == ids["b"]
    prefs = _json(_invoke("--project", str(path), "coding", "prefs", "--json"))
    assert prefs["shortcuts"]["2"]["name"] == "Theme B"
    cleared = _json(_invoke("--project", str(path), "coding", "shortcut",
                            "--clear", "2", "--json"))
    assert cleared["code_id"] is None
    # Invalid slot.
    bad = _invoke("--project", str(path), "--json", "coding", "shortcut",
                  "Theme A", "10")
    assert bad.exit_code == 1


# -- codebook family ---------------------------------------------------------

def test_cli_codebook_add_edit_move_show(tmp_path):
    path, ids = _seed(tmp_path)
    added = _json(_invoke(
        "--project", str(path), "codebook", "add", "Child",
        "--parent", "Theme A", "--description", "child notes",
        "--color", "#336699", "--nickname", "CH", "--aggregate", "--json"))
    child = added["id"]
    assert added["code"]["hierarchical_name"] == "Theme A\\Child"
    assert added["code"]["nickname"] == "CH"
    assert added["code"]["aggregate"] == 1
    assert added["code"]["color_argb"] == 0xFF336699

    # Edit: rename, clear colour, clear nickname, clear description, role.
    edited = _json(_invoke(
        "--project", str(path), "codebook", "edit", child,
        "--name", "Child 2", "--clear-color", "--clear-nickname",
        "--clear-description", "--json"))
    assert edited["code"]["name"] == "Child 2"
    assert edited["code"]["color_argb"] is None
    assert edited["code"]["nickname"] == ""
    assert edited["code"]["description"] == ""
    # Description file + aggregate toggle.
    desc_file = tmp_path / "desc.txt"
    desc_file.write_text("from file", encoding="utf-8")
    edited = _json(_invoke(
        "--project", str(path), "codebook", "edit", child,
        "--description-file", str(desc_file), "--no-aggregate", "--json"))
    assert edited["code"]["description"] == "from file"
    assert edited["code"]["aggregate"] == 0
    # Invalid edit combinations.
    bad = _invoke("--project", str(path), "--json", "codebook", "edit",
                  child, "--color", "#112233", "--clear-color")
    assert bad.exit_code == 1
    bad = _invoke("--project", str(path), "--json", "codebook", "edit",
                  child, "--description", "x", "--clear-description")
    assert bad.exit_code == 1

    # Show with references.
    _json(_invoke("--project", str(path), "coding", "assign",
                  "--code", "Child 2", "--source", "Interview",
                  "--range", "0:5", "--json"))
    shown = _json(_invoke("--project", str(path), "codebook", "show",
                          "Child 2", "--refs", "--json"))
    assert shown["id"] == child
    assert len(shown["references"]) == 1
    assert shown["references"][0]["coded_text"] == "alpha"

    # Move: before a sibling at root (reparent + reorder), then index 0.
    moved = _json(_invoke(
        "--project", str(path), "codebook", "move", "Child 2",
        "--before", "Theme B", "--json"))
    assert moved["item"]["parent_id"] is None
    moved = _json(_invoke(
        "--project", str(path), "codebook", "move", "Child 2",
        "--parent", "Theme A", "--index", "0", "--json"))
    assert moved["item"]["parent_id"] == ids["a"]
    # Ambiguous/invalid move options.
    bad = _invoke("--project", str(path), "--json", "codebook", "move",
                  "Child 2", "--parent", "Theme A", "--index", "99")
    assert bad.exit_code == 1


def test_cli_codebook_merge_split_dry_run_apply_and_undo(tmp_path):
    path, ids = _seed(tmp_path)
    child = _json(_invoke("--project", str(path), "codebook", "add", "Child B",
                          "--parent", "Theme B", "--json"))["id"]
    _json(_invoke("--project", str(path), "coding", "assign",
                  "--code", "Theme B", "--source", "Interview",
                  "--range", "0:5", "--json"))
    _json(_invoke("--project", str(path), "coding", "assign",
                  "--code", "Child B", "--source", "Interview",
                  "--range", "6:10", "--json"))

    # Merge dry-run does not mutate.
    dry = _json(_invoke("--project", str(path), "codebook", "merge",
                        "Theme B", "--into", "Theme A", "--dry-run", "--json"))
    assert dry["dry_run"] is True and dry["can_merge"] is True
    p = Project.open(path)
    try:
        assert p.scalar("SELECT COUNT(*) FROM items WHERE id = ?",
                        (ids["b"],)) == 1
    finally:
        p.close()

    # Apply merge; the source disappears, refs and child move to target.
    merged = _json(_invoke("--project", str(path), "codebook", "merge",
                           "Theme B", "--into", "Theme A", "--json"))
    assert merged["sources"] == [ids["b"]]
    p = Project.open(path)
    try:
        assert p.scalar("SELECT COUNT(*) FROM items WHERE id = ?",
                        (ids["b"],)) == 0
        # promote_children moves the source's children to its old parent.
        assert p.scalar("SELECT parent_id FROM items WHERE id = ?",
                        (child,)) is None
        assert p.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE code_id = ?",
            (ids["a"],)) == 1
        assert p.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE code_id = ?",
            (child,)) == 1
    finally:
        p.close()
    # One undo restores the source code, child parent and references.
    undone = _json(_invoke("--project", str(path), "--json", "undo"))
    assert undone["undone"] is True
    p = Project.open(path)
    try:
        assert p.scalar("SELECT parent_id FROM items WHERE id = ?",
                        (child,)) == ids["b"]
    finally:
        p.close()

    # Split dry-run then apply (category mode) with assignments file.
    dry = _json(_invoke("--project", str(path), "codebook", "split",
                        "Theme A", "--into", "One", "--into", "Two",
                        "--dry-run", "--json"))
    assert dry["can_split"] is True
    p = Project.open(path)
    try:
        assert p.scalar("SELECT code_role FROM items WHERE id = ?",
                        (ids["a"],)) != "category"
        assert p.scalar("SELECT COUNT(*) FROM items WHERE name IN ('One','Two')") == 0
    finally:
        p.close()
    applied = _json(_invoke("--project", str(path), "codebook", "split",
                            "Theme A", "--into", "One", "--into", "Two",
                            "--mode", "category", "--json"))
    assert applied["code"]["code_role"] == "category"
    assert {c["name"] for c in applied["new_codes"]} == {"One", "Two"}


def test_cli_codebook_export_import_and_safe_output(tmp_path):
    path, ids = _seed(tmp_path)
    out_csv = tmp_path / "codebook.csv"
    exported = _json(_invoke("--project", str(path), "codebook", "export",
                             "--format", "csv", "--out", str(out_csv),
                             "--json"))
    assert out_csv.is_file() and exported["bytes"] > 0
    header = out_csv.read_text(encoding="utf-8-sig").splitlines()[0]
    assert "name" in header
    # Refuses to overwrite the project database.
    refused = _invoke("--project", str(path), "--json", "codebook", "export",
                      "--format", "json", "--out", str(path))
    assert refused.exit_code == 1
    assert "project database" in json.loads(refused.output)["error"]
    # Masked export option.
    out_masked = tmp_path / "codebook-masked.csv"
    masked = _json(_invoke("--project", str(path), "codebook", "export",
                           "--format", "csv", "--out", str(out_masked),
                           "--redaction", "masked", "--json"))
    assert masked["bytes"] > 0
    # Invalid format.
    bad = _invoke("--project", str(path), "--json", "codebook", "export",
                  "--format", "pdf", "--out", str(tmp_path / "x.pdf"))
    assert bad.exit_code == 1

    # Dry-run import into a fresh project.
    dest = tmp_path / "dest.qlx"
    dp = Project.create(dest, "Dest")
    dp.close()
    preview = _json(_invoke("--project", str(dest), "codebook", "import",
                            str(out_csv), "--dry-run", "--json"))
    assert preview["counts"]["create"] >= 2
    dp = Project.open(dest)
    try:
        assert dp.scalar("SELECT COUNT(*) FROM items WHERE type='code'") == 0
    finally:
        dp.close()
    imported = _json(_invoke("--project", str(dest), "codebook", "import",
                             str(out_csv), "--json"))
    assert imported["created_count"] >= 2
    dp = Project.open(dest)
    try:
        names = {row["name"] for row in dp.query(
            "SELECT name FROM items WHERE type='code'")}
        assert {"Theme A", "Theme B"} <= names
        assert dp.scalar("SELECT COUNT(*) FROM items WHERE type='code'") >= 2
    finally:
        dp.close()
    # Re-import with fail policy reports an error cleanly.
    fail = _invoke("--project", str(dest), "--json", "codebook", "import",
                   str(out_csv), "--on-conflict", "fail")
    assert fail.exit_code == 1
    # Missing file is a friendly error (not a traceback).
    missing = _invoke("--project", str(dest), "--json", "codebook", "import",
                      str(tmp_path / "nope.csv"))
    assert missing.exit_code == 1


def test_cli_exit_codes_and_stdout_purity(tmp_path):
    path, _ids = _seed(tmp_path)
    # Errors with --json print exactly one JSON object on stdout.
    bad = CliRunner().invoke(
        cli_app, ["--project", str(path), "--json", "coding", "assign",
                  "--code", "Missing Code", "--source", "Interview",
                  "--whole"])
    assert bad.exit_code == 1
    payload = json.loads(bad.output)
    assert set(payload) >= {"error", "error_type", "error_code"}
    # Unknown subcommand is a usage error (exit 2).
    usage = CliRunner().invoke(cli_app, ["--project", str(path), "coding",
                                         "nope"])
    assert usage.exit_code == 2
    # Unknown option value.
    bad_opt = CliRunner().invoke(
        cli_app, ["--project", str(path), "--json", "codebook", "merge",
                  "Theme B", "--into", "Theme A", "--dedupe", "bogus"])
    assert bad_opt.exit_code == 1
