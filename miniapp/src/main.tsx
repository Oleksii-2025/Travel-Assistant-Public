import { StrictMode } from "react";
import { createRoot } from "react-dom/client";

import { createApiClient } from "./api/client";
import { App } from "./App";
import { I18nProvider, normalizeLanguage } from "./i18n/i18n";
import { DEFAULT_LANGUAGE } from "./i18n/messages";
import "./styles.css";
import {
  announceReady,
  getWebApp,
  readInitData,
  readLanguageHint,
  watchTelegramEnvironment,
} from "./telegram/webapp";

const webApp = getWebApp();
announceReady(webApp);
// Theme and height follow Telegram for the page's lifetime (handlers live as long as the page).
watchTelegramEnvironment(webApp);

const client = createApiClient({
  getInitData: () => readInitData(getWebApp()),
  getLanguage: () => document.documentElement.lang, // kept current by I18nProvider
});
const initialLanguage =
  [readLanguageHint(webApp), ...navigator.languages].map(normalizeLanguage).find((code) => code !== null) ??
  DEFAULT_LANGUAGE;

const root = document.getElementById("root");
if (root === null) throw new Error("#root element is missing");

createRoot(root).render(
  <StrictMode>
    <I18nProvider initialLanguage={initialLanguage}>
      <App webApp={webApp} hasInitData={readInitData(webApp) !== null} client={client} />
    </I18nProvider>
  </StrictMode>,
);
