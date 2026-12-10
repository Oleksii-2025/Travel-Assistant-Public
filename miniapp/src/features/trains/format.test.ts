import { describe, expect, it } from "vitest";

import { dayShift, differs, durationParts, formatClock, zurichDay, zurichTimeNow } from "./format";

describe("train times", () => {
  it("shows instants in Zurich time with the 24-hour clock, whatever the offset sent", () => {
    expect(formatClock("2026-12-07T13:02:00+01:00", "en")).toBe("13:02");
    expect(formatClock("2026-12-07T12:02:00Z", "de")).toBe("13:02");
    expect(formatClock("2026-07-07T13:02:00+02:00", "fr")).toBe("13:02");
    expect(formatClock("2026-12-07T00:05:00+01:00", "ru")).toBe("00:05");
  });

  it("finds the Zurich day and day changes", () => {
    expect(zurichDay("2026-12-07T23:30:00Z")).toBe("2026-12-08");
    expect(dayShift("2026-12-07T23:32:00+01:00", "2026-12-08T00:58:00+01:00")).toBe(1);
    expect(dayShift("2026-12-07T13:02:00+01:00", "2026-12-07T13:58:00+01:00")).toBe(0);
  });

  it("reads the current time in Zurich", () => {
    expect(zurichTimeNow(Date.parse("2026-12-07T10:00:00Z"))).toBe("11:00");
    expect(zurichTimeNow(Date.parse("2026-07-07T10:00:00Z"))).toBe("12:00");
  });

  it("splits durations into hours and minutes", () => {
    expect(durationParts(3360)).toEqual({ hours: 0, minutes: 56 });
    expect(durationParts(5160)).toEqual({ hours: 1, minutes: 26 });
    expect(durationParts(-5)).toEqual({ hours: 0, minutes: 0 });
  });

  it("an estimate counts only when it differs by a minute or more", () => {
    expect(differs("2026-12-07T13:02:00+01:00", null)).toBe(false);
    expect(differs("2026-12-07T13:02:00+01:00", "2026-12-07T12:02:00Z")).toBe(false);
    expect(differs("2026-12-07T13:02:00+01:00", "2026-12-07T13:04:00+01:00")).toBe(true);
  });
});
