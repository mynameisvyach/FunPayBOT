"""Догрузка переписки без запуска команд, отзывов и выдачи товара."""

import asyncio
import html
import time

from ..metadata import LOG
from ..message_time import message_time


class HistoryMixin:
    async def reserve_history(self, chat):
        # Edit this message in place so replies never move above the archive.
        data = self.state.d
        thread = data["topics"]["chat:" + chat]
        meta = data["chat_meta"][chat]
        if meta.get("history_slot", {}).get("thread") == thread:
            return
        result = await self.telegram_call(
            "send_message", chat_id=self.group, message_thread_id=thread,
            text="📜 Загружаю предыдущую переписку…", disable_notification=True,
        )
        meta["history_slot"] = {"thread": data["topics"]["chat:" + chat],
                                "id": result["message_id"]}
        meta["history_from"] = 0
        self.state.save()

    def queue_chat_history(self, chat, *, latest=None, full=False):
        data = self.state.d
        thread = data["topics"].get("chat:" + chat)
        if not thread or not chat.isdigit():
            return
        meta = data.setdefault("chat_meta", {}).setdefault(chat, {})
        receipts = data.get("message_receipts", {}).get(chat, [])
        floor = max(meta.get("history_through", 0), receipts[-1][1] if receipts else 0)
        if full:
            floor = 0
        if "history_from" in meta:
            floor = min(floor, meta["history_from"])
        elif latest and latest <= floor:
            return
        meta["history_from"] = floor
        self.history_queue[chat] = (thread, latest, 0)
        self.history_ready.set()

    async def restore_chat(self, chat, thread, latest):
        data = self.state.d
        meta = data["chat_meta"][chat]
        floor = meta["history_from"]
        cursor = None
        lines = {}
        while True:
            if data["topics"].get("chat:" + chat) != thread:
                return
            if not self.cfg.flag("SellerStatus", "online"):
                raise RuntimeError("Опрос FunPay приостановлен")
            page = await self.fp.invoke(
                self.fp.account.get_chat_history, int(chat),
                last_message_id=cursor, interlocutor_username=meta.get("username"),
            )
            if not page:
                if cursor is None and latest:
                    raise ValueError("FunPay не вернул историю чата")
                break
            oldest = min(m.id for m in page)
            if cursor is not None and oldest >= cursor:
                if len(page) == 1 and oldest == cursor:
                    break
                raise ValueError("FunPay повторил страницу истории")
            for m in page:
                if str(m.chat_id) != chat:
                    raise ValueError("FunPay вернул другой чат")
                if m.id <= floor or (latest and m.id > latest):
                    continue
                author = m.author or ("FunPay" if not m.author_id else str(m.author_id))
                body = " ".join(filter(None, (m.text, m.image_link)))
                lines[m.id] = f"[{message_time(m, self.cfg)}] {author}: {body or '[вложение]'}"
            if oldest <= max(1, floor):
                break
            cursor = oldest
            # Release the API lock between pages for live polling and replies.
            await asyncio.sleep(0.35)

        if data["topics"].get("chat:" + chat) != thread:
            return
        if latest and latest > floor and latest not in lines:
            raise ValueError("Последнее сообщение ещё недоступно в истории")

        def unseen(mid):
            key = f"m:{chat}:{mid}"
            return (key not in data["inbox"] and not self.state.event_seen({"id": key})
                    and not data.get("outgoing_messages", {}).get(key, {}).get("mirrored"))

        missing = [mid for mid in sorted(lines) if unseen(mid)]
        slot = meta.get("history_slot", {})
        anchor = slot.get("id") if slot.get("thread") == thread else None
        if missing:
            body = "\n".join(lines[mid] for mid in missing)
            title = f"📜 История переписки · {len(missing)}"
            args = dict(chat_id=self.group, message_thread_id=thread, disable_notification=True)
            if anchor:
                args = dict(chat_id=self.group, message_id=anchor)
            if len(body.encode("utf-16-le")) <= 7000:
                await self.tg.call(
                    "edit_message_text" if anchor else "send_message", **args, parse_mode="HTML",
                    text=f"{title}\n<blockquote expandable>{html.escape(body)}</blockquote>",
                    link_preview_options={"is_disabled": True},
                )
            else:
                await self.tg.call(
                    "edit_message_media" if anchor else "send_document", **args,
                    document=(f"chat-{chat}.txt", body.encode("utf-8")),
                    caption=f"{title}\n…{body[-450:]}",
                )
        elif anchor:
            await self.tg.call("delete_message", chat_id=self.group, message_id=anchor)
        meta.pop("history_slot", None)
        meta["history_through"] = max(meta.get("history_through", 0), max(lines, default=floor))
        meta.pop("history_from", None)
        self.state.save()

    async def history_worker(self):
        while not self.restart_requested:
            await self.history_ready.wait()
            now = time.monotonic()
            chat = next((c for c, (_, _, due) in self.history_queue.items() if due <= now), None)
            if not chat or not self.cfg.flag("SellerStatus", "online"):
                await asyncio.sleep(1)
                continue
            thread, latest, _ = self.history_queue.pop(chat)
            self.restoring_chat = chat
            try:
                await self.restore_chat(chat, thread, latest)
            except Exception:
                LOG.exception("Не удалось восстановить историю чата %s", chat)
                self.history_queue.setdefault(chat, (thread, latest, time.monotonic() + 60))
            finally:
                self.restoring_chat = None
            if not self.history_queue:
                self.history_ready.clear()
            await asyncio.sleep(0.35)
