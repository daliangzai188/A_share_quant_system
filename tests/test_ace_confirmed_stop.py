"""现行三笔确认只使用当时可见的平仓结果，旧均线只服务历史框架和 L。"""
import json

import numpy as np
import pandas as pd
import pytest

from src import equity_curve_stop as gate


DAYS = pd.bdate_range("2026-04-01", periods=35).strftime("%Y%m%d").tolist()
CONFIG = {"portfolio_framework": "ace_m_l", "equity_curve_stop": {
    "enabled": True, "ma_window": 4, "lag_trading_days": 2, "decision_path": "decision.json",
}}


def history(events, end):
    nav = np.ones(end)
    rows = [{"status": "NO_PLAN", "action_date": DAYS[0]}]
    for i, j, value in events:
        if i >= end:
            break
        if j < end:
            nav[i:] = value
            rows.append({"status": "EXECUTED", "action_date": DAYS[i], "exit_date": DAYS[j]})
        else:
            rows.append({"status": "POSITION_OPEN_OUTCOME_UNOBSERVABLE", "action_date": DAYS[i]})
    return DAYS[:end], nav, pd.DataFrame(rows)


def decide(events, end):
    days, nav, trades = history(events, end)
    return gate.confirmed_decision_for_next_action_date(days, nav, DAYS[end], trades, ma_window=4, lag=2)


def test_breakeven_counts_as_trade_strictly_after_exit_not_on_exit():
    trades = [(1, 2, .90), (4, 5, .90), (7, 8, 1.01)]
    on_exit = decide(trades, 8)
    after = decide(trades, 9)
    assert on_exit["recent_exit_dates"] == [DAYS[2], DAYS[5]]
    assert on_exit["recent_compound_return"] == 0
    assert after["recent_exit_dates"] == [DAYS[2], DAYS[5], DAYS[8]]
    assert after["recent_compound_return"] == pytest.approx(.01)
    assert after["allowed"] and after["signals_agree"]


def test_disagreement_carries_state_both_ways_and_zero_is_not_positive():
    trades = [(4, 5, 1.20), (6, 7, 1.40), (8, 9, 1.10), (11, 12, 1.), (14, 15, 1.40), (16, 17, 1.80)]
    still_normal = decide(trades, 10)
    assert not still_normal["ma_allowed"] and still_normal["recent_compound_return"] > 0
    assert not still_normal["signals_agree"] and still_normal["allowed"]
    assert not decide(trades, 13)["allowed"]
    still_small = decide(trades, 16)
    assert still_small["ma_allowed"] and still_small["recent_compound_return"] == 0
    assert not still_small["signals_agree"] and not still_small["allowed"]
    assert decide(trades, 18)["allowed"]


def test_delayed_exit_cannot_pollute_lagged_ma_or_latch():
    days, nav, detail = history([(4, 16, .5), (18, 19, .58), (22, 23, 1.1)], 27)
    flags = gate.ace_confirmed_flags(days, nav, detail, ma_window=4, lag=2)
    for i in range(1, len(days)):
        live = decide([(4, 16, .5), (18, 19, .58), (22, 23, 1.1)], i)
        assert live["allowed"] == flags[i]
    assert all(flags[:17])
    assert not gate.allowed_flags(nav, ma_window=4, lag=2)[6]  # 旧均线会过早读到这笔未来亏损。


@pytest.mark.parametrize("cause", ["gap", "duplicate", "overlap", "exit", "order", "nan", "missing"])
def test_invalid_shadow_rejected(cause):
    dates, nav, df = history([(2, 3, 1.1), (5, 6, .97)], 10)
    if cause == "gap":
        df = df.iloc[:-1]
    if cause == "duplicate":
        df = pd.concat([df, df.iloc[-1:]])
    if cause == "overlap":
        df.loc[1, "exit_date"] = dates[5]
    if cause == "exit":
        df.loc[2, "exit_date"] = DAYS[15]
    if cause == "order":
        dates = dates[::-1]
    if cause == "nan":
        nav[1] = np.nan
    if cause == "missing":
        df = None
    with pytest.raises(ValueError):
        gate.ace_confirmed_flags(dates, nav, df, ma_window=4, lag=2)


def test_incomplete_or_legacy_gate_never_opens_even_reduced(tmp_path):
    result = decide([(1, 2, 1.05), (4, 5, 1.08), (7, 8, .86)], 9)
    assert not result["allowed"]
    settings = gate.load_settings(CONFIG, tmp_path)
    gate.write_decision(settings, result)
    assert gate.live_gate(CONFIG, tmp_path, DAYS[9]).halt_valid
    for override in [dict(method_id=gate.LEGACY_METHOD_ID), dict(recent_exit_dates=[]),
                     dict(allowed=True), dict(ma_allowed=None), dict(recent_compound_return="0.2"),
                     dict(signals_agree=False), dict(recent_exit_dates=[DAYS[2], DAYS[5], DAYS[9]])]:
        settings.decision_path.write_text(json.dumps(dict(result, **override)))
        check = gate.live_gate(CONFIG, tmp_path, DAYS[9])
        assert not check.halt_valid and not check.allowed
    with pytest.raises(ValueError):
        gate.write_decision(settings, {"allowed": True})


def test_weekly_report_does_not_promise_recovery_on_ma_alone():
    events = [(1, 2, 1.05), (4, 5, 1.08), (7, 8, .86)]
    days, nav, detail = history(events, 14)
    decision = decide(events, 14)
    assert decision["ma_allowed"] and not decision["allowed"]
    payload = gate.weekly_report_payload(
        days, nav, decision, gate.load_weekly_report_settings(CONFIG), detail=detail,
        ma_window=4, lag=2, future_open_dates=DAYS[14:])
    assert payload["stop_episode"]["start_date"] == DAYS[9]
    assert payload["earliest_resume_if_flat"] is None
    title, body = gate.format_weekly_report(payload)
    assert "停手" in title and "近三笔" in body and "暂无确定日期" in body
    assert "最早" not in body and "恢复开仓还差" not in body
