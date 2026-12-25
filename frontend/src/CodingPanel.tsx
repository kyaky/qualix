import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  ApiError,
  apiV1,
  type CodeRow,
  type CodingPrefs,
  type ReferenceRow,
  type SourceDetail,
  type SourceRow,
} from "./api";
import {
  CARET_MODE_INSTRUCTIONS,
  buildAnnouncement,
  lineBoundary,
  moveBy,
  moveCaret,
  pageBoundary,
  selectionFromCaret,
  wordBoundary,
  type CaretState,
} from "./selection";
import { visibleModalOpen } from "./modalOpen";

interface Props {
  active: boolean;
  busy: boolean;
  openRequest?: { sourceId: string; start: number; end: number; nonce: number } | null;
  refreshing?: boolean;
  refreshToken?: number;
  privacyRevision: number;
  knownPrivacyRevision: number;
  privacyEpoch: number;
  refreshKey: number;
  run: (fn: () => Promise<void>, ok?: string) => Promise<void>;
  onChanged: () => void;
  onPrivacyAdopted?: (revision: number) => void;
  onPrivacyInvalidated?: () => void;
}

const PALETTE = ["#d9e8f5", "#f6dcd0", "#dff0d8", "#f3e3b5", "#e7daf5", "#d6eef0", "#f5d9e6", "#e2e0d4"];

function paletteFor(codeId: string): string {
  let h = 0;
  for (const ch of codeId) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return PALETTE[h % PALETTE.length];
}

function codeColor(row: { code_id: string; color_argb?: number | null }): string {
  const argb = row.color_argb;
  if (typeof argb === "number" && Number.isFinite(argb)) {
    const rgb = (argb & 0xffffff).toString(16).padStart(6, "0");
    return `#${rgb}88`;
  }
  return paletteFor(row.code_id);
}

function cpToU16(text: string, cp: number): number {
  if (cp <= 0) return 0;
  let u16 = 0;
  let n = 0;
  for (const ch of text) {
    if (n >= cp) break;
    u16 += ch.length;
    n += 1;
  }
  return u16;
}

function u16ToCp(text: string, u16: number): number {
  if (u16 <= 0) return 0;
  return Array.from(text.slice(0, u16)).length;
}

function cpLength(text: string): number {
  return Array.from(text).length;
}

function sliceCp(text: string, start: number, end: number): string {
  return Array.from(text).slice(start, end).join("");
}

function selectionOffsets(
  container: HTMLElement | null,
): { start: number; end: number; anchor: number; focus: number } | null {
  const sel = window.getSelection();
  if (!container || !sel || sel.isCollapsed || !sel.rangeCount) return null;
  const anchorNode = sel.anchorNode;
  const focusNode = sel.focusNode;
  if (!anchorNode || !focusNode) return null;
  const isInside = (node: Node | null): boolean =>
    Boolean(node && container.contains(node));
  const anchorInside = isInside(anchorNode);
  const focusInside = isInside(focusNode);
  // Both endpoints outside the reader: no intersection with it.
  if (!anchorInside && !focusInside) return null;
  const totalLen = (container.textContent || "").length;
  const posOf = (node: Node, offset: number): number => {
    if (!isInside(node)) {
      const rel = container.compareDocumentPosition(node);
      return (rel & Node.DOCUMENT_POSITION_FOLLOWING) ? totalLen : 0;
    }
    try {
      const r = document.createRange();
      r.setStart(container, 0);
      r.setEnd(node, offset);
      return r.toString().length;
    } catch {
      return 0;
    }
  };
  const anchor = posOf(anchorNode, sel.anchorOffset);
  const focus = posOf(focusNode, sel.focusOffset);
  const start = Math.min(anchor, focus);
  const end = Math.max(anchor, focus);
  if (end <= start) return null;
  return { start, end, anchor, focus };
}

function renderHighlighted(
  text: string,
  refs: ReferenceRow[],
  colors: Map<string, string>,
  kbd?: { anchor: number; focus: number } | null,
): ReactNode[] {
  if (!text) return [<span key="0">(No text in this source yet.)</span>];
  // Build the code-point -> UTF-16 boundary map once (fast path for BMP-only
  // text where indexes are identical).  Avoids Array.from() per offset.
  const hasAstral = /[\uD800-\uDFFF]/.test(text);
  const bmap: number[] | null = hasAstral ? [0] : null;
  if (bmap) {
    let u16 = 0;
    for (const ch of text) {
      u16 += ch.length;
      bmap.push(u16);
    }
  }
  const totalCp = bmap ? bmap.length - 1 : text.length;
  const toU16 = (cp: number): number => {
    const c = Math.max(0, Math.min(totalCp, cp));
    return bmap ? bmap[c] : c;
  };
  const spans = refs
    .filter((r) => {
      if (r.ref_type && r.ref_type !== "coding") return false;
      if (r.region_id && r.region_kind !== "cell") return false;
      const start = r.start_x + (r.region_kind === "cell" ? (r.region_start_x ?? 0) : 0);
      return start >= 0 && r.length_x > 0 && start + r.length_x <= totalCp;
    })
    .map((r) => {
      const start = r.start_x + (r.region_kind === "cell" ? (r.region_start_x ?? 0) : 0);
      return {
        ...r,
        u16Start: toU16(start),
        u16End: toU16(start + r.length_x),
      };
    })
    .sort((a, b) => a.u16Start - b.u16Start || a.u16End - b.u16End);
  // Keep compatibility with refs whose coordinates are already UTF-16 code
  // units (legacy behaviour only when text has no astral chars: identical).
  const kbdStart = kbd ? toU16(Math.min(kbd.anchor, kbd.focus)) : -1;
  const kbdEnd = kbd ? toU16(Math.max(kbd.anchor, kbd.focus)) : -1;
  const caretU16 = kbd ? toU16(kbd.focus) : -1;
  const points = new Set<number>([0, text.length]);
  for (const r of spans) {
    points.add(Math.max(0, Math.min(text.length, r.u16Start)));
    points.add(Math.max(0, Math.min(text.length, r.u16End)));
  }
  if (kbd) {
    points.add(Math.max(0, Math.min(text.length, kbdStart)));
    points.add(Math.max(0, Math.min(text.length, kbdEnd)));
    points.add(Math.max(0, Math.min(text.length, caretU16)));
  }
  const pts = Array.from(points).sort((a, b) => a - b);
  const nodes: ReactNode[] = [];
  let addIdx = 0;
  let active: typeof spans = [];
  for (let i = 0; i < pts.length - 1; i++) {
    const a = pts[i];
    const b = pts[i + 1];
    if (a === b) continue;
    active = active.filter((r) => r.u16End > a);
    while (addIdx < spans.length && spans[addIdx].u16Start <= a) {
      active.push(spans[addIdx]);
      addIdx += 1;
    }
    const seg = text.slice(a, b);
    const kbdSelected = kbd !== null && kbd !== undefined
      && kbdEnd > kbdStart && kbdStart <= a && kbdEnd >= b;
    const extra = kbdSelected ? " kbd-selection" : "";
    if (kbd && caretU16 === a) {
      nodes.push(<span key={`kbd-caret-${i}`} className="kbd-caret" aria-hidden="true" />);
    }
    if (active.length) {
      const first = active[0];
      // Title previews are sliced in UTF-16 directly; no code-point array
      // conversion is needed because quotes are display-only.
      const title = active
        .map((r) => `[${r.code_path || r.code_name}] ${text.slice(r.u16Start, r.u16End).slice(0, 120)}`)
        .join("\n");
      nodes.push(
        <mark
          key={i}
          className={`ref-mark${extra}`}
          title={title}
          style={{ background: colors.get(first.code_id) || paletteFor(first.code_id) }}
        >
          {seg}
        </mark>,
      );
    } else {
      nodes.push(<span key={i} className={extra.trim() || undefined}>{seg}</span>);
    }
  }
  if (kbd && caretU16 >= text.length) {
    nodes.push(<span key="kbd-caret-end" className="kbd-caret" aria-hidden="true" />);
  }
  return nodes;
}

function errorText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

export default function CodingPanel({
  active, busy, openRequest = null, refreshing = false, refreshToken = 0,
  privacyRevision, knownPrivacyRevision, privacyEpoch,
  refreshKey, run, onChanged, onPrivacyAdopted, onPrivacyInvalidated,
}: Props) {
  const [sources, setSources] = useState<SourceRow[]>([]);
  const [codes, setCodes] = useState<CodeRow[]>([]);
  const [prefs, setPrefs] = useState<CodingPrefs | null>(null);
  const [workspaceLoading, setWorkspaceLoading] = useState(false);
  const [workspaceError, setWorkspaceError] = useState<string | null>(null);
  const [sourceQuery, setSourceQuery] = useState("");
  const [activeId, setActiveId] = useState<string | null>(null);
  const [detail, setDetail] = useState<SourceDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [selection, setSelection] = useState<{ start: number; end: number; text: string } | null>(null);
  const [selectionStamp, setSelectionStamp] = useState<string | null>(null);
  const pendingOpenRef = useRef<{
    sourceId: string; start: number; end: number; nonce: number;
  } | null>(null);
  const appliedOpenNonceRef = useRef<number | null>(null);
  const readerTextRef = useRef<{ id: string; text: string } | null>(null);
  const [caretMode, setCaretMode] = useState(false);
  const [caret, setCaret] = useState<CaretState | null>(null);
  const [liveMessage, setLiveMessage] = useState("");
  const liveTimerRef = useRef<number | null>(null);
  const pendingLiveRef = useRef("");
  const mouseSelectionRef = useRef<{ anchor: number; focus: number } | null>(null);
  const nativeSelectionRef = useRef(false);
  const detailPendingRef = useRef(0);
  const detailStaleRef = useRef(false);
  const codeBarRef = useRef<HTMLDivElement | null>(null);
  const [checkedCodes, setCheckedCodes] = useState<string[]>([]);
  const [codeFilter, setCodeFilter] = useState("");
  const [newCodeName, setNewCodeName] = useState("");
  const [newCodeParent, setNewCodeParent] = useState("");
  const [editRefId, setEditRefId] = useState<string | null>(null);
  const [editStart, setEditStart] = useState("");
  const [editLength, setEditLength] = useState("");
  const [recodeChoice, setRecodeChoice] = useState<Record<string, string>>({});
  const [reloadTick, setReloadTick] = useState(0);

  const effectivePrivacyRef = useRef(Math.max(privacyRevision, knownPrivacyRevision));
  const onPrivacyAdoptedRef = useRef(onPrivacyAdopted);
  onPrivacyAdoptedRef.current = onPrivacyAdopted;
  const onPrivacyInvalidatedRef = useRef(onPrivacyInvalidated);
  onPrivacyInvalidatedRef.current = onPrivacyInvalidated;
  const generationRef = useRef(0);
  const prevKnownRef = useRef(knownPrivacyRevision);
  const prevEpochRef = useRef(privacyEpoch);
  const mountedRef = useRef(true);
  const wsSeqRef = useRef(0);
  const detailSeqRef = useRef(0);
  const sourceRef = useRef<HTMLPreElement | null>(null);

  const clearAnnouncements = useCallback(() => {
    if (liveTimerRef.current) {
      window.clearTimeout(liveTimerRef.current);
      liveTimerRef.current = null;
    }
    pendingLiveRef.current = "";
    setLiveMessage("");
  }, []);
  const announce = useCallback((message: string, immediate = false) => {
    if (immediate) {
      if (liveTimerRef.current) window.clearTimeout(liveTimerRef.current);
      liveTimerRef.current = null;
      setLiveMessage(message);
      return;
    }
    pendingLiveRef.current = message;
    if (liveTimerRef.current) return;
    liveTimerRef.current = window.setTimeout(() => {
      liveTimerRef.current = null;
      setLiveMessage(pendingLiveRef.current);
    }, 300);
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      wsSeqRef.current += 1;
      detailSeqRef.current += 1;
      if (liveTimerRef.current) window.clearTimeout(liveTimerRef.current);
    };
  }, []);

  const clearSensitive = useCallback(() => {
    setSelection(null);
    setSelectionStamp(null);
    setCaretMode(false);
    setCaret(null);
    mouseSelectionRef.current = null;
    nativeSelectionRef.current = false;
    clearAnnouncements();
    setEditRefId(null);
    setRecodeChoice({});
    setNewCodeName("");
    setNewCodeParent("");
    setSourceQuery("");
    setCodeFilter("");
    window.getSelection()?.removeAllRanges();
  }, [clearAnnouncements]);

  const resetSensitiveState = useCallback(() => {
    detailStaleRef.current = false;
    setSources([]);
    setCodes([]);
    setPrefs(null);
    setDetail(null);
    setDetailError(null);
    setWorkspaceError(null);
    setActiveId(null);
    setCheckedCodes([]);
    pendingOpenRef.current = null;
    appliedOpenNonceRef.current = null;
    clearSensitive();
  }, [clearSensitive]);

  const stillCurrent = (startRev: number, startGen: number) =>
    mountedRef.current
    && effectivePrivacyRef.current === startRev
    && generationRef.current === startGen;

  const adopt = (rev: number) => {
    effectivePrivacyRef.current = rev;
    onPrivacyAdoptedRef.current?.(rev);
  };

  const handlePrivacyConflict = (
    e: unknown, startRev: number, startGen: number,
  ) => {
    if (e instanceof ApiError && (e.status === 409 || e.status === 404)
        && stillCurrent(startRev, startGen)) {
      resetSensitiveState();
      setReloadTick((v) => v + 1);
      onPrivacyInvalidatedRef.current?.();
      onChanged();
    }
  };

  const loadWorkspace = useCallback(async () => {
    const seq = ++wsSeqRef.current;
    const startRev = effectivePrivacyRef.current;
    const startGen = generationRef.current;
    setWorkspaceLoading(true);
    setWorkspaceError(null);
    const observe = (rev: unknown): "ok" | "stale" | "higher" | "missing" => {
      if (typeof rev !== "number") return "missing";
      if (rev > effectivePrivacyRef.current) {
        adopt(rev);
        generationRef.current += 1;
        detailSeqRef.current += 1;
        resetSensitiveState();
        setReloadTick((v) => v + 1);
        return "higher";
      }
      return rev < effectivePrivacyRef.current ? "stale" : "ok";
    };
    try {
      // Inspect each response's privacy revision as soon as it resolves so a
      // delayed sibling request cannot keep withdrawn data on screen.
      const wrapped = await Promise.all([
        apiV1.sources().then((res) => [res, observe(res.privacy_revision)] as const),
        apiV1.codesSummary().then((res) => [res, observe(res.privacy_revision)] as const),
        apiV1.codingPrefs().then((res) => [res, observe(res.privacy_revision)] as const),
      ]);
      if (!mountedRef.current) return;
      const statuses = wrapped.map((entry) => entry[1]);
      if (statuses.includes("higher")) return;
      if (seq !== wsSeqRef.current) return;
      if (statuses.includes("missing")) {
        setSources([]);
        setCodes([]);
        setPrefs(null);
        setWorkspaceError("Could not confirm the privacy state. Reload the workspace.");
        return;
      }
      if (statuses.includes("stale")) {
        setReloadTick((v) => v + 1);
        return;
      }
      if (!stillCurrent(startRev, startGen)) return;
      const [srcEntry, codeEntry, prefsEntry] = wrapped;
      setSources(srcEntry[0].sources);
      setCodes(codeEntry[0].codes);
      setPrefs(prefsEntry[0]);
    } catch (e) {
      if (mountedRef.current && seq === wsSeqRef.current
          && effectivePrivacyRef.current === startRev
          && generationRef.current === startGen) {
        setSources([]);
        setCodes([]);
        setPrefs(null);
        setWorkspaceError(errorText(e));
      }
    } finally {
      if (mountedRef.current && seq === wsSeqRef.current) setWorkspaceLoading(false);
    }
  }, [resetSensitiveState]);

  useEffect(() => {
    void loadWorkspace();
  }, [loadWorkspace, refreshKey, reloadTick]);

  // Returning to Coding must refresh the code list: renames/moves made in
  // the Codebook workspace would otherwise leave obsolete labels shortcuttable.
  useEffect(() => {
    if (active) void loadWorkspace();
  }, [active, loadWorkspace]);

  useEffect(() => {
    const epochChanged = prevEpochRef.current !== privacyEpoch;
    const knownChanged = prevKnownRef.current !== knownPrivacyRevision;
    prevEpochRef.current = privacyEpoch;
    prevKnownRef.current = knownPrivacyRevision;
    if (epochChanged || (knownChanged && knownPrivacyRevision > effectivePrivacyRef.current)) {
      if (knownPrivacyRevision > effectivePrivacyRef.current) {
        effectivePrivacyRef.current = knownPrivacyRevision;
      }
      generationRef.current += 1;
      wsSeqRef.current += 1;
      detailSeqRef.current += 1;
      resetSensitiveState();
      setReloadTick((v) => v + 1);
    }
  }, [privacyRevision, knownPrivacyRevision, privacyEpoch, resetSensitiveState]);

  const loadDetail = useCallback(async (sourceId: string) => {
    const seq = ++detailSeqRef.current;
    const startRev = effectivePrivacyRef.current;
    const startGen = generationRef.current;
    detailPendingRef.current += 1;
    setDetailLoading(true);
    setDetailError(null);
    try {
      const res = await apiV1.source(sourceId);
      if (!mountedRef.current) return;
      const rev = res.privacy_revision;
      if (typeof rev !== "number") {
        if (seq === detailSeqRef.current
            && effectivePrivacyRef.current === startRev
            && generationRef.current === startGen) {
          setDetail(null);
          setDetailError("Could not confirm the privacy state for this source.");
        }
        return;
      }
      if (rev > effectivePrivacyRef.current) {
        adopt(rev);
        generationRef.current += 1;
        detailSeqRef.current += 1;
        resetSensitiveState();
        setReloadTick((v) => v + 1);
        return;
      }
      if (seq !== detailSeqRef.current || rev < effectivePrivacyRef.current) return;
      if (generationRef.current !== startGen) return;
      detailStaleRef.current = false;
      setDetail(res);
      const pendingOpen = pendingOpenRef.current;
      if (pendingOpen && pendingOpen.sourceId === res.source.item_id) {
        const fullText = res.source.plain_text || "";
        const total = cpLength(fullText);
        const s = Math.max(0, Math.min(total, pendingOpen.start));
        const e = Math.max(s, Math.min(total, pendingOpen.end));
        if (e > s) {
          setSelection({ start: s, end: e, text: sliceCp(fullText, s, e) });
          setSelectionStamp(new Date().toISOString());
        }
        pendingOpenRef.current = null;
      } else if (pendingOpen && pendingOpen.sourceId !== res.source.item_id) {
        pendingOpenRef.current = null;
      }
      // A refresh may move/resize a reference while its Resize editor is
      // open; keep the draft aligned with the authoritative offsets so Save
      // never submits stale pre-refresh numbers.
      setEditRefId((cur) => {
        if (!cur) return cur;
        const fresh = (res.references || []).find((ref) => ref.id === cur);
        if (!fresh) return null;
        setEditStart(String(fresh.start_x));
        setEditLength(String(fresh.length_x));
        return cur;
      });
    } catch (e) {
      if (pendingOpenRef.current && pendingOpenRef.current.sourceId === sourceId) {
        pendingOpenRef.current = null;
      }
      if (e instanceof ApiError && (e.status === 404 || e.status === 409)) {
        handlePrivacyConflict(e, startRev, startGen);
        return;
      }
      if (mountedRef.current && seq === detailSeqRef.current
          && effectivePrivacyRef.current === startRev
          && generationRef.current === startGen) {
        detailStaleRef.current = true;
        setDetail(null);
        setDetailError(errorText(e));
      }
    } finally {
      detailPendingRef.current = Math.max(0, detailPendingRef.current - 1);
      if (mountedRef.current && seq === detailSeqRef.current) setDetailLoading(false);
    }
  }, [resetSensitiveState]);

  useEffect(() => {
    if (!activeId) {
      detailSeqRef.current += 1;
      detailStaleRef.current = false;
      setDetail(null);
      setDetailError(null);
      setDetailLoading(false);
      return;
    }
    void loadDetail(activeId);
  }, [activeId, loadDetail, refreshKey, reloadTick, refreshToken]);

  useEffect(() => {
    if (!activeId || workspaceLoading) return;
    if (sources.length > 0 && !sources.some((s) => s.item_id === activeId)) {
      setActiveId(null);
      setDetail(null);
      clearSensitive();
    }
  }, [sources, activeId, workspaceLoading, clearSensitive]);

  const text = detail?.source.plain_text || "";

  const activeSourceId = detail?.source.item_id || null;

  const onSelectText = useCallback(() => {
    const full = detail?.source.plain_text || "";
    if (!full) return;
    // Collapsed/outside native selections (clicking an input or button) must
    // not wipe the application selection.
    const offs = selectionOffsets(sourceRef.current);
    if (!offs) return;
    const start = u16ToCp(full, offs.start);
    const end = u16ToCp(full, offs.end);
    const selText = sliceCp(full, start, end);
    if (end <= start || !selText) return;
    const anchor = u16ToCp(full, offs.anchor);
    const focus = u16ToCp(full, offs.focus);
    clearAnnouncements();
    nativeSelectionRef.current = true;
    mouseSelectionRef.current = { anchor, focus };
    setSelection({ start, end, text: selText });
    setSelectionStamp(new Date().toISOString());
    if (caretMode) setCaret({ anchor, focus, active: true });
  }, [detail, clearAnnouncements, caretMode]);

  const clearSelection = useCallback(() => {
    window.getSelection()?.removeAllRanges();
    clearAnnouncements();
    nativeSelectionRef.current = false;
    setSelection(null);
    setSelectionStamp(null);
    setCaretMode(false);
    setCaret(null);
    mouseSelectionRef.current = null;
  }, [clearAnnouncements]);

  // A detail refresh whose plain text changed invalidates any old selection
  // offsets: drop the selection instead of coding a different span.
  useEffect(() => {
    const id = detail?.source.item_id || "";
    const plain = detail?.source.plain_text || "";
    const prev = readerTextRef.current;
    readerTextRef.current = { id, text: plain };
    if (prev && prev.id === id && prev.text !== plain) clearSelection();
  }, [detail, clearSelection]);

  const requireFreshDetail = () => {
    if (detailPendingRef.current > 0 || refreshing) {
      throw new Error("The source is still refreshing — wait for it to finish before coding.");
    }
    if (detailStaleRef.current) {
      throw new Error("The source could not be refreshed — reload it before coding.");
    }
  };

  const requireFreshSelection = () => {
    const full = detail?.source.plain_text || "";
    if (!selection) return null;
    requireFreshDetail();
    if (selection.end > cpLength(full)
        || sliceCp(full, selection.start, selection.end) !== selection.text) {
      clearSelection();
      throw new Error("The source text changed — highlight the passage again.");
    }
    return selection;
  };

  const activeCodeNamesAt = (cp: number): string[] => {
    if (!detail) return [];
    const names: string[] = [];
    for (const r of detail.references) {
      if (r.ref_type && r.ref_type !== "coding") continue;
      if (r.region_id && r.region_kind !== "cell") continue;
      const start = r.start_x + (r.region_kind === "cell" ? (r.region_start_x ?? 0) : 0);
      if (start <= cp && cp < start + r.length_x) {
        names.push(r.code_path || r.code_name || "code");
      }
    }
    return Array.from(new Set(names));
  };

  const applyCaretState = (next: CaretState) => {
    const full = detail?.source.plain_text || "";
    mouseSelectionRef.current = { anchor: next.anchor, focus: next.focus };
    nativeSelectionRef.current = false;
    setCaret(next);
    const sel = selectionFromCaret(full, next);
    if (sel) {
      setSelection({ start: sel.start, end: sel.end, text: sel.text });
      setSelectionStamp(new Date().toISOString());
    } else {
      setSelection(null);
      setSelectionStamp(null);
    }
    const info = buildAnnouncement(full, next, activeCodeNamesAt(next.focus));
    if (info) announce(info.message);
  };

  const enterCaretMode = () => {
    const full = detail?.source.plain_text || "";
    if (!full) {
      announce("This source has no text to select.", true);
      return;
    }
    let anchor = selection ? selection.start : 0;
    let focus = selection ? selection.end : anchor;
    const dir = mouseSelectionRef.current;
    if (selection && dir
        && Math.min(dir.anchor, dir.focus) === selection.start
        && Math.max(dir.anchor, dir.focus) === selection.end) {
      anchor = dir.anchor;
      focus = dir.focus;
    }
    const next: CaretState = { anchor, focus, active: true };
    window.getSelection()?.removeAllRanges();
    nativeSelectionRef.current = false;
    setCaretMode(true);
    setCaret(next);
    announce(CARET_MODE_INSTRUCTIONS, true);
  };

  // Keep the keyboard caret visible inside long transcripts and clear of the
  // sticky coding bar.
  useEffect(() => {
    if (!caretMode || !caret) return;
    const id = window.requestAnimationFrame(() => {
      const caretEl = sourceRef.current?.querySelector<HTMLElement>(".kbd-caret");
      if (!caretEl || typeof caretEl.scrollIntoView !== "function") return;
      const bar = codeBarRef.current;
      const top = bar ? Math.ceil(bar.getBoundingClientRect().height + 12) : 44;
      caretEl.style.scrollMarginTop = `${top}px`;
      caretEl.style.scrollMarginBottom = "28px";
      caretEl.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "auto" });
    });
    return () => window.cancelAnimationFrame(id);
  }, [caretMode, caret]);

  useEffect(() => {
    if (!activeId) return;
    const handler = (event: MouseEvent | TouchEvent) => {
      const node = event.target as Node | null;
      const container = sourceRef.current;
      if (!container) return;
      const inside = Boolean(node && container.contains(node));
      const sel = window.getSelection();
      const hasReaderSelection = Boolean(
        sel && !sel.isCollapsed && sel.rangeCount && selectionOffsets(container));
      if (!inside) {
        // Releasing a drag over the gutter, coding bar or inspector still
        // syncs a selection that intersects the reader (cross-boundary ranges
        // are clamped to the reader edges).  A non-collapsed selection wholly
        // outside the reader replaces the old passage: clear it rather than
        // submitting a stale selection.
        if (hasReaderSelection) {
          onSelectText();
        } else if (sel && !sel.isCollapsed && sel.rangeCount) {
          clearAnnouncements();
          nativeSelectionRef.current = false;
          if (selection || caretMode) {
            setSelection(null);
            setSelectionStamp(null);
            setCaretMode(false);
            setCaret(null);
            mouseSelectionRef.current = null;
          }
        }
        return;
      }
      if (node instanceof Element && node.closest(
          "button, input, textarea, select, a, [role='button'], [role='dialog']")) {
        return;
      }
      if (!sel || sel.isCollapsed || !sel.rangeCount) {
        // Intentional collapse inside the reader clears the stale passage;
        // outside clicks/inputs never reach here and keep the selection.
        clearAnnouncements();
        nativeSelectionRef.current = false;
        if (selection || caretMode) {
          setSelection(null);
          setSelectionStamp(null);
          setCaretMode(false);
          setCaret(null);
          mouseSelectionRef.current = null;
        }
        return;
      }
      onSelectText();
    };
    document.addEventListener("mouseup", handler);
    document.addEventListener("touchend", handler);
    document.addEventListener("touchcancel", handler);
    return () => {
      document.removeEventListener("mouseup", handler);
      document.removeEventListener("touchend", handler);
      document.removeEventListener("touchcancel", handler);
    };
  }, [activeId, onSelectText, selection, caretMode, clearAnnouncements]);

  const codableCodes = useMemo(
    () => codes.filter((c) => c.code_role !== "category"),
    [codes],
  );
  const filteredCodes = useMemo(() => {
    const q = codeFilter.trim().toLowerCase();
    if (!q) return codableCodes;
    return codableCodes.filter((c) =>
      `${c.hierarchical_name || c.name} ${c.nickname || ""}`.toLowerCase().includes(q));
  }, [codableCodes, codeFilter]);

  const colors = useMemo(() => {
    const map = new Map<string, string>();
    for (const c of codes) map.set(c.code_id, codeColor(c));
    return map;
  }, [codes]);

  const readerNodes = useMemo(
    () => renderHighlighted(text, detail?.references || [], colors,
      caretMode ? caret : null),
    [text, detail?.references, colors, caretMode, caret],
  );

  const shortcutByCode = useMemo(() => {
    const map = new Map<string, string>();
    if (prefs) {
      for (const slot of Object.keys(prefs.shortcuts)) {
        const entry = prefs.shortcuts[slot];
        if (entry) map.set(entry.code_id, slot);
      }
    }
    return map;
  }, [prefs]);

  const favoriteSet = useMemo(
    () => new Set((prefs?.favorites || []).map((f) => f.code_id)),
    [prefs],
  );

  const assignSelection = (overrideCodes?: string[]) => {
    const chosen = overrideCodes ?? checkedCodes;
    void run(async () => {
      if (!detail || !activeSourceId) throw new Error("Open a source first.");
      requireFreshSelection();
      if (!selection) throw new Error("Highlight some text in the document first.");
      if (chosen.length === 0) throw new Error("Select at least one code to apply.");
      const startRev = effectivePrivacyRef.current;
      const startGen = generationRef.current;
      const body = {
        code_ids: chosen,
        source_id: activeSourceId,
        start_x: selection.start,
        length_x: selection.end - selection.start,
        expected_privacy_revision: startRev,
        selected_text: selection.text,
        ...(selectionStamp ? { draft_started_at: selectionStamp } : {}),
      };
      try {
        await apiV1.batchCreateReferences(body);
      } catch (e) {
        handlePrivacyConflict(e, startRev, startGen);
        throw e;
      }
      if (!stillCurrent(startRev, startGen)) return;
      try {
        await apiV1.recordRecentCodes(chosen);
      } catch {
        // Recent-code bookkeeping is optional; coding already succeeded.
      }
      if (!stillCurrent(startRev, startGen)) return;
      clearSelection();
      setReloadTick((v) => v + 1);
      onChanged();
    }, chosen.length === 1 ? "Passage coded." : `Passage coded with ${chosen.length} codes.`);
  };

  const codeWholeSource = () => {
    void run(async () => {
      if (!detail || !activeSourceId) throw new Error("Open a source first.");
      // Never code a stale/partial snapshot length: wait for any pending
      // detail refresh and refuse after a failed refresh.
      requireFreshDetail();
      if (checkedCodes.length === 0) throw new Error("Select at least one code to apply.");
      const total = Array.from(detail.source.plain_text || "").length;
      if (total === 0) throw new Error("This source has no text to code.");
      const startRev = effectivePrivacyRef.current;
      const startGen = generationRef.current;
      try {
        await apiV1.batchCreateReferences({
          code_ids: checkedCodes,
          source_id: activeSourceId,
          start_x: 0,
          length_x: total,
          expected_privacy_revision: startRev,
          selected_text: detail.source.plain_text || "",
          whole_source: true,
        });
      } catch (e) {
        handlePrivacyConflict(e, startRev, startGen);
        throw e;
      }
      if (!stillCurrent(startRev, startGen)) return;
      try {
        await apiV1.recordRecentCodes(checkedCodes);
      } catch {
        // optional preference update
      }
      if (!stillCurrent(startRev, startGen)) return;
      clearSelection();
      setReloadTick((v) => v + 1);
      onChanged();
    }, "Whole source coded.");
  };

  const createInVivo = () => {
    void run(async () => {
      if (!detail || !activeSourceId) throw new Error("Open a source first.");
      requireFreshSelection();
      if (!selection) throw new Error("Highlight the passage to name a new code first.");
      const name = newCodeName.trim();
      if (!name) throw new Error("Enter a name for the new code.");
      const startRev = effectivePrivacyRef.current;
      const startGen = generationRef.current;
      let created: Awaited<ReturnType<typeof apiV1.createInVivoCode>>;
      try {
        created = await apiV1.createInVivoCode({
          name,
          source_id: activeSourceId,
          start_x: selection.start,
          length_x: selection.end - selection.start,
          parent_id: newCodeParent || null,
          code_ids: checkedCodes,
          expected_privacy_revision: startRev,
          selected_text: selection.text,
          ...(selectionStamp ? { draft_started_at: selectionStamp } : {}),
        });
      } catch (e) {
        handlePrivacyConflict(e, startRev, startGen);
        throw e;
      }
      if (!stillCurrent(startRev, startGen)) return;
      const newId = created.code.id;
      const allCodes = Array.from(new Set([newId, ...checkedCodes]));
      try {
        await apiV1.recordRecentCodes(allCodes);
      } catch {
        // optional preference update
      }
      if (!stillCurrent(startRev, startGen)) return;
      setCheckedCodes((prev) => (prev.includes(newId) ? prev : [...prev, newId]));
      setNewCodeName("");
      clearSelection();
      setReloadTick((v) => v + 1);
      onChanged();
    }, "Code created and passage coded.");
  };

  // Ctrl/Cmd+Enter from the reader: apply checked codes when present,
  // otherwise use the in-vivo flow with the typed new-code name.
  const submitFromReader = () => {
    if (checkedCodes.length > 0) {
      assignSelection();
    } else if (newCodeName.trim()) {
      createInVivo();
    }
  };

  const toggleFavorite = (codeId: string, favorite: boolean) => {
    void run(async () => {
      const startRev = effectivePrivacyRef.current;
      const startGen = generationRef.current;
      await apiV1.toggleCodeFavorite(codeId, { favorite });
      if (!stillCurrent(startRev, startGen)) return;
      setReloadTick((v) => v + 1);
    }, favorite ? "Added to favourites." : "Removed from favourites.");
  };

  const setShortcutFor = (codeId: string, value: string) => {
    void run(async () => {
      const startRev = effectivePrivacyRef.current;
      const startGen = generationRef.current;
      if (!value) {
        const currentSlot = shortcutByCode.get(codeId);
        if (currentSlot) await apiV1.setCodeShortcut(Number(currentSlot), null);
      } else {
        await apiV1.setCodeShortcut(Number(value), codeId);
      }
      if (!stillCurrent(startRev, startGen)) return;
      setReloadTick((v) => v + 1);
    }, "Shortcut updated.");
  };

  const openSource = (id: string) => {
    if (id === activeId) return;
    setActiveId(id);
    setDetail(null);
    setDetailError(null);
    setEditRefId(null);
    setRecodeChoice({});
    clearSelection();
  };

  useEffect(() => {
    if (!active || !openRequest) return;
    // Consume each request nonce exactly once (returning to the Coding tab
    // must not replay an earlier deep link).
    if (appliedOpenNonceRef.current === openRequest.nonce) return;
    appliedOpenNonceRef.current = openRequest.nonce;
    pendingOpenRef.current = {
      sourceId: openRequest.sourceId, start: openRequest.start,
      end: openRequest.end, nonce: openRequest.nonce,
    };
    if (activeId !== openRequest.sourceId) {
      openSource(openRequest.sourceId);
      return;
    }
    if (detail && detail.source.item_id === openRequest.sourceId) {
      const fullText = detail.source.plain_text || "";
      const total = cpLength(fullText);
      const s = Math.max(0, Math.min(total, openRequest.start));
      const e = Math.max(s, Math.min(total, openRequest.end));
      if (e > s) {
        setSelection({ start: s, end: e, text: sliceCp(fullText, s, e) });
        setSelectionStamp(new Date().toISOString());
      }
      pendingOpenRef.current = null;
    }
    // Only react to a new open request (nonce) while the panel is active.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [openRequest?.nonce, active]);

  const uncodeReference = (ref: ReferenceRow) => {
    void run(async () => {
      const startRev = effectivePrivacyRef.current;
      const startGen = generationRef.current;
      let deleted = false;
      try {
        const res = await apiV1.deleteReference(
          ref.id, ref.code_id, ref.start_x, ref.length_x);
        deleted = res.deleted;
      } catch (e) {
        handlePrivacyConflict(e, startRev, startGen);
        throw e;
      }
      if (!stillCurrent(startRev, startGen)) return;
      if (!deleted) {
        resetSensitiveState();
        onPrivacyInvalidatedRef.current?.();
        throw new Error("Reference no longer exists; reloaded.");
      }
      setEditRefId((cur) => (cur === ref.id ? null : cur));
      setReloadTick((v) => v + 1);
      onChanged();
    }, "Reference removed.");
  };

  const recodeReference = (ref: ReferenceRow) => {
    void run(async () => {
      const target = recodeChoice[ref.id];
      if (!target) throw new Error("Choose a code to recode this reference.");
      if (target === ref.code_id) throw new Error("This reference already uses that code.");
      const startRev = effectivePrivacyRef.current;
      const startGen = generationRef.current;
      try {
        await apiV1.updateReference(ref.id, {
          code_id: target, expected_code_id: ref.code_id,
          expected_start_x: ref.start_x, expected_length_x: ref.length_x,
        });
      } catch (e) {
        handlePrivacyConflict(e, startRev, startGen);
        throw e;
      }
      if (!stillCurrent(startRev, startGen)) return;
      try {
        await apiV1.recordRecentCodes([target]);
      } catch {
        // optional preference update
      }
      if (!stillCurrent(startRev, startGen)) return;
      setReloadTick((v) => v + 1);
      onChanged();
    }, "Reference recoded.");
  };

  const startResize = (ref: ReferenceRow) => {
    setEditRefId(ref.id);
    setEditStart(String(ref.start_x));
    setEditLength(String(ref.length_x));
  };

  const saveResize = (ref: ReferenceRow) => {
    void run(async () => {
      if (!/^\d+$/.test(editStart.trim()) || !/^\d+$/.test(editLength.trim())) {
        throw new Error("Start and length must be non-negative whole numbers.");
      }
      const startX = Number(editStart.trim());
      const lengthX = Number(editLength.trim());
      if (lengthX <= 0) throw new Error("Length must be at least 1.");
      const startRev = effectivePrivacyRef.current;
      const startGen = generationRef.current;
      try {
        await apiV1.updateReference(ref.id, {
          start_x: startX, length_x: lengthX,
          expected_code_id: ref.code_id,
          expected_start_x: ref.start_x,
          expected_length_x: ref.length_x,
          selected_text: ref.coded_text,
        });
      } catch (e) {
        handlePrivacyConflict(e, startRev, startGen);
        throw e;
      }
      if (!stillCurrent(startRev, startGen)) return;
      setEditRefId(null);
      setReloadTick((v) => v + 1);
      onChanged();
    }, "Reference span updated.");
  };

  useEffect(() => {
    if (!active) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229) return;
      const target = e.target as HTMLElement | null;
      if (target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA"
          || target.tagName === "SELECT" || target.isContentEditable)) return;
      // Never code behind an open dialog/modal (Export, confirmations, etc.);
      // dialogs inside hidden persistent panels do not count.
      if (visibleModalOpen(document)) {
        return;
      }
      if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
        if (selection && checkedCodes.length > 0) {
          e.preventDefault();
          assignSelection();
        }
        return;
      }
      if (e.altKey && /^[1-9]$/.test(e.key)) {
        const bound = prefs?.shortcuts?.[e.key];
        if (bound && selection) {
          e.preventDefault();
          assignSelection([bound.code_id]);
        }
      }
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [active, selection, checkedCodes, prefs, busy, activeId, detail,
      refreshing]);

  const filteredSources = useMemo(() => {
    const q = sourceQuery.trim().toLowerCase();
    return sources.filter((s) => !q || s.name.toLowerCase().includes(q));
  }, [sources, sourceQuery]);

  const recents = prefs?.recent || [];
  const favorites = prefs?.favorites || [];

  return (
    <div className="source-layout coding-layout">
      <div id="coding-reader-live" className="sr-only" role="status" aria-live="polite" aria-atomic="true">
        {liveMessage}
      </div>
      <aside className="source-list-pane">
        <div className="pane-head">
          <div>
            <h2>Coding</h2>
            <span className="muted small">{sources.length} sources</span>
          </div>
        </div>
        <div className="search-box">
          <input
            aria-label="Filter sources for coding"
            placeholder="Filter sources…"
            value={sourceQuery}
            onChange={(e) => setSourceQuery(e.target.value)}
          />
        </div>
        <div className="source-rows">
          {workspaceLoading && sources.length === 0 && (
            <p className="muted small pad">Loading workspace…</p>
          )}
          {workspaceError && (
            <div className="card error-card" role="alert">
              <p className="danger-text small">{workspaceError}</p>
              <button className="btn subtle compact" onClick={() => setReloadTick((v) => v + 1)}>
                Retry
              </button>
            </div>
          )}
          {!workspaceLoading && !workspaceError && filteredSources.length === 0 && (
            <p className="muted small pad">
              {sources.length === 0 ? "No sources yet." : "No sources match this filter."}
            </p>
          )}
          {filteredSources.map((s) => (
            <button
              key={s.item_id}
              className={`source-row ${activeId === s.item_id ? "active" : ""}`}
              onClick={() => openSource(s.item_id)}
            >
              <span className="source-row-body">
                <strong>{s.name}</strong>
                <small>{s.format} · {s.word_count} words</small>
              </span>
            </button>
          ))}
        </div>
      </aside>

      <section className="reader-pane">
        {!activeId ? (
          <div className="empty-state">
            <h3>Choose a source to start coding</h3>
            <p className="muted">
              Select a source on the left, highlight a passage, then apply one or more codes,
              create an in-vivo code, or use a favourite shortcut.
            </p>
          </div>
        ) : detailLoading && !detail ? (
          <div className="loading">Loading source…</div>
        ) : detailError ? (
          <div className="card error-card" role="alert">
            <p className="danger-text">{detailError}</p>
            <button className="btn subtle compact" onClick={() => activeId && void loadDetail(activeId)}>
              Retry
            </button>
          </div>
        ) : detail ? (
          <>
            <div className="reader-head">
              <div>
                <div className="reader-title-row">
                  <h2>{detail.source.name}</h2>
                </div>
                <div className="meta-row muted small">
                  <span>{detail.source.format}</span>
                  <span>· {detail.source.word_count} words</span>
                  <span>· {detail.references.length} references</span>
                </div>
              </div>
            </div>

            <div className="card code-bar" aria-label="Coding bar" ref={codeBarRef}>
              <div className="code-bar-top">
                <div className={`selection-preview ${selection ? "has-selection" : ""}`}>
                  {selection ? (
                    <>
                      <span className="selection-label">Selection</span>
                      <span className="selection-quote">{selection.text}</span>
                      <button className="btn ghost compact" onClick={clearSelection}>Clear</button>
                    </>
                  ) : (
                    <span>Highlight text in the document to code it. Ctrl+Enter codes with checked codes.</span>
                  )}
                </div>
                <span className="shortcut-hint">Alt+1…9 favourites</span>
              </div>

              {(recents.length > 0 || favorites.length > 0) && (
                <div className="chip-row" style={{ marginBottom: 8 }}>
                  {favorites.map((f) => {
                    const slot = shortcutByCode.get(f.code_id);
                    return (
                      <button
                        key={`fav-${f.code_id}`}
                        className="btn subtle compact"
                        disabled={busy || !selection}
                        title={`Code selection with ${f.path || f.name}`}
                        onClick={() => assignSelection([f.code_id])}
                      >
                        ★ {slot ? `${slot} · ` : ""}{f.nickname || f.name}
                      </button>
                    );
                  })}
                  {favorites.length === 0 && recents.slice(0, 8).map((r) => (
                    <button
                      key={`recent-${r.code_id}`}
                      className="btn subtle compact"
                      disabled={busy || !selection}
                      title={`Code selection with ${r.path || r.name}`}
                      onClick={() => assignSelection([r.code_id])}
                    >
                      {r.nickname || r.name}
                    </button>
                  ))}
                </div>
              )}

              <div className="code-controls" style={{ alignItems: "center", marginBottom: 8 }}>
                <input
                  aria-label="Filter codes"
                  placeholder="Filter codes…"
                  value={codeFilter}
                  onChange={(e) => setCodeFilter(e.target.value)}
                  style={{ maxWidth: 220 }}
                />
                <span className="muted small">{checkedCodes.length} checked</span>
                {checkedCodes.length > 0 && (
                  <button className="btn ghost compact" onClick={() => setCheckedCodes([])}>
                    Clear checked
                  </button>
                )}
                <button
                  className="btn primary code-btn"
                  disabled={busy || !selection || checkedCodes.length === 0}
                  onClick={() => assignSelection()}
                >
                  Code selection{checkedCodes.length > 1 ? ` (${checkedCodes.length})` : ""}
                </button>
                <button
                  className="btn subtle code-btn"
                  disabled={busy || checkedCodes.length === 0 || !text}
                  onClick={codeWholeSource}
                >
                  Code whole source
                </button>
              </div>

              <div
                role="group"
                aria-label="Choose codes"
                style={{ maxHeight: 172, overflow: "auto", border: "1px solid var(--line)", borderRadius: 8, padding: 6, marginBottom: 8 }}
              >
                {filteredCodes.length === 0 && (
                  <p className="muted small pad">No codes match this filter.</p>
                )}
                {filteredCodes.map((c) => {
                  const checked = checkedCodes.includes(c.code_id);
                  const fav = favoriteSet.has(c.code_id);
                  const slot = shortcutByCode.get(c.code_id) || "";
                  return (
                    <div key={c.code_id} className="chip-row" style={{ justifyContent: "space-between", padding: "2px 0" }}>
                      <label className="chip-row" style={{ flex: 1, minWidth: 0, cursor: "pointer" }}>
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() => setCheckedCodes((prev) =>
                            prev.includes(c.code_id)
                              ? prev.filter((id) => id !== c.code_id)
                              : [...prev, c.code_id])}
                        />
                        <span
                          aria-hidden="true"
                          style={{ width: 12, height: 12, borderRadius: 3, background: colors.get(c.code_id) || paletteFor(c.code_id), display: "inline-block" }}
                        />
                        <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                          {c.nickname ? `${c.nickname} — ` : ""}{c.hierarchical_name || c.name}
                        </span>
                      </label>
                      <button
                        type="button"
                        className="btn ghost compact"
                        aria-label={`${fav ? "Remove" : "Add"} ${c.name} ${fav ? "from" : "to"} favourites`}
                        aria-pressed={fav}
                        disabled={busy}
                        onClick={() => toggleFavorite(c.code_id, !fav)}
                      >
                        {fav ? "★" : "☆"}
                      </button>
                      <select
                        aria-label={`Shortcut for ${c.name}`}
                        value={slot}
                        disabled={busy}
                        onChange={(e) => setShortcutFor(c.code_id, e.target.value)}
                      >
                        <option value="">—</option>
                        {[1, 2, 3, 4, 5, 6, 7, 8, 9].map((n) => (
                          <option key={n} value={String(n)}>{n}</option>
                        ))}
                      </select>
                    </div>
                  );
                })}
              </div>

              <div className="code-controls" style={{ alignItems: "flex-end" }}>
                <label className="field grow">
                  <span>In-vivo code name</span>
                  <input
                    placeholder="Type a new code name…"
                    value={newCodeName}
                    onChange={(e) => setNewCodeName(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                      if (e.key === "Enter" && selection) {
                        e.preventDefault();
                        createInVivo();
                      }
                    }}
                  />
                </label>
                <button
                  className="btn subtle compact"
                  disabled={!selection}
                  title="Use the highlighted passage as the code name"
                  onClick={() => setNewCodeName(selection ? selection.text.replace(/\s+/g, " ").trim().slice(0, 120) : "")}
                >
                  Use selection
                </button>
                <label className="field">
                  <span>Parent</span>
                  <select
                    value={newCodeParent}
                    onChange={(e) => setNewCodeParent(e.target.value)}
                  >
                    <option value="">Top level</option>
                    {codes.map((c) => (
                      <option key={c.code_id} value={c.code_id}>
                        {c.hierarchical_name || c.name}
                      </option>
                    ))}
                  </select>
                </label>
                <button
                  className="btn primary code-btn"
                  disabled={busy || !selection || !newCodeName.trim()}
                  onClick={createInVivo}
                >
                  Create &amp; code selection
                </button>
              </div>
            </div>

            <div className="document-wrap">
              <p id="coding-reader-kbd-help" className="sr-only">
                {CARET_MODE_INSTRUCTIONS}
              </p>
              <pre
                ref={sourceRef}
                className="source-text"
                tabIndex={0}
                role="textbox"
                aria-readonly="true"
                aria-multiline="true"
                aria-label={`Source text: ${detail.source.name}`}
                aria-describedby="coding-reader-kbd-help"
                onMouseUp={onSelectText}
                onKeyUp={(e) => {
                  if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                  if (caretMode) return;
                  // Tab/Shift+Tab must not clear a keyboard selection whose
                  // native range is empty by design.
                  if (e.key === "Tab") return;
                  const sel = window.getSelection();
                  if (!sel || sel.isCollapsed || !sel.rangeCount) {
                    if (selection && nativeSelectionRef.current) {
                      clearAnnouncements();
                      setSelection(null);
                      setSelectionStamp(null);
                      mouseSelectionRef.current = null;
                      nativeSelectionRef.current = false;
                    }
                    return;
                  }
                  if (selectionOffsets(sourceRef.current)) onSelectText();
                }}
                onBlur={() => {
                  if (caretMode) {
                    setCaretMode(false);
                    setCaret(null);
                  }
                }}
                onKeyDown={(e) => {
                  if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                  // Never code or clear behind an open dialog/modal.
                  if (visibleModalOpen(document)) return;
                  const full = detail.source.plain_text || "";
                  if (!caretMode) {
                    if (e.key === "Escape" && selection) {
                      e.preventDefault();
                      e.stopPropagation();
                      clearSelection();
                      clearAnnouncements();
                      announce("Selection cleared.", true);
                      return;
                    }
                    if (e.key === "Enter" && !e.ctrlKey && !e.metaKey && !e.altKey) {
                      e.preventDefault();
                      enterCaretMode();
                      return;
                    }
                    if ((e.ctrlKey || e.metaKey) && e.key === "Enter" && selection) {
                      e.preventDefault();
                      submitFromReader();
                    }
                    return;
                  }
                  const state: CaretState = caret || { anchor: 0, focus: 0, active: true };
                  const extend = e.shiftKey;
                  const word = e.ctrlKey || e.metaKey || e.altKey;
                  let next: CaretState | null = null;
                  switch (e.key) {
                    case "ArrowLeft":
                      next = word
                        ? moveCaret(state, full, wordBoundary(full, state.focus, "left"), extend)
                        : moveBy(state, full, -1, extend);
                      break;
                    case "ArrowRight":
                      next = word
                        ? moveCaret(state, full, wordBoundary(full, state.focus, "right"), extend)
                        : moveBy(state, full, 1, extend);
                      break;
                    case "ArrowUp":
                      next = lineBoundary(full, state.focus, "up", extend, state);
                      break;
                    case "ArrowDown":
                      next = lineBoundary(full, state.focus, "down", extend, state);
                      break;
                    case "Home":
                      next = (e.ctrlKey || e.metaKey)
                        ? moveCaret(state, full, 0, extend)
                        : lineBoundary(full, state.focus, "left", extend, state);
                      break;
                    case "End":
                      next = (e.ctrlKey || e.metaKey)
                        ? moveCaret(state, full, cpLength(full), extend)
                        : lineBoundary(full, state.focus, "right", extend, state);
                      break;
                    case "PageUp":
                      next = pageBoundary(full, state.focus, "up", extend, state);
                      break;
                    case "PageDown":
                      next = pageBoundary(full, state.focus, "down", extend, state);
                      break;
                    case "Escape": {
                      e.preventDefault();
                      e.stopPropagation();
                      window.getSelection()?.removeAllRanges();
                      nativeSelectionRef.current = false;
                      setCaretMode(false);
                      setCaret(null);
                      setSelection(null);
                      setSelectionStamp(null);
                      mouseSelectionRef.current = null;
                      clearAnnouncements();
                      announce("Keyboard selection cancelled.", true);
                      return;
                    }
                    case "Enter": {
                      e.preventDefault();
                      if (e.ctrlKey || e.metaKey) {
                        if (selection) submitFromReader();
                      } else {
                        announce(CARET_MODE_INSTRUCTIONS, true);
                      }
                      return;
                    }
                    default:
                      return;
                  }
                  if (next) {
                    e.preventDefault();
                    e.stopPropagation();
                    applyCaretState(next);
                  }
                }}
              >
                {readerNodes}
              </pre>
            </div>
          </>
        ) : null}
      </section>

      <aside className="inspector-pane">
        {detail ? (
          <>
            <div className="inspector-section">
              <div className="inspector-head">
                <h3>References</h3>
                <span className="count-pill">{detail.references.length}</span>
              </div>
              {detail.references.length === 0 ? (
                <p className="muted small">No coding references yet.</p>
              ) : (
                <ul className="inspector-list">
                  {detail.references.map((r) => {
                    const ai = Boolean(r.is_ai || r.coder_kind === "ai" || r.ai_confirmation_source);
                    return (
                      <li key={r.id} className="ref-item">
                        <div className="ref-item-head">
                          <span className="code-chip" style={{ background: colors.get(r.code_id) || paletteFor(r.code_id) }}>
                            {r.code_path || r.code_name}
                          </span>
                          <span className="muted small">{r.start_x}–{r.start_x + r.length_x}</span>
                        </div>
                        <p className="quote">“{r.coded_text}”</p>
                        {ai ? (
                          <p className="muted small">AI-linked references are reviewed in the AI panel.</p>
                        ) : (
                          <>
                            <div className="chip-row" style={{ marginTop: 6 }}>
                              <button className="btn ghost compact danger-text" disabled={busy} onClick={() => uncodeReference(r)}>
                                Uncode
                              </button>
                              <button
                                className="btn ghost compact"
                                disabled={busy}
                                onClick={() => (editRefId === r.id ? setEditRefId(null) : startResize(r))}
                              >
                                {editRefId === r.id ? "Cancel resize" : "Resize"}
                              </button>
                            </div>
                            {editRefId === r.id && (
                              <div className="chip-row" style={{ marginTop: 6 }}>
                                <label className="field">
                                  <span>Start</span>
                                  <input
                                    aria-label="Reference start"
                                    inputMode="numeric"
                                    value={editStart}
                                    onChange={(e) => setEditStart(e.target.value)}
                                    style={{ width: 72 }}
                                  />
                                </label>
                                <label className="field">
                                  <span>Length</span>
                                  <input
                                    aria-label="Reference length"
                                    inputMode="numeric"
                                    value={editLength}
                                    onChange={(e) => setEditLength(e.target.value)}
                                    style={{ width: 72 }}
                                  />
                                </label>
                                <button className="btn primary compact" disabled={busy} onClick={() => saveResize(r)}>
                                  Save span
                                </button>
                              </div>
                            )}
                            <div className="chip-row" style={{ marginTop: 6 }}>
                              <select
                                aria-label={`Recode ${r.code_path || r.code_name}`}
                                value={recodeChoice[r.id] || r.code_id}
                                disabled={busy}
                                onChange={(e) => setRecodeChoice((prev) => ({ ...prev, [r.id]: e.target.value }))}
                              >
                                {codableCodes.map((c) => (
                                  <option key={c.code_id} value={c.code_id}>
                                    {c.hierarchical_name || c.name}
                                  </option>
                                ))}
                              </select>
                              <button
                                className="btn subtle compact"
                                disabled={busy || !recodeChoice[r.id] || recodeChoice[r.id] === r.code_id}
                                onClick={() => recodeReference(r)}
                              >
                                Recode
                              </button>
                            </div>
                          </>
                        )}
                      </li>
                    );
                  })}
                </ul>
              )}
            </div>
          </>
        ) : (
          <div className="inspector-placeholder">
            <h3>References</h3>
            <p className="small">Open a source to review, resize, recode or remove references.</p>
          </div>
        )}
      </aside>
    </div>
  );
}
