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

/** The text of each plural form of "observed N days ago" (T2). */
const DAYS_AGO_TEXT: Record<PluralForm, MessageKey> = {
  one: "flights.freshness.t2.one",
  few: "flights.freshness.t2.few",
  many: "flights.freshness.t2.many",
  other: "flights.freshness.t2",
};

/** How long ago the cache saw the amount, from the backend's own count of whole hours
 * (`observed_hours_ago`) — never from the device's clock — and the warning
 * of its class: T1 in hours, T2 in whole days with a stronger warning. */
function observed(day: DayEstimate, t: Translate, language: Language): string | null {
  const hours = day.observed_hours_ago;
  if (hours === null || day.freshness === null) return null;
  if (day.freshness === "t1") {
    const age = hours === 0 ? t("flights.freshness.t1.recent") : t("flights.freshness.t1", { count: String(hours) });
    return `${age} · ${t("flights.freshness.may_change")}`;
  }
  const days = Math.floor(hours / 24);
  const age = t(DAYS_AGO_TEXT[pluralForm(days, language)], { count: String(days) });
  return `${age} · ${t("flights.freshness.t2.warning")}`;
}

/** One day: its date, its amount in CHF (the backend's decimal, never rounded) and its
 * stops. An amount is shown only as the backend cleared it: with its class
 * ("t1" | "t2"), marked as approximate ("≈") and with how long ago it was observed; a T2
 * amount is less prominent. A hidden amount (`null`: policy, age, unknown or future
 * time), an amount without a class or a value the formatter cannot read is not shown at
 * all: no CHF, no zero, no dash in its place. */
function Day({ day, language }: { day: DayEstimate; language: Language }) {
  const { t } = useI18n();
  const amount = day.amount === null || day.freshness === null ? null : formatChf(day.amount, language);
  const age = amount === null ? null : observed(day, t, language);
  const shown = amount !== null && age !== null ? { amount, age, freshness: day.freshness } : null;
  return (
    <li className={shown !== null ? `flight-estimate flight-estimate--${shown.freshness}` : "flight-estimate"}>
      <div className="flight-estimate__summary">
        <time className="flight-estimate__date" dateTime={day.depart_date}>
          {formatDate(day.depart_date, language)}
        </time>
        {shown !== null ? (
          <span className="flight-estimate__amount">{t("flights.amount.approx", { amount: shown.amount })}</span>
        ) : null}
      </div>
      {shown !== null ? <p className="flight-estimate__freshness">{shown.age}</p> : null}
      <p className="flight-estimate__meta">{changes(day.number_of_changes, t, language)}</p>
    </li>
  );
}

/** Whether a day's amount is shown (the same rule as `Day`). */
function hasShownAmount(day: DayEstimate): boolean {
  return day.amount !== null && day.freshness !== null;
}

/** The other days in ascending date order, whatever order they came in. */
function byDate(days: readonly DayEstimate[]): DayEstimate[] {
  return [...days].sort((a, b) => (a.depart_date < b.depart_date ? -1 : a.depart_date > b.depart_date ? 1 : 0));
}

/**
 * The cached estimates of one search, as the backend returned them: the
 * chosen day on its own, the other days of the month in a separate block, each amount
 * with its own date. Whenever an amount is shown, the notes say what it is: a cached
 * observation that may be out of date, not a confirmed current offer, no seats guaranteed,
 * and its basis (one adult, economy, one way, usually with
 * taxes and mandatory fees). When the backend hides the amounts (`amount: null`),
 * dates and connections stay and one neutral note says amounts are not shown
 * yet; when the policy shows amounts but no observation is recent enough,
 * the note says so instead. An empty answer says that no suitable cached figures were found — never that
 * there are no flights. No booking, purchase or link to a seller.
 */
export function FlightEstimateList({
  result,
  route = null,
  linkAbove = false,
}: {
  result: FlightEstimates;
  /** The website: the searched route in words. */
  route?: string | null;
  /** The website: an Aviasales button for this search stands above the list. */
  linkAbove?: boolean;
}) {
  const { t, language } = useI18n();
  const titleId = useId();
  const selectedId = useId();
  const othersId = useId();
  const others = byDate(result.other_dates);
  const empty = result.selected === null && others.length === 0;
  const days = result.selected === null ? others : [result.selected, ...others];
  const anyAmount = days.some(hasShownAmount);
  // No amount at all: either the policy shows none ("not shown yet") or it
  // does, but no observation was recent enough. A mixed answer shows the
  // notes of the amounts it has and says why the other days have none.
  const noAmount = days.length > 0 && !anyAmount;
  const allHidden = noAmount && !result.amounts_shown;
  const allStale = noAmount && result.amounts_shown;
  const partlyStale = anyAmount && days.some((day) => !hasShownAmount(day));
  return (
    <section className="card flight-estimates" aria-labelledby={titleId}>
      <h2 id={titleId} className="card__title">
        {t("flights.results_title")}
      </h2>
      {route !== null ? <p className="flight-estimates__route">{route}</p> : null}
      <p className="flight-estimates__requested">
        {t("flights.results_for", { date: formatDate(result.selected_date, language) })}
      </p>
      {empty ? (
        <>
          <p className="picker__hint">{t("flights.empty")}</p>
          {linkAbove ? <p className="flight-estimates__next">{t("flights.direct.hint")}</p> : null}
        </>
      ) : (
        <>
          <div className="flight-estimates__notice" role="note">
            {anyAmount ? (
              <>
                <p>{t("flights.notice")}</p>
                <p>{t("flights.passengers_note")}</p>
              </>
            ) : null}
            {partlyStale ? <p>{t("flights.amounts_partly_stale")}</p> : null}
            {allHidden ? <p>{t("flights.amounts_hidden")}</p> : null}
            {allStale ? <p>{t("flights.amounts_stale")}</p> : null}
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
              <>
                <p className="field-note">{t("flights.selected.none")}</p>
                {linkAbove ? <p className="flight-estimates__next">{t("flights.direct.hint")}</p> : null}
              </>
            )}
          </section>
          {others.length > 0 ? (
            <section className="flight-estimates__group" aria-labelledby={othersId}>
              <h3 id={othersId} className="flight-estimates__heading">
                {t("flights.other_dates.title")}
              </h3>
              {/* "Each amount applies only to its date": only next to amounts. */}
              {others.some(hasShownAmount) ? (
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
