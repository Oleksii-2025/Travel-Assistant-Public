/**
 * A fake of the backend endpoints for tests. Responses follow the real contracts;
 * the place items are copied from the real catalog's fields, but
 * the tests only check how the app shows whatever the backend returns.
 */

import type { Place } from "../api/types";

export const INIT_DATA = "query_id=AAHtest&user=%7B%22id%22%3A42%7D&auth_date=1&hash=abc";
export const TOKEN = "v1.dGVzdC1wYXlsb2Fk.c2lnbmF0dXJlLW9mLXRoZS10ZXN0LXRva2VuLTAwMDE";

export function json(status: number, body: unknown, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

export function apiError(status: number, code: string, retryable = false) {
  return json(status, { error: { code, message_key: `errors.${code}`, retryable } });
}

export function session(token = TOKEN, expiresIn = 43_200) {
  return json(200, { access_token: token, token_type: "bearer", expires_in: expiresIn });
}

export const GVA: Place = {
  code: "GVA",
  kind: "airport",
  name: "Geneva Airport",
  display_name: "Geneva Airport (GVA)",
  display_lang: "en",
  country: "CH",
  city_code: null,
  airports: [],
};

export const PAR: Place = {
  code: "PAR",
  kind: "city",
  name: "Paris",
  display_name: "Paris (PAR)",
  display_lang: "en",
  country: "FR",
  city_code: null,
  airports: ["CDG", "ORY"],
};

export const CDG: Place = {
  code: "CDG",
  kind: "airport",
  name: "Paris Charles de Gaulle Airport",
  display_name: "Paris Charles de Gaulle Airport (CDG)",
  display_lang: "en",
  country: "FR",
  city_code: "PAR",
  airports: [],
};

export const ZRH: Place = {
  code: "ZRH",
  kind: "airport",
  name: "Zurich Airport",
  display_name: "Zurich Airport (ZRH)",
  display_lang: "en",
  country: "CH",
  city_code: null,
  airports: [],
};

export const ORY: Place = {
  code: "ORY",
  kind: "airport",
  name: "Paris Orly Airport",
  display_name: "Paris Orly Airport (ORY)",
  display_lang: "en",
  country: "FR",
  city_code: "PAR",
  airports: [],
};

/** In the real catalog BSL is a Swiss departure airport with country FR. */
export const BSL: Place = {
  code: "BSL",
  kind: "airport",
  name: "EuroAirport Basel-Mulhouse-Freiburg",
  display_name: "EuroAirport Basel-Mulhouse-Freiburg (BSL)",
  display_lang: "en",
  country: "FR",
  city_code: null,
  airports: [],
};

/** GET /api/v1/places/swiss-departures of the real catalog (same order). */
export const SWISS_DEPARTURES: readonly Place[] = [ZRH, GVA, BSL];

/** A GET/PATCH /api/v1/me answer. */
export function me(language = "en", airport: Place | null = null) {
  return json(
    200,
    { language, home_airport: airport?.code ?? null, home_airport_place: airport },
    { "Cache-Control": "no-store" },
  );
}

export function places(...items: Place[]) {
  return json(200, { items }, { "Cache-Control": "no-store" });
}

export interface Call {
  url: string;
  init: RequestInit;
}

/** A fetch that answers with `handler` and records every call. */
export function fakeFetch(handler: (url: string, init: RequestInit) => Response | Promise<Response>) {
  const calls: Call[] = [];
  const fetchImpl = (async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const url = typeof input === "string" ? input : input.toString();
    calls.push({ url, init });
    return handler(url, init);
  }) as typeof fetch;
  return { fetchImpl, calls };
}

export function header(call: Call, name: string): string | null {
  return new Headers(call.init.headers).get(name);
}
