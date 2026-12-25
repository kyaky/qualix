/* qualix web UI — vanilla JS, no build step.
   Layout: title bar + ribbon + navigation pane + detail view. */
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
const T = (key, vars) => (window.QualixI18n ? window.QualixI18n.t(key, vars) : key);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[c]));

const S = {
  project: null,
  summary: null,
  tree: new Map(),      // parentId (or "root") -> [items]
  expanded: new Set(["root"]),
  selectedId: null,
  codes: [],
  codeColors: new Map(),
  sources: [],
  activeSource: null,
  activeSourceData: null,
  activeCode: null,
  activeCodeData: null,
  activeFramework: null,
  casesData: null,
  view: "sources",
  ribbonTab: "home",
  filter: "",
  filterResults: null,
  aiRuns: [],
  aiSuggestions: [],
  aiSourceText: new Map(),
  aiStatement: null,
  aiSources: [],
  aiSettings: null,
  aiPreview: null,
  aiPreviewSeq: 0,
  aiPreviewController: null,
  aiPreviewTimer: null,
  aiRetry: null,
  aiActiveRunId: null,
  aiFilters: { source: "", status: "", run: "" },
  coders: [],
  aiCoder: null,
  coderFilter: "",
  aiDraftDirty: false,
  aiDraftText: "",
  aiDraftBaseRevision: "",
  sourceSeq: 0,
  codeSeq: 0,
  aiSaving: false,
  aiSaveQueued: false,
  aiSaveQueuedText: "",
  aiSaveBlocked: false,
  aiStatementSeq: 0,
};

const PALETTE = ["#ffe8a3", "#c9e7ff", "#d8f3dc", "#ffd6e0", "#e4d8ff",
                 "#ffe0c2", "#c8f1ef", "#f1e3c8", "#f5c6c6", "#cfe0c3"];

function colorForCode(codeId) {
  if (!S.codeColors.has(codeId)) {
    S.codeColors.set(codeId, PALETTE[S.codeColors.size % PALETTE.length]);
  }
  return S.codeColors.get(codeId);
}

async function ensureCoders(force = false) {
  if (!force && S.coders.length) return S.coders;
  const data = await api("/api/coders");
  S.coders = data.coders || [];
  S.aiCoder = data.ai_coder || null;
  return S.coders;
}

function coderOptionsHtml(selected) {
  const cur = selected || "";
  const defaultLabel = S.aiCoder && !S.aiCoder.visible
    ? T("classic.coder.defaultViewAiHidden")
    : T("app.references.defaultView");
  const opts = [
    `<option value="">${esc(defaultLabel)}</option>`,
    `<option value="all">${esc(T("app.references.allCoders"))}</option>`,
    `<option value="human">${esc(T("app.references.humanCoders"))}</option>`,
  ];
  for (const c of S.coders || []) {
    const value = c.is_ai ? "ai" : c.id;
    const label = c.is_ai ? T("app.references.aiCoderOption", { name: c.name }) : c.name;
    opts.push(`<option value="${esc(value)}">${esc(label)}${c.reference_count ? ` — ${c.reference_count}` : ""}</option>`);
  }
  return opts.join("").replace(`value="${esc(cur)}"`, `value="${esc(cur)}" selected`);
}

function coderBadgeHtml(r) {
  if (r.is_ai) {
    const color = r.coder_color_hex || "#7C3AED";
    let title;
    if (r.ai_confirmation_source === "autonomy") {
      title = T("app.aiCoder.titleAutonomy");
    } else if (r.ai_confirmed_by_name) {
      title = T("app.aiCoder.titleConfirmedBy", { name: r.ai_confirmed_by_name });
    } else {
      title = T("classic.coder.titleProvenanceUnavailable");
    }
    return `<span class="ai-badge" style="background:${esc(color)}" title="${esc(title)}">AI</span>`;
  }
  return r.coder_name ? `<span class="coder-chip">${esc(r.coder_name)}</span>` : "";
}

async function api(path, opts = {}) {
  const init = { headers: { "Content-Type": "application/json" }, ...opts };
  if (init.body && typeof init.body !== "string") init.body = JSON.stringify(init.body);
  const resp = await fetch(path, init);
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.error || `${resp.status} ${resp.statusText}`);
  return data;
}

function toast(msg, ms = 2600) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.remove("hidden");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => t.classList.add("hidden"), ms);
}

function setStatus(left, center) {
  if (left != null) $("#status-left").textContent = left;
  if (center != null) $("#status-center").textContent = center;
}

function updateSummaryChrome() {
  const c = (S.summary || {}).counts || {};
  const stats = T("classic.summary.stats", {
    sources: c.sources ?? 0, codes: c.codes ?? 0,
    coding_refs: c.coding_references ?? 0,
  });
  $("#title-stats").textContent = stats;
  $("#status-center").textContent = stats;
  const nf = $("#nav-footer");
  if (nf) {
    nf.innerHTML = `${esc(T("classic.summary.project"))}: <strong>${esc((S.project || {}).title || T("classic.common.untitled"))}</strong><br>` +
      esc(T("classic.summary.navStats", {
        sources: c.sources ?? 0, codes: c.codes ?? 0, cases: c.cases ?? 0,
      }));
  }
  renderWelcomeStats();
}

function renderWelcomeStats() {
  const box = $("#welcome-stats");
  if (!box) return;
  const c = (S.summary || {}).counts || {};
  const rows = [
    [T("classic.stats.sources"), c.sources],
    [T("classic.stats.sourcesCoded"), c.sources_coded],
    [T("classic.stats.codes"), c.codes],
    [T("classic.stats.codingReferences"), c.coding_references],
    [T("classic.stats.cases"), c.cases],
    [T("classic.stats.classifications"), c.classifications],
    [T("classic.stats.frameworkMatrices"), c.framework_matrices],
    [T("classic.stats.queries"), c.queries],
  ];
  box.innerHTML = rows.map(([k, v]) =>
    `<div class="ws-row"><span>${esc(k)}</span><strong>${v ?? 0}</strong></div>`).join("");
}

function renderProjectTitle() {
  const title = (S.project || {}).title || T("classic.common.untitled");
  const el = $("#project-title");
  if (el) el.textContent = title;
}

async function refreshProjectChrome() {
  const data = await api("/api/project");
  S.project = data.project;
  S.summary = data.summary;
  S.privacyRevision = data.privacy_revision ?? 0;
  renderProjectTitle();
  updateSummaryChrome();
}

// ---- ribbon --------------------------------------------------------------

const RIBBON = {
  file: [
    { label: "Project", items: [
      { label: "Start Page", glyph: "⌂", action: "start" },
      { label: "Project Summary", glyph: "▤", action: "goto-report" },
      { label: "Save Report", glyph: "⤓", action: "save-report" },
    ]},
    { label: "Import", items: [
      { label: "New Text Source", glyph: "≡", action: "new-text" },
      { label: "Import File", glyph: "⇪", action: "import" },
    ]},
    { label: "Workspace", items: [
      { label: "Refresh", glyph: "↻", action: "refresh" },
    ]},
  ],
  home: [
    { label: "Workspace", items: [
      { label: "Navigation", glyph: "☰", action: "nav-toggle" },
      { label: "Start Page", glyph: "⌂", action: "start" },
      { label: "Refresh", glyph: "↻", action: "refresh" },
    ]},
    { label: "Create", items: [
      { label: "New Folder", glyph: "▸", action: "new-folder" },
      { label: "New Code", glyph: "◇", action: "new-code" },
      { label: "New Case", glyph: "◎", action: "new-case" },
    ]},
    { label: "Import", items: [
      { label: "New Text Source", glyph: "≡", action: "new-text" },
      { label: "Import File", glyph: "⇪", action: "import" },
    ]},
    { label: "Views", items: [
      { label: "Sources", glyph: "▤", action: "goto-sources" },
      { label: "Codes", glyph: "◇", action: "goto-codes" },
      { label: "Queries", glyph: "⌕", action: "goto-queries" },
      { label: "AI Review", glyph: "✦", action: "goto-ai" },
      { label: "Report", glyph: "▦", action: "goto-report" },
    ]},
    { label: "History", items: [
      { label: "Undo", glyph: "↶", action: "undo" },
      { label: "Redo", glyph: "↷", action: "redo" },
      { label: "Verify Audit", glyph: "✓", action: "audit-verify" },
    ]},
  ],
  create: [
    { label: "Items", items: [
      { label: "New Folder", glyph: "▸", action: "new-folder" },
      { label: "New Code", glyph: "◇", action: "new-code" },
      { label: "New Case", glyph: "◎", action: "new-case" },
    ]},
    { label: "Organize", items: [
      { label: "Framework Matrix", glyph: "▥", action: "new-framework" },
      { label: "Classification", glyph: "▣", action: "new-classification" },
      { label: "New Text Source", glyph: "≡", action: "new-text" },
    ]},
    { label: "Queries", items: [
      { label: "Coding Query", glyph: "⋈", action: "focus-cq" },
      { label: "Matrix Coding", glyph: "▦", action: "focus-mx" },
    ]},
  ],
  import: [
    { label: "Sources", items: [
      { label: "Import File", glyph: "⇪", action: "import" },
      { label: "New Text Source", glyph: "≡", action: "new-text" },
    ]},
    { label: "Project", items: [
      { label: "Refresh", glyph: "↻", action: "refresh" },
      { label: "Sources View", glyph: "▤", action: "goto-sources" },
    ]},
  ],
  explore: [
    { label: "Queries", items: [
      { label: "Text Search", glyph: "⌕", action: "focus-ts" },
      { label: "Word Frequency", glyph: "≋", action: "focus-wf" },
      { label: "Coding Query", glyph: "⋈", action: "focus-cq" },
      { label: "Matrix Coding", glyph: "▦", action: "focus-mx" },
    ]},
    { label: "Visualize", items: [
      { label: "Framework Matrix", glyph: "▥", action: "goto-framework" },
      { label: "Co-occurrence Graph", glyph: "◉", action: "goto-graph" },
    ]},
    { label: "Reports", items: [
      { label: "Project Summary", glyph: "▤", action: "goto-report" },
    ]},
  ],
  analyze: [
    { label: "Compare", items: [
      { label: "Coding Comparison", glyph: "⇄", action: "coding-comparison" },
      { label: "Coding Query", glyph: "⋈", action: "focus-cq" },
      { label: "Matrix Coding", glyph: "▦", action: "focus-mx" },
    ]},
    { label: "AI", items: [
      { label: "AI Review", glyph: "✦", action: "goto-ai" },
    ]},
  ],
  share: [
    { label: "Export", items: [
      { label: "Save Report", glyph: "⤓", action: "save-report" },
      { label: "Project Summary", glyph: "▤", action: "goto-report" },
    ]},
    { label: "Project", items: [
      { label: "Refresh", glyph: "↻", action: "refresh" },
    ]},
  ],
  view: [
    { label: "Workspace", items: [
      { label: "Sources", glyph: "▤", action: "goto-sources" },
      { label: "Codes", glyph: "◇", action: "goto-codes" },
      { label: "Queries", glyph: "⌕", action: "goto-queries" },
      { label: "Start Page", glyph: "⌂", action: "start" },
    ]},
    { label: "More", items: [
      { label: "Framework", glyph: "▥", action: "goto-framework" },
      { label: "Cases", glyph: "◎", action: "goto-cases" },
      { label: "Graph", glyph: "◉", action: "goto-graph" },
      { label: "AI Review", glyph: "✦", action: "goto-ai" },
      { label: "Report", glyph: "▦", action: "goto-report" },
    ]},
  ],
};

function ribbonText(label) {
  const slug = String(label || "").toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
  const key = "classic.ribbon.label." + slug;
  const out = T(key);
  return out === key ? label : out;
}

function renderRibbon(tab) {
  S.ribbonTab = tab;
  $$(".ribbon-tab").forEach((b) => b.classList.toggle("active", b.dataset.ribbon === tab));
  const groups = RIBBON[tab] || RIBBON.home;
  const panel = $("#ribbon-panel");
  panel.innerHTML = groups.map((g) => `
    <div class="ribbon-group">
      <div class="ribbon-group-items">
        ${g.items.map((it) => `
          <button class="ribbon-btn" data-action="${esc(it.action)}" title="${esc(ribbonText(it.label))}">
            <span class="ribbon-btn-glyph">${esc(it.glyph)}</span>
            <span class="ribbon-btn-label">${esc(ribbonText(it.label))}</span>
          </button>`).join("")}
      </div>
      <div class="ribbon-group-label">${esc(ribbonText(g.label))}</div>
    </div>`).join("");
  $$(".ribbon-btn", panel).forEach((b) => b.addEventListener("click", () => ribbonAction(b.dataset.action)));
}

async function ribbonAction(action) {
  switch (action) {
    case "nav-toggle": $("#workspace").classList.toggle("nav-collapsed"); break;
    case "start": switchView("welcome"); break;
    case "refresh": await refreshAll(); toast(T("classic.common.refreshed")); break;
    case "new-folder": promptNewItem("folder", T("codebook.dialog.newFolder")); break;
    case "new-code": promptNewItem("code", T("codebook.dialog.newCode")); break;
    case "new-case": promptNewItem("case", T("cases.action.newCase")); break;
    case "new-text": case "import": promptImport(); break;
    case "goto-sources": switchView("sources"); break;
    case "goto-codes": switchView("codes"); break;
    case "goto-queries": switchView("queries"); break;
    case "goto-framework": switchView("framework"); break;
    case "goto-cases": switchView("cases"); break;
    case "goto-graph": switchView("graph"); break;
    case "goto-ai": switchView("ai"); break;
    case "goto-report": switchView("report"); break;
    case "focus-ts": switchView("queries"); setTimeout(() => $("#ts-q").focus(), 60); break;
    case "focus-wf": switchView("queries"); setTimeout(() => $("#wf-minlen").focus(), 60); break;
    case "focus-cq": switchView("queries"); setTimeout(() => $("#cq-run").scrollIntoView({ block: "center" }), 60); break;
    case "focus-mx": switchView("queries"); setTimeout(() => $("#mx-run").scrollIntoView({ block: "center" }), 60); break;
    case "new-framework": switchView("framework"); setTimeout(() => $("#fw-name").focus(), 60); break;
    case "new-classification": switchView("cases"); setTimeout(() => $("#cls-name").focus(), 60); break;
    case "save-report": await saveReport(); break;
    case "coding-comparison": openCodingComparison(); break;
    case "undo": await undoRedo("undo"); break;
    case "redo": await undoRedo("redo"); break;
    case "audit-verify": await verifyAudit(); break;
    default: toast(T("classic.msg.action", { action }));
  }
}

async function undoRedo(kind) {
  try {
    const res = await api(`/api/${kind}`, { method: "POST" });
    if (kind === "undo" && !res.undone) { toast(T("classic.common.nothingUndo")); return; }
    if (kind === "redo" && !res.redone) { toast(T("classic.common.nothingRedo")); return; }
    S.activeSource = null;
    S.activeSourceData = null;
    S.activeCode = null;
    S.activeCodeData = null;
    toast(T(kind === "undo" ? "classic.common.undone" : "classic.common.redone"));
    await refreshAll();
    if (S.view === "sources") renderSourceViewer();
  } catch (e) { toast(e.message); }
}

async function verifyAudit() {
  try {
    const res = await api("/api/audit/verify");
    if (res.ok) toast(T("classic.audit.ok", { count: res.events }));
    else toast(T("classic.audit.broken", { count: res.errors.length }));
  } catch (e) { toast(e.message); }
}

async function exportReport() {
  const fmt = $("#report-format").value || "xlsx";
  setStatus(T("classic.status.preparingExport", { format: fmt.toUpperCase() }));
  try {
    const resp = await fetch("/api/exports", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ format: fmt }),
    });
    if (!resp.ok) {
      let message = `${resp.status} ${resp.statusText}`;
      try { message = (await resp.json()).error || message; } catch (_) { /* ignore */ }
      throw new Error(message);
    }
    const blob = await resp.blob();
    let filename = `qualix-export.${fmt}`;
    const cd = resp.headers.get("Content-Disposition") || "";
    const match = cd.match(/filename="([^"]+)"/);
    if (match) filename = match[1];
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    toast(T("classic.msg.exported", { filename }));
  } catch (e) {
    toast(e.message, 4200);
  } finally {
    setStatus(T("classic.common.ready"));
  }
}

async function saveReport() {
  try {
    await api("/api/reports", { method: "POST", body: { name: T("classic.ribbon.label.project_summary") } });
    toast(T("classic.msg.reportSaved"));
    await refreshTree();
  } catch (e) { toast(e.message); }
}

// ---- modal ---------------------------------------------------------------

function showModal(title, bodyHtml, onOk, okLabel = T("classic.common.ok")) {
  $("#modal-title").textContent = title;
  $("#modal-body").innerHTML = bodyHtml;
  $("#modal-ok").textContent = okLabel;
  const modal = $("#modal");
  modal.classList.remove("hidden");
  const close = () => {
    modal.classList.add("hidden");
    $("#modal-ok").onclick = null;
    $("#modal-cancel").onclick = null;
  };
  $("#modal-cancel").onclick = close;
  $("#modal-ok").onclick = async () => {
    try {
      const keep = await onOk();
      if (keep !== false) close();
    } catch (e) { toast(e.message); }
  };
  const first = $("#modal-body input, #modal-body select, #modal-body textarea");
  if (first) setTimeout(() => first.focus(), 30);
  return close;
}

// ---- views / tabs --------------------------------------------------------

function switchView(view) {
  S.view = view;
  $$(".view-tab").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  $$(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${view}`));
  const ctx = $("#view-context");
  if (ctx) ctx.textContent = view === "welcome" ? "" : T("classic.views.detailContext", {
    name: $(`.view-tab[data-view="${view}"]`)?.textContent || view,
  });
  if (view === "sources") {
    loadSources();
    if (S.activeSource) openSource(S.activeSource.item_id);
  }
  if (view === "codes") {
    loadCodes();
    if (S.activeCode) openCode(S.activeCode.id);
  }
  if (view === "queries") loadCodes().then(renderPickers).then(loadSavedSearches);
  if (view === "framework") loadFrameworks();
  if (view === "cases") loadCases();
  if (view === "graph") drawGraph();
  if (view === "ai") loadAIReview();
  if (view === "report") loadReport();
  if (view === "welcome") renderWelcomeStats();
}

// ---- tree ----------------------------------------------------------------

async function loadChildren(parentId) {
  const key = parentId || "root";
  const q = parentId ? `?parent=${encodeURIComponent(parentId)}` : "";
  const data = await api(`/api/tree${q}`);
  S.tree.set(key, data.items);
  return data.items;
}

async function refreshTree() {
  S.tree.clear();
  await loadChildren(null);
  for (const id of Array.from(S.expanded)) {
    if (id !== "root") {
      try { await loadChildren(id); } catch { S.expanded.delete(id); }
    }
  }
  renderTree();
}

const ICONS = {
  folder: "▸", source: "▤", code: "◇", case: "◎", classification: "▣",
  framework_matrix: "▥", query: "⌕", matrix: "▦", report: "▤",
  set: "◫", model: "◈", memo: "✎", relationship_type: "⇄", relationship: "⇄",
};

function renderTree() {
  const box = $("#tree");
  box.innerHTML = "";
  if (S.filter.trim() && S.filterResults) {
    renderFilterResults(box);
    return;
  }
  const build = (parentKey, container) => {
    const items = S.tree.get(parentKey) || [];
    if (!items.length && parentKey === "root") {
      const importLabel = `<strong>${esc(T("classic.import.button"))}</strong>`;
      const codeLabel = `<strong>${esc(T("classic.ribbon.label.new_code"))}</strong>`;
      container.innerHTML = `<div class="empty-state" style="padding:26px 10px"><p>${esc(T("classic.tree.empty"))}<br>${T("classic.tree.emptyHint", { import: importLabel, code: codeLabel })}</p></div>`;
      return;
    }
    for (const it of items) {
      const row = document.createElement("div");
      row.className = "tree-item" + (S.selectedId === it.id ? " selected" : "");
      row.dataset.id = it.id;
      const isOpen = S.expanded.has(it.id);
      row.innerHTML = `
        <span class="tree-toggle">${it.has_children ? (isOpen ? "▾" : "▸") : ""}</span>
        <span class="tree-icon">${ICONS[it.type] || "•"}</span>
        <span class="tree-label">${esc(it.name)}</span>
        ${it.type === "code" ? `<span class="tree-count">${it.refs}</span>` : ""}`;
      row.addEventListener("click", async (ev) => {
        if (ev.target.classList.contains("tree-toggle") && it.has_children) {
          if (S.expanded.has(it.id)) S.expanded.delete(it.id);
          else { S.expanded.add(it.id); if (!S.tree.has(it.id)) await loadChildren(it.id); }
          renderTree();
          return;
        }
        S.selectedId = it.id;
        renderTree();
        setStatus(T("classic.status.selected", { name: it.hierarchical_name || it.name }));
        onSelectItem(it);
      });
      container.appendChild(row);
      if (it.has_children && isOpen) {
        const kids = document.createElement("div");
        kids.className = "tree-children";
        build(it.id, kids);
        container.appendChild(kids);
      }
    }
  };
  build("root", box);
}

function renderFilterResults(box) {
  const items = S.filterResults || [];
  if (!items.length) {
    box.innerHTML = `<div class="empty-state" style="padding:22px 8px"><p>${esc(T("classic.tree.noMatch"))}</p></div>`;
    return;
  }
  for (const it of items) {
    const row = document.createElement("div");
    row.className = "tree-item";
    row.innerHTML = `<span class="tree-icon">${ICONS[it.type] || "•"}</span>
      <span class="tree-label" title="${esc(it.hierarchical_name)}">${esc(it.name)}</span>`;
    row.addEventListener("click", () => {
      S.selectedId = it.id;
      onSelectItem(it);
    });
    box.appendChild(row);
  }
}

async function applyFilter(q) {
  S.filter = q;
  if (!q.trim()) { S.filterResults = null; renderTree(); return; }
  try {
    const data = await api(`/api/tree-search?q=${encodeURIComponent(q)}`);
    S.filterResults = data.items || [];
    renderTree();
  } catch { S.filterResults = []; renderTree(); }
}

function onSelectItem(it) {
  if (it.type === "source") { switchView("sources"); openSource(it.id); }
  else if (it.type === "code") { switchView("codes"); openCode(it.id); }
  else if (it.type === "framework_matrix") { switchView("framework"); openFramework(it.id); }
  else if (it.type === "case" || it.type === "classification") { switchView("cases"); }
  else if (it.type === "memo") { switchView("sources"); openSource(it.id); }
  else toast(T("classic.msg.itemType", { type: it.type, name: it.name }));
}

// ---- sources -------------------------------------------------------------

// Span coordinates in the API are Unicode code points (Python `len`/slicing),
// while DOM selection and JS string slicing use UTF-16 code units.  These
// helpers keep the two domains separate — without them an emoji or any other
// astral-plane character makes every following offset drift by one per char.
function cpIndexToU16(text, cp) {
  if (cp <= 0) return 0;
  let u16 = 0, n = 0;
  for (const ch of text || "") {
    if (n >= cp) break;
    u16 += ch.length;
    n += 1;
  }
  return u16;
}

function u16IndexToCp(text, u16) {
  if (u16 <= 0) return 0;
  return Array.from((text || "").slice(0, u16)).length;
}

function sliceCp(text, start, end) {
  return Array.from(text || "").slice(start, end).join("");
}

async function loadSources() {
  const data = await api("/api/sources");
  S.sources = data.sources;
  renderSourceList();
}

function renderSourceList() {
  const box = $("#source-list");
  const count = $("#sources-count");
  if (count) {
    count.textContent = T(S.sources.length === 1 ? "classic.sources.countOne" : "classic.sources.countOther", {
      count: S.sources.length,
    });
  }
  if (!S.sources.length) {
    const importLabel = `<strong>${esc(T("classic.sources.import"))}</strong>`;
    const newTextLabel = `<strong>${esc(T("classic.sources.newText"))}</strong>`;
    box.innerHTML = `<div class="empty-state"><div class="empty-glyph">▤</div>
      <p>${T("classic.sources.emptyList", { import: importLabel, newText: newTextLabel })}</p></div>`;
    return;
  }
  box.innerHTML = S.sources.map((s) => `
    <div class="list-row ${S.activeSource?.item_id === s.item_id ? "selected" : ""}" data-id="${s.item_id}">
      <span class="name">${esc(s.name)}</span>
      <span class="meta">${esc(s.format)} · ${esc(T("source.words", { count: s.word_count }))}</span>
    </div>`).join("");
  $$(".list-row", box).forEach((el) => el.addEventListener("click", () => openSource(el.dataset.id)));
}

async function openSource(id) {
  try {
    const seq = ++S.sourceSeq;
    await ensureCoders();
    const q = S.coderFilter ? `?coder=${encodeURIComponent(S.coderFilter)}` : "";
    const data = await api(`/api/sources/${encodeURIComponent(id)}${q}`);
    if (seq !== S.sourceSeq) return;
    S.activeSource = data.source;
    S.activeSourceData = data;
    renderSourceViewer();
    renderSourceList();
    setStatus(T("classic.status.openedSource", { name: data.source.name }));
  } catch (e) { if (S.sourceSeq) toast(e.message); }
}

function buildHighlightedText(text, refs) {
  text = text || "";
  // Translate code-point offsets from the API into UTF-16 indices once.
  const spans = refs.map((r) => {
    const s = cpIndexToU16(text, r.start_x);
    const e = cpIndexToU16(text, r.start_x + r.length_x);
    return { ...r, u16Start: s, u16End: e };
  });
  const points = new Set([0, text.length]);
  for (const r of spans) {
    points.add(Math.max(0, Math.min(text.length, r.u16Start)));
    points.add(Math.max(0, Math.min(text.length, r.u16End)));
  }
  const pts = Array.from(points).sort((a, b) => a - b);
  let html = "";
  for (let i = 0; i < pts.length - 1; i++) {
    const a = pts[i], b = pts[i + 1];
    if (a === b) continue;
    const seg = text.slice(a, b);
    const active = spans.filter((r) => r.u16Start <= a && r.u16End >= b);
    if (active.length) {
      const first = active[0];
      const titles = active.map((r) => `[${r.is_ai ? T("classic.coding.aiAgent") : (r.coder_name || T("classic.coding.human"))} · ${r.code_path || r.code_name}] ${sliceCp(text, r.start_x, r.start_x + r.length_x).slice(0, 120)}`).join("\n");
      const aiClass = active.some((r) => r.is_ai) ? " ai-ref" : "";
      html += `<mark class="ref${active.length > 1 ? " multi" : ""}${aiClass}" data-refs="${active.map((r) => r.id).join(",")}" style="background:${colorForCode(first.code_id)}" title="${esc(titles)}">${esc(seg)}</mark>`;
    } else {
      html += esc(seg);
    }
  }
  return html;
}

function renderSourceViewer() {
  const box = $("#source-viewer");
  const data = S.activeSourceData;
  if (!data) {
    box.innerHTML = `<div class="empty-state"><div class="empty-glyph">▤</div>
      <p>${esc(T("classic.sources.empty"))}</p></div>`;
    return;
  }
  const src = data.source;
  const refs = data.references || [];
  const annotations = data.annotations || [];
  const cov = (data.coverage.coverage * 100).toFixed(1);
  const selectFirstTitle = esc(T("classic.coding.selectTextFirst"));
  box.innerHTML = `
    <div class="source-header">
      <div>
        <div class="source-title">${esc(src.name)}</div>
        <div class="source-meta">${esc(T("classic.sources.meta", {
          path: src.hierarchical_name || "", format: src.format || "", words: src.word_count ?? 0, coverage: cov,
        }))}</div>
      </div>
      <div class="row tight">
        <button id="src-annotate-sel" class="btn" title="${selectFirstTitle}"><span aria-hidden="true">✎</span> ${esc(T("classic.coding.annotate"))}</button>
        <button id="src-code-sel" class="btn primary" title="${selectFirstTitle}"><span aria-hidden="true">◇</span> ${esc(T("classic.coding.codeSelectionButton"))}</button>
      </div>
    </div>
    <div class="source-layout">
      <div class="source-text-col">
        <div id="source-text" class="source-text" data-source-id="${src.item_id}">${buildHighlightedText(src.plain_text || "", refs)}</div>
      </div>
      <div class="ref-panel">
        <div class="row tight" style="justify-content:space-between;align-items:center">
          <h4 style="margin:0">${esc(T("classic.coding.referencesHeading", { count: refs.length }))}</h4>
          <label class="mini">${esc(T("app.references.coder"))} <select id="src-coder-select">${coderOptionsHtml(S.coderFilter)}</select></label>
        </div>
        ${data.total_references != null && data.total_references !== refs.length ? `<div class="mini">${esc(T("classic.sources.hiddenByCoder", { count: data.total_references - refs.length }))}</div>` : ""}
        <ul class="ref-list" id="src-ref-list">
          ${refs.map((r) => `
            <li data-id="${r.id}">
              <div class="ref-body">
                <div><span class="ref-swatch" style="background:${colorForCode(r.code_id)}"></span><strong>${esc(r.code_name)}</strong> ${coderBadgeHtml(r)}</div>
                <div class="ref-text">${esc(r.coded_text.slice(0, 140))}</div>
              </div>
              <button class="ref-delete" data-ref="${r.id}" title="${esc(T("classic.coding.removeCoding"))}">✕</button>
            </li>`).join("") || `<li class="muted small">${esc(T("classic.coding.noRefs"))}</li>`}
        </ul>
        <h4 style="margin-top:14px">${esc(T("classic.annotations.heading", { count: annotations.length }))}</h4>
        <ul class="ref-list" id="src-ann-list">
          ${annotations.map((a) => `
            <li data-id="${a.id}">
              <div class="ref-body">
                <div class="ref-text">${esc(a.text)}</div>
                <div class="mini">@${a.start_x}+${a.length_x}</div>
              </div>
              <button class="ref-delete ann-delete" data-ann="${a.id}" title="${esc(T("classic.annotations.delete"))}">✕</button>
            </li>`).join("") || `<li class="muted small">${esc(T("classic.coding.noAnnotations"))}</li>`}
        </ul>
      </div>
    </div>`;
  $("#src-code-sel").onclick = startCodeSelection;
  $("#src-annotate-sel").onclick = startAnnotationSelection;
  const srcCoder = $("#src-coder-select");
  if (srcCoder) srcCoder.onchange = () => {
    S.coderFilter = srcCoder.value;
    S.sourceSeq++; S.codeSeq++;
    openSource(src.item_id);
  };
  $$(".ref-delete:not(.ann-delete)", box).forEach((btn) => btn.addEventListener("click", async () => {
    if (!confirm(T("classic.coding.removeRefConfirm"))) return;
    await api(`/api/references/${btn.dataset.ref}`, { method: "DELETE" });
    await openSource(src.item_id);
    refreshTree(); loadCodes(); refreshProjectChrome();
  }));
  $$(".ann-delete", box).forEach((btn) => btn.addEventListener("click", async () => {
    if (!confirm(T("classic.coding.deleteAnnotationConfirm"))) return;
    await api(`/api/annotations/${btn.dataset.ann}`, { method: "DELETE" });
    await openSource(src.item_id);
    refreshProjectChrome();
  }));
}

async function startAnnotationSelection() {
  const container = $("#source-text");
  const offs = selectionOffsets(container);
  if (!offs) { toast(T("classic.coding.selectFirst")); return; }
  const fullText = S.activeSource.plain_text || "";
  const startCp = u16IndexToCp(fullText, offs.start);
  const endCp = u16IndexToCp(fullText, offs.end);
  showModal(T("classic.coding.addAnnotationTitle"), `
    <blockquote style="margin:0 0 10px;padding:8px 10px;background:#FAF7FC;border-left:3px solid #801A96;border-radius:3px;font-size:12.5px">${esc(sliceCp(fullText, startCp, endCp) || T("classic.coding.documentFallback"))}</blockquote>
    <div class="row"><textarea id="annotation-text" rows="4" placeholder="${T("classic.coding.annotationPlaceholder")}"></textarea></div>`,
    async () => {
      const text = $("#annotation-text").value.trim();
      if (!text) throw new Error(T("classic.coding.enterAnnotation"));
      await api("/api/annotations", { method: "POST", body: {
        item_id: S.activeSource.item_id, text,
        start_x: startCp, length_x: endCp - startCp,
      }});
      window.getSelection().removeAllRanges();
      await openSource(S.activeSource.item_id);
      refreshProjectChrome();
    }, T("classic.coding.saveAnnotation"));
}

function selectionOffsets(container) {
  const sel = window.getSelection();
  if (!sel || sel.isCollapsed || !sel.rangeCount) return null;
  const range = sel.getRangeAt(0);
  if (!container.contains(range.commonAncestorContainer)) return null;
  const nodeOffset = (node, offset, isEnd) => {
    const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
    let pos = 0, n;
    while ((n = walker.nextNode())) {
      if (n === node) return pos + offset;
      if (isEnd && n.contains && n.contains(node)) return pos + offset;
      pos += n.textContent.length;
    }
    if (node === container) {
      let p = 0;
      for (let i = 0; i < offset && i < container.childNodes.length; i++) {
        p += container.childNodes[i].textContent.length;
      }
      return p;
    }
    return pos;
  };
  const start = nodeOffset(range.startContainer, range.startOffset, false);
  const end = nodeOffset(range.endContainer, range.endOffset, true);
  if (start == null || end == null || end <= start) return null;
  return { start, end };
}

async function startCodeSelection() {
  const container = $("#source-text");
  const offs = selectionOffsets(container);
  if (!offs) { toast(T("classic.coding.selectFirst")); return; }
  const fullText = S.activeSource.plain_text || "";
  // DOM selection returns UTF-16 indices; convert once to API code points.
  const startCp = u16IndexToCp(fullText, offs.start);
  const endCp = u16IndexToCp(fullText, offs.end);
  await loadCodes();
  const opts = S.codes.map((c) => `<option value="${c.code_id}">${esc(c.hierarchical_name || c.name)}</option>`).join("");
  showModal(T("classic.coding.codeSelectionTitle"), `
    <p class="small muted">${T("classic.coding.characters", { start: startCp, end: endCp })}</p>
    <blockquote style="margin:0 0 10px;padding:8px 10px;background:#FAF7FC;border-left:3px solid #801A96;border-radius:3px;font-size:12.5px">${esc(sliceCp(fullText, startCp, endCp))}</blockquote>
    <div class="row"><select id="code-select">${opts}</select></div>
    <div class="row"><input id="new-code-name" placeholder="${T("classic.coding.newCodePlaceholder")}"></div>`,
    async () => {
      let codeId = $("#new-code-name").value.trim()
        ? (await api("/api/items", { method: "POST", body: { type: "code", name: $("#new-code-name").value.trim() } })).item.id
        : $("#code-select").value;
      if (!codeId) throw new Error(T("classic.coding.chooseOrCreate"));
      await api("/api/references", { method: "POST", body: {
        code_id: codeId, source_id: S.activeSource.item_id,
        start_x: startCp, length_x: endCp - startCp,
      }});
      window.getSelection().removeAllRanges();
      await openSource(S.activeSource.item_id);
      refreshTree(); loadCodes(); refreshProjectChrome();
    }, T("classic.coding.codeIt"));
}

// ---- codes ---------------------------------------------------------------

async function loadCodes() {
  const data = await api("/api/codes");
  S.codes = data.codes;
  renderCodeList();
  return data;
}

function renderCodeList() {
  const box = $("#code-list");
  const count = $("#codes-count");
  if (count) {
    count.textContent = T(S.codes.length === 1 ? "classic.codes.countOne" : "classic.codes.countOther", {
      count: S.codes.length,
    });
  }
  if (!S.codes.length) {
    const newCodeLabel = `<strong>${esc(T("classic.codes.new"))}</strong>`;
    box.innerHTML = `<div class="empty-state"><div class="empty-glyph">◇</div>
      <p>${T("classic.codes.emptyList", { newCode: newCodeLabel })}</p></div>`;
    return;
  }
  box.innerHTML = S.codes.map((c) => `
    <div class="list-row ${S.activeCode?.id === c.code_id ? "selected" : ""}" data-id="${c.code_id}">
      <span class="name">${esc(c.name)}</span>
      <span class="meta">${esc(T("classic.codes.meta", { refs: c.reference_count, sources: c.source_count }))}</span>
    </div>`).join("");
  $$(".list-row", box).forEach((el) => el.addEventListener("click", () => openCode(el.dataset.id)));
}

async function openCode(id) {
  try {
    const seq = ++S.codeSeq;
    await ensureCoders();
    const q = S.coderFilter ? `?coder=${encodeURIComponent(S.coderFilter)}` : "";
    const data = await api(`/api/codes/${encodeURIComponent(id)}${q}`);
    if (seq !== S.codeSeq) return;
    S.activeCode = data.code;
    S.activeCodeData = data;
    renderCodeDetail();
    renderCodeList();
    setStatus(T("classic.status.openedCode", { name: data.code.hierarchical_name }));
  } catch (e) { toast(e.message); }
}

function renderCodeDetail() {
  const box = $("#code-detail");
  const data = S.activeCodeData;
  if (!data) {
    box.innerHTML = `<div class="empty-state"><div class="empty-glyph">◇</div>
      <p>${esc(T("classic.codes.empty"))}</p></div>`;
    return;
  }
  const refs = data.references;
  box.innerHTML = `
    <div class="source-header">
      <div>
        <div class="source-title">${esc(data.code.name)}</div>
        <div class="source-meta">${esc(T("classic.codes.detailMeta", {
          path: data.code.hierarchical_name || "", refs: refs.length,
          sources: data.coverage.source_count ?? 0,
          coverage: (data.coverage.coverage * 100).toFixed(1),
        }))}</div>
      </div>
      <div class="row tight">
        <label class="mini">${esc(T("app.references.coder"))} <select id="code-coder-select">${coderOptionsHtml(S.coderFilter)}</select></label>
      </div>
    </div>
    ${data.total_references != null && data.total_references !== refs.length ? `<div class="mini">${esc(T("classic.codes.hiddenByCoder", { count: data.total_references - refs.length }))}</div>` : ""}
    <ul class="ref-list">
      ${refs.map((r) => `
        <li>
          <div class="ref-body">
            <a href="#" class="ref-open-source" data-source="${r.source_id}">${esc(r.source_path)}</a>
            <span class="mini">@${r.start_x}+${r.length_x}</span> ${coderBadgeHtml(r)}
            <div class="ref-text">${esc(r.coded_text)}</div>
          </div>
          <button class="ref-delete" data-ref="${r.id}" title="${esc(T("classic.coding.removeCoding"))}">✕</button>
        </li>`).join("") || `<li class="muted small">${esc(data.total_references ? T("classic.codes.noRefsFilter") : T("classic.codes.notCoded"))}</li>`}
    </ul>`;
  const codeCoder = $("#code-coder-select");
  if (codeCoder) codeCoder.onchange = () => {
    S.coderFilter = codeCoder.value;
    S.sourceSeq++; S.codeSeq++;
    openCode(data.code.id);
  };
  $$(".ref-open-source", box).forEach((a) => a.addEventListener("click", (ev) => {
    ev.preventDefault();
    switchView("sources");
    openSource(a.dataset.source);
  }));
  $$(".ref-delete", box).forEach((btn) => btn.addEventListener("click", async () => {
    if (!confirm(T("classic.coding.removeRefConfirm"))) return;
    await api(`/api/references/${btn.dataset.ref}`, { method: "DELETE" });
    loadCodes(); openCode(data.code.id); refreshTree(); refreshProjectChrome();
  }));
}

// ---- queries -------------------------------------------------------------

function renderPickers() {
  const html = S.codes.map((c) =>
    `<label><input type="checkbox" value="${c.code_id}"> ${esc(c.hierarchical_name || c.name)} <span class="mini">(${c.reference_count})</span></label>`
  ).join("") || `<div class="muted small">${esc(T("classic.queries.noCodes"))}</div>`;
  $("#cq-codes").innerHTML = html;
  $("#mx-codes").innerHTML = html;
}

function checkedCodes(containerId) {
  return $$(`#${containerId} input[type=checkbox]:checked`).map((el) => el.value);
}

function renderTextSearchResult(res) {
  const box = $("#ts-results");
  if (!res || !Array.isArray(res.hits)) {
    box.innerHTML = `<div class="empty-state" style="padding:18px"><p>${esc(T("classic.queries.noMatches"))}</p></div>`;
    return;
  }
  if (!res.hits.length) {
    box.innerHTML = `<div class="empty-state" style="padding:18px"><p>${esc(T("classic.queries.noMatches"))}</p></div>`;
    setStatus(T("classic.status.searchHits", { count: 0 }));
    return;
  }
  box.innerHTML = `<div class="mini" style="padding:4px 2px">${esc(T("classic.queries.hitCount", { count: res.total }))}</div>` + res.hits.map((h) => `
    <div class="hit">
      <div class="where">${esc(h.source_path)} · ${esc(T("classic.queries.position", { pos: h.start }))}</div>
      <div>…${esc(h.context_before)}<em>${esc(h.text)}</em>${esc(h.context_after)}…</div>
    </div>`).join("");
  setStatus(T("classic.status.searchHits", { count: res.total }));
}

async function runTextSearch() {
  const raw = $("#ts-q").value.trim();
  if (!raw) return;
  const mode = $("#ts-mode").value;
  const q = mode === "phrase" ? raw.replace(/^["“”']+|["“”']+$/g, "") : raw;
  const params = new URLSearchParams({
    q, mode,
    match_case: $("#ts-case").checked ? "1" : "0",
    whole_words: $("#ts-whole").checked ? "1" : "0",
    wildcards: $("#ts-wild").checked ? "1" : "0",
  });
  try {
    const res = await api(`/api/queries/text-search?${params}`);
    renderTextSearchResult(res);
  } catch (e) { toast(e.message); }
}

let activeSavedCriteria = null;

async function loadSavedSearches() {
  const sel = $("#ts-saved");
  if (!sel) return;
  try {
    const res = await api("/api/saved-queries?type=text_search");
    const current = sel.value;
    sel.innerHTML = `<option value="">${esc(T("classic.queries.savedSearches"))}</option>` +
      (res.queries || []).map((q) => `<option value="${esc(q.item_id)}">${esc(q.name)}</option>`).join("");
    if (current && (res.queries || []).some((q) => q.item_id === current)) sel.value = current;
  } catch { /* saved searches are optional */ }
}

async function saveTextSearch() {
  const raw = $("#ts-q").value.trim();
  if (!raw) { toast(T("classic.msg.enterSearchBeforeSave")); return; }
  const mode = $("#ts-mode").value;
  const q = mode === "phrase" ? raw.replace(/^["“”']+|["“”']+$/g, "") : raw;
  const name = ($("#ts-saved-name").value.trim() || q.slice(0, 80)).slice(0, 200);
  const criteria = {
    ...(activeSavedCriteria || {}),
    query: q, mode,
    match_case: $("#ts-case").checked, whole_words: $("#ts-whole").checked,
    wildcards: $("#ts-wild").checked,
  };
  try {
    await api("/api/saved-queries", { method: "POST", body: {
      name, query_type: "text_search", criteria,
    }});
    $("#ts-saved-name").value = "";
    activeSavedCriteria = criteria;
    await loadSavedSearches();
    toast(T("classic.msg.searchSaved"));
  } catch (e) { toast(e.message); }
}

async function runSavedTextSearch() {
  const id = $("#ts-saved").value;
  if (!id) { toast(T("classic.msg.selectSavedSearch")); return; }
  try {
    const res = await api(`/api/saved-queries/${encodeURIComponent(id)}/run`, { method: "POST", body: {} });
    const c = res.query.criteria || {};
    activeSavedCriteria = { ...c };
    $("#ts-q").value = c.query || "";
    $("#ts-mode").value = c.mode || "all";
    $("#ts-case").checked = !!c.match_case;
    $("#ts-whole").checked = c.whole_words !== false;
    $("#ts-wild").checked = !!c.wildcards;
    renderTextSearchResult(res.result);
  } catch (e) { toast(e.message); }
}

async function deleteSavedTextSearch() {
  const id = $("#ts-saved").value;
  if (!id) { toast(T("classic.msg.selectSavedSearch")); return; }
  try {
    await api(`/api/saved-queries/${encodeURIComponent(id)}`, { method: "DELETE" });
    await loadSavedSearches();
    toast(T("classic.msg.savedSearchDeleted"));
  } catch (e) { toast(e.message); }
}

async function runWordFreq() {
  const params = new URLSearchParams({
    min_length: $("#wf-minlen").value || "1",
    stop_words: $("#wf-stop").checked ? "1" : "0",
  });
  try {
    const res = await api(`/api/queries/word-frequency?${params}`);
    const max = Math.max(1, ...res.words.map((w) => w.count));
    $("#wf-results").innerHTML =
      `<div class="mini" style="padding:4px 2px">${esc(T("classic.queries.wordFreqSummary", { total: res.total_words, distinct: res.distinct_words }))}</div>` +
      res.words.map((w) => `
        <div class="bar-row">
          <div class="bar-label" title="${esc(w.word)}">${esc(w.word)}</div>
          <div class="bar-track"><div class="bar-fill" style="width:${(w.count / max * 100).toFixed(1)}%"></div></div>
          <div class="bar-num">${w.count}</div>
        </div>`).join("");
    setStatus(T("classic.status.wordFrequency", { count: res.distinct_words }));
  } catch (e) { toast(e.message); }
}

async function runCodingQuery() {
  const ids = checkedCodes("cq-codes");
  if (!ids.length) { toast(T("classic.msg.tickOneCode")); return; }
  const op = $("#cq-op").value;
  let criteria;
  if (op === "ANDNOT") {
    if (ids.length < 2) { toast(T("classic.msg.tickTwoCodes")); return; }
    criteria = { op: "AND", children: [
      { code_id: ids[0] },
      { op: "NOT", children: ids.slice(1).map((id) => ({ code_id: id })) },
    ]};
  } else if (op === "NEAR") {
    criteria = { op: "NEAR", distance: parseInt($("#cq-dist").value || "100", 10),
                 children: ids.map((id) => ({ code_id: id })) };
  } else {
    criteria = { op, children: ids.map((id) => ({ code_id: id })) };
  }
  try {
    const res = await api("/api/queries/coding", { method: "POST", body: { criteria } });
    const box = $("#cq-results");
    if (!res.sources.length) { box.innerHTML = `<div class="empty-state" style="padding:18px"><p>${esc(T("classic.queries.noCodingMatch"))}</p></div>`; return; }
    box.innerHTML = `<div class="mini" style="padding:4px 2px">${esc(T("classic.queries.segmentSummary", { segments: res.total_segments, sources: res.source_count }))}</div>` +
      res.sources.map((s) => `
        <div class="hit">
          <div class="where">${esc(s.source_name)}</div>
          ${s.segments.map((seg) => `<div>@${seg.start}+${seg.length}: <em>${esc((seg.text || "").slice(0, 240))}</em></div>`).join("")}
        </div>`).join("");
    setStatus(T("classic.status.codingQuery", { count: res.total_segments }));
  } catch (e) { toast(e.message); }
}

async function runMatrix() {
  const ids = checkedCodes("mx-codes");
  if (!ids.length) { toast(T("classic.msg.tickOneCode")); return; }
  const rows = ids.map((id) => ({ kind: "code", id }));
  const columns = ids.map((id) => ({ kind: "code", id }));
  try {
    const res = await api("/api/queries/matrix", { method: "POST", body: {
      rows, columns, count: $("#mx-count").value,
    }});
    const nameOf = (cid) => (S.codes.find((c) => c.code_id === cid) || {}).name || cid;
    let html = `<table class="grid"><thead><tr><th></th>${ids.map((c) => `<th>${esc(nameOf(c))}</th>`).join("")}</tr></thead><tbody>`;
    ids.forEach((rid, i) => {
      html += `<tr><th>${esc(nameOf(rid))}</th>${res.cells[i].map((n) => `<td class="num">${n}</td>`).join("")}</tr>`;
    });
    html += `</tbody></table>`;
    $("#mx-results").innerHTML = html;
  } catch (e) { toast(e.message); }
}

async function openCodingComparison() {
  await loadCodes();
  if (S.codes.length < 2) { toast(T("classic.msg.twoCodesFirst")); return; }
  const opts = S.codes.map((c) => `<option value="${c.code_id}">${esc(c.hierarchical_name || c.name)}</option>`).join("");
  showModal(T("classic.modal.codingComparison"), `
    <p class="small muted">${esc(T("classic.compare.codingDesc"))}</p>
    <div class="row"><select id="cc-a">${opts}</select></div>
    <div class="row"><select id="cc-b">${opts}</select></div>
    <div id="cc-result"></div>`,
    async () => {
      const res = await api("/api/queries/coding-comparison", { method: "POST", body: {
        code_a: $("#cc-a").value, code_b: $("#cc-b").value } });
      const na = T("classic.compare.notAvailable");
      let detail = T("classic.compare.agreed", {
        agreed: res.chars_agreed, onlyA: res.chars_only_a, onlyB: res.chars_only_b,
      });
      if (res.kappa_undefined_reason) {
        detail += ` · ${T("classic.compare.kappaUndefined", { reason: res.kappa_undefined_reason })}`;
      }
      if (res.excluded_references) {
        detail += ` · ${T("classic.compare.excludedRefs", { count: res.excluded_references })}`;
      }
      $("#cc-result").innerHTML = `<div class="stat-grid" style="margin:12px 0 0">
        <div class="stat-card"><div class="stat-label">${esc(T("classic.compare.agreement"))}</div><div class="stat-value">${(res.agreement * 100).toFixed(1)}%</div></div>
        <div class="stat-card"><div class="stat-label">${esc(T("classic.compare.kappa"))}</div><div class="stat-value">${res.kappa == null ? esc(na) : res.kappa.toFixed(3)}</div></div>
      </div><div class="mini">${esc(detail)}</div>`;
      return false;  // keep the modal open to show results
    }, T("app.nav.compare"));
}

async function openHumanAICompare() {
  await loadCodes();
  if (!S.codes.length) { toast(T("classic.msg.noCodes")); return; }
  const opts = S.codes.map((c) =>
    `<option value="${esc(c.code_id)}">${esc(c.hierarchical_name || c.name)}</option>`).join("");
  showModal(T("classic.modal.humanVsAi"), `
    <p class="small muted">${esc(T("classic.compare.humanAiDesc"))}</p>
    <div class="row"><select id="hai-code"><option value="">${esc(T("classic.compare.allAiCodes"))}</option>${opts}</select></div>
    <div id="hai-result"></div>`,
    async () => {
      const cid = $("#hai-code").value;
      const res = await api("/api/queries/human-ai-comparison", {
        method: "POST", body: cid ? { code_id: cid } : {} });
      const pct = (res.agreement * 100).toFixed(1);
      const na = T("classic.compare.notAvailable");
      const kappa = res.kappa == null ? na : res.kappa.toFixed(3);
      let summary = T("classic.compare.humanAiAgreed", {
        agreed: res.chars_agreed, onlyAi: res.chars_only_ai, onlyHuman: res.chars_only_human,
      });
      if (res.kappa_undefined_reason) {
        summary += ` · ${T("classic.compare.kappaUndefined", { reason: res.kappa_undefined_reason })}`;
      }
      const cards = `<div class="stat-grid" style="margin:12px 0 0">
        <div class="stat-card"><div class="stat-label">${esc(T("classic.compare.agreement"))}</div><div class="stat-value">${pct}%</div></div>
        <div class="stat-card"><div class="stat-label">${esc(T("classic.compare.cohensKappa"))}</div><div class="stat-value">${esc(kappa)}</div></div>
        <div class="stat-card"><div class="stat-label">${esc(T("classic.compare.aiRefs"))}</div><div class="stat-value">${res.ai_references ?? 0}</div></div>
        <div class="stat-card"><div class="stat-label">${esc(T("classic.compare.humanRefs"))}</div><div class="stat-value">${res.human_references ?? 0}</div></div>
      </div>
      <div class="mini">${esc(summary)}</div>`;
      const codeRows = (res.by_code || []).map((c) => {
        const srcRows = (c.sources || []).filter((s) => (s.spans_ai || []).length || (s.spans_human || []).length);
        const side = srcRows.length ? `<div class="hai-grid">` + srcRows.map((s) => `
          <div>
            <div class="mini">${esc(T("classic.compare.perSource", {
              source: s.source_name || "", agreed: s.chars_agreed,
              onlyAi: s.chars_only_ai, onlyHuman: s.chars_only_human,
            }))}</div>
            <div class="hai-grid">
              <div class="hai-col"><h5>${esc(T("classic.coding.aiAgent"))}</h5>${(s.spans_ai || []).map((x) => `<div class="hai-span ai">${esc(x.text)}</div>`).join("") || `<span class="muted">-</span>`}</div>
              <div class="hai-col"><h5>${esc(T("classic.coding.human"))}</h5>${(s.spans_human || []).map((x) => `<div class="hai-span">${esc(x.text)}</div>`).join("") || `<span class="muted">-</span>`}</div>
            </div>
          </div>`).join("") + `</div>` : "";
        return `<div class="card" style="margin-top:10px"><strong>${esc(c.code_path || c.code_name)}</strong>
          <span class="mini">· ${esc(T("classic.compare.codeAgreement", {
            agreement: (c.agreement * 100).toFixed(1),
            kappa: c.kappa == null ? na : c.kappa.toFixed(3),
          }))}</span>
          ${side}</div>`;
      }).join("");
      $("#hai-result").innerHTML = cards + (codeRows || `<div class="empty-state" style="padding:16px"><p>${esc(T("classic.compare.noAiRefs"))}</p></div>`);
      return false;
    }, T("app.nav.compare"));
}

// ---- framework -----------------------------------------------------------

async function loadFrameworks() {
  const data = await api("/api/frameworks");
  const box = $("#fw-list");
  box.innerHTML = data.frameworks.map((f) => `
    <div class="list-row" data-id="${f.id}">
      <span class="name">${esc(f.name)}</span>
      <span class="meta">${esc(T("classic.framework.meta", {
        rows: (f.config.rows || []).length, cols: (f.config.columns || []).length,
      }))}</span>
    </div>`).join("") || `<div class="empty-state" style="padding:20px"><p>${esc(T("classic.framework.empty"))}</p></div>`;
  $$(".list-row", box).forEach((el) => el.addEventListener("click", () => openFramework(el.dataset.id)));
}

async function openFramework(id) {
  try {
    const fw = await api(`/api/frameworks/${encodeURIComponent(id)}`);
    S.activeFramework = fw;
    await renderFramework(fw);
    setStatus(T("classic.status.openedFramework", { name: fw.name }));
  } catch (e) { toast(e.message); }
}

async function renderFramework(fw) {
  if (!S.sources.length) await loadSources();
  if (!S.codes.length) await loadCodes();
  const box = $("#fw-detail");
  const rowOpts = S.sources.map((s) => `<option value="${s.item_id}">${esc(s.hierarchical_name || s.name)}</option>`).join("");
  const codeOpts = S.codes.map((c) => `<option value="${c.code_id}">${esc(c.hierarchical_name || c.name)}</option>`).join("");
  box.innerHTML = `
    <div class="card">
      <div class="row" style="justify-content:space-between">
        <strong style="font-size:14px;color:#3A1148">${esc(fw.name)}</strong>
        <span class="mini">${esc(fw.hierarchical_name)}</span>
      </div>
      <div class="row">
        <select id="fw-add-row">${rowOpts}</select><button id="fw-add-row-btn" class="btn"><span aria-hidden="true">＋</span> ${esc(T("classic.framework.addRowSource"))}</button>
        <select id="fw-add-col">${codeOpts}</select><button id="fw-add-col-btn" class="btn"><span aria-hidden="true">＋</span> ${esc(T("classic.framework.addColumnCode"))}</button>
      </div>
      <div style="overflow:auto;border:1px solid var(--qx-border-soft);border-radius:4px">
        <table class="grid">
          <thead><tr><th></th>${fw.columns.map((c) => `<th title="${esc(c.path)}">${esc(c.name)}</th>`).join("")}</tr></thead>
          <tbody>
          ${fw.rows.map((r) => `
            <tr>
              <th title="${esc(r.path)}">${esc(r.name)}</th>
              ${fw.columns.map((c) => {
                const cell = fw.cells[`${r.id}|${c.id}`] || { summary: "", reference_count: 0 };
                return `<td class="fw-cell">
                  <div class="mini">${esc(T("classic.framework.refCount", { count: cell.reference_count }))}</div>
                  <textarea data-row="${r.id}" data-col="${c.id}" data-rev="${cell.revision || 0}">${esc(cell.summary)}</textarea>
                </td>`;
              }).join("")}
            </tr>`).join("") || `<tr><td colspan="${fw.columns.length + 1}" class="muted small" style="padding:14px">${esc(T("classic.framework.emptyGrid"))}</td></tr>`}
          </tbody>
        </table>
      </div>
      <div class="row" style="margin-top:10px"><button id="fw-save-all" class="btn primary">${esc(T("classic.framework.saveCells"))}</button></div>
    </div>`;
  $("#fw-add-row-btn").onclick = async () => {
    try {
      await api(`/api/frameworks/${fw.id}/items`, { method: "POST", body: { kind: "row", item_id: $("#fw-add-row").value } });
      openFramework(fw.id);
    } catch (e) { toast(e.message); }
  };
  $("#fw-add-col-btn").onclick = async () => {
    try {
      await api(`/api/frameworks/${fw.id}/items`, { method: "POST", body: { kind: "column", item_id: $("#fw-add-col").value } });
      openFramework(fw.id);
    } catch (e) { toast(e.message); }
  };
  $("#fw-save-all").onclick = async () => {
    try {
      const expectedPrivacy = (fw.privacy_revision ?? S.privacyRevision ?? 0);
      const cells = $$("#fw-detail textarea").map((ta) => ({
        row_item_id: ta.dataset.row, col_item_id: ta.dataset.col,
        summary: ta.value, expected_revision: parseInt(ta.dataset.rev || "0", 10),
        expected_privacy_revision: expectedPrivacy,
      }));
      for (const c of cells) {
        const view = await api(`/api/frameworks/${fw.id}/cells`, { method: "POST", body: c });
        const cell = (view.cells || {})[`${c.row_item_id}|${c.col_item_id}`];
        if (cell) fw.privacy_revision = view.privacy_revision ?? fw.privacy_revision;
      }
      toast(T("classic.msg.saved"));
      openFramework(fw.id);
    } catch (e) { toast(e.message); }
  };
}

async function createFramework() {
  const name = $("#fw-name").value.trim();
  if (!name) { toast(T("classic.msg.enterName")); return; }
  try {
    await api("/api/frameworks", { method: "POST", body: { name } });
    $("#fw-name").value = "";
    await loadFrameworks();
  } catch (e) { toast(e.message); }
}

// ---- cases ---------------------------------------------------------------

async function loadCases() {
  const data = await api("/api/cases");
  S.casesData = data;
  renderCases();
}

function renderCases() {
  const data = S.casesData;
  const box = $("#case-list");
  box.innerHTML = data.cases.map((c) => `
    <div class="list-row">
      <span class="name">${esc(c.item.name)}</span>
      <span class="meta">${c.values.map((v) => `${esc(v.attribute_name)}=${esc(v.value_text)}`).join(", ")}</span>
    </div>`).join("") || `<div class="empty-state" style="padding:18px"><p>${esc(T("classic.cases.noCases"))}</p></div>`;

  const clsBox = $("#cls-list");
  clsBox.innerHTML = data.classifications.map((cls) => `
    <div class="card" style="margin-bottom:8px;padding:10px 12px">
      <strong>${esc(cls.item.name)}</strong> <span class="mini">${esc(cls.item.subtype || "")}</span>
      <div class="mini" style="margin:2px 0 0">${esc(T("classic.cases.attributesLine", {
        list: cls.attributes.map((a) => `${a.name} (${a.data_type})`).join(", ") || T("overview.auditNone"),
      }))}</div>
      ${cls.attributes.length && data.cases.length ? `
        <div style="margin-top:8px">
          ${data.cases.map((c) => `
            <div class="row" style="margin:4px 0">
              <span style="width:86px;font-weight:600">${esc(c.item.name)}</span>
              ${cls.attributes.map((a) => {
                const v = c.values.find((x) => x.attribute_id === a.id);
                return `<input class="attr-input" data-attr="${a.id}" data-item="${c.item.id}"
                          placeholder="${esc(a.name)}" value="${esc(v ? v.value_text : "")}">`;
              }).join("")}
            </div>`).join("")}
          <button id="case-save-attrs" class="btn primary" style="margin-top:4px">${esc(T("classic.cases.saveAttributes"))}</button>
        </div>` : ""}
    </div>`).join("") || `<div class="empty-state" style="padding:18px"><p>${esc(T("classic.cases.noClassifications"))}</p></div>`;
  const saveBtn = $("#case-save-attrs");
  if (saveBtn) saveBtn.onclick = async () => {
    try {
      for (const inp of $$(".attr-input")) {
        if (inp.value.trim() === "") continue;
        await api("/api/attribute-values", { method: "POST", body: {
          attribute_id: inp.dataset.attr, item_id: inp.dataset.item, value: inp.value.trim(),
        }});
      }
      await loadCases();
      toast(T("classic.msg.saved"));
    } catch (e) { toast(e.message); }
  };
}

// ---- graph ---------------------------------------------------------------

async function drawGraph() {
  try {
    const data = await api("/api/graph?mode=cooccurrence");
    const box = $("#graph-box");
    if (!data.nodes.length) {
      box.innerHTML = `<div class="empty-state"><div class="empty-glyph">◉</div><p>${esc(T("classic.graph.empty"))}</p></div>`;
      $("#graph-table").innerHTML = "";
      return;
    }
    const W = 900, H = 440, cx = W / 2, cy = H / 2, R = 165;
    const pos = new Map();
    data.nodes.forEach((n, i) => {
      const ang = (2 * Math.PI * i) / data.nodes.length - Math.PI / 2;
      pos.set(n.id, { x: cx + R * Math.cos(ang), y: cy + R * Math.sin(ang) });
    });
    const maxRefs = Math.max(1, ...data.nodes.map((n) => n.references));
    const maxW = Math.max(1, ...data.edges.map((e) => e.weight));
    let svg = `<svg class="graph" viewBox="0 0 ${W} ${H}">`;
    for (const e of data.edges) {
      const a = pos.get(e.source), b = pos.get(e.target);
      svg += `<line x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}" stroke-opacity="${(0.18 + 0.55 * e.weight / maxW).toFixed(2)}" stroke-width="${(1 + 2 * e.weight / maxW).toFixed(1)}"/>`;
    }
    for (const n of data.nodes) {
      const p = pos.get(n.id);
      const r = 6 + 16 * Math.sqrt(n.references / maxRefs);
      svg += `<circle cx="${p.x}" cy="${p.y}" r="${r.toFixed(1)}"><title>${esc(T("classic.graph.nodeTitle", { label: n.label || "", refs: n.references ?? 0 }))}</title></circle>`;
      svg += `<text x="${(p.x + r + 3).toFixed(1)}" y="${(p.y + 3).toFixed(1)}">${esc(n.label.slice(0, 22))}</text>`;
    }
    svg += `</svg>`;
    box.innerHTML = svg;
    const sorted = [...data.nodes].sort((a, b) => b.betweenness - a.betweenness);
    $("#graph-table").innerHTML = `<table class="grid" style="margin-top:10px"><thead><tr><th>${esc(T("explore.col.code"))}</th><th>${esc(T("explore.col.references"))}</th><th>${esc(T("explore.col.degree"))}</th><th>${esc(T("explore.col.betweenness"))}</th><th>${esc(T("explore.col.closeness"))}</th></tr></thead><tbody>` +
      sorted.map((n) => `<tr><td>${esc(n.path || n.label)}</td><td class="num">${n.references}</td><td class="num">${n.degree}</td><td class="num">${n.betweenness.toFixed(2)}</td><td class="num">${n.closeness.toFixed(2)}</td></tr>`).join("") +
      `</tbody></table>`;
  } catch (e) { toast(e.message); }
}

// ---- report --------------------------------------------------------------

async function loadReport() {
  try {
    const data = await api("/api/reports/summary");
    const c = data.data.counts;
    const tiles = [
      [T("classic.stats.sources"), "sources"], [T("classic.stats.codes"), "codes"],
      [T("classic.stats.codingReferences"), "coding_references"],
      [T("classic.stats.cases"), "cases"], [T("classic.stats.queries"), "queries"],
      [T("classic.stats.frameworkMatrices"), "framework_matrices"],
    ];
    $("#report-view").innerHTML = `
      <div class="stat-grid">
        ${tiles.map(([label, k]) => `<div class="stat-card"><div class="stat-label">${esc(label)}</div><div class="stat-value">${c[k] ?? 0}</div></div>`).join("")}
      </div>
      <pre class="markdown">${esc(data.markdown)}</pre>`;
  } catch (e) { toast(e.message); }
}

// ---- modal prompts -------------------------------------------------------

function promptNewItem(type, title) {
  showModal(title, `<div class="row"><input id="new-name" placeholder="${T("classic.common.name")}"></div>`, async () => {
    const name = $("#new-name").value.trim();
    if (!name) throw new Error(T("classic.errors.nameRequired"));
    await api("/api/items", { method: "POST", body: { type, name } });
    await refreshTree();
    await refreshProjectChrome();
    if (type === "code") loadCodes();
  }, T("classic.common.create"));
}

function promptImport() {
  showModal(T("classic.import.title"), `
    <div class="row"><input id="imp-name" placeholder="${T("classic.import.sourceName")}"></div>
    <div class="row"><textarea id="imp-text" rows="7" placeholder="${T("classic.import.pastePlaceholder")}"></textarea></div>
    <div class="row"><input id="imp-path" placeholder="${T("classic.import.pathPlaceholder")}"></div>`,
    async () => {
      const path = $("#imp-path").value.trim();
      const name = $("#imp-name").value.trim();
      const text = $("#imp-text").value;
      const expectedPrivacy = S.privacyRevision ?? 0;
      if (path) await api("/api/sources", { method: "POST", body: { path, name: name || undefined, expected_privacy_revision: expectedPrivacy } });
      else if (text) await api("/api/sources", { method: "POST", body: { name: name || T("classic.import.untitledSource"), text, expected_privacy_revision: expectedPrivacy } });
      else throw new Error(T("classic.import.pasteOrPath"));
      await refreshTree(); await loadSources(); await refreshProjectChrome();
      switchView("sources");
    }, T("classic.import.button"));
}

// ---- AI review ----------------------------------------------------------

const AI_STATUS_KEY = {
  suggested: "classic.ai.statusSuggested", confirmed: "classic.ai.statusConfirmed",
  disputed: "classic.ai.statusDisputed", stale: "classic.ai.statusStale",
  rejected: "classic.ai.statusRejected",
};
const AI_STATUS_ORDER = {
  suggested: 0, disputed: 1, confirmed: 2, stale: 3, rejected: 4,
};

function aiStatusLabel(status) {
  const key = AI_STATUS_KEY[status];
  return key ? T(key) : status;
}

function aiContextHtml(s) {
  const text = S.aiSourceText.get(s.source_id) || "";
  const chars = Array.from(text);
  const quote = String(s.quote || "");
  if (!chars.length) return quote ? `<mark>${esc(quote)}</mark>` : "";
  const start = Number(s.start_x ?? 0);
  const len = Number(s.length_x ?? 0);
  let st = Number.isFinite(start) ? Math.max(0, Math.min(chars.length, start)) : 0;
  let ln = Number.isFinite(len) && len > 0 ? len : Array.from(quote).length;
  let actual = chars.slice(st, st + ln).join("");
  if (quote && actual !== quote) {
    const idx = text.indexOf(quote);
    if (idx >= 0) {
      st = Array.from(text.slice(0, idx)).length;
      ln = Array.from(quote).length;
      actual = quote;
    } else {
      // Ungrounded: never highlight unrelated source characters as if they
      // matched the proposed quote; show the source context plus the proposal.
      const from = Math.max(0, st - 90);
      const to = Math.min(chars.length, st + Math.max(ln, 1) + 90);
      const snippet = chars.slice(from, to).join("");
      return `<span class="ai-missing-quote">${esc(T("classic.ai.proposedQuoteMissing", { quote }))}</span>` +
        `${from > 0 ? "…" : ""}${esc(snippet)}${to < chars.length ? "…" : ""}`;
    }
  }
  const from = Math.max(0, st - 90);
  const to = Math.min(chars.length, st + ln + 90);
  const before = chars.slice(from, st).join("");
  const after = chars.slice(st + ln, to).join("");
  return `${from > 0 ? "…" : ""}${esc(before)}<mark>${esc(actual)}</mark>${esc(after)}${to < chars.length ? "…" : ""}`;
}

function renderAIRuns() {
  const box = $("#ai-runs");
  if (!S.aiRuns.length) {
    box.innerHTML = `<div class="mini">${esc(T("classic.ai.noRuns"))}</div>`;
    return;
  }
  const counts = new Map();
  for (const s of S.aiSuggestions) {
    counts.set(s.run_id, (counts.get(s.run_id) || 0) + 1);
  }
  box.innerHTML = S.aiRuns.map((r) => {
    const when = String(r.created_at || "").replace("T", " ").replace("Z", "");
    return `<div class="ai-run${S.aiFilters.run === r.id ? " active" : ""}" data-run="${esc(r.id)}" title="${esc(T("classic.ai.filterByRunTitle"))}">
      <div class="ai-run-top"><span>${esc(r.provider || T("classic.ai.unknown"))} / ${esc(r.model || T("ai.runs.modelFallback"))}</span><span class="ai-run-count">${counts.get(r.id) || 0}</span></div>
      <div class="ai-run-meta">${esc(r.prompt_name || T("classic.ai.promptFallback"))} · ${esc(when)}<br>${esc(T("classic.ai.statusLine", { status: r.status || "completed" }))}</div>
    </div>`;
  }).join("");
  $$(".ai-run", box).forEach((el) => el.addEventListener("click", () => {
    S.aiFilters.run = S.aiFilters.run === el.dataset.run ? "" : el.dataset.run;
    renderAIReview();
  }));
}

function buildAIStatementMarkdown(stmt) {
  const s = (stmt || {}).suggestions || {};
  const providers = (stmt || {}).providers || [];
  const lines = [
    T("classic.ai.statementMdTitle"),
    "",
    T("classic.ai.statementMdGenerated", { date: stmt.generated_at || "" }),
    "",
    T("classic.ai.statementMdTotalRuns", { count: stmt.runs ?? 0 }),
    "",
    T("classic.ai.statementMdProviders"),
  ];
  if (providers.length) {
    for (const p of providers) {
      lines.push(T("classic.ai.statementMdProviderRuns", {
        provider: p.provider || "", model: p.model || "", runs: p.runs ?? 0,
      }));
    }
  } else {
    lines.push(T("classic.ai.statementMdNone"));
  }
  lines.push("", T("classic.ai.statementMdOutcomes"), "",
    T("classic.ai.statementMdSuggested", { count: s.suggested ?? 0 }),
    T("classic.ai.statementMdConfirmedRefs", { count: stmt.active_confirmed_references ?? s.confirmed ?? 0 }),
    T("classic.ai.statementMdConfirmedByHuman", { count: stmt.confirmed_by_human ?? 0 }),
    T("classic.ai.statementMdConfirmedByPolicy", { count: stmt.confirmed_by_autonomy ?? 0 }),
    T("classic.ai.statementMdDisputed", { count: s.disputed ?? 0 }),
    T("classic.ai.statementMdRejected", { count: s.rejected ?? 0 }),
    T("classic.ai.statementMdStale", { count: s.stale ?? 0 }),
    T("classic.ai.statementMdUngrounded", { count: stmt.ungrounded ?? 0 }),
    T("classic.ai.statementMdHumanOnly", {
      value: stmt.human_confirmed_only ? T("classic.ai.statementMdYes") : T("classic.ai.statementMdNo"),
    }),
    "", T("classic.ai.statementMdNarrative"), "");
  const narrative = String(stmt.narrative ?? stmt.draft?.text ?? "").trim();
  lines.push(narrative || T("classic.ai.statementMdNoNarrative"), "");
  return lines.join("\n");
}

async function downloadAIStatement() {
  if (!S.aiStatement) return;
  try {
    let latest = null;
    let latestRev = "";
    for (;;) {
      while (S.aiSaving || S.aiSaveQueued || S.aiSaveBlocked) {
        await new Promise((resolve) => setTimeout(resolve, 25));
      }
      const startSeq = S.aiStatementSeq;
      latest = await api("/api/ai/use-statement");
      if (S.aiStatementSeq !== startSeq || S.aiSaving
          || S.aiSaveQueued || S.aiSaveBlocked) {
        continue;
      }
      latestRev = latest.draft?.revision || "";
      break;
    }
    let stmt = latest;
    if (S.aiDraftDirty && S.aiDraftBaseRevision === latestRev) {
      stmt = { ...latest, narrative: S.aiDraftText,
               draft: { ...(latest.draft || {}), text: S.aiDraftText } };
    } else if (S.aiDraftDirty) {
      S.aiDraftDirty = false;
      S.aiDraftText = latest.narrative ?? latest.draft?.text ?? "";
      toast(T("classic.msg.statementChanged"), 4200);
    }
    S.aiStatement = latest;
    if (!S.aiDraftDirty) {
      S.aiDraftBaseRevision = latestRev;
      S.aiDraftText = latest.narrative ?? latest.draft?.text ?? "";
    }
    renderAIStatement();
    const blob = new Blob([buildAIStatementMarkdown(stmt)], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "ai-use-statement.md";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (e) { toast(e.message, 4200); }
}

async function saveAIDraftNow(overrideText) {
  if (!S.aiStatement || S.aiSaveBlocked) return;
  const taNow = $("#ai-draft-text");
  if (S.aiSaving) {
    S.aiSaveQueued = true;
    S.aiSaveQueuedText = taNow ? taNow.value : "";
    return;
  }
  S.aiSaving = true;
  S.aiSaveQueued = false;
  S.aiStatementSeq++;
  const submitted = overrideText !== undefined
    ? overrideText : (taNow ? taNow.value : "");
  const revision = S.aiDraftBaseRevision || S.aiStatement.draft?.revision || "";
  try {
    const fresh = await api("/api/ai/use-statement", {
      method: "POST", body: { text: submitted, expected_revision: revision } });
    S.aiStatementSeq++;
    const liveTa = $("#ai-draft-text");
    const liveValue = liveTa ? liveTa.value : submitted;
    S.aiStatement = fresh;
    S.aiDraftBaseRevision = fresh.draft?.revision || "";
    if (liveValue !== submitted) {
      // Preserve edits typed while this request was in flight.
      S.aiDraftDirty = true;
      S.aiDraftText = liveValue;
    } else {
      S.aiDraftDirty = false;
      S.aiDraftText = fresh.narrative ?? fresh.draft?.text ?? "";
    }
    renderAIStatement();
    toast(T("classic.msg.statementDraftSaved"));
  } catch (e) {
    if (/revision|stale/i.test(e.message || "")) {
      S.aiSaveBlocked = true;
      S.aiSaveQueued = false;
      S.aiSaveQueuedText = "";
      try {
        const latest = await api("/api/ai/use-statement");
        S.aiStatementSeq++;
        S.aiStatement = latest;
        S.aiDraftBaseRevision = latest.draft?.revision || "";
        S.aiDraftDirty = false;
        S.aiDraftText = latest.narrative ?? latest.draft?.text ?? "";
        renderAIStatement();
      } catch (_) { /* keep current view */ }
      S.aiSaveQueued = false;
      S.aiSaveQueuedText = "";
    }
    toast(e.message, 4200);
  } finally {
    S.aiSaving = false;
    S.aiSaveBlocked = false;
    if (S.aiSaveQueued) {
      const queuedText = S.aiSaveQueuedText;
      S.aiSaveQueued = false;
      S.aiSaveQueuedText = "";
      await saveAIDraftNow(queuedText);
    }
  }
}

function renderAIStatement() {
  const box = $("#ai-statement");
  if (!box) return;
  const stmt = S.aiStatement;
  if (!stmt) {
    box.innerHTML = `<div class="mini">${esc(T("classic.ai.noUsage"))}</div>`;
    return;
  }
  const s = stmt.suggestions || {};
  const rows = [
    [T("classic.ai.statementRuns"), stmt.runs ?? 0],
    [T("classic.ai.statusSuggested"), s.suggested ?? 0],
    [T("classic.ai.statusConfirmed"), s.confirmed ?? 0],
    [T("classic.ai.statementConfirmedByHuman"), stmt.confirmed_by_human ?? 0],
    [T("classic.ai.statementConfirmedByPolicy"), stmt.confirmed_by_autonomy ?? 0],
    [T("classic.ai.statusDisputed"), s.disputed ?? 0],
    [T("classic.ai.statusRejected"), s.rejected ?? 0],
    [T("classic.ai.statusStale"), s.stale ?? 0],
    [T("classic.ai.statementUngrounded"), stmt.ungrounded ?? 0],
  ];
  const providers = (stmt.providers || []).map((p) =>
    `<div class="ai-provider">${esc(T("classic.ai.providerRuns", { provider: p.provider || "", model: p.model || "", runs: p.runs ?? 0 }))}</div>`).join("");
  const persisted = stmt.narrative ?? stmt.draft?.text ?? "";
  const draftValue = S.aiDraftDirty ? S.aiDraftText : persisted;
  box.innerHTML = rows.map(([k, v]) =>
    `<div class="ai-stat-row"><span>${esc(k)}</span><strong>${esc(v)}</strong></div>`).join("") +
    (providers || `<div class="ai-provider">${esc(T("classic.ai.noProviders"))}</div>`) +
    `<div class="ai-note-line">${esc(T("classic.ai.statementNote"))}</div>
     <label class="mini" for="ai-draft-text">${esc(T("classic.ai.statementDraftLabel"))}</label>
     <textarea id="ai-draft-text" class="ai-draft" maxlength="20000" placeholder="${esc(T("classic.aiUsePlaceholder"))}">${esc(draftValue)}</textarea>
     <div class="ai-draft-actions">
       <button class="btn small primary" id="ai-save-draft">${esc(T("ai.action.saveDraft"))}</button>
       <button class="btn small" id="ai-download-statement"><span aria-hidden="true">⤓</span> <span data-i18n="classic.ai.downloadMd">Download .md</span></button>
     </div>`;
  if (window.QualixI18n) window.QualixI18n.apply(box);
  const ta = $("#ai-draft-text");
  if (ta) ta.addEventListener("input", () => {
    S.aiDraftText = ta.value;
    S.aiDraftDirty = ta.value !== persisted;
  });
  const dl = $("#ai-download-statement");
  if (dl) dl.onclick = () => downloadAIStatement();
  const save = $("#ai-save-draft");
  if (save) save.onclick = () => saveAIDraftNow();
}

async function loadAIStatement() {
  try {
    const seq = ++S.aiStatementSeq;
    const latest = await api("/api/ai/use-statement");
    if (seq !== S.aiStatementSeq) return;
    S.aiStatement = latest;
    if (!S.aiDraftDirty) {
      S.aiDraftText = latest.narrative ?? latest.draft?.text ?? "";
      S.aiDraftBaseRevision = latest.draft?.revision || "";
    } else if (!S.aiDraftBaseRevision) {
      S.aiDraftBaseRevision = latest.draft?.revision || "";
    }
    renderAIStatement();
    const card = $("#ai-statement-card");
    if (card) card.scrollIntoView({ behavior: "smooth", block: "nearest" });
    toast(T("classic.msg.statementRefreshed"));
  } catch (e) { toast(e.message); }
}

function aiSuggestionCardHtml(s) {
  const status = s.status || "suggested";
  const grounded = Number(s.grounded) === 1 || s.grounded === true;
  const conf = (s.confidence === null || s.confidence === undefined)
    ? "—" : `${Math.round(Number(s.confidence) * 100)}%`;
  const grounding = s.grounding || {};
  const cov = (grounding.coverage === null || grounding.coverage === undefined)
    ? "—" : `${Math.round(Number(grounding.coverage) * 100)}%`;
  const code = s.code_name || s.code_path || T("ai.suggestion.noCode");
  let decision = "";
  if (s.decided_at) {
    decision = T("classic.ai.decidedBy", {
      name: s.decided_by_name || s.decided_by || T("classic.ai.unknown"),
      time: String(s.decided_at).replace("T", " ").replace("Z", ""),
    });
    if (s.decision_note) decision += ` - ${s.decision_note}`;
  }
  const runMeta = s.provider ? `${s.provider}${s.model ? " / " + s.model : ""}` : "";
  const canNote = status === "suggested" || status === "confirmed" || status === "disputed";
  let controls = "";
  if (status === "suggested" && grounded && s.code_id) {
    controls += `<button class="btn primary confirm" data-ai-action="confirm">✓ <span data-i18n="classic.ai.confirmCoding">Confirm coding</span></button>`;
  } else if (status === "suggested" && !grounded) {
    controls += `<span class="ai-blocked">${esc(T("classic.ai.cannotConfirmQuote"))}</span>`;
  } else if (status === "suggested" && !s.code_id) {
    controls += `<span class="ai-blocked">${esc(T("classic.ai.cannotConfirmCode"))}</span>`;
  }
  if (status === "suggested" || status === "confirmed") {
    controls += `<button class="btn" data-ai-action="dispute">⚑ ${esc(T("ai.action.dispute"))}</button>`;
  }
  if (status === "suggested" || status === "disputed") {
    controls += `<button class="btn danger" data-ai-action="reject">✕ ${esc(T("ai.action.reject"))}</button>`;
  }
  if (status === "confirmed") {
    controls += `<span class="ai-blocked">${esc(T("classic.ai.withdrawHint"))}</span>`;
  }
  if (status === "stale") {
    controls += `<span class="ai-blocked">${esc(T("classic.ai.staleHint"))}</span>`;
  }
  const note = canNote
    ? `<input class="ai-note" placeholder="${esc(T("classic.decisionNotePlaceholder"))}" aria-label="${esc(T("classic.ai.decisionNoteAria"))}">`
    : "";
  const spanEnd = (Number(s.start_x) || 0) + (Number(s.length_x) || 0);
  return `<article class="ai-card status-${esc(status)}" data-id="${esc(s.id)}">
    <div class="ai-card-head">
      <div class="ai-card-title"><span class="ai-status ${esc(status)}">${esc(aiStatusLabel(status))}</span><strong>${esc(code)}</strong><span class="mini">· ${esc(s.source_name || "")}</span></div>
      <div class="ai-card-meta">${esc(T("ai.suggestion.confidence", { value: conf }))}${runMeta ? ` · ${esc(runMeta)}` : ""}</div>
    </div>
    <div class="ai-context">${aiContextHtml(s)}</div>
    ${s.rationale ? `<div class="ai-rationale"><strong>${esc(T("classic.ai.rationaleLabel"))}</strong> ${esc(s.rationale)}</div>` : ""}
    <div class="ai-chips">
      <span class="ai-chip ${grounded ? "ok" : "bad"}">${grounded ? esc(T("ai.suggestion.grounded")) : `! ${esc(T("ai.suggestion.notGrounded"))}`}</span>
      <span class="ai-chip">${esc(T("classic.ai.method", { method: grounding.method || "exact" }))}</span>
      <span class="ai-chip">${esc(T("classic.ai.coverage", { coverage: cov }))}</span>
      <span class="ai-chip">${esc(T("ai.suggestion.span", { start: String(s.start_x ?? 0), end: String(spanEnd) }))}</span>
      ${s.coding_reference_id ? `<span class="ai-chip ok">${esc(T("classic.ai.codingRefCreated"))}</span>` : ""}
    </div>
    ${decision ? `<div class="ai-decision">${esc(decision)}</div>` : ""}
    <div class="ai-actions">${note}${controls}<button class="btn small" data-ai-source="${esc(s.source_id)}">${esc(T("app.search.openSource"))}</button></div>
  </article>`;
}

function renderAISuggestions(list) {
  const box = $("#ai-suggestions");
  if (!list.length) {
    const noneAtAll = !S.aiSuggestions.length;
    box.innerHTML = `<div class="empty-state ai-empty">
      <div class="empty-glyph">✦</div>
      <p>${esc(noneAtAll ? T("classic.ai.emptyNone") : T("classic.ai.emptyFiltered"))}</p>
    </div>`;
    return;
  }
  box.innerHTML = `<div class="ai-suggestion-list">${list.map(aiSuggestionCardHtml).join("")}</div>`;
  if (window.QualixI18n) window.QualixI18n.apply(box);
  $$(".ai-card", box).forEach((card) => {
    const id = card.dataset.id;
    $$("button[data-ai-action]", card).forEach((btn) => btn.addEventListener("click", () => aiDecision(id, btn.dataset.aiAction)));
    const open = $("button[data-ai-source]", card);
    if (open) open.addEventListener("click", () => { switchView("sources"); openSource(open.dataset.aiSource); });
  });
}

function renderAIReview() {
  const all = S.aiSuggestions || [];
  const sourceSel = $("#ai-filter-source");
  const runSel = $("#ai-filter-run");
  const statusSel = $("#ai-filter-status");
  const sources = new Map();
  for (const s of all) sources.set(s.source_id, s.source_name || s.source_id);
  if (S.aiFilters.source && !sources.has(S.aiFilters.source)) S.aiFilters.source = "";
  sourceSel.innerHTML = `<option value="">${esc(T("classic.ai.allSources"))}</option>` +
    Array.from(sources.entries()).sort((a, b) => String(a[1]).localeCompare(String(b[1])))
      .map(([id, name]) => `<option value="${esc(id)}">${esc(name)}</option>`).join("");
  sourceSel.value = S.aiFilters.source;
  if (S.aiFilters.run && !S.aiRuns.some((r) => r.id === S.aiFilters.run)) S.aiFilters.run = "";
  runSel.innerHTML = `<option value="">${esc(T("classic.ai.allRuns"))}</option>` +
    S.aiRuns.map((r) => `<option value="${esc(r.id)}">${esc(r.provider)}/${esc(r.model)} · ${esc(String(r.created_at || "").replace("T", " ").replace("Z", ""))}</option>`).join("");
  runSel.value = S.aiFilters.run;
  statusSel.value = S.aiFilters.status;
  const filtered = all.filter((s) =>
    (!S.aiFilters.source || s.source_id === S.aiFilters.source) &&
    (!S.aiFilters.status || s.status === S.aiFilters.status) &&
    (!S.aiFilters.run || s.run_id === S.aiFilters.run));
  filtered.sort((a, b) => {
    const oa = AI_STATUS_ORDER[a.status] ?? 9;
    const ob = AI_STATUS_ORDER[b.status] ?? 9;
    if (oa !== ob) return oa - ob;
    return String(b.created_at || "").localeCompare(String(a.created_at || ""));
  });
  const awaiting = filtered.filter((s) => s.status === "suggested" || s.status === "disputed").length;
  $("#ai-counts").textContent = T("classic.ai.counts", {
    shown: filtered.length, total: all.length, awaiting,
  });
  renderAIRuns();
  renderAISuggestions(filtered);
}

async function loadAIReview() {
  const statementSeq = ++S.aiStatementSeq;
  const box = $("#ai-suggestions");
  if (box) {
    box.innerHTML = `<div class="empty-state ai-empty"><div class="empty-glyph">✦</div><p>${esc(T("classic.ai.loading"))}</p></div>`;
  }
  try {
    const [runsData, sugData, statement, settingsData, sourcesData, codersData] = await Promise.all([
      api("/api/ai/runs"), api("/api/ai/suggestions"), api("/api/ai/use-statement"),
      api("/api/ai/settings"), api("/api/sources"), api("/api/coders"),
    ]);
    S.aiRuns = runsData.runs || [];
    S.aiSuggestions = sugData.suggestions || [];
    if (statementSeq === S.aiStatementSeq) {
      S.aiStatement = statement;
      if (!S.aiDraftDirty) {
        S.aiDraftText = statement.narrative ?? statement.draft?.text ?? "";
        S.aiDraftBaseRevision = statement.draft?.revision || "";
      }
    }
    S.aiSettings = settingsData || {};
    S.aiSources = (sourcesData || {}).sources || [];
    S.coders = codersData.coders || [];
    S.aiCoder = codersData.ai_coder || null;
    const enabledToggle = $("#ai-enabled-toggle");
    if (enabledToggle) enabledToggle.checked = !!S.aiSettings.enabled;
    const coderToggle = $("#ai-coder-visible");
    if (coderToggle) coderToggle.checked = S.aiCoder ? !!S.aiCoder.visible : true;
    renderAIStatement();
    const sourceSelect = $("#ai-run-source");
    if (sourceSelect) {
      const previous = sourceSelect.value;
      sourceSelect.innerHTML = S.aiSources.map((src) =>
        `<option value="${esc(src.item_id)}">${esc(src.name)}</option>`).join("");
      if (previous && S.aiSources.some((src) => src.item_id === previous)) {
        sourceSelect.value = previous;
      } else if (S.aiFilters.source && S.aiSources.some((src) => src.item_id === S.aiFilters.source)) {
        sourceSelect.value = S.aiFilters.source;
      }
    }
    S.aiSourceText = new Map();
    const runById = new Map(S.aiRuns.map((r) => [r.id, r]));
    for (const s of S.aiSuggestions) {
      const run = runById.get(s.run_id);
      s.provider = run ? run.provider : "";
      s.model = run ? run.model : "";
    }
    const ids = Array.from(new Set(S.aiSuggestions.map((s) => s.source_id)));
    await Promise.all(ids.map(async (id) => {
      try {
        const data = await api(`/api/sources/${encodeURIComponent(id)}`);
        S.aiSourceText.set(id, (data.source || {}).plain_text || "");
      } catch { S.aiSourceText.set(id, ""); }
    }));
    renderAIReview();
  } catch (e) {
    if (box) {
      box.innerHTML = `<div class="empty-state ai-empty"><div class="empty-glyph">!</div><p>${esc(e.message)}</p></div>`;
    }
    toast(e.message);
  }
}

function aiProviderDefaults(kind) {
  if (kind === "ollama") {
    return { base: "http://127.0.0.1:11434/v1", keyEnv: "", placeholder: "llama3.1 / qwen2.5 / …" };
  }
  if (kind === "n1s") {
    return { base: "https://api.n1s.ai/v1", keyEnv: "N1S_API_KEY", placeholder: "N1S_MODEL / DeepSeek / GLM / Kimi / Qwen" };
  }
  return { base: "", keyEnv: "OPENAI_API_KEY", placeholder: T("ai.provider.modelPlaceholder") };
}

function syncAIProviderKindDefaults() {
  const kindEl = $("#ai-run-kind");
  const baseEl = $("#ai-run-base");
  const keyEl = $("#ai-run-keyenv");
  const modelEl = $("#ai-run-model");
  if (!kindEl || !baseEl || !keyEl || !modelEl) return;
  const defaults = aiProviderDefaults(kindEl.value);
  baseEl.placeholder = defaults.base || "https://…/v1";
  modelEl.placeholder = defaults.placeholder;
  keyEl.placeholder = defaults.keyEnv
    ? `${defaults.keyEnv}${T("classic.ai.optionalSuffix")}`
    : T("classic.ai.notNeededLocal");
  // Adopt the preset only when the current value is empty or another preset.
  const knownBases = ["", "http://127.0.0.1:11434/v1", "https://api.n1s.ai/v1"];
  if (knownBases.includes(baseEl.value.trim())) baseEl.value = defaults.base;
  const knownKeys = ["", "OPENAI_API_KEY", "N1S_API_KEY"];
  if (knownKeys.includes(keyEl.value.trim())) keyEl.value = defaults.keyEnv;
}

function newRunRequestId() {
  if (window.crypto && typeof window.crypto.randomUUID === "function") {
    return window.crypto.randomUUID();
  }
  return "run-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2);
}

function invalidateAIProviderPreview() {
  S.aiPreviewSeq += 1;
  if (S.aiPreviewController) {
    try { S.aiPreviewController.abort(); } catch (_) { /* ignore */ }
    S.aiPreviewController = null;
  }
  if (S.aiPreviewTimer) {
    clearTimeout(S.aiPreviewTimer);
    S.aiPreviewTimer = null;
  }
  S.aiPreview = null;
  const go = $("#ai-run-go");
  if (go) go.disabled = true;
  const box = $("#ai-run-preview-box");
  if (box) box.innerHTML = "";
  const status = $("#ai-run-status");
  if (status && !S.aiActiveRunId) status.textContent = "";
}

function aiProviderPayload() {
  const kind = $("#ai-run-kind").value;
  const provider = { kind };
  const base = $("#ai-run-base").value.trim();
  const model = $("#ai-run-model").value.trim();
  const keyEnv = $("#ai-run-keyenv").value.trim();
  if (base) provider.base_url = base;
  if (model) provider.model = model;
  if (keyEnv) provider.api_key_env = keyEnv;
  return {
    source_id: $("#ai-run-source").value,
    provider,
    prompt_name: $("#ai-run-prompt-name").value.trim() || "coding",
    prompt_template: $("#ai-run-prompt").value,
  };
}

function renderAIProviderPreview() {
  const box = $("#ai-run-preview-box");
  if (!box) return;
  if (!S.aiPreview) { box.innerHTML = ""; return; }
  const p = S.aiPreview.preview;
  const scope = p.data_scope || {};
  const req = p.request_preview || {};
  const destination = p.outside_localhost
    ? T("classic.ai.previewNetworkDestination", { url: p.provider.base_url, model: p.provider.model })
    : T("classic.ai.previewLocalDestination", { url: p.provider.base_url, model: p.provider.model });
  const credential = p.credential_source && p.credential_source !== "none"
    ? T("classic.ai.previewCredentialSource", { source: p.credential_source })
    : T("classic.ai.previewNoCredential");
  const charsN = Number(scope.source_chars ?? 0);
  const entriesN = Number(scope.codebook_entries ?? 0);
  const charsText = T(charsN === 1 ? "classic.ai.previewSourceCharsOne" : "classic.ai.previewSourceCharsOther", { count: charsN });
  const entriesText = T(entriesN === 1 ? "classic.ai.previewCodebookEntriesOne" : "classic.ai.previewCodebookEntriesOther", { count: entriesN });
  const templateText = scope.prompt_template_chars
    ? ` ${esc(T("classic.ai.previewTemplateChars", { count: scope.prompt_template_chars }))}` : "";
  const sourceLine = T("classic.ai.previewSourceLine", {
    source: `<strong>${esc(scope.source_name || scope.source_id || "")}</strong>`,
    chars: esc(charsText),
    entries: esc(entriesText),
    prompt: esc(scope.prompt_name || "coding"),
    template: templateText,
    minutes: Math.round(Number(p.expires_in_seconds || 0) / 60),
  });
  const requestView = JSON.stringify({
    url: req.url, model: req.model, temperature: req.temperature,
    max_tokens: req.max_tokens, stream: req.stream, messages: req.messages,
  }, null, 2);
  const fieldsText = (scope.fields_sent || []).join(", ");
  const paramsText = JSON.stringify(scope.local_run_params || {});
  box.innerHTML = `<div class="ai-consent-box ${p.outside_localhost ? "" : "local"}">
    <strong>${esc(p.outside_localhost ? T("ai.provider.previewNetworkTitle") : T("ai.provider.previewLocalTitle"))}</strong>
    <div>${esc(destination)}</div>
    <div>${sourceLine}</div>
    <details><summary>${esc(T("classic.ai.previewFullSource", { chars: String(scope.source_chars ?? 0) }))}</summary><pre class="ai-consent-text">${esc(scope.source_text ?? scope.source_preview ?? "")}</pre></details>
    <details><summary>${esc(T("ai.provider.codebookSummary"))}</summary><pre class="ai-consent-text">${esc(JSON.stringify(scope.codebook || [], null, 2))}\n\n${esc(scope.effective_instructions || "")}</pre></details>
    <details><summary>${esc(T("classic.ai.previewPayloadSummary"))}</summary><pre class="ai-consent-text">${esc(requestView)}</pre></details>
    <div class="mini">${esc(T("classic.ai.previewFieldsSent", { fields: fieldsText, params: paramsText, credential }))}</div>
  </div>`;
}

async function previewAIProviderRun() {
  const payload = aiProviderPayload();
  const status = $("#ai-run-status");
  if (!payload.source_id) { toast(T("classic.msg.chooseSource")); return; }
  if (S.aiPreviewController) {
    try { S.aiPreviewController.abort(); } catch (_) { /* ignore */ }
  }
  const controller = new AbortController();
  S.aiPreviewController = controller;
  const seq = ++S.aiPreviewSeq;
  const signature = JSON.stringify(payload);
  if (status) status.textContent = T("ai.provider.buildingPreview");
  try {
    const preview = await api("/api/ai/providers/preview", {
      method: "POST", body: payload, signal: controller.signal,
    });
    // Discard late responses if the form changed while the preview was in flight.
    if (seq !== S.aiPreviewSeq || JSON.stringify(aiProviderPayload()) !== signature) {
      return;
    }
    const reuse = S.aiRetry && S.aiRetry.signature === signature ? S.aiRetry.requestId : null;
    const requestId = reuse || newRunRequestId();
    const ttlMs = Math.max(0, Number(preview.expires_in_seconds || 0) * 1000);
    S.aiPreview = {
      token: preview.consent_token, payload, preview,
      signature, requestId, expiresAt: Date.now() + ttlMs,
    };
    if (S.aiPreviewTimer) clearTimeout(S.aiPreviewTimer);
    S.aiPreviewTimer = setTimeout(() => {
      if (S.aiPreview && S.aiPreview.requestId === requestId) {
        invalidateAIProviderPreview();
        const st = $("#ai-run-status");
        if (st) st.textContent = T("classic.msg.previewExpired");
      }
    }, ttlMs);
    renderAIProviderPreview();
    const go = $("#ai-run-go");
    if (go) go.disabled = false;
    if (status) status.textContent = T("classic.ai.previewReviewScope");
    toast(T("classic.msg.previewReady"));
  } catch (e) {
    if (e && e.name === "AbortError") return;
    if (seq !== S.aiPreviewSeq) return;
    invalidateAIProviderPreview();
    if (status) status.textContent = e.message;
    toast(e.message, 4200);
  }
}

function setAIProviderRunning(active) {
  const go = $("#ai-run-go");
  const preview = $("#ai-run-preview");
  const cancel = $("#ai-run-cancel");
  if (go && active) go.disabled = true;
  if (preview) preview.disabled = active;
  if (cancel) cancel.hidden = !active;
  if (!active) {
    S.aiActiveRunId = null;
    if (preview) preview.disabled = false;
  }
}

async function runAIProvider() {
  if (!S.aiPreview) { toast(T("classic.msg.previewConsentFirst")); return; }
  if (Date.now() > S.aiPreview.expiresAt) {
    invalidateAIProviderPreview();
    toast(T("classic.msg.previewExpired"), 4200);
    return;
  }
  const currentSignature = JSON.stringify(aiProviderPayload());
  if (currentSignature !== S.aiPreview.signature) {
    invalidateAIProviderPreview();
    toast(T("classic.msg.previewChanged"), 4200);
    return;
  }
  const previewSnapshot = S.aiPreview;
  const status = $("#ai-run-status");
  S.aiActiveRunId = previewSnapshot.requestId;
  setAIProviderRunning(true);
  if (status) status.textContent = T("classic.ai.sendingToProvider");
  let res;
  try {
    res = await api("/api/ai/providers/run", {
      method: "POST",
      body: {
        ...previewSnapshot.payload,
        consent_token: previewSnapshot.token,
        request_id: previewSnapshot.requestId,
        idempotency_key: previewSnapshot.requestId,
      },
    });
  } catch (e) {
    // Keep a stable idempotency key so a re-previewed retry of the same
    // logical request cannot create a duplicate paid run.
    S.aiRetry = { signature: previewSnapshot.signature, requestId: previewSnapshot.requestId };
    invalidateAIProviderPreview();
    setAIProviderRunning(false);
    if (status) status.textContent = e.message;
    toast(e.message, 4200);
    return;
  }
  S.aiRetry = null;
  invalidateAIProviderPreview();
  setAIProviderRunning(false);
  const count = (res.suggestions || []).length;
  const savedMessage = T(count === 1 ? "classic.ai.runSavedOne" : "classic.ai.runSavedOther", { count });
  if (status) status.textContent = savedMessage;
  toast(T("classic.msg.providerSuggestions", { count }));
  try {
    await refreshProjectChrome();
    await refreshTree();
    await loadAIReview();
  } catch (refreshErr) {
    toast(T("classic.msg.runSavedRefreshFailed", { error: refreshErr.message }), 4200);
  }
}

async function cancelAIProviderRun() {
  const requestId = S.aiActiveRunId;
  if (!requestId) return;
  try {
    await api("/api/ai/providers/cancel", {
      method: "POST", body: { request_id: requestId },
    });
    const status = $("#ai-run-status");
    if (status) status.textContent = T("ai.provider.cancelling");
    toast(T("classic.msg.cancelled"));
  } catch (e) {
    toast(e.message, 4200);
  }
}

async function aiDecision(id, kind) {
  const card = $$(".ai-card").find((el) => el.dataset.id === id);
  const note = card ? (($(".ai-note", card) || {}).value || "").trim() : "";
  setStatus(T(kind === "confirm" ? "classic.ai.confirming" : "classic.ai.updating"));
  try {
    await api(`/api/ai/suggestions/${encodeURIComponent(id)}/${kind}`, {
      method: "POST", body: { note },
    });
    toast(T(kind === "confirm" ? "classic.ai.confirmedCreated"
      : kind === "reject" ? "classic.ai.rejected" : "classic.ai.disputed"));
  } catch (e) {
    toast(e.message, 4200);
  } finally {
    try {
      await refreshProjectChrome();
      await refreshTree();
      await loadAIReview();
    } catch (e) { toast(e.message); }
    setStatus(T("classic.common.ready"));
  }
}

// ---- refresh / init ------------------------------------------------------

async function refreshAll() {
  await refreshProjectChrome();
  await refreshTree();
  if (S.view === "sources") await loadSources();
  if (S.view === "codes") await loadCodes();
  if (S.view === "queries") { await loadCodes(); renderPickers(); await loadSavedSearches(); }
  if (S.view === "framework") await loadFrameworks();
  if (S.view === "cases") await loadCases();
  if (S.view === "graph") await drawGraph();
  if (S.view === "ai") await loadAIReview();
  if (S.view === "report") await loadReport();
}

async function init() {
  await refreshProjectChrome();
  await refreshTree();
  await loadSources();

  // ribbon
  $$(".ribbon-tab").forEach((b) => b.addEventListener("click", () => renderRibbon(b.dataset.ribbon)));
  renderRibbon("home");

  // view tabs
  $$(".view-tab").forEach((b) => b.addEventListener("click", () => switchView(b.dataset.view)));

  // titlebar / nav
  $("#brand-home").addEventListener("click", () => switchView("welcome"));
  $("#nav-collapse").addEventListener("click", () => $("#workspace").classList.toggle("nav-collapsed"));
  $("#tree-filter").addEventListener("input", (e) => applyFilter(e.target.value));
  $("#tree-filter").addEventListener("keydown", (e) => { if (e.key === "Escape") { e.target.value = ""; applyFilter(""); } });

  // welcome actions
  $$("#view-welcome [data-action]").forEach((b) => b.addEventListener("click", () => {
    const a = b.dataset.action;
    if (a === "new-text" || a === "import") promptImport();
    else if (a === "new-code") promptNewItem("code", T("codebook.dialog.newCode"));
    else if (a === "new-case") promptNewItem("case", T("cases.action.newCase"));
    else if (a === "goto-queries") switchView("queries");
    else if (a === "goto-framework") switchView("framework");
    else if (a === "goto-report") switchView("report");
  }));

  // view-specific buttons
  $("#src-import-btn").onclick = promptImport;
  $("#src-new-text-btn").onclick = promptImport;
  $("#code-new-btn").onclick = () => promptNewItem("code", T("codebook.dialog.newCode"));

  $("#ts-run").onclick = runTextSearch;
  $("#ts-q").addEventListener("keydown", (e) => { if (e.key === "Enter") runTextSearch(); });
  $("#ts-save").onclick = saveTextSearch;
  $("#ts-saved-run").onclick = runSavedTextSearch;
  $("#ts-saved-del").onclick = deleteSavedTextSearch;
  $("#ts-q").addEventListener("input", () => { activeSavedCriteria = null; });
  $("#ts-mode").addEventListener("change", () => { activeSavedCriteria = null; });
  $("#wf-run").onclick = runWordFreq;
  $("#cq-run").onclick = runCodingQuery;
  $("#mx-run").onclick = runMatrix;
  $("#fw-create").onclick = createFramework;
  $("#case-create").onclick = async () => {
    const name = $("#case-name").value.trim();
    if (!name) return;
    try { await api("/api/cases", { method: "POST", body: { name } }); $("#case-name").value = ""; loadCases(); refreshTree(); refreshProjectChrome(); }
    catch (e) { toast(e.message); }
  };
  $("#cls-create").onclick = async () => {
    const name = $("#cls-name").value.trim();
    if (!name) return;
    const attrs = $("#cls-attrs").value.split(",").map((s) => s.trim()).filter(Boolean)
      .map((n) => ({ name: n, data_type: "text" }));
    try {
      await api("/api/classifications", { method: "POST", body: { name, attributes: attrs } });
      $("#cls-name").value = ""; $("#cls-attrs").value = "";
      loadCases(); refreshTree(); refreshProjectChrome();
    } catch (e) { toast(e.message); }
  };
  $("#graph-run").onclick = drawGraph;
  $("#report-run").onclick = loadReport;
  $("#report-save").onclick = saveReport;
  $("#report-export-btn").onclick = exportReport;
  $("#ai-refresh-btn").onclick = loadAIReview;
  $("#ai-statement-btn").onclick = loadAIStatement;
  const coderVisible = $("#ai-coder-visible");
  if (coderVisible) coderVisible.addEventListener("change", async (e) => {
    try {
      S.aiCoder = await api("/api/ai/coder", { method: "PATCH", body: { visible: e.target.checked } });
      toast(T(e.target.checked ? "classic.ai.coderShown" : "classic.ai.coderHidden"));
      if (S.activeCode) openCode(S.activeCode.id);
      if (S.activeSource) openSource(S.activeSource.item_id);
    } catch (err) { e.target.checked = !e.target.checked; toast(err.message); }
  });
  const compareBtn = $("#ai-compare-btn");
  if (compareBtn) compareBtn.onclick = openHumanAICompare;
  $("#ai-filter-source").addEventListener("change", (e) => {
    S.aiFilters.source = e.target.value; renderAIReview();
  });
  $("#ai-filter-status").addEventListener("change", (e) => {
    S.aiFilters.status = e.target.value; renderAIReview();
  });
  $("#ai-filter-run").addEventListener("change", (e) => {
    S.aiFilters.run = e.target.value; renderAIReview();
  });
  $("#ai-provider-toggle").onclick = () => {
    const form = $("#ai-provider-form");
    const collapsed = form.classList.toggle("collapsed");
    const toggle = $("#ai-provider-toggle");
    toggle.textContent = T(collapsed ? "classic.ai.providerRunCollapsed" : "classic.ai.providerRunExpanded");
    toggle.setAttribute("aria-expanded", String(!collapsed));
    if (!collapsed) {
      syncAIProviderKindDefaults();
      const src = $("#ai-run-source");
      if (src && !src.value && S.aiSources.length) src.value = S.aiSources[0].item_id;
      invalidateAIProviderPreview();
    }
  };
  $("#ai-run-kind").addEventListener("change", () => {
    syncAIProviderKindDefaults();
    invalidateAIProviderPreview();
  });
  $$("#ai-provider-form input, #ai-provider-form select").forEach((el) => {
    el.addEventListener("input", () => { S.aiRetry = null; invalidateAIProviderPreview(); });
    el.addEventListener("change", () => { S.aiRetry = null; invalidateAIProviderPreview(); });
  });
  $("#ai-run-preview").onclick = previewAIProviderRun;
  $("#ai-run-go").onclick = runAIProvider;
  $("#ai-run-cancel").onclick = cancelAIProviderRun;
  $("#ai-enabled-toggle").addEventListener("change", async (e) => {
    invalidateAIProviderPreview();
    try {
      S.aiSettings = await api("/api/ai/settings", {
        method: "POST", body: { enabled: e.target.checked },
      });
      toast(T(S.aiSettings.enabled ? "classic.ai.projectEnabled" : "classic.ai.projectDisabled"));
    } catch (err) {
      e.target.checked = !e.target.checked;
      toast(err.message);
    }
  });

  setStatus(T("classic.common.ready"));
}

function refreshLocaleUI() {
  const left = $("#status-left");
  if (left && ["Ready", "就绪", "classic.common.ready"].includes(left.textContent)) {
    left.textContent = T("classic.common.ready");
  }
  if (S.project) renderProjectTitle();
  if (typeof renderRibbon === "function" && S.ribbonTab) renderRibbon(S.ribbonTab);
  if (typeof updateSummaryChrome === "function" && S.summary) updateSummaryChrome();
  renderTree();
  const ctx = $("#view-context");
  if (ctx) {
    ctx.textContent = S.view === "welcome" ? "" : T("classic.views.detailContext", {
      name: $(`.view-tab[data-view="${S.view}"]`)?.textContent || S.view,
    });
  }
  if (S.view === "sources") { renderSourceList(); renderSourceViewer(); }
  if (S.view === "codes") { renderCodeList(); renderCodeDetail(); }
  if (S.view === "queries") { renderPickers(); loadSavedSearches(); }
  if (S.view === "framework") {
    loadFrameworks().catch(() => {});
    if (S.activeFramework) renderFramework(S.activeFramework).catch(() => {});
  }
  if (S.view === "cases" && S.casesData) renderCases();
  if (S.view === "graph") drawGraph();
  if (S.view === "ai") {
    renderAIReview();
    renderAIStatement();
    renderAIProviderPreview();
    syncAIProviderKindDefaults();
    const toggle = $("#ai-provider-toggle");
    const form = $("#ai-provider-form");
    if (toggle && form) {
      toggle.textContent = T(form.classList.contains("collapsed")
        ? "classic.ai.providerRunCollapsed" : "classic.ai.providerRunExpanded");
    }
  }
  if (S.view === "report") loadReport();
}

window.addEventListener("qualix:locale", () => {
  refreshLocaleUI();
});

window.addEventListener("DOMContentLoaded", init);
