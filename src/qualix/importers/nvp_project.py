"""Native legacy Windows project loader (.nvp / .nvp15).

Native Windows QDA projects are Microsoft SQL Server database files (MDF
pages) that the desktop application attaches to a SQL Server LocalDB instance.
This module copies the project to a temporary file (never touching or attaching
the user's original), attaches the copy to LocalDB through Windows PowerShell's
built-in System.Data.SqlClient, reads the documented tables/views into the same
JSON bridge payload used by :mod:`qualix.importers.legacy_project`, detaches
and deletes the temporary database, and imports the project as one undoable
command group.

Mac project files (.nvpx) use SQL Anywhere and are not handled by this Windows
bridge; they fail with a clear actionable error (export QDPX/QDC or convert to
Windows .nvp format).  No network access or macros are involved.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any

from ..db import Project
from .legacy_project import import_legacy_export, media_limits

NVP_MAGIC = b"\x01\x0f\x00\x00"

_NVP_BRIDGE_KEYS = (
    "project", "users", "items", "sources", "coding_references", "roles",
    "links", "queries", "matrices", "categories", "search_folders",
    "framework_matrices", "event_log", "datasets",
)

# Embedded PowerShell bridge (kept in-module so the frozen desktop sidecar
# carries it without extra package data).  It only reads the attached temp
# copy and drops that database in a finally block.
_BRIDGE_SCRIPT = r'''
param(
  [Parameter(Mandatory=$true)][string]$InputFile,
  [Parameter(Mandatory=$true)][string]$DbName,
  [Parameter(Mandatory=$true)][string]$OutputFile,
  [string]$BlobDir = ""
)
$ErrorActionPreference = "Stop"
$instances = @($env:QUALIX_NVIVO_SQL_INSTANCE, "(localdb)\MSSQLLocalDB", "(localdb)\QSRNVIVO20.6", "(localdb)\QSRNVIVO12") | Where-Object { $_ }
$conn = $null
$lastErr = $null
foreach ($inst in $instances) {
  try {
    $cs = "Data Source=$inst;Integrated Security=True;Connect Timeout=20;MultipleActiveResultSets=True"
    $c = New-Object System.Data.SqlClient.SqlConnection $cs
    $c.Open()
    $conn = $c
    break
  } catch { $lastErr = $_.Exception.Message; if ($c) { try { $c.Close() } catch {} } }
}
if (-not $conn) { throw "Could not connect to SQL Server LocalDB instance: $lastErr" }

function Fmt-Date($v) {
  if ($v -is [datetime]) { return $v.ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ss.fffZ") }
  if ($v -is [System.DateTimeOffset]) { return $v.UtcDateTime.ToString("yyyy-MM-ddTHH:mm:ss.fffZ") }
  return $v
}
function Fmt-Cell($v) {
  if ($v -is [DBNull]) { return $null }
  $inv = [System.Globalization.CultureInfo]::InvariantCulture
  if ($v -is [datetime]) { return $v.ToString("yyyy-MM-ddTHH:mm:ss.fff", $inv) }
  if ($v -is [System.DateTimeOffset]) { return $v.UtcDateTime.ToString("yyyy-MM-ddTHH:mm:ss.fff", $inv) }
  if ($v -is [decimal]) { return $v.ToString("G29", $inv) }
  if ($v -is [double] -or $v -is [single]) { return $v.ToString("R", $inv) }
  if ($v -is [bool]) { if ($v) { return "true" } else { return "false" } }
  if ($v -is [guid]) { return $v.ToString() }
  if ($v -is [byte[]]) { return $null }
  return [string]$v
}
function Dataset-Columns([string]$table) {
  $safe = $table.Replace("'", "''")
  $rows = QRows "SELECT COLUMN_NAME, DATA_TYPE, NUMERIC_PRECISION, NUMERIC_SCALE, CHARACTER_MAXIMUM_LENGTH FROM [$DbName].INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME = N'$safe' ORDER BY ORDINAL_POSITION"
  $cols = @()
  foreach ($row in $rows) {
    if ($row.DATA_TYPE -in @('varbinary','image','timestamp','rowversion','xml','sql_variant')) { continue }
    $cols += [ordered]@{
      name = [string]$row.COLUMN_NAME; data_type = [string]$row.DATA_TYPE;
      precision = $(if ($null -ne $row.NUMERIC_PRECISION) { [int]$row.NUMERIC_PRECISION } else { $null });
      scale = $(if ($null -ne $row.NUMERIC_SCALE) { [int]$row.NUMERIC_SCALE } else { $null });
      max_length = $(if ($null -ne $row.CHARACTER_MAXIMUM_LENGTH) { [int]$row.CHARACTER_MAXIMUM_LENGTH } else { $null })
    }
  }
  return ,$cols
}
function Read-DatasetRows([string]$table, $colInfo) {
  $names = $colInfo | ForEach-Object { $_['name'] }
  $sel = ($names | ForEach-Object { "[" + $_.Replace("]", "]]") + "]" }) -join ", "
  $order = "ORDER BY [RowId]"
  if (-not ($names -contains "RowId")) { $order = "" }
  $cmd = $conn.CreateCommand(); $cmd.CommandTimeout = 600
  $cmd.CommandText = "SELECT $sel FROM [$DbName].dbo.[$table] $order"
  $r = $cmd.ExecuteReader(); $rows = New-Object System.Collections.ArrayList
  while ($r.Read()) {
    $o = [ordered]@{}
    for ($i=0; $i -lt $r.FieldCount; $i++) {
      $nm = $r.GetName($i)
      $v = $r.GetValue($i)
      if ($nm -eq "RowId" -and $v -isnot [DBNull]) { $o[$nm] = [int]$v }
      elseif ($nm -eq "ModifiedDate" -and $v -isnot [DBNull]) { $o[$nm] = (Fmt-Date $v) }
      else { $o[$nm] = (Fmt-Cell $v) }
    }
    [void]$rows.Add($o)
  }
  $r.Close()
  return ,$rows
}
function QRows([string]$sql) {
  $cmd = $conn.CreateCommand(); $cmd.CommandTimeout = 600; $cmd.CommandText = $sql
  $r = $cmd.ExecuteReader(); $rows = New-Object System.Collections.ArrayList
  while ($r.Read()) {
    $o = [ordered]@{}
    for ($i=0; $i -lt $r.FieldCount; $i++) {
      $v = $r.GetValue($i)
      if ($v -is [DBNull]) { $v = $null }
      $o[$r.GetName($i)] = (Fmt-Date $v)
    }
    [void]$rows.Add($o)
  }
  $r.Close()
  return ,$rows
}
function Table-Columns([string]$table) {
  $safe = $table.Replace("'", "''")
  $rows = QRows "SELECT COLUMN_NAME, DATA_TYPE FROM [$DbName].INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME = N'$safe' ORDER BY ORDINAL_POSITION"
  $cols = @()
  foreach ($row in $rows) {
    if ($row.DATA_TYPE -in @('varbinary','image','timestamp','rowversion')) { continue }
    $cols += $row.COLUMN_NAME
  }
  return $cols
}
function Read-Table([string]$table) {
  $cols = Table-Columns $table
  if (-not $cols -or $cols.Count -eq 0) { return ,@() }
  $sel = ($cols | ForEach-Object { "[" + $_.Replace("]", "]]") + "]" }) -join ", "
  return ,(QRows "SELECT $sel FROM [$DbName].dbo.[$table]")
}

try {
  $cmd = $conn.CreateCommand(); $cmd.CommandText = "IF DB_ID(N'$DbName') IS NOT NULL DROP DATABASE [$DbName]"; $cmd.ExecuteNonQuery() | Out-Null
  $f = $InputFile.Replace("'", "''")
  $cmd = $conn.CreateCommand(); $cmd.CommandTimeout = 300; $cmd.CommandText = "CREATE DATABASE [$DbName] ON (FILENAME = N'$f') FOR ATTACH_REBUILD_LOG"; $cmd.ExecuteNonQuery() | Out-Null

  $out = [ordered]@{}
  $out.database = $DbName
  $out.exported_at = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ss.fffZ")
  $pairs = @(
    @('project','Project'), @('users','UserProfile'), @('items','Item'), @('sources','Source'),
    @('extended_items','ExtendedItem'), @('coding_references','NodeReference'),
    @('regions','CompoundSourceRegion'), @('roles','Role'), @('links','Link'),
    @('annotations','Annotation'), @('queries','Query'), @('matrices','Matrix'),
    @('categories','Category'), @('search_folders','SearchFolder'),
    @('framework_matrices','FrameworkMatrix'), @('dataset_tracking','DatasetTracking'),
    @('event_log','EventLog'), @('models','Model'), @('styles','Style'),
    @('item_authorisation','ItemAuthorisation'), @('user_groups','UserGroup'), @('members','Member')
  )
  foreach ($pair in $pairs) {
    $out[$pair[0]] = Read-Table $pair[1]
  }
  # Dynamic survey dataset tables (Dataset_<guid>): complete ordered export.
  $maxRows = 100000
  if ($env:QUALIX_NVP_MAX_DATASET_ROWS) { $maxRows = [int]$env:QUALIX_NVP_MAX_DATASET_ROWS }
  $dsTables = QRows "SELECT TABLE_NAME FROM [$DbName].INFORMATION_SCHEMA.TABLES WHERE TABLE_TYPE = 'BASE TABLE' AND TABLE_NAME LIKE 'Dataset[_]%' ORDER BY TABLE_NAME"
  $datasets = New-Object System.Collections.ArrayList
  foreach ($dt in $dsTables) {
    $tname = [string]$dt.TABLE_NAME
    if ($tname -notmatch '^Dataset_[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$') { continue }
    $colInfo = Dataset-Columns $tname
    if (-not $colInfo -or $colInfo.Count -eq 0) { continue }
    $colNames = @($colInfo | ForEach-Object { $_['name'] })
    $countRows = QRows "SELECT COUNT_BIG(*) AS n FROM [$DbName].dbo.[$tname]"
    $rowCount = [int]$countRows[0].n
    if ($rowCount -gt $maxRows) {
      throw "dataset table $tname has $rowCount rows, exceeding the configured limit $maxRows (set QUALIX_NVP_MAX_DATASET_ROWS to raise it)"
    }
    $rows = Read-DatasetRows $tname $colInfo
    if ($rows.Count -ne $rowCount) {
      throw "dataset table $tname row count mismatch: expected $rowCount, read $($rows.Count)"
    }
    $sample = @($rows | Select-Object -First 50)
    $dsSourceId = $tname.Substring(8).ToLowerInvariant()
    [void]$datasets.Add([ordered]@{
      name = $tname; source_id = $dsSourceId; row_count = $rowCount;
      complete = $true; columns = $colNames; column_info = $colInfo;
      rows = $rows; sample_rows = $sample
    })
  }
  $out.datasets = $datasets
  # Native media / PDF original bytes: stream Source.Object sequentially into
  # opaque temp files. Python validates magic, hashes and size before storing
  # content-addressed rows in source_blobs; no raw bytes enter the JSON payload.
  $media = New-Object System.Collections.ArrayList
  if ($BlobDir) {
    New-Item -ItemType Directory -Force -Path $BlobDir | Out-Null
    $maxBlob = 67108864
    if ($env:QUALIX_NVP_MAX_MEDIA_BYTES) { $maxBlob = [int64]$env:QUALIX_NVP_MAX_MEDIA_BYTES }
    $maxTotal = 268435456
    if ($env:QUALIX_NVP_MAX_MEDIA_TOTAL_BYTES) { $maxTotal = [int64]$env:QUALIX_NVP_MAX_MEDIA_TOTAL_BYTES }
    $totalBlob = [int64]0
    $mcmd = $conn.CreateCommand(); $mcmd.CommandTimeout = 600
    $mcmd.CommandText = "SELECT s.Item_Id, i.TypeId, s.TypeId, CAST(DATALENGTH(s.Object) AS BIGINT), s.Object FROM [$DbName].dbo.Source s JOIN [$DbName].dbo.Item i ON i.Id = s.Item_Id WHERE s.Object IS NOT NULL AND DATALENGTH(s.Object) > 0 AND i.TypeId IN (31,32,33,34) ORDER BY s.Item_Id"
    $mr = $mcmd.ExecuteReader([System.Data.CommandBehavior]::SequentialAccess)
    while ($mr.Read()) {
      $mItem = [string]$mr.GetValue(0)
      $mItemType = [int]$mr.GetInt32(1)
      $mSourceType = [int]$mr.GetInt32(2)
      $mLen = [int64]$mr.GetInt64(3)
      $entry = [ordered]@{
        item_id = $mItem; item_type = $mItemType; source_type = $mSourceType;
        byte_length = $mLen; token = $null; sha256 = $null; status = "ok"
      }
      if ($mLen -gt $maxBlob) {
        $entry.status = "oversized"; [void]$media.Add($entry); continue
      }
      if (($totalBlob + $mLen) -gt $maxTotal) {
        $entry.status = "total_oversized"; [void]$media.Add($entry); continue
      }
      $token = [guid]::NewGuid().ToString("N")
      $target = Join-Path $BlobDir ($token + ".bin")
      $fs = $null; $sha = $null
      try {
        $fs = [System.IO.File]::Create($target)
        $sha = [System.Security.Cryptography.SHA256]::Create()
        $buf = New-Object byte[] 1048576
        [int64]$offset = 0; [int64]$remaining = $mLen
        while ($remaining -gt 0) {
          $want = [int][Math]::Min([int64]$buf.Length, $remaining)
          $read = $mr.GetBytes(4, $offset, $buf, 0, $want)
          if ($read -le 0) { break }
          $fs.Write($buf, 0, $read)
          [void]$sha.TransformBlock($buf, 0, $read, $null, 0)
          $offset += $read; $remaining -= $read
        }
        [void]$sha.TransformFinalBlock([byte[]]@(), 0, 0)
        $fs.Close(); $fs = $null
        if ($remaining -ne 0) {
          $entry.status = "read_error"
        } else {
          $entry.token = $token
          $entry.sha256 = [BitConverter]::ToString($sha.Hash).Replace("-", "").ToLowerInvariant()
          $totalBlob += $mLen
        }
      } catch {
        $entry.status = "extract_error"
      } finally {
        if ($fs) { $fs.Close() }
        if ($sha) { $sha.Dispose() }
        if ($entry.status -ne "ok") { try { Remove-Item -Force -ErrorAction SilentlyContinue $target } catch {} }
      }
      [void]$media.Add($entry)
    }
    $mr.Close()
  }
  # Keep manifest compact: one entry per media/PDF source, no file contents.
  $out.media = $media
  $json = $out | ConvertTo-Json -Depth 6 -Compress
  [System.IO.File]::WriteAllText($OutputFile, $json, (New-Object System.Text.UTF8Encoding($false)))
} finally {
  try {
    $cmd = $conn.CreateCommand(); $cmd.CommandText = "IF DB_ID(N'$DbName') IS NOT NULL BEGIN ALTER DATABASE [$DbName] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; DROP DATABASE [$DbName]; END"; $cmd.ExecuteNonQuery() | Out-Null
  } catch { }
  $conn.Close()
}

'''


class NvpFormatError(ValueError):
    """Raised when a native project file cannot be detected or loaded."""


def detect_nvp_format(path: str | Path) -> str:
    """Return ``nvp-project``, ``nvpx-project`` or raise :class:`NvpFormatError`."""
    p = Path(path)
    if not p.is_file():
        raise NvpFormatError(f"NVivo project file not found: {p}")
    suffix = p.suffix.lower()
    head = b""
    try:
        with p.open("rb") as fh:
            head = fh.read(65536)
    except OSError as exc:
        raise NvpFormatError(f"cannot read NVivo project file: {exc}") from exc
    mdf_magic = head[:4] == NVP_MAGIC
    sa_magic = head[:8] in (
        b"\x00\x00\x00\x00\x00\x00\x09\x00",
        b"\x03\x00\x00\x00\x5e\xba\x7a\xda")
    sa_vendor = (
        b"SQL Anywhere" in head
        or (b"Sybase" in head and b"SAP" in head)
        or b"Sybase Inc., Copyright" in head)
    if mdf_magic and (suffix == ".nvpx" or sa_magic):
        raise NvpFormatError(
            "conflicting project signature: SQL Server MDF header inside a "
            "file marked as SQL Anywhere .nvpx")
    if sa_magic and suffix in (".nvp", ".nvp15"):
        raise NvpFormatError(
            "conflicting project signature: SQL Anywhere header inside a "
            "file marked as .nvp/.nvp15")
    if sa_magic or sa_vendor or suffix == ".nvpx":
        if mdf_magic:
            raise NvpFormatError(
                "conflicting project signature: SQL Server MDF header inside "
                "a SQL Anywhere .nvpx file")
        return "nvpx-project"
    if suffix in (".nvp", ".nvp15") or mdf_magic:
        return "nvp-project"
    raise NvpFormatError(
        f"unsupported native project file (expected .nvp/.nvp15 Windows "
        f"SQL Server project or .nvpx Mac SQL Anywhere project): {p.name}")


def _powershell() -> str | None:
    candidates: list[str] = []
    env_ps = os.environ.get("QUALIX_POWERSHELL")
    if env_ps:
        candidates.append(env_ps)
    for name in ("powershell", "powershell.exe", "pwsh", "pwsh.exe"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    if platform.system() == "Windows":
        root = os.environ.get("SystemRoot", r"C:\Windows")
        candidates.append(os.path.join(
            root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"))
    for cand in candidates:
        if cand and Path(cand).is_file():
            return cand
    return None


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def run_nvp_bridge(path: str | Path, *, timeout: int = 600,
                   media_dir: str | Path | None = None) -> dict[str, Any]:
    """Attach a temporary copy of an NVivo ``.nvp`` to SQL Server LocalDB and
    return the bridge JSON payload (see legacy_project).

    When *media_dir* is given, original PDF/picture/audio/video bytes are
    streamed into that private temporary directory and described by the
    payload ``media`` manifest (never embedded in JSON).
    """
    p = Path(path)
    fmt = detect_nvp_format(p)
    if fmt == "nvpx-project":
        from .nvpx_macos import run_nvpx_bridge
        return run_nvpx_bridge(p, timeout=timeout)
    if platform.system() != "Windows":
        raise NvpFormatError(
            "native .nvp loading requires Windows with SQL Server LocalDB "
            "(the Windows desktop database engine); on macOS open/convert the "
            "project in the macOS desktop app to .nvpx, export QDPX/QDC, or "
            "run the Windows loader on a Windows host")
    ps = _powershell()
    if ps is None:
        raise NvpFormatError(
            "PowerShell is required to reach SQL Server LocalDB for .nvp "
            "loading but was not found")
    try:
        with p.open("rb") as fh:
            head = fh.read(64)
    except OSError as exc:
        raise NvpFormatError(f"cannot read NVivo project file: {exc}") from exc
    if head[:4] != NVP_MAGIC:
        raise NvpFormatError(
            "file does not look like an NVivo Windows SQL Server project "
            "(.nvp MDF page header missing); if this is an encrypted/backup or "
            "newer format, export QDPX/QDC from NVivo instead")

    db_name = "qualix_nv_" + uuid.uuid4().hex[:10]
    with tempfile.TemporaryDirectory(prefix="qualix-nvivo-") as td:
        tmp = Path(td)
        copy_path = tmp / "project.nvp"
        script_path = tmp / "nvivo_bridge.ps1"
        out_path = tmp / "payload.json"
        try:
            shutil.copy2(p, copy_path)
        except OSError as exc:
            raise NvpFormatError(f"cannot prepare temporary project copy: {exc}") from exc
        script_path.write_text(_BRIDGE_SCRIPT, encoding="utf-8")
        bridge_args = [
            ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
            "Bypass", "-File", str(script_path),
            "-InputFile", str(copy_path), "-DbName", db_name,
            "-OutputFile", str(out_path),
        ]
        if media_dir is not None:
            md = Path(media_dir)
            md.mkdir(parents=True, exist_ok=True)
            bridge_args += ["-BlobDir", str(md)]
        cmd_env = os.environ.copy()
        if media_dir is not None:
            max_blob, max_total = media_limits()
            cmd_env["QUALIX_NVP_MAX_MEDIA_BYTES"] = str(max_blob)
            cmd_env["QUALIX_NVP_MAX_MEDIA_TOTAL_BYTES"] = str(max_total)
        try:
            proc = subprocess.run(
                bridge_args,
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=timeout, env=cmd_env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired as exc:
            raise NvpFormatError(
                f"reading NVivo project timed out after {timeout}s; the "
                "project may be very large or SQL Server LocalDB may be busy") from exc
        except OSError as exc:
            raise NvpFormatError(f"could not run LocalDB bridge: {exc}") from exc
        if proc.returncode != 0 or not out_path.is_file():
            detail = (proc.stderr or proc.stdout or "").strip()
            # The bridge never prints row data, only LocalDB/attach errors.
            detail = " ".join(detail.split())[:500]
            raise NvpFormatError(
                "could not attach/read NVivo project via SQL Server LocalDB "
                f"(install/start SQL Server LocalDB, or set QUALIX_NVIVO_SQL_"
                f"INSTANCE): {detail or 'unknown bridge error'}")
        try:
            payload = json.loads(out_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise NvpFormatError(
                f"NVivo bridge returned unreadable JSON: {exc}") from exc
        if not isinstance(payload, dict) or any(
                k not in payload for k in _NVP_BRIDGE_KEYS):
            raise NvpFormatError(
                "NVivo bridge payload is missing required project tables")
        return payload


def import_nvp_project(project: Project, path: str | Path, *,
                         timeout: int = 600) -> dict[str, Any]:
    """Load a real NVivo Windows ``.nvp`` project into *project*.

    The source file is only read (a temporary copy is attached and dropped).
    The whole import is one undoable ``legacy.import`` command group.
    """
    p = Path(path)
    fmt = detect_nvp_format(p)
    sha_before = _file_sha256(p)
    if fmt == "nvpx-project":
        from .nvpx_macos import import_nvpx_project
        return import_nvpx_project(project, p, timeout=timeout)
    with tempfile.TemporaryDirectory(prefix="qualix-nvivo-media-") as media_td:
        media_dir = Path(media_td)
        payload = run_nvp_bridge(p, timeout=timeout, media_dir=media_dir)
        sha_after = _file_sha256(p)
        if sha_before != sha_after:
            raise NvpFormatError(
                "NVivo project file changed while it was being read; aborting import")
        report = import_legacy_export(project, payload, media_dir=media_dir)
    proj_rows = payload.get("project") or []
    version = proj_rows[0].get("Version") if proj_rows else None
    report = dict(report)
    report.update({
        "format": fmt,
        "source_file": p.name,
        "source_sha256": sha_before,
        "nvivo_version": str(version) if version else "",
        "native_entities": {
            "items": len(payload.get("items") or []),
            "sources": len(payload.get("sources") or []),
            "coding_references": len(payload.get("coding_references") or []),
            "roles": len(payload.get("roles") or []),
            "users": len(payload.get("users") or []),
            "event_log": len(payload.get("event_log") or []),
            "datasets": len(payload.get("datasets") or []),
        },
    })
    return report
