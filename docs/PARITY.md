# Parity verification

Goal: prove that qualix's data model and query semantics match what a
reference desktop QDA application actually stores/computes, using its official
sample project as ground truth - not just self-consistency tests.

## Ground truth fixture

`tests/fixtures/sample_project_export.json` (≈ 6 MB) is a **read-only export**
of the reference sample project database, produced by the workspace's read-only
bridge script. It contains: project record, user profiles, items, sources
(plain text + metadata), extended items, coding references, compound regions,
roles, links, annotations, queries, matrices, categories, search folders,
framework matrices, dataset tracking and event logs.

`qualix.importers.legacy_project.import_legacy_export()` maps the legacy
relational model onto qualix's SQLite schema.

## What is compared (`tests/test_parity.py`)

| # | Test | Ground truth | Result |
|---|---|---|---|
| 1 | `test_import_counts_match_source_database` | Raw table counts/type distribution | codes 128 (+6 sentiment), sources 72, memos 16, cases 186, classifications 7, attributes 63, coding refs 4357, regions 43, annotations 24, queries 40, matrices 4, sets 15, set members 113, relationships 86, attribute values 2353 - **exact** |
| 2 | `test_decoded_names_match_stored_names` | key-887 encoded item names | decoded names match (e.g. `ΜχξϜδ` → `Mixed`) |
| 3 | `test_hierarchy_matches_reference_for_content_items` | stored hierarchical names (reference uses `\\` separators) | 0 mismatches for folder / code / case / source / memo; nested **Attitude → Mixed** preserved |
| 4 | `test_text_spans_match_reference_spans` | stored coding references (text type) | 4,214 spans identical in `(code, source, start_x, length_x)`; 200 sampled `coded_text` slices equal the source text; reference-type distribution 4214 / 52 stream / 51 image / 35 entire / 5 rows - **exact** |
| 5 | `test_coverage_matches_independent_merge` | Independent interval merge over raw refs | reference count, source count and merged coded characters match |
| 6 | `test_coding_query_aggregation_follows_role15` | aggregate-children role | include_children result length equals merged self+children refs; larger than own refs |
| 7 | `test_matrix_coding_matches_reference_cells` | Matrix `Views on fishing decline by fishing involvement`: stored cell reference counts | **30 of 32 cells exact**; row 5 (`Due to regulations`) columns 0 & 2 differ by +1 (see edge case below) |
| 8 | `test_crosstab_matches_reference_matrix_totals` | Crosstab result matrix `Column TotalAssignedObjectCount` for Age Group × Gender (12 columns) | **all 12 exact** (e.g. 30-39 Female = 3/3, 40-49 Female = 9, 50-59 Male = 20) |

Additional verification (other test files):

* **Name codec** (`tests/test_namecodec.py`): 17 vectors probed against the
  legacy shifted-name codec (key 887; surrogate skip +0x800; 16-bit wrap) -
  all pass.
* **Native `.nvp` loader** (`tests/test_nvivo_native.py`,
  `docs/NVIVO-COMPATIBILITY.md`): official NVivo R14.23.0 sample
  (`Top High School Alumnae Survey`, 68 MB, Project.Version 20.8.0.3) is
  attached from a temporary copy to SQL Server LocalDB, imported and verified
  (title decoded, 104 codes, 520 cases, 19 attributes, 9,861 values, 6,318
  coding references, 8 sets, 13 queries, 16 matrices, self-check and audit
  chain valid; original SHA-256/mtime unchanged). Fidelity gaps (dataset
  table/cell refs, typed attributes, executable queries/matrices, Mac
  `.nvpx`) are listed in the research note.
* **QDPX** (`tests/test_qdpx.py`, `tests/test_gap_qdpx_fidelity.py`): export →
  validated against the REFI QDA-XML 1.0 `Project.xsd` → re-import → counts,
  text, spans, nested codes, variable values round-trip. Extension v2 preserves
  annotations (also standard Notes/PlainTextSelection), AI runs/suggestions/
  grounding provenance, classification/attribute/option/membership metadata,
  typed and see-also links, source metadata and regions; loss report v2
  enumerates every store with disposition. Fresh imports apply project
  title/description (`--title`/`--description` override; merge preserves).
* **Web API** (`tests/test_autocode_api.py`): end-to-end Starlette TestClient
  flow over tree, sources, coding, queries, matrix, framework cells, cases,
  attributes, graph and report.
* **Queries/coding/autocode**: unit tests for AND/OR/NOT/NEAR/PRECEDING/
  SURROUNDING, phrase/all/any/boolean text search, word frequency,
  coding comparison κ, paragraph/speaker/heading auto-code.
* These parity tests require the local-only real-sample export fixture and
  skip automatically when it is absent (see `tests/fixtures/README.md`). The
  full repository suite runs 1,200+ tests including the non-parity coverage
  listed above.

## Known edge cases / limitations

1. **Matrix row 5 +1 discrepancy (resolved as historical drift)** - reference
   cell counts for `Due to regulations × Commercial Fishing = True` and
   `× Recreational Fishing = True` are 1 and 2; qualix's live merged
   intersection yields 2 and 3. The cause is a coding created on
   22 July 2010 after the saved matrix result was generated on 28 June 2010
   (`0830792c-8ee1-46f6-94cc-f7ad23542805`). Reconstructing the matrix with
   references that existed at matrix creation time matches **32/32 cells** and
   the historical reference multiset exactly. Live query semantics are kept
   unchanged; only the live parity test documents the +1 drift.
2. **Case/dataset row linkage** - for the `Attitudes on commercial fishing by
   community` matrix (rows are Cases, columns are Codes), the cell references
   live on the survey dataset and depend on case↔dataset-row bindings (role
   tag packing) which were not fully reconstructed; not asserted.
3. **Non-content item hierarchy** - the reference stores hierarchical names
   for attributes/sets/relationships as bare names (not folder-qualified), so
   qualix's computed paths differ for those types by design; parity is
   asserted for folders/codes/cases/sources/memos.
4. **Text search / word frequency parity** - the reference uses Lucene.Net 2.9
   with Snowball stemming + WordNet synonym expansion; qualix implements the
   same operator and option model in Python but does not bundle WordNet or
   Snowball and matches indexes over `plain_text` rather than a prebuilt Lucene
   index. Exact lucene-hit parity was therefore not asserted; query syntax,
   boolean semantics, stop words, min length and word counts are unit-tested.
5. The fixture covers the **Windows** sample project only; the Mac project
   database format is not represented.

## Reproduce

```powershell
cd qualix
$env:PYTHONPATH = "src"
python -m pytest tests/test_parity.py -o addopts="" -v
```
