"""Partner Links security invariants.

No network and no database: the provider is an ``httpx.MockTransport``, the budget an
in-test fake. Hosts, ``trs``, marker and token are test values; the production host lists
stay empty and ``/out`` keeps ``www.sbb.ch`` alone (checked first).

What is pinned here:

1. production state: empty source and partner host lists, ``/out`` unchanged, Partner
   Links off, flight amounts hidden;
2. the host rules every source URL and ``partner_url`` must pass (one canonical spelling:
   https, lower case, no user info, port, trailing dot, IP literal, IDN, look-alike,
   sub-domain, control or non-ASCII characters; ``tp.st`` short links never);
3. the search URL holds only route, dates, class and passenger digits — nothing a user
   could inject, no personal data;
4. a Links API answer is believed only after a strict check: HTTP 200 and the outer
   ``code`` are not enough, an ambiguous JSON object (repeated key) is refused;
5. the token never reaches an exception, ``repr`` or a log, whatever fails;
6. the cache stores only checked links, never errors or other URLs' results, expires,
   stays bounded, and one failing request stops the later requests of the same call;
7. one service call is at most one request: no call can take more than one budget slot.
8. the answer forms of the Links API are handled: success, per-link ``failed`` with ``message`` and
   an empty ``partner_url`` inside an HTTP 200, 400 ``incorrect_request_body``, 401.
9. the one request of a single search: one
   POST with one link, ``shorten: false``, ``sub_id`` ``telegram_miniapp``; whatever the
   answer (429, 5xx, 3xx, 400, timeout, bad JSON, refused link or host), nothing is sent
   again and no redirect is followed.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from collections.abc import Mapping
from datetime import date, timedelta
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import FLIGHT_AMOUNTS_HIDDEN, ConfigurationError, load_settings
from app.core.errors import ProviderError
from app.modules.flights.links_client import (
    LINK_FAILED,
    CreatedLink,
    FailedLink,
    LinksAuthError,
    LinksInvalidJson,
    LinksInvalidStructure,
    LinksUnexpectedStatus,
    PartnerLinksClient,
)
from app.modules.flights.links_service import MAX_LINKS_PER_CALL, PartnerLinksService
from app.modules.flights.partner_links import (
    MAX_LINKS_PER_REQUEST,
    MISSING_RESULT,
    PARTNER_URL_HOSTS,
    PARTNER_URL_REJECTED,
    SUB_IDS,
    LinkRefusal,
    PartnerLinkCache,
    PartnerLinkError,
    acceptable_partner_url,
    check_link_batch,
)
from app.modules.flights.search_url import (
    SOURCE_HOSTS,
    SearchCabin,
    SearchRequest,
    SearchUrlError,
    search_url,
)
from app.modules.outbound.targets import ALLOWED_HOSTS
from tests.fakes import FAKE_SECRETS

TOKEN = FAKE_SECRETS["travelpayouts_api_token"]
TRS = 4242  # test value
MARKER = "777001"  # test value
SOURCE_HOST = "www.aviasales.com"  # test value only; not an approved host
PARTNER_HOST = "partner.example"  # test value only
SOURCES = frozenset({SOURCE_HOST})
PARTNERS = frozenset({PARTNER_HOST})
SUB_ID = "telegram_miniapp"
TODAY = date(2026, 12, 18)


def src(n: int) -> str:
    return f"https://{SOURCE_HOST}/search/ZRH{n % 28 + 1:02d}{n // 28 % 12 + 1:02d}PAR1"


# --- 1. production state --------------------------------------------------------------------


def test_production_state_is_unchanged() -> None:
    assert SOURCE_HOSTS == frozenset() and PARTNER_URL_HOSTS == frozenset()
    assert ALLOWED_HOSTS == frozenset({"www.sbb.ch", "www.aviasales.com", "tp.media"})  # /out
    assert SUB_IDS == frozenset({"telegram_bot", "telegram_miniapp", "travel_assistant_web"})
    settings = load_settings(_env_file=None)
    assert settings.partner_links_enabled is False
    assert settings.partner_links_bot_enabled is False
    assert settings.partner_links_miniapp_enabled is False
    assert settings.flight_amounts_policy == FLIGHT_AMOUNTS_HIDDEN
    assert MAX_LINKS_PER_CALL == MAX_LINKS_PER_REQUEST == 10


# --- 2. host rules (source URLs and partner_url) --------------------------------------------

REFUSED_FORMS = [
    "http://partner.example/x",  # not https
    "HTTPS://partner.example/x",  # scheme not lower case
    "https://Partner.example/x",  # upper case host
    "https://PARTNER.EXAMPLE/x",
    "https://partner.example./x",  # trailing dot
    "https://user@partner.example/x",  # user info
    "https://user:fake-pw@partner.example/x",  # credentials
    "https://partner.example:443/x",  # explicit default port
    "https://partner.example:8443/x",  # other port
    "https://partner.example:/x",  # empty port
    "https://127.0.0.1/x",  # IP literals
    "https://[::1]/x",
    "https://2130706433/x",
    "https://pärtner.example/x",  # IDN: refused as Unicode ...
    "https://xn--prtner-wxa.example/x",  # ... and as punycode (not on the list)
    "https://a.partner.example/x",  # sub-domain
    "https://partner.example.evil.test/x",  # look-alike suffix
    "https://evilpartner.example/x",
    "https://partner.example\\@evil.test/x",  # backslash
    "https://partner.example%2F@evil.test/x",
    "https://partner%2eexample/x",  # encoded host
    "https:///partner.example/x",  # empty authority
    "//partner.example/x",  # scheme-relative
    "https://partner.example/x y",  # space
    "https://partner.example/x\r\nLocation: https://evil.test",  # CRLF
    "https://partner.example/x\t",
    "https://partner.example/\u00e9",  # non-ASCII path
    "https://partner.example/" + "a" * 2048,  # longer than 2048
    "javascript:alert(1)//partner.example",
    "",
]


@pytest.mark.parametrize("url", REFUSED_FORMS)
def test_a_partner_url_in_any_other_form_is_refused(url: str) -> None:
    assert acceptable_partner_url(url, PARTNERS) is False


@pytest.mark.parametrize("url", [u.replace(PARTNER_HOST, SOURCE_HOST) for u in REFUSED_FORMS])
def test_a_source_url_in_any_other_form_is_refused_before_sending(url: str) -> None:
    with pytest.raises(PartnerLinkError, match="source_host_not_approved"):
        check_link_batch([url], SOURCES)


@pytest.mark.parametrize(
    "url",
    [
        "https://partner.example/x",
        "https://partner.example/click?u=ZRH0101PAR1&s=a%20b",
        "https://partner.example/x#@evil.test",  # a fragment does not change the host
    ],
)
def test_the_one_canonical_form_is_accepted(url: str) -> None:
    assert acceptable_partner_url(url, PARTNERS) is True
    assert acceptable_partner_url(url) is False  # production: no host approved


@pytest.mark.parametrize("host", ["tp.st", "go.tp.st"])
def test_short_links_are_refused_even_if_listed(host: str) -> None:
    assert acceptable_partner_url(f"https://{host}/abc", frozenset({host})) is False


@pytest.mark.parametrize("value", [None, 1, b"https://partner.example/x", ["x"]])
def test_a_partner_url_that_is_not_text_is_refused(value: object) -> None:
    assert acceptable_partner_url(value, PARTNERS) is False


# --- 3. the search URL holds only route, dates, class and passengers -----------------------

SEARCH_URL = re.compile(
    r"https://www\.aviasales\.com/search/[A-Z]{3}\d{4}[A-Z]{3}(?:\d{4})?c?[1-9](?:\d[1-9]|[1-9])?"
)


def test_random_valid_searches_give_only_the_documented_characters() -> None:
    rng = random.Random(15_7_9)  # noqa: S311 - reproducible test data, not security
    for _ in range(500):
        depart = TODAY + timedelta(days=rng.randint(0, 300))
        back = depart + timedelta(days=rng.randint(1, 60)) if rng.random() < 0.5 else None
        children = rng.randint(0, 9)
        request = SearchRequest(
            origin="".join(rng.choices("ABCDEFGHIJKLMNOPQRSTUVWXYZ", k=3)),
            destination="ZZZ",
            depart=depart,
            return_date=back,
            cabin=rng.choice(list(SearchCabin)),
            adults=rng.randint(1, 9),
            children=children,
            infants=rng.randint(0, 9),
        )
        if request.origin == "ZZZ" or (back is not None and (back - TODAY).days > 364):
            continue
        url = search_url(request, today=TODAY, host=SOURCE_HOST, allowed_hosts=SOURCES)
        assert SEARCH_URL.fullmatch(url), url


@pytest.mark.parametrize(
    "place",
    [
        "zrh",
        "ZR",
        "ZRHX",
        "Z H",
        "ZR<",
        "ZRH?u=1",
        "ZRH/../",
        "Z\u0420H",  # Cyrillic Er
        "ＺＲＨ",  # full width
        "john.doe@example.test",
        "+41790000000",
        "123",
        "<script>",
        "",
        None,
    ],
)
def test_user_text_never_reaches_the_search_url(place: object) -> None:
    request = SearchRequest(origin=place, destination="PAR", depart=TODAY)  # type: ignore[arg-type]
    with pytest.raises(SearchUrlError, match="invalid_place"):
        search_url(request, today=TODAY, host=SOURCE_HOST, allowed_hosts=SOURCES)


def test_no_search_url_is_built_for_an_unapproved_host() -> None:
    request = SearchRequest(origin="ZRH", destination="PAR", depart=TODAY)
    for host in (SOURCE_HOST, "evil.test", "www.aviasales.com.evil.test"):
        with pytest.raises(SearchUrlError, match="host_not_approved"):
            search_url(request, today=TODAY, host=host)  # production list: empty


# --- 4. the answer is believed only after a strict check -----------------------------------


def _client(answer: bytes | Any, status: int = 200) -> PartnerLinksClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(answer, bytes):
            return httpx.Response(status, content=answer)
        return httpx.Response(status, json=answer)

    return PartnerLinksClient(
        SecretStr(TOKEN),
        trs=TRS,
        marker=MARKER,
        source_hosts=SOURCES,
        partner_hosts=PARTNERS,
        transport=httpx.MockTransport(handler),
    )


def _create(client: PartnerLinksClient, urls: list[str]) -> Any:
    async def main() -> Any:
        async with client:
            return await client.create_links(urls, sub_id=SUB_ID)

    return asyncio.run(main())


GOOD_LINK = (
    '{"url": "' + src(1) + '", "code": "success", "partner_url": "https://partner.example/x"}'
)


@pytest.mark.parametrize(
    "body",
    [
        # repeated keys: which one counts is ambiguous, so the answer is refused
        '{"code": "error", "code": "success", "result": {"links": [' + GOOD_LINK + "]}}",
        '{"code": "success", "result": {"links": []}, "result": {"links": [' + GOOD_LINK + "]}}",
        '{"code": "success", "result": {"links": [{"url": "'
        + src(1)
        + '", "code": "failed", "code": "success", '
        '"partner_url": "https://partner.example/x"}]}}',
        '{"code": "success", "result": {"links": [{"url": "'
        + src(1)
        + '", "code": "success", "partner_url": "https://evil.test/x", '
        '"partner_url": "https://partner.example/x"}]}}',
        "NaN",
        '{"code": "success", "result": {"links": [' + GOOD_LINK + ']}, "x": Infinity}',
        "",
        "not json",
    ],
)
def test_an_ambiguous_or_invalid_json_answer_is_refused(body: str) -> None:
    with pytest.raises(LinksInvalidJson):
        _create(_client(body.encode()), [src(1)])


@pytest.mark.parametrize(
    "answer",
    [
        {"result": {"links": []}},  # no outer code: HTTP 200 alone is not success
        {"code": "success"},
        {"code": "success", "status": "200", "result": {"links": []}},
        {"code": "success", "status": 500, "result": {"links": []}},
        {"code": "success", "result": {"links": [{"url": src(1)}]}},  # no per-link code
        {"code": "success", "result": {"trs": "4242", "links": []}},  # echo of another type
        {"code": "success", "result": {"marker": 1, "links": []}},
        {"code": "success", "result": {"shorten": True, "links": []}},
        [],
        "success",
    ],
)
def test_a_malformed_answer_never_yields_a_link(answer: Any) -> None:
    with pytest.raises(ProviderError):
        _create(_client(answer), [src(1)])


def test_a_200_with_outer_success_does_not_make_each_link_a_success() -> None:
    answer = {
        "code": "success",
        "status": 200,
        "result": {
            "links": [
                {"url": src(1), "code": "failed", "partner_url": "https://partner.example/a"},
                {"url": src(2), "code": "success", "partner_url": ""},
                {"url": src(3), "code": "success", "partner_url": "https://tp.st/abc"},
                {"url": src(4), "code": "success", "partner_url": "http://partner.example/d"},
                {"url": src(5), "code": "success", "partner_url": "https://partner.example/e"},
            ]
        },
    }
    outcomes = _create(_client(answer), [src(n) for n in range(1, 6)])
    assert [type(o).__name__ for o in outcomes] == ["FailedLink"] * 4 + ["CreatedLink"]


def test_unknown_fields_are_ignored_and_never_make_a_link() -> None:
    answer = {
        "code": "success",
        "extra": {"partner_url": "https://partner.example/extra"},
        "result": {
            "links": [{"url": src(1), "code": "failed", "short_url": "https://partner.example/s"}],
            "partner_url": "https://partner.example/r",
        },
    }
    (outcome,) = _create(_client(answer), [src(1)])
    assert type(outcome).__name__ == "FailedLink"


def test_a_structure_error_names_a_fixed_reason_only() -> None:
    with pytest.raises(LinksInvalidStructure) as caught:
        _create(_client({"code": "success", "result": {"links": "x"}}), [src(1)])
    assert caught.value.reason == "links_not_list" and src(1) not in str(caught.value)


# --- 5. the token never leaks -----------------------------------------------------------------


def _all_text(error: BaseException) -> str:
    texts = []
    current: BaseException | None = error
    while current is not None:
        texts += [str(current), repr(current), repr(vars(current))]
        current = current.__cause__ or current.__context__
    return "\n".join(texts)


@pytest.mark.parametrize(
    "respond",
    [
        lambda r: httpx.Response(401, json={"token": TOKEN}),
        lambda r: httpx.Response(429, headers={"Retry-After": "30"}),
        lambda r: httpx.Response(500, text=TOKEN),
        lambda r: httpx.Response(302, headers={"Location": "https://evil.test/?t=" + TOKEN}),
        lambda r: httpx.Response(200, text="{" + TOKEN),
        lambda r: (_ for _ in ()).throw(httpx.ConnectError(TOKEN)),
        lambda r: (_ for _ in ()).throw(httpx.ReadTimeout(TOKEN)),
    ],
)
def test_the_token_never_reaches_an_error_or_a_log(
    respond: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    client = PartnerLinksClient(
        SecretStr(TOKEN),
        trs=TRS,
        marker=MARKER,
        source_hosts=SOURCES,
        partner_hosts=PARTNERS,
        transport=httpx.MockTransport(respond),
    )
    assert TOKEN not in repr(client)
    with pytest.raises(ProviderError) as caught:
        _create(client, [src(1)])
    assert TOKEN not in _all_text(caught.value)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert TOKEN not in caplog.text and src(1) not in caplog.text


@pytest.mark.parametrize(
    "token", ["fake token", "fake-\r\nX-Evil: 1", "fake-\u00e9", "fake-\x00", ""]
)
def test_a_header_unsafe_token_builds_no_client(token: str) -> None:
    with pytest.raises(ConfigurationError, match="TRAVELPAYOUTS_API_TOKEN") as caught:
        PartnerLinksClient(SecretStr(token), trs=TRS, marker=MARKER)
    assert not token or token not in str(caught.value)


@pytest.mark.parametrize(
    ("trs", "marker"),
    [(0, MARKER), (2**63, MARKER), (TRS, "9" * 5000), (TRS, "0777001"), (TRS, "١٢٣")],
)
def test_an_out_of_range_trs_or_marker_is_a_configuration_error(trs: int, marker: str) -> None:
    with pytest.raises(ConfigurationError):
        PartnerLinksClient(SecretStr(TOKEN), trs=trs, marker=marker)


# --- 6. the cache --------------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _cache(clock: Clock | None = None, **changes: Any) -> PartnerLinkCache:
    return PartnerLinkCache(
        source_hosts=SOURCES, partner_hosts=PARTNERS, clock=clock or Clock(), **changes
    )


def _many(cache: PartnerLinkCache, urls: list[str], create: Any) -> Any:
    return asyncio.run(
        cache.get_or_create_many(
            trs=str(TRS), marker=MARKER, source_urls=urls, create_batch=create, sub_id=SUB_ID
        )
    )


def test_the_cache_never_stores_another_urls_result_or_a_refused_link() -> None:
    cache = _cache()

    async def create(urls: tuple[str, ...]) -> Mapping[str, Any]:
        return {
            src(1): "https://evil.test/1",  # not an approved partner host
            src(2): LinkRefusal("link_failed"),
            src(9): "https://partner.example/poison",  # not asked for
        }

    results = _many(cache, [src(1), src(2), src(3)], create)
    assert results == (
        LinkRefusal(PARTNER_URL_REJECTED),
        LinkRefusal("link_failed"),
        LinkRefusal(MISSING_RESULT),
    )
    assert len(cache) == 0

    calls: list[tuple[str, ...]] = []

    async def ok(urls: tuple[str, ...]) -> Mapping[str, Any]:
        calls.append(urls)
        return {url: f"https://partner.example/{n}" for n, url in enumerate(urls)}

    _many(cache, [src(9)], ok)
    assert calls == [(src(9),)]  # the poisoned value was never stored


@pytest.mark.parametrize("answer", [None, [], "https://partner.example/x", 42])
def test_a_create_batch_answer_that_is_not_a_mapping_stores_nothing(answer: Any) -> None:
    cache = _cache()

    async def create(urls: tuple[str, ...]) -> Any:
        return answer

    assert _many(cache, [src(1)], create) == (LinkRefusal(MISSING_RESULT),)
    assert len(cache) == 0


def test_cached_links_expire_and_the_cache_stays_bounded() -> None:
    clock = Clock()
    cache = _cache(clock, ttl=60.0, max_entries=3)
    calls: list[tuple[str, ...]] = []

    async def create(urls: tuple[str, ...]) -> Mapping[str, Any]:
        calls.append(urls)
        return {url: "https://partner.example/" + url[-11:] for url in urls}

    _many(cache, [src(n) for n in range(5)], create)
    assert len(cache) <= 3
    _many(cache, [src(4)], create)
    assert len(calls) == 1  # still cached
    clock.now += 61
    _many(cache, [src(4)], create)
    assert len(calls) == 2  # expired: created again


def test_one_failing_request_stops_the_later_requests_of_the_same_cache_call() -> None:
    """The cache cuts a call of 15 keys into 10 + 5; the first request fails: the second is
    never sent, every key gets the error, nothing is stored or left in flight. (A service
    call is one request at most; the cache keeps this rule.)"""
    cache = _cache()
    calls: list[tuple[str, ...]] = []

    async def create(urls: tuple[str, ...]) -> Mapping[str, Any]:
        calls.append(urls)
        raise ProviderError("travelpayouts_links", "test_failure")

    with pytest.raises(ProviderError):
        _many(cache, [src(n) for n in range(15)], create)
    assert [len(c) for c in calls] == [10]
    assert len(cache) == 0 and cache.in_flight == 0


def test_a_cache_call_of_fifteen_is_two_requests_of_ten_and_five() -> None:
    cache = _cache()
    calls: list[tuple[str, ...]] = []

    async def create(urls: tuple[str, ...]) -> Mapping[str, Any]:
        calls.append(urls)
        return {url: "https://partner.example/" + url[-11:] for url in urls}

    _many(cache, [src(n) for n in range(15)], create)
    assert [len(c) for c in calls] == [10, 5] and len(cache) == 15


# --- 7. one service call is at most one request ---------------------------------------------


class CountingBudget:
    def __init__(self) -> None:
        self.acquired = 0

    async def acquire(self, marker: int) -> None:
        self.acquired += 1

    async def pause(self, marker: int, retry_after: object) -> int:
        return 60


@pytest.mark.parametrize("count", [11, 50, 1000])
def test_no_service_call_can_take_more_than_one_slot(count: int) -> None:
    posts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(1)
        return httpx.Response(500)

    client = PartnerLinksClient(
        SecretStr(TOKEN),
        trs=TRS,
        marker=MARKER,
        source_hosts=SOURCES,
        partner_hosts=PARTNERS,
        transport=httpx.MockTransport(handler),
    )
    budget = CountingBudget()
    service = PartnerLinksService(client, budget, _cache())
    urls = [f"https://{SOURCE_HOST}/search/ZRH0101PAR{n % 9 + 1}" for n in range(9)]
    urls += [src(n) for n in range(count)]
    with pytest.raises(PartnerLinkError, match="too_many_links"):
        asyncio.run(service.get_links(urls, sub_id=SUB_ID))
    assert posts == [] and budget.acquired == 0


# --- 8. the answer forms of the API ------------------------------
# trs, marker and URLs are this file's test values.


def _documented(links: list[dict[str, object]]) -> dict[str, object]:
    return {
        "result": {"trs": TRS, "marker": int(MARKER), "shorten": False, "links": links},
        "code": "success",
        "status": 200,
    }


def test_the_documented_success_shape_gives_the_link_as_returned() -> None:
    partner = "https://partner.example/kn3kv29H?erid=2VtzqwiKLkx"
    answer = _documented([{"url": src(1), "code": "success", "partner_url": partner}])
    (outcome,) = _create(_client(answer), [src(1)])
    assert outcome == CreatedLink(src(1), partner)  # used exactly as the API returned it


@pytest.mark.parametrize(
    "message", ["can't create partner link", "trs is not subscribed for brand"]
)
def test_a_documented_per_link_failure_in_an_http_200_is_a_failed_link(message: str) -> None:
    failed = {"url": src(1), "code": "failed", "message": message, "partner_url": ""}
    good = {"url": src(2), "code": "success", "partner_url": "https://partner.example/b"}
    outcomes = _create(_client(_documented([failed, good])), [src(1), src(2)])
    assert outcomes[0] == FailedLink(src(1), LINK_FAILED)
    assert message not in repr(outcomes[0])  # the provider's text is never passed on
    assert isinstance(outcomes[1], CreatedLink)


@pytest.mark.parametrize("error", ["invalid traffic source", "incorrect marker in the request"])
def test_a_documented_request_error_never_yields_a_link(error: str) -> None:
    body = {"code": "incorrect_request_body", "error": error, "status": 400}
    with pytest.raises(LinksUnexpectedStatus) as caught:  # HTTP 400
        _create(_client(body, status=400), [src(1)])
    assert caught.value.reason == "http_400" and error not in str(caught.value)
    with pytest.raises(LinksInvalidStructure) as caught_200:  # same body, if sent with 200
        _create(_client(body), [src(1)])
    assert caught_200.value.reason == "batch_not_success"


def test_a_documented_invalid_token_is_an_auth_error() -> None:
    with pytest.raises(LinksAuthError):
        _create(_client(b"", status=401), [src(1)])


def test_the_documented_short_link_answer_is_refused_for_a_full_link_request() -> None:
    """The answer has ``shorten: true`` and a ``*.tp.st`` link."""
    answer = _documented(
        [{"url": src(1), "code": "success", "partner_url": "https://yesim.tp.st/kn3kv29H"}]
    )
    answer["result"]["shorten"] = True  # type: ignore[index]
    with pytest.raises(LinksInvalidStructure):
        _create(_client(answer), [src(1)])
    answer["result"]["shorten"] = False  # type: ignore[index]
    (outcome,) = _create(_client(answer), [src(1)])
    assert isinstance(outcome, FailedLink)  # tp.st is never an acceptable partner_url


# --- 9. the one request of a single search ------------------------

SEARCH_DAY = date(2027, 1, 18)  # the date is an explicit parameter; this is a test value


def _single_url() -> str:
    request = SearchRequest(
        origin="ZRH", destination="PAR", depart=SEARCH_DAY, cabin=SearchCabin.ECONOMY, adults=1
    )
    return search_url(request, today=TODAY, host=SOURCE_HOST, allowed_hosts=SOURCES)


def test_the_single_url_is_the_documented_template_with_one_adult() -> None:
    assert _single_url() == "https://www.aviasales.com/search/ZRH1801PAR1"
    request = SearchRequest(origin="ZRH", destination="PAR", depart=SEARCH_DAY)
    with pytest.raises(SearchUrlError, match="host_not_approved"):  # production lists: empty
        search_url(request, today=TODAY, host=SOURCE_HOST)


def _counting_client(reply: Any) -> tuple[PartnerLinksClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return reply(request)

    client = PartnerLinksClient(
        SecretStr(TOKEN),
        trs=TRS,
        marker=MARKER,
        source_hosts=SOURCES,
        partner_hosts=frozenset(),  # as in production: no partner host approved
        transport=httpx.MockTransport(handler),
    )
    return client, seen


def _timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


def _answer(entry: dict[str, object]) -> Any:
    return lambda request: httpx.Response(200, json=_documented([{"url": _single_url(), **entry}]))


PLAN_REPLIES: dict[str, Any] = {
    "429": lambda r: httpx.Response(429, headers={"Retry-After": "1"}),
    "500": lambda r: httpx.Response(500),
    "503": lambda r: httpx.Response(503),
    "302": lambda r: httpx.Response(302, headers={"Location": "https://partner.example/x"}),
    "400": lambda r: httpx.Response(400, json={"code": "incorrect_request_body", "status": 400}),
    "401": lambda r: httpx.Response(401),
    "403": lambda r: httpx.Response(403),
    "timeout": _timeout,
    "bad_json": lambda r: httpx.Response(200, content=b"{not json"),
    "unknown_shape": lambda r: httpx.Response(200, json={"code": "success", "data": []}),
    "link_failed": _answer({"code": "failed", "message": "x", "partner_url": ""}),
    "host_not_approved": _answer({"code": "success", "partner_url": "https://partner.example/a"}),
    "short_link": _answer({"code": "success", "partner_url": "https://aviasales.tp.st/a"}),
    "avs_io": _answer({"code": "success", "partner_url": "https://avs.io/a"}),
}


@pytest.mark.parametrize("case", sorted(PLAN_REPLIES))
def test_the_plan_request_is_one_post_and_never_repeated_or_redirected(case: str) -> None:
    client, seen = _counting_client(PLAN_REPLIES[case])
    try:
        outcomes = _create(client, [_single_url()])
    except ProviderError:
        outcomes = None
    assert len(seen) == 1  # one POST, whatever the answer: no retry, no redirect followed
    (request,) = seen
    assert request.method == "POST"
    assert str(request.url) == "https://api.travelpayouts.com/links/v1/create"
    body = request.read()
    assert b'"shorten":false' in body and b'"sub_id":"telegram_miniapp"' in body
    assert body.count(b'"url"') == 1
    if outcomes is not None:  # an answer was read: no link is accepted without an approved host
        (outcome,) = outcomes
        assert isinstance(outcome, FailedLink)
