import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { apiV1, type DatasetGrid, type DatasetGridCell, type DatasetGridColumn } from "./api";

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

function stateLabel(cell: DatasetGridCell): string {
  if (cell.state === "empty") return "empty";
  if (cell.state === "null") return "null";
  if (cell.state === "restricted") return "Restricted";
  if (cell.state === "unavailable") return "Unavailable";
  return cell.display_value + (cell.truncated ? "…" : "");
}

function roleLabel(col: DatasetGridColumn): string {
  if (col.is_identifier) return "identifier";
  if (col.role === "codable") return "codable";
  if (col.role === "classifying") return "classifying";
  return col.role;
}

export default function DatasetPanel({
  sourceId, privacyRevision, refreshKey, initialView = null,
  onViewStateChange, onOpenResponse, onOpenInCoding, onOpenCase,
  onPrivacyAdopted,
}: Props) {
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
          setError("Could not confirm the privacy state for this dataset.");
          return;
        }
        if (res.privacy_revision !== privacyRevision) {
          setData(null);
          if (res.privacy_revision > privacyRevision) {
            onPrivacyAdoptedRef.current?.(res.privacy_revision);
          } else {
            setError("Privacy state changed; reload before viewing dataset rows.");
          }
          return;
        }
        setData(res);
      })
      .catch((e) => {
        if (alive && mySeq === seqRef.current) {
          setData(null);
          setError(e instanceof Error ? e.message : "Could not load dataset");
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
        <button className="btn ghost compact" onClick={retry}>Retry</button>
      </div>
    );
  }
  if (!data && loading) {
    return <div className="dataset-panel card"><p className="muted small">Loading dataset…</p></div>;
  }
  if (!data) return null;
  if (!data.supported) {
    return (
      <div className="dataset-panel card">
        <p className="muted small">
          The <strong>{data.layout}</strong> dataset layout is not yet supported in the dataset grid.
          Open the generated response or question sources in the reader instead.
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
          <strong>Dataset grid</strong>
          <span className="muted small">
            {" "}· rows {startRow}-{endRow} of {data.total_rows} · columns {colStart}-{colEnd} of {data.total_columns}
          </span>
        </div>
        <div className="dataset-pager">
          <button className="btn ghost compact" disabled={loading || data.offset <= 0}
            onClick={() => {
              const next = Math.max(0, data.offset - PAGE);
              setOffset(next); setFocus(null);
              notifyView({ offset: next, focusRow: null, focusOrdinal: null });
            }}>← Previous rows</button>
          <button className="btn ghost compact" disabled={loading || !data.has_more}
            onClick={() => {
              const next = data.offset + PAGE;
              setOffset(next); setFocus(null);
              notifyView({ offset: next, focusRow: null, focusOrdinal: null });
            }}>Next rows →</button>
          <button className="btn ghost compact" disabled={loading || !hasPrevCols}
            onClick={() => {
              const next = Math.max(0, data.column_offset - COLUMN_PAGE);
              setColumnOffset(next); setFocus(null); restoreScrollRef.current = 0;
              notifyView({
                columnOffset: next, scrollLeft: 0,
                focusRow: null, focusOrdinal: null,
              });
            }}>← Previous cols</button>
          <button className="btn ghost compact" disabled={loading || !hasNextCols}
            onClick={() => {
              const next = data.column_offset + COLUMN_PAGE;
              setColumnOffset(next); setFocus(null); restoreScrollRef.current = 0;
              notifyView({
                columnOffset: next, scrollLeft: 0,
                focusRow: null, focusOrdinal: null,
              });
            }}>Next cols →</button>
        </div>
      </div>
      {data.rows.length === 0 ? (
        <p className="muted small pad">No live rows are available in this dataset.</p>
      ) : (
        <div className="dataset-grid-scroll" tabIndex={0} aria-label="Dataset grid"
          ref={scrollRef}
          onScroll={(e) => {
            const left = e.currentTarget.scrollLeft;
            scrollLeftRef.current = left;
            notifyView({ scrollLeft: left });
          }}>
          <table className="dataset-grid-table">
            <thead>
              <tr>
                <th scope="col" className="dataset-row-heading">Row</th>
                {data.columns.map((c) => (
                  <th key={c.ordinal} scope="col" title={c.question_text || c.display_name}>
                    <span className="dataset-col-name">{c.display_name}</span>
                    <span className={`dataset-badge role-${roleLabel(c)}`}>{roleLabel(c)}</span>
                    {c.whole_column_refs > 0 && (
                      <span className="dataset-badge whole-col" title="Structural whole-column references">
                        {c.whole_column_refs} whole-column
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
                      <button className="dataset-link" title={`Open case ${row.case_id}`}
                        onClick={() => onOpenCase(row.case_id as string)}>Case</button>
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
                                title="Open the response source at this cell"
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
                                {stateLabel(cell)}
                              </button>
                            ) : (
                              <span className="dataset-cell-value static">{stateLabel(cell)}</span>
                            )}
                            {(isCodable || (cell.code_refs ?? 0) > 0 || (cell.case_refs ?? 0) > 0) && (
                              <span className="dataset-refs">
                                {(cell.code_refs ?? 0) > 0 && (
                                  <span className="dataset-badge code-refs" title="Region-bound code references">
                                    {cell.code_refs} code
                                  </span>
                                )}
                                {(cell.case_refs ?? 0) > 0 && (
                                  <span className="dataset-badge case-refs" title="Case references">
                                    {cell.case_refs} case
                                  </span>
                                )}
                                {canCode && (
                                  <button className="dataset-link"
                                    title="Open this response selection in the Coding workspace"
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
                                    }}>Open in Coding</button>
                                )}
                              </span>
                            )}
                          </>
                        ) : (
                          <span className="dataset-state-label">{stateLabel(cell)}</span>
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
