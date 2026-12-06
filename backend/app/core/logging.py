"""Logging setup: masking of configured secret values, and no query strings in the
uvicorn access log (search text such as ``/api/v1/places?q=…`` must not be logged)."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping

MASK = "***"
_HANDLER_NAME = "travel_assistant"

# Loggers that create records themselves and do not go through our root handler.
_SERVER_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")
# HTTP client libraries log full request URLs at INFO; keep them quiet by default.
_QUIET_LOGGERS = ("httpx", "httpcore")
_ACCESS_LOGGER = "uvicorn.access"
QUERY_MARK = "?…"  # replaces the query string, so a request with a query stays visible


class AccessLogQueryFilter(logging.Filter):
    """Drops the query string from uvicorn access log records.

    uvicorn (h11 and httptools protocols) logs
    ``'%s - "%s %s HTTP/%s" %d'`` with ``(client_addr, method, path_with_query,
    http_version, status)``; its AccessFormatter unpacks the same tuple. Only the third
    element changes: ``/api/v1/places?q=Genf`` becomes ``/api/v1/places?…``. Installed on
    the ``uvicorn.access`` logger itself, so it runs before any handler, whatever logging
    configuration uvicorn was started with (local run or the Docker image).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            path, separator, _query = args[2].partition("?")
            if separator:
                record.args = (*args[:2], path + QUERY_MARK, *args[3:])
        elif isinstance(record.msg, str) and "?" in record.msg and record.args is None:
            # An already formatted message (e.g. after masking): cut it the same way.
            record.msg = _strip_query_in_text(record.msg)
        return True


def _strip_query_in_text(text: str) -> str:
    """``… "GET /p?q=x HTTP/1.1" 200`` → ``… "GET /p?… HTTP/1.1" 200``."""
    head, quote, rest = text.partition('"')
    if not quote:
        return text
    request_line, closing, tail = rest.partition('"')
    parts = request_line.split(" ")
    if len(parts) == 3 and "?" in parts[1]:
        parts[1] = parts[1].split("?", 1)[0] + QUERY_MARK
    return f"{head}{quote}{' '.join(parts)}{closing}{tail}"


class SecretMaskingFilter(logging.Filter):
    """Replaces any configured secret value in a log record with ``***``."""

    def __init__(self, secrets: Iterable[str]) -> None:
        super().__init__()
        # Longest first, so a secret that contains another one is masked whole.
        self._secrets = sorted({s for s in secrets if s}, key=len, reverse=True)

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a broken log call must not break the request
            record.msg = self._mask(str(record.msg))
            record.args = None
        else:
            if self._contains_secret(message):
                self._mask_message(record, message)
            # Records without secrets keep msg/args untouched: formatters such as
            # uvicorn's AccessFormatter unpack record.args and break without them.
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = self._mask(record.exc_text)
        return True

    def _mask_message(self, record: logging.LogRecord, message: str) -> None:
        # Prefer masking msg and each argument, so the args keep their shape.
        if isinstance(record.msg, str):
            record.msg = self._mask(record.msg)
        if isinstance(record.args, Mapping):
            record.args = {key: self._mask_arg(value) for key, value in record.args.items()}
        elif isinstance(record.args, tuple):
            record.args = tuple(self._mask_arg(value) for value in record.args)
        try:
            still_leaks = self._contains_secret(record.getMessage())
        except Exception:  # noqa: BLE001 - masking changed an argument's type
            still_leaks = True
        if still_leaks:
            # E.g. a secret split across arguments: fall back to the masked full text.
            record.msg = self._mask(message)
            record.args = None

    def _mask_arg(self, value: object) -> object:
        if isinstance(value, str):
            return self._mask(value)
        if value is None or isinstance(value, int | float):
            return value
        text = str(value)
        return self._mask(text) if self._contains_secret(text) else value

    def _contains_secret(self, text: str) -> bool:
        return any(secret in text for secret in self._secrets)

    def _mask(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, MASK)
        return text


def configure_logging(level: str, secrets: Iterable[str]) -> None:
    """Configure logging once; safe to call repeatedly (e.g. in tests)."""
    masking = SecretMaskingFilter(secrets)

    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):
        if handler.get_name() == _HANDLER_NAME:
            root.removeHandler(handler)

    handler = logging.StreamHandler()
    handler.set_name(_HANDLER_NAME)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(masking)
    root.addHandler(handler)

    for name in _SERVER_LOGGERS:
        server_logger = logging.getLogger(name)
        for old in [
            f
            for f in server_logger.filters
            if isinstance(f, SecretMaskingFilter | AccessLogQueryFilter)
        ]:
            server_logger.removeFilter(old)
        if name == _ACCESS_LOGGER:
            server_logger.addFilter(AccessLogQueryFilter())  # before masking: runs first
        server_logger.addFilter(masking)

    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
