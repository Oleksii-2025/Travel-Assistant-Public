import { afterEach, describe, expect, it, vi } from "vitest";

import {
  APP_HEIGHT_VARIABLE,
  applyTelegramTheme,
  applyViewportHeight,
  getWebApp,
  openExternalLink,
  watchTelegramEnvironment,
  type TelegramEventType,
  type TelegramWebApp,
} from "./webapp";

const THEME_VARIABLES = ["--bg", "--surface", "--surface-muted", "--text", "--text-muted"];

/** A Web App double whose onEvent/offEvent keep real handler lists, like the official script. */
function fakeWebApp(overrides: Partial<TelegramWebApp> = {}) {
  const handlers: Record<TelegramEventType, Array<() => void>> = {
    themeChanged: [],
    viewportChanged: [],
  };
  const app: TelegramWebApp = {
    initData: "",
    initDataUnsafe: {},
    colorScheme: "light",
    ready: vi.fn(),
    expand: vi.fn(),
    onEvent: vi.fn((type: TelegramEventType, handler: () => void) => {
      if (!handlers[type].includes(handler)) handlers[type].push(handler);
    }),
    offEvent: vi.fn((type: TelegramEventType, handler: () => void) => {
      handlers[type] = handlers[type].filter((h) => h !== handler);
    }),
    ...overrides,
  };
  const emit = (type: TelegramEventType) => handlers[type].forEach((h) => h());
  return { app, handlers, emit };
}

function root(): HTMLElement {
  return document.createElement("div");
}

function themeVariables(element: HTMLElement): Record<string, string> {
  const result: Record<string, string> = {};
  for (const name of Array.from(element.style)) {
    result[name] = element.style.getPropertyValue(name);
  }
  return result;
}

const FULL_THEME = {
  bg_color: "#ffffff",
  text_color: "#000000",
  hint_color: "#999999",
  secondary_bg_color: "#efeff3",
  section_bg_color: "#fafafa",
  subtitle_text_color: "#6d6d72",
};

afterEach(() => {
  const html = document.documentElement;
  for (const name of [...THEME_VARIABLES, APP_HEIGHT_VARIABLE]) html.style.removeProperty(name);
  delete html.dataset.theme;
  delete window.Telegram;
});

describe("getWebApp", () => {
  it("is null without the official script and the Web App object with it", () => {
    expect(getWebApp()).toBeNull();
    const { app } = fakeWebApp();
    window.Telegram = { WebApp: app };
    expect(getWebApp()).toBe(app);
  });
});

describe("applyTelegramTheme", () => {
  it("uses the light theme and no Telegram colours outside Telegram", () => {
    const element = root();
    applyTelegramTheme(null, element);
    expect(element.dataset.theme).toBe("light");
    expect(themeVariables(element)).toEqual({});
  });

  it("follows the colour scheme", () => {
    const element = root();
    applyTelegramTheme(fakeWebApp({ colorScheme: "dark" }).app, element);
    expect(element.dataset.theme).toBe("dark");
    applyTelegramTheme(fakeWebApp({ colorScheme: "light" }).app, element);
    expect(element.dataset.theme).toBe("light");
    applyTelegramTheme(fakeWebApp({ colorScheme: undefined }).app, element);
    expect(element.dataset.theme).toBe("light");
  });

  it("maps backgrounds, surfaces and both text colours from themeParams", () => {
    const element = root();
    applyTelegramTheme(fakeWebApp({ themeParams: FULL_THEME }).app, element);
    expect(themeVariables(element)).toEqual({
      "--bg": "#efeff3",
      "--surface": "#fafafa",
      "--surface-muted": "#efeff3",
      "--text": "#000000",
      "--text-muted": "#6d6d72",
    });
  });

  it("falls back to the fields older clients send (bg, text and hint only)", () => {
    const element = root();
    const themeParams = { bg_color: "#17212b", text_color: "#f5f5f5", hint_color: "#708499" };
    applyTelegramTheme(fakeWebApp({ colorScheme: "dark", themeParams }).app, element);
    expect(themeVariables(element)).toEqual({
      "--bg": "#17212b",
      "--surface": "#17212b",
      "--text": "#f5f5f5",
      "--text-muted": "#708499",
    });
    expect(element.dataset.theme).toBe("dark");
  });

  it("keeps the brand gradient, accents, errors and focus colour of the app", () => {
    const element = root();
    const themeParams = {
      ...FULL_THEME,
      button_color: "#2481cc",
      button_text_color: "#ffffff",
      link_color: "#2481cc",
      accent_text_color: "#2481cc",
      destructive_text_color: "#ff3b30",
      header_bg_color: "#ffffff",
    };
    applyTelegramTheme(fakeWebApp({ themeParams }).app, element);
    expect(Object.keys(themeVariables(element)).sort()).toEqual([...THEME_VARIABLES].sort());
  });

  it("ignores missing, malformed and non-string colours", () => {
    const element = root();
    const themeParams = {
      bg_color: "red",
      text_color: "#fff",
      hint_color: "#12345g",
      secondary_bg_color: "",
      section_bg_color: 123,
      subtitle_text_color: null,
    } as unknown as TelegramWebApp["themeParams"];
    expect(() => applyTelegramTheme(fakeWebApp({ themeParams }).app, element)).not.toThrow();
    expect(themeVariables(element)).toEqual({});
  });

  it("survives themeParams that is null or not an object", () => {
    for (const themeParams of [null, "theme", 42]) {
      const element = root();
      const app = fakeWebApp({
        themeParams: themeParams as unknown as TelegramWebApp["themeParams"],
      }).app;
      expect(() => applyTelegramTheme(app, element)).not.toThrow();
      expect(themeVariables(element)).toEqual({});
      expect(element.dataset.theme).toBe("light");
    }
  });

  it("removes a colour Telegram no longer sends, so the stylesheet value applies", () => {
    const element = root();
    applyTelegramTheme(fakeWebApp({ themeParams: FULL_THEME }).app, element);
    applyTelegramTheme(fakeWebApp({ themeParams: { text_color: "#111111" } }).app, element);
    expect(themeVariables(element)).toEqual({ "--text": "#111111" });
  });

  it("sets values through CSSOM, without adding <style> elements", () => {
    const element = root();
    const before = document.querySelectorAll("style").length;
    const setProperty = vi.spyOn(element.style, "setProperty");
    applyTelegramTheme(fakeWebApp({ themeParams: FULL_THEME }).app, element);
    expect(setProperty).toHaveBeenCalledTimes(THEME_VARIABLES.length);
    expect(document.querySelectorAll("style")).toHaveLength(before);
  });
});

describe("applyViewportHeight", () => {
  it("uses Telegram's stable viewport height in pixels", () => {
    const element = root();
    applyViewportHeight(fakeWebApp({ viewportStableHeight: 640.5 }).app, element);
    expect(element.style.getPropertyValue(APP_HEIGHT_VARIABLE)).toBe("640.5px");
  });

  it("leaves the 100vh fallback without Telegram or a usable height", () => {
    const values = [false, undefined, 0, -1, Number.NaN, Number.POSITIVE_INFINITY, "640"];
    for (const viewportStableHeight of values) {
      const element = root();
      element.style.setProperty(APP_HEIGHT_VARIABLE, "500px");
      const app = fakeWebApp({
        viewportStableHeight: viewportStableHeight as TelegramWebApp["viewportStableHeight"],
      }).app;
      applyViewportHeight(app, element);
      expect(element.style.getPropertyValue(APP_HEIGHT_VARIABLE)).toBe("");
    }
    const element = root();
    applyViewportHeight(null, element);
    expect(element.style.getPropertyValue(APP_HEIGHT_VARIABLE)).toBe("");
  });
});

describe("watchTelegramEnvironment", () => {
  it("applies the theme and height at once", () => {
    const element = root();
    const { app } = fakeWebApp({
      colorScheme: "dark",
      themeParams: FULL_THEME,
      viewportStableHeight: 700,
    });
    watchTelegramEnvironment(app, element);
    expect(element.dataset.theme).toBe("dark");
    expect(element.style.getPropertyValue("--bg")).toBe("#efeff3");
    expect(element.style.getPropertyValue(APP_HEIGHT_VARIABLE)).toBe("700px");
  });

  it("changes the theme on the fly on themeChanged", () => {
    const element = root();
    const { app, emit } = fakeWebApp({ themeParams: FULL_THEME });
    watchTelegramEnvironment(app, element);
    expect(app.onEvent).toHaveBeenCalledWith("themeChanged", expect.any(Function));

    app.colorScheme = "dark";
    app.themeParams = { bg_color: "#17212b", text_color: "#f5f5f5", hint_color: "#708499" };
    emit("themeChanged");

    expect(element.dataset.theme).toBe("dark");
    expect(themeVariables(element)).toEqual({
      "--bg": "#17212b",
      "--surface": "#17212b",
      "--text": "#f5f5f5",
      "--text-muted": "#708499",
    });
  });

  it("follows the stable height on viewportChanged", () => {
    const element = root();
    const { app, emit } = fakeWebApp({ viewportStableHeight: false });
    watchTelegramEnvironment(app, element);
    expect(element.style.getPropertyValue(APP_HEIGHT_VARIABLE)).toBe("");

    app.viewportStableHeight = 512;
    emit("viewportChanged");
    expect(element.style.getPropertyValue(APP_HEIGHT_VARIABLE)).toBe("512px");
  });

  it("removes exactly its own handlers with offEvent", () => {
    const element = root();
    const { app, handlers, emit } = fakeWebApp({ themeParams: FULL_THEME });
    const stop = watchTelegramEnvironment(app, element);
    const themeHandler = handlers.themeChanged[0];
    const viewportHandler = handlers.viewportChanged[0];

    stop();

    expect(app.offEvent).toHaveBeenCalledWith("themeChanged", themeHandler);
    expect(app.offEvent).toHaveBeenCalledWith("viewportChanged", viewportHandler);
    expect(handlers.themeChanged).toHaveLength(0);
    expect(handlers.viewportChanged).toHaveLength(0);

    app.colorScheme = "dark";
    app.viewportStableHeight = 300;
    emit("themeChanged");
    emit("viewportChanged");
    expect(element.dataset.theme).toBe("light");
    expect(element.style.getPropertyValue(APP_HEIGHT_VARIABLE)).toBe("");
  });

  it("works without Telegram and on the document root by default", () => {
    const stop = watchTelegramEnvironment(null);
    expect(document.documentElement.dataset.theme).toBe("light");
    expect(themeVariables(document.documentElement)).toEqual({});
    expect(() => stop()).not.toThrow();
  });

  it("works on clients without onEvent / offEvent", () => {
    const element = root();
    const { app } = fakeWebApp({
      colorScheme: "dark",
      onEvent: undefined,
      offEvent: undefined,
    });
    const stop = watchTelegramEnvironment(app, element);
    expect(element.dataset.theme).toBe("dark");
    expect(() => stop()).not.toThrow();

    const element2 = root();
    const withoutOff = fakeWebApp({ offEvent: undefined }).app;
    const stop2 = watchTelegramEnvironment(withoutOff, element2);
    expect(() => stop2()).not.toThrow();
  });

  it("works with the minimal Web App the existing App tests use", () => {
    const element = root();
    const minimal: TelegramWebApp = {
      initData: "init",
      initDataUnsafe: {},
      colorScheme: "light",
      ready: vi.fn(),
      expand: vi.fn(),
    };
    expect(() => watchTelegramEnvironment(minimal, element)()).not.toThrow();
    expect(element.dataset.theme).toBe("light");
  });
});

describe("openExternalLink", () => {
  const LINK = "https://app.example.test/out?u=https%3A%2F%2Fwww.sbb.ch%2Fde&exp=1&sig=x";

  it("hands exactly the given https link to Telegram's openLink", () => {
    const openLink = vi.fn();
    const { app } = fakeWebApp({ openLink });

    expect(openExternalLink(app, LINK)).toBe(true);
    expect(openLink).toHaveBeenCalledExactlyOnceWith(LINK);
  });

  it("does nothing outside Telegram or on a client without openLink", () => {
    expect(openExternalLink(null, LINK)).toBe(false);
    expect(openExternalLink(fakeWebApp().app, LINK)).toBe(false);
  });

  it.each([null, undefined, "", "http://app.example.test/out", "javascript:alert(1)", "/out?u=x", 42])(
    "never opens %s",
    (value) => {
      const openLink = vi.fn();
      const { app } = fakeWebApp({ openLink });

      expect(openExternalLink(app, value)).toBe(false);
      expect(openLink).not.toHaveBeenCalled();
    },
  );
});
