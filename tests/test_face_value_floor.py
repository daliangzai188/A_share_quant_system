"""所有策略：信号日未复权收盘价低于 1.2 元（面值退市线 1 元之上留 0.2 元缓冲）取消候选和开仓计划。

规则只写在 src/market_rules.py（below_face_value / keep_face_value），A/C、E、M、L 的候选生成都引用它。
"""
import datetime

import pandas as pd
import pytest

import scripts.generate_live_limit_pool_daily_ops as live_pool
import src.strategy_l as SL
import src.strategy_m as SM
from src.market_rules import FACE_VALUE_FLOOR, below_face_value, keep_face_value
from src.paper_candidate_generator import PaperCandidateGenerator
from src.strategy_e import apply_live_base_filters
from tests.test_ace_m_portfolio import _daily_frame
from tests.test_strategy_l import _bar, _board_row, _inputs, _seats


@pytest.mark.parametrize("close,expected", [
    (0.99, True), (0.5, True), ("0.95", True), (1.0, True), (1.19, True), ("1.19", True),
    (1.2, False), ("1.20", False), (1.21, False), (12.3, False),
    (None, False), ("", False), ("x", False), (0, False), (-1, False), (float("nan"), False),
])
def test_below_face_value_boundary(close, expected):
    assert FACE_VALUE_FLOOR == 1.2
    assert below_face_value(close) is expected


def test_keep_face_value_uses_close_then_limit_close_and_refuses_missing_column():
    frame = pd.DataFrame({"ts_code": ["A", "B", "C", "D"], "close": [0.95, 1.19, 1.2, 3.2]})
    assert list(keep_face_value(frame).ts_code) == ["C", "D"]
    limit_only = pd.DataFrame({"ts_code": ["A", "B"], "limit_close": [1.1, 2.0]})
    assert list(keep_face_value(limit_only).ts_code) == ["B"]
    with pytest.raises(RuntimeError, match="1.2 元低价过滤"):
        keep_face_value(pd.DataFrame({"ts_code": ["A"]}))


def _ac_rows():
    return pd.DataFrame([
        {"ts_code": "000001.SZ", "name": "低价股", "close": 1.19, "is_st": False, "market_segment": "sz_main"},
        {"ts_code": "000002.SZ", "name": "正常股", "close": 1.20, "is_st": False, "market_segment": "sz_main"},
    ])


def test_ac_candidate_universe_drops_below_floor():
    generator = object.__new__(PaperCandidateGenerator)
    generator.config = {"universe": {"exclude_st": True}}
    assert list(generator.apply_universe_filters(_ac_rows()).ts_code) == ["000002.SZ"]


def test_live_limit_pool_drops_below_floor():
    assert list(live_pool.apply_universe_filters(_ac_rows(), {"universe": {}}).ts_code) == ["000002.SZ"]


def test_e_base_filter_drops_below_floor():
    common = dict(limit_data_quality="full", strategy_compatible=True, allow_buy_reliable=True,
                  is_fill_score_reliable=True, is_fd_amount_abnormal=False, is_st=False, name="正常股")
    pool = pd.DataFrame([dict(common, ts_code="300001.SZ", close=1.15), dict(common, ts_code="300002.SZ", close=5.0)])
    assert list(apply_live_base_filters(pool, {}).ts_code) == ["300002.SZ"]


def test_l_candidate_below_floor_is_cancelled():
    reason = "日振幅值达到15%的前5只证券"
    seats = _seats("300001.SZ", reason, [90, 5, 5], ["甲", "乙", "丙"])
    low = _bar(pre=1.00, hi=1.19, lo=0.98, cl=1.15)
    out, diag = SL.select_l_candidates(_inputs(None, board=[_board_row("300001.SZ")], seats=seats,
                                               bars_t={"300001.SZ": low}, total_share={"300001.SZ": 5e4}))
    assert out.empty and diag["rejects"] == {"face_value": 1}
    ok = _bar(pre=10.0, hi=12.0, lo=9.9, cl=11.5)
    _, diag = SL.select_l_candidates(_inputs(None, board=[_board_row("300001.SZ")], seats=seats,
                                             bars_t={"300001.SZ": ok}, total_share={"300001.SZ": 5e4}))
    assert "face_value" not in diag["rejects"]


def _m_run(scale):
    """M 的规则样例（同 test_ace_m_portfolio.StrategyMRuleTests），只把 300100 的价格整体乘以 scale。"""
    start = datetime.date(2025, 9, 1)
    dates = [(start + datetime.timedelta(days=i)).strftime("%Y%m%d") for i in range(90)]
    t = dates[-1]
    s = scale
    base = {"open": 10.0 * s, "high": 10.0 * s, "low": 9.0 * s, "close": 10.0 * s, "pre_close": 10.0 * s,
            "amount": 80_000.0, "vol": 1000.0}
    plain = {"open": 10.0, "high": 10.0, "low": 9.0, "close": 10.0, "pre_close": 10.0, "amount": 80_000.0, "vol": 1000.0}
    daily = {}
    for d in dates[-20:]:
        bar, mood = dict(base), dict(plain)
        if d in dates[-6:-1]:
            bar.update(close=10.4 * s, pre_close=10.0 * s)
        if d == dates[-2]:          # 昨日主板涨停股，今日 +1%：市场情绪条件与原样例相同
            mood.update(close=11.0, pre_close=10.0, high=11.0)
        if d == t:
            bar.update(open=10.5 * s, high=12.0 * s, low=10.4 * s, close=12.0 * s, pre_close=10.0 * s, amount=120_000.0)
            mood.update(close=11.11, pre_close=11.0)
        daily[d] = _daily_frame(1100, {"300100.SZ": bar, "000900.SZ": mood})
    list_dates = {code: "20200101" for code in daily[t].ts_code}
    limit_today = pd.DataFrame([{"ts_code": "300100.SZ", "fd_amount": 1_000.0}])
    basic = pd.DataFrame([{"ts_code": "300100.SZ", "circ_mv": 100_000.0}])
    return SM.build_m_candidates(t, dates, daily, limit_today, basic, list_dates, lambda code, day: False)


def test_m_candidate_below_floor_is_cancelled():
    cands, diag = _m_run(1.0)
    assert list(cands.ts_code) == ["300100.SZ"] and "face_value" not in diag["rejects"]
    cands, diag = _m_run(0.08)     # 信号日收盘 0.96 元，其余条件与上面相同
    assert cands.empty and diag["rejects"].get("face_value") == 1
    cands, diag = _m_run(0.095)    # 信号日收盘 1.14 元：1 元以上、1.2 元以下，同样取消
    assert cands.empty and diag["rejects"].get("face_value") == 1
