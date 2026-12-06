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
  | "validation" // 422: invalid parameters
  | "unavailable" // 503, or 502/504 from a failed or slow upstream source (timetable)
  | "network" // no response (offline, DNS, connection reset)
  | "server"; // 5xx, other statuses, or a response of an unexpected shape

export class ApiError extends Error {
  readonly kind: ApiErrorKind;
  readonly status: number | null;
  readonly code: string | null;
  readonly retryable: boolean;

  constructor(kind: ApiErrorKind, status: number | null, code: string | null, retryable: boolean) {
    super(`API error: ${kind}`);
    this.name = "ApiError";
    this.kind = kind;
    this.status = status;
    this.code = code;
    this.retryable = retryable;
  }
}

interface ErrorBody {
  error: { code: string; retryable?: boolean };
}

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
      return code === "user_not_registered" ? "not_registered" : "server";
    case 422:
      return "validation";
    case 502: // upstream_error (e.g. the timetable source failed)
    case 503:
    case 504: // upstream_timeout
      return "unavailable";
    default:
      return "server";
  }
}

/** An ApiError for a non-2xx response (reads the body, which may not be JSON). */
export async function errorFromResponse(response: Response): Promise<ApiError> {
  let code: string | null = null;
  let retryable = false;
  try {
    const body: unknown = await response.json();
    if (isErrorBody(body)) {
      code = body.error.code;
      retryable = body.error.retryable === true;
    }
  } catch {
    // Not JSON (e.g. a proxy error page): the status alone decides.
  }
  const kind = kindForStatus(response.status, code);
  return new ApiError(kind, response.status, code, retryable || kind === "unavailable");
}

export function networkError(): ApiError {
  return new ApiError("network", null, null, true);
}

export function isAbortError(error: unknown): boolean {
  return error instanceof DOMException && error.name === "AbortError";
}
