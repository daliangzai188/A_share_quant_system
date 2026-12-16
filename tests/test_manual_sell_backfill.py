"""用户手动卖出后，系统自己调券商接口核对成交、补记卖出价（2026-12-16 实盘问题）。

12-16 用户下午手动卖光了 300977 深圳瑞捷（A，6000股，8笔成交）和 920222 益坤电气（L，1571股），
并撤掉了系统 09:20 挂的两张盘中止盈单。逐票同步按“手动卖出”关了仓，卖出价记成0；收盘核对只认
本系统卖单的成交，0股对不上就只写“请人工核对”，换版重启对账又把两张已撤的止盈单判成“核实不了”。
修复后：
- 本地对不上时调券商接口查这只股票当天全部卖出成交（含手动卖出），券商已无持仓、股数正好相等就补价；
- 当天没补上的（例如之后才换版），用卖出那天启动对账存下的券商接口快照补；
- 仍对不上只推送一次请人工核对，绝不用收盘价或委托价代替，不影响任何开仓。
"""
from __future__ import annotations

import datetime
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.daemon_testing import patch_daemon

from src import trade_intent_store as intent_store_module
from src.broker_adapter import PositionSnapshot
from src.daemon import close, state
from src.trade_intent_store import TradeIntentStore
from src.trade_recovery import normalize_broker_positions, normalize_broker_trades

DAY = datetime.date(2026, 12, 16)
NEXT_DAY = datetime.date(2026, 12, 17)
GHOST_REASON = "QMT连续3次完整且资产自洽的账户/持仓快照确认无此股票（按手动卖出/已平仓同步）"

# 12-16 换版重启对账时QMT接口返回的真实成交（手动卖出，委托没有系统备注）。
MANUAL_TRADES = [
    {"order_id": "SZ_635178703", "stock_code": "300977.SZ", "side": "SELL", "traded_volume": 1200, "traded_price": 22.99},
    {"order_id": "SZ_635178703", "stock_code": "300977.SZ", "side": "SELL", "traded_volume": 800, "traded_price": 22.99},
    {"order_id": "SZ_635180557", "stock_code": "300977.SZ", "side": "SELL", "traded_volume": 900, "traded_price": 22.98},
    {"order_id": "SZ_635180557", "stock_code": "300977.SZ", "side": "SELL", "traded_volume": 100, "traded_price": 22.98},
    {"order_id": "SZ_635194912", "stock_code": "300977.SZ", "side": "SELL", "traded_volume": 300, "traded_price": 22.62},
    {"order_id": "SZ_635194912", "stock_code": "300977.SZ", "side": "SELL", "traded_volume": 800, "traded_price": 22.62},
    {"order_id": "SZ_635194912", "stock_code": "300977.SZ", "side": "SELL", "traded_volume": 400, "traded_price": 22.62},
    {"order_id": "SZ_635195166", "stock_code": "300977.SZ", "side": "SELL", "traded_volume": 1500, "traded_price": 22.69},
    {"order_id": "BJ_635205774", "stock_code": "920222.BJ", "side": "SELL", "traded_volume": 1571, "traded_price": 19.02},
]
# 两张被用户撤掉的系统止盈单（零成交）。
TAKEPROFIT_ORDERS = [
    {"order_id": "635004546", "stock_code": "300977.SZ", "order_remark": "盘中止盈-20261216-f2d6f28f",
     "order_type": 24, "order_status": 54},
    {"order_id": "635004603", "stock_code": "920222.BJ", "order_remark": "盘中止盈-20261216-134d9922",
     "order_type": 24, "order_status": 54},
]


def ghost_closed(code, name, leg, shares, buy_price, cleared_at, **changes):
    row = {"order_id": "%s-%s" % (leg, code), "ts_code": code, "name": name, "strategy_leg": leg,
           "signal_date": "20261214", "buy_date": "20261215", "planned_exit_date": "20261216",
           "shares": shares, "entry_shares": shares, "buy_price": buy_price, "status": "closed",
           "sell_date": "20261216", "sell_price": 0.0, "exit_fills_by_date": {},
           "ghost_cleared_at": cleared_at, "ghost_clear_source": "逐票同步-账户心跳",
           "broker_confirmed_absent": True, "ghost_clear_reason": GHOST_REASON}
    row.update(changes)
    return row


def december_16_positions():
    return [ghost_closed("300977.SZ", "深圳瑞捷", "A", 6000, 21.5, "2026-12-16 14:09:23"),
            ghost_closed("920222.BJ", "益坤电气", "L", 1571, 19.182176957352006, "2026-12-16 14:41:21")]


class MemoryStore:
    def __init__(self, positions):
        self.positions = json.loads(json.dumps(positions))

    def load(self):
        return json.loads(json.dumps(self.positions))

    def save(self, positions):
        self.positions = json.loads(json.dumps(positions))


def snapshot(code, volume):
    return PositionSnapshot(account_id="acct", ts_code=code, broker_code=code, volume=volume)


class ManualSellBackfillTests(unittest.TestCase):
    def adapter(self, trades=MANUAL_TRADES, positions=None, orders=TAKEPROFIT_ORDERS):
        positions = [] if positions is None else positions
        return SimpleNamespace(query_orders=Mock(return_value=orders), query_trades=Mock(return_value=trades),
                               query_positions=Mock(return_value=positions))

    def run_backfill(self, store, adapter, today=DAY, intent_store=None):
        with patch_daemon("load_positions", side_effect=store.load), \
                patch_daemon("save_positions", side_effect=store.save), \
                patch_daemon("today_beijing", return_value=today), \
                patch_daemon("_qmt_get", return_value=adapter), \
                patch_daemon("_track_execution") as track, \
                patch_daemon("_notify") as notify, \
                patch.object(close, "_notify_once_per") as once, \
                patch.object(state, "_trade_intent_store", return_value=intent_store):
            filled = close._backfill_ghost_cleared_sell_prices({}, Mock())
        return filled, notify, once, track

    def test_manual_sell_gets_broker_price_from_the_api(self):
        store = MemoryStore(december_16_positions())
        filled, notify, once, track = self.run_backfill(store, self.adapter())
        self.assertEqual(filled, 2)
        ruijie, yikun = store.positions
        self.assertAlmostEqual(ruijie["sell_price"], 136925.0 / 6000)          # 22.8208，和券商成交统计一致
        self.assertEqual(ruijie["exit_fills_by_date"]["20261216"]["qty"], 6000)
        self.assertAlmostEqual(ruijie["exit_fills_by_date"]["20261216"]["amount"], 136925.0)
        self.assertAlmostEqual(yikun["sell_price"], 19.02)
        self.assertAlmostEqual(yikun["exit_fills_by_date"]["20261216"]["amount"], 29880.42)
        for row in (ruijie, yikun):
            self.assertIn("含手动卖出", row["sell_price_source"])
            self.assertEqual(row["sell_price_evidence"]["data"], "QMT接口当天成交")
            self.assertEqual(row["status"], "closed")
        self.assertEqual(ruijie["sell_price_evidence"]["broker_sell_qty"], 6000)
        self.assertEqual(notify.call_args.args[1], "🧾 卖出价已补全")
        self.assertIn("300977.SZ 深圳瑞捷 6000股@22.82", notify.call_args.args[2])
        self.assertIn("920222.BJ 益坤电气 1571股@19.02", notify.call_args.args[2])
        once.assert_not_called()
        track.assert_called_once_with("rebuild_summary")

        adapter2 = self.adapter()                                              # 补完再跑：不再查券商
        self.assertEqual(self.run_backfill(store, adapter2)[0], 0)
        adapter2.query_trades.assert_not_called()

    def test_broker_still_holding_shares_is_not_treated_as_sold_out(self):
        store = MemoryStore(december_16_positions()[:1])
        filled, notify, once, _ = self.run_backfill(
            store, self.adapter(positions=[snapshot("300977.SZ", 500)]))
        self.assertEqual(filled, 0)
        self.assertEqual(store.positions[0]["sell_price"], 0.0)
        notify.assert_not_called()
        self.assertEqual(once.call_args.args[2], "⚠️ 卖出价对不上，请人工核对")
        self.assertIn("券商仍有500股", once.call_args.args[3])

    def test_quantity_mismatch_is_left_alone_and_reported_once(self):
        store = MemoryStore(december_16_positions()[:1])
        filled, notify, once, _ = self.run_backfill(store, self.adapter(trades=MANUAL_TRADES[:-2]))
        self.assertEqual(filled, 0)
        self.assertEqual(store.positions[0]["sell_price"], 0.0)
        self.assertIn("股数对不上", once.call_args.args[3])
        self.assertIn("不影响开仓", once.call_args.args[3])

    def test_unknown_broker_positions_never_guess(self):
        adapter = self.adapter()
        adapter.query_positions = Mock(side_effect=RuntimeError("持仓查询超时"))
        store = MemoryStore(december_16_positions()[:1])
        filled, _, once, _ = self.run_backfill(store, adapter)
        self.assertEqual(filled, 0)
        self.assertIn("券商持仓查不到", once.call_args.args[3])

    def test_already_applied_system_fill_is_subtracted(self):
        """同一只股票另一条仓已按系统卖单记账：只用剩下的券商成交补，不重复计。"""
        system_lot = {"order_id": "A-lot2", "ts_code": "300977.SZ", "name": "深圳瑞捷", "strategy_leg": "A",
                      "buy_date": "20261215", "planned_exit_date": "20261216", "shares": 0, "entry_shares": 1000,
                      "buy_price": 21.5, "status": "closed", "sell_date": "20261216", "sell_price": 23.0,
                      "exit_fills_by_date": {"20261216": {"qty": 1000, "amount": 23000.0}}}
        trades = MANUAL_TRADES[:-1] + [
            {"order_id": "SZ_635300000", "stock_code": "300977.SZ", "side": "SELL", "traded_volume": 1000,
             "traded_price": 23.0}]
        store = MemoryStore(december_16_positions()[:1] + [system_lot])
        filled, _, _, _ = self.run_backfill(store, self.adapter(trades=trades))
        self.assertEqual(filled, 1)
        self.assertAlmostEqual(store.positions[0]["sell_price"], 136925.0 / 6000)
        self.assertEqual(store.positions[1]["sell_price"], 23.0)

    def test_next_day_uses_the_broker_snapshot_saved_by_startup_recovery(self):
        """12-16 晚上换版重启对账时存下了当天券商接口数据；下次启动（之后哪天都行）据此补上。"""
        with tempfile.TemporaryDirectory() as temporary:
            intent_store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            with patch.object(intent_store_module, "_utc_now", return_value="2026-12-16T14:11:36.544051+00:00"):
                recovery_id = intent_store.start_recovery_run("boot-1216")
                intent_store.record_recovery_snapshot(
                    recovery_id,
                    positions=normalize_broker_positions([snapshot("300977.SZ", 0), snapshot("920222.BJ", 0)]),
                    orders=[],
                    trades=normalize_broker_trades(MANUAL_TRADES),
                )
            with patch.object(intent_store_module, "_utc_now", return_value="2026-12-16T17:05:00+00:00"):
                # 次日凌晨（北京时间）的重启快照：没有成交，不能拿来当12-16的证据
                intent_store.start_recovery_run("boot-1217")
            store = MemoryStore(december_16_positions())
            adapter = self.adapter(trades=[], positions=[])
            filled, notify, once, _ = self.run_backfill(store, adapter, today=NEXT_DAY, intent_store=intent_store)
        self.assertEqual(filled, 2)
        adapter.query_trades.assert_not_called()                              # 接口只给当天成交，不查
        ruijie, yikun = store.positions
        self.assertAlmostEqual(ruijie["sell_price"], 136925.0 / 6000)
        self.assertAlmostEqual(yikun["sell_price"], 19.02)
        self.assertEqual(ruijie["sell_price_evidence"]["data"], "12-16 22:11启动对账存下的券商接口快照")
        self.assertIn("20261216 300977.SZ 深圳瑞捷 6000股@22.82", notify.call_args.args[2])
        once.assert_not_called()

    def test_past_day_without_saved_snapshot_is_left_alone(self):
        with tempfile.TemporaryDirectory() as temporary:
            intent_store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            store = MemoryStore(december_16_positions())
            filled, notify, once, _ = self.run_backfill(
                store, self.adapter(), today=NEXT_DAY, intent_store=intent_store)
        self.assertEqual(filled, 0)
        notify.assert_not_called()
        once.assert_not_called()

    def test_older_than_ten_days_is_not_backfilled(self):
        store = MemoryStore(december_16_positions())
        adapter = self.adapter()
        self.assertEqual(self.run_backfill(store, adapter, today=datetime.date(2026, 12, 30))[0], 0)
        adapter.query_trades.assert_not_called()


class MatchRuleTests(unittest.TestCase):
    def test_system_fill_first_then_all_broker_sells(self):
        price, source = close._match_backfill_price(
            need=3000, applied_qty=0, applied_amount=0.0, system_fill=(3000, 4.70),
            broker_sell=(3000, 14100.0, ["101"]), broker_volume=None)
        self.assertEqual((price, source), (4.70, "QMT当天系统卖单成交（逐票同步关仓后补价）"))
        price, source = close._match_backfill_price(
            need=1571, applied_qty=0, applied_amount=0.0, system_fill=None,
            broker_sell=(1571, 29880.42, ["BJ_635205774"]), broker_volume=0)
        self.assertAlmostEqual(price, 19.02)
        self.assertIn("含手动卖出", source)

    def test_zero_priced_earlier_fill_blocks_the_subtraction(self):
        price, source = close._match_backfill_price(
            need=1000, applied_qty=500, applied_amount=0.0, system_fill=None,
            broker_sell=(1500, 30000.0, []), broker_volume=0)
        self.assertEqual(price, 0.0)
        self.assertIn("股数对不上", source)


class ManualCancelledTakeprofitTests(unittest.TestCase):
    """14:45前自家止盈单被人工撤销：向券商确认终态并结案，不再一直停在“已提交”。"""

    def settle(self, fill, intent, due_by_short, settled=None):
        from src.broker_adapter import OrderFill
        from src.daemon import takeprofit

        settled = set() if settled is None else settled
        with patch.object(takeprofit, "_confirm_fill", return_value=OrderFill(order_id="635004546", **fill)) as confirm, \
                patch.object(takeprofit, "_exit_intent_by_broker_order_id", return_value=intent), \
                patch.object(takeprofit, "_apply_known_exit_fill", return_value=fill.get("filled_qty", 0)) as apply, \
                patch.object(takeprofit, "_resolve_exit_intent_by_broker_order_id") as resolve:
            takeprofit._settle_manual_cancelled_takeprofit(
                {"300977": [{"order_id": "635004546", "ordered_qty": 6000}]}, settled, due_by_short,
                {}, Mock(), "20261216")
        return confirm, apply, resolve, settled

    def test_cancelled_without_fill_is_confirmed_and_closed_once(self):
        pos = {"order_id": "635004878", "ts_code": "300977.SZ", "shares": 6000}
        confirm, apply, resolve, settled = self.settle(
            {"status_code": 54, "is_terminal": True}, {"local_order_id": "635004878"}, {"300977": [pos]})
        confirm.assert_called_once()
        self.assertEqual(confirm.call_args.args[1:3], ("635004546", 6000))
        apply.assert_not_called()
        resolve.assert_called_once_with("635004546", filled_qty=0, terminal_known=True)
        self.assertEqual(settled, {"635004546"})
        confirm, _, resolve, _ = self.settle({"status_code": 54, "is_terminal": True}, None, {}, settled)
        confirm.assert_not_called()                                           # 当天已结案，不再查
        resolve.assert_not_called()

    def test_partial_fill_before_manual_cancel_is_written_to_the_matching_lot(self):
        pos = {"order_id": "635004878", "ts_code": "300977.SZ", "shares": 6000}
        _, apply, resolve, _ = self.settle(
            {"status_code": 53, "is_terminal": True, "filled_qty": 1000, "avg_price": 23.6},
            {"local_order_id": "635004878"}, {"300977": [pos]})
        apply.assert_called_once()
        self.assertEqual(apply.call_args.kwargs["filled_qty"], 1000)
        self.assertEqual(apply.call_args.kwargs["fill_price"], 23.6)
        resolve.assert_called_once_with("635004546", filled_qty=1000, terminal_known=True)

    def test_not_terminal_yet_is_retried_next_round(self):
        confirm, apply, resolve, settled = self.settle({"status_code": 50}, None, {})
        confirm.assert_called_once()
        resolve.assert_not_called()
        self.assertEqual(settled, set())


class QuarantineMessageTests(unittest.TestCase):
    """隔离推送：卖单不挡任何买入，不能再写“所在策略核实前不再买入”。"""

    def push_text(self, sides):
        from src.daemon import qmt
        from src.trade_recovery import RecoveryOutcome

        intents = {"i%d" % n: {"intent_id": "i%d" % n, "status": "RECOVERY_REQUIRED", "side": side,
                                "strategy_leg": "A", "ts_code": "300977.SZ"} for n, side in enumerate(sides)}
        store = Mock()
        store.get_intent.side_effect = lambda intent_id: intents.get(intent_id)
        outcome = RecoveryOutcome(status="BLOCKED", recovery_id="r", snapshot_sha256="", recoverable_count=len(sides),
                                  recovered_count=0, active_count=0, unresolved_count=len(sides),
                                  unresolved=tuple({"intent_id": key, "ts_code": "300977.SZ", "reason": "x"}
                                                   for key in intents))
        with patch.object(qmt, "_trade_intent_store", return_value=store), \
                patch.object(qmt, "write_broker_health"), \
                patch.object(qmt, "_notify_once_per") as once:
            qmt._quarantine_unresolved_intents(outcome)
        return once.call_args.args[3]

    def test_sell_only_says_it_does_not_affect_buying(self):
        text = self.push_text(["SELL", "SELL"])
        self.assertIn("都是卖单，不影响任何开仓和买入", text)
        self.assertNotIn("不再买入", text)

    def test_buy_still_blocks_its_own_fund_family(self):
        text = self.push_text(["BUY", "SELL"])
        self.assertIn("买单所在资金族（ACE/M/L）核实前不再买入", text)
        self.assertIn("卖单不影响任何开仓", text)


if __name__ == "__main__":
    unittest.main()
