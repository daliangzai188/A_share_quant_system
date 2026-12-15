from __future__ import annotations

import unittest

import pandas as pd

from scripts.run_paper_ab_filtered_daily_ops import resolve_ac_selected_leg
from src.fill_model import FillProbabilityEstimator, fill_probability_from_amounts


class EntryAlignmentFixTests(unittest.TestCase):
    """成交可靠性、实际金额和 C 补位规则回归。"""

    def test_fill_reliability_requires_minimum_group_sample(self) -> None:
        scores = pd.DataFrame(
            [
                {
                    "matched_source": "fallback_due_to_low_sample",
                    "is_sample_enough": False,
                    "score_error": None,
                    "is_fd_amount_abnormal": False,
                },
                {
                    "matched_source": "fallback_due_to_low_sample",
                    "is_sample_enough": True,
                    "score_error": None,
                    "is_fd_amount_abnormal": False,
                },
            ]
        )

        reliable = FillProbabilityEstimator.build_reliability_flag(scores)

        self.assertEqual(reliable.tolist(), [False, True])
        self.assertFalse(
            FillProbabilityEstimator.result_is_reliable(scores.iloc[0].to_dict())
        )
        self.assertTrue(
            FillProbabilityEstimator.result_is_reliable(scores.iloc[1].to_dict())
        )

    def test_c_accepted_fallback_survives_other_risk_rejections(self) -> None:
        leg, status = resolve_ac_selected_leg(
            None,
            pd.Series({"ts_code": "000001.SZ"}),
            pd.DataFrame(
                [
                    {"ts_code": "000002.SZ"},
                    {"ts_code": "000003.SZ"},
                ]
            ),
        )
        self.assertEqual(leg, "C")
        self.assertEqual(
            status,
            "A_NO_SELECTED_C_SELECTED:AFTER_2_RISK_REJECTED_FALLBACK",
        )

    def test_fill_formula_uses_actual_order_amount(self) -> None:
        probability = fill_probability_from_amounts(
            estimated_turnover_amount=1_000_000.0,
            current_queue_amount=340_800.0,
            planned_buy_amount=824_000.0,
        )
        self.assertAlmostEqual(probability, 0.8)

if __name__ == "__main__":
    unittest.main()
