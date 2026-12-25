# Getting started

**English** | [简体中文](../zh/manual/getting-started.md)

## 1. What you need

| Component | Requirement | Needed for |
|---|---|---|
| Python | 3.10 or newer (CI tests 3.12) | Engine, CLI, local server |
| SQLite | compiled with FTS5 | Built-in in normal Python builds; check with `doctor` |
| Node.js | 18+ (CI uses 20) | Rebuilding the React UI only - a prebuilt bundle ships in `src/qualix/web/static_next/` |
| Rust + Tauri + PyInstaller | current stable | Desktop build only |
| SQL Server LocalDB + PowerShell | Windows, ships with NVivo / SQL Server Express LocalDB | Native `.nvp` import only |

Windows x64 desktop installers (`.exe` / `.msi`) and the portable zip are
published on the GitHub **Releases** page. They are currently **unsigned**, so
SmartScreen may show "Windows protected your PC"; choose "More info" then "Run
anyway" only after checking the download against `SHA256SUMS.txt`
(`Get-FileHash <file> -Algorithm SHA256` in PowerShell). Maintainer signing
steps are documented in `desktop/README.md`. macOS desktop packaging exists as
a build path but is not yet validated.

## 2. Install

### From source (all platforms)

```bash
git clone https://github.com/kyaky/qualix.git
cd qualix
python -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

The `qualix` console script is installed. If you prefer not to install, prefix
commands with `PYTHONPATH=src` (PowerShell: `$env:PYTHONPATH = "src"`).

Optional extras:

- `pip install -e ".[nvpx]"` installs `sqlanydb` for the experimental macOS
  `.nvpx` adapter (still requires a local SQL Anywhere 16 runtime).
- Rebuild the React workbench after changing `frontend/`:
  `cd frontend && npm install && npm run build`.

### Desktop (Windows)

1. Install from the latest `Qualix_0.1.3_x64-setup.exe` (NSIS) or
   `Qualix_0.1.3_x64_en-US.msi` release asset, or run the portable zip.
2. Launch **Qualix**. The shell starts the bundled engine on a free loopback
   port and opens the React workbench in a native 1440×900 window.
3. First launch opens/creates a project in `Documents/qualix/study.qlx` unless
   a project is passed via `QUALIX_PROJECT` or the command line.

To build the desktop shell yourself:

```powershell
pip install pyinstaller
cd desktop
npm install
npm run build      # runs the frozen sidecar build, then Tauri installers
```

## 3. Your first project

### Create an empty project

```bash
python -m qualix.cli init study.qlx --title "Field Study" --description "Interviews on estuary livelihoods"
python -m qualix.cli --project study.qlx serve --port 8765
```

Open **http://127.0.0.1:8765/app/** (React workbench) or
**http://127.0.0.1:8765/** (classic workspace). Keep the server bound to
`127.0.0.1` - the browser UI has no login layer.

![Qualix workbench](../screenshots/coding.png)

> `init` does not overwrite an existing file; choose a new path.

### Try the demo project

```bash
PYTHONPATH=src python scripts/seed_demo.py
PYTHONPATH=src python -m qualix.cli --project demo.qlx serve --port 8765
```

The demo creates **Community Fisheries Study** with three interviews (Ken,
Wanda, Helen), codes (`Natural environment → Fishing`, `Development`,
`Community`), three cases with attributes, two memos, a static set and the
**Livelihoods framework**.

> **Warning:** `seed_demo.py` deletes and recreates `demo.qlx` in the **current
> directory** before seeding. Never run it in a folder where `demo.qlx` is a
> project you care about, and stop any server/desktop using it first.

### Open a colleague's project

- Browser/CLI: point `--project` (or `QUALIX_PROJECT`) at the `.qlx` file and
  restart `serve`.
- Desktop: **File → Open Project…** (`Ctrl/Cmd+O`). The dialog accepts `.qlx`
  and, on Windows, native `.nvp` / `.nvp15` files. An `.nvp` file is converted
  into a unique sibling `<name>.qlx`; the original is never modified. `.nvpx`
  routes to the gated macOS adapter and usually returns a conversion/QDPX
  message.
- **File → Open Recent** keeps up to 8 projects (newest first).
- **File → New Project…** defaults to `study.qlx` and appends `.qlx` if you
  omit the extension. If the chosen path exists, it is opened, not overwritten.

## 4. CLI conventions

```text
python -m qualix.cli [--project PATH] [--json] COMMAND ...
```

- `--project` / `-p` (env `QUALIX_PROJECT`) selects the `.qlx`; default
  `./project.qlx`.
- `--json` makes output machine-readable. Global options must come **before**
  the subcommand: `qualix --project study.qlx --json doctor`.
- Commands that change the project are journaled for undo/redo where
  applicable; `--json` errors return an `error` field and a non-zero exit code.
- `init`, `info`, `check`, `doctor`, `backup`, `restore`, `rescue` and audit
  commands print JSON-shaped data even without `--json`.

Browse all commands with `python -m qualix.cli --help` and
`python -m qualix.cli <command> --help`. The full command families are covered
in [Automation, CLI, API and MCP](automation-cli-api-mcp.md).

## 5. Health, backup and recovery

### `doctor` - environment probe

```bash
python -m qualix.cli --project study.qlx doctor
```

Reports platform, Python/SQLite versions, FTS5 availability, project
existence, schema version, `PRAGMA integrity_check`, foreign-key violations
and a cloud-sync hint (`sync_provider`). A missing project is reported as
`project_exists False` and is not an error. If the project exists, `doctor`
opens it read-write, so an older project may be migrated.

### `check` - full self-check

```bash
python -m qualix.cli --project study.qlx --json check
```

Checks schema version, integrity, foreign keys, missing tables/columns, audit
hash chain, AI consistency, region consistency, privacy consistency and v5
consistency; returns `"ok": true|false`. It opens read-write (may migrate) and
does **not** change its exit code when `ok` is false - scripts must inspect
`ok`.

### `backup` - consistent online backup

```bash
python -m qualix.cli --project study.qlx backup study.backup.qlx
```

Uses SQLite's online backup API read-only, so uncheckpointed WAL pages are
included and it works while the app is open. Writes atomically, silently
overwrites the destination, and refuses the project/lock files themselves.
Backups are unencrypted copies of all project data (including consented
participant data) - store them accordingly.

### `restore` - validate and replace

```bash
python -m qualix.cli --project recovered.qlx restore study.backup.qlx
python -m qualix.cli --project study.qlx restore study.backup.qlx --overwrite
python -m qualix.cli --project study.qlx restore before-withdrawal.qlx --overwrite --allow-privacy-rollback
```

`restore` validates the backup's schema, foreign keys, audit chain and consent
withdrawal tombstones before atomically replacing the target. Restoring a
backup made **before** a consent withdrawal is refused unless you pass
`--allow-privacy-rollback` (the consent record and purge history would
otherwise be resurrected). Close the app before restoring over a project.

### `rescue` - recover a damaged database

```bash
python -m qualix.cli --project broken.qlx rescue recovered.json
```

Best-effort JSON export of whatever tables/rows are still readable, for
forensic recovery or moving data into a fresh project.

### Audit chain

```bash
python -m qualix.cli --project study.qlx audit-verify
python -m qualix.cli --project study.qlx audit-stats
```

The event log is hash-chained; `audit-verify` reports `{"ok": ..., "events": ...,
"errors": [...]}`. Consent withdrawal deliberately scrubs and reseals part of
the chain, so treat migration/withdrawal events as expected chain boundaries.

## 6. Where your data lives

- **Project**: one `.qlx` SQLite file (WAL mode; while open, `-wal`/`-shm`
  sibling files exist). Use `backup` or close the project before copying.
- **Settings**: project settings, consent records, AI consent, autonomy policy
  and prompts are stored **inside the project database**.
- **Desktop app data**: `recent_projects.json` (open-recent list) lives in the
  Tauri app-data directory.
- **No telemetry / no cloud**: Qualix makes no network calls unless you
  configure an AI provider.

## 7. Environment variables

| Variable | Used by | Meaning |
|---|---|---|
| `QUALIX_PROJECT` | CLI, desktop | Default project path |
| `QUALIX_PORT` | desktop | Override loopback backend port |
| `QUALIX_SIDECAR` | desktop | Explicit frozen engine executable |
| `QUALIX_PYTHON` | desktop dev fallback | Python executable |
| `QUALIX_SRC` | desktop dev fallback | Path to `qualix/src` |
| `QUALIX_NVIVO_SQL_INSTANCE` | `.nvp` loader | SQL Server LocalDB instance name (default probes `MSSQLLocalDB`, `QSRNVIVO20.6`, `QSRNVIVO12`) |
| `QUALIX_ENABLE_NVPX` | `.nvpx` adapter | Set `1` to enable the experimental macOS adapter |
| `QUALIX_SQLANY_ENGINE` / `QUALIX_SQLANY_HOME` | `.nvpx` adapter | SQL Anywhere runtime location |
| `QUALIX_SQLANY_CONNECT` | `.nvpx` adapter | Explicit SQL Anywhere connection string/credentials |
| `QUALIX_PREFERENCES_PATH` | engine, desktop | Override the user-level `preferences.json` path (tests or portable profiles) |
| `QUALIX_NVP_MAX_MEDIA_BYTES` | `.nvp` loader | Per-object embedded media limit in bytes (default 64 MiB) |
| `QUALIX_NVP_MAX_MEDIA_TOTAL_BYTES` | `.nvp` loader | Aggregate embedded media limit per import in bytes (default 256 MiB) |

## 8. Interface language

The React workbench and the classic workspace include an interface language
selector: `Language` in the React sidebar footer and the selector in the classic
title bar. English and Simplified Chinese (`zh-CN`) catalogs are bundled
offline and shared with the Tauri desktop menu labels.

Your choice is stored in browser `localStorage` (`qualix.ui.locale`) and in a
user-scoped `preferences.json` file managed by
`GET/PUT /api/v1/preferences/ui`. Persisting outside browser storage keeps the
selection when the desktop shell moves the local engine to a new port or
project. The native Tauri menu rebuilds with the saved language on launch or
the next project switch. Project content, code names, query syntax, serialized
enum values and audit records are never translated.

All application-owned interface surfaces are translated in both English and Simplified Chinese: the React workbench (all panels and shared dialogs), the classic workspace HTML/JS (ribbon, forms, views, generated tables, notices and statuses) and Tauri desktop menu/dialog labels. Project content, code/case/attribute names, query syntax, serialized enum values, audit records and backend diagnostic messages are not translated. Native media extraction and the localized interface are included in v0.1.3.

## 9. Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `serve` fails with address in use | Another process holds the port; pass `--port 8765` (or another free port). |
| Browser shows “Could not open this project” | `--project` path is missing/unreadable, or another writer holds the lock. Check the path and run `doctor`. |
| `No such option: --json` | Put global options before the subcommand: `qualix --project x.qlx --json doctor`. |
| React workbench unavailable (404 at `/app/`) | The prebuilt bundle is missing; run `cd frontend && npm install && npm run build`. |
| Desktop says no engine / exits immediately | Confirm `resources/qualix-engine.exe` sits beside the release binary, or set `QUALIX_SIDECAR`; for dev runs install Python deps and set `QUALIX_PYTHON`/`QUALIX_SRC`. |
| `.nvp` import fails | Needs Windows + PowerShell + SQL Server LocalDB (usually installed with NVivo). Check available instances with `sqllocaldb info`; override with `QUALIX_NVIVO_SQL_INSTANCE`. |
| `.nvpx` import says disabled / no runtime | Expected: the macOS adapter is experimental and off by default. Export QDPX/QDC instead, or see [Native formats](formats-and-compatibility.md). |
| Opening a project on OneDrive/Dropbox warns | `check`/`doctor` report `sync_provider` as a hint only. Keep the project out of live sync folders while editing to avoid conflicts. |
| Forgot to code something / wrong edit | Use toolbar **Undo** / `qualix undo`, or **Redo**. Withdrawal purges are intentionally not undoable. |
