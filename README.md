# Travel Assistant

Travel search for people in Switzerland: Swiss train timetables and flights from and to
Switzerland, on a website, in a Telegram Mini App and through a Telegram bot.

- **Website:** <https://travel-assistant.ch> (no registration)
- **Telegram:** [@TravelAssistantChBot](https://t.me/TravelAssistantChBot), which opens the Mini App
- **Interface languages:** English, German, French, Italian and Russian

Travel Assistant does not sell tickets, take payments or make bookings. All of that happens on
external sites.

This repository contains the source code. Its hero images are placeholder illustrations, so the
interface looks slightly different from the live site.

## Features

| Feature | What it does |
|---|---|
| Train search | Stations, connections, changes and times from OJP 2.0 |
| Link to SBB | Opens the timetable on the SBB website; not an affiliate link |
| Flight search | Opens the matching search on Aviasales |
| Cached flight information | Optional, for one-way economy searches; amounts are hidden by default |
| Aviasales partner links | Optional and off by default; if no usable partner link comes back, the regular link opens. Not yet confirmed to work in the Mini App |
| Telegram bot | Opens the Mini App; language, privacy information and data deletion |

## How it works

1. The user searches on the website or in the Mini App. The bot opens the app; it does not show
   search results itself.
2. **Trains:** the backend queries OJP 2.0 and shows connections with times and changes. "Open in
   SBB" leads to the timetable on the SBB website.
3. **Flights:** the user chooses a route, dates, cabin class and passengers, then continues to
   Aviasales.
4. The user checks prices and availability, books and pays on the external site.

The partner notice appears only when the link really is a partner link.

## Limitations

- Cached flight information may be out of date. It is neither an offer nor proof that seats are
  available.
- Flight searches start or end at Zurich (ZRH), Geneva (GVA) or Basel (BSL).
- Train results contain no fares, seat availability or booking.
- Complete coverage of airlines, railways or international routes is not guaranteed.

## Technology

| Layer | Technology |
|---|---|
| Backend | Python 3.12+, FastAPI, SQLAlchemy, Alembic |
| Telegram bot | python-telegram-bot, long polling |
| Website and Mini App | React, TypeScript, Vite (one codebase) |
| Database | PostgreSQL 17 |
| Tests | pytest, Vitest, Testing Library |
| Deployment | Docker Compose, Cloudflare Tunnel |

The project is a modular monolith. The API and the bot run from the same Docker image, and the
API also serves the web app. Only the backend calls the travel data providers.
[Architecture](docs/ARCHITECTURE.md) describes the modules and the main design decisions.

## Engineering highlights

- **Private by default:** every `/api/v1` route needs a session unless it is on an explicit
  allowlist. Telegram `initData` is verified on the server, and the browser keeps the session token
  in memory only.
- **No open redirects:** external links go through a signed, expiring `/out` link to a fixed list of
  hosts.
- **Shared provider budgets:** request limits are enforced in PostgreSQL across all processes and
  fail closed.
- **Honest data:** cached information is labelled as such, and a failed request is never shown as
  "no results".
- **Secret handling:** secrets are masked in logs, and Git hooks scan for them before each commit.

## Repository layout

| Path | Contents |
|---|---|
| [`backend/`](backend/README.md) | API, Telegram bot, database migrations and tests |
| [`miniapp/`](miniapp/README.md) | Website and Telegram Mini App |
| `data/places/` | Catalog of airports and cities |
| `docs/` | Architecture |
| `scripts/places/` | Scripts that build the places catalog |
| `docker-compose.yml` | Local environment |
| `docker-compose.production.yml` | Example production stack |

## Getting started

The quickest look needs only Node.js: the
[preview with sample data](miniapp/README.md#local-preview-without-telegram) runs without a
backend, database or API keys.

For the full application, see [Backend and bot](backend/README.md#local-run) and
[Website and Mini App](miniapp/README.md#commands).

## Data sources

- **Trains:** Using data from [opentransportdata.swiss](https://opentransportdata.swiss/) (OJP 2.0).
- **Flights:** Travelpayouts / Aviasales. The Data API provides information cached from earlier
  searches, not live fares.
- **Places:** a static catalog of 320 airports and cities from Wikidata (CC0 1.0).

Test data for flights is invented. The OJP test fixtures come from an MIT-licensed project; see
[their README](backend/tests/fixtures/ojp/README.md). To run the searches yourself, you need your
own access to these services and must follow their terms.

## Configuration and secrets

[`.env.example`](.env.example) lists the settings without secret values. Never commit `.env`,
tokens, passwords or signing keys. The searches, website guest access and partner links are all
off by default and are enabled by configuration.

Git hooks check for secrets, forbidden files and backend code style before each commit, and run
the backend tests before each push. They need gitleaks 8.30 or later in `PATH`. With the backend
virtual environment active, install them from the repository root:

```powershell
pre-commit install
```

```powershell
pre-commit install --hook-type pre-push
```

## License

The project's own code, documentation and placeholder illustrations are available under the
[MIT License](LICENSE).

Third-party material keeps its own terms: most interface icons match Google Material Icons and are
used under the [Apache License 2.0](LICENSES/Apache-2.0.txt), the Wikidata places data is CC0 1.0, and
the OJP test fixtures are MIT-licensed by
[their authors](backend/tests/fixtures/ojp/LICENSE-ojp-js.txt). `TrainIcon` was drawn for this project;
the source of the plain cross `BrandMark` is unknown. See [Third-party notices](THIRD_PARTY_NOTICES.md)
for details.
Libraries, provider services and trademarks are not covered by this license. Travel Assistant is not
affiliated with SBB, Aviasales or Telegram.
