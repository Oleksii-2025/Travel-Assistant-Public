/** Shapes of the backend API used by the Mini App (7.5 and 8 contracts). */

import type { Language } from "../i18n/messages";

export type PlaceKind = "city" | "airport";

/** One item of GET /api/v1/places: LocalizedPlace field for field. */
export interface Place {
  code: string;
  kind: PlaceKind;
  name: string;
  display_name: string;
  display_lang: string;
  country: string;
  city_code: string | null;
  airports: string[];
}

export interface SessionResponse {
  access_token: string;
  token_type: "bearer";
  expires_in: number;
}

export interface PlacesQuery {
  q: string;
  kind?: PlaceKind;
  /** 1–20; the backend default is 10. */
  limit?: number;
  signal?: AbortSignal;
}

/** GET/PATCH /api/v1/me: only the language and the home airport. */
export interface Me {
  language: Language;
  home_airport: string | null;
  /** The home airport localized in `language`; null when unset or unavailable. */
  home_airport_place: Place | null;
}

/** Fields to change; `home_airport: null` clears it. */
export interface MeUpdate {
  language?: Language;
  home_airport?: string | null;
}

/** Backend limits of GET /api/v1/places. */
export const MAX_QUERY_LENGTH = 64;
export const MAX_LIMIT = 20;
