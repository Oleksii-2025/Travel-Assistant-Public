/**
 * The flight form → the request of POST /api/v1/flights/estimates, and the
 * state of the last search. Pure: the route comes from `routeEndpoints` (the direction of
 * the form decides origin and destination), the codes are the places' own codes as
 * chosen (no city/airport conversion), and whether the form is complete and valid is
 * still decided by `validation.ts`.
 *
 * Only economy one way is searched (the backend's supported mode). Business and a round
 * trip stay in the form, but no request is made for them: `unsupportedMode` says why.
 * Passengers and the return date are never part of the request.
 */
import type { ApiErrorKind } from "../../api/errors";
import type { FlightEstimates, FlightEstimatesRequest } from "../../api/types";
import { compareIsoDates, departureRange, type IsoDate } from "./dates";
import { routeEndpoints, type SearchForm } from "./searchForm";

/** Why no estimate can be asked for: business, a round trip, or both at once (one
 * message for both, never two). */
export type UnsupportedMode = "cabin" | "trip_type" | "both";

export function unsupportedMode(form: Pick<SearchForm, "cabin" | "tripType">): UnsupportedMode | null {
  const business = form.cabin !== "economy";
  const roundTrip = form.tripType !== "one_way";
  if (business && roundTrip) return "both";
  if (business) return "cabin";
  if (roundTrip) return "trip_type";
  return null;
}

/** The request for the form, or null while the route, the date or the mode do not allow
 * one. Exactly the five fields of the backend's request. */
export function estimateRequest(form: SearchForm): FlightEstimatesRequest | null {
  if (unsupportedMode(form) !== null) return null;
  const { origin, destination } = routeEndpoints(form);
  if (origin === null || destination === null || form.departureDate === null) return null;
  return {
    origin: origin.code,
    destination: destination.code,
    selected_date: form.departureDate,
    cabin: "economy",
    one_way: true,
  };
}

/** Whether two requests ask the same (null: no request). */
export function sameRequest(a: FlightEstimatesRequest | null, b: FlightEstimatesRequest | null): boolean {
  if (a === null || b === null) return a === b;
  return (
    a.origin === b.origin &&
    a.destination === b.destination &&
    a.selected_date === b.selected_date &&
    a.cabin === b.cabin &&
    a.one_way === b.one_way
  );
}

/**
 * The estimates as shown, a second guard after the backend's own filter:
 * the other days outside the search window `[today, today + 365 days]` (both included;
 * `today` is the app's day in Europe/Zurich, `todayInZurich`, never the device's time
 * zone) are left out. Everything else is kept as it came: the selected day's estimate
 * (its date is the form's, already checked), the order of the other days, every amount.
 */
export function visibleEstimates(result: FlightEstimates, today: IsoDate): FlightEstimates {
  const { min, max } = departureRange(today);
  const otherDates = result.other_dates.filter(
    (day) => compareIsoDates(day.depart_date, min) >= 0 && compareIsoDates(day.depart_date, max) <= 0,
  );
  return otherDates.length === result.other_dates.length ? result : { ...result, other_dates: otherDates };
}

/** The estimates of the last search, kept by the app while the user looks elsewhere. */
export type FlightResults =
  | { status: "idle" }
  | { status: "loading"; query: FlightEstimatesRequest }
  | { status: "done"; query: FlightEstimatesRequest; result: FlightEstimates }
  | {
      status: "error";
      query: FlightEstimatesRequest;
      kind: ApiErrorKind;
      /** HTTP status; null without a response (network) or for an unexpected error. */
      httpStatus: number | null;
      /** The backend's error code (e.g. `provider_busy`: the shared request budget or a
       * pause after a provider 429); only chooses the message, never shown. */
      code: string | null;
      /** Whether "Try again" is offered: the backend's `retryable` (api/errors.ts). */
      retryable: boolean;
    };

export const NO_FLIGHT_RESULTS: FlightResults = { status: "idle" };

/** A 503 the backend marks as not retryable: flight estimates are switched off
 * (FLIGHTS_ENABLED) or not configured. A retryable 503 is a passing outage. */
export function isFlightsSwitchedOff(status: number | null, retryable: boolean): boolean {
  return status === 503 && !retryable;
}
