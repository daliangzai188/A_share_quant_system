"""冻结行情上的预警基准。复用生产计划、停手判定和前复权收益，只读，不影响交易。

影子账与行情分档沿用 2020-08 开始的有效期。先算连续序列再取样本外终点，
不拼接两个样本外区间。因子线只用 2026-07 及以前的信号月，不吸收上线后退化。
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from src.ace_m_replay import ace_plans_by_day, replay_ace_m
from src.equity_curve_stop import (completed_month_returns, load_regime_buckets,
                                   load_weekly_report_settings, open_dates_from_calendar)
from src.factor_health import (FORWARD_HOLD, attach_forward_returns, condition_mask,
                               load_settings, monthly_edge, parse_condition_profiles, rolling_health)
from src.strategy_e import load_e_spec


TRAIN_START, TRAIN_END = "202308", "202607"
SHADOW_START = "202008"
COVERAGE_START = "20200421"  # 更早的封单金额单位错误，不能用于校准正常覆盖率。


def _out_of_sample(months):
    return ((months >= SHADOW_START) & (months < TRAIN_START)) | (months > TRAIN_END)


def _shadow_stats(nav, allowed, settings):
    """每天的踏空可高于整段最终值，分别披露。末日仍停手的段不参与历史极值。"""
    flags = pd.Series(allowed).reindex(nav.index)
    if not pd.api.types.is_bool_dtype(flags) or flags.isna().any():
        raise ValueError("影子账停手状态缺失或非布尔值")
    oos = _out_of_sample(nav.index.str[:6])
    r3 = (nav / nav.shift(settings.window_3m) - 1)[oos]
    r6 = (nav / nav.shift(settings.window_6m) - 1)[oos]
    if r3.empty or r3.isna().any() or r6.isna().any():
        raise ValueError("影子账样本外窗口不足")
    episodes, peaks = [], []
    for _, segment in nav[~flags].groupby(flags.cumsum()):
        start, end = segment.index[0], segment.index[-1]
        if end == nav.index[-1] or start == nav.index[0]:
            continue
        gain = segment / nav.iloc[nav.index.get_loc(start) - 1] - 1
        span = dict(start=start, end=end, days=len(segment))
        episodes.append(dict(span, gain=float(gain.iloc[-1])))
        peaks.append(dict(span, gain=float(gain.max()), as_of=gain.idxmax()))
    if not episodes:
        raise ValueError("没有完整停手段")
    worst = max(episodes, key=lambda row: row["gain"])
    return dict(window_3m=settings.window_3m, window_6m=settings.window_6m, windows=len(r3),
                shadow_3m_fail=float(r3.quantile(.10)), shadow_6m_fail=float(r6.quantile(.10)),
                median_3m=float(r3.median()), negative_share_3m=float((r3 < 0).mean()),
                stop_episodes=len(episodes), worst_stop_missed_gain=worst["gain"], worst_stop=worst,
                peak_stop=max(peaks, key=lambda row: row["gain"]))


def _regimes(nav, counts, buckets):
    monthly = pd.Series(dict(completed_month_returns(nav.index, nav.values, count=len(nav))))
    monthly = monthly[_out_of_sample(monthly.index)]
    means = counts.groupby(counts.index.str[:6]).mean().reindex(monthly.index)
    groups = []
    assigned = pd.Series(0, index=monthly.index)
    for bucket in buckets:
        mask = means.map(bucket.contains)
        assigned += mask.astype(int)
        returns = monthly[mask]
        if returns.empty:
            raise ValueError(f"行情档位 {bucket.label} 无样本")
        groups.append(dict(limit_up_min=bucket.limit_up_min, limit_up_max=bucket.limit_up_max,
                           oos_months=len(returns), oos_median=float(returns.median()),
                           oos_win_rate=float((returns > 0).mean())))
    if means.isna().any() or not assigned.eq(1).all():
        raise ValueError("行情校准月份缺失或档位重叠")
    return groups


def _coverage(pool, counts, minimum):
    totals = counts[(counts.index >= COVERAGE_START) & (counts >= minimum)]
    rows = pool.groupby("trade_date").size().reindex(totals.index, fill_value=0)
    if rows.empty or (rows <= 0).any() or (rows > totals).any():
        raise ValueError("覆盖率校准期研究池缺日或只数异常")
    ratio = rows / totals
    day = ratio.idxmin()
    return dict(days=len(rows), minimum=float(ratio.min()), median=float(ratio.median()),
                date=day, rows=int(rows[day]), limit_up=int(totals[day]))


def _factor_line(monthly, settings):
    """每个历史月末调用线上同一函数。样本不足时返回上一有效月，按月份去重。"""
    values = {}
    for month in monthly.loc[:TRAIN_END].index:
        item = rolling_health(monthly.loc[:month], window=settings.window, min_periods=settings.min_periods,
                              min_samples=settings.min_samples, min_month_samples=settings.min_month_samples,
                              consecutive_months=settings.consecutive_months, line=None)
        if item.get("as_of") == month:
            values[month] = item
    if not values:
        raise ValueError("因子健康冻结窗口内可判月份不足")
    worst = min(values.values(), key=lambda row: row["value"])
    return dict(line=worst["value"], month=worst["as_of"], months=len(values), samples=worst["samples"])


def _verify_adjustments(frame, adj_dir):
    """生产函数允许缺复权因子时回退到 1，离线定线必须能核对到原件。"""
    requests = pd.concat([
        frame[["ts_code", f"{side}_date", f"{side}_adj"]].set_axis(["ts_code", "date", "used"], axis=1)
        for side in ("entry", "exit")
    ]).drop_duplicates()
    for day, need in requests.groupby("date"):
        raw = pd.read_csv(adj_dir / f"{day}.csv", dtype={"trade_date": str, "ts_code": str},
                          usecols=["trade_date", "ts_code", "adj_factor"])
        actual = raw.set_index("ts_code").adj_factor.reindex(need.ts_code)
        if not raw.trade_date.eq(day).all() or not (actual > 0).all() or not np.array_equal(actual, need.used):
            raise ValueError(f"{day} 复权因子缺失或不符")


def _factor_stats(pool, profiles, settings, raw, calendar):
    mature = pool[pool.trade_date <= calendar[-1 - FORWARD_HOLD]]
    if mature.empty:
        raise ValueError("没有已到期的因子健康样本")
    for day in calendar[calendar.index(mature.trade_date.min()) + 1:]:
        for folder in ("daily", "adj_factor"):
            if not (raw / folder / f"{day}.csv").is_file():
                raise ValueError(f"{day} 缺少 {folder} 行情文件")
    # 按年分批读日线，跨年持有仍用同一完整交易日历。只有已到期且双边有报价的行进入诊断。
    frame = pd.concat([
        attach_forward_returns(part, calendar_dates=calendar, daily_dir=raw / "daily", adj_dir=raw / "adj_factor")
        for _, part in mature.groupby(mature.trade_date.str[:4])
    ], ignore_index=True)
    if (frame.empty or frame.duplicated(["trade_date", "ts_code"]).any()
            or not np.isfinite(frame.ret).all() or (frame.entry_open <= 0).any() or (frame.exit_close <= 0).any()):
        raise ValueError("因子健康收益样本缺失、重复或价格异常")
    _verify_adjustments(frame, raw / "adj_factor")
    health = {}
    for leg, branches in profiles.items():
        mask, used = condition_mask(frame, branches)
        if not used or used != len(branches):
            raise ValueError(f"{leg} 条件分支缺失")
        health[leg] = dict(_factor_line(monthly_edge(frame, mask), settings), branches=used)
    quality = dict(pool_rows=len(pool), pending=len(pool) - len(mature),
                   missing_quotes=len(mature) - len(frame), priced=len(frame))
    return health, quality


def _ace_slippage(config, legs, allowed, days):
    """只用 ACE，停手日不开仓。固定已生成的计划、成交条件和判定，仅替换买卖双边滑点。"""
    fees = config["analysis"]
    base = float(fees["slippage_rate"])
    plans = ace_plans_by_day(legs)
    start = config["strategy_warnings"]["replay_start"]
    days = [day for day in days if day >= start]
    oos = [day for day in days if not TRAIN_START <= day[:6] <= TRAIN_END]
    if not oos or oos[0][:6] >= TRAIN_START or oos[-1][:6] <= TRAIN_END:
        raise ValueError("只用 ACE 的样本外窗口不完整")

    def evaluate(pct):
        side = pct / 200
        buy, sell = (1 + side) / (1 + base), (1 - side) / (1 - base)
        adjusted = {}
        for day, rows in plans.items():
            adjusted[day] = []
            for row in rows:
                if row["status"] == "OK" and side != base:
                    row = dict(row, entry_price=float(row["entry_price"]) * buy,
                               stock_return_before_fees=(1 + float(row["stock_return_before_fees"])) * sell / buy - 1)
                adjusted[day].append(row)
        equity, trades = replay_ace_m(
            days, adjusted, allowed, {}, None, use_m=False, ace_halted_weight=0.,
            commission_rate=fees["commission_rate"], minimum_commission=fees["minimum_commission"],
            transfer_rate=fees["transfer_fee_rate"], stamp_schedule=fees["stamp_tax_schedule"])
        # 只用样本外两段各自的期末/期初倍数，跨期资金仍按连续回放占用。
        pre = equity[equity.index.str[:6] < TRAIN_START].iloc[-1] / equity.iloc[0]
        post = equity.iloc[-1] / equity[equity.index.str[:6] <= TRAIN_END].iloc[-1]
        return float((pre * post) ** (21 / len(oos)) - 1), trades

    baseline, trades = evaluate(base * 200)
    if not np.isfinite(baseline) or baseline <= 0:
        raise ValueError("只用 ACE 的样本外月均非正，不能按折半定线")
    half = baseline / 2
    # 保持原报警线的一位小数。找出折半点两侧相邻的 0.1 个百分点，取最接近的一档。
    previous = (base * 200, baseline)
    for tenth in range(int(base * 2000) + 1, 101):
        point = (tenth / 10, evaluate(tenth / 10)[0])
        if point[1] <= half:
            limit, monthly = min((previous, point), key=lambda p: abs(p[1] - half))
            return dict(trades=len(trades), oos_trades=int(trades.action_date.isin(oos).sum()), oos_days=len(oos),
                        base_pct=base * 200, base_monthly=baseline, half_monthly=half, limit_pct=limit,
                        limit_monthly=monthly, bracket=[previous, point])
        previous = point
    raise ValueError("未找到只用 ACE 的样本外月均折半档位")


def compute_health_baselines(config, root: Path, dataset: Path, shadow, ace_allowed, end: str) -> dict:
    """按截止日截断日历和冻结池，不读取未来报价，拒绝缺日或错位输入。"""
    raw = root / "data/raw"
    calendar = [d for d in open_dates_from_calendar(raw / "trade_calendar.csv") if d <= end]
    nav = shadow["nav"]
    if (not calendar or calendar[-1] != end or not nav.index.is_unique
            or nav.index.tolist() != [d for d in calendar[1:] if d >= config["equity_curve_stop"]["history_start"]]
            or not np.isfinite(nav).all() or not (nav > 0).all()):
        raise ValueError("影子账与交易日历不一致或净值异常")
    market = pd.read_csv(dataset / "market_sentiment.csv", dtype={"trade_date": str},
                         usecols=["trade_date", "limit_up_count"]).set_index("trade_date")
    counts = market.loc[market.index <= end, "limit_up_count"]
    if (list(counts.index) != calendar or not np.isfinite(counts).all()
            or (counts < 0).any() or (counts % 1 != 0).any()):
        raise ValueError("全市场涨停数与交易日历不一致或数值异常")
    strategy = json.loads((root / "config/strategy_config.json").read_text(encoding="utf-8"))
    profiles = parse_condition_profiles(strategy, load_e_spec(root))
    fields = {col for branches in profiles.values() for branch in branches for col, _ in branch}
    pool = pd.read_csv(dataset / "strict_feature_pool.csv", dtype={"trade_date": str, "ts_code": str},
                       usecols=sorted(fields | {"trade_date", "ts_code"}), low_memory=False)
    if pool.trade_date.isna().any():
        raise ValueError("研究池信号日缺失")
    pool = pool[pool.trade_date <= end]
    if (pool.empty or pool.ts_code.isna().any() or not pool.trade_date.isin(calendar).all()
            or pool.duplicated(["trade_date", "ts_code"]).any()):
        raise ValueError("研究池为空、日期异常或股票重复")
    coverage = _coverage(pool, counts, config["review_triggers"]["pool_coverage_min_limit_up"])
    stats = _shadow_stats(nav, ace_allowed, load_weekly_report_settings(config))
    regimes = _regimes(nav, counts, load_regime_buckets(config)[0])
    slippage = _ace_slippage(config, shadow["legs"], ace_allowed, nav.index)
    factors, quality = _factor_stats(pool, profiles, load_settings(config), raw, calendar)
    return dict(factor_health=factors, data_quality=quality, shadow=stats, regime_buckets=regimes,
                pool_coverage=coverage, ace_slippage=slippage)
