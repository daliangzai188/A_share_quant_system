"""ACE 正常期和 L 同日开仓时，L 按规则定仓（2026-12-02 用户同意修正）。

问题：09:20 ACE 先按涨停价预挂，券商按涨停价冻结资金（比 ACE 目标多冻 10%~20%，ACE 开盘成交后退回）；
L 紧接着按“可用资金”定仓、定了不再调大，A/C 开仓的日子 L 只能买到 0~9%，回测（replay_ace_m_l）是 17%。

修正：
- L 的目标按规则算：给 ACE 留它的目标金额，券商多冻的部分（frozen_cash − ACE 剩余目标）算回 L 的规则现金；
- 竞价单只挂此刻可用资金买得起的股数，差额 09:30:10 起由 POV 补；
- 竞价一手都挂不了时，09:26 检查开盘是否涨停，开盘涨停则不买；
- 开盘后每片都不超过此刻可用资金；
- 只在 09:20 用券商冻结资金；券商没报冻结资金、ACE 今天没计划时与原来完全相同。
"""
from __future__ import annotations

import datetime
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from scripts import trading_daemon as td
from src.broker_adapter import OrderRequest
from src.daemon import buy_l, jobs
from src.trade_intent_store import TradeIntentSpec, TradeIntentStore
from tests import test_ace_m_l_execution as LX
from tests.daemon_testing import patch_daemon
from tests.test_ace_m_portfolio import FakeAdapter

ACE_PLAN = pd.DataFrame([{"action": "ALLOW_ABC_BUY_PREVIEW", "strategy_leg": "A", "side": "BUY",
                          "ts_code": "000001.SZ"}])


class AccountAdapter(FakeAdapter):
    def __init__(self, quotes, fills=None, **account):
        super().__init__(quotes, fills or {})
        self.account = {"total_asset": 100_000.0, "available_cash": 100_000.0, "frozen_cash": 0.0}
        self.account.update(account)

    def query_account(self):
        return SimpleNamespace(**self.account)


class LSizingBesideAceTests(unittest.TestCase):
    setUp, tearDown = LX.LExecutionTests.setUp, LX.LExecutionTests.tearDown
    _patches, _run = LX.LExecutionTests._patches, LX.LExecutionTests._run
    _quote = staticmethod(LX.LExecutionTests._quote)

    def _adapter(self, *, open_price=0.0, last=0.0, **account):
        return AccountAdapter({"300100.SZ": self._quote(open_price=open_price, last=last)}, {}, **account)

    def _at(self, fn, adapter, hh, mm, *, ss=5, decisions=ACE_PLAN, notes=None, pending=None):
        extra = [patch_daemon("_notify", lambda kind, title, body, *a, **k: notes.append((title, body)))] if notes is not None else []
        if pending is not None:
            extra.append(patch_daemon("load_pending_buys", lambda: list(pending)))
        ps = self._patches(adapter, now=datetime.datetime(2026, 9, 21, hh, mm, ss), decisions=decisions) + extra
        for p in ps:
            p.start()
        try:
            return fn()
        finally:
            for p in reversed(ps):
                p.stop()

    def _item(self):
        return json.loads(self.l_state.read_text(encoding="utf-8"))["items"][0]

    def _auction_with_ace(self, available, frozen, *, pending_qty=6000, market_value=0.0):
        # 复现 12-15 竞价。原始资金字段没留存，使用能还原当时 by_cash 的一组快照。
        self.signal.update(ts_code="920222.BJ", name="益坤电气")
        quote = self._quote(upper=27.46)
        quote.pre_close = 21.13
        adapter = AccountAdapter({"920222.BJ": quote}, total_asset=179_191.92, available_cash=available,
                                 frozen_cash=frozen, market_value=market_value)
        if market_value:
            adapter.query_positions = lambda: [SimpleNamespace(ts_code="600001.SH", volume=500,
                                                               market_value=market_value)]
        pending = [{"strategy_leg": "A", "ts_code": "300977.SZ", "order_id": "test-ace",
                    "qty": pending_qty, "ref_price": 25.18}] if pending_qty else []
        self._at(td.job_l_premarket_buy, adapter, 9, 20, ss=17,
                 decisions=ACE_PLAN.assign(ts_code="300977.SZ"), pending=pending)
        self.assertEqual(len(adapter.orders), 1)
        self.assertEqual(adapter.orders[0].price, 27.45)
        self.assertEqual(adapter.orders[0].quantity, self._item()["auction_qty"])
        return self._item()

    def test_l_auction_reserves_ace_while_it_is_waiting_to_retry(self) -> None:
        # 掉线重试的间隙，上一次已明确没发出，下一次尚未创建意图。这里模拟调度放行 L。
        store = TradeIntentStore(self.l_state.parent / "retry.sqlite3")
        orders = []

        def waiting(request):
            orders.append(self._auction_with_ace(179_191.92, 0, pending_qty=0)["auction_qty"])
            return SimpleNamespace(accepted=False, message="本次已确认未发出")

        with patch_daemon("_trade_intent_store", lambda: store), patch_daemon("_exit_account_fingerprint", lambda: "acct"):
            with patch.object(jobs, "_qmt_get", return_value=SimpleNamespace(place_order=waiting)), \
                    patch.object(jobs, "logger"):
                jobs._premarket_submit_auction_order(
                    OrderRequest, {"strategy_leg": "A"}, "20260921", {}, [], "300977.SZ", "深圳瑞捷",
                    6000, "涨停价", 25.18, "20260918", 7000, 125434.344, 121633.3, 125434.344, 179191.92)
            self.assertEqual(orders, [987])
            self.l_state = self.l_state.with_name("after_retry.json")
            self.assertEqual(self._auction_with_ace(179_191.92, 0, pending_qty=0)["auction_qty"], 1631)

    def test_l_auction_reserves_unknown_ace_only_for_same_day_account_and_family(self) -> None:
        store = TradeIntentStore(self.l_state.parent / "intents.sqlite3")

        def unknown(key, account="acct", day="20260921", leg="A", side="BUY"):
            row = store.create_intent(TradeIntentSpec(
                idempotency_key=key, account_fingerprint=account, strategy_leg=leg, side=side, ts_code="300977.SZ",
                business_date=day, purpose="OPEN", source_key=key, target_qty=6000, limit_price=25.18))
            for status in ("VALIDATED", "PREPARED", "SUBMITTING", "RECOVERY_REQUIRED"):
                store.transition_intent(row["intent_id"], status)
            return row["intent_id"]

        unknown("其他账户", account="other")
        unknown("上个交易日", day="20260918")
        unknown("其他资金族", leg="M")
        unknown("卖出", side="SELL")
        intent = unknown("PREMARKET_OPEN|20260921|A|300977.SZ#R2")
        with patch_daemon("_trade_intent_store", lambda: store), patch_daemon("_exit_account_fingerprint", lambda: "acct"):
            self.assertEqual(self._auction_with_ace(179_191.92, 0, pending_qty=0)["auction_qty"], 987)
            store.transition_intent(intent, "SUBMITTED", broker_order_id="test-ace")
            self.l_state = self.l_state.with_name("accepted.json")
            self.assertEqual(self._auction_with_ace(179_191.92, 151_111.7268)["auction_qty"], 986)
            store.transition_intent(intent, "CANCELLED")
            self.l_state = self.l_state.with_name("cancelled.json")
            self.assertEqual(self._auction_with_ace(179_191.92, 0, pending_qty=0)["auction_qty"], 1631)

    def test_l_auction_uses_freeze_even_if_available_cash_has_not_changed(self) -> None:
        # 已冻结 151,111.7268，可用额尚未扣款。旧版报 1,109 股，两笔合计超过总资产。
        item = self._auction_with_ace(179_191.92, 151_111.7268)
        self.assertEqual(item["auction_qty"], 986)
        self.assertTrue(item["auction_cash_limited"])
        self.assertAlmostEqual(item["target_amount"], 44_797.98)   # 总资产的 25%
        self.assertLessEqual(item["auction_qty"] * 27.45 + 1_000 + 151_111.7268, 179_191.92)

    def test_l_auction_same_result_after_partial_or_complete_cash_update(self) -> None:
        for available in (90_000.0, 28_080.1932):
            with self.subTest(available=available):
                self.l_state = self.l_state.with_name(f"cash_{available}.json")
                item = self._auction_with_ace(available, 151_111.7268)
                self.assertEqual(item["auction_qty"], 986)
                self.assertAlmostEqual(item["target_amount"], 44_797.98)

    def test_l_auction_uses_local_ace_when_broker_has_not_reported_freeze(self) -> None:
        item = self._auction_with_ace(179_191.92, 0.0)
        self.assertEqual(item["auction_qty"], 987)  # (179191.92 - 151080 - 1000) / 27.45
        self.assertAlmostEqual(item["target_amount"], 44_797.98)

    def test_external_holding_reduces_cash_only_once(self) -> None:
        item = self._auction_with_ace(159_191.92, 0.0, market_value=20_000.0)
        self.assertEqual(item["auction_qty"], 259)  # (179191.92 - 20000 - 151080 - 1000) / 27.45
        self.assertAlmostEqual(item["target_amount"], 32_757.576)   # 159191.92 - 1000 - ACE 目标 125434.344
        self.assertAlmostEqual(item["budget"]["by_total_cap"], 52_861.6164)

    def test_l_when_smaller_broker_freeze_is_independent_of_ace(self) -> None:
        # 原先有另笔 20,000 冻结，A 151,080 已报，券商快照还没刷新到 A。
        item = self._auction_with_ace(159_191.92, 20_000.0)
        self.assertEqual(item["auction_qty"], 259)
        self.assertLessEqual(item["auction_qty"] * 27.45 + 1_000 + 151_080 + 20_000, 179_191.92)
        self.assertAlmostEqual(item["target_amount"], 32_757.576)

    def test_no_credit_for_unverified_freeze_with_inconsistent_account(self) -> None:
        for frozen in (69_999.99, 70_000.00, 70_000.01):
            with self.subTest(frozen=frozen):
                adapter = self._adapter(available_cash=100_000, frozen_cash=frozen)
                self._at(td.job_l_premarket_buy, adapter, 9, 20, pending=[])
                self.assertEqual(adapter.orders, [])
                self.assertFalse(self.l_state.exists())

    def _reduced_cash_auction(self, available, frozen, pending):
        self.mode = "REDUCED"
        self.signal.update(ts_code="920222.BJ", name="益坤电气")
        quote = self._quote(upper=27.46)
        quote.pre_close = 21.13
        adapter = AccountAdapter({"920222.BJ": quote}, total_asset=100_000, available_cash=available,
                                 frozen_cash=frozen, market_value=0.0)
        self._at(td.job_l_premarket_buy, adapter, 9, 20, ss=17,
                 decisions=ACE_PLAN.assign(ts_code="300977.SZ"), pending=pending)
        self.assertEqual(len(adapter.orders), 1)
        self.assertEqual(adapter.orders[0].quantity, 1730)
        self.assertAlmostEqual(self._item()["target_amount"], 49_000)
        self.assertAlmostEqual(self._item()["budget"]["auction_available"], 48_500)

    def test_l_separate_freeze_above_ace_both_before_and_after_balance_updates(self):
        # A 下单前 3 万独立冻结已在 7 万可用中扣过。A 预挂 2.15 万，规则预留 2 万。
        pending = []
        with patch.object(jobs, "_qmt_get", return_value=SimpleNamespace(
                place_order=lambda req: SimpleNamespace(accepted=True, order_id="a1"))), \
                patch.object(jobs, "_append_pending_buys"), patch.object(jobs, "logger"):
            jobs._premarket_submit_auction_order(
                OrderRequest, {"strategy_leg": "A", "live_available_cash_snapshot": 70_000}, "20260921",
                {}, pending, "300977.SZ", "深圳瑞捷", 1000, "涨停价", 21.50, "20260918",
                1000, 20_000, 19_300, 22_500, 100_000)
        for i, (available, frozen) in enumerate([(70_000, 30_000), (70_000, 0), (48_500, 51_500),
                                                   (70_000, 51_500), (48_500, 0)]):
            with self.subTest(available=available, frozen=frozen):
                self.l_state = self.l_state.with_name("prev_%d.json" % i)
                self._reduced_cash_auction(available, frozen, pending)

    def test_l_remembers_pre_ace_cash_during_retry_gap(self):
        checked = []
        def waiting(request):
            self._reduced_cash_auction(70_000, 30_000, [])
            checked.append(True)
            return SimpleNamespace(accepted=False, message="本次已确认未发出")
        with patch.object(jobs, "_qmt_get", return_value=SimpleNamespace(place_order=waiting)), \
                patch.object(jobs, "logger"):
            jobs._premarket_submit_auction_order(
                OrderRequest, {"strategy_leg": "A", "live_available_cash_snapshot": 70_000}, "20260921",
                {}, [], "300977.SZ", "深圳瑞捷", 1000, "涨停价", 21.50, "20260918",
                1000, 20_000, 19_300, 22_500, 100_000)
        self.assertEqual(checked, [True])

    def test_l_recovers_cash_snapshot_from_same_day_ace_pov_when_intent_unknown(self):
        store = TradeIntentStore(self.l_state.parent / "ace_unknown.sqlite3")
        row = store.create_intent(TradeIntentSpec(
            idempotency_key="today", account_fingerprint="acct", strategy_leg="A", side="BUY",
            ts_code="300977.SZ", business_date="20260921", purpose="OPEN", source_key="today",
            target_qty=1000, limit_price=21.50))
        for status in ("VALIDATED", "PREPARED", "SUBMITTING", "RECOVERY_REQUIRED"):
            store.transition_intent(row["intent_id"], status)
        saved = {"date": "20260921", "items": [
            {"ts_code": "300977.SZ", "strategy_leg": "A", "available_cash_snapshot": 70_000},
            {"ts_code": "600001.SH", "strategy_leg": "C", "available_cash_snapshot": 5_000}]}
        with patch_daemon("_trade_intent_store", lambda: store), patch_daemon("_exit_account_fingerprint", lambda: "acct"), \
                patch_daemon("_pov_load_state", lambda: saved):
            self._reduced_cash_auction(70_000, 30_000, [])

    def test_ace_freeze_smaller_than_target_keeps_unfrozen_reserve(self) -> None:
        # 只预挂 4,000 股，冻结 100,720。还要给 A 补仓留 24,714.344 元。
        item = self._auction_with_ace(179_191.92, 100_720.0, pending_qty=4000)
        self.assertAlmostEqual(item["budget"]["by_cash"], 52_757.576)
        self.assertAlmostEqual(item["target_amount"], 44_797.98)
        self.assertEqual(item["auction_qty"], 1631)
        self.assertFalse(item["auction_cash_limited"])

    def test_ace_limit_price_freeze_does_not_shrink_l_target(self) -> None:
        self._check_auction_and_pov(auction_fill=1900, available=10_050.0, pov_qty=400)

    def test_ace_limit_price_freeze_partial_l_fill_only_counts_filled_shares(self) -> None:
        self._check_auction_and_pov(auction_fill=1700, available=12_150.0, pov_qty=600)

    def _check_auction_and_pov(self, *, auction_fill, available, pov_qty):
        # ACE 目标 70,000 按涨停价冻结 77,000，可用资金只剩 23,000
        adapter = self._adapter(available_cash=23_000.0, frozen_cash=77_000.0)
        self._at(td.job_l_premarket_buy, adapter, 9, 20)
        item = self._item()
        # 规则目标：23,000 + 77,000 − 70,000 − 缓冲 1,000 = 29,000，够 25%，与 ACE 没冻结时相同
        self.assertAlmostEqual(item["target_amount"], 25_000.0)
        self.assertTrue(item["auction_cash_limited"])
        # 可冻结22,000元，按昨收10元上浮12%定量1900股；22,000÷1900向下取到分为11.57。
        self.assertEqual([(o.quantity, o.price) for o in adapter.orders], [(1900, 11.57)])
        self.assertLessEqual(item["auction_qty"] * item["auction_price"], 23_000 - 1_000)
        # 09:26：竞价按开盘价10.50全部或部分成交，ACE也成交了，冻结退回
        adapter.fills = {"oid1": [SimpleNamespace(filled_qty=auction_fill, avg_price=10.5, is_terminal=True)]}
        adapter.quotes["300100.SZ"] = self._quote(open_price=10.5, last=10.5)
        adapter.account.update(available_cash=available, frozen_cash=0.0)
        self._at(td.job_l_after_auction, adapter, 9, 26)
        self.assertEqual(len(adapter.orders), 1)
        item = self._item()
        self.assertEqual((item["auction_filled_qty"], item["auction_cost"]), (auction_fill, auction_fill * 10.5))
        self.assertNotIn("last_market_amount", item)
        self._first_pov(adapter)
        order = adapter.orders[-1]
        # 同样的累计成交额也可参与第一片；第一片先按开盘阶梯挂单第一档=开盘价+2%挂（2026-12-18起）。
        self.assertEqual((order.source_key.split("|")[0], order.quantity, order.price), ("L_POV", pov_qty, 10.71))
        self.assertLessEqual(item["auction_cost"] + order.quantity * order.price, 25_000)
        self.assertLessEqual(order.quantity * order.price, available - 1_000)
        self.assertTrue(order.source_key.endswith("|1|LADDER1"))

    def _first_pov(self, adapter):
        state = {"date": "20260921", "items": [self._item()]}
        with patch_daemon("_confirm_fill", lambda *a, **k: SimpleNamespace(filled_qty=a[2], avg_price=10.5,
                                                                          is_terminal=True)):
            self._at(lambda: td._l_pov_round(state, {}, self.config, "20260921"), adapter, 9, 30, ss=10)

    def test_no_cash_for_auction_then_pov_at_open(self) -> None:
        notes: list = []
        adapter = self._adapter(available_cash=500.0, frozen_cash=99_500.0)        # 20cm：ACE 冻结约 99%
        self._at(td.job_l_premarket_buy, adapter, 9, 20, notes=notes)
        self.assertEqual(adapter.orders, [])
        item = self._item()
        self.assertEqual((item["stage"], item["auction_cash_limited"]), ("pov", True))
        self.assertAlmostEqual(item["target_amount"], 25_000.0)
        self.assertIn("竞价没挂", notes[0][0])
        self.assertIn("09:30起", notes[0][1])
        adapter.quotes["300100.SZ"] = self._quote(open_price=10.5, last=10.5)
        adapter.account.update(available_cash=18_000.0, frozen_cash=0.0)
        self._at(td.job_l_after_auction, adapter, 9, 26)
        self.assertEqual(adapter.orders, [])
        self._first_pov(adapter)
        self.assertEqual(len(adapter.orders), 1)
        order = adapter.orders[0]
        # 竞价没挂也走开盘阶梯挂单：第一档=开盘价+2%（2026-12-18起）
        self.assertEqual((order.source_key.split("|")[0], order.quantity, order.price), ("L_POV", 1500, 10.71))

    def test_no_auction_order_and_open_limit_up_means_no_buy(self) -> None:
        adapter = self._adapter(available_cash=500.0, frozen_cash=99_500.0)
        self._at(td.job_l_premarket_buy, adapter, 9, 20)
        adapter.quotes["300100.SZ"] = self._quote(open_price=12.0, last=12.0)     # 开盘涨停
        adapter.account.update(available_cash=18_000.0, frozen_cash=0.0)
        self._at(td.job_l_after_auction, adapter, 9, 26)
        self.assertEqual(adapter.orders, [])
        item = self._item()
        self.assertTrue(item["done"])
        self.assertIn("开盘涨停", item["done_reason"])

    def test_pov_round_rechecks_open_when_0926_was_missed(self) -> None:
        adapter = self._adapter(available_cash=500.0, frozen_cash=99_500.0)
        self._at(td.job_l_premarket_buy, adapter, 9, 20)                         # 09:26 那次没跑到（重启）
        adapter.quotes["300100.SZ"] = self._quote(open_price=12.0, last=11.5)    # 开盘涨停，后来开板
        adapter.account.update(available_cash=18_000.0, frozen_cash=0.0)
        st = {"date": "20260921", "items": [self._item()]}
        self._at(lambda: td._l_pov_round(st, {}, self.config, "20260921"), adapter, 9, 30)
        self.assertEqual(adapter.orders, [])
        self.assertIn("开盘涨停", st["items"][0]["done_reason"])

    def test_without_broker_frozen_cash_same_as_before(self) -> None:
        # 券商没报冻结资金：不加回，和原来一样（可用 9,250 − 1,000 − 70,000 < 0 → 不买）
        adapter = self._adapter(available_cash=9_250.0, frozen_cash=0.0)
        self._at(td.job_l_premarket_buy, adapter, 9, 20)
        self.assertEqual(adapter.orders, [])
        self.assertFalse(self.l_state.exists())

    def test_frozen_cash_ignored_when_ace_has_no_plan_today(self) -> None:
        adapter = self._adapter(available_cash=20_000.0, frozen_cash=50_000.0)
        self._at(td.job_l_premarket_buy, adapter, 9, 20, decisions=None)
        self.assertAlmostEqual(self._item()["target_amount"], 19_000.0)       # 20,000 − 1,000，不加回别的冻结

    def test_frozen_cash_not_used_after_open(self) -> None:
        # 09:30 后重新定仓（竞价没成交、开盘没涨停）照原来算法：ACE 待成交单按参考价估算，不读券商冻结资金
        adapter = self._adapter(open_price=10.5, last=10.5, available_cash=9_250.0, frozen_cash=90_750.0)
        st = {"date": "20260921", "items": [{"ts_code": "", "stage": "select", "signal": self.signal, "order_ids": [],
                                             "filled_qty": 0, "cost_amt": 0.0, "slice_no": 0, "done": False}]}
        self._at(lambda: td._l_pov_round(st, {}, self.config, "20260921"), adapter, 9, 30)
        self.assertEqual(st["items"][0]["target_amount"], 0.0)

    def test_pov_slice_capped_by_available_cash(self) -> None:
        adapter = AccountAdapter({"300100.SZ": SimpleNamespace(open_price=25.87, last_price=26.38, upper_limit=31.04,
                                                                pre_close=25.87, suspended=False, amount=5e7,
                                                                ask_prices=[26.39])},
                                 available_cash=4_000.0)
        item = {"ts_code": "300100.SZ", "name": "龙一", "stage": "pov", "target_amount": 30690.0,
                "auction_cost": 900 * 25.87, "auction_filled_qty": 900, "open_price": 25.87, "filled_qty": 0,
                "cost_amt": 0.0, "slice_no": 0, "signal_date": "20260918", "exit_date": "20260922", "order_ids": [],
                "done": False}
        st = {"date": "20260921", "items": [item]}
        ps = self._patches(adapter, now=datetime.datetime(2026, 9, 21, 9, 50, 10)) + [
            patch_daemon("_confirm_fill", lambda *a, **k: SimpleNamespace(filled_qty=a[2], avg_price=26.39,
                                                                            is_terminal=True))]
        for p in ps:
            p.start()
        try:
            td._l_pov_round(st, {}, self.config, "20260921")
            self.assertEqual([o.quantity for o in adapter.orders], [100])     # (4,000 − 1,000) ÷ 26.39 → 100 股
            adapter.account["available_cash"] = 900.0
            adapter.quotes["300100.SZ"].amount = 1e8                           # 这5分钟成交5,000万，按参与率够买
            td._l_pov_round(st, {}, self.config, "20260921")
        finally:
            for p in reversed(ps):
                p.stop()
        self.assertEqual(len(adapter.orders), 1)
        self.assertEqual(st["items"][0]["slices"][-1]["result"], "no_cash")
        self.assertIn("可用资金暂时不够", buy_l._l_fill_summary(st["items"][0], "10:30收口"))


if __name__ == "__main__":
    unittest.main()
