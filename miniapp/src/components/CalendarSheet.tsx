import { useState } from "react";

import {
  addMonths,
  compareIsoDates,
  monthOf,
  monthWeeks,
  type DateRange,
  type IsoDate,
} from "../features/flights/dates";
import { dayOfMonth, formatDateLong, formatMonth, weekdayNames } from "../i18n/format";
import { useI18n } from "../i18n/i18n";
import { BottomSheet } from "./BottomSheet";
import { ChevronIcon } from "./Icons";

interface CalendarSheetProps {
  title: string;
  /** The days that can be chosen (both included); all others are disabled. */
  range: DateRange;
  selected: IsoDate | null;
  /** Today in Zurich, marked in the calendar. */
  today: IsoDate;
  /** The departure date, marked while the return date is chosen. */
  departure?: IsoDate | null;
  onSelect: (date: IsoDate) => void;
  onClose: () => void;
}

function inRange(date: IsoDate, range: DateRange): boolean {
  return compareIsoDates(date, range.min) >= 0 && compareIsoDates(date, range.max) <= 0;
}

/**
 * A month calendar in a bottom sheet: weeks start on Monday, month and
 * weekday names are in the interface language, days outside `range` (in the past, after
 * today + 365 days, a return before the departure) cannot be chosen. Months can be
 * browsed only within the range.
 */
export function CalendarSheet({ title, range, selected, today, departure = null, onSelect, onClose }: CalendarSheetProps) {
  const { t, language } = useI18n();
  const first = monthOf(range.min);
  const last = monthOf(range.max);
  const [month, setMonth] = useState(() => (selected !== null && inRange(selected, range) ? monthOf(selected) : first));
  const shown = month < first ? first : month > last ? last : month;
  const days = weekdayNames(language);

  return (
    <BottomSheet title={title} onClose={onClose}>
      <div className="calendar">
        <div className="calendar__header">
          <button
            type="button"
            className="icon-button"
            onClick={() => setMonth(addMonths(shown, -1))}
            disabled={shown <= first}
            aria-label={t("calendar.prev")}
          >
            <ChevronIcon direction="left" />
          </button>
          <h3 className="calendar__month" aria-live="polite">
            {formatMonth(shown, language)}
          </h3>
          <button
            type="button"
            className="icon-button"
            onClick={() => setMonth(addMonths(shown, 1))}
            disabled={shown >= last}
            aria-label={t("calendar.next")}
          >
            <ChevronIcon direction="right" />
          </button>
        </div>
        <table className="calendar__grid" aria-label={formatMonth(shown, language)}>
          <thead>
            <tr>
              {days.map((day) => (
                <th key={day} scope="col">
                  {day}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {monthWeeks(shown).map((week, index) => (
              <tr key={index}>
                {week.map((date, cell) =>
                  date === null ? (
                    <td key={cell} />
                  ) : (
                    <td key={cell}>
                      <button
                        type="button"
                        className={[
                          "calendar__day",
                          date === selected ? "calendar__day--selected" : "",
                          date === departure ? "calendar__day--departure" : "",
                        ]
                          .filter(Boolean)
                          .join(" ")}
                        disabled={!inRange(date, range)}
                        aria-pressed={date === selected}
                        aria-current={date === today ? "date" : undefined}
                        aria-label={formatDateLong(date, language)}
                        onClick={() => onSelect(date)}
                      >
                        {dayOfMonth(date)}
                      </button>
                    </td>
                  ),
                )}
              </tr>
            ))}
          </tbody>
        </table>
        <p className="picker__note">{t("calendar.note")}</p>
      </div>
    </BottomSheet>
  );
}
