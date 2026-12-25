import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  apiV1,
  downloadProjectExport,
  type ReportDetail,
  type ReportRow,
  type ReportSummaryResponse,
} from "./api";
import { ConfirmDialog } from "./components/Modal";
import { useI18n, type MessageKey, type MessageVars } from "./i18n";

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

type Translate = (key: MessageKey | string, vars?: MessageVars) => string;

const BLOCKS: Array<[string, string]> = [
  ["summary", "reports.block.summary"],
  ["codebook", "reports.block.codebook"],
  ["extracts", "reports.block.extracts"],
  ["code_by_document", "reports.block.codeByDocument"],
  ["memos", "reports.block.memos"],
  ["cases", "reports.block.cases"],
  ["matrices", "reports.block.matrices"],
  ["frameworks", "reports.block.frameworks"],
  ["ai_statement", "reports.block.aiStatement"],
  ["relationships", "reports.block.relationships"],
];

const FORMATS: Array<[string, string, string]> = [
  ["markdown", "reports.format.markdown", "md"],
  ["html", "reports.format.html", "html"],
  ["json", "reports.format.json", "json"],
];

function formatLabel(format: string, t: Translate): string {
  const key = FORMATS.find(([value]) => value === format)?.[1];
  return key ? t(key) : format;
}

export default function ReportsPanel({
  busy, privacyRevision, knownPrivacyRevision, privacyEpoch, refreshKey,
  run, onChanged, onPrivacyAdopted, quarantined = false, onQuarantineChange,
}: Props) {
  const { t } = useI18n();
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
          setLoadError(t("reports.error.dataChanged"));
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
  }, [clearSensitiveLocal, setLocalQuarantined, quarantineLocal, t]);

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
        if (localQuarantined) throw new Error(t("reports.error.reloadBeforeSave"));
        if (!name.trim()) throw new Error(t("reports.error.nameRequired"));
        if (blocks.length === 0) throw new Error(t("reports.error.chooseBlock"));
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
        setLocalNotice(t("reports.notice.saved", { name: res.report.name }));
        setSelectedId(res.report.item_id);
        await loadLists();
        await onChanged();
      },
      t("reports.notice.saveOk"),
    );

  const deleteReport = (row: ReportRow) => {
    const generationAtOpen = effectivePrivacyRef.current;
    const tokenAtOpen = privacyTokenRef.current;
    setConfirmDialog({
      title: t("reports.confirm.deleteTitle", { name: row.name }),
      message: t("reports.confirm.deleteMessage", { name: row.name }),
      confirmLabel: t("reports.confirm.deleteConfirm"),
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
            setLocalNotice(t("reports.notice.deleted", { name: row.name }));
            if (selectedId === row.item_id) setSelectedId(null);
            await loadLists();
            await onChanged();
          },
          t("reports.notice.deleteOk"),
        );
      },
    });
  };

  const downloadReport = (row: ReportRow) =>
    run(
      async () => {
        if (localQuarantined) throw new Error(t("reports.error.reloadBeforeDownload"));
        const fmt = FORMATS.find(([value]) => value === row.format)?.[2]
          || (row.format === "md" ? "md" : row.format);
        await downloadProjectExport(fmt, undefined, row.item_id);
      },
      t("reports.notice.downloadOk"),
    );

  const summaryLines = useMemo(() => {
    if (!summary) return [];
    return summary.markdown.split("\n").slice(0, 120);
  }, [summary]);

  return (
    <div className="page reports-page">
      <div className="page-head">
        <div>
          <h2>{t("reports.title")}</h2>
          <p className="muted">
            {t("reports.subtitle")}
          </p>
        </div>
        <div className="page-actions">
          <button className="btn subtle" disabled={busy || localQuarantined}
            onClick={() => void loadLists()}>{t("reports.refresh")}</button>
        </div>
      </div>

      {localQuarantined && (
        <div className="warning-box" role="status">
          <strong>{t("reports.warning.cleared")}</strong>
          <div>
            <button className="btn subtle compact" disabled={busy}
              onClick={() => void loadLists()}>{t("reports.retry")}</button>
          </div>
        </div>
      )}
      {loadError && (
        <div className="warning-box" role="alert">
          <strong>{t("reports.loadError", { error: loadError })}</strong>
          <div>
            <button className="btn subtle compact" disabled={busy}
              onClick={() => void loadLists()}>{t("reports.retry")}</button>
          </div>
        </div>
      )}
      {localNotice && (
        <div className="notice" role="status">
          <span>{localNotice}</span>
          <button className="link-btn" onClick={() => setLocalNotice(null)}>{t("reports.dismiss")}</button>
        </div>
      )}

      <div className="reports-layout">
        <aside className="card reports-list" aria-label={t("reports.listAria")}>
          <div className="card-head">
            <h3>{t("reports.savedHeading")} <span className="count-pill">{localQuarantined ? "-" : reports.length}</span></h3>
          </div>
          {localQuarantined ? (
            <p className="muted small">{t("reports.hidden")}</p>
          ) : reports.length === 0 ? (
            <p className="muted small">
              {t("reports.empty")}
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
                      {formatLabel(row.format, t)} · {row.modified_at}
                    </span>
                  </button>
                  <div className="report-item-actions">
                    <button className="btn subtle compact" disabled={busy || localQuarantined}
                      aria-label={t("reports.downloadAria", { name: row.name })}
                      onClick={() => void downloadReport(row)}>{t("reports.download")}</button>
                    <button className="btn ghost compact" disabled={busy || localQuarantined}
                      aria-label={t("reports.deleteAria", { name: row.name })}
                      onClick={() => deleteReport(row)}>{t("reports.delete")}</button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </aside>

        <div className="reports-main">
          <section className="card" aria-label={t("reports.createSectionAria")}>
            <div className="card-head">
              <div>
                <h3>{t("reports.createHeading")}</h3>
                <p className="muted small">{t("reports.createHint")}</p>
              </div>
            </div>
            <div className="modal-form">
              <label className="field">
                <span>{t("reports.nameLabel")}</span>
                <input value={name} disabled={busy || localQuarantined}
                  onChange={(e) => setName(e.target.value)}
                  placeholder={t("reports.namePlaceholder")} />
              </label>
              <div className="report-form-row">
                <label className="field">
                  <span>{t("reports.formatLabel")}</span>
                  <select value={format} disabled={busy || localQuarantined}
                    onChange={(e) => setFormat(e.target.value)}>
                    {FORMATS.map(([value, labelKey]) => (
                      <option key={value} value={value}>{t(labelKey)}</option>
                    ))}
                  </select>
                </label>
                <label className="field">
                  <span>{t("reports.redactionLabel")}</span>
                  <select value={redaction} disabled={busy || localQuarantined}
                    onChange={(e) => setRedaction(e.target.value as typeof redaction)}>
                    <option value="masked">{t("reports.redaction.masked")}</option>
                    <option value="none">{t("reports.redaction.none")}</option>
                    <option value="consented">{t("reports.redaction.consented")}</option>
                  </select>
                </label>
              </div>
              <fieldset className="report-blocks">
                <legend>{t("reports.blocksLegend", { count: blocks.length })}</legend>
                <div className="report-block-grid">
                  {BLOCKS.map(([id, labelKey]) => (
                    <label key={id} className="check-row">
                      <input type="checkbox" disabled={busy || localQuarantined}
                        checked={blocks.includes(id)}
                        onChange={() => setBlocks((prev) =>
                          prev.includes(id) ? prev.filter((b) => b !== id) : [...prev, id])} />
                      <span>{t(labelKey)}</span>
                    </label>
                  ))}
                </div>
              </fieldset>
              <div className="inline-actions">
                <button className="btn primary"
                  disabled={busy || localQuarantined || !name.trim() || blocks.length === 0}
                  onClick={() => void saveReport()}>{t("reports.save")}</button>
              </div>
            </div>
          </section>

          <section className="card" aria-label={t("reports.previewAria")}>
            <div className="card-head">
              <div>
                <h3>{detail ? detail.name : t("reports.previewHeading")}</h3>
                {detail && (
                  <p className="muted small">
                    {formatLabel(detail.format, t)} · {detail.template}
                  </p>
                )}
              </div>
            </div>
            {localQuarantined ? (
              <p className="muted">{t("reports.previewHidden")}</p>
            ) : detailLoading ? (
              <p className="muted small">{t("reports.previewLoading")}</p>
            ) : detail ? (
              <>
                <pre className="report-preview" tabIndex={0} aria-label={t("reports.previewOf", { name: detail.name })}>
                  {detail.content}
                </pre>
                <p className="muted small">
                  {t("reports.previewNote")}
                </p>
              </>
            ) : (
              <p className="muted small">{t("reports.previewEmpty")}</p>
            )}
          </section>

          <section className="card" aria-label={t("reports.summaryAria")}>
            <div className="card-head">
              <div>
                <h3>{t("reports.summaryHeading")}</h3>
                <p className="muted small">{t("reports.summarySubtitle")}</p>
              </div>
            </div>
            {localQuarantined ? (
              <p className="muted small">{t("reports.summaryHidden")}</p>
            ) : loadError ? (
              <p className="muted small">{t("reports.summaryUnavailable")}</p>
            ) : summaryLines.length === 0 ? (
              <p className="muted small">{t("reports.summaryLoading")}</p>
            ) : (
              <pre className="report-summary" tabIndex={0} aria-label={t("reports.summaryHeading")}>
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
