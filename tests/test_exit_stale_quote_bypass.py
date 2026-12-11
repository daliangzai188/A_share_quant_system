"""尾盘平仓行情时效、单股旁路与收盘竞价容量回归。"""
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
from src.daemon import sell, sell_pov  # noqa: E402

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
        upper_limit=last * 1.2,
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

    def test_关闭可选旁路时不发批量行情请求(self) -> None:
        deferred, notify, adapter = self._decide(_config(), _quotes_1209({}, {}))
        self.assertFalse(deferred)
        notify.assert_not_called()
        adapter.get_full_tick.assert_not_called()

    def test_单股过时不排斥其他健康标的的可选旁路(self) -> None:
        quotes = _quotes_1209({"time": _ms(14, 55)}, {"timetag": "20261209 13:56:00"})
        deferred, notify, _ = self._decide(_config(bypass_enabled=True), quotes)
        self.assertEqual(deferred, frozenset({"300741.SZ"}))
        notify.assert_not_called()

    def test_可选旁路只让合计仓位过容量检查的标的延后(self) -> None:
        from dataclasses import replace

        quotes = _quotes_1209({"time": _ms(14, 55)}, {"time": _ms(14, 55)})
        quotes["300741.SZ"] = replace(quotes["300741.SZ"], amount=80_000_000)
        decided, notify, _ = self._decide(_config(bypass_enabled=True), quotes)
        self.assertEqual(decided, frozenset({"300050.SZ"}))
        notify.assert_not_called()


class StaleQuoteCloseFlowTest(unittest.TestCase):
    def test_存在竞价旁路时其余标的立即平仓(self) -> None:
        fake_thread = SimpleNamespace(start=lambda: None)
        sleeps: list[float] = []
        code = _positions()[1]["ts_code"]
        with patch_daemon("_wait_for_exit_close_submit_clock_guard", return_value=0.0), \
             patch_daemon("_has_due_close_plan_now", return_value=True), \
             patch_daemon("_pause_pipeline_for_trade"), \
             patch_daemon("_resume_pipeline_after_trade"), \
             patch_daemon("load_json_config", return_value=_config()), \
             patch_daemon("load_positions", return_value=_positions()), \
             patch_daemon("now_beijing", return_value=NOW_1455), \
             patch_daemon("today_beijing", return_value=TODAY), \
             patch_daemon("market_is_open", return_value=True), \
             patch_daemon("_cancel_active_exit_pov_orders", return_value=True), \
             patch_daemon("_do_sell") as do_sell, \
             patch_daemon("_notify"), \
             patch_daemon("_exit_auction_bypass_decision", return_value=frozenset({code})), \
             patch.object(close_module.time, "sleep", side_effect=sleeps.append), \
             patch.object(trading_daemon.threading, "Thread", return_value=fake_thread), \
             patch.object(close_module, "_exit_auction_deferred", ("", frozenset())):
            trading_daemon.job_afternoon()

        do_sell.assert_called_once_with(_positions()[0], True)
        self.assertEqual(sleeps, [])

    def test_旧价不用于连续竞价_收盘竞价按同票合计数量查容量(self) -> None:
        from dataclasses import replace

        quote = _quotes_1209({}, {"time": _ms(13, 56)})["300050.SZ"]
        quote = replace(quote, amount=30_000_000)
        code = quote.ts_code
        pos = _positions()[1]
        with patch.object(sell, "_stale_close_quotes_by_day", ("", set())), \
             patch_daemon("now_beijing", return_value=NOW_1455), patch_daemon("_notify") as push:
            self.assertEqual(sell._close_sell_price(quote, code, _config(), MagicMock())[0], 0)
            self.assertEqual(sell._close_sell_price(quote, code, _config(), MagicMock())[0], 0)
            push.assert_called_once()
            stale_today = sell._stale_close_quotes_by_day
        auction = NOW_1455.replace(minute=57, second=5)
        with patch_daemon("now_beijing", return_value=auction), \
             patch_daemon("load_positions", return_value=[pos]):
            self.assertEqual(sell._close_sell_price(quote, code, _config(), MagicMock())[0], 4.5)
        with patch_daemon("now_beijing", return_value=auction), \
             patch.object(sell, "_stale_close_quotes_by_day", stale_today), \
             patch_daemon("load_positions", return_value=[pos, {**pos, "order_id": "L-2"}]):
            self.assertEqual(sell._close_sell_price(quote, code, _config(), MagicMock())[0], 0)
            fresh = replace(quote, raw={"time": _ms(14, 56, 55)})
            self.assertEqual(sell._close_sell_price(fresh, code, _config(), MagicMock())[0], 0)
            self.assertEqual(
                sell._close_sell_price(replace(quote, raw={}), code, _config(), MagicMock())[0], 0,
            )

    def test_正常行情在收盘竞价冻结不算过时(self) -> None:
        quote = _quotes_1209({}, {"time": _ms(14, 56, 55)})["300050.SZ"]
        with patch_daemon("now_beijing", return_value=NOW_1455.replace(minute=59)):
            self.assertEqual(sell._close_sell_price(quote, quote.ts_code, _config(), MagicMock())[0], 4.5)

    def test_卖出POV不消耗旧行情及上一个有效样本(self) -> None:
        position = _positions()[1]
        quote = _quotes_1209({}, {"time": _ms(13, 56)})[position["ts_code"]]
        adapter = MagicMock()
        adapter.get_full_tick.return_value = {position["ts_code"]: quote}
        last_valid = NOW_1455.replace(minute=40)
        plan = {"pos": position, "prev_cum": 100_000, "last_sample_at": last_valid, "own_fill_since_sample": 10}
        with patch_daemon("now_beijing", return_value=NOW_1455.replace(minute=45)), \
             patch_daemon("today_beijing", return_value=TODAY), \
             patch_daemon("load_json_config", return_value=_config()), \
             patch_daemon("_assert_exit_live_allowed"), \
             patch_daemon("_broker_position_quantities", return_value=(4800, 4800)), \
             patch_daemon("_qmt_get", return_value=adapter), \
             patch_daemon("_record_exit_pov_slice") as record, \
             patch_daemon("_place_exit_order_with_intent") as place:
            sell_pov._exit_pov_slice(plan, {}, 0.25, MagicMock())
        self.assertEqual(plan["prev_cum"], 100_000)
        self.assertEqual(plan["last_sample_at"], last_valid)
        self.assertEqual(plan["own_fill_since_sample"], 10)
        self.assertIn("没更新", record.call_args.kwargs["note"])
        place.assert_not_called()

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

    def test_看门狗只对旁路标的跳过14点56连续竞价(self) -> None:
        adapter = MagicMock()
        adapter.query_orders.return_value = []
        adapter.query_positions.return_value = [
            {"stock_code": p["ts_code"], "volume": p["shares"]} for p in _positions()
        ]
        fired: set[str] = set()
        log = MagicMock()
        with patch.object(close_module, "_exit_auction_deferred", ("20261209", frozenset({"300050.SZ"}))), \
             patch_daemon("load_positions", return_value=_positions()), \
             patch_daemon("load_json_config", return_value=_config()), \
             patch_daemon("_qmt_get", return_value=adapter), \
             patch_daemon("_watchdog_rescue_sell", return_value=[]) as rescue, \
             patch_daemon("_notify"):
            close_module._watchdog_cover_positions(CHECKPOINTS, datetime.time(14, 56, 1), "20261209", fired, log)
            self.assertEqual([call.args[0]["ts_code"] for call in rescue.call_args_list], ["300741.SZ"])
            rescue.reset_mock()
            close_module._watchdog_cover_positions(CHECKPOINTS, datetime.time(14, 57, 6), "20261209", fired, log)
            self.assertEqual({call.args[0]["ts_code"] for call in rescue.call_args_list}, {"300741.SZ", "300050.SZ"})


class WatchdogRescueFailureNoticeTest(unittest.TestCase):
    def _run(self, t: datetime.time, accepted=()):
        # 只跑当前这个检查点：更早的检查点按真实运行情况已经做过。
        current = max(chk for chk in CHECKPOINTS if chk <= t)
        fired: set[str] = {f"20261209-{chk}" for chk in CHECKPOINTS if chk < current}
        adapter = MagicMock()
        adapter.query_orders.return_value = []
        adapter.query_positions.return_value = [
            {"stock_code": "300050.SZ", "volume": 4800},
        ]
        with patch.object(close_module, "_exit_auction_deferred", ("", frozenset())), \
             patch_daemon("load_positions", return_value=[_positions()[1]]), \
             patch_daemon("load_json_config", return_value=_config()), \
             patch_daemon("_qmt_get", return_value=adapter), \
             patch_daemon("_watchdog_rescue_sell", return_value=accepted), \
             patch_daemon("_notify") as notify:
            close_module._watchdog_cover_positions(CHECKPOINTS, t, "20261209", fired, MagicMock())
        return notify

    def test_14点56补挂失败_说明还有收盘集合竞价兜底(self) -> None:
        notify = self._run(datetime.time(14, 56, 1))
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[0], "sell_fail")
        body = notify.call_args.args[2]
        self.assertIn("14:57:05", body)
        self.assertIn("收盘竞价委托", body)
        self.assertNotIn("手动平仓", body)
        self.assertNotIn("call", notify.call_args.kwargs)

    def test_14点57分40秒以后补挂失败_仍要求人工处理(self) -> None:
        notify = self._run(datetime.time(14, 57, 41))
        notify.assert_called_once()
        self.assertIn("手动平仓", notify.call_args.args[2])
        self.assertTrue(notify.call_args.kwargs.get("call"))

    def test_竞价拆单部分受理仍报告准确未覆盖股数(self) -> None:
        notify = self._run(datetime.time(14, 59, 1), accepted=[("order-1", 100)])
        self.assertEqual(notify.call_count, 2)
        self.assertIn("未确认覆盖4700股", notify.call_args.args[2])
        self.assertTrue(notify.call_args.kwargs.get("call"))


if __name__ == "__main__":
    unittest.main()
