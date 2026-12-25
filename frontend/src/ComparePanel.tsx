import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  apiV1,
  type CaseRecord,
  type CasesResponse,
  type CodeRow,
  type MatrixCellResponse,
  type MatrixOperand,
  type SavedMatrixRow,
  type SourceRow,
} from "./api";
import { useI18n, type MessageKey, type MessageVars } from "./i18n";

type Translate = (key: MessageKey | string, vars?: MessageVars) => string;

interface Props {
  sources: SourceRow[];
  codes: CodeRow[];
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

type Mode = "code_attr" | "code_code" | "code_source" | "crosstab";
type PctMode = "none" | "col" | "row";

interface ResultView {
  title: string;
  rowLabels: string[];
  colLabels: string[];
  cells: number[][];
  count: string;
  matrixId?: string;
  stale?: boolean;
}

function operandLabel(
  desc: MatrixOperand | Record<string, unknown>,
  codes: CodeRow[],
  sources: SourceRow[],
  cases: CaseRecord[],
  attrNames: Map<string, string>,
  t: Translate,
): string {
  const d = desc as Record<string, unknown>;
  const kind = d.kind;
  const codeName = (id: unknown) =>
    codes.find((c) => c.code_id === id)?.name || String(id).slice(0, 8);
  const itemName = (id: unknown) => {
    const src = sources.find((s) => s.item_id === id);
    if (src) return src.name;
    const kase = cases.find((c) => c.item.id === id);
    if (kase) return kase.item.name;
    return String(id).slice(0, 8);
  };
  if (kind === "code") {
    if (typeof d.id === "string") return codeName(d.id);
    if (Array.isArray(d.ids)) return d.ids.map(codeName).join(" + ");
    return t("compare.operand.code");
  }
  if (kind === "items") {
    if (Array.isArray(d.ids)) return d.ids.map(itemName).join(" + ");
    return t("compare.operand.items");
  }
  if (kind === "attribute_value") {
    const attr = typeof d.attribute_id === "string"
      ? attrNames.get(d.attribute_id) || d.attribute_id.slice(0, 8)
      : t("compare.attribute");
    return t("compare.attributeValueLabel", {
      attribute: attr,
      value: String(d.value ?? ""),
    });
  }
  return String(kind || t("compare.operand.fallback"));
}

function buildOperandLabels(
  descriptors: unknown,
  codes: CodeRow[],
  sources: SourceRow[],
  cases: CaseRecord[],
  attrNames: Map<string, string>,
  t: Translate,
): string[] {
  if (!Array.isArray(descriptors)) return [];
  return descriptors.map((d) =>
    operandLabel((d || {}) as Record<string, unknown>, codes, sources, cases, attrNames, t));
}

export default function ComparePanel({ sources, codes, busy, privacyRevision, knownPrivacyRevision, privacyEpoch, refreshKey, run, onChanged, onPrivacyAdopted, quarantined = false, onQuarantineChange }: Props) {
  const { t } = useI18n();
  const [mode, setMode] = useState<Mode>("code_attr");
  const [cases, setCases] = useState<CaseRecord[]>([]);
  const [attributeValues, setAttributeValues] = useState<CasesResponse["attribute_values"]>([]);
  const [attrDefs, setAttrDefs] = useState<Array<{
    id: string; name: string; classification_id: string;
    classification_name: string; data_type: string;
  }>>([]);
  const [saved, setSaved] = useState<SavedMatrixRow[]>([]);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [rowCodes, setRowCodes] = useState<string[]>([]);
  const [colCodes, setColCodes] = useState<string[]>([]);
  const [attrClassId, setAttrClassId] = useState("");
  const [attrId, setAttrId] = useState("");
  const [attrValues, setAttrValues] = useState<string[]>([]);
  const [colSources, setColSources] = useState<string[]>([]);
  const [rowAttrId, setRowAttrId] = useState("");
  const [colAttrId, setColAttrId] = useState("");
  const [metric, setMetric] = useState<"references" | "sources" | "characters">("references");
  const [saveName, setSaveName] = useState("");
  const [pctMode, setPctMode] = useState<PctMode>("none");
  const [transposed, setTransposed] = useState(false);
  const [result, setResult] = useState<ResultView | null>(null);
  const [drill, setDrill] = useState<MatrixCellResponse | null>(null);
  const [drillTitle, setDrillTitle] = useState("");
  const [sourceFilter, setSourceFilter] = useState("");
  const [codeFilter, setCodeFilter] = useState("");
  const [internalQuarantined, setInternalQuarantined] = useState(false);
  const localQuarantined = quarantined || internalQuarantined;
  const setLocalQuarantined = useCallback((value: boolean) => {
    setInternalQuarantined(value);
    onQuarantineChange?.(value);
  }, [onQuarantineChange]);
  const localQuarantinedRef = useRef(localQuarantined);
  localQuarantinedRef.current = localQuarantined;
  const pendingSavedRef = useRef<SavedMatrixRow[] | null>(null);
  const effectivePrivacyRef = useRef(Math.max(privacyRevision, knownPrivacyRevision));
  const onPrivacyAdoptedRef = useRef(onPrivacyAdopted);
  onPrivacyAdoptedRef.current = onPrivacyAdopted;
  const prevKnownRef = useRef(knownPrivacyRevision);
  const prevEpochRef = useRef(privacyEpoch);
  const listSeqRef = useRef(0);
  const querySeqRef = useRef(0);
  const drillSeqRef = useRef(0);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      listSeqRef.current += 1;
      querySeqRef.current += 1;
      drillSeqRef.current += 1;
    };
  }, []);

  const clearQueryState = useCallback(() => {
    querySeqRef.current += 1;
    drillSeqRef.current += 1;
    setResult(null);
    setDrill(null);
    setDrillTitle("");
    setTransposed(false);
    setSaveName("");
  }, []);

  const clearSensitiveLocal = useCallback(() => {
    listSeqRef.current += 1;
    clearQueryState();
    setCases([]);
    setSaved([]);
    setAttrDefs([]);
    setAttributeValues([]);
    setAttrValues([]);
    setRowCodes([]);
    setColCodes([]);
    setColSources([]);
    setAttrClassId("");
    setAttrId("");
    setRowAttrId("");
    setColAttrId("");
    setCodeFilter("");
    setSourceFilter("");
  }, [clearQueryState]);

  // When a quarantine raised by another mount (or persisted in App) becomes
  // active, this mount must also drop every loaded/displayed item.
  useEffect(() => {
    if (!quarantined) return;
    clearSensitiveLocal();
  }, [quarantined, clearSensitiveLocal]);

  const quarantineLocal = useCallback(() => {
    setLocalQuarantined(true);
    clearSensitiveLocal();
  }, [clearSensitiveLocal, setLocalQuarantined]);

  const loadLists = useCallback(async () => {
    const seq = ++listSeqRef.current;
    const generationAtStart = effectivePrivacyRef.current;
    const state = { rejected: false };
    const errors: string[] = [];
    setLoadError(null);
    const casesPromise = apiV1.cases().then((cs) => {
      if (!mountedRef.current) return;
      // Inspect the privacy generation before the sequence guard so a
      // superseded response still propagates a newer withdrawal.
      if (typeof cs.privacy_revision === "number") {
        if (cs.privacy_revision > effectivePrivacyRef.current) {
          effectivePrivacyRef.current = cs.privacy_revision;
          clearQueryState();
          setSaved([]);
          setAttrValues([]);
          setRowCodes([]);
          setColCodes([]);
          setColSources([]);
          setAttrClassId("");
          setAttrId("");
          setRowAttrId("");
          setColAttrId("");
          setCases([]);
          setAttrDefs([]);
          setAttributeValues([]);
          onPrivacyAdoptedRef.current?.(cs.privacy_revision);
        } else if (cs.privacy_revision < effectivePrivacyRef.current) {
          if (seq === listSeqRef.current) {
            state.rejected = true;
            setSaved([]);
            clearQueryState();
            quarantineLocal();
          }
          return;
        }
      }
      if (!mountedRef.current || seq !== listSeqRef.current || state.rejected) return;
      localQuarantinedRef.current = false;
      setLocalQuarantined(false);
      if (pendingSavedRef.current
          && effectivePrivacyRef.current === generationAtStart) {
        setSaved(pendingSavedRef.current);
      }
      pendingSavedRef.current = null;
      setCases(cs.cases);
      setAttributeValues(cs.attribute_values || []);
      const defs: Array<{
        id: string; name: string; classification_id: string;
        classification_name: string; data_type: string;
      }> = [];
      cs.classifications.forEach((cls) => {
        cls.attributes.forEach((a) => {
          defs.push({
            id: a.id, name: a.name, classification_id: cls.item.id,
            classification_name: cls.item.name, data_type: a.data_type,
          });
        });
      });
      setAttrDefs(defs);
    }).catch((e) => {
      errors.push(e instanceof Error ? e.message : String(e));
    });
    const matricesPromise = apiV1.matrices().then((mx) => {
      if (!mountedRef.current || seq !== listSeqRef.current || state.rejected) return;
      // Matrices are unversioned: reject the response if the privacy
      // generation advanced after this request started.
      if (effectivePrivacyRef.current !== generationAtStart) return;
      if (localQuarantinedRef.current) {
        pendingSavedRef.current = mx.matrices;
        return;
      }
      setSaved(mx.matrices);
    }).catch((e) => {
      errors.push(e instanceof Error ? e.message : String(e));
    });
    await Promise.all([casesPromise, matricesPromise]);
    if (seq !== listSeqRef.current) return;
    if (errors.length > 0) setLoadError(errors[0]);
  }, [clearQueryState, quarantineLocal, setLocalQuarantined]);

  useEffect(() => {
    void loadLists();
  }, [loadLists, refreshKey]);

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
      listSeqRef.current += 1;
      clearQueryState();
      setCases([]);
      setSaved([]);
      setAttrDefs([]);
      setAttributeValues([]);
      setAttrValues([]);
      setRowCodes([]);
      setColCodes([]);
      setColSources([]);
      setAttrClassId("");
      setAttrId("");
      setRowAttrId("");
      setColAttrId("");
      void loadLists();
    }
  }, [privacyRevision, knownPrivacyRevision, privacyEpoch,
      clearQueryState, loadLists]);

  const attrNames = useMemo(() => {
    const map = new Map<string, string>();
    attrDefs.forEach((a) => map.set(a.id, `${a.classification_name} · ${a.name}`));
    return map;
  }, [attrDefs]);

  const observedValues = useMemo(() => {
    if (!attrId) return [] as string[];
    const values = new Set<string>();
    attributeValues.forEach((v) => {
      if (v.attribute_id === attrId && v.value_text) values.add(v.value_text);
    });
    cases.forEach((c) => {
      c.values.forEach((v) => {
        if (v.attribute_id === attrId && v.value_text) values.add(v.value_text);
      });
    });
    return Array.from(values).sort((a, b) => a.localeCompare(b));
  }, [attributeValues, cases, attrId]);

  useEffect(() => {
    const ids = new Set(codes.map((c) => c.code_id));
    setRowCodes((prev) => prev.filter((id) => ids.has(id)));
    setColCodes((prev) => prev.filter((id) => ids.has(id)));
    const sourceIds = new Set(sources.map((s) => s.item_id));
    setColSources((prev) => prev.filter((id) => sourceIds.has(id)));
  }, [codes, sources]);

  useEffect(() => {
    if (mode === "code_attr" && !attrClassId && attrDefs.length > 0) {
      setAttrClassId(attrDefs[0].classification_id);
    }
  }, [attrDefs, attrClassId, mode]);

  useEffect(() => {
    if (mode === "code_attr" && attrClassId && !attrDefs.some((a) => a.id === attrId && a.classification_id === attrClassId)) {
      const first = attrDefs.find((a) => a.classification_id === attrClassId);
      setAttrId(first?.id || "");
      setAttrValues([]);
    }
  }, [attrDefs, attrClassId, attrId, mode]);

  useEffect(() => {
    setAttrValues((prev) => prev.filter((v) => observedValues.includes(v)));
  }, [observedValues]);

  useEffect(() => {
    const ids = new Set(attrDefs.map((a) => a.id));
    const classIds = new Set(attrDefs.map((a) => a.classification_id));
    setRowAttrId((prev) => (ids.has(prev) ? prev : ""));
    setColAttrId((prev) => (ids.has(prev) ? prev : ""));
    setAttrId((prev) => (prev && ids.has(prev) ? prev : ""));
    setAttrClassId((prev) => (prev && classIds.has(prev) ? prev : ""));
  }, [attrDefs]);

  const classAttrs = useMemo(
    () => attrDefs.filter((a) => a.classification_id === attrClassId),
    [attrDefs, attrClassId],
  );

  const toggle = (list: string[], setList: (v: string[]) => void, id: string) => {
    setList(list.includes(id) ? list.filter((x) => x !== id) : [...list, id]);
  };

  const runQuery = () =>
    run(
      async () => {
        if (localQuarantined) {
          throw new Error(t("compare.error.reloadBeforeRun"));
        }
        const seq = ++querySeqRef.current;
        const privacyAtStart = effectivePrivacyRef.current;
        setDrill(null);
        if (mode === "crosstab") {
          if (!rowAttrId || !colAttrId) throw new Error(t("compare.error.chooseBothAttributes"));
          let res;
          try {
            res = await apiV1.runCrosstab({
              row_attribute_id: rowAttrId,
              col_attribute_id: colAttrId,
            });
          } catch (e) {
            setResult(null);
            setDrill(null);
            throw e;
          }
          if (seq !== querySeqRef.current
              || effectivePrivacyRef.current !== privacyAtStart) return;
          setResult({
            title: t("compare.result.crosstabTitle", {
              row: attrNames.get(rowAttrId) || t("compare.attribute"),
              col: attrNames.get(colAttrId) || t("compare.attribute"),
            }),
            rowLabels: res.rows,
            colLabels: res.columns,
            cells: res.cells,
            count: res.count,
          });
          setTransposed(false);
          return;
        }
        if (rowCodes.length === 0) throw new Error(t("compare.error.chooseRowCodes"));
        let columns: MatrixOperand[] = [];
        let colLabels: string[] = [];
        if (mode === "code_code") {
          if (colCodes.length === 0) throw new Error(t("compare.error.chooseColumnCodes"));
          columns = colCodes.map((id) => ({ kind: "code" as const, id }));
          colLabels = colCodes.map((id) =>
            codes.find((c) => c.code_id === id)?.name || id.slice(0, 8));
        } else if (mode === "code_attr") {
          if (!attrId) throw new Error(t("compare.error.chooseAttribute"));
          if (attrValues.length === 0) throw new Error(t("compare.error.chooseAttributeValues"));
          columns = attrValues.map((value) => ({
            kind: "attribute_value" as const, attribute_id: attrId, value,
          }));
          colLabels = attrValues.map((v) => t("compare.attributeValueLabel", {
            attribute: attrNames.get(attrId) || t("compare.attribute"),
            value: v,
          }));
        } else {
          if (colSources.length === 0) throw new Error(t("compare.error.chooseColumnSources"));
          columns = colSources.map((id) => ({ kind: "items" as const, ids: [id] }));
          colLabels = colSources.map((id) =>
            sources.find((s) => s.item_id === id)?.name || id.slice(0, 8));
        }
        const rows: MatrixOperand[] = rowCodes.map((id) => ({ kind: "code" as const, id }));
        const rowLabels = rowCodes.map((id) =>
          codes.find((c) => c.code_id === id)?.name || id.slice(0, 8));
        const savedName = saveName.trim();
        let res;
        try {
          res = await apiV1.runMatrix({
            rows,
            columns,
            count: metric,
            ...(savedName ? { save: { name: savedName } } : {}),
          });
        } catch (e) {
          setResult(null);
          setDrill(null);
          throw e;
        }
        if (seq !== querySeqRef.current
            || effectivePrivacyRef.current !== privacyAtStart) return;
        setResult({
          title: savedName
            ? t("compare.result.savedTitle", { name: savedName, count: res.count })
            : t("compare.result.matrixTitle", { count: res.count }),
          rowLabels,
          colLabels,
          cells: res.cells,
          count: res.count,
          matrixId: res.matrix_id,
        });
        setTransposed(false);
        if (res.matrix_id) {
          setSaveName("");
          await loadLists();
        }
        await onChanged();
      },
      t("compare.notice.runComplete"),
    );

  const loadSavedMatrix = (row: SavedMatrixRow) =>
    run(
      async () => {
        if (localQuarantined) {
          throw new Error(t("compare.error.reloadBeforeReopen"));
        }
        const seq = ++querySeqRef.current;
        const privacyAtStart = effectivePrivacyRef.current;
        setDrill(null);
        let rerun;
        try {
          rerun = await apiV1.matrix(row.item_id);
        } catch (e) {
          if (mountedRef.current && seq === querySeqRef.current) quarantineLocal();
          throw e;
        }
        if (!mountedRef.current || seq !== querySeqRef.current
            || effectivePrivacyRef.current !== privacyAtStart) return;
        const cfg = rerun.config || {};
        const colKinds = Array.isArray(cfg.columns)
          ? (cfg.columns as Array<Record<string, unknown>>).map((c) => c?.kind)
          : [];
        if (colKinds.includes("attribute_value")) setMode("code_attr");
        else if (colKinds.includes("items")) setMode("code_source");
        else setMode("code_code");
        const restoredCount = rerun.recomputed.count;
        if (["references", "sources", "characters"].includes(restoredCount)) {
          setMetric(restoredCount as "references" | "sources" | "characters");
        }
        setResult({
          title: rerun.stale
            ? t("compare.result.savedTitleStale", { name: rerun.name, count: restoredCount })
            : t("compare.result.savedTitle", { name: rerun.name, count: restoredCount }),
          rowLabels: buildOperandLabels(cfg.rows, codes, sources, cases, attrNames, t),
          colLabels: buildOperandLabels(cfg.columns, codes, sources, cases, attrNames, t),
          cells: rerun.recomputed.cells,
          count: rerun.recomputed.count,
          matrixId: row.item_id,
          stale: rerun.stale,
        });
        setTransposed(false);
      },
      t("compare.notice.savedLoaded"),
    );

  const openDrill = (rowIndex: number, colIndex: number) =>
    run(
      async () => {
        if (localQuarantined) return;
        if (!result?.matrixId) return;
        const seq = ++drillSeqRef.current;
        const privacyAtStart = effectivePrivacyRef.current;
        let res;
        try {
          res = await apiV1.matrixCell(result.matrixId, rowIndex, colIndex);
        } catch (e) {
          if (mountedRef.current && seq === drillSeqRef.current) quarantineLocal();
          throw e;
        }
        if (!mountedRef.current || seq !== drillSeqRef.current
            || effectivePrivacyRef.current !== privacyAtStart) return;
        setDrill(res);
        setDrillTitle(`${result.rowLabels[rowIndex]} × ${result.colLabels[colIndex]}`);
      },
    );

  const rowTotals = useMemo(() => {
    if (!result) return [];
    return result.cells.map((line) => line.reduce((n, v) => n + v, 0));
  }, [result]);
  const colTotals = useMemo(() => {
    if (!result) return [];
    if (!result.cells.length) return result?.colLabels.map(() => 0) || [];
    return result.colLabels.map((_, ci) =>
      result.cells.reduce((n, line) => n + (line[ci] ?? 0), 0));
  }, [result]);

  const formatCell = (value: number, r: number, c: number) => {
    if (pctMode === "none") return String(value);
    // Percentages follow the displayed orientation: after transpose a Row %
    // denominator is the original column total and vice versa.
    const denominator = transposed
      ? (pctMode === "row" ? colTotals[c] : rowTotals[r])
      : (pctMode === "row" ? rowTotals[r] : colTotals[c]);
    const pct = denominator ? value / denominator * 100 : 0;
    return `${value} (${pct.toFixed(1)}%)`;
  };

  const displayRows = transposed ? (result?.colLabels || []) : (result?.rowLabels || []);
  const displayCols = transposed ? (result?.rowLabels || []) : (result?.colLabels || []);

  const selectableCodes = localQuarantined ? [] : codes;
  const selectableSources = localQuarantined ? [] : sources;
  const filteredCodes = useMemo(() => {
    const q = codeFilter.trim().toLowerCase();
    if (!q) return selectableCodes;
    return selectableCodes.filter((c) =>
      `${c.name} ${c.hierarchical_name}`.toLowerCase().includes(q));
  }, [selectableCodes, codeFilter]);
  const filteredSources = useMemo(() => {
    const q = sourceFilter.trim().toLowerCase();
    if (!q) return selectableSources;
    return selectableSources.filter((s) => s.name.toLowerCase().includes(q));
  }, [selectableSources, sourceFilter]);

  const codePicker = (
    selected: string[],
    setSelected: (v: string[]) => void,
    label: string,
  ) => (
    <div className="compare-picker">
      <label className="field">
        <span>{label} ({selected.length})</span>
        <input value={codeFilter} onChange={(e) => setCodeFilter(e.target.value)}
          placeholder={t("compare.filterCodes")} />
      </label>
      <div className="check-list">
        {filteredCodes.length === 0 ? (
          <p className="muted small">{t("compare.noCodesAvailable")}</p>
        ) : filteredCodes.map((c) => (
          <label key={c.code_id} className="check-row">
            <input type="checkbox"
              checked={selected.includes(c.code_id)}
              onChange={() => toggle(selected, setSelected, c.code_id)} />
            <span>{c.hierarchical_name || c.name}</span>
          </label>
        ))}
      </div>
    </div>
  );

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h2>{t("compare.heading")}</h2>
          <p className="muted">
            {t("compare.intro")}
          </p>
        </div>
      </div>

      {localQuarantined && (
        <div className="warning-box" role="status">
          <strong>{t("compare.quarantined")}</strong>
          <div>
            <button className="btn subtle compact" disabled={busy}
              onClick={() => void loadLists()}>{t("compare.retry")}</button>
          </div>
        </div>
      )}
      {loadError && (
        <div className="warning-box" role="alert">
          <strong>{t("compare.loadError", { error: loadError })}</strong>
          <div>
            <button className="btn subtle compact" onClick={() => void loadLists()}>{t("compare.retry")}</button>
          </div>
        </div>
      )}

      <div className="card compare-builder">
        <div className="compare-modes" role="tablist" aria-label={t("compare.typeAria")}>
          {([
            ["code_attr", t("compare.mode.codeAttr")],
            ["code_code", t("compare.mode.codeCode")],
            ["code_source", t("compare.mode.codeSource")],
            ["crosstab", t("compare.mode.crosstab")],
          ] as Array<[Mode, string]>).map(([value, label]) => (
            <button key={value} role="tab" aria-selected={mode === value}
              className={`btn ${mode === value ? "primary" : "subtle"} compact`}
              disabled={busy}
              onClick={() => { setMode(value); setResult(null); setDrill(null); }}>
              {label}
            </button>
          ))}
        </div>

        {mode !== "crosstab" ? (
          <div className="compare-grid-controls">
            <div>
              {codePicker(rowCodes, setRowCodes, t("compare.rowCodes"))}
            </div>
            <div>
              {mode === "code_code" && codePicker(colCodes, setColCodes, t("compare.columnCodes"))}
              {mode === "code_attr" && (
                <div className="compare-picker">
                  <label className="field">
                    <span>{t("compare.classification")}</span>
                    <select value={attrClassId} disabled={busy}
                      onChange={(e) => { setAttrClassId(e.target.value); setAttrValues([]); }}>
                      <option value="">{t("compare.chooseClassification")}</option>
                      {Array.from(new Map(attrDefs.map((a) => [a.classification_id, a.classification_name])).entries())
                        .map(([id, name]) => (
                          <option key={id} value={id}>{name}</option>
                        ))}
                    </select>
                  </label>
                  <label className="field">
                    <span>{t("compare.attribute")}</span>
                    <select value={attrId} disabled={busy}
                      onChange={(e) => { setAttrId(e.target.value); setAttrValues([]); }}>
                      <option value="">{t("compare.chooseAttribute")}</option>
                      {classAttrs.map((a) => (
                        <option key={a.id} value={a.id}>{a.name} ({a.data_type})</option>
                      ))}
                    </select>
                  </label>
                  <div className="field">
                    <span>{t("compare.columnValues", { count: attrValues.length })}</span>
                    {observedValues.length === 0 ? (
                      <p className="muted small">{t("compare.noObservedValues")}</p>
                    ) : (
                      <div className="check-list">
                        {observedValues.map((v) => (
                          <label key={v} className="check-row">
                            <input type="checkbox"
                              checked={attrValues.includes(v)}
                              onChange={() => toggle(attrValues, setAttrValues, v)} />
                            <span>{v}</span>
                          </label>
                        ))}
                      </div>
                    )}
                  </div>
                </div>
              )}
              {mode === "code_source" && (
                <div className="compare-picker">
                  <label className="field">
                    <span>{t("compare.columnSources", { count: colSources.length })}</span>
                    <input value={sourceFilter} onChange={(e) => setSourceFilter(e.target.value)}
                      placeholder={t("compare.filterSources")} />
                  </label>
                  <div className="check-list">
                    {filteredSources.length === 0 ? (
                      <p className="muted small">{t("compare.noSourcesAvailable")}</p>
                    ) : filteredSources.map((s) => (
                      <label key={s.item_id} className="check-row">
                        <input type="checkbox"
                          checked={colSources.includes(s.item_id)}
                          onChange={() => toggle(colSources, setColSources, s.item_id)} />
                        <span>{s.name}</span>
                      </label>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </div>
        ) : (
          <div className="compare-grid-controls">
            <label className="field">
              <span>{t("compare.rowAttribute")}</span>
              <select value={rowAttrId} disabled={busy}
                onChange={(e) => setRowAttrId(e.target.value)}>
                <option value="">{t("compare.chooseAttribute")}</option>
                {attrDefs.map((a) => (
                  <option key={a.id} value={a.id}>{a.classification_name} · {a.name}</option>
                ))}
              </select>
            </label>
            <label className="field">
              <span>{t("compare.columnAttribute")}</span>
              <select value={colAttrId} disabled={busy}
                onChange={(e) => setColAttrId(e.target.value)}>
                <option value="">{t("compare.chooseAttribute")}</option>
                {attrDefs.map((a) => (
                  <option key={a.id} value={a.id}>{a.classification_name} · {a.name}</option>
                ))}
              </select>
            </label>
          </div>
        )}

        <div className="compare-actions">
          {mode !== "crosstab" && (
            <label className="field">
              <span>{t("compare.count")}</span>
              <select value={metric} disabled={busy}
                onChange={(e) => setMetric(e.target.value as typeof metric)}>
                <option value="references">{t("compare.metric.references")}</option>
                <option value="sources">{t("compare.metric.sources")}</option>
                <option value="characters">{t("compare.metric.characters")}</option>
              </select>
            </label>
          )}
          {mode !== "crosstab" && (
            <label className="field">
              <span>{t("compare.saveName")}</span>
              <input value={saveName} disabled={busy}
                onChange={(e) => setSaveName(e.target.value)}
                placeholder={t("compare.saveNamePlaceholder")} />
            </label>
          )}
          <button className="btn primary" disabled={busy}
            onClick={() => void runQuery()}>
            {t("compare.run")}
          </button>
        </div>
      </div>

      {result && (
        <div className="card compare-result">
          <div className="card-head">
            <div>
              <h3>{result.title}</h3>
              {result.stale && <p className="muted small">{t("compare.staleNote")}</p>}
            </div>
            <div className="inline-actions">
              <label className="field compact-field">
                <span>{t("compare.percentages")}</span>
                <select value={pctMode} onChange={(e) => setPctMode(e.target.value as PctMode)}>
                  <option value="none">{t("compare.pct.none")}</option>
                  <option value="col">{t("compare.pct.col")}</option>
                  <option value="row">{t("compare.pct.row")}</option>
                </select>
              </label>
              <button className="btn subtle compact" onClick={() => setTransposed((v) => !v)}>
                {transposed ? t("compare.restoreOrientation") : t("compare.transpose")}
              </button>
            </div>
          </div>
          {result.cells.length === 0 || result.rowLabels.length === 0 || result.colLabels.length === 0 ? (
            <p className="muted">{t("compare.noCells")}</p>
          ) : (
            <div className="compare-table-wrap">
              <table className="compare-table"
                aria-label={t("compare.tableAria", { title: result.title })}>
                <thead>
                  <tr>
                    <th scope="col">{t("compare.col.row")}</th>
                    {displayCols.map((label, ci) => (
                      <th key={`${label}-${ci}`} scope="col">{label}</th>
                    ))}
                    {!transposed && <th scope="col">{t("compare.col.total")}</th>}
                  </tr>
                </thead>
                <tbody>
                  {displayRows.map((rowLabel, ri) => (
                    <tr key={`${rowLabel}-${ri}`}>
                      <th scope="row">{rowLabel}</th>
                      {displayCols.map((_, ci) => {
                        const r = transposed ? ci : ri;
                        const c = transposed ? ri : ci;
                        const value = result.cells[r]?.[c] ?? 0;
                        const canDrill = Boolean(result.matrixId) && value > 0;
                        return (
                          <td key={ci} className={value > 0 ? "nonzero" : ""}>
                            {canDrill ? (
                              <button className="link-btn compare-cell-btn"
                                title={t("compare.showReferencesTitle")}
                                aria-label={t("compare.showReferencesAria", {
                                  row: transposed ? result.colLabels[ri] : result.rowLabels[ri],
                                  column: transposed ? result.rowLabels[ci] : result.colLabels[ci],
                                })}
                                onClick={() => void openDrill(r, c)}>
                                {formatCell(value, r, c)}
                              </button>
                            ) : formatCell(value, r, c)}
                          </td>
                        );
                      })}
                      {!transposed && <td className="total-cell">{rowTotals[ri] ?? 0}</td>}
                    </tr>
                  ))}
                  {!transposed && (
                    <tr className="total-row">
                      <th scope="row">{t("compare.col.total")}</th>
                      {colTotals.map((n, ci) => (
                        <td key={ci} className="total-cell">{n}</td>
                      ))}
                      <td className="total-cell">{rowTotals.reduce((n, v) => n + v, 0)}</td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          )}
          {result.matrixId && (
            <p className="muted small">
              {t("compare.savedIdNote", { id: result.matrixId })}
            </p>
          )}
          {!result.matrixId && mode !== "crosstab" && (
            <p className="muted small">
              {t("compare.saveHint")}
            </p>
          )}
        </div>
      )}

      {drill && (
        <div className="card compare-drill" role="region" aria-label={t("compare.cellRefsAria")}>
          <div className="card-head">
            <div>
              <h3>{t("compare.contributingReferences", { title: drillTitle })}</h3>
              <p className="muted small">{t("compare.referencesCount", { count: drill.contributing_references })}</p>
            </div>
            <button className="btn ghost compact" onClick={() => setDrill(null)}>{t("compare.close")}</button>
          </div>
          {drill.references.length === 0 ? (
            <p className="muted small">{t("compare.noContributingRefs")}</p>
          ) : (
            <ul className="compare-ref-list">
              {drill.references.map((ref) => (
                <li key={ref.reference_id} className="compare-ref">
                  <div>
                    <strong>{ref.code_name}</strong>
                    <span className="muted small"> · {ref.source_path || ref.source_id.slice(0, 8)}</span>
                    {ref.author_name && <span className="muted small"> · {ref.author_name}</span>}
                  </div>
                  <blockquote>{ref.coded_text}</blockquote>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}

      <div className="card compare-saved">
        <div className="card-head">
          <div>
            <h3>{t("compare.savedAnalyses")} <span className="count-pill">{saved.length}</span></h3>
            <p className="muted small">{t("compare.savedIntro")}</p>
          </div>
        </div>
        {saved.length === 0 ? (
          <p className="muted small">{t("compare.noSaved")}</p>
        ) : (
          <div className="saved-matrix-list">
            {saved.map((m) => (
              <button key={m.item_id} className="saved-matrix-item"
                disabled={busy} onClick={() => void loadSavedMatrix(m)}>
                <strong>{m.name}</strong>
                <span className="muted small">{m.matrix_type} · {m.modified_at}</span>
              </button>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
