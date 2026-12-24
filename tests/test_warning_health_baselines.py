"""预警基准的历史窗口、数据拒绝条件与滑点测试。只读黄金样本，不接实盘。"""
import json
from pathlib import Path

import pandas as pd
import pytest

from research.ace_m_l_benchmark.health_baselines import (
    _ace_slippage, _coverage, _factor_line, _regimes, _shadow_stats, _verify_adjustments,
)
from src.equity_curve_stop import load_regime_buckets, load_weekly_report_settings
from src.factor_health import load_settings


ROOT = Path(__file__).resolve().parents[1]
GOLDEN = ROOT / "tests/golden/expected_ace_m_l"
CONFIG = json.loads((ROOT / "config/config.json").read_text(encoding="utf-8"))


def test_shadow_lines_use_oos_endpoints_and_completed_stops():
    nav = pd.read_csv(GOLDEN / "shadow_nav.csv", dtype={"date": str}, float_precision="round_trip").set_index("date").nav
    flags = pd.read_csv(GOLDEN / "stop_decisions.csv", dtype={"date": str}).set_index("date").allowed
    settings = load_weekly_report_settings(CONFIG)
    stats = _shadow_stats(nav, flags.to_dict(), settings)
    assert stats["windows"] == 793
    assert stats["shadow_3m_fail"] == pytest.approx(-0.24997862235977764)
    assert stats["shadow_6m_fail"] == pytest.approx(-0.21508495157726917)
    assert stats["stop_episodes"] == 11
    assert stats["worst_stop"]["end"] == "20221201"
    assert stats["worst_stop_missed_gain"] == pytest.approx(0.27850720607130963)
    assert stats["peak_stop"]["as_of"] == "20221129"
    assert stats["peak_stop"]["gain"] == pytest.approx(0.27850720607130963)
    # 未结束的最后一段即使涨幅更大也不能顶替历史完整段。
    nav.iloc[-1] *= 10
    assert _shadow_stats(nav, flags.to_dict(), settings)["peak_stop"] == stats["peak_stop"]
    with pytest.raises(ValueError, match="停手状态"):
        _shadow_stats(nav, flags.iloc[:-1].to_dict(), settings)


def test_only_completed_oos_months_calibrate_regimes():
    idx = ["20200731", "20200831", "20200930", "20201030", "20201130", "20230831", "20260803"]
    nav = pd.Series([1., 1., 1.1, 1.21, 1.0, 2.0, 10.0], index=idx)
    counts = pd.Series([0, 39, 40, 60, 80, 60, 60], index=idx)
    buckets = _regimes(nav, counts, load_regime_buckets(CONFIG)[0])
    assert [b["oos_months"] for b in buckets] == [1, 1, 1, 1]
    assert [b["oos_win_rate"] for b in buckets] == [0., 1., 1., 0.]
    assert buckets[2]["oos_median"] == pytest.approx(.1)


def test_factor_floor_ignores_thin_months_and_future_signals():
    settings = load_settings({"factor_health": dict(window_months=2, min_periods=2, min_samples=5, min_month_samples=3)})
    monthly = pd.DataFrame({"n": [5, 5, 1, 5], "edge": [.1, .2, -.9, -.9]},
                           index=["202605", "202606", "202607", "202608"])
    result = _factor_line(monthly, settings)
    assert (result["month"], result["months"], result["samples"]) == ("202606", 1, 10)
    assert result["line"] == pytest.approx(.15)
    with pytest.raises(ValueError, match="可判月份不足"):
        _factor_line(monthly.iloc[:1], settings)


def test_pool_coverage_ignores_known_bad_period_and_thin_days_but_rejects_missing_eligible_days():
    counts = pd.Series([100, 9, 10, 12], index=["20200420", "20200421", "20200422", "20200423"])
    pool = pd.DataFrame({"trade_date": ["20200422"] * 4 + ["20200423"] * 6})
    item = _coverage(pool, counts, 10)
    assert item == dict(days=2, minimum=.4, median=.45, date="20200422", rows=4, limit_up=10)
    with pytest.raises(ValueError, match="研究池缺日"):
        _coverage(pool.iloc[:4], counts, 10)


def test_missing_adjustment_cannot_silently_use_one(tmp_path):
    frame = pd.DataFrame([dict(ts_code="000001.SZ", entry_date="20261020", exit_date="20261021",
                               entry_adj=1., exit_adj=1.)])
    for day in ("20261020", "20261021"):
        pd.DataFrame([dict(ts_code="000001.SZ", trade_date=day, adj_factor=1.)]).to_csv(
            tmp_path / f"{day}.csv", index=False)
    _verify_adjustments(frame, tmp_path)
    (tmp_path / "20261021.csv").write_text("ts_code,trade_date,adj_factor\n000002.SZ,20261021,1.0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="复权因子"):
        _verify_adjustments(frame, tmp_path)


def test_slippage_half_point_with_frozen_plans_and_three_trade_confirmation():
    legs = {leg: pd.read_csv(GOLDEN / f"plans_{leg}.csv", dtype=str, keep_default_na=False) for leg in "AC"}
    flags = pd.read_csv(GOLDEN / "stop_decisions.csv", dtype={"date": str}).set_index("date").allowed
    result = _ace_slippage(CONFIG, legs, flags.to_dict(), flags.index)
    assert (result["trades"], result["oos_trades"], result["oos_days"]) == (249, 103, 955)
    assert result["base_monthly"] == pytest.approx(.02890600894255102)   # 单票封顶 70%（2026-12-25）
    assert result["limit_pct"] == 1.1
    assert CONFIG["review_triggers"]["ace_slippage_limit_pct"] == 1.0   # 重算能放宽到 1.1，仍用原来更严的 1.0
    assert result["limit_monthly"] == pytest.approx(.0141362403230465)
    assert result["bracket"][0][1] > result["half_monthly"] > result["bracket"][1][1]
