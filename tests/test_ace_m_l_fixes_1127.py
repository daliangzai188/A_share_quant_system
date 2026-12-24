"""2026-11-27 实盘第一天发现的两处问题：
1. ACE+M+L 下 M 信号版本是 M_VERSION_RET5，M 下单和开仓推送原来固定拿旧版本号比，新框架的 M 信号全被当成“版本不符”；
2. 开仓推送的 L 一行只有规则比例，没有像 A 一样的预估金额；
3. L 开盘后补仓（POV）收口时，竞价成交但补仓一股没买的情况不推送，也看不出为什么没补、还差多少（用户要求像 A 一样写清楚）；
4. L、M 补仓的追价上限：原来拿取整后的委托价（26.39）和没取整的上限（25.87×1.02=26.3874）比，现价 26.38 在上限内也整片跳过；
   改成和 A 一样，上限取整到分当委托价上限，现价超过取整后的上限才跳过；
5. L、M 的 09:26 竞价确认只对账，09:30:10 启动补仓，并兼容旧版本已提交的预挂单。"""
from __future__ import annotations

import datetime
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import trading_daemon as td
from src import portfolio_ace_m as PM
from src.daemon import buy_l, buy_m
from src import strategy_l as SL
from src import strategy_m as SM
from src.open_plan_notification import l_plan_notice, m_plan_notice
from tests.daemon_testing import patch_daemon
from tests import test_ace_m_l_execution as LX
from tests import test_ace_m_portfolio as MP
from tests.test_ace_m_portfolio import FakeAdapter

NEW = {"portfolio_framework": "ace_m_l"}


class MSignalVersionTests(unittest.TestCase):
    def _signal_for(self, version: str, config: dict):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.json"
            path.write_text(json.dumps({"signals": [{"signal_date": "20261126", "planned_buy_date": "20261127",
                                                     "status": "SIGNAL_READY", "m_version": version,
                                                     "candidates": [{"rank": 1, "ts_code": "300100.SZ"}]}]}),
                            encoding="utf-8")
            with patch_daemon("M_SIGNAL_RECENT_PATH", path), patch_daemon("load_json_config", lambda _p: config):
                return td._m_signal_for_today("20261127")

    def test_new_framework_accepts_ret5_version(self) -> None:
        self.assertIsNotNone(self._signal_for(SM.M_VERSION_RET5, dict(NEW)))
        self.assertIsNone(self._signal_for(SM.M_VERSION, dict(NEW)))

    def test_current_framework_unchanged(self) -> None:
        self.assertIsNotNone(self._signal_for(SM.M_VERSION, {}))
        self.assertIsNone(self._signal_for(SM.M_VERSION_RET5, {}))

    def test_plan_notice_uses_configured_version(self) -> None:
        signal = {"planned_buy_date": "20261127", "status": "SIGNAL_READY", "m_version": SM.M_VERSION_RET5,
                  "candidates": [{"rank": 1, "ts_code": "300100.SZ", "name": "测试"}]}
        text, _ = m_plan_notice(signal, action_date="20261127", ace_active=False, plan={}, positions=[], config=dict(NEW),
                                gate_mode=PM.GATE_FULL, has_m_position=False, framework=PM.FRAMEWORK_ACE_M_L)
        self.assertNotIn("版本不符", text)
        text, _ = m_plan_notice(signal, action_date="20261127", ace_active=False, plan={}, positions=[], config={},
                                gate_mode=PM.GATE_FULL, has_m_position=False)
        self.assertIn("版本不符", text)


class LPlanAmountTests(unittest.TestCase):
    SIGNAL = {"planned_buy_date": "20261127", "l_version": SL.L_VERSION, "status": "SIGNAL_READY",
              "ts_code": "300469.SZ", "name": "信息发展", "l_allowed": True}

    def test_amount_shown_like_ace(self) -> None:
        # 2026-11-27 早盘推送的账户快照：总资产、可用资金 17.05 万，方案甲停手期，连亏降仓 ×0.3，A 有计划（目标 6%）
        plan = {"action_date": "20261127", "final_buy": {"strategy": "A", "name": "旋极信息", "ts_code": "300324.SZ"},
                "live_sizing": {"total_asset": 170500.0, "available_cash": 170500.0, "ace_gate_mode": PM.GATE_REDUCED,
                                "ace_market_value": 0.0, "m_market_value": 0.0, "shares": 2000}}
        text, first = l_plan_notice(self.SIGNAL, occasion="早盘", action_date="20261127", gate_mode=PM.GATE_REDUCED,
                                    has_l_position=False, streak_mult=0.3, ace_codes={"300324.SZ"}, l_version=SL.L_VERSION,
                                    plan=plan, positions=[], config={"live_trade": {"cash_buffer_amount": 1000}})
        self.assertEqual(first, "信息发展")
        self.assertIn("预估开仓约3.07万（占总资产18%，执行前重算）", text)

    def test_no_snapshot_says_pending(self) -> None:
        text, _ = l_plan_notice(self.SIGNAL, occasion="早盘", action_date="20261127", gate_mode=PM.GATE_FULL,
                                has_l_position=False, streak_mult=1.0, ace_codes=set(), l_version=SL.L_VERSION,
                                plan={}, positions=[], config={})
        self.assertIn("预估金额待执行前定仓", text)


class LFillSummaryTests(unittest.TestCase):
    def test_today_case_explains_gap_and_each_slice(self) -> None:
        # 2026-11-27 信息发展：目标 3.07 万、竞价 900 股 @25.87，第一片现价 26.50 超过开盘价 +2% 的上限 26.39
        item = {"ts_code": "300469.SZ", "name": "信息发展", "target_amount": 30690.0, "total_asset": 170500.0,
                "auction_filled_qty": 900, "auction_cost": 900 * 25.87, "filled_qty": 0, "cost_amt": 0.0,
                "open_price": 25.87, "stage": "pov",
                "slices": [{"t": "09:30", "result": "over_chase", "last": 26.50, "cap": 26.39, "pct": 0.02,
                            "limit_up": False},
                           {"t": "09:35", "result": "over_chase", "last": 26.62, "cap": 26.39, "pct": 0.02,
                            "limit_up": False},
                           {"t": "09:40", "result": "small_flow", "flow": 3000.0, "pct": 0.10}]}
        text = buy_l._l_fill_summary(item, "10:30收口")
        self.assertIn("目标3.07万/18.0%", text)
        self.assertIn("竞价成交900股2.33万", text)
        self.assertIn("开盘后补仓0股", text)
        self.assertIn("应买1100股，还差200股约0.52万", text)
        self.assertIn("09:30、09:35现价超过开盘价+2%的上限26.39元（最高26.62元），不追", text)
        self.assertIn("09:40这5分钟成交太少，按成交额10%参与买不到一手", text)
        self.assertTrue(text.endswith("收口：10:30收口。"))

    def test_l_notice_separates_auction_rejection_and_pov_fill_from_reference(self):
        item = dict(ts_code='920222.BJ', name='益坤电气', target_amount=30462.6264,
                    auction_filled_qty=0, stage='pov', note='竞价预挂未受理：BROKER_REJECTED',
                    filled_qty=1571, cost_amt=30135.20, total_asset=179191.92, open_price=20.66,
                    slices=[dict(result='unfilled', t='09:35'), dict(result='filled', t='09:40',
                            qty=1571, price=30135.20 / 1571, traded_at='094027')])
        text = buy_l._l_fill_summary(item, '剩余目标不足最小申报量')
        for part in ('竞价预挂未受理', '09:40:27', '30135.20元', '19.1822元', '98.93%', '327.43元',
                     '1474股', '1571股', '参考股数已买足'):
            self.assertIn(part, text)
        self.assertNotIn("竞价没成交", text)
        item['slices'][-1].pop('traded_at')
        late = buy_l._l_fill_summary(item, '剩余目标不足最小申报量')
        self.assertNotIn('09:40:27', late)
        self.assertIn('09:40确认', late)

    def test_full_or_no_target(self) -> None:
        item = {"ts_code": "300469.SZ", "name": "信息发展", "target_amount": 30690.0, "total_asset": 170500.0,
                "auction_filled_qty": 1100, "auction_cost": 1100 * 25.87, "open_price": 25.87, "stage": "pov"}
        text = buy_l._l_fill_summary(item, "剩余目标不足最小申报量")
        self.assertIn("已买足", text)
        self.assertNotIn("没补上的原因", text)
        self.assertEqual(buy_l._l_fill_summary({"stage": "select"}, "L首选今日买不进（开盘涨停），不递补"),
                         "L今日未开仓：L首选今日买不进（开盘涨停），不递补。")


class LPovCloseNoticeTests(unittest.TestCase):
    """走一遍：竞价部分成交 → 第一片成交太少 → 第二片超过上限不追 → 第三片部分成交 → 10:30 收口，一定推送且写清楚。"""
    setUp, tearDown = LX.LExecutionTests.setUp, LX.LExecutionTests.tearDown
    _patches, _run = LX.LExecutionTests._patches, LX.LExecutionTests._run
    _quote = staticmethod(LX.LExecutionTests._quote)

    def _at(self, adapter, hh, mm, fn, notes):
        extra = [patch_daemon("_notify", lambda kind, title, body, *a, **k: notes.append((title, body))),
                 patch_daemon("_confirm_fill", lambda *a, **k: SimpleNamespace(filled_qty=300, avg_price=10.1,
                                                                                  is_terminal=True))]
        ps = self._patches(adapter, now=datetime.datetime(2026, 9, 21, hh, mm, 30)) + extra
        for p in ps:
            p.start()
        try:
            return fn()
        finally:
            for p in reversed(ps):
                p.stop()

    def _quote_at(self, last, amount):
        q = self._quote(open_price=10.0, last=last)
        q.amount = amount
        return q

    def test_partial_fill_close_notice(self) -> None:
        adapter = FakeAdapter({"300100.SZ": self._quote()}, {})
        adapter.fills = {"oid1": [SimpleNamespace(filled_qty=1400, avg_price=10.0, is_terminal=True)]}
        notes: list = []
        self._at(adapter, 9, 20, td.job_l_premarket_buy, notes)              # 25% × 10 万 = 2.5 万，限价 11.99
        adapter.quotes["300100.SZ"] = self._quote_at(10.0, 1e6)
        self._at(adapter, 9, 26, td.job_l_after_auction, notes)              # 竞价成交 1400 股 @10.00

        def one_round():
            st = td._l_load_state()
            td._l_pov_round(st, {}, self.config, "20260921")
            td._l_save_state(st)

        for hh, mm, last, amount in ((9, 30, 10.0, 5000), (9, 35, 10.3, 2e6), (9, 40, 10.1, 5e7)):
            adapter.quotes["300100.SZ"] = self._quote_at(last, amount)
            self._at(adapter, hh, mm, one_round, notes)

        def close():
            st = td._l_load_state()
            td._l_pov_finalize(st, "10:30收口")
            td._l_save_state(st)

        notes.clear()
        self._at(adapter, 10, 30, close, notes)
        self.assertEqual(len(notes), 1)
        title, body = notes[0]
        self.assertEqual(title, "✅ L开仓完成")
        self.assertIn("目标2.50万/25.0%", body)
        self.assertIn("竞价成交1400股1.40万", body)
        self.assertIn("开盘后补仓成交300股0.30万", body)
        self.assertIn("累计1700股1.70万/17.0%", body)
        self.assertIn("应买2500股，还差800股约0.80万", body)
        self.assertIn("共3片", body)
        self.assertIn("09:35现价超过开盘价+2%的上限10.20元（最高10.30元），不追", body)
        self.assertIn("09:30这5分钟成交太少，按成交额10%参与买不到一手", body)
        self.assertIn("成交的片：09:40 300股@10.10", body)
        self.assertIn("收口：10:30收口。", body)

    def test_auction_only_still_notifies(self) -> None:
        adapter = FakeAdapter({"300100.SZ": self._quote()}, {})
        adapter.fills = {"oid1": [SimpleNamespace(filled_qty=1400, avg_price=10.0, is_terminal=True)]}
        notes: list = []
        self._at(adapter, 9, 20, td.job_l_premarket_buy, notes)
        adapter.quotes["300100.SZ"] = self._quote_at(10.0, 1e6)
        self._at(adapter, 9, 26, td.job_l_after_auction, notes)

        def close():
            st = td._l_load_state()
            td._l_pov_finalize(st, "10:30收口")
            td._l_save_state(st)

        notes.clear()
        self._at(adapter, 10, 30, close, notes)
        self.assertEqual([t for t, _ in notes], ["ℹ️ L开仓金额校准结束"])
        self.assertIn("还差1100股约1.10万", notes[0][1])
        self.assertIn("开盘后补仓一片都没执行到", notes[0][1])


def _cap_case_quote(last: float) -> SimpleNamespace:
    # 2026-11-27 信息发展 09:50:10：开盘 25.87，现价 26.38，卖一 26.39
    return SimpleNamespace(open_price=25.87, last_price=last, upper_limit=31.04, pre_close=25.87, suspended=False,
                           amount=5e7, ask_prices=[round(last + 0.01, 2)])


def _cap_case_item() -> dict:
    return {"ts_code": "300100.SZ", "name": "龙一", "stage": "pov", "target_amount": 30690.0,
            "auction_cost": 900 * 25.87, "auction_filled_qty": 900, "open_price": 25.87, "filled_qty": 0,
            "cost_amt": 0.0, "slice_no": 0, "signal_date": "20260918", "exit_date": "20260922", "order_ids": [],
            "done": False}


class _CapRoundingMixin:
    leg = ""

    def _round(self, last: float):
        adapter = FakeAdapter({"300100.SZ": _cap_case_quote(last)}, {})
        state = {"date": "20260921", "items": [_cap_case_item()]}
        ps = self._patches(adapter, now=datetime.datetime(2026, 9, 21, 9, 50, 10)) + [
            patch_daemon("_confirm_fill", lambda *a, **k: SimpleNamespace(filled_qty=a[2], avg_price=26.39,
                                                                            is_terminal=True))]
        for p in ps:
            p.start()
        try:
            (td._l_pov_round if self.leg == "L" else td._m_pov_round)(state, {}, self.config, "20260921")
        finally:
            for p in reversed(ps):
                p.stop()
        return adapter, state["items"][0]

    def test_inside_rounded_cap_places_order(self) -> None:
        adapter, item = self._round(26.38)
        self.assertEqual(len(adapter.orders), 1)
        self.assertEqual((adapter.orders[0].price, adapter.orders[0].quantity), (26.39, 200))
        self.assertEqual(int(item["filled_qty"]), 200)

    def test_above_rounded_cap_skips(self) -> None:
        adapter, item = self._round(26.40)
        self.assertEqual(adapter.orders, [])
        self.assertEqual(int(item["filled_qty"]), 0)


class LPovCapRoundingTests(_CapRoundingMixin, unittest.TestCase):
    leg = "L"
    setUp, tearDown = LX.LExecutionTests.setUp, LX.LExecutionTests.tearDown
    _patches = LX.LExecutionTests._patches


class MPovCapRoundingTests(_CapRoundingMixin, unittest.TestCase):
    leg = "M"
    setUp, tearDown = MP.MExecutionTests.setUp, MP.MExecutionTests.tearDown
    _patches = MP.MExecutionTests._patches


class _OpeningFlowMixin:
    """开盘 10.00，竞价成交 1800 股。"""
    leg = ""

    def _flow(self, *, prefill_fill=None):
        adapter = FakeAdapter({"300100.SZ": LX.LExecutionTests._quote(open_price=10.0, last=10.0),
                               "300200.SZ": LX.LExecutionTests._quote()},
                              {"oid1": [SimpleNamespace(filled_qty=1800, avg_price=10.0, is_terminal=True)]})
        if prefill_fill is not None:
            adapter.fills["oid2"] = [prefill_fill]
        pre = td.job_l_premarket_buy if self.leg == "L" else td.job_m_premarket_buy
        post = td.job_l_after_auction if self.leg == "L" else td.job_m_after_auction
        self._run(pre, adapter, now=datetime.datetime(2026, 9, 21, 9, 20, 30))
        self._run(post, adapter, now=datetime.datetime(2026, 9, 21, 9, 26, 5))
        return adapter

    def _state(self):
        return json.loads((self.l_state if self.leg == "L" else self.state_path).read_text(encoding="utf-8"))["items"][0]

    def _slice(self, adapter, *, amount=6e7):
        adapter.quotes["300100.SZ"].amount = amount           # 开盘后累计成交额涨上去
        ps = self._patches(adapter, now=datetime.datetime(2026, 9, 21, 9, 30, 10)) + [
            patch_daemon("_confirm_fill", lambda *a, **k: SimpleNamespace(filled_qty=a[2], avg_price=10.1,
                                                                            is_terminal=True)),
            patch("time.sleep", lambda _s: None)]
        for p in ps:
            p.start()
        try:
            load = td._l_load_state if self.leg == "L" else td._m_load_state
            st = load()
            (td._l_pov_round if self.leg == "L" else td._m_pov_round)(st, {}, self.config, "20260921")
            return st["items"][0]
        finally:
            for p in reversed(ps):
                p.stop()

class MOpeningPovTests(_OpeningFlowMixin, unittest.TestCase):
    leg = "M"
    setUp, tearDown = MP.MExecutionTests.setUp, MP.MExecutionTests.tearDown
    _patches, _run = MP.MExecutionTests._patches, MP.MExecutionTests._run

    def test_auction_confirmation_then_first_pov_uses_cumulative_amount_at_093010(self) -> None:
        adapter = self._flow()
        self.assertEqual([order.source_key.split("|")[0] for order in adapter.orders], ["M_AUCTION"])
        item = self._state()
        self.assertEqual(item["stage"], "pov")
        self.assertEqual(item["auction_filled_qty"], 1800)
        self.assertEqual(item["auction_cost"], 18000)
        self.assertNotIn("prefill_order_id", item)
        self.assertNotIn("last_market_amount", item)

        adapter.quotes["300100.SZ"].amount = 60_000
        now = datetime.datetime(2026, 9, 21, 9, 30, 0, tzinfo=td.BEIJING_TZ)

        def advance(seconds):
            nonlocal now
            now += datetime.timedelta(seconds=seconds)

        actual_place = adapter.place_order
        order_times = []

        def place(request):
            order_times.append(now.time())
            return actual_place(request)

        adapter.place_order = place
        ps = self._patches(adapter, now=now) + [
            patch_daemon("now_beijing", lambda: now),
            patch_daemon("_confirm_fill", lambda *a, **k: SimpleNamespace(filled_qty=a[2], avg_price=10.0,
                                                                            is_terminal=True)),
            patch("time.sleep", advance),
        ]
        for p in ps:
            p.start()
        try:
            buy_m._m_pov_worker()
        finally:
            for p in reversed(ps):
                p.stop()
        self.assertEqual(order_times, [datetime.time(9, 30)])  # 2026-12-18起第一片09:30:00开盘阶梯挂单
        order = adapter.orders[1]
        # 阶梯第一档=开盘价+2%，股数按这一档价格算（同样预算按10.20算是500股）
        self.assertEqual((order.source_key.split("|")[0], order.quantity, order.price), ("M_POV", 500, 10.2))
        self.assertTrue(order.source_key.endswith("|1|LADDER1"))
        self.assertEqual(self._state()["filled_qty"], 500)

    def _seed_legacy_prefill(self, adapter, fills):
        order_id = "legacy-prefill"
        adapter.fills[order_id] = fills
        with patch_daemon("M_EXEC_STATE_PATH", self.state_path):
            state = td._m_load_state()
            item = state["items"][0]
            item["order_ids"].append(order_id)
            # 旧版预挂单只出现在阶梯挂单之前的版本里，这里测的是原来的片（2026-12-18起阶梯挂单之后）
            item.update(prefill_order_id=order_id, prefill_qty=5000, prefill_price=10.2,
                        pov_order_ids=[order_id], last_market_amount=50_000, open_ladder_done=True)
            buy_m._m_save_state(state)
        return order_id

    def test_legacy_prefill_fill_reduces_remaining_budget(self) -> None:
        adapter = self._flow()
        order_id = self._seed_legacy_prefill(
            adapter, [SimpleNamespace(filled_qty=5000, avg_price=10.05, is_terminal=True)]
        )
        item = self._slice(adapter)
        self.assertTrue(item["prefill_settled"])
        self.assertNotIn(order_id, adapter.cancelled)
        self.assertEqual(adapter.orders[1].quantity, 100)
        self.assertEqual(item["filled_qty"], 5100)
        self.assertAlmostEqual(item["cost_amt"], 5000 * 10.05 + 100 * 10.1)
        self.assertLessEqual(item["auction_cost"] + item["cost_amt"], item["target_amount"])

    def test_legacy_prefill_cancelled_without_fill_before_new_slice(self) -> None:
        adapter = self._flow()
        order_id = self._seed_legacy_prefill(adapter, [
            SimpleNamespace(filled_qty=0, avg_price=0.0, is_terminal=False),
            SimpleNamespace(filled_qty=0, avg_price=0.0, is_terminal=True),
        ])
        actual_place = adapter.place_order

        def place(request):
            self.assertEqual(adapter.cancelled, [order_id])
            return actual_place(request)

        adapter.place_order = place
        item = self._slice(adapter, amount=60_000)
        self.assertTrue(item["prefill_settled"])
        self.assertEqual(len(adapter.orders), 2)
        self.assertEqual(adapter.orders[1].quantity, 100)
        self.assertEqual(item["filled_qty"], 100)


class LOpeningPovTests(_OpeningFlowMixin, unittest.TestCase):
    leg = "L"
    setUp, tearDown = LX.LExecutionTests.setUp, LX.LExecutionTests.tearDown
    _patches, _run = LX.LExecutionTests._patches, LX.LExecutionTests._run

    def test_auction_remainder_first_buys_at_093010(self) -> None:
        adapter = self._flow()
        self.assertEqual(len(adapter.orders), 1)
        self.assertNotIn("last_market_amount", self._state())
        now = datetime.datetime(2026, 9, 21, 9, 26, 5, tzinfo=td.BEIJING_TZ)

        def advance(seconds):
            nonlocal now
            now += datetime.timedelta(seconds=seconds)

        actual_place = adapter.place_order
        order_times = []

        def place(request):
            order_times.append(now.time())
            return actual_place(request)

        adapter.place_order = place
        ps = self._patches(adapter, now=now) + [
            patch_daemon("now_beijing", lambda: now),
            patch_daemon("_confirm_fill", lambda *a, **k: SimpleNamespace(filled_qty=a[2], avg_price=10.0,
                                                                            is_terminal=True)),
            patch("time.sleep", advance),
        ]
        for p in ps:
            p.start()
        try:
            buy_l._l_pov_worker()
        finally:
            for p in reversed(ps):
                p.stop()
        self.assertEqual(order_times, [datetime.time(9, 30)])  # 2026-12-18起第一片09:30:00开盘阶梯挂单
        # 阶梯第一档=开盘价+2%，股数按这一档价格算（同样预算按10.20算是600股）
        self.assertEqual((adapter.orders[1].source_key.split("|")[0], adapter.orders[1].quantity), ("L_POV", 600))
        self.assertEqual((adapter.orders[1].price, adapter.orders[1].source_key.rsplit("|", 1)[1]), (10.2, "LADDER1"))
        self.assertEqual(self._state()["auction_filled_qty"], 1800)
        self.assertEqual(self._state()["filled_qty"], 600)

    def test_legacy_prefill_fill_is_still_counted(self) -> None:
        adapter = self._flow(prefill_fill=SimpleNamespace(filled_qty=600, avg_price=10.05, is_terminal=True))
        with patch_daemon("L_EXEC_STATE_PATH", self.l_state):
            state = td._l_load_state()
            item = state["items"][0]
            item.update(prefill_order_id="oid2", prefill_qty=600, prefill_price=10.2, pov_order_ids=["oid2"],
                        slices=[{"result": "prefill_placed", "t": "09:26", "qty": 600, "price": 10.2}])
            buy_l._l_save_state(state)
        item = self._slice(adapter)
        self.assertTrue(item["prefill_settled"])
        self.assertTrue(item["done"])  # 剩 970 元买不到一手，收口。
        self.assertEqual(len(adapter.orders), 1)
        text = buy_l._l_fill_summary(item, "剩余目标不足最小申报量")
        self.assertIn("开盘前预挂600股@10.20，开盘成交600股@10.05", text)
        self.assertIn("累计2400股", text)


if __name__ == "__main__":
    unittest.main()
