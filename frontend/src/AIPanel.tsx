import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  apiV1,
  type AIRunRow,
  type AISettingsRow,
  type AISuggestionRow,
  type AIProviderPreview,
  type AIStatementRow,
  type AutonomyExceptionRow,
  type AutonomyStateRow,
  type CoderRow,
  type SourceRow,
} from "./api";
import { useI18n } from "./i18n";

interface Props {
  sources: SourceRow[];
  busy: boolean;
  run: (fn: () => Promise<void>, ok?: string) => Promise<void>;
  onChanged: () => Promise<void>;
}

const STATUS_ORDER = ["suggested", "disputed", "confirmed", "stale", "rejected"];

interface ActiveProviderRun { requestId: string }
let activeProviderRun: ActiveProviderRun | null = null;
const providerRunListeners = new Set<(v: ActiveProviderRun | null) => void>();
function setActiveProviderRun(v: ActiveProviderRun | null) {
  activeProviderRun = v;
  providerRunListeners.forEach((fn) => fn(v));
}
function clearActiveProviderRun(requestId: string) {
  if (activeProviderRun && activeProviderRun.requestId === requestId) {
    setActiveProviderRun(null);
  }
}

function defaultExpiry(): string {
  return new Date(Date.now() + 24 * 3600 * 1000)
    .toISOString().slice(0, 19) + "Z";
}

interface CodeOption {
  id: string;
  name: string;
  path: string;
  nickname: string;
  color_argb: number | null;
}

interface CodePickerProps {
  label: string;
  hint?: string;
  selected: string[];
  options: CodeOption[];
  onChange: (ids: string[]) => void;
  disabled?: boolean;
  allowAllHint?: string;
  testId: string;
}

function colorCss(argb: number | null): string | undefined {
  if (argb === null || argb === undefined) return undefined;
  return `#${(argb & 0xFFFFFF).toString(16).padStart(6, "0")}`;
}

function CodePicker({ label, hint, selected, options, onChange, disabled,
                      allowAllHint, testId }: CodePickerProps) {
  const { t } = useI18n();
  const [query, setQuery] = useState("");
  const [open, setOpen] = useState(false);
  const pickerRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    const onDocMouseDown = (e: MouseEvent) => {
      if (pickerRef.current && !pickerRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    document.addEventListener("mousedown", onDocMouseDown);
    return () => document.removeEventListener("mousedown", onDocMouseDown);
  }, []);
  const byId = useMemo(() => new Map(options.map((o) => [o.id, o])), [options]);
  const selectedSet = useMemo(() => new Set(selected), [selected]);
  const matches = useMemo(() => {
    const q = query.trim().toLowerCase();
    return options.filter((o) => !selectedSet.has(o.id)
      && (!q || o.name.toLowerCase().includes(q)
        || o.path.toLowerCase().includes(q)
        || o.nickname.toLowerCase().includes(q))).slice(0, 80);
  }, [options, query, selectedSet]);
  const labelFor = (id: string) => {
    const opt = byId.get(id);
    return opt ? `${opt.name}${opt.nickname ? ` (${opt.nickname})` : ""}`
      : t("ai.codePicker.unavailable");
  };
  const add = (id: string) => {
    if (!selectedSet.has(id)) onChange([...selected, id]);
    setQuery("");
    setOpen(false);
  };
  const remove = (id: string) => onChange(selected.filter((x) => x !== id));
  return (
    <div className="field span-2 code-policy-picker" data-testid={testId}
      ref={pickerRef}>
      <span>{label}</span>
      {hint && <small className="muted">{hint}</small>}
      <div className="chip-row code-policy-chips">
        {selected.length === 0 && (
          <span className="muted small">
            {allowAllHint || t("ai.codePicker.noneSelected")}
          </span>
        )}
        {selected.map((id) => {
          const opt = byId.get(id);
          return (
            <span key={id} className={`source-chip code-policy-chip${opt ? "" : " missing"}`}
              title={opt ? opt.path : t("ai.codePicker.missingTitle")} data-code-id={id}>
              <span className="code-policy-dot"
                style={{ background: colorCss(opt?.color_argb ?? null) }} />
              {labelFor(id)}
              <button type="button" className="chip-remove"
                aria-label={t("ai.codePicker.removeAria", { label: labelFor(id) })}
                disabled={disabled}
                onClick={() => remove(id)}>×</button>
            </span>
          );
        })}
      </div>
      <div className="code-policy-search">
        <input
          value={query}
          placeholder={t("ai.codePicker.searchPlaceholder")}
          disabled={disabled}
          aria-label={t("ai.codePicker.searchAria", { label })}
          onFocus={() => setOpen(true)}
          onChange={(e) => { setQuery(e.target.value); setOpen(true); }}
          onKeyDown={(e) => {
            if (e.key === "Enter" && matches.length > 0) {
              e.preventDefault();
              add(matches[0].id);
            } else if (e.key === "Escape") {
              setOpen(false);
            }
          }}
        />
        {open && (
          <div className="code-policy-options" role="listbox"
            aria-label={t("ai.codePicker.optionsAria", { label })}>
            {matches.length === 0 ? (
              <div className="muted small code-policy-empty">
                {options.length === 0
                  ? t("ai.codePicker.noCodesYet")
                  : t("ai.codePicker.noMatching")}
              </div>
            ) : matches.map((o) => (
              <button key={o.id} type="button" role="option" aria-selected={false}
                className="code-policy-option"
                onClick={() => add(o.id)}>
                <span className="code-policy-dot"
                  style={{ background: colorCss(o.color_argb) }} />
                <span className="code-policy-option-main">
                  <strong>{o.name}</strong>
                  <small className="muted">{o.path}</small>
                </span>
              </button>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

export default function AIPanel({ sources, busy, run, onChanged }: Props) {
  const { t } = useI18n();
  const [settings, setSettings] = useState<AISettingsRow | null>(null);
  const [autonomy, setAutonomy] = useState<AutonomyStateRow | null>(null);
  const [runs, setRuns] = useState<AIRunRow[]>([]);
  const [suggestions, setSuggestions] = useState<AISuggestionRow[]>([]);
  const [exceptions, setExceptions] = useState<AutonomyExceptionRow[]>([]);
  const [statement, setStatement] = useState<AIStatementRow | null>(null);
  const [coders, setCoders] = useState<CoderRow[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [statusFilter, setStatusFilter] = useState("open");
  const [notes, setNotes] = useState<Record<string, string>>({});
  const [exceptionFilter, setExceptionFilter] = useState("open");

  const [mode, setMode] = useState("review");
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [confirmPhrase, setConfirmPhrase] = useState("");
  const [expiry, setExpiry] = useState(defaultExpiry());
  const [minConfidence, setMinConfidence] = useState("0.9");
  const [perRun, setPerRun] = useState("10");
  const [perSource, setPerSource] = useState("5");
  const [allowedCodes, setAllowedCodes] = useState<string[]>([]);
  const [deniedCodes, setDeniedCodes] = useState<string[]>([]);
  const [allowedExhausted, setAllowedExhausted] = useState(false);
  const [codeOptions, setCodeOptions] = useState<CodeOption[]>([]);
  const [requireConsent, setRequireConsent] = useState(true);
  const [lockReason, setLockReason] = useState("");
  const [unlockPhrase, setUnlockPhrase] = useState("");
  const [draftText, setDraftText] = useState("");
  const [exportFormat, setExportFormat] = useState("md");

  const [providerOpen, setProviderOpen] = useState(false);
  const [provSourceId, setProvSourceId] = useState("");
  const [provKind, setProvKind] = useState("openai_compatible");
  const [provBase, setProvBase] = useState("");
  const [provModel, setProvModel] = useState("");
  const [provKeyEnv, setProvKeyEnv] = useState("");
  const [provPromptName, setProvPromptName] = useState("coding");
  const [provPromptTemplate, setProvPromptTemplate] = useState("");
  const [providerPreview, setProviderPreview] = useState<AIProviderPreview | null>(null);
  const [providerSignature, setProviderSignature] = useState("");
  const [providerExpiresAt, setProviderExpiresAt] = useState(0);
  const [providerExpiredTick, setProviderExpiredTick] = useState(false);
  const [providerBusy, setProviderBusy] = useState(() => !!activeProviderRun);
  const [providerRequestId, setProviderRequestId] = useState(
    () => activeProviderRun?.requestId || "");
  const [providerError, setProviderError] = useState("");
  const [providerNotice, setProviderNotice] = useState("");
  const providerPreviewSeqRef = useRef(0);
  const providerLiveSigRef = useRef("");
  const providerRequestIdRef = useRef(activeProviderRun?.requestId || "");
  const autonomyDirtyRef = useRef(false);
  const statementDirtyRef = useRef(false);
  const statementBaseRevRef = useRef("");

  const actorId = useMemo(
    () => coders.find((c) => !c.is_ai)?.id || "",
    [coders],
  );

  const modeLabel = (value: string) => (
    value === "full_auto" ? t("ai.mode.fullAuto")
      : value === "cruise" ? t("ai.mode.cruise")
        : value === "review" ? t("ai.mode.review") : value
  );

  const suggestionStatusLabel = (value: string) => (
    value === "suggested" ? t("ai.status.suggested")
      : value === "disputed" ? t("ai.status.disputed")
        : value === "confirmed" ? t("ai.status.confirmed")
          : value === "stale" ? t("ai.status.stale")
            : value === "rejected" ? t("ai.status.rejected") : value
  );

  const exceptionStatusLabel = (value: string) => (
    value === "open" ? t("ai.exception.status.open")
      : value === "resolved" ? t("ai.exception.status.resolved")
        : value === "dismissed" ? t("ai.exception.status.dismissed")
          : value === "stale" ? t("ai.exception.status.stale") : value
  );

  const applyAutonomy = (a: AutonomyStateRow) => {
    setAutonomy(a);
    setMode(a.mode === "full_auto" ? "full_auto" : a.mode === "cruise" ? "cruise" : "review");
    setShowAdvanced(a.mode === "full_auto");
    setMinConfidence(String(a.policy.min_confidence));
    setPerRun(String(a.policy.max_auto_confirms_per_run));
    setPerSource(String(a.policy.max_auto_confirms_per_source));
    setAllowedCodes(a.policy.allowed_code_ids);
    setDeniedCodes(a.policy.denied_code_ids);
    setAllowedExhausted(Boolean(a.policy.allowed_code_ids_exhausted));
    setRequireConsent(a.policy.require_consent);
  };

  const loadAll = useCallback(async () => {
    setLoadError(null);
    try {
      const [st, aut, rn, ex, stmt, cdr, tree] = await Promise.all([
        apiV1.aiSettings(),
        apiV1.autonomy(),
        apiV1.aiRuns(),
        apiV1.aiSuggestions(),
        apiV1.useStatement(),
        apiV1.coders(),
        apiV1.codebookTree(),
      ]);
      setCodeOptions((tree.flat || []).filter((n) => n.type === "code"
        && (n.role || "theme") !== "category").map((n) => ({
        id: n.id, name: n.name, path: n.path || n.name,
        nickname: n.nickname || "", color_argb: n.color_argb ?? null,
      })));
      setSettings(st);
      if (!autonomyDirtyRef.current) applyAutonomy(aut);
      else setAutonomy(aut);
      setRuns(rn.runs || []);
      setSuggestions(ex.suggestions || []);
      setStatement(stmt);
      {
        const serverDraft = stmt.narrative ?? stmt.draft?.text ?? "";
        const serverRev = stmt.draft?.revision ?? "";
        if (statementDirtyRef.current && statementBaseRevRef.current
          && serverRev && serverRev !== statementBaseRevRef.current) {
          // A withdrawal or another session changed the server statement:
          // discard the old local draft so saving cannot restore scrubbed
          // participant information.
          statementDirtyRef.current = false;
          setDraftText(serverDraft);
          // Contract-test anchor: AI-use statement draft refreshed after a project/privacy change.
          setNotice(t("ai.notice.statementDraftRefreshed"));
        } else if (!statementDirtyRef.current) {
          setDraftText(serverDraft);
        }
        if (serverRev) statementBaseRevRef.current = serverRev;
      }
      setCoders(cdr.coders || []);
      const exc = await apiV1.autonomyExceptions(exceptionFilter);
      setExceptions(exc.exceptions || []);
      setLoaded(true);
    } catch (e) {
      setLoadError(e instanceof Error ? e.message : String(e));
    }
  }, [exceptionFilter]);

  useEffect(() => { void loadAll(); }, [loadAll]);

  useEffect(() => {
    const listener = (v: ActiveProviderRun | null) => {
      providerRequestIdRef.current = v?.requestId || "";
      setProviderBusy(!!v);
      setProviderRequestId(v?.requestId || "");
    };
    providerRunListeners.add(listener);
    return () => { providerRunListeners.delete(listener); };
  }, []);

  const refreshAll = async () => {
    await loadAll();
    await onChanged();
  };

  const refreshExceptions = async (status = exceptionFilter) => {
    const exc = await apiV1.autonomyExceptions(status);
    setExceptions(exc.exceptions || []);
  };

  const toggleEnabled = (enabled: boolean) => {
    void run(async () => {
      const st = await apiV1.setAiEnabled(enabled);
      setSettings(st);
    }, enabled ? t("ai.notice.enabled") : t("ai.notice.disabled"));
  };

  const toggleCodeDescriptions = (include: boolean) => {
    void run(async () => {
      const st = await apiV1.setAiCodeDescriptions(include);
      setSettings(st);
    }, include
      ? t("ai.notice.codeDescriptionsIncluded")
      : t("ai.notice.codeDescriptionsExcluded"));
  };

  const decide = (id: string, action: "confirm" | "reject" | "dispute") => {
    void run(async () => {
      const body = { note: notes[id] || "", user_id: actorId || undefined };
      if (action === "confirm") await apiV1.confirmSuggestion(id, body);
      else if (action === "reject") await apiV1.rejectSuggestion(id, body);
      else await apiV1.disputeSuggestion(id, body);
      await refreshAll();
    }, action === "confirm" ? t("ai.notice.suggestionConfirmed")
      : action === "reject" ? t("ai.notice.suggestionRejected")
        : t("ai.notice.suggestionDisputed"));
  };

  const saveAutonomy = () => {
    if (!autonomy) return;
    void run(async () => {
      const known = new Set(codeOptions.map((o) => o.id));
      const staleAllowed = allowedCodes.filter((id) => !known.has(id));
      const staleDenied = deniedCodes.filter((id) => !known.has(id));
      if (staleAllowed.length || staleDenied.length) {
        setNotice(t("ai.notice.unavailableCodesRemoved"));
      }
      const nextAllowed = allowedCodes.filter((id) => known.has(id));
      const nextDenied = deniedCodes.filter((id) => known.has(id));
      // If every previously allowed code disappeared (merged into a denied
      // code, deleted, or converted to a category), keep the restriction
      // active instead of silently submitting an empty "allow all" list.
      const nextExhausted = nextAllowed.length === 0
        && (allowedExhausted || (allowedCodes.length > 0 && staleAllowed.length > 0));
      const policy = {
        min_confidence: Number(minConfidence),
        max_auto_confirms_per_run: Number(perRun),
        max_auto_confirms_per_source: Number(perSource),
        allowed_code_ids: nextAllowed,
        denied_code_ids: nextDenied,
        require_consent: requireConsent,
        allowed_code_ids_exhausted: nextExhausted,
      };
      const body: Record<string, unknown> = { mode, policy, user_id: actorId };
      if (mode === "cruise" || mode === "full_auto") {
        body.confirm = confirmPhrase.trim();
      }
      if (mode === "full_auto") body.expires_at = expiry.trim();
      const a = await apiV1.updateAutonomy(body);
      autonomyDirtyRef.current = false;
      applyAutonomy(a);
      setConfirmPhrase("");
      await refreshAll();
    }, t("ai.notice.autonomySaved"));
  };

  const evaluate = () => {
    void run(async () => {
      const res = await apiV1.evaluateAutonomy({ user_id: actorId });
      const confirmed = Array.isArray(res.auto_confirmed) ? res.auto_confirmed.length : 0;
      const rejected = Array.isArray(res.auto_rejected) ? res.auto_rejected.length : 0;
      const queued = Array.isArray(res.exceptions) ? res.exceptions.length : 0;
      setNotice(t("ai.notice.evaluated", {
        evaluated: Number(res.evaluated ?? 0), confirmed, rejected, queued,
      }));
      await refreshAll();
      await refreshExceptions();
    });
  };

  const resolveExc = (id: string, action: "confirm" | "reject" | "dismiss") => {
    void run(async () => {
      await apiV1.resolveAutonomyException(id, {
        action, note: notes[id] || "", user_id: actorId,
      });
      await refreshAll();
      await refreshExceptions();
    }, action === "confirm" ? t("ai.notice.exceptionConfirmed")
      : action === "reject" ? t("ai.notice.exceptionRejected")
        : t("ai.notice.exceptionDismissed"));
  };

  const lockToggle = (locked: boolean) => {
    void run(async () => {
      const body: Record<string, unknown> = { locked, user_id: actorId };
      if (locked) {
        body.reason = lockReason;
        body.actor = "React workbench";
      } else {
        body.confirm = unlockPhrase.trim();
      }
      const a = await apiV1.lockAutonomy(body);
      applyAutonomy(a);
      setLockReason("");
      setUnlockPhrase("");
    }, locked ? t("ai.notice.autonomyLocked") : t("ai.notice.autonomyUnlocked"));
  };

  const saveDraft = () => {
    if (!statement) return;
    void run(async () => {
      const fresh = await apiV1.saveStatement({
        text: draftText,
        expected_revision: statement.draft?.revision || "",
        user_id: actorId || undefined,
      });
      statementDirtyRef.current = false;
      statementBaseRevRef.current = fresh.draft?.revision || statementBaseRevRef.current;
      setStatement(fresh);
      setDraftText(fresh.narrative ?? fresh.draft?.text ?? "");
    }, t("ai.notice.statementSaved"));
  };

  const downloadDraft = () => {
    void run(async () => {
      const name = await apiV1.downloadStatement(exportFormat);
      setNotice(t("ai.notice.downloaded", { name }));
    });
  };

  const providerPayload = () => {
    const provider: Record<string, string> = { kind: provKind };
    if (provBase.trim()) provider.base_url = provBase.trim();
    if (provModel.trim()) provider.model = provModel.trim();
    if (provKeyEnv.trim()) provider.api_key_env = provKeyEnv.trim();
    return {
      source_id: provSourceId,
      provider,
      prompt_name: provPromptName.trim() || "coding",
      prompt_template: provPromptTemplate,
    };
  };

  providerLiveSigRef.current = JSON.stringify(providerPayload());

  useEffect(() => {
    providerPreviewSeqRef.current += 1;
    setProviderPreview(null);
    setProviderSignature("");
    setProviderExpiresAt(0);
    setProviderExpiredTick(false);
    setProviderError("");
    setProviderNotice("");
  }, [provSourceId, provKind, provBase, provModel, provKeyEnv,
      provPromptName, provPromptTemplate]);

  useEffect(() => {
    if (provSourceId && !sources.some((s) => s.item_id === provSourceId)) {
      setProvSourceId("");
    }
  }, [sources, provSourceId]);

  useEffect(() => {
    if (!providerPreview || providerExpiresAt <= 0) return;
    const remaining = providerExpiresAt - Date.now();
    if (remaining <= 0) {
      setProviderExpiredTick(true);
      return;
    }
    const timer = window.setTimeout(() => {
      setProviderExpiredTick(true);
      setProviderNotice(t("ai.provider.previewExpired"));
    }, remaining);
    return () => window.clearTimeout(timer);
  }, [providerPreview, providerExpiresAt]);

  const previewProviderRun = async () => {
    if (!provSourceId) {
      setProviderError(t("ai.provider.chooseSourceFirst"));
      return;
    }
    const seq = ++providerPreviewSeqRef.current;
    const startedAt = Date.now();
    const payload = providerPayload();
    const signature = JSON.stringify(payload);
    setProviderPreview(null);
    setProviderSignature("");
    setProviderExpiresAt(0);
    setProviderExpiredTick(false);
    setProviderError("");
    setProviderNotice(t("ai.provider.buildingPreview"));
    try {
      const pv = await apiV1.previewProviderRun(payload);
      if (seq !== providerPreviewSeqRef.current
          || signature !== providerLiveSigRef.current) return;
      const ttlMs = Math.max(0, Number(pv.expires_in_seconds || 0)) * 1000;
      const serverExpiry = Number(pv.expires_at);
      const clientExpiry = startedAt + ttlMs;
      const expiresAt = Number.isFinite(serverExpiry) && serverExpiry > 0
        ? Math.min(clientExpiry, serverExpiry * 1000)
        : clientExpiry;
      if (expiresAt <= Date.now()) {
        setProviderNotice(t("ai.provider.previewExpiredBeforeArrival"));
        return;
      }
      setProviderPreview(pv);
      setProviderSignature(signature);
      setProviderExpiresAt(expiresAt);
      setProviderExpiredTick(false);
      setProviderNotice(t("ai.provider.previewReady"));
    } catch (e) {
      if (seq !== providerPreviewSeqRef.current
          || signature !== providerLiveSigRef.current) return;
      setProviderPreview(null);
      setProviderNotice("");
      setProviderError(e instanceof Error ? e.message : String(e));
    }
  };

  const runProvider = async () => {
    if (providerBusy || activeProviderRun) return;
    if (!providerPreview) {
      setProviderError(t("ai.provider.previewFirst"));
      return;
    }
    if (providerExpiredTick || Date.now() >= providerExpiresAt) {
      setProviderPreview(null);
      setProviderExpiredTick(true);
      setProviderError(t("ai.provider.runPreviewExpired"));
      return;
    }
    const payload = providerPayload();
    if (JSON.stringify(payload) !== providerSignature) {
      setProviderPreview(null);
      setProviderError(t("ai.provider.settingsChanged"));
      return;
    }
    const rid = (typeof crypto !== "undefined" && "randomUUID" in crypto)
      ? crypto.randomUUID()
      : `req-${Date.now()}-${Math.floor(Math.random() * 1e9)}`;
    providerRequestIdRef.current = rid;
    setActiveProviderRun({ requestId: rid });
    setProviderBusy(true);
    setProviderRequestId(rid);
    setProviderError("");
    setProviderNotice(t("ai.provider.runningNotice"));
    let res: Record<string, unknown>;
    try {
      res = await apiV1.runProviderRun({
        ...payload,
        consent_token: providerPreview.consent_token,
        created_by: actorId || undefined,
        request_id: rid,
        idempotency_key: rid,
      });
    } catch (e) {
      // Provider failures consume the one-use consent token; require a fresh preview.
      if (providerRequestIdRef.current === rid) {
        setProviderPreview(null);
        setProviderSignature("");
        setProviderExpiresAt(0);
        setProviderError(e instanceof Error ? e.message : String(e));
        setProviderNotice("");
      }
      clearActiveProviderRun(rid);
      providerRequestIdRef.current = "";
      setProviderBusy(false);
      setProviderRequestId("");
      return;
    }
    const list = Array.isArray((res as { suggestions?: unknown[] }).suggestions)
      ? (res as { suggestions: unknown[] }).suggestions : [];
    setProviderPreview(null);
    setProviderSignature("");
    setProviderExpiresAt(0);
    setProviderExpiredTick(false);
    setProviderNotice(t("ai.provider.runComplete", { count: list.length }));
    clearActiveProviderRun(rid);
    providerRequestIdRef.current = "";
    setProviderBusy(false);
    setProviderRequestId("");
    try {
      await refreshAll();
    } catch (e) {
      setProviderError(t("ai.provider.refreshFailed", {
        error: e instanceof Error ? e.message : String(e),
      }));
    }
  };

  const cancelProvider = async () => {
    const rid = providerRequestIdRef.current || providerRequestId;
    if (!rid) return;
    try {
      await apiV1.cancelProviderRun({ request_id: rid });
      if (providerRequestIdRef.current !== rid) return;
      setProviderNotice(t("ai.provider.cancelling"));
    } catch (e) {
      if (providerRequestIdRef.current !== rid) return;
      setProviderError(e instanceof Error ? e.message : String(e));
    }
  };

  const providerExpired =
    !!providerPreview && providerExpiresAt > 0
    && (providerExpiredTick || Date.now() >= providerExpiresAt);

  const filteredSuggestions = useMemo(() => {
    const list = suggestions.filter((s) =>
      statusFilter === "open"
        ? (s.status === "suggested" || s.status === "disputed")
        : statusFilter === "all" || s.status === statusFilter);
    return [...list].sort((a, b) => {
      const oa = STATUS_ORDER.indexOf(a.status);
      const ob = STATUS_ORDER.indexOf(b.status);
      if (oa !== ob) return oa - ob;
      return String(b.id).localeCompare(String(a.id));
    });
  }, [suggestions, statusFilter]);

  if (!loaded && !loadError) {
    return (
      <div className="page privacy-page">
        <div className="loading">{t("ai.loading")}</div>
      </div>
    );
  }

  return (
    <div className="page privacy-page ai-page">
      <div className="page-head">
        <div>
          <h2>{t("ai.heading")}</h2>
          <p className="muted">
            {t("ai.lead")}
          </p>
        </div>
        <div className="row tight">
          <label className="check-row">
            <input
              type="checkbox"
              checked={!!settings?.enabled}
              disabled={busy}
              onChange={(e) => toggleEnabled(e.target.checked)}
            />
            <span>{t("ai.toggle.enabled")}</span>
          </label>
          <label className="check-row"
            title={t("ai.toggle.codeDescriptionsTitle")}>
            <input
              type="checkbox"
              data-testid="ai-include-code-descriptions"
              checked={!!settings?.include_code_descriptions}
              disabled={busy || !!autonomy?.locked}
              onChange={(e) => toggleCodeDescriptions(e.target.checked)}
            />
            <span>{t("ai.toggle.codeDescriptions")}</span>
          </label>
          <button className="btn ghost" disabled={busy} onClick={() => void refreshAll()}>
            {t("ai.refresh")}
          </button>
        </div>
      </div>

      {loadError && <div className="card privacy-error">{loadError}</div>}
      {notice && <div className="card ai-notice">{notice}</div>}

      <div className="ai-summary-grid">
        <div className="card ai-summary">
          <span className="muted small">{t("ai.mode.label")}</span>
          <strong>{modeLabel(autonomy?.mode || settings?.autonomy_mode || "review")}</strong>
          <small>
            {autonomy?.locked
              ? t("ai.summary.lockedByAdmin")
              : t("ai.summary.unlocked")}
          </small>
        </div>
        <div className="card ai-summary">
          <span className="muted small">{t("ai.summary.awaitingDecision")}</span>
          <strong>{suggestions.filter((s) => s.status === "suggested" || s.status === "disputed").length}</strong>
          <small>{t("ai.summary.totalRuns", { total: suggestions.length, runs: runs.length })}</small>
        </div>
        <div className="card ai-summary">
          <span className="muted small">{t("ai.summary.openExceptions")}</span>
          <strong>{autonomy?.exceptions.open ?? 0}</strong>
          <small>{t("ai.summary.total", { total: autonomy?.exceptions.total ?? 0 })}</small>
        </div>
        <div className="card ai-summary">
          <span className="muted small">{t("ai.summary.activeRefs")}</span>
          <strong>{statement?.active_confirmed_references ?? 0}</strong>
          <small>
            {t("ai.summary.humanPolicy", {
              human: statement?.confirmed_by_human ?? 0,
              policy: statement?.confirmed_by_autonomy ?? 0,
            })}
          </small>
        </div>
      </div>

      <section className="card ai-panel-card ai-provider-card">
        <div className="section-head">
          <div>
            <h3>{t("ai.provider.title")}</h3>
            <p className="muted small">
              {t("ai.provider.desc")}
            </p>
          </div>
          <button className="btn ghost small" aria-expanded={providerOpen}
            onClick={() => setProviderOpen((v) => !v)}>
            {providerOpen ? t("ai.provider.hide") : t("ai.provider.show")}
          </button>
        </div>
        {providerOpen && (
          <div className="provider-config">
            {!settings?.enabled && (
              <div className="ai-notice">{t("ai.provider.disabled")}</div>
            )}
            <div className="row tight">
              <label className="field"><span>{t("ai.provider.sourceLabel")}</span>
                <select aria-label={t("ai.provider.sourceAria")} value={provSourceId}
                  onChange={(e) => setProvSourceId(e.target.value)}>
                  <option value="">{t("ai.provider.sourcePlaceholder")}</option>
                  {sources.map((s) => (
                    <option key={s.item_id} value={s.item_id}>{s.name}</option>
                  ))}
                </select>
              </label>
              <label className="field"><span>{t("ai.provider.providerLabel")}</span>
                <select aria-label={t("ai.provider.kindAria")} value={provKind}
                  onChange={(e) => setProvKind(e.target.value)}>
                  <option value="openai_compatible">{t("ai.provider.kind.openaiCompatible")}</option>
                  <option value="ollama">{t("ai.provider.kind.ollama")}</option>
                  <option value="n1s">{t("ai.provider.kind.n1s")}</option>
                </select>
              </label>
              <label className="field"><span>{t("ai.provider.baseUrlLabel")}</span>
                <input aria-label={t("ai.provider.baseUrlAria")} value={provBase}
                  placeholder="https://api.example.com/v1"
                  onChange={(e) => setProvBase(e.target.value)} />
              </label>
              <label className="field"><span>{t("ai.provider.modelLabel")}</span>
                <input aria-label={t("ai.provider.modelAria")} value={provModel}
                  placeholder={t("ai.provider.modelPlaceholder")}
                  onChange={(e) => setProvModel(e.target.value)} />
              </label>
              <label className="field"><span>{t("ai.provider.apiKeyEnvLabel")}</span>
                <input aria-label={t("ai.provider.apiKeyEnvAria")} value={provKeyEnv}
                  placeholder="OPENAI_API_KEY"
                  onChange={(e) => setProvKeyEnv(e.target.value)} />
              </label>
            </div>
            <div className="row tight">
              <label className="field"><span>{t("ai.provider.promptNameLabel")}</span>
                <input aria-label={t("ai.provider.promptNameAria")} value={provPromptName}
                  maxLength={100}
                  onChange={(e) => setProvPromptName(e.target.value)} />
              </label>
              <label className="field grow"><span>{t("ai.provider.promptTemplateLabel")}</span>
                <input aria-label={t("ai.provider.promptTemplateAria")} value={provPromptTemplate}
                  maxLength={20000}
                  placeholder={t("ai.provider.promptTemplatePlaceholder")}
                  onChange={(e) => setProvPromptTemplate(e.target.value)} />
              </label>
            </div>
            <div className="row tight">
              <button className="btn ghost small" aria-label={t("ai.provider.previewAria")}
                disabled={providerBusy || !provSourceId}
                onClick={() => void previewProviderRun()}>
                {t("ai.provider.previewButton")}
              </button>
              <button className="btn primary small" aria-label={t("ai.provider.runAria")}
                disabled={providerBusy || !settings?.enabled || !providerPreview
                  || providerExpired}
                onClick={() => void runProvider()}>
                {providerBusy ? t("ai.provider.runningButton") : t("ai.provider.generateButton")}
              </button>
              {providerBusy && providerRequestId && (
                <button className="btn danger small" onClick={() => void cancelProvider()}>
                  {t("ai.provider.cancelButton")}
                </button>
              )}
              {providerNotice && <span className="muted small" role="status">{providerNotice}</span>}
            </div>
            {providerError && <div className="card privacy-error" role="alert">{providerError}</div>}
            {providerPreview && (
              <div className={`ai-consent-box ${providerPreview.outside_localhost ? "" : "local"}`}
                role="region" aria-label={t("ai.provider.previewRegionAria")}>
                <strong>
                  {providerExpired
                    ? t("ai.provider.previewExpiredTitle")
                    : providerPreview.outside_localhost
                      ? t("ai.provider.previewNetworkTitle")
                      : t("ai.provider.previewLocalTitle")}
                </strong>
                <div className="small">
                  {providerPreview.outside_localhost
                    ? t("ai.provider.previewNetwork", {
                      url: String(providerPreview.request_preview?.url || ""),
                    })
                    : t("ai.provider.previewLocal", {
                      url: String(providerPreview.request_preview?.url || ""),
                    })}
                  {" "}{t("ai.provider.previewModel", {
                    model: String(providerPreview.request_preview?.model || ""),
                  })}
                  {" "}{t("ai.provider.previewSource", {
                    source: providerPreview.data_scope?.source_name
                      || providerPreview.data_scope?.source_id || "",
                    chars: providerPreview.data_scope?.source_chars ?? 0,
                  })}
                  {" "}{t("ai.provider.previewCodebook", {
                    entries: providerPreview.data_scope?.codebook_entries ?? 0,
                    descriptions: providerPreview.data_scope?.code_description_included
                      ? t("ai.provider.descriptionsSent", {
                        count: providerPreview.data_scope?.code_descriptions_sent ?? 0,
                      })
                      : t("ai.provider.descriptionsNotSent"),
                  })}
                  {" "}{t("ai.provider.previewPrompt", {
                    prompt: providerPreview.data_scope?.prompt_name || "coding",
                  })}
                  {" "}{t("ai.provider.previewCredential", {
                    source: providerPreview.credential_source || t("ai.provider.credentialNone"),
                  })}
                </div>
                <details>
                  <summary>
                    {t("ai.provider.sourceToSendSummary", {
                      chars: providerPreview.data_scope?.source_chars ?? 0,
                      truncated: providerPreview.data_scope?.preview_truncated
                        ? t("ai.provider.previewTruncated") : "",
                    })}
                  </summary>
                  <pre className="ai-consent-text">{providerPreview.data_scope?.source_text
                    || providerPreview.data_scope?.source_preview || ""}</pre>
                </details>
                <details>
                  <summary>{t("ai.provider.codebookSummary")}</summary>
                  <pre className="ai-consent-text">{JSON.stringify(
                    providerPreview.data_scope?.codebook || [], null, 2)}
                    {"\n\n"}{providerPreview.data_scope?.effective_instructions || ""}</pre>
                </details>
                <details>
                  <summary>{t("ai.provider.payloadSummary")}</summary>
                  <pre className="ai-consent-text">{JSON.stringify({
                    url: providerPreview.request_preview?.url,
                    model: providerPreview.request_preview?.model,
                    temperature: providerPreview.request_preview?.temperature,
                    max_tokens: providerPreview.request_preview?.max_tokens,
                    stream: providerPreview.request_preview?.stream,
                    messages: providerPreview.request_preview?.messages,
                  }, null, 2)}</pre>
                </details>
              </div>
            )}
          </div>
        )}
      </section>

      <div className="ai-workspace">
        <section className="ai-review-col">
          <div className="card ai-panel-card">
            <div className="section-head">
              <div>
                <h3>{t("ai.suggestions.title")}</h3>
                <p className="muted small">{t("ai.suggestions.desc")}</p>
              </div>
              <select
                aria-label={t("ai.suggestions.filterAria")}
                value={statusFilter}
                onChange={(e) => setStatusFilter(e.target.value)}
              >
                <option value="open">{t("ai.suggestions.filterOpen")}</option>
                <option value="all">{t("ai.suggestions.filterAll")}</option>
                {STATUS_ORDER.map((s) => (
                  <option key={s} value={s}>{suggestionStatusLabel(s)}</option>
                ))}
              </select>
            </div>
            {filteredSuggestions.length === 0 ? (
              <div className="privacy-empty muted">
                <p>{t("ai.suggestions.empty")}</p>
              </div>
            ) : (
              <div className="ai-suggestions-list">
                {filteredSuggestions.map((s) => {
                  const grounded = Number(s.grounded) === 1 || s.grounded === true;
                  const canConfirm = s.status === "suggested" && grounded && !!s.code_id;
                  return (
                    <article key={s.id} className={`ai-suggestion status-${s.status}`}>
                      <div className="ai-suggestion-head">
                        <span className={`ai-status ${s.status}`}>{suggestionStatusLabel(s.status)}</span>
                        <strong>{s.code_name || t("ai.suggestion.noCode")}</strong>
                        <span className="muted small">{s.source_name || s.source_id}</span>
                        <span className="muted small">
                          {t("ai.suggestion.confidence", {
                            value: s.confidence == null
                              ? "-"
                              : `${Math.round(Number(s.confidence) * 100)}%`,
                          })}
                        </span>
                      </div>
                      <blockquote>{s.quote}</blockquote>
                      {s.rationale && <p className="muted small">{s.rationale}</p>}
                      <div className="ai-suggestion-meta muted small">
                        {grounded ? t("ai.suggestion.grounded") : t("ai.suggestion.notGrounded")}
                        {" "}· {t("ai.suggestion.span", {
                          start: s.start_x ?? 0,
                          end: (s.start_x ?? 0) + (s.length_x ?? 0),
                        })}
                        {s.decided_at ? ` · ${t("ai.suggestion.decidedBy", {
                          name: s.decided_by_name || t("ai.suggestion.userFallback"),
                          time: String(s.decided_at).replace("T", " ").replace("Z", ""),
                        })}` : ""}
                        {s.decision_note ? ` - ${s.decision_note}` : ""}
                      </div>
                      {(s.status === "suggested" || s.status === "confirmed" || s.status === "disputed") && (
                        <div className="ai-suggestion-actions">
                          <input
                            aria-label={t("ai.suggestion.decisionNoteAria", { id: s.id })}
                            placeholder={t("ai.suggestion.decisionNotePlaceholder")}
                            value={notes[s.id] || ""}
                            onChange={(e) => setNotes((prev) => ({ ...prev, [s.id]: e.target.value }))}
                          />
                          {canConfirm && (
                            <button className="btn primary" disabled={busy} onClick={() => decide(s.id, "confirm")}>
                              {t("ai.action.confirm")}
                            </button>
                          )}
                          {(s.status === "suggested" || s.status === "confirmed") && (
                            <button className="btn" disabled={busy} onClick={() => decide(s.id, "dispute")}>
                              {t("ai.action.dispute")}
                            </button>
                          )}
                          {(s.status === "suggested" || s.status === "disputed") && (
                            <button className="btn ghastly" disabled={busy} onClick={() => decide(s.id, "reject")}>
                              {t("ai.action.reject")}
                            </button>
                          )}
                        </div>
                      )}
                    </article>
                  );
                })}
              </div>
            )}
          </div>
        </section>

        <aside className="ai-side-col">
          <div className="card ai-panel-card">
            <div className="section-head">
              <div>
                <h3>{t("ai.autonomy.title")}</h3>
                <p className="muted small">
                  {t("ai.autonomy.desc")}
                </p>
              </div>
            </div>
            <div className="ai-form-grid">
              <label className="field">
                <span>{t("ai.mode.label")}</span>
                <select value={mode} onChange={(e) => { autonomyDirtyRef.current = true; setMode(e.target.value); }} disabled={autonomy?.locked}>
                  <option value="review">{t("ai.mode.option.review")}</option>
                  <option value="cruise">{t("ai.mode.option.cruise")}</option>
                  {showAdvanced && <option value="full_auto">{t("ai.mode.option.fullAuto")}</option>}
                </select>
              </label>
              <label className="field">
                <span>{t("ai.autonomy.confirmPhraseLabel")}</span>
                <input
                  placeholder="ENABLE CRUISE / ENABLE FULL AUTO"
                  value={confirmPhrase}
                  onChange={(e) => setConfirmPhrase(e.target.value)}
                  disabled={autonomy?.locked}
                />
              </label>
              <label className="field">
                <span>{t("ai.autonomy.minConfidence")}</span>
                <input type="number" min="0" max="1" step="0.01"
                  value={minConfidence}
                  onChange={(e) => { autonomyDirtyRef.current = true; setMinConfidence(e.target.value); }}
                  disabled={autonomy?.locked} />
              </label>
              <label className="field">
                <span>{t("ai.autonomy.maxPerRun")}</span>
                <input type="number" min="1" max="1000"
                  value={perRun}
                  onChange={(e) => { autonomyDirtyRef.current = true; setPerRun(e.target.value); }}
                  disabled={autonomy?.locked} />
              </label>
              <label className="field">
                <span>{t("ai.autonomy.maxPerSource")}</span>
                <input type="number" min="1" max="1000"
                  value={perSource}
                  onChange={(e) => { autonomyDirtyRef.current = true; setPerSource(e.target.value); }}
                  disabled={autonomy?.locked} />
              </label>
              <label className="check-row">
                <input type="checkbox" checked={requireConsent}
                  onChange={(e) => { autonomyDirtyRef.current = true; setRequireConsent(e.target.checked); }}
                  disabled={autonomy?.locked} />
                <span>{t("ai.autonomy.requireConsent")}</span>
              </label>
              <CodePicker
                testId="policy-allowed-codes"
                label={t("ai.autonomy.allowedCodesLabel")}
                hint={t("ai.autonomy.allowedCodesHint")}
                allowAllHint={t("ai.autonomy.allowedCodesEmpty")}
                selected={allowedCodes}
                options={codeOptions}
                onChange={(ids) => { autonomyDirtyRef.current = true; setAllowedCodes(ids); }}
                disabled={!!autonomy?.locked}
              />
              <CodePicker
                testId="policy-denied-codes"
                label={t("ai.autonomy.deniedCodesLabel")}
                hint={t("ai.autonomy.deniedCodesHint")}
                allowAllHint={t("ai.autonomy.deniedCodesEmpty")}
                selected={deniedCodes}
                options={codeOptions}
                onChange={(ids) => { autonomyDirtyRef.current = true; setDeniedCodes(ids); }}
                disabled={!!autonomy?.locked}
              />
              <div className="span-2 muted small policy-summary" data-testid="policy-summary">
                {allowedExhausted || (allowedCodes.length > 0
                  && allowedCodes.every((id) => !codeOptions.some((o) => o.id === id)))
                  // Contract-test anchor: no allowed codes remain
                  ? t("ai.autonomy.summaryExhausted")
                  : allowedCodes.length === 0 && deniedCodes.length === 0
                  ? t("ai.autonomy.summaryAllEligible")
                  : allowedCodes.length === 0
                    ? t("ai.autonomy.summaryOnlyDenied", {
                      count: deniedCodes.length,
                      codes: deniedCodes.map((id) => codeOptions.find((o) => o.id === id)?.name
                        || t("ai.codePicker.unavailable")).join(", "),
                    })
                    : t("ai.autonomy.summaryOnlyAllowed", {
                      count: allowedCodes.length,
                      codes: allowedCodes.map((id) => codeOptions.find((o) => o.id === id)?.name
                        || t("ai.codePicker.unavailable")).join(", "),
                      excluded: deniedCodes.length
                        ? t("ai.autonomy.summaryExcludingDenied", { count: deniedCodes.length })
                        : "",
                    })}
              </div>
            </div>
            <details className="ai-advanced" open={showAdvanced}
              onToggle={(e) => setShowAdvanced((e.target as HTMLDetailsElement).open)}>
              <summary>{t("ai.autonomy.advancedSummary")}</summary>
              <label className="field">
                <span>{t("ai.autonomy.expiryLabel")}</span>
                <input value={expiry} onChange={(e) => setExpiry(e.target.value)} />
              </label>
            </details>
            <div className="row tight">
              <button className="btn primary" disabled={busy || autonomy?.locked} onClick={saveAutonomy}>
                {t("ai.autonomy.save")}
              </button>
              <button className="btn" disabled={busy || autonomy?.locked} onClick={evaluate}>
                {t("ai.autonomy.evaluate")}
              </button>
            </div>
          </div>

          <div className="card ai-panel-card">
            <div className="section-head">
              <div>
                <h3>{t("ai.exception.title")}</h3>
                <p className="muted small">{t("ai.exception.desc")}</p>
              </div>
              <select value={exceptionFilter} aria-label={t("ai.exception.filterAria")}
                onChange={(e) => {
                  const next = e.target.value;
                  setExceptionFilter(next);
                  void run(async () => { await refreshExceptions(next); });
                }}>
                <option value="open">{t("ai.exception.filter.open")}</option>
                <option value="resolved">{t("ai.exception.filter.resolved")}</option>
                <option value="dismissed">{t("ai.exception.filter.dismissed")}</option>
                <option value="stale">{t("ai.exception.filter.stale")}</option>
                <option value="all">{t("ai.exception.filter.all")}</option>
              </select>
            </div>
            {exceptions.length === 0 ? (
              <div className="privacy-empty muted"><p>{t("ai.exception.empty")}</p></div>
            ) : exceptions.map((exc) => (
              <div key={exc.id} className="ai-exception">
                <div>
                  <strong>{exc.reason}</strong>
                  <span className={`ai-status ${exc.status}`}>{exceptionStatusLabel(exc.status)}</span>
                  <div className="muted small">
                    {exc.resolution ? t("ai.exception.resolution", { resolution: exc.resolution }) : ""}
                    {t("ai.exception.refs", {
                      suggestion: exc.suggestion_id.slice(0, 8),
                      source: exc.source_id.slice(0, 8),
                    })}
                  </div>
                </div>
                {exc.status === "open" && (
                  <div className="row tight">
                    <button className="btn small primary" disabled={busy || autonomy?.locked}
                      onClick={() => resolveExc(exc.id, "confirm")}>{t("ai.action.confirm")}</button>
                    <button className="btn small" disabled={busy || autonomy?.locked}
                      onClick={() => resolveExc(exc.id, "reject")}>{t("ai.action.reject")}</button>
                    <button className="btn small" disabled={busy || autonomy?.locked}
                      onClick={() => resolveExc(exc.id, "dismiss")}>{t("ai.action.dismiss")}</button>
                  </div>
                )}
              </div>
            ))}
          </div>

          <div className="card ai-panel-card">
            <div className="section-head">
              <div>
                <h3>{t("ai.lock.title")}</h3>
                <p className="muted small">
                  {t("ai.lock.desc")}
                </p>
              </div>
            </div>
            {autonomy?.locked ? (
              <>
                <p className="muted small">
                  {autonomy.locked_reason
                    ? t("ai.lock.lockedReason", { reason: autonomy.locked_reason })
                    : t("ai.lock.locked")}
                </p>
                <div className="row tight">
                  <input placeholder="UNLOCK AUTONOMY"
                    aria-label={t("ai.lock.unlockAria")} value={unlockPhrase}
                    onChange={(e) => setUnlockPhrase(e.target.value)} />
                  <button className="btn" disabled={busy} onClick={() => lockToggle(false)}>
                    {t("ai.action.unlock")}
                  </button>
                </div>
              </>
            ) : (
              <div className="row tight">
                <input placeholder={t("ai.lock.reasonPlaceholder")}
                  aria-label={t("ai.lock.reasonAria")} value={lockReason}
                  onChange={(e) => setLockReason(e.target.value)} />
                <button className="btn ghastly" disabled={busy} onClick={() => lockToggle(true)}>
                  {t("ai.action.lock")}
                </button>
              </div>
            )}
          </div>

          <div className="card ai-panel-card">
            <div className="section-head">
              <div>
                <h3>{t("ai.statement.title")}</h3>
                <p className="muted small">
                  {t("ai.statement.desc")}
                </p>
              </div>
            </div>
            {statement && (
              <>
                <div className="ai-statement-facts muted small">
                  {t("ai.statement.facts", {
                    runs: statement.runs,
                    human: statement.confirmed_by_human,
                    policy: statement.confirmed_by_autonomy,
                  })}
                  {statement.human_confirmed_only ? t("ai.statement.humanOnlySuffix") : ""}
                </div>
                <textarea
                  className="ai-statement-draft"
                  aria-label={t("ai.statement.draftAria")}
                  rows={7}
                  maxLength={20000}
                  value={draftText}
                  placeholder={t("ai.statement.draftPlaceholder")}
                  onChange={(e) => { statementDirtyRef.current = true; setDraftText(e.target.value); }}
                />
                <div className="row tight">
                  <button className="btn primary" disabled={busy} onClick={saveDraft}>
                    {t("ai.action.saveDraft")}
                  </button>
                  <select aria-label={t("ai.statement.exportAria")} value={exportFormat}
                    onChange={(e) => setExportFormat(e.target.value)}>
                    <option value="md">Markdown</option>
                    <option value="html">HTML</option>
                    <option value="docx">Word</option>
                    <option value="xlsx">Excel</option>
                    <option value="pdf">PDF</option>
                    <option value="json">JSON</option>
                  </select>
                  <button className="btn" disabled={busy} onClick={downloadDraft}>
                    {t("ai.action.download")}
                  </button>
                </div>
              </>
            )}
          </div>

          <div className="card ai-panel-card">
            <div className="section-head"><h3>{t("ai.runs.title")}</h3></div>
            {runs.length === 0 ? (
              <div className="privacy-empty muted"><p>{t("ai.runs.empty")}</p></div>
            ) : (
              <ul className="ai-run-list">
                {runs.slice(0, 8).map((r) => (
                  <li key={r.id}>
                    <strong>
                      {r.provider || t("ai.runs.providerFallback")} / {r.model || t("ai.runs.modelFallback")}
                    </strong>
                    <span className="muted small">
                      {r.prompt_name || "coding"} · {String(r.created_at || "").replace("T", " ").replace("Z", "")}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </aside>
      </div>
    </div>
  );
}
