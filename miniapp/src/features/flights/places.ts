/**
 * Places of a flight route: pure checks over `Place` items of the API.
 *
 * Which airports are Swiss departure airports is decided by the backend only
 * (GET /api/v1/places/swiss-departures — ZRH, GVA, BSL): the app keeps no list of its
 * own and never looks at `country` (BSL is in France in the catalog).
 */

import type { Place } from "../../api/types";

/** The codes of the Swiss departure airports, from the backend's list. */
export type SwissCodes = ReadonlySet<string>;

export function swissCodes(swissDepartures: readonly Place[]): SwissCodes {
  return new Set(
    swissDepartures.filter((place) => place.kind === "airport").map((place) => place.code),
  );
}

/**
 * The user's home airport (`home_airport_place` of GET /api/v1/me) as an item of the
 * backend's Swiss list, or null when it is unset or not in that list (the home airport
 * may be any airport of the catalog). The list's own item is returned.
 */
export function homeSwissAirport(home: Place | null, swissDepartures: readonly Place[]): Place | null {
  if (home === null || home.kind !== "airport") return null;
  return swissDepartures.find((place) => place.kind === "airport" && place.code === home.code) ?? null;
}

/** An airport of the backend's Swiss list (by code; `country` plays no part). */
export function isSwissAirport(place: Place, swiss: SwissCodes): boolean {
  return place.kind === "airport" && swiss.has(place.code);
}

/**
 * The same place for a trip: the same code (ZRH → ZRH), a
 * city and one of its airports (Paris → CDG), or two airports of the same city (CDG and
 * ORY are both Paris). Two different cities, or two airports without a common city in
 * the catalog (GVA and ZRH), are different places.
 *
 * Only the catalog's links decide (an airport's `city_code`, a city's `airports`; the
 * catalog keeps both sides consistent): never names, countries or distances.
 */
export function isSamePlace(a: Place, b: Place): boolean {
  if (a.code === b.code) return true;
  if (a.city_code !== null && a.city_code === b.code) return true;
  if (b.city_code !== null && b.city_code === a.code) return true;
  if (a.kind === "city" && a.airports.includes(b.code)) return true;
  if (b.kind === "city" && b.airports.includes(a.code)) return true;
  return a.city_code !== null && a.city_code === b.city_code;
}

export type RouteProblem = "not_swiss_route" | "same_place";

/**
 * Why a route cannot be searched, or null: one side must be a Swiss departure airport
 * (the other side is any place of the catalog — GVA → ZRH is allowed, as in the bot),
 * and the two sides must not be the same place.
 */
export function routeProblem(origin: Place, destination: Place, swiss: SwissCodes): RouteProblem | null {
  if (!isSwissAirport(origin, swiss) && !isSwissAirport(destination, swiss)) {
    return "not_swiss_route";
  }
  return isSamePlace(origin, destination) ? "same_place" : null;
}

export function isAllowedRoute(origin: Place, destination: Place, swiss: SwissCodes): boolean {
  return routeProblem(origin, destination, swiss) === null;
}
