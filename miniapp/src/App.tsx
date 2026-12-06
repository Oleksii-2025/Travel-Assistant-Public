import { useCallback, useEffect, useState } from "react";

import type { ApiClient } from "./api/client";
import { ApiError, type ApiErrorKind } from "./api/errors";
import type { Me, Place } from "./api/types";
import { SettingsIcon } from "./components/Icons";
import { LanguageSwitcher } from "./components/LanguageSwitcher";
import { PlacePicker } from "./components/PlacePicker";
import { RouteCard, type Endpoint } from "./components/RouteCard";
import { SettingsScreen } from "./components/SettingsScreen";
import { StatusScreen, type StatusKind } from "./components/StatusScreen";
import { useI18n } from "./i18n/i18n";
import type { TelegramWebApp } from "./telegram/webapp";

type AuthState = { status: "ready" } | { status: StatusKind };

interface AppProps {
  webApp: TelegramWebApp | null;
  /** Whether the app was opened from Telegram with initData. */
  hasInitData: boolean;
  client: ApiClient;
}

export function App({ webApp, hasInitData, client }: AppProps) {
  const { t, setLanguage } = useI18n();
  const [auth, setAuth] = useState<AuthState>(
    hasInitData ? { status: "loading" } : { status: "outside" },
  );
  const [attempt, setAttempt] = useState(0);
  const [from, setFrom] = useState<Place | null>(null);
  const [to, setTo] = useState<Place | null>(null);
  const [picking, setPicking] = useState<Endpoint | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);

  useEffect(() => {
    if (!hasInitData) return;
    let cancelled = false;
    setAuth({ status: "loading" });
    client
      .authenticate()
      .then(() =>
        client.getMe().then(
          (me) => {
            if (!cancelled) setLanguage(me.language);
          },
          () => undefined,
        ),
      )
      .then(() => {
        if (!cancelled) setAuth({ status: "ready" });
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        setAuth({ status: error instanceof ApiError ? error.kind : "server" });
      });
    return () => {
      cancelled = true;
    };
  }, [client, hasInitData, attempt, setLanguage]);

  const retry = useCallback(() => {
    client.clearSession();
    setAttempt((n) => n + 1);
  }, [client]);

  const onSessionError = useCallback((kind: ApiErrorKind) => {
    setPicking(null);
    setSettingsOpen(false);
    setAuth({ status: kind });
  }, []);

  const onSaved = useCallback((me: Me) => setLanguage(me.language), [setLanguage]);

  // Telegram's own back button closes the picker or the settings (only inside Telegram).
  const overlayOpen = picking !== null || settingsOpen;
  useEffect(() => {
    const back = webApp?.BackButton;
    if (!back || !overlayOpen) return;
    const close = () => {
      setPicking(null);
      setSettingsOpen(false);
    };
    back.onClick(close);
    back.show();
    return () => {
      back.offClick(close);
      back.hide();
    };
  }, [webApp, overlayOpen]);

  const select = (place: Place) => {
    if (picking === "from") setFrom(place);
    if (picking === "to") setTo(place);
    setPicking(null);
  };

  const ready = auth.status === "ready";

  return (
    <div className="app">
      <header className="app-header">
        <div className="app-header__brand">
          <h1 className="app-header__title">{t("app.title")}</h1>
          <p className="app-header__subtitle">{t("app.subtitle")}</p>
        </div>
        <div className="app-header__tools">
          <LanguageSwitcher />
          {ready && !overlayOpen ? (
            <button
              type="button"
              className="header-button"
              onClick={() => setSettingsOpen(true)}
              aria-label={t("settings.open")}
              title={t("settings.open")}
            >
              <SettingsIcon />
            </button>
          ) : null}
        </div>
      </header>

      <main className="app-main">
        {auth.status !== "ready" ? (
          <StatusScreen kind={auth.status} onRetry={retry} />
        ) : settingsOpen ? (
          <SettingsScreen
            client={client}
            onClose={() => setSettingsOpen(false)}
            onSessionError={onSessionError}
            onSaved={onSaved}
          />
        ) : picking !== null ? (
          <PlacePicker
            endpoint={picking}
            client={client}
            onSelect={select}
            onClose={() => setPicking(null)}
            onSessionError={onSessionError}
          />
        ) : (
          <RouteCard
            from={from}
            to={to}
            onPick={setPicking}
            onSwap={() => {
              setFrom(to);
              setTo(from);
            }}
          />
        )}
      </main>
    </div>
  );
}
