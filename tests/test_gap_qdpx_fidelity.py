"""GAP-IP-15: QDPX fidelity completeness (loss report, title/description,
annotations, AI provenance, classifications/relations, source metadata)."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

from lxml import etree
from typer.testing import CliRunner

from qualix.cli import app as cli_app
from qualix.db import Project
from qualix.services import (annotations, audit, cases, coding, logbook, qdpx,
                             queries, relations, sets, sources)
from qualix.services import privacy

XSD = Path(__file__).parent / "fixtures" / "Project.xsd"


def _validate_xsd(qde: bytes) -> None:
    schema = etree.XMLSchema(etree.parse(str(XSD)))
    doc = etree.fromstring(qde)
    if not etree.parse(str(XSD)).getroot().get("targetNamespace"):
        for el in doc.iter():
            el.tag = etree.QName(el).localname
    assert schema.validate(doc), str(schema.error_log)


def _seed(proj: Project) -> dict:
    # Project description
    proj.execute("UPDATE project SET description = ?", ("Fisheries baseline study",))
    proj.conn.commit()
    # Sources with metadata + regions
    s1 = sources.add_text(
        proj, "Interview 1", "Reach bob@example.com today. Fishing is strong.",
        metadata={"html_title": "Field note Alice bob@example.com",
                  "author": "bob@example.com", "original_format": "html",
                  "headers": ["name", "catch"], "row_count": 2})
    s2 = sources.add_text(proj, "Interview 2", "Second transcript text.")
    sources.add_region(proj, s1["item_id"], "Fishing is strong.", length_x=18,
                       kind="embedded", start_x=30,
                       properties={"speaker": "bob@example.com"})
    # Codes + AI-confirmed reference
    env = coding.create_code(proj, "Environment")
    fish = coding.create_code(proj, "Fishing")
    ref = coding.code_span(proj, fish["id"], s1["item_id"], 30, 18)
    # Annotation on source
    ann = annotations.create(proj, s1["item_id"], "Email bob@example.com",
                             start_x=6, length_x=15)
    # AI run / suggestion / grounding check linked to ref
    proj.execute(
        """INSERT INTO ai_runs(id, provider, model, prompt_name, prompt_hash,
               params, source_id, source_hash, output, tokens_in, tokens_out,
               cost_usd, status, created_at, created_by)
           VALUES ('run-1','acme-provider','acme-model','coding','h','{}',?,'', '{}',
                   1, 1, 0, 'completed', '2026-01-01T00:00:00Z', NULL)""",
        (s1["item_id"],))
    proj.execute(
        """INSERT INTO ai_suggestions(id, run_id, source_id, code_id, start_x,
               length_x, quote, rationale, confidence, status, grounded,
               source_hash, coding_reference_id, created_at, updated_at,
               decided_by, decided_at, decision_note)
           VALUES ('sg-1','run-1',?,?,30,18,'Fishing is strong.','r',0.9,
                   'confirmed',1,'',?,'2026-01-01T00:00:00Z',
                   '2026-01-01T00:00:00Z',NULL,NULL,'')""",
        (s1["item_id"], fish["id"], ref["id"]))
    proj.execute("UPDATE coding_references SET ai_suggestion_id = 'sg-1' WHERE id = ?",
                 (ref["id"],))
    proj.execute(
        """INSERT INTO ai_grounding_checks(id, suggestion_id, method, matched,
               coverage, detail, checked_at)
           VALUES ('gc-1','sg-1','exact',1,1.0,'{}','2026-01-01T00:00:00Z')""")
    proj.conn.commit()
    # Classifications, attributes, select options, memberships, values
    cls = cases.create_classification(proj, "Respondents", kind="case")
    region = cases.create_attribute(proj, cls["id"], "Region",
                                    data_type="single_select")
    cases.add_attribute_option(proj, region["id"], "North")
    cases.add_attribute_option(proj, region["id"], "South")
    langs = cases.create_attribute(proj, cls["id"], "Languages",
                                   data_type="multi_select")
    cases.add_attribute_option(proj, langs["id"], "EN")
    cases.add_attribute_option(proj, langs["id"], "FR")
    age = cases.create_attribute(proj, cls["id"], "Age", data_type="integer")
    alice = cases.create_case(proj, "Alice")
    cases.set_value(proj, region["id"], alice["id"], "North")
    cases.set_value(proj, langs["id"], alice["id"], "EN", ordinal=0)
    cases.set_value(proj, langs["id"], alice["id"], "FR", ordinal=1)
    cases.set_value(proj, age["id"], alice["id"], 41)
    # File classification membership without a value
    fcls = cases.create_classification(proj, "Files", kind="file")
    cases.assign(proj, fcls["id"], s1["item_id"])
    # Relationship type + typed link + see-also
    rt = relations.create_relationship_type(proj, "Causes")
    relations.create_relationship(proj, s1["item_id"], s2["item_id"],
                                  type_item_id=rt["id"], name="")
    relations.create_see_also(proj, s1["item_id"], s2["item_id"], name="see")
    sets.create_static(proj, "Coded", members=[s1["item_id"], fish["id"]])
    # Private workspace settings: logbook, prompt, chat, statement, consent
    logbook.create_entry(proj, title="Session", body="Private log body")
    proj.update_settings(
        ai_prompts=[{"name": "Custom", "body": "Prompt body"}],
        ai_chat_sessions=[{"id": "c1", "title": "Chat",
                           "messages": [{"role": "user", "content": "hi"},
                                        {"role": "assistant", "content": "hello"}]}],
        ai_use_statement="AI assisted coding was used.",
        share={"allow": True}, mcp={"enabled": False})
    consent = privacy.create_consent(
        proj, participant_code="P01", participant_name="Jane Secret",
        contact="jane@example.com", purposes=["analysis", "quotation"],
        source_ids=[s1["item_id"]])
    return {"s1": s1, "s2": s2, "env": env, "fish": fish, "ref": ref,
            "ann": ann, "cls": cls, "region": region, "langs": langs,
            "age": age, "alice": alice, "fcls": fcls, "rt": rt,
            "consent": consent}


def test_loss_report_enumerates_all_qualix_stores_including_private_settings(tmp_path):
    p = Project.create(tmp_path / "loss.qlx", "Loss")
    _seed(p)
    report = qdpx.export_loss_report(p, redaction="masked")
    assert report["format_version"] == 2
    assert report["policy_version"] == "qualix-qdpx-extension-v2"
    assert report["total_count"] == report["loss_total"]
    assert report["total_count"] == sum(x["count"] for x in report["items"])
    by = {x["entity"]: x for x in report["items"]}
    for entity in (
            "annotations", "regions", "ai_runs", "ai_suggestions",
            "ai_grounding_checks", "logbook", "prompts", "chat_sessions",
            "chat_messages", "ai_use_statement", "consent_records",
            "classifications", "classification_members", "attribute_options",
            "relationship_types", "links.typed", "links.see_also",
            "source.metadata", "event_log"):
        assert entity in by, f"missing loss entity {entity}"
        assert by[entity]["count"] >= 1
        assert by[entity]["disposition"] in (
            "not_representable", "privacy_omitted", "preserved_extension",
            "partial")
    assert by["annotations"]["disposition"] == "preserved_extension"
    assert by["ai_suggestions"]["disposition"] == "preserved_extension"
    assert by["consent_records"]["disposition"] == "privacy_omitted"
    assert by["event_log"]["disposition"] == "not_representable"
    # Masked report must not leak names/emails/private text.
    blob = json.dumps(report, ensure_ascii=False)
    for secret in ("Jane Secret", "jane@example.com", "bob@example.com",
                   "Private log body", "AI assisted coding"):
        assert secret not in blob
    p.close()


def test_import_new_project_applies_title_description_and_reports_override(tmp_path):
    p = Project.create(tmp_path / "src.qlx", "Community Fisheries Study")
    _seed(p)
    out = tmp_path / "out.qdpx"
    qdpx.export_qdpx(p, out)
    p.close()
    # Fresh import applies archive title + description (not the file stem).
    dst = Project.create(tmp_path / "import-title.qlx", "import-title")
    try:
        res = qdpx.import_qdpx(dst, out)
        info = dst.info()
        assert info["title"] == "Community Fisheries Study"
        assert info["description"] == "Fisheries baseline study"
        assert res["title_applied"] is True
        assert res["description_applied"] is True
        events = [r["event_type"] for r in dst.query(
            "SELECT event_type FROM event_log ORDER BY seq")]
        assert "qdpx.metadata_updated" in events
        assert audit.verify_chain(dst)["ok"]
    finally:
        dst.close()
    # Explicit overrides win (service + CLI).
    dst2 = Project.create(tmp_path / "override.qlx", "Keep Me")
    try:
        res = qdpx.import_qdpx(dst2, out, title="Override Title",
                               description="Override description")
        assert dst2.info()["title"] == "Override Title"
        assert dst2.info()["description"] == "Override description"
        assert res["title_applied"] and res["description_applied"]
        # Existing non-empty project merge preserves metadata by default.
        before = dst2.info()["title"]
        res2 = qdpx.import_qdpx(dst2, out, merge=True)
        assert dst2.info()["title"] == before
        assert res2["title_applied"] is False
    finally:
        dst2.close()
    # CLI fresh import with --title/--description
    cli_path = tmp_path / "cli.qlx"
    runner = CliRunner()
    result = runner.invoke(cli_app, [
        "--project", str(cli_path), "--json", "import-qdpx", str(out),
        "--title", "CLI Title", "--description", "CLI desc"])
    assert result.exit_code == 0, result.output
    cp = Project.open(cli_path)
    try:
        assert cp.info()["title"] == "CLI Title"
        assert cp.info()["description"] == "CLI desc"
    finally:
        cp.close()


def test_annotations_roundtrip_standard_note_pattern_and_xsd(tmp_path):
    p = Project.create(tmp_path / "ann.qlx", "Annotations")
    src = sources.add_text(
        p, "Doc", "Reach bob@example.com today. Fishing is strong.")
    ann = annotations.create(p, src["item_id"], "Email bob@example.com",
                             start_x=6, length_x=15)
    out = tmp_path / "ann.qdpx"
    qdpx.export_qdpx(p, out)
    with zipfile.ZipFile(out) as zf:
        qde = zf.read("project.qde")
        _validate_xsd(qde)
        text = qde.decode("utf-8")
        assert "PlainTextSelection" in text
        assert "NoteRef" in text
        ext = json.loads(zf.read("qualix-extension.json"))
        assert ext["version"] == 2
        assert len(ext["annotations"]) == 1
    p.close()

    dst = Project.create(tmp_path / "ann-dst.qlx", "Dst")
    try:
        counts = qdpx.import_qdpx(dst, out)
        assert counts["annotations"] == 1
        new_src = sources.list_sources(dst)[0]["item_id"]
        anns = annotations.list_for_item(dst, new_src)
        assert len(anns) == 1
        assert anns[0]["text"] == "Email bob@example.com"
        assert (anns[0]["start_x"], anns[0]["length_x"]) == (6, 15)
        # Memo count must not include the annotation Note.
        assert dst.scalar("SELECT COUNT(*) FROM items WHERE type = 'memo'") == 0
        # Re-export keeps the annotation.
        out2 = tmp_path / "ann2.qdpx"
        qdpx.export_qdpx(dst, out2)
        with zipfile.ZipFile(out2) as zf:
            ext2 = json.loads(zf.read("qualix-extension.json"))
        assert len(ext2["annotations"]) == 1
    finally:
        dst.close()

    # Masked export masks annotation text and remaps offsets.
    p2 = Project.create(tmp_path / "mask.qlx", "Mask")
    try:
        s = sources.add_text(p2, "Doc", "Reach bob@example.com today.")
        annotations.create(p2, s["item_id"], "Email bob@example.com",
                           start_x=6, length_x=15)
        mout = tmp_path / "mask.qdpx"
        qdpx.export_qdpx(p2, mout, redaction="masked")
        with zipfile.ZipFile(mout) as zf:
            qde2 = zf.read("project.qde")
            ext = json.loads(zf.read("qualix-extension.json"))
            assert b"bob@example.com" not in ext and b"bob@example.com" not in qde2
            assert "bob@example.com" not in ext["annotations"][0]["text"]
            assert ext["annotations"][0]["length_x"] > 0
        mdst = Project.create(tmp_path / "mask-dst.qlx", "MDst")
        try:
            qdpx.import_qdpx(mdst, mout)
            msrc = sources.list_sources(mdst)[0]["item_id"]
            anns = annotations.list_for_item(mdst, msrc)
            assert len(anns) == 1
            assert "bob@example.com" not in anns[0]["text"]
            selected = sources.get_text(mdst, msrc)[
                anns[0]["start_x"]:anns[0]["start_x"] + anns[0]["length_x"]]
            assert "bob@example.com" not in selected
            assert anns[0]["length_x"] > 0
        finally:
            mdst.close()
    finally:
        p2.close()

    # Consented export excludes annotations on non-consented sources and
    # omits the project description.
    p3 = Project.create(tmp_path / "cons.qlx", "Consented Title")
    try:
        p3.execute("UPDATE project SET description = 'Secret description'")
        p3.conn.commit()
        allowed = sources.add_text(p3, "Allowed", "Allowed source text here.")
        blocked = sources.add_text(p3, "Blocked", "Blocked source text here.")
        annotations.create(p3, allowed["item_id"], "Allowed annotation",
                           start_x=0, length_x=7)
        annotations.create(p3, blocked["item_id"], "Blocked annotation",
                           start_x=0, length_x=7)
        privacy.create_consent(
            p3, participant_code="C1", purposes=["quotation", "sharing"],
            source_ids=[allowed["item_id"]])
        cout = tmp_path / "cons.qdpx"
        qdpx.export_qdpx(p3, cout, redaction="consented")
        with zipfile.ZipFile(cout) as zf:
            ext = json.loads(zf.read("qualix-extension.json"))
            qde3 = zf.read("project.qde").decode("utf-8")
            assert "Blocked annotation" not in qde3
            assert "Secret description" not in qde3
            assert len(ext["annotations"]) == 1
            assert ext["annotations"][0]["text"] == "Allowed annotation"
        cdst = Project.create(tmp_path / "cons-dst.qlx", "CDst")
        try:
            res = qdpx.import_qdpx(cdst, cout)
            assert cdst.info()["title"] == "Consented Title"
            assert cdst.info()["description"] == ""
            assert res["sources"] == 1
            assert res["annotations"] == 1
        finally:
            cdst.close()
    finally:
        p3.close()


def test_ai_provenance_extension_roundtrip_and_import_restore(tmp_path):
    p = Project.create(tmp_path / "ai.qlx", "AI")
    ids = _seed(p)
    out = tmp_path / "ai.qdpx"
    qdpx.export_qdpx(p, out)
    with zipfile.ZipFile(out) as zf:
        ext = json.loads(zf.read("qualix-extension.json"))
        assert ext["version"] == 2
        assert len(ext["ai_runs"]) == 1
        assert len(ext["ai_suggestions"]) == 1
        assert ext["ai_suggestions"][0]["coding_reference_guid"] == ids["ref"]["id"]
        # Masked export masks provider/model strings.
        mout = tmp_path / "ai-mask.qdpx"
        qdpx.export_qdpx(p, mout, redaction="masked")
        with zipfile.ZipFile(mout) as zf:
            mext = json.loads(zf.read("qualix-extension.json"))
        assert mext["ai_runs"][0]["provider"] == "[masked]"
        assert mext["ai_runs"][0]["model"] == "[masked]"
    p.close()

    dst = Project.create(tmp_path / "ai-dst.qlx", "AIDst")
    try:
        counts = qdpx.import_qdpx(dst, out)
        assert counts.get("ai_runs") == 1
        assert counts.get("ai_suggestions") == 1
        ref = dst.query_one("SELECT * FROM coding_references")
        assert ref["ai_suggestion_id"] is not None
        cmp = queries.human_ai_comparison(dst)
        blob = json.dumps(cmp, ensure_ascii=False)
        assert "ai" in blob.lower()
        # Second merge-skip import must not duplicate AI rows or references.
        again = qdpx.import_qdpx(dst, out, merge=True)
        assert dst.scalar("SELECT COUNT(*) FROM ai_runs") == 1
        assert dst.scalar("SELECT COUNT(*) FROM ai_suggestions") == 1
        assert dst.scalar("SELECT COUNT(*) FROM coding_references") == 1
        assert again.get("skipped")
    finally:
        dst.close()

    # External QDPX without extension: reference imports as human, no AI rows.
    p2 = Project.create(tmp_path / "ext.qlx", "Ext")
    ids2 = _seed(p2)
    qdpx.export_qdpx(p2, tmp_path / "ext-src.qdpx")
    src_archive = tmp_path / "no-ext.qdpx"
    with zipfile.ZipFile(tmp_path / "ext-src.qdpx") as zin, \
            zipfile.ZipFile(src_archive, "w") as zout:
        for name in zin.namelist():
            if name != "qualix-extension.json":
                zout.writestr(name, zin.read(name))
    ext_dst = Project.create(tmp_path / "ext-dst.qlx", "EDst")
    try:
        res = qdpx.import_qdpx(ext_dst, src_archive)
        assert ext_dst.scalar("SELECT COUNT(*) FROM ai_suggestions") == 0
        assert ext_dst.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE ai_suggestion_id IS NOT NULL") == 0
        assert res["coding_references"] >= 1
    finally:
        ext_dst.close()
        p2.close()


def test_classifications_attributes_options_and_relation_types_via_extension(tmp_path):
    p = Project.create(tmp_path / "cls.qlx", "Classifications")
    ids = _seed(p)
    out = tmp_path / "cls.qdpx"
    qdpx.export_qdpx(p, out)
    with zipfile.ZipFile(out) as zf:
        ext = json.loads(zf.read("qualix-extension.json"))
        assert {c["name"] for c in ext["classifications"]} == {"Respondents", "Files"}
        assert any(c["kind"] == "file" for c in ext["classifications"])
        assert len(ext["attributes"]) == 3
        assert len(ext["relationship_types"]) == 1
    p.close()

    dst = Project.create(tmp_path / "cls-dst.qlx", "Dst")
    try:
        counts = qdpx.import_qdpx(dst, out)
        assert counts.get("classifications") == 2
        assert counts.get("relationship_types") == 1
        cls_rows = {r["name"]: dict(r) for r in dst.query(
            "SELECT id, name, subtype FROM items WHERE type = 'classification'")}
        assert set(cls_rows) == {"Respondents", "Files"}
        assert cls_rows["Files"]["subtype"] == "file"
        attrs = {r["name"]: dict(r) for r in dst.query(
            "SELECT * FROM attributes")}
        assert attrs["Region"]["data_type"] == "single_select"
        assert attrs["Languages"]["data_type"] == "multi_select"
        assert attrs["Age"]["data_type"] == "integer"
        opts = {r["label"] for r in dst.query(
            "SELECT label FROM attribute_options")}
        assert opts == {"North", "South", "EN", "FR"}
        case_id = dst.scalar("SELECT id FROM items WHERE type = 'case' AND name = 'Alice'")
        vals = [dict(r) for r in dst.query(
            "SELECT a.name, v.value_text, v.ordinal FROM attribute_values v "
            "JOIN attributes a ON a.id = v.attribute_id WHERE v.item_id = ? "
            "ORDER BY a.name, v.ordinal", (case_id,))]
        by_attr: dict[str, list] = {}
        for v in vals:
            by_attr.setdefault(v["name"], []).append((v["value_text"], v["ordinal"]))
        assert by_attr["Region"] == [("North", 0)]
        assert by_attr["Languages"] == [("EN", 0), ("FR", 1)]
        assert by_attr["Age"] == [("41", 0)]
        # File classification membership without values.
        src_id = dst.scalar("SELECT id FROM items WHERE type = 'source' AND name = 'Interview 1'")
        assert dst.scalar(
            "SELECT 1 FROM classifications_members WHERE classification_id = ? AND item_id = ?",
            (cls_rows["Files"]["id"], src_id))
        # Typed relationship + see-also kinds survive.
        links = [dict(r) for r in dst.query(
            "SELECT kind, type_item_id, name FROM links")]
        assert any(l["kind"] == "relationship" and l["type_item_id"] for l in links)
        assert any(l["kind"] == "see_also" for l in links)
    finally:
        dst.close()

    # External archive without extension: standard Variables fallback and loss.
    p2 = Project.create(tmp_path / "ext2.qlx", "Ext2")
    _seed(p2)
    src_archive = tmp_path / "no-ext2.qdpx"
    qdpx.export_qdpx(p2, tmp_path / "ext2-src.qdpx")
    with zipfile.ZipFile(tmp_path / "ext2-src.qdpx") as zin, \
            zipfile.ZipFile(src_archive, "w") as zout:
        for name in zin.namelist():
            if name != "qualix-extension.json":
                zout.writestr(name, zin.read(name))
    edst = Project.create(tmp_path / "ext2-dst.qlx", "EDst2")
    try:
        counts = qdpx.import_qdpx(edst, src_archive)
        cls_names = [r["name"] for r in edst.query(
            "SELECT name FROM items WHERE type = 'classification'")]
        assert cls_names == ["Imported variables"]
        entities = {x["entity"] for x in qdpx.export_loss_report(p2)["items"]}
        assert {"classifications", "attribute_options",
                "relationship_types"} <= entities
        assert counts.get("variables") == 3
    finally:
        edst.close()
        p2.close()


def test_source_metadata_datasets_regions_extension_and_redaction(tmp_path):
    p = Project.create(tmp_path / "meta.qlx", "Meta")
    _seed(p)
    out = tmp_path / "meta.qdpx"
    qdpx.export_qdpx(p, out)
    with zipfile.ZipFile(out) as zf:
        ext = json.loads(zf.read("qualix-extension.json"))
        src_ext = {x["source_guid"]: x for x in ext["source_extensions"]}
        s1_id = next(iter(src_ext))
        meta = src_ext[s1_id]["metadata"]
        assert meta["html_title"].startswith("Field note")
        assert meta["headers"] == ["name", "catch"]
        assert meta["row_count"] == 2
        assert meta["original_format"] == "html"
        assert len(src_ext[s1_id]["regions"]) == 1
    with zipfile.ZipFile(out) as zf:
        _validate_xsd(zf.read("project.qde"))

    dst = Project.create(tmp_path / "meta-dst.qlx", "MDst")
    try:
        qdpx.import_qdpx(dst, out)
        sname = dst.scalar("SELECT id FROM items WHERE type = 'source' AND name = 'Interview 1'")
        meta = json.loads(dst.scalar(
            "SELECT metadata FROM sources WHERE item_id = ?", (sname,)) or "{}")
        assert meta["headers"] == ["name", "catch"]
        assert meta["row_count"] == 2
        assert meta["original_format"] == "html"
        assert meta["html_title"].startswith("Field note")
        regs = sources.list_regions(dst, sname)
        assert len(regs) == 1
        assert regs[0]["kind"] == "embedded"
        assert regs[0]["start_x"] == 30 and regs[0]["length_x"] == 18
        assert regs[0]["properties"]["speaker"] == "bob@example.com"
    finally:
        dst.close()

    # Masked export must mask PII inside source metadata and region props/text.
    mout = tmp_path / "meta-mask.qdpx"
    qdpx.export_qdpx(p, mout, redaction="masked")
    with zipfile.ZipFile(mout) as zf:
        ext_bytes = zf.read("qualix-extension.json")
        qde_bytes = zf.read("project.qde")
        assert b"bob@example.com" not in ext_bytes
        assert b"bob@example.com" not in qde_bytes
        ext = json.loads(ext_bytes)
        src_ext = {x["source_guid"]: x for x in ext["source_extensions"]}
        s1_ext = next(x for x in src_ext.values()
                      if x["metadata"].get("headers") == ["name", "catch"])
        assert "bob@example.com" not in json.dumps(s1_ext)
    p.close()


def test_merge_extension_refs_and_ai_provenance_no_duplicates(tmp_path):
    p = Project.create(tmp_path / "mrg.qlx", "Merge")
    _seed(p)
    out = tmp_path / "mrg.qdpx"
    qdpx.export_qdpx(p, out)
    p.close()
    dst = Project.create(tmp_path / "mrg-dst.qlx", "MDst")
    try:
        first = qdpx.import_qdpx(dst, out)
        snapshot = {t: dst.scalar(f"SELECT COUNT(*) FROM {t}") for t in (
            "items", "coding_references", "annotations", "ai_runs",
            "ai_suggestions", "attribute_options", "links",
            "classifications_members", "regions")}
        second = qdpx.import_qdpx(dst, out, merge=True, duplicate_policy="skip")
        snapshot2 = {t: dst.scalar(f"SELECT COUNT(*) FROM {t}") for t in snapshot}
        assert snapshot2 == snapshot
        assert second.get("annotations", 0) == 0
        assert second.get("ai_suggestions", 0) == 0
        assert audit.verify_chain(dst)["ok"]
        assert first["title_applied"]
    finally:
        dst.close()


def test_xsd_validation_and_parity_roundtrip_updated(tmp_path):
    p = Project.create(tmp_path / "par.qlx", "Parity")
    ids = _seed(p)
    out = tmp_path / "par.qdpx"
    qdpx.export_qdpx(p, out)
    with zipfile.ZipFile(out) as zf:
        qde = zf.read("project.qde")
        _validate_xsd(qde)
        ext = json.loads(zf.read("qualix-extension.json"))
        assert ext["version"] == 2
        # Standard entity XML remains valid and new extension stores present.
        for key in ("annotations", "ai_runs", "ai_suggestions",
                    "classifications", "attributes", "relationship_types",
                    "links_ext", "source_extensions", "files",
                    "references", "code_metadata"):
            assert key in ext
        loss = json.loads(zf.read("qualix-loss-report.json"))
        assert loss["format_version"] == 2
    dst = Project.create(tmp_path / "par-dst.qlx", "PDst")
    try:
        counts = qdpx.import_qdpx(dst, out)
        assert counts["codes"] == 2
        assert counts["sources"] == 2
        assert counts["cases"] == 1
        assert counts["annotations"] == 1
        assert counts["relationship_types"] == 1
        assert audit.verify_chain(dst)["ok"]
    finally:
        dst.close()
        p.close()
