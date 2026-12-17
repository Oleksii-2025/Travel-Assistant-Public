import { useEffect, useRef, type Dispatch, type ReactNode } from "react";

import type { ApiClient } from "../api/client";
import { ApiError, isAbortError, type ApiErrorKind } from "../api/errors";
import type { FlightEstimatesRequest } from "../api/types";
import type { Place } from "../api/types";
import { departureRange, returnRange, type IsoDate } from "../features/flights/dates";
import {
  estimateRequest,
  isFlightsSwitchedOff,
  sameRequest,
  unsupportedMode,
  visibleEstimates,
  type FlightResults,
  type UnsupportedMode,
} from "../features/flights/estimates";
import { swissCodes } from "../features/flights/places";
import type { Panel, SearchAction, SearchState } from "../features/flights/searchForm";
import { validateSearchForm, type FieldError } from "../features/flights/validation";
import { useI18n } from "../i18n/i18n";
import type { MessageKey } from "../i18n/messages";
import { CalendarSheet } from "./CalendarSheet";
import { DateFields } from "./DateFields";
import { FlightEstimateList } from "./FlightEstimateList";
import { PassengersField } from "./PassengersField";
import { PassengersSheet } from "./PassengersSheet";
import { PlacePicker } from "./PlacePicker";
import { RouteCard, type FieldNote } from "./RouteCard";
import { SwissAirportChoice } from "./SwissAirportChoice";
import { TripTypeToggle } from "./TripTypeToggle";

/** The backend's Swiss departure airports (GET /api/v1/places/swiss-departures). */
export type SwissList =
  | { status: "loading" }
  | { status: "ready"; airports: Place[] }
  | { status: "error"; kind: ApiErrorKind };

interface FlightSearchScreenProps {
  /** The form and its open panel (the app's `searchReducer`). */
  search: SearchState;
  dispatch: Dispatch<SearchAction>;
  /** Today in Zurich (moves on at midnight: `useZurichToday`). */
  today: IsoDate;
  swissList: SwissList;
  client: ApiClient;
  onRetrySwissList: () => void;
  onSessionError: (kind: ApiErrorKind) => void;
  /** The Flights / Trains switch at the top of the card; none while the
   * train search is off. */
  modeToggle?: ReactNode;
  /** The flight estimates search: the build switch VITE_FLIGHTS_ENABLED.
   * Off (the default): the form is exactly as before, its search button disabled. */
  flightsEnabled?: boolean;
  /** The last search, kept by the app (like the train results) across the settings. */
  results?: FlightResults;
  onResults?: (results: FlightResults) => void;
}

const SESSION_ERRORS: ReadonlySet<ApiErrorKind> = new Set(["unauthorized", "not_registered"]);

const UNSUPPORTED_TEXT: Record<UnsupportedMode, MessageKey> = {
  cabin: "flights.unsupported.cabin",
  trip_type: "flights.unsupported.trip_type",
  both: "flights.unsupported.both",
};

/** What a failed search says: never a code, a URL or anything the server sent. */
function errorText(results: Extract<FlightResults, { status: "error" }>): MessageKey {
  if (isFlightsSwitchedOff(results.httpStatus, results.retryable)) return "flights.disabled";
  switch (results.kind) {
    case "validation":
    case "bad_request":
      return "flights.error.invalid";
    case "network":
      return "status.network.body";
    case "rate_limited":
      return "status.rate_limited.body";
    case "unavailable":
      // The shared request budget is used up or the provider asked us to pause.
      if (results.code === "provider_busy") return "flights.error.busy";
      if (results.httpStatus === 502) return "flights.error.provider";
      if (results.httpStatus === 504) return "flights.error.timeout";
      return "status.unavailable.body";
    default:
      return "status.error.body";
  }
}

const IDLE: FlightResults = { status: "idle" };
const ignore = () => undefined;

/**
 * A field's note from its validation error: an empty
 * required field gets a neutral hint of its own; a conflict (a date now in the past, an
 * airport not in the Swiss list) is an error. Other codes cannot come from the interface
 * (the reducer, the counters and the calendar keep them out) and show nothing.
 */
function noteFor(
  error: FieldError | undefined,
  required: MessageKey,
  t: (key: MessageKey) => string,
): FieldNote | null {
  if (error === "required") return { kind: "hint", text: t(required) };
  if (error === "date_in_past") return { kind: "error", text: t("form.date_in_past") };
  if (error === "not_swiss_airport") return { kind: "error", text: t("form.not_swiss_airport") };
  return null;
}

/**
 * The flight search form: the route card with trip type, dates and passengers,
 * the place choices and the sheets over it. The form itself lives in the app's reducer,
 * so it survives the pickers, the sheets and the Settings screen. Validation runs on
 * every render (nothing is stored): hints for empty fields, errors for conflicts. When a
 * panel closes, focus goes back to the field that opened it. The search button stays
 * disabled unless the flight estimates are switched on (VITE_FLIGHTS_ENABLED):
 * then it searches cached estimates for economy one way only (business or a
 * round trip get a note and no request), and the results show under the card.
 */
export function FlightSearchScreen({
  search,
  dispatch,
  today,
  swissList,
  client,
  onRetrySwissList,
  onSessionError,
  modeToggle = null,
  flightsEnabled = false,
  results = IDLE,
  onResults = ignore,
}: FlightSearchScreenProps) {
  const { t } = useI18n();
  const { form, panel } = search;
  const closePanel = () => dispatch({ type: "close_panel" });
  const swissAirports = swissList.status === "ready" ? swissList.airports : null;

  // The Swiss side is judged only once the backend's list is there: while it loads or
  // failed, the field is disabled and its own message says why (no hint, no error).
  const { valid, errors } = validateSearchForm(form, { today, swiss: swissCodes(swissAirports ?? []) });
  const notes = {
    swiss: swissAirports === null ? null : noteFor(errors.swissAirport, "form.required.swiss", t),
    other: noteFor(errors.otherPlace, "form.required.other", t),
    samePlace: errors.otherPlace === "same_place",
  };

  // Focus back to the field that opened the panel once it closes, by whatever way (a
  // choice, "Done", Escape, the backdrop, the close button, Telegram's back button). The
  // pickers replace the route card, so the field is found again through its ref after it
  // is mounted anew, not through the old DOM node.
  const swissField = useRef<HTMLButtonElement>(null);
  const otherField = useRef<HTMLButtonElement>(null);
  const departureField = useRef<HTMLButtonElement>(null);
  const returnField = useRef<HTMLButtonElement>(null);
  const passengersField = useRef<HTMLButtonElement>(null);
  const lastPanel = useRef<Panel | null>(null);
  useEffect(() => {
    if (panel !== null) {
      lastPanel.current = panel;
      return;
    }
    const closed = lastPanel.current;
    lastPanel.current = null;
    if (closed === null) return;
    const fields = {
      swiss_airport: swissField,
      other_place: otherField,
      departure_date: departureField,
      return_date: returnField,
      passengers: passengersField,
    };
    fields[closed].current?.focus();
  }, [panel]);

  // --- Flight estimates: only while VITE_FLIGHTS_ENABLED is on. The hooks
  // stay above the pickers' early returns, so a search keeps running behind a picker. ---
  const unsupported = unsupportedMode(form);
  const request = estimateRequest(form);
  const loading = results.status === "loading";
  const canSearch = flightsEnabled && swissAirports !== null && valid && request !== null && !loading;

  // One search at a time: a new one (or leaving the screen) cancels the one in flight.
  const controller = useRef<AbortController | null>(null);
  useEffect(
    () => () => {
      if (controller.current !== null) {
        controller.current.abort();
        controller.current = null;
      }
    },
    [],
  );
  // A search cancelled by leaving the screen is not left "loading" for when it comes back.
  useEffect(() => {
    if (results.status === "loading" && controller.current === null) onResults(IDLE);
  }, [results.status, onResults]);
  // Estimates belong to one route, date and mode: once the form asks something else they
  // are cleared (a search in flight is cancelled), so no figure is shown for another
  // route or date. Passengers are not part of the request and change nothing here.
  const shownQuery = results.status === "idle" ? null : results.query;
  useEffect(() => {
    if (shownQuery === null || sameRequest(shownQuery, request)) return;
    if (controller.current !== null) {
      controller.current.abort();
      controller.current = null;
    }
    onResults(IDLE);
  }, [shownQuery, request, onResults]);

  const run = (query: FlightEstimatesRequest) => {
    controller.current?.abort();
    const current = new AbortController();
    controller.current = current;
    onResults({ status: "loading", query });
    client
      .getFlightEstimates(query, current.signal)
      .then((result) => {
        if (current.signal.aborted) return;
        controller.current = null;
        // An answer about another day than the one asked for is never shown as its own.
        if (result.selected_date !== query.selected_date) {
          onResults({ status: "error", query, kind: "server", httpStatus: null, code: null, retryable: true });
          return;
        }
        onResults({ status: "done", query, result });
      })
      .catch((error: unknown) => {
        if (current.signal.aborted || isAbortError(error)) return;
        controller.current = null;
        const kind: ApiErrorKind = error instanceof ApiError ? error.kind : "server";
        if (SESSION_ERRORS.has(kind)) {
          onResults(IDLE);
          onSessionError(kind);
          return;
        }
        onResults({
          status: "error",
          query,
          kind,
          httpStatus: error instanceof ApiError ? error.status : null,
          code: error instanceof ApiError ? error.code : null,
          // Errors other than ApiError (a bug) may be tried again.
          retryable: error instanceof ApiError ? error.retryable : true,
        });
      });
  };

  const searchAction = flightsEnabled
    ? {
        disabled: !canSearch,
        onSearch: () => {
          // A second tap while a search runs does nothing (the button is disabled too).
          if (canSearch && request !== null) run(request);
        },
        note:
          unsupported !== null ? (
            <p className="route-card__warning" role="status">
              {t(UNSUPPORTED_TEXT[unsupported])}
            </p>
          ) : (
            <p className="route-card__note">{t("flights.search_note")}</p>
          ),
      }
    : undefined;

  if (panel === "swiss_airport" && swissAirports !== null) {
    return (
      <SwissAirportChoice
        airports={swissAirports}
        selected={form.swissAirport}
        onSelect={(place) => dispatch({ type: "choose_swiss_airport", place })}
        onClose={closePanel}
      />
    );
  }
  if (panel === "other_place") {
    return (
      <PlacePicker
        endpoint={form.direction === "from_switzerland" ? "to" : "from"}
        client={client}
        onSelect={(place) => dispatch({ type: "choose_other_place", place })}
        onClose={closePanel}
        onSessionError={onSessionError}
      />
    );
  }

  const datePanel = panel === "departure_date" || panel === "return_date";
  return (
    <>
      <RouteCard
        form={form}
        swissList={swissList}
        notes={notes}
        swissFieldRef={swissField}
        otherFieldRef={otherField}
        onDirection={(direction) => dispatch({ type: "set_direction", direction })}
        onReverse={() => dispatch({ type: "reverse_direction" })}
        onPickSwiss={() => dispatch({ type: "open_panel", panel: "swiss_airport" })}
        onPickOther={() => dispatch({ type: "open_panel", panel: "other_place" })}
        onRetrySwissList={onRetrySwissList}
        modeToggle={modeToggle}
        search={searchAction}
      >
        <TripTypeToggle
          value={form.tripType}
          onChange={(tripType) => dispatch({ type: "set_trip_type", tripType, today })}
        />
        <DateFields
          tripType={form.tripType}
          departureDate={form.departureDate}
          returnDate={form.returnDate}
          departureNote={noteFor(errors.departureDate, "form.required.departure", t)}
          returnNote={noteFor(errors.returnDate, "form.required.return", t)}
          departureRef={departureField}
          returnRef={returnField}
          onPickDeparture={() => dispatch({ type: "open_panel", panel: "departure_date" })}
          onPickReturn={() => dispatch({ type: "open_panel", panel: "return_date" })}
        />
        <PassengersField
          ref={passengersField}
          passengers={form.passengers}
          cabin={form.cabin}
          onPick={() => dispatch({ type: "open_panel", panel: "passengers" })}
        />
      </RouteCard>
      {flightsEnabled ? (
        <div className="flight-results__area" aria-live="polite">
          {results.status === "loading" ? (
            <p className="picker__hint" role="status">
              {t("flights.searching")}
            </p>
          ) : null}
          {results.status === "error" ? (
            <div className="inline-error" role="alert">
              <p>{t(errorText(results))}</p>
              {results.retryable ? (
                <button type="button" className="button button--ghost" onClick={() => run(results.query)}>
                  {t("action.retry")}
                </button>
              ) : null}
            </div>
          ) : null}
          {results.status === "done" ? <FlightEstimateList result={visibleEstimates(results.result, today)} /> : null}
        </div>
      ) : null}
      {datePanel ? (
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
      {panel === "passengers" ? (
        <PassengersSheet
          passengers={form.passengers}
          cabin={form.cabin}
          onCount={(category, count) => dispatch({ type: "set_passengers", category, count })}
          onCabin={(cabin) => dispatch({ type: "set_cabin", cabin })}
          onClose={closePanel}
        />
      ) : null}
    </>
  );
}
