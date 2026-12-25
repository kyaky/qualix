import { useRef, useState } from "react";
import { apiV1, type SourceRow } from "./api";
import { Modal } from "./components/Modal";
import { useI18n } from "./i18n";

const MEDIA_FORMATS = new Set(["pdf", "picture", "audio", "video"]);

interface Props {
  source: SourceRow;
  privacyRevision: number;
  busy: boolean;
  onAttached: () => Promise<void> | void;
}

function formatBytes(bytes: number | null | undefined): string {
  if (bytes == null) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function acceptFor(format: string): string {
  if (format === "pdf") return ".pdf,application/pdf";
  if (format === "picture") return "image/*";
  if (format === "audio") return "audio/*";
  if (format === "video") return "video/*";
  return "";
}

export default function SourceMediaPanel({
  source, privacyRevision, busy, onAttached,
}: Props) {
  const { t } = useI18n();
  const inputRef = useRef<HTMLInputElement | null>(null);
  const [pendingFile, setPendingFile] = useState<File | null>(null);
  const [attaching, setAttaching] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const format = source.format || "";
  if (!MEDIA_FORMATS.has(format)) return null;
  const original = source.original;
  const available = Boolean(original?.available);
  const url = available
    ? apiV1.sourceContentUrl(source.item_id, privacyRevision)
    : null;
  const container = original?.container || format;
  const mime = original?.mime_type || "";

  const attach = async () => {
    if (!pendingFile) return;
    setAttaching(true);
    setError(null);
    try {
      await apiV1.attachSourceOriginal(
        source.item_id, pendingFile, privacyRevision);
      setPendingFile(null);
      await onAttached();
    } catch (e) {
      setError(e instanceof Error ? e.message : t("source.original.attachFailed"));
    } finally {
      setAttaching(false);
    }
  };

  return (
    <section className="source-media card" aria-label={t("source.original.title")}>
      <div className="source-media-head">
        <div>
          <strong>{t("source.original.title")}</strong>
          <span className="muted small">
            {" "}· {container}
            {mime ? ` · ${mime}` : ""}
            {available && original?.byte_length != null
              ? ` · ${formatBytes(original.byte_length)}`
              : ""}
          </span>
        </div>
        <div className="source-media-actions">
          {available && url && (
            <a className="btn ghost compact" href={url} download={original?.filename || source.name}>
              {t("source.original.download")}
            </a>
          )}
          {!available && (
            <>
              <button
                type="button"
                className="btn primary compact"
                disabled={busy || attaching}
                onClick={() => inputRef.current?.click()}
              >
                {t("source.original.attach")}
              </button>
              <input
                ref={inputRef}
                type="file"
                hidden
                accept={acceptFor(format)}
                onChange={(e) => {
                  const file = e.target.files?.[0] || null;
                  e.target.value = "";
                  if (file) {
                    setError(null);
                    setPendingFile(file);
                  }
                }}
              />
            </>
          )}
        </div>
      </div>
      {available && url ? (
        <div className="source-media-preview">
          {format === "picture" && (
            <img className="source-media-image" src={url} alt={source.name} />
          )}
          {format === "pdf" && (
            <iframe className="source-media-frame" src={url} title={source.name} />
          )}
          {format === "audio" && (
            <audio className="source-media-audio" controls preload="metadata" src={url} />
          )}
          {format === "video" && (
            <video className="source-media-video" controls preload="metadata" src={url} />
          )}
          <p className="muted small">{t("source.original.privacyNote")}</p>
        </div>
      ) : (
        <p className="muted small">{t("source.original.missing")}</p>
      )}
      {error && (
        <p className="notice error" role="alert">{error}</p>
      )}
      {pendingFile && (
        <Modal
          title={t("source.original.confirmTitle")}
          onClose={() => { if (!attaching) setPendingFile(null); }}
        >
          <div className="modal-form">
            <p>{t("source.original.confirmBody", {
              name: pendingFile.name,
              size: formatBytes(pendingFile.size),
              format: container,
            })}</p>
            <p className="muted small">{t("source.original.confirmHint")}</p>
            {error && <p className="notice error" role="alert">{error}</p>}
            <div className="modal-actions">
              <button
                type="button"
                className="btn ghost"
                disabled={attaching}
                onClick={() => setPendingFile(null)}
              >
                {t("addSource.cancel")}
              </button>
              <button
                type="button"
                className="btn primary"
                disabled={attaching || busy}
                onClick={() => void attach()}
              >
                {attaching ? t("source.original.attaching") : t("source.original.confirmAction")}
              </button>
            </div>
          </div>
        </Modal>
      )}
    </section>
  );
}
