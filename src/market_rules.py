"""A股涨跌停与固定时点成交规则。

价格涨跌停使用未复权价格；收益复权由 ``src.adjusted_returns`` 单独负责。
本模块默认采用悲观可执行口径：策略若声明“开盘买”，开盘已经涨停就不假设
能够成交；策略若声明“收盘卖”，收盘仍在跌停就不假设能够成交。
"""
from __future__ import annotations

import datetime as _dt
import math
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
import re
from typing import Any, Iterable, Sequence


PRICE_TICK = 0.01


def normalize_trade_date(value: object) -> str:
    return str(value or "").replace("-", "")[:8]


def normalize_code(value: object) -> str:
    return str(value or "").strip().upper()


def market_segment(ts_code: object) -> str:
    code = normalize_code(ts_code)
    prefix = code.split(".")[0]
    if code.endswith(".BJ") or prefix.startswith(("4", "8", "9")):
        return "bj"
    if prefix.startswith(("688", "689")):
        return "star"
    if prefix.startswith(("300", "301")):
        return "chi_next"
    if code.endswith(".SH") and prefix.startswith("6"):
        return "sh_main"
    if code.endswith(".SZ") and prefix.startswith(("000", "001", "002", "003")):
        return "sz_main"
    return "other"


def normalize_ts_code(value: object) -> str:
    """6位代码补交易所后缀：920、4、8开头→.BJ，6、其余9开头→.SH，0、2、3开头→.SZ；已带后缀的原样（大写）返回。

    QMT有时返回 002687，有时返回 002687.SZ。2026-11-15 起守护进程、成交跟踪、执行数据质量、
    交易恢复都调用这里（原来四处各写一份，逻辑相同，原样搬来）。
    2026-12-24 起认得北交所 920 新代码（以前补成 .SH；沪市B股 900 开头不变）。
    """

    text = str(value or "").strip().upper()
    if not text or "." in text:
        return text
    if text.startswith(("920", "4", "8")):
        return f"{text}.BJ"
    if text.startswith(("6", "9")):
        return f"{text}.SH"
    if text.startswith(("0", "2", "3")):
        return f"{text}.SZ"
    return text


# 限价申报股数：科创板单笔不少于200股、超出部分可按1股递增；其他板块按100股（1手）整数倍。
STAR_MIN_ORDER_SHARES = 200
BOARD_LOT_SHARES = 100


def min_order_shares(ts_code: object) -> int:
    """单笔买入最少申报股数：科创板200股，其余100股。"""

    return STAR_MIN_ORDER_SHARES if market_segment(ts_code) == "star" else BOARD_LOT_SHARES


def is_st_name(name: object) -> bool:
    text = str(name or "").upper().replace(" ", "")
    return "ST" in text or "退" in text or "PT" in text


# 面值退市：沪深交易所股票连续 20 个交易日每日收盘价均低于 1 元即终止上市（未复权价）。
# 低价过滤线：2026-12-16 起按面值线 1 元；2026-12-17 用户要求改为 1.2 元（在面值线上留 0.2 元缓冲）。
FACE_VALUE_FLOOR = 1.2


def below_face_value(close: object) -> bool:
    """信号日未复权收盘价低于 1.2 元（FACE_VALUE_FLOOR）。所有策略取消该候选及开仓计划。

    缺价或非正数不在这里判定（返回 False），由各策略原有的行情完整性检查处理。
    """
    try:
        value = float(close)
    except (TypeError, ValueError):
        return False
    return math.isfinite(value) and 0.0 < value < FACE_VALUE_FLOOR


def keep_face_value(frame: Any, columns: Sequence[str] = ("close", "limit_close")) -> Any:
    """候选表版本：去掉信号日收盘价低于 1.2 元的行。缺少收盘价列时报错，不让过滤静默失效。"""
    column = next((c for c in columns if c in frame.columns), None)
    if column is None:
        raise RuntimeError("候选缺少收盘价，无法执行 1.2 元低价过滤")
    return frame[~frame[column].map(below_face_value)].copy()


def is_unreformed_name(name: object) -> bool:
    """识别未股改S标记，普通ST名称不能被误当成S股。"""

    text = str(name or "").upper().replace(" ", "")
    return re.match(r"^S(?=(?:\*?ST)?[\u4e00-\u9fff])", text) is not None


def listing_trade_day_number(
    list_date: object,
    trade_date: object,
    trade_dates: Iterable[str],
) -> int | None:
    """返回上市后的第几个交易日（上市日=1）；资料不足返回 ``None``。"""

    listed = normalize_trade_date(list_date)
    current = normalize_trade_date(trade_date)
    if len(listed) != 8 or len(current) != 8 or current < listed:
        return None
    eligible = [normalize_trade_date(day) for day in trade_dates]
    eligible = [day for day in eligible if listed <= day <= current]
    return len(eligible) or None


def listing_day_number(list_date: str, day: str, days: Sequence[str]) -> int | None:
    """上市后的第几个交易日（上市日=1）；上市日早于 days 起点时返回一个足够大的数。"""

    ld = str(list_date or "")
    if len(ld) != 8 or day < ld:
        return None
    idx = {d: i for i, d in enumerate(days)}
    if day not in idx:
        return None
    first = next((i for i, d in enumerate(days) if d >= ld), None)
    if first is None:
        return None
    if ld < days[0]:
        return 10 ** 6
    return idx[day] - first + 1


def price_limit_pct(
    ts_code: object,
    *,
    name: object = "",
    trade_date: object = "",
    listing_day_number: int | None = None,
) -> float | None:
    """返回当日涨跌停比例；``None`` 表示上市初期当日无价格涨跌幅限制。"""

    segment = market_segment(ts_code)
    day = normalize_trade_date(trade_date)

    if listing_day_number is not None:
        if segment in {"chi_next", "star"} and listing_day_number <= 5:
            return None
        if segment == "bj" and listing_day_number <= 1:
            return None
        if (
            segment in {"sh_main", "sz_main"}
            and day >= "20230410"
            and listing_day_number <= 5
        ):
            return None

    if segment == "bj":
        return 0.30
    if segment == "star":
        return 0.20
    if segment == "chi_next":
        # 创业板注册制涨跌幅规则自2020-08-24起改为20%。
        return 0.20 if not day or day >= "20200824" else 0.10
    if segment in {"sh_main", "sz_main"} and is_unreformed_name(name):
        # 未股改S股仍为5%，不能套用2026年普通风险警示股的10%变更。
        return 0.05
    if is_st_name(name) and segment in {"sh_main", "sz_main"}:
        # 沪深2026年交易规则：主板风险警示股自2026-07-06起改为10%。
        # 无日期的实时调用使用现行口径；历史回放必须传入行动日。
        return 0.10 if not day or day >= "20260706" else 0.05
    if is_st_name(name):
        return 0.05
    return 0.10


def round_stock_price(value: float) -> float:
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def continuous_buy_ceiling(ts_code: str, benchmark: float) -> float:
    """连续竞价买入上限。沪深按分四舍五入，北交所保守向内取分。无有效基准时禁止申报。"""
    base = Decimal(str(benchmark))
    if not base.is_finite() or base <= 0:
        return 0.0
    segment = market_segment(ts_code)
    tick = Decimal(str(PRICE_TICK))
    ceiling = base * (Decimal("1.05") if segment == "bj" else Decimal("1.02"))
    if segment in {"sh_main", "sz_main", "chi_next", "bj"}:
        ceiling = max(ceiling, base + 10 * tick)
    return float(ceiling.quantize(tick, rounding=ROUND_FLOOR if segment == 'bj' else ROUND_HALF_UP))


def pov_buy_limit(ts_code: str, quote: Any, strategy_limit: float) -> float:
    """只在原委托上限超出当前盘口有效范围时回到基准价，避免紧贴动态上边界。"""
    asks = getattr(quote, "ask_prices", None)
    bids = getattr(quote, "bid_prices", None)
    last = float(getattr(quote, "last_price", 0.0) or 0.0)
    lower = float(getattr(quote, "lower_limit", 0.0) or 0.0)
    upper = float(getattr(quote, "upper_limit", 0.0) or 0.0)
    if not all(math.isfinite(x) and x >= 0 for x in (lower, upper, strategy_limit)):
        return 0.0

    def valid(x: float) -> bool:
        return math.isfinite(x) and x > 0 and x >= lower and (upper == 0 or x <= upper)

    opening = float(getattr(quote, "open_price", 0.0) or getattr(quote, "open", 0.0) or 0.0)
    if bool(getattr(quote, "suspended", False)) or not valid(last) or not valid(opening):
        return 0.0
    try:
        ask = float(asks[0] or 0.0) if asks is not None and len(asks) else 0.0
        bid = float(bids[0] or 0.0) if bids is not None and len(bids) else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if (ask and not valid(ask)) or (bid and not valid(bid)) or (ask and bid > ask):
        return 0.0
    reference = ask or bid or last
    ceiling = continuous_buy_ceiling(ts_code, reference)
    # 准备以更低盘口价重新定量时，必须有完整日内价格区间。缺失时不按可疑低价放大股数。
    if strategy_limit > ceiling and not 0 < lower < upper:
        return 0.0
    limit = strategy_limit if strategy_limit <= ceiling else min(ceiling, round_stock_price(reference))
    return limit if valid(limit) else 0.0


def limit_up_price(pre_close: float, limit_pct: float | None) -> float | None:
    if limit_pct is None:
        return None
    rate = Decimal(str(limit_pct))
    value = Decimal(str(pre_close)) * (Decimal("1") + rate)
    # A股30%口径对应北交所；有效报价不得超过30%边界，向内取分。
    rounding = ROUND_FLOOR if rate == Decimal("0.30") else ROUND_HALF_UP
    return float(value.quantize(Decimal("0.01"), rounding=rounding))


def limit_down_price(pre_close: float, limit_pct: float | None) -> float | None:
    if limit_pct is None:
        return None
    rate = Decimal(str(limit_pct))
    value = Decimal(str(pre_close)) * (Decimal("1") - rate)
    rounding = ROUND_CEILING if rate == Decimal("0.30") else ROUND_HALF_UP
    return float(value.quantize(Decimal("0.01"), rounding=rounding))


def fixed_open_buy_executable(
    *,
    pre_close: float,
    open_price: float,
    limit_pct: float | None,
    tolerance: float = 1e-6,
) -> bool:
    """固定开盘买入：开盘已涨停时保守判定为不可成交。"""

    cap = limit_up_price(pre_close, limit_pct)
    if cap is None:
        return True
    return float(open_price) < cap - tolerance


def fixed_close_sell_executable(
    *,
    pre_close: float,
    close_price: float,
    limit_pct: float | None,
    tolerance: float = 1e-6,
) -> bool:
    """固定收盘卖出：收盘仍跌停时保守判定为不可成交并顺延。"""

    floor = limit_down_price(pre_close, limit_pct)
    if floor is None:
        return True
    return float(close_price) > floor + tolerance


def orderable_buy_quantity(
    *,
    ts_code: object,
    available_amount: float,
    execution_price: float,
) -> int:
    """按市场申报单位把目标金额向下取整为可买股数。"""

    amount = float(available_amount)
    price = float(execution_price)
    if amount <= 0 or price <= 0:
        return 0
    raw = int(amount // price)
    segment = market_segment(ts_code)
    if segment == "star":
        return raw if raw >= 200 else 0
    if segment == "bj":
        return raw if raw >= 100 else 0
    return (raw // 100) * 100


# 下单有效时间（2026-12-03，用户定的规则）：一笔委托只在它要参加的那一次撮合之前有效，
# 发不出去、没有回应时可以重试，但过了截止时间，哪怕还有重试次数也取消。截止时间留10秒余量：
#   09:15~09:25 集合竞价（09:25撮合）→ 09:24:50
#   09:30~11:30 上午连续竞价 → 11:29:50
#   13:00~15:00 下午连续竞价和收盘集合竞价（15:00撮合）→ 14:59:50
ORDER_SUBMIT_MARGIN_SECONDS = 10
_ORDER_SUBMIT_WINDOWS = (
    (_dt.time(9, 15), _dt.time(9, 25)),
    (_dt.time(9, 30), _dt.time(11, 30)),
    (_dt.time(13, 0), _dt.time(15, 0)),
)


def order_submit_deadline(now: _dt.datetime) -> _dt.datetime | None:
    """当前时刻（北京时间）这笔委托最晚还能发到什么时候；不在可下单时段返回 None。"""
    clock = now.time().replace(tzinfo=None)
    for start, end in _ORDER_SUBMIT_WINDOWS:
        if start <= clock < end:
            deadline = _dt.datetime.combine(now.date(), end, tzinfo=now.tzinfo) - _dt.timedelta(
                seconds=ORDER_SUBMIT_MARGIN_SECONDS)
            return deadline if now < deadline else None
    return None


def order_cancel_allowed(now: _dt.datetime) -> bool:
    """此刻（北京时间）交易所接不接受撤单：09:20~09:25、09:25~09:30、14:57~15:00 不能撤，其余交易时段可以。
    与 QMT 里引擎的撤单时段一致（qmt_inner/engine.py trading_time(cancel=True)）。"""
    clock = now.time().replace(tzinfo=None)
    return (_dt.time(9, 15) <= clock < _dt.time(9, 20) or _dt.time(9, 30) <= clock < _dt.time(11, 30)
            or _dt.time(13, 0) <= clock < _dt.time(14, 57))


def next_open_buy_pov_slice(now: _dt.datetime) -> _dt.datetime:
    """开盘买入补仓的下一片时点（09:35:10、09:40:10……10:30收口）。09:30:10之前（开盘第一片）一律是09:35:10。"""
    start = now.replace(hour=9, minute=30, second=10, microsecond=0)
    end = now.replace(hour=10, minute=30, second=0, microsecond=0)
    interval = 300
    slot = int(max((now - start).total_seconds(), 0.0)) // interval + 1
    return min(end, start + _dt.timedelta(seconds=slot * interval))


def open_buy_pov_submit_deadline(now: _dt.datetime) -> str:
    """冻结正在计算的开盘买入片截止，慢查询或重试不能把旧价格带进下一片。"""
    return next_open_buy_pov_slice(now).strftime("%H:%M:%S")


def open_ladder_prices(open_price: float, chase: float, upper: float = 0.0, lower: float = 0.0) -> list[float]:
    """开盘第一片阶梯挂价（2026-12-18起，用户同意）：开盘价×(1+追价上限) → 开盘价 → 开盘价×(1−追价上限)。

    交易所价格笼子只限制买价不能高于卖一价的102%（主板、创业板也可以是卖一价+0.1元），不限制挂低：
    股价在开盘价以上时第一档就挂得上（现价在上限内立刻成交，高于上限就挂着等回落）；跌破开盘价时第一档
    被拒，第二档开盘价、第三档再低2%接着试。从高到低、去掉取整后相同的档；不超过涨停价−0.01（同回测
    “涨停买不进”），不低于跌停价。开盘价无效或开盘就涨停时返回空表。
    """
    try:
        o, up, lo, rate = float(open_price or 0.0), float(upper or 0.0), float(lower or 0.0), float(chase or 0.0)
    except (TypeError, ValueError, OverflowError):
        return []
    if not all(math.isfinite(x) for x in (o, up, lo, rate)) or o <= 0 or rate < 0:
        return []
    if up > 0 and o >= up - 1e-6:
        return []
    top = round_stock_price(up - PRICE_TICK) if up > 0 else math.inf
    prices: list[float] = []
    for raw in (o * (1 + rate), o, o * (1 - rate)):
        price = min(round_stock_price(raw), top)
        if price <= 0 or (lo > 0 and price < lo - 1e-9) or (prices and abs(price - prices[-1]) < 1e-9):
            continue
        prices.append(price)
    return prices
