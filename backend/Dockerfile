# Travel Assistant backend image (API now; the bot reuses it with another command).
# Build context: the REPOSITORY ROOT (see docker-compose.yml and /.dockerignore), so that
# the places catalog in data/places/ can be copied in. The root .dockerignore is an
# allowlist: only the files copied below are sent; .env, .git, tests and local state
# never are. No secrets are copied or baked in: configuration comes from environment
# variables at runtime.
#
#   docker build -f backend/Dockerfile -t travel-assistant-backend:local .

# --- the Mini App build. Only its dist/ reaches the final image:
# no node_modules, no Node.js, no sources. Install scripts are not run (esbuild works
# from its platform package without its postinstall); the lock file pins every version.
FROM node:22-slim AS frontend
WORKDIR /build
COPY miniapp/package.json miniapp/package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY miniapp/index.html miniapp/vite.config.ts miniapp/tsconfig.json miniapp/tsconfig.node.json ./
COPY miniapp/src ./src
# The Mini App's build switches: public "true"/"false" values, never a secret
# (build arguments stay in the image history, VITE_* values in the public JavaScript). Off
# by default. docker-compose.production.yml fills them from the same FLIGHTS_ENABLED and
# TRAINS_ENABLED the backend gets. Anything but exactly true or false stops the build. The
# GraphQL observations and the partner link have no argument here: always off in the image.
ARG VITE_FLIGHTS_ENABLED=false
ARG VITE_TRAINS_ENABLED=false
RUN for value in "$VITE_FLIGHTS_ENABLED" "$VITE_TRAINS_ENABLED"; do \
        case "$value" in true|false) ;; *) echo "VITE_* switches: true or false only" >&2; exit 1 ;; esac; \
    done
RUN npx vite build

# --- the backend image.
FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Dependencies first (better layer caching); psycopg[binary] needs no system libs.
# Exact versions from constraints.txt: the same packages in every build.
COPY backend/pyproject.toml backend/README.md backend/constraints.txt ./
COPY backend/app/__init__.py app/__init__.py
RUN pip install pip==26.2.2 \
    && pip install -c constraints.txt --build-constraint constraints.txt .

# Application code and migrations.
COPY backend/app ./app
COPY backend/migrations ./migrations
COPY backend/alembic.ini ./
# Reinstall the package without deps so the installed copy matches the sources.
RUN pip install --no-deps --force-reinstall --build-constraint constraints.txt .

# Places catalog: only the built catalog, not the Wikidata snapshots or the
# extraction inputs. An absolute path, so it is found whatever the working directory.
COPY data/places/places.json /app/data/places/places.json
ENV PLACES_CATALOG_PATH=/app/data/places/places.json
# Build-time check, from another working directory: the catalog is in the image and
# valid (exit code 2 and the reason otherwise, which fails the build).
RUN cd / && python -m app.modules.places

# The Mini App build, served by the API from the same origin (MINIAPP_DIST_PATH).
COPY --from=frontend /build/dist /app/miniapp/dist
ENV MINIAPP_DIST_PATH=/app/miniapp/dist
RUN test -f /app/miniapp/dist/index.html && test -d /app/miniapp/dist/assets

# Never run as root.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin app
USER app

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).status == 200 else 1)"]

CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--no-server-header"]
