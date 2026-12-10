"""OJP 2.0 HTTP client on ``httpx.MockTransport``: request form, error classes,
size limits, and that the API key never leaks. No network."""

from __future__ import annotations

import asyncio
import gzip
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app import __version__
from app.core.config import ConfigurationError, load_settings
from app.core.errors import (
    ProviderAuthError,
    ProviderBadResponse,
    ProviderError,
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
)
from app.modules.trains.providers.ojp import (
    MAX_RETRY_AFTER,
    OJP_ENDPOINT,
    USER_AGENT,
    OjpClient,
)
from app.modules.trains.providers.ojp_parser import MAX_RESPONSE_BYTES
from app.modules.trains.providers.ojp_requests import OjpRequestError
from tests.fakes import FAKE_OJP_REQUESTOR_REF, FAKE_SECRETS, FakeBudget

FIXTURES = Path(__file__).parent / "fixtures" / "ojp"
LIR_XML = (FIXTURES / "lir-response-be.xml").read_bytes()
TR_XML = (FIXTURES / "tr-response-zh-be.xml").read_bytes()
KEY = FAKE_SECRETS["ojp_api_key"]
NOW = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
DEPARTURE = datetime(2026, 12, 9, 8, 0, tzinfo=UTC)

Handler = Callable[[httpx.Request], httpx.Response]


def make_client(handler: Handler, key: str = KEY, budget: FakeBudget | None = None) -> OjpClient:
    return OjpClient(
        SecretStr(key),
        FAKE_OJP_REQUESTOR_REF,
        budget=budget or FakeBudget(),
        transport=httpx.MockTransport(handler),
        clock=lambda: NOW,
    )


def run[T](call: Callable[[OjpClient], Awaitable[T]], handler: Handler) -> T:
    async def main() -> T:
        async with make_client(handler) as client:
            return await call(client)

    return asyncio.run(main())


def stations(client: OjpClient) -> Awaitable[Any]:
    return client.search_stations("Bern", language="de")


def trips(client: OjpClient) -> Awaitable[Any]:
    return client.search_trips(
        origin_ref="8503000",
        origin_name="Zürich HB",
        destination_ref="8507000",
        destination_name="Bern",
        departure=DEPARTURE,
        language="de",
    )


def answer(status: int = 200, content: bytes = LIR_XML, **kwargs: Any) -> Handler:
    return lambda request: httpx.Response(status, content=content, **kwargs)


def raises(exc: Exception) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return handler


def failure(handler: Handler, call: Callable[[OjpClient], Awaitable[Any]] = stations) -> Any:
    with pytest.raises(ProviderError) as caught:
        run(call, handler)
    assert caught.value.provider == "ojp"
    assert KEY not in str(caught.value) and KEY not in repr(caught.value)
    return caught.value


# --- Success and request form ---


def test_station_search_success_and_request_form() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=LIR_XML)

    result = run(stations, handler)
    assert len(result.stations) == 9
    (request,) = seen
    assert request.method == "POST"
    assert str(request.url) == OJP_ENDPOINT
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert request.headers["content-type"] == "application/xml"
    assert request.headers["accept"] == "application/xml"
    assert request.headers["user-agent"] == USER_AGENT == f"TravelAssistant/{__version__}"
    body = request.content
    assert b"<OJPLocationInformationRequest>" in body
    assert b"<Name>Bern</Name>" in body
    assert FAKE_OJP_REQUESTOR_REF.encode() in body
    assert b"2026-12-08T10:00:00Z" in body
    assert KEY.encode() not in body


def test_user_agent_is_neutral() -> None:
    assert "@" not in USER_AGENT and "http" not in USER_AGENT.lower()


def test_trip_search_success() -> None:
    seen: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        return httpx.Response(200, content=TR_XML)

    result = run(trips, handler)
    assert result.connections
    assert b"<OJPTripRequest>" in seen[0]
    assert b"<DepArrTime>2026-12-09T08:00:00Z</DepArrTime>" in seen[0]


def test_gzip_body_is_decompressed() -> None:
    handler = answer(content=gzip.compress(LIR_XML), headers={"content-encoding": "gzip"})
    assert len(run(stations, handler).stations) == 9


def test_client_does_not_follow_redirects() -> None:
    client = make_client(answer())
    try:
        assert client._http.follow_redirects is False
    finally:
        asyncio.run(client.aclose())


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize(
    "location",
    [
        "/ojp20/v2",  # same origin
        OJP_ENDPOINT,  # loop
        "https://elsewhere.example/ojp20",  # other host
        "http://api.opentransportdata.swiss/ojp20",  # scheme downgrade
    ],
)
@pytest.mark.parametrize("call", [stations, trips])
def test_redirects_are_not_followed(
    status: int,
    location: str,
    call: Callable[[OjpClient], Awaitable[Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if str(request.url) == OJP_ENDPOINT and request.method == "POST" and not seen[1:]:
            return httpx.Response(status, headers={"location": location})
        # Would be a valid answer: it must never be requested or accepted.
        return httpx.Response(200, content=LIR_XML if call is stations else TR_XML)

    error = failure(handler, call)
    assert type(error) is ProviderBadResponse and error.reason == f"http_{status}"
    assert len(seen) == 1
    assert seen[0].method == "POST" and str(seen[0].url) == OJP_ENDPOINT
    assert KEY not in str(error) and KEY not in caplog.text
    if location != OJP_ENDPOINT:  # httpx logs the request URL itself
        assert location not in caplog.text


# --- HTTP status classes ---


@pytest.mark.parametrize("status", [401, 403])
def test_auth_errors(status: int) -> None:
    error = failure(answer(status, b"denied"))
    assert type(error) is ProviderAuthError
    assert error.reason == f"http_{status}" and not error.retryable


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, None),
        ("30", 30),
        (" 7 ", 7),
        ("999999", MAX_RETRY_AFTER),
        ("Wed, 21 Oct 2026 07:28:00 GMT", None),
        ("-5", None),
        ("1.5", None),
        ("１２".encode(), None),
    ],
)
def test_rate_limited(header: str | bytes | None, expected: int | None) -> None:
    headers = {} if header is None else {"retry-after": header}
    error = failure(answer(429, b"", headers=headers))
    assert type(error) is ProviderRateLimited
    assert error.reason == "http_429" and error.retry_after == expected
    assert not error.retryable


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_server_errors_are_unavailable(status: int) -> None:
    error = failure(answer(status, b"<html>oops</html>"))
    assert type(error) is ProviderUnavailable
    assert error.reason == f"http_{status}" and error.retryable


@pytest.mark.parametrize("status", [201, 204, 301, 400, 404, 413])
def test_other_statuses_are_bad_response(status: int) -> None:
    error = failure(answer(status, b""))
    assert type(error) is ProviderBadResponse and error.reason == f"http_{status}"


# --- Network errors ---


@pytest.mark.parametrize(
    "exc", [httpx.ConnectTimeout("t"), httpx.ReadTimeout("t"), httpx.PoolTimeout("t")]
)
def test_timeouts(exc: Exception) -> None:
    error = failure(raises(exc))
    assert type(error) is ProviderTimeout and error.reason == "timeout" and error.retryable


@pytest.mark.parametrize(
    "exc", [httpx.ConnectError("refused"), httpx.ReadError("reset"), httpx.RemoteProtocolError("x")]
)
def test_network_errors_are_unavailable(exc: Exception) -> None:
    error = failure(raises(exc))
    assert type(error) is ProviderUnavailable and error.reason == "network"
    assert error.__cause__ is None and error.__suppress_context__


def test_undecodable_body() -> None:
    handler = answer(content=b"not gzip at all", headers={"content-encoding": "gzip"})
    error = failure(handler)
    assert type(error) is ProviderBadResponse and error.reason == "undecodable_body"


# --- Invalid answers ---


def test_too_large_by_content_length() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-length": str(MAX_RESPONSE_BYTES + 1)}, stream=Chunks(b"x")
        )

    error = failure(handler)
    assert type(error) is ProviderBadResponse and error.reason == "too_large"


def test_too_large_while_streaming() -> None:
    chunk = b"x" * 65_536
    count = MAX_RESPONSE_BYTES // len(chunk) + 2
    stream = Chunks(*([chunk] * count))
    error = failure(lambda request: httpx.Response(200, stream=stream))
    assert type(error) is ProviderBadResponse and error.reason == "too_large"
    assert stream.sent < count  # reading stopped early


def test_compression_bomb_is_limited() -> None:
    bomb = gzip.compress(b"\0" * (MAX_RESPONSE_BYTES + 1))
    error = failure(answer(content=bomb, headers={"content-encoding": "gzip"}))
    assert type(error) is ProviderBadResponse and error.reason == "too_large"


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"", "malformed_xml"),
        (b"<html>not ojp</html>", "unexpected_document"),
        (b"<OJP", "malformed_xml"),
        (b'<!DOCTYPE x [<!ENTITY e "y">]><x>&e;</x>', "forbidden_xml"),
    ],
)
def test_invalid_xml_is_bad_response(content: bytes, reason: str) -> None:
    error = failure(answer(content=content))
    assert type(error) is ProviderBadResponse and error.reason == reason


def test_invalid_trip_xml_is_bad_response() -> None:
    error = failure(answer(content=b"<OJP"), trips)
    assert type(error) is ProviderBadResponse and error.reason == "malformed_xml"


def test_service_error_carries_problem_codes() -> None:
    anchor = b"<CalcTime>2</CalcTime>"
    assert LIR_XML.count(anchor) == 1
    content = LIR_XML.replace(
        anchor,
        b"<siri:Status>false</siri:Status><siri:ErrorCondition><OJPError>"
        b"<siri:ErrorText>free text 0042</siri:ErrorText>"
        b"<OJPGenericProblemType>OJPGENERIC_DATAFRAMEREFNOTAVAILABLE</OJPGenericProblemType>"
        b"</OJPError></siri:ErrorCondition>" + anchor,
    )
    error = failure(answer(content=content))
    assert type(error) is ProviderBadResponse and error.reason == "service_error"
    assert error.problem_codes == ("OJPGENERIC_DATAFRAMEREFNOTAVAILABLE",)
    assert "0042" not in str(error)


# --- The key never leaks ---


ERROR_HANDLERS: list[Handler] = [
    answer(401, KEY.encode()),
    answer(429, b"", headers={"retry-after": "5"}),
    answer(503, KEY.encode()),
    answer(400, KEY.encode()),
    answer(content=b"<OJP " + KEY.encode()),
    raises(httpx.ReadTimeout(KEY)),
    raises(httpx.ConnectError(KEY)),
]


@pytest.mark.parametrize("handler", ERROR_HANDLERS)
def test_key_is_not_in_logs_or_errors(handler: Handler, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    error = failure(handler)
    assert error.__cause__ is None
    assert KEY not in caplog.text
    assert any("OJP" in record.getMessage() for record in caplog.records)


def test_key_is_not_in_success_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    run(stations, answer())
    assert KEY not in caplog.text


def test_repr_hides_key() -> None:
    client = make_client(answer())
    try:
        assert repr(client) == "OjpClient()"
        assert KEY not in repr(vars(client))
    finally:
        asyncio.run(client.aclose())


@pytest.mark.parametrize("key", ["", "with space", "line\nbreak", "ключ", "tab\tkey"])
def test_invalid_key_is_configuration_error_without_echo(key: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        make_client(answer(), key=key)
    assert str(caught.value) == "OJP_API_KEY is missing or invalid"


def test_plain_string_key_is_refused() -> None:
    with pytest.raises(ConfigurationError):
        OjpClient(KEY, FAKE_OJP_REQUESTOR_REF, budget=FakeBudget())  # type: ignore[arg-type]


# --- Settings ---


def test_from_settings_without_configuration(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    assert OjpClient.from_settings(load_settings(), budget=FakeBudget()) is None
    assert OjpClient.from_settings(load_settings(ojp_api_key=KEY), budget=FakeBudget()) is None
    settings = load_settings(ojp_requestor_ref=FAKE_OJP_REQUESTOR_REF)
    assert OjpClient.from_settings(settings, budget=FakeBudget()) is None
    assert "OJP_REQUESTOR_REF" in caplog.text and "OJP_API_KEY" in caplog.text
    assert KEY not in caplog.text and FAKE_OJP_REQUESTOR_REF not in caplog.text


def test_from_settings_with_invalid_key_is_none(caplog: pytest.LogCaptureFixture) -> None:
    settings = load_settings(ojp_api_key="bad key", ojp_requestor_ref=FAKE_OJP_REQUESTOR_REF)
    assert OjpClient.from_settings(settings, budget=FakeBudget()) is None
    assert "bad key" not in caplog.text


def test_from_settings_configured() -> None:
    settings = load_settings(ojp_api_key=KEY, ojp_requestor_ref=FAKE_OJP_REQUESTOR_REF)
    client = OjpClient.from_settings(
        settings, budget=FakeBudget(), transport=httpx.MockTransport(answer())
    )
    assert client is not None

    async def main() -> int:
        async with client:
            return len((await client.search_stations("Bern", language="en")).stations)

    assert asyncio.run(main()) == 9


@pytest.mark.parametrize("value", ["travel_test", "a.b-c_int", "X_prod", " spaced_test "])
def test_requestor_ref_valid(value: str) -> None:
    assert load_settings(ojp_requestor_ref=value).ojp_requestor_ref == value.strip()


@pytest.mark.parametrize(
    "value",
    ["travel", "travel_dev", ".x_test", "trav el_test", "x<y>_test", "a" * 60 + "_test", "ä_test"],
)
def test_requestor_ref_invalid_is_not_echoed(value: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        load_settings(ojp_requestor_ref=value)
    assert "OJP_REQUESTOR_REF" in str(caught.value)
    assert value not in str(caught.value)


def test_api_key_is_masked_in_settings() -> None:
    settings = load_settings(ojp_api_key=KEY)
    assert KEY not in repr(settings) and KEY in settings.secret_values()


def test_real_async_network_is_blocked_in_tests() -> None:
    async def main() -> None:
        async with httpx.AsyncClient() as client:
            await client.post(OJP_ENDPOINT, content=b"")

    with pytest.raises(AssertionError, match="real network access"):
        asyncio.run(main())


# --- Request budget ---


def test_budget_is_charged_once_before_each_request() -> None:
    budget = FakeBudget()
    at_send: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        at_send.append(budget.acquired)
        return httpx.Response(200, content=LIR_XML)

    async def main() -> None:
        async with make_client(handler, budget=budget) as client:
            await stations(client)
            await stations(client)

    asyncio.run(main())
    assert at_send == [1, 2] and budget.acquired == 2


@pytest.mark.parametrize(
    "error",
    [
        ProviderRateLimited("ojp", "budget_minute", 12),
        ProviderRateLimited("ojp", "budget_day", 3_600),
        ProviderUnavailable("ojp", "budget_unavailable"),
    ],
)
@pytest.mark.parametrize("call", [stations, trips])
def test_refused_budget_sends_nothing(
    error: ProviderError, call: Callable[[OjpClient], Awaitable[Any]]
) -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, content=LIR_XML)

    async def main() -> None:
        async with make_client(handler, budget=FakeBudget(error)) as client:
            await call(client)

    with pytest.raises(ProviderError) as caught:
        asyncio.run(main())
    assert caught.value is error and sent == []


def test_client_cannot_be_built_without_a_budget() -> None:
    with pytest.raises(TypeError):
        OjpClient(SecretStr(KEY), FAKE_OJP_REQUESTOR_REF)  # type: ignore[call-arg]
    for budget in (None, object(), "budget"):
        with pytest.raises(ConfigurationError, match="shared request budget"):
            OjpClient(SecretStr(KEY), FAKE_OJP_REQUESTOR_REF, budget=budget)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        OjpClient.from_settings(load_settings())  # type: ignore[call-arg]


def test_invalid_request_does_not_charge_the_budget() -> None:
    budget = FakeBudget()

    async def main() -> None:
        async with make_client(answer(), budget=budget) as client:
            await client.search_stations("Bern", language="ru")  # no OJP language

    with pytest.raises(OjpRequestError):
        asyncio.run(main())
    assert budget.acquired == 0


# --- Helpers ---


class Chunks(httpx.AsyncByteStream):
    """A streamed body that counts how many chunks were actually sent."""

    def __init__(self, *chunks: bytes) -> None:
        self.chunks = chunks
        self.sent = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            self.sent += 1
            yield chunk
