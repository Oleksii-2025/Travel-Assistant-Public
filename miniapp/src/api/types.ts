/** Shapes of the backend API used by the Mini App (7.5 and 8 contracts). */

import type { Language } from "../i18n/messages";

export type PlaceKind = "city" | "airport";

/** One item of GET /api/v1/places: LocalizedPlace field for field. */
export interface Place {
  /** Empty only in a `kind=city` search: a city with several `airports` and no code of its
   * own (New York). It cannot be chosen itself, one of its airports can. */
  code: string;
  kind: PlaceKind;
  name: string;
  display_name: string;
  display_lang: string;
  country: string;
  city_code: string | null;
  airports: string[];
}

export interface SessionResponse {
  access_token: string;
  token_type: "bearer";
  expires_in: number;
}

export interface PlacesQuery {
  q: string;
  kind?: PlaceKind;
  /** 1–20; the backend default is 10. */
  limit?: number;
  signal?: AbortSignal;
}

/** GET/PATCH /api/v1/me: only the language and the home airport. */
export interface Me {
  /** A website visitor without Telegram: nothing is saved, so the app offers
   * no settings. Only exactly `true` in an answer reads as true. */
  guest: boolean;
  language: Language;
  home_airport: string | null;
  /** The home airport localized in `language`; null when unset or unavailable. */
  home_airport_place: Place | null;
  /** Whether the flight partner link can be asked for: only then is a round
   * trip offered. Missing or anything but `true` in an answer reads as false. */
  partner_links_available: boolean;
  /** Whether this visitor can be given a link to the Aviasales search (POST
   * /api/v1/flights/search-link). Missing or anything but `true` reads as false. */
  search_links_available: boolean;
  /** Whether the backend can answer flight estimates and train searches: the
   * app offers a search only then. Missing or anything but `true` reads as false. */
  flights_available: boolean;
  trains_available: boolean;
}

/** Fields to change; `home_airport: null` clears it. */
export interface MeUpdate {
  language?: Language;
  home_airport?: string | null;
}

/** Backend limits of GET /api/v1/places. */
export const MAX_QUERY_LENGTH = 64;
export const MAX_LIMIT = 20;

// --- Trains ------------------------------------------------
// Timetables only: the backend has no price, fare, seat or booking field, and neither do
// these types. Times are ISO 8601 with the Europe/Zurich offset; absent data is null.

/** The only source the train answers name (credited in the interface). */
export const TRAINS_SOURCE = "opentransportdata.swiss";

/** One item of GET /api/v1/trains/stations. `id` is opaque: sent back as is. */
export interface Station {
  id: string;
  name: string;
  display_name: string | null;
  latitude: number | null;
  longitude: number | null;
  modes: string[];
}

export interface StationsQuery {
  q: string;
  /** 1–20; the backend default is 10. */
  limit?: number;
  signal?: AbortSignal;
}

export interface TrainTime {
  timetabled: string;
  /** Real-time estimate, only if the source sent one. */
  estimated: string | null;
}

export interface StopCall {
  stop_point_ref: string;
  name: string;
  planned_quay: string | null;
  estimated_quay: string | null;
  arrival: TrainTime | null;
  departure: TrainTime | null;
  not_serviced: boolean;
}

export interface LegPlace {
  stop_point_ref: string | null;
  stop_place_ref: string | null;
  name: string | null;
}

export interface TimedLeg {
  kind: "timed";
  leg_id: string;
  duration_seconds: number | null;
  board: StopCall;
  intermediate: StopCall[];
  alight: StopCall;
  mode: string | null;
  submode: string | null;
  service_name: string;
  train_number: string | null;
  line_ref: string | null;
  journey_ref: string;
  operating_day: string;
  destination: string | null;
  cancelled: boolean;
  unplanned: boolean;
  deviation: boolean;
}

export interface TransferLeg {
  kind: "transfer";
  leg_id: string;
  transfer_types: string[];
  start: LegPlace;
  end: LegPlace;
  duration_seconds: number;
  walk_duration_seconds: number | null;
}

/** A leg in a form the backend does not read yet (e.g. a ContinuousLeg). */
export interface UnsupportedLeg {
  kind: "unsupported";
  leg_id: string;
  leg_type: string;
  duration_seconds: number | null;
}

export type TrainLeg = TimedLeg | TransferLeg | UnsupportedLeg;

export interface TrainConnection {
  trip_id: string;
  start_time: string;
  end_time: string;
  duration_seconds: number;
  transfers: number;
  legs: TrainLeg[];
  cancelled: boolean;
  infeasible: boolean;
  delayed: boolean;
  deviation: boolean;
  unplanned: boolean;
  has_unsupported_legs: boolean;
  /**
   * Signed `/out` link of our backend to the SBB online timetable of this connection,
   * or null when the backend could not build one. Opened as it is.
   */
  sbb_url: string | null;
}

/** How the backend understood the local date and time (Europe/Zurich). */
export interface RequestedDeparture {
  local_date: string;
  local_time: string;
  departure: string;
  utc_offset: string;
  /** The autumn hour that exists twice: the earlier instant was searched. */
  ambiguous_time: boolean;
}

export interface ConnectionsResult {
  source: typeof TRAINS_SOURCE;
  requested: RequestedDeparture;
  connections: TrainConnection[];
  /** Results the source sent that could not be read. */
  skipped: number;
  problem_codes: string[];
}

export interface ConnectionsQuery {
  from: Station;
  to: Station;
  /** YYYY-MM-DD, a day in Switzerland. */
  date: string;
  /** HH:MM, Swiss local time of departure. */
  time: string;
  /** 1–20; the backend default is 5. */
  limit?: number;
  signal?: AbortSignal;
}

/** Backend limits of the train endpoints. */
export const MAX_STATION_QUERY_LENGTH = 64;
export const MAX_TRAIN_RESULTS = 20;

// --- Flights: POST /api/v1/flights/estimates.

/** What the backend's figures are: estimates from Travelpayouts' cache of past searches,
 * never a live price, an offer or seat availability. */
export const FLIGHT_PRICE_KIND = "cached_estimate";
export const FLIGHT_CURRENCY = "CHF";
/** The highest amount of one estimate the backend sends. */
export const MAX_FLIGHT_AMOUNT = "10000";

export type FlightCabin = "economy" | "business";
/** Why the backend gave no estimates without asking the source: business is checked
 * first, then a round trip. */
export type UnsupportedReason = "unsupported_cabin" | "unsupported_trip_type";

/** The request body: exactly these five fields (no passengers, no return date). */
export interface FlightEstimatesRequest {
  /** Three upper-case latin letters, the route's code as chosen; different from destination. */
  origin: string;
  destination: string;
  /** YYYY-MM-DD, from today in Zurich to today + 365 days. */
  selected_date: string;
  cabin: FlightCabin;
  one_way: boolean;
}

/** The backend's age class of a shown amount: "t1" 0–24 h, "t2" above
 * 24 h up to 72 h. Older, future or unknown observations never reach the app with an
 * amount. Preliminary thresholds of the project, not a guarantee that a price holds. */
export type FlightFreshness = "t1" | "t2";

/** The whole hours (`observed_hours_ago`, rounded down) each class can have. */
export const FRESHNESS_HOURS: Readonly<Record<FlightFreshness, { min: number; max: number }>> = {
  t1: { min: 0, max: 24 },
  t2: { min: 24, max: 72 },
};

/** The estimate of one departure day. */
export interface DayEstimate {
  /** YYYY-MM-DD. */
  depart_date: string;
  /** Decimal string in CHF, 0 < amount <= 10000, exactly as sent (never a float): a cached
   * observation, not a confirmed current offer (one adult, economy, one way; usually with
   * taxes and mandatory fees, baggage and seller extras possibly not included). `null`:
   * the backend hides amounts by the project's policy (FLIGHT_AMOUNTS_POLICY)
   * — not "no offer", not "unknown price", not zero. */
  amount: string | null;
  /** Null when the source did not say. */
  number_of_changes: number | null;
  /** How old the observation behind `amount` is, decided by the backend on its own clock:
   * "t1" up to 24 h, "t2" above 24 h up to 72 h. Set exactly when
   * `amount` is, else null. The app never classifies an age itself. */
  freshness: FlightFreshness | null;
  /** When Travelpayouts' cache last saw this amount (`found_at`), ISO 8601 in UTC
   * ("…Z"); null exactly when `amount` is. Not the time the price changed. */
  observed_at: string | null;
  /** Whole hours since `observed_at` on the backend's clock (rounded down), for display
   * only; null exactly when `amount` is. Within the class's bounds (FRESHNESS_HOURS). */
  observed_hours_ago: number | null;
}

export interface FlightEstimates {
  price_kind: typeof FLIGHT_PRICE_KIND;
  currency: typeof FLIGHT_CURRENCY;
  /** YYYY-MM-DD, as asked. */
  selected_date: string;
  /** Set only for business or a round trip: then there are no estimates. */
  unsupported_reason: UnsupportedReason | null;
  /** Whether the project's policy shows amounts at all (FLIGHT_AMOUNTS_POLICY).
   * False: every amount is null ("not shown yet"). True: only amounts of recent
   * enough observations are set; null ones had none ("none recent enough"). */
  amounts_shown: boolean;
  /** Only an estimate of exactly `selected_date`, else null. */
  selected: DayEstimate | null;
  /** Other days of the same month, each with its own date, in ascending order. Empty
   * answers mean no matching cached figures, not that there are no flights. */
  other_dates: DayEstimate[];
}

// --- Partner link: POST /api/v1/flights/partner-link.

/** The request body: exactly these eight fields, from the validated form. No source,
 * label, host or URL: the backend fixes the Mini App's project and builds the URL. */
export interface PartnerLinkRequest {
  /** Three upper-case latin letters each, different. */
  origin: string;
  destination: string;
  /** YYYY-MM-DD. */
  depart_date: string;
  /** YYYY-MM-DD after depart_date, or null for a one-way trip. */
  return_date: string | null;
  cabin: FlightCabin;
  adults: number;
  children: number;
  infants: number;
}

/** The website's link (POST /api/v1/flights/search-link): a signed /out link to a partner
 * link (`partner`) or to the plain Aviasales search page. */
export interface SearchLink {
  url: string;
  partner: boolean;
}
// --- Flight observations: POST /api/v1/flights/observations, Travelpayouts
// GraphQL. Cached observations of past searches, never live offers or seats.

export const OBSERVATION_PRICE_KIND = "cached_observation";

/** The request body: exactly these four fields. Economy only; `return_date` null is one way. */
export interface FlightObservationsRequest {
  origin: string;
  destination: string;
  /** YYYY-MM-DD. */
  depart_date: string;
  /** YYYY-MM-DD, not before depart_date, or null. */
  return_date: string | null;
}

/** A time as the backend received it for the airport: local wall clock (minutes) and
 * its UTC offset. Shown as it is: never converted to Zurich or to the device. */
export interface AirportTime {
  /** YYYY-MM-DDTHH:MM. */
  local: string;
  utc_offset_minutes: number;
}

export interface ObservationLeg {
  origin: string;
  destination: string;
  departure: AirportTime;
  arrival: AirportTime;
  /** Operating carrier code, or null when the source did not give a usable one. */
  carrier: string | null;
  flight_number: string | null;
}

/** A change of flight inside one direction; `airport_change`: the next leg leaves from
 * another airport than the one the previous leg landed at. */
export interface ObservationConnection {
  arrival_airport: string;
  departure_airport: string;
  minutes: number;
  airport_change: boolean;
}

export interface ObservationDirection {
  departure: AirportTime;
  arrival: AirportTime;
  duration_minutes: number;
  legs: ObservationLeg[];
  /** One fewer than `legs`. */
  connections: ObservationConnection[];
}

/** "included": the source says so; "unknown": not specified (never "no baggage"). */
export type ObservationBaggage = "included" | "unknown";

export interface FlightObservation {
  /** Price of the whole trip in CHF (a round trip is never split), or null: hidden by
   * the project's policy. `freshness`, `observed_at`, `observed_hours_ago`: as in
   * `DayEstimate`, set exactly when `amount` is. */
  amount: string | null;
  freshness: FlightFreshness | null;
  observed_at: string | null;
  observed_hours_ago: number | null;
  baggage: ObservationBaggage;
  outbound: ObservationDirection;
  /** The return; null exactly for one way. */
  inbound: ObservationDirection | null;
}

/** "found": observations are listed; "no_data": none matched; "stale": only observations
 * older than 72 h exist (none is sent). */
export type ObservationStatus = "found" | "no_data" | "stale";

export interface FlightObservations {
  price_kind: typeof OBSERVATION_PRICE_KIND;
  currency: typeof FLIGHT_CURRENCY;
  trip_type: "one_way" | "round_trip";
  depart_date: string;
  return_date: string | null;
  status: ObservationStatus;
  amounts_shown: boolean;
  observations: FlightObservation[];
}
