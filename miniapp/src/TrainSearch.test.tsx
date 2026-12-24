/**
 * The train search in the app, over a fake backend (no network, no OJP). The
 * answers are test data shaped like the backend's contract.
 */

import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { createApiClient } from "./api/client";
import type { Station } from "./api/types";
import { App } from "./App";
import { I18nProvider } from "./i18n/i18n";
import { MESSAGES, type Language } from "./i18n/messages";
import type { TelegramWebApp } from "./telegram/webapp";
import {
  BERN,
  DIRECT,
  GVA,
  INIT_DATA,
  OLTEN,
  SWISS_DEPARTURES,
  VIA_OLTEN,
  ZURICH_HB,
  apiError,
  connections,
  fakeFetch,
  json,
  me,
  places,
  session,
  stations,
} from "./test/fakeBackend";

/** 7 December 2026, 11:00 in Zurich. */
const NOW = Date.parse("2026-12-07T10:00:00Z");
const CONNECTIONS_URL = "/api/v1/trains/connections";

type Handler = (url: string) => Response;

function stationsFor(q: string): Station[] {
  const text = q.toLowerCase();
  if (text.startsWith("z")) return [ZURICH_HB];
  if (text.startsWith("be")) return [BERN];
  if (text.startsWith("ol")) return [OLTEN];
  return [];
}

/** Auth, settings, the flight catalog and train stations always work; connections come
 * from `onConnections`. */
function backend(onConnections: Handler = () => connections([DIRECT, VIA_OLTEN]), language: Language = "en") {
  return (url: string): Response => {
    if (url.startsWith("/api/v1/auth")) return session();
    if (url.startsWith("/api/v1/me")) return me(language);
    if (url === "/api/v1/places/swiss-departures") return places(...SWISS_DEPARTURES);
    if (url.startsWith("/api/v1/places")) return places(GVA);
    const params = new URL(url, "https://app.example.test").searchParams;
    if (url.startsWith("/api/v1/trains/stations")) return stations(...stationsFor(params.get("q") ?? ""));
    if (url.startsWith(CONNECTIONS_URL)) return onConnections(url);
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
  handler: (url: string) => Response,
  options: { trainsEnabled?: boolean; language?: Language } = {},
) {
  const fake = fakeFetch(handler);
  const client = createApiClient({ getInitData: () => INIT_DATA, fetchImpl: fake.fetchImpl });
  const props = options.trainsEnabled === undefined ? {} : { trainsEnabled: options.trainsEnabled };
  render(
    <I18nProvider initialLanguage={options.language ?? "en"}>
      <App webApp={fakeWebApp()} hasInitData client={client} now={() => NOW} {...props} />
    </I18nProvider>,
  );
  return { calls: fake.calls, user: userEvent.setup() };
}

type User = ReturnType<typeof userEvent.setup>;

async function openTrains(user: User) {
  await user.click(await screen.findByRole("radio", { name: "Trains" }));
  await screen.findByRole("heading", { name: "Your train journey" });
}

async function pickStation(user: User, field: "From" | "To", query: string, name: string) {
  await user.click(screen.getByRole("button", { name: new RegExp(`^${field}:`) }));
  await user.type(screen.getByRole("searchbox"), query);
  await user.click(await screen.findByRole("button", { name }));
}

async function fillRoute(user: User) {
  await pickStation(user, "From", "Zür", "Zürich HB");
  await pickStation(user, "To", "Bern", "Bern");
}

function connectionCalls(calls: { url: string }[]) {
  return calls.filter((call) => call.url.startsWith(CONNECTIONS_URL));
}

describe("VITE_TRAINS_ENABLED off", () => {
  it("by default the app is the flight search only: no switch, no train request", async () => {
    const { calls } = renderApp(backend());

    expect(await screen.findByRole("heading", { name: "Your trip" })).toBeInTheDocument();
    expect(screen.queryByRole("radiogroup", { name: "Search for" })).not.toBeInTheDocument();
    expect(screen.queryByRole("radio", { name: "Trains" })).not.toBeInTheDocument();
    expect(calls.some((call) => call.url.includes("/trains/"))).toBe(false);
  });

  it("explicitly off is the same", async () => {
    renderApp(backend(), { trainsEnabled: false });
    await screen.findByRole("heading", { name: "Your trip" });
    expect(screen.queryByText("Trains")).not.toBeInTheDocument();
  });
});

describe("train search (VITE_TRAINS_ENABLED on)", () => {
  it("starts on flights and switches to trains and back, keeping the flight form", async () => {
    const { user } = renderApp(backend(), { trainsEnabled: true });
    expect(await screen.findByRole("radio", { name: "Flights" })).toHaveAttribute("aria-checked", "true");

    await user.click(await screen.findByRole("button", { name: /^To:/ }));
    await user.type(screen.getByRole("searchbox"), "Gen");
    await user.click(await screen.findByRole("button", { name: /Geneva Airport/ }));

    await openTrains(user);
    expect(screen.queryByRole("heading", { name: "Your trip" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("radio", { name: "Flights" }));

    expect(screen.getByRole("button", { name: /^To: Geneva Airport/ })).toBeInTheDocument();
  });

  it("starts with today and the current Zurich time; asks for both stations", async () => {
    const { user } = renderApp(backend(), { trainsEnabled: true });
    await openTrains(user);

    expect(screen.getByRole("button", { name: /^Departure date: Monday, 7 December 2026/ })).toBeInTheDocument();
    expect(screen.getByLabelText("Departure time")).toHaveValue("11:00");
    expect(screen.getByText("Required: the departure station.")).toBeInTheDocument();
    expect(screen.getByText("Required: the arrival station.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Search connections" })).toBeDisabled();
    expect(screen.getByRole("radio", { name: "5" })).toHaveAttribute("aria-checked", "true");
  });

  it("finds connections and shows times, duration, transfers, legs, platforms and statuses", async () => {
    const { user, calls } = renderApp(backend(), { trainsEnabled: true });
    await openTrains(user);
    await fillRoute(user);
    fireEvent.change(screen.getByLabelText("Departure time"), { target: { value: "13:00" } });
    await user.click(screen.getByRole("radio", { name: "3" }));
    await user.click(screen.getByRole("button", { name: "Search connections" }));

    const results = await screen.findByRole("region", { name: "Connections" });
    const sent = new URL(connectionCalls(calls)[0]!.url, "https://app.example.test").searchParams;
    expect(Object.fromEntries(sent)).toEqual({
      from: "8503000",
      from_name: "Zürich HB",
      to: "8507000",
      to_name: "Bern",
      date: "2026-12-07",
      time: "13:00",
      limit: "3",
    });

    expect(within(results).getByText("Zürich HB → Bern", { selector: ".train-results__route" })).toBeInTheDocument();
    expect(within(results).getByText("Departures from 13:00, Mon, 7 Dec 2026")).toBeInTheDocument();
    const [direct, viaOlten] = within(results).getAllByRole("listitem").filter((item) =>
      item.classList.contains("connection"),
    );
    // Direct: 13:02 – 13:58, 56 min, IC 1 from platform 33 to platform 7.
    expect(direct).toHaveTextContent("13:02 – 13:58");
    expect(direct).toHaveTextContent("56 min");
    expect(direct).toHaveTextContent("Direct · IC 1");
    expect(direct).toHaveTextContent("Platform 33");
    expect(direct).toHaveTextContent("Platform 7");
    expect(direct).toHaveTextContent("towards Genève-Aéroport");

    // Via Olten: after midnight, delayed, a change, a changed platform, an expected time.
    expect(viaOlten).toHaveTextContent("23:32 – 00:58");
    expect(within(viaOlten!).getByText("Arrival on a later day (+1)")).toBeInTheDocument();
    expect(viaOlten).toHaveTextContent("1 h 26 min");
    expect(viaOlten).toHaveTextContent("Transfers: 1 · IR 36 → IR 16");
    expect(within(viaOlten!).getAllByText("Delayed")).toHaveLength(1);
    expect(within(viaOlten!).getAllByText("Route changed").length).toBeGreaterThan(0);
    expect(viaOlten).toHaveTextContent("Change: 6 min");
    expect(viaOlten).toHaveTextContent("Platform 9 (timetable: 4)");
    expect(viaOlten).toHaveTextContent("expected 23:36");

    // The exact phrase the OpenData terms require (condition 6).
    expect(within(results).getByText(/^Using data from opentransportdata\.swiss\./)).toBeInTheDocument();
  });

  it("shows no prices, fares, tickets or booking links", async () => {
    const { user } = renderApp(backend(), { trainsEnabled: true });
    await openTrains(user);
    await fillRoute(user);
    await user.click(screen.getByRole("button", { name: "Search connections" }));
    await screen.findByRole("region", { name: "Connections" });

    // No amount anywhere on the screen.
    expect(document.body.textContent).not.toMatch(/CHF|€|\$|\d+[.,]\d{2}/);
    // The connections themselves carry no price, fare, ticket or booking wording.
    for (const item of document.querySelectorAll(".connection")) {
      expect(item.textContent).not.toMatch(/price|fare|ticket|book|buy|seat/i);
    }
    // The only mention is the honest note that the source has none of these.
    expect(screen.getAllByText(/Timetables only: no fares, seat availability or booking\./).length).toBeGreaterThan(0);
    // No link element to any seller: the SBB link is a button handing the backend's link to Telegram.
    expect(document.querySelectorAll("a[href]")).toHaveLength(0);
  });

  it("an empty answer says so and invents nothing", async () => {
    const { user } = renderApp(backend(() => connections([])), { trainsEnabled: true });
    await openTrains(user);
    await fillRoute(user);
    await user.click(screen.getByRole("button", { name: "Search connections" }));

    expect(await screen.findByText(/No connections found for this time/)).toBeInTheDocument();
    expect(document.querySelectorAll(".connection")).toHaveLength(0);
  });

  it("says when some results could not be read, and when the time was ambiguous", async () => {
    const { user } = renderApp(
      backend(() =>
        connections([DIRECT], {
          skipped: 1,
          requested: {
            local_date: "2027-10-31",
            local_time: "02:30:00",
            departure: "2027-10-31T02:30:00+02:00",
            utc_offset: "+02:00",
            ambiguous_time: true,
          },
        }),
      ),
      { trainsEnabled: true },
    );
    await openTrains(user);
    await fillRoute(user);
    await user.click(screen.getByRole("button", { name: "Search connections" }));

    expect(await screen.findByText("Some results from the source could not be shown.")).toBeInTheDocument();
    expect(screen.getByText(/occurs twice that night/)).toBeInTheDocument();
  });

  it("shows the search in progress, then a temporary failure that can be searched again", async () => {
    let attempt = 0;
    const { user, calls } = renderApp(
      backend(() => {
        attempt += 1;
        return attempt === 1 ? apiError(503, "provider_unavailable", true) : connections([DIRECT]);
      }),
      { trainsEnabled: true },
    );
    await openTrains(user);
    await fillRoute(user);
    await user.click(screen.getByRole("button", { name: "Search connections" }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Please try again in a few minutes.");
    await user.click(within(alert).getByRole("button", { name: "Try again" }));

    expect(await screen.findByRole("region", { name: "Connections" })).toBeInTheDocument();
    expect(connectionCalls(calls)).toHaveLength(2);
  });

  it("shows a loading state while the backend answers", async () => {
    let answer: (response: Response) => void = () => undefined;
    const fake = fakeFetch((url) => {
      if (url.startsWith(CONNECTIONS_URL)) return new Promise<Response>((resolve) => (answer = resolve));
      return backend()(url);
    });
    const client = createApiClient({ getInitData: () => INIT_DATA, fetchImpl: fake.fetchImpl });
    render(
      <I18nProvider initialLanguage="en">
        <App webApp={fakeWebApp()} hasInitData client={client} now={() => NOW} trainsEnabled />
      </I18nProvider>,
    );
    const user = userEvent.setup();
    await openTrains(user);
    await fillRoute(user);
    await user.click(screen.getByRole("button", { name: "Search connections" }));

    expect(await screen.findByRole("status")).toHaveTextContent("Searching connections…");
    expect(screen.getByRole("button", { name: "Search connections" })).toBeDisabled();
    answer(connections([DIRECT]));
    expect(await screen.findByRole("region", { name: "Connections" })).toBeInTheDocument();
  });

  it.each([
    [() => apiError(429, "rate_limited", true), "Please wait a moment and try again."],
    [() => apiError(504, "provider_timeout", true), "Please try again in a few minutes."],
    [() => json(200, { source: "opentransportdata.swiss", connections: "none" }), "Please try again later."],
    [() => apiError(422, "invalid_station"), "A station can no longer be used. Please choose it again."],
  ])("explains an error without showing the backend's text (%#)", async (answer, text) => {
    const { user } = renderApp(backend(answer), { trainsEnabled: true });
    await openTrains(user);
    await fillRoute(user);
    await user.click(screen.getByRole("button", { name: "Search connections" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(text);
    expect(document.querySelectorAll(".connection")).toHaveLength(0);
  });

  it("a nonexistent spring time offers the backend's suggested time", async () => {
    const { user, calls } = renderApp(
      backend((url) =>
        url.includes("time=02%3A30")
          ? json(422, {
              error: {
                code: "nonexistent_local_time",
                message_key: "errors.nonexistent_local_time",
                retryable: false,
                suggested_local_time: "03:00",
              },
            })
          : connections([DIRECT]),
      ),
      { trainsEnabled: true },
    );
    await openTrains(user);
    await fillRoute(user);
    fireEvent.change(screen.getByLabelText("Departure time"), { target: { value: "02:30" } });
    await user.click(screen.getByRole("button", { name: "Search connections" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("This time does not exist in Switzerland");
    await user.click(screen.getByRole("button", { name: "Search from 03:00" }));

    expect(await screen.findByRole("region", { name: "Connections" })).toBeInTheDocument();
    expect(screen.getByLabelText("Departure time")).toHaveValue("03:00");
    expect(connectionCalls(calls).at(-1)!.url).toContain("time=03%3A00");
  });

  it("refuses the same station twice before asking the backend", async () => {
    const { user, calls } = renderApp(backend(), { trainsEnabled: true });
    await openTrains(user);
    await pickStation(user, "From", "Bern", "Bern");
    await pickStation(user, "To", "Bern", "Bern");

    expect(screen.getByText("Departure and arrival stations must be different.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Search connections" })).toBeDisabled();
    expect(connectionCalls(calls)).toHaveLength(0);
  });

  it("the station list says that it is not the search result yet", async () => {
    const { user } = renderApp(backend(), { trainsEnabled: true });
    await openTrains(user);
    await user.click(screen.getByRole("button", { name: /^To:/ }));
    expect(screen.queryByText(/These are stations, not connections/)).not.toBeInTheDocument();
    await user.type(screen.getByRole("searchbox"), "Bern");
    await screen.findByRole("button", { name: "Bern" });
    expect(screen.getByText(/^These are stations, not connections\./)).toBeInTheDocument();
  });

  it("swaps the stations", async () => {
    const { user } = renderApp(backend(), { trainsEnabled: true });
    await openTrains(user);
    await fillRoute(user);
    await user.click(screen.getByRole("button", { name: "Swap departure and arrival stations" }));

    expect(screen.getByRole("button", { name: "From: Bern" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "To: Zürich HB" })).toBeInTheDocument();
  });

  it("a station search that finds nothing says so; an outage can be retried", async () => {
    let fail = true;
    const { user } = renderApp(
      (url) => {
        if (url.startsWith("/api/v1/trains/stations") && fail) {
          fail = false;
          return apiError(503, "provider_unavailable", true);
        }
        return backend()(url);
      },
      { trainsEnabled: true },
    );
    await openTrains(user);
    await user.click(screen.getByRole("button", { name: /^From:/ }));
    await user.type(screen.getByRole("searchbox"), "Bern");
    const alert = await screen.findByRole("alert");
    await user.click(within(alert).getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("button", { name: "Bern" })).toBeInTheDocument();

    await user.clear(screen.getByRole("searchbox"));
    await user.type(screen.getByRole("searchbox"), "Xyz");
    expect(await screen.findByText("No station found. Try another spelling.")).toBeInTheDocument();
  });

  it("a session lost during the search shows the reopen screen", async () => {
    const { user } = renderApp(
      (url) => {
        if (url.startsWith(CONNECTIONS_URL)) return apiError(401, "unauthorized");
        return backend()(url);
      },
      { trainsEnabled: true },
    );
    await openTrains(user);
    await fillRoute(user);
    await user.click(screen.getByRole("button", { name: "Search connections" }));

    expect(await screen.findByText("Session expired")).toBeInTheDocument();
  });

  it("the date comes from the calendar, never a past day", async () => {
    const { user, calls } = renderApp(backend(), { trainsEnabled: true });
    await openTrains(user);
    await fillRoute(user);
    await user.click(screen.getByRole("button", { name: /^Departure date:/ }));
    expect(screen.getByRole("button", { name: "Sunday, 6 December 2026" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Thursday, 24 December 2026" }));
    await user.click(screen.getByRole("button", { name: "Search connections" }));

    await screen.findByRole("region", { name: "Connections" });
    expect(connectionCalls(calls)[0]!.url).toContain("date=2026-12-24");
  });

  it.each([
    ["fr", "Trains", "Votre trajet en train", "Rechercher des liaisons"],
    ["de", "Züge", "Ihre Zugreise", "Verbindungen suchen"],
    ["it", "Treni", "Il tuo viaggio in treno", "Cerca collegamenti"],
    ["ru", "Поезда", "Поездка на поезде", "Найти соединения"],
  ] as const)("is translated (%s)", async (language, tab, title, button) => {
    const { user } = renderApp(backend(undefined, language), { trainsEnabled: true, language });
    await user.click(await screen.findByRole("radio", { name: tab }));

    expect(await screen.findByRole("heading", { name: title })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: button })).toBeInTheDocument();
  });

  it("Telegram's back button closes the station picker", async () => {
    const webApp = fakeWebApp();
    const fake = fakeFetch(backend());
    const client = createApiClient({ getInitData: () => INIT_DATA, fetchImpl: fake.fetchImpl });
    render(
      <I18nProvider initialLanguage="en">
        <App webApp={webApp} hasInitData client={client} now={() => NOW} trainsEnabled />
      </I18nProvider>,
    );
    const user = userEvent.setup();
    await openTrains(user);
    await user.click(screen.getByRole("button", { name: /^From:/ }));
    await screen.findByRole("searchbox");

    const onClick = vi.mocked(webApp.BackButton!.onClick);
    const close = onClick.mock.calls.at(-1)![0];
    await waitFor(() => expect(webApp.BackButton!.show).toHaveBeenCalled());
    close();

    expect(await screen.findByRole("heading", { name: "Your train journey" })).toBeInTheDocument();
  });
});

describe("train search switched off by the backend", () => {
  const OFF = () => apiError(503, "service_unavailable", false);

  it("a 503 with retryable: false says the search is off and offers no retry", async () => {
    const { user, calls } = renderApp(backend(OFF), { trainsEnabled: true });
    await openTrains(user);
    await fillRoute(user);
    await user.click(screen.getByRole("button", { name: "Search connections" }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Train search is switched off at the moment.");
    expect(within(alert).queryByRole("button")).not.toBeInTheDocument();
    expect(alert).not.toHaveTextContent("Please try again in a few minutes.");
    expect(connectionCalls(calls)).toHaveLength(1);
  });

  it("a temporary 503 with retryable: true keeps the retry", async () => {
    const { user } = renderApp(backend(() => apiError(503, "provider_unavailable", true)), { trainsEnabled: true });
    await openTrains(user);
    await fillRoute(user);
    await user.click(screen.getByRole("button", { name: "Search connections" }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Please try again in a few minutes.");
    expect(within(alert).getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });

  it("the station picker shows the same state without a retry", async () => {
    const { user } = renderApp(
      (url) => (url.startsWith("/api/v1/trains/stations") ? OFF() : backend()(url)),
      { trainsEnabled: true },
    );
    await openTrains(user);
    await user.click(screen.getByRole("button", { name: /^From:/ }));
    await user.type(screen.getByRole("searchbox"), "Bern");

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Train search is switched off at the moment.");
    expect(within(alert).queryByRole("button")).not.toBeInTheDocument();
  });
});

describe("the backend's retryable decides the retry", () => {
  const UNUSABLE = () => apiError(502, "provider_error", false);

  it("a 502 with retryable: false offers no retry and is not shown as switched off", async () => {
    const { user, calls } = renderApp(backend(UNUSABLE), { trainsEnabled: true });
    await openTrains(user);
    await fillRoute(user);
    await user.click(screen.getByRole("button", { name: "Search connections" }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Please try again in a few minutes.");
    expect(alert).not.toHaveTextContent("Train search is switched off at the moment.");
    expect(within(alert).queryByRole("button")).not.toBeInTheDocument();
    expect(connectionCalls(calls)).toHaveLength(1);
    // The form stays usable: a new search can be started.
    expect(screen.getByRole("button", { name: "Search connections" })).toBeEnabled();
  });

  it("a 502 with retryable: true keeps the retry", async () => {
    let attempt = 0;
    const { user, calls } = renderApp(
      backend(() => {
        attempt += 1;
        return attempt === 1 ? apiError(502, "provider_error", true) : connections([DIRECT]);
      }),
      { trainsEnabled: true },
    );
    await openTrains(user);
    await fillRoute(user);
    await user.click(screen.getByRole("button", { name: "Search connections" }));

    const alert = await screen.findByRole("alert");
    await user.click(within(alert).getByRole("button", { name: "Try again" }));

    expect(await screen.findByRole("region", { name: "Connections" })).toBeInTheDocument();
    expect(connectionCalls(calls)).toHaveLength(2);
  });

  it("validation errors keep no retry", async () => {
    const { user } = renderApp(backend(() => apiError(422, "same_station")), { trainsEnabled: true });
    await openTrains(user);
    await fillRoute(user);
    await user.click(screen.getByRole("button", { name: "Search connections" }));

    const alert = await screen.findByRole("alert");
    expect(within(alert).queryByRole("button", { name: "Try again" })).not.toBeInTheDocument();
  });

  it.each([
    ["retryable: false", UNUSABLE, false],
    ["retryable: true", () => apiError(502, "provider_error", true), true],
  ] as const)("the station picker after a 502 with %s", async (_name, answer, retry) => {
    const { user } = renderApp(
      (url) => (url.startsWith("/api/v1/trains/stations") ? answer() : backend()(url)),
      { trainsEnabled: true },
    );
    await openTrains(user);
    await user.click(screen.getByRole("button", { name: /^From:/ }));
    await user.type(screen.getByRole("searchbox"), "Bern");

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Please try again in a few minutes.");
    expect(alert).not.toHaveTextContent("Train search is switched off at the moment.");
    expect(within(alert).queryAllByRole("button", { name: "Try again" })).toHaveLength(retry ? 1 : 0);
  });
});

describe("subtitle by mode", () => {
  it("flights keep the existing subtitle; trains have their own", async () => {
    const { user } = renderApp(backend(), { trainsEnabled: true });
    expect(await screen.findByText("Flights from and to Switzerland")).toBeInTheDocument();

    await openTrains(user);
    expect(screen.getByText("Train connections and timetables")).toBeInTheDocument();
    expect(screen.queryByText("Flights from and to Switzerland")).not.toBeInTheDocument();

    await user.click(screen.getByRole("radio", { name: "Flights" }));
    expect(screen.getByText("Flights from and to Switzerland")).toBeInTheDocument();
  });

  it("with the train search off the subtitle is unchanged", async () => {
    renderApp(backend());
    expect(await screen.findByText("Flights from and to Switzerland")).toBeInTheDocument();
    expect(screen.queryByText("Train connections and timetables")).not.toBeInTheDocument();
  });

  it.each([
    ["fr", "Trains", "Vols au départ et à destination de la Suisse", "Liaisons et horaires des trains"],
    ["de", "Züge", "Flüge von und in die Schweiz", "Zugverbindungen und Fahrpläne"],
    ["it", "Treni", "Voli da e per la Svizzera", "Collegamenti e orari dei treni"],
    ["ru", "Поезда", "Авиаперелёты из Швейцарии и в Швейцарию", "Соединения и расписание поездов"],
  ] as const)("is translated (%s)", async (language, tab, flights, trains) => {
    const { user } = renderApp(backend(undefined, language), { trainsEnabled: true, language });
    expect(await screen.findByText(flights)).toBeInTheDocument();
    await user.click(await screen.findByRole("radio", { name: tab }));
    expect(await screen.findByText(trains)).toBeInTheDocument();
  });
});

describe("photo of the current tab", () => {
  function photos(): string {
    return [...document.querySelectorAll(".photo-hero img")].map((img) => img.getAttribute("src") ?? "").join(" ");
  }

  it("with the train search off only the aircraft photo is ever requested", async () => {
    renderApp(backend(), { trainsEnabled: false });
    await screen.findByRole("heading", { name: "Your trip" });
    expect(photos()).toMatch(/hero-flight/);
    expect(photos()).not.toMatch(/hero-train/);
  });

  it("puts the tab switch first in the search card and follows it with the photo", async () => {
    const { user } = renderApp(backend(), { trainsEnabled: true });
    const flightCard = (await screen.findByRole("heading", { name: "Your trip" })).closest(".route-card");
    expect(within(flightCard as HTMLElement).getByRole("radiogroup", { name: "Search for" })).toBeInTheDocument();
    expect(photos()).not.toMatch(/hero-train/);

    await openTrains(user);
    const trainCard = screen.getByRole("heading", { name: "Your train journey" }).closest(".route-card");
    expect(within(trainCard as HTMLElement).getByRole("radiogroup", { name: "Search for" })).toBeInTheDocument();
    const train = [...document.querySelectorAll<HTMLImageElement>(".photo-hero img")].find((img) =>
      /hero-train/.test(img.getAttribute("src") ?? ""),
    );
    fireEvent.load(train as HTMLImageElement);
    expect(document.querySelector(".photo-hero")).toHaveClass("photo-hero--show-trains");
    expect(document.querySelector(".app")).toHaveAttribute("data-mode", "trains");
  });

  it("leaves the full-screen pickers and the settings with a plain header", async () => {
    const { user } = renderApp(backend(), { trainsEnabled: true });
    await user.click(await screen.findByRole("button", { name: /^To:/ }));
    expect(document.querySelector(".photo-hero")).toBeNull();
    expect(document.querySelector(".app")).not.toHaveClass("app--photo");
    // The app's name stays the page's heading in every layout.
    expect(screen.getByRole("heading", { level: 1, name: "Travel Assistant" })).toBeInTheDocument();
  });
});

describe("SBB link", () => {
  async function searchWith(webApp: TelegramWebApp) {
    const fake = fakeFetch(backend());
    const client = createApiClient({ getInitData: () => INIT_DATA, fetchImpl: fake.fetchImpl });
    render(
      <I18nProvider initialLanguage="en">
        <App webApp={webApp} hasInitData client={client} now={() => NOW} trainsEnabled />
      </I18nProvider>,
    );
    const user = userEvent.setup();
    await openTrains(user);
    await fillRoute(user);
    await user.click(screen.getByRole("button", { name: "Search connections" }));
    await screen.findByRole("region", { name: "Connections" });
    return { user, calls: fake.calls };
  }

  it("shows the button only on connections with a link and hands exactly that link to Telegram", async () => {
    const webApp = { ...fakeWebApp(), openLink: vi.fn() };
    const { user, calls } = await searchWith(webApp);

    const cards = document.querySelectorAll(".connection");
    expect(cards).toHaveLength(2);
    expect(within(cards[0] as HTMLElement).getByRole("button", { name: "Open in SBB" })).toBeInTheDocument();
    expect(within(cards[1] as HTMLElement).queryByRole("button", { name: "Open in SBB" })).not.toBeInTheDocument();

    const before = calls.length;
    await user.click(screen.getByRole("button", { name: "Open in SBB" }));

    expect(webApp.openLink).toHaveBeenCalledTimes(1);
    expect(webApp.openLink).toHaveBeenCalledWith(DIRECT.sbb_url);
    // The app neither builds the link nor requests anything itself.
    expect(calls.length).toBe(before);
    expect(document.querySelectorAll("a[href]")).toHaveLength(0);
  });

  it("without Telegram's openLink nothing is opened and nothing breaks", async () => {
    const webApp = fakeWebApp();
    const { user } = await searchWith(webApp);

    await user.click(screen.getByRole("button", { name: "Open in SBB" }));

    expect(screen.getByRole("region", { name: "Connections" })).toBeInTheDocument();
  });
});

describe("OpenData attribution", () => {
  it.each(["en", "fr", "de", "it", "ru"] as const)(
    "%s: the source note starts with the exact English phrase the terms require",
    (language) => {
      expect(MESSAGES[language]["trains.source"].startsWith("Using data from opentransportdata.swiss. ")).toBe(true);
    },
  );
});

describe("the date label of the train form", () => {
  it.each([
    ["en", "Departure date"],
    ["fr", "Date de départ"],
    ["de", "Abfahrtsdatum"],
    ["it", "Data di partenza"],
    ["ru", "Дата отправления"],
  ] as const)("%s: a train departs, it does not take off", async (language, label) => {
    const { user } = renderApp(backend(undefined, language), { trainsEnabled: true, language });
    await user.click(await screen.findByRole("radio", { name: MESSAGES[language]["mode.trains"] }));
    await user.click(await screen.findByRole("button", { name: new RegExp(`^${label}:`) }));
    expect(screen.getByRole("dialog", { name: label })).toBeInTheDocument();
  });
});
