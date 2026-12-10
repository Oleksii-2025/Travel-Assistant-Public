/**
 * Times of the train answers as the interface shows them. The backend sends
 * instants (ISO 8601 with an offset); they are always shown in Europe/Zurich, whatever
 * the device's own time zone, with the 24-hour clock.
 */

import { DATE_LOCALES } from "../../i18n/format";
import type { Language } from "../../i18n/messages";
import { SEARCH_TIME_ZONE, type IsoDate } from "../flights/dates";

const cache = new Map<string, Intl.DateTimeFormat>();

function zurich(language: Language, options: Intl.DateTimeFormatOptions): Intl.DateTimeFormat {
  const key = `${language}|${JSON.stringify(options)}`;
  let found = cache.get(key);
  if (found === undefined) {
    found = new Intl.DateTimeFormat(DATE_LOCALES[language], { ...options, timeZone: SEARCH_TIME_ZONE });
    cache.set(key, found);
  }
  return found;
}

/** "08:02": the clock time in Zurich of an instant. */
export function formatClock(instant: string, language: Language): string {
  return zurich(language, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).format(
    new Date(instant),
  );
}

const zurichDate = new Intl.DateTimeFormat("en-CA", {
  timeZone: SEARCH_TIME_ZONE,
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
});

/** The day in Zurich (YYYY-MM-DD) of an instant. */
export function zurichDay(instant: string): IsoDate {
  return zurichDate.format(new Date(instant));
}

/** Whole days between the Zurich days of two instants (an arrival after midnight: 1). */
export function dayShift(from: string, to: string): number {
  const days = (day: IsoDate) => Date.parse(`${day}T00:00:00Z`) / 86_400_000;
  return Math.round(days(zurichDay(to)) - days(zurichDay(from)));
}

const zurichClock = new Intl.DateTimeFormat("en-GB", {
  timeZone: SEARCH_TIME_ZONE,
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});

/** The current time in Zurich, "HH:MM" (the form's starting time). */
export function zurichTimeNow(now: number): string {
  return zurichClock.format(new Date(now));
}

/** Hours and minutes of a duration in seconds (rounded to the minute). */
export function durationParts(seconds: number): { hours: number; minutes: number } {
  const total = Math.max(0, Math.round(seconds / 60));
  return { hours: Math.floor(total / 60), minutes: total % 60 };
}

/** Whether a real-time estimate differs from the timetable (to the minute). */
export function differs(timetabled: string, estimated: string | null): estimated is string {
  if (estimated === null) return false;
  return Math.round(Date.parse(estimated) / 60_000) !== Math.round(Date.parse(timetabled) / 60_000);
}
