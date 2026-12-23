import { useId } from "react";

import type { FlightObservation, FlightObservations, ObservationDirection, ObservationLeg } from "../api/types";
import { clockTime, dayShift, durationParts, MAX_SHOWN_OBSERVATIONS, offsetLabel } from "../features/flights/observations";
import { formatChf, formatDate, pluralForm, type PluralForm } from "../i18n/format";
import { useI18n, type Translate } from "../i18n/i18n";
import type { Language, MessageKey } from "../i18n/messages";

const STOPS_TEXT: Record<PluralForm, MessageKey> = {
  one: "flights.observations.stops.one",
  few: "flights.observations.stops.few",
  many: "flights.observations.stops.many",
  other: "flights.observations.stops",
};

const DAYS_AGO_TEXT: Record<PluralForm, MessageKey> = {
  one: "flights.freshness.t2.one",
  few: "flights.freshness.t2.few",
  many: "flights.freshness.t2.many",
  other: "flights.freshness.t2",
};

function duration(minutes: number, t: Translate): string {
  const parts = durationParts(minutes);
  return t("flights.observations.duration", { hours: String(parts.hours), minutes: String(parts.minutes) });
}

/** How long ago the source saw the amount: the backend's own whole hours, never the
 * device's clock (the same texts as the estimates). */
function observed(item: FlightObservation, t: Translate, language: Language): string | null {
  const hours = item.observed_hours_ago;
  if (hours === null || item.freshness === null) return null;
  if (item.freshness === "t1") {
    const age = hours === 0 ? t("flights.freshness.t1.recent") : t("flights.freshness.t1", { count: String(hours) });
    return `${age} · ${t("flights.freshness.may_change")}`;
  }
  const days = Math.floor(hours / 24);
  const age = t(DAYS_AGO_TEXT[pluralForm(days, language)], { count: String(days) });
  return `${age} · ${t("flights.freshness.t2.warning")}`;
}

function flightLabel(leg: ObservationLeg, t: Translate): string {
  if (leg.carrier !== null && leg.flight_number !== null) return `${leg.carrier} ${leg.flight_number}`;
  if (leg.carrier !== null) return `${leg.carrier} · ${t("flights.observations.flight_unknown")}`;
  return t("flights.observations.flight_unknown");
}

/** "+1" when the arrival is on a later local day than the departure. */
function shift(days: number): string {
  return days > 0 ? ` +${days}` : "";
}

function Direction({
  direction,
  title,
  language,
}: {
  direction: ObservationDirection;
  title: MessageKey;
  language: Language;
}) {
  const { t } = useI18n();
  const stops = direction.legs.length - 1;
  return (
    <section className="flight-observation__direction">
      <h4 className="flight-estimates__heading">{t(title)}</h4>
      <p className="flight-observation__times">
        <time dateTime={direction.departure.local}>{clockTime(direction.departure)}</time>
        {" – "}
        <time dateTime={direction.arrival.local}>
          {clockTime(direction.arrival)}
          {shift(dayShift(direction.departure, direction.arrival))}
        </time>
      </p>
      <p className="flight-estimate__meta">
        {duration(direction.duration_minutes, t)} ·{" "}
        {stops === 0
          ? t("flights.observations.direct")
          : t(STOPS_TEXT[pluralForm(stops, language)], { count: String(stops) })}
      </p>
      <ol className="flight-observation__legs">
        {direction.legs.map((leg, index) => {
          const connection = direction.connections[index];
          return (
            <li key={`${leg.origin}-${leg.departure.local}`} className="flight-observation__leg">
              <span>
                {flightLabel(leg, t)} · {leg.origin} {clockTime(leg.departure)} ({offsetLabel(leg.departure)}) →{" "}
                {leg.destination} {clockTime(leg.arrival)}
                {shift(dayShift(leg.departure, leg.arrival))} ({offsetLabel(leg.arrival)})
              </span>
              {connection !== undefined ? (
                <p className="field-note">
                  {t("flights.observations.connection", {
                    airport: connection.arrival_airport,
                    duration: duration(connection.minutes, t),
                  })}
                </p>
              ) : null}
              {connection?.airport_change ? (
                <p className="route-card__warning">
                  {t("flights.observations.airport_change", {
                    from: connection.arrival_airport,
                    to: connection.departure_airport,
                  })}
                </p>
              ) : null}
            </li>
          );
        })}
      </ol>
    </section>
  );
}

function Observation({
  item,
  roundTrip,
  language,
}: {
  item: FlightObservation;
  roundTrip: boolean;
  language: Language;
}) {
  const { t } = useI18n();
  const amount = item.amount === null || item.freshness === null ? null : formatChf(item.amount, language);
  const age = amount === null ? null : observed(item, t, language);
  const shown = amount !== null && age !== null ? { amount, age, freshness: item.freshness } : null;
  return (
    <li className={shown !== null ? `flight-estimate flight-estimate--${shown.freshness}` : "flight-estimate"}>
      {shown !== null ? (
        <>
          <div className="flight-estimate__summary">
            <span className="flight-estimate__amount">
              {roundTrip
                ? t("flights.observations.amount.round_trip", { amount: shown.amount })
                : t("flights.amount.approx", { amount: shown.amount })}
            </span>
          </div>
          <p className="flight-estimate__freshness">{shown.age}</p>
        </>
      ) : null}
      <Direction direction={item.outbound} title="flights.observations.outbound" language={language} />
      {item.inbound !== null ? (
        <Direction direction={item.inbound} title="flights.observations.inbound" language={language} />
      ) : null}
      <p className="flight-estimate__meta">
        {t(item.baggage === "included" ? "flights.observations.baggage.included" : "flights.observations.baggage.unknown")}
      </p>
    </li>
  );
}

/**
 * The cached observations of one search, as the backend returned them, in
 * its order. Each observation: the amount of the whole trip (a round trip is one total,
 * never split; shown only as the backend cleared it, with its age), then the outbound
 * and, for a round trip, the return — times as the source sent them, with their UTC
 * offset, duration, changes, each flight and each change, a change of airport called
 * out — and the baggage as the source said it ("not specified" when unknown). The notes
 * say these are cached observations, not offers. "no_data" says nothing about which
 * flights operate; "stale" shows nothing older than 72 h. No booking, no seller link
 * here: purchase goes only through the existing partner link.
 */
export function FlightObservationList({
  result,
  route = null,
  linkAbove = false,
}: {
  result: FlightObservations;
  /** The website: the searched route in words. */
  route?: string | null;
  /** The website: an Aviasales button for this search stands above the list. */
  linkAbove?: boolean;
}) {
  const { t, language } = useI18n();
  const titleId = useId();
  const roundTrip = result.trip_type === "round_trip";
  const anyAmount = result.observations.some((item) => item.amount !== null && item.freshness !== null);
  return (
    <section className="card flight-estimates flight-observations" aria-labelledby={titleId}>
      <h2 id={titleId} className="card__title">
        {t("flights.observations.title")}
      </h2>
      {route !== null ? <p className="flight-estimates__route">{route}</p> : null}
      <p className="flight-estimates__requested">
        {roundTrip && result.return_date !== null
          ? t("flights.observations.for_round_trip", {
              depart: formatDate(result.depart_date, language),
              return: formatDate(result.return_date, language),
            })
          : t("flights.observations.for_one_way", { date: formatDate(result.depart_date, language) })}
      </p>
      {result.status === "no_data" ? <p className="picker__hint">{t("flights.observations.empty")}</p> : null}
      {result.status === "stale" ? <p className="picker__hint">{t("flights.observations.stale")}</p> : null}
      {result.status !== "found" && linkAbove ? (
        <p className="flight-estimates__next">{t("flights.direct.hint")}</p>
      ) : null}
      {result.status === "found" ? (
        <>
          <div className="flight-estimates__notice" role="note">
            <p>{t("flights.observations.notice")}</p>
            {!anyAmount && !result.amounts_shown ? <p>{t("flights.observations.amounts_hidden")}</p> : null}
            <p>{t("flights.observations.local_times")}</p>
          </div>
          <ul className="flight-estimate-list">
            {result.observations.slice(0, MAX_SHOWN_OBSERVATIONS).map((item, index) => (
              <Observation
                // The backend sends no id; the order is its own and stable within an answer.
                key={`${index}-${item.outbound.departure.local}`}
                item={item}
                roundTrip={roundTrip}
                language={language}
              />
            ))}
          </ul>
        </>
      ) : null}
    </section>
  );
}
