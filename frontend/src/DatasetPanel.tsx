import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { apiV1, type DatasetGrid, type DatasetGridCell, type DatasetGridColumn } from "./api";

interface Props {
  sourceId: string;
  privacyRevision: number;
  refreshKey: number;
  onOpenResponse: (sourceId: string, regionId: string, lengthX: number) => void;
  onOpenInCoding: (sourceId: string, start: number, end: number) => void;
  onOpenCase?: (caseId: string) => void;
  onPrivacyAdopted?: (revision: number) => void;
}

const PAGE = 50;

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
  sourceId, privacyRevision, refreshKey, onOpenResponse, onOpenInCoding, onOpenCase,
  onPrivacyAdopted,
}: Props) {
  const [data, setData] = useState<DatasetGrid | null>(null);
  const [offset, setOffset] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [reloadTick, setReloadTick] = useState(0);
  const seqRef = useRef(0);
  const revRef = useRef(privacyRevision);
  const onPrivacyAdoptedRef = useRef(onPrivacyAdopted);
  onPrivacyAdoptedRef.current = onPrivacyAdopted;

  useEffect(() => {
    if (revRef.current !== privacyRevision) {
      revRef.current = privacyRevision;
      seqRef.current += 1;
      setData(null);
      setOffset(0);
      setError(null);
    }
  }, [privacyRevision]);

  useEffect(() => {
    setOffset(0);
    setData(null);
  }, [sourceId]);

  useEffect(() => {
    let alive = true;
    const mySeq = ++seqRef.current;
    setLoading(true);
    setError(null);
    apiV1.datasetGrid(sourceId, PAGE, offset)
      .then((res) => {
        if (!alive || mySeq !== seqRef.current) return;
        // Require an exact privacy revision match.  A newer revision is
        // propagated to the parent invalidation flow; older/missing values are
        // treated as stale and never rendered.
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
  }, [sourceId, offset, privacyRevision, refreshKey, reloadTick]);

  const retry = useCallback(() => setReloadTick((v) => v + 1), []);
  const colByOrdinal = useMemo(
    () => new Map((data?.columns || []).map((c) => [c.ordinal, c])),
    [data],
  );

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
  return (
    <div className="dataset-panel">
      <div className="dataset-toolbar">
        <div>
          <strong>Dataset grid</strong>
          <span className="muted small">
            {" "}· {data.total_rows} row{data.total_rows === 1 ? "" : "s"} · showing {startRow}–{endRow}
          </span>
        </div>
        <div className="dataset-pager">
          <button className="btn ghost compact" disabled={loading || data.offset <= 0}
            onClick={() => setOffset(Math.max(0, data.offset - PAGE))}>← Previous</button>
          <button className="btn ghost compact" disabled={loading || !data.has_more}
            onClick={() => setOffset(data.offset + PAGE)}>Next →</button>
        </div>
      </div>
      {data.rows.length === 0 ? (
        <p className="muted small pad">No live rows are available in this dataset.</p>
      ) : (
        <div className="dataset-grid-scroll" tabIndex={0} aria-label="Dataset grid">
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
                    return (
                      <td key={cell.ordinal}
                        className={`dataset-cell state-${cell.state}${canOpen ? " openable" : ""}`}>
                        {cell.state === "value" ? (
                          <>
                            {canOpen ? (
                              <button className="dataset-cell-value"
                                title="Open the response source at this cell"
                                onClick={() => onOpenResponse(
                                  row.source_id as string,
                                  cell.region_id as string,
                                  cell.length_x || 0,
                                )}>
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
                                    onClick={() => onOpenInCoding(
                                      row.source_id as string,
                                      cell.start_x ?? 0,
                                      (cell.start_x ?? 0) + (cell.length_x ?? 0),
                                    )}>Open in Coding</button>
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
