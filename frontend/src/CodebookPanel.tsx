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
      throw new Error("Privacy data changed; wait for the refresh before saving.");
    }
    const owner = draftOwnerRef.current;
    if (owner && owner.rev !== privacyRevRef.current) {
      throw new Error("Privacy data changed; review this code before saving.");
    }
    if (expectedPrivacy !== undefined && expectedPrivacy !== privacyRevision) {
      throw new Error("Privacy data changed; review this code before saving.");
    }
    if (draftNodeRef.current !== selectedId) {
      throw new Error("The drawer changed; review the code before saving.");
    }
    const node = primaryNode;
    if (!draft.name.trim()) throw new Error("Code name is required.");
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
      title: "Discard unsaved changes?",
      message: "The code properties have unsaved edits. Save them before switching, or discard the draft.",
      actions: [
        { label: "Save", kind: "primary", run: () => {
          setConfirm(null);
          const rev = privacyRevision;
          const startId = selectedId;
          void act(async () => {
            await saveDraft(rev);
            if (draftNodeRef.current === startId) next();
          }, "Code updated.");
        } },
        { label: "Discard", kind: "danger", run: () => {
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
        { label: "Cancel", kind: "ghost", run: () => setConfirm(null) },
      ],
    });
  };

  const selectNode = (id: string, opts?: { additive?: boolean; range?: boolean }) => {
    if (!privacySyncedRef.current) {
      showToast("Privacy data changed; wait for the refresh before opening codes.");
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
    }, "Renamed.");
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
          throw new Error("Folders can only be dropped inside another folder.");
        }
        await apiV1.updateItem(source.id, {
          parent_id: target.id,
          expected_privacy_revision: privacyRevRef.current,
        });
        syncDraftParent(source.id, target.id);
      } else if (zone === "inside") {
        if (!canDropInside(source, target)) {
          throw new Error("That drop target is not allowed.");
        }
        await apiV1.moveCode(source.id, { parent_id: target.id });
        syncDraftParent(source.id, target.id);
      } else {
        await apiV1.moveCode(source.id, zone === "before" ? { before: target.id } : { after: target.id });
        syncDraftParent(source.id,
          target.parent_id === undefined ? null : target.parent_id);
      }
    }, `Moved “${source.name}”.`);
  };

  // -- dialogs -------------------------------------------------------------
  const openCreate = (kind: "code" | "folder", parent?: string) => {
    if (!privacySyncedRef.current || drawerStaleRef.current) {
      showToast("Privacy data changed; wait for the refresh before adding codes.");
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
      throw new Error("Privacy data changed; wait for the refresh before creating codes.");
    }
    const startRev = privacyRevRef.current;
    const name = (createOpen.kind === "folder" ? createForm.folderName : createForm.name).trim();
    if (!name) throw new Error("Enter a name.");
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
        throw new Error(
          "Privacy data changed during creation; the code was created "
          + "without its description/metadata. Review it before retrying.");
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
      throw new Error(
        `Privacy data changed during creation; “${name}” was created but `
        + "the form was not reopened. Wait for the refresh and review it.");
    }
    setCreateError(null);
    if (another && createOpen.kind === "code") {
      setCreateForm((f) => ({ ...f, name: "", description: "", nickname: "" }));
      setCreateOpen({ ...createOpen, another: true });
      showToast(`Code “${name}” created.`);
    } else {
      setCreateOpen(null);
      showToast(createOpen.kind === "folder"
        ? `Folder “${name}” created.` : `Code “${name}” created.`);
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
      if (!sibling) throw new Error("Choose a sibling for the new position.");
      await apiV1.moveCode(moveOpen.id, moveOpen.place === "before"
        ? { before: sibling } : { after: sibling });
      const sib = byId.get(sibling);
      syncDraftParent(moveOpen.id, sib?.parent_id ?? (moveOpen.target || null));
    }
    const revOk = startRev === privacyRevRef.current
      && privacySyncedRef.current;
    setMoveOpen(null);
    if (revOk) showToast(`Moved “${moveOpen.name}”.`);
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
    if (hardBlockers.length > 0) throw new Error("Resolve blockers before deleting.");
    const canConfirm = deletePreview.can_delete || (
      deleteOpen.autonomy && needsAutonomy && hardBlockers.length === 0);
    if (!canConfirm) throw new Error("Resolve blockers before deleting.");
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
    if (revOk) showToast(`Deleted “${deleteOpen.node.name}”.`, true);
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
    if (!target) throw new Error("Choose a target code to merge into.");
    const sources = mergeOpen.sources.filter((id) => id !== target);
    if (!sources.length) throw new Error("Select at least one code to merge.");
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
      throw new Error("Privacy data changed; wait for the refresh before merging.");
    }
    const startRev = privacyRevRef.current;
    const target = mergeOpen.target;
    const rows = [...mergePreview];
    const applied: string[] = [];
    try {
      for (let i = 0; i < rows.length; i += 1) {
        const row = rows[i];
        if (!row.can) {
          throw new Error(`Cannot merge ${byId.get(row.source)?.name || row.source}: ${row.blockers.join(", ")}`);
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
          throw new Error(`Cannot merge ${byId.get(row.source)?.name || row.source}: ${fresh.blockers.join(", ")}`);
        }
        if (fresh.fingerprint !== row.fingerprint) {
          setMergePreview(rows
            .filter((r) => !applied.includes(r.source))
            .map((r) => (r.source === row.source ? {
              source: r.source, counts: fresh.counts,
              warnings: fresh.warnings, blockers: fresh.blockers,
              can: fresh.can_delete, fingerprint: fresh.fingerprint,
            } : r)));
          setMergePartial(
            `Merge paused: “${byId.get(row.source)?.name || row.source}” or `
            + "its target changed since the preview (fingerprint mismatch). "
            + "Review the refreshed numbers below; unchanged steps keep "
            + "their reviewed fingerprints."
            + (applied.length
              ? ` ${applied.length} merge(s) already applied and removed `
                + "from the list below; confirm again to merge the rest."
              : " Confirm again to merge the remaining codes."));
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
        setMergePartial(
          `${applied.length} of ${rows.length} merges completed before the `
          + `failure (${errorText(e)}). The completed merges stay applied `
          + "and were removed from the list; use the app toolbar Undo "
          + "repeatedly to roll them back, then confirm again for the rest.");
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
      showToast(`Merged ${rows.length} code(s) into “${byId.get(target)?.name || target}”.`, true);
    }
  };

  const undoLast = async () => {
    await apiV1.undo();
    setToast(null);
    onNotice("Change undone.");
  };

  // -- render helpers ------------------------------------------------------
  const renderCounts = (label: string, c: CodeCounts, rollupAlso?: boolean) => (
    <div className="cb-count-block">
      <div className="cb-count-row">
        <span>{label}</span>
        <strong>{fmt(c.references)} refs · {fmt(c.sources)} src</strong>
      </div>
      <div className="meter" role="progressbar" aria-valuenow={Math.round(c.coverage * 100)}
        aria-valuemin={0} aria-valuemax={100} aria-label={`${label} coverage`}>
        <span style={{ width: pct(c.coded_chars, c.chars_total) }} />
      </div>
      <div className="muted small">
        {fmt(c.coded_chars)} / {fmt(c.chars_total)} chars ({pct(c.coded_chars, c.chars_total)})
        {rollupAlso && c.descendant_codes !== undefined
          ? ` · ${fmt(c.descendant_codes)} subcodes` : ""}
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
            aria-label={expandedNow ? `Collapse ${node.name}` : `Expand ${node.name}`}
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
              aria-label="New name"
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
              {isFolder && <span className="muted small"> ({fmt(roll.descendant_codes ?? 0)} codes)</span>}
            </span>
          )}
          {node.nickname && <span className="cb-chip">{highlight(node.nickname)}</span>}
          {node.role === "category" && <span className="cb-chip role" title="Category: codes its subcodes, never directly">category</span>}
          {node.aggregate && <span className="cb-chip role" title="Includes subcodes by default in roll-ups">Σ</span>}
          {node.description && <span className="cb-chip note" title={node.description}>✎</span>}
          {favoriteSet.has(node.id) && <span className="cb-chip fav" title="Favourite">★</span>}
          {shortcutByCode.has(node.id) && (
            <span className="cb-chip key" title={`Shortcut slot ${shortcutByCode.get(node.id)}`}>
              {shortcutByCode.get(node.id)}
            </span>
          )}
          {node.system && <span className="cb-chip role" title="System protected">system</span>}
          <span className="cb-counts" title="Direct references / including subcodes">
            {fmt(own.references)}{roll.references !== own.references ? ` Σ${fmt(roll.references)}` : ""}
          </span>
          <span className="cb-actions">
            <button type="button" className="btn ghost compact" disabled={busyNow}
              aria-label={`Rename ${node.name}`}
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
                aria-label={`Split ${node.name}`}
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
                Split
              </button>
            )}
            <button type="button" className="btn ghost compact" disabled={busyNow}
              aria-label={`Move ${node.name}`}
              onClick={(e) => { e.stopPropagation(); openMove(node); }}>
              Move
            </button>
            {node.type === "code" && (
              <button type="button" className="btn ghost compact danger" disabled={busyNow}
                aria-label={`Delete ${node.name}`}
                onClick={(e) => { e.stopPropagation(); openDelete(node); }}>
                Delete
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
          <h2>Codebook</h2>
          <p className="muted">
            {fmt(tree?.total ?? 0)} codes · {fmt(tree?.folders ?? 0)} folders
            {tree && tree.total !== tree.codes_total ? ` (${fmt(tree.codes_total)} total)` : ""}
          </p>
        </div>
        <div className="page-actions">
          <button className="btn primary" disabled={busyNow} onClick={() => openCreate("code")}>
            + New code
          </button>
          <button className="btn subtle" disabled={busyNow} onClick={() => openCreate("folder")}>
            + New folder
          </button>
          <button className="btn subtle"
            disabled={busyNow || !privacySynced || mergeSourceIds.length < 1}
            title={!privacySynced ? "Wait for the privacy refresh"
              : mergeSourceIds.length < 1 ? "Select a code to merge"
                : `Merge ${mergeSourceIds.map((id) => byId.get(id)?.name || id).join(", ")}`}
            onClick={() => {
              if (!privacySyncedRef.current) return;
              setMergePreview(null);
              setMergePartial(null);
              setMergeOpen({ target: "", sources: [...mergeSourceIds] });
            }}>
            Merge…
          </button>
          <button className="btn subtle" disabled={busyNow} onClick={onOpenExport}>
            Export
          </button>
          <button className="btn subtle" disabled={busyNow} onClick={onOpenImport}>
            Import
          </button>
          <button className="btn ghost" aria-label="Keyboard shortcuts"
            onClick={() => setHelpOpen(true)}>?</button>
        </div>
      </div>

      {error && (
        <div className="card cb-error" role="alert">
          <span>{error}</span>
          <button className="btn subtle compact" onClick={() => void load()}>Retry</button>
        </div>
      )}

      <div className="cb-toolbar">
        <div className="search-box">
          <input
            aria-label="Filter codes"
            placeholder="Filter by name, path, nickname, description…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          {query && (
            <button className="icon-btn" aria-label="Clear filter" onClick={() => setQuery("")}>×</button>
          )}
        </div>
        <span className="muted small">{fmt(filteredFlat.length)} of {fmt(tree?.flat.length ?? 0)} nodes</span>
        <label className="cb-sort">
          <span className="muted small">Sort</span>
          <select value={sort} onChange={(e) => setSort(e.target.value as typeof sort)}>
            <option value="path">Path</option>
            <option value="name">Name</option>
            <option value="references">Usage</option>
          </select>
        </label>
        <div className="cb-view-toggle" role="tablist" aria-label="View">
          <button className={view === "tree" ? "active" : ""} role="tab"
            aria-selected={view === "tree"} onClick={() => setView("tree")}>Tree</button>
          <button className={view === "table" ? "active" : ""} role="tab"
            aria-selected={view === "table"} onClick={() => setView("table")}>Table</button>
        </div>
        <div className="cb-toolbar-spacer" />
        <button className="btn ghost compact" disabled={busyNow} onClick={collapseAll}>Collapse all</button>
        <button className="btn ghost compact" disabled={busyNow} onClick={expandAll}>Expand all</button>
      </div>

      {privacySynced && selectedIds.size > 1 && (
        <div className="card cb-selection">
          <span>{selectedIds.size} selected: {selectedCodesLabel}</span>
          <button className="btn ghost compact" onClick={() => setSelectedIds(new Set())}>
            Clear selection
          </button>
        </div>
      )}

      <div className={`cb-workspace ${drawerOpen ? "with-drawer" : ""}`}>
        <div className="card cb-main">
          {!privacySynced ? (
            <div className="empty-state" role="status">
              <h3>Privacy data changed</h3>
              <p>The codebook is refreshing with the updated privacy data. Names and descriptions stay hidden until the refresh completes.</p>
              <div className="cb-empty-actions">
                <button className="btn subtle" onClick={() => void load()}>Retry refresh</button>
              </div>
            </div>
          ) : loading && !tree ? (
            <div className="muted">Loading codebook…</div>
          ) : !tree || tree.flat.length === 0 ? (
            <div className="empty-state">
              <h3>No codes yet</h3>
              <p>Create your first code, or import a codebook file.</p>
              <div className="cb-empty-actions">
                <button className="btn primary" disabled={busyNow} onClick={() => openCreate("code")}>New code</button>
                <button className="btn subtle" disabled={busyNow} onClick={onOpenImport}>Import codebook</button>
              </div>
            </div>
          ) : view === "tree" ? (
            treeVirtual ? (
              <div className="cb-tree-virtual" ref={treeWrapRef}
                data-testid="codebook-tree-virtual"
                onScroll={(e) => setTreeScrollTop(e.currentTarget.scrollTop)}>
                <ul role="tree" aria-label="Codebook" className="cb-tree"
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
              <ul role="tree" aria-label="Codebook" className="cb-tree"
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
                      <button className="th-sort" onClick={() => setSort("path")}>Code / path</button>
                    </th>
                    <th>Role</th>
                    <th aria-sort={sort === "references" ? "descending" : undefined}>
                      <button className="th-sort" onClick={() => setSort("references")}>Refs (own)</button>
                    </th>
                    <th>Refs incl. subcodes</th>
                    <th>Sources</th>
                    <th>Coded chars</th>
                    <th>Colour</th>
                    <th>Nickname</th>
                    <th>Aggregate</th>
                    <th>Memo</th>
                    <th>Modified</th>
                    <th>
                      <span className="sr-only">Select</span>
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
                      <td>{n.role === "category" ? "category" : "theme"}</td>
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
                        <input type="checkbox" aria-label={`Select ${n.name}`}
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
          <aside className="card cb-drawer" aria-label="Code properties">
            <div className="cb-drawer-head">
              <h3>{primaryNode.type === "folder" ? "Folder properties" : "Code properties"}</h3>
              <button className="icon-btn" aria-label="Close properties"
                onClick={() => requestDrawerSwitch(() => setSelectedId(null))}>×</button>
            </div>
            {primaryNode.type === "code" && draft ? (
              <div className="cb-drawer-body">
                <label className="field">
                  <span>Name</span>
                  <input value={draft.name} disabled={primaryNode.system || primaryNode.readonly}
                    onChange={(e) => updateDraft({ ...draft, name: e.target.value })} />
                </label>
                <label className="field">
                  <span>Nickname <span className="muted small">(short alias for quick coding)</span></span>
                  <input value={draft.nickname} maxLength={64}
                    onChange={(e) => updateDraft({ ...draft, nickname: e.target.value })} />
                </label>
                <label className="field">
                  <span>Description / code memo <span className="muted small">({draft.description.length}/20000)</span></span>
                  <textarea rows={6} maxLength={20000} value={draft.description}
                    onChange={(e) => updateDraft({ ...draft, description: e.target.value })} />
                </label>
                <div className="field">
                  <span>Colour</span>
                  <div className="cb-swatches">
                    <button type="button" className={`cb-swatch none ${draft.color === "" ? "active" : ""}`}
                      aria-label="No colour" onClick={() => updateDraft({ ...draft, color: "" })}>×</button>
                    {PALETTE.map((c) => (
                      <button key={c} type="button" className={`cb-swatch ${draft.color === c ? "active" : ""}`}
                        style={{ background: c }} aria-label={`Colour ${c}`}
                        onClick={() => updateDraft({ ...draft, color: c })} />
                    ))}
                  </div>
                  <input className="cb-hex" placeholder="#336699" value={draft.color}
                    onChange={(e) => updateDraft({ ...draft, color: e.target.value })} />
                </div>
                <div className="cb-form-row">
                  <label className="field">
                    <span>Role</span>
                    <select value={draft.role}
                      onChange={(e) => updateDraft({ ...draft, role: e.target.value as "theme" | "category" })}>
                      <option value="theme">Theme (codable)</option>
                      <option value="category">Category (organises subcodes)</option>
                    </select>
                  </label>
                  <label className="field cb-check">
                    <input type="checkbox" disabled={draft.role === "category"}
                      checked={draft.aggregate && draft.role !== "category"}
                      onChange={(e) => updateDraft({ ...draft, aggregate: e.target.checked })} />
                    <span>Aggregate subcodes</span>
                  </label>
                </div>
                <label className="field">
                  <span>Parent</span>
                  <select value={draft.parentId}
                    onChange={(e) => updateDraft({ ...draft, parentId: e.target.value })}>
                    <option value="">Top level</option>
                    {parentOptions.map((n) => (
                      <option key={n.id} value={n.id}>{n.path}</option>
                    ))}
                  </select>
                </label>
                {dirty && (
                  <div className="cb-dirty-actions">
                    <button className="btn primary compact" disabled={busyNow || drawerStale}
                      onClick={() => void act(async () => { await saveDraft(); }, "Code updated.")}>
                      Save
                    </button>
                    <button className="btn ghost compact" disabled={busyNow}
                      onClick={() => {
                        if (selectedId) {
                          try { window.sessionStorage.removeItem(draftKey(selectedId)); } catch { /* ignore */ }
                        }
                        updateDraft(savedDraft ? { ...savedDraft } : null);
                      }}>
                      Discard
                    </button>
                  </div>
                )}
                <div className="cb-counts-section">
                  {renderCounts("Own", detail?.counts?.own || primaryNode.counts.own)}
                  {renderCounts("Incl. subcodes", detail?.counts?.rollup || primaryNode.counts.rollup, true)}
                </div>
                <div className="cb-refs">
                  <h4>References {detail ? `(${fmt(detail.total_references)})` : ""}</h4>
                  {!detail ? <div className="muted small">Loading references…</div>
                    : detail.references.length === 0 ? (
                      <p className="muted small">No direct references.</p>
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
                                Open source
                              </button>
                            </li>
                          ))}
                        </ul>
                        {detail.references.length > refsPage * 50 && (
                          <button className="btn subtle compact"
                            onClick={() => setRefsPage((p) => p + 1)}>
                            Load more ({fmt(detail.references.length - refsPage * 50)} remaining)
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
                          showToast("Path copied.");
                        }
                      })
                      .catch(() => {
                        showToast(privacySyncedRef.current && privacyRevRef.current === startRev
                          ? path : "Copy failed.");
                      });
                  }}>
                    Copy path
                  </button>
                  <button className="btn subtle compact" disabled={busyNow || primaryNode.role === "category"}
                    title={primaryNode.role === "category" ? "A category has no own references to split" : "Split into new codes"}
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
                    Split…
                  </button>
                  <button className="btn danger compact" disabled={busyNow}
                    onClick={() => openDelete(primaryNode)}>
                    Delete…
                  </button>
                </div>
              </div>
            ) : (
              <div className="cb-drawer-body">
                <p className="muted small">
                  Folder roll-up: {fmt(primaryNode.counts.rollup.references)} references
                  from {fmt(primaryNode.counts.rollup.descendant_codes ?? 0)} codes.
                </p>
                <label className="field">
                  <span>Name</span>
                  <input value={draft?.name ?? primaryNode.name}
                    onChange={(e) => draft && updateDraft({ ...draft, name: e.target.value })} />
                </label>
                <label className="field">
                  <span>Parent</span>
                  <select value={draft?.parentId ?? (primaryNode.parent_id || "")}
                    onChange={(e) => draft && updateDraft({ ...draft, parentId: e.target.value })}>
                    <option value="">Top level</option>
                    {parentOptions.map((n) => (
                      <option key={n.id} value={n.id}>{n.path}</option>
                    ))}
                  </select>
                </label>
                {dirty && (
                  <div className="cb-dirty-actions">
                    <button className="btn primary compact" disabled={busyNow}
                      onClick={() => void act(async () => { await saveDraft(); }, "Folder updated.")}>
                      Save
                    </button>
                    <button className="btn ghost compact" disabled={busyNow}
                      onClick={() => updateDraft(savedDraft ? { ...savedDraft } : null)}>
                      Discard
                    </button>
                  </div>
                )}
                <button className="btn ghost compact" onClick={() => {
                  const startRev = privacyRevRef.current;
                  const path = primaryNode.path;
                  void navigator.clipboard?.writeText(path)
                    .then(() => {
                      if (privacySyncedRef.current && privacyRevRef.current === startRev) {
                        showToast("Path copied.");
                      }
                    })
                    .catch(() => {
                      showToast(privacySyncedRef.current && privacyRevRef.current === startRev
                        ? path : "Copy failed.");
                    });
                }}>
                  Copy path
                </button>
              </div>
            )}
          </aside>
        )}
      </div>

      {createOpen && (
        <div className="modal-backdrop" onMouseDown={(e) => { if (e.target === e.currentTarget) setCreateOpen(null); }}>
          <div className="modal" role="dialog" aria-modal="true"
            aria-label={createOpen.kind === "folder" ? "New folder" : "New code"}>
            <div className="modal-head">
              <div>
                <h2>{createOpen.kind === "folder" ? "New folder" : "New code"}</h2>
                {createOpen.another && <p className="muted small">Create another code.</p>}
              </div>
              <button className="icon-btn" aria-label="Close dialog" onClick={() => setCreateOpen(null)}>×</button>
            </div>
            <div className="modal-body">
              {createOpen.kind === "folder" ? (
                <label className="field">
                  <span>Folder name</span>
                  <input autoFocus value={createForm.folderName}
                    onChange={(e) => setCreateForm({ ...createForm, folderName: e.target.value })} />
                </label>
              ) : (
                <>
                  <label className="field">
                    <span>Name</span>
                    <input autoFocus value={createForm.name}
                      onChange={(e) => setCreateForm({ ...createForm, name: e.target.value })} />
                  </label>
                  <label className="field">
                    <span>Parent</span>
                    <select value={createForm.parent}
                      onChange={(e) => setCreateForm({ ...createForm, parent: e.target.value })}>
                      <option value="">Top level</option>
                      {(tree?.flat || []).map((n) => (
                        <option key={n.id} value={n.id}>{n.path}</option>
                      ))}
                    </select>
                  </label>
                  <label className="field">
                    <span>Description / coding rules</span>
                    <textarea rows={3} value={createForm.description}
                      onChange={(e) => setCreateForm({ ...createForm, description: e.target.value })} />
                  </label>
                  <div className="cb-form-row">
                    <label className="field">
                      <span>Nickname</span>
                      <input maxLength={64} value={createForm.nickname}
                        onChange={(e) => setCreateForm({ ...createForm, nickname: e.target.value })} />
                    </label>
                    <label className="field">
                      <span>Role</span>
                      <select value={createForm.role}
                        onChange={(e) => setCreateForm({
                          ...createForm,
                          role: e.target.value as "theme" | "category",
                          aggregate: e.target.value === "category" ? false : createForm.aggregate,
                        })}>
                        <option value="theme">Theme</option>
                        <option value="category">Category</option>
                      </select>
                    </label>
                  </div>
                  <label className="field cb-check">
                    <input type="checkbox" disabled={createForm.role === "category"}
                      checked={createForm.aggregate && createForm.role !== "category"}
                      onChange={(e) => setCreateForm({ ...createForm, aggregate: e.target.checked })} />
                    <span>Include subcodes by default in roll-ups</span>
                  </label>
                  <div className="field">
                    <span>Colour</span>
                    <div className="cb-swatches">
                      <button type="button" className={`cb-swatch none ${createForm.color === "" ? "active" : ""}`}
                        aria-label="No colour"
                        onClick={() => setCreateForm({ ...createForm, color: "" })}>×</button>
                      {PALETTE.map((c) => (
                        <button key={c} type="button"
                          className={`cb-swatch ${createForm.color === c ? "active" : ""}`}
                          style={{ background: c }} aria-label={`Colour ${c}`}
                          onClick={() => setCreateForm({ ...createForm, color: c })} />
                      ))}
                    </div>
                  </div>
                </>
              )}
              {createError && <p className="cb-error-text" role="alert">{createError}</p>}
              <div className="modal-actions">
                <button className="btn ghost" onClick={() => setCreateOpen(null)}>Cancel</button>
                {createOpen.kind === "code" && (
                  <button className="btn subtle" disabled={busyNow}
                    onClick={() => { void runCreate(true); }}>
                    Create &amp; add another
                  </button>
                )}
                <button className="btn primary" disabled={busyNow}
                  onClick={() => { void runCreate(false); }}>
                  Create {createOpen.kind}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {moveOpen && (
        <div className="modal-backdrop" onMouseDown={(e) => { if (e.target === e.currentTarget) setMoveOpen(null); }}>
          <div className="modal" role="dialog" aria-modal="true" aria-label="Move item">
            <div className="modal-head">
              <div><h2>Move “{moveOpen.name}”</h2></div>
              <button className="icon-btn" aria-label="Close dialog" onClick={() => setMoveOpen(null)}>×</button>
            </div>
            <div className="modal-body">
              <label className="field">
                <span>Destination (folder or code)</span>
                <select value={moveOpen.target}
                  onChange={(e) => setMoveOpen({ ...moveOpen, target: e.target.value, sibling: "" })}>
                  <option value="">Top level</option>
                  {moveTargetOptions.map((n) => (
                    <option key={n.id} value={n.id}>{n.path}</option>
                  ))}
                </select>
              </label>
              {moveOpen.kind === "code" && moveOpen.target && (
                <label className="field">
                  <span>Position</span>
                  <select value={moveOpen.place}
                    onChange={(e) => setMoveOpen({
                      ...moveOpen,
                      place: e.target.value as "end" | "before" | "after",
                      sibling: "",
                    })}>
                    <option value="end">At end</option>
                    {moveSiblingOptions.length > 0 && (
                      <>
                        <option value="before">Before sibling…</option>
                        <option value="after">After sibling…</option>
                      </>
                    )}
                  </select>
                </label>
              )}
              {moveOpen.kind === "code" && moveOpen.target
                && (moveOpen.place === "before" || moveOpen.place === "after") && (
                  <label className="field">
                    <span>Sibling</span>
                    <select value={moveOpen.sibling}
                      onChange={(e) => setMoveOpen({ ...moveOpen, sibling: e.target.value })}>
                      <option value="">Choose…</option>
                      {moveSiblingOptions.map((n) => (
                        <option key={n.id} value={n.id}>{n.name}</option>
                      ))}
                    </select>
                  </label>
                )}
              <div className="modal-actions">
                <button className="btn ghost" onClick={() => setMoveOpen(null)}>Cancel</button>
                <button className="btn primary" disabled={busyNow}
                  onClick={() => void act(async () => { await submitMove(); })}>
                  Move
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {deleteOpen && (
        <div className="modal-backdrop" onMouseDown={(e) => { if (e.target === e.currentTarget) setDeleteOpen(null); }}>
          <div className="modal" role="dialog" aria-modal="true" aria-label="Delete code">
            <div className="modal-head">
              <div>
                <h2>Delete “{deleteOpen.node.name}”</h2>
                <p className="muted small">{deleteOpen.node.path}</p>
              </div>
              <button className="icon-btn" aria-label="Close dialog" onClick={() => setDeleteOpen(null)}>×</button>
            </div>
            <div className="modal-body">
              {!deletePreview ? (
                <p className="muted">Loading preview…</p>
              ) : (
                <>
                  <div className="cb-delete-summary">
                    <span>{fmt(deletePreview.counts.children ?? 0)} subcodes</span>
                    <span>{fmt(deletePreview.counts.references ?? 0)} references (from {fmt(deletePreview.counts.sources ?? 0)} sources)</span>
                    {deletePreview.counts.matrices ? <span>{fmt(deletePreview.counts.matrices)} matrices</span> : null}
                    {deletePreview.counts.framework_matrices ? <span>{fmt(deletePreview.counts.framework_matrices)} frameworks</span> : null}
                    {deletePreview.counts.saved_queries ? <span>{fmt(deletePreview.counts.saved_queries)} saved queries</span> : null}
                    {deletePreview.counts.sets ? <span>{fmt(deletePreview.counts.sets)} sets</span> : null}
                    {deletePreview.counts.links ? <span>{fmt(deletePreview.counts.links)} links</span> : null}
                    {deletePreview.counts.annotations ? <span>{fmt(deletePreview.counts.annotations)} annotations</span> : null}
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
                          ? "Delete this code and all subcodes"
                          : "Delete only this code; keep subcodes"}
                      </span>
                    </label>
                    {deleteOpen.strategy === "promote_children" && (
                      <label className="field">
                        <span>Move own references to</span>
                        <select value={deleteOpen.reassign}
                          onChange={(e) => {
                            setDeleteOpen({ ...deleteOpen, reassign: e.target.value });
                            refreshDeletePreview("promote_children", e.target.value);
                          }}>
                          <option value="">Delete references (no target)</option>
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
                        <strong>Blocked:</strong>
                        <ul>
                          {deletePreview.blockers.map((b) => <li key={b}>{b}</li>)}
                        </ul>
                      </div>
                  )}
                  {deletePreview.blockers.includes("autonomy_policy_references_codes") && (
                    <label className="field cb-check">
                      <input type="checkbox" checked={deleteOpen.autonomy}
                        onChange={(e) => setDeleteOpen({ ...deleteOpen, autonomy: e.target.checked })} />
                      <span>Update AI autonomy policy (cannot be undone)</span>
                    </label>
                  )}
                  <div className="modal-actions">
                    <button className="btn ghost" onClick={() => setDeleteOpen(null)}>Cancel</button>
                    <button className="btn danger"
                      disabled={busyNow || !(
                        deletePreview.can_delete || (
                          deleteOpen.autonomy
                          && deletePreview.blockers.every((b) =>
                            b === "autonomy_policy_references_codes")))}
                      onClick={() => void act(async () => { await submitDelete(); })}>
                      Delete {fmt(deletePreview.counts.codes ?? 1)} code(s) and{" "}
                      {fmt(deletePreview.counts.references ?? 0)} reference(s)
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
          <div className="modal wide" role="dialog" aria-modal="true" aria-label="Merge codes">
            <div className="modal-head">
              <div><h2>Merge codes</h2></div>
              <button className="icon-btn" aria-label="Close dialog" disabled={busyNow}
                onClick={() => setMergeOpen(null)}>×</button>
            </div>
            <div className="modal-body">
              <p className="muted small">Sources: {selectedCodesLabel || "—"}</p>
              <label className="field">
                <span>Target code</span>
                <select value={mergeOpen.target} disabled={busyNow || Boolean(mergePreview)}
                  onChange={(e) => {
                    setMergeOpen({ ...mergeOpen, target: e.target.value });
                    setMergePreview(null);
                    setMergePartial(null);
                  }}>
                  <option value="">Choose…</option>
                  {mergeTargetOptions.map((n) => (
                    <option key={n.id} value={n.id}>{n.path}</option>
                  ))}
                </select>
              </label>
              {mergePartial && (
                <div className="cb-blockers" role="alert">
                  <strong>Partial merge:</strong>
                  <p>{mergePartial}</p>
                  <button className="btn ghost compact" disabled={busyNow}
                    onClick={() => { setMergeOpen(null); setMergePreview(null); setMergePartial(null); }}>
                    Close
                  </button>
                </div>
              )}
              {!mergePreview ? (
                <button className="btn subtle" disabled={busyNow || !mergeOpen.target}
                  onClick={() => void act(async () => { await runMergePreview(); })}>
                  Preview merge
                </button>
              ) : (
                <>
                  {mergePartial && (
                    <div className="cb-blockers" role="alert">
                      <strong>Merge paused:</strong>
                      <p>{mergePartial}</p>
                    </div>
                  )}
                  <table className="cb-table">
                    <thead>
                      <tr><th>Source</th><th>Refs</th><th>Children</th><th>Status</th></tr>
                    </thead>
                    <tbody>
                      {mergePreview.map((row) => (
                        <tr key={row.source}>
                          <td>{byId.get(row.source)?.name || row.source}</td>
                          <td>{fmt(row.counts.references ?? 0)}</td>
                          <td>{fmt(row.counts.children ?? 0)}</td>
                          <td>{row.can ? "ready" : `blocked: ${row.blockers.join(", ")}`}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  <div className="modal-actions">
                    <button className="btn ghost" disabled={busyNow}
                      onClick={() => { setMergeOpen(null); setMergePreview(null); setMergePartial(null); }}>
                      Cancel
                    </button>
                    <button className="btn primary"
                      disabled={busyNow || !mergePreview.every((r) => r.can)}
                      onClick={() => { void act(async () => { await submitMerge(); }); }}>
                      Merge {mergeSources.length} code(s)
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
          <div className="modal" role="dialog" aria-modal="true" aria-label="Keyboard shortcuts">
            <div className="modal-head">
              <div><h2>Codebook keyboard shortcuts</h2></div>
              <button className="icon-btn" aria-label="Close dialog" onClick={() => setHelpOpen(false)}>×</button>
            </div>
            <div className="modal-body">
              <table className="cb-table">
                <tbody>
                  <tr><td>↑ / ↓</td><td>Move focus</td></tr>
                  <tr><td>→ / ←</td><td>Expand / collapse (or move)</td></tr>
                  <tr><td>Home / End</td><td>First / last row</td></tr>
                  <tr><td>Enter</td><td>Select and open properties</td></tr>
                  <tr><td>F2</td><td>Rename inline</td></tr>
                  <tr><td>Delete</td><td>Delete code (opens dialog)</td></tr>
                  <tr><td>Space</td><td>Toggle selection</td></tr>
                  <tr><td>Ctrl/⌘+M</td><td>Move dialog</td></tr>
                  <tr><td>Ctrl/⌘+click</td><td>Add to selection</td></tr>
                  <tr><td>Shift+click</td><td>Range selection</td></tr>
                  <tr><td>Escape</td><td>Clear selection</td></tr>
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
                Undo
              </button>
            )}
            <button className="banner-close" aria-label="Dismiss notification"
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
