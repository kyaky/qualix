"""Full commercial-fixture QDPX round-trip and merge regression.

Fresh import and a merge into an otherwise unrelated project must preserve
the exact same inbound entities and references (no archive-internal duplicate
dropping, no name-based conflation).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from qualix.db import Project
from qualix.importers.legacy_project import import_legacy_export
from qualix.services import qdpx, sources

FIXTURE = Path(__file__).parent / "fixtures" / "sample_project_export.json"

pytestmark = pytest.mark.skipif(
    not FIXTURE.is_file(),
    reason="local-only fixture sample_project_export.json not present")


def test_full_fixture_qdpx_fresh_and_unrelated_merge_preserve_refs(tmp_path):
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    src_project = Project.create(tmp_path / "src.qlx", "Sample")
    try:
        import_legacy_export(src_project, payload)
        archive = tmp_path / "sample.qdpx"
        qdpx.export_qdpx(src_project, archive)
    finally:
        src_project.close()

    # Merging the archive back into its originating project must be idempotent
    # (match existing sources by GUID even when they live under folders).
    own = Project.open(tmp_path / "src.qlx")
    try:
        before = {
            "sources": own.scalar("SELECT COUNT(*) FROM sources"),
            "codes": own.scalar("SELECT COUNT(*) FROM items WHERE type='code'"),
            "refs": own.scalar("SELECT COUNT(*) FROM coding_references"),
        }
        self_merge = qdpx.import_qdpx(own, archive, merge=True,
                                      duplicate_policy="skip")
        assert own.scalar("SELECT COUNT(*) FROM sources") == before["sources"]
        assert own.scalar("SELECT COUNT(*) FROM items WHERE type='code'") == before["codes"]
        assert own.scalar("SELECT COUNT(*) FROM coding_references") == before["refs"]
        assert self_merge["sources"] == 0
        assert self_merge["codes"] == 0
        assert self_merge["coding_references"] == 0
    finally:
        own.close()

    fresh = Project.create(tmp_path / "fresh.qlx", "Fresh")
    try:
        fresh_result = qdpx.import_qdpx(fresh, archive)
        fresh_refs = fresh.scalar("SELECT COUNT(*) FROM coding_references")
        assert fresh_refs == 4276
        assert fresh_result["losses"] == []
    finally:
        fresh.close()

    other = Project.create(tmp_path / "other.qlx", "Other")
    try:
        sources.add_text(other, "Unrelated", "one unrelated source")
        merged = qdpx.import_qdpx(other, archive, merge=True,
                                  duplicate_policy="skip")
        assert merged["losses"] == []
        assert merged.get("skipped") is None
        assert other.scalar("SELECT COUNT(*) FROM coding_references") == fresh_refs
        # Counts match a fresh import for every imported entity family.
        for key in ("codes", "sources", "coding_references", "cases",
                    "variables", "sets", "links", "notes"):
            assert merged[key] == fresh_result[key], key
    finally:
        other.close()
