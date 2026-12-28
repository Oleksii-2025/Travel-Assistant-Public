/**
 * The website in an ordinary browser. Without initData the app starts a guest
 * session (POST /api/v1/auth/guest) and offers the same searches; there are no settings,
 * names follow the header language and links open in a new tab. In Telegram nothing changes.
 */
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { createApiClient } from "./api/client";
import { App } from "./App";
import { I18nProvider } from "./i18n/i18n";
import { LANGUAGES, MESSAGES, type Language } from "./i18n/messages";
import {
  BERN,
  DIRECT,
  INIT_DATA,
  PAR,
  SWISS_DEPARTURES,
  ZURICH_HB,
  apiError,
  connections,
  fakeFetch,
  flightEstimates,
  guestMe,
  header,
  hiddenDay,
  me,
  places,
  session,
  stations,
} from "./test/fakeBackend";
import { openInBrowser } from "./telegram/webapp";

const GUEST = "/api/v1/auth/guest";
const TELEGRAM = "/api/v1/auth/telegram";
const GUEST_TOKEN = "fake-guest-session-token";
const NOW = Date.parse("2026-12-07T11:00:00Z");

type Handler = Parameters<typeof fakeFetch>[0];

const site: Handler = (url) => {
  if (url === GUEST) return session(GUEST_TOKEN, 3_600);
  if (url === "/api/v1/me") return guestMe();
  if (url === "/api/v1/places/swiss-departures") return places(...SWISS_DEPARTURES);
  if (url.startsWith("/api/v1/trains/stations")) return stations(ZURICH_HB, BERN);
  if (url.startsWith("/api/v1/trains/connections")) return connections([DIRECT]);
  return apiError(404, "not_found");
};

function open(handler: Handler = site, initData: string | null = null, language: Language = "en") {
  const { fetchImpl, calls } = fakeFetch(handler);
  const client = createApiClient({
    getInitData: () => initData,
    getLanguage: () => document.documentElement.lang,
    fetchImpl,
    now: () => NOW,
  });
  render(
    <I18nProvider initialLanguage={language}>
      <App webApp={null} hasInitData={initData !== null} client={client} now={() => NOW} flightsEnabled trainsEnabled />
    </I18nProvider>,
  );
  return { calls, user: userEvent.setup() };
}

const paths = (calls: { url: string }[]) => calls.map((call) => call.url);

afterEach(() => vi.restoreAllMocks());

describe("the website without Telegram", () => {
  it("starts a guest session that claims nothing and opens both searches", async () => {
    const { calls } = open();

    expect(await screen.findByRole("heading", { name: "Your trip" })).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Trains" })).toBeInTheDocument();
    const [start, first] = calls;
    expect(start?.url).toBe(GUEST);
    expect(start?.init.body).toBe("{}");
    expect(start?.init.credentials).toBe("omit");
    expect(first && header(first, "Authorization")).toBe(`Bearer ${GUEST_TOKEN}`);
    expect(paths(calls)).not.toContain(TELEGRAM);
  });

  it("offers no settings: nothing of a guest is saved", async () => {
    open();
    await screen.findByRole("heading", { name: "Your trip" });
    expect(screen.queryByRole("button", { name: MESSAGES.en["settings.open"] })).toBeNull();
  });

  it("keeps the session in memory only", async () => {
    open();
    await screen.findByRole("heading", { name: "Your trip" });
    expect(document.cookie).toBe("");
    expect(window.localStorage).toHaveLength(0);
    expect(window.sessionStorage).toHaveLength(0);
  });

  it("asks for names in the language of the header", async () => {
    const { calls, user } = open();
    await screen.findByRole("heading", { name: "Your trip" });
    await user.click(screen.getByRole("button", { name: "DE" }));

    const swiss = () => calls.filter((call) => call.url.endsWith("/swiss-departures"));
    await waitFor(() => expect(swiss()).toHaveLength(2));
    expect(swiss().map((call) => header(call, "Accept-Language"))).toEqual(["en", "de"]);
  });

  it("opens the SBB link in a new tab without access to this page", async () => {
    const openTab = vi.spyOn(window, "open").mockReturnValue(null);
    const { user } = open();
    await user.click(await screen.findByRole("radio", { name: "Trains" }));
    for (const [field, name] of [[/^From: Choose/, ZURICH_HB.name], [/^To: Choose/, BERN.name]] as const) {
      await user.click(screen.getByRole("button", { name: field }));
      await user.type(screen.getByRole("searchbox"), name.slice(0, 4));
      await user.click(await screen.findByRole("button", { name: new RegExp(`^${name}`) }));
    }
    await user.click(screen.getByRole("button", { name: "Search connections" }));
    await user.click(await screen.findByRole("button", { name: MESSAGES.en["trains.open_sbb"] }));

    expect(openTab).toHaveBeenCalledExactlyOnceWith(DIRECT.sbb_url, "_blank", "noopener,noreferrer");
  });

  it("an expired session is renewed once, unnoticed", async () => {
    let refused = 0;
    const { calls } = open((url, init) => {
      if (url === "/api/v1/me" && refused === 0) {
        refused += 1;
        return apiError(401, "unauthorized");
      }
      return site(url, init);
    });
    await screen.findByRole("heading", { name: "Your trip" });
    expect(paths(calls).filter((url) => url === GUEST)).toHaveLength(2);
  });

  it("a session that cannot be renewed: try again, not 'open it from the bot'", async () => {
    open((url, init) => (url === GUEST ? site(url, init) : apiError(401, "unauthorized")));
    expect(await screen.findByRole("heading", { name: MESSAGES.en["status.error.title"] })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });

  it("guest access off: asks to open the app in Telegram", async () => {
    const { calls } = open(() => apiError(403, "guest_access_disabled"));
    expect(await screen.findByRole("heading", { name: "Open in Telegram" })).toBeInTheDocument();
    expect(paths(calls)).toEqual([GUEST]);
  });

  it("searches that are off are said to be off, not offered to fail", async () => {
    open((url, init) => (url === "/api/v1/me" ? guestMe("en", false, false) : site(url, init)));
    expect(await screen.findByText(MESSAGES.en["route.search_soon"])).toBeInTheDocument();
    expect(screen.queryByRole("radio", { name: "Trains" })).toBeNull();
  });
});

/** Opens both pickers with place names; returns the note about their language in each. */
async function namesNotes(user: ReturnType<typeof userEvent.setup>) {
  const notes: (string | null | undefined)[] = [];
  for (const index of [0, 1]) {
    await waitFor(() => expect(document.querySelectorAll(".place-field")[index]).toBeEnabled());
    await user.click(document.querySelectorAll(".place-field")[index] as HTMLElement);
    const back = await waitFor(() => document.querySelector(".picker__header button") as HTMLElement);
    if (index === 1) await user.type(screen.getByRole("searchbox"), "Zu");
    await waitFor(() => expect(document.querySelector(".picker__note")).not.toBeNull());
    notes.push(document.querySelector(".picker__note")?.textContent);
    await user.click(back);
  }
  return notes;
}

const withPlaces =
  (handler: Handler): Handler =>
  (url, init) =>
    url.startsWith("/api/v1/places?") ? places(...SWISS_DEPARTURES) : handler(url, init);

describe("the note about the language of place names", () => {
  it.each(LANGUAGES)("%s: a guest is pointed to the header, a Telegram user to the settings", async (language) => {
    const guest = open(withPlaces(site));
    await screen.findByRole("heading", { name: "Your trip" });
    if (language !== "en") await guest.user.click(screen.getByRole("button", { name: language.toUpperCase() }));
    const header = MESSAGES[language]["picker.names_note_guest"];
    expect(await namesNotes(guest.user)).toEqual([header, header]);
    cleanup();

    const telegram = open(
      withPlaces((url, init) =>
        url === TELEGRAM ? session() : url === "/api/v1/me" ? me(language) : site(url, init),
      ),
      INIT_DATA,
      language,
    );
    await screen.findByRole("heading", { name: MESSAGES[language]["route.title"] });
    const settings = MESSAGES[language]["picker.names_note"];
    expect(await namesNotes(telegram.user)).toEqual([settings, settings]);
    expect(settings).not.toBe(header);
  });
});

/** Both searches through the same client, as a guest and in Telegram. */
const ESTIMATES = "/api/v1/flights/estimates";
const CONNECTIONS = "/api/v1/trains/connections";
const DAY = "2026-12-10";
type User = ReturnType<typeof userEvent.setup>;

const searches: Handler = (url, init) => {
  if (url === TELEGRAM) return session();
  if (url.startsWith("/api/v1/places?")) return places(PAR);
  if (url === ESTIMATES) {
    return flightEstimates({ selected_date: DAY, amounts_shown: false, selected: hiddenDay(DAY), other_dates: [] });
  }
  return site(url, init);
};

async function searchFlights(user: User) {
  await waitFor(() => expect(screen.getByRole("button", { name: /^From:/ })).toBeEnabled());
  await user.click(screen.getByRole("button", { name: /^From:/ }));
  await user.click(screen.getByRole("button", { name: /Zurich Airport/ }));
  await user.click(screen.getByRole("button", { name: /^To:/ }));
  await user.type(screen.getByRole("searchbox"), "Paris");
  await user.click(await screen.findByRole("button", { name: /^Paris/ }));
  await user.click(screen.getByRole("button", { name: /^Departure date/ }));
  await user.click(screen.getByRole("button", { name: /10 December 2026/ }));
  await user.click(screen.getByRole("button", { name: "Search flights" }));
}

async function searchTrains(user: User) {
  await user.click(await screen.findByRole("radio", { name: "Trains" }));
  for (const [field, name] of [[/^From: Choose/, ZURICH_HB.name], [/^To: Choose/, BERN.name]] as const) {
    await user.click(screen.getByRole("button", { name: field }));
    await user.type(screen.getByRole("searchbox"), name.slice(0, 4));
    await user.click(await screen.findByRole("button", { name: new RegExp(`^${name}`) }));
  }
  await user.click(screen.getByRole("button", { name: "Search connections" }));
}

describe.each([
  ["a guest", null, GUEST],
  ["a Telegram user", INIT_DATA, TELEGRAM],
] as const)("the searches of %s", (_who, initData, auth) => {
  const start = (handler: Handler) =>
    open((url, init) => (initData !== null && url === "/api/v1/me" ? me("en") : handler(url, init)), initData);
  const asked = (calls: { url: string }[], path: string) => paths(calls).filter((url) => url.startsWith(path));

  it.each([
    ["flights", ESTIMATES, searchFlights, MESSAGES.en["flights.results_title"]],
    ["trains", CONNECTIONS, searchTrains, MESSAGES.en["trains.results_title"]],
  ] as const)("%s: a session that expired is renewed once and the search is answered", async (_name, path, run, title) => {
    let refused = false;
    const { calls, user } = start((url, init) => {
      if (url.startsWith(path) && !refused) {
        refused = true;
        return apiError(401, "unauthorized");
      }
      return searches(url, init);
    });
    await run(user);

    expect(await screen.findByRole("heading", { name: title })).toBeInTheDocument();
    expect(asked(calls, path)).toHaveLength(2);
    expect(paths(calls).filter((url) => url.startsWith("/api/v1/auth/"))).toEqual([auth, auth]);
    expect(paths(calls).some((url) => url.includes("partner-link"))).toBe(false);
  });

  it.each([
    ["flights", ESTIMATES, searchFlights],
    ["trains", CONNECTIONS, searchTrains],
  ] as const)("%s: a session refused again ends in one clear screen, not in a loop", async (_name, path, run) => {
    const { calls, user } = start((url, init) =>
      url.startsWith(path) ? apiError(401, "unauthorized") : searches(url, init),
    );
    await run(user);

    const text = initData === null ? "status.error.title" : "status.reopen.title";
    expect(await screen.findByRole("heading", { name: MESSAGES.en[text] })).toBeInTheDocument();
    expect(asked(calls, path)).toHaveLength(2);
  });

  it.each([
    ["flights", ESTIMATES, searchFlights, MESSAGES.en["flights.results_title"]],
    ["trains", CONNECTIONS, searchTrains, MESSAGES.en["trains.results_title"]],
  ] as const)("%s: a 503 can be tried again", async (_name, path, run, title) => {
    let down = true;
    const { user } = start((url, init) =>
      url.startsWith(path) && down ? apiError(503, "service_unavailable", true) : searches(url, init),
    );
    await run(user);
    const retry = await screen.findByRole("button", { name: "Try again" });
    down = false;
    await user.click(retry);
    expect(await screen.findByRole("heading", { name: title })).toBeInTheDocument();
  });

  it("empty answers say what was not found", async () => {
    const { user } = start((url, init) => {
      if (url === ESTIMATES) return flightEstimates({ selected_date: DAY, selected: null, other_dates: [] });
      return url.startsWith(CONNECTIONS) ? connections([]) : searches(url, init);
    });
    await searchFlights(user);
    expect(await screen.findByText(MESSAGES.en["flights.empty"])).toBeInTheDocument();
    await searchTrains(user);
    expect(await screen.findByText(MESSAGES.en["trains.empty"])).toBeInTheDocument();
  });
});

it("hidden amounts: a guest sees dates called cached observations, no price", async () => {
  const { user } = open(searches);
  await searchFlights(user);
  expect(await screen.findByText(MESSAGES.en["flights.amounts_hidden"])).toBeInTheDocument();
  expect(document.body.textContent).not.toMatch(/CHF|≈/);
});

describe("a guest changes the language", () => {
  it("the choice is not sent to the server, and the profile's language is not applied", async () => {
    const { calls, user } = open((url, init) => (url === "/api/v1/me" ? guestMe("fr") : site(url, init)), null, "de");
    await screen.findByRole("heading", { name: MESSAGES.de["route.title"] }); // the browser's
    await user.click(screen.getByRole("button", { name: "IT" }));
    expect(screen.getByRole("heading", { name: MESSAGES.it["route.title"] })).toBeInTheDocument();
    expect(calls.every((call) => call.init.method !== "PATCH")).toBe(true);
  });

  const swissCalls = (calls: { url: string }[]) => paths(calls).filter((url) => url.endsWith("/swiss-departures"));

  it("the open airport choice stays open while the names are read again", async () => {
    let answer: (response: Response) => void = () => undefined;
    let asked = 0;
    const { calls, user } = open((url, init) => {
      if (!url.endsWith("/swiss-departures")) return site(url, init);
      asked += 1;
      return asked === 1 ? places(...SWISS_DEPARTURES) : new Promise<Response>((done) => (answer = done));
    });
    await waitFor(() => expect(screen.getByRole("button", { name: /^From:/ })).toBeEnabled());
    await user.click(screen.getByRole("button", { name: /^From:/ }));
    await user.click(screen.getByRole("button", { name: "DE" }));
    await waitFor(() => expect(swissCalls(calls)).toHaveLength(2));

    expect(screen.getByRole("heading", { name: MESSAGES.de["swiss.title"] })).toBeInTheDocument();
    answer(places({ ...SWISS_DEPARTURES[0]!, name: "Flughafen Zürich", display_lang: "de" }));
    expect(await screen.findByRole("button", { name: /Flughafen Zürich/ })).toBeInTheDocument();
    expect(paths(calls).filter((url) => url === GUEST)).toHaveLength(1);
  });

  it("the form, the results and the session survive a failed re-read", async () => {
    let asked = 0;
    const { calls, user } = open((url, init) => {
      if (url.endsWith("/swiss-departures") && (asked += 1) > 1) return apiError(503, "service_unavailable", true);
      return searches(url, init);
    });
    await searchFlights(user);
    await screen.findByRole("heading", { name: MESSAGES.en["flights.results_title"] });
    await user.click(screen.getByRole("button", { name: "DE" }));
    await waitFor(() => expect(swissCalls(calls)).toHaveLength(2));

    expect(await screen.findByRole("heading", { name: MESSAGES.de["flights.results_title"] })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: MESSAGES.de["route.search"] })).toBeEnabled();
    expect(paths(calls).filter((url) => url === GUEST)).toHaveLength(1);
  });
});

describe("in Telegram", () => {
  it("uses initData, keeps the settings and sends no browser language", async () => {
    const { calls } = open((url, init) => (url === TELEGRAM ? session() : url === "/api/v1/me" ? me("en") : site(url, init)), INIT_DATA);
    expect(await screen.findByRole("button", { name: MESSAGES.en["settings.open"] })).toBeInTheDocument();
    expect(paths(calls)).not.toContain(GUEST);
    expect(calls.every((call) => header(call, "Accept-Language") === null)).toBe(true);
  });

  it("refused initData never becomes a guest session", async () => {
    const { calls } = open(() => apiError(401, "unauthorized"), INIT_DATA);
    expect(await screen.findByRole("heading", { name: "Session expired" })).toBeInTheDocument();
    expect(paths(calls)).toEqual([TELEGRAM]);
  });
});

it.each([null, "", "http://app.example.test/out", "javascript:alert(1)", "/out?u=x"])(
  "openInBrowser never opens %s",
  (value) => {
    const openTab = vi.spyOn(window, "open").mockReturnValue(null);
    expect(openInBrowser(value)).toBe(false);
    expect(openTab).not.toHaveBeenCalled();
  },
);
