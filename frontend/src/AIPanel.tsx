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
    return opt ? `${opt.name}${opt.nickname ? ` (${opt.nickname})` : ""}` : "Unavailable code";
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
          <span className="muted small">{allowAllHint || "None selected"}</span>
        )}
        {selected.map((id) => {
          const opt = byId.get(id);
          return (
            <span key={id} className={`source-chip code-policy-chip${opt ? "" : " missing"}`}
              title={opt ? opt.path : "No longer in the codebook"} data-code-id={id}>
              <span className="code-policy-dot"
                style={{ background: colorCss(opt?.color_argb ?? null) }} />
              {labelFor(id)}
              <button type="button" className="chip-remove"
                aria-label={`Remove ${labelFor(id)}`} disabled={disabled}
                onClick={() => remove(id)}>×</button>
            </span>
          );
        })}
      </div>
      <div className="code-policy-search">
        <input
          value={query}
          placeholder="Search codable codes by name, path or nickname…"
          disabled={disabled}
          aria-label={`${label} search`}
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
            aria-label={`${label} options`}>
            {matches.length === 0 ? (
              <div className="muted small code-policy-empty">
                {options.length === 0
                  ? "No codable theme codes yet."
                  : "No matching codable codes."}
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
          setNotice("AI-use statement draft refreshed after a project/privacy change.");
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
    }, enabled ? "AI enabled for this project" : "AI disabled");
  };

  const toggleCodeDescriptions = (include: boolean) => {
    void run(async () => {
      const st = await apiV1.setAiCodeDescriptions(include);
      setSettings(st);
    }, include
      ? "Code descriptions will be included in provider requests (disclosed in preview)"
      : "Code descriptions will not be sent to AI providers");
  };

  const decide = (id: string, action: "confirm" | "reject" | "dispute") => {
    void run(async () => {
      const body = { note: notes[id] || "", user_id: actorId || undefined };
      if (action === "confirm") await apiV1.confirmSuggestion(id, body);
      else if (action === "reject") await apiV1.rejectSuggestion(id, body);
      else await apiV1.disputeSuggestion(id, body);
      await refreshAll();
    }, action === "confirm" ? "Suggestion confirmed — coding reference created"
      : action === "reject" ? "Suggestion rejected" : "Suggestion disputed");
  };

  const saveAutonomy = () => {
    if (!autonomy) return;
    void run(async () => {
      const known = new Set(codeOptions.map((o) => o.id));
      const staleAllowed = allowedCodes.filter((id) => !known.has(id));
      const staleDenied = deniedCodes.filter((id) => !known.has(id));
      if (staleAllowed.length || staleDenied.length) {
        setNotice("Removed unavailable code(s) from the policy after a code merge/delete or category change.");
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
    }, "Autonomy settings saved");
  };

  const evaluate = () => {
    void run(async () => {
      const res = await apiV1.evaluateAutonomy({ user_id: actorId });
      const confirmed = Array.isArray(res.auto_confirmed) ? res.auto_confirmed.length : 0;
      const rejected = Array.isArray(res.auto_rejected) ? res.auto_rejected.length : 0;
      const queued = Array.isArray(res.exceptions) ? res.exceptions.length : 0;
      setNotice(`Evaluated ${res.evaluated ?? 0}: ${confirmed} confirmed, ${rejected} rejected, ${queued} queued.`);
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
    }, `Exception ${action}ed`);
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
    }, locked ? "Autonomy locked" : "Autonomy unlocked");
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
    }, "AI use statement draft saved");
  };

  const downloadDraft = () => {
    void run(async () => {
      const name = await apiV1.downloadStatement(exportFormat);
      setNotice(`Downloaded ${name}`);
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
      setProviderNotice("Provider preview expired — preview again before running.");
    }, remaining);
    return () => window.clearTimeout(timer);
  }, [providerPreview, providerExpiresAt]);

  const previewProviderRun = async () => {
    if (!provSourceId) {
      setProviderError("Choose a source first.");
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
    setProviderNotice("Building preview…");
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
        setProviderNotice("Provider preview expired before it arrived — preview again.");
        return;
      }
      setProviderPreview(pv);
      setProviderSignature(signature);
      setProviderExpiresAt(expiresAt);
      setProviderExpiredTick(false);
      setProviderNotice("Data preview ready — nothing has been sent yet.");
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
      setProviderError("Preview the data and grant consent first.");
      return;
    }
    if (providerExpiredTick || Date.now() >= providerExpiresAt) {
      setProviderPreview(null);
      setProviderExpiredTick(true);
      setProviderError("Preview expired — preview again before running.");
      return;
    }
    const payload = providerPayload();
    if (JSON.stringify(payload) !== providerSignature) {
      setProviderPreview(null);
      setProviderError("The source or provider settings changed — preview again.");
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
    setProviderNotice("Running provider…");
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
    setProviderNotice(`Provider run complete — ${list.length} suggestion(s) created. Review and confirm each below.`);
    clearActiveProviderRun(rid);
    providerRequestIdRef.current = "";
    setProviderBusy(false);
    setProviderRequestId("");
    try {
      await refreshAll();
    } catch (e) {
      setProviderError(
        `Provider run completed, but refreshing the workspace failed: `
        + (e instanceof Error ? e.message : String(e)),
      );
    }
  };

  const cancelProvider = async () => {
    const rid = providerRequestIdRef.current || providerRequestId;
    if (!rid) return;
    try {
      await apiV1.cancelProviderRun({ request_id: rid });
      if (providerRequestIdRef.current !== rid) return;
      setProviderNotice("Cancellation requested — waiting for provider…");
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
    return <div className="page privacy-page"><div className="loading">Loading AI workspace…</div></div>;
  }

  return (
    <div className="page privacy-page ai-page">
      <div className="page-head">
        <div>
          <h2>AI review &amp; autonomy</h2>
          <p className="muted">
            Review grounded suggestions, configure the deterministic autonomy policy, work the exception queue and edit the AI-use statement. Human confirmation stays the default.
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
            <span>Project AI enabled</span>
          </label>
          <label className="check-row"
            title="When enabled, code descriptions are included in the codebook data sent to a provider and disclosed in the preview.">
            <input
              type="checkbox"
              data-testid="ai-include-code-descriptions"
              checked={!!settings?.include_code_descriptions}
              disabled={busy || !!autonomy?.locked}
              onChange={(e) => toggleCodeDescriptions(e.target.checked)}
            />
            <span>Send code descriptions</span>
          </label>
          <button className="btn ghost" disabled={busy} onClick={() => void refreshAll()}>
            Refresh
          </button>
        </div>
      </div>

      {loadError && <div className="card privacy-error">{loadError}</div>}
      {notice && <div className="card ai-notice">{notice}</div>}

      <div className="ai-summary-grid">
        <div className="card ai-summary">
          <span className="muted small">Mode</span>
          <strong>{autonomy?.mode || settings?.autonomy_mode || "review"}</strong>
          <small>{autonomy?.locked ? "Locked by administrator" : "Unlocked"}</small>
        </div>
        <div className="card ai-summary">
          <span className="muted small">Suggestions awaiting decision</span>
          <strong>{suggestions.filter((s) => s.status === "suggested" || s.status === "disputed").length}</strong>
          <small>{suggestions.length} total · {runs.length} runs</small>
        </div>
        <div className="card ai-summary">
          <span className="muted small">Open exceptions</span>
          <strong>{autonomy?.exceptions.open ?? 0}</strong>
          <small>{autonomy?.exceptions.total ?? 0} total</small>
        </div>
        <div className="card ai-summary">
          <span className="muted small">Active AI references</span>
          <strong>{statement?.active_confirmed_references ?? 0}</strong>
          <small>{statement?.confirmed_by_human ?? 0} human · {statement?.confirmed_by_autonomy ?? 0} policy</small>
        </div>
      </div>

      <section className="card ai-panel-card ai-provider-card">
        <div className="section-head">
          <div>
            <h3>Provider run (consent-gated)</h3>
            <p className="muted small">
              Preview the exact source text, codebook, effective instructions and request payload before any network call. A one-use consent token is required for each run.
            </p>
          </div>
          <button className="btn ghost small" aria-expanded={providerOpen}
            onClick={() => setProviderOpen((v) => !v)}>
            {providerOpen ? "Hide provider run" : "Provider run"}
          </button>
        </div>
        {providerOpen && (
          <div className="provider-config">
            {!settings?.enabled && (
              <div className="ai-notice">Project AI is disabled — enable it above before running a provider.</div>
            )}
            <div className="row tight">
              <label className="field"><span>Source</span>
                <select aria-label="Provider source" value={provSourceId}
                  onChange={(e) => setProvSourceId(e.target.value)}>
                  <option value="">Choose a source…</option>
                  {sources.map((s) => (
                    <option key={s.item_id} value={s.item_id}>{s.name}</option>
                  ))}
                </select>
              </label>
              <label className="field"><span>Provider</span>
                <select aria-label="Provider kind" value={provKind}
                  onChange={(e) => setProvKind(e.target.value)}>
                  <option value="openai_compatible">OpenAI-compatible</option>
                  <option value="ollama">Ollama (local)</option>
                  <option value="n1s">n1s.ai preset</option>
                </select>
              </label>
              <label className="field"><span>Base URL</span>
                <input aria-label="Provider base URL" value={provBase}
                  placeholder="https://api.example.com/v1"
                  onChange={(e) => setProvBase(e.target.value)} />
              </label>
              <label className="field"><span>Model</span>
                <input aria-label="Provider model" value={provModel}
                  placeholder="model name"
                  onChange={(e) => setProvModel(e.target.value)} />
              </label>
              <label className="field"><span>API key env (optional)</span>
                <input aria-label="Provider API key env" value={provKeyEnv}
                  placeholder="OPENAI_API_KEY"
                  onChange={(e) => setProvKeyEnv(e.target.value)} />
              </label>
            </div>
            <div className="row tight">
              <label className="field"><span>Prompt name</span>
                <input aria-label="Provider prompt name" value={provPromptName}
                  maxLength={100}
                  onChange={(e) => setProvPromptName(e.target.value)} />
              </label>
              <label className="field grow"><span>Prompt template (optional)</span>
                <input aria-label="Provider prompt template" value={provPromptTemplate}
                  maxLength={20000}
                  placeholder="Optional coding instructions…"
                  onChange={(e) => setProvPromptTemplate(e.target.value)} />
              </label>
            </div>
            <div className="row tight">
              <button className="btn ghost small" aria-label="Preview provider data"
                disabled={providerBusy || !provSourceId}
                onClick={() => void previewProviderRun()}>
                Preview data to send
              </button>
              <button className="btn primary small" aria-label="Run provider"
                disabled={providerBusy || !settings?.enabled || !providerPreview
                  || providerExpired}
                onClick={() => void runProvider()}>
                {providerBusy ? "Running…" : "Generate suggestions"}
              </button>
              {providerBusy && providerRequestId && (
                <button className="btn danger small" onClick={() => void cancelProvider()}>
                  Cancel run
                </button>
              )}
              {providerNotice && <span className="muted small" role="status">{providerNotice}</span>}
            </div>
            {providerError && <div className="card privacy-error" role="alert">{providerError}</div>}
            {providerPreview && (
              <div className={`ai-consent-box ${providerPreview.outside_localhost ? "" : "local"}`}
                role="region" aria-label="Provider data preview">
                <strong>
                  {providerExpired
                    ? "Preview expired — preview again before running"
                    : providerPreview.outside_localhost
                      ? "Network data preview"
                      : "Local data preview"}
                </strong>
                <div className="small">
                  {providerPreview.outside_localhost
                    ? `This data will leave localhost and be sent to ${String(providerPreview.request_preview?.url || "")}.`
                    : `Local provider at ${String(providerPreview.request_preview?.url || "")}; no external network destination.`}
                  {" "}Model: {String(providerPreview.request_preview?.model || "")}.
                  {" "}Source: {providerPreview.data_scope?.source_name || providerPreview.data_scope?.source_id || ""}
                  {" "}({providerPreview.data_scope?.source_chars ?? 0} chars)
                  {" "}· codebook entries: {providerPreview.data_scope?.codebook_entries ?? 0}
                  {" "}(code descriptions: {providerPreview.data_scope?.code_description_included
                    ? `sent (${providerPreview.data_scope?.code_descriptions_sent ?? 0})`
                    : "not sent"})
                  {" "}· prompt: {providerPreview.data_scope?.prompt_name || "coding"}.
                  {" "}Credential: {providerPreview.credential_source || "none"} (value never stored).
                </div>
                <details>
                  <summary>
                    Source text to send ({providerPreview.data_scope?.source_chars ?? 0} chars
                    {providerPreview.data_scope?.preview_truncated ? ", preview truncated" : ""})
                  </summary>
                  <pre className="ai-consent-text">{providerPreview.data_scope?.source_text
                    || providerPreview.data_scope?.source_preview || ""}</pre>
                </details>
                <details>
                  <summary>Codebook and effective instructions</summary>
                  <pre className="ai-consent-text">{JSON.stringify(
                    providerPreview.data_scope?.codebook || [], null, 2)}
                    {"\n\n"}{providerPreview.data_scope?.effective_instructions || ""}</pre>
                </details>
                <details>
                  <summary>Exact request payload (messages / model / limits)</summary>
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
                <h3>Suggestions</h3>
                <p className="muted small">Quotes are verbatim-grounded before confirmation is allowed.</p>
              </div>
              <select
                aria-label="Suggestion status filter"
                value={statusFilter}
                onChange={(e) => setStatusFilter(e.target.value)}
              >
                <option value="open">Awaiting decision</option>
                <option value="all">All statuses</option>
                {STATUS_ORDER.map((s) => <option key={s} value={s}>{s}</option>)}
              </select>
            </div>
            {filteredSuggestions.length === 0 ? (
              <div className="privacy-empty muted">
                <p>No suggestions match this filter.</p>
              </div>
            ) : (
              <div className="ai-suggestions-list">
                {filteredSuggestions.map((s) => {
                  const grounded = Number(s.grounded) === 1 || s.grounded === true;
                  const canConfirm = s.status === "suggested" && grounded && !!s.code_id;
                  return (
                    <article key={s.id} className={`ai-suggestion status-${s.status}`}>
                      <div className="ai-suggestion-head">
                        <span className={`ai-status ${s.status}`}>{s.status}</span>
                        <strong>{s.code_name || "(no code)"}</strong>
                        <span className="muted small">{s.source_name || s.source_id}</span>
                        <span className="muted small">confidence {s.confidence == null ? "—" : `${Math.round(Number(s.confidence) * 100)}%`}</span>
                      </div>
                      <blockquote>{s.quote}</blockquote>
                      {s.rationale && <p className="muted small">{s.rationale}</p>}
                      <div className="ai-suggestion-meta muted small">
                        {grounded ? "✓ Verbatim grounded" : "Not grounded"} · span {s.start_x ?? 0}–{(s.start_x ?? 0) + (s.length_x ?? 0)}
                        {s.decided_at ? ` · decided by ${s.decided_by_name || "user"} ${String(s.decided_at).replace("T", " ").replace("Z", "")}` : ""}
                        {s.decision_note ? ` — ${s.decision_note}` : ""}
                      </div>
                      {(s.status === "suggested" || s.status === "confirmed" || s.status === "disputed") && (
                        <div className="ai-suggestion-actions">
                          <input
                            aria-label={`Decision note for ${s.id}`}
                            placeholder="Decision note (optional)"
                            value={notes[s.id] || ""}
                            onChange={(e) => setNotes((prev) => ({ ...prev, [s.id]: e.target.value }))}
                          />
                          {canConfirm && (
                            <button className="btn primary" disabled={busy} onClick={() => decide(s.id, "confirm")}>
                              Confirm
                            </button>
                          )}
                          {(s.status === "suggested" || s.status === "confirmed") && (
                            <button className="btn" disabled={busy} onClick={() => decide(s.id, "dispute")}>
                              Dispute
                            </button>
                          )}
                          {(s.status === "suggested" || s.status === "disputed") && (
                            <button className="btn ghastly" disabled={busy} onClick={() => decide(s.id, "reject")}>
                              Reject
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
                <h3>Autonomy policy</h3>
                <p className="muted small">
                  Deterministic rules only; every policy decision is audited and undoable. Cruise and full-auto require an explicit phrase.
                </p>
              </div>
            </div>
            <div className="ai-form-grid">
              <label className="field">
                <span>Mode</span>
                <select value={mode} onChange={(e) => { autonomyDirtyRef.current = true; setMode(e.target.value); }} disabled={autonomy?.locked}>
                  <option value="review">review (human confirms every item)</option>
                  <option value="cruise">cruise (policy auto-confirms; exceptions queued)</option>
                  {showAdvanced && <option value="full_auto">full_auto (owner + expiry)</option>}
                </select>
              </label>
              <label className="field">
                <span>Confirmation phrase</span>
                <input
                  placeholder="ENABLE CRUISE / ENABLE FULL AUTO"
                  value={confirmPhrase}
                  onChange={(e) => setConfirmPhrase(e.target.value)}
                  disabled={autonomy?.locked}
                />
              </label>
              <label className="field">
                <span>Min confidence</span>
                <input type="number" min="0" max="1" step="0.01"
                  value={minConfidence}
                  onChange={(e) => { autonomyDirtyRef.current = true; setMinConfidence(e.target.value); }}
                  disabled={autonomy?.locked} />
              </label>
              <label className="field">
                <span>Max confirms / run</span>
                <input type="number" min="1" max="1000"
                  value={perRun}
                  onChange={(e) => { autonomyDirtyRef.current = true; setPerRun(e.target.value); }}
                  disabled={autonomy?.locked} />
              </label>
              <label className="field">
                <span>Max confirms / source</span>
                <input type="number" min="1" max="1000"
                  value={perSource}
                  onChange={(e) => { autonomyDirtyRef.current = true; setPerSource(e.target.value); }}
                  disabled={autonomy?.locked} />
              </label>
              <label className="check-row">
                <input type="checkbox" checked={requireConsent}
                  onChange={(e) => { autonomyDirtyRef.current = true; setRequireConsent(e.target.checked); }}
                  disabled={autonomy?.locked} />
                <span>Require active AI-processing consent</span>
              </label>
              <CodePicker
                testId="policy-allowed-codes"
                label="Allowed codes"
                hint="Only these codable theme codes may be auto-confirmed; empty allows all."
                allowAllHint="All codable theme codes allowed"
                selected={allowedCodes}
                options={codeOptions}
                onChange={(ids) => { autonomyDirtyRef.current = true; setAllowedCodes(ids); }}
                disabled={!!autonomy?.locked}
              />
              <CodePicker
                testId="policy-denied-codes"
                label="Denied codes"
                hint="These codable theme codes are never auto-confirmed (deny wins on overlap)."
                allowAllHint="No codes denied"
                selected={deniedCodes}
                options={codeOptions}
                onChange={(ids) => { autonomyDirtyRef.current = true; setDeniedCodes(ids); }}
                disabled={!!autonomy?.locked}
              />
              <div className="span-2 muted small policy-summary" data-testid="policy-summary">
                {allowedExhausted || (allowedCodes.length > 0
                  && allowedCodes.every((id) => !codeOptions.some((o) => o.id === id)))
                  ? "Effective policy: no allowed codes remain after a merge/delete or category change — automatic confirmation is blocked until you choose allowed codes."
                  : allowedCodes.length === 0 && deniedCodes.length === 0
                  ? "Effective policy: every codable theme code is eligible; confidence and per-run/source caps still apply."
                  : allowedCodes.length === 0
                    ? `Effective policy: all codable theme codes except ${deniedCodes.length} denied (${deniedCodes.map((id) => codeOptions.find((o) => o.id === id)?.name || "Unavailable code").join(", ")}).`
                    : `Effective policy: only ${allowedCodes.length} allowed code(s) (${allowedCodes.map((id) => codeOptions.find((o) => o.id === id)?.name || "Unavailable code").join(", ")})${deniedCodes.length ? `, excluding ${deniedCodes.length} denied` : ""}.`}
              </div>
            </div>
            <details className="ai-advanced" open={showAdvanced}
              onToggle={(e) => setShowAdvanced((e.target as HTMLDetailsElement).open)}>
              <summary>Advanced: full-auto authorization</summary>
              <label className="field">
                <span>Expires at (UTC YYYY-MM-DDTHH:MM:SSZ, max 30 days)</span>
                <input value={expiry} onChange={(e) => setExpiry(e.target.value)} />
              </label>
            </details>
            <div className="row tight">
              <button className="btn primary" disabled={busy || autonomy?.locked} onClick={saveAutonomy}>
                Save autonomy settings
              </button>
              <button className="btn" disabled={busy || autonomy?.locked} onClick={evaluate}>
                Evaluate pending suggestions
              </button>
            </div>
          </div>

          <div className="card ai-panel-card">
            <div className="section-head">
              <div>
                <h3>Exception queue</h3>
                <p className="muted small">Safety and low-confidence items that need a human decision.</p>
              </div>
              <select value={exceptionFilter} aria-label="Exception filter"
                onChange={(e) => {
                  const next = e.target.value;
                  setExceptionFilter(next);
                  void run(async () => { await refreshExceptions(next); });
                }}>
                <option value="open">Open</option>
                <option value="resolved">Resolved</option>
                <option value="dismissed">Dismissed</option>
                <option value="stale">Stale</option>
                <option value="all">All</option>
              </select>
            </div>
            {exceptions.length === 0 ? (
              <div className="privacy-empty muted"><p>No exceptions in this filter.</p></div>
            ) : exceptions.map((exc) => (
              <div key={exc.id} className="ai-exception">
                <div>
                  <strong>{exc.reason}</strong>
                  <span className={`ai-status ${exc.status}`}>{exc.status}</span>
                  <div className="muted small">
                    {exc.resolution ? `resolution: ${exc.resolution} · ` : ""}
                    suggestion {exc.suggestion_id.slice(0, 8)} · source {exc.source_id.slice(0, 8)}
                  </div>
                </div>
                {exc.status === "open" && (
                  <div className="row tight">
                    <button className="btn small primary" disabled={busy || autonomy?.locked}
                      onClick={() => resolveExc(exc.id, "confirm")}>Confirm</button>
                    <button className="btn small" disabled={busy || autonomy?.locked}
                      onClick={() => resolveExc(exc.id, "reject")}>Reject</button>
                    <button className="btn small" disabled={busy || autonomy?.locked}
                      onClick={() => resolveExc(exc.id, "dismiss")}>Dismiss</button>
                  </div>
                )}
              </div>
            ))}
          </div>

          <div className="card ai-panel-card">
            <div className="section-head">
              <div>
                <h3>Administrator lock</h3>
                <p className="muted small">
                  Locking freezes autonomy settings, AI toggle, policy evaluation and queue actions. Unlocking requires the owner and the phrase UNLOCK AUTONOMY.
                </p>
              </div>
            </div>
            {autonomy?.locked ? (
              <>
                <p className="muted small">
                  Locked{autonomy.locked_reason ? `: ${autonomy.locked_reason}` : ""}
                </p>
                <div className="row tight">
                  <input placeholder="UNLOCK AUTONOMY" aria-label="Type UNLOCK to unlock autonomy" value={unlockPhrase}
                    onChange={(e) => setUnlockPhrase(e.target.value)} />
                  <button className="btn" disabled={busy} onClick={() => lockToggle(false)}>Unlock</button>
                </div>
              </>
            ) : (
              <div className="row tight">
                <input placeholder="Lock reason (optional)" aria-label="Lock reason" value={lockReason}
                  onChange={(e) => setLockReason(e.target.value)} />
                <button className="btn ghastly" disabled={busy} onClick={() => lockToggle(true)}>Lock autonomy</button>
              </div>
            )}
          </div>

          <div className="card ai-panel-card">
            <div className="section-head">
              <div>
                <h3>AI-use statement</h3>
                <p className="muted small">
                  Editable methodological appendix; exports include counters, the draft narrative and human/autonomy breakdown.
                </p>
              </div>
            </div>
            {statement && (
              <>
                <div className="ai-statement-facts muted small">
                  {statement.runs} runs · {statement.confirmed_by_human} human-confirmed · {statement.confirmed_by_autonomy} policy-confirmed
                  {statement.human_confirmed_only ? " · human-confirmed only" : ""}
                </div>
                <textarea
                  className="ai-statement-draft"
                  aria-label="AI-use statement draft"
                  rows={7}
                  maxLength={20000}
                  value={draftText}
                  placeholder="Describe how AI was used, how suggestions were reviewed, and how conflicts were resolved…"
                  onChange={(e) => { statementDirtyRef.current = true; setDraftText(e.target.value); }}
                />
                <div className="row tight">
                  <button className="btn primary" disabled={busy} onClick={saveDraft}>Save draft</button>
                  <select aria-label="Statement export format" value={exportFormat}
                    onChange={(e) => setExportFormat(e.target.value)}>
                    <option value="md">Markdown</option>
                    <option value="html">HTML</option>
                    <option value="docx">Word</option>
                    <option value="xlsx">Excel</option>
                    <option value="pdf">PDF</option>
                    <option value="json">JSON</option>
                  </select>
                  <button className="btn" disabled={busy} onClick={downloadDraft}>Download</button>
                </div>
              </>
            )}
          </div>

          <div className="card ai-panel-card">
            <div className="section-head"><h3>Recent runs</h3></div>
            {runs.length === 0 ? (
              <div className="privacy-empty muted"><p>No AI runs recorded yet.</p></div>
            ) : (
              <ul className="ai-run-list">
                {runs.slice(0, 8).map((r) => (
                  <li key={r.id}>
                    <strong>{r.provider || "provider"} / {r.model || "model"}</strong>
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
