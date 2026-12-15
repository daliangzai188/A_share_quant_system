from __future__ import annotations

import unittest

import pandas as pd

from research.validate_other_live_strategies_strict import assert_replay_identity, replay_by_action_date


def candidate(
    leg: str,
    signal_date: str,
    action_date: str,
    exit_date: str,
    account_return: float,
) -> dict[str, object]:
    row: dict[str, object] = {
        "status": "OK",
        "strategy_leg": leg,
        "signal_date": signal_date,
        "exit_date": exit_date,
        "account_return": account_return,
        "ts_code": f"{leg}00001.SZ",
        "name": f"测试{leg}",
    }
    row["buy_date"] = action_date
    return row


class StrictActionDateReplayTests(unittest.TestCase):
    def test_previous_close_plans_are_ranked_a_c_e(self) -> None:
        legs = {
            "A": pd.DataFrame([candidate("A", "20240701", "20240702", "20240703", 0.01)]),
            "C": pd.DataFrame([candidate("C", "20240701", "20240702", "20240703", 0.02)]),
            "E": pd.DataFrame([candidate("E", "20240701", "20240702", "20240703", 0.03)]),
        }

        detail = replay_by_action_date(
            legs,
            ("A", "C", "E"),
            action_dates=["20240702", "20240703"],
        )

        executed = detail[detail["status"].eq("EXECUTED")]
        self.assertEqual(executed["strategy_leg"].tolist(), ["A"])
        self.assertEqual(executed["action_date"].tolist(), ["20240702"])

    def test_empty_day_does_not_open_any_position(self) -> None:
        empty = pd.DataFrame(columns=["status", "signal_date", "buy_date"])
        legs = {leg: empty.copy() for leg in ("A", "C", "E")}
        detail = replay_by_action_date(legs, action_dates=["20240702"])
        self.assertEqual(detail["status"].tolist(), ["NO_CANDIDATE"])
        self.assertEqual(detail["equity_after"].tolist(), [1.0])
        for priority in (("A", "E", "C"), ("A", "C", "E", "D")):
            with self.assertRaisesRegex(ValueError, "A>C>E"):
                replay_by_action_date(
                    {leg: empty.copy() for leg in priority}, priority, action_dates=["20240702"]
                )

    def test_identity_requires_each_trade_to_match(self) -> None:
        legs = {"E": pd.DataFrame([candidate("E", "20240701", "20240702", "20240703", 0.04)])}
        detail = replay_by_action_date(legs, ("E",), action_dates=["20240702"])
        other = detail.copy()
        assert_replay_identity(detail, other)
        other.at[0, "ts_code"] = "000002.SZ"
        with self.assertRaisesRegex(RuntimeError, "逐笔结果不一致"):
            assert_replay_identity(detail, other)

    def test_c_blocks_e_when_a_has_no_plan(self) -> None:
        legs = {
            "A": pd.DataFrame(columns=["status", "signal_date", "buy_date"]),
            "C": pd.DataFrame([candidate("C", "20240701", "20240702", "20240703", 0.02)]),
            "E": pd.DataFrame([candidate("E", "20240701", "20240702", "20240703", 0.03)]),
        }

        detail = replay_by_action_date(
            legs,
            ("A", "C", "E"),
            action_dates=["20240702"],
        )

        self.assertEqual(detail.iloc[0]["strategy_leg"], "C")

    def test_e_runs_only_when_higher_priority_plans_absent_and_exit_day_stays_occupied(self) -> None:
        empty = pd.DataFrame(columns=["status", "signal_date", "buy_date"])
        legs = {
            "A": empty.copy(),
            "C": empty.copy(),
            "E": pd.DataFrame(
                [
                    candidate("E", "20240701", "20240702", "20240703", 0.04),
                    candidate("E", "20240702", "20240703", "20240704", 0.05),
                    candidate("E", "20240703", "20240704", "20240705", 0.06),
                ]
            ),
        }

        detail = replay_by_action_date(
            legs,
            ("A", "C", "E"),
            action_dates=["20240702", "20240703", "20240704"],
        )

        self.assertEqual(detail["status"].tolist(), ["EXECUTED", "SKIP_OCCUPIED", "EXECUTED"])
        self.assertEqual(
            detail[detail["status"].eq("EXECUTED")]["signal_date"].tolist(),
            ["20240701", "20240703"],
        )


if __name__ == "__main__":
    unittest.main()
