"""Integration boundaries with the pinned Cardinal API and GitHub tree lookup."""

import json
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from funpay_bot import updates
from funpay_bot.bootstrap import verify_api
from funpay_bot.funpay import FunPayClient


class ApiNoticeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = NS(
            cfg=NS(c=Mock()), state=NS(d={}, save=Mock()),
            restart_requested=False, say=AsyncMock(),
        )
        self.app.cfg.c.getboolean.return_value = True
        self.local = json.loads((updates.ROOT / "vendor/api-lock.json").read_text())["tree"]

    def test_directory_only(self):
        verify_api()
        with patch.object(updates.urllib.request, "urlopen") as opener:
            read = opener.return_value.__enter__.return_value.read
            read.return_value = json.dumps({
                "sha": "2" * 40,
                "tree": [{"path": "plugins", "type": "tree", "sha": "3" * 40},
                         {"path": "FunPayAPI", "type": "tree", "sha": self.local}],
            }).encode()
            self.assertEqual(updates.latest_api_tree(), self.local)
            for invalid in ([], [{"path": "FunPayAPI", "type": "tree", "sha": "bad"}]):
                read.return_value = json.dumps({"tree": invalid}).encode()
                with self.assertRaises(ValueError):
                    updates.latest_api_tree()

    async def test_one_notification_per_new_tree(self):
        with patch.object(updates, "latest_api_tree", side_effect=[self.local, "a"*40, "a"*40, "b"*40]):
            for count in (0, 1, 1, 2):
                await updates.check_api_once(self.app)
                self.assertEqual(self.app.say.await_count, count)
        args = self.app.say.await_args
        self.assertEqual(args.args[0], "main")
        button = args.kwargs["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button["url"], updates.API_HISTORY)
        self.assertNotIn("callback_data", button)

    async def test_failure_does_not_acknowledge(self):
        with patch.object(updates, "latest_api_tree", side_effect=[TimeoutError(), "a"*40, "a"*40]):
            self.app.say.side_effect = [OSError(), None]
            with self.assertLogs(updates.LOG, level="WARNING"):
                await updates.check_api_once(self.app)
                await updates.check_api_once(self.app)
            self.assertFalse(self.app.state.d)
            await updates.check_api_once(self.app)
            self.app.state.save.assert_called_once()

    async def test_disabled(self):
        self.app.cfg.c.getboolean.return_value = False
        with patch.object(updates, "latest_api_tree") as check:
            await updates.check_api_once(self.app)
            check.assert_not_called()


class FeedTests(unittest.TestCase):
    def test_feed_drained_without_new_tag(self):
        fp = FunPayClient(None)
        runner = fp.runner = Mock()
        runner.get_updates.return_value = {"objects": []}
        runner.parse_updates.return_value = []
        runner.events_feed.read.return_value = iter([NS(order=NS(id="test"))])
        fp.normalize_event = Mock(return_value=[{"kind": "order"}])
        self.assertEqual(fp.read_events(), [{"kind": "order"}])

    def test_full_order_no_duplicate_lookup(self):
        fp = FunPayClient(None)
        fp.account = Mock(id=1)
        fp.account.get_chat_by_node_name.return_value = NS(id=42)
        order = NS(id="TEST", buyer_id=2, seller_id=1, buyer_username="buyer",
                   is_event_order=True, status=NS(name="PAID"), currency=NS(name="RUB"),
                   description="Sample", amount=2, price=10, subcategory=NS(id=7),
                   chat_id="users-1-2")
        event = fp.sale_event(order)
        self.assertEqual((event["chat"], event["category"], event["amount"]), ("42", "7", 2))
        fp.account.get_order.assert_not_called()
        order.seller_id = 3
        with self.assertRaises(ValueError):
            fp.sale_event(order)

    def test_chat_node_key(self):
        fp = FunPayClient(None)
        runner = fp.runner = Mock()
        runner.get_updates.return_value = {"objects": []}
        event = type("LastChatMessageChangedEvent", (), {})()
        event.chat = NS(id=3, node_name="users-1-2", node_msg_id=7, name="buyer")
        runner.parse_updates.return_value = [event]
        runner.last_messages_ids = {"users-1-2": 7}
        runner.events_feed.read.return_value = []
        fp.read_events()
        self.assertFalse(fp.pending_chats)
