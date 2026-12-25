# Automation: CLI, HTTP API, MCP

**English** | [简体中文](../zh/manual/automation-cli-api-mcp.md)

Everything the UI does is available to scripts: a Typer **CLI**, a local
**HTTP API** with OpenAPI, and a built-in **MCP** server for AI assistants.

## CLI

Entry points:

```bash
python -m qualix.cli [GLOBAL OPTIONS] COMMAND ...   # from a checkout, with PYTHONPATH=src
qualix [GLOBAL OPTIONS] COMMAND ...                 # after pip install
```

Global options (before the subcommand): `--project/-p PATH` (env
`QUALIX_PROJECT`, default `./project.qlx`), `--json`. Item references
(`--source`, `--code`, case ids…) accept ids or hierarchical paths.

### Command families

| Family | Purpose |
|---|---|
| Project | `init`, `info`, `serve`, `doctor`, `check`, `backup`, `restore`, `rescue`, `undo`, `redo`, `audit-verify`, `audit-log`, `audit-stats`, `audit-export` |
| Sources | `import`, `import-defaults`, `import-survey`, `dataset`, `add-text`, `mkdir`, `ls`, `search`, `wordfreq`, `report` |
| Coding & codebook | `add-code`, `code`, `codes`, `coding-query`, `qql`, `codebook` (export/import/move/merge/split/…), `coding` (span/in-vivo/recents/favourites/references), `autocode-paragraphs`, `autocode-speakers` |
| Cases & classifications | `case` (create/update/delete/link/unlink/from-sources/backfill/code/merge/split/set/…), `classification` (attributes/options/sheet-export/sheet-import), `crosstab`, `compare`, `framework-create` |
| Interchange | `import-qdpx`, `export-qdpx`, `import-nvivo`, `import-legacy`, `codebook import/export` (QDC/CSV/JSON/XLSX/DOCX), `export`, `share` |
| Privacy & audit | `privacy` (consents, withdrawal, scan, mapping, retention, tombstones, vacuum) |
| AI & automation | `ai-autonomy`, `ai-coder`, `ai-statement`, `ai-eval`, `prompts`, `chat`, `mcp`, `users`, `logbook`, `saved-query` |

Every chapter shows realistic examples for its area. Machine-readable output:
global `--json` (or a family's own `--json`) prints JSON with `error`,
`error_type`, `error_code` on failure and exit code 1.

## HTTP API

Start the server, then:

- React workbench: `http://127.0.0.1:8765/app/`
- Classic workspace: `http://127.0.0.1:8765/`
- **OpenAPI schema**: `http://127.0.0.1:8765/api/v1/openapi.json`
- Version/health: `http://127.0.0.1:8765/api/v1/version`

Conventions:

- JSON objects only; unknown fields → 400. `KeyError` → 404,
  `ConflictError`/`PermissionError` → 409, `ValueError` → 400; body is
  `{"error": "..."}` (plus `error_type`/`error_code` in JSON mode).
- Writes run in a single transaction and are journaled where undoable.
- **Privacy fence**: after a consent withdrawal, guarded writes require
  `expected_privacy_revision` (optionally `draft_started_at` UTC); stale
  values get 409 `privacy revision changed; reload and retry`.
- The server binds `127.0.0.1` by default and has **no authentication** -
  keep it loopback-only.

Representative endpoints (full list in OpenAPI):

| Area | Endpoints |
|---|---|
| Project | `GET /api/v1/project`, `/api/v1/version`, undo/redo |
| Sources | `GET/POST /api/v1/sources`, source detail/text, regions |
| Coding | references CRUD, coverage, codebook tree |
| Queries | `POST /api/v1/queries/matrix`, `/queries/crosstab`, `/queries/coding-comparison`, `/queries/human-ai-comparison`, QQL help/run |
| Cases | `GET/POST /api/v1/cases`, links, delete-preview, classifications, sheets, survey import/inspect, datasets |
| Frameworks | `GET/POST /api/v1/frameworks`, cells, excerpts, links |
| Privacy | consents CRUD, withdrawal, scan, mapping, tombstones |
| AI | settings, provider preview/run, suggestions, autonomy, prompts, chat |
| QDPX | import/export, loss report |
| Audit | filtered log, stats, export |
| MCP | `POST /api/v1/mcp` (HTTP transport) |

## MCP server (AI assistants)

The built-in MCP server exposes a safe, policy-gated tool set to MCP clients
(desktop AI assistants and editors):

- **Read tools**: `project_info`, `list_sources`, `get_source`,
  `search_text`, `list_codes`, `coding_summary`, `list_codebook_tree`,
  `list_memos`, `get_memo`, `consent_state`, `audit_verify`.
- **Opt-in write tools**: `create_code`, `rename_code`, `move_code`,
  `merge_codes`, `create_memo`, `code_span`.

```bash
python -m qualix.cli --project study.qlx mcp status
python -m qualix.cli --project study.qlx mcp enable --mode sandboxed --write-tool create_code
python -m qualix.cli --project study.qlx mcp token create --name "assistant" --scope read --scope write
python -m qualix.cli --project study.qlx mcp config          # print mcpServers snippet
python -m qualix.cli --project study.qlx mcp serve            # stdio transport
# HTTP transport: POST http://127.0.0.1:8765/api/v1/mcp with a bearer token
```

MCP reads respect privacy (consent state is visible; withdrawn content is
gone). Write tools require the project's opt-in policy and are audited like
UI edits. Tokens are managed with `mcp token` subcommands; `mcp disable`
turns the server off while keeping policy/tokens.

## Desktop shell automation

- `QUALIX_PROJECT=path\to\study.qlx Qualix.exe` (or pass the path as the first
  argument) opens a specific project; `.nvp` paths auto-convert.
- `QUALIX_PORT`, `QUALIX_SIDECAR`, `QUALIX_PYTHON`, `QUALIX_SRC` override
  backend resolution (see [Getting started](getting-started.md#7-environment-variables)).
- The window menu mirrors the CLI lifecycle (Open/New/Recent); closing the
  window terminates the engine process tree.

## Manual performance workflow

Run scale checks in an isolated temporary directory before changing import,
journal, snapshot or codebook hot paths:

```bash
# Native dataset import, undo and redo at 10k rows and 100k references
PYTHONPATH=src python scripts/bench_nvivo_datasets.py \
  --rows 10000 --columns 25 --codable 6 --refs 100000 --json

# Codebook tree, summary, merge and split hot paths
PYTHONPATH=src python scripts/bench_codebook.py \
  --codes 2000 --refs 100000 --json
```

`bench_nvivo_datasets.py` exits non-zero unless import, self-check, audit chain,
import undo/redo, explicit dataset-anchor delete/undo/redo, withdrawal journal
scrubbing and fingerprint comparisons all pass. It reports phase timings,
JSON/journal/database sizes, SQLite variable limit and traced peak memory; pass
`--no-trace` for an untraced timing run and use the manual **Performance
benchmark** GitHub workflow for a three-run median report. Record the command,
machine, commit and JSON output in the pull request or release verification
notes. Keep thresholds fixture-driven: optimize when a measured run regresses or
exceeds the provisional budget.
