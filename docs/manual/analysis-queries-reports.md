# Analysis, search, reports & export

**English** | [简体中文](../zh/manual/analysis-queries-reports.md)

## Text search

Use the **Search** tab in the React workbench (or classic **Search** / CLI
`search`).

| Mode | Behaviour |
|---|---|
| `phrase` | Entire query is one literal phrase; spaces and quotes are literal. |
| `all` (default) | Every whitespace-separated term must occur in a source; hits are all term occurrences. |
| `any` | At least one term occurs; hits are occurrences of any term. |
| `boolean` | Document-level expression with `AND`, `OR`, `NOT` (uppercase), parentheses and quoted phrases; implicit AND between adjacent terms; precedence `NOT` > `AND` > `OR`. |

Options: `match_case` (default off), `whole_words` (default on; skipped for
CJK/kana/Hangul and effectively skipped with wildcards), `wildcards`
(`*` any run of word characters, `?` one), scope (`scope_ids` for
folders/sets; a code or case id does not expand for text search),
`max_hits` (default 5,000) and `context_chars` (default 60; MCP 80).

Search is **lexical** (no stemming or synonyms). FTS5 accelerates whole-word
ASCII queries; everything else falls back to a Unicode-aware scan. Hits are
sorted by source path then offset.

```bash
python -m qualix.cli --project study.qlx search "fishing water" --mode boolean
python -m qualix.cli --project study.qlx search "fish*" --wildcards
python -m qualix.cli --project study.qlx --json wordfreq --limit 30
```

> Text search has no proximity operators. `NEAR` / `PRECEDING` / `SURROUNDING`
> exist in **coding queries and QQL**, where spans are already coded.

Save searches in the Search tab (**Save current search**) or via
`saved-query`. Saved queries appear in the **Saved searches** list with
**Run** / **Delete**. Coding/QQL saved queries created on the CLI/API/classic
workspace can also be run from there; the React tab has no authoring form for
those two types.

## Coding queries and QQL

A coding query combines code spans with set logic and proximity. Two input
styles exist:

1. **QQL** - readable boolean expressions over codes:

```
code("Theme")                  # Theme + all descendant codes
code("Theme", false)           # exact code only; code_exact("Theme") is equivalent
code("Theme/Trust")            # slash path or full "Codes\\Theme\\Trust" path
code("Alpha") OR code("Beta") AND NOT code("Gamma")
(code("Alpha") OR code("Beta")) AND code_exact("Gamma")
near(code("Trust"), code("Risk"), 30)        # spans within 30 characters (default 100)
preceding(code("Trust"), code("Risk"), 5)    # first ends before second starts
surrounding(code("Outer"), code("Risk"))     # first contains second
```

- Precedence: parentheses, `NOT`, `AND`, `OR`. `NOT NOT` is allowed.
- Identifiers resolve by UUID, exact name/path, then case-insensitively;
  ambiguity suggests using a full path or UUID.
- Limits: 5,000 chars, 500 tokens, nesting depth 50, distance ≤ 1,000,000.
- `case(...)` and `attr(...)` appear in the in-product help as planned leaves
  and are **not implemented**; they fail as syntax errors.
- Scope (`--scope`, repeatable; API `scope_ids`): folder (source subtree,
  plus sources attached to cases inside), code (sources where the code subtree
  has references), set (static/dynamic, nested), case (attached sources,
  span-aware), source. An empty/absent scope means the whole project for
  ad-hoc queries (saved queries whose scope members were withdrawn return no
  results).

```bash
python -m qualix.cli --project study.qlx qql 'code("Trust") OR code("Isolation") AND NOT code("Risk")' --scope Codes
python -m qualix.cli --project study.qlx qql --parse-only 'near(code("Trust"), code("Risk"), 30)'
```

2. **JSON criteria tree** (`coding-query`, saved queries, HTTP API):

```json
{"op": "ANDNOT",
 "children": [
   {"code_id": "<code-uuid>", "include_children": true},
   {"codes": ["<uuid-1>", "<uuid-2>"], "include_children": true}
 ]}
```

Operators: `AND` (span intersection), `OR` (union), `NOT` (complement),
`ANDNOT` (subtract), `NEAR` (gap ≤ `distance`, default 100; add
`"within": true` to return the union span), `PRECEDING`, `SURROUNDING`.
Leaves: `code_id` or `codes`, optional `include_children` (default true).
Categories in coding queries expand; `include_children:false` on a category is
an error.

```bash
python -m qualix.cli --project study.qlx --json coding-query \
  '{"op":"OR","children":[{"code_id":"<uuid>"}]}'

# Saved queries (text_search | coding | qql)
python -m qualix.cli --project study.qlx --json saved-query list
python -m qualix.cli --project study.qlx saved-query add --name "Trust near risk" \
  --type qql --criteria '{"expression":"near(code(\"Trust\"), code(\"Risk\"), 30)"}'
python -m qualix.cli --project study.qlx --json saved-query run "Trust near risk"
```

Results are grouped by `(source, region)`: each segment has `start`, `length`
and `text` (Unicode code points). Codes referenced by a saved query are
protected from silent deletion; a saved query referencing a deleted item fails
with a 409 asking you to edit it.

The classic workspace **Queries** tab still offers the simple interactive
AND / OR / AND NOT / NEAR builder and a code × code matrix builder.

## Matrices, crosstabs and reliability

See [Cases, classifications & comparison](cases-classifications.md) and the
`compare` / `crosstab` CLI commands. In short:

- Matrix API `POST /api/v1/queries/matrix` accepts row/column descriptors
  (`code`, `attribute_value`, `items`, `case`, `source`, …), metrics
  (`references`, `sources`, `characters`, `cases`, `items`), transforms
  (`row_percent`, `column_percent`, `table_percent`, `binarize`,
  `normalize_row`, `normalize_column`), optional cells coefficients and
  `save`.
- Reliability: `POST /api/v1/queries/coding-comparison` for two codes or
  coders; `POST /api/v1/queries/human-ai-comparison` (or
  `ai-coder compare`) for human vs AI; both return agreement, Cohen's κ and
  character counts.

## Explore visualisations

The **Explore** tab renders three graph modes and exports **SVG** or **JSON**:

- **Relationships** - explicit item links; node size scales with degree.
- **Code co-occurrence** - edges connect codes occurring in the same source;
  edge width scales with shared sources (document-level, not passage overlap).
- **Code hierarchy** - the codebook tree.

## Reports

The **Reports** tab always shows a live project summary. To make a report:

1. Set **Report name**, **Format** (Markdown default; the export dialog also
   renders XLSX/DOCX/PDF/HTML/JSON/GraphML), **Redaction** (`none`, `masked`,
   `consented`).
2. Tick content blocks: Summary, Extracts, Codebook, Code × document, Memos,
   Cases, Matrices, Frameworks, AI-use statement, Relationships.
3. **Save report**, then preview/download it.

Redaction modes:

- `none` - internal data as-is.
- `masked` - pseudonyms and PII patterns applied consistently.
- `consented` - only data covered by active, unexpired consent with purpose
  `sharing`; consent filtering applies to cases, memos, extracts and scopes.

Excluding or scoping sources also drops memo provenance that references the
excluded sources, preventing leaks.

## Export pack and share packages

```bash
# Full export pack
python -m qualix.cli --project study.qlx export --format xlsx --out evidence.xlsx
python -m qualix.cli --project study.qlx export --format pdf --out report.pdf \
  --config '{"blocks":["summary","cases","matrices","frameworks"],"redaction":"masked"}'

# Single-dataset CSV/TSV extracts
python -m qualix.cli --project study.qlx export --format csv --dataset extracts --out extracts.csv
python -m qualix.cli --project study.qlx export --format csv --dataset cases --out cases.csv

# Self-contained read-only share package (HTML or zip)
python -m qualix.cli --project study.qlx share --format zip --out share.zip
```

- Formats: `xlsx`, `docx`, `pdf`, `html`, `md`, `csv`, `tsv`, `json`,
  `graphml`. XLSX supports the workbook sheets (summary/codebook/extracts/
  code × document/memos/cases/AI statement); CSV/TSV take either
  `--dataset extracts|codebook|cases|memos` or explicit extract blocks.
- Config keys (`--config` JSON or `@file`): `blocks`, `title`,
  `excluded_source_ids`, `scope_ids`, `redaction`, `dataset`,
  `include_project_level`, `schema_version`. Unknown keys are rejected.
- Filenames are slugified with an 80-char cap; Windows reserved names are
  prefixed `qualix-`. CSV cells starting with `= + - @` are protected against
  spreadsheet formula injection.
- Reports saved in the project can be exported with `--report <name-or-id>`.
- **PDF** uses bundled/platform Unicode fonts; complex scripts are supported
  where a suitable system font exists.
- **GraphML** exports the explicit relationship/co-occurrence graph for tools
  such as Gephi or yEd.
