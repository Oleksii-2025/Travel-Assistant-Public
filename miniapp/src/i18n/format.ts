/**
 * Dates as the interface shows them, in the five languages of the project.
 *
 * A date of the form is a day of the Swiss calendar ("YYYY-MM-DD", features/flights/
 * dates.ts), not an instant: it is formatted at midnight UTC with `timeZone: "UTC"`, so
 * neither the device's time zone nor a daylight-saving change can shift it. Month and
 * weekday names come from the platform (Intl), never from our own tables.
 */

import type { IsoDate, IsoMonth } from "../features/flights/dates";
import type { Language } from "./messages";

/** Swiss variants where they exist; British English writes the day before the month. */
export const DATE_LOCALES: Record<Language, string> = {
  en: "en-GB",
  fr: "fr-CH",
  de: "de-CH",
  it: "it-CH",
  ru: "ru-RU",
};

const cache = new Map<string, Intl.DateTimeFormat>();

function formatter(language: Language, options: Intl.DateTimeFormatOptions): Intl.DateTimeFormat {
  const key = `${language}|${JSON.stringify(options)}`;
  let found = cache.get(key);
  if (found === undefined) {
    found = new Intl.DateTimeFormat(DATE_LOCALES[language], { ...options, timeZone: "UTC" });
    cache.set(key, found);
  }
  return found;
}

function utc(value: IsoDate): Date {
  const [year, month, day] = value.split("-").map(Number);
  return new Date(Date.UTC(year ?? 0, (month ?? 1) - 1, day ?? 1));
}

function capitalize(text: string, language: Language): string {
  return text.charAt(0).toLocaleUpperCase(DATE_LOCALES[language]) + text.slice(1);
}

/** A chosen date in a field, e.g. "Thu, 10 Dec 2026", "jeu. 10 déc. 2026". */
export function formatDate(value: IsoDate, language: Language): string {
  return formatter(language, { weekday: "short", day: "numeric", month: "short", year: "numeric" }).format(
    utc(value),
  );
}

/** The full date for screen readers, e.g. "Thursday, 10 December 2026". */
export function formatDateLong(value: IsoDate, language: Language): string {
  return formatter(language, { weekday: "long", day: "numeric", month: "long", year: "numeric" }).format(
    utc(value),
  );
}

/** A calendar heading, e.g. "December 2026", "Декабрь 2026 г." (capitalized). */
export function formatMonth(month: IsoMonth, language: Language): string {
  return capitalize(formatter(language, { month: "long", year: "numeric" }).format(utc(`${month}-01`)), language);
}

/** Short weekday names, Monday first (as the calendar's week), e.g. "Mon" … "Sun". */
export function weekdayNames(language: Language): string[] {
  const format = formatter(language, { weekday: "short" });
  // 5 January 1970 was a Monday.
  return Array.from({ length: 7 }, (_, index) => format.format(utc(`1970-01-${String(5 + index).padStart(2, "0")}`)));
}

/** The day of the month as shown in a calendar cell. */
export function dayOfMonth(value: IsoDate): string {
  return String(Number(value.slice(8, 10)));
}
