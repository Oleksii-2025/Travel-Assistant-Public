import { describe, expect, it } from "vitest";

import type { Place } from "../../api/types";
import { BSL, CDG, GVA, ORY, PAR, SWISS_DEPARTURES, ZRH } from "../../test/fakeBackend";
import {
  homeSwissAirport,
  isAllowedRoute,
  isSamePlace,
  isSwissAirport,
  routeProblem,
  swissCodes,
} from "./places";

const swiss = swissCodes(SWISS_DEPARTURES);

const LON: Place = { ...PAR, code: "LON", name: "London", display_name: "London (LON)", country: "GB", airports: ["LHR"] };
const LHR: Place = { ...CDG, code: "LHR", name: "Heathrow", display_name: "Heathrow (LHR)", country: "GB", city_code: "LON" };
const BRN: Place = { ...GVA, code: "BRN", name: "Bern Airport", display_name: "Bern Airport (BRN)" };

describe("Swiss departure airports", () => {
  it.each([ZRH, GVA, BSL])("$code is Swiss", (place) => {
    expect(isSwissAirport(place, swiss)).toBe(true);
  });

  it("BSL is Swiss although its country is FR", () => {
    expect(BSL.country).toBe("FR");
    expect(isSwissAirport(BSL, swiss)).toBe(true);
  });

  it("the country is not the criterion: a CH airport outside the list is not offered", () => {
    expect(BRN.country).toBe("CH");
    expect(isSwissAirport(BRN, swiss)).toBe(false);
  });

  it.each([PAR, CDG, ORY])("$code is not Swiss", (place) => {
    expect(isSwissAirport(place, swiss)).toBe(false);
  });

  it("the list comes only from the backend's answer", () => {
    expect([...swissCodes([ZRH])]).toEqual(["ZRH"]);
    expect(isSwissAirport(GVA, swissCodes([ZRH]))).toBe(false);
    expect(swissCodes([]).size).toBe(0);
  });

  it("a city with a listed code is never a Swiss airport", () => {
    const city: Place = { ...PAR, code: "ZRH", kind: "city", airports: ["ZRH"] };
    expect(isSwissAirport(city, swiss)).toBe(false);
    expect(swissCodes([city]).size).toBe(0);
  });
});

describe("home airport on the Swiss side", () => {
  it("is the list's item when the home airport is in the Swiss list", () => {
    const homeInRussian: Place = { ...GVA, name: "Женева", display_lang: "ru" };
    expect(homeSwissAirport(homeInRussian, SWISS_DEPARTURES)).toBe(GVA);
    expect(homeSwissAirport(BSL, SWISS_DEPARTURES)).toBe(BSL);
  });

  it("is null when unset or not a Swiss departure airport", () => {
    expect(homeSwissAirport(null, SWISS_DEPARTURES)).toBeNull();
    expect(homeSwissAirport(CDG, SWISS_DEPARTURES)).toBeNull();
    expect(homeSwissAirport(BRN, SWISS_DEPARTURES)).toBeNull();
    expect(homeSwissAirport(GVA, [ZRH])).toBeNull();
  });
});

describe("same place", () => {
  it.each([
    ["the same airport", GVA, GVA],
    ["a city and its airport", PAR, CDG],
    ["an airport and its city", ORY, PAR],
    ["two airports of the same city", CDG, ORY],
  ])("%s", (_, a, b) => {
    expect(isSamePlace(a, b)).toBe(true);
    expect(isSamePlace(b, a)).toBe(true);
  });

  it.each([
    ["two Swiss airports", GVA, ZRH],
    ["two cities", PAR, LON],
    ["an airport of another city", CDG, LHR],
    ["a city and another city's airport", PAR, LHR],
    ["airports without a known city", GVA, BSL],
  ])("%s are different", (_, a, b) => {
    expect(isSamePlace(a, b)).toBe(false);
    expect(isSamePlace(b, a)).toBe(false);
  });

  it("the confirmed cases", () => {
    expect(isSamePlace(ZRH, ZRH)).toBe(true); // ZRH → ZRH: refused
    expect(isSamePlace(PAR, CDG)).toBe(true); // Paris → CDG: refused
    expect(isSamePlace(CDG, ORY)).toBe(true); // CDG → ORY: one city, refused
    expect(isSamePlace(GVA, ZRH)).toBe(false); // Geneva → Zurich: allowed
    expect(routeProblem(ZRH, ZRH, swiss)).toBe("same_place");
    expect(routeProblem(GVA, ZRH, swiss)).toBeNull();
  });

  it("names play no part: same name, no catalog link → different places", () => {
    const parisTexas: Place = { ...PAR, code: "PRX", country: "US", airports: [] };
    expect(isSamePlace(PAR, parisTexas)).toBe(false);
    const sameNameAirport: Place = { ...CDG, code: "XCD", city_code: null };
    expect(isSamePlace(CDG, sameNameAirport)).toBe(false);
  });

  it("a city whose code is also its airport's code (e.g. a future city ZRH) is the same place", () => {
    const zurichCity: Place = { ...PAR, code: "ZUR", name: "Zurich", airports: ["ZRH"] };
    expect(isSamePlace(zurichCity, ZRH)).toBe(true);
  });
});

describe("route", () => {
  it.each([
    [GVA, PAR],
    [PAR, GVA],
    [ZRH, CDG],
    [BSL, LON],
  ])("route %# with a Swiss side is allowed", (origin, destination) => {
    expect(routeProblem(origin, destination, swiss)).toBeNull();
    expect(isAllowedRoute(origin, destination, swiss)).toBe(true);
  });

  it("GVA → ZRH is allowed, as in the bot", () => {
    expect(isAllowedRoute(GVA, ZRH, swiss)).toBe(true);
    expect(isAllowedRoute(ZRH, GVA, swiss)).toBe(true);
  });

  it("a route without a Swiss departure airport is rejected", () => {
    expect(routeProblem(PAR, LON, swiss)).toBe("not_swiss_route");
    expect(routeProblem(CDG, LHR, swiss)).toBe("not_swiss_route");
    expect(routeProblem(BRN, PAR, swiss)).toBe("not_swiss_route");
  });

  it("the same place on both sides is rejected", () => {
    expect(routeProblem(GVA, GVA, swiss)).toBe("same_place");
    expect(isAllowedRoute(ZRH, ZRH, swiss)).toBe(false);
  });
});
