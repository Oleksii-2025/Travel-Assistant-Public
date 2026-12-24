import { useEffect, useId, useRef, type Dispatch, type ReactNode, type Ref } from "react";

import type { ApiClient } from "../api/client";
import { ApiError, SESSION_ERRORS, isAbortError, type ApiErrorKind } from "../api/errors";
import type { ConnectionsResult, Station } from "../api/types";
import { departureRange, type IsoDate } from "../features/flights/dates";
import {
  RESULT_COUNTS,
  hasErrors,
  validateTrainForm,
  type TrainAction,
  type TrainFieldError,
  type TrainForm,
  type TrainPanel,
  type TrainSearchState,
} from "../features/trains/searchForm";
import { useRadioKeys } from "../hooks/useRadioKeys";
import { useScrollToResults } from "../hooks/useScrollToResults";
import { useI18n } from "../i18n/i18n";
import type { MessageKey } from "../i18n/messages";
import { CalendarSheet } from "./CalendarSheet";
import { ConnectionList } from "./ConnectionList";
import { DateFields } from "./DateFields";
import { ClockIcon, SwapIcon, TrainIcon } from "./Icons";
import { FieldNoteText, type FieldNote } from "./RouteCard";
import { StationPicker } from "./StationPicker";
import { TimeSheet, isTouchScreen } from "./TimeSheet";

/** One search as it was sent (kept to search it again). */
export interface TrainQuery {
  from: Station;
  to: Station;
  date: IsoDate;
  time: string;
  count: number;
}

/** The connections of the last search, kept by the app while the user looks elsewhere. */
export type TrainResults =
  | { status: "idle" }
  | { status: "loading"; query: TrainQuery }
  | { status: "done"; query: TrainQuery; result: ConnectionsResult }
  | {
      status: "error";
      query: TrainQuery;
      kind: ApiErrorKind;
      /** HTTP status; null without a response (network) or for an unexpected error. */
      httpStatus: number | null;
      code: string | null;
      suggested: string | null;
      /** Whether "Try again" is offered: the backend's `retryable` (api/errors.ts). */
      retryable: boolean;
    };

/** A 503 the backend marks as not retryable: the train search is switched off
 * (TRAINS_ENABLED). Other answers that cannot be retried (e.g. a 502 `provider_error`)
 * are not "switched off": they only lose "Try again". */
export function isSwitchedOff(status: number | null, retryable: boolean): boolean {
  return status === 503 && !retryable;
}

function noteFor(error: TrainFieldError | undefined, required: MessageKey, t: (key: MessageKey) => string): FieldNote | null {
  if (error === "required") return { kind: "hint", text: t(required) };
  if (error === "same_station") return { kind: "error", text: t("trains.same_station") };
  if (error === "date_in_past") return { kind: "error", text: t("form.date_in_past") };
  if (error === "invalid") return { kind: "error", text: t("trains.invalid_time") };
  return null;
}

function StationField({
  label,
  station,
  note,
  onPick,
  fieldRef,
}: {
  label: string;
  station: Station | null;
  note: FieldNote | null;
  onPick: () => void;
  fieldRef: Ref<HTMLButtonElement>;
}) {
  const { t } = useI18n();
  const noteId = useId();
  return (
    <div className="date-fields__item">
      <button
        ref={fieldRef}
        type="button"
        className="place-field"
        onClick={onPick}
        aria-label={`${label}: ${station ? station.name : t("trains.choose_station")}`}
        aria-describedby={note ? noteId : undefined}
      >
        <span className="place-field__icon">
          <TrainIcon />
        </span>
        <span className="place-field__text">
          <span className="place-field__label">{label}</span>
          {station ? (
            <span className="place-field__value">{station.name}</span>
          ) : (
            <span className="place-field__placeholder">{t("trains.choose_station")}</span>
          )}
        </span>
      </button>
      {note ? <FieldNoteText id={noteId} note={note} /> : null}
    </div>
  );
}

function errorText(results: Extract<TrainResults, { status: "error" }>): MessageKey {
  if (isSwitchedOff(results.httpStatus, results.retryable)) return "trains.disabled";
  switch (results.kind) {
    case "validation":
      if (results.code === "nonexistent_local_time") return "trains.error.nonexistent_time";
      if (results.code === "invalid_station") return "trains.error.invalid_station";
      if (results.code === "same_station") return "trains.same_station";
      return "trains.error.invalid";
    case "bad_request":
      return "trains.error.invalid";
    case "network":
      return "status.network.body";
    case "rate_limited":
      return "status.rate_limited.body";
    case "unavailable":
      return "status.unavailable.body";
    default:
      return "status.error.body";
  }
}

interface TrainSearchScreenProps {
  /** The form and its open panel (the app's `trainSearchReducer`). */
  search: TrainSearchState;
  dispatch: Dispatch<TrainAction>;
  results: TrainResults;
  onResults: (results: TrainResults) => void;
  /** Today in Zurich (moves on at midnight: `useZurichToday`). */
  today: IsoDate;
  client: ApiClient;
  onSessionError: (kind: ApiErrorKind) => void;
  /** The Flights / Trains switch, first in the card. */
  modeToggle?: ReactNode;
  /** Opens a backend link outside the app (Telegram's `openLink`). */
  onOpenLink?: (url: string) => void;
}

/**
 * The train search: two stations, a departure date and time (Swiss local
 * time), the number of connections, and the connections found (GET /api/v1/trains/
 * connections). Timetables only: no prices, seats, booking or links to a seller.
 */
export function TrainSearchScreen({
  search,
  dispatch,
  results,
  onResults,
  today,
  client,
  onSessionError,
  modeToggle = null,
  onOpenLink,
}: TrainSearchScreenProps) {
  const { t } = useI18n();
  const { form, panel } = search;
  const ids = useId();
  const errors = validateTrainForm(form, today);
  const countKeys = useRadioKeys(
    RESULT_COUNTS.map(String),
    (value) => dispatch({ type: "set_count", count: Number(value) as TrainForm["count"] }),
  );

  // One search at a time: a new one (or leaving the screen) cancels the one in flight.
  const controller = useRef<AbortController | null>(null);
  useEffect(
    () => () => {
      if (controller.current !== null) {
        controller.current.abort();
        controller.current = null;
      }
    },
    [],
  );
  // A search cancelled by leaving the screen is not left "loading" for when it comes back.
  useEffect(() => {
    if (results.status === "loading" && controller.current === null) onResults({ status: "idle" });
  }, [results.status, onResults]);

  const resultsArea = useScrollToResults(results.status, panel !== null);

  const run = (query: TrainQuery) => {
    controller.current?.abort();
    const current = new AbortController();
    controller.current = current;
    onResults({ status: "loading", query });
    client
      .searchConnections({
        from: query.from,
        to: query.to,
        date: query.date,
        time: query.time,
        limit: query.count,
        signal: current.signal,
      })
      .then((result) => {
        if (current.signal.aborted) return;
        controller.current = null;
        onResults({ status: "done", query, result });
      })
      .catch((error: unknown) => {
        if (current.signal.aborted || isAbortError(error)) return;
        controller.current = null;
        const kind: ApiErrorKind = error instanceof ApiError ? error.kind : "server";
        if (SESSION_ERRORS.has(kind)) {
          onResults({ status: "idle" });
          onSessionError(kind);
          return;
        }
        onResults({
          status: "error",
          query,
          kind,
          httpStatus: error instanceof ApiError ? error.status : null,
          code: error instanceof ApiError ? error.code : null,
          suggested: error instanceof ApiError ? error.suggestedLocalTime : null,
          // Errors other than ApiError (a bug) may be tried again.
          retryable: error instanceof ApiError ? error.retryable : true,
        });
      });
  };

  const submit = () => {
    if (hasErrors(errors) || form.from === null || form.to === null || form.date === null) return;
    run({ from: form.from, to: form.to, date: form.date, time: form.time, count: form.count });
  };

  // Focus back to the field that opened a panel once it closes.
  const fromField = useRef<HTMLButtonElement>(null);
  const toField = useRef<HTMLButtonElement>(null);
  const dateField = useRef<HTMLButtonElement>(null);
  const timeField = useRef<HTMLButtonElement>(null);
  const lastPanel = useRef<TrainPanel | null>(null);
  useEffect(() => {
    if (panel !== null) {
      lastPanel.current = panel;
      return;
    }
    const closed = lastPanel.current;
    lastPanel.current = null;
    if (closed === null) return;
    ({ from: fromField, to: toField, date: dateField, time: timeField })[closed].current?.focus();
  }, [panel]);

  const closePanel = () => dispatch({ type: "close_panel" });
  if (panel === "from" || panel === "to") {
    return (
      <StationPicker
        end={panel}
        client={client}
        onSelect={(station) => dispatch({ type: "choose_station", end: panel, station })}
        onClose={closePanel}
        onSessionError={onSessionError}
      />
    );
  }

  const loading = results.status === "loading";
  const timeNote = noteFor(errors.time, "trains.required.time", t);
  const timeNoteId = `${ids}-time-note`;
  const touch = isTouchScreen();
  return (
    <>
      <form
        className="card route-card train-form"
        aria-labelledby={`${ids}-title`}
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
        noValidate
      >
        {modeToggle}
        <h2 id={`${ids}-title`} className="card__title">
          {t("trains.title")}
        </h2>
        <div className="route-card__fields">
          <StationField
            label={t("route.from")}
            station={form.from}
            note={noteFor(errors.from, "trains.required.from", t)}
            onPick={() => dispatch({ type: "open_panel", panel: "from" })}
            fieldRef={fromField}
          />
          <button
            type="button"
            className="swap-button train-form__swap"
            onClick={() => dispatch({ type: "swap" })}
            aria-label={t("trains.swap")}
            title={t("trains.swap")}
          >
            <SwapIcon />
          </button>
          <StationField
            label={t("route.to")}
            station={form.to}
            note={noteFor(errors.to, "trains.required.to", t)}
            onPick={() => dispatch({ type: "open_panel", panel: "to" })}
            fieldRef={toField}
          />
        </div>

        <div className="train-form__when">
          <DateFields
            tripType="one_way"
            departureDate={form.date}
            returnDate={null}
            departureLabel={t("trains.date")}
            departureNote={noteFor(errors.date, "trains.required.date", t)}
            departureRef={dateField}
            onPickDeparture={() => dispatch({ type: "open_panel", panel: "date" })}
            onPickReturn={() => undefined}
          />
          <div className="date-fields__item">
            {touch ? (
              <button
                ref={timeField}
                type="button"
                className="place-field date-field"
                onClick={() => dispatch({ type: "open_panel", panel: "time" })}
                aria-label={`${t("trains.time")}: ${form.time || t("trains.time_choose")}`}
                aria-describedby={timeNote ? timeNoteId : undefined}
              >
                <span className="place-field__icon">
                  <ClockIcon />
                </span>
                <span className="place-field__text">
                  <span className="place-field__label">{t("trains.time")}</span>
                  {form.time ? (
                    <span className="place-field__value">{form.time}</span>
                  ) : (
                    <span className="place-field__placeholder">{t("trains.time_choose")}</span>
                  )}
                </span>
              </button>
            ) : (
              <label className="place-field time-field">
                <span className="place-field__icon">
                  <ClockIcon />
                </span>
                <span className="place-field__text">
                  <span className="place-field__label">{t("trains.time")}</span>
                  <input
                    className="time-field__input"
                    type="time"
                    step={60}
                    required
                    value={form.time}
                    onChange={(event) => dispatch({ type: "set_time", time: event.target.value })}
                    aria-describedby={timeNote ? timeNoteId : undefined}
                  />
                </span>
              </label>
            )}
            {timeNote ? <FieldNoteText id={timeNoteId} note={timeNote} /> : null}
          </div>
        </div>

        <p id={`${ids}-count`} className="place-field__label train-form__count-label">
          {t("trains.count")}
        </p>
        <div className="segmented" role="radiogroup" aria-labelledby={`${ids}-count`}>
          {RESULT_COUNTS.map((count) => (
            <button
              key={count}
              ref={countKeys.register(String(count))}
              type="button"
              role="radio"
              aria-checked={form.count === count}
              tabIndex={form.count === count ? 0 : -1}
              className={form.count === count ? "segmented__item segmented__item--active" : "segmented__item"}
              onClick={() => dispatch({ type: "set_count", count })}
              onKeyDown={(event) => countKeys.onKeyDown(event, String(count))}
            >
              {count}
            </button>
          ))}
        </div>

        <button
          type="submit"
          className="button button--primary button--block"
          disabled={hasErrors(errors) || loading}
        >
          {t("trains.search")}
        </button>
        <p className="route-card__note">{t("trains.source")}</p>
      </form>

      <div ref={resultsArea} className="train-results__area" aria-live="polite">
        {results.status === "loading" ? (
          <p className="picker__hint" role="status">
            {t("trains.searching")}
          </p>
        ) : null}
        {results.status === "error" ? (
          <div className="inline-error" role="alert">
            <p>{t(errorText(results))}</p>
            {results.kind === "validation" && results.suggested !== null ? (
              <button
                type="button"
                className="button button--ghost"
                onClick={() => {
                  const time = results.suggested ?? results.query.time;
                  dispatch({ type: "set_time", time });
                  run({ ...results.query, time });
                }}
              >
                {t("trains.use_time", { time: results.suggested })}
              </button>
            ) : null}
            {results.retryable ? (
              <button type="button" className="button button--ghost" onClick={() => run(results.query)}>
                {t("action.retry")}
              </button>
            ) : null}
          </div>
        ) : null}
        {results.status === "done" ? (
          <ConnectionList
            result={results.result}
            route={`${results.query.from.name} → ${results.query.to.name}`}
            onOpenLink={onOpenLink}
          />
        ) : null}
      </div>

      {panel === "date" ? (
        <CalendarSheet
          title={t("trains.date")}
          range={departureRange(today)}
          selected={form.date}
          today={today}
          onSelect={(date) => dispatch({ type: "set_date", date })}
          onClose={closePanel}
        />
      ) : null}
      {panel === "time" ? (
        <TimeSheet
          title={t("trains.time")}
          value={form.time}
          onSet={(time) => {
            dispatch({ type: "set_time", time });
            closePanel();
          }}
          onClose={closePanel}
        />
      ) : null}
    </>
  );
}
