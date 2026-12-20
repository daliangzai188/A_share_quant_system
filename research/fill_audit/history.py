"""历史订单的证据清单。不改既有分钟校验器，也不将推算量写回独立竞价。"""
import math
import re
from src.market_data_quality import trading_date, opening_bar
from research.causality.auction import minute_key, minute_rows
from .windows import valid


def inventory(history):
    if not history:
        raise ValueError("缺历史日期和股票")
    rows = []
    for key, bar in sorted(history.items()):
        day, code = key.split("|")
        if not re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", code) or trading_date(bar["signal"]) >= trading_date(day):
            raise ValueError(f"{key} 股票或定量参考日期错误")
        price = bar["op"]
        if not math.isfinite(price) or price <= 0:
            raise ValueError("开盘价错误")
        raw = bar.get("auction")
        minutes = bar["m"]
        bad = [minute_key(i) for i in range(1, 62) if not valid(minutes.get(minute_key(i)))]
        first = minutes.get("09:30")
        size = None
        if raw is not None:
            try:
                size = opening_bar(raw, day, code, price)[4]
                if (size > bar.get("dayvol", math.inf)
                        or raw["yuan"] > bar.get("dayamt", math.inf) + .01):
                    raise ValueError("竞价超过全日")
            except (KeyError, TypeError, ValueError):
                size = None
        if size is not None:
            label = "独立竞价通过"
            if not bad:
                minute_rows(bar, day, code)
        elif not valid(first) or not first[4] or abs(first[0] - price) >= .005:
            label = "缺失或异常"
        elif first[1] != first[2]:
            label = "混合多价不能拆量"
        else:
            label = "仅单价佐证"
        rows.append(dict(日期=day, 代码=code, 证据=label, 已核验竞价股数=size,
                         双项通过=size is not None and not bad, 异常分钟=",".join(bad)))
    return rows
