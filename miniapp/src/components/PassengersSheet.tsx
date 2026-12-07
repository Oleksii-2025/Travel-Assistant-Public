import { useId, useRef, type KeyboardEvent } from "react";

import {
  MAX_PASSENGERS,
  PASSENGER_CATEGORIES,
  canStep,
  totalPassengers,
  type PassengerCategory,
  type Passengers,
} from "../features/flights/passengers";
import { CABINS, type Cabin } from "../features/flights/searchForm";
import { useI18n } from "../i18n/i18n";
import type { MessageKey } from "../i18n/messages";
import { BottomSheet } from "./BottomSheet";
import { MinusIcon, PlusIcon } from "./Icons";
import { CABIN_LABELS } from "./PassengersField";

const CATEGORY_TEXT: Record<PassengerCategory, { name: MessageKey; age: MessageKey }> = {
  adults: { name: "passengers.adults", age: "passengers.adults_age" },
  children: { name: "passengers.children", age: "passengers.children_age" },
  infants: { name: "passengers.infants", age: "passengers.infants_age" },
};

interface PassengersSheetProps {
  passengers: Passengers;
  cabin: Cabin;
  /** Sets one category's count; the reducer refuses a count that breaks the rules. */
  onCount: (category: PassengerCategory, count: number) => void;
  onCabin: (cabin: Cabin) => void;
  onClose: () => void;
}

function Counter({
  category,
  passengers,
  onCount,
}: {
  category: PassengerCategory;
  passengers: Passengers;
  onCount: (category: PassengerCategory, count: number) => void;
}) {
  const { t } = useI18n();
  const labelId = useId();
  const name = t(CATEGORY_TEXT[category].name);
  const count = passengers[category];
  return (
    <div className="counter" role="group" aria-labelledby={labelId}>
      <span className="counter__text">
        <span id={labelId} className="counter__name">
          {name}
        </span>
        <span className="counter__age">{t(CATEGORY_TEXT[category].age)}</span>
      </span>
      <span className="counter__controls">
        {/* Enabled only for a step the reducer accepts (passengers.ts: one set of rules). */}
        <button
          type="button"
          className="counter__button"
          disabled={!canStep(passengers, category, -1)}
          aria-label={t("passengers.remove", { category: name })}
          onClick={() => onCount(category, count - 1)}
        >
          <MinusIcon />
        </button>
        <output className="counter__value" aria-live="polite" aria-label={`${name}: ${count}`}>
          {count}
        </output>
        <button
          type="button"
          className="counter__button"
          disabled={!canStep(passengers, category, 1)}
          aria-label={t("passengers.add", { category: name })}
          onClick={() => onCount(category, count + 1)}
        >
          <PlusIcon />
        </button>
      </span>
    </div>
  );
}

/**
 * Passengers and class in a bottom sheet. Changes apply at once and touch
 * only the passengers or the class (route, direction, trip type and dates stay). When a
 * "+" or "−" is unavailable because of a limit, the limit is said in words.
 */
export function PassengersSheet({ passengers, cabin, onCount, onCabin, onClose }: PassengersSheetProps) {
  const { t } = useI18n();
  const atMaximum = totalPassengers(passengers) >= MAX_PASSENGERS;
  const infantsAtLimit = passengers.infants > 0 && passengers.infants >= passengers.adults;
  const cabinButtons = useRef<Partial<Record<Cabin, HTMLButtonElement | null>>>({});

  function onCabinKey(event: KeyboardEvent<HTMLButtonElement>, current: Cabin) {
    const index = CABINS.indexOf(current);
    let target: number;
    switch (event.key) {
      case "ArrowRight":
      case "ArrowDown":
        target = (index + 1) % CABINS.length;
        break;
      case "ArrowLeft":
      case "ArrowUp":
        target = (index - 1 + CABINS.length) % CABINS.length;
        break;
      case "Home":
        target = 0;
        break;
      case "End":
        target = CABINS.length - 1;
        break;
      default:
        return;
    }
    const next = CABINS[target];
    if (next === undefined) return;
    event.preventDefault();
    onCabin(next);
    cabinButtons.current[next]?.focus();
  }

  return (
    <BottomSheet title={t("passengers.title")} onClose={onClose}>
      <div className="counters">
        {PASSENGER_CATEGORIES.map((category) => (
          <Counter key={category} category={category} passengers={passengers} onCount={onCount} />
        ))}
      </div>
      {atMaximum || infantsAtLimit ? (
        <ul className="counters__limits" aria-live="polite">
          {atMaximum ? <li>{t("passengers.max")}</li> : null}
          {infantsAtLimit ? <li>{t("passengers.infants_limit")}</li> : null}
        </ul>
      ) : null}
      <div className="segmented segmented--two" role="radiogroup" aria-label={t("cabin.label")}>
        {CABINS.map((option) => (
          <button
            key={option}
            ref={(element) => {
              cabinButtons.current[option] = element;
            }}
            type="button"
            role="radio"
            aria-checked={cabin === option}
            tabIndex={cabin === option ? 0 : -1}
            className={cabin === option ? "segmented__item segmented__item--active" : "segmented__item"}
            onClick={() => onCabin(option)}
            onKeyDown={(event) => onCabinKey(event, option)}
          >
            {t(CABIN_LABELS[option])}
          </button>
        ))}
      </div>
      <button type="button" className="button button--primary button--block" onClick={onClose}>
        {t("passengers.done")}
      </button>
    </BottomSheet>
  );
}
