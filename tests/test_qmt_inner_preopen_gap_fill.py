"""QMT 引擎的申报窗口及旧版 L/M 开盘前预挂单的对账。"""
from __future__ import annotations

import datetime as real_dt
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import qmt_inner.engine as E
from qmt_inner.engine import Engine
from tests.test_qmt_inner import Broker

BJ = real_dt.timezone(real_dt.timedelta(hours=8))


def clock(hh: int, mm: int, ss: int = 0):
    fixed = real_dt.datetime(2026, 12, 7, hh, mm, ss, tzinfo=BJ)

    class FixedDateTime(real_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed

    fake = SimpleNamespace(**{k: getattr(real_dt, k) for k in dir(real_dt) if not k.startswith("__")})
    fake.datetime = FixedDateTime
    return patch.object(E, "dt", fake)


class EngineOrderSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        calendar = root / "trade_cal.csv"
        calendar.write_text("exchange,cal_date,is_open\nSSE,20261207,1\n", encoding="utf-8")
        self.cfg = dict(spool_dir=str(root / "spool"), account_id="TEST", token="x" * 64, mode="read_only",
                        request_timeout_seconds=8, heartbeat_max_age_seconds=5, max_order_notional=100000,
                        trade_calendar=str(calendar))
        self.broker = Broker()
        self.engine = Engine(self.broker, dict(get_trade_detail_data=self.broker.query,
                                               passorder=self.broker.passorder, cancel=self.broker.cancel,
                                               download_history_data=lambda *a: None), self.cfg)

    def tearDown(self) -> None:
        self.engine.close()
        self.tmp.cleanup()

    def request(self, source_key: str, side: str = "BUY") -> dict:
        return dict(ts_code="300100.SZ", broker_code="300100.SZ", side=side, quantity=100, price_type="FIXED_PRICE",
                    price=10.0, strategy_name="A_SYSTEM_ABC", remark="x", source_key=source_key,
                    metadata={"_execution_intent_id": "intent-" + source_key})

    def submit(self, params: dict, hh: int, mm: int):
        import time
        body = dict(id="a" * 32, protocol=1, account_id="TEST", instance=self.engine.instance,
                    created=time.time(), expires=time.time() + 2, method="submit", params=params)
        with clock(hh, mm), patch.object(self.engine, "runtime_gate"), patch.object(self.engine, "verify_intent"):
            return self.engine.submit(params, body)

    def test_session_windows(self) -> None:
        for hh, mm, cancel, expect in [
            (9, 14, False, False), (9, 15, False, True), (9, 24, False, True),
            (9, 25, False, False), (9, 26, False, False), (9, 29, False, False), (9, 30, False, True),
            (11, 30, False, False), (13, 0, False, True), (14, 57, False, True), (15, 0, False, False),
            (9, 16, True, True), (9, 24, True, False), (9, 27, True, False),
            (9, 30, True, True), (14, 56, True, True), (14, 57, True, False),
        ]:
            with self.subTest(t="%02d:%02d" % (hh, mm), cancel=cancel), clock(hh, mm):
                if expect:
                    self.assertEqual(self.engine.trading_time(cancel=cancel), "20261207")
                else:
                    with self.assertRaisesRegex(RuntimeError, "Outside permitted"):
                        self.engine.trading_time(cancel=cancel)

    def test_0926_rejects_new_orders_even_with_legacy_source_keys(self) -> None:
        for leg in ("L", "M"):
            with self.subTest(leg=leg):
                rejected = self.submit(self.request(f"{leg}_PREFILL|20261207|300100.SZ"), 9, 26)
                self.assertFalse(rejected["accepted"])
                self.assertEqual(rejected["message"], "NOT_SUBMITTED: Outside permitted order/cancel session")
        self.assertEqual(self.broker.calls, [])

    def test_0926_can_still_query_previously_accepted_order(self) -> None:
        params = self.request("M_PREFILL|20261207|300100.SZ")
        accepted = self.submit(params, 9, 24)  # 模拟留有老版本已提交的委托和标记。
        self.assertTrue(accepted["accepted"])
        with clock(9, 26):
            self.assertEqual(self.engine.orders()[0]["order_id"], accepted["order_id"])
        self.assertEqual(self.submit(params, 9, 26), accepted)
        self.assertEqual(len(self.broker.calls), 1)


if __name__ == "__main__":
    unittest.main()
