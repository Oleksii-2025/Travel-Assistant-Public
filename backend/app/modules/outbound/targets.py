"""Which URLs ``/out`` may redirect to.

The allowlist is a set of exact host names kept in code, never in settings: adding a host
is a reviewed code change. It holds only hosts confirmed by a project decision: ``www.sbb.ch``,
``www.aviasales.com`` (2026-12-23, the plain search link) and
``tp.media`` (2026-12-24, the website's partner links as the Links API returns them; it
redirects further, so only such a link may be signed). No link format of any seller is assumed.

A target is accepted only in one canonical spelling, so the URL that is signed, checked
and sent in ``Location`` is byte-for-byte the same string:

* at most ``MAX_TARGET_LENGTH`` characters, only RFC 3986 characters (unreserved,
  reserved and ``%`` followed by two hex digits): no spaces, control characters,
  backslashes, quotes or non-ASCII (an internationalised host can only be written as
  ``xn--`` and is then simply not on the list);
* starts with ``https://``, lower case;
* the authority is exactly one allowlisted host: no user info (``@``), no port (also no
  ``:443``), no trailing dot, no upper case, no IP address, no look-alike or sub-domain.

Path, query and fragment are not interpreted: they belong to the seller's link format,
which is defined elsewhere once it is confirmed.
"""

from __future__ import annotations

import re
from typing import Final
from urllib.parse import urlsplit

ALLOWED_HOSTS: Final[frozenset[str]] = frozenset({"www.sbb.ch", "www.aviasales.com", "tp.media"})

MAX_TARGET_LENGTH: Final = 2048

# RFC 3986: unreserved / reserved characters, and percent-encoded octets.
_URI_TEXT: Final = re.compile(r"(?:[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=]|%[0-9A-Fa-f]{2})+")


def is_allowed_target(url: object, allowed_hosts: frozenset[str] = ALLOWED_HOSTS) -> bool:
    """``True`` only for a canonical ``https`` URL on one of ``allowed_hosts``."""
    if not isinstance(url, str) or not 0 < len(url) <= MAX_TARGET_LENGTH:
        return False
    if not url.startswith("https://") or _URI_TEXT.fullmatch(url) is None:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    # Exact authority: rejects "user@host", "host:443", "host.", "HOST", "[::1]", etc.
    return parts.scheme == "https" and parts.netloc in allowed_hosts
