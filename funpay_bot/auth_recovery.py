"""Owner-only Telegram recovery while the FunPay session is unavailable."""

import asyncio
import re
import time

from .config import DEFAULTS, is_placeholder, load_parser
from .metadata import LOG


def valid_key(value):
    return not is_placeholder(value) and bool(re.fullmatch(r"[A-Za-z0-9]{16,256}", value))


class AuthRecovery:
    def __init__(self, app, username):
        self.app = app
        self.bot = app.tg.bot
        self.owner = app.cfg.owner_id
        self.username = username
        self.expires = 0

    async def notice(self, text):
        try:
            await self.app.topic("main", "⚙️ Главное")
            await self.app.say("main", text)
        except Exception:
            # The saved topic may have been deleted, or the group may be unavailable.
            await self.bot.send_message(self.owner, text)

    async def alert(self):
        state = self.app.state
        if state.d.get("auth_alert_sent"):
            return
        await self.notice(
            "⚠️ FunPay отклонил авторизацию. Проверьте golden_key и доступ к сайту.\n"
            "Telegram работает. Заказы, сообщения и автоматизация FunPay на паузе.\n"
            f"Для замены ключа откройте личный чат @{self.username} и отправьте /golden_key. "
            "Не публикуйте ключ в группе.\nДля повторной проверки используйте /retry."
        )
        state.d["auth_alert_sent"] = True
        state.save()

    async def handle(self, update):
        app = self.app
        call = update.get("callback_query")
        if call:
            if call["from"]["id"] == self.owner:
                await self.bot.answer_callback_query(call["id"], text="FunPay на паузе. Используйте /golden_key.")
            return False
        msg = update.get("message", {})
        sender = msg.get("from", {})
        if sender.get("id") != self.owner or sender.get("is_bot") or msg.get("sender_chat"):
            return False
        chat = msg["chat"]
        private = chat["type"] == "private" and chat["id"] == self.owner
        if not private and not app.allowed(msg, self.owner):
            return False
        text = msg.get("text", "").strip()
        command = text.split("@", 1)[0] if text.startswith("/") else ""
        if command == "/retry":
            self.expires = 0
            await self.bot.send_message(chat["id"], "Повторяю подключение к FunPay…")
            return True
        if command == "/cancel":
            self.expires = 0
            await self.bot.send_message(chat["id"], "Ввод отменён.")
        elif command in ("/golden_key", "/start", "/menu"):
            if not private:
                await app.say("main", f"🔑 В личном чате @{self.username} отправьте /golden_key. "
                              "Не отправляйте ключ в группу. Повторить подключение — /retry.")
            else:
                await self.bot.send_message(self.owner, "🔑 Отправьте только значение golden_key. "
                                            "Сообщение будет удалено. На ввод есть 5 минут. Отмена — /cancel.")
                self.expires = time.monotonic() + 300
        elif private and self.expires and text and not command:
            try:
                await self.bot.delete_message(self.owner, msg["message_id"])
            except Exception:
                await self.bot.send_message(self.owner, "Не удалось удалить сообщение. Удалите его вручную. Ключ не сохранён.")
                return False
            if time.monotonic() >= self.expires:
                await self.bot.send_message(self.owner, "Время истекло. Повторите /golden_key.")
            elif not valid_key(text):
                await self.bot.send_message(self.owner, "Неверный формат golden_key. Пришлите только значение cookie.")
            else:
                expected = app.state.d.get("identity", {}).get("account_id")
                try:
                    await app.fp.check_proxy(app.cfg.get("FunPay", "proxy"), key=text, expected=expected)
                    app.cfg.set("FunPay", "golden_key", text)
                except Exception as error:
                    LOG.warning("Не удалось заменить ключ FunPay (%s)", type(error).__name__)
                    await self.bot.send_message(self.owner, "Ключ не сохранён. Проверьте ключ, аккаунт и доступность FunPay.")
                    return False
                self.expires = 0
                try:
                    await self.bot.send_message(self.owner, "Ключ проверен и сохранён. Подключаюсь к FunPay…")
                except Exception:
                    LOG.warning("Не удалось подтвердить замену ключа в Telegram")
                return True
        elif not private and text:
            await app.say("main", "Сообщение не отправлено. FunPay на паузе. /golden_key или /retry.")
        return False

    async def wait(self):
        state = self.app.state
        deadline = time.monotonic() + 300
        while True:
            try:
                await self.app.sync_commands(recovery=True)
            except Exception as error:
                LOG.warning("Меню восстановления недоступно (%s)", type(error).__name__)
            try:
                await self.alert()
            except Exception as error:
                LOG.warning("Не удалось предупредить об авторизации (%s)", type(error).__name__)
            try:
                updates = await self.bot.get_updates(
                    offset=state.d["tg_offset"], timeout=15, allowed_updates=["message", "callback_query"]
                )
                for update in updates:
                    try:
                        retry = await self.handle(update.model_dump(exclude_none=True, by_alias=True))
                    except Exception as error:
                        LOG.warning("Ошибка команды восстановления (%s)", type(error).__name__)
                        retry = False
                    state.d["tg_offset"] = update.update_id + 1
                    state.save()
                    if retry:
                        return
            except Exception as error:
                LOG.warning("Ошибка Telegram при восстановлении (%s)", type(error).__name__)
                await asyncio.sleep(5)
            if time.monotonic() >= max(deadline, self.expires):
                return

    def refresh_config(self):
        # Also pick up a key replaced locally while the service was waiting.
        cfg = self.app.cfg
        if not cfg.path.is_file():
            return
        parser = load_parser(cfg.path, DEFAULTS, strict=True)
        for option in ("golden_key", "user_agent", "proxy"):
            cfg.c["FunPay"][option] = parser["FunPay"][option]
