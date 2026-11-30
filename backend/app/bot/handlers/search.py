"""The flight search dialog. Direction (from / to Switzerland) → Swiss airport → the other
place (typed, resolved by ``places``) → one way or return → date(s) → summary → confirm. How
it is wired: A ``ConversationHandler`` in its own group (``SEARCH_GROUP``), between the
private-chat guard and the handlers, which are unchanged. Every dialog step raises
``ApplicationHandlerStop(<next state>)``: the conversation moves on and the update goes no
further. Leaving the dialog (another command, a menu button) ends the conversation without*
stopping, so the same update is then handled as usual by group 0. Time-out:
``conversation_timeout`` through PTB's ``JobQueue`` (APScheduler, the ``job-queue`` extra).
The job fires after ``CONVERSATION_TIMEOUT`` without a reply, removes the draft and tells
the user, even if they never write again. Places: only through ``PlacesPort``. A code is
accepted only as returned by ``places`` — a code in a button is checked again
(``PlacesPort.get``) and must be one this dialog offered. Dates: "today" is the date in
Europe/Zurich (CET/CEST), from ``tzdata``. Dates are checked again on confirmation, in case
the day changed while the dialog was open. Logs: nothing here logs user input, names, ids or
tokens. PTB itself logs the conversation key (chat and user id) only at DEBUG, and the
``telegram`` loggers are kept at INFO or above (``application.quiet_library_loggers``).
"""

from __future__ import annotations

import re
import warnings
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Final, NoReturn
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardMarkup, Update
from telegram.ext import (
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    TypeHandler,
    filters,
)
from telegram.warnings import PTBUserWarning

from app.bot import callbacks, keyboards, search_input
from app.bot.handlers.common import (
    answer_callback,
    current_user,
    display_language,
    edit_or_reply,
    reply,
    start_again_text,
    stored_user,
)
from app.bot.handlers.menu import main_menu_markup, no_record_callback
from app.bot.services import BotServices, PlaceOption, PlacesPort, get_services, run_sync

ZURICH: Final = ZoneInfo("Europe/Zurich")
CONVERSATION_TIMEOUT: Final = timedelta(minutes=10)
DRAFT_KEY: Final = "travel_assistant.search_draft"
MAX_PLACE_CHOICES: Final = 6  # buttons offered when several places match

# Conversation states.
DIRECTION, AIRPORT, PLACE, TRIP_TYPE, DEPARTURE, RETURN, CONFIRM = range(7)
END: Final = ConversationHandler.END

_IATA: Final = re.compile(r"^[A-Z]{3}$")
_NS: Final = re.escape(callbacks.SEARCH)


def _pattern(*values: str) -> str:
    return f"^{_NS}:(?:{'|'.join(values)})$"


class _SearchButton(CallbackQueryHandler):  # type: ignore[type-arg]
    """A ``CallbackQueryHandler`` that never matches empty callback data.

    In PTB 22.8 a handler with a ``pattern`` still matches a callback query whose data
    is empty (and that is not a game): ``check_update`` returns ``True`` without trying
    the pattern. Search buttons must match their pattern, nothing else.
    """

    def check_update(self, update: object) -> bool | object | None:
        if isinstance(update, Update) and update.callback_query and not update.callback_query.data:
            return None
        return super().check_update(update)


def utc_now() -> datetime:
    """The current time (a separate function so tests can set the clock)."""
    return datetime.now(UTC)


def today_in_zurich(now: datetime | None = None) -> date:
    """The calendar date in Switzerland (CET in winter, CEST in summer)."""
    moment = now if now is not None else utc_now()
    return moment.astimezone(ZURICH).date()


@dataclass
class SearchDraft:
    """What the user has entered so far. In memory only; dropped when the dialog ends."""

    language: str
    from_switzerland: bool | None = None
    swiss_airport: PlaceOption | None = None
    other_place: PlaceOption | None = None
    offered_codes: tuple[str, ...] = field(default=())
    round_trip: bool | None = None
    departure: date | None = None
    return_date: date | None = None


# --- draft storage ---------------------------------------------------------------------


def _draft(context: ContextTypes.DEFAULT_TYPE) -> SearchDraft | None:
    data = context.user_data
    draft = data.get(DRAFT_KEY) if data is not None else None
    return draft if isinstance(draft, SearchDraft) else None


def _drop_draft(context: ContextTypes.DEFAULT_TYPE) -> SearchDraft | None:
    data = context.user_data
    draft = data.pop(DRAFT_KEY, None) if data is not None else None
    return draft if isinstance(draft, SearchDraft) else None


def _go(state: object) -> NoReturn:
    """Move the conversation to ``state`` and stop further handling of this update."""
    raise ApplicationHandlerStop(state)


# --- prompts ---------------------------------------------------------------------------


def _places(services: BotServices) -> PlacesPort:
    if services.places is None:  # pragma: no cover - the dialog never starts without it
        raise RuntimeError("places service is not configured")
    return services.places


def _route(services: BotServices, draft: SearchDraft) -> tuple[str, str]:
    swiss = keyboards.place_label(draft.swiss_airport) if draft.swiss_airport else ""
    other = keyboards.place_label(draft.other_place) if draft.other_place else ""
    return (swiss, other) if draft.from_switzerland else (other, swiss)


def _summary(services: BotServices, draft: SearchDraft) -> tuple[str, InlineKeyboardMarkup]:
    t, lang = services.translator, draft.language
    origin, destination = _route(services, draft)
    trip_type = t.t("search.round_trip" if draft.round_trip else "search.one_way", lang)
    lines = [
        t.t("search.summary_title", lang),
        "",
        t.t("search.summary_route", lang, origin=origin, destination=destination),
        t.t("search.summary_trip_type", lang, trip_type=trip_type),
    ]
    if draft.departure is not None:
        lines.append(
            t.t("search.summary_departure", lang, date=search_input.format_date(draft.departure))
        )
    if draft.round_trip and draft.return_date is not None:
        lines.append(
            t.t("search.summary_return", lang, date=search_input.format_date(draft.return_date))
        )
    return "\n".join(lines), keyboards.search_summary_keyboard(t, lang)


async def _prompt(
    services: BotServices, draft: SearchDraft, state: int
) -> tuple[str, InlineKeyboardMarkup]:
    """Question and keyboard of a step (also used to ask again)."""
    t, lang = services.translator, draft.language
    if state == DIRECTION:
        return t.t("search.direction_prompt", lang), keyboards.search_direction_keyboard(t, lang)
    if state == AIRPORT:
        airports = await _swiss_airports(services, lang)
        markup = keyboards.search_places_keyboard(t, lang, callbacks.SEARCH_AIRPORT, airports)
        return t.t("search.swiss_airport_prompt", lang), markup
    if state == PLACE:
        key = "search.destination_prompt" if draft.from_switzerland else "search.origin_prompt"
        return t.t(key, lang), keyboards.search_cancel_keyboard(t, lang)
    if state == TRIP_TYPE:
        return t.t("search.trip_type_prompt", lang), keyboards.search_trip_type_keyboard(t, lang)
    if state == DEPARTURE:
        return t.t("search.departure_date_prompt", lang), keyboards.search_cancel_keyboard(t, lang)
    if state == RETURN:
        return t.t("search.return_date_prompt", lang), keyboards.search_cancel_keyboard(t, lang)
    return _summary(services, draft)


async def _swiss_airports(services: BotServices, lang: str) -> list[PlaceOption]:
    found = await run_sync(_places(services).swiss_airports, lang)
    return [place for place in found if _IATA.match(place.code)]


async def _ask(update: Update, services: BotServices, draft: SearchDraft, state: int) -> NoReturn:
    text, markup = await _prompt(services, draft, state)
    await edit_or_reply(update, text, markup)
    _go(state)


async def _ask_again(
    update: Update, services: BotServices, draft: SearchDraft, state: int, error: str | None
) -> NoReturn:
    """Reject the input: the reason (if any) and the same question, as a new message."""
    text, markup = await _prompt(services, draft, state)
    if error is not None:
        text = f"{services.translator.t(error, draft.language)}\n\n{text}"
    message = update.effective_message
    if message is not None:
        await reply(message, text, markup)
    _go(state)


async def _end_with_menu(update: Update, services: BotServices, lang: str, text: str) -> NoReturn:
    await edit_or_reply(update, text, main_menu_markup(services, lang))
    _go(END)


def _with_miniapp_hint(services: BotServices, lang: str, key: str) -> str:
    text = services.translator.t(key, lang)
    if services.settings.miniapp_url:
        text = f"{text}\n{services.translator.t('search.open_miniapp_hint', lang)}"
    return text


# --- entry -----------------------------------------------------------------------------


async def start_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    """``/search`` or the menu button; also restarts a dialog that is already open."""
    query = update.callback_query
    _drop_draft(context)
    profile = await current_user(update, context)
    if profile is None:
        if query is not None:
            await no_record_callback(update, context)
        elif update.effective_message is not None:
            await reply(update.effective_message, start_again_text(update, context))
        _go(END)
    if query is not None:
        await answer_callback(query)
    services = get_services(context)
    lang = profile.language
    if services.places is None or not await _swiss_airports(services, lang):
        text = _with_miniapp_hint(services, lang, "search.not_available")
        await _end_with_menu(update, services, lang, text)
    draft = SearchDraft(language=lang)
    if context.user_data is not None:
        context.user_data[DRAFT_KEY] = draft
    await _ask(update, services, draft, DIRECTION)


# --- steps -----------------------------------------------------------------------------


async def choose_direction(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    draft, services, value = await _callback_step(update, context)
    draft.from_switzerland = value == callbacks.SEARCH_FROM_CH
    await _ask(update, services, draft, AIRPORT)


async def choose_airport(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    draft, services, value = await _callback_step(update, context)
    code = value.partition(".")[2]
    airports = {place.code: place for place in await _swiss_airports(services, draft.language)}
    if code not in airports:  # not (or no longer) offered by ``places``
        await _ask_again(update, services, draft, AIRPORT, search_input.UNKNOWN_PLACE)
    draft.swiss_airport = airports[code]
    draft.other_place = None
    draft.offered_codes = ()
    await _ask(update, services, draft, PLACE)


async def place_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    draft, services = _text_step(update, context)
    message = update.effective_message
    cleaned = search_input.clean_place_query(message.text if message is not None else None)
    if cleaned.query is None:
        await _ask_again(update, services, draft, PLACE, cleaned.error)
    found = await run_sync(_places(services).find, cleaned.query, draft.language)
    matches = _unique_valid(found)
    swiss_code = draft.swiss_airport.code if draft.swiss_airport else ""
    others = [p for p in matches if search_input.check_different_places(swiss_code, p.code) is None]
    if not others:
        error = search_input.SAME_PLACE if matches else search_input.UNKNOWN_PLACE
        await _ask_again(update, services, draft, PLACE, error)
    if len(others) == 1:
        await _accept_place(update, services, draft, others[0])
    choices = others[:MAX_PLACE_CHOICES]
    draft.offered_codes = tuple(place.code for place in choices)
    t, lang = services.translator, draft.language
    markup = keyboards.search_places_keyboard(t, lang, callbacks.SEARCH_PLACE, choices)
    if message is not None:
        await reply(message, t.t("search.choose_place", lang), markup)
    _go(PLACE)


async def choose_place(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    draft, services, value = await _callback_step(update, context)
    code = value.partition(".")[2]
    place = None
    if code in draft.offered_codes:
        place = await run_sync(_places(services).get, code, draft.language)
    if place is None or place.code != code:
        await _ask_again(update, services, draft, PLACE, search_input.UNKNOWN_PLACE)
    swiss_code = draft.swiss_airport.code if draft.swiss_airport else ""
    if search_input.check_different_places(swiss_code, place.code) is not None:
        await _ask_again(update, services, draft, PLACE, search_input.SAME_PLACE)
    await _accept_place(update, services, draft, place)


async def _accept_place(
    update: Update, services: BotServices, draft: SearchDraft, place: PlaceOption
) -> NoReturn:
    draft.other_place = place
    draft.offered_codes = ()
    await _ask(update, services, draft, TRIP_TYPE)


async def choose_trip_type(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    draft, services, value = await _callback_step(update, context)
    draft.round_trip = value == callbacks.SEARCH_RETURN
    draft.departure = draft.return_date = None
    await _ask(update, services, draft, DEPARTURE)


async def departure_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    draft, services = _text_step(update, context)
    message = update.effective_message
    result = search_input.parse_departure_date(
        message.text if message is not None else None, today_in_zurich()
    )
    if result.value is None:
        await _ask_again(update, services, draft, DEPARTURE, result.error)
    draft.departure = result.value
    draft.return_date = None
    await _ask(update, services, draft, RETURN if draft.round_trip else CONFIRM)


async def return_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    draft, services = _text_step(update, context)
    message = update.effective_message
    if draft.departure is None:  # pragma: no cover - RETURN is reached only after DEPARTURE
        await _ask_again(update, services, draft, DEPARTURE, None)
    result = search_input.parse_return_date(
        message.text if message is not None else None, today_in_zurich(), draft.departure
    )
    if result.value is None:
        await _ask_again(update, services, draft, RETURN, result.error)
    draft.return_date = result.value
    await _ask(update, services, draft, CONFIRM)


async def confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    draft, services, _ = await _callback_step(update, context)
    today = today_in_zurich()
    if draft.departure is None or draft.departure < today:
        draft.departure = draft.return_date = None
        await _ask_again(update, services, draft, DEPARTURE, search_input.DATE_IN_PAST)
    if draft.round_trip and (draft.return_date is None or draft.return_date < today):
        draft.return_date = None
        await _ask_again(update, services, draft, RETURN, search_input.DATE_IN_PAST)
    _drop_draft(context)
    text = _with_miniapp_hint(services, draft.language, "search.results_unavailable")
    await _end_with_menu(update, services, draft.language, text)


async def edit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    draft, services, _ = await _callback_step(update, context)
    fresh = SearchDraft(language=draft.language)
    if context.user_data is not None:
        context.user_data[DRAFT_KEY] = fresh
    await _ask(update, services, fresh, DIRECTION)


async def ask_again(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    draft, services = _text_step(update, context)
    state = _state_of(draft)
    await _ask_again(update, services, draft, state, None)


# --- leaving the dialog ----------------------------------------------------------------


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    """``/cancel`` or the Cancel button: drop everything, back to the main menu."""
    draft = _drop_draft(context)
    if update.callback_query is not None:
        await answer_callback(update.callback_query)
    services = get_services(context)
    lang = draft.language if draft else display_language(update, context, None)
    text = "\n\n".join(
        [services.translator.t("search.cancelled", lang), services.translator.t("menu.title", lang)]
    )
    await _end_with_menu(update, services, lang, text)


async def leave(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Another command or a non-search button: end the dialog quietly.

    No ``ApplicationHandlerStop``: the update then goes on to group 0 and is handled
    as it would be outside the dialog (e.g. ``/help``, ``/deletedata``, a menu button).
    """
    _drop_draft(context)
    return END


async def stale_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    """A search button of an earlier step or message: a notice, the dialog stays."""
    query = update.callback_query
    if query is not None:
        draft = _draft(context)
        lang = draft.language if draft else display_language(update, context, None)
        notice = get_services(context).translator.t("errors.unknown_action", lang)
        await answer_callback(query, notice)
    _go(None)  # keep the current state (and restart its time-out)


async def timed_out(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Run by the JobQueue when the user did not answer within ``CONVERSATION_TIMEOUT``."""
    draft = _drop_draft(context)
    if not isinstance(update, Update) or update.effective_message is None:
        return
    services = get_services(context)
    lang = draft.language if draft else display_language(update, context, None)
    minutes = int(CONVERSATION_TIMEOUT.total_seconds() // 60)
    text = services.translator.t("search.timed_out", lang, minutes=minutes)
    await reply(update.effective_message, text, main_menu_markup(services, lang))


async def cancel_outside_dialog(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/cancel`` when no search is open (group 0): nothing to cancel."""
    message = update.effective_message
    if message is None:
        return
    profile = await stored_user(update, context)
    services = get_services(context)
    lang = display_language(update, context, profile)
    text = services.translator.t("search.nothing_to_cancel", lang)
    if profile is None:
        await reply(message, text)
        return
    await reply(message, text, main_menu_markup(services, lang))


# --- helpers ---------------------------------------------------------------------------


def _state_of(draft: SearchDraft) -> int:
    if draft.from_switzerland is None:
        return DIRECTION
    if draft.swiss_airport is None:
        return AIRPORT
    if draft.other_place is None:
        return PLACE
    if draft.round_trip is None:
        return TRIP_TYPE
    if draft.departure is None:
        return DEPARTURE
    if draft.round_trip and draft.return_date is None:
        return RETURN
    return CONFIRM


def _unique_valid(found: Sequence[PlaceOption]) -> list[PlaceOption]:
    """Places from ``places`` with a well-formed code, without duplicates, in order."""
    result: list[PlaceOption] = []
    seen: set[str] = set()
    for place in found:
        if isinstance(place, PlaceOption) and _IATA.match(place.code) and place.code not in seen:
            seen.add(place.code)
            result.append(place)
    return result


def _require_draft(context: ContextTypes.DEFAULT_TYPE) -> SearchDraft:
    draft = _draft(context)
    if draft is None:
        _go(END)
    return draft


async def _callback_step(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> tuple[SearchDraft, BotServices, str]:
    query = update.callback_query
    draft = _require_draft(context)
    data = callbacks.decode(query.data) if query is not None else None
    if query is None or data is None:  # pragma: no cover - the patterns only let valid data in
        _go(None)
    await answer_callback(query)
    return draft, get_services(context), data.value


def _text_step(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> tuple[SearchDraft, BotServices]:
    return _require_draft(context), get_services(context)


# --- the handler -----------------------------------------------------------------------


def build_search_conversation() -> ConversationHandler:  # type: ignore[type-arg]
    text = filters.TEXT & ~filters.COMMAND
    airport_button = rf"^{_NS}:{callbacks.SEARCH_AIRPORT}\.[A-Z]{{3}}$"
    place_button = rf"^{_NS}:{callbacks.SEARCH_PLACE}\.[A-Z]{{3}}$"
    entry_points = [
        CommandHandler("search", start_search),
        _SearchButton(start_search, pattern=_pattern(callbacks.SEARCH_START)),
    ]
    states = {
        DIRECTION: [
            _SearchButton(
                choose_direction,
                pattern=_pattern(callbacks.SEARCH_FROM_CH, callbacks.SEARCH_TO_CH),
            ),
            MessageHandler(text, ask_again),
        ],
        AIRPORT: [
            _SearchButton(choose_airport, pattern=airport_button),
            MessageHandler(text, ask_again),
        ],
        PLACE: [
            MessageHandler(text, place_text),
            _SearchButton(choose_place, pattern=place_button),
        ],
        TRIP_TYPE: [
            _SearchButton(
                choose_trip_type,
                pattern=_pattern(callbacks.SEARCH_ONE_WAY, callbacks.SEARCH_RETURN),
            ),
            MessageHandler(text, ask_again),
        ],
        DEPARTURE: [MessageHandler(text, departure_text)],
        RETURN: [MessageHandler(text, return_text)],
        CONFIRM: [
            _SearchButton(confirm, pattern=_pattern(callbacks.SEARCH_CONFIRM)),
            _SearchButton(edit, pattern=_pattern(callbacks.SEARCH_EDIT)),
            MessageHandler(text, ask_again),
        ],
        ConversationHandler.TIMEOUT: [TypeHandler(Update, timed_out)],
    }
    fallbacks = [
        CommandHandler("cancel", cancel),
        _SearchButton(cancel, pattern=_pattern(callbacks.SEARCH_CANCEL)),
        _SearchButton(stale_button, pattern=f"^{_NS}:"),
        MessageHandler(filters.COMMAND, leave),
        CallbackQueryHandler(leave),
    ]
    with warnings.catch_warnings():
        # PTB warns that with per_message=False a CallbackQueryHandler is tracked per
        # chat and user, not per message. That is intended: one search per user, and
        # buttons of other messages are checked by the step handlers.
        warnings.filterwarnings("ignore", message=".*per_message=False.*", category=PTBUserWarning)
        return ConversationHandler(
            entry_points=entry_points,
            states=states,  # type: ignore[arg-type]
            fallbacks=fallbacks,
            allow_reentry=True,
            conversation_timeout=CONVERSATION_TIMEOUT,
            name="search",
            persistent=False,
        )
