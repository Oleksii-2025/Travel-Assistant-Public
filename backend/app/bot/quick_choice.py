"""Quick choice of cities on the search dialog's place step.

A short, fixed list of city entries of the places catalog, offered as buttons in
addition to typing any city or airport. It is NOT a popularity ranking: there are no
popularity data; the label is a neutral "Quick choice". Names come from the places
service (no translations here); a chosen city goes through ``PlacesPort.get`` and the
dialog's usual acceptance, like a city chosen from the search results.

MOW and BUE (also city entries of the catalog) are not included for now.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from app.bot.services import PlaceOption, PlacesPort
from app.modules.places import PlaceKind, PlacesService

QUICK_CHOICE_CODES: Final = ("LON", "PAR", "MIL", "TYO", "CHI", "WAS", "YTO", "SAO")


def check_quick_choice(service: PlacesService, codes: Sequence[str] | None = None) -> list[str]:
    """Problems of the list against the catalog (empty if none): every code must be an
    available city entry of the catalog, listed once. Run at bot start-up."""
    codes = QUICK_CHOICE_CODES if codes is None else codes
    problems: list[str] = []
    if len(set(codes)) != len(codes):
        problems.append("quick choice lists a code twice")
    for code in codes:
        place = service.catalog.by_code.get(code)
        if place is None:
            problems.append(f"quick choice code {code} is not in the places catalog")
        elif place.kind is not PlaceKind.CITY:
            problems.append(f"quick choice code {code} is not a city")
        elif not place.is_available:
            problems.append(f"quick choice code {code} is not offered")
    return problems


def quick_choice_options(
    places: PlacesPort, language: str, codes: Sequence[str] | None = None
) -> list[PlaceOption]:
    """The quick-choice cities as the places service names them in ``language``; a code
    the service does not know (any more) is left out, never guessed."""
    options = []
    for code in QUICK_CHOICE_CODES if codes is None else codes:
        place = places.get(code, language)
        if place is not None and place.code == code:
            options.append(place)
    return options
