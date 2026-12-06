"""``PlacesPort`` for the bot, backed by the real ``PlacesService``.

The search dialog keeps its contract (``swiss_airports`` / ``find`` / ``get`` returning
``PlaceOption``): this adapter only translates. ``PlaceOption.name`` is the localized
name without the code; the dialog adds the code itself (``keyboards.place_label``:
``"Name (IATA)"``, the same format as ``LocalizedPlace.display_name``).
"""

from __future__ import annotations

from collections.abc import Sequence

from app.bot.services import PlaceOption
from app.modules.places import LocalizedPlace, PlacesService


class PlacesAdapter:
    """Implements ``app.bot.services.PlacesPort``."""

    def __init__(self, service: PlacesService) -> None:
        self._service = service

    def swiss_airports(self, language: str) -> Sequence[PlaceOption]:
        return [_option(place) for place in self._service.swiss_airports(language)]

    def find(self, query: str, language: str) -> Sequence[PlaceOption]:
        return [_option(place) for place in self._service.find(query, language)]

    def get(self, code: str, language: str) -> PlaceOption | None:
        place = self._service.get(code, language)
        return _option(place) if place is not None else None


def _option(place: LocalizedPlace) -> PlaceOption:
    return PlaceOption(code=place.code, name=place.name)
