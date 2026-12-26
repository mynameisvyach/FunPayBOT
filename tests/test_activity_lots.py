import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock

from funpay_bot.app import App
from funpay_bot.config import Config
from funpay_bot.funpay import FunPayClient
from funpay_bot.lots import LotProfile
from funpay_bot.primitives import UniversalDumper
from funpay_bot.storage import State


def offer(price, **extra):
    return dict(seller="other", currency="RUB", rating=5, online=True, price=str(price), **extra)


class ActivityLots(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cfg = Config(root / "config.json")
        cfg.set("Telegram", "group_id", "-1")
        self.fp = FunPayClient(cfg)
        self.app = App(cfg, State(root / "data/state.json"), Obj(call=AsyncMock()), self.fp)
        self.app.card = AsyncMock()
        self.app.say = AsyncMock()
        self.app.state.d["topics"]["main"] = 1
        self.manager = self.app.lot_tools_manager()
        self.fp.lots = AsyncMock(return_value=[])
        self.fp.lot_floor = AsyncMock(return_value=dict(price="150", category=1, category_rate="1"))
        self.fp.lot_update = AsyncMock()
        self.fp.delete_lot = AsyncMock()
        self.dump = self.app.lot_dumper
        self.profile = LotProfile("demo", 1, "common", {"1": 10})

    async def test_presence_is_independent(self):
        rsp = Mock()
        rsp.json.return_value = {"objects": []}
        profile = Obj(html='<span class="media-user-status">Был недавно</span>', online=False)
        self.fp.account = Obj(id=1, get_user=Mock(return_value=profile), runner_request=Mock(return_value=rsp))
        await self.app.callback("presence:off", 1)
        self.fp.account.runner_request.assert_called_once_with({"onlines": "disable"})
        self.assertTrue(self.app.cfg.flag("SellerStatus", "online"))
        self.assertFalse(self.app.state.d["funpay_presence"])
        await self.app.callback("processing:toggle", 1)
        self.assertFalse(self.app.cfg.flag("SellerStatus", "online"))
        await self.app.callback("presence:on", 1)
        self.assertIn("не подтверждена", self.app.card.await_args.args[2])
        self.assertFalse(self.app.cfg.flag("SellerStatus", "online"))
        profile.online = True
        profile.html = '<span class="media-user-status">Онлайн</span>'
        await self.app.callback("presence:on", 1)
        self.assertTrue(self.app.state.d["funpay_presence"])
        self.assertFalse(self.app.cfg.flag("SellerStatus", "online"))

    async def test_presence_failure(self):
        self.fp.presence = AsyncMock(side_effect=TimeoutError)
        await self.app.callback("presence:off", 1)
        self.assertNotIn("funpay_presence", self.app.state.d)
        self.assertIn("Нет данных", self.app.card.await_args.args[2])

    async def select(self):
        self.fp.lots.return_value = [
            offer(10, id=i, kind="common", category=2, description="example")
            for i in range(1, 11)
        ] + [offer(1, id=22, kind="chips", category=2)]
        await self.manager.callback("select_delete", 1)
        plan = self.manager.selections[1]
        self.assertEqual(len(plan["lots"]), 10)
        for action in ("toggle:0", "toggle:1", "toggle:1", "page:1", "toggle:9", "review:0"):
            await self.manager.callback(f"pick:{plan['token']}:{action}", 1)
        self.fp.delete_lot.assert_not_called()
        return "confirm_" + self.manager.plans[1]["token"]

    async def test_selected_only(self):
        action = await self.select()
        await self.manager.callback(action, 2)
        self.fp.delete_lot.assert_not_called()
        await self.manager.callback(action, 1)
        await self.manager.callback(action, 1)
        self.assertEqual([a.args[0] for a in self.fp.delete_lot.await_args_list], [1, 10])

    async def test_selection_changed(self):
        action = await self.select()
        self.fp.lots.return_value[0]["description"] = "changed"
        await self.manager.callback(action, 1)
        self.fp.delete_lot.assert_not_called()

    async def test_selection_cancelled(self):
        action = await self.select()
        await self.manager.callback("menu", 1)
        await self.manager.callback(action, 1)
        self.fp.delete_lot.assert_not_called()

    async def test_keep_existing_or_protect_floor(self):
        self.fp.lot_floor.return_value["category_rate"] = "0.91"
        await self.dump.reprice(self.profile, lambda _: 80)
        self.fp.lot_update.assert_not_called()
        await self.dump.reprice(self.profile, lambda _: 160)
        self.fp.lot_update.assert_awaited_once_with(1, price=Decimal(160))

    async def test_filter_ceiling_and_preserve_zero(self):
        self.fp.lots.return_value = [offer(101)]
        rules = {"quantity": 1, "maximum": 100, "step": 5}
        profile = LotProfile("demo", 1, "common", {"1": rules})
        await self.dump.reprice(profile, lambda _: 80)
        self.fp.lot_update.assert_awaited_once_with(1, price=Decimal(100))
        rules["maximum"] = "0"
        self.fp.lots.return_value = []
        await self.dump.reprice(profile, lambda _: 80)
        self.fp.lot_update.assert_awaited_once()

    async def test_chip_precision_and_same_game(self):
        profile = LotProfile("demo", 1, "chips", {"1-2-1-4": 1})
        self.fp.chip_floor = AsyncMock(return_value=dict(price="0.007", category=1, category_rate="1"))
        self.fp.chip_update = AsyncMock()
        self.fp.lots.return_value = [offer("0.0056", id="9-2-1-4"), offer("0.0040", id="9-3-1-4")]
        await self.dump.reprice(profile, lambda _: "0.0031")
        self.fp.chip_update.assert_awaited_once_with(1, "1-2-1-4", price=Decimal("0.0055"))

    def test_keywords(self):
        rules = {"keywords": "alpha|beta", "exclude_keywords": "test|trial", "keyword_mode": "any"}
        offers = [offer(75, description="alpha trial"), offer(90, description="Beta")]
        self.assertEqual(UniversalDumper.choose(offers, rules, 60, current=100)[0], Decimal("89.5"))
        rules["keyword_mode"] = "all"
        self.assertEqual(UniversalDumper.choose(offers, rules, 60, current=100)[0], Decimal(100))

    async def test_schedule(self):
        profile = LotProfile("demo", 1, "common", {"1": 1, "2": 1, "3": 1})
        for n in (2, 1, 0):
            result = await self.dump.reprice(profile, lambda _: 80, automatic=True)
            self.assertEqual(result["checked"], n)
        self.fp.lots.assert_awaited_once()
        await self.dump.reprice(profile, lambda _: 80)
        self.assertEqual(self.fp.lot_floor.await_count, 6)

    async def test_discovery_and_settings(self):
        saved = {"1": {"quantity": 10, "minimum": "70", "maximum": "150", "keywords": "custom"}}
        settings = {"managed_lots": json.dumps(saved)}
        plugin = Obj(get=settings.get, config={"Plugin": settings}, state={}, save=Mock(),
                     parse_quantity=lambda _: 10, save_config=Mock(),
                     lot_profile=lambda: LotProfile("demo", 1, "common", json.loads(settings["managed_lots"])))
        self.app.plugins["demo"] = plugin
        self.app.central_lot_menu = AsyncMock()
        self.fp.lots.return_value = [offer(90, id=i, category=1) for i in (1, 2)]
        await self.app.callback("lot_action:demo:discover", 1)
        self.assertEqual(json.loads(settings["managed_lots"]), {**saved, "2": 10})
        await self.app.callback("dump:demo:interval:1", 1)
        await self.app.service_input({"text": "300"}, 1)
        self.assertEqual(json.loads(settings["managed_lots"])["1"], dict(saved["1"], interval=300))
        await self.app.callback("dump:demo:mode:2", 1)
        self.assertEqual(json.loads(settings["managed_lots"])["2"], {"quantity": 10, "keyword_mode": "any"})
