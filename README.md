<p align="center">
  <img src="docs/assets/qualix-hero.svg" alt="Qualix - local-first qualitative data analysis workbench" width="100%" />
</p>

<h1 align="center">Qualix</h1>

<p align="center">
  <strong>English</strong> | <a href="README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  <strong>Qualix is an open-source, local-first alternative to NVivo.</strong><br/>
  Code interviews, organise evidence and explore themes in a portable SQLite project, with optional
  AI assistance and no mandatory account.
</p>

<p align="center">
  <em>Stop renting access to your own research.</em>
</p>

<p align="center">
  <a href="docs/manual/README.md"><strong>User manual</strong></a> ·
  <a href="ROADMAP.md">Roadmap</a> ·
  <a href="docs/NVIVO-COMPATIBILITY.md">Native format notes</a> ·
  <a href="CHANGELOG.md">Changelog</a>
</p>

<p align="center">
  <a href="LICENSE"><img alt="License: AGPL-3.0-or-later" src="https://img.shields.io/badge/license-AGPL--3.0--or--later-6f42c1.svg"></a>
  <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-3776ab.svg">
  <img alt="SQLite FTS5" src="https://img.shields.io/badge/storage-SQLite%20%2B%20FTS5-003b57.svg">
  <img alt="React + Tauri" src="https://img.shields.io/badge/UI-React%20%2B%20Tauri-2496ed.svg">
  <img alt="REFI-QDA QDPX / QDC" src="https://img.shields.io/badge/interchange-QDPX%20%2F%20QDC-2e7d32.svg">
  <img alt="Windows verified, macOS build path" src="https://img.shields.io/badge/platform-Windows%20verified%20%C2%B7%20macOS%20build%20path-555555.svg">
  <br><br>
  <a href="https://buymeacoffee.com/kyaky" target="_blank" rel="noopener noreferrer"><img src="docs/assets/buy-me-a-coffee.png" alt="Buy Me A Coffee" width="217" height="60"></a>
</p>

---

## Why Qualix?

Qualitative research deserves tools that keep the data in your hands: a project format you can
inspect, exports that preserve your codebook, and the freedom to open your own interviews next year
whether or not a vendor still sells a licence for it.

**Qualix takes a local-first approach:**

- **One project, one file.** Every study is a single portable `.qlx` SQLite database - copy it,
  archive it (use `qualix backup` or close the project first so `-wal`/`-shm` state is consistent),
  inspect it with any SQLite tool.
- **Undo and history you can inspect.** Most edits are journaled with undo/redo, and actions are
  recorded in a hash-chained event log. Some operations are deliberately irreversible: consent
  withdrawal purges data and reseals the audit history, and backups made earlier are not rewritten.
  An optional autonomy policy can auto-confirm low-risk AI actions inside an explicit allowlist;
  otherwise human confirmation is required.
- **Consent is part of the data model.** Participant consent, AI-processing consent, withdrawal
  purges and tombstones are represented in the schema and enforced by the service layer and API.
- **AI assists; you decide.** Grounded suggestions must quote the source verbatim. Provider calls
  are previewed, consent-gated and audited; the app works fully offline without any AI provider.
- **Interoperability without lock-in.** REFI-QDA QDPX/QDC import and export, plus native loading of
  Windows `.nvp` projects into `.qlx` (verified against two official NVivo Windows samples; see
  limitations below).
- **Open source, no telemetry.** AGPL-3.0-or-later; no cloud and no network calls unless you
  explicitly configure an AI provider. Windows desktop builds are verified; macOS packaging is
  implemented on a build path but has not yet been validated on a macOS runner.

## What you can do

| Area | Highlights |
|---|---|
| **Sources** | Import TXT, Markdown, DOCX, PDF, HTML, RTF, ODT, CSV/TSV, XLSX and pasted text; encoding detection, NFC normalisation, transcripts/regions, FTS5 search |
| **Coding** | Hierarchical themes/categories, Unicode code-point spans, highlights, coverage, in-vivo coding, keyboard/caret mode, coding stripes |
| **Codebook** | Tree/table workspace, split/merge, bulk move, favourites/shortcuts, colour/nickname/aggregate rollups, QDC import/export |
| **Cases & survey** | Cases, classifications, typed attributes, ordered option lists, classification sheets (CSV/XLSX), survey dataset import, row/cell coding |
| **Analysis** | Coding queries & QQL, matrices, crosstabs, human-vs-AI comparison, reliability, framework matrices, co-occurrence graph/visualisations |
| **Reports & export** | Saved reports, project summary, XLSX/DOCX/PDF/HTML/Markdown/JSON/GraphML export, QDPX loss report |
| **Privacy & governance** | Consent registry, purpose-scoped AI consent, withdrawal purge + tombstone + vacuum, PII masking, pseudonyms, privacy revision fences |
| **AI, optional** | Offline fake provider for deterministic tests, OpenAI-compatible local/remote endpoints, grounded suggestions, autonomy policy, provider preview/consent tokens, prompt library + chat, AI-use statement |
| **Automation** | CLI workflows, local HTTP API/OpenAPI, MCP server with read/opt-in write tools, undoable import command groups |
| **Desktop** | React workbench served locally; Tauri native shell (Windows installer verified; macOS build path not yet validated); offline English and Simplified Chinese UI catalogs covering the application interface |

## Inside the workbench

Screenshots from the bundled demo project (`PYTHONPATH=src python scripts/seed_demo.py`). Step-by-step instructions for every workspace are in the [User manual](docs/manual/README.md):

| | |
|---|---|
| **Code passages** - mouse/keyboard coding, highlights, reference inspector<br>![Coding view](docs/screenshots/coding.png) | **Codebook** - tree/table, roll-up counts, merge/split/import<br>![Codebook](docs/screenshots/codebook.png) |
| **Cases & classifications** - typed attributes, sheets, linking<br>![Cases and classifications](docs/screenshots/cases.png) | **Framework matrices** - case × code summaries for synthesis<br>![Framework matrices](docs/screenshots/framework.png) |
| **Explore** - co-occurrence and hierarchy graphs (SVG export)<br>![Explore visualizations](docs/screenshots/explore.png) | **Reports** - configurable blocks, redaction modes, downloads<br>![Reports](docs/screenshots/reports.png) |

A keyboard-friendly classic workspace (Queries, Matrices, Framework, Graph,
Reports) ships alongside the modern workbench:

![Classic workspace](docs/screenshots/classic-workspace.png)

### Distinctive workflows

| | |
|---|---|
| **Consent registry** - purposes, withdrawal purge + tombstones, pseudonyms, PII scan<br>![Privacy and consent](docs/screenshots/privacy.png) | **AI with guardrails** - preview exactly what is sent, grounded suggestions, autonomy policy<br>![AI and autonomy](docs/screenshots/ai-autonomy.png) |
| **Hash-chained audit** - every action filterable and exportable<br>![Audit](docs/screenshots/audit.png) | **REFI-QDA QDPX** - import/export with an explicit loss report<br>![QDPX import export](docs/screenshots/qdpx.png) |
| **Matrices & crosstabs** - codes × attributes with saved, re-runnable analyses<br>![Compare and matrices](docs/screenshots/compare.png) | **Search & saved queries** - phrase/any/boolean modes with one-click reruns<br>![Search](docs/screenshots/search.png) |

### Dataset grid

Native survey datasets open in a privacy-aware **dataset grid**: server-paginated rows and
columns, codable/classifying badges, per-cell region-bound code and case reference counts,
structural whole-column references, masked previews gated by consent state, and one-click jumps
to the exact response passage or into the Coding workspace. Returning to the grid keeps the row
page, column page, horizontal scroll and focused cell within the same privacy revision.

![Dataset grid](docs/screenshots/dataset-grid.png)

## How Qualix compares to mainstream QDA products

Qualix is not a clone of any product - it is an independent, local-first
workbench. The table below positions it against the two broad categories
researchers usually evaluate: mature commercial suites (e.g. NVivo,
ATLAS.ti, MAXQDA, Dedoose) and lightweight open-source tools (e.g. QualCoder,
Taguette, LibreQDA). Product capabilities change; check current vendor docs.

| Capability | Qualix | Commercial QDA suites | Lightweight open-source QDA |
|---|---|---|---|
| Runs fully offline on your machine | ✅ Windows verified; macOS build path unvalidated | ✅ Windows/macOS/web | ✅ mostly desktop |
| Project format you can inspect and copy | ✅ single portable SQLite `.qlx` | ◐ proprietary project databases; QDPX/QDC exchange | ◐ project files (often SQLite or XML) |
| Text coding, codebook, coverage | ✅ | ✅ | ✅ |
| PDF/DOCX/HTML/RTF/ODT/CSV/XLSX sources | ✅ | ✅ | ◐ varies |
| Audio/video/image coding, built-in transcription | ◐ text/PDF/dataset sources today; embedded PDF/picture/audio/video bytes extract into source_blobs; interactive AV/rectangle coding is on the roadmap; transcription/OCR are deliberate non-goals | ✅ strong media + AI transcription | ◐ limited |
| Cases, classifications, typed attributes, survey datasets | ✅ native; native `.nvp` survey import still partial | ✅ | ◐ varies |
| Coding queries/QQL, matrices, crosstabs, framework matrices, reliability | ✅ | ✅ | ◐ limited |
| Visualisations | ✅ co-occurrence graph + charts (no full network editor yet) | ✅ mature network/mind-map editors | ◐ limited |
| REFI-QDA QDPX / QDC interchange | ✅ with detailed loss reports | ✅ (coverage varies by tool) | ◐ varies |
| Import another tool's native project | ✅ Windows `.nvp` verified on two official samples; `.nvpx` experimental/gated | ◐ some suites offer converters | ✖ generally not |
| AI assistance | ✅ optional, local or BYOK, source-verbatim grounding, consent-gated, no embeddings/ASR by design | ✅ built-in (usually paid/cloud) | ✖ / ◐ varies |
| Multi-user cloud collaboration | ✖ single-user local by design | ✅ team/cloud tiers | ✖ / ◐ |
| Consent registry, withdrawal purge, PII masking in the data model | ✅ | ◐ audit/admin controls vary | ✖ / ◐ |
| Undo/redo + exportable action history | ✅ | ◐ varies | ◐ varies |
| Cost and licence | Free, AGPL-3.0-or-later | Paid licence / subscription | Free, various OSS licences |

**Choose Qualix when** ownership and reproducibility matter most: offline
single-file projects, no per-seat licences, an inspectable SQLite database,
built-in consent/withdrawal governance, native `.nvp` import, and optional
AI that never phones home without your configuration.

**Choose a mainstream commercial suite when** you need its mature strengths
today: heavy audio/video coding and transcription, polished network editors,
or vendor-managed multi-user cloud collaboration.

Gaps Qualix intends to close are tracked in [`ROADMAP.md`](ROADMAP.md);
things it deliberately will not do (ASR/OCR, embeddings, cloud accounts) are
listed as non-goals.

## Quick start

Requirements: Python **3.10+** and Node **18+** (Node is only needed to rebuild the React
workbench; a prebuilt bundle is included in the source tree). Optional: Rust + Tauri for the desktop
shell.

```bash
git clone https://github.com/kyaky/qualix.git
cd qualix
python -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
(cd frontend && npm install && npm run build)
PYTHONPATH=src python -m pytest -q
```

Run the workbench with the seeded demo project:

```bash
PYTHONPATH=src python scripts/seed_demo.py
PYTHONPATH=src python -m qualix.cli --project demo.qlx serve --port 8765
# open http://127.0.0.1:8765/app/
```

> **Warning:** `scripts/seed_demo.py` deletes and recreates `demo.qlx` in the current directory.
> Do not run it in a folder where `demo.qlx` is a project you care about.

Windows PowerShell equivalent:

```powershell
$env:PYTHONPATH = "src"
python -m pytest -q
python scripts/seed_demo.py
python -m qualix.cli --project demo.qlx serve --port 8765
```

### Desktop app

```powershell
pip install pyinstaller
cd desktop
npm install
npm run build       # runs the sidecar build, then Tauri app + installers for the host OS
```

`npm run build` invokes `npm run sidecar` itself; do not run both. Windows x64 installers are
built and verified. The macOS `.app`/`.dmg` path exists in the Tauri configuration but still needs a
macOS runner for building, signing and validation.

The desktop **File → Open Project** dialog accepts `.qlx` files, and on Windows native NVivo
`.nvp` / `.nvp15` files (automatically converted to a unique sibling `.qlx`). `.nvp15` uses the
same native path but has not been separately verified. macOS `.nvpx` support is experimental and
disabled by default - see [Native project compatibility](#native-project-compatibility).

## Native project compatibility

| Input | Windows | macOS | Notes |
|---|---|---|---|
| **`.qlx`** (Qualix native) | ✅ | ✅ | Single SQLite file, schema v5 with transactional migration |
| **`.nvp`** (NVivo Windows database) | ✅ native (verified on R14.23.0 sample) | conversion required | Temporary copy → SQL Server LocalDB → shared bridge → `.qlx`; original file is never attached or modified. Survey datasets materialize as per-response sources with cell regions; typed attributes simplified; executable queries/matrices remain metadata-only |
| **`.nvp15`** (NVivo Windows database) | ⚠️ same native path, not separately verified | conversion required | Treat as best-effort until validated on a real `.nvp15` sample |
| **`.nvpx`** (NVivo for Mac database) | conversion required | 🧪 experimental, disabled by default | SQL Anywhere 16 adapter skeleton. Requires `QUALIX_ENABLE_NVPX=1`, an installed SQL Anywhere runtime and explicit `QUALIX_SQLANY_CONNECT` credentials; not yet validated with a real populated Mac project |
| **`.qdpx`** (REFI-QDA project) | ✅ | ✅ | Standard import/export with v2 loss reporting + Qualix extension sidecar |
| **`.qdc`** (REFI-QDA codebook) | ✅ | ✅ | Codebook import/export (tree/nesting/roles); CSV/JSON/XLSX/DOCX too |

Recommended interchange path when native loading is unavailable or incomplete: export **QDPX** for
whole projects and **QDC** for codebooks.

```bash
# Import a Windows .nvp into a new portable .qlx (use a dedicated destination path)
python -m qualix.cli --project imported-study.qlx --json import-nvivo study.nvp
# REFI-QDA import into separate destination projects
python -m qualix.cli --project imported-qdpx.qlx import-qdpx study.qdpx
python -m qualix.cli --project imported-qdc.qlx codebook import codebook.qdc
```

**How `.nvp` loading works:** NVivo for Windows projects are Microsoft SQL Server database files.
Qualix copies the file to a temporary directory, attaches the copy to SQL Server LocalDB through an
embedded PowerShell bridge, reads the document/coding/case/attribute tables into a shared bridge
payload, drops the temporary database, verifies the original file's SHA-256 at runtime (the
integration tests additionally check that mtime is unchanged), and imports everything as one
ordinary import command group that can be undone in the session.

**What has actually been verified:** two official NVivo Windows samples. The first is **Top High
School Alumnae Survey** (R14.23.0, Project.Version 20.8.0.3). After import: 104 codes, 520 cases, 19 attributes,
9,861 attribute values, **6,318 coding references imported out of 17,465 `NodeReference` rows**
(the remaining 11,147 are skipped and reported in the loss diagnostics, predominantly Type 14
matrix/result connection nodes), 3 sources + 3 memos, 8 sets, 13 queries and 16 matrices.
Survey datasets are now fully materialized: all 519 rows become generated per-response sources
with 2,608 cell regions, 519 case bindings, 6,312 cell references plus 6 structural whole-column
references, row-level original payloads, and `case code --row --col` resolves to the response
source. Search, codebook, cases, reports, QDPX export/import (cell selections projected and
verified round-trip on the sample), self-check, audit verification, undo/redo and dataset-scoped
queries pass in that run. Typed attributes use native metadata (for example `01 Year graduated` is stored as
integer) and fall back to text when native sentinel values ("Unassigned"/"Not Applicable") are
present; 9,342 response-derived attribute assignments are linked in `dataset_row_attributes` for
withdrawal provenance. Known limits: the attribute derived from a codable column has no physical
classifying column and remains reported as incomplete provenance; queries and matrices are imported
as metadata/raw XML and cannot be executed by Qualix. The second official sample, **Wellbeing OWN
Phase1**, verified embedded media extraction: 14 PDF sources with original `%PDF` bytes (14,284,394
bytes total) are streamed into content-addressed `source_blobs` with SHA-256 validation, dedup and
undo/redo preservation; two video sources whose content was not embedded are reported as
`missing_content` diagnostics. Linked/external media files are not resolved, and other NVivo
versions or samples remain unverified.

See [`docs/NVIVO-COMPATIBILITY.md`](docs/NVIVO-COMPATIBILITY.md) for the format research, adapter
design, version notes, known gaps and macOS `.nvpx` gates.

## Architecture

```
┌─────────────────────────────────────────────────────────────────────┐
│  React + TypeScript workbench   ·   Tauri desktop shell (Win/macOS)  │
└───────────────────────────────┬─────────────────────────────────────┘
                                │ local HTTP API + OpenAPI
┌───────────────────────────────▼─────────────────────────────────────┐
│  Python services (stdlib sqlite3 + FTS5)                            │
│  sources · coding · codebook · cases · queries · matrices · framework│
│  reports · exports · privacy · AI trust/autonomy · MCP · audit/undo │
├─────────────────────────────────────────────────────────────────────┤
│  Single-file .qlx  (SQLite WAL, schema v5, hash-chained event_log)   │
├─────────────────────────────────────────────────────────────────────┤
│  Import/export adapters: QDPX/QDC · Windows .nvp (LocalDB) ·         │
│  macOS .nvpx (SQL Anywhere, gated) · legacy bridge JSON              │
└─────────────────────────────────────────────────────────────────────┘
```

- **Local by default:** no telemetry, no cloud, no network calls unless you configure an AI provider.
- **History model:** `event_log` is append-only via database triggers, except for the explicit
  withdrawal path that scrubs and reseals it; `command_journal` provides undo/redo for journaled
  edits; imports run as command groups.
- **AI trust model:** source-verbatim grounding, preview + consent tokens, privacy/withdrawal
  fences, autonomy policy controls and audit events. Deployments that enable autonomy should review
  their policy, because it can confirm matching suggestions without a per-item prompt.

## Roadmap

Completed and unfinished work is tracked in [`ROADMAP.md`](ROADMAP.md). Highlights of what is still open:

- Native NVivo survey datasets, cell regions, typed attributes and embedded PDF/picture/audio/video extraction are implemented; linked/external media relinking, explicit select-domain options, password-protected projects and `.nvp15` validation remain open.
- Type 14 result references stay skipped with exact loss reporting; the parity matrix discrepancy was traced to one post-matrix coding (historical matrices match 32/32; live counting is unchanged).
- Executable mapping of imported NVivo queries/matrices/dynamic sets; event-log/users migration.
- macOS `.nvpx` runtime gate (SQL Anywhere connect/extraction with a real populated Mac project), extraction deadlines/connection isolation validation, then a signed/notarized `.app`/`.dmg`.
- Native import UX in the workbench (preview, entity selection, progress, drag-and-drop/file associations).
- External real-world QDPX fixtures and fuller QDC folder/set fidelity; streaming QDPX/large-dataset bridges; CI on Windows + macOS; release automation.

## Testing

```bash
PYTHONPATH=src python -m pytest -q                 # full suite (1,200+ tests)
PYTHONPATH=src python -m pytest tests/acceptance -q
PYTHONPATH=src python scripts/bench_codebook.py --codes 2000 --refs 100000 --json
PYTHONPATH=src python scripts/bench_nvivo_datasets.py --rows 10000 --refs 100000 --json
QUALIX_NVIVO_SAMPLE=/path/to/sample.nvp PYTHONPATH=src python -m pytest tests/test_nvivo_native.py -q
```

The suite covers services, HTTP API, CLI, MCP, undo/redo/audit behaviour, privacy/consent
withdrawal, QDPX XSD validation and loss reports, real NVivo sample import, scale benchmarks and
static UI contracts. Tests that depend on the real commercial sample export
(`tests/fixtures/sample_project_export.json`) skip automatically when that local-only fixture is
absent; see [`tests/fixtures/README.md`](tests/fixtures/README.md).

## Design principles

1. **Text-first and honestly scoped** - no ASR/OCR/embeddings/sentiment black boxes; manual and grounded AI-assisted coding only.
2. **Local, single-file, zero cloud dependency** - SQLite WAL + FTS5; optional external AI only.
3. **Minimal maintenance** - pure Python stdlib + a small dependency set; React renders SVG charts without charting libraries.
4. **History and privacy are designed in** - edits are journaled or event-logged where possible; consent withdrawal is intentionally irreversible and tombstoned.
5. **Evidence over claims** - features are covered by automated tests and known gaps are documented in `ROADMAP.md`.
6. **Neutral, portable vocabulary** - `reference`, `source`, `code`, `case`, `framework matrix`, `set`, `reliability`; data stays readable after export.

## Support Qualix

Qualix is free and open source, built in spare time. If it saves you hours of
research work, a coffee is always appreciated - and completely optional.

<p align="center">
  <a href="https://buymeacoffee.com/kyaky" target="_blank" rel="noopener noreferrer"><img src="docs/assets/buy-me-a-coffee.png" alt="Buy Me A Coffee" width="180" height="50"></a>
</p>

## Contributing, security and licence

- Contributions: [`CONTRIBUTING.md`](CONTRIBUTING.md) · Changes: [`CHANGELOG.md`](CHANGELOG.md)
- Security reports: [`SECURITY.md`](SECURITY.md) (please do not open public issues for vulnerabilities)
- Third-party notices: [`THIRD-PARTY-NOTICES.md`](THIRD-PARTY-NOTICES.md)

Qualix is released under the **GNU Affero General Public License v3.0 or later** (`AGPL-3.0-or-later`).
See [`LICENSE`](LICENSE).

Qualix is an independent open-source project. It is not affiliated with, endorsed by, or sponsored by
QSR International / Lumivero. NVivo is a trademark of its respective owner; file-format interoperability
is implemented independently through database bridges and the open REFI-QDA standard.

---

<p align="center"><strong>Own your research. Keep it local. Make it reproducible.</strong><br/>
<a href="https://github.com/kyaky/qualix">github.com/kyaky/qualix</a></p>
