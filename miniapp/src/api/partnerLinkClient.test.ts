/**
 * The API client's POST /api/v1/flights/partner-link. Only the fake fetch of
 * src/test/fakeBackend.ts: no network, no backend.
 */
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";

import {
  INIT_DATA,
  PARTNER_LINK_REQUEST,
  PARTNER_OUT_LINK,
  TOKEN,
  apiError,
  fakeFetch,
  header,
  json,
  partnerLink,
  session,
} from "../test/fakeBackend";
import { createApiClient, isOutLink } from "./client";
import { ApiError } from "./errors";
import type { PartnerLinkRequest } from "./types";

const PATH = "/api/v1/flights/partner-link";
const ORIGIN = "https://app.example.test";

function client(
  handler: (url: string, init: RequestInit) => Response | Promise<Response>,
  linkOrigin: string | null | "default" = ORIGIN,
) {
  const fake = fakeFetch((url, init) => (url.startsWith("/api/v1/auth") ? session() : handler(url, init)));
  const options = { getInitData: () => INIT_DATA, fetchImpl: fake.fetchImpl };
  const api = createApiClient(linkOrigin === "default" ? options : { ...options, linkOrigin });
  return { api, calls: fake.calls };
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
  for (const spy of consoleSpies) spy.mockRestore();
});

describe("getPartnerLink", () => {
  it("posts exactly the eight fields with the session, uncached", async () => {
    const { api, calls } = client(() => partnerLink());
    const extra = {
      ...PARTNER_LINK_REQUEST,
      source: "telegram_bot",
      sub_id: "x",
      url: "https://evil.example",
    } as unknown as PartnerLinkRequest;
    await expect(api.getPartnerLink(extra)).resolves.toBe(PARTNER_OUT_LINK);

    const call = calls.find((c) => c.url === PATH);
    expect(call?.init.method).toBe("POST");
    expect(header(call!, "Authorization")).toBe(`Bearer ${TOKEN}`);
    expect(header(call!, "Content-Type")).toBe("application/json");
    expect(call?.init.cache).toBe("no-store");
    expect(call?.init.credentials).toBe("omit");
    expect(JSON.parse(String(call?.init.body))).toEqual(PARTNER_LINK_REQUEST);
  });

  it("null means no link", async () => {
    const { api } = client(() => partnerLink(null));
    await expect(api.getPartnerLink(PARTNER_LINK_REQUEST)).resolves.toBeNull();
  });

  it.each([
    ["no url field", {}],
    ["a list", []],
    ["a number", { url: 1 }],
    ["a list as url", { url: [] }],
    ["a relative link", { url: "/out?u=x&exp=1&sig=y" }],
    ["another origin", { url: PARTNER_OUT_LINK.replace("app.example.test", "evil.example") }],
    ["another path", { url: PARTNER_OUT_LINK.replace("/out?", "/go?") }],
    ["the partner link itself", { url: "https://partner.example/click?u=ZRH1402PAR1" }],
  ])("an unusable answer (%s) is an error, never a link", async (_name, body) => {
    const { api } = client(() => json(200, body));
    const error = await failure(api.getPartnerLink(PARTNER_LINK_REQUEST));
    expect([error.kind, error.code, error.retryable]).toEqual(["server", "unexpected_response", false]);
  });

  it("without an https origin of the app (jsdom: http) every link is refused", async () => {
    expect(window.location.protocol).not.toBe("https:");
    for (const origin of ["default", null] as const) {
      const { api } = client(() => partnerLink(), origin);
      const error = await failure(api.getPartnerLink(PARTNER_LINK_REQUEST));
      expect(error.code).toBe("unexpected_response");
      const { api: none } = client(() => partnerLink(null), origin);
      await expect(none.getPartnerLink(PARTNER_LINK_REQUEST)).resolves.toBeNull();
    }
  });

  it("keeps the backend's errors (switched off: 503, not retryable)", async () => {
    const { api } = client(() => apiError(503, "service_unavailable", false));
    const error = await failure(api.getPartnerLink(PARTNER_LINK_REQUEST));
    expect([error.kind, error.status, error.retryable]).toEqual(["unavailable", 503, false]);
  });
});

describe("isOutLink", () => {
  it("accepts a signed /out link", () => {
    expect(isOutLink(PARTNER_OUT_LINK)).toBe(true);
    expect(isOutLink("https://app.example.test/out?exp=1&sig=y&u=x")).toBe(true);
  });

  it.each([
    "http://app.example.test/out?u=x&exp=1&sig=y",
    "https://app.example.test/out",
    "https://app.example.test/out?u=x&exp=1",
    "https://app.example.test/out?u=x&exp=1&sig=",
    "https://app.example.test/out?u=x&exp=1&sig=y&a=b",
    "https://app.example.test/out?u=x&u=x&exp=1&sig=y",
    "https://app.example.test/out/?u=x&exp=1&sig=y",
    "https://app.example.test/Out?u=x&exp=1&sig=y",
    "https://app.example.test/x/../out?u=x&exp=1&sig=y",
    "https://user:pw@app.example.test/out?u=x&exp=1&sig=y",
    "https://app.example.test:443/out?u=x&exp=1&sig=y",
    "https://app.example.test:8443/out?u=x&exp=1&sig=y",
    "https://app.example.test/out?u=x&exp=1&sig=y#f",
    "https://app.example.test\\@evil.example/out?u=x&exp=1&sig=y",
    "javascript:alert(1)//https://",
    " https://app.example.test/out?u=x&exp=1&sig=y",
    "",
    null,
    42,
    `https://app.example.test/out?u=${"x".repeat(5000)}&exp=1&sig=y`,
  ])("refuses %j", (value) => {
    expect(isOutLink(value)).toBe(false);
  });
});
