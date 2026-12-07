import type { IsoDate } from "../features/flights/dates";
import type { TripType } from "../features/flights/searchForm";
import { formatDate, formatDateLong } from "../i18n/format";
import { useI18n } from "../i18n/i18n";
import { CalendarIcon } from "./Icons";

interface DateFieldsProps {
  tripType: TripType;
  departureDate: IsoDate | null;
  returnDate: IsoDate | null;
  onPickDeparture: () => void;
  onPickReturn: () => void;
}

function DateField({ label, value, onPick }: { label: string; value: IsoDate | null; onPick: () => void }) {
  const { t, language } = useI18n();
  return (
    <button
      type="button"
      className="place-field date-field"
      onClick={onPick}
      aria-label={`${label}: ${value ? formatDateLong(value, language) : t("dates.choose")}`}
    >
      <span className="place-field__icon">
        <CalendarIcon />
      </span>
      <span className="place-field__text">
        <span className="place-field__label">{label}</span>
        {value ? (
          <span className="place-field__value">{formatDate(value, language)}</span>
        ) : (
          <span className="place-field__placeholder">{t("dates.choose")}</span>
        )}
      </span>
    </button>
  );
}

/**
 * The departure date and, for a round trip only, the return date. A return
 * date kept while the trip is one-way is not shown (and not searched with).
 */
export function DateFields({ tripType, departureDate, returnDate, onPickDeparture, onPickReturn }: DateFieldsProps) {
  const { t } = useI18n();
  return (
    <div className="date-fields">
      <DateField label={t("dates.departure")} value={departureDate} onPick={onPickDeparture} />
      {tripType === "round_trip" ? (
        <DateField label={t("dates.return")} value={returnDate} onPick={onPickReturn} />
      ) : null}
    </div>
  );
}
