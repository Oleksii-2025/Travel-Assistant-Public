import { useRadioKeys } from "../hooks/useRadioKeys";
import { useI18n } from "../i18n/i18n";
import type { MessageKey } from "../i18n/messages";

export type SearchMode = "flights" | "trains";

const MODES: readonly SearchMode[] = ["flights", "trains"];

const MODE_LABELS: Record<SearchMode, MessageKey> = {
  flights: "mode.flights",
  trains: "mode.trains",
};

/**
 * Flights / Trains, shown only while the train search is switched on
 * (`VITE_TRAINS_ENABLED`). Same segmented control and keyboard as the trip type switch.
 */
export function ModeToggle({ value, onChange }: { value: SearchMode; onChange: (mode: SearchMode) => void }) {
  const { t } = useI18n();
  const keys = useRadioKeys(MODES, onChange);
  return (
    <div className="segmented segmented--two mode-toggle" role="radiogroup" aria-label={t("mode.label")}>
      {MODES.map((option) => (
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
          {t(MODE_LABELS[option])}
        </button>
      ))}
    </div>
  );
}
