/** After a successful search the page scrolls to the results, in both tabs. */
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createApiClient } from "./api/client";
import type { FlightEstimatesRequest } from "./api/types";
import { App } from "./App";
import { I18nProvider } from "./i18n/i18n";
import {
  BERN,
  DIRECT,
  INIT_DATA,
  PAR,
  SWISS_DEPARTURES,
  ZURICH_HB,
  ZRH,
  apiError,
  connections,
  fakeFetch,
  flightEstimates,
  hiddenDay,
  me,
  partnerLink,
  places,
  session,
  stations,
} from "./test/fakeBackend";

/** 7 December 2026, 11:00 in Zurich. */
const NOW = Date.parse("2026-12-07T10:00:00Z");
const SMOOTH = { behavior: "smooth", block: "start" };
type User = ReturnType<typeof userEvent.setup>;

/** The text of the element at the time it was scrolled to, and the options. */
const scrolled = vi.fn<(text: string, options: unknown) => void>();
const original = Object.getOwnPropertyDescriptor(Element.prototype, "scrollIntoView");

beforeEach(() => {
  scrolled.mockClear();
  Element.prototype.scrollIntoView = function (this: Element, options) {
    scrolled(this.textContent ?? "", options);
  };
});
afterEach(() => {
  vi.unstubAllGlobals();
  if (original) Object.defineProperty(Element.prototype, "scrollIntoView", original);
  else Reflect.deleteProperty(Element.prototype, "scrollIntoView");
});

function found(init: RequestInit): Response {
  const day = (JSON.parse(String(init.body)) as FlightEstimatesRequest).selected_date;
  return flightEstimates({ selected_date: day, amounts_shown: false, selected: hiddenDay(day), other_dates: [] });
}

type Answers = { flights?: (init: RequestInit) => Response; trains?: () => Response; link?: () => Response | Promise<Response> };

function open({ flights = found, trains = () => connections([DIRECT]), link = () => partnerLink() }: Answers = {}): User {
  const { fetchImpl } = fakeFetch((url, init) => {
    const q = new URL(url, "https://app.example.test").searchParams.get("q") ?? "";
    if (url.startsWith("/api/v1/auth")) return session();
    if (url.startsWith("/api/v1/me")) return me("en", ZRH);
    if (url === "/api/v1/places/swiss-departures") return places(...SWISS_DEPARTURES);
    if (url.startsWith("/api/v1/places")) return places(PAR);
    if (url.startsWith("/api/v1/flights/estimates")) return flights(init);
    if (url.startsWith("/api/v1/flights/partner-link")) return link();
    if (url.startsWith("/api/v1/trains/stations")) return stations(q.startsWith("Z") ? ZURICH_HB : BERN);
    if (url.startsWith("/api/v1/trains/connections")) return trains();
    return apiError(404, "not_found");
  });
  const client = createApiClient({
    getInitData: () => INIT_DATA,
    fetchImpl,
    linkOrigin: "https://app.example.test",
  });
  render(
    <I18nProvider initialLanguage="en">
      <App webApp={null} hasInitData client={client} now={() => NOW} flightsEnabled trainsEnabled partnerLinksEnabled />
    </I18nProvider>,
  );
  return userEvent.setup();
}

async function fillFlights(user: User) {
  // The first render of the file: more than the default second on a busy machine.
  await waitFor(() => expect(screen.getByRole("button", { name: /^From: Zurich/ })).toBeEnabled(), { timeout: 4_000 });
  await user.click(screen.getByRole("button", { name: /^To:/ }));
  await user.type(screen.getByRole("searchbox"), "Paris");
  await user.click(await screen.findByRole("button", { name: /^Paris\s*City/ }));
  await user.click(screen.getByRole("button", { name: /^Departure date/ }));
  await user.click(screen.getByRole("button", { name: "Thursday, 10 December 2026" }));
}

async function fillTrains(user: User) {
  await user.click(await screen.findByRole("radio", { name: "Trains" }));
  for (const [field, name] of [["From", "Zürich HB"], ["To", "Bern"]] as const) {
    await user.click(screen.getByRole("button", { name: new RegExp(`^${field}:`) }));
    await user.type(screen.getByRole("searchbox"), name);
    await user.click(await screen.findByRole("button", { name }));
  }
}

const TABS = [
  { tab: "Flights", other: "Trains", fill: fillFlights, button: "Search flights", heading: "Cached observations", fail: { flights: () => apiError(503, "provider_unavailable", true) } },
  { tab: "Trains", other: "Flights", fill: fillTrains, button: "Search connections", heading: "Connections", fail: { trains: () => apiError(503, "provider_unavailable", true) } },
] as const;

describe.each(TABS)("$tab", ({ tab, other, fill, button, heading, fail }) => {
  it("scrolls smoothly to the results once per search", async () => {
    const user = open();
    await fill(user);
    expect(scrolled).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: button }));
    await screen.findByRole("heading", { name: heading });
    expect(scrolled).toHaveBeenCalledExactlyOnceWith(expect.stringMatching(new RegExp(`^${heading}`)), SMOOTH);

    await user.click(screen.getByRole("button", { name: button }));
    await waitFor(() => expect(scrolled).toHaveBeenCalledTimes(2));
  });

  it("does not scroll on an error", async () => {
    const user = open(fail);
    await fill(user);
    await user.click(screen.getByRole("button", { name: button }));
    await screen.findByRole("alert");
    expect(scrolled).not.toHaveBeenCalled();
  });

  it("does not animate when the system asks for reduced motion", async () => {
    vi.stubGlobal("matchMedia", (query: string) => ({ matches: query === "(prefers-reduced-motion: reduce)" }));
    const user = open();
    await fill(user);
    await user.click(screen.getByRole("button", { name: button }));
    await screen.findByRole("heading", { name: heading });
    expect(scrolled).toHaveBeenCalledExactlyOnceWith(expect.any(String), { behavior: "auto", block: "start" });
  });

  it("does not scroll again for another language or when the tab is opened again", async () => {
    const user = open();
    await fill(user);
    await user.click(screen.getByRole("button", { name: button }));
    await screen.findByRole("heading", { name: heading });
    await user.click(screen.getByRole("radio", { name: other }));
    await user.click(screen.getByRole("radio", { name: tab }));
    await screen.findByRole("heading", { name: heading });
    await user.click(screen.getByRole("button", { name: "DE" }));
    expect(await screen.findByRole("radio", { name: "Züge" })).toBeInTheDocument();
    expect(scrolled).toHaveBeenCalledTimes(1);
  });
});

describe("Flights with the Aviasales link", () => {
  it("a link that comes after the estimates does not scroll a second time", async () => {
    let answer: (response: Response) => void = () => undefined;
    const user = open({ link: () => new Promise<Response>((resolve) => { answer = resolve; }) });
    await fillFlights(user);
    await user.click(screen.getByRole("button", { name: "Search flights" }));
    await screen.findByRole("heading", { name: "Cached observations" });
    answer(partnerLink());
    await screen.findByRole("button", { name: "Open on Aviasales" });
    expect(scrolled).toHaveBeenCalledTimes(1);
  });

  it("Business: scrolls to the link, the only result of that search", async () => {
    const user = open();
    await fillFlights(user);
    await user.click(screen.getByRole("button", { name: /^Passengers and class/ }));
    await user.click(screen.getByRole("radio", { name: "Business" }));
    await user.click(screen.getByRole("button", { name: "Done" }));
    await user.click(screen.getByRole("button", { name: "Search flights" }));
    await screen.findByRole("button", { name: "Open on Aviasales" });
    expect(scrolled).toHaveBeenCalledExactlyOnceWith(expect.stringMatching(/^Open on Aviasales/), SMOOTH);
  });
});
