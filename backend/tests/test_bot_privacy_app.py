"""Help and privacy texts for the Mini App and the train search.

* Help names the "Open the app" button only when the main menu shows it: one condition,
  ``menu.miniapp_button_shown`` (the app declared ready in code and ``MINIAPP_URL`` set).
* The privacy notice is two messages: the bot (``privacy.text``, unchanged guarantees in
  ``test_bot_privacy``), then the Mini App (``privacy.miniapp``) — always, because the app
  can be opened without the menu button — plus what the train search sends to OJP 2.0
  (``privacy.trains``) only while ``TRAINS_ENABLED`` is on.
* The texts describe what the code does: session claims, cache lifetimes, the request
  log, the OJP request fields and the language sent for Russian are pinned below, so a
  change of the code fails here until the texts are updated.
"""

from __future__ import annotations

import asyncio
import inspect
import re
from unittest.mock import AsyncMock

import pytest

from app.bot.handlers import menu
from app.bot.services import BotServices
from app.core import errors
from app.core.config import load_settings
from app.modules.auth import router as auth_router
from app.modules.auth import sessions
from app.modules.auth.router import UserLookup
from app.modules.i18n import SUPPORTED_LANGUAGES, Translator, load_catalog
from app.modules.outbound import router as outbound_router
from app.modules.trains import cache, service
from app.modules.trains.budget import OjpRequestLog
from app.modules.trains.providers import ojp_requests
from tests.fakes import FAKE_SECRETS
from tests.test_bot_menu import expected_help, expected_privacy, make_bot
from tests.test_bot_privacy import (
    _INTERNAL_NAMES,
    _LEGAL_OR_ANONYMITY_CLAIMS,
    _NOT_YET_IMPLEMENTED,
    _PROMISES_EVERYTHING,
)

URL = "https://app.example.test/miniapp"
TELEGRAM_LIMIT = 4096  # characters of one message
APP_KEYS = ("help.miniapp", "privacy.miniapp", "privacy.trains")
SLASH_COMMAND = re.compile(r"(?<![\w.:/])/[A-Za-z]")


@pytest.fixture(scope="module")
def translator() -> Translator:
    return Translator(load_catalog(), strict=True)


def services(
    translator: Translator,
    *,
    url: str | None = URL,
    ready: bool = True,
    trains: bool = False,
    session_ttl: int | None = None,
) -> BotServices:
    extra = {} if session_ttl is None else {"session_ttl": session_ttl}
    settings = load_settings(
        _env_file=None,
        app_env="test",
        miniapp_url=url,
        trains_enabled=trains,
        **extra,
        **FAKE_SECRETS,
    )
    return BotServices(
        settings=settings, users=AsyncMock(), translator=translator, miniapp_ready=ready
    )


def _has_web_app_button(markup: object) -> bool:
    rows = getattr(markup, "inline_keyboard", ())
    return any(button.web_app is not None for row in rows for button in row)


# --- Help: the Mini App line follows the button ------------------------------------------


@pytest.mark.parametrize(("url", "ready"), [(URL, True), (URL, False), (None, True), (None, False)])
@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_help_names_the_app_exactly_when_the_menu_shows_the_button(
    translator: Translator, url: str | None, ready: bool, language: str
) -> None:
    built = services(translator, url=url, ready=ready)
    button = _has_web_app_button(menu.main_menu_markup(built, language))
    help_text = menu.help_text(built, language)

    assert button is menu.miniapp_button_shown(built)
    assert button is (url is not None and ready)
    assert (translator.t("help.miniapp", language) in help_text) is button
    assert (translator.t("menu.open_miniapp", language) in help_text) is button
    assert help_text == expected_help(translator, language, miniapp=button)


@pytest.mark.parametrize("url", [URL, None])
def test_in_the_project_help_mentions_the_app_only_with_an_address(
    translator: Translator, url: str | None
) -> None:
    """The defaults of ``BotServices`` (``MINIAPP_READY``): ``MINIAPP_URL`` decides."""
    settings = load_settings(_env_file=None, app_env="test", miniapp_url=url, **FAKE_SECRETS)
    built = BotServices(settings=settings, users=AsyncMock(), translator=translator)

    for language in SUPPORTED_LANGUAGES:
        line = translator.t("help.miniapp", language)
        assert (line in menu.help_text(built, language)) is (url is not None)


def test_help_button_and_text_through_the_bot() -> None:
    """End to end: with the button in the menu, Help (button and command) names it."""
    with make_bot(miniapp_url=URL, miniapp_ready=True) as bot:
        bot.run(bot.message("/start", language_code="de"), bot.press("menu:help"))
        assert bot.telegram.edited_texts()[-1] == expected_help(bot.t, "de", miniapp=True)
    with make_bot(miniapp_url=URL) as bot:  # not declared ready
        bot.run(bot.message("/start", language_code="de"), bot.message("/help"))
        assert bot.telegram.sent_texts()[-1] == expected_help(bot.t, "de")


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_help_line_uses_the_real_button_label(translator: Translator, language: str) -> None:
    line = translator.t("help.miniapp", language)
    first_button_line = translator.t("help.buttons", language).splitlines()[0]
    settings_label = translator.t("menu.settings", language)

    assert translator.t("menu.open_miniapp", language) in line
    # Same bullet and quotation marks as the other button lines of Help.
    assert line[:3] == first_button_line[:3]
    assert first_button_line.startswith(first_button_line.split(settings_label)[0])
    assert line.startswith(first_button_line.split(settings_label)[0])


# --- privacy: two messages, the second about the app ---------------------------------------


@pytest.mark.parametrize("trains", [False, True])
@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_privacy_is_two_messages_within_the_telegram_limit(
    translator: Translator, language: str, trains: bool
) -> None:
    texts = menu.privacy_texts(services(translator, trains=trains), language)

    assert list(texts) == expected_privacy(translator, language, trains=trains)
    for text in texts:
        assert 0 < len(text) <= TELEGRAM_LIMIT
        assert len(text.encode("utf-16-le")) // 2 <= TELEGRAM_LIMIT  # Telegram counts UTF-16


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_privacy_app_part_does_not_depend_on_the_menu_button(
    translator: Translator, language: str
) -> None:
    """The app can be opened without the menu button (e.g. from the bot's profile)."""
    shown = menu.privacy_texts(services(translator), language)
    hidden = menu.privacy_texts(services(translator, url=None, ready=False), language)

    assert shown == hidden


@pytest.mark.parametrize(("ttl", "hours"), [(43_200, 12), (3_600, 1), (5_400, 2), (60, 1)])
def test_privacy_names_the_configured_session_lifetime(
    translator: Translator, ttl: int, hours: int
) -> None:
    for language in SUPPORTED_LANGUAGES:
        _, app = menu.privacy_texts(services(translator, session_ttl=ttl), language)
        assert app == translator.t("privacy.miniapp", language, session_hours=hours)
        assert f"{hours} " in app


def test_default_session_lifetime_is_twelve_hours() -> None:
    assert load_settings(_env_file=None, app_env="test", **FAKE_SECRETS).session_ttl == 43_200


# --- privacy: OJP only while the train search is on ----------------------------------------

_OJP_NAMES = ("ojp", "opentransportdata")


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_privacy_says_nothing_about_ojp_while_the_train_search_is_off(
    translator: Translator, language: str
) -> None:
    built = services(translator)  # TRAINS_ENABLED default: off
    assert built.settings.trains_enabled is False

    for text in menu.privacy_texts(built, language):
        for name in _OJP_NAMES:
            assert name not in text.lower(), name
    assert translator.t("privacy.trains", language) not in "\n".join(
        menu.privacy_texts(built, language)
    )


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_privacy_discloses_ojp_while_the_train_search_is_on(
    translator: Translator, language: str
) -> None:
    _, app = menu.privacy_texts(services(translator, trains=True), language)
    trains = translator.t("privacy.trains", language)

    assert app.endswith(trains)
    assert "OJP 2.0" in trains and "opentransportdata.swiss" in trains
    for term, needles in _TRAINS_FACTS[language].items():
        for needle in needles:
            assert needle in trains.lower(), (term, needle)


def test_privacy_through_the_bot_with_the_train_search_on() -> None:
    with make_bot(trains_enabled=True) as bot:
        bot.run(bot.message("/start", language_code="ru"), bot.message("/privacy"))
        assert bot.telegram.sent_texts()[-2:] == expected_privacy(bot.t, "ru", trains=True)


# What the text says about OJP, per language: the fields sent, what is not sent, that the
# server (not the device) sends, the cache lifetimes, the request log, timetables only.
_TRAINS_FACTS: dict[str, dict[str, tuple[str, ...]]] = {
    "en": {
        "fields": ("station name you type", "codes and names", "departure date and time"),
        "count_and_language": ("number of results requested", "english instead of russian"),
        "technical": ("random request number", "identifier of our service"),
        "not_sent": ("telegram user id, name, username and record number are not sent",),
        "server": ("come from the server, not from your device",),
        "cache": ("10 minutes (stations)", "1 minute (connections)", "not linked to you"),
        "log": ("only the time of each request is written to the database",),
        "scope": ("timetables only",),
    },
    "fr": {
        "fields": ("nom de gare que vous saisissez", "codes et leurs noms", "date et l'heure"),
        "count_and_language": ("nombre de résultats demandés", "l'anglais au lieu du russe"),
        "technical": ("numéro de requête aléatoire", "identifiant de notre service"),
        "not_sent": ("ne sont pas envoyés",),
        "server": ("partent du serveur, pas de votre appareil",),
        "cache": ("10 minutes (gares)", "1 minute (liaisons)", "pas liées à vous"),
        "log": ("seule l'heure de chaque requête est écrite",),
        "scope": ("uniquement des horaires",),
    },
    "de": {
        "fields": ("eingegebenen namen der haltestelle", "codes und namen", "abfahrtsdatum"),
        "count_and_language": ("zahl der angefragten ergebnisse", "englisch statt russisch"),
        "technical": ("zufällige anfragenummer", "kennung unseres dienstes"),
        "not_sent": ("werden nicht gesendet",),
        "server": ("kommen vom server, nicht von ihrem gerät",),
        "cache": ("10 minuten (haltestellen)", "1 minute (verbindungen)", "nicht mit ihnen"),
        "log": ("nur der zeitpunkt jeder anfrage",),
        "scope": ("nur fahrpläne",),
    },
    "it": {
        "fields": ("nome della stazione che digita", "codici e nomi", "data e l'ora"),
        "count_and_language": ("numero di risultati richiesti", "inglese al posto del russo"),
        "technical": ("numero di richiesta casuale", "identificativo del nostro servizio"),
        "not_sent": ("non vengono inviati",),
        "server": ("partono dal server, non dal suo dispositivo",),
        "cache": ("10 minuti (stazioni)", "1 minuto (collegamenti)", "non sono legate a lei"),
        "log": ("solo l'ora di ogni richiesta",),
        "scope": ("solo orari",),
    },
    "ru": {
        "fields": ("введённое название станции", "коды и названия", "дата и время отправления"),
        "count_and_language": ("число запрошенных результатов", "для русского — английский"),
        "technical": ("случайный номер запроса", "идентификатор нашего сервиса"),
        "not_sent": ("не передаются",),
        "server": ("запросы отправляет сервер, а не ваше устройство",),
        "cache": ("10 минут (станции)", "1 минуты (соединения)", "не связаны с вами"),
        "log": ("записывается только время каждого запроса",),
        "scope": ("только расписание",),
    },
}


def test_the_ojp_text_matches_the_requests_the_code_builds() -> None:
    """Station search: typed text, language, count (+ technical fields); trip search:
    the two stations (code and name), the departure, language, count. Nothing about the
    user (no Telegram ID, record number or name) can reach the request builders."""
    lir = set(inspect.signature(ojp_requests.location_information_request).parameters)
    tr = set(inspect.signature(ojp_requests.trip_request).parameters)
    technical = {"requestor_ref", "now", "message_id"}

    assert lir == {"text", "language", "number_of_results"} | technical
    trip_fields = {"origin_ref", "origin_name", "destination_ref", "destination_name"}
    assert tr == trip_fields | {"departure", "language", "number_of_results"} | technical
    # "English instead of Russian": the OJP language for the interface language "ru".
    assert service.OJP_LANGUAGE["ru"] == "en"
    for language in ("de", "fr", "it", "en"):
        assert service.OJP_LANGUAGE[language] == language


def test_the_ojp_text_matches_the_cache_and_the_request_log() -> None:
    assert cache.STATIONS_TTL == 600  # "10 minutes (stations)"
    assert cache.CONNECTIONS_TTL == 60  # "1 minute (connections)"
    # "Only the time of each request is written to the database".
    assert set(OjpRequestLog.__table__.columns.keys()) == {"id", "requested_at"}


# --- privacy: the app part matches the code ------------------------------------------------

_APP_FACTS: dict[str, tuple[str, ...]] = {
    "en": (
        "the launch data are not saved",
        "the app does not create a record",
        "the server does not store it",
        "only the number of your record, your telegram user id and its validity period",
        "after your data are deleted, the key no longer works",
        "not written to the database",
        "without the search text",
    ),
    "fr": (
        "les données de lancement ne sont pas enregistrées",
        "l'application ne crée pas d'enregistrement",
        "le serveur ne la stocke pas",
        "uniquement le numéro de votre enregistrement, votre identifiant telegram",
        "après la suppression de vos données, la clé ne fonctionne plus",
        "n'est pas écrit dans la base de données",
        "sans le texte de recherche",
    ),
    "de": (
        "die startdaten werden nicht gespeichert",
        "die app legt keinen eintrag an",
        "der server speichert ihn nicht",
        "nur die nummer ihres eintrags, ihre telegram-benutzer-id",
        "nach dem löschen ihrer daten funktioniert der schlüssel nicht mehr",
        "wird nicht in die datenbank geschrieben",
        "ohne den suchtext",
    ),
    "it": (
        "i dati di avvio non vengono salvati",
        "l'app non crea alcun record",
        "il server non la salva",
        "solo il numero del suo record, il suo id utente telegram",
        "dopo l'eliminazione dei suoi dati la chiave non funziona più",
        "non viene scritto nel database",
        "senza il testo della ricerca",
    ),
    "ru": (
        "данные запуска не сохраняются",
        "приложение запись не создаёт",
        "сервер его не хранит",
        "только номер вашей записи, идентификатор пользователя telegram",
        "после удаления ваших данных ключ перестаёт работать",
        "в базу данных не записывается",
        "без текста поиска",
    ),
}


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_privacy_app_part_describes_sign_in_session_and_logs(
    translator: Translator, language: str
) -> None:
    app = translator.t("privacy.miniapp", language, session_hours=12).lower()

    for fact in _APP_FACTS[language]:
        assert fact in app, fact


def test_the_app_text_matches_the_session_and_sign_in_code() -> None:
    # "Contains only the number of your record, your Telegram user ID and its validity".
    assert sessions._CLAIMS == {"v", "user_id", "telegram_user_id", "iat", "exp"}
    # "The app does not create a record": sign-in never creates a user.
    members = {name for name in vars(UserLookup) if not name.startswith("_")}
    assert members == {"open_app"}


# --- privacy: corrected texts ---------------------------------------------

# Per language: phrases the corrected texts must contain, and the earlier wording they must
# no longer contain (``initData`` sent "once"; only the ID used at sign-in; the count
# named "connections" only).
_APP_CORRECTIONS: dict[str, dict[str, tuple[str, ...]]] = {
    "en": {
        "present": (
            "each time it signs you in, that is, whenever it needs a new session",
            "uses only your telegram user id and language from them; the language is stored in "
            "your record",
            "in rare internal failures, the server's diagnostic log may contain values of the "
            "request, including the search text",
            "keeps its own logs is not yet determined",
        ),
        "absent": ("to the server once", "telegram user id from them;"),
    },
    "fr": {
        "present": (
            "à chaque connexion, c'est-à-dire chaque fois qu'elle a besoin d'une nouvelle session",
            "n'en utilise que votre identifiant telegram et votre langue ; la langue est conservée "
            "dans votre enregistrement",
            "le journal de diagnostic du serveur peut contenir des valeurs de la requête, y "
            "compris le texte de recherche",
            "tient ses propres journaux n'est pas encore déterminé",
        ),
        "absent": ("une fois au serveur", "que votre identifiant telegram ;"),
    },
    "de": {
        "present": (
            "bei jeder anmeldung an den server, also immer dann, wenn sie eine neue sitzung",
            "verwendet davon nur ihre telegram-benutzer-id und ihre sprache; die sprache wird in "
            "ihrem eintrag gespeichert",
            "kann das diagnoseprotokoll des servers werte der anfrage enthalten, auch den suchtext",
            "eigene protokolle führt, ist noch nicht festgelegt",
        ),
        "absent": ("einmal an den server", "nur ihre telegram-benutzer-id;"),
    },
    "it": {
        "present": (
            "a ogni accesso, cioè ogni volta che le serve una nuova sessione",
            "ne usa solo il suo id utente telegram e la lingua; la lingua viene salvata nel suo "
            "record",
            "il log diagnostico del server può contenere valori della richiesta, compreso il "
            "testo della ricerca",
            "tenga propri log non è ancora stabilito",
        ),
        "absent": ("una volta al server", "solo il suo id utente telegram;"),
    },
    "ru": {
        "present": (
            "при каждом входе, то есть всякий раз, когда ему нужна новая сессия",
            "использует из них только идентификатор пользователя telegram и язык; язык сохраняется "
            "в вашей записи",
            "диагностический журнал сервера может содержать значения запроса, в том числе "
            "текст поиска",
            "и как именно, пока не определено",
        ),
        "absent": ("один раз", "только идентификатор пользователя telegram;"),
    },
}

_TRAINS_CORRECTIONS: dict[str, dict[str, tuple[str, ...]]] = {
    "en": {
        "present": (
            "kept in the server's memory together with the search details",
            "this is the reuse period; it does not limit how long an entry stays in memory",
            "when the same search is made again",
            "when the memory for these answers is full",
            "when the server restarts",
        ),
        "absent": ("number of connections",),
    },
    "fr": {
        "present": (
            "gardées dans la mémoire du serveur avec les critères de recherche",
            "elle ne limite pas la durée pendant laquelle une entrée reste en mémoire",
            "lorsque la même recherche est refaite",
            "lorsque la mémoire prévue pour ces réponses est pleine",
            "lorsque le serveur redémarre",
        ),
        "absent": ("nombre de liaisons",),
    },
    "de": {
        "present": (
            "zusammen mit den suchangaben im arbeitsspeicher des servers gehalten",
            "sie begrenzt nicht, wie lange ein eintrag im arbeitsspeicher bleibt",
            "wenn dieselbe suche erneut gestellt wird",
            "wenn der speicher für diese antworten voll ist",
            "wenn der server neu startet",
        ),
        "absent": ("zahl der gewünschten verbindungen",),
    },
    "it": {
        "present": (
            "conservate nella memoria del server insieme ai parametri della ricerca",
            "non limita per quanto tempo una voce resta in memoria",
            "quando la stessa ricerca viene ripetuta",
            "quando la memoria per queste risposte è piena",
            "quando il server viene riavviato",
        ),
        "absent": ("numero di collegamenti",),
    },
    "ru": {
        "present": (
            "вместе с параметрами поиска хранятся в памяти сервера",
            "он не ограничивает, сколько запись остаётся в памяти",
            "когда тот же поиск выполняется снова",
            "когда память для таких ответов заполнена",
            "когда сервер перезапускается",
        ),
        "absent": ("число запрошенных соединений",),
    },
}


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_privacy_app_part_is_exact(translator: Translator, language: str) -> None:
    """Sign-in on every new session, only the Telegram ID used, diagnostic logs and the
    undetermined hosting logs named."""
    app = translator.t("privacy.miniapp", language, session_hours=12).lower()

    for phrase in _APP_CORRECTIONS[language]["present"]:
        assert phrase in app, phrase
    for phrase in _APP_CORRECTIONS[language]["absent"]:
        assert phrase not in app, phrase


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_privacy_trains_part_is_exact(translator: Translator, language: str) -> None:
    """The count is "results" (both searches send it); the cache TTL is a reuse period and
    the text names when expired entries actually go."""
    trains = translator.t("privacy.trains", language).lower()

    for phrase in _TRAINS_CORRECTIONS[language]["present"]:
        assert phrase in trains, phrase
    for phrase in _TRAINS_CORRECTIONS[language]["absent"]:
        assert phrase not in trains, phrase


def test_sign_in_uses_only_the_telegram_id_and_language_from_init_data() -> None:
    """Sign-in "uses only your Telegram user ID and language": the auth endpoint reads no
    other field of the verified launch data."""
    source = inspect.getsource(auth_router)
    assert set(re.findall(r"\bverified\.(\w+)", source)) == {"telegram_user_id", "language_code"}


def test_unhandled_errors_go_to_the_diagnostic_log() -> None:
    """The exception named in the text: an unhandled error is logged with its traceback,
    whose messages may carry request values."""
    source = inspect.getsource(errors._unhandled_exception_handler)
    assert "logger.exception(" in source


def test_both_ojp_searches_send_a_number_of_results() -> None:
    """The text says "number of results requested": station and trip searches both send it."""
    for builder in (ojp_requests.location_information_request, ojp_requests.trip_request):
        assert "number_of_results" in inspect.signature(builder).parameters


def test_an_expired_cache_entry_stays_until_it_is_removed() -> None:
    """The TTL is a reuse period: an expired entry is not served, but it stays in memory
    until the same key is asked again (or the cache is full, or the process ends)."""
    clock = [1000.0]
    ttl_cache: cache.TtlCache[str, str] = cache.TtlCache(
        ttl=60, max_entries=10, clock=lambda: clock[0]
    )

    async def scenario() -> None:
        async def load_first() -> str:
            return "first"

        async def load_second() -> str:
            return "second"

        assert await ttl_cache.get_or_load("key", load_first) == "first"
        clock[0] += 3600  # long past the TTL
        assert len(ttl_cache) == 1  # still in memory
        assert await ttl_cache.get_or_load("key", load_second) == "second"  # not served
        assert len(ttl_cache) == 1  # replaced on access

    asyncio.run(scenario())


def test_the_ojp_cache_has_no_timed_deletion() -> None:
    """The text names only access, a full cache and a restart as the moments an expired
    entry goes: the cache schedules no timer, sweep or sleep of its own."""
    source = inspect.getsource(cache)
    for timer in ("call_later", "call_at", "threading.Timer", "asyncio.sleep", "time.sleep"):
        assert timer not in source, timer


# --- all new texts: no commands, no promises, same keys and wording rules ------------------


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_new_texts_promise_only_what_is_implemented(translator: Translator, language: str) -> None:
    for key in APP_KEYS:
        text = load_catalog()[language][key]
        lowered = text.lower()
        for term in _NOT_YET_IMPLEMENTED[language]:
            assert term not in lowered, (key, term)
        assert _PROMISES_EVERYTHING[language] not in lowered, key
        assert not SLASH_COMMAND.search(text), key
        assert not _LEGAL_OR_ANONYMITY_CLAIMS.search(lowered), key
        assert not _INTERNAL_NAMES.search(lowered.replace("{session_hours}", "")), key


def test_new_keys_exist_in_every_language_with_the_same_placeholders() -> None:
    catalog = load_catalog()
    for key in APP_KEYS:
        placeholders = {
            language: set(re.findall(r"{(\w+)}", catalog[language][key]))
            for language in SUPPORTED_LANGUAGES
        }
        assert len({frozenset(p) for p in placeholders.values()}) == 1, key
    assert set(re.findall(r"{(\w+)}", catalog["en"]["privacy.miniapp"])) == {"session_hours"}


def test_no_user_text_in_any_language_names_a_slash_command() -> None:
    """Button-only navigation: no text of any locale tells the user to type a command."""
    for language, texts in load_catalog().items():
        for key, text in texts.items():
            assert not SLASH_COMMAND.search(text), (language, key)


def test_texts_differ_between_languages() -> None:
    catalog = load_catalog()
    for key in APP_KEYS:
        texts = {catalog[language][key] for language in SUPPORTED_LANGUAGES}
        assert len(texts) == len(SUPPORTED_LANGUAGES), key


# The label of the SBB button in the Mini App (miniapp/src/i18n/messages.ts,
# "trains.open_sbb"; checked there by src/components/ConnectionList.test.tsx).
_SBB_BUTTON = {
    "en": "“Open in SBB”",
    "fr": "« Ouvrir sur le site des CFF »",
    "de": "«Bei SBB öffnen»",
    "it": "«Apri sul sito FFS»",
    "ru": "«Открыть в SBB»",
}


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_privacy_trains_describes_the_sbb_link(translator: Translator, language: str) -> None:
    """The button opens www.sbb.ch with station names, date, time and site
    language in the address; the server logs only the target site (``/out``)."""
    trains = translator.t("privacy.trains", language)

    assert _SBB_BUTTON[language] in trains
    assert trains.count("www.sbb.ch") == 2


def test_the_out_redirect_logs_only_the_target_host() -> None:
    source = inspect.getsource(outbound_router)

    assert 'logger.info("Outbound redirect to %s", urlsplit(target).netloc)' in source
