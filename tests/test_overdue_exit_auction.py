"""逾期平仓单（昨天没卖掉的票）在集合竞价里挂出后的处理（2026-12-24）。

以前：09:20挂出后占着卖出锁原地等到09:25:30，当天A/C、L、M的竞价买单全被挡住；09:23复查拿着旧持仓再卖一次，
误推“平仓股数异常”“平仓股份仍被冻结”并打电话。现在：挂出就返回，09:26集中核对，之后每分钟确认；
自己的平仓单已经覆盖全部余仓时不重复报单、不误报；止盈单没撤掉、人工卖单占用时告警照旧。
"""
from __future__ import annotations

import copy
import datetime
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from scripts import trading_daemon as td
from src.broker_adapter import OrderFill, QuoteSnapshot
from tests.daemon_testing import patch_daemon

CODE = "301268.SZ"
SHARES = 3_600


class _Clock:
    def __init__(self, hms: str) -> None:
        self.set(hms)

    def set(self, hms: str) -> None:
        hour, minute, second = (int(v) for v in hms.split(":"))
        self.now = datetime.datetime(2026, 12, 25, hour, minute, second, tzinfo=td.BEIJING_TZ)

    def sleep(self, seconds: float) -> None:
        self.now += datetime.timedelta(seconds=float(seconds))

    def monotonic(self) -> float:
        return self.now.timestamp()


class _Broker:
    """按委托状态冻结、释放股份的模拟券商。"""

    def __init__(self, volume: int = SHARES) -> None:
        self.volume = volume
        self.orders: list[dict] = []

    def add_order(self, remark: str, quantity: int, *, status: int = 50, traded: int = 0, order_type: int = 24) -> str:
        order_id = f"B{len(self.orders) + 1}"
        self.orders.append({"order_id": order_id, "stock_code": CODE, "order_type": order_type, "order_status": status,
                            "order_volume": quantity, "traded_volume": traded, "price": 9.6, "order_remark": remark})
        return order_id

    def fill(self, order_id: str, quantity: int | None = None) -> None:
        order = next(o for o in self.orders if o["order_id"] == order_id)
        quantity = order["order_volume"] - order["traded_volume"] if quantity is None else quantity
        order["traded_volume"] += quantity
        order["order_status"] = 56 if order["traded_volume"] >= order["order_volume"] else 55
        self.volume -= quantity

    def query_positions(self) -> list[dict]:
        frozen = sum(o["order_volume"] - o["traded_volume"] for o in self.orders
                     if o["order_status"] in {48, 49, 50, 51, 52, 55} and o["order_type"] == 24)
        return [{"stock_code": CODE, "volume": self.volume, "can_use_volume": max(self.volume - frozen, 0)}] \
            if self.volume > 0 else []

    def query_orders(self) -> list[dict]:
        return copy.deepcopy(self.orders)

    def get_full_tick(self, codes: list[str]) -> dict[str, QuoteSnapshot]:
        return {code: QuoteSnapshot(ts_code=code, broker_code=code, last_price=11.9, pre_close=12.0,
                                    lower_limit=9.6, upper_limit=14.4) for code in codes}

    def place_order(self, request) -> SimpleNamespace:
        return SimpleNamespace(accepted=True, order_id=self.add_order(request.remark, request.quantity), message="")

    def get_order_fill(self, order_id: str) -> OrderFill:
        order = next(o for o in self.orders if o["order_id"] == order_id)
        done = order["order_status"] in {53, 54, 56, 57}
        return OrderFill(order_id=order_id, status_code=order["order_status"], status_text=str(order["order_status"]),
                         filled_qty=order["traded_volume"], avg_price=11.88 if order["traded_volume"] else 0.0,
                         is_terminal=done, is_filled=order["order_status"] == 56)


class OverdueExitAuctionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = _Clock("09:20:05")
        self.broker = _Broker()
        self.positions = [{"order_id": "LOCAL-1", "ts_code": CODE, "name": "铭利达", "shares": SHARES, "strategy_leg": "A",
                           "status": "open", "buy_date": "20261222", "planned_exit_date": "20261224"}]
        self.exit_state = {"batches": {}, "intents": []}
        self.pushes: list[tuple] = []
        gateway = SimpleNamespace(assert_real_order_allowed=lambda *_a, **_k: None)
        config = {"live_trade": {"allow_sell": True}, "broker": {"enabled": True},
                  "broker_adapter_enabled": True, "qmt_enabled": True}

        def save_positions(rows) -> None:
            self.positions = copy.deepcopy(rows)

        def save_state(state) -> None:
            self.exit_state = copy.deepcopy(state)

        patches = [
            patch_daemon("now_beijing", lambda: self.clock.now),
            patch_daemon("today_beijing", lambda: self.clock.now.date()),
            patch_daemon("is_trade_day", lambda _d: True),
            patch_daemon("load_positions", lambda: copy.deepcopy(self.positions)),
            patch_daemon("save_positions", save_positions),
            patch_daemon("_load_exit_execution_state", lambda: copy.deepcopy(self.exit_state)),
            patch_daemon("_save_exit_execution_state", save_state),
            patch_daemon("_exit_account_fingerprint", lambda: "FP"),
            patch_daemon("load_json_config", lambda _p: config),
            patch_daemon("_qmt_get", lambda _cfg: self.broker),
            patch_daemon("_watchdog_pending", []),
            patch_daemon("_exit_queued_alerted", set()),
            patch_daemon("_exit_safety_alerted", set()),
            patch_daemon("_maybe_resume_pipeline_after_trade"),
            patch_daemon("_notify", lambda event, title, body="", **kw: self.pushes.append((title, body, kw))),
            patch("src.live_order_gateway.LiveOrderGateway", return_value=gateway),
            patch.object(td.time, "sleep", self.clock.sleep),
            patch.object(td.time, "monotonic", self.clock.monotonic),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def _pending_ids(self) -> list[str]:
        return [oid for _pos, orders in td._watchdog_pending for oid, _qty in orders]

    def test_auction_order_returns_at_once_and_frees_the_sell_lock(self) -> None:
        with patch_daemon("_confirm_fill") as confirm:
            td.check_and_close_positions()
        confirm.assert_not_called()
        self.assertLess(self.clock.now.time(), datetime.time(9, 20, 30))
        self.assertEqual([(o["order_volume"], o["order_status"]) for o in self.broker.orders], [(SHARES, 50)])
        self.assertEqual(self._pending_ids(), ["B1"])
        self.assertEqual(self.pushes, [])
        acquired: list[bool] = []

        def try_lock() -> None:
            got = td._exit_sell_lock.acquire(blocking=False)
            acquired.append(got)
            if got:
                td._exit_sell_lock.release()

        worker = threading.Thread(target=try_lock)
        worker.start()
        worker.join(5)
        self.assertEqual(acquired, [True])

    def test_later_checks_neither_resubmit_nor_raise_false_alarm(self) -> None:
        td.check_and_close_positions()
        for hms in ("09:20:20", "09:23:00"):
            self.clock.set(hms)
            td.check_and_close_positions()
        self.assertEqual(len(self.broker.orders), 1)
        self.assertEqual(self.pushes, [])
        self.assertEqual(self._pending_ids(), ["B1"])

    def test_filled_in_auction_is_booked_at_0926_with_broker_price(self) -> None:
        td.check_and_close_positions()
        self.broker.fill("B1")
        self.clock.set("09:26:00")
        self.assertEqual(td.confirm_auction_exit_orders({}), SHARES)
        row = self.positions[0]
        self.assertEqual((row["status"], row["shares"], row["sell_date"]), ("closed", 0, "20261225"))
        self.assertAlmostEqual(row["sell_price"], 11.88)
        self.assertEqual([p[0] for p in self.pushes], ["✅ 平仓成交已确认"])
        self.assertEqual(self._pending_ids(), [])

    def test_unfilled_after_auction_alerts_once_then_intraday_fill_is_booked(self) -> None:
        td.check_and_close_positions()
        self.clock.set("09:26:00")
        self.assertEqual(td.confirm_auction_exit_orders({}), 0)
        self.assertLess(self.clock.now.time(), datetime.time(9, 26, 30))
        self.assertEqual([p[0] for p in self.pushes], ["❌ 平仓未成交"])
        self.assertTrue(self.pushes[0][2].get("call"))
        self.clock.set("09:30:00")
        td.check_and_close_positions()   # 09:30复查：单还在排队，不重复报单、不再推送
        self.assertEqual((len(self.broker.orders), len(self.pushes)), (1, 1))
        self.broker.fill("B1")
        self.clock.set("10:05:00")

        class _Stop(BaseException):
            pass

        slept: list[float] = []

        def stop(seconds: float) -> None:
            slept.append(seconds)
            raise _Stop()

        with patch.object(td.time, "sleep", stop), self.assertRaises(_Stop):
            td._close_position_watchdog()
        self.assertEqual(slept, [60])
        self.assertEqual(self.positions[0]["status"], "closed")
        self.assertEqual(self.pushes[-1][0], "✅ 平仓成交已确认")

    def test_watchdog_wakes_up_by_0927(self) -> None:
        class _Stop(BaseException):
            pass

        slept: list[float] = []

        def stop(seconds: float) -> None:
            slept.append(seconds)
            raise _Stop()

        self.clock.set("09:10:00")
        with patch.object(td.time, "sleep", stop), self.assertRaises(_Stop):
            td._close_position_watchdog()
        self.assertEqual(slept, [17 * 60])

    def test_restart_after_fill_books_it_instead_of_quantity_alarm(self) -> None:
        td.check_and_close_positions()
        self.broker.fill("B1")
        td._watchdog_pending.clear()   # 09:25成交后重启，内存里的待确认列表没了
        self.clock.set("09:25:40")
        td.check_and_close_positions()
        self.assertEqual(self.pushes, [])
        self.assertEqual(self._pending_ids(), ["B1"])
        self.clock.set("09:26:00")
        td.confirm_auction_exit_orders({})
        self.assertEqual(self.positions[0]["status"], "closed")

    def test_partial_fill_in_auction_keeps_the_rest_tracked(self) -> None:
        td.check_and_close_positions()
        self.broker.fill("B1", 1_000)
        self.clock.set("09:26:00")
        self.assertEqual(td.confirm_auction_exit_orders({}), 1_000)
        self.assertEqual((self.positions[0]["status"], self.positions[0]["shares"]), ("open", 2_600))
        self.assertIn("2600股", self.pushes[-1][1])
        self.clock.set("09:30:00")
        td.check_and_close_positions()
        self.assertEqual(len(self.broker.orders), 1)

    def test_position_closed_while_waiting_for_the_lock_is_not_sold_again(self) -> None:
        stale = copy.deepcopy(self.positions[0])
        self.positions[0].update(status="closed", shares=0)
        self.broker.volume = 0
        td._do_sell(stale, qmt_enabled=True)
        self.assertEqual((self.broker.orders, self.pushes), ([], []))

    def test_partly_sold_while_waiting_only_sells_the_rest(self) -> None:
        stale = copy.deepcopy(self.positions[0])
        self.positions[0]["shares"] = self.broker.volume = 1_600
        td._do_sell(stale, qmt_enabled=True)
        self.assertEqual([o["order_volume"] for o in self.broker.orders], [1_600])

    def test_frozen_by_other_sell_order_still_alarms(self) -> None:
        self.broker.add_order("手工卖出", SHARES)
        self.clock.set("09:23:00")
        td.check_and_close_positions()
        self.assertEqual([p[0] for p in self.pushes], ["❌ 平仓股份仍被冻结"])
        self.assertTrue(self.pushes[0][2].get("call"))

    def test_own_order_covering_only_part_still_alarms(self) -> None:
        self.broker.add_order("ABC平仓-集合竞价跌停限价-20261225-1/1", 1_000)
        self.broker.add_order("手工卖出", 2_600)
        self.clock.set("09:23:00")
        td.check_and_close_positions()
        self.assertEqual([p[0] for p in self.pushes], ["❌ 平仓股份仍被冻结"])

    def test_missing_at_broker_without_own_fill_still_alarms(self) -> None:
        self.broker.volume = 0
        td.check_and_close_positions()
        self.assertEqual([p[0] for p in self.pushes], ["❌ ABC平仓股数异常"])
        self.assertEqual(self.positions[0]["status"], "open")

    def test_position_sync_job_confirms_exits_before_missing_check(self) -> None:
        td.check_and_close_positions()
        self.broker.fill("B1")
        self.clock.set("09:26:00")
        seen: list[str] = []
        with patch_daemon("confirm_pending_premarket_buys", lambda **_k: seen.append("buys")), \
                patch_daemon("_qmt_query_account_positions", lambda _a: (None, [])), \
                patch_daemon("reconcile_missing_local_positions",
                             lambda *_a, **_k: seen.append(self.positions[0]["status"]) or 0), \
                patch("src.combined_live_engine.CombinedLiveEngine") as engine:
            td.job_premarket_position_sync()
        self.assertEqual(seen, ["buys", "closed"])
        engine.return_value.write_plan.assert_called_once()


if __name__ == "__main__":
    unittest.main()
