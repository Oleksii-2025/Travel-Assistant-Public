import { describe, expect, it } from "vitest";

import { CDG, PAR, ZRH } from "../../test/fakeBackend";
import { MAX_DEPARTURE_DAYS_AHEAD } from "./dates";
import {
  LINK_DAYS_AHEAD,
  PARTNER_LINKS_ENABLED,
  isSameDayReturn,
  partnerLinkBlock,
  partnerLinkRequest,
  partnerLinksEnabledFrom,
  samePartnerRequest,
} from "./partnerLink";
import { initialSearchState, type SearchForm } from "./searchForm";

function form(changes: Partial<SearchForm> = {}): SearchForm {
  return {
    ...initialSearchState().form,
    swissAirport: ZRH,
    otherPlace: PAR,
    departureDate: "2027-02-14",
    ...changes,
  };
}

describe("VITE_PARTNER_LINKS_ENABLED", () => {
  it.each([undefined, null, "", "false", "0", "1", "yes", "on", "TRUE", "True", " true", "true ", true])(
    "%j keeps the partner link off",
    (value) => {
      expect(partnerLinksEnabledFrom(value)).toBe(false);
    },
  );

  it('only the exact text "true" turns it on', () => {
    expect(partnerLinksEnabledFrom("true")).toBe(true);
  });

  it("is off in this build: the variable is not set", () => {
    expect(import.meta.env.VITE_PARTNER_LINKS_ENABLED).toBeUndefined();
    expect(PARTNER_LINKS_ENABLED).toBe(false);
  });
});

describe("partnerLinkRequest", () => {
  it("takes exactly the eight fields of the form, from Switzerland", () => {
    expect(partnerLinkRequest(form())).toEqual({
      origin: "ZRH",
      destination: "PAR",
      depart_date: "2027-02-14",
      return_date: null,
      cabin: "economy",
      adults: 1,
      children: 0,
      infants: 0,
    });
  });

  it("follows the direction, the return date, the cabin and the passengers", () => {
    const request = partnerLinkRequest(
      form({
        direction: "to_switzerland",
        otherPlace: CDG,
        tripType: "round_trip",
        returnDate: "2027-02-20",
        cabin: "business",
        passengers: { adults: 2, children: 1, infants: 1 },
      }),
    );
    expect(request).toEqual({
      origin: "CDG",
      destination: "ZRH",
      depart_date: "2027-02-14",
      return_date: "2027-02-20",
      cabin: "business",
      adults: 2,
      children: 1,
      infants: 1,
    });
    // Never a source, a label, a host or a URL.
    expect(Object.keys(request ?? {}).sort()).toEqual(
      ["adults", "cabin", "children", "depart_date", "destination", "infants", "origin", "return_date"].sort(),
    );
  });

  it("is null while the route or a date is missing", () => {
    expect(partnerLinkRequest(form({ swissAirport: null }))).toBeNull();
    expect(partnerLinkRequest(form({ otherPlace: null }))).toBeNull();
    expect(partnerLinkRequest(form({ departureDate: null }))).toBeNull();
    expect(partnerLinkRequest(form({ tripType: "round_trip", returnDate: null }))).toBeNull();
  });

  it("drops a return date of a one-way trip", () => {
    expect(partnerLinkRequest(form({ returnDate: "2027-02-20" }))?.return_date).toBeNull();
  });
});

describe("samePartnerRequest", () => {
  const base = partnerLinkRequest(form());

  it("compares every field", () => {
    expect(samePartnerRequest(base, partnerLinkRequest(form()))).toBe(true);
    for (const change of [
      { otherPlace: CDG },
      { departureDate: "2027-02-15" as const },
      { cabin: "business" as const },
      { passengers: { adults: 2, children: 0, infants: 0 } },
      { passengers: { adults: 1, children: 1, infants: 0 } },
      { passengers: { adults: 1, children: 0, infants: 1 } },
      { tripType: "round_trip" as const, returnDate: "2027-02-20" as const },
    ]) {
      expect(samePartnerRequest(base, partnerLinkRequest(form(change))), JSON.stringify(change)).toBe(false);
    }
  });

  it("null only equals null", () => {
    expect(samePartnerRequest(null, null)).toBe(true);
    expect(samePartnerRequest(base, null)).toBe(false);
    expect(samePartnerRequest(null, base)).toBe(false);
  });
});

describe("partnerLinkBlock", () => {
  const TODAY = "2026-12-07";

  it("the link window is one day shorter than the form's (search_url.MAX_DAYS_AHEAD = 364)", () => {
    expect(MAX_DEPARTURE_DAYS_AHEAD).toBe(365);
    expect(LINK_DAYS_AHEAD).toBe(364);
  });

  it.each([
    ["today", { departureDate: TODAY }, null],
    ["today + 364", { departureDate: "2027-12-06" }, null],
    ["today + 365 (same DDMM as today)", { departureDate: "2027-12-07" }, "horizon"],
    [
      "a return on today + 365",
      { tripType: "round_trip", departureDate: "2027-12-01", returnDate: "2027-12-07" },
      "horizon",
    ],
    [
      "a return on today + 364",
      { tripType: "round_trip", departureDate: "2027-12-01", returnDate: "2027-12-06" },
      null,
    ],
    ["a same-day return", { tripType: "round_trip", departureDate: "2027-01-10", returnDate: "2027-01-10" }, "same_day"],
    [
      "a one-way trip ignores a return date left over",
      { tripType: "one_way", departureDate: "2027-01-10", returnDate: "2027-12-07" },
      null,
    ],
  ] as const)("%s", (_name, changes, expected) => {
    expect(partnerLinkBlock(form(changes as Partial<SearchForm>), TODAY)).toBe(expected);
  });

  it("a same-day return is never asked for", () => {
    const sameDay = form({ tripType: "round_trip", departureDate: "2027-01-10", returnDate: "2027-01-10" });
    expect(isSameDayReturn(sameDay)).toBe(true);
    expect(partnerLinkRequest(sameDay)).toBeNull();
  });
});
