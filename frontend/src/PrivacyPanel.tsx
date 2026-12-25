import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ApiError,
  CONSENT_PURPOSES,
  apiV1,
  downloadSharePackage,
  type ConsentRow,
  type PiiScanResponse,
  type PrivacySettings,
  type PseudonymRow,
  type RetentionStatus,
  type SourceConsentState,
  type SourceRow,
  type TombstoneRow,
} from "./api";
import { useI18n, type MessageVars } from "./i18n";

type Translate = (key: string, vars?: MessageVars) => string;

interface Props {
  sources: SourceRow[];
  busy: boolean;
  privacyRevision?: number;
  knownPrivacyRevision?: number;
  privacyEpoch?: number;
  run: (fn: () => Promise<void>, ok?: string) => Promise<void>;
  onChanged: () => Promise<void>;
  onPrivacyInvalidated?: () => void;
}

const EMPTY_FORM = {
  code: "",
  name: "",
  contact: "",
  reference: "",
  expiry: "",
  purposes: ["analysis", "quotation", "sharing"] as string[],
  sources: [] as string[],
};

const SOURCE_STATE_KEYS: Record<string, string> = {
  consented: "privacy.state.consented",
  pending: "privacy.state.pending",
  expired: "privacy.state.expired",
  declined: "privacy.state.declined",
  not_recorded: "privacy.state.notRecorded",
};

const CONSENT_STATUS_KEYS: Record<string, string> = {
  granted: "privacy.status.granted",
  pending: "privacy.status.pending",
  declined: "privacy.status.declined",
  expired: "privacy.status.expired",
};

const PURPOSE_KEYS: Record<string, string> = {
  analysis: "privacy.purpose.analysis",
  quotation: "privacy.purpose.quotation",
  sharing: "privacy.purpose.sharing",
  ai_processing: "privacy.purpose.aiProcessing",
};

const PII_KIND_KEYS: Record<string, string> = {
  email: "privacy.piiKind.email",
  phone: "privacy.piiKind.phone",
  url: "privacy.piiKind.url",
  ip: "privacy.piiKind.ip",
  name: "privacy.piiKind.name",
};

function stateLabel(state: string, t: Translate): string {
  const key = SOURCE_STATE_KEYS[state];
  return key ? t(key) : state;
}

function consentStatusLabel(status: string, expired: boolean, t: Translate): string {
  if (expired) return t("privacy.status.expired");
  const key = CONSENT_STATUS_KEYS[status];
  return key ? t(key) : status;
}

function purposeLabel(purpose: string, t: Translate): string {
  const key = PURPOSE_KEYS[purpose];
  return key ? t(key) : purpose.replace("_", " ");
}

function piiKindLabel(kind: string, t: Translate): string {
  const key = PII_KIND_KEYS[kind];
  return key ? t(key) : kind;
}

function PanelModal({
  title,
  subtitle,
  onClose,
  children,
}: {
  title: string;
  subtitle?: string;
  onClose: () => void;
  children: React.ReactNode;
}) {
  const { t } = useI18n();
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    const root = dialogRef.current;
    const focusables = () =>
      Array.from(
        root?.querySelectorAll<HTMLElement>(
          'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [href], [tabindex]:not([tabindex="-1"])',
        ) ?? [],
      ).filter((el) => el.offsetParent !== null);
    // Initialise focus only once per open: onClose lives in a ref so typing
    // in a form field never re-runs this effect and steals focus.
    const initial = root?.querySelector<HTMLElement>(
      ".modal-body input:not([disabled]), .modal-body textarea:not([disabled]), .modal-body select:not([disabled])",
    ) ?? focusables()[0] ?? root;
    initial?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Escape") {
        e.preventDefault();
        onCloseRef.current();
        return;
      }
      if (e.key !== "Tab") return;
      const items = focusables();
      if (items.length === 0) {
        e.preventDefault();
        root?.focus();
        return;
      }
      const first = items[0];
      const last = items[items.length - 1];
      const active = document.activeElement as HTMLElement | null;
      if (!active || !items.includes(active)) {
        e.preventDefault();
        (e.shiftKey ? last : first).focus();
        return;
      }
      if (e.shiftKey && active === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && active === last) {
        e.preventDefault();
        first.focus();
      }
    };
    root?.addEventListener("keydown", onKey);
    return () => {
      root?.removeEventListener("keydown", onKey);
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
          <button className="icon-btn" aria-label={t("privacy.modal.closeAria")} onClick={onClose}>
            ✕
          </button>
        </div>
        <div className="modal-body">{children}</div>
      </div>
    </div>
  );
}

export default function PrivacyPanel({
  sources, busy, privacyRevision = 0, knownPrivacyRevision = 0, privacyEpoch = 0,
  run, onChanged, onPrivacyInvalidated,
}: Props) {
  const { t } = useI18n();
  const [consents, setConsents] = useState<ConsentRow[]>([]);
  const [states, setStates] = useState<SourceConsentState[]>([]);
  const [tombstones, setTombstones] = useState<TombstoneRow[]>([]);
  const [pseudonyms, setPseudonyms] = useState<PseudonymRow[]>([]);
  const [settings, setSettings] = useState<PrivacySettings | null>(null);
  const [retention, setRetention] = useState<RetentionStatus | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [newOpen, setNewOpen] = useState(false);
  const [form, setForm] = useState({ ...EMPTY_FORM, purposes: [...EMPTY_FORM.purposes] });
  const [withdrawTarget, setWithdrawTarget] = useState<ConsentRow | null>(null);
  const [withdrawError, setWithdrawError] = useState<string | null>(null);
  const [withdrawReason, setWithdrawReason] = useState("");
  const [withdrawPurgeMemos, setWithdrawPurgeMemos] = useState(false);
  const [withdrawRedactResidual, setWithdrawRedactResidual] = useState(false);
  const [withdrawWarning, setWithdrawWarning] = useState<string | null>(null);
  const [lastResidual, setLastResidual] = useState<{
    total: number;
    containers: Record<string, number>;
  } | null>(null);
  const [linkOpenId, setLinkOpenId] = useState<string | null>(null);
  const [linkSelection, setLinkSelection] = useState<string[]>([]);
  const [scan, setScan] = useState<PiiScanResponse | null>(null);
  const [scanLabel, setScanLabel] = useState("");
  const [retentionInput, setRetentionInput] = useState("");
  const [aiConsent, setAiConsent] = useState(false);
  const [shareRedaction, setShareRedaction] = useState<"none" | "masked" | "consented">("masked");

  const loadSeqRef = useRef(0);
  const ownWithdrawalRef = useRef(false);

  const clearLocalSensitive = useCallback(() => {
    // Quarantine cached consent identities/details and pending withdrawals so
    // a privacy invalidation (epoch bump) never leaves them on screen even
    // when the follow-up reload fails.
    loadSeqRef.current += 1;
    setConsents([]);
    setStates([]);
    setTombstones([]);
    setPseudonyms([]);
    setRetention(null);
    setWithdrawTarget(null);
    setWithdrawError(null);
    setWithdrawReason("");
    setWithdrawPurgeMemos(false);
    setWithdrawRedactResidual(false);
    setWithdrawWarning(null);
    setLastResidual(null);
    setLinkOpenId(null);
    setLinkSelection([]);
    setScan(null);
    setScanLabel("");
    setForm({ ...EMPTY_FORM, purposes: [...EMPTY_FORM.purposes] });
  }, []);

  const prevPrivacyRef = useRef<{ rev?: number; known?: number; epoch?: number }>({});
  useEffect(() => {
    const prev = prevPrivacyRef.current;
    prevPrivacyRef.current = {
      rev: privacyRevision, known: knownPrivacyRevision, epoch: privacyEpoch,
    };
    const changed = (prev.rev !== undefined && prev.rev !== privacyRevision)
      || (prev.known !== undefined && prev.known !== knownPrivacyRevision)
      || (prev.epoch !== undefined && prev.epoch !== privacyEpoch);
    if (!changed) return;
    // This component's own withdrawal flow invalidates and reloads the panel
    // itself; let the fresh results (remaining consents, tombstones, residual
    // warnings) survive the epoch bump.
    if (ownWithdrawalRef.current) return;
    clearLocalSensitive();
  }, [privacyRevision, knownPrivacyRevision, privacyEpoch, clearLocalSensitive]);

  const loadPrivacy = useCallback(async () => {
    const seq = ++loadSeqRef.current;
    setLoadError(null);
    try {
      const [c, st, tb, pm, ps] = await Promise.all([
        apiV1.privacyConsents(),
        apiV1.privacySourceStates(),
        apiV1.privacyTombstones(),
        apiV1.privacyPseudonyms(),
        apiV1.privacySettings(),
      ]);
      if (seq !== loadSeqRef.current) return;
      setConsents(c.consents);
      setStates(st.sources);
      setTombstones(tb.tombstones);
      setPseudonyms(pm.sources);
      setSettings(ps.settings);
      setRetention(ps.retention);
      setRetentionInput(ps.settings.retention_days === null ? "" : String(ps.settings.retention_days));
      setAiConsent(ps.settings.require_consent_for_ai);
      const liveSourceIds = new Set(st.sources.map((row) => row.source_id));
      setForm((prev) => ({
        ...prev,
        sources: prev.sources.filter((id) => liveSourceIds.has(id)),
      }));
      setLinkSelection((prev) => prev.filter((id) => liveSourceIds.has(id)));
      setWithdrawTarget((prev) => {
        if (!prev) return prev;
        const fresh = c.consents.find((row) => row.id === prev.id);
        return fresh ?? null;
      });
    } catch (e) {
      if (seq === loadSeqRef.current) {
        setLoadError(e instanceof Error ? e.message : String(e));
        throw e;
      }
      return;
    } finally {
      if (seq === loadSeqRef.current) setLoaded(true);
    }
  }, []);

  useEffect(() => {
    void loadPrivacy().catch(() => undefined);
  }, [loadPrivacy, privacyRevision, knownPrivacyRevision, privacyEpoch]);

  const reload = async () => {
    await loadPrivacy();
    await onChanged();
  };

  const sourceName = useMemo(() => {
    const map = new Map<string, string>();
    sources.forEach((s) => map.set(s.item_id, s.name));
    states.forEach((s) => map.set(s.source_id, s.name));
    return map;
  }, [sources, states]);

  const linkedIds = useMemo(() => {
    const set = new Set<string>();
    consents.forEach((c) => c.source_ids.forEach((id) => set.add(id)));
    pseudonyms.forEach((p) => p.consent_id && set.add(p.source_id));
    return set;
  }, [consents, pseudonyms]);

  const unlinkedSourcesFor = (consent: ConsentRow) => {
    const linked = new Set(consent.source_ids);
    return states.filter((s) => !linked.has(s.source_id));
  };

  const createConsent = () =>
    run(
      async () => {
        if (!form.code.trim()) throw new Error(t("privacy.error.codeRequired"));
        if (form.purposes.length === 0) throw new Error(t("privacy.error.purposeRequired"));
        const body: Record<string, unknown> = {
          participant_code: form.code.trim(),
          participant_name: form.name.trim(),
          contact: form.contact.trim(),
          consent_reference: form.reference.trim(),
          purposes: form.purposes,
          source_ids: form.sources.filter((id) =>
            states.some((row) => row.source_id === id),
          ),
        };
        if (form.expiry) body.expires_at = `${form.expiry}T23:59:59Z`;
        await apiV1.privacyCreateConsent(body);
        setForm({ ...EMPTY_FORM, purposes: [...EMPTY_FORM.purposes] });
        setNewOpen(false);
        await reload();
      },
      t("privacy.notice.consentCreated"),
    );

  const withdrawConsent = () =>
    run(
      async () => {
        if (!withdrawTarget) return;
        setWithdrawError(null);
        setWithdrawWarning(null);
        // ALWAYS send the exact linked-source snapshot the confirmation
        // displayed — including an empty list.  Omitting it on a zero-link
        // consent lets the server purge every source linked concurrently
        // from another client (irreversible deletion absent from the UI).
        const body: Record<string, unknown> = {
          reason: withdrawReason.trim(),
          expected_source_ids: [...withdrawTarget.source_ids],
          expected_case_ids: [...(withdrawTarget.case_ids || [])],
        };
        // Full consent withdrawal: omit source_ids so the backend also purges
        // explicitly linked cases and removes the consent record.  The
        // expected_* snapshots still reject concurrent link changes with 409.
        if (withdrawTarget.source_ids.length > 0) {
          // intentionally no source_ids: full withdrawal semantics
        }
        if (withdrawPurgeMemos) body.purge_unlinked_memos = true;
        if (withdrawRedactResidual) body.redact_residual = true;
        let res: Awaited<ReturnType<typeof apiV1.privacyWithdrawConsent>>;
        try {
          res = await apiV1.privacyWithdrawConsent(withdrawTarget.id, body);
        } catch (e) {
          if (e instanceof ApiError && e.status === 409) {
            // Links changed after the confirmation was opened: keep the
            // dialog open, refresh the consent snapshot and show the error so
            // the user can review the updated linked sources before retrying.
            try {
              await loadPrivacy();
            } catch {
              // keep the local error visible even if the reload fails
            }
            const conflictMessage = t("privacy.error.linkedSourcesChanged");
            setWithdrawError(conflictMessage);
            // Rethrow so the shared runner reports an error instead of a
            // success toast for a refused (409) withdrawal.
            throw new Error(conflictMessage);
          }
          throw e;
        }
        // Invalidate cached workspaces immediately: a later refresh failure
        // must not leave pre-withdrawal drafts or names on screen.
        ownWithdrawalRef.current = true;
        onPrivacyInvalidated?.();
        setWithdrawTarget(null);
        setWithdrawError(null);
        setWithdrawReason("");
        setWithdrawPurgeMemos(false);
        setWithdrawRedactResidual(false);
        setScan(null);
        const residualState = res.residual_pii && res.residual_pii.total > 0
          ? { total: res.residual_pii.total,
              containers: res.residual_pii.containers || {} }
          : null;
        const cleanupWarning = !res.vacuumed
          ? t("privacy.warning.cleanupPending", {
              detail: res.maintenance_error || t("privacy.warning.walBusy"),
            })
          : null;
        try {
          await reload();
        } catch (e) {
          // Local caches were cleared by the epoch invalidation above; still
          // keep the actionable withdrawal warnings visible and report the
          // reload failure without rolling back the withdrawal.
          ownWithdrawalRef.current = false;
          clearLocalSensitive();
          if (cleanupWarning) setWithdrawWarning(cleanupWarning);
          if (residualState) setLastResidual(residualState);
          throw e;
        }
        ownWithdrawalRef.current = false;
        // Set the residual warning AFTER the invalidation-driven reload so the
        // privacy-change reset effect cannot immediately clear it.
        setLastResidual(residualState);
        setWithdrawWarning(cleanupWarning);
      },
      t("privacy.notice.consentWithdrawn"),
    );

  const toggleStatus = (consent: ConsentRow) =>
    run(
      async () => {
        const next = consent.status === "granted" ? "pending" : "granted";
        await apiV1.privacyUpdateConsent(consent.id, { status: next });
        await reload();
      },
      t("privacy.notice.statusUpdated"),
    );

  const unlink = (consent: ConsentRow, sourceId: string) =>
    run(
      async () => {
        await apiV1.privacyUnlinkSource(consent.id, sourceId);
        await reload();
      },
      t("privacy.notice.sourceUnlinked"),
    );

  const unlinkCase = (consent: ConsentRow, caseId: string) =>
    run(
      async () => {
        await apiV1.privacyUnlinkCase(consent.id, caseId);
        await reload();
      },
      t("privacy.notice.caseUnlinked"),
    );

  const linkSelected = (consent: ConsentRow) =>
    run(
      async () => {
        if (linkSelection.length === 0) throw new Error(t("privacy.error.chooseSource"));
        await apiV1.privacyLinkSources(consent.id, linkSelection);
        setLinkOpenId(null);
        setLinkSelection([]);
        await reload();
      },
      t("privacy.notice.sourcesLinked"),
    );

  const runScan = (sourceId: string, scope: "content" | "all" = "content") =>
    run(
      async () => {
        const result = await apiV1.privacyScanPii(sourceId || undefined, scope);
        setScan(result);
        setScanLabel(sourceId
          ? sourceName.get(sourceId) || t("privacy.sourceFallback")
          : scope === "all"
            ? t("privacy.scan.label.allText")
            : t("privacy.scan.label.default"));
      },
      t("privacy.notice.scanComplete"),
    );

  const retryVacuum = () =>
    run(
      async () => {
        const res = await apiV1.privacyRetryVacuum();
        await reload();
        if (res.pending > 0) {
          throw new Error(t("privacy.error.vacuumPending", { count: res.pending }));
        }
      },
      t("privacy.notice.cleanupCompleted"),
    );

  const saveSettings = () =>
    run(
      async () => {
        let days: number | null = null;
        if (retentionInput.trim() !== "") {
          const parsed = Number(retentionInput);
          if (!Number.isInteger(parsed) || parsed < 1 || parsed > 36500) {
            throw new Error(t("privacy.error.retentionRange"));
          }
          days = parsed;
        }
        await apiV1.privacyUpdateSettings({
          retention_days: days,
          require_consent_for_ai: aiConsent,
        });
        await reload();
      },
      t("privacy.notice.settingsSaved"),
    );

  const togglePurpose = (purpose: string) => {
    setForm((prev) => ({
      ...prev,
      purposes: prev.purposes.includes(purpose)
        ? prev.purposes.filter((p) => p !== purpose)
        : [...prev.purposes, purpose],
    }));
  };

  const scannedItems = scan ? (scan.items_scanned ?? scan.sources_scanned) : 0;
  const scanSummary = scan ? t("privacy.scan.summary", {
    findings: t(
      scan.total === 1 ? "privacy.scan.findings.one" : "privacy.scan.findings.other",
      { count: scan.total },
    ),
    items: t(
      scannedItems === 1 ? "privacy.scan.items.one" : "privacy.scan.items.other",
      { count: scannedItems },
    ),
    breakdown: scan.memos_scanned !== undefined
      ? t("privacy.scan.breakdown", {
          sources: scan.sources_scanned,
          memos: scan.memos_scanned,
          annotations: scan.annotations_scanned ?? 0,
        })
      : "",
    truncated: scan.truncated
      ? t("privacy.scan.truncated", {
          shown: scan.returned ?? scan.findings.length,
          total: scan.total,
        })
      : "",
    neverStored: t("privacy.scan.neverStored"),
  }) : "";

  return (
    <div className="page privacy-page">
      <div className="page-head">
        <div>
          <h2>{t("privacy.heading")}</h2>
          <p className="muted">{t("privacy.intro")}</p>
        </div>
        <div className="page-actions">
          <button className="btn ghost" disabled={busy} onClick={() => void run(async () => { await loadPrivacy(); }, t("privacy.notice.refreshed"))}>
            {t("privacy.refresh")}
          </button>
          <button className="btn primary" disabled={busy} onClick={() => setNewOpen(true)}>
            {t("privacy.newConsent")}
          </button>
        </div>
      </div>

      {loadError && (
        <div className="card privacy-error" role="alert">
          {t("privacy.loadError", { error: loadError })}{" "}
          <button className="link-btn" onClick={() => void loadPrivacy()}>{t("privacy.retry")}</button>
        </div>
      )}

      <section className="privacy-section">
        <div className="section-head">
          <h3>{t("privacy.records.heading")} <span className="count-pill">{consents.length}</span></h3>
          <p className="muted small">{t("privacy.records.desc")}</p>
        </div>
        {loaded && consents.length === 0 ? (
          <div className="card privacy-empty">
            <strong>{t("privacy.records.emptyTitle")}</strong>
            <p className="muted small">
              {t("privacy.records.emptyBodyPrefix")}{" "}
              <code>redaction: consented</code>{" "}
              {t("privacy.records.emptyBodySuffix")}
            </p>
          </div>
        ) : (
          <div className="consent-grid">
            {consents.map((c) => (
              <article key={c.id} className={`card consent-card ${c.active ? "" : "inactive"}`}>
                <div className="consent-head">
                  <div>
                    <strong className="consent-code">{c.participant_code}</strong>
                    {c.participant_name && <span className="consent-name">{c.participant_name}</span>}
                  </div>
                  <span className={`badge consent-${c.expired ? "expired" : c.active ? "granted" : c.status}`}>
                    {consentStatusLabel(c.status, c.expired, t)}
                  </span>
                </div>
                {c.contact && <p className="muted small">{t("privacy.contact", { contact: c.contact })}</p>}
                <div className="chip-row">
                  {c.purposes.map((p) => (
                    <span key={p} className="purpose-chip">{purposeLabel(p, t)}</span>
                  ))}
                </div>
                <dl className="consent-meta">
                  {c.consent_reference && (<><dt>{t("privacy.meta.reference")}</dt><dd>{c.consent_reference}</dd></>)}
                  <dt>{t("privacy.meta.granted")}</dt><dd>{c.granted_at || "-"}</dd>
                  <dt>{t("privacy.meta.expires")}</dt><dd>{c.expires_at || t("privacy.meta.noExpiry")}</dd>
                  {c.notes && (<><dt>{t("privacy.meta.notes")}</dt><dd>{c.notes}</dd></>)}
                </dl>
                <div className="consent-sources">
                  <span className="muted small">{t("privacy.linkedSourcesCount", { count: c.source_ids.length })}</span>
                  {c.source_ids.length === 0 ? (
                    <span className="muted small">{t("privacy.none")}</span>
                  ) : (
                    <div className="chip-row">
                      {c.source_ids.map((sid) => (
                        <span key={sid} className="source-chip">
                          {sourceName.get(sid) || sid.slice(0, 8)}
                          <button
                            className="chip-remove"
                            aria-label={t("privacy.unlinkSourceAria")}
                            title={t("privacy.unlinkSourceTitle")}
                            disabled={busy}
                            onClick={() => void unlink(c, sid)}
                          >
                            ×
                          </button>
                        </span>
                      ))}
                    </div>
                  )}
                  <span className="muted small">
                    {t("privacy.linkedCasesCount", { count: (c.case_ids || []).length })}
                  </span>
                  {(c.case_ids || []).length === 0 ? (
                    <span className="muted small">{t("privacy.none")}</span>
                  ) : (
                    <div className="chip-row">
                      {(c.cases || []).map((row) => (
                        <span key={row.case_id} className="source-chip">
                          {row.case_name}
                          <button
                            className="chip-remove"
                            aria-label={t("privacy.unlinkCaseAria")}
                            title={t("privacy.unlinkCaseTitle")}
                            disabled={busy}
                            onClick={() => void unlinkCase(c, row.case_id)}
                          >
                            ×
                          </button>
                        </span>
                      ))}
                    </div>
                  )}
                  {linkOpenId === c.id ? (
                    <div className="link-sources">
                      {unlinkedSourcesFor(c).length === 0 ? (
                        <span className="muted small">{t("privacy.allSourcesLinked")}</span>
                      ) : (
                        <div className="link-list">
                          {unlinkedSourcesFor(c).map((s) => (
                            <label key={s.source_id} className="check-row">
                              <input
                                type="checkbox"
                                checked={linkSelection.includes(s.source_id)}
                                onChange={(e) =>
                                  setLinkSelection((prev) =>
                                    e.target.checked
                                      ? [...prev, s.source_id]
                                      : prev.filter((id) => id !== s.source_id),
                                  )
                                }
                              />
                              <span>{s.name}</span>
                            </label>
                          ))}
                        </div>
                      )}
                      <div className="inline-actions">
                        <button
                          className="btn subtle compact"
                          disabled={busy || linkSelection.length === 0}
                          onClick={() => void linkSelected(c)}
                        >
                          {t("privacy.linkSelected")}
                        </button>
                        <button
                          className="btn ghost compact"
                          onClick={() => {
                            setLinkOpenId(null);
                            setLinkSelection([]);
                          }}
                        >
                          {t("privacy.cancel")}
                        </button>
                      </div>
                    </div>
                  ) : (
                    <button
                      className="link-btn small-link"
                      disabled={busy}
                      onClick={() => {
                        setLinkOpenId(c.id);
                        setLinkSelection([]);
                      }}
                    >
                      {t("privacy.linkSources")}
                    </button>
                  )}
                </div>
                <div className="consent-actions">
                  <button className="btn subtle compact" disabled={busy} onClick={() => void toggleStatus(c)}>
                    {c.status === "granted" ? t("privacy.pauseConsent") : t("privacy.grantConsent")}
                  </button>
                  <button
                    className="btn danger compact"
                    disabled={busy}
                    onClick={() => {
                      setWithdrawReason("");
                      setWithdrawPurgeMemos(false);
                      setWithdrawRedactResidual(false);
                      setWithdrawError(null);
                      setWithdrawTarget(c);
                    }}
                  >
                    {t("privacy.withdrawAction")}
                  </button>
                </div>
              </article>
            ))}
          </div>
        )}
      </section>

      <section className="privacy-section">
        <div className="section-head">
          <h3>{t("privacy.states.heading")} <span className="count-pill">{states.length}</span></h3>
          <div className="row tight">
            <button className="btn subtle compact" disabled={busy || states.length === 0} onClick={() => void runScan("")}>
              {t("privacy.scan.sourcesMemos")}
            </button>
            <button className="btn subtle compact" disabled={busy} onClick={() => void runScan("", "all")}>
              {t("privacy.scan.allText")}
            </button>
          </div>
        </div>
        <div className="card table-card">
          <table>
            <thead>
              <tr>
                <th>{t("privacy.table.source")}</th>
                <th>{t("privacy.table.state")}</th>
                <th>{t("privacy.table.purposes")}</th>
                <th>{t("privacy.table.pseudonym")}</th>
                <th></th>
              </tr>
            </thead>
            <tbody>
              {states.map((s) => {
                const pseudo = pseudonyms.find((p) => p.source_id === s.source_id)?.pseudonym;
                return (
                  <tr key={s.source_id}>
                    <td><strong>{s.name}</strong></td>
                    <td>
                      <span className={`badge state-${s.state}`}>{stateLabel(s.state, t)}</span>
                    </td>
                    <td className="small">{s.purposes.length ? s.purposes.map((p) => purposeLabel(p, t)).join(", ") : "-"}</td>
                    <td className="mono small">{pseudo || "-"}</td>
                    <td>
                      <button className="btn ghost compact" disabled={busy} onClick={() => void runScan(s.source_id)}>
                        {t("privacy.scan.pii")}
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          {loaded && states.length === 0 && <p className="muted pad">{t("privacy.states.empty")}</p>}
        </div>
        {scan && (
          <div className="card scan-card" role="status">
            <div className="scan-head">
              <div>
                <strong>{t("privacy.scan.heading", { label: scanLabel })}</strong>
                <p className="muted small">
                  {scanSummary}
                </p>
              </div>
              <button className="icon-btn" aria-label={t("privacy.scan.closeAria")} onClick={() => setScan(null)}>✕</button>
            </div>
            <div className="chip-row">
              {Object.entries(scan.counts).map(([kind, n]) => (
                <span key={kind} className={`pii-chip pii-${kind}`}>{piiKindLabel(kind, t)}: {n}</span>
              ))}
            </div>
            {scan.findings.length === 0 ? (
              <p className="muted small">{t("privacy.scan.noFindings")}</p>
            ) : (
              <div className="scan-findings">
                {scan.findings.slice(0, 100).map((f, i) => (
                  <div key={`${f.source_id}-${f.start}-${i}`} className="finding-row">
                    <span className={`pii-chip pii-${f.kind}`}>{piiKindLabel(f.kind, t)}</span>
                    <code>{f.text}</code>
                    <span className="muted small">
                      {f.item_type || t("privacy.sourceFallback")}{f.field ? `.${f.field}` : ""} · {f.item_name || f.source_name} · {t("privacy.scan.offset", { start: f.start, end: f.end })} · {f.origin} · {t("privacy.scan.confidence", { percent: Math.round(f.confidence * 100) })}
                    </span>
                  </div>
                ))}
                {scan.findings.length > 100 && (
                  <p className="muted small">{t("privacy.scan.showingFirst", { count: scan.findings.length })}</p>
                )}
              </div>
            )}
          </div>
        )}
        {withdrawWarning && (
          <div className="warning-box" role="alert">
            <strong>{withdrawWarning}</strong>
          </div>
        )}
        {lastResidual && (
          <div className="warning-box" role="alert">
            <strong>{t(
              lastResidual.total === 1
                ? "privacy.warning.residualTitle.one"
                : "privacy.warning.residualTitle.other",
              { count: lastResidual.total },
            )}</strong>
            <p className="small">
              {t("privacy.warning.residualBody", {
                stores: Object.entries(lastResidual.containers)
                  .map(([k, n]) => `${k}: ${n}`).join(", ") || "-",
              })}
            </p>
          </div>
        )}
      </section>

      <div className="privacy-two">
        <section className="card privacy-settings">
          <h3>{t("privacy.settings.heading")}</h3>
          <label className="check-row">
            <input type="checkbox" checked={aiConsent} disabled={settings === null} onChange={(e) => setAiConsent(e.target.checked)} />
            <span>{t("privacy.settings.aiConsentPrefix")} <code>ai_processing</code>{t("privacy.settings.aiConsentSuffix")}</span>
          </label>
          <label className="field">
            <span>{t("privacy.settings.retentionLabel")}</span>
            <input
              type="number"
              min={1}
              max={36500}
              placeholder={t("privacy.settings.retentionPlaceholder")}
              value={retentionInput}
              disabled={settings === null}
              onChange={(e) => setRetentionInput(e.target.value)}
            />
          </label>
          <p className="muted small">
            {t("privacy.settings.retentionHelp")}
          </p>
          {retention && (
            <p className="muted small">
              {t("privacy.settings.dueLabel")} <strong>{retention.due_count}</strong>{" "}
              {t(retention.due_count === 1 ? "privacy.settings.sourceOne" : "privacy.settings.sourceMany")}
              {retention.expired_consents.length > 0 && (
                <> · {t("privacy.settings.expiredLabel")} <strong>{retention.expired_consents.length}</strong></>
              )}
              {retention.due_sources.length > 0 && (
                <> ({retention.due_sources.slice(0, 3).map((d) => d.name).join(", ")}{retention.due_sources.length > 3 ? "…" : ""})</>
              )}
            </p>
          )}
          <button
            className="btn primary compact"
            disabled={busy || settings === null}
            onClick={() => void saveSettings()}
          >
            {t("privacy.settings.save")}
          </button>
          {settings === null && (
            <span className="muted small">{t("privacy.settings.unavailable")}</span>
          )}
        </section>

        <section className="card privacy-map">
          <h3>{t("privacy.pseudonym.heading")}</h3>
          <p className="muted small">
            {t("privacy.pseudonym.descPrefix")}{" "}
            <code>S01…</code>{" "}
            {t("privacy.pseudonym.descSuffix")}
          </p>
          <div className="inline-actions">
            <a className="btn subtle compact" href={apiV1.privacyPseudonymUrl("csv")} download="qualix-pseudonym-map.csv">
              {t("privacy.pseudonym.downloadCsv")}
            </a>
            <a className="btn subtle compact" href={apiV1.privacyPseudonymUrl("json")} download="qualix-pseudonym-map.json">
              {t("privacy.pseudonym.downloadJson")}
            </a>
          </div>
          <p className="muted small">{t(
            pseudonyms.length === 1 ? "privacy.pseudonym.count.one" : "privacy.pseudonym.count.other",
            { count: pseudonyms.length },
          )}</p>
        </section>
      </div>

      <section className="privacy-section">
        <div className="section-head">
          <h3>{t("privacy.tombstones.heading")} <span className="count-pill">{tombstones.length}</span></h3>
          <p className="muted small">
            {t("privacy.tombstones.desc")}
          </p>
        </div>
        {tombstones.length === 0 ? (
          <div className="card privacy-empty">
            <span className="muted small">{t("privacy.tombstones.empty")}</span>
          </div>
        ) : (
          <div className="tombstone-list">
            {tombstones.map((tomb) => (
              <div key={tomb.id} className="card tombstone-card">
                <div className="tombstone-head">
                  <div>
                    <strong>{tomb.participant_code || t("privacy.tombstones.directWithdrawal")}</strong>
                    <span className="muted small"> · {tomb.purged_at}</span>
                  </div>
                  <span className={`badge ${tomb.vacuumed ? "consent-granted" : "consent-pending"}`}>
                    {tomb.vacuumed ? t("privacy.tombstones.cleanupDone") : t("privacy.tombstones.cleanupPending")}
                  </span>
                </div>
                {typeof tomb.removed_counts.shared_with_tombstone === "string" ? (
                  <p className="muted small">
                    {t(
                      (tomb.removed_counts.sources ?? 0) === 1
                        ? "privacy.tombstones.sharedScope.one"
                        : "privacy.tombstones.sharedScope.other",
                      {
                        scope: tomb.purge_scope,
                        sources: tomb.removed_counts.sources ?? 0,
                      },
                    )}
                    {tomb.reason ? ` · ${t("privacy.tombstones.reason", { reason: tomb.reason })}` : ""}
                  </p>
                ) : (
                  <p className="muted small">
                    {t("privacy.tombstones.fullScope", {
                      scope: tomb.purge_scope,
                      sources: tomb.removed_counts.sources ?? 0,
                      memos: tomb.removed_counts.memos ?? 0,
                      references: tomb.removed_counts.coding_references ?? 0,
                      auditEvents: tomb.removed_counts.audit_events_redacted ?? 0,
                    })}
                    {tomb.reason ? ` · ${t("privacy.tombstones.reason", { reason: tomb.reason })}` : ""}
                  </p>
                )}
                {!tomb.vacuumed && (
                  <div className="inline-actions">
                    {tomb.maintenance_error && <span className="error-text small">{tomb.maintenance_error}</span>}
                    <button className="btn subtle compact" disabled={busy} onClick={() => void retryVacuum()}>
                      {t("privacy.tombstones.retryCleanup")}
                    </button>
                  </div>
                )}
              </div>
            ))}
          </div>
        )}
      </section>

      <section className="privacy-section">
        <div className="section-head">
          <h3>{t("privacy.share.heading")}</h3>
          <p className="muted small">
            {t("privacy.share.desc")}
          </p>
        </div>
        <div className="card row tight">
          <select
            aria-label={t("privacy.share.redactionAria")}
            value={shareRedaction}
            onChange={(e) => setShareRedaction(e.target.value as "none" | "masked" | "consented")}
          >
            <option value="masked">{t("privacy.share.redaction.masked")}</option>
            <option value="consented">{t("privacy.share.redaction.consented")}</option>
            <option value="none">{t("privacy.share.redaction.none")}</option>
          </select>
          <button
            className="btn primary"
            disabled={busy}
            onClick={() => void run(async () => {
              await downloadSharePackage("html", shareRedaction);
            }, t("privacy.notice.shareHtmlDownloaded"))}
          >
            {t("privacy.share.downloadHtml")}
          </button>
          <button
            className="btn ghost"
            disabled={busy}
            onClick={() => void run(async () => {
              await downloadSharePackage("zip", shareRedaction);
            }, t("privacy.notice.shareZipDownloaded"))}
          >
            {t("privacy.share.downloadZip")}
          </button>
        </div>
      </section>

      {newOpen && (
        <PanelModal
          title={t("privacy.newModal.title")}
          subtitle={t("privacy.newModal.subtitle")}
          onClose={() => setNewOpen(false)}
        >
          <div className="modal-form privacy-form">
            <div className="privacy-form-grid">
              <label className="field">
                <span>{t("privacy.newModal.codeLabel")}</span>
                <input autoFocus placeholder={t("privacy.newModal.codePlaceholder")} value={form.code} onChange={(e) => setForm({ ...form, code: e.target.value })} />
              </label>
              <label className="field">
                <span>{t("privacy.newModal.nameLabel")}</span>
                <input value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} />
              </label>
              <label className="field">
                <span>{t("privacy.newModal.contactLabel")}</span>
                <input placeholder={t("privacy.newModal.contactPlaceholder")} value={form.contact} onChange={(e) => setForm({ ...form, contact: e.target.value })} />
              </label>
              <label className="field">
                <span>{t("privacy.newModal.referenceLabel")}</span>
                <input value={form.reference} onChange={(e) => setForm({ ...form, reference: e.target.value })} />
              </label>
              <label className="field">
                <span>{t("privacy.newModal.expiryLabel")}</span>
                <input type="date" value={form.expiry} onChange={(e) => setForm({ ...form, expiry: e.target.value })} />
              </label>
            </div>
            <fieldset className="purpose-set">
              <legend>{t("privacy.newModal.purposesLegend")}</legend>
              {CONSENT_PURPOSES.map((p) => (
                <label key={p} className="check-row inline">
                  <input type="checkbox" checked={form.purposes.includes(p)} onChange={() => togglePurpose(p)} />
                  <span>{purposeLabel(p, t)}</span>
                </label>
              ))}
            </fieldset>
            <fieldset className="purpose-set">
              <legend>{t("privacy.newModal.sourcesLegend")}</legend>
              {states.length === 0 ? (
                <span className="muted small">{t("privacy.newModal.noSources")}</span>
              ) : (
                <div className="link-list">
                  {states.map((s) => (
                    <label key={s.source_id} className="check-row">
                      <input
                        type="checkbox"
                        checked={form.sources.includes(s.source_id)}
                        onChange={(e) =>
                          setForm({
                            ...form,
                            sources: e.target.checked
                              ? [...form.sources, s.source_id]
                              : form.sources.filter((id) => id !== s.source_id),
                          })
                        }
                      />
                      <span>{s.name}</span>
                    </label>
                  ))}
                </div>
              )}
            </fieldset>
            <div className="modal-actions">
              <button className="btn ghost" onClick={() => setNewOpen(false)}>{t("privacy.cancel")}</button>
              <button className="btn primary" disabled={busy} onClick={() => void createConsent()}>
                {t("privacy.newModal.create")}
              </button>
            </div>
          </div>
        </PanelModal>
      )}

      {withdrawTarget && (
        <PanelModal
          title={t("privacy.withdraw.title", { code: withdrawTarget.participant_code })}
          subtitle={t("privacy.withdraw.subtitle")}
          onClose={() => { setWithdrawTarget(null); setWithdrawError(null); }}
        >
          <div className="modal-form">
            {withdrawError && (
              <div className="card error-card" role="alert">
                <p className="danger-text">{withdrawError}</p>
              </div>
            )}
            <div className="warning-box">
              <strong>{t("privacy.withdraw.purgeSummary", {
                sources: t(
                  withdrawTarget.source_ids.length === 1
                    ? "privacy.withdraw.purgeSources.one"
                    : "privacy.withdraw.purgeSources.other",
                  { count: withdrawTarget.source_ids.length },
                ),
                cases: t(
                  (withdrawTarget.case_ids || []).length === 1
                    ? "privacy.withdraw.purgeCases.one"
                    : "privacy.withdraw.purgeCases.other",
                  { count: (withdrawTarget.case_ids || []).length },
                ),
              })}</strong>
              <p className="small" data-testid="withdraw-targets">
                {t("privacy.withdraw.targets", {
                  sources: withdrawTarget.source_ids.length
                    ? withdrawTarget.source_ids.map((sid) =>
                        sourceName.get(sid) || sid).join(", ")
                    : t("privacy.none"),
                  cases: (withdrawTarget.case_ids || []).length
                    ? (withdrawTarget.cases || []).map((c) =>
                        c.case_name || c.case_id).join(", ")
                    : t("privacy.none"),
                })}
              </p>
              <p className="small">
                {t("privacy.withdraw.impact")}
              </p>
            </div>
            <label className="check-row">
              <input
                type="checkbox"
                checked={withdrawRedactResidual}
                onChange={(e) => setWithdrawRedactResidual(e.target.checked)}
              />
              <span>{t("privacy.withdraw.redactResidual")}</span>
            </label>
            <label className="check-row">
              <input
                type="checkbox"
                checked={withdrawPurgeMemos}
                onChange={(e) => setWithdrawPurgeMemos(e.target.checked)}
              />
              <span>{t("privacy.withdraw.purgeMemos")}</span>
            </label>
            <label className="field">
              <span>{t("privacy.withdraw.reasonLabel")}</span>
              <input
                autoFocus
                placeholder={t("privacy.withdraw.reasonPlaceholder")}
                value={withdrawReason}
                onChange={(e) => setWithdrawReason(e.target.value)}
              />
              <span className="muted small">
                {t("privacy.withdraw.reasonHelp")}
              </span>
            </label>
            <p className="muted small">
              {t("privacy.withdraw.backupsNote")}
            </p>
            <div className="modal-actions">
              <button className="btn ghost" onClick={() => { setWithdrawTarget(null); setWithdrawError(null); }}>{t("privacy.cancel")}</button>
              <button className="btn danger" disabled={busy} onClick={() => void withdrawConsent()}>
                {t("privacy.withdraw.confirm")}
              </button>
            </div>
          </div>
        </PanelModal>
      )}
      {settings === null && !loaded && <p className="muted pad">{t("privacy.loading")}</p>}
    </div>
  );
}
