import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import en from "../../../src/qualix/web/static/i18n/en.json";
import zhCN from "../../../src/qualix/web/static/i18n/zh-CN.json";
import { apiV1 } from "../api";

export const SUPPORTED_LOCALES = ["en", "zh-CN"] as const;
export type Locale = (typeof SUPPORTED_LOCALES)[number];
export type MessageKey = keyof typeof en;
export type MessageVars = Record<string, string | number>;

export const LOCALE_STORAGE_KEY = "qualix.ui.locale";

const CATALOGS: Record<Locale, Record<string, string>> = {
  en: en as Record<string, string>,
  "zh-CN": zhCN as Record<string, string>,
};

export function isLocale(value: unknown): value is Locale {
  return typeof value === "string"
    && (SUPPORTED_LOCALES as readonly string[]).includes(value);
}

export function formatMessage(
  locale: Locale,
  key: MessageKey | string,
  vars?: MessageVars,
): string {
  const template = CATALOGS[locale]?.[key] ?? CATALOGS.en[key] ?? String(key);
  if (!vars) return template;
  return template.replace(/\{([a-zA-Z0-9_]+)\}/g, (match, name: string) => (
    Object.prototype.hasOwnProperty.call(vars, name)
      ? String(vars[name])
      : match
  ));
}

export function detectInitialLocale(): Locale {
  try {
    const stored = window.localStorage.getItem(LOCALE_STORAGE_KEY);
    if (isLocale(stored)) return stored;
  } catch {
    // Private windows or blocked storage fall back to browser language.
  }
  try {
    if ((navigator.language || "").toLowerCase().startsWith("zh")) {
      return "zh-CN";
    }
  } catch {
    // Ignore environments without navigator.
  }
  return "en";
}

interface I18nContextValue {
  locale: Locale;
  setLocale: (locale: Locale) => void;
  t: (key: MessageKey | string, vars?: MessageVars) => string;
  supportedLocales: readonly Locale[];
  persistenceError: boolean;
}

const I18nContext = createContext<I18nContextValue | null>(null);

export function I18nProvider({ children }: { children: ReactNode }) {
  const [locale, setLocaleState] = useState<Locale>(detectInitialLocale);
  const [persistenceError, setPersistenceError] = useState(false);
  const changeSeqRef = useRef(0);
  const latestPersistRef = useRef<Locale | null>(null);
  const persistBusyRef = useRef(false);

  useEffect(() => {
    let alive = true;
    const seqAtStart = changeSeqRef.current;
    apiV1.uiPreferences()
      .then((prefs) => {
        if (!alive || changeSeqRef.current !== seqAtStart) return;
        if (!isLocale(prefs.locale)) return;
        setLocaleState(prefs.locale);
        try {
          window.localStorage.setItem(LOCALE_STORAGE_KEY, prefs.locale);
        } catch {
          // Persistence is best effort; the server copy remains authoritative.
        }
      })
      .catch(() => {
        // Offline or older engine: localStorage/browser locale remains active.
      });
    return () => { alive = false; };
  }, []);

  useEffect(() => {
    document.documentElement.lang = locale;
    try {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
    } catch {
      // Ignore blocked storage.
    }
  }, [locale]);

  const flushPersist = useCallback(async function flushQueue() {
    if (persistBusyRef.current) return;
    const next = latestPersistRef.current;
    if (!next) return;
    latestPersistRef.current = null;
    persistBusyRef.current = true;
    try {
      await apiV1.updateUiPreferences(next);
      setPersistenceError(false);
    } catch {
      // Keep the session preference; report only when no newer write is queued.
      if (!latestPersistRef.current) setPersistenceError(true);
    } finally {
      persistBusyRef.current = false;
      if (latestPersistRef.current) void flushQueue();
    }
  }, []);

  const setLocale = useCallback((next: Locale) => {
    if (!isLocale(next)) return;
    changeSeqRef.current += 1;
    setLocaleState(next);
    try {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, next);
    } catch {
      // Ignore blocked storage.
    }
    latestPersistRef.current = next;
    void flushPersist();
  }, [flushPersist]);

  const value = useMemo<I18nContextValue>(() => ({
    locale,
    setLocale,
    supportedLocales: SUPPORTED_LOCALES,
    persistenceError,
    t: (key, vars) => formatMessage(locale, key, vars),
  }), [locale, setLocale, persistenceError]);

  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>;
}

export function useI18n(): I18nContextValue {
  const value = useContext(I18nContext);
  if (!value) {
    throw new Error("useI18n must be used inside <I18nProvider>");
  }
  return value;
}
