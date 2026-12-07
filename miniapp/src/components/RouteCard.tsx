import type { ReactNode } from "react";

import type { ApiErrorKind } from "../api/errors";
import type { Place } from "../api/types";
import { isSamePlace } from "../features/flights/places";
import type { Direction, SearchForm } from "../features/flights/searchForm";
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

interface RouteCardProps {
  form: Pick<SearchForm, "direction" | "swissAirport" | "otherPlace">;
  swissList: SwissListState;
  onDirection: (direction: Direction) => void;
  /** The swap button: the same two places, the other direction. */
  onReverse: () => void;
  onPickSwiss: () => void;
  onPickOther: () => void;
  onRetrySwissList: () => void;
  /** The rest of the form, between the route and the search button (trip type
   * and dates). */
  children?: ReactNode;
}

function PlaceField({
  label,
  place,
  placeholder,
  disabled = false,
  onPick,
}: {
  label: string;
  place: Place | null;
  placeholder: string;
  disabled?: boolean;
  onPick: () => void;
}) {
  const { t } = useI18n();
  const kind = place ? t(place.kind === "city" ? "picker.city" : "picker.airport") : null;
  return (
    <button
      type="button"
      className="place-field"
      onClick={onPick}
      disabled={disabled}
      aria-label={`${label}: ${place ? `${place.display_name}, ${kind}` : placeholder}`}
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
 * The route, as in the bot: a direction, one of the backend's Swiss departure airports and any
 * other place of the catalog.
 */
export function RouteCard({
  form,
  swissList,
  onDirection,
  onReverse,
  onPickSwiss,
  onPickOther,
  onRetrySwissList,
  children,
}: RouteCardProps) {
  const { t } = useI18n();
  const { direction, swissAirport, otherPlace } = form;
  const same = swissAirport !== null && otherPlace !== null && isSamePlace(swissAirport, otherPlace);
  const fromSwitzerland = direction === "from_switzerland";

  const swissField = (label: string) => (
    <PlaceField
      label={label}
      place={swissAirport}
      placeholder={t(swissList.status === "loading" ? "route.swiss_loading" : "route.choose_swiss")}
      disabled={swissList.status !== "ready"}
      onPick={onPickSwiss}
    />
  );
  const otherField = (label: string) => (
    <PlaceField label={label} place={otherPlace} placeholder={t("route.choose")} onPick={onPickOther} />
  );
  const directions: { value: Direction; label: string }[] = [
    { value: "from_switzerland", label: t("route.from_switzerland") },
    { value: "to_switzerland", label: t("route.to_switzerland") },
  ];

  return (
    <section className="card route-card" aria-labelledby="route-title">
      <h2 id="route-title" className="card__title">
        {t("route.title")}
      </h2>
      <div className="segmented segmented--two route-card__direction" role="radiogroup" aria-label={t("route.direction")}>
        {directions.map((option) => (
          <button
            key={option.value}
            type="button"
            role="radio"
            aria-checked={direction === option.value}
            className={
              direction === option.value ? "segmented__item segmented__item--active" : "segmented__item"
            }
            onClick={() => onDirection(option.value)}
          >
            {option.label}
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
      {swissList.status === "error" ? (
        <div className="inline-error" role="alert">
          <p>{t("route.swiss_error")}</p>
          <p>{t(swissErrorBody(swissList.kind))}</p>
          <button type="button" className="button button--ghost" onClick={onRetrySwissList}>
            {t("action.retry")}
          </button>
        </div>
      ) : null}
      {same ? (
        <p className="route-card__warning" role="alert">
          {t("route.same")}
        </p>
      ) : null}
      {children}
      <button type="button" className="button button--primary button--block" disabled>
        {t("route.search")}
      </button>
      <p className="route-card__note">{t("route.search_soon")}</p>
    </section>
  );
}
