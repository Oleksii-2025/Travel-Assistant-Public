/**
 * Thin wrapper over the official Telegram Web Apps script (window.Telegram.WebApp).
 *
 * `initData` is the raw, signed launch string: it is only ever sent to
 * POST /api/v1/auth/telegram and never logged or stored. `initDataUnsafe` is used for
 * display hints only (the interface language), never for authorization.
 */

export interface TelegramWebAppUser {
  id: number;
  language_code?: string;
}

export interface TelegramBackButton {
  show(): void;
  hide(): void;
  onClick(callback: () => void): void;
  offClick(callback: () => void): void;
}

/**
 * The ThemeParams fields the app reads (core.telegram.org/bots/webapps#themeparams).
 * Every field is optional and, when present, a "#RRGGBB" colour; older clients send fewer
 * fields (secondary_bg_color — Bot API 6.1, section_bg_color and subtitle_text_color — 7.0).
 */
export interface TelegramThemeParams {
  bg_color?: string;
  text_color?: string;
  hint_color?: string;
  secondary_bg_color?: string;
  section_bg_color?: string;
  subtitle_text_color?: string;
}

/** The Web App events the app listens to. */
export type TelegramEventType = "themeChanged" | "viewportChanged";

export interface TelegramWebApp {
  initData: string;
  initDataUnsafe: { user?: TelegramWebAppUser };
  colorScheme?: "light" | "dark";
  /** Optional: absent in test doubles and treated as "no Telegram colours". */
  themeParams?: TelegramThemeParams;
  /**
   * Height of the visible area in its last stable state, in CSS pixels. The official script
   * keeps it `false` until the client reports a size, so anything but a positive number is
   * ignored.
   */
  viewportStableHeight?: number | false;
  ready(): void;
  expand(): void;
  /** Opens a link outside the Mini App (in the browser). Optional in test doubles. */
  openLink?(url: string): void;
  onEvent?(eventType: TelegramEventType, handler: () => void): void;
  offEvent?(eventType: TelegramEventType, handler: () => void): void;
  BackButton?: TelegramBackButton;
}

declare global {
  interface Window {
    Telegram?: { WebApp?: TelegramWebApp };
  }
}

/** The Web App object, or null when the official script is missing. */
export function getWebApp(): TelegramWebApp | null {
  return window.Telegram?.WebApp ?? null;
}

/**
 * The signed initData, or null outside Telegram. The script also loads in a normal
 * browser, where initData is an empty string.
 */
export function readInitData(app: TelegramWebApp | null): string | null {
  const value = app?.initData;
  return typeof value === "string" && value.length > 0 ? value : null;
}

/** The Telegram client's language code (display hint only), e.g. "de" or "pt-br". */
export function readLanguageHint(app: TelegramWebApp | null): string | null {
  const code = app?.initDataUnsafe?.user?.language_code;
  return typeof code === "string" && code.length > 0 ? code : null;
}

export function readColorScheme(app: TelegramWebApp | null): "light" | "dark" {
  return app?.colorScheme === "dark" ? "dark" : "light";
}

/**
 * Open a link the backend gave (a signed `/out` link) outside the Mini App with Telegram's
 * `openLink`. Nothing happens outside Telegram, on a client without `openLink` or for a
 * value that is not an https link: the app never builds or opens links of its own.
 * Returns whether Telegram was asked to open it.
 */
export function openExternalLink(app: TelegramWebApp | null, url: unknown): boolean {
  if (!app || typeof app.openLink !== "function") return false;
  if (typeof url !== "string" || !url.startsWith("https://")) return false;
  app.openLink(url);
  return true;
}

/**
 * The same for the website: a new browser tab that cannot reach back to this
 * page. Only an https link of the backend; the app never builds one itself.
 */
export function openInBrowser(url: unknown): boolean {
  if (typeof url !== "string" || !url.startsWith("https://")) return false;
  window.open(url, "_blank", "noopener,noreferrer");
  return true;
}

/** Tell Telegram the app is ready and use the full height. Safe outside Telegram. */
export function announceReady(app: TelegramWebApp | null): void {
  if (!app) return;
  app.ready();
  app.expand();
}

/**
 * Which app colours come from Telegram (project decision: backgrounds, surfaces, main and
 * secondary text). The first valid field wins; with none, the stylesheet palette for the
 * current `data-theme` applies. The brand gradient, accents, errors and the focus colour
 * always stay the app's own.
 */
const THEME_VARIABLES: ReadonlyArray<readonly [string, ReadonlyArray<keyof TelegramThemeParams>]> =
  [
    ["--bg", ["secondary_bg_color", "bg_color"]],
    ["--surface", ["section_bg_color", "bg_color"]],
    ["--surface-muted", ["secondary_bg_color"]],
    ["--text", ["text_color"]],
    ["--text-muted", ["subtitle_text_color", "hint_color"]],
  ];

/** The CSS variable with Telegram's stable viewport height ("123px"); CSS falls back to 100vh. */
export const APP_HEIGHT_VARIABLE = "--app-height";

const HEX_COLOR = /^#[0-9a-f]{6}$/i;

function themeColor(
  params: TelegramThemeParams | undefined,
  keys: ReadonlyArray<keyof TelegramThemeParams>,
): string | null {
  if (typeof params !== "object" || params === null) return null;
  for (const key of keys) {
    const value: unknown = params[key];
    if (typeof value === "string" && HEX_COLOR.test(value)) return value;
  }
  return null;
}

/**
 * Apply the colour scheme and Telegram's colours to `root`. Values go through CSSOM
 * (`style.setProperty`), which the CSP `style-src 'self'` allows; a colour that is missing
 * or invalid is removed so the stylesheet value applies again. Outside Telegram: light.
 */
export function applyTelegramTheme(app: TelegramWebApp | null, root: HTMLElement): void {
  root.dataset.theme = readColorScheme(app);
  for (const [variable, keys] of THEME_VARIABLES) {
    const color = themeColor(app?.themeParams, keys);
    if (color === null) root.style.removeProperty(variable);
    else root.style.setProperty(variable, color);
  }
}

/** Apply Telegram's stable viewport height to `root`, or fall back to the CSS default. */
export function applyViewportHeight(app: TelegramWebApp | null, root: HTMLElement): void {
  const height = app?.viewportStableHeight;
  if (typeof height === "number" && Number.isFinite(height) && height > 0) {
    root.style.setProperty(APP_HEIGHT_VARIABLE, `${height}px`);
  } else {
    root.style.removeProperty(APP_HEIGHT_VARIABLE);
  }
}

/**
 * Apply the theme and height now and follow `themeChanged` / `viewportChanged`. Returns the
 * function that removes both handlers (`offEvent`). Safe without Telegram and on clients
 * without `onEvent` / `offEvent`.
 */
export function watchTelegramEnvironment(
  app: TelegramWebApp | null,
  root: HTMLElement = document.documentElement,
): () => void {
  applyTelegramTheme(app, root);
  applyViewportHeight(app, root);
  if (!app || typeof app.onEvent !== "function") return () => {};

  const onTheme = () => applyTelegramTheme(app, root);
  const onViewport = () => applyViewportHeight(app, root);
  app.onEvent("themeChanged", onTheme);
  app.onEvent("viewportChanged", onViewport);
  return () => {
    if (typeof app.offEvent !== "function") return;
    app.offEvent("themeChanged", onTheme);
    app.offEvent("viewportChanged", onViewport);
  };
}
