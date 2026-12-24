import { useId } from "react";

import type {
  ConnectionsResult,
  StopCall,
  TimedLeg,
  TrainConnection,
  TrainLeg,
  TrainTime,
} from "../api/types";
import { dayShift, differs, durationParts, formatClock } from "../features/trains/format";
import { formatDate } from "../i18n/format";
import { useI18n, type Translate } from "../i18n/i18n";
import type { Language, MessageKey } from "../i18n/messages";

/** Where a connection starts and ends, as the source names it; null when it sent no name
 * (nothing is filled in from the search). */
function endpoints(legs: TrainLeg[]): { from: string; to: string } | null {
  const first = legs[0];
  const last = legs[legs.length - 1];
  const from = first?.kind === "timed" ? first.board.name : first?.kind === "transfer" ? first.start.name : null;
  const to = last?.kind === "timed" ? last.alight.name : last?.kind === "transfer" ? last.end.name : null;
  return from && to ? { from, to } : null;
}

function duration(seconds: number, t: Translate): string {
  const { hours, minutes } = durationParts(seconds);
  return hours > 0
    ? t("trains.duration_hm", { hours: String(hours), minutes: String(minutes).padStart(2, "0") })
    : t("trains.duration_m", { minutes: String(minutes) });
}

/** The status flags the source set, as short labels (nothing when none is set). */
function connectionStatus(connection: TrainConnection): MessageKey[] {
  const flags: [boolean, MessageKey][] = [
    [connection.cancelled, "trains.status.cancelled"],
    [connection.infeasible, "trains.status.infeasible"],
    [connection.delayed, "trains.status.delayed"],
    [connection.deviation, "trains.status.deviation"],
    [connection.unplanned, "trains.status.unplanned"],
  ];
  return flags.filter(([set]) => set).map(([, key]) => key);
}

function legStatus(leg: TimedLeg): MessageKey[] {
  const flags: [boolean, MessageKey][] = [
    [leg.cancelled, "trains.status.cancelled"],
    [leg.deviation, "trains.status.deviation"],
    [leg.unplanned, "trains.status.unplanned"],
  ];
  return flags.filter(([set]) => set).map(([, key]) => key);
}

function Badges({ keys }: { keys: MessageKey[] }) {
  const { t } = useI18n();
  if (keys.length === 0) return null;
  return (
    <ul className="train-badges">
      {keys.map((key) => (
        <li key={key} className="train-badge">
          {t(key)}
        </li>
      ))}
    </ul>
  );
}

/** A timetabled time and, if the source sent a different one, the expected time. */
function Clock({ time, language }: { time: TrainTime; language: Language }) {
  const { t } = useI18n();
  return (
    <span className="train-time">
      <time dateTime={time.timetabled}>{formatClock(time.timetabled, language)}</time>
      {differs(time.timetabled, time.estimated) ? (
        <span className="train-time__expected">
          {t("trains.expected", { time: formatClock(time.estimated, language) })}
        </span>
      ) : null}
    </span>
  );
}

/** The platform as received: the expected one if the source sent it, else the planned one. */
function platform(call: StopCall, t: Translate): string | null {
  const planned = call.planned_quay;
  const expected = call.estimated_quay;
  if (expected !== null && planned !== null && expected !== planned) {
    return t("trains.platform_changed", { name: expected, planned });
  }
  const shown = expected ?? planned;
  return shown === null ? null : t("trains.platform", { name: shown });
}

function Stop({ call, time, language }: { call: StopCall; time: TrainTime | null; language: Language }) {
  const { t } = useI18n();
  const quay = platform(call, t);
  return (
    <div className="leg__stop">
      {time ? <Clock time={time} language={language} /> : <span className="train-time" />}
      <span className="leg__stop-text">
        <span className="leg__stop-name">{call.name}</span>
        {quay ? <span className="leg__platform">{quay}</span> : null}
        {call.not_serviced ? <span className="train-badge">{t("trains.status.not_serviced")}</span> : null}
      </span>
    </div>
  );
}

function Leg({ leg, language }: { leg: TrainLeg; language: Language }) {
  const { t } = useI18n();
  if (leg.kind === "timed") {
    return (
      <li className="leg leg--timed">
        <p className="leg__service">
          <span className="leg__service-name">{leg.service_name}</span>
          {leg.destination ? <span> · {t("trains.towards", { destination: leg.destination })}</span> : null}
        </p>
        <Badges keys={legStatus(leg)} />
        <Stop call={leg.board} time={leg.board.departure} language={language} />
        <Stop call={leg.alight} time={leg.alight.arrival} language={language} />
      </li>
    );
  }
  if (leg.kind === "transfer") {
    const walk = leg.walk_duration_seconds;
    const minutes = String(Math.max(0, Math.round((walk ?? leg.duration_seconds) / 60)));
    return (
      <li className="leg leg--transfer">
        {t(walk !== null ? "trains.walk_leg" : "trains.transfer_leg", { minutes })}
      </li>
    );
  }
  return <li className="leg leg--transfer">{t("trains.unsupported_leg")}</li>;
}

function Connection({
  connection,
  language,
  openDetails,
  onOpenLink,
}: {
  connection: TrainConnection;
  language: Language;
  /** Whether the route is unfolded from the start (the only connection of an answer). */
  openDetails: boolean;
  onOpenLink: (url: string) => void;
}) {
  const { t } = useI18n();
  const shift = dayShift(connection.start_time, connection.end_time);
  const services = connection.legs
    .filter((leg): leg is TimedLeg => leg.kind === "timed")
    .map((leg) => leg.service_name);
  const stations = endpoints(connection.legs);
  // "Direct" is said of a train only: a route on foot, or one with parts that cannot be
  // shown, has its own line.
  const changes =
    connection.transfers > 0
      ? t("trains.transfers", { count: String(connection.transfers) })
      : services.length > 0
        ? t("trains.direct")
        : null;
  return (
    <li className={connection.cancelled ? "connection connection--cancelled" : "connection"}>
      <div className="connection__summary">
        <span className="connection__times">
          <time dateTime={connection.start_time}>{formatClock(connection.start_time, language)}</time>
          <span aria-hidden="true"> – </span>
          <time dateTime={connection.end_time}>{formatClock(connection.end_time, language)}</time>
          {shift > 0 ? (
            <span className="connection__day-shift" title={t("trains.next_day", { days: String(shift) })}>
              <span aria-hidden="true">+{shift}</span>
              <span className="visually-hidden">{t("trains.next_day", { days: String(shift) })}</span>
            </span>
          ) : null}
        </span>
        <span className="connection__duration">{duration(connection.duration_seconds, t)}</span>
      </div>
      {stations !== null ? (
        <p className="connection__stations">
          {stations.from} → {stations.to}
        </p>
      ) : null}
      {changes !== null ? (
        <p className="connection__meta">
          {changes}
          {services.length > 0 ? ` · ${services.join(" → ")}` : ""}
        </p>
      ) : null}
      <Badges keys={connectionStatus(connection)} />
      {connection.has_unsupported_legs ? <p className="connection__note">{t("trains.unsupported_note")}</p> : null}
      <details className="connection__details" open={openDetails}>
        <summary>{t("trains.details")}</summary>
        <ol className="leg-list">
          {connection.legs.map((leg, index) => (
            <Leg key={`${index}-${leg.leg_id}`} leg={leg} language={language} />
          ))}
        </ol>
      </details>
      {connection.sbb_url && !connection.cancelled && !connection.infeasible ? (
        <button
          type="button"
          className="button button--ghost connection__sbb"
          onClick={() => onOpenLink(connection.sbb_url as string)}
        >
          {t("trains.open_sbb")}
        </button>
      ) : null}
    </li>
  );
}

/**
 * The connections of one search, exactly as the backend returned them:
 * times in Europe/Zurich, platforms and real-time data only where the source sent them,
 * no prices, seats or booking. The source is credited under the list. A connection with
 * an SBB link from the backend gets a button that hands exactly that link to
 * `onOpenLink` (Telegram's `openLink`); the app builds no SBB link of its own.
 *
 * `route` is the search in words, as over the flight results. The panel is at
 * least as tall as the screen (styles.css), so a short answer can still be scrolled to the
 * top instead of staying a strip under the form.
 */
export function ConnectionList({
  result,
  route = null,
  onOpenLink = () => {},
}: {
  result: ConnectionsResult;
  route?: string | null;
  onOpenLink?: (url: string) => void;
}) {
  const { t, language } = useI18n();
  const titleId = useId();
  const { requested, connections } = result;
  return (
    <section className="card train-results" aria-labelledby={titleId}>
      <h2 id={titleId} className="card__title">
        {t("trains.results_title")}
      </h2>
      {route !== null ? <p className="train-results__route">{route}</p> : null}
      <p className="train-results__requested">
        {t("trains.results_for", {
          time: requested.local_time.slice(0, 5),
          date: formatDate(requested.local_date, language),
        })}
      </p>
      {requested.ambiguous_time ? <p className="field-note">{t("trains.ambiguous")}</p> : null}
      {result.skipped > 0 || result.problem_codes.length > 0 ? (
        <p className="field-note">{t("trains.partial")}</p>
      ) : null}
      {connections.length === 0 ? (
        <p className="picker__hint">{t("trains.empty")}</p>
      ) : (
        <ol className="connection-list">
          {connections.map((connection, index) => (
            <Connection
              key={`${index}-${connection.trip_id}`}
              connection={connection}
              language={language}
              openDetails={connections.length === 1}
              onOpenLink={onOpenLink}
            />
          ))}
        </ol>
      )}
      <p className="picker__note">{t("trains.source")}</p>
    </section>
  );
}
