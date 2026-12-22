/**
 * Flight observations: the form → the request of
 * POST /api/v1/flights/observations, the state of the last search and the pure display
 * helpers of `FlightObservationList`.
 *
 * Off by default: only `VITE_FLIGHT_OBSERVATIONS_ENABLED=true` at build time turns it on
 * (and then only together with `VITE_FLIGHTS_ENABLED`). On, the flight search asks for
 * observations instead of estimates — economy, one way or round trip — never both, and
 * there is no automatic fallback from one source to the other.
 *
 * Times are shown exactly as the backend sent them: the clock time and UTC offset
 * the provider gave, never converted to Zurich or to the device's zone.
 */
import type { ApiErrorKind } from "../../api/errors";
import type { AirportTime, FlightObservations, FlightObservationsRequest } from "../../api/types";
import { routeEndpoints, type SearchForm } from "./searchForm";

export function observationsEnabledFrom(value: unknown): boolean {
  return value === "true";
}

export const FLIGHT_OBSERVATIONS_ENABLED: boolean = observationsEnabledFrom(
  import.meta.env.VITE_FLIGHT_OBSERVATIONS_ENABLED,
);

/** The request for the form, or null while it cannot be asked: Business (not supported),
 * a missing place or date, or a round trip without its return date. */
export function observationRequest(form: SearchForm): FlightObservationsRequest | null {
  if (form.cabin !== "economy") return null;
  const { origin, destination } = routeEndpoints(form);
  if (origin === null || destination === null || form.departureDate === null) return null;
  const roundTrip = form.tripType !== "one_way";
  if (roundTrip && form.returnDate === null) return null;
  return {
    origin: origin.code,
    destination: destination.code,
    depart_date: form.departureDate,
    return_date: roundTrip ? form.returnDate : null,
  };
}

export function sameObservationRequest(
  a: FlightObservationsRequest | null,
  b: FlightObservationsRequest | null,
): boolean {
  if (a === null || b === null) return a === b;
  return (
    a.origin === b.origin &&
    a.destination === b.destination &&
    a.depart_date === b.depart_date &&
    a.return_date === b.return_date
  );
}

/** The observations of the last search. */
export type ObservationResults =
  | { status: "idle" }
  | { status: "loading"; query: FlightObservationsRequest }
  | { status: "done"; query: FlightObservationsRequest; result: FlightObservations }
  | {
      status: "error";
      query: FlightObservationsRequest;
      kind: ApiErrorKind;
      httpStatus: number | null;
      code: string | null;
      retryable: boolean;
    };

export const NO_OBSERVATIONS: ObservationResults = { status: "idle" };

/** The most observations shown; the backend sends no more either. */
export const MAX_SHOWN_OBSERVATIONS = 10;

/** "07:05": the clock time as sent. */
export function clockTime(time: AirportTime): string {
  return time.local.slice(11, 16);
}

/** The local day ("YYYY-MM-DD") of an airport time. */
export function localDate(time: AirportTime): string {
  return time.local.slice(0, 10);
}

/** Calendar days between two local airport dates (an arrival "+1" on the next day). */
export function dayShift(from: AirportTime, to: AirportTime): number {
  const start = Date.UTC(...dateParts(localDate(from)));
  const end = Date.UTC(...dateParts(localDate(to)));
  return Math.round((end - start) / 86_400_000);
}

function dateParts(day: string): [number, number, number] {
  const [year = 0, month = 1, date = 1] = day.split("-").map(Number);
  return [year, month - 1, date];
}

/** Whole hours and the remaining minutes of a duration. */
export function durationParts(minutes: number): { hours: number; minutes: number } {
  return { hours: Math.floor(minutes / 60), minutes: minutes % 60 };
}

/** "UTC+1", "UTC−3", "UTC+5:30", "UTC": the offset the time was sent with. */
export function offsetLabel(time: AirportTime): string {
  const total = time.utc_offset_minutes;
  if (total === 0) return "UTC";
  const sign = total > 0 ? "+" : "\u2212";
  const hours = Math.floor(Math.abs(total) / 60);
  const minutes = Math.abs(total) % 60;
  return `UTC${sign}${hours}${minutes === 0 ? "" : `:${String(minutes).padStart(2, "0")}`}`;
}
