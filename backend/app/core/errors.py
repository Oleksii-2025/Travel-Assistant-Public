"""Uniform error responses that never leak internal details.

Format:
    {"error": {"code": "...", "message_key": "...", "retryable": false}}

The client translates ``message_key``; no exception text, stack trace, path or
request input is ever returned.
"""

from __future__ import annotations

import logging
from typing import Final

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)

_HTTP_CODES: dict[int, str] = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    429: "rate_limited",
    503: "service_unavailable",
}


class ApiError(Exception):
    """An expected error with its own code, in the uniform format (e.g. 403
    ``user_not_registered``). ``code`` is a fixed identifier, never request data."""

    def __init__(
        self,
        status_code: int,
        code: str,
        *,
        retryable: bool = False,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.retryable = retryable
        self.headers = headers


class ProviderError(Exception):
    """An external provider call failed. ``reason`` is a fixed code,
    never response text, request data or a secret; API layers map these to responses."""

    retryable: bool = False

    def __init__(self, provider: str, reason: str) -> None:
        self.provider = provider
        self.reason = reason
        super().__init__(f"{provider}: {type(self).__name__} ({reason})")


class ProviderTimeout(ProviderError):
    retryable = True


class ProviderUnavailable(ProviderError):
    """5xx answers and network errors."""

    retryable = True


class ProviderRateLimited(ProviderError):
    """429: not retried at once; ``retry_after`` in seconds when the provider sent one."""

    def __init__(self, provider: str, reason: str, retry_after: int | None = None) -> None:
        super().__init__(provider, reason)
        self.retry_after = retry_after


class ProviderAuthError(ProviderError):
    """401/403: missing, wrong or blocked key — never retried."""


class ProviderBadResponse(ProviderError):
    """Unusable answer: unexpected status, invalid or unexpected XML/JSON, or an error the
    provider reported in its answer (``problem_codes``: fixed codes only)."""

    def __init__(self, provider: str, reason: str, problem_codes: tuple[str, ...] = ()) -> None:
        super().__init__(provider, reason)
        self.problem_codes = problem_codes


def error_body(code: str, *, retryable: bool = False) -> dict[str, dict[str, object]]:
    return {"error": {"code": code, "message_key": f"errors.{code}", "retryable": retryable}}


# Provider failures → (HTTP status, code, retryable): the convention of /api/v1/trains/*,
# shared here so other provider-backed routers (flights) use it
# without depending on the trains module. ``retryable`` tells the client whether asking
# again later can help; a provider 429 carries ``Retry-After`` when a wait is known.
PROVIDER_ERROR_RESPONSES: Final[tuple[tuple[type[ProviderError], int, str, bool], ...]] = (
    (ProviderTimeout, 504, "provider_timeout", True),
    (ProviderRateLimited, 503, "provider_busy", True),
    (ProviderUnavailable, 503, "provider_unavailable", True),
    (ProviderAuthError, 502, "provider_error", False),
    (ProviderBadResponse, 502, "provider_error", False),
)
# A ProviderError of a kind not listed (a new subclass, or the base class): the uniform 502.
UNLISTED_PROVIDER_ERROR_RESPONSE: Final = (502, "provider_error", False)


def provider_error_response(
    exc: ProviderError, headers: dict[str, str] | None = None
) -> JSONResponse:
    """The uniform answer for a provider failure; nothing of the exception is returned."""
    status, code, retryable = next(
        (
            (status, code, retryable)
            for kind, status, code, retryable in PROVIDER_ERROR_RESPONSES
            if isinstance(exc, kind)
        ),
        UNLISTED_PROVIDER_ERROR_RESPONSE,
    )
    answer_headers = dict(headers or {})
    if isinstance(exc, ProviderRateLimited) and exc.retry_after is not None:
        answer_headers["Retry-After"] = str(max(1, exc.retry_after))
    return JSONResponse(
        status_code=status, content=error_body(code, retryable=retryable), headers=answer_headers
    )


async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    # Full details go to the server log only (secrets are masked by the log filter).
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content=error_body("internal_error", retryable=True))


async def _http_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, StarletteHTTPException):
        return await _unhandled_exception_handler(request, exc)
    code = _HTTP_CODES.get(exc.status_code, "http_error")
    return JSONResponse(
        status_code=exc.status_code,
        content=error_body(code, retryable=exc.status_code == 429),
        headers=exc.headers,  # e.g. "Allow" for 405, "Retry-After" for 429
    )


async def _api_error_handler(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, ApiError):
        return await _unhandled_exception_handler(request, exc)
    return JSONResponse(
        status_code=exc.status_code,
        content=error_body(exc.code, retryable=exc.retryable),
        headers=exc.headers,
    )


async def _validation_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RequestValidationError):
        return await _unhandled_exception_handler(request, exc)
    # Only field locations are returned; the default FastAPI response would echo user input.
    fields = sorted({".".join(str(p) for p in err.get("loc", ())) for err in exc.errors()})
    body = error_body("validation_error")
    body["error"]["fields"] = fields
    return JSONResponse(status_code=422, content=body)


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(ApiError, _api_error_handler)
    app.add_exception_handler(StarletteHTTPException, _http_exception_handler)
    app.add_exception_handler(RequestValidationError, _validation_exception_handler)
    app.add_exception_handler(Exception, _unhandled_exception_handler)
