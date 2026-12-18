"""实时行情新不新（2026-12-11起，用户要求：行情线路落后时买入要有真正的兜底，不能只推送）。

QMT内置行情的timetag是这只股票最近一笔行情的时间（收盘后为15:00附近），qmt_inner/engine.py把它转成毫秒
时间戳time；miniQMT直接给time。行情停住或落后时这个时间也停在旧时刻。

- 卖出：14:55到期卖出看持仓的行情时间，过时改走收盘集合竞价（src/daemon/sell_pov.py，2026-12-09起）。
- 买入：按实时价挂买单前看这只票的行情时间，连续竞价时段内超过BUY_STALE_QUOTE_SECONDS秒没更新就不按旧价
  挂单，等行情恢复再补（ACE/M/L开盘补仓；E延迟开仓已随E于2026-12-18删除）。
- 开盘第一片（2026-12-18起，用户要求对齐回测）：09:30开盘头十几秒，QMT里个股行情常常还停在09:25竞价快照
  （12-15、12-18两天开盘补仓的4只票都是），原来直接等到09:35那一片，12-18 L因此没在开盘价附近补齐缺口。
  ACE/M/L开盘补仓改成09:31前每OPEN_QUOTE_RETRY_SECONDS秒重查，拿到连续竞价行情（时效标准不变）就挂单；
  到09:31仍是竞价快照才按行情过时处理（推送、计跳过、等下一片）。
- 开盘第一片阶梯挂单（2026-12-18起，用户同意）：开盘价在09:25竞价时就定了，第一片不等行情更新，09:30:00起
  按开盘价+2% → 开盘价 → 开盘价−2%从高到低各试一次（src/market_rules.open_ladder_prices）。这里只判断开盘价
  能不能用（当日09:25以后的竞价结果）；三档都被拒或没发出，再回到上面的行情重查。
只做判断，不下单、不推送。
"""
from __future__ import annotations

import datetime
import math
from dataclasses import dataclass
from typing import Any, Iterable

from src.utils.time_utils import BEIJING_TZ, now_beijing

BUY_STALE_QUOTE_SECONDS = 30.0
OPEN_QUOTE_WAIT_END = datetime.time(9, 31)
OPEN_QUOTE_RETRY_SECONDS = 2.0
OPEN_QUOTE_MAX_RETRIES = 30  # 2秒×30次=60秒，盖住09:30:10~09:31:00；判断里另有09:31截止，这里只防循环失控
OPEN_AUCTION_START = datetime.time(9, 15)
OPEN_AUCTION_RESULT = datetime.time(9, 25)
# 连续竞价时段。14:57起是收盘集合竞价，没有逐笔成交，行情时间不再前进，不算落后。
CONTINUOUS_SESSIONS = (
    (datetime.time(9, 30), datetime.time(11, 30)),
    (datetime.time(13, 0), datetime.time(14, 57)),
)


@dataclass(frozen=True)
class QuoteBlock:
    detail: str
    age: float | None = None
    retry_soon: bool = False  # True=开盘行情还停在竞价快照，几秒后重查，不算行情过时


def _beijing_time(value: datetime.datetime | None) -> datetime.datetime:
    now = value or now_beijing()
    if now.tzinfo is None:
        return now.replace(tzinfo=BEIJING_TZ)
    return now.astimezone(BEIJING_TZ)


def quote_timestamp(quote: Any) -> datetime.datetime | None:
    """解析券商快照上的有效时间戳，统一成北京时间。"""
    raw = getattr(quote, "raw", None) if quote is not None else None
    if not isinstance(raw, dict):
        return None
    stamp = raw.get("time")
    try:
        value = float(stamp) if stamp not in (None, "") else 0.0
    except (TypeError, ValueError, OverflowError):
        value = 0.0
    if math.isfinite(value) and value > 0:
        seconds = value / 1000.0 if value > 1e11 else value
        try:
            return datetime.datetime.fromtimestamp(seconds, tz=BEIJING_TZ)
        except (OverflowError, OSError, ValueError):
            return None
    tag = str(raw.get("timetag") or "").strip()
    for fmt in ("%Y%m%d %H:%M:%S", "%Y%m%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.datetime.strptime(tag, fmt).replace(tzinfo=BEIJING_TZ)
        except ValueError:
            continue
    return None


def quote_age_seconds(quote: Any, now: datetime.datetime | None = None) -> float | None:
    """返回实时行情距现在多少秒；拿不到行情时间返回None（不作判断）。"""
    stamp = quote_timestamp(quote)
    return (_beijing_time(now) - stamp).total_seconds() if stamp is not None else None


def _quote_block(
    quote: Any,
    now: datetime.datetime,
    *,
    earliest: datetime.time,
    latest: datetime.time | None = None,
    limit: float | None = None,
) -> QuoteBlock | None:
    stamp = quote_timestamp(quote)
    if stamp is None:
        return QuoteBlock("行情缺少有效时间戳")
    age = (now - stamp).total_seconds()
    if age < 0:
        return QuoteBlock("行情时间晚于当前时间")
    if stamp.date() != now.date():
        return QuoteBlock("行情不是当日", age)
    if stamp.time() < earliest or (latest is not None and stamp.time() >= latest):
        return QuoteBlock("行情时间未落在所需的交易阶段", age)
    if limit is not None and age > limit:
        return QuoteBlock(f"行情{age:.0f}秒没更新", age)
    return None


def buy_quote_block(
    quote: Any,
    now: datetime.datetime | None = None,
    limit: float = BUY_STALE_QUOTE_SECONDS,
) -> QuoteBlock | None:
    """按实时价买入前要求当日、时间可信且不超过时效。"""
    current = _beijing_time(now)
    session = continuous_session_start(current)
    if session is None:
        return QuoteBlock("当前不在连续竞价时段")
    return _quote_block(quote, current, earliest=session.time(), limit=limit)


def opening_auction_quote_pending(quote: Any, now: datetime.datetime | None = None) -> bool:
    """开盘头一分钟（09:30:00~09:31:00）这只票的行情还停在当日09:25~09:30的竞价快照：再等几秒重查。

    只认当日09:25以后的竞价结果；没有时间戳、不是当日、早于09:25或已经过了09:31，一律按原来的行情过时处理。
    """
    current = _beijing_time(now)
    session_open = CONTINUOUS_SESSIONS[0][0]
    if not (session_open <= current.time() < OPEN_QUOTE_WAIT_END):
        return False
    stamp = quote_timestamp(quote)
    return (stamp is not None and stamp.date() == current.date()
            and OPEN_AUCTION_RESULT <= stamp.time() < session_open)


def open_ladder_ready(quote: Any, now: datetime.datetime | None = None) -> bool:
    """开盘第一片阶梯挂单可以开始：现在是09:30:00~09:31:00，这只票有当日09:25以后的竞价结果（开盘价已定）。"""
    current = _beijing_time(now)
    if not (CONTINUOUS_SESSIONS[0][0] <= current.time() < OPEN_QUOTE_WAIT_END):
        return False
    return quote is not None and auction_open_quote_block(quote, current) is None


def auction_open_quote_block(quote: Any, now: datetime.datetime | None = None) -> QuoteBlock | None:
    """开盘价是已完成竞价的结果，允许09:26读取当日09:25的确证快照。"""
    return _quote_block(quote, _beijing_time(now), earliest=OPEN_AUCTION_RESULT)


def auction_indication_quote_block(quote: Any, now: datetime.datetime | None = None) -> QuoteBlock | None:
    """竞价容量只用当日开盘竞价期间、时效合格的预撮合行情。"""
    return _quote_block(
        quote, _beijing_time(now), earliest=OPEN_AUCTION_START,
        latest=OPEN_AUCTION_RESULT, limit=BUY_STALE_QUOTE_SECONDS,
    )


def continuous_session_start(now: datetime.datetime) -> datetime.datetime | None:
    """现在所在连续竞价时段的开始时间；不在连续竞价时段（集合竞价、午休、收盘竞价、收盘后）返回None。"""
    for start, end in CONTINUOUS_SESSIONS:
        if start <= now.time() < end:
            return now.replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)
    return None


def market_quote_block(
    quotes: Iterable[Any],
    now: datetime.datetime | None = None,
    limit: float = BUY_STALE_QUOTE_SECONDS,
) -> QuoteBlock | None:
    """以本段连续竞价中最新有效行情判断全市场线路；全部时间不可核实也暂停。"""
    current = _beijing_time(now)
    session = continuous_session_start(current)
    if session is None:
        return QuoteBlock("当前不在连续竞价时段")
    latest = max(
        (stamp for stamp in map(quote_timestamp, quotes) if stamp is not None and session <= stamp <= current),
        default=None,
    )
    if latest is None:
        return QuoteBlock("全市场缺少可核实的本时段行情时间")
    age = (current - latest).total_seconds()
    if age > limit:
        return QuoteBlock(f"全市场最新的行情也{age:.0f}秒没更新", age)
    return None
