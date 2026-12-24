"""The exact-host allowlist of ``/out`` and the canonical target check."""

from __future__ import annotations

import pytest

from app.modules.outbound.targets import ALLOWED_HOSTS, MAX_TARGET_LENGTH, is_allowed_target


def test_allowlist_holds_only_the_confirmed_hosts() -> None:
    # Project decisions: www.sbb.ch, www.aviasales.com (the
    # plain search link), tp.media (the website's partner links);
    # no other (unconfirmed) domain.
    assert frozenset({"www.sbb.ch", "www.aviasales.com", "tp.media"}) == ALLOWED_HOSTS


@pytest.mark.parametrize(
    "url",
    [
        "https://www.sbb.ch",
        "https://www.sbb.ch/",
        "https://www.sbb.ch/en",
        "https://www.sbb.ch/path?a=1&b=two#fragment",
        "https://www.sbb.ch/a%20b?q=%7B%22x%22%3A1%7D",
        "https://www.sbb.ch/a-b_c.d~e/!$&'()*+,;=:@[]",
    ],
)
def test_canonical_https_urls_on_the_allowlisted_host_are_accepted(url: str) -> None:
    assert is_allowed_target(url)


def test_the_maximum_length_is_inclusive() -> None:
    prefix = "https://www.sbb.ch/"
    longest = prefix + "a" * (MAX_TARGET_LENGTH - len(prefix))

    assert len(longest) == MAX_TARGET_LENGTH == 2048
    assert is_allowed_target(longest)
    assert not is_allowed_target(longest + "a")


@pytest.mark.parametrize(
    "url",
    [
        # Scheme
        "http://www.sbb.ch/",
        "HTTPS://www.sbb.ch/",
        "Https://www.sbb.ch/",
        "ftp://www.sbb.ch/",
        "javascript:alert(1)",
        "data:text/html,hello",
        "//www.sbb.ch/",
        "www.sbb.ch/",
        "/out",
        "https:/www.sbb.ch/",
        "https:www.sbb.ch/",
        "https://",
        "",
        # Host spelling: case, trailing dot, port, user info
        "https://WWW.SBB.CH/",
        "https://www.SBB.ch/",
        "https://www.sbb.ch./",
        "https://www.sbb.ch:443/",
        "https://www.sbb.ch:8443/",
        "https://www.sbb.ch:/",
        "https://user@www.sbb.ch/",
        "https://user:password@www.sbb.ch/",
        "https://@www.sbb.ch/",
        # Other hosts: look-alikes, parents, sub-domains, IPs, IDN
        "https://sbb.ch/",
        "https://shop.sbb.ch/",
        "https://www.sbb.com/",
        "https://www.sbb.ch.evil.example/",
        "https://evilwww.sbb.ch/",
        "https://www-sbb.ch/",
        "https://evil.example/www.sbb.ch",
        "https://evil.example/?u=https://www.sbb.ch/",
        "https://evil.example#https://www.sbb.ch/",
        "https://127.0.0.1/",
        "https://2130706433/",
        "https://[::1]/",
        "https://xn--ww-sbb-k6a.ch/",
        "https://wwŵ.sbb.ch/",
        "https://www.sbb.ch。evil.example/",
        # Allowlist bypass through user info or separators
        "https://www.sbb.ch@evil.example/",
        "https://www.sbb.ch:443@evil.example/",
        "https://www.sbb.ch%40evil.example/",
        "https://www.sbb.ch%2F@evil.example/",
        "https://evil.example\\@www.sbb.ch/",
        "https://www.sbb.ch\\@evil.example/",
        "https:\\\\www.sbb.ch/",
        "https://www.sbb.ch\\.evil.example/",
        # Characters that are not RFC 3986 text
        "https://www.sbb.ch/ path",
        " https://www.sbb.ch/",
        "https://www.sbb.ch/\t",
        "https://www.s\tbb.ch/",
        "https://www.sbb.ch/\r\nSet-Cookie: a=b",
        "https://www.sbb.ch/\x00",
        "https://www.sbb.ch/\x7f",
        'https://www.sbb.ch/"',
        "https://www.sbb.ch/<script>",
        "https://www.sbb.ch/{x}",
        "https://www.sbb.ch/a|b",
        "https://www.sbb.ch/a^b",
        "https://www.sbb.ch/`",
        "https://www.sbb.ch/é",
        # Broken percent-encoding
        "https://www.sbb.ch/%",
        "https://www.sbb.ch/%2",
        "https://www.sbb.ch/%zz",
    ],
)
def test_everything_else_is_refused(url: str) -> None:
    assert not is_allowed_target(url)


@pytest.mark.parametrize("value", [None, 42, b"https://www.sbb.ch/", ["https://www.sbb.ch/"]])
def test_non_strings_are_refused(value: object) -> None:
    assert not is_allowed_target(value)


def test_a_custom_allowlist_is_still_exact() -> None:
    hosts = frozenset({"example.org"})

    assert is_allowed_target("https://example.org/x", hosts)
    assert not is_allowed_target("https://www.sbb.ch/", hosts)
    assert not is_allowed_target("https://www.example.org/", hosts)
