/**
 * The build-time variables the app reads from `import.meta.env` (Vite replaces them at
 * build time). Only these are declared on purpose: no other variable is used.
 */

interface ImportMetaEnv {
  /** "true" shows the train search; anything else, or unset, hides it. */
  readonly VITE_TRAINS_ENABLED?: string;
  /** Flight estimates switch: only "true" turns it on. */
  readonly VITE_FLIGHTS_ENABLED?: string;
  /** Aviasales partner link switch: only "true" turns it on. */
  readonly VITE_PARTNER_LINKS_ENABLED?: string;
  /** Flight observations from Travelpayouts GraphQL: only "true" turns it on. */
  readonly VITE_FLIGHT_OBSERVATIONS_ENABLED?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
