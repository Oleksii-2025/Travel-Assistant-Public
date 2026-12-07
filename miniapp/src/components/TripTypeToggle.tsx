import type { TripType } from "../features/flights/searchForm";
import { useRadioKeys } from "../hooks/useRadioKeys";
import { useI18n } from "../i18n/i18n";
import type { MessageKey } from "../i18n/messages";

const TRIP_TYPES: readonly TripType[] = ["one_way", "round_trip"];

const TRIP_LABELS: Record<TripType, MessageKey> = {
  one_way: "trip.one_way",
  round_trip: "trip.round_trip",
};

interface TripTypeToggleProps {
  value: TripType;
  onChange: (tripType: TripType) => void;
}

/** One way / round trip; arrows, Home and End with a roving tabindex. */
export function TripTypeToggle({ value, onChange }: TripTypeToggleProps) {
  const { t } = useI18n();
  const keys = useRadioKeys(TRIP_TYPES, onChange);
  return (
    <div className="segmented segmented--two" role="radiogroup" aria-label={t("trip.label")}>
      {TRIP_TYPES.map((option) => (
        <button
          key={option}
          ref={keys.register(option)}
          type="button"
          role="radio"
          aria-checked={value === option}
          tabIndex={value === option ? 0 : -1}
          className={value === option ? "segmented__item segmented__item--active" : "segmented__item"}
          onClick={() => onChange(option)}
          onKeyDown={(event) => keys.onKeyDown(event, option)}
        >
          {t(TRIP_LABELS[option])}
        </button>
      ))}
    </div>
  );
}
