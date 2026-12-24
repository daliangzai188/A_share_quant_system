"""分钟回放。盘前预算只接收冻结快照与此前已提交的限价和股数，不接收早盘成交。
09:25 独立成交与 09:31 起的连续竞价分开。09:30 行只有明确注明纯竞价才可直接使用。
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from types import SimpleNamespace

from research.fill_audit.windows import EvidencePolicy, assess, vwap
from src import market_rules as rules
from src.market_data_quality import opening_bar, trading_date
from src.daemon import buy_l, buy_m, common
from src.portfolio_ace_m import FRAMEWORK_ACE_M_L, l_budget, m_budget


@dataclass(frozen=True)
class Order:
    day: str
    leg: str
    code: str
    budget: float
    hard: float
    price: float
    qty: int

    @property
    def frozen(self):
        return self.price * self.qty


def minute_key(i):
    return "%02d:%02d" % divmod(570 + i, 60)


def minute_rows(bar, day, code=None):
    if not trading_date(bar["signal"]) < trading_date(day):
        raise ValueError(f"{day} 定量参考日期未早于买入日")
    start = 1 if bar.get("auction") is not None else 0
    rows = [bar["m"][minute_key(i)] for i in range(start, 62)]
    if not math.isfinite(bar["op"]) or bar["op"] <= 0:
        raise ValueError(f"{day} 无效开盘价")
    for o, h, low, close, v, amount in rows:
        if not (all(map(math.isfinite, (o, h, low, close, v, amount))) and
                0 < low <= min(o, close) <= max(o, close) <= h and v >= 0 and amount >= 0
                and float(v).is_integer() and (v == 0) == (amount == 0)
                and (v == 0 or low - .010001 <= amount / v <= h + .010001)):
            raise ValueError(f"{day} 无效分钟数据")
    if bar.get("auction") is not None:
        if code is None:
            raise ValueError("核对独立竞价必须有订单标的")
        rows.insert(0, opening_bar(bar["auction"], day, code, bar["op"]))
    else:
        if bar.get("first_row_phase") != "09:25":
            raise ValueError(f"{day} 缺独立竞价或纯竞价标识，不能用09:30混合成交量")
        o, h, low, close, qty, amount = rows[0]
        if qty == 0:
            if amount != 0:
                raise ValueError("零量竞价不能有成交额")
            rows[0] = [bar["op"]] * 4 + [0, 0]
        elif (abs(o - bar["op"]) > .005 or h != low or not float(qty).is_integer()
              or abs(o * qty - amount) > max(.02, amount * 1e-8)):
            raise ValueError("竞价行有多个价格或数量金额不符")
    return rows


class AuctionReplay:
    """接到 _replay_ace_m_l 的离线成交模型，按固定规模计算股数，再换算为组合权益单位。"""

    def __init__(self, bars, config, nominal, start, end, *, commission_rate, minimum_commission, transfer_rate):
        if nominal <= 0 or not math.isfinite(nominal):
            raise ValueError("折算规模必须为正")
        self.bars, self.cfg, self.nominal = bars, config, nominal
        self.start, self.end = start, end
        self.commission_rate, self.minimum, self.transfer_rate = commission_rate, minimum_commission, transfer_rate
        self.buffer = config.get("cash_buffer_amount", 1000)
        self.orders = []
        self.fills = {}

    # 研究时可切换到保守情景。原始基线始终保留。
    conservative = False
    evidence_policy: EvidencePolicy | None = None

    def active(self, day):
        return self.start <= day <= self.end

    def open_day(self, day, base, cash, *, limits, ace_reserve, prior_ace, prior_l, prior_m,
                 l_target, ml_joint, multiplier, stuck=0.):
        # stuck：过了计划卖出日还没卖掉的旧票，只占资金，不算占名额的旧仓
        self.day, self.scale = day, self.nominal / base
        self.open_cash = cash * self.scale
        self.limits = limits
        self.frozen = 0.
        self.payments = []
        self.context = dict(total_asset=self.nominal, available_cash=self.open_cash,
                            ace_value=prior_ace * self.nominal, ace_unfilled_target=ace_reserve * self.nominal,
                            cash_buffer=self.buffer)
        self.l_args = dict(m_value=(prior_m + stuck) * self.nominal, target_pct=l_target)
        self.m_args = dict(framework=FRAMEWORK_ACE_M_L, ace_active_today=bool(prior_ace or ace_reserve),
                           l_value=(prior_l + stuck) * self.nominal, l_unfilled_target=l_target * self.nominal,
                           streak_mult=multiplier, ml_joint=ml_joint)
        self.l_weight = l_budget(**self.context, **self.l_args)["amount"] / self.nominal
        self.m_weight = m_budget(**self.context, **self.m_args)["amount"] / self.nominal

    def order(self, leg, code, *, base, up, prev_close, prev_amt):
        if not all(math.isfinite(x) and x > 0 for x in (base, up, prev_close, prev_amt)):
            raise ValueError(f"{self.day} {code} 缺少盘前价格或成交额")
        available = max(0., self.open_cash - self.frozen - self.buffer)
        if leg in ("A", "C"):
            room = min(available, prev_amt * self.cfg["total_liquidity_cap_pct"])
            if room + .01 < self.nominal * self.limits["min_pct"]:
                room = 0.
            hard = min(self.nominal * self.limits["hard_pct"], room)
            budget = min(self.nominal * self.limits["target_pct"], room)
            price, total, qty, _, _ = common._ac_auction_order(
                upper_limit=up, pre_close=base, target_qty=common._floor_buy_quantity_by_amount(budget, prev_close),
                auction_cash=hard, reference_price=prev_close, signal_day_amount=prev_amt,
                live_cfg=self.cfg, pov_enabled=True)
            if total == 0:
                budget = 0.
        elif leg in ("M", "L"):
            if leg == "L":
                # A/C 超目标冻结只限制竞价单。可退的冻结额不永久扣减 L 的目标。
                budget = l_budget(**self.context, **self.l_args)["amount"]
            else:
                funds = dict(self.context, available_cash=self.open_cash - self.frozen)
                budget = m_budget(**funds, **self.m_args, l_frozen_pending=self.frozen)["amount"]
            hard = budget
            price, qty, _ = common._ml_auction_order(
                ts_code=code, upper_limit=up, pre_close=base, budget=budget, auction_cash=min(budget, available),
                quantity_fn=buy_l._l_buy_quantity if leg == "L" else buy_m._m_buy_quantity, live_cfg=self.cfg)
        else:
            raise ValueError(leg)
        order = Order(self.day, leg, code, budget, hard, price, qty)
        if not (0 <= order.frozen <= min(available, hard) + 1e-5 and 0 <= price <= up):
            raise ValueError(f"竞价冻结越界 {order}")
        self.frozen += order.frozen
        self.orders.append(order)
        return order

    def fill(self, leg, code):
        bar = self.bars[self.day + "|" + code]
        if not bar["signal"] < self.day:
            raise ValueError("盘前参考日期错误")
        order = self.order(leg, code, **{k: bar[k] for k in ("base", "up", "prev_close", "prev_amt")})
        result = match(order, bar, self.cfg, self.open_cash, self.commission_rate, self.minimum,
                       self.transfer_rate, previous=self.payments, conservative=self.conservative,
                       policy=self.evidence_policy)
        self.payments.extend(result["payments"])
        self.fills[self.day, code] = result
        return result["qty"] / self.scale, result["cost"] / self.scale


def match(order, bar, cfg, opening_cash, rate, minimum, transfer, *, previous=(), conservative=False, policy=None):
    """先定量，再观察下一分钟区间。分钟 OHLC 不能还原盘口和排队。"""
    if policy is not None and (conservative or not isinstance(policy, EvidencePolicy)):
        raise ValueError("新的成交证据情景与旧版保守情景必须分开回放")
    rows = minute_rows(bar, order.day, order.code)
    op, up, code = bar["op"], bar["up"], order.code
    lower = rules.limit_down_price(bar["base"], rules.price_limit_pct(code, trade_date=order.day))
    cap = rules.round_stock_price(op * (1 + cfg["pov_chase_cap"]))
    ac = order.leg in ("A", "C")
    odd = not ac and rules.market_segment(code) in ("bj", "star")
    smallest = 200 if odd and rules.market_segment(code) == "star" else 100
    buffer = cfg.get("cash_buffer_amount", 1000)
    gross = cost = done = 0
    fragments = []
    evidence = []
    payments = []

    def fee(value):
        return max(minimum, value * rate) + value * transfer

    def size(amount, price):
        if ac:
            return common._floor_buy_quantity_by_amount(amount, price)
        fn = buy_l._l_buy_quantity if order.leg == "L" else buy_m._m_buy_quantity
        return fn(code, amount, price)

    def deal(i, n, price, window, confirmed, limit=None):
        nonlocal gross, cost, done
        if not window or not n:
            return
        if i >= 0:
            # 下单所在分钟内的高低价没有先后次序。用后续完整分钟严格穿价做压力验证。
            # 只计符合条件的量，不把碰到限价、没有排队证据的量计入保守情景。
            later = [row for row in window if row[2] < limit - 1e-8]
            evidence.append(dict(slice=i, requested=n, limit=limit, touch_only=not later,
                                 first_open_above=window[0][0] > limit + 1e-8,
                                 first_open=window[0][0], lowest=min(r[2] for r in window)))
            if policy is not None:
                window, reason = assess(code, limit, rows[i + 1], window, policy)
                evidence[-1]["review"] = reason
                if not window:
                    return
                if policy.use_vwap:
                    price = min(limit, vwap(window[0]))
            if conservative:
                window = later
                price = limit  # 不额外假设低价成交
                if not window:
                    return
        count = min(n, int(sum(z[4] for z in window)), int((sum(z[5] for z in window) + 1e-6) / price))
        if count > 0:
            gross += count * price
            pay = count * price * 1.001
            cost += pay + fee(pay)
            payments.append((confirmed, pay + fee(pay)))
            done += count
            fragments.append((i, count, price))

    ceiling = up if ac else rules.round_stock_price(up - .01)
    if order.qty and op <= order.price:
        evidence.append(dict(slice=-1, requested=order.qty, limit=order.price,
                             touch_only=abs(op - order.price) < .0001, first_open_above=False,
                             first_open=op, lowest=op))
    if op <= order.price and not (conservative and abs(op - order.price) < .0001) and not (order.price < ceiling - .001 and abs(op - order.price) < .0001):
        deal(-1, order.qty, op, rows[:1], 0)
    auction = done
    used = 0.

    def quantity(price, flow):
        if ac:
            n = common._calculate_pov_buy_quantity(
                target_amount=order.budget, hard_cap_amount=order.hard, confirmed_actual_amount=gross,
                available_cash=cash-cost, cash_buffer=buffer, slice_budget=flow, order_price=price, lot_size=100)[0]
        else:
            n = size(min(order.budget-gross, flow, cash-cost-buffer), price)
        pay = price * n * 1.001
        if pay + fee(pay) > cash - cost:
            n = min(n, size((cash-cost-minimum) / (1.001 * (1+rate+transfer)), price))
        if not odd:
            n = n // 100 * 100
        return n if n >= smallest else 0

    for i in range(0, 60, 5):
        if gross + .01 >= order.budget:
            break
        # 对另一只股票只扣本片之前已结束的撮合窗口。不能提前读它最终的补仓成本。
        cash = opening_cash - sum(amount for when, amount in previous if when <= i)
        last = rows[i][3]
        cum = sum(z[5] for z in rows[:i+1])
        flow = max(0., cum - used)
        if ac:
            used = cum
        if i and (last > cap + 1e-7 or last >= up - 1e-7):
            continue
        used = cum
        if ac and not i:
            flow = bar["prev_amt"] * cfg["pov_first_slice_share"]
        flow *= cfg["pov_participation"]
        if not i:
            if not rows[1][4]:
                continue
            ref = min(op, cap, ceiling)
            if not ac and rows[0][4] and not quantity(ref, flow):
                if not size(order.budget - gross, ref):
                    break
                continue
            p0 = rows[1][0]
            cage = rules.continuous_buy_ceiling(code, p0)
            steps = rules.open_ladder_prices(op, cfg["pov_chase_cap"], up, lower) if rows[0][4] else []
            accepted = False
            for price in steps:
                n = quantity(price, flow)
                if not n:
                    break
                if price <= cage + 1e-7:
                    # 09:31 行是开市第一分钟。保守情景丢弃可能早于送单的首分钟和含撤单时点的末分钟。
                    active = rows[2:5] if conservative or (policy and policy.inner) else rows[1:6]
                    deal(i, n, min(price, p0), [z for z in active if z[4] > 0 and z[2] <= price + 1e-8],
                         5, limit=price)
                    accepted = True
                    break
            if accepted:
                continue
            last = rows[1][3]
            if not ac:
                used = cum + rows[1][5]
                flow = used * cfg["pov_participation"]
            if last > cap + 1e-7 or last >= up - 1e-7:
                continue
        if ac:
            quote = SimpleNamespace(ask_prices=[last], bid_prices=[], last_price=last, lower_limit=lower,
                                    upper_limit=up, open_price=op)
            price = rules.pov_buy_limit(code, quote, min(up, cap))
        else:
            price = rules.round_stock_price(min(last, cap, ceiling))
        if not price:
            continue
        n = quantity(price, flow)
        if not n:
            if not size(order.budget-gross, price):
                break
            continue
        j = i or 1
        window = [z for z in rows[j+1:j+(3 if ac else 2)] if z[4] > 0 and z[2] <= price + 1e-8]
        if window:
            deal(j, n, min(price, window[0][0]), window, j + (2 if ac else 1), limit=price)
    if gross > order.hard + .001 or cost > opening_cash + .01:
        raise ValueError(f"模拟成交越界 {order}")
    return dict(qty=done, cost=cost, gross=gross, auction=auction, fragments=fragments, payments=payments, evidence=evidence)
