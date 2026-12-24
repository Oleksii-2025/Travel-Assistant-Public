"""Architecture guard and factory of Partner Links.

The rule: every request the application sends to the Travelpayouts Links API goes through
``PartnerLinksService``, which takes a slot of ``PostgresLinksBudget`` first. So, in
``backend/app`` (tests are not part of it):

* ``PartnerLinksClient`` is created only by ``PartnerLinksClient.from_settings`` (``cls(...)``
  there), and that is called only by ``PartnerLinksService.from_settings``; no other module
  imports the client class or its module except ``links_service``;
* ``create_links`` / ``create_link`` are called only in ``PartnerLinksService._send``, after
  ``self._acquire()``;
* ``PostgresLinksBudget`` and ``PartnerLinksService`` are created only in that factory, and
  the Links API address appears only in the client module;
* Wired for the Mini App only — outside the partner-link modules only
  ``app.main`` and ``app.modules.flights.links_router`` reach them, through ``PartnerLinks``
  alone (never the client, the service or the budget); the bot never does;
* The client never reaches the database (no SQLAlchemy, ``app.db`` or budget
  import); the shared pause is written only by ``PartnerLinksService._paused``, called
  only from ``_send`` when ``create_links`` raised ``LinksRateLimited``; the only budget
  implementation is ``PostgresLinksBudget`` (no local or in-memory fallback, no lock or
  timer kept in process memory); the factory's budget keeps the 80 / 60 s default; the
  Partner Links and Data API budgets never import each other.

The checks read syntax trees, with imports resolved and aliases followed, not the text.
Dynamic access (``importlib``, ``getattr`` with a computed name) is out of reach of a
static check; code review covers that. The factory itself is exercised with test settings,
an engine that never connects and a mock transport: no network, no database.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import ConfigurationError, load_settings
from app.core.errors import ProviderUnavailable
from app.db.session import Database
from app.modules.flights import links_service
from app.modules.flights.links_budget import MINUTE_LIMIT, UNAVAILABLE, PostgresLinksBudget
from app.modules.flights.links_client import CREATE_URL, PartnerLinksClient
from app.modules.flights.links_service import PartnerLinksService
from app.modules.flights.partner_links import PartnerLinkCache, TrafficSource
from tests.fakes import FAKE_SECRETS

APP_DIR = Path(__file__).resolve().parents[1] / "app"
CLIENT_MODULE = "app.modules.flights.links_client"
SERVICE_MODULE = "app.modules.flights.links_service"
BUDGET_MODULE = "app.modules.flights.links_budget"
CLIENT = "PartnerLinksClient"
SERVICE = "PartnerLinksService"
BUDGET = "PostgresLinksBudget"
FACTORY_SCOPE = (SERVICE, "from_settings")
CLIENT_FACTORY_SCOPE = (CLIENT, "from_settings")
SEND_SCOPE = (SERVICE, "_send")
# The partner-link modules themselves (they may name each other).
PARTNER_MODULES = {
    "app.modules.flights.partner_links",
    "app.modules.flights.search_url",
    "app.modules.flights.links_cooldown",
    CLIENT_MODULE,
    SERVICE_MODULE,
    BUDGET_MODULE,
}

TOKEN = FAKE_SECRETS["travelpayouts_api_token"]
TRS = 4242  # test value
MARKER = "777001"  # test value
SOURCE_HOST = "www.aviasales.com"  # test value only; not an approved host
PARTNER_HOST = "partner.example"  # test value only
SUB_ID = "telegram_miniapp"


# --- syntax-tree helpers ----------------------------------------------------------------


def _module_name(path: Path) -> str:
    return ".".join(path.relative_to(APP_DIR.parent).with_suffix("").parts)


def _app_modules() -> dict[str, ast.Module]:
    return {
        _module_name(path): ast.parse(path.read_text(encoding="utf-8"))
        for path in sorted(APP_DIR.rglob("*.py"))
    }


def _absolute(module: str, node: ast.ImportFrom) -> str:
    if node.level == 0:
        return node.module or ""
    package = module.split(".")
    base = package[: len(package) - node.level]
    return ".".join([*base, *([node.module] if node.module else [])])


def _bindings(module: str, tree: ast.Module, target_module: str, name: str) -> tuple[set, set]:
    """Local names bound to class ``name`` of ``target_module``, and to that module."""
    classes: set[str] = set()
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            source = _absolute(module, node)
            for alias in node.names:
                local = alias.asname or alias.name
                if source == target_module and alias.name in (name, "*"):
                    classes.add(local)
                elif f"{source}.{alias.name}" == target_module:
                    modules.add(local)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == target_module or target_module.startswith(alias.name + "."):
                    modules.add(alias.asname or alias.name.split(".")[0])
    return classes, modules


def _calls(tree: ast.Module) -> list[tuple[ast.Call, tuple[str, ...]]]:
    """Every call with the enclosing class/function names."""
    found: list[tuple[ast.Call, tuple[str, ...]]] = []

    def visit(node: ast.AST, scope: tuple[str, ...]) -> None:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = (*scope, node.name)
        if isinstance(node, ast.Call):
            found.append((node, scope))
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(tree, ())
    return found


def _names_class(func: ast.expr, classes: set[str], name: str) -> bool:
    if isinstance(func, ast.Name):
        return func.id in classes
    return isinstance(func, ast.Attribute) and func.attr == name


def client_violations(module: str, tree: ast.Module) -> list[str]:
    """Where ``module`` may create a ``PartnerLinksClient`` other than allowed."""
    classes, modules = _bindings(module, tree, CLIENT_MODULE, CLIENT)
    if module == CLIENT_MODULE:
        classes.add(CLIENT)
    elif (classes or modules) and module != SERVICE_MODULE:
        return [f"{module}: imports {CLIENT} or its module (only {SERVICE_MODULE} may)"]
    found: list[str] = []
    for call, scope in _calls(tree):
        func = call.func
        # PartnerLinksClient.from_settings(...) / links_client.PartnerLinksClient.from_settings
        if isinstance(func, ast.Attribute) and func.attr == "from_settings":
            if _names_class(func.value, classes, CLIENT) and (
                module != SERVICE_MODULE or scope != FACTORY_SCOPE
            ):
                found.append(f"{module}:{call.lineno}: {CLIENT}.from_settings outside the factory")
            continue
        direct = _names_class(func, classes, CLIENT)
        by_cls = (
            module == CLIENT_MODULE
            and isinstance(func, ast.Name)
            and func.id == "cls"
            and scope[:1] == (CLIENT,)
        )
        if direct:
            found.append(f"{module}:{call.lineno}: {CLIENT}(...) called directly")
        elif by_cls and scope != CLIENT_FACTORY_SCOPE:
            found.append(f"{module}:{call.lineno}: cls(...) outside {CLIENT}.from_settings")
    return found


def created_outside_factory(module: str, tree: ast.Module, source: str, name: str) -> list[str]:
    """Calls of class ``name`` (of module ``source``) anywhere but the service factory."""
    classes, _ = _bindings(module, tree, source, name)
    if module == source:
        classes.add(name)
    if module == SERVICE_MODULE and name == SERVICE:
        classes.add("cls")
    return [
        f"{module}:{call.lineno}: {name} created outside {SERVICE}.from_settings"
        for call, scope in _calls(tree)
        if _names_class(call.func, classes, name)
        and not (module == SERVICE_MODULE and scope == FACTORY_SCOPE)
    ]


def send_violations(module: str, tree: ast.Module) -> list[str]:
    """``create_links`` / ``create_link`` calls outside ``PartnerLinksService._send``."""
    return [
        f"{module}:{call.lineno}: {call.func.attr} called outside {SERVICE}._send"
        for call, scope in _calls(tree)
        if isinstance(call.func, ast.Attribute)
        and call.func.attr in ("create_links", "create_link")
        and not (module == SERVICE_MODULE and scope == SEND_SCOPE)
        # The client's own convenience wrapper: create_link -> create_links (same client).
        and not (module == CLIENT_MODULE and scope == (CLIENT, "create_link"))
    ]


def _method(tree: ast.Module, cls: str, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    owner = next(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == cls)
    return next(
        n
        for n in owner.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name
    )


# --- 1. the client is created only through the factory -----------------------------------


def test_partner_links_client_is_created_only_through_the_service_factory() -> None:
    modules = _app_modules()
    assert CLIENT_MODULE in modules and SERVICE_MODULE in modules
    found = [p for module, tree in modules.items() for p in client_violations(module, tree)]
    assert found == []


def test_the_factory_chain_exists_exactly_once() -> None:
    """The guard is not empty: the allowed calls exist exactly where they are allowed."""
    modules = _app_modules()
    factory = _method(modules[SERVICE_MODULE], SERVICE, "from_settings")
    client_factory_calls = [
        node
        for node in ast.walk(factory)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "from_settings"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == CLIENT
    ]
    assert len(client_factory_calls) == 1
    client_factory = _method(modules[CLIENT_MODULE], CLIENT, "from_settings")
    cls_calls = [
        node
        for node in ast.walk(client_factory)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "cls"
    ]
    assert len(cls_calls) == 1


# --- 2. the service needs a budget --------------------------------------------------------


class _AcquireOnly:
    """A budget that cannot share a pause after a 429: refused."""

    async def acquire(self, marker: int) -> None:
        return None


def test_the_service_constructor_requires_a_budget() -> None:
    parameter = inspect.signature(PartnerLinksService).parameters["budget"]
    assert parameter.default is inspect.Parameter.empty
    client = PartnerLinksClient(SecretStr(TOKEN), trs=TRS, marker=MARKER)
    try:
        with pytest.raises(TypeError):
            PartnerLinksService(client)  # type: ignore[call-arg]
        for missing in (None, object(), "budget", _AcquireOnly()):
            with pytest.raises(TypeError):
                PartnerLinksService(client, missing)  # type: ignore[arg-type]
    finally:
        asyncio.run(client.aclose())


# --- 3. the factory uses PostgresLinksBudget, and only there ------------------------------


def test_budget_and_service_are_created_only_in_the_factory() -> None:
    found = [
        problem
        for module, tree in _app_modules().items()
        for source, name in ((BUDGET_MODULE, BUDGET), (SERVICE_MODULE, SERVICE))
        for problem in created_outside_factory(module, tree, source, name)
    ]
    assert found == []


def test_the_factory_passes_a_postgres_budget_and_nothing_else() -> None:
    factory = _method(_app_modules()[SERVICE_MODULE], SERVICE, "from_settings")
    budgets = [
        node
        for node in ast.walk(factory)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == BUDGET
    ]
    assert len(budgets) == 1
    services = [
        node
        for node in ast.walk(factory)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "cls"
    ]
    assert len(services) == 1 and budgets[0] in list(ast.walk(services[0]))


# --- 4. no other production path to the Links API ----------------------------------------


def test_create_links_is_called_only_by_the_service_after_the_budget() -> None:
    modules = _app_modules()
    found = [p for module, tree in modules.items() for p in send_violations(module, tree)]
    assert found == []
    send = _method(modules[SERVICE_MODULE], SERVICE, "_send")
    statements = [ast.unparse(statement) for statement in send.body]
    acquire_at = next(i for i, code in enumerate(statements) if "self._acquire()" in code)
    create_at = next(i for i, code in enumerate(statements) if ".create_links(" in code)
    assert acquire_at < create_at
    assert statements[acquire_at] == "await self._acquire()"


def test_the_links_api_address_is_only_in_the_client() -> None:
    marker = "travelpayouts.com/links"
    holders = sorted(
        _module_name(path)
        for path in APP_DIR.rglob("*.py")
        if marker in path.read_text(encoding="utf-8")
    )
    assert holders == [CLIENT_MODULE]
    assert CREATE_URL.startswith("https://api.travelpayouts.com/links/")


ROUTER_MODULE = "app.modules.flights.links_router"


def test_the_service_is_wired_only_into_the_mini_app_endpoint() -> None:
    """Exactly one route is wired: ``create_app`` builds
    ``PartnerLinks`` and ``links_router`` uses it. Nothing else outside the partner-link
    modules reaches the client, the service or the budget, by import or by name; the
    service class, the client class and the budget class are not named there at all."""
    links_modules = {CLIENT_MODULE, SERVICE_MODULE, BUDGET_MODULE}

    def uses_links(node: ast.AST) -> bool:
        if isinstance(node, ast.ImportFrom):
            if (node.module or "") in links_modules:
                return True
            # ``from app.modules.flights import links_service`` (the module itself).
            return node.module == "app.modules.flights" and any(
                f"app.modules.flights.{alias.name}" in links_modules for alias in node.names
            )
        if isinstance(node, ast.Import):
            return any(alias.name in links_modules for alias in node.names)
        return isinstance(node, ast.Name) and node.id in (CLIENT, SERVICE, BUDGET)

    modules = _app_modules()
    users = sorted(
        module
        for module, tree in modules.items()
        if module not in PARTNER_MODULES and any(uses_links(n) for n in ast.walk(tree))
    )
    # app.db.models registers the budget's table model (migration metadata) only.
    assert users == ["app.db.models", "app.main", ROUTER_MODULE]
    models = ast.unparse(modules["app.db.models"])
    assert SERVICE not in models and CLIENT not in models and BUDGET not in models
    for module in ("app.main", ROUTER_MODULE):
        tree = modules[module]
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        names |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        assert not names & {CLIENT, SERVICE, BUDGET, "TELEGRAM_BOT", "get_links"}, module
        imported = {
            (node.module, alias.name)
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module in links_modules
            for alias in node.names
        }
        assert imported == {(SERVICE_MODULE, "PartnerLinks")}, module
    assert not [m for m in users if m.startswith("app.bot")]


# --- the checkers catch violations ---------------------------------------------------------

OTHER = "app.modules.flights.router"


@pytest.mark.parametrize(
    ("module", "source"),
    [
        (OTHER, "from app.modules.flights.links_client import PartnerLinksClient\n"),
        (OTHER, "from app.modules.flights import links_client\n"),
        (OTHER, "import app.modules.flights.links_client as lc\nlc.PartnerLinksClient(t)\n"),
        (
            SERVICE_MODULE,
            "from app.modules.flights.links_client import PartnerLinksClient\n"
            "def helper():\n    return PartnerLinksClient(t, trs=1, marker='1')\n",
        ),
        (
            SERVICE_MODULE,
            "from app.modules.flights.links_client import PartnerLinksClient as C\n"
            "class PartnerLinksService:\n"
            "    @classmethod\n    def from_settings(cls, s, d):\n        return C(t)\n",
        ),
        (
            SERVICE_MODULE,
            "from app.modules.flights.links_client import PartnerLinksClient\n"
            "def other(s):\n    return PartnerLinksClient.from_settings(s)\n",
        ),
        (
            CLIENT_MODULE,
            "class PartnerLinksClient:\n"
            "    @classmethod\n    def build(cls):\n        return cls()\n",
        ),
        (CLIENT_MODULE, "def make():\n    return PartnerLinksClient(t)\n"),
    ],
)
def test_the_client_checker_catches_violations(module: str, source: str) -> None:
    assert client_violations(module, ast.parse(source)) != []


@pytest.mark.parametrize(
    ("module", "source"),
    [
        (OTHER, "async def f(client):\n    await client.create_links(['u'], sub_id='s')\n"),
        (
            SERVICE_MODULE,
            "class PartnerLinksService:\n"
            "    async def get_links(self):\n"
            "        await self._client.create_links([], sub_id='s')\n",
        ),
        (OTHER, "async def f(client):\n    await client.create_link('u', sub_id='s')\n"),
    ],
)
def test_the_send_checker_catches_violations(module: str, source: str) -> None:
    assert send_violations(module, ast.parse(source)) != []


_IMPORT_BUDGET = "from app.modules.flights.links_budget import PostgresLinksBudget\n"
_IMPORT_SERVICE = "from app.modules.flights.links_service import PartnerLinksService\n"


@pytest.mark.parametrize(
    ("module", "source", "name"),
    [
        (OTHER, _IMPORT_BUDGET + "PostgresLinksBudget(d)\n", BUDGET),
        (
            OTHER,
            "from app.modules.flights import links_budget\nlinks_budget.PostgresLinksBudget(d)\n",
            BUDGET,
        ),
        (OTHER, _IMPORT_SERVICE + "PartnerLinksService(c, b)\n", SERVICE),
        (
            SERVICE_MODULE,
            _IMPORT_BUDGET + "class PartnerLinksService:\n"
            "    def other(self):\n        return PostgresLinksBudget(d)\n",
            BUDGET,
        ),
        (
            SERVICE_MODULE,
            "class PartnerLinksService:\n"
            "    @classmethod\n    def other(cls):\n        return cls(c, b)\n",
            SERVICE,
        ),
    ],
)
def test_the_factory_checker_catches_violations(module: str, source: str, name: str) -> None:
    owner = BUDGET_MODULE if name == BUDGET else SERVICE_MODULE
    assert created_outside_factory(module, ast.parse(source), owner, name) != []


# --- 5.–7. the switch and the factory at run time -----------------------------------------


# The factory builds the service of one source's project (here the Mini
# App's); the other project stays off. Per-project separation: test_flights_links_projects.
MINIAPP = TrafficSource.TELEGRAM_MINIAPP


def _settings(**values: Any) -> Any:
    base: dict[str, Any] = {
        "partner_links_miniapp_enabled": True,
        "travelpayouts_api_token": TOKEN,
        "travelpayouts_miniapp_trs": TRS,
        "travelpayouts_miniapp_marker": MARKER,
        "database_url": FAKE_SECRETS["database_url"],
    }
    base.update(values)
    return load_settings(_env_file=None, **{k: v for k, v in base.items() if v is not None})


@pytest.fixture
def database() -> Any:
    """An engine that is never used: creating it opens no connection."""
    db = Database.from_settings(_settings())
    try:
        yield db
    finally:
        db.dispose()


@pytest.fixture
def nothing_may_be_built(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fails the test if the factory builds a client or a budget."""
    built: list[str] = []

    def refuse(name: str) -> Any:
        def build(*_: object, **__: object) -> Any:
            built.append(name)
            raise AssertionError(f"{name} must not be built")

        return build

    monkeypatch.setattr(PartnerLinksClient, "from_settings", classmethod(refuse(CLIENT)))
    monkeypatch.setattr(links_service, BUDGET, refuse(BUDGET))
    monkeypatch.setattr(links_service.PartnerLinksService, "__init__", refuse(SERVICE))
    return built


def test_the_switch_is_off_by_default() -> None:
    defaults = load_settings(_env_file=None)
    assert defaults.partner_links_enabled is False
    assert defaults.partner_links_bot_enabled is False
    assert defaults.partner_links_miniapp_enabled is False
    assert defaults.partner_links_web_enabled is False
    assert _settings(partner_links_miniapp_enabled=None).partner_links_miniapp_enabled is False


@pytest.mark.parametrize("value", ["", "false", "0", "no", "off"])
@pytest.mark.parametrize(
    "switch", [f"PARTNER_LINKS_{p}_ENABLED" for p in ("BOT", "MINIAPP", "WEB")]
)
def test_the_switch_stays_off_unless_set_explicitly(
    monkeypatch: pytest.MonkeyPatch, value: str, switch: str
) -> None:
    monkeypatch.setenv(switch, value)
    assert getattr(load_settings(_env_file=None), switch.lower()) is False


@pytest.mark.parametrize("source", list(TrafficSource))
def test_switch_off_builds_no_client_no_budget_no_service(
    database: Database, nothing_may_be_built: list[str], source: TrafficSource
) -> None:
    complete = {  # complete configurations of both projects, both switches off
        "partner_links_miniapp_enabled": None,
        "travelpayouts_bot_trs": TRS + 1,
        "travelpayouts_bot_marker": "777002",
    }
    settings = _settings(**complete)
    assert PartnerLinksService.from_settings(settings, database, source=source) is None
    assert nothing_may_be_built == []


@pytest.mark.parametrize(
    "change",
    [
        {"travelpayouts_api_token": None},
        {"travelpayouts_api_token": SecretStr("fake token")},  # header-unsafe
        {"travelpayouts_miniapp_marker": None},
        {"travelpayouts_miniapp_trs": None},
        {"travelpayouts_miniapp_marker": "0123"},  # would silently become another marker
        {"travelpayouts_miniapp_marker": "abc"},
        {"travelpayouts_miniapp_marker": " 777001"},
        {"travelpayouts_miniapp_marker": "9" * 5000},  # never a ValueError from int()
        {"travelpayouts_miniapp_trs": "1" * 5000},
        {"database_url": None},
    ],
)
def test_an_incomplete_configuration_is_an_error_and_builds_nothing(
    database: Database,
    nothing_may_be_built: list[str],
    change: dict[str, Any],
) -> None:
    """With the switch on, never a silent switch-off. ``Settings`` refuses
    the configuration when it is loaded; settings made any other way (here a copy without
    validation) are refused by the factory, before anything is built."""
    with pytest.raises(ConfigurationError, match="PARTNER_LINKS_MINIAPP_ENABLED is on"):
        _settings(**change)
    unchecked = _settings().model_copy(update=change)
    with pytest.raises(ConfigurationError, match="PARTNER_LINKS_MINIAPP_ENABLED is on") as caught:
        PartnerLinksService.from_settings(unchecked, database, source=MINIAPP)
    assert nothing_may_be_built == []
    assert TOKEN not in str(caught.value) and MARKER not in str(caught.value)


@pytest.mark.parametrize("db", [None, object(), "postgresql://x"])
def test_no_database_is_an_error_and_builds_nothing(
    db: object, nothing_may_be_built: list[str]
) -> None:
    with pytest.raises(ConfigurationError, match="no database"):
        PartnerLinksService.from_settings(_settings(), db, source=MINIAPP)  # type: ignore[arg-type]
    assert nothing_may_be_built == []


def test_a_complete_configuration_builds_the_service_over_postgres(database: Database) -> None:
    requests: list[httpx.Request] = []
    transport = httpx.MockTransport(lambda r: requests.append(r) or httpx.Response(500))

    async def main() -> None:
        service = PartnerLinksService.from_settings(
            _settings(), database, source=MINIAPP, transport=transport
        )
        assert isinstance(service, PartnerLinksService)
        async with service:
            assert type(service._budget) is PostgresLinksBudget
            assert service._budget._database is database
            assert service._budget._per_minute == MINUTE_LIMIT == 80
            assert isinstance(service._client, PartnerLinksClient)
            assert service._client.marker == int(MARKER) and service._client.trs == TRS
            assert TOKEN not in repr(service) and TOKEN not in repr(service._client)
        assert service._client.is_closed

    asyncio.run(main())
    assert requests == []  # building sends nothing


# --- 8. an unavailable budget means no HTTP POST -------------------------------------------


class _BrokenDatabase:
    """Stands in for the database: every session fails, as when PostgreSQL is down."""

    def sessionmaker(self) -> Any:
        raise ConnectionError("database down")


class _FailingBudget:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    async def acquire(self, marker: int) -> None:
        self.calls += 1
        raise self.error

    async def pause(self, marker: int, retry_after: object) -> int:
        raise AssertionError("no 429 without a POST")


@pytest.mark.parametrize(
    "budget",
    [
        PostgresLinksBudget(_BrokenDatabase()),  # type: ignore[arg-type]
        _FailingBudget(ProviderUnavailable("travelpayouts_links", UNAVAILABLE)),
        _FailingBudget(RuntimeError("unexpected")),
    ],
)
def test_an_unavailable_budget_sends_no_post(budget: Any) -> None:
    requests: list[httpx.Request] = []
    transport = httpx.MockTransport(lambda r: requests.append(r) or httpx.Response(500))
    sources = frozenset({SOURCE_HOST})

    async def main() -> None:
        client = PartnerLinksClient(
            SecretStr(TOKEN),
            trs=TRS,
            marker=MARKER,
            source_hosts=sources,
            partner_hosts=frozenset({PARTNER_HOST}),
            transport=transport,
        )
        cache = PartnerLinkCache(source_hosts=sources, partner_hosts=frozenset({PARTNER_HOST}))
        async with PartnerLinksService(client, budget, cache) as service:
            with pytest.raises(ProviderUnavailable) as caught:
                await service.get_links(
                    [f"https://{SOURCE_HOST}/search/ZRH1607PAR1"], sub_id=SUB_ID
                )
            assert caught.value.reason == UNAVAILABLE

    asyncio.run(main())
    assert requests == []
    assert getattr(budget, "calls", 1) == 1


# --- the client never reaches PostgreSQL; the pause only after a 429 -------

DATA_API_MODULES = {
    "app.modules.flights.budget",
    "app.modules.flights.client",
    "app.modules.flights.service",
    "app.modules.flights.router",
}
LINKS_MODULES = {CLIENT_MODULE, SERVICE_MODULE, BUDGET_MODULE}


def _imported(module: str, tree: ast.Module) -> set[str]:
    """Every module ``module`` imports (``from x import y`` gives ``x`` and ``x.y``)."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = _absolute(module, node)
            found.add(base)
            found.update(f"{base}.{alias.name}" for alias in node.names)
    return found


def test_the_links_client_never_reaches_the_database() -> None:
    imported = _imported(CLIENT_MODULE, _app_modules()[CLIENT_MODULE])
    for forbidden in ("sqlalchemy", "psycopg", "app.db", BUDGET_MODULE, *DATA_API_MODULES):
        assert not any(
            name == forbidden or name.startswith(forbidden + ".") for name in imported
        ), forbidden


def pause_violations(module: str, tree: ast.Module) -> list[str]:
    """In the Partner Links modules (and any module importing them): ``.pause(...)`` calls
    outside ``PartnerLinksService._paused`` and ``_paused`` calls outside ``_send``. The
    Data API client has its own, unrelated ``pause`` / ``_paused`` and is not checked."""
    if module not in LINKS_MODULES and not _imported(module, tree) & LINKS_MODULES:
        return []
    allowed = {"pause": (SERVICE, "_paused"), "_paused": SEND_SCOPE}
    return [
        f"{module}:{call.lineno}: {call.func.attr} outside {'.'.join(allowed[call.func.attr])}"
        for call, scope in _calls(tree)
        if isinstance(call.func, ast.Attribute)
        and call.func.attr in allowed
        and not (module == SERVICE_MODULE and scope == allowed[call.func.attr])
    ]


def test_the_shared_pause_is_written_only_after_a_429() -> None:
    modules = _app_modules()
    assert [v for m, t in modules.items() for v in pause_violations(m, t)] == []
    send = _method(modules[SERVICE_MODULE], SERVICE, "_send")
    (handler_try,) = [n for n in ast.walk(send) if isinstance(n, ast.Try)]
    # The POST is the only statement of the try; only the 429 writes the shared pause.
    assert [ast.unparse(n) for n in handler_try.body] == [
        "outcomes = await self._client.create_links(batch, sub_id=sub_id)"
    ]
    handler, other = handler_try.handlers
    assert ast.unparse(handler.type) == "LinksRateLimited"
    assert [ast.unparse(n) for n in other.body] == ["self._cooldown.after(failure)", "raise"]
    assert "await self._paused(limited)" in ast.unparse(handler)
    paused = ast.unparse(_method(modules[SERVICE_MODULE], SERVICE, "_paused"))
    assert "await self._budget.pause(self._client.marker, limited.retry_after_hint)" in paused


@pytest.mark.parametrize(
    ("module", "source"),
    [
        (
            SERVICE_MODULE,
            "class PartnerLinksService:\n    async def get_links(self):\n"
            "        await self._budget.pause(1, None)\n",
        ),
        (CLIENT_MODULE, "async def f(budget):\n    await budget.pause(1, None)\n"),
        (OTHER, _IMPORT_SERVICE + "async def f(service):\n    await service._paused(e)\n"),
        (OTHER, _IMPORT_BUDGET + "async def f(budget):\n    await budget.pause(1, None)\n"),
    ],
)
def test_the_pause_checker_catches_violations(module: str, source: str) -> None:
    assert pause_violations(module, ast.parse(source)) != []


def test_there_is_no_local_or_in_memory_budget() -> None:
    """The only budget class is PostgresLinksBudget; the budget and service modules keep
    no lock, counter or timer of their own (everything is in PostgreSQL)."""
    tree = _app_modules()[BUDGET_MODULE]
    implementations = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
        and not any(ast.unparse(base) == "Protocol" for base in node.bases)
        and any(
            isinstance(item, ast.AsyncFunctionDef) and item.name in ("acquire", "pause")
            for item in node.body
        )
    }
    assert implementations == {BUDGET}
    for module in (BUDGET_MODULE, SERVICE_MODULE):
        imported = _imported(module, _app_modules()[module])
        for forbidden in ("threading", "asyncio", "time", "collections.deque"):
            assert forbidden not in imported, (module, forbidden)


def test_the_links_and_data_api_budgets_never_import_each_other() -> None:
    modules = _app_modules()
    for module in LINKS_MODULES:
        imported = _imported(module, modules[module])
        assert not imported & DATA_API_MODULES, module
    for module in DATA_API_MODULES & set(modules):
        imported = _imported(module, modules[module])
        assert not imported & LINKS_MODULES, module
