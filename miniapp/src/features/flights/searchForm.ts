/**
 * The flight search form: its types and a reducer.
 *
 * The route follows the bot's dialog: a direction (from or to Switzerland),
 * a Swiss departure airport (from GET /api/v1/places/swiss-departures — ZRH, GVA, BSL)
 * and the other place (any city or airport of the catalog). The form lives in memory
 * only: no storage, no search history.
 *
 * The reducer stores what the user enters; it never invents values and drops input only
 * where the bot does (a return date that is now before the departure date) and, back to
 * a round trip, a kept return date that is no longer valid. Malformed
 * input (a non-date string, a negative or fractional count) is ignored. Whether the
 * form is complete and valid is decided by `validation.ts`, not here.
 */

import type { Place } from "../../api/types";
import { checkReturnDate, compareIsoDates, isIsoDate, type IsoDate } from "./dates";
import {
  DEFAULT_PASSENGERS,
  countProblem,
  withCount,
  type PassengerCategory,
  type Passengers,
} from "./passengers";

export type Direction = "from_switzerland" | "to_switzerland";
export type TripType = "one_way" | "round_trip";

export const CABINS = ["economy", "business"] as const;
export type Cabin = (typeof CABINS)[number];

// The passenger types and rules live in passengers.ts (shared with validation and the
// counters); re-exported here for the form's users.
export { DEFAULT_PASSENGERS, PASSENGER_CATEGORIES, totalPassengers } from "./passengers";
export type { PassengerCategory, Passengers } from "./passengers";

export interface SearchForm {
  direction: Direction;
  /** One of the Swiss departure airports (the backend's list). */
  swissAirport: Place | null;
  /** Any city or airport of the catalog (GVA → ZRH is allowed, as in the bot). */
  otherPlace: Place | null;
  tripType: TripType;
  departureDate: IsoDate | null;
  /** Kept while the trip is one-way, so switching back does not lose it; it is not
   * part of a one-way search (`searchDates`). */
  returnDate: IsoDate | null;
  passengers: Passengers;
  cabin: Cabin;
}

/** The panels the form opens over itself (pickers, calendar, passengers). */
export type Panel = "swiss_airport" | "other_place" | "departure_date" | "return_date" | "passengers";

export interface SearchState {
  form: SearchForm;
  /** The open panel, if any. Opening and closing a panel never changes the form. */
  panel: Panel | null;
}

export type SearchAction =
  | { type: "set_direction"; direction: Direction }
  /** The swap button: the same two places, the other way round. */
  | { type: "reverse_direction" }
  | { type: "choose_swiss_airport"; place: Place }
  /** The home airport offered for the Swiss side: fills it only while it is
   * empty, and leaves the open panel alone (it is not the user's choice). The caller
   * checks that the airport is in the backend's Swiss list. */
  | { type: "prefill_swiss_airport"; place: Place }
  | { type: "choose_other_place"; place: Place }
  /** `today` (in Zurich) decides whether a kept return date is still valid when the trip
   * becomes a round trip again. */
  | { type: "set_trip_type"; tripType: TripType; today: IsoDate }
  | { type: "set_departure_date"; date: IsoDate }
  | { type: "set_return_date"; date: IsoDate }
  | { type: "set_passengers"; category: PassengerCategory; count: number }
  | { type: "set_cabin"; cabin: Cabin }
  | { type: "open_panel"; panel: Panel }
  | { type: "close_panel" };

export function initialSearchForm(): SearchForm {
  return {
    direction: "from_switzerland",
    swissAirport: null,
    otherPlace: null,
    tripType: "one_way",
    departureDate: null,
    returnDate: null,
    passengers: { ...DEFAULT_PASSENGERS },
    cabin: "economy",
  };
}

export function initialSearchState(): SearchState {
  return { form: initialSearchForm(), panel: null };
}

function withForm(state: SearchState, changes: Partial<SearchForm>): SearchState {
  return { ...state, form: { ...state.form, ...changes } };
}

export function searchReducer(state: SearchState, action: SearchAction): SearchState {
  const { form } = state;
  switch (action.type) {
    case "set_direction":
      return form.direction === action.direction
        ? state
        : withForm(state, { direction: action.direction });
    case "reverse_direction":
      return withForm(state, {
        direction: form.direction === "from_switzerland" ? "to_switzerland" : "from_switzerland",
      });
    case "choose_swiss_airport":
      return { form: { ...form, swissAirport: action.place }, panel: null };
    case "prefill_swiss_airport":
      return form.swissAirport === null ? withForm(state, { swissAirport: action.place }) : state;
    case "choose_other_place":
      return { form: { ...form, otherPlace: action.place }, panel: null };
    case "set_trip_type": {
      if (form.tripType === action.tripType) return state;
      // One way keeps the return date (it is only left out of the search); back to a
      // round trip it is used again only if it is still valid (not in the past, within
      // the horizon, not before the departure), otherwise it is cleared.
      const keepReturn =
        action.tripType === "one_way" ||
        form.returnDate === null ||
        checkReturnDate(form.returnDate, form.departureDate, action.today) === null;
      return withForm(state, {
        tripType: action.tripType,
        returnDate: keepReturn ? form.returnDate : null,
      });
    }
    case "set_departure_date": {
      if (!isIsoDate(action.date)) return state;
      // As in the bot: the return date is kept unless it is now before the departure.
      const returnDate =
        form.returnDate !== null && compareIsoDates(form.returnDate, action.date) < 0
          ? null
          : form.returnDate;
      return { form: { ...form, departureDate: action.date, returnDate }, panel: null };
    }
    case "set_return_date":
      if (!isIsoDate(action.date)) return state;
      return { form: { ...form, returnDate: action.date }, panel: null };
    case "set_passengers":
      // The same rules as validation and the counters' buttons (passengers.ts): a count
      // that breaks them (fewer than 1 adult, more than 9 in all, more infants than
      // adults, not a whole number ≥ 0) is refused; no other category is adjusted.
      if (countProblem(form.passengers, action.category, action.count) !== null) return state;
      if (form.passengers[action.category] === action.count) return state;
      return withForm(state, { passengers: withCount(form.passengers, action.category, action.count) });
    case "set_cabin":
      // Only the approved classes (economy, business), as validation requires.
      if (!(CABINS as readonly string[]).includes(action.cabin)) return state;
      return form.cabin === action.cabin ? state : withForm(state, { cabin: action.cabin });
    case "open_panel":
      return state.panel === action.panel ? state : { ...state, panel: action.panel };
    case "close_panel":
      return state.panel === null ? state : { ...state, panel: null };
  }
}

/** Origin and destination of the route, as the direction orders them. */
export function routeEndpoints(form: SearchForm): { origin: Place | null; destination: Place | null } {
  return form.direction === "from_switzerland"
    ? { origin: form.swissAirport, destination: form.otherPlace }
    : { origin: form.otherPlace, destination: form.swissAirport };
}

/** The dates of the search: the return date only for a round trip. */
export function searchDates(form: SearchForm): { departure: IsoDate | null; return: IsoDate | null } {
  return {
    departure: form.departureDate,
    return: form.tripType === "round_trip" ? form.returnDate : null,
  };
}
