# dm availability bot

Telegram bot that watches product availability at your local
**dm-drogerie markt** stores and notifies you when a product comes back in
stock or sells out. A chat can watch several stores at once — every
subscribed product is checked at each of them, so you can see where a
product is available right now.

It also tracks your dm photo orders from foto.dm.de and sends a message on
every status change until you pick the order up.

## How it works

Talk to the bot:

| Command | Description |
|---------|-------------|
| `/store <PLZ or city>` | Add a dm store (or just share a location) |
| `/store` | List your stores, remove with one tap |
| `/search <query>` | Search dm products, subscribe with one tap |
| `/subscribe <DAN>` | Watch a product by its dm article number |
| `/unsubscribe <DAN>` | Stop watching a product |
| `/list` | Your subscriptions with current status |
| `/check` | Check availability and photo orders right now |
| `/foto <link or order number> [store number]` | Track a dm photo order. Pasting the link to the order status page works too. |
| `/foto` | List your photo orders, remove with one tap |
| `/help` | Command overview |

A background job polls the dm availability API every `CHECK_INTERVAL_MINUTES`
(default 30) and sends a message whenever a watched product flips between
available and unavailable — one message per store, so you always know
*where* it changed. The first check after subscribing (or after adding a
store) only records the current state — you are notified on *changes*.

### Photo orders

Add an order with the link from foto.dm.de's order status page or with the
order number. The bot accepts three order number formats:

- 12 digits, such as `123456-123456`
- 8 digits, for online orders
- 6 digits, plus the store number from the pickup slip

The bot checks the order right away and replies with its current status.
After that it sends one message per status change, for example when the order
moves from production to the store. Each message names the pickup store and
links to dm's order status page.

If dm doesn't know the order number yet, the bot says so. Either the order is
not in dm's system yet, or the number is wrong.

The bot stops tracking an order and tells you in these cases:

- The order reaches a final state: picked up, cancelled or returned.
- dm still doesn't know the order after `PHOTO_ORDER_NOT_FOUND_DAYS`, default 3.
  New orders can take a few hours to appear.
- The status hasn't changed for `PHOTO_ORDER_IDLE_DAYS`, default 30.

A chat can track up to `MAX_PHOTO_ORDERS_PER_CHAT` orders, default 10.

If the check keeps failing for one of your stores, the bot says so once, with
the cause, and again when it works — a silent bot means nothing changed.

## Data sources

The bot talks to dm's public but **undocumented** web services (the same ones
www.dm.de uses). They may change without notice — they have before.

| Service | Endpoint |
|---------|----------|
| Product search | `https://product-search.services.dmtech.com/de/search?query=…` |
| Store availability | `https://products.dm.de/availability/api/v2/tiles/DE/{dans}?pickupStoreId={storeId}` |
| Store finder | `https://store-data-service.services.dmtech.com/stores/bbox/{nw},{se}` |
| Store details | `https://store-data-service.services.dmtech.com/stores/item/{storeId}` |
| Photo order status, CEWE's API behind foto.dm.de | `https://spot.photoprintit.com/spotapi/orderInfo/order?config=1320&fullOrderId=…` |
| Geocoding (PLZ/city) | `https://nominatim.openstreetmap.org/search` |

### dm server protection

- Minimum 2 seconds between consecutive requests to dm services
  (configurable via `DM_MIN_REQUEST_INTERVAL`)
- One availability request per store per poll cycle, DANs batched
  (25 per request), deduplicated across subscribers
- The poll cycle makes no requests when there are no subscriptions

Please keep the polling interval reasonable — this is meant as a personal
convenience bot, not a scraping farm.

## Tech stack

| Layer | Technology |
|-------|------------|
| Language | Python 3.11+ |
| Bot framework | python-telegram-bot (async, JobQueue) |
| HTTP client | httpx (async) |
| Persistence | SQLite (stdlib) |
| Packaging | uv + hatchling |
| Container | Docker |

## Project structure

```
app/
  config.py      Environment-based configuration, service URLs
  dm_api.py      dm API client: search, stores, availability parsing, geocoding, photo orders
  photo.py       Photo order references, status response parsing, state model
  storage.py     SQLite: stores per chat + subscriptions + per-store state + photo orders
  bot.py         Telegram handlers + periodic availability check
  main.py        Entrypoint: application setup, handler registration, job queue
tests/
  conftest.py    Temp-DB fixture, synthetic availability tiles
  test_dm_api.py
  test_storage.py
  test_bot.py
```

## Setup

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy the token.
2. Provide the token as `TELEGRAM_BOT_TOKEN`.

### Local development

```sh
export TELEGRAM_BOT_TOKEN=123456:ABC...
uv sync --group dev
uv run python -m app.main
```

### Running tests

```sh
uv run pytest tests/ -v
```

Tests cover tile parsing, geo helpers, rate limiting, persistence, the
handlers, and the notification logic. They run fully offline (mocked API).

## Configuration

All configuration is via environment variables:

| Variable | Default | Description |
|----------|---------|-------------|
| `TELEGRAM_BOT_TOKEN` | — | **Required.** Bot token from @BotFather |
| `CHECK_INTERVAL_MINUTES` | `30` | How often to poll availability |
| `OUTAGE_NOTIFY_AFTER_CYCLES` | `3` | Failed polls in a row at a store before its watchers are warned |
| `DM_MIN_REQUEST_INTERVAL` | `2` | Minimum seconds between dm requests |
| `DM_REQUEST_TIMEOUT` | `30` | Per-request timeout in seconds |
| `STORE_SEARCH_RADIUS_KM` | `10` | Store search radius around a location |
| `DB_PATH` | `data/bot.db` | SQLite database location |
| `MAX_SUBSCRIPTIONS_PER_CHAT` | `15` | Max products a single chat may watch |
| `MAX_STORES_PER_CHAT` | `5` | Max stores a single chat may watch |
| `ALLOWED_CHAT_IDS` | — | Optional comma-separated chat-ID allowlist (empty = open to everyone) |

## Deployment

```sh
echo "TELEGRAM_BOT_TOKEN=123456:ABC..." > .env
docker compose up -d --build
docker compose logs -f dm-bot
```

The `bot_data` volume persists the SQLite database (your stores and
subscriptions) across rebuilds. Databases from the single-store version
are migrated automatically on startup. The bot uses long polling — no inbound
ports, reverse proxy, or public hostname needed.

## Disclaimer

This project is not affiliated with dm-drogerie markt. It uses the same
web APIs the dm website calls, for personal use. Availability data
(including stock counts) is whatever dm reports — treat it as an estimate.
