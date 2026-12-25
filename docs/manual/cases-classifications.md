# Cases, classifications & comparison

**English** | [简体中文](../zh/manual/cases-classifications.md)

Cases represent participants, sites, documents or other units of analysis.
Classifications group typed attributes; attribute values can drive matrices,
crosstabs and framework rows.

## Cases workspace (React)

![Cases and classifications](../screenshots/cases.png)

- **New case** - name (required), optional alias and description.
- **Search cases** matches name, alias, description and attribute display
  values.
- **Edit case / Delete case** - deletion shows a preview (child cases, source
  links, attribute values, consent links, dataset rows, framework cells) and is
  blocked when a consent record still links the case or its sources. Delete is
  undoable.
- **Linked sources** - link whole sources (`whole`), text spans (`span`) or
  dataset rows (`row`); chips show link kind (`· legacy` bindings come from
  folder/relationship structure and are superseded by explicit links).
- **Create cases from sources** - one case per selected source, linked whole.
- **Attribute values** - every attribute of every case classification is
  listed; each row saves/clears independently. Booleans are a select
  (Not set/true/false), dates use the date picker, multi-select is read-only in
  the UI (edit via classification sheet import). Saving a value auto-enrols the
  case in that classification.
- **New classification** - case or file classification with an optional first
  attribute (Text, Number, Date, Boolean, Single select, Multi select).
- **Export sheet / Import sheet** - see below.

## Classification sheets (CSV / TSV / XLSX)

- **Export**: pick classification, format and redaction
  (`Unmasked` / `Masked` / `Consented only`). Columns:
  `item_id,name,alias,<attributes>`; multi-select values are joined with `; `.
  Masked/consented exports add a `__qualix_redaction` column and cannot be
  re-imported (they are for sharing, not round-trips).
- **Import**: upload a sheet, preview the plan (rows, create/update counts,
  new options, validation errors with row numbers), then apply. Options:
  create missing cases, and what to do with unknown select values
  (reject / create option / clear). Empty cells change nothing; a non-empty
  multi-select cell replaces the whole selection. Limits: 50,000 rows × 500
  columns, 20 MB; `.xls` (legacy) is rejected.
- CLI: `classification sheet-export` / `classification sheet-import`
  (`--dry-run`, `--create-missing`, `--on-unknown-option`,
  `--separator`, `--types '{"Score": "number"}'`).
  Note: after a consent withdrawal, CLI sheet import fails the privacy-revision
  guard - use the React UI or HTTP API, which send `expected_privacy_revision`.

## Survey import

Two entry points produce the same result (cases + attributes + codable
response sources + a dataset document):

- React **Sources → Import survey** wizard (choose file → map columns →
  preview → import).
- CLI:

```bash
python -m qualix.cli --project study.qlx import-survey survey.csv --auto-plan --out-plan plan.json
# edit plan.json, then:
python -m qualix.cli --project study.qlx import-survey survey.csv --plan plan.json --dry-run
python -m qualix.cli --project study.qlx import-survey survey.csv --plan @plan.json --sheet Responses --into Data
```

Layouts: **one source per respondent** (`per_response`), **one source per
question** (`per_question`) or **one dataset document** (`single`). Columns are
classified as *Codable response* (becomes source text) or *Classifying
attribute* (typed; select attributes can declare choices). `dataset list` /
`dataset show <source-id>` inspect imported rows. `dataset provenance [<source-id>]`
reports attribute provenance coverage, and `dataset repair-provenance <source-id>`
(optionally with `--apply`) links only live attribute values the import journal
proves came from the dataset payload. Dataset rows can be coded
(`case code ... --row N [--col M]` or via the UI), and row/cell references keep
their case context.

## CLI reference

`CASE_REF` = id, path or unique case name; `ATTRIBUTE` = id, name or
`Classification/Attribute`.

```bash
# Cases
python -m qualix.cli case create Ken --classification Participant \
  --set "Region=North" --set "Age Group=52" --json
python -m qualix.cli case list --attribute "Region=North" --has-sources --sort sources --json
python -m qualix.cli case update Ken --alias K --description "Fisher, 52" --json
python -m qualix.cli case link Ken interview-ken.txt --kind span --range 3:60 --json
python -m qualix.cli case link "Respondent 01" survey.csv --kind row --row 4 --json
python -m qualix.cli case from-sources a.txt b.txt --classification Participant --json
python -m qualix.cli case code Ken "Natural environment/Fishing" --source interview-ken.txt --range 0:14 --json
python -m qualix.cli case merge Ken "Ken (old)" --dry-run --json
python -m qualix.cli case merge Ken "Ken (old)" --yes --attribute-policy keep --json
python -m qualix.cli case split Ken --name "Ken follow-up" --copy-attribute Region --json
python -m qualix.cli case delete Ken --dry-run --json
python -m qualix.cli case delete Ken --yes --json

# Classifications and attributes
python -m qualix.cli classification create Participant --json
python -m qualix.cli classification attr-add Participant Region \
  --type single_select --option North --option South --json
python -m qualix.cli classification attr-option-add Participant Region East --json
python -m qualix.cli classification attr-option-remove Participant Region North --on-in-use retire --json
python -m qualix.cli classification sheet-export Participant sheets/participants.csv --json
python -m qualix.cli classification sheet-import Participant sheets/participants.csv --dry-run --json
```

Notes and guardrails:

- Attribute types: `text`, `integer`, `number` (finite decimal), `date`
  (`YYYY-MM-DD`), `boolean`, `single_select`, `multi_select`. Type changes are
  blocked while values exist. Select options are enforced only when defined;
  retired options keep historical values but refuse new ones.
- `case set CASE REF ATTR VALUE` (use `--add` to append multi-select values,
  `--clear` to clear).
- `case link --kind span --range START:END` is **start:end (exclusive)**;
  `--kind row --row N` links one dataset row. Explicit links suppress legacy
  tree/relationship bindings; `case backfill` materialises legacy bindings.
- `case merge`/`case split` are atomic and undoable; merge rewrites saved
  matrices and framework summaries to the target.
- Consent-linked cases/sources cannot be deleted until the consent is
  withdrawn or unlinked (`consent_linked_case` / `consent_linked_source`).

## Matrices, crosstabs and comparison

![Compare matrices](../screenshots/explore.png)

- **Compare tab** (React): matrix modes **Codes × attributes**,
  **Codes × codes**, **Codes × sources** with metrics
  References/Sources/Characters, percentages (column/row), transpose, totals,
  and clickable cells (saved analyses) that list contributing references.
  **Attribute crosstab** counts cases by two attributes. Saved analyses can be
  re-run and are flagged `(stale)` with reasons when the project changed.
- **CLI**:

```bash
python -m qualix.cli compare \
  --rows-json '[{"code":"Economy/Fishing"}]' \
  --columns-json '[{"attribute":"Community","value":"North"}]' \
  --metric references --percentages column --save "Fishing by community" --json
python -m qualix.cli crosstab --code "Economy/Fishing" --by-attribute Community \
  --metric cases --json
```

- **Human vs AI comparison**: `ai-coder compare` (optionally `--code`,
  `--source`) reports agreement, Cohen's κ, AI vs human references and
  per-code breakdowns; the Compare tab exposes the same for the AI coder
  identity. Two-human-coder κ is available via the classic
  **Analyze → Compare → Coding Comparison** dialog (code vs code).

## Framework matrices

![Framework matrices](../screenshots/framework.png)

- **New framework** chooses rows (cases and/or sources) and code columns.
- Each cell shows the contributing references and an editable **synthesis
  summary** (≤ 8,000 chars, `Plain` or `Markdown` format) with **Save** /
  **Save all (N)** / **Discard drafts**. Concurrent edits surface
  **Server summary changed** with *Use server version* / *Overwrite*.
- Rows/columns can be added later (**Add row…**, **Add code column…**); removal
  and framework deletion are API-only for now.
- CLI: `framework-create NAME --row <item-id> --column <code-id>`. The richer
  cell API (excerpts, evidence links) is documented in the OpenAPI schema at
  `/api/v1/openapi.json`.
