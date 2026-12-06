import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { createApiClient } from "./api/client";
import type { Place } from "./api/types";
import { App } from "./App";
import { I18nProvider } from "./i18n/i18n";
import type { Language } from "./i18n/messages";
import type { TelegramWebApp } from "./telegram/webapp";
import {
  CDG,
  GVA,
  INIT_DATA,
  PAR,
  TOKEN,
  apiError,
  fakeFetch,
  header,
  me,
  places,
  session,
} from "./test/fakeBackend";

type Handler = Parameters<typeof fakeFetch>[0];

function fakeWebApp(): TelegramWebApp {
  return {
    initData: INIT_DATA,
    initDataUnsafe: { user: { id: 42, language_code: "en" } },
    colorScheme: "light",
    ready: vi.fn(),
    expand: vi.fn(),
    BackButton: { show: vi.fn(), hide: vi.fn(), onClick: vi.fn(), offClick: vi.fn() },
  };
}

/** Auth always succeeds; places are answered by `search` (by query text). */
function backend(search: (q: string, kind: string | null) => Place[] | Response): Handler {
  return (url) => {
    if (url.startsWith("/api/v1/auth")) return session();
    if (url.startsWith("/api/v1/me")) return me("en");
    const params = new URL(url, "https://app.example.test").searchParams;
    const result = search(params.get("q") ?? "", params.get("kind"));
    return result instanceof Response ? result : places(...result);
  };
}

function renderApp(handler: Handler, options: { inTelegram?: boolean; language?: Language } = {}) {
  const inTelegram = options.inTelegram ?? true;
  const fake = fakeFetch(handler);
  const webApp = inTelegram ? fakeWebApp() : null;
  const client = createApiClient({
    getInitData: () => (inTelegram ? INIT_DATA : null),
    fetchImpl: fake.fetchImpl,
  });
  render(
    <I18nProvider initialLanguage={options.language ?? "en"}>
      <App webApp={webApp} hasInitData={inTelegram} client={client} />
    </I18nProvider>,
  );
  return { calls: fake.calls, webApp, user: userEvent.setup() };
}

const catalog = (q: string): Place[] => {
  const text = q.toLowerCase();
  if (text.startsWith("gen") || text === "gva") return [GVA];
  if (text.startsWith("par")) return [PAR, CDG];
  return [];
};

async function pick(user: ReturnType<typeof userEvent.setup>, field: RegExp, query: string, name: RegExp) {
  await user.click(await screen.findByRole("button", { name: field }));
  await user.type(screen.getByRole("searchbox"), query);
  await user.click(await screen.findByRole("button", { name }));
}

describe("App", () => {
  it("outside Telegram asks to open the app in Telegram and calls nothing", async () => {
    const { calls } = renderApp(backend(catalog), { inTelegram: false });

    expect(await screen.findByRole("heading", { name: "Open in Telegram" })).toBeInTheDocument();
    expect(calls).toHaveLength(0);
  });

  it("an unregistered user is asked to start the bot", async () => {
    renderApp(() => apiError(403, "user_not_registered"));

    expect(await screen.findByRole("heading", { name: "Start the bot first" })).toBeInTheDocument();
  });

  it("expired initData asks to reopen the app, without a retry button", async () => {
    renderApp(() => apiError(401, "unauthorized"));

    expect(await screen.findByRole("heading", { name: "Session expired" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Try again" })).not.toBeInTheDocument();
  });

  it("a temporary outage can be retried", async () => {
    let auths = 0;
    const { user } = renderApp((url) => {
      if (url.startsWith("/api/v1/auth")) {
        auths += 1;
        return auths === 1 ? apiError(503, "service_unavailable", true) : session();
      }
      return places();
    });

    expect(
      await screen.findByRole("heading", { name: "Service temporarily unavailable" }),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("heading", { name: "Your trip" })).toBeInTheDocument();
  });

  it("a network failure shows the connection screen", async () => {
    renderApp(() => {
      throw new TypeError("Failed to fetch");
    });

    expect(await screen.findByRole("heading", { name: "No connection" })).toBeInTheDocument();
  });

  it("chooses departure and destination through the places API", async () => {
    const { calls, user } = renderApp(backend(catalog));

    await pick(user, /^From:/, "Genf", /Geneva Airport/);
    await pick(user, /^To:/, "Paris", /Paris Charles de Gaulle Airport/);

    expect(screen.getByRole("button", { name: /^From: Geneva Airport \(GVA\)/ })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /^To: Paris Charles de Gaulle Airport \(CDG\)/ }),
    ).toBeInTheDocument();
    const placeCalls = calls.filter((c) => c.url.startsWith("/api/v1/places"));
    expect(placeCalls.length).toBeGreaterThan(0);
    for (const call of placeCalls) {
      expect(header(call, "Authorization")).toBe(`Bearer ${TOKEN}`);
      expect(call.url).not.toContain(TOKEN);
    }
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });

  it("swaps departure and destination", async () => {
    const { user } = renderApp(backend(catalog));

    await pick(user, /^From:/, "GVA", /Geneva Airport/);
    await pick(user, /^To:/, "Paris", /^Paris\s*City/);
    await user.click(screen.getByRole("button", { name: "Swap departure and destination" }));

    expect(screen.getByRole("button", { name: /^From: Paris \(PAR\)/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^To: Geneva Airport \(GVA\)/ })).toBeInTheDocument();
  });

  it("warns when departure and destination are the same place", async () => {
    const { user } = renderApp(backend(catalog));

    await pick(user, /^From:/, "GVA", /Geneva Airport/);
    await pick(user, /^To:/, "Genf", /Geneva Airport/);

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Departure and destination must be different.",
    );
  });

  it("shows no prices and keeps fare search disabled", async () => {
    renderApp(backend(catalog));

    const search = await screen.findByRole("button", { name: "Search flights" });
    expect(search).toBeDisabled();
    expect(screen.getByText(/No prices are shown/)).toBeInTheDocument();
  });

  it("sends the kind filter and shows cities with their airports", async () => {
    const kinds: (string | null)[] = [];
    const { user } = renderApp(
      backend((q, kind) => {
        kinds.push(kind);
        return kind === "city" ? [PAR] : catalog(q);
      }),
    );

    await user.click(await screen.findByRole("button", { name: /^From:/ }));
    await user.click(screen.getByRole("radio", { name: "Cities" }));
    await user.type(screen.getByRole("searchbox"), "Paris");

    const row = await screen.findByRole("button", { name: /^Paris\s*City/ });
    expect(within(row).getByText("PAR")).toBeInTheDocument();
    expect(row).toHaveTextContent("Airports: CDG, ORY");
    expect(kinds).toContain("city");
  });

  it("an empty result says nothing was found and invents nothing", async () => {
    const { user } = renderApp(backend(() => []));

    await user.click(await screen.findByRole("button", { name: /^From:/ }));
    await user.type(screen.getByRole("searchbox"), "Atlantis");

    expect(await screen.findByText(/Nothing found/)).toBeInTheDocument();
    expect(screen.queryByRole("listitem")).not.toBeInTheDocument();
  });

  it("a catalog outage in the picker can be retried", async () => {
    let attempts = 0;
    const { user } = renderApp(
      backend(() => {
        attempts += 1;
        return attempts === 1 ? apiError(503, "service_unavailable", true) : [GVA];
      }),
    );

    await user.click(await screen.findByRole("button", { name: /^From:/ }));
    await user.type(screen.getByRole("searchbox"), "GVA");
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Please try again in a few minutes.");
    await user.click(within(alert).getByRole("button", { name: "Try again" }));

    expect(await screen.findByRole("button", { name: /Geneva Airport/ })).toBeInTheDocument();
  });

  it("a session lost during search shows the reopen screen", async () => {
    renderApp(
      backend(() => apiError(401, "unauthorized")), // auth succeeds, places always 401
    );
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: /^From:/ }));
    await user.type(screen.getByRole("searchbox"), "GVA");

    expect(await screen.findByRole("heading", { name: "Session expired" })).toBeInTheDocument();
  });

  it("switches the interface language", async () => {
    const { user } = renderApp(backend(catalog));

    await screen.findByRole("heading", { name: "Your trip" });
    await user.click(screen.getByRole("button", { name: "FR" }));
    expect(screen.getByRole("heading", { name: "Votre voyage" })).toBeInTheDocument();
    expect(document.documentElement.lang).toBe("fr");

    await user.click(screen.getByRole("button", { name: "RU" }));
    expect(screen.getByRole("heading", { name: "Ваша поездка" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "RU" })).toHaveAttribute("aria-pressed", "true");
  });

  it("uses Telegram's back button to close the picker", async () => {
    const { user, webApp } = renderApp(backend(catalog));

    await user.click(await screen.findByRole("button", { name: /^From:/ }));
    expect(webApp?.BackButton?.show).toHaveBeenCalled();

    const onClick = vi.mocked(webApp!.BackButton!.onClick);
    const close = onClick.mock.calls[0]?.[0];
    expect(close).toBeTypeOf("function");
    act(() => close?.());

    await waitFor(() =>
      expect(screen.getByRole("heading", { name: "Your trip" })).toBeInTheDocument(),
    );
    expect(webApp?.BackButton?.hide).toHaveBeenCalled();
  });
});
