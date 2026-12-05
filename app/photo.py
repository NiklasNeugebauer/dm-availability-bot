"""dm photo orders: order references, the status API response, and the state model.

foto.dm.de's order tracking page is a front end for CEWE's "spot" API. The
state codes and their order below are taken from that page's own bundle.
"""

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

from app.config import PHOTO_ORDER_CONFIG, PHOTO_ORDER_PAGE_URL

# 12 digits (analog in store or online, optionally "123456-123456"),
# 8 digits (online), or 6 digits (analog pickup slip; needs the store number).
_ORDER_RE = re.compile(r"([0-9]{6})-?([0-9]{6})|[0-9]{8}|[0-9]{6}")
_LOCATION_RE = re.compile(r"[A-Za-z0-9]{1,8}")
# A link to the tracking page anywhere in a message.
PHOTO_LINK_RE = re.compile(r"https?://foto\.dm\.de/\S*orderid=\S+", re.IGNORECASE)

# Final states: once reached, the order is no longer polled.
PICKED_UP = "PICKED_UP"
FINAL_STATES = frozenset({PICKED_UP, "CANCELLED", "DROPPED", "RETURN"})
READY_FOR_PICKUP = "DELIVERED"  # for store pickup, "delivered" means it's in the store

_STATE_ICONS = {
    "ANNOUNCED": "📝",
    "SUBMITTED": "📥",
    "INCOMING": "📥",
    "PREPAYMENT": "📥",
    "EXTERNAL": "📥",
    "SPLITTED": "📥",
    "PROCESSING": "🖨",
    "TRANSFERRED": "🖨",
    "PRODUCED": "🖨",
    "SHIPPED": "🚚",
    "RESHIPPED": "🚚",
    "DELIVERY_DATA_TRANSMITTED": "🚚",
    "DELIVERY_START": "🚚",
    "DELIVERY_TRANSIT": "🚚",
    "DELIVERY_OUT_FOR_DELIVERY": "🚚",
    "DELIVERY_PICKUP": "📦",
    "DELIVERED": "🎉",
    "PICKED_UP": "✅",
    "CANCELLED": "🚫",
    "DROPPED": "🚫",
    "RETURN": "↩️",
    "DELIVERY_DELAY": "⏳",
    "DELIVERY_UNDELIVERABLE": "⚠️",
}


@dataclass(frozen=True)
class OrderRef:
    """What the tracking page needs to find an order."""

    order_id: str  # normalized: "123456-123456", "12345678" or "123456"
    location_id: str = ""  # dm store number; only needed for 6-digit orders

    @property
    def page_url(self) -> str:
        return PHOTO_ORDER_PAGE_URL.format(order_id=self.order_id, location_id=self.location_id)

    @property
    def api_path(self) -> str:
        """Request path below the spot API, mirroring the tracking page's own logic."""
        if self.location_id or len(self.order_id) == 8:
            shop = self.location_id.upper() or "000"
            return f"forShop?config={PHOTO_ORDER_CONFIG}&shop={shop}&order={self.order_id}"
        return f"order?config={PHOTO_ORDER_CONFIG}&fullOrderId={self.order_id}"


class OrderRefError(ValueError):
    """The input is not a usable order reference; the message says why (German, user-facing)."""


def parse_order_ref(text: str, location: str = "") -> OrderRef:
    """An order reference from a tracking-page link or a bare order number.

    Raises OrderRefError with a user-facing explanation on invalid input.
    """
    text = text.strip()
    if text.lower().startswith(("http://", "https://")):
        url = urlparse(text)
        if url.hostname != "foto.dm.de":
            raise OrderRefError("Das ist kein Link zur dm-Auftragsstatus-Seite (foto.dm.de).")
        # The parameters live in the fragment: …/auftragsstatus.html#/?orderid=…&locationid=…
        query = url.fragment.partition("?")[2] or url.query
        params = parse_qs(query)
        text = (params.get("orderid") or [""])[0]
        location = location or (params.get("locationid") or [""])[0]
        if not text:
            raise OrderRefError("In dem Link steht keine Auftragsnummer.")

    match = _ORDER_RE.fullmatch(text)
    if match is None:
        raise OrderRefError(
            "Das ist keine gültige Auftragsnummer. Erlaubt sind 12 Ziffern (z. B. 123456-123456), "
            "8 Ziffern oder 6 Ziffern mit Marktnummer."
        )
    order_id = f"{match[1]}-{match[2]}" if match[1] else text

    location = location.strip()
    if location == "000":
        location = ""  # the tracking page uses "000" for "no store"
    if location and not _LOCATION_RE.fullmatch(location):
        raise OrderRefError("Die Marktnummer darf nur aus Buchstaben und Ziffern bestehen.")
    if len(order_id) == 6 and not location:
        raise OrderRefError(
            "Für eine 6-stellige Auftragsnummer brauche ich die Nummer des dm-Marktes "
            "vom Abholschein, z. B. /foto 123456 1234"
        )
    return OrderRef(order_id, location)


@dataclass
class PhotoOrderStatus:
    found: bool
    state_code: str | None  # e.g. "SHIPPED"; None if not found
    state_text: str  # dm's own German description of the state
    state_date: str | None  # ISO date of the last state change
    description: str  # what was ordered, e.g. "37x EK-FARBBILD-MATT/AGFA PREMIUM"
    store: str = ""  # pickup store (or delivery address), e.g. "Marktallee 38, 48165 Münster"


def parse_order_status(data: dict) -> PhotoOrderStatus:
    """Interpret a spot API orderInfo response.

    An unknown order is answered with HTTP 200 and ``summaryStateCode: "ERROR"``.
    """
    code = data.get("summaryStateCode")
    if not isinstance(code, str) or not code:
        raise ValueError("photo order response without summaryStateCode")
    if code == "ERROR":
        return PhotoOrderStatus(False, None, "", None, "")
    positions = [
        p for sub in data.get("subOrders") or [] for p in (sub.get("positions") or [])
        if isinstance(p, dict) and p.get("description")
    ]
    # The biggest position is the most telling ("37x prints" over "1x index print").
    positions.sort(key=lambda p: -(p.get("quantity") or 0))
    description = ", ".join(f"{p.get('quantity') or 1}x {p['description']}" for p in positions[:2])
    return PhotoOrderStatus(
        found=True,
        store=format_store(data.get("deliveryText")),
        state_code=code,
        state_text=(data.get("summaryStateText") or "").strip() or code,
        state_date=data.get("summaryDate"),
        description=description,
    )


def format_store(delivery_text) -> str:
    """dm's multi-line delivery address as one line, without the redundant company name.

    "dm-drogerie markt\\nMarktallee 38\\n48165 Münster" -> "Marktallee 38, 48165 Münster"
    """
    if not isinstance(delivery_text, str):
        return ""
    lines = [line.strip() for line in delivery_text.splitlines() if line.strip()]
    if len(lines) > 1 and lines[0].lower().startswith("dm-drogerie"):
        lines = lines[1:]
    return ", ".join(lines)


def state_icon(state_code: str | None) -> str:
    if state_code is None:
        return "❓"
    return _STATE_ICONS.get(state_code, "ℹ️")
