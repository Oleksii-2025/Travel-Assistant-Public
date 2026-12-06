/**
 * The server session token, kept in memory only: a private field of
 * one object, never written to localStorage, sessionStorage, cookies or the URL. It is
 * lost when the Mini App closes, which is intended: reopening exchanges fresh initData.
 */

/** Seconds before `expires_in` runs out at which the token counts as expired. */
export const EXPIRY_MARGIN_SECONDS = 30;

export class SessionStore {
  #token: string | null = null;
  #expiresAtMs = 0;

  set(token: string, expiresInSeconds: number, nowMs: number): void {
    this.#token = token;
    this.#expiresAtMs = nowMs + (expiresInSeconds - EXPIRY_MARGIN_SECONDS) * 1000;
  }

  /** The token while it is still valid, otherwise null. */
  get(nowMs: number): string | null {
    if (this.#token === null || nowMs >= this.#expiresAtMs) return null;
    return this.#token;
  }

  clear(): void {
    this.#token = null;
    this.#expiresAtMs = 0;
  }

  /** Never reveal the token when the object is printed or serialized. */
  toJSON(): string {
    return "SessionStore";
  }

  toString(): string {
    return "SessionStore";
  }
}
