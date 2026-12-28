/** The interface language until the profile is read; on the website, the language itself. */

import { readInitData, readLanguageHint, type TelegramWebApp } from "../telegram/webapp";
import { normalizeLanguage } from "./i18n";
import { DEFAULT_LANGUAGE, type Language } from "./messages";

/**
 * In Telegram: Telegram's own language, else English, never the browser's; a language the
 * user chose by hand comes from the backend with the profile (App.tsx). On the website:
 * the first of the browser's languages the app has, else English.
 */
export function startLanguage(
  webApp: TelegramWebApp | null,
  browserLanguages: readonly string[],
): Language {
  const wishes = readInitData(webApp) === null ? browserLanguages : [readLanguageHint(webApp)];
  return wishes.map(normalizeLanguage).find((code) => code !== null) ?? DEFAULT_LANGUAGE;
}
