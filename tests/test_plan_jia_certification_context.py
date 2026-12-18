from pathlib import Path
import unittest
from unittest.mock import patch

import pandas as pd

from research import certify_plan_jia_release as certification
from research import verify_live_engine_matches_certify as alignment


class JiaCertificationContextTests(unittest.TestCase):
    def test_context_only_uses_required_market_inputs(self):
        paths = {"strict_feature_pool": Path("pool.csv"),
                 "market_sentiment": Path("sentiment.csv"),
                 "trade_calendar": Path("calendar.csv")}
        window = object()
        with patch.object(certification, "_context") as build:
            result = certification.formal_context(
                {"market_controller": {"minimum_limit_up_count": 50}}, paths, window)
        build.assert_called_once_with(
            window=window, feature_path=paths["strict_feature_pool"], sentiment_path=paths["market_sentiment"],
            calendar_path=paths["trade_calendar"], minimum_limit_up_count=50)
        self.assertIs(result, build.return_value)

    def test_real_market_input_failure_is_still_propagated(self):
        with patch.object(certification, "_context", side_effect=RuntimeError("market input missing")):
            with self.assertRaisesRegex(RuntimeError, "market input missing"):
                certification.formal_context(
                    {"market_controller": {"minimum_limit_up_count": 50}},
                    {"strict_feature_pool": Path("pool.csv"), "market_sentiment": Path("sentiment.csv"),
                     "trade_calendar": Path("calendar.csv")}, object())

    def test_retired_leg_cannot_return_to_shadow_or_buy_universe(self):
        runtime = certification.load_json_config(certification.ROOT / "config/config.json")
        strategy = certification.load_json_config(certification.ROOT / "config/strategy_config.json")
        with patch.object(certification.stop_rule, "SHADOW_LEGS", ("A", "C", "E")):
            self.assertFalse(certification.rule_checks(runtime, strategy)["shadow_a_c"])
        with patch.object(certification, "ALL_LEGS", ("A", "C", "E", "M", "L")):
            self.assertFalse(certification.rule_checks(runtime, strategy)["e_exit_only"])
        with patch.object(certification, "EXIT_ONLY_LEGS", ("D",)):
            self.assertFalse(certification.rule_checks(runtime, strategy)["e_exit_only"])

    def test_daily_plan_alignment_refuses_obsolete_e_inputs(self):
        with self.assertRaisesRegex(RuntimeError, "只接受 A、C"):
            alignment.verify_daily_plan_selection(
                {leg: pd.DataFrame() for leg in ("A", "C", "E")}, research_action_dates=[]
            )


class CurrentAceConfirmationCertificationTests(unittest.TestCase):
    def setUp(self):
        self.dates = pd.bdate_range("2026-01-05", periods=18).strftime("%Y%m%d").tolist()
        # 第一笔延迟退出跨过滞后观察日。第三笔后算术合计为正，复利仍为负。
        trades = [(4, 9, -0.1), (10, 11, -0.1), (12, 13, 0.21), (14, 15, 0.2)]
        returns = pd.Series(0.0, index=self.dates)
        rows = []
        for entry, exit_, pnl in trades:
            returns.iloc[entry] = pnl
            rows.append({"action_date": self.dates[entry], "exit_date": self.dates[exit_],
                         "account_return": pnl, "status": "EXECUTED"})
        self.shadow = {"detail": pd.DataFrame(rows), "nav": (1 + returns).cumprod()}

    def measure(self):
        return certification.current_gate_alignment(self.shadow, self.dates[14:], ma_window=4, lag=2)

    def test_full_history_compounds_only_closed_trades_and_preserves_state(self):
        gate = self.measure()
        self.assertEqual(gate["executed_trades"], 4)
        self.assertEqual(gate["history_days"], 18)
        self.assertEqual(gate["stop_days"], 4)  # 第 13～16 个行动日
        self.assertEqual(gate["stop_days_in_window"], 2)

    def test_drift_in_closed_cash_return_is_rejected_even_when_state_matches(self):
        self.shadow["detail"].loc[2, "account_return"] = 0.20
        with self.assertRaisesRegex(RuntimeError, "现金账本"):
            self.measure()

    def test_batch_drift_before_window_cannot_be_hidden(self):
        with patch.object(certification.stop_rule, "ace_confirmed_flags", return_value=[True] * 18):
            with self.assertRaisesRegex(RuntimeError, self.dates[12]):
                self.measure()

    def test_l_target_drift_is_detected_separately(self):
        self.assertTrue(certification.joint_targets_match())
        with patch.object(certification, "l_target_pct", return_value=0.14545):
            self.assertFalse(certification.joint_targets_match())
