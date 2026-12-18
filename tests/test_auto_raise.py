import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from funpay_bot.handlers.scheduler import SchedulerMixin
from funpay_bot.management import ManagementFeatures


class Bot(SchedulerMixin, ManagementFeatures):
    pass


class AutoRaiseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot = self.bot = Bot()
        bot.state = Mock(d={"raise_due": {}, "jobs": {}})
        bot.cfg = Mock()
        bot.cfg.flag.side_effect = lambda s, *args: s in {"AutoRaise", "SellerStatus", "Notifications"}
        bot.cfg.number.return_value = 3600
        bot.cfg.get.return_value = "Europe/Moscow"
        bot.fp = Mock(categories=AsyncMock(return_value=[123, 224]), raise_lots=AsyncMock(return_value=28800))
        bot.say = AsyncMock()
        bot.lock = asyncio.Lock()
        bot.flush_order_cards = AsyncMock()
        bot.release_tick = AsyncMock()
        bot.rates_created = True
        clock = patch("funpay_bot.handlers.scheduler.time.time", return_value=1000)
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    async def test_repeat_and_single_line(self):
        bot = self.bot
        await bot.tick()
        self.clock.return_value += 3600
        await bot.tick()
        self.assertEqual(bot.say.await_count, 2)
        self.clock.return_value += 25200
        await bot.tick()
        self.assertEqual(bot.say.await_count, 4)
        self.assertEqual(bot.say.await_args.args, ("main", "⬆️ Лоты категории 224 подняты."))

    async def test_failed_notification_keeps_platform_delay(self):
        bot = self.bot
        bot.say.side_effect = [TimeoutError(), None]
        with self.assertLogs("FunPayBOT", "INFO") as logs:
            await bot.tick()
        self.assertEqual(bot.state.d["raise_due"], {"123": 29800, "224": 29800})
        self.assertIn("сбой уведомления Telegram", str(logs.output))
        self.assertIn("28800 с (FunPay)", str(logs.output))

    async def test_rate_limit_and_fallback(self):
        error = RuntimeError()
        error.wait_time = "7200"
        self.bot.fp.raise_lots.side_effect = [error, None]
        with self.assertLogs("FunPayBOT", "WARNING"):
            await self.bot.tick()
        self.assertEqual(self.bot.state.d["raise_due"], {"123": 8200, "224": 4600})
        self.bot.say.assert_awaited_once_with("main", "⬆️ Лоты категории 224 подняты.")

    async def test_bad_wait_does_not_block_next_category(self):
        self.bot.fp.raise_lots.side_effect = ["nan", TimeoutError()]
        with self.assertLogs("FunPayBOT", "WARNING"):
            await self.bot.tick()
        self.assertEqual(self.bot.state.d["raise_due"], {"123": 4600, "224": 1300})

    async def test_categories_failure_does_not_block_orders(self):
        self.bot.fp.categories.side_effect = TimeoutError()
        with self.assertLogs("FunPayBOT", "WARNING"):
            await self.bot.tick()
            await self.bot.tick()
        self.bot.fp.categories.assert_awaited_once()
        self.assertEqual(self.bot.release_tick.await_count, 2)

    async def test_order_failure_does_not_block_raise(self):
        self.bot.release_tick.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await self.bot.tick()
        self.assertEqual(self.bot.say.await_count, 2)

    async def test_offline(self):
        self.bot.cfg.flag.side_effect = lambda section, *args: section == "AutoRaise"
        await self.bot.tick()
        self.bot.fp.categories.assert_not_awaited()

    async def test_notifications_disabled(self):
        self.bot.cfg.flag.side_effect = lambda section, *args: section in {"SellerStatus", "AutoRaise"}
        await self.bot.tick()
        self.assertEqual(self.bot.fp.raise_lots.await_count, 2)
        self.bot.say.assert_not_awaited()

    async def test_restart_preserves_cooldown(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from funpay_bot.storage import State

        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            self.bot.state = State(path)
            await self.bot.tick()
            self.bot.state = State(path)
            self.clock.return_value += 600
            await self.bot.tick()
            self.assertEqual(self.bot.fp.raise_lots.await_count, 2)
            self.assertEqual(self.bot.state.d["raise_due"], {"123": 29800, "224": 29800})
