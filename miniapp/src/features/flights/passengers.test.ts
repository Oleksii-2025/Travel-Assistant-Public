import { describe, expect, it } from "vitest";

import {
  DEFAULT_PASSENGERS,
  MAX_PASSENGERS,
  MIN_ADULTS,
  PASSENGER_CATEGORIES,
  canStep,
  checkPassengers,
  countProblem,
  type Passengers,
} from "./passengers";
import { initialSearchState, searchReducer } from "./searchForm";
import { checkPassengers as validationCheck } from "./validation";

const p = (adults: number, children: number, infants: number): Passengers => ({ adults, children, infants });

describe("passenger rules", () => {
  it("the project's limits", () => {
    expect(MAX_PASSENGERS).toBe(9);
    expect(MIN_ADULTS).toBe(1);
    expect(checkPassengers(DEFAULT_PASSENGERS)).toBeNull();
  });

  it("validation uses the very same rules", () => {
    expect(validationCheck).toBe(checkPassengers);
  });

  it.each([
    ["1 adult", p(1, 0, 0), null],
    ["9 in all", p(4, 1, 4), null],
    ["10 in all", p(4, 2, 4), "too_many_passengers"],
    ["no adult", p(0, 2, 0), "adults_min"],
    ["infants = adults", p(2, 0, 2), null],
    ["infants > adults", p(2, 0, 3), "infants_exceed_adults"],
    ["a negative count", p(1, -1, 0), "invalid_count"],
  ] as const)("%s", (_, passengers, problem) => {
    expect(checkPassengers(passengers)).toBe(problem);
  });

  describe("buttons", () => {
    it("with one adult: no '−' for adults, children or infants; every '+' is available", () => {
      const one = p(1, 0, 0);
      for (const category of PASSENGER_CATEGORIES) expect(canStep(one, category, -1)).toBe(false);
      expect(countProblem(one, "adults", 0)).toBe("adults_min");
      for (const category of PASSENGER_CATEGORIES) expect(canStep(one, category, 1)).toBe(true);
    });

    it("at 9 passengers no '+' is available", () => {
      const nine = p(3, 3, 3);
      for (const category of PASSENGER_CATEGORIES) expect(canStep(nine, category, 1)).toBe(false);
      expect(canStep(nine, "children", -1)).toBe(true);
    });

    it("with as many infants as adults: no '+' for infants and no '−' for adults", () => {
      const equal = p(2, 0, 2);
      expect(canStep(equal, "infants", 1)).toBe(false);
      expect(canStep(equal, "adults", -1)).toBe(false);
      expect(canStep(equal, "infants", -1)).toBe(true);
      expect(canStep(equal, "adults", 1)).toBe(true);
    });
  });

  it("the reducer accepts exactly the counts the buttons allow", () => {
    // Every reachable step from every valid composition: reducer and buttons agree.
    for (let adults = 1; adults <= 9; adults += 1) {
      for (let children = 0; adults + children <= 9; children += 1) {
        for (let infants = 0; infants <= adults && adults + children + infants <= 9; infants += 1) {
          const state = initialSearchState();
          const start = { ...state, form: { ...state.form, passengers: p(adults, children, infants) } };
          for (const category of PASSENGER_CATEGORIES) {
            for (const step of [1, -1] as const) {
              const next = searchReducer(start, {
                type: "set_passengers",
                category,
                count: start.form.passengers[category] + step,
              });
              expect(next !== start).toBe(canStep(start.form.passengers, category, step));
            }
          }
        }
      }
    }
  });
});
