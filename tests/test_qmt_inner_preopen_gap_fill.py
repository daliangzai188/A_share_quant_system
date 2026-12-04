"""QMT 引擎：L、M 竞价后补差额的买单可在 09:25~09:30 申报（2026-12-02 用户同意）。

交易所 09:25~09:30 接收申报、09:30 开盘撮合；原来引擎这 5 分钟一律拒单，12-01 凡拓数创的开盘前预挂因此没挂上。
只放开 source_key 以 M_PREFILL| 开头的买单；撤单、卖单和其它买单的时段不变。
"""
from __future__ import annotations

import datetime as real_dt
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import qmt_inner.engine as E
from qmt_inner.engine import Engine, preopen_gap_fill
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


class PreopenGapFillTests(unittest.TestCase):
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

    def test_only_m_prefill_buys_qualify(self) -> None:
        self.assertFalse(preopen_gap_fill(self.request("L_PREFILL|20261207|300100.SZ")))
        self.assertTrue(preopen_gap_fill(self.request("M_PREFILL|20261207|300100.SZ")))
        for key in ("L_AUCTION|20261207|300100.SZ", "L_POV|20261207|300100.SZ|1", "M_POV|x", "PREMARKET_RETRY|x", ""):
            self.assertFalse(preopen_gap_fill(self.request(key)), key)
        self.assertFalse(preopen_gap_fill(self.request("M_PREFILL|20261207|300100.SZ", side="SELL")))

    def test_session_windows(self) -> None:
        for hh, mm, preopen, expect in [
            (9, 27, True, True), (9, 25, True, True), (9, 29, True, True),
            (9, 27, False, False), (9, 24, False, True), (9, 30, False, True), (9, 14, True, False),
        ]:
            with self.subTest(t="%02d:%02d" % (hh, mm), preopen=preopen), clock(hh, mm):
                if expect:
                    self.assertEqual(self.engine.trading_time(preopen_buy=preopen), "20261207")
                else:
                    with self.assertRaisesRegex(RuntimeError, "Outside permitted"):
                        self.engine.trading_time(preopen_buy=preopen)
        with clock(9, 27), self.assertRaisesRegex(RuntimeError, "Outside permitted"):
            self.engine.trading_time(cancel=True, preopen_buy=True)          # 撤单 09:25~09:30 仍不允许

    def test_submit_at_0927(self) -> None:
        ok = self.submit(self.request("M_PREFILL|20261207|300100.SZ"), 9, 27)
        self.assertTrue(ok["accepted"])
        self.assertEqual(len(self.broker.calls), 1)
        for key in ("L_PREFILL|20261207|300100.SZ", "L_POV|20261207|300100.SZ|1"):
            no = self.submit(self.request(key), 9, 27)
            self.assertEqual((no["accepted"], no["message"]), (False, "NOT_SUBMITTED: Outside permitted order/cancel session"))
        self.assertEqual(len(self.broker.calls), 1)


if __name__ == "__main__":
    unittest.main()
