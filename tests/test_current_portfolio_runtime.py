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

from scripts import trading_daemon
from tests.daemon_testing import patch_daemon
from src.daemon import reports as daemon_reports
from src.combined_live_engine import CombinedLiveEngine
from research.live_certification import validate_live_certification


def make_engine(
    *,
    positions: list[dict] | None = None,
    ac_leg: str | None = None,
) -> CombinedLiveEngine:
    engine = object.__new__(CombinedLiveEngine)
    engine.project_root = Path(__file__).resolve().parents[1]
    engine.config = {
        "trade_mode": "backtest",
        "position": {"initial_cash": 500_000},
        "live_trade": {"max_single_order_amount": 0},
        "active_strategy_profile": {"mode": 1, "mode_name": "A_C"},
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
    engine.active_strategy_mode = lambda: 1
    engine.active_strategy_name = lambda: "A_C"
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
        self.assertIn("判定：账户无旧策略仓，A/C均无开仓计划", summary)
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

    def test_current_priority_is_a_then_c(self) -> None:
        for ac_leg in ("A", "C"):
            with self.subTest(leg=ac_leg):
                engine = make_engine(ac_leg=ac_leg)
                _state, _decisions, orders = engine.build_mode1_plan("20260803")
                buys = orders[orders["side"].astype(str).str.upper().eq("BUY")]
                self.assertEqual(str(buys.iloc[0]["strategy_leg"]), ac_leg)
        # A/C 都没有计划时不再有任何 ACE 买入（E 于2026-12-18删除，不再补位）。
        _state, decisions, orders = make_engine().build_mode1_plan("20260803")
        self.assertTrue(orders.empty)
        self.assertEqual(set(decisions["action"]), {"NO_ABC_BUY"})

    def test_retired_or_missing_leg_never_enters_ac_orders(self) -> None:
        for leg in ("D", " d ", "E", " e ", "UNKNOWN"):
            with self.subTest(leg=leg):
                engine = make_engine(ac_leg=leg)
                _, decisions, orders = engine.build_mode1_plan("20260803")
                self.assertTrue(orders.empty)
                self.assertEqual(set(decisions["action"]), {"NO_ABC_BUY"})

        engine = make_engine(ac_leg="A")
        path, plan = engine.load_latest_abc_orders()
        engine.load_latest_abc_orders = lambda: (path, plan.drop(columns="strategy_leg"))
        _, decisions, orders = engine.build_mode1_plan("20260803")
        self.assertTrue(orders.empty)
        self.assertNotIn("ALLOW_ABC_BUY_PREVIEW", decisions["action"].tolist())

    def test_mixed_file_does_not_reactivate_retired_buy(self) -> None:
        for retired in ("D", "E"):
            with self.subTest(leg=retired):
                engine = make_engine(ac_leg="A")
                path, plan = engine.load_latest_abc_orders()
                legacy = plan.assign(strategy_leg=retired, ts_code="000002.SZ")
                engine.load_latest_abc_orders = lambda: (path, pd.concat([plan, legacy], ignore_index=True))
                _, decisions, orders = engine.build_mode1_plan("20260803")
                self.assertEqual(orders["strategy_leg"].tolist(), ["A"])
                self.assertNotIn(retired, decisions["strategy_leg"].tolist())

    def test_close_pipeline_candidate_summary_reads_artifacts_only(self) -> None:
        """候选统计只读 A/C 既有产物并正确识别空 CSV；已删除的 E 不再读取。"""

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ac_dir = root / "reports" / "paper_trade" / "ab_filtered_daily_ops"
            ac_dir.mkdir(parents=True)

            pd.DataFrame([
                {"candidate_rank": 2, "ts_code": "300002.SZ", "name": "A第二名"},
                {"candidate_rank": 1, "ts_code": "300001.SZ", "name": "A第一名"},
            ]).to_csv(ac_dir / "profile_20260821_a_candidates.csv", index=False)
            (ac_dir / "profile_20260821_c_candidates.csv").write_text(
                "", encoding="utf-8"
            )
            with patch_daemon("PROJECT_ROOT", root):
                a_item = trading_daemon._read_close_candidate_artifact("A", "20260821")
                c_item = trading_daemon._read_close_candidate_artifact("C", "20260821")
                with self.assertRaisesRegex(ValueError, "不支持的策略腿"):
                    trading_daemon._read_close_candidate_artifact("E", "20260821")

        self.assertEqual(a_item["candidate_count"], 2)
        self.assertEqual(a_item["first_candidate"], "300001.SZ A第一名")
        self.assertTrue(c_item["calculated"])
        self.assertEqual(c_item["candidate_count"], 0)

    def test_close_pipeline_summary_only_reports_active_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ac_dir = root / "reports" / "paper_trade" / "ab_filtered_daily_ops"
            ac_dir.mkdir(parents=True)
            pd.DataFrame([
                {"candidate_rank": 1, "ts_code": "300016.SZ", "name": "北陆药业"},
            ]).to_csv(ac_dir / "profile_20260821_a_candidates.csv", index=False)
            (ac_dir / "profile_20260821_c_candidates.csv").write_text(
                "", encoding="utf-8"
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
        self.assertNotIn("E策略", message)
        self.assertIn("③ M 20cm强势接力", message)

    def test_close_pipeline_candidate_summary_pushed_once_per_signal_date(self) -> None:
        """候选统计每个信号日推送一次；推送失败下次再推；补跑同一日不重复推送。"""

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ac_dir = root / "reports" / "paper_trade" / "ab_filtered_daily_ops"
            ac_dir.mkdir(parents=True)
            pd.DataFrame([
                {"candidate_rank": 1, "ts_code": "301132.SZ", "name": "满坤科技"},
                {"candidate_rank": 2, "ts_code": "300002.SZ", "name": "A第二名"},
            ]).to_csv(ac_dir / "profile_20261030_a_candidates.csv", index=False)
            (ac_dir / "profile_20261030_c_candidates.csv").write_text("", encoding="utf-8")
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
        self.assertEqual(title, "📋 收盘候选统计 20261030（初选待审核）")
        self.assertIn("① A主策略：已计算｜候选2只｜第一名 301132.SZ 满坤科技", body)
        self.assertIn("② C强势龙头：已计算｜候选0只", body)
        self.assertNotIn("E策略", body)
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
        # E（2026-12-18删除）的旧仓与A一样算ACE持仓，清仓前一律不开新仓。
        for held_leg in ("A", "E"):
            with self.subTest(held_leg=held_leg):
                engine = make_engine(
                    positions=[{
                        "strategy_leg": held_leg,
                        "status": "open",
                        "ts_code": "600001.SH",
                        "shares": 1000,
                        "planned_exit_date": "20260803",
                    }],
                    ac_leg="A",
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
        self.assertIn("A/C均无开仓计划", message)
        log.warning.assert_not_called()

    def test_old_e_position_still_blocks_and_chain_has_no_e_line(self) -> None:
        """E（2026-12-18删除）旧仓仍按持仓阻断新开仓；决策链不再出现E候选行。"""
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
        self.assertIn("ACE不开新仓，确认实际清仓后再等待下一候选 ◄―本次路径", message)
        # 决策链不再有E候选行；最终计划里如实写出仍在的E旧仓。
        self.assertNotIn("E策略：", message)
        self.assertNotIn("③", message)
        self.assertIn("不开新仓：券商仍有策略持仓｜E策略 301211.SZ", message)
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
        ):
            self.assertIn(expected, message)
        self.assertNotIn("D盘中兜底", message)
        self.assertNotIn("E策略：", message)
        self.assertNotIn("③", message)
        log.warning.assert_not_called()


if __name__ == "__main__":
    unittest.main()
