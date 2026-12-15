from pathlib import Path
import unittest
from unittest.mock import patch

from research import certify_plan_jia_release as certification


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
