"""Read-only static share packages (single-file HTML or zip bundle).

A share package is a self-contained offline snapshot: no network calls, no
external assets, no project settings/audit/AI state, and the same
none/masked/consented redaction pipeline as export bundles.  The viewer
renders every project string with DOM textContent (never innerHTML).
"""

from __future__ import annotations

import copy
import hashlib
import html
import io
import json
import re
import zipfile
from dataclasses import dataclass
from typing import Any

from ..db import Project
from . import exports as exports_svc

SHARE_FORMATS = ("html", "zip")
SHARE_MEDIA_TYPES = {"html": "text/html; charset=utf-8", "zip": "application/zip"}
SHARE_EXTENSIONS = {"html": ".html", "zip": ".zip"}
REDACTIONS = ("none", "masked", "consented")
UNSET = object()
_VIEWER_BLOCKS = ["summary", "codebook", "extracts", "code_by_document",
                  "memos", "cases", "ai_statement"]
_FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)


@dataclass(frozen=True)
class ShareResult:
    data: bytes
    filename: str
    media_type: str
    format: str
    warnings: list[str] = None  # type: ignore[assignment]
    pii_preflight: dict[str, Any] = None  # type: ignore[assignment]


def _safe_filename(title: str, ext: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", (title or "qualix-share").strip())
    slug = slug.strip(".-")[:80] or "qualix-share"
    if not slug.lower().endswith(ext):
        slug += ext
    return slug


def _json_script(obj: Any) -> str:
    """Embed JSON inside <script type=application/json> safely."""
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"),
                     allow_nan=False)
    return (raw.replace("&", "\\u0026").replace("<", "\\u003c")
            .replace(">", "\\u003e").replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029"))


def _share_data(project: Project, cfg: dict[str, Any]) -> dict[str, Any]:
    data = exports_svc.build_export_data(
        project, config=cfg, report_id=None, format="json")
    effective = set(data.get("effective_blocks") or [])
    needs_sources = ("extracts" in effective or "code_by_document" in effective)
    sources = (data.get("sources") or []) if needs_sources else []
    extracts = (data.get("extracts") or []) if "extracts" in effective else []
    if extracts:
        ref_sources = {
            r["id"]: r["source_id"] for r in project.query(
                "SELECT id, source_id FROM coding_references")}
        for extract in extracts:
            if isinstance(extract, dict) and "source_id" not in extract:
                sid = ref_sources.get(extract.get("reference_id"))
                if sid:
                    extract["source_id"] = sid
    memos = (data.get("memos") or []) if "memos" in effective else []
    cases = (data.get("cases") or []) if "cases" in effective else []
    codebook = (data.get("codebook") or []) if "codebook" in effective else []
    cbd = (data.get("code_by_document") or {}) if "code_by_document" in effective \
        else {"columns": [], "rows": []}
    viewer = {
        "format": "qualix-share-viewer",
        "version": 1,
        "title": data.get("title") or "Untitled project",
        "redaction": cfg.get("redaction", "none"),
        "pii_preflight": data.get("pii_preflight") or {},
        "warnings": data.get("warnings") or [],
        "generated_from_modified_at": data.get("generated_from_modified_at") or "",
        "project": data.get("project") or {},
        "counts": data.get("counts") or {},
        "sources": sources,
        "codebook": codebook,
        "extracts": extracts,
        "code_by_document": cbd,
        "memos": memos,
        "cases": cases,
        "ai_statement": data.get("ai_statement") if "ai_statement" in effective else None,
    }
    return viewer


def _viewer_html(viewer: dict[str, Any]) -> str:
    title = html.escape(str(viewer.get("title") or "Qualix share"), quote=True)
    payload = _json_script(viewer)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<title>{title} · Qualix share</title>
<style>
:root {{
  --bg:#f5f7fb; --card:#ffffff; --ink:#172033; --muted:#5b667a;
  --line:#dde3ee; --accent:#1f6feb; --accent-soft:#e8f0ff; --chip:#eef2f8;
  --shadow:0 10px 30px rgba(20,35,70,.08); color-scheme: light dark;
}}
@media (prefers-color-scheme: dark) {{
  :root {{ --bg:#11151d; --card:#181e29; --ink:#e8edf5; --muted:#9aa7bc;
    --line:#2b3546; --accent:#6ea8ff; --accent-soft:#1c2c48; --chip:#222b3a;
    --shadow:0 10px 30px rgba(0,0,0,.35); }}
}}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--ink);
  font:15px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,"Noto Sans",sans-serif; }}
header.hero {{ padding:28px 20px 18px; max-width:1180px; margin:0 auto; }}
.eyebrow {{ font-size:12px; letter-spacing:.08em; text-transform:uppercase;
  color:var(--accent); font-weight:700; }}
h1 {{ margin:6px 0 6px; font-size:clamp(24px,4vw,36px); line-height:1.15; }}
.sub {{ color:var(--muted); margin:0; max-width:75ch; }}
.badges {{ display:flex; flex-wrap:wrap; gap:8px; margin-top:12px; }}
.badge {{ background:var(--chip); border:1px solid var(--line); border-radius:999px;
  padding:4px 10px; font-size:12px; color:var(--muted); }}
main {{ max-width:1180px; margin:0 auto; padding:0 20px 48px; }}
.tabbar {{ display:flex; gap:6px; flex-wrap:wrap; margin:10px 0 18px;
  border-bottom:1px solid var(--line); padding-bottom:10px; }}
.tab {{ border:1px solid transparent; background:transparent; color:var(--muted);
  padding:8px 12px; border-radius:9px; cursor:pointer; font:inherit; font-weight:600; }}
.tab:hover {{ background:var(--chip); color:var(--ink); }}
.tab[aria-selected="true"] {{ background:var(--accent-soft); color:var(--accent);
  border-color:color-mix(in srgb,var(--accent) 25%,transparent); }}
.card {{ background:var(--card); border:1px solid var(--line); border-radius:14px;
  box-shadow:var(--shadow); padding:18px; margin-bottom:14px; }}
.grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(145px,1fr)); gap:12px; }}
.stat {{ padding:14px; border:1px solid var(--line); border-radius:12px; background:var(--card); }}
.stat b {{ display:block; font-size:24px; }}
.stat span {{ color:var(--muted); font-size:12px; }}
h2 {{ font-size:18px; margin:0 0 10px; }}
h3 {{ font-size:15px; margin:0 0 6px; }}
.muted {{ color:var(--muted); }}
.small {{ font-size:12px; }}
.toolbar {{ display:flex; gap:10px; flex-wrap:wrap; margin-bottom:12px; }}
input[type=search], select {{ background:var(--card); color:var(--ink);
  border:1px solid var(--line); border-radius:9px; padding:8px 10px; font:inherit; }}
input[type=search] {{ min-width:220px; flex:1; max-width:420px; }}
.extract {{ border-left:3px solid var(--accent); padding:10px 14px; margin:10px 0;
  background:color-mix(in srgb,var(--accent-soft) 45%,var(--card)); border-radius:0 10px 10px 0; }}
.quote {{ white-space:pre-wrap; }}
.meta {{ display:flex; gap:8px; flex-wrap:wrap; color:var(--muted); font-size:12px; margin-top:6px; }}
table {{ width:100%; border-collapse:collapse; font-size:14px; }}
th, td {{ text-align:left; padding:8px 10px; border-bottom:1px solid var(--line);
  vertical-align:top; }}
th {{ color:var(--muted); font-size:12px; text-transform:uppercase; letter-spacing:.04em; }}
.table-wrap {{ overflow-x:auto; }}
.memo-text {{ white-space:pre-wrap; }}
.empty {{ color:var(--muted); padding:22px; text-align:center; }}
footer {{ color:var(--muted); font-size:12px; text-align:center; padding:20px; }}
@media (max-width:600px) {{ header.hero, main {{ padding-left:14px; padding-right:14px; }}
  .card {{ padding:14px; }} }}
</style>
</head>
<body>
<header class="hero">
  <div class="eyebrow">Qualix · read-only share</div>
  <h1 id="share-title"></h1>
  <p class="sub" id="share-desc"></p>
  <div class="badges" id="share-badges"></div>
</header>
<main>
  <nav class="tabbar" id="tabs" role="tablist" aria-label="Share sections"></nav>
  <div id="view" class="view" role="tabpanel"></div>
</main>
<footer>Offline static snapshot · no scripts, network requests or project mutation</footer>
<script id="qualix-share-data" type="application/json">{payload}</script>
<script>
(function () {{
  "use strict";
  var D = JSON.parse(document.getElementById("qualix-share-data").textContent || "{{}}");
  function el(tag, cls, text) {{
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  }}
  function add(parent) {{
    for (var i = 1; i < arguments.length; i++) {{
      var c = arguments[i];
      if (c === null || c === undefined) continue;
      parent.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    }}
    return parent;
  }}
  function arr(v) {{ return Array.isArray(v) ? v : []; }}
  function setText(id, v) {{ document.getElementById(id).textContent = v || ""; }}
  setText("share-title", D.title);
  setText("share-desc", (D.project && D.project.description) || "");
  var badges = document.getElementById("share-badges");
  add(badges, el("span", "badge", "Redaction: " + (D.redaction || "none")));
  add(badges, el("span", "badge", "Sources: " + (arr(D.sources).length)));
  add(badges, el("span", "badge", "Extracts: " + (arr(D.extracts).length)));
  if (D.generated_from_modified_at)
    add(badges, el("span", "badge", "Project modified: " + D.generated_from_modified_at));

  var views = [
    ["overview", "Overview"],
    ["sources", "Sources"],
    ["codebook", "Codebook"],
    ["extracts", "Extracts"],
    ["memos", "Memos"],
    ["cases", "Cases"]
  ];
  var current = "overview";
  var extractState = {{ q: "", code: "", source: "" }};
  var tabs = document.getElementById("tabs");
  var view = document.getElementById("view");

  function renderTabs() {{
    tabs.textContent = "";
    views.forEach(function (pair) {{
      var b = el("button", "tab", pair[1]);
      b.type = "button";
      b.setAttribute("role", "tab");
      b.setAttribute("aria-selected", pair[0] === current ? "true" : "false");
      b.addEventListener("click", function () {{ current = pair[0]; renderTabs(); render(); }});
      tabs.appendChild(b);
    }});
  }}

  function overview() {{
    var counts = D.counts || {{}};
    var grid = el("div", "grid");
    [["sources", "Sources"], ["sources_coded", "Sources coded"], ["codes", "Codes"],
     ["coding_references", "Coding references"], ["memos", "Memos"],
     ["cases", "Cases"], ["relationships", "Relationships"]].forEach(function (pair) {{
      var stat = el("div", "stat");
      add(stat, el("b", "", counts[pair[0]] !== undefined ? counts[pair[0]] : 0),
          el("span", "", pair[1]));
      grid.appendChild(stat);
    }});
    view.appendChild(grid);
    var desc = D.project && D.project.description;
    if (desc) {{
      var card = el("section", "card");
      add(card, el("h2", "", "About this share"), el("p", "memo-text", desc));
      view.appendChild(card);
    }}
    var stmt = D.ai_statement;
    var stmtText = stmt && typeof stmt === "object" ? (stmt.text || stmt.narrative || "") : (typeof stmt === "string" ? stmt : "");
    var stmtRows = [];
    if (stmt && typeof stmt === "object") {{
      function pushMetric(label, value) {{
        if (value === undefined || value === null || value === "") return;
        if (Array.isArray(value) && !value.length) return;
        if (typeof value === "object") value = JSON.stringify(value);
        stmtRows.push([label, value]);
      }}
      pushMetric("Runs", stmt.runs);
      pushMetric("Confirmed by humans", stmt.confirmed_by_human);
      pushMetric("Confirmed by autonomy", stmt.confirmed_by_autonomy);
      pushMetric("Active confirmed references", stmt.active_confirmed_references);
      pushMetric("Human-confirmed only", stmt.human_confirmed_only);
      pushMetric("Ungrounded", stmt.ungrounded);
      if (stmt.suggestions && typeof stmt.suggestions === "object") {{
        Object.keys(stmt.suggestions).forEach(function (k) {{
          pushMetric("Suggestions · " + k, stmt.suggestions[k]);
        }});
      }}
      if (Array.isArray(stmt.providers)) {{
        stmt.providers.forEach(function (p) {{
          var label = (p && p.provider ? p.provider : "provider") + (p && p.model ? " · " + p.model : "");
          pushMetric("Provider", label + (p && p.runs !== undefined ? " (" + p.runs + " runs)" : ""));
        }});
      }}
    }}
    if (stmtText || stmtRows.length) {{
      var sc = el("section", "card");
      add(sc, el("h2", "", "AI use statement"));
      if (stmtText) add(sc, el("p", "memo-text", stmtText));
      if (stmtRows.length) {{
        var wrap = el("div", "table-wrap"); var table = el("table");
        stmtRows.forEach(function (row) {{
          var tr = el("tr"); tr.appendChild(el("th", "", row[0]));
          tr.appendChild(el("td", "", row[1])); table.appendChild(tr);
        }});
        add(wrap, table); sc.appendChild(wrap);
      }}
      view.appendChild(sc);
    }}
  }}

  function sourcesView() {{
    var list = arr(D.sources);
    if (!list.length) {{ view.appendChild(el("div", "card empty", "No sources in this share.")); return; }}
    list.forEach(function (s) {{
      var card = el("section", "card");
      add(card, el("h3", "", s.name || "Untitled source"),
          el("div", "meta", el("span", "", s.path || ""), el("span", "", s.format || "")));
      var ex = arr(D.extracts).filter(function (e) {{
        if (e.source_id && s.id) return e.source_id === s.id;
        if (s.path) return e.source_path === s.path;
        return e.source_name === s.name;
      }});
      if (ex.length) add(card, el("p", "muted small", ex.length + " coded extract(s)"));
      view.appendChild(card);
    }});
  }}

  function codebookView() {{
    var list = arr(D.codebook);
    if (!list.length) {{ view.appendChild(el("div", "card empty", "No codebook in this share.")); return; }}
    var card = el("section", "card");
    var wrap = el("div", "table-wrap");
    var table = el("table");
    var head = el("tr");
    ["Code", "Path", "References", "Coded chars"].forEach(function (h) {{ head.appendChild(el("th", "", h)); }});
    table.appendChild(head);
    list.forEach(function (c) {{
      var tr = el("tr");
      [c.name || "", c.path || "", c.references !== undefined ? c.references : "",
       c.coded_chars !== undefined ? c.coded_chars : ""].forEach(function (v) {{ tr.appendChild(el("td", "", v)); }});
      table.appendChild(tr);
    }});
    add(wrap, table); card.appendChild(wrap); view.appendChild(card);
  }}

  function extractsView() {{
    var sourceById = {{}};
    arr(D.sources).forEach(function (s) {{ if (s && s.id) sourceById[s.id] = s; }});
    function sourceKey(e) {{
      if (e.source_id) return "id:" + e.source_id;
      if (e.source_path) return "path:" + e.source_path;
      return "name:" + (e.source_name || "");
    }}
    function sourceLabel(e) {{
      if (e.source_id && sourceById[e.source_id]) {{
        var s = sourceById[e.source_id];
        return s.path || s.name || e.source_name || "—";
      }}
      return e.source_path || e.source_name || "—";
    }}
    function codeKey(e) {{
      if (e.code_id) return "id:" + e.code_id;
      return "name:" + (e.code_name || "");
    }}
    function codeLabel(e) {{ return e.code_path || e.code_name || "—"; }}
    function uniqueOptions(items) {{
      var seen = {{}}; var counts = {{}};
      items.forEach(function (item) {{
        if (seen[item.key]) return;
        seen[item.key] = true;
        var label = item.label;
        if (!counts[label]) counts[label] = 0;
        counts[label] += 1;
        if (counts[label] > 1) item.label = label + " (" + counts[label] + ")";
      }});
      return items.sort(function (a, b) {{ return a.label.localeCompare(b.label); }});
    }}
    var codeOptions = [], sourceOptions = [];
    arr(D.extracts).forEach(function (e) {{
      var ck = codeKey(e), sk = sourceKey(e);
      if ((e.code_name || e.code_id) && !codeOptions.some(function (o) {{ return o.key === ck; }}))
        codeOptions.push({{ key: ck, label: codeLabel(e) }});
      if (!sourceOptions.some(function (o) {{ return o.key === sk; }}))
        sourceOptions.push({{ key: sk, label: sourceLabel(e) }});
    }});
    uniqueOptions(codeOptions); uniqueOptions(sourceOptions);

    var bar = el("div", "toolbar");
    var q = document.createElement("input");
    q.type = "search"; q.placeholder = "Search quotes, codes, sources…"; q.value = extractState.q;
    q.setAttribute("aria-label", "Search extracts");
    var cs = document.createElement("select"); cs.setAttribute("aria-label", "Filter by code");
    add(cs, el("option", "", "All codes")); cs.firstChild.value = "";
    codeOptions.forEach(function (opt) {{
      var o = el("option", "", opt.label); o.value = opt.key; cs.appendChild(o);
    }});
    cs.value = extractState.code;
    var ss = document.createElement("select"); ss.setAttribute("aria-label", "Filter by source");
    add(ss, el("option", "", "All sources")); ss.firstChild.value = "";
    sourceOptions.forEach(function (opt) {{
      var o = el("option", "", opt.label); o.value = opt.key; ss.appendChild(o);
    }});
    ss.value = extractState.source;
    add(bar, q, cs, ss); view.appendChild(bar);
    var listWrap = el("div", "extract-list");
    view.appendChild(listWrap);

    function drawList() {{
      listWrap.textContent = "";
      var needle = extractState.q.trim().toLowerCase();
      var list = arr(D.extracts).filter(function (e) {{
        if (extractState.code && codeKey(e) !== extractState.code) return false;
        if (extractState.source && sourceKey(e) !== extractState.source) return false;
        if (!needle) return true;
        return ((e.quote || "") + " " + (e.code_name || "") + " " + (e.source_name || "") + " " + (e.source_path || "")).toLowerCase().indexOf(needle) >= 0;
      }});
      if (!list.length) {{ listWrap.appendChild(el("div", "card empty", "No extracts match.")); return; }}
      list.forEach(function (e) {{
        var card = el("article", "extract");
        add(card, el("div", "quote", e.quote || ""));
        var meta = el("div", "meta");
        add(meta, el("span", "", "Code: " + (e.code_name || "—")),
            el("span", "", "Source: " + (e.source_path || e.source_name || "—")));
        if (e.coder) add(meta, el("span", "", "Coder: " + e.coder));
        if (e.ai_assisted) add(meta, el("span", "", "AI-assisted"));
        card.appendChild(meta); listWrap.appendChild(card);
      }});
    }}
    q.addEventListener("input", function () {{ extractState.q = q.value; drawList(); }});
    cs.addEventListener("change", function () {{ extractState.code = cs.value; drawList(); }});
    ss.addEventListener("change", function () {{ extractState.source = ss.value; drawList(); }});
    drawList();
  }}

  function memosView() {{
    var list = arr(D.memos);
    if (!list.length) {{ view.appendChild(el("div", "card empty", "No memos in this share.")); return; }}
    list.forEach(function (m) {{
      var card = el("section", "card");
      add(card, el("h3", "", m.name || "Untitled memo"),
          el("div", "meta", m.path || "", m.modified_at ? " · " + m.modified_at : ""),
          el("p", "memo-text", m.text || ""));
      view.appendChild(card);
    }});
  }}

  function casesView() {{
    var list = arr(D.cases);
    if (!list.length) {{ view.appendChild(el("div", "card empty", "No cases in this share.")); return; }}
    var card = el("section", "card"); var wrap = el("div", "table-wrap"); var table = el("table");
    var head = el("tr");
    ["Case", "Attribute", "Value", "Classification"].forEach(function (h) {{ head.appendChild(el("th", "", h)); }});
    table.appendChild(head);
    list.forEach(function (c) {{
      var tr = el("tr");
      [c.case_name || "", c.attribute || "", c.value !== undefined && c.value !== null ? c.value : "",
       c.classification || ""].forEach(function (v) {{ tr.appendChild(el("td", "", v)); }});
      table.appendChild(tr);
    }});
    add(wrap, table); card.appendChild(wrap); view.appendChild(card);
  }}

  function render() {{
    view.textContent = "";
    if (current === "overview") overview();
    else if (current === "sources") sourcesView();
    else if (current === "codebook") codebookView();
    else if (current === "extracts") extractsView();
    else if (current === "memos") memosView();
    else if (current === "cases") casesView();
  }}
  renderTabs(); render();
}})();
</script>
</body>
</html>
"""


def _zip_bytes(files: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, payload in files:
            info = zipfile.ZipInfo(name, date_time=_FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, payload)
    return buf.getvalue()


def build_share(project: Project, fmt: str = "html", *,
                config: dict[str, Any] | None = None,
                redaction: Any = UNSET,
                title: str | None = None) -> ShareResult:
    """Build a self-contained read-only HTML or zip share package."""
    fmt_key = str(fmt or "html").strip().lower()
    if fmt_key not in SHARE_FORMATS:
        raise ValueError(
            f"unsupported share format: {fmt} (choose html or zip)")
    if config is None:
        cfg: dict[str, Any] = {}
    elif isinstance(config, dict):
        cfg = copy.deepcopy(config)
    else:
        raise ValueError("config must be an object")
    cfg_redaction: str | None = None
    if "redaction" in cfg:
        if not isinstance(cfg["redaction"], str) or not cfg["redaction"].strip():
            raise ValueError(
                "redaction must be one of: " + ", ".join(REDACTIONS))
        cfg_redaction = cfg["redaction"].strip().lower()
        if cfg_redaction not in REDACTIONS:
            raise ValueError(
                "redaction must be one of: " + ", ".join(REDACTIONS))
    if redaction is not UNSET:
        if not isinstance(redaction, str) or not redaction.strip():
            raise ValueError(
                "redaction must be one of: " + ", ".join(REDACTIONS))
        clean_redaction = redaction.strip().lower()
        if clean_redaction not in REDACTIONS:
            raise ValueError(
                "redaction must be one of: " + ", ".join(REDACTIONS))
        if cfg_redaction is not None and cfg_redaction != clean_redaction:
            raise ValueError("conflicting redaction and config.redaction")
    else:
        clean_redaction = cfg_redaction or "none"
    cfg["redaction"] = clean_redaction
    if title is not None:
        if not isinstance(title, str) or not title.strip():
            raise ValueError("title must be a non-empty string")
        cfg["title"] = title.strip()
    if "blocks" not in cfg:
        cfg["blocks"] = list(_VIEWER_BLOCKS)
    viewer = _share_data(project, cfg)
    index_html = _viewer_html(viewer).encode("utf-8")
    viewer_json = (json.dumps(viewer, ensure_ascii=False, indent=2,
                              sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    if fmt_key == "html":
        payload = index_html
    else:
        manifest = {
            "format": "qualix-share-package",
            "version": 1,
            "title": viewer["title"],
            "redaction": viewer["redaction"],
            "generated_from_modified_at": viewer["generated_from_modified_at"],
            "counts": viewer["counts"],
            "files": [
                {"path": "index.html", "bytes": len(index_html),
                 "sha256": hashlib.sha256(index_html).hexdigest()},
                {"path": "data.json", "bytes": len(viewer_json),
                 "sha256": hashlib.sha256(viewer_json).hexdigest()},
            ],
        }
        manifest_json = (json.dumps(manifest, ensure_ascii=False, indent=2,
                                    sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
        readme = (
            "Qualix static share package\n"
            "============================\n\n"
            "Open index.html in any modern browser (offline; no server required).\n"
            "data.json contains the same redacted snapshot for programmatic use.\n"
            "manifest.json records counts, redaction and SHA-256 file digests.\n"
            "This package is a point-in-time snapshot; withdrawals or edits made\n"
            "after it was generated are not reflected here.\n"
        ).encode("utf-8")
        payload = _zip_bytes([
            ("index.html", index_html),
            ("data.json", viewer_json),
            ("manifest.json", manifest_json),
            ("README.txt", readme),
        ])
    return ShareResult(
        data=payload,
        filename=_safe_filename(viewer["title"], SHARE_EXTENSIONS[fmt_key]),
        media_type=SHARE_MEDIA_TYPES[fmt_key],
        format=fmt_key,
        warnings=list(viewer.get("warnings") or []),
        pii_preflight=dict(viewer.get("pii_preflight") or {}),
    )
