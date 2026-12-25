import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  apiV1,
  type CodeRow,
  type LogbookEntryRow,
  type MemoRow,
  type SourceRow,
} from "./api";
import { casefold } from "./casefold";
import { ConfirmDialog } from "./components/Modal";
import { useI18n } from "./i18n";

interface Props {
  sources: SourceRow[];
  codes: CodeRow[];
  memos: MemoRow[];
  busy: boolean;
  knownPrivacyRevision?: number;
  privacyEpoch?: number;
  onPrivacyAdopted?: (revision: number) => void;
  run: (fn: () => Promise<void>, ok?: string) => Promise<void>;
  onChanged: () => Promise<void>;
}

const KINDS = ["note", "decision", "reflection", "method", "event"] as const;
const KIND_LABEL_KEY: Record<string, string> = {
  note: "logbook.kind.note",
  decision: "logbook.kind.decision",
  reflection: "logbook.kind.reflection",
  method: "logbook.kind.method",
  event: "logbook.kind.event",
};

function kindLabel(kind: string, t: (key: string) => string): string {
  const key = KIND_LABEL_KEY[kind];
  return key ? t(key) : kind;
}

const foldTag = casefold;

// UTC timestamp with microsecond precision to fence pending drafts against
// withdrawals that may occur while API responses are in flight.
function utcStamp(): string {
  const ms = (typeof performance !== "undefined"
    ? performance.timeOrigin + performance.now()
    : Date.now());
  const whole = Math.floor(ms);
  const micros = Math.max(0, Math.min(999, Math.floor((ms - whole) * 1000)));
  return new Date(whole).toISOString().slice(0, 23)
    + String(micros).padStart(3, "0") + "Z";
}

export default function LogbookPanel({
  sources, codes, memos, busy, knownPrivacyRevision = 0, privacyEpoch = 0,
  onPrivacyAdopted, run, onChanged,
}: Props) {
  const { t } = useI18n();
  const [entries, setEntries] = useState<LogbookEntryRow[]>([]);
  const [confirmDialog, setConfirmDialog] = useState<{
    title: string; message: string; confirmLabel?: string;
    danger?: boolean; onConfirm: () => void;
  } | null>(null);
  const [tags, setTags] = useState<Array<{ tag: string; count: number }>>([]);
  const [total, setTotal] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [loadingList, setLoadingList] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [search, setSearch] = useState("");
  const [tagFilter, setTagFilter] = useState("");
  const [kindFilter, setKindFilter] = useState("");
  const [editingId, setEditingId] = useState<string | null>(null);

  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [kind, setKind] = useState("note");
  const [entryTags, setEntryTags] = useState<string[]>([]);
  const [tagInput, setTagInput] = useState("");
  const [links, setLinks] = useState<string[]>([]);
  const [occurredAt, setOccurredAt] = useState("");
  const [editingRevision, setEditingRevision] = useState<number | null>(null);
  const [privacyRevision, setPrivacyRevision] = useState(0);
  const [editingPrivacyRevision, setEditingPrivacyRevision] = useState<number | null>(null);
  const onPrivacyAdoptedRef = useRef(onPrivacyAdopted);
  onPrivacyAdoptedRef.current = onPrivacyAdopted;
  const requestSeq = useRef(0);
  const loadingListRef = useRef(false);
  const initialLoadRef = useRef(false);
  const privacyLoadedRef = useRef(false);
  const privacyRevisionRef = useRef(0);
  const draftPrivacyRevisionRef = useRef<number | null>(null);
  const draftBaselineSeqRef = useRef<number | null>(null);
  const draftDirtyRef = useRef(false);
  const draftStartedAtRef = useRef<string | null>(null);
  const editStartedAtRef = useRef<string | null>(null);
  const filtersRef = useRef({ search, tagFilter, kindFilter });
  filtersRef.current = { search, tagFilter, kindFilter };
  const entriesRef = useRef<LogbookEntryRow[]>([]);
  entriesRef.current = entries;
  const editorSessionRef = useRef(0);
  const liveDraftRef = useRef({
    title: "", body: "", kind: "note",
    entryTags: [] as string[], tagInput: "", links: [] as string[],
    occurredAt: "",
  });
  liveDraftRef.current = {
    title, body, kind, entryTags, tagInput, links, occurredAt,
  };
  const privacyTokenRef = useRef("");
  privacyTokenRef.current = `${Math.max(privacyRevision, knownPrivacyRevision)}:${privacyEpoch}`;

  const linkOptions = useMemo(() => {
    const memoId = (m: MemoRow) => m.id ?? m.item_id ?? "";
    return [
      ...sources.map((s) => ({
        id: s.item_id,
        label: t("logbook.link.source", { name: s.name }),
      })),
      ...codes.map((c) => ({
        id: c.code_id,
        label: t("logbook.link.code", { name: c.hierarchical_name || c.name }),
      })),
      ...memos.map((m) => ({
        id: memoId(m),
        label: t("logbook.link.memo", { name: m.name }),
      })),
    ].filter((o) => o.id);
  }, [sources, codes, memos, t]);
  const linkLabels = useMemo(
    () => new Map(linkOptions.map((o) => [o.id, o.label])),
    [linkOptions],
  );
  const linkSelectOptions = useMemo(() => {
    const known = new Set(linkOptions.map((o) => o.id));
    return [
      ...linkOptions,
      ...links.filter((id) => !known.has(id)).map((id) => ({
        id,
        label: t("logbook.link.unavailable", { id: id.slice(0, 8) }),
      })),
    ];
  }, [linkOptions, links, t]);

  const loadLogbook = useCallback(async () => {
    const seq = ++requestSeq.current;
    loadingListRef.current = true;
    setLoadingList(true);
    setLoadError(null);
    try {
      const filters = filtersRef.current;
      const res = await apiV1.logbook({
        search: filters.search.trim() || undefined,
        tag: filters.tagFilter || undefined,
        kind: filters.kindFilter || undefined,
      });
      const generation = res.privacy_revision ?? 0;
      // Only responses for requests that were already in flight when an
      // unbased draft started may define its baseline.  A later replacement
      // response (possibly after a withdrawal) must not bless that draft, and
      // a superseded response must not downgrade a draft started after load.
      const baselineSeq = draftBaselineSeqRef.current;
      const baselineEligible = (baselineSeq !== null && baselineSeq > 0
        && seq <= baselineSeq);
      if (draftDirtyRef.current && baselineEligible) {
        if (draftPrivacyRevisionRef.current === null) {
          draftPrivacyRevisionRef.current = generation;
          privacyLoadedRef.current = true;
        } else if (generation < draftPrivacyRevisionRef.current) {
          draftPrivacyRevisionRef.current = generation;
        }
      }
      if (generation < privacyRevisionRef.current) {
        // Never let an older snapshot restore withdrawn rows/tags or
        // downgrade the known privacy generation.
        if (seq === requestSeq.current) {
          loadingListRef.current = true;
          setLoadingList(true);
          void loadLogbook();
        }
        return;
      }
      if (seq !== requestSeq.current) {
        if (generation > privacyRevisionRef.current) {
          onPrivacyAdoptedRef.current?.(generation);
          privacyRevisionRef.current = generation;
          setPrivacyRevision(generation);
          setEntries([]);
          setTags(res.tags || []);
          setTotal(0);
          setHasMore(false);
          // This newer response invalidated settled results from an older
          // generation; reload the active filters instead of leaving a false
          // empty timeline.
          loadingListRef.current = true;
          setLoadingList(true);
          void loadLogbook();
        }
        return;
      }
      setEntries(res.entries || []);
      setTags(res.tags || []);
      setTotal(res.total ?? res.entries?.length ?? 0);
      setHasMore(Boolean(res.has_more));
      if (generation > privacyRevisionRef.current) {
        onPrivacyAdoptedRef.current?.(generation);
      }
      privacyRevisionRef.current = generation;
      setPrivacyRevision(generation);
      privacyLoadedRef.current = true;
      setLoaded(true);
    } catch (e) {
      if (seq !== requestSeq.current) return;
      setLoadError(e instanceof Error ? e.message : String(e));
    } finally {
      if (seq === requestSeq.current) {
        loadingListRef.current = false;
        setLoadingList(false);
      }
    }
  }, []);

  useEffect(() => {
    if (!initialLoadRef.current) {
      initialLoadRef.current = true;
      void loadLogbook();
      return;
    }
    const timer = setTimeout(() => { void loadLogbook(); }, 180);
    return () => clearTimeout(timer);
  }, [search, tagFilter, kindFilter, loadLogbook]);

  useEffect(() => {
    // A deleted/renamed last tagged entry must not leave a stale hidden tag
    // filter that empties the timeline and exports while the select shows All.
    // Tag comparisons are case-insensitive like the backend filter.
    if (!loaded || loadingList) return;
    if (!tagFilter) return;
    const lower = foldTag(tagFilter);
    const match = tags.find((tag) => foldTag(tag.tag) === lower);
    if (!match) {
      invalidateAnd(() => setTagFilter(""));
    } else if (match.tag !== tagFilter) {
      invalidateAnd(() => setTagFilter(match.tag));
    }
  }, [loaded, tags, tagFilter, loadingList]);

  const loadMore = async () => {
    if (!hasMore || loadingListRef.current || loadingMore) return;
    const seq = requestSeq.current;
    const filters = filtersRef.current;
    const offset = entries.length;
    setLoadingMore(true);
    setLoadError(null);
    try {
      const res = await apiV1.logbook({
        search: filters.search.trim() || undefined,
        tag: filters.tagFilter || undefined,
        kind: filters.kindFilter || undefined,
        limit: 200,
        offset,
      });
      const generation = res.privacy_revision ?? 0;
      if (generation < privacyRevisionRef.current) return;
      // A newer withdrawal invalidates displayed pages even when this
      // response was superseded by a failed refresh: clear stale rows/tags and
      // restart the active filter from the new generation.
      if (generation > privacyRevisionRef.current) {
        onPrivacyAdoptedRef.current?.(generation);
        setEntries([]);
        setTags(res.tags || []);
        setTotal(0);
        setHasMore(false);
        privacyRevisionRef.current = generation;
        setPrivacyRevision(generation);
        loadingListRef.current = true;
        setLoadingList(true);
        void loadLogbook();
        return;
      }
      if (seq !== requestSeq.current) return;
      if (generation !== privacyRevisionRef.current) {
        setEntries([]);
        setTags(res.tags || []);
        setTotal(0);
        setHasMore(false);
        privacyRevisionRef.current = generation;
        setPrivacyRevision(generation);
        loadingListRef.current = true;
        setLoadingList(true);
        void loadLogbook();
        return;
      }
      setEntries((prev) => {
        const seen = new Set(prev.map((e) => e.id));
        return [...prev, ...(res.entries || []).filter((e) => !seen.has(e.id))];
      });
      setTotal(res.total ?? total);
      setHasMore(Boolean(res.has_more));
    } catch (e) {
      if (seq !== requestSeq.current) return;
      setLoadError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoadingMore(false);
    }
  };

  const invalidateAnd = (apply: () => void) => {
    requestSeq.current += 1;
    loadingListRef.current = true;
    setLoadingList(true);
    // Drop previous-filter rows immediately so a failed refresh can never let
    // pagination append new-filter rows to old-filter entries.
    setEntries([]);
    setHasMore(false);
    setTotal(0);
    apply();
  };

  const applySearch = (value: string) => {
    if (value === filtersRef.current.search) return;
    filtersRef.current = { ...filtersRef.current, search: value };
    invalidateAnd(() => setSearch(value));
  };

  const applyKind = (value: string) => {
    if (value === filtersRef.current.kindFilter) return;
    filtersRef.current = { ...filtersRef.current, kindFilter: value };
    invalidateAnd(() => setKindFilter(value));
  };

  const applyTag = (value: string) => {
    if (value === filtersRef.current.tagFilter) return;
    filtersRef.current = { ...filtersRef.current, tagFilter: value };
    invalidateAnd(() => setTagFilter(value));
  };

  const markDraft = () => {
    if (editingId) return;
    draftDirtyRef.current = true;
    if (draftStartedAtRef.current === null) {
      draftStartedAtRef.current = utcStamp();
    }
    if (!privacyLoadedRef.current && draftBaselineSeqRef.current === null) {
      // Remember which requests were already in flight before this draft.
      draftBaselineSeqRef.current = requestSeq.current;
    }
    if (privacyLoadedRef.current && draftPrivacyRevisionRef.current === null
        && draftBaselineSeqRef.current === null) {
      draftPrivacyRevisionRef.current = privacyRevisionRef.current;
    }
  };

  useEffect(() => {
    if (editingId) return;
    const empty = !title.trim() && !body.trim() && kind === "note"
      && entryTags.length === 0 && !tagInput.trim()
      && links.length === 0 && !occurredAt.trim();
    if (empty) {
      // Clearing every draft field starts a fresh draft; release the pinned
      // generation so the next typed text uses the latest loaded baseline.
      draftPrivacyRevisionRef.current = null;
      draftBaselineSeqRef.current = null;
      draftDirtyRef.current = false;
      draftStartedAtRef.current = null;
    }
  }, [editingId, title, body, kind, entryTags, tagInput, links, occurredAt]);

  const resetForm = () => {
    editorSessionRef.current += 1;
    setEditingId(null);
    setEditingRevision(null);
    setEditingPrivacyRevision(null);
    draftPrivacyRevisionRef.current = null;
    draftBaselineSeqRef.current = null;
    draftDirtyRef.current = false;
    draftStartedAtRef.current = null;
    editStartedAtRef.current = null;
    setTitle("");
    setBody("");
    setKind("note");
    setEntryTags([]);
    setTagInput("");
    setLinks([]);
    setOccurredAt("");
  };

  const prevPrivacyTrackRef = useRef<{
    revision?: number; known?: number; epoch?: number;
  }>({});
  useEffect(() => {
    const prev = prevPrivacyTrackRef.current;
    prevPrivacyTrackRef.current = {
      revision: privacyRevision, known: knownPrivacyRevision, epoch: privacyEpoch,
    };
    // Track "seen" separately from numeric zero: the very first withdrawal
    // (0 → 1) must clear editors and timeline rows just like later ones.
    const advanced = (prev.revision !== undefined && privacyRevision > prev.revision)
      || (prev.known !== undefined && knownPrivacyRevision > prev.known);
    const propsChanged = (prev.known !== undefined && prev.known !== knownPrivacyRevision)
      || (prev.epoch !== undefined && prev.epoch !== privacyEpoch);
    const revisionChanged = prev.revision !== undefined && prev.revision !== privacyRevision;
    if (!advanced && !propsChanged && !revisionChanged) return;
    // Withdrawn identifiers may still be sitting in an active edit form or
    // unsaved draft after the timeline was redacted: clear them so stale
    // content cannot be submitted.
    if (editingId) resetForm();
    if (draftDirtyRef.current) resetForm();
    setConfirmDialog(null);
    if (propsChanged || revisionChanged) {
      // Drop pre-withdrawal rows immediately and reload: otherwise reopening
      // Delete could capture the old participant name with the new token.
      // (A newer revision observed by our own list response already replaced
      // entries above; clearing and reloading is still safe and ensures the
      // active filter reflects the redacted timeline.)
      setEntries([]);
      setTags([]);
      setTotal(0);
      setHasMore(false);
      loadingListRef.current = true;
      setLoadingList(true);
      void loadLogbook();
    }
    if (advanced) {
      setNotice(t("logbook.notice.privacyChanged"));
    }
  }, [privacyRevision, knownPrivacyRevision, privacyEpoch, editingId, loadLogbook, t]);

  const startEdit = (entry: LogbookEntryRow) => {
    editorSessionRef.current += 1;
    draftPrivacyRevisionRef.current = null;
    draftBaselineSeqRef.current = null;
    draftDirtyRef.current = false;
    draftStartedAtRef.current = null;
    editStartedAtRef.current = utcStamp();
    setEditingId(entry.id);
    setEditingRevision(entry.revision ?? 0);
    // Pin the privacy generation at edit start: a background list refresh
    // after a withdrawal must not bless pending pre-withdrawal form text.
    setEditingPrivacyRevision(privacyRevisionRef.current);
    setTitle(entry.title);
    setBody(entry.body);
    setKind(entry.kind);
    setEntryTags([...entry.tags]);
    setTagInput("");
    setLinks([...entry.links]);
    setOccurredAt(entry.occurred_at);
    setNotice(null);
  };

  const addTag = () => {
    const value = tagInput.trim();
    if (!value) return;
    if (value.length > 40) {
      setLoadError(t("logbook.error.tagTooLong"));
      return;
    }
    if (entryTags.length >= 20) {
      setLoadError(t("logbook.error.tagLimit"));
      return;
    }
    markDraft();
    if (!entryTags.some((tag) => foldTag(tag) === foldTag(value))) {
      setEntryTags((prev) => [...prev, value]);
    }
    setTagInput("");
  };

  const removeTag = (tag: string) => {
    markDraft();
    setEntryTags((prev) => prev.filter((existing) => existing !== tag));
  };

  const save = () => {
    if (!title.trim()) {
      setLoadError(t("logbook.error.titleRequired"));
      return;
    }
    void run(async () => {
      const pendingTag = tagInput.trim();
      const tags = pendingTag
        && pendingTag.length <= 40
        && !entryTags.some((tag) => foldTag(tag) === foldTag(pendingTag))
        ? [...entryTags, pendingTag]
        : entryTags;
      const payload: Record<string, unknown> = {
        title: title.trim(),
        body,
        kind,
        tags,
        links,
      };
      if (occurredAt.trim()) payload.occurred_at = occurredAt.trim();
      const submittedDraft = {
        title: title.trim(), body, kind,
        tags: tags as string[], links: links as string[],
        occurredAt: occurredAt.trim(),
      };
      const editorSessionAtStart = editorSessionRef.current;
      let writeResult: {
        entry: LogbookEntryRow;
        privacy_revision?: number;
        tags?: Array<{ tag: string; count: number }>;
      };
      if (editingId) {
        payload.expected_revision = editingRevision ?? 0;
        payload.expected_privacy_revision = editingPrivacyRevision ?? 0;
        if (editStartedAtRef.current) {
          payload.draft_started_at = editStartedAtRef.current;
        }
        writeResult = await apiV1.logbookUpdate(editingId, payload);
        setNotice(t("logbook.notice.updated"));
      } else {
        // If no baseline is known yet (draft began before the first response),
        // omit the generation: an unwithdrawn project (gen 0) accepts it while
        // a withdrawn one rejects it rather than blessing stale text.
        if (draftPrivacyRevisionRef.current !== null) {
          payload.expected_privacy_revision = draftPrivacyRevisionRef.current;
        }
        if (draftStartedAtRef.current !== null) {
          payload.draft_started_at = draftStartedAtRef.current;
        }
        writeResult = await apiV1.logbookCreate(payload);
        setNotice(t("logbook.notice.added"));
      }
      const returnedGen = writeResult.privacy_revision;
      if (returnedGen !== undefined
          && returnedGen > privacyRevisionRef.current) {
        // A fresh-timestamp save can succeed while the project generation has
        // advanced; immediately retire stale rows while keeping the fresh tag
        // summary returned by the write before refreshing.
        onPrivacyAdoptedRef.current?.(returnedGen);
        privacyRevisionRef.current = returnedGen;
        setPrivacyRevision(returnedGen);
        setEntries([]);
        setTotal(0);
        setHasMore(false);
        setTags(writeResult.tags || []);
      } else if (Array.isArray(writeResult.tags)) {
        setTags(writeResult.tags);
      }
      const live = liveDraftRef.current;
      const livePendingTag = live.tagInput.trim();
      const liveTags = [
        ...live.entryTags,
        ...(livePendingTag
          && livePendingTag.length <= 40
          && !live.entryTags.some(
            (tag) => foldTag(tag) === foldTag(livePendingTag))
          ? [livePendingTag] : []),
      ];
      const unchangedSinceSubmit = (
        live.title.trim() === submittedDraft.title
        && live.body === submittedDraft.body
        && live.kind === submittedDraft.kind
        && live.occurredAt.trim() === submittedDraft.occurredAt
        && JSON.stringify(live.links) === JSON.stringify(submittedDraft.links)
        && JSON.stringify(liveTags) === JSON.stringify(submittedDraft.tags)
      );
      if (editorSessionRef.current !== editorSessionAtStart) {
        // The user cancelled or switched to another draft while the save was
        // pending: leave the new editor session independent of the saved row.
      } else if (unchangedSinceSubmit) {
        resetForm();
      } else {
        // Preserve text the user typed while the save request was pending.
        setEditingId(writeResult.entry.id);
        setEditingRevision(writeResult.entry.revision);
        setEditingPrivacyRevision(returnedGen ?? privacyRevisionRef.current);
        editStartedAtRef.current = utcStamp();
        setNotice(t("logbook.notice.savedNewer"));
      }
      await loadLogbook();
      await onChanged();
    });
  };

  useEffect(() => {
    // Any project-level or response-level privacy change invalidates pending
    // destructive confirms (including when a parent refresh failed after
    // /project reported a newer revision).
    setConfirmDialog(null);
  }, [privacyRevision, knownPrivacyRevision, privacyEpoch]);

  const remove = (entry: LogbookEntryRow) => {
    const tokenAtOpen = privacyTokenRef.current;
    setConfirmDialog({
      title: t("logbook.delete.title", { title: entry.title }),
      message: t("logbook.delete.message", { title: entry.title }),
      confirmLabel: t("logbook.delete.confirm"),
      danger: true,
      onConfirm: () => {
        setConfirmDialog(null);
        if (privacyTokenRef.current !== tokenAtOpen) return;
        // The row must still exist in the current (post-refresh) timeline:
        // a pre-withdrawal entry must never be deleted by its old id/name.
        if (!entriesRef.current.some((row) => row.id === entry.id)) {
          setNotice(t("logbook.notice.entryGone"));
          return;
        }
        void run(async () => {
          const res = await apiV1.logbookDelete(entry.id, entry.revision);
          if (res?.privacy_revision !== undefined
              && res.privacy_revision > privacyRevisionRef.current) {
            privacyRevisionRef.current = res.privacy_revision;
            setPrivacyRevision(res.privacy_revision);
            setEntries([]);
            setTotal(0);
            setHasMore(false);
          }
          if (Array.isArray(res?.tags)) setTags(res.tags);
          if (editingId === entry.id) resetForm();
          await loadLogbook();
          await onChanged();
        }, t("logbook.notice.deleted"));
      },
    });
  };

  const exportLog = (format: string) => {
    void run(async () => {
      const name = await apiV1.downloadLogbook(format, {
        search: search.trim() || undefined,
        tag: tagFilter || undefined,
        kind: kindFilter || undefined,
      });
      setNotice(t("logbook.notice.downloaded", { name }));
    });
  };

  return (
    <div className="page logbook-page">
      <div className="page-head">
        <div>
          <h2>{t("logbook.heading")}</h2>
          <p className="muted">
            {t("logbook.subtitle")}
          </p>
        </div>
        <div className="row tight">
          {(["md", "html", "pdf", "json"] as const).map((fmt) => (
            <button key={fmt} className="btn ghost" disabled={busy}
              onClick={() => exportLog(fmt)}>
              {t("logbook.export", { format: fmt.toUpperCase() })}
            </button>
          ))}
        </div>
      </div>

      {loadError && <div className="card privacy-error">{loadError}</div>}
      {notice && <div className="card ai-notice">{notice}</div>}

      <div className="logbook-layout">
        <section className="card logbook-form">
          <div className="section-head">
            <div>
              <h3>{editingId ? t("logbook.form.editTitle") : t("logbook.form.newTitle")}</h3>
              <p className="muted small">{t("logbook.form.subtitle")}</p>
            </div>
            {editingId && (
              <button className="btn ghost small" onClick={resetForm}>{t("logbook.form.cancelEdit")}</button>
            )}
          </div>
          <label className="field">
            <span>{t("logbook.form.titleLabel")}</span>
            <input value={title} maxLength={200} placeholder={t("logbook.form.titlePlaceholder")}
              onChange={(e) => { markDraft(); setTitle(e.target.value); }} />
          </label>
          <div className="logbook-row">
            <label className="field">
              <span>{t("logbook.form.kindLabel")}</span>
              <select value={kind}
                onChange={(e) => { markDraft(); setKind(e.target.value); }}>
                {KINDS.map((k) => <option key={k} value={k}>{kindLabel(k, t)}</option>)}
              </select>
            </label>
            <label className="field">
              <span>{t("logbook.form.occurredLabel")}</span>
              <input value={occurredAt} placeholder={t("logbook.form.occurredPlaceholder")}
                onChange={(e) => { markDraft(); setOccurredAt(e.target.value); }} />
            </label>
          </div>
          <label className="field">
            <span>{t("logbook.form.bodyLabel")}</span>
            <textarea rows={6} maxLength={20000} value={body}
              placeholder={t("logbook.form.bodyPlaceholder")}
              onChange={(e) => { markDraft(); setBody(e.target.value); }} />
          </label>
          <div className="field">
            <span>{t("logbook.form.tagsLabel")}</span>
            {entryTags.length > 0 && (
              <div className="row tight logbook-tag-edit">
                {entryTags.map((tag) => (
                  <span key={tag} className="purpose-chip logbook-tag">
                    {tag}
                    <button type="button" className="logbook-tag-remove"
                      aria-label={t("logbook.form.removeTagAria", { tag })}
                      onClick={() => removeTag(tag)}>×</button>
                  </span>
                ))}
              </div>
            )}
            <div className="row tight">
              <input aria-label={t("logbook.form.addTagAria")} value={tagInput} maxLength={40}
                placeholder={t("logbook.form.tagPlaceholder")}
                onChange={(e) => { markDraft(); setTagInput(e.target.value); }}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    addTag();
                  }
                }} />
              <button type="button" className="btn ghost small" onClick={addTag}>{t("logbook.form.addTag")}</button>
            </div>
          </div>
          <label className="field">
            <span>{t("logbook.form.linksLabel")}</span>
            <select multiple size={4} value={links}
              onChange={(e) => {
                markDraft();
                setLinks(Array.from(e.target.selectedOptions, (o) => o.value));
              }}>
              {linkSelectOptions.map((o) => <option key={o.id} value={o.id}>{o.label}</option>)}
            </select>
          </label>
          <div className="row tight">
            <button className="btn primary" disabled={busy} onClick={save}>
              {editingId ? t("logbook.form.saveChanges") : t("logbook.form.addEntry")}
            </button>
            {editingId && (
              <button className="btn ghost" disabled={busy} onClick={resetForm}>{t("logbook.form.cancel")}</button>
            )}
          </div>
        </section>

        <section className="logbook-feed">
          <div className="card logbook-filters">
            <input aria-label={t("logbook.searchAria")} placeholder={t("logbook.searchPlaceholder")}
              value={search}
              onChange={(e) => applySearch(e.target.value)} />
            <select aria-label={t("logbook.filterKindAria")} value={kindFilter}
              onChange={(e) => applyKind(e.target.value)}>
              <option value="">{t("logbook.allKinds")}</option>
              {KINDS.map((k) => <option key={k} value={k}>{kindLabel(k, t)}</option>)}
            </select>
            <select aria-label={t("logbook.filterTagAria")} value={tagFilter}
              onChange={(e) => applyTag(e.target.value)}>
              <option value="">{t("logbook.allTags")}</option>
              {tags.map((tag) => (
                <option key={tag.tag} value={tag.tag}>{tag.tag} ({tag.count})</option>
              ))}
            </select>
            <span className="muted small">
              {t(total === 1 ? "logbook.count.one" : "logbook.count.other", { count: total })}
            </span>
          </div>
          {!loaded || loadingList ? (
            <div className="card muted">{t("logbook.loading")}</div>
          ) : entries.length === 0 ? (
            <div className="card privacy-empty muted">
              <p>{t("logbook.empty")}</p>
            </div>
          ) : (
            <div className="logbook-timeline">
              {entries.map((entry) => (
                <article key={entry.id} className="card logbook-entry">
                  <div className="logbook-entry-head">
                    <span className={`logbook-kind kind-${entry.kind}`}>{kindLabel(entry.kind, t)}</span>
                    <strong>{entry.title}</strong>
                    <span className="muted small">{entry.occurred_at.replace("T", " ").replace("Z", "")}</span>
                    <span className="spacer" />
                    <button className="btn ghost small" disabled={busy}
                      onClick={() => startEdit(entry)}>{t("logbook.action.edit")}</button>
                    <button className="btn ghost small ghastly" disabled={busy}
                      onClick={() => remove(entry)}>{t("logbook.action.delete")}</button>
                  </div>
                  {entry.body && <div className="logbook-body">{entry.body}</div>}
                  {(entry.tags.length > 0 || entry.links.length > 0) && (
                    <div className="logbook-meta">
                      {entry.tags.map((tag) => (
                        <button key={tag} className="purpose-chip logbook-tag"
                          onClick={() => applyTag(tag)}>{tag}</button>
                      ))}
                      {entry.links.map((id) => (
                        <span key={id} className="source-chip">
                          {linkLabels.get(id) || t("logbook.link.item", { id: id.slice(0, 8) })}
                        </span>
                      ))}
                    </div>
                  )}
                </article>
              ))}
            </div>
          )}
          {entries.length > 0 && (
            <div className="row tight logbook-more">
              <span className="muted small">
                {t("logbook.showing", { shown: entries.length, total })}
              </span>
              {hasMore && !loadingList && (
                <button className="btn ghost small" disabled={loadingMore || busy}
                  onClick={() => void loadMore()}>
                  {loadingMore ? t("logbook.loadingMore") : t("logbook.loadMore")}
                </button>
              )}
            </div>
          )}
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
