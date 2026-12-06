"""Security preflight: no query strings (search text) in the uvicorn access log.

Unit tests of the filter, plus one end-to-end check with a real uvicorn server in this
process: a request to ``/api/v1/places?q=…`` is logged with the client address and the
path, never with the query.
"""

from __future__ import annotations

import io
import logging
import threading
import time
from collections.abc import Iterator

import httpx
import pytest
import uvicorn
from uvicorn.logging import AccessFormatter

from app.core.config import load_settings
from app.core.logging import QUERY_MARK, AccessLogQueryFilter, configure_logging
from app.main import create_app

SEARCH = "SecretSearchText-0020"


def access_record(path: str, args: object = None) -> logging.LogRecord:
    """A record exactly as uvicorn's h11/httptools protocols create it."""
    return logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=args if args is not None else ("127.0.0.1:5000", "GET", path, "1.1", 200),
        exc_info=None,
    )


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (f"/api/v1/places?q={SEARCH}&kind=city&limit=5", f"/api/v1/places{QUERY_MARK}"),
        (f"/search?q={SEARCH}", f"/search{QUERY_MARK}"),
        ("/api/v1/places?", f"/api/v1/places{QUERY_MARK}"),
        ("/health", "/health"),
        ("/assets/index-abc.js", "/assets/index-abc.js"),
    ],
)
def test_filter_drops_the_query_and_keeps_address_and_path(path: str, expected: str) -> None:
    record = access_record(path)

    assert AccessLogQueryFilter().filter(record) is True
    message = record.getMessage()

    assert message == f'127.0.0.1:5000 - "GET {expected} HTTP/1.1" 200'
    assert SEARCH not in message
    assert "kind=" not in message and "limit=" not in message


def test_filter_output_works_with_uvicorns_access_formatter() -> None:
    record = access_record(f"/api/v1/places?q={SEARCH}")
    AccessLogQueryFilter().filter(record)

    line = AccessFormatter(fmt='%(client_addr)s - "%(request_line)s" %(status_code)s').format(
        record
    )

    # uvicorn's formatter adds the reason phrase to the status code.
    assert line == f'127.0.0.1:5000 - "GET /api/v1/places{QUERY_MARK} HTTP/1.1" 200 OK'


def test_filter_leaves_other_records_alone() -> None:
    other = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, "plain ?x=1", None, None)
    odd = access_record("", args=("only", "two"))

    AccessLogQueryFilter().filter(other)
    AccessLogQueryFilter().filter(odd)

    assert other.getMessage() == "plain ?x=1"
    assert odd.args == ("only", "two")


def test_configure_logging_installs_the_filter_once_and_before_masking() -> None:
    configure_logging("INFO", ["fake-secret-0021"])
    configure_logging("INFO", ["fake-secret-0021"])

    filters = logging.getLogger("uvicorn.access").filters
    query_filters = [f for f in filters if isinstance(f, AccessLogQueryFilter)]
    assert len(query_filters) == 1
    assert filters.index(query_filters[0]) == 0
    assert not [
        f for f in logging.getLogger("uvicorn.error").filters if isinstance(f, AccessLogQueryFilter)
    ]


def test_already_formatted_message_is_cut_too() -> None:
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        f'127.0.0.1:1 - "GET /api/v1/places?q={SEARCH} HTTP/1.1" 401',
        None,
        None,
    )

    AccessLogQueryFilter().filter(record)

    assert record.getMessage() == f'127.0.0.1:1 - "GET /api/v1/places{QUERY_MARK} HTTP/1.1" 401'


# --- a real uvicorn server -------------------------------------------------------------------


@pytest.fixture
def access_lines() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(
        AccessFormatter(fmt='%(client_addr)s - "%(request_line)s" %(status_code)s')
    )
    logger = logging.getLogger("uvicorn.access")
    saved = (logger.level, logger.propagate)
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        yield stream
    finally:
        logger.removeHandler(handler)
        logger.setLevel(saved[0])
        logger.propagate = saved[1]


def test_real_uvicorn_access_log_has_no_query(access_lines: io.StringIO) -> None:
    app = create_app(load_settings(_env_file=None, app_env="test"))  # installs the filter
    # log_config=None: uvicorn leaves the logging configuration alone (no dictConfig).
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None, access_log=True)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not (server.started and server.servers):
            assert time.monotonic() < deadline, "uvicorn did not start"
            time.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        responses = [
            httpx.get(f"{base}/api/v1/places", params={"q": SEARCH, "kind": "city"}),
            httpx.get(f"{base}/health", params={"q": SEARCH}),
            httpx.get(f"{base}/health"),
        ]
    finally:
        server.should_exit = True
        thread.join(timeout=10)

    assert [r.status_code for r in responses] == [401, 200, 200]
    log = access_lines.getvalue()
    assert f'"GET /api/v1/places{QUERY_MARK} HTTP/1.1" 401' in log
    assert f'"GET /health{QUERY_MARK} HTTP/1.1" 200' in log
    assert '"GET /health HTTP/1.1" 200' in log
    assert "127.0.0.1:" in log  # the client address is kept
    assert SEARCH not in log
    assert "kind=" not in log
