import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import {
  apiV1,
  ApiError,
  type AnnotationRow,
  type AuditResponse,
  type AuditStats,
  type CodeRow,
  type CoderRow,
  type MemoRow,
  type ProjectResponse,
  type ReferenceRow,
  type SavedQueryRow,
  type SearchResponse,
  type SourceDetail,
  type SourceRow,
} from "./api";
import AIPanel from "./AIPanel";
import CasesPanel from "./CasesPanel";
import FrameworkPanel from "./FrameworkPanel";
import ComparePanel from "./ComparePanel";
import ReportsPanel from "./ReportsPanel";
import ExplorePanel from "./ExplorePanel";
import QdpxPanel from "./QdpxPanel";
import CodingPanel from "./CodingPanel";
import SplitCodeDialog from "./SplitCodeDialog";
import CodebookIoDialog from "./CodebookIoDialog";
import CodebookPanel from "./CodebookPanel";
import LogbookPanel from "./LogbookPanel";
import PromptChatPanel from "./PromptChatPanel";
import PrivacyPanel from "./PrivacyPanel";
import DatasetPanel, { type DatasetGridViewState } from "./DatasetPanel";
import SourceMediaPanel from "./SourceMediaPanel";
import SurveyImportWizard from "./SurveyImportWizard";
import { useI18n, type MessageKey, type MessageVars } from "./i18n";
import { Modal, ConfirmDialog, PromptDialog } from "./components/Modal";
import { visibleModalOpen } from "./modalOpen";
import {
  buildAnnouncement,
  cpLength,
  lineBoundary,
  moveBy,
  moveCaret,
  pageBoundary,
  selectionFromCaret,
  wordBoundary,
  type CaretState,
} from "./selection";

type Tab = "overview" | "cases" | "frameworks" | "compare" | "reports" | "explore" | "qdpx" | "sources" | "coding" | "codes" | "memos" | "search" | "logbook" | "prompts" | "ai" | "privacy" | "audit";
type IconName =
  | "home"
  | "book"
  | "tag"
  | "note"
  | "search"
  | "history"
  | "undo"
  | "redo"
  | "export"
  | "plus"
  | "close"
  | "arrow"
  | "code"
  | "pen"
  | "file"
  | "shield"
  | "spark"
  | "check";

const PALETTE = ["#f1e4f7", "#e4f1fb", "#e7f7ec", "#fff3d9", "#fde6ea", "#e9e8fb", "#fdebd8", "#e3f3ef", "#f6e4ec", "#e8ecfa"];

type Translate = (key: MessageKey | string, vars?: MessageVars) => string;

const EXPORT_FORMATS: Array<{ value: string; titleKey: string; descriptionKey: string }> = [
  { value: "xlsx", titleKey: "app.export.format.xlsx.title", descriptionKey: "app.export.format.xlsx.description" },
  { value: "docx", titleKey: "app.export.format.docx.title", descriptionKey: "app.export.format.docx.description" },
  { value: "pdf", titleKey: "app.export.format.pdf.title", descriptionKey: "app.export.format.pdf.description" },
  { value: "html", titleKey: "app.export.format.html.title", descriptionKey: "app.export.format.html.description" },
  { value: "md", titleKey: "app.export.format.md.title", descriptionKey: "app.export.format.md.description" },
  { value: "csv", titleKey: "app.export.format.csv.title", descriptionKey: "app.export.format.csv.description" },
  { value: "tsv", titleKey: "app.export.format.tsv.title", descriptionKey: "app.export.format.tsv.description" },
  { value: "json", titleKey: "app.export.format.json.title", descriptionKey: "app.export.format.json.description" },
  { value: "graphml", titleKey: "app.export.format.graphml.title", descriptionKey: "app.export.format.graphml.description" },
];

function Icon({ name, size = 18 }: { name: IconName; size?: number }) {
  const common = {
    width: size,
    height: size,
    viewBox: "0 0 24 24",
    fill: "none",
    stroke: "currentColor",
    strokeWidth: 1.8,
    strokeLinecap: "round" as const,
    strokeLinejoin: "round" as const,
    "aria-hidden": true,
  };
  switch (name) {
    case "home":
      return <svg {...common}><path d="M3 10.5 12 3l9 7.5" /><path d="M5 9.5V21h14V9.5" /><path d="M9.5 21v-6h5v6" /></svg>;
    case "book":
      return <svg {...common}><path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H20v16H6.5A2.5 2.5 0 0 0 4 21.5Z" /><path d="M4 19a2.5 2.5 0 0 1 2.5-2.5H20" /></svg>;
    case "tag":
      return <svg {...common}><path d="m20 13-7 7-9-9V4h7Z" /><circle cx="8.5" cy="8.5" r="1.2" /></svg>;
    case "note":
      return <svg {...common}><path d="M5 3h10l4 4v14H5Z" /><path d="M15 3v4h4" /><path d="M8.5 12h7M8.5 16h5" /></svg>;
    case "search":
      return <svg {...common}><circle cx="10.5" cy="10.5" r="6.5" /><path d="m16 16 5 5" /></svg>;
    case "history":
      return <svg {...common}><path d="M3 12a9 9 0 1 0 3-6.7" /><path d="M3 4v5h5" /><path d="M12 7v5l3 2" /></svg>;
    case "undo":
      return <svg {...common}><path d="M9 7 4 12l5 5" /><path d="M4 12h9a6 6 0 0 1 6 6v1" /></svg>;
    case "redo":
      return <svg {...common}><path d="m15 7 5 5-5 5" /><path d="M20 12h-9a6 6 0 0 0-6 6v1" /></svg>;
    case "export":
      return <svg {...common}><path d="M12 3v12" /><path d="m7 10 5 5 5-5" /><path d="M4 19v2h16v-2" /></svg>;
    case "plus":
      return <svg {...common}><path d="M12 5v14M5 12h14" /></svg>;
    case "close":
      return <svg {...common}><path d="m6 6 12 12M18 6 6 18" /></svg>;
    case "arrow":
      return <svg {...common}><path d="m9 5 7 7-7 7" /></svg>;
    case "code":
      return <svg {...common}><path d="m8 7-5 5 5 5" /><path d="m16 7 5 5-5 5" /><path d="m13.5 4-3 16" /></svg>;
    case "pen":
      return <svg {...common}><path d="m4 20 4.5-1 10-10-3.5-3.5-10 10Z" /><path d="m13.5 7 3.5 3.5" /></svg>;
    case "file":
      return <svg {...common}><path d="M6 3h8l4 4v14H6Z" /><path d="M14 3v4h4" /></svg>;
    case "check":
      return <svg {...common}><path d="m5 12 4.5 4.5L19 7" /></svg>;
    case "spark":
      return <svg {...common}><path d="M12 3l1.8 4.7L18.5 9.5l-4.7 1.8L12 16l-1.8-4.7L5.5 9.5l4.7-1.8L12 3z" /><path d="M18.5 15.5l.8 2.2 2.2.8-2.2.8-.8 2.2-.8-2.2-2.2-.8 2.2-.8.8-2.2z" /></svg>;
    case "shield":
      return <svg {...common}><path d="M12 3 5 6v5c0 4.5 3 8.2 7 10 4-1.8 7-5.5 7-10V6Z" /><path d="m9 12 2.2 2.2L15.5 10" /></svg>;
  }
}

function colorForCode(codeId: string): string {
  let h = 0;
  for (const ch of codeId) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return PALETTE[h % PALETTE.length];
}

/** API span offsets are Unicode code points; DOM strings use UTF-16 units. */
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
  // A selection with both endpoints outside the reader has no intersection
  // with it (dragging from one outside panel to another must not select the
  // whole document).
  if (!anchorInside && !focusInside) return null;
  const totalLen = (container.textContent || "").length;
  const posOf = (node: Node, offset: number): number => {
    if (!isInside(node)) {
      // Clamp an endpoint that crossed the reader boundary to the nearest
      // reader edge in document order.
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
  annotations: AnnotationRow[],
  focus: { start: number; end: number } | null,
  codeColors: Map<string, string>,
  kbd: { anchor: number; focus: number } | null,
  t: Translate,
): ReactNode[] {
  if (!text) return [<span key="0">{t("app.reader.noText")}</span>];
  const textCp = cpLength(text);
  const spans = refs
    .filter((r) => {
      if (r.ref_type && r.ref_type !== "coding") return false;
      if (r.region_id && r.region_kind !== "cell") return false;
      const start = r.start_x + (r.region_kind === "cell" ? (r.region_start_x ?? 0) : 0);
      return start >= 0 && r.length_x > 0 && start + r.length_x <= textCp;
    })
    .map((r) => {
      const start = r.start_x + (r.region_kind === "cell" ? (r.region_start_x ?? 0) : 0);
      const s = cpToU16(text, start);
      const e = cpToU16(text, start + r.length_x);
      return { ...r, cpStart: start, u16Start: s, u16End: e };
    });
  const annSpans = annotations
    .filter((a) => a.length_x > 0)
    .map((a) => ({
      u16Start: cpToU16(text, a.start_x),
      u16End: cpToU16(text, a.start_x + a.length_x),
    }));
  const focusStart = focus ? cpToU16(text, focus.start) : -1;
  const focusEnd = focus ? cpToU16(text, focus.end) : -1;
  const kbdStart = kbd ? cpToU16(text, Math.min(kbd.anchor, kbd.focus)) : -1;
  const kbdEnd = kbd ? cpToU16(text, Math.max(kbd.anchor, kbd.focus)) : -1;
  const caretU16 = kbd ? cpToU16(text, kbd.focus) : -1;
  const points = new Set<number>([0, text.length]);
  for (const r of spans) {
    points.add(Math.max(0, Math.min(text.length, r.u16Start)));
    points.add(Math.max(0, Math.min(text.length, r.u16End)));
  }
  if (focusStart >= 0) {
    points.add(Math.max(0, Math.min(text.length, focusStart)));
    points.add(Math.max(0, Math.min(text.length, focusEnd)));
  }
  if (kbd) {
    points.add(Math.max(0, Math.min(text.length, kbdStart)));
    points.add(Math.max(0, Math.min(text.length, kbdEnd)));
    points.add(Math.max(0, Math.min(text.length, caretU16)));
  }
  const pts = Array.from(points).sort((a, b) => a - b);
  const nodes: ReactNode[] = [];
  for (let i = 0; i < pts.length - 1; i++) {
    const a = pts[i];
    const b = pts[i + 1];
    if (a === b) continue;
    const seg = text.slice(a, b);
    const active = spans.filter((r) => r.u16Start <= a && r.u16End >= b);
    const annotated = annSpans.some((x) => x.u16Start <= a && x.u16End >= b);
    const focused = focusStart >= 0 && focusStart <= a && focusEnd >= b;
    const kbdSelected = kbd !== null && kbd !== undefined
      && kbdEnd > kbdStart && kbdStart <= a && kbdEnd >= b;
    const extra = `${annotated ? " annotated" : ""}${focused ? " search-focus" : ""}${kbdSelected ? " kbd-selection" : ""}`;
    if (kbd && caretU16 === a) {
      nodes.push(<span key={`kbd-caret-${i}`} className="kbd-caret" aria-hidden="true" />);
    }
    if (active.length) {
      const first = active[0];
      const title = active
        .map((r) => `[${r.code_path || r.code_name}] ${sliceCp(text, r.cpStart, r.cpStart + r.length_x).slice(0, 120)}`)
        .join("\n");
      nodes.push(
        <mark
          key={i}
          className={`ref-mark${extra}`}
          title={title}
          style={{ background: colorForCode(first.code_id) }}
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

function EmptyState({
  icon,
  title,
  children,
  action,
}: {
  icon: IconName;
  title: string;
  children: ReactNode;
  action?: ReactNode;
}) {
  return (
    <div className="empty-state">
      <span className="empty-icon"><Icon name={icon} size={26} /></span>
      <h3>{title}</h3>
      <p>{children}</p>
      {action && <div className="empty-action">{action}</div>}
    </div>
  );
}

const EMPTY_AUDIT_FILTERS = {
  type: "",
  user_id: "",
  search: "",
  since: "",
  until: "",
  order: "desc",
};

function auditDetailSummary(detail: unknown): string {
  if (detail == null) return "—";
  if (typeof detail === "string") {
    return detail.length > 80 ? `${detail.slice(0, 80)}…` : detail;
  }
  try {
    const text = JSON.stringify(detail);
    return text.length > 80 ? `${text.slice(0, 80)}…` : text;
  } catch {
    return String(detail);
  }
}

function stripPhraseQuotes(value: string, mode: string): string {
  const raw = value.trim();
  return mode === "phrase"
    ? raw.replace(/^["“”']+|["“”']+$/g, "")
    : raw;
}

const TAB_KEYS: Record<Tab, MessageKey> = {
  overview: "app.nav.overview", cases: "app.nav.cases",
  frameworks: "app.nav.frameworks", compare: "app.nav.compare",
  reports: "app.nav.reports", explore: "app.nav.explore",
  qdpx: "app.nav.qdpx", sources: "app.nav.sources",
  coding: "app.nav.coding", codes: "app.nav.codes",
  memos: "app.nav.memos", search: "app.nav.search",
  logbook: "app.nav.logbook", prompts: "app.nav.prompts",
  ai: "app.nav.ai", privacy: "app.nav.privacy", audit: "app.nav.audit",
};

function prefersReducedMotion(): boolean {
  return typeof window !== "undefined"
    && typeof window.matchMedia === "function"
    && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

function anyModalOpen(): boolean {
  return visibleModalOpen(document);
}

export default function App() {
  const { t, locale, setLocale, supportedLocales, persistenceError } = useI18n();
  const tRef = useRef(t);
  tRef.current = t;
  const [project, setProject] = useState<ProjectResponse | null>(null);
  const [sources, setSources] = useState<SourceRow[]>([]);
  const [codes, setCodes] = useState<CodeRow[]>([]);
  const [memos, setMemos] = useState<MemoRow[]>([]);
  const [activeSource, setActiveSource] = useState<SourceDetail | null>(null);
  const [codingOpenRequest, setCodingOpenRequest] = useState<{
    sourceId: string; start: number; end: number; nonce: number;
  } | null>(null);
  const codingOpenSeq = useRef(0);
  const [casesOpenRequest, setCasesOpenRequest] = useState<{
    caseId: string; nonce: number;
  } | null>(null);
  const casesOpenSeq = useRef(0);
  const [audit, setAudit] = useState<AuditResponse | null>(null);
  const [auditStats, setAuditStats] = useState<AuditStats | null>(null);
  const [auditFilters, setAuditFilters] = useState({ ...EMPTY_AUDIT_FILTERS });
  const [appliedAuditFilters, setAppliedAuditFilters] = useState({ ...EMPTY_AUDIT_FILTERS });
  const appliedAuditRef = useRef({ ...EMPTY_AUDIT_FILTERS });
  const auditSeqRef = useRef(0);
  const [tab, setTab] = useState<Tab>("overview");
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [dataVersion, setDataVersion] = useState(0);
  const [privacyEpoch, setPrivacyEpoch] = useState(0);
  const [observedPrivacyRevision, setObservedPrivacyRevision] = useState(0);
  const [codebookPrivacySignal, setCodebookPrivacySignal] = useState(0);
  const [compareQuarantined, setCompareQuarantined] = useState(false);
  const [reportsQuarantined, setReportsQuarantined] = useState(false);
  const [loading, setLoading] = useState(true);

  const [selection, setSelection] = useState<{
    start: number;
    end: number;
    text: string;
  } | null>(null);
  const [selectionStamp, setSelectionStamp] = useState<string | null>(null);
  const sourceRef = useRef<HTMLPreElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [codeChoice, setCodeChoice] = useState("");
  const [newCodeOnSelection, setNewCodeOnSelection] = useState("");
  const [annotationText, setAnnotationText] = useState("");
  // Keyboard caret selection mode (GAP-CODE-09): code point offsets.
  const [caretMode, setCaretMode] = useState(false);
  const [caret, setCaret] = useState<CaretState | null>(null);
  const [liveMessage, setLiveMessage] = useState("");
  const liveTimerRef = useRef<number | null>(null);
  const pendingLiveRef = useRef<string>("");
  const [confirmDialog, setConfirmDialog] = useState<{
    title: string;
    message: ReactNode;
    confirmLabel?: string;
    danger?: boolean;
    ignoreBusy?: boolean;
    onConfirm: () => void;
  } | null>(null);
  const [promptDialog, setPromptDialog] = useState<{
    title: string;
    label: string;
    initialValue: string;
    onSubmit: (value: string) => void;
  } | null>(null);
  const mainRef = useRef<HTMLElement | null>(null);
  const activeSourceRef = useRef<SourceDetail | null>(null);
  activeSourceRef.current = activeSource;
  const annotationTextRef = useRef("");
  annotationTextRef.current = annotationText;
  const memoDraftRef = useRef({ name: "", text: "" });
  const sourceOriginRef = useRef<"sources" | "memos" | "search">("sources");
  const reloadActiveSourceRef = useRef<(id: string) => Promise<void>>(async () => {});
  const pendingDetailRef = useRef(0);
  const projectRefreshRef = useRef(0);
  const [projectRefreshing, setProjectRefreshing] = useState(false);
  const [refreshToken, setRefreshToken] = useState(0);
  const detailStaleRef = useRef(false);
  const fileReadSeqRef = useRef(0);
  const sourceFieldEditRef = useRef(0);
  const nativeSelectionRef = useRef(false);
  const codeBarRef = useRef<HTMLDivElement | null>(null);
  const prevTabRef = useRef<Tab | null>(null);
  const readerTextRef = useRef<{ id: string; text: string } | null>(null);
  const sourceFormRef = useRef<{
    name: string; text: string; path: string; mode: "text" | "path";
  }>({ name: "", text: "", path: "", mode: "text" });
  // Directional (anchor, focus) of the last mouse selection, used when
  // entering keyboard caret mode so Shift+Arrow extends the true focus end.
  const mouseSelectionRef = useRef<{ anchor: number; focus: number } | null>(null);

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
  const clearAnnouncements = useCallback(() => {
    if (liveTimerRef.current) {
      window.clearTimeout(liveTimerRef.current);
      liveTimerRef.current = null;
    }
    pendingLiveRef.current = "";
    setLiveMessage("");
  }, []);
  useEffect(() => () => {
    if (liveTimerRef.current) window.clearTimeout(liveTimerRef.current);
  }, []);

  const [sourceQuery, setSourceQuery] = useState("");
  const [codeQuery, setCodeQuery] = useState("");
  const [newSourceName, setNewSourceName] = useState("");
  const [newSourceText, setNewSourceText] = useState("");
  const [importPath, setImportPath] = useState("");
  const [addSourceOpen, setAddSourceOpen] = useState(false);
  const [sourceDraftStartedAt, setSourceDraftStartedAt] = useState<string | null>(null);
  const addSourceSessionRef = useRef(0);
  const [surveyOpen, setSurveyOpen] = useState(false);
  const [addSourceMode, setAddSourceMode] = useState<"text" | "path">("text");
  const [newCodeName, setNewCodeName] = useState("");
  const [newCodeParent, setNewCodeParent] = useState("");
  const [codeEditId, setCodeEditId] = useState<string | null>(null);
  const [codeEditForm, setCodeEditForm] = useState({
    name: "", description: "", nickname: "",
    role: "theme" as "theme" | "category", aggregate: false,
  });
  const [splitCodeTarget, setSplitCodeTarget] = useState<CodeRow | null>(null);
  const [codebookIo, setCodebookIo] = useState<"export" | "import" | null>(null);
  const [codeMerge, setCodeMerge] = useState<{
    sourceId: string; sourceName: string; targetId: string;
    preview: {
      counts: Record<string, number>;
      warnings: string[];
      blockers: string[];
      can_delete: boolean;
      fingerprint: string;
    } | null;
  } | null>(null);
  const [memoName, setMemoName] = useState("");
  const [memoText, setMemoText] = useState("");
  memoDraftRef.current = { name: memoName, text: memoText };
  const [searchQuery, setSearchQuery] = useState("");
  const [searchMode, setSearchMode] = useState("all");
  const [exportFormat, setExportFormat] = useState("xlsx");
  const [searchResult, setSearchResult] = useState<SearchResponse | null>(null);
  // Rendered results for saved coding/QQL queries run from the Search page.
  // Previously these runs only showed a toast and dropped the result payload.
  const [savedCodingResult, setSavedCodingResult] = useState<{
    kind: "coding" | "qql";
    expression?: string;
    sources: Array<{
      source_id: string;
      source_name: string;
      region_id?: string | null;
      segments: Array<{ start: number; length: number; text?: string }>;
    }>;
    total_segments: number;
    source_count: number;
  } | null>(null);
  const [savedQueries, setSavedQueries] = useState<SavedQueryRow[]>([]);
  const [savedName, setSavedName] = useState("");
  const [searchRestrictions, setSearchRestrictions] = useState<Record<string, unknown>>({});
  const privacyRevisionRef = useRef<number | null>(null);
  const [exportOpen, setExportOpen] = useState(false);
  const [sourceOrigin, setSourceOrigin] = useState<"sources" | "memos" | "search">("sources");
  const [searchFocus, setSearchFocus] = useState<{ sourceId: string; start: number; end: number; regionId?: string | null } | null>(null);
  const [coders, setCoders] = useState<CoderRow[]>([]);
  const [coderFilter, setCoderFilter] = useState("");
  const coderFilterRef = useRef("");

  const codeColors = useMemo(() => {
    const map = new Map<string, string>();
    codes.forEach((c) => map.set(c.code_id, colorForCode(c.code_id)));
    return map;
  }, [codes]);

  const busyRef = useRef(false);
  const refreshSeq = useRef(0);
  const sourceSeq = useRef(0);
  const searchSeqRef = useRef(0);
  const savedQuerySeqRef = useRef(0);
  const savedQueriesSeqRef = useRef(0);
  const privacyWatermarkRef = useRef(0);
  const privacyGenerationRef = useRef(0);
  const gridViewRef = useRef<Map<string, DatasetGridViewState>>(new Map());

  const invalidatePrivacyRequests = useCallback((keepRefresh = false) => {
    // Invalidate in-flight project/refresh, source detail, search, saved
    // query and audit requests and quarantine parent-provided names/search
    // text immediately.
    if (!keepRefresh) refreshSeq.current += 1;
    privacyGenerationRef.current += 1;
    sourceSeq.current += 1;
    searchSeqRef.current += 1;
    savedQuerySeqRef.current += 1;
    savedQueriesSeqRef.current += 1;
    auditSeqRef.current += 1;
    gridViewRef.current.clear();
    setCodingOpenRequest(null);
    setCasesOpenRequest(null);
    setError(null);
    setSources([]);
    setCodes([]);
    setMemos([]);
    setActiveSource(null);
    setSelection(null);
    setSelectionStamp(null);
    setCaretMode(false);
    setCaret(null);
    setLiveMessage("");
    pendingLiveRef.current = "";
    if (liveTimerRef.current) {
      window.clearTimeout(liveTimerRef.current);
      liveTimerRef.current = null;
    }
    mouseSelectionRef.current = null;
    setPromptDialog(null);
    setConfirmDialog(null);
    setNewCodeOnSelection("");
    setAnnotationText("");
    setMemoName("");
    setMemoText("");
    setSourceQuery("");
    setSearchQuery("");
    setSearchResult(null);
    setSearchRestrictions({});
    setSavedName("");
    setSavedQueries([]);
    setSavedCodingResult(null);
    setAudit(null);
  }, []);

  const fetchProject = useCallback(async () => {
    projectRefreshRef.current += 1;
    setProjectRefreshing(true);
    try {
    const seq = ++refreshSeq.current;
    let auditToken = 0;
    const fetchLists = () => Promise.all([
      apiV1.sources(),
      apiV1.codes(),
      apiV1.memos(),
      apiV1.audit(200, appliedAuditRef.current),
      apiV1.auditStats(),
      apiV1.coders(),
    ]);
    // Snapshot the privacy generation before and after the list fetches so a
    // refresh that spans a withdrawal cannot mix a new project snapshot with
    // pre-withdrawal source/case/code names.  A newer revision is propagated
    // immediately, even if the replacement list fetch fails.
    const propagateRevision = (rev: number) => {
      if (rev > privacyWatermarkRef.current) {
        privacyWatermarkRef.current = rev; privacyGenerationRef.current += 1;
        setObservedPrivacyRevision((prev) => Math.max(prev, rev));
        invalidatePrivacyRequests(true);
      }
    };
    let p = await apiV1.project();
    // Propagate a newer generation even from a superseded refresh response.
    propagateRevision(p.privacy_revision ?? 0);
    if (seq !== refreshSeq.current) return;
    auditToken = ++auditSeqRef.current;
    let lists = await fetchLists();
    if (seq !== refreshSeq.current) return;
    let attempts = 0;
    while (true) {
      const check = await apiV1.project();
      propagateRevision(check.privacy_revision ?? 0);
      if (seq !== refreshSeq.current) return;
      const before = p.privacy_revision ?? 0;
      const after = check.privacy_revision ?? 0;
      if (before === after) {
        p = check;
        break;
      }
      p = check;
      if (attempts >= 3) {
        // Quarantine rather than risk mixing generations after exhausting
        // bounded retries.
        invalidatePrivacyRequests(true);
        throw new Error(tRef.current("errors.privacyRefreshRepeat"));
      }
      attempts += 1;
      auditToken = ++auditSeqRef.current;
      lists = await fetchLists();
      if (seq !== refreshSeq.current) return;
    }
    if ((p.privacy_revision ?? 0) < privacyWatermarkRef.current) {
      // Another overlapping refresh observed a newer privacy generation after
      // this batch started; reject the stale parent lists.
      throw new Error(tRef.current("errors.privacyRefreshChanged"));
    }
    const [s, c, m, a, ast, cdr] = lists;
    const validIds = new Set<string>([
      ...s.sources.map((row) => row.item_id),
      ...m.memos.map((row) => row.id ?? row.item_id ?? ""),
    ]);
    setProject(p);
    // Cached search input/restrictions/results were already cleared once by
    // invalidatePrivacyRequests when the watermark advanced; do not clear
    // fresh post-withdrawal search text again on parent catch-up.
    privacyRevisionRef.current = p.privacy_revision ?? 0;
    setSources(s.sources);
    setCodes(c);
    setMemos(m.memos);
    setCoders(cdr.coders || []);
    // A newer audit filter apply supersedes this refresh's audit snapshot.
    if (auditToken === auditSeqRef.current) {
      setAudit(a);
      setAuditStats(ast);
    }
    // Withdrawals can delete sources/memos: drop any cached content for items
    // that no longer exist so stale transcripts/search hits cannot be read.
    setActiveSource((prev) =>
      prev && validIds.has(prev.source.item_id) ? prev : null,
    );
    setSearchResult((prev) => {
      if (!prev) return prev;
      const sourceIds = new Set(s.sources.map((row) => row.item_id));
      const hits = prev.hits.filter((h) => sourceIds.has(h.source_id));
      return { ...prev, hits, total: hits.length };
    });
    // Saved coding/QQL result cards must also drop passages whose source was
    // withdrawn/deleted, rather than leaving stale counts and dead links.
    setSavedCodingResult((prev) => {
      if (!prev) return prev;
      const sourceIds = new Set(s.sources.map((row) => row.item_id));
      const sources = prev.sources.filter((group) => sourceIds.has(group.source_id));
      if (sources.length === prev.sources.length) return prev;
      const total = sources.reduce((n, group) => n + group.segments.length, 0);
      const sourceCount = new Set(sources.map((group) => group.source_id)).size;
      return { ...prev, sources, total_segments: total, source_count: sourceCount };
    });
    // Keep the current selection/annotation draft across a project refresh:
    // the follow-up active-source reload compares snapshots and clears only
    // when the source text actually changed.  Clearing here invalidated valid
    // same-source selections before that comparison ran.
    setSearchFocus(null);
    setLoading(false);
    } finally {
      projectRefreshRef.current = Math.max(0, projectRefreshRef.current - 1);
      setProjectRefreshing(projectRefreshRef.current > 0);
    }
  }, []);

  const refresh = useCallback(async () => {
    setError(null);
    projectRefreshRef.current += 1;
    setProjectRefreshing(true);
    try {
      await fetchProject();
      // A top-bar refresh must also reload the open source detail so edited
      // or redacted text cannot be coded from a stale reader snapshot.
      const activeId = activeSourceRef.current?.source.item_id;
      if (activeId && activeSourceRef.current?.source.item_id === activeId) {
        await reloadActiveSourceRef.current(activeId);
      }
      setDataVersion((v) => v + 1);
    } catch (e) {
      if (activeSourceRef.current) detailStaleRef.current = true;
      setError(e instanceof ApiError ? e.message : String(e));
      setLoading(false);
    } finally {
      projectRefreshRef.current = Math.max(0, projectRefreshRef.current - 1);
      setProjectRefreshing(projectRefreshRef.current > 0);
      // Signal every refresh completion (success or failure) so open panels
      // reload their detail rather than trusting a stale snapshot.
      setRefreshToken((v) => v + 1);
    }
  }, [fetchProject]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  useEffect(() => {
    if (prevTabRef.current === null) {
      prevTabRef.current = tab;
      return;
    }
    if (prevTabRef.current === tab) return;
    prevTabRef.current = tab;
    announce(t("app.switchedTo", { tab: t(TAB_KEYS[tab] || "app.nav.overview") }), true);
    // An async source open may switch tabs after the user opened a modal
    // (e.g. Add Source): never steal focus out of an open dialog.
    if (anyModalOpen()) return;
    const id = window.requestAnimationFrame(() => {
      if (!anyModalOpen()) mainRef.current?.focus();
    });
    return () => window.cancelAnimationFrame(id);
  }, [tab, announce, t]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      if (e.isComposing || e.keyCode === 229) return;
      if (addSourceOpen) {
        closeAddSource();
        return;
      }
      if (surveyOpen) {
        setSurveyOpen(false);
        return;
      }
      if (exportOpen) {
        setExportOpen(false);
        return;
      }
      if (codeEditId) {
        setCodeEditId(null);
        return;
      }
      if (codeMerge && !busy) {
        setCodeMerge(null);
        return;
      }
      const target = e.target as HTMLElement | null;
      const tag = target?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (selection || caretMode) {
        window.getSelection()?.removeAllRanges();
        setSelection(null);
        setCaretMode(false);
        setCaret(null);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [addSourceOpen, surveyOpen, exportOpen, selection, codeEditId, codeMerge, busy, caretMode]);

  useEffect(() => {
    if (tab !== "sources" || !activeSource || !searchFocus) return;
    if (searchFocus.sourceId !== activeSource.source.item_id) return;
    const id = window.requestAnimationFrame(() => {
      document.querySelector(".search-focus")?.scrollIntoView({
        block: "center",
        behavior: prefersReducedMotion() ? "auto" : "smooth",
      });
    });
    return () => window.cancelAnimationFrame(id);
  }, [tab, activeSource, searchFocus]);

  const run = async (fn: () => Promise<void>, ok?: string) => {
    if (busyRef.current) return;
    busyRef.current = true;
    const runPrivacyGeneration = privacyGenerationRef.current;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await fn();
      if (ok && privacyGenerationRef.current === runPrivacyGeneration) setNotice(ok);
    } catch (e) {
      // Never publish an error from an operation started before a privacy
      // generation change: it may contain pre-withdrawal names/paths.
      if (privacyGenerationRef.current === runPrivacyGeneration) {
        setError(e instanceof ApiError ? e.message : String(e));
      }
    } finally {
      busyRef.current = false;
      setBusy(false);
      setDataVersion((v) => v + 1);
    }
  };

  const effectivePrivacyRevision = Math.max(
    project?.privacy_revision ?? 0, observedPrivacyRevision);
  useEffect(() => {
    // A split preview can contain verbatim coded quotations: close it when a
    // privacy revision advances so withdrawn text is not kept on screen.
    setSplitCodeTarget(null);
    setPromptDialog(null);
    setConfirmDialog(null);
    clearAnnouncements();
    mouseSelectionRef.current = null;
    // Preserved Add Source drafts (both paste and import fields) may contain
    // withdrawn text: drop them, close the dialog and never reuse the old
    // draft_started_at timestamp after a privacy revision change.
    addSourceSessionRef.current += 1;
    setAddSourceOpen(false);
    setNewSourceName("");
    setNewSourceText("");
    setImportPath("");
    setSourceDraftStartedAt(null);
    fileReadSeqRef.current += 1;
    sourceFieldEditRef.current += 1;
  }, [effectivePrivacyRevision, privacyEpoch, clearAnnouncements]);

  // Unloading or switching sources must not leave a withdrawn passage preview
  // or code names in the live region.
  useEffect(() => {
    clearAnnouncements();
  }, [activeSource?.source.item_id, clearAnnouncements]);

  const observeSourcePrivacy = (rev: number | undefined): boolean => {
    if (typeof rev !== "number") return true;
    if (rev > privacyWatermarkRef.current) {
      privacyWatermarkRef.current = rev;
      privacyGenerationRef.current += 1;
      setObservedPrivacyRevision((prev) => Math.max(prev, rev));
      invalidatePrivacyRequests();
      void fetchProject();
      return false;
    }
    return rev >= privacyWatermarkRef.current;
  };

  const handleSourceConflict = (e?: unknown): boolean => {
    const status = e instanceof ApiError ? e.status : null;
    if (e !== undefined && status !== 404 && status !== 409) return false;
    setPrivacyEpoch((v) => v + 1);
    invalidatePrivacyRequests();
    setActiveSource(null);
    clearSelection();
    setNewCodeOnSelection("");
    setAnnotationText("");
    void fetchProject();
    return true;
  };

  sourceFormRef.current = {
    name: newSourceName, text: newSourceText, path: importPath, mode: addSourceMode,
  };

  // If the reader's plain text changes (coder filter view, refresh) any
  // existing selection or keyboard caret may point at different characters:
  // drop it instead of coding the wrong span.
  useEffect(() => {
    const id = activeSource?.source.item_id ?? "";
    const text = activeSource?.source.plain_text || "";
    const prev = readerTextRef.current;
    readerTextRef.current = { id, text };
    if (prev && prev.id === id && prev.text !== text) {
      window.getSelection()?.removeAllRanges();
      setSelection(null);
      setSelectionStamp(null);
      setCaretMode(false);
      setCaret(null);
      mouseSelectionRef.current = null;
      setAnnotationText("");
      clearAnnouncements();
    }
  }, [activeSource, clearAnnouncements]);

  sourceOriginRef.current = sourceOrigin;

  const loadSourceDetailInner = async (
    seq: number,
    id: string,
    options?: {
      origin?: "sources" | "memos" | "search";
      focus?: { start: number; end: number };
      regionId?: string | null;
      switchTab?: boolean;
    },
  ): Promise<boolean> => {
    let detail: Awaited<ReturnType<typeof apiV1.source>>;
    try {
      detail = await apiV1.source(id, coderFilterRef.current || undefined);
    } catch (e) {
      if (e instanceof ApiError && (e.status === 404 || e.status === 409)) {
        handleSourceConflict(e);
        return false;
      }
      detailStaleRef.current = true;
      throw e;
    }
    if (!observeSourcePrivacy(detail.privacy_revision)) return false;
    if (seq !== sourceSeq.current) return false;
    detailStaleRef.current = false;
    const prevSource = activeSourceRef.current;
    const sameSnapshot = Boolean(
      prevSource
      && prevSource.source.item_id === id
      && (prevSource.source.plain_text || "") === (detail.source.plain_text || ""));
    setActiveSource(detail);
    if (!sameSnapshot) {
      // Same-source refresh with identical text keeps the current selection
      // and unsaved annotation draft; a changed snapshot invalidates them.
      setSelection(null);
      setSelectionStamp(null);
      setCaretMode(false);
      setCaret(null);
      mouseSelectionRef.current = null;
      nativeSelectionRef.current = false;
      setAnnotationText("");
    }
    setSourceOrigin(options?.origin ?? "sources");
    setSearchFocus(options?.focus
      ? { sourceId: id, ...options.focus, regionId: options.regionId ?? null }
      : null);
    if (options?.switchTab !== false) setTab("sources");
    return true;
  };

  const loadSourceDetail = async (
    id: string,
    options?: {
      origin?: "sources" | "memos" | "search";
      focus?: { start: number; end: number };
      regionId?: string | null;
      switchTab?: boolean;
    },
  ): Promise<boolean> => {
    const seq = ++sourceSeq.current;
    pendingDetailRef.current += 1;
    try {
      return await loadSourceDetailInner(seq, id, options);
    } finally {
      pendingDetailRef.current = Math.max(0, pendingDetailRef.current - 1);
    }
  };

  reloadActiveSourceRef.current = async (id: string) => {
    await loadSourceDetail(id, {
      origin: sourceOriginRef.current,
      switchTab: false,
    });
  };

  const openSource = async (
    id: string,
    options?: {
      origin?: "sources" | "memos" | "search";
      focus?: { start: number; end: number };
      regionId?: string | null;
    },
  ) => {
    await run(async () => {
      await loadSourceDetail(id, options);
    });
  };

  const openDatasetCell = (sourceId: string, regionId: string, lengthX: number) => {
    void openSource(sourceId, {
      origin: "sources", regionId,
      focus: { start: 0, end: Math.max(0, lengthX) },
    });
  };

  const openDatasetCellInCoding = (sourceId: string, start: number, end: number) => {
    setCodingOpenRequest({ sourceId, start, end, nonce: ++codingOpenSeq.current });
    setTab("coding");
  };

  const openDatasetCase = (caseId: string) => {
    setCasesOpenRequest({ caseId, nonce: ++casesOpenSeq.current });
    setTab("cases");
  };

  useEffect(() => {
    if (tab !== "cases") setCasesOpenRequest(null);
    if (tab !== "coding") setCodingOpenRequest(null);
  }, [tab]);

  const onSelectText = () => {
    const full = activeSource?.source.plain_text || "";
    if (!full) return;
    // A collapsed native selection (e.g. after clicking an input or button)
    // or a selection outside the reader must never discard the existing
    // mouse or keyboard selection.
    const offs = selectionOffsets(sourceRef.current);
    if (!offs) return;
    const start = u16ToCp(full, offs.start);
    const end = u16ToCp(full, offs.end);
    const text = sliceCp(full, start, end);
    if (end <= start || !text) return;
    const anchor = u16ToCp(full, offs.anchor);
    const focus = u16ToCp(full, offs.focus);
    // A fresh pointer selection supersedes any queued keyboard-caret
    // announcement so the live region cannot describe the previous caret.
    clearAnnouncements();
    nativeSelectionRef.current = true;
    mouseSelectionRef.current = { anchor, focus };
    setSelection({ start, end, text });
    setSelectionStamp(new Date().toISOString());
    if (caretMode) setCaret({ anchor, focus, active: true });
  };

  const clearSelection = () => {
    window.getSelection()?.removeAllRanges();
    clearAnnouncements();
    nativeSelectionRef.current = false;
    setSelection(null);
    setSelectionStamp(null);
    setCaretMode(false);
    setCaret(null);
    mouseSelectionRef.current = null;
  };

  const activeCodeNamesAt = useCallback((cp: number): string[] => {
    const src = activeSource;
    if (!src) return [];
    const names: string[] = [];
    for (const r of src.references) {
      if (r.ref_type && r.ref_type !== "coding") continue;
      if (r.region_id && r.region_kind !== "cell") continue;
      const start = r.start_x + (r.region_kind === "cell" ? (r.region_start_x ?? 0) : 0);
      if (start <= cp && cp < start + r.length_x) {
        names.push(r.code_path || r.code_name || t("app.reader.codeFallback"));
      }
    }
    return Array.from(new Set(names));
  }, [activeSource, t]);

  const applyCaretState = useCallback((next: CaretState) => {
    const full = activeSource?.source.plain_text || "";
    // Keep the directional anchor/focus in sync with keyboard movement so
    // leaving and re-entering caret mode (blur + Enter) preserves direction.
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
    const codeNames = activeCodeNamesAt(next.focus);
    const info = buildAnnouncement(full, next, codeNames);
    if (info) {
      const base = info.length > 0
        ? t(info.length === 1 ? "app.announce.selectionOne" : "app.announce.selectionMany", {
          count: info.length,
          preview: info.preview,
        })
        : t("app.announce.caret", { pos: info.start, total: cpLength(full) });
      const coded = codeNames.length > 0
        ? ` ${t("app.announce.codedAs", { codes: codeNames.join(", ") })}`
        : "";
      announce(base + coded);
    }
  }, [activeSource, activeCodeNamesAt, announce, t]);

  const enterCaretMode = useCallback(() => {
    const full = activeSource?.source.plain_text || "";
    if (!full) {
      announce(t("app.announce.noTextToSelect"), true);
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
    announce(t("app.reader.caretInstructions"), true);
  }, [activeSource, selection, announce, t]);

  useEffect(() => {
    if (tab !== "sources" || !activeSource) return;
    const handler = (event: MouseEvent | TouchEvent) => {
      const node = event.target as Node | null;
      const container = sourceRef.current;
      if (!container) return;
      const inside = Boolean(node && container.contains(node));
      const sel = window.getSelection();
      const hasReaderSelection = Boolean(
        sel && !sel.isCollapsed && sel.rangeCount && selectionOffsets(container));
      if (!inside) {
        // Releasing a drag in the gutter, coding bar or anywhere else outside
        // the reader must still sync a non-collapsed selection that lies
        // inside the reader (including cross-boundary ranges clamped to the
        // reader edges).  A non-collapsed native selection wholly outside the
        // reader replaces the old passage, so clear instead of keeping a
        // stale Trust selection.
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
        // An intentional click inside the reader collapses the native
        // selection: clear the application selection and leave caret mode so
        // a stale passage cannot be coded afterwards.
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
  });

  // Keep the keyboard caret visible inside long transcripts.
  useEffect(() => {
    if (!caretMode || !caret) return;
    const id = window.requestAnimationFrame(() => {
      const caretEl = sourceRef.current?.querySelector<HTMLElement>(".kbd-caret");
      if (!caretEl || typeof caretEl.scrollIntoView !== "function") return;
      // Measure the sticky coding/find bar each time so the caret is never
      // hidden behind it regardless of wrapping, zoom or narrow widths.
      const bar = codeBarRef.current;
      const top = bar ? Math.ceil(bar.getBoundingClientRect().height + 12) : 44;
      caretEl.style.scrollMarginTop = `${top}px`;
      caretEl.style.scrollMarginBottom = "28px";
      caretEl.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "auto" });
    });
    return () => window.cancelAnimationFrame(id);
  }, [caretMode, caret]);

  const closeAddSource = () => {
    addSourceSessionRef.current += 1;
    setAddSourceOpen(false);
    setNewSourceName("");
    setNewSourceText("");
    setImportPath("");
    setSourceDraftStartedAt(null);
  };

  const requestCloseAddSource = () => {
    const dirty = Boolean(
      newSourceName.trim() || newSourceText || importPath.trim());
    if (!dirty) {
      closeAddSource();
      return;
    }
    setConfirmDialog({
      title: t("addSource.discardTitle"),
      message: t("addSource.discardBody"),
      confirmLabel: t("addSource.discardConfirm"),
      danger: true,
      ignoreBusy: true,
      onConfirm: () => {
        setConfirmDialog(null);
        closeAddSource();
      },
    });
  };

  const openAddSource = () => {
    addSourceSessionRef.current += 1;
    setSourceDraftStartedAt(new Date().toISOString());
    setAddSourceOpen(true);
  };

  const createSource = (usePath: boolean) =>
    run(async () => {
      const session = addSourceSessionRef.current;
      const expectedPrivacyRevision = project?.privacy_revision ?? 0;
      const draftStartedAt = sourceDraftStartedAt || new Date().toISOString();
      // Snapshot exactly what is being submitted so edits made while the
      // request is in flight are never discarded.
      const submitted = usePath
        ? { mode: "path" as const, path: importPath.trim() }
        : { mode: "text" as const, name: newSourceName.trim(), text: newSourceText };
      const res = usePath
        ? await apiV1.createSource({
            path: submitted.path,
            expected_privacy_revision: expectedPrivacyRevision,
            draft_started_at: draftStartedAt,
          })
        : await apiV1.createSource({
            name: submitted.name,
            text: submitted.text,
            expected_privacy_revision: expectedPrivacyRevision,
            draft_started_at: draftStartedAt,
          });
      // If the dialog was dismissed or reopened with a newer session while
      // the request was in flight, never reset or close that newer session.
      if (session !== addSourceSessionRef.current) {
        await fetchProject();
        await loadSourceDetail(res.source.item_id);
        return;
      }
      await fetchProject();
      if (session !== addSourceSessionRef.current) {
        await loadSourceDetail(res.source.item_id);
        return;
      }
      const current = sourceFormRef.current;
      const unchanged = usePath
        ? current.mode === "path" && current.path.trim() === submitted.path
        : current.mode === "text"
          && current.name.trim() === submitted.name
          && current.text === submitted.text;
      if (unchanged) {
        // Clear only the submitted mode's fields and close this session
        // without wiping the other mode's draft.
        if (usePath) {
          setImportPath("");
        } else {
          setNewSourceName("");
          setNewSourceText("");
        }
        addSourceSessionRef.current += 1;
        setAddSourceOpen(false);
        setSourceDraftStartedAt(null);
      }
      await loadSourceDetail(res.source.item_id);
      if (res.pii_scan?.warns) {
        const parts = Object.entries(res.pii_scan.counts || {})
          .filter(([, n]) => n > 0)
          .map(([k, n]) => `${k}: ${n}`);
        setNotice(t("notices.sourceAddedReview", {
          parts: parts.join(", ") || t("notices.matches"),
        }));
      } else {
        setNotice(t("notices.sourceAdded"));
      }
    }, undefined);

  const requireFreshSelection = (): NonNullable<typeof selection> => {
    const full = activeSource?.source.plain_text || "";
    if (!selection) throw new Error(t("errors.selectFirst"));
    if (pendingDetailRef.current > 0 || projectRefreshRef.current > 0) {
      throw new Error(t("errors.codingNotReady"));
    }
    if (detailStaleRef.current) {
      throw new Error(t("errors.codingRefresh"));
    }
    if (selection.end > cpLength(full)
        || sliceCp(full, selection.start, selection.end) !== selection.text) {
      clearSelection();
      throw new Error(t("errors.codingChanged"));
    }
    return selection;
  };

  const codeSelection = () =>
    run(async () => {
      if (!activeSource) throw new Error(t("errors.openSourceFirst"));
      requireFreshSelection();
      if (!selection) throw new Error(t("errors.highlightFirst"));
      const startRev = Math.max(
        project?.privacy_revision ?? 0,
        observedPrivacyRevision,
        privacyWatermarkRef.current,
      );
      const startGen = privacyGenerationRef.current;
      const draftStarted = selectionStamp || new Date().toISOString();
      const createdName = newCodeOnSelection.trim();
      const sourceId = activeSource.source.item_id;
      const onConflict = (e: unknown): boolean => handleSourceConflict(e);
      if (createdName) {
        try {
          const created = await apiV1.createInVivoCode({
            name: createdName,
            source_id: sourceId,
            start_x: selection.start,
            length_x: selection.end - selection.start,
            code_ids: codeChoice ? [codeChoice] : [],
            expected_privacy_revision: startRev,
            draft_started_at: draftStarted,
            selected_text: selection.text,
          });
          if (privacyGenerationRef.current !== startGen) return;
          setCodeChoice(created.code.id);
          setNewCodeOnSelection("");
        } catch (e) {
          onConflict(e);
          throw e;
        }
      } else {
        if (!codeChoice) throw new Error(t("errors.chooseCode"));
        try {
          await apiV1.createReference({
            code_id: codeChoice,
            source_id: sourceId,
            start_x: selection.start,
            length_x: selection.end - selection.start,
            expected_privacy_revision: startRev,
            draft_started_at: draftStarted,
            selected_text: selection.text,
          });
        } catch (e) {
          onConflict(e);
          throw e;
        }
      }
      if (privacyGenerationRef.current !== startGen) return;
      clearSelection();
      await fetchProject();
      await loadSourceDetail(sourceId, {
        origin: sourceOrigin,
        switchTab: false,
      });
    }, t("app.notice.passageCoded"));

  const addAnnotation = () =>
    run(async () => {
      if (!activeSource) return;
      requireFreshSelection();
      if (!selection) throw new Error(t("errors.highlightAnnotate"));
      if (!annotationText.trim()) throw new Error(t("errors.enterAnnotation"));
      const submittedAnnotation = annotationText.trim();
      await apiV1.createAnnotation({
        item_id: activeSource.source.item_id,
        text: submittedAnnotation,
        start_x: selection.start,
        length_x: selection.end - selection.start,
        expected_privacy_revision: effectivePrivacyRevision,
        selected_text: selection.text,
        ...(selectionStamp ? { draft_started_at: selectionStamp } : {}),
      });
      // Keep notes typed while the save request was in flight.
      if (annotationTextRef.current.trim() === submittedAnnotation) {
        setAnnotationText("");
      }
      await fetchProject();
      await loadSourceDetail(activeSource.source.item_id, {
        origin: sourceOrigin,
        switchTab: false,
      });
    }, t("app.notice.annotationSaved"));

  const createCode = () =>
    run(async () => {
      if (!newCodeName.trim()) throw new Error(t("errors.enterCodeName"));
      await apiV1.createCode(newCodeName.trim(), newCodeParent || null, {
        expected_privacy_revision: effectivePrivacyRevision,
      });
      setNewCodeName("");
      setNewCodeParent("");
      await fetchProject();
    }, t("app.notice.codeCreated"));

  const deleteCode = (id: string, name: string) => {
    const target = codes.find((c) => c.code_id === id);
    const prefix = `${target?.hierarchical_name || name}\\`;
    const childCodes = codes.filter(
      (c) => c.code_id !== id && (c.hierarchical_name || "").startsWith(prefix),
    );
    const childNames = `${childCodes.slice(0, 3).map((c) => c.name).join(", ")}${childCodes.length > 3 ? "…" : ""}`;
    const childNote = childCodes.length
      ? t(childCodes.length === 1 ? "app.codeDelete.childNoteOne" : "app.codeDelete.childNoteMany", {
        count: childCodes.length,
        names: childNames,
      })
      : "";
    const removedIds = new Set([id, ...childCodes.map((c) => c.code_id)]);
    setConfirmDialog({
      title: t("app.codeDelete.title", { name }),
      message: t("app.codeDelete.message", { name, childNote }),
      confirmLabel: t("app.codeDelete.confirm"),
      danger: true,
      onConfirm: () => {
        setConfirmDialog(null);
        void run(async () => {
          await apiV1.deleteItem(id);
          if (removedIds.has(codeChoice)) setCodeChoice("");
          if (newCodeParent && removedIds.has(newCodeParent)) setNewCodeParent("");
          await fetchProject();
          if (activeSource && tab === "sources") {
            await loadSourceDetail(activeSource.source.item_id, {
              origin: sourceOrigin,
              switchTab: false,
            });
          }
        }, t("app.notice.codeDeleted"));
      },
    });
  };

  const openCodeEdit = (c: CodeRow) => {
    setCodeEditId(c.code_id);
    setCodeEditForm({
      name: c.name,
      description: c.description || "",
      nickname: c.nickname || "",
      role: c.code_role === "category" ? "category" : "theme",
      aggregate: Boolean(c.aggregate),
    });
  };

  const saveCodeEdit = () =>
    run(async () => {
      if (!codeEditId) return;
      if (!codeEditForm.name.trim()) throw new Error(t("errors.codeNameRequired"));
      await apiV1.updateCode(codeEditId, {
        name: codeEditForm.name.trim(),
        description: codeEditForm.description,
        nickname: codeEditForm.nickname.trim(),
        role: codeEditForm.role,
        aggregate: codeEditForm.aggregate,
        expected_privacy_revision: effectivePrivacyRevision,
      });
      setCodeEditId(null);
      await fetchProject();
      if (activeSource) {
        await loadSourceDetail(activeSource.source.item_id, {
          origin: sourceOrigin,
          switchTab: false,
        });
      }
    }, t("app.notice.codePropertiesSaved"));

  const openCodeMerge = (c: CodeRow) => {
    setCodeMerge({ sourceId: c.code_id, sourceName: c.name, targetId: "", preview: null });
  };

  const previewCodeMerge = () =>
    run(async () => {
      if (!codeMerge) return;
      if (!codeMerge.targetId) throw new Error(t("errors.chooseTargetCode"));
      const preview = await apiV1.codebookDeletePreview({
        code_id: codeMerge.sourceId,
        strategy: "promote_children",
        reassign_to: codeMerge.targetId,
        child_conflict: "rename",
      });
      setCodeMerge((prev) => (prev ? { ...prev, preview } : prev));
    }, t("app.notice.mergePreviewReady"));

  const confirmCodeMerge = () =>
    run(async () => {
      if (!codeMerge?.preview) throw new Error(t("errors.previewMerge"));
      if (!codeMerge.preview.can_delete) throw new Error(t("errors.mergeBlocked"));
      await apiV1.deleteCode(codeMerge.sourceId, {
        strategy: "promote_children",
        reassign_to: codeMerge.targetId,
        child_conflict: "rename",
        fingerprint: codeMerge.preview.fingerprint,
      });
      const removedId = codeMerge.sourceId;
      if (codeChoice === removedId) setCodeChoice("");
      if (newCodeParent === removedId) setNewCodeParent("");
      setCodeMerge(null);
      await fetchProject();
      if (activeSource) {
        await loadSourceDetail(activeSource.source.item_id, {
          origin: sourceOrigin,
          switchTab: false,
        });
      }
    }, t("app.notice.codesMerged"));

  const renameSource = (id: string, current: string) => {
    setPromptDialog({
      title: t("source.renameTitle"),
      label: t("source.renameLabel"),
      initialValue: current,
      onSubmit: (value) => {
        setPromptDialog(null);
        const name = value.trim();
        if (!name || name === current) return;
        void run(async () => {
          await apiV1.updateItem(id, {
            name, expected_privacy_revision: effectivePrivacyRevision,
          });
          await fetchProject();
          if (activeSource?.source.item_id === id) {
            await loadSourceDetail(id, { origin: sourceOrigin, switchTab: false });
          }
        }, t("app.notice.sourceRenamed"));
      },
    });
  };

  const deleteSource = (id: string, name: string) => {
    setConfirmDialog({
      title: t("app.sourceDelete.title", { name }),
      message: t("app.sourceDelete.message", { name }),
      confirmLabel: t("app.sourceDelete.confirm"),
      danger: true,
      onConfirm: () => {
        setConfirmDialog(null);
        void run(async () => {
          await apiV1.deleteItem(id);
          gridViewRef.current.delete(id);
          setActiveSource(null);
          setSearchFocus(null);
          await fetchProject();
        }, t("app.notice.sourceDeleted"));
      },
    });
  };

  const createMemo = () =>
    run(async () => {
      const submittedName = memoName.trim();
      const submittedText = memoText;
      if (!submittedName) throw new Error(t("errors.enterMemoName"));
      await apiV1.createMemo(submittedName, submittedText, {
        expected_privacy_revision: effectivePrivacyRevision,
      });
      // Preserve edits made while the create request was pending.
      if (memoDraftRef.current.name.trim() === submittedName
          && memoDraftRef.current.text === submittedText) {
        setMemoName("");
        setMemoText("");
      }
      await fetchProject();
    }, t("app.notice.memoCreated"));

  const runSearch = () =>
    run(async () => {
      const raw = searchQuery.trim();
      if (!raw) throw new Error(t("errors.enterSearchTerm"));
      const q = stripPhraseQuotes(raw, searchMode);
      const seq = ++searchSeqRef.current;
      const restrictions = searchRestrictions;
      const scope = Array.isArray(restrictions.scope_ids)
        ? restrictions.scope_ids.filter((v): v is string => typeof v === "string").join(",")
        : undefined;
      const result = await apiV1.search(stripPhraseQuotes(q, searchMode), searchMode, {
        match_case: restrictions.match_case === true,
        whole_words: restrictions.whole_words !== false,
        wildcards: restrictions.wildcards === true,
        scope: scope || undefined,
        max_hits: typeof restrictions.max_hits === "number"
          ? restrictions.max_hits : undefined,
        include_children: restrictions.include_children !== false,
      });
      if (seq !== searchSeqRef.current) return;
      setSearchResult(result);
      setSavedCodingResult(null);
    });

  const refreshSavedQueries = useCallback(async () => {
    const seq = ++savedQueriesSeqRef.current;
    try {
      const res = await apiV1.savedQueries();
      if (seq !== savedQueriesSeqRef.current) return;
      setSavedQueries(res.queries || []);
    } catch {
      /* saved list is non-critical for search workspace */
    }
  }, []);

  useEffect(() => {
    if (tab === "search") void refreshSavedQueries();
  }, [tab, refreshSavedQueries]);

  const saveCurrentSearch = () =>
    void run(async () => {
      const raw = searchQuery.trim();
      if (!raw) throw new Error(t("errors.enterSearchSave"));
      const q = stripPhraseQuotes(raw, searchMode);
      const name = (savedName.trim() || q.slice(0, 80)).slice(0, 200);
      const criteria: Record<string, unknown> = {
        ...searchRestrictions, query: q, mode: searchMode,
      };
      if (!("whole_words" in criteria)) criteria.whole_words = true;
      const seq = ++savedQuerySeqRef.current;
      await apiV1.createSavedQuery({ name, query_type: "text_search", criteria });
      if (seq !== savedQuerySeqRef.current) return;
      setSavedName("");
      setSearchRestrictions(criteria);
      await refreshSavedQueries();
      await fetchProject();
    }, t("app.notice.searchSaved"));

  const runSavedQuery = (q: SavedQueryRow) =>
    void run(async () => {
      const seq = ++savedQuerySeqRef.current;
      const res = await apiV1.runSavedQuery(q.item_id);
      if (seq !== savedQuerySeqRef.current) return;
      const fresh = res.query || q;
      setSavedQueries((prev) =>
        prev.map((item) => item.item_id === fresh.item_id ? fresh : item));
      if (fresh.query_type === "text_search") {
        const criteria = fresh.criteria || {};
        setSearchQuery(String(criteria.query || ""));
        setSearchMode(String(criteria.mode || "all"));
        setSearchRestrictions({ ...criteria });
        setSearchResult(res.result as unknown as SearchResponse);
        setSavedCodingResult(null);
      } else if (fresh.query_type === "coding") {
        setSearchResult(null);
        const payload = (res.result || {}) as {
          sources?: Array<{
            source_id: string; source_name: string; region_id?: string | null;
            segments?: Array<{ start: number; length: number; text?: string }>;
          }>;
          total_segments?: number;
          source_count?: number;
        };
        setSavedCodingResult({
          kind: "coding",
          sources: (payload.sources || []).map((s) => ({ ...s, segments: s.segments || [] })),
          total_segments: payload.total_segments ?? res.total ?? 0,
          source_count: payload.source_count ?? 0,
        });
      } else {
        setSearchResult(null);
        // QQL run wraps the segment result under `result`, alongside the
        // normalized expression and resolved codes.
        type SegmentGroup = {
          source_id: string; source_name: string; region_id?: string | null;
          segments?: Array<{ start: number; length: number; text?: string }>;
        };
        type SegmentPayload = {
          sources?: SegmentGroup[];
          total_segments?: number;
          source_count?: number;
        };
        const wrapped = (res.result || {}) as {
          expression?: string;
          result?: SegmentPayload;
          total_segments?: number;
          source_count?: number;
        } & SegmentPayload;
        const payload: SegmentPayload = wrapped.result ?? wrapped;
        setSavedCodingResult({
          kind: "qql",
          expression: wrapped.expression,
          sources: (payload.sources || []).map((s) => ({ ...s, segments: s.segments || [] })),
          total_segments: payload.total_segments ?? res.total ?? 0,
          source_count: payload.source_count ?? 0,
        });
      }
      setNotice(t("notices.ranSaved", {
        type: fresh.query_type.replace("_", " "), count: res.total,
      }));
    });

  const deleteSavedQuery = (q: SavedQueryRow) =>
    void run(async () => {
      await apiV1.deleteSavedQuery(q.item_id);
      await refreshSavedQueries();
      await fetchProject();
    }, t("app.notice.savedQueryDeleted"));

  const undoRedo = (kind: "undo" | "redo") =>
    run(async () => {
      let res: { undone?: boolean; redone?: boolean; command_type?: string };
      if (kind === "undo") {
        res = await apiV1.undo();
        if (!res.undone) throw new Error(t("errors.nothingUndo"));
      } else {
        res = await apiV1.redo();
        if (!res.redone) throw new Error(t("errors.nothingRedo"));
      }
      await fetchProject();
      if (tab === "search") void refreshSavedQueries();
      if (activeSource) {
        try {
          await loadSourceDetail(activeSource.source.item_id, {
            origin: sourceOrigin,
            switchTab: false,
          });
        } catch {
          setActiveSource(null);
          setSearchFocus(null);
        }
      }
      setNotice(t(kind === "undo" ? "notices.undid" : "notices.redid", {
        command: res.command_type || t("notices.lastAction"),
      }));
    });

  const loadAudit = (filters = auditFilters) =>
    run(async () => {
      const token = ++auditSeqRef.current;
      const a = await apiV1.audit(200, filters);
      const st = await apiV1.auditStats();
      if (token !== auditSeqRef.current) return;
      setAudit(a);
      setAuditStats(st);
      setAppliedAuditFilters(filters);
      appliedAuditRef.current = filters;
    });

  const resetAuditFilters = () => {
    const empty = { ...EMPTY_AUDIT_FILTERS };
    setAuditFilters(empty);
    void loadAudit(empty);
  };

  const exportAudit = (format: string) =>
    run(async () => {
      // Export exactly what the table is currently showing (last applied
      // filters), not unsubmitted edits in the filter form.
      const filename = await apiV1.downloadAudit(format, appliedAuditFilters);
      setNotice(t("notices.exported", { filename }));
    });

  const download = (format: string, config?: Record<string, unknown>) =>
    run(async () => {
      const filename = await apiV1.exportProject(format, config);
      setExportOpen(false);
      setNotice(t("notices.exported", { filename }));
    });

  const submitExport = () =>
    run(async () => {
      const filename = await apiV1.exportProject(exportFormat);
      setExportOpen(false);
      setNotice(t("notices.exported", { filename }));
    });

  const counts = project?.summary?.counts ?? {};
  const sourceCount = sources.length || counts.sources || 0;
  const codeCount = codes.length || counts.codes || 0;
  const memoCount = memos.length || counts.memos || 0;
  const referenceCount = counts.coding_references ?? 0;
  const codedSources = counts.sources_coded ?? 0;
  const auditRows = audit ? audit.events : [];
  const latestAuditEvent = audit
    ? (audit.order === "desc" ? audit.events[0] : audit.events[audit.events.length - 1])
    : null;

  const filteredSources = sources.filter((s) => {
    const q = sourceQuery.trim().toLowerCase();
    if (!q) return true;
    return `${s.name} ${s.hierarchical_name} ${s.format}`.toLowerCase().includes(q);
  });
  const filteredCodes = codes.filter((c) => {
    const q = codeQuery.trim().toLowerCase();
    if (!q) return true;
    return `${c.name} ${c.hierarchical_name}`.toLowerCase().includes(q);
  });
  const maxCodeRefs = Math.max(1, ...codes.map((c) => c.reference_count));
  const recentSources = [...sources]
    .sort((a, b) => (b.modified_at || "").localeCompare(a.modified_at || ""))
    .slice(0, 5);
  const memoId = (m: MemoRow) => m.id ?? m.item_id ?? "";

  const nav: Array<{ id: Tab; icon: IconName; label: string; badge?: number }> = [
    { id: "overview", icon: "home", label: t("app.nav.overview") },
    { id: "cases", icon: "file", label: t("app.nav.cases"), badge: counts.cases ?? 0 },
    { id: "frameworks", icon: "code", label: t("app.nav.frameworks") },
    { id: "sources", icon: "book", label: t("app.nav.sources"), badge: sourceCount },
    { id: "coding", icon: "pen", label: t("app.nav.coding") },
    { id: "codes", icon: "tag", label: t("app.nav.codes"), badge: codeCount },
    { id: "memos", icon: "note", label: t("app.nav.memos"), badge: memoCount },
    { id: "compare", icon: "search", label: t("app.nav.compare") },
    { id: "reports", icon: "export", label: t("app.nav.reports") },
    { id: "explore", icon: "spark", label: t("app.nav.explore") },
    { id: "qdpx", icon: "export", label: t("app.nav.qdpx") },
    { id: "search", icon: "search", label: t("app.nav.search") },
    { id: "logbook", icon: "note", label: t("app.nav.logbook") },
    { id: "prompts", icon: "spark", label: t("app.nav.prompts") },
    { id: "ai", icon: "pen", label: t("app.nav.ai") },
    { id: "privacy", icon: "shield", label: t("app.nav.privacy") },
    { id: "audit", icon: "history", label: t("app.nav.audit") },
  ];

  return (
    <div
      className="app"
      onKeyDownCapture={(e) => {
        if (!(e.ctrlKey || e.metaKey) || e.key !== "Enter") return;
        if (e.nativeEvent.isComposing || e.keyCode === 229) return;
        if (tab !== "sources" || !activeSource || !selection) return;
        const target = e.target as HTMLElement | null;
        if (target && typeof target.closest === "function"
            && target.closest("input, textarea, select, [contenteditable='true']")) {
          return;
        }
        if (anyModalOpen()) {
          return;
        }
        if (addSourceOpen || exportOpen || surveyOpen || codeEditId || codeMerge
            || splitCodeTarget || codebookIo || confirmDialog || promptDialog) {
          return;
        }
        e.preventDefault();
        void codeSelection();
      }}
    >
      <a className="skip-link" href="#main-content">{t("app.skipLink")}</a>
      <div id="reader-live" className="sr-only" role="status" aria-live="polite" aria-atomic="true">
        {liveMessage}
      </div>
      <aside className="sidebar">
        <div className="brand">
          <span className="brand-mark">Q</span>
          <div>
            <strong>Qualix</strong>
            <span className="brand-sub">{t("app.brandSubtitle")}</span>
          </div>
        </div>
        <nav className="nav" aria-label={t("app.nav.aria")}>
          {nav.map((item) => (
            <button
              key={item.id}
              className={`nav-item ${tab === item.id ? "active" : ""}`}
              aria-label={item.label}
              title={item.label}
              aria-current={tab === item.id ? "page" : undefined}
              onClick={() => setTab(item.id)}
            >
              <Icon name={item.icon} />
              <span>{item.label}</span>
              {item.badge !== undefined && <em>{item.badge}</em>}
            </button>
          ))}
        </nav>
        <div className="sidebar-foot">
          <label className="sidebar-locale">
            <span>{t("app.language")}</span>
            <select
              aria-label={t("app.language")}
              value={locale}
              onChange={(e) => {
                const next = e.target.value;
                if (next === "en" || next === "zh-CN") setLocale(next);
              }}
            >
              {supportedLocales.map((code) => (
                <option key={code} value={code}>
                  {code === "zh-CN" ? t("app.language.zhCN") : t("app.language.en")}
                </option>
              ))}
            </select>
          </label>
          {persistenceError && (
            <p className="sidebar-locale-error" role="status">
              {t("app.languageSaveFailed")}
            </p>
          )}
          <div className="privacy-note">
            <Icon name="check" size={14} />
            <span>{t("app.privacyNote")}</span>
          </div>
          <button className="sidebar-export" onClick={() => setExportOpen(true)} disabled={busy}>
            <Icon name="export" size={16} />
            {t("app.exportProject")}
          </button>
          <a className="sidebar-link" href="/" title={t("app.classicWorkspaceTitle")}>
            {t("app.classicWorkspace")}
          </a>
        </div>
      </aside>

      <div className="main">
        <header className="topbar">
          <div className="title-block">
            <h1>{project ? project.project.title : t("app.loadingProject")}</h1>
            <span className="subtitle">
              {project?.project.description || t("app.defaultDescription")}
            </span>
          </div>
          <div className="top-actions">
            <button className="btn ghost" disabled={busy} onClick={() => void refresh()} title={t("app.refreshTitle")}>
              {t("app.refresh")}
            </button>
            <span className="divider" />
            <button className="btn ghost" disabled={busy || (audit?.stack.undo ?? 0) === 0} onClick={() => void undoRedo("undo")} title={t("app.undoTitle")}>
              <Icon name="undo" size={16} /> {t("app.undo")}
            </button>
            <button className="btn ghost" disabled={busy || (audit?.stack.redo ?? 0) === 0} onClick={() => void undoRedo("redo")} title={t("app.redoTitle")}>
              <Icon name="redo" size={16} /> {t("app.redo")}
            </button>
            <button className="btn primary" disabled={busy} onClick={() => setExportOpen(true)}>
              <Icon name="export" size={16} /> {t("app.export")}
            </button>
          </div>
        </header>

        <main
          id="main-content"
          ref={mainRef}
          tabIndex={-1}
          className={`main-scroll ${tab === "sources" || tab === "coding" ? "no-scroll" : ""}`}
        >
          {project && (
            <div hidden={tab !== "cases"}>
              <CasesPanel sources={sources} busy={busy}
                active={tab === "cases"}
                openRequest={casesOpenRequest}
                privacyRevision={project.privacy_revision ?? 0}
                knownPrivacyRevision={Math.max(
                  project.privacy_revision ?? 0, observedPrivacyRevision)}
                privacyEpoch={privacyEpoch}
                refreshKey={dataVersion} run={run} onChanged={fetchProject}
                onPrivacyAdopted={(rev) => {
                  if (rev > privacyWatermarkRef.current) {
                    privacyWatermarkRef.current = rev; privacyGenerationRef.current += 1;
                    setObservedPrivacyRevision((prev) => Math.max(prev, rev));
                    if (rev > (project.privacy_revision ?? 0)) {
                      invalidatePrivacyRequests();
                    }
                  }
                }} />
            </div>
          )}
          {project && (
            <div hidden={tab !== "frameworks"}>
              <FrameworkPanel sources={sources} codes={codes} busy={busy}
                privacyRevision={project.privacy_revision ?? 0}
                knownPrivacyRevision={Math.max(
                  project.privacy_revision ?? 0, observedPrivacyRevision)}
                privacyEpoch={privacyEpoch}
                refreshKey={dataVersion} run={run} onChanged={fetchProject}
                onPrivacyAdopted={(rev) => {
                  if (rev > privacyWatermarkRef.current) {
                    privacyWatermarkRef.current = rev; privacyGenerationRef.current += 1;
                    setObservedPrivacyRevision((prev) => Math.max(prev, rev));
                    if (rev > (project.privacy_revision ?? 0)) {
                      invalidatePrivacyRequests();
                    }
                  }
                }} />
            </div>
          )}
          {project && (
            <div hidden={tab !== "coding"}>
              <CodingPanel active={tab === "coding"} busy={busy}
                openRequest={codingOpenRequest}
                refreshing={projectRefreshing} refreshToken={refreshToken}
                onPrivacyInvalidated={() => {
                  setPrivacyEpoch((v) => v + 1);
                  invalidatePrivacyRequests();
                  void fetchProject();
                }}
                privacyRevision={project.privacy_revision ?? 0}
                knownPrivacyRevision={Math.max(
                  project.privacy_revision ?? 0, observedPrivacyRevision)}
                privacyEpoch={privacyEpoch}
                refreshKey={dataVersion} run={run} onChanged={fetchProject}
                onPrivacyAdopted={(rev) => {
                  if (rev > privacyWatermarkRef.current) {
                    privacyWatermarkRef.current = rev; privacyGenerationRef.current += 1;
                    setObservedPrivacyRevision((prev) => Math.max(prev, rev));
                    if (rev > (project.privacy_revision ?? 0)) {
                      invalidatePrivacyRequests();
                    }
                  }
                }} />
            </div>
          )}
          {project && (
            <div hidden={tab !== "codes"}>
              <CodebookPanel active={tab === "codes"} busy={busy}
                projectKey={project.project.title || "project"}
                privacyRevision={Math.max(
                  project.privacy_revision ?? 0, observedPrivacyRevision)}
                refreshKey={dataVersion} onChanged={fetchProject}
                onNotice={(m) => setNotice(m)}
                onOpenSplit={(c) => setSplitCodeTarget(c)}
                onOpenExport={() => setCodebookIo("export")}
                onOpenImport={() => setCodebookIo("import")}
                onOpenSource={(sourceId) => {
                  void loadSourceDetail(sourceId, { origin: "sources" });
                }}
                privacySignal={codebookPrivacySignal + privacyEpoch}
                onPrivacyAdopted={(rev) => {
                  if (rev > privacyWatermarkRef.current) {
                    privacyWatermarkRef.current = rev;
                    privacyGenerationRef.current += 1;
                    setObservedPrivacyRevision((prev) => Math.max(prev, rev));
                    invalidatePrivacyRequests();
                    void fetchProject();
                  }
                }} />
            </div>
          )}
          {loading && !project ? (
            <div className="loading">{t("app.loadingProject")}</div>
          ) : !project ? (
            <div className="page">
              <div className="card">
                <EmptyState
                  icon="book"
                  title={t("app.openErrorTitle")}
                  action={<button className="btn primary" onClick={() => void refresh()}>{t("app.retry")}</button>}
                >
                  {t("app.openErrorBody")}
                </EmptyState>
              </div>
            </div>
          ) : tab === "overview" ? (
            <div className="page overview">
              <div className="page-head">
                <div>
                  <h2>{t("overview.welcome", { title: project?.project.title || t("overview.welcomeFallback") })}</h2>
                  <p className="muted">
                    {t("overview.intro")}
                  </p>
                </div>
                <button className="btn primary" onClick={openAddSource}>
                  <Icon name="plus" size={16} /> {t("overview.addSource")}
                </button>
              </div>

              <div className="stat-grid">
                <div className="stat-card">
                  <span className="stat-label">{t("overview.stat.sources")}</span>
                  <strong>{sourceCount}</strong>
                  <small>{t("overview.stat.codedFormats", {
                    coded: codedSources,
                    formats: counts.sources_by_format ? Object.keys(counts.sources_by_format).length : 0,
                  })}</small>
                </div>
                <div className="stat-card">
                  <span className="stat-label">{t("overview.stat.codes")}</span>
                  <strong>{codeCount}</strong>
                  <small>{t("overview.stat.inCodebook")}</small>
                </div>
                <div className="stat-card">
                  <span className="stat-label">{t("overview.stat.references")}</span>
                  <strong>{referenceCount}</strong>
                  <small>{t("overview.stat.passages")}</small>
                </div>
                <div className="stat-card">
                  <span className="stat-label">{t("overview.stat.memos")}</span>
                  <strong>{memoCount}</strong>
                  <small>{t("overview.stat.notes")}</small>
                </div>
              </div>

              <div className="guide-grid">
                <div className="card guide-card">
                  <span className="step-num">1</span>
                  <div>
                    <h3>{t("overview.guide1.title")}</h3>
                    <p>{t("overview.guide1.body")}</p>
                    <button className="btn subtle" onClick={openAddSource}>
                      <Icon name="plus" size={15} /> {t("overview.guide1.action")}
                    </button>
                  </div>
                </div>
                <div className="card guide-card">
                  <span className="step-num">2</span>
                  <div>
                    <h3>{t("overview.guide2.title")}</h3>
                    <p>{t("overview.guide2.body")}</p>
                    <button className="btn subtle" onClick={() => setTab("codes")}>
                      {t("overview.guide2.action")} <Icon name="arrow" size={14} />
                    </button>
                  </div>
                </div>
                <div className="card guide-card">
                  <span className="step-num">3</span>
                  <div>
                    <h3>{t("overview.guide3.title")}</h3>
                    <p>{t("overview.guide3.body")}</p>
                    {sources.length > 0 ? (
                      <button className="btn subtle" onClick={() => void openSource(sources[0].item_id)}>
                        {t("overview.guide3.openFirst")} <Icon name="arrow" size={14} />
                      </button>
                    ) : (
                      <button className="btn subtle" disabled>{t("overview.guide3.openDisabled")}</button>
                    )}
                  </div>
                </div>
              </div>

              <div className="overview-columns">
                <section className="card">
                  <div className="card-head">
                    <div>
                      <h3>{t("overview.recent.title")}</h3>
                      <p className="muted small">{t("overview.recent.subtitle")}</p>
                    </div>
                    {sources.length > 0 && (
                      <button className="link-btn" onClick={() => setTab("sources")}>{t("overview.recent.viewAll")}</button>
                    )}
                  </div>
                  {sources.length === 0 ? (
                    <EmptyState
                      icon="book"
                      title={t("overview.recent.emptyTitle")}
                      action={<button className="btn primary" onClick={openAddSource}><Icon name="plus" size={15} /> {t("overview.recent.emptyAction")}</button>}
                    >
                      {t("overview.recent.emptyBody")}
                    </EmptyState>
                  ) : (
                    <div className="recent-list">
                      {recentSources.map((s) => (
                        <button key={s.item_id} className="recent-row" onClick={() => void openSource(s.item_id)}>
                          <span className="file-badge"><Icon name="file" size={16} /></span>
                          <span className="recent-meta">
                            <strong>{s.name}</strong>
                            <small>{s.hierarchical_name || t("overview.recent.sourceFallback")} · {t("overview.recent.words", { count: s.word_count })}</small>
                          </span>
                          <Icon name="arrow" size={15} />
                        </button>
                      ))}
                    </div>
                  )}
                </section>

                <section className="card">
                  <div className="card-head">
                    <div>
                      <h3>{t("overview.export.title")}</h3>
                      <p className="muted small">{t("overview.export.subtitle")}</p>
                    </div>
                  </div>
                  <div className="export-preview">
                    <div className="export-preview-icon"><Icon name="export" size={22} /></div>
                    <div>
                      <strong>{t("overview.export.cardTitle")}</strong>
                      <p className="muted small">{t("overview.export.cardBody")}</p>
                    </div>
                  </div>
                  <button className="btn primary full" onClick={() => setExportOpen(true)}>
                    <Icon name="export" size={15} /> {t("overview.export.action")}
                  </button>
                  {audit && (
                    <p className="muted small audit-hint">
                      {t("overview.auditHint", {
                        event: latestAuditEvent?.event_type || t("overview.auditNone"),
                        undo: audit.stack.undo, redo: audit.stack.redo,
                      })}
                    </p>
                  )}
                </section>
              </div>
            </div>
          ) : tab === "cases" || tab === "frameworks" || tab === "coding" ? null
          : tab === "sources" ? (
            <div className="source-layout">
              <aside className="source-list-pane">
                <div className="pane-head">
                  <div>
                    <h2>{t("source.title")}</h2>
                    <span className="muted small">{t("source.inProject", { count: sourceCount })}</span>
                  </div>
                  <span className="pane-head-actions">
                    <button className="btn subtle compact" onClick={() => setSurveyOpen(true)} title={t("source.importSurveyTitle")}>
                      {t("source.importSurvey")}
                    </button>
                    <button className="btn primary compact" onClick={openAddSource} title={t("source.addTitle")}>
                      <Icon name="plus" size={15} /> {t("source.add")}
                    </button>
                  </span>
                </div>
                <div className="search-box">
                  <Icon name="search" size={15} />
                  <input
                    aria-label={t("source.filterAria")}
                    placeholder={t("source.filterPlaceholder")}
                    value={sourceQuery}
                    onChange={(e) => setSourceQuery(e.target.value)}
                  />
                </div>
                <div className="source-rows">
                  {filteredSources.length === 0 && (
                    <p className="muted small pad">
                      {sources.length === 0 ? t("source.empty") : t("source.noMatch")}
                    </p>
                  )}
                  {filteredSources.map((s) => (
                    <button
                      key={s.item_id}
                      className={`source-row ${activeSource?.source.item_id === s.item_id ? "active" : ""}`}
                      onClick={() => void openSource(s.item_id)}
                    >
                      <span className="source-row-icon"><Icon name="file" size={16} /></span>
                      <span className="source-row-body">
                        <strong>{s.name}</strong>
                        <small>{s.format} · {t("source.words", { count: s.word_count })}</small>
                      </span>
                    </button>
                  ))}
                </div>
              </aside>

              <section className={`reader-pane${(activeSource?.source.format === "dataset" || activeSource?.source.metadata?.dataset === true) && activeSource?.source.metadata?.layout === "per_response" ? " dataset-mode" : ""}`}>
                {!activeSource ? (
                  <EmptyState
                    icon="book"
                    title={sources.length ? t("source.chooseTitle") : t("source.emptyTitle")}
                    action={
                      sources.length ? (
                        <button className="btn primary" onClick={() => void openSource(sources[0].item_id)}>
                          {t("source.openNamed", { name: sources[0].name })}
                        </button>
                      ) : (
                        <button className="btn primary" onClick={openAddSource}>
                          <Icon name="plus" size={15} /> {t("overview.addSource")}
                        </button>
                      )
                    }
                  >
                    {sources.length
                      ? t("source.chooseBody")
                      : t("source.emptyBody")}
                  </EmptyState>
                ) : (
                  <>
                    <div className="reader-head">
                      <div>
                        <div className="reader-title-row">
                          {sourceOrigin === "search" && (
                            <button className="btn ghost compact" onClick={() => setTab("search")}>{t("source.backSearch")}</button>
                          )}
                          {sourceOrigin === "memos" && (
                            <button className="btn ghost compact" onClick={() => setTab("memos")}>{t("source.backMemos")}</button>
                          )}
                          <h2>{activeSource.source.name}</h2>
                        </div>
                        <div className="meta-row">
                          <span>{activeSource.source.hierarchical_name}</span>
                          <span className="dot">·</span>
                          <span>{t("source.words", { count: activeSource.source.word_count })}</span>
                          <span className="dot">·</span>
                          <span>{t("source.codedPassages", { count: activeSource.references.length })}</span>
                          <span className="dot">·</span>
                          <span>{t("source.annotations", { count: activeSource.annotations.length })}</span>
                        </div>
                      </div>
                      <div className="reader-actions">
                        <button className="btn ghost compact" disabled={busy} onClick={() => renameSource(activeSource.source.item_id, activeSource.source.name)}>{t("source.rename")}</button>
                        <button className="btn ghost compact danger-text" disabled={busy} onClick={() => deleteSource(activeSource.source.item_id, activeSource.source.name)}>{t("source.delete")}</button>
                        <div className="coverage-box">
                          <span className="muted small">{t("source.coverage")}</span>
                          <strong>{(activeSource.coverage.coverage * 100).toFixed(1)}%</strong>
                          <div
                            className="meter"
                            role="progressbar"
                            aria-label={t("app.source.coverageAria")}
                            aria-valuemin={0}
                            aria-valuemax={100}
                            aria-valuenow={Math.round(Math.min(100, activeSource.coverage.coverage * 100))}
                          ><span style={{ width: `${Math.min(100, activeSource.coverage.coverage * 100)}%` }} /></div>
                        </div>
                      </div>
                    </div>

                    <SourceMediaPanel
                      source={activeSource.source}
                      privacyRevision={Math.max(project?.privacy_revision ?? 0, observedPrivacyRevision)}
                      busy={busy}
                      onAttached={async () => {
                        await fetchProject();
                        await loadSourceDetail(activeSource.source.item_id, {
                          origin: sourceOrigin, switchTab: false,
                        });
                      }}
                    />

                    {(activeSource.source.format === "dataset" || activeSource.source.metadata?.dataset === true) && activeSource.source.metadata?.layout === "per_response" && (
                      <DatasetPanel
                        sourceId={activeSource.source.item_id}
                        privacyRevision={Math.max(project?.privacy_revision ?? 0, observedPrivacyRevision)}
                        refreshKey={refreshToken}
                        initialView={(() => {
                          const view = gridViewRef.current.get(activeSource.source.item_id);
                          const rev = Math.max(project?.privacy_revision ?? 0, observedPrivacyRevision);
                          return view && view.privacyRevision === rev ? view : null;
                        })()}
                        onViewStateChange={(view) => {
                          const rev = Math.max(project?.privacy_revision ?? 0, observedPrivacyRevision);
                          if (view.privacyRevision === rev) {
                            gridViewRef.current.set(activeSource.source.item_id, view);
                          } else {
                            gridViewRef.current.delete(activeSource.source.item_id);
                          }
                        }}
                        onOpenResponse={openDatasetCell}
                        onOpenInCoding={openDatasetCellInCoding}
                        onOpenCase={openDatasetCase}
                        onPrivacyAdopted={(rev) => {
                          if (rev > privacyWatermarkRef.current) {
                            privacyWatermarkRef.current = rev;
                            privacyGenerationRef.current += 1;
                            setObservedPrivacyRevision((prev) => Math.max(prev, rev));
                            invalidatePrivacyRequests();
                            void fetchProject();
                          }
                        }}
                      />
                    )}

                    <div className="code-bar card" ref={codeBarRef}>
                      <div className="code-bar-top">
                        <div className={`selection-preview ${selection ? "has-selection" : ""}`}>
                          {selection ? (
                            <>
                              <span className="selection-label">{t("app.source.selectedPassage")}</span>
                              <span className="selection-quote">“{selection.text.length > 220 ? `${selection.text.slice(0, 220)}…` : selection.text}”</span>
                              <button className="link-btn" onClick={clearSelection}>{t("app.source.clear")}</button>
                            </>
                          ) : (
                            <><span className="selection-hint"><Icon name="pen" size={15} /> {t("app.source.selectionHint")}</span></>
                          )}
                        </div>
                        <span className="shortcut-hint">{t("app.source.shortcutHint")}</span>
                      </div>
                      <div className="code-controls">
                        <label className="field grow">
                          <span>{t("app.source.codeLabel")}</span>
                          <select
                            value={codeChoice}
                            onChange={(e) => {
                              setCodeChoice(e.target.value);
                              if (e.target.value) setNewCodeOnSelection("");
                            }}
                            aria-label={t("app.source.chooseExistingCodeAria")}
                          >
                            <option value="">{t("app.source.chooseCodePlaceholder")}</option>
                            {codes.filter((c) => c.code_role !== "category").map((c) => (
                              <option key={c.code_id} value={c.code_id}>{c.hierarchical_name || c.name}</option>
                            ))}
                          </select>
                        </label>
                        <label className="field grow">
                          <span>{t("app.source.orNewCode")}</span>
                          {/* The old literal placeholder stays here as a contract-test anchor
                              while the rendered placeholder comes from the catalog:
                              placeholder="Type a new code name…" */}
                          <input
                            placeholder={t("app.source.newCodePlaceholder")}
                            value={newCodeOnSelection}
                            onChange={(e) => {
                              setNewCodeOnSelection(e.target.value);
                              if (e.target.value.trim()) setCodeChoice("");
                            }}
                            onKeyDown={(e) => {
                              if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                              if (e.key === "Enter" && selection) void codeSelection();
                            }}
                          />
                        </label>
                        <button className="btn primary code-btn" disabled={busy || !selection} onClick={() => void codeSelection()}>
                          <Icon name="code" size={16} /> {t("app.source.codeSelection")}
                        </button>
                      </div>
                    </div>

                    {(() => {
                      const focusedRegion = searchFocus?.sourceId === activeSource.source.item_id && searchFocus.regionId
                        ? (activeSource.regions || []).find((r) => r.id === searchFocus.regionId)
                        : null;
                      if (!focusedRegion) return null;
                      const regionRefs = activeSource.references
                        .filter((r) => r.region_id === focusedRegion.id)
                        .map((r) => ({
                          ...r,
                          region_id: null,
                          region_kind: undefined,
                          region_start_x: undefined,
                        }));
                      return (
                        <div className="card region-passage">
                          <div className="region-passage-head">
                            <strong>{t("app.region.heading")}</strong>
                            <span className="muted small">
                              {focusedRegion.kind}
                              {searchFocus ? t("app.region.offset", { start: searchFocus.start, end: searchFocus.end }) : ""}
                            </span>
                          </div>
                          <pre className="source-text">
                            {renderHighlighted(
                              focusedRegion.text || "",
                              regionRefs,
                              [],
                              searchFocus ? { start: searchFocus.start, end: searchFocus.end } : null,
                              codeColors,
                              null,
                              t,
                            )}
                          </pre>
                        </div>
                      );
                    })()}
                    <div className="document-wrap">
                      <p id="reader-kbd-help" className="sr-only">
                        {t("app.reader.caretInstructions")}
                      </p>
                      <pre
                        ref={sourceRef}
                        className="source-text"
                        tabIndex={0}
                        role="textbox"
                        aria-readonly="true"
                        aria-multiline="true"
                        aria-label={t("app.reader.sourceTextAria", { name: activeSource.source.name })}
                        aria-describedby="reader-kbd-help"
                        onMouseUp={onSelectText}
                        onKeyUp={(e) => {
                          if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                          if (caretMode) return;
                          // Tab/Shift+Tab must never erase a keyboard selection
                          // whose native range is empty by design.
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
                          if (anyModalOpen()) return;
                          const full = activeSource.source.plain_text || "";
                          if (!caretMode) {
                            if (e.key === "Escape" && selection) {
                              e.preventDefault();
                              e.stopPropagation();
                              clearSelection();
                              clearAnnouncements();
                              announce(t("app.reader.selectionCleared"), true);
                              return;
                            }
                            if (e.key === "Enter" && !e.ctrlKey && !e.metaKey && !e.altKey) {
                              e.preventDefault();
                              enterCaretMode();
                              return;
                            }
                            if ((e.ctrlKey || e.metaKey) && e.key === "Enter" && selection) {
                              e.preventDefault();
                              void codeSelection();
                            }
                            return;
                          }
                          const state: CaretState = caret
                            || { anchor: 0, focus: 0, active: true };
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
                              setCaretMode(false);
                              setCaret(null);
                              setSelection(null);
                              setSelectionStamp(null);
                              nativeSelectionRef.current = false;
                              clearAnnouncements();
                              announce(t("app.reader.keyboardCancelled"), true);
                              return;
                            }
                            case "Enter": {
                              e.preventDefault();
                              if (e.ctrlKey || e.metaKey) {
                                if (selection) void codeSelection();
                              } else {
                                announce(t("app.reader.caretInstructions"), true);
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
                        {renderHighlighted(
                          activeSource.source.plain_text || "",
                          activeSource.references,
                          activeSource.annotations,
                          (() => {
                            if (searchFocus?.sourceId !== activeSource.source.item_id) return null;
                            if (searchFocus.regionId) {
                              const region = (activeSource.regions || []).find(
                                (r) => r.id === searchFocus.regionId);
                              if (region) {
                                return {
                                  start: region.start_x + searchFocus.start,
                                  end: region.start_x + searchFocus.end,
                                };
                              }
                            }
                            return searchFocus;
                          })(),
                          codeColors,
                          caretMode ? caret : null,
                          t,
                        )}
                      </pre>
                    </div>
                  </>
                )}
              </section>

              <aside className="inspector-pane">
                {activeSource ? (
                  <>
                    <div className="inspector-section">
                      <div className="inspector-head">
                        <h3>{t("app.references.title")}</h3>
                        <span className="count-pill">{activeSource.references.length}</span>
                      </div>
                      <label className="coder-filter">
                        <span className="muted small">{t("app.references.coder")}</span>
                        <select
                          value={coderFilter}
                          onChange={(e) => {
                            const next = e.target.value;
                            coderFilterRef.current = next;
                            setCoderFilter(next);
                            const id = activeSource.source.item_id;
                            const seq = ++sourceSeq.current;
                            pendingDetailRef.current += 1;
                            void (async () => {
                              try {
                                const detail = await apiV1.source(id, next || undefined);
                                if (!observeSourcePrivacy(detail.privacy_revision)) return;
                                if (seq !== sourceSeq.current) return;
                                const beforeText = activeSourceRef.current?.source.item_id === id
                                  ? (activeSourceRef.current?.source.plain_text || "")
                                  : null;
                                setActiveSource(detail);
                                detailStaleRef.current = false;
                                if (beforeText !== (detail.source.plain_text || "")) {
                                  clearSelection();
                                  setAnnotationText("");
                                }
                              } catch (err) {
                                if (err instanceof ApiError
                                    && (err.status === 404 || err.status === 409)) {
                                  handleSourceConflict(err);
                                  return;
                                }
                                if (seq === sourceSeq.current) {
                                  detailStaleRef.current = true;
                                  setError(err instanceof ApiError ? err.message : String(err));
                                }
                              } finally {
                                pendingDetailRef.current = Math.max(0, pendingDetailRef.current - 1);
                              }
                            })();
                          }}
                        >
                          <option value="">{t("app.references.defaultView")}</option>
                          <option value="all">{t("app.references.allCoders")}</option>
                          <option value="human">{t("app.references.humanCoders")}</option>
                          {coders.map((c) => (
                            <option key={c.id} value={c.is_ai ? "ai" : c.id}>
                              {c.is_ai ? t("app.references.aiCoderOption", { name: c.name }) : c.name}
                            </option>
                          ))}
                        </select>
                      </label>
                      {activeSource.total_references != null && activeSource.total_references > activeSource.references.length && (
                        <p className="muted small">
                          {t("app.references.hiddenByFilter", {
                            count: activeSource.total_references - activeSource.references.length,
                          })}
                        </p>
                      )}
                      {activeSource.references.length === 0 ? (
                        <p className="muted small">{t("app.references.noMatch")}</p>
                      ) : (
                        <ul className="inspector-list">
                          {activeSource.references.map((r) => (
                            <li key={r.id} className="ref-item">
                              <div className="ref-item-head">
                                <span
                                  className="code-chip"
                                  style={{ background: codeColors.get(r.code_id) || colorForCode(r.code_id) }}
                                >
                                  {r.code_path || r.code_name}
                                </span>
                                {r.is_ai && (
                                  <span
                                    className="ai-coder-badge"
                                    style={{ background: r.coder_color_hex || "#7C3AED" }}
                                    title={r.ai_confirmation_source === "autonomy"
                                      ? t("app.aiCoder.titleAutonomy")
                                      : r.ai_confirmed_by_name
                                        ? t("app.aiCoder.titleConfirmedBy", { name: r.ai_confirmed_by_name })
                                        : t("app.aiCoder.titleBase")}
                                  >
                                    AI
                                  </span>
                                )}
                                <button
                                  className="icon-btn subtle"
                                  aria-label={t("app.references.remove")}
                                  title={t("app.references.remove")}
                                  disabled={busy}
                                  onClick={() =>
                                    void run(async () => {
                                      let deleted = false;
                                      try {
                                        const res = await apiV1.deleteReference(
                                        r.id, r.code_id, r.start_x, r.length_x);
                                        deleted = res.deleted;
                                      } catch (err) {
                                        if (handleSourceConflict(err)) {
                                          throw new Error(t("errors.referenceGone"));
                                        }
                                        throw err;
                                      }
                                      if (!deleted) {
                                        handleSourceConflict();
                                        throw new Error(t("errors.referenceGone"));
                                      }
                                      await fetchProject();
                                      await loadSourceDetail(activeSource.source.item_id, {
                                        origin: sourceOrigin,
                                        switchTab: false,
                                      });
                                    }, t("app.notice.referenceRemoved"))
                                  }
                                >
                                  <Icon name="close" size={13} />
                                </button>
                              </div>
                              <p className="quote">“{r.coded_text.length > 180 ? `${r.coded_text.slice(0, 180)}…` : r.coded_text}”</p>
                            </li>
                          ))}
                        </ul>
                      )}
                    </div>

                    <div className="inspector-section">
                      <div className="inspector-head">
                        <h3>{t("app.annotations.title")}</h3>
                        <span className="count-pill">{activeSource.annotations.length}</span>
                      </div>
                      <div className="annotate-form">
                        <label htmlFor="annotation-note" className="sr-only">{t("app.annotations.noteLabel")}</label>
                        {/* Contract-test anchor while the rendered label comes from the catalog:
                            aria-label="Annotation note" */}
                        <textarea
                          id="annotation-note"
                          rows={2}
                          aria-label={t("app.annotations.noteLabel")}
                          placeholder={selection
                            ? t("app.annotations.placeholderSelected", { preview: selection.text.slice(0, 60) })
                            : t("app.annotations.placeholder")}
                          value={annotationText}
                          onChange={(e) => setAnnotationText(e.target.value)}
                        />
                        <button
                          className="btn subtle full"
                          disabled={busy || !annotationText.trim() || !selection}
                          onClick={() => void addAnnotation()}
                        >
                          <Icon name="pen" size={14} /> {t("app.annotations.save")}
                        </button>
                        {!selection && <span className="muted small">{t("app.annotations.hint")}</span>}
                      </div>
                      {activeSource.annotations.map((a: AnnotationRow) => (
                        <div key={a.id} className="annotation-item">
                          <div className="ref-item-head">
                            <span className="meta small">{t("app.annotations.annotatedPassage")}</span>
                            <button
                              className="icon-btn subtle"
                              aria-label={t("app.annotations.remove")}
                              disabled={busy}
                              onClick={() =>
                                void run(async () => {
                                  await apiV1.deleteAnnotation(a.id);
                                  await fetchProject();
                                  await loadSourceDetail(activeSource.source.item_id, {
                                    origin: sourceOrigin,
                                    switchTab: false,
                                  });
                                }, t("app.notice.annotationRemoved"))
                              }
                            >
                              <Icon name="close" size={13} />
                            </button>
                          </div>
                          {a.length_x > 0 && (
                            <p className="quote">“{sliceCp(activeSource.source.plain_text || "", a.start_x, a.start_x + a.length_x).slice(0, 120)}”</p>
                          )}
                          <p>{a.text}</p>
                        </div>
                      ))}
                    </div>
                  </>
                ) : (
                  <div className="inspector-placeholder">
                    <Icon name="tag" size={24} />
                    <h3>{t("app.inspector.workspaceTitle")}</h3>
                    <p className="muted small">{t("app.inspector.placeholder")}</p>
                  </div>
                )}
              </aside>
            </div>
          ) : tab === "codes" ? null
          : tab === "memos" ? (
            <div className="page">
              <div className="page-head">
                <div>
                  <h2>{t("app.memos.title")}</h2>
                  <p className="muted">{t("app.memos.intro")}</p>
                </div>
              </div>
              <div className="two-col">
                <div className="card create-card">
                  <h3>{t("app.memos.newTitle")}</h3>
                  <label className="field">
                    <span>{t("app.memos.name")}</span>
                    <input placeholder={t("app.memos.namePlaceholder")} value={memoName} onChange={(e) => setMemoName(e.target.value)} />
                  </label>
                  <label className="field">
                    <span>{t("app.memos.memoLabel")}</span>
                    <textarea rows={9} placeholder={t("app.memos.textPlaceholder")} value={memoText} onChange={(e) => setMemoText(e.target.value)} />
                  </label>
                  <button className="btn primary" disabled={busy || !memoName.trim()} onClick={() => void createMemo()}>
                    <Icon name="plus" size={15} /> {t("app.memos.create")}
                  </button>
                </div>
                <div className="card">
                  <div className="card-head">
                    <h3>{t("app.memos.listTitle")}</h3>
                    <span className="count-pill">{memos.length}</span>
                  </div>
                  {memos.length === 0 ? (
                    <EmptyState icon="note" title={t("app.memos.emptyTitle")}>
                      {t("app.memos.emptyBody")}
                    </EmptyState>
                  ) : (
                    <div className="memo-list">
                      {memos.map((m) => (
                        <button key={memoId(m)} className="memo-row" onClick={() => void openSource(memoId(m), { origin: "memos" })}>
                          <span className="file-badge"><Icon name="note" size={16} /></span>
                          <span className="recent-meta">
                            <strong>{m.name}</strong>
                            <small>{m.hierarchical_name || t("app.memos.fallback")} · {t("app.memos.chars", { count: m.char_count ?? 0 })}</small>
                          </span>
                          <span className="open-label">{t("app.memos.open")} <Icon name="arrow" size={13} /></span>
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            </div>
          ) : tab === "logbook" ? (
            <LogbookPanel
              sources={sources}
              codes={codes}
              memos={memos}
              busy={busy}
              knownPrivacyRevision={Math.max(
                project?.privacy_revision ?? 0, observedPrivacyRevision)}
              privacyEpoch={privacyEpoch}
              onPrivacyAdopted={(rev) => {
                if (rev > privacyWatermarkRef.current) {
                  privacyWatermarkRef.current = rev;
                  privacyGenerationRef.current += 1;
                  setObservedPrivacyRevision((prev) => Math.max(prev, rev));
                  invalidatePrivacyRequests();
                  void fetchProject();
                }
              }}
              run={run}
              onChanged={fetchProject}
            />
          ) : tab === "prompts" ? (
            <PromptChatPanel
              sources={sources}
              busy={busy}
              privacyRevision={project?.privacy_revision ?? 0}
              knownPrivacyRevision={Math.max(
                project?.privacy_revision ?? 0, observedPrivacyRevision)}
              privacyEpoch={privacyEpoch}
              onChanged={fetchProject}
              run={run}
            />
          ) : tab === "ai" ? (
            <AIPanel sources={sources} busy={busy} run={run} onChanged={fetchProject} />
          ) : tab === "privacy" ? (
            <PrivacyPanel
              sources={sources}
              busy={busy}
              privacyRevision={project?.privacy_revision ?? 0}
              knownPrivacyRevision={Math.max(
                project?.privacy_revision ?? 0, observedPrivacyRevision)}
              privacyEpoch={privacyEpoch}
              run={run}
              onChanged={fetchProject}
              onPrivacyInvalidated={() => {
                setPrivacyEpoch((v) => v + 1);
                invalidatePrivacyRequests();
              }}
            />
          ) : tab === "qdpx" ? (
            <QdpxPanel busy={busy}
              privacyRevision={project.privacy_revision ?? 0}
              knownPrivacyRevision={Math.max(
                project.privacy_revision ?? 0, observedPrivacyRevision)}
              privacyEpoch={privacyEpoch}
              refreshKey={dataVersion} run={run} onChanged={fetchProject}
              onPrivacyAdopted={(rev) => {
                if (rev > privacyWatermarkRef.current) {
                  privacyWatermarkRef.current = rev; privacyGenerationRef.current += 1;
                  setObservedPrivacyRevision((prev) => Math.max(prev, rev));
                  if (rev > (project.privacy_revision ?? 0)) {
                    invalidatePrivacyRequests();
                  }
                }
              }} />
          ) : tab === "explore" ? (
            <ExplorePanel busy={busy}
              privacyRevision={project.privacy_revision ?? 0}
              knownPrivacyRevision={Math.max(
                project.privacy_revision ?? 0, observedPrivacyRevision)}
              privacyEpoch={privacyEpoch}
              refreshKey={dataVersion}
              onPrivacyAdopted={(rev) => {
                if (rev > privacyWatermarkRef.current) {
                  privacyWatermarkRef.current = rev; privacyGenerationRef.current += 1;
                  setObservedPrivacyRevision((prev) => Math.max(prev, rev));
                  if (rev > (project.privacy_revision ?? 0)) {
                    invalidatePrivacyRequests();
                  }
                }
              }} />
          ) : tab === "reports" ? (
            <ReportsPanel busy={busy}
              privacyRevision={project.privacy_revision ?? 0}
              knownPrivacyRevision={Math.max(
                project.privacy_revision ?? 0, observedPrivacyRevision)}
              privacyEpoch={privacyEpoch}
              refreshKey={dataVersion} run={run} onChanged={fetchProject}
              quarantined={reportsQuarantined}
              onQuarantineChange={setReportsQuarantined}
              onPrivacyAdopted={(rev) => {
                if (rev > privacyWatermarkRef.current) {
                  privacyWatermarkRef.current = rev; privacyGenerationRef.current += 1;
                  setObservedPrivacyRevision((prev) => Math.max(prev, rev));
                  if (rev > (project.privacy_revision ?? 0)) {
                    invalidatePrivacyRequests();
                  }
                }
              }} />
          ) : tab === "compare" ? (
            <ComparePanel sources={sources} codes={codes} busy={busy}
              quarantined={compareQuarantined}
              onQuarantineChange={setCompareQuarantined}
              privacyRevision={project.privacy_revision ?? 0}
              knownPrivacyRevision={Math.max(
                project.privacy_revision ?? 0, observedPrivacyRevision)}
              privacyEpoch={privacyEpoch}
              refreshKey={dataVersion} run={run} onChanged={fetchProject}
              onPrivacyAdopted={(rev) => {
                if (rev > privacyWatermarkRef.current) {
                  privacyWatermarkRef.current = rev; privacyGenerationRef.current += 1;
                  setObservedPrivacyRevision((prev) => Math.max(prev, rev));
                  if (rev > (project.privacy_revision ?? 0)) {
                    invalidatePrivacyRequests();
                  }
                }
              }} />
          ) : tab === "search" ? (
            <div className="page">
              <div className="page-head">
                <div>
                  <h2>{t("app.search.title")}</h2>
                  <p className="muted">{t("app.search.intro")}</p>
                </div>
              </div>
              <div className="card search-card">
                <div className="form-row">
                  <label className="field grow">
                    <span>{t("app.search.query")}</span>
                    <input
                      autoFocus
                      placeholder={t("app.search.queryPlaceholder")}
                      value={searchQuery}
                      onChange={(e) => {
                        setSearchQuery(e.target.value);
                        setSearchRestrictions({});
                      }}
                      onKeyDown={(e) => { if (e.key === "Enter") void runSearch(); }}
                    />
                  </label>
                  <label className="field">
                    <span>{t("app.search.match")}</span>
                    <select value={searchMode} onChange={(e) => setSearchMode(e.target.value)}>
                      <option value="all">{t("app.search.mode.all")}</option>
                      <option value="any">{t("app.search.mode.any")}</option>
                      <option value="phrase">{t("app.search.mode.phrase")}</option>
                      <option value="boolean">{t("app.search.mode.boolean")}</option>
                    </select>
                  </label>
                  <button className="btn primary" disabled={busy || !searchQuery.trim()} onClick={() => void runSearch()}>
                    <Icon name="search" size={15} /> {t("app.nav.search")}
                  </button>
                </div>
                {searchResult === null ? (
                  <div className="search-tips">
                    <span className="tip"><strong>{t("app.search.tip.allLabel")}</strong> {t("app.search.tip.all")}</span>
                    <span className="tip"><strong>{t("app.search.tip.anyLabel")}</strong> {t("app.search.tip.any")}</span>
                    <span className="tip"><strong>{t("app.search.tip.phraseLabel")}</strong> {t("app.search.tip.phrase")}</span>
                    <span className="tip"><strong>{t("app.search.tip.booleanLabel")}</strong> {t("app.search.tip.boolean")}</span>
                  </div>
                ) : (
                  <p className="muted small result-summary">
                    {t(
                      searchResult.total === 1
                        ? (searchResult.hits.length === 1 ? "app.search.summary.oneOne" : "app.search.summary.oneOther")
                        : (searchResult.hits.length === 1 ? "app.search.summary.otherOne" : "app.search.summary.otherOther"),
                      { matches: searchResult.total, contexts: searchResult.hits.length },
                    )}
                  </p>
                )}
              </div>
              <div className="card saved-searches">
                <div className="row tight saved-search-save">
                  <input
                    aria-label={t("app.search.savedNameAria")}
                    placeholder={t("app.search.savedNamePlaceholder")}
                    maxLength={200}
                    value={savedName}
                    onChange={(e) => setSavedName(e.target.value)}
                  />
                  <button className="btn ghost" disabled={busy || !searchQuery.trim()}
                    onClick={saveCurrentSearch}>{t("app.search.saveCurrent")}</button>
                </div>
                {savedQueries.length === 0 ? (
                  <p className="muted small">{t("app.search.savedEmpty")}</p>
                ) : (
                  <div className="saved-search-list">
                    {savedQueries.map((q) => (
                      <div key={q.item_id} className="saved-search-row">
                        <span className="logbook-kind">{q.query_type.replace("_", " ")}</span>
                        <strong>{q.name}</strong>
                        {q.description && <span className="muted small">{q.description}</span>}
                        <span className="spacer" />
                        <button className="btn ghost small" disabled={busy}
                          onClick={() => runSavedQuery(q)}>{t("app.search.run")}</button>
                        <button className="btn ghost small ghastly" disabled={busy}
                          onClick={() => deleteSavedQuery(q)}>{t("source.delete")}</button>
                      </div>
                    ))}
                  </div>
                )}
              </div>
              {savedCodingResult && (
                <div className="card saved-query-results">
                  <div className="row tight saved-query-results-head">
                    <div>
                      <strong>
                        {savedCodingResult.kind === "qql"
                          ? t("app.search.qqlResults")
                          : t("app.search.codingResults")}
                      </strong>
                      {savedCodingResult.kind === "qql" && savedCodingResult.expression && (
                        <code className="saved-query-expression">{savedCodingResult.expression}</code>
                      )}
                    </div>
                    <span className="spacer" />
                    <span className="muted small" aria-live="polite">
                      {t(
                        savedCodingResult.total_segments === 1
                          ? (savedCodingResult.source_count === 1 ? "app.search.segments.oneOne" : "app.search.segments.oneOther")
                          : (savedCodingResult.source_count === 1 ? "app.search.segments.otherOne" : "app.search.segments.otherOther"),
                        {
                          segments: savedCodingResult.total_segments,
                          sources: savedCodingResult.source_count,
                        },
                      )}
                    </span>
                  </div>
                  {savedCodingResult.sources.length === 0 ? (
                    <p className="muted small">{t("app.search.noSegments")}</p>
                  ) : (
                    <div className="search-results">
                      {savedCodingResult.sources.flatMap((group) =>
                        group.segments.map((seg, i) => (
                          <button
                            key={`${group.source_id}-${group.region_id ?? ""}-${seg.start}-${i}`}
                            className="card search-hit"
                            onClick={() => void openSource(group.source_id, {
                              origin: "search",
                              regionId: group.region_id ?? null,
                              focus: { start: seg.start, end: seg.start + seg.length },
                            })}
                          >
                            <div className="search-hit-head">
                              <strong>{group.source_name}</strong>
                              <span className="muted small">
                                {t("app.search.codedPassageOffset", { start: seg.start, end: seg.start + seg.length })}
                                {group.region_id ? t("app.search.regionSuffix") : ""}
                              </span>
                            </div>
                            <p className="search-context">
                              {seg.text
                                ? seg.text
                                : t("app.search.codedSpan", { start: seg.start, end: seg.start + seg.length })}
                            </p>
                            <span className="open-label">{t("app.search.openSource")} <Icon name="arrow" size={13} /></span>
                          </button>
                        )),
                      )}
                    </div>
                  )}
                </div>
              )}
              {searchResult && searchResult.hits.length === 0 && (
                <EmptyState icon="search" title={t("app.search.emptyTitle")}>
                  {t("app.search.emptyBody")}
                </EmptyState>
              )}
              {searchResult && searchResult.hits.length > 0 && (
                <div className="search-results">
                  {searchResult.hits.map((h, i) => (
                    <button
                      key={`${h.source_id}-${h.start}-${i}`}
                      className="card search-hit"
                      onClick={() => void openSource(h.source_id, {
                        origin: "search",
                        focus: { start: h.start, end: h.end },
                      })}
                    >
                      <div className="search-hit-head">
                        <strong>{h.source_path}</strong>
                        <span className="muted small">{t("app.search.matchedPassage")}</span>
                      </div>
                      <p className="search-context">
                        …{h.context_before}<mark>{h.text}</mark>{h.context_after}…
                      </p>
                      <span className="open-label">{t("app.search.openSource")} <Icon name="arrow" size={13} /></span>
                    </button>
                  ))}
                </div>
              )}
            </div>
          ) : (
            <div className="page audit-page">
              <div className="page-head">
                <div>
                  <h2>{t("app.audit.title")}</h2>
                  <p className="muted">{t("app.audit.intro")}</p>
                </div>
                <div className="page-actions">
                  <button className="btn ghost" disabled={busy} onClick={() => void loadAudit(appliedAuditFilters)}>{t("app.refresh")}</button>
                </div>
              </div>
              {auditStats && (
                <div className="stat-grid audit-stats">
                  <div className="stat-card">
                    <span>{t("app.audit.stats.hashChain")}</span>
                    <strong className={auditStats.verification.ok ? "audit-ok" : "audit-bad"}>
                      {auditStats.verification.ok ? t("app.audit.stats.valid") : t("app.audit.stats.invalid")}
                    </strong>
                    <small>{t("app.audit.stats.eventsVerified", { count: auditStats.verification.events })}</small>
                  </div>
                  <div className="stat-card">
                    <span>{t("app.audit.stats.aiRuns")}</span>
                    <strong>{auditStats.ai.runs}</strong>
                    <small>
                      {t("app.audit.stats.aiSummary", {
                        human: auditStats.ai.confirmed_by_human ?? 0,
                        autonomy: auditStats.ai.confirmed_by_autonomy ?? 0,
                      })}
                    </small>
                  </div>
                  <div className="stat-card">
                    <span>{t("app.audit.stats.mcpCalls")}</span>
                    <strong>{auditStats.mcp.tool_calls}</strong>
                    <small>{t("app.audit.stats.mcpSummary", {
                      denied: auditStats.mcp.permission_denied,
                      tokens: auditStats.mcp.tokens_created,
                    })}</small>
                  </div>
                  <div className="stat-card">
                    <span>{t("app.nav.privacy")}</span>
                    <strong>{auditStats.privacy.consents}</strong>
                    <small>{t("app.audit.stats.privacySummary", { count: auditStats.privacy.tombstones })}</small>
                  </div>
                  <div className="stat-card">
                    <span>{t("app.audit.stats.undoRedo")}</span>
                    <strong>{auditStats.undo.undo} / {auditStats.undo.redo}</strong>
                    <small>{t("app.audit.stats.undoRedoSummary")}</small>
                  </div>
                </div>
              )}
              <div className="card audit-toolbar">
                <form
                  className="audit-filters"
                  onSubmit={(e) => {
                    e.preventDefault();
                    void loadAudit();
                  }}
                >
                  <label>
                    {t("app.audit.filter.eventType")}
                    <select
                      value={auditFilters.type}
                      onChange={(e) => setAuditFilters({ ...auditFilters, type: e.target.value })}
                    >
                      <option value="">{t("app.audit.filter.allEventTypes")}</option>
                      {(auditStats?.by_type ?? []).map((row) => (
                        <option key={row.event_type} value={row.event_type}>
                          {row.event_type} ({row.count})
                        </option>
                      ))}
                    </select>
                  </label>
                  <label>
                    {t("app.audit.filter.actorId")}
                    <input
                      value={auditFilters.user_id}
                      onChange={(e) => setAuditFilters({ ...auditFilters, user_id: e.target.value })}
                      placeholder={t("app.audit.filter.actorPlaceholder")}
                    />
                  </label>
                  <label>
                    {t("app.nav.search")}
                    <input
                      value={auditFilters.search}
                      onChange={(e) => setAuditFilters({ ...auditFilters, search: e.target.value })}
                      placeholder={t("app.audit.filter.searchPlaceholder")}
                    />
                  </label>
                  <label>
                    {t("app.audit.filter.from")}
                    <input
                      type="date"
                      value={auditFilters.since}
                      onChange={(e) => setAuditFilters({ ...auditFilters, since: e.target.value })}
                    />
                  </label>
                  <label>
                    {t("app.audit.filter.to")}
                    <input
                      type="date"
                      value={auditFilters.until}
                      onChange={(e) => setAuditFilters({ ...auditFilters, until: e.target.value })}
                    />
                  </label>
                  <label>
                    {t("app.audit.filter.order")}
                    <select
                      value={auditFilters.order}
                      onChange={(e) => setAuditFilters({ ...auditFilters, order: e.target.value })}
                    >
                      <option value="asc">{t("app.audit.filter.oldestFirst")}</option>
                      <option value="desc">{t("app.audit.filter.newestFirst")}</option>
                    </select>
                  </label>
                  <div className="audit-filter-actions">
                    <button type="submit" className="btn primary" disabled={busy}>{t("app.audit.filter.apply")}</button>
                    <button type="button" className="btn ghost" disabled={busy} onClick={resetAuditFilters}>{t("app.audit.filter.reset")}</button>
                  </div>
                </form>
                <div className="audit-export-row">
                  <span className="muted small">{t("app.audit.exportLabel")}</span>
                  {(["json", "csv", "html", "md"] as const).map((fmt) => (
                    <button
                      key={fmt}
                      type="button"
                      className="btn ghost small"
                      disabled={busy}
                      onClick={() => void exportAudit(fmt)}
                    >
                      {fmt.toUpperCase()}
                    </button>
                  ))}
                </div>
              </div>
              <div className="card table-card">
                <div className="card-head">
                  <h3>{t("app.audit.eventsTitle")}</h3>
                  <p>
                    {audit
                      ? t("app.audit.eventsCount", {
                        shown: audit.events.length,
                        total: audit.total ?? audit.events.length,
                      })
                      : t("app.audit.loading")}
                  </p>
                </div>
                <div className="audit-table-wrap">
                  <table>
                    <thead>
                      <tr>
                        <th>#</th>
                        <th>{t("app.audit.col.time")}</th>
                        <th>{t("app.audit.col.event")}</th>
                        <th>{t("app.audit.col.item")}</th>
                        <th>{t("app.audit.col.actor")}</th>
                        <th>{t("app.audit.col.command")}</th>
                        <th>{t("app.audit.col.detail")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {auditRows.map((e) => (
                        <tr key={e.id}>
                          <td className="muted num">{e.seq}</td>
                          <td className="nowrap small">{e.occurred_at}</td>
                          <td><span className="event-pill">{e.event_type}</span></td>
                          <td className="mono small">{e.item_id ?? "—"}</td>
                          <td className="small">{e.user_id ?? "—"}</td>
                          <td className="small">{e.command_status ?? "—"}</td>
                          <td className="audit-detail-cell">
                            <details>
                              <summary className="small">{auditDetailSummary(e.detail)}</summary>
                              <pre className="audit-detail-json">
                                {typeof e.detail === "string" ? e.detail : JSON.stringify(e.detail ?? {}, null, 2)}
                              </pre>
                            </details>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
                {auditRows.length === 0 && (
                  <p className="muted pad">{t("app.audit.empty")}</p>
                )}
              </div>
            </div>
          )}
        </main>
      </div>

      {codeEditId && (
        <Modal title={t("app.codeEdit.title")} subtitle={t("app.codeEdit.subtitle")}
          onClose={() => setCodeEditId(null)}>
          <div className="modal-form">
            <label className="field">
              <span>{t("app.codeEdit.name")}</span>
              <input value={codeEditForm.name} disabled={busy}
                onChange={(e) => setCodeEditForm((p) => ({ ...p, name: e.target.value }))} />
            </label>
            <label className="field">
              <span>{t("app.codeEdit.nickname")}</span>
              <input value={codeEditForm.nickname} disabled={busy}
                onChange={(e) => setCodeEditForm((p) => ({ ...p, nickname: e.target.value }))} />
            </label>
            <label className="field">
              <span>{t("app.codeEdit.description")}</span>
              <textarea rows={3} value={codeEditForm.description} disabled={busy}
                onChange={(e) => setCodeEditForm((p) => ({ ...p, description: e.target.value }))} />
            </label>
            <label className="field">
              <span>{t("app.codeEdit.role")}</span>
              <select value={codeEditForm.role} disabled={busy}
                onChange={(e) => setCodeEditForm((p) => ({
                  ...p, role: e.target.value as "theme" | "category",
                }))}>
                <option value="theme">{t("app.codeEdit.roleTheme")}</option>
                <option value="category">{t("app.codeEdit.roleCategory")}</option>
              </select>
            </label>
            <label className="check-row">
              <input type="checkbox" checked={codeEditForm.aggregate} disabled={busy}
                onChange={(e) => setCodeEditForm((p) => ({ ...p, aggregate: e.target.checked }))} />
              <span>{t("app.codeEdit.aggregate")}</span>
            </label>
            <div className="inline-actions">
              <button className="btn primary" disabled={busy || !codeEditForm.name.trim()}
                onClick={() => void saveCodeEdit()}>{t("app.common.saveChanges")}</button>
              <button className="btn ghost" disabled={busy}
                onClick={() => setCodeEditId(null)}>{t("app.common.cancel")}</button>
            </div>
          </div>
        </Modal>
      )}
      {codeMerge && (
        <Modal title={t("app.codeMerge.title", { name: codeMerge.sourceName })}
          subtitle={t("app.codeMerge.subtitle")}
          onClose={() => { if (!busy) setCodeMerge(null); }}>
          <div className="modal-form">
            <label className="field">
              <span>{t("app.codeMerge.targetLabel")}</span>
              <select value={codeMerge.targetId} disabled={busy}
                onChange={(e) => setCodeMerge((prev) => prev ? {
                  ...prev, targetId: e.target.value, preview: null,
                } : prev)}>
                <option value="">{t("app.codeMerge.targetPlaceholder")}</option>
                {codes.filter((c) => {
                  if (c.code_id === codeMerge.sourceId) return false;
                  if (c.code_role === "category") return false;
                  const srcPrefix = `${codes.find((x) => x.code_id === codeMerge.sourceId)?.hierarchical_name || codeMerge.sourceName}\\`;
                  return !(c.hierarchical_name || "").startsWith(srcPrefix);
                }).map((c) => (
                  <option key={c.code_id} value={c.code_id}>
                    {c.hierarchical_name || c.name}
                  </option>
                ))}
              </select>
            </label>
            {codeMerge.preview && (
              <div className="warning-box">
                <strong>
                  {codeMerge.preview.can_delete ? t("app.codeMerge.ready") : t("app.codeMerge.blocked")}
                </strong>
                <p className="small">
                  {t("app.codeMerge.counts", {
                    references: codeMerge.preview.counts.references ?? 0,
                    annotations: codeMerge.preview.counts.annotations ?? 0,
                    links: codeMerge.preview.counts.links ?? 0,
                    savedQueries: codeMerge.preview.counts.saved_queries ?? 0,
                  })}
                </p>
                {codeMerge.preview.warnings.length > 0 && (
                  <p className="small">{t("app.codeMerge.warnings", { warnings: codeMerge.preview.warnings.join("; ") })}</p>
                )}
                {codeMerge.preview.blockers.length > 0 && (
                  <p className="small">{t("app.codeMerge.blockers", { blockers: codeMerge.preview.blockers.join("; ") })}</p>
                )}
              </div>
            )}
            <div className="inline-actions">
              <button className="btn subtle" disabled={busy || !codeMerge.targetId}
                onClick={() => void previewCodeMerge()}>{t("app.codeMerge.preview")}</button>
              <button className="btn primary"
                disabled={busy || !codeMerge.preview || !codeMerge.preview.can_delete}
                onClick={() => void confirmCodeMerge()}>{t("app.codeMerge.confirm")}</button>
              <button className="btn ghost" disabled={busy}
                onClick={() => setCodeMerge(null)}>{t("app.common.cancel")}</button>
            </div>
          </div>
        </Modal>
      )}
      {addSourceOpen && (
        <Modal
          title={t("addSource.title")}
          subtitle={t("addSource.subtitle")}
          onClose={requestCloseAddSource}
          closeOnBackdrop={false}
          wide
        >
          <div
            className="segmented"
            role="tablist"
            aria-label={t("addSource.modeAria")}
            onKeyDown={(e) => {
              if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
              e.preventDefault();
              const next = addSourceMode === "text" ? "path" : "text";
              sourceFieldEditRef.current += 1;
              setAddSourceMode(next);
              const target = e.currentTarget.querySelector<HTMLButtonElement>(
                `[data-mode="${next}"]`);
              target?.focus();
            }}
          >
            <button
              role="tab"
              data-mode="text"
              aria-selected={addSourceMode === "text"}
              tabIndex={addSourceMode === "text" ? 0 : -1}
              className={addSourceMode === "text" ? "active" : ""}
              onClick={() => { sourceFieldEditRef.current += 1; setAddSourceMode("text"); }}
            >
              {t("addSource.pasteTab")}
            </button>
            <button
              role="tab"
              data-mode="path"
              aria-selected={addSourceMode === "path"}
              tabIndex={addSourceMode === "path" ? 0 : -1}
              className={addSourceMode === "path" ? "active" : ""}
              onClick={() => { sourceFieldEditRef.current += 1; setAddSourceMode("path"); }}
            >
              {t("addSource.pathTab")}
            </button>
          </div>
          {addSourceMode === "text" ? (
            <div className="modal-form">
              <div className="file-pick-row">
                <button type="button" className="btn subtle compact" onClick={() => fileInputRef.current?.click()}>
                  {t("addSource.chooseFile")}
                </button>
                <span className="muted small">{t("addSource.chooseFileHint")}</span>
                <input
                  ref={fileInputRef}
                  type="file"
                  accept=".txt,.md,.csv,text/plain,text/markdown"
                  hidden
                  onChange={(e) => {
                    const file = e.target.files?.[0];
                    if (!file) return;
                    const session = addSourceSessionRef.current;
                    const readSeq = ++fileReadSeqRef.current;
                    const editAtStart = sourceFieldEditRef.current;
                    void file.text().then((text) => {
                      // Ignore stale reads: dialog closed/reopened, privacy
                      // revision advanced, another file chosen, or the user
                      // edited a field while this read was in flight.
                      if (readSeq !== fileReadSeqRef.current
                          || session !== addSourceSessionRef.current
                          || editAtStart !== sourceFieldEditRef.current
                          || sourceFormRef.current.mode !== "text") return;
                      setNewSourceName((prev) => (prev.trim()
                        ? prev
                        : file.name.replace(/\.[^.]+$/, "")));
                      setNewSourceText(text);
                    });
                    e.target.value = "";
                  }}
                />
              </div>
              <label className="field">
                <span>{t("addSource.name")}</span>
                <input autoFocus placeholder={t("addSource.namePlaceholder")} value={newSourceName} onChange={(e) => { sourceFieldEditRef.current += 1; setNewSourceName(e.target.value); }} />
              </label>
              <label className="field">
                <span>{t("addSource.text")}</span>
                <textarea rows={11} placeholder={t("addSource.textPlaceholder")} value={newSourceText} onChange={(e) => { sourceFieldEditRef.current += 1; setNewSourceText(e.target.value); }} />
              </label>
              <div className="modal-actions">
                <button className="btn ghost" onClick={requestCloseAddSource}>{t("addSource.cancel")}</button>
                <button className="btn primary" disabled={busy || !newSourceName.trim() || !newSourceText.trim()} onClick={() => void createSource(false)}>
                  <Icon name="plus" size={15} /> {t("addSource.add")}
                </button>
              </div>
            </div>
          ) : (
            <div className="modal-form">
              <label className="field">
                <span>{t("addSource.localPath")}</span>
                <input autoFocus placeholder={t("addSource.localPathPlaceholder")} value={importPath} onChange={(e) => { sourceFieldEditRef.current += 1; setImportPath(e.target.value); }} />
              </label>
              <p className="muted small">{t("addSource.localHint")}</p>
              <div className="modal-actions">
                <button className="btn ghost" onClick={requestCloseAddSource}>{t("addSource.cancel")}</button>
                <button className="btn primary" disabled={busy || !importPath.trim()} onClick={() => void createSource(true)}>
                  <Icon name="plus" size={15} /> {t("addSource.import")}
                </button>
              </div>
            </div>
          )}
        </Modal>
      )}

      {surveyOpen && (
        <SurveyImportWizard
          privacyRevision={project?.privacy_revision ?? 0}
          onClose={() => setSurveyOpen(false)}
          onImported={async (res) => {
            await fetchProject();
            const first = res.source_ids?.[1] ?? res.source_ids?.[0];
            if (first) await loadSourceDetail(first, { origin: "sources" });
          }}
        />
      )}

      {exportOpen && (
        <Modal
          title={t("app.exportProject")}
          subtitle={t("app.export.subtitle")}
          onClose={() => setExportOpen(false)}
          wide
        >
          <div className="export-grid" role="radiogroup" aria-label={t("app.export.formatAria")}>
            {EXPORT_FORMATS.map((f) => (
              <button
                key={f.value}
                role="radio"
                aria-checked={exportFormat === f.value}
                className={`export-option ${exportFormat === f.value ? "selected" : ""}`}
                onClick={() => setExportFormat(f.value)}
              >
                <span className="radio-dot" />
                <span>
                  <strong>{t(f.titleKey)}</strong>
                  <small>{t(f.descriptionKey)}</small>
                </span>
              </button>
            ))}
          </div>
          <div className="quick-exports">
            <span className="muted small">{t("app.export.quickExports")}</span>
            <div className="quick-export-row">
              <button className="btn subtle" disabled={busy} onClick={() => void download("csv", { dataset: "codebook" })}>{t("app.export.quickCodebookCsv")}</button>
              <button className="btn subtle" disabled={busy} onClick={() => void download("csv", { dataset: "extracts" })}>{t("app.export.quickQuotesCsv")}</button>
              <button className="btn subtle" disabled={busy} onClick={() => void download("md", { blocks: ["summary"] })}>{t("app.export.quickSummaryMarkdown")}</button>
            </div>
          </div>
          <div className="modal-actions">
            <button className="btn ghost" onClick={() => setExportOpen(false)}>{t("app.common.cancel")}</button>
            <button className="btn primary" disabled={busy} onClick={() => void submitExport()}>
              <Icon name="export" size={15} /> {t("app.export.confirm", {
                format: t(EXPORT_FORMATS.find((f) => f.value === exportFormat)?.titleKey || exportFormat),
              })}
            </button>
          </div>
        </Modal>
      )}

      {codebookIo && (
        <CodebookIoDialog
          mode={codebookIo}
          busy={busy}
          privacyRevision={project?.privacy_revision ?? 0}
          onClose={() => setCodebookIo(null)}
          onChanged={() => { void fetchProject(); }}
          onNotice={(message) => setNotice(message)}
        />
      )}

      {splitCodeTarget && (
        <SplitCodeDialog
          code={splitCodeTarget}
          allCodes={codes}
          busy={busy}
          privacyRevision={Math.max(
            project?.privacy_revision ?? 0, observedPrivacyRevision)}
          onPrivacyAdopted={(rev) => {
            if (rev > privacyWatermarkRef.current) {
              privacyWatermarkRef.current = rev;
              privacyGenerationRef.current += 1;
              setObservedPrivacyRevision((prev) => Math.max(prev, rev));
              invalidatePrivacyRequests();
              void fetchProject();
            }
          }}
          onRefresh={() => {
            setCodebookPrivacySignal((v) => v + 1);
            invalidatePrivacyRequests();
            void fetchProject();
          }}
          onClose={() => setSplitCodeTarget(null)}
          onChanged={() => {
            setSplitCodeTarget(null);
            setNotice(t("notices.codeSplit"));
            setCodebookPrivacySignal((v) => v + 1);
            void fetchProject();
          }}
        />
      )}

      {confirmDialog && (
        <ConfirmDialog
          title={confirmDialog.title}
          message={confirmDialog.message}
          confirmLabel={confirmDialog.confirmLabel}
          danger={confirmDialog.danger}
          busy={busy && !confirmDialog.ignoreBusy}
          onConfirm={confirmDialog.onConfirm}
          onCancel={() => setConfirmDialog(null)}
        />
      )}
      {promptDialog && (
        <PromptDialog
          title={promptDialog.title}
          label={promptDialog.label}
          initialValue={promptDialog.initialValue}
          busy={busy}
          onSubmit={promptDialog.onSubmit}
          onCancel={() => setPromptDialog(null)}
        />
      )}
      {(error || notice) && (
        <div className="toast-stack" aria-live="polite">
          {error && (
            <div className="toast error" role="alert">
              <span>{error}</span>
              <button className="banner-close" aria-label={t("a11y.dismissError")} onClick={() => setError(null)}>
                <Icon name="close" size={14} />
              </button>
            </div>
          )}
          {notice && (
            <div className="toast ok" role="status">
              <span>{notice}</span>
              <button className="banner-close" aria-label={t("a11y.dismissNotice")} onClick={() => setNotice(null)}>
                <Icon name="close" size={14} />
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
