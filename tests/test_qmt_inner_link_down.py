"""QMT 引擎：券商交易服务器掉线时不下单，按“确定没发出去”退回（2026-12-03 用户同意）。

12-03 09:20:00 账户状态变成“登录失败”，09:20:02 L 竞价单照常调了 passorder，单子没到券商，
10 秒后超时按“结果未知”处理，恢复门禁因此阻断全部交易。现在写提交标记之前先看刚查到的
账户状态：掉线就不调 passorder、不写标记，submit() 返回 NOT_SUBMITTED，由调用方原有的
重试和补仓接着做。账户行没有状态字段（模拟券商）时按在线处理，同 QMT 宿主。
"""
from __future__ import annotations

import datetime as real_dt
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import qmt_inner.engine as E
from qmt_inner.engine import Engine, link_down_status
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


class StatusBroker(Broker):
    """账户行带 QMT 真实的 m_strStatus 字段。"""

    def __init__(self, status: str):
        super().__init__()
        self.status = status
        self.position_rows = [dict(m_strAccountID="TEST", m_strInstrumentID="300100", m_strExchangeID="SZ",
                                   m_nVolume=600, m_nCanUseVolume=600, m_dOpenPrice=10.0, m_dMarketValue=6000.0)]

    def query(self, account, account_type, kind):
        rows = super().query(account, account_type, kind)
        if kind == "account":
            return [dict(rows[0], m_strStatus=self.status)]
        return rows


class LinkDownStatusTests(unittest.TestCase):
    def test_marks(self) -> None:
        self.assertEqual(link_down_status({"m_strStatus": "登录失败"}), "m_strStatus=登录失败")
        self.assertEqual(link_down_status({"m_strStatus": "初始化中"}), "m_strStatus=初始化中")
        self.assertEqual(link_down_status({"m_strStatus": "尚未登录"}), "m_strStatus=尚未登录")
        self.assertEqual(link_down_status({"m_strStatus": "登录成功"}), "")
        self.assertEqual(link_down_status({"m_dAvailable": 1.0}), "")             # 没有状态字段：按在线
        self.assertEqual(link_down_status({"status_note": "失败"}), "")           # 只看 m_ 开头的字段


class RecoveryGateBrokerOnlineTests(unittest.TestCase):
    """恢复门禁按本轮账户快照判断券商在线，才允许没有单号的未知买单当天放行（2026-12-03）。"""

    def test_online_from_raw_account_row(self) -> None:
        from src.broker_adapter import AccountSnapshot
        from src.daemon.qmt import _account_broker_online

        def snap(raw):
            return AccountSnapshot(account_id="TEST", raw=raw)

        self.assertTrue(_account_broker_online(snap({"m_strStatus": "登录成功", "m_dAvailable": 1.0})))
        for status in ("登录失败", "初始化中", "尚未登录"):
            with self.subTest(status=status):
                self.assertFalse(_account_broker_online(snap({"m_strStatus": status})))
        self.assertFalse(_account_broker_online(snap(None)))
        self.assertFalse(_account_broker_online(snap({})))
        self.assertFalse(_account_broker_online(object()))

    def test_engine_and_gate_share_one_definition(self) -> None:
        import qmt_inner.protocol as P

        self.assertIs(E.link_down_status, P.link_down_status)
        self.assertIs(E.LINK_DOWN_MARKS, P.LINK_DOWN_MARKS)


class LinkDownSubmitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        calendar = root / "trade_cal.csv"
        calendar.write_text("exchange,cal_date,is_open\nSSE,20261207,1\n", encoding="utf-8")
        self.cfg = dict(spool_dir=str(root / "spool"), account_id="TEST", token="x" * 64, mode="read_only",
                        request_timeout_seconds=8, heartbeat_max_age_seconds=5, max_order_notional=100000,
                        trade_calendar=str(calendar))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def engine(self, status: str):
        broker = StatusBroker(status)
        cfg = dict(self.cfg, spool_dir=str(Path(self.tmp.name) / ("spool-%d" % len(self._cleanups))))
        engine = Engine(broker, dict(get_trade_detail_data=broker.query, passorder=broker.passorder,
                                     cancel=broker.cancel, download_history_data=lambda *a: None), cfg)
        self.addCleanup(engine.close)
        return broker, engine

    def submit(self, engine, source_key: str, side: str = "BUY", hh: int = 9, mm: int = 20, ss: int = 2):
        params = dict(ts_code="300100.SZ", broker_code="300100.SZ", side=side, quantity=100,
                      price_type="FIXED_PRICE", price=10.0, strategy_name="A_SYSTEM_ABC", remark="x",
                      source_key=source_key, metadata={"_execution_intent_id": "intent-" + source_key})
        body = dict(id="a" * 32, protocol=1, account_id="TEST", instance=engine.instance,
                    created=time.time(), expires=time.time() + 2, method="submit", params=params)
        with clock(hh, mm, ss), patch.object(engine, "runtime_gate"), patch.object(engine, "verify_intent"):
            return engine.submit(params, body)

    def submissions(self, engine) -> int:
        return engine.db.execute("SELECT COUNT(*) FROM submissions").fetchone()[0]

    def test_link_down_buy_is_not_sent(self) -> None:
        for status in ("登录失败", "初始化中"):
            with self.subTest(status=status):
                broker, engine = self.engine(status)
                result = self.submit(engine, "L_AUCTION|20261207|300100.SZ")
                self.assertFalse(result["accepted"])
                self.assertEqual(result["order_id"], "")
                self.assertEqual(result["message"],
                                 "NOT_SUBMITTED: 券商交易服务器掉线（m_strStatus=%s），本单未发出" % status)
                self.assertEqual(broker.calls, [])                 # 没调 passorder
                self.assertEqual(self.submissions(engine), 0)      # 没写提交标记：不是“结果未知”

    def test_link_down_sell_is_not_sent(self) -> None:
        broker, engine = self.engine("登录失败")
        result = self.submit(engine, "ABC_CLOSE|20261207|1|300100.SZ|1/1", side="SELL", hh=14, mm=55)
        self.assertFalse(result["accepted"])
        self.assertTrue(result["message"].startswith("NOT_SUBMITTED: 券商交易服务器掉线"))
        self.assertEqual(broker.calls, [])
        self.assertEqual(self.submissions(engine), 0)

    def test_link_up_orders_unchanged(self) -> None:
        broker, engine = self.engine("登录成功")
        result = self.submit(engine, "L_AUCTION|20261207|300100.SZ")
        self.assertTrue(result["accepted"])
        self.assertEqual(result["message"], "BROKER_ACKNOWLEDGED")
        self.assertEqual(len(broker.calls), 1)
        sell = self.submit(engine, "ABC_CLOSE|20261207|1|300100.SZ|1/1", side="SELL", hh=14, mm=55)
        self.assertTrue(sell["accepted"])
        self.assertEqual(len(broker.calls), 2)

    def test_reconnected_same_intent_can_still_be_sent(self) -> None:
        """掉线时退回没留标记，同一意图恢复在线后再提交照常下单（不会被当成重复）。"""

        broker, engine = self.engine("登录失败")
        first = self.submit(engine, "M_POV|20261207|300100.SZ|1", mm=31)
        self.assertFalse(first["accepted"])
        self.assertTrue(first["message"].startswith("NOT_SUBMITTED: 券商交易服务器掉线"))
        broker.status = "登录成功"
        second = self.submit(engine, "M_POV|20261207|300100.SZ|1", mm=31)
        self.assertTrue(second["accepted"])
        self.assertEqual(len(broker.calls), 1)


if __name__ == "__main__":
    unittest.main()
