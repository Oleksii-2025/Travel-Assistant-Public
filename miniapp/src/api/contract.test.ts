// @vitest-environment node
/**
 * The contract between the backend API and the Mini App.
 *
 * `src/test/contract/api-contract.json` is written by the backend
 * (backend/tests/test_api_contract.py): the JSON Schema of every response body the app
 * reads, taken from the backend's response models, and real answers of the backend for
 * every endpoint and every error the app tells apart. Here the same file is checked
 * against the app:
 *
 * - the API client accepts every backend answer and returns it unchanged, and refuses
 *   an answer with any field missing or of another type (so a backend change that the
 *   app cannot read fails here, not in Telegram);
 * - the client asks with exactly the parameters the backend's examples were made with;
 * - every backend error becomes the error kind the screens expect;
 * - the test backend of the app (`src/test/fakeBackend.ts`) answers in the same shapes,
 *   so the screen tests built on it test answers the real backend can give.
 */

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

import {
  BERN,
  BSL,
  CDG,
  DIRECT,
  GVA,
  INIT_DATA,
  OLTEN,
  ORY,
  PAR,
  SWISS_DEPARTURES,
  VIA_OLTEN,
  ZRH,
  ZURICH_HB,
  apiError,
  connections,
  fakeFetch,
  flightEstimates,
  flightObservations,
  json,
  partnerLink,
  searchLink,
  me,
  places,
  session,
  stations,
} from "../test/fakeBackend";
import { validate, type Schema } from "../test/jsonSchema";
import { createApiClient, type ApiClient } from "./client";
import { ApiError, errorFromResponse, type ApiErrorKind } from "./errors";
import type {
  FlightEstimatesRequest,
  FlightObservationsRequest,
  MeUpdate,
  PartnerLinkRequest,
  Station,
} from "./types";

interface Example {
  name: string;
  origin: "api" | "model";
  method: string;
  route: string;
  /** Query parameters (strings) or a JSON body (the flight request has a boolean). */
  request: Record<string, string>;
  status: number;
  headers: Record<string, string>;
  schema: string;
  body: unknown;
}

interface Contract {
  schemas: Record<string, Schema>;
  examples: Example[];
}

const CONTRACT: Contract = JSON.parse(
  readFileSync(fileURLToPath(new URL("../test/contract/api-contract.json", import.meta.url)), "utf-8"),
) as Contract;

const SUCCESS = CONTRACT.examples.filter((example) => example.status === 200);
const ERRORS = CONTRACT.examples.filter((example) => example.status !== 200);
const SESSION = CONTRACT.examples.find((example) => example.name === "auth.session");

function schema(name: string): Schema {
  const found = CONTRACT.schemas[name];
  if (found === undefined) throw new Error(`no schema ${name}`);
  return found;
}

function clone<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T;
}

/** A client whose fetch answers the session exchange with the backend's session answer
 * and every other request with `body` (status 200). */
function clientAnswering(body: unknown, initData: string | null = INIT_DATA) {
  const fake = fakeFetch((url) =>
    url.startsWith("/api/v1/auth/") ? json(200, SESSION?.body) : json(200, body),
  );
  // The origin of the backend's MINIAPP_URL in the contract: its /out links are on it.
  const api = createApiClient({
    getInitData: () => initData,
    fetchImpl: fake.fetchImpl,
    linkOrigin: "https://app.example.test",
  });
  return { api, calls: fake.calls };
}

function station(id: string, name: string): Station {
  return { id, name, display_name: null, latitude: null, longitude: null, modes: [] };
}

/** How the app calls each route of the contract, and which part of the backend's answer
 * the client returns. A route the app does not call yet fails the test below. */
const CALLS: Record<string, (api: ApiClient, example: Example) => Promise<unknown>> = {
  "POST /api/v1/auth/telegram": async (api) => {
    await api.authenticate();
    return undefined;
  },
  // The website without Telegram; the client asks for a guest session itself.
  "POST /api/v1/auth/guest": async (api) => {
    await api.authenticate();
    return undefined;
  },
  "GET /api/v1/places": (api, { request }) => api.searchPlaces({ q: request.q ?? "Paris" }),
  "GET /api/v1/places/swiss-departures": (api) => api.getSwissDepartures(),
  "GET /api/v1/me": (api) => api.getMe(),
  "PATCH /api/v1/me": (api, { request }) => api.updateMe(request as MeUpdate),
  "GET /api/v1/trains/stations": (api, { request }) => api.searchStations({ q: request.q ?? "Bern" }),
  "GET /api/v1/trains/connections": (api, { request }) =>
    api.searchConnections({
      from: station(request.from ?? "8503000", request.from_name ?? "Zürich HB"),
      to: station(request.to ?? "8507000", request.to_name ?? "Bern"),
      date: request.date ?? "2026-12-09",
      time: request.time ?? "08:00",
    }),
  // The JSON body exactly as the backend was asked (five fields, one a boolean).
  "POST /api/v1/flights/estimates": (api, { request }) =>
    api.getFlightEstimates(request as unknown as FlightEstimatesRequest),
  // The JSON body exactly as the backend was asked (eight fields).
  "POST /api/v1/flights/search-link": (api, { request }) =>
    api.getSearchLink(request as unknown as PartnerLinkRequest),
  "POST /api/v1/flights/partner-link": (api, { request }) =>
    api.getPartnerLink(request as unknown as PartnerLinkRequest),
  // The JSON body exactly as the backend was asked (four fields).
  "POST /api/v1/flights/observations": (api, { request }) =>
    api.getFlightObservations(request as unknown as FlightObservationsRequest),
};

/** What the client returns for a successful answer. */
function returned(example: Example): unknown {
  const body = example.body as Record<string, unknown>;
  switch (example.route) {
    case "/api/v1/auth/telegram":
    case "/api/v1/auth/guest":
      return undefined;
    case "/api/v1/places":
    case "/api/v1/places/swiss-departures":
      return body.items;
    case "/api/v1/trains/stations":
      return body.stations;
    case "/api/v1/flights/partner-link":
      return body.url;
    case "/api/v1/flights/search-link":
      return body.url === null ? null : { url: body.url, partner: body.partner };
    default:
      return body;
  }
}

function call(example: Example): (api: ApiClient) => Promise<unknown> {
  const run = CALLS[`${example.method} ${example.route}`];
  if (run === undefined) throw new Error(`the app has no call for ${example.method} ${example.route}`);
  return (api) => run(api, example);
}

async function failure(promise: Promise<unknown>): Promise<ApiError> {
  try {
    await promise;
  } catch (error) {
    expect(error).toBeInstanceOf(ApiError);
    return error as ApiError;
  }
  throw new Error("expected the call to fail");
}

/** One change per field of the answer (first place a field appears): the field removed,
 * or its value replaced by one of another type (a string by a number, null by a list,
 * anything else by a string). Every change breaks the schema. */
function* breakages(body: unknown): Generator<{ path: string; body: unknown }> {
  const seen = new Set<string>();
  function* walk(value: unknown, at: (string | number)[], key: string): Generator<{ path: string; body: unknown }> {
    if (Array.isArray(value)) {
      for (const [index, item] of value.entries()) yield* walk(item, [...at, index], `${key}[]`);
      return;
    }
    if (typeof value !== "object" || value === null) return;
    for (const [name, item] of Object.entries(value)) {
      const field = `${key}.${name}`;
      if (!seen.has(field)) {
        seen.add(field);
        for (const kind of ["removed", "retyped"] as const) {
          const changed = clone(body);
          let parent = changed as Record<string | number, unknown>;
          for (const step of at) parent = parent[step] as Record<string | number, unknown>;
          if (kind === "removed") delete parent[name];
          else parent[name] = typeof item === "string" ? 1 : item === null ? [] : "unexpected";
          yield { path: `${field} ${kind}`, body: changed };
        }
      }
      yield* walk(item, [...at, name], field);
    }
  }
  yield* walk(body, [], "$");
}

describe("the contract file", () => {
  it("has the backend's answers for every route the app calls and each error it tells apart", () => {
    const routes = new Set(SUCCESS.map((example) => `${example.method} ${example.route}`));
    expect([...routes].sort()).toEqual(Object.keys(CALLS).sort());
    expect(SESSION).toBeDefined();
    expect(ERRORS.length).toBeGreaterThan(0);
  });

  it("every backend example follows the backend's schema", () => {
    for (const example of CONTRACT.examples) {
      expect(validate(schema(example.schema), example.body), example.name).toEqual([]);
    }
  });

  it("the schema check refuses a missing, an unknown and a retyped field", () => {
    const places = schema("PlacesResponse");
    const item = { ...GVA };
    expect(validate(places, { items: [item] })).toEqual([]);
    const missing: Record<string, unknown> = { ...item };
    delete missing.city_code;
    expect(validate(places, { items: [missing] })).not.toEqual([]);
    expect(validate(places, { items: [{ ...item, price: 1 }] })).not.toEqual([]);
    expect(validate(places, { items: [{ ...item, airports: "CDG" }] })).not.toEqual([]);
    expect(validate(schema("ConnectionsResponse"), { ...connectionsBody(), extra: true })).not.toEqual([]);
  });
});

/** Fields the backend always sends but the app may do without:
 * `sbb_url` of a connection — read as null when missing or not an https link. */
const OPTIONAL_FOR_THE_APP = /^\$\.connections\[\]\.sbb_url /;
/** `partner_links_available`, `flights_available` and
 * `trains_available` of GET/PATCH /me — missing or not a boolean is read as false (not
 * offered); the language and the airport are still shown. */
const READ_AS_FALSE = /^\$\.(guest|(?:partner_links|search_links|flights|trains)_available) /;

function connectionsBody(): Record<string, unknown> {
  const example = SUCCESS.find((item) => item.name === "connections.search");
  return clone(example?.body) as Record<string, unknown>;
}

describe("the API client reads every backend answer", () => {
  it.each(SUCCESS.map((example) => [example.name, example] as const))(
    "%s: accepted and returned unchanged",
    async (_name, example) => {
      const { api } = clientAnswering(example.body);
      await expect(call(example)(api)).resolves.toEqual(returned(example));
    },
  );

  it.each(SUCCESS.filter((e) => !e.route.startsWith("/api/v1/auth/")).map((e) => [e.name, e] as const))(
    "%s: a missing or retyped field is refused, never shown in part",
    async (_name, example) => {
      let count = 0;
      for (const broken of breakages(example.body)) {
        count += 1;
        expect(validate(schema(example.schema), broken.body), broken.path).not.toEqual([]);
        const { api } = clientAnswering(broken.body);
        const available = READ_AS_FALSE.exec(broken.path)?.[1];
        if (available !== undefined) {
          const result = (await call(example)(api)) as Record<string, unknown>;
          expect(result[available], broken.path).toBe(false);
          continue;
        }
        if (OPTIONAL_FOR_THE_APP.test(broken.path)) {
          // A missing or unusable SBB link is read as null; the rest is shown.
          const result = (await call(example)(api)) as { connections: { sbb_url: unknown }[] };
          expect(result.connections[0]?.sbb_url, broken.path).toBeNull();
          continue;
        }
        const error = await failure(call(example)(api));
        expect([error.kind, error.code], broken.path).toEqual(["server", "unexpected_response"]);
      }
      expect(count).toBeGreaterThan(0);
    },
  );

  it("the session answer: a missing or retyped field is refused", async () => {
    for (const broken of breakages(SESSION?.body)) {
      const fake = fakeFetch(() => json(200, broken.body));
      const api = createApiClient({ getInitData: () => INIT_DATA, fetchImpl: fake.fetchImpl });
      const error = await failure(api.authenticate());
      expect([error.kind, error.code], broken.path).toEqual(["server", "unexpected_response"]);
    }
  });
});

describe("the API client asks the way the backend was asked", () => {
  it.each(SUCCESS.filter((e) => e.origin === "api").map((example) => [example.name, example] as const))(
    "%s: the same method, path and parameters",
    async (_name, example) => {
      const guest = example.route === "/api/v1/auth/guest";
      const { api, calls } = clientAnswering(example.body, guest ? null : INIT_DATA);
      await call(example)(api);
      const request = calls.at(-1);
      expect(request).toBeDefined();
      const url = new URL(request?.url ?? "", "https://app.invalid");
      expect([request?.init.method, url.pathname]).toEqual([example.method, example.route]);
      if (
        example.route === "/api/v1/flights/estimates" ||
        example.route === "/api/v1/flights/partner-link" ||
        example.route === "/api/v1/flights/search-link" ||
        example.route === "/api/v1/flights/observations"
      ) {
        // Not a signed value like initData: the very same body.
        expect(JSON.parse(String(request?.init.body))).toEqual(example.request);
      } else if (example.method === "POST") {
        expect(Object.keys(JSON.parse(String(request?.init.body)))).toEqual(Object.keys(example.request));
      } else if (example.method === "PATCH") {
        expect(JSON.parse(String(request?.init.body))).toEqual(example.request);
      } else {
        expect(Object.fromEntries(url.searchParams)).toEqual(example.request);
      }
    },
  );
});

// Each backend error → what the app makes of it (kind, retry offered, wait, suggestion).
const EXPECTED_ERRORS: Record<string, [ApiErrorKind, boolean, number | null, string | null]> = {
  "auth.bad_request": ["bad_request", false, null, null],
  "auth.unauthorized": ["unauthorized", false, null, null],
  "auth.not_registered": ["not_registered", false, null, null],
  // The website without Telegram. The app never asks for what a guest may not
  // do; if it did, that is an ordinary error.
  "guest.not_allowed": ["server", false, null, null],
  "guest.switched_off": ["guest_disabled", false, null, null],
  "session.missing": ["unauthorized", false, null, null],
  "session.rate_limited": ["rate_limited", true, 60, null],
  "places.validation": ["validation", false, null, null],
  "me.patch_invalid": ["validation", false, null, null],
  "connections.nonexistent_local_time": ["validation", false, null, "03:00"],
  "connections.invalid_station": ["validation", false, null, null],
  "connections.same_station": ["validation", false, null, null],
  "connections.validation": ["validation", false, null, null],
  "stations.provider_unavailable": ["unavailable", true, null, null],
  "stations.provider_timeout": ["unavailable", true, null, null],
  // An answer of the source that cannot be used: the backend's retryable: false decides,
  // no "Try again" (before, every 502 was retried).
  "stations.provider_error": ["unavailable", false, null, null],
  "stations.provider_busy": ["unavailable", true, 17, null],
  // Switched off (TRAINS_ENABLED=false): 503 with retryable false — no retry offered.
  "trains.switched_off": ["unavailable", false, null, null],
  // Flight estimates: the same meanings; the screen comes.
  "flights.validation": ["validation", false, null, null],
  "flights.provider_busy": ["unavailable", true, 30, null],
  "flights.provider_unavailable": ["unavailable", true, null, null],
  "flights.provider_timeout": ["unavailable", true, null, null],
  "flights.provider_error": ["unavailable", false, null, null],
  // Switched off (FLIGHTS_ENABLED=false): 503 with retryable false — no retry offered.
  "flights.switched_off": ["unavailable", false, null, null],
  // Partner link: a refused field; switched off or not approved (no more
  // requests this session).
  "partner_link.validation": ["validation", false, null, null],
  "partner_link.switched_off": ["unavailable", false, null, null],
  // Flight observations: the meanings of the flight estimates.
  "observations.validation": ["validation", false, null, null],
  "observations.provider_busy": ["unavailable", true, 12, null],
  "observations.provider_unavailable": ["unavailable", true, null, null],
  "observations.provider_timeout": ["unavailable", true, null, null],
  "observations.provider_error": ["unavailable", false, null, null],
  "observations.switched_off": ["unavailable", false, null, null],
};

describe("backend errors", () => {
  it("every backend error of the contract has an expected meaning here", () => {
    expect(ERRORS.map((example) => example.name).sort()).toEqual(Object.keys(EXPECTED_ERRORS).sort());
  });

  it.each(ERRORS.map((example) => [example.name, example] as const))("%s", async (name, example) => {
    const response = json(example.status, example.body, example.headers);
    const error = await errorFromResponse(response, 0);
    const code = (example.body as { error: { code: string } }).error.code;
    expect([error.kind, error.retryable, error.retryAfter, error.suggestedLocalTime]).toEqual(EXPECTED_ERRORS[name]);
    expect([error.status, error.code]).toEqual([example.status, code]);
  });

  it("the codes the screens tell apart are codes the backend sends", () => {
    const sent = new Set(ERRORS.map((example) => `${example.status} ${(example.body as { error: { code: string } }).error.code}`));
    for (const expected of [
      "403 user_not_registered", // App: "start the bot first"
      "422 nonexistent_local_time", // TrainSearchScreen
      "422 invalid_station",
      "422 same_station",
      "503 service_unavailable", // switched off, with retryable false
    ]) {
      expect(sent.has(expected), expected).toBe(true);
    }
  });
});

describe("the test backend of the app answers like the backend", () => {
  async function body(response: Response): Promise<unknown> {
    return response.json();
  }

  it.each([
    ["session", "SessionResponse", () => session()],
    ["places", "PlacesResponse", () => places(GVA, PAR, CDG, ZRH, ORY, BSL)],
    ["swiss departures", "PlacesResponse", () => places(...SWISS_DEPARTURES)],
    ["no places", "PlacesResponse", () => places()],
    ["me without airport", "MeResponse", () => me("en")],
    ["me with airport", "MeResponse", () => me("de", ZRH)],
    ["stations", "StationsResponse", () => stations(BERN, ZURICH_HB, OLTEN)],
    ["connections", "ConnectionsResponse", () => connections([DIRECT, VIA_OLTEN])],
    ["no connections", "ConnectionsResponse", () => connections([], { skipped: 2, problem_codes: ["x"] })],
    ["flight estimates", "EstimateResponse", () => flightEstimates()],
    ["no flight estimates", "EstimateResponse", () => flightEstimates({ selected: null, other_dates: [] })],
    [
      "unsupported flight estimates",
      "EstimateResponse",
      () => flightEstimates({ unsupported_reason: "unsupported_trip_type", selected: null, other_dates: [] }),
    ],
    ["partner link", "PartnerLinkResponse", () => partnerLink()],
    ["no partner link", "PartnerLinkResponse", () => partnerLink(null)],
    ["search link", "SearchLinkResponse", () => searchLink(undefined, true)],
    ["no search link", "SearchLinkResponse", () => searchLink(null)],
    ["flight observations", "ObservationsResponse", () => flightObservations()],
    [
      "no flight observations",
      "ObservationsResponse",
      () => flightObservations({ status: "no_data", observations: [] }),
    ],
  ] as const)("%s", async (_name, schemaName, answer) => {
    expect(validate(schema(schemaName), await body(answer()))).toEqual([]);
  });

  it("its errors have the backend's error format", async () => {
    for (const code of ["unauthorized", "user_not_registered", "rate_limited", "service_unavailable"]) {
      expect(validate(schema("ErrorResponse"), await body(apiError(503, code))), code).toEqual([]);
    }
  });

  it("success answers carry Cache-Control: no-store like the backend's", () => {
    for (const example of SUCCESS) expect(example.headers["cache-control"], example.name).toBe("no-store");
    for (const answer of [
      places(GVA),
      me("en"),
      stations(BERN),
      connections([DIRECT]),
      flightEstimates(),
      partnerLink(),
      flightObservations(),
    ]) {
      expect(answer.headers.get("Cache-Control")).toBe("no-store");
    }
  });
});
