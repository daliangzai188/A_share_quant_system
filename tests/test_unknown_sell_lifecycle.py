from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from tests.daemon_testing import patch_daemon
from tests.test_submit_retry import FakeClock, ScriptedBroker, request
from src.broker_adapter import OrderFill
from src.broker_execution_service import IntentBrokerExecutionService
from src.daemon import close, sell, strategy_d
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

    def test_d_keeps_pending_slice_and_never_credits_unconfirmed_result(self):
        def exercise(_clock, broker, _store, proxy, order, safe):
            state = {"date": "20261207", "status": "ACTIVE", "slice_no": 0,
                     "d": {"ts_code": order.ts_code, "initial_shares": 300, "remaining_shares": 300},
                     "confirmed_sell_qty": 0, "confirmed_sell_amount": 0.0}
            with mock.patch.object(strategy_d, "_assert_exit_live_allowed"), \
                    mock.patch.object(strategy_d, "_broker_position_quantities", return_value=(300, 300)), \
                    mock.patch.object(strategy_d, "_d_relay_pair_save_state"), \
                    mock.patch.object(strategy_d, "_d_relay_pair_log"), \
                    mock.patch.object(strategy_d, "_mark_live_position_closed"):
                self.assertFalse(strategy_d._d_relay_submit_sell(
                    state, {}, quote=None, requested_qty=300, limit_price=12.34, phase="D接力竞价安全部分",
                ))
                pending = state["pending_sell"]
                self.assertEqual(pending["status"], "PREPARED")
                self.assertEqual(safe(), 0)
                self.assertFalse(strategy_d._d_relay_reconcile_pending_sell(state, {}, cancel_nonterminal=True))
                self.assertIs(state["pending_sell"], pending)
                self.assertEqual(state["confirmed_sell_amount"], 0.0)
                broker.always_down = False
                late = broker._broker_order(pending["execution_intent_id"], order)
                late.update(order_status=56, traded_volume=300, traded_price=12.34)
                self.assertTrue(proxy.reconcile_unknown_intents()["late"])
                fill = OrderFill(order_id=late["order_id"], filled_qty=300, avg_price=12.34,
                                 is_filled=True, is_terminal=True)
                with mock.patch.object(strategy_d, "_confirm_fill", return_value=fill):
                    self.assertTrue(strategy_d._d_relay_reconcile_pending_sell(state, {}, cancel_nonterminal=True))
                self.assertIsNone(state["pending_sell"])
                self.assertEqual(state["confirmed_sell_qty"], 300)
                self.assertAlmostEqual(state["confirmed_sell_amount"], 3702.0)
                self.assertEqual(len(broker.placed), 1)
        self.run_case(exercise, start=(9, 23), deadline="09:24:50")
