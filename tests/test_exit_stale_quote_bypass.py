"""14:55收盘平仓遇到行情过时，自动改走收盘集合竞价（2026-12-09起）。

起因（12-09实盘）：QMT里华宝股份300741、世纪鼎利300050的行情落后，14:40~14:59每分钟都和真实
成交价对不上（华宝QMT 20.43~20.49、真实20.29~20.43；世纪鼎利QMT 5.22~5.24、真实5.30~5.32）。
14:55按旧盘口买五价挂单：华宝20.38挂高了不成交，世纪鼎利5.18低于创业板价格笼子下限成了废单；
14:56看门狗补挂过了连续竞价最晚提交时间，推送“请立即人工手动平仓”；最后靠14:57:05看门狗按
跌停限价进收盘集合竞价，按收盘价20.32、5.32卖出。

这里把当天的情况原样重放，检查：行情过时就不在连续竞价挂单，14:57:05按跌停限价申报，看门狗
14:56/14:57:05岗让路；行情正常、拿不到行情时间、模拟券商收盘时间戳时行为和以前完全一样。
"""
from __future__ import annotations

import datetime
import os
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ["A_SYSTEM_DISABLE_NOTIFICATIONS"] = "1"
if "dotenv" not in sys.modules:
    dotenv_stub = ModuleType("dotenv")
    dotenv_stub.load_dotenv = lambda *args, **kwargs: False  # type: ignore[attr-defined]
    sys.modules["dotenv"] = dotenv_stub

from scripts import trading_daemon  # noqa: E402
from tests.daemon_testing import patch_daemon  # noqa: E402
from src.broker_adapter import QuoteSnapshot  # noqa: E402
from src.daemon import close as close_module  # noqa: E402
from src.daemon import sell_pov  # noqa: E402

BJ = trading_daemon.BEIJING_TZ
NOW_1455 = datetime.datetime(2026, 12, 9, 14, 55, 2, tzinfo=BJ)
TODAY = NOW_1455.date()
CHECKPOINTS = (datetime.time(14, 56), datetime.time(14, 57, 5),
               datetime.time(14, 57, 40), datetime.time(14, 59))


def _ms(hh: int, mm: int, ss: int = 0) -> int:
    return int(datetime.datetime(2026, 12, 9, hh, mm, ss, tzinfo=BJ).timestamp() * 1000)


def _quote(ts_code, last, lower_limit, bids, raw, pre_close=0.0):
    return QuoteSnapshot(
        ts_code=ts_code,
        broker_code=ts_code,
        last_price=last,
        pre_close=pre_close,
        lower_limit=lower_limit,
        amount=1.0e9,
        bid_prices=bids,
        ask_prices=[round(bids[0] + 0.01, 2)] if bids else [],
        raw=raw,
    )


def _positions():
    return [
        {"order_id": "A-1", "ts_code": "300741.SZ", "name": "华宝股份", "shares": 7400,
         "status": "open", "planned_exit_date": "20261209", "strategy_leg": "A"},
        {"order_id": "L-1", "ts_code": "300050.SZ", "name": "世纪鼎利", "shares": 4800,
         "status": "open", "planned_exit_date": "20261209", "strategy_leg": "L"},
    ]


def _quotes_1209(huabao_raw, dingli_raw):
    return {
        "300741.SZ": _quote("300741.SZ", 20.43, 17.58, [20.42, 20.41, 20.40, 20.39, 20.38], huabao_raw),
        "300050.SZ": _quote("300050.SZ", 5.23, 4.50, [5.22, 5.21, 5.20, 5.19, 5.18], dingli_raw),
    }


def _config(bypass_enabled=False, stale_seconds=30):
    live = {"exit_auction_bypass_enabled": bypass_enabled,
            "exit_auction_capacity_pct": 0.008, "exit_auction_bypass_ratio": 0.2}
    if stale_seconds is not None:
        live["exit_stale_quote_bypass_seconds"] = stale_seconds
    return {"broker_adapter_enabled": True, "qmt_enabled": True, "broker": {}, "live_trade": live}


class QuoteAgeTest(unittest.TestCase):
    def test_毫秒时间戳(self) -> None:
        quote = SimpleNamespace(raw={"time": _ms(14, 54, 32)})
        self.assertAlmostEqual(sell_pov._quote_age_seconds(quote, NOW_1455), 30.0, places=3)

    def test_timetag字符串(self) -> None:
        quote = SimpleNamespace(raw={"timetag": "20261209 13:56:00"})
        self.assertAlmostEqual(sell_pov._quote_age_seconds(quote, NOW_1455), 3542.0, places=3)

    def test_拿不到时间不作判断(self) -> None:
        for quote in (None, SimpleNamespace(raw=None), SimpleNamespace(raw={}),
                      SimpleNamespace(raw={"time": "", "timetag": ""}),
                      SimpleNamespace(raw={"timetag": "坏格式"})):
            with self.subTest(quote=quote):
                self.assertIsNone(sell_pov._quote_age_seconds(quote, NOW_1455))


class StaleQuoteBypassDecisionTest(unittest.TestCase):
    def _decide(self, config, quotes):
        adapter = MagicMock()
        adapter.get_full_tick.return_value = quotes
        with patch_daemon("load_json_config", return_value=config), \
             patch_daemon("load_positions", return_value=_positions()), \
             patch_daemon("_qmt_get", return_value=adapter), \
             patch_daemon("now_beijing", return_value=NOW_1455), \
             patch_daemon("today_beijing", return_value=TODAY), \
             patch_daemon("_notify") as notify:
            decided = sell_pov._exit_auction_bypass_decision()
        return decided, notify, adapter

    def test_1209下午原样重放_行情落后自动改走收盘集合竞价(self) -> None:
        """正式配置旁路开关是关的；行情过时不看开关，照样改走收盘集合竞价。"""
        quotes = _quotes_1209({"time": _ms(14, 41, 0)}, {"timetag": "20261209 13:56:00"})
        decided, notify, _ = self._decide(_config(bypass_enabled=False), quotes)

        self.assertTrue(decided)
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[0], "sell_result")
        self.assertIn("行情过时", notify.call_args.args[1])
        body = notify.call_args.args[2]
        self.assertIn("300741.SZ 华宝股份", body)
        self.assertIn("300050.SZ 世纪鼎利", body)
        self.assertIn("14:57:05", body)
        self.assertNotIn("手动", body)

    def test_只有一只过时也整体改走收盘集合竞价(self) -> None:
        quotes = _quotes_1209({"time": _ms(14, 55, 0)}, {"timetag": "20261209 13:56:00"})
        decided, notify, _ = self._decide(_config(bypass_enabled=False), quotes)
        self.assertTrue(decided)
        self.assertNotIn("华宝股份", notify.call_args.args[2])

    def test_行情正常且开关关闭_行为不变(self) -> None:
        quotes = _quotes_1209({"time": _ms(14, 55, 0)}, {"timetag": "20261209 14:54:59"})
        decided, notify, _ = self._decide(_config(bypass_enabled=False), quotes)
        self.assertFalse(decided)
        notify.assert_not_called()

    def test_刚好30秒不算过时(self) -> None:
        quotes = _quotes_1209({"time": _ms(14, 54, 32)}, {"time": _ms(14, 54, 32)})
        decided, notify, _ = self._decide(_config(bypass_enabled=False), quotes)
        self.assertFalse(decided)
        notify.assert_not_called()

    def test_拿不到行情时间_行为不变(self) -> None:
        quotes = _quotes_1209({}, {})
        decided, notify, _ = self._decide(_config(bypass_enabled=False), quotes)
        self.assertFalse(decided)
        notify.assert_not_called()

    def test_模拟券商15点时间戳不误触发(self) -> None:
        """QMT回归的模拟券商把行情时间写成当天15:00:00，14:55时是未来时间，不算过时。"""
        quotes = _quotes_1209({"timetag": "20261209 15:00:00"}, {"timetag": "20261209 15:00:00"})
        decided, notify, _ = self._decide(_config(bypass_enabled=False), quotes)
        self.assertFalse(decided)
        notify.assert_not_called()

    def test_设为0且开关关闭_不查行情(self) -> None:
        quotes = _quotes_1209({"time": _ms(14, 41, 0)}, {"timetag": "20261209 13:56:00"})
        decided, notify, adapter = self._decide(_config(bypass_enabled=False, stale_seconds=0), quotes)
        self.assertFalse(decided)
        notify.assert_not_called()
        adapter.get_full_tick.assert_not_called()

    def test_没配置时默认30秒(self) -> None:
        quotes = _quotes_1209({"time": _ms(14, 41, 0)}, {"timetag": "20261209 13:56:00"})
        decided, _, _ = self._decide(_config(bypass_enabled=False, stale_seconds=None), quotes)
        self.assertTrue(decided)

    def test_开关打开且行情正常_仍按原来的容量判断(self) -> None:
        quotes = _quotes_1209({"time": _ms(14, 55, 0)}, {"time": _ms(14, 55, 0)})
        decided, notify, _ = self._decide(_config(bypass_enabled=True), quotes)
        # 7400×20.43≈15.1万 ≤ 成交额10亿×0.8%×20%=160万，按原规则走旁路，且不发行情过时推送。
        self.assertTrue(decided)
        notify.assert_not_called()

    def test_查行情出错退回原来的1455路径(self) -> None:
        adapter = MagicMock()
        adapter.get_full_tick.side_effect = RuntimeError("Full tick query failed")
        with patch_daemon("load_json_config", return_value=_config()), \
             patch_daemon("load_positions", return_value=_positions()), \
             patch_daemon("_qmt_get", return_value=adapter), \
             patch_daemon("today_beijing", return_value=TODAY), \
             patch_daemon("_notify") as notify:
            self.assertFalse(sell_pov._exit_auction_bypass_decision())
        notify.assert_not_called()


class StaleQuoteCloseFlowTest(unittest.TestCase):
    def test_走旁路时等到14点57分05秒才平仓(self) -> None:
        fake_thread = SimpleNamespace(start=lambda: None)
        sleeps: list[float] = []
        with patch_daemon("_wait_for_exit_close_submit_clock_guard", return_value=0.0), \
             patch_daemon("_has_due_close_plan_now", return_value=True), \
             patch_daemon("_pause_pipeline_for_trade"), \
             patch_daemon("_resume_pipeline_after_trade"), \
             patch_daemon("load_json_config", return_value={}), \
             patch_daemon("now_beijing", return_value=NOW_1455), \
             patch_daemon("today_beijing", return_value=TODAY), \
             patch_daemon("check_and_close_positions") as close, \
             patch_daemon("_notify"), \
             patch_daemon("_exit_auction_bypass_decision", return_value=True), \
             patch.object(close_module.time, "sleep", side_effect=sleeps.append), \
             patch.object(trading_daemon.threading, "Thread", return_value=fake_thread), \
             patch.object(close_module, "_exit_bypass_day", ""):
            trading_daemon.job_afternoon()
            bypass_day = close_module._exit_bypass_day

        self.assertEqual(bypass_day, "20261209")
        self.assertEqual(sleeps, [123.0])
        close.assert_called_once_with(in_close_window=True)

    def test_收盘集合竞价按跌停限价_不用落后的盘口(self) -> None:
        quotes = _quotes_1209({"time": _ms(14, 41, 0)}, {"timetag": "20261209 13:56:00"})
        self.assertEqual(
            trading_daemon._pick_sell_limit_price(quotes["300741.SZ"], continuous_auction=False),
            (17.58, "集合竞价跌停限价"),
        )
        self.assertEqual(
            trading_daemon._pick_sell_limit_price(quotes["300050.SZ"], continuous_auction=False),
            (4.50, "集合竞价跌停限价"),
        )

    def test_QMT没给跌停价时按昨收计算(self) -> None:
        cases = (
            ("300050.SZ", 5.62, 4.50),   # 创业板20%：5.62×0.8=4.496→4.50
            ("600000.SH", 10.00, 9.00),  # 沪市主板10%
            ("688001.SH", 50.00, 40.00),  # 科创板20%
        )
        for code, pre_close, expected in cases:
            with self.subTest(code=code):
                quote = _quote(code, pre_close, 0.0, [pre_close - 0.01] * 10, {}, pre_close=pre_close)
                self.assertEqual(
                    trading_daemon._pick_sell_limit_price(quote, continuous_auction=False),
                    (expected, "集合竞价跌停限价(按昨收计算)"),
                )

    def test_没有跌停价也没有昨收时仍按原来的盘口兜底(self) -> None:
        quote = _quote("300050.SZ", 5.23, 0.0, [5.22, 5.21, 5.20, 5.19, 5.18], {})
        self.assertEqual(
            trading_daemon._pick_sell_limit_price(quote, continuous_auction=False),
            (5.18, "买5"),
        )

    def test_看门狗14点56和14点57分05秒岗让路(self) -> None:
        log = MagicMock()
        for t in (datetime.time(14, 56, 1), datetime.time(14, 57, 6)):
            with self.subTest(t=t):
                fired: set[str] = set()
                with patch.object(close_module, "_exit_bypass_day", "20261209"), \
                     patch_daemon("load_positions") as load_positions, \
                     patch_daemon("_watchdog_rescue_sell") as rescue, \
                     patch_daemon("_notify") as notify:
                    close_module._watchdog_cover_positions(CHECKPOINTS, t, "20261209", fired, log)
                load_positions.assert_not_called()
                rescue.assert_not_called()
                notify.assert_not_called()


class WatchdogRescueFailureNoticeTest(unittest.TestCase):
    def _run(self, t: datetime.time):
        # 只跑当前这个检查点：更早的检查点按真实运行情况已经做过。
        current = max(chk for chk in CHECKPOINTS if chk <= t)
        fired: set[str] = {f"20261209-{chk}" for chk in CHECKPOINTS if chk < current}
        adapter = MagicMock()
        adapter.query_orders.return_value = []
        adapter.query_positions.return_value = [
            {"stock_code": "300050.SZ", "volume": 4800},
        ]
        with patch.object(close_module, "_exit_bypass_day", ""), \
             patch_daemon("load_positions", return_value=[_positions()[1]]), \
             patch_daemon("load_json_config", return_value=_config()), \
             patch_daemon("_qmt_get", return_value=adapter), \
             patch_daemon("_watchdog_rescue_sell", return_value=[]), \
             patch_daemon("_notify") as notify:
            close_module._watchdog_cover_positions(CHECKPOINTS, t, "20261209", fired, MagicMock())
        return notify

    def test_14点56补挂失败_说明还有收盘集合竞价兜底(self) -> None:
        notify = self._run(datetime.time(14, 56, 1))
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[0], "sell_fail")
        body = notify.call_args.args[2]
        self.assertIn("14:57:05", body)
        self.assertIn("收盘集合竞价兜底", body)
        self.assertNotIn("手动平仓", body)
        self.assertNotIn("call", notify.call_args.kwargs)

    def test_14点57分40秒以后补挂失败_仍要求人工处理(self) -> None:
        notify = self._run(datetime.time(14, 57, 41))
        notify.assert_called_once()
        self.assertIn("手动平仓", notify.call_args.args[2])
        self.assertTrue(notify.call_args.kwargs.get("call"))


if __name__ == "__main__":
    unittest.main()
