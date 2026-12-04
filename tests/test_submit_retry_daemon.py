"""下单失败重试规则在守护进程这一侧的配合（2026-12-03，用户定的新架构）。

执行通道本身的重试、核实、放弃见 tests/test_submit_retry.py；这里测：
- 交易时段截止时间、撤单时段（src/market_rules.py）；
- 请求没发到QMT引擎的标记、提交标记（qmt_inner/protocol.py、src/qmt_inner_adapter.py）；
- 意图库：系统补记的标记不算幂等差异，只有“认定没送达”的取消单能改回待核实；
- 午后平仓单不越过14:56:20收盘交接；重启留下的PREPARED退出意图在通道无待核实卖单时释放；
- 推送文案按买卖区分；晚到的买单撤掉没成交的部分、成交的计入持仓，晚到的卖单不撤。
"""
from __future__ import annotations

import datetime as dt
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.daemon_testing import patch_daemon  # noqa: F401  确保守护进程已加载
from tests.test_submit_retry import FakeClock, ScriptedBroker, request

from qmt_inner.protocol import mark_not_sent, submission_tag
from src.broker_adapter import OrderFill
from src.broker_execution_service import IntentBrokerExecutionService
from src.daemon import qmt as daemon_qmt
from src.daemon import sell as daemon_sell
from src.market_rules import order_cancel_allowed, order_submit_deadline
from src.qmt_inner_adapter import QMTInnerBrokerAdapter
from src.trade_intent_store import (
    STATUS_CANCELLED,
    STATUS_FILLED,
    STATUS_RECOVERY_REQUIRED,
    STATUS_SUBMITTED,
    TradeIntentSpec,
    TradeIntentStore,
)

BJ = dt.timezone(dt.timedelta(hours=8))


def at(hh: int, mm: int, ss: int = 0) -> dt.datetime:
    return dt.datetime(2026, 12, 7, hh, mm, ss, tzinfo=BJ)


class MarketRuleTests(unittest.TestCase):
    def test_submit_deadline_by_session(self) -> None:
        self.assertEqual(order_submit_deadline(at(9, 20, 2)), at(9, 24, 50))
        self.assertIsNone(order_submit_deadline(at(9, 24, 50)))
        self.assertIsNone(order_submit_deadline(at(9, 25)))
        self.assertIsNone(order_submit_deadline(at(9, 26)))
        self.assertIsNone(order_submit_deadline(at(9, 29, 59)))
        self.assertEqual(order_submit_deadline(at(9, 30)), at(11, 29, 50))
        self.assertEqual(order_submit_deadline(at(10, 0)), at(11, 29, 50))
        self.assertIsNone(order_submit_deadline(at(12, 0)))
        self.assertEqual(order_submit_deadline(at(14, 55)), at(14, 59, 50))
        self.assertIsNone(order_submit_deadline(at(14, 59, 55)))  # 离窗口结束不到10秒
        self.assertIsNone(order_submit_deadline(at(15, 1)))

    def test_cancel_allowed_by_session(self) -> None:
        allowed = [at(9, 16), at(9, 45), at(13, 30), at(14, 56, 30)]
        blocked = [at(9, 21), at(9, 27), at(12, 0), at(14, 58), at(15, 5)]
        self.assertTrue(all(order_cancel_allowed(item) for item in allowed))
        self.assertFalse(any(order_cancel_allowed(item) for item in blocked))


class ProtocolTests(unittest.TestCase):
    def test_mark_not_sent_keeps_exception_type(self) -> None:
        exc = RuntimeError("QMT inner bridge heartbeat is stale")
        self.assertIs(mark_not_sent(exc), exc)
        self.assertTrue(exc.not_sent)

    def test_submission_tag_is_stable_and_shared(self) -> None:
        tag = submission_tag("ACC", "INTENT-1")
        self.assertEqual(tag, submission_tag("ACC", "INTENT-1"))
        self.assertNotEqual(tag, submission_tag("ACC", "INTENT-2"))
        self.assertTrue(tag.startswith("AS"))
        self.assertEqual(len(tag), 30)
        adapter = SimpleNamespace(config=SimpleNamespace(account_id="ACC"))
        self.assertEqual(QMTInnerBrokerAdapter.order_tag(adapter, "INTENT-1"), tag)


def make_spec(key: str, *, side: str = "BUY", leg: str = "L", code: str = "920092.BJ",
              metadata: dict | None = None) -> TradeIntentSpec:
    return TradeIntentSpec(
        idempotency_key=key, account_fingerprint="acct", strategy_leg=leg, side=side, ts_code=code,
        business_date="20261207", purpose="OPEN" if side == "BUY" else "CLOSE", source_key=key,
        target_qty=300, limit_price=12.34, metadata=dict(metadata or {"name": "测试股"}),
    )


def to_status(store: TradeIntentStore, intent_id: str, final: str, **kwargs) -> dict:
    for status in ("VALIDATED", "PREPARED", "SUBMITTING"):
        store.transition_intent(intent_id, status)
    return store.transition_intent(intent_id, final, **kwargs)


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = TradeIntentStore(Path(tmp.name) / "events.sqlite3")

    def test_annotation_keys_do_not_break_idempotency(self) -> None:
        row = self.store.create_intent(make_spec("K1"))
        self.store.transition_intent(row["intent_id"], "VALIDATED",
                                     metadata_patch={"caller_gave_up": True, "position_projected_qty": 300})
        again = self.store.create_intent(make_spec("K1"))
        self.assertEqual(again["intent_id"], row["intent_id"])
        with self.assertRaises(ValueError):
            self.store.create_intent(make_spec("K1", metadata={"name": "别的"}))

    def test_reopen_only_undelivered_cancellation(self) -> None:
        row = self.store.create_intent(make_spec("K2"))
        to_status(self.store, row["intent_id"], STATUS_RECOVERY_REQUIRED)
        self.store.transition_intent(row["intent_id"], STATUS_CANCELLED, error_code="SUBMIT_NOT_DELIVERED")
        with self.assertRaises(Exception):
            self.store.reopen_undelivered_intent(row["intent_id"], error_code="OTHER", reason="x")
        reopened = self.store.reopen_undelivered_intent(row["intent_id"], error_code="SUBMIT_NOT_DELIVERED",
                                                        reason="晚到")
        self.assertEqual(reopened["status"], STATUS_RECOVERY_REQUIRED)
        self.assertTrue(reopened["metadata"]["late_arrival"])
        other = self.store.create_intent(make_spec("K3"))
        to_status(self.store, other["intent_id"], STATUS_SUBMITTED, broker_order_id="OID9")
        self.store.transition_intent(other["intent_id"], STATUS_CANCELLED, error_code="SUBMIT_NOT_DELIVERED")
        with self.assertRaises(Exception):  # 有单号的取消单不是“没送达”
            self.store.reopen_undelivered_intent(other["intent_id"], error_code="SUBMIT_NOT_DELIVERED", reason="x")


class ExitDeadlineTests(unittest.TestCase):
    def test_afternoon_exit_orders_stop_before_close_handoff(self) -> None:
        self.assertEqual(daemon_sell._exit_submit_deadline(dt.time(13, 30)), "14:56:10")
        self.assertEqual(daemon_sell._exit_submit_deadline(dt.time(14, 56, 19)), "14:56:10")
        self.assertEqual(daemon_sell._exit_submit_deadline(dt.time(10, 0)), "")
        self.assertEqual(daemon_sell._exit_submit_deadline(dt.time(14, 57, 5)), "")

    def test_place_exit_order_passes_deadline(self) -> None:
        seen = []
        adapter = SimpleNamespace(place_order=lambda req: seen.append(req) or SimpleNamespace(accepted=True, order_id="O1"))
        req = SimpleNamespace(purpose="CLOSE", source_key="", submit_deadline="")
        with mock.patch.object(daemon_sell, "_exit_order_submission_block_reason", return_value=""), \
                mock.patch.object(daemon_sell, "_prepare_exit_order_intent", return_value="TOKEN"), \
                mock.patch.object(daemon_sell, "_update_exit_order_intent"), \
                mock.patch.object(daemon_sell, "replace", side_effect=lambda r, **kw: SimpleNamespace(**{**vars(r), **kw})), \
                mock.patch.object(daemon_sell, "now_beijing", return_value=at(14, 0)):
            daemon_sell._place_exit_order_with_intent(adapter, req, phase="测试")
        self.assertEqual((seen[0].submit_deadline, seen[0].source_key), ("14:56:10", "TOKEN"))


class OrphanPreparedExitTests(unittest.TestCase):
    def state(self, created_at: str) -> dict:
        return {"version": 1, "batches": {}, "intents": [{
            "token": "PREPARED-1", "trade_date": "20261207", "ts_code": "002800.SZ",
            "account_fingerprint": "FP", "quantity": 1000, "status": "PREPARED", "broker_order_id": "",
            "terminal_known": False, "remark": "ABC平仓-x", "created_at": created_at}]}

    def commitments(self, state: dict, now: dt.datetime, unified_rows: list[dict]) -> tuple:
        store = SimpleNamespace(list_active_intents=lambda **_kw: unified_rows)
        updates = []
        with mock.patch.object(daemon_sell, "_load_exit_execution_state", return_value=state), \
                mock.patch.object(daemon_sell, "_exit_account_fingerprint", return_value="FP"), \
                mock.patch.object(daemon_sell, "now_beijing", return_value=now), \
                mock.patch.object(daemon_sell, "_update_exit_order_intent",
                                  side_effect=lambda token, **kw: updates.append((token, kw))), \
                mock.patch("src.daemon.state._trade_intent_store", return_value=store):
            result = daemon_sell._exit_commitments_by_code("002800.SZ", trade_date="20261207", orders=[])
        return result, updates

    def test_old_orphan_released_when_channel_has_nothing_pending(self) -> None:
        result, updates = self.commitments(self.state(at(14, 50).isoformat()), at(14, 57), [])
        self.assertEqual(result, (0, 0, 0))
        self.assertEqual(updates, [("PREPARED-1", {"status": "REJECTED", "terminal_known": True})])

    def test_young_prepared_still_reserved(self) -> None:
        result, updates = self.commitments(self.state(at(14, 55).isoformat()), at(14, 57), [])
        self.assertEqual(result, (0, 0, 1000))
        self.assertEqual(updates, [])

    def test_pending_unified_sell_keeps_reservation(self) -> None:
        pending = [{"business_date": "20261207", "ts_code": "002800.SZ", "status": STATUS_RECOVERY_REQUIRED,
                    "broker_order_id": ""}]
        result, updates = self.commitments(self.state(at(14, 0).isoformat()), at(14, 57), pending)
        self.assertEqual(result, (0, 0, 1000))
        self.assertEqual(updates, [])

    def test_unreadable_channel_keeps_reservation(self) -> None:
        state = self.state(at(14, 0).isoformat())
        with mock.patch.object(daemon_sell, "_load_exit_execution_state", return_value=state), \
                mock.patch.object(daemon_sell, "_exit_account_fingerprint", return_value="FP"), \
                mock.patch.object(daemon_sell, "now_beijing", return_value=at(14, 57)), \
                mock.patch("src.daemon.state._trade_intent_store", side_effect=OSError("db locked")):
            result = daemon_sell._exit_commitments_by_code("002800.SZ", trade_date="20261207", orders=[])
        self.assertEqual(result, (0, 0, 1000))


class SubmitEventTextTests(unittest.TestCase):
    def notify(self, event: str, side: str) -> tuple[str, str]:
        sent = []
        with mock.patch.object(daemon_qmt, "_notify_once_per",
                               side_effect=lambda key, gap, title, body, **kw: sent.append((key, title, body))):
            daemon_qmt._on_submit_event(event, {"strategy_leg": "A", "ts_code": "002800.SZ", "name": "x",
                                                "side": side, "quantity": 1000, "reason": "尝试3次未成功",
                                                "deadline": "14:56:10"})
        (key, title, body), = sent
        self.assertIn(event, key)
        return title, body

    def test_sell_give_up_says_watchdog_retries(self) -> None:
        title, body = self.notify("gave_up", "SELL")
        self.assertIn("稍后补挂", title)
        self.assertIn("明天开盘接着卖", body)
        self.assertNotIn("今日取消", title + body)

    def test_buy_give_up_cancels_for_today(self) -> None:
        title, body = self.notify("gave_up", "BUY")
        self.assertIn("今日取消", title)

    def test_unknown_texts_by_side(self) -> None:
        self.assertIn("同策略不再买入", self.notify("unknown", "BUY")[1])
        self.assertIn("不会重复卖", self.notify("unknown", "SELL")[1])


class LateIntentHandlingTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = TradeIntentStore(Path(tmp.name) / "events.sqlite3")
        self.cancelled: list[str] = []
        self.projected: list[set] = []

    def late(self, key: str, *, side: str, status: str, oid: str, filled: int = 0) -> str:
        row = self.store.create_intent(make_spec(key, side=side))
        to_status(self.store, row["intent_id"], STATUS_RECOVERY_REQUIRED)
        kwargs = {"broker_order_id": oid, "metadata_patch": {"caller_gave_up": True}}
        if filled:
            kwargs["filled_qty"] = filled
            kwargs["filled_amount"] = filled * 12.3
        self.store.transition_intent(row["intent_id"], status, **kwargs)
        return row["intent_id"]

    def run_handler(self, now: dt.datetime) -> None:
        proxy = SimpleNamespace(
            get_order_fill=lambda oid: OrderFill(order_id=oid),
            cancel_order=lambda oid: self.cancelled.append(oid) or True,
        )

        def project(_positions, *, only_intent_ids=None, execution_channel=""):
            self.projected.append(set(only_intent_ids or ()))
            return len(only_intent_ids or ())

        with mock.patch.object(daemon_qmt, "_trade_intent_store", return_value=self.store), \
                mock.patch.object(daemon_qmt, "_exit_account_fingerprint", return_value="acct"), \
                mock.patch.object(daemon_qmt, "today_beijing", return_value=now.date()), \
                mock.patch.object(daemon_qmt, "now_beijing", return_value=now), \
                mock.patch.object(daemon_qmt, "_qmt_get", return_value=proxy), \
                mock.patch.object(daemon_qmt, "_qmt_query_account_positions", return_value=(None, [])), \
                mock.patch.object(daemon_qmt, "_project_recovered_buy_intents", side_effect=project), \
                mock.patch.object(daemon_qmt, "_notify"):
            daemon_qmt._handle_late_intents({})

    def test_open_late_buy_is_cancelled_but_late_sell_is_kept(self) -> None:
        self.late("BUY-LATE", side="BUY", status=STATUS_SUBMITTED, oid="OID-B")
        self.late("SELL-LATE", side="SELL", status=STATUS_SUBMITTED, oid="OID-S")
        self.run_handler(at(10, 0))
        self.assertEqual(self.cancelled, ["OID-B"])
        self.assertEqual(self.projected, [])

    def test_filled_late_buy_is_projected_into_positions(self) -> None:
        intent_id = self.late("BUY-FILLED", side="BUY", status=STATUS_FILLED, oid="OID-F", filled=300)
        self.run_handler(at(10, 0))
        self.assertEqual(self.cancelled, [])
        self.assertEqual(self.projected, [{intent_id}])

    def test_no_cancel_when_exchange_forbids(self) -> None:
        self.late("BUY-AUCTION", side="BUY", status=STATUS_SUBMITTED, oid="OID-A")
        self.run_handler(at(9, 22))  # 09:20~09:25 交易所不接受撤单
        self.assertEqual(self.cancelled, [])


class TakeprofitPlacementTests(unittest.TestCase):
    """09:20止盈预挂碰上别的单在等券商恢复（占着QMT锁）：拿不到锁就是没发出，不能留成“状态未知”挡住收盘平仓。"""

    def handle(self, polite, place_tries: dict, now: dt.datetime):
        from src.broker_adapter import OrderRequest
        from src.daemon import takeprofit

        updates = []
        pos = {"ts_code": "002800.SZ", "shares": 1000, "name": "x", "order_id": "LOCAL1",
               "strategy_leg": "A", "signal_date": "20261203", "planned_exit_date": "20261207"}
        with mock.patch.object(takeprofit, "_safe_new_exit_order_quantity", return_value=1000),                 mock.patch.object(takeprofit, "_normalize_exit_slice_quantity", side_effect=lambda _c, qty, _s: qty),                 mock.patch.object(takeprofit, "_exit_order_submission_block_reason", return_value=""),                 mock.patch.object(takeprofit, "_prepare_exit_order_intent", return_value="TOK"),                 mock.patch.object(takeprofit, "_update_exit_order_intent",
                                  side_effect=lambda token, **kw: updates.append((token, kw))),                 mock.patch.object(takeprofit, "now_beijing", return_value=now),                 mock.patch.object(takeprofit, "_notify"):
            takeprofit._takeprofit_handle_position(
                False, set(), 5, polite, place_tries, {}, set(), True, 0.01, OrderRequest, pos, {}, mock.Mock(),
                lambda item: dict(item), "20261207", int, lambda *_a: "", lambda d, keys, default: next(
                    (d[k] for k in keys if k in d), default), "盘中止盈", {})
        return updates

    def polite(self, calls: list, *, place_called: bool, place_result=None):
        def run(fn, args=(), lock_timeout=3.0, call_timeout=8.0, outcome=None):
            calls.append((fn, args, lock_timeout, call_timeout))
            if fn == "get_full_tick":
                return {"002800.SZ": SimpleNamespace(pre_close=10.0, upper_limit=11.0)}
            if fn in ("query_positions", "query_orders"):
                return []
            if fn == "place_order":
                if outcome is not None:
                    outcome["called"] = place_called
                return place_result
            raise AssertionError(fn)
        return run

    def test_lock_not_acquired_marks_rejected(self) -> None:
        calls: list = []
        updates = self.handle(self.polite(calls, place_called=False), {}, at(9, 20, 5))
        self.assertEqual(updates, [("TOK", {"status": "REJECTED", "terminal_known": True})])
        place = [item for item in calls if item[0] == "place_order"][0]
        self.assertGreaterEqual(place[3], 300)  # 调用时限盖住执行通道最长占用
        self.assertEqual(place[1][0].submit_deadline, "")  # 09:20 按交易时段（09:24:50）截止

    def test_afternoon_deadline_and_round_key(self) -> None:
        calls: list = []
        result = SimpleNamespace(accepted=False, order_id="", message="SUBMIT_GAVE_UP: x")
        self.handle(self.polite(calls, place_called=True, place_result=result), {"002800": 1}, at(13, 30))
        request = [item for item in calls if item[0] == "place_order"][0][1][0]
        self.assertEqual(request.submit_deadline, "14:44:50")
        self.assertTrue(request.source_key.endswith("|第2轮"))


class GateAndReconcileNoticeTests(unittest.TestCase):
    def test_quarantine_marks_intent_and_notifies_once(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = TradeIntentStore(Path(tmp.name) / "events.sqlite3")
        row = store.create_intent(make_spec("Q1"))
        to_status(store, row["intent_id"], STATUS_RECOVERY_REQUIRED)
        outcome = SimpleNamespace(unresolved=[{"intent_id": row["intent_id"], "ts_code": "920092.BJ", "reason": "查不到"}])
        with mock.patch.object(daemon_qmt, "_trade_intent_store", return_value=store), \
                mock.patch.object(daemon_qmt, "write_broker_health") as health, \
                mock.patch.object(daemon_qmt, "_notify_once_per") as notify:
            daemon_qmt._quarantine_unresolved_intents(outcome)
        current = store.get_intent(row["intent_id"])
        self.assertEqual(current["status"], STATUS_RECOVERY_REQUIRED)
        self.assertTrue(current["metadata"]["caller_gave_up"])
        self.assertEqual(health.call_args[0][0], "trade_recovery_quarantined")
        self.assertIn("其余交易照常", notify.call_args[0][2])

    def test_background_notices_by_side(self) -> None:
        report = {
            "resolved": [],
            "not_delivered": [{"side": "BUY", "strategy_leg": "L", "ts_code": "920092.BJ", "target_qty": 300},
                              {"side": "SELL", "strategy_leg": "A", "ts_code": "002800.SZ", "target_qty": 1000}],
            "late": [{"side": "SELL", "strategy_leg": "A", "ts_code": "002800.SZ", "target_qty": 1000,
                      "broker_order_id": "O1", "status": STATUS_SUBMITTED}],
            "pending": [],
        }
        proxy = SimpleNamespace(reconcile_unknown_intents=lambda: report)
        config = {"broker_adapter_enabled": True, "qmt_enabled": True, "broker": {"enabled": True}}
        with mock.patch.object(daemon_qmt, "load_json_config", return_value=config), \
                mock.patch.object(daemon_qmt, "_qmt_get", return_value=proxy), \
                mock.patch.object(daemon_qmt, "_handle_late_intents") as handle, \
                mock.patch.object(daemon_qmt, "_notify") as notify:
            daemon_qmt._reconcile_unknown_orders_once()
        bodies = [call.args[2] for call in notify.call_args_list]
        self.assertIn("同策略恢复正常买入", bodies[0])
        self.assertIn("看门狗按同样规则补挂", bodies[1])
        self.assertIn("卖单保留不撤", bodies[2])
        handle.assert_called_once()

    def test_next_day_background_releases_only_expired_buy_after_complete_online_snapshot(self) -> None:
        config = {"broker_adapter_enabled": True, "qmt_enabled": True, "broker": {"enabled": True}}
        with tempfile.TemporaryDirectory() as tmp:
            store = TradeIntentStore(Path(tmp) / "events.sqlite3")
            clock = FakeClock(9, 15)
            clock.now = clock.now.replace(day=8)
            broker = ScriptedBroker(clock, [])
            service = IntentBrokerExecutionService(
                intent_store=store, account_fingerprint_provider=lambda: "acct",
                business_date_provider=lambda: "20261208", default_timeout=5,
                now_provider=clock, sleep=clock.sleep,
            )
            self.addCleanup(service.shutdown)

            old_buy = store.create_intent(make_spec("UNKNOWN-BUY"))
            old_sell = store.create_intent(make_spec("UNKNOWN-SELL", side="SELL"))
            for row in (old_buy, old_sell):
                to_status(store, row["intent_id"], STATUS_RECOVERY_REQUIRED)
            proxy = service.proxy(lambda: broker)
            positions = []
            adapter = SimpleNamespace(
                reconcile_unknown_intents=proxy.reconcile_unknown_intents,
                query_positions=lambda: positions,
                query_orders=broker.query_orders,
                query_trades=lambda: [],
            )

            def check():
                return daemon_qmt._reconcile_unknown_orders_once()

            today = clock().date()
            with mock.patch.object(daemon_qmt, "load_json_config", return_value=config), \
                    mock.patch.object(daemon_qmt, "_qmt_get", return_value=adapter), \
                    mock.patch.object(daemon_qmt, "_trade_intent_store", return_value=store), \
                    mock.patch.object(daemon_qmt, "_exit_account_fingerprint", return_value="acct"), \
                    mock.patch.object(daemon_qmt, "today_beijing", return_value=today), \
                    mock.patch.object(daemon_qmt, "_handle_late_intents"), \
                    mock.patch.object(daemon_qmt, "_notify"), \
                    mock.patch.object(daemon_qmt, "_qmt_query_account_positions",
                                      side_effect=lambda _adapter: (broker.query_account(), positions)) as snapshot:
                broker.always_down = True
                self.assertNotIn("expired_cross_day", check())
                broker.always_down = False
                positions.append({"stock_code": "920092", "volume": 300})
                self.assertNotIn("expired_cross_day", check())
                positions.clear()
                adapter.query_trades = lambda: None
                self.assertNotIn("expired_cross_day", check())
                adapter.query_trades = lambda: [{
                    "order_id": "other", "stock_code": "920092.BJ", "traded_volume": 300,
                }]
                self.assertNotIn("expired_cross_day", check())
                adapter.query_trades = lambda: []
                order = {"order_id": "other", "stock_code": "920092.BJ", "order_status": 57}
                adapter.query_orders = mock.Mock(side_effect=[[order], []])
                self.assertNotIn("expired_cross_day", check())
                adapter.query_orders = broker.query_orders
                report = check()
                self.assertEqual([r["intent_id"] for r in report["expired_cross_day"]], [old_buy["intent_id"]])
                self.assertEqual([r["intent_id"] for r in report["pending"]], [old_sell["intent_id"]])
                self.assertEqual(store.get_intent(old_buy["intent_id"])["status"], STATUS_CANCELLED)
                self.assertEqual(store.get_intent(old_sell["intent_id"])["status"], STATUS_RECOVERY_REQUIRED)
                self.assertEqual(snapshot.call_count, 6)
                self.assertNotIn("expired_cross_day", check())
                self.assertEqual(snapshot.call_count, 6)
            clock.now = clock.now.replace(minute=20)
            new = replace(request(), ts_code="301313.SZ", broker_code="301313.SZ",
                          business_date="20261208", source_key="L_AUCTION|20261208|301313.SZ")
            self.assertTrue(proxy.place_order(new).accepted)
            self.assertEqual(len(broker.placed), 1)


if __name__ == "__main__":
    unittest.main()
