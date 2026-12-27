
import { readInitData, readLanguageHint, type TelegramWebApp } from "../telegram/webapp";
import { normalizeLanguage } from "./i18n";
import { DEFAULT_LANGUAGE, type Language } from "./messages";

/** On the website: the first of the browser's languages the app has, else English. */
export function startLanguage(
  webApp: TelegramWebApp | null,
  browserLanguages: readonly string[],
): Language {
  const wishes = readInitData(webApp) === null ? browserLanguages : [readLanguageHint(webApp)];
  return wishes.map(normalizeLanguage).find((code) => code !== null) ?? DEFAULT_LANGUAGE;
}
