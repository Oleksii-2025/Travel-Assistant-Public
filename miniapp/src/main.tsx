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
  readColorScheme,
  readInitData,
  readLanguageHint,
} from "./telegram/webapp";

const webApp = getWebApp();
announceReady(webApp);
document.documentElement.dataset.theme = readColorScheme(webApp);

const client = createApiClient({ getInitData: () => readInitData(getWebApp()) });
const initialLanguage = normalizeLanguage(readLanguageHint(webApp)) ?? DEFAULT_LANGUAGE;

const root = document.getElementById("root");
if (root === null) throw new Error("#root element is missing");

createRoot(root).render(
  <StrictMode>
    <I18nProvider initialLanguage={initialLanguage}>
      <App webApp={webApp} hasInitData={readInitData(webApp) !== null} client={client} />
    </I18nProvider>
  </StrictMode>,
);
