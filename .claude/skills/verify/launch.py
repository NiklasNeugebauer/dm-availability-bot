"""Run the real bot entry point with its Telegram base URL pointed at fake_tg.py."""

import sys
from pathlib import Path

from telegram.ext import ApplicationBuilder

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

_build = ApplicationBuilder.build


def build(self):
    """Set the fake API's URLs, then build the application as usual."""
    self.base_url("http://127.0.0.1:18081/bot").base_file_url("http://127.0.0.1:18081/file/bot")
    return _build(self)


ApplicationBuilder.build = build

if __name__ == "__main__":
    from app.main import main

    main()
