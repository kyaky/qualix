import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { apiV1, type DatasetGrid, type DatasetGridCell, type DatasetGridColumn } from "./api";
import { useI18n, type MessageKey, type MessageVars } from "./i18n";

export interface DatasetGridViewState {
  offset: number;
  columnOffset: number;
  scrollLeft: number;
  focusRow: number | null;
  focusOrdinal: number | null;
  privacyRevision: number;
}

interface Props {
  sourceId: string;
  privacyRevision: number;
  refreshKey: number;
  initialView?: DatasetGridViewState | null;
  onViewStateChange?: (state: DatasetGridViewState) => void;
  onOpenResponse: (sourceId: string, regionId: string, lengthX: number) => void;
  onOpenInCoding: (sourceId: string, start: number, end: number) => void;
  onOpenCase?: (caseId: string) => void;
  onPrivacyAdopted?: (revision: number) => void;
}

const PAGE = 50;
const COLUMN_PAGE = 12;

type Translate = (key: MessageKey | string, vars?: MessageVars) => string;

function stateLabel(cell: DatasetGridCell, t: Translate): string {
  if (cell.state === "empty") return t("dataset.state.empty");
  if (cell.state === "null") return t("dataset.state.null");
  if (cell.state === "restricted") return t("dataset.state.restricted");
  if (cell.state === "unavailable") return t("dataset.state.unavailable");
  return cell.display_value + (cell.truncated ? "…" : "");
}

function roleLabel(col: DatasetGridColumn, t: Translate): string {
  if (col.is_identifier) return t("dataset.role.identifier");
  if (col.role === "codable") return t("dataset.role.codable");
  if (col.role === "classifying") return t("dataset.role.classifying");
  return col.role;
}

export default function DatasetPanel({
  sourceId, privacyRevision, refreshKey, initialView = null,
  onViewStateChange, onOpenResponse, onOpenInCoding, onOpenCase,
  onPrivacyAdopted,
}: Props) {
  const { t } = useI18n();
  const [data, setData] = useState<DatasetGrid | null>(null);
  const [offset, setOffset] = useState(initialView?.offset ?? 0);
  const [columnOffset, setColumnOffset] = useState(initialView?.columnOffset ?? 0);
  const [focus, setFocus] = useState<{ row: number; ordinal: number } | null>(
    initialView && initialView.focusRow !== null && initialView.focusOrdinal !== null
      ? { row: initialView.focusRow, ordinal: initialView.focusOrdinal }
      : null,
  );
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [reloadTick, setReloadTick] = useState(0);
  const seqRef = useRef(0);
  const revRef = useRef(privacyRevision);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const scrollLeftRef = useRef(initialView?.scrollLeft ?? 0);
  const restoreScrollRef = useRef(initialView?.scrollLeft ?? 0);
  const onPrivacyAdoptedRef = useRef(onPrivacyAdopted);
  onPrivacyAdoptedRef.current = onPrivacyAdopted;
  const onViewStateChangeRef = useRef(onViewStateChange);
  onViewStateChangeRef.current = onViewStateChange;

  const notifyView = useCallback((next: {
    offset?: number; columnOffset?: number; scrollLeft?: number;
    focusRow?: number | null; focusOrdinal?: number | null;
  }) => {
    onViewStateChangeRef.current?.({
      offset: next.offset ?? offset,
      columnOffset: next.columnOffset ?? columnOffset,
      scrollLeft: next.scrollLeft ?? scrollLeftRef.current,
      focusRow: next.focusRow !== undefined ? next.focusRow : (focus?.row ?? null),
      focusOrdinal: next.focusOrdinal !== undefined
        ? next.focusOrdinal : (focus?.ordinal ?? null),
      privacyRevision,
    });
  }, [offset, columnOffset, focus, privacyRevision]);

  useEffect(() => {
    if (revRef.current !== privacyRevision) {
      revRef.current = privacyRevision;
      seqRef.current += 1;
      setData(null);
      setOffset(0);
      setColumnOffset(0);
      setFocus(null);
      setError(null);
      scrollLeftRef.current = 0;
      restoreScrollRef.current = 0;
    }
  }, [privacyRevision]);

  useEffect(() => {
    setOffset(initialView?.offset ?? 0);
    setColumnOffset(initialView?.columnOffset ?? 0);
    setFocus(initialView && initialView.focusRow !== null && initialView.focusOrdinal !== null
      ? { row: initialView.focusRow, ordinal: initialView.focusOrdinal } : null);
    setData(null);
    scrollLeftRef.current = initialView?.scrollLeft ?? 0;
    restoreScrollRef.current = initialView?.scrollLeft ?? 0;
    // Initial view is read once per source.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sourceId]);

  useEffect(() => {
    let alive = true;
    const mySeq = ++seqRef.current;
    setLoading(true);
    setError(null);
    apiV1.datasetGrid(sourceId, PAGE, offset, columnOffset, COLUMN_PAGE)
      .then((res) => {
        if (!alive || mySeq !== seqRef.current) return;
        if (typeof res.privacy_revision !== "number") {
          setData(null);
          setError(t("dataset.privacyUnknown"));
          return;
        }
        if (res.privacy_revision !== privacyRevision) {
          setData(null);
          if (res.privacy_revision > privacyRevision) {
            onPrivacyAdoptedRef.current?.(res.privacy_revision);
          } else {
            setError(t("dataset.privacyChanged"));
          }
          return;
        }
        setData(res);
      })
      .catch((e) => {
        if (alive && mySeq === seqRef.current) {
          setData(null);
          setError(e instanceof Error ? e.message : t("dataset.loadError"));
        }
      })
      .finally(() => {
        if (alive && mySeq === seqRef.current) setLoading(false);
      });
    return () => { alive = false; };
  }, [sourceId, offset, columnOffset, privacyRevision, refreshKey, reloadTick]);

  const retry = useCallback(() => setReloadTick((v) => v + 1), []);
  const colByOrdinal = useMemo(
    () => new Map((data?.columns || []).map((c) => [c.ordinal, c])),
    [data],
  );

  // Restore horizontal position and focused cell after the page renders.
  useEffect(() => {
    if (!data || !scrollRef.current) return;
    scrollRef.current.scrollLeft = restoreScrollRef.current;
    scrollLeftRef.current = restoreScrollRef.current;
    if (focus) {
      const cell = scrollRef.current.querySelector(
        `tr[data-row-index="${focus.row}"] td[data-ordinal="${focus.ordinal}"]`);
      if (cell instanceof HTMLElement) cell.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }, [data, focus]);

  if (error) {
    return (
      <div className="dataset-panel card">
        <p className="notice error" role="alert">{error}</p>
        <button className="btn ghost compact" onClick={retry}>{t("dataset.retry")}</button>
      </div>
    );
  }
  if (!data && loading) {
    return <div className="dataset-panel card"><p className="muted small">{t("dataset.loading")}</p></div>;
  }
  if (!data) return null;
  if (!data.supported) {
    return (
      <div className="dataset-panel card">
        <p className="muted small">
          {t("dataset.unsupported", { layout: data.layout })}
        </p>
      </div>
    );
  }
  const startRow = data.total_rows === 0 ? 0 : data.offset + 1;
  const endRow = data.offset + data.rows.length;
  const colStart = data.total_columns === 0 ? 0 : data.column_offset + 1;
  const colEnd = data.column_offset + data.columns.length;
  const hasPrevCols = data.column_offset > 0;
  const hasNextCols = data.has_more_columns;
  return (
    <div className="dataset-panel">
      <div className="dataset-toolbar">
        <div>
          <strong>{t("dataset.title")}</strong>
          <span className="muted small">
            {" "}· {t("dataset.rowsColumns", {
              start: startRow, end: endRow, total: data.total_rows,
              cstart: colStart, cend: colEnd, ctotal: data.total_columns,
            })}
          </span>
        </div>
        <div className="dataset-pager">
          <button className="btn ghost compact" disabled={loading || data.offset <= 0}
            onClick={() => {
              const next = Math.max(0, data.offset - PAGE);
              setOffset(next); setFocus(null);
              notifyView({ offset: next, focusRow: null, focusOrdinal: null });
            }}>{t("dataset.prevRows")}</button>
          <button className="btn ghost compact" disabled={loading || !data.has_more}
            onClick={() => {
              const next = data.offset + PAGE;
              setOffset(next); setFocus(null);
              notifyView({ offset: next, focusRow: null, focusOrdinal: null });
            }}>{t("dataset.nextRows")}</button>
          <button className="btn ghost compact" disabled={loading || !hasPrevCols}
            onClick={() => {
              const next = Math.max(0, data.column_offset - COLUMN_PAGE);
              setColumnOffset(next); setFocus(null); restoreScrollRef.current = 0;
              notifyView({
                columnOffset: next, scrollLeft: 0,
                focusRow: null, focusOrdinal: null,
              });
            }}>{t("dataset.prevCols")}</button>
          <button className="btn ghost compact" disabled={loading || !hasNextCols}
            onClick={() => {
              const next = data.column_offset + COLUMN_PAGE;
              setColumnOffset(next); setFocus(null); restoreScrollRef.current = 0;
              notifyView({
                columnOffset: next, scrollLeft: 0,
                focusRow: null, focusOrdinal: null,
              });
            }}>{t("dataset.nextCols")}</button>
        </div>
      </div>
      {data.rows.length === 0 ? (
        <p className="muted small pad">{t("dataset.empty")}</p>
      ) : (
        <div className="dataset-grid-scroll" tabIndex={0} aria-label={t("dataset.title")}
          ref={scrollRef}
          onScroll={(e) => {
            const left = e.currentTarget.scrollLeft;
            scrollLeftRef.current = left;
            notifyView({ scrollLeft: left });
          }}>
          <table className="dataset-grid-table">
            <thead>
              <tr>
                <th scope="col" className="dataset-row-heading">{t("dataset.row")}</th>
                {data.columns.map((c) => (
                  <th key={c.ordinal} scope="col" title={c.question_text || c.display_name}>
                    <span className="dataset-col-name">{c.display_name}</span>
                    <span className={`dataset-badge role-${roleLabel(c, t)}`}>{roleLabel(c, t)}</span>
                    {c.whole_column_refs > 0 && (
                      <span className="dataset-badge whole-col" title={t("dataset.wholeColumnTitle")}>
                        {t("dataset.wholeColumn", { count: c.whole_column_refs })}
                      </span>
                    )}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {data.rows.map((row) => (
                <tr key={row.row_index} data-row-index={row.row_index}>
                  <th scope="row" className="dataset-row-heading">
                    <span>{row.label}</span>
                    {row.row_mode !== "consented" && row.row_mode !== "not_recorded" && (
                      <span className="dataset-badge row-mode">{row.row_mode}</span>
                    )}
                    {row.case_id && row.navigation_allowed && onOpenCase && (
                      <button className="dataset-link" title={t("dataset.caseTitle", { id: row.case_id })}
                        onClick={() => onOpenCase(row.case_id as string)}>{t("dataset.case")}</button>
                    )}
                  </th>
                  {row.cells.map((cell) => {
                    const col = colByOrdinal.get(cell.ordinal);
                    const canOpen = cell.state === "value" && cell.navigation_allowed
                      && Boolean(cell.region_id) && Boolean(row.source_id);
                    const isCodable = col?.role === "codable";
                    const canCode = canOpen && isCodable;
                    const isFocused = focus?.row === row.row_index
                      && focus?.ordinal === cell.ordinal;
                    return (
                      <td key={cell.ordinal} data-ordinal={cell.ordinal}
                        className={`dataset-cell state-${cell.state}${canOpen ? " openable" : ""}${isFocused ? " return-focus" : ""}`}>
                        {cell.state === "value" ? (
                          <>
                            {canOpen ? (
                              <button className="dataset-cell-value"
                                title={t("dataset.openResponse")}
                                onClick={() => {
                                  setFocus({ row: row.row_index, ordinal: cell.ordinal });
                                  notifyView({
                                    focusRow: row.row_index, focusOrdinal: cell.ordinal,
                                    scrollLeft: scrollLeftRef.current,
                                  });
                                  onOpenResponse(
                                    row.source_id as string,
                                    cell.region_id as string,
                                    cell.length_x || 0,
                                  );
                                }}>
                                {stateLabel(cell, t)}
                              </button>
                            ) : (
                              <span className="dataset-cell-value static">{stateLabel(cell, t)}</span>
                            )}
                            {(isCodable || (cell.code_refs ?? 0) > 0 || (cell.case_refs ?? 0) > 0) && (
                              <span className="dataset-refs">
                                {(cell.code_refs ?? 0) > 0 && (
                                  <span className="dataset-badge code-refs" title={t("dataset.codeRefsTitle")}>
                                    {t("dataset.codeRefs", { count: cell.code_refs ?? 0 })}
                                  </span>
                                )}
                                {(cell.case_refs ?? 0) > 0 && (
                                  <span className="dataset-badge case-refs" title={t("dataset.caseRefsTitle")}>
                                    {t("dataset.caseRefs", { count: cell.case_refs ?? 0 })}
                                  </span>
                                )}
                                {canCode && (
                                  <button className="dataset-link"
                                    title={t("dataset.openCoding")}
                                    onClick={() => {
                                      setFocus({ row: row.row_index, ordinal: cell.ordinal });
                                      notifyView({
                                        focusRow: row.row_index, focusOrdinal: cell.ordinal,
                                        scrollLeft: scrollLeftRef.current,
                                      });
                                      onOpenInCoding(
                                        row.source_id as string,
                                        cell.start_x ?? 0,
                                        (cell.start_x ?? 0) + (cell.length_x ?? 0),
                                      );
                                    }}>{t("dataset.openCodingShort")}</button>
                                )}
                              </span>
                            )}
                          </>
                        ) : (
                          <span className="dataset-state-label">{stateLabel(cell, t)}</span>
                        )}
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
