import { useEffect, useId, useRef, type Dispatch, type ReactNode } from "react";

import { isOutLink, type ApiClient } from "../api/client";
import { ApiError, SESSION_ERRORS, isAbortError, type ApiErrorKind } from "../api/errors";
import type { FlightEstimatesRequest, FlightObservationsRequest } from "../api/types";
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
import {
  NO_PARTNER_LINK,
  linkStateQuery,
  partnerLinkBlock,
  partnerLinkRequest,
  type LinkBlock,
  samePartnerRequest,
  type PartnerLinkState,
} from "../features/flights/partnerLink";
import {
  NO_OBSERVATIONS,
  observationRequest,
  sameObservationRequest,
  type ObservationResults,
} from "../features/flights/observations";
import { swissCodes } from "../features/flights/places";
import { routeEndpoints, totalPassengers, type Panel, type SearchAction, type SearchState } from "../features/flights/searchForm";
import { validateSearchForm, type FieldError } from "../features/flights/validation";
import { useScrollToResults } from "../hooks/useScrollToResults";
import { formatDate } from "../i18n/format";
import { useI18n } from "../i18n/i18n";
import type { MessageKey } from "../i18n/messages";
import { CalendarSheet } from "./CalendarSheet";
import { DateFields } from "./DateFields";
import { FlightEstimateList } from "./FlightEstimateList";
import { FlightObservationList } from "./FlightObservationList";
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
  /** A website guest: names follow the header language, there are no settings. */
  guest?: boolean;
  /** The flight estimates search: the build switch VITE_FLIGHTS_ENABLED.
   * Off (the default): the form is exactly as before, its search button disabled. */
  flightsEnabled?: boolean;
  /** The last search, kept by the app (like the train results) across the settings. */
  results?: FlightResults;
  onResults?: (results: FlightResults) => void;
  /** The Aviasales partner link: the build switch VITE_PARTNER_LINKS_ENABLED.
   * Off (the default): no request, no button. Needs `flightsEnabled` (the search button). */
  partnerLinksEnabled?: boolean;
  /** The search link: it has its own request, label and note (a partner link or the
   * plain search page, as the backend says) and stands above the cached observations. */
  directLink?: boolean;
  /** The link of the last search, kept by the app like the estimates. */
  partnerLink?: PartnerLinkState;
  onPartnerLink?: (link: PartnerLinkState) => void;
  /** Opens a signed `/out` link outside the Mini App (Telegram's `openLink`). */
  onOpenLink?: (url: string) => void;
  /** Flight observations: the build switch VITE_FLIGHT_OBSERVATIONS_ENABLED,
   * effective only with `flightsEnabled`. Off (the default): nothing below changes. On:
   * the search asks for observations (economy, one way or round trip) instead of
   * estimates; Business keeps its note. */
  observationsEnabled?: boolean;
  observations?: ObservationResults;
  onObservations?: (results: ObservationResults) => void;
}

const UNSUPPORTED_TEXT: Record<UnsupportedMode, MessageKey> = {
  cabin: "flights.unsupported.cabin",
  trip_type: "flights.unsupported.trip_type",
  both: "flights.unsupported.both",
};

/** Why a search gets no Aviasales link. */
const LINK_BLOCK_TEXT: Record<LinkBlock, MessageKey> = {
  same_day: "flights.partner.same_day",
  horizon: "flights.partner.horizon",
};

const UNSUPPORTED_LINK_TEXT: Record<UnsupportedMode, MessageKey> = {
  cabin: "flights.unsupported.cabin.link",
  trip_type: "flights.unsupported.trip_type.link",
  both: "flights.unsupported.both.link",
};

/** What a failed search says: never a code, a URL or anything the server sent. */
function errorText(
  results: Pick<Extract<FlightResults, { status: "error" }>, "kind" | "httpStatus" | "code" | "retryable">,
): MessageKey {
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
 * The flight search form: the route card with trip type, dates and passengers, the place
 * choices and the sheets over it. The form itself lives in the app's reducer, so it survives
 * the pickers, the sheets and the Settings screen. Validation runs on every render (nothing is
 * stored): hints for empty fields, errors for conflicts. When a panel closes, focus goes back
 * to the field that opened it. The search button stays disabled unless the flight estimates
 * are switched on (VITE_FLIGHTS_ENABLED): then it searches cached estimates for economy one
 * way only (business or a round trip get a note and no request), and the results show under
 * the card. With `partnerLinksEnabled` on, the same tap on the search button (an explicit
 * action of the user, never a render or an automatic update) also asks the backend once for
 * the Aviasales partner link of the form's search. The button "Open on Aviasales" appears
 * under the results — or under the error of an estimates search that failed — only once a
 * signed `/out` link for exactly that search is there; a tap opens it at once through
 * `onOpenLink`. No link, an error or a changed form: no button and no message. The backend
 * saying "switched off" (503, not retryable) stops further requests for the session. What the
 * estimates cannot do — a return trip, Business — the Aviasales link still can. A return on
 * the same day gets no link and says why. Without the partner link nothing changes: those
 * modes keep their note and a disabled button. A round trip is searched only through the
 * partner link, so with the flight search on and the link off (the build switch, the backend's
 * `partner_links_available` not yet read, false or unreadable, or a 503 of the link) the Round
 * trip option is disabled at once, before any request, with one line saying that one way still
 * works. One way never depends on the link.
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
  guest = false,
  flightsEnabled = false,
  results = IDLE,
  onResults = ignore,
  partnerLinksEnabled = false,
  directLink = false,
  partnerLink = NO_PARTNER_LINK,
  onPartnerLink = ignore,
  onOpenLink = ignore,
  observationsEnabled = false,
  observations = NO_OBSERVATIONS,
  onObservations = ignore,
}: FlightSearchScreenProps) {
  const { t, language } = useI18n();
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
  // With observations on they replace the estimates (never both, no
  // fallback); a round trip is then supported, Business still is not.
  const observationsOn = flightsEnabled && observationsEnabled;
  const unsupported: UnsupportedMode | null = observationsOn
    ? form.cabin !== "economy"
      ? "cabin"
      : null
    : unsupportedMode(form);
  const request = observationsOn ? null : estimateRequest(form);
  const observationQuery = observationsOn ? observationRequest(form) : null;
  const loading = results.status === "loading" || observations.status === "loading";
  // The partner link of the form's search.
  const linkBlock = partnerLinkBlock(form, today);
  const linkQuery = linkBlock === null ? partnerLinkRequest(form) : null;
  const linkOn = partnerLinksEnabled && partnerLink.status !== "off";
  // No partner link, no round trip (the estimates are one way only).
  const roundTripUnavailable = flightsEnabled && !linkOn && !observationsOn;
  const tripNoteId = useId();
  const linkTitleId = useId();
  const linkLoading = partnerLink.status === "loading";
  // A mode the estimates do not cover: the search asks for the Aviasales link only.
  const linkOnly = linkOn && unsupported !== null && linkQuery !== null;
  const canSearch =
    flightsEnabled &&
    swissAirports !== null &&
    valid &&
    !loading &&
    (request !== null || observationQuery !== null || (linkOnly && !linkLoading));

  // What the search button's own request came to: for a mode only the Aviasales link covers
  // it is the link; otherwise the estimates or observations (a link that comes later under
  // them does not scroll again).
  const searchStatus = unsupported !== null ? partnerLink.status : (observationsOn ? observations : results).status;
  const resultsArea = useScrollToResults(searchStatus, panel !== null);

  // One search at a time: a new one (or leaving the screen) cancels the one in flight.
  const controller = useRef<AbortController | null>(null);
  // The observations search has its own request, cancelled the same way.
  const observationController = useRef<AbortController | null>(null);
  // The partner link has its own request, cancelled the same way.
  const linkController = useRef<AbortController | null>(null);
  useEffect(
    () => () => {
      if (controller.current !== null) {
        controller.current.abort();
        controller.current = null;
      }
      if (linkController.current !== null) {
        linkController.current.abort();
        linkController.current = null;
      }
      if (observationController.current !== null) {
        observationController.current.abort();
        observationController.current = null;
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

  // Observations belong to one route and day(s) as well.
  useEffect(() => {
    if (observations.status === "loading" && observationController.current === null) onObservations(NO_OBSERVATIONS);
  }, [observations.status, onObservations]);
  const shownObservationQuery = observations.status === "idle" ? null : observations.query;
  useEffect(() => {
    if (shownObservationQuery === null || sameObservationRequest(shownObservationQuery, observationQuery)) return;
    if (observationController.current !== null) {
      observationController.current.abort();
      observationController.current = null;
    }
    onObservations(NO_OBSERVATIONS);
  }, [shownObservationQuery, observationQuery, onObservations]);

  // A link belongs to one search: once the form asks for another one (route, dates, cabin
  // or passengers), it is dropped (a request on its way is cancelled), so no button ever
  // opens another search.
  const linkStateFor = linkStateQuery(partnerLink);
  useEffect(() => {
    if (linkStateFor === null || samePartnerRequest(linkStateFor, linkQuery)) return;
    if (linkController.current !== null) {
      linkController.current.abort();
      linkController.current = null;
    }
    onPartnerLink(NO_PARTNER_LINK);
  }, [linkStateFor, linkQuery, onPartnerLink]);
  // A link request cancelled by leaving the screen is not left "loading" either.
  useEffect(() => {
    if (partnerLink.status === "loading" && linkController.current === null) onPartnerLink(NO_PARTNER_LINK);
  }, [partnerLink.status, onPartnerLink]);

  const askForLink = () => {
    if (!linkOn || linkQuery === null) return;
    // The same search: the link it has, or the request on its way, is kept (never asked twice).
    if (
      (partnerLink.status === "ready" || partnerLink.status === "loading") &&
      samePartnerRequest(partnerLink.query, linkQuery)
    ) {
      return;
    }
    linkController.current?.abort();
    const current = new AbortController();
    linkController.current = current;
    const query = linkQuery;
    onPartnerLink({ status: "loading", query });
    (directLink
      ? client.getSearchLink(query, current.signal)
      : client.getPartnerLink(query, current.signal).then((url) => (url === null ? null : { url, partner: true }))
    )
      .then((link) => {
        if (current.signal.aborted) return;
        linkController.current = null;
        onPartnerLink(link === null ? { status: "unavailable", query } : { status: "ready", query, ...link });
      })
      .catch((error: unknown) => {
        if (current.signal.aborted || isAbortError(error)) return;
        linkController.current = null;
        // Switched off, not configured or not approved: no more requests this session.
        // Anything else: no link and one neutral line (never a technical message; the
        // estimates search reports session errors and outages on its own).
        const off = error instanceof ApiError && isFlightsSwitchedOff(error.status, error.retryable);
        onPartnerLink(off ? { status: "off" } : { status: "unavailable", query });
      });
  };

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

  const runObservations = (query: FlightObservationsRequest) => {
    observationController.current?.abort();
    const current = new AbortController();
    observationController.current = current;
    onObservations({ status: "loading", query });
    client
      .getFlightObservations(query, current.signal)
      .then((result) => {
        if (current.signal.aborted) return;
        observationController.current = null;
        // An answer about other days than the ones asked for is never shown as their own.
        if (result.depart_date !== query.depart_date || result.return_date !== query.return_date) {
          onObservations({ status: "error", query, kind: "server", httpStatus: null, code: null, retryable: true });
          return;
        }
        onObservations({ status: "done", query, result });
      })
      .catch((error: unknown) => {
        if (current.signal.aborted || isAbortError(error)) return;
        observationController.current = null;
        const kind: ApiErrorKind = error instanceof ApiError ? error.kind : "server";
        if (SESSION_ERRORS.has(kind)) {
          onObservations(NO_OBSERVATIONS);
          onSessionError(kind);
          return;
        }
        onObservations({
          status: "error",
          query,
          kind,
          httpStatus: error instanceof ApiError ? error.status : null,
          code: error instanceof ApiError ? error.code : null,
          retryable: error instanceof ApiError ? error.retryable : true,
        });
      });
  };

  const linkAhead = directLink && linkOn && linkBlock === null;
  const searchAction = flightsEnabled
    ? {
        disabled: !canSearch,
        onSearch: () => {
          // A second tap while a search runs does nothing (the button is disabled too).
          if (!canSearch) return;
          if (observationQuery !== null) runObservations(observationQuery);
          else if (request !== null) run(request);
          askForLink();
        },
        note:
          unsupported !== null ? (
            <>
              <p
                className={linkOnly && directLink ? "route-card__note route-card__info" : "route-card__warning"}
                role="status"
              >
                {t(linkOnly ? UNSUPPORTED_LINK_TEXT[unsupported] : UNSUPPORTED_TEXT[unsupported])}
              </p>
              {linkOn && linkBlock !== null ? (
                <p className="route-card__note">{t(LINK_BLOCK_TEXT[linkBlock])}</p>
              ) : null}
            </>
          ) : (
            <>
              <p className="route-card__note">{t(linkAhead ? "flights.search_note.link" : "flights.search_note")}</p>
              {linkOn && linkBlock !== null ? (
                <p className="route-card__note">{t(LINK_BLOCK_TEXT[linkBlock])}</p>
              ) : null}
            </>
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
        guest={guest}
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
        guest={guest}
      />
    );
  }

  // After an estimates error too (a timeout, a busy or failing provider) the
  // search can go on at Aviasales: the link is its own request, checked by the backend for
  // exactly this search. Not while the estimates still load.
  const linkShown =
    partnerLinksEnabled &&
    (results.status === "done" ||
      results.status === "error" ||
      observations.status === "done" ||
      observations.status === "error" ||
      unsupported !== null) &&
    linkStateFor !== null &&
    samePartnerRequest(linkStateFor, linkQuery);
  // The website, and wherever the search link is shown: the chosen route in words. The results and the link are dropped as soon as
  // the form asks for another search, so the form's route is always theirs.
  const { origin, destination } = routeEndpoints(form);
  const route =
    (guest || directLink) && origin !== null && destination !== null ? `${origin.display_name} → ${destination.display_name}` : null;
  const linkReady = linkShown && partnerLink.status === "ready" && isOutLink(partnerLink.url);
  const linkAbove = directLink && linkReady;
  const linkArea = linkShown ? (
      <div className="flight-partner">
        {partnerLink.status === "loading" ? (
          <p className="picker__hint" role="status">
            {t("flights.partner.loading")}
          </p>
        ) : null}
        {partnerLink.status === "ready" && isOutLink(partnerLink.url) ? (
          <>
            <button
              type="button"
              className="button button--ghost flight-partner__open"
              onClick={() => {
                if (isOutLink(partnerLink.url)) onOpenLink(partnerLink.url);
              }}
            >
              {t("flights.partner.open")}
            </button>
            <p className="field-note">{t("flights.partner.note")}</p>
          </>
        ) : null}
        {partnerLink.status === "unavailable" ? (
          <p className="field-note">{t("flights.partner.unavailable")}</p>
        ) : null}
      </div>
    ) : null;

  // The block of the search link: a card of its own above the past observations, with the
  // search it opens (route, dates, class, passengers), so the two are not taken for one.
  const searchLinkCard =
    directLink && linkShown ? (
      <section className="card flight-search-link" aria-labelledby={linkTitleId}>
        <div className="flight-search-link__trip">
          <h2 id={linkTitleId} className="card__title">
            {t("flights.direct.title")}
          </h2>
          {route !== null ? <p className="flight-search-link__route">{route}</p> : null}
          <p className="flight-search-link__details">
            {linkStateFor.return_date !== null
              ? t("flights.observations.for_round_trip", {
                  depart: formatDate(linkStateFor.depart_date, language),
                  return: formatDate(linkStateFor.return_date, language),
                })
              : t("flights.observations.for_one_way", { date: formatDate(linkStateFor.depart_date, language) })}
          </p>
          <p className="flight-search-link__details">
            {t("passengers.summary", {
              count: String(totalPassengers(form.passengers)),
              cabin: t(form.cabin === "business" ? "cabin.business" : "cabin.economy"),
            })}
          </p>
        </div>
        {partnerLink.status === "loading" ? (
          <p className="picker__hint" role="status">
            {t("flights.partner.loading")}
          </p>
        ) : null}
        {partnerLink.status === "ready" && isOutLink(partnerLink.url) ? (
          <>
            <button
              type="button"
              className="button button--primary flight-search-link__open"
              onClick={() => {
                if (isOutLink(partnerLink.url)) onOpenLink(partnerLink.url);
              }}
            >
              {t("flights.direct.open")}
            </button>
            <div className="flight-search-link__notes">
              <p className="field-note">{t("flights.direct.note")}</p>
              {partnerLink.partner === true ? <p className="field-note">{t("flights.direct.partner")}</p> : null}
            </div>
          </>
        ) : null}
        {partnerLink.status === "unavailable" ? (
          <p className="field-note">{t("flights.partner.unavailable")}</p>
        ) : null}
        {unsupported !== null && partnerLink.status !== "loading" ? (
          <p className="field-note">{t("flights.direct.no_observations")}</p>
        ) : null}
      </section>
    ) : null;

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
          roundTripUnavailable={roundTripUnavailable}
          unavailableNoteId={tripNoteId}
        />
        {roundTripUnavailable ? (
          <p className="route-card__note" id={tripNoteId}>
            {t("trip.round_trip_unavailable")}
          </p>
        ) : null}
        <div className="trip-fields" data-trip={form.tripType}>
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
        </div>
      </RouteCard>
      {flightsEnabled ? (
        <div ref={resultsArea} className="flight-results__area" aria-live="polite">
          {searchLinkCard}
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
          {results.status === "done" ? (
            <FlightEstimateList result={visibleEstimates(results.result, today)} route={route} linkAbove={linkAbove} />
          ) : null}
          {observations.status === "loading" ? (
            <p className="picker__hint" role="status">
              {t("flights.searching")}
            </p>
          ) : null}
          {observations.status === "error" ? (
            <div className="inline-error" role="alert">
              <p>{t(errorText(observations))}</p>
              {observations.retryable ? (
                <button
                  type="button"
                  className="button button--ghost"
                  onClick={() => runObservations(observations.query)}
                >
                  {t("action.retry")}
                </button>
              ) : null}
            </div>
          ) : null}
          {observations.status === "done" ? (
            <FlightObservationList result={observations.result} route={route} linkAbove={linkAbove} />
          ) : null}
          {directLink ? null : linkArea}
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
