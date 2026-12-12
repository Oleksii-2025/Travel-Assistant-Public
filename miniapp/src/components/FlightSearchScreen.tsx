import { useEffect, useRef, type Dispatch, type ReactNode } from "react";

import type { ApiClient } from "../api/client";
import type { ApiErrorKind } from "../api/errors";
import type { Place } from "../api/types";
import { departureRange, returnRange, type IsoDate } from "../features/flights/dates";
import { swissCodes } from "../features/flights/places";
import type { Panel, SearchAction, SearchState } from "../features/flights/searchForm";
import { validateSearchForm, type FieldError } from "../features/flights/validation";
import { useI18n } from "../i18n/i18n";
import type { MessageKey } from "../i18n/messages";
import { CalendarSheet } from "./CalendarSheet";
import { DateFields } from "./DateFields";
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
}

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
 * to the field that opened it.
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
}: FlightSearchScreenProps) {
  const { t } = useI18n();
  const { form, panel } = search;
  const closePanel = () => dispatch({ type: "close_panel" });
  const swissAirports = swissList.status === "ready" ? swissList.airports : null;

  // The Swiss side is judged only once the backend's list is there: while it loads or
  // failed, the field is disabled and its own message says why (no hint, no error).
  const { errors } = validateSearchForm(form, { today, swiss: swissCodes(swissAirports ?? []) });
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
