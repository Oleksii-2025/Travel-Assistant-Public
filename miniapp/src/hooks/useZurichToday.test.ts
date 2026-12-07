import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useZurichToday } from "./useZurichToday";

const at = (iso: string) => Date.parse(iso);
const HOUR = 3_600_000;

/** The hook with a clock the test moves; timers are fake and advanced by hand. */
function renderToday(start: string) {
  const clock = { now: at(start) };
  const now = () => clock.now;
  const hook = renderHook(() => useZurichToday(now));
  /** Moves the clock and the fake timers forward together. */
  const pass = (ms: number) =>
    act(() => {
      clock.now += ms;
      vi.advanceTimersByTime(ms);
    });
  return { ...hook, clock, pass };
}

describe("useZurichToday", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  });

  afterEach(() => {
    vi.clearAllTimers();
    vi.useRealTimers();
  });

  it("moves to the new day at 00:00:00 in Zurich, not a millisecond earlier", () => {
    const { result, pass } = renderToday("2026-12-07T22:59:59Z"); // 23:59:59 in Zurich
    expect(result.current).toBe("2026-12-07");
    expect(vi.getTimerCount()).toBe(1);

    pass(999);
    expect(result.current).toBe("2026-12-07");
    pass(1);
    expect(result.current).toBe("2026-12-08");
    // The next midnight is planned at once.
    expect(vi.getTimerCount()).toBe(1);
  });

  it.each([
    // [start, hours until the next change of day — never a fixed 24]
    ["2027-03-27T23:00:00Z", 23], // 28 March 2027: spring change, a 23-hour day
    ["2026-10-24T22:00:00Z", 25], // 25 October 2026: autumn change, a 25-hour day
    ["2027-01-14T23:00:00Z", 24], // an ordinary day
  ])("from the midnight at %s the next day comes after %i hours", (start, hours) => {
    const { result, pass } = renderToday(start);
    const first = result.current;

    pass(hours * HOUR - 1);
    expect(result.current).toBe(first);
    pass(1);
    expect(result.current).not.toBe(first);
  });

  it("a timer that fires early (the clock still before midnight) is set again, without a new day", () => {
    const { result, clock } = renderToday("2026-12-07T22:59:59Z");

    // The timer fires but the clock has not moved: still 7 December.
    act(() => vi.advanceTimersByTime(1000));
    expect(result.current).toBe("2026-12-07");
    expect(vi.getTimerCount()).toBe(1);

    clock.now += 1000;
    act(() => vi.advanceTimersByTime(1000));
    expect(result.current).toBe("2026-12-08");
  });

  it("clears its timer on unmount and updates nothing afterwards", () => {
    const errors = vi.spyOn(console, "error");
    const { unmount, clock } = renderToday("2026-12-07T22:59:00Z");
    expect(vi.getTimerCount()).toBe(1);

    unmount();
    expect(vi.getTimerCount()).toBe(0);
    clock.now += 48 * HOUR;
    act(() => vi.advanceTimersByTime(48 * HOUR));
    expect(vi.getTimerCount()).toBe(0);
    expect(errors).not.toHaveBeenCalled();
  });

  it("uses only setTimeout: no interval keeps running", () => {
    const interval = vi.spyOn(globalThis, "setInterval");
    renderToday("2026-12-07T10:00:00Z");
    expect(interval).not.toHaveBeenCalled();
  });
});
