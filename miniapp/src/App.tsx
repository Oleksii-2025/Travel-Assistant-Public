import { useCallback, useEffect, useReducer, useRef, useState } from "react";

import type { ApiClient } from "./api/client";
import { ApiError, isAbortError, type ApiErrorKind } from "./api/errors";
import type { Me } from "./api/types";
import { FlightSearchScreen, type SwissList } from "./components/FlightSearchScreen";
import { BrandMark, SettingsIcon } from "./components/Icons";
import { LanguageSwitcher } from "./components/LanguageSwitcher";
import { ModeToggle, type SearchMode } from "./components/ModeToggle";
import { PhotoHero } from "./components/PhotoHero";
import { SettingsScreen } from "./components/SettingsScreen";
import { StatusScreen, type StatusKind } from "./components/StatusScreen";
import { TrainSearchScreen, type TrainResults } from "./components/TrainSearchScreen";
import { todayInZurich } from "./features/flights/dates";
import { NO_FLIGHT_RESULTS, type FlightResults } from "./features/flights/estimates";
import { FLIGHTS_ENABLED } from "./features/flights/flag";
import { homeSwissAirport } from "./features/flights/places";
import { initialSearchState, searchReducer } from "./features/flights/searchForm";
import { TRAINS_ENABLED } from "./features/trains/flag";
import { zurichTimeNow } from "./features/trains/format";
import { initialTrainSearch, trainSearchReducer } from "./features/trains/searchForm";
import { useZurichToday } from "./hooks/useZurichToday";
import { useI18n } from "./i18n/i18n";
import { openExternalLink, type TelegramWebApp } from "./telegram/webapp";

type AuthState = { status: "ready" } | { status: StatusKind };

const SESSION_ERRORS: ReadonlySet<ApiErrorKind> = new Set(["unauthorized", "not_registered"]);

interface AppProps {
  webApp: TelegramWebApp | null;
  /** Whether the app was opened from Telegram with initData. */
  hasInitData: boolean;
  client: ApiClient;
  /** Milliseconds since the epoch (tests pass a fixed clock); "today" is its date in
   * Zurich. */
  now?: () => number;
  /** Whether the train search and the Flights / Trains switch are shown.
   * Defaults to the build switch `VITE_TRAINS_ENABLED` (off unless "true"); tests pass
   * it explicitly. Off: the app is exactly the flight search, as before. */
  trainsEnabled?: boolean;
  /** Whether the flight search button searches cached estimates. Defaults
   * to the build switch `VITE_FLIGHTS_ENABLED` (off unless "true"); tests pass it
   * explicitly. Off: the flight form is exactly as before, its search button disabled. */
  flightsEnabled?: boolean;
}

const NO_TRAIN_RESULTS: TrainResults = { status: "idle" };

export function App({
  webApp,
  hasInitData,
  client,
  now = Date.now,
  trainsEnabled = TRAINS_ENABLED,
  flightsEnabled = FLIGHTS_ENABLED,
}: AppProps) {
  const { t, setLanguage } = useI18n();
  const [auth, setAuth] = useState<AuthState>(
    hasInitData ? { status: "loading" } : { status: "outside" },
  );
  const [attempt, setAttempt] = useState(0);
  const [search, dispatch] = useReducer(searchReducer, undefined, initialSearchState);
  const [swissList, setSwissList] = useState<SwissList>({ status: "loading" });
  const [swissAttempt, setSwissAttempt] = useState(0);
  // The saved settings read at start (GET /api/v1/me): the home airport may fill the
  // Swiss side once, while it is empty.
  const [me, setMe] = useState<Me | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  // The train search: its form and last results, in memory only, kept while
  // the user looks at the flight search or the settings. Starts with today and the
  // current time in Zurich.
  const [mode, setMode] = useState<SearchMode>("flights");
  const [trainSearch, trainDispatch] = useReducer(trainSearchReducer, undefined, () =>
    initialTrainSearch(todayInZurich(now()), zurichTimeNow(now())),
  );
  const [trainResults, setTrainResults] = useState<TrainResults>(NO_TRAIN_RESULTS);
  // The last flight estimates, in memory only, kept like the train results
  // while the user looks at the settings or the train search.
  const [flightResults, setFlightResults] = useState<FlightResults>(NO_FLIGHT_RESULTS);
  const trains = trainsEnabled && mode === "trains";
  const headerChoice = useRef(false);
  const onHeaderChoice = useCallback(() => {
    headerChoice.current = true;
  }, []);

  useEffect(() => {
    if (!hasInitData) return;
    let cancelled = false;
    setAuth({ status: "loading" });
    client
      .authenticate()
      .then(() =>
        client.getMe().then(
          (me) => {
            if (cancelled) return;
            setMe(me);
            if (!headerChoice.current) setLanguage(me.language);
          },
          () => undefined,
        ),
      )
      .then(() => {
        if (!cancelled) setAuth({ status: "ready" });
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        setAuth({ status: error instanceof ApiError ? error.kind : "server" });
      });
    return () => {
      cancelled = true;
    };
  }, [client, hasInitData, attempt, setLanguage]);

  const retry = useCallback(() => {
    client.clearSession();
    setAttempt((n) => n + 1);
  }, [client]);

  const onSessionError = useCallback((kind: ApiErrorKind) => {
    dispatch({ type: "close_panel" });
    trainDispatch({ type: "close_panel" });
    setSettingsOpen(false);
    setAuth({ status: kind });
  }, []);

  const onSaved = useCallback((me: Me) => setLanguage(me.language), [setLanguage]);

  const ready = auth.status === "ready";

  // The Swiss side of every route comes from the backend only; loaded once the session
  // is ready (again after "Try again"). An empty list is an error (api/client.ts).
  useEffect(() => {
    if (!ready) return;
    const controller = new AbortController();
    setSwissList({ status: "loading" });
    client.getSwissDepartures(controller.signal).then(
      (airports) => {
        if (!controller.signal.aborted) setSwissList({ status: "ready", airports });
      },
      (error: unknown) => {
        if (controller.signal.aborted || isAbortError(error)) return;
        const kind: ApiErrorKind = error instanceof ApiError ? error.kind : "server";
        if (SESSION_ERRORS.has(kind)) onSessionError(kind);
        else setSwissList({ status: "error", kind });
      },
    );
    return () => controller.abort();
  }, [client, ready, swissAttempt, onSessionError]);

  // The home airport fills the Swiss side only if it is one of the backend's Swiss
  // airports and the side is still empty (the reducer keeps a chosen airport).
  const homeAirport = me?.home_airport_place ?? null;
  const swissAirports = swissList.status === "ready" ? swissList.airports : null;
  useEffect(() => {
    if (swissAirports === null) return;
    const place = homeSwissAirport(homeAirport, swissAirports);
    if (place !== null) dispatch({ type: "prefill_swiss_airport", place });
  }, [homeAirport, swissAirports]);

  // Telegram's own back button closes the picker or the settings (only inside Telegram).
  const overlayOpen = (trains ? trainSearch.panel !== null : search.panel !== null) || settingsOpen;
  useEffect(() => {
    const back = webApp?.BackButton;
    if (!back || !overlayOpen) return;
    const close = () => {
      dispatch({ type: "close_panel" });
      trainDispatch({ type: "close_panel" });
      setSettingsOpen(false);
    };
    back.onClick(close);
    back.show();
    return () => {
      back.offClick(close);
      back.hide();
    };
  }, [webApp, overlayOpen]);

  // Today in Zurich: read on every render and moved on by a timer at local midnight,
  // so past dates show their error and the calendar starts at the new day.
  const today = useZurichToday(now);

  // Focus back to the Settings button when the Settings screen closes. The
  // button is hidden while the screen is open, so it is found again through its ref.
  const settingsButton = useRef<HTMLButtonElement>(null);
  const settingsWasOpen = useRef(false);
  useEffect(() => {
    if (settingsOpen) {
      settingsWasOpen.current = true;
      return;
    }
    if (!settingsWasOpen.current) return;
    settingsWasOpen.current = false;
    settingsButton.current?.focus();
  }, [settingsOpen]);

  // The photo of the current tab stands behind the top of the search and of the status
  // screens; the settings and the full-screen pickers have a plain header.
  const pickerOpen = trains
    ? trainSearch.panel === "from" || trainSearch.panel === "to"
    : search.panel === "swiss_airport" || search.panel === "other_place";
  const photo = !settingsOpen && !pickerOpen;

  return (
    <div className={photo ? "app app--photo" : "app"} data-mode={trains ? "trains" : "flights"}>
      {photo ? <PhotoHero variant={trains ? "trains" : "flights"} /> : null}
      <header className="app-header">
        <div className="app-header__brand">
          <BrandMark />
          <h1 className="app-header__title">{t("app.title")}</h1>
        </div>
        <div className="app-header__tools">
          <LanguageSwitcher onChoose={onHeaderChoice} />
          {ready && !overlayOpen ? (
            <button
              ref={settingsButton}
              type="button"
              className="header-button"
              onClick={() => setSettingsOpen(true)}
              aria-label={t("settings.open")}
              title={t("settings.open")}
            >
              <SettingsIcon />
            </button>
          ) : null}
        </div>
      </header>

      <div className="app-intro">
        <p className="app-header__subtitle">{t(trains ? "app.subtitle_trains" : "app.subtitle")}</p>
      </div>

      <main className="app-main">
        {auth.status !== "ready" ? (
          <StatusScreen kind={auth.status} onRetry={retry} />
        ) : settingsOpen ? (
          <SettingsScreen
            client={client}
            onClose={() => setSettingsOpen(false)}
            onSessionError={onSessionError}
            onSaved={onSaved}
          />
        ) : trains ? (
          <TrainSearchScreen
            search={trainSearch}
            dispatch={trainDispatch}
            results={trainResults}
            onResults={setTrainResults}
            today={today}
            client={client}
            onSessionError={onSessionError}
            modeToggle={trainSearch.panel === null ? <ModeToggle value={mode} onChange={setMode} /> : null}
            onOpenLink={(url) => openExternalLink(webApp, url)}
          />
        ) : (
          <FlightSearchScreen
            search={search}
            dispatch={dispatch}
            today={today}
            swissList={swissList}
            client={client}
            onRetrySwissList={() => setSwissAttempt((n) => n + 1)}
            onSessionError={onSessionError}
            modeToggle={trainsEnabled && search.panel === null ? <ModeToggle value={mode} onChange={setMode} /> : null}
            flightsEnabled={flightsEnabled}
            results={flightResults}
            onResults={setFlightResults}
          />
        )}
      </main>
    </div>
  );
}
