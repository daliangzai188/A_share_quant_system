"""实时行情新不新（2026-12-11起，用户要求：行情线路落后时买入要有真正的兜底，不能只推送）。

QMT内置行情的timetag是这只股票最近一笔行情的时间（收盘后为15:00附近），qmt_inner/engine.py把它转成毫秒
时间戳time；miniQMT直接给time。行情停住或落后时这个时间也停在旧时刻。

- 卖出：14:55到期卖出看持仓的行情时间，过时改走收盘集合竞价（src/daemon/sell_pov.py，2026-12-09起）。
- 买入：按实时价挂买单前看这只票的行情时间，连续竞价时段内超过BUY_STALE_QUOTE_SECONDS秒没更新就不按旧价
  挂单，等行情恢复再补（ACE/M/L开盘补仓、E延迟开仓、D接力；D盘中监控看全市场最新的一只）。
只做判断，不下单、不推送。
"""
from __future__ import annotations

import datetime
from typing import Any, Iterable

from src.utils.time_utils import BEIJING_TZ, now_beijing

BUY_STALE_QUOTE_SECONDS = 30.0
# 连续竞价时段。14:57起是收盘集合竞价，没有逐笔成交，行情时间不再前进，不算落后。
CONTINUOUS_SESSIONS = (
    (datetime.time(9, 30), datetime.time(11, 30)),
    (datetime.time(13, 0), datetime.time(14, 57)),
)


def quote_age_seconds(quote: Any, now: datetime.datetime | None = None) -> float | None:
    """返回实时行情距现在多少秒；拿不到行情时间返回None（不作判断）。"""
    raw = getattr(quote, "raw", None) if quote is not None else None
    if not isinstance(raw, dict):
        return None
    now = now or now_beijing()
    stamp = raw.get("time")
    try:
        value = float(stamp) if stamp not in (None, "") else 0.0
    except (TypeError, ValueError):
        value = 0.0
    if value > 0:
        seconds = value / 1000.0 if value > 1e11 else value
        return now.timestamp() - seconds
    tag = str(raw.get("timetag") or "").strip()
    for fmt in ("%Y%m%d %H:%M:%S", "%Y%m%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            at = datetime.datetime.strptime(tag, fmt).replace(tzinfo=BEIJING_TZ)
        except ValueError:
            continue
        return (now - at).total_seconds()
    return None


def continuous_session_start(now: datetime.datetime) -> datetime.datetime | None:
    """现在所在连续竞价时段的开始时间；不在连续竞价时段（集合竞价、午休、收盘竞价、收盘后）返回None。"""
    for start, end in CONTINUOUS_SESSIONS:
        if start <= now.time() < end:
            return now.replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)
    return None


def _session_age(age: float | None, now: datetime.datetime, limit: float) -> float | None:
    start = continuous_session_start(now)
    if start is None or age is None:
        return None
    # 本时段开始后还没有新成交的票，行情时间还停在集合竞价（09:25）或上午收盘（11:30），按本时段开始时间算，
    # 不把集合竞价、午休当成行情落后。
    age = min(age, (now - start).total_seconds())
    return age if age > limit else None


def buy_quote_stale_seconds(
    quote: Any,
    now: datetime.datetime | None = None,
    limit: float = BUY_STALE_QUOTE_SECONDS,
) -> float | None:
    """连续竞价时段内这只票的行情超过limit秒没更新，返回落后秒数；没过时、不在连续竞价时段、拿不到行情时间返回None。"""
    now = now or now_beijing()
    return _session_age(quote_age_seconds(quote, now), now, limit)


def market_stale_seconds(
    quotes: Iterable[Any],
    now: datetime.datetime | None = None,
    limit: float = BUY_STALE_QUOTE_SECONDS,
) -> float | None:
    """一批行情里最新的那一只也超过limit秒没更新（行情线路落后）时返回它落后的秒数，否则None。"""
    now = now or now_beijing()
    ages = [age for age in (quote_age_seconds(q, now) for q in quotes) if age is not None]
    return _session_age(min(ages), now, limit) if ages else None
