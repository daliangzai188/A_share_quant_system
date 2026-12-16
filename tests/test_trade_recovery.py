from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from src.trade_intent_store import (
    STATUS_CANCELLED,
    STATUS_CANCEL_REQUESTED,
    STATUS_FILLED,
    STATUS_PREPARED,
    STATUS_RECOVERY_REQUIRED,
    STATUS_SUBMITTED,
    STATUS_SUBMITTING,
    STATUS_VALIDATED,
    TradeIntentSpec,
    TradeIntentStore,
    build_idempotency_key,
)
from src.trade_recovery import TradeRecoveryCoordinator


def make_spec(source_key: str = "open-1") -> TradeIntentSpec:
    return TradeIntentSpec(
        idempotency_key=build_idempotency_key(
            account_fingerprint="acct",
            business_date="20260817",
            strategy_leg="A",
            side="BUY",
            ts_code="000001.SZ",
            purpose="OPEN",
            source_key=source_key,
        ),
        account_fingerprint="acct",
        strategy_leg="A",
        side="BUY",
        ts_code="000001.SZ",
        business_date="20260817",
        signal_date="20260814",
        planned_exit_date="20260819",
        purpose="OPEN",
        source_key=source_key,
        target_qty=1000,
        target_amount=10000,
        price_type="FIXED_PRICE",
        limit_price=10,
        metadata={"remark": "PREMARKET-A-000001"},
    )


def advance_to_prepared(store: TradeIntentStore, source_key: str = "open-1") -> dict:
    row = store.create_intent(make_spec(source_key))
    row = store.transition_intent(str(row["intent_id"]), STATUS_VALIDATED)
    return store.transition_intent(str(row["intent_id"]), STATUS_PREPARED)


class TradeRecoveryCoordinatorTests(unittest.TestCase):
    def test_empty_recovery_persists_all_broker_truth_kinds(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            result = TradeRecoveryCoordinator(store).recover(
                daemon_boot_id="boot-1",
                account_fingerprint="acct",
                business_date="20260817",
                positions=[{"stock_code": "000001.SZ", "volume": 1000, "can_use_volume": 1000}],
                orders=[{"order_id": "external-1", "stock_code": "600000.SH", "order_type": 23}],
                trades=[{"order_id": "external-1", "stock_code": "600000.SH", "traded_volume": 100, "traded_price": 10}],
            )
            self.assertEqual(result.status, "PASS")
            self.assertEqual(result.recoverable_count, 0)
            self.assertEqual(store.audit()["broker_recovery_object_count"], 3)
            run = store.get_recovery_run(result.recovery_id)
            self.assertEqual(run["status"], "PASS")
            self.assertEqual(run["details"]["position_count"], 1)

    def test_submitting_intent_is_bound_by_exact_broker_remark_and_filled(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            row = advance_to_prepared(store)
            row = store.transition_intent(str(row["intent_id"]), STATUS_SUBMITTING)
            result = TradeRecoveryCoordinator(store).recover(
                daemon_boot_id="boot-2",
                account_fingerprint="acct",
                business_date="20260817",
                positions=[{"stock_code": "000001.SZ", "volume": 1000}],
                orders=[{
                    "order_id": "QMT-1",
                    "stock_code": "000001.SZ",
                    "order_type": 23,
                    "order_volume": 1000,
                    "traded_volume": 1000,
                    "order_status": 56,
                    "order_remark": "PREMARKET-A-000001",
                }],
                trades=[{
                    "order_id": "QMT-1",
                    "stock_code": "000001.SZ",
                    "order_type": 23,
                    "traded_volume": 1000,
                    "traded_price": 10.2,
                }],
            )
            self.assertEqual(result.status, "PASS")
            recovered = store.get_intent(str(row["intent_id"]))
            self.assertEqual(recovered["status"], STATUS_FILLED)
            self.assertEqual(recovered["broker_order_id"], "QMT-1")
            self.assertEqual(recovered["filled_qty"], 1000)
            self.assertAlmostEqual(recovered["avg_fill_price"], 10.2)

    def test_existing_order_id_recovers_partial_cancel_terminal(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            row = advance_to_prepared(store, "open-cancel")
            row = store.transition_intent(str(row["intent_id"]), STATUS_SUBMITTING)
            row = store.transition_intent(
                str(row["intent_id"]), STATUS_SUBMITTED, broker_order_id="QMT-2"
            )
            result = TradeRecoveryCoordinator(store).recover(
                daemon_boot_id="boot-3",
                account_fingerprint="acct",
                business_date="20260817",
                positions=[{"stock_code": "000001.SZ", "volume": 400}],
                orders=[{
                    "order_id": "QMT-2",
                    "stock_code": "000001.SZ",
                    "order_type": 23,
                    "order_volume": 1000,
                    "traded_volume": 400,
                    "traded_price": 10,
                    "order_status": 53,
                    "order_remark": "PREMARKET-A-000001",
                }],
                trades=[],
            )
            self.assertEqual(result.status, "PASS")
            recovered = store.get_intent(str(row["intent_id"]))
            self.assertEqual(recovered["status"], STATUS_CANCELLED)
            self.assertEqual(recovered["filled_qty"], 400)

    def test_prior_day_zero_fill_cancel_request_expires_without_permanent_block(self) -> None:
        """昨日已撤零成交当日单，次日从QMT当日快照消失后应安全闭环。"""

        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            row = advance_to_prepared(store, "prior-day-cancel")
            row = store.transition_intent(str(row["intent_id"]), STATUS_SUBMITTING)
            row = store.transition_intent(
                str(row["intent_id"]), STATUS_SUBMITTED, broker_order_id="QMT-OLD"
            )
            store.transition_intent(str(row["intent_id"]), STATUS_CANCEL_REQUESTED)

            result = TradeRecoveryCoordinator(store).recover(
                daemon_boot_id="boot-prior-day",
                account_fingerprint="acct",
                business_date="20260818",
                positions=[],
                orders=[],
                trades=[],
            )

            self.assertEqual(result.status, "PASS")
            self.assertEqual(result.recovered_count, 1)
            recovered = store.get_intent(str(row["intent_id"]))
            self.assertEqual(recovered["status"], STATUS_CANCELLED)
            self.assertEqual(recovered["filled_qty"], 0)

    def test_prior_day_missing_order_still_blocks_when_same_stock_has_position(self) -> None:
        """同票仍有持仓时来源可能是旧单，跨日规则不得猜测为撤单。"""

        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            row = advance_to_prepared(store, "prior-day-position")
            row = store.transition_intent(str(row["intent_id"]), STATUS_SUBMITTING)
            store.transition_intent(
                str(row["intent_id"]), STATUS_SUBMITTED, broker_order_id="QMT-OLD-POS"
            )

            result = TradeRecoveryCoordinator(store).recover(
                daemon_boot_id="boot-prior-day-position",
                account_fingerprint="acct",
                business_date="20260818",
                positions=[{"stock_code": "000001.SZ", "volume": 1000}],
                orders=[],
                trades=[],
            )

            self.assertEqual(result.status, "BLOCKED")
            self.assertEqual(result.unresolved_count, 1)
            self.assertEqual(
                store.get_intent(str(row["intent_id"]))["status"],
                STATUS_RECOVERY_REQUIRED,
            )

    def test_same_day_missing_order_never_uses_expiry_rule(self) -> None:
        """当日快照短暂缺单仍保持fail-closed，不能误清正在提交的委托。"""

        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            row = advance_to_prepared(store, "same-day-missing")
            row = store.transition_intent(str(row["intent_id"]), STATUS_SUBMITTING)
            store.transition_intent(
                str(row["intent_id"]), STATUS_SUBMITTED, broker_order_id="QMT-TODAY"
            )

            result = TradeRecoveryCoordinator(store).recover(
                daemon_boot_id="boot-same-day",
                account_fingerprint="acct",
                business_date="20260817",
                positions=[],
                orders=[],
                trades=[],
            )

            self.assertEqual(result.status, "BLOCKED")
            self.assertEqual(result.unresolved_count, 1)

    # 2026-12-03：09:20 券商交易服务器掉线，L 竞价单提交超时、结果未知、没有券商单号。
    # 当天保持阻断；次日按 T+1 证据（账本零成交、同票无持仓、当日无同票委托/成交）归为失效。
    def _unknown_submit_without_order_id(self, store: TradeIntentStore, source_key: str) -> dict:
        row = advance_to_prepared(store, source_key)
        row = store.transition_intent(str(row["intent_id"]), STATUS_SUBMITTING)
        return store.transition_intent(
            str(row["intent_id"]), STATUS_RECOVERY_REQUIRED, reason="QMT提交抛异常，结果未知"
        )

    def _recover(self, store: TradeIntentStore, business_date: str, **broker) -> object:
        return TradeRecoveryCoordinator(store).recover(
            daemon_boot_id="boot-" + business_date,
            account_fingerprint="acct",
            business_date=business_date,
            positions=broker.get("positions", []),
            orders=broker.get("orders", []),
            trades=broker.get("trades", []),
        )

    def test_unknown_submit_without_order_id_blocks_same_day_then_expires_next_day(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            row = self._unknown_submit_without_order_id(store, "unknown-no-id")
            intent_id = str(row["intent_id"])

            same_day = self._recover(store, "20260817")
            self.assertEqual(same_day.status, "BLOCKED")
            self.assertEqual(store.get_intent(intent_id)["status"], STATUS_RECOVERY_REQUIRED)

            next_day = self._recover(
                store, "20260818", positions=[{"stock_code": "600000.SH", "volume": 600}]
            )
            self.assertEqual(next_day.status, "PASS")
            self.assertEqual(next_day.recovered_count, 1)
            recovered = store.get_intent(intent_id)
            self.assertEqual(recovered["status"], STATUS_CANCELLED)
            self.assertEqual(recovered["filled_qty"], 0)
            self.assertEqual(recovered["broker_order_id"] or "", "")

    def test_unknown_submit_without_order_id_still_blocks_with_same_stock_evidence(self) -> None:
        """次日同票有持仓、当日委托或成交，都可能是那笔单真的到了券商，继续阻断。"""

        evidence = {
            "position": dict(positions=[{"stock_code": "000001.SZ", "volume": 1000}]),
            "order": dict(orders=[{
                "order_id": "QMT-OTHER",
                "stock_code": "000001.SZ",
                "order_type": 24,
                "order_volume": 500,
                "traded_volume": 0,
                "order_status": 50,
                "order_remark": "OTHER",
            }]),
            "trade": dict(trades=[{
                "order_id": "QMT-OTHER",
                "stock_code": "000001.SZ",
                "order_type": 24,
                "traded_volume": 500,
                "traded_price": 10.0,
            }]),
        }
        for name, broker in evidence.items():
            with self.subTest(evidence=name), tempfile.TemporaryDirectory() as temporary:
                store = TradeIntentStore(Path(temporary) / "events.sqlite3")
                row = self._unknown_submit_without_order_id(store, "unknown-" + name)
                result = self._recover(store, "20260818", **broker)
                self.assertEqual(result.status, "BLOCKED")
                self.assertEqual(
                    store.get_intent(str(row["intent_id"]))["status"], STATUS_RECOVERY_REQUIRED
                )

    def test_submitting_without_order_id_is_marked_first_then_expires_next_round(self) -> None:
        """进程在提交中崩溃、跨日才恢复：本轮先转 RECOVERY_REQUIRED，下一轮才按跨日规则判。"""

        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            row = advance_to_prepared(store, "submitting-crash")
            row = store.transition_intent(str(row["intent_id"]), STATUS_SUBMITTING)
            first = self._recover(store, "20260818")
            self.assertEqual(first.status, "BLOCKED")
            second = self._recover(store, "20260818")
            self.assertEqual(second.status, "PASS")
            self.assertEqual(store.get_intent(str(row["intent_id"]))["status"], STATUS_CANCELLED)

    # 2026-12-03（用户要求当天恢复交易）：没有单号、结果未知的买单，提交满30分钟、券商在线、
    # 同票无持仓/当日委托/成交时当天放行；任何一条不满足仍阻断到跨日。
    def _created_utc(self, store: TradeIntentStore, intent_id: str):
        import datetime as dt

        return dt.datetime.fromisoformat(store.get_intent(intent_id)["created_at"])

    def _recover_same_day(self, store, intent_id, *, minutes, online=True, **broker):
        import datetime as dt

        return TradeRecoveryCoordinator(store).recover(
            daemon_boot_id="boot-same-day-release",
            account_fingerprint="acct",
            business_date="20260817",
            positions=broker.get("positions", []),
            orders=broker.get("orders", []),
            trades=broker.get("trades", []),
            broker_online=online,
            now_utc=self._created_utc(store, intent_id) + dt.timedelta(minutes=minutes),
        )

    def test_unknown_submit_without_order_id_released_same_day_after_30_minutes_online(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            intent_id = str(self._unknown_submit_without_order_id(store, "same-day-release")["intent_id"])

            early = self._recover_same_day(store, intent_id, minutes=29)
            self.assertEqual(early.status, "BLOCKED")
            self.assertEqual(store.get_intent(intent_id)["status"], STATUS_RECOVERY_REQUIRED)

            released = self._recover_same_day(
                store, intent_id, minutes=30, positions=[{"stock_code": "600000.SH", "volume": 600}]
            )
            self.assertEqual(released.status, "PASS")
            self.assertEqual(released.recovered_count, 1)
            row = store.get_intent(intent_id)
            self.assertEqual(row["status"], STATUS_CANCELLED)
            self.assertEqual(row["filled_qty"], 0)
            conn = store._connect()
            try:
                reasons = [
                    r[0] for r in conn.execute(
                        "SELECT reason FROM trade_intent_transitions WHERE intent_id=? ORDER BY transition_id",
                        (intent_id,),
                    )
                ]
            finally:
                conn.close()
            self.assertTrue(reasons[-1].startswith("当日失效：提交结果未知且无券商单号，提交已超过30分钟、券商在线"))

    def test_same_day_release_needs_broker_online(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            intent_id = str(self._unknown_submit_without_order_id(store, "same-day-offline")["intent_id"])
            result = self._recover_same_day(store, intent_id, minutes=180, online=False)
            self.assertEqual(result.status, "BLOCKED")
            self.assertEqual(store.get_intent(intent_id)["status"], STATUS_RECOVERY_REQUIRED)

    def test_same_day_release_never_applies_to_order_with_broker_id(self) -> None:
        """有券商单号说明单子到过券商；当天快照缺单仍阻断，只能跨日按原规则放行。"""

        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            row = advance_to_prepared(store, "same-day-with-id")
            row = store.transition_intent(str(row["intent_id"]), STATUS_SUBMITTING)
            row = store.transition_intent(str(row["intent_id"]), STATUS_SUBMITTED, broker_order_id="QMT-TODAY")
            intent_id = str(row["intent_id"])
            first = self._recover_same_day(store, intent_id, minutes=180)
            self.assertEqual(first.status, "BLOCKED")
            second = self._recover_same_day(store, intent_id, minutes=181)
            self.assertEqual(second.status, "BLOCKED")
            self.assertEqual(store.get_intent(intent_id)["status"], STATUS_RECOVERY_REQUIRED)

    def test_same_day_release_still_blocks_with_same_stock_evidence(self) -> None:
        evidence = {
            "position": dict(positions=[{"stock_code": "000001.SZ", "volume": 1000}]),
            "order": dict(orders=[{
                "order_id": "QMT-OTHER", "stock_code": "000001.SZ", "order_type": 23,
                "order_volume": 1000, "traded_volume": 0, "order_status": 57, "order_remark": "OTHER",
            }]),
            "trade": dict(trades=[{
                "order_id": "QMT-OTHER", "stock_code": "000001.SZ", "order_type": 23,
                "traded_volume": 1000, "traded_price": 10.0,
            }]),
        }
        for name, broker in evidence.items():
            with self.subTest(evidence=name), tempfile.TemporaryDirectory() as temporary:
                store = TradeIntentStore(Path(temporary) / "events.sqlite3")
                intent_id = str(self._unknown_submit_without_order_id(store, "same-day-" + name)["intent_id"])
                result = self._recover_same_day(store, intent_id, minutes=180, **broker)
                self.assertEqual(result.status, "BLOCKED")
                self.assertEqual(store.get_intent(intent_id)["status"], STATUS_RECOVERY_REQUIRED)

    def test_same_day_release_treats_unreadable_created_at_as_too_new(self) -> None:
        import datetime as dt

        now = dt.datetime(2026, 8, 17, 6, 0, tzinfo=dt.timezone.utc)
        for created in ("", "garbage", "2026-08-17T01:00:00"):
            with self.subTest(created_at=created):
                self.assertEqual(TradeRecoveryCoordinator._intent_age_seconds({"created_at": created}, now), -1.0)
        self.assertEqual(
            TradeRecoveryCoordinator._intent_age_seconds({"created_at": "2026-08-17T05:30:00+00:00"}, now), 1800.0
        )

    def _unknown_sell(self, store: TradeIntentStore, key: str) -> dict:
        spec = make_spec(key)
        spec = replace(spec, side="SELL", purpose="CLOSE",
                       idempotency_key=spec.idempotency_key + "-sell")
        row = store.create_intent(spec)
        for status in (STATUS_VALIDATED, STATUS_PREPARED, STATUS_SUBMITTING, STATUS_RECOVERY_REQUIRED):
            row = store.transition_intent(str(row["intent_id"]), status)
        return row

    def test_unknown_sell_never_expires_while_broker_still_holds_the_stock(self) -> None:
        """卖出没有 T+1 这条证据：券商仍有这只股票时，跨日也不结案。"""

        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            row = self._unknown_sell(store, "unknown-sell")
            result = self._recover(store, "20260818", positions=[{"stock_code": "000001.SZ", "volume": 400}])
            self.assertEqual(result.status, "BLOCKED")
            self.assertEqual(store.get_intent(str(row["intent_id"]))["status"], STATUS_RECOVERY_REQUIRED)

    def test_unknown_sell_same_day_stays_quarantined(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            self._unknown_sell(store, "unknown-sell")
            self.assertEqual(self._recover(store, "20260817").status, "BLOCKED")

    def test_cross_day_sell_closes_when_broker_no_longer_holds_the_stock(self) -> None:
        """2026-12-16：用户手动卖光后撤掉系统止盈单；A股委托当日有效，次日券商无持仓即结案，不再隔离。"""

        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            row = self._unknown_sell(store, "unknown-sell")
            for positions in ([], [{"stock_code": "000001.SZ", "volume": 0}]):
                with self.subTest(positions=positions):
                    result = self._recover(store, "20260818", positions=positions)
                    self.assertEqual(result.status, "PASS")
            closed = store.get_intent(str(row["intent_id"]))
            self.assertEqual(closed["status"], STATUS_CANCELLED)
            self.assertTrue(closed["metadata"]["expired_cross_day"])
            self.assertTrue(closed["metadata"]["fill_unknown"])

    def test_cross_day_sell_ignores_reused_contract_number_today(self) -> None:
        """券商合同号可能跨日重复：昨天的卖单不能认领今天同号的委托。"""

        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            spec = make_spec("sell-reused")
            spec = replace(spec, side="SELL", purpose="CLOSE", idempotency_key=spec.idempotency_key + "-sell")
            row = store.create_intent(spec)
            for status in (STATUS_VALIDATED, STATUS_PREPARED, STATUS_SUBMITTING):
                row = store.transition_intent(str(row["intent_id"]), status)
            row = store.transition_intent(str(row["intent_id"]), STATUS_SUBMITTED, broker_order_id="635004546")
            today_order = {"order_id": "635004546", "stock_code": "600519.SH", "order_type": 23,
                           "order_volume": 100, "traded_volume": 100, "traded_price": 1500, "order_status": 56}
            result = self._recover(store, "20260818", orders=[today_order])
            self.assertEqual(result.status, "PASS")
            closed = store.get_intent(str(row["intent_id"]))
            self.assertEqual(closed["status"], STATUS_CANCELLED)
            self.assertEqual(int(closed["filled_qty"] or 0), 0)

    def test_same_day_order_found_by_contract_number_when_qmt_returns_internal_reference(self) -> None:
        """2026-12-16 换版：意图记交易所合同号；重启后QMT这张单备注为空，引擎用内部引用号作order_id。
        两种编号都要能对上，人工撤掉的止盈单按“已撤”结案，不能判成核实不了。"""

        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            spec = make_spec("takeprofit")
            spec = replace(spec, side="SELL", purpose="CLOSE", idempotency_key=spec.idempotency_key + "-sell")
            row = store.create_intent(spec)
            for status in (STATUS_VALIDATED, STATUS_PREPARED, STATUS_SUBMITTING):
                row = store.transition_intent(str(row["intent_id"]), status)
            row = store.transition_intent(str(row["intent_id"]), STATUS_SUBMITTED, broker_order_id="635004546")
            order = {"order_id": "1654537919938092470", "order_sysid": "635004546", "m_strOrderRef": "1654537919938092470",
                     "stock_code": "000001.SZ", "order_type": 24, "order_volume": 1000, "traded_volume": 0,
                     "order_status": 54, "order_remark": ""}
            result = self._recover(store, "20260817", orders=[order])
            self.assertEqual(result.status, "PASS")
            self.assertEqual(store.get_intent(str(row["intent_id"]))["status"], STATUS_CANCELLED)

    def test_trade_found_by_contract_number_when_qmt_returns_internal_reference(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            spec = make_spec("sell-filled")
            spec = replace(spec, side="SELL", purpose="CLOSE", idempotency_key=spec.idempotency_key + "-sell")
            row = store.create_intent(spec)
            for status in (STATUS_VALIDATED, STATUS_PREPARED, STATUS_SUBMITTING):
                row = store.transition_intent(str(row["intent_id"]), status)
            row = store.transition_intent(str(row["intent_id"]), STATUS_SUBMITTED, broker_order_id="635004546")
            trade = {"order_id": "1654537919938092470", "order_sysid": "635004546", "stock_code": "000001.SZ",
                     "order_type": 24, "traded_volume": 1000, "traded_price": 10.5}
            result = self._recover(store, "20260817", trades=[trade])
            self.assertEqual(result.status, "PASS")
            filled = store.get_intent(str(row["intent_id"]))
            self.assertEqual(filled["status"], STATUS_FILLED)
            self.assertEqual(int(filled["filled_qty"]), 1000)

    def test_alias_shared_by_two_orders_is_not_used(self) -> None:
        from src.trade_recovery import _index_by_aliases

        first = {"order_id": "A1", "order_ids": ["A1", "X"]}
        second = {"order_id": "B1", "order_ids": ["B1", "X"]}
        index = _index_by_aliases([first, second])
        self.assertIs(index["A1"], first)
        self.assertIs(index["B1"], second)
        self.assertNotIn("X", index)

    def test_position_alone_never_guesses_intent_attribution(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            row = advance_to_prepared(store)
            result = TradeRecoveryCoordinator(store).recover(
                daemon_boot_id="boot-4",
                account_fingerprint="acct",
                business_date="20260817",
                positions=[{"stock_code": "000001.SZ", "volume": 1000}],
                orders=[],
                trades=[],
            )
            self.assertEqual(result.status, "BLOCKED")
            self.assertEqual(result.unresolved_count, 1)
            recovered = store.get_intent(str(row["intent_id"]))
            self.assertEqual(recovered["status"], STATUS_RECOVERY_REQUIRED)
            self.assertEqual(result.unresolved[0]["broker_position_volume"], 1000)

    def test_ambiguous_broker_orders_block_instead_of_picking_one(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            advance_to_prepared(store)
            common = {
                "stock_code": "000001.SZ",
                "order_type": 23,
                "order_volume": 1000,
                "order_status": 50,
                "order_remark": "PREMARKET-A-000001",
            }
            result = TradeRecoveryCoordinator(store).recover(
                daemon_boot_id="boot-5",
                account_fingerprint="acct",
                business_date="20260817",
                positions=[],
                orders=[{"order_id": "QMT-A", **common}, {"order_id": "QMT-B", **common}],
                trades=[],
            )
            self.assertEqual(result.status, "BLOCKED")
            self.assertIn("2张委托", result.unresolved[0]["reason"])

    def test_full_terminal_without_filled_qty_uses_order_target(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            row = advance_to_prepared(store)
            row = store.transition_intent(str(row["intent_id"]), STATUS_SUBMITTING)
            result = TradeRecoveryCoordinator(store).recover(
                daemon_boot_id="boot-full-without-qty",
                account_fingerprint="acct",
                business_date="20260817",
                positions=[{"stock_code": "000001.SZ", "volume": 1000}],
                orders=[{
                    "order_id": "QMT-FULL",
                    "stock_code": "000001.SZ",
                    "order_type": 23,
                    "order_volume": 1000,
                    "traded_volume": 0,
                    "traded_price": 10.2,
                    "order_status": 56,
                    "order_remark": "PREMARKET-A-000001",
                }],
                trades=[],
            )
            self.assertEqual(result.status, "PASS")
            recovered = store.get_intent(str(row["intent_id"]))
            self.assertEqual(recovered["status"], STATUS_FILLED)
            self.assertEqual(recovered["filled_qty"], 1000)
            self.assertAlmostEqual(recovered["filled_amount"], 10200)

    def test_unbound_recovery_never_claims_order_owned_by_another_intent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = TradeIntentStore(Path(temporary) / "events.sqlite3")
            owner = advance_to_prepared(store, "owner")
            owner = store.transition_intent(str(owner["intent_id"]), STATUS_SUBMITTING)
            store.transition_intent(
                str(owner["intent_id"]),
                STATUS_SUBMITTED,
                broker_order_id="QMT-CLAIMED",
            )
            unbound = advance_to_prepared(store, "unbound")
            result = TradeRecoveryCoordinator(store).recover(
                daemon_boot_id="boot-claimed",
                account_fingerprint="acct",
                business_date="20260817",
                positions=[],
                orders=[{
                    "order_id": "QMT-CLAIMED",
                    "stock_code": "000001.SZ",
                    "order_type": 23,
                    "order_volume": 1000,
                    "order_status": 50,
                    "order_remark": "PREMARKET-A-000001",
                }],
                trades=[],
            )
            self.assertEqual(result.status, "BLOCKED")
            recovered_unbound = store.get_intent(str(unbound["intent_id"]))
            self.assertEqual(recovered_unbound["broker_order_id"], "")
            self.assertEqual(recovered_unbound["status"], STATUS_RECOVERY_REQUIRED)


if __name__ == "__main__":
    unittest.main()
