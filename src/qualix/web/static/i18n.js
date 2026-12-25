/* Shared offline i18n adapter for the classic workspace.
   Catalogs live in /static/i18n/{locale}.json and are shared with the React
   workbench and the Tauri menu code. */
(function () {
  "use strict";

  var STORAGE_KEY = "qualix.ui.locale";
  var SUPPORTED = ["en", "zh-CN"];
  var locale = "en";
  var catalogs = Object.create(null);
  var cache = Object.create(null);
  var pending = Object.create(null);
  var changeSeq = 0;
  var persistBusy = false;
  var latestPersist = null;

  function isLocale(value) {
    return typeof value === "string" && SUPPORTED.indexOf(value) !== -1;
  }

  function detectLocale() {
    try {
      var stored = window.localStorage.getItem(STORAGE_KEY);
      if (isLocale(stored)) return stored;
    } catch (err) { /* storage may be blocked */ }
    try {
      if ((navigator.language || "").toLowerCase().indexOf("zh") === 0) {
        return "zh-CN";
      }
    } catch (err) { /* ignore */ }
    return "en";
  }

  function loadCatalog(code) {
    if (cache[code]) return Promise.resolve(cache[code]);
    if (pending[code]) return pending[code];
    pending[code] = fetch("/static/i18n/" + encodeURIComponent(code) + ".json", {
      cache: "no-store",
    }).then(function (res) {
      if (!res.ok) throw new Error("catalog " + code + " unavailable");
      return res.json();
    }).then(function (data) {
      cache[code] = data && typeof data === "object" ? data : {};
      catalogs[code] = cache[code];
      return cache[code];
    }).catch(function () {
      cache[code] = cache[code] || {};
      catalogs[code] = cache[code];
      return cache[code];
    });
    return pending[code];
  }

  function format(template, vars) {
    if (!vars) return template;
    return String(template).replace(/\{([a-zA-Z0-9_]+)\}/g, function (match, name) {
      return Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : match;
    });
  }

  function t(key, vars) {
    var active = catalogs[locale] || {};
    var fallback = catalogs.en || {};
    var template = Object.prototype.hasOwnProperty.call(active, key)
      ? active[key]
      : (Object.prototype.hasOwnProperty.call(fallback, key) ? fallback[key] : key);
    return format(template, vars);
  }

  function setText(el, value) {
    if (el.textContent !== value) el.textContent = value;
  }

  function apply(root) {
    var scope = root && root.querySelectorAll ? root : document;
    var nodes = [];
    if (scope.matches && scope.matches("[data-i18n]")) nodes.push(scope);
    scope.querySelectorAll("[data-i18n]").forEach(function (el) { nodes.push(el); });
    nodes.forEach(function (el) {
      var key = el.getAttribute("data-i18n");
      if (key) setText(el, t(key));
    });
    scope.querySelectorAll("[data-i18n-placeholder]").forEach(function (el) {
      var key = el.getAttribute("data-i18n-placeholder");
      if (key) el.setAttribute("placeholder", t(key));
    });
    scope.querySelectorAll("[data-i18n-title]").forEach(function (el) {
      var key = el.getAttribute("data-i18n-title");
      if (key) el.setAttribute("title", t(key));
    });
    scope.querySelectorAll("[data-i18n-aria-label]").forEach(function (el) {
      var key = el.getAttribute("data-i18n-aria-label");
      if (key) el.setAttribute("aria-label", t(key));
    });
  }

  function syncSelect() {
    var select = document.getElementById("locale-select");
    if (select && select.value !== locale) select.value = locale;
  }

  function flushPersist() {
    if (persistBusy || !latestPersist) return;
    var next = latestPersist;
    latestPersist = null;
    persistBusy = true;
    var done = function () {
      persistBusy = false;
      if (latestPersist) flushPersist();
    };
    try {
      fetch("/api/v1/preferences/ui", {
        method: "PUT",
        headers: { "Content-Type": "application/json", "Accept": "application/json" },
        body: JSON.stringify({ locale: next }),
      }).then(done, done);
    } catch (err) {
      done();
    }
  }

  function setLocale(next, persist) {
    if (!isLocale(next)) return Promise.resolve(locale);
    changeSeq += 1;
    locale = next;
    document.documentElement.lang = locale;
    try { window.localStorage.setItem(STORAGE_KEY, locale); } catch (err) { /* ignore */ }
    return loadCatalog(locale).then(function () {
      apply(document);
      syncSelect();
      if (persist) {
        latestPersist = locale;
        flushPersist();
      }
      window.dispatchEvent(new CustomEvent("qualix:locale", { detail: { locale: locale } }));
      return locale;
    });
  }

  function init() {
    var select = document.getElementById("locale-select");
    if (select) {
      select.addEventListener("change", function () {
        if (isLocale(select.value)) setLocale(select.value, true);
      });
    }
    var observer = new MutationObserver(function (mutations) {
      mutations.forEach(function (mutation) {
        mutation.addedNodes.forEach(function (node) {
          if (node && node.nodeType === 1 && node.hasAttribute && (
            node.hasAttribute("data-i18n")
            || node.querySelector("[data-i18n], [data-i18n-placeholder], [data-i18n-title], [data-i18n-aria-label]")
          )) {
            apply(node);
          }
        });
      });
    });
    observer.observe(document.body, { childList: true, subtree: true });

    locale = detectLocale();
    document.documentElement.lang = locale;
    loadCatalog("en").finally(function () {
      return loadCatalog(locale);
    }).then(function () {
      apply(document);
      syncSelect();
      try {
        var seqAtStart = changeSeq;
        fetch("/api/v1/preferences/ui", { headers: { "Accept": "application/json" } })
          .then(function (res) { return res.ok ? res.json() : null; })
          .then(function (prefs) {
            if (seqAtStart !== changeSeq) return null;
            if (prefs && isLocale(prefs.locale) && prefs.locale !== locale) {
              return setLocale(prefs.locale, false);
            }
          })
          .catch(function () { /* offline fallback */ });
      } catch (err) { /* ignore */ }
    });
  }

  window.QualixI18n = {
    get locale() { return locale; },
    supported: SUPPORTED.slice(),
    t: t,
    apply: apply,
    setLocale: function (next) { return setLocale(next, true); },
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
