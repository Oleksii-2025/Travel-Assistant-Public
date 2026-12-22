/**
 * The API client's POST /api/v1/flights/observations. Only the fake fetch
 * of src/test/fakeBackend.ts: no network, no backend.
 */
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";

import { INIT_DATA, TOKEN, fakeFetch, header, json, session } from "../test/fakeBackend";
import { createApiClient } from "./client";
import { ApiError } from "./errors";
import { INBOUND, OBSERVATION_REQUEST, OUTBOUND, ROUND_TRIP, time } from "../test/observations";
import type { FlightObservationsRequest } from "./types";

const PATH = "/api/v1/flights/observations";

function client(handler: (url: string, init: RequestInit) => Response | Promise<Response>) {
  const fake = fakeFetch((url, init) => (url.startsWith("/api/v1/auth") ? session() : handler(url, init)));
  return { api: createApiClient({ getInitData: () => INIT_DATA, fetchImpl: fake.fetchImpl }), calls: fake.calls };
}

async function refused(body: unknown): Promise<void> {
  const { api } = client(() => json(200, body));
  try {
    await api.getFlightObservations(OBSERVATION_REQUEST);
  } catch (error) {
    expect(error).toBeInstanceOf(ApiError);
    const apiError = error as ApiError;
    expect([apiError.kind, apiError.status, apiError.code]).toEqual(["server", 200, "unexpected_response"]);
    return;
  }
  throw new Error("expected the answer to be refused");
}

const consoleMethods = ["log", "info", "warn", "error", "debug"] as const;
let consoleSpies: MockInstance[] = [];
beforeEach(() => {
  consoleSpies = consoleMethods.map((name) => vi.spyOn(console, name));
});
afterEach(() => {
  for (const spy of consoleSpies) expect(spy).not.toHaveBeenCalled();
});

describe("the request", () => {
  it("is a JSON POST of exactly four fields with the session", async () => {
    const { api, calls } = client(() => json(200, ROUND_TRIP));
    await api.getFlightObservations({ ...OBSERVATION_REQUEST, cabin: "economy" } as FlightObservationsRequest);
    const call = calls[1]!;
    expect(call.url).toBe(PATH);
    expect(call.init.method).toBe("POST");
    expect(header(call, "Authorization")).toBe(`Bearer ${TOKEN}`);
    const body = JSON.parse(String(call.init.body)) as Record<string, unknown>;
    expect(Object.keys(body)).toEqual(["origin", "destination", "depart_date", "return_date"]);
    expect(body).toEqual(OBSERVATION_REQUEST);
  });
});

describe("the answer", () => {
  it("a round trip keeps one total and both directions", async () => {
    const { api } = client(() => json(200, ROUND_TRIP));
    expect(await api.getFlightObservations(OBSERVATION_REQUEST)).toEqual(ROUND_TRIP);
  });

  it("fields outside the contract are dropped", async () => {
    const extra = structuredClone(ROUND_TRIP) as unknown as Record<string, unknown>;
    extra.ticket_link = "https://example.invalid";
    const item = (extra.observations as Record<string, unknown>[])[0]!;
    item.gate = "fake";
    item.search_id = "fake";
    const { api } = client(() => json(200, extra));
    const result = await api.getFlightObservations(OBSERVATION_REQUEST);
    expect(JSON.stringify(result)).not.toMatch(/ticket_link|gate|search_id/);
  });

  it("an empty answer and a stale one", async () => {
    for (const status of ["no_data", "stale"] as const) {
      const { api } = client(() => json(200, { ...ROUND_TRIP, status, observations: [] }));
      expect((await api.getFlightObservations(OBSERVATION_REQUEST)).status).toBe(status);
    }
  });

  it("amounts hidden by the policy", async () => {
    const hidden = {
      ...ROUND_TRIP,
      amounts_shown: false,
      observations: [
        { ...ROUND_TRIP.observations[0]!, amount: null, freshness: null, observed_at: null, observed_hours_ago: null },
      ],
    };
    const { api } = client(() => json(200, hidden));
    expect((await api.getFlightObservations(OBSERVATION_REQUEST)).observations[0]!.amount).toBeNull();
  });

  const item = ROUND_TRIP.observations[0]!;
  it.each([
    ["another price kind", { ...ROUND_TRIP, price_kind: "cached_estimate" }],
    ["one way with a return date", { ...ROUND_TRIP, trip_type: "one_way" }],
    ["round trip without a return", { ...ROUND_TRIP, observations: [{ ...item, inbound: null }] }],
    ["found without observations", { ...ROUND_TRIP, observations: [] }],
    ["observations with no_data", { ...ROUND_TRIP, status: "no_data" }],
    ["an amount while amounts are off", { ...ROUND_TRIP, amounts_shown: false }],
    ["an amount without its class", { ...ROUND_TRIP, observations: [{ ...item, freshness: null }] }],
    ["a float amount", { ...ROUND_TRIP, observations: [{ ...item, amount: 431.5 }] }],
    ["baggage false", { ...ROUND_TRIP, observations: [{ ...item, baggage: "none" }] }],
    [
      "an outbound on another day",
      { ...ROUND_TRIP, observations: [{ ...item, outbound: { ...OUTBOUND, departure: time("2027-01-22T23:00", 60) } }] },
    ],
    [
      "connections that do not match the legs",
      { ...ROUND_TRIP, observations: [{ ...item, outbound: { ...OUTBOUND, connections: [] } }] },
    ],
    [
      "an airport change flag that contradicts the airports",
      {
        ...ROUND_TRIP,
        observations: [
          {
            ...item,
            outbound: { ...OUTBOUND, connections: [{ ...OUTBOUND.connections[0]!, airport_change: false }] },
          },
        ],
      },
    ],
    [
      "a time with seconds or a zone",
      { ...ROUND_TRIP, observations: [{ ...item, inbound: { ...INBOUND, arrival: time("2027-01-24T20:40:00Z", 60) } }] },
    ],
  ])("is refused: %s", async (_, body) => {
    await refused(body);
  });
});
