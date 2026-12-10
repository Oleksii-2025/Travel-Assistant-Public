/**
 * The switch of the train search in the Mini App: `VITE_TRAINS_ENABLED`,
 * read once at build time. Off by default: only the exact text "true" turns it on; an
 * unset, empty or any other value ("TRUE", "1", "yes") keeps the train search hidden, so
 * the app looks exactly as before (no mode switch). The backend has its own switch
 * (`TRAINS_ENABLED`): while that one is off, its train endpoints answer 503.
 */

export function trainsEnabledFrom(value: unknown): boolean {
  return value === "true";
}

export const TRAINS_ENABLED: boolean = trainsEnabledFrom(import.meta.env.VITE_TRAINS_ENABLED);
