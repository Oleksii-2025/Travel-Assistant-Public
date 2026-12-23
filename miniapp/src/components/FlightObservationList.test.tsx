/**
 * The observations list, and the search screen with observations on.
 */
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import type { ApiClient } from "../api/client";
import type { FlightObservations } from "../api/types";
import { initialSearchState, type SearchForm, type SearchState } from "../features/flights/searchForm";
import { I18nProvider } from "../i18n/i18n";
import { LANGUAGES, MESSAGES, type Language } from "../i18n/messages";
import { PAR, SWISS_DEPARTURES, ZRH } from "../test/fakeBackend";
import { INBOUND, OUTBOUND, ROUND_TRIP } from "../test/observations";
import { FlightObservationList } from "./FlightObservationList";
import { FlightSearchScreen } from "./FlightSearchScreen";

const ONE_WAY: FlightObservations = {
  ...ROUND_TRIP,
  trip_type: "one_way",
  return_date: null,
  observations: [{ ...ROUND_TRIP.observations[0]!, amount: "182", inbound: null, baggage: "included" }],
};

function show(result: FlightObservations, language: Language = "en") {
  return render(
    <I18nProvider initialLanguage={language}>
      <FlightObservationList result={result} />
    </I18nProvider>,
  );
}

describe("FlightObservationList", () => {
  it.each(["no_data", "stale"] as const)("%s: points to the Aviasales button only when it is there", (status) => {
    const list = (linkAbove: boolean) => (
      <I18nProvider initialLanguage="en">
        <FlightObservationList
          result={{ ...ONE_WAY, status, observations: [] }}
          route="Zurich Airport (ZRH) → Paris (PAR)"
          linkAbove={linkAbove}
        />
      </I18nProvider>
    );
    const { rerender } = render(list(false));
    expect(screen.getByText("Zurich Airport (ZRH) → Paris (PAR)")).toBeInTheDocument();
    expect(screen.queryByText(MESSAGES.en["flights.direct.hint"])).toBeNull();
    rerender(list(true));
    expect(screen.getByText(MESSAGES.en["flights.direct.hint"])).toBeInTheDocument();
  });

  it("a round trip: one total for the whole trip, both directions", () => {
    show(ROUND_TRIP);
    expect(screen.getByText("≈ CHF 431.50 for the whole round trip")).toBeInTheDocument();
    expect(document.querySelectorAll(".flight-estimate__amount")).toHaveLength(1);
    expect(screen.getByRole("heading", { name: "Outbound" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Return" })).toBeInTheDocument();
    expect(screen.getByText("observed 2 h ago · the price may have changed")).toBeInTheDocument();
  });

  it("shows at most 10 observations, the first ones as sent", () => {
    const [item] = ROUND_TRIP.observations;
    show({ ...ROUND_TRIP, observations: Array.from({ length: 12 }, (_, n) => ({ ...item!, amount: `${100 + n}` })) });
    const amounts = [...document.querySelectorAll(".flight-estimate__amount")].map((node) => node.textContent);
    expect(amounts).toHaveLength(10);
    expect(amounts[0]).toContain("100.00");
    expect(amounts[9]).toContain("109.00");
  });

  it.each(LANGUAGES)("%s: no promise that the times are local to the airport", (language) => {
    const text = MESSAGES[language]["flights.observations.local_times"];
    expect(text).toContain("UTC");
    expect(text).not.toMatch(/\blocal|locale|locali|Ortszeit|местн/i);
  });

  it("times as sent, with the offset sent", () => {
    show(ROUND_TRIP);
    expect(screen.getByText(/LX 1630 · ZRH 06:30 \(UTC\+1\) → LIN 07:25 \(UTC\+1\)/)).toBeInTheDocument();
    expect(screen.getByText(/LX 325 · LHR 18:00 \(UTC\) → ZRH 20:40 \(UTC\+1\)/)).toBeInTheDocument();
    expect(screen.getByText("Times are shown as the source sent them, with their UTC offset.")).toBeInTheDocument();
  });

  it("changes, a change of airport and an unknown flight number", () => {
    show(ROUND_TRIP);
    expect(screen.getByText("4 h 0 min · 1 change")).toBeInTheDocument();
    expect(screen.getByText("1 h 40 min · Direct")).toBeInTheDocument();
    expect(screen.getByText("Change at LIN, 1 h 20 min")).toBeInTheDocument();
    expect(screen.getByText("Change of airport: LIN → BGY. Allow time to get there.")).toBeInTheDocument();
    expect(screen.getByText(/flight number not specified · BGY 08:45/)).toBeInTheDocument();
  });

  it("baggage: not specified, never 'no baggage'; included only as sent", () => {
    show(ROUND_TRIP);
    expect(screen.getByText("Baggage: not specified")).toBeInTheDocument();
    show(ONE_WAY);
    expect(screen.getByText("Baggage: included, according to the source")).toBeInTheDocument();
  });

  it("one way: no return, a plain approximate amount", () => {
    show(ONE_WAY);
    expect(screen.queryByRole("heading", { name: "Return" })).not.toBeInTheDocument();
    expect(screen.getByText("≈ CHF 182.00")).toBeInTheDocument();
  });

  it("amounts hidden by the policy: no amount, one note", () => {
    const item = ROUND_TRIP.observations[0]!;
    show({
      ...ROUND_TRIP,
      amounts_shown: false,
      observations: [{ ...item, amount: null, freshness: null, observed_at: null, observed_hours_ago: null }],
    });
    expect(document.querySelector(".flight-estimate__amount")).toBeNull();
    expect(screen.getByText("Amounts are not shown yet.")).toBeInTheDocument();
    expect(screen.queryByText(/CHF/)).not.toBeInTheDocument();
  });

  it.each([
    ["no_data", "No suitable cached observations were found for this search."],
    ["stale", "Only observations older than 3 days were found, so none is shown."],
  ] as const)("%s says so and lists nothing", (status, text) => {
    show({ ...ROUND_TRIP, status, observations: [] });
    expect(screen.getByText(new RegExp(text.replace(/[.]/g, "\\.")))).toBeInTheDocument();
    expect(screen.queryByRole("listitem")).not.toBeInTheDocument();
    expect(screen.queryByRole("note")).not.toBeInTheDocument();
  });

  it.each(LANGUAGES)("%s: every text exists and no key is shown", (language) => {
    const { container } = show(ROUND_TRIP, language);
    expect(container.textContent).not.toMatch(/flights\.observations\./);
    for (const key of Object.keys(MESSAGES.en).filter((name) => name.startsWith("flights.observations."))) {
      expect(MESSAGES[language][key as keyof typeof MESSAGES.en], `${language} ${key}`).toBeTruthy();
    }
  });
});

function state(changes: Partial<SearchForm>): SearchState {
  const initial = initialSearchState();
  return {
    ...initial,
    form: { ...initial.form, swissAirport: ZRH, otherPlace: PAR, departureDate: "2027-01-23", ...changes },
  };
}

function screenWith(search: SearchState, observationsEnabled: boolean) {
  const getFlightEstimates = vi.fn(() => new Promise(() => undefined));
  const getFlightObservations = vi.fn(() => new Promise(() => undefined));
  const client = { getFlightEstimates, getFlightObservations } as unknown as ApiClient;
  const onObservations = vi.fn();
  const onResults = vi.fn();
  render(
    <I18nProvider initialLanguage="en">
      <FlightSearchScreen
        search={search}
        dispatch={vi.fn()}
        today="2026-12-21"
        swissList={{ status: "ready", airports: [...SWISS_DEPARTURES] }}
        client={client}
        onRetrySwissList={vi.fn()}
        onSessionError={vi.fn()}
        flightsEnabled
        results={{ status: "idle" }}
        onResults={onResults}
        observationsEnabled={observationsEnabled}
        observations={{ status: "idle" }}
        onObservations={onObservations}
      />
    </I18nProvider>,
  );
  return { getFlightEstimates, getFlightObservations, onObservations, user: userEvent.setup() };
}

describe("FlightSearchScreen with observations on", () => {
  it("a round trip searches observations, never estimates", async () => {
    const { getFlightEstimates, getFlightObservations, onObservations, user } = screenWith(
      state({ tripType: "round_trip", returnDate: "2027-01-24" }),
      true,
    );
    expect(screen.queryByText(/Return-trip search is not available/)).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Search flights" }));
    expect(getFlightEstimates).not.toHaveBeenCalled();
    expect(getFlightObservations).toHaveBeenCalledTimes(1);
    expect(getFlightObservations.mock.calls[0]).toEqual([
      { origin: "ZRH", destination: "PAR", depart_date: "2027-01-23", return_date: "2027-01-24" },
      expect.any(AbortSignal),
    ]);
    expect(onObservations).toHaveBeenCalledWith(expect.objectContaining({ status: "loading" }));
  });

  it("Business keeps its note and asks nothing", async () => {
    const { getFlightObservations, user } = screenWith(state({ cabin: "business" }), true);
    expect(screen.getByText(/not available for Business class yet/)).toBeInTheDocument();
    const button = screen.getByRole("button", { name: "Search flights" });
    expect(button).toBeDisabled();
    await user.click(button);
    expect(getFlightObservations).not.toHaveBeenCalled();
  });

  it("off: the estimates search is unchanged", async () => {
    const { getFlightEstimates, getFlightObservations, user } = screenWith(state({}), false);
    await user.click(screen.getByRole("button", { name: "Search flights" }));
    expect(getFlightEstimates).toHaveBeenCalledTimes(1);
    expect(getFlightObservations).not.toHaveBeenCalled();
  });

  it("shows the list of a finished search", () => {
    const initial = state({ tripType: "round_trip", returnDate: "2027-01-24" });
    const client = {} as ApiClient;
    render(
      <I18nProvider initialLanguage="en">
        <FlightSearchScreen
          search={initial}
          dispatch={vi.fn()}
          today="2026-12-21"
          swissList={{ status: "ready", airports: [...SWISS_DEPARTURES] }}
          client={client}
          onRetrySwissList={vi.fn()}
          onSessionError={vi.fn()}
          flightsEnabled
          observationsEnabled
          observations={{
            status: "done",
            query: { origin: "ZRH", destination: "PAR", depart_date: "2027-01-23", return_date: "2027-01-24" },
            result: ROUND_TRIP,
          }}
          onObservations={vi.fn()}
        />
      </I18nProvider>,
    );
    const list = screen.getByRole("region", { name: "Cached flight observations" });
    expect(within(list).getByText("≈ CHF 431.50 for the whole round trip")).toBeInTheDocument();
    expect(OUTBOUND.legs).toHaveLength(2);
    expect(INBOUND.legs).toHaveLength(1);
  });
});
