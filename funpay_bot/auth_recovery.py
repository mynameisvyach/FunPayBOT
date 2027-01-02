"""Group-only Telegram recovery while the FunPay session is unavailable."""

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
        self.username = username
        self.expires = 0
        self.requester = None

    async def notice(self, text):
        await self.app.topic("main", "⚙️ Главное")
        await self.app.say("main", text)

    async def alert(self):
        state = self.app.state
        if state.d.get("auth_alert_sent") == "group":
            return
        await self.notice(
            "⚠️ FunPay отклонил авторизацию. Проверьте golden_key и доступ к сайту.\n"
            "Telegram работает. Заказы, сообщения и автоматизация FunPay на паузе.\n"
            "Для замены ключа отправьте /golden_key в теме «Главное».\n"
            "Для повторной проверки используйте /retry."
        )
        state.d["auth_alert_sent"] = "group"
        state.save()

    async def handle(self, update):
        app = self.app
        call = update.get("callback_query")
        msg = (call or update).get("message") or {}
        sender = (call or msg).get("from", {})
        uid = sender.get("id")
        if not app.allowed(msg, uid, callback=bool(call)):
            return False
        if call:
            await self.bot.answer_callback_query(call["id"], text="FunPay на паузе. Используйте /golden_key.")
            return False
        anonymous = bool(msg.get("sender_chat"))
        if sender.get("is_bot") and not anonymous:
            return False
        requester = app.group if anonymous else uid
        text = msg.get("text", "").strip()
        command, _, target = text.partition("@") if text.startswith("/") else ("", "", "")
        if target and target.casefold() != self.username.casefold():
            return False
        if command == "/retry":
            self.expires = 0
            await app.say("main", "Повторяю подключение к FunPay…")
            return True
        if command == "/cancel":
            self.expires = 0
            await app.say("main", "Ввод отменён.")
        elif command == "/golden_key":
            await app.say("main", "🔑 В течение 5 минут отправьте значение golden_key отдельным сообщением "
                          "в этой теме. Бот удалит его перед проверкой. До удаления ключ могут увидеть "
                          "участники группы. Если в группе есть другие люди, замените ключ локально "
                          "в config.json и отправьте /retry. Отмена — /cancel.")
            self.expires = time.monotonic() + 300
            self.requester = requester
        elif (self.expires and text and not command and self.requester == requester
              and app.route(msg) == "main"):
            try:
                await self.bot.delete_message(app.group, msg["message_id"])
            except Exception:
                await app.say("main", "Не удалось удалить сообщение. Удалите его вручную. Ключ не сохранён.")
                return False
            if time.monotonic() >= self.expires:
                await app.say("main", "Время истекло. Повторите /golden_key.")
            elif not valid_key(text):
                await app.say("main", "Неверный формат golden_key. Пришлите только значение cookie.")
            else:
                expected = app.state.d.get("identity", {}).get("account_id")
                try:
                    await app.fp.check_proxy(app.cfg.get("FunPay", "proxy"), key=text, expected=expected)
                    app.cfg.set("FunPay", "golden_key", text)
                except Exception as error:
                    LOG.warning("Не удалось заменить ключ FunPay (%s)", type(error).__name__)
                    await app.say("main", "Ключ не сохранён. Проверьте ключ, аккаунт и доступность FunPay.")
                    return False
                self.expires = 0
                try:
                    await app.say("main", "Ключ проверен и сохранён. Подключаюсь к FunPay…")
                except Exception:
                    LOG.warning("Не удалось подтвердить замену ключа в Telegram")
                return True
        elif text:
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
                        payload = self.app.group_update(update)
                        retry = await self.handle(payload) if payload else False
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
