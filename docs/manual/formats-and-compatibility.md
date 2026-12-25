# Project formats & native compatibility

**English** | [简体中文](../zh/manual/formats-and-compatibility.md)

## The `.qlx` project file

- A Qualix project is **one SQLite database** (WAL mode, schema v5): sources,
  codebook, coding references, cases, classifications, datasets, frameworks,
  matrices, consents, AI settings/prompts, audit log and command journal.
- While open, `-wal`/`-shm` siblings exist; use `qualix backup` (or close the
  app) before copying the file.
- Anything that can open SQLite can inspect a `.qlx`; the schema lives in
  `src/qualix/schema.sql`. Migration between schema versions is transactional
  and creates a `.vN.bak` backup first.
- Projects are unencrypted by design; disk encryption (BitLocker/FileVault) is
  the confidentiality boundary.

## REFI-QDA interchange (recommended)

| Format | Direction | Notes |
|---|---|---|
| `.qdpx` (project) | import/export | XSD-validated; Qualix extension sidecar preserves annotations, AI provenance, classification options/memberships, typed/see-also links, regions; **loss report** documents everything omitted. Redaction: `none` / `masked` / `consented`. |
| `.qdc` (codebook) | import/export | Names, colours, descriptions, category structure. Nicknames, aggregate flags and folder-vs-category distinction are not in QDC; JSON is lossless. |

QDPX/QDC is the reliable path between Qualix and other QDA tools, including
NVivo's own export functions.

## Native NVivo projects

| Input | Windows | macOS | Status |
|---|---|---|---|
| `.nvp` | ✅ native loader | conversion required | Verified on **one** official NVivo R14.23.0 sample |
| `.nvp15` | ⚠️ same path | conversion required | Not separately verified |
| `.nvpx` | conversion required | 🧪 experimental | Disabled by default; needs a real Mac + SQL Anywhere validation |

### How `.nvp` loading works (Windows)

1. Qualix copies the `.nvp` to a temporary directory (the original is never
   attached, written or deleted).
2. An embedded PowerShell bridge attaches the copy to SQL Server LocalDB
   (probing `MSSQLLocalDB`, `QSRNVIVO20.6`, `QSRNVIVO12`, or
   `QUALIX_NVIVO_SQL_INSTANCE`).
3. Tables (items, sources, coding references, regions, roles, annotations,
   queries, matrices, sets, users, event log, dynamic `Dataset_*` tables…) are
   dumped to a JSON payload; name encoding (key-887) is decoded.
4. The temporary database is dropped, the original file's SHA-256 is verified
   unchanged, and the payload is imported as one undoable command group.

Verified results on the official *Top High School Alumnae Survey*
(R14.23.0, Project.Version 20.8.0.3): 104 codes, 520 cases, 19 attributes,
9,861 attribute values, **6,318 of 17,465** `NodeReference` rows imported
(the rest are skipped and reported, predominantly Type 14 matrix/result
connection nodes), 3 sources + 3 memos, 8 sets, 13 queries, 16 matrices.

Survey datasets are materialized end to end: 519 rows become generated
per-response sources with 2,608 cell regions, all 519 rows bind to existing
cases by respondent identifier, 6,312 cell references map onto regions with
cell-local offsets (plus 6 structural whole-column references on the
dataset anchor), dataset-scoped queries expand to the response sources, and
`case code --row --col` resolves an anchor row/column to the right response.
Original row values are stored in `dataset_row_payloads` and purged on
withdrawal. QDPX projects cell selections onto response text (standard code
and sentiment selections, extension-preserved case-target and whole-column
references); the official sample round-trips all 6,318 references. Typed
attributes map from native `DataType` codes and fall back to text when native
sentinel values are present. Opening a dataset anchor in the Sources workspace
shows the **dataset grid** (server-paginated rows and columns with original
ordinals, masked previews, per-cell reference counts, cell-to-response
navigation, Open in Coding, and view restoration within the same privacy
revision). `dataset provenance <source-id>` reports attribute provenance
coverage; `dataset repair-provenance <source-id>` is a dry-run and
`--apply` only links live attribute values that the import journal proves came
from the payload.

Embedded original PDF/picture/audio/video bytes are streamed from native
`Source.Object` into content-addressed `source_blobs` with size, SHA-256 and
magic validation, deduplication, journal-safe references and undo/redo
preservation; missing, oversized, unsupported or mismatched content is reported
as explicit diagnostics (for example external/linked media with no embedded
bytes). Known limits after import: explicit select-domain options are not
created automatically, queries/matrices are stored as
metadata/raw XML (not executable), linked/external media files are not
resolved, password-protected projects are not handled, and `.nvp15`/older
versions are unverified. Details and roadmap:
[`docs/NVIVO-COMPATIBILITY.md`](../NVIVO-COMPATIBILITY.md).

### macOS `.nvpx` (experimental)

`.nvpx` is a SAP/Sybase SQL Anywhere 16 database, not SQL Server. The adapter
(`src/qualix/importers/nvpx_macos.py`) is **disabled by default**:

```bash
export QUALIX_ENABLE_NVPX=1
export QUALIX_SQLANY_ENGINE=/path/to/dbeng16        # or rely on discovery
export QUALIX_SQLANY_CONNECT="UID=...;PWD=...;..."  # credentials are never guessed
python -m qualix.cli --project out.qlx --json import-nvivo study.nvpx
```

It copies the file, starts a read-only, shared-memory-only engine, filters
soft-deleted rows (`Deleted = 0`), and reuses the same import path. Until it
is validated against a real populated Mac project (gates C/D/E in the
compatibility doc), treat it as a skeleton and prefer QDPX/QDC or converting
on Windows.

## Legacy bridge JSON

`import-legacy` consumes the JSON payload produced by the native bridges (or
your own tooling): tables for project, users, items, sources, extended items,
coding references, regions, roles, links, annotations, queries, matrices,
categories, search folders, framework matrices, dataset tracking, event log
and dynamic datasets. `.nvp`/`.nvp15`/`.nvpx` files passed to `import-legacy`
are routed to the native loader automatically.

## Other formats

- `.nvb` (NVivo backups), `.nvcx` (captures), `.nvr`/`.nvx` (report criteria):
  planned - see [ROADMAP](../../ROADMAP.md).
- Survey files (CSV/TSV/XLSX) and classification sheets have their own
  importers with strict validation (row/column limits, encoding detection,
  type checking) - see [Cases](cases-classifications.md).
- Media (audio/video/image) sources are on the roadmap; text/PDF sources are
  supported today and transcripts can be imported as text.
