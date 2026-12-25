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

const STATE_LABEL: Record<string, string> = {
  consented: "Consented",
  pending: "Pending",
  expired: "Expired",
  declined: "Declined",
  not_recorded: "Not recorded",
};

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
          <button className="icon-btn" aria-label="Close dialog" onClick={onClose}>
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
        if (!form.code.trim()) throw new Error("Participant code is required.");
        if (form.purposes.length === 0) throw new Error("Select at least one purpose.");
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
      "Consent record created.",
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
            const conflictMessage =
              "Linked sources changed since this confirmation was opened. " +
              "Review the updated linked sources shown above, then confirm again.";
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
          ? "Consent withdrawn, but secure disk cleanup is pending: "
            + (res.maintenance_error || "WAL busy")
            + ". Use “Retry secure cleanup” below."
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
      "Consent withdrawn — purged data cannot be restored.",
    );

  const toggleStatus = (consent: ConsentRow) =>
    run(
      async () => {
        const next = consent.status === "granted" ? "pending" : "granted";
        await apiV1.privacyUpdateConsent(consent.id, { status: next });
        await reload();
      },
      "Consent status updated.",
    );

  const unlink = (consent: ConsentRow, sourceId: string) =>
    run(
      async () => {
        await apiV1.privacyUnlinkSource(consent.id, sourceId);
        await reload();
      },
      "Source unlinked from consent.",
    );

  const unlinkCase = (consent: ConsentRow, caseId: string) =>
    run(
      async () => {
        await apiV1.privacyUnlinkCase(consent.id, caseId);
        await reload();
      },
      "Case unlinked from consent.",
    );

  const linkSelected = (consent: ConsentRow) =>
    run(
      async () => {
        if (linkSelection.length === 0) throw new Error("Choose at least one source to link.");
        await apiV1.privacyLinkSources(consent.id, linkSelection);
        setLinkOpenId(null);
        setLinkSelection([]);
        await reload();
      },
      "Sources linked to consent.",
    );

  const runScan = (sourceId: string, scope: "content" | "all" = "content") =>
    run(
      async () => {
        const result = await apiV1.privacyScanPii(sourceId || undefined, scope);
        setScan(result);
        setScanLabel(sourceId
          ? sourceName.get(sourceId) || "source"
          : scope === "all" ? "all project text" : "sources, memos and annotations");
      },
      "PII scan complete — findings are shown here and are not stored.",
    );

  const retryVacuum = () =>
    run(
      async () => {
        const res = await apiV1.privacyRetryVacuum();
        await reload();
        if (res.pending > 0) {
          throw new Error(
            `${res.pending} tombstone(s) still pending secure cleanup (an open reader may be blocking WAL truncation).`,
          );
        }
      },
      "Secure cleanup completed.",
    );

  const saveSettings = () =>
    run(
      async () => {
        let days: number | null = null;
        if (retentionInput.trim() !== "") {
          const parsed = Number(retentionInput);
          if (!Number.isInteger(parsed) || parsed < 1 || parsed > 36500) {
            throw new Error("Retention days must be a whole number between 1 and 36500, or empty to disable.");
          }
          days = parsed;
        }
        await apiV1.privacyUpdateSettings({
          retention_days: days,
          require_consent_for_ai: aiConsent,
        });
        await reload();
      },
      "Privacy settings saved.",
    );

  const togglePurpose = (purpose: string) => {
    setForm((prev) => ({
      ...prev,
      purposes: prev.purposes.includes(purpose)
        ? prev.purposes.filter((p) => p !== purpose)
        : [...prev.purposes, purpose],
    }));
  };

  return (
    <div className="page privacy-page">
      <div className="page-head">
        <div>
          <h2>Privacy &amp; consent</h2>
          <p className="muted">
            Track participant consent, withdraw it irreversibly with secure deletion, scan for PII and
            export pseudonymised or consent-restricted shares.
          </p>
        </div>
        <div className="page-actions">
          <button className="btn ghost" disabled={busy} onClick={() => void run(async () => { await loadPrivacy(); }, "Privacy data refreshed.")}>
            Refresh
          </button>
          <button className="btn primary" disabled={busy} onClick={() => setNewOpen(true)}>
            + New consent
          </button>
        </div>
      </div>

      {loadError && (
        <div className="card privacy-error" role="alert">
          Could not load privacy data: {loadError}.{" "}
          <button className="link-btn" onClick={() => void loadPrivacy()}>Retry</button>
        </div>
      )}

      <section className="privacy-section">
        <div className="section-head">
          <h3>Consent records <span className="count-pill">{consents.length}</span></h3>
          <p className="muted small">
            A source is covered when at least one linked consent is granted and unexpired. Withdrawal permanently
            deletes linked sources and derived snapshots; keep external backups in mind.
          </p>
        </div>
        {loaded && consents.length === 0 ? (
          <div className="card privacy-empty">
            <strong>No consent records yet.</strong>
            <p className="muted small">
              Add a participant consent record, link the interview sources that belong to it, then use
              <code> redaction: consented </code> in exports to share only covered material.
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
                    {c.expired ? "expired" : c.status}
                  </span>
                </div>
                {c.contact && <p className="muted small">Contact: {c.contact}</p>}
                <div className="chip-row">
                  {c.purposes.map((p) => (
                    <span key={p} className="purpose-chip">{p.replace("_", " ")}</span>
                  ))}
                </div>
                <dl className="consent-meta">
                  {c.consent_reference && (<><dt>Reference</dt><dd>{c.consent_reference}</dd></>)}
                  <dt>Granted</dt><dd>{c.granted_at || "—"}</dd>
                  <dt>Expires</dt><dd>{c.expires_at || "No expiry"}</dd>
                  {c.notes && (<><dt>Notes</dt><dd>{c.notes}</dd></>)}
                </dl>
                <div className="consent-sources">
                  <span className="muted small">Linked sources ({c.source_ids.length})</span>
                  {c.source_ids.length === 0 ? (
                    <span className="muted small">None</span>
                  ) : (
                    <div className="chip-row">
                      {c.source_ids.map((sid) => (
                        <span key={sid} className="source-chip">
                          {sourceName.get(sid) || sid.slice(0, 8)}
                          <button
                            className="chip-remove"
                            aria-label="Unlink source"
                            title="Unlink source (does not delete it)"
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
                    Linked cases ({(c.case_ids || []).length})
                  </span>
                  {(c.case_ids || []).length === 0 ? (
                    <span className="muted small">None</span>
                  ) : (
                    <div className="chip-row">
                      {(c.cases || []).map((row) => (
                        <span key={row.case_id} className="source-chip">
                          {row.case_name}
                          <button
                            className="chip-remove"
                            aria-label="Unlink case"
                            title="Unlink case (does not delete it)"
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
                        <span className="muted small">All sources are already linked.</span>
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
                          Link selected
                        </button>
                        <button
                          className="btn ghost compact"
                          onClick={() => {
                            setLinkOpenId(null);
                            setLinkSelection([]);
                          }}
                        >
                          Cancel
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
                      + Link sources
                    </button>
                  )}
                </div>
                <div className="consent-actions">
                  <button className="btn subtle compact" disabled={busy} onClick={() => void toggleStatus(c)}>
                    {c.status === "granted" ? "Pause (pending)" : "Grant"}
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
                    Withdraw…
                  </button>
                </div>
              </article>
            ))}
          </div>
        )}
      </section>

      <section className="privacy-section">
        <div className="section-head">
          <h3>Source consent state <span className="count-pill">{states.length}</span></h3>
          <div className="row tight">
            <button className="btn subtle compact" disabled={busy || states.length === 0} onClick={() => void runScan("")}>
              Scan sources, memos &amp; annotations
            </button>
            <button className="btn subtle compact" disabled={busy} onClick={() => void runScan("", "all")}>
              Scan all project text
            </button>
          </div>
        </div>
        <div className="card table-card">
          <table>
            <thead>
              <tr>
                <th>Source</th>
                <th>Consent state</th>
                <th>Active purposes</th>
                <th>Pseudonym</th>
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
                      <span className={`badge state-${s.state}`}>{STATE_LABEL[s.state] || s.state}</span>
                    </td>
                    <td className="small">{s.purposes.length ? s.purposes.join(", ") : "—"}</td>
                    <td className="mono small">{pseudo || "—"}</td>
                    <td>
                      <button className="btn ghost compact" disabled={busy} onClick={() => void runScan(s.source_id)}>
                        Scan PII
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          {loaded && states.length === 0 && <p className="muted pad">No text sources yet.</p>}
        </div>
        {scan && (
          <div className="card scan-card" role="status">
            <div className="scan-head">
              <div>
                <strong>PII scan — {scanLabel}</strong>
                <p className="muted small">
                  {scan.total} finding{scan.total === 1 ? "" : "s"} across {scan.items_scanned ?? scan.sources_scanned} scanned item
                  {(scan.items_scanned ?? scan.sources_scanned) === 1 ? "" : "s"}
                  {scan.memos_scanned !== undefined ? ` (${scan.sources_scanned} sources, ${scan.memos_scanned} memos, ${scan.annotations_scanned ?? 0} annotations)` : ""}.
                  {scan.truncated ? ` Showing ${scan.returned ?? scan.findings.length} of ${scan.total}.` : ""} Findings are shown locally and never stored.
                </p>
              </div>
              <button className="icon-btn" aria-label="Close scan results" onClick={() => setScan(null)}>✕</button>
            </div>
            <div className="chip-row">
              {Object.entries(scan.counts).map(([kind, n]) => (
                <span key={kind} className={`pii-chip pii-${kind}`}>{kind}: {n}</span>
              ))}
            </div>
            {scan.findings.length === 0 ? (
              <p className="muted small">No email, phone, URL, IP or name candidates detected.</p>
            ) : (
              <div className="scan-findings">
                {scan.findings.slice(0, 100).map((f, i) => (
                  <div key={`${f.source_id}-${f.start}-${i}`} className="finding-row">
                    <span className={`pii-chip pii-${f.kind}`}>{f.kind}</span>
                    <code>{f.text}</code>
                    <span className="muted small">
                      {f.item_type || "source"}{f.field ? `.${f.field}` : ""} · {f.item_name || f.source_name} · offset {f.start}–{f.end} · {f.origin} · confidence {Math.round(f.confidence * 100)}%
                    </span>
                  </div>
                ))}
                {scan.findings.length > 100 && (
                  <p className="muted small">Showing the first 100 of {scan.findings.length} findings.</p>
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
            <strong>{lastResidual.total} residual PII finding{lastResidual.total === 1 ? "" : "s"} remain after withdrawal</strong>
            <p className="small">
              Remaining stores: {Object.entries(lastResidual.containers).map(([k, n]) => `${k}: ${n}`).join(", ") || "—"}.
              Review with “Scan all project text”, or withdraw again with the purge/redact options on a fresh consent fixture.
            </p>
          </div>
        )}
      </section>

      <div className="privacy-two">
        <section className="card privacy-settings">
          <h3>Sharing &amp; retention</h3>
          <label className="check-row">
            <input type="checkbox" checked={aiConsent} disabled={settings === null} onChange={(e) => setAiConsent(e.target.checked)} />
            <span>Require recorded consent (with <code>ai_processing</code>) before sending any source to an AI provider</span>
          </label>
          <label className="field">
            <span>Retention period (days, flag-only)</span>
            <input
              type="number"
              min={1}
              max={36500}
              placeholder="Disabled"
              value={retentionInput}
              disabled={settings === null}
              onChange={(e) => setRetentionInput(e.target.value)}
            />
          </label>
          <p className="muted small">
            Retention flags sources created before the cutoff for review; it never deletes automatically.
          </p>
          {retention && (
            <p className="muted small">
              Due for review: <strong>{retention.due_count}</strong> source{retention.due_count === 1 ? "" : "s"}
              {retention.expired_consents.length > 0 && (
                <> · expired consents: <strong>{retention.expired_consents.length}</strong></>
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
            Save settings
          </button>
          {settings === null && (
            <span className="muted small">Settings unavailable until privacy data loads successfully.</span>
          )}
        </section>

        <section className="card privacy-map">
          <h3>Pseudonym mapping</h3>
          <p className="muted small">
            Deterministic mapping of sources to participant codes or <code>S01…</code> pseudonyms. The mapping
            contains real names and contacts — keep it private and never include it in a share.
          </p>
          <div className="inline-actions">
            <a className="btn subtle compact" href={apiV1.privacyPseudonymUrl("csv")} download="qualix-pseudonym-map.csv">
              Download CSV
            </a>
            <a className="btn subtle compact" href={apiV1.privacyPseudonymUrl("json")} download="qualix-pseudonym-map.json">
              Download JSON
            </a>
          </div>
          <p className="muted small">{pseudonyms.length} source mapping{pseudonyms.length === 1 ? "" : "s"}</p>
        </section>
      </div>

      <section className="privacy-section">
        <div className="section-head">
          <h3>Withdrawal tombstones <span className="count-pill">{tombstones.length}</span></h3>
          <p className="muted small">
            Immutable records of purges: no names, contacts or content are kept here. Secure cleanup runs
            automatically after each withdrawal.
          </p>
        </div>
        {tombstones.length === 0 ? (
          <div className="card privacy-empty">
            <span className="muted small">No withdrawals recorded.</span>
          </div>
        ) : (
          <div className="tombstone-list">
            {tombstones.map((t) => (
              <div key={t.id} className="card tombstone-card">
                <div className="tombstone-head">
                  <div>
                    <strong>{t.participant_code || "Direct source withdrawal"}</strong>
                    <span className="muted small"> · {t.purged_at}</span>
                  </div>
                  <span className={`badge ${t.vacuumed ? "consent-granted" : "consent-pending"}`}>
                    {t.vacuumed ? "secure cleanup done" : "cleanup pending"}
                  </span>
                </div>
                {typeof t.removed_counts.shared_with_tombstone === "string" ? (
                  <p className="muted small">
                    Scope: {t.purge_scope} · shared purge: {t.removed_counts.sources ?? 0} source
                    {(t.removed_counts.sources ?? 0) === 1 ? "" : "s"} (full counts are on the primary tombstone)
                    {t.reason ? ` · reason: ${t.reason}` : ""}
                  </p>
                ) : (
                  <p className="muted small">
                    Scope: {t.purge_scope} · sources: {t.removed_counts.sources ?? 0} · memos: {t.removed_counts.memos ?? 0} ·
                    references: {t.removed_counts.coding_references ?? 0} · audit events redacted: {t.removed_counts.audit_events_redacted ?? 0}
                    {t.reason ? ` · reason: ${t.reason}` : ""}
                  </p>
                )}
                {!t.vacuumed && (
                  <div className="inline-actions">
                    {t.maintenance_error && <span className="error-text small">{t.maintenance_error}</span>}
                    <button className="btn subtle compact" disabled={busy} onClick={() => void retryVacuum()}>
                      Retry secure cleanup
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
          <h3>Static read-only share package</h3>
          <p className="muted small">
            Download a self-contained offline HTML viewer or zip bundle (index.html, data.json, manifest.json).
            No network calls, project settings or AI state are included; choose the redaction level before sharing.
          </p>
        </div>
        <div className="card row tight">
          <select
            aria-label="Share redaction"
            value={shareRedaction}
            onChange={(e) => setShareRedaction(e.target.value as "none" | "masked" | "consented")}
          >
            <option value="masked">Masked (pseudonymised)</option>
            <option value="consented">Consented sources only</option>
            <option value="none">None (internal use)</option>
          </select>
          <button
            className="btn primary"
            disabled={busy}
            onClick={() => void run(async () => {
              await downloadSharePackage("html", shareRedaction);
            }, "Share HTML downloaded.")}
          >
            Download share HTML
          </button>
          <button
            className="btn ghost"
            disabled={busy}
            onClick={() => void run(async () => {
              await downloadSharePackage("zip", shareRedaction);
            }, "Share package downloaded.")}
          >
            Download share ZIP
          </button>
        </div>
      </section>

      {newOpen && (
        <PanelModal
          title="New consent record"
          subtitle="Record participant consent and link the sources it covers."
          onClose={() => setNewOpen(false)}
        >
          <div className="modal-form privacy-form">
            <div className="privacy-form-grid">
              <label className="field">
                <span>Participant code / pseudonym *</span>
                <input autoFocus placeholder="e.g. P01" value={form.code} onChange={(e) => setForm({ ...form, code: e.target.value })} />
              </label>
              <label className="field">
                <span>Real name (optional, erased on withdrawal)</span>
                <input value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} />
              </label>
              <label className="field">
                <span>Contact (optional)</span>
                <input placeholder="email or phone" value={form.contact} onChange={(e) => setForm({ ...form, contact: e.target.value })} />
              </label>
              <label className="field">
                <span>Consent reference / form ID</span>
                <input value={form.reference} onChange={(e) => setForm({ ...form, reference: e.target.value })} />
              </label>
              <label className="field">
                <span>Expires on (optional)</span>
                <input type="date" value={form.expiry} onChange={(e) => setForm({ ...form, expiry: e.target.value })} />
              </label>
            </div>
            <fieldset className="purpose-set">
              <legend>Purposes</legend>
              {CONSENT_PURPOSES.map((p) => (
                <label key={p} className="check-row inline">
                  <input type="checkbox" checked={form.purposes.includes(p)} onChange={() => togglePurpose(p)} />
                  <span>{p.replace("_", " ")}</span>
                </label>
              ))}
            </fieldset>
            <fieldset className="purpose-set">
              <legend>Linked sources</legend>
              {states.length === 0 ? (
                <span className="muted small">Add sources first to link them.</span>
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
              <button className="btn ghost" onClick={() => setNewOpen(false)}>Cancel</button>
              <button className="btn primary" disabled={busy} onClick={() => void createConsent()}>
                Create consent
              </button>
            </div>
          </div>
        </PanelModal>
      )}

      {withdrawTarget && (
        <PanelModal
          title={`Withdraw consent ${withdrawTarget.participant_code}?`}
          subtitle="This permanently deletes linked sources and derived snapshots and cannot be undone."
          onClose={() => { setWithdrawTarget(null); setWithdrawError(null); }}
        >
          <div className="modal-form">
            {withdrawError && (
              <div className="card error-card" role="alert">
                <p className="danger-text">{withdrawError}</p>
              </div>
            )}
            <div className="warning-box">
              <strong>{withdrawTarget.source_ids.length} linked source{withdrawTarget.source_ids.length === 1 ? "" : "s"} and {(withdrawTarget.case_ids || []).length} linked case{(withdrawTarget.case_ids || []).length === 1 ? "" : "s"} will be purged</strong>
              <p className="small" data-testid="withdraw-targets">
                Sources: {withdrawTarget.source_ids.length
                  ? withdrawTarget.source_ids.map((sid) =>
                      sourceName.get(sid) || sid).join(", ")
                  : "None"}. Cases: {(withdrawTarget.case_ids || []).length
                  ? (withdrawTarget.cases || []).map((c) =>
                      c.case_name || c.case_id).join(", ")
                  : "None"}.
              </p>
              <p className="small">
                Regions, codings, annotations, linked memos, AI runs, query snapshots, matrices and saved-report
                content derived from these sources are removed or invalidated. Cases whose bound sources are all
                withdrawn are purged; mixed cases are scrubbed and unlinked from purged sources. Nested child
                sources under these sources are purged with them, and any other consent linked only to them is
                withdrawn too. A tombstone records the purge without names or content.
              </p>
            </div>
            <label className="check-row">
              <input
                type="checkbox"
                checked={withdrawRedactResidual}
                onChange={(e) => setWithdrawRedactResidual(e.target.checked)}
              />
              <span>Also sentence-redact withdrawn identifiers/PII in surviving memos, annotations, logbook, chat and analysis text</span>
            </label>
            <label className="check-row">
              <input
                type="checkbox"
                checked={withdrawPurgeMemos}
                onChange={(e) => setWithdrawPurgeMemos(e.target.checked)}
              />
              <span>Also purge unlinked memos containing withdrawn identifiers or PII patterns</span>
            </label>
            <label className="field">
              <span>Reason (optional)</span>
              <input
                autoFocus
                placeholder="e.g. participant request"
                value={withdrawReason}
                onChange={(e) => setWithdrawReason(e.target.value)}
              />
              <span className="muted small">
                The reason is stored permanently in the tombstone — do not enter names, emails or other
                identifiers here.
              </span>
            </label>
            <p className="muted small">
              External backups and exports created before withdrawal are outside this project file and must be
              destroyed separately.
            </p>
            <div className="modal-actions">
              <button className="btn ghost" onClick={() => { setWithdrawTarget(null); setWithdrawError(null); }}>Cancel</button>
              <button className="btn danger" disabled={busy} onClick={() => void withdrawConsent()}>
                Withdraw and securely delete
              </button>
            </div>
          </div>
        </PanelModal>
      )}
      {settings === null && !loaded && <p className="muted pad">Loading privacy settings…</p>}
    </div>
  );
}
