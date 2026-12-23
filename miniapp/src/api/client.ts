/**
 * Client of the backend API (same origin: relative URLs, no CORS).
 *
 * Flow:
 * 1. POST /api/v1/auth/telegram with the raw initData → a Bearer session token, kept in
 *    memory by SessionStore;
 * 2. private requests carry `Authorization: Bearer <token>` (never a URL parameter);
 * 3. a 401 from a private request clears the token, exchanges the current initData once
 *    more and repeats the request once; a second failure is reported as "unauthorized"
 *    (the app then asks to reopen the Mini App: initData is valid for one hour only).
 *
 * Outside Telegram (no initData) step 1 is POST /api/v1/auth/guest instead: a
 * short guest session of the website, kept and renewed the same way. initData that is
 * refused never falls back to a guest session. No cookie is sent or read in either case.
 *
 * Nothing here logs: no console calls, and errors carry only their kind and status.
 */

import { ApiError, errorFromResponse, isAbortError, networkError } from "./errors";
import { SessionStore } from "./session";
import { LANGUAGES } from "../i18n/messages";
import { isIsoDate } from "../features/flights/dates";
import {
  FLIGHT_CURRENCY,
  FLIGHT_PRICE_KIND,
  FRESHNESS_HOURS,
  MAX_FLIGHT_AMOUNT,
  OBSERVATION_PRICE_KIND,
  TRAINS_SOURCE,
  type AirportTime,
  type ConnectionsQuery,
  type ConnectionsResult,
  type DayEstimate,
  type FlightEstimates,
  type FlightEstimatesRequest,
  type FlightObservation,
  type FlightObservations,
  type FlightObservationsRequest,
  type LegPlace,
  type Me,
  type MeUpdate,
  type ObservationConnection,
  type ObservationDirection,
  type ObservationLeg,
  type PartnerLinkRequest,
  type SearchLink,
  type Place,
  type PlacesQuery,
  type RequestedDeparture,
  type SessionResponse,
  type Station,
  type StationsQuery,
  type StopCall,
  type TrainConnection,
  type TrainLeg,
  type TrainTime,
} from "./types";

export interface ApiClientOptions {
  /** The raw Telegram initData, or null outside Telegram. */
  getInitData: () => string | null;
  /** The interface language, sent by a guest as `Accept-Language` so that names of places
   * and stations follow it (a Telegram user's saved language is on the server). */
  getLanguage?: () => string;
  fetchImpl?: typeof fetch;
  /** Milliseconds since the epoch (tests pass a fixed clock). */
  now?: () => number;
  /** Prefix of the API paths; "" for the same origin. */
  baseUrl?: string;
  /** The origin a partner link (`/out`) must be on: the app's own https
   * origin, which the backend's MINIAPP_URL names. Defaults to `location.origin` when it
   * is https; without one (plain http, no window) every partner link is refused. */
  linkOrigin?: string | null;
}

export interface ApiClient {
  /** Exchange initData for a session, or start a guest session without it (no-op while the session is valid). */
  authenticate(): Promise<void>;
  searchPlaces(query: PlacesQuery): Promise<Place[]>;
  /** GET /api/v1/places/swiss-departures: the Swiss departure airports (ZRH, GVA, BSL)
   * in the approved order — the only source of that list in the app. An empty list is
   * an "unavailable" error (code `no_swiss_departures`, retryable). */
  getSwissDepartures(signal?: AbortSignal): Promise<Place[]>;
  /** GET /api/v1/me: the user's language and home airport. */
  getMe(signal?: AbortSignal): Promise<Me>;
  /** PATCH /api/v1/me: change the language and/or the home airport (null clears it). */
  updateMe(update: MeUpdate): Promise<Me>;
  /** GET /api/v1/trains/stations: stations matching `q`, in the source's order. */
  searchStations(query: StationsQuery): Promise<Station[]>;
  /** GET /api/v1/trains/connections: timetabled connections (no prices, no booking). */
  searchConnections(query: ConnectionsQuery): Promise<ConnectionsResult>;
  /** POST /api/v1/flights/estimates: cached estimates for one departure day (not live
   * prices, not offers). The body has exactly the five fields of the request. */
  getFlightEstimates(request: FlightEstimatesRequest, signal?: AbortSignal): Promise<FlightEstimates>;
  /** POST /api/v1/flights/partner-link: the signed `/out` link to Aviasales for one
   * search, or null (no link: show no button). Asked only on an explicit action of the
   * user. The body has exactly the eight fields of the request. */
  getPartnerLink(request: PartnerLinkRequest, signal?: AbortSignal): Promise<string | null>;
  /** POST /api/v1/flights/search-link: the same link as on the website. The backend says
   * whether it is a partner link; an answer without that is unusable. */
  getSearchLink(request: PartnerLinkRequest, signal?: AbortSignal): Promise<SearchLink | null>;
  /** POST /api/v1/flights/observations: cached observations of Travelpayouts
   * GraphQL for one route and day(s), economy (not live offers). Exactly four fields. */
  getFlightObservations(request: FlightObservationsRequest, signal?: AbortSignal): Promise<FlightObservations>;
  /** Forget the session (e.g. before retrying from scratch). */
  clearSession(): void;
}

const AUTH_PATH = "/api/v1/auth/telegram";
const GUEST_PATH = "/api/v1/auth/guest";
const PLACES_PATH = "/api/v1/places";
const SWISS_DEPARTURES_PATH = "/api/v1/places/swiss-departures";
const ME_PATH = "/api/v1/me";
const STATIONS_PATH = "/api/v1/trains/stations";
const CONNECTIONS_PATH = "/api/v1/trains/connections";
const FLIGHT_ESTIMATES_PATH = "/api/v1/flights/estimates";
const PARTNER_LINK_PATH = "/api/v1/flights/partner-link";
const SEARCH_LINK_PATH = "/api/v1/flights/search-link";
const FLIGHT_OBSERVATIONS_PATH = "/api/v1/flights/observations";

/** What the backend says is available, and whether this is a guest; read by `toMe` (missing or not `true`: false). */
type Availability =
  | "guest"
  | "partner_links_available"
  | "search_links_available"
  | "flights_available"
  | "trains_available";
/** The parts of GET/PATCH /api/v1/me that must be there; without the availability fields
 * an answer still opens the app. */
type MeBody = Omit<Me, Availability> & Partial<Record<Availability, unknown>>;

function isMe(value: unknown): value is MeBody {
  if (typeof value !== "object" || value === null) return false;
  const me = value as Record<string, unknown>;
  return (
    typeof me.language === "string" &&
    (LANGUAGES as readonly string[]).includes(me.language) &&
    (me.home_airport === null || typeof me.home_airport === "string") &&
    (me.home_airport_place === null || isPlace(me.home_airport_place))
  );
}

/** A checked answer as `Me`: something is available only for exactly `true`. */
function toMe(body: MeBody): Me {
  return {
    guest: body.guest === true,
    language: body.language,
    home_airport: body.home_airport,
    home_airport_place: body.home_airport_place,
    partner_links_available: body.partner_links_available === true,
    search_links_available: body.search_links_available === true,
    flights_available: body.flights_available === true,
    trains_available: body.trains_available === true,
  };
}

function isSessionResponse(value: unknown): value is SessionResponse {
  if (typeof value !== "object" || value === null) return false;
  const body = value as Record<string, unknown>;
  return (
    typeof body.access_token === "string" &&
    body.access_token.length > 0 &&
    body.token_type === "bearer" &&
    typeof body.expires_in === "number" &&
    Number.isFinite(body.expires_in) &&
    body.expires_in > 0
  );
}

function isPlace(value: unknown): value is Place {
  if (typeof value !== "object" || value === null) return false;
  const place = value as Record<string, unknown>;
  return (
    typeof place.code === "string" &&
    (place.kind === "city" || place.kind === "airport") &&
    typeof place.name === "string" &&
    typeof place.display_name === "string" &&
    typeof place.display_lang === "string" &&
    typeof place.country === "string" &&
    (place.city_code === null || typeof place.city_code === "string") &&
    Array.isArray(place.airports) &&
    place.airports.every((code) => typeof code === "string")
  );
}

// --- Train answers, checked field by field: an answer of another shape is an error, never
// shown in part. Times must be ISO 8601 instants with an offset.

type Json = Record<string, unknown>;

const ISO_INSTANT = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})$/;

function isObject(value: unknown): value is Json {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isInstant(value: unknown): value is string {
  return typeof value === "string" && ISO_INSTANT.test(value) && !Number.isNaN(Date.parse(value));
}

const isString = (value: unknown): value is string => typeof value === "string";
const isBool = (value: unknown): value is boolean => typeof value === "boolean";
const isCount = (value: unknown): value is number =>
  typeof value === "number" && Number.isInteger(value) && value >= 0;
const orNull =
  <T,>(check: (value: unknown) => value is T) =>
  (value: unknown): value is T | null =>
    value === null || check(value);
/** An absolute https link (the backend's signed `/out` link). */
const isHttpsLink = (value: unknown): value is string =>
  typeof value === "string" && value.startsWith("https://");
const isNumber = (value: unknown): value is number =>
  typeof value === "number" && Number.isFinite(value);
const listOf =
  <T,>(check: (value: unknown) => value is T) =>
  (value: unknown): value is T[] =>
    Array.isArray(value) && value.every(check);

function isStation(value: unknown): value is Station {
  return (
    isObject(value) &&
    isString(value.id) &&
    value.id.length > 0 &&
    isString(value.name) &&
    value.name.length > 0 &&
    orNull(isString)(value.display_name) &&
    orNull(isNumber)(value.latitude) &&
    orNull(isNumber)(value.longitude) &&
    listOf(isString)(value.modes)
  );
}

function isTrainTime(value: unknown): value is TrainTime {
  return isObject(value) && isInstant(value.timetabled) && orNull(isInstant)(value.estimated);
}

function isStopCall(value: unknown): value is StopCall {
  return (
    isObject(value) &&
    isString(value.stop_point_ref) &&
    isString(value.name) &&
    orNull(isString)(value.planned_quay) &&
    orNull(isString)(value.estimated_quay) &&
    orNull(isTrainTime)(value.arrival) &&
    orNull(isTrainTime)(value.departure) &&
    isBool(value.not_serviced)
  );
}

function isLegPlace(value: unknown): value is LegPlace {
  return (
    isObject(value) &&
    orNull(isString)(value.stop_point_ref) &&
    orNull(isString)(value.stop_place_ref) &&
    orNull(isString)(value.name)
  );
}

function isLeg(value: unknown): value is TrainLeg {
  if (!isObject(value) || !isString(value.leg_id)) return false;
  switch (value.kind) {
    case "timed":
      return (
        orNull(isCount)(value.duration_seconds) &&
        isStopCall(value.board) &&
        listOf(isStopCall)(value.intermediate) &&
        isStopCall(value.alight) &&
        orNull(isString)(value.mode) &&
        orNull(isString)(value.submode) &&
        isString(value.service_name) &&
        orNull(isString)(value.train_number) &&
        orNull(isString)(value.line_ref) &&
        isString(value.journey_ref) &&
        isString(value.operating_day) &&
        orNull(isString)(value.destination) &&
        isBool(value.cancelled) &&
        isBool(value.unplanned) &&
        isBool(value.deviation)
      );
    case "transfer":
      return (
        listOf(isString)(value.transfer_types) &&
        isLegPlace(value.start) &&
        isLegPlace(value.end) &&
        isCount(value.duration_seconds) &&
        orNull(isCount)(value.walk_duration_seconds)
      );
    case "unsupported":
      return isString(value.leg_type) && orNull(isCount)(value.duration_seconds);
    default:
      return false;
  }
}

function isConnection(value: unknown): value is TrainConnection {
  return (
    isObject(value) &&
    isString(value.trip_id) &&
    isInstant(value.start_time) &&
    isInstant(value.end_time) &&
    isCount(value.duration_seconds) &&
    isCount(value.transfers) &&
    listOf(isLeg)(value.legs) &&
    ["cancelled", "infeasible", "delayed", "deviation", "unplanned", "has_unsupported_legs"].every(
      (name) => isBool(value[name]),
    )
  );
}

/**
 * `sbb_url` is optional for the app: a missing value, or one
 * that is not an https link, becomes null — the connection is shown without the SBB
 * button instead of the whole answer being refused.
 */
function withSbbUrl(connection: TrainConnection): TrainConnection {
  const value: unknown = (connection as unknown as Json).sbb_url;
  return { ...connection, sbb_url: isHttpsLink(value) ? value : null };
}

function isRequested(value: unknown): value is RequestedDeparture {
  return (
    isObject(value) &&
    isString(value.local_date) &&
    isString(value.local_time) &&
    isInstant(value.departure) &&
    isString(value.utc_offset) &&
    isBool(value.ambiguous_time)
  );
}

function stationsFrom(body: unknown): Station[] {
  if (!isObject(body) || body.source !== TRAINS_SOURCE || !listOf(isStation)(body.stations)) {
    throw malformed(200);
  }
  return body.stations;
}

function connectionsFrom(body: unknown): ConnectionsResult {
  if (
    !isObject(body) ||
    body.source !== TRAINS_SOURCE ||
    !isRequested(body.requested) ||
    !listOf(isConnection)(body.connections) ||
    !isCount(body.skipped) ||
    !listOf(isString)(body.problem_codes)
  ) {
    throw malformed(200);
  }
  const result = body as unknown as ConnectionsResult;
  return { ...result, connections: result.connections.map(withSbbUrl) };
}

// --- Flight estimates, checked field by field like the train answers. An
// answer of another shape is an error, never shown in part.

/** A plain decimal as the backend writes it: digits, an optional fraction, no sign, no
 * exponent, no leading zero (except "0.x"). */
const DECIMAL = /^(0|[1-9]\d*)(\.\d+)?$/;

/**
 * Whether a decimal string is in 0 < amount <= MAX_FLIGHT_AMOUNT, decided on its digits:
 * the amount is never turned into a float (no rounding, no precision lost). Only the
 * integer part, at most a few digits, is compared as a number.
 */
export function isFlightAmount(value: unknown): value is string {
  if (typeof value !== "string") return false;
  const match = DECIMAL.exec(value);
  if (match === null) return false;
  const whole = match[1] ?? "";
  const fraction = (match[2] ?? "").slice(1);
  const fractionIsZero = /^0*$/.test(fraction);
  if (whole === "0" && fractionIsZero) return false; // 0, 0.0, 0.00 …
  if (whole.length > MAX_FLIGHT_AMOUNT.length) return false;
  const wholeNumber = Number(whole);
  const max = Number(MAX_FLIGHT_AMOUNT);
  return wholeNumber < max || (wholeNumber === max && fractionIsZero);
}

const FLIGHT_FIELDS = [
  "price_kind",
  "currency",
  "selected_date",
  "unsupported_reason",
  "amounts_shown",
  "selected",
  "other_dates",
];
const DAY_FIELDS = ["depart_date", "amount", "number_of_changes", "freshness", "observed_at", "observed_hours_ago"];
const UNSUPPORTED_REASONS: readonly unknown[] = ["unsupported_cabin", "unsupported_trip_type"];

/** Every named field is present (a missing one is not read as null). */
const hasFields = (value: Json, names: readonly string[]): boolean => names.every((name) => name in value);

function isDayEstimate(value: unknown): value is DayEstimate {
  return (
    isObject(value) &&
    hasFields(value, DAY_FIELDS) &&
    isIsoDate(value.depart_date) &&
    // A decimal string, or null when the backend hides amounts; the field
    // itself must be there (hasFields) and nothing else is accepted.
    (value.amount === null || isFlightAmount(value.amount)) &&
    orNull(isCount)(value.number_of_changes) &&
    hasServerFreshness(value)
  );
}

/**
 * An amount comes only with the backend's permission to show it — its class
 * ("t1" | "t2"), the observation time in UTC and the whole hours since, within that
 * class's bounds; a day without an amount has all three null. Anything else (an amount
 * without a class, a class without an amount, an hour count outside its class) makes the
 * whole answer malformed: the app never decides an age, and never shows an amount the
 * backend did not clear.
 */
function hasServerFreshness(day: Json): boolean {
  if (day.amount === null) {
    return day.freshness === null && day.observed_at === null && day.observed_hours_ago === null;
  }
  if (day.freshness !== "t1" && day.freshness !== "t2") return false;
  const bounds = FRESHNESS_HOURS[day.freshness];
  return (
    isInstant(day.observed_at) &&
    day.observed_at.endsWith("Z") &&
    isCount(day.observed_hours_ago) &&
    day.observed_hours_ago >= bounds.min &&
    day.observed_hours_ago <= bounds.max
  );
}

/** Only the fields of the contract are kept: nothing else of an answer reaches the app. */
function dayEstimate(day: DayEstimate): DayEstimate {
  return {
    depart_date: day.depart_date,
    amount: day.amount,
    number_of_changes: day.number_of_changes,
    freshness: day.freshness,
    observed_at: day.observed_at,
    observed_hours_ago: day.observed_hours_ago,
  };
}

function flightEstimatesFrom(body: unknown): FlightEstimates {
  if (
    !isObject(body) ||
    !hasFields(body, FLIGHT_FIELDS) ||
    body.price_kind !== FLIGHT_PRICE_KIND ||
    body.currency !== FLIGHT_CURRENCY ||
    !isIsoDate(body.selected_date) ||
    !(body.unsupported_reason === null || UNSUPPORTED_REASONS.includes(body.unsupported_reason)) ||
    !isBool(body.amounts_shown) ||
    !orNull(isDayEstimate)(body.selected) ||
    !listOf(isDayEstimate)(body.other_dates)
  ) {
    throw malformed(200);
  }
  const selectedDate = body.selected_date;
  const selected = body.selected;
  const others = body.other_dates;
  // The backend's rules: an unsupported mode has no estimates; `selected` is exactly the
  // chosen day; the other days are in its month, without it, strictly ascending
  // (YYYY-MM-DD strings sort as dates).
  const month = selectedDate.slice(0, 7);
  const amountsShown = body.amounts_shown;
  const consistent =
    // Amounts switched off by the policy: not one amount may come.
    (amountsShown || ((selected === null || selected.amount === null) && others.every((day) => day.amount === null))) &&
    (body.unsupported_reason === null || (selected === null && others.length === 0)) &&
    (selected === null || selected.depart_date === selectedDate) &&
    others.every(
      (day, index) =>
        day.depart_date !== selectedDate &&
        day.depart_date.slice(0, 7) === month &&
        (index === 0 || (others[index - 1]?.depart_date ?? "") < day.depart_date),
    );
  if (!consistent) throw malformed(200);
  return {
    price_kind: FLIGHT_PRICE_KIND,
    currency: FLIGHT_CURRENCY,
    selected_date: selectedDate,
    unsupported_reason: body.unsupported_reason as FlightEstimates["unsupported_reason"],
    amounts_shown: amountsShown,
    selected: selected === null ? null : dayEstimate(selected),
    other_dates: others.map(dayEstimate),
  };
}

// --- Flight observations ---------------------------------------------------

const IATA_CODE = /^[A-Z]{3}$/;
const LOCAL_TIME = /^(\d{4}-\d{2}-\d{2})T\d{2}:\d{2}$/;
const MAX_OFFSET_MINUTES = 14 * 60;
const OBSERVATION_FIELDS = [
  "price_kind",
  "currency",
  "trip_type",
  "depart_date",
  "return_date",
  "status",
  "amounts_shown",
  "observations",
];
const OBSERVATION_ITEM_FIELDS = [
  "amount",
  "freshness",
  "observed_at",
  "observed_hours_ago",
  "baggage",
  "outbound",
  "inbound",
];
const isIata = (value: unknown): value is string => typeof value === "string" && IATA_CODE.test(value);

function isAirportTime(value: unknown): value is AirportTime {
  return (
    isObject(value) &&
    hasFields(value, ["local", "utc_offset_minutes"]) &&
    typeof value.local === "string" &&
    LOCAL_TIME.test(value.local) &&
    isIsoDate(value.local.slice(0, 10)) &&
    typeof value.utc_offset_minutes === "number" &&
    Number.isInteger(value.utc_offset_minutes) &&
    Math.abs(value.utc_offset_minutes) <= MAX_OFFSET_MINUTES
  );
}

function isObservationLeg(value: unknown): value is ObservationLeg {
  return (
    isObject(value) &&
    hasFields(value, ["origin", "destination", "departure", "arrival", "carrier", "flight_number"]) &&
    isIata(value.origin) &&
    isIata(value.destination) &&
    isAirportTime(value.departure) &&
    isAirportTime(value.arrival) &&
    orNull(isString)(value.carrier) &&
    orNull(isString)(value.flight_number)
  );
}

function isObservationConnection(value: unknown): value is ObservationConnection {
  return (
    isObject(value) &&
    hasFields(value, ["arrival_airport", "departure_airport", "minutes", "airport_change"]) &&
    isIata(value.arrival_airport) &&
    isIata(value.departure_airport) &&
    isCount(value.minutes) &&
    isBool(value.airport_change) &&
    value.airport_change === (value.arrival_airport !== value.departure_airport)
  );
}

function isObservationDirection(value: unknown): value is ObservationDirection {
  return (
    isObject(value) &&
    hasFields(value, ["departure", "arrival", "duration_minutes", "legs", "connections"]) &&
    isAirportTime(value.departure) &&
    isAirportTime(value.arrival) &&
    isCount(value.duration_minutes) &&
    listOf(isObservationLeg)(value.legs) &&
    value.legs.length > 0 &&
    listOf(isObservationConnection)(value.connections) &&
    value.connections.length === value.legs.length - 1
  );
}

function isFlightObservation(value: unknown): value is FlightObservation {
  return (
    isObject(value) &&
    hasFields(value, OBSERVATION_ITEM_FIELDS) &&
    (value.amount === null || isFlightAmount(value.amount)) &&
    hasServerFreshness(value) &&
    (value.baggage === "included" || value.baggage === "unknown") &&
    isObservationDirection(value.outbound) &&
    orNull(isObservationDirection)(value.inbound)
  );
}

const localDay = (time: AirportTime): string => time.local.slice(0, 10);

function observationDirection(direction: ObservationDirection): ObservationDirection {
  const time = (value: AirportTime): AirportTime => ({ local: value.local, utc_offset_minutes: value.utc_offset_minutes });
  return {
    departure: time(direction.departure),
    arrival: time(direction.arrival),
    duration_minutes: direction.duration_minutes,
    legs: direction.legs.map((leg) => ({
      origin: leg.origin,
      destination: leg.destination,
      departure: time(leg.departure),
      arrival: time(leg.arrival),
      carrier: leg.carrier,
      flight_number: leg.flight_number,
    })),
    connections: direction.connections.map((item) => ({
      arrival_airport: item.arrival_airport,
      departure_airport: item.departure_airport,
      minutes: item.minutes,
      airport_change: item.airport_change,
    })),
  };
}

/**
 * The answer of POST /api/v1/flights/observations, checked against the backend's rules:
 * one way has no return and no inbound, a round trip both; each outbound leaves on the
 * departure day and each inbound on the return day (airport time); "found" exactly when
 * observations are listed; with amounts switched off, not one amount. Anything else is
 * a malformed answer: nothing of it is shown. Only the fields of the contract are kept.
 */
function flightObservationsFrom(body: unknown): FlightObservations {
  if (
    !isObject(body) ||
    !hasFields(body, OBSERVATION_FIELDS) ||
    body.price_kind !== OBSERVATION_PRICE_KIND ||
    body.currency !== FLIGHT_CURRENCY ||
    (body.trip_type !== "one_way" && body.trip_type !== "round_trip") ||
    !isIsoDate(body.depart_date) ||
    !orNull(isIsoDate)(body.return_date) ||
    (body.status !== "found" && body.status !== "no_data" && body.status !== "stale") ||
    !isBool(body.amounts_shown) ||
    !listOf(isFlightObservation)(body.observations)
  ) {
    throw malformed(200);
  }
  const oneWay = body.trip_type === "one_way";
  const departDate = body.depart_date;
  const returnDate = body.return_date;
  const items = body.observations;
  const consistent =
    oneWay === (returnDate === null) &&
    (body.status === "found") === items.length > 0 &&
    (body.amounts_shown || items.every((item) => item.amount === null)) &&
    items.every(
      (item) =>
        localDay(item.outbound.departure) === departDate &&
        (oneWay
          ? item.inbound === null
          : item.inbound !== null && returnDate !== null && localDay(item.inbound.departure) === returnDate),
    );
  if (!consistent) throw malformed(200);
  return {
    price_kind: OBSERVATION_PRICE_KIND,
    currency: FLIGHT_CURRENCY,
    trip_type: body.trip_type as FlightObservations["trip_type"],
    depart_date: departDate,
    return_date: returnDate,
    status: body.status as FlightObservations["status"],
    amounts_shown: body.amounts_shown,
    observations: items.map((item) => ({
      amount: item.amount,
      freshness: item.freshness,
      observed_at: item.observed_at,
      observed_hours_ago: item.observed_hours_ago,
      baggage: item.baggage,
      outbound: observationDirection(item.outbound),
      inbound: item.inbound === null ? null : observationDirection(item.inbound),
    })),
  };
}

const OUT_PATH = "/out";
const OUT_PARAMETERS = ["exp", "sig", "u"];

/**
 * A signed `/out` link of the backend: an absolute https URL whose path is
 * exactly `/out`, with exactly the parameters `u`, `exp` and `sig`, once each, and
 * nothing else (no user info, port or fragment). Where it leads is decided by the backend
 * (its approved host lists and the signature); the app never opens anything else.
 */
export function isOutLink(value: unknown): value is string {
  if (typeof value !== "string" || !value.startsWith("https://") || value.length > 4096) return false;
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    return false;
  }
  if (url.protocol !== "https:" || url.username !== "" || url.password !== "" || url.port !== "") return false;
  if (url.pathname !== OUT_PATH || url.hash !== "" || !value.startsWith(`https://${url.host}${OUT_PATH}?`)) {
    return false;
  }
  const names = [...url.searchParams.keys()];
  return (
    names.length === OUT_PARAMETERS.length &&
    [...names].sort().join() === OUT_PARAMETERS.join() &&
    names.every((name) => (url.searchParams.get(name) ?? "") !== "")
  );
}

/** The app's own https origin, or null (then no partner link is accepted). */
function appOrigin(): string | null {
  const location = typeof window === "undefined" ? undefined : window.location;
  return location?.protocol === "https:" ? location.origin : null;
}

/** `{"url": <signed /out link on linkOrigin> | null}`: anything else is an unusable
 * answer, so a link to another site is never kept, shown or opened. */
function partnerLinkFrom(body: unknown, linkOrigin: string | null): string | null {
  if (!isObject(body) || !hasFields(body, ["url"])) throw malformed(200);
  if (body.url === null) return null;
  if (!isOutLink(body.url) || linkOrigin === null || new URL(body.url).origin !== linkOrigin) {
    throw malformed(200);
  }
  return body.url;
}

/** The website's `{"url": …, "partner": boolean}`: the same checks, and the kind is stated. */
function searchLinkFrom(body: unknown, linkOrigin: string | null): SearchLink | null {
  const url = partnerLinkFrom(body, linkOrigin);
  const partner = (body as { partner?: unknown }).partner;
  if (typeof partner !== "boolean") throw malformed(200);
  return url === null ? null : { url, partner };
}

function malformed(status: number): ApiError {
  return new ApiError("server", status, "unexpected_response", false);
}

/** The `items` of a places response ({"items": [Place, ...]}), checked item by item. */
function placesFrom(body: unknown): Place[] {
  if (
    typeof body !== "object" ||
    body === null ||
    !Array.isArray((body as { items?: unknown }).items)
  ) {
    throw malformed(200);
  }
  const items = (body as { items: unknown[] }).items;
  if (!items.every(isPlace)) throw malformed(200);
  return items;
}

export function createApiClient(options: ApiClientOptions): ApiClient {
  const fetchImpl: typeof fetch = options.fetchImpl ?? ((input, init) => fetch(input, init));
  const now = options.now ?? (() => Date.now());
  const baseUrl = options.baseUrl ?? "";
  const linkOrigin = options.linkOrigin === undefined ? appOrigin() : options.linkOrigin;
  const session = new SessionStore();
  let pendingExchange: Promise<string> | null = null;

  async function exchange(): Promise<string> {
    const initData = options.getInitData();
    const [path, body] = initData === null ? [GUEST_PATH, {}] : [AUTH_PATH, { init_data: initData }];
    let response: Response;
    try {
      response = await fetchImpl(`${baseUrl}${path}`, {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify(body),
        credentials: "omit",
        cache: "no-store",
      });
    } catch {
      throw networkError();
    }
    if (!response.ok) throw await errorFromResponse(response, now());
    let answer: unknown;
    try {
      answer = await response.json();
    } catch {
      throw malformed(response.status);
    }
    if (!isSessionResponse(answer)) throw malformed(response.status);
    session.set(answer.access_token, answer.expires_in, now());
    return answer.access_token;
  }

  /** A valid token; concurrent callers share one exchange. */
  function token(): Promise<string> {
    const current = session.get(now());
    if (current !== null) return Promise.resolve(current);
    pendingExchange ??= exchange().finally(() => {
      pendingExchange = null;
    });
    return pendingExchange;
  }

  async function authorizedRequest(
    method: "GET" | "PATCH" | "POST",
    path: string,
    { signal, body }: { signal?: AbortSignal; body?: unknown } = {},
  ): Promise<unknown> {
    const headers: Record<string, string> = { Accept: "application/json" };
    if (options.getLanguage !== undefined && options.getInitData() === null) {
      headers["Accept-Language"] = options.getLanguage();
    }
    if (body !== undefined) headers["Content-Type"] = "application/json";
    for (let attempt = 0; attempt < 2; attempt += 1) {
      const bearer = await token();
      let response: Response;
      try {
        response = await fetchImpl(`${baseUrl}${path}`, {
          method,
          headers: { ...headers, Authorization: `Bearer ${bearer}` },
          body: body === undefined ? undefined : JSON.stringify(body),
          credentials: "omit",
          cache: "no-store",
          signal,
        });
      } catch (error) {
        if (isAbortError(error)) throw error;
        throw networkError();
      }
      if (response.status === 401 && attempt === 0) {
        // Expired, or the user was deleted: one new exchange. A session another request
        // has renewed meanwhile is kept: this late 401 is about the old token.
        if (session.get(now()) === bearer) session.clear();
        continue;
      }
      if (!response.ok) throw await errorFromResponse(response, now());
      try {
        return await response.json();
      } catch (error) {
        if (isAbortError(error)) throw error;
        throw malformed(response.status);
      }
    }
    throw new ApiError("unauthorized", 401, "unauthorized", false);
  }

  function requestLink(path: string, request: PartnerLinkRequest, signal?: AbortSignal): Promise<unknown> {
    // Exactly the eight fields of the backend's request, whatever else `request` carries.
    const body: PartnerLinkRequest = {
      origin: request.origin,
      destination: request.destination,
      depart_date: request.depart_date,
      return_date: request.return_date,
      cabin: request.cabin,
      adults: request.adults,
      children: request.children,
      infants: request.infants,
    };
    return authorizedRequest("POST", path, { signal, body });
  }

  return {
    async authenticate() {
      await token();
    },

    async searchPlaces({ q, kind, limit, signal }) {
      const params = new URLSearchParams({ q });
      if (kind !== undefined) params.set("kind", kind);
      if (limit !== undefined) params.set("limit", String(limit));
      const body = await authorizedRequest("GET", `${PLACES_PATH}?${params.toString()}`, {
        signal,
      });
      return placesFrom(body);
    },

    async getSwissDepartures(signal) {
      const places = placesFrom(await authorizedRequest("GET", SWISS_DEPARTURES_PATH, { signal }));
      // One side of every route: only airports can be offered there.
      if (!places.every((place) => place.kind === "airport")) throw malformed(200);
      // Without them no route can be built: a failure to load (retryable), never an
      // empty choice.
      if (places.length === 0) throw new ApiError("unavailable", 200, "no_swiss_departures", true);
      return places;
    },

    async getMe(signal) {
      const body = await authorizedRequest("GET", ME_PATH, { signal });
      if (!isMe(body)) throw malformed(200);
      return toMe(body);
    },

    async updateMe(update) {
      const body = await authorizedRequest("PATCH", ME_PATH, { body: update });
      if (!isMe(body)) throw malformed(200);
      return toMe(body);
    },

    async searchStations({ q, limit, signal }) {
      const params = new URLSearchParams({ q });
      if (limit !== undefined) params.set("limit", String(limit));
      return stationsFrom(
        await authorizedRequest("GET", `${STATIONS_PATH}?${params.toString()}`, { signal }),
      );
    },

    async searchConnections({ from, to, date, time, limit, signal }) {
      // The station ids and names exactly as /stations returned them.
      const params = new URLSearchParams({
        from: from.id,
        from_name: from.name,
        to: to.id,
        to_name: to.name,
        date,
        time,
      });
      if (limit !== undefined) params.set("limit", String(limit));
      return connectionsFrom(
        await authorizedRequest("GET", `${CONNECTIONS_PATH}?${params.toString()}`, { signal }),
      );
    },

    async getFlightEstimates(request, signal) {
      // Exactly the five fields of the backend's request, whatever else `request` carries
      // (no passengers, no return date).
      const body: FlightEstimatesRequest = {
        origin: request.origin,
        destination: request.destination,
        selected_date: request.selected_date,
        cabin: request.cabin,
        one_way: request.one_way,
      };
      return flightEstimatesFrom(
        await authorizedRequest("POST", FLIGHT_ESTIMATES_PATH, { signal, body }),
      );
    },
    getPartnerLink: async (request, signal) =>
      partnerLinkFrom(await requestLink(PARTNER_LINK_PATH, request, signal), linkOrigin),
    getSearchLink: async (request, signal) =>
      searchLinkFrom(await requestLink(SEARCH_LINK_PATH, request, signal), linkOrigin),
    async getFlightObservations(request, signal) {
      // Exactly the four fields of the backend's request, whatever else `request` carries.
      const body: FlightObservationsRequest = {
        origin: request.origin,
        destination: request.destination,
        depart_date: request.depart_date,
        return_date: request.return_date,
      };
      return flightObservationsFrom(
        await authorizedRequest("POST", FLIGHT_OBSERVATIONS_PATH, { signal, body }),
      );
    },
    clearSession() {
      session.clear();
    },
  };
}
