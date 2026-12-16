"""Static checks of the Docker build (Docker is not available on the
development machine, so the image itself is not built here).

* docker-compose.yml builds from the repository root with backend/Dockerfile;
* the root .dockerignore (an allowlist) sends the places catalog and the backend sources,
  and never .env files, .git, tests, virtualenvs, caches or the Wikidata snapshots;
* the Dockerfile copies the catalog to an absolute path, points PLACES_CATALOG_PATH at it
  and checks it at build time from another working directory;
* The Mini App is built in a separate Node stage from its sources and lock
  file only (never node_modules, dist or tests), and only its dist/ is copied into the
  final image, at MINIAPP_DIST_PATH.

The .dockerignore rules are evaluated with a small re-implementation of Docker's
semantics (patterns relative to the context root, ``*`` within one path segment, ``**``
across segments, a pattern also matches everything below a matching directory, ``!``
re-includes, the last matching rule wins). Files are listed only by path; none is read.

The simulation follows, and was checked against, the official sources:
https://docs.docker.com/build/concepts/context/ (leading/trailing slashes disregarded,
``!`` exceptions, last matching line wins, a ``<Dockerfile>.dockerignore`` next to the
Dockerfile takes precedence, the Dockerfile itself may be excluded and is still sent),
https://github.com/moby/patternmatcher (``filepath.Clean`` of patterns, ``*`` never
crosses ``/``, ``MatchesOrParentMatches``) and https://github.com/tonistiigi/fsutil
``filter.go`` (an excluded directory is still walked when an exception pattern could
match inside it). It is a cross-check, not a substitute for a real ``docker build``.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

import pytest

REPO = Path(__file__).resolve().parents[2]
DOCKERFILE = REPO / "backend" / "Dockerfile"
DOCKERIGNORE = REPO / ".dockerignore"
COMPOSE = REPO / "docker-compose.yml"
CATALOG_IN_IMAGE = "/app/data/places/places.json"

# Directories never walked (large); the test checks they are excluded as a whole.
_PRUNE = {".git", ".venv", "venv", "node_modules", ".pytest_cache", ".ruff_cache"}


def _rules() -> list[tuple[bool, re.Pattern[str]]]:
    rules = []
    for raw in DOCKERIGNORE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        include = line.startswith("!")
        pattern = line[1:] if include else line
        pattern = pattern.strip("/")
        rules.append((include, _compile(pattern)))
    return rules


def _segment(segment: str) -> str:
    """One path segment of a pattern: ``*``, ``?`` and ``[...]`` never cross ``/``."""
    out, i = [], 0
    while i < len(segment):
        ch = segment[i]
        if ch == "*":
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        elif ch == "[":
            end = segment.index("]", i + 1)
            out.append(f"[{segment[i + 1 : end]}]")
            i = end
        else:
            out.append(re.escape(ch))
        i += 1
    return "".join(out)


def _compile(pattern: str) -> re.Pattern[str]:
    parts = []
    for segment in pattern.split("/"):
        parts.append("(?:[^/]+/)*" if segment == "**" else _segment(segment) + "/")
    regex = "".join(parts).removesuffix("/")
    return re.compile(f"^{regex}$")


def _excluded(path: str, rules: list[tuple[bool, re.Pattern[str]]]) -> bool:
    """Docker: a rule matches the path or one of its parent directories; last one wins."""
    parts = PurePosixPath(path).parts
    candidates = ["/".join(parts[: i + 1]) for i in range(len(parts))]
    excluded = False
    for include, regex in rules:
        if any(regex.match(c) for c in candidates):
            excluded = not include
    return excluded


def _context_files(rules: list[tuple[bool, re.Pattern[str]]]) -> Iterator[str]:
    for root, dirs, files in os.walk(REPO):
        rel_root = Path(root).relative_to(REPO).as_posix()
        for name in list(dirs):
            if name in _PRUNE:
                dirs.remove(name)
        for name in files:
            rel = name if rel_root == "." else f"{rel_root}/{name}"
            if not _excluded(rel, rules):
                yield rel


@pytest.fixture(scope="module")
def rules() -> list[tuple[bool, re.Pattern[str]]]:
    return _rules()


@pytest.fixture(scope="module")
def context(rules: list[tuple[bool, re.Pattern[str]]]) -> set[str]:
    return set(_context_files(rules))


# --- the build context ----------------------------------------------------------------


def test_catalog_and_backend_sources_are_sent(context: set[str]) -> None:
    assert "data/places/places.json" in context
    for required in (
        "backend/pyproject.toml",
        "backend/README.md",
        "backend/alembic.ini",
        "backend/app/__init__.py",
        "backend/app/bot/__main__.py",
        "backend/app/modules/places/catalog.py",
        "backend/app/modules/places/__main__.py",
        "backend/app/modules/i18n/locales/ru.json",
    ):
        assert required in context, required
    assert any(p.startswith("backend/migrations/") for p in context)


def test_nothing_else_is_sent(context: set[str]) -> None:
    allowed = re.compile(
        r"^(backend/(pyproject\.toml|README\.md|alembic\.ini|app/.+|migrations/.+)"
        r"|data/places/places\.json"
        r"|miniapp/(package\.json|package-lock\.json|index\.html|vite\.config\.ts"
        r"|tsconfig\.json|tsconfig\.node\.json|src/.+))$"
    )
    assert sorted(p for p in context if not allowed.match(p)) == []


def test_mini_app_sources_are_sent_without_tests(context: set[str]) -> None:
    for required in (
        "miniapp/package.json",
        "miniapp/package-lock.json",
        "miniapp/index.html",
        "miniapp/vite.config.ts",
        "miniapp/src/main.tsx",
        "miniapp/src/api/client.ts",
    ):
        assert required in context, required
    sent = sorted(p for p in context if p.startswith("miniapp/"))
    assert [p for p in sent if re.search(r"\.test\.tsx?$|^miniapp/src/test/", p)] == []


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        "backend/.env",
        "backend/app/.env",
        "backend/app/.env.local",
        "backend/app/secrets.env",
        ".git/config",
        ".git/HEAD",
        "backend/.venv/pyvenv.cfg",
        "backend/tests/test_places.py",
        "backend/tests/fixtures/wikidata/entity_Q9001.json",
        "backend/app/__pycache__/main.cpython-312.pyc",
        "backend/app/bot/x.pyc",
        "data/places/wikidata_snapshot.json",
        "data/places/selection.json",
        "data/places/fetch_diagnostics.json",
        "scripts/places/extract.py",
        "docs/ARCHITECTURE.md",
        "README.md",
        "SESSION_HANDOFF_2026-11-30.md",
        "backend/Dockerfile",
        ".pre-commit-config.yaml",
        "backend/app/bot/debug.log",
        "miniapp/node_modules/react/index.js",
        "miniapp/dist/index.html",
        "miniapp/dist/assets/index-abc.js",
        "miniapp/README.md",
        "miniapp/eslint.config.js",
        "miniapp/src/App.test.tsx",
        "miniapp/src/api/client.test.ts",
        "miniapp/src/test/setup.ts",
        "miniapp/src/test/fakeBackend.ts",
        "miniapp/.env",
        "miniapp/src/.env.local",
    ],
)
def test_never_sent(rules: list[tuple[bool, re.Pattern[str]]], path: str) -> None:
    assert _excluded(path, rules), path


@pytest.mark.parametrize("directory", sorted(_PRUNE))
def test_pruned_directories_are_excluded_as_a_whole(
    rules: list[tuple[bool, re.Pattern[str]]], directory: str
) -> None:
    for prefix in ("", "backend/"):
        assert _excluded(f"{prefix}{directory}/anything", rules)


def test_no_env_file_in_the_context(context: set[str]) -> None:
    assert not [p for p in context if re.search(r"(^|/)\.env|\.env$", p)]


def test_old_backend_dockerignore_is_gone() -> None:
    # The context is the repository root: only the root .dockerignore applies.
    assert not (REPO / "backend" / ".dockerignore").exists()


def test_no_dockerfile_specific_ignore_file_overrides_the_root_one() -> None:
    # Docker docs: "A Dockerfile-specific ignore-file takes precedence" over the root
    # .dockerignore. Such a file would silently replace the allowlist checked here.
    # Docker looks for it next to the Dockerfile only.
    assert not (REPO / "backend" / "Dockerfile.dockerignore").exists()
    assert [p.name for p in DOCKERFILE.parent.glob("*.dockerignore")] == []


# --- compose and Dockerfile -----------------------------------------------------------


def test_compose_builds_from_the_repository_root() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    assert re.search(r"^\s+context: \.\s*$", text, re.M)
    assert re.search(r"^\s+dockerfile: backend/Dockerfile\s*$", text, re.M)
    assert "context: ./backend" not in text


def test_compose_password_instruction_never_asks_for_url_encoding() -> None:
    lines = COMPOSE.read_text(encoding="utf-8").splitlines()
    comments = " ".join(ln.lstrip().lstrip("#").strip() for ln in lines if "#" in ln)
    assert not re.search(r"(?i)(url|percent|%)[\s-]*(en)?cod", comments)
    assert not re.search(r"(?i)special characters", comments)
    assert "POSTGRES_PASSWORD: only A-Z a-z 0-9 . _ ~ - " in comments
    assert "never encode it: the same value goes to PostgreSQL and into DATABASE_URL" in comments
    # The connection string itself is unchanged: the password is used as it is.
    assert (
        "      DATABASE_URL: postgresql://${POSTGRES_USER:-travel_assistant}:"
        "${POSTGRES_PASSWORD:?Set POSTGRES_PASSWORD in .env}@db:5432/"
        "${POSTGRES_DB:-travel_assistant}"
    ) in lines


def test_dockerfile_copies_from_the_root_context() -> None:
    lines = [ln.strip() for ln in DOCKERFILE.read_text(encoding="utf-8").splitlines()]
    copies = [ln for ln in lines if ln.startswith("COPY ") and "--from=" not in ln]
    for copy in copies:
        for source in copy.split()[1:-1]:
            assert source.startswith(("backend/", "data/places/places.json", "miniapp/")), copy
    assert f"COPY data/places/places.json {CATALOG_IN_IMAGE}" in lines
    assert f"ENV PLACES_CATALOG_PATH={CATALOG_IN_IMAGE}" in lines


def test_dockerfile_checks_the_catalog_at_build_time_before_dropping_root() -> None:
    lines = [ln.strip() for ln in DOCKERFILE.read_text(encoding="utf-8").splitlines()]
    check = lines.index("RUN cd / && python -m app.modules.places")
    assert lines.index(f"COPY data/places/places.json {CATALOG_IN_IMAGE}") < check
    assert lines.index(f"ENV PLACES_CATALOG_PATH={CATALOG_IN_IMAGE}") < check
    assert check < lines.index("USER app")


def test_catalog_path_in_the_image_is_absolute() -> None:
    assert PurePosixPath(CATALOG_IN_IMAGE).is_absolute()


MINIAPP_IN_IMAGE = "/app/miniapp/dist"


def _stages() -> dict[str, list[str]]:
    """Dockerfile lines (stripped, no comments) grouped by build stage name."""
    stages: dict[str, list[str]] = {}
    current = ""
    for raw in DOCKERFILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("FROM "):
            current = line.split()[-1]
            stages[current] = []
        stages[current].append(line)
    return stages


def test_mini_app_is_built_in_its_own_stage_without_install_scripts() -> None:
    stages = _stages()
    assert list(stages) == ["frontend", "base"]
    frontend = stages["frontend"]
    assert frontend[0].startswith("FROM node:")
    assert "COPY miniapp/package.json miniapp/package-lock.json ./" in frontend
    assert "RUN npm ci --ignore-scripts --no-audit --no-fund" in frontend
    assert "RUN npx vite build" in frontend
    # Dependencies are installed from the lock file before the sources are copied.
    install = frontend.index("RUN npm ci --ignore-scripts --no-audit --no-fund")
    assert install < frontend.index("COPY miniapp/src ./src")


def test_final_image_gets_only_the_mini_app_build() -> None:
    base = _stages()["base"]
    from_stage = [ln for ln in base if "--from=" in ln]
    assert from_stage == [f"COPY --from=frontend /build/dist {MINIAPP_IN_IMAGE}"]
    assert f"ENV MINIAPP_DIST_PATH={MINIAPP_IN_IMAGE}" in base
    assert not [ln for ln in base if "node_modules" in ln]
    context_copies = [ln for ln in base if ln.startswith("COPY ") and "--from=" not in ln]
    assert not [ln for ln in context_copies if ln.split()[1].startswith("miniapp/")]
    check = base.index(
        f"RUN test -f {MINIAPP_IN_IMAGE}/index.html && test -d {MINIAPP_IN_IMAGE}/assets"
    )
    assert check < base.index("USER app")
    assert PurePosixPath(MINIAPP_IN_IMAGE).is_absolute()



VITE_CONFIG = REPO / "miniapp" / "vite.config.ts"
FRONTEND_COPIES = [
    "COPY miniapp/package.json miniapp/package-lock.json ./",
    "COPY miniapp/index.html miniapp/vite.config.ts miniapp/tsconfig.json"
    " miniapp/tsconfig.node.json ./",
    "COPY miniapp/src ./src",
]


def _instructions() -> list[str]:
    """Every non-comment line of the Dockerfile, before the first FROM included."""
    lines = (raw.strip() for raw in DOCKERFILE.read_text(encoding="utf-8").splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def test_the_image_build_takes_no_vite_switch() -> None:
    instructions = _instructions()
    assert not [line for line in instructions if line.split()[0].upper() == "ARG"]
    assert not [line for line in instructions if "VITE_" in line]
    frontend = _stages()["frontend"]
    # No ENV in the Node stage, and Vite is run with nothing set on its command line.
    assert not [line for line in frontend if line.split()[0].upper() == "ENV"]
    assert [line for line in frontend if "vite" in line and "build" in line] == [
        "RUN npx vite build"
    ]


def test_the_mini_app_build_copies_only_its_sources_and_no_env_file() -> None:
    frontend = _stages()["frontend"]
    copies = [line for line in frontend if line.split()[0].upper() in {"COPY", "ADD"}]
    assert copies == FRONTEND_COPIES
    for line in copies:
        for source in line.split()[1:-1]:
            # Named files and src/ only: never the whole miniapp/ directory or a .env file
            # (Vite would read miniapp/.env* while building; .dockerignore also drops them).
            assert source.startswith("miniapp/") and source.rstrip("/") != "miniapp", line
            assert ".env" not in source, line


def test_vite_config_sets_no_switch_and_no_env_source() -> None:
    # The build gets its VITE_* values only from the environment, never from the config:
    # no fixed value (define), no other env directory or prefix, no loadEnv.
    text = VITE_CONFIG.read_text(encoding="utf-8")
    assert "VITE_" not in text
    assert not re.search(r"\bdefine\s*:", text)
    for word in ("envDir", "envPrefix", "loadEnv", "process.env"):
        assert word not in text, word
