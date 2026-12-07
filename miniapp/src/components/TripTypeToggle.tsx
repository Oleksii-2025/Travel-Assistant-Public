import type { TripType } from "../features/flights/searchForm";
import { useI18n } from "../i18n/i18n";

interface TripTypeToggleProps {
  value: TripType;
  onChange: (tripType: TripType) => void;
}

export function TripTypeToggle({ value, onChange }: TripTypeToggleProps) {
  const { t } = useI18n();
  const options: { value: TripType; label: string }[] = [
    { value: "one_way", label: t("trip.one_way") },
    { value: "round_trip", label: t("trip.round_trip") },
  ];
  return (
    <div className="segmented segmented--two" role="radiogroup" aria-label={t("trip.label")}>
      {options.map((option) => (
        <button
          key={option.value}
          type="button"
          role="radio"
          aria-checked={value === option.value}
          className={value === option.value ? "segmented__item segmented__item--active" : "segmented__item"}
          onClick={() => onChange(option.value)}
        >
          {option.label}
        </button>
      ))}
    </div>
  );
}
