import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock

from funpay_bot.app import App
from funpay_bot.config import Config
from funpay_bot.framework import PluginConfigStore
from funpay_bot.funpay import FunPayClient
from funpay_bot.message_time import TimedMessages, message_time
from funpay_bot.management import BackupArchive, apply_pending_restore
from funpay_bot.storage import State


class Recovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = Config(self.root / "config.json")
        self.cfg.set("Telegram", "group_id", "-1")
        self.cfg.set("Telegram", "owner_id", "1")
        self.state = State(self.root / "data/state.json")
        self.data = self.state.d
        self.fp = FunPayClient(self.cfg)
        self.app = App(self.cfg, self.state, Obj(call=AsyncMock()), self.fp)
        for name in ("topic", "refresh_chat_controls", "flush_order_cards", "automate_message"):
            setattr(self.app, name, AsyncMock())
        self.plugin = Obj(event=AsyncMock())
        self.app.plugins = {"demo": self.plugin}
        self.sale = Obj(id="TEST", buyer_id=2, buyer_username="buyer", chat_id="3",
                        currency=Obj(name="RUB"), price=90, amount=1, subcategory=None,
                        description="item", date=datetime.now(), status=Obj(name="PAID"))
        self.details = Obj(**vars(self.sale), seller_id=1, sum=100)
        self.fp.account = Obj(id=1, get_sales=Mock(return_value=(None, [self.sale])),
                              get_order=Mock(return_value=self.details))
        self.fp.account.get_sales.__name__ = "get_sales"
        self.fp.account.get_order.__name__ = "get_order"

    async def test_confirmation_only_for_live_unreviewed_order(self):
        self.cfg.set("CONFIRMATIONREPLY", "enabled", "true")
        self.cfg.set("REVIEWREMINDER", "enabled", "true")
        self.app.send_buyer = AsyncMock()
        self.app.schedule = Mock()
        self.fp.order_status = AsyncMock()
        event = {"order_id": "TEST", "closed_at": self.app.started + 1}
        for result in ({"status": "REFUNDED", "has_review": False},
                       {"status": "CLOSED", "has_review": True}, None, {}):
            self.fp.order_status.return_value = result
            await self.app.confirmation_reply(event)
        self.fp.order_status.side_effect = TimeoutError
        with self.assertLogs(level="WARNING"):
            await self.app.confirmation_reply(event)
        self.app.send_buyer.assert_not_awaited()
        self.app.schedule.assert_not_called()
        self.fp.order_status.side_effect = None
        self.fp.order_status.return_value = {"status": "CLOSED", "has_review": False}
        await self.app.confirmation_reply(event)
        self.app.send_buyer.assert_awaited_once()
        self.app.schedule.assert_called_once_with("REVIEWREMINDER", event)

    async def test_offline_close_records_sale_silently(self):
        self.cfg.set("CONFIRMATIONREPLY", "enabled", "true")
        self.app.send_buyer = AsyncMock()
        self.app.schedule = Mock()
        self.details.status = Obj(name="CLOSED")
        event = self.fp.sale_event(self.sale)
        await self.app.confirmation_reply(event)
        await self.app.handle_event(dict(event, closed_at=self.app.started - 60))
        self.assertEqual(self.data["ledger"]["TEST"]["handled_status"], "CLOSED")
        self.app.send_buyer.assert_not_awaited()
        self.app.schedule.assert_not_called()

    async def test_queued_fulfillment_cancelled_when_closed(self):
        self.cfg.set("SellerStatus", "online", "true")
        self.fp.order_status = AsyncMock(return_value={"status": "CLOSED", "has_review": False})
        self.app.send_buyer = AsyncMock()
        row = {"status": "retry", "due": 0, "event": {"order_id": "TEST"}}
        self.data["notification_outbox"] = {"fulfillment:TEST": row}
        await self.app.notification_outbox_tick(time.time())
        self.assertEqual(row["status"], "cancelled")
        self.app.send_buyer.assert_not_awaited()

    def history_message(self, mid):
        return Obj(id=mid, chat_id=3, author_id=2, author="buyer",
                   original_time=f"2026-03-04T08:{mid:02}:00Z",
                   text=f"line <{mid}>", image_link=None)

    async def test_existing_topic_only_recovers_gap(self):
        self.cfg.set("SellerStatus", "online", "true")
        snapshot = {"kind": "baseline", "chat": "3", "latest": 12}
        await self.app.handle_event(snapshot)
        self.assertFalse(self.app.history_queue)
        self.data["topics"]["chat:3"] = 42
        self.state.finish_event({"id": "m:3:10"})
        await self.app.handle_event(snapshot)
        self.assertIn("3", self.app.history_queue)
        self.fp.account.get_chat_history = Mock()
        self.fp.invoke = AsyncMock(return_value=[self.history_message(n) for n in (13, 12, 11, 10)])
        await self.app.restore_chat("3", 42, 12)
        text = self.app.tg.call.await_args.kwargs["text"]
        self.assertLess(text.index("&lt;11"), text.index("&lt;12"))
        self.assertNotIn("&lt;10", text)
        self.assertNotIn("&lt;13", text)
        self.app.history_queue.clear()
        await self.app.handle_event(snapshot)
        self.assertFalse(self.app.history_queue)
        self.plugin.event.assert_not_called()
        self.app.automate_message.assert_not_called()

    async def test_new_topic_delivers_live_before_paginated_history(self):
        self.cfg.set("SellerStatus", "online", "true")
        async def create(key, title):
            self.data["topics"][key] = 42
        self.app.topic.side_effect = create
        self.app.tg.call.return_value = {"message_id": 25}
        self.fp.account.get_chat_history = Mock()
        msg = self.history_message
        old = msg(1)
        old.text = "a" * 4000
        self.fp.invoke = AsyncMock(side_effect=[[msg(4), msg(3), msg(2)], [msg(2), old]])
        await self.app.handle_event({"kind": "message", "id": "m:3:4", "chat": "3",
                                     "sent_time": "04.03.2026 11:04",
                                     "text": "latest", "username": "buyer"})
        self.assertIn("Загружаю", self.app.tg.call.await_args_list[0].kwargs["text"])
        self.assertIn("11:04", self.app.tg.call.await_args.kwargs["text"])
        self.fp.invoke.assert_not_awaited()
        self.assertIn("latest", self.app.tg.call.await_args.kwargs["text"])
        self.assertEqual(self.app.history_queue["3"][:2], (42, 4))
        await self.app.restore_chat("3", 42, 4)
        self.assertEqual(self.fp.invoke.await_args.kwargs["last_message_id"], 2)
        doc = self.app.tg.call.await_args.kwargs["document"][1].decode()
        self.assertEqual(self.app.tg.call.await_args.args, ("edit_message_media",))
        self.assertEqual(self.app.tg.call.await_args.kwargs["message_id"], 25)
        self.assertTrue(doc.endswith("[04.03.2026 11:02] buyer: line <2>\n[04.03.2026 11:03] buyer: line <3>"))
        self.assertEqual(doc.count("line <2>"), 1)
        self.app.automate_message.assert_awaited_once()
        self.plugin.event.assert_awaited_once()

    def test_funpay_json_and_html_clocks(self):
        class Account:
            def __parse_messages(self, rows):
                return [Obj(id=r["id"]) for r in rows]

        class Client(TimedMessages, Account):
            pass

        m, = Client()._Account__parse_messages([{"id": 9, "timestamp": 1704067200000}])
        self.assertEqual(message_time(m, self.cfg), "01.01.2024 03:00")
        self.cfg.set("General", "timezone", "UTC")
        self.assertEqual(message_time(m, self.cfg), "01.01.2024 00:00")
        m = Obj(html='<time datetime="2026-03-04T11:03:00+03:00"></time>')
        self.assertEqual(message_time(m, self.cfg), "04.03.2026 08:03")
        m.html = '<span class="chat-msg-date">12:30</span>'
        self.assertEqual(message_time(m, self.cfg), "12:30")
        m.html = '<div class="chat-msg-text">12:30</div>'
        self.assertEqual(message_time(m, self.cfg), "время неизвестно")

    async def test_short_history_edits_original_slot_after_restart(self):
        self.cfg.set("SellerStatus", "online", "true")
        self.data["topics"]["chat:3"] = 42
        self.data["chat_meta"] = {"3": {}}
        self.app.tg.call.return_value = {"message_id": 77}
        await self.app.reserve_history("3")
        self.state.finish_event({"id": "m:3:3"})
        self.state.save()
        self.app.state = State(self.state.path)
        self.app.queue_chat_history("3", latest=3)
        self.fp.account.get_chat_history = Mock()
        self.fp.invoke = AsyncMock(return_value=[self.history_message(n) for n in (3, 2, 1)])
        await self.app.restore_chat("3", 42, 3)
        edit = self.app.tg.call.await_args
        self.assertEqual(edit.args, ("edit_message_text",))
        self.assertEqual(edit.kwargs["message_id"], 77)
        text = edit.kwargs["text"]
        self.assertLess(text.index("11:01"), text.index("11:02"))
        self.assertNotIn("11:03", text)

    async def test_gap_and_duplicate(self):
        self.data["sales_head"] = ["OLDER"]
        await self.app.reconcile_sales()
        await self.app.handle_event(self.data["inbox"].pop("paid-card:TEST"))
        sale = self.data["inbox"].pop("o:TEST:PAID")
        await self.app.handle_event(sale)
        await self.app.handle_event(dict(sale, id="o:TEST:PAID:again"))
        self.plugin.event.assert_awaited_once()
        self.assertEqual(self.data["ledger"]["TEST"]["credit"], "90.00")
        self.assertEqual(self.data["order_cards"]["TEST"]["status"], "PAID")
        self.details.status = self.sale.status = Obj(name="REFUNDED")
        self.app._sales_due = 0
        await self.app.reconcile_sales()
        await self.app.handle_event(self.data["inbox"].pop("paid-card:TEST"))
        await self.app.handle_event(self.data["inbox"].pop("o:TEST:REFUNDED"))
        self.assertEqual(self.data["ledger"]["TEST"]["handled_status"], "REFUNDED")

    async def test_empty_page_preserves_checkpoint(self):
        self.data["sales_head"] = ["OLDER"]
        self.fp.sales_page = AsyncMock(return_value=(None, []))
        await self.app.reconcile_sales()
        self.assertEqual(self.data["sales_head"], ["OLDER"])

    async def test_clean_baseline(self):
        await self.app.reconcile_sales()
        self.app._sales_due = 0
        await self.app.reconcile_sales()
        self.assertFalse(self.data["inbox"])

    async def test_upgrade_does_not_fulfill_history(self):
        self.data["ledger"]["OLDER"] = {"status": "PAID"}
        await self.app.reconcile_sales()
        await self.app.handle_event(self.data["inbox"].pop("paid-card:TEST"))
        await self.app.handle_event(self.data["inbox"].pop("o:TEST:PAID"))
        self.plugin.event.assert_not_called()
        self.app.automate_message.assert_not_called()
        self.assertIn("TEST", self.data["ledger"])

    async def test_resume_pages(self):
        self.data["sales_head"] = ["OLD"]
        self.fp.sales_page = AsyncMock(side_effect=[
            ("next", [("NEW", "PAID", time.time())]),
            ("last", [("GAP", "CLOSED", time.time()), ("OLD", "CLOSED", time.time())]),
        ])
        await self.app.reconcile_sales()
        self.assertEqual(self.data["sales_scan"]["cursor"], "next")
        self.app._sales_due = 0
        await self.app.reconcile_sales()
        self.assertEqual(set(self.data["inbox"]), {"paid-card:NEW", "paid-card:GAP"})
        self.assertEqual(self.data["sales_head"], ["NEW"])

    async def test_fallback_becomes_full_sale(self):
        event = {"kind": "paid_card", "order_id": "TEST", "chat": "3", "buyer_id": 2}
        self.fp.account.get_sales.side_effect = [(None, []), (None, [self.sale])]
        self.assertFalse(await self.app.handle_event(event))
        self.assertTrue(self.data["order_cards"]["TEST"]["recovered_notice"])
        await self.app.handle_event(event)
        await self.app.handle_event(self.data["inbox"].pop("o:TEST:PAID"))
        self.assertNotIn("recovered_notice", self.data["order_cards"]["TEST"])
        self.assertEqual(self.data["ledger"]["TEST"]["credit"], "90.00")

    async def test_foreign_sale(self):
        self.details.seller_id = 9
        with self.assertRaises(ValueError):
            await self.fp.lookup_sale("TEST")

    async def test_ticket_requires_current_review(self):
        self.cfg.set("AUTOTICKET", "enabled", True)
        self.cfg.set("AUTOTICKET", "hour", "0")
        self.data["topics"]["main"] = 1
        self.data["order_cards"] = {"TEST": {"fulfilled": {"source": "manual"}}}
        self.fp.old_paid_orders = AsyncMock(return_value=["TEST"])
        context = {"messages": [], "status": "PAID", "chat": "3"}
        self.fp.ticket_context = AsyncMock(return_value=context)
        self.fp.send_ticket = AsyncMock(return_value="ticket")
        self.app.notify = self.app.say = AsyncMock()
        self.app.tg.call.return_value = {"message_id": 1}
        now = time.time()
        await self.app.ticket_tick(now)
        self.fp.send_ticket.assert_not_called()
        await self.app.service_callback("ticketreview:TEST:clear", 1, "main", {"message_id": 1})
        context["messages"].append((1, "changed"))
        await self.app.ticket_tick(now + 600)
        self.fp.send_ticket.assert_not_called()
        await self.app.service_callback("ticketreview:TEST:ambiguous", 1, "main", {"message_id": 1})
        await self.app.ticket_tick(now + 1200)
        await self.app.ticket_tick(now + 90000)
        self.fp.send_ticket.assert_awaited_once()
        self.assertIn("2) #TEST", self.fp.send_ticket.await_args.args[1])

    async def test_profile(self):
        self.fp.account.get_user = Mock(return_value=Obj(
            username="demo", id=1, banned=False, get_lots=lambda: []))
        self.fp.account.active_sales = 1
        self.fp.account.get_user.__name__ = "get_user"
        self.fp.balance = AsyncMock(return_value={"total": 90, "available": 0})
        self.data["ledger"]["TEST"] = {"status": "CLOSED", "confirmed_at": time.time()-47.5*3600,
                                       "credit": "90", "withdrawn": "10", "currency": "RUB"}
        self.app.card = AsyncMock()
        await self.app.release_callback("profile", 1)
        result = self.app.card.await_args.args[2]
        self.assertIn("За всё время", result)
        self.assertIn("1 ч · +80.00 RUB", result)
        await self.fp.profile()
        self.fp.account.get_sales.assert_called_once()

    def test_backup(self):
        folder = self.root / "plugins/notes"
        folder.mkdir(parents=True)
        for name, value in (("config.json", "{}"), ("notes.json", "[]"),
                            ("template.md", "текст"), ("skip.py", ""), ("log.log", "")):
            (folder / name).write_text(value)
        archive = BackupArchive.build(self.root, self.data)
        files = BackupArchive.read(archive)
        self.assertEqual(len(files), 5)
        fresh = self.root / "fresh"
        (fresh / "data").mkdir(parents=True)
        (fresh / "data/restore-pending.zip").write_bytes(archive)
        self.assertTrue(apply_pending_restore(fresh))
        self.assertFalse(apply_pending_restore(fresh))
        self.assertEqual((fresh / "plugins/notes/template.md").read_text(), "текст")
        self.assertFalse((fresh / "plugins/notes/skip.py").exists())
        self.assertFalse(BackupArchive.allowed("plugins/notes/../config.json"))
        self.assertFalse(BackupArchive.allowed("plugins/notes/plugin.py"))
        with self.assertRaises(ValueError):
            BackupArchive.validate_state({"ledger": {"TEST": {"credit": "90"}}}, {})

    def test_schema(self):
        path = self.cfg.path
        path.write_text(json.dumps({"autoraise": {"enabled": "yes", "interval_seconds": 77},
                                    "retired": {}, "telegram": {"token": "false", "old": 1},
                                    "reviewreply": {"5": {"enable": True, "text": "OK"}},
                                    "chattemplates": {"items": {"ABC": {"text": "ok"}}}}))
        Config(path)
        result = json.loads(path.read_text())
        self.assertEqual(result["autoraise"], {"enabled": True, "interval_seconds": "77"})
        self.assertNotIn("retired", result)
        self.assertNotIn("old", result["telegram"])
        self.assertEqual(result["telegram"]["token"], "false")
        self.assertIn("ABC", result["chattemplates"]["items"])
        self.assertEqual(result["reviewreply"]["5"]["text"], "OK")
        stamp = path.stat().st_mtime_ns
        Config(path)
        self.assertEqual(stamp, path.stat().st_mtime_ns)
        plugin = self.root / "extra.json"
        plugin.write_text('{"plugin":{"old":7}}')
        PluginConfigStore(plugin, {"Plugin": {"new": "false"}}, strict=True)
        self.assertEqual(json.loads(plugin.read_text()), {"plugin": {"new": False}})
