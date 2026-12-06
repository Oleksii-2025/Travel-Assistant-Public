"""Uniform error responses that never leak internal details.

Format:
    {"error": {"code": "...", "message_key": "...", "retryable": false}}

The client translates ``message_key``; no exception text, stack trace, path or
request input is ever returned.
"""

from __future__ import annotations

import logging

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


def error_body(code: str, *, retryable: bool = False) -> dict[str, dict[str, object]]:
    return {"error": {"code": code, "message_key": f"errors.{code}", "retryable": retryable}}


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
