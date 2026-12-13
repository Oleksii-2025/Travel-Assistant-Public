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
