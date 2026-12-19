"""以冻结月份当时能看到的收益，单独标定全分支因子线。"""
import json
from pathlib import Path

import pandas as pd

from src.factor_health import load_settings, priced_profiles, profile_monthly, profile_offsets, rolling_health
from src.equity_curve_stop import open_dates_from_calendar
from research.ace_m_l_benchmark.health_baselines import TRAIN_END


def calibrate(pool, strategy, settings, dates, raw):
    dates = [day for day in dates if day[:6] <= TRAIN_END]
    if not dates or dates[-1][:6] != TRAIN_END:
        raise ValueError("缺少冻结期末交易日")
    pool = pool[pool.trade_date <= dates[-1]]
    panels = priced_profiles(profile_offsets(pool, strategy), dates, raw, batch_years=True)
    result = {}
    for leg in "AC":
        valid = []
        for month in sorted(set(pool.trade_date.str[:6])):
            monthly = profile_monthly(panels, leg, cutoff=month + "31")
            if monthly.empty:
                continue
            item = rolling_health(monthly, window=settings.window, min_periods=settings.min_periods,
                                  min_samples=settings.min_samples, min_month_samples=settings.min_month_samples,
                                  consecutive_months=settings.consecutive_months, line=None)
            if item.get("as_of") == month:
                valid.append(item)
        if not valid:
            raise ValueError(f"{leg} 全分支样本不足")
        worst = min(valid, key=lambda row: row["value"])
        result[leg] = dict(line=worst["value"], month=worst["as_of"], samples=worst["samples"], months=len(valid))
    return result


if __name__ == "__main__":
    from tests.golden.golden_master import NEW_DATA, verify_data
    verify_data(NEW_DATA, "ace_m_l")
    raw = NEW_DATA / "raw"
    pool = pd.read_csv(NEW_DATA / "dataset/strict_feature_pool.csv", dtype={"trade_date": str}, low_memory=False)
    print(json.dumps(calibrate(pool, json.loads(Path("config/strategy_config.json").read_text()),
                               load_settings(json.loads(Path("config/config.json").read_text())),
                               open_dates_from_calendar(raw / "trade_calendar.csv"), raw), indent=2))
