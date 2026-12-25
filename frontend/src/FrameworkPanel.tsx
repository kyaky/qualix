import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  apiV1,
  type CaseRecord,
  type CodeRow,
  type FrameworkCellView,
  type FrameworkRow,
  type FrameworkView,
  type SourceRow,
} from "./api";

interface Props {
  sources: SourceRow[];
  codes: CodeRow[];
  busy: boolean;
  privacyRevision: number;
  knownPrivacyRevision: number;
  privacyEpoch: number;
  refreshKey: number;
  run: (fn: () => Promise<void>, ok?: string) => Promise<void>;
  onChanged: () => Promise<void>;
  onPrivacyAdopted?: (revision: number) => void;
}

interface CellDraft {
  text: string;
  format: "plain" | "markdown";
  baseRevision: number;
  draftStartedAt: string;
  privacyRevision: number;
}

function utcStamp(): string {
  const ms = Date.now();
  return new Date(ms).toISOString();
}

function FwModal({
  title,
  subtitle,
  onClose,
  children,
}: {
  title: string;
  subtitle?: string;
  onClose: () => void;
  children: ReactNode;
}) {
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    const root = dialogRef.current;
    if (!root) return;
    const focusables = () =>
      Array.from(root.querySelectorAll<HTMLElement>(
        'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [href], [tabindex]:not([tabindex="-1"])',
      )).filter((el) => el.offsetParent !== null);
    (root.querySelector<HTMLElement>(
      '[autofocus], .modal-body input:not([disabled]), .modal-body textarea:not([disabled]), .modal-body select:not([disabled])',
    ) ?? focusables()[0] ?? root).focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing || event.keyCode === 229) return;
      if (event.key === "Escape") {
        event.preventDefault();
        onCloseRef.current();
        return;
      }
      if (event.key !== "Tab") return;
      const items = focusables();
      if (items.length === 0) {
        event.preventDefault();
        root.focus();
        return;
      }
      const first = items[0];
      const last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    root.addEventListener("keydown", onKeyDown);
    return () => {
      root.removeEventListener("keydown", onKeyDown);
      previous?.focus();
    };
  }, []);
  return (
    <div className="modal-backdrop"
      onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div ref={dialogRef} tabIndex={-1} className="modal wide" role="dialog"
        aria-modal="true" aria-label={title}>
        <div className="modal-head">
          <div>
            <h2>{title}</h2>
            {subtitle && <p className="muted small">{subtitle}</p>}
          </div>
          <button className="icon-btn" aria-label="Close dialog" onClick={onClose}>×</button>
        </div>
        <div className="modal-body">{children}</div>
      </div>
    </div>
  );
}

function cellKey(rowId: string, colId: string): string {
  return `${rowId}|${colId}`;
}

function emptyCell(): FrameworkCellView {
  return {
    summary: "", summary_format: "plain", updated_at: null,
    revision: 0, reference_count: 0,
  };
}

export default function FrameworkPanel({ sources, codes, busy, privacyRevision, knownPrivacyRevision, privacyEpoch, refreshKey, run, onChanged, onPrivacyAdopted }: Props) {
  const [frameworks, setFrameworks] = useState<FrameworkRow[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [view, setView] = useState<FrameworkView | null>(null);
  const [cases, setCases] = useState<CaseRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [viewLoading, setViewLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [drafts, setDrafts] = useState<Record<string, CellDraft>>({});
  const [createOpen, setCreateOpen] = useState(false);
  const [newName, setNewName] = useState("");
  const [rowSelection, setRowSelection] = useState<string[]>([]);
  const [colSelection, setColSelection] = useState<string[]>([]);
  const [rowPick, setRowPick] = useState("");
  const [colPick, setColPick] = useState("");
  const [filter, setFilter] = useState("");
  const [pendingSwitch, setPendingSwitch] = useState<string | null>(null);
  const [parentQuarantined, setParentQuarantined] = useState(false);
  const [viewReloadNonce, setViewReloadNonce] = useState(0);
  const loadSeq = useRef(0);
  const viewSeq = useRef(0);
  const selectedIdRef = useRef<string | null>(selectedId);
  selectedIdRef.current = selectedId;
  const effectivePrivacyRef = useRef(Math.max(privacyRevision, knownPrivacyRevision));
  const privacyRevisionRef = useRef(privacyRevision);
  privacyRevisionRef.current = privacyRevision;
  const onPrivacyAdoptedRef = useRef(onPrivacyAdopted);
  onPrivacyAdoptedRef.current = onPrivacyAdopted;
  const prevKnownRevRef = useRef(knownPrivacyRevision);
  const prevParentRevRef = useRef(privacyRevision);
  const prevEpochRef = useRef(privacyEpoch);
  const prevRefreshKeyRef = useRef(refreshKey);
  const frameworksRef = useRef<FrameworkRow[]>([]);
  const listBusyRef = useRef(false);
  const listQueuedRef = useRef(false);

  const clearSensitiveState = useCallback((keepView: boolean) => {
    setFrameworks([]);
    setCases([]);
    setDrafts({});
    setPendingSwitch(null);
    setFilter("");
    setRowPick("");
    setColPick("");
    setCreateOpen(false);
    setNewName("");
    setRowSelection([]);
    setColSelection([]);
    setViewLoading(false);
    if (!keepView) {
      setView(null);
      setSelectedId(null);
    }
  }, []);

  const adoptPrivacyRevision = useCallback((
    rev: number, keepView = false, bumpNonce = true,
  ) => {
    if (!(rev > effectivePrivacyRef.current)) return false;
    effectivePrivacyRef.current = rev;
    setParentQuarantined(rev > privacyRevisionRef.current);
    onPrivacyAdoptedRef.current?.(rev);
    viewSeq.current += 1;
    loadSeq.current += 1;
    clearSensitiveState(keepView);
    if (bumpNonce) setViewReloadNonce((v) => v + 1);
    return true;
  }, [clearSensitiveState]);

  const loadList = useCallback(async () => {
    if (listBusyRef.current) {
      listQueuedRef.current = true;
      return;
    }
    listBusyRef.current = true;
    try {
      do {
        listQueuedRef.current = false;
        const seq = ++loadSeq.current;
        setLoadError(null);
        let firstError: string | null = null;
        const casesPromise = apiV1.cases().then((cs) => {
          if (typeof cs.privacy_revision === "number") {
            if (cs.privacy_revision < effectivePrivacyRef.current) {
              // Older-generation payload must not repopulate case options.
              return;
            }
            if (cs.privacy_revision > effectivePrivacyRef.current
                && adoptPrivacyRevision(cs.privacy_revision, false)) {
              // Adopt a newer privacy generation immediately, regardless of
              // whether this request was superseded by a duplicate refresh.
              listQueuedRef.current = true;
            }
          }
          if (seq === loadSeq.current) setCases(cs.cases);
        }).catch((e) => {
          firstError = firstError ?? (e instanceof Error ? e.message : String(e));
        });
        const fwPromise = apiV1.frameworks().then((fw) => {
          if (seq !== loadSeq.current) return;
          frameworksRef.current = fw.frameworks;
          setFrameworks(fw.frameworks);
          setSelectedId((prev) => {
            if (prev && fw.frameworks.some((f) => f.id === prev)) return prev;
            return fw.frameworks[0]?.id ?? null;
          });
        }).catch((e) => {
          firstError = firstError ?? (e instanceof Error ? e.message : String(e));
        });
        await Promise.allSettled([casesPromise, fwPromise]);
        if (firstError && seq === loadSeq.current) setLoadError(firstError);
        if (seq === loadSeq.current) setLoading(false);
      } while (listQueuedRef.current);
    } finally {
      listBusyRef.current = false;
    }
  }, [adoptPrivacyRevision]);

  useEffect(() => { void loadList(); }, [loadList]);

  const reconcileDrafts = useCallback((next: FrameworkView, preserveDrafts: boolean) => {
    setDrafts((prev) => {
      if (!preserveDrafts || Object.keys(prev).length === 0) return {};
      const kept: Record<string, CellDraft> = {};
      const validKeys = new Set<string>();
      next.rows.forEach((r) => next.columns.forEach((c) => validKeys.add(cellKey(r.id, c.id))));
      for (const [key, draft] of Object.entries(prev)) {
        // Never silently rebase a draft onto a newer server revision; the
        // grid marks it as conflicted and requires explicit resolution.
        if (!validKeys.has(key) || draft.privacyRevision !== next.privacy_revision) continue;
        kept[key] = draft;
      }
      return kept;
    });
  }, []);

  const applyView = useCallback((next: FrameworkView) => {
    setView(next);
    reconcileDrafts(next, true);
  }, [reconcileDrafts]);

  const loadView = useCallback(async (id: string, preserveDrafts = true) => {
    const seq = ++viewSeq.current;
    setViewLoading(true);
    try {
      const next = await apiV1.framework(id);
      // Inspect the privacy generation before the sequence guard so a
      // superseded response can still reveal a newer withdrawal.
      if (typeof next.privacy_revision === "number") {
        if (next.privacy_revision < effectivePrivacyRef.current) {
          // Older-generation view response must never restore withdrawn text.
          return;
        }
        if (next.privacy_revision > effectivePrivacyRef.current) {
          const wasCurrent = seq === viewSeq.current;
          adoptPrivacyRevision(next.privacy_revision, false, false);
          if (wasCurrent) {
            setView(next);
            setSelectedId(id);
          } else {
            setViewReloadNonce((v) => v + 1);
          }
          void loadList();
          return;
        }
      }
      if (seq !== viewSeq.current) return;
      setView(next);
      reconcileDrafts(next, preserveDrafts);
      if (typeof next.privacy_revision === "number"
          && next.privacy_revision === effectivePrivacyRef.current
          && next.privacy_revision > privacyRevisionRef.current) {
        void loadList();
      }
    } catch (e) {
      if (seq === viewSeq.current) {
        setLoadError(e instanceof Error ? e.message : String(e));
      }
    } finally {
      if (seq === viewSeq.current) setViewLoading(false);
    }
  }, [reconcileDrafts, adoptPrivacyRevision, loadList]);

  const acceptMutationView = useCallback((updated: FrameworkView): boolean => {
    if (typeof updated.privacy_revision === "number") {
      if (updated.privacy_revision < effectivePrivacyRef.current) {
        // Delayed mutation response from a pre-withdrawal generation: ignore
        // it entirely and refetch the current view if one is selected.
        if (selectedIdRef.current) void loadView(selectedIdRef.current, false);
        return false;
      }
      if (updated.privacy_revision > effectivePrivacyRef.current) {
        adoptPrivacyRevision(updated.privacy_revision, false);
        void loadList();
        return false;
      }
    }
    return true;
  }, [adoptPrivacyRevision, loadList, loadView]);

  useEffect(() => {
    setDrafts({});
    setView(null);
    setRowPick("");
    setColPick("");
    setFilter("");
    if (selectedId) void loadView(selectedId, false);
  }, [selectedId, loadView, viewReloadNonce]);

  useEffect(() => {
    const epochChanged = prevEpochRef.current !== privacyEpoch;
    const knownChanged = prevKnownRevRef.current !== knownPrivacyRevision;
    const parentChanged = prevParentRevRef.current !== privacyRevision;
    prevEpochRef.current = privacyEpoch;
    prevKnownRevRef.current = knownPrivacyRevision;
    prevParentRevRef.current = privacyRevision;
    if (epochChanged || (knownChanged
        && knownPrivacyRevision > effectivePrivacyRef.current)) {
      if (knownPrivacyRevision > effectivePrivacyRef.current) {
        effectivePrivacyRef.current = knownPrivacyRevision;
      }
      setParentQuarantined(effectivePrivacyRef.current > privacyRevision);
      setLoadError(null);
      loadSeq.current += 1;
      viewSeq.current += 1;
      clearSensitiveState(false);
      setViewReloadNonce((v) => v + 1);
      void loadList();
    } else if (knownChanged || parentChanged) {
      setParentQuarantined(effectivePrivacyRef.current > privacyRevision);
    }
  }, [privacyRevision, knownPrivacyRevision, privacyEpoch,
      clearSensitiveState, loadList]);

  const availableSources = parentQuarantined ? [] : sources;
  const availableCodes = parentQuarantined ? [] : codes;

  useEffect(() => {
    if (prevRefreshKeyRef.current === refreshKey) return;
    prevRefreshKeyRef.current = refreshKey;
    void loadList();
    if (selectedIdRef.current) void loadView(selectedIdRef.current, true);
  }, [refreshKey, loadList, loadView]);

  const rowOptions = useMemo(() => {
    const out: Array<{ id: string; label: string }> = [];
    cases.forEach((c) => out.push({ id: c.item.id, label: `Case · ${c.item.name}` }));
    availableSources.forEach((s) => out.push({ id: s.item_id, label: `Source · ${s.name}` }));
    return out;
  }, [cases, availableSources]);

  const dirtyKeys = useMemo(() => {
    if (!view) return [] as string[];
    return Object.keys(drafts).filter((key) => {
      const [rowId, colId] = key.split("|");
      const cell = view.cells[key] || emptyCell();
      const draft = drafts[key];
      return draft.text !== cell.summary || draft.format !== cell.summary_format;
    });
  }, [drafts, view]);

  const editCell = (key: string, patch: Partial<Pick<CellDraft, "text" | "format">>) => {
    if (!view) return;
    setDrafts((prev) => {
      const cell = view.cells[key] || emptyCell();
      const existing = prev[key];
      const base = existing || {
        text: cell.summary,
        format: cell.summary_format,
        baseRevision: cell.revision,
        draftStartedAt: utcStamp(),
        privacyRevision: view.privacy_revision,
      };
      return { ...prev, [key]: { ...base, ...patch } };
    });
  };

  const saveKey = (key: string) =>
    run(
      async () => {
        if (!view) return;
        const draft = drafts[key];
        if (!draft) return;
        const [rowId, colId] = key.split("|");
        let updated: FrameworkView;
        try {
          updated = await apiV1.setFrameworkCell(view.id, {
            row_item_id: rowId,
            col_item_id: colId,
            summary: draft.text,
            summary_format: draft.format,
            expected_revision: draft.baseRevision,
            expected_privacy_revision: draft.privacyRevision,
            draft_started_at: draft.draftStartedAt,
          });
        } catch (e) {
          await loadView(view.id, true);
          await onChanged();
          throw e;
        }
        if (!acceptMutationView(updated)) return;
        setView(updated);
        reconcileDrafts(updated, true);
        setDrafts((prev) => {
          const next = { ...prev };
          delete next[key];
          return next;
        });
        await onChanged();
      },
      "Summary saved.",
    );

  const saveAll = () =>
    run(
      async () => {
        if (!view) return;
        const keys = dirtyKeys;
        if (keys.length === 0) throw new Error("No unsaved summary changes.");
        let latest = view;
        for (const key of keys) {
          const draft = drafts[key];
          if (!draft) continue;
          const [rowId, colId] = key.split("|");
          try {
            latest = await apiV1.setFrameworkCell(latest.id, {
              row_item_id: rowId,
              col_item_id: colId,
              summary: draft.text,
              summary_format: draft.format,
              expected_revision: draft.baseRevision,
              expected_privacy_revision: draft.privacyRevision,
              draft_started_at: draft.draftStartedAt,
            });
          } catch (e) {
            await loadView(view.id, true);
            await onChanged();
            throw e;
          }
          if (!acceptMutationView(latest)) return;
          setView(latest);
          reconcileDrafts(latest, true);
          setDrafts((prev) => {
            const next = { ...prev };
            delete next[key];
            return next;
          });
        }
        await onChanged();
      },
      "All summaries saved.",
    );

  const createFramework = () =>
    run(
      async () => {
        if (!newName.trim()) throw new Error("Framework name is required.");
        if (colSelection.length === 0) throw new Error("Choose at least one code column.");
        const res = await apiV1.createFramework({
          name: newName.trim(),
          row_ids: rowSelection,
          column_ids: colSelection,
          expected_privacy_revision: effectivePrivacyRef.current,
          draft_started_at: new Date(Date.now()).toISOString(),
        });
        setCreateOpen(false);
        setNewName("");
        setRowSelection([]);
        setColSelection([]);
        const newId = res.framework.item_id ?? res.framework.id ?? "";
        setSelectedId(newId);
        await onChanged();
      },
      "Framework created.",
    );

  const addItem = (kind: "row" | "column") =>
    run(
      async () => {
        if (!view) return;
        const itemId = kind === "row" ? rowPick : colPick;
        if (!itemId) throw new Error(kind === "row" ? "Choose a row item." : "Choose a code column.");
        const updated = await apiV1.addFrameworkItem(view.id, kind, itemId);
        if (!acceptMutationView(updated)) return;
        applyView(updated);
        if (kind === "row") setRowPick(""); else setColPick("");
        await onChanged();
      },
      kind === "row" ? "Row added." : "Column added.",
    );

  const filteredRows = useMemo(() => {
    if (!view) return [];
    const q = filter.trim().toLowerCase();
    if (!q) return view.rows;
    return view.rows.filter((r) =>
      `${r.name} ${r.path}`.toLowerCase().includes(q));
  }, [view, filter]);

  const addableRows = rowOptions.filter((o) => !view?.rows.some((r) => r.id === o.id));
  const addableCols = availableCodes.filter((c) => !view?.columns.some((x) => x.id === c.code_id));

  const resolveOverwrite = (key: string, viewNow: FrameworkView, draft: CellDraft) =>
    run(
      async () => {
        const [rowId, colId] = key.split("|");
        const current = viewNow.cells[key] || emptyCell();
        const updated = await apiV1.setFrameworkCell(viewNow.id, {
          row_item_id: rowId,
          col_item_id: colId,
          summary: draft.text,
          summary_format: draft.format,
          expected_revision: current.revision,
          expected_privacy_revision: viewNow.privacy_revision,
          draft_started_at: draft.draftStartedAt,
        });
        if (!acceptMutationView(updated)) return;
        setView(updated);
        reconcileDrafts(updated, true);
        setDrafts((prev) => {
          const next = { ...prev };
          delete next[key];
          return next;
        });
        await onChanged();
      },
      "Summary overwritten with your draft.",
    );

  const openCreate = () => {
    setRowSelection([]);
    setColSelection([]);
    setCreateOpen(true);
  };

  const requestSelectFramework = (id: string) => {
    if (busy || id === selectedId) return;
    if (dirtyKeys.length > 0) setPendingSwitch(id);
    else setSelectedId(id);
  };

  const guardedNewFramework = () => {
    if (dirtyKeys.length > 0) setPendingSwitch("__create__");
    else openCreate();
  };

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h2>Framework matrices</h2>
          <p className="muted">
            Cross rows (cases or sources) with code columns and write summaries for synthesis.
          </p>
        </div>
        <div className="page-actions">
          <button className="btn subtle" disabled={busy || dirtyKeys.length === 0}
            onClick={() => setDrafts({})}>Discard drafts</button>
          <button className="btn primary" disabled={busy || !view || dirtyKeys.length === 0}
            onClick={() => void saveAll()}>
            Save all{dirtyKeys.length ? ` (${dirtyKeys.length})` : ""}
          </button>
          <button className="btn subtle" disabled={busy} onClick={() => guardedNewFramework()}>
            New framework</button>
        </div>
      </div>

      {loadError && (
        <div className="warning-box" role="alert">
          <strong>Framework error: {loadError}</strong>
          <div>
            <button className="btn subtle compact" onClick={() => {
              setLoadError(null);
              if (selectedId) void loadView(selectedId);
              else void loadList();
            }}>Retry</button>
          </div>
        </div>
      )}

      {loading ? (
        <p className="muted">Loading frameworks…</p>
      ) : frameworks.length === 0 ? (
        <div className="card">
          <h3>No framework matrices yet</h3>
          <p className="muted">
            Create a framework to compare cases or sources across code columns, with a summary for each cell.
          </p>
          <button className="btn primary" disabled={busy || availableCodes.length === 0}
            onClick={() => guardedNewFramework()}>
            New framework
          </button>
          {availableCodes.length === 0 && <p className="muted small">Create at least one code first.</p>}
        </div>
      ) : (
        <div className="framework-layout">
          <aside className="card framework-list" aria-label="Frameworks">
            <div className="card-head">
              <h3>Frameworks <span className="count-pill">{frameworks.length}</span></h3>
            </div>
            <div className="case-list-items">
              {frameworks.map((f) => (
                <button key={f.id}
                  className={`case-list-item ${selectedId === f.id ? "active" : ""}`}
                  aria-current={selectedId === f.id ? "true" : undefined}
                  onClick={() => requestSelectFramework(f.id)}>
                  <strong>{f.name}</strong>
                </button>
              ))}
            </div>
            {dirtyKeys.length > 0 && (
              <p className="muted small" role="status">
                {dirtyKeys.length} unsaved cell{dirtyKeys.length === 1 ? "" : "s"} in this framework.
              </p>
            )}
          </aside>

          <section className="card framework-main" aria-label="Framework grid">
            {!view ? (
              <p className="muted">{viewLoading ? "Loading framework…" : "Select a framework."}</p>
            ) : (
              <>
                <div className="card-head">
                  <div>
                    <h3>{view.name}</h3>
                    <p className="muted small">
                      {view.rows.length} rows × {view.columns.length} columns · privacy revision {view.privacy_revision}
                    </p>
                  </div>
                </div>
                <div className="framework-tools">
                  <label className="field">
                    <span>Filter rows</span>
                    <input value={filter} onChange={(e) => setFilter(e.target.value)}
                      placeholder="Filter rows" />
                  </label>
                  <div className="framework-add-row">
                    <select aria-label="Add row item" value={rowPick}
                      onChange={(e) => setRowPick(e.target.value)} disabled={busy}>
                      <option value="">Add row…</option>
                      {addableRows.map((o) => (
                        <option key={o.id} value={o.id}>{o.label}</option>
                      ))}
                    </select>
                    <button className="btn subtle compact" disabled={busy || !rowPick}
                      onClick={() => void addItem("row")}>Add row</button>
                  </div>
                  <div className="framework-add-row">
                    <select aria-label="Add column code" value={colPick}
                      onChange={(e) => setColPick(e.target.value)} disabled={busy}>
                      <option value="">Add code column…</option>
                      {addableCols.map((c) => (
                        <option key={c.code_id} value={c.code_id}>
                          {c.hierarchical_name || c.name}
                        </option>
                      ))}
                    </select>
                    <button className="btn subtle compact" disabled={busy || !colPick}
                      onClick={() => void addItem("column")}>Add column</button>
                  </div>
                </div>
                {view.rows.length === 0 || view.columns.length === 0 ? (
                  <p className="muted small">
                    Add at least one row and one code column to start writing summaries.
                  </p>
                ) : (
                  <div className="framework-grid-wrap">
                    <table className="framework-grid"
                      aria-label="Framework summaries by row and code column">
                      <thead>
                        <tr>
                          <th scope="col">Row</th>
                          {view.columns.map((c) => (
                            <th key={c.id} scope="col">{c.name}</th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {filteredRows.length === 0 && (
                          <tr>
                            <td colSpan={view.columns.length + 1} className="muted">
                              No rows match this filter.
                            </td>
                          </tr>
                        )}
                        {filteredRows.map((row) => (
                          <tr key={row.id}>
                            <th scope="row" title={row.path}>{row.name}</th>
                            {view.columns.map((col) => {
                              const key = cellKey(row.id, col.id);
                              const cell = view.cells[key] || emptyCell();
                              const draft = drafts[key];
                              const text = draft ? draft.text : cell.summary;
                              const format = draft ? draft.format : cell.summary_format;
                              const dirty = draft && (draft.text !== cell.summary ||
                                draft.format !== cell.summary_format);
                              const conflict = Boolean(dirty && draft &&
                                (draft.baseRevision !== cell.revision ||
                                  draft.privacyRevision !== view.privacy_revision));
                              return (
                                <td key={col.id} className={conflict ? "dirty conflict" : dirty ? "dirty" : ""}>
                                  <textarea
                                    id={`cell-${key}`}
                                    aria-label={`Summary for ${row.name} × ${col.name}`}
                                    rows={3}
                                    value={text}
                                    maxLength={8000}
                                    disabled={busy}
                                    onChange={(e) => editCell(key, { text: e.target.value })}
                                    placeholder="Write a synthesis summary…"
                                  />
                                  <div className="framework-cell-foot">
                                    <span className="muted small">
                                      {cell.reference_count} ref{cell.reference_count === 1 ? "" : "s"}
                                      {cell.updated_at ? ` · saved ${cell.updated_at}` : ""}
                                    </span>
                                    <select aria-label={`Summary format for ${row.name} × ${col.name}`}
                                      value={format} disabled={busy}
                                      onChange={(e) => editCell(key, {
                                        format: e.target.value as "plain" | "markdown",
                                      })}>
                                      <option value="plain">Plain</option>
                                      <option value="markdown">Markdown</option>
                                    </select>
                                    <button className="btn subtle compact"
                                      disabled={busy || !dirty}
                                      onClick={() => void saveKey(key)}>Save</button>
                                  </div>
                                  {conflict && draft && (
                                    <div className="field-error" role="alert">
                                      Server summary changed.
                                      <button className="link-btn" disabled={busy}
                                        onClick={() => {
                                          setDrafts((prev) => {
                                            const next = { ...prev };
                                            delete next[key];
                                            return next;
                                          });
                                        }}>Use server version</button>
                                      <button className="link-btn" disabled={busy}
                                        onClick={() => void resolveOverwrite(key, view, draft)}>
                                        Overwrite
                                      </button>
                                    </div>
                                  )}
                                  {dirty && !conflict && <span className="muted small">Unsaved</span>}
                                </td>
                              );
                            })}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </>
            )}
          </section>
        </div>
      )}

      {pendingSwitch && (
        <FwModal title="Discard unsaved summaries?"
          subtitle="You have unsaved summary edits in this framework."
          onClose={() => setPendingSwitch(null)}>
          <div className="modal-form">
            <div className="inline-actions">
              <button className="btn danger" disabled={busy}
                onClick={() => {
                  const target = pendingSwitch;
                  setPendingSwitch(null);
                  setDrafts({});
                  if (target === "__create__") openCreate();
                  else setSelectedId(target);
                }}>Discard drafts</button>
              <button className="btn ghost" disabled={busy}
                onClick={() => setPendingSwitch(null)}>Cancel</button>
            </div>
          </div>
        </FwModal>
      )}

      {createOpen && (
        <FwModal title="New framework"
          subtitle="Choose rows (cases or sources) and code columns. Rows and columns can be adjusted later."
          onClose={() => setCreateOpen(false)}>
          <div className="modal-form">
            <label className="field">
              <span>Framework name</span>
              <input autoFocus value={newName} disabled={busy}
                onChange={(e) => setNewName(e.target.value)} />
            </label>
            <div className="framework-pick-cols">
              <fieldset>
                <legend>Rows (cases and sources)</legend>
                {rowOptions.length === 0 ? (
                  <p className="muted small">No cases or sources available.</p>
                ) : (
                  <div className="link-list">
                    {rowOptions.map((o) => (
                      <label key={o.id} className="check-row">
                        <input type="checkbox"
                          checked={rowSelection.includes(o.id)}
                          onChange={(e) => setRowSelection((prev) =>
                            e.target.checked ? [...prev, o.id]
                              : prev.filter((id) => id !== o.id))} />
                        <span>{o.label}</span>
                      </label>
                    ))}
                  </div>
                )}
              </fieldset>
              <fieldset>
                <legend>Columns (codes)</legend>
                {availableCodes.length === 0 ? (
                  <p className="muted small">Create at least one code first.</p>
                ) : (
                  <div className="link-list">
                    {availableCodes.map((c) => (
                      <label key={c.code_id} className="check-row">
                        <input type="checkbox"
                          checked={colSelection.includes(c.code_id)}
                          onChange={(e) => setColSelection((prev) =>
                            e.target.checked ? [...prev, c.code_id]
                              : prev.filter((id) => id !== c.code_id))} />
                        <span>{c.hierarchical_name || c.name}</span>
                      </label>
                    ))}
                  </div>
                )}
              </fieldset>
            </div>
            <div className="inline-actions">
              <button className="btn primary"
                disabled={busy || !newName.trim() || colSelection.length === 0}
                onClick={() => void createFramework()}>Create framework</button>
              <button className="btn ghost" disabled={busy}
                onClick={() => setCreateOpen(false)}>Cancel</button>
            </div>
          </div>
        </FwModal>
      )}
    </div>
  );
}
