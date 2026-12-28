/**
 * The flight estimates in the app, over a fake backend (no network, no
 * Travelpayouts). The answers are test data shaped like the backend's contract.
 */

import { readFileSync } from "node:fs";
import { join } from "node:path";

import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { createApiClient } from "./api/client";
import type { DayEstimate, FlightEstimates, FlightEstimatesRequest, Place } from "./api/types";
import { App } from "./App";
import { I18nProvider } from "./i18n/i18n";
import type { TelegramWebApp } from "./telegram/webapp";
import {
  CDG,
  GVA,
  INIT_DATA,
  PAR,
  SWISS_DEPARTURES,
  apiError,
  fakeFetch,
  hiddenDay,
  json,
  me,
  places,
  session,
  shownDay,
} from "./test/fakeBackend";

/** 7 December 2026, 11:00 in Zurich. */
const NOW = Date.parse("2026-12-07T10:00:00Z");
const ESTIMATES_URL = "/api/v1/flights/estimates";
const DAY_10 = "Thursday, 10 December 2026";
const DAY_12 = "Saturday, 12 December 2026";

type Estimates = (request: FlightEstimatesRequest) => Response | Promise<Response>;

/** An answer for the request's own day: 59 CHF on it, two other days of its month. */
function answer(request: FlightEstimatesRequest, changes: Partial<FlightEstimates> = {}): Response {
  const day = request.selected_date;
  const month = day.slice(0, 7);
  const others: DayEstimate[] = [
    shownDay(`${month}-08`, "64.5", 0),
    shownDay(`${month}-20`, "9999.99", null),
  ].filter((other) => other.depart_date !== day);
  return json(
    200,
    {
      price_kind: "cached_estimate",
      currency: "CHF",
      selected_date: day,
      unsupported_reason: null,
      amounts_shown: true,
      selected: shownDay(day, "59", 1),
      other_dates: others,
      ...changes,
    },
    { "Cache-Control": "no-store" },
  );
}

function catalog(q: string): Place[] {
  const text = q.toLowerCase();
  if (text.startsWith("par")) return [PAR, CDG];
  if (text.startsWith("gen")) return [GVA];
  return [];
}

function backend(onEstimates: Estimates = (request) => answer(request)) {
  return (url: string, init: RequestInit): Response | Promise<Response> => {
    if (url.startsWith("/api/v1/auth")) return session();
    if (url.startsWith("/api/v1/me")) return me("en");
    if (url === "/api/v1/places/swiss-departures") return places(...SWISS_DEPARTURES);
    if (url.startsWith(ESTIMATES_URL)) return onEstimates(JSON.parse(String(init.body)) as FlightEstimatesRequest);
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

function renderApp(
  handler: ReturnType<typeof backend>,
  options: { flightsEnabled?: boolean; trainsEnabled?: boolean; now?: number } = {},
) {
  const fake = fakeFetch(handler);
  const client = createApiClient({ getInitData: () => INIT_DATA, fetchImpl: fake.fetchImpl });
  const props: { flightsEnabled?: boolean; trainsEnabled?: boolean } = {};
  if (options.flightsEnabled !== undefined) props.flightsEnabled = options.flightsEnabled;
  if (options.trainsEnabled !== undefined) props.trainsEnabled = options.trainsEnabled;
  render(
    <I18nProvider initialLanguage="en">
      <App webApp={fakeWebApp()} hasInitData client={client} now={() => options.now ?? NOW} {...props} />
    </I18nProvider>,
  );
  return { calls: fake.calls, user: userEvent.setup() };
}

type User = ReturnType<typeof userEvent.setup>;
type Calls = ReturnType<typeof fakeFetch>["calls"];

function estimateCalls(calls: Calls) {
  return calls.filter((call) => call.url.startsWith(ESTIMATES_URL));
}

function bodies(calls: Calls): unknown[] {
  return estimateCalls(calls).map((call) => JSON.parse(String(call.init.body)));
}

const searchButton = () => screen.getByRole("button", { name: "Search flights" });

async function chooseSwiss(user: User, label: "From" | "To", airport: RegExp) {
  const name = new RegExp(`^${label}:`);
  // The first render of the file: more than the default second on a busy machine.
  await waitFor(() => expect(screen.getByRole("button", { name })).toBeEnabled(), { timeout: 4_000 });
  await user.click(screen.getByRole("button", { name }));
  await user.click(screen.getByRole("button", { name: airport }));
}

async function pick(user: User, field: RegExp, query: string, name: RegExp) {
  await user.click(screen.getByRole("button", { name: field }));
  await user.type(screen.getByRole("searchbox"), query);
  await user.click(await screen.findByRole("button", { name }));
}

async function chooseDay(user: User, field: RegExp, day: string) {
  await user.click(screen.getByRole("button", { name: field }));
  await user.click(screen.getByRole("button", { name: day }));
}

async function chooseCabin(user: User, cabin: "Economy" | "Business") {
  await user.click(screen.getByRole("button", { name: /^Passengers and class/ }));
  await user.click(screen.getByRole("radio", { name: cabin }));
  await user.click(screen.getByRole("button", { name: "Done" }));
}

/** Zurich → Paris, 10 December 2026, one way, economy. */
async function fillForm(user: User) {
  await chooseSwiss(user, "From", /Zurich Airport/);
  await pick(user, /^To:/, "Paris", /^Paris\s*City/);
  await chooseDay(user, /^Departure date/, DAY_10);
}

async function search(user: User) {
  await user.click(searchButton());
  return screen.findByRole("region", { name: "Cached observations" });
}

/** A promise the test resolves itself, for an answer still on its way. */
function deferred() {
  let resolve: (response: Response) => void = () => undefined;
  const promise = new Promise<Response>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

describe("VITE_FLIGHTS_ENABLED off", () => {
  it.each([
    ["by default (the variable is not set in tests)", {}],
    ["when switched off", { flightsEnabled: false }],
  ])("%s the form is as before: disabled search, the old note, no request", async (_name, options) => {
    const { user, calls } = renderApp(backend(), options);
    await fillForm(user);

    expect(searchButton()).toBeDisabled();
    expect(
      screen.getByText("Fare search is not available yet. No prices are shown in this version."),
    ).toBeInTheDocument();
    await user.click(searchButton());
    expect(estimateCalls(calls)).toHaveLength(0);
    expect(screen.queryByText(/CHF/)).not.toBeInTheDocument();
    expect(screen.queryByText(/cached/i)).not.toBeInTheDocument();
  });
});

describe("flight estimates (VITE_FLIGHTS_ENABLED on)", () => {
  describe("the form", () => {
    it("searches economy one way from Switzerland with exactly the five fields", async () => {
      const { user, calls } = renderApp(backend(), { flightsEnabled: true });
      expect(screen.queryByText(/Fare search is not available yet/)).not.toBeInTheDocument();
      await fillForm(user);
      // Passengers are part of the form, never of the request.
      await user.click(screen.getByRole("button", { name: /^Passengers and class/ }));
      await user.click(screen.getByRole("button", { name: "Add: Adults" }));
      await user.click(screen.getByRole("button", { name: "Done" }));

      expect(searchButton()).toBeEnabled();
      await search(user);

      const calls_ = estimateCalls(calls);
      expect(calls_).toHaveLength(1);
      expect(calls_[0]?.init.method).toBe("POST");
      expect(bodies(calls)).toEqual([
        { origin: "ZRH", destination: "PAR", selected_date: "2026-12-10", cabin: "economy", one_way: true },
      ]);
    });

    it("searches to Switzerland with the places in that order", async () => {
      const { user, calls } = renderApp(backend(), { flightsEnabled: true });
      await user.click(await screen.findByRole("radio", { name: "To Switzerland" }));
      await chooseSwiss(user, "To", /Geneva Airport/);
      await pick(user, /^From:/, "Paris", /Charles de Gaulle/);
      await chooseDay(user, /^Departure date/, DAY_10);
      await search(user);

      expect(bodies(calls)).toEqual([
        { origin: "CDG", destination: "GVA", selected_date: "2026-12-10", cabin: "economy", one_way: true },
      ]);
    });

    it("an incomplete route or no date: the button stays disabled, no request", async () => {
      const { user, calls } = renderApp(backend(), { flightsEnabled: true });
      await chooseSwiss(user, "From", /Zurich Airport/);
      await chooseDay(user, /^Departure date/, DAY_10);
      expect(searchButton()).toBeDisabled(); // no destination
      await user.click(searchButton());

      await pick(user, /^To:/, "Paris", /^Paris\s*City/);
      expect(searchButton()).toBeEnabled();
      expect(estimateCalls(calls)).toHaveLength(0);
    });

    it("no departure date: the button stays disabled, no request", async () => {
      const { user, calls } = renderApp(backend(), { flightsEnabled: true });
      await chooseSwiss(user, "From", /Zurich Airport/);
      await pick(user, /^To:/, "Paris", /^Paris\s*City/);
      expect(searchButton()).toBeDisabled();
      await user.click(searchButton());
      expect(estimateCalls(calls)).toHaveLength(0);
    });

    it.each([
      [
        "business",
        async (user: User) => chooseCabin(user, "Business"),
        "Estimates are not available for Business class yet. Choose Economy to search.",
      ],
      // Without the partner link a round trip cannot be chosen at all (the
      // option is disabled with its own line, RoundTripAvailability.test.tsx).
    ])("%s: the choice stays, one message, no request", async (_name, choose, message) => {
      const { user, calls } = renderApp(backend(), { flightsEnabled: true });
      await fillForm(user);
      await choose(user);

      expect(searchButton()).toBeDisabled();
      expect(screen.getAllByText(message)).toHaveLength(1);
      // Only one unsupported message, never two.
      expect(screen.queryAllByText(/Estimates are (not|only) available/)).toHaveLength(1);
      await user.click(searchButton());
      expect(estimateCalls(calls)).toHaveLength(0);
    });

    it("back to economy one way: the message goes and the search works", async () => {
      const { user, calls } = renderApp(backend(), { flightsEnabled: true });
      await fillForm(user);
      await chooseCabin(user, "Business");
      expect(searchButton()).toBeDisabled();
      await chooseCabin(user, "Economy");
      expect(screen.queryByText(/Estimates are (not|only) available/)).not.toBeInTheDocument();
      await search(user);
      expect(estimateCalls(calls)).toHaveLength(1);
    });
  });

  describe("the results", () => {
    it("shows the chosen day, then the other days, each with its date, CHF amount and stops", async () => {
      const { user } = renderApp(backend(), { flightsEnabled: true });
      await fillForm(user);
      const results = await search(user);

      const selected = within(results).getByRole("region", { name: "Cached observation for your date" });
      expect(within(selected).getByText("Thu, 10 Dec 2026")).toBeInTheDocument();
      expect(within(selected).getByText("≈ CHF 59.00")).toBeInTheDocument();
      expect(within(selected).getByText("In the cached observation: 1 connection")).toBeInTheDocument();

      const others = within(results).getByRole("region", { name: "Cached observations for other dates this month" });
      const items = within(others).getAllByRole("listitem");
      // Intl puts a no-break space between "CHF" and the number.
      expect(items.map((item) => (item.textContent ?? "").replace(/\u00a0/g, " "))).toEqual([
        "Tue, 8 Dec 2026≈ CHF 64.50observed 3 h ago · the price may have changedIn the cached observation: no connections",
        "Sun, 20 Dec 2026≈ CHF 9,999.99observed 3 h ago · the price may have changedIn the cached observation: connections not specified",
      ]);
      expect(
        within(others).getByText("Each amount applies only to the date shown with it, not to your chosen date."),
      ).toBeInTheDocument();
    });

    it("always shows the cached notice and the passengers note with amounts; no link or booking", async () => {
      const { user } = renderApp(backend(), { flightsEnabled: true });
      await fillForm(user);
      const results = await search(user);

      const notice = within(results).getByRole("note");
      expect(notice).toHaveTextContent(/cached observations of earlier searches and may be out of date/);
      expect(notice).toHaveTextContent(/not offers and do not guarantee available seats/);
      expect(notice).toHaveTextContent(
        /The amount is for one adult in economy class for a one-way trip\. It usually includes taxes and mandatory fees; baggage and extra charges added by the seller may not be included\. It is a cached observation, not a current offer\./,
      );
      // The basis is described, never called unknown, guaranteed or final.
      expect(notice).not.toHaveTextContent(/unknown|guaranteed|final price|total/i);
      expect(notice).not.toHaveTextContent(/Amounts are not shown/);
      expect(within(results).queryByRole("link")).not.toBeInTheDocument();
      expect(within(results).queryAllByRole("button")).toHaveLength(0);
      expect(results).not.toHaveTextContent(/book|buy|live|best|lowest|guaranteed price|from CHF/i);
    });

    it("hidden amounts (amount: null): the search succeeds, dates and stops stay, no amount or CHF", async () => {
      const { user, calls } = renderApp(
        backend((request) => {
          const month = request.selected_date.slice(0, 7);
          return answer(request, {
            amounts_shown: false,
            selected: hiddenDay(request.selected_date, 1),
            other_dates: [
              hiddenDay(`${month}-08`, 0),
              hiddenDay(`${month}-20`, null),
            ],
          });
        }),
        { flightsEnabled: true },
      );
      await fillForm(user);
      const results = await search(user);

      expect(estimateCalls(calls)).toHaveLength(1);
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      const selected = within(results).getByRole("region", { name: "Cached observation for your date" });
      expect(within(selected).getByText("Thu, 10 Dec 2026")).toBeInTheDocument();
      expect(within(selected).getByText("In the cached observation: 1 connection")).toBeInTheDocument();
      const others = within(results).getByRole("region", { name: "Cached observations for other dates this month" });
      expect(within(others).getAllByRole("listitem").map((item) => item.textContent)).toEqual([
        "Tue, 8 Dec 2026In the cached observation: no connections",
        "Sun, 20 Dec 2026In the cached observation: connections not specified",
      ]);
      expect(results).not.toHaveTextContent(/CHF|59|64[.,]5|9[,’]?999/);
      const note = within(results).getByRole("note");
      expect(note).toHaveTextContent(/^Amounts are not shown in the app yet\./);
      expect(note).not.toHaveTextContent(/These amounts|one adult/);
      expect(within(others).queryByText(/Each amount applies/)).not.toBeInTheDocument();
    });

    it("an answer without figures says no cached observations were found, never 'no flights'", async () => {
      const { user } = renderApp(
        backend((request) => answer(request, { selected: null, other_dates: [] })),
        { flightsEnabled: true },
      );
      await fillForm(user);
      const results = await search(user);

      expect(
        within(results).getByText(
          "No suitable cached price observations were found for this route and month. This says nothing about which flights operate.",
        ),
      ).toBeInTheDocument();
      expect(results).not.toHaveTextContent(/CHF/);
      expect(within(results).queryByRole("note")).not.toBeInTheDocument();
    });

    it("other days without a figure for the chosen day: says so, keeps the days apart", async () => {
      const { user } = renderApp(backend((request) => answer(request, { selected: null })), {
        flightsEnabled: true,
      });
      await fillForm(user);
      const results = await search(user);

      const selected = within(results).getByRole("region", { name: "Cached observation for your date" });
      expect(selected).toHaveTextContent("No suitable cached observation for this date. This says nothing about whether flights operate: please check current availability with the seller or the airline.");
      expect(selected).not.toHaveTextContent(/CHF/);
      expect(within(results).getByRole("region", { name: "Cached observations for other dates this month" })).toHaveTextContent(
        "CHF 64.50",
      );
      expect(within(results).getByRole("note")).toBeInTheDocument();
    });

    it("other days already past in Zurich are never shown, even if the backend sent them", async () => {
      // Today in the app is 2026-12-07 (NOW): the 3rd and 5th are past, the 8th is not.
      const { user } = renderApp(
        backend((request) =>
          answer(request, {
            other_dates: [
              shownDay("2026-12-03", "30", 0),
              shownDay("2026-12-05", "31", 0),
              shownDay("2026-12-08", "64.5", 0),
            ],
          }),
        ),
        { flightsEnabled: true },
      );
      await fillForm(user);
      const results = await search(user);

      const others = within(results).getByRole("region", { name: "Cached observations for other dates this month" });
      const items = within(others).getAllByRole("listitem");
      expect(items.map((item) => (item.textContent ?? "").replace(/\u00a0/g, " "))).toEqual([
        "Tue, 8 Dec 2026≈ CHF 64.50observed 3 h ago · the price may have changedIn the cached observation: no connections",
      ]);
      expect(results).not.toHaveTextContent(/CHF 30\.00|CHF 31\.00/);
      expect(within(results).getByRole("region", { name: "Cached observation for your date" })).toHaveTextContent("CHF 59.00");
    });

    it("with only past other days and no figure for the chosen day: the empty message", async () => {
      const { user } = renderApp(
        backend((request) =>
          answer(request, {
            selected: null,
            other_dates: [shownDay("2026-12-01", "30", 0)],
          }),
        ),
        { flightsEnabled: true },
      );
      await fillForm(user);
      const results = await search(user);
      expect(
        within(results).getByText(
          "No suitable cached price observations were found for this route and month. This says nothing about which flights operate.",
        ),
      ).toBeInTheDocument();
      expect(results).not.toHaveTextContent(/CHF/);
    });

    it("an answer about another day is not shown as the chosen day's", async () => {
      const { user } = renderApp(
        backend((request) =>
          answer({ ...request, selected_date: "2026-12-11" }, {}),
        ),
        { flightsEnabled: true },
      );
      await fillForm(user);
      await user.click(searchButton());
      expect(await screen.findByRole("alert")).toHaveTextContent("Please try again later.");
      expect(screen.queryByText(/CHF/)).not.toBeInTheDocument();
    });
  });

  describe("one search at a time", () => {
    it("shows the loading note and disables the button: a second tap sends nothing", async () => {
      const pending = deferred();
      const { user, calls } = renderApp(backend(() => pending.promise), { flightsEnabled: true });
      await fillForm(user);
      await user.click(searchButton());

      expect(await screen.findByText("Looking for cached observations…")).toBeInTheDocument();
      expect(searchButton()).toBeDisabled();
      await user.click(searchButton());
      expect(estimateCalls(calls)).toHaveLength(1);

      const request = bodies(calls)[0] as FlightEstimatesRequest;
      await act(async () => pending.resolve(answer(request)));
      expect(await screen.findByRole("region", { name: "Cached observations" })).toBeInTheDocument();
      expect(screen.queryByText("Looking for cached observations…")).not.toBeInTheDocument();
      expect(searchButton()).toBeEnabled();
    });

    it("a date change cancels the search in flight; its late answer is never shown", async () => {
      const first = deferred();
      const second = deferred();
      const queue = [first, second];
      const { user, calls } = renderApp(backend(() => (queue.shift() ?? first).promise), { flightsEnabled: true });
      await fillForm(user);
      await user.click(searchButton());
      await screen.findByText("Looking for cached observations…");

      await chooseDay(user, /^Departure date/, DAY_12);
      expect(estimateCalls(calls)[0]?.init.signal?.aborted).toBe(true);
      expect(screen.queryByText("Looking for cached observations…")).not.toBeInTheDocument();
      expect(searchButton()).toBeEnabled();

      await user.click(searchButton());
      const [old, current] = bodies(calls) as FlightEstimatesRequest[];
      expect(current?.selected_date).toBe("2026-12-12");
      // The second answer first, then the first one, late: only the second is shown.
      await act(async () => second.resolve(answer(current as FlightEstimatesRequest)));
      const results = await screen.findByRole("region", { name: "Cached observations" });
      await act(async () => first.resolve(answer(old as FlightEstimatesRequest)));
      expect(results).toHaveTextContent("Departure Sat, 12 Dec 2026");
      expect(screen.queryByText("Thu, 10 Dec 2026")).not.toBeInTheDocument();
    });

    it.each([
      ["the date", async (user: User) => chooseDay(user, /^Departure date/, DAY_12)],
      ["the route", async (user: User) => chooseSwiss(user, "From", /Geneva Airport/)],
      ["the direction", async (user: User) => user.click(screen.getByRole("radio", { name: "To Switzerland" }))],
      ["the class", async (user: User) => chooseCabin(user, "Business")],
    ])("a change of %s clears the shown estimates", async (_name, change) => {
      const { user } = renderApp(backend(), { flightsEnabled: true });
      await fillForm(user);
      await search(user);

      await change(user);
      expect(screen.queryByRole("region", { name: "Cached observations" })).not.toBeInTheDocument();
      expect(screen.queryByText(/CHF/)).not.toBeInTheDocument();
    });

    it("a change of passengers keeps them: they are not part of the request", async () => {
      const { user } = renderApp(backend(), { flightsEnabled: true });
      await fillForm(user);
      await search(user);
      await user.click(screen.getByRole("button", { name: /^Passengers and class/ }));
      await user.click(screen.getByRole("button", { name: "Add: Adults" }));
      await user.click(screen.getByRole("button", { name: "Done" }));
      expect(screen.getByRole("region", { name: "Cached observations" })).toBeInTheDocument();
    });

    it("the estimates survive Settings and the train search", async () => {
      const { user, calls } = renderApp(backend(), { flightsEnabled: true, trainsEnabled: true });
      await fillForm(user);
      await search(user);

      await user.click(screen.getByRole("button", { name: "Settings" }));
      await screen.findByRole("heading", { name: "Settings" });
      await user.click(screen.getByRole("button", { name: "Back" }));
      expect(await screen.findByRole("region", { name: "Cached observations" })).toHaveTextContent("CHF 59.00");

      await user.click(screen.getByRole("radio", { name: "Trains" }));
      await screen.findByRole("heading", { name: "Your train journey" });
      await user.click(screen.getByRole("radio", { name: "Flights" }));
      expect(await screen.findByRole("region", { name: "Cached observations" })).toHaveTextContent("CHF 59.00");
      expect(estimateCalls(calls)).toHaveLength(1);
    });

    it("leaving for Settings during a search cancels it, and nothing stays 'loading'", async () => {
      const pending = deferred();
      const { user, calls } = renderApp(backend(() => pending.promise), { flightsEnabled: true });
      await fillForm(user);
      await user.click(searchButton());
      await screen.findByText("Looking for cached observations…");

      await user.click(screen.getByRole("button", { name: "Settings" }));
      await screen.findByRole("heading", { name: "Settings" });
      expect(estimateCalls(calls)[0]?.init.signal?.aborted).toBe(true);
      await user.click(screen.getByRole("button", { name: "Back" }));
      await screen.findByRole("button", { name: "Search flights" });
      const request = bodies(calls)[0] as FlightEstimatesRequest;
      await act(async () => pending.resolve(answer(request)));
      expect(screen.queryByText("Looking for cached observations…")).not.toBeInTheDocument();
      expect(screen.queryByRole("region", { name: "Cached observations" })).not.toBeInTheDocument();
      expect(searchButton()).toBeEnabled();
    });
  });

  describe("errors", () => {
    it.each([
      [422, "validation_error", false, "The search could not be run. Please check the route and the date.", false],
      [429, "rate_limited", true, "Please wait a moment and try again.", true],
      [429, "rate_limited", false, "Please wait a moment and try again.", false],
      [502, "provider_error", false, "The estimate data could not be used this time. Please try again later.", false],
      [503, "service_unavailable", false, "Flight estimates are switched off at the moment. They cannot be used for now.", false],
      [503, "provider_unavailable", true, "Please try again in a few minutes.", true],
      // The shared request budget is used up or a provider 429 paused the requests.
      [503, "provider_busy", true, "Estimate searches are temporarily limited. Please try again a little later.", true],
      [504, "provider_timeout", true, "The estimate data took too long to arrive. Please try again.", true],
    ])("%i %s (retryable %s)", async (status, code, retryable, text, retry) => {
      const { user, calls } = renderApp(backend(() => apiError(status, code, retryable)), { flightsEnabled: true });
      await fillForm(user);
      await user.click(searchButton());

      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(new RegExp(text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "i"));
      // No code, status or URL from the server.
      expect(alert).not.toHaveTextContent(new RegExp(`${code}|${status}|/api|errors\\.`));
      expect(screen.queryByText(/CHF/)).not.toBeInTheDocument();
      const retryButton = within(alert).queryByRole("button", { name: "Try again" });
      if (!retry) {
        expect(retryButton).toBeNull();
        return;
      }
      await user.click(retryButton as HTMLElement);
      await waitFor(() => expect(estimateCalls(calls)).toHaveLength(2));
    });

    it("a network failure offers to try again; a retry that works shows the estimates", async () => {
      let fail = true;
      const { user, calls } = renderApp(
        backend((request) => {
          if (fail) throw new TypeError("Failed to fetch");
          return answer(request);
        }),
        { flightsEnabled: true },
      );
      await fillForm(user);
      await user.click(searchButton());
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(/connection/i);
      expect(alert).not.toHaveTextContent(/Failed to fetch/);

      fail = false;
      await user.click(within(alert).getByRole("button", { name: "Try again" }));
      expect(await screen.findByRole("region", { name: "Cached observations" })).toBeInTheDocument();
      expect(estimateCalls(calls)).toHaveLength(2);
    });

    it.each([
      [401, "unauthorized", "Session expired"],
      [403, "user_not_registered", "Start the bot first"],
    ])("%i goes to the existing session flow", async (status, code, screenText) => {
      const { user } = renderApp(backend(() => apiError(status, code)), { flightsEnabled: true });
      await fillForm(user);
      await user.click(searchButton());
      expect(await screen.findByText(screenText)).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Search flights" })).not.toBeInTheDocument();
      expect(screen.queryByText(/CHF/)).not.toBeInTheDocument();
    });
  });
});

/**
 * The whole chain: form → API client → the backend's own answers. The answers
 * are the backend's contract examples (src/test/contract/api-contract.json), written by
 * backend/tests/test_api_contract.py from POST /api/v1/flights/estimates → FlightsService
 * → TravelpayoutsClient over a mocked Travelpayouts (no network). Today there is
 * 15 January 2027 in Zurich, the search Zurich → Paris on 14 February 2027.
 */
describe("end to end with the backend's contract answers", () => {
  interface Example {
    name: string;
    request: unknown;
    status: number;
    headers: Record<string, string>;
    body: unknown;
  }
  const contract = JSON.parse(
    // Vitest runs from the Mini App's root (jsdom: import.meta.url is not a file URL here).
    readFileSync(join(process.cwd(), "src", "test", "contract", "api-contract.json"), "utf-8"),
  ) as { examples: Example[] };
  const example = (name: string): Example => {
    const found = contract.examples.find((item) => item.name === name);
    if (found === undefined) throw new Error(`no contract example ${name}`);
    return found;
  };
  const CONTRACT_NOW = Date.parse("2027-01-15T10:00:00Z");

  async function searchWith(name: string) {
    const recorded = example(name);
    const { user, calls } = renderApp(
      backend(() => json(recorded.status, recorded.body, recorded.headers)),
      { flightsEnabled: true, now: CONTRACT_NOW },
    );
    await chooseSwiss(user, "From", /Zurich Airport/);
    await pick(user, /^To:/, "Paris", /^Paris\s*City/);
    await user.click(screen.getByRole("button", { name: /^Departure date/ }));
    await user.click(screen.getByRole("button", { name: "Next month" }));
    await user.click(screen.getByRole("button", { name: "Sunday, 14 February 2027" }));
    await user.click(searchButton());
    // The form sends exactly the request the backend's example was made with.
    await waitFor(() => expect(bodies(calls)).toEqual([recorded.request]));
    return { user, calls };
  }

  it("estimates: the chosen day and the other days as the backend answered them", async () => {
    await searchWith("flights.estimates");
    const results = await screen.findByRole("region", { name: "Cached observations" });
    const selected = within(results).getByRole("region", { name: "Cached observation for your date" });
    expect((selected.textContent ?? "").replace(/\u00a0/g, " ")).toContain("Sun, 14 Feb 2027≈ CHF 59.00observed 12 h ago · the price may have changed");
    const others = within(results).getByRole("region", { name: "Cached observations for other dates this month" });
    expect(within(others).getAllByRole("listitem").map((item) => (item.textContent ?? "").replace(/\u00a0/g, " "))).toEqual([
      "Wed, 3 Feb 2027≈ CHF 72.50observed 2 days ago · older observation, the price may have changedIn the cached observation: no connections",
      "Sat, 20 Feb 2027≈ CHF 10,000.00observed 3 h ago · the price may have changedIn the cached observation: connections not specified",
      // Observed 5 days before: the backend sent no amount and no time.
      "Thu, 25 Feb 2027In the cached observation: 1 connection",
    ]);
    expect(results).toHaveTextContent("Dates without an amount have no cached observation recent enough to show one.");
    expect(results).not.toHaveTextContent("640");
    expect(screen.queryByRole("link")).not.toBeInTheDocument(); // no seller link
  });

  it("hidden amounts (the project's default policy): dates and stops, no amount", async () => {
    await searchWith("flights.amounts_hidden");
    const results = await screen.findByRole("region", { name: "Cached observations" });
    expect(results).not.toHaveTextContent(/CHF/);
    expect(within(results).getByRole("note")).toHaveTextContent(/^Amounts are not shown in the app yet\./);
  });

  it("no results: says no cached figures were found, never 'no flights'", async () => {
    await searchWith("flights.empty");
    const results = await screen.findByRole("region", { name: "Cached observations" });
    expect(results).toHaveTextContent(/No suitable cached/i);
    expect(results).not.toHaveTextContent(/no flights/i);
  });

  it.each([
    ["flights.provider_busy", "Estimate searches are temporarily limited. Please try again a little later.", true],
    ["flights.provider_unavailable", "Please try again in a few minutes.", true],
    ["flights.provider_timeout", "The estimate data took too long to arrive. Please try again.", true],
    ["flights.provider_error", "The estimate data could not be used this time. Please try again later.", false],
  ])("%s: a clear message, retry only when it can help", async (name, text, retry) => {
    await searchWith(name);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(text);
    expect(within(alert).queryByRole("button", { name: "Try again" }) !== null).toBe(retry);
    expect(screen.queryByText(/CHF/)).not.toBeInTheDocument();
  });
});
