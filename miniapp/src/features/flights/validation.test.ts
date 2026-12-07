import { describe, expect, it } from "vitest";

import { BSL, CDG, GVA, PAR, SWISS_DEPARTURES, ZRH } from "../../test/fakeBackend";
import { swissCodes } from "./places";
import { initialSearchForm, type Cabin, type SearchForm } from "./searchForm";
import { MAX_PASSENGERS, checkPassengers, validateSearchForm } from "./validation";

const context = { today: "2026-12-07", swiss: swissCodes(SWISS_DEPARTURES) };

function form(changes: Partial<SearchForm> = {}): SearchForm {
  return {
    ...initialSearchForm(),
    swissAirport: GVA,
    otherPlace: PAR,
    departureDate: "2027-01-10",
    ...changes,
  };
}

describe("search form validation", () => {
  it("a complete one-way form is valid", () => {
    expect(validateSearchForm(form(), context)).toEqual({ valid: true, errors: {} });
  });

  it("the empty form needs both places and the departure date", () => {
    const result = validateSearchForm(initialSearchForm(), context);

    expect(result.valid).toBe(false);
    expect(result.errors).toEqual({
      swissAirport: "required",
      otherPlace: "required",
      departureDate: "required",
    });
  });

  it("the Swiss side must be a Swiss departure airport of the backend's list", () => {
    expect(validateSearchForm(form({ swissAirport: PAR, otherPlace: CDG }), context).errors.swissAirport).toBe(
      "not_swiss_airport",
    );
    expect(validateSearchForm(form({ swissAirport: BSL }), context).valid).toBe(true);
  });

  it("GVA → ZRH is valid, in both directions", () => {
    expect(validateSearchForm(form({ otherPlace: ZRH }), context).valid).toBe(true);
    expect(validateSearchForm(form({ otherPlace: ZRH, direction: "to_switzerland" }), context).valid).toBe(true);
  });

  it("the other place must not be the Swiss airport itself", () => {
    expect(validateSearchForm(form({ otherPlace: GVA }), context).errors).toEqual({
      otherPlace: "same_place",
    });
  });

  it("checks the departure date in Zurich time: past and beyond 365 days are rejected", () => {
    expect(validateSearchForm(form({ departureDate: "2026-12-06" }), context).errors.departureDate).toBe(
      "date_in_past",
    );
    expect(validateSearchForm(form({ departureDate: "2027-12-07" }), context).valid).toBe(true);
    expect(validateSearchForm(form({ departureDate: "2027-12-08" }), context).errors.departureDate).toBe(
      "beyond_horizon",
    );
  });

  describe("round trip", () => {
    it("needs a return date", () => {
      expect(validateSearchForm(form({ tripType: "round_trip" }), context).errors).toEqual({
        returnDate: "required",
      });
    });

    it("allows a return on the departure day", () => {
      const result = validateSearchForm(form({ tripType: "round_trip", returnDate: "2027-01-10" }), context);
      expect(result.valid).toBe(true);
    });

    it("rejects a return before the departure", () => {
      const result = validateSearchForm(form({ tripType: "round_trip", returnDate: "2027-01-09" }), context);
      expect(result.errors).toEqual({ returnDate: "return_before_departure" });
    });

    it("a return date kept from a round trip is ignored for a one-way trip", () => {
      expect(validateSearchForm(form({ tripType: "one_way", returnDate: "2027-01-01" }), context).valid).toBe(true);
    });
  });

  it("reports an unknown cabin", () => {
    expect(validateSearchForm(form({ cabin: "first" as Cabin }), context).errors).toEqual({
      cabin: "invalid_cabin",
    });
  });

  it("reports every problem at once, one per field", () => {
    const result = validateSearchForm(
      form({
        otherPlace: GVA,
        departureDate: "2026-01-01",
        tripType: "round_trip",
        returnDate: null,
        passengers: { adults: 0, children: 0, infants: 0 },
      }),
      context,
    );
    expect(result.errors).toEqual({
      otherPlace: "same_place",
      departureDate: "date_in_past",
      returnDate: "required",
      passengers: "adults_min",
    });
  });
});

describe("passengers", () => {
  it("one adult is the default and valid", () => {
    expect(checkPassengers(initialSearchForm().passengers)).toBeNull();
  });

  it("needs at least one adult", () => {
    expect(checkPassengers({ adults: 0, children: 2, infants: 0 })).toBe("adults_min");
  });

  it("allows at most 9 passengers in all, infants included", () => {
    expect(MAX_PASSENGERS).toBe(9);
    expect(checkPassengers({ adults: 9, children: 0, infants: 0 })).toBeNull();
    expect(checkPassengers({ adults: 4, children: 3, infants: 2 })).toBeNull();
    expect(checkPassengers({ adults: 10, children: 0, infants: 0 })).toBe("too_many_passengers");
    expect(checkPassengers({ adults: 4, children: 3, infants: 3 })).toBe("too_many_passengers");
  });

  it("allows no more infants than adults", () => {
    expect(checkPassengers({ adults: 2, children: 0, infants: 2 })).toBeNull();
    expect(checkPassengers({ adults: 1, children: 0, infants: 2 })).toBe("infants_exceed_adults");
  });

  it.each([
    { adults: 1.5, children: 0, infants: 0 },
    { adults: 1, children: -1, infants: 0 },
    { adults: 1, children: 0, infants: Number.NaN },
  ])("rejects a count that is not a whole number %#", (passengers) => {
    expect(checkPassengers(passengers)).toBe("invalid_count");
  });
});
