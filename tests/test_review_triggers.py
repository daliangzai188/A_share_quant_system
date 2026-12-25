"""临时复核触发器：只要坏了就必须准确、及时、成对地推送（2026-10-03用户要求）。"""
from __future__ import annotations

import datetime
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd

os.environ["A_SYSTEM_DISABLE_NOTIFICATIONS"] = "1"
from src.review_triggers import (
    ReviewTrigger,
    active_acknowledgements,
    alignment_triggers,
    check_failure_trigger,
    factor_health_triggers,
    live_loss_streak_triggers,
    monthly_realized_pnl,
    plan_push,
    pool_coverage_triggers,
    regime_stall_triggers,
    shadow_triggers,
    signal_drought_triggers,
)
from tests.daemon_testing import patch_daemon

ROOT = Path(__file__).resolve().parents[1]
OPEN_DATES = pd.bdate_range("2026-09-01", "2026-12-31").strftime("%Y%m%d").tolist()


class ConditionTests(unittest.TestCase):
    def test_pool_coverage_alarms_only_when_the_pool_has_lost_most_limit_ups(self) -> None:
        kwargs = {"min_ratio": 0.3, "min_limit_up": 10}
        self.assertEqual(pool_coverage_triggers("20261112", 50, 60.0, **kwargs), [], "81%是常态")
        self.assertEqual(pool_coverage_triggers("20200922", 8, 25.0, **kwargs), [], "历史最低32%不报")
        (trigger,) = pool_coverage_triggers("20200305", 1, 82.0, **kwargs)
        self.assertEqual((trigger.key, trigger.category), ("pool_coverage", "数据"))
        self.assertIn("研究池只有1只涨停股，全市场82只（1%", trigger.detail)
        self.assertEqual(pool_coverage_triggers("20261112", 1, 7.0, **kwargs), [], "全市场不足10只不判断")
        self.assertEqual(pool_coverage_triggers("20261112", 0, None, **kwargs), [], "没有行情统计不判断")

    def test_signal_drought_after_more_than_the_longest_historical_gap(self) -> None:
        last = {"A": "20261009", "C": "", "M": "20261012"}
        self.assertEqual(signal_drought_triggers({"gap": 22, "last": last, "last_any": "20261012"}, line=22), [])
        self.assertEqual(signal_drought_triggers({"gap": None}, line=22), [])
        self.assertEqual(signal_drought_triggers(None, line=22), [])
        (trigger,) = signal_drought_triggers({"gap": 23, "last": last, "last_any": "20261012"}, line=22)
        self.assertEqual((trigger.key, trigger.category, trigger.tier), ("signal_drought", "数据", 1))
        self.assertIn("已连续23个行动日没有选出一只股票（最近一次20261012，历史最长22天）", trigger.detail)
        self.assertIn("A/C和M已连续", trigger.detail)
        self.assertIn("A 20261009、C 无、M 20261012", trigger.detail)

    def test_shadow_windows_and_missed_gain(self) -> None:
        values = np.concatenate([np.linspace(1.0, 2.0, 200), np.linspace(2.0, 1.4, 63)])
        triggers = shadow_triggers(values, window_3m=63, window_6m=126, fail_3m=-0.241, fail_6m=-0.194,
                                   stop_episode={"start_date": "20260916", "shadow_return": 0.30},
                                   worst_missed_gain=0.269)
        keys = {t.key: t for t in triggers}
        self.assertIn("shadow_3m", keys)
        self.assertNotIn("shadow_6m", keys)
        self.assertIn("stop_missed_gain:20260916", keys)
        self.assertFalse(keys["stop_missed_gain:20260916"].requires_review, "踏空只记入年度复核")
        self.assertEqual(shadow_triggers(values[:50], window_3m=63, window_6m=126, fail_3m=-0.241,
                                         fail_6m=-0.194, stop_episode=None, worst_missed_gain=0.269), [])

    def test_regime_stall_and_factor_health(self) -> None:
        self.assertEqual(regime_stall_triggers({"triggered": False}), [])
        stall = regime_stall_triggers({"triggered": True, "min_limit_up": 40, "streak": 3,
                                       "months": ["202609", "202610", "202611"]})
        self.assertEqual(stall[0].key, "regime_stall")
        health = factor_health_triggers({
            "A": {"triggered": True, "value": -0.0005, "months_below": 2, "line": 0.0054, "samples": 219},
            "C": {"triggered": False, "value": 0.0167},
        })
        self.assertEqual([t.key for t in health], ["factor_health:A"])

    def test_live_loss_streak_needs_three_losing_months_with_trades(self) -> None:
        losing = [("202607", 49446.0, 10), ("202608", -46945.0, 7), ("202609", -12025.0, 5), ("202610", -3000.0, 2)]
        triggers = live_loss_streak_triggers(losing, need_months=3)
        self.assertEqual(triggers[0].key, "live_loss_streak:202608")
        self.assertIn("连续3个月亏损", triggers[0].detail)
        self.assertEqual(live_loss_streak_triggers(losing[:3], need_months=3), [])
        idle = [("202608", -46945.0, 7), ("202609", -12025.0, 5), ("202610", 0.0, 0)]
        self.assertEqual(live_loss_streak_triggers(idle, need_months=2), [], "空仓月份不算亏损月")

    def test_monthly_realized_pnl_fills_empty_months(self) -> None:
        completed = pd.DataFrame({"exit_date": ["20260803", "20260821", "20260902"], "net_pnl": [-5244.0, -33366.0, -3924.0]})
        self.assertEqual(monthly_realized_pnl(completed, ["202607", "202608", "202609"]),
                         [("202607", 0.0, 0), ("202608", -38610.0, 2), ("202609", -3924.0, 1)])

    def test_alignment_catches_missing_extra_stop_day_and_retired_leg(self) -> None:
        replay = pd.DataFrame([
            {"action_date": "20261012", "ts_code": "000001.SZ", "strategy_leg": "A", "position_opened": True},
            {"action_date": "20261013", "ts_code": "000002.SZ", "strategy_leg": "C", "position_opened": True},
            {"action_date": "20261014", "ts_code": "000003.SZ", "strategy_leg": "E", "position_opened": False},
            {"action_date": "20261015", "ts_code": "000004.SZ", "strategy_leg": "A", "position_opened": True},
            {"action_date": "20260930", "ts_code": "000009.SZ", "strategy_leg": "A", "position_opened": True},
        ])
        live = pd.DataFrame([
            {"entry_date": "20261012", "ts_code": "000001.SZ", "strategy_leg": "A"},
            {"entry_date": "20261014", "ts_code": "000003.SZ", "strategy_leg": "E"},
            {"entry_date": "20261015", "ts_code": "300001.SZ", "strategy_leg": "D"},
            {"entry_date": "20261016", "ts_code": "300002.SZ", "strategy_leg": "D"},
            {"entry_date": "20261019", "ts_code": "600001.SH", "strategy_leg": "C"},
        ])
        keys = [t.key for t in alignment_triggers(replay, live, stop_dates={"20261019"},
                                                   start="20261001", end="20261031")]
        self.assertEqual(keys, [
            "alignment:missing:20261013:000002.SZ",
            "alignment:missing:20261015:000004.SZ",
            "alignment:extra:20261014:000003.SZ",
            "alignment:extra:20261015:300001.SZ",
            "alignment:extra:20261016:300002.SZ",
            "alignment:stop_day:20261019:600001.SH",
        ])

    def test_check_failure_is_a_trigger_not_silence(self) -> None:
        trigger = check_failure_trigger("因子健康", "KeyError: 'value'")
        self.assertEqual(trigger.category, "检查失效")
        self.assertTrue(trigger.requires_review)


class PushPlanTests(unittest.TestCase):
    A = ReviewTrigger("factor_health:A", "策略逻辑", "A腿跌破")
    S = ReviewTrigger("shadow_3m", "策略逻辑", "影子账近3个月-25%")
    GAIN = ReviewTrigger("stop_missed_gain:20261001", "停手参数", "踏空+30%", requires_review=False,
                         action="记入复核记录")

    def _plan(self, triggers, state, today, **kwargs):
        return plan_push(triggers, state, today=today, open_dates=OPEN_DATES, remind_every_open_days=5, **kwargs)

    def test_new_condition_alerts_then_reminds_every_five_open_days_then_clears(self) -> None:
        first = self._plan([self.S], {}, "20261012")
        self.assertEqual(first.kind, "alert")
        self.assertIn("请发起甲·临时复核", first.title)
        self.assertIn("甲·临时复核", first.body)
        self.assertEqual(self._plan([self.S], first.state, "20261013").kind, "")
        self.assertEqual(self._plan([self.S], first.state, "20261016").kind, "")
        reminder = self._plan([self.S], first.state, "20261019")
        self.assertEqual(reminder.kind, "reminder")
        self.assertIn("仍需", reminder.title)
        self.assertIn("自20261012起", reminder.body)
        cleared = self._plan([], reminder.state, "20261020")
        self.assertEqual(cleared.kind, "cleared")
        self.assertEqual(self._plan([], cleared.state, "20261021").kind, "")

    def test_another_condition_appearing_alerts_immediately(self) -> None:
        first = self._plan([self.S], {}, "20261012")
        second = self._plan([self.S, self.A], first.state, "20261013")
        self.assertEqual(second.kind, "alert")
        self.assertIn("【策略逻辑·新】A腿跌破", second.body)

    def test_acknowledged_condition_is_not_repeated_but_listed_when_others_fire(self) -> None:
        ack = {"factor_health:A": "2026-09-30已复核：维持"}
        self.assertEqual(self._plan([self.A], {}, "20261012", acknowledged=ack).kind, "")
        plan = self._plan([self.A, self.S], {}, "20261013", acknowledged=ack)
        self.assertEqual(plan.kind, "alert")
        self.assertIn("1项触发", plan.title)
        self.assertIn("另有已复核、仍在观察：A腿跌破（2026-09-30已复核：维持）", plan.body)

    def test_annual_input_only_is_labelled_as_record_not_review(self) -> None:
        plan = self._plan([self.GAIN], {}, "20261012")
        self.assertEqual(plan.kind, "alert")
        self.assertIn("需记录事项", plan.title)
        self.assertNotIn("请发起", plan.title)

    def test_acknowledgement_expires_on_recheck_date(self) -> None:
        entries = [{"key": "factor_health:A", "reviewed_on": "2026-09-30", "conclusion": "维持", "recheck_by": "2027-01-02"}]
        self.assertIn("factor_health:A", active_acknowledgements(entries, "20261231"))
        self.assertEqual(active_acknowledgements(entries, "20270104"), {})
        self.assertEqual(active_acknowledgements([{"key": "x"}], "20261012"), {}, "没有复查日期的登记无效")


def _load_update_module():
    spec = importlib.util.spec_from_file_location("update_equity_curve_stop", ROOT / "scripts" / "update_equity_curve_stop.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class DailyCheckTests(unittest.TestCase):
    """⑬每日检查：推送失败下次重发；检查自己失败也推送。"""

    def setUp(self) -> None:
        self.module = _load_update_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = Path(self.tmp.name) / "review_state.json"
        dates = pd.bdate_range("2026-01-01", "2026-10-12").strftime("%Y%m%d").tolist()
        values = np.concatenate([np.linspace(1.0, 2.0, len(dates) - 63), np.linspace(2.0, 1.4, 63)])
        self.shadow = {"nav": pd.Series(values, index=dates)}
        self.config = {
            "equity_curve_stop": {"weekly_report": {"enabled": True}},
            "review_triggers": {"enabled": True, "alignment_start_date": "", "remind_every_open_days": 5,
                                "state_path": str(self.state_path), "acknowledged": []},
        }
        self.settings = SimpleNamespace(ma_window=60, lag_trading_days=6, work_dir=Path(self.tmp.name))
        self.calendar = Path(self.tmp.name) / "cal.csv"
        pd.DataFrame({"cal_date": dates, "is_open": 1}).to_csv(self.calendar, index=False)
        empty = pd.DataFrame(columns=["exit_date", "net_pnl"])
        self.live = patch.object(self.module, "_live_trades", return_value=(empty, empty))
        self.live.start()
        self.addCleanup(self.live.stop)
        self.stall = patch.object(self.module, "compute_regime_stall", return_value={"triggered": False})
        self.stall.start()
        self.addCleanup(self.stall.stop)
        self.coverage = patch.object(self.module, "pool_coverage_inputs", return_value=(50, 60.0))
        self.coverage_inputs = self.coverage.start()
        self.addCleanup(self.coverage.stop)

    def _run(self, notify_result=True, factor_error=""):
        with patch.object(self.module, "notify", return_value=notify_result) as notify:
            ok = self.module.run_review_trigger_check(
                self.config, self.settings, self.shadow, self.calendar, "20261012",
                Path(self.tmp.name) / "sentiment.csv", {}, factor_error,
            )
        return ok, notify

    def test_failed_push_leaves_state_untouched_so_next_day_retries(self) -> None:
        ok, notify = self._run(notify_result=False)
        self.assertFalse(ok)
        notify.assert_called_once()
        self.assertIn("请发起甲·临时复核", notify.call_args.args[0])
        self.assertFalse(self.state_path.exists())
        ok, notify = self._run(notify_result=True)
        self.assertTrue(ok)
        notify.assert_called_once()
        self.assertEqual(json.loads(self.state_path.read_text(encoding="utf-8"))["active_keys"], ["shadow_3m"])
        ok, notify = self._run()
        notify.assert_not_called()

    def test_check_failure_is_pushed(self) -> None:
        self.shadow = {"nav": pd.Series([1.0, 1.0, 1.0], index=["20261008", "20261009", "20261012"])}
        _ok, notify = self._run(factor_error="ValueError: 研究池缺列")
        self.assertIn("检查失效", notify.call_args.args[1])
        self.assertIn("因子健康没算成", notify.call_args.args[1])

    def test_live_summary_unreadable_is_pushed(self) -> None:
        self.shadow = {"nav": pd.Series([1.0, 1.0, 1.0], index=["20261008", "20261009", "20261012"])}
        with patch.object(self.module, "_live_trades", side_effect=FileNotFoundError("汇总不存在")):
            _ok, notify = self._run()
        self.assertIn("实盘成交汇总没算成", notify.call_args.args[1])

    def test_alignment_uses_ace_m_rules_and_raw_data_for_m_reference(self) -> None:
        self.config["review_triggers"].update(alignment_start_date="20261001", ace_m_start_date="20261113")
        missed = ReviewTrigger("alignment:missing:20261012:000001.SZ", "实盘执行", "20261012漏单")
        with patch("src.live_alignment.run_alignment", return_value=[missed]) as run:
            _ok, notify = self._run()
        kwargs = run.call_args.kwargs
        self.assertEqual((kwargs["start"], kwargs["end"], kwargs["ace_m_start"]), ("20261001", "20261012", "20261113"))
        self.assertEqual(kwargs["raw_dir"], self.module.PROJECT_ROOT / "data" / "raw")
        self.assertIn("20261012漏单", notify.call_args.args[1])

    def test_m_slippage_is_checked_with_alignment(self) -> None:
        self.config["review_triggers"].update(alignment_start_date="20260921", ace_m_start_date="20260921")
        days = pd.bdate_range("2026-09-21", periods=10).strftime("%Y%m%d").tolist()
        live = pd.DataFrame([{"entry_date": day, "ts_code": "30%04d.SZ" % i, "strategy_leg": "M",
                              "execution_status": "已平仓", "entry_vwap": 10.2, "benchmark_open": 10.0,
                              "exit_vwap": 10.8, "benchmark_close": 11.0, "total_slippage_bps": 385.0}
                             for i, day in enumerate(days)])
        empty = pd.DataFrame(columns=["exit_date", "net_pnl"])
        with patch.object(self.module, "_live_trades", return_value=(live, empty)), \
                patch("src.live_alignment.run_alignment", return_value=[]):
            _ok, notify = self._run()
        self.assertIn("M最近10笔", notify.call_args.args[1])
        self.assertIn("+3.85%", notify.call_args.args[1])

    def test_ace_slippage_is_checked_with_alignment_from_the_jia_start(self) -> None:
        self.config["review_triggers"].update(alignment_start_date="20260921", ace_m_start_date="20261113")
        days = pd.bdate_range("2026-09-21", periods=12).strftime("%Y%m%d").tolist()
        rows = [{"entry_date": day, "ts_code": "60%04d.SH" % i, "strategy_leg": "AC"[i % 2],
                 "execution_status": "已平仓", "entry_vwap": 10.1, "benchmark_open": 10.0,
                 "exit_vwap": 10.9, "benchmark_close": 11.0, "total_slippage_bps": 150.0}
                for i, day in enumerate(days)]
        rows.append(dict(rows[0], strategy_leg="L", total_slippage_bps=900.0))  # L独立统计
        rows.append(dict(rows[-2], strategy_leg="E", total_slippage_bps=900.0))  # E 2026-12-18删除，旧E单不计入
        live = pd.DataFrame(rows)
        empty = pd.DataFrame(columns=["exit_date", "net_pnl"])
        with patch.object(self.module, "_live_trades", return_value=(live, empty)), \
                patch("src.live_alignment.run_alignment", return_value=[]):
            _ok, notify = self._run()
        body = notify.call_args.args[1]
        self.assertIn("A/C最近10笔（20260923~20261006买入）实盘平均双边滑点+1.50%，超过报警线1.2%", body)
        self.assertNotIn("M最近", body)

    def test_pool_coverage_is_checked_outside_qmt_only(self) -> None:
        self.coverage_inputs.return_value = (2, 82.0)
        self._run()
        self.coverage_inputs.assert_not_called()  # QMT内（起始日留空）不做
        self.config["review_triggers"].update(alignment_start_date="20260921")
        with patch("src.live_alignment.run_alignment", return_value=[]):
            _ok, notify = self._run()
        self.coverage_inputs.assert_called_once_with(Path(self.tmp.name), "20261012")
        self.assertIn("20261012研究池只有2只涨停股，全市场82只", notify.call_args.args[1])

    def test_pool_coverage_inputs_count_the_signal_day(self) -> None:
        self.coverage.stop()
        root = Path(self.tmp.name)
        pd.DataFrame({"trade_date": ["20261009"] * 3 + ["20261012"] * 2, "ts_code": list("abcde")}).to_csv(
            root / "strict_feature_pool.csv", index=False)
        pd.DataFrame({"trade_date": ["20261009", "20261012"], "limit_up_count": [70, 64]}).to_csv(
            root / "market_sentiment.csv", index=False, encoding="utf-8-sig")
        self.assertEqual(self.module.pool_coverage_inputs(root, "20261012"), (2, 64.0))
        self.assertEqual(self.module.pool_coverage_inputs(root, "20261013"), (0, None))
        self.coverage.start()

    def test_three_tier_warnings_run_outside_qmt_with_escalation(self) -> None:
        self.config["review_triggers"].update(alignment_start_date="20260921", ace_m_start_date="20260921")
        self.config["strategy_warnings"] = {"enabled": True}
        final = ReviewTrigger("warn3:leg:A", "终极·建议停止交易", "A腿单独按规则最近12个月-55.0%", tier=3, scope="A腿",
                              action="建议先暂停交易")
        with patch("src.live_alignment.run_alignment", return_value=[]), \
                patch("src.strategy_warnings.run_strategy_warnings", return_value=([final], {})) as run, \
                patch("src.strategy_warnings.escalate", side_effect=lambda t, *a, **k: list(t)) as escalate:
            _ok, notify = self._run()
        self.assertEqual(run.call_args.kwargs["raw_dir"], self.module.PROJECT_ROOT / "data" / "raw")
        self.assertEqual(run.call_args.kwargs["today"], "20261012")
        escalate.assert_called_once()
        self.assertEqual(notify.call_args.args[0], "⛔ 终极警告：程序和策略已经走坏，建议停止交易、优化策略（A腿）")

    def test_three_tier_warnings_not_run_when_alignment_is_off(self) -> None:
        self.config["strategy_warnings"] = {"enabled": True}
        with patch("src.strategy_warnings.run_strategy_warnings") as run, patch("src.strategy_warnings.escalate") as escalate:
            self._run()
        run.assert_not_called()
        escalate.assert_not_called()

    def test_formal_config_enables_daily_check_and_registers_a_review(self) -> None:
        config = json.loads((ROOT / "config" / "config.json").read_text(encoding="utf-8"))
        section = config["review_triggers"]
        self.assertTrue(section["enabled"])
        self.assertEqual(section["alignment_start_date"], "20260921")
        self.assertEqual(section["ace_m_start_date"], "20261113", "ACE+M第一个行动日起按新口径对账")
        self.assertEqual((section["m_slippage_trades"], section["m_slippage_limit_pct"]), (10, 1.5))
        self.assertEqual((section["ace_slippage_trades"], section["ace_slippage_limit_pct"]), (10, 1.0),
                         "2026-12-18删除E后按A/C重算（含E时1.2）")
        self.assertEqual((section["pool_coverage_min_ratio"], section["pool_coverage_min_limit_up"]), (0.3, 10))
        warnings = config["strategy_warnings"]
        self.assertTrue(warnings["enabled"])
        # ACE+M框架（回滚用）的冻结线；E 2026-12-18删除后按A/C重算（见docs/warning_baselines_20261218.md）。
        self.assertEqual(warnings["middle"], {"M": 0.0, "combo_drawdown": -0.275})
        self.assertEqual(warnings["final"], {"A": -0.507, "C": -0.709, "shadow_drawdown": -0.538,
                                             "combo_drawdown": -0.5})
        self.assertEqual((warnings["factor_health_months"], warnings["relative_days"], warnings["escalate_open_days"]),
                         (4, 20, 60))
        self.assertEqual(warnings["signal_gap_days"], 22, "2020-04-21以后回放里全部腿最长22个行动日没有信号")
        self.assertEqual(section["live_loss_months"], 3)
        ack = active_acknowledgements(section["acknowledged"], "20261012")
        # 2026-12-03临时复核（L首选920092.BJ漏单，执行问题已修复）登记到年度复核2027-01-02
        self.assertEqual(list(ack), ["factor_health:A", "shadow_3m", "warn2:leg:A", "warn2:leg:M", "warn2:all",
                                     "m_early:window", "m_solo_early:window", "alignment:l_missing:20261203:920092.BJ"])
        # 2026-11-11临时复核登记的3个月线到2026-12-11复查日恢复提醒，A腿两项、M和全部策略的登记仍在
        self.assertEqual(list(active_acknowledgements(section["acknowledged"], "20261211")),
                         ["factor_health:A", "warn2:leg:A", "warn2:leg:M", "warn2:all",
                          "m_early:window", "m_solo_early:window", "alignment:l_missing:20261203:920092.BJ"])
        # 2026-12-25临时复核：M单独最近10笔（主因中创环保一笔）同样登记到2027-04-03
        # 2026-12-23年度复核（提前做）：仍在触发的A两项和组合内M最近10笔延到2027-04-03季度体检；已经不触发的三项
        # （组合内M旧口径、全部策略、12-03漏单）不延，免得M改看单独回放以后新的警告被旧登记盖住
        self.assertEqual(list(active_acknowledgements(section["acknowledged"], "20270104")),
                         ["factor_health:A", "warn2:leg:A", "m_early:window", "m_solo_early:window"])
        self.assertEqual(list(active_acknowledgements(section["acknowledged"], "20270403")), [])

    def test_m_window_review_is_specific_and_expires_at_april_checkup(self):
        config = json.loads((ROOT / "config" / "config.json").read_text(encoding="utf-8"))
        entries = config["review_triggers"]["acknowledged"]
        self.assertEqual([i["reviewed_on"] for i in entries if i["key"] == "m_early:window"], ["2026-12-23"])
        for day in ("20261223", "20270402"):
            active = active_acknowledgements(entries, day)
            self.assertIn("m_early:window", active)
            self.assertNotIn("m_early:streak", active)

    def test_m_solo_window_review_is_specific_and_expires_at_april_checkup(self):
        """2026-12-25临时复核只登记“最近10笔”，M单独连亏照常提醒。"""
        config = json.loads((ROOT / "config" / "config.json").read_text(encoding="utf-8"))
        entries = config["review_triggers"]["acknowledged"]
        self.assertEqual([i["reviewed_on"] for i in entries if i["key"] == "m_solo_early:window"], ["2026-12-25"])
        for day in ("20261228", "20270402"):
            active = active_acknowledgements(entries, day)
            self.assertIn("m_solo_early:window", active)
            self.assertNotIn("m_solo_early:streak", active)
        for key in ("m_early:window", "m_solo_early:window"):
            self.assertNotIn(key, active_acknowledgements(entries, "20270403"))


class WeeklyReportAcknowledgementTests(unittest.TestCase):
    """周报与每日检查同一口径：已复核的条件单列“仍在观察”，不再每周要求复核。"""

    def test_acknowledged_factor_health_is_watched_not_failure(self) -> None:
        from src.equity_curve_stop import format_weekly_report, load_weekly_report_settings, weekly_report_payload

        settings = load_weekly_report_settings({"equity_curve_stop": {"weekly_report": {"enabled": True}}})
        dates = pd.bdate_range("2026-01-01", periods=200).strftime("%Y%m%d").tolist()
        nav = np.linspace(1.0, 2.0, 200)
        health = {"A": {"triggered": True, "value": -0.0005, "months_below": 2, "need_months": 2,
                        "line": 0.0054, "samples": 219}}
        payload = weekly_report_payload(dates, nav, {"action_date": "20261231", "allowed": True}, settings,
                                        ma_window=60, lag=6, factor_health=health,
                                        acknowledged={"factor_health:A": "2026-09-30已复核：维持"})
        self.assertEqual(payload["failures"], [])
        body = format_weekly_report(payload)[1]
        self.assertNotIn("请在Claude发送", body)
        self.assertIn("已复核、仍在观察：A腿", body)
        plain = weekly_report_payload(dates, nav, {"action_date": "20261231", "allowed": True}, settings,
                                      ma_window=60, lag=6, factor_health=health)
        self.assertEqual(len(plain["failures"]), 1)


class DaemonPipelineAlertTests(unittest.TestCase):
    """⑬被杀或没跑到时，脚本自己发不出告警，必须由daemon补报。"""

    def setUp(self) -> None:
        from scripts import trading_daemon

        self.daemon = trading_daemon

    def test_stale_decision_is_alerted_once_with_failed_steps(self) -> None:
        with patch_daemon("_equity_curve_stop_decision_fresh", return_value=(False, "20261013")), \
                patch_daemon("_notify_once_per", return_value=True) as alert:
            self.daemon._alert_if_stop_decision_stale("20261012", ["⑬ 方案甲停手门禁（影子净值→次日判定）"])
        alert.assert_called_once()
        self.assertEqual(alert.call_args.args[0], "equity_curve_stop_decision_stale:20261012")
        self.assertIn("没有更新", alert.call_args.args[2])
        self.assertIn("临时复核触发检查也没有执行", alert.call_args.args[3])

    def test_fresh_decision_is_silent(self) -> None:
        with patch_daemon("_equity_curve_stop_decision_fresh", return_value=(True, "20261013")), \
                patch_daemon("_notify_once_per") as alert:
            self.daemon._alert_if_stop_decision_stale("20261012", [])
        alert.assert_not_called()

    def test_pipeline_not_completed_by_cutoff_is_alerted(self) -> None:
        with patch_daemon("_equity_curve_stop_decision_fresh", return_value=(False, "20261013")), \
                patch_daemon("_notify", return_value=True) as notify:
            self.daemon._alert_post_market_not_completed("20261012", 23)
        self.assertIn("仍未完成", notify.call_args.args[1])
        self.assertIn("fail-closed", notify.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
