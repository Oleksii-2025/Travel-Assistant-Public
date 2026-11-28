from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping

MASK = "***"
_HANDLER_NAME = "travel_assistant"

# Loggers that create records themselves and do not go through our root handler.
_SERVER_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")
# HTTP client libraries log full request URLs at INFO; keep them quiet by default.
_QUIET_LOGGERS = ("httpx", "httpcore")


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
        for old in [f for f in server_logger.filters if isinstance(f, SecretMaskingFilter)]:
            server_logger.removeFilter(old)
        server_logger.addFilter(masking)

    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
