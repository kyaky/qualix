"""QDPX media asset filename/container fidelity."""

from __future__ import annotations

import hashlib
import json
import zipfile

from qualix.constants import SourceFormat
from qualix.db import Project
from qualix.importers.legacy_project import import_legacy_export
from qualix.services import qdpx, sources as sources_svc


def _item(item_id: str, type_id: int, name: str) -> dict:
    return {"Id": item_id, "TypeId": type_id, "Name": name,
            "System": False, "ReadOnly": False, "Aggregate": False}


def _source(item_id: str, source_type: int) -> dict:
    return {"Item_Id": item_id, "TypeId": source_type, "PlainText": "",
            "LengthX": 0, "LengthY": 0, "LengthZ": 0}


def test_qdpx_uses_validated_media_extensions_and_reports_unknown(tmp_path):
    p = Project.create(tmp_path / "media.qlx", "Media")
    staging = tmp_path / "staging"
    staging.mkdir()
    files = {
        "png": (b"\x89PNG\r\n\x1a\n" + b"a" * 64, 33, 11, "image.png"),
        "jpeg": (b"\xff\xd8\xff\xe0" + b"b" * 64, 33, 11, "photo.jpg"),
        "wav": (b"RIFF\x24\x00\x00\x00WAVEfmt " + b"c" * 64, 31, 12, "clip.wav"),
        "mp3": (b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"d" * 64, 31, 13, "clip.mp3"),
        "mp4": (b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"e" * 64,
                32, 14, "clip.mp4"),
    }
    items, sources, media = [], [], []
    ids = {}
    for i, (name, (data, item_type, source_type, _filename)) in enumerate(files.items()):
        sid = f"{i + 1:08x}-1111-4111-8111-111111111111"
        ids[name] = sid
        token = hashlib.sha256(data).hexdigest()[:32]
        (staging / f"{token}.bin").write_bytes(data)
        items.append(_item(sid, item_type, f"{name}.{name}"))
        sources.append(_source(sid, source_type))
        media.append({
            "item_id": sid, "item_type": item_type,
            "source_type": source_type, "byte_length": len(data),
            "token": token, "sha256": hashlib.sha256(data).hexdigest(),
            "status": "ok",
        })
    try:
        rep = import_legacy_export(p, {
            "project": [{"Title": "Media"}], "users": [],
            "items": items, "sources": sources, "roles": [],
            "coding_references": [], "links": [], "queries": [], "matrices": [],
            "categories": [], "search_folders": [], "framework_matrices": [],
            "datasets": [], "media": media,
        }, media_dir=staging)
        assert rep["media_extracted"] == 5
        # Unknown picture container is stored as an opaque blob and must stay
        # explicitly reported rather than receiving a fabricated extension.
        weird = sources_svc.add_text(
            p, "opaque-picture", "text", subtype=SourceFormat.PICTURE,
            content=b"not-a-known-image-container")
        out = tmp_path / "out.qdpx"
        loss_path = tmp_path / "loss.json"
        qdpx.export_qdpx(p, out, loss_report_path=loss_path, redaction="none")
        with zipfile.ZipFile(out) as z:
            names = set(z.namelist())
            ext = json.loads(z.read("qualix-extension.json").decode("utf-8"))
            manifest = {m["source_id"]: m for m in ext["files"]}
            assert f"Sources/files/{ids['png']}.png" in names
            assert f"Sources/files/{ids['jpeg']}.jpg" in names
            assert f"Sources/files/{ids['wav']}.wav" in names
            assert f"Sources/files/{ids['mp3']}.mp3" in names
            assert f"Sources/files/{ids['mp4']}.mp4" in names
            assert manifest[ids["png"]]["filename"].endswith(".png")
            assert manifest[ids["jpeg"]]["filename"].endswith(".jpg")
            assert manifest[ids["wav"]]["filename"].endswith(".wav")
            assert manifest[ids["mp3"]]["filename"].endswith(".mp3")
            assert manifest[ids["mp4"]]["filename"].endswith(".mp4")
            assert manifest[ids["png"]]["container"] == "png"
            assert manifest[ids["jpeg"]]["container"] == "jpeg"
            assert manifest[ids["wav"]]["container"] == "wav"
            assert manifest[ids["mp3"]]["container"] == "mp3"
            assert manifest[ids["mp4"]]["container"] == "mp4"
            weird_name = f"Sources/files/{weird['item_id']}.bin"
            assert weird_name in names
            assert manifest[weird["item_id"]]["filename"].endswith(".bin")
            loss = json.loads(z.read("qualix-loss-report.json").decode("utf-8"))
        assert any(item["entity"] == "source_media_container"
                   and item["reason"] == "unknown_container"
                   and item["count"] == 1 for item in loss["items"])
        assert json.loads(loss_path.read_text(encoding="utf-8")) == loss
        # Masked export omits all original binary assets.
        masked = tmp_path / "masked.qdpx"
        qdpx.export_qdpx(p, masked, redaction="masked")
        with zipfile.ZipFile(masked) as z:
            assert not any(n.startswith("Sources/files/") for n in z.namelist())
            ext = json.loads(z.read("qualix-extension.json").decode("utf-8"))
            assert ext["files"] == []
    finally:
        p.close()
