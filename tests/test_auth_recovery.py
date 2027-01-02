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
        self.state.d["topics"]["main"] = 42
        self.bot = AsyncMock()
        self.tg = Obj(bot=self.bot, call=AsyncMock())
        self.fp = FunPayClient(cfg)
        self.app = App(cfg, self.state, self.tg, self.fp)
        self.app.topic = AsyncMock()
        self.app.say = AsyncMock()
        self.recovery = AuthRecovery(self.app, "testbot")

    @staticmethod
    def msg(text, uid=1, group=True):
        chat = {"type": "supergroup", "id": -1} if group else {"type": "private", "id": uid}
        return {"message": {"chat": chat, "from": {"id": uid}, "message_id": 56, "message_thread_id": 42, "text": text}}

    async def test_recovery_only_in_main_topic(self):
        self.fp.check_proxy = AsyncMock()
        await self.recovery.handle(self.msg("/golden_key", uid=2))
        await self.recovery.handle(self.msg("/golden_key@anotherbot"))
        self.app.say.assert_not_awaited()
        await self.recovery.handle(self.msg("/golden_key@testbot"))
        wrong_topic = self.msg("C"*32)
        wrong_topic["message"]["message_thread_id"] = 99
        await self.recovery.handle(wrong_topic)
        await self.recovery.handle(self.msg("C"*32, group=False))
        await self.recovery.handle(self.msg("C"*32, uid=2))
        self.fp.check_proxy.assert_not_called()
        self.assertTrue(await self.recovery.handle(self.msg("C"*32)))
        self.bot.delete_message.assert_awaited_once_with(-1, 56)
        self.fp.check_proxy.assert_awaited_once_with("", key="C"*32, expected=22)
        self.assertEqual(Config(self.cfg.path).get("FunPay", "golden_key"), "C"*32)
        self.assertNotIn("C"*32, str(self.app.say.await_args_list))
        self.bot.send_message.assert_not_called()

    async def test_anonymous_group_recovery(self):
        self.fp.check_proxy = AsyncMock()
        for text in ("/golden_key@testbot", "D"*32):
            msg = self.msg(text)
            msg["message"]["from"] = {"id": 99, "is_bot": True}
            msg["message"]["sender_chat"] = msg["message"]["chat"]
            retry = await self.recovery.handle(msg)
        self.assertTrue(retry)
        self.fp.check_proxy.assert_awaited_once()
        self.bot.delete_message.assert_awaited_once_with(-1, 56)

    async def test_private_chat_is_silent_in_both_modes(self):
        for uid in (1, 2):
            for text in ("/start", "/menu", "/golden_key", "/retry", "/cancel", "C"*32):
                msg = self.msg(text, uid=uid, group=False)
                await self.app.update(msg)
                self.assertFalse(await self.recovery.handle(msg))
            callback = {"callback_query": {"message": msg["message"], "id": "test",
                                            "from": {"id": uid}, "data": "menu:main"}}
            await self.app.update(callback)
            self.assertFalse(await self.recovery.handle(callback))
        self.assertEqual(self.recovery.expires, 0)
        self.app.say.assert_not_awaited()
        self.tg.call.assert_not_called()
        self.assertFalse(self.bot.mock_calls)

    async def test_skip_private_payload_before_dispatch(self):
        msg = Obj(chat=Obj(type="private", id=1))
        for callback in (None, Obj(message=msg)):
            update = Obj(message=msg, callback_query=callback, model_dump=Mock())
            await self.app.ingest_update(update)
            update.model_dump.assert_not_called()

    async def test_failed_group_notice_never_goes_to_private_chat(self):
        self.state.d["auth_alert_sent"] = True
        self.app.say.side_effect = RuntimeError()
        with self.assertRaises(RuntimeError):
            await self.recovery.alert()
        self.bot.send_message.assert_not_called()
        self.app.say.side_effect = None
        await self.recovery.alert()
        self.assertEqual(self.state.d["auth_alert_sent"], "group")
        self.assertNotIn("личн", self.app.say.await_args.args[1])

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
        retry = Obj(update_id=11, callback_query=None, message=Obj(chat=Obj(id=-1, type="supergroup")),
                    model_dump=lambda **kw: self.msg("/retry"))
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
        for name in ("check_presence", "boot", "topic", "say", "sync_commands"):
            self.enterContext(patch.object(App, name, new=AsyncMock()))
        self.assertTrue(await asyncio.wait_for(bootstrap.live(self.cfg, self.state), 3))
        App.sync_commands.assert_awaited_once_with(recovery=True)
        self.assertEqual(len(sessions), 2)
        self.assertEqual(self.state.d["tg_offset"], 13)
        self.assertNotIn("auth_alert_sent", self.state.d)
        self.assertEqual(App.say.await_count, 3)
        self.assertTrue(all(c.args[0] == "main" for c in App.say.await_args_list))
        bot.send_message.assert_not_called()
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

    async def test_stale_retry_never_reaches_buyer(self):
        self.state.d["topics"]["chat:4"] = 43
        self.app.telegram_to_funpay = AsyncMock()
        update = self.msg("/retry@my_bot", group=True)
        update["message"]["message_thread_id"] = 43
        await self.app.update(update)
        self.app.telegram_to_funpay.assert_not_awaited()

    async def test_group_only_commands_and_cleanup(self):
        try:
            import aiogram
        except ImportError:
            self.skipTest("Установите aiogram для проверки областей команд")
        from funpay_bot.telegram_profile import reset_profile

        bot = self.bot
        changes = []

        async def profile_call(method, **kw):
            if method == bot.get_my_commands:
                return ["fpc"]
            if method == bot.delete_my_commands:
                changes.append((kw["scope"].type, kw["language_code"]))
            return Obj(name="", description="", short_description="")

        for name in ("get_my_commands", "delete_my_commands", "get_my_name", "set_my_name",
                     "get_my_description", "set_my_description", "get_my_short_description",
                     "set_my_short_description"):
            getattr(bot, name).__name__ = name

        self.app.plugins = {"useful": Obj(TITLE="Пример"), "retry": Obj(TITLE="Конфликт")}
        await self.app.sync_commands()
        bot.reset_mock()
        with patch("funpay_bot.telegram_profile.profile_call", profile_call):
            await reset_profile(bot, self.cfg, self.state, -1)
        self.assertEqual(len(changes), 32)
        self.assertEqual({lang for _, lang in changes}, {"", "ru", "en", "uk"})
        self.assertIn(("chat_member", "ru"), changes)
        self.assertIn(("all_private_chats", ""), changes)
        await self.app.sync_commands()
        await self.app.sync_commands(recovery=True)
        await self.app.sync_commands(recovery=True)
        await self.app.sync_commands()
        menus = []
        for call in bot.set_my_commands.await_args_list:
            scope = call.kwargs["scope"]
            self.assertEqual((scope.type, scope.chat_id), ("chat", -1))
            menus.append([item.command for item in call.args[0]])
        expected = ["menu", "backup", "lots", "proxy", "golden_key", "restart", "useful"]
        self.assertEqual(menus, [expected, ["golden_key", "retry"], expected])
        self.assertEqual(bot.delete_my_commands.await_count, 2)
