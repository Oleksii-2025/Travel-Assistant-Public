import { useId } from "react";

import type { Place } from "../api/types";
import { useI18n } from "../i18n/i18n";
import { BackIcon, PlaneIcon } from "./Icons";

interface SwissAirportChoiceProps {
  /** The backend's Swiss departure airports (GET /api/v1/places/swiss-departures), in
   * its order: the app keeps no list of its own. */
  airports: readonly Place[];
  selected: Place | null;
  onSelect: (place: Place) => void;
  onClose: () => void;
  /** A website guest: names follow the header language, there are no settings. */
  guest?: boolean;
}

/** The Swiss side of a route: one of the backend's airports, as in the bot. */
export function SwissAirportChoice({
  airports,
  selected,
  onSelect,
  onClose,
  guest = false,
}: SwissAirportChoiceProps) {
  const { t } = useI18n();
  const titleId = useId();
  return (
    <section className="picker" aria-labelledby={titleId}>
      <header className="picker__header">
        <button type="button" className="icon-button" onClick={onClose} aria-label={t("picker.back")}>
          <BackIcon />
        </button>
        <h2 id={titleId} className="picker__title">
          {t("swiss.title")}
        </h2>
      </header>

      <p className="picker__hint">{t("swiss.hint")}</p>
      <ul className="place-list">
        {airports.map((place) => (
          <li key={place.code}>
            <button
              type="button"
              className="place-row"
              aria-pressed={selected?.code === place.code}
              onClick={() => onSelect(place)}
            >
              <span className="place-row__icon place-row__icon--airport">
                <PlaneIcon />
              </span>
              <span className="place-row__text">
                <span className="place-row__name" lang={place.display_lang}>
                  {place.name}
                </span>
                <span className="place-row__meta">
                  {t("picker.airport")} · {place.country}
                </span>
              </span>
              <span className="code-badge">{place.code}</span>
            </button>
          </li>
        ))}
      </ul>
      <p className="picker__note">{t(guest ? "picker.names_note_guest" : "picker.names_note")}</p>
    </section>
  );
}
