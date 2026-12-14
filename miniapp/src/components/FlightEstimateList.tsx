import { useId } from "react";

import type { DayEstimate, FlightEstimates } from "../api/types";
import { formatChf, formatDate, pluralForm, type PluralForm } from "../i18n/format";
import { useI18n, type Translate } from "../i18n/i18n";
import type { Language, MessageKey } from "../i18n/messages";

/** The text of each plural form of "N connections" (`pluralForm`). */
const CHANGES_TEXT: Record<PluralForm, MessageKey> = {
  one: "flights.changes.one",
  few: "flights.changes.few",
  many: "flights.changes.many",
  other: "flights.changes",
};

/** `number_of_changes`: the connections (changes of flight) as the backend sent them —
 * 0 is a direct flight, null is "not specified" (never taken for 0). */
function changes(count: number | null, t: Translate, language: Language): string {
  if (count === null) return t("flights.changes.unknown");
  if (count === 0) return t("flights.changes.none");
  return t(CHANGES_TEXT[pluralForm(count, language)], { count: String(count) });
}

/**
 * One day: its date, its amount in CHF (the backend's decimal, never rounded) and its stops.
 */
function Day({ day, language }: { day: DayEstimate; language: Language }) {
  const { t } = useI18n();
  const amount = day.amount === null ? null : formatChf(day.amount, language);
  return (
    <li className="flight-estimate">
      <div className="flight-estimate__summary">
        <time className="flight-estimate__date" dateTime={day.depart_date}>
          {formatDate(day.depart_date, language)}
        </time>
        {amount !== null ? <span className="flight-estimate__amount">{amount}</span> : null}
      </div>
      <p className="flight-estimate__meta">{changes(day.number_of_changes, t, language)}</p>
    </li>
  );
}

/** The other days in ascending date order, whatever order they came in. */
function byDate(days: readonly DayEstimate[]): DayEstimate[] {
  return [...days].sort((a, b) => (a.depart_date < b.depart_date ? -1 : a.depart_date > b.depart_date ? 1 : 0));
}

/**
 * The cached estimates of one search, as the backend returned them: the chosen day on its own,
 * the other days of the month in a separate block, each amount with its own date. An empty
 * answer says that no suitable cached figures were found — never that there are no flights. No
 * booking, purchase or link to a seller.
 */
export function FlightEstimateList({ result }: { result: FlightEstimates }) {
  const { t, language } = useI18n();
  const titleId = useId();
  const selectedId = useId();
  const othersId = useId();
  const others = byDate(result.other_dates);
  const empty = result.selected === null && others.length === 0;
  const days = result.selected === null ? others : [result.selected, ...others];
  const anyAmount = days.some((day) => day.amount !== null);
  const allHidden = days.length > 0 && !anyAmount;
  return (
    <section className="card flight-estimates" aria-labelledby={titleId}>
      <h2 id={titleId} className="card__title">
        {t("flights.results_title")}
      </h2>
      <p className="flight-estimates__requested">
        {t("flights.results_for", { date: formatDate(result.selected_date, language) })}
      </p>
      {empty ? (
        <p className="picker__hint">{t("flights.empty")}</p>
      ) : (
        <>
          <div className="flight-estimates__notice" role="note">
            {anyAmount ? (
              <>
                <p>{t("flights.notice")}</p>
                <p>{t("flights.passengers_note")}</p>
              </>
            ) : null}
            {allHidden ? <p>{t("flights.amounts_hidden")}</p> : null}
          </div>
          <section className="flight-estimates__group" aria-labelledby={selectedId}>
            <h3 id={selectedId} className="flight-estimates__heading">
              {t("flights.selected.title")}
            </h3>
            {result.selected !== null ? (
              <ul className="flight-estimate-list">
                <Day day={result.selected} language={language} />
              </ul>
            ) : (
              <p className="field-note">{t("flights.selected.none")}</p>
            )}
          </section>
          {others.length > 0 ? (
            <section className="flight-estimates__group" aria-labelledby={othersId}>
              <h3 id={othersId} className="flight-estimates__heading">
                {t("flights.other_dates.title")}
              </h3>
              {/* "Each amount applies only to its date": only next to amounts. */}
              {others.some((day) => day.amount !== null) ? (
                <p className="field-note">{t("flights.other_dates.note")}</p>
              ) : null}
              <ul className="flight-estimate-list">
                {others.map((day) => (
                  <Day key={day.depart_date} day={day} language={language} />
                ))}
              </ul>
            </section>
          ) : null}
        </>
      )}
    </section>
  );
}
