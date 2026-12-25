import { useCallback, useEffect, useRef, useState } from "react";
import {
  apiV1,
  fetchQdpxArchive,
  saveBlobDownload,
  type QdpxLossReport,
} from "./api";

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
      const res = await apiV1.qdpxLossReport();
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
          setLossError("Loss report response is missing a privacy revision; retry.");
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
  }, [clearSensitiveLocal]);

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
            throw new Error("Project privacy data changed; the export was cancelled.");
          }
          throw e;
        }
        if (!mountedRef.current || seq !== mutationSeqRef.current
            || generation !== effectivePrivacyRef.current) {
          throw new Error("Project privacy data changed; the export was cancelled.");
        }
        saveBlobDownload(archive.blob, archive.filename);
        setLocalNotice(`Exported ${archive.filename} (${archive.redaction}).`);
      },
      "QDPX export ready.",
    );

  const importQdpx = () =>
    run(
      async () => {
        if (!file) throw new Error("Choose a .qdpx file to import.");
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
            throw new Error("Project privacy data changed; the import result was ignored.");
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
        setLocalNotice("QDPX import complete.");
        await loadLoss();
        await onChanged();
      },
      "QDPX imported.",
    );

  const resultText = importResult ? JSON.stringify(importResult, null, 2) : "";

  return (
    <div className="page qdpx-page">
      <div className="page-head">
        <div>
          <h2>QDPX import &amp; export</h2>
          <p className="muted">
            Exchange projects as REFI-QDA .qdpx archives with explicit redaction
            and duplicate-handling options.
          </p>
        </div>
      </div>

      {localNotice && (
        <div className="notice" role="status">
          <span>{localNotice}</span>
          <button className="link-btn" onClick={() => setLocalNotice(null)}>Dismiss</button>
        </div>
      )}

      <div className="qdpx-grid">
        <section className="card" aria-label="Export QDPX">
          <div className="card-head">
            <div>
              <h3>Export project</h3>
              <p className="muted small">Download the project as a .qdpx archive.</p>
            </div>
          </div>
          <div className="modal-form">
            <label className="field">
              <span>Redaction</span>
              <select value={redaction} disabled={busy}
                onChange={(e) => setRedaction(e.target.value as typeof redaction)}>
                <option value="none">None (full project)</option>
                <option value="masked">Masked (pseudonyms + PII patterns)</option>
                <option value="consented">Consented sources only</option>
              </select>
            </label>
            <p className="muted small">
              Masked redaction pseudo-anonymises names and remaps coding offsets.
              Consented redaction includes only sources with active quotation/sharing
              consent (cases and variables omitted). Full unredacted exports include
              binary media assets; masked and consented exports omit them.
            </p>
            <div className="inline-actions">
              <button className="btn primary" disabled={busy}
                onClick={() => void exportQdpx()}>Download .qdpx</button>
            </div>
          </div>
        </section>

        <section className="card" aria-label="Import QDPX">
          <div className="card-head">
            <div>
              <h3>Import archive</h3>
              <p className="muted small">
                Archives are validated before import. Importing into a non-empty
                project requires merge mode.
              </p>
            </div>
          </div>
          <div className="modal-form">
            <label className="field">
              <span>QDPX file</span>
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
              <span>Merge into this project (required when it has content)</span>
            </label>
            <label className="field">
              <span>Duplicate policy (merge mode)</span>
              <select value={policy} disabled={busy || !merge}
                onChange={(e) => setPolicy(e.target.value as typeof policy)}>
                <option value="skip">Skip duplicates (idempotent)</option>
                <option value="rename">Rename duplicates</option>
                <option value="fail">Fail on duplicates</option>
              </select>
            </label>
            {importError && (
              <p className="field-error" role="alert">{importError}</p>
            )}
            <div className="inline-actions">
              <button className="btn primary" disabled={busy || !file}
                onClick={() => void importQdpx()}>Import archive</button>
            </div>
            <p className="muted small">
              Importing adds sources, codes, codings, cases, classifications and
              variables as one undoable command group.
            </p>
          </div>
        </section>
      </div>

      <div className="qdpx-grid">
        <section className="card" aria-label="Export loss report">
          <div className="card-head">
            <div>
              <h3>Export loss report</h3>
              {loss && <p className="muted small">{loss.format} · generated {loss.generated_at}</p>}
            </div>
          </div>
          {lossLoading && !loss ? (
            <p className="muted small">Loading loss report…</p>
          ) : lossError ? (
            <div className="warning-box" role="alert">
              <strong>Could not load loss report: {lossError}</strong>
              <div>
                <button className="btn subtle compact" disabled={busy}
                  onClick={() => void loadLoss()}>Retry</button>
              </div>
            </div>
          ) : !loss ? (
            <p className="muted small">No loss report available.</p>
          ) : loss.items.length === 0 ? (
            <p className="muted small">No known QDPX fidelity losses for this project.</p>
          ) : (
            <div className="explore-table-wrap">
              <table className="compare-table" aria-label="QDPX export loss report">
                <thead>
                  <tr>
                    <th scope="col">Entity</th>
                    <th scope="col">Count</th>
                    <th scope="col">Reason</th>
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
              <p className="muted small">Total omitted/extension-only items: {loss.total_count}</p>
            </div>
          )}
        </section>

        <section className="card" aria-label="Import result">
          <div className="card-head">
            <div>
              <h3>Import result</h3>
              <p className="muted small">Counts and loss information returned by the last import.</p>
            </div>
          </div>
          {importResult ? (
            <pre className="report-preview" tabIndex={0} aria-label="QDPX import result">
              {resultText}
            </pre>
          ) : (
            <p className="muted small">Import an archive to see its result summary.</p>
          )}
        </section>
      </div>
    </div>
  );
}
