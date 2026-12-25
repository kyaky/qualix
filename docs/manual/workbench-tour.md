# Workbench tour

**English** | [简体中文](../zh/manual/workbench-tour.md)

Qualix serves two local UIs from one engine:

- **React workbench** - `http://127.0.0.1:8765/app/` (this is what the desktop
  app opens by default).
- **Classic workspace** - `http://127.0.0.1:8765/` (desktop-style ribbon; see
  the end of this chapter).

## Sidebar navigation

| Tab | What it does |
|---|---|
| **Overview** | Project stats, guided next steps (add source → build codebook → code), recent sources, export entry point, last audit event. |
| **Cases** | Cases, classifications, typed attributes, classification sheets. See [Cases & classifications](cases-classifications.md). |
| **Frameworks** | Framework matrices (rows × code columns with summaries). |
| **Sources** | Add/import sources, read text, quick coding, annotations, coder filter. |
| **Coding** | The main coding workspace: source list, reader with highlights, code palette, in-vivo coding, references inspector. |
| **Codes** | The codebook workspace: tree/table, properties, merge/split/move, import/export. |
| **Memos** | Project memos and notes. |
| **Compare** | Human-vs-AI comparison and reliability (κ). |
| **Reports** | Project summary, configurable saved reports, downloads. |
| **Explore** | Co-occurrence / relationship / hierarchy graphs with SVG + JSON export. |
| **QDPX** | REFI-QDA project import/export with loss report. |
| **Search** | Full-text search across sources; run saved text/coding/QQL queries. |
| **Logbook** | Research diary entries. |
| **Prompts & chat** | Versioned prompt library and offline chat with citations. |
| **AI & autonomy** | AI provider settings, grounded suggestions, autonomy policy. |
| **Privacy** | Consent registry, PII scan, withdrawal, pseudonyms, share packages. |
| **Audit** | Hash-chained event log with filters and export (JSON/CSV/HTML/MD). |

Top bar (all tabs): **Refresh**, **Undo**, **Redo**, **Export**. The sidebar
footer shows the local/private note, **Export project** and a link to the
classic workspace.

## Sources workspace

- **+ Add source** (or Overview guide cards) opens the **Add a source** modal:
  - **Paste text** - type or choose a local `.txt`/`.md`/`.csv` file; the
    browser reads it into the form.
  - **Import local file** - give an absolute path to a TXT, Markdown, DOCX,
    PDF, HTML, RTF, ODT, CSV/TSV or XLSX file; the **engine** reads the file
    from disk (nothing is uploaded anywhere).
- The reader shows a **Coverage** meter, word count and coded-passage counts.
- Quick coding: select text, pick a code (or type a new code name for in-vivo
  coding), press **Code selection** or `Ctrl/⌘+Enter`.
- Right inspector: coder filter (including hidden AI coders), reference list
  with remove `×`, and annotations.
- **Import survey** opens the survey import wizard (CSV/TSV/XLSX → cases,
  attributes, response sources).

## Coding workspace

![Coding view](../screenshots/coding.png)

1. Pick a source from the left list (filterable).
2. Highlight a passage with the mouse, or press `Enter` in the document to
   enter **keyboard caret mode** (arrows to move, `Shift`+arrows to extend,
   `Ctrl/⌘`+arrows for words, `Home`/`End` for line bounds, `PageUp/PageDown`
   for paragraph jumps, `Esc` to exit).
3. Check one or more codes in the palette (categories are excluded), then
   **Code selection** - or press a favourite slot `Alt+1…9`.
4. **Code whole source** applies the checked codes to the entire text.
5. **In-vivo coding**: type a name (or **Use selection**), choose a parent,
   then **Create & code selection**. An existing same-named theme under the
   parent is reused.
6. The **References** inspector lists every reference with offsets and quote;
   manual references can be **Uncode**, **Resize** (numeric start/length in
   Unicode code points) or **Recode**. AI-linked references are read-only here
   and managed in the AI panel.

Highlights use each code's stored colour; the tooltip lists every code covering
a segment.

## Codes (codebook) workspace

![Codebook](../screenshots/codebook.png)

- **Tree** and **Table** views, filter by name/path/nickname/description, sort
  by Path/Name/Usage, collapse/expand all. The tree is virtualised, so large
  codebooks stay fast.
- Rows show colour dot, nickname chip, `Σ` aggregate chip, description `✎`,
  favourite `★`, shortcut slot and `own` / `Σ incl. subcodes` counts.
- Select a node to open the **properties drawer**: name, nickname,
  description/code memo (≤ 20,000 chars), colour (16 pastels or hex), role
  (**Theme - codable** / **Category - organises subcodes**), aggregate
  subcodes, parent, coverage bars and a paged reference list with
  **Open source**.
- Row actions: `F2` rename, **Split…**, **Move** (`Ctrl/⌘+M`, with position
  before/after a sibling), **Delete…** (codes only, with preview: subcodes,
  references, matrices, frameworks, saved queries, sets, links, annotations,
  and a keep-subcodes / promote-children choice). Folders are deleted via the
  classic API, not this workspace.
- **Merge…** multi-selects codes and merges them into a target with a preview
  (per-source ready/blocked status); references move, children are promoted,
  dependants (saved queries, sets, framework summaries, matrices) are
  rewritten, and one undo reverses the whole merge.
- **Export / Import** the codebook as CSV, JSON (lossless), QDC (REFI-QDA),
  Excel or Word; import previews create/reuse/rename/skip plans with
  validation errors before anything is applied.
- Press **?** for the codebook keyboard shortcuts.

## Frameworks workspace

![Framework matrices](../screenshots/framework.png)

- Rows are cases or sources; columns are codes. Each cell shows the coded
  references plus an editable **synthesis summary** with a per-cell tone
  (`Plain`/positive/negative/…) and **Save**.
- **Add row…** (cases/sources), **Add code column…**, **New framework**,
  **Save all**, **Discard drafts**. Cell saves are journaled and undoable.

## Compare

Human-vs-AI comparison and inter-coder reliability:

- Pick two coders (e.g. *Default User* vs the AI coder identity) and a code
  set; Qualix computes agreement (Cohen's κ) and shows per-segment diffs.
- Matrices and crosstabs live here too (see
  [Analysis](analysis-queries-reports.md)).

## Reports workspace

![Reports](../screenshots/reports.png)

- **Live project summary** is always available.
- **Create report**: name, format (Markdown default; exports also produce
  XLSX/DOCX/PDF/HTML/JSON/GraphML via the export dialog), **Redaction** mode
  (`none`, **Masked - pseudonyms + PII patterns**, `consented`), and content
  blocks (Summary, Extracts, Codebook, Code × document, Memos, Cases,
  Matrices, Frameworks, AI-use statement, Relationships).
- **Save report** keeps it as a named report; select one to preview, then
  download.

## Explore workspace

![Explore](../screenshots/explore.png)

- **Relationships** - explicit links between items (node size scales with
  degree).
- **Code co-occurrence** - codes that occur in the same source.
- **Code hierarchy** - the codebook as a graph.
- **Download SVG / Download JSON** for reuse in papers or other tools.

## QDPX, Search, Logbook, Prompts & chat, AI & autonomy, Privacy, Audit

These tabs are covered in their own chapters:

- QDPX and native formats → [Sources, import & export](sources-import-export.md)
  and [Native formats](formats-and-compatibility.md)
- Search + saved queries → [Analysis](analysis-queries-reports.md)
- Privacy/consent/PII → [Privacy & governance](privacy-ai.md)
- AI settings, suggestions, autonomy, prompts & chat → [Privacy & governance](privacy-ai.md)
- Audit → [Privacy & governance](privacy-ai.md) and
  [Automation](automation-cli-api-mcp.md)

## Classic workspace

![Classic workspace](../screenshots/classic-workspace.png)

The classic desktop-style UI (purple title bar + ribbon) is served at `/`.
View tabs: **Sources, Codes, Queries, Framework Matrices, Cases &
Classifications, Graph, AI Review, Report**. Ribbon groups include
File/Home/Create/Import/Explore/Analyze/Share/View with **New Folder**, **New
Code**, **New Case**, **Import File**, **Code Selection…**, **Annotate…**,
**Undo/Redo**, **Verify Audit**, **Coding Query** and **Matrix Coding**. The
**Queries** view builds AND/OR/AND NOT/NEAR coding queries and code × code
matrices interactively; **Home → Start Page** has tiles for New Source, New
Code, New Case and Import File. The title bar links back to the modern
workbench (**New workbench ↗**).
