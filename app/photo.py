"""Parse dm photo order references and status responses.

foto.dm.de's order status page reads its data from CEWE's spot API. The
state codes below come from that page's JavaScript bundle, which groups them
into seven steps. dm doesn't document the codes; the meanings are read from
their names. "Mail" marks codes the page shows only for postal delivery.

1. Announced: ANNOUNCED, handed in at the store, not at the lab yet.
2. Received: SUBMITTED, INCOMING, PREPAYMENT, EXTERNAL, SPLITTED.
   CANCELLED and DROPPED end the order.
3. In production: PROCESSING, TRANSFERRED, PRODUCED.
4. Shipped: SHIPPED, RESHIPPED, on the way to the store or to the customer.
5. Transport, mail only: DELIVERY_DATA_TRANSMITTED, DELIVERY_START,
   DELIVERY_TRANSIT, DELIVERY_OUT_FOR_DELIVERY, DELIVERY_PICKUP at a parcel
   shop, DELIVERY_DELAY, DELIVERY_UNDELIVERABLE.
6. Delivered: DELIVERED, ready for pickup for store orders.
   RETURN ends the order.
7. Picked up: PICKED_UP ends the order.

A store order usually runs ANNOUNCED, SUBMITTED, PROCESSING, SHIPPED,
DELIVERED, PICKED_UP. The page shows step 7 for store orders only once it is
reached, so dm may never report PICKED_UP for them.
"""

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

from app.config import PHOTO_ORDER_CONFIG, PHOTO_ORDER_PAGE_URL

_ORDER_RE = re.compile(r"([0-9]{6})-?([0-9]{6})|[0-9]{8}|[0-9]{6}")
"""Match an order number: 12 digits with optional dash, 8 digits online, or 6 digits from a slip."""

_LOCATION_RE = re.compile(r"[A-Za-z0-9]{1,8}")

PHOTO_LINK_RE = re.compile(r"https?://foto\.dm\.de/\S*orderid=\S+", re.IGNORECASE)
"""Find a link to the order status page anywhere in a message."""

FINAL_STATES = frozenset({"PICKED_UP", "CANCELLED", "DROPPED", "RETURN"})
"""States after which an order is no longer polled."""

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
    """Identify a photo order the way the order status page does.

    Attributes:
        order_id: Normalized order number: "123456-123456", "12345678" or "123456".
        location_id: dm store number, required only for 6-digit order numbers.
    """

    order_id: str
    location_id: str = ""

    @property
    def page_url(self) -> str:
        """Return the URL of dm's order status page for this order."""
        return PHOTO_ORDER_PAGE_URL.format(order_id=self.order_id, location_id=self.location_id)

    @property
    def api_path(self) -> str:
        """Return the spot API request path, built like the order status page builds it."""
        if self.location_id or len(self.order_id) == 8:
            shop = self.location_id.upper() or "000"
            return f"forShop?config={PHOTO_ORDER_CONFIG}&shop={shop}&order={self.order_id}"
        return f"order?config={PHOTO_ORDER_CONFIG}&fullOrderId={self.order_id}"


class OrderRefError(ValueError):
    """Signal an unusable order reference; the message explains why in German for the user."""


def parse_order_ref(text: str, location: str = "") -> OrderRef:
    """Return the order reference in a status page link or a bare order number.

    The link carries its parameters in the URL fragment, as in
    ``auftragsstatus.html#/?orderid=…&locationid=…``. The status page sends
    "000" for "no store", so "000" counts as no store number.

    Raises:
        OrderRefError: The input is no usable order reference.
    """
    text = text.strip()
    if text.lower().startswith(("http://", "https://")):
        url = urlparse(text)
        if url.hostname != "foto.dm.de":
            raise OrderRefError("Der Link führt nicht zur Auftragsstatus-Seite auf foto.dm.de.")
        query = url.fragment.partition("?")[2] or url.query
        params = parse_qs(query)
        text = (params.get("orderid") or [""])[0]
        location = location or (params.get("locationid") or [""])[0]
        if not text:
            raise OrderRefError("In dem Link steht keine Auftragsnummer.")

    match = _ORDER_RE.fullmatch(text)
    if match is None:
        raise OrderRefError(
            "Das ist keine gültige Auftragsnummer. Erlaubt sind 12 Ziffern wie 123456-123456, "
            "8 Ziffern oder 6 Ziffern mit Marktnummer."
        )
    order_id = f"{match[1]}-{match[2]}" if match[1] else text

    location = location.strip()
    if location == "000":
        location = ""
    if location and not _LOCATION_RE.fullmatch(location):
        raise OrderRefError("Die Marktnummer darf nur aus Buchstaben und Ziffern bestehen.")
    if len(order_id) == 6 and not location:
        raise OrderRefError(
            "Für eine 6-stellige Auftragsnummer brauche ich die Marktnummer vom Abholschein. "
            "Beispiel: /foto 123456 1234"
        )
    return OrderRef(order_id, location)


@dataclass
class PhotoOrderStatus:
    """Hold the state of a photo order as dm reports it.

    Attributes:
        found: Whether dm knows the order.
        state_code: dm state code such as "SHIPPED", or None if the order is unknown.
        state_text: dm's German description of the state.
        description: The two largest order positions, such as "37x EK-FARBBILD-MATT/AGFA PREMIUM".
        store: Pickup store or delivery address on one line, such as "Marktallee 38, 48165 Münster".
    """

    found: bool
    state_code: str | None
    state_text: str
    description: str
    store: str = ""


def parse_order_status(data: dict) -> PhotoOrderStatus:
    """Return the order status in a spot API orderInfo response.

    The spot API answers an unknown order with HTTP 200 and
    ``summaryStateCode: "ERROR"``. The description lists the two positions
    with the highest quantity, so 37 prints come before one index print.

    Raises:
        ValueError: The response has no ``summaryStateCode``.
    """
    code = data.get("summaryStateCode")
    if not isinstance(code, str) or not code:
        raise ValueError("photo order response without summaryStateCode")
    if code == "ERROR":
        return PhotoOrderStatus(False, None, "", "")
    positions = [
        p
        for sub in data.get("subOrders") or []
        for p in (sub.get("positions") or [])
        if isinstance(p, dict) and p.get("description")
    ]
    positions.sort(key=lambda p: -(p.get("quantity") or 0))
    description = ", ".join(f"{p.get('quantity') or 1}x {p['description']}" for p in positions[:2])
    return PhotoOrderStatus(
        found=True,
        store=format_store(data.get("deliveryText")),
        state_code=code,
        state_text=(data.get("summaryStateText") or "").strip() or code,
        description=description,
    )


def format_store(delivery_text) -> str:
    r"""Return dm's multi-line delivery address on one line, without the company name.

    For example, "dm-drogerie markt\nMarktallee 38\n48165 Münster" becomes
    "Marktallee 38, 48165 Münster".
    """
    if not isinstance(delivery_text, str):
        return ""
    lines = [line.strip() for line in delivery_text.splitlines() if line.strip()]
    if len(lines) > 1 and lines[0].lower().startswith("dm-drogerie"):
        lines = lines[1:]
    return ", ".join(lines)


def state_icon(state_code: str | None) -> str:
    """Return the emoji for a dm state code: ❓ for an unknown order, ℹ️ for an unknown code."""
    if state_code is None:
        return "❓"
    return _STATE_ICONS.get(state_code, "ℹ️")
