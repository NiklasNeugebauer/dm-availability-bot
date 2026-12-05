"""Read the configuration from environment variables and define the service URLs."""

import os


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        raise SystemExit(f"{name} must be an integer, got {os.environ[name]!r}") from None


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except ValueError:
        raise SystemExit(f"{name} must be a number, got {os.environ[name]!r}") from None


# Telegram
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")

# dm API endpoints (reverse-engineered from www.dm.de, may change without notice)
DM_AVAILABILITY_URL = "https://products.dm.de/availability/api/v2/tiles/DE/{dans}"
DM_PRODUCT_SEARCH_URL = "https://product-search.services.dmtech.com/de/search"
DM_STORE_BBOX_URL = "https://store-data-service.services.dmtech.com/stores/bbox/{nw_lat},{nw_lon},{se_lat},{se_lon}"
DM_STORE_ITEM_URL = "https://store-data-service.services.dmtech.com/stores/item/{store_id}"

PHOTO_ORDER_API_URL = "https://spot.photoprintit.com/spotapi/orderInfo/{path}"
PHOTO_ORDER_PAGE_URL = (
    "https://foto.dm.de/service/auftragsstatus.html#/?orderid={order_id}&locationid={location_id}"
)
PHOTO_ORDER_CONFIG = "1320"
"""dm Germany's account at CEWE, whose spot API serves foto.dm.de's order status page."""

# Geocoding (PLZ/city -> coordinates) via OpenStreetMap Nominatim
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "dm-availability-bot/0.1 (personal availability watcher)"

# Polling
CHECK_INTERVAL_MINUTES = _env_int("CHECK_INTERVAL_MINUTES", 30)

# Consecutive failed poll cycles at a store before its watchers are warned
OUTAGE_NOTIFY_AFTER_CYCLES = _env_int("OUTAGE_NOTIFY_AFTER_CYCLES", 3)

# Rate limiting: minimum seconds between requests to dm services
DM_MIN_REQUEST_INTERVAL = _env_float("DM_MIN_REQUEST_INTERVAL", 2)
DM_REQUEST_TIMEOUT = _env_float("DM_REQUEST_TIMEOUT", 30)

# How many DANs to query per availability request
AVAILABILITY_BATCH_SIZE = 25

# Store search radius around the geocoded point (km)
STORE_SEARCH_RADIUS_KM = _env_float("STORE_SEARCH_RADIUS_KM", 10)
MAX_STORE_RESULTS = 6

# Product search
SEARCH_PAGE_SIZE = 8

# Persistence
DB_PATH = os.environ.get("DB_PATH", "data/bot.db")

# Abuse protection
# Max products a single chat may watch (guards DB growth and per-chat poll cost).
MAX_SUBSCRIPTIONS_PER_CHAT = _env_int("MAX_SUBSCRIPTIONS_PER_CHAT", 15)
# Max stores a single chat may watch; every subscription is checked at every
# store, so poll cost scales with this too.
MAX_STORES_PER_CHAT = _env_int("MAX_STORES_PER_CHAT", 5)
# dm article numbers are far below this; the bound also guards against SQLite
# 64-bit INTEGER overflow from a forged/oversized value.
MAX_DAN = 10**10
MAX_PHOTO_ORDERS_PER_CHAT = _env_int("MAX_PHOTO_ORDERS_PER_CHAT", 10)
"""Maximum number of photo orders one chat may track."""
PHOTO_ORDER_NOT_FOUND_DAYS = _env_int("PHOTO_ORDER_NOT_FOUND_DAYS", 3)
"""Days to keep asking dm about an order number it doesn't know; new orders take hours to appear."""
PHOTO_ORDER_IDLE_DAYS = _env_int("PHOTO_ORDER_IDLE_DAYS", 30)
"""Days without a state change after which an order is dropped, for pickups dm never records."""
# In-memory product-name cache (dan -> name), bounded to avoid unbounded growth.
MAX_TITLE_CACHE = 1000
# Optional allowlist of Telegram chat IDs (comma-separated). Empty = open to everyone.
_allowed = os.environ.get("ALLOWED_CHAT_IDS", "").strip()
ALLOWED_CHAT_IDS = (
    frozenset(int(c) for c in _allowed.split(",") if c.strip()) if _allowed else frozenset()
)
