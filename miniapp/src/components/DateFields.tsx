import { useId, type Ref } from "react";

import type { IsoDate } from "../features/flights/dates";
import type { TripType } from "../features/flights/searchForm";
import { formatDate, formatDateLong } from "../i18n/format";
import { useI18n } from "../i18n/i18n";
import { CalendarIcon } from "./Icons";
import { FieldNoteText, type FieldNote } from "./RouteCard";

interface DateFieldsProps {
  tripType: TripType;
  departureDate: IsoDate | null;
  returnDate: IsoDate | null;
  /** The label of the departure date; by default the flight one ("Abflugdatum"). */
  departureLabel?: string;
  /** A hint (empty) or an error (a date now in the past) under each field. */
  departureNote?: FieldNote | null;
  returnNote?: FieldNote | null;
  /** The two date buttons, for focus to come back to them. */
  departureRef?: Ref<HTMLButtonElement>;
  returnRef?: Ref<HTMLButtonElement>;
  onPickDeparture: () => void;
  onPickReturn: () => void;
}

function DateField({
  label,
  value,
  note,
  onPick,
  ref,
}: {
  label: string;
  value: IsoDate | null;
  note: FieldNote | null;
  onPick: () => void;
  ref?: Ref<HTMLButtonElement>;
}) {
  const { t, language } = useI18n();
  const noteId = useId();
  return (
    <div className="date-fields__item">
      <button
        ref={ref}
        type="button"
        className="place-field date-field"
        onClick={onPick}
        aria-label={`${label}: ${value ? formatDateLong(value, language) : t("dates.choose")}`}
        aria-describedby={note ? noteId : undefined}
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
      {note ? <FieldNoteText id={noteId} note={note} /> : null}
    </div>
  );
}

/**
 * The departure date and, for a round trip only, the return date. A return
 * date kept while the trip is one-way is not shown (and not searched with).
 */
export function DateFields({
  tripType,
  departureDate,
  returnDate,
  departureLabel,
  departureNote = null,
  returnNote = null,
  departureRef,
  returnRef,
  onPickDeparture,
  onPickReturn,
}: DateFieldsProps) {
  const { t } = useI18n();
  return (
    <div className="date-fields">
      <DateField
        ref={departureRef}
        label={departureLabel ?? t("dates.departure")}
        value={departureDate}
        note={departureNote}
        onPick={onPickDeparture}
      />
      {tripType === "round_trip" ? (
        <DateField ref={returnRef} label={t("dates.return")} value={returnDate} note={returnNote} onPick={onPickReturn} />
      ) : null}
    </div>
  );
}
