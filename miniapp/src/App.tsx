import { useCallback, useEffect, useReducer, useRef, useState } from "react";

import type { ApiClient } from "./api/client";
import { ApiError, isAbortError, type ApiErrorKind } from "./api/errors";
import type { Me, Place } from "./api/types";
import { SettingsIcon } from "./components/Icons";
import { LanguageSwitcher } from "./components/LanguageSwitcher";
import { PlacePicker } from "./components/PlacePicker";
import { RouteCard } from "./components/RouteCard";
import { SettingsScreen } from "./components/SettingsScreen";
import { StatusScreen, type StatusKind } from "./components/StatusScreen";
import { SwissAirportChoice } from "./components/SwissAirportChoice";
import { CalendarSheet } from "./components/CalendarSheet";
import { DateFields } from "./components/DateFields";
import { PassengersField } from "./components/PassengersField";
import { PassengersSheet } from "./components/PassengersSheet";
import { TripTypeToggle } from "./components/TripTypeToggle";
import { departureRange, returnRange, todayInZurich } from "./features/flights/dates";
import { homeSwissAirport } from "./features/flights/places";
import { initialSearchState, searchReducer } from "./features/flights/searchForm";
import { useI18n } from "./i18n/i18n";
import type { TelegramWebApp } from "./telegram/webapp";

type AuthState = { status: "ready" } | { status: StatusKind };

/** The backend's Swiss departure airports (GET /api/v1/places/swiss-departures). */
type SwissList =
  | { status: "loading" }
  | { status: "ready"; airports: Place[] }
  | { status: "error"; kind: ApiErrorKind };

const SESSION_ERRORS: ReadonlySet<ApiErrorKind> = new Set(["unauthorized", "not_registered"]);

interface AppProps {
  webApp: TelegramWebApp | null;
  /** Whether the app was opened from Telegram with initData. */
  hasInitData: boolean;
  client: ApiClient;
  /** Milliseconds since the epoch (tests pass a fixed clock); "today" is its date in
   * Zurich. */
  now?: () => number;
}

export function App({ webApp, hasInitData, client, now = Date.now }: AppProps) {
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
  const overlayOpen = search.panel !== null || settingsOpen;
  useEffect(() => {
    const back = webApp?.BackButton;
    if (!back || !overlayOpen) return;
    const close = () => {
      dispatch({ type: "close_panel" });
      setSettingsOpen(false);
    };
    back.onClick(close);
    back.show();
    return () => {
      back.offClick(close);
      back.hide();
    };
  }, [webApp, overlayOpen]);

  const { form, panel } = search;
  const closePanel = () => dispatch({ type: "close_panel" });
  const today = todayInZurich(now());
  const datePanel = panel === "departure_date" || panel === "return_date";

  return (
    <div className="app">
      <header className="app-header">
        <div className="app-header__brand">
          <h1 className="app-header__title">{t("app.title")}</h1>
          <p className="app-header__subtitle">{t("app.subtitle")}</p>
        </div>
        <div className="app-header__tools">
          <LanguageSwitcher onChoose={onHeaderChoice} />
          {ready && !overlayOpen ? (
            <button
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
        ) : panel === "swiss_airport" && swissAirports !== null ? (
          <SwissAirportChoice
            airports={swissAirports}
            selected={form.swissAirport}
            onSelect={(place) => dispatch({ type: "choose_swiss_airport", place })}
            onClose={closePanel}
          />
        ) : panel === "other_place" ? (
          <PlacePicker
            endpoint={form.direction === "from_switzerland" ? "to" : "from"}
            client={client}
            onSelect={(place) => dispatch({ type: "choose_other_place", place })}
            onClose={closePanel}
            onSessionError={onSessionError}
          />
        ) : (
          <RouteCard
            form={form}
            swissList={swissList}
            onDirection={(direction) => dispatch({ type: "set_direction", direction })}
            onReverse={() => dispatch({ type: "reverse_direction" })}
            onPickSwiss={() => dispatch({ type: "open_panel", panel: "swiss_airport" })}
            onPickOther={() => dispatch({ type: "open_panel", panel: "other_place" })}
            onRetrySwissList={() => setSwissAttempt((n) => n + 1)}
          >
            <TripTypeToggle
              value={form.tripType}
              onChange={(tripType) => dispatch({ type: "set_trip_type", tripType, today })}
            />
            <DateFields
              tripType={form.tripType}
              departureDate={form.departureDate}
              returnDate={form.returnDate}
              onPickDeparture={() => dispatch({ type: "open_panel", panel: "departure_date" })}
              onPickReturn={() => dispatch({ type: "open_panel", panel: "return_date" })}
            />
            <PassengersField
              passengers={form.passengers}
              cabin={form.cabin}
              onPick={() => dispatch({ type: "open_panel", panel: "passengers" })}
            />
          </RouteCard>
        )}
        {ready && !settingsOpen && datePanel ? (
          <CalendarSheet
            key={panel}
            title={t(panel === "departure_date" ? "dates.departure" : "dates.return")}
            range={panel === "departure_date" ? departureRange(today) : returnRange(today, form.departureDate)}
            selected={panel === "departure_date" ? form.departureDate : form.returnDate}
            today={today}
            departure={panel === "return_date" ? form.departureDate : null}
            onSelect={(date) =>
              dispatch(
                panel === "departure_date"
                  ? { type: "set_departure_date", date }
                  : { type: "set_return_date", date },
              )
            }
            onClose={closePanel}
          />
        ) : null}
        {ready && !settingsOpen && panel === "passengers" ? (
          <PassengersSheet
            passengers={form.passengers}
            cabin={form.cabin}
            onCount={(category, count) => dispatch({ type: "set_passengers", category, count })}
            onCabin={(cabin) => dispatch({ type: "set_cabin", cabin })}
            onClose={closePanel}
          />
        ) : null}
      </main>
    </div>
  );
}
