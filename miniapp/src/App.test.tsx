import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { createApiClient } from "./api/client";
import type { Place } from "./api/types";
import { App } from "./App";
import { I18nProvider } from "./i18n/i18n";
import type { Language } from "./i18n/messages";
import type { TelegramWebApp } from "./telegram/webapp";
import {
  CDG,
  GVA,
  INIT_DATA,
  PAR,
  SWISS_DEPARTURES,
  TOKEN,
  ZRH,
  apiError,
  fakeFetch,
  header,
  me,
  places,
  session,
} from "./test/fakeBackend";

type Handler = Parameters<typeof fakeFetch>[0];

const SWISS_URL = "/api/v1/places/swiss-departures";

interface BackendOptions {
  /** The answer of GET /api/v1/places/swiss-departures (default: ZRH, GVA, BSL). */
  swiss?: () => Response;
  /** The saved home airport (`home_airport_place` of GET /api/v1/me). */
  home?: Place | null;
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

/** Auth always succeeds; places are answered by `search` (by query text). */
function backend(
  search: (q: string, kind: string | null) => Place[] | Response,
  options: BackendOptions = {},
): Handler {
  return (url) => {
    if (url.startsWith("/api/v1/auth")) return session();
    if (url.startsWith("/api/v1/me")) return me("en", options.home ?? null);
    if (url === SWISS_URL) return options.swiss ? options.swiss() : places(...SWISS_DEPARTURES);
    const params = new URL(url, "https://app.example.test").searchParams;
    const result = search(params.get("q") ?? "", params.get("kind"));
    return result instanceof Response ? result : places(...result);
  };
}

/** A fixed clock: 7 December 2026, 11:00 in Zurich. */
const NOW = Date.parse("2026-12-07T10:00:00Z");

function renderApp(
  handler: Handler,
  options: { inTelegram?: boolean; language?: Language; now?: number } = {},
) {
  const inTelegram = options.inTelegram ?? true;
  const now = options.now ?? NOW;
  const fake = fakeFetch(handler);
  const webApp = inTelegram ? fakeWebApp() : null;
  const client = createApiClient({
    getInitData: () => (inTelegram ? INIT_DATA : null),
    fetchImpl: fake.fetchImpl,
  });
  render(
    <I18nProvider initialLanguage={options.language ?? "en"}>
      <App webApp={webApp} hasInitData={inTelegram} client={client} now={() => now} />
    </I18nProvider>,
  );
  return { calls: fake.calls, webApp, user: userEvent.setup() };
}

const catalog = (q: string): Place[] => {
  const text = q.toLowerCase();
  if (text.startsWith("gen") || text === "gva") return [GVA];
  if (text.startsWith("zur") || text === "zrh") return [ZRH];
  if (text.startsWith("par")) return [PAR, CDG];
  return [];
};

type User = ReturnType<typeof userEvent.setup>;

/** The other side of the route: typed into the place picker. */
async function pick(user: User, field: RegExp, query: string, name: RegExp) {
  await user.click(await screen.findByRole("button", { name: field }));
  await user.type(screen.getByRole("searchbox"), query);
  await user.click(await screen.findByRole("button", { name }));
}

/** The Swiss field, once the backend's list has loaded (it is disabled before). */
async function swissField(label: "From" | "To") {
  const name = new RegExp(`^${label}:`);
  await waitFor(() => expect(screen.getByRole("button", { name })).toBeEnabled());
  return screen.getByRole("button", { name });
}

/** The Swiss side: one of the backend's airports, chosen from its list. */
async function chooseSwiss(user: User, label: "From" | "To", airport: RegExp) {
  await user.click(await swissField(label));
  await user.click(screen.getByRole("button", { name: airport }));
}

describe("App", () => {
  it.each([
    {
      screenName: "outside Telegram",
      start: () => renderApp(backend(catalog), { inTelegram: false }),
      en: "Open in Telegram",
      ru: "Откройте в Telegram",
    },
    {
      screenName: "403 user_not_registered",
      start: () => renderApp(() => apiError(403, "user_not_registered")),
      en: "Start the bot first",
      ru: "Сначала запустите бота",
    },
    {
      screenName: "503 service_unavailable",
      start: () => renderApp(() => apiError(503, "service_unavailable", true)),
      en: "Service temporarily unavailable",
      ru: "Сервис временно недоступен",
    },
  ])("the header switcher translates the $screenName screen without requests", async ({ start, en, ru }) => {
    const { calls, user } = start();

    expect(await screen.findByRole("heading", { name: en })).toBeInTheDocument();
    const before = calls.length;
    await user.click(screen.getByRole("button", { name: "RU" }));

    expect(screen.getByRole("heading", { name: ru })).toBeInTheDocument();
    expect(document.documentElement.lang).toBe("ru");
    expect(screen.getByRole("button", { name: "RU" })).toHaveAttribute("aria-pressed", "true");
    expect(calls).toHaveLength(before);
    expect(calls.filter((c) => c.url.startsWith("/api/v1/me"))).toHaveLength(0);
  });

  it("outside Telegram asks to open the app in Telegram and calls nothing", async () => {
    const { calls } = renderApp(backend(catalog), { inTelegram: false });

    expect(await screen.findByRole("heading", { name: "Open in Telegram" })).toBeInTheDocument();
    expect(calls).toHaveLength(0);
  });

  it("an unregistered user is asked to start the bot", async () => {
    renderApp(() => apiError(403, "user_not_registered"));

    expect(await screen.findByRole("heading", { name: "Start the bot first" })).toBeInTheDocument();
  });

  it("expired initData asks to reopen the app, without a retry button", async () => {
    renderApp(() => apiError(401, "unauthorized"));

    expect(await screen.findByRole("heading", { name: "Session expired" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Try again" })).not.toBeInTheDocument();
  });

  it("a temporary outage can be retried", async () => {
    let auths = 0;
    const { user } = renderApp((url) => {
      if (url.startsWith("/api/v1/auth")) {
        auths += 1;
        return auths === 1 ? apiError(503, "service_unavailable", true) : session();
      }
      return places();
    });

    expect(
      await screen.findByRole("heading", { name: "Service temporarily unavailable" }),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("heading", { name: "Your trip" })).toBeInTheDocument();
  });

  it("too many requests at startup (429) says so and can be retried", async () => {
    let auths = 0;
    const { user } = renderApp((url) => {
      if (url.startsWith("/api/v1/auth")) {
        auths += 1;
        return auths === 1 ? apiError(429, "rate_limited", true) : session();
      }
      return me("en");
    });

    expect(await screen.findByRole("heading", { name: "Too many requests" })).toBeInTheDocument();
    expect(screen.getByText("Please wait a moment and try again.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("heading", { name: "Your trip" })).toBeInTheDocument();
  });

  it("a 429 in the picker explains the wait and can be retried", async () => {
    let searches = 0;
    const { user } = renderApp(
      backend((q) => {
        searches += 1;
        return searches === 1 ? apiError(429, "rate_limited", true) : catalog(q);
      }),
    );

    await user.click(await screen.findByRole("button", { name: /^To:/ }));
    await user.type(screen.getByRole("searchbox"), "Genf");
    expect(await screen.findByText("Please wait a moment and try again.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("button", { name: /Geneva Airport/ })).toBeInTheDocument();
  });

  it("a network failure shows the connection screen", async () => {
    renderApp(() => {
      throw new TypeError("Failed to fetch");
    });

    expect(await screen.findByRole("heading", { name: "No connection" })).toBeInTheDocument();
  });

  it("chooses the Swiss airport from the backend's list and the destination through the places API", async () => {
    const { calls, user } = renderApp(backend(catalog));

    await chooseSwiss(user, "From", /Geneva Airport/);
    await pick(user, /^To:/, "Paris", /Paris Charles de Gaulle Airport/);

    expect(
      screen.getByRole("button", { name: "From: Geneva Airport (GVA), Airport" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "To: Paris Charles de Gaulle Airport (CDG), Airport" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    const placeCalls = calls.filter((c) => c.url.startsWith("/api/v1/places"));
    expect(placeCalls.map((c) => c.url)).toContain(SWISS_URL);
    for (const call of placeCalls) {
      expect(header(call, "Authorization")).toBe(`Bearer ${TOKEN}`);
      expect(call.url).not.toContain(TOKEN);
    }
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });

  it("swapping reverses the direction and keeps both places", async () => {
    const { user } = renderApp(backend(catalog));

    await chooseSwiss(user, "From", /Geneva Airport/);
    await pick(user, /^To:/, "Paris", /^Paris\s*City/);
    await user.click(screen.getByRole("button", { name: "Swap departure and destination" }));

    expect(screen.getByRole("radio", { name: "To Switzerland" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByRole("button", { name: "From: Paris (PAR), City" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "To: Geneva Airport (GVA), Airport" })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Swap departure and destination" }));
    expect(screen.getByRole("radio", { name: "From Switzerland" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByRole("button", { name: "From: Geneva Airport (GVA), Airport" })).toBeInTheDocument();
  });

  it("warns when departure and destination are the same place (ZRH → ZRH)", async () => {
    const { user } = renderApp(backend(catalog));

    await chooseSwiss(user, "From", /Zurich Airport/);
    await pick(user, /^To:/, "ZRH", /Zurich Airport/);

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Departure and destination must be different.",
    );
  });

  it("GVA → ZRH can be entered without a warning", async () => {
    const { user } = renderApp(backend(catalog));

    await chooseSwiss(user, "From", /Geneva Airport/);
    await pick(user, /^To:/, "Zurich", /Zurich Airport/);

    expect(screen.getByRole("button", { name: "From: Geneva Airport (GVA), Airport" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "To: Zurich Airport (ZRH), Airport" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows no prices and keeps fare search disabled", async () => {
    renderApp(backend(catalog));

    const search = await screen.findByRole("button", { name: "Search flights" });
    expect(search).toBeDisabled();
    expect(screen.getByText(/No prices are shown/)).toBeInTheDocument();
  });

  it("sends the kind filter and shows cities with their airports", async () => {
    const kinds: (string | null)[] = [];
    const { user } = renderApp(
      backend((q, kind) => {
        kinds.push(kind);
        return kind === "city" ? [PAR] : catalog(q);
      }),
    );

    await user.click(await screen.findByRole("button", { name: /^To:/ }));
    await user.click(screen.getByRole("radio", { name: "Cities" }));
    await user.type(screen.getByRole("searchbox"), "Paris");

    const row = await screen.findByRole("button", { name: /^Paris\s*City/ });
    expect(within(row).getByText("PAR")).toBeInTheDocument();
    expect(row).toHaveTextContent("Airports: CDG, ORY");
    expect(kinds).toContain("city");
  });

  it("an empty result says nothing was found and invents nothing", async () => {
    const { user } = renderApp(backend(() => []));

    await user.click(await screen.findByRole("button", { name: /^To:/ }));
    await user.type(screen.getByRole("searchbox"), "Atlantis");

    expect(await screen.findByText(/Nothing found/)).toBeInTheDocument();
    expect(screen.queryByRole("listitem")).not.toBeInTheDocument();
  });

  it("a catalog outage in the picker can be retried", async () => {
    let attempts = 0;
    const { user } = renderApp(
      backend(() => {
        attempts += 1;
        return attempts === 1 ? apiError(503, "service_unavailable", true) : [GVA];
      }),
    );

    await user.click(await screen.findByRole("button", { name: /^To:/ }));
    await user.type(screen.getByRole("searchbox"), "GVA");
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Please try again in a few minutes.");
    await user.click(within(alert).getByRole("button", { name: "Try again" }));

    expect(await screen.findByRole("button", { name: /Geneva Airport/ })).toBeInTheDocument();
  });

  it("a session lost during search shows the reopen screen", async () => {
    renderApp(
      backend(() => apiError(401, "unauthorized")), // auth succeeds, places always 401
    );
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: /^To:/ }));
    await user.type(screen.getByRole("searchbox"), "GVA");

    expect(await screen.findByRole("heading", { name: "Session expired" })).toBeInTheDocument();
  });

  it("switches the interface language", async () => {
    const { user } = renderApp(backend(catalog));

    await screen.findByRole("heading", { name: "Your trip" });
    await user.click(screen.getByRole("button", { name: "FR" }));
    expect(screen.getByRole("heading", { name: "Votre voyage" })).toBeInTheDocument();
    expect(document.documentElement.lang).toBe("fr");

    await user.click(screen.getByRole("button", { name: "RU" }));
    expect(screen.getByRole("heading", { name: "Ваша поездка" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "RU" })).toHaveAttribute("aria-pressed", "true");
  });

  it("uses Telegram's back button to close the picker", async () => {
    const { user, webApp } = renderApp(backend(catalog));

    await user.click(await screen.findByRole("button", { name: /^To:/ }));
    expect(webApp?.BackButton?.show).toHaveBeenCalled();

    const onClick = vi.mocked(webApp!.BackButton!.onClick);
    const close = onClick.mock.calls[0]?.[0];
    expect(close).toBeTypeOf("function");
    act(() => close?.());

    await waitFor(() =>
      expect(screen.getByRole("heading", { name: "Your trip" })).toBeInTheDocument(),
    );
    expect(webApp?.BackButton?.hide).toHaveBeenCalled();
  });
});

describe("Route as in the bot", () => {
  it("starts from Switzerland: the Swiss airport first, then any other place", async () => {
    renderApp(backend(catalog));

    const directions = await screen.findByRole("radiogroup", { name: "Direction" });
    expect(within(directions).getByRole("radio", { name: "From Switzerland" })).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(await swissField("From")).toHaveAccessibleName("From: Choose a Swiss airport");
    expect(screen.getByRole("button", { name: "To: Choose a city or airport" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Search flights" })).toBeDisabled();
  });

  it("offers exactly the backend's Swiss airports, in its order, without a search box", async () => {
    const { user } = renderApp(backend(catalog));

    await user.click(await swissField("From"));

    expect(screen.getByRole("heading", { name: "Swiss airport" })).toBeInTheDocument();
    expect(screen.queryByRole("searchbox")).not.toBeInTheDocument();
    const rows = within(screen.getByRole("list")).getAllByRole("button");
    expect(rows.map((row) => within(row).getByText(/^[A-Z]{3}$/).textContent)).toEqual(["ZRH", "GVA", "BSL"]);
    // BSL is offered although its catalog country is FR.
    expect(rows[2]).toHaveTextContent("Airport · FR");
  });

  it("the list is the backend's: another answer gives other choices", async () => {
    const { user } = renderApp(backend(catalog, { swiss: () => places(GVA) }));

    await user.click(await swissField("From"));

    const rows = within(screen.getByRole("list")).getAllByRole("button");
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveTextContent("Geneva Airport");
  });

  it("the other place never fills the Swiss side", async () => {
    const { user } = renderApp(backend(catalog));

    await pick(user, /^To:/, "Paris", /^Paris\s*City/);

    expect(screen.getByRole("button", { name: "To: Paris (PAR), City" })).toBeInTheDocument();
    expect(await swissField("From")).toHaveAccessibleName("From: Choose a Swiss airport");
  });

  it("choosing 'To Switzerland' puts the Swiss airport at the destination", async () => {
    const { user } = renderApp(backend(catalog));

    await chooseSwiss(user, "From", /EuroAirport Basel/);
    await user.click(screen.getByRole("radio", { name: "To Switzerland" }));

    expect(
      screen.getByRole("button", { name: "To: EuroAirport Basel-Mulhouse-Freiburg (BSL), Airport" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "From: Choose a city or airport" })).toBeInTheDocument();

    await pick(user, /^From:/, "Paris", /Paris Charles de Gaulle Airport/);
    expect(
      screen.getByRole("button", { name: "From: Paris Charles de Gaulle Airport (CDG), Airport" }),
    ).toBeInTheDocument();
  });

  it("the Swiss choice marks the current airport and Telegram's back button closes it", async () => {
    const { user, webApp } = renderApp(backend(catalog));

    await chooseSwiss(user, "From", /Geneva Airport/);
    await user.click(await swissField("From"));
    expect(screen.getByRole("button", { name: /Geneva Airport/ })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: /Zurich Airport/ })).toHaveAttribute("aria-pressed", "false");

    const onClick = vi.mocked(webApp!.BackButton!.onClick);
    const close = onClick.mock.calls.at(-1)?.[0];
    act(() => close?.());

    expect(await screen.findByRole("heading", { name: "Your trip" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "From: Geneva Airport (GVA), Airport" })).toBeInTheDocument();
  });

  describe("home airport", () => {
    it("fills the empty Swiss side when it is one of the Swiss airports", async () => {
      renderApp(backend(catalog, { home: GVA }));

      expect(
        await screen.findByRole("button", { name: "From: Geneva Airport (GVA), Airport" }),
      ).toBeInTheDocument();
    });

    it("is ignored when it is not a Swiss departure airport", async () => {
      renderApp(backend(catalog, { home: CDG }));

      expect(await swissField("From")).toHaveAccessibleName("From: Choose a Swiss airport");
      expect(screen.queryByText(/Charles de Gaulle/)).not.toBeInTheDocument();
    });

    it("is ignored when it is missing from the backend's Swiss list", async () => {
      renderApp(backend(catalog, { home: GVA, swiss: () => places(ZRH) }));

      expect(await swissField("From")).toHaveAccessibleName("From: Choose a Swiss airport");
    });

    it("never replaces an airport the user chose, also after the Settings screen", async () => {
      const { user } = renderApp(backend(catalog, { home: GVA }));

      await screen.findByRole("button", { name: "From: Geneva Airport (GVA), Airport" });
      await chooseSwiss(user, "From", /Zurich Airport/);
      await user.click(screen.getByRole("button", { name: "Settings" }));
      await screen.findByRole("heading", { name: "Settings" });
      await user.click(screen.getByRole("button", { name: "Back" }));

      expect(screen.getByRole("button", { name: "From: Zurich Airport (ZRH), Airport" })).toBeInTheDocument();
    });

    it("keeps the Swiss side across the other place picker and a direction change", async () => {
      const { user } = renderApp(backend(catalog, { home: GVA }));

      await screen.findByRole("button", { name: "From: Geneva Airport (GVA), Airport" });
      await pick(user, /^To:/, "Paris", /^Paris\s*City/);
      await user.click(screen.getByRole("radio", { name: "To Switzerland" }));

      expect(screen.getByRole("button", { name: "To: Geneva Airport (GVA), Airport" })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "From: Paris (PAR), City" })).toBeInTheDocument();
    });
  });

  describe("trip type and dates", () => {
    /** The open calendar sheet. */
    function calendar(name: string) {
      return screen.getByRole("dialog", { name });
    }

    async function openCalendar(user: User, field: RegExp, name: string) {
      await user.click(await screen.findByRole("button", { name: field }));
      return calendar(name);
    }

    function day(sheet: HTMLElement, label: string) {
      return within(sheet).getByRole("button", { name: label });
    }

    async function nextMonths(user: User, sheet: HTMLElement, count: number) {
      for (let i = 0; i < count; i += 1) {
        await user.click(within(sheet).getByRole("button", { name: "Next month" }));
      }
    }

    it("starts one-way: no return date field", async () => {
      renderApp(backend(catalog));

      const trip = await screen.findByRole("radiogroup", { name: "Trip type" });
      expect(within(trip).getByRole("radio", { name: "One way" })).toHaveAttribute("aria-checked", "true");
      expect(screen.getByRole("button", { name: "Departure date: Choose a date" })).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /^Return date/ })).not.toBeInTheDocument();
    });

    it("the calendar opens in a bottom sheet; the week starts on Monday; today is the first day", async () => {
      const { user } = renderApp(backend(catalog));

      const sheet = await openCalendar(user, /^Departure date/, "Departure date");

      expect(within(sheet).getByRole("heading", { name: "December 2026" })).toBeInTheDocument();
      const headers = within(sheet).getAllByRole("columnheader").map((cell) => cell.textContent);
      expect(headers).toEqual(["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]);
      expect(day(sheet, "Sunday, 6 December 2026")).toBeDisabled(); // yesterday
      expect(day(sheet, "Monday, 7 December 2026")).toBeEnabled(); // today
      expect(day(sheet, "Monday, 7 December 2026")).toHaveAttribute("aria-current", "date");
      expect(within(sheet).getByRole("button", { name: "Previous month" })).toBeDisabled();
      expect(screen.queryByText(/CHF|€|\$/)).not.toBeInTheDocument();
    });

    it("today + 365 days can be chosen, today + 366 cannot, and no later month is shown", async () => {
      const { user } = renderApp(backend(catalog));

      const sheet = await openCalendar(user, /^Departure date/, "Departure date");
      await nextMonths(user, sheet, 12);

      expect(within(sheet).getByRole("heading", { name: "December 2027" })).toBeInTheDocument();
      expect(day(sheet, "Tuesday, 7 December 2027")).toBeEnabled();
      expect(day(sheet, "Wednesday, 8 December 2027")).toBeDisabled();
      expect(within(sheet).getByRole("button", { name: "Next month" })).toBeDisabled();

      await user.click(day(sheet, "Tuesday, 7 December 2027"));
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Departure date: Tuesday, 7 December 2027" })).toHaveTextContent(
        "Tue, 7 Dec 2027",
      );
    });

    it("'today' is the date in Zurich: at 00:30 there it is already the next day", async () => {
      const { user } = renderApp(backend(catalog), { now: Date.parse("2026-12-07T23:30:00Z") });

      const sheet = await openCalendar(user, /^Departure date/, "Departure date");

      expect(day(sheet, "Monday, 7 December 2026")).toBeDisabled();
      expect(day(sheet, "Tuesday, 8 December 2026")).toHaveAttribute("aria-current", "date");
    });

    it("a round trip: the return may be the departure day, never earlier", async () => {
      const { user } = renderApp(backend(catalog));

      await user.click(await screen.findByRole("radio", { name: "Round trip" }));
      await user.click(day(await openCalendar(user, /^Departure date/, "Departure date"), "Thursday, 10 December 2026"));

      const sheet = await openCalendar(user, /^Return date/, "Return date");
      expect(day(sheet, "Wednesday, 9 December 2026")).toBeDisabled();
      expect(day(sheet, "Thursday, 10 December 2026")).toBeEnabled();
      expect(day(sheet, "Thursday, 10 December 2026").className).toContain("calendar__day--departure");
      await user.click(day(sheet, "Thursday, 10 December 2026"));

      expect(screen.getByRole("button", { name: "Return date: Thursday, 10 December 2026" })).toBeInTheDocument();
    });

    it("moving the departure after the return clears the return; an earlier one keeps it", async () => {
      const { user } = renderApp(backend(catalog));

      await user.click(await screen.findByRole("radio", { name: "Round trip" }));
      await user.click(day(await openCalendar(user, /^Departure date/, "Departure date"), "Thursday, 10 December 2026"));
      await user.click(day(await openCalendar(user, /^Return date/, "Return date"), "Tuesday, 15 December 2026"));

      await user.click(day(await openCalendar(user, /^Departure date/, "Departure date"), "Saturday, 12 December 2026"));
      expect(screen.getByRole("button", { name: "Return date: Tuesday, 15 December 2026" })).toBeInTheDocument();

      await user.click(day(await openCalendar(user, /^Departure date/, "Departure date"), "Wednesday, 16 December 2026"));
      expect(screen.getByRole("button", { name: "Return date: Choose a date" })).toBeInTheDocument();
    });

    it("one-way keeps the return date hidden; back to a round trip it comes back", async () => {
      const { user } = renderApp(backend(catalog));

      await user.click(await screen.findByRole("radio", { name: "Round trip" }));
      await user.click(day(await openCalendar(user, /^Return date/, "Return date"), "Friday, 18 December 2026"));
      await user.click(screen.getByRole("radio", { name: "One way" }));
      expect(screen.queryByRole("button", { name: /^Return date/ })).not.toBeInTheDocument();

      await user.click(screen.getByRole("radio", { name: "Round trip" }));
      expect(screen.getByRole("button", { name: "Return date: Friday, 18 December 2026" })).toBeInTheDocument();
    });

    it("the calendar keeps the route and closes with its button, Escape or the backdrop", async () => {
      const { user } = renderApp(backend(catalog));

      await chooseSwiss(user, "From", /Geneva Airport/);
      const sheet = await openCalendar(user, /^Departure date/, "Departure date");
      expect(screen.getByRole("button", { name: "From: Geneva Airport (GVA), Airport" })).toBeInTheDocument();

      await user.click(within(sheet).getByRole("button", { name: "Close" }));
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

      await openCalendar(user, /^Departure date/, "Departure date");
      await user.keyboard("{Escape}");
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

      await openCalendar(user, /^Departure date/, "Departure date");
      await user.click(document.querySelector(".sheet-backdrop")!);
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Departure date: Choose a date" })).toBeInTheDocument();
    });

    it("Telegram's back button closes the calendar, not the app", async () => {
      const { user, webApp } = renderApp(backend(catalog));

      await openCalendar(user, /^Departure date/, "Departure date");
      expect(webApp?.BackButton?.show).toHaveBeenCalled();
      const close = vi.mocked(webApp!.BackButton!.onClick).mock.calls.at(-1)?.[0];
      act(() => close?.());

      await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
      expect(screen.getByRole("heading", { name: "Your trip" })).toBeInTheDocument();
      expect(webApp?.BackButton?.hide).toHaveBeenCalled();
    });

    it.each([
      ["DE", "Dezember 2026", "Mo", "Abflugdatum", "Do., 10. Dez. 2026"],
      ["FR", "Décembre 2026", "lun.", "Date de départ", "jeu. 10 déc. 2026"],
      ["IT", "Dicembre 2026", "lun", "Data di partenza", "gio 10 dic 2026"],
      ["RU", "Декабрь 2026 г.", "пн", "Дата вылета", "чт, 10 дек. 2026 г."],
    ])("%s: month, weekdays and the chosen date are localized", async (code, month, monday, title, chosen) => {
      const { user } = renderApp(backend(catalog));

      await screen.findByRole("radiogroup", { name: "Trip type" });
      await user.click(screen.getByRole("button", { name: code }));
      const sheet = await openCalendar(user, new RegExp(`^${title}`), title);

      expect(within(sheet).getByRole("heading", { name: month })).toBeInTheDocument();
      expect(within(sheet).getAllByRole("columnheader")[0]).toHaveTextContent(monday);
      const tenth = within(sheet).getAllByRole("button").find((button) => button.textContent === "10");
      await user.click(tenth!);
      expect(screen.getByRole("button", { name: new RegExp(`^${title}:`) })).toHaveTextContent(chosen);
    });
  });

  describe("passengers and class", () => {
    const FIELD_DEFAULT = "Passengers and class: Passengers: 1 · Economy";

    it("starts with one adult in economy", async () => {
      renderApp(backend(catalog));

      expect(await screen.findByRole("button", { name: FIELD_DEFAULT })).toBeInTheDocument();
    });

    it("changing passengers and class keeps the route, direction, trip type and dates", async () => {
      const { user } = renderApp(backend(catalog));

      await chooseSwiss(user, "From", /Geneva Airport/);
      await pick(user, /^To:/, "Paris", /^Paris\s*City/);
      await user.click(screen.getByRole("radio", { name: "To Switzerland" }));
      await user.click(screen.getByRole("radio", { name: "Round trip" }));
      await user.click(screen.getByRole("button", { name: /^Departure date/ }));
      await user.click(screen.getByRole("button", { name: "Thursday, 10 December 2026" }));
      await user.click(screen.getByRole("button", { name: /^Return date/ }));
      await user.click(screen.getByRole("button", { name: "Tuesday, 15 December 2026" }));

      await user.click(screen.getByRole("button", { name: FIELD_DEFAULT }));
      const sheet = screen.getByRole("dialog", { name: "Passengers and class" });
      await user.click(within(sheet).getByRole("button", { name: "Add: Adults" }));
      await user.click(within(sheet).getByRole("button", { name: "Add: Children" }));
      await user.click(within(sheet).getByRole("button", { name: "Add: Infants" }));
      await user.click(within(sheet).getByRole("radio", { name: "Business" }));
      await user.click(within(sheet).getByRole("button", { name: "Done" }));

      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Passengers and class: Passengers: 4 · Business" }),
      ).toBeInTheDocument();
      expect(screen.getByRole("radio", { name: "To Switzerland" })).toHaveAttribute("aria-checked", "true");
      expect(screen.getByRole("button", { name: "From: Paris (PAR), City" })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "To: Geneva Airport (GVA), Airport" })).toBeInTheDocument();
      expect(screen.getByRole("radio", { name: "Round trip" })).toHaveAttribute("aria-checked", "true");
      expect(screen.getByRole("button", { name: "Departure date: Thursday, 10 December 2026" })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Return date: Tuesday, 15 December 2026" })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Search flights" })).toBeDisabled();
      expect(screen.queryByText(/CHF|€|\$/)).not.toBeInTheDocument();
    });

    it("the limits hold in the app: 9 in all, infants not above adults", async () => {
      const { user } = renderApp(backend(catalog));

      await user.click(await screen.findByRole("button", { name: FIELD_DEFAULT }));
      const sheet = screen.getByRole("dialog", { name: "Passengers and class" });
      await user.click(within(sheet).getByRole("button", { name: "Add: Infants" }));
      expect(within(sheet).getByRole("button", { name: "Add: Infants" })).toBeDisabled();
      expect(within(sheet).getByRole("button", { name: "Remove: Adults" })).toBeDisabled();

      for (let i = 0; i < 7; i += 1) {
        await user.click(within(sheet).getByRole("button", { name: "Add: Children" }));
      }
      expect(within(sheet).getByRole("button", { name: "Add: Children" })).toBeDisabled();
      expect(within(sheet).getByRole("button", { name: "Add: Adults" })).toBeDisabled();
      expect(within(sheet).getByText("At most 9 passengers in total.")).toBeInTheDocument();
      await user.keyboard("{Escape}");
      expect(screen.getByRole("button", { name: "Passengers and class: Passengers: 9 · Economy" })).toBeInTheDocument();
    });

    it("Telegram's back button closes the passengers sheet and keeps the choice", async () => {
      const { user, webApp } = renderApp(backend(catalog));

      await user.click(await screen.findByRole("button", { name: FIELD_DEFAULT }));
      await user.click(screen.getByRole("button", { name: "Add: Adults" }));
      expect(webApp?.BackButton?.show).toHaveBeenCalled();
      const close = vi.mocked(webApp!.BackButton!.onClick).mock.calls.at(-1)?.[0];
      act(() => close?.());

      await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
      expect(screen.getByRole("button", { name: "Passengers and class: Passengers: 2 · Economy" })).toBeInTheDocument();
      expect(webApp?.BackButton?.hide).toHaveBeenCalled();
    });

    it("RU: the field and the sheet are translated", async () => {
      const { user } = renderApp(backend(catalog));

      await screen.findByRole("button", { name: FIELD_DEFAULT });
      await user.click(screen.getByRole("button", { name: "RU" }));
      await user.click(screen.getByRole("button", { name: "Пассажиры и класс: Пассажиры: 1 · Эконом" }));

      const sheet = screen.getByRole("dialog", { name: "Пассажиры и класс" });
      expect(within(sheet).getByRole("button", { name: "Добавить: Младенцы" })).toBeEnabled();
      expect(within(sheet).getByRole("radio", { name: "Бизнес" })).toBeInTheDocument();
      expect(within(sheet).getByRole("button", { name: "Готово" })).toBeInTheDocument();
    });
  });

  describe("loading the Swiss airports", () => {
    it("an empty list is an error that can be retried", async () => {
      let answers = 0;
      const { user } = renderApp(
        backend(catalog, { swiss: () => (++answers === 1 ? places() : places(...SWISS_DEPARTURES)) }),
      );

      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent("Swiss airports could not be loaded.");
      expect(screen.getByRole("button", { name: "From: Choose a Swiss airport" })).toBeDisabled();
      await user.click(within(alert).getByRole("button", { name: "Try again" }));

      expect(await swissField("From")).toBeEnabled();
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    });

    it("a 503 or a 429 says so; the rest of the form still works", async () => {
      const { user } = renderApp(backend(catalog, { swiss: () => apiError(429, "rate_limited", true) }));

      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent("Swiss airports could not be loaded.");
      expect(alert).toHaveTextContent("Please wait a moment and try again.");
      await pick(user, /^To:/, "Paris", /^Paris\s*City/);
      expect(screen.getByRole("button", { name: "To: Paris (PAR), City" })).toBeInTheDocument();
    });

    it("shows that the list is loading", async () => {
      let release: (() => void) | undefined;
      const slow = backend(catalog);
      renderApp((url, init) =>
        url === SWISS_URL
          ? new Promise<Response>((resolve) => {
              release = () => resolve(places(...SWISS_DEPARTURES));
            })
          : slow(url, init),
      );

      expect(
        await screen.findByRole("button", { name: "From: Loading Swiss airports…" }),
      ).toBeDisabled();
      act(() => release?.());
      expect(await swissField("From")).toHaveAccessibleName("From: Choose a Swiss airport");
    });

    it("a lost session while loading shows the reopen screen", async () => {
      renderApp(backend(catalog, { swiss: () => apiError(401, "unauthorized") }));

      expect(await screen.findByRole("heading", { name: "Session expired" })).toBeInTheDocument();
    });
  });
});
