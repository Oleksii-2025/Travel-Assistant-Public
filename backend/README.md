# Travel Assistant — backend

FastAPI backend and Telegram bot in one Python package. Both run from the same
Docker image. The API also serves the website and the Telegram Mini App.

- **Trains:** station and connection search through OJP 2.0, with links to the timetable on the
  SBB website. No fares, seat availability or booking, and no SBB affiliate integration.
- **Flights:** links to the matching search on Aviasales, and flight information cached from
  earlier searches (Travelpayouts Data API). Amounts are hidden by default.
- **Partner links:** optional, with one switch per channel, all off by default. If no usable
  partner link comes back, the user gets the regular Aviasales link.
- **Bot:** opens the Mini App and provides language, privacy and data deletion.

The service does not sell tickets, take payments or make bookings.

## Layout

```
backend/
├── pyproject.toml      # dependencies and tool settings
├── Dockerfile          # image of the API and the bot (non-root); built from the repository root
├── alembic.ini         # Alembic settings (no database URL in it)
├── migrations/         # Alembic env.py and versions/ (0001 to 0006)
├── app/
│   ├── __init__.py     # __version__ — single source of the app version
│   ├── main.py         # create_app() factory
│   ├── api/            # HTTP endpoints (/health, /ready, /api/v1/...), Mini App files (miniapp.py)
│   ├── bot/            # Telegram bot (python -m app.bot), same package as the API
│   ├── core/           # config, logging (secret masking), error responses, rate limiting, security headers
│   ├── db/             # SQLAlchemy base, sync engine/session, DATABASE_URL parsing
│   └── modules/
│       ├── auth/       # initData check, guest and Telegram sessions, API protection
│       ├── flights/    # cached flight information, Aviasales search links, partner links
│       ├── i18n/       # supported languages, translations (locales/*.json)
│       ├── outbound/   # signed redirect GET /out to approved hosts only
│       ├── places/     # PlacesService over data/places/places.json, GET /api/v1/places (python -m app.modules.places checks the file)
│       ├── trains/     # OJP 2.0 client, shared request budget, cache, SBB timetable links
│       └── users/      # users model, schemas, repository, service, GET/PATCH /api/v1/me
└── tests/
    ├── integration/    # real PostgreSQL; skipped unless TEST_DATABASE_URL is set
    └── live/           # real OJP 2.0 requests; skipped unless RUN_LIVE_TESTS=1
```

## Local run

Requires Python 3.12+. From the `backend` directory:

```powershell
python -m venv .venv
```
```powershell
.\.venv\Scripts\Activate.ps1
```
```powershell
pip install -e ".[dev]"
```
```powershell
pytest --ignore=tests/integration --ignore=tests/live
```
```powershell
uvicorn app.main:create_app --factory --reload
```

Then open `http://127.0.0.1:8000/health`.

Without `--reload` (works the same on Windows, Linux and in Docker):

```powershell
uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000
```

### API and sessions

The Mini App signs in with `POST /api/v1/auth/telegram` (body `{"init_data": "…"}` — the
`Telegram.WebApp.initData` string); the backend checks its signature with the bot token and
returns a signed session token (`Authorization: Bearer`, valid `SESSION_TTL` seconds, 12 h by
default). A website visitor gets a guest session from `POST /api/v1/auth/guest`, if
`WEB_GUEST_ENABLED` is on. Every other `/api/v1/*` route needs a session:

| Endpoint | Purpose |
|---|---|
| `GET /api/v1/me` | Settings of the user and the searches available |
| `PATCH /api/v1/me` | Language and home airport (Telegram users only) |
| `GET /api/v1/places`, `GET /api/v1/places/swiss-departures` | Place search, Swiss departure airports |
| `GET /api/v1/trains/stations`, `GET /api/v1/trains/connections` | Train search |
| `POST /api/v1/flights/estimates` | Cached flight information |
| `POST /api/v1/flights/search-link` | Signed link to Aviasales, regular or partner |

`/health`, `/ready` and their `/api/v1` copies stay public. `GET /out` is public too, but only
redirects signed links to approved hosts. Only `/start` in the bot creates a user record:
without one the exchange answers `403 user_not_registered`.

Telegram sign-in needs `TELEGRAM_BOT_TOKEN`, `SESSION_SIGNING_KEY` and `DATABASE_URL` (see `.env.example`;
`INITDATA_MAX_AGE` defaults to 3600 s). Without them the API still starts and these endpoints
answer `503 service_unavailable`. See [Architecture](../docs/ARCHITECTURE.md).

### Serving the Mini App locally (no Docker needed)

The API can serve the built Mini App from the same origin. Build it once (needs Node.js,
see `../miniapp/README.md`), from the `miniapp` directory:

```powershell
npm run build
```

Then point `MINIAPP_DIST_PATH` (absolute path) at the build and start the API from the
`backend` directory, e.g. for the current PowerShell session:

```powershell
$env:MINIAPP_DIST_PATH = (Resolve-Path ..\miniapp\dist).Path
```

```powershell
uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000
```

`http://127.0.0.1:8000/` then serves `index.html`, `/assets/…` the fingerprinted files;
`/api/v1/*`, `/health`, `/ready` and `/docs` are unchanged. Without `MINIAPP_DIST_PATH`
nothing is served besides the API. A normal browser gets a guest session if
`WEB_GUEST_ENABLED` is on; otherwise the app shows "Open in Telegram". Rebuild
after changing the frontend; the build is read when the API starts.

### Security headers and access log

Every response carries `X-Content-Type-Options: nosniff`,
`Referrer-Policy: strict-origin-when-cross-origin`, a `Permissions-Policy` and a CSP
(`app/core/security_headers.py`). `X-Frame-Options` is never sent: Telegram Web shows the
Mini App in a frame, controlled by CSP `frame-ancestors`. Settings (in `.env`, optional):

- `CSP_MODE` — `report-only` (default: violations are only reported in the browser console)
  or `enforce`. Switch to `enforce` only after checking the Mini App inside Telegram.
- `CSP_FRAME_ANCESTORS` — space-separated https origins allowed to frame the Mini App,
  default `https://web.telegram.org`; or `'none'`. No wildcards or paths.
- `HSTS_MAX_AGE` — seconds; `0` (default) disables HSTS. Set it only for a stable HTTPS
  domain, never for a temporary tunnel; it is sent only on https requests.

`/docs` and `/redoc` (development only) get no CSP, because Swagger UI needs a CDN.

The uvicorn access log keeps the client address, method, path and status but replaces the
query string with `?…` (`app/core/logging.py`), so search text such as
`/api/v1/places?q=…` is never logged. No uvicorn option is needed.

### Rate limiting

In-memory token buckets (`app/core/ratelimit.py`); over the limit the API answers
`429 rate_limited` with `Retry-After` (seconds):

- private `/api/v1/*` — per user (`users.id` from the session token), checked before the
  database: `RATE_LIMIT_API_PER_MINUTE` (default 120);
- `POST /api/v1/auth/telegram` — per client IP before the body is read:
  `RATE_LIMIT_AUTH_IP_PER_MINUTE` (default 30); and per Telegram user ID after the
  initData signature is verified: `RATE_LIMIT_AUTH_USER_PER_MINUTE` (default 10);
- `/health`, `/ready` and the Mini App files are never limited.

`RATE_LIMIT_ENABLED=false` turns it off; `RATE_LIMIT_MAX_KEYS` (default 10 000) bounds the
keys kept per limiter.

**Client IP behind a proxy:** `X-Forwarded-For` is ignored unless the direct peer is listed
in `RATE_LIMIT_TRUSTED_PROXIES` (IPs or CIDRs, empty by default). uvicorn itself rewrites
the peer from `X-Forwarded-For` only for `FORWARDED_ALLOW_IPS` (default `127.0.0.1,::1`);
behind a real proxy set both to the proxy's address.

**Limits of the in-memory store:** counters live in ONE process. With several workers
(`--workers`) or instances each one counts separately, so the effective limit is multiplied;
a restart resets all counters; under a flood of distinct IPs the least recently used keys are
evicted and start again with a full bucket. Use one worker, or a shared store or
proxy-level limits.

> **Why the database layer is synchronous:** async psycopg cannot run on the
> `ProactorEventLoop` that Uvicorn uses on Windows without `--reload`. The app
> therefore uses synchronous psycopg (any event loop, any OS); async code reaches it
> through a worker thread, and `/ready` is bounded by `READY_CHECK_TIMEOUT` even if
> PostgreSQL hangs.

## Telegram bot

The bot uses long polling. For development, use a **separate test bot**. Put its token (from
BotFather) and the database URL into the project `.env` (see `../.env.example`):
`TELEGRAM_BOT_TOKEN`, `DATABASE_URL`. Then, from the `backend` directory:

```powershell
python -m app.bot
```

Stop with Ctrl+C. Without the token or the database URL the bot exits at once with a
message naming the missing variable (exit code 2), without contacting Telegram.
Run only one bot process per token: a second one gets `409 Conflict` from Telegram.

At start the bot loads the places catalog (`data/places/places.json`, or the absolute
path in `PLACES_CATALOG_PATH`) and checks the quick-choice list against it; a missing or
invalid catalog stops it with exit code 2. The catalog can be checked on its own:

```powershell
python -m app.modules.places
```

Navigation is by buttons; user-facing texts name no slash commands, and the command handlers
stay as technical entry points. The bot offers `/start` (registration and the button that opens
the app), help, settings (language; home airport and notification consent are read-only),
privacy (what is stored and what is not; does not register the user) and data deletion (deletes
the user's record from the active database only after "Yes, delete" is pressed).

Searching takes place in the Mini App: with `MINIAPP_URL` set, `/search` points the user there.
Without it, the bot keeps an older step-by-step dialog that collects the route and dates but
shows no results. Its draft lives only in memory and is removed when the search ends in any way
or after 10 minutes of inactivity.

Only `/start` registers a user: anyone else who sends a command or message, or presses an old
button, is asked to start the bot with Telegram's Start button. Only private chats are answered. The bot's
own logs never contain the token, message texts, names, usernames or Telegram ids
(exception class and `update_id` only); python-telegram-bot itself may log received
data in full on rare internal failures.

Data deletion confirmations (`app/bot/deletion_requests.py`):

- the button carries only a random one-time nonce (128 bits), no id or time;
- the server keeps what it means: the Telegram user, the exact user record
  (`users.id`) and an expiry 10 minutes ahead on the server's monotonic clock;
- it stops working once used, cancelled, replaced by a new request, expired, or
  when the bot restarts (pending confirmations live only in the process memory);
- there is no timer: an expired entry stays in memory until it is used, cancelled
  or replaced, until the next deletion request or confirmation purges expired
  entries, or until the bot restarts — so it may outlive its 10 minutes there;
- this assumes **one bot process** (as long polling does anyway); several
  instances would need a shared store.

The `/privacy` text (5 languages) is not legal advice. If you run your own instance, adapt it to
your operation and have it reviewed.

Mini App button: the main menu gets an "Open Travel Assistant" button (a Telegram Web
App button), `/start` becomes a greeting with that one button and the bot points the
chat's menu button at the same address, only when the Mini App is declared ready in code (`MINIAPP_READY` in
`app/bot/services.py`) **and**
`MINIAPP_URL` is set to its public `https://` address.
Empty or unset URL: no button. An invalid value (not https, no host, credentials, query or fragment)
stops the bot at start with a configuration error (exit code 2) that does not repeat
the value. Opening the app inside Telegram needs an HTTPS address; for a manual test, a
temporary tunnel works.

## Docker Compose (local only)

From the project root, with a `.env` copied from `.env.example` and `POSTGRES_PASSWORD` set:

```powershell
docker compose up --build
```

Services: `db` (PostgreSQL 17), `migrate` (runs `alembic upgrade head` once and exits), `api` (`http://127.0.0.1:8000`). The local file has no `bot` service: run the bot as above. Ports are bound to `127.0.0.1` only. Inside Compose, `DATABASE_URL` is built from `POSTGRES_*` and points to host `db`.

The image is built from the repository root (`backend/Dockerfile`), so it can include `data/places/places.json`; the root `.dockerignore` is an allowlist (no `.env`, `.git` or tests in the build context). The image sets `PLACES_CATALOG_PATH=/app/data/places/places.json` and checks the catalog during the build. A first build stage (`node:22-slim`, `npm ci --ignore-scripts`, `vite build`) builds the Mini App; only its `dist/` is copied into the image (`MINIAPP_DIST_PATH=/app/miniapp/dist`), so `api` serves it at `http://127.0.0.1:8000/`. The container runs as a non-root user and has a `HEALTHCHECK` on `/health`. `tests/test_docker_build.py` checks the Dockerfile, Compose file and `.dockerignore` statically.

## Production

`docker-compose.production.yml` is an example with five services: `db`, `migrate`, `api`, `bot` and `cloudflared`. The API and the bot use one image; visitors reach the API through a Cloudflare Tunnel. The comments in that file describe the settings. Change the example subnet if it overlaps one of your networks.

`/health` reports `0.1.0`, the version in `app/__init__.py`, so it does not identify the deployed commit.

## Health and readiness

| Endpoint | Meaning | Response |
|---|---|---|
| `GET /health` | process is alive (no DB access) | `200 {"status":"ok","version":"..."}` |
| `GET /ready` | PostgreSQL answers `SELECT 1` within `READY_CHECK_TIMEOUT` s **and** the places catalog loaded at start | `200 {"status":"ok","checks":{"database":"ok","places":"ok"}}` |
| | DB down, timed out, or `DATABASE_URL` unset; or the catalog failed to load (until a restart) | `503 {"status":"unavailable","checks":{"database":"ok" \| "unavailable" \| "not_configured","places":"ok" \| "unavailable"}}` |

Both are also served under `/api/v1/`. `/ready` never returns the URL, host, user or error text; the server log records only the failure class (e.g. `OperationalError`) or the timeout.

## Database and migrations

- SQLAlchemy 2.x with psycopg 3 (synchronous; `Database.session()` for future `def` endpoints). `DATABASE_URL` accepts `postgresql://`, `postgres://` or `postgresql+psycopg://`; other drivers are rejected (without echoing the URL).
- The engine is created lazily: the app starts even when PostgreSQL is down.
- Alembic reads `DATABASE_URL` from the settings, not from `alembic.ini`.

```powershell
alembic upgrade head
```
```powershell
alembic upgrade head --sql
```

The second command (offline mode) prints the SQL and needs neither a database nor `DATABASE_URL`.

Integration tests drop and recreate the schema, so they run only against a **disposable** local database. `tests/integration/guard.py` lists the exact database and role names allowed and refuses anything else. The URL must not contain a password; use a pgpass file. `TEST_DATABASE_DISPOSABLE` must repeat the database name:

```powershell
$env:TEST_DATABASE_URL = "postgresql://<test_role>@127.0.0.1:5432/<test_database>"
$env:TEST_DATABASE_DISPOSABLE = "<test_database>"
pytest tests/integration
```

## Configuration

Settings are read from environment variables and from the project-level `.env` (see `../.env.example`). The API starts without any tokens. A feature that is off or lacks its secrets answers `503`; partner links are stricter: if they are on with missing or invalid values, the API does not start. The searches, guest access and partner links are off by default. In production a signing key that is set must be at least 32 characters. Error messages list variable names only, never values. The database password from `DATABASE_URL` is masked in logs.
