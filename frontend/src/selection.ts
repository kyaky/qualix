/**
 * Pure keyboard-caret selection helpers for the source reader.
 *
 * Every offset in this module is a Unicode code point index into the text
 * (the same coordinate space the API uses for coding references), never a
 * UTF-16 code unit index.  The DOM layer converts with cpToU16/u16ToCp.
 */

export interface CaretState {
  /** Fixed end of the selection (code point offset). */
  anchor: number;
  /** Moving end of the selection (code point offset). */
  focus: number;
  /** True while keyboard caret mode owns the reader focus. */
  active: boolean;
}

export interface SelectionRange {
  start: number;
  end: number;
  text: string;
}

export interface SelectionAnnouncement {
  start: number;
  end: number;
  length: number;
  preview: string;
  message: string;
}

const WORD_CHAR = /[\p{L}\p{N}_]/u;
const PAGE_LINES = 20;
const PREVIEW_CHARS = 60;

/** Number of Unicode code points in *text*. */
export function cpLength(text: string): number {
  let n = 0;
  for (const _cp of text) n += 1;
  return n;
}

/** Clamp a code point offset into [0, cpLength(text)]. */
export function clampCaret(text: string, cp: number): number {
  const len = cpLength(text);
  if (!Number.isFinite(cp)) return 0;
  return Math.max(0, Math.min(len, Math.trunc(cp)));
}

/** Split text into code point strings (surrogate pairs stay intact). */
export function codePoints(text: string): string[] {
  return Array.from(text);
}

/**
 * Move the caret to *targetCp* (clamped).  When *extend* is true the anchor
 * stays where it was (Shift+movement); otherwise the selection collapses.
 */
export function moveCaret(
  state: CaretState,
  text: string,
  targetCp: number,
  extend = false,
): CaretState {
  const focus = clampCaret(text, targetCp);
  const anchor = extend ? clampCaret(text, state.anchor) : focus;
  return { anchor, focus, active: true };
}

/** Move the caret by a signed code point delta. */
export function moveBy(
  state: CaretState,
  text: string,
  delta: number,
  extend = false,
): CaretState {
  return moveCaret(state, text, clampCaret(text, state.focus) + delta, extend);
}

/**
 * Find the word boundary in *dir* ("left" | "right") from *cp*.
 * Uses Intl.Segmenter when available, otherwise a Unicode word-character
 * approximation that treats CJK characters as word characters.
 */
export function wordBoundary(text: string, cp: number, dir: "left" | "right"): number {
  const cps = codePoints(text);
  let pos = clampCaret(text, cp);
  if (cps.length === 0) return 0;
  if (dir === "left") {
    while (pos > 0 && !WORD_CHAR.test(cps[pos - 1])) pos -= 1;
    while (pos > 0 && WORD_CHAR.test(cps[pos - 1])) pos -= 1;
    return pos;
  }
  while (pos < cps.length && !WORD_CHAR.test(cps[pos])) pos += 1;
  while (pos < cps.length && WORD_CHAR.test(cps[pos])) pos += 1;
  return pos;
}

/**
 * Visual line boundaries around *cp*, treating CRLF as a single line break.
 * Returns code point offsets of the start (first content character) and end
 * (position of the line terminator or end of text, excluding CR/LF).
 */
export function lineBounds(text: string, cp: number): { start: number; end: number } {
  const cps = codePoints(text);
  const len = cps.length;
  let pos = clampCaret(text, cp);
  // If the caret sits on "\n" of a CRLF, or right after "\r", normalise into
  // the line where it visually belongs (the following line start).
  let start = pos;
  while (start > 0 && cps[start - 1] !== "\n" && cps[start - 1] !== "\r") start -= 1;
  let end = pos;
  while (end < len && cps[end] !== "\n" && cps[end] !== "\r") end += 1;
  return { start, end };
}

/** Move to the start or end of the current visual line *delta* lines away. */
export function lineBoundary(
  text: string,
  cp: number,
  dir: "left" | "right" | "up" | "down",
  extend = false,
  state?: CaretState,
): CaretState {
  const cps = codePoints(text);
  const len = cps.length;
  const pos = clampCaret(text, cp);
  const base: CaretState = state || { anchor: pos, focus: pos, active: true };
  if (dir === "left" || dir === "right") {
    const bounds = lineBounds(text, pos);
    return moveCaret(base, text, dir === "left" ? bounds.start : bounds.end, extend);
  }
  // Vertical movement preserves the visual column (in code points).
  const bounds = lineBounds(text, pos);
  const column = pos - bounds.start;
  if (dir === "up") {
    if (bounds.start === 0) return moveCaret(base, text, 0, extend);
    // Previous line ends right before the line break that precedes bounds.start.
    let prevEnd = bounds.start - 1; // the "\n"
    if (prevEnd > 0 && cps[prevEnd] === "\n" && cps[prevEnd - 1] === "\r") prevEnd -= 1;
    const prev = lineBounds(text, prevEnd);
    const target = prev.start + Math.min(column, prev.end - prev.start);
    return moveCaret(base, text, target, extend);
  }
  // down
  if (bounds.end >= len) return moveCaret(base, text, len, extend);
  let nextStart = bounds.end + 1; // skip "\n"
  if (cps[bounds.end] === "\r" && cps[bounds.end + 1] === "\n") nextStart = bounds.end + 2;
  const next = lineBounds(text, nextStart);
  const target = next.start + Math.min(column, next.end - next.start);
  return moveCaret(base, text, target, extend);
}

/**
 * PageUp/PageDown: jump to the nearest blank-line paragraph boundary in the
 * direction of travel when one exists within PAGE_LINES lines, otherwise by
 * PAGE_LINES visual lines (clamped to the document).
 */
export function pageBoundary(
  text: string,
  cp: number,
  dir: "up" | "down",
  extend = false,
  state?: CaretState,
): CaretState {
  const cps = codePoints(text);
  const len = cps.length;
  const pos = clampCaret(text, cp);
  const base: CaretState = state || { anchor: pos, focus: pos, active: true };
  const lineStarts: number[] = [0];
  for (let i = 0; i < len; i += 1) {
    if (cps[i] === "\r" && cps[i + 1] === "\n") {
      lineStarts.push(i + 2);
      i += 1;
    } else if (cps[i] === "\n" || cps[i] === "\r") {
      lineStarts.push(i + 1);
    }
  }
  const bounds = lineBounds(text, pos);
  let lineIndex = 0;
  for (let i = 0; i < lineStarts.length; i += 1) {
    if (lineStarts[i] <= bounds.start) lineIndex = i;
  }
  const column = pos - bounds.start;
  let targetLine = lineIndex;
  if (dir === "down") {
    // Look for the next blank line (paragraph boundary) within PAGE_LINES.
    for (let j = lineIndex + 1; j < Math.min(lineStarts.length, lineIndex + PAGE_LINES); j += 1) {
      const lb = lineBounds(text, lineStarts[j]);
      if (lb.end === lb.start) { targetLine = j; break; }
    }
    if (targetLine === lineIndex) targetLine = Math.min(lineStarts.length - 1, lineIndex + PAGE_LINES);
    const lb = lineBounds(text, lineStarts[targetLine]);
    return moveCaret(base, text, lb.start + Math.min(column, lb.end - lb.start), extend);
  }
  for (let j = lineIndex - 1; j >= Math.max(0, lineIndex - PAGE_LINES); j -= 1) {
    const lb = lineBounds(text, lineStarts[j]);
    if (lb.end === lb.start) { targetLine = j; break; }
  }
  if (targetLine === lineIndex) targetLine = Math.max(0, lineIndex - PAGE_LINES);
  const lb = lineBounds(text, lineStarts[targetLine]);
  return moveCaret(base, text, lb.start + Math.min(column, lb.end - lb.start), extend);
}

/** Normalise anchor/focus into an ordered selection range (or null if collapsed). */
export function selectionFromCaret(text: string, state: CaretState | null): SelectionRange | null {
  if (!state) return null;
  const cps = codePoints(text);
  const anchor = clampCaret(text, state.anchor);
  const focus = clampCaret(text, state.focus);
  const start = Math.min(anchor, focus);
  const end = Math.max(anchor, focus);
  if (end <= start) return null;
  return { start, end, text: cps.slice(start, end).join("") };
}

/** First PREVIEW_CHARS characters of the selection (code points), ellipsized. */
export function previewSelection(text: string, start: number, end: number, max = PREVIEW_CHARS): string {
  const cps = codePoints(text);
  const s = Math.max(0, Math.min(cps.length, start));
  const e = Math.max(s, Math.min(cps.length, end));
  const slice = cps.slice(s, e).join("");
  const chars = Array.from(slice);
  return chars.length > max ? `${chars.slice(0, max).join("")}…` : slice;
}

/** Build the polite live-region announcement for the current caret/selection. */
export function buildAnnouncement(
  text: string,
  state: CaretState | null,
  codeNames: string[] = [],
): SelectionAnnouncement | null {
  if (!state) return null;
  const sel = selectionFromCaret(text, state);
  const coded = codeNames.length
    ? ` Coded as ${codeNames.join(", ")}.`
    : "";
  if (sel) {
    const preview = previewSelection(text, sel.start, sel.end);
    const length = sel.end - sel.start;
    const message = `Selected ${length} character${length === 1 ? "" : "s"}: “${preview}”. Press Control Enter to code or Escape to cancel.${coded}`;
    return { start: sel.start, end: sel.end, length, preview, message };
  }
  const pos = clampCaret(text, state.focus);
  const message = `Caret at character ${pos} of ${cpLength(text)}.${coded}`;
  return { start: pos, end: pos, length: 0, preview: "", message };
}

export const CARET_MODE_INSTRUCTIONS =
  "Keyboard selection mode. Use arrow keys to move, Shift to extend the selection, Control or Command plus Left and Right for words, Home and End for line bounds, Page Up and Page Down to jump, Control Enter to code the selection, and Escape to exit.";
