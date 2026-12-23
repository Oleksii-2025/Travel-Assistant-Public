/**
 * A fake of the backend endpoints for tests. Responses follow the real contracts;
 * the place items are copied from the real catalog's fields, but
 * the tests only check how the app shows whatever the backend returns.
 */

import type {
  ConnectionsResult,
  DayEstimate,
  FlightEstimates,
  FlightEstimatesRequest,
  FlightFreshness,
  FlightObservations,
  PartnerLinkRequest,
  Place,
  Station,
  TrainConnection,
} from "../api/types";
import { ROUND_TRIP } from "./observations";

export const INIT_DATA = "query_id=AAHtest&user=%7B%22id%22%3A42%7D&auth_date=1&hash=abc";
export const TOKEN = "v1.dGVzdC1wYXlsb2Fk.c2lnbmF0dXJlLW9mLXRoZS10ZXN0LXRva2VuLTAwMDE";

export function json(status: number, body: unknown, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

export function apiError(status: number, code: string, retryable = false) {
  return json(status, { error: { code, message_key: `errors.${code}`, retryable } });
}

export function session(token = TOKEN, expiresIn = 43_200) {
  return json(200, { access_token: token, token_type: "bearer", expires_in: expiresIn });
}

export const GVA: Place = {
  code: "GVA",
  kind: "airport",
  name: "Geneva Airport",
  display_name: "Geneva Airport (GVA)",
  display_lang: "en",
  country: "CH",
  city_code: null,
  airports: [],
};

export const PAR: Place = {
  code: "PAR",
  kind: "city",
  name: "Paris",
  display_name: "Paris (PAR)",
  display_lang: "en",
  country: "FR",
  city_code: null,
  airports: ["CDG", "ORY"],
};

export const CDG: Place = {
  code: "CDG",
  kind: "airport",
  name: "Paris Charles de Gaulle Airport",
  display_name: "Paris Charles de Gaulle Airport (CDG)",
  display_lang: "en",
  country: "FR",
  city_code: "PAR",
  airports: [],
};

export const ZRH: Place = {
  code: "ZRH",
  kind: "airport",
  name: "Zurich Airport",
  display_name: "Zurich Airport (ZRH)",
  display_lang: "en",
  country: "CH",
  city_code: null,
  airports: [],
};

export const ORY: Place = {
  code: "ORY",
  kind: "airport",
  name: "Paris Orly Airport",
  display_name: "Paris Orly Airport (ORY)",
  display_lang: "en",
  country: "FR",
  city_code: "PAR",
  airports: [],
};

/** In the real catalog BSL is a Swiss departure airport with country FR. */
export const BSL: Place = {
  code: "BSL",
  kind: "airport",
  name: "EuroAirport Basel-Mulhouse-Freiburg",
  display_name: "EuroAirport Basel-Mulhouse-Freiburg (BSL)",
  display_lang: "en",
  country: "FR",
  city_code: null,
  airports: [],
};

/** GET /api/v1/places/swiss-departures of the real catalog (same order). */
export const SWISS_DEPARTURES: readonly Place[] = [ZRH, GVA, BSL];

/** A GET/PATCH /api/v1/me answer. `partnerLinksAvailable`: the backend's readiness of the
 * partner link; `null` leaves the field out (an older answer). `searchLinks`:
 * the plain search link, the same as on the website. */
export function me(language = "en", airport: Place | null = null, partnerLinksAvailable: boolean | null = true, searchLinks = false) {
  const body: Record<string, unknown> = {
    guest: false,
    language,
    home_airport: airport?.code ?? null,
    home_airport_place: airport,
    search_links_available: searchLinks,
    flights_available: true,
    trains_available: true,
  };
  if (partnerLinksAvailable !== null) body.partner_links_available = partnerLinksAvailable;
  return json(200, body, { "Cache-Control": "no-store" });
}

/** GET /api/v1/me of a website guest. */
export function guestMe(language = "en", flights = true, trains = true, searchLinks = false) {
  return json(200, {
    guest: true,
    language,
    home_airport: null,
    home_airport_place: null,
    partner_links_available: false,
    search_links_available: searchLinks,
    flights_available: flights,
    trains_available: trains,
  });
}

export function places(...items: Place[]) {
  return json(200, { items }, { "Cache-Control": "no-store" });
}

export interface Call {
  url: string;
  init: RequestInit;
}

/** A fetch that answers with `handler` and records every call. */
export function fakeFetch(handler: (url: string, init: RequestInit) => Response | Promise<Response>) {
  const calls: Call[] = [];
  const fetchImpl = (async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const url = typeof input === "string" ? input : input.toString();
    calls.push({ url, init });
    return handler(url, init);
  }) as typeof fetch;
  return { fetchImpl, calls };
}

export function header(call: Call, name: string): string | null {
  return new Headers(call.init.headers).get(name);
}

// --- Trains. Test data only: shaped like the backend's answers so
// the tests can check how the app shows them; never shown to users.


export const BERN: Station = {
  id: "8507000",
  name: "Bern",
  display_name: null,
  latitude: 46.94883,
  longitude: 7.43913,
  modes: ["rail"],
};

export const ZURICH_HB: Station = {
  id: "8503000",
  name: "Zürich HB",
  display_name: null,
  latitude: 47.37818,
  longitude: 8.54021,
  modes: ["rail"],
};

export const OLTEN: Station = {
  id: "8500218",
  name: "Olten",
  display_name: null,
  latitude: null,
  longitude: null,
  modes: ["rail"],
};

export function stations(...items: Station[]) {
  return json(200, { source: "opentransportdata.swiss", stations: items }, { "Cache-Control": "no-store" });
}

function call(name: string, quay: string | null, arrival: string | null, departure: string | null, estimatedQuay: string | null = null) {
  return {
    stop_point_ref: `ref-${name}`,
    name,
    planned_quay: quay,
    estimated_quay: estimatedQuay,
    arrival: arrival === null ? null : { timetabled: arrival, estimated: null },
    departure: departure === null ? null : { timetabled: departure, estimated: null },
    not_serviced: false,
  };
}

/** Zürich HB 13:02 → Bern 13:58, direct, platform 33 → 7. */
export const DIRECT: TrainConnection = {
  trip_id: "trip-1",
  start_time: "2026-12-07T13:02:00+01:00",
  end_time: "2026-12-07T13:58:00+01:00",
  duration_seconds: 3360,
  transfers: 0,
  legs: [
    {
      kind: "timed",
      leg_id: "1",
      duration_seconds: 3360,
      board: call("Zürich HB", "33", null, "2026-12-07T13:02:00+01:00"),
      intermediate: [],
      alight: call("Bern", "7", "2026-12-07T13:58:00+01:00", null),
      mode: "rail",
      submode: null,
      service_name: "IC 1",
      train_number: "717",
      line_ref: "ojp:91001",
      journey_ref: "j-1",
      operating_day: "2026-12-07",
      destination: "Genève-Aéroport",
      cancelled: false,
      unplanned: false,
      deviation: false,
    },
  ],
  cancelled: false,
  infeasible: false,
  delayed: false,
  deviation: false,
  unplanned: false,
  has_unsupported_legs: false,
  sbb_url:
    "https://app.example.test/out?u=https%3A%2F%2Fwww.sbb.ch%2Fen%3Fvon%3DZ%25C3%25BCrich%2520HB%26nach%3DBern%26day%3D2026-12-07%26time%3D13_02%26moment%3Ddep&exp=1800086400&sig=fake-signature-not-checked-by-the-mini-app",
};

/** Zürich HB 23:32 → Olten → Bern 00:58 the next day, delayed, a changed platform. */
export const VIA_OLTEN: TrainConnection = {
  trip_id: "trip-2",
  start_time: "2026-12-07T23:32:00+01:00",
  end_time: "2026-12-08T00:58:00+01:00",
  duration_seconds: 5160,
  transfers: 1,
  legs: [
    {
      kind: "timed",
      leg_id: "1",
      duration_seconds: 1920,
      board: {
        ...call("Zürich HB", "31", null, null),
        departure: { timetabled: "2026-12-07T23:32:00+01:00", estimated: "2026-12-07T23:36:00+01:00" },
      },
      intermediate: [],
      alight: call("Olten", "4", "2026-12-08T00:04:00+01:00", null, "9"),
      mode: "rail",
      submode: null,
      service_name: "IR 36",
      train_number: null,
      line_ref: null,
      journey_ref: "j-2",
      operating_day: "2026-12-07",
      destination: null,
      cancelled: false,
      unplanned: false,
      deviation: false,
    },
    {
      kind: "transfer",
      leg_id: "2",
      transfer_types: ["walk"],
      start: { stop_point_ref: null, stop_place_ref: "8500218", name: "Olten" },
      end: { stop_point_ref: null, stop_place_ref: "8500218", name: "Olten" },
      duration_seconds: 360,
      walk_duration_seconds: null,
    },
    {
      kind: "timed",
      leg_id: "3",
      duration_seconds: 2640,
      board: call("Olten", "7", null, "2026-12-08T00:14:00+01:00"),
      intermediate: [],
      alight: call("Bern", null, "2026-12-08T00:58:00+01:00", null),
      mode: "rail",
      submode: null,
      service_name: "IR 16",
      train_number: null,
      line_ref: null,
      journey_ref: "j-3",
      operating_day: "2026-12-08",
      destination: "Bern",
      cancelled: false,
      unplanned: false,
      deviation: true,
    },
  ],
  cancelled: false,
  infeasible: false,
  delayed: true,
  deviation: true,
  unplanned: false,
  has_unsupported_legs: false,
  // No SBB link from the backend (e.g. no OUTBOUND_SIGNING_KEY or MINIAPP_URL).
  sbb_url: null,
};

export function connectionsResult(
  items: TrainConnection[],
  changes: Partial<ConnectionsResult> = {},
): ConnectionsResult {
  return {
    source: "opentransportdata.swiss",
    requested: {
      local_date: "2026-12-07",
      local_time: "13:00:00",
      departure: "2026-12-07T13:00:00+01:00",
      utc_offset: "+01:00",
      ambiguous_time: false,
    },
    connections: items,
    skipped: 0,
    problem_codes: [],
    ...changes,
  };
}

export function connections(items: TrainConnection[], changes: Partial<ConnectionsResult> = {}) {
  return json(200, connectionsResult(items, changes), { "Cache-Control": "no-store" });
}

// --- Flights (backend contract). Test data only: cached
// estimates shaped like the backend's answers; never shown to users.

export const FLIGHT_REQUEST: FlightEstimatesRequest = {
  origin: "ZRH",
  destination: "PAR",
  selected_date: "2027-02-14",
  cabin: "economy",
  one_way: true,
};

/** A day whose amount the backend cleared: with its class, observation
 * time (UTC) and whole hours since. Defaults: T1, observed 3 h ago. */
export function shownDay(
  depart_date: string,
  amount: string,
  number_of_changes: number | null = 1,
  freshness: FlightFreshness = "t1",
  observed_hours_ago = 3,
  observed_at = "2027-01-15T05:00:00Z",
): DayEstimate {
  return { depart_date, amount, number_of_changes, freshness, observed_at, observed_hours_ago };
}

/** A day without an amount (policy, age, unknown or future time): all four null. */
export function hiddenDay(depart_date: string, number_of_changes: number | null = 1): DayEstimate {
  return { depart_date, amount: null, number_of_changes, freshness: null, observed_at: null, observed_hours_ago: null };
}

export const FLIGHT_DAY: DayEstimate = shownDay("2027-02-14", "59", 1, "t1", 12, "2027-01-14T20:00:00Z");
export const FLIGHT_OTHER_DAYS: DayEstimate[] = [
  shownDay("2027-02-03", "72.5", 0, "t2", 50, "2027-01-13T06:00:00Z"),
  shownDay("2027-02-20", "10000", null),
];

/** A backend answer for FLIGHT_REQUEST's day (`changes` replaces whole fields). */
export function flightEstimatesResult(changes: Partial<FlightEstimates> = {}): FlightEstimates {
  return {
    price_kind: "cached_estimate",
    currency: "CHF",
    selected_date: FLIGHT_REQUEST.selected_date,
    unsupported_reason: null,
    amounts_shown: true,
    selected: FLIGHT_DAY,
    other_dates: FLIGHT_OTHER_DAYS,
    ...changes,
  };
}

export function flightEstimates(changes: Partial<FlightEstimates> = {}) {
  return json(200, flightEstimatesResult(changes), { "Cache-Control": "no-store" });
}

// --- Partner link. Test data only: a signed /out link shaped like the
// backend's, to a made-up partner host; never a real link.

export const PARTNER_LINK_REQUEST: PartnerLinkRequest = {
  origin: "ZRH",
  destination: "PAR",
  depart_date: FLIGHT_REQUEST.selected_date,
  return_date: null,
  cabin: "economy",
  adults: 1,
  children: 0,
  infants: 0,
};

export const PARTNER_OUT_LINK =
  "https://app.example.test/out?u=https%3A%2F%2Fpartner.example%2Fclick%3Fu%3DZRH1402PAR1&exp=1800043200&sig=fake-signature-0001";

export function partnerLink(url: string | null = PARTNER_OUT_LINK) {
  return json(200, { url }, { "Cache-Control": "no-store" });
}

// --- Flight observations: the made-up round trip of src/test/observations.ts.

export function flightObservations(changes: Partial<FlightObservations> = {}) {
  return json(200, { ...ROUND_TRIP, ...changes }, { "Cache-Control": "no-store" });
}

/** A POST /api/v1/flights/search-link answer (website guests): a plain or a partner link. */
export function searchLink(url: string | null = PARTNER_OUT_LINK, partner = false) {
  return json(200, { url, partner }, { "Cache-Control": "no-store" });
}
