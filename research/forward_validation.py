"""冻结规则的组合与独立回放核验。仅读取可追溯的离线输入，不接入交易流程。"""
from __future__ import annotations

from datetime import datetime
from itertools import groupby
from pathlib import Path

import numpy as np
import pandas as pd


LEGS = tuple("ACML")
BOOK = "ACML"


def date(value):
    if not isinstance(value, str) or len(value) != 8:
        raise ValueError(f"日期必须为 YYYYMMDD {value}")
    return datetime.strptime(value, "%Y%m%d").date()


def read(path, required):
    data = pd.read_csv(path, dtype=str, encoding="utf-8-sig")
    if data.empty or set(required) - set(data) or data[list(required)].isna().any().any():
        raise ValueError(f"{Path(path).name} 数据为空或必填字段缺失")
    return data


def numeric(frame, fields):
    for column in fields:
        frame[column] = pd.to_numeric(frame[column], errors="raise")
        if not np.isfinite(frame[column]).all():
            raise ValueError(f"{column} 存在非有限数")


def load(paths, plan):
    """交易必须是按股票合并的开仓记录，净值必须包含首日前一交易日。"""
    start, end = plan["start"], plan["end"]
    dates = read(paths["calendar"], ("cal_date", "is_open"))
    if dates.cal_date.duplicated().any() or not dates.is_open.isin(["0", "1"]).all():
        raise ValueError("交易日历重复或状态未知")
    sessions = sorted(dates.loc[dates.is_open == "1", "cal_date"])
    for day in sessions:
        date(day)
    if dates.cal_date.max() < end or not sessions[0] < start:
        raise ValueError("交易日历覆盖不足")
    base = max(day for day in sessions if day < start)
    expected = [day for day in sessions if base <= day <= end]
    columns = (BOOK,) if plan["model"] == "minute" else (*LEGS, BOOK)
    nav = read(paths["nav"], ("day", *columns) if len(columns) > 1 else ("day", "nav"))
    if len(columns) == 1:
        nav = nav[["day", "nav"]].rename(columns={"nav": BOOK})
    nav = nav[nav.day.between(base, end)].set_index("day")[list(columns)]
    if list(nav.index) != expected or len(nav) < 2:
        raise ValueError("净值缺日、重复、乱序或缺少期初基准")
    numeric(nav, columns)
    if (nav <= 0).any().any():
        raise ValueError("净值必须为正")
    trades = read(paths["trades"], ("leg", "ts_code", "action_date", "exit_date", "ret", "weight"))
    factors = read(paths["factors"], ("leg", "factor", "action_date", "exit_date", "hit", "control"))
    if len(columns) == 1 and "group" not in trades:
        trades["group"] = BOOK
    if ("group" not in trades or not trades.group.isin(columns).all()
            or not ((trades.group == BOOK) | (trades.group == trades.leg)).all()):
        raise ValueError("独立策略与组合记录混用")
    for frame, keys in [(trades, ["group", "action_date", "ts_code"]),
                        (factors, ["leg", "factor", "action_date"])]:
        if (frame.duplicated(keys).any() or not frame.leg.isin(LEGS).all()
                or not frame.action_date.isin(sessions).all() or not frame.exit_date.isin(sessions).all()
                or (frame.action_date >= frame.exit_date).any()):
            raise ValueError("重复记录、错误策略、非交易日或违反 T+1")
        if "signal_date" in frame and (not frame.signal_date.isin(sessions).all()
                                       or (frame.signal_date >= frame.action_date).any()):
            raise ValueError("信号日必须早于行动日")
    numeric(trades, ["ret", "weight"])
    numeric(factors, ["hit", "control"])
    if ((trades.ret < -1).any() or (trades.weight <= 0).any() or (trades.weight > 1).any()
            or (factors[["hit", "control"]] < -1).any().any()):
        raise ValueError("回报或仓位越界")
    trades = trades[trades.action_date.between(start, end)].copy()
    factors = factors[factors.action_date.between(start, end)].copy()
    if set(trades.group) != set(columns):
        raise ValueError("缺少组合或独立账本")
    factors["ret"] = factors.hit - factors.control
    return trades, nav, factors


def windows(start, end, train=36, step=3):
    """以月初为界，前一段未平仓的收益标签不进入训练。"""
    if date(start).day != 1 or date(start) >= date(end) or train < 1 or step < 1:
        raise ValueError("需从月初开始且窗口为正")
    left = pd.Timestamp(start)
    limit = pd.Timestamp(end)
    while True:
        split = left + pd.DateOffset(months=train)
        if split > limit:
            break
        right = split + pd.DateOffset(months=step) - pd.DateOffset(days=1)
        yield tuple(t.strftime("%Y%m%d") for t in (left, split, min(limit, right))) + (right > limit,)
        left += pd.DateOffset(months=step)


def split_rows(rows, start, split, end):
    rows = rows.loc[rows.action_date.between(start, end)]
    before = rows.action_date < split
    train = rows[before & (rows.exit_date < split)]
    test = rows[~before & (rows.exit_date <= end)]
    return train, test, int(before.sum()) - len(train), int((~before).sum()) - len(test)


def stats(rows):
    r = rows.sort_values(["exit_date", "action_date", "leg"], kind="stable").ret
    out = dict(n=len(r), months=rows.action_date.str[:6].nunique())
    if len(r):
        gain, loss = r[r > 0], r[r < 0]
        out.update(mean=r.mean(), median=r.median(), win=(r > 0).mean(), worst=r.min(), best=r.max(),
                   loss_run=max((len(list(g)) for losing, g in groupby(r <= 0) if losing), default=0),
                   payoff=-gain.mean()/loss.mean() if len(loss) and len(gain) else None,
                   without_top3=r.sort_values().iloc[:-3].mean() if len(r) > 3 else None)
    return out


def equity(nav, begin, end):
    """净值保留跨界持仓的逐日损益，起点使用开始前的最后一日。"""
    series = nav.loc[nav.index <= end]
    v = pd.concat([series.loc[series.index < begin].tail(1), series.loc[series.index >= begin]])
    if len(v) < 2:
        return {}
    return dict(multiple=v.iloc[-1] / v.iloc[0], drawdown=1 - (v / v.cummax()).min())


def decay(train, recent, seed):
    """按开仓月整组重抽样，比较最近12个月与此前36个月。"""
    old, new = stats(train), stats(recent)
    result = dict(prior_n=old["n"], recent_n=new["n"], prior_mean=old.get("mean"), recent_mean=new.get("mean"))
    if len(train) and len(recent):
        result["change"] = new["mean"] - old["mean"]
    if min(old["n"], new["n"]) < 30 or min(old["months"], new["months"]) < 6:
        return dict(result, status="样本不足")
    rng = np.random.default_rng(seed)

    def samples(rows):
        grouped = rows.ret.groupby(rows.action_date.str[:6]).agg(["size", "sum"]).to_numpy()
        indices = rng.integers(len(grouped), size=(15000, len(grouped)))
        counts, total = grouped[indices].sum(axis=1).T
        return total / counts

    change = samples(recent) - samples(train)
    low, high, low4, high4 = np.quantile(change, [.025, .975, .05/8, 1-.05/8])
    return dict(result, lower=low, upper=high, lower4=low4, upper4=high4,
                status="走弱" if high4 < 0 else "走强" if low4 > 0 else "方向未确认")


def run(paths, plan):
    trades, nav, factors = load(paths, plan)
    start, end = plan["start"], plan["end"]
    periods = list(windows(start, end))
    if not periods:
        raise ValueError("不足36个月及一个验证期")
    series = [("组合", BOOK, trades[trades.group == BOOK], nav[BOOK])]
    for leg in LEGS:
        series.append(("组合内", leg, trades[(trades.group == BOOK) & (trades.leg == leg)], None))
        if leg in nav:
            series.append(("独立", leg, trades[trades.group == leg], nav[leg]))
        subset = factors[factors.leg == leg]
        if subset.factor.nunique() != 1:
            raise ValueError(f"{leg} 需要唯一、预先登记的因子对照")
        series.append(("同日差额", leg, subset, None))

    folds, totals, changes = [], [], []
    until = pd.Timestamp(end) + pd.DateOffset(days=1)
    prior, recent = [(until - pd.DateOffset(months=m)).strftime("%Y%m%d") for m in (48, 12)]
    for kind, leg, rows, curve in series:
        tag = dict(kind=kind, leg=leg, factor=rows.factor.iloc[0] if kind == "同日差额" else "")
        for left, split, right, partial in periods:
            past, future, purged, pending = split_rows(rows, left, split, right)
            folds.append(dict(**tag, train_start=left, start=split, end=right, partial=partial,
                              train_n=len(past), train_mean=past.ret.mean(), purged=purged, pending=pending,
                              **stats(future), **(equity(curve, split, right) if curve is not None else {})))
        for label, begin in (("全期", start), ("连续验证", periods[0][1])):
            opened = rows[rows.action_date.between(begin, end)]
            totals.append(dict(**tag, period=label, start=begin, end=end, opened=len(opened),
                               **stats(opened[opened.exit_date <= end]),
                               **(equity(curve, begin, end) if curve is not None else {})))
        if prior >= start:
            past, future, _, _ = split_rows(rows, prior, recent, end)
            changes.append(dict(**tag, prior_start=prior, recent_start=recent, end=end,
                                **decay(past, future, plan["seed"])))
        else:
            changes.append(dict(**tag, status="历史不足48个月"))
    return {name: pd.DataFrame(rows) for name, rows in
            [("folds.csv", folds), ("summary.csv", totals), ("decay.csv", changes)]}
