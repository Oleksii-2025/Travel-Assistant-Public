"""Keyboard builders. Texts come from the Translator; callback data from ``callbacks``.

Language picker, main menu, settings and "back" keyboards. The
Mini App button in the main menu (only with ``MINIAPP_URL``). Privacy and
data deletion in settings, deletion confirmation. The search button in
the main menu (only when the search dialog can work) and the dialog's keyboards.
"""

from __future__ import annotations

import calendar
from collections.abc import Sequence
from datetime import date

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from app.bot import callbacks
from app.bot.services import PlaceOption, TranslatorPort
from app.modules.i18n.languages import SUPPORTED_LANGUAGES

ButtonSpec = tuple[str, str, str]  # (label, callback namespace, callback value)

CURRENT_MARK = "✓ "
_LANGUAGE_ROWS: tuple[tuple[str, ...], ...] = (
    SUPPORTED_LANGUAGES[:3],
    SUPPORTED_LANGUAGES[3:],
)


def inline_keyboard(rows: Sequence[Sequence[ButtonSpec]]) -> InlineKeyboardMarkup:
    """Inline keyboard whose callback data is always valid ``callbacks`` data."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(label, callback_data=callbacks.encode(namespace, value))
                for label, namespace, value in row
            ]
            for row in rows
        ]
    )


def language_keyboard(translator: TranslatorPort, current: str | None) -> InlineKeyboardMarkup:
    """Native language names (same in every locale); the current one is marked."""
    rows = [
        [
            (
                (CURRENT_MARK if code == current else "")
                + translator.t(f"language.name.{code}", current),
                callbacks.LANGUAGE,
                code,
            )
            for code in row
        ]
        for row in _LANGUAGE_ROWS
    ]
    return inline_keyboard(rows)


def main_menu_keyboard(
    translator: TranslatorPort,
    language: str,
    miniapp_url: str | None = None,
    *,
    search: bool = False,
) -> InlineKeyboardMarkup:
    """[Open Travel Assistant], [Search], Settings, Help.

    The Mini App button (``web_app``, which passes ``initData`` to the app) is shown
    only when ``miniapp_url`` is set — ``Settings.miniapp_url``, already validated
    at start-up (https, host, no credentials, query or fragment). The search button
    only when the search dialog can work, i.e. the ``places`` service is there.
    """
    search_, settings, help_ = inline_keyboard(
        [
            [(translator.t("menu.search", language), callbacks.SEARCH, callbacks.SEARCH_START)],
            [(translator.t("menu.settings", language), callbacks.MENU, callbacks.MENU_SETTINGS)],
            [(translator.t("menu.help", language), callbacks.MENU, callbacks.MENU_HELP)],
        ]
    ).inline_keyboard
    rows = [[_open_app_button(translator, language, miniapp_url)]] if miniapp_url else []
    if search:
        rows.append(list(search_))
    rows += [list(settings), list(help_)]
    return InlineKeyboardMarkup(rows)


def _open_app_button(translator: TranslatorPort, language: str, url: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        translator.t("menu.open_miniapp", language), web_app=WebAppInfo(url)
    )


def open_app_keyboard(
    translator: TranslatorPort, language: str, miniapp_url: str
) -> InlineKeyboardMarkup:
    """The one button under the greeting of ``/start``."""
    return InlineKeyboardMarkup([[_open_app_button(translator, language, miniapp_url)]])


def without_web_app(markup: InlineKeyboardMarkup) -> InlineKeyboardMarkup | None:
    """The same keyboard without its Web App buttons, or ``None`` if it has none."""
    if not any(button.web_app for row in markup.inline_keyboard for button in row):
        return None
    rows = [[b for b in row if b.web_app is None] for row in markup.inline_keyboard]
    return InlineKeyboardMarkup([row for row in rows if row])


def settings_keyboard(translator: TranslatorPort, language: str) -> InlineKeyboardMarkup:
    """Change language, Privacy, Delete my data, Back.

    Home airport and notifications are shown read-only in the settings text: editing
    the airport needs the ``places`` service; notification consent is shown only.
    """
    t = translator.t
    return inline_keyboard(
        [
            [(t("settings.change_language", language), callbacks.MENU, callbacks.MENU_LANGUAGE)],
            [(t("privacy.button", language), callbacks.MENU, callbacks.MENU_PRIVACY)],
            [(t("deletedata.button", language), callbacks.DELETE, callbacks.DELETE_ASK)],
            [(t("menu.back", language), callbacks.MENU, callbacks.MENU_MAIN)],
        ]
    )


def delete_confirm_keyboard(
    translator: TranslatorPort, language: str, nonce: str
) -> InlineKeyboardMarkup:
    """Confirm (carries only a one-time random nonce, see ``deletion_requests``) and Cancel."""
    t = translator.t
    confirm = f"{callbacks.DELETE_CONFIRM}.{nonce}"
    return inline_keyboard(
        [
            [(t("deletedata.confirm", language), callbacks.DELETE, confirm)],
            [(t("deletedata.cancel", language), callbacks.DELETE, callbacks.DELETE_CANCEL)],
        ]
    )


def back_to_menu_keyboard(translator: TranslatorPort, language: str) -> InlineKeyboardMarkup:
    return inline_keyboard(
        [[(translator.t("menu.back", language), callbacks.MENU, callbacks.MENU_MAIN)]]
    )


# --- search dialog -----------------------------------------------------------------


def with_search_version(markup: InlineKeyboardMarkup, version: str) -> InlineKeyboardMarkup:
    """The same keyboard with ``version`` on every search-dialog button.

    ``search:<value>`` becomes ``search:<value>-<version>`` (see ``callbacks``); other
    buttons (none in the dialog's keyboards today) are left as they are.
    """
    rows = []
    for row in markup.inline_keyboard:
        new_row = []
        for button in row:
            data = callbacks.decode(button.callback_data)
            if data is not None and data.namespace == callbacks.SEARCH:
                value = callbacks.with_version(data.value, version)
                button = InlineKeyboardButton(
                    button.text, callback_data=callbacks.encode(callbacks.SEARCH, value)
                )
            new_row.append(button)
        rows.append(new_row)
    return InlineKeyboardMarkup(rows)


def place_label(place: PlaceOption) -> str:
    """``Name (CODE)``: the name as localized by ``places``; same format in every language."""
    return f"{place.name} ({place.code})"


def _search_nav_row(translator: TranslatorPort, language: str, back: bool) -> list[ButtonSpec]:
    """[Back] Cancel — Back only where there is a step to go back to."""
    row: list[ButtonSpec] = []
    if back:
        row.append((translator.t("search.back", language), callbacks.SEARCH, callbacks.SEARCH_BACK))
    row.append((translator.t("search.cancel", language), callbacks.SEARCH, callbacks.SEARCH_CANCEL))
    return row


def _marked(label: str, selected: bool) -> str:
    return f"{CURRENT_MARK}{label}" if selected else label


def search_cancel_keyboard(
    translator: TranslatorPort, language: str, *, back: bool = False, keep: str | None = None
) -> InlineKeyboardMarkup:
    """A typed step: [Keep: <value already entered>], then [Back] Cancel."""
    rows: list[list[ButtonSpec]] = []
    if keep is not None:
        label = translator.t("search.keep", language, value=keep)
        rows.append([(label, callbacks.SEARCH, callbacks.SEARCH_KEEP)])
    rows.append(_search_nav_row(translator, language, back))
    return inline_keyboard(rows)


def search_place_keyboard(
    translator: TranslatorPort,
    language: str,
    *,
    quick: Sequence[PlaceOption] = (),
    current: str | None = None,
    keep: str | None = None,
    back: bool = True,
) -> InlineKeyboardMarkup:
    """The place step: quick-choice cities two per row and "Other city or airport"
    (only when ``quick`` is given), then [Keep: <place>], then [Back] Cancel.

    Typing a name or code works in any case; the cities are no complete list.
    """
    rows: list[list[ButtonSpec]] = []
    buttons: list[ButtonSpec] = [
        (
            _marked(place_label(place), place.code == current),
            callbacks.SEARCH,
            f"{callbacks.SEARCH_QUICK}.{place.code}",
        )
        for place in quick
    ]
    rows.extend(buttons[i : i + 2] for i in range(0, len(buttons), 2))
    if buttons:
        label = translator.t("search.other_place", language)
        rows.append([(label, callbacks.SEARCH, callbacks.SEARCH_OTHER_PLACE)])
    if keep is not None:
        label = translator.t("search.keep", language, value=keep)
        rows.append([(label, callbacks.SEARCH, callbacks.SEARCH_KEEP)])
    rows.append(_search_nav_row(translator, language, back))
    return inline_keyboard(rows)


CALENDAR_PREVIOUS = "‹"
CALENDAR_NEXT = "›"
CALENDAR_EMPTY = " "  # a cell outside the month
CALENDAR_UNAVAILABLE = "·"  # a day before the earliest allowed date


def search_calendar_keyboard(
    translator: TranslatorPort,
    language: str,
    *,
    month: date,
    earliest: date,
    selected: date | None = None,
    back: bool = True,
    keep: str | None = None,
) -> InlineKeyboardMarkup:
    """A month calendar (weeks start on Monday) for a date step.

    Rows: ‹ Month Year › / weekdays / weeks / [Keep: <date>] / [Back] Cancel.
    Days before ``earliest`` show ``·`` and, like titles and empty cells, are inert
    (``search:nop``); ``selected`` is marked. ‹ is shown only if the previous month still
    has an allowed day; there is no upper limit.
    """
    t = translator.t
    first = month.replace(day=1)
    months = t("calendar.months", language).split()
    weekdays = t("calendar.weekdays", language).split()
    nop = (callbacks.SEARCH, callbacks.SEARCH_NOOP)

    previous = _shift_month(first, -1)
    following = _shift_month(first, 1)
    # No ‹ into a month whose days have all passed (before the earliest allowed day).
    header: list[ButtonSpec] = [
        (CALENDAR_PREVIOUS, callbacks.SEARCH, f"{callbacks.SEARCH_MONTH}.{previous:%Y%m}")
        if previous is not None and first > earliest.replace(day=1)
        else (CALENDAR_EMPTY, *nop),
        (f"{_capitalized(months[first.month - 1])} {first.year}", *nop),
        (CALENDAR_NEXT, callbacks.SEARCH, f"{callbacks.SEARCH_MONTH}.{following:%Y%m}")
        if following is not None
        else (CALENDAR_EMPTY, *nop),
    ]
    rows: list[list[ButtonSpec]] = [header, [(day, *nop) for day in weekdays]]
    for week in calendar.Calendar(firstweekday=calendar.MONDAY).monthdayscalendar(
        first.year, first.month
    ):
        row: list[ButtonSpec] = []
        for number in week:
            if number == 0:
                row.append((CALENDAR_EMPTY, *nop))
                continue
            day = first.replace(day=number)
            if day < earliest:
                row.append((CALENDAR_UNAVAILABLE, *nop))
                continue
            label = _marked(str(number), day == selected).replace(" ", "")
            row.append((label, callbacks.SEARCH, f"{callbacks.SEARCH_DAY}.{day:%Y%m%d}"))
        rows.append(row)
    if keep is not None:
        label = translator.t("search.keep", language, value=keep)
        rows.append([(label, callbacks.SEARCH, callbacks.SEARCH_KEEP)])
    rows.append(_search_nav_row(translator, language, back))
    return inline_keyboard(rows)


def _capitalized(word: str) -> str:
    """Title case for the calendar header ("janvier" -> "Janvier"); the locales keep the
    language's own spelling (French and Italian month names are lower case)."""
    return word[:1].upper() + word[1:]


def _shift_month(first: date, months: int) -> date | None:
    """The first day of the month ``months`` away, or ``None`` outside ``date``'s range."""
    index = first.year * 12 + first.month - 1 + months
    year, month = divmod(index, 12)
    if not date.min.year <= year <= date.max.year:
        return None
    return date(year, month + 1, 1)


def search_direction_keyboard(
    translator: TranslatorPort,
    language: str,
    *,
    current: bool | None = None,
    back: bool = False,
) -> InlineKeyboardMarkup:
    """From / to Switzerland (the current choice marked), then [Back] Cancel."""
    t = translator.t
    return inline_keyboard(
        [
            [
                (
                    _marked(t("search.direction_from_switzerland", language), current is True),
                    callbacks.SEARCH,
                    callbacks.SEARCH_FROM_CH,
                ),
                (
                    _marked(t("search.direction_to_switzerland", language), current is False),
                    callbacks.SEARCH,
                    callbacks.SEARCH_TO_CH,
                ),
            ],
            _search_nav_row(translator, language, back),
        ]
    )


def search_places_keyboard(
    translator: TranslatorPort,
    language: str,
    namespace_value: str,
    places: Sequence[PlaceOption],
    *,
    current: str | None = None,
    back: bool = False,
) -> InlineKeyboardMarkup:
    """One button per place (``search:<ap|pl>.<code>``, the current one marked), then
    [Back] Cancel."""
    rows: list[list[ButtonSpec]] = [
        [
            (
                _marked(place_label(place), place.code == current),
                callbacks.SEARCH,
                f"{namespace_value}.{place.code}",
            )
        ]
        for place in places
    ]
    rows.append(_search_nav_row(translator, language, back))
    return inline_keyboard(rows)


def search_trip_type_keyboard(
    translator: TranslatorPort,
    language: str,
    *,
    current: bool | None = None,
    back: bool = False,
) -> InlineKeyboardMarkup:
    """One way / return (``current``: round trip or not, marked), then [Back] Cancel."""
    t = translator.t
    return inline_keyboard(
        [
            [
                (
                    _marked(t("search.one_way", language), current is False),
                    callbacks.SEARCH,
                    callbacks.SEARCH_ONE_WAY,
                ),
                (
                    _marked(t("search.round_trip", language), current is True),
                    callbacks.SEARCH,
                    callbacks.SEARCH_RETURN,
                ),
            ],
            _search_nav_row(translator, language, back),
        ]
    )


def search_summary_keyboard(
    translator: TranslatorPort,
    language: str,
    *,
    from_switzerland: bool = True,
    round_trip: bool = False,
) -> InlineKeyboardMarkup:
    """Confirm; one "change" button per field of the search (the return date only for a
    round trip); Cancel."""
    t = translator.t
    other = "search.edit_destination" if from_switzerland else "search.edit_origin"
    fields = [
        ("search.edit_direction", callbacks.EDIT_DIRECTION),
        ("search.edit_swiss_airport", callbacks.EDIT_AIRPORT),
        (other, callbacks.EDIT_PLACE),
        ("search.edit_trip_type", callbacks.EDIT_TRIP_TYPE),
        ("search.edit_departure_date", callbacks.EDIT_DEPARTURE),
    ]
    if round_trip:
        fields.append(("search.edit_return_date", callbacks.EDIT_RETURN))
    rows: list[list[ButtonSpec]] = [
        [(t("search.confirm", language), callbacks.SEARCH, callbacks.SEARCH_CONFIRM)]
    ]
    rows.extend(
        [(t(key, language), callbacks.SEARCH, f"{callbacks.SEARCH_EDIT}.{field}")]
        for key, field in fields
    )
    rows.append(_search_nav_row(translator, language, back=False))
    return inline_keyboard(rows)
