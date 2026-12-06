"""``python -m app.modules.places``: check that the places catalog loads (no network).

Uses the same resolution as the bot: ``PLACES_CATALOG_PATH`` if set (the Docker image
sets it), else the repository's ``data/places/places.json``. Prints a one-line summary.
Exit codes: 0 the catalog is usable, 2 it is missing or invalid (the reason is printed),
the same code the bot uses for this case. The Dockerfile runs it at build time, so an
image without a valid catalog is never built.
"""

from __future__ import annotations

import sys

from app.core.config import ConfigurationError, get_settings
from app.modules.places.catalog import DEFAULT_CATALOG_PATH, CatalogError
from app.modules.places.service import PlacesService

EXIT_OK = 0
EXIT_CONFIG = 2


def main() -> int:
    try:
        path = get_settings().places_catalog_path
        service = PlacesService.from_file(path)
    except ConfigurationError as exc:
        print(f"Configuration error: {exc}.", file=sys.stderr)
        return EXIT_CONFIG
    except CatalogError as exc:
        print(f"Places catalog error: {exc}.", file=sys.stderr)
        return EXIT_CONFIG
    catalog = service.catalog
    swiss = ", ".join(p.code for p in service.swiss_airports("en"))
    print(
        f"places catalog ok: {path or DEFAULT_CATALOG_PATH} "
        f"(as_of {catalog.as_of}, {len(catalog.places)} places, Swiss airports {swiss})"
    )
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
