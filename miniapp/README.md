# Travel Assistant — website and Telegram Mini App

One React + TypeScript + Vite app serves both the website (<https://travel-assistant.ch>) and
the Telegram Mini App. It offers train search (OJP 2.0) and flight search
that continues on Aviasales. The app does not sell tickets, take payments or make bookings.

## What it does

- Reads `Telegram.WebApp.initData` from the official script
  (`https://telegram.org/js/telegram-web-app.js`, loaded in `index.html`).
- Exchanges it for a session with `POST /api/v1/auth/telegram` and keeps the Bearer token
  **in memory only** (`src/api/session.ts`): never in `localStorage`, `sessionStorage`,
  cookies or the URL. Closing the app forgets it.
- In an ordinary browser (no `initData`) it starts a guest session with
  `POST /api/v1/auth/guest` instead, kept and renewed the same way: the same searches, no
  settings screen, names in the language of the header (`Accept-Language`), links in a new
  tab. If the backend has `WEB_GUEST_ENABLED` off, it asks to open the app in Telegram.
  Refused `initData` never falls back to a guest session.
- Searches places with `GET /api/v1/places?q=&kind=&limit=` (`Authorization: Bearer`).
- Trains: finds stations and connections, and links to the timetable on the SBB website
  ("Open in SBB"). It shows no fares or seat availability, and this is not an affiliate link.
- Flights: takes the route, dates, cabin class and passengers, and opens the matching search on
  Aviasales. One-way economy searches also request information cached from earlier searches;
  amounts are hidden by default and shown only if the backend's `FLIGHT_AMOUNTS_POLICY` allows it.
- Requests the Aviasales link from `POST /api/v1/flights/search-link`. The backend decides
  whether it is a partner link; the app shows the partner notice only for `partner: true`.
  Partner links are off by default.
- After sign-in reads `GET /api/v1/me` and applies the saved interface language (if that read
  fails, it keeps the Telegram language and the app still opens).
- Settings screen: interface language and home airport (any airport of the places catalog),
  saved with `PATCH /api/v1/me`; a change is applied only after the server accepted it.
- After a `401` from a private request it exchanges the current `initData` once more and
  repeats the request once; if that fails, it asks the user to reopen the app (initData is
  valid for one hour, the session for 12 hours).
- Screens for: website without guest access, `403 user_not_registered` (press Start in the bot), `401`
  (reopen), `503` and other server errors (retry), network errors (retry); inline errors
  for `422`/`400` and outages while searching or saving.
- Interface in English, French, German, Italian and Russian. Place names come from the
  backend in the language saved in the user's profile.
- Light and dark theme from `Telegram.WebApp.colorScheme` (colours from `themeParams`, followed
  on `themeChanged`); Telegram's back button closes the place picker and the settings screen.

No code in `src/` logs anything (`no-console` lint rule, and `src/security.test.ts` checks
that no source uses `console`, `localStorage`, `sessionStorage`, cookies or IndexedDB).

## Requirements

- Node.js **20.19+** (required by Vite 7) and npm. Checked with Node.js 26.14.0 and npm 11.21.3.
- For a real run: the backend on `http://127.0.0.1:8000` (see `backend/README.md`).

## Commands

Run from this directory (`miniapp/`):

```powershell
npm install
```

```powershell
npm run dev
```

The dev server listens on `http://127.0.0.1:5173` and proxies `/api` to the backend on
`http://127.0.0.1:8000` (`vite.config.ts`). In a normal browser the app starts a guest session
if the backend has `WEB_GUEST_ENABLED` on; otherwise it shows "Open in Telegram". The app never
fakes `initData`. Testing inside Telegram needs an HTTPS address, a test bot and `MINIAPP_URL`.

```powershell
npm run typecheck
```

```powershell
npm run lint
```

```powershell
npm test
```

```powershell
npm run build
```

`npm run build` type-checks and writes the static build to `dist/` (relative asset paths,
`base: "./"`). `npm run check` runs type-check, lint, tests and the build in one go. Tests use
Vitest and Testing Library; there are no end-to-end (Playwright) tests yet.

## Design: images behind the search

The search screens and the status screens show an image behind the top of the screen: a plane
on the Flights tab, a train on the Trains tab (`src/components/PhotoHero.tsx`). The images are
decorative only (`aria-hidden`, no caption, no clicks) and are bundled with the app as WebP
(`src/assets/photos/`, same origin, allowed by `img-src 'self'`): a tall crop for phones and a
wide one from 600 px, each in two sizes. The train image is requested only the first time the
Trains tab opens. The settings screen and the full-screen pickers show no image. The layout
adapts by window width (phone, from 600 px, from 1024 px) in the light and dark theme. Sources
and crops are listed in `src/assets/photos/README.md`.

The images in this repository are placeholder illustrations. They were generated by a script written
with an AI tool; see `src/assets/photos/README.md`.

## Search switches

Vite reads two switches at build time: `VITE_TRAINS_ENABLED` and `VITE_FLIGHTS_ENABLED`. Only
`true` turns a search on. Without `VITE_TRAINS_ENABLED` there is no Flights / Trains switch and
the app never calls `/api/v1/trains/*`.

The backend has its own switches, `TRAINS_ENABLED` and `FLIGHTS_ENABLED`, also off by default.
The production image takes both sides from the same two server settings. A search is offered only if the backend also reports it available
(`flights_available`, `trains_available` of `/api/v1/me`). Never commit an `.env` file for
these switches.

## Local preview without Telegram

```powershell
$env:VITE_LOCAL_PREVIEW = 'true'
npm run dev                                  # then http://127.0.0.1:5173/
Remove-Item Env:VITE_LOCAL_PREVIEW           # afterwards: back to the real app
```

The real screens on made-up data, with a `LOCAL PREVIEW` label. No Telegram, backend,
database or key is needed, and nothing is sent: the answers are made in the page, the dev
server refuses `/api`, and the page may load nothing from other hosts. Open the label to
choose what the next search answers: results, loading, no results or an error. External links
are named in the label, not opened. Options: `?lang=de` (`en`, `fr`, `de`, `it`, `ru`),
`?flights=off`, `?trains=off`, `?view=website` (what a visitor of the site sees, without
Telegram: no settings button) and `?links=off` (as on a server with
`AVIASALES_SEARCH_LINKS_ENABLED` off: no Aviasales button, no round trip, no Business). The
label names the current view; without options it is a Telegram user with the link on.

Without the variable `npm run dev` is the real app with the real sign-in. The preview cannot
get into a build: the entry is swapped only by the dev server (`localPreview` in
`vite.config.ts`), and the folder `preview/` is not in the Docker context. It shows the
design and the flow only; it is not a check inside Telegram.

## Website with the real backend, locally

Needs `backend/.venv`, `node_modules`, `SESSION_SIGNING_KEY` in the root `.env` and, for the
searches, a running PostgreSQL with all migrations applied. The switches below live only in
the PowerShell window; `.env` is not changed. **With a search switched on, choosing a
station or searching sends real requests** to OJP or Travelpayouts.

Window 1, from `backend/` (add `$env:FLIGHTS_ENABLED = 'true'` or
`$env:TRAINS_ENABLED = 'true'` before the last line for real searches):

```powershell
$env:WEB_GUEST_ENABLED = 'true'
.\.venv\Scripts\python.exe -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000
```

Window 2, from `miniapp/`:

```powershell
$env:VITE_FLIGHTS_ENABLED = 'true'
$env:VITE_TRAINS_ENABLED = 'true'
npm run dev
```

Open <http://127.0.0.1:5173/> and check: the search opens without Telegram and without the
settings button; a search that is off in the backend is not offered; languages change the
airport names; a search shows results, "nothing found" or a clear message; reloading the
page works; the browser has no cookies or storage of the site. "Open in SBB" is shown only
if `MINIAPP_URL` and `OUTBOUND_SIGNING_KEY` are set, and it leads through `/out` of that
public address, not of the local backend. Stop both windows with Ctrl+C.

## Serving and Docker

The app is served by the backend from the **same origin** as the API: relative API URLs, no
CORS. Locally, build it and point the backend's `MINIAPP_DIST_PATH` at `dist/` (see
`backend/README.md`, "Serving the Mini App locally"). The Docker image builds it in a separate
stage of `backend/Dockerfile` and keeps only `dist/`. `docker-compose.production.yml` runs this
image behind a Cloudflare Tunnel.

## Layout

```
miniapp/
├── index.html              # loads telegram-web-app.js, then src/main.tsx
├── vite.config.ts          # dev proxy /api → 127.0.0.1:8000; Vitest (jsdom)
├── eslint.config.js        # typescript-eslint, react-hooks, no-console
├── preview/                # local preview on made-up data (dev server only)
└── src/
    ├── main.tsx            # Telegram ready/expand, theme, language, API client
    ├── App.tsx             # auth state, flights / trains tabs, place picker, settings, image
    ├── api/                # client (exchange, Bearer, 401 retry, places, /me), errors, session, types
    ├── telegram/webapp.ts  # wrapper over window.Telegram.WebApp
    ├── i18n/               # messages (en, fr, de, it, ru), provider
    ├── features/           # flights and trains: form state, validation, formatting, build switches
    ├── components/         # flight and train search screens, pickers, sheets, settings, status,
    │                       # PhotoHero (images), icons
    ├── assets/             # photos/ (WebP placeholders and their SVG sources)
    ├── hooks/              # useDebouncedValue, useRadioKeys, useScrollToResults, useZurichToday
    └── test/               # setup, a fake of the backend endpoints, API contract
```
