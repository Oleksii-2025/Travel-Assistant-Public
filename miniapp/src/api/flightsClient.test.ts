/**
 * The API client's POST /api/v1/flights/estimates.
 * No screen uses it yet. Only the fake fetch of src/test/fakeBackend.ts:
 * no network, no backend.
 */
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";

import {
  FLIGHT_DAY,
  FLIGHT_OTHER_DAYS,
  FLIGHT_REQUEST,
  INIT_DATA,
  TOKEN,
  apiError,
  fakeFetch,
  flightEstimates,
  flightEstimatesResult,
  header,
  hiddenDay,
  json,
  session,
  shownDay,
} from "../test/fakeBackend";
import { createApiClient, isFlightAmount } from "./client";
import { ApiError } from "./errors";
import type { FlightEstimatesRequest } from "./types";

const PATH = "/api/v1/flights/estimates";

function client(handler: (url: string, init: RequestInit) => Response | Promise<Response>) {
  const fake = fakeFetch((url, init) => (url.startsWith("/api/v1/auth") ? session() : handler(url, init)));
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

/** The client refuses `body` as an answer of another shape. */
async function refused(body: unknown): Promise<void> {
  const { api } = client(() => json(200, body));
  const error = await failure(api.getFlightEstimates(FLIGHT_REQUEST));
  expect([error.kind, error.status, error.code, error.retryable]).toEqual(["server", 200, "unexpected_response", false]);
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
  it("is a JSON POST of exactly five fields, with the session as a Bearer header", async () => {
    const { api, calls } = client(() => flightEstimates());

    await api.getFlightEstimates(FLIGHT_REQUEST);

    expect(calls.map((call) => call.url)).toEqual(["/api/v1/auth/telegram", PATH]);
    const call = calls[1]!;
    expect(call.init.method).toBe("POST");
    expect(header(call, "Authorization")).toBe(`Bearer ${TOKEN}`);
    expect(header(call, "Content-Type")).toBe("application/json");
    expect(header(call, "Accept")).toBe("application/json");
    expect(call.init.cache).toBe("no-store");
    expect(call.init.credentials).toBe("omit");
    const body = JSON.parse(String(call.init.body)) as Record<string, unknown>;
    expect(Object.keys(body)).toEqual(["origin", "destination", "selected_date", "cabin", "one_way"]);
    expect(body).toEqual({
      origin: "ZRH",
      destination: "PAR",
      selected_date: "2027-02-14",
      cabin: "economy",
      one_way: true,
    });
  });

  it("never sends passengers, a return date or anything else the caller adds", async () => {
    const { api, calls } = client(() => flightEstimates());
    const extra = { ...FLIGHT_REQUEST, passengers: { adults: 2 }, return_date: "2027-02-20", market: "fr" };

    await api.getFlightEstimates(extra as FlightEstimatesRequest);

    const body = JSON.parse(String(calls[1]!.init.body)) as Record<string, unknown>;
    expect(Object.keys(body).sort()).toEqual(["cabin", "destination", "one_way", "origin", "selected_date"]);
    expect(calls[1]!.url).toBe(PATH); // nothing in the URL either
  });

  it("sends business and a round trip as chosen (the backend answers them)", async () => {
    const { api, calls } = client(() => flightEstimates({ unsupported_reason: "unsupported_cabin", selected: null, other_dates: [] }));

    await api.getFlightEstimates({ ...FLIGHT_REQUEST, cabin: "business", one_way: false });

    expect(JSON.parse(String(calls[1]!.init.body))).toMatchObject({ cabin: "business", one_way: false });
  });

  it("after a 401 exchanges initData once more and repeats the request once", async () => {
    let posts = 0;
    const { api, calls } = client(() => {
      posts += 1;
      return posts === 1 ? apiError(401, "unauthorized") : flightEstimates();
    });

    await expect(api.getFlightEstimates(FLIGHT_REQUEST)).resolves.toEqual(flightEstimatesResult());
    expect(calls.map((call) => call.url)).toEqual(["/api/v1/auth/telegram", PATH, "/api/v1/auth/telegram", PATH]);
    // The repeated request is the same POST with the same body.
    expect(calls[3]!.init.method).toBe("POST");
    expect(calls[3]!.init.body).toBe(calls[1]!.init.body);
  });

  it("a second 401 is unauthorized, without an endless loop", async () => {
    const { api, calls } = client(() => apiError(401, "unauthorized"));

    expect((await failure(api.getFlightEstimates(FLIGHT_REQUEST))).kind).toBe("unauthorized");
    expect(calls).toHaveLength(4);
  });

  it("passes an abort through unchanged, not as a network error", async () => {
    const controller = new AbortController();
    const { api } = client(
      (_url, init) =>
        new Promise<Response>((_, reject) => {
          init.signal?.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")));
        }),
    );

    const pending = api.getFlightEstimates(FLIGHT_REQUEST, controller.signal);
    await new Promise((resolve) => setTimeout(resolve, 0));
    controller.abort();

    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
    await expect(pending).rejects.not.toBeInstanceOf(ApiError);
  });

  it("GET and PATCH requests are unchanged by POST support", async () => {
    const { api, calls } = client(() => json(200, { language: "en", home_airport: null, home_airport_place: null }));

    await api.getMe();
    await api.updateMe({ language: "de" });

    expect(calls[1]!.init.method).toBe("GET");
    expect(calls[1]!.init.body).toBeUndefined();
    expect(header(calls[1]!, "Content-Type")).toBeNull();
    expect(calls[2]!.init.method).toBe("PATCH");
    expect(JSON.parse(String(calls[2]!.init.body))).toEqual({ language: "de" });
  });
});

describe("answers", () => {
  it("an estimate for the day and other days: returned as received", async () => {
    const { api } = client(() => flightEstimates());

    const result = await api.getFlightEstimates(FLIGHT_REQUEST);

    expect(result).toEqual({
      price_kind: "cached_estimate",
      currency: "CHF",
      selected_date: "2027-02-14",
      unsupported_reason: null,
      amounts_shown: true,
      selected: FLIGHT_DAY,
      other_dates: FLIGHT_OTHER_DAYS,
    });
    // Amounts stay the backend's decimal strings: never turned into numbers.
    expect(result.other_dates.map((day) => day.amount)).toEqual(["72.5", "10000"]);
  });

  it("hidden amounts (amount: null) are accepted as null, the rest as received", async () => {
    const hidden = {
      amounts_shown: false,
      selected: hiddenDay(FLIGHT_DAY.depart_date, FLIGHT_DAY.number_of_changes),
      other_dates: FLIGHT_OTHER_DAYS.map((day) => hiddenDay(day.depart_date, day.number_of_changes)),
    };
    const { api } = client(() => flightEstimates(hidden));

    const result = await api.getFlightEstimates(FLIGHT_REQUEST);

    expect(result).toEqual(flightEstimatesResult(hidden));
    expect(result.selected?.amount).toBeNull();
    expect(result.other_dates.map((day) => [day.depart_date, day.amount, day.number_of_changes])).toEqual(
      FLIGHT_OTHER_DAYS.map((day) => [day.depart_date, null, day.number_of_changes]),
    );
  });

  it("an empty answer is accepted (no matching cached figures)", async () => {
    const { api } = client(() => flightEstimates({ selected: null, other_dates: [] }));

    const result = await api.getFlightEstimates(FLIGHT_REQUEST);

    expect(result.selected).toBeNull();
    expect(result.other_dates).toEqual([]);
    expect(result.unsupported_reason).toBeNull();
  });

  it("other days without one for the chosen day are accepted", async () => {
    const { api } = client(() => flightEstimates({ selected: null }));
    await expect(api.getFlightEstimates(FLIGHT_REQUEST)).resolves.toMatchObject({ selected: null });
  });

  it.each(["unsupported_cabin", "unsupported_trip_type"] as const)("%s is accepted without estimates", async (reason) => {
    const { api } = client(() => flightEstimates({ unsupported_reason: reason, selected: null, other_dates: [] }));

    await expect(api.getFlightEstimates(FLIGHT_REQUEST)).resolves.toEqual(
      flightEstimatesResult({ unsupported_reason: reason, selected: null, other_dates: [] }),
    );
  });

  it("keeps only the fields of the contract", async () => {
    const body = {
      ...flightEstimatesResult(),
      market: "it",
      selected: { ...FLIGHT_DAY, gate: "Example Agency", found_at: "2027-01-01T00:00:00Z" },
    };
    const { api } = client(() => json(200, body));

    const result = await api.getFlightEstimates(FLIGHT_REQUEST);

    expect(result).toEqual(flightEstimatesResult());
    expect(JSON.stringify(result)).not.toMatch(/market|gate|found_at/);
  });
});

describe("answers of another shape are refused, never shown in part", () => {
  const base = flightEstimatesResult();

  it.each([
    ["live_quote", { price_kind: "live_quote" }],
    ["missing price_kind", { price_kind: undefined }],
    ["EUR", { currency: "EUR" }],
    ["lower-case chf", { currency: "chf" }],
    ["an unknown unsupported reason", { unsupported_reason: "unsupported_market" }],
  ])("%s", async (_name, changes) => {
    await refused({ ...base, ...changes });
  });

  it.each([
    ["not a date", "14.02.2027"],
    ["an impossible date", "2027-02-30"],
    ["a date-time", "2027-02-14T00:00:00Z"],
    ["a number", 20270214],
    ["null", null],
  ])("selected_date: %s", async (_name, value) => {
    await refused({ ...base, selected_date: value, selected: null, other_dates: [] });
  });

  it.each([
    ["not a date", "soon"],
    ["an impossible date", "2027-02-29"],
  ])("depart_date: %s", async (_name, value) => {
    await refused({ ...base, selected: null, other_dates: [{ ...FLIGHT_OTHER_DAYS[0], depart_date: value }] });
  });

  it.each([
    ["zero", "0"],
    ["zero with a fraction", "0.00"],
    ["negative", "-5"],
    ["above 10 000", "10000.01"],
    ["far above 10 000", "123456789"],
    ["a number instead of a string", 59],
    ["exponent notation", "1e3"],
    ["a comma", "59,5"],
    ["a currency sign", "CHF 59"],
    ["spaces", " 59"],
    ["a leading zero", "059"],
    ["a trailing point", "59."],
    ["a leading point", ".5"],
    ["a plus sign", "+59"],
    ["NaN", "NaN"],
    ["Infinity", "Infinity"],
    ["empty", ""],
    // Only a decimal string or null: no other type stands for a hidden amount.
    ["zero as a number", 0],
    ["true", true],
    ["false", false],
    ["an object", { value: "59" }],
    ["an array", ["59"]],
    ["the string null", "null"],
  ])("amount: %s", async (_name, amount) => {
    await refused({ ...base, selected: { ...FLIGHT_DAY, amount } });
    await refused({ ...base, other_dates: [{ ...FLIGHT_OTHER_DAYS[0], amount }] });
  });

  it.each([
    ["negative", -1],
    ["fractional", 1.5],
    ["a string", "1"],
    ["a boolean", false],
  ])("number_of_changes: %s", async (_name, value) => {
    await refused({ ...base, selected: { ...FLIGHT_DAY, number_of_changes: value } });
  });

  it.each([
    ["missing selected", { selected: undefined }],
    ["selected as a list", { selected: [FLIGHT_DAY] }],
    ["other_dates not a list", { other_dates: null }],
    ["other_dates missing", { other_dates: undefined }],
  ])("%s", async (_name, changes) => {
    const body: Record<string, unknown> = { ...base, ...changes };
    for (const [key, value] of Object.entries(changes)) if (value === undefined) delete body[key];
    await refused(body);
  });

  it("a missing amount is refused, not read as hidden", async () => {
    const withoutAmount: Record<string, unknown> = { ...FLIGHT_DAY };
    delete withoutAmount.amount;
    await refused({ ...base, selected: withoutAmount });
    await refused({ ...base, other_dates: [withoutAmount] });
  });

  it("a day field missing (not read as null)", async () => {
    const day: Record<string, unknown> = { ...FLIGHT_DAY };
    delete day.number_of_changes;
    await refused({ ...base, selected: day });
  });

  it("other days out of order", async () => {
    await refused({ ...base, other_dates: [...FLIGHT_OTHER_DAYS].reverse() });
  });

  it("the same other day twice", async () => {
    await refused({ ...base, other_dates: [FLIGHT_OTHER_DAYS[0], FLIGHT_OTHER_DAYS[0]] });
  });

  it("the chosen day among the other days", async () => {
    await refused({ ...base, other_dates: [...FLIGHT_OTHER_DAYS, { ...FLIGHT_DAY }].sort((a, b) => (a.depart_date < b.depart_date ? -1 : 1)) });
    await refused({ ...base, selected: null, other_dates: [FLIGHT_DAY] });
  });

  it("an estimate of another day as the chosen one", async () => {
    await refused({ ...base, selected: { ...FLIGHT_DAY, depart_date: "2027-02-15" } });
  });

  it("an other day of another month", async () => {
    await refused({ ...base, other_dates: [...FLIGHT_OTHER_DAYS, { ...FLIGHT_DAY, depart_date: "2027-03-01" }] });
  });

  it.each(["unsupported_cabin", "unsupported_trip_type"])("estimates with %s", async (reason) => {
    await refused({ ...base, unsupported_reason: reason, other_dates: [] });
    await refused({ ...base, unsupported_reason: reason, selected: null });
  });

  it.each([null, [], "ok", 1])("a body that is not an object: %s", async (body) => {
    await refused(body);
  });
});

describe("errors keep their meaning", () => {
  it.each([
    [422, "validation_error", false, "validation"],
    [429, "rate_limited", true, "rate_limited"],
    [503, "service_unavailable", false, "unavailable"],
    [503, "provider_busy", true, "unavailable"],
    [503, "provider_unavailable", true, "unavailable"],
    [502, "provider_error", false, "unavailable"],
    [504, "provider_timeout", true, "unavailable"],
    [403, "user_not_registered", false, "not_registered"],
  ] as const)("%s %s", async (status, code, retryable, kind) => {
    const { api } = client(() => apiError(status, code, retryable));
    const error = await failure(api.getFlightEstimates(FLIGHT_REQUEST));
    expect([error.kind, error.status, error.code, error.retryable]).toEqual([kind, status, code, retryable]);
  });
});

describe("isFlightAmount", () => {
  it.each(["0.01", "0.00001", "1", "59", "72.5", "9999.99", "9999.999999", "10000", "10000.0", "10000.00"])(
    "%s is in range",
    (value) => {
      expect(isFlightAmount(value)).toBe(true);
    },
  );

  it.each(["0", "0.0", "-0.01", "10000.01", "10000.000001", "10001", "99999", "1000000", `1${"0".repeat(40)}`])(
    "%s is out of range",
    (value) => {
      expect(isFlightAmount(value)).toBe(false);
    },
  );

  it("decides on the digits, not on a float", () => {
    // As floats both would be 10000; the string keeps the difference.
    expect(isFlightAmount("10000.0000000000000001")).toBe(false);
    expect(isFlightAmount("9999.9999999999999999")).toBe(true);
  });
});

describe("freshness from the backend only", () => {
  const base = flightEstimatesResult();
  const t2 = shownDay("2027-02-14", "59", 1, "t2", 72, "2027-01-12T08:00:00Z");

  it("T1 and T2 amounts come with their class, time and hours, as received", async () => {
    const { api } = client(() => flightEstimates({ selected: t2 }));
    const result = await api.getFlightEstimates(FLIGHT_REQUEST);
    expect(result.selected).toEqual(t2);
    expect(result.other_dates.map((day) => day.freshness)).toEqual(["t2", "t1"]);
  });

  it("the policy shows amounts, none recent enough: every day without an amount", async () => {
    const stale = {
      selected: hiddenDay(FLIGHT_DAY.depart_date),
      other_dates: FLIGHT_OTHER_DAYS.map((day) => hiddenDay(day.depart_date, day.number_of_changes)),
    };
    const { api } = client(() => flightEstimates(stale));
    const result = await api.getFlightEstimates(FLIGHT_REQUEST);
    expect(result.amounts_shown).toBe(true);
    expect([result.selected, ...result.other_dates].every((day) => day?.amount === null)).toBe(true);
  });

  it.each([
    ["an amount without a class", { ...FLIGHT_DAY, freshness: null }],
    ["an amount without its time", { ...FLIGHT_DAY, observed_at: null }],
    ["an amount without its hours", { ...FLIGHT_DAY, observed_hours_ago: null }],
    ["an unknown class", { ...FLIGHT_DAY, freshness: "t3" }],
    ["a class the app may not show", { ...FLIGHT_DAY, freshness: "expired" }],
    ["a class in capitals", { ...FLIGHT_DAY, freshness: "T1" }],
    ["T1 older than 24 h", { ...FLIGHT_DAY, freshness: "t1", observed_hours_ago: 25 }],
    ["T2 younger than 24 h", { ...FLIGHT_DAY, freshness: "t2", observed_hours_ago: 23 }],
    ["T2 older than 72 h", { ...FLIGHT_DAY, freshness: "t2", observed_hours_ago: 73 }],
    ["negative hours", { ...FLIGHT_DAY, observed_hours_ago: -1 }],
    ["fractional hours", { ...FLIGHT_DAY, observed_hours_ago: 2.5 }],
    ["hours as text", { ...FLIGHT_DAY, observed_hours_ago: "3" }],
    ["a time not in UTC", { ...FLIGHT_DAY, observed_at: "2027-01-14T21:00:00+01:00" }],
    ["a time without a zone", { ...FLIGHT_DAY, observed_at: "2027-01-14T20:00:00" }],
    ["a date instead of a time", { ...FLIGHT_DAY, observed_at: "2027-01-14" }],
    ["a class without an amount", { ...hiddenDay("2027-02-14"), freshness: "t1" }],
    ["a time without an amount", { ...hiddenDay("2027-02-14"), observed_at: "2027-01-14T20:00:00Z" }],
    ["hours without an amount", { ...hiddenDay("2027-02-14"), observed_hours_ago: 3 }],
  ])("refused: %s", async (_name, day) => {
    await refused({ ...base, selected: day });
  });

  it.each(["freshness", "observed_at", "observed_hours_ago"])("refused: a day without %s", async (field) => {
    const day: Record<string, unknown> = { ...FLIGHT_DAY };
    delete day[field];
    await refused({ ...base, selected: day });
  });

  it.each([
    ["missing", undefined],
    ["a string", "true"],
    ["a number", 1],
    ["null", null],
  ])("refused: amounts_shown %s", async (_name, value) => {
    const body: Record<string, unknown> = { ...base, amounts_shown: value };
    if (value === undefined) delete body.amounts_shown;
    await refused(body);
  });

  it("refused: an amount while the policy shows none", async () => {
    await refused({ ...base, amounts_shown: false });
    await refused({
      ...base,
      amounts_shown: false,
      selected: hiddenDay(FLIGHT_DAY.depart_date),
      other_dates: [FLIGHT_OTHER_DAYS[0]],
    });
  });
});
