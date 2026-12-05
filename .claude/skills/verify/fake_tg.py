"""Serve a minimal fake Telegram Bot API on 127.0.0.1:18081.

The bot's calls are recorded and readable at ``GET /control/log``. Updates
posted to ``POST /control/push`` are served to the bot's ``getUpdates``.
"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

PORT = 18081
LOCK = threading.Lock()
UPDATES: list[dict] = []
LOG: list[dict] = []
COUNTERS = {"update_id": 1, "message_id": 1000}

BOT_USER = {
    "id": 42,
    "is_bot": True,
    "first_name": "dm",
    "username": "dmtestbot",
    "can_join_groups": True,
    "can_read_all_group_messages": False,
    "supports_inline_queries": False,
}


def parse_body(handler: BaseHTTPRequestHandler) -> dict:
    """Return the request parameters, sent as JSON, form or multipart data."""
    length = int(handler.headers.get("Content-Length") or 0)
    raw = handler.rfile.read(length).decode()
    content_type = handler.headers.get("Content-Type", "")
    if "json" in content_type:
        return json.loads(raw or "{}")
    if "x-www-form-urlencoded" in content_type:
        return {key: values[0] for key, values in parse_qs(raw).items()}
    if "multipart" in content_type:
        boundary = content_type.split("boundary=")[1]
        fields = {}
        for part in raw.split("--" + boundary):
            if 'name="' not in part:
                continue
            name = part.split('name="')[1].split('"')[0]
            fields[name] = part.split("\r\n\r\n", 1)[1].rsplit("\r\n", 1)[0]
        return fields
    return {}


class Handler(BaseHTTPRequestHandler):
    """Answer Bot API methods and the two control endpoints."""

    def log_message(self, *args):
        """Keep the console quiet."""

    def send_json(self, payload):
        """Send a JSON response with status 200."""
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        """Return the recorded calls for ``/control/log``."""
        if self.path == "/control/log":
            with LOCK:
                self.send_json(LOG)
            return
        self.send_json({"ok": False})

    def do_POST(self):
        """Queue a control update or answer a Bot API method."""
        body = parse_body(self)
        if self.path == "/control/push":
            with LOCK:
                body["update_id"] = COUNTERS["update_id"]
                COUNTERS["update_id"] += 1
                UPDATES.append(body)
            self.send_json({"ok": True})
            return
        method = self.path.rsplit("/", 1)[-1]
        if method == "getMe":
            self.send_json({"ok": True, "result": BOT_USER})
        elif method == "getUpdates":
            self.send_json({"ok": True, "result": wait_for_updates(int(body.get("offset") or 0))})
        elif method in ("sendMessage", "editMessageText"):
            self.send_json({"ok": True, "result": record_message(method, body)})
        else:
            with LOCK:
                LOG.append({"method": method, **{k: v for k, v in body.items() if k != "commands"}})
            self.send_json({"ok": True, "result": True})


def wait_for_updates(offset: int) -> list[dict]:
    """Return the queued updates from ``offset`` on, waiting up to one second for one."""
    deadline = time.time() + 1
    while time.time() < deadline:
        with LOCK:
            updates = [u for u in UPDATES if u["update_id"] >= offset]
        if updates:
            return updates
        time.sleep(0.05)
    return []


def record_message(method: str, body: dict) -> dict:
    """Record a sent or edited message and return it as a Telegram Message."""
    for key in ("reply_markup", "link_preview_options"):
        if isinstance(body.get(key), str):
            body[key] = json.loads(body[key])
    with LOCK:
        COUNTERS["message_id"] += 1
        LOG.append({"method": method, **body})
        message_id = COUNTERS["message_id"]
    return {
        "message_id": message_id,
        "date": int(time.time()),
        "chat": {"id": int(body.get("chat_id") or 1), "type": "private"},
        "text": body.get("text", ""),
    }


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
