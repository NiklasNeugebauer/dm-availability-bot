---
name: verify
description: Run the real bot against a local fake Telegram Bot API and drive it like a chat user. Use to verify handler, text or poll-job changes.
---

# Verify the bot at its Telegram surface

`launch.py` starts `app.main` unchanged, except that the Telegram base URL
points at `fake_tg.py` on `127.0.0.1:18081`. `drive.py` sends messages and
button taps as updates and prints every `sendMessage` and `editMessageText`
the bot makes, with parse mode and buttons.

## Start

```sh
cd .claude/skills/verify
python3 fake_tg.py &
TELEGRAM_BOT_TOKEN=123:TEST DB_PATH=$(mktemp -d)/bot.db CHECK_INTERVAL_MINUTES=1 \
  ../../../.venv/bin/python launch.py > bot.log 2>&1 &
```

Run `uv sync --group dev` in the repo root first. The poll job first runs 30
seconds after start, then every `CHECK_INTERVAL_MINUTES`.

## Drive

```python
from drive import say, tap, log, show
say("/foto 528714-455046")          # command, from chat 7
say("text with a link", cid=8)      # plain message, another chat
tap("unfoto:528714-455046:")        # button with this callback data
```

To see a poll-job message, change the stored state in the SQLite database,
for example set `photo_orders.state_code` to an older code, then wait up to
one interval and read `log()`.

## Gotchas

- In cloud sessions, the network allows only some hosts. The photo order API
  `spot.photoprintit.com` needs to be on the list. The dm product APIs and
  Nominatim may be blocked, which makes `/store` and `/search` show their
  network error text.
- Commands need a `bot_command` entity; `say()` adds it for text starting with `/`.
- `fake_tg.py` keeps state in memory. Restart it for a clean log.
