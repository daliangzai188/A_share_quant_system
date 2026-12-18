from __future__ import annotations

import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class CurrentPortfolioAlignmentTests(unittest.TestCase):
    """旧身份回放只作历史归档；当前可复现性由严格证书测试锁定。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.legacy = json.loads(
            (
                ROOT
                / "reports/current_portfolio_alignment/legacy_identity_alignment.json"
            ).read_text(encoding="utf-8")
        )

    def test_legacy_alignment_cannot_be_current_or_strict(self) -> None:
        self.assertEqual(self.legacy["input_start_date"], "20240520")
        self.assertEqual(self.legacy["input_end_date"], "20260514")
        self.assertNotIn("status", self.legacy)
        self.assertNotIn("current_executable", self.legacy)
        self.assertNotIn("release_eligible", self.legacy)
        self.assertNotIn("capacity_certified", self.legacy)

    def test_current_certificate_uses_return_first_three_year_anchor(self) -> None:
        current = json.loads(
            (
                ROOT
                / "reports/current_portfolio_alignment/return_first_live_certification.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(current["window"]["start"], "20230901")
        self.assertEqual(current["window"]["end"], "20260831")
        self.assertTrue(current["strict_asof_passed"])
        self.assertEqual(current["status"], "PASS")
        self.assertTrue(current["current_executable"])
        self.assertFalse(current["release_eligible"])
        self.assertFalse(current["independent_oos_certified"])
        self.assertFalse(current["capacity_certified"])
        # 2026-12-18 删除 E。保留方案甲 v1 的窗口、A/C 选股和 60 日影子净值停手口径。
        self.assertEqual(current["scenario"], "acde_plan_jia_stop_gate_20260919")
        self.assertEqual(current["release_id"], "ACDE_PLAN_JIA_STOP_GATE_20260919")
        self.assertEqual(current["combo_metrics"]["trade_count"], 151)
        self.assertAlmostEqual(
            current["combo_metrics"]["equity_multiple"], 1144.651836701061
        )
        self.assertEqual(
            current["combo_metrics"]["leg_counts"],
            {"A": 90, "C": 61},
        )
        self.assertEqual(current["stop_days_in_window"], 59)
        for check in ("priority_a_c", "shadow_a_c", "e_exit_only"):
            self.assertTrue(current["rule_checks"][check])
        self.assertTrue(current["live_decision_equals_certification"])
        self.assertTrue(current["deterministic_double_replay"])

    def test_removing_e_keeps_both_static_plan_signatures(self) -> None:
        # 锁定删除 E 之前的 A、C 计划，防止资金占用变化掩盖首选变化。
        directory = ROOT / "reports/current_portfolio_alignment/acde_plan_jia_20260919"
        summary = json.loads((directory / "release_summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["plan_counts"], {"A": 144, "C": 98})
        self.assertEqual(summary["plan_signatures"], {
            "A": "d64676dce69564e72779666c8b13805163eeb996cfe9a2774497df91f565a1d6",
            "C": "f6e53f42776c71619adf0931462c1f450cdfc6cd689b4c8fea645e65c17d39bf",
        })
        manifest = json.loads((directory / "artifact_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual({p for p in manifest if p.endswith("_plans.csv")}, {"a_plans.csv", "c_plans.csv"})

    def test_current_ace_gate_has_its_own_daily_anchor(self) -> None:
        current = json.loads(
            (ROOT / "reports/current_portfolio_alignment/return_first_live_certification.json")
            .read_text(encoding="utf-8")
        )
        self.assertEqual(current["current_ace_gate"], {
            "method_id": "shadow_nav_lag6_ma60_closed3_v2",
            "confirmation_trades": 3,
            "history_days": 1858,
            "executed_trades": 325,
            "stop_days": 461,
            "stop_days_in_window": 61,
            "daily_decisions_sha256": "829b26e6a5be5ea822a7687960c14ac410e8f6ee184c6bdbe4a34be15e1972dc",
        })
        self.assertTrue(current["rule_checks"]["l_self_stop_target_25pct"])
        self.assertTrue(current["rule_checks"]["joint_a_l_targets_and_streak"])

    def test_legacy_leg_breakdown_stays_archived(self) -> None:
        self.assertEqual(self.legacy["executed_trade_count"], 128)
        self.assertAlmostEqual(self.legacy["equity_multiple"], 1727.906227926422)
        self.assertEqual(self.legacy["d_trade_count"], 18)
        self.assertEqual(self.legacy["a_trade_count"], 45)
        self.assertEqual(self.legacy["e_trade_count"], 47)
        self.assertEqual(self.legacy["c_trade_count"], 18)

if __name__ == "__main__":
    unittest.main()
