import { useEffect, useMemo, useRef, useState } from "react";
import {
  ApiError,
  apiV1,
  type CodeRow,
  type SplitPreview,
  type SplitRefRow,
} from "./api";

interface Props {
  code: CodeRow;
  allCodes: CodeRow[];
  busy: boolean;
  privacyRevision: number;
  onClose: () => void;
  onChanged: () => void;
  onPrivacyAdopted?: (revision: number) => void;
  onRefresh?: () => void;
}

interface NewCodeDraft {
  name: string;
  description: string;
  color: string;
}

const COLORS = ["", "#336699", "#996633", "#2f9e6e", "#8c6bb1", "#c0392b", "#d9822b"];

function parseColor(value: string): number | null {
  if (!value) return null;
  const m = /^#([0-9a-fA-F]{6})$/.exec(value.trim());
  if (!m) return null;
  return parseInt(`ff${m[1]}`, 16);
}

function errorText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

export default function SplitCodeDialog({
  code, allCodes, busy, privacyRevision, onClose, onChanged,
  onPrivacyAdopted, onRefresh,
}: Props) {
  const [step, setStep] = useState<1 | 2 | 3>(1);
  const [mode, setMode] = useState<"category" | "independent">("category");
  const [defaultTarget, setDefaultTarget] = useState("unassigned");
  const [parentId, setParentId] = useState("");
  const [copyDescription, setCopyDescription] = useState(false);
  const [drafts, setDrafts] = useState<NewCodeDraft[]>([
    { name: "", description: "", color: "" },
    { name: "", description: "", color: "" },
  ]);
  const [preview, setPreview] = useState<SplitPreview | null>(null);
  const [refs, setRefs] = useState<SplitRefRow[]>([]);
  const [page, setPage] = useState(1);
  const [assignments, setAssignments] = useState<Record<string, string[]>>({});
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [staleNotice, setStaleNotice] = useState<string | null>(null);
  const [previewKey, setPreviewKey] = useState("");
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const mountedRef = useRef(true);
  const draftStartedRef = useRef(new Date().toISOString());
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const submittingRef = useRef(submitting);
  submittingRef.current = submitting;
  const previewSeqRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    const root = dialogRef.current;
    const focusables = () => Array.from(root?.querySelectorAll<HTMLElement>(
      'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [href], [tabindex]:not([tabindex="-1"])',
    ) ?? []).filter((el) => el.offsetParent !== null);
    const previous = document.activeElement as HTMLElement | null;
    // Focus the first interactive control (not the tabIndex=-1 dialog root)
    // so Shift+Tab is immediately trapped inside the dialog.
    const initial = root?.querySelector<HTMLElement>(
      ".modal-body input:not([disabled]), .modal-body textarea:not([disabled]), .modal-body select:not([disabled])",
    ) ?? focusables()[0] ?? root;
    initial?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Escape") {
        if (!submittingRef.current) {
          e.stopPropagation();
          onCloseRef.current();
        }
        return;
      }
      if (e.key !== "Tab" || !root) return;
      const focusable = focusables();
      if (focusable.length === 0) {
        e.preventDefault();
        root.focus();
        return;
      }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      const active = document.activeElement as HTMLElement | null;
      if (!active || !focusable.includes(active)) {
        // Focus on the dialog root or outside the focusable list: wrap rather
        // than letting Tab/Shift+Tab escape into the underlying application.
        e.preventDefault();
        (e.shiftKey ? last : first).focus();
        return;
      }
      if (e.shiftKey && active === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && active === last) {
        e.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", onKey);
    return () => {
      mountedRef.current = false;
      document.removeEventListener("keydown", onKey);
      if (previous && previous.isConnected) previous.focus();
    };
  }, []);

  const codeName = code.hierarchical_name || code.name;
  // Once the server preview arrives it is authoritative for the code's
  // identity (a concurrent rename must not leave the dialog naming the wrong
  // original code).  Fall back to the prop only before the first preview.
  const previewCode = preview?.code || null;
  const displayName = previewCode?.name || (code.hierarchical_name || code.name);
  const displayPath = previewCode?.path || code.hierarchical_name || code.name;
  const displayRefCount = previewCode?.ref_counts?.own ?? code.reference_count;
  const renameNotice = (res: SplitPreview): string | null => (
    res.code && res.code.name && res.code.name !== code.name
      ? `This code is now named “${res.code.name}” (renamed elsewhere). The preview refers to the renamed code — review before splitting.`
      : null);
  const allowedParents = useMemo(
    () => allCodes.filter((c) => c.code_role !== "category"),
    [allCodes],
  );

  const payloadKey = (p: {
    new_codes: Array<{ name: string; description?: string; color_argb?: number | null }>;
    mode: string;
    default: string;
    parent_id: string | null;
  }) => JSON.stringify([
    p.mode,
    p.default,
    p.parent_id ?? null,
    p.new_codes.map((c) => [c.name, c.description ?? "", c.color_argb ?? null]),
  ]);

  // Any change to the split definition invalidates the preview: the preview's
  // displayed target names and the fingerprint were computed for the previous
  // draft options, so keep no assignments or stale preview around.
  const invalidatePreview = (notice: string | null = null) => {
    previewSeqRef.current += 1;
    setPreview(null);
    setPreviewKey("");
    setRefs([]);
    setAssignments({});
    setPage(1);
    setStep(1);
    if (notice) setStaleNotice(notice);
  };

  const setModeSafe = (next: "category" | "independent") => {
    setMode(next);
    setDefaultTarget(next === "category" ? "unassigned" : "keep");
    invalidatePreview();
  };

  const updateDraft = (idx: number, patch: Partial<NewCodeDraft>) => {
    setDrafts((prev) => prev.map((row, i) => (i === idx ? { ...row, ...patch } : row)));
    invalidatePreview();
  };

  const buildPayload = (targetPage = 1) => {
    const newCodes = drafts.map((d, idx) => ({
      ref: `n${idx + 1}`,
      name: d.name.trim(),
      description: d.description,
      color_argb: parseColor(d.color),
    }));
    return {
      code_id: code.code_id,
      new_codes: newCodes,
      mode,
      default: defaultTarget,
      parent_id: mode === "independent" ? (parentId || null) : null,
      page: targetPage,
      page_size: 200,
    };
  };

  const loadPreview = async (targetPage = 1, append = false) => {
    const seq = ++previewSeqRef.current;
    const payload = buildPayload(targetPage);
    const requestKey = payloadKey(payload);
    const appendBase = append ? preview : null;
    setLoading(true);
    setError(null);
    setStaleNotice(null);
    try {
      const res = await apiV1.splitPreview(payload);
      const resRev = res.privacy_revision ?? privacyRevision;
      if (resRev > privacyRevision) {
        // The server already moved to a newer privacy revision (withdrawal
        // happened before App refreshed): always hand the revision to the
        // host — even if the dialog was closed while the request was in
        // flight — and never show/paginate the stale preview.
        onPrivacyAdopted?.(resRev);
        if (mountedRef.current) onClose();
        return;
      }
      if (!mountedRef.current) return;
      if (seq !== previewSeqRef.current) return;
      if (append && (
          !appendBase
          || res.fingerprint !== appendBase.fingerprint
          || (res.privacy_revision ?? 0) !== (appendBase.privacy_revision ?? 0))) {
        // Pagination must never silently adopt a newer fingerprint/privacy
        // revision: the earlier rows and assignments may be stale.
        invalidatePreview("References or privacy state changed — reload preview before splitting.");
        return;
      }
      setPreview(res);
      setPreviewKey(requestKey);
      setPage(targetPage);
      if (!append) setAssignments({});
      if (!append) setRefs(res.refs.items);
      else setRefs((prev) => [...prev, ...res.refs.items]);
      if (res.blockers.length > 0) {
        setError(`Cannot split this code: ${res.blockers.join(", ")}`);
      } else {
        setStep(2);
      }
      const notice = renameNotice(res);
      if (notice) setStaleNotice(notice);
    } catch (e) {
      if (mountedRef.current) setError(errorText(e));
    } finally {
      if (mountedRef.current) setLoading(false);
    }
  };

  const toggleTarget = (refId: string, target: string) => {
    setAssignments((prev) => {
      const current = prev[refId] || [];
      const next = current.includes(target)
        ? current.filter((t) => t !== target)
        : [...current, target];
      const copy = { ...prev };
      if (next.length === 0) delete copy[refId];
      else copy[refId] = next;
      return copy;
    });
  };

  const assignAllLoaded = (target: string) => {
    if (!preview || !target) return;
    const ids = refs.map((r) => r.id);
    setAssignments((prev) => {
      const copy = { ...prev };
      for (const id of ids) copy[id] = [target];
      return copy;
    });
  };

  const apply = async () => {
    if (!preview) return;
    const currentPayload = buildPayload();
    if (
      !previewKey
      || payloadKey(currentPayload) !== previewKey
      || (preview.privacy_revision != null && privacyRevision > preview.privacy_revision)
    ) {
      invalidatePreview("The code names, split options or privacy state changed — reload the preview before splitting.");
      return;
    }
    setSubmitting(true);
    setError(null);
    setStaleNotice(null);
    try {
      const assignmentList = Object.entries(assignments).map(([refId, to]) => ({
        ref_id: refId,
        to,
      }));
      await apiV1.splitCode({
        code_id: preview.code?.id || code.code_id,
        new_codes: currentPayload.new_codes,
        mode: currentPayload.mode,
        default: currentPayload.default,
        assignments: assignmentList,
        copy_description: copyDescription,
        parent_id: mode === "independent" ? (parentId || null) : null,
        expected_fingerprint: preview.fingerprint,
        expected_privacy_revision:
          preview.privacy_revision ?? privacyRevision,
        draft_started_at: draftStartedRef.current,
      });
      onChanged();
      onClose();
    } catch (e) {
      if (!mountedRef.current) return;
      if (e instanceof ApiError && e.status === 409) {
        // A 409 means references or privacy state drifted server-side. Only a
        // genuine privacy mismatch should trigger a privacy refresh; a stale
        // reference fingerprint must not advance any privacy watermark.
        const msg = errorText(e).toLowerCase();
        if (msg.includes("privacy")) onRefresh?.();
        onClose();
      } else {
        setError(errorText(e));
      }
    } finally {
      if (mountedRef.current) setSubmitting(false);
    }
  };

  const targetsForRow = (row: SplitRefRow): Array<{ value: string; label: string }> => {
    if (!preview) return [];
    const list: Array<{ value: string; label: string }> = [];
    if (mode === "independent") list.push({ value: "original", label: "Keep on original" });
    for (const c of preview.new_codes) list.push({ value: c.ref, label: c.name });
    if (mode === "category") list.push({ value: "unassigned", label: "Unassigned" });
    return row.is_ai
      ? list.filter((x) => x.value !== "original" || mode === "independent")
      : list;
  };

  const totalRefs = preview?.refs.total ?? 0;
  const explicitCount = Object.keys(assignments).length;

  return (
    <div className="modal-backdrop" role="presentation" onMouseDown={(e) => {
      if (e.target === e.currentTarget && !submitting) onClose();
    }}>
      <div ref={dialogRef} tabIndex={-1} className="modal wide" role="dialog"
        aria-modal="true" aria-label={`Split code ${displayName}`}>
        <div className="modal-head">
          <div>
            <h2>Split “{displayName}”</h2>
            <p className="muted small">Step {step} of 3 · {displayRefCount} reference(s) · {displayPath}</p>
          </div>
          <button className="btn ghost compact" disabled={submitting} onClick={onClose} aria-label="Close split dialog">Close</button>
        </div>
        <div className="modal-body">
          {error && <div className="card error-card" role="alert"><p className="danger-text">{error}</p></div>}
          {staleNotice && <div className="card error-card" role="alert"><p className="danger-text">{staleNotice}</p></div>}

          {step === 1 && (
            <div className="modal-form">
              <fieldset>
                <legend>Split mode</legend>
                <label className="chip-row">
                  <input type="radio" name="split-mode" checked={mode === "category"}
                    onChange={() => setModeSafe("category")} />
                  <span>Create subcodes — original becomes a category</span>
                </label>
                <label className="chip-row">
                  <input type="radio" name="split-mode" checked={mode === "independent"}
                    onChange={() => setModeSafe("independent")} />
                  <span>Create independent codes — original stays a code</span>
                </label>
              </fieldset>

              <div>
                <strong>New codes</strong>
                {drafts.map((draft, idx) => (
                  <div key={idx} className="chip-row" style={{ marginTop: 6, alignItems: "flex-end" }}>
                    <label className="field grow">
                      <span>Code {idx + 1} name</span>
                      <input
                        aria-label={`New code ${idx + 1} name`}
                        placeholder={`e.g. ${displayName} ${idx + 1}`}
                        value={draft.name}
                        onChange={(e) => updateDraft(idx, { name: e.target.value })}
                      />
                    </label>
                    <label className="field">
                      <span>Colour</span>
                      <select aria-label={`New code ${idx + 1} colour`} value={draft.color}
                        onChange={(e) => updateDraft(idx, { color: e.target.value })}>
                        {COLORS.map((c) => (
                          <option key={c} value={c}>{c || "None"}</option>
                        ))}
                      </select>
                    </label>
                    <button type="button" className="btn ghost compact danger-text"
                      disabled={drafts.length <= 2}
                      onClick={() => {
                        setDrafts((prev) => prev.filter((_, i) => i !== idx));
                        invalidatePreview();
                      }}>Remove</button>
                  </div>
                ))}
                <button type="button" className="btn subtle compact" style={{ marginTop: 6 }}
                  disabled={drafts.length >= 20}
                  onClick={() => {
                    setDrafts((prev) => [...prev, { name: "", description: "", color: "" }]);
                    invalidatePreview();
                  }}>+ Add code</button>
              </div>

              <label className="field">
                <span>References not explicitly assigned</span>
                <select aria-label="Default target for unassigned references" value={defaultTarget}
                  onChange={(e) => { setDefaultTarget(e.target.value); invalidatePreview(); }}>
                  {mode === "category" ? (
                    <>
                      <option value="unassigned">Hold in an “Unassigned” subcode</option>
                      <option value="first">Assign to the first new code</option>
                    </>
                  ) : (
                    <>
                      <option value="keep">Leave on the original code</option>
                      <option value="first">Assign to the first new code</option>
                    </>
                  )}
                </select>
              </label>

              {mode === "independent" && (
                <label className="field">
                  <span>Parent for new codes (optional)</span>
                  <select aria-label="Parent for new independent codes" value={parentId}
                    onChange={(e) => { setParentId(e.target.value); invalidatePreview(); }}>
                    <option value="">Same parent as original</option>
                    {allowedParents.filter((c) => c.code_id !== code.code_id).map((c) => (
                      <option key={c.code_id} value={c.code_id}>{c.hierarchical_name || c.name}</option>
                    ))}
                  </select>
                </label>
              )}

              <label className="chip-row">
                <input type="checkbox" checked={copyDescription}
                  onChange={(e) => setCopyDescription(e.target.checked)} />
                <span>Copy the original description to new codes without their own description</span>
              </label>

              <div className="modal-actions">
                <button className="btn ghost" disabled={submitting} onClick={onClose}>Cancel</button>
                <button className="btn primary" disabled={loading || busy || drafts.some((d) => !d.name.trim())}
                  onClick={() => void loadPreview(1, false)}>
                  {loading ? "Checking…" : "Next: assign passages"}
                </button>
              </div>
            </div>
          )}

          {step === 2 && preview && (
            <div className="modal-form">
              <div className="code-bar-top">
                <div className="muted small">
                  {preview.refs.total} reference(s) · {preview.refs.ai_count} AI-linked ·{" "}
                  {explicitCount} explicitly assigned (default applies to the rest)
                </div>
              </div>
              <div className="chip-row">
                <label className="field">
                  <span>Assign all loaded references to</span>
                  <select aria-label="Bulk assign target"
                    onChange={(e) => { if (e.target.value) assignAllLoaded(e.target.value); e.target.value = ""; }}>
                    <option value="">Choose target…</option>
                    {mode === "independent" && <option value="original">Keep on original</option>}
                    {preview.new_codes.map((c) => <option key={c.ref} value={c.ref}>{c.name}</option>)}
                    {mode === "category" && <option value="unassigned">Unassigned</option>}
                  </select>
                </label>
                <button className="btn ghost compact" onClick={() => setAssignments({})}>Clear assignments</button>
              </div>
              <div role="group" aria-label="References to assign" style={{ maxHeight: 340, overflow: "auto", border: "1px solid var(--line)", borderRadius: 8, padding: 8 }}>
                {refs.length === 0 && <p className="muted small">This code has no references. Continue to review.</p>}
                {refs.map((row) => {
                  const current = assignments[row.id] || [];
                  return (
                    <div key={row.id} className="ref-item" style={{ marginBottom: 6 }}>
                      <div className="ref-item-head">
                        <span className="muted small">{row.source_name || row.source_path || row.source_id} · {row.start_x}–{row.start_x + row.length_x}</span>
                        <span className="chip-row">
                          {row.is_ai && <span className="purpose-chip">AI</span>}
                          {row.anchor_state === "review" && <span className="purpose-chip">Review</span>}
                        </span>
                      </div>
                      <p className="quote">“{row.coded_text}”</p>
                      <div className="chip-row" style={{ marginTop: 4 }}>
                        {targetsForRow(row).map((t) => (
                          <label key={t.value} className="chip-row">
                            <input type="checkbox" checked={current.includes(t.value)}
                              onChange={() => toggleTarget(row.id, t.value)} />
                            <span>{t.label}</span>
                          </label>
                        ))}
                      </div>
                    </div>
                  );
                })}
              </div>
              {refs.length < preview.refs.total && (
                <button className="btn subtle compact" disabled={loading}
                  onClick={() => void loadPreview(page + 1, true)}>
                  Load more ({refs.length} of {preview.refs.total})
                </button>
              )}
              <div className="modal-actions">
                <button className="btn ghost" disabled={submitting} onClick={() => invalidatePreview()}>
                  Back
                </button>
                <button className="btn primary" disabled={loading || busy} onClick={() => setStep(3)}>
                  Next: review
                </button>
              </div>
            </div>
          )}

          {step === 3 && preview && (
            <div className="modal-form">
              <div>
                <strong>Review</strong>
                <p className="muted small">
                  Split “{displayName}” into {preview.new_codes.length} code(s) in {mode} mode.
                  {" "}{totalRefs} reference(s) will be handled; {explicitCount} explicitly assigned,
                  the rest use the default.
                </p>
              </div>
              {preview.warnings.length > 0 && (
                <div className="card" role="status">
                  {preview.warnings.map((w) => <p key={w} className="muted small">{w}</p>)}
                </div>
              )}
              <div className="modal-actions">
                <button className="btn ghost" disabled={submitting} onClick={() => setStep(2)}>Back</button>
                <button className="btn primary" disabled={submitting || busy}
                  onClick={() => void apply()}>
                  {submitting ? "Splitting…" : `Split “${displayName}” into ${preview.new_codes.length} codes`}
                </button>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
