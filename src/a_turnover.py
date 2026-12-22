"""A 计划的成交额相对收缩判定。只看信号日及之前的日线，不改变选股和停手。"""
from __future__ import annotations

import math
from functools import lru_cache
from pathlib import Path
from statistics import median

import pandas as pd

from src.market_rules import market_segment, normalize_ts_code

WINDOW = 20
MIN_PEERS = 20
NEIGHBORS = 50
GAIN_WEIGHT = 4
RELATIVE_LIMIT = 0.90


def _board(code):
    market = market_segment(code)
    return market if market in ("bj", "star", "chi_next") else "main"


def _info(amounts, factors):
    # 日历缺口不能压缩。前十五日只用于找可比股票，最近十日包含最近五日。
    previous = [x for x in amounts[:-5] if x > 0]
    ten = [x for x in amounts[-10:] if x > 0]
    if len(previous) < 10 or len(ten) < 8 or not all(x > 0 for x in amounts[-5:]):
        return None
    gain = 1.0
    for x in factors:
        gain *= x
    if not math.isfinite(gain) or gain <= 0:
        return None
    return median(previous), gain, median(amounts[-5:]) / median(ten)


def below_peers(own, peers):
    """同板块内按历史成交规模和五日累计收益找近邻，等距按股票代码排序。"""
    if not own or own[2] >= 1.0:
        return False
    ranked = []
    for code, item in peers:
        if item:
            distance = abs(math.log(item[0] / own[0])) + GAIN_WEIGHT * abs(math.log(item[1] / own[1]))
            ranked.append((distance, code, item[2]))
    if len(ranked) < MIN_PEERS:
        return False
    return own[2] < RELATIVE_LIMIT * median(x[2] for x in sorted(ranked)[:NEIGHBORS])


def _bar(path, day):
    fields = ["open", "high", "low", "close", "pre_close", "amount", "vol"]
    frame = pd.read_csv(path, dtype={"ts_code": str, "trade_date": str}, encoding="utf-8-sig",
                        usecols=["trade_date", "ts_code"] + fields)
    if (frame.empty or not frame.trade_date.eq(day).all() or frame.ts_code.isnull().any()
            or not frame.ts_code.is_unique):
        raise ValueError("日线空表、日期不符或代码不唯一 " + day)
    valid = ((frame[fields] > 0).all(axis=1) & (frame[fields] < float("inf")).all(axis=1)
             & (frame.high >= frame.open) & (frame.high >= frame.close)
             & (frame.low <= frame.open) & (frame.low <= frame.close)
             & frame.ts_code.str.endswith((".SH", ".SZ", ".BJ")))
    frame = frame[valid].set_index("ts_code")
    if frame.empty:
        raise ValueError("日线没有有效成交 " + day)
    return frame.amount, frame.close / frame.pre_close


def _signature(folder, dates):
    stamps = []
    for day in dates:
        stat = (folder / (day + ".csv")).stat()
        stamps.append((day, stat.st_mtime_ns, stat.st_size))
    return tuple(stamps)


@lru_cache(maxsize=512)
def _decision(directory, signature, code):
    # 仅缓存判定，不缓存整张日线。核对修复写回后重新计算。
    folder = Path(directory)
    bars = [_bar(folder / (day + ".csv"), day) for day, _, _ in signature]
    if _signature(folder, [d for d, _, _ in signature]) != signature:
        raise ValueError("核算期间日线发生变化")
    if code not in bars[-1][0].index:
        raise ValueError("信号日缺少有效日线 " + code)
    amounts = pd.concat([item[0] for item in bars], axis=1)
    gains = pd.concat([item[1] for item in bars[-5:]], axis=1).reindex(amounts.index)
    av, gv = amounts.values, gains.values
    i = amounts.index.get_loc(code)
    board = _board(code)
    peers = ((other, _info(av[j], gv[j])) for j, other in enumerate(amounts.index)
             if other != code and _board(other) == board)
    return below_peers(_info(av[i], gv[i]), peers)


def a_turnover_limited(raw, open_days, signal_date, action_date, ts_code):
    """有效个股历史或可比样本不足时沿用原预算。日线表缺失或错日交给开仓门禁。"""
    days = sorted(d for d in open_days if d <= action_date)
    if (len(days) < WINDOW + 1 or days[-1] != action_date or days[-2] != signal_date
            or signal_date >= action_date or len(set(days[-WINDOW-1:])) != WINDOW + 1):
        raise ValueError("A 缩量判定需要行动日和相邻信号日之前的完整交易日历")
    folder = raw / "daily"
    return _decision(str(folder), _signature(folder, days[-WINDOW-1:-1]), normalize_ts_code(ts_code))


def replay_turnover(config, raw, open_days):
    """组合回放仅在有 A 计划时调用。参考账、选股和影子账不受影响。"""
    if not config.get("a_turnover_limit_enabled"):
        return None
    days = tuple(open_days)

    def limited(day, plan):
        return a_turnover_limited(Path(raw), days, str(plan["signal_date"]), day, plan["ts_code"])

    return limited
