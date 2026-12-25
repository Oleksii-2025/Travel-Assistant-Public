import { useEffect, useId, useRef, useState } from "react";

import type { ApiClient } from "../api/client";
import { ApiError, SESSION_ERRORS, isAbortError, type ApiErrorKind } from "../api/errors";
import { MAX_LIMIT, MAX_QUERY_LENGTH, type Place, type PlaceKind } from "../api/types";
import { useDebouncedValue } from "../hooks/useDebouncedValue";
import { useRadioKeys } from "../hooks/useRadioKeys";
import { useI18n } from "../i18n/i18n";
import type { MessageKey } from "../i18n/messages";
import type { Endpoint } from "./RouteCard";
import { BackIcon, CityIcon, PlaneIcon, SearchIcon } from "./Icons";

/** Waiting time after the last keystroke before the backend is asked. */
export const SEARCH_DEBOUNCE_MS = 250;

type KindFilter = "all" | PlaceKind;

const KIND_FILTERS: readonly KindFilter[] = ["all", "city", "airport"];

const KIND_LABELS: Record<KindFilter, MessageKey> = {
  all: "picker.kind_all",
  city: "picker.kind_city",
  airport: "picker.kind_airport",
};

type SearchState =
  | { status: "idle" }
  | { status: "loading" }
  | { status: "done"; places: Place[] }
  | { status: "error"; kind: ApiErrorKind };

interface PlacePickerProps {
  endpoint: Endpoint;
  client: ApiClient;
  onSelect: (place: Place) => void;
  onClose: () => void;
  /** Errors that end the session (401 after a retry, 403): handled by the app. */
  onSessionError: (kind: ApiErrorKind) => void;
  /** Overrides the title derived from `endpoint` (e.g. the home airport in Settings). */
  title?: string;
  /** Restricts the search to one kind and hides the kind filter. */
  onlyKind?: PlaceKind;
  /** A website guest: names follow the header language, there are no settings. */
  guest?: boolean;
}

export function PlacePicker({
  endpoint,
  client,
  onSelect,
  onClose,
  onSessionError,
  title: titleOverride,
  onlyKind,
  guest = false,
}: PlacePickerProps) {
  const { t } = useI18n();
  const [query, setQuery] = useState("");
  const [kind, setKind] = useState<KindFilter>(onlyKind ?? "all");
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
      .searchPlaces({
        q: debounced,
        kind: kind === "all" ? undefined : kind,
        limit: MAX_LIMIT,
        signal: controller.signal,
      })
      .then((places) => {
        if (!controller.signal.aborted) setState({ status: "done", places });
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted || isAbortError(error)) return;
        const errorKind: ApiErrorKind = error instanceof ApiError ? error.kind : "server";
        if (SESSION_ERRORS.has(errorKind)) {
          onSessionError(errorKind);
          return;
        }
        setState({ status: "error", kind: errorKind });
      });
    return () => controller.abort();
  }, [client, debounced, kind, attempt, onSessionError]);

  /** A city without a code of its own (New York): show its airports to choose from. */
  const choose = (place: Place) => {
    if (place.code !== "") {
      onSelect(place);
      return;
    }
    setKind("airport");
    setQuery(place.name);
    inputRef.current?.focus();
  };

  const title =
    titleOverride ?? (endpoint === "from" ? t("picker.title_from") : t("picker.title_to"));
  // Arrows, Home and End on the filter's buttons only (the search box keeps its own keys).
  const kindKeys = useRadioKeys(KIND_FILTERS, setKind);

  return (
    <section className="picker" aria-labelledby={`${inputId}-title`}>
      <header className="picker__header">
        <button type="button" className="icon-button" onClick={onClose} aria-label={t("picker.back")}>
          <BackIcon />
        </button>
        <h2 id={`${inputId}-title`} className="picker__title">
          {title}
        </h2>
      </header>

      <div className="search-field">
        <SearchIcon className="search-field__icon" />
        <label htmlFor={inputId} className="visually-hidden">
          {t("picker.placeholder")}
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
          maxLength={MAX_QUERY_LENGTH}
          placeholder={t("picker.placeholder")}
          value={query}
          onChange={(event) => setQuery(event.target.value)}
        />
      </div>

      <div
        className="segmented"
        role="radiogroup"
        aria-label={t("picker.kind_label")}
        hidden={onlyKind !== undefined}
      >
        {KIND_FILTERS.map((option) => (
          <button
            key={option}
            ref={kindKeys.register(option)}
            type="button"
            role="radio"
            aria-checked={kind === option}
            tabIndex={kind === option ? 0 : -1}
            className={kind === option ? "segmented__item segmented__item--active" : "segmented__item"}
            onClick={() => setKind(option)}
            onKeyDown={(event) => kindKeys.onKeyDown(event, option)}
          >
            {t(KIND_LABELS[option])}
          </button>
        ))}
      </div>

      <div className="picker__results" aria-live="polite">
        {state.status === "idle" ? <p className="picker__hint">{t("picker.hint")}</p> : null}
        {state.status === "loading" ? (
          <p className="picker__hint" role="status">
            {t("picker.loading")}
          </p>
        ) : null}
        {state.status === "error" ? (
          <div className="inline-error" role="alert">
            <p>
              {state.kind === "validation" || state.kind === "bad_request"
                ? t("picker.invalid")
                : t(
                    state.kind === "network"
                      ? "status.network.body"
                      : state.kind === "rate_limited"
                        ? "status.rate_limited.body"
                        : "status.unavailable.body",
                  )}
            </p>
            <button type="button" className="button button--ghost" onClick={() => setAttempt((n) => n + 1)}>
              {t("action.retry")}
            </button>
          </div>
        ) : null}
        {state.status === "done" && state.places.length === 0 ? (
          <p className="picker__hint">{t("picker.empty")}</p>
        ) : null}
        {state.status === "done" && state.places.length > 0 ? (
          <>
            <ul className="place-list">
              {state.places.map((place) => (
                <li key={`${place.kind}-${place.code}-${place.name}`}>
                  <button
                    type="button"
                    className={
                      place.kind === "airport" && place.city_code
                        ? "place-row place-row--nested"
                        : "place-row"
                    }
                    onClick={() => choose(place)}
                  >
                    <span className={`place-row__icon place-row__icon--${place.kind}`}>
                      {place.kind === "city" ? <CityIcon /> : <PlaneIcon />}
                    </span>
                    <span className="place-row__text">
                      <span className="place-row__name" lang={place.display_lang}>
                        {place.name}
                      </span>
                      <span className="place-row__meta">
                        {place.kind === "city" ? t("picker.city") : t("picker.airport")} ·{" "}
                        {place.country}
                        {place.kind === "city" && place.airports.length > 0
                          ? ` · ${t("picker.city_airports", { codes: place.airports.join(", ") })}`
                          : ""}
                      </span>
                    </span>
                    {place.code !== "" ? <span className="code-badge">{place.code}</span> : null}
                  </button>
                </li>
              ))}
            </ul>
            <p className="picker__note">{t(guest ? "picker.names_note_guest" : "picker.names_note")}</p>
          </>
        ) : null}
      </div>
    </section>
  );
}
