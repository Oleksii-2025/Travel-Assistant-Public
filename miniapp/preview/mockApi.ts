/**
 * The local preview's backend: answers in memory, made-up data, no request to anything.
 * The answers have the real contracts' shape (`src/test/fakeBackend.ts`), so the app's own
 * API client checks them as it checks the real ones.
 */
import type { FlightEstimatesRequest, Place, Station, TrainConnection } from "../src/api/types";
import {
  BERN,
  CDG,
  DIRECT,
  GVA,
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

/** What the next searches answer; chosen in the preview's badge. */
export const SCENARIOS = ["results", "loading", "empty", "error"] as const;
export type Scenario = (typeof SCENARIOS)[number];

/** The made-up origin of the `/out` links; they are shown as a note, never opened. */
export const LINK_ORIGIN = "https://preview.invalid";

const outLink = (target: string) =>
  `${LINK_ORIGIN}/out?u=${encodeURIComponent(target)}&exp=1&sig=preview-only`;

const PLACES: readonly Place[] = [PAR, CDG, ORY, ...SWISS_DEPARTURES];
const demoStation = (id: string, name: string): Station => ({
  id, name, display_name: null, latitude: null, longitude: null, modes: ["rail"],
});
const STATIONS: readonly Station[] = [
  BERN,
  ZURICH_HB,
  OLTEN,
  demoStation("preview-1", "Genève"),
  demoStation("preview-2", "Lugano"),
  demoStation("preview-3", "Paris CDG"),
];

function dayAfter(day: string, days: number): string {
  return new Date(Date.parse(`${day}T12:00:00Z`) + days * 86_400_000).toISOString().slice(0, 10);
}

/** Zurich's UTC offset on that day, e.g. "+01:00". */
function offsetOn(day: string): string {
  const parts = new Intl.DateTimeFormat("en", { timeZone: "Europe/Zurich", timeZoneName: "longOffset" });
  const name = parts.formatToParts(new Date(`${day}T12:00:00Z`)).find((part) => part.type === "timeZoneName");
  return name?.value.replace("GMT", "") ?? "+01:00";
}

/** The departures of the preview: minutes after the chosen time, with a change of trains or
 * without, and how much longer than the sample the journey takes. Ten, the most a search
 * can ask for. */
const DEPARTURES: readonly { minutes: number; change: boolean; stretch: number }[] = [
  { minutes: 2, change: false, stretch: 1 },
  { minutes: 17, change: true, stretch: 1 },
  { minutes: 32, change: false, stretch: 1.05 },
  { minutes: 49, change: true, stretch: 1.1 },
  { minutes: 62, change: false, stretch: 1 },
  { minutes: 78, change: true, stretch: 0.95 },
  { minutes: 92, change: false, stretch: 1.1 },
  { minutes: 109, change: true, stretch: 1.05 },
  { minutes: 122, change: false, stretch: 1 },
  { minutes: 139, change: false, stretch: 1.15 },
];

/** One test connection between the chosen stations. Its trains are called "DEMO …", so it
 * cannot be taken for a real timetable. Only the first with a change is late. */
function demo(index: number, start: number, from: string, to: string, change: boolean): TrainConnection {
  const { minutes, stretch } = DEPARTURES[index]!;
  const item = change ? VIA_OLTEN : DIRECT;
  const onTime = index > 1;
  const sampleStart = Date.parse(`${item.start_time.slice(0, 19)}Z`);
  const wholeMinutes = (ms: number) => Math.round((ms * stretch) / 60_000) * 60_000;
  const local = (value: string) =>
    new Date(start + minutes * 60_000 + wholeMinutes(Date.parse(`${value}Z`) - sampleStart)).toISOString().slice(0, 19);
  const names: Record<string, string> = { [ZURICH_HB.name]: from, [BERN.name]: to };
  const copy = JSON.parse(JSON.stringify(item), (key, value: unknown) => {
    if (onTime && key === "estimated") return null;
    if (onTime && (key === "delayed" || key === "deviation")) return false;
    if (key === "duration_seconds" && typeof value === "number") return wholeMinutes(value * 1000) / 1000;
    if (typeof value !== "string") return value;
    const time = /^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\+01:00$/.exec(value)?.[1];
    if (time !== undefined) return local(time) + offsetOn(local(time).slice(0, 10));
    if (key === "operating_day") return local(`${value}T12:00:00`).slice(0, 10);
    if (key === "service_name") return `DEMO ${Number(value.replace(/\D/g, "")) + index}`;
    if (key === "destination") return to;
    return key === "name" ? (names[value] ?? value) : value;
  }) as TrainConnection;
  return { ...copy, trip_id: `preview-${index}`, sbb_url: outLink("https://www.sbb.ch/") };
}

function demoConnections(day: string, time: string, from: string, to: string, limit: number): TrainConnection[] {
  const start = Date.parse(`${day}T${time}Z`);
  const viaOlten = from !== OLTEN.name && to !== OLTEN.name;
  return DEPARTURES.slice(0, limit).map(({ change }, index) => demo(index, start, from, to, change && viaOlten));
}

/** `guest`: a visitor of the website instead of a Telegram user. `links`: whether the backend
 * offers the Aviasales search link (its AVIASALES_SEARCH_LINKS_ENABLED). */
export function createPreviewBackend(
  language: string,
  { flights = true, trains = true, guest = false, links = true } = {},
) {
  let scenario: Scenario = "results";
  let saved: { language: string; airport: Place | null } = { language, airport: guest ? null : GVA };
  const waiting = new Set<() => void>();

  const profile = () =>
    json(200, {
      guest,
      language: saved.language,
      home_airport: saved.airport?.code ?? null,
      home_airport_place: saved.airport,
      partner_links_available: false,
      search_links_available: links,
      flights_available: flights,
      trains_available: trains,
    });

  /** The loading state lasts until another state is chosen or the app gives up. */
  function whileLoading(signal: AbortSignal | null | undefined): Promise<void> {
    if (scenario !== "loading") return Promise.resolve();
    return new Promise((resolve, reject) => {
      const go = () => {
        waiting.delete(go);
        resolve();
      };
      waiting.add(go);
      signal?.addEventListener("abort", () => {
        waiting.delete(go);
        reject(new DOMException("Aborted", "AbortError"));
      });
    });
  }

  async function answer(url: string, init: RequestInit): Promise<Response> {
    const { pathname, searchParams } = new URL(url, "http://127.0.0.1");
    const q = (searchParams.get("q") ?? "").toLowerCase();
    const body = typeof init.body === "string" ? (JSON.parse(init.body) as Record<string, unknown>) : {};
    switch (pathname) {
      case "/api/v1/auth/telegram":
      case "/api/v1/auth/guest":
        return session("preview-token");
      case "/api/v1/me":
        // The real backend refuses to save anything for a guest.
        if (guest && init.method === "PATCH") return apiError(403, "forbidden");
        if (typeof body.language === "string") saved = { ...saved, language: body.language };
        if ("home_airport" in body) {
          saved = { ...saved, airport: PLACES.find((place) => place.code === body.home_airport) ?? null };
        }
        return profile();
      case "/api/v1/places/swiss-departures":
        return places(...SWISS_DEPARTURES);
      case "/api/v1/places": {
        const kind = searchParams.get("kind");
        return places(
          ...PLACES.filter(
            (place) => place.display_name.toLowerCase().includes(q) && (kind === null || place.kind === kind),
          ),
        );
      }
      case "/api/v1/trains/stations":
        return stations(...STATIONS.filter((station) => station.name.toLowerCase().includes(q)));
    }

    // The searches: they follow the chosen state.
    await whileLoading(init.signal);
    if (scenario === "error") return apiError(503, "service_unavailable", true);
    const empty = scenario === "empty";
    switch (pathname) {
      case "/api/v1/flights/search-link":
        if (!links) return apiError(503, "service_unavailable", false);
        return json(200, { url: outLink("https://www.aviasales.com/"), partner: false });
      case "/api/v1/flights/estimates": {
        const day = (body as unknown as FlightEstimatesRequest).selected_date;
        const others = [-2, -1, 1, 3].map((days) => dayAfter(day, days)).filter((other) => other.slice(0, 7) === day.slice(0, 7));
        return flightEstimates({
          selected_date: day,
          amounts_shown: false,
          selected: empty ? null : hiddenDay(day, 1),
          other_dates: empty ? [] : others.map((other, index) => hiddenDay(other, index % 3)),
        });
      }
      case "/api/v1/trains/connections": {
        const day = searchParams.get("date") ?? "";
        const time = `${searchParams.get("time") ?? ""}:00`.slice(0, 8);
        const from = searchParams.get("from_name") ?? "";
        const to = searchParams.get("to_name") ?? "";
        const limit = Number(searchParams.get("limit") ?? 5);
        const offset = offsetOn(day);
        return connections(empty ? [] : demoConnections(day, time, from, to, limit), {
          requested: {
            local_date: day,
            local_time: time,
            departure: `${day}T${time}${offset}`,
            utc_offset: offset,
            ambiguous_time: false,
          },
        });
      }
    }
    return apiError(404, "not_found");
  }

  return {
    fetchImpl: ((input: RequestInfo | URL, init: RequestInit = {}) =>
      answer(typeof input === "string" ? input : input.toString(), init)) as typeof fetch,
    setScenario(next: Scenario) {
      scenario = next;
      for (const go of [...waiting]) go();
    },
  };
}
