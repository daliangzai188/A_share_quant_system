"""卖出日长期停牌（2026-12-10用户同意修）：一直顺延到复牌后第一个能卖的收盘，不再只找几天就放弃。

原来A/C/E（影子账、停手判定用的回放引擎）只往后找4天，找不到判SELL_UNRESOLVED，仓位挂到数据截止日、锁住资金，
这笔也不计收益；M、L只找60天，找不到返回None，会被组合回放当成“买不进”跳过。实盘是一直拿着直到能卖。
现行规则2019-12以来的历史交易一次都没碰到过，所以生产链对照不变；这里用造的数据锁住新口径。
"""
from __future__ import annotations

import pandas as pd

import src.fixed_rule_execution as fre
from src.ace_m_replay import make_l_outcome, make_m_outcome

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
    del bars[days[71]]   # 到数据末尾都没复牌：还看不到结果
    assert make_m_outcome(_Prices(bars), days, slippage=0.0)(CODE, days[0]) is None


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
