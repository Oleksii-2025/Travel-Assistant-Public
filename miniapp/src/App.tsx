import { useCallback, useEffect, useReducer, useRef, useState } from "react";

import type { ApiClient } from "./api/client";
import { ApiError, SESSION_ERRORS, isAbortError, type ApiErrorKind } from "./api/errors";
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
import {
  FLIGHT_OBSERVATIONS_ENABLED,
  NO_OBSERVATIONS,
  type ObservationResults,
} from "./features/flights/observations";
import { NO_PARTNER_LINK, PARTNER_LINKS_ENABLED, type PartnerLinkState } from "./features/flights/partnerLink";
import { homeSwissAirport } from "./features/flights/places";
import { initialSearchState, searchReducer } from "./features/flights/searchForm";
import { TRAINS_ENABLED } from "./features/trains/flag";
import { zurichTimeNow } from "./features/trains/format";
import { initialTrainSearch, trainSearchReducer } from "./features/trains/searchForm";
import { useZurichToday } from "./hooks/useZurichToday";
import { useI18n } from "./i18n/i18n";
import type { Language } from "./i18n/messages";
import { openExternalLink, openInBrowser, type TelegramWebApp } from "./telegram/webapp";

type AuthState = { status: "ready" } | { status: StatusKind };

interface AppProps {
  webApp: TelegramWebApp | null;
  /** Whether the app was opened from Telegram with initData. If not, the visitor uses the
   * website as a guest: the same searches, no settings, links in a new tab. */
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
  /** Whether a flight search also asks for the Aviasales partner link.
   * Defaults to the build switch `VITE_PARTNER_LINKS_ENABLED` (off unless "true"); tests
   * pass it explicitly. Off: no request and no button. The backend must say
   * so as well (`partner_links_available` of GET /api/v1/me); until it has, and if it
   * could not be read, the link is off and a round trip is not offered. */
  partnerLinksEnabled?: boolean;
  /** Whether the flight search asks for cached observations of Travelpayouts GraphQL
   * instead of estimates. Defaults to the build switch
   * `VITE_FLIGHT_OBSERVATIONS_ENABLED` (off unless "true"); effective only with
   * `flightsEnabled`. Off: the flight search is exactly as before. */
  observationsEnabled?: boolean;
}

/** A guest cannot "open the app again from the bot": a session that could not be renewed is
 * an ordinary error with "Try again". */
function statusKind(kind: ApiErrorKind, guest: boolean): StatusKind {
  return guest && kind === "unauthorized" ? "server" : kind;
}

const NO_TRAIN_RESULTS: TrainResults = { status: "idle" };

export function App({
  webApp,
  hasInitData,
  client,
  now = Date.now,
  trainsEnabled: trainsBuilt = TRAINS_ENABLED,
  flightsEnabled: flightsBuilt = FLIGHTS_ENABLED,
  partnerLinksEnabled = PARTNER_LINKS_ENABLED,
  observationsEnabled = FLIGHT_OBSERVATIONS_ENABLED,
}: AppProps) {
  const { language, t, setLanguage } = useI18n();
  const guest = !hasInitData;
  const [auth, setAuth] = useState<AuthState>({ status: "loading" });
  const ready = auth.status === "ready";
  const [attempt, setAttempt] = useState(0);
  // The flight search form, in memory only; its panel is the open
  // Swiss airport choice or place picker.
  const [search, dispatch] = useReducer(searchReducer, undefined, initialSearchState);
  const [swissList, setSwissList] = useState<SwissList>({ status: "loading" });
  const [swissAttempt, setSwissAttempt] = useState(0);
  // The saved settings read at start (GET /api/v1/me): the home airport may fill the
  // Swiss side once, while it is empty.
  const [me, setMe] = useState<Me | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  // A language chosen by hand in Telegram that the profile does not have yet: the latest one
  // wins, one request at a time.
  const unsavedLanguage = useRef<Language | null>(null);
  const savingLanguage = useRef(false);
  const [languageFailed, setLanguageFailed] = useState(false);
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
  // The last flight observations, in memory only, kept like the estimates.
  const [observationResults, setObservationResults] = useState<ObservationResults>(NO_OBSERVATIONS);
  // The partner link of the last flight search, in memory only.
  const [partnerLink, setPartnerLink] = useState<PartnerLinkState>(NO_PARTNER_LINK);
  // A search is offered only if the build switch is on AND the backend says it
  // can answer (GET /api/v1/me), so a mismatch never shows a search that can only fail. If
  // /me could not be read, the build switch decides (a passing error hides nothing).
  const flightsEnabled = flightsBuilt && (me === null || me.flights_available);
  const trainsEnabled = trainsBuilt && (me === null || me.trains_available);
  // The way on to Aviasales: the Mini App's own partner link in Telegram, otherwise the
  // search link, the same as on the website. Each only when the backend says it can give one.
  const partnerLinks = partnerLinksEnabled && me?.partner_links_available === true;
  const directLinks = !partnerLinks && me?.search_links_available === true;
  const trains = trainsEnabled && mode === "trains";

  const onSessionError = useCallback((kind: ApiErrorKind) => {
    dispatch({ type: "close_panel" });
    trainDispatch({ type: "close_panel" });
    setSettingsOpen(false);
    setAuth({ status: statusKind(kind, guest) });
  }, [guest]);

  const saveLanguage = useCallback(async () => {
    if (savingLanguage.current) return; // the running loop takes the latest choice
    savingLanguage.current = true;
    try {
      while (unsavedLanguage.current !== null) {
        const chosen = unsavedLanguage.current;
        const saved = await client.updateMe({ language: chosen });
        if (unsavedLanguage.current !== chosen) continue;
        unsavedLanguage.current = null;
        setMe(saved);
      }
      setLanguageFailed(false);
    } catch (error: unknown) {
      const kind: ApiErrorKind = error instanceof ApiError ? error.kind : "server";
      if (SESSION_ERRORS.has(kind)) onSessionError(kind);
      else setLanguageFailed(true); // still shown in the app; choosing again saves it
    } finally {
      savingLanguage.current = false;
    }
  }, [client, onSessionError]);

  const chooseLanguage = (chosen: Language) => {
    setLanguage(chosen);
    if (guest) return;
    const saved = ready && unsavedLanguage.current === null;
    if (saved && chosen === language) return;
    unsavedLanguage.current = chosen;
    if (ready) void saveLanguage(); // otherwise as soon as the session is there
  };

  useEffect(() => {
    let cancelled = false;
    setAuth({ status: "loading" });
    client
      .authenticate()
      // The profile's language is the one of the bot's messages: the user's own choice, else
      // Telegram's. Best effort: if /me cannot be read, the app still opens and the Settings
      // screen reports the error.
      .then(() =>
        client.getMe().then(
          (me) => {
            if (cancelled) return;
            setMe(me);
            if (!guest && unsavedLanguage.current === null) setLanguage(me.language);
          },
          () => undefined,
        ),
      )
      .then(() => {
        if (cancelled) return;
        setAuth({ status: "ready" });
        void saveLanguage(); // chosen before the session was there
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        setAuth({ status: statusKind(error instanceof ApiError ? error.kind : "server", guest) });
      });
    return () => {
      cancelled = true;
    };
  }, [client, guest, attempt, setLanguage, saveLanguage]);

  const retry = useCallback(() => {
    client.clearSession();
    setSwissList({ status: "loading" }); // a new session reads the list anew
    setAttempt((n) => n + 1);
  }, [client]);

  const onSaved = useCallback(
    (me: Me) => {
      unsavedLanguage.current = null;
      setLanguageFailed(false);
      setMe(me);
      setLanguage(me.language);
    },
    [setLanguage],
  );

  // The language of the names the backend answers with: a guest's follow the header at once,
  // a Telegram user's the saved language.
  const namesLanguage = guest ? language : (me?.language ?? null);

  // The Swiss side of every route comes from the backend only; loaded once the session
  // is ready (again after "Try again"). An empty list is an error (api/client.ts). A list
  // already there stays while its names are read in another language, and if that fails:
  // a guest who changes the language keeps the form and an open choice.
  useEffect(() => {
    if (!ready) return;
    const controller = new AbortController();
    setSwissList((list) => (list.status === "ready" ? list : { status: "loading" }));
    client.getSwissDepartures(controller.signal).then(
      (airports) => {
        if (!controller.signal.aborted) setSwissList({ status: "ready", airports });
      },
      (error: unknown) => {
        if (controller.signal.aborted || isAbortError(error)) return;
        const kind: ApiErrorKind = error instanceof ApiError ? error.kind : "server";
        if (SESSION_ERRORS.has(kind)) onSessionError(kind);
        else setSwissList((list) => (list.status === "ready" ? list : { status: "error", kind }));
      },
    );
    return () => controller.abort();
  }, [client, ready, swissAttempt, namesLanguage, onSessionError]);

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
    if (guest || !back || !overlayOpen) return;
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
  }, [webApp, guest, overlayOpen]);

  const openLink = (url: string) => (guest ? openInBrowser(url) : openExternalLink(webApp, url));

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
          <LanguageSwitcher onChoose={chooseLanguage} />
          {ready && !guest && !overlayOpen ? (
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
        {ready && languageFailed ? (
          <p className="route-card__warning" role="alert">
            {t("settings.save_error")}
          </p>
        ) : null}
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
            onOpenLink={openLink}
          />
        ) : (
          <FlightSearchScreen
            guest={guest}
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
            partnerLinksEnabled={flightsEnabled && (partnerLinks || directLinks)}
            directLink={directLinks}
            partnerLink={partnerLink}
            onPartnerLink={setPartnerLink}
            onOpenLink={openLink}
            observationsEnabled={observationsEnabled}
            observations={observationResults}
            onObservations={setObservationResults}
          />
        )}
      </main>
    </div>
  );
}
