# Privacy, consent, AI & audit

**English** | [简体中文](../zh/manual/privacy-ai.md)

Qualix keeps consent, AI-processing rules and audit history **inside the
project database**, so they travel with the `.qlx` file.

## Consent registry (Privacy tab)

- **+ New consent**: participant code/pseudonym (required), optional real
  name and contact (erased on withdrawal), reference/form ID, expiry date,
  **purposes** (`analysis`, `quotation`, `sharing`, `ai_processing` -
  default: first three; tick `ai_processing` explicitly to permit provider
  calls) and linked sources.
- Consent cards support **+ Link sources**, unlink source/case, **Pause
  (pending)** / **Grant**, and show status (`granted`, `pending`, `declined`,
  `expired`), purposes and dates.
- **Sharing & retention**: the checkbox “Require recorded consent (with
  `ai_processing`) before sending any source to an AI provider”; a
  **flag-only** retention period (days) flags older sources for review and
  never deletes automatically.
- **PII scan**: **Scan sources, memos & annotations** (`scope=content`) or
  **Scan all project text** (`scope=all`, adds metadata, logbook, chat,
  statement, prompts, reports, frameworks, queries, matrices, options,
  consent fields). Findings are shown locally (never stored) and list kind
  (email, phone, url, ip, name), text, location and confidence.
- **Pseudonym mapping**: deterministic mapping, downloadable as CSV/JSON.
  It contains real names/contacts - keep it private and never include it in a
  share.
- **Static share package**: masked HTML/zip download (see
  [Sources & export](sources-import-export.md#share-packages)).

### Withdrawal (irreversible)

**Withdraw…** on a consent card opens a confirmation listing the linked
sources/cases and everything that will be purged (sources, regions, codings,
annotations, memos, AI runs, query snapshots, matrices, reports, nested
sources, other consent links). Optional flags:

- *Also sentence-redact withdrawn identifiers/PII in surviving memos,
  annotations, logbook, chat and analysis text*
- *Also purge unlinked memos containing withdrawn identifiers or PII patterns*

On confirmation, linked data is permanently deleted, a **tombstone** records
the withdrawal (participant code, timestamp, scope, counts, reason; never put
identifiers in the reason), caches are invalidated and a secure disk cleanup
(WAL checkpoint + `VACUUM`) runs. If cleanup is still pending, **Retry secure
cleanup** appears. Withdrawal invalidates the undo stack: purged data cannot
be restored. **External backups and exports are not touched - destroy them
separately.**

After any withdrawal (`privacy_revision > 0`), guarded writes require the
current `expected_privacy_revision`; the React UI sends it automatically,
while CLI tools may need the HTTP API.

### Privacy CLI

```bash
python -m qualix.cli --project study.qlx privacy list
python -m qualix.cli --project study.qlx privacy create --code P01 --name "Helen Carter" \
  --purposes analysis,quotation,sharing,ai_processing --source "Files/Interviews/Helen"
python -m qualix.cli --project study.qlx privacy link <consent-id> "Files/Interviews/Ken"
python -m qualix.cli --project study.qlx privacy scan --scope all --limit 500
python -m qualix.cli --project study.qlx privacy mapping --out private/pseudonyms.csv --format csv
python -m qualix.cli --project study.qlx privacy withdraw <consent-id> --reason "participant request"
python -m qualix.cli --project study.qlx privacy withdraw <consent-id> --source "Files/Interviews/Helen" \
  --redact-residual --purge-unlinked-memos
python -m qualix.cli --project study.qlx privacy withdraw-source "Files/Interviews/Wanda" --reason "erasure request"
python -m qualix.cli --project study.qlx privacy tombstones
python -m qualix.cli --project study.qlx privacy vacuum
python -m qualix.cli --project study.qlx privacy retention --days 365
```

Related: `import-defaults set --set '{"consent_policy":"link_existing","consent_id":"<id>"}'`
links every new import to an existing consent; `restore --allow-privacy-rollback`
is required to restore a backup that predates a withdrawal.

## AI (optional)

AI is **off by default per project**; nothing leaves your machine until you
enable it and configure a provider. Only language models are supported (no
embeddings, reranking or ASR).

### Provider run and grounded suggestions (AI & autonomy tab)

1. Ensure the source has an active consent containing `ai_processing` (when
   required) and tick **Project AI enabled**.
2. Expand **Provider run** and choose: source, provider
   (`OpenAI-compatible`, `Ollama (local)`, `n1s.ai preset`), base URL, model,
   optional API-key environment variable name (the key value is never stored
   in the project), prompt name (default `coding`) and optional template.
3. **Preview data to send** - no network call happens. Review the exact
   destination URL, model, source text, codebook/instructions, payload and
   credential source. The preview expires after 600 seconds and is bound to
   the one-use run token.
4. **Generate suggestions** creates suggestions; **Cancel run** stops an
   in-flight run.
5. Review each suggestion: it shows the quoted text, confidence, rationale
   and **Verbatim grounded** status. **Confirm** is enabled only for grounded
   `suggested` items; **Dispute** and **Reject** handle disagreements. A
   confirmed suggestion creates an AI-coder reference (visually marked `AI`);
   to retract it, **Dispute** then **Reject**. All decisions are audited and
   undoable where applicable.

The provider is called only with your configured endpoint; there is no
telemetry or default cloud service. HTTPS endpoints are recommended; plain
HTTP is allowed for local models.

### Autonomy policy

Default mode is **review** (every suggestion waits for a human). Optional
modes:

- **cruise** - policy auto-confirms (or rejects) qualifying grounded
  suggestions; everything else goes to the **exception queue** for a human.
  Requires typing `ENABLE CRUISE`.
- **full_auto** - owner only; requires `ENABLE FULL AUTO` and an expiry within
  30 days.
- **Administrator lock** freezes policy evaluation/exception resolution until
  unlocked by the project owner with `UNLOCK AUTONOMY`.

Policy fields: `min_confidence` (0-1, default 0.9),
`max_auto_confirms_per_run` (10), `max_auto_confirms_per_source` (5),
`allowed_code_ids` / `denied_code_ids` (codable theme codes only; a code
cannot be in both; deletion/merge can mark the list exhausted, failing
closed), `require_consent` (default true). Deny wins over allow.
**Evaluate pending suggestions** applies the policy. The exception queue
supports Confirm / Reject / Dismiss with notes. Code descriptions are not sent
to providers unless **Send code descriptions** is enabled (default off).

```bash
python -m qualix.cli --project study.qlx ai-autonomy status
python -m qualix.cli --project study.qlx ai-autonomy set --mode cruise --confirm "ENABLE CRUISE" \
  --user 00000000-0000-0000-0000-000000000001
python -m qualix.cli --project study.qlx ai-autonomy evaluate --user 00000000-0000-0000-0000-000000000001
python -m qualix.cli --project study.qlx ai-autonomy exceptions --status open
python -m qualix.cli --project study.qlx ai-autonomy resolve <exception-id> --action confirm --note "reviewed quote" \
  --user 00000000-0000-0000-0000-000000000001
python -m qualix.cli --project study.qlx ai-autonomy lock --lock --reason "mid-study freeze" \
  --user 00000000-0000-0000-0000-000000000001
python -m qualix.cli --project study.qlx ai-coder status
python -m qualix.cli --project study.qlx ai-coder compare --json
```

`ai-coder visibility --hide/--show` controls whether AI references appear in
coding lists; `ai-coder compare` reports human-vs-AI agreement and κ.

### Prompts, chat and AI-use statement

- **Prompts & chat** - edit versioned prompts (built-ins can be overridden;
  project prompts layer above global ones; variables `{{input}}`,
  `{{source_text}}`, `{{codebook}}`, `{{extracts}}`), create/delete custom
  prompts, and chat:
  - **Offline (deterministic)** - no provider, returns grounded replies with
    citations; assistant messages can be saved as memos linked to cited
    sources.
  - **External provider (consent-gated)** - preview the exact request, then
    send; previews expire and are tied to request identity.
- **AI-use statement** - generated facts (runs, human-confirmed vs
  policy-confirmed counts) plus an editable draft, downloadable as Markdown,
  HTML, Word, Excel, PDF or JSON. It can be included as a report block.
- CLI: `prompts` (list/show/create/save/delete), `chat` (offline send, list
  sessions), `ai-statement` (show/save/export), `ai-eval` (offline benchmark).

## Audit and undo

The **Audit** tab shows hash-chain validity, AI run counts, MCP tool calls,
privacy counts and undo/redo status, with filters (event type, actor, search,
from/to, order) and export of the filtered log as JSON, CSV, HTML or
Markdown. Events include actor, item, command and detail JSON.

- `event_log` is append-only via database triggers. Consent withdrawal
  deliberately scrubs and reseals affected records, so chain verification
  treats that boundary as expected.
- Most edits are journaled for undo/redo (`qualix undo` / `qualix redo`,
  toolbar buttons). Withdrawal purges, autonomy-policy cleanup and some
  administrative cuts are intentionally not undoable.

```bash
python -m qualix.cli --project study.qlx audit-verify
python -m qualix.cli --project study.qlx audit-stats
python -m qualix.cli --project study.qlx audit-log --limit 20 --order desc
python -m qualix.cli --project study.qlx audit-export --out audit.csv --format csv \
  --type ai.suggestion_confirmed
```
