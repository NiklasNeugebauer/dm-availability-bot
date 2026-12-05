"""Tests for dm photo order tracking: parsing, storage, handlers and the periodic job."""

import contextlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from telegram.error import Forbidden, TimedOut

from app import bot, storage
from app.config import OUTAGE_NOTIFY_AFTER_CYCLES
from app.photo import OrderRef, OrderRefError, format_store, parse_order_ref, parse_order_status

FOUND = {
    "summaryStateCode": "SHIPPED",
    "summaryDate": "2026-12-04",
    "deliveryText": "dm-drogerie markt\nMarktallee 38\n48165 Münster",
    "summaryStateText": "Dein Auftrag wird in die Filiale geliefert und liegt in den nächsten 1-4 "
    "Werktagen für Dich zur Abholung bereit.",
    "subOrders": [
        {
            "stateCode": "SHIPPED",
            "positions": [
                {"quantity": 1, "description": "Negativ-Entwicklung Premium"},
                {"quantity": 37, "description": "EK-FARBBILD-MATT/AGFA PREMIUM"},
                {"quantity": 1, "description": "PhotoIndex Premium"},
            ],
        }
    ],
}
NOT_FOUND = {"summaryStateCode": "ERROR", "summaryStateText": "No order found (Customer number).  [VCN]"}


def answer(code: str, text: str = "") -> dict:
    return {**FOUND, "summaryStateCode": code, "summaryStateText": text or f"Status {code}"}


REF = OrderRef("528714-455046")
LINK = "https://foto.dm.de/service/auftragsstatus.html#/?orderid=528714-455046&locationid="


class TestParseOrderRef:
    def test_full_number_with_and_without_dash(self):
        assert parse_order_ref("528714-455046") == REF
        assert parse_order_ref("528714455046") == REF

    def test_link(self):
        assert parse_order_ref(LINK) == REF

    def test_link_with_location(self):
        ref = parse_order_ref(
            "https://foto.dm.de/service/auftragsstatus.html#/?orderid=123456&locationid=1234"
        )
        assert ref == OrderRef("123456", "1234")

    def test_link_to_other_host_rejected(self):
        with pytest.raises(OrderRefError):
            parse_order_ref("https://evil.example/#/?orderid=528714-455046")

    def test_six_digits_need_store(self):
        with pytest.raises(OrderRefError, match="Marktnummer|dm-Marktes"):
            parse_order_ref("123456")
        assert parse_order_ref("123456", "1234") == OrderRef("123456", "1234")

    def test_eight_digits_online(self):
        assert parse_order_ref("12345678") == OrderRef("12345678")

    def test_store_000_means_none(self):
        assert parse_order_ref("528714-455046", "000") == REF

    @pytest.mark.parametrize(
        "bad", ["", "abc", "12345", "1234567890123", "123456-12345", "²²²²²²", "٠١٢٣٤٥٦٧"]
    )
    def test_invalid(self, bad):
        with pytest.raises(OrderRefError):
            parse_order_ref(bad)

    def test_invalid_store(self):
        with pytest.raises(OrderRefError):
            parse_order_ref("123456", "12/34")

    def test_api_path_mirrors_tracking_page(self):
        assert REF.api_path == "order?config=1320&fullOrderId=528714-455046"
        assert OrderRef("12345678").api_path == "forShop?config=1320&shop=000&order=12345678"
        assert OrderRef("123456", "ab12").api_path == "forShop?config=1320&shop=AB12&order=123456"

    def test_page_url(self):
        assert REF.page_url == LINK


class TestParseOrderStatus:
    def test_found(self):
        status = parse_order_status(FOUND)
        assert status.found and status.state_code == "SHIPPED"
        assert "Abholung" in status.state_text
        assert status.description == "37x EK-FARBBILD-MATT/AGFA PREMIUM, 1x Negativ-Entwicklung Premium"
        assert status.store == "Marktallee 38, 48165 Münster"

    def test_store_formatting(self):
        assert (
            format_store("dm-drogerie markt\nMarktallee 38\n48165 Münster") == "Marktallee 38, 48165 Münster"
        )
        assert format_store("Max Muster\nWeg 1\n12345 Ort") == "Max Muster, Weg 1, 12345 Ort"
        assert format_store("") == "" and format_store(None) == ""

    def test_not_found(self):
        status = parse_order_status(NOT_FOUND)
        assert not status.found and status.state_code is None

    def test_malformed_raises(self):
        with pytest.raises(ValueError):
            parse_order_status({"foo": 1})


class TestStorage:
    def test_add_remove_and_cas(self):
        assert storage.add_photo_order(1, REF)
        assert not storage.add_photo_order(1, REF)
        assert storage.count_photo_orders(1) == 1
        status = parse_order_status(FOUND)
        assert storage.update_photo_order(1, REF, status, expected=None)
        assert not storage.update_photo_order(1, REF, status, expected=None)
        assert storage.list_photo_orders(1)[0]["state_code"] == "SHIPPED"
        assert storage.remove_photo_order(1, REF)
        assert storage.count_photo_orders(1) == 0

    def test_delete_chat_removes_orders(self):
        storage.add_photo_order(1, REF)
        storage.delete_chat(1)
        assert storage.count_photo_orders(1) == 0


class PhotoApi:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls: list[OrderRef] = []

    async def get_photo_order(self, ref):
        self.calls.append(ref)
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, Exception):
            raise item
        return parse_order_status(item)


class Recorder:
    def __init__(self):
        self.texts: list[str] = []
        self.kwargs: list[dict] = []

    async def reply_text(self, text, reply_markup=None, **kwargs):
        self.texts.append(text)
        self.kwargs.append({"reply_markup": reply_markup, **kwargs})

    edit_message_text = reply_text

    async def answer(self):
        pass


def make_update(text="", chat_id=1):
    rec = Recorder()
    msg = SimpleNamespace(reply_text=rec.reply_text, text=text)
    return SimpleNamespace(
        message=msg, effective_message=msg, effective_chat=SimpleNamespace(id=chat_id)
    ), rec


def make_ctx(api, args=None):
    return SimpleNamespace(args=args or [], application=SimpleNamespace(bot_data={"dm_api": api}))


class TestFotoCommand:
    async def test_add_found_order(self):
        update, rec = make_update()
        await bot.cmd_foto(update, make_ctx(PhotoApi(FOUND), ["528714-455046"]))
        row = storage.list_photo_orders(1)[0]
        assert row["state_code"] == "SHIPPED"
        assert "verfolge" in rec.texts[0] and "Abholung" in rec.texts[0]
        assert "📍 Marktallee 38, 48165 Münster" in rec.texts[0]
        assert row["store"] == "Marktallee 38, 48165 Münster"
        assert REF.page_url.replace("&", "&amp;") in rec.texts[0]
        assert rec.kwargs[0]["parse_mode"] == "HTML"

    async def test_add_by_link_and_bare_message(self):
        update, _rec = make_update(f"Hier mein Auftrag: {LINK} danke")
        await bot.on_photo_link(update, make_ctx(PhotoApi(FOUND)))
        assert storage.count_photo_orders(1) == 1

    async def test_add_unknown_order_is_kept(self):
        update, rec = make_update()
        await bot.cmd_foto(update, make_ctx(PhotoApi(NOT_FOUND), ["528714-455046"]))
        assert storage.list_photo_orders(1)[0]["state_code"] is None
        assert "nichts gefunden" in rec.texts[0]
        assert "noch nicht im System" in rec.texts[0] and "falsch" in rec.texts[0]

    async def test_add_finished_order_is_not_tracked(self):
        update, rec = make_update()
        await bot.cmd_foto(update, make_ctx(PhotoApi(answer("PICKED_UP")), ["528714-455046"]))
        assert storage.count_photo_orders(1) == 0
        assert "abgeschlossen" in rec.texts[0]

    async def test_add_with_api_failure_is_kept(self):
        update, rec = make_update()
        await bot.cmd_foto(update, make_ctx(PhotoApi(httpx.ConnectError("down")), ["528714-455046"]))
        assert storage.count_photo_orders(1) == 1
        assert "nicht erreichbar" in rec.texts[0]

    async def test_duplicate(self):
        storage.add_photo_order(1, REF)
        update, rec = make_update()
        api = PhotoApi(FOUND)
        await bot.cmd_foto(update, make_ctx(api, ["528714455046"]))
        assert "bereits" in rec.texts[0] and not api.calls

    async def test_invalid_input(self):
        update, rec = make_update()
        await bot.cmd_foto(update, make_ctx(PhotoApi(FOUND), ["123"]))
        assert storage.count_photo_orders(1) == 0
        assert "keine gültige" in rec.texts[0]

    async def test_cap(self, monkeypatch):
        monkeypatch.setattr("app.bot.MAX_PHOTO_ORDERS_PER_CHAT", 1)
        storage.add_photo_order(1, OrderRef("12345678"))
        update, rec = make_update()
        await bot.cmd_foto(update, make_ctx(PhotoApi(FOUND), ["528714-455046"]))
        assert storage.count_photo_orders(1) == 1
        assert "höchstens" in rec.texts[0]

    async def test_empty_list_says_so(self):
        update, rec = make_update()
        await bot.cmd_foto(update, make_ctx(PhotoApi(FOUND)))
        assert rec.texts[0].startswith("📸 Du verfolgst noch keine Fotoaufträge.")
        assert "Verwendung" in rec.texts[0]

    @pytest.mark.parametrize("interval, phrase", [(1, "jede Minute"), (30, "alle 30 Minuten")])
    async def test_unknown_order_names_interval(self, monkeypatch, interval, phrase):
        monkeypatch.setattr("app.config.CHECK_INTERVAL_MINUTES", interval)
        update, rec = make_update()
        await bot.cmd_foto(update, make_ctx(PhotoApi(NOT_FOUND), ["528714-455046"]))
        assert f"Ich frage {phrase} nach" in rec.texts[0]

    @pytest.mark.parametrize("interval, phrase", [(1, "in 1 Minute"), (30, "in 30 Minuten")])
    async def test_failed_add_names_retry_time(self, monkeypatch, interval, phrase):
        monkeypatch.setattr("app.config.CHECK_INTERVAL_MINUTES", interval)
        update, rec = make_update()
        await bot.cmd_foto(update, make_ctx(PhotoApi(httpx.ConnectError("down")), ["528714-455046"]))
        assert f"Ich frage {phrase} wieder nach" in rec.texts[0]

    async def test_list_and_remove_button(self):
        storage.add_photo_order(1, REF)
        update, rec = make_update()
        await bot.cmd_foto(update, make_ctx(PhotoApi(FOUND)))
        button = rec.kwargs[0]["reply_markup"].inline_keyboard[0][0]
        assert button.callback_data == "unfoto:528714-455046:"

        cb_rec = Recorder()
        query = SimpleNamespace(
            data=button.callback_data,
            answer=cb_rec.answer,
            edit_message_text=cb_rec.edit_message_text,
            message=SimpleNamespace(chat=SimpleNamespace(id=1)),
        )
        await bot.on_callback(SimpleNamespace(callback_query=query), make_ctx(PhotoApi(FOUND)))
        assert storage.count_photo_orders(1) == 0
        assert "verfolge Fotoauftrag 528714-455046 nicht mehr" in cb_rec.texts[0]

    async def test_list_command_shows_photo_orders_without_products(self):
        storage.add_photo_order(1, REF)
        storage.update_photo_order(1, REF, parse_order_status(FOUND), expected=None)
        update, rec = make_update()
        await bot.cmd_list(update, make_ctx(PhotoApi(FOUND)))
        assert "Fotoaufträge" in rec.texts[0] and "528714-455046" in rec.texts[0]
        assert "Marktallee 38" in rec.texts[0]

    async def test_check_command_refreshes_photo_orders(self):
        storage.add_photo_order(1, REF)
        update, rec = make_update()
        await bot.cmd_check(update, make_ctx(PhotoApi(answer("DELIVERED", "Abholbereit"))))
        assert "Abholbereit" in rec.texts[0]
        assert storage.list_photo_orders(1)[0]["state_code"] == "DELIVERED"
        assert len(rec.texts) == 1


class FakeBot:
    def __init__(self, error=None):
        self.messages: list[tuple[int, str]] = []
        self.error = error

    async def send_message(self, chat_id, text, **kwargs):
        if self.error is not None:
            raise self.error
        self.messages.append((chat_id, text))


def job_ctx(api, tg=None):
    return SimpleNamespace(application=SimpleNamespace(bot_data={"dm_api": api}), bot=tg or FakeBot())


def track(chat_id=1, state=None, ref=REF):
    storage.add_photo_order(chat_id, ref)
    if state is not None:
        storage.update_photo_order(chat_id, ref, parse_order_status(answer(state)), expected=None)


def backdate(column, days):
    ts = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
    with contextlib.closing(storage._connect()) as conn, conn:
        conn.execute(f"UPDATE photo_orders SET {column}=?", (ts,))


class TestPhotoJob:
    async def test_change_notifies_and_stores(self):
        track(1, "PROCESSING")
        ctx = job_ctx(PhotoApi(FOUND))
        await bot.check_all_photo_orders(ctx)
        assert len(ctx.bot.messages) == 1 and "Abholung" in ctx.bot.messages[0][1]
        assert "📍 Marktallee 38, 48165 Münster" in ctx.bot.messages[0][1]
        assert storage.list_photo_orders(1)[0]["state_code"] == "SHIPPED"

    async def test_unchanged_is_silent(self):
        track(1, "SHIPPED")
        ctx = job_ctx(PhotoApi(FOUND))
        await bot.check_all_photo_orders(ctx)
        assert ctx.bot.messages == []

    async def test_first_found_notifies(self):
        track(1)
        ctx = job_ctx(PhotoApi(FOUND))
        await bot.check_all_photo_orders(ctx)
        assert len(ctx.bot.messages) == 1

    async def test_final_state_notifies_and_removes(self):
        track(1, "DELIVERED")
        ctx = job_ctx(PhotoApi(answer("PICKED_UP", "Abgeholt")))
        await bot.check_all_photo_orders(ctx)
        assert "abgeschlossen" in ctx.bot.messages[0][1]
        assert storage.count_photo_orders(1) == 0

    async def test_shared_order_polled_once(self):
        track(1, "PROCESSING")
        track(2, "PROCESSING")
        api = PhotoApi(FOUND)
        ctx = job_ctx(api)
        await bot.check_all_photo_orders(ctx)
        assert len(api.calls) == 1
        assert {c for c, _ in ctx.bot.messages} == {1, 2}

    async def test_failed_send_is_retried(self):
        track(1, "PROCESSING")
        await bot.check_all_photo_orders(job_ctx(PhotoApi(FOUND), FakeBot(TimedOut())))
        assert storage.list_photo_orders(1)[0]["state_code"] == "PROCESSING"
        ctx = job_ctx(PhotoApi(FOUND))
        await bot.check_all_photo_orders(ctx)
        assert len(ctx.bot.messages) == 1

    async def test_blocked_chat_is_deleted(self):
        track(1, "PROCESSING")
        await bot.check_all_photo_orders(job_ctx(PhotoApi(FOUND), FakeBot(Forbidden("blocked"))))
        assert storage.count_photo_orders(1) == 0

    async def test_known_order_vanishing_is_ignored(self):
        track(1, "SHIPPED")
        backdate("created_at", 10)
        ctx = job_ctx(PhotoApi(NOT_FOUND))
        await bot.check_all_photo_orders(ctx)
        assert ctx.bot.messages == [] and storage.count_photo_orders(1) == 1

    async def test_never_found_expires(self):
        track(1)
        ctx = job_ctx(PhotoApi(NOT_FOUND))
        await bot.check_all_photo_orders(ctx)
        assert ctx.bot.messages == [] and storage.count_photo_orders(1) == 1
        backdate("created_at", 4)
        await bot.check_all_photo_orders(ctx)
        assert "nicht mehr" in ctx.bot.messages[0][1]
        assert storage.count_photo_orders(1) == 0

    async def test_idle_order_expires(self):
        track(1, "SHIPPED")
        backdate("changed_at", 31)
        ctx = job_ctx(PhotoApi(FOUND))
        await bot.check_all_photo_orders(ctx)
        assert "nicht geändert" in ctx.bot.messages[0][1]
        assert storage.count_photo_orders(1) == 0

    async def test_outage_warns_once_and_recovers(self):
        track(1, "SHIPPED")
        ctx = job_ctx(PhotoApi(httpx.ConnectError("down")))
        for _ in range(OUTAGE_NOTIFY_AFTER_CYCLES + 2):
            await bot.check_all_photo_orders(ctx)
        assert len(ctx.bot.messages) == 1 and "Fotoaufträge" in ctx.bot.messages[0][1]
        ctx.application.bot_data["dm_api"] = PhotoApi(FOUND)
        await bot.check_all_photo_orders(ctx)
        assert len(ctx.bot.messages) == 2 and "wieder" in ctx.bot.messages[1][1]

    async def test_no_orders_no_requests(self):
        api = PhotoApi(FOUND)
        await bot.check_all_photo_orders(job_ctx(api))
        assert api.calls == []


def test_migration_adds_store_column(tmp_path, monkeypatch):
    import sqlite3

    db = tmp_path / "old.db"
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "CREATE TABLE photo_orders (chat_id INTEGER NOT NULL, order_id TEXT NOT NULL, "
            "location_id TEXT NOT NULL DEFAULT '', state_code TEXT, state_text TEXT, description TEXT, "
            "created_at TEXT NOT NULL, changed_at TEXT NOT NULL, PRIMARY KEY (chat_id, order_id, location_id))"
        )
    monkeypatch.setattr("app.config.DB_PATH", str(db))
    storage.init_db()
    storage.init_db()
    storage.add_photo_order(1, REF)
    assert storage.update_photo_order(1, REF, parse_order_status(FOUND), expected=None)
    assert storage.list_photo_orders(1)[0]["store"] == "Marktallee 38, 48165 Münster"
