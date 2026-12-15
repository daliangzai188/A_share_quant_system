from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from tests.daemon_testing import patch_daemon
from tests.test_submit_retry import FakeClock, ScriptedBroker, request
from src.broker_execution_service import IntentBrokerExecutionService
from src.daemon import close, sell
from src.trade_intent_store import TradeIntentStore


class UnknownSellLifecycleTests(TestCase):
    def run_case(self, exercise, *, start=(14, 55), deadline="14:56:10"):
        with TemporaryDirectory() as tmp:
            clock = FakeClock(*start)
            broker = ScriptedBroker(clock, ["timeout"], always_down=True)
            store = TradeIntentStore(Path(tmp) / "events.sqlite3")
            service = IntentBrokerExecutionService(
                intent_store=store, account_fingerprint_provider=lambda: "acct",
                business_date_provider=lambda: "20261207", default_timeout=5,
                now_provider=clock, sleep=clock.sleep,
            )
            proxy = service.proxy(lambda: broker)
            order = replace(
                request("EXIT_TEST", side="SELL", leg="D"), ts_code="002800.SZ", broker_code="002800.SZ",
                remark="ABC平仓-测试", submit_deadline=deadline,
            )
            pos = {"order_id": "LOCAL", "ts_code": order.ts_code, "shares": 300, "status": "open",
                   "planned_exit_date": "20261207", "strategy_leg": "D"}
            try:
                with patch_daemon("EXIT_EXECUTION_STATE_FILE", Path(tmp) / "exit_execution_state.json"), \
                        patch_daemon("_exit_account_fingerprint", return_value="acct"), \
                        patch_daemon("today_beijing", side_effect=lambda: clock().date()), \
                        patch_daemon("now_beijing", side_effect=clock), \
                        patch_daemon("load_positions", return_value=[pos]), \
                        patch_daemon("_qmt_get", return_value=proxy), \
                        mock.patch.object(sell, "_trade_intent_store", return_value=store):
                    def safe(orders=()):
                        return sell._safe_new_exit_order_quantity(
                            order.ts_code, requested_qty=300, broker_total=300, broker_can_use=300,
                            orders=orders, trade_date="20261207", log=mock.Mock(), phase="退出测试",
                        )
                    self.assertEqual(safe(), 300)
                    exercise(clock, broker, store, proxy, order, safe)
            finally:
                service.shutdown()

    def test_close_uses_confirmed_missing_evidence_and_respects_deadline(self):
        def exercise(clock, broker, store, proxy, order, safe):
            result, token = sell._place_exit_order_with_intent(proxy, order, phase="ABC主平仓")
            row = sell._load_exit_execution_state()["intents"][0]
            self.assertEqual((row["token"], row["status"], row["execution_intent_id"]),
                             (token, "PREPARED", result.intent_id))
            self.assertFalse(result.accepted)
            self.assertEqual(safe(), 0)
            broker.always_down = False
            with mock.patch.object(broker, "query_orders", return_value=None):
                self.assertFalse(proxy.reconcile_unknown_intents()["not_delivered"])
                self.assertFalse(proxy.reconcile_unknown_intents()["not_delivered"])
            self.assertEqual(safe(), 0)
            self.assertFalse(proxy.reconcile_unknown_intents()["not_delivered"])
            self.assertEqual(safe(), 0)
            self.assertTrue(proxy.reconcile_unknown_intents()["not_delivered"])
            self.assertEqual(store.get_intent(result.intent_id)["status"], "CANCELLED")
            self.assertEqual(safe(), 300)
            clock.now = clock.now.replace(hour=14, minute=57, second=5)
            self.assertFalse(proxy.place_order(replace(order, source_key="OLD_CLOSE")).accepted)
            self.assertEqual(len(broker.placed), 1)
            replacement = replace(order, source_key="NEW_AUCTION", submit_deadline="14:59:50")
            self.assertTrue(sell._place_exit_order_with_intent(proxy, replacement, phase="收盘集合竞价")[0].accepted)
            self.assertEqual(len(broker.placed), 2)
        self.run_case(exercise)

    def test_late_sell_is_counted_and_cancelled_at_handoff(self):
        def exercise(clock, broker, _store, proxy, order, safe):
            result, _ = sell._place_exit_order_with_intent(proxy, order, phase="ABC主平仓")
            self.assertEqual(safe(), 0)
            broker.always_down = False
            late = broker._broker_order(result.intent_id, order)
            late["order_remark"] = order.remark
            self.assertTrue(proxy.reconcile_unknown_intents()["late"])
            self.assertEqual(safe(broker.orders), 0)
            clock.now = clock.now.replace(hour=14, minute=56, second=20)
            self.assertTrue(close._cancel_active_close_orders_for_auction_locked(
                {}, {order.ts_code}, wait_sec=2.0,
            ))
            self.assertEqual(broker.cancelled, [late["order_id"]])
            clock.now = clock.now.replace(hour=14, minute=57, second=5)
            self.assertEqual(safe(broker.orders), 300)
        self.run_case(exercise)
