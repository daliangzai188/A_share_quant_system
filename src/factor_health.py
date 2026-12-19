"""因子健康监控：用整个涨停池衡量各腿条件集（A、C；E已于2026-12-18删除）是否还有优势。

为什么需要它：实盘每月只有约5笔成交，等成交攒够证据太慢；而满足条件的涨停股
每月有十几到几十只，一年一两百只。条件集的优势先垮，成交结果才会垮，所以它是
更快的前瞻指标。

原条件线固定按T+2。全分支线复用入围过滤与退出解析，A含同日主池为空时的补位，C按T+2或T+3。
指标=滚动12个月的"匹配均值 − 不匹配均值"（差额剔掉了行情好坏），
失败线在配置里冻结，连续N个月跌破才报警。本模块只读数据、只出数字，不参与任何门禁。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np
import pandas as pd


FORWARD_HOLD = 2  # T+1开盘买、T+2收盘卖


@dataclass(frozen=True)
class FactorHealthSettings:
    enabled: bool
    window: int
    min_periods: int
    min_samples: int
    consecutive_months: int
    min_month_samples: int
    lines: dict[str, float]


def load_settings(config: Mapping[str, Any]) -> FactorHealthSettings:
    section = dict(config.get("factor_health", {}) or {})
    return FactorHealthSettings(
        enabled=bool(section.get("enabled", False)),
        window=int(section.get("window_months", 12)),
        min_periods=int(section.get("min_periods", 10)),
        min_samples=int(section.get("min_samples", 60)),
        consecutive_months=int(section.get("consecutive_months", 2)),
        min_month_samples=int(section.get("min_month_samples", 3)),
        lines={str(k).upper(): float(v) for k, v in (section.get("lines", {}) or {}).items()},
    )


def parse_condition_profiles(
    strategy_config: Mapping[str, Any], *, original: bool = False
) -> dict[str, list[list[tuple[str, list[str]]]]]:
    """解析静态条件。原线仅覆盖等值条件。A同日补位和C持有期由 profile_offsets 处理。"""

    out: dict[str, list[list[tuple[str, list[str]]]]] = {}
    a_profiles = (strategy_config.get("candidate_filters", {}) or {}).get("condition_profiles", [])
    c_profiles = (
        (strategy_config.get("paper_ab_filtered_strategy", {}) or {})
        .get("c_strategy", {})
        .get("condition_profiles", [])
    )
    for leg, profiles in (("A", a_profiles), ("C", c_profiles)):
        parsed: list[list[tuple[str, list[str]]]] = []
        for profile in profiles or []:
            branch: list[tuple[str, list[str]]] = []
            for condition in profile.get("conditions", []) or []:
                column = condition.get("column")
                operator = condition.get("operator", "==")
                if operator == "in" and original:
                    branch = []
                    break
                if operator not in ("in", "=="):
                    raise ValueError(f"{leg} 不支持的条件运算符 {operator}")
                value = condition.get("values" if operator == "in" else "value")
                if not column or value is None or (operator == "in" and (not isinstance(value, list) or not value)):
                    raise ValueError(f"{leg} 条件不完整 {column}")
                values = [str(v) for v in value] if isinstance(value, list) else [str(value)]
                branch.append((str(column), values))
            if branch:
                parsed.append(branch)
        out[leg] = parsed
    return out


def condition_mask(frame: pd.DataFrame, branches: Sequence[Sequence[tuple[str, Sequence[str]]]]) -> tuple[pd.Series, int]:
    """分支之间取并集、分支内部取交集；字段缺失的分支跳过并计数。"""

    mask = pd.Series(False, index=frame.index)
    used = 0
    for branch in branches:
        sub = pd.Series(True, index=frame.index)
        ok = True
        for column, values in branch:
            if column not in frame.columns:
                ok = False
                break
            sub &= frame[column].astype(str).isin([str(v) for v in values])
        if ok:
            mask |= sub
            used += 1
    return mask, used


def attach_forward_returns(
    pool: pd.DataFrame,
    *,
    calendar_dates: Sequence[str],
    daily_dir: Path,
    adj_dir: Path,
    hold: int = FORWARD_HOLD,
    strict: bool = False,
) -> pd.DataFrame:
    """给涨停池每行补上 T+1开盘→T+(1+hold-1)收盘 的前复权收益；缺行情的行丢弃。"""

    dates = [str(d) for d in calendar_dates]
    index = {d: i for i, d in enumerate(dates)}
    frame = pool.copy()
    frame["trade_date"] = frame["trade_date"].astype(str)
    frame["ts_code"] = frame["ts_code"].astype(str)
    frame["entry_date"] = [
        dates[index[d] + 1] if index.get(d, -1) >= 0 and index[d] + 1 < len(dates) else ""
        for d in frame["trade_date"]
    ]
    frame["exit_date"] = [
        dates[index[d] + hold] if index.get(d, -1) >= 0 and index[d] + hold < len(dates) else ""
        for d in frame["trade_date"]
    ]
    wanted = sorted({d for d in frame["entry_date"] if d} | {d for d in frame["exit_date"] if d})
    if strict:
        if frame.duplicated(["trade_date", "ts_code"]).any() or not frame.trade_date.isin(dates).all():
            raise ValueError("研究池股票日重复或不在交易日历")
        for date in wanted:
            if not all((base / f"{date}.csv").is_file() for base in (daily_dir, adj_dir)):
                raise ValueError(f"{date} 日线或复权文件缺失")
    codes = set(frame["ts_code"])
    quotes: list[pd.DataFrame] = []
    for date in wanted:
        path = daily_dir / f"{date}.csv"
        if not path.exists():
            continue
        day = pd.read_csv(path, usecols=["ts_code", "trade_date", "open", "close"],
                          dtype={"ts_code": str, "trade_date": str})
        if strict and (day.empty or not day.trade_date.eq(date).all() or day.ts_code.duplicated().any()):
            raise ValueError(f"{date} 日线为空、日期不符或代码重复")
        quotes.append(day[day["ts_code"].isin(codes)])
    if not quotes:
        return frame.iloc[0:0].assign(ret=pd.Series(dtype=float))
    daily = pd.concat(quotes, ignore_index=True)
    adjs: list[pd.DataFrame] = []
    for date in wanted:
        path = adj_dir / f"{date}.csv"
        if not path.exists():
            continue
        item = pd.read_csv(path, usecols=["ts_code", "trade_date", "adj_factor"],
                           dtype={"ts_code": str, "trade_date": str})
        if strict and (item.empty or not item.trade_date.eq(date).all() or item.ts_code.duplicated().any()):
            raise ValueError(f"{date} 复权因子为空、日期不符或代码重复")
        adjs.append(item[item["ts_code"].isin(codes)])
    if adjs:
        daily = daily.merge(pd.concat(adjs, ignore_index=True), on=["ts_code", "trade_date"], how="left")
    else:
        daily["adj_factor"] = 1.0
    daily["adj_factor"] = pd.to_numeric(daily["adj_factor"], errors="coerce")
    if not strict:
        daily["adj_factor"] = daily["adj_factor"].fillna(1.0)
    entry = daily.rename(columns={"trade_date": "entry_date", "open": "entry_open", "adj_factor": "entry_adj"})
    exit_ = daily.rename(columns={"trade_date": "exit_date", "close": "exit_close", "adj_factor": "exit_adj"})
    frame = frame.merge(entry[["ts_code", "entry_date", "entry_open", "entry_adj"]], on=["ts_code", "entry_date"], how="left")
    frame = frame.merge(exit_[["ts_code", "exit_date", "exit_close", "exit_adj"]], on=["ts_code", "exit_date"], how="left")
    if strict:
        priced = frame.loc[frame.entry_open.notna() & frame.exit_close.notna(),
                           ["entry_open", "exit_close", "entry_adj", "exit_adj"]]
        if not np.isfinite(priced.values).all() or not (priced > 0).all().all():
            raise ValueError("因子健康缺少有效价格或复权因子")
    frame["ret"] = (frame["exit_close"] * frame["exit_adj"]) / (frame["entry_open"] * frame["entry_adj"]) - 1.0
    return frame.dropna(subset=["ret"]).copy()


def monthly_edge(frame: pd.DataFrame, mask: pd.Series) -> pd.DataFrame:
    """每月：匹配样本数、匹配均值、不匹配均值、差额。"""

    month = frame["trade_date"].astype(str).str[:6]
    hit = frame[mask].groupby(month[mask]).ret.agg(["size", "mean"])
    miss = frame[~mask].groupby(month[~mask]).ret.mean()
    months = sorted(set(month))
    return pd.DataFrame(
        {
            "n": hit["size"].reindex(months).fillna(0).astype(int),
            "hit": hit["mean"].reindex(months),
            "miss": miss.reindex(months),
        },
        index=months,
    ).assign(edge=lambda x: x["hit"] - x["miss"])


def rolling_health(
    monthly: pd.DataFrame,
    *,
    window: int,
    min_periods: int,
    min_samples: int,
    line: float | None,
    consecutive_months: int,
    min_month_samples: int = 3,
) -> dict[str, Any]:
    """滚动窗口差额、当前值、连续跌破月数与是否触发。

    只有当月自身的匹配样本不少于 ``min_month_samples`` 时，该月才算"有新证据"：
    新月份刚开始、还没有样本时，滚动值只是把最老的月份挤出窗口，不能算作又一个
    月跌破（2026-09-30发现：否则10月第一份周报会凭空触发2/2报警）。
    """

    rolled = monthly["edge"].rolling(window, min_periods=min_periods).mean()
    counts = monthly["n"].rolling(window, min_periods=min_periods).sum()
    valid = pd.DataFrame({"edge": rolled, "n": counts, "month_n": monthly["n"]}).dropna(subset=["edge", "n"])
    valid = valid[(valid["n"] >= int(min_samples)) & (valid["month_n"] >= int(min_month_samples))]
    if valid.empty:
        return {"value": None, "samples": 0, "months_below": 0, "triggered": False,
                "line": line, "months": []}
    below: list[str] = []
    if line is not None:
        for month in reversed(list(valid.index)):
            if float(valid.loc[month, "edge"]) <= float(line):
                below.append(str(month))
            else:
                break
        below.reverse()
    return {
        "value": float(valid["edge"].iloc[-1]),
        "samples": int(valid["n"].iloc[-1]),
        "as_of": str(valid.index[-1]),
        "line": line,
        "months_below": len(below),
        "months": below,
        "need_months": int(consecutive_months),
        "triggered": line is not None and len(below) >= int(consecutive_months),
    }


def profile_offsets(pool: pd.DataFrame, strategy: dict) -> pd.DataFrame:
    """先在完整信号日上确定各腿入围和持有期，不能用未来报价缺失反推主池为空。"""
    from src.ac_rules import c_selection_config
    from src.acde_rolling_candidates import make_generator, strict_signal_pool
    from src.strategy_c_exit import resolve_c_exit_decision

    keys = ["trade_date", "ts_code"]
    if pool.duplicated(keys).any() or pool[keys].isna().any().any():
        raise ValueError("研究池股票日重复或缺失")
    fields = {"allow_buy_reliable", "is_fill_score_reliable", "is_fd_amount_abnormal", "strategy_compatible"}
    profiles = parse_condition_profiles(strategy)
    fields.update(col for branches in profiles.values() for branch in branches for col, _ in branch)
    missing = fields.difference(pool.columns)
    if missing or not all(profiles.values()):
        raise ValueError(f"全分支条件或质量字段缺失 {sorted(missing)}")
    dates = set(pool.trade_date)
    eligible = strict_signal_pool(pool, signal_dates=dates, allowed_signal_dates=dates)
    labels = pool[keys].copy()
    c_cfg = strategy["paper_ab_filtered_strategy"]["c_strategy"]
    for leg, config in (("A", strategy), ("C", c_selection_config(strategy))):
        picks = make_generator(config).apply_strategy_filters(eligible)
        matched = picks.matched_condition_profile_ids
        if leg == "A":
            offsets = pd.Series(FORWARD_HOLD, index=matched.index)
        else:
            periods = {ids: resolve_c_exit_decision(c_cfg, ids).exit_signal_offset for ids in matched.unique()}
            if not set(periods.values()) <= {2, 3}:
                raise ValueError("C 存在尚未支持的退出期")
            offsets = matched.map(periods)
        labels = labels.merge(picks[keys].assign(**{leg: offsets}), how="left", on=keys, validate="1:1")
        labels[leg] = labels[leg].fillna(0).astype(int)
    return labels


def priced_profiles(labels, dates, raw, *, batch_years=False):
    """两种期限共用已冻结的入围标记。只对截至核验日已经成熟的报价计收益。"""
    panels = {}
    for hold in (2, 3):
        mature = labels[labels.trade_date <= dates[-1-hold]] if len(dates) > hold else labels.iloc[:0]
        if mature.empty:
            raise ValueError(f"T+{hold} 无到期样本")
        groups = (mature.groupby(mature.trade_date.str[:4]) if batch_years else [(None, mature)])
        panels[hold] = pd.concat([
            attach_forward_returns(part, calendar_dates=dates, daily_dir=raw / "daily",
                                   adj_dir=raw / "adj_factor", hold=hold, strict=True)
            for _, part in groups
        ], ignore_index=True)
        if panels[hold].empty:
            raise ValueError(f"T+{hold} 无有效报价")
    return panels


def profile_monthly(panels, leg, *, cutoff=None):
    """同月同持有期的匹配与未匹配均值差。不同期限按该月各自命中数量加权。"""
    parts = []
    for hold in ((2,) if leg == "A" else (2, 3)):
        frame = panels[hold]
        if cutoff:
            frame = frame[frame.exit_date <= cutoff]
        month = frame.trade_date.str[:6]
        hit = frame[frame[leg] == hold].groupby(month).ret.agg(["size", "mean"])
        miss = frame[frame[leg] == 0].groupby(month).ret.mean()
        tab = hit.join(miss.rename("other"))
        if tab.other.isna().any():
            raise ValueError(f"{leg} 同期对照池为空")
        parts.append(pd.DataFrame({"n": tab["size"], "total": tab["size"] * tab["mean"],
                                   "control": tab["size"] * tab.other}))
    data = pd.concat(parts).groupby(level=0).sum()
    grid = panels[2] if not cutoff else panels[2][panels[2].exit_date <= cutoff]
    months = sorted(set(grid.trade_date.str[:6]))
    if months:
        months = pd.period_range(months[0], months[-1], freq="M").strftime("%Y%m")
    data = data.reindex(months, fill_value=0)
    return pd.DataFrame({"n": data.n, "edge": (data.total - data.control) / data.n.replace(0, np.nan)})
