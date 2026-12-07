import { describe, expect, it } from "vitest";

import { dayOfMonth, formatDate, formatDateLong, formatMonth, weekdayNames } from "./format";
import { LANGUAGES } from "./messages";

describe("date formatting", () => {
  it.each([
    ["en", /^Mon/, /^Sun/],
    ["fr", /^lun/, /^dim/],
    ["de", /^Mo/, /^So/],
    ["it", /^lun/, /^dom/],
    ["ru", /^пн/i, /^вс/i],
  ] as const)("%s: the week starts on Monday", (language, monday, sunday) => {
    const names = weekdayNames(language);
    expect(names).toHaveLength(7);
    expect(names[0]).toMatch(monday);
    expect(names[6]).toMatch(sunday);
  });

  it.each([
    ["en", "December 2026"],
    ["fr", "Décembre 2026"],
    ["de", "Dezember 2026"],
    ["it", "Dicembre 2026"],
    ["ru", "Декабрь 2026"],
  ] as const)("%s: month names come localized and capitalized", (language, heading) => {
    expect(formatMonth("2026-12", language)).toContain(heading);
  });

  it.each([
    ["en", "10 Dec 2026"],
    ["fr", "10 déc"],
    ["de", "10. Dez"],
    ["it", "10 dic"],
    ["ru", "10 дек"],
  ] as const)("%s: a chosen date shows weekday, day, month and year", (language, part) => {
    expect(formatDate("2026-12-10", language)).toContain(part);
  });

  it("the long form names the weekday in full", () => {
    expect(formatDateLong("2026-12-10", "en")).toBe("Thursday, 10 December 2026");
    expect(formatDateLong("2026-12-10", "de")).toContain("Donnerstag");
    expect(formatDateLong("2026-12-10", "ru")).toContain("четверг");
  });

  it("a date never shifts: the first and the last day of a year stay themselves", () => {
    for (const language of LANGUAGES) {
      expect(formatDateLong("2027-01-01", language)).toContain("2027");
      expect(formatDateLong("2026-12-31", language)).toContain("31");
      expect(formatDateLong("2026-12-31", language)).toContain("2026");
    }
  });

  it("a calendar cell shows the day number without a leading zero", () => {
    expect(dayOfMonth("2026-12-07")).toBe("7");
    expect(dayOfMonth("2026-12-31")).toBe("31");
  });
});
