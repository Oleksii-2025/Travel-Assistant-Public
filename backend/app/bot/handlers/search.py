"""The flight search dialog.

Direction (from / to Switzerland) → Swiss airport → the other place (typed, resolved by
``places``) → one way or return → date(s) → summary → confirm. Every step after the first
has Back (the previous step); values already entered are kept: the current choice is
marked on button steps, typed steps offer "Keep: <value>". The summary has one "change"
button per field; only that step is asked again and the summary returns with every other
value unchanged (a value made invalid by the change is asked for). After confirming, the bot
says honestly that search results are not available in the bot itself: no prices, airlines,
schedules or availability are ever
made up here.

How it is wired:

* A ``ConversationHandler`` in its own group (``SEARCH_GROUP``), between the private-chat
  guard and the handlers, which are unchanged. Every dialog step raises
  ``ApplicationHandlerStop(<next state>)``: the conversation moves on and the update goes
  no further. Leaving the dialog (another command, a menu button) ends the conversation
  *without* stopping, so the same update is then handled as usual by group 0.
* State lives only in memory: the conversation state in the handler and the draft in
  ``app.bot.search_drafts`` (one entry per user in ``bot_data``; no persistence is
  configured, nothing is written to the database; not in ``user_data``, whose entries
  python-telegram-bot keeps until restart). The draft is stored once the first question
  has been shown and removed when the dialog ends in any way: confirm, cancel,
  ``/cancel``, leaving it, starting again, time-out.
* Time-out: ``conversation_timeout`` through PTB's ``JobQueue`` (APScheduler, the
  ``job-queue`` extra). The job fires after ``CONVERSATION_TIMEOUT`` without a reply,
  removes the draft and tells the user, even if they never write again.
* Places: only through ``PlacesPort``. Without the places service the
  dialog does not start; the user is told search is not available yet. A code is
  accepted only as returned by ``places`` — a code in a button is checked again
  (``PlacesPort.get``) and must be one this dialog offered.
* Dates: "today" is the date in Europe/Zurich (CET/CEST), from ``tzdata``. Dates are
  checked again on confirmation, in case the day changed while the dialog was open.
* Logs: nothing here logs user input, names, ids or tokens. PTB itself logs the
  conversation key (chat and user id) only at DEBUG, and the ``telegram`` loggers are
  kept at INFO or above (``application.quiet_library_loggers``).
"""

from __future__ import annotations

import functools
import logging
import re
import secrets
import warnings
from collections.abc import Awaitable, Callable, Sequence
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

from app.bot import callbacks, keyboards, quick_choice, search_drafts, search_input
from app.bot.handlers.common import (
    answer_callback,
    current_user,
    display_language,
    edit_or_reply,
    reply,
    start_again_text,
    stored_user,
)
from app.bot.handlers.errors import frames_only
from app.bot.handlers.menu import main_menu_markup, miniapp_button_shown, no_record_callback
from app.bot.services import BotServices, PlaceOption, PlacesPort, get_services, run_sync

logger = logging.getLogger(__name__)

ZURICH: Final = ZoneInfo("Europe/Zurich")
CONVERSATION_TIMEOUT: Final = timedelta(minutes=10)
MAX_PLACE_CHOICES: Final = 6  # buttons offered when several places match

# Conversation states.
DIRECTION, AIRPORT, PLACE, TRIP_TYPE, DEPARTURE, RETURN, CONFIRM = range(7)
END: Final = ConversationHandler.END
# The order of the steps (DEPARTURE is followed by RETURN only for a return trip).
_NEXT: Final = {
    DIRECTION: AIRPORT,
    AIRPORT: PLACE,
    PLACE: TRIP_TYPE,
    TRIP_TYPE: DEPARTURE,
    RETURN: CONFIRM,
}
_PREVIOUS: Final = {
    AIRPORT: DIRECTION,
    PLACE: AIRPORT,
    TRIP_TYPE: PLACE,
    DEPARTURE: TRIP_TYPE,
    RETURN: DEPARTURE,
}

_IATA: Final = re.compile(r"^[A-Z]{3}$")
_NS: Final = re.escape(callbacks.SEARCH)


_VERSIONED: Final = re.escape(callbacks.VERSION_SEPARATOR) + callbacks.VERSION_PATTERN


def _pattern(*values: str) -> str:
    """A dialog button: one of ``values`` with a version (``search:<value>-<version>``)."""
    return f"^{_NS}:(?:{'|'.join(values)}){_VERSIONED}$"


def _entry_pattern(value: str) -> str:
    """The main-menu button that opens a dialog: no version (there is no dialog yet)."""
    return f"^{_NS}:{value}$"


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
    # Set once the summary has been shown: from then on, finishing a step (an edit from
    # the summary, or a step reached with Back) leads straight back to the summary when
    # everything is complete, and Back from a step returns to it.
    reached_summary: bool = False
    # The version of the keyboard shown last (``callbacks.with_version``): random, new
    # with every rendered step. Only a button carrying it is acted on; any other dialog
    # button is outdated (an older message, a step already answered, a second press).
    version: str = ""
    # The month shown by the calendar of a date step, as (step, first day of month), after
    # the user moved with ‹ / ›. Dropped once a date is chosen; another step's month or one
    # no longer allowed is ignored (the calendar then opens on its default month).
    calendar: tuple[int, date] | None = None
    # The place step after "Other city or airport": the quick choice is not shown, the
    # user types the place. Dropped once a place is chosen, with Back and with a change
    # from the summary.
    typing_place: bool = False


# --- draft storage ---------------------------------------------------------------------


def _user_id(update: object) -> int | None:
    """The Telegram id of the update's sender, or ``None`` (never raises)."""
    user = update.effective_user if isinstance(update, Update) else None
    return user.id if user is not None else None


def _draft(update: object, context: ContextTypes.DEFAULT_TYPE) -> SearchDraft | None:
    """The sender's open search draft (``search_drafts``); reading creates nothing."""
    draft = search_drafts.get_draft(context, _user_id(update))
    return draft if isinstance(draft, SearchDraft) else None


def _drop_draft(update: object, context: ContextTypes.DEFAULT_TYPE) -> SearchDraft | None:
    """Remove the sender's draft; afterwards no entry with their id is left."""
    draft = search_drafts.drop_draft(context, _user_id(update))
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
    markup = keyboards.search_summary_keyboard(
        t, lang, from_switzerland=bool(draft.from_switzerland), round_trip=bool(draft.round_trip)
    )
    return "\n".join(lines), markup


async def _prompt(
    services: BotServices, draft: SearchDraft, state: int
) -> tuple[str, InlineKeyboardMarkup]:
    """Question and keyboard of a step (also used to ask again).

    Values already in the draft are shown, never lost: the current choice is marked on
    button steps; typed steps offer "Keep: <value>" while the value is still valid.
    """
    t, lang = services.translator, draft.language
    if state == DIRECTION:
        # The first step: Back only leads to the summary, once it has been reached.
        back = draft.reached_summary and _state_of(draft) == CONFIRM
        markup = keyboards.search_direction_keyboard(
            t, lang, current=draft.from_switzerland, back=back
        )
        return t.t("search.direction_prompt", lang), markup
    if state == AIRPORT:
        airports = await _swiss_airports(services, lang)
        current = draft.swiss_airport.code if draft.swiss_airport else None
        markup = keyboards.search_places_keyboard(
            t, lang, callbacks.SEARCH_AIRPORT, airports, current=current, back=True
        )
        return t.t("search.swiss_airport_prompt", lang), markup
    if state == PLACE:
        key = "search.destination_prompt" if draft.from_switzerland else "search.origin_prompt"
        keep = keyboards.place_label(draft.other_place) if draft.other_place else None
        quick = [] if draft.typing_place else await _quick_choice(services, lang)
        text = t.t(key, lang)
        if quick:  # a neutral label: a few cities, not a ranking and not a complete list
            text = f"{text}\n\n{t.t('search.quick_choice', lang)}"
        current = draft.other_place.code if draft.other_place else None
        markup = keyboards.search_place_keyboard(
            t, lang, quick=quick, current=current, keep=keep, back=True
        )
        return text, markup
    if state == TRIP_TYPE:
        markup = keyboards.search_trip_type_keyboard(t, lang, current=draft.round_trip, back=True)
        return t.t("search.trip_type_prompt", lang), markup
    if state in (DEPARTURE, RETURN):
        today = today_in_zurich()
        value = _keepable_date(draft, state, today)
        earliest = _earliest_date(draft, state, today)
        markup = keyboards.search_calendar_keyboard(
            t,
            lang,
            month=_calendar_month(draft, state, earliest, value),
            earliest=earliest,
            selected=value,
            back=True,
            keep=search_input.format_date(value) if value is not None else None,
        )
        key = "search.departure_date_prompt" if state == DEPARTURE else "search.return_date_prompt"
        return t.t(key, lang), markup
    draft.reached_summary = True
    return _summary(services, draft)


def _earliest_date(draft: SearchDraft, state: int, today: date) -> date:
    """The first date that may be chosen: today in Zurich for the outbound date; for the
    return date, the outbound date (the same day is allowed) and never before today."""
    if state == RETURN and draft.departure is not None:
        return max(today, draft.departure)
    return today


def _calendar_month(draft: SearchDraft, state: int, earliest: date, selected: date | None) -> date:
    """The month the calendar shows: the one the user moved to (if still allowed), else
    the selected date's month, else the month of the earliest allowed date."""
    allowed = earliest.replace(day=1)
    if draft.calendar is not None and draft.calendar[0] == state:
        if draft.calendar[1] >= allowed:
            return draft.calendar[1]
    if selected is not None:
        return selected.replace(day=1)
    return allowed


def _keepable_date(draft: SearchDraft, state: int, today: date) -> date | None:
    """The date already entered for ``state`` if it is still valid, else ``None``."""
    if state == DEPARTURE:
        value = draft.departure
        return value if value is not None and value >= today else None
    value, departure = draft.return_date, draft.departure
    if value is None or departure is None or value < departure or value < today:
        return None
    return value


async def _quick_choice(services: BotServices, lang: str) -> list[PlaceOption]:
    """The quick-choice cities, named by the places service (``app.bot.quick_choice``)."""
    found = await run_sync(quick_choice.quick_choice_options, _places(services), lang)
    return [place for place in found if _IATA.match(place.code)]


async def _swiss_airports(services: BotServices, lang: str) -> list[PlaceOption]:
    found = await run_sync(_places(services).swiss_airports, lang)
    return [place for place in found if _IATA.match(place.code)]


def _versioned(draft: SearchDraft, markup: InlineKeyboardMarkup) -> InlineKeyboardMarkup:
    """A new version for the keyboard about to be shown; every older one is outdated."""
    draft.version = secrets.token_hex(4)
    return keyboards.with_search_version(markup, draft.version)


async def _ask(
    update: Update,
    services: BotServices,
    draft: SearchDraft,
    state: int,
    error: str | None = None,
) -> NoReturn:
    """Show the step's question (editing the pressed message, else a new message), with
    the reason first if ``error`` is given."""
    text, markup = await _prompt(services, draft, state)
    if error is not None:
        text = f"{services.translator.t(error, draft.language)}\n\n{text}"
    await edit_or_reply(update, text, _versioned(draft, markup))
    _go(state)


async def _ask_again(
    update: Update, services: BotServices, draft: SearchDraft, state: int, error: str | None
) -> NoReturn:
    """Reject the input: the reason (if any) and the same question, as a new message."""
    text, markup = await _prompt(services, draft, state)
    markup = _versioned(draft, markup)
    if error is not None:
        text = f"{services.translator.t(error, draft.language)}\n\n{text}"
    message = update.effective_message
    if message is not None:
        await reply(message, text, markup)
    _go(state)


async def _end_with_menu(update: Update, services: BotServices, lang: str, text: str) -> NoReturn:
    await edit_or_reply(update, text, main_menu_markup(services, lang))
    _go(END)


# --- entry -----------------------------------------------------------------------------


async def start_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    """``/search`` or the menu button; also restarts a dialog that is already open."""
    query = update.callback_query
    _drop_draft(update, context)  # an open search is replaced, not continued
    profile = await current_user(update, context)  # never creates a record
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
    if miniapp_button_shown(services):  # searching takes place in the app
        text = services.translator.t("search.continue_in_app", lang)
        await _end_with_menu(update, services, lang, text)
    if services.places is None or not await _swiss_airports(services, lang):
        text = services.translator.t("search.not_available", lang)
        await _end_with_menu(update, services, lang, text)
    user_id = _user_id(update)
    if user_id is None:  # pragma: no cover - current_user() needs a sender
        _go(END)
    # Stored only once the first question has been shown: a search that could not start
    # leaves nothing behind.
    draft = SearchDraft(language=lang)
    text, markup = await _prompt(services, draft, DIRECTION)
    await edit_or_reply(update, text, _versioned(draft, markup))
    search_drafts.store_draft(context, user_id, draft)
    _go(DIRECTION)


# --- steps -----------------------------------------------------------------------------


async def choose_direction(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    draft, services, value = await _callback_step(update, context)
    draft.from_switzerland = value == callbacks.SEARCH_FROM_CH
    await _forward(update, services, draft, DIRECTION)


async def choose_airport(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    draft, services, value = await _callback_step(update, context)
    code = value.partition(".")[2]
    airports = {place.code: place for place in await _swiss_airports(services, draft.language)}
    if code not in airports:  # not (or no longer) offered by ``places``
        await _ask_again(update, services, draft, AIRPORT, search_input.UNKNOWN_PLACE)
    draft.swiss_airport = airports[code]
    # The other place is kept, unless it is now the same airport (then asked again).
    if draft.other_place is not None and draft.other_place.code == code:
        draft.other_place = None
    draft.offered_codes = ()
    await _forward(update, services, draft, AIRPORT)


async def place_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    draft, services = await _text_step(update, context)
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
    markup = keyboards.search_places_keyboard(t, lang, callbacks.SEARCH_PLACE, choices, back=True)
    markup = _versioned(draft, markup)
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
    draft.typing_place = False
    await _forward(update, services, draft, PLACE)


async def choose_quick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    """A quick-choice city. The version is checked first (``_callback_step``); the code
    must be on the list and is looked up again through ``PlacesPort.get``; then the
    place is accepted exactly like a city chosen from the search results."""
    draft, services, value = await _callback_step(update, context)
    code = value.partition(".")[2]
    place = None
    if code in quick_choice.QUICK_CHOICE_CODES:
        place = await run_sync(_places(services).get, code, draft.language)
    if place is None or place.code != code:
        await _ask(update, services, draft, PLACE, search_input.UNKNOWN_PLACE)
    swiss_code = draft.swiss_airport.code if draft.swiss_airport else ""
    if search_input.check_different_places(swiss_code, place.code) is not None:
        await _ask(update, services, draft, PLACE, search_input.SAME_PLACE)
    await _accept_place(update, services, draft, place)


async def other_place(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    """The "Other city or airport" button: the same step without the quick choice, for
    typing a name or code."""
    draft, services, _ = await _callback_step(update, context)
    draft.typing_place = True
    await _ask(update, services, draft, PLACE)


async def choose_trip_type(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    """Dates are kept: a one-way trip ignores a stored return date, a return trip asks
    for one only if none is valid (see ``_state_of``)."""
    draft, services, value = await _callback_step(update, context)
    draft.round_trip = value == callbacks.SEARCH_RETURN
    await _forward(update, services, draft, TRIP_TYPE)


async def departure_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    draft, services = await _text_step(update, context)
    message = update.effective_message
    result = search_input.parse_departure_date(
        message.text if message is not None else None, today_in_zurich()
    )
    if result.value is None:
        await _ask_again(update, services, draft, DEPARTURE, result.error)
    await _accept_departure(update, services, draft, result.value)


async def _accept_departure(
    update: Update, services: BotServices, draft: SearchDraft, value: date
) -> NoReturn:
    draft.departure = value
    draft.calendar = None
    # The return date is kept unless it is now before the outbound date.
    if draft.return_date is not None and draft.return_date < value:
        draft.return_date = None
    await _forward(update, services, draft, DEPARTURE)


async def _accept_return(
    update: Update, services: BotServices, draft: SearchDraft, value: date
) -> NoReturn:
    draft.return_date = value
    draft.calendar = None
    await _forward(update, services, draft, RETURN)


async def return_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    draft, services = await _text_step(update, context)
    message = update.effective_message
    if draft.departure is None:  # pragma: no cover - RETURN is reached only after DEPARTURE
        await _ask_again(update, services, draft, DEPARTURE, None)
    result = search_input.parse_return_date(
        message.text if message is not None else None, today_in_zurich(), draft.departure
    )
    if result.value is None:
        await _ask_again(update, services, draft, RETURN, result.error)
    await _accept_return(update, services, draft, result.value)


# --- the calendar of the date steps ------------------------------------------------------

_DAY: Final = re.compile(rf"^{callbacks.SEARCH_DAY}\.(\d{{4}})(\d{{2}})(\d{{2}})$")
_MONTH: Final = re.compile(rf"^{callbacks.SEARCH_MONTH}\.(\d{{4}})(\d{{2}})$")


def _parse(pattern: re.Pattern[str], value: str) -> date | None:
    """A date from ``d.YYYYMMDD`` / ``m.YYYYMM`` (first day), ``None`` if not a real date."""
    match = pattern.match(value)
    if match is None:
        return None
    year, month, day = (int(g) for g in (*match.groups(), "1")[:3])
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _day_at(state: int) -> Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[NoReturn]]:
    """A day of the calendar of ``state`` (DEPARTURE or RETURN).

    The version is checked first (``_callback_step``). The date is checked again against
    today in Zurich and, for the return, the outbound date: a day may have passed since
    the calendar was shown. A refused day keeps the draft and shows the calendar again
    with the reason, in the same message.
    """

    async def day(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
        draft, services, value = await _callback_step(update, context)
        chosen = _parse(_DAY, value)
        today = today_in_zurich()
        if chosen is None:
            await _ask(update, services, draft, state, search_input.INVALID_DATE)
        if chosen < today:
            await _ask(update, services, draft, state, search_input.DATE_IN_PAST)
        if state == RETURN:
            if draft.departure is None:  # pragma: no cover - RETURN comes after DEPARTURE
                await _ask(update, services, draft, DEPARTURE)
            if chosen < draft.departure:
                await _ask(update, services, draft, state, search_input.RETURN_BEFORE_DEPARTURE)
            await _accept_return(update, services, draft, chosen)
        await _accept_departure(update, services, draft, chosen)

    return day


def _month_at(state: int) -> Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[NoReturn]]:
    """‹ / › of the calendar of ``state``: the same step, another month (same message,
    new keyboard version). A month whose days have all passed is never shown."""

    async def month(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
        draft, services, value = await _callback_step(update, context)
        target = _parse(_MONTH, value)
        earliest = _earliest_date(draft, state, today_in_zurich())
        if target is not None and target >= earliest.replace(day=1):
            draft.calendar = (state, target)
        await _ask(update, services, draft, state)

    return month


async def calendar_label(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    """A cell that is only a label (title, weekday, empty or unavailable day): the
    current keyboard stays as it is (same version); an outdated one gets the notice."""
    await _callback_step(update, context)
    _go(None)


async def confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    """Check everything once more, then answer honestly: no results in the bot.

    When the menu under the answer has the Mini App button, the text sends the user there;
    nothing entered here is passed on (``MINIAPP_URL`` carries no data).

    An incomplete or no longer valid draft never gets past this: the missing or invalid
    step is asked again (the other values are kept).
    """
    draft, services, _ = await _callback_step(update, context)
    missing = _state_of(draft)
    if missing != CONFIRM:  # pragma: no cover - the summary is shown only when complete
        await _ask_again(update, services, draft, missing, None)
    today = today_in_zurich()
    if draft.departure is None or draft.departure < today:
        draft.departure = None
        await _ask_again(update, services, draft, DEPARTURE, search_input.DATE_IN_PAST)
    if draft.round_trip and (draft.return_date is None or draft.return_date < today):
        draft.return_date = None
        await _ask_again(update, services, draft, RETURN, search_input.DATE_IN_PAST)
    _drop_draft(update, context)
    key = (
        "search.continue_in_app" if miniapp_button_shown(services) else "search.results_unavailable"
    )
    text = services.translator.t(key, draft.language)
    await _end_with_menu(update, services, draft.language, text)


_EDIT_TARGETS: Final = {
    callbacks.EDIT_DIRECTION: DIRECTION,
    callbacks.EDIT_AIRPORT: AIRPORT,
    callbacks.EDIT_PLACE: PLACE,
    callbacks.EDIT_TRIP_TYPE: TRIP_TYPE,
    callbacks.EDIT_DEPARTURE: DEPARTURE,
    callbacks.EDIT_RETURN: RETURN,
}


async def edit_field(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    """A "change ..." button of the summary: only that step is asked again.

    Every other value stays in the draft; once the step is answered (or Back is pressed)
    the user is back at the summary, unless the change made another value invalid
    (e.g. a return date before the new outbound date), which is then asked for.
    """
    draft, services, value = await _callback_step(update, context)
    target = _EDIT_TARGETS[value.partition(".")[2]]
    draft.typing_place = False
    if target == RETURN and not draft.round_trip:  # not offered for a one-way trip
        target = CONFIRM
    await _ask(update, services, draft, target)


def _back_from(state: int) -> Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[NoReturn]]:
    """The Back button of ``state``: the previous step, with its values kept.

    Once the summary has been reached and the draft is complete, Back returns to the
    summary instead (the step was opened to change one value; Back leaves it unchanged).
    """

    async def back(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
        draft, services, _ = await _callback_step(update, context)
        draft.calendar = None  # a calendar opened again starts on its default month
        draft.typing_place = False  # the place step opened again shows the quick choice
        if draft.reached_summary and _state_of(draft) == CONFIRM:
            await _ask(update, services, draft, CONFIRM)
        await _ask(update, services, draft, _PREVIOUS.get(state, state))

    return back


def _keep_at(state: int) -> Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[NoReturn]]:
    """The "Keep: <value>" button of a typed step: go on with the value already entered.

    Only a value that is still present and valid is kept (checked again here); otherwise
    the press is treated as an outdated button and nothing changes.
    """

    async def keep(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
        draft, _ = await _current_press(update, context)
        if state == PLACE:
            valid = draft.other_place is not None
        else:
            valid = _keepable_date(draft, state, today_in_zurich()) is not None
        if not valid:
            await stale_button(update, context)
        _, services, _ = await _callback_step(update, context)
        draft.calendar = None
        draft.typing_place = False  # leaving the place step: no typing mode left behind
        if state == DEPARTURE and draft.departure is not None:
            await _accept_departure(update, services, draft, draft.departure)
        await _forward(update, services, draft, state)

    return keep


def _ask_again_at(state: int) -> Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[NoReturn]]:
    """Text where a button is expected: repeat the question of ``state`` (the step the
    user is at, which after Back may differ from the first missing value)."""

    async def ask_again(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
        draft, services = await _text_step(update, context)
        await _ask_again(update, services, draft, state, None)

    return ask_again


async def _forward(
    update: Update, services: BotServices, draft: SearchDraft, done: int
) -> NoReturn:
    """After step ``done``: the next step in order, or — once the summary has been
    reached — the first missing value, else the summary."""
    if draft.reached_summary:
        await _ask(update, services, draft, _state_of(draft))
    await _ask(update, services, draft, _next_after(draft, done))


def _next_after(draft: SearchDraft, done: int) -> int:
    if done == DEPARTURE:
        return RETURN if draft.round_trip else CONFIRM
    return _NEXT[done]


# --- leaving the dialog ----------------------------------------------------------------


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    """``/cancel`` or the Cancel button: drop everything, back to the main menu.

    The button is versioned like every dialog button: Cancel of an older message is
    outdated (the current one, or ``/cancel``, ends the dialog).
    """
    if update.callback_query is not None:
        await _current_press(update, context)
    draft = _drop_draft(update, context)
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
    _drop_draft(update, context)
    return END


async def stale_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> NoReturn:
    """A search button of an earlier step or message: a notice, the dialog stays."""
    query = update.callback_query
    if query is not None:
        draft = _draft(update, context)
        lang = draft.language if draft else display_language(update, context, None)
        notice = get_services(context).translator.t("errors.unknown_action", lang)
        await answer_callback(query, notice)
    _go(None)  # keep the current state (and restart its time-out)


async def timed_out(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Run by the JobQueue when the user did not answer within ``CONVERSATION_TIMEOUT``.

    ``update`` is the last update of the dialog, kept by python-telegram-bot. The draft is
    removed first (by the sender's id; nothing to remove without one). The notice is best
    effort: this function never raises, so python-telegram-bot always goes on to end the
    conversation (``ConversationHandler._trigger_timeout`` ends it only after a normal
    return).
    """
    draft = _drop_draft(update, context)
    if not isinstance(update, Update) or update.effective_message is None:
        return
    try:
        services = get_services(context)
        lang = draft.language if draft else display_language(update, context, None)
        minutes = int(CONVERSATION_TIMEOUT.total_seconds() // 60)
        text = services.translator.t("search.timed_out", lang, minutes=minutes)
        await reply(update.effective_message, text, main_menu_markup(services, lang))
    except Exception as exc:  # noqa: BLE001 - a lost notice must not keep the dialog open
        logger.warning("Search time-out notice failed: %s", type(exc).__name__)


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
    """The first step whose value is missing or no longer valid; ``CONFIRM`` when the
    draft is complete. A return date before the outbound date counts as missing."""
    if draft.from_switzerland is None:
        return DIRECTION
    if draft.swiss_airport is None:
        return AIRPORT
    if draft.other_place is None or draft.other_place.code == draft.swiss_airport.code:
        return PLACE
    if draft.round_trip is None:
        return TRIP_TYPE
    if draft.departure is None:
        return DEPARTURE
    if draft.round_trip and (draft.return_date is None or draft.return_date < draft.departure):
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


async def _require_draft(update: Update, context: ContextTypes.DEFAULT_TYPE) -> SearchDraft:
    """The open draft; without one (time-out racing with this update, a cleared store)
    the dialog ends, and the user is told instead of getting no answer at all."""
    draft = _draft(update, context)
    if draft is not None:
        return draft
    services = get_services(context)
    # The stored language (read-only lookup, creates nothing), else Telegram's.
    lang = display_language(update, context, await stored_user(update, context))
    notice = services.translator.t("errors.unknown_action", lang)
    if update.callback_query is not None:
        await answer_callback(update.callback_query, notice)
    elif update.effective_message is not None:
        await reply(update.effective_message, notice, main_menu_markup(services, lang))
    _go(END)


async def _current_press(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> tuple[SearchDraft, str]:
    """``(draft, value)`` for a press of a button of the keyboard shown last.

    Any other version (an older message, a step already answered, the second of two
    quick presses) is outdated: a notice, and neither the draft nor the step changes.
    Checked before anything else, not only whether the action fits the current step.
    """
    query = update.callback_query
    draft = await _require_draft(update, context)
    data = callbacks.decode(query.data) if query is not None else None
    if query is None or data is None:  # pragma: no cover - the patterns only let valid data in
        _go(None)
    value, version = callbacks.split_version(data.value)
    if version is None or not draft.version or version != draft.version:
        await stale_button(update, context)
    return draft, value


async def _callback_step(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> tuple[SearchDraft, BotServices, str]:
    """A current button press (see ``_current_press``), answered; ``value`` without the
    version."""
    draft, value = await _current_press(update, context)
    query = update.callback_query
    if query is not None:
        await answer_callback(query)
    return draft, get_services(context), value


async def _text_step(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> tuple[SearchDraft, BotServices]:
    return await _require_draft(update, context), get_services(context)


# --- technical errors ------------------------------------------------------------------


def _guarded(
    callback: Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[object]],
) -> Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[object]]:
    """Run a dialog handler so that a technical error ends the dialog cleanly.

    ``ApplicationHandlerStop`` is python-telegram-bot's flow control (the only one in
    ``telegram.ext``; it subclasses ``Exception``): it passes through untouched. Any other
    exception (e.g. Telegram's ``TimedOut`` / ``NetworkError`` while a step is shown)
    would otherwise leave the conversation in its state *without* a time-out job
    (``ConversationHandler.handle_update`` removes the old job first and schedules a new
    one only after a normal return), and the draft with a keyboard version the user never
    received. Instead: ``_fail`` (draft removed, user told, conversation ended).
    ``asyncio.CancelledError`` is a ``BaseException`` and is not caught.
    """

    @functools.wraps(callback)
    async def guarded(update: Update, context: ContextTypes.DEFAULT_TYPE) -> object:
        try:
            return await callback(update, context)
        except ApplicationHandlerStop:
            raise
        except Exception as exc:  # noqa: BLE001 - see the docstring
            await _fail(update, context, exc)

    return guarded


async def _fail(update: Update, context: ContextTypes.DEFAULT_TYPE, error: Exception) -> NoReturn:
    """Remove the sender's draft, tell them (best effort) and end the conversation.

    Logged like the global error handler: exception class and ``update_id`` only. The
    global handler is not reached (``ApplicationHandlerStop``), so nothing is reported
    twice.
    """
    draft = _drop_draft(update, context)
    logger.error(
        "Search dialog failed: %s (update_id=%s); dialog closed",
        type(error).__name__,
        update.update_id,
    )
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug("Search dialog traceback (frames only):\n%s", frames_only(error))
    try:
        services = get_services(context)
        lang = draft.language if draft else display_language(update, context, None)
        if update.callback_query is not None:
            await answer_callback(update.callback_query)
        message = update.effective_message
        if message is not None:
            text = services.translator.t("errors.generic", lang)
            await message.reply_text(
                text, reply_markup=keyboards.back_to_menu_keyboard(services.translator, lang)
            )
    except Exception as exc:  # noqa: BLE001 - the notice is best effort
        logger.warning("Could not send the search error reply: %s", type(exc).__name__)
    _go(END)


# --- the handler -----------------------------------------------------------------------


def build_search_conversation() -> ConversationHandler:  # type: ignore[type-arg]
    text = filters.TEXT & ~filters.COMMAND
    airport_button = _pattern(rf"{callbacks.SEARCH_AIRPORT}\.[A-Z]{{3}}")
    place_button = _pattern(rf"{callbacks.SEARCH_PLACE}\.[A-Z]{{3}}")
    entry_points = [
        CommandHandler("search", start_search),
        _SearchButton(start_search, pattern=_entry_pattern(callbacks.SEARCH_START)),
    ]
    edit_button = _pattern(*(rf"{callbacks.SEARCH_EDIT}\.{f}" for f in callbacks.EDIT_FIELDS))

    def back(state: int) -> _SearchButton:
        return _SearchButton(_back_from(state), pattern=_pattern(callbacks.SEARCH_BACK))

    def keep(state: int) -> _SearchButton:
        return _SearchButton(_keep_at(state), pattern=_pattern(callbacks.SEARCH_KEEP))

    def calendar(state: int) -> list[_SearchButton]:
        return [
            _SearchButton(_day_at(state), pattern=_pattern(rf"{callbacks.SEARCH_DAY}\.\d{{8}}")),
            _SearchButton(
                _month_at(state), pattern=_pattern(rf"{callbacks.SEARCH_MONTH}\.\d{{6}}")
            ),
            _SearchButton(calendar_label, pattern=_pattern(callbacks.SEARCH_NOOP)),
        ]

    states = {
        DIRECTION: [
            _SearchButton(
                choose_direction,
                pattern=_pattern(callbacks.SEARCH_FROM_CH, callbacks.SEARCH_TO_CH),
            ),
            back(DIRECTION),
            MessageHandler(text, _ask_again_at(DIRECTION)),
        ],
        AIRPORT: [
            _SearchButton(choose_airport, pattern=airport_button),
            back(AIRPORT),
            MessageHandler(text, _ask_again_at(AIRPORT)),
        ],
        PLACE: [
            MessageHandler(text, place_text),
            _SearchButton(choose_place, pattern=place_button),
            _SearchButton(choose_quick, pattern=_pattern(rf"{callbacks.SEARCH_QUICK}\.[A-Z]{{3}}")),
            _SearchButton(other_place, pattern=_pattern(callbacks.SEARCH_OTHER_PLACE)),
            keep(PLACE),
            back(PLACE),
        ],
        TRIP_TYPE: [
            _SearchButton(
                choose_trip_type,
                pattern=_pattern(callbacks.SEARCH_ONE_WAY, callbacks.SEARCH_RETURN),
            ),
            back(TRIP_TYPE),
            MessageHandler(text, _ask_again_at(TRIP_TYPE)),
        ],
        DEPARTURE: [
            MessageHandler(text, departure_text),  # typing DD.MM.YYYY still works
            *calendar(DEPARTURE),
            keep(DEPARTURE),
            back(DEPARTURE),
        ],
        RETURN: [
            MessageHandler(text, return_text),
            *calendar(RETURN),
            keep(RETURN),
            back(RETURN),
        ],
        CONFIRM: [
            _SearchButton(confirm, pattern=_pattern(callbacks.SEARCH_CONFIRM)),
            _SearchButton(edit_field, pattern=edit_button),
            MessageHandler(text, _ask_again_at(CONFIRM)),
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
    # Every dialog handler ends the dialog cleanly on a technical error (``_guarded``).
    # The time-out handler is not wrapped: ``timed_out`` never raises by itself, and an
    # ``ApplicationHandlerStop`` there would only be ignored by python-telegram-bot.
    for handler in (
        *entry_points,
        *(h for state, hs in states.items() if state != ConversationHandler.TIMEOUT for h in hs),
        *fallbacks,
    ):
        handler.callback = _guarded(handler.callback)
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
