import { useCallback, useEffect, useRef, useState } from "react";
import {
  apiV1,
  fetchQdpxArchive,
  saveBlobDownload,
  type QdpxLossReport,
} from "./api";
import { useI18n } from "./i18n";

interface Props {
  busy: boolean;
  privacyRevision: number;
  knownPrivacyRevision: number;
  privacyEpoch: number;
  refreshKey: number;
  run: (fn: () => Promise<void>, ok?: string) => Promise<void>;
  onChanged: () => Promise<void>;
  onPrivacyAdopted?: (revision: number) => void;
}

export default function QdpxPanel({
  busy, privacyRevision, knownPrivacyRevision, privacyEpoch,
  refreshKey, run, onChanged, onPrivacyAdopted,
}: Props) {
  const { t } = useI18n();
  const [loss, setLoss] = useState<QdpxLossReport | null>(null);
  const [lossError, setLossError] = useState<string | null>(null);
  const [lossLoading, setLossLoading] = useState(false);
  const [redaction, setRedaction] = useState<"none" | "masked" | "consented">("masked");
  const [file, setFile] = useState<File | null>(null);
  const [merge, setMerge] = useState(false);
  const [policy, setPolicy] = useState<"skip" | "rename" | "fail">("skip");
  const [importResult, setImportResult] = useState<Record<string, unknown> | null>(null);
  const [importError, setImportError] = useState<string | null>(null);
  const [localNotice, setLocalNotice] = useState<string | null>(null);
  const [reloadTick, setReloadTick] = useState(0);
  const effectivePrivacyRef = useRef(Math.max(privacyRevision, knownPrivacyRevision));
  const onPrivacyAdoptedRef = useRef(onPrivacyAdopted);
  onPrivacyAdoptedRef.current = onPrivacyAdopted;
  const prevKnownRef = useRef(knownPrivacyRevision);
  const prevEpochRef = useRef(privacyEpoch);
  const mountedRef = useRef(true);
  const lossSeqRef = useRef(0);
  const mutationSeqRef = useRef(0);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const clearInputs = useCallback(() => {
    setFile(null);
    if (fileInputRef.current) fileInputRef.current.value = "";
  }, []);

  const clearSensitiveLocal = useCallback(() => {
    mutationSeqRef.current += 1;
    setImportResult(null);
    setImportError(null);
    setLocalNotice(null);
    clearInputs();
  }, [clearInputs]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      lossSeqRef.current += 1;
      mutationSeqRef.current += 1;
    };
  }, []);

  const loadLoss = useCallback(async () => {
    const seq = ++lossSeqRef.current;
    const privacyAtStart = effectivePrivacyRef.current;
    setLossLoading(true);
    setLossError(null);
    try {
      const res = await apiV1.qdpxLossReport(redaction);
      const rev = res.privacy_revision;
      const current = mountedRef.current && seq === lossSeqRef.current;
      if (typeof rev === "number") {
        if (rev < effectivePrivacyRef.current) return;
        if (rev > effectivePrivacyRef.current) {
          effectivePrivacyRef.current = rev;
          clearSensitiveLocal();
          onPrivacyAdoptedRef.current?.(rev);
          if (mountedRef.current) {
            setLoss(null);
            if (current) setLoss(res);
            else setReloadTick((v) => v + 1);
          }
          return;
        }
      } else {
        // Fail closed when a response lacks a privacy revision.
        if (mountedRef.current && seq === lossSeqRef.current) {
          setLoss(null);
          setLossError(t("qdpx.error.lossPrivacyMissing"));
        }
        return;
      }
      if (!current || effectivePrivacyRef.current !== privacyAtStart) return;
      setLoss(res);
    } catch (e) {
      if (mountedRef.current && seq === lossSeqRef.current) {
        setLoss(null);
        setLossError(e instanceof Error ? e.message : String(e));
      }
    } finally {
      if (mountedRef.current && seq === lossSeqRef.current) setLossLoading(false);
    }
  }, [clearSensitiveLocal, redaction, t]);

  useEffect(() => {
    void loadLoss();
  }, [loadLoss, refreshKey, reloadTick]);

  useEffect(() => {
    const epochChanged = prevEpochRef.current !== privacyEpoch;
    const knownChanged = prevKnownRef.current !== knownPrivacyRevision;
    prevEpochRef.current = privacyEpoch;
    prevKnownRef.current = knownPrivacyRevision;
    if (epochChanged || (knownChanged
        && knownPrivacyRevision > effectivePrivacyRef.current)) {
      if (knownPrivacyRevision > effectivePrivacyRef.current) {
        effectivePrivacyRef.current = knownPrivacyRevision;
      }
      lossSeqRef.current += 1;
      clearSensitiveLocal();
      setLoss(null);
      void loadLoss();
    }
  }, [privacyRevision, knownPrivacyRevision, privacyEpoch,
      clearSensitiveLocal, loadLoss]);

  const exportQdpx = () =>
    run(
      async () => {
        const seq = ++mutationSeqRef.current;
        const generation = effectivePrivacyRef.current;
        let archive;
        try {
          archive = await fetchQdpxArchive(redaction);
        } catch (e) {
          const current = mountedRef.current && seq === mutationSeqRef.current
            && generation === effectivePrivacyRef.current;
          if (!current) {
            throw new Error(t("qdpx.error.exportCancelled"));
          }
          throw e;
        }
        if (!mountedRef.current || seq !== mutationSeqRef.current
            || generation !== effectivePrivacyRef.current) {
          throw new Error(t("qdpx.error.exportCancelled"));
        }
        saveBlobDownload(archive.blob, archive.filename);
        setLocalNotice(t("qdpx.notice.exported", {
          filename: archive.filename, redaction: archive.redaction,
        }));
      },
      t("qdpx.notice.exportOk"),
    );

  const importQdpx = () =>
    run(
      async () => {
        if (!file) throw new Error(t("qdpx.error.chooseFile"));
        const seq = ++mutationSeqRef.current;
        const generation = effectivePrivacyRef.current;
        setImportError(null);
        setImportResult(null);
        setLocalNotice(null);
        const form = new FormData();
        form.append("file", file, file.name);
        form.append("merge", merge ? "true" : "false");
        form.append("duplicate_policy", policy);
        let res: Record<string, unknown>;
        try {
          res = await apiV1.qdpxImport(form);
        } catch (e) {
          const current = mountedRef.current && seq === mutationSeqRef.current
            && generation === effectivePrivacyRef.current;
          if (!current) {
            throw new Error(t("qdpx.error.importIgnored"));
          }
          setImportError(e instanceof Error ? e.message : String(e));
          throw e;
        }
        if (!mountedRef.current || seq !== mutationSeqRef.current
            || generation !== effectivePrivacyRef.current) {
          // The backend import succeeded; refresh parent state without
          // restoring local sensitive output from an obsolete generation.
          await onChanged();
          return;
        }
        setImportResult(res);
        clearInputs();
        setLocalNotice(t("qdpx.notice.importComplete"));
        await loadLoss();
        await onChanged();
      },
      t("qdpx.notice.importOk"),
    );

  const resultText = importResult ? JSON.stringify(importResult, null, 2) : "";

  return (
    <div className="page qdpx-page">
      <div className="page-head">
        <div>
          <h2>{t("qdpx.title")}</h2>
          <p className="muted">
            {t("qdpx.subtitle")}
          </p>
        </div>
      </div>

      {localNotice && (
        <div className="notice" role="status">
          <span>{localNotice}</span>
          <button className="link-btn" onClick={() => setLocalNotice(null)}>{t("qdpx.dismiss")}</button>
        </div>
      )}

      <div className="qdpx-grid">
        <section className="card" aria-label={t("qdpx.exportAria")}>
          <div className="card-head">
            <div>
              <h3>{t("qdpx.exportHeading")}</h3>
              <p className="muted small">{t("qdpx.exportHint")}</p>
            </div>
          </div>
          <div className="modal-form">
            <label className="field">
              <span>{t("qdpx.redactionLabel")}</span>
              <select value={redaction} disabled={busy}
                onChange={(e) => setRedaction(e.target.value as typeof redaction)}>
                <option value="none">{t("qdpx.redaction.none")}</option>
                <option value="masked">{t("qdpx.redaction.masked")}</option>
                <option value="consented">{t("qdpx.redaction.consented")}</option>
              </select>
            </label>
            <p className="muted small">
              {t("qdpx.redactionHelp")}
            </p>
            <div className="inline-actions">
              <button className="btn primary" disabled={busy}
                onClick={() => void exportQdpx()}>{t("qdpx.download")}</button>
            </div>
          </div>
        </section>

        <section className="card" aria-label={t("qdpx.importAria")}>
          <div className="card-head">
            <div>
              <h3>{t("qdpx.importHeading")}</h3>
              <p className="muted small">
                {t("qdpx.importHint")}
              </p>
            </div>
          </div>
          <div className="modal-form">
            <label className="field">
              <span>{t("qdpx.fileLabel")}</span>
              <input ref={fileInputRef} type="file" accept=".qdpx,application/zip"
                disabled={busy}
                onChange={(e) => {
                  setFile(e.target.files?.[0] ?? null);
                  setImportError(null);
                  setImportResult(null);
                  setLocalNotice(null);
                }} />
            </label>
            <label className="check-row">
              <input type="checkbox" checked={merge} disabled={busy}
                onChange={(e) => setMerge(e.target.checked)} />
              <span>{t("qdpx.mergeLabel")}</span>
            </label>
            <label className="field">
              <span>{t("qdpx.policyLabel")}</span>
              <select value={policy} disabled={busy || !merge}
                onChange={(e) => setPolicy(e.target.value as typeof policy)}>
                <option value="skip">{t("qdpx.policy.skip")}</option>
                <option value="rename">{t("qdpx.policy.rename")}</option>
                <option value="fail">{t("qdpx.policy.fail")}</option>
              </select>
            </label>
            {importError && (
              <p className="field-error" role="alert">{importError}</p>
            )}
            <div className="inline-actions">
              <button className="btn primary" disabled={busy || !file}
                onClick={() => void importQdpx()}>{t("qdpx.importAction")}</button>
            </div>
            <p className="muted small">
              {t("qdpx.importNote")}
            </p>
          </div>
        </section>
      </div>

      <div className="qdpx-grid">
        <section className="card" aria-label={t("qdpx.lossAria")}>
          <div className="card-head">
            <div>
              <h3>{t("qdpx.lossHeading")}</h3>
              {loss && (
                <p className="muted small">
                  {t("qdpx.lossMeta", { format: loss.format, generatedAt: loss.generated_at })}
                </p>
              )}
            </div>
          </div>
          {lossLoading && !loss ? (
            <p className="muted small">{t("qdpx.lossLoading")}</p>
          ) : lossError ? (
            <div className="warning-box" role="alert">
              <strong>{t("qdpx.lossError", { error: lossError })}</strong>
              <div>
                <button className="btn subtle compact" disabled={busy}
                  onClick={() => void loadLoss()}>{t("qdpx.retry")}</button>
              </div>
            </div>
          ) : !loss ? (
            <p className="muted small">{t("qdpx.lossEmpty")}</p>
          ) : loss.items.length === 0 ? (
            <p className="muted small">{t("qdpx.lossNone")}</p>
          ) : (
            <div className="explore-table-wrap">
              <table className="compare-table" aria-label={t("qdpx.lossTableAria")}>
                <thead>
                  <tr>
                    <th scope="col">{t("qdpx.col.entity")}</th>
                    <th scope="col">{t("qdpx.col.count")}</th>
                    <th scope="col">{t("qdpx.col.reason")}</th>
                  </tr>
                </thead>
                <tbody>
                  {loss.items.map((item) => (
                    <tr key={item.entity}>
                      <th scope="row">{item.entity}</th>
                      <td>{item.count}</td>
                      <td>{item.reason}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <p className="muted small">{t("qdpx.lossTotal", { count: loss.total_count })}</p>
            </div>
          )}
        </section>

        <section className="card" aria-label={t("qdpx.resultAria")}>
          <div className="card-head">
            <div>
              <h3>{t("qdpx.resultHeading")}</h3>
              <p className="muted small">{t("qdpx.resultHint")}</p>
            </div>
          </div>
          {importResult ? (
            <pre className="report-preview" tabIndex={0} aria-label={t("qdpx.resultPreviewAria")}>
              {resultText}
            </pre>
          ) : (
            <p className="muted small">{t("qdpx.resultEmpty")}</p>
          )}
        </section>
      </div>
    </div>
  );
}
