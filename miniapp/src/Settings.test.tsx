import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { createApiClient } from "./api/client";
import type { Me, Place } from "./api/types";
import { App } from "./App";
import { I18nProvider } from "./i18n/i18n";
import { MESSAGES } from "./i18n/messages";
import { startLanguage } from "./i18n/startLanguage";
import type { TelegramWebApp } from "./telegram/webapp";
import {
  GVA,
  INIT_DATA,
  TOKEN,
  ZRH,
  apiError,
  fakeFetch,
  header,
  json,
  places,
  session,
  type Call,
} from "./test/fakeBackend";

type Handler = Parameters<typeof fakeFetch>[0];
type Override = (method: string, body: unknown) => Response | undefined;

function fakeWebApp(code: string | undefined): TelegramWebApp {
  return {
    initData: INIT_DATA,
    initDataUnsafe: { user: { id: 42, language_code: code } },
    colorScheme: "light",
    ready: vi.fn(),
    expand: vi.fn(),
    BackButton: { show: vi.fn(), hide: vi.fn(), onClick: vi.fn(), offClick: vi.fn() },
  };
}

const AIRPORTS: Record<string, Place> = { GVA, ZRH };

/** `override` can answer /me first. */
function backend(initial: Me, override: Override = () => undefined): Handler {
  let stored = { ...initial };
  return (url, init) => {
    if (url.startsWith("/api/v1/auth")) return session();
    if (url.startsWith("/api/v1/me")) {
      const method = init.method ?? "GET";
      const body: unknown = init.body ? JSON.parse(String(init.body)) : undefined;
      const answer = override(method, body);
      if (answer) return answer;
      if (method === "PATCH") {
        const update = body as { language?: Me["language"]; home_airport?: string | null };
        if (update.language) stored = { ...stored, language: update.language };
        if (update.home_airport !== undefined) {
          const place = update.home_airport === null ? null : (AIRPORTS[update.home_airport] ?? null);
          stored = { ...stored, home_airport: place?.code ?? null, home_airport_place: place };
        }
      }
      return json(200, stored, { "Cache-Control": "no-store" });
    }
    const q = new URL(url, "https://app.example.test").searchParams.get("q") ?? "";
    return places(...Object.values(AIRPORTS).filter((p) => p.code === q.toUpperCase()));
  };
}

const EMPTY: Me = { guest: false, language: "en", home_airport: null, home_airport_place: null, partner_links_available: false, search_links_available: false, flights_available: true, trains_available: true };

/** One launch of the Mini App, started like main.tsx; `telegram` is Telegram's language. */
function renderApp(handler: Handler, telegram: string | undefined = "en") {
  const webApp = fakeWebApp(telegram);
  const fake = fakeFetch(handler);
  const client = createApiClient({ getInitData: () => INIT_DATA, fetchImpl: fake.fetchImpl });
  render(
    <I18nProvider initialLanguage={startLanguage(webApp, ["ru-RU"])}>
      <App webApp={webApp} hasInitData client={client} />
    </I18nProvider>,
  );
  return { calls: fake.calls, user: userEvent.setup() };
}

function patches(calls: Call[]): unknown[] {
  return calls
    .filter((c) => c.url === "/api/v1/me" && c.init.method === "PATCH")
    .map((c) => JSON.parse(String(c.init.body)));
}

async function openSettings(user: ReturnType<typeof userEvent.setup>, label = "Settings") {
  await user.click(await screen.findByRole("button", { name: label }));
  return screen.findByRole("radiogroup");
}

describe("Settings", () => {
  it.each([
    ["fr", "ru", "fr"],
    ["de", "ru", "de"],
    ["it", "ru", "it"],
    ["ru", "fr", "ru"],
    ["en", "ru", "en"],
    ["de-CH", "ru", "de"],
    ["pt-BR", "ru", "en"],
    ["", "ru", "en"],
  ] as const)("Telegram %s, stored %s: opens in %s", async (telegram, stored, expected) => {
    const { calls } = renderApp(backend({ ...EMPTY, language: stored }), telegram);

    const t = MESSAGES[expected];
    expect(await screen.findByRole("button", { name: t["settings.open"] })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: t["route.title"] })).toBeInTheDocument();
    expect(screen.getByText(t["app.subtitle"])).toBeInTheDocument();
    expect(document.documentElement.lang).toBe(expected);
    expect(patches(calls)).toEqual([]);
  });

  it("follows Telegram when its language changed before the next launch", async () => {
    const handler = backend({ ...EMPTY, language: "ru" });
    for (const code of ["fr", "de", "it", "ru", "en"] as const) {
      renderApp(handler, code);
      expect(await screen.findByRole("heading", { name: MESSAGES[code]["route.title"] })).toBeInTheDocument();
      cleanup();
    }
  });

  it("still opens in Telegram's language when the settings cannot be read", async () => {
    renderApp(backend(EMPTY, () => apiError(503, "service_unavailable", true)));

    expect(await screen.findByRole("heading", { name: "Your trip" })).toBeInTheDocument();
  });

  it("shows the settings button only once the session is ready", async () => {
    renderApp(backend(EMPTY));

    expect(screen.queryByRole("button", { name: "Settings" })).not.toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Settings" })).toBeInTheDocument();
  });

  it("loads the current settings with the Bearer token", async () => {
    const { calls, user } = renderApp(backend({ guest: false, language: "en", home_airport: "ZRH", home_airport_place: ZRH, partner_links_available: false, search_links_available: false, flights_available: true, trains_available: true }));

    const languages = await openSettings(user);

    expect(within(languages).getByRole("radio", { name: "English" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByText("Zurich Airport")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    const meCalls = calls.filter((c) => c.url === "/api/v1/me");
    expect(meCalls.length).toBeGreaterThan(0);
    for (const call of meCalls) {
      expect(header(call, "Authorization")).toBe(`Bearer ${TOKEN}`);
    }
    expect(window.localStorage.length).toBe(0);
  });

  it("changes the language only after saving", async () => {
    const { calls, user } = renderApp(backend(EMPTY));

    const languages = await openSettings(user);
    await user.click(within(languages).getByRole("radio", { name: "Français" }));

    expect(screen.getByRole("heading", { name: "Settings" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByText("Paramètres enregistrés.")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Paramètres" })).toBeInTheDocument();
    await waitFor(() => expect(document.documentElement.lang).toBe("fr"));
    expect(patches(calls)).toEqual([{ language: "fr" }]);

    await user.click(screen.getByRole("button", { name: "Retour" }));
    expect(screen.getByRole("heading", { name: "Votre voyage" })).toBeInTheDocument();
  });

  it("chooses the home airport among airports of the catalog", async () => {
    const { calls, user } = renderApp(backend(EMPTY));

    await openSettings(user);
    expect(screen.getByText("Not set")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Choose an airport" }));
    expect(screen.getByRole("heading", { name: "Home airport" })).toBeInTheDocument();
    expect(screen.queryByRole("radio", { name: "Cities" })).not.toBeInTheDocument();
    await user.type(screen.getByRole("searchbox"), "GVA");
    await user.click(await screen.findByRole("button", { name: /Geneva Airport/ }));

    expect(screen.getByText("Geneva Airport")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByText("Settings saved.")).toBeInTheDocument();
    expect(patches(calls)).toEqual([{ home_airport: "GVA" }]);
    const search = calls.find((c) => c.url.startsWith("/api/v1/places?"));
    expect(new URL(search!.url, "https://app.example.test").searchParams.get("kind")).toBe("airport");
  });

  it("removes the home airport", async () => {
    const { calls, user } = renderApp(backend({ guest: false, language: "en", home_airport: "GVA", home_airport_place: GVA, partner_links_available: false, search_links_available: false, flights_available: true, trains_available: true }));

    await openSettings(user);
    await user.click(screen.getByRole("button", { name: "Remove" }));
    expect(screen.getByText("Not set")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByText("Settings saved.")).toBeInTheDocument();
    expect(patches(calls)).toEqual([{ home_airport: null }]);
  });

  it("explains a rejected airport and keeps the current language", async () => {
    const { user } = renderApp(
      backend(EMPTY, (method) => (method === "PATCH" ? apiError(422, "validation_error") : undefined)),
    );

    const languages = await openSettings(user);
    await user.click(within(languages).getByRole("radio", { name: "Deutsch" }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This airport cannot be selected. Please choose another one.",
    );
    expect(document.documentElement.lang).toBe("en");
    expect(screen.queryByText("Settings saved.")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("reports a failed save and lets the user try again", async () => {
    let failures = 1;
    const { calls, user } = renderApp(
      backend(EMPTY, (method) => {
        if (method !== "PATCH" || failures === 0) return undefined;
        failures -= 1;
        return apiError(503, "service_unavailable", true);
      }),
    );

    const languages = await openSettings(user);
    await user.click(within(languages).getByRole("radio", { name: "Italiano" }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Settings could not be saved. Please try again.",
    );
    expect(document.documentElement.lang).toBe("en");
    expect(screen.queryByText("Settings saved.")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Impostazioni salvate.")).toBeInTheDocument();
    expect(patches(calls)).toHaveLength(2);
  });

  it("a loading error can be retried", async () => {
    let gets = 0;
    const { user } = renderApp(
      backend(EMPTY, (method) => {
        if (method !== "GET") return undefined;
        gets += 1;
        return gets === 2 ? apiError(503, "service_unavailable", true) : undefined; // 1st: app start
      }),
    );

    await user.click(await screen.findByRole("button", { name: "Settings" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Settings could not be loaded.");
    await user.click(within(alert).getByRole("button", { name: "Try again" }));

    expect(await screen.findByRole("radiogroup")).toBeInTheDocument();
  });

  it("shows a loading state while the settings are read", async () => {
    let release: (() => void) | undefined;
    let gets = 0;
    const handler = backend(EMPTY);
    const { user } = renderApp((url, init) => {
      if (url === "/api/v1/me" && (init.method ?? "GET") === "GET" && ++gets === 2) {
        return new Promise<Response>((resolve) => {
          release = () => resolve(handler(url, init) as Response);
        });
      }
      return handler(url, init);
    });

    await user.click(await screen.findByRole("button", { name: "Settings" }));
    expect(await screen.findByRole("status")).toHaveTextContent("Loading settings…");
    release?.();
    expect(await screen.findByRole("radiogroup")).toBeInTheDocument();
  });

  it("a session lost in the settings shows the reopen screen", async () => {
    let gets = 0;
    const { user } = renderApp(
      backend(EMPTY, (method) => {
        if (method !== "GET") return undefined;
        gets += 1;
        return gets >= 2 ? apiError(401, "unauthorized") : undefined;
      }),
    );

    await user.click(await screen.findByRole("button", { name: "Settings" }));

    expect(await screen.findByRole("heading", { name: "Session expired" })).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("radiogroup")).not.toBeInTheDocument());
  });
});

describe("Header language switcher (temporary choice)", () => {
  it("does not save the choice, and a new launch is in Telegram's language", async () => {
    const handler = backend({ ...EMPTY, language: "de" });
    const first = renderApp(handler, "de");

    expect(await screen.findByRole("heading", { name: "Ihre Reise" })).toBeInTheDocument();
    await first.user.click(screen.getByRole("button", { name: "FR" }));
    expect(screen.getByRole("heading", { name: "Votre voyage" })).toBeInTheDocument();
    expect(document.documentElement.lang).toBe("fr");
    expect(patches(first.calls)).toEqual([]);

    cleanup();
    const second = renderApp(handler, "de");

    expect(await screen.findByRole("heading", { name: "Ihre Reise" })).toBeInTheDocument();
    await waitFor(() => expect(document.documentElement.lang).toBe("de"));
    expect(patches(second.calls)).toEqual([]);
  });

  it("Settings show the saved language, not the temporary one", async () => {
    const { calls, user } = renderApp(backend({ ...EMPTY, language: "de" }), "de");

    await screen.findByRole("heading", { name: "Ihre Reise" });
    await user.click(screen.getByRole("button", { name: "FR" }));
    const languages = await openSettings(user, "Paramètres");

    expect(within(languages).getByRole("radio", { name: "Deutsch" })).toHaveAttribute("aria-checked", "true");
    expect(within(languages).getByRole("radio", { name: "Français" })).toHaveAttribute("aria-checked", "false");

    await user.click(screen.getByRole("button", { name: "Retour" }));
    expect(screen.getByRole("heading", { name: "Votre voyage" })).toBeInTheDocument();
    expect(patches(calls)).toEqual([]);
  });

  it("saving only the airport keeps the temporary language; a new launch is in Telegram's", async () => {
    const handler = backend(EMPTY);
    const { calls, user } = renderApp(handler);

    await screen.findByRole("heading", { name: "Your trip" });
    await user.click(screen.getByRole("button", { name: "FR" }));
    await openSettings(user, "Paramètres");
    await chooseGeneva(user, "Choisir un aéroport");
    await user.click(screen.getByRole("button", { name: "Enregistrer" }));

    expect(await screen.findByText("Paramètres enregistrés.")).toBeInTheDocument();
    expect(document.documentElement.lang).toBe("fr");
    expect(patches(calls)).toEqual([{ home_airport: "GVA" }]);
    await user.click(screen.getByRole("button", { name: "Retour" }));
    expect(screen.getByRole("heading", { name: "Votre voyage" })).toBeInTheDocument();

    cleanup();
    renderApp(handler);
    expect(await screen.findByRole("heading", { name: "Your trip" })).toBeInTheDocument();
    expect(document.documentElement.lang).toBe("en");
  });

  it("an explicit save in Settings applies and stores the language over the temporary one", async () => {
    const handler = backend(EMPTY);
    const { calls, user } = renderApp(handler);

    await screen.findByRole("heading", { name: "Your trip" });
    await user.click(screen.getByRole("button", { name: "FR" }));
    const languages = await openSettings(user, "Paramètres");
    await user.click(within(languages).getByRole("radio", { name: "Italiano" }));
    await user.click(screen.getByRole("button", { name: "Enregistrer" }));

    expect(await screen.findByText("Impostazioni salvate.")).toBeInTheDocument();
    await waitFor(() => expect(document.documentElement.lang).toBe("it"));
    expect(patches(calls)).toEqual([{ language: "it" }]);

    cleanup();
    renderApp(handler);
    expect(await screen.findByRole("heading", { name: "Your trip" })).toBeInTheDocument();
    expect(document.documentElement.lang).toBe("en");
  });

  it("saving the language together with the airport applies the language", async () => {
    const { calls, user } = renderApp(backend(EMPTY));

    await screen.findByRole("heading", { name: "Your trip" });
    await user.click(screen.getByRole("button", { name: "FR" }));
    const languages = await openSettings(user, "Paramètres");
    await user.click(within(languages).getByRole("radio", { name: "Deutsch" }));
    await chooseGeneva(user, "Choisir un aéroport");
    await user.click(screen.getByRole("button", { name: "Enregistrer" }));

    expect(await screen.findByText("Einstellungen gespeichert.")).toBeInTheDocument();
    await waitFor(() => expect(document.documentElement.lang).toBe("de"));
    expect(patches(calls)).toEqual([{ language: "de", home_airport: "GVA" }]);
  });

  it("keeps the temporary language across a retry after a 503", async () => {
    let auths = 0;
    const saved = backend({ ...EMPTY, language: "de" });
    const { calls, user } = renderApp((url, init) => {
      if (url.startsWith("/api/v1/auth") && ++auths === 1) return apiError(503, "service_unavailable", true);
      return saved(url, init);
    });

    expect(await screen.findByRole("heading", { name: "Service temporarily unavailable" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "FR" }));
    await user.click(screen.getByRole("button", { name: "Réessayer" }));

    expect(await screen.findByRole("heading", { name: "Votre voyage" })).toBeInTheDocument();
    expect(document.documentElement.lang).toBe("fr");
    expect(calls.some((c) => c.url === "/api/v1/me")).toBe(true);
    expect(patches(calls)).toEqual([]);
  });
});

describe("Language at startup", () => {
  it("a retry after a 503 stays in Telegram's language, not the stored one", async () => {
    let auths = 0;
    const saved = backend({ ...EMPTY, language: "de" });
    const { user } = renderApp((url, init) => {
      if (url.startsWith("/api/v1/auth") && ++auths === 1) return apiError(503, "service_unavailable", true);
      return saved(url, init);
    });

    expect(await screen.findByRole("heading", { name: "Service temporarily unavailable" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Try again" }));

    expect(await screen.findByRole("heading", { name: "Your trip" })).toBeInTheDocument();
    expect(document.documentElement.lang).toBe("en");
  });

  it("a header choice made while /me is loading is not overwritten by the response", async () => {
    const handler = backend({ ...EMPTY, language: "de" });
    const gate: { release?: () => void } = {};
    const { calls, user } = renderApp((url, init) => {
      if (url !== "/api/v1/me" || gate.release !== undefined) return handler(url, init);
      return new Promise<Response>((resolve) => {
        gate.release = () => resolve(handler(url, init) as Response);
      });
    });

    await waitFor(() => expect(gate.release).toBeDefined());
    await user.click(screen.getByRole("button", { name: "FR" }));
    gate.release?.();

    expect(await screen.findByRole("heading", { name: "Votre voyage" })).toBeInTheDocument();
    expect(document.documentElement.lang).toBe("fr");
    expect(patches(calls)).toEqual([]);
  });
});

async function chooseGeneva(user: ReturnType<typeof userEvent.setup>, chooseLabel: string) {
  await user.click(screen.getByRole("button", { name: chooseLabel }));
  await user.type(screen.getByRole("searchbox"), "GVA");
  await user.click(await screen.findByRole("button", { name: /Geneva Airport/ }));
}
