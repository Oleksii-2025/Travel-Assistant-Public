/**
 * The Aviasales partner link of a flight search: the build switch, the
 * request of POST /api/v1/flights/partner-link and the state of the last link.
 *
 * - **Switch.** `VITE_PARTNER_LINKS_ENABLED`, read once at build time. Off by default:
 *   only the exact text "true" turns it on. Off: no request at all, no button. The backend
 *   has its own switches (FLIGHTS_ENABLED, PARTNER_LINKS_MINIAPP_ENABLED) and approved host
 *   lists; while any is missing it answers 503 (not retryable) and the app stops asking for
 *   the rest of the session.
 * - **When.** Only on an explicit action of the user: the search button. Never on render,
 *   on opening the screen or on any automatic update; one request per search.
 * - **What.** The request is built from the validated form only: the route's codes, the
 *   dates, the cabin and the passengers. The app sends no source, label, host or URL: the
 *   backend fixes the Mini App's project and builds the Aviasales URL itself.
 * - **The link.** Only a signed `/out` link of the app's own backend (checked by the API
 *   client) is kept, together with the search it belongs to. A link for another search is
 *   never shown.
 * - **Modes.** The link covers what the estimates cannot: a return trip,
 *   Business and several passengers. A return on the same day (allowed by the form) is
 *   not a documented Aviasales search (`search_url` refuses it): no request is made.
 */
import { MAX_DEPARTURE_DAYS_AHEAD, addDays, compareIsoDates, type IsoDate } from "./dates";
import type { PartnerLinkRequest } from "../../api/types";
import { routeEndpoints, type SearchForm } from "./searchForm";

export function partnerLinksEnabledFrom(value: unknown): boolean {
  return value === "true";
}

export const PARTNER_LINKS_ENABLED: boolean = partnerLinksEnabledFrom(import.meta.env.VITE_PARTNER_LINKS_ENABLED);

/** The request for the form, or null while the route or a date is missing. Exactly the
 * eight fields of the backend's request. */
export function partnerLinkRequest(form: SearchForm): PartnerLinkRequest | null {
  const { origin, destination } = routeEndpoints(form);
  if (origin === null || destination === null || form.departureDate === null) return null;
  const roundTrip = form.tripType !== "one_way";
  if (roundTrip && (form.returnDate === null || compareIsoDates(form.returnDate, form.departureDate) <= 0)) {
    return null;
  }
  return {
    origin: origin.code,
    destination: destination.code,
    depart_date: form.departureDate,
    return_date: roundTrip ? form.returnDate : null,
    cabin: form.cabin,
    adults: form.passengers.adults,
    children: form.passengers.children,
    infants: form.passengers.infants,
  };
}

/** Whether two requests ask for the same link (null: no request). */
export function samePartnerRequest(a: PartnerLinkRequest | null, b: PartnerLinkRequest | null): boolean {
  if (a === null || b === null) return a === b;
  return (
    a.origin === b.origin &&
    a.destination === b.destination &&
    a.depart_date === b.depart_date &&
    a.return_date === b.return_date &&
    a.cabin === b.cabin &&
    a.adults === b.adults &&
    a.children === b.children &&
    a.infants === b.infants
  );
}

/** A round trip that returns on its departure day: no Aviasales link for it. */
export function isSameDayReturn(form: SearchForm): boolean {
  return (
    form.tripType !== "one_way" &&
    form.departureDate !== null &&
    form.returnDate !== null &&
    compareIsoDates(form.returnDate, form.departureDate) <= 0
  );
}

/**
 * The last day a link can be asked for: today + 364 in Zurich, one day less than the form
 * allows. The backend (`search_url.MAX_DAYS_AHEAD`) builds no link for today + 365: that
 * day has the same DDMM as today, so its link could open today's search.
 */
export const LINK_DAYS_AHEAD = MAX_DEPARTURE_DAYS_AHEAD - 1;

/** Why the form's search gets no link (and no request is made), or null. */
export type LinkBlock = "same_day" | "horizon";

export function partnerLinkBlock(form: SearchForm, today: IsoDate): LinkBlock | null {
  if (isSameDayReturn(form)) return "same_day";
  const last = addDays(today, LINK_DAYS_AHEAD);
  const dates = [form.departureDate, form.tripType !== "one_way" ? form.returnDate : null];
  return dates.some((day) => day !== null && compareIsoDates(day, last) > 0) ? "horizon" : null;
}

/** The link of the last search, kept by the app like the estimates: being asked for, there
 * (`ready`), asked for but not given (`unavailable`: none, an error or an unusable
 * answer), or `off`: the backend said the partner links are switched off (503, not
 * retryable) — no more requests this session. */
export type PartnerLinkState =
  | { status: "none" }
  | { status: "loading"; query: PartnerLinkRequest }
  /** `partner`: whether the link is a partner link (the website may get a plain one). */
  | { status: "ready"; query: PartnerLinkRequest; url: string; partner?: boolean }
  | { status: "unavailable"; query: PartnerLinkRequest }
  | { status: "off" };

/** The search a link state belongs to (none for `none` and `off`). */
export function linkStateQuery(state: PartnerLinkState): PartnerLinkRequest | null {
  return state.status === "loading" || state.status === "ready" || state.status === "unavailable"
    ? state.query
    : null;
}

export const NO_PARTNER_LINK: PartnerLinkState = { status: "none" };
