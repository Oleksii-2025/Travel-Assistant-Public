import { describe, expect, it } from "vitest";

import {
  BERN,
  DIRECT,
  INIT_DATA,
  TOKEN,
  VIA_OLTEN,
  ZURICH_HB,
  apiError,
  connections,
  connectionsResult,
  fakeFetch,
  header,
  json,
  session,
  stations,
} from "../test/fakeBackend";
import { createApiClient } from "./client";
import { ApiError } from "./errors";

function client(handler: (url: string) => Response) {
  const fake = fakeFetch((url) => (url.startsWith("/api/v1/auth") ? session() : handler(url)));
  return { api: createApiClient({ getInitData: () => INIT_DATA, fetchImpl: fake.fetchImpl }), calls: fake.calls };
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

const QUERY = { from: ZURICH_HB, to: BERN, date: "2026-12-07", time: "13:00", limit: 5 };

describe("train stations", () => {
  it("searches with the Bearer token and returns the stations as received", async () => {
    const { api, calls } = client(() => stations(BERN, ZURICH_HB));

    await expect(api.searchStations({ q: "Bern", limit: 10 })).resolves.toEqual([BERN, ZURICH_HB]);

    const call = calls[1]!;
    expect(call.url).toBe("/api/v1/trains/stations?q=Bern&limit=10");
    expect(header(call, "Authorization")).toBe(`Bearer ${TOKEN}`);
    expect(call.init.credentials).toBe("omit");
  });

  it.each([
    ["another source", { source: "example.org", stations: [] }],
    ["no list", { source: "opentransportdata.swiss" }],
    ["a station without id", { source: "opentransportdata.swiss", stations: [{ ...BERN, id: "" }] }],
    ["a price field instead of a name", { source: "opentransportdata.swiss", stations: [{ id: "1", price: 1 }] }],
  ])("rejects an answer with %s", async (_name, body) => {
    const { api } = client(() => json(200, body));
    const error = await failure(api.searchStations({ q: "Bern" }));
    expect([error.kind, error.code]).toEqual(["server", "unexpected_response"]);
  });
});

describe("train connections", () => {
  it("sends the stations' ids and names, the date, time and limit", async () => {
    const { api, calls } = client(() => connections([DIRECT, VIA_OLTEN]));

    const result = await api.searchConnections(QUERY);

    expect(result).toEqual(connectionsResult([DIRECT, VIA_OLTEN]));
    const url = new URL(calls[1]!.url, "https://app.example.test");
    expect(url.pathname).toBe("/api/v1/trains/connections");
    expect(Object.fromEntries(url.searchParams)).toEqual({
      from: "8503000",
      from_name: "Zürich HB",
      to: "8507000",
      to_name: "Bern",
      date: "2026-12-07",
      time: "13:00",
      limit: "5",
    });
  });

  it.each([
    ["a time without offset", connectionsResult([{ ...DIRECT, start_time: "2026-12-07T13:02:00" }])],
    ["an unknown leg kind", connectionsResult([{ ...DIRECT, legs: [{ kind: "flight", leg_id: "1" } as never] }])],
    ["a negative duration", connectionsResult([{ ...DIRECT, duration_seconds: -1 }])],
    ["a missing status flag", connectionsResult([{ ...DIRECT, delayed: undefined as never }])],
    ["no requested departure", { ...connectionsResult([]), requested: null }],
  ])("rejects an answer with %s", async (_name, body) => {
    const { api } = client(() => json(200, body));
    const error = await failure(api.searchConnections(QUERY));
    expect([error.kind, error.code]).toEqual(["server", "unexpected_response"]);
  });

  it.each([
    ["missing", undefined],
    ["an http link", "http://app.example.test/out?u=x"],
    ["a javascript: link", "javascript:alert(1)"],
    ["a relative link", "/out?u=x"],
    ["a number", 42],
    ["a list", []],
  ])("an unusable sbb_url (%s) becomes null; the answer and the connection are kept", async (_name, value) => {
    const broken = { ...DIRECT, sbb_url: value as never };
    const { api } = client(() => json(200, connectionsResult([broken, VIA_OLTEN])));

    const result = await api.searchConnections(QUERY);

    expect(result).toEqual(connectionsResult([{ ...DIRECT, sbb_url: null }, VIA_OLTEN]));
  });

  it("keeps a well-formed sbb_url exactly as received", async () => {
    const { api } = client(() => connections([DIRECT]));
    const result = await api.searchConnections(QUERY);
    expect(result.connections[0]?.sbb_url).toBe(DIRECT.sbb_url);
  });

  it("a nonexistent spring time carries the backend's suggestion", async () => {
    const { api } = client(() =>
      json(422, {
        error: {
          code: "nonexistent_local_time",
          message_key: "errors.nonexistent_local_time",
          retryable: false,
          suggested_local_time: "03:00",
        },
      }),
    );
    const error = await failure(api.searchConnections({ ...QUERY, date: "2027-03-28", time: "02:30" }));
    expect([error.kind, error.code, error.suggestedLocalTime]).toEqual(["validation", "nonexistent_local_time", "03:00"]);
  });

  it("keeps only a well-formed suggestion", async () => {
    const { api } = client(() =>
      json(422, { error: { code: "nonexistent_local_time", suggested_local_time: "<b>3</b>" } }),
    );
    expect((await failure(api.searchConnections(QUERY))).suggestedLocalTime).toBeNull();
  });

  it.each([
    [503, "service_unavailable", "unavailable"],
    [504, "provider_timeout", "unavailable"],
    [502, "provider_error", "unavailable"],
    [429, "rate_limited", "rate_limited"],
  ])("%i %s is a %s error", async (status, code, kind) => {
    const { api } = client(() => apiError(status, code));
    expect((await failure(api.searchConnections(QUERY))).kind).toBe(kind);
  });
});

describe("retryable of 503 answers", () => {
  it.each([
    ["503 retryable: false (train search switched off)", () => apiError(503, "service_unavailable", false), false],
    ["503 retryable: true (temporary outage)", () => apiError(503, "provider_unavailable", true), true],
    ["503 without a body (a proxy page)", () => new Response("<html>busy</html>", { status: 503 }), true],
  ])("%s", async (_name, answer, retryable) => {
    const { api } = client(answer);
    const error = await failure(api.searchConnections(QUERY));
    expect([error.kind, error.retryable]).toEqual(["unavailable", retryable]);
  });
});

describe("the backend's retryable decides", () => {
  it.each([
    ["502 provider_error, retryable: false", () => apiError(502, "provider_error", false), "unavailable", false],
    ["502 retryable: true", () => apiError(502, "provider_error", true), "unavailable", true],
    ["504 provider_timeout, retryable: true", () => apiError(504, "provider_timeout", true), "unavailable", true],
    ["504 retryable: false", () => apiError(504, "provider_timeout", false), "unavailable", false],
    ["503 provider_busy, retryable: true", () => apiError(503, "provider_busy", true), "unavailable", true],
    ["429 rate_limited, retryable: true", () => apiError(429, "rate_limited", true), "rate_limited", true],
    ["422 invalid_station, retryable: false", () => apiError(422, "invalid_station"), "validation", false],
    ["500 internal_error, retryable: true", () => apiError(500, "internal_error", true), "server", true],
  ] as const)("%s", async (_name, answer, kind, retryable) => {
    const { api } = client(answer);
    const error = await failure(api.searchConnections(QUERY));
    expect([error.kind, error.retryable]).toEqual([kind, retryable]);
  });

  it.each([
    ["502 without a body (a proxy page)", 502, "unavailable", true],
    ["504 without a body", 504, "unavailable", true],
    ["429 without a body", 429, "rate_limited", true],
    ["500 without a body", 500, "server", false],
    ["422 without a body", 422, "validation", false],
  ] as const)("%s: the status decides", async (_name, status, kind, retryable) => {
    const { api } = client(() => new Response("<html>error</html>", { status }));
    const error = await failure(api.searchConnections(QUERY));
    expect([error.kind, error.retryable]).toEqual([kind, retryable]);
  });

  it("an error body without retryable falls back to the status", async () => {
    const { api } = client(() => json(502, { error: { code: "provider_error", message_key: "errors.provider_error" } }));
    const error = await failure(api.searchConnections(QUERY));
    expect([error.kind, error.retryable]).toEqual(["unavailable", true]);
  });
});
