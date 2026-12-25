"""Native NVivo Windows .nvp loading via SQL Server LocalDB bridge.

The real-file tests require an official NVivo sample project supplied through
``QUALIX_NVIVO_SAMPLE=/path/to/project.nvp`` because the sample is large and
not committed to the repository.  Unit/detection tests always run.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from qualix.db import Project
from qualix.importers.nvp_project import (
    NVP_MAGIC,
    NvpFormatError,
    detect_nvp_format,
    import_nvp_project,
    run_nvp_bridge,
)

SAMPLE = os.environ.get("QUALIX_NVIVO_SAMPLE", "").strip()


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def test_detect_rejects_missing_and_unknown_files(tmp_path):
    with pytest.raises(NvpFormatError, match="not found"):
        detect_nvp_format(tmp_path / "missing.nvp")
    junk = tmp_path / "junk.bin"
    junk.write_bytes(b"not an mdf")
    with pytest.raises(NvpFormatError, match="unsupported native"):
        detect_nvp_format(junk)
    # A real SQL Server MDF page header is recognized even without extension.
    mdf = tmp_path / "project.bin"
    mdf.write_bytes(NVP_MAGIC + b"\x00" * 60)
    assert detect_nvp_format(mdf) == "nvp-project"


def test_detect_and_reject_mac_nvpx_with_actionable_error(tmp_path):
    nvpx = tmp_path / "sample.nvpx"
    nvpx.write_bytes(b"SQL Anywhere database header")
    assert detect_nvp_format(nvpx) == "nvpx-project"
    with pytest.raises(NvpFormatError, match="experimental|disabled|SQL Anywhere"):
        run_nvp_bridge(nvpx)


def test_invalid_mdf_header_rejected_before_attach(tmp_path):
    bad = tmp_path / "bad.nvp"
    bad.write_bytes(b"XXXX" + b"\x00" * 100)
    if os.name != "nt":
        pytest.skip("Windows LocalDB loader")
    with pytest.raises(NvpFormatError, match="MDF page header|SQL Server"):
        run_nvp_bridge(bad)


@pytest.mark.skipif(not SAMPLE, reason="set QUALIX_NVIVO_SAMPLE to a real .nvp file")
def test_load_real_nvivo_sample_project(tmp_path):
    source = Path(SAMPLE)
    assert source.is_file()
    before_hash = _sha(source)
    before_mtime = source.stat().st_mtime_ns
    dst = Project.create(tmp_path / "real-nvivo.qlx", "Placeholder")
    try:
        report = import_nvp_project(dst, source)
        assert report["format"] == "nvp-project"
        assert report["nvivo_version"]
        assert report["codes"] >= 100
        assert report["cases"] >= 500
        assert report["coding_references"] > 5000
        assert report["sources"] >= 3
        assert report["memos"] >= 1
        assert dst.info()["title"]
        assert "Top High School Alumnae Survey" in dst.info()["title"]
        assert dst.self_check()["ok"] is True
        # Source file is never modified or attached in place.
        assert _sha(source) == before_hash
        assert source.stat().st_mtime_ns == before_mtime
        # Typical software operations work on the loaded project.
        from qualix.services import audit, cases, codebook, search
        tree = codebook.tree(dst)
        assert tree["total"] == report["codes"]
        assert tree["folders"] >= 1
        case_rows = dst.query("SELECT COUNT(*) AS n FROM items WHERE type='case'")
        assert case_rows[0]["n"] == report["cases"]
        hits = search.text_search(dst, "school", mode="all", max_hits=5)
        assert hits["total"] >= 1
        assert audit.verify_chain(dst)["ok"]
    finally:
        dst.close()


@pytest.mark.skipif(not SAMPLE, reason="set QUALIX_NVIVO_SAMPLE to a real .nvp file")
def test_cli_import_nvivo_creates_project_and_refuses_nonempty(tmp_path):
    from typer.testing import CliRunner

    from qualix.cli import app as cli_app

    runner = CliRunner()
    out_path = tmp_path / "cli-real.qlx"
    res = runner.invoke(cli_app, [
        "--project", str(out_path), "--json", "import-nvivo", SAMPLE])
    assert res.exit_code == 0, res.output
    p = Project.open(out_path)
    try:
        assert "Top High School Alumnae Survey" in p.info()["title"]
        assert p.scalar("SELECT COUNT(*) FROM coding_references") > 5000
    finally:
        p.close()
    # Non-empty target requires --merge.
    res2 = runner.invoke(cli_app, [
        "--project", str(out_path), "--json", "import-nvivo", SAMPLE])
    assert res2.exit_code != 0
    assert "not empty" in res2.output.replace("\n", " ")
