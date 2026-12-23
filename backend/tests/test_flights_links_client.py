"""Partner Links API client (``app.modules.flights.links_client``).

No network: every answer comes from an ``httpx.MockTransport``. Hosts, ``trs`` and the
marker are test values injected here; the production host lists are empty.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import ConfigurationError, load_settings
from app.core.errors import (
    ProviderAuthError,
    ProviderBadResponse,
    ProviderError,
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
    provider_error_response,
)
from app.modules.flights.links_client import (
    CREATE_URL,
    EMPTY_PARTNER_URL,
    LINK_FAILED,
    MAX_RESPONSE_BYTES,
    MAX_RETRY_AFTER_SECONDS,
    PARTNER_URL_REJECTED,
    CreatedLink,
    FailedLink,
    LinksAuthError,
    LinksConnectionError,
    LinksCountMismatch,
    LinksHttpError,
    LinksInvalidJson,
    LinksInvalidStructure,
    LinksRateLimited,
    LinksServerError,
    LinksTimeout,
    LinksUnexpectedStatus,
    LinksUrlMismatch,
    PartnerLinkFailed,
    PartnerLinksClient,
    PartnerUrlRejected,
    parse_retry_after,
)
from app.modules.flights.partner_links import CONFIG_PROJECT, PartnerLinkError, TrafficSource
from tests.fakes import FAKE_SECRETS

TOKEN = FAKE_SECRETS["travelpayouts_api_token"]
TRS = 4242  # test value
MARKER = "777001"  # test value (digits, as the contract sends a number)
SOURCE_HOST = "www.aviasales.com"  # test value only; not an approved host
PARTNER_HOST = "partner.example"  # test value only
SOURCES = frozenset({SOURCE_HOST})
PARTNERS = frozenset({PARTNER_HOST})
SUB_ID = "telegram_miniapp"


def src(n: int) -> str:
    return f"https://{SOURCE_HOST}/search/ZRH{n:02d}03PAR1"


def partner(n: int) -> str:
    return f"https://{PARTNER_HOST}/click?l={n}"


def ok_answer(urls: list[str], **result_changes: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "trs": TRS,
        "marker": int(MARKER),
        "shorten": False,
        "links": [
            {"url": url, "code": "success", "partner_url": partner(i)} for i, url in enumerate(urls)
        ],
    }
    result.update(result_changes)
    return {"result": result, "code": "success", "status": 200}


type Handler = Callable[[httpx.Request], httpx.Response]


class Recorder:
    def __init__(self, handler: Handler) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)


def answering(payload: object, status: int = 200) -> Recorder:
    return Recorder(lambda _: httpx.Response(status, json=payload))


def echo_ok() -> Recorder:
    """Answers with a success entry for exactly the URLs that were sent."""

    def handler(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content)
        return httpx.Response(200, json=ok_answer([link["url"] for link in sent["links"]]))

    return Recorder(handler)


def client(handler: Handler, **changes: Any) -> PartnerLinksClient:
    values: dict[str, Any] = {
        "trs": TRS,
        "marker": MARKER,
        "source_hosts": SOURCES,
        "partner_hosts": PARTNERS,
        "transport": httpx.MockTransport(handler),
    }
    values.update(changes)
    return PartnerLinksClient(SecretStr(TOKEN), **values)


def create(handler: Handler, urls: list[str], **changes: Any) -> tuple[Any, ...]:
    async def main() -> tuple[Any, ...]:
        async with client(handler, **changes) as links:
            return await links.create_links(urls, sub_id=SUB_ID)

    return asyncio.run(main())


def create_one(handler: Handler, url: str) -> str:
    async def main() -> str:
        async with client(handler) as links:
            return await links.create_link(url, sub_id=SUB_ID)

    return asyncio.run(main())


def fails(handler: Handler, urls: list[str]) -> ProviderError:
    with pytest.raises(ProviderError) as caught:
        create(handler, urls)
    return caught.value


# --- 1-3. request ----------------------------------------------------------------------


def test_one_post_to_the_endpoint_with_the_documented_headers() -> None:
    recorder = echo_ok()
    create(recorder, [src(1)])
    (request,) = recorder.requests
    assert request.method == "POST"
    assert str(request.url) == CREATE_URL == "https://api.travelpayouts.com/links/v1/create"
    assert request.headers["X-Access-Token"] == TOKEN
    assert request.headers["Content-Type"] == "application/json"
    assert request.url.query == b""
    assert TOKEN not in str(request.url) and TOKEN.encode() not in request.content


def test_the_body_has_the_contract_shape_and_shorten_false() -> None:
    recorder = echo_ok()
    create(recorder, [src(1), src(2)])
    body = json.loads(recorder.requests[0].content)
    assert body == {
        "trs": TRS,
        "marker": int(MARKER),
        "shorten": False,
        "links": [{"url": src(1), "sub_id": SUB_ID}, {"url": src(2), "sub_id": SUB_ID}],
    }
    assert body["shorten"] is False
    assert isinstance(body["trs"], int) and isinstance(body["marker"], int)


def test_shorten_cannot_be_changed_by_any_argument() -> None:
    with pytest.raises(TypeError):
        client(echo_ok(), shorten=True)

    async def main() -> None:
        async with client(echo_ok()) as links:
            await links.create_links([src(1)], sub_id=SUB_ID, shorten=True)  # type: ignore[call-arg]

    with pytest.raises(TypeError):
        asyncio.run(main())


# --- 4. success ------------------------------------------------------------------------


def test_a_successful_batch_gives_one_created_link_per_url_in_order() -> None:
    urls = [src(n) for n in range(1, 11)]
    outcomes = create(echo_ok(), urls)
    assert outcomes == tuple(CreatedLink(url, partner(i)) for i, url in enumerate(urls))


def test_create_link_returns_the_accepted_partner_url() -> None:
    assert create_one(echo_ok(), src(1)) == partner(0)


def test_echoed_fields_are_optional_but_must_match_when_present() -> None:
    answer = ok_answer([src(1)])
    for name in ("trs", "marker", "shorten"):
        del answer["result"][name]
    del answer["status"]
    assert create(answering(answer), [src(1)]) == (CreatedLink(src(1), partner(0)),)


# --- 5-8. per-link failures: partial success is visible ---------------------------------


def test_one_failed_link_in_an_http_200_batch_is_reported_alone() -> None:
    answer = ok_answer([src(1), src(2), src(3)])
    answer["result"]["links"][1] = {"url": src(2), "code": "failed", "partner_url": ""}
    outcomes = create(answering(answer), [src(1), src(2), src(3)])
    assert outcomes == (
        CreatedLink(src(1), partner(0)),
        FailedLink(src(2), LINK_FAILED),
        CreatedLink(src(3), partner(2)),
    )


@pytest.mark.parametrize(
    ("entry_changes", "reason"),
    [
        ({"code": "failed"}, LINK_FAILED),
        ({"code": "SUCCESS"}, LINK_FAILED),
        ({"partner_url": ""}, EMPTY_PARTNER_URL),
        ({"partner_url": "   "}, EMPTY_PARTNER_URL),
        ({"partner_url": None}, EMPTY_PARTNER_URL),
        ({"partner_url": 5}, EMPTY_PARTNER_URL),
        ({"partner_url": "https://evil.example/x"}, PARTNER_URL_REJECTED),  # unknown domain
        ({"partner_url": f"http://{PARTNER_HOST}/x"}, PARTNER_URL_REJECTED),
        ({"partner_url": f"https://{PARTNER_HOST}:8443/x"}, PARTNER_URL_REJECTED),
        ({"partner_url": f"https://u@{PARTNER_HOST}/x"}, PARTNER_URL_REJECTED),
        ({"partner_url": "https://tp.st/AbC12"}, PARTNER_URL_REJECTED),  # short link
        ({"partner_url": "https://aviasales.tp.st/AbC12"}, PARTNER_URL_REJECTED),
    ],
)
def test_unusable_links_become_failed_outcomes(entry_changes: dict[str, Any], reason: str) -> None:
    answer = ok_answer([src(1)])
    answer["result"]["links"][0].update(entry_changes)
    assert create(answering(answer), [src(1)]) == (FailedLink(src(1), reason),)


def test_a_missing_partner_url_is_a_failed_link() -> None:
    answer = ok_answer([src(1)])
    del answer["result"]["links"][0]["partner_url"]
    assert create(answering(answer), [src(1)]) == (FailedLink(src(1), EMPTY_PARTNER_URL),)


def test_short_links_are_refused_even_if_their_host_were_approved() -> None:
    answer = ok_answer([src(1)])
    answer["result"]["links"][0]["partner_url"] = "https://tp.st/AbC12"
    outcomes = create(answering(answer), [src(1)], partner_hosts=frozenset({"tp.st"}))
    assert outcomes == (FailedLink(src(1), PARTNER_URL_REJECTED),)


def test_with_the_production_partner_hosts_no_link_is_accepted() -> None:
    assert create(echo_ok(), [src(1)], partner_hosts=frozenset()) == (
        FailedLink(src(1), PARTNER_URL_REJECTED),
    )


@pytest.mark.parametrize(
    ("entry_changes", "error"),
    [
        ({"code": "failed"}, PartnerLinkFailed),
        ({"partner_url": ""}, PartnerLinkFailed),
        ({"partner_url": "https://evil.example/x"}, PartnerUrlRejected),
    ],
)
def test_create_link_raises_for_a_failed_link(
    entry_changes: dict[str, Any], error: type[ProviderError]
) -> None:
    answer = ok_answer([src(1)])
    answer["result"]["links"][0].update(entry_changes)
    with pytest.raises(error):
        create_one(answering(answer), src(1))


# --- 9-12. batch-level answer errors ----------------------------------------------------


@pytest.mark.parametrize(
    "body", [b"", b"not json", b"{", b'{"code": NaN}', b"\xff\xfe", b"[" * 100_000]
)
def test_invalid_json_fails_the_batch(body: bytes) -> None:
    error = fails(Recorder(lambda _: httpx.Response(200, content=body)), [src(1)])
    assert isinstance(error, LinksInvalidJson)


def test_an_oversized_answer_is_not_read() -> None:
    body = b" " * (MAX_RESPONSE_BYTES + 1)
    error = fails(Recorder(lambda _: httpx.Response(200, content=body)), [src(1)])
    assert isinstance(error, LinksInvalidJson) and error.reason == "too_large"


def _mutations() -> list[tuple[str, Callable[[dict[str, Any]], object]]]:
    return [
        ("root_not_object", lambda a: ["list"]),
        ("batch_not_success", lambda a: a.pop("code")),
        ("batch_not_success", lambda a: a.update(code="failed")),
        ("status_not_200", lambda a: a.update(status=400)),
        ("status_not_200", lambda a: a.update(status="200")),
        ("result_not_object", lambda a: a.pop("result")),
        ("result_not_object", lambda a: a.update(result=[])),
        ("links_not_list", lambda a: a["result"].pop("links")),
        ("links_not_list", lambda a: a["result"].update(links={"0": {}})),
        ("links_not_list", lambda a: a["result"]["links"].append("x")),
        ("trs_mismatch", lambda a: a["result"].update(trs=TRS + 1)),
        ("trs_mismatch", lambda a: a["result"].update(trs=str(TRS))),
        ("marker_mismatch", lambda a: a["result"].update(marker=1)),
        ("shorten_mismatch", lambda a: a["result"].update(shorten=True)),
        ("shorten_mismatch", lambda a: a["result"].update(shorten="false")),
        ("link_code_missing", lambda a: a["result"]["links"][0].pop("code")),
    ]


@pytest.mark.parametrize(("reason", "mutate"), _mutations())
def test_malformed_answers_fail_the_whole_batch(
    reason: str, mutate: Callable[[dict[str, Any]], object]
) -> None:
    answer = ok_answer([src(1)])
    replaced = mutate(answer)
    payload = replaced if reason == "root_not_object" else answer
    error = fails(answering(payload), [src(1)])
    assert isinstance(error, LinksInvalidStructure)
    assert error.reason == reason


@pytest.mark.parametrize("returned", [[], [src(1)], [src(1), src(2), src(3)]])
def test_missing_or_extra_results_fail_the_batch(returned: list[str]) -> None:
    error = fails(answering(ok_answer(returned)), [src(1), src(2)])
    assert isinstance(error, LinksCountMismatch)


@pytest.mark.parametrize(
    "returned",
    [
        [src(2), src(1)],  # swapped order
        [src(1), src(3)],  # another URL
        [src(1), src(2) + "x"],
        [src(1), src(2).upper()],
    ],
)
def test_results_that_do_not_match_the_requested_urls_fail_the_batch(returned: list[str]) -> None:
    error = fails(answering(ok_answer(returned)), [src(1), src(2)])
    assert isinstance(error, LinksUrlMismatch)


def test_a_missing_result_url_fails_the_batch() -> None:
    answer = ok_answer([src(1)])
    del answer["result"]["links"][0]["url"]
    assert isinstance(fails(answering(answer), [src(1)]), LinksUrlMismatch)


# --- 13-15. HTTP and transport errors ---------------------------------------------------


@pytest.mark.parametrize(
    ("status", "error", "base"),
    [
        (400, LinksUnexpectedStatus, ProviderBadResponse),
        (404, LinksUnexpectedStatus, ProviderBadResponse),
        (302, LinksUnexpectedStatus, ProviderBadResponse),
        (401, LinksAuthError, ProviderAuthError),
        (403, LinksAuthError, ProviderAuthError),
        (429, LinksRateLimited, ProviderRateLimited),
        (500, LinksServerError, ProviderUnavailable),
        (503, LinksServerError, ProviderUnavailable),
    ],
)
def test_http_errors_are_typed_and_never_retried(
    status: int, error: type[ProviderError], base: type[ProviderError]
) -> None:
    recorder = Recorder(
        lambda _: httpx.Response(
            status, json=ok_answer([src(1)]), headers={"Location": "https://evil.example/"}
        )
    )
    caught = fails(recorder, [src(1)])
    assert type(caught) is error
    assert isinstance(caught, LinksHttpError) and isinstance(caught, base)
    assert caught.status_code == status and caught.reason == f"http_{status}"
    assert len(recorder.requests) == 1


def test_a_429_without_retry_after_carries_no_hint_and_no_end() -> None:
    """The client only reads the header; the service shares the pause and
    sets ``retry_after`` (the client never claims when the limit ends)."""
    caught = fails(answering({}, 429), [src(1)])
    assert isinstance(caught, LinksRateLimited) and caught.retry_after is None
    assert caught.retry_after_hint is None


@pytest.mark.parametrize(
    ("header", "hint"),
    [
        ("120", 120),
        (" 7 ", 7),
        ("0", 0),  # passed on; the budget turns it into the safe default
        ("99999999999", MAX_RETRY_AFTER_SECONDS),
        ("Fri, 18 Dec 2026 12:02:00 GMT", datetime(2026, 12, 18, 12, 2, tzinfo=UTC)),
        ("-5", None),
        ("+5", None),
        ("1.5", None),
        ("1e3", None),
        ("", None),
        ("   ", None),
        ("soon", None),
        ("5, 7", None),
        ("Fri, 18 Dec 2026 12:02:00 -0000", None),  # no zone: not an HTTP-date
        ("Fri, 32 Dec 2026 12:02:00 GMT", None),
        ("1" * 65, None),
    ],
)
def test_a_429_carries_the_parsed_retry_after(header: str, hint: object) -> None:
    recorder = Recorder(lambda _: httpx.Response(429, json={}, headers={"Retry-After": header}))
    caught = fails(recorder, [src(1)])
    assert isinstance(caught, LinksRateLimited)
    assert caught.retry_after_hint == hint and caught.retry_after is None
    assert len(recorder.requests) == 1  # never retried, whatever the header says


@pytest.mark.parametrize("value", [None, "٣", "１２", "\x00", "12\n3", "x" * 10_000])
def test_parse_retry_after_never_raises_on_odd_input(value: str | None) -> None:
    assert parse_retry_after(value) is None


def test_the_plain_url_sent_back_is_not_a_partner_link() -> None:
    """A "success" with the source URL itself has no attribution, even if its
    host were an approved partner host."""
    entry = {"url": src(1), "code": "success", "partner_url": src(1)}

    async def main() -> object:
        hosts = frozenset({SOURCE_HOST})
        async with PartnerLinksClient(
            SecretStr(TOKEN),
            trs=TRS,
            marker=MARKER,
            source_hosts=hosts,
            partner_hosts=hosts,
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json=ok_answer([src(1)], links=[entry]))
            ),
        ) as links:
            (outcome,) = await links.create_links([src(1)], sub_id=SUB_ID)
            return outcome

    assert asyncio.run(main()) == FailedLink(src(1), "not_converted")


def test_the_hint_is_read_only_from_a_429() -> None:
    recorder = Recorder(lambda _: httpx.Response(503, json={}, headers={"Retry-After": "120"}))
    caught = fails(recorder, [src(1)])
    assert isinstance(caught, LinksServerError) and not hasattr(caught, "retry_after_hint")


def raising(exc: Exception) -> Recorder:
    def handler(_: httpx.Request) -> httpx.Response:
        raise exc

    return Recorder(handler)


@pytest.mark.parametrize(
    ("exc", "error", "base"),
    [
        (httpx.ReadTimeout("slow"), LinksTimeout, ProviderTimeout),
        (httpx.ConnectTimeout("slow"), LinksTimeout, ProviderTimeout),
        (httpx.ConnectError(f"boom {TOKEN}"), LinksConnectionError, ProviderUnavailable),
        (httpx.RemoteProtocolError("bad"), LinksConnectionError, ProviderUnavailable),
    ],
)
def test_timeouts_and_network_errors_are_typed_and_sent_once(
    exc: Exception, error: type[ProviderError], base: type[ProviderError]
) -> None:
    recorder = raising(exc)
    caught = fails(recorder, [src(1)])
    assert type(caught) is error and isinstance(caught, base)
    assert caught.__cause__ is None and caught.__suppress_context__
    assert TOKEN not in str(caught)
    assert len(recorder.requests) == 1


def test_errors_map_to_the_uniform_api_answers_without_details() -> None:
    for caught, status in (
        (LinksTimeout("travelpayouts_links", "timeout"), 504),
        (LinksRateLimited(429), 503),
        (LinksServerError(500), 503),
        (LinksAuthError(401), 502),
        (LinksInvalidStructure("travelpayouts_links", "result_not_object"), 502),
    ):
        response = provider_error_response(caught)
        assert response.status_code == status
        assert b"travelpayouts" not in response.body and b"http_" not in response.body


# --- 16. settings ----------------------------------------------------------------------


# The client reads the settings of ONE project (the source's), switches off.
MINIAPP = TrafficSource.TELEGRAM_MINIAPP


def settings(**values: Any) -> Any:
    base = {
        "travelpayouts_api_token": TOKEN,
        "travelpayouts_miniapp_trs": TRS,
        "travelpayouts_miniapp_marker": MARKER,
    }
    base.update(values)
    return load_settings(_env_file=None, **{k: v for k, v in base.items() if v is not None})


@pytest.mark.parametrize("source", list(TrafficSource))
def test_from_settings_builds_a_client_from_server_settings(source: TrafficSource) -> None:
    project = CONFIG_PROJECT[source]
    values = {f"travelpayouts_{project}_trs": 5151, f"travelpayouts_{project}_marker": "777003"}

    async def main() -> None:
        async with PartnerLinksClient.from_settings(settings(**values), source=source) as links:
            assert repr(links) == "PartnerLinksClient()"
            assert (links.trs, links.marker) == (5151, 777003)

    asyncio.run(main())


@pytest.mark.parametrize(
    ("missing", "name"),
    [
        ("travelpayouts_api_token", "TRAVELPAYOUTS_API_TOKEN"),
        ("travelpayouts_miniapp_trs", "TRAVELPAYOUTS_MINIAPP_TRS"),
        ("travelpayouts_miniapp_marker", "TRAVELPAYOUTS_MINIAPP_MARKER"),
    ],
)
def test_from_settings_names_what_is_missing(missing: str, name: str) -> None:
    with pytest.raises(ConfigurationError, match=name) as caught:
        PartnerLinksClient.from_settings(settings(**{missing: None}), source=MINIAPP)
    assert TOKEN not in str(caught.value)


def test_trs_is_off_by_default_and_an_invalid_one_builds_no_client() -> None:
    """With the project off the settings keep an
    invalid TRS as written; the client still refuses it (never corrected), naming only the
    variable."""
    assert load_settings(_env_file=None).travelpayouts_miniapp_trs is None
    for bad in (0, -1, "abc", "0123", " 4242"):
        with pytest.raises(ConfigurationError, match="TRAVELPAYOUTS_MINIAPP_TRS") as caught:
            PartnerLinksClient.from_settings(
                settings(travelpayouts_miniapp_trs=bad), source=MINIAPP
            )
        assert TOKEN not in str(caught.value) and str(bad).strip() not in str(caught.value)


@pytest.mark.parametrize(
    "changes",
    [
        {"trs": 0},
        {"trs": -5},
        {"trs": True},
        {"trs": "4242"},
        {"marker": ""},
        {"marker": "fake-marker-0007"},
        {"marker": "12 3"},
        {"marker": "١٢٣"},  # non-ASCII digits
    ],
)
def test_invalid_trs_or_marker_is_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(ConfigurationError):
        client(echo_ok(), **changes)


# --- the marker is used exactly as written ---------------------------------


@pytest.mark.parametrize(
    "marker",
    ["0", "-1", "abc", "0123", "", " 777001", "777001 ", "+777001", "1e3", str(2**63)],
)
def test_a_marker_that_would_change_or_is_not_a_number_is_refused(marker: str) -> None:
    with pytest.raises(ConfigurationError, match="TRAVELPAYOUTS_MARKER"):
        PartnerLinksClient(SecretStr(TOKEN), trs=TRS, marker=marker)


@pytest.mark.parametrize("marker", ["123", "777001", str(2**63 - 1)])
def test_a_plain_positive_marker_is_sent_unchanged(marker: str) -> None:
    async def main() -> None:
        async with PartnerLinksClient(SecretStr(TOKEN), trs=TRS, marker=marker) as links:
            assert links.marker == int(marker) and str(links.marker) == marker

    asyncio.run(main())


@pytest.mark.parametrize("marker", ["0123", " 777001", "777001 "])
def test_from_settings_does_not_trim_or_rewrite_the_marker(marker: str) -> None:
    with pytest.raises(ConfigurationError, match="TRAVELPAYOUTS_MINIAPP_MARKER"):
        PartnerLinksClient.from_settings(
            settings(travelpayouts_miniapp_marker=marker), source=MINIAPP
        )


@pytest.mark.parametrize("token", ["", " ", "a b", "tok\nen", "tökenö"])
def test_invalid_tokens_are_refused_without_echoing_them(token: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        PartnerLinksClient(SecretStr(token), trs=TRS, marker=MARKER)
    assert "TRAVELPAYOUTS_API_TOKEN" in str(caught.value)
    with pytest.raises(ConfigurationError):
        PartnerLinksClient(None, trs=TRS, marker=MARKER)  # type: ignore[arg-type]


# --- 17. no token in errors or logs -----------------------------------------------------


@pytest.mark.parametrize(
    "handler",
    [
        answering({"error": TOKEN}, 401),
        answering({"error": TOKEN}, 500),
        Recorder(lambda _: httpx.Response(200, content=f"oops {TOKEN}".encode())),
        answering({"code": "failed", "message": TOKEN}),
        raising(httpx.ConnectError(f"boom {TOKEN}")),
    ],
)
def test_token_and_body_are_never_in_errors_or_logs(
    handler: Recorder, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    caught = fails(handler, [src(1)])
    for text in (str(caught), repr(caught), caplog.text):
        assert TOKEN not in text
        assert src(1) not in text and "X-Access-Token" not in text
    assert "Partner Links request failed" in caplog.text


def test_failed_links_are_logged_as_a_count_only(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    answer = ok_answer([src(1)])
    answer["result"]["links"][0]["partner_url"] = f"https://evil.example/{TOKEN}"
    create(answering(answer), [src(1)])
    assert "1 of 1 link(s) not usable" in caplog.text
    assert TOKEN not in caplog.text and "evil.example" not in caplog.text


def test_repr_never_shows_the_token_or_ids() -> None:
    links = client(echo_ok())
    assert repr(links) == "PartnerLinksClient()"
    assert TOKEN not in repr(vars(links) if hasattr(links, "__dict__") else links)
    asyncio.run(links.aclose())
    assert links.is_closed


# --- 18. batch limits and checks before sending -----------------------------------------


@pytest.mark.parametrize(
    ("urls", "reason"),
    [
        ([src(n) for n in range(1, 12)], "too_many_links"),
        ([], "empty_batch"),
        ([src(1), src(1)], "duplicate_links"),
        (["https://evil.example/search/ZRH0103PAR1"], "source_host_not_approved"),
        ([f"http://{SOURCE_HOST}/search/ZRH0103PAR1"], "source_host_not_approved"),
    ],
)
def test_invalid_batches_are_never_sent(urls: list[str], reason: str) -> None:
    recorder = echo_ok()
    with pytest.raises(PartnerLinkError, match=reason):
        create(recorder, urls)
    assert recorder.requests == []


def test_nothing_is_sent_with_the_production_source_hosts() -> None:
    recorder = echo_ok()
    with pytest.raises(PartnerLinkError, match="source_host_not_approved"):
        create(recorder, [src(1)], source_hosts=frozenset())
    assert recorder.requests == []


@pytest.mark.parametrize("sub_id", ["", "123456", "a&b=c", "a" * 65, None])
def test_an_invalid_sub_id_is_never_sent(sub_id: object) -> None:
    recorder = echo_ok()

    async def main() -> None:
        async with client(recorder) as links:
            await links.create_links([src(1)], sub_id=sub_id)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="invalid_sub_id"):
        asyncio.run(main())
    assert recorder.requests == []


def test_ten_links_are_sent_in_one_request() -> None:
    recorder = echo_ok()
    create(recorder, [src(n) for n in range(1, 11)])
    assert len(recorder.requests) == 1
    assert len(json.loads(recorder.requests[0].content)["links"]) == 10
