"""Telegram handlers and the periodic availability check."""

import html
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.error import Forbidden, TelegramError
from telegram.ext import ApplicationHandlerStop, ContextTypes

from app import config, storage
from app.config import (
    MAX_DAN,
    MAX_PHOTO_ORDERS_PER_CHAT,
    MAX_STORES_PER_CHAT,
    MAX_SUBSCRIPTIONS_PER_CHAT,
    MAX_TITLE_CACHE,
    OUTAGE_NOTIFY_AFTER_CYCLES,
    PHOTO_ORDER_IDLE_DAYS,
    PHOTO_ORDER_NOT_FOUND_DAYS,
    STORE_SEARCH_RADIUS_KM,
)
from app.dm_api import Availability, DmApi
from app.photo import (
    FINAL_STATES,
    PHOTO_LINK_RE,
    OrderRef,
    OrderRefError,
    PhotoOrderStatus,
    parse_order_ref,
    state_icon,
)

logger = logging.getLogger(__name__)

# dm store IDs look like "D357"; validate before interpolating into a URL path.
STORE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,16}")

DM = "dm"
GEOCODER = "Die Ortssuche"
PHOTO_SERVICE = "Der dm-Fotoservice"

HTML = {"parse_mode": ParseMode.HTML, "link_preview_options": LinkPreviewOptions(is_disabled=True)}


def _is_permanent(exc: Exception) -> bool:
    """Return whether retrying won't help because the service rejects the request itself."""
    if not isinstance(exc, httpx.HTTPStatusError):
        return False
    code = exc.response.status_code
    return 400 <= code < 500 and code not in (408, 429)


def error_reason(exc: Exception, service: str = DM) -> str:
    """One sentence naming what went wrong, with ``service`` as its subject."""
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code == 429:
            return f"{service} begrenzt gerade die Anzahl der Anfragen, HTTP 429."
        if code >= 500:
            return f"{service} meldet einen Serverfehler, HTTP {code}."
        if _is_permanent(exc):
            return (
                f"{service} lehnt die Anfrage mit HTTP {code} ab. "
                "Vermutlich hat sich die Schnittstelle geändert."
            )
        return f"{service} antwortet mit HTTP {code}."
    if isinstance(exc, httpx.TimeoutException):
        return f"{service} antwortet nicht, Zeitüberschreitung nach {config.DM_REQUEST_TIMEOUT:.0f} Sekunden."
    if isinstance(exc, httpx.TransportError):
        return f"{service} ist nicht erreichbar, Netzwerkfehler."
    return f"{service} liefert eine unerwartete Antwort: {type(exc).__name__}."


def describe_error(exc: Exception, service: str = DM) -> str:
    """Return the error reason prefixed with ⚠️, plus whether trying again is worthwhile."""
    return f"⚠️ {error_reason(exc, service)} {retry_hint(exc)}"


def retry_hint(exc: Exception) -> str:
    """Return whether trying again is worthwhile, as one German sentence."""
    if _is_permanent(exc):
        return "Erneut versuchen hilft nicht. Der Bot muss angepasst werden."
    return "Bitte versuche es später erneut."


@dataclass
class Outage:
    """A store's current run of failed poll cycles."""

    failures: int
    reason: str


def _confirmed_outages(context: ContextTypes.DEFAULT_TYPE) -> dict[str, Outage]:
    """Return the stores that failed often enough in a row to tell users about."""
    outages = context.application.bot_data.get("outages", {})
    return {s: o for s, o in outages.items() if o.failures >= OUTAGE_NOTIFY_AFTER_CYCLES}


def _numbered_buttons(prefix: str, action: str, items: list[tuple]) -> list[list[InlineKeyboardButton]]:
    """One full-width '<prefix> <n> · <label>' button per (value, label) item.

    Telegram clients truncate labels that don't fit the screen, but the leading
    action + number always stays visible and the complete text lives in the
    numbered message above the keyboard — so nothing is ever lost.
    """
    return [
        [InlineKeyboardButton(f"{prefix} {i} · {label}", callback_data=f"{action}:{value}")]
        for i, (value, label) in enumerate(items, start=1)
    ]


def parse_dan(text: str) -> int | None:
    """Parse a dm article number from untrusted text, or None if invalid.

    Guards against non-numeric input, Unicode digits that ``int`` rejects,
    and values large enough to overflow SQLite's 64-bit INTEGER.
    """
    if not text.isdecimal():
        return None
    dan = int(text)
    return dan if 0 < dan < MAX_DAN else None


HELP_TEXT = (
    "Ich beobachte Produkte in deinen dm-Märkten und melde mich, wenn ein Produkt wieder "
    "verfügbar oder ausverkauft ist. Außerdem verfolge ich deine dm-Fotoaufträge.\n\n"
    "So fängst du an:\n"
    "1. Füge mit /store <PLZ oder Stadt> einen dm-Markt hinzu. Ein geteilter Standort geht auch.\n"
    "2. Suche mit /search <Produkt> ein Produkt und tippe auf 🔔.\n\n"
    "Ich prüfe jedes Produkt in allen deinen Märkten.\n\n"
    "Befehle:\n"
    "📍 /store <PLZ oder Stadt>: dm-Markt hinzufügen\n"
    "📍 /store: deine Märkte anzeigen und entfernen\n"
    "🔍 /search <Suchbegriff>: dm-Produkte suchen\n"
    "🔔 /subscribe <DAN>: Produkt über seine dm-Artikelnummer beobachten\n"
    "🔕 /unsubscribe <DAN>: Produkt nicht mehr beobachten\n"
    "📋 /list: deine Beobachtungen und Fotoaufträge mit Status\n"
    "🔄 /check: Verfügbarkeit und Fotoaufträge jetzt prüfen\n"
    "📸 /foto <Link oder Auftragsnummer>: dm-Fotoauftrag verfolgen. "
    "Den Link zur Auftragsstatus-Seite kannst du auch direkt schicken.\n"
    "📸 /foto: deine Fotoaufträge anzeigen und entfernen\n"
    "❔ /help: diese Hilfe\n\n"
    "Bei Fotoaufträgen melde ich jeden Statuswechsel, bis du den Auftrag abholst."
)


def get_api(context: ContextTypes.DEFAULT_TYPE) -> DmApi:
    """Return the shared dm API client."""
    return context.application.bot_data["dm_api"]


async def enforce_allowlist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Group -1 gate: drop updates from chats not on the allowlist (when one is set)."""
    if config.ALLOWED_CHAT_IDS and (
        update.effective_chat is None or update.effective_chat.id not in config.ALLOWED_CHAT_IDS
    ):
        raise ApplicationHandlerStop


def transition(last_available: int | None, current: bool) -> str | None:
    """Compare stored state with the current one.

    Returns "available" / "unavailable" on a change, None otherwise.
    The first check after subscribing (or at a newly added store) only
    seeds the state and never notifies.
    """
    if last_available is None:
        return None
    if bool(last_available) == current:
        return None
    return "available" if current else "unavailable"


def stale_note(updated_at: str | None) -> str:
    """Return a note for /list when a subscription hasn't been refreshed for a day or more.

    Active products refresh every poll cycle, so a stale timestamp means dm
    stopped returning the DAN (e.g. delisted) and the shown state is old.
    """
    if not updated_at:
        return ""
    try:
        ts = datetime.fromisoformat(updated_at)
    except ValueError:
        return ""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    days = (datetime.now(UTC) - ts).days
    if days < 1:
        return ""
    return f", zuletzt aktualisiert vor {days} {'Tag' if days == 1 else 'Tagen'}"


def _stock(count: int | None) -> str:
    return f", {count} Stück" if count is not None else ""


def status_line(name: str, availability: Availability | None) -> str:
    """Return one line with the store availability of a product, prefixed with ✅, ❌ or ❓."""
    if availability is None or availability.store_available is None:
        return f"❓ {name}: keine Marktdaten"
    if availability.store_available:
        line = f"✅ {name}: verfügbar{_stock(availability.store_stock)}"
    else:
        line = f"❌ {name}: nicht verfügbar"
    if availability.online_available:
        line += ", online bestellbar"
    return line


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Greet the user and show the help text."""
    await update.message.reply_text("Hallo! " + HELP_TEXT)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show the help text."""
    await update.message.reply_text(HELP_TEXT)


async def _reply_store_choices(update: Update, context: ContextTypes.DEFAULT_TYPE, lat: float, lon: float):
    try:
        stores = await get_api(context).find_stores(lat, lon, STORE_SEARCH_RADIUS_KM)
    except httpx.HTTPError as exc:
        await update.message.reply_text(describe_error(exc))
        return
    if not stores:
        await update.message.reply_text(
            f"📍 Im Umkreis von {STORE_SEARCH_RADIUS_KM:.0f} km gibt es keinen dm-Markt. "
            "Versuche einen anderen Ort."
        )
        return
    lines = ["📍 Wähle einen dm-Markt zum Hinzufügen:", ""]
    lines += [
        f"{i}. {s.name}, {f'{s.distance_km:.1f}'.replace('.', ',')} km" for i, s in enumerate(stores, start=1)
    ]
    keyboard = _numbered_buttons("➕", "store", [(s.store_id, s.name) for s in stores])
    await update.message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(keyboard))


STORE_USAGE = (
    "ℹ️ Verwendung: /store <PLZ oder Stadt>, zum Beispiel /store 76133. "
    "Du kannst mir auch einen Standort schicken."
)


async def cmd_store(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """List the chat's stores, or offer stores near a postal code or city."""
    query = " ".join(context.args)
    if not query:
        stores = storage.get_stores(update.effective_chat.id)
        if not stores:
            await update.message.reply_text(STORE_USAGE)
            return
        lines = ["📍 Deine Märkte. Zum Entfernen tippe auf 🗑:", ""]
        lines += [f"{i}. {s['store_name']}" for i, s in enumerate(stores, start=1)]
        lines += ["", STORE_USAGE]
        keyboard = _numbered_buttons("🗑", "unstore", [(s["store_id"], s["store_name"]) for s in stores])
        await update.message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(keyboard))
        return
    try:
        place = await get_api(context).geocode(query)
    except httpx.HTTPError as exc:
        await update.message.reply_text(describe_error(exc, GEOCODER))
        return
    if place is None:
        await update.message.reply_text(
            f'❓ Den Ort "{query}" konnte ich nicht finden. Versuche eine 5-stellige PLZ oder einen Stadtnamen.'
        )
        return
    lat, lon, _ = place
    await _reply_store_choices(update, context, lat, lon)


async def on_location(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Offer stores near a location the user shared."""
    location = update.message.location
    await _reply_store_choices(update, context, location.latitude, location.longitude)


async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Search dm products and offer a subscribe button for each result."""
    query = " ".join(context.args)
    if not query:
        await update.message.reply_text(
            "ℹ️ Verwendung: /search <Produkt>, zum Beispiel /search elmex zahnpasta"
        )
        return
    try:
        products = await get_api(context).search_products(query)
    except httpx.HTTPError as exc:
        await update.message.reply_text(describe_error(exc))
        return
    if not products:
        await update.message.reply_text(f'🔍 Für "{query}" habe ich keine Produkte gefunden.')
        return
    titles = context.application.bot_data.setdefault("titles", {})
    lines = [f'🔍 Ergebnisse für "{query}". Zum Beobachten tippe auf 🔔:', ""]
    for i, product in enumerate(products, start=1):
        titles.pop(product.dan, None)  # re-insert at the end (bounded LRU-ish cache)
        titles[product.dan] = product.name
        while len(titles) > MAX_TITLE_CACHE:
            titles.pop(next(iter(titles)))
        lines.append(f"{i}. {product.name}")
    keyboard = _numbered_buttons("🔔", "sub", [(p.dan, p.name) for p in products])
    await update.message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(keyboard))


async def _subscribe(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int, dan: int):
    reply = update.effective_message.reply_text
    stores = storage.get_stores(chat_id)
    if not stores:
        await reply("📍 Bitte füge zuerst mit /store <PLZ oder Stadt> einen dm-Markt hinzu.")
        return

    name = context.application.bot_data.get("titles", {}).get(dan)
    if name is None:
        try:
            results = await get_api(context).search_products(str(dan), page_size=3)
        except httpx.HTTPError:
            results = []  # fall back to a plain DAN label; still let the user subscribe
        matches = [p for p in results if p.dan == dan]
        name = matches[0].name if matches else f"DAN {dan}"

    # Cap check and insert run with no await between them, so on the single-threaded
    # event loop a double-tap can't slip past the limit.
    if not storage.has_subscription(chat_id, dan) and (
        storage.count_subscriptions(chat_id) >= MAX_SUBSCRIPTIONS_PER_CHAT
    ):
        await reply(
            f"⚠️ Du kannst höchstens {MAX_SUBSCRIPTIONS_PER_CHAT} Produkte beobachten. "
            "Beende zuerst eine Beobachtung mit /list."
        )
        return

    if not storage.add_subscription(chat_id, dan, name):
        await reply(f"🔔 Du beobachtest {name} bereits.")
        return

    # Seed the current state at every store so the first poll doesn't notify
    lines = [f"🔔 Ich beobachte {name}.", "Aktueller Status:"]
    failure = None
    for store in stores:
        try:
            availability = (await get_api(context).get_availability(store["store_id"], [dan])).get(dan)
        except Exception as exc:
            logger.exception("Initial availability check failed for DAN %s", dan)
            failure = exc
            lines.append(f"⚠️ {store['store_name']}: Abruf fehlgeschlagen")
            continue
        if availability is not None and availability.store_available is not None:
            storage.update_status(
                chat_id, dan, store["store_id"], availability.store_available, availability.store_stock
            )
        lines.append(status_line(store["store_name"], availability))
    if failure is not None:
        lines += ["", describe_error(failure)]
    await reply("\n".join(lines))


async def cmd_subscribe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Subscribe the chat to a product by its DAN."""
    dan = parse_dan(context.args[0]) if len(context.args) == 1 else None
    if dan is None:
        await update.message.reply_text(
            "ℹ️ Verwendung: /subscribe <DAN>. Die DAN ist die dm-Artikelnummer des Produkts."
        )
        return
    await _subscribe(update, context, update.effective_chat.id, dan)


async def cmd_unsubscribe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Stop watching a product by its DAN."""
    dan = parse_dan(context.args[0]) if len(context.args) == 1 else None
    if dan is None:
        await update.message.reply_text("ℹ️ Verwendung: /unsubscribe <DAN>")
        return
    name = storage.subscription_name(update.effective_chat.id, dan)
    if storage.remove_subscription(update.effective_chat.id, dan):
        await update.message.reply_text(f"🔕 Beobachtung von {name or f'DAN {dan}'} beendet.")
    else:
        await update.message.reply_text(f"❓ Du beobachtest DAN {dan} nicht.")


def _stored_status(row) -> str:
    if row["last_available"] is None:
        return "❓ noch nicht geprüft"
    if row["last_available"]:
        return f"✅ verfügbar{_stock(row['last_stock'])}"
    return "❌ nicht verfügbar"


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show the stored state of every subscription and photo order of the chat."""
    chat_id = update.effective_chat.id
    subscriptions = storage.list_subscriptions(chat_id)
    photo_orders = storage.list_photo_orders(chat_id)
    if not subscriptions and not photo_orders:
        await update.message.reply_text(
            "📋 Du beobachtest noch nichts. Mit /search findest du Produkte, mit /foto verfolgst du "
            "einen Fotoauftrag."
        )
        return
    e = html.escape
    lines = []
    keyboard = []
    if subscriptions:
        numbers = {row["dan"]: i for i, row in enumerate(subscriptions, start=1)}
        statuses = storage.list_statuses(chat_id)  # ordered by store, then product
        if any(row["store_id"] in _confirmed_outages(context) for row in statuses):
            lines += ["⚠️ Ich kann die Verfügbarkeit gerade nicht abrufen. Der Stand unten ist veraltet.", ""]
        if not statuses:
            lines += ["📍 Du hast noch keinen Markt gewählt.", ""]
            lines += [f"{numbers[row['dan']]}. {e(row['name'])}" for row in subscriptions]
        current_store = None
        for row in statuses:
            if row["store_name"] != current_store:
                if current_store is not None:
                    lines.append("")
                lines.append(f"📍 {e(row['store_name'])}")
                current_store = row["store_name"]
            lines.append(
                f"{numbers[row['dan']]}. {e(row['name'])}: {_stored_status(row)}{stale_note(row['updated_at'])}"
            )
        lines += ["", "Zum Beenden einer Beobachtung tippe auf 🗑."]
        keyboard = _numbered_buttons("🗑", "unsub", [(row["dan"], row["name"]) for row in subscriptions])
    if photo_orders:
        if lines:
            lines.append("")
        lines.append("📸 Fotoaufträge:")
        lines += [photo_order_line(row) for row in photo_orders]
        lines.append("Fotoaufträge verwaltest du mit /foto.")
    await update.message.reply_text(
        "\n".join(lines), reply_markup=InlineKeyboardMarkup(keyboard) if keyboard else None, **HTML
    )


async def cmd_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Check photo orders and product availability right now and store the results."""
    chat_id = update.effective_chat.id
    stores = storage.get_stores(chat_id)
    subscriptions = storage.list_subscriptions(chat_id)
    photo_orders = storage.list_photo_orders(chat_id)
    if photo_orders:
        await _check_photo_orders_now(update, context, photo_orders)
    if not stores or not subscriptions:
        if not photo_orders:
            await update.message.reply_text(
                "ℹ️ Nichts zu prüfen. Lege mit /store einen Markt fest und beobachte mit /search Produkte. "
                "Oder verfolge mit /foto einen Fotoauftrag."
            )
        return
    dans = [row["dan"] for row in subscriptions]
    # Snapshot of the stored states, used as the CAS expectation below.
    snapshot = {
        (row["store_id"], row["dan"]): row["last_available"] for row in storage.list_statuses(chat_id)
    }
    lines = []
    for store in stores:
        try:
            availability = await get_api(context).get_availability(store["store_id"], dans)
        except httpx.HTTPError as exc:
            await update.message.reply_text(
                f"⚠️ Die Prüfung für {store['store_name']} ist fehlgeschlagen. "
                f"{error_reason(exc)} {retry_hint(exc)}"
            )
            return
        if lines:
            lines.append("")
        lines.append(f"📍 {store['store_name']}:")
        for row in subscriptions:
            current = availability.get(row["dan"])
            lines.append(status_line(row["name"], current))
            if current is not None and current.store_available is not None:
                # CAS on the snapshot value so a concurrent store removal/re-add isn't clobbered.
                storage.update_status_cas(
                    chat_id,
                    row["dan"],
                    store["store_id"],
                    current.store_available,
                    current.store_stock,
                    expected=snapshot.get((store["store_id"], row["dan"])),
                )
    await update.message.reply_text("\n".join(lines))


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle an inline button: add or remove a store, subscription or photo order.

    Callback data comes from the client and can be forged, so every value
    is validated before use.
    """
    query = update.callback_query
    await query.answer()
    # callback_data is attacker-controllable (a modified client can send anything);
    # validate every value before using it.
    if not query.data or query.message is None:  # message is None for very old buttons
        return
    action, _, value = query.data.partition(":")
    chat_id = query.message.chat.id

    if action == "store":
        if not STORE_ID_RE.fullmatch(value):
            await query.edit_message_text("⚠️ Ungültige Marktauswahl.")
            return
        try:
            store = await get_api(context).get_store(value)
        except httpx.HTTPError as exc:
            await query.edit_message_text(describe_error(exc))
            return
        if store is None:
            await query.edit_message_text("❓ dm hat diesen Markt nicht gefunden.")
            return
        # Cap check and insert run with no await between them (double-tap safe).
        if storage.has_store(chat_id, store.store_id):
            await query.edit_message_text(f"📍 {store.name} ist bereits einer deiner Märkte.")
            return
        if storage.count_stores(chat_id) >= MAX_STORES_PER_CHAT:
            await query.edit_message_text(
                f"⚠️ Du kannst höchstens {MAX_STORES_PER_CHAT} Märkte beobachten. "
                "Entferne zuerst einen mit /store."
            )
            return
        storage.add_store(chat_id, store.store_id, store.name)
        await query.edit_message_text(
            f"📍 Hinzugefügt: {store.name}\n"
            "Ich prüfe deine beobachteten Produkte ab jetzt auch dort. "
            "Produkte findest du mit /search, deine Märkte verwaltest du mit /store."
        )
    elif action == "unstore":
        if not STORE_ID_RE.fullmatch(value):
            await query.edit_message_text("⚠️ Ungültige Marktauswahl.")
            return
        names = {s["store_id"]: s["store_name"] for s in storage.get_stores(chat_id)}
        removed = storage.remove_store(chat_id, value)
        await query.edit_message_text(
            f"🗑 {names.get(value, 'Der Markt')} wurde entfernt."
            if removed
            else "❓ Dieser Markt war nicht in deiner Liste."
        )
    elif action == "sub":
        dan = parse_dan(value)
        if dan is not None:
            await _subscribe(update, context, chat_id, dan)
    elif action == "unfoto":
        order_id, _, location_id = value.partition(":")
        try:
            ref = parse_order_ref(order_id, location_id)
        except OrderRefError:
            return
        removed = storage.remove_photo_order(chat_id, ref)
        await query.edit_message_text(
            f"🗑 Ich verfolge Fotoauftrag {ref.order_id} nicht mehr."
            if removed
            else f"❓ Fotoauftrag {ref.order_id} war nicht in deiner Liste."
        )
    elif action == "unsub":
        dan = parse_dan(value)
        if dan is None:
            return
        name = storage.subscription_name(chat_id, dan)
        removed = storage.remove_subscription(chat_id, dan)
        await query.edit_message_text(
            f"🔕 Beobachtung von {name or f'DAN {dan}'} beendet."
            if removed
            else f"❓ Du hast DAN {dan} nicht beobachtet."
        )


async def check_all_subscriptions(context: ContextTypes.DEFAULT_TYPE):
    """Periodic job: poll availability per store and notify on changes."""
    api = get_api(context)
    grouped = storage.subscriptions_by_store()
    outages: dict[str, Outage] = context.application.bot_data.setdefault("outages", {})
    for store_id in outages.keys() - grouped.keys():
        del outages[store_id]  # nobody watches this store any more
    pruned: set[int] = set()  # chats deleted mid-run (blocked the bot) — skip their other rows
    for store_id, subscriptions in grouped.items():
        dans = sorted({row["dan"] for row in subscriptions})
        try:
            availability = await api.get_availability(store_id, dans)
        except Exception as exc:
            failures = outages[store_id].failures + 1 if store_id in outages else 1
            outages[store_id] = Outage(failures, error_reason(exc))
            if failures == 1:
                logger.exception("Availability check failed for store %s", store_id)
            else:
                # The traceback is in the log from the first failure of this run.
                logger.warning(
                    "Availability check failed for store %s (%d in a row): %s", store_id, failures, exc
                )
            continue
        outages.pop(store_id, None)
        # Schema-drift canary: if we asked about DANs but got zero usable store
        # rows back, dm likely changed the tile format and we'd silently go quiet.
        if dans and not any(a.store_available is not None for a in availability.values()):
            logger.warning(
                "Store %s: no usable store availability for %d DAN(s) — dm schema may have changed",
                store_id,
                len(dans),
            )
        for row in subscriptions:
            if row["chat_id"] in pruned:
                continue
            current = availability.get(row["dan"])
            if current is None or current.store_available is None:
                continue
            change = transition(row["last_available"], current.store_available)
            if change is None:
                # Seeding or unchanged: no message to send, so persist immediately.
                storage.update_status_cas(
                    row["chat_id"],
                    row["dan"],
                    store_id,
                    current.store_available,
                    current.store_stock,
                    expected=row["last_available"],
                )
                continue
            if change == "available":
                text = f"✅ {row['name']} ist wieder verfügbar{_stock(current.store_stock)}."
            else:
                text = f"❌ {row['name']} ist nicht mehr verfügbar."
            text += f"\n📍 {row['store_name']}"
            # Persist the transition only after a successful send: a transient send
            # failure must not consume the change (the user would silently miss it).
            try:
                await context.bot.send_message(chat_id=row["chat_id"], text=text)
            except Forbidden:
                # User blocked the bot (or deleted the chat) — stop polling for them.
                logger.info("Chat %s blocked the bot; removing its data", row["chat_id"])
                storage.delete_chat(row["chat_id"])
                pruned.add(row["chat_id"])
                continue
            except TelegramError:
                # Transient (flood control, network): leave state so we retry next cycle.
                logger.exception("Failed to notify chat %s", row["chat_id"])
                continue
            storage.update_status_cas(
                row["chat_id"],
                row["dan"],
                store_id,
                current.store_available,
                current.store_stock,
                expected=row["last_available"],
            )
    await _report_outages(context, grouped, pruned)


async def _report_outages(context: ContextTypes.DEFAULT_TYPE, grouped: dict, pruned: set[int]):
    """Warn each chat once when its stores keep failing, and once more when they recover."""
    outages: dict[str, Outage] = context.application.bot_data.get("outages", {})
    confirmed = _confirmed_outages(context)
    warned: set[int] = context.application.bot_data.setdefault("outage_warned", set())

    failing: dict[int, dict[str, str]] = {}  # chat -> {store name: reason}, confirmed outages only
    unsettled: set[int] = set()  # chats with any store that failed this cycle
    chats: set[int] = set()
    for store_id, subscriptions in grouped.items():
        for row in subscriptions:
            chat_id = row["chat_id"]
            chats.add(chat_id)
            if store_id in outages:
                unsettled.add(chat_id)
            if store_id in confirmed:
                failing.setdefault(chat_id, {})[row["store_name"]] = confirmed[store_id].reason
    warned &= chats - pruned  # forget chats that left

    for chat_id in sorted(chats - pruned):
        if chat_id in failing and chat_id not in warned:
            stores = failing[chat_id]
            reasons = list(dict.fromkeys(stores.values()))
            text = "\n".join(
                [
                    f"⚠️ Die Verfügbarkeit war {OUTAGE_NOTIFY_AFTER_CYCLES}-mal hintereinander nicht abrufbar.",
                    "Betroffen:",
                    *(f"📍 {store}" for store in stores),
                    f"Grund: {' / '.join(reasons)}",
                    (
                        "Bis dahin aktualisiere ich deine Beobachtungen nicht. "
                        "Ich melde mich, sobald der Abruf wieder klappt."
                    ),
                ]
            )
        elif chat_id in warned and chat_id not in unsettled:
            text = "✅ Der Abruf der Verfügbarkeit klappt wieder. Deine Beobachtungen sind aktuell."
        else:
            continue
        try:
            await context.bot.send_message(chat_id=chat_id, text=text)
        except Forbidden:
            logger.info("Chat %s blocked the bot; removing its data", chat_id)
            storage.delete_chat(chat_id)
            warned.discard(chat_id)
            continue
        except TelegramError:
            # Leave the warned state untouched so the message is retried next cycle.
            logger.exception("Failed to send outage notice to chat %s", chat_id)
            continue
        if chat_id in failing:
            warned.add(chat_id)
        else:
            warned.discard(chat_id)


def photo_ref(row) -> OrderRef:
    """Return the order reference of a stored photo order row."""
    return OrderRef(row["order_id"], row["location_id"])


def photo_order_link(ref: OrderRef) -> str:
    """Return an HTML link to dm's order status page, labeled with the order number."""
    return f'<a href="{html.escape(ref.page_url)}">Auftrag {ref.order_id}</a>'


def photo_order_line(row) -> str:
    """One HTML line for a stored photo order."""
    ref = photo_ref(row)
    if row["state_code"] is None:
        return f"❓ {photo_order_link(ref)}: dm kennt den Auftrag noch nicht"
    line = f"{state_icon(row['state_code'])} {photo_order_link(ref)}: {html.escape(row['state_text'] or '')}"
    if row["store"]:
        line += f"\n      📍 {html.escape(row['store'])}"
    if row["description"]:
        line += f"\n      <i>{html.escape(row['description'])}</i>"
    return line


def photo_status_text(ref: OrderRef, status: PhotoOrderStatus) -> str:
    """Return an HTML message describing a freshly fetched order state."""
    text = f"{state_icon(status.state_code)} {photo_order_link(ref)}: {html.escape(status.state_text)}"
    if status.store:
        text += f"\n📍 {html.escape(status.store)}"
    if status.description:
        text += f"\n<i>{html.escape(status.description)}</i>"
    return text


def _age_days(timestamp: str | None) -> float:
    if not timestamp:
        return 0.0
    try:
        ts = datetime.fromisoformat(timestamp)
    except ValueError:
        return 0.0
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return (datetime.now(UTC) - ts).total_seconds() / 86400


def minutes(count: int) -> str:
    """Return a German minute count: "1 Minute" or "30 Minuten"."""
    return "1 Minute" if count == 1 else f"{count} Minuten"


def every_minutes(count: int) -> str:
    """Return a German interval: "jede Minute" or "alle 30 Minuten"."""
    return "jede Minute" if count == 1 else f"alle {count} Minuten"


FOTO_USAGE = (
    "ℹ️ Verwendung: /foto <Link oder Auftragsnummer> [Marktnummer], zum Beispiel /foto 123456-123456. "
    "Du kannst mir auch den Link zur Auftragsstatus-Seite schicken."
)


async def cmd_foto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """List the chat's photo orders, or start tracking the given one."""
    chat_id = update.effective_chat.id
    if not context.args:
        orders = storage.list_photo_orders(chat_id)
        if not orders:
            await update.message.reply_text(f"📸 Du verfolgst noch keine Fotoaufträge.\n\n{FOTO_USAGE}")
            return
        lines = ["📸 Deine Fotoaufträge. Zum Entfernen tippe auf 🗑:", ""]
        lines += [f"{i}. {photo_order_line(row)}" for i, row in enumerate(orders, start=1)]
        lines += ["", html.escape(FOTO_USAGE)]
        keyboard = _numbered_buttons(
            "🗑", "unfoto", [(f"{row['order_id']}:{row['location_id']}", row["order_id"]) for row in orders]
        )
        await update.message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(keyboard), **HTML)
        return
    if len(context.args) > 2:
        await update.message.reply_text(FOTO_USAGE)
        return
    try:
        ref = parse_order_ref(context.args[0], context.args[1] if len(context.args) == 2 else "")
    except OrderRefError as exc:
        await update.message.reply_text(f"⚠️ {exc}\n\n{FOTO_USAGE}")
        return
    await _add_photo_order(update, context, chat_id, ref)


async def on_photo_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Start tracking an order from a status page link sent without a command."""
    match = PHOTO_LINK_RE.search(update.message.text or "")
    if match is None:
        return
    try:
        ref = parse_order_ref(match.group(0))
    except OrderRefError as exc:
        await update.message.reply_text(f"⚠️ {exc}")
        return
    await _add_photo_order(update, context, update.effective_chat.id, ref)


async def _add_photo_order(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int, ref: OrderRef):
    reply = update.effective_message.reply_text
    if storage.count_photo_orders(chat_id) >= MAX_PHOTO_ORDERS_PER_CHAT and not any(
        photo_ref(row) == ref for row in storage.list_photo_orders(chat_id)
    ):
        await reply(
            f"⚠️ Du kannst höchstens {MAX_PHOTO_ORDERS_PER_CHAT} Fotoaufträge verfolgen. "
            "Entferne zuerst einen mit /foto."
        )
        return
    if not storage.add_photo_order(chat_id, ref):
        await reply(f"📸 Du verfolgst {photo_order_link(ref)} bereits.", **HTML)
        return

    try:
        status = await get_api(context).get_photo_order(ref)
    except Exception as exc:
        logger.exception("Initial photo order check failed for %s", ref.order_id)
        await reply(
            f"⚠️ Ich verfolge {photo_order_link(ref)}, konnte den Status aber nicht abrufen. "
            f"{html.escape(error_reason(exc, PHOTO_SERVICE))}\n"
            f"Ich frage in {minutes(config.CHECK_INTERVAL_MINUTES)} wieder nach.",
            **HTML,
        )
        return
    if not status.found:
        await reply(
            f"❓ Zu {photo_order_link(ref)} hat dm nichts gefunden.\n\n"
            "Entweder ist der Auftrag noch nicht im System angelegt, oder die Auftragsnummer ist falsch. "
            "Neue Aufträge erscheinen oft erst nach einigen Stunden. Bitte prüfe die Nummer.\n\n"
            f"Ich frage {every_minutes(config.CHECK_INTERVAL_MINUTES)} nach und melde mich, sobald dm "
            f"den Auftrag kennt. Nach {PHOTO_ORDER_NOT_FOUND_DAYS} Tagen ohne Treffer höre ich auf. "
            "Eine falsche Nummer entfernst du mit /foto.",
            **HTML,
        )
        return
    if status.state_code in FINAL_STATES:
        storage.remove_photo_order(chat_id, ref)
        await reply(
            f"{photo_status_text(ref, status)}\n\nDer Auftrag ist bereits abgeschlossen. Ich verfolge ihn nicht.",
            **HTML,
        )
        return
    storage.update_photo_order(chat_id, ref, status, expected=None)
    await reply(
        f"📸 Ich verfolge den Auftrag und melde jeden Statuswechsel.\n\n{photo_status_text(ref, status)}",
        **HTML,
    )


async def _check_photo_orders_now(update: Update, context: ContextTypes.DEFAULT_TYPE, orders: list):
    """Fetch, show and store every photo order of the chat for /check."""
    chat_id = update.effective_chat.id
    lines = ["📸 Fotoaufträge:"]
    for row in orders:
        ref = photo_ref(row)
        try:
            status = await get_api(context).get_photo_order(ref)
        except Exception as exc:
            logger.exception("Photo order check failed for %s", ref.order_id)
            lines.append(f"⚠️ {photo_order_link(ref)}: {html.escape(error_reason(exc, PHOTO_SERVICE))}")
            continue
        if not status.found:
            lines.append(photo_order_line(row))
            continue
        lines.append(photo_status_text(ref, status))
        if status.state_code in FINAL_STATES:
            storage.remove_photo_order(chat_id, ref)
            lines.append("Der Auftrag ist abgeschlossen. Ich verfolge ihn nicht mehr.")
        else:
            storage.update_photo_order(chat_id, ref, status, expected=row["state_code"])
    await update.message.reply_text("\n".join(lines), **HTML)


async def _notify(context: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str, pruned: set[int]) -> bool:
    """Send an HTML message; True if delivered. A chat that blocked the bot is deleted."""
    try:
        await context.bot.send_message(chat_id=chat_id, text=text, **HTML)
    except Forbidden:
        logger.info("Chat %s blocked the bot; removing its data", chat_id)
        storage.delete_chat(chat_id)
        pruned.add(chat_id)
        return False
    except TelegramError:
        logger.exception("Failed to notify chat %s", chat_id)
        return False
    return True


async def check_all_photo_orders(context: ContextTypes.DEFAULT_TYPE):
    """Periodic job: poll every tracked photo order and report each state change."""
    api = get_api(context)
    grouped: dict[OrderRef, list] = {}
    for row in storage.all_photo_orders():
        grouped.setdefault(photo_ref(row), []).append(row)
    outages: dict[OrderRef, Outage] = context.application.bot_data.setdefault("photo_outages", {})
    for ref in outages.keys() - grouped.keys():
        del outages[ref]
    pruned: set[int] = set()
    for ref, rows in grouped.items():
        try:
            status = await api.get_photo_order(ref)
        except Exception as exc:
            failures = outages[ref].failures + 1 if ref in outages else 1
            outages[ref] = Outage(failures, error_reason(exc, PHOTO_SERVICE))
            if failures == 1:
                logger.exception("Photo order check failed for %s", ref.order_id)
            else:
                logger.warning(
                    "Photo order check failed for %s (%d in a row): %s", ref.order_id, failures, exc
                )
            continue
        outages.pop(ref, None)
        for row in rows:
            if row["chat_id"] in pruned:
                continue
            await _process_photo_order(context, row, ref, status, pruned)
    await _report_photo_outages(context, grouped, pruned)


async def _process_photo_order(context, row, ref: OrderRef, status: PhotoOrderStatus, pruned: set[int]):
    chat_id = row["chat_id"]
    if not status.found:
        if row["state_code"] is None and _age_days(row["created_at"]) >= PHOTO_ORDER_NOT_FOUND_DAYS:
            text = (
                f"❓ dm kennt {photo_order_link(ref)} auch nach {PHOTO_ORDER_NOT_FOUND_DAYS} Tagen nicht. "
                "Ich verfolge den Auftrag nicht mehr. Bitte prüfe die Nummer und füge den Auftrag mit /foto "
                "neu hinzu."
            )
            if await _notify(context, chat_id, text, pruned):
                storage.remove_photo_order(chat_id, ref)
        return

    final = status.state_code in FINAL_STATES
    if status.state_code == row["state_code"]:
        if _age_days(row["changed_at"]) >= PHOTO_ORDER_IDLE_DAYS:
            text = (
                f"{photo_status_text(ref, status)}\n\n"
                f"Der Status hat sich seit {PHOTO_ORDER_IDLE_DAYS} Tagen nicht geändert. "
                "Ich verfolge den Auftrag nicht mehr. Mit /foto fügst du ihn wieder hinzu."
            )
            if await _notify(context, chat_id, text, pruned):
                storage.remove_photo_order(chat_id, ref)
        return

    text = photo_status_text(ref, status)
    if final:
        text += "\n\nDer Auftrag ist abgeschlossen. Ich verfolge ihn nicht mehr."
    if not await _notify(context, chat_id, text, pruned):
        return
    if final:
        storage.remove_photo_order(chat_id, ref)
    else:
        storage.update_photo_order(chat_id, ref, status, expected=row["state_code"])


async def _report_photo_outages(context: ContextTypes.DEFAULT_TYPE, grouped: dict, pruned: set[int]):
    """Warn each chat once when its photo orders keep failing, and once more on recovery."""
    outages: dict[OrderRef, Outage] = context.application.bot_data.get("photo_outages", {})
    warned: set[int] = context.application.bot_data.setdefault("photo_outage_warned", set())
    failing: dict[int, list[str]] = {}
    unsettled: set[int] = set()
    chats: set[int] = set()
    for ref, rows in grouped.items():
        outage = outages.get(ref)
        for row in rows:
            chats.add(row["chat_id"])
            if outage is not None:
                unsettled.add(row["chat_id"])
                if outage.failures >= OUTAGE_NOTIFY_AFTER_CYCLES:
                    failing.setdefault(row["chat_id"], []).append(outage.reason)
    warned &= chats - pruned

    for chat_id in sorted(chats - pruned):
        if chat_id in failing and chat_id not in warned:
            reasons = " / ".join(dict.fromkeys(failing[chat_id]))
            text = (
                f"⚠️ Der Status deiner Fotoaufträge war {OUTAGE_NOTIFY_AFTER_CYCLES}-mal hintereinander "
                "nicht abrufbar.\n"
                f"Grund: {html.escape(reasons)}\n"
                "Ich melde mich, sobald der Abruf wieder klappt."
            )
        elif chat_id in warned and chat_id not in unsettled:
            text = "✅ Der Abruf deiner Fotoaufträge klappt wieder."
        else:
            continue
        if not await _notify(context, chat_id, text, pruned):
            continue
        if chat_id in failing:
            warned.add(chat_id)
        else:
            warned.discard(chat_id)


async def poll_cycle(context: ContextTypes.DEFAULT_TYPE):
    """Run the periodic job: product availability first, then photo orders."""
    await check_all_subscriptions(context)
    await check_all_photo_orders(context)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Catch-all so a handler failure replies gracefully instead of only logging.

    Registering this also prevents PTB's default handler from logging the entire
    update (which contains user message content) at ERROR level.
    """
    logger.error("Error handling update", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message is not None:
        try:
            await update.effective_message.reply_text("⚠️ Etwas ist schiefgelaufen. Bitte versuche es erneut.")
        except TelegramError:
            pass
