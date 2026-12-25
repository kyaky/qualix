import { useEffect, useRef, useState } from "react";
import {
  ApiError,
  apiV1,
  fetchCodebookExport,
  saveBlobDownload,
  type CodebookImportPreview,
} from "./api";
import { useFocusTrap } from "./components/Modal";
import { useI18n } from "./i18n";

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
  const { t } = useI18n();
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

  const title = mode === "export"
    ? t("codebookIo.title.export")
    : t("codebookIo.title.import");
  const actionLabels: Record<string, string> = {
    create: t("codebookIo.preview.action.create"),
    reuse: t("codebookIo.preview.action.reuse"),
    rename: t("codebookIo.preview.action.rename"),
    skip: t("codebookIo.preview.action.skip"),
    error: t("codebookIo.preview.action.error"),
  };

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
        onNotice?.(t("codebookIo.notice.exportedWarnings", {
          filename: res.filename,
          warnings: res.warnings.join(", "),
        }));
      } else {
        onNotice?.(t("codebookIo.notice.exported", { filename: res.filename }));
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
      setError(t("codebookIo.error.fileTooLarge"));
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
      setError(t("codebookIo.error.chooseFileOrPaste"));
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
      onNotice?.(t("codebookIo.notice.imported", {
        created: res.created_count,
        reused: res.reused,
      }));
      onClose();
    } catch (e) {
      if (!mountedRef.current) return;
      if (e instanceof ApiError && e.status === 409) {
        setPreview(null);
        setError(t("codebookIo.error.stateChanged"));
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
                ? t("codebookIo.desc.export")
                : t("codebookIo.desc.import")}
            </p>
          </div>
          <button className="btn ghost compact" disabled={loading} onClick={onClose}>{t("codebookIo.close")}</button>
        </div>
        <div className="modal-body">
          {error && <div className="card error-card" role="alert"><p className="danger-text">{error}</p></div>}

          {mode === "export" && (
            <div className="modal-form">
              <label className="field">
                <span>{t("codebookIo.field.format")}</span>
                <select aria-label={t("codebookIo.export.formatAria")} value={format}
                  onChange={(e) => setFormat(e.target.value as typeof format)}>
                  <option value="csv">{t("codebookIo.export.format.csv")}</option>
                  <option value="json">{t("codebookIo.export.format.json")}</option>
                  <option value="qdc">{t("codebookIo.export.format.qdc")}</option>
                  <option value="xlsx">{t("codebookIo.export.format.xlsx")}</option>
                  <option value="docx">{t("codebookIo.export.format.docx")}</option>
                </select>
              </label>
              <label className="field">
                <span>{t("codebookIo.export.countsLabel")}</span>
                <select aria-label={t("codebookIo.export.countsAria")} value={counts}
                  onChange={(e) => setCounts(e.target.value as typeof counts)}>
                  <option value="both">{t("codebookIo.export.counts.both")}</option>
                  <option value="own">{t("codebookIo.export.counts.own")}</option>
                  <option value="rollup">{t("codebookIo.export.counts.rollup")}</option>
                </select>
              </label>
              <label className="field">
                <span>{t("codebookIo.export.redactionLabel")}</span>
                <select aria-label={t("codebookIo.export.redactionAria")} value={redaction}
                  onChange={(e) => setRedaction(e.target.value as typeof redaction)}>
                  <option value="none">{t("codebookIo.export.redaction.none")}</option>
                  <option value="masked">{t("codebookIo.export.redaction.masked")}</option>
                </select>
              </label>
              <label className="chip-row">
                <input type="checkbox" checked={includeEmpty}
                  onChange={(e) => setIncludeEmpty(e.target.checked)} />
                <span>{t("codebookIo.export.includeEmpty")}</span>
              </label>
              <p className="muted small">
                {t("codebookIo.export.qdcNote")}
              </p>
              <div className="modal-actions">
                <button className="btn ghost" disabled={loading} onClick={onClose}>{t("codebookIo.cancel")}</button>
                <button className="btn primary" disabled={loading || busy} onClick={() => void download()}>
                  {loading ? t("codebookIo.export.preparing") : t("codebookIo.export.download")}
                </button>
              </div>
            </div>
          )}

          {mode === "import" && (
            <div className="modal-form">
              <label className="field">
                <span>{t("codebookIo.import.fileLabel")}</span>
                <input type="file" accept=".csv,.tsv,.txt,.json,.qdc,.xml"
                  aria-label={t("codebookIo.import.fileAria")}
                  onChange={(e) => void pickFile(e.target.files?.[0] || null)} />
              </label>
              {filename && (
                <p className="muted small">
                  {t("codebookIo.import.selected", { filename })}
                </p>
              )}
              <label className="field">
                <span>{t("codebookIo.import.pasteLabel")}</span>
                <textarea rows={4} aria-label={t("codebookIo.import.pasteAria")} value={content}
                  onChange={(e) => { setContent(e.target.value); setPreview(null); }} />
              </label>
              <div className="chip-row">
                <label className="field">
                  <span>{t("codebookIo.field.format")}</span>
                  <select aria-label={t("codebookIo.import.formatAria")} value={importFormat}
                    onChange={(e) => { setImportFormat(e.target.value); setPreview(null); }}>
                    <option value="auto">{t("codebookIo.import.format.auto")}</option>
                    <option value="csv">{t("codebookIo.import.format.csv")}</option>
                    <option value="json">{t("codebookIo.import.format.json")}</option>
                    <option value="qdc">{t("codebookIo.import.format.qdc")}</option>
                  </select>
                </label>
                <label className="field">
                  <span>{t("codebookIo.import.conflictLabel")}</span>
                  <select aria-label={t("codebookIo.import.conflictAria")} value={onConflict}
                    onChange={(e) => { setOnConflict(e.target.value as typeof onConflict); setPreview(null); }}>
                    <option value="reuse">{t("codebookIo.import.conflict.reuse")}</option>
                    <option value="rename">{t("codebookIo.import.conflict.rename")}</option>
                    <option value="skip">{t("codebookIo.import.conflict.skip")}</option>
                    <option value="fail">{t("codebookIo.import.conflict.fail")}</option>
                  </select>
                </label>
                <label className="chip-row">
                  <input type="checkbox" checked={skipInvalid}
                    onChange={(e) => { setSkipInvalid(e.target.checked); setPreview(null); }} />
                  <span>{t("codebookIo.import.skipInvalid")}</span>
                </label>
              </div>
              <div className="modal-actions">
                <button className="btn ghost" disabled={loading} onClick={onClose}>{t("codebookIo.cancel")}</button>
                <button className="btn subtle" disabled={loading || !content.trim()} onClick={() => void runPreview()}>
                  {loading ? t("codebookIo.import.checking") : t("codebookIo.import.preview")}
                </button>
              </div>
              {preview && (
                <div>
                  <div className="chip-row" style={{ marginBottom: 8 }}>
                    <span className="purpose-chip">{t("codebookIo.preview.create", { count: preview.counts.create ?? 0 })}</span>
                    <span className="purpose-chip">{t("codebookIo.preview.reuse", { count: preview.counts.reuse ?? 0 })}</span>
                    <span className="purpose-chip">{t("codebookIo.preview.rename", { count: preview.counts.rename ?? 0 })}</span>
                    <span className="purpose-chip">{t("codebookIo.preview.skip", { count: preview.counts.skip ?? 0 })}</span>
                    <span className="purpose-chip">{t("codebookIo.preview.errors", { count: preview.errors_total })}</span>
                  </div>
                  {preview.errors.length > 0 && (
                    <div className="card error-card" role="alert">
                      {preview.errors.map((err, idx) => (
                        <p key={idx} className="danger-text small">
                          {err.line != null ? `${t("codebookIo.preview.line", { line: err.line })} · ` : ""}{err.column}: {err.error}
                        </p>
                      ))}
                    </div>
                  )}
                  {preview.warnings.length > 0 && (
                    <p className="muted small">
                      {t("codebookIo.preview.warnings", { warnings: preview.warnings.join(", ") })}
                    </p>
                  )}
                  <div style={{ maxHeight: 220, overflow: "auto", border: "1px solid var(--line)", borderRadius: 8, padding: 8, marginTop: 8 }}>
                    {preview.rows.map((row, idx) => (
                      <div key={idx} className="chip-row" style={{ padding: "2px 0" }}>
                        <span className="purpose-chip">{actionLabels[row.action] ?? row.action}</span>
                        <span>{row.path}</span>
                        <span className="muted small">{row.role}{row.messages.length ? ` · ${row.messages.join(", ")}` : ""}</span>
                      </div>
                    ))}
                  </div>
                  <div className="modal-actions">
                    <button className="btn primary"
                      disabled={loading || busy || preview.has_blockers}
                      onClick={() => void applyImport()}>
                      {loading
                        ? t("codebookIo.import.importing")
                        : t("codebookIo.import.apply", { count: preview.counts.create ?? 0 })}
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
