/**
 * Local look at the Mini App's screens without Telegram, backend, database or keys.
 * Only on the Vite dev server and only with VITE_LOCAL_PREVIEW=true:
 * then http://127.0.0.1:5173/ opens this file instead of `src/main.tsx` (vite.config.ts,
 * `localPreview`). Options: `?lang=de`, `?flights=off`, `?trains=off`, `?view=website` (a
 * visitor of travel-assistant.ch instead of a Telegram user), `?links=off` (the backend's
 * AVIASALES_SEARCH_LINKS_ENABLED is off).
 *
 * The real `App`, styles and API client over an in-memory backend (`mockApi.ts`): every
 * answer is made-up and the badge says so. The real sign-in is not changed or bypassed: the
 * real backend is never asked, and the initData here is not signed, so it would refuse it.
 * Not part of the build: nothing in `src/` refers to this folder, `vite build` does not
 * swap the entry, and the Docker context does not contain this folder.
 */
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";

import { App } from "../src/App";
import { createApiClient } from "../src/api/client";
import { I18nProvider, normalizeLanguage } from "../src/i18n/i18n";
import { DEFAULT_LANGUAGE } from "../src/i18n/messages";
import "../src/styles.css";
import type { TelegramWebApp } from "../src/telegram/webapp";
import { previewAllowed } from "./allowed";
import { createPreviewBackend, LINK_ORIGIN } from "./mockApi";
import { PreviewBadge } from "./PreviewBadge";

/** Not Telegram's data: no signature, no real user. */
const PREVIEW_INIT_DATA = "local-preview";

function start(root: HTMLElement): void {
  const options = new URLSearchParams(window.location.search);
  const language =
    [options.get("lang"), ...navigator.languages]
      .map(normalizeLanguage)
      .find((code) => code !== null) ?? DEFAULT_LANGUAGE;
  const website = options.get("view") === "website";
  const links = options.get("links") !== "off";
  const backend = createPreviewBackend(language, {
    guest: website,
    links,
    flights: options.get("flights") !== "off",
    trains: options.get("trains") !== "off",
  });
  const linkListeners = new Set<(url: string) => void>();
  const onLink = (listener: (url: string) => void) => {
    linkListeners.add(listener);
    return () => void linkListeners.delete(listener);
  };

  // The least of Telegram.WebApp the app needs; links are named in the badge, not opened.
  const nothing = () => undefined;
  const webApp: TelegramWebApp = {
    initData: PREVIEW_INIT_DATA,
    initDataUnsafe: {},
    colorScheme: "light",
    ready: nothing,
    expand: nothing,
    openLink: (url) => linkListeners.forEach((listener) => listener(url)),
    BackButton: { show: nothing, hide: nothing, onClick: nothing, offClick: nothing },
  };
  // The website opens links in a new tab: here they are named in the badge as well.
  if (website) {
    window.open = (url) => {
      linkListeners.forEach((listener) => listener(String(url)));
      return null;
    };
  }
  const client = createApiClient({
    getInitData: () => (website ? null : PREVIEW_INIT_DATA),
    getLanguage: () => language,
    fetchImpl: backend.fetchImpl,
    linkOrigin: LINK_ORIGIN,
  });

  createRoot(root).render(
    <StrictMode>
      <I18nProvider initialLanguage={language}>
        <App
          webApp={website ? null : webApp}
          hasInitData={!website}
          client={client}
          flightsEnabled
          trainsEnabled
          partnerLinksEnabled={false}
          observationsEnabled={false}
        />
      </I18nProvider>
      <PreviewBadge
        view={`${website ? "website" : "Telegram"}, Aviasales link ${links ? "on" : "off"}`}
        onScenario={backend.setScenario}
        onLink={onLink}
      />
    </StrictMode>,
  );
}

const root = document.getElementById("root");
if (root === null) throw new Error("#root element is missing");
if (previewAllowed(import.meta.env)) start(root);
else root.textContent = "The local preview is off. It needs the dev server and VITE_LOCAL_PREVIEW=true.";
