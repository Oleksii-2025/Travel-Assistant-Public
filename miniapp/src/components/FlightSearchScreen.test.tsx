/**
 * The flight search screen on its own, for form states the app's calendar
 * cannot produce any more (a day that has passed since it was chosen).
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import type { ApiClient } from "../api/client";
import { initialSearchState, type SearchState } from "../features/flights/searchForm";
import { I18nProvider } from "../i18n/i18n";
import { PAR, SWISS_DEPARTURES, ZRH } from "../test/fakeBackend";
import { FlightSearchScreen } from "./FlightSearchScreen";

function state(departureDate: string): SearchState {
  const initial = initialSearchState();
  return { ...initial, form: { ...initial.form, swissAirport: ZRH, otherPlace: PAR, departureDate } };
}

function show(search: SearchState) {
  const getFlightEstimates = vi.fn();
  const client = { getFlightEstimates } as unknown as ApiClient;
  render(
    <I18nProvider initialLanguage="en">
      <FlightSearchScreen
        search={search}
        dispatch={vi.fn()}
        today="2026-12-07"
        swissList={{ status: "ready", airports: [...SWISS_DEPARTURES] }}
        client={client}
        onRetrySwissList={vi.fn()}
        onSessionError={vi.fn()}
        flightsEnabled
        results={{ status: "idle" }}
        onResults={vi.fn()}
      />
    </I18nProvider>,
  );
  return { getFlightEstimates, user: userEvent.setup() };
}

describe("FlightSearchScreen with flight estimates on", () => {
  it("a departure day in the past: the date error, a disabled button, no request", async () => {
    const { getFlightEstimates, user } = show(state("2026-12-06"));
    expect(screen.getByText("This date is in the past. Please choose another date.")).toBeInTheDocument();
    const button = screen.getByRole("button", { name: "Search flights" });
    expect(button).toBeDisabled();
    await user.click(button);
    expect(getFlightEstimates).not.toHaveBeenCalled();
  });

  it("the same form with today's date can search", () => {
    show(state("2026-12-07"));
    expect(screen.getByRole("button", { name: "Search flights" })).toBeEnabled();
  });
});
