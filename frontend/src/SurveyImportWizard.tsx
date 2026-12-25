import { useMemo, useRef, useState } from "react";
import { useFocusTrap } from "./components/Modal";
import {
  apiV1,
  ApiError,
  type SurveyImportResult,
  type SurveyPreview,
} from "./api";

type Role = "codable" | "classifying" | "ignore";
type DataType = "text" | "integer" | "number" | "date" | "boolean" | "single_select" | "multi_select";

interface ColumnPlan {
  ordinal: number;
  name: string;
  role: Role;
  data_type: DataType;
  question_text: string;
  attribute_name: string;
  choices: string;
  id_column: number | null;
}

interface Props {
  privacyRevision: number;
  onClose: () => void;
  onImported: (result: SurveyImportResult) => Promise<void> | void;
}

const DATA_TYPES: DataType[] = ["text", "integer", "number", "date", "boolean", "single_select", "multi_select"];

function initialColumn(preview: SurveyPreview, ordinal: number): ColumnPlan {
  const col = preview.columns[ordinal];
  const role: Role = ordinal === 0
    ? "classifying"
    : col.inferred_type === "text" ? "codable" : "classifying";
  const dataType: DataType = (DATA_TYPES as string[]).includes(col.inferred_type)
    ? (col.inferred_type as DataType) : "text";
  return {
    ordinal,
    name: col.name,
    role,
    data_type: role === "codable" ? "text" : dataType,
    question_text: role === "codable" ? col.name : "",
    attribute_name: role === "classifying" ? col.name : "",
    choices: role === "classifying" && (dataType === "single_select" || dataType === "multi_select")
      ? col.distinct_sample.join("; ") : "",
    id_column: ordinal === 0 ? 0 : null,
  };
}

export default function SurveyImportWizard({ privacyRevision, onClose, onImported }: Props) {
  const dialogRef = useRef<HTMLDivElement | null>(null);
  useFocusTrap(dialogRef, true, () => { if (!busy) onClose(); });
  const [step, setStep] = useState(1);
  const [file, setFile] = useState<File | null>(null);
  const [sheet, setSheet] = useState("");
  const [encoding, setEncoding] = useState("");
  const [preview, setPreview] = useState<SurveyPreview | null>(null);
  const [columns, setColumns] = useState<ColumnPlan[]>([]);
  const [surveyName, setSurveyName] = useState("");
  const [layout, setLayout] = useState<"per_response" | "per_question" | "single">("per_response");
  const [idColumn, setIdColumn] = useState<number | null>(0);
  const [casePolicy, setCasePolicy] = useState("create_or_link");
  const [caseTemplate, setCaseTemplate] = useState("{identifier}");
  const [classificationName, setClassificationName] = useState("Survey respondents");
  const [duplicatePolicy, setDuplicatePolicy] = useState("fail");
  const [emptyCell, setEmptyCell] = useState("skip");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<SurveyImportResult | null>(null);
  const [dryResult, setDryResult] = useState<SurveyImportResult | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);

  const codableCount = columns.filter((c) => c.role === "codable").length;
  const classifyingCount = columns.filter((c) => c.role === "classifying").length;
  const planError = codableCount === 0 ? "At least one column must be a Codable response." : null;

  const refreshPreview = async (selected: File, sheetValue = sheet, encValue = encoding) => {
    setBusy(true);
    setError(null);
    try {
      const p = await apiV1.surveyInspect(selected, sheetValue || undefined, encValue || undefined);
      setPreview(p);
      setSurveyName(selected.name.replace(/\.[^.]+$/, ""));
      const initial = p.columns.map((_, idx) => initialColumn(p, idx));
      setColumns(initial);
      const firstId = initial.find((c) => c.id_column !== null)?.id_column ?? 0;
      setIdColumn(firstId);
      setStep(2);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const onChooseFile = (selected: File | null) => {
    setFile(selected);
    setPreview(null);
    setResult(null);
    setDryResult(null);
    if (selected) void refreshPreview(selected, "", "");
  };

  const updateColumn = (ordinal: number, patch: Partial<ColumnPlan>) => {
    setColumns((prev) => prev.map((c) => {
      if (c.ordinal !== ordinal) return c;
      const next = { ...c, ...patch };
      if (patch.role === "codable") next.data_type = "text";
      if (patch.role !== "classifying") next.attribute_name = "";
      if (patch.role === "codable" && !next.question_text) next.question_text = next.name;
      return next;
    }));
  };

  const buildPlan = () => ({
    name: surveyName.trim() || "Survey dataset",
    layout,
    id_column: layout === "per_response" ? idColumn : idColumn,
    case_policy: casePolicy,
    case_name_template: caseTemplate || "{identifier}",
    duplicate_identifiers: duplicatePolicy,
    empty_cell: emptyCell,
    classification: { name: classificationName.trim() || "Survey respondents", kind: "case" },
    columns: columns.map((c) => {
      const out: Record<string, unknown> = {
        ordinal: c.ordinal,
        role: c.role,
        name: c.name,
        data_type: c.role === "codable" ? "text" : c.data_type,
      };
      if (c.role === "codable") out.question_text = c.question_text || c.name;
      if (c.role === "classifying") {
        out.attribute_name = c.attribute_name || c.name;
        if (c.data_type === "single_select" || c.data_type === "multi_select") {
          out.choices = c.choices.split(/[;\n]/).map((x) => x.trim()).filter(Boolean);
        }
      }
      return out;
    }),
  });

  const runImport = async (dryRun: boolean) => {
    if (!file || planError) return;
    setBusy(true);
    setError(null);
    try {
      const res = await apiV1.surveyImport(file, buildPlan(), {
        dryRun,
        expectedPrivacyRevision: privacyRevision,
      });
      if (dryRun) {
        setDryResult(res);
      } else {
        setResult(res);
        setStep(4);
        await onImported(res);
      }
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const sampleRows = useMemo(() => preview?.sample_rows.slice(0, 5) || [], [preview]);

  return (
    <div className="modal-backdrop" onMouseDown={(e) => { if (e.target === e.currentTarget && !busy) onClose(); }}>
      <div ref={dialogRef} tabIndex={-1} className="modal wide" role="dialog" aria-modal="true" aria-label="Survey import wizard">
        <div className="modal-head">
          <div>
            <h2>Import survey</h2>
            <p className="muted small">Map CSV/XLSX columns to cases, attributes and codable response sources.</p>
          </div>
          <button className="icon-btn" aria-label="Close dialog" onClick={onClose}>×</button>
        </div>
        <div className="modal-body">
          <ol className="survey-steps" aria-label="Survey import steps">
            <li className={step === 1 ? "active" : ""}>1 Choose file</li>
            <li className={step === 2 ? "active" : ""}>2 Map columns</li>
            <li className={step === 3 ? "active" : ""}>3 Preview</li>
            <li className={step === 4 ? "active" : ""}>4 Done</li>
          </ol>
          <p className="muted small survey-consent-note">
            Consent: imported survey sources are not linked to a consent record unless configured in project import defaults.
          </p>
          {error && <div className="error-banner" role="alert">{error}</div>}

          {step === 1 && (
            <div className="modal-form">
              <div className="file-pick-row">
                <button type="button" className="btn subtle compact" onClick={() => inputRef.current?.click()} disabled={busy}>
                  Choose survey file…
                </button>
                <span className="muted small">.csv, .tsv or .xlsx</span>
                <input
                  ref={inputRef}
                  type="file"
                  accept=".csv,.tsv,.xlsx,text/csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                  hidden
                  onChange={(e) => { onChooseFile(e.target.files?.[0] || null); e.target.value = ""; }}
                />
              </div>
              {file && <p className="small">Selected: <strong>{file.name}</strong></p>}
              <div className="modal-actions">
                <button className="btn ghost" onClick={onClose}>Cancel</button>
                <button className="btn primary" disabled={busy || !file} onClick={() => file && void refreshPreview(file)}>
                  {busy ? "Inspecting…" : "Inspect file"}
                </button>
              </div>
            </div>
          )}

          {step === 2 && preview && (
            <div className="modal-form survey-wizard">
              <div className="survey-settings">
                <label className="field">
                  <span>Survey name</span>
                  <input value={surveyName} onChange={(e) => setSurveyName(e.target.value)} />
                </label>
                <label className="field">
                  <span>Layout</span>
                  <select value={layout} onChange={(e) => setLayout(e.target.value as typeof layout)}>
                    <option value="per_response">One source per respondent</option>
                    <option value="per_question">One source per question</option>
                    <option value="single">One dataset document</option>
                  </select>
                </label>
                <label className="field">
                  <span>Unique ID column</span>
                  <select value={idColumn ?? ""} onChange={(e) => setIdColumn(e.target.value === "" ? null : Number(e.target.value))}>
                    <option value="">(none)</option>
                    {columns.map((c) => <option key={c.ordinal} value={c.ordinal}>{c.name}</option>)}
                  </select>
                </label>
                <label className="field">
                  <span>Case classification</span>
                  <input value={classificationName} onChange={(e) => setClassificationName(e.target.value)} />
                </label>
                <label className="field">
                  <span>Cases</span>
                  <select value={casePolicy} onChange={(e) => setCasePolicy(e.target.value)}>
                    <option value="create_or_link">Create or link existing</option>
                    <option value="create_only">Create only</option>
                    <option value="skip_existing">Skip existing values</option>
                  </select>
                </label>
                <label className="field">
                  <span>Duplicate identifiers</span>
                  <select value={duplicatePolicy} onChange={(e) => setDuplicatePolicy(e.target.value)}>
                    <option value="fail">Fail</option>
                    <option value="merge_rows">Merge rows</option>
                    <option value="suffix">Add suffix</option>
                  </select>
                </label>
              </div>
              {preview.sheets.length > 1 && (
                <label className="field">
                  <span>Worksheet</span>
                  <select value={sheet || preview.sheet || ""} onChange={(e) => {
                    setSheet(e.target.value);
                    if (file) void refreshPreview(file, e.target.value, encoding);
                  }}>
                    {preview.sheets.map((s) => <option key={s} value={s}>{s}</option>)}
                  </select>
                </label>
              )}
              <div className="survey-map-table" role="table" aria-label="Column mapping">
                {columns.map((c, idx) => {
                  const col = preview.columns[idx];
                  return (
                    <div className="survey-map-row" role="row" key={c.ordinal}>
                      <div className="survey-map-head">
                        <strong>{c.name}</strong>
                        <span className="muted small">{col.inferred_type} · {col.distinct_sample.slice(0, 3).join(", ")}</span>
                      </div>
                      <label className="field compact">
                        <span>Role</span>
                        <select aria-label={`Role for ${c.name}`} value={c.role}
                          onChange={(e) => updateColumn(c.ordinal, { role: e.target.value as Role })}>
                          <option value="codable">Codable response</option>
                          <option value="classifying">Classifying attribute</option>
                          <option value="ignore">Ignore</option>
                        </select>
                      </label>
                      {c.role === "classifying" ? (
                        <>
                          <label className="field compact">
                            <span>Type</span>
                            <select aria-label={`Type for ${c.name}`} value={c.data_type}
                              onChange={(e) => updateColumn(c.ordinal, { data_type: e.target.value as DataType })}>
                              {DATA_TYPES.map((t) => <option key={t} value={t}>{t}</option>)}
                            </select>
                          </label>
                          <label className="field compact">
                            <span>Attribute name</span>
                            <input aria-label={`Attribute name for ${c.name}`} value={c.attribute_name}
                              onChange={(e) => updateColumn(c.ordinal, { attribute_name: e.target.value })} />
                          </label>
                          {(c.data_type === "single_select" || c.data_type === "multi_select") && (
                            <label className="field compact">
                              <span>Choices (semicolon separated)</span>
                              <input aria-label={`Choices for ${c.name}`} value={c.choices}
                                onChange={(e) => updateColumn(c.ordinal, { choices: e.target.value })} />
                            </label>
                          )}
                        </>
                      ) : c.role === "codable" ? (
                        <label className="field compact">
                          <span>Question heading</span>
                          <input aria-label={`Question text for ${c.name}`} value={c.question_text}
                            onChange={(e) => updateColumn(c.ordinal, { question_text: e.target.value })} />
                        </label>
                      ) : null}
                    </div>
                  );
                })}
              </div>
              {planError && <p className="field-error" role="alert">{planError}</p>}
              <div className="modal-actions">
                <button className="btn ghost" onClick={() => setStep(1)} disabled={busy}>Back</button>
                <button className="btn primary" disabled={busy || !!planError}
                  onClick={() => { setDryResult(null); setStep(3); }}>
                  Preview
                </button>
              </div>
            </div>
          )}

          {step === 3 && preview && (
            <div className="modal-form survey-wizard">
              <div className="survey-preview-summary">
                <strong>{columns.filter((c) => c.role !== "ignore").length} mapped columns</strong>
                <span>{preview.row_count} responses</span>
                <span>{preview.row_count} cases</span>
                <span>{classifyingCount} attributes</span>
                <span>{codableCount} question{codableCount === 1 ? "" : "s"}</span>
                <span>{layout.replace("_", " ")}</span>
              </div>
              <table className="grid survey-preview-table">
                <thead>
                  <tr>{columns.map((c) => <th key={c.ordinal}>{c.name}</th>)}</tr>
                </thead>
                <tbody>
                  {sampleRows.map((row, i) => (
                    <tr key={i}>{row.map((cell, j) => <td key={j}>{cell || <em className="muted">empty</em>}</td>)}</tr>
                  ))}
                </tbody>
              </table>
              {preview.warnings.length > 0 && (
                <ul className="survey-warnings">
                  {preview.warnings.slice(0, 5).map((w, i) => <li key={i}>{w.message}</li>)}
                </ul>
              )}
              {dryResult?.counts && (
                <div className="survey-dry-run" role="status">
                  Dry run: {dryResult.counts.rows} rows, {dryResult.counts.codable_columns} codable columns,{" "}
                  {dryResult.counts.cases_estimated} cases estimated.
                </div>
              )}
              <div className="modal-actions">
                <button className="btn ghost" onClick={() => setStep(2)} disabled={busy}>Back</button>
                <button className="btn subtle" onClick={() => void runImport(true)} disabled={busy}>
                  Dry run
                </button>
                <button className="btn primary" onClick={() => void runImport(false)} disabled={busy || !!planError}>
                  {busy ? "Importing…" : "Import survey"}
                </button>
              </div>
            </div>
          )}

          {step === 4 && result && (
            <div className="modal-form">
              <div className="notice-banner" role="status">
                Imported {result.counts?.cases_created ?? 0} cases and{" "}
                {result.counts?.sources_created ?? 0} response sources (
                {result.dataset.row_count} rows, {result.dataset.column_count} columns).
              </div>
              {result.counts && (
                <ul className="survey-result-counts">
                  <li>Cases created: {result.counts.cases_created ?? 0}</li>
                  <li>Cases linked: {result.counts.cases_linked ?? 0}</li>
                  <li>Attributes created: {result.counts.attributes_created ?? 0}</li>
                  <li>Values set: {result.counts.values_set ?? 0}</li>
                  <li>Regions created: {result.counts.regions_created ?? 0}</li>
                </ul>
              )}
              {(result.warnings || []).length > 0 && (
                <details>
                  <summary>{(result.warnings || []).length} warning(s)</summary>
                  <ul className="survey-warnings">
                    {(result.warnings || []).slice(0, 20).map((w, i) => <li key={i}>{w.message}</li>)}
                  </ul>
                </details>
              )}
              <div className="modal-actions">
                <button className="btn primary" onClick={onClose}>Done</button>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
