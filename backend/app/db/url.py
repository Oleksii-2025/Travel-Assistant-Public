"""Parsing of ``DATABASE_URL`` into a SQLAlchemy URL for the psycopg 3 driver.

Accepted schemes: ``postgresql://``, ``postgres://`` and ``postgresql+psycopg://``.
Any other driver or database is rejected. Error messages never contain the URL,
because it usually carries a password.
"""

from __future__ import annotations

from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

DRIVER_NAME = "postgresql+psycopg"
_ACCEPTED_SCHEMES = frozenset({"postgresql", "postgres", DRIVER_NAME})


class DatabaseURLError(ValueError):
    """Raised for an unusable DATABASE_URL. The message never includes the URL."""


def to_sqlalchemy_url(raw_url: str) -> URL:
    """Return a ``postgresql+psycopg`` URL; raise ``DatabaseURLError`` otherwise."""
    try:
        url = make_url(raw_url.strip())
    except (ArgumentError, ValueError):
        # "from None": the original exception text may contain the URL.
        raise DatabaseURLError("DATABASE_URL is not a valid URL") from None
    if url.drivername not in _ACCEPTED_SCHEMES:
        raise DatabaseURLError(
            "DATABASE_URL must use the postgresql:// or postgresql+psycopg:// scheme"
        )
    if not url.database:
        raise DatabaseURLError("DATABASE_URL must name a database")
    return url.set(drivername=DRIVER_NAME)
