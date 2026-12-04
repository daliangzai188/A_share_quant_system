"""下单失败的重试规则（2026-12-03，用户定的）。

12-03 09:20 券商交易服务器掉线，L 竞价单发出后10秒没回应，旧逻辑按“结果未知”封锁执行通道、重启程序，
恢复门禁又整天阻断全部交易。用户的规则：
1. 账户状态正常才发单；掉线时在有效时间内等恢复再发；
2. 发出去没回应就算这一笔失败，重试，同一笔委托最多3次，3次都不行今天取消并推送；
3. 重试前看有效时间（09:20预挂到09:24:50，09:26开盘前预挂到09:29:50），过了就算还有次数也取消；
4. 一笔失败不能卡死整个程序，连接恢复后应该重新发送。
另外为了不重复下单：没回应的那一笔先到券商当日委托里核实，查到就按真实委托记账，券商在线、连续两次
查不到才认定没送达、换一笔新的再发；后台每30秒继续核实没核实完的，晚到的委托也能发现。
"""
from __future__ import annotations

import datetime as dt
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path

from qmt_inner.protocol import submission_tag
from src.broker_adapter import AccountSnapshot, OrderFill, OrderRequest, OrderResult
from src.broker_execution_service import (
    ERROR_LINK_DOWN,
    ERROR_NOT_DELIVERED,
    ERROR_REQUEST_NOT_SENT,
    IntentBrokerExecutionService,
)
from src.trade_intent_store import (
    STATUS_CANCELLED,
    STATUS_CANCEL_REQUESTED,
    STATUS_RECOVERY_REQUIRED,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
    TradeIntentStore,
)
from src.trade_recovery import TradeRecoveryCoordinator

BJ = dt.timezone(dt.timedelta(hours=8))
UNKNOWN = "QMT inner request timed out; result UNKNOWN; do not resubmit: submit"


class FakeClock:
    def __init__(self, hh: int, mm: int, ss: int = 0) -> None:
        self.now = dt.datetime(2026, 12, 7, hh, mm, ss, tzinfo=BJ)
        self.lock = threading.Lock()

    def __call__(self) -> dt.datetime:
        with self.lock:
            return self.now

    def sleep(self, seconds: float) -> None:
        with self.lock:
            self.now += dt.timedelta(seconds=seconds)


class ScriptedBroker:
    """按剧本回应下单；账户状态按时间给（status_until：这个时刻之前掉线）。"""

    def __init__(self, clock: FakeClock, script: list[str], *, down_until: dt.datetime | None = None,
                 always_down: bool = False) -> None:
        self.clock = clock
        self.script = list(script)
        self.down_until = down_until
        self.always_down = always_down
        self.placed: list[tuple[str, str]] = []
        self.orders: list[dict] = []
        self.cancelled: list[str] = []
        self.cancel_raises = False

    def online(self) -> bool:
        if self.always_down:
            return False
        return self.down_until is None or self.clock() >= self.down_until

    def query_account(self) -> AccountSnapshot:
        status = "登录成功" if self.online() else "登录失败"
        return AccountSnapshot(account_id="T", total_asset=1e6, raw={"m_strStatus": status, "m_dAvailable": 1e6})

    def query_orders(self) -> list[dict]:
        return [dict(item) for item in self.orders]

    def order_tag(self, intent_id: str) -> str:
        return submission_tag("T", intent_id)

    def _broker_order(self, intent_id: str, request: OrderRequest, *, with_intent: bool = True) -> dict:
        order = {"order_id": f"OID{len(self.orders) + 1}", "ts_code": request.ts_code, "side": request.side,
                 "order_volume": request.quantity, "traded_volume": 0, "order_status": 50,
                 "m_strRemark": submission_tag("T", intent_id),
                 "execution_intent_id": intent_id if with_intent else ""}
        self.orders.append(order)
        return order

    def place_order(self, request: OrderRequest) -> OrderResult:
        intent_id = request.metadata["_execution_intent_id"]
        self.placed.append((intent_id, request.source_key))
        action = self.script.pop(0) if self.script else "ok"
        if action == "ok":
            if not self.online():
                action = "link_down"
            else:
                order = self._broker_order(intent_id, request)
                return OrderResult(ts_code=request.ts_code, broker_code=request.broker_code, side=request.side,
                                   quantity=request.quantity, accepted=True, order_id=order["order_id"],
                                   message="BROKER_ACKNOWLEDGED")
        if action == "link_down":
            return OrderResult(ts_code=request.ts_code, broker_code=request.broker_code, side=request.side,
                               quantity=request.quantity, accepted=False, order_id="",
                               message="NOT_SUBMITTED: 券商交易服务器掉线（m_strStatus=登录失败），本单未发出")
        if action == "timeout":
            raise TimeoutError(UNKNOWN)
        if action in ("timeout_at_broker", "timeout_at_broker_tag_only"):
            self._broker_order(intent_id, request, with_intent=action == "timeout_at_broker")
            raise TimeoutError(UNKNOWN)
        if action == "not_sent":
            exc = RuntimeError("QMT inner bridge heartbeat is stale")
            exc.not_sent = True
            raise exc
        if action.startswith("reject:"):
            return OrderResult(ts_code=request.ts_code, broker_code=request.broker_code, side=request.side,
                               quantity=request.quantity, accepted=False, order_id="",
                               message="NOT_SUBMITTED: " + action[len("reject:"):])
        raise AssertionError(action)

    def cancel_order(self, order_id: str) -> bool:
        if self.cancel_raises:
            raise TimeoutError("QMT inner request timed out; result UNKNOWN; do not resubmit: cancel")
        self.cancelled.append(order_id)
        for order in self.orders:
            if order["order_id"] == order_id:
                order["order_status"] = 54
        return True

    def get_order_fill(self, order_id: str) -> OrderFill:
        order = next(item for item in self.orders if item["order_id"] == order_id)
        terminal = order["order_status"] in (53, 54, 56, 57)
        return OrderFill(order_id=order_id, status_text=str(order["order_status"]),
                         filled_qty=int(order["traded_volume"]), avg_price=10.0,
                         is_filled=order["order_status"] == 56, is_terminal=terminal)


def request(source_key: str = "L_AUCTION|20261207|920092.BJ", *, side: str = "BUY", leg: str = "L") -> OrderRequest:
    return OrderRequest(
        ts_code="920092.BJ", broker_code="920092.BJ", side=side, quantity=300, price_type="FIXED_PRICE",
        price=12.34, strategy_name="A_SYSTEM_ABC", remark="L竞价开仓-20261207", strategy_leg=leg,
        business_date="20261207", signal_date="20261204", planned_exit_date="20261208",
        purpose="OPEN" if side == "BUY" else "CLOSE", source_key=source_key,
        metadata={"execution_channel": "L竞价开仓", "name": "测试股"},
    )


class SubmitRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "execution_events.sqlite3"
        self.events: list[tuple[str, dict]] = []
        self.recovery: list[str] = []

    def service(self, clock: FakeClock) -> IntentBrokerExecutionService:
        service = IntentBrokerExecutionService(
            intent_store=TradeIntentStore(self.path),
            account_fingerprint_provider=lambda: "acct-hash",
            business_date_provider=lambda: "20261207",
            default_timeout=5,
            recovery_required_callback=lambda reason, _seq: self.recovery.append(reason),
            submit_event_callback=lambda event, info: self.events.append((event, info)),
            now_provider=clock,
            sleep=clock.sleep,
        )
        self.addCleanup(service.shutdown)
        return service

    def rows(self) -> list[dict]:
        store = TradeIntentStore(self.path)
        with store._connection() as connection:
            ids = [row[0] for row in connection.execute("SELECT intent_id FROM trade_intents ORDER BY created_at")]
        return [store.get_intent(intent_id) for intent_id in ids]

    def assert_not_poisoned(self, service: IntentBrokerExecutionService) -> None:
        self.assertFalse(service.metrics()["poisoned"])
        self.assertEqual(self.recovery, [])

    def test_link_down_waits_and_sends_when_back_online(self) -> None:
        """今天的情形：09:20:02 掉线。不发、不算次数，等到09:21:30恢复就发，第2笔被受理。"""

        clock = FakeClock(9, 20, 2)
        broker = ScriptedBroker(clock, ["ok", "ok"], down_until=clock() + dt.timedelta(seconds=88))
        service = self.service(clock)
        result = service.proxy(lambda: broker).place_order(request())
        self.assertTrue(result.accepted)
        self.assertEqual(len(broker.placed), 2)
        first, second = self.rows()
        self.assertEqual((first["status"], first["error_code"]), (STATUS_REJECTED, ERROR_LINK_DOWN))
        self.assertEqual(second["status"], STATUS_SUBMITTED)
        self.assertEqual(second["source_key"], "L_AUCTION|20261207|920092.BJ#R2")
        self.assertGreaterEqual(clock(), first_online := dt.datetime(2026, 12, 7, 9, 21, 30, tzinfo=BJ))
        self.assertLess(clock(), first_online + dt.timedelta(seconds=5))
        self.assertEqual([event for event, _ in self.events], ["sent_after_retry"])
        self.assert_not_poisoned(service)

    def test_no_response_checked_then_resent(self) -> None:
        """发出去没回应：券商在线、当日委托两次都查不到 → 认定没送达、取消，换新的一笔发。"""

        clock = FakeClock(9, 20, 2)
        broker = ScriptedBroker(clock, ["timeout", "ok"])
        service = self.service(clock)
        result = service.proxy(lambda: broker).place_order(request())
        self.assertTrue(result.accepted)
        first, second = self.rows()
        self.assertEqual((first["status"], first["error_code"]), (STATUS_CANCELLED, ERROR_NOT_DELIVERED))
        self.assertEqual(second["status"], STATUS_SUBMITTED)
        self.assertEqual(len(broker.placed), 2)
        self.assert_not_poisoned(service)
        # 通道没封锁：后面的查询照常
        self.assertEqual(service.proxy(lambda: broker).query_account().raw["m_strStatus"], "登录成功")

    def test_no_response_but_order_reached_broker_is_not_resent(self) -> None:
        """没回应其实到了券商：按真实委托记账、返回已受理，不再发第二笔（不重复下单）。"""

        for action in ("timeout_at_broker", "timeout_at_broker_tag_only"):
            with self.subTest(action=action):
                self.path = Path(self.tmp.name) / f"{action}.sqlite3"
                clock = FakeClock(9, 20, 2)
                broker = ScriptedBroker(clock, [action])
                service = self.service(clock)
                result = service.proxy(lambda: broker).place_order(request())
                self.assertTrue(result.accepted)
                self.assertEqual(result.order_id, "OID1")
                self.assertEqual(len(broker.placed), 1)
                (row,) = self.rows()
                self.assertEqual((row["status"], row["broker_order_id"]), (STATUS_SUBMITTED, "OID1"))
                self.assert_not_poisoned(service)

    def test_three_sends_then_cancel_for_today_and_notify(self) -> None:
        clock = FakeClock(9, 20, 2)
        broker = ScriptedBroker(clock, ["timeout", "timeout", "timeout", "ok"])
        service = self.service(clock)
        proxy = service.proxy(lambda: broker)
        result = proxy.place_order(request())
        self.assertFalse(result.accepted)
        self.assertTrue(result.message.startswith("SUBMIT_GAVE_UP: 尝试3次未成功"))
        self.assertEqual(len(broker.placed), 3)
        self.assertTrue(all(row["error_code"] == ERROR_NOT_DELIVERED for row in self.rows()))
        (event, info), = self.events
        self.assertEqual((event, info["sends"], info["strategy_leg"], info["ts_code"]), ("gave_up", 3, "L", "920092.BJ"))
        self.assertEqual(info["deadline"], "09:24:50")
        # 同一笔委托今天不再发（调用方原样再调一次也不发）
        again = proxy.place_order(request())
        self.assertFalse(again.accepted)
        self.assertEqual(len(broker.placed), 3)
        self.assert_not_poisoned(service)

    def test_deadline_cancels_even_with_attempts_left(self) -> None:
        """一直掉线：09:20预挂等到09:24:50还没恢复就取消，只发过一次（被掉线退回），不拖进09:25撮合。"""

        clock = FakeClock(9, 20, 2)
        broker = ScriptedBroker(clock, [], always_down=True)
        service = self.service(clock)
        result = service.proxy(lambda: broker).place_order(request())
        self.assertFalse(result.accepted)
        self.assertIn("有效时间截止仍未恢复", result.message)
        self.assertEqual(len(broker.placed), 1)
        self.assertGreaterEqual(clock(), dt.datetime(2026, 12, 7, 9, 24, 50, tzinfo=BJ))
        self.assertLess(clock(), dt.datetime(2026, 12, 7, 9, 25, 0, tzinfo=BJ))
        self.assertEqual(self.events[0][0], "gave_up")

    def test_0926_does_not_submit_or_retry_legacy_prefill_sources(self) -> None:
        clock = FakeClock(9, 26, 5)
        broker = ScriptedBroker(clock, ["ok"])
        service = self.service(clock)
        proxy = service.proxy(lambda: broker)
        for leg in ("L", "M"):
            with self.subTest(leg=leg):
                order = replace(request(f"{leg}_PREFILL|20261207|920092.BJ", leg=leg), submit_deadline="09:29:50")
                result = proxy.place_order(order)
                self.assertFalse(result.accepted)
                self.assertTrue(result.message.startswith("NOT_SUBMITTED"))
        self.assertEqual(broker.placed, [])
        self.assertEqual(self.rows(), [])
        self.assertEqual(clock(), FakeClock(9, 26, 5)())

    def test_request_not_sent_is_rejected_and_resent(self) -> None:
        """请求没写到QMT引擎（桥心跳过期）：确定没下单，不算次数，恢复后重发。"""

        clock = FakeClock(10, 0, 0)
        broker = ScriptedBroker(clock, ["not_sent", "ok"])
        service = self.service(clock)
        result = service.proxy(lambda: broker).place_order(request("BUY_POV|20261207|920092.BJ|1"))
        self.assertTrue(result.accepted)
        first, second = self.rows()
        self.assertEqual((first["status"], first["error_code"]), (STATUS_REJECTED, ERROR_REQUEST_NOT_SENT))
        self.assertEqual(second["status"], STATUS_SUBMITTED)
        self.assert_not_poisoned(service)

    def test_business_rejection_is_not_retried(self) -> None:
        clock = FakeClock(10, 0, 0)
        broker = ScriptedBroker(clock, ["reject:Insufficient available cash including fee reserve"])
        service = self.service(clock)
        result = service.proxy(lambda: broker).place_order(request())
        self.assertFalse(result.accepted)
        self.assertIn("Insufficient available cash", result.message)
        self.assertEqual(len(broker.placed), 1)
        self.assertEqual(self.events, [])

    def test_outside_window_does_not_attempt(self) -> None:

        clock = FakeClock(12, 0, 0)
        broker = ScriptedBroker(clock, ["timeout", "ok"])
        service = self.service(clock)
        result = service.proxy(lambda: broker).place_order(request())
        self.assertFalse(result.accepted)
        self.assertTrue(result.message.startswith("NOT_SUBMITTED"))
        self.assertEqual(broker.placed, [])
        self.assertEqual(self.rows(), [])
        self.assert_not_poisoned(service)

    def test_link_recovery_reported_after_deadline_does_not_retry(self) -> None:
        clock = FakeClock(14, 56, 9)

        class SlowAccountBroker(ScriptedBroker):
            def query_account(self) -> AccountSnapshot:
                clock.sleep(2)
                return super().query_account()

        broker = SlowAccountBroker(clock, ["link_down", "ok"])
        service = self.service(clock)
        close_order = replace(request("close", side="SELL"), submit_deadline="14:56:10")
        result = service.proxy(lambda: broker).place_order(close_order)
        self.assertFalse(result.accepted)
        self.assertEqual(len(broker.placed), 1)
        self.assert_not_poisoned(service)

    def test_queue_wait_is_rechecked_before_broker_call(self) -> None:
        clock = FakeClock(14, 56, 9)
        broker = ScriptedBroker(clock, ["ok"])
        service = self.service(clock)
        real_call = service.call_function

        def delayed_call(fn, **kwargs):
            clock.sleep(2)
            return real_call(fn, **kwargs)

        service.call_function = delayed_call
        close_order = replace(request("close", side="SELL"), submit_deadline="14:56:10")
        result = service.proxy(lambda: broker).place_order(close_order)
        self.assertTrue(result.message.startswith("NOT_SUBMITTED"))
        self.assertEqual(broker.placed, [])
        self.assertEqual(self.rows()[0]["status"], STATUS_REJECTED)

    def test_acknowledgement_after_deadline_is_still_reconciled(self) -> None:
        clock = FakeClock(14, 56, 9)

        class SlowAckBroker(ScriptedBroker):
            def place_order(self, order: OrderRequest) -> OrderResult:
                try:
                    return super().place_order(order)
                finally:
                    clock.sleep(2)

        broker = SlowAckBroker(clock, ["timeout_at_broker"])
        service = self.service(clock)
        close_order = replace(request("close", side="SELL"), submit_deadline="14:56:10")
        result = service.proxy(lambda: broker).place_order(close_order)
        self.assertTrue(result.accepted)
        self.assertEqual(len(broker.placed), 1)
        self.assertEqual(self.rows()[0]["status"], STATUS_SUBMITTED)

    def test_unresolved_unknown_isolates_family_until_background_check(self) -> None:
        """没回应又一直掉线、核实不了：这笔今天放弃、留着待核实；同策略（L）不再买，别的策略照常；
        恢复在线后后台连续两轮查不到 → 认定没送达，L 恢复买入。"""

        clock = FakeClock(9, 20, 2)
        broker = ScriptedBroker(clock, ["timeout"], always_down=True)
        service = self.service(clock)
        proxy = service.proxy(lambda: broker)
        result = proxy.place_order(request())
        self.assertFalse(result.accepted)
        self.assertTrue(result.message.startswith("SUBMIT_RESULT_UNKNOWN"))
        (row,) = self.rows()
        self.assertEqual(row["status"], STATUS_RECOVERY_REQUIRED)
        self.assertTrue(row["metadata"]["caller_gave_up"])
        self.assertEqual(self.events[0][0], "unknown")
        self.assert_not_poisoned(service)
        broker.always_down = False
        broker.script = ["ok", "ok", "ok"]
        clock.sleep((FakeClock(9, 30)() - clock()).total_seconds())
        blocked = proxy.place_order(request("L_POV|20261207|920092.BJ|1"))
        self.assertTrue(blocked.message.startswith("ACTIVE_BUY_INTENT_EXISTS"))
        other = proxy.place_order(request("M_POV|20261207|920092.BJ|1", leg="M"))
        self.assertTrue(other.accepted)  # M 不受影响
        first = proxy.reconcile_unknown_intents()
        self.assertEqual(first["not_delivered"], [])
        second = proxy.reconcile_unknown_intents()
        self.assertEqual([item["intent_id"] for item in second["not_delivered"]], [row["intent_id"]])
        self.assertEqual(TradeIntentStore(self.path).get_intent(row["intent_id"])["status"], STATUS_CANCELLED)
        now_ok = proxy.place_order(request("L_POV|20261207|920092.BJ|2"))
        self.assertTrue(now_ok.accepted)

    def test_background_finds_order_after_give_up_as_late(self) -> None:
        clock = FakeClock(9, 20, 2)
        broker = ScriptedBroker(clock, ["timeout"], always_down=True)
        service = self.service(clock)
        proxy = service.proxy(lambda: broker)
        proxy.place_order(request())
        (row,) = self.rows()
        broker.always_down = False
        broker._broker_order(row["intent_id"], request())
        report = proxy.reconcile_unknown_intents()
        (late,) = report["late"]
        self.assertEqual((late["intent_id"], late["status"]), (row["intent_id"], STATUS_SUBMITTED))

    def test_background_detects_late_arrival_of_not_delivered_order(self) -> None:
        clock = FakeClock(9, 31, 0)
        broker = ScriptedBroker(clock, ["timeout", "ok"])
        service = self.service(clock)
        proxy = service.proxy(lambda: broker)
        self.assertTrue(proxy.place_order(request("L_POV|20261207|920092.BJ|1")).accepted)
        first = self.rows()[0]
        self.assertEqual(first["error_code"], ERROR_NOT_DELIVERED)
        broker._broker_order(first["intent_id"], request())  # 认定没送达的那一笔后来出现了
        report = proxy.reconcile_unknown_intents()
        (late,) = report["late"]
        self.assertEqual(late["intent_id"], first["intent_id"])
        self.assertEqual(late["status"], STATUS_SUBMITTED)
        self.assertTrue(late["metadata"]["late_arrival"])
        self.assertEqual(proxy.reconcile_unknown_intents()["late"], [])  # 只报一次

    def test_startup_cancellation_after_30_minutes_keeps_tracking_late_order(self) -> None:
        clock = FakeClock(9, 20, 2)
        broker = ScriptedBroker(clock, ["timeout"], always_down=True)
        service = self.service(clock)
        proxy = service.proxy(lambda: broker)
        proxy.place_order(request())
        (old,) = self.rows()
        store = service.intent_store
        broker.always_down = False
        out = TradeRecoveryCoordinator(store).recover(
            daemon_boot_id="restart", account_fingerprint="acct-hash", business_date="20261207",
            positions=[], orders=[], trades=[], broker_online=True,
            now_utc=dt.datetime.fromisoformat(old["created_at"]) + dt.timedelta(minutes=31),
        )
        self.assertEqual(out.status, "PASS")
        cancelled = store.get_intent(old["intent_id"])
        self.assertEqual((cancelled["status"], cancelled["error_code"]), (STATUS_CANCELLED, ERROR_NOT_DELIVERED))
        self.assertFalse(proxy.place_order(request()).accepted)
        self.assertEqual(len(broker.placed), 1)
        broker._broker_order(old["intent_id"], request(), with_intent=False)
        (late,) = proxy.reconcile_unknown_intents()["late"]
        self.assertEqual((late["intent_id"], late["status"]), (old["intent_id"], STATUS_SUBMITTED))
        self.assertTrue(late["metadata"]["late_arrival"])

    def test_cancel_no_response_does_not_poison(self) -> None:
        clock = FakeClock(10, 0, 0)
        broker = ScriptedBroker(clock, ["ok"])
        service = self.service(clock)
        proxy = service.proxy(lambda: broker)
        result = proxy.place_order(request("BUY_POV|20261207|920092.BJ|1"))
        broker.cancel_raises = True
        with self.assertRaises(TimeoutError):
            proxy.cancel_order(result.order_id)
        self.assert_not_poisoned(service)
        self.assertEqual(TradeIntentStore(self.path).get_intent(result.intent_id)["status"], STATUS_RECOVERY_REQUIRED)
        report = proxy.reconcile_unknown_intents()
        (resolved,) = report["resolved"]
        self.assertEqual((resolved["intent_id"], resolved["status"]), (result.intent_id, STATUS_SUBMITTED))
        broker.cancel_raises = False
        self.assertTrue(proxy.cancel_order(result.order_id))
        self.assertEqual(TradeIntentStore(self.path).get_intent(result.intent_id)["status"], STATUS_CANCEL_REQUESTED)

    def test_restart_mid_retry_continues_chain_within_window(self) -> None:
        """重发过程中程序重启：同一来源键再调用，接着已有的几笔往下数，不从头再来三次。"""

        clock = FakeClock(9, 20, 2)
        broker = ScriptedBroker(clock, ["timeout", "timeout"])
        service = self.service(clock)
        proxy = service.proxy(lambda: broker)
        store = TradeIntentStore(self.path)
        # 模拟前两笔已认定没送达（重启前），第三笔再不行就放弃
        for attempt in ("", "#R2"):
            req = request("L_AUCTION|20261207|920092.BJ" + attempt)
            spec = service._intent_spec(req)
            row = store.create_intent(spec)
            for status in ("VALIDATED", "PREPARED", "SUBMITTING", "RECOVERY_REQUIRED"):
                store.transition_intent(row["intent_id"], status)
            store.transition_intent(row["intent_id"], STATUS_CANCELLED, error_code=ERROR_NOT_DELIVERED)
        broker.script = ["timeout"]
        result = proxy.place_order(request())
        self.assertFalse(result.accepted)
        self.assertIn("尝试3次", result.message)
        self.assertEqual(len(broker.placed), 1)

    def test_caller_submit_deadline_caps_retries(self) -> None:
        """午后平仓单带最晚提交时间14:56:10：掉线等待不越过它，不跨进14:56:20收盘交接。"""

        clock = FakeClock(14, 55, 0)
        broker = ScriptedBroker(clock, [], always_down=True)
        service = self.service(clock)
        req = replace(request("TOKEN-1", side="SELL", leg="A"), submit_deadline="14:56:10")
        result = service.proxy(lambda: broker).place_order(req)
        self.assertFalse(result.accepted)
        self.assertIn("SUBMIT_GAVE_UP", result.message)
        self.assertLessEqual(clock(), dt.datetime(2026, 12, 7, 14, 56, 12, tzinfo=BJ))
        (event, info), = self.events
        self.assertEqual((event, info["deadline"], info["side"]), ("gave_up", "14:56:10", "SELL"))
        self.assert_not_poisoned(service)

    def test_caller_submit_deadline_already_passed_is_not_sent(self) -> None:
        clock = FakeClock(14, 56, 15)
        broker = ScriptedBroker(clock, ["ok"])
        service = self.service(clock)
        req = replace(request("TOKEN-2", side="SELL", leg="A"), submit_deadline="14:56:10")
        result = service.proxy(lambda: broker).place_order(req)
        self.assertFalse(result.accepted)
        self.assertEqual(broker.placed, [])

    def test_caller_submit_deadline_rejects_bad_format(self) -> None:
        clock = FakeClock(14, 0, 0)
        service = self.service(clock)
        with self.assertRaises(ValueError):
            service._submit_deadline(replace(request("TOKEN-3", side="SELL", leg="A"), submit_deadline="14:56"))

    def test_late_filled_buy_blocks_same_stock_same_family_today(self) -> None:
        """今天的情形再往前想一步：竞价单结果未知、放弃，后来在券商查到已成交。L后面的开盘前预挂/补仓
        不知道这笔成交，再买会超计划仓位，所以同族这只股票当天不再买；别的族、别的股票不受影响。"""

        clock = FakeClock(9, 20, 2)
        broker = ScriptedBroker(clock, ["timeout"], always_down=True)
        service = self.service(clock)
        proxy = service.proxy(lambda: broker)
        proxy.place_order(request())
        (row,) = self.rows()
        broker.always_down = False
        order = broker._broker_order(row["intent_id"], request())
        order.update(order_status=56, traded_volume=300, traded_price=12.30)
        clock.now = dt.datetime(2026, 12, 7, 9, 30, 10, tzinfo=BJ)
        (late,) = proxy.reconcile_unknown_intents()["late"]
        self.assertEqual(late["filled_qty"], 300)
        blocked = proxy.place_order(request("L_POV|20261207|920092.BJ|1"))
        self.assertFalse(blocked.accepted)
        self.assertTrue(blocked.message.startswith("LATE_FILL_EXISTS:"))
        other_family = proxy.place_order(request("M_POV|20261207|920092.BJ|1", leg="M"))
        self.assertTrue(other_family.accepted)
        other_stock = proxy.place_order(replace(request("L_POV|20261207|920093.BJ|1"),
                                                ts_code="920093.BJ", broker_code="920093.BJ"))
        self.assertNotIn("LATE_FILL_EXISTS", other_stock.message)

    def test_late_buy_without_fill_does_not_block(self) -> None:
        clock = FakeClock(9, 20, 2)
        broker = ScriptedBroker(clock, ["timeout"], always_down=True)
        service = self.service(clock)
        proxy = service.proxy(lambda: broker)
        proxy.place_order(request())
        (row,) = self.rows()
        broker.always_down = False
        order = broker._broker_order(row["intent_id"], request())
        order.update(order_status=54)  # 晚到但已撤、零成交
        clock.now = dt.datetime(2026, 12, 7, 9, 30, 10, tzinfo=BJ)
        proxy.reconcile_unknown_intents()
        self.assertTrue(proxy.place_order(request("L_POV|20261207|920092.BJ|1")).accepted)


if __name__ == "__main__":
    unittest.main()
