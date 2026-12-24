"""卖出日长期停牌（2026-12-10用户同意修）：一直顺延到复牌后第一个能卖的收盘，不再只找几天就放弃。

原来A/C/E（影子账、停手判定用的回放引擎）只往后找4天，找不到判SELL_UNRESOLVED，仓位挂到数据截止日、锁住资金，
这笔也不计收益；M、L只找60天，找不到返回None，会被组合回放当成“买不进”跳过。实盘是一直拿着直到能卖。
回放截尾时仍未卖出的 M、L 应保持占仓，后续重算允许结算；这里用造的数据锁住口径。
"""
from __future__ import annotations

import pandas as pd
import pytest

import src.fixed_rule_execution as fre
from src.ace_m_replay import (
    RawPrices,
    UnsettledReplayOutcome,
    make_l_outcome,
    make_m_outcome,
    replay_ace_m,
    replay_ace_m_l,
)
from src.strategy_l import L_SHADOW_FEE, L_SHADOW_POSITION, l_shadow_nav

CODE = "000001.SZ"


def _days(n):
    return ["2030%04d" % (101 + i) for i in range(n)]   # 造的交易日，只要求按字符串排序


def _bar(open_, close, pre_close):
    return {"open": open_, "close": close, "high": max(open_, close), "pre_close": pre_close, "vol": 1000.0}


def _patch_engine(monkeypatch, days, bars):
    frames = {d: (pd.DataFrame([dict(ts_code=CODE, **bars[d])]).set_index("ts_code") if d in bars else pd.DataFrame())
              for d in days}
    monkeypatch.setattr(fre, "DATES", list(days))
    monkeypatch.setattr(fre, "DIDX", {d: i for i, d in enumerate(days)})
    monkeypatch.setattr(fre, "_dc", frames)
    monkeypatch.setattr(fre, "stock_meta", lambda code, name="": ("测试股份", "19990101"))
    monkeypatch.setattr(fre, "adj_factor_value", lambda trade_date, ts_code: 1.0)


def _suspended_case(n_days, resume_index):
    days = _days(n_days)
    bars = {days[0]: _bar(10.0, 10.0, 10.0), days[1]: _bar(10.0, 10.2, 10.0)}   # 信号日、买入日（开盘没涨停）
    bars[days[resume_index]] = _bar(10.5, 10.6, 10.2)                            # 中间停牌，复牌当天收盘没跌停
    return days, bars


def test_ace_engine_holds_through_long_suspension_until_first_sellable_close(monkeypatch):
    days, bars = _suspended_case(20, 13)   # 计划卖出日days[2]起停牌10个交易日
    _patch_engine(monkeypatch, days, bars)
    result = fre.trade_return_details(days[0], CODE, 2)
    assert result.status == "OK" and result.buy_date == days[1] and result.exit_date == days[13]
    assert result.exit_price == 10.6 * 0.999
    expected = (10.2 / (10.0 * 1.001)) * ((10.6 * 0.999) / 10.2) - 1   # 买入日收盘/买价 × 卖价/复牌日前收
    assert abs(result.stock_return - expected) < 1e-12


def test_ace_engine_still_unresolved_when_data_or_cutoff_ends_before_resumption(monkeypatch):
    days, bars = _suspended_case(20, 13)
    _patch_engine(monkeypatch, days, bars)
    assert fre.trade_return_details(days[0], CODE, 2, cutoff_date=days[10]).status == "SELL_UNRESOLVED"
    assert fre.trade_return_details(days[0], CODE, 2, sell_delay_max=4).status == "SELL_UNRESOLVED"   # 研究可显式限天数
    days, bars = _suspended_case(20, 13)
    del bars[days[13]]   # 到数据末尾都没复牌
    _patch_engine(monkeypatch, days, bars)
    assert fre.trade_return_details(days[0], CODE, 2).status == "SELL_UNRESOLVED"


class _Prices:
    def __init__(self, bars):
        self.bars = bars

    def bar(self, day, code):
        return self.bars.get(day) if code == CODE else None

    def adj(self, day, code):
        return 1.0 if day in self.bars else None


def test_m_and_l_outcomes_hold_past_sixty_days_instead_of_looking_unbuyable():
    days = _days(90)
    bars = {days[0]: _bar(10.0, 10.2, 10.0), days[71]: _bar(10.5, 10.6, 10.2)}   # 买入后停牌70个交易日
    m = make_m_outcome(_Prices(bars), days, slippage=0.0)(CODE, days[0])
    assert m is not None and m[0] == days[71] and abs(m[2] - (10.6 / 10.0 - 1)) < 1e-12
    l_outcome = make_l_outcome(_Prices(bars), days, name_on=lambda code, day: "测试股份",
                               list_dates={CODE: "19990101"}, slippage=0.0)
    out = l_outcome(CODE, days[0])
    assert out is not None and out[0] == days[71] and abs(out[2] - (10.6 / 10.0 - 1)) < 1e-12
    del bars[days[71]]   # 到数据末尾都没复牌：已买、持有中、无可结算收益。
    unsettled = UnsettledReplayOutcome("SELL_UNRESOLVED", 10.0)
    assert make_m_outcome(_Prices(bars), days, slippage=0.0)(CODE, days[0]) == unsettled
    assert l_outcome(CODE, days[0]) == unsettled


def test_warning_cache_recomputes_old_pending_outcome_after_resumption(tmp_path):
    """三级警告的M缓存：以前存下的“没结果”（当时还在停牌），复牌后要算出结果，不能一直当成买不进。"""

    import json

    from src.strategy_warnings import _cached_m_inputs

    days = _days(60)
    path = tmp_path / "cache.json"
    path.write_text(json.dumps({"version": 1, "candidates": {d: [] for d in days[:-20]}, "errors": {},
                                "outcomes": {CODE + "|" + days[0]: None}}), encoding="utf-8")
    reference = lambda day: {"status": "OK", "candidates": []}
    _c, _e, cached, save = _cached_m_inputs(reference, lambda code, day: (days[45], 10.0, 0.06), days, days, path)
    assert cached(CODE, days[0]) == (days[45], 10.0, 0.06)
    save()
    assert json.loads(path.read_text(encoding="utf-8"))["outcomes"][CODE + "|" + days[0]] == [days[45], 10.0, 0.06]


@pytest.mark.parametrize("family", ["M", "L"])
def test_buyable_on_cutoff_is_held_and_later_replay_settles(family):
    days = _days(4)
    bars = {days[0]: _bar(10.0, 10.2, 10.0), days[2]: _bar(10.5, 10.6, 10.2)}
    price = _Prices(bars)
    if family == "M":
        factory = lambda horizon: make_m_outcome(price, horizon, slippage=0.0)
    else:
        factory = lambda horizon: make_l_outcome(price, horizon, name_on=lambda code, day: "测试股份",
                                                  list_dates={CODE: "19990101"}, slippage=0.0)
    early = factory(days[:2])(CODE, days[0])
    late = factory(days)(CODE, days[0])
    assert early == UnsettledReplayOutcome("SELL_UNRESOLVED", 10.0)
    assert late == (days[2], 10.0, pytest.approx(0.06))


def test_missing_daily_or_adjustment_is_distinct_from_unbuyable(tmp_path):
    days = _days(4)
    raw = RawPrices(tmp_path)
    (tmp_path / "daily").mkdir()
    (tmp_path / "adj_factor").mkdir()
    for day, rows in [
        (days[0], [dict(ts_code=CODE, **_bar(11.0, 11.0, 10.0))]),
        (days[1], [dict(ts_code=CODE, **_bar(11.0, 11.2, 11.0))]),
        (days[2], [dict(ts_code=CODE, **_bar(11.2, 11.3, 11.2))]),
    ]:
        pd.DataFrame(rows).to_csv(tmp_path / "daily" / (day + ".csv"), index=False)
    pd.DataFrame({"ts_code": [CODE], "adj_factor": [1.0]}).to_csv(
        tmp_path / "adj_factor" / (days[1] + ".csv"), index=False)
    factories = [
        make_m_outcome(raw, days, slippage=0.0),
        make_l_outcome(raw, days, name_on=lambda code, day: "测试股份",
                       list_dates={CODE: "19990101"}, slippage=0.0),
    ]
    for outcome in factories:
        assert outcome(CODE, days[0]) is None                        # 实际开盘涨停。
        assert outcome(CODE, days[3]) == UnsettledReplayOutcome("ENTRY_DATA_MISSING")
        assert outcome(CODE, days[1]) == UnsettledReplayOutcome("RETURN_DATA_MISSING", 11.0)


@pytest.mark.parametrize("framework", ["ACE+M", "ACE+M+L"])
@pytest.mark.parametrize("saved_exit", [False, True])
def test_unsettled_m_consumes_same_leg_and_cash_without_realized_profit(framework, saved_exit):
    days = _days(5)
    asked = []

    def m_outcome(code, day):
        asked.append((code, day))
        if code == CODE:
            if saved_exit:
                return "20301231", 10.0, 0.50                     # 旧缓存里有截止日后的成交。
            return UnsettledReplayOutcome("SELL_UNRESOLVED", 10.0)
        return days[3], 10.0, 0.20

    plan = {"strategy_leg": "A", "ts_code": "300001.SZ", "position_opened": True, "outcome_observable": True,
            "status": "OK", "entry_price": 10.0, "stock_return_before_fees": 0.0, "exit_date": days[3]}
    args = (days, {days[1]: [plan]}, {}, {days[0]: [CODE, "300002.SZ"], days[1]: ["300003.SZ"]}, m_outcome)
    if framework == "ACE+M":
        equity, trades = replay_ace_m(*args)
    else:
        equity, trades = replay_ace_m_l(*args, {}, lambda code, day: None, {})
    assert asked == [(CODE, days[0])]
    assert list(trades["leg"]) == ["A"]                           # 未卖出的 M 不计已实现。
    assert 0.28 < trades.iloc[0]["weight"] < 0.30                 # M 实际锁住约 70%，ACE 只能用剩余仓位。
    assert equity.iloc[-1] < 500_000                            # 只有 A 已实现的费用，无 M 的未知盈亏。


def test_unsettled_l_holds_slot_and_avoids_same_stock_in_m():
    days = _days(4)
    asked = []

    def m_outcome(code, day):
        asked.append(code)
        return days[2], 10.0, 0.04

    _equity, trades = replay_ace_m_l(
        days, {}, {days[0]: False}, {days[0]: [CODE, "300002.SZ"]}, m_outcome,
        {days[0]: [CODE], days[1]: ["300003.SZ"]},
        # 首日方案甲停手，L 按 60% 占用，不触发正常期 M+L 联开限额。
        lambda code, day: UnsettledReplayOutcome("SELL_UNRESOLVED", 10.0), {})
    assert asked == ["300002.SZ"]
    assert list(trades["family"]) == ["M"]
    assert 0.39 < trades.iloc[0]["weight"] < 0.40                 # L 60% 真正占用总仓位。


def test_l_shadow_stays_held_until_resumption_and_settles_at_sell_close():
    days = _days(5)
    asked = []

    def outcome(code, day):
        asked.append((code, day))
        return days[3], 10.0, 0.10

    picks = {days[0]: [CODE], days[1]: ["300002.SZ"], days[3]: ["300003.SZ"]}
    early = l_shadow_nav(days[:3], picks, outcome)
    assert list(early) == [1.0, 1.0, 1.0]                        # 尚未卖出，不提前入账。
    assert asked == [(CODE, days[0])]
    asked.clear()
    later = l_shadow_nav(days, picks, outcome)
    assert asked == [(CODE, days[0])]                             # 卖出当天不能再买。
    assert later.iloc[3] == pytest.approx(1 + L_SHADOW_POSITION * (0.10 - L_SHADOW_FEE))


def test_warning_cache_retries_pending_and_hides_future_cached_exit(tmp_path):
    import json

    from src.strategy_warnings import _cached_m_inputs

    days = _days(4)
    path = tmp_path / "cache.json"
    reference = lambda day: {"status": "OK", "candidates": []}
    pending = UnsettledReplayOutcome("SELL_UNRESOLVED", 10.0)
    calls = []

    def outcome(code, day):
        calls.append((code, day))
        return pending

    _c, _e, read, save = _cached_m_inputs(reference, outcome, days, days[:2], path)
    assert read(CODE, days[0]) == read(CODE, days[0]) == pending
    assert calls == [(CODE, days[0])]
    save()
    assert json.loads(path.read_text())["outcomes"][CODE + "|" + days[0]] is None

    settled = (days[2], 10.0, 0.05)
    _c, _e, read, save = _cached_m_inputs(reference, lambda code, day: settled, days, days, path)
    assert read(CODE, days[0]) == settled
    save()

    _c, _e, read, save = _cached_m_inputs(reference, outcome, days, days[:2], path)
    assert read(CODE, days[0]) == pending
    assert calls == [(CODE, days[0])]
    save()
    assert json.loads(path.read_text())["outcomes"][CODE + "|" + days[0]] == list(settled)
