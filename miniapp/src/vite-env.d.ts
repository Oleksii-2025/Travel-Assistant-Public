/**
 * The build-time variables the app reads from `import.meta.env` (Vite replaces them at
 * build time). Only these are declared on purpose: no other variable is used.
 */

interface ImportMetaEnv {
  /** "true" shows the train search; anything else, or unset, hides it. */
  readonly VITE_TRAINS_ENABLED?: string;
  /** Flight estimates switch: only "true" turns it on. */
  readonly VITE_FLIGHTS_ENABLED?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
