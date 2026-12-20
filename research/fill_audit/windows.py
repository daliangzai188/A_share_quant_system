"""报单后成交证据。分钟高低价只能用于事后筛查，不能据此确定报价或拒单原因。"""
from dataclasses import dataclass
import math

from src.market_rules import continuous_buy_ceiling


@dataclass(frozen=True)
class EvidencePolicy:
    """仅在研究回放显式启用。零参数表示完整的补仓证据压力情景。"""
    check_price: bool = True
    through: bool = True
    use_vwap: bool = True
    inner: bool = True


def valid(row):
    if not isinstance(row, (tuple, list)) or len(row) != 6:
        return False
    if not all(type(x) in (int, float) and math.isfinite(x) for x in row):
        return False
    op, high, low, close, shares, amount = row
    return (0 < low <= min(op, close) <= max(op, close) <= high
            and shares >= 0 and amount >= 0 and float(shares).is_integer()
            and (shares == 0) == (amount == 0)
            and (not shares or low - .010001 <= amount / shares <= high + .010001))


def vwap(row):
    if not valid(row) or not row[4]:
        raise ValueError("无有效量额，不能估算成交均价")
    return max(row[2], min(row[1], row[5] / row[4]))


def assess(code, limit, initial, window, policy):
    """返回可用于估算的分钟和疑点。未知时不把触价算作已成交。"""
    if not valid(initial) or not all(valid(row) for row in window):
        return [], "缺少有效分钟"
    if policy.check_price:
        if not initial[4]:
            return [], "报单分钟无量"
        if limit > continuous_buy_ceiling(code, initial[1]) + 1e-7:
            return [], "申报价超出分钟高价推算范围"
    hits = [r for r in window if r[4] and r[2] <= limit + 1e-8]
    if not hits:
        return [], "窗口未触价"
    if policy.through:
        hits = [r for r in hits if r[2] < limit - 1e-8]
        if not hits:
            return [], "仅触及限价"
    return hits, ""


def tail(row, remaining, floor, *, fraction=1., last_window=False, use_vwap=False):
    """尾盘连续竞价的价格与容量估算。第二分钟只取交接前的三分之一。"""
    if not 0 < fraction <= 1 or not math.isfinite(floor) or floor <= 0:
        raise ValueError("无效容量或跌停价格")
    if not valid(row) or not row[4] or row[0] <= floor + .0001:
        return 0, None
    amount = int(row[4] * fraction * (1/3 if last_window else 1))
    avg = row[5] / row[4]
    if abs(avg - row[3]) < .000001 and row[3] in (row[1], row[2]):
        price = row[3]
    else:
        price = vwap(row) if use_vwap else row[0]
    if not amount or price <= floor + .0001:
        return 0, None
    return min(remaining, amount), price
