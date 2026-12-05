"""Tests for the Telegram-facing handlers and the allowlist gate."""

from types import SimpleNamespace

import httpx
import pytest
from telegram.ext import ApplicationHandlerStop

from app import bot, config, storage
from app.dm_api import Product, Store


class Recorder:
    """Captures reply/edit text and markup from a handler."""

    def __init__(self):
        self.texts: list[str] = []
        self.markups: list = []

    async def reply_text(self, text, reply_markup=None, **kwargs):
        self.texts.append(text)
        self.markups.append(reply_markup)

    edit_message_text = reply_text

    async def answer(self):
        pass


class HandlerApi:
    def __init__(self, *, products=None, stores=None, store=None, availability=None, geo=None):
        self._products = products or []
        self._stores = stores or []
        self._store = store
        self._availability = availability or {}
        self._geo = geo

    async def search_products(self, query, page_size=8):
        return self._products

    async def find_stores(self, lat, lon, radius):
        return self._stores

    async def get_store(self, store_id):
        return self._store

    async def get_availability(self, store_id, dans):
        return self._availability

    async def geocode(self, query):
        return self._geo


def make_ctx(api, args=None):
    return SimpleNamespace(args=args or [], application=SimpleNamespace(bot_data={"dm_api": api}))


def make_message_update(chat_id=1):
    rec = Recorder()
    msg = SimpleNamespace(reply_text=rec.reply_text, location=None)
    update = SimpleNamespace(
        message=msg,
        effective_message=msg,
        effective_chat=SimpleNamespace(id=chat_id),
    )
    return update, rec


def make_callback_update(data, chat_id=1):
    rec = Recorder()
    query = SimpleNamespace(
        data=data,
        answer=rec.answer,
        edit_message_text=rec.edit_message_text,
        message=SimpleNamespace(chat=SimpleNamespace(id=chat_id)),
    )
    update = SimpleNamespace(
        callback_query=query,
        effective_message=SimpleNamespace(reply_text=rec.reply_text),
        effective_chat=SimpleNamespace(id=chat_id),
    )
    return update, rec


STORE = Store(store_id="D357", street="Hauptstr. 1", zip="44649", city="Herne", lat=51.5, lon=7.2)


class TestOnCallback:
    async def test_store_valid_adds_store(self):
        update, rec = make_callback_update("store:D357")
        await bot.on_callback(update, make_ctx(HandlerApi(store=STORE)))
        assert [(r["store_id"], r["store_name"]) for r in storage.get_stores(1)] == [
            ("D357", STORE.name)
        ]
        assert any("Hinzugefügt" in t for t in rec.texts)

    async def test_store_second_add_keeps_first(self):
        storage.add_store(1, "D111", "Bochum")
        update, rec = make_callback_update("store:D357")
        await bot.on_callback(update, make_ctx(HandlerApi(store=STORE)))
        assert {r["store_id"] for r in storage.get_stores(1)} == {"D111", "D357"}

    async def test_store_duplicate_add(self):
        storage.add_store(1, "D357", STORE.name)
        update, rec = make_callback_update("store:D357")
        await bot.on_callback(update, make_ctx(HandlerApi(store=STORE)))
        assert storage.count_stores(1) == 1
        assert any("bereits" in t for t in rec.texts)

    async def test_store_cap(self, monkeypatch):
        monkeypatch.setattr("app.bot.MAX_STORES_PER_CHAT", 1)
        storage.add_store(1, "D111", "Bochum")
        update, rec = make_callback_update("store:D357")
        await bot.on_callback(update, make_ctx(HandlerApi(store=STORE)))
        assert storage.count_stores(1) == 1
        assert any("höchstens" in t for t in rec.texts)

    async def test_store_invalid_id_rejected(self):
        update, rec = make_callback_update("store:not/a/valid id")
        await bot.on_callback(update, make_ctx(HandlerApi(store=STORE)))
        assert storage.get_stores(1) == []
        assert any("Ungültige Marktauswahl" in t for t in rec.texts)

    async def test_store_not_found(self):
        update, rec = make_callback_update("store:D999")
        await bot.on_callback(update, make_ctx(HandlerApi(store=None)))
        assert storage.get_stores(1) == []
        assert any("nicht gefunden" in t for t in rec.texts)

    async def test_unstore_removes(self):
        storage.add_store(1, "D357", "Herne")
        update, rec = make_callback_update("unstore:D357")
        await bot.on_callback(update, make_ctx(HandlerApi()))
        assert storage.get_stores(1) == []
        # The button only shows a number, so the confirmation names the store.
        assert any("Herne wurde entfernt" in t for t in rec.texts)

    async def test_unstore_unknown(self):
        update, rec = make_callback_update("unstore:D357")
        await bot.on_callback(update, make_ctx(HandlerApi()))
        assert any("nicht in deiner Liste" in t for t in rec.texts)

    async def test_sub_adds_subscription(self):
        storage.add_store(1, "D357", "Herne")
        ctx = make_ctx(HandlerApi(availability={}))
        ctx.application.bot_data["titles"] = {100: "Zahnpasta"}
        update, rec = make_callback_update("sub:100")
        await bot.on_callback(update, ctx)
        assert storage.has_subscription(1, 100) is True

    async def test_sub_invalid_dan_noop(self):
        storage.add_store(1, "D357", "Herne")
        update, rec = make_callback_update("sub:abc")
        await bot.on_callback(update, make_ctx(HandlerApi()))
        assert storage.count_subscriptions(1) == 0

    async def test_message_none_returns_cleanly(self):
        rec = Recorder()
        query = SimpleNamespace(data="store:D357", answer=rec.answer, message=None)
        update = SimpleNamespace(callback_query=query)
        await bot.on_callback(update, make_ctx(HandlerApi(store=STORE)))  # must not raise
        assert rec.texts == []

    async def test_unsub_removes(self):
        storage.add_store(1, "D357", "Herne")
        storage.add_subscription(1, 100, "Zahnpasta")
        update, rec = make_callback_update("unsub:100")
        await bot.on_callback(update, make_ctx(HandlerApi()))
        assert storage.has_subscription(1, 100) is False
        # The button only shows a number, so the confirmation names the product.
        assert any("Beobachtung von Zahnpasta beendet" in t for t in rec.texts)


class TestCommands:
    async def test_search_populates_title_cache(self):
        products = [Product(dan=100, brand="dontodent", title="Zahnpasta")]
        ctx = make_ctx(HandlerApi(products=products))
        update, rec = make_message_update()
        ctx.args = ["zahnpasta"]
        await bot.cmd_search(update, ctx)
        assert ctx.application.bot_data["titles"][100] == "dontodent Zahnpasta"
        # The full name lives in the message text; the button leads with the
        # always-visible action + number and repeats the name.
        assert "1. dontodent Zahnpasta" in rec.texts[-1]
        labels = [btn.text for row in rec.markups[-1].inline_keyboard for btn in row]
        assert labels == ["🔔 1 · dontodent Zahnpasta"]

    async def test_search_long_names_never_truncated(self):
        long_name = "X" * 100
        products = [Product(dan=100, brand="", title=long_name)]
        ctx = make_ctx(HandlerApi(products=products))
        update, rec = make_message_update()
        ctx.args = ["x"]
        await bot.cmd_search(update, ctx)
        assert long_name in rec.texts[-1]  # nothing cut off, no ellipsis
        labels = [btn.text for row in rec.markups[-1].inline_keyboard for btn in row]
        # The client may cut the label visually, but we send it complete.
        assert labels == [f"🔔 1 · {long_name}"]

    async def test_search_one_numbered_button_per_result(self):
        products = [Product(dan=100 + i, brand="", title=f"P{i}") for i in range(8)]
        ctx = make_ctx(HandlerApi(products=products))
        update, rec = make_message_update()
        ctx.args = ["p"]
        await bot.cmd_search(update, ctx)
        rows = rec.markups[-1].inline_keyboard
        assert [len(row) for row in rows] == [1] * 8  # full width for readability
        assert rows[0][0].callback_data == "sub:100"
        assert rows[7][0].callback_data == "sub:107"
        assert rows[7][0].text == "🔔 8 · P7"

    async def test_search_empty_query_usage(self):
        update, rec = make_message_update()
        await bot.cmd_search(update, make_ctx(HandlerApi(), args=[]))
        assert any("Verwendung" in t for t in rec.texts)

    async def test_store_lists_choices(self):
        api = HandlerApi(geo=(51.5, 7.2, "Herne"), stores=[STORE])
        update, rec = make_message_update()
        await bot.cmd_store(update, make_ctx(api, args=["44649"]))
        assert any("Wähle einen dm-Markt" in t for t in rec.texts)
        assert rec.markups[-1] is not None  # inline keyboard present

    async def test_store_not_geocodable(self):
        update, rec = make_message_update()
        await bot.cmd_store(update, make_ctx(HandlerApi(geo=None), args=["nirgendwo"]))
        assert any("konnte ich nicht finden" in t for t in rec.texts)

    async def test_store_no_args_shows_usage_when_empty(self):
        update, rec = make_message_update()
        await bot.cmd_store(update, make_ctx(HandlerApi(), args=[]))
        assert any("Verwendung" in t for t in rec.texts)
        assert rec.markups[-1] is None  # nothing to remove yet

    async def test_store_no_args_lists_stores_with_remove_buttons(self):
        storage.add_store(1, "D357", "Herne")
        storage.add_store(1, "D123", "Bochum")
        update, rec = make_message_update()
        await bot.cmd_store(update, make_ctx(HandlerApi(), args=[]))
        assert any("Herne" in t and "Bochum" in t for t in rec.texts)
        buttons = [btn for row in rec.markups[-1].inline_keyboard for btn in row]
        assert {btn.callback_data for btn in buttons} == {"unstore:D357", "unstore:D123"}

    async def test_list_groups_by_store(self):
        storage.add_store(1, "D357", "Herne")
        storage.add_store(1, "D123", "Bochum")
        storage.add_subscription(1, 100, "Zahnpasta")
        storage.update_status(1, 100, "D357", True, 3)
        update, rec = make_message_update()
        await bot.cmd_list(update, make_ctx(HandlerApi()))
        text = rec.texts[-1]
        assert "📍 Herne" in text and "📍 Bochum" in text
        assert "✅ verfügbar, 3 Stück" in text and "❓ noch nicht geprüft" in text
        # One unsubscribe button per product, not per store.
        assert len(rec.markups[-1].inline_keyboard) == 1

    async def test_check_queries_every_store(self):
        from app.dm_api import Availability

        storage.add_store(1, "D357", "Herne")
        storage.add_store(1, "D123", "Bochum")
        storage.add_subscription(1, 100, "Zahnpasta")

        calls = []

        class MultiStoreApi(HandlerApi):
            async def get_availability(self, store_id, dans):
                calls.append(store_id)
                return {100: Availability(100, store_id == "D357", 2, False)}

        update, rec = make_message_update()
        await bot.cmd_check(update, make_ctx(MultiStoreApi()))
        assert sorted(calls) == ["D123", "D357"]
        text = rec.texts[-1]
        assert "Herne:" in text and "Bochum:" in text
        assert "✅" in text and "❌" in text
        # The check also persisted per-store state.
        by_store = {r["store_id"]: r for r in storage.list_statuses(1)}
        assert by_store["D357"]["last_available"] == 1
        assert by_store["D123"]["last_available"] == 0

    async def test_check_without_setup(self):
        update, rec = make_message_update()
        await bot.cmd_check(update, make_ctx(HandlerApi()))
        assert any("Nichts zu prüfen" in t for t in rec.texts)

    async def test_list_empty(self):
        update, rec = make_message_update()
        await bot.cmd_list(update, make_ctx(HandlerApi()))
        assert any("Du beobachtest noch nichts" in t for t in rec.texts)


def status_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://example.invalid/x")
    return httpx.HTTPStatusError("boom", request=request, response=httpx.Response(code, request=request))


class RaisingApi:
    def __init__(self, exc: Exception | None = None):
        self.exc = exc or httpx.ConnectError("boom")

    async def search_products(self, query, page_size=8):
        raise self.exc

    async def find_stores(self, lat, lon, radius):
        raise self.exc

    async def get_store(self, store_id):
        raise self.exc

    async def get_availability(self, store_id, dans):
        raise self.exc

    async def geocode(self, query):
        raise self.exc


class TestDescribeError:
    def test_network(self):
        text = bot.describe_error(httpx.ConnectError("boom"))
        assert "nicht erreichbar" in text and "später erneut" in text

    def test_timeout(self):
        text = bot.describe_error(httpx.ReadTimeout("boom"))
        assert "Zeitüberschreitung" in text and "später erneut" in text

    def test_server_error_is_transient(self):
        text = bot.describe_error(status_error(503))
        assert "HTTP 503" in text and "später erneut" in text

    def test_rate_limit_is_transient(self):
        text = bot.describe_error(status_error(429))
        assert "HTTP 429" in text and "später erneut" in text

    def test_client_error_is_permanent(self):
        text = bot.describe_error(status_error(404))
        assert "HTTP 404" in text and "Schnittstelle" in text
        assert "später erneut" not in text

    def test_names_the_service(self):
        assert bot.describe_error(httpx.ConnectError("boom"), bot.GEOCODER).startswith(f"⚠️ {bot.GEOCODER}")


class TestHandlerErrors:
    async def test_search(self):
        update, rec = make_message_update()
        await bot.cmd_search(update, make_ctx(RaisingApi(), args=["x"]))
        assert rec.texts == [bot.describe_error(httpx.ConnectError("boom"))]

    async def test_store_geocode_names_the_geocoder(self):
        update, rec = make_message_update()
        await bot.cmd_store(update, make_ctx(RaisingApi(), args=["76133"]))
        assert rec.texts == [bot.describe_error(httpx.ConnectError("boom"), bot.GEOCODER)]

    async def test_check_names_store_and_cause(self):
        storage.add_store(1, "D357", "Herne")
        storage.add_subscription(1, 100, "Zahnpasta")
        update, rec = make_message_update()
        await bot.cmd_check(update, make_ctx(RaisingApi(status_error(404))))
        assert len(rec.texts) == 1
        assert "Herne" in rec.texts[0] and "HTTP 404" in rec.texts[0]

    async def test_callback_store(self):
        update, rec = make_callback_update("store:D357")
        await bot.on_callback(update, make_ctx(RaisingApi()))
        assert rec.texts == [bot.describe_error(httpx.ConnectError("boom"))]

    async def test_subscribe_reports_failed_initial_check(self):
        storage.add_store(1, "D357", "Herne")
        update, rec = make_message_update()
        ctx = make_ctx(RaisingApi(status_error(404)))
        ctx.application.bot_data["titles"] = {100: "Zahnpasta"}
        await bot._subscribe(update, ctx, 1, 100)
        assert storage.has_subscription(1, 100)
        assert "Herne: Abruf fehlgeschlagen" in rec.texts[0]
        assert "HTTP 404" in rec.texts[0]

    async def test_list_flags_stale_state_during_outage(self):
        storage.add_store(1, "D357", "Herne")
        storage.add_subscription(1, 100, "Zahnpasta")
        ctx = make_ctx(HandlerApi())
        ctx.application.bot_data["outages"] = {
            "D357": bot.Outage(config.OUTAGE_NOTIFY_AFTER_CYCLES, "dm ist kaputt.")
        }
        update, rec = make_message_update()
        await bot.cmd_list(update, ctx)
        assert rec.texts[0].startswith("⚠️")

    async def test_list_has_no_warning_without_outage(self):
        storage.add_store(1, "D357", "Herne")
        storage.add_subscription(1, 100, "Zahnpasta")
        update, rec = make_message_update()
        await bot.cmd_list(update, make_ctx(HandlerApi()))
        assert "⚠️" not in rec.texts[0]


class TestEnforceAllowlist:
    async def test_blocks_when_not_listed(self, monkeypatch):
        monkeypatch.setattr("app.config.ALLOWED_CHAT_IDS", frozenset({1}))
        update = SimpleNamespace(effective_chat=SimpleNamespace(id=2))
        with pytest.raises(ApplicationHandlerStop):
            await bot.enforce_allowlist(update, None)

    async def test_allows_when_listed(self, monkeypatch):
        monkeypatch.setattr("app.config.ALLOWED_CHAT_IDS", frozenset({1}))
        update = SimpleNamespace(effective_chat=SimpleNamespace(id=1))
        await bot.enforce_allowlist(update, None)  # must not raise

    async def test_open_when_empty(self, monkeypatch):
        monkeypatch.setattr("app.config.ALLOWED_CHAT_IDS", frozenset())
        update = SimpleNamespace(effective_chat=SimpleNamespace(id=999))
        await bot.enforce_allowlist(update, None)  # must not raise
