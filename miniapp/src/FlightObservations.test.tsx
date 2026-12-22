/**
 * The flight observations through the whole app — App, the search screen,
 * the real API client with its validator and the list — over a fake backend (no network,
 * no Travelpayouts). The answers are test data shaped like the backend's contract.
 */

import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { createApiClient } from "./api/client";
import type { FlightObservations, FlightObservationsRequest, ObservationDirection, Place } from "./api/types";
import { App } from "./App";
import { I18nProvider } from "./i18n/i18n";
import type { TelegramWebApp } from "./telegram/webapp";
import {
  CDG,
  INIT_DATA,
  PAR,
  SWISS_DEPARTURES,
  apiError,
  fakeFetch,
  flightEstimates,
  json,
  me,
  places,
  session,
} from "./test/fakeBackend";
import { time } from "./test/observations";

/** 7 December 2026, 11:00 in Zurich. */
const NOW = Date.parse("2026-12-07T10:00:00Z");
const OBSERVATIONS_URL = "/api/v1/flights/observations";
const ESTIMATES_URL = "/api/v1/flights/estimates";
const DAY_10 = "Thursday, 10 December 2026";
const DAY_12 = "Saturday, 12 December 2026";

function direction(day: string, from: string, to: string): ObservationDirection {
  return {
    departure: time(`${day}T07:05`, 60),
    arrival: time(`${day}T08:20`, 60),
    duration_minutes: 75,
    legs: [
      {
        origin: from,
        destination: to,
        departure: time(`${day}T07:05`, 60),
        arrival: time(`${day}T08:20`, 60),
        carrier: "LX",
        flight_number: "632",
      },
    ],
    connections: [],
  };
}

/** The backend's answer for the request: one observation on the requested days. */
function answer(request: FlightObservationsRequest): Response {
  return json(200, answerBody(request), { "Cache-Control": "no-store" });
}

function answerBody(request: FlightObservationsRequest): FlightObservations {
  const back = request.return_date;
  const body: FlightObservations = {
    price_kind: "cached_observation",
    currency: "CHF",
    trip_type: back === null ? "one_way" : "round_trip",
    depart_date: request.depart_date,
    return_date: back,
    status: "found",
    amounts_shown: true,
    observations: [
      {
        amount: back === null ? "182" : "431.5",
        freshness: "t1",
        observed_at: "2026-12-07T08:00:00Z",
        observed_hours_ago: 2,
        baggage: "unknown",
        outbound: direction(request.depart_date, "ZRH", "CDG"),
        inbound: back === null ? null : direction(back, "CDG", "ZRH"),
      },
    ],
  };
  return body;
}

function catalog(q: string): Place[] {
  return q.toLowerCase().startsWith("par") ? [PAR, CDG] : [];
}

type Observe = (request: FlightObservationsRequest) => Response;

function backend(onObservations: Observe = answer) {
  return (url: string, init: RequestInit): Response => {
    if (url.startsWith("/api/v1/auth")) return session();
    if (url.startsWith("/api/v1/me")) return me("en");
    if (url === "/api/v1/places/swiss-departures") return places(...SWISS_DEPARTURES);
    if (url.startsWith(OBSERVATIONS_URL)) {
      return onObservations(JSON.parse(String(init.body)) as FlightObservationsRequest);
    }
    if (url.startsWith(ESTIMATES_URL)) return flightEstimates();
    if (url.startsWith("/api/v1/places")) {
      const params = new URL(url, "https://app.example.test").searchParams;
      return places(...catalog(params.get("q") ?? ""));
    }
    return apiError(404, "not_found");
  };
}

function fakeWebApp(): TelegramWebApp {
  return {
    initData: INIT_DATA,
    initDataUnsafe: { user: { id: 42, language_code: "en" } },
    colorScheme: "light",
    ready: vi.fn(),
    expand: vi.fn(),
    BackButton: { show: vi.fn(), hide: vi.fn(), onClick: vi.fn(), offClick: vi.fn() },
  };
}

function renderApp(handler: ReturnType<typeof backend>, observationsEnabled: boolean) {
  const fake = fakeFetch(handler);
  const client = createApiClient({ getInitData: () => INIT_DATA, fetchImpl: fake.fetchImpl });
  render(
    <I18nProvider initialLanguage="en">
      <App
        webApp={fakeWebApp()}
        hasInitData
        client={client}
        now={() => NOW}
        flightsEnabled
        observationsEnabled={observationsEnabled}
      />
    </I18nProvider>,
  );
  return { calls: fake.calls, user: userEvent.setup() };
}

type User = ReturnType<typeof userEvent.setup>;
type Calls = ReturnType<typeof fakeFetch>["calls"];

const bodies = (calls: Calls, path: string) =>
  calls.filter((call) => call.url.startsWith(path)).map((call) => JSON.parse(String(call.init.body)) as unknown);

async function fillOneWay(user: User) {
  await user.click(await screen.findByRole("button", { name: /^From:/ }));
  await user.click(screen.getByRole("button", { name: /Zurich Airport/ }));
  await user.click(screen.getByRole("button", { name: /^To:/ }));
  await user.type(screen.getByRole("searchbox"), "Paris");
  await user.click(await screen.findByRole("button", { name: /^Paris\s*City/ }));
  await user.click(screen.getByRole("button", { name: /^Departure date/ }));
  await user.click(screen.getByRole("button", { name: DAY_10 }));
}

const searchButton = () => screen.getByRole("button", { name: "Search flights" });
const results = () => screen.findByRole("region", { name: "Cached flight observations" });

describe("flight observations through the whole app (both flags on)", () => {
  it("one way: exactly the four fields, never an estimates request, the observation shown", async () => {
    const { user, calls } = renderApp(backend(), true);
    await fillOneWay(user);
    await user.click(searchButton());
    const region = await results();

    expect(bodies(calls, OBSERVATIONS_URL)).toEqual([
      { origin: "ZRH", destination: "PAR", depart_date: "2026-12-10", return_date: null },
    ]);
    expect(bodies(calls, ESTIMATES_URL)).toEqual([]);
    expect(within(region).getByText("≈ CHF 182.00")).toBeInTheDocument();
    expect(within(region).getByText(/LX 632 · ZRH 07:05 \(UTC\+1\) → CDG 08:20 \(UTC\+1\)/)).toBeInTheDocument();
    expect(within(region).queryByRole("heading", { name: "Return" })).not.toBeInTheDocument();
  });

  it("round trip: the return date is sent and one total is shown for the whole trip", async () => {
    const { user, calls } = renderApp(backend(), true);
    await user.click(await screen.findByRole("radio", { name: "Round trip" }));
    await fillOneWay(user);
    await user.click(screen.getByRole("button", { name: /^Return date/ }));
    await user.click(screen.getByRole("button", { name: DAY_12 }));
    await user.click(searchButton());
    const region = await results();

    expect(bodies(calls, OBSERVATIONS_URL)).toEqual([
      { origin: "ZRH", destination: "PAR", depart_date: "2026-12-10", return_date: "2026-12-12" },
    ]);
    expect(within(region).getByText("≈ CHF 431.50 for the whole round trip")).toBeInTheDocument();
    expect(within(region).getByRole("heading", { name: "Return" })).toBeInTheDocument();
  });

  it("an answer the client cannot read is an error, never shown in part", async () => {
    // A whole answer with one value the app does not know, and one without its directions.
    const unknownStatus: Observe = (request) => json(200, { ...answerBody(request), status: "maybe" });
    const noOutbound: Observe = (request) => {
      const body = answerBody(request);
      const [item] = body.observations;
      return json(200, { ...body, observations: [{ ...item, outbound: undefined }] });
    };
    for (const handler of [unknownStatus, noOutbound]) {
      const { user, calls } = renderApp(backend(handler), true);
      await fillOneWay(user);
      await user.click(searchButton());
      expect(await screen.findByRole("alert")).toBeInTheDocument();
      expect(screen.queryByText(/≈ CHF/)).not.toBeInTheDocument();
      expect(bodies(calls, OBSERVATIONS_URL)).toHaveLength(1);
      document.body.innerHTML = "";
    }
  });
});

describe("VITE_FLIGHT_OBSERVATIONS_ENABLED off", () => {
  it("the estimates are searched as before; observations never", async () => {
    const { user, calls } = renderApp(backend(), false);
    await fillOneWay(user);
    await user.click(searchButton());
    await waitFor(() => expect(bodies(calls, ESTIMATES_URL)).toHaveLength(1));

    expect(bodies(calls, OBSERVATIONS_URL)).toEqual([]);
    expect(screen.queryByRole("region", { name: "Cached flight observations" })).not.toBeInTheDocument();
  });
});
