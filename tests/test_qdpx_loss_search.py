"""QDPX loss reporting and FTS-backed search candidate filtering."""

from __future__ import annotations

import json
import zipfile

from qualix.db import Project
from qualix.services import coding, qdpx, search, sources


def test_export_embeds_loss_report_and_optional_sidecar(tmp_path):
    p = Project.create(tmp_path / "loss.qlx", "Loss")
    src = sources.add_text(p, "Interview", "I love fishing.")
    code = coding.create_code(p, "Fishing")
    coding.code_span(p, code["id"], src["item_id"], 7, 7)
    sources.add_region(p, src["item_id"], "I love fishing.", length_x=15)
    p.execute(
        """INSERT INTO annotations(id, item_id, text, start_x, length_x,
               created_at, modified_at)
           VALUES ('a1', ?, 'note', 0, 1, '2026-01-01T00:00:00Z',
                   '2026-01-01T00:00:00Z')""",
        (src["item_id"],),
    )
    p.conn.commit()

    report = qdpx.export_loss_report(p)
    by_entity = {x["entity"]: x["count"] for x in report["items"]}
    assert by_entity["annotations"] >= 1
    assert by_entity["regions"] >= 1
    assert report["total_count"] >= 2

    out = tmp_path / "loss.qdpx"
    sidecar = tmp_path / "loss-report.json"
    qdpx.export_qdpx(p, out, loss_report_path=sidecar)
    assert sidecar.is_file()
    assert json.loads(sidecar.read_text(encoding="utf-8"))["total_count"] >= 2
    with zipfile.ZipFile(out) as zf:
        assert "qualix-loss-report.json" in zf.namelist()
        embedded = json.loads(zf.read("qualix-loss-report.json"))
    assert embedded["total_count"] == report["total_count"]
    p.close()


def test_import_reports_unsupported_elements_as_losses(tmp_path):
    qdpx_file = tmp_path / "external.qdpx"
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Project xmlns="urn:QDA-XML:project:1.0" name="External">'
        "<Sources><HologramSource guid=\"p1\" name=\"holo\"/></Sources>"
        '<Links><Link guid="l1" originGUID="missing-a" targetGUID="missing-b"/></Links>'
        "</Project>"
    )
    with zipfile.ZipFile(qdpx_file, "w") as zf:
        zf.writestr("project.qde", xml)

    dst = Project.create(tmp_path / "dst.qlx", "Dst")
    counts = qdpx.import_qdpx(dst, qdpx_file)
    assert counts["sources"] == 0
    entities = {x["entity"] for x in counts["losses"]}
    assert "source:HologramSource" in entities
    assert "link:unknown_endpoint" in entities
    dst.close()


def test_search_uses_fts_and_keeps_semantics_after_updates(tmp_path):
    p = Project.create(tmp_path / "search.qlx", "Search")
    s1 = sources.add_text(p, "A", "I love fishing. The river is clean.")
    s2 = sources.add_text(p, "B", "Fishing is hard.")
    s3 = sources.add_text(p, "C", "河流很美，我爱钓鱼。")

    r = search.text_search(p, "fishing", mode="all")
    assert {h["source_id"] for h in r["hits"]} == {s1["item_id"], s2["item_id"]}
    r = search.text_search(p, "fishing river", mode="all")
    assert {h["source_id"] for h in r["hits"]} == {s1["item_id"]}
    r = search.text_search(p, "fishing river", mode="any")
    assert {h["source_id"] for h in r["hits"]} == {s1["item_id"], s2["item_id"]}
    r = search.text_search(p, "river is clean", mode="phrase")
    assert {h["source_id"] for h in r["hits"]} == {s1["item_id"]}

    # CJK is not handled by unicode61 whole-word matching; it must still find hits.
    r = search.text_search(p, "河流", mode="all")
    assert [h["source_id"] for h in r["hits"]] == [s3["item_id"]]

    # FTS is updated with source text edits.
    sources.update_text(p, s2["item_id"], "Hiking is hard.", force=True)
    assert search.text_search(p, "fishing", mode="all")["total"] == 1
    assert search.text_search(p, "hiking", mode="all")["total"] == 1
    p.close()
