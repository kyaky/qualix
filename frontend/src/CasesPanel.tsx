import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  apiV1,
  fetchClassificationSheet,
  saveBlobDownload,
  type AttributeDefRow,
  type CaseItemRow,
  type CaseDeletePreview,
  type CaseRecord,
  type CaseSourcesResponse,
  type CaseValueRow,
  type CasesResponse,
  type ClassificationRecord,
  type SheetImportResult,
  type SheetPreview,
  type SourceRow,
} from "./api";

interface Props {
  sources: SourceRow[];
  busy: boolean;
  active?: boolean;
  openRequest?: { caseId: string; nonce: number } | null;
  privacyRevision: number;
  knownPrivacyRevision: number;
  privacyEpoch: number;
  refreshKey: number;
  run: (fn: () => Promise<void>, ok?: string) => Promise<void>;
  onChanged: () => Promise<void>;
  onPrivacyAdopted?: (revision: number) => void;
}

function utcStamp(): string {
  return new Date(Date.now()).toISOString();
}

const DATA_TYPES = [
  ["text", "Text"],
  ["number", "Number"],
  ["date", "Date"],
  ["boolean", "Boolean"],
  ["single_select", "Single select"],
  ["multi_select", "Multi select"],
] as const;

function CaseModal({
  title,
  subtitle,
  onClose,
  children,
}: {
  title: string;
  subtitle?: string;
  onClose: () => void;
  children: ReactNode;
}) {
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    const root = dialogRef.current;
    if (!root) return;
    const focusables = () =>
      Array.from(root.querySelectorAll<HTMLElement>(
        'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [href], [tabindex]:not([tabindex="-1"])',
      )).filter((el) => el.offsetParent !== null);
    (root.querySelector<HTMLElement>(
      '[autofocus], .modal-body input:not([disabled]), .modal-body textarea:not([disabled]), .modal-body select:not([disabled])',
    ) ?? focusables()[0] ?? root).focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing || event.keyCode === 229) return;
      if (event.key === "Escape") {
        event.preventDefault();
        onCloseRef.current();
        return;
      }
      if (event.key !== "Tab") return;
      const items = focusables();
      if (items.length === 0) {
        event.preventDefault();
        root.focus();
        return;
      }
      const first = items[0];
      const last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    root.addEventListener("keydown", onKeyDown);
    return () => {
      root.removeEventListener("keydown", onKeyDown);
      previous?.focus();
    };
  }, []);
  return (
    <div
      className="modal-backdrop"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div ref={dialogRef} tabIndex={-1} className="modal" role="dialog" aria-modal="true" aria-label={title}>
        <div className="modal-head">
          <div>
            <h2>{title}</h2>
            {subtitle && <p className="muted small">{subtitle}</p>}
          </div>
          <button className="icon-btn" aria-label="Close dialog" onClick={onClose}>×</button>
        </div>
        <div className="modal-body">{children}</div>
      </div>
    </div>
  );
}

function valueText(row: CaseValueRow | undefined): string {
  if (!row) return "";
  if (row.value_text !== null && row.value_text !== undefined) return row.value_text;
  if (row.value_number !== null && row.value_number !== undefined) return String(row.value_number);
  if (row.value_date !== null && row.value_date !== undefined) return row.value_date;
  if (row.value_bool !== null && row.value_bool !== undefined) return row.value_bool ? "true" : "false";
  return "";
}

function parseValue(dataType: string, raw: string): unknown {
  const text = raw.trim();
  if (!text) return null;
  if (dataType === "number") {
    const n = Number(text);
    if (!Number.isFinite(n)) throw new Error("Enter a valid number.");
    return n;
  }
  if (dataType === "boolean") {
    if (text.toLowerCase() === "true" || text === "1") return true;
    if (text.toLowerCase() === "false" || text === "0") return false;
    throw new Error("Boolean value must be true or false.");
  }
  return text;
}

function aliasOf(item: CaseItemRow): string {
  const raw = item.props;
  let props: unknown = raw;
  if (typeof raw === "string") {
    try {
      props = JSON.parse(raw || "{}");
    } catch {
      return "";
    }
  }
  if (props && typeof props === "object") {
    const alias = (props as Record<string, unknown>).alias;
    return typeof alias === "string" ? alias : "";
  }
  return "";
}

export default function CasesPanel({ sources, busy, active = true, openRequest = null, privacyRevision, knownPrivacyRevision, privacyEpoch, refreshKey, run, onChanged, onPrivacyAdopted }: Props) {
  const [data, setData] = useState<CasesResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [sourceLinks, setSourceLinks] = useState<CaseSourcesResponse | null>(null);
  const [linksLoading, setLinksLoading] = useState(false);
  const [newCaseOpen, setNewCaseOpen] = useState(false);
  const [newName, setNewName] = useState("");
  const [newDescription, setNewDescription] = useState("");
  const [newAlias, setNewAlias] = useState("");
  const [editCaseOpen, setEditCaseOpen] = useState(false);
  const [editCaseId, setEditCaseId] = useState<string | null>(null);
  const [caseEditStartedAt, setCaseEditStartedAt] = useState("");
  const [editName, setEditName] = useState("");
  const [editDescription, setEditDescription] = useState("");
  const [editAlias, setEditAlias] = useState("");
  const [deletePreview, setDeletePreview] = useState<CaseDeletePreview | null>(null);
  const [sheetImportOpen, setSheetImportOpen] = useState(false);
  const [sheetClassId, setSheetClassId] = useState("");
  const [sheetFormat, setSheetFormat] = useState<"csv" | "tsv" | "xlsx">("csv");
  const [sheetRedaction, setSheetRedaction] = useState<"none" | "masked" | "consented">("none");
  const [sheetFile, setSheetFile] = useState<File | null>(null);
  const [sheetCreateMissing, setSheetCreateMissing] = useState(true);
  const [sheetUnknownOption, setSheetUnknownOption] = useState<"error" | "create" | "clear">("error");
  const [sheetPreview, setSheetPreview] = useState<SheetPreview | null>(null);
  const [sheetResult, setSheetResult] = useState<SheetImportResult | null>(null);
  const [sheetError, setSheetError] = useState<string | null>(null);
  const sheetInputRef = useRef<HTMLInputElement | null>(null);
  const [linkOpen, setLinkOpen] = useState(false);
  const [linkSearch, setLinkSearch] = useState("");
  const [linkSelection, setLinkSelection] = useState<string[]>([]);
  const [fromSourcesOpen, setFromSourcesOpen] = useState(false);
  const [fromSelection, setFromSelection] = useState<string[]>([]);
  const [classOpen, setClassOpen] = useState(false);
  const [className, setClassName] = useState("");
  const [classKind, setClassKind] = useState("case");
  const [attrName, setAttrName] = useState("");
  const [attrType, setAttrType] = useState("text");
  const [edits, setEdits] = useState<Record<string, string>>({});
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [localNotice, setLocalNotice] = useState<string | null>(null);
  const [linksError, setLinksError] = useState<string | null>(null);
  const [pendingCaseId, setPendingCaseId] = useState<string | null>(null);
  const [parentQuarantined, setParentQuarantined] = useState(false);
  const [editStartedAt, setEditStartedAt] = useState<Record<string, string>>({});
  const loadSeq = useRef(0);
  const linksSeq = useRef(0);
  const sheetSeqRef = useRef(0);
  const exportSeqRef = useRef(0);
  const selectedIdRef = useRef<string | null>(selectedId);
  selectedIdRef.current = selectedId;
  const lastSelectedRef = useRef<string | null>(null);
  const lastValuesRef = useRef<Record<string, string>>({});
  const effectivePrivacyRef = useRef(Math.max(privacyRevision, knownPrivacyRevision));
  const privacyRevisionRef = useRef(privacyRevision);
  privacyRevisionRef.current = privacyRevision;
  const onPrivacyAdoptedRef = useRef(onPrivacyAdopted);
  onPrivacyAdoptedRef.current = onPrivacyAdopted;
  const prevKnownRevRef = useRef(knownPrivacyRevision);
  const prevParentRevRef = useRef(privacyRevision);
  const prevEpochRef = useRef(privacyEpoch);

  const clearSensitiveState = useCallback((keepData: boolean) => {
    sheetSeqRef.current += 1;
    exportSeqRef.current += 1;
    if (!keepData) {
      setData(null);
      setSelectedId(null);
      setLoading(true);
    }
    setSourceLinks(null);
    setLinksError(null);
    setLinksLoading(false);
    setEdits({});
    setDrafts({});
    setEditStartedAt({});
    setSearch("");
    setNewCaseOpen(false);
    setNewName("");
    setNewDescription("");
    setNewAlias("");
    setEditCaseOpen(false);
    setEditCaseId(null);
    setCaseEditStartedAt("");
    setEditName("");
    setEditDescription("");
    setEditAlias("");
    setDeletePreview(null);
    setSheetImportOpen(false);
    setSheetClassId("");
    setSheetFile(null);
    if (sheetInputRef.current) sheetInputRef.current.value = "";
    setSheetPreview(null);
    setSheetResult(null);
    setSheetError(null);
    setLinkOpen(false);
    setLinkSearch("");
    setLinkSelection([]);
    setFromSourcesOpen(false);
    setFromSelection([]);
    setClassOpen(false);
    setClassName("");
    setClassKind("case");
    setAttrName("");
    setAttrType("text");
    setPendingCaseId(null);
    setLocalNotice(null);
    lastSelectedRef.current = null;
    lastValuesRef.current = {};
  }, []);

  const load = useCallback(async () => {
    const seq = ++loadSeq.current;
    setLoadError(null);
    try {
      const res = await apiV1.cases();
      // Inspect the privacy generation before sequence checks: a superseded
      // response can still reveal a newer withdrawal.
      if (typeof res.privacy_revision === "number") {
        if (res.privacy_revision < effectivePrivacyRef.current) {
          // Delayed response from an older privacy generation: never restore
          // pre-withdrawal names or values.
          return;
        }
        if (res.privacy_revision > effectivePrivacyRef.current) {
          effectivePrivacyRef.current = res.privacy_revision;
          setParentQuarantined(
            res.privacy_revision > privacyRevisionRef.current);
          linksSeq.current += 1;
          // Clear persisted records, not only drafts: a superseded request
          // must not leave pre-withdrawal case data rendered.
          clearSensitiveState(false);
          onPrivacyAdoptedRef.current?.(res.privacy_revision);
          if (seq !== loadSeq.current) {
            void load();
            return;
          }
        }
      }
      if (seq !== loadSeq.current) return;
      setData(res);
      setSelectedId((prev) => {
        if (prev && res.cases.some((c) => c.item.id === prev)) return prev;
        return res.cases[0]?.item.id ?? null;
      });
    } catch (e) {
      if (seq === loadSeq.current) {
        setLoadError(e instanceof Error ? e.message : String(e));
      }
    } finally {
      if (seq === loadSeq.current) setLoading(false);
    }
  }, [clearSensitiveState]);

  useEffect(() => {
    void load();
  }, [load, refreshKey]);

  const appliedOpenNonceRef = useRef<number | null>(null);
  useEffect(() => {
    if (!active) setPendingCaseId(null);
  }, [active]);

  useEffect(() => {
    const epochChanged = prevEpochRef.current !== privacyEpoch;
    const knownChanged = prevKnownRevRef.current !== knownPrivacyRevision;
    const parentChanged = prevParentRevRef.current !== privacyRevision;
    prevEpochRef.current = privacyEpoch;
    prevKnownRevRef.current = knownPrivacyRevision;
    prevParentRevRef.current = privacyRevision;
    if (epochChanged || (knownChanged
        && knownPrivacyRevision > effectivePrivacyRef.current)) {
      if (knownPrivacyRevision > effectivePrivacyRef.current) {
        effectivePrivacyRef.current = knownPrivacyRevision;
      }
      setParentQuarantined(effectivePrivacyRef.current > privacyRevision);
      linksSeq.current += 1;
      loadSeq.current += 1;
      clearSensitiveState(false);
      void load();
    } else if (knownChanged || parentChanged) {
      setParentQuarantined(effectivePrivacyRef.current > privacyRevision);
    }
  }, [privacyRevision, knownPrivacyRevision, privacyEpoch,
      clearSensitiveState, load]);

  const availableSources = parentQuarantined ? [] : sources;

  const loadLinks = useCallback(async (caseId: string) => {
    const seq = ++linksSeq.current;
    setLinksLoading(true);
    setLinksError(null);
    try {
      const res = await apiV1.caseSources(caseId);
      if (seq === linksSeq.current && selectedIdRef.current === caseId) {
        setSourceLinks(res);
      }
    } catch (e) {
      if (seq === linksSeq.current && selectedIdRef.current === caseId) {
        setSourceLinks(null);
        setLinksError(e instanceof Error ? e.message : String(e));
      }
    } finally {
      if (seq === linksSeq.current) setLinksLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!selectedId || !data) {
      setSourceLinks(null);
      setLinksLoading(false);
      return;
    }
    void loadLinks(selectedId);
  }, [selectedId, data, refreshKey, privacyRevision, loadLinks]);

  const selected: CaseRecord | undefined = useMemo(
    () => data?.cases.find((c) => c.item.id === selectedId),
    [data, selectedId],
  );

  useEffect(() => {
    const currentMap: Record<string, string> = {};
    selected?.values.forEach((v) => {
      currentMap[v.attribute_id] = valueText(v);
    });
    if (lastSelectedRef.current !== selectedId) {
      lastSelectedRef.current = selectedId;
      setEdits(currentMap);
      setDrafts({});
      setEditStartedAt({});
    } else {
      const previous = lastValuesRef.current;
      setEdits((prev) => {
        const next = { ...prev };
        for (const [aid, oldVal] of Object.entries(previous)) {
          if (!(aid in currentMap)) {
            if (next[aid] === undefined || next[aid] === oldVal) next[aid] = "";
          }
        }
        for (const [aid, newVal] of Object.entries(currentMap)) {
          const oldVal = previous[aid];
          const local = next[aid];
          const dirty = local !== undefined && (
            oldVal === undefined ? local !== "" : local !== oldVal);
          if (!dirty) next[aid] = newVal;
        }
        return next;
      });
    }
    lastValuesRef.current = currentMap;
  }, [selectedId, selected?.values]);

  const caseClassifications = useMemo(() => {
    if (!data || !selected) return [];
    const memberClassificationIds = new Set(
      data.classifications
        .filter((cls) => cls.members.some((m) => m.item_id === selected.item.id))
        .map((cls) => cls.item.id),
    );
    // A case may have values for attributes without explicit membership
    // (legacy data); include those classifications too.
    selected.values.forEach((v) => memberClassificationIds.add(v.classification_id));
    return data.classifications.filter((cls) =>
      cls.item.subtype !== "file" || memberClassificationIds.has(cls.item.id));
  }, [data, selected]);

  const allAttributes = useMemo(
    () => caseClassifications.flatMap((cls) => cls.attributes.map((a) => ({ cls, attr: a }))),
    [caseClassifications],
  );

  const filteredCases = useMemo(() => {
    if (!data) return [];
    const q = search.trim().toLowerCase();
    if (!q) return data.cases;
    return data.cases.filter((c) => {
      const hay = [
        c.item.name,
        aliasOf(c.item),
        c.item.description,
        ...c.values.map((v) => valueText(v)),
      ].join(" ").toLowerCase();
      return hay.includes(q);
    });
  }, [data, search]);

  const linkableSources = useMemo(() => {
    const q = linkSearch.trim().toLowerCase();
    const linked = new Set(
      (sourceLinks?.links || [])
        .filter((l) => l.link_kind === "whole")
        .map((l) => l.source_id),
    );
    return availableSources.filter((s) => {
      if (linked.has(s.item_id)) return false;
      return !q || s.name.toLowerCase().includes(q);
    });
  }, [availableSources, linkSearch, sourceLinks]);

  const reloadAll = async () => {
    await load();
    await onChanged();
  };

  const createCase = () =>
    run(
      async () => {
        if (!newName.trim()) throw new Error("Case name is required.");
        const res = await apiV1.createCase({
          name: newName.trim(),
          description: newDescription.trim(),
          alias: newAlias.trim() || null,
          expected_privacy_revision: effectivePrivacyRef.current,
          draft_started_at: utcStamp(),
        });
        setNewCaseOpen(false);
        setNewName("");
        setNewDescription("");
        setNewAlias("");
        await load();
        setSelectedId(res.item.id);
        await onChanged();
      },
      "Case created.",
    );

  const linkSources = () =>
    run(
      async () => {
        if (!selectedId || linkSelection.length === 0) {
          throw new Error("Choose at least one source to link.");
        }
        await apiV1.linkCaseSources(selectedId, linkSelection, "whole");
        setLinkOpen(false);
        setLinkSelection([]);
        setLinkSearch("");
        await reloadAll();
      },
      "Sources linked to case.",
    );

  const unlinkSource = (sourceId: string, linkId?: string) =>
    run(
      async () => {
        if (!selectedId) return;
        await apiV1.unlinkCaseSource(selectedId, sourceId, linkId);
        await reloadAll();
      },
      "Source unlinked from case.",
    );

  const createFromSources = () =>
    run(
      async () => {
        if (fromSelection.length === 0) {
          throw new Error("Choose at least one source.");
        }
        const res = await apiV1.createCasesFromSources({
          source_ids: fromSelection,
          link_kind: "whole",
          existing: "skip",
          expected_privacy_revision: effectivePrivacyRef.current,
          draft_started_at: utcStamp(),
        });
        setFromSourcesOpen(false);
        setFromSelection([]);
        setLocalNotice(
          `Created ${res.created.length} case${res.created.length === 1 ? "" : "s"}` +
          (res.skipped.length ? `; ${res.skipped.length} source${res.skipped.length === 1 ? "" : "s"} skipped (already linked).` : "."),
        );
        await load();
        await onChanged();
      },
      "Cases created from sources.",
    );

  const createClassification = () =>
    run(
      async () => {
        if (!className.trim()) throw new Error("Classification name is required.");
        const attributes = attrName.trim()
          ? [{ name: attrName.trim(), data_type: attrType }]
          : [];
        await apiV1.createClassification({
          name: className.trim(),
          kind: classKind,
          attributes,
          expected_privacy_revision: effectivePrivacyRef.current,
          draft_started_at: utcStamp(),
        });
        setClassOpen(false);
        setClassName("");
        setAttrName("");
        setAttrType("text");
        await load();
        await onChanged();
      },
      "Classification created.",
    );

  const saveValue = (attr: AttributeDefRow, rawOverride?: string) =>
    run(
      async () => {
        if (!selectedId) return;
        const raw = rawOverride !== undefined ? rawOverride : edits[attr.id] ?? "";
        let parsed: unknown;
        try {
          parsed = parseValue(attr.data_type, raw);
        } catch (e) {
          setDrafts((prev) => ({
            ...prev,
            [attr.id]: e instanceof Error ? e.message : String(e),
          }));
          throw e;
        }
        try {
          await apiV1.setAttributeValue({
            attribute_id: attr.id,
            item_id: selectedId,
            value: parsed,
            expected_privacy_revision: effectivePrivacyRef.current,
            draft_started_at: editStartedAt[attr.id] ?? utcStamp(),
          });
        } catch (e) {
          await load();
          await onChanged();
          throw e;
        }
        setDrafts((prev) => {
          const next = { ...prev };
          delete next[attr.id];
          return next;
        });
        setEditStartedAt((prev) => {
          const next = { ...prev };
          delete next[attr.id];
          return next;
        });
        await reloadAll();
      },
      "Attribute value saved.",
    );

  const openEditCase = () => {
    if (!selected) return;
    setEditCaseId(selected.item.id);
    setCaseEditStartedAt(utcStamp());
    setEditName(selected.item.name);
    setEditDescription(selected.item.description || "");
    setEditAlias(aliasOf(selected.item));
    setEditCaseOpen(true);
  };

  const saveEditCase = () =>
    run(async () => {
      if (!editCaseId) return;
      if (!editName.trim()) throw new Error("Case name is required.");
      try {
        await apiV1.updateCase(editCaseId, {
          name: editName.trim(),
          description: editDescription,
          alias: editAlias.trim() || null,
          expected_privacy_revision: effectivePrivacyRef.current,
          draft_started_at: caseEditStartedAt || utcStamp(),
        });
      } catch (e) {
        await load();
        await onChanged();
        throw e;
      }
      setEditCaseOpen(false);
      setEditCaseId(null);
      setCaseEditStartedAt("");
      await reloadAll();
    }, "Case updated.");

  const previewDeleteCase = () =>
    run(async () => {
      if (!selectedId) return;
      if (hasCaseDrafts()) {
        throw new Error("Save or discard unsaved attribute edits before deleting this case.");
      }
      const target = selectedId;
      const privacyAtStart = effectivePrivacyRef.current;
      const prev = await apiV1.caseDeletePreview(target);
      if (effectivePrivacyRef.current !== privacyAtStart
          || selectedIdRef.current !== target) return;
      setDeletePreview(prev);
    });

  useEffect(() => {
    if (!editCaseId || !data) return;
    if (!data.cases.some((c) => c.item.id === editCaseId)) {
      setEditCaseOpen(false);
      setEditCaseId(null);
      setCaseEditStartedAt("");
    }
  }, [data, editCaseId]);

  const confirmDeleteCase = () =>
    run(async () => {
      if (!deletePreview) return;
      if (!deletePreview.can_delete) throw new Error("Case deletion is blocked.");
      await apiV1.deleteItem(deletePreview.case.id);
      const removed = deletePreview.case.id;
      setDeletePreview(null);
      if (selectedId === removed) setSelectedId(null);
      await load();
      await onChanged();
    }, "Case deleted.");

  const exportSheet = () =>
    run(async () => {
      if (!sheetClassId) throw new Error("Choose a classification to export.");
      const seq = ++exportSeqRef.current;
      const generation = effectivePrivacyRef.current;
      let archive;
      try {
        archive = await fetchClassificationSheet(
          sheetClassId, sheetFormat, sheetRedaction);
      } catch (e) {
        if (seq !== exportSeqRef.current
            || generation !== effectivePrivacyRef.current) {
          throw new Error("Project privacy data changed; the export was cancelled.");
        }
        throw e;
      }
      if (seq !== exportSeqRef.current
          || generation !== effectivePrivacyRef.current) {
        throw new Error("Project privacy data changed; the export was cancelled.");
      }
      saveBlobDownload(archive.blob, archive.filename);
      setLocalNotice(`Exported ${archive.filename}.`);
    }, "Sheet exported.");

  const openSheetImport = () => {
    if (!data) return;
    const target = sheetClassId || data.classifications[0]?.item.id || "";
    setSheetClassId(target);
    setSheetFile(null);
    setSheetPreview(null);
    setSheetResult(null);
    setSheetError(null);
    if (sheetInputRef.current) sheetInputRef.current.value = "";
    setSheetImportOpen(true);
  };

  const sheetForm = (forImport: boolean) => {
    const form = new FormData();
    if (sheetFile) form.append("file", sheetFile, sheetFile.name);
    form.append("create_missing", sheetCreateMissing ? "true" : "false");
    form.append("unknown_option", sheetUnknownOption);
    if (forImport) {
      form.append("expected_privacy_revision", String(effectivePrivacyRef.current));
      form.append("draft_started_at", utcStamp());
    }
    return form;
  };

  const previewSheet = () =>
    run(async () => {
      if (!sheetClassId) throw new Error("Choose a classification.");
      if (!sheetFile) throw new Error("Choose a CSV/XLSX sheet file.");
      setSheetError(null);
      setSheetResult(null);
      const seq = ++sheetSeqRef.current;
      const generation = effectivePrivacyRef.current;
      try {
        const prev = await apiV1.classificationSheetPreview(
          sheetClassId, sheetForm(false));
        if (seq !== sheetSeqRef.current
            || generation !== effectivePrivacyRef.current) return;
        setSheetPreview(prev);
      } catch (e) {
        if (seq !== sheetSeqRef.current
            || generation !== effectivePrivacyRef.current) return;
        setSheetPreview(null);
        setSheetError(e instanceof Error ? e.message : String(e));
        throw e;
      }
    });

  const applySheet = () =>
    run(async () => {
      if (!sheetClassId) throw new Error("Choose a classification.");
      if (!sheetFile) throw new Error("Choose a CSV/XLSX sheet file.");
      if (!sheetPreview?.can_apply) throw new Error("Preview the sheet before applying.");
      setSheetError(null);
      const seq = ++sheetSeqRef.current;
      const generation = effectivePrivacyRef.current;
      try {
        const res = await apiV1.classificationSheetImport(
          sheetClassId, sheetForm(true));
        if (seq !== sheetSeqRef.current
            || generation !== effectivePrivacyRef.current) {
          await onChanged();
          return;
        }
        setSheetResult(res);
        setSheetPreview(null);
        setSheetFile(null);
        if (sheetInputRef.current) sheetInputRef.current.value = "";
        await reloadAll();
      } catch (e) {
        if (seq !== sheetSeqRef.current
            || generation !== effectivePrivacyRef.current) return;
        setSheetError(e instanceof Error ? e.message : String(e));
        throw e;
      }
    }, "Sheet imported.");

  const hasCaseDrafts = () => {
    const multiIds = new Set(
      allAttributes.filter(({ attr }) => attr.data_type === "multi_select")
        .map(({ attr }) => attr.id));
    return Object.entries(edits).some(([attrId, text]) => {
      if (multiIds.has(attrId)) return false;
      const current = selected?.values.find((v) => v.attribute_id === attrId);
      return text !== valueText(current);
    });
  };

  const guardedOpenNewCase = () => {
    if (hasCaseDrafts()) setPendingCaseId("__create__");
    else setNewCaseOpen(true);
  };

  const requestSelectCase = (id: string) => {
    if (id === selectedId) return;
    if (hasCaseDrafts()) setPendingCaseId(id);
    else setSelectedId(id);
  };

  useEffect(() => {
    if (!active || !openRequest || appliedOpenNonceRef.current === openRequest.nonce) return;
    if (!data) return;
    appliedOpenNonceRef.current = openRequest.nonce;
    if (!data.cases.some((c) => c.item.id === openRequest.caseId)) return;
    setSearch("");
    requestSelectCase(openRequest.caseId);
    // requestSelectCase intentionally closes over current draft state.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active, openRequest, data]);

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h2>Cases &amp; classifications</h2>
          <p className="muted">
            Manage participant cases, link sources and edit typed case attributes.
          </p>
        </div>
        <div className="page-actions">
          <button className="btn subtle" disabled={busy} onClick={() => setClassOpen(true)}>
            New classification
          </button>
          <button className="btn subtle" disabled={busy || !data?.classifications.length}
            onClick={() => openSheetImport()}>
            Import sheet
          </button>
          <button className="btn subtle" disabled={busy || availableSources.length === 0}
            onClick={() => { setFromSelection([]); setFromSourcesOpen(true); }}>
            Create cases from sources
          </button>
          <button className="btn primary" disabled={busy} onClick={() => guardedOpenNewCase()}>
            New case
          </button>
        </div>
      </div>

      {localNotice && (
        <div className="notice" role="status">
          <span>{localNotice}</span>
          <button className="link-btn" onClick={() => setLocalNotice(null)}>Dismiss</button>
        </div>
      )}
      {loadError && (
        <div className="warning-box" role="alert">
          <strong>Could not load cases: {loadError}</strong>
          <div><button className="btn subtle compact" onClick={() => void load()}>Retry</button></div>
        </div>
      )}

      {loading && !data ? (
        <p className="muted">Loading cases…</p>
      ) : (
        <div className="cases-layout">
          <section className="card cases-list" aria-label="Cases list">
            <div className="card-head">
              <div>
                <h3>Cases <span className="count-pill">{data?.cases.length ?? 0}</span></h3>
                <p className="muted small">Search by name, alias or attribute value.</p>
              </div>
            </div>
            <label className="field">
              <span>Search cases</span>
              <input value={search} onChange={(e) => setSearch(e.target.value)}
                placeholder="Search cases" />
            </label>
            {filteredCases.length === 0 ? (
              <p className="muted small">
                {data?.cases.length ? "No cases match this search." :
                  "No cases yet. Create one or create cases from sources."}
              </p>
            ) : (
              <div className="case-list-items">
                {filteredCases.map((c) => {
                  const alias = aliasOf(c.item);
                  return (
                    <button
                      key={c.item.id}
                      className={`case-list-item ${selectedId === c.item.id ? "active" : ""}`}
                      aria-current={selectedId === c.item.id ? "true" : undefined}
                      onClick={() => requestSelectCase(c.item.id)}
                    >
                      <strong>{c.item.name}</strong>
                      {alias && <span className="muted small"> · {alias}</span>}
                      <span className="muted small case-list-meta">
                        {c.values.length} value{c.values.length === 1 ? "" : "s"}
                      </span>
                    </button>
                  );
                })}
              </div>
            )}
            <div className="cases-class-summary">
              <span className="muted small">
                Classifications ({data?.classifications.length ?? 0})
              </span>
              {data?.classifications.length ? (
                <>
                  <select aria-label="Classification for sheet export"
                    value={sheetClassId}
                    onChange={(e) => setSheetClassId(e.target.value)}
                    disabled={busy}>
                    <option value="">Choose classification…</option>
                    {data.classifications.map((cls) => (
                      <option key={cls.item.id} value={cls.item.id}>
                        {cls.item.name}
                      </option>
                    ))}
                  </select>
                  <select aria-label="Sheet export format" value={sheetFormat}
                    onChange={(e) => setSheetFormat(e.target.value as typeof sheetFormat)}
                    disabled={busy}>
                    <option value="csv">CSV</option>
                    <option value="tsv">TSV</option>
                    <option value="xlsx">XLSX</option>
                  </select>
                  <select aria-label="Sheet export redaction" value={sheetRedaction}
                    onChange={(e) => setSheetRedaction(e.target.value as typeof sheetRedaction)}
                    disabled={busy}>
                    <option value="none">Unmasked</option>
                    <option value="masked">Masked</option>
                    <option value="consented">Consented only</option>
                  </select>
                  <button className="btn subtle compact" disabled={busy || !sheetClassId}
                    onClick={() => void exportSheet()}>Export sheet</button>
                </>
              ) : null}
              {data?.classifications.map((cls) => (
                <span key={cls.item.id} className="purpose-chip">
                  {cls.item.name} · {cls.attributes.length} attr
                </span>
              ))}
            </div>
          </section>

          <section className="card cases-detail" aria-label="Case detail">
            {!selected ? (
              <p className="muted">Select a case to view its details.</p>
            ) : (
              <>
                <div className="card-head">
                  <div>
                    <h3>{selected.item.name}</h3>
                    <p className="muted small">
                      {selected.item.hierarchical_name || selected.item.name}
                    </p>
                  </div>
                  <div className="inline-actions">
                    <button className="btn subtle compact" disabled={busy}
                      onClick={openEditCase}>Edit case</button>
                    <button className="btn ghost compact" disabled={busy}
                      onClick={() => void previewDeleteCase()}>Delete case</button>
                  </div>
                </div>
                {selected.item.description && (
                  <p className="small">{selected.item.description}</p>
                )}

                <div className="case-section">
                  <h4>Linked sources</h4>
                  {linksLoading ? (
                    <p className="muted small">Loading linked sources…</p>
                  ) : linksError ? (
                    <p className="field-error" role="alert">
                      Could not load linked sources: {linksError}{" "}
                      <button className="link-btn" disabled={busy}
                        onClick={() => { if (selectedId) void loadLinks(selectedId); }}>
                        Retry
                      </button>
                    </p>
                  ) : (sourceLinks?.links.length || sourceLinks?.legacy_links.length) ? (
                    <div className="chip-row">
                      {sourceLinks?.links.map((l) => (
                        <span key={l.id || `${l.source_id}-${l.link_kind}`} className="source-chip">
                          {l.source?.name || l.source_id.slice(0, 8)}
                          <span className="muted small"> · {l.link_kind}</span>
                          <button className="chip-remove"
                            aria-label={`Unlink source ${l.source?.name || l.source_id}`}
                            title="Unlink source (does not delete it)" disabled={busy}
                            onClick={() => void unlinkSource(l.source_id, l.id)}>×</button>
                        </span>
                      ))}
                      {sourceLinks?.legacy_links.map((l) => (
                        <span key={`legacy-${l.source_id}-${l.origin || ""}`}
                          className="source-chip">
                          {l.source?.name || l.source_id.slice(0, 8)}
                          <span className="muted small"> · legacy{l.ignored ? " (ignored)" : ""}</span>
                        </span>
                      ))}
                    </div>
                  ) : (
                    <p className="muted small">
                      No sources linked. Link sources to include their coded content in comparisons.
                    </p>
                  )}
                  <div className="inline-actions">
                    <button className="btn subtle compact" disabled={busy || availableSources.length === 0}
                      onClick={() => { setLinkSelection([]); setLinkSearch(""); setLinkOpen(true); }}>
                      Link sources
                    </button>
                  </div>
                </div>

                <div className="case-section">
                  <h4>Attribute values</h4>
                  {allAttributes.length === 0 ? (
                    <p className="muted small">
                      This case has no classified attributes yet. Create a classification and attribute, then set a value.
                    </p>
                  ) : (
                    <div className="attribute-list">
                      {allAttributes.map(({ cls, attr }) => {
                        const current = selected.values.find((v) => v.attribute_id === attr.id);
                        const draft = edits[attr.id] ?? "";
                        const multiValues = selected.values
                          .filter((v) => v.attribute_id === attr.id)
                          .slice().sort((a, b) => (a.ordinal ?? 0) - (b.ordinal ?? 0))
                          .map((v) => valueText(v)).filter(Boolean);
                        const dirty = attr.data_type !== "multi_select"
                          && draft !== valueText(current);
                        if (attr.data_type === "multi_select") {
                          return (
                            <div key={attr.id} className="attribute-row">
                              <div className="field grow">
                                <span>
                                  {attr.name}
                                  <em className="muted small"> · {cls.item.name} (multi_select)</em>
                                </span>
                                <div className="chip-row">
                                  {multiValues.length === 0 ? (
                                    <span className="muted small">Not set</span>
                                  ) : multiValues.map((mv, idx) => (
                                    <span key={`${mv}-${idx}`} className="purpose-chip">{mv}</span>
                                  ))}
                                </div>
                                <span className="muted small">
                                  Edit multiple options through classification sheet import.
                                </span>
                              </div>
                            </div>
                          );
                        }
                        return (
                          <div key={attr.id} className="attribute-row">
                            <label className="field grow">
                              <span>
                                {attr.name}
                                <em className="muted small"> · {cls.item.name} ({attr.data_type})</em>
                              </span>
                              {attr.data_type === "boolean" ? (
                                <select value={draft} disabled={busy}
                                  onChange={(e) => {
                                    setEdits((p) => ({ ...p, [attr.id]: e.target.value }));
                                    setEditStartedAt((p) => (p[attr.id] ? p : { ...p, [attr.id]: utcStamp() }));
                                  }}>
                                  <option value="">Not set</option>
                                  <option value="true">true</option>
                                  <option value="false">false</option>
                                </select>
                              ) : (
                                <input
                                  type={attr.data_type === "number" ? "number" :
                                    attr.data_type === "date" ? "date" : "text"}
                                  value={draft}
                                  disabled={busy}
                                  onChange={(e) => {
                                    setEdits((p) => ({ ...p, [attr.id]: e.target.value }));
                                    setEditStartedAt((p) => (p[attr.id] ? p : { ...p, [attr.id]: utcStamp() }));
                                  }}
                                />
                              )}
                            </label>
                            <button className="btn subtle compact" disabled={busy || !dirty}
                              onClick={() => void saveValue(attr)}>Save</button>
                            {current && (
                              <button className="btn ghost compact" disabled={busy}
                                onClick={() => {
                                  setEdits((p) => ({ ...p, [attr.id]: "" }));
                                  void saveValue(attr, "");
                                }}>Clear</button>
                            )}
                            {drafts[attr.id] && (
                              <p className="field-error" role="alert">{drafts[attr.id]}</p>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>
              </>
            )}
          </section>
        </div>
      )}

      {sheetImportOpen && (
        <CaseModal title="Import classification sheet"
          subtitle="Upload a CSV/XLSX sheet, preview mappings and validation, then apply."
          onClose={() => { if (!busy) setSheetImportOpen(false); }}>
          <div className="modal-form">
            <label className="field">
              <span>Classification</span>
              <select value={sheetClassId} disabled={busy}
                onChange={(e) => { setSheetClassId(e.target.value); setSheetPreview(null); }}>
                <option value="">Choose classification…</option>
                {data?.classifications.map((cls) => (
                  <option key={cls.item.id} value={cls.item.id}>{cls.item.name}</option>
                ))}
              </select>
            </label>
            <label className="field">
              <span>Sheet file (.csv, .tsv, .xlsx)</span>
              <input ref={sheetInputRef} type="file" accept=".csv,.tsv,.xlsx"
                disabled={busy}
                onChange={(e) => {
                  setSheetFile(e.target.files?.[0] ?? null);
                  setSheetPreview(null);
                  setSheetResult(null);
                  setSheetError(null);
                }} />
            </label>
            <label className="check-row">
              <input type="checkbox" checked={sheetCreateMissing} disabled={busy}
                onChange={(e) => { setSheetCreateMissing(e.target.checked); setSheetPreview(null); }} />
              <span>Create missing cases from unmatched names</span>
            </label>
            <label className="field">
              <span>Unknown option values</span>
              <select value={sheetUnknownOption} disabled={busy}
                onChange={(e) => {
                  setSheetUnknownOption(e.target.value as typeof sheetUnknownOption);
                  setSheetPreview(null);
                }}>
                <option value="error">Reject with validation error</option>
                <option value="create">Create new option</option>
                <option value="clear">Ignore/clear the value</option>
              </select>
            </label>
            {sheetError && <p className="field-error" role="alert">{sheetError}</p>}
            {sheetPreview && (
              <div className="warning-box" role="status">
                <strong>
                  {sheetPreview.can_apply ? "Preview ready" : "Validation errors found"}
                </strong>
                <p className="small">
                  Rows: {sheetPreview.rows} · create: {sheetPreview.create_items} ·
                  update: {sheetPreview.update_items} · values: {sheetPreview.planned_values} ·
                  new options: {sheetPreview.new_options}
                </p>
                {sheetPreview.ignored_columns.length > 0 && (
                  <p className="small">Ignored columns: {sheetPreview.ignored_columns.join(", ")}</p>
                )}
                {sheetPreview.errors.length > 0 && (
                  <ul className="small">
                    {sheetPreview.errors.slice(0, 10).map((err, idx) => (
                      <li key={idx}>Row {err.row} ({err.column}): {err.error}</li>
                    ))}
                  </ul>
                )}
              </div>
            )}
            {sheetResult && (
              <div className="notice" role="status">
                Imported {sheetResult.rows} row(s): created {sheetResult.created_items} item(s),
                updated {sheetResult.updated_items}, values {sheetResult.updated_values},
                new options {sheetResult.created_options}.
              </div>
            )}
            <div className="inline-actions">
              <button className="btn subtle" disabled={busy || !sheetClassId || !sheetFile}
                onClick={() => void previewSheet()}>Preview</button>
              <button className="btn primary"
                disabled={busy || !sheetClassId || !sheetFile || !sheetPreview?.can_apply}
                onClick={() => void applySheet()}>Apply import</button>
              <button className="btn ghost" disabled={busy}
                onClick={() => setSheetImportOpen(false)}>Close</button>
            </div>
          </div>
        </CaseModal>
      )}

      {editCaseOpen && selected && (
        <CaseModal title="Edit case" subtitle="Update case name, alias and description."
          onClose={() => { if (!busy) setEditCaseOpen(false); }}>
          <div className="modal-form">
            <label className="field">
              <span>Case name</span>
              <input value={editName} disabled={busy}
                onChange={(e) => setEditName(e.target.value)} />
            </label>
            <label className="field">
              <span>Alias (optional)</span>
              <input value={editAlias} disabled={busy}
                onChange={(e) => setEditAlias(e.target.value)} />
            </label>
            <label className="field">
              <span>Description</span>
              <textarea rows={3} value={editDescription} disabled={busy}
                onChange={(e) => setEditDescription(e.target.value)} />
            </label>
            <div className="inline-actions">
              <button className="btn primary" disabled={busy || !editName.trim()}
                onClick={() => void saveEditCase()}>Save changes</button>
              <button className="btn ghost" disabled={busy}
                onClick={() => setEditCaseOpen(false)}>Cancel</button>
            </div>
          </div>
        </CaseModal>
      )}

      {deletePreview && (
        <CaseModal title={`Delete case “${deletePreview.case.name}”?`}
          subtitle="Deletion removes the case and its classification values; it can be undone."
          onClose={() => { if (!busy) setDeletePreview(null); }}>
          <div className="modal-form">
            {deletePreview.blockers.length > 0 && (
              <div className="warning-box" role="alert">
                <strong>Deletion blocked</strong>
                <p className="small">
                  {deletePreview.blockers.includes("consent_linked_case")
                    && "This case is linked to a consent record. Withdraw the consent or unlink the case before deleting it. "}
                  {deletePreview.blockers.includes("consent_linked_source")
                    && "A source or memo in this case subtree is linked to a consent record. Withdraw the consent or unlink it before deleting."}
                </p>
              </div>
            )}
            {(
              <div className="warning-box">
                <strong>This will remove:</strong>
                <ul className="small">
                  {deletePreview.counts.child_cases > 0 && (
                    <li>{deletePreview.counts.child_cases} child case(s)</li>
                  )}
                  {deletePreview.counts.explicit_source_links > 0 && (
                    <li>{deletePreview.counts.explicit_source_links} explicit source link(s)</li>
                  )}
                  {deletePreview.counts.legacy_source_links > 0 && (
                    <li>{deletePreview.counts.legacy_source_links} legacy source link(s)</li>
                  )}
                  {deletePreview.counts.descendant_sources > 0 && (
                    <li>{deletePreview.counts.descendant_sources} descendant source/memo item(s) will be deleted</li>
                  )}
                  {deletePreview.counts.source_consent_links > 0 && (
                    <li>{deletePreview.counts.source_consent_links} source consent link(s)</li>
                  )}
                  {deletePreview.counts.consent_links > 0 && (
                    <li>{deletePreview.counts.consent_links} case consent link(s)</li>
                  )}
                  {deletePreview.counts.attribute_values > 0 && (
                    <li>{deletePreview.counts.attribute_values} attribute value(s)</li>
                  )}
                  {deletePreview.counts.classification_memberships > 0 && (
                    <li>{deletePreview.counts.classification_memberships} classification membership(s)</li>
                  )}
                  {deletePreview.counts.dataset_rows > 0 && (
                    <li>{deletePreview.counts.dataset_rows} linked dataset row(s)</li>
                  )}
                  {deletePreview.counts.framework_summaries > 0 && (
                    <li>{deletePreview.counts.framework_summaries} framework summary cell(s)</li>
                  )}
                </ul>
              </div>
            )}
            <div className="inline-actions">
              <button className="btn danger" disabled={busy || !deletePreview.can_delete}
                onClick={() => void confirmDeleteCase()}>Delete case</button>
              <button className="btn ghost" disabled={busy}
                onClick={() => setDeletePreview(null)}>Cancel</button>
            </div>
          </div>
        </CaseModal>
      )}

      {pendingCaseId && (
        <CaseModal title="Discard unsaved attribute edits?"
          subtitle="You have unsaved attribute changes in this case."
          onClose={() => setPendingCaseId(null)}>
          <div className="modal-form">
            <div className="inline-actions">
              <button className="btn danger" disabled={busy}
                onClick={() => {
                  const target = pendingCaseId;
                  setPendingCaseId(null);
                  if (target === "__create__") setNewCaseOpen(true);
                  else setSelectedId(target);
                }}>
                Discard edits</button>
              <button className="btn ghost" disabled={busy}
                onClick={() => setPendingCaseId(null)}>Cancel</button>
            </div>
          </div>
        </CaseModal>
      )}

      {newCaseOpen && (
        <CaseModal title="New case" subtitle="Cases represent participants, sites or other units of analysis."
          onClose={() => setNewCaseOpen(false)}>
          <div className="modal-form">
            <label className="field">
              <span>Case name</span>
              <input autoFocus value={newName} onChange={(e) => setNewName(e.target.value)}
                disabled={busy} />
            </label>
            <label className="field">
              <span>Alias (optional)</span>
              <input value={newAlias} onChange={(e) => setNewAlias(e.target.value)}
                disabled={busy} placeholder="Short display alias" />
            </label>
            <label className="field">
              <span>Description (optional)</span>
              <textarea rows={3} value={newDescription}
                onChange={(e) => setNewDescription(e.target.value)} disabled={busy} />
            </label>
            <div className="inline-actions">
              <button className="btn primary" disabled={busy || !newName.trim()}
                onClick={() => void createCase()}>Create case</button>
              <button className="btn ghost" disabled={busy}
                onClick={() => setNewCaseOpen(false)}>Cancel</button>
            </div>
          </div>
        </CaseModal>
      )}

      {linkOpen && selected && (
        <CaseModal title={`Link sources to ${selected.item.name}`}
          subtitle="Whole-source links are created. Span and row links can be added through the API."
          onClose={() => setLinkOpen(false)}>
          <div className="modal-form">
            <label className="field">
              <span>Filter sources</span>
              <input value={linkSearch} onChange={(e) => setLinkSearch(e.target.value)}
                placeholder="Search sources" />
            </label>
            <div className="link-list">
              {linkableSources.length === 0 ? (
                <p className="muted small">No unlinked sources match.</p>
              ) : linkableSources.map((s) => (
                <label key={s.item_id} className="check-row">
                  <input type="checkbox"
                    checked={linkSelection.includes(s.item_id)}
                    onChange={(e) => setLinkSelection((prev) =>
                      e.target.checked ? [...prev, s.item_id]
                        : prev.filter((id) => id !== s.item_id))}
                  />
                  <span>{s.name}</span>
                </label>
              ))}
            </div>
            <div className="inline-actions">
              <button className="btn primary" disabled={busy || linkSelection.length === 0}
                onClick={() => void linkSources()}>Link selected</button>
              <button className="btn ghost" disabled={busy}
                onClick={() => setLinkOpen(false)}>Cancel</button>
            </div>
          </div>
        </CaseModal>
      )}

      {fromSourcesOpen && (
        <CaseModal title="Create cases from sources"
          subtitle="One case is created per selected source and linked whole."
          onClose={() => setFromSourcesOpen(false)}>
          <div className="modal-form">
            <div className="link-list">
              {availableSources.map((s) => (
                <label key={s.item_id} className="check-row">
                  <input type="checkbox"
                    checked={fromSelection.includes(s.item_id)}
                    onChange={(e) => setFromSelection((prev) =>
                      e.target.checked ? [...prev, s.item_id]
                        : prev.filter((id) => id !== s.item_id))}
                  />
                  <span>{s.name}</span>
                </label>
              ))}
            </div>
            <div className="inline-actions">
              <button className="btn primary" disabled={busy || fromSelection.length === 0}
                onClick={() => void createFromSources()}>Create cases</button>
              <button className="btn ghost" disabled={busy}
                onClick={() => setFromSourcesOpen(false)}>Cancel</button>
            </div>
          </div>
        </CaseModal>
      )}

      {classOpen && (
        <CaseModal title="New classification"
          subtitle="Classifications group attributes for cases or files."
          onClose={() => setClassOpen(false)}>
          <div className="modal-form">
            <label className="field">
              <span>Classification name</span>
              <input autoFocus value={className}
                onChange={(e) => setClassName(e.target.value)} disabled={busy} />
            </label>
            <label className="field">
              <span>Kind</span>
              <select value={classKind} onChange={(e) => setClassKind(e.target.value)} disabled={busy}>
                <option value="case">Case classification</option>
                <option value="file">File classification</option>
              </select>
            </label>
            <label className="field">
              <span>First attribute name (optional)</span>
              <input value={attrName} onChange={(e) => setAttrName(e.target.value)} disabled={busy} />
            </label>
            <label className="field">
              <span>Attribute type</span>
              <select value={attrType} onChange={(e) => setAttrType(e.target.value)} disabled={busy}>
                {DATA_TYPES.map(([value, label]) => (
                  <option key={value} value={value}>{label}</option>
                ))}
              </select>
            </label>
            <div className="inline-actions">
              <button className="btn primary" disabled={busy || !className.trim()}
                onClick={() => void createClassification()}>Create classification</button>
              <button className="btn ghost" disabled={busy}
                onClick={() => setClassOpen(false)}>Cancel</button>
            </div>
          </div>
        </CaseModal>
      )}
    </div>
  );
}
