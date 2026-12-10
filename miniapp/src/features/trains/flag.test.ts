import { describe, expect, it } from "vitest";

import { TRAINS_ENABLED, trainsEnabledFrom } from "./flag";

describe("VITE_TRAINS_ENABLED", () => {
  it.each([undefined, null, "", "false", "0", "1", "yes", "TRUE", "True", " true", "true "])(
    "%j keeps the train search off",
    (value) => {
      expect(trainsEnabledFrom(value)).toBe(false);
    },
  );

  it('only the exact text "true" turns it on', () => {
    expect(trainsEnabledFrom("true")).toBe(true);
  });

  it("is off in this build: the variable is not set", () => {
    expect(import.meta.env.VITE_TRAINS_ENABLED).toBeUndefined();
    expect(TRAINS_ENABLED).toBe(false);
  });
});
