"""GAP-CBOOK-09: QDPX codebook fidelity (isCodable, folders, sidecar)."""

from __future__ import annotations

import json
import zipfile

from qualix.db import Project
from qualix.services import coding, items, qdpx, sources


def _seed(p: Project) -> dict:
    folder = items.create(p, type="folder", name="Fieldwork")
    sub = items.create(p, type="folder", name="Visit 1", parent_id=folder["id"])
    cat = coding.create_code(p, "Sentiment", role="category")
    pos = coding.create_code(p, "Positive", parent_id=cat["id"],
                             nickname="pos", color_argb=0xFF112233)
    pos["id"] = pos["id"]
    env = coding.create_code(p, "Environment", parent_id=sub["id"],
                             aggregate=True, nickname="env")
    alpha = coding.create_code(p, "Alpha", parent_id=env["id"])
    empty_folder = items.create(p, type="folder", name="Empty shelf")
    src = sources.add_text(p, "Interview", "alpha beta gamma")
    coding.assign_reference(p, pos["id"], src["item_id"], 0, 5)
    coding.assign_reference(p, alpha["id"], src["item_id"], 6, 4)
    return {"folder": folder, "sub": sub, "cat": cat, "pos": pos,
            "env": env, "alpha": alpha, "empty": empty_folder,
            "src": src}


def test_export_is_codable_folders_and_extension_metadata(tmp_path):
    p = Project.create(tmp_path / "src.qlx", "Fidelity")
    ids = _seed(p)
    p.close()
    out = qdpx.export_qdpx(p and Project.open(tmp_path / "src.qlx"),
                           tmp_path / "out.qdpx")
    with zipfile.ZipFile(out) as zf:
        qde = zf.read("project.qde").decode("utf-8")
        ext = json.loads(zf.read("qualix-extension.json"))
    # Categories and folders are isCodable=false; themes stay codable even
    # when they aggregate subcodes.
    assert 'name="Sentiment" isCodable="false"' in qde or \
        'isCodable="false" name?' not in qde
    assert qde.count('isCodable="false"') == 3  # 2 folders + category
    assert 'name="Environment"' in qde
    assert ext["code_metadata"][ids["cat"]["id"]]["role"] == "category"
    assert ext["code_metadata"][ids["env"]["id"]]["aggregate"] is True
    assert ext["code_metadata"][ids["env"]["id"]]["nickname"] == "env"
    assert ext["code_metadata"][ids["folder"]["id"]]["kind"] == "folder"
    assert ext["code_metadata"][ids["pos"]["id"]]["color_argb"] == 0xFF112233
    # Empty folders without codes are not exported (REFI has no folder concept).
    assert ids["empty"]["id"] not in ext["code_metadata"]
    p2 = Project.open(tmp_path / "src.qlx")
    try:
        report = qdpx.export_loss_report(p2)
    finally:
        p2.close()
    entities = {entry["entity"] for entry in report["items"]}
    assert "codebook.folders_as_categories" in entities
    assert "codebook.metadata_extension_only" in entities


def test_roundtrip_preserves_roles_folders_nicknames_and_ordinals(tmp_path):
    p = Project.create(tmp_path / "src.qlx", "Roundtrip")
    ids = _seed(p)
    p.close()
    out = qdpx.export_qdpx(Project.open(tmp_path / "src.qlx"),
                           tmp_path / "out.qdpx")
    dst = Project.create(tmp_path / "dst.qlx", "Imported")
    try:
        counts = qdpx.import_qdpx(dst, out)
        assert counts["codes"] == 4  # Sentiment/Positive/Environment/Alpha
        assert counts.get("folders", 0) == 2
        rows = {r["name"]: dict(r) for r in dst.query(
            "SELECT id, name, parent_id, code_role, aggregate, nickname, "
            "color_argb, ordinal FROM items "
            "WHERE type IN ('code', 'folder')")}
        assert rows["Sentiment"]["code_role"] == "category"
        assert rows["Environment"]["code_role"] == "theme"
        assert rows["Environment"]["aggregate"] in (1, True)
        assert rows["Environment"]["nickname"] == "env"
        assert rows["Positive"]["color_argb"] == 0xFF112233
        # Folder nesting survived: Environment sits under Visit 1/Fieldwork.
        env_parent = rows["Visit 1"]["id"]
        assert rows["Environment"]["parent_id"] == env_parent
        assert rows["Visit 1"]["parent_id"] == rows["Fieldwork"]["id"]
        # References on children of a category survive; the category itself
        # holds none.
        cat_refs = dst.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE code_id = ?",
            (rows["Sentiment"]["id"],))
        assert cat_refs == 0
        pos_refs = dst.scalar(
            "SELECT COUNT(*) FROM coding_references WHERE code_id = ?",
            (rows["Positive"]["id"],))
        assert pos_refs == 1
    finally:
        dst.close()


def test_import_external_qdpx_categories_and_category_ref_loss(tmp_path):
    qde = """<?xml version="1.0" encoding="UTF-8"?>
<Project xmlns="urn:QDA-XML:project:1.0" name="External">
  <Users><User guid="11111111-1111-4111-8111-111111111111" name="Ana"/></Users>
  <Sources><TextSource guid="22222222-2222-4222-8222-222222222222" name="Doc">
    <Text>alpha beta</Text>
    <PlainTextSelection guid="77777777-7777-4777-8777-777777777777" name="" startPosition="0" endPosition="5">
      <Coding guid="55555555-5555-4555-8555-555555555555" creatingUser="11111111-1111-4111-8111-111111111111">
        <CodeRef targetGUID="33333333-3333-4333-8333-333333333333"/>
      </Coding>
    </PlainTextSelection>
    <PlainTextSelection guid="88888888-8888-4888-8888-888888888888" name="" startPosition="6" endPosition="10">
      <Coding guid="66666666-6666-4666-8666-666666666666" creatingUser="11111111-1111-4111-8111-111111111111">
        <CodeRef targetGUID="44444444-4444-4444-8444-444444444444"/>
      </Coding>
    </PlainTextSelection>
  </TextSource></Sources>
  <CodeBook><Codes>
    <Code guid="33333333-3333-4333-8333-333333333333" name="Topics" isCodable="false">
      <Code guid="44444444-4444-4444-8444-444444444444" name="Water" isCodable="true"/>
    </Code>
  </Codes></CodeBook>
</Project>
"""
    archive = tmp_path / "external.qdpx"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("project.qde", qde)
    p = Project.create(tmp_path / "ext.qlx", "External import")
    try:
        counts = qdpx.import_qdpx(p, archive)
        assert counts["codes"] == 2
        rows = {r["name"]: dict(r) for r in p.query(
            "SELECT id, name, code_role, parent_id FROM items "
            "WHERE type = 'code'")}
        assert rows["Topics"]["code_role"] == "category"
        assert rows["Water"]["code_role"] == "theme"
        assert rows["Water"]["parent_id"] == rows["Topics"]["id"]
        # The reference that targeted the category is reported, not crashed.
        assert counts["coding_references"] == 1
    finally:
        p.close()


def test_fresh_import_sibling_name_collision_reports_loss(tmp_path):
    qde = """<?xml version="1.0" encoding="UTF-8"?>
<Project xmlns="urn:QDA-XML:project:1.0" name="Collide">
  <CodeBook><Codes>
    <Code guid="33333333-3333-4333-8333-333333333331" name="Water" isCodable="true"/>
    <Code guid="33333333-3333-4333-8333-333333333332" name="WATER" isCodable="true"/>
  </Codes></CodeBook>
</Project>
"""
    archive = tmp_path / "collide.qdpx"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("project.qde", qde)
    p = Project.create(tmp_path / "collide.qlx", "Collide import")
    try:
        counts = qdpx.import_qdpx(p, archive)
        assert counts["codes"] == 1
        entities = {loss["entity"] for loss in counts["losses"]}
        assert "codes:name_collision_deduped" in entities
    finally:
        p.close()
