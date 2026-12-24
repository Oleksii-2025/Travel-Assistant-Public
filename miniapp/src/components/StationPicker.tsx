import { useEffect, useId, useRef, useState } from "react";

import type { ApiClient } from "../api/client";
import { ApiError, SESSION_ERRORS, isAbortError, type ApiErrorKind } from "../api/errors";
import { MAX_STATION_QUERY_LENGTH, type Station } from "../api/types";
import { useDebouncedValue } from "../hooks/useDebouncedValue";
import { useI18n } from "../i18n/i18n";
import { BackIcon, SearchIcon, TrainIcon } from "./Icons";
import { SEARCH_DEBOUNCE_MS } from "./PlacePicker";
import { isSwitchedOff } from "./TrainSearchScreen";

/** How many stations one search asks for (the backend allows 1–20). */
export const STATION_RESULTS = 10;

type SearchState =
  | { status: "idle" }
  | { status: "loading" }
  | { status: "done"; stations: Station[] }
  | { status: "error"; kind: ApiErrorKind; httpStatus: number | null; retryable: boolean };

interface StationPickerProps {
  end: "from" | "to";
  client: ApiClient;
  onSelect: (station: Station) => void;
  onClose: () => void;
  /** Errors that end the session (401 after a retry, 403): handled by the app. */
  onSessionError: (kind: ApiErrorKind) => void;
}

/**
 * A station of GET /api/v1/trains/stations, with the same layout, debounce
 * and error handling as the place picker of the flight search. Only what the backend
 * returned is listed; nothing is suggested by the app itself.
 */
export function StationPicker({ end, client, onSelect, onClose, onSessionError }: StationPickerProps) {
  const { t } = useI18n();
  const [query, setQuery] = useState("");
  const [state, setState] = useState<SearchState>({ status: "idle" });
  const [attempt, setAttempt] = useState(0);
  const debounced = useDebouncedValue(query.trim(), SEARCH_DEBOUNCE_MS);
  const inputRef = useRef<HTMLInputElement>(null);
  const inputId = useId();

  useEffect(() => {
    inputRef.current?.focus();
  }, []);

  useEffect(() => {
    if (debounced === "") {
      setState({ status: "idle" });
      return;
    }
    const controller = new AbortController();
    setState({ status: "loading" });
    client
      .searchStations({ q: debounced, limit: STATION_RESULTS, signal: controller.signal })
      .then((stations) => {
        if (!controller.signal.aborted) setState({ status: "done", stations });
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted || isAbortError(error)) return;
        const kind: ApiErrorKind = error instanceof ApiError ? error.kind : "server";
        if (SESSION_ERRORS.has(kind)) {
          onSessionError(kind);
          return;
        }
        setState({
          status: "error",
          kind,
          httpStatus: error instanceof ApiError ? error.status : null,
          retryable: error instanceof ApiError ? error.retryable : true,
        });
      });
    return () => controller.abort();
  }, [client, debounced, attempt, onSessionError]);

  return (
    <section className="picker" aria-labelledby={`${inputId}-title`}>
      <header className="picker__header">
        <button type="button" className="icon-button" onClick={onClose} aria-label={t("picker.back")}>
          <BackIcon />
        </button>
        <h2 id={`${inputId}-title`} className="picker__title">
          {t(end === "from" ? "trains.picker_from" : "trains.picker_to")}
        </h2>
      </header>

      <div className="search-field">
        <SearchIcon className="search-field__icon" />
        <label htmlFor={inputId} className="visually-hidden">
          {t("trains.picker_placeholder")}
        </label>
        <input
          id={inputId}
          ref={inputRef}
          className="search-field__input"
          type="search"
          inputMode="search"
          autoComplete="off"
          autoCorrect="off"
          spellCheck={false}
          enterKeyHint="search"
          maxLength={MAX_STATION_QUERY_LENGTH}
          placeholder={t("trains.picker_placeholder")}
          value={query}
          onChange={(event) => setQuery(event.target.value)}
        />
      </div>

      <div className="picker__results" aria-live="polite">
        {state.status === "idle" ? <p className="picker__hint">{t("trains.picker_hint")}</p> : null}
        {state.status === "loading" ? (
          <p className="picker__hint" role="status">
            {t("picker.loading")}
          </p>
        ) : null}
        {state.status === "error" && isSwitchedOff(state.httpStatus, state.retryable) ? (
          <div className="inline-error" role="alert">
            <p>{t("trains.disabled")}</p>
          </div>
        ) : null}
        {state.status === "error" && !isSwitchedOff(state.httpStatus, state.retryable) ? (
          <div className="inline-error" role="alert">
            <p>
              {state.kind === "validation" || state.kind === "bad_request"
                ? t("picker.invalid")
                : t(
                    state.kind === "network"
                      ? "status.network.body"
                      : state.kind === "rate_limited"
                        ? "status.rate_limited.body"
                        : state.kind === "unavailable"
                          ? "status.unavailable.body"
                          : "status.error.body",
                  )}
            </p>
            {state.retryable ? (
              <button type="button" className="button button--ghost" onClick={() => setAttempt((n) => n + 1)}>
                {t("action.retry")}
              </button>
            ) : null}
          </div>
        ) : null}
        {state.status === "done" && state.stations.length === 0 ? (
          <p className="picker__hint">{t("trains.picker_empty")}</p>
        ) : null}
        {state.status === "done" && state.stations.length > 0 ? (
          <>
            {/* A list of stations is not yet a search: say so. */}
            <p className="picker__hint">{t("trains.picker_next")}</p>
            <ul className="place-list">
              {state.stations.map((station) => (
                <li key={station.id}>
                  <button type="button" className="place-row" onClick={() => onSelect(station)}>
                    <span className="place-row__icon place-row__icon--station">
                      <TrainIcon />
                    </span>
                    <span className="place-row__text">
                      <span className="place-row__name">{station.name}</span>
                      {station.display_name && station.display_name !== station.name ? (
                        <span className="place-row__meta">{station.display_name}</span>
                      ) : null}
                    </span>
                  </button>
                </li>
              ))}
            </ul>
            <p className="picker__note">{t("trains.source")}</p>
          </>
        ) : null}
      </div>
    </section>
  );
}
