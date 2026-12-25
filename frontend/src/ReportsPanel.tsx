import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  apiV1,
  downloadProjectExport,
  type ReportDetail,
  type ReportRow,
  type ReportSummaryResponse,
} from "./api";
import { ConfirmDialog } from "./components/Modal";

interface Props {
  busy: boolean;
  privacyRevision: number;
  knownPrivacyRevision: number;
  privacyEpoch: number;
  refreshKey: number;
  run: (fn: () => Promise<void>, ok?: string) => Promise<void>;
  onChanged: () => Promise<void>;
  onPrivacyAdopted?: (revision: number) => void;
  quarantined?: boolean;
  onQuarantineChange?: (quarantined: boolean) => void;
}

const BLOCKS: Array<[string, string]> = [
  ["summary", "Summary"],
  ["codebook", "Codebook"],
  ["extracts", "Extracts"],
  ["code_by_document", "Code × document"],
  ["memos", "Memos"],
  ["cases", "Cases"],
  ["matrices", "Matrices"],
  ["frameworks", "Frameworks"],
  ["ai_statement", "AI-use statement"],
  ["relationships", "Relationships"],
];

const FORMATS: Array<[string, string, string]> = [
  ["markdown", "Markdown", "md"],
  ["html", "HTML", "html"],
  ["json", "JSON bundle", "json"],
];

function formatLabel(format: string): string {
  return FORMATS.find(([value]) => value === format)?.[1] || format;
}

export default function ReportsPanel({
  busy, privacyRevision, knownPrivacyRevision, privacyEpoch, refreshKey,
  run, onChanged, onPrivacyAdopted, quarantined = false, onQuarantineChange,
}: Props) {
  const [summary, setSummary] = useState<ReportSummaryResponse | null>(null);
  const [confirmDialog, setConfirmDialog] = useState<{
    title: string; message: string; confirmLabel?: string;
    danger?: boolean; onConfirm: () => void;
  } | null>(null);
  const [reports, setReports] = useState<ReportRow[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<ReportDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [localNotice, setLocalNotice] = useState<string | null>(null);
  const [reloadTick, setReloadTick] = useState(0);
  const [detailTick, setDetailTick] = useState(0);
  const [internalQuarantined, setInternalQuarantined] = useState(false);
  const localQuarantined = quarantined || internalQuarantined;
  const setLocalQuarantined = useCallback((value: boolean) => {
    setInternalQuarantined(value);
    onQuarantineChange?.(value);
  }, [onQuarantineChange]);
  const localQuarantinedRef = useRef(localQuarantined);
  localQuarantinedRef.current = localQuarantined;
  const effectivePrivacyRef = useRef(Math.max(privacyRevision, knownPrivacyRevision));
  const privacyTokenRef = useRef("");
  privacyTokenRef.current = `${effectivePrivacyRef.current}:${privacyRevision}:${knownPrivacyRevision}:${privacyEpoch}`;
  const onPrivacyAdoptedRef = useRef(onPrivacyAdopted);
  onPrivacyAdoptedRef.current = onPrivacyAdopted;
  const prevPrivacyPropsRef = useRef<{ rev?: number; known?: number; epoch?: number }>({});
  const mountedRef = useRef(true);
  const listSeqRef = useRef(0);
  const detailSeqRef = useRef(0);
  const mutationSeqRef = useRef(0);

  const [name, setName] = useState("");
  const [format, setFormat] = useState("markdown");
  const [blocks, setBlocks] = useState<string[]>(BLOCKS.map(([id]) => id));
  const [redaction, setRedaction] = useState<"none" | "masked" | "consented">("masked");

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      listSeqRef.current += 1;
      detailSeqRef.current += 1;
    };
  }, []);

  const clearSensitiveLocal = useCallback(() => {
    listSeqRef.current += 1;
    detailSeqRef.current += 1;
    mutationSeqRef.current += 1;
    setConfirmDialog(null);
    setSummary(null);
    setReports([]);
    setSelectedId(null);
    setDetail(null);
    setDetailLoading(false);
    setName("");
    setLocalNotice(null);
  }, []);

  const quarantineLocal = useCallback(() => {
    setLocalQuarantined(true);
    clearSensitiveLocal();
  }, [clearSensitiveLocal, setLocalQuarantined]);

  useEffect(() => {
    if (!quarantined) return;
    clearSensitiveLocal();
  }, [quarantined, clearSensitiveLocal]);

  const loadLists = useCallback(async () => {
    const seq = ++listSeqRef.current;
    const generationAtStart = effectivePrivacyRef.current;
    const state = { rejected: false };
    const errors: string[] = [];
    setLoadError(null);
    const handleRevision = (rev: unknown, apply: () => void) => {
      if (typeof rev !== "number") {
        if (mountedRef.current && seq === listSeqRef.current
            && effectivePrivacyRef.current === generationAtStart) apply();
        return;
      }
      if (rev < effectivePrivacyRef.current) {
        state.rejected = true;
        if (mountedRef.current && seq === listSeqRef.current) {
          setLoadError("Report data changed; reload required.");
          quarantineLocal();
        }
        return;
      }
      if (rev > effectivePrivacyRef.current) {
        effectivePrivacyRef.current = rev;
        quarantineLocal();
        onPrivacyAdoptedRef.current?.(rev);
        setReloadTick((v) => v + 1);
      }
      if (mountedRef.current && seq === listSeqRef.current && !state.rejected) {
        if (rev >= effectivePrivacyRef.current) apply();
      }
    };
    const onListsFailure = (e: unknown) => {
      if (!mountedRef.current) return;
      const msg = e instanceof Error ? e.message : String(e);
      errors.push(msg);
      if (seq === listSeqRef.current) {
        setLoadError(msg);
        quarantineLocal();
      }
    };
    const summaryPromise = apiV1.reportSummary().then((res) => {
      // Inspect the privacy generation even if this mount unmounted: a newer
      // withdrawal must still advance the shared watermark.
      handleRevision(res.privacy_revision, () => setSummary(res));
    }).catch(onListsFailure);
    const reportsPromise = apiV1.reports().then((res) => {
      handleRevision(res.privacy_revision, () => {
        setReports(res.reports);
        setSelectedId((prev) =>
          prev && res.reports.some((r) => r.item_id === prev)
            ? prev : res.reports[0]?.item_id ?? null);
      });
    }).catch(onListsFailure);
    await Promise.all([summaryPromise, reportsPromise]);
    if (!mountedRef.current || seq !== listSeqRef.current) return;
    if (errors.length > 0) {
      setLoadError(errors[0]);
      quarantineLocal();
    } else if (state.rejected) {
      quarantineLocal();
    } else {
      localQuarantinedRef.current = false;
      setLocalQuarantined(false);
    }
  }, [clearSensitiveLocal, setLocalQuarantined, quarantineLocal]);

  useEffect(() => {
    void loadLists();
  }, [loadLists, refreshKey, reloadTick]);

  useEffect(() => {
    // Any project-level privacy change (revision, adopted known revision or
    // epoch quarantine) clears cached previews, name drafts and destructive
    // confirmations and blocks save/delete/export until the list reload
    // succeeds.  Comparing against previous prop values (not the mutable
    // effective ref advanced during render) keeps the first advance detectable.
    const prev = prevPrivacyPropsRef.current;
    prevPrivacyPropsRef.current = {
      rev: privacyRevision, known: knownPrivacyRevision, epoch: privacyEpoch,
    };
    const changed = (prev.rev !== undefined && prev.rev !== privacyRevision)
      || (prev.known !== undefined && prev.known !== knownPrivacyRevision)
      || (prev.epoch !== undefined && prev.epoch !== privacyEpoch);
    if (!changed) return;
    if (privacyRevision > effectivePrivacyRef.current) {
      effectivePrivacyRef.current = privacyRevision;
    }
    if (knownPrivacyRevision > effectivePrivacyRef.current) {
      effectivePrivacyRef.current = knownPrivacyRevision;
    }
    quarantineLocal();
    void loadLists();
  }, [privacyRevision, knownPrivacyRevision, privacyEpoch, quarantineLocal, loadLists]);

  const loadDetail = useCallback((id: string) => {
    const seq = ++detailSeqRef.current;
    const generationAtStart = effectivePrivacyRef.current;
    setDetailLoading(true);
    setDetail(null);
    apiV1.report(id).then((res) => {
      if (typeof res.privacy_revision === "number") {
        if (res.privacy_revision < effectivePrivacyRef.current) {
          if (mountedRef.current && seq === detailSeqRef.current) {
            setDetailTick((v) => v + 1);
          }
          return;
        }
        if (res.privacy_revision > effectivePrivacyRef.current) {
          effectivePrivacyRef.current = res.privacy_revision;
          clearSensitiveLocal();
          onPrivacyAdoptedRef.current?.(res.privacy_revision);
          if (mountedRef.current) setReloadTick((v) => v + 1);
          return;
        }
      } else if (effectivePrivacyRef.current !== generationAtStart) {
        return;
      }
      if (!mountedRef.current || seq !== detailSeqRef.current
          || effectivePrivacyRef.current !== generationAtStart) return;
      setDetail(res.report);
    }).catch(() => {
      if (!mountedRef.current || seq !== detailSeqRef.current) return;
      quarantineLocal();
    }).finally(() => {
      if (mountedRef.current && seq === detailSeqRef.current) setDetailLoading(false);
    });
  }, [clearSensitiveLocal, quarantineLocal]);

  useEffect(() => {
    if (!selectedId || localQuarantined) {
      setDetail(null);
      return;
    }
    loadDetail(selectedId);
  }, [selectedId, loadDetail, localQuarantined, detailTick]);

  const saveReport = () =>
    run(
      async () => {
        if (localQuarantined) throw new Error("Reload report data before saving.");
        if (!name.trim()) throw new Error("Report name is required.");
        if (blocks.length === 0) throw new Error("Choose at least one report block.");
        const seq = ++mutationSeqRef.current;
        const generation = effectivePrivacyRef.current;
        const res = await apiV1.saveReport({
          name: name.trim(),
          format,
          config: { blocks, redaction },
          expected_privacy_revision: generation,
        });
        if (!mountedRef.current || seq !== mutationSeqRef.current
            || generation !== effectivePrivacyRef.current
            || localQuarantinedRef.current) return;
        setName("");
        setLocalNotice(`Saved report: ${res.report.name}`);
        setSelectedId(res.report.item_id);
        await loadLists();
        await onChanged();
      },
      "Report saved.",
    );

  const deleteReport = (row: ReportRow) => {
    const generationAtOpen = effectivePrivacyRef.current;
    const tokenAtOpen = privacyTokenRef.current;
    setConfirmDialog({
      title: `Delete report “${row.name}”?`,
      message: `Delete report “${row.name}”?`,
      confirmLabel: "Delete report",
      danger: true,
      onConfirm: () => {
        setConfirmDialog(null);
        if (effectivePrivacyRef.current !== generationAtOpen
            || privacyTokenRef.current !== tokenAtOpen
            || localQuarantinedRef.current) return;
        void run(
          async () => {
            const seq = ++mutationSeqRef.current;
            const generation = effectivePrivacyRef.current;
            await apiV1.deleteItem(row.item_id);
            if (!mountedRef.current || seq !== mutationSeqRef.current
                || generation !== effectivePrivacyRef.current
                || localQuarantinedRef.current) return;
            setLocalNotice(`Deleted report: ${row.name}`);
            if (selectedId === row.item_id) setSelectedId(null);
            await loadLists();
            await onChanged();
          },
          "Report deleted.",
        );
      },
    });
  };

  const downloadReport = (row: ReportRow) =>
    run(
      async () => {
        if (localQuarantined) throw new Error("Reload report data before downloading.");
        const fmt = FORMATS.find(([value]) => value === row.format)?.[2]
          || (row.format === "md" ? "md" : row.format);
        await downloadProjectExport(fmt, undefined, row.item_id);
      },
      "Report downloaded.",
    );

  const summaryLines = useMemo(() => {
    if (!summary) return [];
    return summary.markdown.split("\n").slice(0, 120);
  }, [summary]);

  return (
    <div className="page reports-page">
      <div className="page-head">
        <div>
          <h2>Reports</h2>
          <p className="muted">
            Review project summary statistics, save configurable export reports and download them.
          </p>
        </div>
        <div className="page-actions">
          <button className="btn subtle" disabled={busy || localQuarantined}
            onClick={() => void loadLists()}>Refresh</button>
        </div>
      </div>

      {localQuarantined && (
        <div className="warning-box" role="status">
          <strong>Report data was cleared after a data change. Refresh to continue.</strong>
          <div>
            <button className="btn subtle compact" disabled={busy}
              onClick={() => void loadLists()}>Retry</button>
          </div>
        </div>
      )}
      {loadError && (
        <div className="warning-box" role="alert">
          <strong>Could not load reports: {loadError}</strong>
          <div>
            <button className="btn subtle compact" disabled={busy}
              onClick={() => void loadLists()}>Retry</button>
          </div>
        </div>
      )}
      {localNotice && (
        <div className="notice" role="status">
          <span>{localNotice}</span>
          <button className="link-btn" onClick={() => setLocalNotice(null)}>Dismiss</button>
        </div>
      )}

      <div className="reports-layout">
        <aside className="card reports-list" aria-label="Saved reports">
          <div className="card-head">
            <h3>Saved reports <span className="count-pill">{localQuarantined ? "—" : reports.length}</span></h3>
          </div>
          {localQuarantined ? (
            <p className="muted small">Saved reports are hidden until fresh data loads.</p>
          ) : reports.length === 0 ? (
            <p className="muted small">
              No saved reports yet. Configure a report on the right and save it.
            </p>
          ) : (
            <div className="saved-matrix-list">
              {reports.map((row) => (
                <div key={row.item_id}
                  className={`saved-matrix-item report-item ${selectedId === row.item_id ? "active" : ""}`}>
                  <button className="report-item-open" disabled={busy || localQuarantined}
                    aria-current={selectedId === row.item_id ? "true" : undefined}
                    onClick={() => setSelectedId(row.item_id)}>
                    <strong>{row.name}</strong>
                    <span className="muted small">
                      {formatLabel(row.format)} · {row.modified_at}
                    </span>
                  </button>
                  <div className="report-item-actions">
                    <button className="btn subtle compact" disabled={busy || localQuarantined}
                      aria-label={`Download report ${row.name}`}
                      onClick={() => void downloadReport(row)}>Download</button>
                    <button className="btn ghost compact" disabled={busy || localQuarantined}
                      aria-label={`Delete report ${row.name}`}
                      onClick={() => deleteReport(row)}>Delete</button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </aside>

        <div className="reports-main">
          <section className="card" aria-label="Save new report">
            <div className="card-head">
              <div>
                <h3>Create report</h3>
                <p className="muted small">Choose content blocks and redaction mode, then save.</p>
              </div>
            </div>
            <div className="modal-form">
              <label className="field">
                <span>Report name</span>
                <input value={name} disabled={busy || localQuarantined}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="e.g. Q4 synthesis report" />
              </label>
              <div className="report-form-row">
                <label className="field">
                  <span>Format</span>
                  <select value={format} disabled={busy || localQuarantined}
                    onChange={(e) => setFormat(e.target.value)}>
                    {FORMATS.map(([value, label]) => (
                      <option key={value} value={value}>{label}</option>
                    ))}
                  </select>
                </label>
                <label className="field">
                  <span>Redaction</span>
                  <select value={redaction} disabled={busy || localQuarantined}
                    onChange={(e) => setRedaction(e.target.value as typeof redaction)}>
                    <option value="masked">Masked (pseudonyms + PII patterns)</option>
                    <option value="none">None (internal copy)</option>
                    <option value="consented">Consented only</option>
                  </select>
                </label>
              </div>
              <fieldset className="report-blocks">
                <legend>Content blocks ({blocks.length})</legend>
                <div className="report-block-grid">
                  {BLOCKS.map(([id, label]) => (
                    <label key={id} className="check-row">
                      <input type="checkbox" disabled={busy || localQuarantined}
                        checked={blocks.includes(id)}
                        onChange={() => setBlocks((prev) =>
                          prev.includes(id) ? prev.filter((b) => b !== id) : [...prev, id])} />
                      <span>{label}</span>
                    </label>
                  ))}
                </div>
              </fieldset>
              <div className="inline-actions">
                <button className="btn primary"
                  disabled={busy || localQuarantined || !name.trim() || blocks.length === 0}
                  onClick={() => void saveReport()}>Save report</button>
              </div>
            </div>
          </section>

          <section className="card" aria-label="Report preview">
            <div className="card-head">
              <div>
                <h3>{detail ? detail.name : "Report preview"}</h3>
                {detail && (
                  <p className="muted small">
                    {formatLabel(detail.format)} · {detail.template}
                  </p>
                )}
              </div>
            </div>
            {localQuarantined ? (
              <p className="muted">Report content is hidden until fresh project data is loaded.</p>
            ) : detailLoading ? (
              <p className="muted small">Loading report preview…</p>
            ) : detail ? (
              <>
                <pre className="report-preview" tabIndex={0} aria-label={`Preview of ${detail.name}`}>
                  {detail.content}
                </pre>
                <p className="muted small">
                  Preview shows the saved snapshot. Download regenerates the report from the saved
                  configuration and current project data.
                </p>
              </>
            ) : (
              <p className="muted small">Select a saved report to preview its content.</p>
            )}
          </section>

          <section className="card" aria-label="Project summary">
            <div className="card-head">
              <div>
                <h3>Live project summary</h3>
                <p className="muted small">Current statistics and synthesis snapshot.</p>
              </div>
            </div>
            {localQuarantined ? (
              <p className="muted small">Summary is hidden until fresh data loads.</p>
            ) : loadError ? (
              <p className="muted small">Summary unavailable.</p>
            ) : summaryLines.length === 0 ? (
              <p className="muted small">Loading summary…</p>
            ) : (
              <pre className="report-summary" tabIndex={0} aria-label="Live project summary">
                {summaryLines.join("\n")}
              </pre>
            )}
          </section>
        </div>
      </div>
      {confirmDialog && (
        <ConfirmDialog
          title={confirmDialog.title}
          message={confirmDialog.message}
          confirmLabel={confirmDialog.confirmLabel}
          danger={confirmDialog.danger}
          busy={busy}
          onConfirm={confirmDialog.onConfirm}
          onCancel={() => setConfirmDialog(null)}
        />
      )}
    </div>
  );
}
