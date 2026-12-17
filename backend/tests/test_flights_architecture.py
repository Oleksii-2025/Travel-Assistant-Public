"""Architecture guard: in ``app/`` a ``TravelpayoutsClient`` is created only by
``FlightsService.from_settings``.

The check reads the syntax tree of every module under ``backend/app`` (tests are not part of
it), with imports resolved and aliases followed, not the text: only
``app/modules/flights/service.py`` may import ``TravelpayoutsClient`` or its module, and there
the only call of the class is inside ``FlightsService.from_settings``. The client module
itself never instantiates the class. Dynamic access (``importlib``, ``getattr`` with a computed
name) is out of reach of a static check; code review covers that.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1] / "app"
CLIENT_MODULE = "app.modules.flights.client"
SERVICE_MODULE = "app.modules.flights.service"
CLASS = "TravelpayoutsClient"
ALLOWED_SCOPE = ("FlightsService", "from_settings")


def _module_name(path: Path) -> str:
    """Dotted name; a package keeps its ``__init__`` so relative imports resolve alike."""
    return ".".join(path.relative_to(APP_DIR.parent).with_suffix("").parts)


def _absolute(module: str, node: ast.ImportFrom) -> str:
    """The absolute module of ``from ... import`` (relative imports resolved)."""
    if node.level == 0:
        return node.module or ""
    package = module.split(".")
    base = package[: len(package) - node.level]
    return ".".join([*base, *([node.module] if node.module else [])])


def _bindings(module: str, tree: ast.Module) -> tuple[set[str], set[str]]:
    """Local names bound to the client class and to its module."""
    classes: set[str] = set()
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            source = _absolute(module, node)
            for alias in node.names:
                name = alias.asname or alias.name
                if source == CLIENT_MODULE and alias.name in (CLASS, "*"):
                    classes.add(name)
                elif f"{source}.{alias.name}" == CLIENT_MODULE:
                    modules.add(name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == CLIENT_MODULE or CLIENT_MODULE.startswith(alias.name + "."):
                    modules.add(alias.asname or alias.name.split(".")[0])
    return classes, modules


def _refers_to_class(node: ast.expr, classes: set[str]) -> bool:
    if isinstance(node, ast.Name):
        return node.id in classes
    # client.TravelpayoutsClient, app.modules.flights.client.TravelpayoutsClient, ...
    return isinstance(node, ast.Attribute) and node.attr == CLASS


def violations(module: str, source: str) -> list[str]:
    """Where ``module`` (its ``source``) may create a client other than allowed."""
    tree = ast.parse(source)
    classes, modules = _bindings(module, tree)
    if module == CLIENT_MODULE:
        classes.add(CLASS)
    elif (classes or modules) and module != SERVICE_MODULE:
        return [f"{module}: imports {CLASS} or its module (only {SERVICE_MODULE} may)"]
    found: list[str] = []

    def visit(node: ast.AST, scope: tuple[str, ...]) -> None:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = (*scope, node.name)
        if isinstance(node, ast.Call):
            func = node.func
            creates = _refers_to_class(func, classes) or (
                module == CLIENT_MODULE
                and isinstance(func, ast.Name)
                and func.id == "cls"
                and scope[:1] == (CLASS,)
            )
            if creates and (module != SERVICE_MODULE or scope != ALLOWED_SCOPE):
                found.append(
                    f"{module}:{node.lineno}: {CLASS} created outside FlightsService.from_settings"
                )
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(tree, ())
    return found


def test_travelpayouts_client_is_created_only_by_the_flights_service() -> None:
    modules = {_module_name(path): path for path in APP_DIR.rglob("*.py")}
    assert CLIENT_MODULE in modules and SERVICE_MODULE in modules
    found = [
        problem
        for module, path in sorted(modules.items())
        for problem in violations(module, path.read_text(encoding="utf-8"))
    ]
    assert found == [], "TravelpayoutsClient must be created only in FlightsService.from_settings"


def test_the_service_does_create_the_client_in_its_factory() -> None:
    """The guard is not empty: the allowed call exists exactly once where it is allowed."""
    tree = ast.parse((APP_DIR / "modules" / "flights" / "service.py").read_text("utf-8"))
    factory = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef) and node.name == "FlightsService"
    )
    method = next(
        node
        for node in factory.body
        if isinstance(node, ast.FunctionDef) and node.name == "from_settings"
    )
    calls = [
        node
        for node in ast.walk(method)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == CLASS
    ]
    assert len(calls) == 1
    everywhere = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == CLASS
    ]
    assert len(everywhere) == 1


# --- The checker itself catches violations ---

OTHER = "app.bot.handlers.search"


@pytest.mark.parametrize(
    ("module", "source"),
    [
        (OTHER, "from app.modules.flights.client import TravelpayoutsClient\n"),
        (
            OTHER,
            "from app.modules.flights.client import TravelpayoutsClient as C\nC(t, market=m)\n",
        ),
        (OTHER, "from app.modules.flights import client\nclient.TravelpayoutsClient(t)\n"),
        (OTHER, "import app.modules.flights.client as c\n"),
        (OTHER, "from app.modules.flights.client import *\n"),
        ("app.modules.flights.router", "from .client import TravelpayoutsClient\n"),
        ("app.modules.flights.router", "from . import client\n"),
        (
            SERVICE_MODULE,
            "from app.modules.flights.client import TravelpayoutsClient\n"
            "CLIENT = TravelpayoutsClient(t, market=m)\n",
        ),
        (
            SERVICE_MODULE,
            "from app.modules.flights.client import TravelpayoutsClient as C\n"
            "def helper(s):\n    return C(t, market=m)\n",
        ),
        (
            SERVICE_MODULE,
            "from app.modules.flights.client import TravelpayoutsClient\n"
            "class FlightsService:\n    def build(self):\n"
            "        return TravelpayoutsClient(t, market=m)\n",
        ),
        (CLIENT_MODULE, "class TravelpayoutsClient:\n    pass\nCLIENT = TravelpayoutsClient(t)\n"),
        (
            CLIENT_MODULE,
            "class TravelpayoutsClient:\n    @classmethod\n    def make(cls):\n"
            "        return cls(t, market=m)\n",
        ),
    ],
)
def test_checker_finds_violations(module: str, source: str) -> None:
    assert violations(module, source) != []


def test_checker_accepts_the_allowed_forms() -> None:
    service = (
        "from app.modules.flights.client import TravelpayoutsClient\n"
        "class FlightsService:\n"
        "    def __init__(self, client: TravelpayoutsClient) -> None: ...\n"
        "    @classmethod\n"
        "    def from_settings(cls, s):\n"
        "        return cls(TravelpayoutsClient(t, market=m))\n"
    )
    client = "class TravelpayoutsClient:\n    def __init__(self, t, *, market): ...\n"
    assert violations(SERVICE_MODULE, service) == []
    assert violations(CLIENT_MODULE, client) == []
    assert violations(OTHER, "from app.modules.flights.service import FlightsService\n") == []


# --- Shared request budget, single flight, markets ---

FLIGHTS_DIR = APP_DIR / "modules" / "flights"


def _function(path: Path, cls: str, name: str) -> ast.AsyncFunctionDef | ast.FunctionDef:
    tree = ast.parse(path.read_text("utf-8"))
    owner = next(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == cls)
    return next(
        n
        for n in owner.body
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == name
    )


def _self_calls(node: ast.AST) -> list[tuple[int, str]]:
    """``(line, dotted name)`` of every ``self.<...>(...)`` call, in source order."""
    found: list[tuple[int, str]] = []
    for call in ast.walk(node):
        if isinstance(call, ast.Call):
            parts: list[str] = []
            target: ast.expr = call.func
            while isinstance(target, ast.Attribute):
                parts.append(target.attr)
                target = target.value
            if isinstance(target, ast.Name) and target.id == "self" and parts:
                found.append((call.lineno, ".".join(reversed(parts))))
    return sorted(found)


def test_the_client_takes_the_budget_before_it_sends() -> None:
    """``month_matrix`` awaits ``self._budget.acquire()`` before ``self._exchange``, and
    ``_exchange`` (the only code that sends) is called from nowhere else."""
    client_path = FLIGHTS_DIR / "client.py"
    calls = [name for _, name in _self_calls(_function(client_path, CLASS, "month_matrix"))]
    assert "_budget.acquire" in calls and "_exchange" in calls
    assert calls.index("_budget.acquire") < calls.index("_exchange")
    tree = ast.parse(client_path.read_text("utf-8"))
    senders = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr == "_exchange"
        and isinstance(node.ctx, ast.Load)
    ]
    assert len(senders) == 1
    stream_calls = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr in {"stream", "get", "send", "request"}
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "_http"
    ]
    assert len(stream_calls) == 1  # one place that talks to Travelpayouts


def test_the_budget_is_built_only_by_the_flights_service_factory() -> None:
    """``PostgresTravelpayoutsBudget`` is created only in ``FlightsService.from_settings``;
    nothing else in ``app/`` builds a client or a budget of its own."""
    hits: list[str] = []
    for path in APP_DIR.rglob("*.py"):
        tree = ast.parse(path.read_text("utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "PostgresTravelpayoutsBudget"
            ):
                hits.append(f"{path.relative_to(APP_DIR).as_posix()}:{node.lineno}")
    factory = _function(FLIGHTS_DIR / "service.py", "FlightsService", "from_settings")
    lines = {
        node.lineno
        for node in ast.walk(factory)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "PostgresTravelpayoutsBudget"
    }
    assert len(hits) == 1 and hits == [f"modules/flights/service.py:{min(lines)}"]


def test_the_router_reaches_neither_the_client_nor_the_budget() -> None:
    tree = ast.parse((FLIGHTS_DIR / "router.py").read_text("utf-8"))
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    imported |= {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    for module in (
        CLIENT_MODULE,
        "app.modules.flights.budget",
        "app.db",
        "app.db.session",
        "httpx",
        "sqlalchemy",
    ):
        assert module not in imported, module
    names = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    for private in (
        "_month_matrix",
        "_month_matrix_shared",
        "_month_matrix_cached",
        "_cache",
        "_client",
        "_budget",
        "_exchange",
    ):
        assert private not in names, private


def test_the_service_routes_estimates_through_the_cache_and_single_flight() -> None:
    """estimate → _month_matrix_cached → _month_matrix_shared → _month_matrix."""
    estimate = _function(FLIGHTS_DIR / "service.py", "FlightsService", "estimate")
    calls = [name for _, name in _self_calls(estimate)]
    assert "_month_matrix_cached" in calls
    assert "_month_matrix_shared" not in calls and "_month_matrix" not in calls
    cached = _function(FLIGHTS_DIR / "service.py", "FlightsService", "_month_matrix_cached")
    cached_calls = [name for _, name in _self_calls(cached)]
    assert "_month_matrix_shared" in cached_calls and "_month_matrix" not in cached_calls
    shared = _function(FLIGHTS_DIR / "service.py", "FlightsService", "_month_matrix_shared")
    assert "_month_matrix" in [name for _, name in _self_calls(shared)]


def test_without_a_database_there_is_no_flights_service() -> None:
    from app.core.config import load_settings
    from app.modules.flights.service import FlightsService

    settings = load_settings(
        _env_file=None,
        app_env="test",
        travelpayouts_api_token="fake-travelpayouts-token-for-tests-0002",
        travelpayouts_market="ch",
        flights_enabled=True,
    )
    assert FlightsService.from_settings(settings) is None
    assert FlightsService.from_settings(settings, None) is None


def test_create_app_builds_flights_only_over_a_database() -> None:
    """``main.py`` passes the application's ``Database`` to the factory and builds no
    service without one."""
    tree = ast.parse((APP_DIR / "main.py").read_text("utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "from_settings"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "FlightsService"
    ]
    assert len(calls) == 1
    (call,) = calls
    assert [ast.unparse(arg) for arg in call.args] == ["settings", "database"]
    assert call.keywords == []  # no test budget and no transport in the application


def test_flights_are_off_by_default_and_need_an_explicit_market() -> None:
    from app.core.config import load_settings
    from app.modules.flights.markets import ACCEPTED_MARKETS

    defaults = load_settings(_env_file=None)
    assert defaults.flights_enabled is False
    assert defaults.travelpayouts_market is None  # no default market, also not "ch"
    assert frozenset({"ch"}) == ACCEPTED_MARKETS  # One market


def test_no_market_fallback_in_the_flights_code() -> None:
    """No module picks a market by itself: no string literal equal to a market value is
    used outside ``markets.py`` (where the accepted list lives)."""
    from app.modules.flights.markets import ACCEPTED_MARKETS

    candidates = ACCEPTED_MARKETS | {"at", "fr", "it", "ru", "us", "de"}
    for path in FLIGHTS_DIR.glob("*.py"):
        if path.name == "markets.py":
            continue
        tree = ast.parse(path.read_text("utf-8"))
        literals = {
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        assert not (literals & candidates), path.name
