import { useEffect, useRef, useState } from "react";
import {
  apiV1,
  type ChatProviderPreview,
  type ChatSessionRow,
  type PromptRow,
  type SourceRow,
} from "./api";
import { ConfirmDialog } from "./components/Modal";
import { useI18n } from "./i18n";

interface Props {
  sources: SourceRow[];
  busy: boolean;
  privacyRevision?: number;
  knownPrivacyRevision?: number;
  privacyEpoch?: number;
  onChanged?: () => Promise<void> | void;
  run: (fn: () => Promise<void>, ok?: string) => Promise<void>;
}

const TASKS = [
  ["general", "prompt.task.general"],
  ["text", "prompt.task.text"],
  ["code", "prompt.task.code"],
  ["code_critic", "prompt.task.code_critic"],
  ["topic", "prompt.task.topic"],
  ["agent", "prompt.task.agent"],
] as const;

const TASK_KEYS: Record<string, string> = Object.fromEntries(
  TASKS.map(([value, key]) => [value, key]),
);

export default function PromptChatPanel({
  sources, busy, privacyRevision = 0, knownPrivacyRevision = 0,
  privacyEpoch = 0, onChanged, run,
}: Props) {
  const { t } = useI18n();
  const [prompts, setPrompts] = useState<PromptRow[]>([]);
  const [confirmDialog, setConfirmDialog] = useState<{
    title: string; message: string; confirmLabel?: string;
    danger?: boolean; onConfirm: () => void;
  } | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [name, setName] = useState("");
  const [task, setTask] = useState("general");
  const [body, setBody] = useState("");
  const [note, setNote] = useState("");
  const [sessions, setSessions] = useState<ChatSessionRow[]>([]);
  const [activeSession, setActiveSession] = useState<ChatSessionRow | null>(null);
  const [chatPromptId, setChatPromptId] = useState("");
  const [userId, setUserId] = useState("");
  const [message, setMessage] = useState("");
  const [sourceId, setSourceId] = useState("");
  const [notice, setNotice] = useState<string | null>(null);
  const [chatMode, setChatMode] = useState<"offline" | "provider">("offline");
  const [provKind, setProvKind] = useState("openai_compatible");
  const [provBase, setProvBase] = useState("");
  const [provModel, setProvModel] = useState("");
  const [provKeyEnv, setProvKeyEnv] = useState("");
  const [providerPreview, setProviderPreview] = useState<ChatProviderPreview | null>(null);
  const [providerSignature, setProviderSignature] = useState("");
  const [providerExpiresAt, setProviderExpiresAt] = useState(0);
  const [previewExpired, setPreviewExpired] = useState(false);
  const [sending, setSending] = useState(false);
  const sendLockRef = useRef(false);
  const composingRef = useRef(false);
  const chatEpochRef = useRef(0);
  const previewSeqRef = useRef(0);
  const livePreviewSignatureRef = useRef("");
  const editorVersionRef = useRef<number | null>(null);
  const editorBaseVersionRef = useRef<number | null>(null);
  const promptDraftStartedAtRef = useRef<string>(new Date().toISOString());
  const messageDraftStartedAtRef = useRef<string | null>(null);
  const privacyPrevRef = useRef(privacyRevision);
  const privacyTokenRef = useRef("");
  privacyTokenRef.current = `${Math.max(privacyRevision, knownPrivacyRevision)}:${privacyEpoch}`;
  const prevKnownPropRef = useRef(knownPrivacyRevision);
  const prevEpochPropRef = useRef(privacyEpoch);
  const promptLoadSeqRef = useRef(0);
  const editorEpochRef = useRef(0);
  const promptDraftRef = useRef({ name: "", task: "general", body: "", note: "" });
  promptDraftRef.current = { name, task, body, note };
  const sessionLoadSeqRef = useRef(0);
  const sessionDetailSeqRef = useRef(0);

  const taskLabel = (value: string) => {
    const key = TASK_KEYS[value];
    return key ? t(key) : value;
  };

  const scopeLabel = (value: string) => (
    value === "global" ? t("prompt.scope.global")
      : value === "project" ? t("prompt.scope.project")
        : value === "user" ? t("prompt.scope.user") : value
  );

  const roleLabel = (value: string) => (
    value === "user" ? t("prompt.role.user")
      : value === "assistant" ? t("prompt.role.assistant")
        : value === "system" ? t("prompt.role.system") : value
  );

  const loadPrompts = async (userId?: string): Promise<PromptRow[] | null> => {
    const seq = ++promptLoadSeqRef.current;
    const token = privacyTokenRef.current;
    const res = await apiV1.prompts(userId ? { user_id: userId } : undefined);
    const rows = res.prompts || [];
    // A superseded response (newer request or privacy token change) must
    // never update the library or be handed to an editor continuation.
    if (seq !== promptLoadSeqRef.current || token !== privacyTokenRef.current) {
      return null;
    }
    setPrompts(rows);
    if (!activeSession) {
      const general = rows.find((p) => p.key === "general") || null;
      setChatPromptId((prev) => prev || general?.id || "builtin:general");
    }
    return rows;
  };
  const loadSessions = async () => {
    const seq = ++sessionLoadSeqRef.current;
    const res = await apiV1.chatSessions();
    if (seq !== sessionLoadSeqRef.current) return;
    setSessions(res.sessions || []);
  };

  useEffect(() => {
    void loadPrompts().catch((e) => setNotice(e instanceof Error ? e.message : String(e)));
    void loadSessions().catch(() => {});
  }, []);

  const selectPrompt = (prompt: PromptRow) => {
    editorEpochRef.current += 1;
    setSelectedId(prompt.id);
    setName(prompt.name);
    setTask(prompt.task);
    setBody(prompt.body);
    setNote("");
    editorVersionRef.current = prompt.version;
    editorBaseVersionRef.current = prompt.version;
    promptDraftStartedAtRef.current = new Date().toISOString();
  };

  const newPrompt = () => {
    editorEpochRef.current += 1;
    setSelectedId(null);
    setName("");
    setTask("general");
    setBody("");
    setNote("");
    editorVersionRef.current = null;
    editorBaseVersionRef.current = null;
    promptDraftStartedAtRef.current = new Date().toISOString();
  };

  useEffect(() => {
    if (sourceId && !sources.some((s) => s.item_id === sourceId)) {
      setSourceId("");
    }
  }, [sources, sourceId]);

  useEffect(() => {
    if (!selectedId) return;
    const row = prompts.find((p) => p.id === selectedId);
    if (!row) {
      // The selected prompt is no longer visible in this user's layer (for
      // example after switching to another user's session): discard stale
      // editor fields rather than offering to create from them.
      newPrompt();
      return;
    }
    if (editorVersionRef.current !== null && row.version !== editorVersionRef.current) {
      setName(row.name);
      setTask(row.task);
      setBody(row.body);
      setNote("");
      editorVersionRef.current = row.version;
      editorBaseVersionRef.current = row.version;
      promptDraftStartedAtRef.current = new Date().toISOString();
      setNotice(t("prompt.notice.promptVersionRefreshed", { version: row.version }));
    }
  }, [prompts, selectedId]);

  useEffect(() => {
    const knownChanged = prevKnownPropRef.current !== knownPrivacyRevision;
    const epochChanged = prevEpochPropRef.current !== privacyEpoch;
    prevKnownPropRef.current = knownPrivacyRevision;
    prevEpochPropRef.current = privacyEpoch;
    if (privacyPrevRef.current === privacyRevision && !knownChanged && !epochChanged) return;
    privacyPrevRef.current = privacyRevision;
    setConfirmDialog(null);
    setMessage("");
    messageDraftStartedAtRef.current = null;
    setNotice(t("prompt.notice.privacyCleared"));
    const priorSelected = selectedId;
    const priorSession = activeSession;
    const privacyPrevToken = privacyTokenRef.current;
    // Clear stale editor/chat fields immediately, before any reload request:
    // an offline/failed reload must never leave pre-withdrawal text editable.
    newPrompt();
    chatEpochRef.current += 1;
    previewSeqRef.current += 1;
    setActiveSession(null);
    setPrompts([]);
    setSessions([]);
    setSourceId("");
    setProviderPreview(null);
    setProviderSignature("");
    setProviderExpiresAt(0);
    setPreviewExpired(false);
    // Invalidate any in-flight pre-withdrawal responses.
    promptLoadSeqRef.current += 1;
    sessionLoadSeqRef.current += 1;
    sessionDetailSeqRef.current += 1;
    const uid = priorSession?.user_id || userId;
    const restoreSeq = promptLoadSeqRef.current + 1;
    void loadPrompts(uid || undefined).then((rows) => {
      if (!rows) return;
      if (restoreSeq !== promptLoadSeqRef.current) return;
      if (privacyTokenRef.current !== privacyPrevToken) return;
      if (priorSelected) {
        const row = rows.find((p) => p.id === priorSelected);
        if (row) selectPrompt(row);
      }
    }).catch((e) => setNotice(e instanceof Error ? e.message : String(e)));
    void loadSessions().catch(() => {});
    if (priorSession) {
      const detailSeq = ++sessionDetailSeqRef.current;
      void apiV1.chatSession(priorSession.id).then((res) => {
        if (detailSeq !== sessionDetailSeqRef.current) return;
        setActiveSession(res.session);
        setUserId(res.session.user_id || "");
      }).catch(() => {
        if (detailSeq === sessionDetailSeqRef.current) setActiveSession(null);
      });
    }
  }, [privacyRevision, knownPrivacyRevision, privacyEpoch]);

  const generalPromptId =
    prompts.find((p) => p.key === "general")?.id || "builtin:general";
  const chatValue = chatPromptId || generalPromptId;
  const activePromptVersion =
    prompts.find((p) => p.id === chatValue)?.version ?? 0;

  useEffect(() => {
    previewSeqRef.current += 1;
    setProviderPreview(null);
    setProviderSignature("");
    setProviderExpiresAt(0);
    setPreviewExpired(false);
  }, [message, sourceId, chatPromptId, activeSession?.id, chatMode,
      provKind, provBase, provModel, provKeyEnv, privacyRevision,
      activePromptVersion]);

  useEffect(() => {
    if (!providerPreview || providerExpiresAt <= 0) return;
    const remaining = providerExpiresAt - Date.now();
    if (remaining <= 0) {
      setPreviewExpired(true);
      return;
    }
    const timer = window.setTimeout(() => {
      setPreviewExpired(true);
      setNotice(t("prompt.notice.previewExpired"));
    }, remaining);
    return () => window.clearTimeout(timer);
  }, [providerPreview, providerExpiresAt]);

  const providerBody = (text: string): Record<string, unknown> => {
    const provider: Record<string, string> = { kind: provKind };
    if (provBase.trim()) provider.base_url = provBase.trim();
    if (provModel.trim()) provider.model = provModel.trim();
    if (provKeyEnv.trim()) provider.api_key_env = provKeyEnv.trim();
    return {
      message: text,
      session_id: activeSession?.id,
      prompt_id: chatPromptId || undefined,
      source_ids: sourceId ? [sourceId] : [],
      user_id: activeSession?.user_id || userId || undefined,
      expected_privacy_revision: privacyRevision,
      draft_started_at: messageDraftStartedAtRef.current || new Date().toISOString(),
      provider,
      ...(activeSession ? {} : { title: text.slice(0, 80) }),
    };
  };

  const providerSignatureFor = (body: Record<string, unknown>): string =>
    JSON.stringify({ body, prompt_version: activePromptVersion });

  livePreviewSignatureRef.current = chatMode === "provider"
    ? providerSignatureFor(providerBody(message.trim()))
    : "";

  const previewProvider = () => {
    void run(async () => {
      const text = message.trim();
      if (!text) throw new Error(t("prompt.error.enterMessage"));
      if (!messageDraftStartedAtRef.current) {
        messageDraftStartedAtRef.current = new Date().toISOString();
      }
      const seq = ++previewSeqRef.current;
      const startedAt = Date.now();
      const body = providerBody(text);
      const signature = providerSignatureFor(body);
      setProviderPreview(null);
      setProviderSignature("");
      setProviderExpiresAt(0);
      setPreviewExpired(false);
      const res = await apiV1.previewChatProvider(body);
      if (seq !== previewSeqRef.current
          || privacyRevision !== privacyPrevRef.current
          || signature !== livePreviewSignatureRef.current) return;
      const ttlMs = Math.max(0, Number(res.expires_in_seconds || 0)) * 1000;
      const serverExpiry = Number(res.expires_at);
      const clientExpiry = startedAt + ttlMs;
      const expiresAt = Number.isFinite(serverExpiry) && serverExpiry > 0
        ? Math.min(clientExpiry, serverExpiry * 1000)
        : clientExpiry;
      if (expiresAt <= Date.now()) {
        setNotice(t("prompt.notice.previewExpiredBeforeArrival"));
        return;
      }
      setProviderPreview(res);
      setProviderSignature(signature);
      setProviderExpiresAt(expiresAt);
      setPreviewExpired(false);
      setNotice(t("prompt.notice.previewReady"));
    });
  };

  const savePrompt = () => {
    void run(async () => {
      if (!name.trim() || !body.trim()) throw new Error(t("prompt.error.nameBodyRequired"));
      const selected = prompts.find((p) => p.id === selectedId) || null;
      const tokenAtStart = privacyTokenRef.current;
      const promptSeqAtStart = promptLoadSeqRef.current;
      const editorEpochAtStart = editorEpochRef.current;
      const submittedPrompt = { name: name.trim(), task, body, note };
      let saved: PromptRow;
      if (selected) {
        const res = await apiV1.updatePrompt(selected.id, {
          name: name.trim(), body, note,
          user_id: selected.owner_id || userId || undefined,
          expected_version: editorBaseVersionRef.current ?? selected.version,
          expected_privacy_revision: privacyRevision,
          draft_started_at: promptDraftStartedAtRef.current,
        });
        if (privacyTokenRef.current !== tokenAtStart
            || privacyRevision !== privacyPrevRef.current
            || promptLoadSeqRef.current !== promptSeqAtStart) return;
        saved = res.prompt;
        setNotice(t("prompt.notice.promptSavedVersion", { version: saved.version }));
      } else {
        const res = await apiV1.createPrompt({
          name: name.trim(), task, body, note, scope: "project",
          user_id: userId || undefined,
          expected_privacy_revision: privacyRevision,
          draft_started_at: promptDraftStartedAtRef.current,
        });
        if (privacyTokenRef.current !== tokenAtStart
            || privacyRevision !== privacyPrevRef.current
            || promptLoadSeqRef.current !== promptSeqAtStart) return;
        saved = res.prompt;
        setNotice(t("prompt.notice.promptCreated"));
      }
      const rows = await loadPrompts(userId || activeSession?.user_id || undefined);
      if (!rows) return;
      if (privacyTokenRef.current !== tokenAtStart
          || privacyRevision !== privacyPrevRef.current) return;
      if (editorEpochRef.current !== editorEpochAtStart) return;
      const matched = rows.find((p) => p.id === saved.id) || saved;
      const livePrompt = promptDraftRef.current;
      const promptUnchanged = (
        livePrompt.name.trim() === submittedPrompt.name
        && livePrompt.task === submittedPrompt.task
        && livePrompt.body === submittedPrompt.body
        && livePrompt.note === submittedPrompt.note
      );
      if (promptUnchanged) {
        selectPrompt(matched);
      } else {
        // Keep newer edits made while save was pending.  The editor's base
        // version stays the version this client wrote (saved.version), so a
        // concurrent save by another client is detected as a conflict on the
        // next save instead of silently overwriting it with matched.version.
        setSelectedId(matched.id);
        editorVersionRef.current = matched.version;
        editorBaseVersionRef.current = saved.version;
      }
    });
  };

  const removePrompt = () => {
    const selected = prompts.find((p) => p.id === selectedId);
    if (!selected) return;
    const tokenAtOpen = privacyTokenRef.current;
    setConfirmDialog({
      title: t("prompt.confirm.deletePrompt", { name: selected.name }),
      message: t("prompt.confirm.deletePrompt", { name: selected.name }),
      confirmLabel: t("prompt.confirm.deletePromptConfirm"),
      danger: true,
      onConfirm: () => {
        setConfirmDialog(null);
        if (privacyTokenRef.current !== tokenAtOpen) return;
        void run(async () => {
          await apiV1.deletePrompt(selected.id, selected.owner_id || userId || undefined);
          if (privacyTokenRef.current !== tokenAtOpen
              || privacyRevision !== privacyPrevRef.current) return;
          setNotice(t("prompt.notice.promptDeleted"));
          const rows = await loadPrompts(userId || activeSession?.user_id || undefined);
          if (!rows) return;
          if (privacyTokenRef.current !== tokenAtOpen
              || privacyRevision !== privacyPrevRef.current) return;
          if (rows.length) selectPrompt(rows[0]);
          else newPrompt();
        });
      },
    });
  };

  const openSession = (session: ChatSessionRow) => {
    chatEpochRef.current += 1;
    sessionDetailSeqRef.current += 1;
    setActiveSession(session);
    setUserId(session.user_id || "");
    setChatPromptId(session.prompt_id || "");
    setMessage("");
    messageDraftStartedAtRef.current = null;
    setNotice(null);
    void loadPrompts(session.user_id || undefined).catch(
      (e) => setNotice(e instanceof Error ? e.message : String(e)),
    );
  };

  const loadSession = (id: string) => {
    void run(async () => {
      const seq = ++sessionDetailSeqRef.current;
      const res = await apiV1.chatSession(id);
      if (seq !== sessionDetailSeqRef.current) return;
      openSession(res.session);
    });
  };

  const send = () => {
    if (composingRef.current) return;
    void run(async () => {
      if (sendLockRef.current) return;
      sendLockRef.current = true;
      setSending(true);
      const requestEpoch = chatEpochRef.current;
      try {
        const text = message.trim();
        if (!text) throw new Error(t("prompt.error.enterMessage"));
        let res: Awaited<ReturnType<typeof apiV1.sendChat>>;
        if (chatMode === "provider") {
          if (!providerPreview) {
            throw new Error(t("prompt.error.previewProviderFirst"));
          }
          if (previewExpired || Date.now() >= providerExpiresAt) {
            setProviderPreview(null);
            setProviderSignature("");
            setProviderExpiresAt(0);
            throw new Error(t("prompt.error.previewExpired"));
          }
          const body = providerBody(text);
          if (providerSignatureFor(body) !== providerSignature) {
            setProviderPreview(null);
            setProviderSignature("");
            setProviderExpiresAt(0);
            throw new Error(t("prompt.error.requestChanged"));
          }
          try {
            res = await apiV1.sendChatProvider({
              ...body, consent_token: providerPreview.consent_token,
            });
          } catch (e) {
            // Provider failures consume the one-use token; force a new preview.
            setProviderPreview(null);
            setProviderSignature("");
            setProviderExpiresAt(0);
            throw e;
          }
        } else {
          const body = {
            message: text,
            session_id: activeSession?.id,
            prompt_id: chatPromptId || undefined,
            source_ids: sourceId ? [sourceId] : [],
            user_id: activeSession?.user_id || userId || undefined,
            expected_privacy_revision: privacyRevision,
            draft_started_at: messageDraftStartedAtRef.current || new Date().toISOString(),
            ...(activeSession ? {} : { title: text.slice(0, 80) }),
          };
          res = await apiV1.sendChat(body);
        }
        // A delayed pre-withdrawal response or a response arriving after the
        // user switched chats/new chat must not repopulate the pane or erase a
        // newer draft.
        if (privacyRevision !== privacyPrevRef.current
            || requestEpoch !== chatEpochRef.current) return;
        setActiveSession(res.session);
        setMessage((prev) => (prev.trim() === text ? "" : prev));
        setProviderPreview(null);
        setProviderSignature("");
        setProviderExpiresAt(0);
        setPreviewExpired(false);
        messageDraftStartedAtRef.current = null;
        await loadSessions();
        if (privacyRevision !== privacyPrevRef.current
            || requestEpoch !== chatEpochRef.current) return;
        setNotice(t("prompt.notice.replyFrom", {
          name: res.prompt.name, version: res.prompt.version,
        }));
      } finally {
        sendLockRef.current = false;
        setSending(false);
      }
    });
  };

  const saveMemo = (session: ChatSessionRow, messageId: string) => {
    void run(async () => {
      const res = await apiV1.saveChatMemo(session.id, messageId, {});
      setNotice(
        res.stale_citations_omitted
          ? t("prompt.notice.memoSavedStale", { count: res.stale_citations_omitted })
          : t("prompt.notice.memoSaved"),
      );
      await Promise.resolve(onChanged?.());
    }, t("prompt.notice.memoSavedShort"));
  };

  const deleteSession = (session: ChatSessionRow) => {
    const tokenAtOpen = privacyTokenRef.current;
    setConfirmDialog({
      title: t("prompt.confirm.deleteChat", { title: session.title }),
      message: t("prompt.confirm.deleteChat", { title: session.title }),
      confirmLabel: t("prompt.confirm.deleteChatConfirm"),
      danger: true,
      onConfirm: () => {
        setConfirmDialog(null);
        if (privacyTokenRef.current !== tokenAtOpen) return;
        void run(async () => {
          await apiV1.deleteChatSession(session.id);
          if (activeSession?.id === session.id) setActiveSession(null);
          await loadSessions();
        }, t("prompt.notice.chatDeleted"));
      },
    });
  };

  const selected = prompts.find((p) => p.id === selectedId) || null;
  const providerExpired =
    !!providerPreview && providerExpiresAt > 0
    && (previewExpired || Date.now() >= providerExpiresAt);
  const chatOptions = prompts.some((p) => p.id === chatValue)
    ? prompts
    : [
        {
          id: chatValue,
          key: activeSession?.messages.find((m) => m.prompt_key)?.prompt_key || "prompt",
          name:
            activeSession?.messages.find((m) => m.prompt_key)?.prompt_key ||
            chatValue,
          task: "general",
          scope: "user",
          body: "",
          version:
            activeSession?.messages.find((m) => m.prompt_version)?.prompt_version || 1,
          version_count: 1,
          builtin: false,
        } as PromptRow,
        ...prompts,
      ];

  return (
    <div className="page prompt-chat-page">
      <div className="page-head">
        <div>
          <h2>{t("prompt.heading")}</h2>
          <p className="muted">
            {t("prompt.lead")}
          </p>
        </div>
      </div>
      {notice && <div className="card ai-notice">{notice}</div>}
      <div className="prompt-chat-layout">
        <section className="card prompt-library">
          <div className="section-head">
            <div>
              <h3>{t("prompt.library.title")}</h3>
              <p className="muted small">{t("prompt.library.desc")}</p>
            </div>
            <button className="btn ghost small" onClick={newPrompt}>
              {t("prompt.library.new")}
            </button>
          </div>
          <div className="prompt-list">
            {prompts.map((p) => (
              <button key={p.id} className={`prompt-row ${p.id === selectedId ? "selected" : ""}`}
                onClick={() => selectPrompt(p)}>
                <span className="logbook-kind">{scopeLabel(p.scope)}</span>
                <strong>{p.name}</strong>
                <span className="muted small">
                  {t("prompt.row.version", { version: p.version })}
                  {p.builtin ? t("prompt.row.builtin") : ""}
                </span>
              </button>
            ))}
          </div>
          <div className="prompt-editor">
            <label className="field"><span>{t("prompt.editor.name")}</span>
              <input value={name} maxLength={200} onChange={(e) => setName(e.target.value)} />
            </label>
            <label className="field"><span>{t("prompt.editor.task")}</span>
              <select value={task} disabled={!!selectedId} onChange={(e) => setTask(e.target.value)}>
                {TASKS.map(([v, key]) => <option key={v} value={v}>{t(key)}</option>)}
              </select>
            </label>
            <label className="field">
              <span>
                {t("prompt.editor.promptLabel")}
                {selected ? t("prompt.editor.versionSuffix", { version: selected.version }) : ""}
              </span>
              <textarea rows={9} value={body} maxLength={50000}
                placeholder={t("prompt.editor.promptPlaceholder")}
                onChange={(e) => setBody(e.target.value)} />
            </label>
            <label className="field"><span>{t("prompt.editor.versionNote")}</span>
              <input value={note} maxLength={1000} onChange={(e) => setNote(e.target.value)} />
            </label>
            <div className="row tight">
              <button className="btn primary" disabled={busy} onClick={savePrompt}>
                {selected ? t("prompt.editor.saveVersion") : t("prompt.editor.create")}
              </button>
              {selected && !selected.builtin && (
                <button className="btn ghost ghastly" disabled={busy} onClick={removePrompt}>
                  {t("prompt.editor.delete")}
                </button>
              )}
            </div>
          </div>
        </section>

        <section className="prompt-chat-pane">
          <div className="card chat-toolbar">
            <div className="row tight">
              <select aria-label={t("prompt.chat.promptAria")} value={chatValue}
                onChange={(e) => setChatPromptId(e.target.value)}>
                {chatOptions.map((p) => (
                  <option key={p.id} value={p.id}>
                    {t("prompt.chat.promptOption", {
                      name: p.name, task: taskLabel(p.task), version: p.version,
                    })}
                  </option>
                ))}
              </select>
              <select aria-label={t("prompt.chat.sourceAria")} value={sourceId}
                onChange={(e) => setSourceId(e.target.value)}>
                <option value="">{t("prompt.chat.noSource")}</option>
                {sources.map((s) => (
                  <option key={s.item_id} value={s.item_id}>{s.name}</option>
                ))}
              </select>
              <button className="btn ghost small" onClick={() => {
                chatEpochRef.current += 1;
                sessionDetailSeqRef.current += 1;
                previewSeqRef.current += 1;
                setActiveSession(null); setMessage(""); setNotice(null);
                messageDraftStartedAtRef.current = null;
                setChatPromptId(generalPromptId);
                setProviderPreview(null);
                setProviderSignature("");
                setProviderExpiresAt(0);
                setPreviewExpired(false);
              }}>{t("prompt.chat.newChat")}</button>
            </div>
            {sessions.length > 0 && (
              <div className="chat-session-list">
                {sessions.slice(0, 8).map((s) => (
                  <span key={s.id} className={`source-chip ${activeSession?.id === s.id ? "active" : ""}`}>
                    <button className="chip-link" onClick={() => loadSession(s.id)}>
                      {s.title || t("prompt.chat.untitled")}
                    </button>
                    <button className="logbook-tag-remove"
                      aria-label={t("prompt.chat.deleteChatAria", { title: s.title })}
                      onClick={() => deleteSession(s)}>×</button>
                  </span>
                ))}
              </div>
            )}
          </div>
          <div className="card chat-messages">
            {!activeSession || activeSession.messages.length === 0 ? (
              <p className="muted">{t("prompt.chat.empty")}</p>
            ) : activeSession.messages.map((m) => (
              <article key={m.id} className={`chat-message role-${m.role}`}>
                <div className="chat-message-head">
                  <span className="logbook-kind">{roleLabel(m.role)}</span>
                  {m.prompt_key && <span className="muted small">{m.prompt_key} v{m.prompt_version}</span>}
                  {m.role === "assistant" && (
                    <button className="btn ghost small" disabled={busy}
                      onClick={() => activeSession && saveMemo(activeSession, m.id)}>
                      {t("prompt.chat.saveMemo")}
                    </button>
                  )}
                </div>
                <div className="chat-content">{m.content}</div>
                {m.citations.length > 0 && (
                  <div className="chat-citations">
                    {m.citations.map((c, idx) => (
                      <div key={`${c.source_id}-${c.start}-${idx}`} className="chat-citation">
                        <strong>{idx + 1}. {c.source_name}</strong> @{c.start} (+{c.length})
                        <div>{c.text}</div>
                      </div>
                    ))}
                  </div>
                )}
              </article>
            ))}
          </div>
          <div className="card chat-composer">
            <div className="row tight">
              <label className="field inline-field"><span>{t("prompt.chat.mode")}</span>
                <select aria-label={t("prompt.chat.mode")} value={chatMode}
                  onChange={(e) => setChatMode(e.target.value as "offline" | "provider")}>
                  <option value="offline">{t("prompt.chat.modeOffline")}</option>
                  <option value="provider">{t("prompt.chat.modeProvider")}</option>
                </select>
              </label>
            </div>
            {chatMode === "provider" && (
              <div className="provider-config">
                <div className="row tight">
                  <label className="field"><span>{t("prompt.provider.label")}</span>
                    <select aria-label={t("prompt.provider.kindAria")} value={provKind}
                      onChange={(e) => setProvKind(e.target.value)}>
                      <option value="openai_compatible">{t("prompt.provider.kind.openaiCompatible")}</option>
                      <option value="ollama">{t("prompt.provider.kind.ollama")}</option>
                      <option value="n1s">{t("prompt.provider.kind.n1s")}</option>
                    </select>
                  </label>
                  <label className="field"><span>{t("prompt.provider.baseUrl")}</span>
                    <input aria-label={t("prompt.provider.baseUrlAria")} value={provBase}
                      placeholder="https://api.example.com/v1"
                      onChange={(e) => setProvBase(e.target.value)} />
                  </label>
                  <label className="field"><span>{t("prompt.provider.model")}</span>
                    <input aria-label={t("prompt.provider.modelAria")} value={provModel}
                      placeholder={t("prompt.provider.modelPlaceholder")}
                      onChange={(e) => setProvModel(e.target.value)} />
                  </label>
                  <label className="field"><span>{t("prompt.provider.apiKeyEnv")}</span>
                    <input aria-label={t("prompt.provider.apiKeyEnvAria")} value={provKeyEnv}
                      placeholder="OPENAI_API_KEY"
                      onChange={(e) => setProvKeyEnv(e.target.value)} />
                  </label>
                </div>
                <div className="row tight">
                  <button className="btn ghost small" disabled={busy || !message.trim()}
                    onClick={previewProvider}>{t("prompt.provider.previewButton")}</button>
                  <span className="muted small">
                    {t("prompt.provider.previewHint")}
                  </span>
                </div>
                {providerPreview && (
                  <div className={`ai-consent-box ${providerPreview.outside_localhost ? "" : "local"}`}
                    role="region" aria-label={t("prompt.provider.previewAria")}>
                    <strong>
                      {providerExpired
                        ? t("prompt.provider.previewExpiredTitle")
                        : providerPreview.outside_localhost
                          ? t("prompt.provider.previewNetworkTitle")
                          : t("prompt.provider.previewLocalTitle")}
                    </strong>
                    <div className="small">
                      {providerPreview.outside_localhost
                        ? t("prompt.provider.previewNetwork", {
                          url: String(providerPreview.request_preview?.url || ""),
                        })
                        : t("prompt.provider.previewLocal", {
                          url: String(providerPreview.request_preview?.url || ""),
                        })}
                      {" "}{t("prompt.provider.previewModel", {
                        model: String(providerPreview.request_preview?.model || ""),
                      })}
                      {" "}{t("prompt.provider.previewPrompt", {
                        name: providerPreview.prompt?.name || "",
                        version: providerPreview.prompt?.version ?? "",
                      })}
                      {" "}{t("prompt.provider.consentValid", {
                        minutes: Math.max(1, Math.round(
                          Number(providerPreview.expires_in_seconds || 0) / 60)),
                      })}
                    </div>
                    {(providerPreview.data_scope?.sources || []).map((s) => (
                      <details key={s.source_id}>
                        <summary>
                          {t("prompt.provider.sourceSummary", {
                            name: s.source_name,
                            chars: s.chars,
                            hash: s.sha256.slice(0, 12),
                          })}
                        </summary>
                        <pre className="ai-consent-text">{s.preview || ""}</pre>
                      </details>
                    ))}
                    <details>
                      <summary>{t("prompt.provider.messagesSummary")}</summary>
                      <pre className="ai-consent-text">
                        {JSON.stringify(providerPreview.request_preview?.messages || [], null, 2)}
                      </pre>
                    </details>
                    <div className="muted small">
                      {t("prompt.provider.credential", {
                        source: providerPreview.credential_source
                          || t("prompt.provider.credentialNone"),
                      })}
                    </div>
                  </div>
                )}
              </div>
            )}
            {/* Contract-test anchor: aria-label="Chat message" */}
            <textarea rows={3} maxLength={20000} value={message}
              aria-label={t("prompt.chat.messageAria")}
              placeholder={t("prompt.chat.messagePlaceholder")}
              onChange={(e) => {
                const val = e.target.value;
                if (!message.trim() && val.trim()) {
                  messageDraftStartedAtRef.current = new Date().toISOString();
                }
                setMessage(val);
              }}
              onCompositionStart={() => { composingRef.current = true; }}
              onCompositionEnd={() => { composingRef.current = false; }}
              onKeyDown={(e) => {
                // Ctrl/⌘+Enter while an IME composition is active confirms the
                // composition (or inserts text) — never send or auto-title a
                // new chat session from an uncommitted composition.
                if (e.nativeEvent.isComposing || e.keyCode === 229
                    || composingRef.current) return;
                if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
                  e.preventDefault();
                  send();
                }
              }} />
            <button className="btn primary"
              disabled={busy || sending || !message.trim()
                || (chatMode === "provider" && (!providerPreview || providerExpired))}
              onClick={send}>
              {chatMode === "provider"
                ? t("prompt.chat.sendProvider")
                : t("prompt.chat.send")}
            </button>
          </div>
        </section>
      </div>
      {confirmDialog && (
        <ConfirmDialog
          title={confirmDialog.title}
          message={confirmDialog.message}
          confirmLabel={confirmDialog.confirmLabel}
          danger={confirmDialog.danger}
          busy={busy}
          onConfirm={confirmDialog.onConfirm}
          onCancel={() => setConfirmDialog(null)}
        />
      )}
    </div>
  );
}
