# FAQ & troubleshooting

**English** | [简体中文](../zh/manual/faq.md)

## General

**Is Qualix free? Where does my data live?**
Yes - AGPL-3.0-or-later. Your project is a single `.qlx` SQLite file on your
disk. No account, no telemetry, no cloud; the engine binds `127.0.0.1` only.

**Windows or macOS?**
Windows is verified end-to-end (CLI, server, desktop installers). The macOS
desktop build path exists but is not yet validated; the CLI/server work
anywhere Python 3.10+ runs. macOS `.nvpx` native loading is experimental and
disabled by default.

**Can multiple people edit one project at the same time?**
No - Qualix is single-writer by design (SQLite writer lock). Share via
`backup`, QDPX/QDC exports, or the read-only share package. Real-time
collaboration is a non-goal.

## Day-to-day

**How do I move a project to another machine?**
Close the app, copy the `.qlx` (or run `qualix backup` first), open it on the
other machine. WAL siblings (`-wal`, `-shm`) are recreated as needed; a
`.lock` file is machine-local.

**Something went wrong - how do I undo?**
Toolbar **Undo** / `qualix undo` steps back journaled commands (imports are
one group). Redo mirrors it. Consent withdrawal purges are intentionally not
undoable.

**How do I fix a corrupted project?**
`qualix check` reports integrity and consistency; `qualix backup` +
`restore` is the recovery path; `qualix rescue` salvages readable rows from a
damaged database as JSON.

**Where did my AI suggestions go after a withdrawal?**
Withdrawal purges AI runs/suggestions that involve withdrawn sources and
reseals the audit chain. Backups made earlier still contain them - destroy
them separately if the participant asked for erasure.

**Why do my masked/consented exports differ from the full export?**
`masked` applies pseudonyms + PII patterns (and omits binaries in QDPX);
`consented` includes only sources covered by an active, unexpired consent
with purpose `sharing`. Both are documented in the export/loss report.

## Coding & analysis

**What are the span units?**
Unicode code points (`start`, `length`), consistent across UI, CLI and API.
Keyboard caret mode uses the same units.

**Why can't I delete a folder in the Codes workspace?**
Folder deletion (subtree delete) is currently API-only
(`DELETE /api/v1/items/{id}`); the UI offers code delete with preview.

**Why is my imported NVivo query/matrix not runnable?**
Native `.nvp` import stores queries/matrices as metadata/raw XML and reports
this in the loss/skip diagnostics. Rebuild them as Qualix queries, or use the
classic Queries builder. Survey dataset cells and typed attributes are
likewise partial - see [Native formats](formats-and-compatibility.md).

**Does text search stem words or use synonyms?**
No - search is lexical (FTS5-accelerated where possible). Use wildcards for
partial words; boolean mode supports AND/OR/NOT. Proximity operators
(`near`, `preceding`, `surrounding`) work on **coded spans** via QQL/coding
queries.

**Why is a saved matrix flagged stale?**
Its definition references data that changed (codes moved/merged, refs edited).
Open it to recompute; `stale_reasons` explain what changed.

## AI

**What gets sent to the provider?**
Exactly what the preview shows: source text (or extracts), codebook
(names/paths; descriptions only if you enable them), instructions and the
prompt. Nothing else; no telemetry. The preview is bound to a one-use token
and expires in 600 s.

**Which providers are supported?**
Any OpenAI-compatible endpoint (local Ollama, LM Studio, corporate gateways)
plus the offline deterministic fake provider used for tests/demos. No
embeddings, reranking or ASR - language-model chat/completions only.

**Can AI code without me?**
Only if you enable the autonomy policy: `cruise` auto-confirms grounded
suggestions matching the policy (confidence thresholds, allow/deny lists,
per-run/per-source caps, consent requirement) and queues exceptions for human
review; `full_auto` is owner-only and time-boxed. Everything is audited and
the administrator lock can freeze it.

## CLI/API/MCP

**`No such option: --json`**
Global options go before the subcommand: `qualix --project study.qlx --json
doctor`. Some subcommands define their own `--json`.

**Is the HTTP API authenticated?**
No - it is a local, loopback-only service. Do not expose it on a network
interface.

**How do I give an AI assistant safe access?**
Enable the MCP server (`mcp enable`, token, `mcp config` prints a ready-made
`mcpServers` snippet for your client).
Read tools are policy-gated by privacy; write tools are opt-in and audited.
