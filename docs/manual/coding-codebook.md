# Coding & codebook

**English** | [简体中文](../zh/manual/coding-codebook.md)

## Codebook workspace (Codes tab)

![Codebook](../screenshots/codebook.png)

- **+ New code** (or **New code** in the empty state): name, parent
  (defaults to the selected node or Top level), description/coding rules,
  nickname, role (**Theme** or **Category**), aggregate flag, colour.
- **+ New folder**: one field (folder name). It inherits the currently
  selected node as parent, so select a folder or Top level first; a folder
  cannot be placed under a code.
- **Tree view**: expand/collapse, colour dot, nickname chip, category chip,
  `Σ` for aggregate codes, `✎` for descriptions, `★` favourite, shortcut slot
  and `own` / `Σ incl. subcodes` counts. Tree and table are virtualised for
  large codebooks (over 300 nodes / 200 rows).
- **Table view**: flat codes with columns Code/path, Role, Refs (own),
  Refs incl. subcodes, Sources, Coded chars, Colour, Nickname, Aggregate,
  Memo and Modified; sortable headers and selection checkboxes.
- **Filter** searches name, full path, nickname and description while keeping
  ancestors; sort by Path, Name or Usage.
- **Properties drawer** (click a node): name, nickname (≤ 64 chars),
  description (≤ 20,000 chars), colour (16 swatches or hex), role, aggregate
  subcodes, parent, coverage bars, paged reference list with **Open source**,
  and **Copy path / Split… / Delete…**. Unsaved drafts survive tab switches
  and prompt before discarding.
- **Rename**: `F2` inline (Enter commits, Escape cancels) or edit in drawer.
- **Move**: row **Move** or `Ctrl/⌘+M`; choose destination and position
  (before/after sibling). Drag-and-drop also moves codes/folders with valid
  targets only.
- **Delete code**: opens a preview (subcodes, references, matrices,
  frameworks, saved queries, sets, links, annotations). Choose delete subtree
  or keep subcodes and move own references to a target. Confirmation is
  undoable; deleting a code named by the autonomy policy also offers to
  update the policy (that update is not undone).
- **Merge codes**: multi-select ≥ 1 codable code → **Merge…** → choose target
  → **Preview merge** (ready / blocked per source) → **Merge**. References
  move to the target (duplicates collapsed), children are promoted to the
  source's parent, dependants are rewritten, and one undo reverses it.
  Merges are blocked if the autonomy policy references a source code or if
  both sides hold confirmed AI suggestions for the same passage.
- **Split code**: three steps. Step 1 chooses mode (original becomes a
  category with subcodes, or independent codes), 2-20 new code names/colours,
  default destination for unassigned references, optional parent/description
  copy. Step 2 assigns references (manual references may go to several
  targets; an AI-linked reference only to one). Step 3 reviews and confirms.
  Saved queries/matrices are rewritten so existing analyses keep matching;
  one undo reverses the split.
- **Export / Import** codebook: CSV, JSON (lossless), QDC, Excel, Word.
  Import shows a preview plan (create/reuse/rename/skip/errors) before
  applying and re-validates if codebook/privacy state changed.
- Press **?** for keyboard shortcuts: arrows, Home/End, Enter, F2, Delete,
  Space, `Ctrl/⌘+M`, multi-select with `Ctrl/⌘+click` and `Shift+click`,
  Escape clears selection.

```bash
python -m qualix.cli --project study.qlx --json add-code "Trust" --colour "#336699" \
  --nickname "TR" --role theme
python -m qualix.cli --project study.qlx --json codes
python -m qualix.cli --project study.qlx --json codebook export --format qdc --out codebook.qdc
python -m qualix.cli --project study.qlx codebook import codebook.qdc --dry-run
```

The `codebook`/`coding`/`saved-query` command families expose the same
operations (`codebook merge`, `split`, `move`, `delete`, `coding code`,
`coding in-vivo`, favourites/shortcuts, reference resize/recode/remove).
Use `--help` on each subcommand for exact flags.

## Coding workspace

![Coding view](../screenshots/coding.png)

Layout: source list (left), reader + coding bar (centre), **References**
inspector (right).

1. **Select a source** (filterable).
2. **Highlight** text with mouse/touch drag, or press `Enter` in the document
   to enter **keyboard caret mode**:
   - `←/→` move by code point, `Shift+←/→` extend selection,
     `Ctrl/⌘/Alt+←/→` move by word, `↑/↓` move by visual line,
     `Home/End` line bounds, `Ctrl/⌘+Home/End` document bounds,
     `PageUp/PageDown` jump paragraph boundaries, `Ctrl/⌘+Enter` submit,
     `Enter` re-announce instructions, `Escape` exit and clear.
3. **Check codes** in the palette (filterable; categories excluded; ★ toggles
   favourite; shortcut slot 1-9). The counter shows how many are checked.
4. **Code selection** applies the checked codes (or `Ctrl/⌘+Enter` anywhere
   in the Coding tab, or `Alt+1…9` for a favourite slot).
   **Code whole source** applies every checked code to the full text.
5. **Favourites / recents** render as one-click chips; when there are no
   favourites, up to 8 recents are shown.
6. **In-vivo coding**: enter or **Use selection** to fill a name (first 120
   chars, whitespace collapsed), choose a parent, **Create & code selection**.
   An existing same-named theme is reused; a category with that name raises
   an error. The new code records in-vivo provenance.
7. **Reader** highlights use stored code colours; tooltips list covering
   codes. Cell-region references on generated survey response sources are
   projected onto their document offsets and highlighted alongside plain
   text references.
8. **References inspector**: each reference shows code, offsets and quote.
   Manual references can be **Uncode**, **Resize** (start/length in Unicode
   code points) or **Recode**. AI-linked references are read-only here; use
   the AI panel to dispute/reject them.

The **Sources** tab also offers a simpler quick-coding flow (single code or
new code input, coverage meter, annotation editor, coder filter including
hidden AI references). Its highlights use a hash palette rather than stored
code colours.

## Coding concepts & rules

- Spans are **Unicode code points**; offsets match across UI, CLI and API.
- References carry a coder (`Default User` or an AI coder identity), optional
  region/dataset coordinates and AI provenance when generated by AI.
- Categories organise subcodes and are not codable. `aggregate` makes a theme
  include descendant references in roll-ups.
- Coverage is computed over merged spans; coding queries intersect/union spans
  per source (and per region/row coordinate group).
- Coding operations are journaled; `undo`/`redo` reverses/reapplies them
  (including multi-code coding as one step).
- AI references appear with an `AI` badge and can be hidden from coding lists
  via `ai-coder visibility --hide`.

```bash
python -m qualix.cli --project study.qlx --json coding code --source Ken.txt \
  --code "Natural environment/Fishing" --start 0 --length 14
python -m qualix.cli --project study.qlx --json coding in-vivo --source Ken.txt \
  --start 0 --length 14 --name "Fishing life"
python -m qualix.cli --project study.qlx --json coding-query \
  '{"op":"AND","children":[{"code_id":"<uuid-1>"},{"code_id":"<uuid-2>"}]}'
```
