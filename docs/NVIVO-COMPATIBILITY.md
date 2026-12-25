# Native NVivo project compatibility: research and implementation notes

**English** | [中文](zh/NVIVO-COMPATIBILITY.md)

Date: 2026-12-25

## 1. Summary

- An NVivo project is neither SQLite nor a single custom binary container:
  - **Windows `.nvp` / `.nvp15`**: a Microsoft SQL Server database file (MDF page
    format). NVivo attaches the project to a SQL Server LocalDB instance
    installed with NVivo (NVivo 15/14: `QSRNVIVO20.6`; NVivo 11/12:
    `QSRNVIVO12`; the generic `MSSQLLocalDB` instance can also be used).
  - **macOS `.nvpx`**: a SQL Anywhere database file requiring a SQL Anywhere
    engine/ODBC driver; LocalDB cannot open it on Windows.
  - NVivo also supports **QDPX (QDA-XML)**, **QDC (codebook XML)**,
    Excel/CSV survey files and some report/search exports.
- "Full compatibility" therefore has two layers:
  1. **Native loading where practical**: direct `.nvp` reading on Windows
     (implemented and verified against two official real samples, including one media-bearing mixed-methods project).
  2. **Mac `.nvpx`, encryption and older versions**: these need SQL Anywhere or
     conversion in NVivo itself; a pure-stdlib SQL Anywhere page parser is not
     realistic. Use actionable errors plus QDPX/QDC or Windows conversion paths.
- The existing bridge JSON path (`import-legacy`) is preserved; the native
  `import-nvivo` command reuses the same importer to avoid two semantics.

## 2. Format and access techniques

- `.nvp` header: `01 0F 00 00` (SQL Server data page header); the file is one
  MDF data file and the log is rebuilt by SQL Server on attach.
- `CREATE DATABASE ... ON (FILENAME = N'copy.nvp') FOR ATTACH_REBUILD_LOG`
  attaches a **temporary copy** to LocalDB. `DROP DATABASE` deletes that copy,
  so the user's original file must never be attached directly.
- Core tables (verified on a real NVivo 14/15 sample; the schema is broadly
  similar to NVivo 10/11 but columns differ):
  - `Item`: central object tree (`TypeId`: 0 folder, 2 text source, 3 memo,
    4 external, 16 code node, 17 matrix, 19 relationship type, 20 attribute,
    21 attribute value, 33/34/48 picture/PDF/dataset source, 50 dynamic set,
    51/52 file/case classification, 62 case, 66 sentiment code, 14
    matrix/result connection node, and others).
  - `Source`: PlainText, raw Object/binary, MetaData/Properties/
    ImportProperties XML, LengthX/Y/Z. Dataset columns live in
    `Source.MetaData`; rows live in the dynamic table `Dataset_<source-guid>`.
  - `NodeReference`: coding references; StartX/LengthX are text offsets,
    StartY/StartZ/OfX are dataset row/column/character positions, and
    CompoundSourceRegion_Id links a region.
  - `CompoundSourceRegion`: media/PDF/embedded regions.
  - `Role`: parent and attribute relations (0 folder/container, 1 node
    parent, 2 top-level ordering, 6 attr-value, 7 node-value, 13 class-attr,
    14 node-category, 15 node/aggregate, and others).
  - `Annotation`, `Link`, `Query`, `Matrix`, `Category`, `SearchFolder`,
    `FrameworkMatrix`, `DatasetTracking`, `EventLog`, `ExtendedItem`,
    `UserProfile`, `UserGroup`, `Member`, `ItemAuthorisation`, `Lock`,
    `DeletedRecordTracking`.
- Name encoding: Windows databases store Item.Name/Project.Title with the
  key=887 character shift codec (decoded by `namecodec.py`); the real sample
  round-trips to readable titles and names.
- Password protection: project Properties may contain ReadPassword/
  WritePassword. The loader does not decrypt passwords; this needs further
  research, or a prompt asking the user to remove the password and export QDPX.
- Permissions/locking: the project is a local database file. Mounting a
  read-only copy avoids write locks; copy first for concurrent use (the loader
  already copies).

## 3. Implemented in this repository

- `src/qualix/importers/nvp_project.py` (public entry, detection, dispatch)
  - `detect_nvp_format(path)`: reads up to a 64 KiB prefix and recognises
    `nvp-project` / `nvpx-project` from MDF and SQL Anywhere signatures and
    vendor strings; conflicting or corrupt headers are rejected up front.
  - `run_nvp_bridge(path)`: for Windows `.nvp`, copies the original to a temp
    directory, attaches it to LocalDB via embedded PowerShell
    (`System.Data.SqlClient`), dynamically enumerates table columns (skipping
    large binary columns), emits JSON compatible with the legacy bridge, and in
    `finally` drops the temporary database and cleans up. It tries
    `MSSQLLocalDB`, `QSRNVIVO20.6`, `QSRNVIVO12` and
    `QUALIX_NVIVO_SQL_INSTANCE`; `nvpx-project` lazily dispatches to
    `nvpx_macos.run_nvpx_bridge`.
  - Dynamic `Dataset_*` tables are exported as `complete: true` with every row
    ordered by RowId and column descriptors (no more `TOP 50`; configurable
    ceiling `QUALIX_NVP_MAX_DATASET_ROWS=100000`, exceeding it fails loudly
    rather than truncating). Decimal/integer/large IDs are emitted as
    invariant strings, SQL null is preserved separately from empty strings,
    dates use ISO, and the exported count is checked against SQL
    `COUNT_BIG(*)`.
  - `import_nvp_project(project, path)`: verifies the original SHA-256 before
    and after reading, calls `legacy_project.import_legacy_export`, records one
    undoable `legacy.import` command group, and reports format, version,
    source hash and native entity counts.
  - `.nvpx` is disabled by default and handled by `nvpx_macos.py` (section 8)
    only with the explicit gate, SQL Anywhere runtime and connection string;
    otherwise it returns an actionable error recommending QDPX/QDC or
    conversion.
- `src/qualix/importers/nvp_datasets.py` (native v5 dataset materialization)
  - Parses `<DatasetColumns>` in `Source.MetaData`: physical `ColumnN` maps to
    metadata document order while `DisplayOrder` is stored separately;
    Decimal to number, Integer to integer, String to text, Boolean to boolean,
    Date to date, CodeableString to codable/text.
  - Each dataset row becomes one generated per-response text source
    (`Heading: answer` blocks); each nonempty codable cell becomes a
    `regions(kind='cell')` row. Writes `datasets`, `dataset_columns`,
    `dataset_rows`, `dataset_value_tracking` and `dataset_row_payloads`; the
    anchor keeps a survey summary with no participant answers.
  - Case binding: uses `SurveyImportClassificationId` and
    `SurveyImportRespondentColumnIndex` to match decoded case names/
    identifiers inside classification members with unique NFC matching,
    excluding the `SurveyImportCaseLocationId` ancestor. 519 rows bind to 519
    existing cases with no duplicates.
  - Coordinates: native `StartY` is the 1-based `RowId` (`row_index = RowId - 1`
    via a RowId lookup, safe for non-contiguous IDs); `StartZ` is the physical
    `ColumnN` ordinal; `StartX/LengthX` are cell-local code-point offsets and
    `OfX` is the cell length. Region references store cell-local offsets; the
    document offset is `region.start_x + ref.start_x`.
  - References: 6,312 ordinary cell references map to a generated response
    source plus cell region with `ref_type='coding'`, preserving
    `start_y=row_index`, `start_z=column` and `of_x` as native provenance. Six
    whole-column references (`StartY=-1`/`ReferenceTypeId=4`) stay on the anchor
    as `ref_type='rows'` (`start_y=NULL`, `start_z=column`). 52 auto-code
    references have `LengthX = OfX + 4`; they are explicitly treated as
    whole-cell coverage and counted in `dataset_span_adjusted`. Type 14 result
    nodes (11,147) remain skipped and are reported exactly in
    `skipped_reference_reasons`.
- `src/qualix/importers/nvp_attributes.py` (typed attribute helpers)
  - ExtendedItem `DataType` mapping (0=text, 1=integer, 2=number, 3=date,
    4/5=text with diagnostic, 6=boolean). A native type is kept only when every
    actual assignment converts; otherwise the attribute conservatively falls
    back to text and increments `attributes_special_value_fallback` (for
    "Unassigned"/"Not Applicable" sentinels).
  - Assignments preserve decoded text in `value_text` and populate
    `value_number`/`value_date`/`value_bool`. Observation dictionaries are not
    auto-converted into closed `attribute_options`; only explicit domains
    should create options.
- `src/qualix/cli.py`
  - `qualix --project out.qlx import-nvivo sample.nvp [--merge] [--title]
    [--timeout]`.
  - `import-legacy` auto-detects `.nvp/.nvp15/.nvpx` and routes to the native
    loader.
- `desktop/src-tauri/src/main.rs`
  - Open Project accepts `.qlx` and `.nvp/.nvp15/.nvpx`.
  - Selecting `.nvp` creates a unique sibling `.qlx` (never overwriting),
    converts via the sidecar `import-nvivo`, then opens it; a command-line or
    `QUALIX_PROJECT` `.nvp` path behaves the same.
  - `.nvpx` shows an actionable conversion message.
- `src/qualix/importers/nvpx_macos.py`
  - Default-disabled macOS `.nvpx` SQL Anywhere adapter skeleton: runtime
    discovery, temporary copy, read-only engine arguments, explicit
    credentials, `Deleted=0` filtering and the shared payload; see section 8.
- `tests/test_nvivo_native.py`, `tests/test_nvivo_datasets.py`,
  `tests/test_nvpx_macos.py`
  - Format detection/error tests; with `QUALIX_NVIVO_SAMPLE=<real .nvp>` the
    real-file integration tests run (import, title, counts, self_check, search,
    Undo audit, unchanged original hash/mtime, CLI non-empty gate, dataset
    gates). `.nvpx` gates use fake DB-API and fake engine tests.

## 4. Real NVivo sample verification results

Official downloadable sample:
`https://download.qsrinternational.com/Document/NVivo14/SampleProjects/Top%20High%20School%20Alumnae%20Survey%20(NVivo%20R14.23.0).nvp`

- Size: 71,630,848 bytes; header `01 0f 00 00`; Project.Version `20.8.0.3`.
- Original SHA-256 after loading:
  `a40f43902c8428f5055b5d89372257f2d05f4b61398589ed944d0bc18762d364`; mtime
  unchanged.
- Attaching a temporary copy and reading takes about 15-20 s; 31 database
  tables plus many views; `Item` 2,543 rows, `NodeReference` 17,465 rows,
  `Role` 15,840 rows, `EventLog` 4,166 rows, one dynamic Dataset table (27
  columns).
- Imported project: title `Top High School Alumnae Survey 01032020`, codes 104,
  cases 520, attributes 19, attribute values 9,861, coding references 6,318,
  sources 3 (2 text + 1 dataset anchor) + 519 generated response sources + 3
  memos, sets 8 (3 dynamic + 5 static), links 32, queries 13, matrices 16.
  `self_check().ok=True`, v5 consistency passes and the audit chain is valid;
  search, codebook, cases and APIs (`/api/v1/project`, `/api/v1/codes`,
  `/api/v1/cases`, `/api/v1/codebook/tree`, `/api/v1/matrices`,
  `/api/v1/datasets/{anchor}`, `/api/v1/reports/summary`) respond normally; one
  undo/redo restores datasets, regions and references exactly.
- Dataset acceptance gates (aligned with Codex high and measured): datasets 1,
  rows 519, columns 25 (codable 6, classifying 19), response sources 519, cell
  regions 2,608 (equal to nonempty cells across the 6 codable columns), case
  bindings 519/519 (0 unmatched, 0 duplicate identifiers), 18 classifying
  columns match attributes by name directly (the 19th attribute derives from a
  codable column and `Respondent ID` is the identifier column; both are
  reported in diagnostics), cell refs 6,312 + whole-column refs 6 = 6,318,
  skipped 11,147 all `unmapped_target_type:14` (450 distinct result nodes),
  `dataset_span_adjusted=52`.
- Consumer gates: `coding.coded_text` returns exact cell text for cell refs
  (2,000 checked, 0 differences); `coverage_for_source`/`coverage_for_code`
  project cell refs into response text and merge them; `sources_for_scope` on
  the dataset anchor expands to 519 response sources (the summary is not
  evidence); `case code --row --col` resolves anchor coordinates to the
  response source/region and passes attachment checks; the React source detail
  API adds `region_start_x`/`region_kind` and the Sources/Coding readers
  highlight native selections on response text.
- Row payloads: `dataset_row_payloads` (v5 additive, primary key
  `(dataset_id,row_index)`, composite cascading FK) stores an ordinal-indexed
  array of original lexical values (null and empty string preserved). It is
  covered by legacy-import undo/redo snapshots, deleted on privacy withdrawal
  and included in the global journal invalidation set; a targeted withdrawal
  test confirms `Great service` no longer appears in payloads or
  `command_journal`.
- QDPX projection: ordinary code/sentiment cell refs (3,991) project to response
  source document offsets as standard `PlainTextSelection`; case-target cell
  refs (2,321) and whole-column refs (6) are preserved through extension
  projection. Real-sample export/import returns 6,318 references (2,321
  case-target, 6 rows-type, 0 region-bound) with no import losses and a valid
  self-check; the loss report adds `coding_references.cell_projected`
  (`partial`).
- Hardening (wave 3 aligned with Codex high): attribute typing ownership now
  resolves through `attr_owner_value` (native integer attributes such as
  `01 Year graduated` are stored as integer; sentinel-containing attributes
  stay text and are never overridden by numeric inference). The verified sample
  stores 1 typed attribute, 18 conservative text fallbacks, 9,342
  `dataset_row_attributes` provenance links (18 matched classifying columns x
  519 cases), and reports the 19th derived attribute as incomplete provenance.
  Identity validation rejects missing/duplicate RowIds, duplicate column
  ordinals and unsupported sparse ordinals; duplicate respondent identifiers
  and missing classification membership leave rows unbound (never widening to
  all cases); invalid complete datasets report `dataset_unavailable` for their
  references instead of falling through. The canonical span resolver handles
  code points and UTF-16 units (rejecting ambiguous units and surrogate
  splits) and accepts only the verified `StartX=0`, `OfX` explicit,
  `LengthX=OfX+4` whole-cell overhang. Reference counters reflect actual
  inserted rows.
- Recovery and scale (Wave 5): ordinary item/dataset deletion snapshots
  `dataset_row_payloads`, so undo restores all 519 payloads byte-for-byte;
  deletion and FK-modified snapshot helpers use connection-local temporary ID
  sets instead of unbounded `IN (...)` parameters. A deterministic 10,000-row
  x 25-column synthetic dataset (60,000 cell regions, 100,000 references)
  completes import, deletion, undo and redo with exact counts, valid audit
  chain and self-check. After snapshot/journal memory optimizations, three
  untraced runs median 43.1 s import, 10.5 s undo, 7.9 s redo, 0.48 s dataset
  delete and 16.2 s withdrawal with 142.1 MB journal and 304.4 MB database;
  an allocation-traced run peaked at 1006 MiB (within the 1 GiB target) with
  72.0 s traced import time.
- History: the parity matrix discrepancy is explained by one coding created on
  2010-07-22 after the saved matrix was generated on 2010-06-28; the historical
  reconstruction matches 32/32 cells (asserted in `tests/test_parity.py`) while
  live semantics remain 30/32.

## 5. Known gaps and next steps

P0 (real-project usability):
1. **Survey datasets**: core pipeline is complete (complete row export,
   per-response sources, cell regions, dataset tables, case binding, reference
   mapping, row payloads, withdrawal purge, QDPX projection, reader highlights).
   The Sources workspace includes a privacy-aware dataset grid with row and
   column pagination, return-state preservation, cell navigation and
   evidence-only provenance diagnostics/repair. Remaining: explicit
   select-domain options policy, UTF-16 offset validation and other version
   samples.
2. **Mac `.nvpx`**: SQL Anywhere reading. A default-disabled adapter skeleton
   exists (section 8); runtime, credentials, connection isolation, extraction
   timeout and fidelity still need validation on a real Mac project. Until
   then prefer QDPX/QDC or Windows conversion.
3. **Password-protected projects**: attaching an `.nvp` with Read/Write
   password may still succeed (NVivo passwords are not SQL Server encryption);
   verify readability and either refuse or open read-only per policy. Embedded
   `Source.Object` PDF/picture/audio/video bytes are now streamed into
   `source_blobs` with validation and diagnostics; linked/external media files
   are still not resolved.
4. **Typed attributes**: basic mapping is implemented (ExtendedItem DataType to
   text/integer/number/date/boolean plus typed value fields) with conservative
   text fallback for native sentinel values. Remaining: explicit option
   domains, more version DataType samples, full typed-value coverage in QDPX
   and reports.
5. **Executable queries/matrices/sets**: imported items currently keep raw XML
   (`legacy_options_xml`/`legacy_criteria_xml`), so 13 queries/16 matrices
   cannot run/export in Qualix. Parse NVivo query/matrix options or report
   explicit losses without overstating support.
6. **Type 14 and other unmapped nodes**: loss reasons are reported
   (`skipped_references`); decide whether to represent them as result/matrix
   nodes or discard them safely.

P1 (completeness/experience):
- NVivo 10/11 older column differences (the script reads columns dynamically,
  but some table/role semantics may differ; older samples are needed).
- `.nvcx` captures, `.nvpx` deeper fidelity, report `.nvr`/`.nvx`, QDC sets and
  folder semantics; external real QDPX archive fixture regressions.
- Users/groups/permissions and EventLog history migration/audit (currently
  basic users/links only; event_log is not in the Qualix audit chain).
- Streaming bridge for large projects (current JSON is 15 MB+; 100k refs may
  need pagination/streaming or a temporary SQLite staging database).
- UI: native import progress/failure details, preview/selection of entities
  (like Import Project Report), uploading `.nvp` through the local engine in
  browser scenarios.

## 6. Verification

```powershell
$env:PYTHONPATH = "src"
$env:QUALIX_NVIVO_SAMPLE = "C:\path\to\TopHighSchoolAlumnae.nvp"
python -m pytest tests/test_nvivo_native.py tests/test_nvivo_datasets.py -q
python -m qualix.cli --project out.qlx --json import-nvivo "C:\path\to\sample.nvp"
```

Desktop: open Qualix, File > Open Project, select `.nvp`; a sibling `.qlx` is
created automatically and opened.

## 7. macOS compatibility (NVivo for Mac / `.nvpx`)

- NVivo for Mac stores projects as `.nvpx`, backed by **SAP/Sybase SQL
  Anywhere** rather than SQL Server (NVivo 10 Mac uses SQL Anywhere 12; NVivo
  11+ uses SQL Anywhere 16). `.nvpx` is a 4 KiB-page database whose common
  prefixes are `00 00 00 00 00 00 09 00` or `03 00 00 00 5E BA 7A DA` and which
  contains `Sybase`/`SAP`/`SQL Anywhere` version strings near the start.
- NVivo for Mac bundles the SQL Anywhere runtime (`dbeng16`/`dbsrv16`,
  `dbcapi`/`sqlanydb`); the on-demand Windows NVivo ProjectConverter also ships
  SQL Anywhere 16 plus `BlankMacProject.nvpx` to convert `.nvpx` to `.nvp`
  (major versions must match; Mac 16+ projects usually cannot be opened by an
  older converter).
- Qualix's cross-platform target architecture is a **shared bridge payload plus
  OS adapters**:
  1. Windows `.nvp` -> SQL Server LocalDB attach of a temporary copy
     (implemented and verified).
  2. macOS `.nvpx` -> detect NVivo for Mac (or a runtime given by
     `QUALIX_SQLANY_ENGINE`) -> copy to a temp directory -> start a temporary
     personal database server (local/Unix socket only) -> read the
     `wiwalisataob2aaf` schema tables/views with `sqlanydb`/SQL Anywhere DB-API
     (the Mac schema has `Deleted` soft-delete columns and INSTEAD OF DELETE
     triggers, so queries must filter `Deleted=0`) -> emit the same JSON
     payload -> stop the engine and clean up -> `import_nvp_project` reuses
     `legacy_project` to import `.qlx`.
  3. On Windows/macOS without a local SQL Anywhere runtime, `.nvpx` returns an
     actionable error: install/open NVivo for Mac, export QDPX/QDC, or open
     `.nvpx` in Windows NVivo and save as `.nvp`.
  4. macOS has no LocalDB for `.nvp` (SQL Server MDF): optionally use a local or
     container SQL Server (Docker `mssql/server` + `pymssql`/`pyodbc`, or a
     remote Windows SQL Server), otherwise convert in Windows NVivo to
     `.nvpx`/QDPX/QDC. Pure-Python MDF parsing is not recommended for
     production (compressed records, LOBs and version page formats are
     complex).
- Practical cross-compatibility paths:
  - Mac users: read `.nvpx` directly in Qualix macOS (requires SQL Anywhere 16;
    prefer reusing the engine bundled with NVivo for Mac).
  - Windows users: read `.nvp` directly (implemented); for `.nvpx`, convert in
    Windows NVivo (produces `.nvp`) or export QDPX/QDC.
  - Without any NVivo runtime: QDPX/QDC is the only open interchange path
    independent of proprietary engines (NVivo's own QDPX export omits queries,
    matrices and some annotations; see the NVivo manual notes at 579-584).
- Current status: Windows `.nvp` native loading is complete; the macOS `.nvpx`
  SQL Anywhere adapter skeleton exists but is disabled by default (section 8).
  This machine has no SQL Anywhere runtime or real populated `.nvpx` sample, so
  it cannot honestly be called verified yet (empty NVivo 10/11 Mac samples only
  exercise detection/gating). macOS desktop packaging also needs a macOS runner
  to build and sign (Tauri cannot cross-compile from Windows).

## 8. macOS `.nvpx` implementation gates and design decisions (2026-12-25)

After design review, the existing Windows `.nvp` flow stays unchanged while a
shared architecture and a default-disabled `.nvpx` adapter skeleton are landed:

- Module split: `nvp_project.py` remains the public API/detection/dispatch and
  integrity checks with the Windows LocalDB bridge; `nvpx_macos.py` owns SQL
  Anywhere runtime discovery, temporary database lifecycle and extraction;
  `legacy_project.py` shares mapping, transactions and undo.
- Detection reads up to a 64 KiB prefix and recognises SQL Server MDF
  `01 0F 00 00` and SQL Anywhere 4 KiB page signatures/vendor strings;
  extensions are routing hints only. Conflicting signatures and corrupt files
  are rejected before any engine starts.
- `.nvpx` is disabled by default. It is attempted only with
  `QUALIX_ENABLE_NVPX=1` and a trusted local SQL Anywhere runtime
  (`QUALIX_SQLANY_ENGINE` or an installed desktop app's bundled `dbeng16`);
  otherwise the Python adapter returns an actionable error recommending
  QDPX/QDC or conversion. CLI/desktop no longer hard-reject `.nvpx` early.
- Runtime discovery: `QUALIX_SQLANY_ENGINE`, `QUALIX_SQLANY_HOME`,
  `SQLANYSHOME`, macOS app bundles or standard install paths. Requires
  `dbeng16` (`dbsrv16` only when explicitly allowed), the `dbcapi` library and
  the optional `sqlanydb` driver (`pip install .[nvpx]`; collected by the
  sidecar build when present).
- Temporary copy plus read-only/shared-memory-only candidate arguments
  (`-x none -xs none -r -ga`, `LINKS=ShMem;AutoStart=NO`). Credentials are
  never guessed: the connection string is supplied explicitly through
  `QUALIX_SQLANY_CONNECT`. Start/extract/stop paths use bounded timeouts, owned
  processes are terminated in `finally`, and the original SHA-256/mtime are
  verified before and after.
- Extraction uses DB-API `cursor.description` dynamic columns and a read-only
  allowlisted schema `wiwalisataob2aaf`; when a `Deleted` column exists it
  forces `Deleted = 0`. Missing core tables fail, missing optional tables are
  reported. Mac name encoding and Unicode offsets still need verification on a
  real Mac project.
- Test gates A/B are implemented in `tests/test_nvpx_macos.py` (detection and
  conflicts, default-disabled gate, runtime discovery, fake DB-API Deleted
  filtering/core validation, fake engine read-only args and cleanup, missing
  credentials fail-closed) alongside the existing Windows real-sample
  regression. Gates C/D/E (macOS runtime, real Mac project, signed
  distribution) still need a macOS runner and a real `.nvpx` sample; do not
  claim production support before verification.
- macOS packaging: on a native runner build frontend -> PyInstaller sidecar
  (optional sqlanydb) -> Tauri `.app`/`.dmg` with `.icns`; if SQL Anywhere 16 is
  Intel-only, start with x86_64 and validate Rosetta/arm64 on Apple Silicon;
  code signing/notarization are release gates.

## 9. Native media extraction fixture (2026-12-25)

The official Lumivero/QS sample **Wellbeing OWN Phase1** (47 MB, SHA-256
`8deb996c2e37748dae37bafad89550e44c7380eeaa15203cac2b6b1b9d89dc6a`, downloaded
from the public QSR sample-project URL and kept outside the repository) was
probed with LocalDB. Its `Source.Object` column stores original binary content:
14 PDF sources carry valid `%PDF-` bytes (14,284,394 bytes total); two video
sources (`Item.TypeId=32`) have zero-length `Source.Object` and are therefore
external/unembedded rather than extractable byte streams.

The bridge now streams `Source.Object` for media/PDF item types (31-34)
sequentially via `GetBytes` into private temporary files, bounded by
`QUALIX_NVP_MAX_MEDIA_BYTES` (64 MiB per object) and
`QUALIX_NVP_MAX_MEDIA_TOTAL_BYTES` (256 MiB per import), and emits a compact
manifest (source ID, opaque token, source/item type, byte length, SHA-256,
status). The Python importer validates token format, length, hash and file magic
against the mapped subtype, streams validated bytes into content-addressed
`source_blobs`, deduplicates identical content, updates `sources.blob_sha256`
and metadata, and records structured diagnostics for missing content, oversized
objects, unsupported types, format mismatches and staging errors. Raw bytes are
never placed in JSON, reports or journal snapshots; undo/redo restores the blob
reference and GC preserves blobs referenced by journal snapshots. On the
Wellbeing fixture the import extracted 14 PDFs and reported two
`missing_content` video diagnostics; the original `.nvp` SHA-256 was unchanged.
Linked/external media files are not resolved and no network access is used.

Import reports from this release use `report_version: 2` and include a
`compatibility` summary (`status`, `metadata_only` counts for queries,
matrices and imported dynamic sets, and `unsupported` flags for event history
and group permissions), plus `media_skip_reasons`. Imported dynamic sets with
opaque native criteria report `executable: false` and `count: null`; attempting
to evaluate them or use them as a query scope returns an explicit
`legacy_criteria_unsupported` error rather than an empty result. Embedded media
budgets are enforced independently in both the bridge and Python with
`QUALIX_NVP_MAX_MEDIA_BYTES` / `QUALIX_NVP_MAX_MEDIA_TOTAL_BYTES`.

Native fidelity guards added after the media wave: a project whose native
`Project` row carries non-empty `ReadPassword` or `WritePassword` values is
refused before any write (remove the password in the vendor application or
export QDPX/QDC). Imported legacy matrices expose `executable: false` and
`execution_reason: legacy_options_unsupported`; rerun and cell drill-down
requests fail explicitly instead of presenting an empty matrix. The QDPX
loss-report preflight accepts `redaction=none|masked|consented` so users see
mode-specific omissions before exporting. Authoritative select-domain metadata
was not present in the verified native samples; observed-value inference stays
limited to survey CSV/XLSX import and is recorded in
`dataset_inferred_options` with a `choices_inferred` warning.
