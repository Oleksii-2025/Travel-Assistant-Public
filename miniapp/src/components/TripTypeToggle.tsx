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
  /** Round trip cannot be searched in the app right now: its option stays in
   * view but is disabled, marked as unavailable and described by `unavailableNoteId` (the
   * id of the explanation shown next to the switch). One way is never affected. */
  roundTripUnavailable?: boolean;
  unavailableNoteId?: string;
}

/** One way / round trip; arrows, Home and End with a roving tabindex. */
export function TripTypeToggle({
  value,
  onChange,
  roundTripUnavailable = false,
  unavailableNoteId,
}: TripTypeToggleProps) {
  const { t } = useI18n();
  const isUnavailable = (option: TripType) => roundTripUnavailable && option === "round_trip";
  // The keyboard moves between the options that can be chosen only.
  const enabled = TRIP_TYPES.filter((option) => !isUnavailable(option));
  const keys = useRadioKeys(enabled, onChange);
  // The one option in the tab order: the chosen one, or the first that can be chosen.
  const focusable = enabled.includes(value) ? value : enabled[0];
  return (
    <div className="segmented segmented--two" role="radiogroup" aria-label={t("trip.label")}>
      {TRIP_TYPES.map((option) => {
        const unavailable = isUnavailable(option);
        const classes = ["segmented__item"];
        if (value === option) classes.push("segmented__item--active");
        if (unavailable) classes.push("segmented__item--unavailable");
        return (
          <button
            key={option}
            ref={keys.register(option)}
            type="button"
            role="radio"
            aria-checked={value === option}
            disabled={unavailable}
            aria-describedby={unavailable ? unavailableNoteId : undefined}
            tabIndex={option === focusable ? 0 : -1}
            className={classes.join(" ")}
            onClick={() => {
              if (!unavailable) onChange(option);
            }}
            onKeyDown={(event) => keys.onKeyDown(event, option)}
          >
            {t(TRIP_LABELS[option])}
          </button>
        );
      })}
    </div>
  );
}
