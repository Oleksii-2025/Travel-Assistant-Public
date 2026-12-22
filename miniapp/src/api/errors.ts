/**
 * Errors of the backend API, in the backend's uniform format
 * {"error": {"code", "message_key", "retryable"}}.
 *
 * The message of an ApiError names only its kind: never the URL, the token, initData
 * or anything the server returned.
 */

export type ApiErrorKind =
  | "bad_request" // 400: the app sent a malformed request
  | "unauthorized" // 401: initData invalid or expired, or no valid session after a retry
  | "not_registered" // 403 user_not_registered: start the bot with /start first
  | "guest_disabled" // 403 guest_access_disabled: the site is not open without Telegram
  | "validation" // 422: invalid parameters
  | "rate_limited" // 429 rate_limited: too many requests, wait `retryAfter` seconds
  | "unavailable" // 503, or 502/504 from a failed or slow upstream source (timetable)
  | "network" // no response (offline, DNS, connection reset)
  | "server"; // 5xx, other statuses, or a response of an unexpected shape

/** Errors that end the session: the app shows them full screen, whatever was open. */
export const SESSION_ERRORS: ReadonlySet<ApiErrorKind> = new Set([
  "unauthorized",
  "not_registered",
  "guest_disabled",
]);

export class ApiError extends Error {
  readonly kind: ApiErrorKind;
  readonly status: number | null;
  readonly code: string | null;
  /** Whether asking again can help. The backend's `retryable` decides when the body has
   * it; otherwise (no body, a proxy page) an outage, a slow source and a
   * 429 count as retryable, anything else does not. */
  readonly retryable: boolean;
  /** Seconds to wait before trying again (the `Retry-After` header), or null if the
   * response gave none or an unreadable one. */
  readonly retryAfter: number | null;
  /** "HH:MM" the train search suggests for a local time that does not exist in Zurich
   * (422 `nonexistent_local_time`, spring clock change); null otherwise. */
  readonly suggestedLocalTime: string | null;

  constructor(
    kind: ApiErrorKind,
    status: number | null,
    code: string | null,
    retryable: boolean,
    retryAfter: number | null = null,
    suggestedLocalTime: string | null = null,
  ) {
    super(`API error: ${kind}`);
    this.name = "ApiError";
    this.kind = kind;
    this.status = status;
    this.code = code;
    this.retryable = retryable;
    this.retryAfter = retryAfter;
    this.suggestedLocalTime = suggestedLocalTime;
  }
}

interface ErrorBody {
  error: { code: string; retryable?: boolean; suggested_local_time?: unknown };
}

const LOCAL_TIME = /^([01]\d|2[0-3]):[0-5]\d$/;

function isErrorBody(value: unknown): value is ErrorBody {
  if (typeof value !== "object" || value === null || !("error" in value)) return false;
  const error = (value as { error: unknown }).error;
  return (
    typeof error === "object" &&
    error !== null &&
    typeof (error as { code?: unknown }).code === "string"
  );
}

export function kindForStatus(status: number, code: string | null): ApiErrorKind {
  switch (status) {
    case 400:
      return "bad_request";
    case 401:
      return "unauthorized";
    case 403:
      if (code === "user_not_registered") return "not_registered";
      return code === "guest_access_disabled" ? "guest_disabled" : "server";
    case 422:
      return "validation";
    case 429: // rate_limited, with Retry-After
      return "rate_limited";
    case 502: // upstream_error (e.g. the timetable source failed)
    case 503:
    case 504: // upstream_timeout
      return "unavailable";
    default:
      return "server";
  }
}

/** The longest wait the app accepts from `Retry-After` (one hour): a larger or absurd
 * value (a misconfigured proxy, a date years ahead) is cut to this, never trusted as is. */
export const MAX_RETRY_AFTER_SECONDS = 3600;

const DELAY_SECONDS = /^\d{1,10}$/;
// IMF-fixdate, the only HTTP-date form senders may use (RFC 9110 §5.6.7).
const HTTP_DATE = /^(Mon|Tue|Wed|Thu|Fri|Sat|Sun), \d{2} [A-Z][a-z]{2} \d{4} \d{2}:\d{2}:\d{2} GMT$/;

/**
 * Seconds to wait from a `Retry-After` value (RFC 9110 §10.2.3): delay-seconds (what
 * the backend sends, at least 1) or an HTTP-date, counted from `nowMs`; at most
 * `MAX_RETRY_AFTER_SECONDS`. Null when the header is missing or not one of these forms
 * (including an impossible date such as 31 February, which `Date.parse` would roll
 * over); a date in the past gives 0.
 */
export function parseRetryAfter(value: string | null, nowMs: number): number | null {
  if (value === null) return null;
  const text = value.trim();
  if (DELAY_SECONDS.test(text)) return Math.min(Number(text), MAX_RETRY_AFTER_SECONDS);
  if (!HTTP_DATE.test(text)) return null;
  const at = Date.parse(text);
  // Writing the parsed instant back must give the same text: rejects rolled-over dates,
  // out-of-range times and a weekday that does not match the date.
  if (Number.isNaN(at) || new Date(at).toUTCString() !== text) return null;
  return Math.min(Math.max(0, Math.ceil((at - nowMs) / 1000)), MAX_RETRY_AFTER_SECONDS);
}

/** An ApiError for a non-2xx response (reads the body, which may not be JSON). */
export async function errorFromResponse(
  response: Response,
  nowMs: number = Date.now(),
): Promise<ApiError> {
  let code: string | null = null;
  let backendRetryable: boolean | null = null;
  let suggested: string | null = null;
  try {
    const body: unknown = await response.json();
    if (isErrorBody(body)) {
      code = body.error.code;
      if (typeof body.error.retryable === "boolean") backendRetryable = body.error.retryable;
      const value = body.error.suggested_local_time;
      // Only a well-formed "HH:MM" is kept: nothing else of the body reaches the screen.
      if (typeof value === "string" && LOCAL_TIME.test(value)) suggested = value;
    }
  } catch {
    // Not JSON (e.g. a proxy error page): the status alone decides.
  }
  const kind = kindForStatus(response.status, code);
  // The backend says whether asking again can help (`retryable`): e.g. false
  // for a 503 of a feature switched off (TRAINS_ENABLED) and for a 502 `provider_error`
  // (an answer of the source that cannot be used). Without it — no body or a proxy
  // page — an outage, a slow source and a 429 may be asked again.
  const retryable = backendRetryable ?? (kind === "unavailable" || kind === "rate_limited");
  return new ApiError(
    kind,
    response.status,
    code,
    retryable,
    parseRetryAfter(response.headers.get("Retry-After"), nowMs),
    suggested,
  );
}

export function networkError(): ApiError {
  return new ApiError("network", null, null, true);
}

export function isAbortError(error: unknown): boolean {
  return error instanceof DOMException && error.name === "AbortError";
}
