/**
 * A search is offered only if its build switch is on AND the backend says it
 * can answer (`flights_available`, `trains_available` of GET /api/v1/me). If /me could not
 * be read, the build switch decides.
 */
import { render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { createApiClient } from "./api/client";
import { App } from "./App";
import { I18nProvider } from "./i18n/i18n";
import { MESSAGES } from "./i18n/messages";
import { INIT_DATA, SWISS_DEPARTURES, apiError, fakeFetch, json, places, session } from "./test/fakeBackend";

const ME = { language: "en", home_airport: null, home_airport_place: null, partner_links_available: false };

async function open(onMe: () => Response, flightsEnabled = true, trainsEnabled = true) {
  const { fetchImpl } = fakeFetch((url) => {
    if (url.startsWith("/api/v1/auth")) return session();
    if (url.startsWith("/api/v1/me")) return onMe();
    if (url === "/api/v1/places/swiss-departures") return places(...SWISS_DEPARTURES);
    return apiError(404, "not_found");
  });
  render(
    <I18nProvider initialLanguage="en">
      <App
        webApp={null}
        hasInitData
        client={createApiClient({ getInitData: () => INIT_DATA, fetchImpl })}
        flightsEnabled={flightsEnabled}
        trainsEnabled={trainsEnabled}
      />
    </I18nProvider>,
  );
  await waitFor(() => expect(screen.getByRole("button", { name: /^From:/ })).toBeEnabled());
  return {
    // The note under the disabled search button is there only while the search is off.
    flights: screen.queryByText(MESSAGES.en["route.search_soon"]) === null,
    trains: screen.queryByRole("radio", { name: "Trains" }) !== null,
  };
}

describe("search availability", () => {
  it.each([true, false])("flights: %s from the backend", async (available) => {
    const shown = await open(() => json(200, { ...ME, flights_available: available, trains_available: true }));
    expect(shown).toEqual({ flights: available, trains: true });
  });

  it.each([true, false])("trains: %s from the backend", async (available) => {
    const shown = await open(() => json(200, { ...ME, flights_available: true, trains_available: available }));
    expect(shown).toEqual({ flights: true, trains: available });
  });

  it("fields missing or not exactly true: not offered", async () => {
    expect(await open(() => json(200, { ...ME, trains_available: "true" }))).toEqual({ flights: false, trains: false });
  });

  it("the backend cannot switch on what the build left off", async () => {
    const all = () => json(200, { ...ME, flights_available: true, trains_available: true });
    expect(await open(all, false, false)).toEqual({ flights: false, trains: false });
  });

  it("/me unreadable: the build switches decide", async () => {
    expect(await open(() => apiError(503, "service_unavailable", true))).toEqual({ flights: true, trains: true });
  });
});

