import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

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
  options: {
    inTelegram?: boolean;
    language?: Language;
    now?: number;
    /** A clock the test moves (midnight). The test installs fake timers
     * (`setTimeout`/`clearTimeout`, advancing on their own) before rendering; user-event
     * then advances them too. Without it, the clock is fixed and timers are real. */
    clock?: { now: number };
  } = {},
) {
  const inTelegram = options.inTelegram ?? true;
  const fixed = options.now ?? NOW;
  const clock = options.clock;
  const fake = fakeFetch(handler);
  const webApp = inTelegram ? fakeWebApp() : null;
  const client = createApiClient({
    getInitData: () => (inTelegram ? INIT_DATA : null),
    fetchImpl: fake.fetchImpl,
  });
  const now = clock ? () => clock.now : () => fixed;
  const view = render(
    <I18nProvider initialLanguage={options.language ?? "en"}>
      <App webApp={webApp} hasInitData={inTelegram} client={client} now={now} />
    </I18nProvider>,
  );
  const user = clock ? userEvent.setup({ advanceTimers: vi.advanceTimersByTime }) : userEvent.setup();
  return { calls: fake.calls, webApp, user, unmount: view.unmount };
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
      screenName: "website without guest access",
      start: () => renderApp(() => apiError(403, "guest_access_disabled"), { inTelegram: false }),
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

  it("chooses a city that has one airport (Zurich)", async () => {
    const zurich: Place = { ...PAR, code: "ZRH", name: "Zurich", display_name: "Zurich (ZRH)", country: "CH", airports: ["ZRH"] };
    const { user } = renderApp(backend((_q, kind) => (kind === "city" ? [zurich] : [ZRH])));
    await chooseSwiss(user, "From", /Geneva Airport/);
    await user.click(await screen.findByRole("button", { name: /^To:/ }));
    await user.click(screen.getByRole("radio", { name: "Cities" }));
    await user.type(screen.getByRole("searchbox"), "Zürich");
    await user.click(await screen.findByRole("button", { name: /^Zurich\s*City/ }));

    expect(screen.getByRole("button", { name: "To: Zurich (ZRH), City" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("a city without a code of its own opens its airports to choose from", async () => {
    const city: Place = { ...PAR, code: "", name: "New York", display_name: "New York", country: "US", airports: ["EWR", "JFK"] };
    const jfk: Place = { ...GVA, code: "JFK", name: "Kennedy Airport", display_name: "Kennedy Airport (JFK)", country: "US" };
    const asked: string[] = [];
    const { user } = renderApp(
      backend((q, kind) => {
        asked.push(`${kind}: ${q}`);
        return kind === "city" ? [city] : [jfk];
      }),
    );
    await user.click(await screen.findByRole("button", { name: /^To:/ }));
    await user.click(screen.getByRole("radio", { name: "Cities" }));
    await user.type(screen.getByRole("searchbox"), "new yo");
    const row = await screen.findByRole("button", { name: /^New York\s*City/ });
    expect(row).toHaveTextContent("Airports: EWR, JFK");
    expect(row.querySelector(".code-badge")).toBeNull();
    await user.click(row);

    expect(screen.getByRole("radio", { name: "Airports" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByRole("searchbox")).toHaveValue("New York");
    await waitFor(() => expect(asked).toContain("airport: New York"));
    await user.click(await screen.findByRole("button", { name: /^Kennedy Airport/ }));
    expect(screen.getByRole("button", { name: "To: Kennedy Airport (JFK), Airport" })).toBeInTheDocument();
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

  describe("the whole form", () => {
    const HINT = {
      swiss: "Required: the Swiss airport of the trip.",
      other: "Required: the other city or airport of the trip.",
      departure: "Required: the departure date.",
      return: "Required: the return date of the round trip.",
    };
    const PAST = "This date is in the past. Please choose another date.";
    const NOT_SWISS = "This airport is not one of the Swiss airports. Please choose one from the list.";
    const SAME = "Departure and destination must be different.";

    const field = (name: RegExp) => screen.getByRole("button", { name });

    /** No button of the form carries `aria-invalid` (it does not fit the button role). */
    function expectNoAriaInvalid() {
      for (const button of screen.getAllByRole("button")) expect(button).not.toHaveAttribute("aria-invalid");
    }

    async function chooseDay(user: User, fieldName: RegExp, dayName: string) {
      await user.click(await screen.findByRole("button", { name: fieldName }));
      await user.click(screen.getByRole("button", { name: dayName }));
    }

    it("the whole form survives the pickers, the sheets, Settings and a language switch", async () => {
      const { user, webApp } = renderApp(backend(catalog));

      await user.click(await screen.findByRole("radio", { name: "To Switzerland" }));
      await chooseSwiss(user, "To", /Geneva Airport/);
      await pick(user, /^From:/, "Paris", /^Paris\s*City/);
      await user.click(screen.getByRole("radio", { name: "Round trip" }));
      await chooseDay(user, /^Departure date/, "Thursday, 10 December 2026");
      await chooseDay(user, /^Return date/, "Tuesday, 15 December 2026");
      await user.click(field(/^Passengers and class/));
      for (const name of ["Add: Adults", "Add: Children", "Add: Infants"]) {
        await user.click(screen.getByRole("button", { name }));
      }
      await user.click(screen.getByRole("radio", { name: "Business" }));
      await user.click(screen.getByRole("button", { name: "Done" }));

      const expectForm = () => {
        expect(screen.getByRole("radio", { name: "To Switzerland" })).toHaveAttribute("aria-checked", "true");
        expect(field(/^From:/)).toHaveAccessibleName("From: Paris (PAR), City");
        expect(field(/^To:/)).toHaveAccessibleName("To: Geneva Airport (GVA), Airport");
        expect(screen.getByRole("radio", { name: "Round trip" })).toHaveAttribute("aria-checked", "true");
        expect(field(/^Departure date/)).toHaveAccessibleName("Departure date: Thursday, 10 December 2026");
        expect(field(/^Return date/)).toHaveAccessibleName("Return date: Tuesday, 15 December 2026");
        expect(field(/^Passengers and class/)).toHaveAccessibleName("Passengers and class: Passengers: 4 · Business");
      };
      expectForm();

      // The place picker, closed with its Back button.
      await user.click(field(/^From:/));
      await user.click(screen.getByRole("button", { name: "Back" }));
      expectForm();
      // The calendar, closed with Escape.
      await user.click(field(/^Return date/));
      await user.keyboard("{Escape}");
      expectForm();
      // The passengers sheet, closed with Telegram's back button.
      await user.click(field(/^Passengers and class/));
      act(() => vi.mocked(webApp!.BackButton!.onClick).mock.calls.at(-1)?.[0]?.());
      await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
      expectForm();
      // Settings.
      await user.click(screen.getByRole("button", { name: "Settings" }));
      await screen.findByRole("heading", { name: "Settings" });
      await user.click(screen.getByRole("button", { name: "Back" }));
      expectForm();
      // A language switch there and back.
      await user.click(screen.getByRole("button", { name: "FR" }));
      expect(screen.getByRole("heading", { name: "Votre voyage" })).toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: "EN" }));
      expectForm();

      // A complete, valid form: no hint, no error; the search stays honestly disabled.
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      expect(document.querySelector(".field-note")).toBeNull();
      expect(screen.getByRole("button", { name: "Search flights" })).toBeDisabled();
      expect(screen.getByText("Fare search is not available yet. No prices are shown in this version.")).toBeInTheDocument();
      expect(screen.queryByText(/CHF|€|\$/)).not.toBeInTheDocument();
    });

    describe("hints for empty required fields", () => {
      it("each empty field has its own neutral hint: no alert, no aria-invalid", async () => {
        const { user } = renderApp(backend(catalog));

        expect(await swissField("From")).toHaveAccessibleDescription(HINT.swiss);
        expect(field(/^To:/)).toHaveAccessibleDescription(HINT.other);
        expect(field(/^Departure date/)).toHaveAccessibleDescription(HINT.departure);
        expect(screen.queryByText(HINT.return)).not.toBeInTheDocument(); // one way: no return field
        expect(field(/^Passengers and class/)).not.toHaveAttribute("aria-describedby");
        expect(screen.queryByRole("alert")).not.toBeInTheDocument();
        expectNoAriaInvalid();

        await user.click(screen.getByRole("radio", { name: "Round trip" }));
        expect(field(/^Return date/)).toHaveAccessibleDescription(HINT.return);
        expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      });

      it("a hint goes away once its field is filled", async () => {
        const { user } = renderApp(backend(catalog));

        await chooseSwiss(user, "From", /Geneva Airport/);
        expect(field(/^From:/)).not.toHaveAttribute("aria-describedby");
        expect(screen.queryByText(HINT.swiss)).not.toBeInTheDocument();

        await pick(user, /^To:/, "Paris", /^Paris\s*City/);
        expect(field(/^To:/)).not.toHaveAttribute("aria-describedby");

        await chooseDay(user, /^Departure date/, "Thursday, 10 December 2026");
        expect(field(/^Departure date/)).not.toHaveAttribute("aria-describedby");
        expect(screen.queryByText(HINT.departure)).not.toBeInTheDocument();
      });

      it.each([
        ["FR", "Obligatoire : la date de départ.", /^Date de départ/],
        ["DE", "Erforderlich: das Abflugdatum.", /^Abflugdatum/],
        ["IT", "Obbligatorio: la data di partenza.", /^Data di partenza/],
        ["RU", "Обязательно: дата вылета.", /^Дата вылета/],
      ])("%s: the hints are translated", async (code, departureHint, departureField) => {
        const { user } = renderApp(backend(catalog));

        await swissField("From");
        await user.click(screen.getByRole("button", { name: code }));
        expect(field(departureField)).toHaveAccessibleDescription(departureHint);
      });

      it("while the Swiss list loads, its field has no hint and no error; afterwards the hint comes", async () => {
        let release: (() => void) | undefined;
        const usual = backend(catalog);
        renderApp((url, init) =>
          url === SWISS_URL
            ? new Promise<Response>((resolve) => {
                release = () => resolve(places(...SWISS_DEPARTURES));
              })
            : usual(url, init),
        );

        const loading = await screen.findByRole("button", { name: "From: Loading Swiss airports…" });
        expect(loading).not.toHaveAttribute("aria-describedby");
        expect(screen.queryByText(HINT.swiss)).not.toBeInTheDocument();
        expect(field(/^To:/)).toHaveAccessibleDescription(HINT.other);

        act(() => release?.());
        expect(await swissField("From")).toHaveAccessibleDescription(HINT.swiss);
      });

      it.each([
        ["an empty list", () => places()],
        ["a 503", () => apiError(503, "service_unavailable", true)],
        ["a 429", () => apiError(429, "rate_limited", true)],
      ])("after %s the Swiss field has no hint; the load error is said as before", async (_case, swiss) => {
        renderApp(backend(catalog, { swiss }));

        const alert = await screen.findByRole("alert");
        expect(alert).toHaveTextContent("Swiss airports could not be loaded.");
        expect(screen.getAllByRole("alert")).toHaveLength(1);
        expect(field(/^From:/)).toBeDisabled();
        expect(field(/^From:/)).not.toHaveAttribute("aria-describedby");
        expect(screen.queryByText(HINT.swiss)).not.toBeInTheDocument();
        expect(screen.queryByText(NOT_SWISS)).not.toBeInTheDocument();
      });
    });

    describe("conflicts are errors at once", () => {
      it("ZRH → ZRH: one alert, `route.same`, describing the other place only", async () => {
        const { user } = renderApp(backend(catalog));

        await chooseSwiss(user, "From", /Zurich Airport/);
        await pick(user, /^To:/, "ZRH", /Zurich Airport/);

        const alerts = screen.getAllByRole("alert");
        expect(alerts).toHaveLength(1);
        expect(alerts[0]).toHaveTextContent(SAME);
        expect(screen.getAllByText(SAME)).toHaveLength(1);
        expect(field(/^To:/)).toHaveAccessibleDescription(SAME);
        expect(field(/^From:/)).not.toHaveAttribute("aria-describedby");
        expectNoAriaInvalid();

        // Fixed: the error goes away.
        await pick(user, /^To:/, "Geneva", /Geneva Airport/);
        expect(screen.queryByRole("alert")).not.toBeInTheDocument();
        expect(field(/^To:/)).not.toHaveAttribute("aria-describedby");
      });

      it("a Swiss airport missing from a reloaded list is an error, never while the list loads", async () => {
        let swissAnswers = 0;
        let release: (() => void) | undefined;
        const usual = backend(() => apiError(403, "user_not_registered"), { home: GVA });
        const { user } = renderApp((url, init) => {
          if (url !== SWISS_URL) return usual(url, init);
          swissAnswers += 1;
          if (swissAnswers === 1) return places(...SWISS_DEPARTURES);
          // After "Try again": GVA is no longer in the list, and the answer is slow.
          return new Promise<Response>((resolve) => {
            release = () => resolve(places(...SWISS_DEPARTURES.filter((place) => place.code !== "GVA")));
          });
        });

        await screen.findByRole("button", { name: "From: Geneva Airport (GVA), Airport" });
        // A search that ends the session (403), then "Try again".
        await user.click(field(/^To:/));
        await user.type(screen.getByRole("searchbox"), "par");
        await screen.findByRole("heading", { name: "Start the bot first" });
        await user.click(screen.getByRole("button", { name: "Try again" }));

        // The list is loading again: the kept airport is not judged yet.
        const kept = await screen.findByRole("button", { name: "From: Geneva Airport (GVA), Airport" });
        expect(kept).toBeDisabled();
        expect(kept).not.toHaveAttribute("aria-describedby");
        expect(screen.queryByText(NOT_SWISS)).not.toBeInTheDocument();
        expect(screen.queryByRole("alert")).not.toBeInTheDocument();

        act(() => release?.());
        const alert = await screen.findByRole("alert");
        expect(alert).toHaveTextContent(NOT_SWISS);
        expect(await swissField("From")).toHaveAccessibleDescription(NOT_SWISS);
        expectNoAriaInvalid();

        // Choosing one of the listed airports fixes it.
        await chooseSwiss(user, "From", /Zurich Airport/);
        expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      });
    });

    describe("midnight in Zurich", () => {
      afterEach(() => {
        vi.clearAllTimers();
        vi.useRealTimers();
      });

      it.each([
        // [a minute before midnight in Zurich, midnight, today's calendar label, tomorrow's]
        ["2026-12-07T22:59:00Z", "2026-12-07T23:00:00Z", "Monday, 7 December 2026", "Tuesday, 8 December 2026"],
        // 27 → 28 March 2027: the night before the spring change (still CET).
        ["2027-03-27T22:59:00Z", "2027-03-27T23:00:00Z", "Saturday, 27 March 2027", "Sunday, 28 March 2027"],
        // 24 → 25 October 2026: the night before the autumn change (still CEST).
        ["2026-10-24T21:59:00Z", "2026-10-24T22:00:00Z", "Saturday, 24 October 2026", "Sunday, 25 October 2026"],
      ])("at %s → %s today's dates become past dates, with their error", async (before, midnight, today, tomorrow) => {
        vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"], shouldAdvanceTime: true });
        const clock = { now: Date.parse(before) };
        const { user } = renderApp(backend(catalog), { clock });

        await user.click(await screen.findByRole("radio", { name: "Round trip" }));
        await chooseDay(user, /^Departure date/, today);
        await chooseDay(user, /^Return date/, today);
        expect(screen.queryByRole("alert")).not.toBeInTheDocument();

        clock.now = Date.parse(midnight);
        act(() => vi.advanceTimersByTime(60_000));

        await waitFor(() => expect(field(/^Departure date/)).toHaveAccessibleDescription(PAST));
        expect(field(/^Return date/)).toHaveAccessibleDescription(PAST);
        expect(screen.getAllByRole("alert").map((alert) => alert.textContent)).toEqual([PAST, PAST]);
        // The dates are kept (nothing is cleared by itself), and the calendar moved on.
        expect(field(/^Departure date/)).toHaveAccessibleName(`Departure date: ${today}`);
        await user.click(field(/^Departure date/));
        expect(screen.getByRole("button", { name: today })).toBeDisabled();
        expect(screen.getByRole("button", { name: tomorrow })).toHaveAttribute("aria-current", "date");
        expectNoAriaInvalid();
      });

      it("an open calendar stops offering yesterday at midnight", async () => {
        vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"], shouldAdvanceTime: true });
        const clock = { now: Date.parse("2026-12-07T22:59:00Z") };
        const { user } = renderApp(backend(catalog), { clock });

        await user.click(await screen.findByRole("button", { name: /^Departure date/ }));
        expect(screen.getByRole("button", { name: "Monday, 7 December 2026" })).toBeEnabled();

        clock.now = Date.parse("2026-12-07T23:00:00Z");
        act(() => vi.advanceTimersByTime(60_000));

        await waitFor(() => expect(screen.getByRole("button", { name: "Monday, 7 December 2026" })).toBeDisabled());
        expect(screen.getByRole("button", { name: "Tuesday, 8 December 2026" })).toHaveAttribute("aria-current", "date");
        expect(screen.getByRole("button", { name: "Tuesday, 8 December 2026" })).toBeEnabled();
      });

      it("FR, DE, IT, RU: the past-date error is translated", async () => {
        vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"], shouldAdvanceTime: true });
        const clock = { now: Date.parse("2026-12-07T22:59:00Z") };
        const { user } = renderApp(backend(catalog), { clock });

        await chooseDay(user, /^Departure date/, "Monday, 7 December 2026");
        clock.now = Date.parse("2026-12-07T23:00:00Z");
        act(() => vi.advanceTimersByTime(60_000));
        await screen.findByRole("alert");

        for (const [code, text] of [
          ["FR", "Cette date est passée. Choisissez une autre date."],
          ["DE", "Dieses Datum liegt in der Vergangenheit. Bitte ein anderes Datum wählen."],
          ["IT", "Questa data è nel passato. Scegli un’altra data."],
          ["RU", "Эта дата уже прошла. Выберите другую дату."],
        ] as const) {
          await user.click(screen.getByRole("button", { name: code }));
          expect(screen.getByRole("alert")).toHaveTextContent(text);
        }
      });
    });

    describe("focus goes back to the field that opened a panel", () => {
      it("the calendar: after a choice, Escape, the backdrop, the close button and Telegram's back button", async () => {
        const { user, webApp } = renderApp(backend(catalog));

        await chooseDay(user, /^Departure date/, "Thursday, 10 December 2026");
        expect(field(/^Departure date/)).toHaveFocus();

        await user.click(field(/^Departure date/));
        await user.keyboard("{Escape}");
        expect(field(/^Departure date/)).toHaveFocus();

        await user.click(field(/^Departure date/));
        await user.click(document.querySelector(".sheet-backdrop")!);
        expect(field(/^Departure date/)).toHaveFocus();

        await user.click(field(/^Departure date/));
        await user.click(screen.getByRole("button", { name: "Close" }));
        expect(field(/^Departure date/)).toHaveFocus();

        await user.click(screen.getByRole("radio", { name: "Round trip" }));
        await user.click(field(/^Return date/));
        act(() => vi.mocked(webApp!.BackButton!.onClick).mock.calls.at(-1)?.[0]?.());
        await waitFor(() => expect(field(/^Return date/)).toHaveFocus());
      });

      it("the passengers sheet: after Done and Escape", async () => {
        const { user } = renderApp(backend(catalog));

        await user.click(await screen.findByRole("button", { name: /^Passengers and class/ }));
        await user.click(screen.getByRole("button", { name: "Done" }));
        expect(field(/^Passengers and class/)).toHaveFocus();

        await user.click(field(/^Passengers and class/));
        await user.keyboard("{Escape}");
        expect(field(/^Passengers and class/)).toHaveFocus();
      });

      it("the place choices replace the form: focus comes back to the field mounted anew", async () => {
        const { user } = renderApp(backend(catalog));

        await chooseSwiss(user, "From", /Geneva Airport/);
        expect(field(/^From:/)).toHaveFocus();

        await user.click(field(/^From:/));
        await user.click(screen.getByRole("button", { name: "Back" }));
        expect(field(/^From:/)).toHaveFocus();

        await pick(user, /^To:/, "Paris", /^Paris\s*City/);
        expect(field(/^To:/)).toHaveFocus();
        expect(field(/^To:/)).toHaveAccessibleName("To: Paris (PAR), City");

        await user.click(field(/^To:/));
        await user.click(screen.getByRole("button", { name: "Back" }));
        expect(field(/^To:/)).toHaveFocus();
      });

      it("Settings: back to the Settings button", async () => {
        const { user } = renderApp(backend(catalog));

        await user.click(await screen.findByRole("button", { name: "Settings" }));
        await screen.findByRole("heading", { name: "Settings" });
        await user.click(screen.getByRole("button", { name: "Back" }));

        expect(screen.getByRole("button", { name: "Settings" })).toHaveFocus();
      });

      it("focus stays inside an open sheet: Tab from the last control goes to the first", async () => {
        const { user } = renderApp(backend(catalog));

        await user.click(await screen.findByRole("button", { name: /^Passengers and class/ }));
        const sheet = screen.getByRole("dialog", { name: "Passengers and class" });
        within(sheet).getByRole("button", { name: "Done" }).focus();
        await user.tab();
        expect(within(sheet).getByRole("button", { name: "Close" })).toHaveFocus();
        await user.tab({ shift: true });
        expect(within(sheet).getByRole("button", { name: "Done" })).toHaveFocus();
      });
    });

    describe("keyboard of the direction switch", () => {
      it("arrows, Home and End change the direction and keep both places; focus follows", async () => {
        const { user } = renderApp(backend(catalog));

        await chooseSwiss(user, "From", /Geneva Airport/);
        await pick(user, /^To:/, "Paris", /^Paris\s*City/);
        const from = screen.getByRole("radio", { name: "From Switzerland" });
        const to = screen.getByRole("radio", { name: "To Switzerland" });
        expect(from).toHaveAttribute("tabindex", "0");
        expect(to).toHaveAttribute("tabindex", "-1");

        from.focus();
        await user.keyboard("{ArrowRight}");
        expect(to).toHaveAttribute("aria-checked", "true");
        expect(to).toHaveFocus();
        expect(to).toHaveAttribute("tabindex", "0");
        expect(from).toHaveAttribute("tabindex", "-1");
        expect(field(/^From:/)).toHaveAccessibleName("From: Paris (PAR), City");
        expect(field(/^To:/)).toHaveAccessibleName("To: Geneva Airport (GVA), Airport");

        await user.keyboard("{ArrowDown}"); // wraps around
        expect(from).toHaveAttribute("aria-checked", "true");
        expect(from).toHaveFocus();
        await user.keyboard("{ArrowLeft}");
        expect(to).toHaveAttribute("aria-checked", "true");
        await user.keyboard("{ArrowUp}");
        expect(from).toHaveAttribute("aria-checked", "true");
        await user.keyboard("{End}");
        expect(to).toHaveAttribute("aria-checked", "true");
        expect(to).toHaveFocus();
        await user.keyboard("{Home}");
        expect(from).toHaveAttribute("aria-checked", "true");
        expect(from).toHaveFocus();
        expect(field(/^From:/)).toHaveAccessibleName("From: Geneva Airport (GVA), Airport");
      });

      it("Space and Enter select the focused direction; the mouse still works", async () => {
        const { user } = renderApp(backend(catalog));

        const to = await screen.findByRole("radio", { name: "To Switzerland" });
        const from = screen.getByRole("radio", { name: "From Switzerland" });
        to.focus();
        await user.keyboard("[Space]");
        expect(to).toHaveAttribute("aria-checked", "true");
        from.focus();
        await user.keyboard("{Enter}");
        expect(from).toHaveAttribute("aria-checked", "true");
        await user.click(to);
        expect(to).toHaveAttribute("aria-checked", "true");
        expect(to).toHaveAttribute("tabindex", "0");
      });
    });

    describe("keyboard of the place-kind filter", () => {
      /** Every place search the picker sends: its kind (null: all). */
      function kindBackend() {
        const kinds: (string | null)[] = [];
        const handler = backend((q, kind) => {
          kinds.push(kind);
          if (kind === "city") return [PAR];
          if (kind === "airport") return [CDG];
          return catalog(q);
        });
        return { kinds, handler };
      }

      async function openPicker(user: User) {
        await user.click(await screen.findByRole("button", { name: /^To:/ }));
        const group = screen.getByRole("radiogroup", { name: "Show" });
        const option = (name: "All" | "Cities" | "Airports") => within(group).getByRole("radio", { name });
        return { group, option };
      }

      it("is a radiogroup of three radios, exactly one checked; only the checked one is in the Tab order", async () => {
        const { user } = renderApp(backend(catalog));
        const { group, option } = await openPicker(user);

        expect(within(group).getAllByRole("radio")).toHaveLength(3);
        expect(within(group).getAllByRole("radio", { checked: true })).toEqual([option("All")]);
        expect(option("All")).toHaveAttribute("tabindex", "0");
        expect(option("Cities")).toHaveAttribute("tabindex", "-1");
        expect(option("Airports")).toHaveAttribute("tabindex", "-1");

        expect(screen.getByRole("searchbox")).toHaveFocus();
        await user.tab();
        expect(option("All")).toHaveFocus();
        await user.tab();
        expect(group).not.toContainElement(document.activeElement as HTMLElement);
      });

      it.each(["ArrowRight", "ArrowDown"])("%s goes All → Cities → Airports → All, searching each kind once", async (key) => {
        const { kinds, handler } = kindBackend();
        const { user } = renderApp(handler);
        const { option } = await openPicker(user);
        await user.type(screen.getByRole("searchbox"), "par");
        await screen.findByRole("button", { name: /Charles de Gaulle/ });
        const before = kinds.length;

        option("All").focus();
        await user.keyboard(`{${key}}`);
        expect(option("Cities")).toHaveAttribute("aria-checked", "true");
        expect(option("Cities")).toHaveFocus();
        expect(option("Cities")).toHaveAttribute("tabindex", "0");
        await screen.findByRole("button", { name: /^Paris\s*City/ });
        await user.keyboard(`{${key}}`);
        expect(option("Airports")).toHaveAttribute("aria-checked", "true");
        expect(option("Airports")).toHaveFocus();
        await waitFor(() => expect(screen.queryByRole("button", { name: /^Paris\s*City/ })).not.toBeInTheDocument());
        await user.keyboard(`{${key}}`);
        expect(option("All")).toHaveAttribute("aria-checked", "true");
        expect(option("All")).toHaveFocus();
        await screen.findByRole("button", { name: /^Paris\s*City/ });

        expect(kinds.slice(before)).toEqual(["city", "airport", null]);
        expect(screen.getByRole("searchbox")).toHaveValue("par");
      });

      it.each(["ArrowLeft", "ArrowUp"])("%s goes All → Airports → Cities → All", async (key) => {
        const { user } = renderApp(backend(catalog));
        const { option } = await openPicker(user);

        option("All").focus();
        for (const expected of ["Airports", "Cities", "All"] as const) {
          await user.keyboard(`{${key}}`);
          expect(option(expected)).toHaveAttribute("aria-checked", "true");
          expect(option(expected)).toHaveFocus();
          expect(option(expected)).toHaveAttribute("tabindex", "0");
        }
      });

      it("Home selects All and End selects Airports, with focus", async () => {
        const { user } = renderApp(backend(catalog));
        const { option } = await openPicker(user);

        option("All").focus();
        await user.keyboard("{End}");
        expect(option("Airports")).toHaveAttribute("aria-checked", "true");
        expect(option("Airports")).toHaveFocus();
        await user.keyboard("{End}");
        expect(option("Airports")).toHaveAttribute("aria-checked", "true");
        await user.keyboard("{Home}");
        expect(option("All")).toHaveAttribute("aria-checked", "true");
        expect(option("All")).toHaveFocus();
        await user.keyboard("{Home}");
        expect(option("All")).toHaveAttribute("aria-checked", "true");
      });

      it.each([
        ["Space", "[Space]"],
        ["Enter", "{Enter}"],
      ])("%s selects the focused kind with exactly one search", async (_name, keys) => {
        const { kinds, handler } = kindBackend();
        const { user } = renderApp(handler);
        const { option } = await openPicker(user);
        await user.type(screen.getByRole("searchbox"), "par");
        await screen.findByRole("button", { name: /Charles de Gaulle/ });
        const before = kinds.length;

        option("Cities").focus();
        await user.keyboard(keys);
        expect(option("Cities")).toHaveAttribute("aria-checked", "true");
        expect(option("Cities")).toHaveFocus();
        await screen.findByRole("button", { name: /^Paris\s*City/ });
        expect(kinds.slice(before)).toEqual(["city"]);
      });

      it("keys in the search box and other keys on the filter do not change it", async () => {
        const { kinds, handler } = kindBackend();
        const { user } = renderApp(handler);
        const { option } = await openPicker(user);
        await user.type(screen.getByRole("searchbox"), "par");
        await screen.findByRole("button", { name: /Charles de Gaulle/ });
        const before = kinds.length;

        await user.keyboard("{ArrowRight}{ArrowLeft}{ArrowDown}{ArrowUp}{Home}{End}");
        expect(screen.getByRole("searchbox")).toHaveFocus();
        option("All").focus();
        await user.keyboard("a{PageDown}");
        expect(option("All")).toHaveAttribute("aria-checked", "true");
        expect(option("Cities")).toHaveAttribute("tabindex", "-1");
        expect(kinds.slice(before)).toEqual([]);
        expect(screen.getByRole("searchbox")).toHaveValue("par");
      });

      it("the mouse still selects and moves the Tab stop", async () => {
        const { user } = renderApp(backend(catalog));
        const { option } = await openPicker(user);

        await user.click(option("Airports"));
        expect(option("Airports")).toHaveAttribute("aria-checked", "true");
        expect(option("Airports")).toHaveAttribute("tabindex", "0");
        expect(option("All")).toHaveAttribute("tabindex", "-1");
      });

      it.each([
        ["FR", "Afficher", ["Tout", "Villes", "Aéroports"]],
        ["DE", "Anzeigen", ["Alle", "Städte", "Flughäfen"]],
        ["IT", "Mostra", ["Tutti", "Città", "Aeroporti"]],
        ["RU", "Показать", ["Все", "Города", "Аэропорты"]],
      ] as const)("%s: the filter and its options are named in the language", async (code, label, names) => {
        const { user } = renderApp(backend(catalog));
        await openPicker(user);

        await user.click(screen.getByRole("button", { name: code }));
        const group = screen.getByRole("radiogroup", { name: label });
        expect(within(group).getAllByRole("radio").map((radio) => radio.textContent)).toEqual([...names]);
        screen.getByRole("searchbox").focus();
        await user.keyboard("{Tab}{ArrowRight}");
        const second = within(group).getByRole("radio", { name: names[1] });
        expect(second).toHaveAttribute("aria-checked", "true");
        expect(second).toHaveFocus();
      });

      it("in Settings (airports only) the filter is hidden and out of the Tab order", async () => {
        const { user } = renderApp(backend(catalog));

        await user.click(await screen.findByRole("button", { name: "Settings" }));
        await user.click(await screen.findByRole("button", { name: "Choose an airport" }));
        expect(screen.getByRole("heading", { name: "Home airport" })).toBeInTheDocument();
        expect(screen.queryByRole("radiogroup")).not.toBeInTheDocument();

        screen.getByRole("searchbox").focus();
        await user.tab();
        expect(document.activeElement).not.toHaveAttribute("role", "radio");
      });
    });
  });
});
