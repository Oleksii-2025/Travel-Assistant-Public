import { useId, type ReactNode, type Ref } from "react";

import type { ApiErrorKind } from "../api/errors";
import type { Place } from "../api/types";
import type { Direction, SearchForm } from "../features/flights/searchForm";
import { useRadioKeys } from "../hooks/useRadioKeys";
import { useI18n } from "../i18n/i18n";
import type { MessageKey } from "../i18n/messages";
import { CityIcon, PlaneIcon, SwapIcon } from "./Icons";

/** Which end of the route a place picker fills (its title: departure or destination). */
export type Endpoint = "from" | "to";

/** Loading of the backend's Swiss departure airports. */
export type SwissListState =
  | { status: "loading" }
  | { status: "ready" }
  | { status: "error"; kind: ApiErrorKind };

/**
 * What a form field shows under it: a neutral hint for an empty required
 * field, or an error for a conflict. The field points to it with `aria-describedby`; only
 * an error is an alert (an `aria-invalid` would not fit: the fields are buttons).
 */
export interface FieldNote {
  kind: "hint" | "error";
  text: string;
}

/** A field's note under it, with the id its field is described by. */
export function FieldNoteText({ id, note }: { id: string; note: FieldNote }) {
  return note.kind === "error" ? (
    <p id={id} className="field-note field-note--error" role="alert">
      {note.text}
    </p>
  ) : (
    <p id={id} className="field-note">
      {note.text}
    </p>
  );
}

/** The notes of the route, from the form's validation. */
export interface RouteNotes {
  swiss: FieldNote | null;
  other: FieldNote | null;
  /** Departure and destination are the same place: shown as `route.same`. */
  samePlace: boolean;
}

const NO_NOTES: RouteNotes = { swiss: null, other: null, samePlace: false };

const DIRECTIONS: readonly Direction[] = ["from_switzerland", "to_switzerland"];

const DIRECTION_LABELS: Record<Direction, MessageKey> = {
  from_switzerland: "route.from_switzerland",
  to_switzerland: "route.to_switzerland",
};

interface RouteCardProps {
  form: Pick<SearchForm, "direction" | "swissAirport" | "otherPlace">;
  swissList: SwissListState;
  /** Hints and errors of the two places; none by default. */
  notes?: RouteNotes;
  onDirection: (direction: Direction) => void;
  /** The swap button: the same two places, the other direction. */
  onReverse: () => void;
  onPickSwiss: () => void;
  onPickOther: () => void;
  onRetrySwissList: () => void;
  /** The two place buttons, for focus to come back to them. */
  swissFieldRef?: Ref<HTMLButtonElement>;
  otherFieldRef?: Ref<HTMLButtonElement>;
  /** The rest of the form, between the route and the search button (trip type
   * and dates). */
  children?: ReactNode;
  /** The Flights / Trains switch, first in the card. */
  modeToggle?: ReactNode;
  /** The flight search (VITE_FLIGHTS_ENABLED on): the button runs
   * `onSearch` unless `disabled`, and `note` replaces the "not available yet" note.
   * Without it the card is exactly as before: a disabled button and that note. */
  search?: { onSearch: () => void; disabled: boolean; note: ReactNode };
}

function PlaceField({
  label,
  place,
  placeholder,
  disabled = false,
  describedBy,
  onPick,
  ref,
}: {
  label: string;
  place: Place | null;
  placeholder: string;
  disabled?: boolean;
  describedBy?: string;
  onPick: () => void;
  ref?: Ref<HTMLButtonElement>;
}) {
  const { t } = useI18n();
  const kind = place ? t(place.kind === "city" ? "picker.city" : "picker.airport") : null;
  return (
    <button
      ref={ref}
      type="button"
      className="place-field"
      onClick={onPick}
      disabled={disabled}
      aria-label={`${label}: ${place ? `${place.display_name}, ${kind}` : placeholder}`}
      aria-describedby={describedBy}
    >
      <span className="place-field__icon">
        {place?.kind === "city" ? <CityIcon /> : <PlaneIcon />}
      </span>
      <span className="place-field__text">
        <span className="place-field__label">{label}</span>
        {place ? (
          <>
            <span className="place-field__value" lang={place.display_lang}>
              {place.name}
            </span>
            <span className="place-field__meta">
              <span className="code-badge">{place.code}</span>
              {kind} · {place.country}
            </span>
          </>
        ) : (
          <span className="place-field__placeholder">{placeholder}</span>
        )}
      </span>
    </button>
  );
}

function swissErrorBody(kind: ApiErrorKind): MessageKey {
  if (kind === "network") return "status.network.body";
  if (kind === "rate_limited") return "status.rate_limited.body";
  return "status.unavailable.body";
}

/**
 * The route, as in the bot: a direction, one of the backend's Swiss
 * departure airports and any other place of the catalog. Whether the two places are the
 * same comes from the form's validation (`notes`), not from a check of its own. Without
 * `search` (flight estimates switched off) the search button stays disabled and nothing
 * about prices is shown or simulated; with it the button runs the flight estimates search.
 *
 */
export function RouteCard({
  form,
  swissList,
  notes = NO_NOTES,
  onDirection,
  onReverse,
  onPickSwiss,
  onPickOther,
  onRetrySwissList,
  swissFieldRef,
  otherFieldRef,
  children,
  modeToggle = null,
  search,
}: RouteCardProps) {
  const { t } = useI18n();
  const ids = useId();
  const { direction, swissAirport, otherPlace } = form;
  const fromSwitzerland = direction === "from_switzerland";
  const directionKeys = useRadioKeys(DIRECTIONS, onDirection);
  const swissNoteId = `${ids}-swiss-note`;
  const otherNoteId = `${ids}-other-note`;
  const sameId = `${ids}-same`;

  const swissField = (label: string) => (
    <PlaceField
      ref={swissFieldRef}
      label={label}
      place={swissAirport}
      placeholder={t(swissList.status === "loading" ? "route.swiss_loading" : "route.choose_swiss")}
      disabled={swissList.status !== "ready"}
      describedBy={notes.swiss ? swissNoteId : undefined}
      onPick={onPickSwiss}
    />
  );
  const otherField = (label: string) => (
    <PlaceField
      ref={otherFieldRef}
      label={label}
      place={otherPlace}
      placeholder={t("route.choose")}
      describedBy={notes.samePlace ? sameId : notes.other ? otherNoteId : undefined}
      onPick={onPickOther}
    />
  );
  const swissNote = notes.swiss ? <FieldNoteText key="swiss" id={swissNoteId} note={notes.swiss} /> : null;
  const otherNote = notes.other ? <FieldNoteText key="other" id={otherNoteId} note={notes.other} /> : null;

  return (
    <section className="card route-card" aria-labelledby="route-title">
      {modeToggle}
      <h2 id="route-title" className="card__title">
        {t("route.title")}
      </h2>
      <div className="segmented segmented--two route-card__direction" role="radiogroup" aria-label={t("route.direction")}>
        {DIRECTIONS.map((option) => (
          <button
            key={option}
            ref={directionKeys.register(option)}
            type="button"
            role="radio"
            aria-checked={direction === option}
            tabIndex={direction === option ? 0 : -1}
            className={direction === option ? "segmented__item segmented__item--active" : "segmented__item"}
            onClick={() => onDirection(option)}
            onKeyDown={(event) => directionKeys.onKeyDown(event, option)}
          >
            {t(DIRECTION_LABELS[option])}
          </button>
        ))}
      </div>
      <div className="route-card__fields">
        {fromSwitzerland ? swissField(t("route.from")) : otherField(t("route.from"))}
        <button
          type="button"
          className="swap-button"
          onClick={onReverse}
          aria-label={t("route.swap")}
          title={t("route.swap")}
        >
          <SwapIcon />
        </button>
        {fromSwitzerland ? otherField(t("route.to")) : swissField(t("route.to"))}
      </div>
      {/* Under the two fields (not between them, where the swap button sits), in route order. */}
      {swissNote || otherNote ? (
        <div className="field-notes">{fromSwitzerland ? [swissNote, otherNote] : [otherNote, swissNote]}</div>
      ) : null}
      {swissList.status === "error" ? (
        <div className="inline-error" role="alert">
          <p>{t("route.swiss_error")}</p>
          <p>{t(swissErrorBody(swissList.kind))}</p>
          <button type="button" className="button button--ghost" onClick={onRetrySwissList}>
            {t("action.retry")}
          </button>
        </div>
      ) : null}
      {notes.samePlace ? (
        <p id={sameId} className="route-card__warning" role="alert">
          {t("route.same")}
        </p>
      ) : null}
      {children}
      {search === undefined ? (
        <>
          {/* Flight estimates switched off (VITE_FLIGHTS_ENABLED, the default): the button
              stays disabled and no prices or offers are shown or simulated. */}
          <button type="button" className="button button--primary button--block" disabled>
            {t("route.search")}
          </button>
          <p className="route-card__note">{t("route.search_soon")}</p>
        </>
      ) : (
        <>
          <button
            type="button"
            className="button button--primary button--block"
            disabled={search.disabled}
            onClick={search.onSearch}
          >
            {t("route.search")}
          </button>
          {search.note}
        </>
      )}
    </section>
  );
}
