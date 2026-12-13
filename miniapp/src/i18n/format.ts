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

/** Number locales of the amounts: the same as the dates (Swiss variants where they exist). */
export const NUMBER_LOCALES: Record<Language, string> = DATE_LOCALES;

/** A plain decimal as the backend writes amounts: digits and an optional fraction. */
const PLAIN_DECIMAL = /^(\d+)(?:\.(\d+))?$/;
/** Whole parts above this are not formatted (amounts of the app are at most 10 000). */
const MAX_WHOLE_DIGITS = 15;

const moneyCache = new Map<Language, { currency: Intl.NumberFormat; decimal: string }>();

function moneyFormat(language: Language): { currency: Intl.NumberFormat; decimal: string } {
  let found = moneyCache.get(language);
  if (found === undefined) {
    const locale = NUMBER_LOCALES[language];
    // The decimal sign of the locale, read from a constant: never from an amount.
    const decimal =
      new Intl.NumberFormat(locale).formatToParts(1.5).find((part) => part.type === "decimal")?.value ?? ".";
    found = {
      currency: new Intl.NumberFormat(locale, {
        style: "currency",
        currency: "CHF",
        currencyDisplay: "code",
        minimumFractionDigits: 0,
        maximumFractionDigits: 0,
      }),
      decimal,
    };
    moneyCache.set(language, found);
  }
  return found;
}

/**
 * An amount in CHF as the language writes it, e.g. "CHF 1,234.50" (en), "CHF 1’234.50"
 * (de-CH), "1 234,50 CHF" (fr-CH, ru): the locale's grouping, decimal sign and place of
 * the currency code.
 *
 * The amount stays the backend's decimal string: it is never turned into a float and
 * never rounded. Only its whole part (a few digits, an exact integer) goes through
 * `Intl.NumberFormat` for the grouping and the currency's place; the fraction is written
 * back digit for digit after the locale's decimal sign. At least two decimals are shown
 * ("59" → 59.00, "64.5" → 64.50: zeros added, nothing removed); more are kept as sent.
 * Null for a value that is not a plain decimal: nothing is guessed.
 */
export function formatChf(amount: string, language: Language): string | null {
  const match = PLAIN_DECIMAL.exec(amount);
  if (match === null) return null;
  const whole = (match[1] ?? "").replace(/^0+(?=\d)/, "");
  if (whole.length > MAX_WHOLE_DIGITS) return null;
  const fraction = (match[2] ?? "").padEnd(2, "0");
  const { currency, decimal } = moneyFormat(language);
  let written = false;
  let text = "";
  for (const part of currency.formatToParts(Number(whole))) {
    if (part.type === "integer" || part.type === "group") {
      text += part.value;
      written = true;
      continue;
    }
    if (written && fraction !== "") {
      text += decimal + fraction;
      written = false;
    }
    text += part.value;
  }
  if (written) text += decimal + fraction;
  return text;
}

/** The plural forms the texts of the app have keys for. */
export type PluralForm = "one" | "few" | "many" | "other";

const pluralCache = new Map<Language, Intl.PluralRules>();

/**
 * Which plural form of a text a count takes in the language, from the platform's plural
 * rules (Intl.PluralRules, CLDR), never from our own tables: e.g. ru 1 → "one",
 * 2 → "few", 5 → "many"; en 1 → "one", 2 → "other". Forms the texts have no key for
 * ("zero", "two") fall back to "other". The count itself is never changed.
 */
export function pluralForm(count: number, language: Language): PluralForm {
  let rules = pluralCache.get(language);
  if (rules === undefined) {
    rules = new Intl.PluralRules(NUMBER_LOCALES[language]);
    pluralCache.set(language, rules);
  }
  const form = rules.select(count);
  return form === "one" || form === "few" || form === "many" ? form : "other";
}
