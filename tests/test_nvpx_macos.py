"""Gate A/B unit tests for the experimental SQL Anywhere (.nvpx) adapter.

No SQL Anywhere runtime or real macOS project is required here: the adapter is
exercised with fake DB-API cursors and a fake engine process.  Runtime/macOS
integration tests remain opt-in (QUALIX_ENABLE_NVPX=1 + QUALIX_NVPX_SAMPLE).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from qualix.importers import nvpx_macos as sa
from qualix.importers.nvp_project import NvpFormatError, detect_nvp_format


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.description = None
        self._rows = []

    def execute(self, sql, params=()):
        self.conn.sql.append(sql)
        text = " ".join(str(sql).split())
        if "WHERE 1 = 0" in text:
            table = text.split('."', 1)[1].split('"', 1)[0]
            cols = self.conn.tables.get(table)
            self.description = [(c, None) for c in cols] if cols else None
            return
        if text.startswith("SELECT TABLE_NAME FROM SYS.SYSTABLE"):
            self.description = [("TABLE_NAME", None)]
            self._rows = [(t,) for t in self.conn.dataset_tables]
            return
        table = text.split('."', 1)[1].split('"', 1)[0]
        cols = self.conn.tables.get(table, [])
        rows = self.conn.rows.get(table, [])
        if 'WHERE "Deleted" = 0' in text:
            rows = [r for r in rows if r.get("Deleted", 0) == 0]
        self.description = [(c, None) for c in cols]
        self._rows = [tuple(r.get(c) for c in cols) for r in rows]

    def fetchall(self):
        return list(self._rows)

    def close(self):
        pass


class FakeConn:
    def __init__(self, tables=None, rows=None, dataset_tables=()):
        self.tables = tables or {}
        self.rows = rows or {}
        self.dataset_tables = list(dataset_tables)
        self.sql = []

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        pass


class FakeProc:
    def __init__(self):
        self.terminated = False
        self.killed = False
        self._poll = None

    def poll(self):
        return self._poll

    def terminate(self):
        self.terminated = True
        self._poll = 0

    def wait(self, timeout=None):
        return self._poll or 0

    def kill(self):
        self.killed = True
        self._poll = -9


def test_detection_recognizes_mac_headers_and_rejects_conflicts(tmp_path):
    nvpx = tmp_path / "mac.nvpx"
    nvpx.write_bytes(b"\x00\x00\x00\x00\x00\x00\x09\x00" + b"\x00" * 4096)
    assert detect_nvp_format(nvpx) == "nvpx-project"
    # Vendor marker in a 4 KiB page prefix, without extension.
    vendor = tmp_path / "mac.bin"
    vendor.write_bytes(b"SAP AG Copyright 16.0.0 SAP SQL Anywhere" + b"\x00" * 4096)
    assert detect_nvp_format(vendor) == "nvpx-project"
    # MDF header marked .nvpx is a conflict.
    bad = tmp_path / "conflict.nvpx"
    bad.write_bytes(b"\x01\x0f\x00\x00" + b"\x00" * 4096)
    with pytest.raises(NvpFormatError, match="conflicting"):
        detect_nvp_format(bad)


def test_nvpx_bridge_is_disabled_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("QUALIX_ENABLE_NVPX", raising=False)
    f = tmp_path / "project.nvpx"
    f.write_bytes(b"\x00\x00\x00\x00\x00\x00\x09\x00" + b"\x00" * 4096)
    with pytest.raises(NvpFormatError, match="disabled by default"):
        sa.run_nvpx_bridge(f)


def test_runtime_discovery_from_env(tmp_path, monkeypatch):
    engine = tmp_path / ("dbeng16.exe" if os.name == "nt" else "dbeng16")
    engine.write_bytes(b"fake engine")
    lib = tmp_path / ("dbcapi.dll" if os.name == "nt" else "libdbcapi_r.dylib")
    lib.write_bytes(b"fake lib")
    if os.name != "nt":
        engine.chmod(0o755)
    monkeypatch.setenv("QUALIX_SQLANY_ENGINE", str(engine))
    monkeypatch.setenv("SQLANY_API_DLL", str(lib))
    rt = sa.discover_sqlany_runtime()
    assert rt is not None
    assert rt.engine == engine.resolve()
    assert rt.library == lib.resolve()
    assert rt.kind == "dbeng"
    assert rt.available is True
    assert "sqlanydb_installed" in rt.describe()


def _core_tables():
    return {
        "Project": ["Id", "Title", "Version"],
        "UserProfile": ["Id", "Name", "Initials"],
        "Item": ["Id", "TypeId", "Name", "Description", "Deleted"],
        "Source": ["Item_Id", "TypeId", "PlainText"],
        "Role": ["Item1_Id", "TypeId", "Item2_Id"],
        "NodeReference": ["Id", "Node_Item_Id", "Source_Item_Id", "StartX",
                          "LengthX", "Deleted"],
    }


def _core_rows():
    return {
        "Project": [{"Id": "p1", "Title": "T", "Version": "11.4.8"}],
        "UserProfile": [{"Id": "u1", "Name": "User", "Initials": "U"}],
        "Item": [
            {"Id": "i1", "TypeId": 16, "Name": "Code", "Description": "",
             "Deleted": 0},
            {"Id": "i2", "TypeId": 16, "Name": "Gone", "Description": "",
             "Deleted": 1},
        ],
        "Source": [{"Item_Id": "s1", "TypeId": 0, "PlainText": "text"}],
        "Role": [{"Item1_Id": "i1", "TypeId": 1, "Item2_Id": "i2"}],
        "NodeReference": [
            {"Id": "r1", "Node_Item_Id": "i1", "Source_Item_Id": "s1",
             "StartX": 0, "LengthX": 2, "Deleted": 0},
            {"Id": "r2", "Node_Item_Id": "i1", "Source_Item_Id": "s1",
             "StartX": 1, "LengthX": 2, "Deleted": 1},
        ],
    }


def test_extract_payload_filters_deleted_and_requires_core_tables():
    conn = FakeConn(tables=_core_tables(), rows=_core_rows(),
                    dataset_tables=["Dataset_abc"])
    conn.tables["Dataset_abc"] = ["RowId", "Column0", "Deleted"]
    conn.rows["Dataset_abc"] = [
        {"RowId": 1, "Column0": "a", "Deleted": 0},
        {"RowId": 2, "Column0": "b", "Deleted": 1},
    ]
    payload = sa.extract_sqlany_payload(conn)
    assert payload["_runtime"] == "sqlanywhere"
    assert [r["Id"] for r in payload["items"]] == ["i1"]
    assert [r["Id"] for r in payload["coding_references"]] == ["r1"]
    assert payload["datasets"][0]["name"] == "Dataset_abc"
    assert payload["datasets"][0]["row_count"] == 1
    assert any('WHERE "Deleted" = 0' in sql for sql in conn.sql)
    assert "Link" in payload["_missing_optional_tables"]

    incomplete = FakeConn(tables={"Project": ["Id"]}, rows={})
    with pytest.raises(NvpFormatError, match="missing core table"):
        sa.extract_sqlany_payload(incomplete)


def test_run_nvpx_bridge_with_fake_engine_and_connection(tmp_path, monkeypatch):
    f = tmp_path / "project.nvpx"
    f.write_bytes(b"\x00\x00\x00\x00\x00\x00\x09\x00" + b"\x00" * 4096)
    engine = tmp_path / "dbeng16"
    engine.write_bytes(b"fake")
    if os.name != "nt":
        engine.chmod(0o755)
    runtime = sa.SqlAnywhereRuntime(engine, None)
    proc = FakeProc()
    calls = []

    def fake_popen(args, **kwargs):
        calls.append((list(args), kwargs))
        return proc

    conn = FakeConn(tables=_core_tables(), rows=_core_rows())
    monkeypatch.setenv("QUALIX_ENABLE_NVPX", "1")
    monkeypatch.setenv("QUALIX_SQLANY_CONNECT",
                       "ServerName=x;DBN=y;UID=u;PWD=p;LINKS=ShMem;AutoStart=NO")
    seen_cs = []
    def fake_connect(cs):
        seen_cs.append(cs)
        return conn
    payload = sa.run_nvpx_bridge(
        f, runtime=runtime, popen=fake_popen, connector=fake_connect)
    assert payload["items"]
    args, kwargs = calls[0]
    assert "-r" in args and "-x" in args and "none" in args
    assert "-xs" in args and "none" in args
    assert kwargs.get("shell") is False
    assert proc.terminated is True
    # The connection is forced onto the freshly launched temporary engine/db.
    assert seen_cs and seen_cs[0] is not None
    bound = dict(part.split("=", 1) for part in seen_cs[0].split(";") if "=" in part)
    assert bound["ServerName"] == args[args.index("-n") + 1]
    assert bound["DBN"] == args[len(args) - args[::-1].index("-n")]
    assert bound["LINKS"] == "ShMem" and bound["AutoStart"] == "NO"
    assert bound["UID"] == "u" and bound["PWD"] == "p"


def test_run_nvpx_bridge_enforces_extraction_deadline(tmp_path, monkeypatch):
    f = tmp_path / "project.nvpx"
    f.write_bytes(b"\x00\x00\x00\x00\x00\x00\x09\x00" + b"\x00" * 4096)
    engine = tmp_path / "dbeng16"
    engine.write_bytes(b"fake")
    if os.name != "nt":
        engine.chmod(0o755)
    proc = FakeProc()
    conn = FakeConn(tables=_core_tables(), rows=_core_rows())
    monkeypatch.setenv("QUALIX_ENABLE_NVPX", "1")
    monkeypatch.setenv("QUALIX_SQLANY_CONNECT",
                       "ServerName=x;DBN=y;LINKS=ShMem;AutoStart=NO")
    import time as _time
    monkeypatch.setattr(sa, "extract_sqlany_payload",
                        lambda conn, deadline=None: _time.sleep(1.2))
    with pytest.raises(NvpFormatError, match="timed out"):
        sa.run_nvpx_bridge(
            f, timeout=0.3, runtime=sa.SqlAnywhereRuntime(engine, None),
            popen=lambda *a, **k: proc, connector=lambda cs: conn)
    assert proc.terminated is True


def test_run_nvpx_bridge_requires_explicit_credentials(tmp_path, monkeypatch):
    f = tmp_path / "project.nvpx"
    f.write_bytes(b"\x00\x00\x00\x00\x00\x00\x09\x00" + b"\x00" * 4096)
    engine = tmp_path / "dbeng16"
    engine.write_bytes(b"fake")
    if os.name != "nt":
        engine.chmod(0o755)
    monkeypatch.setenv("QUALIX_ENABLE_NVPX", "1")
    monkeypatch.delenv("QUALIX_SQLANY_CONNECT", raising=False)
    with pytest.raises(NvpFormatError, match="QUALIX_SQLANY_CONNECT"):
        sa.run_nvpx_bridge(
            f, runtime=sa.SqlAnywhereRuntime(engine, None),
            popen=lambda *a, **k: FakeProc())


@pytest.mark.skipif(
    not os.environ.get("QUALIX_NVPX_SAMPLE")
    or os.environ.get("QUALIX_ENABLE_NVPX") != "1"
    or not os.environ.get("QUALIX_SQLANY_CONNECT"),
    reason="set QUALIX_NVPX_SAMPLE, QUALIX_ENABLE_NVPX=1 and "
           "QUALIX_SQLANY_CONNECT on a macOS host with SQL Anywhere 16",
)
def test_real_mac_nvpx_sample_gate_d(tmp_path):
    """Gate D normalized fixture harness (requires authorized macOS sample)."""
    import hashlib

    from qualix.db import Project
    from qualix.importers.nvpx_macos import import_nvpx_project

    sample = Path(os.environ["QUALIX_NVPX_SAMPLE"])
    before = hashlib.sha256(sample.read_bytes()).hexdigest()
    dst = Project.create(tmp_path / "mac-sample.qlx", "Mac sample")
    try:
        report = import_nvpx_project(dst, sample, timeout=600)
        assert report["format"] == "nvpx-project"
        assert report["source_sha256"] == before
        assert report["items"] > 0
        assert dst.info()["title"]
        assert dst.self_check()["ok"] is True
        from qualix.services import audit
        assert audit.verify_chain(dst)["ok"] is True
        assert hashlib.sha256(sample.read_bytes()).hexdigest() == before
    finally:
        dst.close()
