"""停牌锁住的旧仓不再占名额（2026-12-25 用户确认）。实盘下单、出计划、播报、对账和组合回放都用这里的同一个判断。

买入后停过牌、过了计划卖出日还没卖掉的票，从下一个交易日起不再占本策略“同时只持一只”的名额，也不挡 M；
复牌后连续跌停、仍卖不掉的也算。它的市值照旧计入账户合计 99.5%，同一只股票不再买入，每个交易日照常尝试卖出。
没停过牌、只是跌停卖不掉的，照旧占名额。影子账、停手判定和 C/L 固定基准账本不用这条规则。
"""
from __future__ import annotations

import datetime
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Mapping

MIN_DAILY_ROWS = 1000   # 少于这么多只股票的日线文件不完整，不能拿来判断停牌


def _date8(value: Any) -> str:
    text = str(value or "").strip().split(".")[0].replace("-", "")[:8]
    try:
        datetime.datetime.strptime(text, "%Y%m%d")
    except ValueError:
        return ""
    return text if len(text) == 8 else ""


class DailySuspensions:
    """按逐日行情判断停牌：当天有完整的全市场日线，这只股票却没有成交，就是全天停牌。

    调用 ``(代码, 买入日, 当天)``：买入日之后、当天之前有没有停过牌。日线缺失或不完整的日子不能确认，不算停牌（照旧占名额）。
    """

    def __init__(self, raw_dir: Path | str, *, cached_days: int = 64) -> None:
        self.daily = Path(raw_dir) / "daily"
        self.cached_days = int(cached_days)
        self._traded: OrderedDict = OrderedDict()

    def _traded_codes(self, day: str) -> frozenset | None:
        path = self.daily / (day + ".csv")
        try:
            stat = path.stat()
        except OSError:
            return None
        key = (day, stat.st_mtime_ns, stat.st_size)
        if key not in self._traded:
            import pandas as pd

            try:
                frame = pd.read_csv(path, usecols=["ts_code", "vol"], dtype={"ts_code": str}, encoding="utf-8-sig")
            except (OSError, ValueError):
                return None
            volume = pd.to_numeric(frame["vol"], errors="coerce")
            complete = len(frame) >= MIN_DAILY_ROWS and bool(volume.notna().all())
            self._traded[key] = frozenset(frame.loc[volume > 0, "ts_code"]) if complete else None
            while len(self._traded) > self.cached_days:
                self._traded.popitem(last=False)
        return self._traded[key]

    def __call__(self, code: str, bought: str, day: str) -> bool:
        start, end = _date8(bought), _date8(day)
        if not start or not end or "." not in str(code):
            return False
        current = datetime.datetime.strptime(start, "%Y%m%d") + datetime.timedelta(days=1)
        while current.strftime("%Y%m%d") < end:
            traded = self._traded_codes(current.strftime("%Y%m%d"))
            if traded is not None and str(code) not in traded:
                return True
            current += datetime.timedelta(days=1)
        return False


def slot_end(plan: Mapping[str, Any], occupied_until: str, dates, suspended: Callable[[str, str, str], bool]) -> str:
    """逐笔对账的单账户回放用：这笔计划最后一个占名额的交易日。停牌锁住时提前放开，否则就是原来的占用结束日。

    plan 需要 action_date、ts_code、hold_offset（信号日后第几个交易日卖出）；dates 是升序交易日。
    """

    bought = _date8(plan.get("action_date"))
    try:
        planned = dates[dates.index(bought) + int(plan["hold_offset"]) - 1]
    except (KeyError, ValueError, TypeError, IndexError):
        return occupied_until
    last = planned
    for day in dates:
        if planned < day <= occupied_until:
            if suspended(str(plan.get("ts_code") or ""), bought, day):
                return last
            last = day
    return occupied_until


def slot_released(position: Mapping[str, Any], day: Any, suspended: Callable[[str, str, str], bool] | None) -> bool:
    """day 这个交易日，该仓位是否已经不占策略名额。

    日期缺失或格式不对、只能人工处理的仓位、没有停牌数据时，一律照旧占名额（fail-closed）。
    """

    if suspended is None or position.get("manual_exit_only") or position.get("auto_exit_disabled"):
        return False
    bought, planned, today = (_date8(v) for v in (position.get("buy_date"), position.get("planned_exit_date"), day))
    if not bought or not planned or not today or not bought < planned < today:
        return False
    return bool(suspended(str(position.get("ts_code") or ""), bought, today))
