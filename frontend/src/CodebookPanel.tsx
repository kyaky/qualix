import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { createPortal } from "react-dom";
import { focusableElements } from "./components/Modal";
import { isHiddenSubtree } from "./modalOpen";
import {
  ApiError,
  apiV1,
  type CodebookTreeNode,
  type CodebookTree,
  type CodeCounts,
  type CodeDetailResponse,
  type CodeRow,
  type ReferenceRow,
} from "./api";
import { useI18n } from "./i18n";

const PALETTE = [
  "#d9e8f5", "#f6dcd0", "#dff0d8", "#f3e3b5",
  "#e7daf5", "#d6eef0", "#f5d9e6", "#e2e0d4",
  "#f9e0c8", "#cfe6d7", "#e4d6c4", "#d5d9f0",
  "#f2d5cf", "#c9dfef", "#e8e3c9", "#dde5d0",
];

function errorText(e: unknown): string {
  if (e instanceof ApiError) return e.message;
  return e instanceof Error ? e.message : String(e);
}

function argbToHex(argb: number | null | undefined): string | null {
  if (typeof argb !== "number" || !Number.isFinite(argb)) return null;
  return `#${(argb & 0xffffff).toString(16).padStart(6, "0")}`;
}

function hexToArgb(hex: string): number | null {
  const m = /^#?([0-9a-fA-F]{6})$/.exec(hex.trim());
  if (!m) return null;
  return (((0xff << 24) | parseInt(m[1], 16)) >>> 0);
}

function colorStyle(node: CodebookTreeNode): string {
  const hex = argbToHex(node.color_argb);
  if (hex) return `${hex}cc`;
  if (node.type !== "code") return "transparent";
  let h = 0;
  for (const ch of node.id) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return `${PALETTE[h % PALETTE.length]}cc`;
}

function fmt(n: number): string {
  return n.toLocaleString();
}

function pct(part: number, total: number): string {
  return total > 0 ? `${Math.round((part / total) * 100)}%` : "0%";
}

interface Draft {
  name: string;
  nickname: string;
  description: string;
  role: "theme" | "category";
  aggregate: boolean;
  color: string; // hex or "" for none
  parentId: string; // "" = top level
}

function draftFromNode(node: CodebookTreeNode): Draft {
  return {
    name: node.name,
    nickname: node.nickname || "",
    description: node.description || "",
    role: node.role === "category" ? "category" : "theme",
    aggregate: Boolean(node.aggregate),
    color: argbToHex(node.color_argb) || "",
    parentId: node.parent_id || "",
  };
}

function draftsEqual(a: Draft, b: Draft): boolean {
  return a.name === b.name && a.nickname === b.nickname
    && a.description === b.description && a.role === b.role
    && a.aggregate === b.aggregate && a.color === b.color
    && a.parentId === b.parentId;
}

interface Props {
  active: boolean;
  busy: boolean;
  projectKey: string;
  privacyRevision: number;
  refreshKey: number;
  onChanged: () => void;
  onNotice: (message: string) => void;
  onOpenSplit: (code: CodeRow) => void;
  onOpenExport: () => void;
  onOpenImport: () => void;
  onOpenSource: (sourceId: string) => void;
  onPrivacyAdopted?: (revision: number) => void;
  privacySignal?: number;
}

interface PendingConfirm {
  title: string;
  message: ReactNode;
  actions: Array<{ label: string; kind: "primary" | "danger" | "ghost"; run: () => void }>;
}

export default function CodebookPanel({
  active, busy, projectKey, privacyRevision, refreshKey,
  onChanged, onNotice, onOpenSplit, onOpenExport, onOpenImport, onOpenSource,
  onPrivacyAdopted, privacySignal = 0,
}: Props) {
  const { t } = useI18n();
  const [tree, setTree] = useState<CodebookTree | null>(null);
  const [prefs, setPrefs] = useState<Awaited<ReturnType<typeof apiV1.codingPrefs>> | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busyLocal, setBusyLocal] = useState(false);
  const [view, setView] = useState<"tree" | "table">("tree");
  const [sort, setSort] = useState<"path" | "name" | "references">("path");
  const [query, setQuery] = useState("");
  const [expanded, setExpanded] = useState<Set<string> | null>(null);
  const [tableScrollTop, setTableScrollTop] = useState(0);
  const [treeScrollTop, setTreeScrollTop] = useState(0);
  const [virtualViewport, setVirtualViewport] = useState(620);
  const tableWrapRef = useRef<HTMLDivElement | null>(null);
  const treeWrapRef = useRef<HTMLDivElement | null>(null);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const [focusId, setFocusId] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<CodeDetailResponse | null>(null);
  const [refsPage, setRefsPage] = useState(1);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [savedDraft, setSavedDraft] = useState<Draft | null>(null);
  const [renaming, setRenaming] = useState<{ id: string; value: string; rev: number } | null>(null);
  const [createOpen, setCreateOpen] = useState<null | {
    kind: "code" | "folder";
    parent: string;
    another: boolean;
  }>(null);
  const [createForm, setCreateForm] = useState({
    name: "", parent: "", description: "", nickname: "",
    role: "theme" as "theme" | "category", aggregate: false, color: "",
    folderName: "",
  });
  const [createError, setCreateError] = useState<string | null>(null);
  const [moveOpen, setMoveOpen] = useState<null | {
    id: string; name: string; kind: "code" | "folder"; target: string;
    place: "end" | "before" | "after"; sibling: string;
  }>(null);
  const [deleteOpen, setDeleteOpen] = useState<null | {
    node: CodebookTreeNode;
    strategy: "delete_subtree" | "promote_children";
    reassign: string;
    autonomy: boolean;
  }>(null);
  const [deletePreview, setDeletePreview] = useState<Awaited<
    ReturnType<typeof apiV1.codebookDeletePreview>
  > | null>(null);
  const deletePreviewSeqRef = useRef(0);
  const [mergeOpen, setMergeOpen] = useState<null | {
    target: string; sources: string[];
  }>(null);
  const [mergePartial, setMergePartial] = useState<string | null>(null);
  const [mergePreview, setMergePreview] = useState<Array<{
    source: string; counts: Record<string, number>;
    warnings: string[]; blockers: string[]; can: boolean;
    fingerprint: string;
  }> | null>(null);
  const [helpOpen, setHelpOpen] = useState(false);
  const [toast, setToast] = useState<{ msg: string; undo?: boolean } | null>(null);
  const [confirm, setConfirm] = useState<PendingConfirm | null>(null);
  const [dragOver, setDragOver] = useState<{ id: string; zone: "before" | "after" | "inside" } | null>(null);
  const dragIdRef = useRef<string | null>(null);
  const rowRefs = useRef<Map<string, HTMLElement>>(new Map());
  const dirtyRef = useRef(false);
  const draftNodeRef = useRef<string | null>(null);
  const draftOwnerRef = useRef<{ id: string; draft: Draft; rev: number } | null>(null);
  const prevPrivacyRef = useRef<number>(privacyRevision);
  const mergeReqRef = useRef<string>("");
  const toastTimer = useRef<number | null>(null);

  const busyNow = busy || busyLocal;

  // Keyboard accessibility for the panel's inline dialogs: Escape closes the
  // topmost dialog, Tab is trapped inside the open `.modal`, focus moves into
  // the dialog on open and is restored when it closes.
  const anyDialogOpen = Boolean(
    confirm || createOpen || moveOpen || deleteOpen || mergeOpen || helpOpen);
  useEffect(() => {
    // The panel stays mounted inside a [hidden] wrapper when another tab is
    // active (e.g. an async "Open source" switches to Sources): a dialog in
    // this hidden subtree must never trap Tab/Escape for the visible page.
    if (!anyDialogOpen || !active) return;
    const previous = document.activeElement as HTMLElement | null;
    const currentModal = () => {
      const modals = Array.from(
        document.querySelectorAll<HTMLElement>(".modal"),
      ).filter((el) => !isHiddenSubtree(el));
      return modals.length ? modals[modals.length - 1] : null;
    };
    const modal = currentModal();
    if (modal && !modal.contains(document.activeElement)) {
      (focusableElements(modal)[0] ?? modal).focus();
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (!active) return;
      const top = currentModal();
      if (!top || isHiddenSubtree(top)) return;
      // Composing Escape/Enter (IME) must never close dialogs or commit
      // edits mid-composition.
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        if (confirm) { setConfirm(null); return; }
        if (helpOpen) { setHelpOpen(false); return; }
        if (mergeOpen && !busyNow) { setMergeOpen(null); setMergePreview(null); setMergePartial(null); return; }
        if (deleteOpen) { setDeleteOpen(null); return; }
        if (moveOpen) { setMoveOpen(null); return; }
        if (createOpen) { setCreateOpen(null); return; }
        return;
      }
      if (e.key !== "Tab") return;
      const items = focusableElements(top);
      if (items.length === 0) {
        e.preventDefault();
        top.focus();
        return;
      }
      const first = items[0];
      const last = items[items.length - 1];
      const activeEl = document.activeElement as HTMLElement | null;
      if (!activeEl || !items.includes(activeEl)) {
        // Focus sits on the dialog root or outside the focusable list: wrap
        // instead of letting Tab escape into the page behind the dialog.
        e.preventDefault();
        (e.shiftKey ? last : first).focus();
        return;
      }
      if (e.shiftKey && activeEl === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && activeEl === last) {
        e.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", onKeyDown, true);
    return () => {
      document.removeEventListener("keydown", onKeyDown, true);
      if (previous && previous.isConnected && !isHiddenSubtree(previous)) {
        previous.focus();
      }
    };
  }, [anyDialogOpen, active, confirm, createOpen, moveOpen, deleteOpen, mergeOpen,
      helpOpen, busyNow]);

  const draftKey = (id: string) =>
    `qualix-codebook-draft:${projectKey}:${id}`;

  // Withdrawal must invalidate every stored draft for this project, even
  // ones written before this mount (the marker survives reloads).
  const draftRevKey = `qualix-codebook-draft-rev:${projectKey}`;
  useEffect(() => {
    let last = 0;
    try {
      last = Number(window.sessionStorage.getItem(draftRevKey) || 0) || 0;
    } catch { /* ignore */ }
    if (privacyRevision > last) {
      try {
        const prefix = `qualix-codebook-draft:${projectKey}:`;
        const doomed: string[] = [];
        for (let i = 0; i < window.sessionStorage.length; i += 1) {
          const key = window.sessionStorage.key(i);
          if (key && key.startsWith(prefix)) doomed.push(key);
        }
        for (const key of doomed) window.sessionStorage.removeItem(key);
        window.sessionStorage.setItem(draftRevKey, String(privacyRevision));
      } catch { /* ignore */ }
    }
  }, [privacyRevision, draftRevKey, projectKey]);

  const updateDraft = useCallback((next: Draft | null | ((d: Draft | null) => Draft | null)) => {
    if (drawerStaleRef.current || !privacySyncedRef.current) return;
    setDraft((prev) => {
      const value = typeof next === "function" ? next(prev) : next;
      draftOwnerRef.current = value
        ? { id: draftNodeRef.current || "", draft: value,
            rev: privacyRevRef.current }
        : null;
      return value;
    });
  }, []);

  const syncDraftParent = useCallback((id: string, parentId: string | null) => {
    if (draftNodeRef.current !== id) return;
    updateDraft((d) => (d ? { ...d, parentId: parentId || "" } : d));
    setSavedDraft((sd) => (sd ? { ...sd, parentId: parentId || "" } : sd));
    // updateDraft expects a value, not an updater; resolve it synchronously.
  }, [updateDraft]);

  const showToast = useCallback((msg: string, undo?: boolean) => {
    setToast({ msg, undo });
    if (toastTimer.current) window.clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => setToast(null), 7000);
  }, []);

  const loadSeqRef = useRef(0);
  const [privacySynced, setPrivacySynced] = useState(true);
  const [treeEpoch, setTreeEpoch] = useState(0);
  const lastAppliedRevRef = useRef(privacyRevision);
  const privacySyncedRef = useRef(true);
  privacySyncedRef.current = privacySynced;
  const syncRevRef = useRef(privacyRevision);
  useEffect(() => {
    if (syncRevRef.current === privacyRevision) return;
    syncRevRef.current = privacyRevision;
    setPrivacySynced(false);
    // Close every dialog that captured pre-withdrawal names/paths/previews.
    setCreateOpen(null);
    setCreateError(null);
    setMoveOpen(null);
    setDeleteOpen(null);
    setDeletePreview(null);
    setMergeOpen(null);
    setMergePreview(null);
    setMergePartial(null);
    setSelectedIds(new Set());
    setToast(null);
    setError(null);
    setTree(null); // cached names/descriptions must not be filterable while stale
    deletePreviewSeqRef.current += 1;
  }, [privacyRevision]);
  const [drawerStale, setDrawerStale] = useState(false);
  const drawerStaleRef = useRef(false);
  drawerStaleRef.current = drawerStale;
  const privacyRevRef = useRef(privacyRevision);
  privacyRevRef.current = privacyRevision;
  // Drop every stale dialog/selection/draft and hand a newer privacy revision
  // to the host; usable from any tree response (even superseded ones).
  const adoptRemoteRevision = useCallback((remoteRev: number) => {
    onPrivacyAdopted?.(remoteRev);
    setMoveOpen(null);
    setDeleteOpen(null);
    setDeletePreview(null);
    setMergeOpen(null);
    setMergePreview(null);
    setMergePartial(null);
    setCreateOpen(null);
    setCreateError(null);
    setSelectedId(null);
    setSelectedIds(new Set());
    setRenaming(null);
    setDraft(null);
    setSavedDraft(null);
    draftNodeRef.current = null;
    draftOwnerRef.current = null;
    setToast(null);
    setError(null);
  }, [onPrivacyAdopted]);
  const load = useCallback(async (opts?: { silent?: boolean }) => {
    const seq = ++loadSeqRef.current;
    setDrawerStale(true);
    if (!opts?.silent) setLoading(true);
    try {
      // Prefer the tree; preferences must never block privacy adoption.
      const prefsPromise = apiV1.codingPrefs().catch(() => null);
      const t = await apiV1.codebookTree({ sort });
      const remoteRev = typeof t.privacy_revision === "number"
        ? t.privacy_revision : 0;
      if (seq !== loadSeqRef.current) {
        // Superseded request: still never discard a newer privacy revision.
        if (remoteRev > privacyRevRef.current) adoptRemoteRevision(remoteRev);
        return;
      }
      const newerRev = remoteRev > privacyRevRef.current;
      if (newerRev) adoptRemoteRevision(remoteRev);
      setTree(t);
      void prefsPromise.then((p) => {
        if (p && seq === loadSeqRef.current) setPrefs(p);
      });
      setRenaming(null); // a refresh may redact the name being edited
      setDrawerStale(false);
      if (!newerRev) setPrivacySynced(true);
      if (lastAppliedRevRef.current !== privacyRevRef.current) {
        // Rebuild the drawer from the freshly redacted tree even when the
        // code's modified_at (second precision) did not change.
        lastAppliedRevRef.current = privacyRevRef.current;
        setTreeEpoch((e) => e + 1);
      }
      if (!newerRev) setError(null);
    } catch (e) {
      if (seq !== loadSeqRef.current) return;
      setError(errorText(e));
      if (!privacySyncedRef.current) {
        // A refresh after a privacy change failed: never keep showing the
        // pre-withdrawal tree or its descriptions.
        setTree(null);
        setSelectedId(null);
        setSelectedIds(new Set());
        setRenaming(null);
        setDraft(null);
        setSavedDraft(null);
        draftNodeRef.current = null;
        draftOwnerRef.current = null;
      }
    } finally {
      if (seq === loadSeqRef.current) setLoading(false);
    }
  }, [sort]);

  const act = useCallback(async (fn: () => Promise<void>, ok?: string) => {
    if (busyLocal) return;
    setBusyLocal(true);
    setError(null);
    const startRev = privacyRevRef.current;
    try {
      await fn();
      if (ok && privacyRevRef.current === startRev) showToast(ok);
    } catch (e) {
      if (privacyRevRef.current === startRev) setError(errorText(e));
    } finally {
      setBusyLocal(false);
      onChanged();
      void load({ silent: true });
    }
  }, [busyLocal, onChanged, showToast, load]);

  useEffect(() => { void load(); }, [load, refreshKey, privacyRevision]);
  const quarantineRef = useRef<number>(privacySignal);
  useEffect(() => {
    if (privacySignal === quarantineRef.current) return;
    quarantineRef.current = privacySignal;
    // A privacy conflict detected elsewhere (e.g. split submit) must hide and
    // lock the cached tree/drafts immediately, until a fresh tree arrives.
    setPrivacySynced(false);
    setMoveOpen(null);
    setDeleteOpen(null);
    setDeletePreview(null);
    setMergeOpen(null);
    setMergePreview(null);
    setMergePartial(null);
    setCreateOpen(null);
    setCreateError(null);
    setSelectedId(null);
    setSelectedIds(new Set());
    setRenaming(null);
    setDraft(null);
    setSavedDraft(null);
    draftNodeRef.current = null;
    draftOwnerRef.current = null;
    setToast(null);
    setError(null);
    setTree(null); // no cached names/paths may leak via the filter while locked
    void load();
  }, [privacySignal, load]);

  const byId = useMemo(() => {
    const map = new Map<string, CodebookTreeNode>();
    for (const n of tree?.flat || []) map.set(n.id, n);
    return map;
  }, [tree]);

  // Expand defaults: first two levels on first load.
  useEffect(() => {
    if (!tree) return;
    setExpanded((prev) => {
      if (prev) return prev;
      const next = new Set<string>();
      for (const n of tree.flat) {
        if (n.depth < 2 && (n.children?.length || n.has_children)) next.add(n.id);
      }
      return next;
    });
  }, [tree]);

  const parentOf = useCallback((id: string): string | null =>
    byId.get(id)?.parent_id ?? null, [byId]);

  const ancestorsOf = useCallback((id: string): string[] => {
    const out: string[] = [];
    let cur = parentOf(id);
    const seen = new Set<string>();
    while (cur && !seen.has(cur)) {
      seen.add(cur);
      out.push(cur);
      cur = parentOf(cur);
    }
    return out;
  }, [parentOf]);

  const descendantIds = useCallback((id: string): Set<string> => {
    const out = new Set<string>();
    for (const n of tree?.flat || []) {
      if (n.path.startsWith(`${byId.get(id)?.path ?? ""}\\`)) out.add(n.id);
    }
    return out;
  }, [tree, byId]);

  // Filtering: keep nodes that match or have a matching descendant.
  const filteredFlat = useMemo(() => {
    const all = tree?.flat || [];
    const q = query.trim().toLowerCase();
    if (!q) return all;
    const keep = new Set<string>();
    for (const n of all) {
      const hay = `${n.name} ${n.path} ${n.nickname} ${n.description}`.toLowerCase();
      if (hay.includes(q)) {
        keep.add(n.id);
        for (const a of ancestorsOf(n.id)) keep.add(a);
      }
    }
    return all.filter((n) => keep.has(n.id));
  }, [tree, query, ancestorsOf]);

  const visibleIds = useMemo(
    () => new Set(filteredFlat.map((n) => n.id)),
    [filteredFlat],
  );

  // Drop hidden selections when the filter changes.
  useEffect(() => {
    setSelectedIds((prev) => {
      const next = new Set([...prev].filter((id) => visibleIds.has(id)));
      return next.size === prev.size ? prev : next;
    });
  }, [visibleIds]);

  const isExpanded = useCallback((id: string): boolean => {
    if (query.trim()) return true;
    return Boolean(expanded?.has(id));
  }, [expanded, query]);

  const toggleExpanded = useCallback((id: string) => {
    setExpanded((prev) => {
      const next = new Set(prev || []);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  const collapseAll = () => setExpanded(new Set());
  const expandAll = () => setExpanded(new Set((tree?.flat || []).map((n) => n.id)));

  const effectiveExpanded = useMemo(() => {
    const base = expanded || new Set<string>();
    if (!query.trim()) return base;
    const next = new Set(base);
    for (const n of filteredFlat) if (n.has_children) next.add(n.id);
    return next;
  }, [expanded, query, filteredFlat]);

  // Visible rows honour collapse state.
  const visibleRows = useMemo(() => {
    const rows: CodebookTreeNode[] = [];
    const hidden = new Set<string>();
    for (const n of filteredFlat) {
      if (n.depth === 0) {
        rows.push(n);
        continue;
      }
      let p = parentOf(n.id);
      let visible = true;
      while (p) {
        if (hidden.has(p) || (p !== undefined && !effectiveExpanded.has(p) && byId.has(p))) {
          visible = false;
          break;
        }
        p = parentOf(p);
      }
      if (visible) rows.push(n);
    }
    return rows;
  }, [filteredFlat, effectiveExpanded, parentOf, byId]);

  // Ensure the focused row stays visible.
  useEffect(() => {
    if (!focusId || !visibleRows.some((n) => n.id === focusId)) {
      setFocusId(visibleRows[0]?.id ?? null);
    }
  }, [visibleRows, focusId]);

  const primaryNode = selectedId ? byId.get(selectedId) ?? null : null;

  // Draft lifecycle for the properties drawer.
  useEffect(() => {
    const privacyChanged = prevPrivacyRef.current !== privacyRevision;
    prevPrivacyRef.current = privacyRevision;
    if (!selectedId || !primaryNode) {
      setDraft(null);
      setSavedDraft(null);
      if (privacyChanged) {
        draftNodeRef.current = null;
        draftOwnerRef.current = null;
        setSelectedId(null);
        setRenaming(null);
      }
      return;
    }
    let restored: Draft | null = null;
    if (privacyChanged) {
      // Withdrawal may redact names/descriptions: never resurrect any stored
      // draft for this project, not just the open one.
      try {
        const prefix = `qualix-codebook-draft:${projectKey}:`;
        const doomed: string[] = [];
        for (let i = 0; i < window.sessionStorage.length; i += 1) {
          const key = window.sessionStorage.key(i);
          if (key && key.startsWith(prefix)) doomed.push(key);
        }
        for (const key of doomed) window.sessionStorage.removeItem(key);
      } catch { /* ignore */ }
      // Never rebuild the form from a possibly-stale tree: close the drawer
      // and drop any pending edit/confirmation.
      draftNodeRef.current = null;
      draftOwnerRef.current = null;
      setDraft(null);
      setSavedDraft(null);
      setSelectedId(null);
      setRenaming(null);
      return;
    } else {
      try {
        const raw = window.sessionStorage.getItem(draftKey(selectedId));
        if (raw) restored = JSON.parse(raw) as Draft;
      } catch { /* ignore */ }
    }
    const base = draftFromNode(primaryNode);
    draftNodeRef.current = selectedId;
    setSavedDraft(base);
    const chosen = restored && !draftsEqual(restored, base) ? restored : base;
    draftOwnerRef.current = { id: selectedId, draft: chosen,
      rev: privacyRevRef.current };
    setDraft(chosen);
    setRefsPage(1);
    if (primaryNode.type !== "code") {
      setDetail(null);
      return;
    }
    let cancelled = false;
    setDetail(null);
    void apiV1.codeDetail(selectedId).then((d) => {
      if (!cancelled) setDetail(d);
    }).catch(() => { /* drawer still works without refs */ });
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedId, primaryNode?.id, primaryNode?.modified_at,
      privacyRevision, projectKey, treeEpoch]);

  const draftRef = useRef<Draft | null>(null);
  draftRef.current = draft;
  const dirty = Boolean(draft && savedDraft && !draftsEqual(draft, savedDraft));
  dirtyRef.current = dirty;

  useEffect(() => {
    if (!selectedId || !dirty || !draft) return;
    // Only persist drafts owned by the currently selected node; the owner
    // token is stamped by the drawer effect/updateDraft so a stale draft can
    // never land under a newly selected node.
    const owner = draftOwnerRef.current;
    if (!owner || owner.id !== selectedId || owner.draft !== draft) return;
    try {
      window.sessionStorage.setItem(draftKey(selectedId), JSON.stringify(draft));
    } catch { /* ignore */ }
  }, [draft, dirty, selectedId, draftKey]);

  // A draft reverted to clean values must not linger: otherwise a privacy
  // withdrawal could later resurrect the stale snapshot.
  useEffect(() => {
    if (dirty || !selectedId) return;
    const owner = draftOwnerRef.current;
    if (owner && owner.id !== selectedId) return;
    try { window.sessionStorage.removeItem(draftKey(selectedId)); } catch { /* ignore */ }
  }, [dirty, selectedId, draftKey]);

  useEffect(() => {
    // A privacy change invalidates any inline rename started before it.
    setRenaming(null);
  }, [privacyRevision]);

  useEffect(() => {
    if (!dirty) return;
    const onUnload = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", onUnload);
    return () => window.removeEventListener("beforeunload", onUnload);
  }, [dirty]);

  const saveDraft = async (expectedPrivacy?: number) => {
    const draft = draftRef.current; // latest draft, not the confirm-time one
    if (!selectedId || !draft || !primaryNode) return;
    if (!privacySyncedRef.current) {
      throw new Error(t("codebook.error.privacySaving"));
    }
    const owner = draftOwnerRef.current;
    if (owner && owner.rev !== privacyRevRef.current) {
      throw new Error(t("codebook.error.privacyReviewSave"));
    }
    if (expectedPrivacy !== undefined && expectedPrivacy !== privacyRevision) {
      throw new Error(t("codebook.error.privacyReviewSave"));
    }
    if (draftNodeRef.current !== selectedId) {
      throw new Error(t("codebook.error.drawerChanged"));
    }
    const node = primaryNode;
    if (!draft.name.trim()) throw new Error(t("codebook.error.codeNameRequired"));
    if (node.type === "folder") {
      const body: { name?: string; parent_id?: string | null } = {};
      if (draft.name.trim() !== node.name) body.name = draft.name.trim();
      if ((draft.parentId || null) !== (node.parent_id || null)) {
        body.parent_id = draft.parentId || null;
      }
      if (Object.keys(body).length) {
        await apiV1.updateItem(node.id, {
          ...body, expected_privacy_revision: privacyRevRef.current,
        });
      }
    } else {
      const color = draft.color ? hexToArgb(draft.color) : null;
      await apiV1.updateCode(node.id, {
        name: draft.name.trim(),
        description: draft.description,
        nickname: draft.nickname.trim(),
        role: draft.role,
        aggregate: draft.aggregate,
        expected_privacy_revision: privacyRevRef.current,
        ...(draft.color !== argbToHex(node.color_argb) || ""
          ? { color_argb: color }
          : {}),
      });
      if ((draft.parentId || null) !== (node.parent_id || null)) {
        await apiV1.moveCode(node.id, { parent_id: draft.parentId || null });
      }
    }
    try { window.sessionStorage.removeItem(draftKey(node.id)); } catch { /* ignore */ }
  };

  const requestDrawerSwitch = (next: () => void) => {
    if (!dirty) { next(); return; }
    setConfirm({
      title: t("codebook.confirm.discardTitle"),
      message: t("codebook.confirm.discardBody"),
      actions: [
        { label: t("codebook.action.save"), kind: "primary", run: () => {
          setConfirm(null);
          const rev = privacyRevision;
          const startId = selectedId;
          void act(async () => {
            await saveDraft(rev);
            if (draftNodeRef.current === startId) next();
          }, t("codebook.notice.codeUpdated"));
        } },
        { label: t("codebook.action.discard"), kind: "danger", run: () => {
          setConfirm(null);
          if (!privacySyncedRef.current || draftNodeRef.current !== selectedId) {
            // Privacy changed while the confirmation was open: the drawer is
            // being closed by the privacy handler; do not switch to `next`.
            return;
          }
          if (selectedId) {
            try { window.sessionStorage.removeItem(draftKey(selectedId)); } catch { /* ignore */ }
          }
          next();
        } },
        { label: t("codebook.action.cancel"), kind: "ghost", run: () => setConfirm(null) },
      ],
    });
  };

  const selectNode = (id: string, opts?: { additive?: boolean; range?: boolean }) => {
    if (!privacySyncedRef.current) {
      showToast(t("codebook.error.privacyOpen"));
      return;
    }
    requestDrawerSwitch(() => {
      setSelectedId(id);
      setFocusId(id);
      if (opts?.additive) {
        setSelectedIds((prev) => {
          const next = new Set(prev);
          if (next.has(id)) next.delete(id);
          else next.add(id);
          return next;
        });
      } else if (opts?.range) {
        const rows = visibleRows;
        const anchor = [...selectedIds][0];
        const ai = rows.findIndex((n) => n.id === anchor);
        const ci = rows.findIndex((n) => n.id === id);
        if (ai >= 0 && ci >= 0) {
          const [lo, hi] = ai < ci ? [ai, ci] : [ci, ai];
          setSelectedIds(new Set(rows.slice(lo, hi + 1).map((n) => n.id)));
        } else {
          setSelectedIds(new Set([id]));
        }
      } else {
        setSelectedIds(new Set([id]));
      }
    });
  };

  // -- keyboard tree navigation -------------------------------------------
  const onTreeKeyDown = (e: React.KeyboardEvent) => {
    if (renaming) return;
    const rows = visibleRows;
    if (!rows.length) return;
    const idx = rows.findIndex((n) => n.id === focusId);
    const move = (i: number) => {
      const node = rows[Math.max(0, Math.min(rows.length - 1, i))];
      if (node) { setFocusId(node.id); rowRefs.current.get(node.id)?.focus(); }
    };
    switch (e.key) {
      case "ArrowDown": e.preventDefault(); move(idx + 1); break;
      case "ArrowUp": e.preventDefault(); move(idx - 1); break;
      case "ArrowRight": {
        e.preventDefault();
        const node = rows[idx];
        if (node && node.has_children && !isExpanded(node.id)) toggleExpanded(node.id);
        else move(idx + 1);
        break;
      }
      case "ArrowLeft": {
        e.preventDefault();
        const node = rows[idx];
        if (node && node.has_children && isExpanded(node.id)) toggleExpanded(node.id);
        else if (node) {
          const pid = node.parent_id ? rows.findIndex((n) => n.id === node.parent_id) : -1;
          if (pid >= 0) move(pid);
        }
        break;
      }
      case "Home": e.preventDefault(); move(0); break;
      case "End": e.preventDefault(); move(rows.length - 1); break;
      case "Enter": {
        e.preventDefault();
        const node = rows[idx];
        if (node) selectNode(node.id);
        break;
      }
      case "F2": {
        e.preventDefault();
        const node = rows[idx];
        if (node && !node.system && !node.readonly
            && privacySyncedRef.current && !drawerStaleRef.current) {
          setRenaming({ id: node.id, value: node.name, rev: privacyRevRef.current });
        }
        break;
      }
      case "Delete": {
        e.preventDefault();
        const node = rows[idx];
        if (node && node.type === "code") openDelete(node);
        break;
      }
      case " ": {
        e.preventDefault();
        const node = rows[idx];
        if (node) {
          setSelectedIds((prev) => {
            const next = new Set(prev);
            if (next.has(node.id)) next.delete(node.id);
            else next.add(node.id);
            return next;
          });
          setFocusId(node.id);
        }
        break;
      }
      case "m": case "M": {
        if (e.ctrlKey || e.metaKey) {
          e.preventDefault();
          const node = rows[idx];
          if (node) openMove(node);
        }
        break;
      }
      case "Escape":
        e.preventDefault();
        setSelectedIds(new Set());
        break;
      default:
        break;
    }
  };

  const commitRename = () => {
    if (!renaming) return;
    const node = byId.get(renaming.id);
    const value = renaming.value.trim();
    setRenaming(null);
    if (!privacySyncedRef.current) return; // refresh pending after withdrawal
    if (renaming.rev !== privacyRevRef.current) return; // withdrawn name
    if (!node || !value || value === node.name) return;
    void act(async () => {
      if (node.type === "folder") {
        await apiV1.updateItem(node.id, {
          name: value, expected_privacy_revision: privacyRevRef.current,
        });
      } else {
        await apiV1.updateCode(node.id, {
          name: value, expected_privacy_revision: privacyRevRef.current,
        });
      }
    }, t("codebook.notice.renamed"));
  };

  // -- drag & drop ---------------------------------------------------------
  const canDropInside = (source: CodebookTreeNode, target: CodebookTreeNode): boolean => {
    if (source.id === target.id) return false;
    if (descendantIds(source.id).has(target.id)) return false;
    if (source.type === "folder") return target.type === "folder";
    return target.type === "folder" || target.type === "code";
  };

  const onDropOn = (target: CodebookTreeNode, zone: "before" | "after" | "inside") => {
    const sourceId = dragIdRef.current;
    dragIdRef.current = null;
    setDragOver(null);
    if (!sourceId) return;
    const source = byId.get(sourceId);
    if (!source || source.id === target.id) return;
    void act(async () => {
      if (source.type === "folder") {
        if (zone !== "inside" || !canDropInside(source, target)) {
          throw new Error(t("codebook.error.folderDropInside"));
        }
        await apiV1.updateItem(source.id, {
          parent_id: target.id,
          expected_privacy_revision: privacyRevRef.current,
        });
        syncDraftParent(source.id, target.id);
      } else if (zone === "inside") {
        if (!canDropInside(source, target)) {
          throw new Error(t("codebook.error.dropNotAllowed"));
        }
        await apiV1.moveCode(source.id, { parent_id: target.id });
        syncDraftParent(source.id, target.id);
      } else {
        await apiV1.moveCode(source.id, zone === "before" ? { before: target.id } : { after: target.id });
        syncDraftParent(source.id,
          target.parent_id === undefined ? null : target.parent_id);
      }
    }, t("codebook.notice.moved", { name: source.name }));
  };

  // -- dialogs -------------------------------------------------------------
  const openCreate = (kind: "code" | "folder", parent?: string) => {
    if (!privacySyncedRef.current || drawerStaleRef.current) {
      showToast(t("codebook.error.privacyAdd"));
      return;
    }
    setCreateForm({
      name: "", parent: parent || (primaryNode?.id || ""),
      description: "", nickname: "",
      role: primaryNode?.role === "category" ? "theme" : "theme",
      aggregate: false, color: "", folderName: "",
    });
    setCreateError(null);
    setCreateOpen({ kind, parent: parent || "", another: false });
  };

  const submitCreate = async (another: boolean) => {
    if (!createOpen) return;
    if (!privacySyncedRef.current) {
      throw new Error(t("codebook.error.privacyCreate"));
    }
    const startRev = privacyRevRef.current;
    const name = (createOpen.kind === "folder" ? createForm.folderName : createForm.name).trim();
    if (!name) throw new Error(t("codebook.error.enterName"));
    const parent = createForm.parent || null;
    let createdId = "";
    if (createOpen.kind === "folder") {
      const item = await apiV1.createItem({
        type: "folder", name, parent_id: parent,
        expected_privacy_revision: startRev,
      });
      createdId = item.item.id;
    } else {
      const item = await apiV1.createCode(name, parent, {
        expected_privacy_revision: startRev,
      });
      createdId = item.item.id;
      const color = createForm.color ? hexToArgb(createForm.color) : null;
      const needsPatch = createForm.description || createForm.nickname.trim()
        || createForm.role !== "theme" || createForm.aggregate
        || createForm.color;
      if (needsPatch && (startRev !== privacyRevRef.current
          || !privacySyncedRef.current)) {
        throw new Error(t("codebook.error.privacyCreatedMeta"));
      }
      if (needsPatch) {
        await apiV1.updateCode(createdId, {
          description: createForm.description,
          nickname: createForm.nickname.trim(),
          role: createForm.role,
          aggregate: createForm.aggregate,
          expected_privacy_revision: startRev,
          ...(createForm.color ? { color_argb: color } : {}),
        });
      }
    }
    if (startRev !== privacyRevRef.current || !privacySyncedRef.current) {
      throw new Error(t("codebook.error.privacyCreatedReopen", { name }));
    }
    setCreateError(null);
    if (another && createOpen.kind === "code") {
      setCreateForm((f) => ({ ...f, name: "", description: "", nickname: "" }));
      setCreateOpen({ ...createOpen, another: true });
      showToast(t("codebook.notice.codeCreated", { name }));
    } else {
      setCreateOpen(null);
      showToast(createOpen.kind === "folder"
        ? t("codebook.notice.folderCreated", { name })
        : t("codebook.notice.codeCreated", { name }));
    }
    void createdId;
  };

  const runCreate = async (another: boolean) => {
    setBusyLocal(true);
    setCreateError(null);
    try {
      await submitCreate(another);
      onChanged();
    } catch (e) {
      setCreateError(errorText(e));
    } finally {
      setBusyLocal(false);
      onChanged();
      void load({ silent: true });
    }
  };

  const openMove = (node: CodebookTreeNode) => {
    setMoveOpen({
      id: node.id, name: node.name, kind: node.type,
      target: node.parent_id || "", place: "end", sibling: "",
    });
  };

  const submitMove = async () => {
    if (!moveOpen) return;
    const startRev = privacyRevRef.current;
    if (!moveOpen.target) {
      if (moveOpen.kind === "folder") {
        await apiV1.updateItem(moveOpen.id, {
        parent_id: null, expected_privacy_revision: privacyRevRef.current,
      });
      } else {
        await apiV1.moveCode(moveOpen.id, { parent_id: null });
      }
      syncDraftParent(moveOpen.id, moveOpen.target || null);
    } else if (moveOpen.kind === "folder") {
      await apiV1.updateItem(moveOpen.id, {
        parent_id: moveOpen.target,
        expected_privacy_revision: privacyRevRef.current,
      });
      syncDraftParent(moveOpen.id, moveOpen.target || null);
    } else if (moveOpen.place === "end") {
      await apiV1.moveCode(moveOpen.id, { parent_id: moveOpen.target });
      syncDraftParent(moveOpen.id, moveOpen.target || null);
    } else {
      const sibling = moveOpen.sibling;
      if (!sibling) throw new Error(t("codebook.error.chooseSibling"));
      await apiV1.moveCode(moveOpen.id, moveOpen.place === "before"
        ? { before: sibling } : { after: sibling });
      const sib = byId.get(sibling);
      syncDraftParent(moveOpen.id, sib?.parent_id ?? (moveOpen.target || null));
    }
    const revOk = startRev === privacyRevRef.current
      && privacySyncedRef.current;
    setMoveOpen(null);
    if (revOk) showToast(t("codebook.notice.moved", { name: moveOpen.name }));
  };

  const fetchDeletePreview = (codeId: string, strategy: "delete_subtree" | "promote_children", reassign: string) => {
    const seq = ++deletePreviewSeqRef.current;
    const startRev = privacyRevRef.current;
    setDeletePreview(null);
    void apiV1.codebookDeletePreview({
      code_id: codeId, strategy,
      reassign_to: strategy === "promote_children" && reassign ? reassign : undefined,
      child_conflict: "rename",
    }).then((p) => {
      // Stale responses must never replace a refreshed preview with
      // pre-withdrawal counts.
      if (seq !== deletePreviewSeqRef.current) return;
      if (!privacySyncedRef.current || privacyRevRef.current !== startRev) return;
      setDeletePreview(p);
    }).catch((e) => {
      if (seq !== deletePreviewSeqRef.current) return;
      if (!privacySyncedRef.current || privacyRevRef.current !== startRev) return;
      setError(errorText(e));
    });
  };

  const openDelete = (node: CodebookTreeNode) => {
    setDeleteOpen({ node, strategy: "delete_subtree", reassign: "", autonomy: false });
    fetchDeletePreview(node.id, "delete_subtree", "");
  };

  const refreshDeletePreview = (strategy: "delete_subtree" | "promote_children", reassign: string) => {
    if (!deleteOpen) return;
    fetchDeletePreview(deleteOpen.node.id, strategy, reassign);
  };

  const submitDelete = async () => {
    if (!deleteOpen || !deletePreview) return;
    const startRev = privacyRevRef.current;
    const needsAutonomy = deletePreview.blockers.includes("autonomy_policy_references_codes");
    const hardBlockers = deletePreview.blockers.filter((b) =>
      !(b === "autonomy_policy_references_codes" && deleteOpen.autonomy));
    if (hardBlockers.length > 0) throw new Error(t("codebook.error.resolveBlockers"));
    const canConfirm = deletePreview.can_delete || (
      deleteOpen.autonomy && needsAutonomy && hardBlockers.length === 0);
    if (!canConfirm) throw new Error(t("codebook.error.resolveBlockers"));
    await apiV1.deleteCode(deleteOpen.node.id, {
      strategy: deleteOpen.strategy,
      reassign_to: deleteOpen.strategy === "promote_children" && deleteOpen.reassign
        ? deleteOpen.reassign : undefined,
      child_conflict: "rename",
      fingerprint: deletePreview.fingerprint,
      update_autonomy_policy: needsAutonomy && deleteOpen.autonomy ? true : undefined,
    });
    if (selectedId && (selectedId === deleteOpen.node.id
        || descendantIds(deleteOpen.node.id).has(selectedId))) {
      setSelectedId(null);
      setSelectedIds(new Set());
    }
    const revOk = startRev === privacyRevRef.current
      && privacySyncedRef.current;
    setDeleteOpen(null);
    if (revOk) showToast(t("codebook.notice.deleted", { name: deleteOpen.node.name }), true);
  };

  const mergeSourceIds = useMemo(() => {
    return [...selectedIds].filter((id) => {
      const n = byId.get(id);
      return n && n.type === "code" && n.role !== "category";
    });
  }, [selectedIds, byId]);

  const mergeSources = useMemo(() => mergeOpen?.sources || [], [mergeOpen]);

  const runMergePreview = async () => {
    if (!mergeOpen) return;
    const target = mergeOpen.target;
    if (!target) throw new Error(t("codebook.error.chooseMergeTarget"));
    const sources = mergeOpen.sources.filter((id) => id !== target);
    if (!sources.length) throw new Error(t("codebook.error.selectMergeSource"));
    const signature = `${target}|${[...sources].sort().join(",")}`;
    mergeReqRef.current = signature;
    const previews = await Promise.all(sources.map((id) =>
      apiV1.codebookDeletePreview({
        code_id: id, strategy: "promote_children",
        reassign_to: target, child_conflict: "rename",
      })));
    if (mergeReqRef.current !== signature) return; // selection changed mid-flight
    setMergePreview(previews.map((p, i) => ({
      source: sources[i], counts: p.counts, warnings: p.warnings,
      blockers: p.blockers, can: p.can_delete, fingerprint: p.fingerprint,
    })));
  };

  const submitMerge = async () => {
    if (!mergeOpen || !mergePreview) return;
    if (!privacySyncedRef.current) {
      throw new Error(t("codebook.error.privacyMerge"));
    }
    const startRev = privacyRevRef.current;
    const target = mergeOpen.target;
    const rows = [...mergePreview];
    const applied: string[] = [];
    try {
      for (let i = 0; i < rows.length; i += 1) {
        const row = rows[i];
        if (!row.can) {
          throw new Error(t("codebook.merge.cannot", {
            name: byId.get(row.source)?.name || row.source,
            blockers: row.blockers.join(", "),
          }));
        }
        // Verify the reviewed fingerprint before every apply.  Earlier merges
        // legitimately change the target, so later steps re-preview; but any
        // mismatch — including drift in the source itself — pauses the merge
        // with a refreshed preview instead of silently applying it.
        const fresh = await apiV1.codebookDeletePreview({
          code_id: row.source, strategy: "promote_children",
          reassign_to: target, child_conflict: "rename",
        });
        if (!fresh.can_delete) {
          throw new Error(t("codebook.merge.cannot", {
            name: byId.get(row.source)?.name || row.source,
            blockers: fresh.blockers.join(", "),
          }));
        }
        if (fresh.fingerprint !== row.fingerprint) {
          setMergePreview(rows
            .filter((r) => !applied.includes(r.source))
            .map((r) => (r.source === row.source ? {
              source: r.source, counts: fresh.counts,
              warnings: fresh.warnings, blockers: fresh.blockers,
              can: fresh.can_delete, fingerprint: fresh.fingerprint,
            } : r)));
          const changedName = byId.get(row.source)?.name || row.source;
          setMergePartial(
            t("codebook.merge.paused", { name: changedName })
            + (applied.length
              ? t("codebook.merge.pausedApplied", { count: applied.length })
              : t("codebook.merge.pausedRemain")));
          return;
        }
        await apiV1.deleteCode(row.source, {
          strategy: "promote_children", reassign_to: target,
          child_conflict: "rename", fingerprint: row.fingerprint,
        });
        applied.push(row.source);
      }
    } catch (e) {
      if (applied.length) {
        setMergePreview(rows.filter((r) => !applied.includes(r.source)));
        setMergePartial(t("codebook.merge.partialFailure", {
          applied: applied.length, total: rows.length, error: errorText(e),
        }));
        return;
      }
      throw e;
    }
    const revUnchanged = startRev === privacyRevRef.current
      && privacySyncedRef.current;
    if (revUnchanged && selectedId && mergeOpen.sources.includes(selectedId)) {
      setSelectedId(target);
    }
    setMergeOpen(null);
    setMergePreview(null);
    setSelectedIds(new Set());
    if (revUnchanged) {
      showToast(t("codebook.notice.merged", {
        count: rows.length, name: byId.get(target)?.name || target,
      }), true);
    }
  };

  const undoLast = async () => {
    await apiV1.undo();
    setToast(null);
    onNotice(t("codebook.notice.changeUndone"));
  };

  // -- render helpers ------------------------------------------------------
  const renderCounts = (label: string, c: CodeCounts, rollupAlso?: boolean) => (
    <div className="cb-count-block">
      <div className="cb-count-row">
        <span>{label}</span>
        <strong>{t("codebook.counts.refsSrc", {
          refs: fmt(c.references), sources: fmt(c.sources),
        })}</strong>
      </div>
      <div className="meter" role="progressbar" aria-valuenow={Math.round(c.coverage * 100)}
        aria-valuemin={0} aria-valuemax={100}
        aria-label={t("codebook.counts.coverageAria", { label })}>
        <span style={{ width: pct(c.coded_chars, c.chars_total) }} />
      </div>
      <div className="muted small">
        {t("codebook.counts.chars", {
          coded: fmt(c.coded_chars),
          total: fmt(c.chars_total),
          pct: pct(c.coded_chars, c.chars_total),
        })}
        {rollupAlso && c.descendant_codes !== undefined
          ? ` · ${t("codebook.counts.subcodes", { count: fmt(c.descendant_codes) })}` : ""}
      </div>
    </div>
  );

  const favoriteSet = useMemo(() =>
    new Set((prefs?.favorites || []).map((f) => f.code_id)), [prefs]);
  const shortcutByCode = useMemo(() => {
    const map = new Map<string, string>();
    for (const [slot, pref] of Object.entries(prefs?.shortcuts || {})) {
      if (pref) map.set(pref.code_id, slot);
    }
    return map;
  }, [prefs]);

  const highlight = (text: string): ReactNode => {
    const q = query.trim();
    if (!q) return text;
    const i = text.toLowerCase().indexOf(q.toLowerCase());
    if (i < 0) return text;
    return (
      <>
        {text.slice(0, i)}
        <mark className="cb-hl">{text.slice(i, i + q.length)}</mark>
        {text.slice(i + q.length)}
      </>
    );
  };

  const renderNode = (node: CodebookTreeNode, virtualLeaf = false): ReactNode => {
    const kids = (node.children || []).filter((c) => visibleIds.has(c.id));
    const hasChildren = Boolean(node.children?.length || node.has_children);
    const expandedNow = isExpanded(node.id);
    const selected = selectedIds.has(node.id);
    const focused = focusId === node.id;
    const own = node.counts.own;
    const roll = node.counts.rollup;
    const isFolder = node.type === "folder";
    const drop = dragOver?.id === node.id ? dragOver.zone : null;
    const renamingHere = renaming?.id === node.id;
    return (
      <li key={node.id} role="none">
        <div
          ref={(el) => { if (el) rowRefs.current.set(node.id, el); else rowRefs.current.delete(node.id); }}
          role="treeitem"
          aria-level={node.depth + 1}
          aria-expanded={hasChildren ? expandedNow : undefined}
          aria-selected={selected}
          tabIndex={focused ? 0 : -1}
          className={[
            "cb-node",
            selected ? "selected" : "",
            focused ? "focused" : "",
            drop ? `drop-${drop}` : "",
          ].join(" ")}
          style={{ paddingLeft: `${node.depth * 18 + 6}px` }}
          draggable={!busyNow && !renamingHere && selectedIds.size <= 1}
          onDragStart={(e) => {
            dragIdRef.current = node.id;
            e.dataTransfer.effectAllowed = "move";
            e.dataTransfer.setData("text/plain", node.id);
          }}
          onDragEnd={() => { dragIdRef.current = null; setDragOver(null); }}
          onDragOver={(e) => {
            const source = dragIdRef.current ? byId.get(dragIdRef.current) : null;
            if (!source) return;
            e.preventDefault();
            e.dataTransfer.dropEffect = "move";
            const rect = e.currentTarget.getBoundingClientRect();
            const y = e.clientY - rect.top;
            const zone: "before" | "after" | "inside" =
              y < rect.height * 0.28 ? "before"
                : y > rect.height * 0.72 ? "after" : "inside";
            const allowed = zone === "inside"
              ? canDropInside(source, node)
              : source.type === "code";
            setDragOver(allowed ? { id: node.id, zone } : null);
            if (!allowed) e.dataTransfer.dropEffect = "none";
          }}
          onDragLeave={() => setDragOver((prev) => (prev?.id === node.id ? null : prev))}
          onDrop={(e) => {
            e.preventDefault();
            onDropOn(node, dragOver?.zone || "inside");
          }}
          onClick={(e) => {
            if (renamingHere) return;
            selectNode(node.id, {
              additive: e.ctrlKey || e.metaKey,
              range: e.shiftKey,
            });
          }}
        >
          <button
            type="button"
            className="cb-twist"
            aria-label={expandedNow
              ? t("codebook.tree.collapseAria", { name: node.name })
              : t("codebook.tree.expandAria", { name: node.name })}
            disabled={!hasChildren}
            onClick={(e) => { e.stopPropagation(); toggleExpanded(node.id); }}
          >
            {hasChildren ? (expandedNow ? "▾" : "▸") : "·"}
          </button>
          <span className="cb-dot" style={{ background: colorStyle(node) }} />
          {renamingHere ? (
            <input
              className="cb-rename"
              value={renaming.value}
              autoFocus
              aria-label={t("codebook.tree.newNameAria")}
              onChange={(e) => setRenaming({ id: node.id, value: e.target.value, rev: renaming.rev })}
              onClick={(e) => e.stopPropagation()}
              onKeyDown={(e) => {
                if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                if (e.key === "Enter") { e.preventDefault(); commitRename(); }
                if (e.key === "Escape") { e.preventDefault(); setRenaming(null); }
              }}
              onBlur={commitRename}
            />
          ) : (
            <span className="cb-name" title={node.path}>
              {highlight(node.name)}
              {isFolder && <span className="muted small"> {t("codebook.tree.folderCodes", { count: fmt(roll.descendant_codes ?? 0) })}</span>}
            </span>
          )}
          {node.nickname && <span className="cb-chip">{highlight(node.nickname)}</span>}
          {node.role === "category" && <span className="cb-chip role" title={t("codebook.chip.categoryTitle")}>{t("codebook.role.category")}</span>}
          {node.aggregate && <span className="cb-chip role" title={t("codebook.chip.aggregateTitle")}>Σ</span>}
          {node.description && <span className="cb-chip note" title={node.description}>✎</span>}
          {favoriteSet.has(node.id) && <span className="cb-chip fav" title={t("codebook.chip.favouriteTitle")}>★</span>}
          {shortcutByCode.has(node.id) && (
            <span className="cb-chip key"
              title={t("codebook.chip.shortcutTitle", { slot: shortcutByCode.get(node.id) ?? "" })}>
              {shortcutByCode.get(node.id)}
            </span>
          )}
          {node.system && <span className="cb-chip role" title={t("codebook.chip.systemTitle")}>{t("codebook.chip.system")}</span>}
          <span className="cb-counts" title={t("codebook.tree.countsTitle")}>
            {fmt(own.references)}{roll.references !== own.references ? ` Σ${fmt(roll.references)}` : ""}
          </span>
          <span className="cb-actions">
            <button type="button" className="btn ghost compact" disabled={busyNow}
              aria-label={t("codebook.action.renameAria", { name: node.name })}
              onClick={(e) => {
                e.stopPropagation();
                if (!node.system && !node.readonly
                    && privacySyncedRef.current && !drawerStaleRef.current) {
                  setRenaming({ id: node.id, value: node.name, rev: privacyRevRef.current });
                }
              }}>
              F2
            </button>
            {node.type === "code" && (
              <button type="button" className="btn ghost compact" disabled={busyNow}
                aria-label={t("codebook.action.splitAria", { name: node.name })}
                onClick={(e) => {
                  e.stopPropagation();
                  onOpenSplit({
                    code_id: node.id, name: node.name,
                    hierarchical_name: node.path,
                    reference_count: own.references,
                    source_count: own.sources,
                    coded_chars: own.coded_chars,
                    description: node.description,
                    nickname: node.nickname,
                    code_role: node.role || "theme",
                    aggregate: node.aggregate,
                    color_argb: node.color_argb,
                  });
                }}>
                {t("codebook.action.split")}
              </button>
            )}
            <button type="button" className="btn ghost compact" disabled={busyNow}
              aria-label={t("codebook.action.moveAria", { name: node.name })}
              onClick={(e) => { e.stopPropagation(); openMove(node); }}>
              {t("codebook.action.move")}
            </button>
            {node.type === "code" && (
              <button type="button" className="btn ghost compact danger" disabled={busyNow}
                aria-label={t("codebook.action.deleteAria", { name: node.name })}
                onClick={(e) => { e.stopPropagation(); openDelete(node); }}>
                {t("codebook.action.delete")}
              </button>
            )}
          </span>
        </div>
        {!virtualLeaf && hasChildren && expandedNow && kids.length > 0 && (
          <ul role="group" className="cb-children">
            {kids.map((child) => renderNode(child))}
          </ul>
        )}
      </li>
    );
  };

  const tableRows = useMemo(
    () => filteredFlat.filter((n) => n.type === "code"),
    [filteredFlat],
  );

  const tableSortKey = sort === "name" ? "name"
    : sort === "references" ? "rollup" : "path";

  const sortedTableRows = useMemo(() => {
    const rows = [...tableRows];
    if (tableSortKey === "name") rows.sort((a, b) => a.name.localeCompare(b.name));
    else if (tableSortKey === "rollup") rows.sort((a, b) =>
      b.counts.rollup.references - a.counts.rollup.references);
    else rows.sort((a, b) => a.path.localeCompare(b.path));
    return rows;
  }, [tableRows, tableSortKey]);

  // CBOOK-12: window large tables/trees (threshold 200 rows; tree 300 nodes)
  // with fixed-height rows and overscan so 1k+ codebooks stay responsive.
  const ROW_H = 44;
  const OVERSCAN = 8;
  const TABLE_ROW_H = 38;
  const tableVirtual = sortedTableRows.length > 200;
  const treeVirtualRows = useMemo(() => {
    if (view !== "tree" || !tree || filteredFlat.length <= 300) return null;
    const rows: Array<{ node: CodebookTreeNode; depth: number }> = [];
    const walk = (nodes: CodebookTreeNode[] | undefined) => {
      for (const n of nodes || []) {
        if (!visibleIds.has(n.id)) continue;
        rows.push({ node: n, depth: n.depth });
        if (isExpanded(n.id) && (n.children || []).length > 0) {
          walk(n.children);
        }
      }
    };
    walk(tree.roots || []);
    return rows;
  }, [view, tree, filteredFlat.length, visibleIds, query, expanded]);
  const treeVirtual = treeVirtualRows !== null && treeVirtualRows.length > 300;
  useEffect(() => {
    if (!tableVirtual && !treeVirtual) return;
    const measure = () => {
      const el = tableVirtual ? tableWrapRef.current : treeWrapRef.current;
      if (el && el.clientHeight > 0) setVirtualViewport(el.clientHeight);
    };
    measure();
    window.addEventListener("resize", measure);
    return () => window.removeEventListener("resize", measure);
  }, [tableVirtual, treeVirtual, view]);
  const tableStart = tableVirtual
    ? Math.max(0, Math.floor(tableScrollTop / TABLE_ROW_H) - OVERSCAN) : 0;
  const tableEnd = tableVirtual
    ? Math.min(sortedTableRows.length,
      Math.ceil((tableScrollTop + virtualViewport) / TABLE_ROW_H) + OVERSCAN)
    : sortedTableRows.length;
  const visibleTableRows = tableVirtual
    ? sortedTableRows.slice(tableStart, tableEnd) : sortedTableRows;
  const treeStart = treeVirtual
    ? Math.max(0, Math.floor(treeScrollTop / ROW_H) - OVERSCAN) : 0;
  const treeEnd = treeVirtual
    ? Math.min(treeVirtualRows!.length,
      Math.ceil((treeScrollTop + virtualViewport) / ROW_H) + OVERSCAN)
    : (treeVirtualRows?.length ?? 0);
  const visibleTreeRows = treeVirtual
    ? treeVirtualRows!.slice(treeStart, treeEnd) : [];

  const parentOptions = useMemo(() => {
    if (!selectedId) return [];
    const banned = descendantIds(selectedId);
    banned.add(selectedId);
    return (tree?.flat || []).filter((n) => !banned.has(n.id));
  }, [tree, selectedId, descendantIds]);

  const moveTargetOptions = useMemo(() => {
    if (!moveOpen) return [];
    const banned = descendantIds(moveOpen.id);
    banned.add(moveOpen.id);
    return (tree?.flat || []).filter((n) => !banned.has(n.id));
  }, [moveOpen, tree, descendantIds]);

  const moveSiblingOptions = useMemo(() => {
    if (!moveOpen || !moveOpen.target) return [];
    return (tree?.flat || []).filter((n) => n.parent_id === moveOpen.target
      && n.id !== moveOpen.id);
  }, [moveOpen, tree]);

  const reassignOptions = useMemo(() => {
    if (!deleteOpen) return [];
    const banned = descendantIds(deleteOpen.node.id);
    banned.add(deleteOpen.node.id);
    return (tree?.flat || []).filter((n) =>
      n.type === "code" && n.role !== "category" && !banned.has(n.id));
  }, [deleteOpen, tree, descendantIds]);

  const mergeTargetOptions = useMemo(() => {
    const sources = new Set(mergeSources);
    const banned = new Set<string>();
    for (const id of sources) {
      banned.add(id);
      for (const d of descendantIds(id)) banned.add(d);
    }
    return (tree?.flat || []).filter((n) =>
      n.type === "code" && n.role !== "category" && !banned.has(n.id));
  }, [tree, mergeSources, descendantIds]);

  const selectedCodesLabel = mergeSourceIds
    .map((id) => byId.get(id)?.name || id)
    .join(", ");

  const drawerOpen = Boolean(primaryNode);

  return (
    <div className={`page codebook-page ${active ? "" : "cb-inactive"}`}>
      <div className="page-head">
        <div>
          <h2>{t("codebook.heading")}</h2>
          <p className="muted">
            {t("codebook.summary.codesFolders", {
              codes: fmt(tree?.total ?? 0), folders: fmt(tree?.folders ?? 0),
            })}
            {tree && tree.total !== tree.codes_total
              ? t("codebook.summary.total", { count: fmt(tree.codes_total) }) : ""}
          </p>
        </div>
        <div className="page-actions">
          <button className="btn primary" disabled={busyNow} onClick={() => openCreate("code")}>
            {t("codebook.newCode")}
          </button>
          <button className="btn subtle" disabled={busyNow} onClick={() => openCreate("folder")}>
            {t("codebook.newFolder")}
          </button>
          <button className="btn subtle"
            disabled={busyNow || !privacySynced || mergeSourceIds.length < 1}
            title={!privacySynced ? t("codebook.merge.waitPrivacy")
              : mergeSourceIds.length < 1 ? t("codebook.merge.selectToMerge")
                : t("codebook.merge.aria", {
                  names: mergeSourceIds.map((id) => byId.get(id)?.name || id).join(", "),
                })}
            onClick={() => {
              if (!privacySyncedRef.current) return;
              setMergePreview(null);
              setMergePartial(null);
              setMergeOpen({ target: "", sources: [...mergeSourceIds] });
            }}>
            {t("codebook.merge.button")}
          </button>
          <button className="btn subtle" disabled={busyNow} onClick={onOpenExport}>
            {t("codebook.action.export")}
          </button>
          <button className="btn subtle" disabled={busyNow} onClick={onOpenImport}>
            {t("codebook.action.import")}
          </button>
          <button className="btn ghost" aria-label={t("codebook.shortcuts.aria")}
            onClick={() => setHelpOpen(true)}>?</button>
        </div>
      </div>

      {error && (
        <div className="card cb-error" role="alert">
          <span>{error}</span>
          <button className="btn subtle compact" onClick={() => void load()}>{t("codebook.retry")}</button>
        </div>
      )}

      <div className="cb-toolbar">
        <div className="search-box">
          <input
            aria-label={t("codebook.filter.aria")}
            placeholder={t("codebook.filter.placeholder")}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          {query && (
            <button className="icon-btn" aria-label={t("codebook.filter.clearAria")} onClick={() => setQuery("")}>×</button>
          )}
        </div>
        <span className="muted small">{t("codebook.filter.count", {
          shown: fmt(filteredFlat.length), total: fmt(tree?.flat.length ?? 0),
        })}</span>
        <label className="cb-sort">
          <span className="muted small">{t("codebook.sort.label")}</span>
          <select value={sort} onChange={(e) => setSort(e.target.value as typeof sort)}>
            <option value="path">{t("codebook.sort.path")}</option>
            <option value="name">{t("codebook.sort.name")}</option>
            <option value="references">{t("codebook.sort.usage")}</option>
          </select>
        </label>
        <div className="cb-view-toggle" role="tablist" aria-label={t("codebook.view.aria")}>
          <button className={view === "tree" ? "active" : ""} role="tab"
            aria-selected={view === "tree"}
            onClick={() => setView("tree")}>{t("codebook.view.tree")}</button>
          <button className={view === "table" ? "active" : ""} role="tab"
            aria-selected={view === "table"}
            onClick={() => setView("table")}>{t("codebook.view.table")}</button>
        </div>
        <div className="cb-toolbar-spacer" />
        <button className="btn ghost compact" disabled={busyNow}
          onClick={collapseAll}>{t("codebook.tree.collapseAll")}</button>
        <button className="btn ghost compact" disabled={busyNow}
          onClick={expandAll}>{t("codebook.tree.expandAll")}</button>
      </div>

      {privacySynced && selectedIds.size > 1 && (
        <div className="card cb-selection">
          <span>{t("codebook.selection.selected", {
            count: selectedIds.size, names: selectedCodesLabel,
          })}</span>
          <button className="btn ghost compact" onClick={() => setSelectedIds(new Set())}>
            {t("codebook.selection.clear")}
          </button>
        </div>
      )}

      <div className={`cb-workspace ${drawerOpen ? "with-drawer" : ""}`}>
        <div className="card cb-main">
          {!privacySynced ? (
            <div className="empty-state" role="status">
              <h3>{t("codebook.privacyChanged.title")}</h3>
              <p>{t("codebook.privacyChanged.body")}</p>
              <div className="cb-empty-actions">
                <button className="btn subtle" onClick={() => void load()}>
                  {t("codebook.privacyChanged.retry")}
                </button>
              </div>
            </div>
          ) : loading && !tree ? (
            <div className="muted">{t("codebook.loading")}</div>
          ) : !tree || tree.flat.length === 0 ? (
            <div className="empty-state">
              <h3>{t("codebook.empty.title")}</h3>
              <p>{t("codebook.empty.body")}</p>
              <div className="cb-empty-actions">
                <button className="btn primary" disabled={busyNow}
                  onClick={() => openCreate("code")}>{t("codebook.newCodeAction")}</button>
                <button className="btn subtle" disabled={busyNow}
                  onClick={onOpenImport}>{t("codebook.empty.import")}</button>
              </div>
            </div>
          ) : view === "tree" ? (
            treeVirtual ? (
              <div className="cb-tree-virtual" ref={treeWrapRef}
                data-testid="codebook-tree-virtual"
                onScroll={(e) => setTreeScrollTop(e.currentTarget.scrollTop)}>
                <ul role="tree" aria-label={t("codebook.heading")} className="cb-tree"
                  onKeyDown={(e) => {
                    const target = e.target as HTMLElement;
                    if (target.tagName === "INPUT" || target.tagName === "TEXTAREA"
                      || target.tagName === "SELECT") return;
                    onTreeKeyDown(e);
                  }}>
                  {treeStart > 0 && (
                    <li role="presentation" aria-hidden="true"
                      style={{ height: treeStart * ROW_H }} />
                  )}
                  {visibleTreeRows.map((row) => renderNode(row.node, true))}
                  {treeEnd < (treeVirtualRows?.length ?? 0) && (
                    <li role="presentation" aria-hidden="true"
                      style={{ height: ((treeVirtualRows?.length ?? 0) - treeEnd) * ROW_H }} />
                  )}
                </ul>
              </div>
            ) : (
              <ul role="tree" aria-label={t("codebook.heading")} className="cb-tree"
                onKeyDown={(e) => {
                  const target = e.target as HTMLElement;
                  if (target.tagName === "INPUT" || target.tagName === "TEXTAREA"
                    || target.tagName === "SELECT") return;
                  onTreeKeyDown(e);
                }}>
                {(tree.roots || []).filter((n) => visibleIds.has(n.id)).map((n) => renderNode(n))}
              </ul>
            )
          ) : (
            <div className={`cb-table-wrap${tableVirtual ? " virtual" : ""}`}
              ref={tableWrapRef}
              data-testid={tableVirtual ? "codebook-table-virtual" : undefined}
              onScroll={(e) => {
                if (tableVirtual) setTableScrollTop(e.currentTarget.scrollTop);
              }}>
              <table className="cb-table">
                <thead>
                  <tr>
                    <th aria-sort={sort === "path" ? "ascending" : undefined}>
                      <button className="th-sort"
                        onClick={() => setSort("path")}>{t("codebook.table.codePath")}</button>
                    </th>
                    <th>{t("codebook.field.role")}</th>
                    <th aria-sort={sort === "references" ? "descending" : undefined}>
                      <button className="th-sort"
                        onClick={() => setSort("references")}>{t("codebook.table.refsOwn")}</button>
                    </th>
                    <th>{t("codebook.table.refsIncl")}</th>
                    <th>{t("codebook.table.sources")}</th>
                    <th>{t("codebook.table.codedChars")}</th>
                    <th>{t("codebook.field.colour")}</th>
                    <th>{t("codebook.field.nickname")}</th>
                    <th>{t("codebook.table.aggregate")}</th>
                    <th>{t("codebook.table.memo")}</th>
                    <th>{t("codebook.table.modified")}</th>
                    <th>
                      <span className="sr-only">{t("codebook.table.selectAria")}</span>
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {tableVirtual && tableStart > 0 && (
                    <tr className="cb-spacer" aria-hidden="true"
                      style={{ height: tableStart * TABLE_ROW_H }}>
                      <td colSpan={12} /></tr>
                  )}
                  {visibleTableRows.map((n) => (
                    <tr key={n.id} className={selectedIds.has(n.id) ? "selected" : ""}
                      onClick={() => selectNode(n.id, { additive: false })}>
                      <td>
                        <span className="cb-dot" style={{ background: colorStyle(n) }} />
                        <span style={{ paddingLeft: `${n.depth * 10}px` }}>
                          {highlight(n.name)}
                        </span>
                        <span className="muted small block">{highlight(n.path)}</span>
                      </td>
                      <td>{n.role === "category" ? t("codebook.role.category") : t("codebook.role.theme")}</td>
                      <td>{fmt(n.counts.own.references)}</td>
                      <td>{fmt(n.counts.rollup.references)}</td>
                      <td>{fmt(n.counts.own.sources)}</td>
                      <td>{fmt(n.counts.own.coded_chars)}</td>
                      <td><span className="cb-dot" style={{ background: colorStyle(n) }} /></td>
                      <td>{n.nickname || "—"}</td>
                      <td>{n.aggregate ? "Σ" : "—"}</td>
                      <td>{n.description ? "✎" : "—"}</td>
                      <td className="muted small">{n.modified_at?.slice(0, 10) || "—"}</td>
                      <td onClick={(e) => e.stopPropagation()}>
                        <input type="checkbox" aria-label={t("codebook.table.selectRowAria", { name: n.name })}
                          checked={selectedIds.has(n.id)}
                          onChange={() => selectNode(n.id, { additive: true })} />
                      </td>
                    </tr>
                  ))}
                  {tableVirtual && tableEnd < sortedTableRows.length && (
                    <tr className="cb-spacer" aria-hidden="true"
                      style={{ height: (sortedTableRows.length - tableEnd) * TABLE_ROW_H }}>
                      <td colSpan={12} /></tr>
                  )}
                </tbody>
              </table>
            </div>
          )}
        </div>

        {primaryNode && (
          <aside className="card cb-drawer"
            aria-label={primaryNode.type === "folder"
              ? t("codebook.drawer.folderTitle") : t("codebook.drawer.codeTitle")}>
            <div className="cb-drawer-head">
              <h3>{primaryNode.type === "folder"
                ? t("codebook.drawer.folderTitle") : t("codebook.drawer.codeTitle")}</h3>
              <button className="icon-btn" aria-label={t("codebook.drawer.closeAria")}
                onClick={() => requestDrawerSwitch(() => setSelectedId(null))}>×</button>
            </div>
            {primaryNode.type === "code" && draft ? (
              <div className="cb-drawer-body">
                <label className="field">
                  <span>{t("codebook.field.name")}</span>
                  <input value={draft.name} disabled={primaryNode.system || primaryNode.readonly}
                    onChange={(e) => updateDraft({ ...draft, name: e.target.value })} />
                </label>
                <label className="field">
                  <span>{t("codebook.field.nickname")} <span className="muted small">{t("codebook.field.nicknameHelp")}</span></span>
                  <input value={draft.nickname} maxLength={64}
                    onChange={(e) => updateDraft({ ...draft, nickname: e.target.value })} />
                </label>
                <label className="field">
                  <span>{t("codebook.field.descriptionMemo")} <span className="muted small">{t("codebook.field.memoCount", { count: draft.description.length })}</span></span>
                  <textarea rows={6} maxLength={20000} value={draft.description}
                    onChange={(e) => updateDraft({ ...draft, description: e.target.value })} />
                </label>
                <div className="field">
                  <span>{t("codebook.field.colour")}</span>
                  <div className="cb-swatches">
                    <button type="button" className={`cb-swatch none ${draft.color === "" ? "active" : ""}`}
                      aria-label={t("codebook.colour.noneAria")}
                      onClick={() => updateDraft({ ...draft, color: "" })}>×</button>
                    {PALETTE.map((c) => (
                      <button key={c} type="button" className={`cb-swatch ${draft.color === c ? "active" : ""}`}
                        style={{ background: c }} aria-label={t("codebook.colour.swatchAria", { colour: c })}
                        onClick={() => updateDraft({ ...draft, color: c })} />
                    ))}
                  </div>
                  <input className="cb-hex" placeholder="#336699" value={draft.color}
                    onChange={(e) => updateDraft({ ...draft, color: e.target.value })} />
                </div>
                <div className="cb-form-row">
                  <label className="field">
                    <span>{t("codebook.field.role")}</span>
                    <select value={draft.role}
                      onChange={(e) => updateDraft({ ...draft, role: e.target.value as "theme" | "category" })}>
                      <option value="theme">{t("codebook.role.themeCodable")}</option>
                      <option value="category">{t("codebook.role.categoryOrganises")}</option>
                    </select>
                  </label>
                  <label className="field cb-check">
                    <input type="checkbox" disabled={draft.role === "category"}
                      checked={draft.aggregate && draft.role !== "category"}
                      onChange={(e) => updateDraft({ ...draft, aggregate: e.target.checked })} />
                    <span>{t("codebook.field.aggregateSubcodes")}</span>
                  </label>
                </div>
                <label className="field">
                  <span>{t("codebook.field.parent")}</span>
                  <select value={draft.parentId}
                    onChange={(e) => updateDraft({ ...draft, parentId: e.target.value })}>
                    <option value="">{t("codebook.field.topLevel")}</option>
                    {parentOptions.map((n) => (
                      <option key={n.id} value={n.id}>{n.path}</option>
                    ))}
                  </select>
                </label>
                {dirty && (
                  <div className="cb-dirty-actions">
                    <button className="btn primary compact" disabled={busyNow || drawerStale}
                      onClick={() => void act(async () => { await saveDraft(); }, t("codebook.notice.codeUpdated"))}>
                      {t("codebook.action.save")}
                    </button>
                    <button className="btn ghost compact" disabled={busyNow}
                      onClick={() => {
                        if (selectedId) {
                          try { window.sessionStorage.removeItem(draftKey(selectedId)); } catch { /* ignore */ }
                        }
                        updateDraft(savedDraft ? { ...savedDraft } : null);
                      }}>
                      {t("codebook.action.discard")}
                    </button>
                  </div>
                )}
                <div className="cb-counts-section">
                  {renderCounts(t("codebook.counts.own"),
                    detail?.counts?.own || primaryNode.counts.own)}
                  {renderCounts(t("codebook.counts.inclSubcodes"),
                    detail?.counts?.rollup || primaryNode.counts.rollup, true)}
                </div>
                <div className="cb-refs">
                  <h4>{t("codebook.refs.heading")} {detail ? `(${fmt(detail.total_references)})` : ""}</h4>
                  {!detail ? <div className="muted small">{t("codebook.refs.loading")}</div>
                    : detail.references.length === 0 ? (
                      <p className="muted small">{t("codebook.refs.empty")}</p>
                    ) : (
                      <>
                        <ul className="cb-ref-list">
                          {detail.references.slice(0, refsPage * 50).map((ref: ReferenceRow) => (
                            <li key={ref.id} className="cb-ref">
                              <div className="cb-ref-meta">
                                <span className="muted small">{ref.source_path || ref.source_name}</span>
                                {ref.is_ai && <span className="cb-chip role">AI</span>}
                                {ref.coder_name && !ref.is_ai && (
                                  <span className="cb-chip">{ref.coder_name}</span>
                                )}
                              </div>
                              <blockquote className="cb-ref-quote">{ref.coded_text}</blockquote>
                              <button className="btn ghost compact"
                                onClick={() => onOpenSource(ref.source_id)}>
                                {t("codebook.refs.openSource")}
                              </button>
                            </li>
                          ))}
                        </ul>
                        {detail.references.length > refsPage * 50 && (
                          <button className="btn subtle compact"
                            onClick={() => setRefsPage((p) => p + 1)}>
                            {t("codebook.refs.loadMore", {
                              count: fmt(detail.references.length - refsPage * 50),
                            })}
                          </button>
                        )}
                      </>
                    )}
                </div>
                <div className="cb-drawer-footer">
                  <button className="btn ghost compact" onClick={() => {
                    const startRev = privacyRevRef.current;
                    const path = primaryNode.path;
                    void navigator.clipboard?.writeText(path)
                      .then(() => {
                        if (privacySyncedRef.current && privacyRevRef.current === startRev) {
                          showToast(t("codebook.notice.pathCopied"));
                        }
                      })
                      .catch(() => {
                        showToast(privacySyncedRef.current && privacyRevRef.current === startRev
                          ? path : t("codebook.notice.copyFailed"));
                      });
                  }}>
                    {t("codebook.action.copyPath")}
                  </button>
                  <button className="btn subtle compact"
                    disabled={busyNow || primaryNode.role === "category"}
                    title={primaryNode.role === "category"
                      ? t("codebook.split.categoryTitle") : t("codebook.split.title")}
                    onClick={() => onOpenSplit({
                      code_id: primaryNode.id, name: primaryNode.name,
                      hierarchical_name: primaryNode.path,
                      reference_count: primaryNode.counts.own.references,
                      source_count: primaryNode.counts.own.sources,
                      coded_chars: primaryNode.counts.own.coded_chars,
                      description: primaryNode.description,
                      nickname: primaryNode.nickname,
                      code_role: primaryNode.role || "theme",
                      aggregate: primaryNode.aggregate,
                      color_argb: primaryNode.color_argb,
                    })}>
                    {t("codebook.action.splitEllipsis")}
                  </button>
                  <button className="btn danger compact" disabled={busyNow}
                    onClick={() => openDelete(primaryNode)}>
                    {t("codebook.action.deleteEllipsis")}
                  </button>
                </div>
              </div>
            ) : (
              <div className="cb-drawer-body">
                <p className="muted small">
                  {t("codebook.folder.rollup", {
                    references: fmt(primaryNode.counts.rollup.references),
                    codes: fmt(primaryNode.counts.rollup.descendant_codes ?? 0),
                  })}
                </p>
                <label className="field">
                  <span>{t("codebook.field.name")}</span>
                  <input value={draft?.name ?? primaryNode.name}
                    onChange={(e) => draft && updateDraft({ ...draft, name: e.target.value })} />
                </label>
                <label className="field">
                  <span>{t("codebook.field.parent")}</span>
                  <select value={draft?.parentId ?? (primaryNode.parent_id || "")}
                    onChange={(e) => draft && updateDraft({ ...draft, parentId: e.target.value })}>
                    <option value="">{t("codebook.field.topLevel")}</option>
                    {parentOptions.map((n) => (
                      <option key={n.id} value={n.id}>{n.path}</option>
                    ))}
                  </select>
                </label>
                {dirty && (
                  <div className="cb-dirty-actions">
                    <button className="btn primary compact" disabled={busyNow}
                      onClick={() => void act(async () => { await saveDraft(); }, t("codebook.notice.folderUpdated"))}>
                      {t("codebook.action.save")}
                    </button>
                    <button className="btn ghost compact" disabled={busyNow}
                      onClick={() => updateDraft(savedDraft ? { ...savedDraft } : null)}>
                      {t("codebook.action.discard")}
                    </button>
                  </div>
                )}
                <button className="btn ghost compact" onClick={() => {
                  const startRev = privacyRevRef.current;
                  const path = primaryNode.path;
                  void navigator.clipboard?.writeText(path)
                    .then(() => {
                      if (privacySyncedRef.current && privacyRevRef.current === startRev) {
                        showToast(t("codebook.notice.pathCopied"));
                      }
                    })
                    .catch(() => {
                      showToast(privacySyncedRef.current && privacyRevRef.current === startRev
                        ? path : t("codebook.notice.copyFailed"));
                    });
                }}>
                  {t("codebook.action.copyPath")}
                </button>
              </div>
            )}
          </aside>
        )}
      </div>

      {createOpen && (
        <div className="modal-backdrop" onMouseDown={(e) => { if (e.target === e.currentTarget) setCreateOpen(null); }}>
          <div className="modal" role="dialog" aria-modal="true"
            aria-label={createOpen.kind === "folder"
              ? t("codebook.dialog.newFolder") : t("codebook.dialog.newCode")}>
            <div className="modal-head">
              <div>
                <h2>{createOpen.kind === "folder"
                  ? t("codebook.dialog.newFolder") : t("codebook.dialog.newCode")}</h2>
                {createOpen.another && <p className="muted small">{t("codebook.create.anotherHint")}</p>}
              </div>
              <button className="icon-btn" aria-label={t("codebook.dialog.closeAria")}
                onClick={() => setCreateOpen(null)}>×</button>
            </div>
            <div className="modal-body">
              {createOpen.kind === "folder" ? (
                <label className="field">
                  <span>{t("codebook.create.folderName")}</span>
                  <input autoFocus value={createForm.folderName}
                    onChange={(e) => setCreateForm({ ...createForm, folderName: e.target.value })} />
                </label>
              ) : (
                <>
                  <label className="field">
                    <span>{t("codebook.field.name")}</span>
                    <input autoFocus value={createForm.name}
                      onChange={(e) => setCreateForm({ ...createForm, name: e.target.value })} />
                  </label>
                  <label className="field">
                    <span>{t("codebook.field.parent")}</span>
                    <select value={createForm.parent}
                      onChange={(e) => setCreateForm({ ...createForm, parent: e.target.value })}>
                      <option value="">{t("codebook.field.topLevel")}</option>
                      {(tree?.flat || []).map((n) => (
                        <option key={n.id} value={n.id}>{n.path}</option>
                      ))}
                    </select>
                  </label>
                  <label className="field">
                    <span>{t("codebook.create.description")}</span>
                    <textarea rows={3} value={createForm.description}
                      onChange={(e) => setCreateForm({ ...createForm, description: e.target.value })} />
                  </label>
                  <div className="cb-form-row">
                    <label className="field">
                      <span>{t("codebook.field.nickname")}</span>
                      <input maxLength={64} value={createForm.nickname}
                        onChange={(e) => setCreateForm({ ...createForm, nickname: e.target.value })} />
                    </label>
                    <label className="field">
                      <span>{t("codebook.field.role")}</span>
                      <select value={createForm.role}
                        onChange={(e) => setCreateForm({
                          ...createForm,
                          role: e.target.value as "theme" | "category",
                          aggregate: e.target.value === "category" ? false : createForm.aggregate,
                        })}>
                        <option value="theme">{t("codebook.role.theme")}</option>
                        <option value="category">{t("codebook.role.category")}</option>
                      </select>
                    </label>
                  </div>
                  <label className="field cb-check">
                    <input type="checkbox" disabled={createForm.role === "category"}
                      checked={createForm.aggregate && createForm.role !== "category"}
                      onChange={(e) => setCreateForm({ ...createForm, aggregate: e.target.checked })} />
                    <span>{t("codebook.create.aggregate")}</span>
                  </label>
                  <div className="field">
                    <span>{t("codebook.field.colour")}</span>
                    <div className="cb-swatches">
                      <button type="button" className={`cb-swatch none ${createForm.color === "" ? "active" : ""}`}
                        aria-label={t("codebook.colour.noneAria")}
                        onClick={() => setCreateForm({ ...createForm, color: "" })}>×</button>
                      {PALETTE.map((c) => (
                        <button key={c} type="button"
                          className={`cb-swatch ${createForm.color === c ? "active" : ""}`}
                          style={{ background: c }} aria-label={t("codebook.colour.swatchAria", { colour: c })}
                          onClick={() => setCreateForm({ ...createForm, color: c })} />
                      ))}
                    </div>
                  </div>
                </>
              )}
              {createError && <p className="cb-error-text" role="alert">{createError}</p>}
              <div className="modal-actions">
                <button className="btn ghost" onClick={() => setCreateOpen(null)}>{t("codebook.action.cancel")}</button>
                {createOpen.kind === "code" && (
                  <button className="btn subtle" disabled={busyNow}
                    onClick={() => { void runCreate(true); }}>
                    {t("codebook.create.andAnother")}
                  </button>
                )}
                <button className="btn primary" disabled={busyNow}
                  onClick={() => { void runCreate(false); }}>
                  {t("codebook.create.submit", {
                    kind: createOpen.kind === "folder"
                      ? t("codebook.kind.folder") : t("codebook.kind.code"),
                  })}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {moveOpen && (
        <div className="modal-backdrop" onMouseDown={(e) => { if (e.target === e.currentTarget) setMoveOpen(null); }}>
          <div className="modal" role="dialog" aria-modal="true"
            aria-label={t("codebook.move.dialogAria")}>
            <div className="modal-head">
              <div><h2>{t("codebook.move.title", { name: moveOpen.name })}</h2></div>
              <button className="icon-btn" aria-label={t("codebook.dialog.closeAria")}
                onClick={() => setMoveOpen(null)}>×</button>
            </div>
            <div className="modal-body">
              <label className="field">
                <span>{t("codebook.move.destination")}</span>
                <select value={moveOpen.target}
                  onChange={(e) => setMoveOpen({ ...moveOpen, target: e.target.value, sibling: "" })}>
                  <option value="">{t("codebook.field.topLevel")}</option>
                  {moveTargetOptions.map((n) => (
                    <option key={n.id} value={n.id}>{n.path}</option>
                  ))}
                </select>
              </label>
              {moveOpen.kind === "code" && moveOpen.target && (
                <label className="field">
                  <span>{t("codebook.move.position")}</span>
                  <select value={moveOpen.place}
                    onChange={(e) => setMoveOpen({
                      ...moveOpen,
                      place: e.target.value as "end" | "before" | "after",
                      sibling: "",
                    })}>
                    <option value="end">{t("codebook.move.atEnd")}</option>
                    {moveSiblingOptions.length > 0 && (
                      <>
                        <option value="before">{t("codebook.move.beforeSibling")}</option>
                        <option value="after">{t("codebook.move.afterSibling")}</option>
                      </>
                    )}
                  </select>
                </label>
              )}
              {moveOpen.kind === "code" && moveOpen.target
                && (moveOpen.place === "before" || moveOpen.place === "after") && (
                  <label className="field">
                    <span>{t("codebook.move.sibling")}</span>
                    <select value={moveOpen.sibling}
                      onChange={(e) => setMoveOpen({ ...moveOpen, sibling: e.target.value })}>
                      <option value="">{t("codebook.choose")}</option>
                      {moveSiblingOptions.map((n) => (
                        <option key={n.id} value={n.id}>{n.name}</option>
                      ))}
                    </select>
                  </label>
                )}
              <div className="modal-actions">
                <button className="btn ghost" onClick={() => setMoveOpen(null)}>{t("codebook.action.cancel")}</button>
                <button className="btn primary" disabled={busyNow}
                  onClick={() => void act(async () => { await submitMove(); })}>
                  {t("codebook.action.move")}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {deleteOpen && (
        <div className="modal-backdrop" onMouseDown={(e) => { if (e.target === e.currentTarget) setDeleteOpen(null); }}>
          <div className="modal" role="dialog" aria-modal="true"
            aria-label={t("codebook.delete.dialogAria")}>
            <div className="modal-head">
              <div>
                <h2>{t("codebook.delete.title", { name: deleteOpen.node.name })}</h2>
                <p className="muted small">{deleteOpen.node.path}</p>
              </div>
              <button className="icon-btn" aria-label={t("codebook.dialog.closeAria")}
                onClick={() => setDeleteOpen(null)}>×</button>
            </div>
            <div className="modal-body">
              {!deletePreview ? (
                <p className="muted">{t("codebook.delete.loading")}</p>
              ) : (
                <>
                  <div className="cb-delete-summary">
                    <span>{t("codebook.delete.subcodes", { count: fmt(deletePreview.counts.children ?? 0) })}</span>
                    <span>{t("codebook.delete.references", {
                      references: fmt(deletePreview.counts.references ?? 0),
                      sources: fmt(deletePreview.counts.sources ?? 0),
                    })}</span>
                    {deletePreview.counts.matrices ? <span>{t("codebook.delete.matrices", { count: fmt(deletePreview.counts.matrices) })}</span> : null}
                    {deletePreview.counts.framework_matrices ? <span>{t("codebook.delete.frameworks", { count: fmt(deletePreview.counts.framework_matrices) })}</span> : null}
                    {deletePreview.counts.saved_queries ? <span>{t("codebook.delete.savedQueries", { count: fmt(deletePreview.counts.saved_queries) })}</span> : null}
                    {deletePreview.counts.sets ? <span>{t("codebook.delete.sets", { count: fmt(deletePreview.counts.sets) })}</span> : null}
                    {deletePreview.counts.links ? <span>{t("codebook.delete.links", { count: fmt(deletePreview.counts.links) })}</span> : null}
                    {deletePreview.counts.annotations ? <span>{t("codebook.delete.annotations", { count: fmt(deletePreview.counts.annotations) })}</span> : null}
                  </div>
                  <div className="cb-strategy">
                    <label className="field cb-check">
                      <input type="checkbox"
                        checked={deleteOpen.strategy === "delete_subtree"}
                        onChange={() => {
                          const strategy = deleteOpen.strategy === "delete_subtree"
                            ? "promote_children" : "delete_subtree";
                          setDeleteOpen({ ...deleteOpen, strategy, reassign: "" });
                          refreshDeletePreview(strategy, "");
                        }} />
                      <span>
                        {deleteOpen.strategy === "delete_subtree"
                          ? t("codebook.delete.strategySubtree")
                          : t("codebook.delete.strategyPromote")}
                      </span>
                    </label>
                    {deleteOpen.strategy === "promote_children" && (
                      <label className="field">
                        <span>{t("codebook.delete.reassignLabel")}</span>
                        <select value={deleteOpen.reassign}
                          onChange={(e) => {
                            setDeleteOpen({ ...deleteOpen, reassign: e.target.value });
                            refreshDeletePreview("promote_children", e.target.value);
                          }}>
                          <option value="">{t("codebook.delete.reassignNone")}</option>
                          {reassignOptions.map((n) => (
                            <option key={n.id} value={n.id}>{n.path}</option>
                          ))}
                        </select>
                      </label>
                    )}
                  </div>
                  {deletePreview.warnings.length > 0 && (
                    <ul className="cb-warnings">
                      {deletePreview.warnings.map((w) => <li key={w}>{w}</li>)}
                    </ul>
                  )}
                  {deletePreview.blockers.filter((b) =>
                    !(b === "autonomy_policy_references_codes" && deleteOpen.autonomy)).length > 0 && (
                      <div className="cb-blockers" role="alert">
                        <strong>{t("codebook.delete.blocked")}</strong>
                        <ul>
                          {deletePreview.blockers.map((b) => <li key={b}>{b}</li>)}
                        </ul>
                      </div>
                  )}
                  {deletePreview.blockers.includes("autonomy_policy_references_codes") && (
                    <label className="field cb-check">
                      <input type="checkbox" checked={deleteOpen.autonomy}
                        onChange={(e) => setDeleteOpen({ ...deleteOpen, autonomy: e.target.checked })} />
                      <span>{t("codebook.delete.autonomy")}</span>
                    </label>
                  )}
                  <div className="modal-actions">
                    <button className="btn ghost" onClick={() => setDeleteOpen(null)}>
                      {t("codebook.action.cancel")}
                    </button>
                    <button className="btn danger"
                      disabled={busyNow || !(
                        deletePreview.can_delete || (
                          deleteOpen.autonomy
                          && deletePreview.blockers.every((b) =>
                            b === "autonomy_policy_references_codes")))}
                      onClick={() => void act(async () => { await submitDelete(); })}>
                      {t("codebook.delete.confirm", {
                        codes: fmt(deletePreview.counts.codes ?? 1),
                        references: fmt(deletePreview.counts.references ?? 0),
                      })}
                    </button>
                  </div>
                </>
              )}
            </div>
          </div>
        </div>
      )}

      {mergeOpen && (
        <div className="modal-backdrop" onMouseDown={(e) => { if (e.target === e.currentTarget && !busyNow) setMergeOpen(null); }}>
          <div className="modal wide" role="dialog" aria-modal="true"
            aria-label={t("codebook.merge.title")}>
            <div className="modal-head">
              <div><h2>{t("codebook.merge.title")}</h2></div>
              <button className="icon-btn" aria-label={t("codebook.dialog.closeAria")} disabled={busyNow}
                onClick={() => setMergeOpen(null)}>×</button>
            </div>
            <div className="modal-body">
              <p className="muted small">{t("codebook.merge.sources", {
                names: selectedCodesLabel || "-",
              })}</p>
              <label className="field">
                <span>{t("codebook.merge.target")}</span>
                <select value={mergeOpen.target} disabled={busyNow || Boolean(mergePreview)}
                  onChange={(e) => {
                    setMergeOpen({ ...mergeOpen, target: e.target.value });
                    setMergePreview(null);
                    setMergePartial(null);
                  }}>
                  <option value="">{t("codebook.choose")}</option>
                  {mergeTargetOptions.map((n) => (
                    <option key={n.id} value={n.id}>{n.path}</option>
                  ))}
                </select>
              </label>
              {mergePartial && (
                <div className="cb-blockers" role="alert">
                  <strong>{t("codebook.merge.partialTitle")}</strong>
                  <p>{mergePartial}</p>
                  <button className="btn ghost compact" disabled={busyNow}
                    onClick={() => { setMergeOpen(null); setMergePreview(null); setMergePartial(null); }}>
                    {t("codebook.action.close")}
                  </button>
                </div>
              )}
              {!mergePreview ? (
                <button className="btn subtle" disabled={busyNow || !mergeOpen.target}
                  onClick={() => void act(async () => { await runMergePreview(); })}>
                  {t("codebook.merge.preview")}
                </button>
              ) : (
                <>
                  {mergePartial && (
                    <div className="cb-blockers" role="alert">
                      <strong>{t("codebook.merge.pausedTitle")}</strong>
                      <p>{mergePartial}</p>
                    </div>
                  )}
                  <table className="cb-table">
                    <thead>
                      <tr>
                        <th>{t("codebook.merge.colSource")}</th>
                        <th>{t("codebook.merge.colRefs")}</th>
                        <th>{t("codebook.merge.colChildren")}</th>
                        <th>{t("codebook.merge.colStatus")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {mergePreview.map((row) => (
                        <tr key={row.source}>
                          <td>{byId.get(row.source)?.name || row.source}</td>
                          <td>{fmt(row.counts.references ?? 0)}</td>
                          <td>{fmt(row.counts.children ?? 0)}</td>
                          <td>{row.can
                            ? t("codebook.merge.statusReady")
                            : t("codebook.merge.statusBlocked", {
                              blockers: row.blockers.join(", "),
                            })}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  <div className="modal-actions">
                    <button className="btn ghost" disabled={busyNow}
                      onClick={() => { setMergeOpen(null); setMergePreview(null); setMergePartial(null); }}>
                      {t("codebook.action.cancel")}
                    </button>
                    <button className="btn primary"
                      disabled={busyNow || !mergePreview.every((r) => r.can)}
                      onClick={() => { void act(async () => { await submitMerge(); }); }}>
                      {t("codebook.merge.confirm", { count: mergeSources.length })}
                    </button>
                  </div>
                </>
              )}
            </div>
          </div>
        </div>
      )}

      {helpOpen && (
        <div className="modal-backdrop" onMouseDown={(e) => { if (e.target === e.currentTarget) setHelpOpen(false); }}>
          <div className="modal" role="dialog" aria-modal="true"
            aria-label={t("codebook.shortcuts.aria")}>
            <div className="modal-head">
              <div><h2>{t("codebook.shortcuts.title")}</h2></div>
              <button className="icon-btn" aria-label={t("codebook.dialog.closeAria")}
                onClick={() => setHelpOpen(false)}>×</button>
            </div>
            <div className="modal-body">
              <table className="cb-table">
                <tbody>
                  <tr><td>↑ / ↓</td><td>{t("codebook.shortcuts.moveFocus")}</td></tr>
                  <tr><td>→ / ←</td><td>{t("codebook.shortcuts.expandCollapse")}</td></tr>
                  <tr><td>Home / End</td><td>{t("codebook.shortcuts.firstLast")}</td></tr>
                  <tr><td>Enter</td><td>{t("codebook.shortcuts.selectOpen")}</td></tr>
                  <tr><td>F2</td><td>{t("codebook.shortcuts.rename")}</td></tr>
                  <tr><td>Delete</td><td>{t("codebook.shortcuts.delete")}</td></tr>
                  <tr><td>Space</td><td>{t("codebook.shortcuts.toggleSelection")}</td></tr>
                  <tr><td>Ctrl/⌘+M</td><td>{t("codebook.shortcuts.move")}</td></tr>
                  <tr><td>Ctrl/⌘+click</td><td>{t("codebook.shortcuts.addSelection")}</td></tr>
                  <tr><td>Shift+click</td><td>{t("codebook.shortcuts.rangeSelection")}</td></tr>
                  <tr><td>Escape</td><td>{t("codebook.shortcuts.clearSelection")}</td></tr>
                </tbody>
              </table>
            </div>
          </div>
        </div>
      )}

      {toast && createPortal(
        <div className="toast-stack" aria-live="polite">
          <div className="toast ok" role="status">
            <span>{toast.msg}</span>
            {toast.undo && (
              <button className="btn ghost compact" onClick={() => void act(async () => { await undoLast(); })}>
                {t("codebook.action.undo")}
              </button>
            )}
            <button className="banner-close" aria-label={t("codebook.notice.dismissAria")}
              onClick={() => setToast(null)}>×</button>
          </div>
        </div>,
        document.body,
      )}

      {confirm && createPortal(
        <div className="modal-backdrop">
          <div className="modal" role="alertdialog" aria-modal="true" aria-label={confirm.title}>
            <div className="modal-head"><div><h2>{confirm.title}</h2></div></div>
            <div className="modal-body">
              <p>{confirm.message}</p>
              <div className="modal-actions">
                {confirm.actions.map((a) => (
                  <button key={a.label}
                    className={`btn ${a.kind === "primary" ? "primary" : a.kind === "danger" ? "danger" : "ghost"}`}
                    onClick={a.run}>
                    {a.label}
                  </button>
                ))}
              </div>
            </div>
          </div>
        </div>,
        document.body,
      )}
    </div>
  );
}
