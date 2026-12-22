"""Aviasales route-search URL (``app.modules.flights.search_url``).

Pure function, no network. ``HOST`` is injected only in tests: in production
``SOURCE_HOSTS`` is empty, so no URL is built until a host is approved in the code.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from app.modules.flights.search_url import (
    MAX_DAYS_AHEAD,
    SOURCE_HOSTS,
    SearchCabin,
    SearchRequest,
    SearchUrlError,
    ddmm,
    search_params,
    search_url,
)

TODAY = date(2026, 12, 17)
HOST = "www.aviasales.com"  # test value only; not an approved host
HOSTS = frozenset({HOST})


def req(**changes: object) -> SearchRequest:
    values: dict[str, object] = {
        "origin": "ZRH",
        "destination": "PAR",
        "depart": date(2027, 2, 14),
    }
    values.update(changes)
    return SearchRequest(**values)  # type: ignore[arg-type]


def code(request: SearchRequest) -> str:
    with pytest.raises(SearchUrlError) as caught:
        search_params(request, today=TODAY)
    return str(caught.value)


def test_no_source_host_is_approved_yet() -> None:
    assert frozenset() == SOURCE_HOSTS
    with pytest.raises(SearchUrlError, match="host_not_approved"):
        search_url(req(), today=TODAY, host=HOST)


@pytest.mark.parametrize(
    ("day", "expected"),
    [(date(2027, 2, 14), "1402"), (date(2027, 1, 5), "0501"), (date(2027, 12, 31), "3112")],
)
def test_ddmm_has_two_digits_each_and_no_year(day: date, expected: str) -> None:
    assert ddmm(day) == expected


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, "ZRH1402PAR1"),
        ({"return_date": date(2027, 2, 21)}, "ZRH1402PAR21021"),
        ({"cabin": SearchCabin.BUSINESS}, "ZRH1402PARc1"),
        ({"adults": 3, "children": 2, "infants": 1}, "ZRH1402PAR321"),
        ({"adults": 2, "children": 1, "infants": 1}, "ZRH1402PAR211"),
        ({"adults": 2, "children": 1}, "ZRH1402PAR21"),
        (
            {"return_date": date(2027, 3, 2), "cabin": SearchCabin.BUSINESS, "adults": 9},
            "ZRH1402PAR0203c9",
        ),
    ],
)
def test_params_follow_the_documented_template(changes: dict[str, object], expected: str) -> None:
    assert search_params(req(**changes), today=TODAY) == expected


def test_the_url_is_the_documented_search_page_on_an_approved_host() -> None:
    url = search_url(req(), today=TODAY, host=HOST, allowed_hosts=HOSTS)
    assert url == "https://www.aviasales.com/search/ZRH1402PAR1"
    for absent in ("marker", "sub_id", "currency", "locale", "?", "#"):
        assert absent not in url


def test_another_host_is_refused_even_if_similar() -> None:
    for host in ("aviasales.com", "www.aviasales.com.", "WWW.AVIASALES.COM", "evil.com"):
        with pytest.raises(SearchUrlError, match="host_not_approved"):
            search_url(req(), today=TODAY, host=host, allowed_hosts=HOSTS)


def test_window_boundaries_today_and_364_days_ahead() -> None:
    assert search_params(req(depart=TODAY), today=TODAY) == "ZRH1712PAR1"
    last = TODAY + timedelta(days=MAX_DAYS_AHEAD)
    assert search_params(req(depart=last), today=TODAY) == f"ZRH{ddmm(last)}PAR1"


def test_365_days_ahead_is_refused_because_its_ddmm_is_todays() -> None:
    day = TODAY + timedelta(days=365)
    assert ddmm(day) == ddmm(TODAY)
    assert code(req(depart=day)) == "date_outside_window"


def test_no_ddmm_repeats_inside_the_window() -> None:
    for start in (date(2026, 12, 17), date(2027, 3, 1), date(2027, 2, 28), date(2028, 2, 29)):
        days = [ddmm(start + timedelta(days=n)) for n in range(MAX_DAYS_AHEAD + 1)]
        assert len(set(days)) == len(days)


def test_past_dates_and_a_late_return_are_refused() -> None:
    assert code(req(depart=TODAY - timedelta(days=1))) == "date_outside_window"
    late = TODAY + timedelta(days=365)
    assert code(req(return_date=late)) == "date_outside_window"


@pytest.mark.parametrize("back", [date(2027, 2, 14), date(2027, 2, 13)])
def test_return_must_be_after_departure(back: date) -> None:
    assert code(req(return_date=back)) == "return_not_after_departure"


@pytest.mark.parametrize(
    "changes",
    [
        {"origin": "zrh"},
        {"origin": "ZR"},
        {"origin": "ZRHX"},
        {"origin": "Z1H"},
        {"origin": "ZRÜ"},
        {"destination": "PA/"},
        {"destination": None},
    ],
)
def test_places_must_be_three_upper_case_letters(changes: dict[str, object]) -> None:
    assert code(req(**changes)) == "invalid_place"


def test_same_origin_and_destination_is_refused() -> None:
    assert code(req(destination="ZRH")) == "same_place"


@pytest.mark.parametrize(
    "changes",
    [
        {"adults": 0},
        {"adults": 10},
        {"children": -1},
        {"infants": 10},
        {"adults": True},
        {"adults": 1.0},
        {"children": "1"},
    ],
)
def test_passenger_counts_are_single_digits_with_an_adult(changes: dict[str, object]) -> None:
    assert code(req(**changes)) == "invalid_passengers"


@pytest.mark.parametrize(
    ("adults", "children", "infants", "block"),
    [
        (1, 0, 0, "1"),  # documented: one passenger without children and infants
        (2, 1, 0, "21"),  # documented "f21": two adults and one child
        (1, 0, 1, "101"),  # documented "w101": one adult and one infant
        (3, 2, 1, "321"),  # documented "c321"
        (2, 0, 1, "201"),
        (9, 0, 9, "909"),
    ],
)
def test_passenger_block_follows_the_documented_examples(
    adults: int, children: int, infants: int, block: str
) -> None:
    """A zero inside written, at the end not."""
    params = search_params(req(adults=adults, children=children, infants=infants), today=TODAY)
    assert params == "ZRH1402PAR" + block


@pytest.mark.parametrize("adults", range(1, 10))
def test_every_block_decodes_back_to_the_request(adults: int) -> None:
    for children in range(10):
        for infants in range(10):
            params = search_params(
                req(adults=adults, children=children, infants=infants), today=TODAY
            )
            block = params[10:]  # after the route "ZRH1402PAR"
            assert not block.endswith("0"), params
            digits = [int(d) for d in block] + [0, 0]
            assert digits[:3] == [adults, children, infants], params


def test_a_datetime_or_a_string_is_not_a_date() -> None:
    assert code(req(depart=datetime(2027, 2, 14, 10, 0))) == "invalid_date"
    assert code(req(depart="2027-02-14")) == "invalid_date"


def test_an_unknown_cabin_is_refused() -> None:
    assert code(req(cabin="first")) == "unsupported_cabin"


def test_request_is_hashable_for_cache_keys() -> None:
    assert hash(req()) == hash(req())
    assert req() != req(adults=2)
