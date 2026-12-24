"""The switches of the first release agree and the texts follow them.

* ``GET /api/v1/me`` says that flights / trains are available exactly when their endpoints
  would not refuse every search with 503 ``service_unavailable``;
* the bot's welcome, Help, Privacy and end of the search mention the app and its searches
  only while they are really there;
* ``MINIAPP_READY`` is on, but gives no app without ``MINIAPP_URL``; the GraphQL
  observations and the links to Aviasales stay off and amounts stay hidden.

Fakes only: no network, no PostgreSQL.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.bot import services as services_module
from app.bot.handlers import menu
from app.core.config import load_settings
from app.modules.flights.router import flights_available
from app.modules.i18n.languages import SUPPORTED_LANGUAGES
from app.modules.i18n.service import Translator, load_catalog
from app.modules.trains.router import trains_available
from tests.fakes import FAKE_SECRETS
from tests.test_bot_menu import expected_help, expected_privacy, make_bot
from tests.test_bot_privacy import (
    _INTERNAL_NAMES,
    _LEGAL_OR_ANONYMITY_CLAIMS,
    _PROMISES_EVERYTHING,
)

URL = "https://app.example.test/miniapp"
TELEGRAM_LIMIT = 4096
NEW_KEYS = (
    "welcome.intro_app",
    "help.text_app",
    "help.app_flights",
    "help.app_trains",
    "privacy.flights",
    "search.continue_in_app",
)
# The label of the Aviasales button (miniapp/src/i18n/messages.ts, "flights.partner.open").
AVIASALES_BUTTON = {
    "en": "“Open on Aviasales”",
    "fr": "« Ouvrir sur Aviasales »",
    "de": "«Auf Aviasales öffnen»",
    "it": "«Apri su Aviasales»",
    "ru": "«Открыть на Aviasales»",
}
# The button of the search link, as miniapp/src/i18n/messages.ts names it.
SEARCH_LINK_BUTTON = {
    "en": "“Continue to purchase on Aviasales”",
    "fr": "« Continuer vers l'achat sur Aviasales »",
    "de": "«Weiter zum Kauf auf Aviasales»",
    "it": "«Continua con l'acquisto su Aviasales»",
    "ru": "«Перейти к покупке на Aviasales»",
}
# Said of a partner link only: Travelpayouts gets the search, a commission is possible.
PARTNER_ONLY = {
    "en": ("Partner links: ", "commission"),
    "fr": ("Liens partenaires : ", "commission"),
    "de": ("Partnerlinks: ", "Provision"),
    "it": ("Link partner: ", "commissione"),
    "ru": ("Партнёрские ссылки: ", "комиссию"),
}
# "does not sell tickets" and "takes no payments", as every text with that claim says it.
NO_SALES = {
    "en": ("does not sell tickets", "not take payments"),
    "fr": ("ne vend pas de billets", "n'encaisse aucun paiement"),
    "de": ("verkauft keine tickets", "keine zahlungen entgegen"),
    "it": ("non vende biglietti", "non accetta pagamenti"),
    "ru": ("не продаёт билеты", "не принимает платежи"),
}
# Cached data, no offer, amounts possibly hidden.
CACHED = {
    "en": ("cached", "not an offer", "prices may be hidden"),
    "fr": ("en cache", "pas d'une offre", "prix peuvent être masqués"),
    "de": ("zwischengespeichert", "kein angebot", "preise können in der app ausgeblendet"),
    "it": ("cache", "non sono un'offerta", "prezzi possono essere nascosti"),
    "ru": ("кэшированы", "не предложение", "цены в приложении могут быть скрыты"),
}


@pytest.fixture(scope="module")
def t() -> Translator:
    return Translator(load_catalog(), strict=True)


# --- the availability the Mini App is told ---------------------------------------------------


@pytest.mark.parametrize("built", [True, False])
@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("name", ["flights", "trains"])
def test_available_needs_the_switch_and_the_service(name: str, enabled: bool, built: bool) -> None:
    check = {"flights": flights_available, "trains": trains_available}[name]
    state = SimpleNamespace(
        settings=SimpleNamespace(**{f"{name}_enabled": enabled}),
        **{name: object() if built else None},
    )
    assert check(state) is (enabled and built)


def test_nothing_is_available_without_an_app_state() -> None:
    assert flights_available(object()) is False
    assert trains_available(object()) is False


# --- the bot's texts -------------------------------------------------------------------------


def _services(*, app: bool, flights: bool, trains: bool, t: Translator) -> object:
    settings = load_settings(
        _env_file=None,
        app_env="test",
        miniapp_url=URL,
        flights_enabled=flights,
        trains_enabled=trains,
        **FAKE_SECRETS,
    )
    return services_module.BotServices(
        settings=settings, users=AsyncMock(), translator=t, miniapp_ready=app
    )


@pytest.mark.parametrize("app", [True, False])
@pytest.mark.parametrize("flights", [True, False])
@pytest.mark.parametrize("trains", [True, False])
@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_help_and_privacy_follow_the_switches(
    t: Translator, language: str, app: bool, flights: bool, trains: bool
) -> None:
    built = _services(app=app, flights=flights, trains=trains, t=t)

    assert menu.help_text(built, language) == expected_help(  # type: ignore[arg-type]
        t, language, miniapp=app, flights=flights, trains=trains
    )
    texts = menu.privacy_texts(built, language)  # type: ignore[arg-type]
    assert list(texts) == expected_privacy(t, language, trains=trains, flights=flights)
    for text in texts:
        assert 0 < len(text.encode("utf-16-le")) // 2 <= TELEGRAM_LIMIT
    assert ("Travelpayouts" in "".join(texts)) is flights


def test_the_three_privacy_messages_arrive_in_order_with_one_keyboard() -> None:
    with make_bot(flights_enabled=True) as bot:
        bot.run(bot.message("/start", language_code="fr"), bot.message("/privacy"))
        assert bot.telegram.sent_texts()[-3:] == expected_privacy(bot.t, "fr", flights=True)
        markups = [
            call.kwargs.get("reply_markup") for call in bot.telegram.send_message.await_args_list
        ][-3:]
        assert [markup is not None for markup in markups] == [False, False, True]


@pytest.mark.parametrize("ready", [True, False])
def test_the_welcome_mentions_the_app_only_with_its_button(ready: bool) -> None:
    with make_bot(miniapp_url=URL, miniapp_ready=ready) as bot:
        bot.run(bot.message("/start", language_code="it"))
        text = bot.telegram.sent_texts()[0]
        assert (bot.t.t("welcome.intro_app", "it") in text) is ready
        assert (bot.t.t("welcome.intro", "it") in text) is not ready


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_the_texts_promise_no_sale_and_name_the_real_buttons(t: Translator, language: str) -> None:
    for key in ("welcome.intro_app", "help.text_app", "privacy.flights"):
        for words in NO_SALES[language]:
            assert words in t.t(key, language).lower(), (key, words)
    flights = t.t("privacy.flights", language)
    for words in CACHED[language]:
        assert words in flights.lower(), words
    assert AVIASALES_BUTTON[language] in flights
    assert SEARCH_LINK_BUTTON[language] in flights
    # The ordinary link and the partner link are described apart.
    heading, commission = PARTNER_ONLY[language]
    ordinary, partner = flights.split(heading)
    assert commission not in ordinary
    assert commission in partner
    assert t.t("menu.open_miniapp", language) in t.t("search.continue_in_app", language)


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_the_new_texts_make_no_claim_the_project_cannot_keep(language: str) -> None:
    for key in NEW_KEYS:
        lowered = load_catalog()[language][key].lower()
        assert _PROMISES_EVERYTHING[language] not in lowered, key
        assert not _LEGAL_OR_ANONYMITY_CLAIMS.search(lowered), key
        assert not _INTERNAL_NAMES.search(lowered), key


def test_the_new_texts_exist_in_all_five_languages_and_differ() -> None:
    catalog = load_catalog()
    for key in NEW_KEYS:
        assert len({catalog[language][key] for language in SUPPORTED_LANGUAGES}) == 5, key


# --- what stays off --------------------------------------------------------------------------


def test_the_defaults_of_the_release_stay_off() -> None:
    settings = load_settings(_env_file=None, app_env="test", **FAKE_SECRETS)
    assert services_module.MINIAPP_READY is True
    assert settings.miniapp_url is None  # and so no button and no menu button
    assert settings.aviasales_search_links_enabled is False
    assert settings.flight_observations_enabled is False
    assert settings.flight_amounts_policy == "hidden"
    assert settings.partner_links_miniapp_enabled is False
