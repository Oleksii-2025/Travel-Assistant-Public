/**
 * A round trip is offered only when the backend says the partner link is
 * available (`partner_links_available` of GET /api/v1/me). Until /me has answered, after
 * an error or a missing field, and with `false`, the Round trip option is disabled at once
 * with one line of explanation, and no partner link is ever asked for. One way never
 * depends on it.
 */
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";

import { createApiClient } from "./api/client";
import type { FlightEstimatesRequest, Place } from "./api/types";
import { App } from "./App";
import { TripTypeToggle } from "./components/TripTypeToggle";
import type { TripType } from "./features/flights/searchForm";
import { I18nProvider } from "./i18n/i18n";
import { LANGUAGES, MESSAGES, type Language } from "./i18n/messages";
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
} from "./test/fakeBackend";

/** 7 December 2026, 11:00 in Zurich. */
const NOW = Date.parse("2026-12-07T10:00:00Z");
const ESTIMATES_URL = "/api/v1/flights/estimates";
const LINK_URL = "/api/v1/flights/partner-link";
const DAY_10 = "Thursday, 10 December 2026";
const DAY_12 = "Saturday, 12 December 2026";
const OPEN = "Open on Aviasales";
const UNAVAILABLE_EN = MESSAGES.en["trip.round_trip_unavailable"];

type MeAnswer = () => Response | Promise<Response>;

function estimates(request: FlightEstimatesRequest): Response {
  return json(
    200,
    {
      price_kind: "cached_estimate",
      currency: "CHF",
      selected_date: request.selected_date,
      unsupported_reason: null,
      amounts_shown: false,
      selected: hiddenDay(request.selected_date, 1),
      other_dates: [],
    },
    { "Cache-Control": "no-store" },
  );
}

function catalog(q: string): Place[] {
  return q.toLowerCase().startsWith("par") ? [PAR, CDG] : [];
}

function backend(onMe: MeAnswer, onLink: () => Response = () => partnerLink()) {
  return (url: string, init: RequestInit): Response | Promise<Response> => {
    if (url.startsWith("/api/v1/auth")) return session();
    if (url.startsWith("/api/v1/me")) return onMe();
    if (url === "/api/v1/places/swiss-departures") return places(...SWISS_DEPARTURES);
    if (url.startsWith(ESTIMATES_URL)) return estimates(JSON.parse(String(init.body)) as FlightEstimatesRequest);
    if (url.startsWith(LINK_URL)) return onLink();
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

function renderApp(handler: ReturnType<typeof backend>, language: Language = "en") {
  const fake = fakeFetch(handler);
  const client = createApiClient({
    getInitData: () => INIT_DATA,
    fetchImpl: fake.fetchImpl,
    linkOrigin: "https://app.example.test",
  });
  const { app, openLink } = fakeWebApp();
  render(
    <I18nProvider initialLanguage={language}>
      <App webApp={app} hasInitData client={client} now={() => NOW} flightsEnabled partnerLinksEnabled />
    </I18nProvider>,
  );
  return { calls: fake.calls, user: userEvent.setup(), openLink };
}

type User = ReturnType<typeof userEvent.setup>;
type Calls = ReturnType<typeof fakeFetch>["calls"];

const linkCalls = (calls: Calls) => calls.filter((call) => call.url.startsWith(LINK_URL));
const estimateCalls = (calls: Calls) => calls.filter((call) => call.url.startsWith(ESTIMATES_URL));
const searchButton = () => screen.getByRole("button", { name: "Search flights" });
const roundTrip = () => screen.getByRole("radio", { name: "Round trip" });
const oneWay = () => screen.getByRole("radio", { name: "One way" });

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

async function chooseReturn(user: User) {
  await user.click(roundTrip());
  await user.click(screen.getByRole("button", { name: /^Return date/ }));
  await user.click(screen.getByRole("button", { name: DAY_12 }));
}

function expectRoundTripUnavailable() {
  const option = roundTrip();
  expect(option).toBeDisabled();
  expect(option).toHaveAttribute("aria-checked", "false");
  expect(option).toHaveClass("segmented__item--unavailable");
  const note = screen.getByText(UNAVAILABLE_EN);
  expect(option).toHaveAttribute("aria-describedby", note.id);
  expect(oneWay()).toBeEnabled();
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

describe("round trip availability", () => {
  it("while /me is still loading no Round trip option can be chosen; it opens once /me says so", async () => {
    let answer: (response: Response) => void = () => undefined;
    const pending = new Promise<Response>((resolve) => {
      answer = resolve;
    });
    const { calls } = renderApp(backend(() => pending));
    await waitFor(() => expect(calls.some((call) => call.url.startsWith("/api/v1/me"))).toBe(true));
    const early = screen.queryByRole("radio", { name: "Round trip" });
    if (early !== null) expect(early).toBeDisabled();
    answer(me("en", null, true));
    await waitFor(() => expect(roundTrip()).toBeEnabled());
    expect(screen.queryByText(UNAVAILABLE_EN)).not.toBeInTheDocument();
  });

  it("false: disabled at once with the explanation, before any partner link request", async () => {
    const { user, calls } = renderApp(backend(() => me("en", null, false)));
    await waitFor(() => expect(screen.getByRole("button", { name: /^From:/ })).toBeEnabled());
    expectRoundTripUnavailable();
    await user.click(roundTrip());
    expect(oneWay()).toHaveAttribute("aria-checked", "true");
    expect(screen.queryByRole("button", { name: /^Return date/ })).not.toBeInTheDocument();
    expect(linkCalls(calls)).toHaveLength(0);
  });

  it.each([
    ["an error of /me", () => apiError(503, "service_unavailable", true)],
    ["an answer without the field", () => me("en", null, null)],
    ["a field that is not a boolean", () => json(200, { language: "en", home_airport: null, home_airport_place: null, partner_links_available: "true", flights_available: true })],
  ])("%s: never available", async (_name, onMe) => {
    const { user, calls } = renderApp(backend(onMe));
    await waitFor(() => expect(screen.getByRole("button", { name: /^From:/ })).toBeEnabled());
    expectRoundTripUnavailable();
    await fillForm(user);
    await user.click(searchButton());
    await screen.findByRole("region", { name: "Cached observations" });
    expect(linkCalls(calls)).toHaveLength(0);
  });

  it("true: the earlier behaviour — a round trip asks for the link only and offers the button", async () => {
    const { user, calls, openLink } = renderApp(backend(() => me("en", null, true)));
    await fillForm(user);
    expect(roundTrip()).toBeEnabled();
    expect(screen.queryByText(UNAVAILABLE_EN)).not.toBeInTheDocument();
    await chooseReturn(user);
    expect(searchButton()).toBeEnabled();
    await user.click(searchButton());
    const button = await screen.findByRole("button", { name: OPEN });
    expect(estimateCalls(calls)).toHaveLength(0);
    expect(linkCalls(calls)).toHaveLength(1);
    expect(JSON.parse(String(linkCalls(calls)[0]?.init.body))).toMatchObject({
      depart_date: "2026-12-10",
      return_date: "2026-12-12",
    });
    await user.click(button);
    expect(openLink).toHaveBeenCalledExactlyOnceWith(PARTNER_OUT_LINK);
  });

  it("one way searches with the partner link unavailable", async () => {
    const { user, calls } = renderApp(backend(() => me("en", null, false)));
    await fillForm(user);
    expect(searchButton()).toBeEnabled();
    await user.click(searchButton());
    await screen.findByRole("region", { name: "Cached observations" });
    expect(estimateCalls(calls)).toHaveLength(1);
    expect(linkCalls(calls)).toHaveLength(0);
    expect(screen.queryByRole("button", { name: OPEN })).not.toBeInTheDocument();
  });

  it("round trip, then one way: the one-way search works", async () => {
    const { user, calls } = renderApp(backend(() => me("en", null, true)));
    await fillForm(user);
    await chooseReturn(user);
    await user.click(oneWay());
    expect(oneWay()).toHaveAttribute("aria-checked", "true");
    expect(searchButton()).toBeEnabled();
    await user.click(searchButton());
    await screen.findByRole("region", { name: "Cached observations" });
    expect(estimateCalls(calls)).toHaveLength(1);
  });

  it("a 503 of the link during a round trip disables Round trip; one way still searches", async () => {
    const { user, calls } = renderApp(
      backend(
        () => me("en", null, true),
        () => apiError(503, "service_unavailable", false),
      ),
    );
    await fillForm(user);
    await chooseReturn(user);
    await user.click(searchButton());
    await waitFor(() => expect(linkCalls(calls)).toHaveLength(1));
    await waitFor(() => expect(roundTrip()).toBeDisabled());
    expect(screen.getByText(UNAVAILABLE_EN)).toBeInTheDocument();
    await user.click(oneWay());
    expect(searchButton()).toBeEnabled();
    await user.click(searchButton());
    await screen.findByRole("region", { name: "Cached observations" });
    expect(estimateCalls(calls)).toHaveLength(1);
    expect(linkCalls(calls)).toHaveLength(1);
  });

  it.each(LANGUAGES)("%s: the explanation is shown in the user's language", async (language) => {
    renderApp(
      backend(() => me(language, null, false)),
      language,
    );
    const text = MESSAGES[language]["trip.round_trip_unavailable"];
    expect(await screen.findByText(text)).toBeInTheDocument();
    const option = screen.getByRole("radio", { name: MESSAGES[language]["trip.round_trip"] });
    expect(option).toBeDisabled();
    expect(screen.getByRole("radio", { name: MESSAGES[language]["trip.one_way"] })).toBeEnabled();
  });

  it("the explanation names a limit of the app, never missing flights or tickets", () => {
    for (const language of LANGUAGES) {
      const text = MESSAGES[language]["trip.round_trip_unavailable"];
      expect(text.length).toBeGreaterThan(0);
      expect(text).not.toMatch(/no flights|no tickets|keine Flüge|aucun vol|nessun volo|нет рейсов|нет билетов/i);
    }
  });
});

describe("TripTypeToggle with Round trip unavailable", () => {
  function renderToggle(value: TripType, unavailable: boolean) {
    const onChange = vi.fn();
    render(
      <I18nProvider initialLanguage="en">
        <TripTypeToggle value={value} onChange={onChange} roundTripUnavailable={unavailable} unavailableNoteId="note" />
      </I18nProvider>,
    );
    return { onChange, user: userEvent.setup() };
  }

  it("the option stays in view, disabled and described, and cannot be chosen by click or keys", async () => {
    const { onChange, user } = renderToggle("one_way", true);
    expect(roundTrip()).toBeDisabled();
    expect(roundTrip()).toHaveAttribute("aria-describedby", "note");
    expect(oneWay()).toHaveAttribute("tabindex", "0");
    await user.click(roundTrip());
    oneWay().focus();
    await user.keyboard("{ArrowRight}{End}{ArrowLeft}{Home}");
    expect(onChange.mock.calls.every(([value]) => value === "one_way")).toBe(true);
    expect(oneWay()).toHaveFocus();
  });

  it("a round trip already chosen can still be left for one way", async () => {
    const { onChange, user } = renderToggle("round_trip", true);
    expect(oneWay()).toHaveAttribute("tabindex", "0");
    await user.click(oneWay());
    expect(onChange).toHaveBeenCalledExactlyOnceWith("one_way");
  });

  it("available: unchanged, both options can be chosen and nothing is described", async () => {
    const { onChange, user } = renderToggle("one_way", false);
    expect(roundTrip()).toBeEnabled();
    expect(roundTrip()).not.toHaveAttribute("aria-describedby");
    expect(roundTrip()).not.toHaveClass("segmented__item--unavailable");
    await user.click(roundTrip());
    expect(onChange).toHaveBeenCalledExactlyOnceWith("round_trip");
  });
});
