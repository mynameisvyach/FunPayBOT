import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

from funpay_bot import bootstrap
from funpay_bot.app import App
from funpay_bot.auth_recovery import AuthRecovery
from funpay_bot.config import Config
from funpay_bot.funpay import FunPayClient
from funpay_bot.storage import State


class UnauthorizedError(Exception):
    pass


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cfg = self.cfg = Config(root / "config.json")
        cfg.set("Telegram", "group_id", "-1")
        cfg.set("Telegram", "owner_id", "1")
        cfg.set("Telegram", "token", "123:" + "A" * 36)
        cfg.set("FunPay", "golden_key", "B" * 32)
        cfg.set("FunPay", "user_agent", "test")
        self.state = State(root / "data/state.json")
        self.state.d["identity"] = {"bot_id": 8, "account_id": 22}
        self.bot = AsyncMock()
        self.tg = Obj(bot=self.bot, call=AsyncMock())
        self.fp = FunPayClient(cfg)
        self.app = App(cfg, self.state, self.tg, self.fp)
        self.app.topic = AsyncMock()
        self.app.say = AsyncMock()
        self.recovery = AuthRecovery(self.app, "testbot")

    @staticmethod
    def msg(text, uid=1, group=False):
        chat = {"type": "supergroup", "id": -1} if group else {"type": "private", "id": uid}
        return {"message": {"chat": chat, "from": {"id": uid}, "message_id": 56, "text": text}}

    async def test_only_owner_and_private_input(self):
        self.fp.check_proxy = AsyncMock()
        await self.recovery.handle(self.msg("/golden_key", uid=2))
        await self.recovery.handle(self.msg("C"*32))
        await self.recovery.handle(self.msg("/golden_key"))
        await self.recovery.handle(self.msg("C"*32, group=True))
        await self.recovery.handle(self.msg("C"*32, uid=2))
        self.fp.check_proxy.assert_not_called()
        self.assertTrue(await self.recovery.handle(self.msg("C"*32)))
        self.bot.delete_message.assert_awaited_once_with(1, 56)
        self.fp.check_proxy.assert_awaited_once_with("", key="C"*32, expected=22)
        self.assertEqual(Config(self.cfg.path).get("FunPay", "golden_key"), "C"*32)
        self.assertNotIn("C"*32, str(self.bot.send_message.await_args_list))

    async def test_wrong_account_and_expired_input(self):
        account = Mock(id=33)
        fake = Obj(Account=Mock(return_value=account))
        with patch.dict(sys.modules, {"FunPayAPI": fake, "requests.adapters": Mock()}):
            await self.recovery.handle(self.msg("/golden_key"))
            self.assertFalse(await self.recovery.handle(self.msg("C"*32)))
            account.session.close.assert_called_once()
            self.recovery.expires = -1
            self.assertFalse(await self.recovery.handle(self.msg("D"*32)))
            fake.Account.assert_called_once()
        self.assertEqual(Config(self.cfg.path).get("FunPay", "golden_key"), "B"*32)

    async def test_alert_once_even_after_new_session(self):
        await self.recovery.alert()
        await AuthRecovery(self.app, "testbot").alert()
        self.app.say.assert_awaited_once()
        self.assertIn("golden_key", self.app.say.await_args.args[1])
        self.assertTrue(await self.recovery.handle(self.msg("/retry", group=True)))

    async def test_runtime_auth_stops_followup_calls(self):
        def read_events():
            raise UnauthorizedError()
        self.fp.read_events = read_events
        with self.assertRaises(UnauthorizedError):
            await self.fp.poll()
        self.assertTrue(self.fp.auth_failed)
        send = Mock()
        with self.assertRaises(RuntimeError):
            await self.fp.invoke(send)
        send.assert_not_called()

    async def test_startup_403_then_resume_without_closing_telegram(self):
        bot = self.bot
        bot.get_chat.return_value = Obj(is_forum=True)
        bot.get_me.return_value = Obj(id=8, username="testbot")
        bot.get_chat_member.return_value = Obj(status="administrator", can_manage_topics=True)
        retry = Obj(update_id=11, model_dump=lambda **kw: self.msg("/retry"))
        finish = Obj(update_id=12)
        bot.get_updates.side_effect = [[retry], [finish]]
        sessions = []

        async def start(fp):
            sessions.append(fp)
            fp.account = Obj(id=22, session=Mock())
            if len(sessions) == 1:
                fp.mark_auth_failure(UnauthorizedError())
                raise UnauthorizedError()
            bot.session.close.assert_not_called()

        async def stop(app, update):
            self.assertIs(update, finish)
            app.restart_requested = True

        self.enterContext(patch.object(bootstrap, "Telegram", return_value=self.tg))
        self.enterContext(patch("funpay_bot.telegram_profile.reset_profile", new=AsyncMock()))
        self.enterContext(patch.object(FunPayClient, "start", start))
        self.enterContext(patch.object(App, "ingest_update", stop))
        for name in ("check_presence", "boot", "topic", "say"):
            self.enterContext(patch.object(App, name, new=AsyncMock()))
        self.assertTrue(await asyncio.wait_for(bootstrap.live(self.cfg, self.state), 3))
        self.assertEqual(len(sessions), 2)
        self.assertEqual(self.state.d["tg_offset"], 13)
        self.assertNotIn("auth_alert_sent", self.state.d)
        self.assertEqual(App.say.await_count, 2)
        self.assertIn("восстановлено", App.say.await_args.args[1])
        bot.session.close.assert_awaited_once()

    def test_missing_key_still_required_for_installation(self):
        self.cfg.set("FunPay", "golden_key", "")
        self.cfg.validate(telegram=True, allow_missing_key=True)
        with self.assertRaises(ValueError):
            self.cfg.validate(telegram=True)

    async def test_session_pauses_when_poll_loses_authorization(self):
        lost = asyncio.Event()

        async def login():
            self.fp.account = Obj(id=22)

        async def poll():
            self.fp.mark_auth_failure(UnauthorizedError())
            lost.set()
            raise UnauthorizedError()

        async def receive(**kwargs):
            await lost.wait()
            return []

        self.fp.start = login
        self.fp.poll = poll
        self.bot.get_updates.side_effect = receive
        self.app.boot = AsyncMock()
        self.app.check_presence = AsyncMock()
        self.app.tick = AsyncMock()
        self.cfg.set("SellerStatus", "online", "true")
        self.enterContext(patch("funpay_bot.updates.check_once", new=AsyncMock()))
        self.enterContext(patch("funpay_bot.updates.check_api_once", new=AsyncMock()))
        with self.assertRaisesRegex(RuntimeError, "авторизация"):
            await asyncio.wait_for(
                bootstrap.run_session(self.app, Obj(id=8), self.recovery), 2
            )
        self.assertTrue(self.fp.auth_failed)
        self.bot.session.close.assert_not_called()
        self.app.tick.assert_not_awaited()
