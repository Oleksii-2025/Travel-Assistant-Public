/**
 * The switch of the flight estimates in the Mini App: `VITE_FLIGHTS_ENABLED`,
 * read once at build time. Off by default: only the exact text "true" turns it on; an
 * unset, empty or any other value ("TRUE", "1", "yes") keeps the flight form as before —
 * the search button disabled, the "not available yet" note, no request to
 * POST /api/v1/flights/estimates. The backend has its own switch (`FLIGHTS_ENABLED`):
 * while that one is off, the endpoint answers 503 (shown as "switched off").
 */

export function flightsEnabledFrom(value: unknown): boolean {
  return value === "true";
}

export const FLIGHTS_ENABLED: boolean = flightsEnabledFrom(import.meta.env.VITE_FLIGHTS_ENABLED);
