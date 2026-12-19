"""只读重建 M、L 历史候选。每个行动日比较原始输入与截至前一交易日的输入。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from research.causality.names import HistoricalNames
from scripts import run_strategy_l_signal as signal
from src.market_data_quality import market_scope, unique_day


class ListedBars(signal.BarCache):
    """选股历史及市场均值均排除缺上市日或上市前的北交所行情。"""
    def __init__(self, listed):
        super().__init__(keep=65)
        self.listed = listed
        self.excluded = {}

    def day(self, day):
        if day in self._data:
            return super().day(day)
        frame = signal.read_csv(signal.RAW / "daily" / (day + ".csv"), dtype={"ts_code": str})
        unique_day(frame, day)
        clean, removed = market_scope(day, frame.set_index("ts_code").to_dict("index"), self.listed)
        self.excluded[day] = len(removed)
        self._data[day] = clean
        while len(self._data) > self._keep:
            self._data.popitem(last=False)
        return clean


def require_same(label, full, sliced):
    if full != sliced:
        raise ValueError(f"{label} 截断未来数据后变化：{full!r} -> {sliced!r}")


def codes(frame):
    return frame["ts_code"].astype(str).tolist() if not frame.empty else []


def checked_pair(day):
    pair = signal._historical_lhb(day)
    if any(t.empty for t in pair) or not signal._matches_date(day, *pair):
        raise ValueError(f"{day} 龙虎榜或席位数据日期不符")
    return pair


def scan(leg, start, end):
    days = signal.open_days()
    idx = [i for i, day in enumerate(days) if start <= day <= end]
    if not idx or idx[0] < 61:
        raise ValueError("没有行动日或前置交易日不足")
    names = HistoricalNames(signal.RAW)
    picks = {}
    if leg == "M":
        ref = names.m_reference()
    else:
        _, listed = signal.load_names()
        cache = ListedBars(listed)
        hist = {}
        for date in days[idx[0]-61:idx[-1]]:
            board = checked_pair(date)[0]
            hist[date] = set(signal.canonical_board(board)["ts_code"])
    for j, i in enumerate(idx):
        d, buy = days[i-1:i+1]
        if leg == "M":
            # 只计算候选，不调用 _build 读取买入日的开盘结果。
            a = ref._signal_candidates(d, days)[0]
            b = ref._signal_candidates(d, days[:i])[0]
        else:
            pair = checked_pair(d)
            a, da = signal.candidates_for(d, days, cache, names, listed, hist, pair)
            past = {key: hist[key] for key in days[i-61:i-1]}
            b, db = signal.candidates_for(d, days[:i], cache, names, listed, past, pair)
            require_same(d + " L 诊断", da, db)
        require_same(d + leg, codes(a), codes(b))
        if not a.equals(b):
            raise ValueError(f"{d} {leg} 名单相同但字段不一致")
        picks[buy] = codes(b)
        if j % 100 == 0:
            print(leg, buy, j, flush=True)
    return {"leg": leg, "picks": picks, "missing_names": sorted(names.missing),
            "excluded_bj_rows": sum(cache.excluded.values()) if leg == "L" else 0}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("leg", choices=["M", "L"])
    p.add_argument("start")
    p.add_argument("end")
    p.add_argument("output", type=Path)
    args = p.parse_args()
    result = scan(args.leg, args.start, args.end)
    with args.output.open("x", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False)
    print("行动日", len(result["picks"]), "缺少历史名称的股票日", len(result["missing_names"]))


if __name__ == "__main__":
    main()
