# dm availability bot

Telegram bot that watches product availability at your local dm-drogerie
markt stores. It sends a message when a product comes back in stock or sells
out. A chat can watch several stores, and the bot checks every watched
product at each of them.

The bot also tracks your dm photo orders from foto.dm.de. It sends a message
on every status change until you pick the order up.

## How it works

Talk to the bot:

| Command | Description |
|---------|-------------|
| `/store <PLZ or city>` | Add a dm store. Sharing a location works too. |
| `/store` | List your stores, remove one with a tap |
| `/search <query>` | Search dm products, watch one with a tap |
| `/subscribe <DAN>` | Watch a product by its dm article number |
| `/unsubscribe <DAN>` | Stop watching a product |
| `/list` | Your watched products and photo orders with their status |
| `/check` | Check availability and photo orders now |
| `/foto <link or order number> [store number]` | Track a dm photo order. Pasting the link to the order status page works too. |
| `/foto` | List your photo orders, remove one with a tap |
| `/help` | Command overview |

A background job polls dm every `CHECK_INTERVAL_MINUTES`, default 30. When a
watched product changes between available and unavailable, the bot sends one
message per store, so you see which store changed. The first check after you
watch a product or add a store only records the current state. Messages
start with the next change.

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

#### Photo order states

dm's order status page groups the spot API's state codes into seven steps.
The bot sends a message on every change of the code, also within a step. The
message text is dm's own description of the state. dm doesn't document the
codes, so the meanings below are read from their names.

| Step | Codes | Meaning | Delivery | Icon |
|------|-------|---------|----------|------|
| 1. Announced | `ANNOUNCED` | Handed in at the store, not at the lab yet | store | 📝 |
| 2. Received | `SUBMITTED`, `INCOMING`, `PREPAYMENT`, `EXTERNAL`, `SPLITTED` | Order received, waiting for prepayment, sent to an external lab, or split into parts | both | 📥 |
| | `CANCELLED`, `DROPPED` | Cancelled. Tracking ends. | both | 🚫 |
| 3. In production | `PROCESSING`, `TRANSFERRED`, `PRODUCED` | In production, handed to the lab, produced | both | 🖨 |
| 4. Shipped | `SHIPPED`, `RESHIPPED` | On the way to the store or to you, or shipped again | both | 🚚 |
| 5. Transport | `DELIVERY_DATA_TRANSMITTED`, `DELIVERY_START`, `DELIVERY_TRANSIT`, `DELIVERY_OUT_FOR_DELIVERY` | With the parcel service, out for delivery | mail | 🚚 |
| | `DELIVERY_PICKUP` | At a parcel shop | mail | 📦 |
| | `DELIVERY_DELAY` | Delayed | mail | ⏳ |
| | `DELIVERY_UNDELIVERABLE` | Undeliverable | mail | ⚠️ |
| 6. Delivered | `DELIVERED` | Store order: ready for pickup. Mail order: delivered. | both | 🎉 |
| | `RETURN` | Returned. Tracking ends. | both | ↩️ |
| 7. Picked up | `PICKED_UP` | Picked up. Tracking ends. | both | ✅ |

A store order usually runs `ANNOUNCED`, `SUBMITTED`, `PROCESSING`, `SHIPPED`,
`DELIVERED`, `PICKED_UP`. The status page shows step 7 for store orders only
once it is reached, so dm may never report `PICKED_UP` for them. In that case
`PHOTO_ORDER_IDLE_DAYS` ends the tracking. An unknown code gets the ℹ️ icon,
and the bot keeps polling.

### Failures

If dm fails `OUTAGE_NOTIFY_AFTER_CYCLES` polls in a row, default 3, the bot
sends one warning with the cause. It sends one more message when polling works
again. A silent bot means nothing changed.

### Message icons

Status messages start with an icon, so you can sort them at a glance:

| Icon | Meaning |
|------|---------|
| ✅ ❌ ❓ | Available, unavailable, unknown |
| 📍 | Store |
| 🔍 | Search results |
| 🔔 🔕 | Watching started, watching stopped |
| 📋 | Your list |
| 📸 | Photo order action |
| 📝 📥 🖨 🚚 📦 🎉 | Photo order announced, received, in production, on its way, at the parcel shop, ready for pickup |
| 🚫 ↩️ ⏳ | Photo order cancelled, returned, delayed |
| ⚠️ | Error or limit reached |
| ℹ️ | Usage hint |

## Data sources

The bot calls dm's public but undocumented web services, the same ones
www.dm.de and foto.dm.de use. dm has changed them without notice before.

| Service | Endpoint |
|---------|----------|
| Product search | `https://product-search.services.dmtech.com/de/search?query=…` |
| Store availability | `https://products.dm.de/availability/api/v2/tiles/DE/{dans}?pickupStoreId={storeId}` |
| Store finder | `https://store-data-service.services.dmtech.com/stores/bbox/{nw},{se}` |
| Store details | `https://store-data-service.services.dmtech.com/stores/item/{storeId}` |
| Photo order status, CEWE's API behind foto.dm.de | `https://spot.photoprintit.com/spotapi/orderInfo/order?config=1320&fullOrderId=…` |
| Geocoding of PLZ or city | `https://nominatim.openstreetmap.org/search` |

### dm server protection

- At least 2 seconds between two requests to dm, set by `DM_MIN_REQUEST_INTERVAL`.
- One availability request per store per poll cycle. Each request asks for up
  to 25 DANs, and a DAN watched by several chats is asked for once.
- One status request per photo order per poll cycle, even if several chats
  track the order.
- No requests when nobody watches a product or tracks a photo order.

Keep the polling interval at 30 minutes or more. This is a bot for personal
use.

## Tech stack

| Layer | Technology |
|-------|------------|
| Language | Python 3.11+ |
| Bot framework | python-telegram-bot, async, with JobQueue |
| HTTP client | httpx, async |
| Persistence | SQLite from the standard library |
| Packaging | uv and hatchling |
| Container | Docker |

## Project structure

```
app/
  config.py       Configuration from environment variables, service URLs
  dm_api.py       dm API client: search, stores, availability, geocoding, photo orders
  photo.py        Photo order references, status response parsing, state icons
  storage.py      SQLite: stores, watched products, states, photo orders
  bot.py          Telegram handlers and the periodic check
  main.py         Entry point: application setup, handler registration, job queue
tests/
  conftest.py     Temporary database fixture, synthetic availability tiles
  test_dm_api.py
  test_storage.py
  test_bot.py
  test_handlers.py
  test_photo.py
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

### Running tests and lint

```sh
uv run pytest tests/ -v
uv run ruff check .
```

The tests cover response parsing, geo helpers, rate limiting, persistence, the
handlers and the notification logic. They run offline against mocked APIs.
Ruff also checks that docstrings follow PEP 257.

## Configuration

The bot reads its configuration from environment variables:

| Variable | Default | Description |
|----------|---------|-------------|
| `TELEGRAM_BOT_TOKEN` | none | Required. Bot token from @BotFather |
| `CHECK_INTERVAL_MINUTES` | `30` | Minutes between two polls |
| `OUTAGE_NOTIFY_AFTER_CYCLES` | `3` | Failed polls in a row before the bot warns |
| `DM_MIN_REQUEST_INTERVAL` | `2` | Minimum seconds between two dm requests |
| `DM_REQUEST_TIMEOUT` | `30` | Timeout per request in seconds |
| `STORE_SEARCH_RADIUS_KM` | `10` | Store search radius around a location |
| `DB_PATH` | `data/bot.db` | Location of the SQLite database |
| `MAX_SUBSCRIPTIONS_PER_CHAT` | `15` | Maximum products one chat may watch |
| `MAX_STORES_PER_CHAT` | `5` | Maximum stores one chat may add |
| `MAX_PHOTO_ORDERS_PER_CHAT` | `10` | Maximum photo orders one chat may track |
| `PHOTO_ORDER_NOT_FOUND_DAYS` | `3` | Days the bot keeps asking about an order dm doesn't know |
| `PHOTO_ORDER_IDLE_DAYS` | `30` | Days without a status change before the bot stops tracking an order |
| `ALLOWED_CHAT_IDS` | none | Comma-separated chat IDs allowed to use the bot. Empty allows everyone. |

## Deployment

```sh
echo "TELEGRAM_BOT_TOKEN=123456:ABC..." > .env
docker compose up -d --build
docker compose logs -f dm-bot
```

The `bot_data` volume keeps the SQLite database across rebuilds. The bot
migrates databases from older versions on startup. It uses long polling, so it
needs no inbound port, reverse proxy or public hostname. It needs outbound
access to the hosts in the data sources table and to Telegram.

## Disclaimer

This project is not affiliated with dm-drogerie markt. It calls the same web
APIs as the dm websites, for personal use. Availability data, including stock
counts, is what dm reports and can be off.
