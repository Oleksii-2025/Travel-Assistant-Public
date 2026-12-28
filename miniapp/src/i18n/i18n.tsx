/**
 * Interface language: the initial value comes from Telegram or, on the website, from the
 * browser (startLanguage.ts); in Telegram the profile's language (users.language) follows as
 * soon as it is read, and a choice in the switcher or the settings is saved there (App.tsx).
 * Nothing is stored in the browser.
 */

import {
  createContext,
  useContext,
  useLayoutEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";

import {
  DEFAULT_LANGUAGE,
  LANGUAGES,
  MESSAGES,
  type Language,
  type MessageKey,
} from "./messages";

/** "de", "de-CH", "pt-br" → a supported language, or null. */
export function normalizeLanguage(code: string | null | undefined): Language | null {
  if (typeof code !== "string") return null;
  const base = code.trim().toLowerCase().split(/[-_]/, 1)[0] ?? "";
  return (LANGUAGES as readonly string[]).includes(base) ? (base as Language) : null;
}

export type Translate = (key: MessageKey, params?: Record<string, string>) => string;

export function translate(
  language: Language,
  key: MessageKey,
  params: Record<string, string> = {},
): string {
  const template = MESSAGES[language][key] ?? MESSAGES[DEFAULT_LANGUAGE][key];
  return template.replace(/\{(\w+)\}/g, (match, name: string) => params[name] ?? match);
}

interface I18nValue {
  language: Language;
  setLanguage: (language: Language) => void;
  t: Translate;
}

const I18nContext = createContext<I18nValue | null>(null);

export function I18nProvider({
  initialLanguage,
  children,
}: {
  initialLanguage: Language;
  children: ReactNode;
}) {
  const [language, setLanguage] = useState<Language>(initialLanguage);
  // A layout effect: the page's language is current before any request the change causes
  // (a guest's Accept-Language reads it).
  useLayoutEffect(() => {
    document.documentElement.lang = language;
  }, [language]);
  const value = useMemo<I18nValue>(
    () => ({
      language,
      setLanguage,
      t: (key, params) => translate(language, key, params),
    }),
    [language],
  );
  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>;
}

export function useI18n(): I18nValue {
  const value = useContext(I18nContext);
  if (value === null) throw new Error("useI18n outside I18nProvider");
  return value;
}
