"""Places: the local catalog of airports and cities, from ``places.json``."""

from app.modules.places.catalog import (
    DEFAULT_CATALOG_PATH,
    Catalog,
    CatalogError,
    load_catalog,
    parse_catalog,
)
from app.modules.places.models import LocalizedPlace, Place, PlaceKind, SwissTier
from app.modules.places.search_text import normalize
from app.modules.places.service import PlacesService, localize

__all__ = [
    "DEFAULT_CATALOG_PATH",
    "Catalog",
    "CatalogError",
    "LocalizedPlace",
    "Place",
    "PlaceKind",
    "PlacesService",
    "SwissTier",
    "load_catalog",
    "localize",
    "normalize",
    "parse_catalog",
]
