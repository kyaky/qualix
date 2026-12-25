# Qualix Roadmap

Status snapshot: **2026-12-25** · v0.1.3 · open-source AGPL-3.0-or-later release.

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
- **Native Windows NVivo import** - `.nvp` via temporary copy + SQL Server LocalDB bridge → `.qlx`; verified against two official NVivo samples: Top High School Alumnae Survey (R14.23.0: 6,318 of 17,465 reference rows imported; the rest reported as skipped, predominantly Type 14) and Wellbeing OWN Phase1 (NVivo 20.0.0.2: 14 embedded PDFs extracted; two non-embedded videos reported as `missing_content`); desktop Open Project auto-conversion with a summary dialog. `.nvp15` shares the path but is not separately verified.
- **React workbench + Tauri desktop shell** - Windows release build; file/project switching, native menus, branded **Qualix** UI.
- **Performance** - codebook/coding indexes, bulk merge, virtualised tables/trees, memoized source highlights, benchmark script.

## 🧪 Needs validation / gated

- **macOS `.nvpx` (SQL Anywhere) native adapter**
  - Runtime discovery (`dbeng16`/`dbsrv16`, `dbcapi`, optional `sqlanydb`), default-disabled gate (`QUALIX_ENABLE_NVPX=1`), explicit credentials (`QUALIX_SQLANY_CONNECT`), temp-copy read-only lifecycle, `Deleted=0` filtering, shared bridge payload.
  - **Not yet validated** on macOS with SQL Anywhere runtime + real populated `.nvpx` sample; empty NVivo 10/11 Mac samples only exercise detection/gating.
- **Dataset lifecycle recovery and scale** (Wave 5)
  - Dataset anchor deletion snapshots `dataset_row_payloads`; undo/redo restores payloads exactly and withdrawal after restoration scrubs them.
  - Large delete/undo/redo paths use connection-local temporary ID sets, avoiding SQLite's variable limit (verified at 10k rows/100k refs and intermediate 1,900 rows).
- **Windows `.nvp` fidelity beyond core entities**
  - Survey datasets are materialized end to end (519 rows, 2,608 cell regions, 519 case bindings, 6,312 cell refs + 6 whole-column refs on the verified R14.23.0 sample) with per-response sources, row payloads, dataset row attribute provenance, dataset-scoped queries, cell-aware coverage/reader highlights, QDPX projection and `case code --row --col` resolution. The Sources workspace exposes a privacy-aware dataset grid with row and column pagination, return-state preservation, case links and evidence-only provenance diagnostics/repair (`dataset provenance`, `dataset repair-provenance --apply`). Embedded PDF/picture/audio/video bytes are streamed into content-addressed `source_blobs` with SHA-256/magic validation, dedup, diagnostics and undo/redo preservation (verified on the official Wellbeing OWN Phase1 sample: 14 PDFs, 14,284,394 bytes; two non-embedded videos reported as `missing_content`). Still partial: explicit select-domain options, provenance for the 19th derived attribute, linked/external media resolution, and query/matrix executability. `.nvp15` and other NVivo versions still need verification.
- **Matrix parity (resolved)**
  - The parity matrix discrepancy is historical: one `Due to regulations` coding was created after the saved matrix was generated, so the saved result matches 32/32 cells historically while live counting legitimately differs by +1 on two cells. `docs/PARITY.md` records the finding; live query semantics stay unchanged.
- **macOS desktop build**
  - Tauri/PyInstaller build path exists; `.app`/`.dmg`, `.icns` packaging, code-signing/notarization, and Apple Silicon/Intel validation still required on a macOS runner.

## 🚧 In progress / next priorities

1. **Native NVivo fidelity**
   - Explicit select-domain options policy, provenance for the derived attribute without a physical classifying column, and remaining dataset-grid polish (inline editing and raw payload downloads are intentionally out of scope).
   - Scale baseline verified on a 10k rows x 25 columns / 100k references synthetic run: import, delete, undo and redo complete with exact counts and valid audit/self-check (measured 60.8 s import with allocation tracing, 17.2 s undo, 31.9 s redo, 149.6 MB journal, 1.12 GB traced peak). Remaining optimization: reduce journal/snapshot memory and import time under the provisional 60 s budget (profiling-driven).
   - Resolve linked/external media files (embedded PDF/picture/audio/video bytes now stream into `source_blobs`); event log/users/groups migration; password-protected projects.
   - Executable mapping for imported queries, matrices, dynamic sets, or explicit loss reporting.
   - Validate the encoder/offset handling and Type 14 skip policy against more samples (`.nvp15`, older projects).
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
