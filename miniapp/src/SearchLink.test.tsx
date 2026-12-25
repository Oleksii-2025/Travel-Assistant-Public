/**
 * The link to the Aviasales search: after a flight search a visitor gets a button
 * for exactly the search of the form, one way or return, Economy or Business.
 * Over a fake backend (no network, no Aviasales).
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { createApiClient } from "./api/client";
import type { PartnerLinkRequest } from "./api/types";
import { App } from "./App";
import { I18nProvider } from "./i18n/i18n";
import { LANGUAGES, MESSAGES, type Language } from "./i18n/messages";
import type { TelegramWebApp } from "./telegram/webapp";
import {
  INIT_DATA,
  PAR,
  SWISS_DEPARTURES,
  apiError,
  fakeFetch,
  flightEstimates,
  guestMe,
  hiddenDay,
  me,
  places,
  searchLink,
  session,
} from "./test/fakeBackend";

/** 7 December 2026, 11:00 in Zurich. */
const NOW = Date.parse("2026-12-07T10:00:00Z");
const LINK_URL = "/api/v1/flights/search-link";
const ORIGIN = "https://app.example.test";
const LINK = `${ORIGIN}/out?u=https%3A%2F%2Fwww.aviasales.com%2Fsearch%2FZRH1012PAR1&exp=1800043200&sig=fake-signature-0002`;

interface Setup {
  language?: Language;
  /** The backend's `search_links_available`. */
  available?: boolean;
  onLink?: () => Response;
  onEstimates?: (day: string) => Response;
  telegram?: boolean;
  webApp?: TelegramWebApp | null;
}

function open({
  language = "en",
  available = true,
  onLink = () => searchLink(LINK),
  onEstimates = (day) => flightEstimates({ selected_date: day, amounts_shown: false, selected: hiddenDay(day, 1), other_dates: [] }),
  telegram = false,
  webApp = null,
}: Setup = {}) {
  const fake = fakeFetch((url, init) => {
    if (url.startsWith("/api/v1/auth")) return session();
    if (url === "/api/v1/me") return telegram ? me(language, null, false, available) : guestMe(language, true, true, available);
    if (url === "/api/v1/places/swiss-departures") return places(...SWISS_DEPARTURES);
    if (url.startsWith("/api/v1/places")) return places(PAR);
    if (url === LINK_URL) return onLink();
    if (url === "/api/v1/flights/estimates") {
      return onEstimates((JSON.parse(String(init.body)) as { selected_date: string }).selected_date);
    }
    return apiError(404, "not_found");
  });
  const client = createApiClient({
    getInitData: () => (telegram ? INIT_DATA : null),
    getLanguage: () => language,
    fetchImpl: fake.fetchImpl,
    now: () => NOW,
    linkOrigin: ORIGIN,
  });
  const opened = vi.spyOn(window, "open").mockReturnValue(null);
  render(
    <I18nProvider initialLanguage={language}>
      <App webApp={webApp} hasInitData={telegram} client={client} now={() => NOW} flightsEnabled trainsEnabled />
    </I18nProvider>,
  );
  const links = () => fake.calls.filter((call) => call.url === LINK_URL);
  const sent = () => links().map((call) => JSON.parse(String(call.init.body)) as PartnerLinkRequest);
  const estimates = () => fake.calls.filter((call) => call.url === "/api/v1/flights/estimates");
  return { user: userEvent.setup(), opened, links, sent, estimates };
}

type User = ReturnType<typeof userEvent.setup>;
const text = (language: Language, key: keyof (typeof MESSAGES)["en"]) => MESSAGES[language][key];
const button = (name: string) => screen.getByRole("button", { name });
const fields = () => [...document.querySelectorAll<HTMLButtonElement>(".place-field")];

/** Zurich to Paris; works in every language (no texts of the form are read). */
async function route(user: User) {
  await waitFor(() => expect(fields()[0]).toBeEnabled());
  await user.click(fields()[0]!);
  await user.click(screen.getByRole("button", { name: /ZRH/ }));
  await user.click(fields()[1]!);
  await user.type(screen.getByRole("searchbox"), "Paris");
  await user.click(await screen.findByRole("button", { name: /PAR/ }));
}

async function day(user: User, field: RegExp, name: string) {
  await user.click(screen.getByRole("button", { name: field }));
  await user.click(screen.getByRole("button", { name }));
}

async function business(user: User) {
  await user.click(screen.getByRole("button", { name: /^Passengers/ }));
  await user.click(screen.getByRole("radio", { name: "Business" }));
  await user.click(button("Done"));
}

const ONE_WAY = {
  origin: "ZRH",
  destination: "PAR",
  depart_date: "2026-12-10",
  return_date: null,
  cabin: "economy",
  adults: 1,
  children: 0,
  infants: 0,
};

afterEach(() => vi.restoreAllMocks());

/** Cached observations in any of the five languages: never in the Aviasales card. */
const OBSERVATIONS = /observation|osservazion|Beobachtung|наблюден|cache|zwischengespeichert|кэш/i;

/** The website's card of the link. */
const linkCard = (language: Language = "en") =>
  screen.findByRole("region", { name: text(language, "flights.direct.title") });

/** The form says nothing about estimates or cached observations (project decision). */
function expectNoEstimateNotes(language: Language = "en") {
  for (const key of [
    "flights.search_note",
    "flights.search_note.link",
    "flights.unsupported.cabin",
    "flights.unsupported.trip_type",
    "flights.unsupported.both",
    "flights.unsupported.cabin.link",
    "flights.unsupported.trip_type.link",
    "flights.unsupported.both.link",
  ] as const) {
    expect(screen.queryByText(text(language, key))).toBeNull();
  }
  expect(document.querySelector(".route-card__note, .route-card__warning")).toBeNull();
}

describe("the Aviasales card and the cached observations are two different things", () => {
  async function oneWay(user: User) {
    await route(user);
    await user.click(screen.getByRole("radio", { name: "One way" }));
    await day(user, /^Departure date/, "Thursday, 10 December 2026");
  }

  it("the card names the search it opens; the observations name the route and hold no button", async () => {
    const { user } = open();
    await oneWay(user);
    expectNoEstimateNotes();
    await user.click(button("Search flights"));
    const card = await linkCard();
    expect(card).toHaveTextContent("Zurich Airport (ZRH) → Paris (PAR)");
    expect(card).toHaveTextContent("One way, Thu, 10 Dec 2026");
    expect(card).toHaveTextContent("Passengers: 1 · Economy");
    await within(card).findByRole("button", { name: "Continue to purchase on Aviasales" });
    const list = screen.getByRole("region", { name: text("en", "flights.results_title") });
    expect(list).toHaveTextContent("Zurich Airport (ZRH) → Paris (PAR)");
    expect(within(list).queryByRole("button")).toBeNull();
    expect(within(list).queryByText(text("en", "flights.direct.hint"))).toBeNull(); // the day was found
  });

  it("a round trip in Business for several passengers: the card and the request agree", async () => {
    const { user, sent } = open();
    await route(user);
    await user.click(screen.getByRole("radio", { name: "Round trip" }));
    await day(user, /^Departure date/, "Thursday, 10 December 2026");
    await day(user, /^Return date/, "Tuesday, 15 December 2026");
    await user.click(screen.getByRole("button", { name: /^Passengers/ }));
    await user.click(button("Add: Adults"));
    await user.click(button("Add: Children"));
    await user.click(screen.getByRole("radio", { name: "Business" }));
    await user.click(button("Done"));
    expectNoEstimateNotes();
    await user.click(button("Search flights"));
    const card = await linkCard();
    expect(card).toHaveTextContent("Round trip, Thu, 10 Dec 2026 – Tue, 15 Dec 2026");
    expect(card).toHaveTextContent("Passengers: 3 · Business");
    expect(sent()).toEqual([{ ...ONE_WAY, return_date: "2026-12-15", cabin: "business", adults: 2, children: 1 }]);
  });

  it.each([
    ["nothing at all", []],
    ["other dates only", [hiddenDay("2026-12-20", 0)]],
  ])("no observation for the date (%s): points to Aviasales, only while its button is there", async (_name, others) => {
    const onEstimates = (selected_date: string) =>
      flightEstimates({ selected_date, amounts_shown: false, selected: null, other_dates: others });
    const { user } = open({ onEstimates });
    await oneWay(user);
    await user.click(button("Search flights"));
    expect(await screen.findByText(text("en", "flights.direct.hint"))).toBeInTheDocument();
    expect(button("Continue to purchase on Aviasales")).toBeEnabled();
  });

  it("no observation and no link: no pointer to a button that is not there", async () => {
    const onEstimates = (selected_date: string) =>
      flightEstimates({ selected_date, amounts_shown: false, selected: null, other_dates: [] });
    const { user } = open({ onEstimates, onLink: () => searchLink(null) });
    await oneWay(user);
    await user.click(button("Search flights"));
    expect(await screen.findByText(text("en", "flights.empty"))).toBeInTheDocument();
    expect(await screen.findByText(text("en", "flights.partner.unavailable"))).toBeInTheDocument();
    expect(screen.queryByText(text("en", "flights.direct.hint"))).toBeNull();
  });

  it("another date in the form: the card and the observations go away at once", async () => {
    const { user } = open();
    await oneWay(user);
    await user.click(button("Search flights"));
    await linkCard();
    await day(user, /^Departure date/, "Friday, 11 December 2026");
    expect(screen.queryByRole("region", { name: text("en", "flights.direct.title") })).toBeNull();
    expect(screen.queryByRole("region", { name: text("en", "flights.results_title") })).toBeNull();
  });
});

describe("the form has no notes about estimates or cached observations", () => {
  it.each(["en", "de", "fr", "it", "ru"] as const)("%s: one way and round trip, Economy and Business", async (language) => {
    const { user } = open({ language });
    await route(user);
    for (const cabin of ["cabin.economy", "cabin.business"] as const) {
      await user.click(document.querySelector<HTMLButtonElement>(".passengers-field")!);
      await user.click(screen.getByRole("radio", { name: text(language, cabin) }));
      await user.click(button(text(language, "passengers.done")));
      for (const trip of ["trip.one_way", "trip.round_trip"] as const) {
        await user.click(screen.getByRole("radio", { name: text(language, trip) }));
        expectNoEstimateNotes(language);
      }
    }
  });
});

describe("the Aviasales search link of a website guest", () => {
  it("one way, Economy: the cached observations and, above them, the button for the same search", async () => {
    const { user, opened, sent, estimates } = open();
    await route(user);
    await user.click(screen.getByRole("radio", { name: "One way" }));
    await day(user, /^Departure date/, "Thursday, 10 December 2026");
    expect(sent()).toEqual([]);

    await user.click(button("Search flights"));
    const go = await screen.findByRole("button", { name: "Continue to purchase on Aviasales" });
    const list = await screen.findByRole("heading", { name: text("en", "flights.results_title") });
    expect(go.compareDocumentPosition(list) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(estimates()).toHaveLength(1);
    expect(sent()).toEqual([ONE_WAY]);
    expect(screen.getByText(text("en", "flights.direct.note"))).toBeInTheDocument();
    expect(screen.queryByText(text("en", "flights.direct.partner"))).toBeNull();
    expect(await linkCard()).not.toHaveTextContent(OBSERVATIONS);

    expect(opened).not.toHaveBeenCalled();
    await user.click(go);
    expect(opened).toHaveBeenCalledExactlyOnceWith(LINK, "_blank", "noopener,noreferrer");
  });

  it.each([
    ["Economy", false, "economy"],
    ["Business", true, "business"],
  ] as const)("round trip, %s: both dates and the class go to the link, no estimates", async (_name, premium, cabin) => {
    const { user, sent, estimates } = open();
    await route(user);
    const round = screen.getByRole("radio", { name: "Round trip" });
    expect(round).toBeEnabled();
    await user.click(round);
    await day(user, /^Departure date/, "Thursday, 10 December 2026");
    await day(user, /^Return date/, "Tuesday, 15 December 2026");
    if (premium) await business(user);
    expectNoEstimateNotes();

    await user.click(button("Search flights"));
    expect(await screen.findByRole("button", { name: "Continue to purchase on Aviasales" })).toBeEnabled();
    expect(sent()).toEqual([{ ...ONE_WAY, return_date: "2026-12-15", cabin }]);
    expect(estimates()).toHaveLength(0);
    expect(await linkCard()).not.toHaveTextContent(OBSERVATIONS);
  });

  it("one way, Business: no note about estimates, and the search goes on to Aviasales", async () => {
    const { user, sent, estimates } = open();
    await route(user);
    await user.click(screen.getByRole("radio", { name: "One way" }));
    await day(user, /^Departure date/, "Thursday, 10 December 2026");
    await business(user);
    expectNoEstimateNotes();

    await user.click(button("Search flights"));
    expect(await screen.findByRole("button", { name: "Continue to purchase on Aviasales" })).toBeEnabled();
    expect(sent()).toEqual([{ ...ONE_WAY, cabin: "business" }]);
    expect(estimates()).toHaveLength(0);
    expect(await linkCard()).not.toHaveTextContent(OBSERVATIONS);
  });

  it("a failed estimates search still leads on; a link elsewhere is never shown", async () => {
    const failing = open({ onEstimates: () => apiError(504, "provider_timeout", true) });
    await route(failing.user);
    await failing.user.click(screen.getByRole("radio", { name: "One way" }));
    await day(failing.user, /^Departure date/, "Thursday, 10 December 2026");
    await failing.user.click(button("Search flights"));
    expect(await screen.findByRole("button", { name: "Continue to purchase on Aviasales" })).toBeEnabled();
  });

  it("a partner link says so, in addition to the note, and opens the signed link", async () => {
    const { user, opened, sent } = open({ onLink: () => searchLink(LINK, true) });
    await route(user);
    await user.click(screen.getByRole("radio", { name: "One way" }));
    await day(user, /^Departure date/, "Thursday, 10 December 2026");
    await user.click(button("Search flights"));
    const go = await screen.findByRole("button", { name: "Continue to purchase on Aviasales" });
    expect(screen.getByText(text("en", "flights.direct.partner"))).toBeInTheDocument();
    expect(screen.getByText(text("en", "flights.direct.note"))).toBeInTheDocument();
    expect(sent()).toEqual([ONE_WAY]); // the page neither asks for a kind nor sends a marker
    await user.click(go);
    expect(opened).toHaveBeenCalledExactlyOnceWith(LINK, "_blank", "noopener,noreferrer");
  });

  it("no partner link could be made: no button, one neutral line", async () => {
    const { user } = open({ onLink: () => searchLink(null) });
    await route(user);
    await user.click(screen.getByRole("radio", { name: "One way" }));
    await day(user, /^Departure date/, "Thursday, 10 December 2026");
    await user.click(button("Search flights"));
    expect(await screen.findByText(text("en", "flights.partner.unavailable"))).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Continue to purchase on Aviasales" })).toBeNull();
  });

  it("an answer on another origin: no button, one neutral line", async () => {
    const { user, opened } = open({ onLink: () => searchLink("https://evil.example/out?u=x&exp=1&sig=y") });
    await route(user);
    await user.click(screen.getByRole("radio", { name: "One way" }));
    await day(user, /^Departure date/, "Thursday, 10 December 2026");
    await user.click(button("Search flights"));
    expect(await screen.findByText(text("en", "flights.partner.unavailable"))).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Continue to purchase on Aviasales" })).toBeNull();
    expect(opened).not.toHaveBeenCalled();
  });

  it("not offered by the backend: the round trip stays disabled with its reason, nothing is asked", async () => {
    const { links } = open({ available: false });
    expect(await screen.findByText(text("en", "trip.round_trip_unavailable"))).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Round trip" })).toBeDisabled();
    expect(links()).toHaveLength(0);
  });

  it("in Telegram the same search opens through Telegram, a return and Business too", async () => {
    const openLink = vi.fn();
    const webApp: TelegramWebApp = {
      initData: INIT_DATA,
      initDataUnsafe: {},
      ready: vi.fn(),
      expand: vi.fn(),
      openLink,
    };
    const { user, opened, sent } = open({ telegram: true, webApp });
    await route(user);
    await user.click(screen.getByRole("radio", { name: "Round trip" }));
    await day(user, /^Departure date/, "Thursday, 10 December 2026");
    await day(user, /^Return date/, "Thursday, 17 December 2026");
    await business(user);
    await user.click(button(text("en", "route.search")));

    const card = await linkCard();
    expect(card).toHaveTextContent("Zurich Airport (ZRH) → Paris (PAR)");
    expect(card).toHaveTextContent(text("en", "flights.direct.note"));
    expect(openLink).not.toHaveBeenCalled(); // only on a tap
    await user.click(await within(card).findByRole("button", { name: text("en", "flights.direct.open") }));

    expect(sent()).toEqual([{ ...ONE_WAY, return_date: "2026-12-17", cabin: "business" }]);
    expect(openLink.mock.calls).toEqual([[LINK]]);
    expect(opened).not.toHaveBeenCalled(); // never a tab of the Mini App's web view
  });

  it("in Telegram a partner link says so and opens through Telegram, without the build switch", async () => {
    const openLink = vi.fn();
    const webApp: TelegramWebApp = { initData: INIT_DATA, initDataUnsafe: {}, ready: vi.fn(), expand: vi.fn(), openLink };
    const { user, sent } = open({ telegram: true, webApp, onLink: () => searchLink(LINK, true) });
    await route(user);
    await user.click(screen.getByRole("radio", { name: "One way" }));
    await day(user, /^Departure date/, "Thursday, 10 December 2026");
    await user.click(button("Search flights"));
    const go = await screen.findByRole("button", { name: text("en", "flights.direct.open") });
    expect(await linkCard()).toHaveTextContent(text("en", "flights.direct.partner"));
    await user.click(go);
    expect(sent()).toEqual([ONE_WAY]);
    expect(openLink.mock.calls).toEqual([[LINK]]);
  });

  it("in Telegram no partner link could be made: no button, one neutral line", async () => {
    const { user } = open({ telegram: true, onLink: () => searchLink(null) });
    await route(user);
    await user.click(screen.getByRole("radio", { name: "One way" }));
    await day(user, /^Departure date/, "Thursday, 10 December 2026");
    await user.click(button("Search flights"));
    expect(await screen.findByText(text("en", "flights.partner.unavailable"))).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: text("en", "flights.direct.open") })).toBeNull();
  });

  it("in Telegram without the link: no request, the round trip is not offered", async () => {
    const { links } = open({ telegram: true, available: false });
    expect(await screen.findByText(text("en", "trip.round_trip_unavailable"))).toBeInTheDocument();
    expect(links()).toHaveLength(0);
  });

  it.each(LANGUAGES)("%s: a plain link is explained, without calling it a partner link", async (language) => {
    const { user } = open({ language });
    await route(user);
    await user.click(screen.getByRole("radio", { name: text(language, "trip.one_way") }));
    await user.click(document.querySelector<HTMLButtonElement>(".date-fields button")!);
    await user.click(document.querySelector<HTMLButtonElement>(".sheet button[aria-label*='10'][aria-label*='2026']:not(:disabled)")!);
    await user.click(button(text(language, "route.search")));
    expect(await screen.findByRole("button", { name: text(language, "flights.direct.open") })).toBeEnabled();
    const note = text(language, "flights.direct.note");
    expect(screen.getByText(note)).toBeInTheDocument();
    expect(note).not.toMatch(/partner|partenaire|партн|CHF/i);
    expect(await linkCard(language)).toHaveTextContent("Zurich Airport (ZRH) → Paris (PAR)");
    expect(await linkCard(language)).not.toHaveTextContent(OBSERVATIONS);

    // Business: only the link is asked for, and the card says nothing about observations.
    await user.click(document.querySelector<HTMLButtonElement>(".passengers-field")!);
    await user.click(screen.getByRole("radio", { name: text(language, "cabin.business") }));
    await user.click(button(text(language, "passengers.done")));
    await user.click(button(text(language, "route.search")));
    expect(await screen.findByRole("button", { name: text(language, "flights.direct.open") })).toBeEnabled();
    expect(await linkCard(language)).not.toHaveTextContent(OBSERVATIONS);
  });
});
