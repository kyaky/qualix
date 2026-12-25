import { useEffect, useRef, useState } from "react";
import {
  ApiError,
  apiV1,
  fetchCodebookExport,
  saveBlobDownload,
  type CodebookImportPreview,
} from "./api";
import { useFocusTrap } from "./components/Modal";

interface Props {
  mode: "export" | "import";
  busy: boolean;
  privacyRevision: number;
  onClose: () => void;
  onChanged: () => void;
  onNotice?: (message: string) => void;
}

function errorText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

export default function CodebookIoDialog({
  mode, busy, privacyRevision, onClose, onChanged, onNotice,
}: Props) {
  const dialogRef = useRef<HTMLDivElement | null>(null);
  useFocusTrap(dialogRef, true);
  const mountedRef = useRef(true);
  const draftStartedRef = useRef(new Date().toISOString());
  const [format, setFormat] = useState<"csv" | "json" | "qdc" | "xlsx" | "docx">("csv");
  const [counts, setCounts] = useState<"both" | "own" | "rollup">("both");
  const [includeEmpty, setIncludeEmpty] = useState(true);
  const [redaction, setRedaction] = useState<"none" | "masked">("none");
  const [content, setContent] = useState("");
  const [filename, setFilename] = useState<string | null>(null);
  const [importFormat, setImportFormat] = useState("auto");
  const [onConflict, setOnConflict] = useState<"reuse" | "rename" | "skip" | "fail">("reuse");
  const [skipInvalid, setSkipInvalid] = useState(false);
  const [preview, setPreview] = useState<CodebookImportPreview | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    const onKey = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Escape" && !loading) onClose();
    };
    document.addEventListener("keydown", onKey);
    return () => {
      mountedRef.current = false;
      document.removeEventListener("keydown", onKey);
    };
  }, [onClose, loading]);

  const title = mode === "export" ? "Export codebook" : "Import codebook";

  const download = async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await fetchCodebookExport({
        format,
        counts,
        include_empty: includeEmpty,
        redaction,
      });
      if (!mountedRef.current) return;
      saveBlobDownload(res.blob, res.filename);
      if (res.warnings.length > 0) {
        onNotice?.(`Exported ${res.filename} (${res.warnings.join(", ")})`);
      } else {
        onNotice?.(`Exported ${res.filename}`);
      }
      onClose();
    } catch (e) {
      if (mountedRef.current) setError(errorText(e));
    } finally {
      if (mountedRef.current) setLoading(false);
    }
  };

  const pickFile = async (file: File | null) => {
    if (!file) return;
    setError(null);
    setPreview(null);
    if (file.size > 10 * 1024 * 1024) {
      setError("File exceeds the 10 MB import limit.");
      return;
    }
    try {
      const text = await file.text();
      setContent(text);
      setFilename(file.name);
      const lower = file.name.toLowerCase();
      if (lower.endsWith(".json")) setImportFormat("json");
      else if (lower.endsWith(".qdc") || lower.endsWith(".xml")) setImportFormat("qdc");
      else setImportFormat("csv");
    } catch (e) {
      setError(errorText(e));
    }
  };

  const runPreview = async () => {
    if (!content.trim()) {
      setError("Choose a file or paste codebook content first.");
      return;
    }
    setLoading(true);
    setError(null);
    try {
      const res = await apiV1.codebookImportPreview({
        content, format: importFormat, filename, on_conflict: onConflict,
        skip_invalid: skipInvalid,
      });
      if (!mountedRef.current) return;
      setPreview(res);
    } catch (e) {
      if (mountedRef.current) setError(errorText(e));
    } finally {
      if (mountedRef.current) setLoading(false);
    }
  };

  const applyImport = async () => {
    if (!preview) return;
    setLoading(true);
    setError(null);
    try {
      const res = await apiV1.codebookImport({
        content, format: importFormat, filename, on_conflict: onConflict,
        skip_invalid: skipInvalid,
        expected_fingerprint: preview.fingerprint,
        expected_privacy_revision: preview.privacy_revision ?? privacyRevision,
        draft_started_at: draftStartedRef.current,
      });
      if (!mountedRef.current) return;
      onChanged();
      onNotice?.(`Imported codebook: created ${res.created_count} code(s), reused ${res.reused}.`);
      onClose();
    } catch (e) {
      if (!mountedRef.current) return;
      if (e instanceof ApiError && e.status === 409) {
        setPreview(null);
        setError("Codebook or privacy state changed — run Preview again before importing.");
      } else {
        setError(errorText(e));
      }
    } finally {
      if (mountedRef.current) setLoading(false);
    }
  };

  return (
    <div className="modal-backdrop" role="presentation" onMouseDown={(e) => {
      if (e.target === e.currentTarget && !loading) onClose();
    }}>
      <div ref={dialogRef} tabIndex={-1} className="modal wide" role="dialog"
        aria-modal="true" aria-label={title}>
        <div className="modal-head">
          <div>
            <h2>{title}</h2>
            <p className="muted small">
              {mode === "export"
                ? "Download code definitions, hierarchy, roles, colours and counts."
                : "Import codes from CSV, JSON or REFI-QDA QDC with preview before applying."}
            </p>
          </div>
          <button className="btn ghost compact" disabled={loading} onClick={onClose}>Close</button>
        </div>
        <div className="modal-body">
          {error && <div className="card error-card" role="alert"><p className="danger-text">{error}</p></div>}

          {mode === "export" && (
            <div className="modal-form">
              <label className="field">
                <span>Format</span>
                <select aria-label="Codebook export format" value={format}
                  onChange={(e) => setFormat(e.target.value as typeof format)}>
                  <option value="csv">CSV — spreadsheet and review</option>
                  <option value="json">JSON — lossless round-trip</option>
                  <option value="qdc">QDC — REFI-QDA Codebook Exchange</option>
                  <option value="xlsx">Excel workbook</option>
                  <option value="docx">Word document</option>
                </select>
              </label>
              <label className="field">
                <span>Reference counts</span>
                <select aria-label="Codebook export counts" value={counts}
                  onChange={(e) => setCounts(e.target.value as typeof counts)}>
                  <option value="both">Own and including subcodes</option>
                  <option value="own">Own only</option>
                  <option value="rollup">Including subcodes only</option>
                </select>
              </label>
              <label className="field">
                <span>Redaction</span>
                <select aria-label="Codebook export redaction" value={redaction}
                  onChange={(e) => setRedaction(e.target.value as typeof redaction)}>
                  <option value="none">None (internal use)</option>
                  <option value="masked">Masked — hide participant and case names</option>
                </select>
              </label>
              <label className="chip-row">
                <input type="checkbox" checked={includeEmpty}
                  onChange={(e) => setIncludeEmpty(e.target.checked)} />
                <span>Include codes with no references</span>
              </label>
              <p className="muted small">
                QDC keeps names, colours, descriptions and category structure; nicknames,
                aggregate flags and folder-vs-category distinction are not represented — use JSON
                for a lossless round-trip.
              </p>
              <div className="modal-actions">
                <button className="btn ghost" disabled={loading} onClick={onClose}>Cancel</button>
                <button className="btn primary" disabled={loading || busy} onClick={() => void download()}>
                  {loading ? "Preparing…" : "Download codebook"}
                </button>
              </div>
            </div>
          )}

          {mode === "import" && (
            <div className="modal-form">
              <label className="field">
                <span>Codebook file (CSV, JSON or QDC/XML, max 10 MB)</span>
                <input type="file" accept=".csv,.tsv,.txt,.json,.qdc,.xml"
                  aria-label="Choose codebook file"
                  onChange={(e) => void pickFile(e.target.files?.[0] || null)} />
              </label>
              {filename && <p className="muted small">Selected: {filename}</p>}
              <label className="field">
                <span>or paste codebook content</span>
                <textarea rows={4} aria-label="Paste codebook content" value={content}
                  onChange={(e) => { setContent(e.target.value); setPreview(null); }} />
              </label>
              <div className="chip-row">
                <label className="field">
                  <span>Format</span>
                  <select aria-label="Codebook import format" value={importFormat}
                    onChange={(e) => { setImportFormat(e.target.value); setPreview(null); }}>
                    <option value="auto">Auto-detect</option>
                    <option value="csv">CSV / TSV</option>
                    <option value="json">JSON</option>
                    <option value="qdc">QDC XML</option>
                  </select>
                </label>
                <label className="field">
                  <span>When a code path already exists</span>
                  <select aria-label="Import conflict policy" value={onConflict}
                    onChange={(e) => { setOnConflict(e.target.value as typeof onConflict); setPreview(null); }}>
                    <option value="reuse">Reuse existing code</option>
                    <option value="rename">Create renamed copy</option>
                    <option value="skip">Skip</option>
                    <option value="fail">Stop with conflict error</option>
                  </select>
                </label>
                <label className="chip-row">
                  <input type="checkbox" checked={skipInvalid}
                    onChange={(e) => { setSkipInvalid(e.target.checked); setPreview(null); }} />
                  <span>Skip invalid rows</span>
                </label>
              </div>
              <div className="modal-actions">
                <button className="btn ghost" disabled={loading} onClick={onClose}>Cancel</button>
                <button className="btn subtle" disabled={loading || !content.trim()} onClick={() => void runPreview()}>
                  {loading ? "Checking…" : "Preview import"}
                </button>
              </div>
              {preview && (
                <div>
                  <div className="chip-row" style={{ marginBottom: 8 }}>
                    <span className="purpose-chip">create {preview.counts.create ?? 0}</span>
                    <span className="purpose-chip">reuse {preview.counts.reuse ?? 0}</span>
                    <span className="purpose-chip">rename {preview.counts.rename ?? 0}</span>
                    <span className="purpose-chip">skip {preview.counts.skip ?? 0}</span>
                    <span className="purpose-chip">errors {preview.errors_total}</span>
                  </div>
                  {preview.errors.length > 0 && (
                    <div className="card error-card" role="alert">
                      {preview.errors.map((err, idx) => (
                        <p key={idx} className="danger-text small">
                          {err.line != null ? `Line ${err.line} · ` : ""}{err.column}: {err.error}
                        </p>
                      ))}
                    </div>
                  )}
                  {preview.warnings.length > 0 && (
                    <p className="muted small">Warnings: {preview.warnings.join(", ")}</p>
                  )}
                  <div style={{ maxHeight: 220, overflow: "auto", border: "1px solid var(--line)", borderRadius: 8, padding: 8, marginTop: 8 }}>
                    {preview.rows.map((row, idx) => (
                      <div key={idx} className="chip-row" style={{ padding: "2px 0" }}>
                        <span className="purpose-chip">{row.action}</span>
                        <span>{row.path}</span>
                        <span className="muted small">{row.role}{row.messages.length ? ` · ${row.messages.join(", ")}` : ""}</span>
                      </div>
                    ))}
                  </div>
                  <div className="modal-actions">
                    <button className="btn primary"
                      disabled={loading || busy || preview.has_blockers}
                      onClick={() => void applyImport()}>
                      {loading ? "Importing…" : `Import codebook (${preview.counts.create ?? 0} new)`}
                    </button>
                  </div>
                </div>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
