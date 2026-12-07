import type { Ref } from "react";

import { totalPassengers, type Passengers } from "../features/flights/passengers";
import type { Cabin } from "../features/flights/searchForm";
import { useI18n } from "../i18n/i18n";
import type { MessageKey } from "../i18n/messages";
import { PersonIcon } from "./Icons";

export const CABIN_LABELS: Record<Cabin, MessageKey> = {
  economy: "cabin.economy",
  business: "cabin.business",
};

interface PassengersFieldProps {
  passengers: Passengers;
  cabin: Cabin;
  onPick: () => void;
  /** The button, for focus to come back here when the sheet closes. */
  ref?: Ref<HTMLButtonElement>;
}

/**
 * The passengers and class of the search, opening `PassengersSheet`. The
 * summary is neutral, "Passengers: 3 · Economy" (project decision: no declension).
 */
export function PassengersField({ passengers, cabin, onPick, ref }: PassengersFieldProps) {
  const { t } = useI18n();
  const label = t("passengers.title");
  const summary = t("passengers.summary", {
    count: String(totalPassengers(passengers)),
    cabin: t(CABIN_LABELS[cabin]),
  });
  return (
    <button
      ref={ref}
      type="button"
      className="place-field passengers-field"
      onClick={onPick}
      aria-label={`${label}: ${summary}`}
    >
      <span className="place-field__icon">
        <PersonIcon />
      </span>
      <span className="place-field__text">
        <span className="place-field__label">{label}</span>
        <span className="place-field__value">{summary}</span>
      </span>
    </button>
  );
}
