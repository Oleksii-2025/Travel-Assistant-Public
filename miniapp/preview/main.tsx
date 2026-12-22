/** Not part of the build: */
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";

import { App } from "../src/App";
import { createApiClient } from "../src/api/client";
import type { FlightEstimatesRequest, Place, TrainConnection } from "../src/api/types";
import { I18nProvider, normalizeLanguage } from "../src/i18n/i18n";
import { DEFAULT_LANGUAGE } from "../src/i18n/messages";
import "../src/styles.css";
import type { TelegramWebApp } from "../src/telegram/webapp";
import {
  BERN,
  CDG,
  DIRECT,
  GVA,
  INIT_DATA,
  OLTEN,
  ORY,
  PAR,
  SWISS_DEPARTURES,
  VIA_OLTEN,
  ZURICH_HB,
  apiError,
  connections,
  flightEstimates,
  hiddenDay,
  json,
  places,
  session,
  stations,
} from "../src/test/fakeBackend";

const options = new URLSearchParams(window.location.search);
const flights = options.get("flights") !== "off";
const trains = options.get("trains") !== "off";
const language = normalizeLanguage(options.get("lang")) ?? DEFAULT_LANGUAGE;

const PLACES: readonly Place[] = [PAR, CDG, ORY, ...SWISS_DEPARTURES];
const STATIONS = [BERN, ZURICH_HB, OLTEN];
let saved: { language: string; airport: Place | null } = { language, airport: GVA };

function dayAfter(day: string, days: number): string {
  return new Date(Date.parse(`${day}T12:00:00Z`) + days * 86_400_000).toISOString().slice(0, 10);
}

/** Zurich's UTC offset on that day, e.g. "+01:00". */
function offsetOn(day: string): string {
  const parts = new Intl.DateTimeFormat("en", { timeZone: "Europe/Zurich", timeZoneName: "longOffset" });
  const name = parts.formatToParts(new Date(`${day}T12:00:00Z`)).find((part) => part.type === "timeZoneName");
  return name?.value.replace("GMT", "") ?? "+01:00";
}

function connectionsFrom(day: string, time: string): TrainConnection[] {
  const shift = Date.parse(`${day}T${time}Z`) - Date.parse("2026-12-07T13:00:00Z");
  const offset = offsetOn(day);
  const moved = JSON.stringify([DIRECT, VIA_OLTEN])
    .replace(/(2026-12-0\dT\d\d:\d\d:\d\d)\+01:00/g, (_all, local: string) =>
      new Date(Date.parse(`${local}Z`) + shift).toISOString().slice(0, 19) + offset,
    )
    .replaceAll('"2026-12-08"', `"${dayAfter(day, 1)}"`)
    .replaceAll('"2026-12-07"', `"${day}"`);
  return (JSON.parse(moved) as TrainConnection[]).map((item) => ({ ...item, sbb_url: null }));
}

function profile() {
  return json(200, {
    language: saved.language,
    home_airport: saved.airport?.code ?? null,
    home_airport_place: saved.airport,
    partner_links_available: false,
    flights_available: flights,
    trains_available: trains,
  });
}

function answer(url: string, init: RequestInit): Response {
  const { pathname, searchParams } = new URL(url, window.location.origin);
  const q = (searchParams.get("q") ?? "").toLowerCase();
  const body = typeof init.body === "string" ? (JSON.parse(init.body) as Record<string, unknown>) : {};
  if (pathname === "/api/v1/auth/telegram") return session();
  if (pathname === "/api/v1/me") {
    if (typeof body.language === "string") saved = { ...saved, language: body.language };
    if ("home_airport" in body) {
      saved = { ...saved, airport: PLACES.find((place) => place.code === body.home_airport) ?? null };
    }
    return profile();
  }
  if (pathname === "/api/v1/places/swiss-departures") return places(...SWISS_DEPARTURES);
  if (pathname === "/api/v1/places") {
    const kind = searchParams.get("kind");
    return places(
      ...PLACES.filter(
        (place) => place.display_name.toLowerCase().includes(q) && (kind === null || place.kind === kind),
      ),
    );
  }
  if (pathname === "/api/v1/flights/estimates") {
    const day = (body as unknown as FlightEstimatesRequest).selected_date;
    return flightEstimates({
      selected_date: day,
      amounts_shown: false,
      selected: hiddenDay(day, 1),
      other_dates: [hiddenDay(dayAfter(day, 1), 0)],
    });
  }
  if (pathname === "/api/v1/trains/stations") {
    return stations(...STATIONS.filter((station) => station.name.toLowerCase().includes(q)));
  }
  if (pathname === "/api/v1/trains/connections") {
    const day = searchParams.get("date") ?? "2026-12-07";
    const time = `${searchParams.get("time") ?? "13:00"}:00`.slice(0, 8);
    const known = searchParams.get("from") === ZURICH_HB.id && searchParams.get("to") === BERN.id;
    return connections(known ? connectionsFrom(day, time) : [], {
      requested: {
        local_date: day,
        local_time: time,
        departure: `${day}T${time}${offsetOn(day)}`,
        utc_offset: offsetOn(day),
        ambiguous_time: false,
      },
    });
  }
  return apiError(404, "not_found");
}

const fetchImpl = (async (input: RequestInfo | URL, init: RequestInit = {}) =>
  answer(typeof input === "string" ? input : input.toString(), init)) as typeof fetch;

const nothing = () => undefined;
const webApp: TelegramWebApp = {
  initData: INIT_DATA,
  initDataUnsafe: { user: { id: 42, language_code: language } },
  colorScheme: "light",
  ready: nothing,
  expand: nothing,
  BackButton: { show: nothing, hide: nothing, onClick: nothing, offClick: nothing },
};

const root = document.getElementById("root");
if (root === null) throw new Error("#root element is missing");

createRoot(root).render(
  <StrictMode>
    <p role="note" style={{ margin: 0, padding: "8px 16px", background: "#ffe08a", color: "#222", fontSize: 13 }}>
      Local preview: made-up data, no Telegram, no backend, no real search.
    </p>
    <I18nProvider initialLanguage={language}>
      <App
        webApp={webApp}
        hasInitData
        client={createApiClient({ getInitData: () => INIT_DATA, fetchImpl })}
        flightsEnabled={flights}
        trainsEnabled={trains}
        partnerLinksEnabled={false}
        observationsEnabled={false}
      />
    </I18nProvider>
  </StrictMode>,
);
