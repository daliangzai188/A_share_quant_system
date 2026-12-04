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

import pandas as pd

from scripts import trading_daemon as td
from src.daemon import buy_l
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

    def _at(self, fn, adapter, hh, mm, *, ss=5, decisions=ACE_PLAN, notes=None):
        extra = [patch_daemon("_notify", lambda kind, title, body, *a, **k: notes.append((title, body)))] if notes is not None else []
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

    def test_ace_limit_price_freeze_does_not_shrink_l_target(self) -> None:
        # ACE 目标 82,500 按涨停价冻结 90,750，可用资金只剩 9,250
        adapter = self._adapter(available_cash=9_250.0, frozen_cash=90_750.0)
        self._at(td.job_l_premarket_buy, adapter, 9, 20)
        item = self._item()
        # 规则目标：9,250 + 90,750 − 82,500 − 缓冲 1,000 = 16,500，与 ACE 没冻结时相同（test_ace_plan_reserves_cash_for_ace_first）
        self.assertAlmostEqual(item["target_amount"], 16_500.0)
        self.assertTrue(item["auction_cash_limited"])
        # 竞价单只挂买得起的：(9,250 − 1,000) ÷ 11.99 → 600 股
        self.assertEqual([o.quantity for o in adapter.orders], [600])
        # 09:26：竞价 600 股按开盘价 10.50 成交，ACE 也成交了，冻结退回
        adapter.fills = {"oid1": [SimpleNamespace(filled_qty=600, avg_price=10.5, is_terminal=True)]}
        adapter.quotes["300100.SZ"] = self._quote(open_price=10.5, last=10.5)
        adapter.account.update(available_cash=11_700.0, frozen_cash=0.0)
        self._at(td.job_l_after_auction, adapter, 9, 26)
        self.assertEqual(len(adapter.orders), 1)
        item = self._item()
        self.assertEqual((item["auction_filled_qty"], item["auction_cost"]), (600, 6300.0))
        self.assertNotIn("last_market_amount", item)
        self._first_pov(adapter)
        order = adapter.orders[-1]
        # 同样的累计成交额也可参与第一片，委托价看实时卖一/现价。
        self.assertEqual((order.source_key.split("|")[0], order.quantity, order.price), ("L_POV", 900, 10.5))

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
        self.assertAlmostEqual(item["target_amount"], 16_500.0)
        self.assertIn("竞价没挂", notes[0][0])
        self.assertIn("09:30:10", notes[0][1])
        adapter.quotes["300100.SZ"] = self._quote(open_price=10.5, last=10.5)
        adapter.account.update(available_cash=18_000.0, frozen_cash=0.0)
        self._at(td.job_l_after_auction, adapter, 9, 26)
        self.assertEqual(adapter.orders, [])
        self._first_pov(adapter)
        self.assertEqual(len(adapter.orders), 1)
        order = adapter.orders[0]
        self.assertEqual((order.source_key.split("|")[0], order.quantity, order.price), ("L_POV", 1500, 10.5))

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
        # 券商没报冻结资金：不加回，和原来一样（可用 9,250 − 1,000 − 82,500 < 0 → 不买）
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
