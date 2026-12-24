"""ACE+M 按现行规则和仓位的单账户回放（只读，给三级警告的“整体组合”“M”判定用）。

逻辑与2026-11-12上线依据的研究回放（``~/A_System_复核/2026-11-11_M大法研究/scripts/m14_verify.py``
的 ``simulate``）结构一致；2026-12-25 起单票封顶 70%、停牌锁住的旧仓不再占名额，仓位口径随之改变：

- 每个行动日先把卖出日已过的持仓按卖出所得入账；当日可用基数=现金+在持仓位成本；
- ACE：当天A>C的第一条计划；方案甲允许时目标70%，停手日按 ``ace_halted_weight``
  （现行20%；“只用ACE”即甲v1为0，停手日不开），且不超过99.5%−M占用；账户里已有占名额的ACE仓位
  （含计划成立但买不进、仍按规则占位的）时不开新的；
- M：账户里没有M时，按候选单排名买第一只开盘买得进的，跳过ACE持有的股票；
  ACE当天有计划或已有占名额的ACE持仓时最多17.5%，否则70%（都不超过99.5%−已占用）；
- 停牌锁住的旧仓（见 src/suspended_holding.py，调用时传入 ``suspended``）只占资金、不占名额；不传就照旧占名额；
- 买卖：数量按交易所整手规则向下取整，佣金万三最低5元、过户费十万分之一、印花税按卖出日。
权益按成本记账（卖出日入账），不按每日市值估值。
"""
from __future__ import annotations

import math
from collections import OrderedDict
from functools import lru_cache
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import pandas as pd

from src.market_rules import (
    fixed_close_sell_executable,
    fixed_open_buy_executable,
    listing_day_number,
    market_segment,
    normalize_code,
    orderable_buy_quantity,
    price_limit_pct,
)
from src.trading_fees import stamp_tax_rate_for_date
from src.suspended_holding import slot_released
from src.portfolio_ace_m import (  # 仓位只在这一处定义
    C_RISK_LIMIT_PCT,
    a_turnover_budget,
    CL_LEGS,
    ACE_STATIC_LEGS,
    ACE_FULL_TARGET_PCT,
    ACE_REDUCED_TARGET_PCT,
    GATE_FULL,
    GATE_REDUCED,
    M_PCT_BESIDE_ACE,
    M_PCT_BESIDE_ACE_L_FRAMEWORK,
    M_PCT_WHEN_ACE_IDLE,
    TOTAL_POSITION_CAP_PCT,
    ace_limits,
    al_joint_plan,
    CL_HISTORY,
    CL_REFERENCE_VERSION,
    ML_M_TARGET_PCT,
    REFERENCE_POSITION_PCT,
    cl_joint_plan,
    cl_preference,
    cl_preference_from_plan,
    ml_joint_plan,
    l_target_pct,
    loss_streak_multiplier,
)

ACE_FULL_WEIGHT = ACE_FULL_TARGET_PCT
ACE_HALTED_WEIGHT = ACE_REDUCED_TARGET_PCT
M_IDLE_WEIGHT = M_PCT_WHEN_ACE_IDLE
M_BESIDE_ACE_WEIGHT = M_PCT_BESIDE_ACE
TOTAL_WEIGHT_CAP = TOTAL_POSITION_CAP_PCT
M_SLIPPAGE = 0.001
ACE_LEGS = ACE_STATIC_LEGS  # 只回放收盘计划的 A、C 两条腿


def _truthy(value: Any) -> bool:
    return str(value).strip().lower() in ("true", "1", "1.0")


@dataclass(frozen=True)
class UnsettledReplayOutcome:
    """未能结算的回放结果。已知买入价才确认买入，继续占仓且不计已实现收益。"""

    status: str
    entry_price: float | None = None


def replay_outcome_as_of(outcome: Any, buy_date: str, cutoff: str):
    """兼容既有三元组/None结果，并在回放截止日之后隐藏卖出结果。"""

    if outcome is None or isinstance(outcome, UnsettledReplayOutcome):
        return outcome
    exit_date, entry, stock_return = outcome
    exit_date, entry = str(exit_date), float(entry)
    if exit_date <= buy_date:
        return UnsettledReplayOutcome("RETURN_DATA_MISSING", entry)
    if exit_date > cutoff:
        return UnsettledReplayOutcome("SELL_UNRESOLVED", entry)
    return exit_date, entry, float(stock_return)


def _buy_terms(outcome: Any) -> tuple[float, float | None, str]:
    if isinstance(outcome, UnsettledReplayOutcome):
        assert outcome.entry_price is not None
        return outcome.entry_price, None, ""
    exit_date, entry, stock_return = outcome
    return entry, stock_return, exit_date


def _planned_exits(days: Sequence[str]) -> Callable[[str, int], str]:
    """返回（买入日, 持有几个交易日）→ 计划卖出日；天数缺失或超出回放区间返回空串（照旧占名额）。"""

    day_list = [str(day) for day in days]
    position = {day: i for i, day in enumerate(day_list)}

    def planned(buy_date: str, sessions: int) -> str:
        i = position[buy_date] + sessions
        return day_list[i] if sessions > 0 and i < len(day_list) else ""

    return planned


def _ace_sessions(plan: Mapping[str, Any]) -> int:
    """A/C 计划从买入日到计划卖出日的交易日数（信号日起第 hold_offset 天收盘卖）。缺字段返回 0，旧仓照旧占名额。"""

    try:
        return max(int(plan.get("hold_offset") or 0) - 1, 0)
    except (TypeError, ValueError):
        return 0


def ace_plans_by_day(legs: Mapping[str, pd.DataFrame], order: Sequence[str] = ACE_LEGS) -> dict[str, list[dict]]:
    """影子账各腿计划按行动日归并，同一天按A>C排列（与研究回放同序）。"""

    by_day: dict[str, list[dict]] = {}
    for leg in order:
        if leg not in ACE_LEGS:
            raise ValueError(f"未知 ACE 策略腿：{leg}")
        frame = legs.get(leg)
        if frame is None or frame.empty or "action_date" not in frame.columns:
            continue
        for record in frame.to_dict("records"):
            by_day.setdefault(str(record["action_date"]), []).append(record)
    return by_day


def _daily_ace_plans(ace_plans: Mapping[str, Sequence[Mapping[str, Any]]], day: str) -> list[Mapping[str, Any]]:
    """拒绝旧缓存混入已退役策略，避免占用资金或改变同日 M/L 的定仓。"""
    plans = list(ace_plans.get(day, []) or [])
    for plan in plans:
        leg = plan.get("strategy_leg")
        if leg not in ACE_LEGS:
            raise ValueError(f"{day} 存在非在役 ACE 计划：{leg}")
    return plans


def replay_ace_m(
    days: Sequence[str],
    ace_plans: Mapping[str, Sequence[Mapping[str, Any]]],
    ace_allowed: Mapping[str, bool],
    m_candidates: Mapping[str, Sequence[str]],
    m_outcome: Callable[[str, str], Any],
    *,
    use_m: bool = True,
    ace_halted_weight: float = ACE_HALTED_WEIGHT,
    suspended: Callable[[str, str, str], bool] | None = None,
    cash0: float = 500000.0,
    commission_rate: float = 0.0003,
    minimum_commission: float = 5.0,
    transfer_rate: float = 0.00001,
    stamp_schedule: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[pd.Series, pd.DataFrame]:
    """逐个行动日回放，返回（按成本记账的权益序列，逐笔交易）。

    m_outcome(代码, 买入日) 可返回完整买卖三元组、不可买入的 None 或未结算结果。
    已买但未结算按成本占用现金和仓位，直到截止日仍不计入逐笔已实现结果。
    suspended(代码, 买入日, 当天)：买入后停过牌没有（src.suspended_holding.DailySuspensions），用来让停牌锁住的旧仓不占名额。
    """

    def commission(gross: float) -> float:
        return max(minimum_commission, gross * commission_rate)

    cash = float(cash0)
    positions: list[dict[str, Any]] = []
    trades: list[dict[str, Any]] = []
    equity: list[float] = []
    last_day = str(days[-1]) if len(days) else ""
    planned_exit = _planned_exits(days)
    for day in days:
        day = str(day)
        still = []
        for position in positions:
            if day > position["until"] and position["proceeds"] is not None:
                cash += position["proceeds"]
            else:
                still.append(position)
        positions = still
        base = cash + sum(p["cost"] for p in positions)

        def used(*families: str) -> float:
            return sum(p["cost"] for p in positions if p["family"] in families) / base if base > 0 else 0.0

        def holds(family: str) -> bool:
            return any(p["family"] == family and not slot_released(p, day, suspended) for p in positions)

        def buy(family: str, leg: str, code: str, entry: float, stock_return: float | None, exit_date: str,
                weight: float, planned: str) -> bool:
            nonlocal cash
            quantity = orderable_buy_quantity(ts_code=code, available_amount=min(base * weight, cash),
                                              execution_price=entry)
            step = 1 if market_segment(code) in ("star", "bj") else 100
            while quantity > 0 and (quantity * entry + commission(quantity * entry)
                                    + quantity * entry * transfer_rate > cash + 1e-9):
                quantity -= step
            if quantity <= 0:
                return False
            gross = quantity * entry
            cost = gross + commission(gross) + gross * transfer_rate
            cash -= cost
            if stock_return is None:
                positions.append({"family": family, "code": code, "until": last_day, "cost": cost,
                                  "proceeds": None, "ts_code": code, "buy_date": day, "planned_exit_date": planned})
                return True
            sell = gross * (1 + stock_return)
            proceeds = (sell - commission(sell) - sell * transfer_rate
                        - sell * stamp_tax_rate_for_date(exit_date, stamp_schedule))
            positions.append({"family": family, "code": code, "until": exit_date, "cost": cost,
                              "proceeds": proceeds, "ts_code": code, "buy_date": day, "planned_exit_date": planned})
            trades.append({"action_date": day, "exit_date": exit_date, "family": family, "leg": leg,
                           "ts_code": code, "ret": proceeds / cost - 1, "weight": cost / base})
            return True

        ace_today = False
        plans = _daily_ace_plans(ace_plans, day)
        if plans:
            weight = ACE_FULL_WEIGHT if ace_allowed.get(day, True) else float(ace_halted_weight)
            if weight > 0:
                ace_today = True
                first = plans[0]
                stuck = {p["code"] for p in positions if slot_released(p, day, suspended)}
                if (not holds("ACE") and str(first.get("ts_code") or "") not in stuck
                        and _truthy(first.get("position_opened"))):
                    planned = planned_exit(day, _ace_sessions(first))
                    if _truthy(first.get("outcome_observable")) and str(first.get("status")) == "OK":
                        buy("ACE", str(first.get("strategy_leg", "")), str(first["ts_code"]),
                            float(first["entry_price"]), float(first["stock_return_before_fees"]),
                            str(first["exit_date"]), min(weight, TOTAL_WEIGHT_CAP - used("ACE", "M")), planned)
                    else:
                        until = str(first.get("position_open_until") or "") or last_day
                        positions.append({"family": "ACE", "code": "", "until": until, "cost": 0.0,
                                          "proceeds": 0.0, "ts_code": str(first.get("ts_code") or ""),
                                          "buy_date": day, "planned_exit_date": planned})
        if use_m and not holds("M") and m_candidates.get(day):
            held = {p["code"] for p in positions if p["family"] == "ACE" or slot_released(p, day, suspended)}
            if not ace_today and not holds("ACE"):
                weight = min(M_IDLE_WEIGHT, TOTAL_WEIGHT_CAP - used("ACE", "M"))
            else:
                weight = min(M_BESIDE_ACE_WEIGHT, TOTAL_WEIGHT_CAP - used("ACE", "M"))
            if weight > 0.001:
                for code in m_candidates[day]:
                    if code in held:
                        continue
                    outcome = replay_outcome_as_of(m_outcome(code, day), day, last_day)
                    if outcome is None:
                        continue
                    if isinstance(outcome, UnsettledReplayOutcome) and outcome.entry_price is None:
                        break  # 首选是否能买未知，不能记录成开盘买不进并递补。
                    if buy("M", "M", code, *_buy_terms(outcome), weight, planned_exit(day, 1)):
                        break
        equity.append(cash + sum(p["cost"] for p in positions))
    return pd.Series(equity, index=[str(d) for d in days], dtype=float), pd.DataFrame(
        trades, columns=["action_date", "exit_date", "family", "leg", "ts_code", "ret", "weight"])


class RawPrices:
    """按交易日读取原始日线和复权因子（只读，带缓存），用于 M、L 回放。"""

    def __init__(self, raw_dir: Path | str, *, cached_days: int = 32) -> None:
        self.raw = Path(raw_dir)
        self._cached_days = int(cached_days)
        self._bars = OrderedDict()
        self._adj = OrderedDict()

    def _load(self, cache: OrderedDict, path: Path, columns: list[str]) -> dict[str, dict]:
        key = str(path)
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
        rows: dict[str, dict] = {}
        if path.exists():
            frame = pd.read_csv(path, dtype={"ts_code": str}, encoding="utf-8-sig")
            missing = [c for c in columns if c not in frame.columns]
            if missing:
                raise ValueError("%s 缺少列 %s" % (path, ",".join(missing)))
            for record in frame[columns].to_dict("records"):
                rows[str(record["ts_code"])] = record
        cache[key] = rows
        while len(cache) > self._cached_days:
            cache.popitem(last=False)
        return rows

    def has_daily_file(self, day: str) -> bool:
        return (self.raw / "daily" / ("%s.csv" % day)).is_file()

    def bar(self, day: str, code: str) -> dict | None:
        rows = self._load(self._bars, self.raw / "daily" / ("%s.csv" % day),
                          ["ts_code", "open", "close", "pre_close", "vol"])
        return rows.get(code)

    def adj(self, day: str, code: str) -> float | None:
        rows = self._load(self._adj, self.raw / "adj_factor" / ("%s.csv" % day), ["ts_code", "adj_factor"])
        record = rows.get(code)
        if not record:
            return None
        value = _finite_number(record.get("adj_factor"))
        return value if value is not None and value > 0 else None


_MISSING_BAR = object()


def _finite_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _trade_bar(prices: RawPrices, day: str, code: str, price_field: str):
    """当日有行情文件但个股无成交视为停牌；整日行情缺失或必用字段非法则未知。"""

    bar = prices.bar(day, code)
    if not bar:
        has_daily_file = getattr(prices, "has_daily_file", None)
        return _MISSING_BAR if has_daily_file is not None and not has_daily_file(day) else None
    volume = _finite_number(bar.get("vol"))
    if volume == 0:
        return None
    if volume is None or volume < 0:
        return _MISSING_BAR
    for key in (price_field, "pre_close"):
        value = _finite_number(bar.get(key))
        if value is None or value <= 0:
            return _MISSING_BAR
    return bar


def make_m_outcome(prices: RawPrices, days: Sequence[str], *, slippage: float = M_SLIPPAGE) -> Callable[[str, str], Any]:
    """M 买入日开盘买，之后第一个可卖出的收盘卖。已买未卖和数据未知分别记录。"""

    day_list = [str(day) for day in days]
    position = {day: i for i, day in enumerate(day_list)}

    def outcome(code: str, buy_date: str):
        buy_date = str(buy_date)
        if buy_date not in position:
            return UnsettledReplayOutcome("ENTRY_DATA_MISSING")
        bar = _trade_bar(prices, buy_date, code, "open")
        if bar is _MISSING_BAR:
            return UnsettledReplayOutcome("ENTRY_DATA_MISSING")
        if bar is None:
            return None
        pct = price_limit_pct(code, trade_date=buy_date)
        opening_price = float(bar["open"])
        if not fixed_open_buy_executable(pre_close=round(float(bar["pre_close"]), 2),
                                         open_price=round(opening_price, 2), limit_pct=pct):
            return None
        entry = opening_price * (1 + slippage)
        adj_buy = prices.adj(buy_date, code)
        if adj_buy is None:
            return UnsettledReplayOutcome("RETURN_DATA_MISSING", entry)
        for day in day_list[position[buy_date] + 1:]:
            later = _trade_bar(prices, day, code, "close")
            if later is _MISSING_BAR:
                return UnsettledReplayOutcome("RETURN_DATA_MISSING", entry)
            if later is None:
                continue
            if fixed_close_sell_executable(pre_close=round(float(later["pre_close"]), 2),
                                           close_price=round(float(later["close"]), 2),
                                           limit_pct=price_limit_pct(code, trade_date=day)):
                adj_exit = prices.adj(day, code)
                if adj_exit is None:
                    return UnsettledReplayOutcome("RETURN_DATA_MISSING", entry)
                stock_return = (float(later["close"]) * adj_exit * (1 - slippage)
                                / (opening_price * adj_buy * (1 + slippage)) - 1)
                return day, entry, stock_return
        return UnsettledReplayOutcome("SELL_UNRESOLVED", entry)

    return outcome


def m_candidate_codes(reference: Callable[[str], Mapping[str, Any]], days: Iterable[str]) -> tuple[dict, dict]:
    """每个买入日的M候选代码（按排名）；返回（候选，算不出来的日子及原因）。"""

    candidates: dict[str, list[str]] = {}
    errors: dict[str, str] = {}
    for day in days:
        result = reference(str(day))
        if str(result.get("status", "")) != "OK":
            errors[str(day)] = str(result.get("error", ""))
            continue
        codes = [str(c["ts_code"]) for c in result.get("candidates") or []]
        if codes:
            candidates[str(day)] = codes
    return candidates, errors


# ══════════════════════════════════════════════════════════════════════════════
# ACE + M + L 新框架回放（2026-11-26；给新框架下的三级警告、日报、复核用；现行 replay_ace_m 不变）
# 与研究（~/A_System_复核/2026-11-26_策略L评估/step11_core.py 的 run，最终推荐参数）逐项一致：
#   每日先把卖出日已过的持仓入账（并按入账先后记已平仓收益，供连亏降仓判断）；
#   连亏降仓：最近连续 2 笔已平仓都亏损时，当天 ACE/L/M 新开仓仓位都 ×0.3；
#   ACE：同 replay_ace_m（70%/停手 20%），不超过 99.5% − M − L；
#   L（在 M 之前）：取当日第一名，买不到或与持仓同票则当天不买；自身停手时基础目标 25%；
#       自身正常时，甲停手 60%，甲正常联开 59.7% 或非联开 25%；不超过 99.5% − ACE − M；
#   M：只在 ACE 当天无计划且无持仓时买，min(70%, 99.5% − L)；跳过 ACE、L 持有的股票；
#   停牌锁住的旧仓：不占本策略名额、不挡 M，成本照旧计入合计 99.5%（2026-12-25，调用时传入 suspended；不传就照旧占名额）。
#   第一遍（book=None）只生成 C/L 固定基准账本，仓位和占名额都按 2026-12-25 之前的口径，不随本次改动变化。
# ══════════════════════════════════════════════════════════════════════════════
L_SLIPPAGE = 0.001


def make_l_outcome(prices: "RawPrices", days: Sequence[str], *, name_on: Callable[[str, str], str],
                   list_dates: Mapping[str, str], slippage: float = L_SLIPPAGE) -> Callable[[str, str], Any]:
    """L 买入日开盘买（停牌、ST、上市前 5 个交易日、开盘涨停都买不进），之后第一个有成交且收盘高于跌停价的交易日收盘卖。"""

    from src.market_rules import is_st_name

    day_list = [str(d) for d in days]
    position = {d: i for i, d in enumerate(day_list)}

    def pct(code: str, day: str) -> float | None:
        return price_limit_pct(code, name=name_on(code, day), trade_date=day,
                               listing_day_number=listing_day_number(list_dates.get(code, ""), day, day_list))

    def outcome(code: str, buy_date: str):
        buy_date = str(buy_date)
        if buy_date not in position:
            return UnsettledReplayOutcome("ENTRY_DATA_MISSING")
        name = name_on(code, buy_date)
        ld = listing_day_number(list_dates.get(code, ""), buy_date, day_list)
        if is_st_name(name) or (ld is not None and ld <= 5):
            return None
        if ld is None:
            return UnsettledReplayOutcome("ENTRY_DATA_MISSING")
        bar = _trade_bar(prices, buy_date, code, "open")
        if bar is _MISSING_BAR:
            return UnsettledReplayOutcome("ENTRY_DATA_MISSING")
        if bar is None:
            return None
        opening_price = round(float(bar["open"]), 2)
        if not fixed_open_buy_executable(pre_close=round(float(bar["pre_close"]), 2),
                                         open_price=opening_price, limit_pct=pct(code, buy_date)):
            return None
        entry = opening_price * (1 + slippage)
        adj_buy = prices.adj(buy_date, code)
        if adj_buy is None:
            return UnsettledReplayOutcome("RETURN_DATA_MISSING", entry)
        for day in day_list[position[buy_date] + 1:]:
            later = _trade_bar(prices, day, code, "close")
            if later is _MISSING_BAR:
                return UnsettledReplayOutcome("RETURN_DATA_MISSING", entry)
            if later is None:
                continue
            close = round(float(later["close"]), 2)
            if fixed_close_sell_executable(pre_close=round(float(later["pre_close"]), 2),
                                           close_price=close, limit_pct=pct(code, day)):
                adj_exit = prices.adj(day, code)
                if adj_exit is None:
                    return UnsettledReplayOutcome("RETURN_DATA_MISSING", entry)
                return day, entry, close * (1 - slippage) * (adj_exit / adj_buy) / entry - 1
        return UnsettledReplayOutcome("SELL_UNRESOLVED", entry)

    return outcome


def cl_reference_payload(book: Mapping[str, list[dict[str, Any]]], signal_date: str,
                         planned_buy_date: str) -> dict[str, Any]:
    """从冻结的旧组合账本取截至信号日已结算的两组样本，按原始精度传递净收益率。"""
    ref = {"version": CL_REFERENCE_VERSION, "signal_date": signal_date, "planned_buy_date": planned_buy_date}
    for leg in CL_LEGS:
        closed = [r for r in book[leg] if r["exit_date"] <= signal_date]
        ref[leg + "_count"] = len(closed)
        ref[leg] = closed[-CL_HISTORY:]
    ref["preference"] = cl_preference(*([r["ret"] for r in ref[k]] for k in CL_LEGS))
    cl_preference_from_plan(dict(ref, cl_reference=ref), signal_date, planned_buy_date)
    return ref


def replay_ace_m_l(
    days: Sequence[str],
    ace_plans: Mapping[str, Sequence[Mapping[str, Any]]],
    ace_allowed: Mapping[str, bool],
    m_candidates: Mapping[str, Sequence[str]],
    m_outcome: Callable[[str, str], Any],
    l_picks: Mapping[str, Sequence[str]],
    l_outcome: Callable[[str, str], Any],
    l_allowed: Mapping[str, bool],
    *,
    reference_out: dict | None = None,
    c_risks: Mapping[tuple[str, str], str] | None = None,
    a_turnover: Callable[[str, Mapping[str, Any]], bool] | None = None,
    suspended: Callable[[str, str, str], bool] | None = None,
    cash0: float = 500000.0,
    commission_rate: float = 0.0003,
    minimum_commission: float = 5.0,
    transfer_rate: float = 0.00001,
    stamp_schedule: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[pd.Series, pd.DataFrame]:
    """ACE + M + L 新框架逐日回放（按成本记账），返回（权益序列，逐笔交易）。l_picks：{买入日: 当日L按规则排好序的代码}。
    suspended(代码, 买入日, 当天)：买入后停过牌没有（src.suspended_holding.DailySuspensions），用来让停牌锁住的旧仓不占名额。"""

    # 先按原分仓回放。两遍共用行情与成交判断，第二遍只读第一遍严格早于开仓日的已结算记录。
    args = (days, ace_plans, ace_allowed, m_candidates, lru_cache(None)(m_outcome),
            l_picks, lru_cache(None)(l_outcome), l_allowed)
    fees = dict(cash0=cash0, commission_rate=commission_rate, minimum_commission=minimum_commission,
                transfer_rate=transfer_rate, stamp_schedule=stamp_schedule)
    _, prior = _replay_ace_m_l(*args, book=None, **fees)
    book = {"C": [], "L": []}
    for row in prior.itertuples(index=False):
        if row.leg in book:
            book[row.leg].append(dict(action_date=row.action_date, exit_date=row.exit_date, ret=float(row.ret)))
    result = _replay_ace_m_l(*args, book=book, c_risks=c_risks, a_turnover=a_turnover, suspended=suspended, **fees)
    if reference_out is not None:
        reference_out.update(book)
    return result


def _ticker(code: str) -> str:
    # 与 al_joint_plan 使用相同的股票标识，避免 920222 和 920222.BJ 被当作两只。
    return normalize_code(code).partition(".")[0]


def _apply_c_risk(c_risks, day: str, plans, m_today):
    """C 首选的公告风险：排除时 ACE 当天不开仓，L 不另选，M 沿原次序避开同一股票。返回（计划, M候选, 风险档, 被排除股票）。"""

    if c_risks is None or not plans or plans[0]["strategy_leg"] != "C":
        return plans, m_today, "NORMAL", ""
    code = str(plans[0]["ts_code"])
    risk = c_risks.get((day, code), "UNKNOWN")
    if risk in ("NORMAL", "LIMIT"):
        return plans, m_today, risk, ""
    banned = _ticker(code)
    return [], [c for c in m_today if _ticker(c) != banned], risk, banned


def _ace_terms(plan: Mapping[str, Any], last_day: str, *, charge_open: bool) -> tuple[float, float | None, str] | None:
    """A/C 已开仓计划的（买价, 毛收益, 卖出日）。买了还没卖掉的（含停牌锁住）收益为 None：charge_open 时按成本占用资金，
    和 L、M 的未结算仓一样；否则返回 None，只占名额。"""

    if _truthy(plan.get("outcome_observable")) and str(plan.get("status")) == "OK":
        exit_day = str(plan["exit_date"])
        net = float(plan["stock_return_before_fees"]) if exit_day <= last_day else None
        return float(plan["entry_price"]), net, exit_day
    entry = _finite_number(plan.get("entry_price")) or 0.0
    until = str(plan.get("position_open_until") or "") or last_day
    return (entry, None, "") if charge_open and until == last_day and entry > 0 else None


def _replay_ace_m_l(
    days: Sequence[str],
    ace_plans: Mapping[str, Sequence[Mapping[str, Any]]],
    ace_allowed: Mapping[str, bool],
    m_candidates: Mapping[str, Sequence[str]],
    m_outcome: Callable[[str, str], Any],
    l_picks: Mapping[str, Sequence[str]],
    l_outcome: Callable[[str, str], Any],
    l_allowed: Mapping[str, bool],
    *,
    book: dict | None,
    execution: Any = None,  # 仅离线分钟回放传入，正式参考账与警告回放沿用原模型
    c_risks: Mapping[tuple[str, str], str] | None = None,
    a_turnover: Callable[[str, Mapping[str, Any]], bool] | None = None,
    suspended: Callable[[str, str, str], bool] | None = None,
    cash0: float = 500000.0,
    commission_rate: float = 0.0003,
    minimum_commission: float = 5.0,
    transfer_rate: float = 0.00001,
    stamp_schedule: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[pd.Series, pd.DataFrame]:
    def commission(gross: float) -> float:
        return max(minimum_commission, gross * commission_rate)

    ticker = _ticker
    cash = float(cash0)
    positions: list[dict[str, Any]] = []
    trades: list[dict[str, Any]] = []
    equity: list[float] = []
    closed: list[float] = []
    last_day = str(days[-1]) if len(days) else ""
    planned_exit = _planned_exits(days)
    reference = book is None   # 第一遍只生成 C/L 固定基准账本：沿用原 82.5% 口径，旧仓没卖掉就一直占名额
    m_idle = REFERENCE_POSITION_PCT if reference else M_IDLE_WEIGHT
    for day in days:
        day = str(day)
        still = []
        for position in positions:
            if day > position["until"] and position["proceeds"] is not None:
                cash += position["proceeds"]
                if position["cost"] > 0:
                    closed.append(position["proceeds"] / position["cost"] - 1)
            else:
                still.append(position)
        positions = still
        base = cash + sum(p["cost"] for p in positions)
        mult = loss_streak_multiplier(closed)

        def used(*families: str) -> float:
            return sum(p["cost"] for p in positions if p["family"] in families) / base if base > 0 else 0.0

        def holds(family: str) -> bool:
            return any(p["family"] == family and not slot_released(p, day, suspended) for p in positions)

        def stuck(family: str) -> float:   # 停牌锁住的旧票：不占名额，但还压着资金
            rows = [p["cost"] for p in positions if p["family"] == family and slot_released(p, day, suspended)]
            return sum(rows) / base if base > 0 else 0.0

        def buy(family: str, leg: str, code: str, entry: float, stock_return: float | None, exit_date: str,
                weight: float, planned: str) -> bool:
            nonlocal cash
            if intraday:
                if weight <= 0:
                    return False
                # 下单只读盘前冻结的分配，不传入退出日、收益、前一腿补仓结果或当前余额。
                quantity, cost = execution.fill(leg, code)
                if not quantity:
                    return False
                if not (quantity > 0 and 0 < cost <= cash + 1e-8):
                    raise ValueError(f"{day} {code} 分钟回放数量或资金异常")
                gross = quantity * entry
            else:
                quantity = orderable_buy_quantity(ts_code=code, available_amount=min(base * weight, cash),
                                                  execution_price=entry)
                step = 1 if market_segment(code) in ("star", "bj") else 100
                while quantity > 0 and (quantity * entry + commission(quantity * entry)
                                        + quantity * entry * transfer_rate > cash + 1e-9):
                    quantity -= step
                if quantity <= 0:
                    return False
                gross = quantity * entry
                cost = gross + commission(gross) + gross * transfer_rate
            cash -= cost
            if stock_return is None:
                positions.append({"family": family, "code": code, "until": last_day, "cost": cost,
                                  "proceeds": None, "ts_code": code, "buy_date": day, "planned_exit_date": planned})
                return True
            sell = gross * (1 + stock_return)
            sell_fee = commission(sell * execution.scale) / execution.scale if intraday else commission(sell)
            proceeds = (sell - sell_fee - sell * transfer_rate
                        - sell * stamp_tax_rate_for_date(exit_date, stamp_schedule))
            positions.append({"family": family, "code": code, "until": exit_date, "cost": cost, "proceeds": proceeds,
                              "ts_code": code, "buy_date": day, "planned_exit_date": planned})
            trades.append({"action_date": day, "exit_date": exit_date, "family": family, "leg": leg,
                           "ts_code": code, "ret": proceeds / cost - 1, "weight": cost / base})
            return True

        plans = _daily_ace_plans(ace_plans, day)
        plans, m_today, risk, banned = _apply_c_risk(c_risks, day, plans, m_candidates.get(day, ()))
        ace_today = bool(plans)
        first = plans[0] if ace_today and not holds("ACE") else None
        ace_code = str(first.get("ts_code") or "") if first else ""
        ace_leg = str(first.get("strategy_leg", "")) if first else ""
        picks = l_picks.get(day, [])
        l_code = str(picks[0] or "") if picks and not holds("L") else ""
        held_codes = {ticker(p["code"]) for p in positions}
        ace_stuck, l_stuck, m_stuck = (stuck(family) for family in ("ACE", "L", "M"))
        # 先按开仓前已知的首选与旧仓锁定分仓，再观察两腿是否成交，不用开盘结果回填预算。
        # ACE 当天首选未成交也不由 L 同票接替。旧 ACE 占仓时，新信号不算当日计划。
        if ticker(l_code) in (banned, ticker(ace_code)) or ticker(l_code) in held_codes:
            l_code = ""
        if ticker(ace_code) in held_codes:
            ace_code = ""
        joint = al_joint_plan(ace_leg=ace_leg, ace_code=ace_code, l_code=l_code)
        mode = GATE_FULL if ace_allowed.get(day, True) else GATE_REDUCED
        l_ok = bool(l_allowed.get(day, True))
        preference = ""
        if (book is not None and not positions and mode == GATE_FULL and l_ok
                and cl_joint_plan(ace_leg=ace_leg, ace_code=ace_code, l_code=l_code)):
            preference = cl_preference(*([r["ret"] for r in book[k] if r["exit_date"] < day][-CL_HISTORY:]
                                         for k in CL_LEGS))
        # 两组候选均已由同一交易日历映射至行动日。先锁定计划，再取开盘结果。
        ml = book is not None and not ace_today and ml_joint_plan(
            ace_mode=mode, l_self_allowed=l_ok, m_signal_date=day, l_signal_date=day,
            l_code=l_code, m_codes=m_today, has_old_position=bool(positions))
        target = l_target_pct(ace_mode=mode, l_self_allowed=l_ok, streak_mult=mult,
                              al_joint=joint, cl_preference=preference) if l_code else 0.0
        intraday = execution is not None and execution.active(day)
        ace_weight = 0.0
        if first and ace_code:
            # 以开仓前账户成本权益为 1，旧仓占比、连亏缩放和 L 预留与实盘共用一份资金规则。
            ace_weight = ace_limits(mode, 1.0, used("M", "L") + ace_stuck, streak_mult=mult,
                                    al_joint=joint, l_self_allowed=l_ok, cl_preference=preference,
                                    reference=reference)["target_pct"]
        limited = bool(ace_code and ace_leg == "A" and a_turnover and a_turnover(day, first))
        if intraday:
            limits = ace_limits(mode, 1.0, used("M", "L") + ace_stuck, streak_mult=mult, al_joint=joint,
                                l_self_allowed=l_ok, cl_preference=preference, c_risk_limited=risk == "LIMIT")
            if limited:
                # 保留原现金资格门槛、原 L 预留，限额只压低 A 实际订单。
                limits["target_pct"], limits["hard_pct"] = a_turnover_budget(
                    limits["target_pct"], limits["hard_pct"], 1.0)
            execution.open_day(day, base, cash, limits=limits, ace_reserve=ace_weight,
                               prior_ace=used("ACE") - ace_stuck, prior_l=used("L") - l_stuck,
                               prior_m=used("M") - m_stuck, stuck=ace_stuck + l_stuck + m_stuck,
                               l_target=target, ml_joint=ml, multiplier=mult)
        if first and ace_code:
            if _truthy(first.get("position_opened")):
                planned = planned_exit(day, _ace_sessions(first))
                # 缩小 C 的实际订单，保留同日原始预留，不能把释放金额借给 L。
                order_weight = min(ace_weight, C_RISK_LIMIT_PCT) if risk == "LIMIT" else ace_weight
                if limited:
                    order_weight = a_turnover_budget(order_weight, order_weight, 1.0)[0]
                terms = _ace_terms(first, last_day, charge_open=suspended is not None)
                if terms:
                    buy("ACE", ace_leg, ace_code, *terms, order_weight, planned)
                else:
                    positions.append({"family": "ACE", "code": "", "cost": 0.0, "proceeds": 0.0,
                                      "until": str(first.get("position_open_until") or "") or last_day,
                                      "ts_code": ace_code, "buy_date": day, "planned_exit_date": planned})
        if l_code:
            result = replay_outcome_as_of(l_outcome(l_code, day), day, last_day)
            if result is not None and not (
                isinstance(result, UnsettledReplayOutcome) and result.entry_price is None
            ):
                # 预留当日 ACE 计划未成交部分。旧仓已在 used 内扣除，不得再扣一次；卖不掉的旧票不能冲抵当日预留。
                reserve = max(0.0, ace_weight - (used("ACE") - ace_stuck))
                weight = min(target, TOTAL_WEIGHT_CAP - used("ACE", "M") - l_stuck - reserve)
                if intraday:
                    weight = execution.l_weight
                if weight > 0.001:
                    buy("L", "L", l_code, *_buy_terms(result), weight, planned_exit(day, 1))
        if not holds("M") and m_today:
            # 走到这里 M 没有占名额的旧仓；卖不掉的旧 M 也要避开同票。
            held = {ticker(p["code"]) for p in positions}
            if l_code:
                held.add(ticker(l_code))
            if not ace_today and not holds("ACE"):
                weight = min(ML_M_TARGET_PCT if ml else m_idle,
                             TOTAL_WEIGHT_CAP - max(target, used("L") - l_stuck) - ace_stuck - l_stuck - m_stuck)
            else:
                weight = min(M_PCT_BESIDE_ACE_L_FRAMEWORK, TOTAL_WEIGHT_CAP - used("ACE", "L", "M"))
            weight *= mult
            if intraday and not ace_today and not holds("ACE"):
                weight = execution.m_weight
            if weight > 0.001:
                for code in m_today:
                    if ticker(code) in held:
                        continue
                    outcome = replay_outcome_as_of(m_outcome(code, day), day, last_day)
                    if outcome is None:
                        continue
                    if isinstance(outcome, UnsettledReplayOutcome) and outcome.entry_price is None:
                        break  # 首选是否能买未知，不能记录成开盘买不进并递补。
                    # 分钟回放只允许开盘不可买时递补；不能在补仓结束后回到早盘递补。
                    if buy("M", "M", code, *_buy_terms(outcome), weight, planned_exit(day, 1)) or intraday:
                        break
        equity.append(cash + sum(p["cost"] for p in positions))
    return pd.Series(equity, index=[str(d) for d in days], dtype=float), pd.DataFrame(
        trades, columns=["action_date", "exit_date", "family", "leg", "ts_code", "ret", "weight"])
