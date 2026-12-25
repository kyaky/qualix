"""GAP-CASE-13: CLI family for cases, classifications, sheets and compare."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from qualix.cli import app
from qualix.db import Project
from qualix.services import cases, coding, sources

runner = CliRunner()


def _invoke(path, *args):
    return runner.invoke(app, ["--project", str(path), *args])


def _json(res):
    assert res.exit_code == 0, res.output
    return json.loads(res.output)


def _init(tmp_path):
    path = tmp_path / "cli-cases.qlx"
    p = Project.create(path, "CLI Cases")
    src = sources.add_text(p, "Ken.txt", "alpha beta gamma delta")
    src2 = sources.add_text(p, "Wanda.txt", "one two three four")
    code = coding.create_code(p, "Fishing")
    p.close()
    return path, src["item_id"], src2["item_id"], code["id"]


def test_case_create_set_link_code_show_list_json(tmp_path):
    path, src, src2, code = _init(tmp_path)
    cls = _json(_invoke(path, "classification", "create", "Participant", "--json"))
    assert cls["id"] and cls["kind"] == "case"
    cid = cls["id"]

    r = _invoke(path, "classification", "attr-add", "Participant", "Region",
                "--type", "single_select", "--option", "North",
                "--option", "South", "--json")
    attr = _json(r)
    assert attr["data_type"] == "single_select"
    assert [o["label"] for o in attr["options"]] == ["North", "South"]
    region_id = attr["id"]

    age = _json(_invoke(path, "classification", "attr-add", "Participant",
                        "Age Group", "--type", "integer", "--json"))
    assert age["data_type"] == "integer"
    tags = _json(_invoke(path, "classification", "attr-add", "Participant",
                         "Tags", "--type", "multi_select", "--option", "A",
                         "--option", "B", "--json"))
    assert tags["data_type"] == "multi_select"
    _json(_invoke(path, "classification", "attr-add", "Participant",
                  "Active", "--type", "boolean", "--json"))
    _json(_invoke(path, "classification", "attr-add", "Participant",
                  "Enrolled", "--type", "date", "--json"))

    r = _invoke(path, "case", "create", "Ken", "--classification", "Participant",
                "--alias", "K", "--description", "Kenny",
                "--set", "Region=North", "--set", "Age Group=50",
                "--set", "Tags=A|B", "--set", "Active=true",
                "--set", "Enrolled=2024-01-31", "--json")
    ken = _json(r)
    assert ken["id"] and ken["name"] == "Ken" and ken["alias"] == "K"
    by_attr = {v["attribute"]: v["value"] for v in ken["values"]}
    assert by_attr["Region"] == "North"
    assert float(by_attr["Age Group"]) == 50.0
    assert str(by_attr["Active"]).lower() == "true"
    assert by_attr["Enrolled"] == "2024-01-31"
    assert sorted(v["value"] for v in ken["values"]
                  if v["attribute"] == "Tags") == ["A", "B"]
    ken_id = ken["id"]

    wanda = _json(_invoke(path, "case", "create", "Wanda",
                          "--classification", "Participant",
                          "--set", "Region=South", "--json"))
    assert wanda["id"]
    wanda_id = wanda["id"]

    # Link + whole/range coding attached to the case.
    linked = _invoke(path, "case", "link", "Ken", src, "--kind", "whole")
    assert linked.exit_code == 0, linked.output
    r = _invoke(path, "case", "code", "Ken", code, "--source", src,
                "--range", "0:5", "--json")
    coded = _json(r)
    assert coded["created"] is True
    assert coded["reference"]["start_x"] == 0
    assert coded["reference"]["length_x"] == 5
    assert coded["reference"]["code_id"] == code
    assert coded["id"] == coded["reference"]["id"]
    whole = _json(_invoke(path, "case", "code", "Ken", code, "--source", src,
                          "--whole", "--json"))
    assert whole["reference"]["length_x"] == len("alpha beta gamma delta")
    unlinked = _invoke(path, "case", "code", "Ken", code, "--source", src2,
                       "--whole", "--json")
    assert unlinked.exit_code == 1
    assert "not linked" in json.loads(unlinked.output)["error"]
    _json(_invoke(path, "case", "link", "Ken", src2, "--kind", "whole"))
    row_ref = _json(_invoke(path, "case", "code", "Ken", code, "--source",
                            src2, "--row", "2", "--col", "1", "--json"))
    assert row_ref["reference"]["ref_type"] == "rows"
    assert row_ref["reference"]["start_y"] == 2

    show = _json(_invoke(path, "case", "show", "Ken", "--json"))
    assert show["id"] == ken_id and show["name"] == "Ken"
    assert show["links"]["effective_sources"] == sorted([src, src2])
    assert any(c["id"] == cid for c in show["classifications"])

    listed = _json(_invoke(path, "case", "list", "--json"))
    assert listed["total"] == 2
    names = [c["name"] for c in listed["cases"]]
    assert names == ["Ken", "Wanda"]
    by_region = _json(_invoke(path, "case", "list", "--attribute",
                              "Region=North", "--json"))
    assert [c["id"] for c in by_region["cases"]] == [ken_id]
    by_cls = _json(_invoke(path, "case", "list", "--classification",
                           "Participant", "--json"))
    assert by_cls["total"] == 2
    with_src = _json(_invoke(path, "case", "list", "--has-sources", "--json"))
    assert [c["id"] for c in with_src["cases"]] == [ken_id]
    searched = _json(_invoke(path, "case", "list", "--search", "wanda", "--json"))
    assert [c["id"] for c in searched["cases"]] == [wanda_id]

    updated = _json(_invoke(path, "case", "update", "Ken", "--name", "Kenneth",
                            "--alias", "K2", "--json"))
    assert updated["id"] == ken_id and updated["name"] == "Kenneth"
    assert updated["alias"] == "K2"

    # --set on existing case: replace single value, append multi with --add.
    r = _invoke(path, "case", "set", "Kenneth", "Region", "South", "--json")
    written = _json(r)
    assert written["attribute_id"] == region_id
    assert written["value"] == ["South"]
    _json(_invoke(path, "classification", "attr-option-add", "Participant",
                  "Tags", "C", "--json"))
    _json(_invoke(path, "case", "set", "Kenneth", "Tags", "C", "--add", "--json"))
    show2 = _json(_invoke(path, "case", "show", "Kenneth", "--json"))
    tags_now = sorted(v["value"] for v in show2["values"]
                      if v["attribute"] == "Tags")
    assert tags_now == ["A", "B", "C"]

    cleared = _json(_invoke(path, "case", "set", "Kenneth", "Region",
                            "--clear", "--json"))
    assert cleared["cleared"] == 1
    assert not any(v["attribute"] == "Region" for v in cleared["values"])

    # --add is only valid for multi_select attributes.
    bad_add = _invoke(path, "case", "set", "Kenneth", "Region", "South",
                      "--add", "--json")
    assert bad_add.exit_code == 1
    assert "multi_select" in json.loads(bad_add.output)["error"]

    # Error envelope: unknown classification (and malformed --set).
    bad = _invoke(path, "case", "create", "Zed", "--classification",
                  "NoSuchClass", "--json")
    assert bad.exit_code == 1
    err = json.loads(bad.output)
    assert "error" in err and "classification" in err["error"]
    bad2 = _invoke(path, "case", "create", "Zed", "--set", "novalue", "--json")
    assert bad2.exit_code == 1
    assert "--set must be ATTR=VALUE" in json.loads(bad2.output)["error"]


def test_case_delete_requires_yes_and_dry_run_and_consent_blocker(tmp_path):
    path, src, _src2, _code = _init(tmp_path)
    _json(_invoke(path, "case", "create", "Temp", "--json"))
    dry = _invoke(path, "case", "delete", "Temp", "--dry-run", "--json")
    assert dry.exit_code == 0, dry.output
    prev = json.loads(dry.output)
    assert prev["dry_run"] is True and prev["can_delete"] is True
    assert "counts" in prev

    no_yes = _invoke(path, "case", "delete", "Temp", "--json")
    assert no_yes.exit_code == 1
    payload = json.loads(no_yes.output)
    assert payload["requires_yes"] is True
    assert payload["error_type"] == "confirmation_required"
    assert _invoke(path, "case", "show", "Temp", "--json").exit_code == 0

    done = _json(_invoke(path, "case", "delete", "Temp", "--yes", "--json"))
    assert done["deleted"] is True
    assert _invoke(path, "case", "show", "Temp", "--json").exit_code == 1

    # Consent-linked case is blocked.
    from qualix.services import privacy
    p = Project.open(path)
    try:
        c = cases.create_case(p, "Consented")
        consent = privacy.create_consent(
            p, participant_code="P1", participant_name="Consented",
            purposes=["sharing"])
        privacy.link_cases(p, consent["id"], [c["id"]])
    finally:
        p.close()
    blocked_dry = _json(_invoke(path, "case", "delete", "Consented",
                                "--dry-run", "--json"))
    assert blocked_dry["can_delete"] is False
    assert "consent_linked_case" in blocked_dry["blockers"]
    blocked = _invoke(path, "case", "delete", "Consented", "--yes", "--json")
    assert blocked.exit_code == 1
    err = json.loads(blocked.output)
    assert "blocked" in err["error"].lower() or "consent" in err["error"].lower()


def test_classification_attribute_options_and_retire(tmp_path):
    path, _src, _src2, _code = _init(tmp_path)
    cls = _json(_invoke(path, "classification", "create", "Survey", "--json"))
    cid = cls["id"]
    lst = _json(_invoke(path, "classification", "list", "--json"))
    assert [c["id"] for c in lst["classifications"]] == [cid]

    region = _json(_invoke(path, "classification", "attr-add", "Survey", "Region",
                           "--type", "single_select", "--option", "North",
                           "--json"))
    attr_id = region["id"]
    add = _json(_invoke(path, "classification", "attr-option-add", "Survey",
                        "Region", "West", "--json"))
    assert add["label"] == "West"
    dup = _invoke(path, "classification", "attr-option-add", "Survey",
                  "Region", "North", "--json")
    assert dup.exit_code == 1
    assert "already exists" in json.loads(dup.output)["error"]

    _json(_invoke(path, "case", "create", "Ann", "--classification", "Survey",
                  "--set", "Region=North", "--json"))
    # In-use option: reject is refused, retire succeeds and keeps values.
    rej = _invoke(path, "classification", "attr-option-remove", "Survey",
                  "Region", "North", "--on-in-use", "reject", "--json")
    assert rej.exit_code == 1
    assert "in use" in json.loads(rej.output)["error"]
    retired = _json(_invoke(path, "classification", "attr-option-remove",
                            "Survey", "Region", "North",
                            "--on-in-use", "retire", "--json"))
    assert retired["outcome"] == "retired" and retired["in_use"] == 1
    show = _json(_invoke(path, "classification", "show", "Survey", "--json"))
    north = next(o for o in show["attributes"][0]["options"]
                 if o["label"] == "North")
    assert north["active"] == 0
    # Unused option removal deletes it.
    removed = _json(_invoke(path, "classification", "attr-option-remove",
                            "Survey", "Region", "West", "--json"))
    assert removed["outcome"] == "deleted"

    # attr-set: rename works; type change with values is blocked.
    renamed = _json(_invoke(path, "classification", "attr-set", "Survey",
                            "Region", "--name", "Zone",
                            "--description", "Geographic zone", "--json"))
    assert renamed["name"] == "Zone" and renamed["description"] == "Geographic zone"
    blocked = _invoke(path, "classification", "attr-set", "Survey", "Zone",
                      "--type", "text", "--json")
    assert blocked.exit_code == 1
    assert "existing value" in json.loads(blocked.output)["error"]

    # attr-delete requires --yes and undo restores the definition.
    dry = _json(_invoke(path, "classification", "attr-delete", "Survey", "Zone",
                        "--dry-run", "--json"))
    assert dry["counts"]["values"] == 1
    no_yes = _invoke(path, "classification", "attr-delete", "Survey", "Zone",
                     "--json")
    assert no_yes.exit_code == 1
    deleted = _json(_invoke(path, "classification", "attr-delete", "Survey",
                            "Zone", "--yes", "--json"))
    assert deleted["deleted"] is True and deleted["values"] == 1
    after = _json(_invoke(path, "classification", "show", "Survey", "--json"))
    assert after["attributes"] == []
    _invoke(path, "undo")
    restored = _json(_invoke(path, "classification", "show", "Survey", "--json"))
    assert [a["name"] for a in restored["attributes"]] == ["Zone"]

    # Classification update + delete policy.
    upd = _json(_invoke(path, "classification", "update", "Survey",
                        "--description", "Updated", "--json"))
    assert upd["description"] == "Updated"
    no_yes_cls = _invoke(path, "classification", "delete", "Survey", "--json")
    assert no_yes_cls.exit_code == 1
    dry_cls = _json(_invoke(path, "classification", "delete", "Survey",
                            "--dry-run", "--json"))
    assert dry_cls["counts"]["attributes"] == 1
    gone = _json(_invoke(path, "classification", "delete", "Survey",
                         "--yes", "--json"))
    assert gone["deleted"] is True
    assert _invoke(path, "classification", "show", "Survey", "--json").exit_code == 1


def test_sheet_export_import_dry_run_apply_roundtrip(tmp_path):
    path, _src, _src2, _code = _init(tmp_path)
    cls = _json(_invoke(path, "classification", "create", "Participant", "--json"))
    cid = cls["id"]
    _json(_invoke(path, "classification", "attr-add", "Participant", "Region",
                  "--type", "single_select", "--option", "North",
                  "--option", "South", "--json"))
    _json(_invoke(path, "classification", "attr-add", "Participant", "Age",
                  "--type", "number", "--json"))
    _json(_invoke(path, "case", "create", "Ken", "--classification", "Participant",
                  "--set", "Region=North", "--set", "Age=50", "--json"))

    out_csv = tmp_path / "sheet.csv"
    exported = _json(_invoke(path, "classification", "sheet-export", "Participant",
                             str(out_csv), "--json"))
    assert exported["format"] == "csv"
    assert out_csv.is_file()
    text = out_csv.read_text(encoding="utf-8-sig")
    assert "Region" in text and "Ken" in text and "North" in text

    # Dry-run on the unchanged export previews existing rows, no writes.
    dry = _json(_invoke(path, "classification", "sheet-import", "Participant",
                        str(out_csv), "--dry-run", "--json"))
    assert dry["dry_run"] is True
    assert dry["preview"]["can_apply"] is True

    # Add a new case row + update Ken, then apply.
    lines = text.strip().splitlines()
    header = lines[0].split(",")
    # Change Ken's region to South and append a new row for Wanda.
    for i, line in enumerate(lines):
        if "Ken" in line:
            parts = line.split(",")
            parts[header.index("Region")] = "South"
            lines[i] = ",".join(parts)
    new_row = []
    for h in header:
        if h == "name":
            new_row.append("Wanda")
        elif h == "Region":
            new_row.append("North")
        elif h == "Age":
            new_row.append("44")
        else:
            new_row.append("")
    lines.append(",".join(new_row))
    out_csv.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    applied = _json(_invoke(path, "classification", "sheet-import", "Participant",
                            str(out_csv), "--json"))
    assert applied["applied"] is True
    assert applied["result"]["created_items"] == 1
    wanda = _json(_invoke(path, "case", "show", "Wanda", "--json"))
    vals = {v["attribute"]: v["value"] for v in wanda["values"]}
    assert vals["Region"] == "North" and float(vals["Age"]) == 44.0
    ken = _json(_invoke(path, "case", "show", "Ken", "--json"))
    kvals = {v["attribute"]: v["value"] for v in ken["values"]}
    assert kvals["Region"] == "South"

    # Unknown option with reject policy is a clean error envelope.
    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text("name,Region\nBad,Atlantis\n", encoding="utf-8-sig")
    bad = _invoke(path, "classification", "sheet-import", "Participant",
                  str(bad_csv), "--on-unknown-option", "reject", "--json")
    assert bad.exit_code == 1
    err = json.loads(bad.output)
    assert "error" in err

    # --types creates missing attributes with declared types before import.
    typed_csv = tmp_path / "typed.csv"
    typed_csv.write_text("name,Region,Score\nTess,North,9.5\n",
                         encoding="utf-8-sig")
    typed = _json(_invoke(path, "classification", "sheet-import", "Participant",
                          str(typed_csv), "--types", '{"Score": "number"}',
                          "--json"))
    assert typed["applied"] is True
    tess = _json(_invoke(path, "case", "show", "Tess", "--json"))
    tvals = {v["attribute"]: v["value"] for v in tess["values"]}
    assert tvals["Region"] == "North" and float(tvals["Score"]) == 9.5

    # XLSX export roundtrip smoke (file written).
    out_xlsx = tmp_path / "sheet.xlsx"
    xlsx = _json(_invoke(path, "classification", "sheet-export", "Participant",
                         str(out_xlsx), "--redaction", "masked", "--json"))
    assert xlsx["format"] == "xlsx" and out_xlsx.is_file()
    assert xlsx["redaction"] == "masked"


def test_crosstab_and_compare_cli(tmp_path):
    path, src, src2, code = _init(tmp_path)
    cls = _json(_invoke(path, "classification", "create", "Participant", "--json"))
    cid = cls["id"]
    _json(_invoke(path, "classification", "attr-add", "Participant", "Community",
                  "--type", "single_select", "--option", "North",
                  "--option", "South", "--json"))
    _json(_invoke(path, "classification", "attr-add", "Participant", "Age",
                  "--type", "single_select", "--option", "Young",
                  "--option", "Old", "--json"))
    ken = _json(_invoke(path, "case", "create", "Ken", "--classification",
                        "Participant", "--set", "Community=North",
                        "--set", "Age=Old", "--json"))
    wanda = _json(_invoke(path, "case", "create", "Wanda", "--classification",
                          "Participant", "--set", "Community=South",
                          "--set", "Age=Young", "--json"))
    _json(_invoke(path, "case", "link", "Ken", src, "--kind", "whole"))
    _json(_invoke(path, "case", "link", "Wanda", src2, "--kind", "whole"))
    _json(_invoke(path, "case", "code", "Ken", code, "--source", src,
                  "--range", "0:5", "--json"))
    _json(_invoke(path, "case", "code", "Wanda", code, "--source", src2,
                  "--range", "0:3", "--json"))

    ct = _json(_invoke(path, "crosstab", "--code", code,
                       "--by-attribute", "Community", "--metric", "references",
                       "--save", "Fishing by community", "--json"))
    assert ct["columns"] == ["North", "South"]
    assert ct["cells"] == [[1, 1]]
    assert ct["metric"] == "references"
    assert ct["id"] and ct["id"] == ct["matrix_id"]
    assert ct["saved"] == "Fishing by community"
    p = Project.open(path, readonly=True)
    try:
        saved = p.query_one(
            "SELECT i.name, m.config, m.data FROM matrices m "
            "JOIN items i ON i.id = m.item_id WHERE m.item_id = ?",
            (ct["id"],))
        assert saved is not None and saved["name"] == "Fishing by community"
        cfg = json.loads(saved["config"])
        assert cfg["attribute_id"] and cfg["attribute_values"] == ["North", "South"]
        data = json.loads(saved["data"])
        assert data["cells"] == [[1, 1]]
    finally:
        p.close()

    ct_cases = _json(_invoke(path, "crosstab", "--code", code,
                             "--by-attribute", "Community", "--metric", "cases",
                             "--json"))
    assert ct_cases["cells"] == [[1, 1]]

    # Attribute x attribute comparison (cases metric) + percentages.
    rows = json.dumps([{"attribute": "Community", "value": "North"},
                       {"attribute": "Community", "value": "South"}])
    cols = json.dumps([{"attribute": "Age", "value": "Young"},
                       {"attribute": "Age", "value": "Old"}])
    cmp = _json(_invoke(path, "compare", "--rows-json", rows,
                        "--columns-json", cols, "--metric", "cases",
                        "--percentages", "column", "--json"))
    assert cmp["rows"] == ["Community=North", "Community=South"]
    assert cmp["columns"] == ["Age=Young", "Age=Old"]
    assert cmp["cells"] == [[0, 1], [1, 0]]
    pct = cmp["percentages"]["cells"]
    assert pct[1][0] == pytest.approx(1.0) and pct[0][1] == pytest.approx(1.0)

    # Code x attribute via compare with references.
    rows_code = json.dumps([{"code": code}])
    cmp2 = _json(_invoke(path, "compare", "--rows-json", rows_code,
                         "--columns-json", cols, "--metric", "references",
                         "--save", "Saved compare", "--json"))
    assert cmp2["rows"] == ["Fishing"]
    assert cmp2["columns"] == ["Age=Young", "Age=Old"]
    assert cmp2["cells"] == [[1, 1]]
    assert cmp2["id"]

    # code x attribute works with cases metric; code x code is rejected cleanly.
    cmp_cases = _json(_invoke(path, "compare", "--rows-json", rows_code,
                              "--columns-json", cols, "--metric", "cases",
                              "--json"))
    assert cmp_cases["cells"] == [[1, 1]]
    bad = _invoke(path, "compare", "--rows-json", rows_code,
                  "--columns-json", rows_code, "--metric", "cases", "--json")
    assert bad.exit_code == 1
    assert "attribute_value" in json.loads(bad.output)["error"]

    # Invalid JSON -> exit 1 envelope.
    bad_json = _invoke(path, "compare", "--rows-json", "{not json",
                       "--columns-json", cols, "--json")
    assert bad_json.exit_code == 1
    assert "JSON" in json.loads(bad_json.output)["error"]


def test_case_merge_split_and_links_backfill(tmp_path):
    path, src, src2, _code = _init(tmp_path)
    cls = _json(_invoke(path, "classification", "create", "Participant", "--json"))
    _json(_invoke(path, "classification", "attr-add", "Participant", "Region",
                  "--type", "single_select", "--option", "North",
                  "--option", "South", "--json"))
    _json(_invoke(path, "case", "create", "Ken", "--classification", "Participant",
                  "--set", "Region=North", "--json"))
    _json(_invoke(path, "case", "create", "Ken old", "--classification",
                  "Participant", "--set", "Region=North", "--json"))
    _json(_invoke(path, "case", "link", "Ken", src, "--kind", "whole"))
    _json(_invoke(path, "case", "link", "Ken old", src2, "--kind", "whole"))

    dry = _json(_invoke(path, "case", "merge", "Ken", "Ken old",
                        "--dry-run", "--json"))
    assert dry["dry_run"] is True
    assert dry["sources"][0]["links_to_move"] == 1
    assert _invoke(path, "case", "show", "Ken old", "--json").exit_code == 0

    # Destructive merge requires --yes; without it the preview is returned.
    no_yes = _invoke(path, "case", "merge", "Ken", "Ken old", "--json")
    assert no_yes.exit_code == 1
    payload = json.loads(no_yes.output)
    assert payload["requires_yes"] is True
    assert payload["error_code"] == "confirmation_required"
    assert _invoke(path, "case", "show", "Ken old", "--json").exit_code == 0

    merged = _json(_invoke(path, "case", "merge", "Ken", "Ken old", "--yes", "--json"))
    assert merged["merged"] == 1 and merged["id"] == merged["target_id"]
    assert merged["links_moved"] == 1
    ken = _json(_invoke(path, "case", "show", "Ken", "--json"))
    assert set(ken["links"]["effective_sources"]) == {src, src2}
    assert any(v["attribute"] == "Region" and v["value"] == "North"
               for v in ken["values"])
    assert _invoke(path, "case", "show", "Ken old", "--json").exit_code == 1
    # The merge is one undoable command: undo restores the source case/link.
    undo = _invoke(path, "undo")
    assert undo.exit_code == 0, undo.output
    assert _invoke(path, "case", "show", "Ken old", "--json").exit_code == 0
    ken_undone = _json(_invoke(path, "case", "show", "Ken", "--json"))
    assert ken_undone["links"]["effective_sources"] == [src]
    redo = _invoke(path, "redo")
    assert redo.exit_code == 0, redo.output
    assert _invoke(path, "case", "show", "Ken old", "--json").exit_code == 1
    ken_merged = _json(_invoke(path, "case", "show", "Ken", "--json"))
    assert set(ken_merged["links"]["effective_sources"]) == {src, src2}

    # Failed split (unknown source) is atomic: nothing changes.
    bad_split = _invoke(path, "case", "split", "Ken", "--name", "Broken",
                        "--source", src2, "--source", "NoSuchSource", "--json")
    assert bad_split.exit_code == 1
    assert _invoke(path, "case", "show", "Broken", "--json").exit_code == 1
    ken_after_bad = _json(_invoke(path, "case", "show", "Ken", "--json"))
    assert set(ken_after_bad["links"]["effective_sources"]) == {src, src2}

    # Split: copy Region and move src2 link to a new case.
    split = _json(_invoke(path, "case", "split", "Ken", "--name", "Ken follow-up",
                          "--copy-attribute", "Region", "--source", src2,
                          "--json"))
    new_id = split["id"]
    assert split["links_moved"] == 1
    new_case = _json(_invoke(path, "case", "show", new_id, "--json"))
    assert new_case["name"] == "Ken follow-up"
    assert any(v["attribute"] == "Region" and v["value"] == "North"
               for v in new_case["values"])
    assert new_case["links"]["effective_sources"] == [src2]
    ken2 = _json(_invoke(path, "case", "show", "Ken", "--json"))
    assert ken2["links"]["effective_sources"] == [src]

    # links sub-app: list + backfill dry-run.
    links = _json(_invoke(path, "case", "links", "list", "Ken", "--json"))
    assert links["explicit_count"] == 1
    bf = _json(_invoke(path, "case", "links", "backfill", "--dry-run", "--json"))
    assert isinstance(bf, dict)

    # One undo of the split removes the new case and restores Ken's link.
    undo_split = _invoke(path, "undo")
    assert undo_split.exit_code == 0, undo_split.output
    assert _invoke(path, "case", "show", new_id, "--json").exit_code == 1
    ken_restored = _json(_invoke(path, "case", "show", "Ken", "--json"))
    assert set(ken_restored["links"]["effective_sources"]) == {src, src2}

    p = Project.open(path, readonly=True)
    try:
        from qualix.services import audit as audit_svc
        assert audit_svc.verify_chain(p)["ok"]
    finally:
        p.close()


def test_cli_help_groups_and_examples(tmp_path):
    for group, expected in (
        ("case", ("list", "show", "create", "update", "delete", "code",
                  "merge", "split", "links")),
        ("classification", ("list", "show", "create", "attr-add", "attr-set",
                            "attr-delete", "attr-option-add",
                            "attr-option-remove", "sheet-export",
                            "sheet-import")),
    ):
        res = runner.invoke(app, [group, "--help"])
        assert res.exit_code == 0, res.output
        for name in expected:
            assert name in res.output, f"{name} missing from {group} --help"
    for cmd in ("compare", "crosstab"):
        res = runner.invoke(app, [cmd, "--help"])
        assert res.exit_code == 0, res.output
    res = runner.invoke(app, ["case", "create", "--help"])
    assert res.exit_code == 0 and "Example" in res.output
    res = runner.invoke(app, ["classification", "attr-add", "--help"])
    assert res.exit_code == 0 and "Example" in res.output


def test_case_set_invalid_replacement_preserves_values(tmp_path):
    path, _src, _src2, _code = _init(tmp_path)
    _json(_invoke(path, "classification", "create", "P", "--json"))
    _json(_invoke(path, "classification", "attr-add", "P", "Region",
                  "--type", "single_select", "--option", "A",
                  "--option", "B", "--json"))
    _json(_invoke(path, "classification", "attr-add", "P", "Topics",
                  "--type", "multi_select", "--option", "A",
                  "--option", "B", "--option", "C", "--json"))
    _json(_invoke(path, "case", "create", "Ken", "--classification", "P",
                  "--set", "Region=A", "--set", "Topics=A|B", "--json"))
    bad = _invoke(path, "case", "set", "Ken", "Region", "Bad", "--json")
    assert bad.exit_code == 1
    err = json.loads(bad.output)
    assert "error_code" in err and err["error_code"] == "invalid_value"
    bad_multi = _invoke(path, "case", "set", "Ken", "Topics", "A|Nope",
                        "--json")
    assert bad_multi.exit_code == 1
    show = _json(_invoke(path, "case", "show", "Ken", "--json"))
    vals = {}
    for v in show["values"]:
        vals.setdefault(v["attribute"], []).append(v["value"])
    assert vals["Region"] == ["A"]
    assert sorted(vals["Topics"]) == ["A", "B"]


def test_case_create_atomic_and_single_undo(tmp_path):
    path, _src, _src2, _code = _init(tmp_path)
    _json(_invoke(path, "classification", "create", "P", "--json"))
    _json(_invoke(path, "classification", "attr-add", "P", "Region",
                  "--type", "single_select", "--option", "A", "--json"))
    bad = _invoke(path, "case", "create", "Z", "--classification", "Unknown",
                  "--json")
    assert bad.exit_code == 1
    assert _invoke(path, "case", "show", "Z", "--json").exit_code == 1
    # Invalid --set rolls the whole creation back too.
    bad2 = _invoke(path, "case", "create", "Z", "--classification", "P",
                   "--set", "Region=Bad", "--json")
    assert bad2.exit_code == 1
    assert _invoke(path, "case", "show", "Z", "--json").exit_code == 1
    assert _json(_invoke(path, "case", "list", "--json"))["total"] == 0

    ok = _json(_invoke(path, "case", "create", "Q1", "--classification", "P",
                       "--set", "Region=A", "--json"))
    assert ok["id"] and ok["values"]
    undo = _invoke(path, "undo")
    assert undo.exit_code == 0, undo.output
    assert _invoke(path, "case", "show", "Q1", "--json").exit_code == 1
    redo = _invoke(path, "redo")
    assert redo.exit_code == 0, redo.output
    restored = _json(_invoke(path, "case", "show", "Q1", "--json"))
    assert any(v["attribute"] == "Region" and v["value"] == "A"
               for v in restored["values"])


def test_merge_guards_framework_and_preview_parity(tmp_path):
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, framework, items, sources

    path = tmp_path / "merge-guards.qlx"
    p = P.create(path, "Merge guards")
    try:
        cls = cases_svc.create_classification(p, "P")
        region = cases_svc.create_attribute(p, cls["id"], "Region",
                                            data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, region["id"], opt)
        topics = cases_svc.create_attribute(p, cls["id"], "Topics",
                                            data_type="multi_select")
        for opt in ("X", "Y"):
            cases_svc.add_attribute_option(p, topics["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        pat = cases_svc.create_case(p, "Pat")
        cases_svc.set_value(p, region["id"], ken["id"], "A")
        cases_svc.set_value(p, region["id"], pat["id"], "B")
        cases_svc.set_value(p, topics["id"], ken["id"], "X", ordinal=0)
        cases_svc.set_value(p, topics["id"], pat["id"], "X", ordinal=0)
        cases_svc.set_value(p, topics["id"], pat["id"], "Y", ordinal=1)
        nested = sources.add_text(p, "Interview", "important",
                                  parent_id=pat["id"])
        code = coding.create_code(p, "Mood")
        fw = framework.create(p, "FW", row_ids=[pat["id"], ken["id"]],
                              column_ids=[code["id"]])
        framework.set_summary(p, fw["item_id"], pat["id"], code["id"],
                              "pat-note")
    finally:
        p.close()

    # P0-1: nested descendant items are reported and block the merge.
    dry = _json(_invoke(path, "case", "merge", "Ken", "Pat", "--dry-run", "--json"))
    assert dry["sources"][0]["descendant_items"] == 1
    assert dry["sources"][0]["descendant_item_names"] == ["Interview"]
    assert dry["blockers"]
    blk = _invoke(path, "case", "merge", "Ken", "Pat", "--yes", "--json")
    assert blk.exit_code == 1
    assert "blocked" in json.loads(blk.output)["error"]
    p = P.open(path, readonly=True)
    try:
        assert p.query_one("SELECT 1 FROM items WHERE id = ?", (nested["item_id"],))
    finally:
        p.close()

    # Drop the nested document, then exercise preview parity (P1-7).
    p = P.open(path)
    try:
        items.delete(p, nested["item_id"])
    finally:
        p.close()
    prev = _json(_invoke(path, "case", "merge", "Ken", "Pat", "--dry-run", "--json"))
    src_plan = prev["sources"][0]
    # Single-select: Ken already has Region -> Pat's value conflicts, not copied.
    # Multi-select: X duplicate conflicts, Y copies.
    assert src_plan["value_conflicts"] == 2
    assert src_plan["values_to_copy"] == 1

    no_yes = _invoke(path, "case", "merge", "Ken", "Pat", "--json")
    assert no_yes.exit_code == 1
    assert json.loads(no_yes.output)["requires_yes"] is True

    merged = _json(_invoke(path, "case", "merge", "Ken", "Pat", "--yes", "--json"))
    assert merged["values_copied"] == src_plan["values_to_copy"] == 1
    # P1-6: framework row deduped to Ken and Pat's summary moved to Ken's row.
    p = P.open(path, readonly=True)
    try:
        cfg = json.loads(p.query_one(
            "SELECT config FROM framework_matrices WHERE item_id = ?",
            (fw["item_id"],))["config"])
        assert cfg["rows"] == [ken["id"]]
        summaries = [dict(r) for r in p.query(
            "SELECT row_item_id, summary FROM framework_summaries")]
        assert summaries == [{"row_item_id": ken["id"], "summary": "pat-note"}]
    finally:
        p.close()
    show = _json(_invoke(path, "case", "show", "Ken", "--json"))
    tvals = sorted(v["value"] for v in show["values"] if v["attribute"] == "Topics")
    assert tvals == ["X", "Y"]

    # Undo restores Pat, its summary and the two-row matrix configuration.
    assert _invoke(path, "undo").exit_code == 0
    p = P.open(path, readonly=True)
    try:
        assert p.query_one("SELECT 1 FROM items WHERE id = ?", (pat["id"],))
        cfg = json.loads(p.query_one(
            "SELECT config FROM framework_matrices WHERE item_id = ?",
            (fw["item_id"],))["config"])
        assert cfg["rows"] == [pat["id"], ken["id"]]
        summaries = [dict(r) for r in p.query(
            "SELECT row_item_id, summary FROM framework_summaries")]
        assert summaries == [{"row_item_id": pat["id"], "summary": "pat-note"}]
    finally:
        p.close()

    # Combined summaries when both rows already have text (P1-6).
    p = P.open(path)
    try:
        framework.set_summary(p, fw["item_id"], ken["id"], code["id"],
                              "ken-note")
    finally:
        p.close()
    merged2 = _json(_invoke(path, "case", "merge", "Ken", "Pat", "--yes",
                            "--framework-policy", "append", "--json"))
    assert merged2["framework"]["summaries_combined"] == 1
    p = P.open(path, readonly=True)
    try:
        summaries = [dict(r) for r in p.query(
            "SELECT row_item_id, summary FROM framework_summaries")]
        assert len(summaries) == 1
        assert summaries[0]["row_item_id"] == ken["id"]
        text = summaries[0]["summary"]
        assert "ken-note" in text and "pat-note" in text
        assert "Merged from" in text
        cfg = json.loads(p.query_one(
            "SELECT config FROM framework_matrices WHERE item_id = ?",
            (fw["item_id"],))["config"])
        assert cfg["rows"] == [ken["id"]]
    finally:
        p.close()


def test_option_retire_clear_atomic_and_append_ordinals(tmp_path):
    path, _src, _src2, _code = _init(tmp_path)
    _json(_invoke(path, "classification", "create", "P", "--json"))
    _json(_invoke(path, "classification", "attr-add", "P", "Topics",
                  "--type", "multi_select", "--option", "A",
                  "--option", "B", "--option", "C", "--json"))
    _json(_invoke(path, "classification", "attr-add", "P", "Region",
                  "--type", "single_select", "--option", "A",
                  "--option", "B", "--json"))
    _json(_invoke(path, "case", "create", "Ken", "--classification", "P",
                  "--set", "Topics=A|B", "--json"))
    _json(_invoke(path, "case", "create", "Ann", "--classification", "P",
                  "--set", "Topics=A|B", "--json"))

    # P1-8: clearing A leaves B at ordinal 1; --add C must append, not replace.
    cleared = _json(_invoke(path, "classification", "attr-option-remove", "P",
                            "Topics", "A", "--on-in-use", "clear", "--json"))
    assert cleared["outcome"] == "cleared"
    show = _json(_invoke(path, "case", "show", "Ken", "--json"))
    assert [v["value"] for v in show["values"]
            if v["attribute"] == "Topics"] == ["B"]
    _json(_invoke(path, "case", "set", "Ken", "Topics", "C", "--add", "--json"))
    show = _json(_invoke(path, "case", "show", "Ken", "--json"))
    assert sorted(v["value"] for v in show["values"]
                  if v["attribute"] == "Topics") == ["B", "C"]

    # P1-8: one undo of the option removal restores both option and value.
    _json(_invoke(path, "classification", "attr-option-remove", "P", "Topics",
                  "B", "--on-in-use", "clear", "--json"))
    assert _invoke(path, "undo").exit_code == 0
    cls_show = _json(_invoke(path, "classification", "show", "P", "--json"))
    topics_attr = next(a for a in cls_show["attributes"] if a["name"] == "Topics")
    labels = {o["label"]: o["active"] for o in topics_attr["options"]}
    assert labels.get("B") == 1
    ann = _json(_invoke(path, "case", "show", "Ann", "--json"))
    # B was removed and restored together with its stored value in one undo.
    assert sorted(v["value"] for v in ann["values"]
                  if v["attribute"] == "Topics") == ["B"]

    # P1-9: retired options cannot be assigned.
    _json(_invoke(path, "case", "set", "Ken", "Region", "A", "--json"))
    _json(_invoke(path, "classification", "attr-option-remove", "P", "Region",
                  "A", "--on-in-use", "retire", "--json"))
    retired = _invoke(path, "case", "set", "Ken", "Region", "A", "--json")
    assert retired.exit_code == 1
    assert "retired" in json.loads(retired.output)["error"]
    retired_create = _invoke(path, "case", "create", "New", "--classification",
                             "P", "--set", "Region=A", "--json")
    assert retired_create.exit_code == 1
    assert _invoke(path, "case", "show", "New", "--json").exit_code == 1


def test_case_code_requires_attachment_and_range_contract(tmp_path):
    path, src, src2, code = _init(tmp_path)
    _json(_invoke(path, "classification", "create", "P", "--json"))
    _json(_invoke(path, "classification", "attr-add", "P", "Region",
                  "--type", "single_select", "--option", "A",
                  "--option", "B", "--json"))
    _json(_invoke(path, "case", "create", "Ken", "--classification", "P",
                  "--set", "Region=A", "--json"))
    _json(_invoke(path, "case", "create", "Tom", "--classification", "P",
                  "--set", "Region=B", "--json"))
    _json(_invoke(path, "case", "link", "Tom", src, "--kind", "whole", "--json"))

    # P1-10: coding Ken on Tom's source must fail.
    bad = _invoke(path, "case", "code", "Ken", code, "--source", src,
                  "--whole", "--json")
    assert bad.exit_code == 1
    assert "not linked" in json.loads(bad.output)["error"]
    # Linking Ken to the source makes it allowed and counted for both.
    _json(_invoke(path, "case", "link", "Ken", src, "--kind", "whole", "--json"))
    ok = _json(_invoke(path, "case", "code", "Ken", code, "--source", src,
                       "--whole", "--json"))
    assert ok["case_id"] == _json(_invoke(path, "case", "show", "Ken",
                                          "--json"))["id"]

    # P1-14: --range START:END (exclusive end) for case link and --json.
    linked = _json(_invoke(path, "case", "link", "Ken", src2, "--kind", "span",
                           "--range", "3:6", "--json"))
    assert linked["links"][0]["start_x"] == 3
    assert linked["links"][0]["length_x"] == 3
    bad_range = _invoke(path, "case", "link", "Ken", src2, "--kind", "span",
                        "--range", "6:3", "--json")
    assert bad_range.exit_code == 1
    assert "error_code" in json.loads(bad_range.output)


def test_span_aware_case_metrics_and_saved_rerun(tmp_path):
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, matrices, sources

    path = tmp_path / "metrics.qlx"
    p = P.create(path, "Metrics")
    try:
        cls = cases_svc.create_classification(p, "P")
        group = cases_svc.create_attribute(p, cls["id"], "Group",
                                           data_type="single_select")
        for opt in ("East", "West"):
            cases_svc.add_attribute_option(p, group["id"], opt)
        east = cases_svc.create_case(p, "East")
        west = cases_svc.create_case(p, "West")
        cases_svc.set_value(p, group["id"], east["id"], "East")
        cases_svc.set_value(p, group["id"], west["id"], "West")
        src = sources.add_text(p, "Shared", "0123456789")
        cases_svc.link_sources(p, east["id"], [src["item_id"]],
                               link_kind="span", spans=[{"start_x": 0, "length_x": 5}])
        cases_svc.link_sources(p, west["id"], [src["item_id"]],
                               link_kind="span", spans=[{"start_x": 5, "length_x": 5}])
        code = coding.create_code(p, "X")
        coding.assign_reference(p, code["id"], src["item_id"], 0, 5)
    finally:
        p.close()

    refs = _json(_invoke(path, "crosstab", "--code", code["id"],
                         "--by-attribute", "Group", "--metric", "references",
                         "--json"))
    assert refs["cells"] == [[1, 0]]
    cases_ct = _json(_invoke(path, "crosstab", "--code", code["id"],
                             "--by-attribute", "Group", "--metric", "cases",
                             "--save", "Cases by group", "--json"))
    assert cases_ct["cells"] == [[1, 0]]
    # P1-12: saved case-count matrix reruns to the same cells.
    p = P.open(path, readonly=True)
    try:
        rerun = matrices.rerun(p, cases_ct["id"])
        assert rerun["recomputed"]["cells"] == [[1, 0]]
        assert rerun["up_to_date"] is True and rerun["stale"] is False
    finally:
        p.close()

    rows = json.dumps([{"attribute": "Group", "value": "East"}])
    cols = json.dumps([{"attribute": "Group", "value": "East"},
                       {"attribute": "Group", "value": "West"}])
    unscoped = _json(_invoke(path, "compare", "--rows-json", rows,
                             "--columns-json", cols, "--metric", "cases",
                             "--save", "East matrix", "--json"))
    assert unscoped["cells"] == [[1, 0]]
    scoped = _json(_invoke(path, "compare", "--rows-json", rows,
                           "--columns-json", cols, "--metric", "cases",
                           "--scope", src["item_id"], "--json"))
    assert scoped["cells"] == [[1, 0]]
    p = P.open(path, readonly=True)
    try:
        rerun = matrices.rerun(p, unscoped["id"])
        assert rerun["recomputed"]["cells"] == [[1, 0]]
        assert rerun["up_to_date"] is True
    finally:
        p.close()


def test_sheet_export_protection_and_import_atomicity(tmp_path):
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc

    path = tmp_path / "study.csv"
    p = P.create(path, "Sheet safety")
    try:
        cls = cases_svc.create_classification(p, "P")
        region = cases_svc.create_attribute(p, cls["id"], "Region",
                                            data_type="single_select")
        cases_svc.add_attribute_option(p, region["id"], "North")
        topics = cases_svc.create_attribute(p, cls["id"], "Topics",
                                            data_type="multi_select")
        for opt in ("X", "Y"):
            cases_svc.add_attribute_option(p, topics["id"], opt)
    finally:
        p.close()

    # P0-2: never overwrite the project database (or Windows case aliases).
    same = _invoke(path, "classification", "sheet-export", "P", str(path), "--json")
    assert same.exit_code == 1
    assert "refusing" in json.loads(same.output)["error"]
    alias = _invoke(path, "classification", "sheet-export", "P",
                    str(tmp_path / "STUDY.CSV"), "--json")
    assert alias.exit_code == 1
    assert "refusing" in json.loads(alias.output)["error"]
    p = P.open(path, readonly=True)
    try:
        assert p.query_one("SELECT 1 FROM items LIMIT 1") is not None
    finally:
        p.close()
    bad_ext = _invoke(path, "classification", "sheet-export", "P",
                      str(tmp_path / "out.txt"), "--json")
    assert bad_ext.exit_code == 1
    mismatch = _invoke(path, "classification", "sheet-export", "P",
                       str(tmp_path / "out.csv"), "--format", "xlsx", "--json")
    assert mismatch.exit_code == 1
    good_csv = tmp_path / "out.csv"
    _json(_invoke(path, "classification", "sheet-export", "P", str(good_csv),
                  "--json"))
    assert good_csv.is_file()

    # P1-13: typed preview validates and failed apply rolls back the attribute.
    bad_typed = tmp_path / "typed-bad.csv"
    bad_typed.write_text("name,Score\nA,bad\n", encoding="utf-8-sig")
    prev = _json(_invoke(path, "classification", "sheet-import", "P",
                         str(bad_typed), "--types", '{"Score": "number"}',
                         "--dry-run", "--json"))
    assert prev["preview"]["can_apply"] is False
    assert prev["preview"]["errors"]
    failed = _invoke(path, "classification", "sheet-import", "P",
                     str(bad_typed), "--types", '{"Score": "number"}', "--json")
    assert failed.exit_code == 1
    show = _json(_invoke(path, "classification", "show", "P", "--json"))
    assert all(a["name"] != "Score" for a in show["attributes"])

    good_typed = tmp_path / "typed-good.csv"
    good_typed.write_text("name,Score\nB,7.5\n", encoding="utf-8-sig")
    applied = _json(_invoke(path, "classification", "sheet-import", "P",
                            str(good_typed), "--types", '{"Score": "number"}',
                            "--json"))
    assert applied["applied"] is True
    show = _json(_invoke(path, "classification", "show", "P", "--json"))
    assert any(a["name"] == "Score" and a["data_type"] == "number"
               for a in show["attributes"])
    b_case = _json(_invoke(path, "case", "show", "B", "--json"))
    assert float(next(v["value"] for v in b_case["values"]
                      if v["attribute"] == "Score")) == 7.5

    # P1-13: --separator "|" splits multi-select cells into real options.
    multi_csv = tmp_path / "multi.csv"
    multi_csv.write_text("name,Topics\nM,X|Y\n", encoding="utf-8-sig")
    multi = _json(_invoke(path, "classification", "sheet-import", "P",
                          str(multi_csv), "--separator", "|",
                          "--on-unknown-option", "reject", "--json"))
    assert multi["applied"] is True
    m_case = _json(_invoke(path, "case", "show", "M", "--json"))
    assert sorted(v["value"] for v in m_case["values"]
                  if v["attribute"] == "Topics") == ["X", "Y"]
    show = _json(_invoke(path, "classification", "show", "P", "--json"))
    topics_attr = next(a for a in show["attributes"] if a["name"] == "Topics")
    assert sorted(o["label"] for o in topics_attr["options"]) == ["X", "Y"]


def test_json_error_envelopes_and_missing_project(tmp_path):
    missing = tmp_path / "missing.qlx"
    res = runner.invoke(app, ["--project", str(missing), "case", "list",
                              "--json"])
    assert res.exit_code == 1
    err = json.loads(res.output)
    assert "error" in err and err.get("error_code")
    assert err["error_code"] == "not_found"

    path, _src, _src2, _code = _init(tmp_path)
    _json(_invoke(path, "classification", "create", "P", "--json"))
    _json(_invoke(path, "classification", "attr-add", "P", "Region",
                  "--type", "single_select", "--option", "A", "--json"))
    _json(_invoke(path, "case", "create", "Ken", "--classification", "P",
                  "--set", "Region=A", "--json"))
    err_res = _invoke(path, "case", "set", "Ken", "Region", "Bad", "--json")
    assert err_res.exit_code == 1
    env = json.loads(err_res.output)
    assert env["error_code"] == "invalid_value"
    assert env["error_type"] == "ValueError"
    conflict = _invoke(path, "classification", "attr-option-add", "P",
                       "Region", "A", "--json")
    assert conflict.exit_code == 1
    assert json.loads(conflict.output)["error_code"] == "conflict"


def _add_framework_link(p, link_id, row_id, col_id, source_id, *,
                        summary_start, summary_length, quote):
    p.execute(
        """INSERT INTO framework_summary_links
           (id, row_item_id, col_item_id, coding_reference_id, source_id,
            region_id, start_x, length_x, summary_start, summary_length,
            summary_quote, anchor_quote, note, created_at, created_by)
           VALUES (?,?,?,NULL,?,NULL,0,5,?,?,?,'', '', '2026-01-01T00:00:00Z', NULL)""",
        (link_id, row_id, col_id, source_id, summary_start,
         summary_length, quote))


def test_framework_merge_blocks_overflow_and_preserves_summary_links(tmp_path):
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, framework, sources

    # --- P1-1: overflow is a blocker, never silent truncation ---
    path = tmp_path / "fw-overflow.qlx"
    p = P.create(path, "Overflow")
    try:
        cls = cases_svc.create_classification(p, "P")
        region = cases_svc.create_attribute(p, cls["id"], "G",
                                            data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, region["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        code = coding.create_code(p, "Q")
        fw = framework.create(p, "FW", row_ids=[ken["id"], tom["id"]],
                              column_ids=[code["id"]])
        framework.set_summary(p, fw["item_id"], ken["id"], code["id"], "K" * 8000)
        framework.set_summary(p, fw["item_id"], tom["id"], code["id"],
                              "Tom evidence")
    finally:
        p.close()
    dry = _json(_invoke(path, "case", "merge", "Ken", "Tom", "--dry-run", "--json"))
    assert any("framework_summary_too_long" in b and "Tom" in b
               for b in dry["blockers"])
    blocked = _invoke(path, "case", "merge", "Ken", "Tom", "--yes", "--json")
    assert blocked.exit_code == 1
    assert "framework_summary_too_long" in json.loads(blocked.output)["error"]
    p = P.open(path, readonly=True)
    try:
        assert p.query_one("SELECT 1 FROM items WHERE id = ?", (tom["id"],))
        assert "Tom evidence" in p.query_one(
            "SELECT summary FROM framework_summaries WHERE row_item_id = ?",
            (tom["id"],))["summary"]
    finally:
        p.close()

    # --- P1-2a: moving a summary into an empty target cell keeps its link ---
    path2 = tmp_path / "fw-move.qlx"
    p = P.create(path2, "Move")
    try:
        cls = cases_svc.create_classification(p, "P")
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        code = coding.create_code(p, "Q")
        fw = framework.create(p, "FW", row_ids=[ken["id"], tom["id"]],
                              column_ids=[code["id"]])
        src = sources.add_text(p, "Doc", "Tom evidence text")
        framework.set_summary(p, fw["item_id"], tom["id"], code["id"],
                              "Tom evidence")
        _add_framework_link(p, "lnk-move", tom["id"], code["id"],
                            src["item_id"], summary_start=0, summary_length=3,
                            quote="Tom")
        p.commit()
        ids = (ken["id"], tom["id"], code["id"], fw["item_id"])
    finally:
        p.close()
    moved = _json(_invoke(path2, "case", "merge", "Ken", "Tom", "--yes", "--json"))
    assert moved["framework"]["summaries_moved"] == 1
    p = P.open(path2, readonly=True)
    try:
        link = dict(p.query_one("SELECT * FROM framework_summary_links"))
        assert link["row_item_id"] == ids[0]
        assert link["summary_quote"] == "Tom"
        summary = p.query_one(
            "SELECT summary FROM framework_summaries WHERE row_item_id = ?",
            (ids[0],))["summary"]
        assert summary[link["summary_start"]:
                       link["summary_start"] + link["summary_length"]] == "Tom"
    finally:
        p.close()
    assert _invoke(path2, "undo").exit_code == 0
    p = P.open(path2, readonly=True)
    try:
        link = dict(p.query_one("SELECT * FROM framework_summary_links"))
        assert link["row_item_id"] == ids[1]
        assert p.query_one("SELECT 1 FROM framework_summaries WHERE row_item_id = ?",
                           (ids[1],))
    finally:
        p.close()

    # --- P1-2b: appended block shifts link offsets so quotes still match ---
    path3 = tmp_path / "fw-combine.qlx"
    p = P.create(path3, "Combine")
    try:
        cls = cases_svc.create_classification(p, "P")
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        code = coding.create_code(p, "Q")
        fw = framework.create(p, "FW", row_ids=[ken["id"], tom["id"]],
                              column_ids=[code["id"]])
        src = sources.add_text(p, "Doc", "Tom evidence text")
        framework.set_summary(p, fw["item_id"], ken["id"], code["id"], "Ken text")
        framework.set_summary(p, fw["item_id"], tom["id"], code["id"],
                              "Tom evidence")
        _add_framework_link(p, "lnk-ok", tom["id"], code["id"],
                            src["item_id"], summary_start=0, summary_length=3,
                            quote="Tom")
        _add_framework_link(p, "lnk-bad", tom["id"], code["id"],
                            src["item_id"], summary_start=4, summary_length=8,
                            quote="WRONGQUOTE")
        p.commit()
        ken_id, tom_id, code_id = ken["id"], tom["id"], code["id"]
    finally:
        p.close()
    combined = _json(_invoke(path3, "case", "merge", "Ken", "Tom", "--yes",
                             "--json"))
    assert combined["framework"]["summaries_combined"] == 1
    assert combined["framework"]["links_shifted"] == 1
    assert combined["framework"]["links_dropped"] == 1
    p = P.open(path3, readonly=True)
    try:
        summary = p.query_one(
            "SELECT summary FROM framework_summaries WHERE row_item_id = ?",
            (ken_id,))["summary"]
        assert "Ken text" in summary and "Tom evidence" in summary
        assert "Merged from" in summary
        links = [dict(r) for r in p.query("SELECT * FROM framework_summary_links")]
        assert len(links) == 1 and links[0]["id"] == "lnk-ok"
        link = links[0]
        assert link["row_item_id"] == ken_id
        assert link["summary_start"] > 0
        assert summary[link["summary_start"]:
                       link["summary_start"] + link["summary_length"]] == "Tom"
    finally:
        p.close()


def test_merge_and_split_legacy_relationship_attachments(tmp_path):
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, relations, sources

    def seed(path):
        p = P.create(path, "Relations")
        try:
            cls = cases_svc.create_classification(p, "P")
            region = cases_svc.create_attribute(p, cls["id"], "G",
                                                data_type="single_select")
            for opt in ("A", "B"):
                cases_svc.add_attribute_option(p, region["id"], opt)
            ken = cases_svc.create_case(p, "Ken")
            tom = cases_svc.create_case(p, "Tom")
            cases_svc.set_value(p, region["id"], ken["id"], "A")
            cases_svc.set_value(p, region["id"], tom["id"], "B")
            src = sources.add_text(p, "S", "hello world")
            relations.create_relationship(p, tom["id"], src["item_id"])
            return ken["id"], tom["id"], src["item_id"]
        finally:
            p.close()

    # P1-3: merge materializes the relationship as a whole link on the target.
    path = tmp_path / "merge-rel.qlx"
    ken_id, tom_id, src_id = seed(path)
    dry = _json(_invoke(path, "case", "merge", "Ken", "Tom", "--dry-run", "--json"))
    assert dry["sources"][0]["legacy_links_to_move"] == 1
    assert dry["sources"][0]["links_to_move"] == 1
    merged = _json(_invoke(path, "case", "merge", "Ken", "Tom", "--yes", "--json"))
    assert merged["links_moved"] == 1
    ken_show = _json(_invoke(path, "case", "show", "Ken", "--json"))
    assert ken_show["links"]["effective_sources"] == [src_id]
    assert _invoke(path, "undo").exit_code == 0
    tom_show = _json(_invoke(path, "case", "show", "Tom", "--json"))
    assert tom_show["links"]["effective_sources"] == [src_id]
    ken_after = _json(_invoke(path, "case", "show", "Ken", "--json"))
    assert ken_after["links"]["effective_sources"] == []

    # P1-4: split moves the legacy attachment so the original case loses it.
    path2 = tmp_path / "split-rel.qlx"
    _ken2, tom2, src2 = seed(path2)
    split = _json(_invoke(path2, "case", "split", "Tom", "--name", "New",
                          "--source", src2, "--json"))
    assert split["links_moved"] == 1
    new_show = _json(_invoke(path2, "case", "show", split["id"], "--json"))
    assert new_show["links"]["effective_sources"] == [src2]
    tom_show = _json(_invoke(path2, "case", "show", "Tom", "--json"))
    assert tom_show["links"]["effective_sources"] == []
    assert _invoke(path2, "undo").exit_code == 0
    tom_restored = _json(_invoke(path2, "case", "show", "Tom", "--json"))
    assert tom_restored["links"]["effective_sources"] == [src2]
    assert _invoke(path2, "case", "show", split["id"], "--json").exit_code == 1


def test_case_code_validates_passage_and_row_attachments(tmp_path):
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, sources

    # P1-5: span attachments are exclusive; coding must overlap Ken's range.
    path = tmp_path / "spans.qlx"
    p = P.create(path, "Spans")
    try:
        cls = cases_svc.create_classification(p, "P")
        group = cases_svc.create_attribute(p, cls["id"], "G",
                                           data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, group["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, group["id"], ken["id"], "A")
        cases_svc.set_value(p, group["id"], tom["id"], "B")
        src = sources.add_text(p, "S", "0123456789")
        code = coding.create_code(p, "Q")
        cases_svc.link_sources(p, ken["id"], [src["item_id"]],
                               link_kind="span", spans=[{"start_x": 0, "length_x": 5}])
        cases_svc.link_sources(p, tom["id"], [src["item_id"]],
                               link_kind="span", spans=[{"start_x": 5, "length_x": 5}])
        ids = (src["item_id"], code["id"], group["id"])
    finally:
        p.close()
    bad = _invoke(path, "case", "code", "Ken", ids[1], "--source", ids[0],
                  "--range", "5:10", "--json")
    assert bad.exit_code == 1
    assert "not attached" in json.loads(bad.output)["error"]
    ok = _json(_invoke(path, "case", "code", "Ken", ids[1], "--source", ids[0],
                       "--range", "0:5", "--json"))
    assert ok["reference"]["start_x"] == 0 and ok["reference"]["length_x"] == 5

    # P1-6: row attachments only count references on their rows.
    path2 = tmp_path / "rows-metric.qlx"
    p = P.create(path2, "Rows")
    try:
        cls = cases_svc.create_classification(p, "P")
        group = cases_svc.create_attribute(p, cls["id"], "G",
                                           data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, group["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, group["id"], ken["id"], "A")
        cases_svc.set_value(p, group["id"], tom["id"], "B")
        src = sources.add_text(p, "Survey", "alpha beta")
        p.execute("UPDATE sources SET metadata = ? WHERE item_id = ?",
                  ('{"row_count": 2}', src["item_id"]))
        p.commit()
        code = coding.create_code(p, "Q")
        cases_svc.link_sources(p, ken["id"], [src["item_id"]],
                               link_kind="row", rows=[{"start_y": 0, "length_y": 1}])
        cases_svc.link_sources(p, tom["id"], [src["item_id"]],
                               link_kind="row", rows=[{"start_y": 1, "length_y": 1}])
        ids = (src["item_id"], code["id"])
    finally:
        p.close()
    wrong_row = _invoke(path2, "case", "code", "Ken", ids[1], "--source", ids[0],
                        "--row", "1", "--json")
    assert wrong_row.exit_code == 1
    assert "not attached" in json.loads(wrong_row.output)["error"]
    right_row = _json(_invoke(path2, "case", "code", "Ken", ids[1],
                              "--source", ids[0], "--row", "0", "--json"))
    assert right_row["reference"]["start_y"] == 0
    refs = _json(_invoke(path2, "crosstab", "--code", ids[1],
                         "--by-attribute", "G", "--metric", "references",
                         "--json"))
    assert refs["cells"] == [[1, 0]]
    cases_ct = _json(_invoke(path2, "crosstab", "--code", ids[1],
                             "--by-attribute", "G", "--metric", "cases",
                             "--json"))
    assert cases_ct["cells"] == [[1, 0]]


def test_case_set_replacement_is_one_undo(tmp_path):
    path, _src, _src2, _code = _init(tmp_path)
    _json(_invoke(path, "classification", "create", "P", "--json"))
    _json(_invoke(path, "classification", "attr-add", "P", "G",
                  "--type", "single_select", "--option", "A",
                  "--option", "B", "--json"))
    _json(_invoke(path, "classification", "attr-add", "P", "Topics",
                  "--type", "multi_select", "--option", "A",
                  "--option", "B", "--option", "C", "--option", "D", "--json"))
    _json(_invoke(path, "case", "create", "Ken", "--classification", "P",
                  "--set", "G=A", "--set", "Topics=A|B", "--json"))
    _json(_invoke(path, "case", "set", "Ken", "G", "B", "--json"))
    _json(_invoke(path, "case", "set", "Ken", "Topics", "C|D", "--json"))

    def values():
        show = _json(_invoke(path, "case", "show", "Ken", "--json"))
        out = {}
        for v in show["values"]:
            out.setdefault(v["attribute"], []).append(v["value"])
        return out

    assert values()["G"] == ["B"]
    assert sorted(values()["Topics"]) == ["C", "D"]
    # One undo reverts the multi-select replacement to A|B (not empty).
    assert _invoke(path, "undo").exit_code == 0
    assert sorted(values()["Topics"]) == ["A", "B"]
    assert values()["G"] == ["B"]
    # One more undo reverts the single-select replacement back to A.
    assert _invoke(path, "undo").exit_code == 0
    assert values()["G"] == ["A"]
    # Redo restores the replacement.
    assert _invoke(path, "redo").exit_code == 0
    assert values()["G"] == ["B"]


def test_sheet_typed_validation_and_retired_option_preview(tmp_path):
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc

    path = tmp_path / "typed.qlx"
    p = P.create(path, "Typed")
    try:
        cls = cases_svc.create_classification(p, "P")
        region = cases_svc.create_attribute(p, cls["id"], "G",
                                            data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, region["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        cases_svc.set_value(p, region["id"], ken["id"], "A")
    finally:
        p.close()

    # P1-8: invalid date / fractional integer make preview+apply fail atomically.
    bad = tmp_path / "bad-types.csv"
    bad.write_text("name,Born,Age\nAnn,not-a-date,1.5\n", encoding="utf-8-sig")
    types = '{"Born": "date", "Age": "integer"}'
    prev = _json(_invoke(path, "classification", "sheet-import", "P",
                         str(bad), "--types", types, "--dry-run", "--json"))
    assert prev["preview"]["can_apply"] is False
    errors = " ".join(e["error"] for e in prev["preview"]["errors"])
    assert "invalid date" in errors and "invalid integer" in errors
    failed = _invoke(path, "classification", "sheet-import", "P", str(bad),
                     "--types", types, "--json")
    assert failed.exit_code == 1
    show = _json(_invoke(path, "classification", "show", "P", "--json"))
    assert all(a["name"] not in ("Born", "Age") for a in show["attributes"])

    good = tmp_path / "good-types.csv"
    good.write_text("name,Born,Age\nAnn,2024-01-31,7\n", encoding="utf-8-sig")
    applied = _json(_invoke(path, "classification", "sheet-import", "P",
                            str(good), "--types", types, "--json", "--yes"))
    assert applied["applied"] is True
    show = _json(_invoke(path, "classification", "show", "P", "--json"))
    by_name = {a["name"]: a for a in show["attributes"]}
    assert by_name["Born"]["data_type"] == "date"
    ann = _json(_invoke(path, "case", "show", "Ann", "--json"))
    vals = {v["attribute"]: v["value"] for v in ann["values"]}
    assert vals["Born"] == "2024-01-31"
    assert float(vals["Age"]) == 7.0

    # P1-9: retired option is a preview blocker, never a UNIQUE crash.
    _json(_invoke(path, "classification", "attr-option-remove", "P", "G", "A",
                  "--on-in-use", "retire", "--json"))
    retired_csv = tmp_path / "retired.csv"
    retired_csv.write_text("name,G\nBea,A\n", encoding="utf-8-sig")
    prev = _json(_invoke(path, "classification", "sheet-import", "P",
                         str(retired_csv), "--on-unknown-option", "create",
                         "--dry-run", "--json"))
    assert prev["preview"]["can_apply"] is False
    assert prev["preview"]["new_options"] == 0
    assert any("option A is retired" in e["error"]
               for e in prev["preview"]["errors"])
    failed = _invoke(path, "classification", "sheet-import", "P",
                     str(retired_csv), "--on-unknown-option", "create",
                     "--json")
    assert failed.exit_code == 1
    assert "retired" in json.loads(failed.output)["error"]


def _seed_group_cases(path, *, same_value=False):
    """Create P/G(A,B)/Ken(A)/Tom(B) plus a 10-char source and code Q."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, sources

    p = P.create(path, "Group")
    try:
        cls = cases_svc.create_classification(p, "P")
        group = cases_svc.create_attribute(p, cls["id"], "G",
                                           data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, group["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.assign(p, cls["id"], ken["id"])
        cases_svc.assign(p, cls["id"], tom["id"])
        cases_svc.set_value(p, group["id"], ken["id"], "A")
        cases_svc.set_value(p, group["id"], tom["id"],
                            "A" if same_value else "B")
        src = sources.add_text(p, "S", "0123456789")
        code = coding.create_code(p, "Q")
        return (ken["id"], tom["id"], src["item_id"], code["id"],
                group["id"], cls["id"])
    finally:
        p.close()


def test_split_preserves_consent_and_ignored_legacy_consented_export(tmp_path):
    """Round-C P0-1: split consent copy + ignored legacy relation export."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, privacy, relations, sources

    path = tmp_path / "consent-split.qlx"
    p = P.create(path, "Consent split")
    try:
        cls = cases_svc.create_classification(p, "P")
        diag = cases_svc.create_attribute(p, cls["id"], "Diagnosis",
                                          data_type="text")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.assign(p, cls["id"], tom["id"])
        cases_svc.set_value(p, diag["id"], tom["id"], "confidential")
        src = sources.add_text(p, "S", "0123456789")
        cases_svc.link_sources(p, tom["id"], [src["item_id"]],
                               link_kind="whole")
        # Source S has a sharing consent belonging to another participant.
        privacy.create_consent(p, participant_code="SH1",
                               purposes=["sharing"],
                               source_ids=[src["item_id"]])
        # Tom's own consent is ai_processing-only.
        ai = privacy.create_consent(p, participant_code="TAI",
                                    purposes=["ai_processing"])
        privacy.link_cases(p, ai["id"], [tom["id"]])
        tom_id, src_id = tom["id"], src["item_id"]
    finally:
        p.close()

    before = tmp_path / "before.csv"
    _json(_invoke(path, "classification", "sheet-export", "P", str(before),
                  "--redaction", "consented", "--json"))
    text_before = before.read_text(encoding="utf-8-sig")
    assert len(text_before.strip().splitlines()) == 1
    assert "confidential" not in text_before

    split = _json(_invoke(path, "case", "split", "Tom", "--name", "New",
                          "--source", src_id, "--json"))
    assert split["consent_links_copied"] == 1
    p = P.open(path, readonly=True)
    try:
        assert p.scalar("SELECT COUNT(*) FROM consent_cases WHERE case_id = ?",
                        (split["id"],)) == 1
    finally:
        p.close()

    after = tmp_path / "after.csv"
    _json(_invoke(path, "classification", "sheet-export", "P", str(after),
                  "--redaction", "consented", "--json"))
    text_after = after.read_text(encoding="utf-8-sig")
    assert len(text_after.strip().splitlines()) == 1
    assert "confidential" not in text_after

    assert _invoke(path, "undo").exit_code == 0
    p = P.open(path, readonly=True)
    try:
        assert p.scalar("SELECT COUNT(*) FROM consent_cases WHERE case_id = ?",
                        (split["id"],)) == 0
        assert p.query_one("SELECT 1 FROM items WHERE id = ?",
                           (split["id"],)) is None
    finally:
        p.close()

    # Second path: an ignored legacy relationship to a consented source must
    # not license a case whose effective attachment is an unconsented source.
    path2 = tmp_path / "consent-legacy.qlx"
    p = P.create(path2, "Consent legacy")
    try:
        cls = cases_svc.create_classification(p, "P")
        diag = cases_svc.create_attribute(p, cls["id"], "Diagnosis",
                                          data_type="text")
        ken = cases_svc.create_case(p, "Ken")
        cases_svc.assign(p, cls["id"], ken["id"])
        cases_svc.set_value(p, diag["id"], ken["id"], "confidential")
        consented = sources.add_text(p, "R", "consented legacy source")
        plain = sources.add_text(p, "S", "plain source")
        relations.create_relationship(p, ken["id"], consented["item_id"])
        cases_svc.link_sources(p, ken["id"], [plain["item_id"]],
                               link_kind="whole")
        privacy.create_consent(p, participant_code="SH2",
                               purposes=["sharing"],
                               source_ids=[consented["item_id"]])
        ken_id, plain_id = ken["id"], plain["item_id"]
    finally:
        p.close()
    show = _json(_invoke(path2, "case", "show", "Ken", "--json"))
    assert show["links"]["effective_sources"] == [plain_id]
    legacy_out = tmp_path / "legacy.csv"
    _json(_invoke(path2, "classification", "sheet-export", "P",
                  str(legacy_out), "--redaction", "consented", "--json"))
    legacy_text = legacy_out.read_text(encoding="utf-8-sig")
    assert len(legacy_text.strip().splitlines()) == 1
    assert "confidential" not in legacy_text
    assert ken_id not in legacy_text


def test_merge_materializes_target_legacy_links(tmp_path):
    """Round-C P1-2: merge target's legacy relationship stays effective."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, relations, sources

    path = tmp_path / "merge-target-legacy.qlx"
    p = P.create(path, "Target legacy")
    try:
        cls = cases_svc.create_classification(p, "P")
        group = cases_svc.create_attribute(p, cls["id"], "G",
                                           data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, group["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, group["id"], ken["id"], "A")
        cases_svc.set_value(p, group["id"], tom["id"], "B")
        legacy = sources.add_text(p, "R", "legacy target evidence")
        explicit = sources.add_text(p, "S", "source evidence")
        relations.create_relationship(p, ken["id"], legacy["item_id"])
        cases_svc.link_sources(p, tom["id"], [explicit["item_id"]],
                               link_kind="whole")
        ids = (legacy["item_id"], explicit["item_id"])
    finally:
        p.close()
    dry = _json(_invoke(path, "case", "merge", "Ken", "Tom",
                        "--dry-run", "--json"))
    assert dry["target_legacy_links_materialized"] == 1
    assert not dry["blockers"]
    merged = _json(_invoke(path, "case", "merge", "Ken", "Tom", "--yes",
                           "--json"))
    assert merged["target_legacy_links_materialized"] == 1
    ken_show = _json(_invoke(path, "case", "show", "Ken", "--json"))
    assert set(ken_show["links"]["effective_sources"]) == set(ids)
    assert _invoke(path, "undo").exit_code == 0
    ken_restored = _json(_invoke(path, "case", "show", "Ken", "--json"))
    tom_restored = _json(_invoke(path, "case", "show", "Tom", "--json"))
    assert ken_restored["links"]["effective_sources"] == [ids[0]]
    assert tom_restored["links"]["effective_sources"] == [ids[1]]


def test_split_after_backfill_does_not_duplicate_attachment(tmp_path):
    """Round-C P1-3: backfilled links move wholly; undo restores Tom."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, relations, sources

    path = tmp_path / "backfill-split.qlx"
    p = P.create(path, "Backfill split")
    try:
        cls = cases_svc.create_classification(p, "P")
        group = cases_svc.create_attribute(p, cls["id"], "G",
                                           data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, group["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, group["id"], ken["id"], "A")
        cases_svc.set_value(p, group["id"], tom["id"], "B")
        src = sources.add_text(p, "S", "relationship source")
        relations.create_relationship(p, tom["id"], src["item_id"])
        src_id = src["item_id"]
    finally:
        p.close()
    assert _invoke(path, "case", "links", "backfill", "--json").exit_code == 0
    split = _json(_invoke(path, "case", "split", "Tom", "--name", "New",
                          "--source", src_id, "--json"))
    assert split["links_moved"] == 1
    new_show = _json(_invoke(path, "case", "show", split["id"], "--json"))
    assert new_show["links"]["effective_sources"] == [src_id]
    tom_show = _json(_invoke(path, "case", "show", "Tom", "--json"))
    assert tom_show["links"]["effective_sources"] == []
    assert _invoke(path, "undo").exit_code == 0
    tom_restored = _json(_invoke(path, "case", "show", "Tom", "--json"))
    assert tom_restored["links"]["effective_sources"] == [src_id]
    assert _invoke(path, "case", "show", split["id"], "--json").exit_code == 1


def test_merge_and_split_move_case_target_references(tmp_path):
    """Round-C P1-4: imported code_id=case refs follow merge/split."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, sources

    path = tmp_path / "case-refs.qlx"
    p = P.create(path, "Case refs")
    try:
        cls = cases_svc.create_classification(p, "P")
        group = cases_svc.create_attribute(p, cls["id"], "G",
                                           data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, group["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, group["id"], ken["id"], "A")
        cases_svc.set_value(p, group["id"], tom["id"], "B")
        src = sources.add_text(p, "S", "0123456789")
        code = coding.create_code(p, "Q")
        now = "2026-01-01T00:00:00Z"
        p.execute(
            "INSERT INTO coding_references "
            "(id, code_id, source_id, ref_type, start_x, length_x, "
            "created_at, modified_at) VALUES (?,?,?,'coding',0,4,?,?)",
            ("case-ref-s", tom["id"], src["item_id"], now, now))
        p.commit()
        ids = (ken["id"], tom["id"], src["item_id"], code["id"])
    finally:
        p.close()
    merged = _json(_invoke(path, "case", "merge", "Ken", "Tom", "--yes",
                           "--json"))
    assert merged["case_references_moved"] == 1
    p = P.open(path, readonly=True)
    try:
        row = p.query_one("SELECT code_id FROM coding_references WHERE id = ?",
                          ("case-ref-s",))
        assert row is not None and row["code_id"] == ids[0]
    finally:
        p.close()
    p = P.open(path, readonly=True)
    try:
        mapping = cases_svc.attachment_map(p, [ids[0]])[ids[0]]
        assert ids[2] in mapping["sources"]
    finally:
        p.close()

    assert _invoke(path, "undo").exit_code == 0
    p = P.open(path, readonly=True)
    try:
        row = p.query_one("SELECT code_id FROM coding_references WHERE id = ?",
                          ("case-ref-s",))
        assert row is not None and row["code_id"] == ids[1]
        assert p.query_one("SELECT 1 FROM items WHERE id = ?", (ids[1],))
    finally:
        p.close()

    _json(_invoke(path, "case", "link", "Tom", ids[2], "--kind", "whole",
                  "--json"))
    split = _json(_invoke(path, "case", "split", "Tom", "--name", "New",
                          "--source", ids[2], "--json"))
    assert split["case_references_moved"] == 1
    p = P.open(path, readonly=True)
    try:
        row = p.query_one("SELECT code_id FROM coding_references WHERE id = ?",
                          ("case-ref-s",))
        assert row is not None and row["code_id"] == split["id"]
    finally:
        p.close()
    tom_show = _json(_invoke(path, "case", "show", "Tom", "--json"))
    assert ids[2] not in tom_show["links"]["effective_sources"]


def test_merge_transfers_relationships_and_set_memberships(tmp_path):
    """Round-C P1-5: relationships and static set members move to target."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, relations, sets

    path = tmp_path / "assoc.qlx"
    p = P.create(path, "Assoc")
    try:
        cls = cases_svc.create_classification(p, "P")
        group = cases_svc.create_attribute(p, cls["id"], "G",
                                           data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, group["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        una = cases_svc.create_case(p, "Una")
        cases_svc.set_value(p, group["id"], ken["id"], "A")
        cases_svc.set_value(p, group["id"], tom["id"], "B")
        cases_svc.set_value(p, group["id"], una["id"], "A")
        relations.create_relationship(p, tom["id"], una["id"])
        family = sets.create_static(p, "Family", members=[tom["id"]])
        ids = (ken["id"], tom["id"], una["id"], family["item_id"])
    finally:
        p.close()
    dry = _json(_invoke(path, "case", "merge", "Ken", "Tom",
                        "--dry-run", "--json"))
    plan = dry["sources"][0]
    assert plan["relationships"] == 1 and plan["sets"] == 1
    merged = _json(_invoke(path, "case", "merge", "Ken", "Tom", "--yes",
                           "--json"))
    assert merged["associations"]["links_moved"] >= 1
    assert merged["associations"]["set_memberships_moved"] == 1
    p = P.open(path, readonly=True)
    try:
        links = [frozenset((r["from_item_id"], r["to_item_id"]))
                 for r in p.query(
                     "SELECT from_item_id, to_item_id FROM links "
                     "WHERE kind = 'relationship'")]
        assert frozenset((ids[0], ids[2])) in links
        members = [r["item_id"] for r in p.query(
            "SELECT item_id FROM set_members WHERE set_id = ?",
            (ids[3],))]
        assert members == [ids[0]]
    finally:
        p.close()
    assert _invoke(path, "undo").exit_code == 0
    p = P.open(path, readonly=True)
    try:
        links = [frozenset((r["from_item_id"], r["to_item_id"]))
                 for r in p.query(
                     "SELECT from_item_id, to_item_id FROM links "
                     "WHERE kind = 'relationship'")]
        assert frozenset((ids[1], ids[2])) in links
        assert frozenset((ids[0], ids[2])) not in links
        members = [r["item_id"] for r in p.query(
            "SELECT item_id FROM set_members WHERE set_id = ?",
            (ids[3],))]
        assert members == [ids[1]]
    finally:
        p.close()


def test_merge_bumps_framework_summary_revision(tmp_path):
    """Round-C P1-6: stale expected_revision cannot overwrite moved summary."""
    import pytest
    from qualix.db import ConflictError, Project as P
    from qualix.services import cases as cases_svc, coding, framework

    path = tmp_path / "fw-rev.qlx"
    p = P.create(path, "Framework revision")
    try:
        cls = cases_svc.create_classification(p, "P")
        group = cases_svc.create_attribute(p, cls["id"], "G",
                                           data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, group["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, group["id"], ken["id"], "A")
        cases_svc.set_value(p, group["id"], tom["id"], "B")
        code = coding.create_code(p, "Q")
        fw = framework.create(p, "FW", row_ids=[ken["id"], tom["id"]],
                              column_ids=[code["id"]])
        framework.set_summary(p, fw["item_id"], ken["id"], code["id"], "")
        framework.set_summary(p, fw["item_id"], tom["id"], code["id"],
                              "Critical evidence")
        ids = (fw["item_id"], ken["id"], tom["id"], code["id"])
    finally:
        p.close()
    merged = _json(_invoke(path, "case", "merge", "Ken", "Tom", "--yes",
                           "--json"))
    assert merged["framework"]["summaries_moved"] == 1
    p = P.open(path)
    try:
        with pytest.raises(ConflictError):
            framework.set_summary(p, ids[0], ids[1], ids[3], "Draft",
                                  expected_revision=1)
        row = p.query_one(
            "SELECT summary, revision FROM framework_summaries "
            "WHERE row_item_id = ?", (ids[1],))
        assert row["summary"] == "Critical evidence"
        assert int(row["revision"]) >= 2
    finally:
        p.close()


def test_multi_select_clear_variants_are_single_undo(tmp_path):
    """Round-C P1-7: clear, set --clear and clear-attributes undo as one."""
    path = tmp_path / "clear-undo.qlx"
    Project.create(path, "Test").close()
    _json(_invoke(path, "classification", "create", "P", "--json"))
    _json(_invoke(path, "classification", "attr-add", "P", "Topics",
                  "--type", "multi_select", "--option", "X",
                  "--option", "Y", "--json"))
    _json(_invoke(path, "case", "create", "Ken", "--classification", "P",
                  "--set", "Topics=X|Y", "--json"))

    def topic_values():
        show = _json(_invoke(path, "case", "show", "Ken", "--json"))
        return sorted(v["value"] for v in show["values"]
                      if v["attribute"] == "Topics")

    assert topic_values() == ["X", "Y"]
    _json(_invoke(path, "case", "clear", "Ken", "Topics", "--json"))
    assert topic_values() == []
    assert _invoke(path, "undo").exit_code == 0
    assert topic_values() == ["X", "Y"]

    _json(_invoke(path, "case", "set", "Ken", "Topics", "--clear", "--json"))
    assert topic_values() == []
    assert _invoke(path, "undo").exit_code == 0
    assert topic_values() == ["X", "Y"]

    _json(_invoke(path, "case", "clear-attributes", "Ken", "--json"))
    assert topic_values() == []
    assert _invoke(path, "undo").exit_code == 0
    assert topic_values() == ["X", "Y"]


def test_merge_preview_blocks_retired_option_values(tmp_path):
    """Round-C P1-8: retired select values block preview, merge and split."""
    path = tmp_path / "retired-merge.qlx"
    Project.create(path, "Test").close()
    _json(_invoke(path, "classification", "create", "P", "--json"))
    _json(_invoke(path, "classification", "attr-add", "P", "Topics",
                  "--type", "multi_select", "--option", "X",
                  "--option", "Y", "--json"))
    _json(_invoke(path, "case", "create", "Ken", "--classification", "P",
                  "--set", "Topics=Y", "--json"))
    _json(_invoke(path, "case", "create", "Tom", "--classification", "P",
                  "--set", "Topics=X|Y", "--json"))
    _json(_invoke(path, "classification", "attr-option-remove", "P",
                  "Topics", "X", "--on-in-use", "retire", "--json"))
    dry = _json(_invoke(path, "case", "merge", "Ken", "Tom",
                        "--dry-run", "--json"))
    assert dry["blockers"]
    assert any("retired_option_value" in b and "Topics=X" in b
               for b in dry["blockers"])
    blocked = _invoke(path, "case", "merge", "Ken", "Tom", "--yes", "--json")
    assert blocked.exit_code == 1
    assert "retired_option_value" in json.loads(blocked.output)["error"]
    assert _invoke(path, "case", "show", "Tom", "--json").exit_code == 0
    split = _invoke(path, "case", "split", "Tom", "--name", "New", "--json")
    assert split.exit_code == 1
    assert "retired_option_value" in json.loads(split.output)["error"]
    assert _invoke(path, "case", "show", "New", "--json").exit_code == 1


def test_sheet_integer_roundtrip_and_strict_declared_type(tmp_path):
    """Round-C P1-9: integer export/re-import, strictness and big ints."""
    path = tmp_path / "ints.qlx"
    Project.create(path, "Test").close()
    _json(_invoke(path, "classification", "create", "P", "--json"))
    types = '{"Age": "integer"}'
    src_csv = tmp_path / "age.csv"
    src_csv.write_text("name,Age\nAnn,7\n", encoding="utf-8-sig")
    applied = _json(_invoke(path, "classification", "sheet-import", "P",
                            str(src_csv), "--types", types, "--json",
                            "--yes"))
    assert applied["applied"] is True
    show = _json(_invoke(path, "classification", "show", "P", "--json"))
    by_name = {a["name"]: a for a in show["attributes"]}
    assert by_name["Age"]["data_type"] == "integer"
    ann = _json(_invoke(path, "case", "show", "Ann", "--json"))
    assert str({v["attribute"]: v["value"] for v in ann["values"]}["Age"]) == "7"

    out_csv = tmp_path / "age-out.csv"
    _json(_invoke(path, "classification", "sheet-export", "P", str(out_csv),
                  "--json"))
    exported = out_csv.read_text(encoding="utf-8-sig")
    assert "7.0" not in exported
    reimported = _json(_invoke(path, "classification", "sheet-import", "P",
                               str(out_csv), "--types", types, "--json",
                               "--yes"))
    assert reimported["applied"] is True
    out_xlsx = tmp_path / "age-out.xlsx"
    _json(_invoke(path, "classification", "sheet-export", "P", str(out_xlsx),
                  "--json"))
    xlsx_back = _json(_invoke(path, "classification", "sheet-import", "P",
                              str(out_xlsx), "--types", types, "--json",
                              "--yes"))
    assert xlsx_back["applied"] is True

    bad = tmp_path / "age-bad.csv"
    bad.write_text("name,Age\nAnn,1.5\n", encoding="utf-8-sig")
    failed = _invoke(path, "classification", "sheet-import", "P", str(bad),
                     "--json", "--yes")
    assert failed.exit_code == 1
    assert "integer" in json.loads(failed.output)["error"].lower()
    ann = _json(_invoke(path, "case", "show", "Ann", "--json"))
    assert str({v["attribute"]: v["value"] for v in ann["values"]}["Age"]) == "7"

    big = tmp_path / "age-big.csv"
    big.write_text("name,Age\nBig,9007199254740993\n", encoding="utf-8-sig")
    _json(_invoke(path, "classification", "sheet-import", "P", str(big),
                  "--types", types, "--json", "--yes"))
    big_show = _json(_invoke(path, "case", "show", "Big", "--json"))
    assert (str({v["attribute"]: v["value"]
                 for v in big_show["values"]}["Age"])
            == "9007199254740993")
    out_big = tmp_path / "age-big-out.csv"
    _json(_invoke(path, "classification", "sheet-export", "P", str(out_big),
                  "--json"))
    assert "9007199254740993" in out_big.read_text(encoding="utf-8-sig")


def test_sheet_multiselect_option_with_separator_roundtrips(tmp_path):
    """Round-C P1-10: whole-cell option label containing ';' stays one."""
    path = tmp_path / "semicolon.qlx"
    Project.create(path, "Test").close()
    _json(_invoke(path, "classification", "create", "P", "--json"))
    _json(_invoke(path, "classification", "attr-add", "P", "Topics",
                  "--type", "multi_select", "--option", "A;B",
                  "--option", "A", "--option", "B", "--json"))
    _json(_invoke(path, "case", "create", "Ken", "--classification", "P",
                  "--set", "Topics=A;B", "--json"))
    show = _json(_invoke(path, "case", "show", "Ken", "--json"))
    assert [v["value"] for v in show["values"]
            if v["attribute"] == "Topics"] == ["A;B"]
    out = tmp_path / "semi.csv"
    _json(_invoke(path, "classification", "sheet-export", "P", str(out),
                  "--json"))
    applied = _json(_invoke(path, "classification", "sheet-import", "P",
                            str(out), "--json", "--yes"))
    assert applied["applied"] is True
    show = _json(_invoke(path, "case", "show", "Ken", "--json"))
    assert [v["value"] for v in show["values"]
            if v["attribute"] == "Topics"] == ["A;B"]
    cls_show = _json(_invoke(path, "classification", "show", "P", "--json"))
    topics = [a for a in cls_show["attributes"] if a["name"] == "Topics"][0]
    assert sorted(o["label"] for o in topics["options"]) == ["A", "A;B", "B"]


def test_sheet_unicode_retired_and_case_variant_options(tmp_path):
    """Round-C P1-11: NFC/casefold option matching in sheet import."""
    path = tmp_path / "unicode-opts.qlx"
    Project.create(path, "Test").close()
    _json(_invoke(path, "classification", "create", "P", "--json"))
    _json(_invoke(path, "classification", "attr-add", "P", "G",
                  "--type", "single_select", "--option", "Caf\u00e9",
                  "--option", "Beta", "--json"))
    _json(_invoke(path, "case", "create", "Ken", "--classification", "P",
                  "--set", "G=Caf\u00e9", "--json"))
    _json(_invoke(path, "classification", "attr-option-remove", "P", "G",
                  "Caf\u00e9", "--on-in-use", "retire", "--json"))
    uni = tmp_path / "uni.csv"
    uni.write_text("name,G\nBea,Cafe\u0301\n", encoding="utf-8-sig")
    prev = _json(_invoke(path, "classification", "sheet-import", "P",
                         str(uni), "--on-unknown-option", "create",
                         "--dry-run", "--json"))
    assert prev["preview"]["can_apply"] is False
    assert prev["preview"]["new_options"] == 0
    assert any("is retired" in e["error"]
               for e in prev["preview"]["errors"])
    failed = _invoke(path, "classification", "sheet-import", "P", str(uni),
                     "--on-unknown-option", "create", "--json", "--yes")
    assert failed.exit_code == 1
    assert "retired" in json.loads(failed.output)["error"]

    variant = tmp_path / "variant.csv"
    variant.write_text("name,G\nCid,beta\n", encoding="utf-8-sig")
    prev2 = _json(_invoke(path, "classification", "sheet-import", "P",
                          str(variant), "--on-unknown-option", "create",
                          "--dry-run", "--json"))
    assert prev2["preview"]["new_options"] == 0
    assert prev2["preview"]["can_apply"] is True
    applied = _json(_invoke(path, "classification", "sheet-import", "P",
                            str(variant), "--on-unknown-option", "create",
                            "--json", "--yes"))
    assert applied["applied"] is True
    cid_show = _json(_invoke(path, "case", "show", "Cid", "--json"))
    assert [v["value"] for v in cid_show["values"]
            if v["attribute"] == "G"] == ["Beta"]
    cls_show = _json(_invoke(path, "classification", "show", "P", "--json"))
    g_attr = [a for a in cls_show["attributes"] if a["name"] == "G"][0]
    assert len([o for o in g_attr["options"]
                if (o["label"] or "").casefold() == "beta"]) == 1


def test_case_code_dataset_coordinate_bounds(tmp_path):
    """Round-C P1-12: nonexistent dataset row/column coordinates rejected."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, sources

    path = tmp_path / "bounds.qlx"
    p = P.create(path, "Bounds")
    try:
        cls = cases_svc.create_classification(p, "P")
        group = cases_svc.create_attribute(p, cls["id"], "G",
                                           data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, group["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        cases_svc.set_value(p, group["id"], ken["id"], "A")
        src = sources.add_text(p, "S", "a1a2a3a4")
        p.execute("UPDATE sources SET metadata = ? WHERE item_id = ?",
                  ('{"row_count": 2, "column_count": 2}', src["item_id"]))
        p.commit()
        code = coding.create_code(p, "Q")
        cases_svc.link_sources(p, ken["id"], [src["item_id"]],
                               link_kind="whole")
        ids = (src["item_id"], code["id"])
    finally:
        p.close()
    for extra in (("--row", "-1", "--col", "999"),
                  ("--row", "2"),
                  ("--row", "0", "--col", "2")):
        res = _invoke(path, "case", "code", "Ken", ids[1], "--source", ids[0],
                      *extra, "--json")
        assert res.exit_code == 1, (extra, res.output)
        assert "error" in json.loads(res.output)
    p = P.open(path, readonly=True)
    try:
        assert p.scalar("SELECT COUNT(*) FROM coding_references") == 0
    finally:
        p.close()
    ok = _json(_invoke(path, "case", "code", "Ken", ids[1],
                       "--source", ids[0], "--row", "0", "--col", "1",
                       "--json"))
    assert ok["reference"]["start_y"] == 0


def test_row_column_region_boundaries_are_consistent(tmp_path):
    """Round-C P1-13: row placeholders, column ranges and region refs."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, sources

    # Setup A: Ken row 1, Tom text span 0:5, code Ken row 1.
    path = tmp_path / "row1.qlx"
    ken_id, tom_id, src_id, code_id, _gid, _cls = _seed_group_cases(path)
    p = P.open(path)
    try:
        p.execute("UPDATE sources SET metadata = ? WHERE item_id = ?",
                  ('{"row_count": 2}', src_id))
        p.commit()
        cases_svc.link_sources(p, ken_id, [src_id], link_kind="row",
                               rows=[{"start_y": 1, "length_y": 1}])
        cases_svc.link_sources(p, tom_id, [src_id], link_kind="span",
                               spans=[{"start_x": 0, "length_x": 5}])
    finally:
        p.close()
    _json(_invoke(path, "case", "code", "Ken", code_id, "--source", src_id,
                  "--row", "1", "--json"))
    assert _json(_invoke(path, "crosstab", "--code", code_id,
                         "--by-attribute", "G", "--metric", "references",
                         "--json"))["cells"] == [[1, 0]]
    assert _json(_invoke(path, "crosstab", "--code", code_id,
                         "--by-attribute", "G", "--metric", "cases",
                         "--json"))["cells"] == [[1, 0]]

    # Setup B: Ken row 0 col 0, Tom row 0 col 1; code Ken --row 0.
    path = tmp_path / "rowcol.qlx"
    ken_id, tom_id, src_id, code_id, _gid, _cls = _seed_group_cases(path)
    p = P.open(path)
    try:
        p.execute("UPDATE sources SET metadata = ? WHERE item_id = ?",
                  ('{"row_count": 2, "column_count": 2}', src_id))
        p.commit()
        cases_svc.link_sources(
            p, ken_id, [src_id], link_kind="row",
            rows=[{"start_y": 0, "length_y": 1, "start_z": 0, "length_z": 1}])
        cases_svc.link_sources(
            p, tom_id, [src_id], link_kind="row",
            rows=[{"start_y": 0, "length_y": 1, "start_z": 1, "length_z": 1}])
    finally:
        p.close()
    _json(_invoke(path, "case", "code", "Ken", code_id, "--source", src_id,
                  "--row", "0", "--json"))
    assert _json(_invoke(path, "crosstab", "--code", code_id,
                         "--by-attribute", "G", "--metric", "references",
                         "--json"))["cells"] == [[1, 1]]
    assert _json(_invoke(path, "crosstab", "--code", code_id,
                         "--by-attribute", "G", "--metric", "cases",
                         "--json"))["cells"] == [[1, 1]]

    # Setup C: Ken span 0:5; Q reference bound to a separate region 0:4.
    path = tmp_path / "region.qlx"
    ken_id, tom_id, src_id, code_id, _gid, _cls = _seed_group_cases(path)
    p = P.open(path)
    try:
        cases_svc.link_sources(p, ken_id, [src_id], link_kind="span",
                               spans=[{"start_x": 0, "length_x": 5}])
        region = sources.add_region(p, src_id, "0123", start_x=0, length_x=4)
        coding.assign_reference(p, code_id, src_id, 0, 4,
                                region_id=region["id"])
    finally:
        p.close()
    assert _json(_invoke(path, "crosstab", "--code", code_id,
                         "--by-attribute", "G", "--metric", "references",
                         "--json"))["cells"] == [[0, 0]]
    assert _json(_invoke(path, "crosstab", "--code", code_id,
                         "--by-attribute", "G", "--metric", "cases",
                         "--json"))["cells"] == [[0, 0]]


def test_case_scoped_crosstab_excludes_other_case_evidence(tmp_path):
    """Round-C P1-14: scope restricts refs for metrics, saved and reruns."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, matrices, sources

    path = tmp_path / "scope.qlx"
    ken_id, tom_id, src_id, code_id, _gid, _cls = _seed_group_cases(path)
    p = P.open(path)
    try:
        cases_svc.link_sources(p, ken_id, [src_id], link_kind="span",
                               spans=[{"start_x": 0, "length_x": 5}])
        cases_svc.link_sources(p, tom_id, [src_id], link_kind="span",
                               spans=[{"start_x": 5, "length_x": 5}])
    finally:
        p.close()
    _json(_invoke(path, "case", "code", "Tom", code_id, "--source", src_id,
                  "--range", "6:10", "--json"))
    assert _json(_invoke(path, "crosstab", "--code", code_id,
                         "--by-attribute", "G", "--scope", "Ken",
                         "--metric", "cases", "--json"))["cells"] == [[0, 0]]
    refs = _json(_invoke(path, "crosstab", "--code", code_id,
                         "--by-attribute", "G", "--scope", "Ken",
                         "--metric", "references", "--json"))
    assert refs["cells"] == [[0, 0]]
    saved_cases = _json(_invoke(path, "crosstab", "--code", code_id,
                                "--by-attribute", "G", "--scope", "Ken",
                                "--metric", "cases", "--save", "CasesM",
                                "--json"))
    saved_refs = _json(_invoke(path, "crosstab", "--code", code_id,
                               "--by-attribute", "G", "--scope", "Ken",
                               "--metric", "references", "--save", "RefsM",
                               "--json"))
    p = P.open(path, readonly=True)
    try:
        for saved in (saved_cases, saved_refs):
            rr = matrices.rerun(p, saved["id"])
            assert rr["up_to_date"] is True
            assert rr["recomputed"]["cells"] == [[0, 0]]
    finally:
        p.close()


def test_crosstab_distinct_reference_counts_and_category_cases(tmp_path):
    """Round-C P1-15: distinct ref identities and category auto-expansion."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, sources

    # A: whole link, two distinct Q references -> 2.
    path = tmp_path / "whole-two.qlx"
    ken_id, tom_id, src_id, code_id, _gid, _cls = _seed_group_cases(path)
    p = P.open(path)
    try:
        cases_svc.link_sources(p, ken_id, [src_id], link_kind="whole")
        coding.assign_reference(p, code_id, src_id, 0, 5)
        coding.assign_reference(p, code_id, src_id, 3, 5)
    finally:
        p.close()
    assert _json(_invoke(path, "crosstab", "--code", code_id,
                         "--by-attribute", "G", "--metric", "references",
                         "--json"))["cells"] == [[2, 0]]

    # B: two span links, one Q reference spanning both -> 1.
    path = tmp_path / "spans-one.qlx"
    ken_id, tom_id, src_id, code_id, _gid, _cls = _seed_group_cases(path)
    p = P.open(path)
    try:
        cases_svc.link_sources(p, ken_id, [src_id], link_kind="span",
                               spans=[{"start_x": 0, "length_x": 2},
                                      {"start_x": 6, "length_x": 2}])
        coding.assign_reference(p, code_id, src_id, 0, 8)
    finally:
        p.close()
    assert _json(_invoke(path, "crosstab", "--code", code_id,
                         "--by-attribute", "G", "--metric", "references",
                         "--json"))["cells"] == [[1, 0]]

    # C: category containing child code counts coded cases.
    path = tmp_path / "category.qlx"
    ken_id, tom_id, src_id, _q_id, _gid, _cls = _seed_group_cases(path)
    p = P.open(path)
    try:
        cat = coding.create_code(p, "Cat", role="category")
        child = coding.create_code(p, "Q", parent_id=cat["id"])
        cases_svc.link_sources(p, tom_id, [src_id], link_kind="whole")
        coding.assign_reference(p, child["id"], src_id, 0, 5)
        cat_id = cat["id"]
    finally:
        p.close()
    assert _json(_invoke(path, "crosstab", "--code", cat_id,
                         "--by-attribute", "G", "--metric", "cases",
                         "--json"))["cells"] == [[0, 1]]
    assert _json(_invoke(path, "crosstab", "--code", cat_id,
                         "--by-attribute", "G", "--metric", "references",
                         "--json"))["cells"] == [[0, 1]]


def test_merge_refreshes_saved_crosstab_scope_and_rerun(tmp_path):
    """Round-C P1-16: saved crosstab rewritten to target and rerun fresh."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, matrices, sources

    path = tmp_path / "saved-crosstab.qlx"
    ken_id, tom_id, src_id, code_id, _gid, _cls = _seed_group_cases(
        path, same_value=True)
    p = P.open(path)
    try:
        cases_svc.link_sources(p, tom_id, [src_id], link_kind="whole")
        coding.assign_reference(p, code_id, src_id, 0, 5)
    finally:
        p.close()
    saved = _json(_invoke(path, "crosstab", "--code", code_id,
                          "--by-attribute", "G", "--scope", "Tom",
                          "--metric", "cases", "--save", "M", "--json"))
    assert saved["cells"] == [[1]]
    merged = _json(_invoke(path, "case", "merge", "Ken", "Tom", "--yes",
                           "--json"))
    assert merged["matrices_rewritten"] >= 1
    p = P.open(path, readonly=True)
    try:
        rr = matrices.rerun(p, saved["id"])
        assert rr["up_to_date"] is True
        assert rr["recomputed"]["cells"] == rr["stored"]["cells"] == [[1]]
        assert rr["config"]["scope_ids"] == [ken_id]
    finally:
        p.close()
    fresh = _json(_invoke(path, "crosstab", "--code", code_id,
                          "--by-attribute", "G", "--scope", "Ken",
                          "--metric", "cases", "--json"))
    assert fresh["cells"] == [[1]]

    assert _invoke(path, "undo").exit_code == 0
    p = P.open(path, readonly=True)
    try:
        rr = matrices.rerun(p, saved["id"])
        assert rr["up_to_date"] is True
        assert rr["stored"]["cells"] == [[1]]
        assert rr["config"]["scope_ids"] == [tom_id]
        assert p.query_one("SELECT 1 FROM items WHERE id = ?", (tom_id,))
    finally:
        p.close()


def _seed_group_cases2(path, values=("A", "B"), names=("Ken", "Tom")):
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, sources
    p = P.create(path, "Group")
    try:
        cls = cases_svc.create_classification(p, "P")
        group = cases_svc.create_attribute(p, cls["id"], "G",
                                           data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, group["id"], opt)
        out = []
        for name, val in zip(names, values):
            c = cases_svc.create_case(p, name)
            cases_svc.assign(p, cls["id"], c["id"])
            if val is not None:
                cases_svc.set_value(p, group["id"], c["id"], val)
            out.append(c["id"])
        src = sources.add_text(p, "S", "0123456789")
        code = coding.create_code(p, "Q")
        return (*out, src["item_id"], code["id"], group["id"], cls["id"])
    finally:
        p.close()


def test_survey_provenance_purged_after_merge_split_sheet_roundtrip(tmp_path):
    """Round-D P0-1: merge/split/sheet-import keep survey value provenance."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, datasets, privacy

    plan = {
        "name": "Survey", "layout": "per_response", "id_column": 0,
        "classification": {"name": "Respondents", "kind": "case"},
        "columns": [
            {"ordinal": 0, "role": "classifying", "data_type": "text"},
            {"ordinal": 1, "role": "classifying", "data_type": "text"},
            {"ordinal": 2, "role": "codable", "data_type": "text"},
        ],
    }
    survey_csv = b"ID,Diagnosis,Comment\nAnn,confidential,answer one\nBea,healthy,answer two\n"

    def confidential_count(p):
        return int(p.scalar(
            "SELECT COUNT(*) FROM attribute_values v JOIN attributes a "
            "ON a.id = v.attribute_id WHERE a.name = 'Diagnosis' "
            "AND v.value_text = 'confidential'") or 0)

    def setup(name):
        path = tmp_path / f"{name}.qlx"
        p = P.create(path, name)
        ds = datasets.import_survey(p, survey_csv, "survey.csv", plan,
                                    expected_privacy_revision=0)
        anchor = ds["dataset"]["source_id"]
        row = datasets.get_dataset(p, anchor)["rows"][0]
        ken = cases_svc.create_case(p, "Ken")
        return path, p, row["source_id"], row["case_id"], ken["id"]

    # Control: withdrawal purges the direct survey case value.
    path, p, resp, ann_id, _ken = setup("survey-control")
    assert confidential_count(p) == 1
    c = privacy.create_consent(p, participant_code="AnnC",
                               purposes=["analysis"], source_ids=[resp])
    privacy.withdraw_consent(p, c["id"])
    assert confidential_count(p) == 0
    p.close()

    # Merge: copied value on Ken must still be purged.
    path, p, resp, ann_id, ken_id = setup("survey-merge")
    p.close()
    _json(_invoke(path, "case", "merge", "Ken", "Ann", "--yes", "--json"))
    p = P.open(path)
    assert confidential_count(p) == 1
    c = privacy.create_consent(p, participant_code="AnnC",
                               purposes=["analysis"], source_ids=[resp])
    privacy.withdraw_consent(p, c["id"])
    assert confidential_count(p) == 0
    p.close()

    # Split: value copied to New must still be purged.
    path, p, resp, ann_id, _ken = setup("survey-split")
    p.close()
    _json(_invoke(path, "case", "split", "Ann", "--name", "New", "--json"))
    p = P.open(path)
    assert confidential_count(p) == 2
    c = privacy.create_consent(p, participant_code="AnnC",
                               purposes=["analysis"], source_ids=[resp])
    privacy.withdraw_consent(p, c["id"])
    assert confidential_count(p) == 0
    p.close()

    # Sheet export + unchanged re-import: replaced values stay purgeable.
    path, p, resp, ann_id, _ken = setup("survey-sheet")
    p.close()
    out = tmp_path / "respondents.csv"
    _json(_invoke(path, "classification", "sheet-export", "Respondents",
                  str(out), "--json"))
    _json(_invoke(path, "classification", "sheet-import", "Respondents",
                  str(out), "--json", "--yes"))
    p = P.open(path)
    assert confidential_count(p) == 1
    c = privacy.create_consent(p, participant_code="AnnC",
                               purposes=["analysis"], source_ids=[resp])
    privacy.withdraw_consent(p, c["id"])
    assert confidential_count(p) == 0
    p.close()


def test_split_blocks_ignored_legacy_consent_reactivation(tmp_path):
    """Round-D P0-2: split cannot reactivate ignored legacy consent."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, privacy, relations, sources
    path = tmp_path / "ignored-legacy.qlx"
    p = P.create(path, "Ignored legacy")
    try:
        cls = cases_svc.create_classification(p, "P")
        diag = cases_svc.create_attribute(p, cls["id"], "Diagnosis",
                                          data_type="text")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.assign(p, cls["id"], tom["id"])
        cases_svc.set_value(p, diag["id"], tom["id"], "confidential")
        s = sources.add_text(p, "S", "unconsented explicit source")
        r = sources.add_text(p, "R", "consented legacy source")
        cases_svc.link_sources(p, tom["id"], [s["item_id"]],
                               link_kind="whole")
        relations.create_relationship(p, tom["id"], r["item_id"])
        privacy.create_consent(p, participant_code="SH2",
                               purposes=["sharing"],
                               source_ids=[r["item_id"]])
    finally:
        p.close()
    before = tmp_path / "before.csv"
    _json(_invoke(path, "classification", "sheet-export", "P", str(before),
                  "--redaction", "consented", "--json"))
    assert len(before.read_text(encoding="utf-8-sig").strip().splitlines()) == 1
    res = _invoke(path, "case", "split", "Tom", "--name", "New",
                  "--source", "S", "--json")
    assert res.exit_code == 1
    assert "reactivate" in json.loads(res.output)["error"]
    direct = _invoke(path, "case", "split", "Tom", "--name", "New2",
                     "--source", "R", "--json")
    assert direct.exit_code == 1
    assert "not linked" in json.loads(direct.output)["error"]
    after = tmp_path / "after.csv"
    _json(_invoke(path, "classification", "sheet-export", "P", str(after),
                  "--redaction", "consented", "--json"))
    text = after.read_text(encoding="utf-8-sig")
    assert len(text.strip().splitlines()) == 1
    assert "confidential" not in text


def test_merge_preserves_masking_identities(tmp_path):
    """Round-D P0-3: merged source name/alias stay masked in copied text."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, privacy
    path = tmp_path / "mask-ident.qlx"
    p = P.create(path, "Mask identities")
    try:
        cls = cases_svc.create_classification(p, "P")
        group = cases_svc.create_attribute(p, cls["id"], "G",
                                           data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, group["id"], opt)
        notes = cases_svc.create_attribute(p, cls["id"], "Notes",
                                           data_type="text")
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.assign(p, cls["id"], ken["id"])
        cases_svc.assign(p, cls["id"], tom["id"])
        cases_svc.set_value(p, group["id"], ken["id"], "A")
        cases_svc.set_value(p, group["id"], tom["id"], "B")
        cases_svc.update_case(p, tom["id"], alias="Tommy")
        cases_svc.set_value(p, notes["id"], tom["id"],
                            "Tom aka Tommy had surgery")
        sh = privacy.create_consent(p, participant_code="K01",
                                    purposes=["sharing"])
        privacy.link_cases(p, sh["id"], [ken["id"]])
    finally:
        p.close()
    before = tmp_path / "before.csv"
    _json(_invoke(path, "classification", "sheet-export", "P", str(before),
                  "--redaction", "masked", "--json"))
    before_text = before.read_text(encoding="utf-8-sig")
    assert "Tom aka Tommy" not in before_text
    _json(_invoke(path, "case", "merge", "Ken", "Tom", "--yes", "--json"))
    for redaction in ("masked", "consented"):
        out = tmp_path / f"after-{redaction}.csv"
        _json(_invoke(path, "classification", "sheet-export", "P", str(out),
                      "--redaction", redaction, "--json"))
        text = out.read_text(encoding="utf-8-sig")
        assert "Tom" not in text and "Tommy" not in text
        assert "had surgery" in text
        assert "K01" in text
    # Undo/redo retain the masking protection.
    assert _invoke(path, "undo").exit_code == 0
    assert _invoke(path, "redo").exit_code == 0
    out2 = tmp_path / "after-redo.csv"
    _json(_invoke(path, "classification", "sheet-export", "P", str(out2),
                  "--redaction", "masked", "--json"))
    text2 = out2.read_text(encoding="utf-8-sig")
    assert "Tommy" not in text2 and "had surgery" in text2


def test_framework_revision_collision_after_clear_and_undo(tmp_path):
    """Round-D P1-4: moved/combined revisions exceed target history."""
    import pytest
    from qualix.db import ConflictError, Project as P
    from qualix.services import audit, cases as cases_svc, coding, framework

    def seed(name):
        path = tmp_path / name
        p = P.create(path, name)
        cls = cases_svc.create_classification(p, "P")
        g = cases_svc.create_attribute(p, cls["id"], "G",
                                       data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, g["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, g["id"], ken["id"], "A")
        cases_svc.set_value(p, g["id"], tom["id"], "B")
        q = coding.create_code(p, "Q")
        fw = framework.create(p, "FW", row_ids=[ken["id"], tom["id"]],
                              column_ids=[q["id"]])
        return path, p, fw["item_id"], ken["id"], tom["id"], q["id"]

    # Cleared target reached revision 2; source is revision 1.
    path, p, fw_id, ken_id, tom_id, q_id = seed("fw-clear.qlx")
    framework.set_summary(p, fw_id, ken_id, q_id, "Initial")
    framework.set_summary(p, fw_id, ken_id, q_id, "")
    framework.set_summary(p, fw_id, tom_id, q_id, "Critical evidence")
    p.close()
    _json(_invoke(path, "case", "merge", "Ken", "Tom", "--yes", "--json"))
    p = P.open(path)
    try:
        with pytest.raises(ConflictError):
            framework.set_summary(p, fw_id, ken_id, q_id, "Draft",
                                  expected_revision=2)
        row = p.query_one(
            "SELECT summary, revision FROM framework_summaries "
            "WHERE row_item_id = ?", (ken_id,))
        assert row["summary"] == "Critical evidence"
        assert int(row["revision"]) > 2
    finally:
        p.close()

    # Nonempty target: revision 2 was undone back to 1 before the merge.
    path, p, fw_id, ken_id, tom_id, q_id = seed("fw-undo.qlx")
    framework.set_summary(p, fw_id, ken_id, q_id, "K first")
    framework.set_summary(p, fw_id, ken_id, q_id, "K second")
    audit.undo_last(p)
    framework.set_summary(p, fw_id, tom_id, q_id, "Critical evidence")
    p.close()
    _json(_invoke(path, "case", "merge", "Ken", "Tom", "--yes", "--json"))
    p = P.open(path)
    try:
        row = p.query_one(
            "SELECT summary, revision FROM framework_summaries "
            "WHERE row_item_id = ?", (ken_id,))
        assert "Critical evidence" in row["summary"]
        assert int(row["revision"]) >= 3
        with pytest.raises(ConflictError):
            framework.set_summary(p, fw_id, ken_id, q_id, "Draft",
                                  expected_revision=2)
    finally:
        p.close()


def test_merge_transfers_annotations(tmp_path):
    """Round-D P1-5: merge previews and transfers case annotations."""
    from qualix.db import Project as P
    from qualix.services import annotations, cases as cases_svc
    path = tmp_path / "annotations.qlx"
    p = P.create(path, "Annotations")
    try:
        cls = cases_svc.create_classification(p, "P")
        g = cases_svc.create_attribute(p, cls["id"], "G",
                                       data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, g["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, g["id"], ken["id"], "A")
        cases_svc.set_value(p, g["id"], tom["id"], "B")
        annotations.create(p, tom["id"], "Key interview finding")
        ids = (ken["id"], tom["id"])
    finally:
        p.close()
    dry = _json(_invoke(path, "case", "merge", "Ken", "Tom",
                        "--dry-run", "--json"))
    assert dry["sources"][0]["annotations"] == 1
    merged = _json(_invoke(path, "case", "merge", "Ken", "Tom", "--yes",
                           "--json"))
    assert merged["associations"]["annotations_moved"] == 1

    def annotation_owner():
        p = P.open(path, readonly=True)
        try:
            row = p.query_one("SELECT item_id, text FROM annotations")
            return row["item_id"], row["text"]
        finally:
            p.close()

    assert annotation_owner() == (ids[0], "Key interview finding")
    assert _invoke(path, "undo").exit_code == 0
    assert annotation_owner() == (ids[1], "Key interview finding")
    assert _invoke(path, "redo").exit_code == 0
    assert annotation_owner() == (ids[0], "Key interview finding")


def test_split_preserves_substantive_typed_relationship(tmp_path):
    """Round-D P1-6: typed relationships move with the split source."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, relations, sources
    path = tmp_path / "typed-rel.qlx"
    p = P.create(path, "Typed relationship")
    try:
        cls = cases_svc.create_classification(p, "P")
        g = cases_svc.create_attribute(p, cls["id"], "G",
                                       data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, g["id"], opt)
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, g["id"], tom["id"], "B")
        src = sources.add_text(p, "S", "draft one")
        rtype = relations.create_relationship_type(p, "Author of")
        relations.create_relationship(
            p, tom["id"], src["item_id"], type_item_id=rtype["id"],
            name="Authorship", description="Only author of draft 1")
        cases_svc.link_sources(p, tom["id"], [src["item_id"]],
                               link_kind="whole")
        ids = (tom["id"], src["item_id"], rtype["id"])
    finally:
        p.close()
    split = _json(_invoke(path, "case", "split", "Tom", "--name", "New",
                          "--source", ids[1], "--json"))
    p = P.open(path, readonly=True)
    try:
        rel = p.query_one(
            "SELECT from_item_id, to_item_id, type_item_id, name, description "
            "FROM links WHERE kind = 'relationship'")
        assert rel["from_item_id"] == split["id"]
        assert rel["to_item_id"] == ids[1]
        assert rel["type_item_id"] == ids[2]
        assert rel["name"] == "Authorship"
        assert rel["description"] == "Only author of draft 1"
    finally:
        p.close()
    assert _invoke(path, "undo").exit_code == 0
    p = P.open(path, readonly=True)
    try:
        rel = p.query_one(
            "SELECT from_item_id, name, description FROM links "
            "WHERE kind = 'relationship'")
        assert rel["from_item_id"] == ids[0]
        assert rel["description"] == "Only author of draft 1"
    finally:
        p.close()


def test_reference_only_attachment_visible_and_splittable(tmp_path):
    """Round-D P1-7: imported case-target ref is a visible attachment."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, sources
    path = tmp_path / "ref-only.qlx"
    p = P.create(path, "Reference only")
    try:
        cls = cases_svc.create_classification(p, "P")
        g = cases_svc.create_attribute(p, cls["id"], "G",
                                       data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, g["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, g["id"], ken["id"], "A")
        cases_svc.set_value(p, g["id"], tom["id"], "B")
        src = sources.add_text(p, "S", "0123456789")
        now = "2026-01-01T00:00:00Z"
        p.execute(
            "INSERT INTO coding_references "
            "(id, code_id, source_id, ref_type, start_x, length_x, "
            "created_at, modified_at) VALUES ('ref-only', ?, ?, 'coding', "
            "0, 4, ?, ?)", (tom["id"], src["item_id"], now, now))
        p.commit()
        ids = (ken["id"], tom["id"], src["item_id"])
    finally:
        p.close()
    merged = _json(_invoke(path, "case", "merge", "Ken", "Tom", "--yes",
                           "--json"))
    assert merged["case_references_moved"] == 1
    show = _json(_invoke(path, "case", "show", "Ken", "--json"))
    assert show["links"]["effective_sources"] == [ids[2]]
    split = _json(_invoke(path, "case", "split", "Ken", "--name", "New",
                          "--source", ids[2], "--json"))
    assert split["case_references_moved"] == 1
    p = P.open(path, readonly=True)
    try:
        row = p.query_one("SELECT code_id FROM coding_references "
                          "WHERE id = 'ref-only'")
        assert row["code_id"] == split["id"]
    finally:
        p.close()


def test_merge_preview_blocks_consent_linked_source_case(tmp_path):
    """Round-D P1-8: consent-linked source case is a preview blocker."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, privacy
    path = tmp_path / "consent-merge.qlx"
    p = P.create(path, "Consent merge")
    try:
        cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        consent = privacy.create_consent(p, participant_code="TAI",
                                         purposes=["ai_processing"])
        privacy.link_cases(p, consent["id"], [tom["id"]])
    finally:
        p.close()
    dry = _json(_invoke(path, "case", "merge", "Ken", "Tom",
                        "--dry-run", "--json"))
    assert any("consent_linked_case" in b for b in dry["blockers"])
    blocked = _invoke(path, "case", "merge", "Ken", "Tom", "--yes", "--json")
    assert blocked.exit_code == 1
    assert "consent_linked_case" in json.loads(blocked.output)["error"]
    assert _invoke(path, "case", "show", "Tom", "--json").exit_code == 0


def test_attr_add_is_atomic_and_single_undo(tmp_path):
    """Round-D P1-9: attr-add rolls back on duplicate; one undo removes all."""
    path = tmp_path / "attr-add.qlx"
    Project.create(path, "Attr add").close()
    _json(_invoke(path, "classification", "create", "P", "--json"))
    bad = _invoke(path, "classification", "attr-add", "P", "Topics",
                  "--type", "multi_select", "--option", "X",
                  "--option", "Y", "--option", "x", "--json")
    assert bad.exit_code == 1
    show = _json(_invoke(path, "classification", "show", "P", "--json"))
    assert show["attributes"] == []
    good = _json(_invoke(path, "classification", "attr-add", "P", "Topics",
                         "--type", "multi_select", "--option", "X",
                         "--option", "Y", "--json"))
    assert [o["label"] for o in good["options"]] == ["X", "Y"]
    assert _invoke(path, "undo").exit_code == 0
    show = _json(_invoke(path, "classification", "show", "P", "--json"))
    assert show["attributes"] == []


def test_negative_integers_roundtrip_xlsx(tmp_path):
    """Round-D P1-10: negative integers survive XLSX round-trips."""
    from qualix.db import Project as P
    path = tmp_path / "negints.qlx"
    Project.create(path, "Negative ints").close()
    _json(_invoke(path, "classification", "create", "P", "--json"))
    neg = tmp_path / "neg.csv"
    neg.write_text("name,Delta\nKen,-7\n", encoding="utf-8-sig")
    _json(_invoke(path, "classification", "sheet-import", "P", str(neg),
                  "--types", '{"Delta": "integer"}', "--json", "--yes"))
    xlsx = tmp_path / "neg.xlsx"
    _json(_invoke(path, "classification", "sheet-export", "P", str(xlsx),
                  "--json"))
    back = _json(_invoke(path, "classification", "sheet-import", "P",
                         str(xlsx), "--json", "--yes"))
    assert back["applied"] is True
    p = P.open(path, readonly=True)
    try:
        row = p.query_one(
            "SELECT value_text FROM attribute_values v JOIN attributes a "
            "ON a.id = v.attribute_id WHERE a.name = 'Delta'")
        assert row["value_text"] == "-7"
    finally:
        p.close()

    big = tmp_path / "big.csv"
    big.write_text("name,Delta\nBig,-9007199254740993\n",
                   encoding="utf-8-sig")
    _json(_invoke(path, "classification", "sheet-import", "P", str(big),
                  "--types", '{"Delta": "integer"}', "--json", "--yes"))
    big_xlsx = tmp_path / "big.xlsx"
    _json(_invoke(path, "classification", "sheet-export", "P", str(big_xlsx),
                  "--json"))
    _json(_invoke(path, "classification", "sheet-import", "P", str(big_xlsx),
                  "--json", "--yes"))
    p = P.open(path, readonly=True)
    try:
        row = p.query_one(
            "SELECT v.value_text FROM attribute_values v "
            "JOIN attributes a ON a.id = v.attribute_id JOIN items i "
            "ON i.id = v.item_id WHERE a.name = 'Delta' AND i.name = 'Big'")
        assert row["value_text"] == "-9007199254740993"
    finally:
        p.close()


def test_multiselect_separator_roundtrip_all_formats(tmp_path):
    """Round-D P1-11: quoted multi-select encoding round-trips labels."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc
    path = tmp_path / "ms-sep.qlx"
    Project.create(path, "Multi separator").close()
    _json(_invoke(path, "classification", "create", "P", "--json"))
    _json(_invoke(path, "classification", "attr-add", "P", "Topics",
                  "--type", "multi_select", "--option", "A;B",
                  "--option", "A", "--option", "B", "--option", "C",
                  "--json"))
    _json(_invoke(path, "case", "create", "Ken", "--classification", "P",
                  "--set", "Topics=A;B|C", "--json"))

    def topics():
        p = P.open(path, readonly=True)
        try:
            rows = [r for r in p.query(
                "SELECT v.value_text FROM attribute_values v "
                "JOIN attributes a ON a.id = v.attribute_id JOIN items i "
                "ON i.id = v.item_id WHERE a.name = 'Topics' AND i.name = 'Ken' "
                "ORDER BY v.ordinal")]
            return [r["value_text"] for r in rows]
        finally:
            p.close()

    for ext in ("csv", "tsv", "xlsx"):
        out = tmp_path / f"ms.{ext}"
        args = ["classification", "sheet-export", "P", str(out)]
        if ext == "tsv":
            args += ["--format", "tsv"]
        _json(_invoke(path, *args, "--json"))
        _json(_invoke(path, "classification", "sheet-import", "P", str(out),
                      "--json", "--yes"))
        assert topics() == ["A;B", "C"], ext

    # Converse: selections A and B must not collapse into option "A; B".
    path2 = tmp_path / "ms-converse.qlx"
    Project.create(path2, "Converse").close()
    _json(_invoke(path2, "classification", "create", "P", "--json"))
    _json(_invoke(path2, "classification", "attr-add", "P", "Topics",
                  "--type", "multi_select", "--option", "A; B",
                  "--option", "A", "--option", "B", "--json"))
    _json(_invoke(path2, "case", "create", "Ken", "--classification", "P",
                  "--set", "Topics=A|B", "--json"))
    out2 = tmp_path / "ms-converse.csv"
    _json(_invoke(path2, "classification", "sheet-export", "P", str(out2),
                  "--json"))
    _json(_invoke(path2, "classification", "sheet-import", "P", str(out2),
                  "--json", "--yes"))
    p = P.open(path2, readonly=True)
    try:
        rows = [r["value_text"] for r in p.query(
            "SELECT v.value_text FROM attribute_values v "
            "JOIN attributes a ON a.id = v.attribute_id JOIN items i "
            "ON i.id = v.item_id WHERE a.name = 'Topics' AND i.name = 'Ken' "
            "ORDER BY v.ordinal")]
        assert rows == ["A", "B"]
    finally:
        p.close()


def test_sheet_preserves_at_text_and_whitespace(tmp_path):
    """Round-D P1-12: unchanged CSV/XLSX sheets do not mutate text/alias."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc
    path = tmp_path / "sheet-text.qlx"
    p = P.create(path, "Sheet text")
    try:
        cls = cases_svc.create_classification(p, "P")
        notes = cases_svc.create_attribute(p, cls["id"], "Notes",
                                           data_type="text")
        ken = cases_svc.create_case(p, "Ken", alias="@kenneth")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.assign(p, cls["id"], ken["id"])
        cases_svc.assign(p, cls["id"], tom["id"])
        cases_svc.set_value(p, notes["id"], ken["id"], "@home")
        cases_svc.set_value(p, notes["id"], tom["id"], "  indented  ")
    finally:
        p.close()
    for ext in ("csv", "xlsx"):
        out = tmp_path / f"text.{ext}"
        _json(_invoke(path, "classification", "sheet-export", "P", str(out),
                      "--json"))
        _json(_invoke(path, "classification", "sheet-import", "P", str(out),
                      "--json", "--yes"))
        p = P.open(path, readonly=True)
        try:
            def row_for(name):
                row = p.query_one(
                    "SELECT i.id, i.props, v.value_text FROM items i "
                    "JOIN attribute_values v ON v.item_id = i.id "
                    "JOIN attributes a ON a.id = v.attribute_id "
                    "WHERE i.type = 'case' AND i.name = ? AND a.name = 'Notes'",
                    (name,))
                props = json.loads(row["props"] or "{}")
                return props.get("alias"), row["value_text"]
            assert row_for("Ken") == ("@kenneth", "@home"), ext
            assert row_for("Tom") == (None, "  indented  "), ext
        finally:
            p.close()


def test_nonfinite_numbers_rejected(tmp_path):
    """Round-D P1-13: nan/inf/overflow number values are rejected."""
    import pytest
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc
    path = tmp_path / "nonfinite.qlx"
    p = P.create(path, "Nonfinite")
    try:
        cls = cases_svc.create_classification(p, "P")
        score = cases_svc.create_attribute(p, cls["id"], "Score",
                                           data_type="number")
        ken = cases_svc.create_case(p, "Ken")
        for bad in ("nan", "inf", "1e999"):
            with pytest.raises(ValueError):
                cases_svc.set_value(p, score["id"], ken["id"], bad)
        with pytest.raises(ValueError):
            cases_svc.set_value(p, score["id"], ken["id"], float("nan"))
        ids = (ken["id"],)
    finally:
        p.close()
    _json(_invoke(path, "case", "create", "Tom", "--classification", "P",
                  "--json"))
    for bad in ("nan", "inf", "1e999"):
        res = _invoke(path, "case", "set", "Tom", "Score", bad, "--json")
        assert res.exit_code == 1
        assert "invalid number" in json.loads(res.output)["error"]
    p = P.open(path, readonly=True)
    try:
        assert p.scalar("SELECT COUNT(*) FROM attribute_values") == 0
    finally:
        p.close()


def test_case_scope_excludes_other_cases_and_clips_chars(tmp_path):
    """Round-D P1-14: case scope limits objects and character ranges."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc

    def metrics(path, extra=()):
        out = {}
        for metric in ("references", "cases", "sources", "characters"):
            out[metric] = _json(_invoke(
                path, "crosstab", "--code", "Q", "--by-attribute", "G",
                "--metric", metric, *extra, "--json"))["cells"]
        return out

    path = tmp_path / "scope-refs.qlx"
    ken, tom, s, q, _g, _c = _seed_group_cases2(path)
    p = P.open(path)
    try:
        cases_svc.link_sources(p, ken, [s], link_kind="span",
                               spans=[{"start_x": 0, "length_x": 5}])
        cases_svc.link_sources(p, tom, [s], link_kind="span",
                               spans=[{"start_x": 5, "length_x": 5}])
    finally:
        p.close()
    _json(_invoke(path, "case", "code", "Ken", q, "--source", s, "--whole",
                  "--json"))
    got = metrics(path, ("--scope", "Ken"))
    assert got["references"] == [[1, 0]]
    assert got["cases"] == [[1, 0]]
    assert got["sources"] == [[1, 0]]
    assert got["characters"] == [[5, 0]]

    path = tmp_path / "scope-chars.qlx"
    ken, tom, s, q, _g, _c = _seed_group_cases2(path)
    p = P.open(path)
    try:
        cases_svc.link_sources(p, ken, [s], link_kind="span",
                               spans=[{"start_x": 0, "length_x": 3}])
        cases_svc.link_sources(p, tom, [s], link_kind="whole")
    finally:
        p.close()
    _json(_invoke(path, "case", "code", "Tom", q, "--source", s, "--whole",
                  "--json"))
    got = metrics(path, ("--scope", "Ken"))
    assert got["characters"] == [[3, 0]]
    assert got["references"] == [[1, 0]]
    assert got["cases"] == [[1, 0]]

    path = tmp_path / "scope-both.qlx"
    ken, tom, s, q, _g, _c = _seed_group_cases2(path, values=("A", "A"))
    p = P.open(path)
    try:
        cases_svc.link_sources(p, ken, [s], link_kind="whole")
        cases_svc.link_sources(p, tom, [s], link_kind="whole")
    finally:
        p.close()
    _json(_invoke(path, "case", "code", "Ken", q, "--source", s, "--whole",
                  "--json"))
    got = metrics(path, ("--scope", "Ken"))
    assert got["cases"] == [[1]]
    assert got["references"] == [[1]]
    assert got["sources"] == [[1]]


def test_saved_crosstab_drilldown_respects_case_scope(tmp_path):
    """Round-D P1-15: zero cells drill down to no out-of-scope evidence."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, matrices, queries
    path = tmp_path / "drill.qlx"
    ken, tom, s, q, _g, _c = _seed_group_cases2(path)
    p = P.open(path)
    try:
        cases_svc.link_sources(p, ken, [s], link_kind="span",
                               spans=[{"start_x": 0, "length_x": 5}])
        cases_svc.link_sources(p, tom, [s], link_kind="span",
                               spans=[{"start_x": 5, "length_x": 5}])
    finally:
        p.close()
    _json(_invoke(path, "case", "code", "Tom", q, "--source", s,
                  "--range", "6:10", "--json"))
    saved = _json(_invoke(path, "crosstab", "--code", q,
                          "--by-attribute", "G", "--scope", "Ken",
                          "--metric", "references", "--save", "M",
                          "--json"))
    assert saved["cells"] == [[0, 0]]
    p = P.open(path, readonly=True)
    try:
        cfg = matrices.get(p, saved["id"])["config"]
        drill = queries.matrix_cell_references(
            p, cfg["rows"], cfg["columns"], 0, 1,
            scope_ids=cfg["scope_ids"])
        assert drill["contributing_references"] == 0
        assert drill["references"] == []
    finally:
        p.close()


def test_imported_row_region_and_multirow_metrics(tmp_path):
    """Round-D P1-16: imported row/region and multirow evidence agree."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, sources
    from qualix.db import utcnow

    def metrics(path, extra=()):
        return {m: _json(_invoke(
            path, "crosstab", "--code", "Q", "--by-attribute", "G",
            "--metric", m, *extra, "--json"))["cells"]
            for m in ("references", "cases", "sources", "characters")}

    # (a) Imported row case-target reference allows coding the same cell.
    path = tmp_path / "row-ref.qlx"
    ken, tom, s, q, _g, _c = _seed_group_cases2(path)
    p = P.open(path)
    try:
        now = utcnow()
        p.execute(
            "INSERT INTO coding_references (id, code_id, source_id, ref_type, "
            "start_x, length_x, start_y, length_y, start_z, created_at, "
            "modified_at) VALUES ('d', ?, ?, 'rows', 0, 1, 1, 1, 0, ?, ?)",
            (ken, s, now, now))
        p.commit()
    finally:
        p.close()
    res = _json(_invoke(path, "case", "code", "Ken", q, "--source", s,
                        "--row", "1", "--col", "0", "--json"))
    assert res["reference"]["start_y"] == 1
    got = metrics(path)
    assert got == {"references": [[1, 0]], "cases": [[1, 0]],
                   "sources": [[1, 0]], "characters": [[1, 0]]}

    # (b) Region-bound imported case-target ref binds CLI coding to region.
    path = tmp_path / "region-ref.qlx"
    ken, tom, s, q, _g, _c = _seed_group_cases2(path)
    p = P.open(path)
    try:
        reg = sources.add_region(p, s, "0123", start_x=0, length_x=4)["id"]
        now = utcnow()
        p.execute(
            "INSERT INTO coding_references (id, code_id, source_id, ref_type, "
            "region_id, start_x, length_x, created_at, modified_at) "
            "VALUES ('direct', ?, ?, 'coding', ?, 0, 4, ?, ?)",
            (tom, s, reg, now, now))
        p.commit()
    finally:
        p.close()
    coded = _json(_invoke(path, "case", "code", "Tom", q, "--source", s,
                          "--range", "0:4", "--json"))
    assert coded["reference"]["region_id"] == reg
    got = metrics(path)
    assert got["references"] == [[0, 1]]
    assert got["cases"] == [[0, 1]]
    assert got["sources"] == [[0, 1]]
    assert got["characters"] == [[0, 4]]
    outside = _invoke(path, "case", "code", "Tom", q, "--source", s,
                      "--range", "5:9", "--json")
    assert outside.exit_code == 1

    # (c) Row attachment matching a multirow reference in sources/chars.
    path = tmp_path / "multirow.qlx"
    ken, tom, s, q, _g, _c = _seed_group_cases2(path)
    p = P.open(path)
    try:
        cases_svc.link_sources(p, ken, [s], link_kind="row",
                               rows=[{"start_y": 1, "length_y": 1}])
        coding.assign_reference(p, q, s, 0, 1, ref_type="rows",
                                start_y=0, length_y=2)
    finally:
        p.close()
    expected = {"references": [[1, 0]], "cases": [[1, 0]],
                "sources": [[1, 0]], "characters": [[1, 0]]}
    assert metrics(path) == expected
    assert metrics(path, ("--scope", "Ken")) == expected

    # (d) Region-bound row evidence does not match a plain row attachment.
    path = tmp_path / "region-row.qlx"
    ken, tom, s, q, _g, _c = _seed_group_cases2(path)
    p = P.open(path)
    try:
        cases_svc.link_sources(p, ken, [s], link_kind="row",
                               rows=[{"start_y": 1, "length_y": 1}])
        reg = sources.add_region(p, s, "0123", start_x=0, length_x=4)["id"]
        coding.assign_reference(p, q, s, 0, 4, region_id=reg,
                                start_y=1, length_y=1)
    finally:
        p.close()
    got = metrics(path)
    assert all(v == [[0, 0]] for v in got.values())


def test_compare_and_crosstab_reference_identity_agree(tmp_path):
    """Round-D P1-17: compare references counts distinct ref identities."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, matrices
    path = tmp_path / "compare-refs.qlx"
    ken, tom, s, q, _g, _c = _seed_group_cases2(path)
    p = P.open(path)
    try:
        cases_svc.link_sources(p, ken, [s], link_kind="whole")
        coding.assign_reference(p, q, s, 0, 5)
        coding.assign_reference(p, q, s, 3, 5)
    finally:
        p.close()
    ct = _json(_invoke(path, "crosstab", "--code", q,
                       "--by-attribute", "G", "--metric", "references",
                       "--json"))
    assert ct["cells"] == [[2, 0]]
    comp = _json(_invoke(
        path, "compare", "--rows-json", '[{"code": "Q"}]',
        "--columns-json", '[{"attribute": "G", "value": "A"}]',
        "--metric", "references", "--json"))
    assert comp["cells"] == [[2]]
    saved = _json(_invoke(
        path, "compare", "--rows-json", '[{"code": "Q"}]',
        "--columns-json", '[{"attribute": "G", "value": "A"}]',
        "--metric", "references", "--save", "Cmp", "--json"))
    p = P.open(path, readonly=True)
    try:
        rr = matrices.rerun(p, saved["id"])
        assert rr["recomputed"]["cells"] == [[2]]
        assert rr["up_to_date"] is True
    finally:
        p.close()


def test_multi_source_merge_refreshes_saved_crosstab_once(tmp_path):
    """Round-D P1-18: multi-source merge refreshes saved matrices last."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, matrices, sources
    path = tmp_path / "multi-merge.qlx"
    ken, tom, una, s, q, _g, _c = _seed_group_cases2(
        path, values=("A", "A", "A"), names=("Ken", "Tom", "Una"))
    p = P.open(path)
    try:
        s1 = sources.add_text(p, "S1", "first source")["item_id"]
        s2 = sources.add_text(p, "S2", "second source")["item_id"]
        cases_svc.link_sources(p, tom, [s1], link_kind="whole")
        coding.assign_reference(p, q, s1, 0, 2)
        cases_svc.link_sources(p, una, [s2], link_kind="whole")
        coding.assign_reference(p, q, s2, 0, 2)
    finally:
        p.close()
    saved = _json(_invoke(path, "crosstab", "--code", q,
                          "--by-attribute", "G", "--scope", "Tom",
                          "--metric", "references", "--save", "M",
                          "--json"))
    assert saved["cells"] == [[1]]
    merged = _json(_invoke(path, "case", "merge", "Ken", "Tom", "Una",
                           "--yes", "--json"))
    assert merged["merged"] == 2
    assert merged["matrices_rewritten"] == 1
    p = P.open(path, readonly=True)
    try:
        rr = matrices.rerun(p, saved["id"])
        assert rr["stored"]["cells"] == rr["recomputed"]["cells"] == [[2]]
        assert rr["up_to_date"] is True
        assert rr["config"]["scope_ids"] == [ken]
    finally:
        p.close()
    assert _invoke(path, "undo").exit_code == 0
    p = P.open(path, readonly=True)
    try:
        assert matrices.rerun(p, saved["id"])["up_to_date"] is True
    finally:
        p.close()
    assert _invoke(path, "redo").exit_code == 0
    p = P.open(path, readonly=True)
    try:
        rr = matrices.rerun(p, saved["id"])
        assert rr["stored"]["cells"] == rr["recomputed"]["cells"] == [[2]]
        assert rr["up_to_date"] is True
    finally:
        p.close()


def test_unrelated_merge_keeps_duplicate_matrix_rows(tmp_path):
    """Round-D P1-19: unrelated merge leaves duplicate rows/labels intact."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, matrices, sources
    path = tmp_path / "unrelated-merge.qlx"
    ken, tom, una, s, q, _g, _c = _seed_group_cases2(
        path, values=("A", "B", None), names=("Ken", "Tom", "Una"))
    p = P.open(path)
    try:
        cases_svc.link_sources(p, ken, [s], link_kind="whole")
        coding.assign_reference(p, q, s, 0, 5)
        coding.create_code(p, "R")
    finally:
        p.close()
    saved = _json(_invoke(
        path, "crosstab", "--code", "Q", "--code", "Q", "--code", "R",
        "--by-attribute", "G", "--save", "M", "--json"))
    assert saved["rows"] == ["Q", "Q", "R"]
    assert saved["cells"] == [[1, 0], [1, 0], [0, 0]]
    merged = _json(_invoke(path, "case", "merge", "Tom", "Una", "--yes",
                           "--json"))
    assert merged["matrices_rewritten"] == 0
    p = P.open(path, readonly=True)
    try:
        mat = matrices.get(p, saved["id"])
        assert mat["data"]["rows"] == ["Q", "Q", "R"]
        assert mat["data"]["cells"] == [[1, 0], [1, 0], [0, 0]]
        rr = matrices.rerun(p, saved["id"])
        assert rr["recomputed"]["cells"] == [[1, 0], [1, 0], [0, 0]]
        assert rr["up_to_date"] is True
    finally:
        p.close()


def _survey_plan(diag_type="text", diag_choices=None):
    col = {"ordinal": 1, "role": "classifying", "data_type": diag_type}
    if diag_choices is not None:
        col["choices"] = list(diag_choices)
    return {
        "name": "Survey", "layout": "per_response", "id_column": 0,
        "classification": {"name": "Respondents", "kind": "case"},
        "columns": [
            {"ordinal": 0, "role": "classifying", "data_type": "text"},
            col,
            {"ordinal": 2, "role": "codable", "data_type": "text"},
        ],
    }


def _survey_setup(path, data=None, plan=None):
    from qualix.db import Project as P
    from qualix.services import datasets, sources
    p = P.create(path, "Survey")
    data = data or (b"ID,Diagnosis,Comment\nAnn,confidential,answer one\n"
                    b"Bea,healthy,answer two\n")
    ds = datasets.import_survey(p, data, "survey.csv", plan or _survey_plan(),
                                expected_privacy_revision=0)
    anchor = ds["dataset"]["source_id"]
    rows = datasets.get_dataset(p, anchor)["rows"]
    return p, anchor, rows


def _diag_values(p):
    return [dict(r) for r in p.query(
        "SELECT i.name AS case_name, v.value_text FROM attribute_values v "
        "JOIN items i ON i.id = v.item_id JOIN attributes a "
        "ON a.id = v.attribute_id WHERE a.name = 'Diagnosis' "
        "ORDER BY i.name, v.ordinal")]


def _diagnosis_confidential_count(p):
    return int(p.scalar(
        "SELECT COUNT(*) FROM attribute_values v JOIN attributes a "
        "ON a.id = v.attribute_id WHERE a.name = 'Diagnosis' "
        "AND v.value_text = 'confidential'") or 0)


def test_survey_withdrawal_scrubs_audit_log_and_merged_identities(tmp_path):
    """Round-E P0-1: merge/split copies leave no audit or identity residue."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, privacy

    for scenario in ("merge", "split"):
        path = tmp_path / f"survey-{scenario}.qlx"
        p, anchor, rows = _survey_setup(path)
        ann_id = rows[0]["case_id"]
        resp = rows[0]["source_id"]
        cases_svc.update_case(p, ann_id, alias="Annie")
        cases_svc.create_case(p, "Ken")
        p.close()
        if scenario == "merge":
            _json(_invoke(path, "case", "merge", "Ken", "Ann", "--yes",
                          "--json"))
        else:
            _json(_invoke(path, "case", "split", "Ann", "--name", "New",
                          "--json"))
        p = P.open(path)
        try:
            consent = privacy.create_consent(
                p, participant_code="AnnC", purposes=["analysis"],
                source_ids=[resp])
            privacy.withdraw_consent(p, consent["id"])
            leaked_events = int(p.scalar(
                "SELECT COUNT(*) FROM event_log WHERE detail LIKE "
                "'%confidential%'") or 0)
            assert leaked_events == 0, scenario
            assert _diagnosis_confidential_count(p) == 0, scenario
            for row in p.query("SELECT props FROM items WHERE type = 'case'"):
                props = row["props"] or ""
                assert "Ann" not in props and "Annie" not in props, (
                    scenario, props)
        finally:
            p.close()


def test_resaving_survey_value_preserves_withdrawal_provenance(tmp_path):
    """Round-E P0-2: case set replacement keeps survey row provenance."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, privacy

    def run_case(label, mutate):
        path = tmp_path / f"resave-{label}.qlx"
        p, _anchor, rows = _survey_setup(path)
        resp = rows[0]["source_id"]
        cases_svc.create_case(p, "Ken")
        p.close()
        mutate(path)
        p = P.open(path)
        try:
            assert _diagnosis_confidential_count(p) >= 1
            consent = privacy.create_consent(
                p, participant_code="AnnC", purposes=["analysis"],
                source_ids=[resp])
            privacy.withdraw_consent(p, consent["id"])
            assert _diagnosis_confidential_count(p) == 0, label
        finally:
            p.close()

    def merged(path):
        _json(_invoke(path, "case", "merge", "Ken", "Ann", "--yes", "--json"))
        _json(_invoke(path, "case", "set", "Ken", "Diagnosis",
                      "confidential", "--json"))

    def direct(path):
        _json(_invoke(path, "case", "set", "Ann", "Diagnosis",
                      "confidential", "--json"))

    def split(path):
        _json(_invoke(path, "case", "split", "Ann", "--name", "New",
                      "--json"))
        _json(_invoke(path, "case", "set", "New", "Diagnosis",
                      "confidential", "--json"))

    run_case("merged", merged)
    run_case("direct", direct)
    run_case("split", split)


def test_reference_only_case_sharing_withdrawal_purges_case(tmp_path):
    """Round-E P0-3: reference-only sharing attachment follows withdrawal."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, privacy, sources
    path = tmp_path / "ref-share.qlx"
    p = P.create(path, "Reference share")
    try:
        cls = cases_svc.create_classification(p, "P")
        diag = cases_svc.create_attribute(p, cls["id"], "Diagnosis",
                                          data_type="text")
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.assign(p, cls["id"], ken["id"])
        cases_svc.assign(p, cls["id"], tom["id"])
        cases_svc.set_value(p, diag["id"], tom["id"], "confidential")
        src = sources.add_text(p, "S", "0123456789")
        now = "2026-01-01T00:00:00Z"
        p.execute(
            "INSERT INTO coding_references (id, code_id, source_id, ref_type, "
            "start_x, length_x, created_at, modified_at) VALUES ('d', ?, ?, "
            "'coding', 0, 4, ?, ?)", (tom["id"], src["item_id"], now, now))
        p.commit()
        consent = privacy.create_consent(
            p, participant_code="T01", purposes=["sharing"],
            source_ids=[src["item_id"]])
        consent_id = consent["id"]
    finally:
        p.close()
    _json(_invoke(path, "case", "merge", "Ken", "Tom", "--yes", "--json"))
    out = tmp_path / "shared.csv"
    _json(_invoke(path, "classification", "sheet-export", "P", str(out),
                  "--redaction", "consented", "--json"))
    assert "confidential" in out.read_text(encoding="utf-8-sig")
    p = P.open(path)
    try:
        privacy.withdraw_consent(p, consent_id)
        assert _diagnosis_confidential_count(p) == 0
        names = [r["name"] for r in p.query(
            "SELECT name FROM items WHERE type = 'case'")]
        assert "Ken" not in names and "Tom" not in names
    finally:
        p.close()


def test_split_copies_follow_source_consent_withdrawal(tmp_path):
    """Round-E P0-4: split copies kept within source-consent withdrawal."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, privacy, sources

    def scenario(label, args):
        path = tmp_path / f"split-consent-{label}.qlx"
        p = P.create(path, label)
        cls = cases_svc.create_classification(p, "P")
        diag = cases_svc.create_attribute(p, cls["id"], "Diagnosis",
                                          data_type="text")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.assign(p, cls["id"], tom["id"])
        cases_svc.set_value(p, diag["id"], tom["id"], "confidential")
        src = sources.add_text(p, "S", "consented source")
        cases_svc.link_sources(p, tom["id"], [src["item_id"]],
                               link_kind="whole")
        grant = privacy.create_consent(
            p, participant_code="T02", purposes=["sharing"],
            source_ids=[src["item_id"]])
        src_id, grant_id = src["item_id"], grant["id"]
        p.close()
        if args == "none":
            pass
        elif args == "no-source":
            _json(_invoke(path, "case", "split", "Tom", "--name", "New",
                          "--json"))
        else:
            _json(_invoke(path, "case", "split", "Tom", "--name", "New",
                          "--source", src_id, "--json"))
        p = P.open(path)
        try:
            privacy.withdraw_consent(p, grant_id)
            assert _diagnosis_confidential_count(p) == 0, label
        finally:
            p.close()

    scenario("control", "none")
    scenario("split-no-source", "no-source")
    scenario("split-move", "split-move")


def test_unlink_blocks_reactivating_ignored_legacy_consent(tmp_path):
    """Round-E P0-5: ordinary unlink cannot reactivate ignored consent."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, privacy, relations, sources
    path = tmp_path / "unlink-legacy.qlx"
    p = P.create(path, "Unlink legacy")
    try:
        cls = cases_svc.create_classification(p, "P")
        diag = cases_svc.create_attribute(p, cls["id"], "Diagnosis",
                                          data_type="text")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.assign(p, cls["id"], tom["id"])
        cases_svc.set_value(p, diag["id"], tom["id"], "confidential")
        s = sources.add_text(p, "S", "plain source")
        r = sources.add_text(p, "R", "consented legacy source")
        cases_svc.link_sources(p, tom["id"], [s["item_id"]],
                               link_kind="whole")
        relations.create_relationship(p, tom["id"], r["item_id"])
        privacy.create_consent(p, participant_code="SH2",
                               purposes=["sharing"],
                               source_ids=[r["item_id"]])
    finally:
        p.close()
    before = tmp_path / "before.csv"
    _json(_invoke(path, "classification", "sheet-export", "P", str(before),
                  "--redaction", "consented", "--json"))
    assert len(before.read_text(encoding="utf-8-sig").strip().splitlines()) == 1
    res = _invoke(path, "case", "unlink", "Tom", "S", "--json")
    assert res.exit_code == 1
    assert "reactivate" in json.loads(res.output)["error"]
    after = tmp_path / "after.csv"
    _json(_invoke(path, "classification", "sheet-export", "P", str(after),
                  "--redaction", "consented", "--json"))
    text = after.read_text(encoding="utf-8-sig")
    assert len(text.strip().splitlines()) == 1
    assert "confidential" not in text


def test_general_masked_exports_mask_merged_identities(tmp_path):
    """Round-E P0-6: masked exports/framework text keep hiding merged names."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, exports, framework

    def masked_payload(path):
        p = P.open(path, readonly=True)
        try:
            data = exports.build_export_data(
                p, config={"redaction": "masked",
                           "blocks": ["cases", "frameworks"]})
            return data if isinstance(data, str) else json.dumps(data, default=str)
        finally:
            p.close()

    path = tmp_path / "mask-general.qlx"
    p = P.create(path, "Mask general")
    try:
        cls = cases_svc.create_classification(p, "P")
        g = cases_svc.create_attribute(p, cls["id"], "G",
                                       data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, g["id"], opt)
        notes = cases_svc.create_attribute(p, cls["id"], "Notes",
                                            data_type="text")
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.assign(p, cls["id"], ken["id"])
        cases_svc.assign(p, cls["id"], tom["id"])
        cases_svc.set_value(p, g["id"], ken["id"], "A")
        cases_svc.set_value(p, g["id"], tom["id"], "B")
        cases_svc.update_case(p, tom["id"], alias="Tommy")
        cases_svc.set_value(p, notes["id"], tom["id"],
                            "Tom aka Tommy had surgery")
        q = coding.create_code(p, "Q")
        fw = framework.create(p, "FW", row_ids=[ken["id"], tom["id"]],
                              column_ids=[q["id"]])
        framework.set_summary(p, fw["item_id"], ken["id"], q["id"],
                              "Ken note")
        framework.set_summary(p, fw["item_id"], tom["id"], q["id"],
                              "Tom said this")
    finally:
        p.close()
    before = masked_payload(path)
    assert "Tom" not in before and "Tommy" not in before
    _json(_invoke(path, "case", "merge", "Ken", "Tom", "--yes", "--json"))
    after = masked_payload(path)
    assert "Tom" not in after and "Tommy" not in after
    assert "had surgery" in after


def test_chained_merges_and_split_delete_keep_masking_identities(tmp_path):
    """Round-E P0-7: nested merges and split-then-delete retain identities."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, privacy

    # Chained merges: Una <- Ken (which already absorbed Tom).
    path = tmp_path / "chain.qlx"
    p = P.create(path, "Chain")
    try:
        cls = cases_svc.create_classification(p, "P")
        g = cases_svc.create_attribute(p, cls["id"], "G",
                                       data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, g["id"], opt)
        notes = cases_svc.create_attribute(p, cls["id"], "Notes",
                                            data_type="text")
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        una = cases_svc.create_case(p, "Una")
        for c in (ken, tom, una):
            cases_svc.assign(p, cls["id"], c["id"])
        cases_svc.set_value(p, g["id"], ken["id"], "A")
        cases_svc.set_value(p, g["id"], tom["id"], "B")
        cases_svc.set_value(p, g["id"], una["id"], "A")
        cases_svc.update_case(p, tom["id"], alias="Tommy")
        cases_svc.set_value(p, notes["id"], tom["id"],
                            "Tom aka Tommy had surgery")
        sh = privacy.create_consent(p, participant_code="K01",
                                    purposes=["sharing"])
        privacy.link_cases(p, sh["id"], [una["id"]])
    finally:
        p.close()
    _json(_invoke(path, "case", "merge", "Ken", "Tom", "--yes", "--json"))
    _json(_invoke(path, "case", "merge", "Una", "Ken", "--yes", "--json"))
    for redaction in ("masked", "consented"):
        out = tmp_path / f"chain-{redaction}.csv"
        _json(_invoke(path, "classification", "sheet-export", "P", str(out),
                      "--redaction", redaction, "--json"))
        text = out.read_text(encoding="utf-8-sig")
        assert "Tom" not in text and "Tommy" not in text
        assert "had surgery" in text
    assert _invoke(path, "undo").exit_code == 0
    undo_out = tmp_path / "chain-undo.csv"
    _json(_invoke(path, "classification", "sheet-export", "P", str(undo_out),
                  "--redaction", "masked", "--json"))
    assert "Tommy" not in undo_out.read_text(encoding="utf-8-sig")
    assert _invoke(path, "redo").exit_code == 0
    redo_out = tmp_path / "chain-redo.csv"
    _json(_invoke(path, "classification", "sheet-export", "P", str(redo_out),
                  "--redaction", "masked", "--json"))
    redo_text = redo_out.read_text(encoding="utf-8-sig")
    assert "Tom" not in redo_text and "Tommy" not in redo_text

    # Split then delete the original owner.
    path2 = tmp_path / "split-delete.qlx"
    p = P.create(path2, "Split delete")
    try:
        cls = cases_svc.create_classification(p, "P")
        g = cases_svc.create_attribute(p, cls["id"], "G",
                                       data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, g["id"], opt)
        notes = cases_svc.create_attribute(p, cls["id"], "Notes",
                                            data_type="text")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.assign(p, cls["id"], tom["id"])
        cases_svc.set_value(p, g["id"], tom["id"], "B")
        cases_svc.update_case(p, tom["id"], alias="Tommy")
        cases_svc.set_value(p, notes["id"], tom["id"],
                            "Tom aka Tommy had surgery")
    finally:
        p.close()
    _json(_invoke(path2, "case", "split", "Tom", "--name", "New", "--json"))
    _json(_invoke(path2, "case", "delete", "Tom", "--yes", "--json"))
    out2 = tmp_path / "split-delete.csv"
    _json(_invoke(path2, "classification", "sheet-export", "P", str(out2),
                  "--redaction", "masked", "--json"))
    text2 = out2.read_text(encoding="utf-8-sig")
    assert "Tom" not in text2 and "Tommy" not in text2
    assert "had surgery" in text2


def test_sheet_reimport_maps_multiselect_provenance_per_value(tmp_path):
    """Round-E P1-8: unchanged re-import keeps each selection's provenance."""
    from qualix.db import Project as P
    from qualix.services import privacy
    plan = _survey_plan("multi_select", ["confidential", "healthy"])
    path = tmp_path / "ms-survey.qlx"
    p, _anchor, rows = _survey_setup(path, plan=plan)
    resp = rows[0]["source_id"]
    p.close()
    _json(_invoke(path, "case", "merge", "Bea", "Ann", "--yes", "--json"))
    out = tmp_path / "ms-out.csv"
    _json(_invoke(path, "classification", "sheet-export", "Respondents",
                  str(out), "--json"))
    _json(_invoke(path, "classification", "sheet-import", "Respondents",
                  str(out), "--json", "--yes"))
    p = P.open(path)
    try:
        before = _diag_values(p)
        assert sorted(r["value_text"] for r in before) == [
            "confidential", "healthy"]
        consent = privacy.create_consent(
            p, participant_code="AnnC", purposes=["analysis"],
            source_ids=[resp])
        privacy.withdraw_consent(p, consent["id"])
        after = _diag_values(p)
        assert [r["value_text"] for r in after] == ["healthy"]
    finally:
        p.close()


def test_merge_transfers_survey_row_case_mapping(tmp_path):
    """Round-E P1-9: respondent dataset rows follow the merged case."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, datasets
    path = tmp_path / "survey-map.qlx"
    p, anchor, rows = _survey_setup(path)
    ann_id = rows[0]["case_id"]
    ken = cases_svc.create_case(p, "Ken")
    ken_id = ken["id"]
    p.close()
    _json(_invoke(path, "case", "merge", "Ken", "Ann", "--yes", "--json"))
    p = P.open(path, readonly=True)
    try:
        assert datasets.get_dataset(p, anchor)["rows"][0]["case_id"] == ken_id
    finally:
        p.close()
    assert _invoke(path, "undo").exit_code == 0
    p = P.open(path, readonly=True)
    try:
        assert datasets.get_dataset(p, anchor)["rows"][0]["case_id"] == ann_id
    finally:
        p.close()
    assert _invoke(path, "redo").exit_code == 0
    p = P.open(path, readonly=True)
    try:
        assert datasets.get_dataset(p, anchor)["rows"][0]["case_id"] == ken_id
    finally:
        p.close()


def test_split_rejects_explicitly_linked_hierarchy_source(tmp_path):
    """Round-E P1-10: splitting a hierarchy source cannot broaden the case."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, sources
    path = tmp_path / "hierarchy-split.qlx"
    p = P.create(path, "Hierarchy split")
    try:
        q = coding.create_code(p, "Q")["id"]
        cls = cases_svc.create_classification(p, "P")
        g = cases_svc.create_attribute(p, cls["id"], "G",
                                       data_type="single_select")
        cases_svc.add_attribute_option(p, g["id"], "A")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, g["id"], tom["id"], "A")
        child = sources.add_text(p, "S", "0123456789",
                                 parent_id=tom["id"])["item_id"]
        cases_svc.link_sources(p, tom["id"], [child], link_kind="span",
                               spans=[{"start_x": 0, "length_x": 3}])
    finally:
        p.close()
    first = _invoke(path, "case", "code", "Tom", q, "--source", child,
                    "--range", "6:10", "--json")
    assert first.exit_code == 1
    split = _invoke(path, "case", "split", "Tom", "--name", "New",
                    "--source", child, "--json")
    assert split.exit_code == 1
    assert "hierarchy" in json.loads(split.output)["error"]
    second = _invoke(path, "case", "code", "Tom", q, "--source", child,
                     "--range", "6:10", "--json")
    assert second.exit_code == 1


def test_csv_sheet_roundtrip_preserves_legitimate_apostrophes(tmp_path):
    """Round-E P1-11: genuine leading apostrophes survive CSV round-trips."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc
    path = tmp_path / "apostrophes.qlx"
    Project.create(path, "Apostrophes").close()
    _json(_invoke(path, "classification", "create", "P", "--json"))
    _json(_invoke(path, "classification", "attr-add", "P", "Tag",
                  "--type", "single_select", "--option", "'@home",
                  "--option", "@home", "--json"))
    _json(_invoke(path, "classification", "attr-add", "P", "Notes",
                  "--type", "text", "--json"))
    p = P.open(path)
    try:
        cls = cases_svc.create_classification(p, "P2")
        tag_id = [r["id"] for r in p.query(
            "SELECT id FROM attributes WHERE name = 'Tag'")][0]
        notes_id = [r["id"] for r in p.query(
            "SELECT id FROM attributes WHERE name = 'Notes'")][0]
        ken = cases_svc.create_case(p, "Ken", alias="'@kenneth")
        tom = cases_svc.create_case(p, "Tom")
        una = cases_svc.create_case(p, "Una")
        cases_svc.set_value(p, tag_id, ken["id"], "'@home")
        cases_svc.set_value(p, notes_id, ken["id"], "'=abc")
        cases_svc.set_value(p, notes_id, tom["id"], "'-7")
        cases_svc.set_value(p, notes_id, una["id"], "'+foo")
    finally:
        p.close()
    out = tmp_path / "apostrophes.csv"
    _json(_invoke(path, "classification", "sheet-export", "P", str(out),
                  "--json"))
    _json(_invoke(path, "classification", "sheet-import", "P", str(out),
                  "--json", "--yes"))
    p = P.open(path, readonly=True)
    try:
        def values(name):
            row = p.query_one("SELECT id, props FROM items WHERE name = ?",
                              (name,))
            attrs = {r["attribute_name"]: r["value_text"]
                     for r in cases_svc.values_for_item(p, row["id"])}
            return json.loads(row["props"] or "{}").get("alias"), attrs
        assert values("Ken") == ("'@kenneth",
                                 {"Tag": "'@home", "Notes": "'=abc"})
        assert values("Tom")[1] == {"Notes": "'-7"}
        assert values("Una")[1] == {"Notes": "'+foo"}
    finally:
        p.close()


def test_case_scope_clips_code_and_file_attribute_comparisons(tmp_path):
    """Round-E P1-12: scoped comparisons and drill-down clip to case spans."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, matrices, queries, sources
    path = tmp_path / "scope-clip.qlx"
    p = P.create(path, "Scope clip")
    try:
        q = coding.create_code(p, "Q")["id"]
        r_code = coding.create_code(p, "R")["id"]
        s = sources.add_text(p, "S", "0123456789")["item_id"]
        cls = cases_svc.create_classification(p, "P")
        g = cases_svc.create_attribute(p, cls["id"], "G",
                                       data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, g["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, g["id"], ken["id"], "A")
        cases_svc.set_value(p, g["id"], tom["id"], "B")
        cases_svc.link_sources(p, ken["id"], [s], link_kind="span",
                               spans=[{"start_x": 0, "length_x": 3}])
        coding.assign_reference(p, q, s, 0, 10)
        coding.assign_reference(p, r_code, s, 1, 9)
    finally:
        p.close()
    saved = _json(_invoke(
        path, "compare", "--rows-json", '[{"code": "Q"}]',
        "--columns-json", '[{"code": "R"}]', "--scope", "Ken",
        "--metric", "characters", "--save", "M", "--json"))
    assert saved["cells"] == [[2]]
    p = P.open(path, readonly=True)
    try:
        cfg = matrices.get(p, saved["id"])["config"]
        drill = queries.matrix_cell_references(
            p, cfg["rows"], cfg["columns"], 0, 0, scope_ids=cfg["scope_ids"])
        texts = {ref["coded_text"] for ref in drill["references"]}
        assert texts == {"12"}
    finally:
        p.close()

    # File-classification attribute on the source uses the same clipping.
    path2 = tmp_path / "scope-file.qlx"
    p = P.create(path2, "Scope file")
    try:
        q = coding.create_code(p, "Q")["id"]
        s = sources.add_text(p, "S", "0123456789")["item_id"]
        fcls = cases_svc.create_classification(p, "Files", kind="file")
        fattr = cases_svc.create_attribute(p, fcls["id"], "Kind",
                                           data_type="text")
        cases_svc.set_value(p, fattr["id"], s, "Interview")
        cls = cases_svc.create_classification(p, "P")
        g = cases_svc.create_attribute(p, cls["id"], "G",
                                       data_type="single_select")
        cases_svc.add_attribute_option(p, g["id"], "A")
        ken = cases_svc.create_case(p, "Ken")
        cases_svc.set_value(p, g["id"], ken["id"], "A")
        cases_svc.link_sources(p, ken["id"], [s], link_kind="span",
                               spans=[{"start_x": 0, "length_x": 3}])
        coding.assign_reference(p, q, s, 0, 10)
    finally:
        p.close()
    cells = _json(_invoke(path2, "crosstab", "--code", q,
                          "--by-attribute", "Kind", "--scope", "Ken",
                          "--metric", "characters", "--save", "F",
                          "--json"))
    assert cells["cells"] == [[3]]
    p = P.open(path2, readonly=True)
    try:
        cfg = matrices.get(p, cells["id"])["config"]
        drill = queries.matrix_cell_references(
            p, cfg["rows"], cfg["columns"], 0, 0, scope_ids=cfg["scope_ids"])
        assert {ref["coded_text"] for ref in drill["references"]} == {"012"}
    finally:
        p.close()


def test_combined_case_and_source_scopes_keep_both(tmp_path):
    """Round-E P1-13: adding a case scope keeps explicitly scoped sources."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, sources
    path = tmp_path / "scope-combined.qlx"
    p = P.create(path, "Combined scopes")
    try:
        q = coding.create_code(p, "Q")["id"]
        s = sources.add_text(p, "S", "0123456789")["item_id"]
        t = sources.add_text(p, "T", "abcdefghij")["item_id"]
        cls = cases_svc.create_classification(p, "P")
        g = cases_svc.create_attribute(p, cls["id"], "G",
                                       data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, g["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, g["id"], ken["id"], "A")
        cases_svc.set_value(p, g["id"], tom["id"], "B")
        cases_svc.link_sources(p, ken["id"], [s], link_kind="whole")
        cases_svc.link_sources(p, tom["id"], [t], link_kind="whole")
        coding.assign_reference(p, q, s, 0, 5)
        coding.assign_reference(p, q, t, 0, 5)
    finally:
        p.close()

    def crosstab(scope_args, metric):
        return _json(_invoke(
            path, "crosstab", "--code", q, "--by-attribute", "G",
            "--metric", metric, *scope_args, "--json"))["cells"]

    assert crosstab(("--scope", "T"), "references") == [[0, 1]]
    assert crosstab(("--scope", "T", "--scope", "Ken"),
                    "references") == [[1, 1]]
    assert crosstab(("--scope", "Ken", "--scope", "Tom"),
                    "references") == [[1, 1]]
    for metric in ("cases", "sources"):
        assert crosstab(("--scope", "T", "--scope", "Ken"), metric) == [[1, 1]]
    assert crosstab(("--scope", "T", "--scope", "Ken"),
                    "characters") == [[5, 5]]


def test_set_scope_preserves_case_attachment_restrictions(tmp_path):
    """Round-E P1-14: a static set of cases stays attachment-scoped."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, matrices, queries, sources
    path = tmp_path / "scope-set.qlx"
    p = P.create(path, "Set scope")
    try:
        q = coding.create_code(p, "Q")["id"]
        s = sources.add_text(p, "S", "0123456789")["item_id"]
        cls = cases_svc.create_classification(p, "P")
        g = cases_svc.create_attribute(p, cls["id"], "G",
                                       data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, g["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, g["id"], ken["id"], "A")
        cases_svc.set_value(p, g["id"], tom["id"], "B")
        cases_svc.link_sources(p, ken["id"], [s], link_kind="span",
                               spans=[{"start_x": 0, "length_x": 5}])
        cases_svc.link_sources(p, tom["id"], [s], link_kind="span",
                               spans=[{"start_x": 5, "length_x": 5}])
        coding.assign_reference(p, q, s, 6, 4)
        p.execute("INSERT INTO items(id, type, subtype, name, "
                  "hierarchical_name, created_at, modified_at) "
                  "VALUES ('only-ken', 'set', 'static', 'OnlyKen', "
                  "'OnlyKen', '2026-01-01T00:00:00Z', "
                  "'2026-01-01T00:00:00Z')")
        p.execute(
            "INSERT INTO sets(item_id, kind, criteria, modified_at) "
            "VALUES ('only-ken', 'static', '{}', '2026-01-01T00:00:00Z')")
        p.execute("INSERT INTO set_members(set_id, item_id, ordinal, added_at) "
                  "VALUES ('only-ken', ?, 0, '2026-01-01T00:00:00Z')",
                  (ken["id"],))
        p.commit()
    finally:
        p.close()
    assert _json(_invoke(path, "crosstab", "--code", q,
                         "--by-attribute", "G", "--scope", "Ken",
                         "--metric", "references", "--json"))["cells"] == [[0, 0]]
    saved = _json(_invoke(path, "crosstab", "--code", q,
                          "--by-attribute", "G", "--scope", "OnlyKen",
                          "--metric", "references", "--save", "M",
                          "--json"))
    assert saved["cells"] == [[0, 0]]
    p = P.open(path, readonly=True)
    try:
        cfg = matrices.get(p, saved["id"])["config"]
        drill = queries.matrix_cell_references(
            p, cfg["rows"], cfg["columns"], 0, 1, scope_ids=cfg["scope_ids"])
        assert drill["contributing_references"] == 0
        assert drill["references"] == []
    finally:
        p.close()


def test_saved_crosstab_rerun_counts_distinct_references(tmp_path):
    """Round-E P1-15: saved/re-run crosstabs retain distinct ref counts."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, matrices, sources
    path = tmp_path / "saved-distinct.qlx"
    p = P.create(path, "Saved distinct")
    try:
        q = coding.create_code(p, "Q")["id"]
        s = sources.add_text(p, "S", "0123456789")["item_id"]
        cls = cases_svc.create_classification(p, "P")
        g = cases_svc.create_attribute(p, cls["id"], "G",
                                       data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, g["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, g["id"], ken["id"], "A")
        cases_svc.set_value(p, g["id"], tom["id"], "B")
        cases_svc.link_sources(p, ken["id"], [s], link_kind="whole")
        coding.assign_reference(p, q, s, 0, 5)
        coding.assign_reference(p, q, s, 3, 5)
    finally:
        p.close()
    saved = _json(_invoke(path, "crosstab", "--code", q,
                          "--by-attribute", "G", "--metric", "references",
                          "--save", "M", "--json"))
    assert saved["cells"] == [[2, 0]]
    p = P.open(path, readonly=True)
    try:
        rr = matrices.rerun(p, saved["id"])
        assert rr["recomputed"]["cells"] == [[2, 0]]
        assert rr["up_to_date"] is True
    finally:
        p.close()

    # Merged scope: stored cells must not be overwritten with a collapsed count.
    path2 = tmp_path / "saved-distinct-merge.qlx"
    p = P.create(path2, "Saved distinct merge")
    try:
        q = coding.create_code(p, "Q")["id"]
        s = sources.add_text(p, "S", "0123456789")["item_id"]
        cls = cases_svc.create_classification(p, "P")
        g = cases_svc.create_attribute(p, cls["id"], "G",
                                       data_type="single_select")
        cases_svc.add_attribute_option(p, g["id"], "A")
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, g["id"], ken["id"], "A")
        cases_svc.set_value(p, g["id"], tom["id"], "A")
        cases_svc.link_sources(p, tom["id"], [s], link_kind="whole")
        coding.assign_reference(p, q, s, 0, 5)
        coding.assign_reference(p, q, s, 3, 5)
    finally:
        p.close()
    saved = _json(_invoke(path2, "crosstab", "--code", q,
                          "--by-attribute", "G", "--scope", "Tom",
                          "--metric", "references", "--save", "M",
                          "--json"))
    assert saved["cells"] == [[2]]
    _json(_invoke(path2, "case", "merge", "Ken", "Tom", "--yes", "--json"))
    p = P.open(path2, readonly=True)
    try:
        rr = matrices.rerun(p, saved["id"])
        assert rr["stored"]["cells"] == rr["recomputed"]["cells"] == [[2]]
        assert rr["up_to_date"] is True
    finally:
        p.close()
    assert _json(_invoke(path2, "crosstab", "--code", q,
                         "--by-attribute", "G", "--scope", "Ken",
                         "--metric", "references", "--json"))["cells"] == [[2]]
    assert _invoke(path2, "undo").exit_code == 0
    assert _invoke(path2, "redo").exit_code == 0
    p = P.open(path2, readonly=True)
    try:
        rr = matrices.rerun(p, saved["id"])
        assert rr["stored"]["cells"] == rr["recomputed"]["cells"] == [[2]]
        assert rr["up_to_date"] is True
    finally:
        p.close()


def test_compare_reference_identity_independent_of_shape(tmp_path):
    """Round-E P1-16: transposing/extending compare keeps reference identity."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, matrices, sources
    path = tmp_path / "compare-shape.qlx"
    p = P.create(path, "Compare shape")
    try:
        q = coding.create_code(p, "Q")["id"]
        s = sources.add_text(p, "S", "0123456789")["item_id"]
        cls = cases_svc.create_classification(p, "P")
        g = cases_svc.create_attribute(p, cls["id"], "G",
                                       data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, g["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, g["id"], ken["id"], "A")
        cases_svc.set_value(p, g["id"], tom["id"], "B")
        cases_svc.link_sources(p, ken["id"], [s], link_kind="whole")
        coding.assign_reference(p, q, s, 0, 5)
        coding.assign_reference(p, q, s, 3, 5)
    finally:
        p.close()

    def compare(rows, cols, *extra):
        return _json(_invoke(
            path, "compare", "--rows-json", json.dumps(rows),
            "--columns-json", json.dumps(cols), "--metric", "references",
            *extra, "--json"))

    assert compare([{"code": "Q"}],
                   [{"attribute": "G", "value": "A"}])["cells"] == [[2]]
    assert compare([{"attribute": "G", "value": "A"}],
                   [{"code": "Q"}])["cells"] == [[2]]
    extended = compare([{"code": "Q"}],
                       [{"attribute": "G", "value": "A"}, {"code": "Q"}])
    assert extended["cells"][0][0] == 2
    saved = compare([{"attribute": "G", "value": "A"}],
                    [{"code": "Q"}], "--save", "CmpT")
    p = P.open(path, readonly=True)
    try:
        rr = matrices.rerun(p, saved["id"])
        assert rr["recomputed"]["cells"] == [[2]]
        assert rr["up_to_date"] is True
    finally:
        p.close()


def test_attribute_predicates_and_typed_values_consistent(tmp_path):
    """Round-E P1-17: predicates and typed JSON values agree across metrics."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, sources
    path = tmp_path / "predicates.qlx"
    p = P.create(path, "Predicates")
    try:
        q = coding.create_code(p, "Q")["id"]
        s = sources.add_text(p, "S", "0123456789")["item_id"]
        cls = cases_svc.create_classification(p, "P")
        g = cases_svc.create_attribute(p, cls["id"], "G",
                                       data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, g["id"], opt)
        flag = cases_svc.create_attribute(p, cls["id"], "Flag",
                                          data_type="boolean")
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, g["id"], ken["id"], "A")
        cases_svc.set_value(p, g["id"], tom["id"], "B")
        cases_svc.set_value(p, flag["id"], ken["id"], True)
        cases_svc.link_sources(p, ken["id"], [s], link_kind="whole")
        coding.assign_reference(p, q, s, 0, 5)
    finally:
        p.close()

    cases_to_check = [
        ([{"attribute": "G", "op": "!=", "value": "A"}], 0),
        ([{"attribute": "Flag", "value": True}], 1),
        ([{"attribute": "Flag", "value": "true"}], 1),
        ([{"attribute": "G", "values": ["A", "B"]}], 1),
        # Round-5 P1-19: Unassigned for a case attribute must count only
        # genuinely unassigned cases, not unrelated source items.
        ([{"attribute": "G", "unassigned": True}], 0),
    ]
    for columns, expected in cases_to_check:
        for metric in ("references", "cases", "sources"):
            res = _invoke(
                path, "compare", "--rows-json", '[{"code": "Q"}]',
                "--columns-json", json.dumps(columns), "--metric", metric,
                "--json")
            assert res.exit_code == 0, (columns, metric, res.output)
            assert json.loads(res.output)["cells"] == [[expected]], (
                columns, metric)


def test_merge_refreshes_saved_compare_labels_and_cells(tmp_path):
    """Round-E P1-18: merge updates saved compare labels with its cells."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, matrices, sources
    path = tmp_path / "compare-labels.qlx"
    p = P.create(path, "Compare labels")
    try:
        q = coding.create_code(p, "Q")["id"]
        s = sources.add_text(p, "S", "0123456789")["item_id"]
        cls = cases_svc.create_classification(p, "P")
        g = cases_svc.create_attribute(p, cls["id"], "G",
                                       data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, g["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, g["id"], ken["id"], "A")
        cases_svc.set_value(p, g["id"], tom["id"], "B")
        coding.assign_reference(p, q, s, 0, 5)
    finally:
        p.close()
    saved = _json(_invoke(
        path, "compare", "--rows-json", '[{"code": "Q"}]',
        "--columns-json",
        '[{"paths": ["Ken"]}, {"paths": ["Tom"]}, {"paths": ["S"]}]',
        "--metric", "references", "--save", "M", "--json"))
    assert saved["rows"] == ["Q"]
    assert saved["columns"] == ["Ken", "Tom", "S"]
    assert saved["cells"] == [[0, 0, 1]]
    _json(_invoke(path, "case", "merge", "Ken", "Tom", "--yes", "--json"))
    p = P.open(path, readonly=True)
    try:
        mat = matrices.get(p, saved["id"])
        assert mat["data"]["rows"] == ["Q"]
        assert mat["data"]["columns"] == ["Ken", "S"]
        assert mat["data"]["cells"] == [[0, 1]]
        rr = matrices.rerun(p, saved["id"])
        assert rr["recomputed"]["row_labels"] == ["Q"]
        assert rr["recomputed"]["column_labels"] == ["Ken", "S"]
        assert rr["recomputed"]["cells"] == [[0, 1]]
        assert rr["up_to_date"] is True
    finally:
        p.close()


def test_region_local_offsets_for_case_coding_and_drilldown(tmp_path):
    """Round-E P1-19: region-bound coding converts source to local offsets."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, matrices, queries, sources
    from qualix.db import utcnow

    def insert_case_ref(p, code_id, source_id, region_id, start_x, length_x):
        now = utcnow()
        p.execute(
            "INSERT INTO coding_references (id, code_id, source_id, ref_type, "
            "region_id, start_x, length_x, created_at, modified_at) "
            "VALUES ('case-ref', ?, ?, 'coding', ?, ?, ?, ?, ?)",
            (code_id, source_id, region_id, start_x, length_x, now, now))
        p.commit()

    path = tmp_path / "region-offset.qlx"
    p = P.create(path, "Region offset")
    try:
        q = coding.create_code(p, "Q")["id"]
        s = sources.add_text(p, "S", "0123456789")["item_id"]
        cls = cases_svc.create_classification(p, "P")
        g = cases_svc.create_attribute(p, cls["id"], "G",
                                       data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, g["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, g["id"], ken["id"], "A")
        cases_svc.set_value(p, g["id"], tom["id"], "B")
        region = sources.add_region(p, s, "234567", start_x=2, length_x=6)
        insert_case_ref(p, ken["id"], s, region["id"], 0, 6)
        ids = (s, q, region["id"])
    finally:
        p.close()
    coded = _json(_invoke(path, "case", "code", "Ken", ids[1],
                          "--source", ids[0], "--range", "2:4", "--json"))
    assert coded["reference"]["start_x"] == 0
    assert coded["reference"]["region_id"] == ids[2]
    cells = _json(_invoke(path, "crosstab", "--code", ids[1],
                          "--by-attribute", "G", "--metric", "characters",
                          "--save", "M", "--json"))
    assert cells["cells"] == [[2, 0]]
    p = P.open(path, readonly=True)
    try:
        drill = queries.matrix_cell_references(
            p, cells["row_descriptors"], cells["column_descriptors"], 0, 0)
        assert [r["coded_text"] for r in drill["references"]] == ["23"]
    finally:
        p.close()

    path2 = tmp_path / "region-offset2.qlx"
    p = P.create(path2, "Region offset two")
    try:
        q = coding.create_code(p, "Q")["id"]
        s = sources.add_text(p, "S", "0123456789")["item_id"]
        cls = cases_svc.create_classification(p, "P")
        g = cases_svc.create_attribute(p, cls["id"], "G",
                                       data_type="single_select")
        for opt in ("A", "B"):
            cases_svc.add_attribute_option(p, g["id"], opt)
        ken = cases_svc.create_case(p, "Ken")
        tom = cases_svc.create_case(p, "Tom")
        cases_svc.set_value(p, g["id"], ken["id"], "A")
        cases_svc.set_value(p, g["id"], tom["id"], "B")
        region = sources.add_region(p, s, "5678", start_x=5, length_x=4)
        insert_case_ref(p, ken["id"], s, region["id"], 0, 4)
        ids = (s, q)
    finally:
        p.close()
    assert _invoke(path2, "case", "code", "Ken", ids[1], "--source", ids[0],
                   "--range", "0:4", "--json").exit_code == 1
    good = _json(_invoke(path2, "case", "code", "Ken", ids[1],
                         "--source", ids[0], "--range", "5:9", "--json"))
    assert good["reference"]["start_x"] == 0
    cells = _json(_invoke(path2, "crosstab", "--code", ids[1],
                          "--by-attribute", "G", "--metric", "characters",
                          "--json"))
    assert cells["cells"] == [[4, 0]]


def test_imported_row_attachments_agree_across_metrics(tmp_path):
    """Round-E P1-20: imported row attachments match all comparison metrics."""
    from qualix.db import Project as P
    from qualix.services import cases as cases_svc, coding, matrices, queries, sources
    from qualix.db import utcnow

    def seed(path):
        p = P.create(path, "Imported rows")
        try:
            q = coding.create_code(p, "Q")["id"]
            s = sources.add_text(p, "S", "0123456789")["item_id"]
            cls = cases_svc.create_classification(p, "P")
            g = cases_svc.create_attribute(p, cls["id"], "G",
                                           data_type="single_select")
            for opt in ("A", "B"):
                cases_svc.add_attribute_option(p, g["id"], opt)
            ken = cases_svc.create_case(p, "Ken")
            tom = cases_svc.create_case(p, "Tom")
            cases_svc.set_value(p, g["id"], ken["id"], "A")
            cases_svc.set_value(p, g["id"], tom["id"], "B")
            return p, s, q, ken["id"], tom["id"]
        except Exception:
            p.close()
            raise

    def metrics(path):
        return {m: _json(_invoke(
            path, "crosstab", "--code", "Q", "--by-attribute", "G",
            "--metric", m, "--json"))["cells"]
            for m in ("references", "cases", "sources", "characters")}

    path = tmp_path / "imported-multi.qlx"
    p, s, q, ken, tom = seed(path)
    try:
        now = utcnow()
        p.execute(
            "INSERT INTO coding_references (id, code_id, source_id, ref_type, "
            "start_x, length_x, start_y, length_y, start_z, created_at, "
            "modified_at) VALUES ('d', ?, ?, 'rows', 0, 1, 1, 1, 0, ?, ?)",
            (ken, s, now, now))
        p.commit()
        coding.assign_reference(p, q, s, 0, 1, ref_type="rows",
                                start_y=0, length_y=2, start_z=0)
    finally:
        p.close()
    expected = {"references": [[1, 0]], "cases": [[1, 0]],
                "sources": [[1, 0]], "characters": [[1, 0]]}
    assert metrics(path) == expected
    saved = _json(_invoke(path, "crosstab", "--code", q,
                          "--by-attribute", "G", "--metric", "references",
                          "--save", "M", "--json"))
    p = P.open(path, readonly=True)
    try:
        drill = queries.matrix_cell_references(
            p, saved["row_descriptors"], saved["column_descriptors"], 0, 0)
        assert drill["contributing_references"] == 1
    finally:
        p.close()

    path2 = tmp_path / "imported-row-region.qlx"
    p, s, q, ken, tom = seed(path2)
    try:
        region = sources.add_region(p, s, "0123", start_x=0, length_x=4)
        now = utcnow()
        p.execute(
            "INSERT INTO coding_references (id, code_id, source_id, ref_type, "
            "region_id, start_x, length_x, start_y, length_y, start_z, "
            "created_at, modified_at) VALUES ('d', ?, ?, 'rows', ?, 0, 1, "
            "1, 1, 0, ?, ?)", (ken, s, region["id"], now, now))
        p.commit()
        rid = region["id"]
    finally:
        p.close()
    coded = _json(_invoke(path2, "case", "code", "Ken", q, "--source", s,
                          "--row", "1", "--col", "0", "--json"))
    assert coded["reference"]["region_id"] == rid
    assert metrics(path2) == expected
