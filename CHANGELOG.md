# Changelog

All notable changes to Qualix are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versions follow [Semantic Versioning](https://semver.org/) once past 1.0.

## [Unreleased]

## [0.1.4] - 2026-12-25

### Added

- Source original media access (Wave 9): `GET /api/v1/sources/{id}/content`
  now streams stored originals with single HTTP byte ranges, correct media
  types, `no-store`/`nosniff` headers, safe download names, privacy-revision
  fences and fresh-connection revocation checks; HTML/unknown formats are
  download-only. Media sources show an Original file panel with preview and
  download, and missing originals can be relinked through the validated,
  bounded multipart endpoint (`POST /api/v1/sources/{id}/original`) with
  confirmation, no persisted filesystem path and undo/redo journal support.

- Native fidelity and interchange guards (Wave 10): password-protected native
  projects (`ReadPassword`/`WritePassword`) are refused before any import write;
  imported legacy matrices expose `executable: false` /
  `legacy_options_unsupported` and reject rerun/cell evaluation instead of
  returning empty matrices; QDPX loss-report preflight accepts the planned
  `redaction` mode (`none`/`masked`/`consented`) so the UI discloses privacy
  omissions accurately before export.

- Operational reliability and CI (Wave 11): the native dataset benchmark now
  includes explicit dataset-anchor delete -> undo -> redo -> undo and a
  withdrawal step that checks removed row payloads and journal scrubbing;
  tests cover interrupted-import rollback, simulated disk-full media rollback
  and backup/restore preservation of blobs and audit; CI adds Python 3.10 and
  macOS validation, packaged-wheel static asset checks, frontend bundle
  freshness and a Windows desktop sidecar/shell check; a manual three-run
  performance workflow reports medians. Snapshot/journal memory was reduced
  (no-op journal copy avoidance, compact journal JSON, streaming post-import
  diff) and withdrawal no longer scans unrelated cases: 10k rows/100k refs
  three-run untraced medians are 43.1 s import, 10.5 s undo, 7.9 s redo,
  0.48 s dataset delete and 16.2 s withdrawal with 142.1 MB journal and
  1006 MiB traced peak.

## [0.1.3] - 2026-12-25

### Added

- Complete React workbench localization: translated the remaining specialist panels
  (cases, codebook and dialogs, compare, explore, framework matrices, logbook,
  reports, QDPX, AI, prompts/chat, search, memos, audit, export and edit dialogs)
  plus remaining App shell strings and classic workspace dynamic notices/statuses.
  Shared catalogs now contain 2,023 keys per locale with parity checks.

- Native integrity and transparent conversion (Wave 7): media storage now
  re-hashes the actual stream written/compared in `source_blobs`; duplicate or
  conflicting manifest entries are rejected deterministically; Python enforces
  the per-object and aggregate media budgets; binary duplicate checks prefer
  `blob_sha256`; import reports include `report_version: 2` with a compatibility
  summary; imported dynamic sets expose `executable: false`, `count: null` and
  reject evaluation instead of looking empty; QDPX extensions come from
  validated media containers with unknown-container loss entries; the desktop
  shell shows a localized conversion summary, truncates errors on UTF-8
  boundaries and native macOS `.nvpx` connections are bound to the temporary
  engine/database with an extraction deadline; the scale benchmark exercises an
  explicit dataset-anchor delete and undo/redo lifecycle.
- Localization closure (Wave 8): shared React dialog defaults, complete classic
  workspace HTML/JS catalog coverage, serialized locale persistence writes with
  a localized persistence-failure notice, stale classic preference hydration
  guard, non-clobbering classic status updates and corrected AI autonomy
  wording.

## [0.1.2] - 2026-12-25

### Added

- Native media extraction for `.nvp` imports: the LocalDB bridge streams
  `Source.Object` PDF/picture/audio/video bytes sequentially into private
  temporary files with a compact manifest (item ID, opaque token, length,
  SHA-256, status); the importer validates size, hash and magic, streams into
  content-addressed `source_blobs`, deduplicates identical content, records
  diagnostics for missing/oversized/unsupported/mismatched objects, keeps raw
  bytes out of journals and preserves blobs across undo/redo and GC. Verified on
  the official Wellbeing OWN Phase1 sample: 14 PDFs (14,284,394 bytes) extracted
  and two non-embedded video sources reported as `missing_content`.
- Offline application localization foundation: shared `en` and `zh-CN` JSON
  catalogs under `static/i18n/`, a React `I18nProvider` and classic workspace
  adapter with live switching, a cross-origin preference endpoint
  (`GET/PUT /api/v1/preferences/ui`) stored in user-level `preferences.json`,
  localized Tauri menu labels/dialogs, and initial translations for navigation,
  overview, source import, coding, privacy, survey import, dataset grid and
  classic workspace chrome.

## [0.1.1] - 2026-12-25

### Added

- Buy Me a Coffee support button in the README (header badge row + a short
  support section), bundled locally as `docs/assets/buy-me-a-coffee.png`.
- Screenshot gallery in the README (`docs/screenshots/`).
- User manual under `docs/manual/` (with optional MkDocs configuration).
- Native `.nvp` survey dataset fidelity: complete ordered dataset extraction,
  per-response sources with cell regions, 519 case bindings, cell-bound
  references (6,312) plus structural whole-column references (6), typed
  attribute mapping with conservative sentinel fallback, dataset-scoped
  queries, cell-aware coverage and `case code --row --col` resolution.
- Matrix parity discrepancy documented as historical drift, with a parity
  test asserting both live 30/32 and historical 32/32 (references present at
  matrix creation time).
- Row-scoped `dataset_row_payloads` storage with legacy-import undo/redo,
  withdrawal purge and journal invalidation coverage.
- QDPX cell-region projection: standard selections for code/sentiment refs,
  extension-preserved case-target and whole-column refs (6,318 verified
  round-trip on the official sample), plus `coding_references.cell_projected`
  in the loss report.
- Reader highlights for cell-region coding references on generated response
  sources (Sources and Coding workspaces).
- Native dataset verification wave: fixed attribute typing (ownership is now
  resolved through `attr_owner_value`, native types are kept only when every
  assigned value converts, failed/explicit native types never fall back to
  numeric inference), recorded `dataset_row_attributes` provenance for matched
  classifying columns so withdrawal removes response-derived values even when
  a case survives, rejected duplicate/missing RowIds and unsupported column
  ordinals, stopped widening missing classification membership to all cases,
  left duplicate respondent identifiers entirely unbound, narrowed the
  whole-cell overhang rule to the verified `LengthX = OfX + 4` case, added a
  canonical UTF-16/code-point span resolver (rejecting ambiguous units and
  surrogate splits), and counted inserted references exactly.
- Deterministic dataset scale benchmark (`scripts/bench_nvivo_datasets.py`) reporting
  build/import/undo timings, payload/journal/db sizes, traced peak memory and
  correctness flags.
- Reader coordinate fixes: code-point bounds in Sources highlighting, projected
  tooltip offsets, focus boundary segmentation and region-scoped
  `selected_text` validation.
- Dataset grid audit fixes (Codex high): validate response/case ownership from
  source metadata before consent or projection (prevents cross-row consent),
  require an exact privacy revision and propagate newer revisions to the
  parent invalidation flow, consume Coding deep links once per source/nonce
  and cancel them on navigation/error/privacy reset, reconcile region text
  against the current source span (and mark duplicate/ambiguous regions
  unavailable), preserve the document reader for non-per-response layouts,
  project region-local focus separately for the full document, batch consent
  queries, avoid wide-page SQL variable limits, cap offsets, validate snapshot
  scalar shapes, suppress row source/case IDs whenever navigation is disabled,
  and forward `region_id` in batch selected-text validation.
- Dataset grid: `GET /api/v1/datasets/{source_id}/grid` privacy-aware projection
  (Server `Cache-Control: no-store`, masked previews, identifier suppression,
  consent-state restrictions, pagination, live region evidence, per-cell code
  and case reference counts, whole-column reference counts) and the React
  `DatasetPanel` (sticky headers, paging, cell -> focused response passage,
  Open in Coding with the same selection, matched case links). Layouts other
  than per_response show an explicit unsupported state.
- Dataset recovery and replay safety (Wave 5): ordinary item/dataset deletion
  now snapshots `dataset_row_payloads` so undo restores original payloads
  byte-for-byte across repeated cycles and withdrawals afterwards are still
  scrubbed; item deletion and FK-modified snapshot helpers use connection-local
  temporary ID sets instead of unbounded SQL parameter lists, so large native
  imports (10k rows/100k references) delete, undo and redo without SQLite
  variable-limit failures; FK-modified dataset column snapshots are limited to
  actually affected mappings. Benchmark script reports SQLite variable limit,
  undo/redo timings, byte-exact journal sizes and baseline/import/undo/redo
  fingerprints.
- Dataset grid case links now preselect the target case in the Cases
  workspace (one-shot request; consumed once and cleared on missing targets,
  respects unsaved-attribute draft protection, and cancels on navigation or
  privacy invalidation).
- Dataset grid follow-ons (Codex Wave 5): optional `column_offset` and
  `column_limit` query parameters return `total_columns`, `column_offset`,
  `column_limit` and `has_more_columns`, preserve original ordinals and keep
  full-width payload validation; the React grid pages columns, preserves row
  page, column page, horizontal scroll and focused cell when returning within
  the same privacy revision, and keeps the sticky row header.
- Dataset provenance diagnostics and evidence-only repair (Codex Wave 5):
  `dataset provenance [<source-id>]` reports tracked/total rows, matched rows,
  expected/verified links, ambiguous and repairable values; `dataset
  repair-provenance <source-id>` is a dry-run by default and `--apply` inserts
  only links whose live attribute values are proven by the import journal,
  records `dataset.provenance_repaired` in the audit chain and touches the
  project.
- Bilingual documentation: English remains canonical and a Simplified Chinese
  mirror is available at `docs/zh/` (README, native-format notes, user manual)
  with language switches on every page.

## [0.1.0] - 2026-12-25

First public open-source release (AGPL-3.0-or-later).

### Core

- Single-file `.qlx` projects: SQLite WAL, schema v5 with transactional
  migrations, backfill, online backup/restore, self-check and rescue export.
- Hash-chained append-only `event_log`, command journal with undo/redo across
  items, sources, coding, annotations, cases, links, sets, matrices, framework
  matrices, reports, AI runs and imports.
- Sources: TXT/Markdown/DOCX/PDF/HTML/RTF/ODT/CSV/TSV/XLSX import, encoding
  detection, NFC normalisation, transcripts/regions, FTS5 full-text search.
- Coding: hierarchical codebook, Unicode code-point spans, coverage, in-vivo
  coding, keyboard/caret mode, coding stripes, split/merge/bulk-move tools.
- Cases & classifications: typed attributes, ordered option lists,
  classification sheets (CSV/XLSX), survey dataset import, row/cell coding,
  crosstabs.
- Analysis: coding queries + QQL, matrices, human-vs-AI comparison,
  reliability (κ), framework matrices, co-occurrence graph/visualisations.
- Reports & exports: saved reports, project summary, XLSX/DOCX/PDF/HTML/MD/
  JSON/GraphML export packs.
- Privacy & governance: consent registry, purpose-scoped AI consent,
  withdrawal purge + tombstone + vacuum, PII masking, pseudonyms, privacy
  revision fences.
- AI (optional): offline deterministic provider, OpenAI-compatible local/remote
  endpoints, source-verbatim grounded suggestions, autonomy policy, provider
  preview with one-way consent tokens, prompt library + chat, AI-use statement.
- Automation: CLI family, local HTTP API + OpenAPI docs, MCP server (read +
  opt-in write tools).
- Interchange: REFI-QDA QDPX export/import with XSD validation, Qualix
  extension sidecar and v2 loss reports; QDC codebook import/export.
- Native Windows `.nvp` import via temporary copy + SQL Server LocalDB bridge,
  verified against one official NVivo R14.23.0 sample; experimental macOS
  `.nvpx` adapter skeleton, disabled by default.
- React + TypeScript workbench and Tauri 2 desktop shell; Windows installers
  verified, macOS build path present but unvalidated.
- Performance: codebook/coding indexes, bulk merge, virtualised codebook,
  benchmark script (`scripts/bench_codebook.py`).
- Test suite: 1,200+ tests (parity tests using the local-only commercial-sample
  fixture skip when it is absent).
