# Qualix Roadmap

Status snapshot: **2026-12-25** · v0.1.0 · open-source AGPL-3.0-or-later release.

Legend: ✅ shipped · 🧪 implemented behind a gate / needs real-world validation · 🚧 in progress · ⏳ planned

## ✅ Shipped

- **Core project engine** - single-file `.qlx` SQLite WAL schema v5, transactional migrations, backfill, backup/restore, self-check, rescue export.
- **Audit & undo** - hash-chained `event_log` (append-only via triggers; consent withdrawal deliberately scrubs and reseals it), command journal, undo/redo across most edits (items/sources/coding/annotations/cases/links/sets/matrices/frameworks/reports/AI runs/imports).
- **Sources & coding** - text/Markdown/DOCX/PDF/HTML/RTF/ODT/CSV/XLSX import, encoding/NFC handling, FTS5 search, transcripts/regions, hierarchical codebook, span coding, coverage, in-vivo coding, keyboard caret mode.
- **Cases, classifications & surveys** - typed attributes/options, values, case links, classification sheets, survey dataset import, row/cell coding, crosstabs.
- **Analysis & reports** - coding queries/QQL, matrices, crosstabs, human-vs-AI comparison, reliability, frameworks, co-occurrence graph/visualisations, report/export pack (XLSX/DOCX/PDF/HTML/MD/JSON/GraphML).
- **Privacy & consent** - consent registry, purpose-scoped AI consent, withdrawal purge + tombstone + vacuum, PII masking/pseudonyms, privacy revision fences.
- **AI foundation** - offline fake provider, OpenAI-compatible providers (local/BYOK), grounded suggestions, human confirmation, autonomy policy/lock, provider preview + one-way consent tokens, prompt library + chat, AI-use statement, MCP server (read + opt-in write tools).
- **Interchange** - REFI-QDA QDPX export/import with XSD validation, extension v2 and loss report v2; QDC codebook exchange.
- **Native Windows NVivo import** - `.nvp` via temporary copy + SQL Server LocalDB bridge → `.qlx`; verified against one official NVivo R14.23.0 sample (6,318 of 17,465 reference rows imported; the rest reported as skipped, predominantly Type 14); desktop Open Project auto-conversion. `.nvp15` shares the path but is not separately verified.
- **React workbench + Tauri desktop shell** - Windows release build; file/project switching, native menus, branded **Qualix** UI.
- **Performance** - codebook/coding indexes, bulk merge, virtualised tables/trees, memoized source highlights, benchmark script.

## 🧪 Needs validation / gated

- **macOS `.nvpx` (SQL Anywhere) native adapter**
  - Runtime discovery (`dbeng16`/`dbsrv16`, `dbcapi`, optional `sqlanydb`), default-disabled gate (`QUALIX_ENABLE_NVPX=1`), explicit credentials (`QUALIX_SQLANY_CONNECT`), temp-copy read-only lifecycle, `Deleted=0` filtering, shared bridge payload.
  - **Not yet validated** on macOS with SQL Anywhere runtime + real populated `.nvpx` sample; empty NVivo 10/11 Mac samples only exercise detection/gating.
- **Windows `.nvp` fidelity beyond core entities**
  - Core import verified on one R14.23.0 sample; dataset table/cell references, typed attributes, original media blobs, and query/matrix executability are partial. `.nvp15` and other NVivo versions still need verification.
- **Matrix parity edge case**
  - In the local parity fixture, matrix `Views on fishing decline by fishing involvement` matches **30 of 32 cells exactly**; row 5 (`Due to regulations`) columns 0 and 2 differ by +1. The cause is still to be identified (possibly connection-node/role semantics); the parity test documents the discrepancy rather than hiding it.
- **macOS desktop build**
  - Tauri/PyInstaller build path exists; `.app`/`.dmg`, `.icns` packaging, code-signing/notarization, and Apple Silicon/Intel validation still required on a macOS runner.

## 🚧 In progress / next priorities

1. **Native NVivo fidelity**
   - Complete survey dataset extraction (`Dataset_*` full rows, dataset columns, row/cell regions and `StartY/StartZ/StartX` reference mapping), including explicit case↔dataset row binding.
   - Typed attributes/options from `ExtendedItem`/`Source.MetaData` (Integer/Decimal/Date/Boolean/select).
   - Preserve original PDF/image/audio/video bytes in `source_blobs`; event log/users/groups migration; password-protected projects.
   - Executable mapping for imported queries, matrices, dynamic sets, or explicit loss reporting.
   - Decide how to represent or safely discard unmapped Type 14 matrix/result connection nodes, and validate the encoder/offset handling against more samples.
2. **macOS `.nvpx` Gate C/D/E**
   - Gate C: SQL Anywhere runtime schema probe on macOS (empty NVivo 10/11 Mac samples; verify connection isolation, no network, extraction timeouts and no orphan processes).
   - Gate D: real populated Mac project fidelity (codes/cases/attributes/coding/multilingual offsets/annotations/search/undo).
   - Gate E: signed/notarized `.app`/`.dmg`; verify with and without NVivo installed; Intel + Apple Silicon compatibility.
   - Harden the adapter's extraction timeout and connection-isolation guarantees (currently untested against a real engine).
3. **Cross-platform loading UX**
   - In-app native import panel: file picker/upload, preview, loss/conflict report, entity selection, progress and cancel.
   - Desktop drag-and-drop and file associations (`.qlx`, `.nvp`, `.nvpx`, `.qdpx`, `.qdc`).
   - macOS `.nvp` fallback path (documented conversion via NVivo or optional SQL Server container) - no silent unsupported path.
4. **Interchange fidelity**
   - More real-world external QDPX fixtures (from other tools) and QPA/XSD edge cases.
   - Fuller QDC folder/set fidelity and round-trip tests.
   - Complete QDPX loss-report fidelity items still listed in the internal backlog (redaction warnings/consent UI, unlinked-memo purge policy, dry-run/preflight).
5. **Scale & streaming**
   - Streaming QDPX archive I/O and large native bridge/dataset streaming (currently bounded but JSON-based).
   - Larger synthetic benchmarks (100k+ references), virtualised reference inspector improvements.
6. **Release engineering**
   - CI matrix (Windows + macOS), reproducible wheel/sidecar builds, signed desktop artifacts, release notes, issue templates.
   - Optionally Linux desktop builds.

## Mainstream parity watchlist

Capabilities mature commercial suites commonly offer that Qualix does not yet match
(see the comparison table in [`README.md`](README.md)):

- **Rich media workflow** - original audio/video/image blob ingestion, waveform/player coding and transcript sync. Built-in ASR/OCR stay non-goals; transcripts can be imported as text.
- **Network/visual editors** - Qualix has co-occurrence graphs and charts, but no full draggable network or mind-map editor yet.
- **Multi-user cloud collaboration** - not planned: Qualix is single-user local by design; sharing is via project copies, backups and QDPX/QDC exports.
- **Vendor-managed AI transcription/summarisation tiers** - Qualix stays optional, user-configured, language-model-only, with explicit consent and audit.

## ⏳ Planned / later

- NVivo `.nvb` backup recovery path (restore to temporary DB → `.nvp` adapter), `.nvcx` capture import, `.nvr`/`.nvx` report criteria.
- Full NVivo 10/11/12/14/15 version matrix with per-version fixtures and compatibility warnings; `.nvp15` validation.
- macOS Apple Silicon native packaging and notarization automation.
- Additional MCP tools and provider integrations (LLM chat only; no embeddings/reranking/ASR).
- Accessibility/localisation polish and broader automated UI E2E coverage.

## Non-goals

- No cloud lock-in or mandatory account.
- No automatic transcription/OCR, embeddings, reranking, or black-box sentiment/topic modelling.
- No network calls without explicit user configuration and consent.

See [`docs/NVIVO-COMPATIBILITY.md`](docs/NVIVO-COMPATIBILITY.md) for the detailed format notes and validation gates.
