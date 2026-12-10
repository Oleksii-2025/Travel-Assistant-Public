"""Architecture guard: in ``app/`` an ``OjpClient`` is created only by
``TrainsService.from_settings``, which gives it the shared PostgreSQL budget.

The check reads the syntax tree of every module (imports resolved, aliases followed), not
the text: only ``app/modules/trains/service.py`` may import ``OjpClient`` or its module,
and there the only call through it is ``OjpClient.from_settings(...)`` inside
``TrainsService.from_settings``. In ``providers/ojp.py`` itself the class is built only by
``cls(...)`` in ``OjpClient.from_settings``. Dynamic access (``importlib``, ``getattr``
with a computed name) is out of reach of a static check; code review covers that.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1] / "app"
OJP_MODULE = "app.modules.trains.providers.ojp"
SERVICE_MODULE = "app.modules.trains.service"
CLASS = "OjpClient"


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
    """Local names bound to ``OjpClient`` and to its module."""
    classes: set[str] = set()
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            source = _absolute(module, node)
            for alias in node.names:
                name = alias.asname or alias.name
                if source == OJP_MODULE and alias.name in (CLASS, "*"):
                    classes.add(name)
                elif f"{source}.{alias.name}" == OJP_MODULE:
                    modules.add(name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == OJP_MODULE or OJP_MODULE.startswith(alias.name + "."):
                    modules.add(alias.asname or alias.name.split(".")[0])
    return classes, modules


def _refers_to_class(node: ast.expr, classes: set[str], modules: set[str]) -> bool:
    if isinstance(node, ast.Name):
        return node.id in classes
    if isinstance(node, ast.Attribute) and node.attr == CLASS:
        return True  # ojp.OjpClient, app.modules.trains.providers.ojp.OjpClient, ...
    return False


def violations(module: str, source: str) -> list[str]:
    """Where ``module`` (its ``source``) may create an ``OjpClient`` other than allowed."""
    tree = ast.parse(source)
    classes, modules = _bindings(module, tree)
    if module == OJP_MODULE:
        classes.add(CLASS)
    elif (classes or modules) and module != SERVICE_MODULE:
        return [f"{module}: imports {CLASS} or its module"]
    found: list[str] = []

    def visit(node: ast.AST, scope: tuple[str, ...]) -> None:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = (*scope, node.name)
        if isinstance(node, ast.Call):
            func = node.func
            factory = (
                isinstance(func, ast.Attribute)
                and func.attr == "from_settings"
                and _refers_to_class(func.value, classes, modules)
            )
            if _refers_to_class(func, classes, modules):
                found.append(f"{module}:{node.lineno}: {CLASS}(...)")
            elif factory and scope != ("TrainsService", "from_settings"):
                found.append(f"{module}:{node.lineno}: {CLASS}.from_settings outside the service")
            elif (
                module == OJP_MODULE
                and isinstance(func, ast.Name)
                and func.id == "cls"
                and scope != (CLASS, "from_settings")
            ):
                found.append(f"{module}:{node.lineno}: cls(...) outside {CLASS}.from_settings")
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(tree, ())
    return found


def test_ojp_client_is_created_only_by_the_trains_service() -> None:
    modules = {_module_name(path): path for path in APP_DIR.rglob("*.py")}
    assert OJP_MODULE in modules and SERVICE_MODULE in modules
    found = [
        problem
        for module, path in sorted(modules.items())
        for problem in violations(module, path.read_text(encoding="utf-8"))
    ]
    assert found == []


def test_the_service_does_use_the_factory() -> None:
    """The guard is not empty: the allowed call exists where it is allowed."""
    tree = ast.parse((APP_DIR / "modules" / "trains" / "service.py").read_text("utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "from_settings"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == CLASS
    ]
    assert len(calls) == 1


# --- The checker itself catches violations ---

OTHER = "app.modules.bot.handlers"


@pytest.mark.parametrize(
    ("module", "source"),
    [
        (OTHER, "from app.modules.trains.providers.ojp import OjpClient\n"),
        (OTHER, "from app.modules.trains.providers.ojp import OjpClient as C\nC(k, r)\n"),
        (OTHER, "from app.modules.trains.providers import ojp\nojp.OjpClient(k, r)\n"),
        (OTHER, "import app.modules.trains.providers.ojp as o\n"),
        (OTHER, "from app.modules.trains.providers.ojp import *\n"),
        ("app.modules.trains.api", "from .providers.ojp import OjpClient\n"),
        ("app.modules.trains.api", "from .providers import ojp\n"),
        (
            SERVICE_MODULE,
            "from app.modules.trains.providers.ojp import OjpClient\nOjpClient(k, r, budget=b)\n",
        ),
        (
            SERVICE_MODULE,
            "from app.modules.trains.providers.ojp import OjpClient as C\n"
            "def helper(s):\n    return C.from_settings(s, budget=b)\n",
        ),
        (
            SERVICE_MODULE,
            "from app.modules.trains.providers.ojp import OjpClient\n"
            "class TrainsService:\n    def build(self, s):\n"
            "        return OjpClient.from_settings(s, budget=b)\n",
        ),
        (OJP_MODULE, "class OjpClient:\n    pass\nCLIENT = OjpClient(k, r, budget=b)\n"),
        (
            OJP_MODULE,
            "class OjpClient:\n    @classmethod\n    def other(cls):\n        return cls(k, r)\n",
        ),
    ],
)
def test_checker_finds_violations(module: str, source: str) -> None:
    assert violations(module, source) != []


def test_checker_accepts_the_allowed_forms() -> None:
    service = (
        "from app.modules.trains.providers.ojp import OjpClient\n"
        "class TrainsService:\n"
        "    def __init__(self, client: OjpClient) -> None: ...\n"
        "    @classmethod\n"
        "    def from_settings(cls, s, d):\n"
        "        return cls(OjpClient.from_settings(s, budget=b))\n"
    )
    client = (
        "class OjpClient:\n    @classmethod\n"
        "    def from_settings(cls, s, *, budget):\n        return cls(k, r, budget=budget)\n"
    )
    assert violations(SERVICE_MODULE, service) == []
    assert violations(OJP_MODULE, client) == []
    assert violations(OTHER, "from app.modules.trains.service import TrainsService\n") == []
