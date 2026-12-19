"""仅历史研究使用。读交易日原始快照或已公告生效的更名记录，绝不读取当前简称。"""
from __future__ import annotations

from collections import defaultdict
import csv
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from src.strategy_m import M_SORT_RET5
from src.strategy_m_reference import MReference


def _date(value):
    if len(value) != 8 or not value.isdecimal():
        raise ValueError(f"日期错误 {value!r}")
    datetime.strptime(value, "%Y%m%d")
    return value


class HistoricalNames:
    def __init__(self, raw: Path):
        self.raw = Path(raw)
        self.missing = set()
        self.intervals = defaultdict(list)
        with (self.raw / "namechange/namechange_all.csv").open(encoding="utf-8-sig") as stream:
            for row in csv.DictReader(stream):
                if not row["ann_date"] or not row["start_date"] or not row["name"].strip():
                    continue
                start, announced = _date(row["start_date"]), _date(row["ann_date"])
                end = _date(row["end_date"]) if row["end_date"] else "99999999"
                if end < start:
                    raise ValueError(f"{row['ts_code']} 更名日期倒置")
                self.intervals[row["ts_code"]].append((start, announced, end, row["name"].strip()))
        for events in self.intervals.values():
            events.sort(reverse=True)
        self.snapshot = lru_cache(3)(self._snapshot)

    def _snapshot(self, day):
        path = self.raw / "stock_names" / (_date(day) + ".csv")
        if not path.exists():
            return {}
        names = {}
        with path.open(encoding="utf-8-sig") as stream:
            for row in csv.DictReader(stream):
                code = row["ts_code"]
                if row.get("trade_date", day) != day or code in names:
                    raise ValueError(f"{path} 快照日期或代码重复异常")
                names[code] = row["name"].strip()
        return names

    def name_on(self, code: str, day: str) -> str | None:
        snap = self.snapshot(day).get(code)
        if snap:
            return snap
        for start, announced, end, name in self.intervals.get(code, ()):
            if start <= day <= end and announced <= day:
                return name
        self.missing.add((code, day))
        return None

    def require(self, code, day):
        name = self.name_on(code, day)
        if not name:
            raise ValueError(f"{day} {code} 缺少历史简称，不能计算成交")
        return name

    def m_reference(self, sort_by=M_SORT_RET5):
        return MReference(self.raw, sort_by=sort_by, historical_name_on=self.name_on)
