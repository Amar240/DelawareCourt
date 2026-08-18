import { createContext, useContext, useMemo, useState, type ReactNode } from "react";
import { t as translate, type Locale } from "@/lib/i18n";

// In-memory only — no localStorage/sessionStorage, deliberately. This is the
// same invariant QuickExit.tsx documents and depends on for conversation
// state: "No localStorage/sessionStorage for anything conversation- or
// language-related. Persisted state survives the exit." A language choice is
// a real signal about who is using this device and why; someone who quick-
// exits should leave no trace of it for the next person to open the browser
// and find "es" still selected. Plain useState means a reload resets to
// English, every time, with certainty — not "usually," which persistence
// would only ever offer with an extra bug surface attached.
interface LocaleContextValue {
  locale: Locale;
  setLocale: (locale: Locale) => void;
  t: (key: string, vars?: Record<string, string | number>) => string;
}

const LocaleContext = createContext<LocaleContextValue | null>(null);

export function LocaleProvider({ children }: { children: ReactNode }) {
  const [locale, setLocale] = useState<Locale>("en");

  const value = useMemo<LocaleContextValue>(
    () => ({
      locale,
      setLocale,
      t: (key, vars) => translate(locale, key, vars),
    }),
    [locale],
  );

  return <LocaleContext.Provider value={value}>{children}</LocaleContext.Provider>;
}

export function useLocale(): LocaleContextValue {
  const ctx = useContext(LocaleContext);
  if (!ctx) {
    throw new Error("useLocale() called outside <LocaleProvider>");
  }
  return ctx;
}
