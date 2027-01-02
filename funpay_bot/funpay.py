"""Запросы к FunPay, получение событий и операции аккаунта."""

from __future__ import annotations

import asyncio
import html
import io
import json
import logging
import re
import sys
import time
from decimal import Decimal

from .finance import money
from .message_time import TimedMessages, message_time
from .lot_files import save_lot_once
from .lot_tools import export_images, validate_images
from .metadata import ROOT, human_time
from .templates import order_template_values

LOG = logging.getLogger("FunPayBOT.funpay")


class SupportTickets:
    def __init__(self, adapter):
        self.adapter = adapter

    async def send(self, orders, message):
        def submit():
            from urllib.parse import parse_qs, urlparse

            import requests
            from bs4 import BeautifulSoup

            account = self.adapter.account
            session = requests.Session()
            if account.proxy:
                session.proxies.update(account.proxy)
            session.headers["User-Agent"] = account.user_agent or "Mozilla/5.0"
            session.cookies.set(
                "golden_key", account.golden_key, domain="funpay.com", secure=True
            )
            r = session.get(
                "https://funpay.com/support/sso?return_to=%2Ftickets%2Fnew",
                allow_redirects=False,
                timeout=20,
            )
            location = r.headers.get("Location", "")
            url = urlparse(location)
            jwt = parse_qs(url.query).get("jwt", [""])[0]
            if url.scheme != "https" or url.hostname != "support.funpay.com" or not jwt:
                raise ValueError("FunPay не подтвердил вход в поддержку")
            session.get(
                "https://support.funpay.com/access/jwt",
                params={"jwt": jwt, "return_to": "/tickets/new"},
                timeout=20,
            ).raise_for_status()
            form = session.get("https://support.funpay.com/tickets/new/1", timeout=20)
            form.raise_for_status()
            node = BeautifulSoup(form.text, "lxml").select_one(
                'input[name="ticket[_token]"]'
            )
            if not node or not node.get("value"):
                raise ValueError("Изменился формат формы поддержки; тикет не отправлен")
            payload = {
                "ticket[fields][1]": account.username,
                "ticket[fields][2]": orders[0],
                "ticket[fields][3]": "2",
                "ticket[fields][5]": "201",
                "ticket[comment][body_html]": "<p>" + html.escape(message) + "</p>",
                "ticket[comment][attachments]": "",
                "ticket[_token]": node["value"],
                "ticket[submit]": "Отправить",
            }
            result = session.post(
                "https://support.funpay.com/tickets/create/1", data=payload, timeout=25
            )
            result.raise_for_status()
            match = re.search(r"/tickets/(\d+)(?:[/?#]|$)", result.url)
            if not match:
                raise ValueError(
                    "Поддержка не подтвердила создание тикета; результат требует проверки"
                )
            return match.group(1)

        return await self.adapter.invoke(submit)


class FunPayOperations:
    async def old_paid_orders(self):
        def read():
            cursor = None
            seen = set()
            orders = []
            for _ in range(100):
                page = self.account.get_sales(start_from=cursor, state="paid")
                for o in page[1]:
                    if o.date.timestamp() <= time.time() - 86400:
                        orders.append(o.id)
                cursor = page[0]
                if cursor is None or cursor in seen or len(orders) >= 100:
                    break
                seen.add(cursor)
            return orders[:100]

        return await self.invoke(read)

    async def ticket_context(self, key):
        def read():
            order = self.account.get_order(key)
            if order.seller_id != self.account.id:
                raise ValueError("Не наша продажа")
            chat = self.resolve_chat(order.chat_id, order.buyer_username)
            # A change invalidates the operator decision. No text classification.
            page = self.account.get_chat_history(
                self.chat_id(chat), interlocutor_username=order.buyer_username
            )
            messages = sorted((m.id, m.text or "") for m in page)
            return {
                "order_id": key,
                "status": order.status.name,
                "chat": str(chat),
                "messages": messages,
            }

        return await self.invoke(read)

    async def send_ticket(self, orders, message):
        return await SupportTickets(self).send(orders, message)

    async def balance(self, cfg):
        def read():
            lot_id = int(cfg.get("Finance", "balance_lot_id", "0")) or getattr(
                self, "balance_probe", 0
            )
            if not lot_id:
                common = next(
                    (
                        v
                        for k, v in self.account.get_sorted_subcategories().items()
                        if k.name == "COMMON"
                    ),
                    {},
                )
                for category in list(common)[:12]:
                    subcategory = common[category]
                    offers = self.account.get_subcategory_public_lots(
                        subcategory.type, int(category)
                    )
                    if offers:
                        lot_id = int(
                            next(iter(offers.values())).id
                            if isinstance(offers, dict)
                            else offers[0].id
                        )
                        break
            if not lot_id:
                raise ValueError(
                    "Не удалось найти доступную публичную страницу для чтения баланса. Повторите проверку позже."
                )
            try:
                b = self.account.get_balance(lot_id)
            except Exception:
                self.balance_probe = 0
                raise
            self.balance_probe = lot_id
            return {
                "total": str(money(b.total_rub)),
                "available": str(money(b.available_rub)),
                "usd": str(money(b.total_usd)),
                "available_usd": str(money(b.available_usd)),
                "eur": str(money(b.total_eur)),
                "available_eur": str(money(b.available_eur)),
            }

        return await self.invoke(read)

    async def withdraw_data(self):
        def read():
            from bs4 import BeautifulSoup

            r = self.account.method(
                "get", "account/balance", {}, {}, raise_not_200=True
            )
            box = BeautifulSoup(r.text, "lxml").select_one("div.withdraw-box")
            if not box:
                raise ValueError("FunPay не вернул форму вывода")
            data = json.loads(box["data-data"])
            if not isinstance(data.get("currencies"), dict) or not isinstance(
                data.get("extCurrencies"), dict
            ):
                raise ValueError("Изменился формат способов вывода FunPay")
            return data

        return await self.invoke(read)

    @staticmethod
    def withdrawal_specs(data):
        result = {}
        for channel in data["currencies"].get("rub", {}).get("channels", []):
            key = channel["extCurrency"]
            ext = data["extCurrencies"].get(key, {})
            label = (
                str(key)
                + " "
                + str(channel.get("name", ""))
                + " "
                + str(ext.get("name", ""))
            ).lower()
            if "usdt" in label and "trc20" in re.sub(r"[^a-z0-9]", "", label):
                kind = "usdt_trc20"
                currency = "USDT"
            elif key == "card_rub":
                kind = "card"
                currency = "RUB"
            elif "сбп" in label or "sbp" in label:
                kind = "sbp"
                currency = "RUB"
            else:
                continue
            result[key] = {
                "kind": kind,
                "currency": currency,
                "name": channel.get("name", ext.get("name", key)),
                "wallets": ext.get("wallets", []),
            }
        return result

    async def withdraw_methods(self):
        data = await self.withdraw_data()
        self.withdrawal_options = self.withdrawal_specs(data)
        return [
            (key, spec["name"], wallet)
            for key, spec in self.withdrawal_options.items()
            for wallet in spec["wallets"]
            if isinstance(wallet, str)
        ]

    async def withdraw_request(self, cfg, payload):
        def send():
            data = {
                "csrf_token": self.account.csrf_token,
                "currency_id": "rub",
                "ext_currency_id": cfg.get("AutoWithdraw", "method"),
                "wallet": cfg.get("AutoWithdraw", "wallet"),
                **payload,
            }
            r = self.account.method(
                "post",
                "withdraw/withdraw",
                {"x-requested-with": "XMLHttpRequest"},
                data,
                raise_not_200=True,
            )
            value = r.json()
            if value.get("error") or value.get("errors"):
                raise ValueError("FunPay отклонил операцию вывода")
            return value

        return await self.invoke(send)

    async def withdraw_quote(self, cfg, debit):
        specs = self.withdrawal_specs(await self.withdraw_data())
        spec = specs.get(cfg.get("AutoWithdraw", "method"))
        if not spec or cfg.get("AutoWithdraw", "wallet") not in spec["wallets"]:
            raise ValueError("Выберите доступный способ и сохранённые реквизиты FunPay")
        response = await self.withdraw_request(
            cfg, {"preview": "1", "amount_int": str(debit)}
        )
        return {**response, "_spec": spec}

    async def withdraw_submit(self, cfg, receive):
        return await self.withdraw_request(
            cfg, {"preview": "", "amount_ext": str(receive)}
        )

    async def sales_periods(self, more=False, refresh=False):
        cached = getattr(self, "sales_period_cache", None)
        if refresh or not cached or time.time() - cached["at"] >= 600:
            cached = {"at": time.time(), "cursor": None, "rows": {}, "complete": False}
        elif not more or cached["complete"]:
            return cached
        # Release the API lock between pages so chat polling can proceed.
        for _ in range(5):
            cursor = cached["cursor"]
            page = await self.invoke(self.account.get_sales, start_from=cursor)
            for order in page[1]:
                cached["rows"][order.id] = {
                    "at": order.date.timestamp(),
                    "status": order.status.name,
                    "currency": order.currency.name,
                    "price": str(order.price),
                }
            cached["cursor"] = page[0]
            self.sales_period_cache = cached
            if not page[0]:
                cached["complete"] = True
                break
            if not page[1] or cursor == page[0]:
                break
            if not more and page[1][-1].date.timestamp() < cached["at"] - 30 * 86400:
                break
        return cached

    async def profile(self, more=False, refresh=False):
        p = await self.invoke(self.account.get_user, self.account.id)
        text = f"👤 {p.username}\nID: {p.id}\nЛоты: {len(p.get_lots())}\nБлокировка: {'да' if p.banned else 'нет'}\nhttps://funpay.com/users/{p.id}/"
        try:
            balance = await self.balance(self.cfg)
            text += f"\n\nБаланс / доступно: RUB {balance['total']} / {balance['available']}; USD {balance.get('usd', '—')} / {balance.get('available_usd', '—')}; EUR {balance.get('eur', '—')} / {balance.get('available_eur', '—')}"
        except Exception:
            LOG.exception("Баланс расширенного профиля не обновлён")
            text += "\nБаланс временно не обновлён."
        try:
            sales = await self.sales_periods(more, refresh)
            active = sum(row["status"] == "PAID" for row in sales["rows"].values())
            scope = "" if sales["complete"] else " (по загруженной истории)"
            text += f"\nАктивные продажи{scope}: {active}"
            text += "\n\nПродажи по дате заказа · " + human_time(self.cfg, sales["at"])
            labels = {"CLOSED": "Подтверждено", "PAID": "В работе",
                      "REFUNDED": "Возвраты", "PARTIALLY_REFUNDED": "Частичные возвраты"}
            for days in (1, 7, 30, None):
                groups = {}
                for row in sales["rows"].values():
                    if days and sales["at"] - row["at"] > days * 86400:
                        continue
                    group = groups.setdefault((row["status"], row["currency"]), [0, Decimal("0")])
                    group[0] += 1
                    group[1] += money(row["price"])
                period = f"{days} дн." if days else (
                    "За всё время" if sales["complete"] else "По загруженной истории"
                )
                text += f"\n\n{period}\n" + ("\n".join(
                    f"{labels.get(status, status)} · {count} на {amount:.2f} {currency}"
                    for (status, currency), (count, amount) in sorted(groups.items())
                ) or "Нет заказов")
            if not sales["complete"]:
                text += "\n⚠ История загружена частично. Можно загрузить ещё 5 страниц."
        except Exception:
            LOG.exception("Продажи расширенного профиля не обновлены")
            text += "\nСтатистика продаж временно недоступна."
        return text

    async def rating(self):
        def read():
            from bs4 import BeautifulSoup

            r = self.account.method("get", "sras/info", {}, {}, raise_not_200=True)
            soup = BeautifulSoup(r.text, "lxml")
            body = soup.find("tbody")
            if not body:
                note = soup.find("p", class_="text-bold")
                if note:
                    return "⚖ Ограничения рейтинга\n" + note.get_text(" ", strip=True)
                raise ValueError("Не удалось распознать ограничения FunPay")
            return "⚖ Ограничения рейтинга\n" + "\n".join(
                tr.get_text(" ", strip=True) for tr in body.find_all("tr")
            )

        return await self.invoke(read)

    async def verify_order(self, order):
        o = await self.invoke(self.account.get_order, order)
        if o.seller_id != self.account.id:
            raise ValueError("Заказ принадлежит другому продавцу")
        # Use order shortcut for seller credit rather than buyer gross price.
        return {
            **order_template_values(o),
            "status": o.status.name,
            "currency": o.currency.name,
            "chat": self.resolve_chat(o.chat_id, o.buyer_username),
        }

    async def recover_order_card(self, order_id, chat, buyer_id):
        """Читает подтверждённую площадкой продажу для карточки без запуска выдачи."""
        order = await self.invoke(self.account.get_order, order_id)
        order_chat = str(getattr(order, "chat_id", ""))
        if (
            str(order.id) != order_id
            or order.seller_id != self.account.id
            or order.buyer_id == self.account.id
            or (buyer_id and str(order.buyer_id) != str(buyer_id))
            or (order_chat.isdigit() and order_chat != str(chat))
            or order.status.name
            not in {"PAID", "CLOSED", "REFUNDED", "PARTIALLY_REFUNDED"}
        ):
            return None
        values = order_template_values(order)
        return {
            **values,
            "kind": "order",
            "chat": str(chat),
            "username": order.buyer_username or "Покупатель",
            "order_id": order_id,
            "status": order.status.name,
            "description": values["order_desc"],
            "category": str(order.subcategory.id) if order.subcategory else "",
            "amount": order.amount,
            "currency": order.currency.name,
        }

    async def refund_order(self, order):
        await self.invoke(self.account.refund, order)

    async def lot_export(self, include_secrets=False, category=None):
        """Выгружает свои редактируемые лоты, включая выключенные в выбранных категориях."""

        def categories():
            """Выбирает категории аккаунта или заданную владельцем категорию."""
            if category is not None:
                return [int(category)]
            return sorted(
                {
                    lot.subcategory.id
                    for lot in self.account.get_user(self.account.id).get_lots()
                    if lot.subcategory.type.name == "COMMON"
                }
            )

        result = []
        self.lot_export_errors = []
        for category_id in await self.invoke(categories):
            lots = await self.invoke(
                self.account.get_my_subcategory_lots, category_id, _lot_request=True
            )
            for lot in lots:

                def read(lot=lot):
                    """Читает переносимые поля и изображения одного собственного лота."""
                    fields = self.account.get_lot_fields(int(lot.id))
                    clean = {
                        key: value
                        for key, value in fields.renew_fields().fields.items()
                        if key.startswith("fields[")
                        or key in ("price", "amount", "deactivate_after_sale")
                    }
                    clean["fields[images]"] = ""
                    row = {
                        "id": lot.id,
                        "category": category_id,
                        "fields": clean,
                        "was_active": bool(fields.active),
                        "images": export_images(self.account, lot.id),
                    }
                    if include_secrets:
                        row["warehouse_secrets"] = list(fields.secrets)
                    return row

                try:
                    result.append(await self.invoke(read, _lot_request=True))
                except Exception:
                    self.lot_export_errors.append(str(lot.id))
                    LOG.exception("Экспорт лота %s не завершён", lot.id)
        return result

    async def lot_import_one(self, row):
        def create():
            from FunPayAPI.types import LotFields

            category = int(row["category"])
            images = validate_images(row.get("images", []))
            secrets_ = row.get("warehouse_secrets", [])
            if not isinstance(secrets_, list) or any(
                not isinstance(v, str) for v in secrets_
            ):
                raise ValueError("Некорректный склад")
            template = self.account.get_lot_fields(0, category)
            clean = {
                k: v
                for k, v in row["fields"].items()
                if (k.startswith("fields[") and k != "fields[images]")
                or k in ("price", "amount", "deactivate_after_sale")
            }
            clean.update(
                offer="0",
                node=str(category),
                active="",
                auto_delivery="",
                secrets="",
                **{"fields[images]": ""},
            )
            for k, v in clean.items():
                template.fields[k] = v
            new = LotFields(
                0,
                dict(template.fields),
                template.subcategory,
                template.currency,
                template.calc_result,
            )
            new.active = bool(row.get("create_active", False))
            new.auto_delivery = False
            new.secrets = secrets_
            new.images = [
                self.account.upload_image(io.BytesIO(body), type_="offer")
                for body in images
            ]
            save_lot_once(self.account, new)

        await self.invoke(create, _lot_request=True)

    async def lot_form_rules(self, category):
        """Получает min/max/step и варианты значений непосредственно из формы категории."""

        def read():
            """Разбирает ограничения элементов формы без отправки сохранения."""
            from bs4 import BeautifulSoup

            response = self.account.method(
                "get",
                "lots/offerEdit?node=" + str(int(category)),
                {},
                {},
                raise_not_200=True,
            )
            soup = BeautifulSoup(response.text, "lxml")
            form = soup.select_one("form.form-offer-editor")
            if form is None:
                raise ValueError(
                    "FunPay не разрешил открытие формы создания в этой категории"
                )
            result = {}
            for node in form.select("input[name],select[name],textarea[name]"):
                rule = {
                    key: str(node[key])
                    for key in ("type", "min", "max", "step", "maxlength")
                    if node.has_attr(key)
                }
                rule["required"] = node.has_attr("required")
                if node.name == "select":
                    rule["options"] = [
                        str(option.get("value", ""))
                        for option in node.select("option")
                        if not option.has_attr("disabled")
                    ]
                result[node["name"]] = rule
            return result

        return await self.invoke(read, _lot_request=True)

    async def lot_update(
        self,
        lot_id,
        *,
        price=None,
        active=None,
        amount=None,
        deactivate_after_sale=None,
    ):
        def save():
            f = self.account.get_lot_fields(lot_id)
            owned = self.account.get_my_subcategory_lots(f.subcategory.id)
            if not any(str(row.id) == str(lot_id) for row in owned):
                raise ValueError("Нет собственного лота с этим ID")
            if price is not None:
                f.price = float(money(price))
            if active is not None:
                f.active = bool(active)
            if amount is not None:
                f.amount = int(amount)
            if deactivate_after_sale is not None:
                f.deactivate_after_sale = bool(deactivate_after_sale)
            save_lot_once(self.account, f)

        await self.invoke(save, _lot_request=True)

    async def lot_floor(self, lot_id):
        def read():
            fields = self.account.get_lot_fields(lot_id)
            # seller price / buyer price. Actual unit price already belongs to the seller.
            calc = fields.calc_result or self.account.calc(
                fields.subcategory.type, fields.subcategory.id, price=1000
            )
            coefficient = Decimal(str(calc.commission_coefficient))
            if coefficient <= 0:
                raise ValueError("Неизвестна комиссия категории")
            return {
                "price": str(fields.price),
                "active": fields.active,
                "title": fields.title_ru,
                "category": fields.subcategory.id,
                "category_rate": str(Decimal("1") / coefficient),
                "currency": getattr(fields.currency, "name", str(fields.currency)),
            }

        return await self.invoke(read, _lot_request=True)


class FunPayClient(FunPayOperations):
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = asyncio.Lock()
        self.account = self.runner = None
        self.auth_failed = False
        self.pending_chats = {}
        self.pending_events = {}
        self.poll_heartbeat = 0
        self.last_poll = {}
        self.session_refreshed = time.monotonic()

    def mark_auth_failure(self, error):
        self.auth_failed = True

    async def invoke(self, func, *args, **kw):
        async with self.lock:
            if self.auth_failed:
                raise RuntimeError("FunPay ожидает восстановления авторизации")
            lot_request = kw.pop("_lot_request", False)
            if lot_request:
                await asyncio.sleep(
                    max(0, getattr(self, "lot_request_due", 0) - time.monotonic())
                )
                self.lot_request_due = time.monotonic() + 2
            start = time.monotonic()
            try:
                result = await asyncio.to_thread(func, *args, **kw)
                LOG.debug(
                    "FunPay operation=%s duration_ms=%.0f result=ok",
                    func.__name__,
                    (time.monotonic() - start) * 1000,
                )
                return result
            except Exception as e:
                if type(e).__name__ in ("UnauthorizedError", "AccountBlockedError"):
                    self.mark_auth_failure(e)
                from .logging_setup import expected_limit

                operation = func.__qualname__.split(".<locals>.")[0].rsplit(".", 1)[-1]
                labels = {
                    "categories": "получения категорий для подъёма лотов",
                    "read_events": "получения событий FunPay",
                    "raise_lots": "подъёма лотов",
                    "send_message": "отправки сообщения FunPay",
                    "send_image": "отправки изображения FunPay",
                    "get_order": "получения заказа FunPay",
                    "get_user": "получения профиля FunPay",
                    "get": "авторизации FunPay",
                    "save_lot": "сохранения лота",
                    "save_lot_once": "сохранения лота",
                    "refund": "возврата оплаты заказа",
                    "withdraw": "вывода средств",
                    "send_feedback": "отправки ответа на отзыв",
                }
                label = labels.get(operation, "запроса к FunPay")
                if not getattr(e, "_funpaybot_operation", None):
                    e._funpaybot_operation = label
                limit = expected_limit(e)
                extra = {"error_operation": label, "error_exception": e}
                if limit:
                    LOG.warning("%s", limit, extra=extra)
                else:
                    LOG.exception(
                        "Ошибка FunPay: операция=%s, время=%.0f мс",
                        operation,
                        (time.monotonic() - start) * 1000,
                        extra=extra,
                    )
                raise

    async def presence(self, online=None):
        """Apply an explicit choice, then read the account's visible profile status."""
        def read_presence():
            from lxml.html import fromstring

            if online is not None:
                response = self.account.runner_request({
                    "onlines": "enable" if online else "disable"
                }).json()
                if (not isinstance(response, dict) or response.get("error")
                        or response.get("success") is False
                        or not isinstance(response.get("objects"), list)):
                    raise ValueError("FunPay не подтвердил запрос смены активности")
                self.force_offline = not online
            profile = self.account.get_user(self.account.id, locale="ru")
            status = fromstring(profile.html).find_class("media-user-status")
            if not status or not status[0].text_content().strip():
                return None
            return profile.online

        return await self.invoke(read_presence)

    async def check_proxy(self, proxy, *, key=None, expected=None):
        """Проверяет авторизацию через отдельную сессию, не меняя рабочий клиент."""

        def read():
            from FunPayAPI import Account
            from requests.adapters import HTTPAdapter

            candidate = Account(
                key if key is not None else self.cfg.get("FunPay", "golden_key"),
                user_agent=self.cfg.get("FunPay", "user_agent") or None,
                requests_timeout=8,
                proxy={"http": proxy, "https": proxy} if proxy else None,
            )
            candidate.session.mount("https://", HTTPAdapter(max_retries=0))
            try:
                candidate.get()
                account_id = self.account.id if key is None else expected
                if not candidate.id or (account_id is not None and candidate.id != account_id):
                    raise ValueError("FunPay вернул другой аккаунт")
            finally:
                candidate.session.close()

        await asyncio.wait_for(asyncio.to_thread(read), timeout=12)

    async def start(self):
        from .auth_recovery import valid_key
        from .bootstrap import verify_api

        if str(ROOT / "vendor") not in sys.path:
            sys.path.insert(0, str(ROOT / "vendor"))
        verify_api()
        from FunPayAPI import Account
        from requests.adapters import HTTPAdapter

        proxy = self.cfg.get("FunPay", "proxy")

        if not valid_key(self.cfg.get("FunPay", "golden_key")):
            self.auth_failed = True
            raise ValueError("Не задан golden_key")

        class ChatAccount(TimedMessages, Account):
            pass

        self.account = ChatAccount(
            self.cfg.get("FunPay", "golden_key"),
            user_agent=self.cfg.get("FunPay", "user_agent") or None,
            requests_timeout=20,
            proxy={"http": proxy, "https": proxy} if proxy else None,
        )
        # This fork retries POST by default. Disable retries to avoid duplicate writes.
        self.account.session.mount("https://", HTTPAdapter(max_retries=0))
        # Runner may catch authorization errors internally.
        self.account.on_auth_error = self.mark_auth_failure
        await self.invoke(self.account.get)
        self.runner = self.make_runner()
        from .logging_setup import log_account_summary

        try:
            balance = await self.balance(self.cfg)
        except Exception:
            balance = None
            LOG.warning(
                "Не удалось получить баланс для стартового блока; запуск продолжается"
            )
        log_account_summary(self.account, balance)
        self.initial_events = await self.poll()
        LOG.info("Начальная синхронизация FunPay завершена")

    def make_runner(self):
        from FunPayAPI.updater.runner import Runner

        client = self

        class DirectRunner(Runner):
            # This fork's get_result waits on its separate, endless runner_loop.
            # Our adapter already serializes requests: send directly instead.
            def get_result(self, payload):
                if getattr(client, "force_offline", False):
                    payload["onlines"] = "disable"
                return self.account.runner_request(payload)

            def generate_new_message_events(self, chats_data, chats=None, tags=None):
                for cid in chats_data:
                    key = self.chat_key(cid)
                    if key not in self.last_messages_ids:
                        latest = self.runner_last_messages.get(key, [0])[0]
                        if latest:
                            self.last_messages_ids[key] = max(0, latest - 1)
                return super().generate_new_message_events(chats_data, chats, tags)

        runner = DirectRunner(self.account)
        data = self.cfg.path.parent / "data"
        runner.enable_events_feed(
            cursor_path=str(data / "funpay_cursors.json"),
            ledger_path=str(data / f"funpay_orders_{int(self.account.id)}.json"),
        )
        return runner

    def normalize_event(self, event):
        result = []
        name = type(event).__name__
        if name == "InitialChatEvent":
            result.append({"kind": "baseline", "chat": str(event.chat.id),
                           "latest": getattr(event.chat, "node_msg_id", None)})
        elif name == "NewMessageEvent":
            m = event.message
            result.append(
                {
                    "kind": "message",
                    "id": f"m:{m.chat_id}:{m.id}",
                    "chat": str(m.chat_id),
                    "username": m.chat_name or str(m.chat_id),
                    "chat_name": m.chat_name or str(m.chat_id),
                    "message_text": str(m),
                    "sent_time": message_time(m, self.cfg),
                    "buyer_id": m.interlocutor_id,
                    "text": m.text or "",
                    "photo": m.image_link,
                    "seller": m.author_id == self.account.id,
                    "system": m.author_id == 0
                    or m.is_employee
                    or getattr(m.type, "name", "") != "NON_SYSTEM",
                    "by_bot": bool(m.by_bot),
                    "employee": bool(m.is_employee),
                    "author": getattr(m, "author", None),
                    "support_chat": bool(
                        str(m.chat_name).casefold()
                        in ("support", "поддержка", "funpay support")
                        or m.is_employee
                        and m.interlocutor_id == m.author_id
                        and m.author_id != 0
                    ),
                }
            )
            mt = getattr(m.type, "name", "")
            if m.author_id == 0 and mt == "ORDER_PURCHASED":
                match = re.search(r"#([A-Z0-9]{8})\.", m.text or "")
                if match:
                    result[0]["paid_order_id"] = match[1]
            if m.author_id == 0 and mt in (
                "NEW_FEEDBACK",
                "FEEDBACK_CHANGED",
                "FEEDBACK_DELETED",
            ):
                match = re.search(r"#([A-Z0-9]{8})", m.text or "")
                if match:
                    order = self.account.get_order(match[1])
                    if order.seller_id == self.account.id:
                        result.append(
                            {
                                **order_template_values(order),
                                "kind": "review",
                                "id": f"r:{m.chat_id}:{m.id}",
                                "chat": str(m.chat_id),
                                "username": order.buyer_username,
                                "order_id": order.id,
                                "buyer_id": order.buyer_id,
                                "rating": order.review.stars if order.review else 6,
                                "review_text": order.review.text
                                if order.review
                                else "",
                                "changed": mt == "FEEDBACK_CHANGED",
                            }
                        )
        elif name in ("NewOrderEvent", "OrderStatusChangedEvent"):
            o = event.order
            # Runner also observes purchases. Never automate those as sales.
            if o.buyer_id == self.account.id:
                return result
            result.append(self.sale_event(o, changed=name == "OrderStatusChangedEvent"))
        return result

    def sale_event(self, o, changed=False):
        # Feed events already contain a full order. Sales reconciliation uses shortcuts.
        details = o if getattr(o, "is_event_order", False) else self.account.get_order(o.id)
        if (
            str(details.id) != str(o.id)
            or details.seller_id != self.account.id
            or details.buyer_id == self.account.id
            or str(details.buyer_id) != str(o.buyer_id)
            or details.status.name not in {"PAID", "CLOSED", "REFUNDED", "PARTIALLY_REFUNDED"}
            or (details.status.name == "PAID" and o.status.name != "PAID")
        ):
            raise ValueError("Данные продажи расходятся с карточкой FunPay")
        category = o.subcategory or details.subcategory
        event_id = f"o:{o.id}:{details.status.name}"
        if changed:
            event_id += ":" + str(time.time_ns())
        return {
            **order_template_values(details, o),
            "kind": "order",
            "id": event_id,
            "chat": self.resolve_chat(o.chat_id, o.buyer_username),
            "username": o.buyer_username,
            "buyer_id": o.buyer_id,
            "order_id": o.id,
            "status": details.status.name,
            "description": o.description,
            "category": str(category.id) if category else "",
            "price": str(o.price),
            "currency": o.currency.name,
            "amount": o.amount,
            "player": getattr(details, "player", None),
            "buyer_params": {
                key: getattr(value, "value", "")
                for key, value in getattr(details, "fields", {}).items()
                if any(
                    token in key.casefold()
                    for token in (
                        "buyer",
                        "player",
                        "recipient",
                        "username",
                        "account",
                        "uid",
                    )
                )
            },
        }

    async def lookup_sale(self, key):
        def read():
            for sale in self.account.get_sales(id=key)[1]:
                if sale.id == key:
                    return self.sale_event(sale)
            return None

        return await self.invoke(read)

    async def sales_page(self, cursor):
        def read():
            next_id, orders = self.account.get_sales(start_from=cursor)[:2]
            return next_id, [
                (o.id, o.status.name, o.date.timestamp()) for o in orders
                if o.buyer_id != self.account.id and o.status.name != "UNPAID"
            ]

        return await self.invoke(read)

    def read_events(self):
        if getattr(self, "_retry_session_at", 0) > time.monotonic():
            return []
        if time.monotonic() - self.session_refreshed >= 3600:
            LOG.info("Периодическое обновление сессии FunPay")
            self.account.get()
            if getattr(self, "_retry_session_at", 0):
                self.runner.resume()
                self._retry_session_at = 0
            self.session_refreshed = time.monotonic()
            LOG.info("Сессия FunPay обновлена")
        raw = self.runner.get_updates()
        if not isinstance(raw, dict) or not isinstance(raw.get("objects"), list):
            raise ValueError("FunPay Runner вернул ответ без списка objects")
        objects = raw["objects"]
        types = [obj.get("type", "?") for obj in objects]
        LOG.debug("Runner: получен ответ, объектов=%s, типы=%s", len(objects), types)
        result = []
        events = []
        # Preserve API batch initialization; normalize each returned event independently.
        try:
            events = self.runner.parse_updates(objects)
            if any(
                obj.get("type") in ("chat_bookmarks", "events") and obj.get("data") is False
                for obj in objects
            ):
                # Runner resets the unavailable tag. Retry outside the API lock.
                self.session_refreshed = -3600
                self._retry_session_at = time.monotonic() + 30
            else:
                # Direct polling does not enter Runner.listen(). Drain pending pages
                # even on polls with no new tag. EventsFeed enforces its own backoff.
                events.extend(self.runner.events_feed.read())
        except Exception:
            LOG.exception("Ошибка парсера Runner: типы объектов=%s", types)
            raise
        # Runner emits the feed item immediately before the derived order events.
        # Only the feed timestamp identifies when the buyer actually confirmed.
        closed = {}
        for event in events:
            name = type(event).__name__
            if name == "OrderFeedEvent":
                item = event.feed_event
                if item.type == "order.closed" and item.role == "seller" and not event.is_repeat:
                    closed[item.order_id] = item.created_at.timestamp()
            if name in ("OrderFeedEvent", "FeedSyncEvent", "InitialOrderEvent"):
                # Only NewOrderEvent / OrderStatusChangedEvent drive sale handling.
                continue
            if name == "LastChatMessageChangedEvent":
                chat = event.chat
                chat_key = chat.node_name or chat.id
                if chat.node_msg_id > self.runner.last_messages_ids.get(chat_key, 0):
                    self.pending_chats[chat_key] = (chat.name, time.monotonic() + 15)
            order = getattr(event, "order", None)
            key = (
                ("order:" + str(order.id))
                if order is not None
                else name
                + ":"
                + str(getattr(getattr(event, "message", None), "id", id(event)))
            )
            try:
                normalized = self.normalize_event(event)
                for entry in normalized:
                    if entry.get("status") == "CLOSED" and entry["order_id"] in closed:
                        entry["closed_at"] = closed[entry["order_id"]]
                result.extend(normalized)
                self.pending_events.pop(key, None)
            except Exception:
                LOG.exception(
                    "Не удалось преобразовать событие Runner: %s; запланирована повторная обработка",
                    key,
                )
                self.pending_events[key] = (event, time.monotonic() + 15)
        for key, (event, due) in list(self.pending_events.items()):
            if time.monotonic() < due:
                continue
            try:
                result.extend(self.normalize_event(event))
                del self.pending_events[key]
            except Exception:
                self.pending_events[key] = (event, time.monotonic() + 60)
                LOG.exception("Повторная обработка события Runner не удалась: %s", key)
        if self.pending_chats:
            # Runner has already advanced the bookmark, even when fetching history failed.
            # Retry just those changed chats, without replaying startup history.
            retry = {
                cid: name
                for cid, (name, due) in self.pending_chats.items()
                if time.monotonic() >= due
            }
            if retry:
                LOG.warning("Ожидается история новых сообщений: чаты=%s", list(retry))
            recovered = self.runner.generate_new_message_events(retry) if retry else {}
            for cid, new_events in recovered.items():
                for event in new_events:
                    try:
                        result.extend(self.normalize_event(event))
                    except Exception:
                        key = "NewMessageEvent:" + str(event.message.id)
                        self.pending_events[key] = (event, time.monotonic() + 15)
                        LOG.exception(
                            "Не удалось преобразовать восстановленное сообщение: %s",
                            key,
                        )
                latest = self.runner.runner_last_messages.get(cid, [0])[0]
                if self.runner.last_messages_ids.get(cid, 0) >= latest:
                    self.pending_chats.pop(cid, None)
                else:
                    self.pending_chats[cid] = (retry[cid], time.monotonic() + 15)
        self.last_poll = {
            "at": time.time(),
            "objects": len(objects),
            "raw_events": len(events),
            "events": len(result),
            "history_pending": len(self.pending_chats),
        }
        if result or time.monotonic() - self.poll_heartbeat >= 60:
            self.poll_heartbeat = time.monotonic()
            LOG.debug(
                "Опрос FunPay работает: объектов=%s, событий=%s, сообщений=%s, начальных чатов=%s, ожидают историю=%s",
                len(objects),
                len(events),
                sum(e["kind"] == "message" for e in result),
                sum(e["kind"] == "baseline" for e in result),
                len(self.pending_chats),
            )
        return result

    async def poll(self):
        try:
            return await self.invoke(self.read_events)
        except Exception as error:
            if type(error).__name__ == "UnauthorizedError":
                self.session_refreshed = 0
            raise

    def resolve_chat(self, chat, username):
        if str(chat).isdigit():
            return str(chat)
        saved = self.account.get_chat_by_node_name(str(chat))
        if not saved and username:
            saved = self.account.get_chat_by_name(username, make_request=True)
        if saved:
            return str(saved.id)
        messages = self.account.get_chat_history(chat, interlocutor_username=username)
        if messages:
            return str(messages[-1].chat_id)
        raise ValueError("Не удалось определить числовой ID чата заказа")

    def chat_id(self, chat):
        return int(chat) if str(chat).isdigit() else chat

    async def send(self, chat, text):
        return await self.invoke(self.account.send_message, self.chat_id(chat), text)

    async def image(self, chat, content):
        return await self.invoke(
            self.account.send_image, self.chat_id(chat), io.BytesIO(content)
        )

    async def review(self, order, text):
        await self.invoke(self.account.send_review, order, text)

    async def categories(self):
        def read():
            profile = self.account.get_user(self.account.id)
            return sorted(
                {
                    s.category.id
                    for s in profile.get_sorted_lots(2)
                    if s.type.name == "COMMON"
                }
            )

        return await self.invoke(read)

    async def raise_lots(self, category):
        return await self.invoke(self.account.raise_lots, category)

    async def order_status(self, order):
        o = await self.invoke(self.account.get_order, order)
        return {"status": o.status.name, "has_review": bool(o.review)}

    async def lots(self, public_category=None, kind="common"):
        def read():
            from FunPayAPI.common.enums import SubCategoryTypes

            type_ = (
                SubCategoryTypes.CURRENCY
                if kind == "chips"
                else SubCategoryTypes.COMMON
            )
            lots = (
                self.account.get_subcategory_public_lots(type_, public_category)
                if public_category is not None
                else self.account.get_user(self.account.id).get_lots()
            )
            if isinstance(lots, dict):
                lots = lots.values()
            result = []
            for lot in lots:
                seller = getattr(lot, "seller", None)
                result.append(
                    {
                        "id": lot.id,
                        "category": lot.subcategory.id,
                        "kind": "chips"
                        if lot.subcategory.type == SubCategoryTypes.CURRENCY
                        else "common",
                        "description": (
                            " ".join(
                                str(value)
                                for value in (lot.server, lot.side, lot.description)
                                if value
                            )
                            if lot.subcategory.type == SubCategoryTypes.CURRENCY
                            else lot.description or ""
                        ),
                        "server": getattr(lot, "server", None),
                        "side": getattr(lot, "side", None),
                        "price": str(lot.price),
                        "currency": getattr(lot.currency, "name", str(lot.currency)),
                        "seller": getattr(seller, "username", None)
                        or (self.account.username if public_category is None else None),
                        "own": public_category is None
                        or getattr(seller, "id", None) == self.account.id
                        or getattr(seller, "username", None) == self.account.username,
                        "online": bool(getattr(seller, "online", False)),
                        "rating": str(getattr(seller, "stars", 0) or 0),
                    }
                )
            return result

        return await self.invoke(read)

    async def chip_export(self, category):
        """Экспортирует заполненные позиции, включая выключенные."""

        def read():
            fields = self.account.get_chip_fields(int(category))
            return [
                {
                    "category": int(category),
                    "slot": lot_id.split("-", 3)[3],
                    "currency": self.account.currency.name,
                    "price": str(offer.price),
                    "amount": offer.amount,
                    "was_active": offer.active,
                }
                for lot_id, offer in fields.chip_offers.items()
                if offer.price and offer.amount is not None
            ]

        return await self.invoke(read, _lot_request=True)

    async def chip_transfer(self, category, rows, *, active=None):
        """Сверяет позиции с формой аккаунта и сохраняет всю категорию одним запросом."""

        def transfer():
            fields = self.account.get_chip_fields(category)
            offers = {
                lot_id.split("-", 3)[3]: offer
                for lot_id, offer in fields.chip_offers.items()
            }
            if any(row["currency"] != self.account.currency.name for row in rows):
                raise ValueError("Валюта файла отличается от валюты аккаунта")
            if any(row["slot"] not in offers for row in rows):
                raise ValueError("В этой категории FunPay отсутствуют позиции из файла")
            if active is None:
                return
            for row in rows:
                offer = offers[row["slot"]]
                offer.price = float(Decimal(row["price"]))
                offer.amount = row["amount"]
                offer.active = active
            self.account.save_chip(fields)

        await self.invoke(transfer, _lot_request=True)

    async def chip_floor(self, category, lot_id):
        def read():
            fields = self.account.get_chip_fields(int(category))
            offer = fields.chip_offers.get(str(lot_id))
            if not offer:
                raise ValueError(
                    "Валютное предложение не принадлежит аккаунту/категории"
                )
            from FunPayAPI.common.enums import SubCategoryTypes

            calc = self.account.calc(
                SubCategoryTypes.CURRENCY,
                subcategory_id=int(category),
                game_id=fields.game_id,
                price=1000,
            )
            coefficient = Decimal(str(calc.commission_coefficient))
            if coefficient <= 0:
                raise ValueError("Неизвестна комиссия категории")
            return {
                "price": str(offer.price or 0),
                "currency": self.account.currency.name,
                "active": offer.active,
                "amount": offer.amount,
                "category": category,
                "category_rate": str(Decimal(1) / coefficient),
            }

        return await self.invoke(read, _lot_request=True)

    async def chip_update(
        self, category, lot_id, *, price=None, active=None, amount=None
    ):
        def save():
            fields = self.account.get_chip_fields(int(category))
            offer = fields.chip_offers.get(str(lot_id))
            if not offer:
                raise ValueError("Нет собственного валютного предложения")
            if price is not None:
                offer.price = float(Decimal(str(price)))
            if active is not None:
                offer.active = bool(active)
            if amount is not None:
                offer.amount = int(amount)
            self.account.save_chip(fields)

        await self.invoke(save, _lot_request=True)

    async def public_seller_export(self, seller_id):
        def read():
            result = []
            self.lot_export_errors = []
            for lot in self.account.get_user(int(seller_id)).get_lots():
                if lot.subcategory.type.name != "COMMON":
                    continue
                try:
                    page = self.account.get_lot_page(int(lot.id), locale="ru")
                    english = self.account.get_lot_page(int(lot.id), locale="en")
                    if not page or not english:
                        continue
                    images = export_images(self.account, lot.id)
                    result.append(
                        {
                            "id": lot.id,
                            "category": lot.subcategory.id,
                            "images": images,
                            "fields": {
                                "fields[summary][ru]": page.short_description or "",
                                "fields[desc][ru]": page.full_description or "",
                                "fields[summary][en]": english.short_description or "",
                                "fields[desc][en]": english.full_description or "",
                                "price": str(lot.price),
                            },
                            "image_urls": getattr(page, "image_urls", []),
                        }
                    )
                except Exception:
                    LOG.exception("Публичный экспорт лота %s не завершён", lot.id)
                    self.lot_export_errors.append(str(lot.id))
            return result

        return await self.invoke(read)

    async def delete_lot(self, lot_id):
        await self.invoke(self.account.delete_lot, lot_id)
