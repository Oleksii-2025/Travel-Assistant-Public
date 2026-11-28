from __future__ import annotations

import logging
import sys

from app.core.logging import MASK, SecretMaskingFilter

SECRET = "fake-secret-value-for-logging-test"


def _record(msg: str, *args: object, exc_info: object = None) -> logging.LogRecord:
    return logging.LogRecord(
        name="test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg=msg,
        args=args,
        exc_info=exc_info,  # type: ignore[arg-type]
    )


def test_masks_secret_in_formatted_message() -> None:
    record = _record("calling api with token=%s", SECRET)

    assert SecretMaskingFilter([SECRET]).filter(record) is True
    assert record.getMessage() == f"calling api with token={MASK}"


def test_masks_secret_in_exception_text() -> None:
    try:
        raise RuntimeError(f"failure {SECRET}")
    except RuntimeError:
        record = _record("request failed", exc_info=sys.exc_info())

    SecretMaskingFilter([SECRET]).filter(record)

    assert record.exc_text is not None
    assert SECRET not in record.exc_text
    assert MASK in record.exc_text


def test_broken_log_call_does_not_raise() -> None:
    record = _record("expects two args %s %s", SECRET)

    assert SecretMaskingFilter([SECRET]).filter(record) is True
    assert SECRET not in record.getMessage()


def test_leaves_unrelated_messages_untouched() -> None:
    record = _record("health check %s", "ok")

    SecretMaskingFilter([SECRET, ""]).filter(record)

    assert record.getMessage() == "health check ok"
    assert record.args == ("ok",)


def _access_record(path: str) -> logging.LogRecord:
    # Same shape as uvicorn.protocols.http: msg + a 5-tuple that AccessFormatter unpacks.
    return logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("127.0.0.1:5000", "GET", path, "1.1", 200),
        exc_info=None,
    )


def test_uvicorn_access_log_still_formats_when_secrets_are_configured() -> None:
    from uvicorn.logging import AccessFormatter

    formatter = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s')
    record = _access_record("/health")

    SecretMaskingFilter([SECRET]).filter(record)

    assert formatter.format(record).startswith('127.0.0.1:5000 - "GET /health HTTP/1.1" 200')


def test_uvicorn_access_log_masks_secret_in_path_and_keeps_shape() -> None:
    from uvicorn.logging import AccessFormatter

    formatter = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s')
    record = _access_record(f"/out?token={SECRET}")

    SecretMaskingFilter([SECRET]).filter(record)
    line = formatter.format(record)

    assert SECRET not in line
    assert f"/out?token={MASK}" in line
    assert isinstance(record.args, tuple) and len(record.args) == 5


def test_secret_split_across_arguments_is_masked() -> None:
    half = len(SECRET) // 2
    record = _record("%s%s", SECRET[:half], SECRET[half:])

    SecretMaskingFilter([SECRET]).filter(record)

    assert record.getMessage() == MASK


def test_masks_secret_in_non_string_argument() -> None:
    class Holder:
        def __str__(self) -> str:
            return f"holder({SECRET})"

    record = _record("value %s", Holder())

    SecretMaskingFilter([SECRET]).filter(record)

    assert record.getMessage() == f"value holder({MASK})"
