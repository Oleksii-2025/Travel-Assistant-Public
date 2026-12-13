import { describe, expect, it } from "vitest";

import { FLIGHTS_ENABLED, flightsEnabledFrom } from "./flag";

describe("VITE_FLIGHTS_ENABLED", () => {
  it.each([undefined, null, "", "false", "0", "1", "yes", "on", "TRUE", "True", " true", "true ", true])(
    "%j keeps the flight estimates off",
    (value) => {
      expect(flightsEnabledFrom(value)).toBe(false);
    },
  );

  it('only the exact text "true" turns it on', () => {
    expect(flightsEnabledFrom("true")).toBe(true);
  });

  it("is off in this build: the variable is not set", () => {
    expect(import.meta.env.VITE_FLIGHTS_ENABLED).toBeUndefined();
    expect(FLIGHTS_ENABLED).toBe(false);
  });
});
