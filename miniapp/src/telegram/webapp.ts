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

export interface TelegramWebApp {
  initData: string;
  initDataUnsafe: { user?: TelegramWebAppUser };
  colorScheme?: "light" | "dark";
  ready(): void;
  expand(): void;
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

/** Tell Telegram the app is ready and use the full height. Safe outside Telegram. */
export function announceReady(app: TelegramWebApp | null): void {
  if (!app) return;
  app.ready();
  app.expand();
}
