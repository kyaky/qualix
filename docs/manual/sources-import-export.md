# Sources, import & export

**English** | [简体中文](../zh/manual/sources-import-export.md)

## Adding sources

In the React workbench: **Sources → Add** (or the Overview guide cards). The
**Add a source** modal has two tabs:

- **Paste text** - type/paste the transcript, or **Choose text file…**
  (`.txt`, `.md`, `.csv`; the browser reads it into the form). Name and text
  are both required.
- **Import local file** - an absolute **Local file path**. The **engine** reads
  the file from disk on the same machine (nothing is uploaded): TXT,
  Markdown, DOCX, PDF, HTML, RTF, ODT, CSV/TSV, XLSX. Encoding is detected and
  text is normalised to NFC.

After import the source opens in the reader with a **Coverage** meter, word
count and coded-passage counts. Sources can be renamed or deleted from the
reader header; deletion removes its coding/annotations (undoable). The
Sources list is flat - use `mkdir` / API to organise folders.

For PDF, picture, audio and video sources, the reader also shows an **Original
file** panel: stored originals can be previewed (images, PDF iframe, audio and
video with HTTP byte-range seeking) and downloaded. The content endpoint
serves bytes only with the current privacy revision, sends `no-store` and
non-sniff headers, and uses safe download names; HTML and unknown formats are
download-only. When an original is missing (for example external media in a
native import), **Attach local file…** validates a user-selected file against
the source format, copies it into the project blob store without retaining the
filesystem path, and records an undoable audit event.

PII scanning: projects default to scanning imported text for personal data;
warnings appear as a notice ("Possible personal data found …") and in the
Privacy tab. Per-call opt-out and project defaults are CLI/API features
(`import --scan-pii/--no-scan-pii`, `import-defaults`).

## Importing files from the CLI

```bash
# Any supported file into a folder
python -m qualix.cli --project study.qlx --json import "C:/data/Interview 01.docx" --into Interviews

# Explicit controls
python -m qualix.cli --project study.qlx --json import survey.xlsx \
  --name "Wave 1 survey" --duplicate-policy skip --consent-id <consent-uuid> --scan-pii

# Plain text (strict UTF-8; use `import` for encoding detection)
python -m qualix.cli --project study.qlx add-text "Field note 1" --file note.txt --into Interviews

# Project import defaults (duplicate policy, PII scan, consent linking)
python -m qualix.cli --project study.qlx --json import-defaults show
python -m qualix.cli --project study.qlx --json import-defaults set \
  --set '{"scan_pii_on_import": true, "pii_warn_threshold": 2, "duplicate_policy": "rename"}'
```

`--duplicate-policy rename|skip|replace|fail` controls name clashes. `--into`
accepts a folder id or path (`Interviews`, `Files/Interviews`).

## Survey import

See [Cases, classifications & comparison](cases-classifications.md#survey-import)
for the wizard and CLI plan workflow (`import-survey --auto-plan`,
plan JSON, `--dry-run`, `dataset list/show`).

## QDPX / QDC exchange (REFI-QDA)

![QDPX workflow](../screenshots/reports.png)

- **Export** (`QDPX` tab or `export-qdpx`): choose **Redaction** -
  `none` (full project incl. binary assets), `masked` (pseudonyms + PII
  patterns; offsets remapped; binaries omitted) or `consented` (only sources
  covered by active `sharing` consent). A **loss report** enumerates anything
  omitted or extension-only; it is embedded in the archive and optionally
  written beside it (`--loss-report`).
- **Import** (`QDPX` tab or `import-qdpx`): validate-then-import into a new
  project, or `--merge` into a non-empty one with a duplicate policy
  (`skip`/`rename`/`fail`). Everything lands as one undoable command group.
  Standard REFI-QDA content round-trips; Qualix-specific extras (annotations
  coordinates, AI provenance, classification options/memberships, typed and
  see-also links, regions) ride in the Qualix extension sidecar and are listed
  in the loss report for other tools.
- **Codebooks**: `codebook export --format qdc|csv|json|xlsx|docx` and
  `codebook import` (auto-detect, conflict policy, `--skip-invalid`,
  `--dry-run`). QDC keeps names/colours/descriptions/category structure but
  not nicknames/aggregate flags/folder-vs-category; JSON is lossless.

```bash
python -m qualix.cli --project study.qlx --json export-qdpx study.qdpx --loss-report study-loss.json
python -m qualix.cli --project imported.qlx --json import-qdpx study.qdpx --title "Imported study"
python -m qualix.cli --project study.qlx --json codebook export --format qdc --out codebook.qdc
```

## Native NVivo projects

| Input | Support |
|---|---|
| `.nvp` (NVivo Windows) | ✅ native on Windows via a temporary-copy + SQL Server LocalDB bridge; verified against one official NVivo R14.23.0 sample |
| `.nvp15` | same path, not separately verified |
| `.nvpx` (NVivo for Mac) | 🧪 experimental, disabled by default (`QUALIX_ENABLE_NVPX=1` + SQL Anywhere runtime + `QUALIX_SQLANY_CONNECT`) |

```bash
python -m qualix.cli --project imported-study.qlx --json import-nvivo study.nvp
python -m qualix.cli --project existing.qlx --json import-nvivo study.nvp --merge --title "NVivo import"
# legacy bridge JSON (auto-detects .nvp/.nvp15/.nvpx too)
python -m qualix.cli --project legacy.qlx import-legacy export.json
```

Survey datasets materialize end to end: every dataset row becomes a generated
response source with cell regions, rows bind to existing cases by respondent
identifier, and cell references/whole-column references are imported with
dataset coordinates. Typed attributes map from native metadata and fall back
to text when native sentinel values are present.

Embedded PDF/picture/audio/video bytes are extracted into content-addressed
`source_blobs` with SHA-256 validation and import diagnostics; linked/external
media files are not resolved. Known fidelity limits (reported in the import
result): queries/matrices imported as metadata/raw XML (not executable), and
explicit select-domain options are not created automatically. See
[Native formats](formats-and-compatibility.md) for the full picture.

## Reports & export pack

```bash
python -m qualix.cli --project study.qlx --json export --format xlsx --out study-pack.xlsx
python -m qualix.cli --project study.qlx --json export --format pdf --out report.pdf \
  --config '{"blocks":["summary","cases","matrices","frameworks"],"redaction":"masked"}'
python -m qualix.cli --project study.qlx --json export --format csv --dataset extracts --out extracts.csv
python -m qualix.cli --project study.qlx --json export --format graphml --out network.graphml
```

Formats: `xlsx`, `docx`, `pdf`, `html`, `md`, `csv`, `tsv`, `json`,
`graphml`. Config keys: `blocks`, `title`, `excluded_source_ids`,
`scope_ids`, `redaction` (`none|masked|consented`), `dataset`
(CSV/TSV only: `extracts|codebook|cases|memos`), `include_project_level`.
The React **Export project** dialog offers the same formats plus quick
exports (Codebook CSV, Quotes CSV, Summary Markdown) and always exports the
unredacted snapshot.

## Share packages

```bash
python -m qualix.cli --project study.qlx share --format zip --out share.zip --redaction masked
```

A self-contained, offline **HTML viewer** or **zip bundle**
(`index.html`, `data.json`, `manifest.json`) for stakeholders - no network
calls, no project settings, no AI state. Redaction: `masked` (default in the
UI), `consented sources only`, or `none` for internal use.

## Backup / restore / rescue

See [Getting started → Health, backup and recovery](getting-started.md#5-health-backup-and-recovery):
`backup` (consistent online copy), `restore` (validated atomic replace, with
`--allow-privacy-rollback` guard), `rescue` (salvage a damaged database),
`audit-verify` (hash chain).
