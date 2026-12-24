import { useEffect, useRef, useState } from "react";

import { useRadioKeys } from "../hooks/useRadioKeys";
import { useI18n } from "../i18n/i18n";
import { BottomSheet } from "./BottomSheet";

const twoDigits = (_: unknown, value: number) => String(value).padStart(2, "0");
const HOURS: readonly string[] = Array.from({ length: 24 }, twoDigits);
const MINUTES: readonly string[] = Array.from({ length: 60 }, twoDigits);

/**
 * Whether the main pointer is a finger. There `<input type="time">` opens a window of the
 * phone itself, which no style of the app reaches: in Android's, with three buttons, the
 * last one ("Set") can be cut off. The app then opens its own `TimeSheet` instead.
 */
export function isTouchScreen(): boolean {
  return typeof window.matchMedia === "function" && window.matchMedia("(pointer: coarse)").matches;
}

function Column({
  label,
  options,
  value,
  onChange,
}: {
  label: string;
  options: readonly string[];
  value: string;
  onChange: (value: string) => void;
}) {
  const keys = useRadioKeys(options, onChange);
  const list = useRef<HTMLDivElement>(null);
  // The chosen value starts in the middle of its column.
  useEffect(() => {
    const column = list.current;
    const chosen = column?.querySelector<HTMLElement>('[aria-checked="true"]');
    if (column && chosen) column.scrollTop = chosen.offsetTop - (column.clientHeight - chosen.offsetHeight) / 2;
  }, []);
  const focusable = value === "" ? options[0] : value;
  return (
    <div className="time-sheet__part">
      <p className="place-field__label" aria-hidden="true">
        {label}
      </p>
      <div ref={list} className="time-sheet__column" role="radiogroup" aria-label={label}>
        {options.map((option) => (
          <button
            key={option}
            ref={keys.register(option)}
            type="button"
            role="radio"
            aria-checked={value === option}
            tabIndex={option === focusable ? 0 : -1}
            className={value === option ? "choice choice--active" : "choice"}
            onClick={() => onChange(option)}
            onKeyDown={(event) => keys.onKeyDown(event, option)}
          >
            {option}
          </button>
        ))}
      </div>
    </div>
  );
}

/** The time of day on a touch screen, with the actions of the phone's own window: clear,
 * cancel (nothing changes) and set. Times are "HH:MM", "" while empty, as in the field. */
export function TimeSheet({
  title,
  value,
  onSet,
  onClose,
}: {
  title: string;
  value: string;
  onSet: (time: string) => void;
  onClose: () => void;
}) {
  const { t } = useI18n();
  const [hour, setHour] = useState(value.slice(0, 2));
  const [minute, setMinute] = useState(value.slice(3, 5));
  return (
    <BottomSheet title={title} onClose={onClose}>
      <div className="time-sheet">
        <Column label={t("trains.time_hours")} options={HOURS} value={hour} onChange={setHour} />
        <Column label={t("trains.time_minutes")} options={MINUTES} value={minute} onChange={setMinute} />
      </div>
      <div className="time-sheet__actions">
        <button type="button" className="button button--ghost" onClick={() => onSet("")}>
          {t("trains.time_clear")}
        </button>
        <button type="button" className="button button--ghost" onClick={onClose}>
          {t("trains.time_cancel")}
        </button>
        <button
          type="button"
          className="button button--primary"
          disabled={hour === "" || minute === ""}
          onClick={() => onSet(`${hour}:${minute}`)}
        >
          {t("trains.time_set")}
        </button>
      </div>
    </BottomSheet>
  );
}
