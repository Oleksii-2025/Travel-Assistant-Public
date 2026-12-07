/**
 * Calendar dates of the flight search, in Europe/Zurich.
 *
 * A date is an ISO string "YYYY-MM-DD" — a day in the Swiss calendar, not an instant.
 * "Today" is the date in Zurich at a given instant (CET in winter, CEST in summer,
 * through the platform's time-zone data), as in the bot (`today_in_zurich`). Date
 * arithmetic counts days in UTC, where every day has 24 hours, so a daylight-saving
 * change or the device's own time zone never shifts a date.
 *
 * The backend remains the authority: it checks the dates again (the device clock may be
 * wrong, and a day may pass between the check and the search).
 */

export type IsoDate = string;

export const SEARCH_TIME_ZONE = "Europe/Zurich";
/** The latest departure date is today + 365 days. */
export const MAX_DEPARTURE_DAYS_AHEAD = 365;

const ISO_DATE = /^(\d{4})-(\d{2})-(\d{2})$/;
const DAY_MS = 86_400_000;

const zurichParts = new Intl.DateTimeFormat("en-US", {
  timeZone: SEARCH_TIME_ZONE,
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
});

function pad(value: number, length: number): string {
  return String(value).padStart(length, "0");
}

/** Days since 1970-01-01 of a valid ISO date, or null for anything else. */
function dayNumber(value: IsoDate): number | null {
  const match = ISO_DATE.exec(value);
  if (match === null) return null;
  const [year, month, day] = [Number(match[1]), Number(match[2]), Number(match[3])];
  const ms = Date.UTC(year, month - 1, day);
  const back = new Date(ms);
  // Rejects 2027-02-30, 2027-13-01 and the like (Date.UTC would roll them over).
  if (back.getUTCFullYear() !== year || back.getUTCMonth() !== month - 1 || back.getUTCDate() !== day) {
    return null;
  }
  return ms / DAY_MS;
}

function fromDayNumber(days: number): IsoDate {
  const date = new Date(days * DAY_MS);
  return `${pad(date.getUTCFullYear(), 4)}-${pad(date.getUTCMonth() + 1, 2)}-${pad(date.getUTCDate(), 2)}`;
}

/** A real calendar date written as YYYY-MM-DD (years 0100–9999; earlier years are
 * rejected — `Date.UTC` would read 0050 as 1950). */
export function isIsoDate(value: unknown): value is IsoDate {
  return typeof value === "string" && dayNumber(value) !== null;
}

function days(value: IsoDate): number {
  const result = dayNumber(value);
  if (result === null) throw new RangeError("not an ISO date (YYYY-MM-DD)");
  return result;
}

/** The calendar date in Zurich at `now` (milliseconds since the epoch, or a Date). */
export function todayInZurich(now: number | Date = Date.now()): IsoDate {
  const parts = zurichParts.formatToParts(now);
  const part = (type: "year" | "month" | "day") =>
    Number(parts.find((item) => item.type === type)?.value);
  return `${pad(part("year"), 4)}-${pad(part("month"), 2)}-${pad(part("day"), 2)}`;
}

/** How far ahead the next day in Zurich is looked for (a local day lasts 23–25 hours). */
const NEXT_DAY_SEARCH_MS = 48 * 3_600_000;

/**
 * The first millisecond (since the epoch) after `now` whose date in Zurich is no longer
 * `todayInZurich(now)`: the next local midnight. Found by a binary search over
 * `todayInZurich`, so it relies only on the platform's time-zone data for Europe/Zurich —
 * no UTC offsets or daylight-saving rules are written here, and a 23- or 25-hour day
 * needs no special case. Always later than `now`.
 */
export function nextZurichMidnight(now: number): number {
  const today = todayInZurich(now);
  let before = now;
  let after = now + NEXT_DAY_SEARCH_MS;
  if (todayInZurich(after) === today) throw new RangeError("no new day in Zurich within 48 hours");
  while (after - before > 1) {
    const middle = Math.floor((before + after) / 2);
    if (todayInZurich(middle) === today) before = middle;
    else after = middle;
  }
  return after;
}

/** `value` moved by `count` days (negative: backwards). Throws on an invalid date. */
export function addDays(value: IsoDate, count: number): IsoDate {
  if (!Number.isSafeInteger(count)) throw new RangeError("count must be a whole number");
  return fromDayNumber(days(value) + count);
}

/** Negative, 0 or positive as `a` is before, the same as or after `b`. */
export function compareIsoDates(a: IsoDate, b: IsoDate): number {
  return days(a) - days(b);
}

/** Monday = 0 … Sunday = 6: the calendar week starts on Monday (as in the bot). */
export function weekdayMondayFirst(value: IsoDate): number {
  // 1970-01-01 was a Thursday (3 when Monday is 0).
  return (((days(value) + 3) % 7) + 7) % 7;
}

export interface DateRange {
  min: IsoDate;
  max: IsoDate;
}

/** Departure: from today to today + 365 days, both included. */
export function departureRange(today: IsoDate): DateRange {
  return { min: today, max: addDays(today, MAX_DEPARTURE_DAYS_AHEAD) };
}

/** Return: from the departure date (a day trip is allowed) and never before today. */
export function earliestReturnDate(today: IsoDate, departure: IsoDate | null): IsoDate {
  return departure !== null && compareIsoDates(departure, today) > 0 ? departure : today;
}

/**
 * Return: from `earliestReturnDate` to today + 365 days, both included (project decision,
 * The same horizon as the departure).
 */
export function returnRange(today: IsoDate, departure: IsoDate | null): DateRange {
  return { min: earliestReturnDate(today, departure), max: addDays(today, MAX_DEPARTURE_DAYS_AHEAD) };
}

export type DateError = "invalid_date" | "date_in_past" | "beyond_horizon" | "return_before_departure";

/** Why `departure` cannot be chosen today, or null if it can. */
export function checkDepartureDate(departure: IsoDate, today: IsoDate): DateError | null {
  if (!isIsoDate(departure)) return "invalid_date";
  const range = departureRange(today);
  if (compareIsoDates(departure, range.min) < 0) return "date_in_past";
  if (compareIsoDates(departure, range.max) > 0) return "beyond_horizon";
  return null;
}

/** Why `returnDate` cannot be chosen with this departure, or null if it can. */
export function checkReturnDate(
  returnDate: IsoDate,
  departure: IsoDate | null,
  today: IsoDate,
): DateError | null {
  if (!isIsoDate(returnDate)) return "invalid_date";
  if (compareIsoDates(returnDate, today) < 0) return "date_in_past";
  if (compareIsoDates(returnDate, addDays(today, MAX_DEPARTURE_DAYS_AHEAD)) > 0) return "beyond_horizon";
  if (departure !== null && isIsoDate(departure) && compareIsoDates(returnDate, departure) < 0) {
    return "return_before_departure";
  }
  return null;
}

/** A calendar month, "YYYY-MM". */
export type IsoMonth = string;

/** The month of a date. */
export function monthOf(value: IsoDate): IsoMonth {
  days(value); // throws on an invalid date
  return value.slice(0, 7);
}

function monthParts(month: IsoMonth): [number, number] {
  const match = /^(\d{4})-(\d{2})$/.exec(month);
  const year = Number(match?.[1]);
  const index = Number(match?.[2]) - 1;
  if (match === null || index < 0 || index > 11 || year < 100) {
    throw new RangeError("not a month (YYYY-MM)");
  }
  return [year, index];
}

/** `month` moved by `count` months. */
export function addMonths(month: IsoMonth, count: number): IsoMonth {
  if (!Number.isSafeInteger(count)) throw new RangeError("count must be a whole number");
  const [year, index] = monthParts(month);
  const total = year * 12 + index + count;
  return `${pad(Math.floor(total / 12), 4)}-${pad((total % 12) + 1, 2)}`;
}

/**
 * The weeks of a month for a calendar whose week starts on Monday (as in the bot): each
 * week has 7 cells, Monday first; cells outside the month are null.
 */
export function monthWeeks(month: IsoMonth): (IsoDate | null)[][] {
  const [year, index] = monthParts(month);
  const first = `${pad(year, 4)}-${pad(index + 1, 2)}-01`;
  const length = days(addMonths(month, 1) + "-01") - days(first);
  const cells: (IsoDate | null)[] = Array<IsoDate | null>(weekdayMondayFirst(first)).fill(null);
  for (let day = 0; day < length; day += 1) cells.push(addDays(first, day));
  while (cells.length % 7 !== 0) cells.push(null);
  const weeks: (IsoDate | null)[][] = [];
  for (let start = 0; start < cells.length; start += 7) weeks.push(cells.slice(start, start + 7));
  return weeks;
}
