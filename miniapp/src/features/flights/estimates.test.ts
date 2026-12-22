import { describe, expect, it } from "vitest";

import type { FlightEstimates } from "../../api/types";
import { CDG, GVA, PAR, ZRH, shownDay } from "../../test/fakeBackend";
import { todayInZurich } from "./dates";
import {
  estimateRequest,
  isFlightsSwitchedOff,
  sameRequest,
  unsupportedMode,
  visibleEstimates,
} from "./estimates";
import { initialSearchForm, type SearchForm } from "./searchForm";

function form(changes: Partial<SearchForm> = {}): SearchForm {
  return { ...initialSearchForm(), swissAirport: ZRH, otherPlace: PAR, departureDate: "2027-02-14", ...changes };
}

describe("unsupportedMode", () => {
  it.each([
    ["economy", "one_way", null],
    ["business", "one_way", "cabin"],
    ["economy", "round_trip", "trip_type"],
    ["business", "round_trip", "both"],
  ] as const)("%s %s → %s", (cabin, tripType, expected) => {
    expect(unsupportedMode({ cabin, tripType })).toBe(expected);
  });
});

describe("estimateRequest", () => {
  it("from Switzerland: exactly the five fields, the places' own codes", () => {
    const request = estimateRequest(form({ passengers: { adults: 3, children: 2, infants: 1 }, returnDate: "2027-02-20" }));
    expect(request).toEqual({
      origin: "ZRH",
      destination: "PAR",
      selected_date: "2027-02-14",
      cabin: "economy",
      one_way: true,
    });
    expect(Object.keys(request ?? {}).sort()).toEqual(["cabin", "destination", "one_way", "origin", "selected_date"]);
  });

  it("to Switzerland: the other place is the origin", () => {
    expect(estimateRequest(form({ direction: "to_switzerland", swissAirport: GVA, otherPlace: CDG }))).toMatchObject({
      origin: "CDG",
      destination: "GVA",
    });
  });

  it.each([
    ["no Swiss airport", { swissAirport: null }],
    ["no other place", { otherPlace: null }],
    ["no date", { departureDate: null }],
    ["business", { cabin: "business" }],
    ["a round trip", { tripType: "round_trip", returnDate: "2027-02-20" }],
  ] as const)("none with %s", (_name, changes) => {
    expect(estimateRequest(form(changes as Partial<SearchForm>))).toBeNull();
  });
});

describe("sameRequest", () => {
  const request = estimateRequest(form());
  it("compares every field", () => {
    expect(sameRequest(request, estimateRequest(form()))).toBe(true);
    expect(sameRequest(request, estimateRequest(form({ departureDate: "2027-02-15" })))).toBe(false);
    expect(sameRequest(request, estimateRequest(form({ swissAirport: GVA })))).toBe(false);
    expect(sameRequest(request, estimateRequest(form({ direction: "to_switzerland" })))).toBe(false);
    expect(sameRequest(request, null)).toBe(false);
    expect(sameRequest(null, null)).toBe(true);
  });
});

describe("isFlightsSwitchedOff", () => {
  it("only a 503 that is not retryable", () => {
    expect(isFlightsSwitchedOff(503, false)).toBe(true);
    expect(isFlightsSwitchedOff(503, true)).toBe(false);
    expect(isFlightsSwitchedOff(502, false)).toBe(false);
    expect(isFlightsSwitchedOff(null, false)).toBe(false);
  });
});

describe("visibleEstimates", () => {
  const TODAY = "2026-12-13";
  const day = (depart_date: string, amount = "64.5") => shownDay(depart_date, amount, 0);
  function answer(selected: string, others: string[]): FlightEstimates {
    return {
      price_kind: "cached_estimate",
      currency: "CHF",
      selected_date: selected,
      unsupported_reason: null,
      amounts_shown: true,
      selected: day(selected, "59"),
      other_dates: others.map((date) => day(date)),
    };
  }
  const others = (result: FlightEstimates) => result.other_dates.map((d) => d.depart_date);

  it("drops past days, keeps today and the days after it, in their order", () => {
    const result = visibleEstimates(answer("2026-12-20", ["2026-12-05", "2026-12-12", "2026-12-13", "2026-12-14", "2026-12-25"]), TODAY);
    expect(others(result)).toEqual(["2026-12-13", "2026-12-14", "2026-12-25"]);
  });

  it("keeps today + 365 days and drops today + 366 days", () => {
    const result = visibleEstimates(answer("2027-12-10", ["2027-12-01", "2027-12-13", "2027-12-14", "2027-12-31"]), TODAY);
    expect(others(result)).toEqual(["2027-12-01", "2027-12-13"]);
  });

  it("never touches the selected estimate or the amounts", () => {
    const input = answer("2026-12-20", ["2026-12-01", "2026-12-21"]);
    const result = visibleEstimates(input, TODAY);
    expect(result.selected).toEqual(input.selected);
    expect(result.selected_date).toBe("2026-12-20");
    expect(result.other_dates).toEqual([day("2026-12-21")]);
  });

  it("may leave no other day at all", () => {
    const result = visibleEstimates(answer("2026-12-20", ["2026-12-01", "2026-12-02"]), TODAY);
    expect(result.other_dates).toEqual([]);
    expect(result.selected).not.toBeNull();
  });

  it("returns the answer itself when nothing is outside the window", () => {
    const input = answer("2026-12-20", ["2026-12-13", "2026-12-31"]);
    expect(visibleEstimates(input, TODAY)).toBe(input);
  });

  it("works on Zurich's day, not the device's or UTC's", () => {
    // 2026-12-12 23:30 UTC is already the 13th in Zurich: the 12th is past there.
    const today = todayInZurich(Date.parse("2026-12-12T23:30:00Z"));
    expect(today).toBe("2026-12-13");
    const result = visibleEstimates(answer("2026-12-20", ["2026-12-12", "2026-12-13"]), today);
    expect(others(result)).toEqual(["2026-12-13"]);
  });
});
