/**
 * The form → POST /api/v1/flights/observations, and the display helpers.
 */
import { describe, expect, it } from "vitest";

import { PAR, ZRH } from "../../test/fakeBackend";
import {
  clockTime,
  dayShift,
  durationParts,
  observationRequest,
  observationsEnabledFrom,
  offsetLabel,
  sameObservationRequest,
} from "./observations";
import { initialSearchState, type SearchForm } from "./searchForm";

function form(changes: Partial<SearchForm>): SearchForm {
  return {
    ...initialSearchState().form,
    swissAirport: ZRH,
    otherPlace: PAR,
    departureDate: "2027-01-23",
    ...changes,
  };
}

describe("the switch", () => {
  it.each([
    ["true", true],
    ["TRUE", false],
    ["1", false],
    ["", false],
    [undefined, false],
  ])("%s → %s", (value, expected) => {
    expect(observationsEnabledFrom(value)).toBe(expected);
  });
});

describe("observationRequest", () => {
  it("one way: exactly four fields, no return date", () => {
    expect(observationRequest(form({}))).toEqual({
      origin: "ZRH",
      destination: "PAR",
      depart_date: "2027-01-23",
      return_date: null,
    });
  });

  it("a round trip carries its return date", () => {
    expect(observationRequest(form({ tripType: "round_trip", returnDate: "2027-01-24" }))).toEqual({
      origin: "ZRH",
      destination: "PAR",
      depart_date: "2027-01-23",
      return_date: "2027-01-24",
    });
  });

  it("the direction decides origin and destination", () => {
    const request = observationRequest(form({ direction: "to_switzerland" }));
    expect([request?.origin, request?.destination]).toEqual(["PAR", "ZRH"]);
  });

  it.each([
    ["business", { cabin: "business" as const }],
    ["no date", { departureDate: null }],
    ["no place", { otherPlace: null }],
    ["round trip without return", { tripType: "round_trip" as const, returnDate: null }],
  ])("no request: %s", (_, changes) => {
    expect(observationRequest(form(changes))).toBeNull();
  });

  it("passengers are not part of the request", () => {
    const a = observationRequest(form({}));
    const b = observationRequest(form({ passengers: { adults: 3, children: 1, infants: 0 } }));
    expect(sameObservationRequest(a, b)).toBe(true);
    expect(sameObservationRequest(a, null)).toBe(false);
    expect(sameObservationRequest(null, null)).toBe(true);
  });
});

describe("airport times", () => {
  const depart = { local: "2027-01-23T22:40", utc_offset_minutes: 60 };
  const arrive = { local: "2027-01-24T06:05", utc_offset_minutes: 330 };

  it("are shown on the airport's own clock, never converted", () => {
    expect(clockTime(depart)).toBe("22:40");
    expect(clockTime(arrive)).toBe("06:05");
  });

  it("an arrival on a later local day is +1", () => {
    expect(dayShift(depart, arrive)).toBe(1);
    expect(dayShift(depart, depart)).toBe(0);
  });

  it.each([
    [60, "UTC+1"],
    [0, "UTC"],
    [-180, "UTC\u22123"],
    [330, "UTC+5:30"],
  ])("offset %s → %s", (minutes, label) => {
    expect(offsetLabel({ local: "2027-01-23T07:00", utc_offset_minutes: minutes })).toBe(label);
  });

  it("durations in hours and minutes", () => {
    expect(durationParts(105)).toEqual({ hours: 1, minutes: 45 });
    expect(durationParts(45)).toEqual({ hours: 0, minutes: 45 });
  });
});
