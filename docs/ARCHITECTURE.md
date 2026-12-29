# Architecture

Travel Assistant is a modular monolith: one repository, one Python package (`backend/app`) and one
Docker image. The API and the Telegram bot are two processes of the same image and share the same
services and database. The API also serves the built web app.

```mermaid
flowchart LR
    Browser[Website visitor] --> Tunnel[HTTPS proxy or tunnel]
    MiniApp[Telegram Mini App] --> Tunnel
    Tunnel --> API[FastAPI: API and web app]
    Telegram[Telegram Bot API] <--> Bot[Bot, long polling]
    API --> DB[(PostgreSQL)]
    Bot --> DB
    API --> OJP[OJP 2.0]
    API --> TP[Travelpayouts APIs]
    API -. "signed /out redirect" .-> Ext[SBB and Aviasales websites]
```

## Modules

Dependencies point one way: `bot` and `router` → `service` → `repository` and provider clients →
`core`. Modules use each other's public functions, never HTTP and never each other's internals.
Several tests check these rules on the source code.

| Module | Responsibility |
|---|---|
| `api` | Health and readiness endpoints, serving the web app |
| `bot` | Telegram handlers, a thin layer without business logic |
| `core` | Settings, logging, error format, rate limits, security headers, shared cache |
| `db` | SQLAlchemy engine and sessions |
| `modules/auth` | Telegram `initData` check, sessions, API protection |
| `modules/users` | User record, language, settings, data deletion |
| `modules/places` | Search in the static catalog of airports and cities |
| `modules/trains` | OJP 2.0 client and parser, request budget, cache, SBB timetable links |
| `modules/flights` | Cached flight information, Aviasales search links, partner links |
| `modules/outbound` | Signed redirect `GET /out` |
| `modules/i18n` | Languages and translations |

## Sessions and access

- The Mini App sends `Telegram.WebApp.initData`. The backend checks its HMAC signature and age, then
  issues a signed, stateless session token.
- Website visitors get a guest session if `WEB_GUEST_ENABLED` is on. Guests can search but have no
  settings and no user record.
- `SessionAuthMiddleware` protects every `/api/v1` route except an explicit list of method and path
  pairs.
- The web app keeps the token in memory. It uses no cookies, `localStorage`, `sessionStorage` or
  IndexedDB, and a test enforces this.

## Provider requests

All provider calls start in the backend, and tokens never reach the browser.

| Provider | Limit used by the project | Where it is counted |
|---|---|---|
| OJP 2.0 | 45 requests in 60 s and 20,000 in 24 h | PostgreSQL |
| Travelpayouts Data API | 240 requests in 60 s | PostgreSQL |
| Travelpayouts GraphQL (off by default) | 48 requests in 60 s | PostgreSQL |
| Travelpayouts Links API | 80 requests in 60 s per marker | PostgreSQL |

A budget transaction takes an advisory lock, reads the database clock, counts the requests in the
window and records the new one. The limits therefore hold across processes and restarts. If the
database is unavailable, no request is sent.

Successful answers are cached in memory for a short time, and identical concurrent requests share
one provider call. Errors are never cached. A provider error is reported as an error, not as an
empty result.

## Outbound links

External pages open through `GET /out?...`. The link carries an HMAC-SHA256 signature and an expiry
time of at most 24 hours. Targets are limited to exact hosts listed in the code, and any invalid
link gets the same `400` answer. Clients cannot submit a URL or a host.

For flights, the server decides who gets which link. Each channel has its own Travelpayouts project.
If a partner link cannot be created or does not pass the checks, the regular Aviasales link is
returned with `partner: false`, and the interface shows no partner notice.

## Data and time

- **Stored data:** the Telegram user ID, language, settings, and the times of registration and last
  activity. Searches are not stored. The budget tables hold request times, plus the marker for the
  Links API, but no user data.
- **Time zone:** the user's dates and times are in Europe/Zurich. A time that does not exist in spring
  is refused; an ambiguous time in autumn means the earlier one and is marked as such.
- **Places catalog:** built from Wikidata by `scripts/places/extract.py`, versioned as JSON and
  checked at start-up. The application never queries Wikidata.

## Key decisions

- **Synchronous database layer.** Async psycopg cannot run on the event loop that Uvicorn uses on
  Windows. Async code calls the database in a worker thread.
- **In-memory rate limits.** They suit a single API process. Several workers would need a shared
  store.
- **Safe XML.** OJP responses are parsed with `defusedxml`, without DTDs or entities and with a size
  limit.
- **Features are off by default.** A feature without its secrets answers `503`, and the rest of the
  application keeps working. Partner links are stricter: if they are on with missing or invalid
  values, the API does not start.
- **Integration tests are guarded.** They drop and recreate the schema, so they accept only listed
  disposable local databases and refuse everything else.
