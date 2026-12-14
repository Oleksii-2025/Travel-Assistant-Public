/** Shapes of the backend API used by the Mini App (7.5 and 8 contracts). */

import type { Language } from "../i18n/messages";

export type PlaceKind = "city" | "airport";

/** One item of GET /api/v1/places: LocalizedPlace field for field. */
export interface Place {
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
  language: Language;
  home_airport: string | null;
  /** The home airport localized in `language`; null when unset or unavailable. */
  home_airport_place: Place | null;
}

/** Fields to change; `home_airport: null` clears it. */
export interface MeUpdate {
  language?: Language;
  home_airport?: string | null;
}

/** Backend limits of GET /api/v1/places. */
export const MAX_QUERY_LENGTH = 64;
export const MAX_LIMIT = 20;

// Times are ISO 8601 with the Europe/Zurich offset; absent data is null.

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
}

export interface FlightEstimates {
  price_kind: typeof FLIGHT_PRICE_KIND;
  currency: typeof FLIGHT_CURRENCY;
  /** YYYY-MM-DD, as asked. */
  selected_date: string;
  /** Set only for business or a round trip: then there are no estimates. */
  unsupported_reason: UnsupportedReason | null;
  /** Only an estimate of exactly `selected_date`, else null. */
  selected: DayEstimate | null;
  /** Other days of the same month, each with its own date, in ascending order. Empty
   * answers mean no matching cached figures, not that there are no flights. */
  other_dates: DayEstimate[];
}
