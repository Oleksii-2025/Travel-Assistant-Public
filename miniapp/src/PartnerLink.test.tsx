/**
 * The Aviasales partner link in the flight search, over a fake backend (no
 * network, no Travelpayouts). The links are test data shaped like the backend's signed
 * `/out` links, to a made-up partner host.
 */

import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";

import { createApiClient } from "./api/client";
import type { FlightEstimatesRequest, PartnerLinkRequest, Place } from "./api/types";
import { App } from "./App";
import { I18nProvider } from "./i18n/i18n";
import type { TelegramWebApp } from "./telegram/webapp";
import {
  CDG,
  INIT_DATA,
  PAR,
  PARTNER_OUT_LINK,
  SWISS_DEPARTURES,
  apiError,
  fakeFetch,
  hiddenDay,
  json,
  me,
  partnerLink,
  places,
  session,
  shownDay,
} from "./test/fakeBackend";

/** 7 December 2026, 11:00 in Zurich. */
const NOW = Date.parse("2026-12-07T10:00:00Z");
const ESTIMATES_URL = "/api/v1/flights/estimates";
const LINK_URL = "/api/v1/flights/partner-link";
const DAY_10 = "Thursday, 10 December 2026";
const DAY_12 = "Saturday, 12 December 2026";
const OPEN = "Open on Aviasales";
const NOTE = /Aviasales is an external site/;
const UNAVAILABLE = "A link to Aviasales is not available right now. Please try again later.";
const PREPARING = "Preparing the link to Aviasales…";
const SAME_DAY = "A link to Aviasales is not available for a return on the same day.";

type Handler = (request: PartnerLinkRequest) => Response | Promise<Response>;

function estimates(request: FlightEstimatesRequest, amount: string | null = null): Response {
  return json(
    200,
    {
      price_kind: "cached_estimate",
      currency: "CHF",
      selected_date: request.selected_date,
      unsupported_reason: null,
      amounts_shown: amount !== null,
      selected: amount === null ? hiddenDay(request.selected_date, 1) : shownDay(request.selected_date, amount, 1),
      other_dates: [],
    },
    { "Cache-Control": "no-store" },
  );
}

function catalog(q: string): Place[] {
  return q.toLowerCase().startsWith("par") ? [PAR, CDG] : [];
}

function backend(
  onLink: Handler = () => partnerLink(),
  onEstimates: (request: FlightEstimatesRequest) => Response | Promise<Response> = (r) => estimates(r),
) {
  return (url: string, init: RequestInit): Response | Promise<Response> => {
    if (url.startsWith("/api/v1/auth")) return session();
    if (url.startsWith("/api/v1/me")) return me("en");
    if (url === "/api/v1/places/swiss-departures") return places(...SWISS_DEPARTURES);
    if (url.startsWith(ESTIMATES_URL)) return onEstimates(JSON.parse(String(init.body)) as FlightEstimatesRequest);
    if (url.startsWith(LINK_URL)) return onLink(JSON.parse(String(init.body)) as PartnerLinkRequest);
    if (url.startsWith("/api/v1/places")) {
      const params = new URL(url, "https://app.example.test").searchParams;
      return places(...catalog(params.get("q") ?? ""));
    }
    return apiError(404, "not_found");
  };
}

function fakeWebApp() {
  const openLink = vi.fn();
  const app: TelegramWebApp = {
    initData: INIT_DATA,
    initDataUnsafe: { user: { id: 42, language_code: "en" } },
    colorScheme: "light",
    ready: vi.fn(),
    expand: vi.fn(),
    openLink,
    BackButton: { show: vi.fn(), hide: vi.fn(), onClick: vi.fn(), offClick: vi.fn() },
  };
  return { app, openLink };
}

interface Options {
  flightsEnabled?: boolean;
  partnerLinksEnabled?: boolean;
  trainsEnabled?: boolean;
}

function renderApp(handler: ReturnType<typeof backend>, options: Options = { flightsEnabled: true, partnerLinksEnabled: true }) {
  const fake = fakeFetch(handler);
  const client = createApiClient({
    getInitData: () => INIT_DATA,
    fetchImpl: fake.fetchImpl,
    linkOrigin: "https://app.example.test",
  });
  const { app, openLink } = fakeWebApp();
  render(
    <I18nProvider initialLanguage="en">
      <App webApp={app} hasInitData client={client} now={() => NOW} {...options} />
    </I18nProvider>,
  );
  return { calls: fake.calls, user: userEvent.setup(), openLink };
}

type User = ReturnType<typeof userEvent.setup>;
type Calls = ReturnType<typeof fakeFetch>["calls"];

const linkCalls = (calls: Calls) => calls.filter((call) => call.url.startsWith(LINK_URL));
const estimateCalls = (calls: Calls) => calls.filter((call) => call.url.startsWith(ESTIMATES_URL));
const searchButton = () => screen.getByRole("button", { name: "Search flights" });
const openButton = () => screen.queryByRole("button", { name: OPEN });

async function fillForm(user: User) {
  await waitFor(() => expect(screen.getByRole("button", { name: /^From:/ })).toBeEnabled());
  await user.click(screen.getByRole("button", { name: /^From:/ }));
  await user.click(screen.getByRole("button", { name: /Zurich Airport/ }));
  await user.click(screen.getByRole("button", { name: /^To:/ }));
  await user.type(screen.getByRole("searchbox"), "Paris");
  await user.click(await screen.findByRole("button", { name: /^Paris\s*City/ }));
  await user.click(screen.getByRole("button", { name: /^Departure date/ }));
  await user.click(screen.getByRole("button", { name: DAY_10 }));
}

async function addAdult(user: User) {
  await user.click(screen.getByRole("button", { name: /^Passengers and class/ }));
  await user.click(screen.getByRole("button", { name: "Add: Adults" }));
  await user.click(screen.getByRole("button", { name: "Done" }));
}

async function search(user: User) {
  await user.click(searchButton());
  return screen.findByRole("region", { name: "Cached observations" });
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

describe("switched off", () => {
  it.each([
    ["by default (VITE_PARTNER_LINKS_ENABLED is not set in tests)", { flightsEnabled: true }],
    ["when switched off", { flightsEnabled: true, partnerLinksEnabled: false }],
  ])("%s: a search asks for no link and shows no button", async (_name, options) => {
    const { user, calls, openLink } = renderApp(backend(), options);
    await fillForm(user);
    await search(user);
    expect(estimateCalls(calls)).toHaveLength(1);
    expect(linkCalls(calls)).toHaveLength(0);
    expect(openButton()).not.toBeInTheDocument();
    expect(screen.queryByText(NOTE)).not.toBeInTheDocument();
    expect(openLink).not.toHaveBeenCalled();
  });

  it("without the flight search nothing is asked, even with the link switched on", async () => {
    const { user, calls } = renderApp(backend(), { flightsEnabled: false, partnerLinksEnabled: true });
    await fillForm(user);
    await user.click(searchButton());
    expect(calls.filter((call) => call.url.startsWith("/api/v1/flights"))).toHaveLength(0);
    expect(openButton()).not.toBeInTheDocument();
  });
});

describe("switched on", () => {
  it("asks nothing on opening the screen or filling the form: only the search button asks", async () => {
    const { user, calls } = renderApp(backend());
    await fillForm(user);
    await addAdult(user);
    expect(linkCalls(calls)).toHaveLength(0);
    expect(openButton()).not.toBeInTheDocument();
  });

  it("one search asks once, with exactly the eight fields of the form, and shows the button", async () => {
    const { user, calls, openLink } = renderApp(backend());
    await fillForm(user);
    await addAdult(user);
    await search(user);

    const button = await screen.findByRole("button", { name: OPEN });
    expect(linkCalls(calls)).toHaveLength(1);
    expect(linkCalls(calls)[0]?.init.method).toBe("POST");
    expect(JSON.parse(String(linkCalls(calls)[0]?.init.body))).toEqual({
      origin: "ZRH",
      destination: "PAR",
      depart_date: "2026-12-10",
      return_date: null,
      cabin: "economy",
      adults: 2,
      children: 0,
      infants: 0,
    });
    expect(screen.getByText(NOTE)).toBeInTheDocument();
    // Nothing is opened until the user taps it.
    expect(openLink).not.toHaveBeenCalled();
    await user.click(button);
    expect(openLink).toHaveBeenCalledTimes(1);
    expect(openLink).toHaveBeenCalledWith(PARTNER_OUT_LINK);
    // A tap opens the link it has: no new request.
    await user.click(button);
    expect(openLink).toHaveBeenCalledTimes(2);
    expect(linkCalls(calls)).toHaveLength(1);
  });

  it("shows no price: the button and its note carry no amount", async () => {
    const { user } = renderApp(backend());
    await fillForm(user);
    const results = await search(user);
    await screen.findByRole("button", { name: OPEN });
    expect(screen.queryByText(/CHF/)).not.toBeInTheDocument();
    expect(within(results).queryByText(/CHF/)).not.toBeInTheDocument();
    expect(screen.getByText(NOTE).textContent).not.toMatch(/\d/);
  });

  it("re-renders and the settings screen do not ask again; the link stays with its search", async () => {
    const { user, calls } = renderApp(backend());
    await fillForm(user);
    await search(user);
    await screen.findByRole("button", { name: OPEN });
    await user.click(screen.getByRole("button", { name: "Settings" }));
    await user.click(await screen.findByRole("button", { name: /Back/ }));
    expect(await screen.findByRole("button", { name: OPEN })).toBeInTheDocument();
    expect(linkCalls(calls)).toHaveLength(1);
  });

  it("no link (null): no button, one neutral line, no technical message; the estimates stay", async () => {
    const { user, openLink } = renderApp(backend(() => partnerLink(null)));
    await fillForm(user);
    await search(user);
    expect(await screen.findByText(UNAVAILABLE)).toBeInTheDocument();
    expect(openButton()).not.toBeInTheDocument();
    expect(screen.queryByText(NOTE)).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(openLink).not.toHaveBeenCalled();
  });

  it.each([
    ["a server error", () => apiError(500, "internal_error")],
    ["a refused field", () => apiError(422, "validation_error")],
    ["the private API limit", () => apiError(429, "rate_limited", true)],
    ["a passing outage", () => apiError(503, "provider_unavailable", true)],
    ["a network failure", () => Promise.reject(new TypeError("Failed to fetch"))],
  ])("%s: no button, no technical message, the next search asks again", async (_name, failure) => {
    const { user, calls } = renderApp(backend(() => failure()));
    await fillForm(user);
    await search(user);
    await waitFor(() => expect(linkCalls(calls)).toHaveLength(1));
    expect(await screen.findByText(UNAVAILABLE)).toBeInTheDocument();
    expect(openButton()).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByText(/internal_error|validation_error|rate_limited|provider_unavailable/)).toBeNull();
    await user.click(searchButton());
    await waitFor(() => expect(linkCalls(calls)).toHaveLength(2));
  });

  it("switched off on the backend (503, not retryable): no button and no more requests", async () => {
    const { user, calls } = renderApp(backend(() => apiError(503, "service_unavailable", false)));
    await fillForm(user);
    await search(user);
    await waitFor(() => expect(linkCalls(calls)).toHaveLength(1));
    expect(openButton()).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    // Switched off is not "try again later": no line at all.
    expect(screen.queryByText(UNAVAILABLE)).not.toBeInTheDocument();
    await addAdult(user);
    await search(user);
    await waitFor(() => expect(estimateCalls(calls)).toHaveLength(2));
    expect(linkCalls(calls)).toHaveLength(1);
  });

  it.each([
    ["another host", "https://evil.example/out?u=x&exp=1&sig=y"],
    ["another path", "https://app.example.test/redirect?u=x&exp=1&sig=y"],
    ["no signature", "https://app.example.test/out?u=x&exp=1"],
    ["an extra parameter", "https://app.example.test/out?u=x&exp=1&sig=y&next=z"],
    ["a repeated parameter", "https://app.example.test/out?u=x&u=z&exp=1&sig=y"],
    ["user info", "https://user@app.example.test/out?u=x&exp=1&sig=y"],
    ["a port", "https://app.example.test:8443/out?u=x&exp=1&sig=y"],
    ["a fragment", "https://app.example.test/out?u=x&exp=1&sig=y#top"],
    ["http", "http://app.example.test/out?u=x&exp=1&sig=y"],
    ["javascript", "javascript:alert(1)"],
    ["an empty text", ""],
    ["a number", 42],
  ])("an unusable link (%s) is never shown or opened", async (_name, url) => {
    const { user, calls, openLink } = renderApp(backend(() => json(200, { url })));
    await fillForm(user);
    await search(user);
    await waitFor(() => expect(linkCalls(calls)).toHaveLength(1));
    expect(openButton()).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(openLink).not.toHaveBeenCalled();
  });

  it("a changed search drops the link: no button for another route, date or passengers", async () => {
    const { user, calls } = renderApp(backend());
    await fillForm(user);
    await search(user);
    await screen.findByRole("button", { name: OPEN });

    await addAdult(user); // the estimates stay (passengers are not part of them) …
    expect(screen.getByRole("region", { name: "Cached observations" })).toBeInTheDocument();
    expect(openButton()).not.toBeInTheDocument(); // … but the link was for one adult

    await search(user);
    await screen.findByRole("button", { name: OPEN });
    expect(linkCalls(calls)).toHaveLength(2);
    await user.click(screen.getByRole("button", { name: /^Departure date/ }));
    await user.click(screen.getByRole("button", { name: DAY_12 }));
    expect(openButton()).not.toBeInTheDocument();
  });

  it.each([
    ["the provider is unavailable", () => apiError(503, "provider_unavailable", true)],
    ["the provider timed out", () => apiError(504, "provider_timeout", true)],
    ["the shared budget is busy", () => apiError(503, "provider_busy", true)],
    ["the network failed", () => Promise.reject(new TypeError("Failed to fetch"))],
  ])("an estimates error (%s): the error stays and the search can go on at Aviasales", async (_name, failing) => {
    const { user, calls, openLink } = renderApp(backend(undefined, failing));
    await fillForm(user);
    await user.click(searchButton());
    const alert = await screen.findByRole("alert");
    expect(await screen.findByRole("button", { name: OPEN })).toBeInTheDocument();
    expect(alert).toBeInTheDocument();
    expect(screen.getByText(NOTE)).toBeInTheDocument();
    expect(linkCalls(calls)).toHaveLength(1);
    await user.click(screen.getByRole("button", { name: OPEN }));
    expect(openLink).toHaveBeenCalledTimes(1);
  });

  it("an estimates error with no link: the error and one neutral line, no button", async () => {
    const { user } = renderApp(
      backend(
        () => json(200, { url: null }),
        () => apiError(503, "provider_unavailable", true),
      ),
    );
    await fillForm(user);
    await user.click(searchButton());
    await screen.findByRole("alert");
    expect(await screen.findByText(UNAVAILABLE)).toBeInTheDocument();
    expect(openButton()).not.toBeInTheDocument();
  });

  it("estimates switched off on the backend: no button, the link is not offered either", async () => {
    const { user } = renderApp(
      backend(
        () => apiError(503, "service_unavailable", false),
        () => apiError(503, "service_unavailable", false),
      ),
    );
    await fillForm(user);
    await user.click(searchButton());
    await screen.findByRole("alert");
    await waitFor(() => expect(openButton()).not.toBeInTheDocument());
    expect(screen.queryByText(UNAVAILABLE)).not.toBeInTheDocument();
  });

  it("no cached figures (an empty answer): the button is offered with the empty note", async () => {
    const empty = (request: FlightEstimatesRequest) =>
      json(200, {
        price_kind: "cached_estimate",
        currency: "CHF",
        selected_date: request.selected_date,
        unsupported_reason: null,
        amounts_shown: true,
        selected: null,
        other_dates: [],
      });
    const { user } = renderApp(backend(undefined, empty));
    await fillForm(user);
    await search(user);
    expect(await screen.findByRole("button", { name: OPEN })).toBeInTheDocument();
    expect(screen.getByText(/No suitable cached price observations/)).toBeInTheDocument();
  });

  it("a second tap while the search runs asks only once", async () => {
    let releaseLink: (response: Response) => void = () => undefined;
    let releaseEstimates: (response: Response) => void = () => undefined;
    const slowLink = new Promise<Response>((done) => {
      releaseLink = done;
    });
    const slowEstimates = new Promise<Response>((done) => {
      releaseEstimates = done;
    });
    const { user, calls } = renderApp(
      backend(
        () => slowLink,
        () => slowEstimates,
      ),
    );
    await fillForm(user);
    await user.click(searchButton());
    await user.click(searchButton()); // disabled while the search runs
    releaseEstimates(estimates({ origin: "ZRH", destination: "PAR", selected_date: "2026-12-10", cabin: "economy", one_way: true }));
    releaseLink(partnerLink());
    await screen.findByRole("button", { name: OPEN });
    expect(linkCalls(calls)).toHaveLength(1);
    expect(estimateCalls(calls)).toHaveLength(1);
  });

  it("a new search of the same form while its link is still on its way does not ask again", async () => {
    let releaseLink: (response: Response) => void = () => undefined;
    const slowLink = new Promise<Response>((done) => {
      releaseLink = done;
    });
    const { user, calls } = renderApp(backend(() => slowLink));
    await fillForm(user);
    await search(user);
    await search(user); // the estimates are back, the link is not yet
    expect(estimateCalls(calls)).toHaveLength(2);
    expect(linkCalls(calls)).toHaveLength(1);
    releaseLink(partnerLink());
    await screen.findByRole("button", { name: OPEN });
    expect(linkCalls(calls)).toHaveLength(1);
  });

  it("a link on another origin than the app's own is refused by the API client", async () => {
    const other = PARTNER_OUT_LINK.replace("app.example.test", "app.example.org");
    const { user, calls, openLink } = renderApp(backend(() => partnerLink(other)));
    await fillForm(user);
    await search(user);
    await waitFor(() => expect(linkCalls(calls)).toHaveLength(1));
    expect(openButton()).not.toBeInTheDocument();
    expect(openLink).not.toHaveBeenCalled();
  });

  it("the train search never asks for a partner link", async () => {
    const { user, calls } = renderApp(backend(), { flightsEnabled: true, partnerLinksEnabled: true, trainsEnabled: true });
    await user.click(await screen.findByRole("radio", { name: "Trains" }));
    expect(linkCalls(calls)).toHaveLength(0);
    expect(openButton()).not.toBeInTheDocument();
  });
});

async function chooseCabin(user: User, cabin: "Economy" | "Business") {
  await user.click(screen.getByRole("button", { name: /^Passengers and class/ }));
  await user.click(screen.getByRole("radio", { name: cabin }));
  await user.click(screen.getByRole("button", { name: "Done" }));
}

async function roundTrip(user: User, day: string = DAY_12) {
  await user.click(screen.getByRole("radio", { name: "Round trip" }));
  await user.click(screen.getByRole("button", { name: /^Return date/ }));
  await user.click(screen.getByRole("button", { name: day }));
}

describe("modes the estimates do not cover", () => {
  const MODES = [
    [
      "business",
      async (user: User) => chooseCabin(user, "Business"),
      "Estimates are not available for Business class yet. Search to continue on Aviasales, where prices and seats are shown.",
      { cabin: "business", return_date: null },
    ],
    [
      "a round trip",
      async (user: User) => roundTrip(user),
      "Estimates are not available for return trips yet. Search to continue on Aviasales, where prices and seats are shown.",
      { cabin: "economy", return_date: "2026-12-12" },
    ],
    [
      "business and a round trip",
      async (user: User) => {
        await chooseCabin(user, "Business");
        await roundTrip(user);
      },
      "Estimates are only available for one-way trips in Economy. Search to continue on Aviasales, where prices and seats are shown.",
      { cabin: "business", return_date: "2026-12-12" },
    ],
  ] as const;

  it.each(MODES)(
    "%s: the search asks for the link only (no estimates request) and offers the button",
    async (_name, choose, message, fields) => {
      const { user, calls, openLink } = renderApp(backend());
      await fillForm(user);
      await choose(user);
      expect(screen.getByText(message)).toBeInTheDocument();
      expect(screen.queryAllByText(/Estimates are (not|only) available/)).toHaveLength(1);
      expect(linkCalls(calls)).toHaveLength(0);
      expect(searchButton()).toBeEnabled();

      await user.click(searchButton());
      const button = await screen.findByRole("button", { name: OPEN });
      expect(estimateCalls(calls)).toHaveLength(0);
      expect(linkCalls(calls)).toHaveLength(1);
      expect(JSON.parse(String(linkCalls(calls)[0]?.init.body))).toEqual({
        origin: "ZRH",
        destination: "PAR",
        depart_date: "2026-12-10",
        adults: 1,
        children: 0,
        infants: 0,
        ...fields,
      });
      // No estimates region, no figure and no "cached estimates" wording for this mode.
      expect(screen.queryByRole("region", { name: "Cached observations" })).not.toBeInTheDocument();
      expect(screen.queryByText(/CHF/)).not.toBeInTheDocument();
      expect(screen.getByText(NOTE)).toBeInTheDocument();
      await user.click(button);
      expect(openLink).toHaveBeenCalledExactlyOnceWith(PARTNER_OUT_LINK);
    },
  );

  // Without the link a round trip cannot even be chosen (see
  // RoundTripAvailability.test.tsx), so only Business is left to check here.
  it.each(MODES.filter(([name]) => !name.includes("round trip")))("%s with the partner link switched off: unchanged, disabled and no request", async (_name, choose) => {
    const { user, calls } = renderApp(backend(), { flightsEnabled: true, partnerLinksEnabled: false });
    await fillForm(user);
    await choose(user);
    expect(searchButton()).toBeDisabled();
    expect(screen.getByText(/Choose (One way|Economy)/)).toBeInTheDocument();
    await user.click(searchButton());
    expect(calls.filter((c) => c.url.startsWith("/api/v1/flights"))).toHaveLength(0);
  });

  it("switched off on the backend: those modes go back to disabled with the old message", async () => {
    const { user, calls } = renderApp(backend(() => apiError(503, "service_unavailable", false)));
    await fillForm(user);
    await chooseCabin(user, "Business");
    await user.click(searchButton());
    await waitFor(() => expect(linkCalls(calls)).toHaveLength(1));
    await waitFor(() => expect(searchButton()).toBeDisabled());
    expect(
      screen.getByText("Estimates are not available for Business class yet. Choose Economy to search."),
    ).toBeInTheDocument();
    expect(openButton()).not.toBeInTheDocument();
    expect(screen.queryByText(UNAVAILABLE)).not.toBeInTheDocument();
    expect(estimateCalls(calls)).toHaveLength(0);
  });

  it("several passengers in a link-only mode are sent as chosen", async () => {
    const { user, calls } = renderApp(backend());
    await fillForm(user);
    await addAdult(user);
    await chooseCabin(user, "Business");
    await user.click(searchButton());
    await screen.findByRole("button", { name: OPEN });
    expect(JSON.parse(String(linkCalls(calls)[0]?.init.body))).toMatchObject({ adults: 2, cabin: "business" });
  });

  it("while the link is prepared: one status line, a disabled search, then the button", async () => {
    let answer: (response: Response) => void = () => undefined;
    const { user, calls } = renderApp(backend(() => new Promise<Response>((resolve) => (answer = resolve))));
    await fillForm(user);
    await chooseCabin(user, "Business");
    await user.click(searchButton());
    expect(await screen.findByText(PREPARING)).toBeInTheDocument();
    expect(searchButton()).toBeDisabled();
    await user.click(searchButton());
    expect(linkCalls(calls)).toHaveLength(1);
    answer(partnerLink());
    await screen.findByRole("button", { name: OPEN });
    expect(screen.queryByText(PREPARING)).not.toBeInTheDocument();
  });

  it("changing the form while the link is prepared cancels it: no button for the old search", async () => {
    let answer: (response: Response) => void = () => undefined;
    const { user, calls } = renderApp(backend(() => new Promise<Response>((resolve) => (answer = resolve))));
    await fillForm(user);
    await chooseCabin(user, "Business");
    await user.click(searchButton());
    await screen.findByText(PREPARING);
    await addAdult(user);
    expect(screen.queryByText(PREPARING)).not.toBeInTheDocument();
    answer(partnerLink());
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(openButton()).not.toBeInTheDocument();
    expect(linkCalls(calls)).toHaveLength(1);
    expect(linkCalls(calls)[0]?.init.signal?.aborted).toBe(true);
  });

  it("no link for a link-only mode: one neutral line instead of the button", async () => {
    const { user } = renderApp(backend(() => partnerLink(null)));
    await fillForm(user);
    await roundTrip(user);
    await user.click(searchButton());
    expect(await screen.findByText(UNAVAILABLE)).toBeInTheDocument();
    expect(openButton()).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("a return on the departure day: no link request, the search stays disabled, the reason is shown", async () => {
    const { user, calls } = renderApp(backend());
    await fillForm(user);
    await roundTrip(user, DAY_10);
    expect(screen.getByText(SAME_DAY)).toBeInTheDocument();
    expect(
      screen.getByText("Estimates are not available for return trips yet. Choose One way to search."),
    ).toBeInTheDocument();
    expect(searchButton()).toBeDisabled();
    await user.click(searchButton());
    expect(calls.filter((c) => c.url.startsWith("/api/v1/flights"))).toHaveLength(0);
  });

  it("back to economy one way: estimates and the link again, the link-only texts are gone", async () => {
    const { user, calls } = renderApp(backend());
    await fillForm(user);
    await chooseCabin(user, "Business");
    await user.click(searchButton());
    await screen.findByRole("button", { name: OPEN });
    await chooseCabin(user, "Economy");
    expect(openButton()).not.toBeInTheDocument();
    expect(screen.queryByText(/Estimates are (not|only) available/)).not.toBeInTheDocument();
    await search(user);
    await screen.findByRole("button", { name: OPEN });
    expect(estimateCalls(calls)).toHaveLength(1);
    expect(linkCalls(calls)).toHaveLength(2);
  });
});
