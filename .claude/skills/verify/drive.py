"""Send user actions to the fake Telegram API and print the bot's answers."""

import json
import time
import urllib.request

BASE = "http://127.0.0.1:18081"
USER = {"id": 7, "is_bot": False, "first_name": "Tester"}
REPLY_METHODS = ("sendMessage", "editMessageText")
_message_ids = iter(range(2, 10**9))


def log() -> list[dict]:
    """Return every call the bot made to the fake API so far."""
    return json.load(urllib.request.urlopen(BASE + "/control/log"))


def replies(start: int) -> list[dict]:
    """Return the messages the bot sent or edited after call number ``start``."""
    return [entry for entry in log()[start:] if entry["method"] in REPLY_METHODS]


def push(update: dict):
    """Queue one update for the bot's next ``getUpdates``."""
    request = urllib.request.Request(
        BASE + "/control/push", json.dumps(update).encode(), {"Content-Type": "application/json"}
    )
    urllib.request.urlopen(request)


def say(text: str, cid: int = 7, wait: float = 8) -> list[dict]:
    """Send ``text`` from chat ``cid`` and print the bot's replies."""
    message = {
        "message_id": next(_message_ids),
        "date": int(time.time()),
        "chat": {"id": cid, "type": "private"},
        "from": USER,
        "text": text,
    }
    if text.startswith("/"):
        message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    return send({"message": message}, f"USER: {text}", wait)


def tap(data: str, cid: int = 7, wait: float = 8) -> list[dict]:
    """Tap an inline button with callback ``data`` in chat ``cid`` and print the bot's replies."""
    query = {
        "id": str(time.time()),
        "from": USER,
        "chat_instance": "c",
        "data": data,
        "message": {"message_id": 999, "date": int(time.time()), "chat": {"id": cid, "type": "private"}},
    }
    return send({"callback_query": query}, f"TAP: {data}", wait)


def send(update: dict, label: str, wait: float) -> list[dict]:
    """Push ``update``, collect replies until ``wait`` seconds pass or 2.5 seconds after the first."""
    start = len(log())
    push(update)
    first_reply = None
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(0.5)
        if first_reply is None and replies(start):
            first_reply = time.time()
        if first_reply is not None and time.time() - first_reply > 2.5:
            break
    out = replies(start)
    print(f"\n>>> {label}")
    for entry in out:
        show(entry)
    if not out:
        print("   (no reply)")
    return out


def show(entry: dict):
    """Print one bot message with its parse mode, link preview setting and buttons."""
    preview = (entry.get("link_preview_options") or {}).get("is_disabled", "-")
    print(
        f"--- {entry['method']} chat={entry.get('chat_id')} "
        f"parse_mode={entry.get('parse_mode', '-')} preview_off={preview}"
    )
    print(entry["text"])
    markup = entry.get("reply_markup")
    if markup:
        buttons = [f"{b['text']} => {b['callback_data']}" for row in markup["inline_keyboard"] for b in row]
        print("[Buttons]", " | ".join(buttons))
