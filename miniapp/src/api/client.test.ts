import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";

import {
  CDG,
  INIT_DATA,
  PAR,
  SWISS_DEPARTURES,
  TOKEN,
  apiError,
  fakeFetch,
  ZRH,
  header,
  json,
  me,
  places,
  session,
} from "../test/fakeBackend";
import { createApiClient } from "./client";
import { ApiError, MAX_RETRY_AFTER_SECONDS, parseRetryAfter } from "./errors";

const NOW = 1_800_000_000_000;

function client(handler: Parameters<typeof fakeFetch>[0], initData: string | null = INIT_DATA) {
  const fake = fakeFetch(handler);
  let now = NOW;
  const api = createApiClient({
    getInitData: () => initData,
    fetchImpl: fake.fetchImpl,
    now: () => now,
  });
  return { api, calls: fake.calls, advance: (ms: number) => (now += ms) };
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

const consoleMethods = ["log", "info", "warn", "error", "debug"] as const;
let consoleSpies: MockInstance[] = [];

beforeEach(() => {
  consoleSpies = consoleMethods.map((name) => vi.spyOn(console, name));
});

afterEach(() => {
  for (const spy of consoleSpies) expect(spy).not.toHaveBeenCalled();
});

describe("session exchange", () => {
  it("posts the raw initData as JSON to the auth endpoint", async () => {
    const { api, calls } = client(() => session());

    await api.authenticate();

    expect(calls).toHaveLength(1);
    const [call] = calls;
    expect(call?.url).toBe("/api/v1/auth/telegram");
    expect(call?.init.method).toBe("POST");
    expect(header(call!, "Content-Type")).toBe("application/json");
    expect(JSON.parse(String(call?.init.body))).toEqual({ init_data: INIT_DATA });
    expect(call?.init.credentials).toBe("omit");
    expect(header(call!, "Authorization")).toBeNull();
  });

  it("keeps the token in memory only", async () => {
    const { api } = client(() => session());

    await api.authenticate();

    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
    expect(document.cookie).toBe("");
    expect(JSON.stringify(api)).not.toContain(TOKEN);
  });

  it("does not exchange again while the token is valid", async () => {
    const { api, calls } = client(() => session());

    await api.authenticate();
    await api.authenticate();

    expect(calls).toHaveLength(1);
  });

  it("shares one exchange between concurrent callers", async () => {
    const { api, calls } = client(() => session());

    await Promise.all([api.authenticate(), api.authenticate(), api.authenticate()]);

    expect(calls).toHaveLength(1);
  });

  it("exchanges again once the token expires", async () => {
    const { api, calls, advance } = client(() => session(TOKEN, 3600));

    await api.authenticate();
    advance(3600 * 1000);
    await api.authenticate();

    expect(calls).toHaveLength(2);
  });

  it("without initData asks for a guest session, never the Telegram exchange", async () => {
    const { fetchImpl, calls } = fakeFetch(() => session());
    await createApiClient({ getInitData: () => null, fetchImpl }).authenticate();
    expect(calls.map((call) => [call.url, call.init.body])).toEqual([["/api/v1/auth/guest", "{}"]]);
  });

  it.each([
    [400, "bad_request", "bad_request", false],
    [401, "unauthorized", "unauthorized", false],
    [403, "user_not_registered", "not_registered", false],
    [503, "service_unavailable", "unavailable", true],
    [500, "internal_error", "server", true],
  ] as const)("maps HTTP %i (%s) to %s", async (status, code, kind, retryable) => {
    const { api } = client(() => apiError(status, code, retryable));

    const error = await failure(api.authenticate());

    expect(error.kind).toBe(kind);
    expect(error.status).toBe(status);
    expect(error.retryable).toBe(retryable);
  });

  it("treats a non-JSON error page by its status", async () => {
    const { api } = client(() => new Response("<html>Bad gateway</html>", { status: 503 }));

    const error = await failure(api.authenticate());

    expect(error.kind).toBe("unavailable");
    expect(error.retryable).toBe(true);
  });

  it("maps a failed request to a network error", async () => {
    const { api } = client(() => {
      throw new TypeError("Failed to fetch");
    });

    const error = await failure(api.authenticate());

    expect(error.kind).toBe("network");
    expect(error.retryable).toBe(true);
  });

  it.each([
    [{ access_token: TOKEN, token_type: "mac", expires_in: 10 }],
    [{ access_token: "", token_type: "bearer", expires_in: 10 }],
    [{ access_token: TOKEN, token_type: "bearer", expires_in: 0 }],
    [{ access_token: TOKEN, token_type: "bearer" }],
    [[]],
  ])("rejects an unexpected session response %#", async (body) => {
    const { api } = client(() => json(200, body));

    expect((await failure(api.authenticate())).kind).toBe("server");
  });

  it("never puts initData or the token in an error message", async () => {
    const { api } = client(() => apiError(401, "unauthorized"));

    const error = await failure(api.authenticate());

    expect(error.message).toBe("API error: unauthorized");
    expect(String(error)).not.toContain(INIT_DATA);
  });
});

describe("places", () => {
  it("sends the token as a Bearer header and the query in the URL", async () => {
    const { api, calls } = client((url) => (url.startsWith("/api/v1/auth") ? session() : places(PAR, CDG)));

    const result = await api.searchPlaces({ q: "Paris & Co", kind: "city", limit: 20 });

    expect(result).toEqual([PAR, CDG]);
    const call = calls[1]!;
    const url = new URL(call.url, "https://app.example.test");
    expect(url.pathname).toBe("/api/v1/places");
    expect(url.searchParams.get("q")).toBe("Paris & Co");
    expect(url.searchParams.get("kind")).toBe("city");
    expect(url.searchParams.get("limit")).toBe("20");
    expect(header(call, "Authorization")).toBe(`Bearer ${TOKEN}`);
    expect(call.url).not.toContain(TOKEN);
    expect(call.init.credentials).toBe("omit");
  });

  it("omits kind and limit when not given", async () => {
    const { api, calls } = client((url) => (url.startsWith("/api/v1/auth") ? session() : places()));

    await api.searchPlaces({ q: "GVA" });

    const url = new URL(calls[1]!.url, "https://app.example.test");
    expect([...url.searchParams.keys()]).toEqual(["q"]);
  });

  it("after a 401 exchanges initData once more and repeats the request once", async () => {
    let placesCalls = 0;
    const { api, calls } = client((url) => {
      if (url.startsWith("/api/v1/auth")) return session();
      placesCalls += 1;
      return placesCalls === 1 ? apiError(401, "unauthorized") : places(PAR);
    });

    expect(await api.searchPlaces({ q: "Paris" })).toEqual([PAR]);
    expect(calls.map((c) => c.url.split("?")[0])).toEqual([
      "/api/v1/auth/telegram",
      "/api/v1/places",
      "/api/v1/auth/telegram",
      "/api/v1/places",
    ]);
  });

  it("a late 401 of the old token does not drop the session another request has renewed", async () => {
    let auths = 0;
    let answerLate: (response: Response) => void = () => undefined;
    const late = new Promise<Response>((done) => (answerLate = done));
    const { api, calls } = client((url, init) => {
      if (url.startsWith("/api/v1/auth")) return session(`v1.token-${(auths += 1)}`);
      if (new Headers(init.headers).get("Authorization") !== "Bearer v1.token-1") return places(PAR);
      return url.includes("slow") ? late : apiError(401, "unauthorized");
    });

    const slow = api.searchPlaces({ q: "slow" });
    expect(await api.searchPlaces({ q: "Paris" })).toEqual([PAR]);
    answerLate(apiError(401, "unauthorized"));

    expect(await slow).toEqual([PAR]);
    expect(calls.filter((call) => call.url.startsWith("/api/v1/auth"))).toHaveLength(2);
  });

  it("reports unauthorized when the retry fails too", async () => {
    const { api, calls } = client((url) =>
      url.startsWith("/api/v1/auth") ? session() : apiError(401, "unauthorized"),
    );

    expect((await failure(api.searchPlaces({ q: "Paris" }))).kind).toBe("unauthorized");
    expect(calls).toHaveLength(4); // no endless loop
  });

  it("reports not_registered when the user was deleted meanwhile", async () => {
    let auths = 0;
    const { api } = client((url) => {
      if (url.startsWith("/api/v1/auth")) {
        auths += 1;
        return auths === 1 ? session() : apiError(403, "user_not_registered");
      }
      return apiError(401, "unauthorized");
    });

    expect((await failure(api.searchPlaces({ q: "Paris" }))).kind).toBe("not_registered");
  });

  it.each([
    [422, "validation_error", "validation"],
    [503, "service_unavailable", "unavailable"],
    [400, "bad_request", "bad_request"],
  ] as const)("maps %i from places to %s", async (status, code, kind) => {
    const { api } = client((url) => (url.startsWith("/api/v1/auth") ? session() : apiError(status, code)));

    expect((await failure(api.searchPlaces({ q: "Paris" }))).kind).toBe(kind);
  });

  it("rejects a malformed places response instead of guessing", async () => {
    const { api } = client((url) =>
      url.startsWith("/api/v1/auth") ? session() : json(200, { items: [{ code: "GVA" }] }),
    );

    expect((await failure(api.searchPlaces({ q: "GVA" }))).kind).toBe("server");
  });

  it("passes an abort through unchanged", async () => {
    const controller = new AbortController();
    const { api } = client((url, init) => {
      if (url.startsWith("/api/v1/auth")) return session();
      return new Promise<Response>((_, reject) => {
        init.signal?.addEventListener("abort", () =>
          reject(new DOMException("Aborted", "AbortError")),
        );
      });
    });

    const pending = api.searchPlaces({ q: "Paris", signal: controller.signal });
    await new Promise((resolve) => setTimeout(resolve, 0));
    controller.abort();

    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
  });

  it("getMe reads the settings with the Bearer token", async () => {
    const { api, calls } = client((url) => (url.startsWith("/api/v1/auth") ? session() : me("de", ZRH)));

    const result = await api.getMe();

    expect(result).toEqual({ guest: false, language: "de", home_airport: "ZRH", home_airport_place: ZRH, partner_links_available: true, search_links_available: false, flights_available: true, trains_available: true });
    const call = calls[1]!;
    expect(call.url).toBe("/api/v1/me");
    expect(call.init.method).toBe("GET");
    expect(header(call, "Authorization")).toBe(`Bearer ${TOKEN}`);
  });

  it("updateMe sends a JSON PATCH with only the changed fields", async () => {
    const { api, calls } = client((url) => (url.startsWith("/api/v1/auth") ? session() : me("it")));

    const result = await api.updateMe({ language: "it", home_airport: null });

    expect(result.language).toBe("it");
    const call = calls[1]!;
    expect(call.url).toBe("/api/v1/me");
    expect(call.init.method).toBe("PATCH");
    expect(header(call, "Content-Type")).toBe("application/json");
    expect(JSON.parse(String(call.init.body))).toEqual({ language: "it", home_airport: null });
    expect(call.url).not.toContain(TOKEN);
  });

  it("updateMe retries once after a 401", async () => {
    let patches = 0;
    const { api, calls } = client((url) => {
      if (url.startsWith("/api/v1/auth")) return session();
      patches += 1;
      return patches === 1 ? apiError(401, "unauthorized") : me("fr");
    });

    expect((await api.updateMe({ language: "fr" })).language).toBe("fr");
    expect(calls.map((c) => c.init.method)).toEqual(["POST", "PATCH", "POST", "PATCH"]);
  });

  it.each([
    [{ language: "es", home_airport: null, home_airport_place: null }],
    [{ language: "en", home_airport: 5, home_airport_place: null }],
    [{ language: "en", home_airport: "ZRH", home_airport_place: { code: "ZRH" } }],
    [{ items: [] }],
  ])("rejects an unexpected /me response %#", async (body) => {
    const { api } = client((url) => (url.startsWith("/api/v1/auth") ? session() : json(200, body)));

    expect((await failure(api.getMe())).kind).toBe("server");
  });

  it("maps a 422 from PATCH /me to validation", async () => {
    const { api } = client((url) =>
      url.startsWith("/api/v1/auth") ? session() : apiError(422, "validation_error"),
    );

    expect((await failure(api.updateMe({ home_airport: "XXX" }))).kind).toBe("validation");
  });

  it("clearSession forces a new exchange", async () => {
    const { api, calls } = client((url) => (url.startsWith("/api/v1/auth") ? session() : places()));

    await api.authenticate();
    api.clearSession();
    await api.authenticate();

    expect(calls.filter((c) => c.url.startsWith("/api/v1/auth"))).toHaveLength(2);
  });
});

describe("Swiss departures", () => {
  it("reads the list with the Bearer token, in the backend's order", async () => {
    const { api, calls } = client((url) =>
      url.startsWith("/api/v1/auth") ? session() : places(...SWISS_DEPARTURES),
    );

    const found = await api.getSwissDepartures();

    expect(found.map((p) => p.code)).toEqual(["ZRH", "GVA", "BSL"]);
    const request = calls[1];
    expect(request?.url).toBe("/api/v1/places/swiss-departures");
    expect(request?.init.method).toBe("GET");
    expect(header(request!, "Authorization")).toBe(`Bearer ${TOKEN}`);
  });

  it("rejects a list with a city instead of guessing", async () => {
    const { api } = client((url) => (url.startsWith("/api/v1/auth") ? session() : places(ZRH, PAR)));

    expect((await failure(api.getSwissDepartures())).kind).toBe("server");
  });

  it("an empty list is a loading failure that can be retried, not an empty choice", async () => {
    const { api } = client((url) => (url.startsWith("/api/v1/auth") ? session() : places()));

    const error = await failure(api.getSwissDepartures());

    expect(error.kind).toBe("unavailable");
    expect(error.code).toBe("no_swiss_departures");
    expect(error.retryable).toBe(true);
  });

  it.each([[{}], [{ items: [{ code: "ZRH" }] }], [[]]])("rejects a malformed answer %#", async (body) => {
    const { api } = client((url) => (url.startsWith("/api/v1/auth") ? session() : json(200, body)));

    expect((await failure(api.getSwissDepartures())).kind).toBe("server");
  });
});

describe("rate limiting (429)", () => {
  function limited(headers: Record<string, string>) {
    return json(429, { error: { code: "rate_limited", message_key: "errors.rate_limited", retryable: true } }, headers);
  }

  it("is its own kind, retryable, with the seconds of Retry-After", async () => {
    const { api } = client((url) => (url.startsWith("/api/v1/auth") ? session() : limited({ "Retry-After": "7" })));

    const error = await failure(api.searchPlaces({ q: "GVA" }));

    expect(error.kind).toBe("rate_limited");
    expect(error.status).toBe(429);
    expect(error.code).toBe("rate_limited");
    expect(error.retryable).toBe(true);
    expect(error.retryAfter).toBe(7);
    expect(error.message).toBe("API error: rate_limited");
  });

  it("is not repeated automatically", async () => {
    const { api, calls } = client((url) =>
      url.startsWith("/api/v1/auth") ? session() : limited({ "Retry-After": "3" }),
    );

    await failure(api.getMe());

    expect(calls.filter((c) => c.url === "/api/v1/me")).toHaveLength(1);
  });

  it("from the auth endpoint too (limit by IP before initData is checked)", async () => {
    const { api } = client(() => limited({ "Retry-After": "60" }));

    const error = await failure(api.authenticate());

    expect(error.kind).toBe("rate_limited");
    expect(error.retryAfter).toBe(60);
  });

  it("without Retry-After keeps the kind and gives no delay", async () => {
    const { api } = client(() => limited({}));

    const error = await failure(api.authenticate());

    expect(error.kind).toBe("rate_limited");
    expect(error.retryAfter).toBeNull();
  });

  it("is still recognised when the body is not JSON (a proxy page)", async () => {
    const { api } = client(
      () => new Response("Too Many Requests", { status: 429, headers: { "Retry-After": "5" } }),
    );

    const error = await failure(api.authenticate());

    expect(error.kind).toBe("rate_limited");
    expect(error.retryable).toBe(true);
    expect(error.retryAfter).toBe(5);
  });

  it("reads an HTTP-date Retry-After against the client's clock", async () => {
    const date = new Date(NOW + 30_000).toUTCString(); // e.g. "Fri, 15 Jan 2027 08:00:30 GMT"
    const { api } = client(() => limited({ "Retry-After": date }));

    expect((await failure(api.authenticate())).retryAfter).toBe(30);
  });

  it("the other errors are unchanged and carry no delay", async () => {
    const { api } = client(() => apiError(503, "service_unavailable", true));

    const error = await failure(api.authenticate());

    expect(error.kind).toBe("unavailable");
    expect(error.retryAfter).toBeNull();
  });
});

describe("parseRetryAfter", () => {
  it.each([
    ["0", 0],
    ["1", 1],
    [" 120 ", 120],
    ["Thu, 01 Jan 1970 00:00:10 GMT", 10],
    ["Thu, 01 Jan 1970 00:00:00 GMT", 0], // a date in the past: no wait
    ["3600", 3600],
    ["3601", 3600], // capped at one hour
    ["9999999999", 3600],
    ["Fri, 01 Jan 2100 00:00:00 GMT", 3600], // a date years ahead is capped too
  ])("%s → %s s", (value, seconds) => {
    expect(parseRetryAfter(value, 0)).toBe(seconds);
  });

  it("the cap is one hour", () => {
    expect(MAX_RETRY_AFTER_SECONDS).toBe(3600);
  });

  it.each([
    null,
    "",
    "-1",
    "1.5",
    "+5",
    "soon",
    "2027-01-01",
    "1e3",
    "Thursday, 01-Jan-70 00:00:10 GMT",
    "12345678901",
    "Mon, 31 Feb 2027 00:00:00 GMT", // no such date (Date.parse would roll it to 3 March)
    "Fri, 01 Jan 1970 00:00:10 GMT", // 1 January 1970 was a Thursday
    "Thu, 01 Jan 1970 24:00:00 GMT",
  ])(
    "%s → no delay",
    (value) => {
      expect(parseRetryAfter(value, 0)).toBeNull();
    },
  );
});
