# qualix architecture

## 1. Goals

- A local-first qualitative data analysis (QDA) workbench covering the core
  workflow: import sources → code them → organise codes/cases/classifications
  → run queries (text search, word frequency, coding queries, matrix coding,
  crosstabs, coding comparison) → framework matrices → reports and graphs.
- **Single-file SQLite storage** per project (`*.qlx`), no server or database
  engine required.
- **Same codebase on Windows and macOS** (and Linux): Python 3.10+ shared core,
  local web UI served by the same process, one CLI. Minimal platform-specific
  code.
- Readable, portable project data and a reproducible test suite.

## 2. Why SQLite

| | Legacy desktop QDA project | qualix |
|---|---|---|
| Project file | server database (SQL Server LocalDB on Windows; SQL Anywhere on Mac) | `.qlx` - plain SQLite 3 file in WAL mode |
| Requires | database engine + desktop runtime + OS | Python 3.10+ and SQLite (stdlib) |
| Names | item names stored character-shifted (key 887) in the legacy schema | plain UTF-8 text |
| Full text | external Lucene index serialised into a blob table | SQLite FTS5 + Python matcher |
| Platforms | separate Windows and Mac engines | same `.qlx` on both platforms |

SQLite was chosen because it is built into Python on every platform, supports
concurrent readers/WAL, full-text search (FTS5), JSON1 and online backup in one
file, and one relational schema can cover the whole logical model without a
separate service.

## 3. Stack

- **Python 3.10+** - one codebase for Windows/macOS/Linux; no native build step.
- **SQLite 3** via stdlib `sqlite3` - storage + FTS5.
- **Starlette + uvicorn** - local HTTP API and web UI (localhost only by default).
- **Vanilla HTML/CSS/JS** - zero build step, served as static files.
- **Typer** - CLI.
- **lxml / pypdf** - import optional formats (HTML, PDF); `.docx` uses stdlib
  `zipfile` + XML.
- **pytest** - unit, integration and parity tests.

## 4. Module map

```
src/qualix/
  db.py            Project handle: open/create, PRAGMAs, transactions, lock, backup/restore/rescue, migrations
  lock.py          single-writer .qlx.lock, stale-lock recovery, sync-folder detection
  schema.sql       versioned SQLite schema (PRAGMA user_version = 3)
  constants.py     ItemType, SourceFormat, QueryType, DataType
  text.py          tokenizer, paragraph spans, span algebra
  namecodec.py     decoder for the legacy shifted item-name encoding (key 887)
  services/
    audit.py       append-only hash-chained event_log, command_journal, undo/redo, verify
    ai.py          AI runs/suggestions, verbatim grounding, human decisions, staleness,
                   consent-gated provider orchestration, idempotency, usage/cost
    providers.py   OpenAI-compatible HTTP adapter, config validation, safe config,
                   structured-output parsing, timeout/retry/cancel handling
    items.py       generic tree: create/rename/move/delete, hierarchical_name
    sources.py     text import + file extractors (docx/pdf/html/csv/xlsx), regions, FTS
    coding.py      codes + coding references + coverage statistics
    cases.py       cases, classifications, attributes, attribute values
    queries.py     coding query algebra, matrix coding, crosstab, comparison
    search.py      text search (phrase/all/any/boolean/wildcards) + word frequency
    framework.py   framework matrices and cell summaries
    matrices.py    persisted matrix results
    relations.py   relationships, see-also links, memo links
    sets.py        static sets + small dynamic-set evaluator
    memos.py       memos (stored as source rows with item type memo)
    reports.py     project summary data + markdown report, saved report items
    exports.py     deterministic XLSX/DOCX/HTML/MD/CSV/TSV/JSON/GraphML export pack
    visualization.py  sociogram centralities, co-occurrence graph, code hierarchy
    autocode.py    paragraph / speaker / heading auto-coding
    qdpx.py        REFI-QDA QDPX export/import + loss reports
  importers/
    legacy_project.py  legacy project export JSON → qualix project
  web/
    app.py         JSON API routes (legacy /api + /api/v1 aliases, OpenAPI) + Starlette app
    static/        index.html, app.js, style.css, fonts/ (classic single-page UI)
    static_next/   built React/Vite skeleton, mounted at /app/
  cli.py           Typer CLI (init, import, code, search, queries, report, serve,
                   backup, restore, check, rescue, undo, redo, audit-verify, audit-log)
frontend/          React 19 + TypeScript + Vite source (npm run build → static_next)
```

**Transaction model.** Mutating services call `Project.commit()`, which is a no-op while a transaction is active. `with project.transaction():` wraps a unit of work in a savepoint, commits once at the outermost boundary, and rolls the whole unit back on any exception (nested calls become savepoints). The HTTP API wraps each request in one transaction. `Project.close()` rolls back uncommitted work instead of committing implicitly.

**Storage reliability.** Opening read-write takes a single-writer sibling lock `study.qlx.lock` (pid/host/time; in-process handles share it; stale locks from dead local pids are reclaimed). `Project.open(..., readonly=True)` uses a read-only connection and never takes the lock; Web GET requests use this path (migrating once if needed). `Project.self_check()` reports schema version, `integrity_check`, foreign-key violations, required-table/project-row presence, audit-chain status and a cloud-sync folder hint (`OneDrive`/`Dropbox`/etc.). Migrations first write a sibling `*.vN.bak` backup and run inside one explicit transaction so failed DDL rolls back completely. `restore_backup()` validates a backup (SQLite integrity, supported schema version, required tables, project row, foreign keys, audit chain), copies it through SQLite's online backup API (including WAL pages), and atomically replaces the target; `rescue_database()` exports readable tables/rows (bytes base64-encoded) from a damaged database to JSON.

**Audit & undo.** Every mutation appends to `event_log` (monotonic `seq`, `prev_hash`/`hash` SHA-256 chain, canonical detail JSON, actor `user_id`). SQLite triggers reject UPDATE/DELETE on `event_log`. `command_journal` stores forward/inverse row snapshots for reversible services; `audit.undo_last()` / `redo_last()` apply the inverse/forward spec and append `undo`/`redo` audit events (new mutations clear the redo stack). `audit.command_group()` folds all child commands (e.g. a QDPX or legacy import) into one compound undo/redo entry while preserving per-step audit events. `audit.verify_chain()` recomputes the chain and locates tampering. Text edits re-anchor coding/annotation/region/link spans and strip unchanged binary `sources.content` from journal snapshots.

## 5. Data model

The logical model is aligned with the reference desktop QDA project model
(item + type-specific detail + role/link table), re-expressed with explicit
SQLite tables. See `schema.sql` for the DDL.

- `items` - one tree of everything visible in the nav pane. `type` is one of
  `folder | source | memo | code | case | classification | attribute |
  relationship_type | relationship | set | query | query_result | matrix |
  framework_matrix | model | report`. `hierarchical_name` is a materialised
  `A\B\C` path kept in sync on rename/move.
- `sources` - content of source items (and memos): `plain_text`, optional
  original bytes, JSON metadata, cached word/char counts. One row per item.
- `regions` - transcript segments / embedded regions with their own text and
  time or offset coordinates.
- `coding_references` - (code, source, optional region) + span
  (`start_x`, `length_x`, optional `start_y/length_y/start_z`, `cluster_id`).
  Rows are readable and foreign keys cascade on delete.
- `annotations`, `links` (kinds: `see_also`, `memo_link`, `relationship`).
- `attributes` + `classifications_members` + `attribute_values` - case and file
  classifications with typed values.
- `sets`, `set_members`; `queries`, `query_results`; `matrices`;
  `framework_matrices` + `framework_cells`; `models`; `reports`.
- `event_log` - append-only, hash-chained audit trail (triggers block UPDATE/DELETE);
  `command_journal` - mutable undo/redo journal of forward/inverse row specs.
- `source_fts` - FTS5 table over `sources.plain_text` (maintained by services;
  used to narrow candidate sources for whole-word ASCII searches).
- `ai_runs`, `ai_suggestions`, `ai_grounding_checks` - trusted AI layer (v3):
  raw provider output is stored in runs; suggestions stay in `suggested`
  state with a verbatim grounding check and source hash until an explicit
  human decision; confirmed suggestions link to the created coding reference
  via `coding_references.ai_suggestion_id` and the suggestion row. Text edits
  mark open suggestions `stale`; stale/ungrounded suggestions cannot be
  confirmed. Public `coding.code_span` cannot set `ai_suggestion_id`; only the
  guarded confirmation transaction writes that link, backed by a partial
  unique index. Forced edits re-ground existing AI references against their
  quote and retract drifted ones (pausing the suggestion as `stale` while
  preserving its decision history), and the source-edit journal snapshots
  `ai_suggestions` + references so undo/redo stay consistent. AI runs are
  journaled with forward/inverse row snapshots (new runs discard the redo
  stack and redo never calls the provider again). Generic reference
  delete/update refuses AI-linked references; deleting a code/folder pauses
  affected external suggestions as stale while snapshotting both sides of the
  link. `self_check` and restore validation cover every runtime-required
  table/column, partial-index uniqueness/columns/predicate, FK target column
  and ON DELETE action (plus no conflicting extra FKs), grounding-check
  presence, run↔suggestion provenance, strict integer coordinate/type/bounds
  checks and suggestion↔reference span/quote consistency; migrations run the
  same validation before commit and roll back on any failure. Undo/redo of
  item-deleting journal ops dynamically snapshots cascaded rows before applying
  (protecting legacy v3 journals with untracked AI runs), `items.delete` is one
  transaction, and legacy bulk import records a single reversible diff command.
- `consent_records`, `source_consents`, `consent_source_history`,
  `consent_tombstones` - privacy/consent layer (v4, AI-10). A consent record stores a pseudonym participant code,
  optional real name/contact/notes, status (`granted`/`pending`/`declined`),
  purposes (`analysis`/`quotation`/`sharing`/`ai_processing`), consent
  reference and canonical UTC `granted_at`/`expires_at` timestamps. Source-level
  links attach records to source items; a source is `consented` when at least
  one linked record is granted and unexpired (otherwise pending/expired/
  declined/not_recorded). Tombstones are append-only and immutable (triggers
  block DELETE and any UPDATE except `vacuumed: 0→1` and `maintenance_error`);
  they retain only consent id, participant code, purged source ids, reason,
  counts, method, timestamps and maintenance state - never names or content.
  Withdrawal (`services/privacy_purge.py`) runs one transaction: closure of
  requested source subtrees plus transitively `memo_link`-connected memos;
  reconciliation of every consent linked to any purged descendant source;
  deletion of regions/codings/annotations/links/AI runs/suggestions/grounding
  (and items with FKs); invalidation of derived snapshots (all report content
  cleared while configs are kept, all saved query results/matrices/models
  removed, framework config rows pruned and summaries cleared for removed rows
  and case rows connected to withdrawn sources); FTS rebuilt from surviving
  sources; undo/redo journal rows dropped when they match purge ids/literals or
  touch invalidated tables; affected `event_log` details redacted to
  `{"redacted":"consent_withdrawn"}` with the hash chain deterministically
  re-sealed (the `event_log_no_update` trigger is restored before commit and a
  new withdrawal event appended afterwards); settings `ai.consents`/
  `idempotency` cleared. `PRAGMA secure_delete = ON` is set before deletes;
  after commit a bounded-timeout `wal_checkpoint(TRUNCATE)` + `VACUUM` +
  checkpoint run (after-commit callbacks are truncated on savepoint rollback).
  If WAL truncation or VACUUM cannot complete (active reader), the tombstone
  stays `vacuumed = 0` with `maintenance_error` and `complete_pending_vacuum`
  (CLI `privacy vacuum`, `POST /api/v1/privacy/maintenance/vacuum`) retries.
  `restore_backup` refuses to overwrite a project containing tombstones not
  present in the backup unless `allow_privacy_rollback` is explicitly passed.
  Normal `items.delete` refuses any source with live `source_consents` links
  ("withdraw the consent or unlink before deleting"); unlink removes the
  persistent `consent_source_history` row, while legacy/raw deletions keep it
  so withdrawal still discovers historical source ids, reconciles other
  consents on the same sources, and purges journal/audit evidence. Invalidation
  deletes derived items through `_safe_delete_items` (children re-parented and
  hierarchical paths refreshed, never cascade-deleted); framework configs drop
  removed rows and summaries for removed/ancestor rows are cleared; saved
  report configs are stripped to structural/redaction policy fields (free-text
  titles dropped); journal purge only blanket-drops globally invalidated tables
  (`reports`, `query_results`, `matrices`, `models`) plus id/literal matches;
  pending audit command groups are cleared. FTS is dropped and recreated
  before VACUUM (stale shadow segments cannot survive); audit details are
  redacted across decoded JSON strings with case-insensitive/word-boundary
  literal matching (short names, name tokens, contacts, notes), and hashes are
  re-sealed only when the incoming chain verified; an already broken chain
  stays broken. Backups, exports and copies made before withdrawal are outside
  the database and must be destroyed separately.

### Concept mapping

| Reference desktop model | qualix |
|---|---|
| item table + object type id | `items` (+ `type`/`subtype`) |
| extended-item properties XML | `items.props` JSON / type detail tables |
| source row (plain text + metadata) | `sources` (content, plain_text, metadata) |
| compound source region | `regions` |
| node reference | `coding_references` |
| annotation / link | `annotations` / `links` |
| role table (parent, owner, classification, set membership…) | `parent_id`, FKs, `*_members` tables |
| query options XML | `queries.criteria` JSON |
| matrix options/layout/data XML | `matrices.config/layout/data` JSON |
| framework matrix layout XML | `framework_matrices.config` + `framework_cells` |
| Lucene index blobs | `source_fts` + in-process matcher |
| project stop-words XML | `project.settings.stop_words` JSON |

## 6. Coding and query semantics (implemented)

- **Coding references** are half-open spans over a source's `plain_text`
  (`[start_x, start_x + length_x)`), or over a region's `text` when
  `region_id` is set. Coordinates are **Unicode code points** (Python `len` /
  slicing), including astral-plane characters such as emoji. Browser clients
  using UTF-16 string indices must convert at the API boundary (the bundled
  SPA does this with `cpIndexToU16` / `u16IndexToCp`). Editing a source that
  has references/annotations/regions raises `ConflictError` (HTTP 409) unless
  `force=true`, which re-anchors spans for local edits by common prefix/suffix
  and clamps spans overlapping the edited region.
- **Coverage** merges overlapping plain-text source-level references
  (`ref_type='coding'`, `region_id IS NULL`) before dividing by length;
  region/media/row/non-character references are excluded so coverage ≤ 100%.
- **Coding query**: a criteria tree of `code_id` leaves and `AND` / `OR` /
  `NOT` / `NEAR(distance)` / `PRECEDING` / `SURROUNDING` nodes. `AND`
  intersects spans (returning the overlapping pieces); `OR` unions; `NOT`
  inside `AND` subtracts spans; `NEAR` keeps spans of the first operand within
  `distance` characters of the second; aggregate codes include descendants.
- **Matrix coding**: rows and columns are resolved to (source → intervals)
  predicates and cells count references, sources or characters.
- **Crosstab**: row/column attribute values, cells count cases.
- **Coding comparison**: per-source and overall percentage agreement and
  Cohen's kappa at the character level. The denominator is every source in the
  requested scope (or all project sources); uncoded sources count as
  "neither". Region-bound, non-character and row/column (dataset) references
  are excluded (`excluded_references`), and κ is `null` with
  `kappa_undefined_reason` when expected agreement is 1 (no variance).
- **Text search**: `phrase`, `all`, `any`, `boolean` (AND/OR/NOT with quoted
  phrases), case/whole-word/wildcard options; hits carry offsets and context.
  For whole-word, non-wildcard ASCII alphanumeric queries the FTS5 index is
  used to narrow candidate sources; everything else (CJK, partial words,
  wildcards, punctuation) scans source text so semantics are preserved.
  Whole-word boundaries are not applied to CJK/kana/Hangul terms.
- **Interop loss reporting**: `qdpx.export_qdpx()` writes
  `qualix-loss-report.json` into the archive (and optionally beside it);
  `import_qdpx()` returns `counts["losses"]` for unsupported elements/fields.
  Source elements map by format (`TextSource`, `PDFSource`, `PictureSource`,
  `AudioSource`, `VideoSource`); original bytes are stored under
  `Sources/files/` and described by `qualix-extension.json` (format, filename,
  SHA-256, size, verified on import). Non-standard coding references
  (case-target, memo, dataset row/column coordinates, non-character ref types)
  are preserved in the extension sidecar and restored on import inside the
  same command group; they are reported as `extension_only` in the loss
  report because external QDA-XML readers will not see them. Region-bound
  references remain reported losses. Audio/video transcript coding
  round-trips through `SyncPoint` + `TranscriptSelection` (position-based;
  timestamp-only sync points without `position` are reported as losses).
  CRLF is escaped as `&#13;`, NFD offsets are remapped to NFC, item names use
  reversible slash mapping, and archive paths resolve exact/unique suffix
  matches without ambiguous basename fallback.
- **HTTP API**: legacy `/api/*` routes and versioned `/api/v1/*` aliases share
  the same handlers. AI trust endpoints: `POST/GET /api/v1/ai/runs`,
  `GET /api/v1/ai/suggestions`, `POST /api/v1/ai/suggestions/{id}/confirm`
  (also reject/dispute), `GET /api/v1/ai/use-statement`. Malformed or
  non-object JSON bodies and wrong field types return 400; a confirmation that
  discovers stale source text commits the stale state and returns 409. The
  classic SPA exposes this as the **AI Review** view (`app.js`, `/`): runs
  sidebar, source/status/run filters, quote context highlighting, grounding
  chips, decision notes/actions, source navigation and a downloadable AI-use
  statement. Provider endpoints: `GET/POST /api/v1/ai/settings`,
  `POST /api/v1/ai/providers/preview` (data-scope preview + short-lived
  consent token; no network), `POST /api/v1/ai/providers/run` (requires the
  project AI switch and matching unused token). Keys resolve from
  `provider.api_key`/environment (`OPENAI_API_KEY`, `N1S_API_KEY`, or
  `QUALIX_AI_*`) and are excluded from safe config snapshots, runs, audit and
  QDPX. Consent tokens are stored only as SHA-256 digests bound to destination
  config + source/codebook/prompt/params fingerprints; one is claimed
  atomically before provider I/O. Real provider calls run in a worker thread
  with short transactions (claim -> network outside DB -> validate/save ->
  mark idempotency), refusing redirects/credential echo and mapping failures
  to 400/409/502/504 JSON. The AI Review view exposes the provider form with
  full expandable source/codebook/request preview, expiry-aware consent,
  generate/cancel, stable idempotency key and ARIA status/toggle. Real-provider
  paths enforce participant consent (`require_ai_consent`): linked sources need
  an active consent covering `ai_processing`; unlinked sources are allowed
  unless project `privacy.require_consent_for_ai` is enabled. Consent and source
  existence are rechecked inside `_reserve_submission`, preview token storage
  re-reads settings inside a transaction and re-validates source/consent, and
  `OpenAICompatibleProvider` invokes a `before_request` guard before every
  transport attempt including retries; withdrawal revokes outstanding
  preview/idempotency stores.
  Privacy endpoints: `GET/POST /api/v1/privacy/consents`,
  `GET/PATCH /api/v1/privacy/consents/{id}`,
  `POST /api/v1/privacy/consents/{id}/sources`,
  `DELETE /api/v1/privacy/consents/{id}/sources/{source_id}`,
  `POST /api/v1/privacy/consents/{id}/withdraw`, `POST /api/v1/privacy/sources/withdraw`,
  `GET /api/v1/privacy/source-states`, `GET /api/v1/privacy/tombstones`,
  `POST /api/v1/privacy/maintenance/vacuum`, `GET/POST /api/v1/privacy/pii/scan`,
  `GET /api/v1/privacy/pseudonyms?format=json|csv` (mapping contains real
  names: `no-store`, CSV formula-safe; `scan_pii` persists nothing),
  `GET/PATCH /api/v1/privacy/settings` (flag-only retention + AI consent policy).
  Export `config.redaction` supports `none`/`masked`/`consented`: `masked`
  uses `privacy.mask_export_data` (source descriptors pseudonymised by source
  id; participant/source names and name tokens replaced; PII tokens for
  email/URL/IP/phone; structural ids/enums/dates/counters untouched);
  `consented` admits only sources with active quotation/sharing consent and
  drops ambiguous derived material (mixed/unlinked/case-linked memos, memos
  under non-consented source/memo/case ancestors, cases and their extracts
  `case` labels, matrices, frameworks, relationships to non-allowed items);
  hierarchical paths are reduced to leaf names in sources/extracts/
  code-by-document/memos/graph nodes; summary annotations/matrices/frameworks
  counts respect the consented scope. Scrubbed reports keep structural
  redaction policy (custom titles dropped) so re-export cannot broaden sharing.
  Restore refuses newer tombstones unless `allow_privacy_rollback` is passed,
  fails closed if the target cannot be inspected and re-checks under the lock.
  React workbench Privacy workspace (`PrivacyPanel.tsx`) exposes consent cards,
  source states, PII scan, settings, mapping downloads, tombstones/retry and a
  scoped withdrawal confirmation that sends the confirmed `source_ids`; after
  withdrawals `fetchProject` drops cached active-source/search content for
  deleted items. QDPX export (`export_qdpx(..., redaction=...)`, CLI
  `export-qdpx --redaction`) supports `none`/`masked`/`consented`:
  `masked` builds a traced masking rule list (literal name/name-token/contact
  replacements then PII tokens) and remaps coding spans via
  `privacy.mask_text_with_positions` (boundaries inside replaced tokens widen to
  the token; trailing URL/email punctuation preserved), masks names/text of
  project/users/codes/cases/memos/sets/links, and excludes original binary
  assets + binary-only source formats; `consented` applies strict
  source/memo provenance rules, omits cases/variables and filters links/sets/
  extension refs; extension JSON records `redaction`.
  `/api/v1/openapi.json` lists the v1 surface with unique
  operationIds, path parameters and request/error shapes; `/api/v1/version`
  reports API/schema versions. Export endpoints: `GET /api/v1/exports/formats`
  (no DB open), `POST /api/v1/exports` `{format, config?, report_id?}` running
  in a worker thread from a read-only `BEGIN DEFERRED` snapshot (no writes,
  no lock, legacy v2 returns 409 without migration) returning binary bytes
  with `Content-Type` + `Content-Disposition` and typed OpenAPI schemas.
  Capability rules: XLSX rejects unsupported explicit blocks; CSV/TSV uses
  extracts or `dataset`; GraphML requires relationships only. Filters resolve
  exact source/memo/case sets (exact scope is passed to matrix/graph helpers
  without re-expanding subtrees; `hidden_item_ids` filters expanded operands).
  `fileio.py` shares atomic writes and project/lock/wal/shm sidecar/Windows
  trailing-dot path protection across `export`, `report`, `export-qdpx`,
  `rescue`, `backup`, `Project.backup` and QDPX services; output commands open
  read-only. Region quote ownership and legacy matrix compatibility are
  validated with explicit `self_check` region consistency. Classic Report view
  and React statusbar provide server download controls. `desktop/` adds a Tauri 2
  native-WebView shell that prefers a frozen PyInstaller Python sidecar
  (`resources/qualix-engine(.exe)`), falls back to `python -m qualix.cli` in dev,
  spawns the engine on a free loopback port, loads `/app/`, and kills the whole
  engine process tree on exit (Windows NSIS + MSI installers verified). The native
  menu offers Open/New Project (native `rfd` dialogs), Open Recent (persisted
  `recent_projects.json`), Exit, Edit, View and Help; switching projects starts
  the new engine first, then terminates the old tree, rebuilds the menu, and
  navigates the window (failed switches keep the current engine). Saved matrix reproducibility endpoints:
  `GET /api/v1/matrices`, `GET /api/v1/matrices/{id}` (recompute + staleness
  vs stored cells), `GET /api/v1/matrices/{id}/cell?row=&col=` (evidence
  drill-down restricted to row/column operand contributors). React workbench
  in `frontend/` builds to `/app/` (editable text coding workflow + exports)
  while `/` remains the classic SPA.
- **Word frequency**: Unicode word tokenizer, project/custom stop words, min
  length, percentages.

## 7. Cross-platform & maintenance

- No OS-specific code in the core; all paths use `pathlib`; storage is SQLite.
- The web UI avoids a JS build toolchain; `qualix serve` binds `127.0.0.1` by
  default (use `--host 0.0.0.0` deliberately).
- Single schema migration chain in `db._migrate` keyed by `PRAGMA user_version`.
- Tests run on Windows and macOS identically; parity fixtures are plain JSON
  files checked into `tests/fixtures/`.

## 8. Status

Done (v0.1):

- [x] Schema + core services + web API + SPA + CLI.
- [x] Query semantics: coding-query operators `AND/OR/NOT/NEAR/PRECEDING/
      SURROUNDING` with compatibility keys `(source, region, ref_type, start_y,
      start_z)`; aggregation over code subtrees; matrix cell = merged
      row/column reference intersection; crosstab over attribute values;
      Cohen's κ coding comparison.
- [x] Auto-code: paragraphs, speakers, Markdown headings.
- [x] REFI-QDA QDPX export/import, validated against the QDA-XML 1.0
      `Project.xsd`; legacy project export importer
      (`qualix.importers.legacy_project`).
- [x] Legacy key-887 name decoder, verified against probed vectors.
- [x] Parity tests against the reference sample project (8 tests, see
      `docs/PARITY.md`), 46 tests total green.
- [x] Cross-platform guardrails: NFC text normalisation on import,
      `qualix doctor`, single `user_version` migration hook, platform-neutral
      paths/UI.
- [x] Desktop-style web UI: title bar, ribbon, navigation pane, detail views,
      start page, bundled Lato fonts.

Not done / known limits:

- [ ] Direct reader for legacy server-backed project files - Windows-only;
      use the JSON export bridge instead.
- [ ] Legacy Mac project database reader (SQL Anywhere 16); interop stays on
      QDPX.
- [ ] WordNet synonym expansion / Snowball stemming in text search; exact
      Lucene hit parity not asserted.
- [ ] Dataset/case matrix rows and one matrix merge edge (see
      `docs/PARITY.md`); cloud AI/transcription; collaboration sync;
      spell-check; transcript editor; full annotations/memos/relations UI
      (API exists).
