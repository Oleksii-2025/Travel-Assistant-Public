import { describe, expect, it } from "vitest";

import {
  MAX_DEPARTURE_DAYS_AHEAD,
  addDays,
  addMonths,
  checkDepartureDate,
  checkReturnDate,
  compareIsoDates,
  departureRange,
  earliestReturnDate,
  isIsoDate,
  monthOf,
  monthWeeks,
  nextZurichMidnight,
  returnRange,
  todayInZurich,
  weekdayMondayFirst,
} from "./dates";

const at = (iso: string) => Date.parse(iso);

describe("today in Zurich", () => {
  it.each([
    // Winter (CET, UTC+1): the day changes at 23:00 UTC.
    ["2026-12-31T22:59:59Z", "2026-12-31"],
    ["2026-12-31T23:00:00Z", "2027-01-01"],
    // Summer (CEST, UTC+2): the day changes at 22:00 UTC.
    ["2027-06-30T21:59:59Z", "2027-06-30"],
    ["2027-06-30T22:00:00Z", "2027-07-01"],
    // Spring change 2027-03-28 (02:00 CET → 03:00 CEST at 01:00 UTC).
    ["2027-03-27T22:59:59Z", "2027-03-27"],
    ["2027-03-27T23:00:00Z", "2027-03-28"],
    ["2027-03-28T00:59:59Z", "2027-03-28"],
    ["2027-03-28T01:00:00Z", "2027-03-28"],
    ["2027-03-28T21:59:59Z", "2027-03-28"],
    ["2027-03-28T22:00:00Z", "2027-03-29"],
    // Autumn change 2026-10-25 (03:00 CEST → 02:00 CET at 01:00 UTC).
    ["2026-10-24T21:59:59Z", "2026-10-24"],
    ["2026-10-24T22:00:00Z", "2026-10-25"],
    ["2026-10-25T22:59:59Z", "2026-10-25"],
    ["2026-10-25T23:00:00Z", "2026-10-26"],
  ])("at %s it is %s", (instant, expected) => {
    expect(todayInZurich(at(instant))).toBe(expected);
    expect(todayInZurich(new Date(instant))).toBe(expected);
  });

  it("does not depend on the device's time zone: UTC midnight is already the next day only in Zurich", () => {
    expect(todayInZurich(at("2027-01-15T23:30:00Z"))).toBe("2027-01-16");
    expect(todayInZurich(at("2027-01-15T00:30:00Z"))).toBe("2027-01-15");
  });
});

describe("next midnight in Zurich", () => {
  const HOUR = 3_600_000;

  it.each([
    // [now, the next midnight in Zurich (UTC)]
    ["2027-01-15T12:00:00Z", "2027-01-15T23:00:00.000Z"], // an ordinary winter day (CET)
    ["2027-07-15T12:00:00Z", "2027-07-15T22:00:00.000Z"], // an ordinary summer day (CEST)
    ["2027-03-27T12:00:00Z", "2027-03-27T23:00:00.000Z"], // 27 → 28 March 2027 (still CET)
    ["2027-03-28T12:00:00Z", "2027-03-28T22:00:00.000Z"], // 28 → 29 March 2027 (now CEST)
    ["2027-03-28T00:59:59Z", "2027-03-28T22:00:00.000Z"], // before the spring change
    ["2027-03-28T01:00:00Z", "2027-03-28T22:00:00.000Z"], // after it
    ["2026-10-24T12:00:00Z", "2026-10-24T22:00:00.000Z"], // 24 → 25 October 2026 (still CEST)
    ["2026-10-25T12:00:00Z", "2026-10-25T23:00:00.000Z"], // 25 → 26 October 2026 (now CET)
    ["2026-10-25T00:30:00Z", "2026-10-25T23:00:00.000Z"], // before the autumn change
    ["2026-10-25T01:30:00Z", "2026-10-25T23:00:00.000Z"], // after it
    ["2026-12-31T12:00:00Z", "2026-12-31T23:00:00.000Z"], // 31 December → 1 January
    ["2027-02-28T12:00:00Z", "2027-02-28T23:00:00.000Z"], // end of February
    ["2028-02-28T12:00:00Z", "2028-02-28T23:00:00.000Z"], // a leap year: → 29 February
    ["2026-12-07T22:59:59Z", "2026-12-07T23:00:00.000Z"], // one second before
    ["2026-12-07T22:59:59.999Z", "2026-12-07T23:00:00.000Z"], // one millisecond before
    ["2026-12-07T23:00:00Z", "2026-12-08T23:00:00.000Z"], // exactly at midnight: the next one
  ])("from %s it is %s", (instant, expected) => {
    const now = at(instant);
    const midnight = nextZurichMidnight(now);
    expect(new Date(midnight).toISOString()).toBe(expected);
    expect(midnight).toBeGreaterThan(now);
    // The first millisecond of the new day: the one before is still today.
    expect(todayInZurich(midnight - 1)).toBe(todayInZurich(now));
    expect(todayInZurich(midnight)).toBe(addDays(todayInZurich(now), 1));
  });

  it.each([
    ["2027-03-26", [24, 24, 23, 24, 24]], // the spring change: a 23-hour day
    ["2026-10-23", [24, 24, 25, 24, 24]], // the autumn change: a 25-hour day
    ["2026-12-29", [24, 24, 24, 24, 24]], // across the new year
  ] as const)("days from %s last %j hours: no fixed 24-hour step", (first, hours) => {
    // The midnight that starts `first`, then each next one.
    let midnight = nextZurichMidnight(at(`${addDays(first, -1)}T12:00:00Z`));
    expect(todayInZurich(midnight)).toBe(first);
    const lengths: number[] = [];
    for (let day = 0; day < hours.length; day += 1) {
      const next = nextZurichMidnight(midnight);
      lengths.push((next - midnight) / HOUR);
      midnight = next;
    }
    expect(lengths).toEqual(hours);
  });
});

describe("ISO dates", () => {
  it.each(["2027-01-01", "2028-02-29", "2026-12-31"])("%s is a date", (value) => {
    expect(isIsoDate(value)).toBe(true);
  });

  it.each(["2027-02-29", "2027-13-01", "2027-00-10", "2027-04-31", "27-01-01", "2027-1-1", "2027-01-01T00:00", " 2027-01-01", "", "0050-01-01", null, 20270101])(
    "%s is not a date",
    (value) => {
      expect(isIsoDate(value)).toBe(false);
    },
  );

  it("adds days across months, years and leap days", () => {
    expect(addDays("2027-01-31", 1)).toBe("2027-02-01");
    expect(addDays("2026-12-31", 1)).toBe("2027-01-01");
    expect(addDays("2028-02-28", 1)).toBe("2028-02-29");
    expect(addDays("2027-03-01", -1)).toBe("2027-02-28");
    expect(addDays("2027-01-10", 0)).toBe("2027-01-10");
  });

  it("adding days over a daylight-saving change never shifts the date", () => {
    expect(addDays("2027-03-27", 1)).toBe("2027-03-28");
    expect(addDays("2027-03-28", 1)).toBe("2027-03-29");
    expect(addDays("2026-10-25", 1)).toBe("2026-10-26");
    expect(addDays("2026-10-24", 2)).toBe("2026-10-26");
  });

  it("rejects an invalid date or count instead of guessing", () => {
    expect(() => addDays("2027-02-30", 1)).toThrow(RangeError);
    expect(() => addDays("2027-01-01", 1.5)).toThrow(RangeError);
    expect(() => compareIsoDates("x", "2027-01-01")).toThrow(RangeError);
  });

  it("compares dates", () => {
    expect(compareIsoDates("2027-01-01", "2027-01-02")).toBeLessThan(0);
    expect(compareIsoDates("2027-01-02", "2027-01-02")).toBe(0);
    expect(compareIsoDates("2028-01-01", "2027-12-31")).toBeGreaterThan(0);
  });

  it("the week starts on Monday", () => {
    expect(weekdayMondayFirst("2027-01-04")).toBe(0); // Monday
    expect(weekdayMondayFirst("2027-01-10")).toBe(6); // Sunday
    expect(weekdayMondayFirst("1970-01-01")).toBe(3); // Thursday
    expect(weekdayMondayFirst("1969-12-29")).toBe(0); // Monday before the epoch
  });
});

describe("departure date", () => {
  const today = "2026-12-07";

  it("is allowed from today to today + 365 days, both included", () => {
    expect(MAX_DEPARTURE_DAYS_AHEAD).toBe(365);
    expect(departureRange(today)).toEqual({ min: "2026-12-07", max: "2027-12-07" });
    expect(checkDepartureDate("2026-12-07", today)).toBeNull();
    expect(checkDepartureDate("2027-12-07", today)).toBeNull();
  });

  it("rejects yesterday and day 366", () => {
    expect(checkDepartureDate("2026-12-06", today)).toBe("date_in_past");
    expect(checkDepartureDate("2027-12-08", today)).toBe("beyond_horizon");
  });

  it("counts 365 days across a leap day", () => {
    expect(departureRange("2027-03-01").max).toBe("2028-02-29");
    expect(checkDepartureDate("2028-03-01", "2027-03-01")).toBe("beyond_horizon");
  });

  it("uses the Zurich date: late in the evening UTC it is already tomorrow", () => {
    const zurichToday = todayInZurich(at("2026-12-07T23:30:00Z")); // 00:30 in Zurich
    expect(zurichToday).toBe("2026-12-08");
    expect(checkDepartureDate("2026-12-07", zurichToday)).toBe("date_in_past");
    expect(checkDepartureDate("2026-12-08", zurichToday)).toBeNull();
  });

  it("rejects a malformed date", () => {
    expect(checkDepartureDate("2027-02-30", today)).toBe("invalid_date");
  });
});

describe("return date", () => {
  const today = "2026-12-07";

  it("may be the departure day (a day trip)", () => {
    expect(checkReturnDate("2027-01-10", "2027-01-10", today)).toBeNull();
    expect(earliestReturnDate(today, "2027-01-10")).toBe("2027-01-10");
  });

  it("cannot be before the departure", () => {
    expect(checkReturnDate("2027-01-09", "2027-01-10", today)).toBe("return_before_departure");
  });

  it("cannot be in the past", () => {
    expect(checkReturnDate("2026-12-06", null, today)).toBe("date_in_past");
    expect(earliestReturnDate(today, null)).toBe(today);
    expect(earliestReturnDate(today, "2026-12-01")).toBe(today);
  });

  it("rejects a malformed date", () => {
    expect(checkReturnDate("2027-13-01", "2027-01-10", today)).toBe("invalid_date");
  });

  it("accepts today and today + 365; rejects yesterday and today + 366", () => {
    expect(checkReturnDate("2026-12-07", "2026-12-07", today)).toBeNull();
    expect(checkReturnDate("2027-12-07", "2026-12-10", today)).toBeNull();
    expect(checkReturnDate("2026-12-06", null, today)).toBe("date_in_past");
    expect(checkReturnDate("2027-12-08", "2026-12-10", today)).toBe("beyond_horizon");
  });

  it("its range runs from the departure (or today) to today + 365", () => {
    expect(returnRange(today, null)).toEqual({ min: "2026-12-07", max: "2027-12-07" });
    expect(returnRange(today, "2027-01-10")).toEqual({ min: "2027-01-10", max: "2027-12-07" });
    // A departure on the last day leaves exactly one return day.
    expect(returnRange(today, "2027-12-07")).toEqual({ min: "2027-12-07", max: "2027-12-07" });
  });
});

describe("calendar months", () => {
  it("monthOf and addMonths cross years", () => {
    expect(monthOf("2026-12-07")).toBe("2026-12");
    expect(addMonths("2026-12", 1)).toBe("2027-01");
    expect(addMonths("2027-01", -1)).toBe("2026-12");
    expect(addMonths("2026-12", 12)).toBe("2027-12");
    expect(() => monthOf("2026-13-01")).toThrow(RangeError);
    expect(() => addMonths("2026-13", 1)).toThrow(RangeError);
  });

  it("weeks start on Monday; empty cells are null", () => {
    // 1 December 2026 is a Tuesday; 31 December a Thursday.
    const weeks = monthWeeks("2026-12");
    expect(weeks).toHaveLength(5);
    expect(weeks[0]).toEqual([null, "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05", "2026-12-06"]);
    expect(weeks[4]).toEqual(["2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31", null, null, null]);
    for (const week of weeks) expect(week).toHaveLength(7);
  });

  it("a month starting on Monday has no leading gap; February 2028 has 29 days", () => {
    expect(monthWeeks("2027-03")[0]?.[0]).toBe("2027-03-01"); // a Monday
    const february = monthWeeks("2028-02").flat().filter((day) => day !== null);
    expect(february).toHaveLength(29);
    expect(february.at(-1)).toBe("2028-02-29");
  });

  it("a month starting on Sunday has six leading gaps", () => {
    expect(monthWeeks("2026-11")[0]).toEqual([null, null, null, null, null, null, "2026-11-01"]);
  });
});
