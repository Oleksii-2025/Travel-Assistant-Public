import { useCallback, useEffect, useState } from "react";

import type { ApiClient } from "../api/client";
import { ApiError, SESSION_ERRORS, type ApiErrorKind } from "../api/errors";
import type { Me, MeUpdate, Place } from "../api/types";
import { useI18n } from "../i18n/i18n";
import { LANGUAGE_NAMES, LANGUAGES, type Language, type MessageKey } from "../i18n/messages";
import { BackIcon, PlaneIcon } from "./Icons";
import { PlacePicker } from "./PlacePicker";

interface SettingsScreenProps {
  client: ApiClient;
  onClose: () => void;
  /** Errors that end the session (401 after a retry, 403): handled by the app. */
  onSessionError: (kind: ApiErrorKind) => void;
  /** Called with the saved settings when the save included the language (the app applies
   * it). */
  onSaved: (me: Me) => void;
}

interface Airport {
  code: string;
  place: Place | null;
}

type Load = { status: "loading" } | { status: "error" } | { status: "ready"; me: Me };
type Save =
  | { status: "idle" }
  | { status: "saving" }
  | { status: "saved" }
  | { status: "error"; message: MessageKey };

function errorKind(error: unknown): ApiErrorKind {
  return error instanceof ApiError ? error.kind : "server";
}

function airportOf(me: Me): Airport | null {
  return me.home_airport === null ? null : { code: me.home_airport, place: me.home_airport_place };
}

/** Settings of the user stored by the backend (GET/PATCH /api/v1/me): the interface
 * language and the home airport. Changes are applied only after a successful save. */
export function SettingsScreen({ client, onClose, onSessionError, onSaved }: SettingsScreenProps) {
  const { t, language: shown } = useI18n();
  const [load, setLoad] = useState<Load>({ status: "loading" });
  const [attempt, setAttempt] = useState(0);
  // Chosen here and not saved yet; without it the interface language, which is the saved
  // one. The header switcher stays in reach and saves at once, so it ends a choice here.
  const [picked, setPicked] = useState<Language | null>(null);
  useEffect(() => setPicked(null), [shown]);
  const language = picked ?? shown;
  const [airport, setAirport] = useState<Airport | null>(null);
  const [picking, setPicking] = useState(false);
  const [save, setSave] = useState<Save>({ status: "idle" });

  useEffect(() => {
    const controller = new AbortController();
    setLoad({ status: "loading" });
    client
      .getMe(controller.signal)
      .then((me) => {
        if (controller.signal.aborted) return;
        setLoad({ status: "ready", me });
        setAirport(airportOf(me));
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        const kind = errorKind(error);
        if (SESSION_ERRORS.has(kind)) onSessionError(kind);
        else setLoad({ status: "error" });
      });
    return () => controller.abort();
  }, [client, attempt, onSessionError]);

  const changes = useCallback((): MeUpdate => {
    if (load.status !== "ready") return {};
    const update: MeUpdate = {};
    if (picked !== null && (picked !== shown || picked !== load.me.language)) update.language = picked;
    const code = airport?.code ?? null;
    if (code !== load.me.home_airport) update.home_airport = code;
    return update;
  }, [load, picked, shown, airport]);

  const submit = () => {
    const update = changes();
    if (Object.keys(update).length === 0) return;
    setSave({ status: "saving" });
    client
      .updateMe(update)
      .then((me) => {
        setLoad({ status: "ready", me });
        setPicked(null);
        setAirport(airportOf(me));
        setSave({ status: "saved" });
        if (update.language !== undefined) onSaved(me);
      })
      .catch((error: unknown) => {
        const kind = errorKind(error);
        if (SESSION_ERRORS.has(kind)) {
          onSessionError(kind);
          return;
        }
        setSave({
          status: "error",
          message: kind === "validation" ? "settings.invalid" : "settings.save_error",
        });
      });
  };

  if (picking) {
    return (
      <PlacePicker
        endpoint="from"
        title={t("picker.title_home")}
        onlyKind="airport"
        client={client}
        onSelect={(place) => {
          setAirport({ code: place.code, place });
          setSave({ status: "idle" });
          setPicking(false);
        }}
        onClose={() => setPicking(false)}
        onSessionError={onSessionError}
      />
    );
  }

  const header = (
    <header className="picker__header">
      <button type="button" className="icon-button" onClick={onClose} aria-label={t("settings.back")}>
        <BackIcon />
      </button>
      <h2 id="settings-title" className="picker__title">
        {t("settings.title")}
      </h2>
    </header>
  );

  if (load.status === "loading") {
    return (
      <section className="card settings" aria-labelledby="settings-title" aria-busy="true">
        {header}
        <p className="picker__hint" role="status">
          {t("settings.loading")}
        </p>
      </section>
    );
  }

  if (load.status === "error") {
    return (
      <section className="card settings" aria-labelledby="settings-title">
        {header}
        <div className="inline-error" role="alert">
          <p>{t("settings.load_error")}</p>
          <button type="button" className="button button--ghost" onClick={() => setAttempt((n) => n + 1)}>
            {t("action.retry")}
          </button>
        </div>
      </section>
    );
  }

  const dirty = Object.keys(changes()).length > 0;
  const saving = save.status === "saving";

  return (
    <section className="card settings" aria-labelledby="settings-title">
      {header}

      <fieldset className="settings__group">
        <legend className="settings__label">{t("settings.language")}</legend>
        <div className="settings__languages" role="radiogroup" aria-label={t("settings.language")}>
          {LANGUAGES.map((code) => (
            <button
              key={code}
              type="button"
              role="radio"
              lang={code}
              aria-checked={language === code}
              className={language === code ? "choice choice--active" : "choice"}
              onClick={() => {
                setPicked(code);
                setSave({ status: "idle" });
              }}
            >
              {LANGUAGE_NAMES[code]}
            </button>
          ))}
        </div>
        <p className="settings__hint">{t("settings.language_hint")}</p>
      </fieldset>

      <fieldset className="settings__group">
        <legend className="settings__label">{t("settings.home_airport")}</legend>
        <div className="settings__airport">
          <span className="place-field__icon">
            <PlaneIcon />
          </span>
          {airport ? (
            <span className="settings__airport-value">
              <span lang={airport.place?.display_lang}>{airport.place?.name ?? airport.code}</span>
              <span className="code-badge">{airport.code}</span>
            </span>
          ) : (
            <span className="place-field__placeholder">{t("settings.home_airport_none")}</span>
          )}
        </div>
        <div className="settings__actions">
          <button type="button" className="button button--ghost" onClick={() => setPicking(true)}>
            {t("settings.choose_airport")}
          </button>
          {airport ? (
            <button
              type="button"
              className="button button--ghost"
              onClick={() => {
                setAirport(null);
                setSave({ status: "idle" });
              }}
            >
              {t("settings.clear_airport")}
            </button>
          ) : null}
        </div>
      </fieldset>

      {save.status === "error" ? (
        <p className="route-card__warning" role="alert">
          {t(save.message)}
        </p>
      ) : null}
      {save.status === "saved" ? (
        <p className="settings__saved" role="status">
          {t("settings.saved")}
        </p>
      ) : null}

      <button
        type="button"
        className="button button--primary button--block"
        disabled={!dirty || saving}
        onClick={submit}
      >
        {saving ? t("settings.saving") : t("settings.save")}
      </button>
    </section>
  );
}
