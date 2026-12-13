import { describe, expect, it } from "vitest";

import { dayOfMonth, formatChf, formatDate, formatDateLong, formatMonth, pluralForm, weekdayNames } from "./format";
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

describe("CHF amounts", () => {
  /** Intl's spaces (no-break, narrow no-break) as plain spaces, to compare. */
  const plain = (text: string | null) => (text ?? "").replace(/[\u00a0\u202f]/g, " ");

  it.each([
    ["en", "59", "CHF 59.00"],
    ["en", "64.5", "CHF 64.50"],
    ["en", "9999.99", "CHF 9,999.99"],
    ["en", "10000", "CHF 10,000.00"],
    ["de", "9999.99", "CHF 9’999.99"],
    ["fr", "64.5", "64,50 CHF"],
    ["it", "10000", "CHF 10’000.00"],
    ["ru", "9999.99", "9 999,99 CHF"],
  ] as const)("%s %s → %s (the locale's separators)", (language, amount, expected) => {
    const text = plain(formatChf(amount, language));
    // The group sign of the Swiss locales differs between ICU versions (' or ’);
    // the digits, the decimal sign and the place of CHF do not.
    expect(text.replace(/['’]/g, "’")).toBe(expected.replace(/['’]/g, "’"));
  });

  it.each(LANGUAGES)("%s: always shows CHF and keeps every digit", (language) => {
    for (const amount of ["59", "64.5", "9999.99", "10000", "0.05"]) {
      const text = formatChf(amount, language) ?? "";
      expect(text).toContain("CHF");
      const [whole = "", fraction = ""] = amount.split(".");
      const digits = whole + fraction.padEnd(2, "0");
      expect(text.replace(/\D/g, ""), amount).toBe(digits);
    }
  });

  it("never rounds and never goes through a float", () => {
    // 0.1 + 0.2 style errors and long fractions: the digits stay exactly as sent.
    expect(plain(formatChf("0.30", "en"))).toBe("CHF 0.30");
    expect(plain(formatChf("64.123456789", "en"))).toBe("CHF 64.123456789");
    expect(plain(formatChf("9999.999", "en"))).toBe("CHF 9,999.999");
    expect(plain(formatChf("123456789012345.67", "en"))).toBe("CHF 123,456,789,012,345.67");
  });

  it.each(["", "abc", "-5", "1e3", "1.", ".5", " 59", "59 ", "1,5", "NaN", "Infinity", "1234567890123456"])(
    "%j is not formatted",
    (amount) => {
      expect(formatChf(amount, "en")).toBeNull();
    },
  );
});

describe("plural forms", () => {
  it.each([
    ["ru", 1, "one"],
    ["ru", 2, "few"],
    ["ru", 4, "few"],
    ["ru", 5, "many"],
    ["ru", 11, "many"],
    ["ru", 21, "one"],
    ["ru", 22, "few"],
    ["en", 1, "one"],
    ["en", 2, "other"],
    ["de", 1, "one"],
    ["de", 3, "other"],
    ["fr", 1, "one"],
    ["fr", 2, "other"],
    ["it", 1, "one"],
    ["it", 2, "other"],
  ] as const)("%s %i → %s", (language, count, form) => {
    expect(pluralForm(count, language)).toBe(form);
  });

  it.each(LANGUAGES)("%s: always one of the forms the texts have", (language) => {
    for (let count = 0; count <= 1000; count += 1) {
      expect(["one", "few", "many", "other"]).toContain(pluralForm(count, language));
    }
  });
});
