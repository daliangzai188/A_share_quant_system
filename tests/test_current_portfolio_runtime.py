from __future__ import annotations

import json
import datetime
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, patch

import pandas as pd

if "dotenv" not in sys.modules:
    stub = ModuleType("dotenv")
    stub.load_dotenv = lambda *args, **kwargs: False  # type: ignore[attr-defined]
    sys.modules["dotenv"] = stub

from scripts import run_strategy_e_signal, trading_daemon
from tests.daemon_testing import patch_daemon
from src.daemon import reports as daemon_reports
from src.combined_live_engine import CombinedLiveEngine
from research.live_certification import validate_live_certification


def make_engine(
    *,
    positions: list[dict] | None = None,
    ac_leg: str | None = None,
    with_e: bool = False,
) -> CombinedLiveEngine:
    engine = object.__new__(CombinedLiveEngine)
    engine.project_root = Path(__file__).resolve().parents[1]
    engine.compute_e_preview = lambda _today: {"has_candidate": False}
    engine.config = {
        "trade_mode": "backtest",
        "position": {"initial_cash": 500_000},
        "live_trade": {"max_single_order_amount": 0},
        "active_strategy_profile": {"mode": 1, "mode_name": "A_C_E"},
    }
    engine.load_positions = lambda: list(positions or [])
    if ac_leg:
        orders = pd.DataFrame(
            [{
                "strategy_leg": ac_leg,
                "side": "BUY",
                "ts_code": "000001.SZ",
                "name": f"测试{ac_leg}",
                "planned_order_date": "20260803",
                "reference_price": 10.0,
                "round_lot_shares": 10_000,
                "estimated_shares": 10_000,
            }]
        )
    else:
        orders = pd.DataFrame()
    engine.load_latest_abc_orders = lambda: (Path("orders.csv"), orders.copy())
    engine.load_yesterday_e_signal = lambda _today: (
        {
            "signal_date": "20260731",
            "ts_code": "300002.SZ",
            "name": "测试E",
            "limit_close": 10.0,
            "exit_offset": 2,
        }
        if with_e else None
    )
    engine.load_today_e_signal = lambda _today: None
    engine.active_strategy_mode = lambda: 1
    engine.active_strategy_name = lambda: "A_C_E"
    engine.is_b_strategy_removed = lambda: True
    return engine


class CurrentPortfolioRuntimeTests(unittest.TestCase):
    @staticmethod
    def _formal_buy_order(**overrides: object) -> pd.DataFrame:
        row: dict[str, object] = {
            "strategy_leg": "A",
            "side": "BUY",
            "ts_code": "000001.SZ",
            "signal_date": "20260831",
            "planned_order_date": "20260901",
            "planned_action": "PLAN_BUY_T1_OPEN",
        }
        row.update(overrides)
        return pd.DataFrame([row])

    def test_formal_buy_order_contract_accepts_only_today_t1_plan(self) -> None:
        with patch_daemon(
            "today_beijing",
            return_value=datetime.date(2026, 9, 1),
        ):
            selected = trading_daemon._select_unique_buy_order_for_action(
                self._formal_buy_order(),
                "ALLOW_ABC_BUY_PREVIEW",
                context="测试正式计划契约",
            )

        self.assertEqual(len(selected), 1)
        self.assertEqual(selected.iloc[0]["ts_code"], "000001.SZ")

    def test_final_summary_does_not_block_after_broker_confirmed_absent(self) -> None:
        """券商三次完整快照确认空仓后，closed记录不得继续触发“旧仓未清”。"""
        confirmed_closed = {
            "ts_code": "603139.SH",
            "strategy_leg": "C",
            "status": "closed",
            "shares": 2_200,
            "sell_price": 0.0,
            "exit_fills_by_date": {},
            "ghost_cleared_at": "2026-09-02 11:14:31",
            "ghost_clear_source": "逐票同步-账户心跳",
            "ghost_clear_reason": "QMT连续3次完整且资产自洽的账户/持仓快照确认无此股票",
            "broker_confirmed_absent": True,
            "broker_confirmed_absent_at": "2026-09-02 11:14:31",
        }

        blocked = trading_daemon._local_position_blocks_open_plan_broadcast(
            [confirmed_closed],
            "20260903",
        )

        self.assertFalse(blocked)
        summary_logger = MagicMock()
        with patch_daemon(
            "load_positions", return_value=[confirmed_closed]
        ), patch_daemon(
            "_load_e_signal_for_signal_date", return_value=None
        ), patch_daemon(
            "load_json_config", return_value={}
        ), patch_daemon(
            "logger", return_value=summary_logger
        ):
            trading_daemon._log_final_decision_summary(
                "20260902",
                "20260903",
                pd.DataFrame(),
            )

        summary = summary_logger.info.call_args.args[0]
        self.assertIn("判定：账户无旧策略仓，A/C/E均无开仓计划", summary)
        self.assertNotIn("有旧策略仓尚未实际清空", summary)

    def test_final_summary_keeps_unconfirmed_recent_ghost_fail_closed(self) -> None:
        """没有三次完整快照证据的近期疑似误清记录仍须保持安全阻断。"""
        unconfirmed_ghost = {
            "ts_code": "603139.SH",
            "strategy_leg": "C",
            "status": "closed",
            "shares": 2_200,
            "sell_price": 0.0,
            "exit_fills_by_date": {},
            "ghost_cleared_at": "2026-09-02 11:14:31",
            "ghost_clear_source": "账户心跳",
            "ghost_clear_reason": "QMT瞬时空快照自动清理",
        }

        blocked = trading_daemon._local_position_blocks_open_plan_broadcast(
            [unconfirmed_ghost],
            "20260903",
        )

        self.assertTrue(blocked)

    def test_stale_or_same_day_signal_buy_plan_fails_closed(self) -> None:
        invalid_cases = (
            {"planned_order_date": "20260831"},
            {"planned_action": "PLAN_BUY_T0_OPEN"},
            {"signal_date": "20260901"},
            {"signal_date": ""},
        )
        with patch_daemon(
            "today_beijing",
            return_value=datetime.date(2026, 9, 1),
        ):
            for overrides in invalid_cases:
                with self.subTest(overrides=overrides):
                    selected = trading_daemon._select_unique_buy_order_for_action(
                        self._formal_buy_order(**overrides),
                        "ALLOW_ABC_BUY_PREVIEW",
                        context="测试异常计划契约",
                    )
                    self.assertTrue(selected.empty)

    def test_duplicate_same_leg_buy_plan_fails_closed(self) -> None:
        orders = pd.concat(
            [
                self._formal_buy_order(ts_code="000001.SZ"),
                self._formal_buy_order(ts_code="000002.SZ"),
            ],
            ignore_index=True,
        )
        with patch_daemon(
            "today_beijing",
            return_value=datetime.date(2026, 9, 1),
        ):
            selected = trading_daemon._select_unique_buy_order_for_action(
                orders,
                "ALLOW_ABC_BUY_PREVIEW",
                context="测试重复计划契约",
            )

        self.assertTrue(selected.empty)

    def test_current_priority_is_a_then_c_then_e(self) -> None:
        for ac_leg, with_e, expected in (
            ("A", True, "A"),
            ("C", True, "C"),
            (None, True, "E"),
            ("C", False, "C"),
        ):
            with self.subTest(expected=expected):
                engine = make_engine(ac_leg=ac_leg, with_e=with_e)
                _state, _decisions, orders = engine.build_mode1_plan("20260803")
                buys = orders[orders["side"].astype(str).str.upper().eq("BUY")]
                self.assertEqual(str(buys.iloc[0]["strategy_leg"]), expected)

    def test_retired_or_missing_leg_never_enters_ac_orders(self) -> None:
        for leg in ("D", " d ", "UNKNOWN"):
            with self.subTest(leg=leg):
                engine = make_engine(ac_leg=leg)
                _, decisions, orders = engine.build_mode1_plan("20260803")
                self.assertTrue(orders.empty)
                self.assertEqual(set(decisions["action"]), {"NO_ABC_BUY", "ALLOW_E_SIGNAL"})

        engine = make_engine(ac_leg="A")
        path, plan = engine.load_latest_abc_orders()
        engine.load_latest_abc_orders = lambda: (path, plan.drop(columns="strategy_leg"))
        _, decisions, orders = engine.build_mode1_plan("20260803")
        self.assertTrue(orders.empty)
        self.assertNotIn("ALLOW_ABC_BUY_PREVIEW", decisions["action"].tolist())

    def test_mixed_file_does_not_reactivate_retired_buy(self) -> None:
        engine = make_engine(ac_leg="A")
        path, plan = engine.load_latest_abc_orders()
        legacy = plan.assign(strategy_leg="D", ts_code="000002.SZ")
        engine.load_latest_abc_orders = lambda: (path, pd.concat([plan, legacy], ignore_index=True))
        _, decisions, orders = engine.build_mode1_plan("20260803")
        self.assertEqual(orders["strategy_leg"].tolist(), ["A"])
        self.assertNotIn("D", decisions["strategy_leg"].tolist())

    def test_startup_recovery_restores_e_retry(self) -> None:
        """盘中重启有 E 候选时恢复 E 自己的重试。"""

        frozen_now = datetime.datetime(
            2026, 8, 24, 10, 0, tzinfo=trading_daemon.BEIJING_TZ
        )
        decisions = pd.DataFrame([{
            "action": "ALLOW_E_BUY",
            "strategy_leg": "E",
            "side": "BUY",
        }])
        orders_path = Path("e_orders.csv")
        with (
            patch_daemon("now_beijing", return_value=frozen_now),
            patch_daemon("is_trade_day", return_value=True),
            patch_daemon("load_pending_buys", return_value=[]),
            patch_daemon("_pov_active_today", return_value=False),
            patch_daemon(
                "read_cached_combined_decisions",
                return_value=(decisions, orders_path),
            ),
            patch_daemon("_e_retry_running", return_value=False),
            patch_daemon("_start_e_retry_thread") as start_e,
            patch_daemon("logger", return_value=MagicMock()),
        ):
            trading_daemon.startup_catchup_opening_buy()

        start_e.assert_called_once()
        self.assertEqual(start_e.call_args.args[0], orders_path)
        self.assertIs(start_e.call_args.args[1], decisions)

    def test_blocked_e_run_records_priority_and_counterfactual_candidate_result(self) -> None:
        """A阻断正式信号后，E候选仍应独立计算并写入可审计字段。"""

        with (
            patch.object(
                run_strategy_e_signal,
                "inspect_blocked_e_candidates",
                return_value=(0, "E只读候选检查为0只，即使账户空仓也不会触发", None),
            ),
            patch.object(run_strategy_e_signal, "save_run_status") as save_status,
        ):
            run_strategy_e_signal.finish_occupied_without_e_signal(
                "20260821",
                "A今日已生成计划委托（腿序A>C>E），E不触发",
                dry_run=False,
            )

        kwargs = save_status.call_args.kwargs
        self.assertEqual(kwargs["candidate_count"], 0)
        self.assertEqual(kwargs["candidate_check_status"], "CALCULATED")
        self.assertEqual(kwargs["counterfactual_e_status"], "NO_CANDIDATE")
        self.assertIn("A今日已生成计划委托", kwargs["priority_blocker"])

    def test_e_signal_and_candidate_audit_require_v14_factor_values(self) -> None:
        """正式信号和候选审计必须保留V14排序及联合门禁证据。"""

        candidate = pd.Series(
            {
                "ts_code": "300001.SZ",
                "name": "测试股票",
                "market_segment": "chi_next",
                "segment_retreat_state_bucket": "neutral",
                "scenario": "test",
                "scenario_rank": 1,
                "exit_rule": "fixed_t2_close",
                "turnover_rate": 12.0,
                "amount_ratio_1d": 1.5,
                "amount_ratio_bucket": "1_2_2",
                "open_times_bucket": "1",
                "fd_amount_to_circ_mv": 0.008,
                "_e_rank_turnover_rate": 1.0,
                "_e_rank_fd_amount_to_circ_mv": 0.5,
                "_e_final_score": 0.75,
            }
        )
        signal = run_strategy_e_signal.build_signal("20260821", candidate, {})
        self.assertEqual(signal["turnover_rate"], 12.0)
        self.assertEqual(signal["amount_ratio_1d"], 1.5)
        self.assertEqual(signal["fd_amount_to_circ_mv"], 0.008)
        self.assertEqual(signal["final_ranking_score"], 0.75)

        missing = candidate.drop(labels=["fd_amount_to_circ_mv"])
        with self.assertRaisesRegex(RuntimeError, "fd_amount_to_circ_mv"):
            run_strategy_e_signal.build_signal("20260821", missing, {})

        with tempfile.TemporaryDirectory(prefix="e_candidate_audit_") as temp_dir:
            with patch.object(run_strategy_e_signal, "OUTPUT_DIR", Path(temp_dir)):
                path = run_strategy_e_signal.save_candidates(
                    "20260821",
                    pd.DataFrame([candidate]),
                    dry_run=False,
                )
            saved = pd.read_csv(path)
        self.assertTrue(
            {
                "turnover_rate",
                "amount_ratio_1d",
                "fd_amount_to_circ_mv",
                "amount_ratio_bucket",
                "open_times_bucket",
                "_e_rank_turnover_rate",
                "_e_rank_fd_amount_to_circ_mv",
                "_e_final_score",
            }.issubset(saved.columns)
        )

    def test_e_status_log_distinguishes_a_block_from_no_candidate(self) -> None:
        """播报必须明确：A阻断存在，但E候选也确实已单独算成0只。"""

        run = {
            "signal_date": "20260821",
            "status": "NO_SIGNAL_OCCUPIED",
            "reason": "A今日已生成计划委托；E只读候选检查为0只",
            "priority_blocker": "A今日已生成计划委托（腿序A>C>E），E不触发",
            "candidate_check_status": "CALCULATED",
            "counterfactual_e_status": "NO_CANDIDATE",
            "candidate_count": 0,
        }
        log = MagicMock()
        with (
            patch_daemon("_load_e_signal_for_signal_date", return_value=None),
            patch_daemon("_json_signal_has_date", return_value=False),
            patch_daemon("signal_run_by_signal_date", return_value=run),
            patch_daemon("logger", return_value=log),
        ):
            trading_daemon._log_e_signal_status("20260821")

        template, *args = log.info.call_args.args
        message = template % tuple(args)
        self.assertIn("优先级结论=A今日已生成计划委托", message)
        self.assertIn("E候选检查=已独立计算，结果=无候选（0只）", message)
        self.assertIn("即使没有上游策略占用，E也不会触发", message)

    def test_e_candidate_count_does_not_fallback_to_stale_csv_after_failed_run(self) -> None:
        """当日状态存在但候选检查失败时，不能从旧CSV伪造候选数。"""

        run = {
            "signal_date": "20260821",
            "status": "NO_SIGNAL_OCCUPIED",
            "candidate_check_status": "FAILED",
        }
        with (
            patch_daemon("signal_run_by_signal_date", return_value=run),
            patch.object(pd, "read_csv") as read_csv,
        ):
            self.assertIsNone(trading_daemon._load_e_candidate_count("20260821"))
        read_csv.assert_not_called()

    def test_close_pipeline_candidate_summary_reads_artifacts_only(self) -> None:
        """候选统计只读 A/C/E 既有产物并正确识别空 CSV。"""

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ac_dir = root / "reports" / "paper_trade" / "ab_filtered_daily_ops"
            e_dir = root / "reports" / "strategy_e"
            ac_dir.mkdir(parents=True)
            e_dir.mkdir(parents=True)

            pd.DataFrame([
                {"candidate_rank": 2, "ts_code": "300002.SZ", "name": "A第二名"},
                {"candidate_rank": 1, "ts_code": "300001.SZ", "name": "A第一名"},
            ]).to_csv(ac_dir / "profile_20260821_a_candidates.csv", index=False)
            (ac_dir / "profile_20260821_c_candidates.csv").write_text(
                "", encoding="utf-8"
            )
            pd.DataFrame(columns=["ts_code", "name"]).to_csv(
                e_dir / "e_signal_20260821_candidates.csv", index=False
            )
            with patch_daemon("PROJECT_ROOT", root):
                a_item = trading_daemon._read_close_candidate_artifact("A", "20260821")
                c_item = trading_daemon._read_close_candidate_artifact("C", "20260821")
                e_item = trading_daemon._read_close_candidate_artifact("E", "20260821")

        self.assertEqual(a_item["candidate_count"], 2)
        self.assertEqual(a_item["first_candidate"], "300001.SZ A第一名")
        self.assertTrue(c_item["calculated"])
        self.assertEqual(c_item["candidate_count"], 0)
        self.assertTrue(e_item["calculated"])
        self.assertEqual(e_item["candidate_count"], 0)

    def test_close_pipeline_summary_only_reports_active_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ac_dir = root / "reports" / "paper_trade" / "ab_filtered_daily_ops"
            e_dir = root / "reports" / "strategy_e"
            ac_dir.mkdir(parents=True)
            e_dir.mkdir(parents=True)
            pd.DataFrame([
                {"candidate_rank": 1, "ts_code": "300016.SZ", "name": "北陆药业"},
            ]).to_csv(ac_dir / "profile_20260821_a_candidates.csv", index=False)
            (ac_dir / "profile_20260821_c_candidates.csv").write_text(
                "", encoding="utf-8"
            )
            pd.DataFrame(columns=["ts_code", "name"]).to_csv(
                e_dir / "e_signal_20260821_candidates.csv", index=False
            )
            log = MagicMock()
            with (
                patch_daemon("PROJECT_ROOT", root),
                patch_daemon("logger", return_value=log),
            ):
                trading_daemon._log_close_pipeline_candidate_summary("20260821")

        message = str(log.info.call_args.args[0])
        self.assertNotIn("D盘中兜底", message)
        self.assertIn("① A主策略：已计算｜候选1只｜第一名 300016.SZ 北陆药业", message)
        self.assertIn("② C强势龙头：已计算｜候选0只", message)
        self.assertIn("③ E策略：已计算｜候选0只", message)

    def test_close_pipeline_candidate_summary_pushed_once_per_signal_date(self) -> None:
        """候选统计每个信号日推送一次；推送失败下次再推；补跑同一日不重复推送。"""

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ac_dir = root / "reports" / "paper_trade" / "ab_filtered_daily_ops"
            e_dir = root / "reports" / "strategy_e"
            ac_dir.mkdir(parents=True)
            e_dir.mkdir(parents=True)
            pd.DataFrame([
                {"candidate_rank": 1, "ts_code": "301132.SZ", "name": "满坤科技"},
                {"candidate_rank": 2, "ts_code": "300002.SZ", "name": "A第二名"},
            ]).to_csv(ac_dir / "profile_20261030_a_candidates.csv", index=False)
            (ac_dir / "profile_20261030_c_candidates.csv").write_text("", encoding="utf-8")
            pd.DataFrame([
                {"candidate_rank": 1, "ts_code": "300030.SZ", "name": "阳普医疗"},
            ]).to_csv(e_dir / "e_signal_20261030_candidates.csv", index=False)
            sent: list[tuple[str, str]] = []
            results = [False, True, True]

            def fake_notify(event, title, body="", **kwargs):
                sent.append((title, body))
                return results[len(sent) - 1]

            with (
                patch_daemon("PROJECT_ROOT", root),
                patch_daemon("logger", return_value=MagicMock()),
                patch_daemon("_notify", side_effect=fake_notify),
            ):
                trading_daemon._log_close_pipeline_candidate_summary("20261030")  # 推送失败
                trading_daemon._log_close_pipeline_candidate_summary("20261030")  # 再推，成功
                trading_daemon._log_close_pipeline_candidate_summary("20261030")  # 补跑：不再推
            pushed = json.loads((root / "data" / "state" / "close_candidate_summary_pushed.json")
                                .read_text(encoding="utf-8"))

        self.assertEqual(len(sent), 2)
        title, body = sent[-1]
        self.assertEqual(title, "📋 收盘候选统计 20261030")
        self.assertIn("① A主策略：已计算｜候选2只｜第一名 301132.SZ 满坤科技", body)
        self.assertIn("② C强势龙头：已计算｜候选0只", body)
        self.assertIn("③ E策略：已计算｜候选1只｜第一名 300030.SZ 阳普医疗", body)
        self.assertNotIn("D盘中兜底", body)
        self.assertNotIn("┃", body)
        self.assertEqual(pushed["signal_dates"], ["20261030"])

    def test_opening_buy_gate_block_never_claims_pov_handoff(self) -> None:
        decisions = pd.DataFrame([{"action": "ALLOW_ABC_BUY_PREVIEW"}])
        log = MagicMock()
        with (
            patch_daemon("check_and_close_positions"),
            patch_daemon("confirm_pending_premarket_buys"),
            patch_daemon("_pov_active_today", return_value=False),
            patch_daemon("has_position_bought_today", return_value=False),
            patch_daemon("load_pending_buys", return_value=[]),
            patch_daemon(
                "load_combined_decisions",
                return_value=(decisions, Path("orders.csv")),
            ),
            patch_daemon(
                "_new_buy_execution_gate",
                return_value=(False, "认证状态=FAIL_STRICT_RELEASE_REQUIRED"),
            ),
            patch_daemon("_notify_new_buy_gate_block") as blocked_notify,
            patch_daemon("_enqueue_opening_pov_from_plan") as enqueue,
            patch_daemon("logger", return_value=log),
        ):
            trading_daemon.job_opening_buy()

        blocked_notify.assert_called_once_with(
            "09:30开盘执行",
            "认证状态=FAIL_STRICT_RELEASE_REQUIRED",
        )
        enqueue.assert_not_called()
        self.assertFalse(
            any("转09:30持久化POV" in str(call_item) for call_item in log.mock_calls)
        )

    def test_candidate_broadcast_marks_failed_buy_gate_as_non_executable(self) -> None:
        orders = pd.DataFrame([{
            "strategy_leg": "A",
            "side": "BUY",
            "ts_code": "300016.SZ",
            "name": "北陆药业",
            "round_lot_shares": 6_400,
            "reference_price": 12.53,
        }])
        frozen_now = datetime.datetime(
            2026, 8, 24, 8, 50, tzinfo=trading_daemon.BEIJING_TZ
        )
        log = MagicMock()
        previous = daemon_reports._last_final_plan
        try:
            with (
                patch.object(trading_daemon.glob, "glob", return_value=["orders.csv"]),
                patch.object(pd, "read_csv", return_value=orders),
                patch_daemon("_load_e_signal_for_signal_date", return_value=None),
                patch_daemon("load_positions", return_value=[]),
                patch_daemon("today_beijing", return_value=frozen_now.date()),
                patch_daemon("now_beijing", return_value=frozen_now),
                # 本例专门验证发布认证失败；停手门禁独立设为允许，避免依赖
                # 当前生产日期的判定文件。停手优先级另有故障回归用例覆盖。
                patch_daemon("_equity_curve_stop_block_reason", return_value=""),
                patch_daemon(
                    "_new_buy_execution_gate",
                    return_value=(False, "认证状态=FAIL_STRICT_RELEASE_REQUIRED"),
                ),
                patch_daemon("_live_plan_sizing") as sizing,
                patch_daemon("logger", return_value=log),
            ):
                trading_daemon._log_decision_chain_summary("20260821")
        finally:
            current = daemon_reports._last_final_plan
            daemon_reports._last_final_plan = previous

        self.assertEqual(
            current["execution_block_reason"],
            "认证状态=FAIL_STRICT_RELEASE_REQUIRED",
        )
        self.assertEqual(current["final_buy"]["ts_code"], "300016.SZ")
        message = str(log.info.call_args.args[0])
        self.assertIn("不开新仓", message)
        self.assertIn("新增BUY安全门禁阻断", message)
        self.assertNotIn("★ 开仓计划：", message)
        sizing.assert_not_called()

    def test_plan_notification_calls_blocked_candidate_non_executable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "open_plan_push.json"
            previous = daemon_reports._last_final_plan
            daemon_reports._last_final_plan = {
                "action_date": "20260824",
                "final_buy": {
                    "strategy": "A",
                    "ts_code": "300016.SZ",
                    "name": "北陆药业",
                },
                "execution_block_reason": "认证状态=FAIL_STRICT_RELEASE_REQUIRED",
                "hold_line": "",
                "live_sizing": None,
            }
            try:
                with patch_daemon(
                    "_PLAN_PUSH_STATE",
                    state_path,
                ), patch_daemon(
                    "_notify",
                    return_value=True,
                ) as notify, patch_daemon("_ace_gate_mode_for", return_value="FULL"):
                    trading_daemon.push_open_plan_notification("早盘")
            finally:
                daemon_reports._last_final_plan = previous

        _event, title, body = notify.call_args.args[:3]
        self.assertIn("候选不可执行", title)
        self.assertIn("FAIL_STRICT_RELEASE_REQUIRED", body)
        self.assertIn("不会自动或建议手动绕过", body)

    def test_expired_candidate_notification_rejects_late_buy(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "open_plan_push.json"
            previous = daemon_reports._last_final_plan
            daemon_reports._last_final_plan = {
                "action_date": "20260824",
                "final_buy": {
                    "strategy": "F",
                    "ts_code": "600001.SH",
                    "name": "测试候选",
                },
                "execution_expired": True,
                "execution_block_reason": "",
                "hold_line": "",
                "live_sizing": None,
            }
            try:
                with patch_daemon(
                    "_PLAN_PUSH_STATE",
                    state_path,
                ), patch_daemon(
                    "_notify",
                    return_value=True,
                ) as notify, patch_daemon("_ace_gate_mode_for", return_value="FULL"):
                    trading_daemon.push_open_plan_notification("早盘")
            finally:
                daemon_reports._last_final_plan = previous

        _event, title, body = notify.call_args.args[:3]
        self.assertIn("原候选已错过执行窗口", title)
        self.assertIn("补仓窗口已结束", body)
        self.assertIn("不追买原候选", body)

    def test_existing_position_blocks_all_new_buys(self) -> None:
        engine = make_engine(
            positions=[{
                "strategy_leg": "A",
                "status": "open",
                "ts_code": "600001.SH",
                "shares": 1000,
                "planned_exit_date": "20260803",
            }],
            ac_leg="A",
            with_e=True,
        )
        _state, decisions, orders = engine.build_mode1_plan("20260803")
        self.assertFalse(
            not orders.empty
            and orders.get("side", pd.Series(dtype=str)).astype(str).str.upper().eq("BUY").any()
        )
        self.assertIn("BLOCK_ABC_BUY", set(decisions["action"]))

    def test_certification_validator(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "cert.json").write_text(
                json.dumps({
                    "status": "PASS_WITH_RISK_ACCEPTANCE",
                    "current_executable": True,
                    "scenario": "current_a_c_e_d",
                }),
                encoding="utf-8",
            )
            check = validate_live_certification(
                root,
                {
                    "certification_summary_path": "cert.json",
                    "certification_required_status": "PASS_WITH_RISK_ACCEPTANCE",
                    "certification_expected_scenario": "current_a_c_e_d",
                },
            )
            self.assertTrue(check.ok, check.reason)

    def test_empty_ac_plan_file_is_treated_as_no_candidate_in_broadcast(self) -> None:
        log = MagicMock()
        previous = daemon_reports._last_final_plan
        try:
            with (
                patch.object(
                    trading_daemon.glob,
                    "glob",
                    return_value=["empty_planned_orders.csv"],
                ),
                patch.object(
                    pd,
                    "read_csv",
                    side_effect=pd.errors.EmptyDataError("No columns to parse from file"),
                ),
                patch_daemon(
                    "_load_e_signal_for_signal_date",
                    return_value=None,
                ),
                patch_daemon("load_positions", return_value=[]),
                patch_daemon("logger", return_value=log),
            ):
                trading_daemon._log_decision_chain_summary("20260818")
        finally:
            current = daemon_reports._last_final_plan
            daemon_reports._last_final_plan = previous

        self.assertIsNone(current["final_buy"])
        message = str(log.info.call_args.args[0])
        self.assertIn("决策优先级流程图", message)
        self.assertIn("开仓决策链", message)
        self.assertIn("最终开仓计划", message)
        self.assertIn("A/C/E均无开仓计划", message)
        log.warning.assert_not_called()

    def test_e_readonly_candidate_is_shown_when_position_blocks_formal_signal(self) -> None:
        log = MagicMock()
        previous = daemon_reports._last_final_plan

        def run_status(path: Path, _signal_date: str) -> dict:
            if "strategy_e" in str(path):
                return {
                    "signal_date": "20260820",
                    "status": "NO_SIGNAL_OCCUPIED",
                    "reason": "账户有未平仓头寸；当前持仓阻断，不生成正式信号",
                    "candidate_count": 1,
                    "candidate_ts_code": "688433.SH",
                    "candidate_name": "华曙高科",
                }
            return None

        try:
            with (
                patch.object(
                    trading_daemon.glob,
                    "glob",
                    return_value=["empty_planned_orders.csv"],
                ),
                patch.object(
                    pd,
                    "read_csv",
                    side_effect=pd.errors.EmptyDataError("No columns to parse from file"),
                ),
                patch_daemon(
                    "_load_e_signal_for_signal_date",
                    return_value=None,
                ),
                patch_daemon(
                    "signal_run_by_signal_date",
                    side_effect=run_status,
                ),
                patch_daemon(
                    "_load_candidate_csv_for_broadcast",
                    return_value=None,
                ),
                patch_daemon(
                    "load_positions",
                    return_value=[{
                        "strategy_leg": "E",
                        "status": "open",
                        "ts_code": "301211.SZ",
                        "name": "亨迪药业",
                        "shares": 15_700,
                        "planned_exit_date": "20260821",
                    }],
                ),
                patch_daemon("logger", return_value=log),
            ):
                trading_daemon._log_decision_chain_summary("20260820")
        finally:
            current = daemon_reports._last_final_plan
            daemon_reports._last_final_plan = previous

        self.assertIsNone(current["final_buy"])
        message = str(log.info.call_args.args[0])
        self.assertIn(
            "③ E策略：不触发（当前有持仓）｜候选 688433.SH 华曙高科",
            message,
        )
        self.assertIn(
            "账户空仓时首选：E策略 688433.SH 华曙高科",
            message,
        )
        log.warning.assert_not_called()

    def test_all_static_legs_show_candidate_when_current_position_blocks(self) -> None:
        log = MagicMock()
        orders = pd.DataFrame([
            {
                "strategy_leg": "A",
                "side": "BUY",
                "ts_code": "000001.SZ",
                "name": "测试A",
                "round_lot_shares": 1000,
                "reference_price": 10.0,
            }
        ])
        e_signal = {
            "planned_buy_date": "20260821",
            "allow_buy_reliable": True,
            "limit_close": 10.0,
            "position_pct": 0.825,
            "ts_code": "300001.SZ",
            "name": "测试E",
        }
        def readonly_candidate(strategy: str, _signal_date: str) -> tuple[dict | None, str]:
            if strategy == "C":
                return {
                    "strategy": "C",
                    "ts_code": "600001.SH",
                    "name": "测试C",
                }, "上游策略占用"
            return None, ""

        previous = daemon_reports._last_final_plan
        try:
            with (
                patch.object(trading_daemon.glob, "glob", return_value=["orders.csv"]),
                patch.object(pd, "read_csv", return_value=orders),
                patch_daemon(
                    "_load_e_signal_for_signal_date",
                    return_value=e_signal,
                ),
                patch_daemon(
                    "_load_readonly_candidate_for_broadcast",
                    side_effect=readonly_candidate,
                ),
                patch_daemon(
                    "load_positions",
                    return_value=[{
                        "strategy_leg": "E",
                        "status": "open",
                        "ts_code": "301211.SZ",
                        "shares": 15_700,
                        "planned_exit_date": "20260821",
                    }],
                ),
                patch_daemon("logger", return_value=log),
            ):
                trading_daemon._log_decision_chain_summary("20260820")
        finally:
            daemon_reports._last_final_plan = previous

        message = str(log.info.call_args.args[0])
        for expected in (
            "① A主策略：不触发（当前有持仓）｜候选 000001.SZ 测试A",
            "② C强势龙头：不触发（当前有持仓）｜候选 600001.SH 测试C",
            "③ E策略：不触发（当前有持仓）｜候选 300001.SZ 测试E",
        ):
            self.assertIn(expected, message)
        self.assertNotIn("D盘中兜底", message)
        log.warning.assert_not_called()


if __name__ == "__main__":
    unittest.main()
