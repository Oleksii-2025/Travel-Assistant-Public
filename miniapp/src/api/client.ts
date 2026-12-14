/**
 * Client of the backend API (same origin: relative URLs, no CORS). Flow: 1. POST
 * /api/v1/auth/telegram with the raw initData → a Bearer session token, kept in memory by
 * SessionStore; 2. private requests carry `Authorization: Bearer <token>` (never a URL
 * parameter); 3. a 401 from a private request clears the token, exchanges the current initData
 * once more and repeats the request once; a second failure is reported as "unauthorized" (the
 * app then asks to reopen the Mini App: initData is valid for one hour only). Nothing here
 * logs: no console calls, and errors carry only their kind and status.
 */

import { ApiError, errorFromResponse, isAbortError, networkError } from "./errors";
import { SessionStore } from "./session";
import { LANGUAGES } from "../i18n/messages";
import { isIsoDate } from "../features/flights/dates";
import {
  FLIGHT_CURRENCY,
  FLIGHT_PRICE_KIND,
  MAX_FLIGHT_AMOUNT,
  TRAINS_SOURCE,
  type ConnectionsQuery,
  type ConnectionsResult,
  type DayEstimate,
  type FlightEstimates,
  type FlightEstimatesRequest,
  type LegPlace,
  type Me,
  type MeUpdate,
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
  fetchImpl?: typeof fetch;
  /** Milliseconds since the epoch (tests pass a fixed clock). */
  now?: () => number;
  /** Prefix of the API paths; "" for the same origin. */
  baseUrl?: string;
}

export interface ApiClient {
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
  /** Forget the session (e.g. before retrying from scratch). */
  clearSession(): void;
}

const AUTH_PATH = "/api/v1/auth/telegram";
const PLACES_PATH = "/api/v1/places";
const SWISS_DEPARTURES_PATH = "/api/v1/places/swiss-departures";
const ME_PATH = "/api/v1/me";
const STATIONS_PATH = "/api/v1/trains/stations";
const CONNECTIONS_PATH = "/api/v1/trains/connections";
const FLIGHT_ESTIMATES_PATH = "/api/v1/flights/estimates";

function isMe(value: unknown): value is Me {
  if (typeof value !== "object" || value === null) return false;
  const me = value as Record<string, unknown>;
  return (
    typeof me.language === "string" &&
    (LANGUAGES as readonly string[]).includes(me.language) &&
    (me.home_airport === null || typeof me.home_airport === "string") &&
    (me.home_airport_place === null || isPlace(me.home_airport_place))
  );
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

const FLIGHT_FIELDS = ["price_kind", "currency", "selected_date", "unsupported_reason", "selected", "other_dates"];
const DAY_FIELDS = ["depart_date", "amount", "number_of_changes"];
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
    orNull(isCount)(value.number_of_changes)
  );
}

/** Only the fields of the contract are kept: nothing else of an answer reaches the app. */
function dayEstimate(day: DayEstimate): DayEstimate {
  return { depart_date: day.depart_date, amount: day.amount, number_of_changes: day.number_of_changes };
}

function flightEstimatesFrom(body: unknown): FlightEstimates {
  if (
    !isObject(body) ||
    !hasFields(body, FLIGHT_FIELDS) ||
    body.price_kind !== FLIGHT_PRICE_KIND ||
    body.currency !== FLIGHT_CURRENCY ||
    !isIsoDate(body.selected_date) ||
    !(body.unsupported_reason === null || UNSUPPORTED_REASONS.includes(body.unsupported_reason)) ||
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
  const consistent =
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
    selected: selected === null ? null : dayEstimate(selected),
    other_dates: others.map(dayEstimate),
  };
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
  const session = new SessionStore();
  let pendingExchange: Promise<string> | null = null;

  async function exchange(): Promise<string> {
    const initData = options.getInitData();
    if (initData === null) {
      throw new ApiError("unauthorized", null, "no_init_data", false);
    }
    let response: Response;
    try {
      response = await fetchImpl(`${baseUrl}${AUTH_PATH}`, {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ init_data: initData }),
        credentials: "omit",
        cache: "no-store",
      });
    } catch {
      throw networkError();
    }
    if (!response.ok) throw await errorFromResponse(response, now());
    let body: unknown;
    try {
      body = await response.json();
    } catch {
      throw malformed(response.status);
    }
    if (!isSessionResponse(body)) throw malformed(response.status);
    session.set(body.access_token, body.expires_in, now());
    return body.access_token;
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
        session.clear();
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
      return body;
    },

    async updateMe(update) {
      const body = await authorizedRequest("PATCH", ME_PATH, { body: update });
      if (!isMe(body)) throw malformed(200);
      return body;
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
    clearSession() {
      session.clear();
    },
  };
}
