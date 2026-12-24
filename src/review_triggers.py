"""方案甲临时复核触发器：所有“需要临时复核”的条件在这里统一判定和推送。

失败条件表（docs/equity_curve_stop.md第九节第6小节）原来分散在周报里，只在每周最后一个
开市日检查一次，提醒埋在周报末尾；另有几条完全没有自动检查：实盘连续3个月亏损、实盘
与正式规则逐笔对不上（漏单、多出的单、停手日开仓；ACE+M起还包括M买错）、M实盘滑点超过报警线（ACE+M起）、监控本身没算成；2026-11-13起又加A/C实盘滑点（E 2026-12-18删除前含E）、
研究池覆盖率和信号断流（数据出错时实盘和规则回放一样不出信号，逐笔对账发现不了）。本模块每个交易日由收盘流水线⑬调用一次：
- 任何一条命中，单独推送“请发起甲·临时复核”，写明每一条的原因；
- 同一组条件持续存在时，每隔若干个交易日再提醒一次；新增条件立即推送；
- 全部解除时推送一次解除，与提醒成对；
- 推送失败不写状态，下一个交易日自动重发；某项检查自己算失败，也作为一条推送，
  不允许“没算成”被当成“没问题”。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

import pandas as pd

from src.portfolio_ace_m import ACE_STATIC_LEGS, EXIT_ONLY_LEGS, L_LEG, REPORT_LEGS
from src.market_rules import is_st_name, min_order_shares
from src.suspended_holding import slot_released

REVIEW_ACTION = "请在Claude发送：甲·临时复核"
CHECK_REPAIR_ACTION = "请在Claude发送：甲·临时复核（先修好这项检查）"
FINAL_STANDARD = (
    "终极警告的优化必须同时达到：①年度复核四条硬门槛（各腿各样本外时段不比现行差、全期最大回撤不超过-50%、"
    "样本外月均不低于现行、停手参数不动）；②ACE+M样本外月均不低于只用ACE；③触发的那一项按新版本不再触发；"
    "④新版本全期回放从不触发终极警告；⑤最近12个月回撤不超过本版冻结的组合历史最大回撤（按成本记账）且收益不低于只用ACE。达不到就继续建议停止交易，"
    "是否带着现行版本恢复由你决定"
)
M_LEG = "M"
ACE_LEGS = ACE_STATIC_LEGS


@dataclass(frozen=True)
class ReviewTrigger:
    key: str
    category: str
    detail: str
    requires_review: bool = True
    action: str = REVIEW_ACTION
    tier: int = 1    # 1初级（临时复核）、2中级（策略复核）、3终极（建议停止交易、优化策略），见src.strategy_warnings
    scope: str = ""  # 中级/终极的范围：某个策略、全部策略、整体组合


@dataclass(frozen=True)
class PushPlan:
    kind: str  # "alert" / "reminder" / "cleared" / ""
    title: str
    body: str
    state: dict[str, Any] = field(default_factory=dict)


def shadow_triggers(
    values: Sequence[float],
    *,
    window_3m: int,
    window_6m: int,
    fail_3m: float,
    fail_6m: float,
    stop_episode: Mapping[str, Any] | None,
    worst_missed_gain: float,
) -> list[ReviewTrigger]:
    """影子账滚动收益跌破失败线；停手期间踏空超过历史最差（只记入年度复核）。"""

    triggers: list[ReviewTrigger] = []
    count = len(values)

    def _change(offset: int) -> float | None:
        return float(values[-1] / values[-1 - offset] - 1.0) if count > offset else None

    return_3m = _change(window_3m)
    return_6m = _change(window_6m)
    if return_3m is not None and return_3m <= fail_3m:
        triggers.append(ReviewTrigger(
            "shadow_3m", "策略逻辑",
            f"影子账近3个月{return_3m:+.1%}，跌破失败线{fail_3m:+.1%}（选股逻辑可能失效）",
        ))
    if return_6m is not None and return_6m <= fail_6m:
        triggers.append(ReviewTrigger(
            "shadow_6m", "策略逻辑",
            f"影子账近6个月{return_6m:+.1%}，跌破失败线{fail_6m:+.1%}（选股逻辑可能失效）",
        ))
    if stop_episode and float(stop_episode["shadow_return"]) >= worst_missed_gain:
        triggers.append(ReviewTrigger(
            f"stop_missed_gain:{stop_episode['start_date']}", "停手参数",
            f"本段停手踏空{float(stop_episode['shadow_return']):+.1%}，超过历史最差{worst_missed_gain:+.1%}"
            "（停手参数留待年度复核，当年不改）",
            requires_review=False,
            action="记入复核记录，作为年度复核输入；停手参数当年不改",
        ))
    return triggers


def regime_stall_triggers(stall: Mapping[str, Any] | None) -> list[ReviewTrigger]:
    if not stall or not stall.get("triggered"):
        return []
    months = "、".join(str(month) for month in stall.get("months", []))
    return [ReviewTrigger(
        "regime_stall", "策略逻辑",
        f"行情正常（涨停≥{float(stall['min_limit_up']):.0f}）却连续{int(stall['streak'])}个月不赚钱：{months}"
        "（选股规则可能已钝化）",
    )]


def factor_health_triggers(health: Mapping[str, Mapping[str, Any]] | None) -> list[ReviewTrigger]:
    triggers: list[ReviewTrigger] = []
    for leg, item in sorted((health or {}).items()):
        if item and item.get("triggered"):
            triggers.append(ReviewTrigger(
                f"factor_health:{leg}", "策略逻辑",
                f"{leg}腿条件集滚动12个月优势{float(item['value']):+.2%}，"
                f"连续{int(item['months_below'])}个月跌破历史最低{float(item['line']):+.2%}"
                f"（{int(item['samples'])}个样本，选股土壤可能已退化）",
            ))
        extra = (item or {}).get("expanded") or {}
        if extra.get("triggered"):
            triggers.append(ReviewTrigger(
                f"factor_expanded:{leg}", "策略逻辑",
                f"{leg}全分支滚动12个月优势{float(extra['value']):+.2%}，"
                f"连续{int(extra['months_below'])}个月低于全分支线{float(extra['line']):+.2%}"
                f"（{int(extra['samples'])}个样本，只作复核）",
            ))
    return triggers


def monthly_realized_pnl(completed: pd.DataFrame, months: Sequence[str]) -> list[tuple[str, float, int]]:
    """按卖出月份汇总真实已实现盈亏；没有成交的月份记0笔0元（不算亏损月）。"""

    if completed.empty:
        return [(month, 0.0, 0) for month in months]
    frame = completed.assign(_month=completed["exit_date"].astype(str).str[:6])
    grouped = frame.groupby("_month")["net_pnl"].agg(["sum", "size"])
    return [
        (month, float(grouped.loc[month, "sum"]) if month in grouped.index else 0.0,
         int(grouped.loc[month, "size"]) if month in grouped.index else 0)
        for month in months
    ]


def live_loss_streak_triggers(
    monthly: Sequence[tuple[str, float, int]], *, need_months: int = 3
) -> list[ReviewTrigger]:
    """实盘账户连续need_months个已结束自然月净亏损（全部腿的真实成交）。"""

    streak: list[tuple[str, float, int]] = []
    for month, pnl, count in reversed(list(monthly)):
        if count > 0 and pnl < 0:
            streak.append((month, pnl, count))
        else:
            break
    if len(streak) < need_months:
        return []
    streak.reverse()
    text = "、".join(f"{month}月{pnl:+,.0f}元（{count}笔）" for month, pnl, count in streak)
    return [ReviewTrigger(
        f"live_loss_streak:{streak[0][0]}", "账户",
        f"实盘账户连续{len(streak)}个月亏损：{text}",
    )]


def _text(value: Any) -> str:
    """空值（None、NaN）返回空串，其余转成去掉首尾空白的文本。"""

    if value is None or value != value:
        return ""
    return str(value).strip()


def _date_text(value: Any) -> str:
    """把20261113、20261113.0、"2026-11-13"都规整成"20261113"；空值返回空串。"""

    if isinstance(value, float) and value == value:
        value = int(value)
    text = _text(value)
    if text.lower() in ("", "nan", "none", "nat"):
        return ""
    if text.endswith(".0"):
        text = text[:-2]
    return text.replace("-", "")[:8]


def _positive(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and number > 0 else None


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _codes_text(codes: Sequence[str], limit: int = 5) -> str:
    if not codes:
        return "无"
    shown = "、".join(codes[:limit])
    return f"{shown}等{len(codes)}只" if len(codes) > limit else shown


def _live_buys(live: pd.DataFrame) -> list[dict[str, Any]]:
    """实盘每笔买入规整成统一字段；可选列（名称、平仓状态、成交额）缺失时留空。"""

    buys = []
    for record in live.to_dict("records"):
        buys.append({
            "date": _date_text(record.get("entry_date")),
            "code": _text(record.get("ts_code")),
            "leg": _text(record.get("strategy_leg")).upper(),
            "name": _text(record.get("name")),
            "status": _text(record.get("execution_status")),
            "exit_date": _date_text(record.get("exit_date")),
            "planned_exit": _date_text(record.get("planned_exit_date")),
            "fill_amount": _positive(record.get("entry_fill_amount")),
        })
    return buys


def _occupying(held: Sequence[Mapping[str, Any]], day: str, suspended: Callable[..., bool] | None) -> list:
    """day当天仍占名额的旧仓：去掉停牌锁住、过了计划卖出日还没卖掉的（2026-12-25，规则见src.suspended_holding）。"""

    return [buy for buy in held if not slot_released(
        {"ts_code": buy["code"], "buy_date": buy["date"], "planned_exit_date": buy["planned_exit"]}, day, suspended)]


def _held_from_before(buys: Sequence[Mapping[str, Any]], day: str) -> list[Mapping[str, Any]]:
    """day之前买入、day当天开盘时仍在账户里的买入记录。

    只认能确定的：还没平完的（持仓中、平仓中），或已平仓但最后一笔卖出不早于day的。
    汇总表没有平仓状态时一笔都不认，相关检查自然不报警。
    """

    held = []
    for buy in buys:
        if not buy["date"] or buy["date"] >= day:
            continue
        if buy["status"] in ("持仓中", "平仓中") or (buy["status"] == "已平仓" and buy["exit_date"] >= day):
            held.append(buy)
    return held


def retired_leg_held_dates(live: pd.DataFrame, dates: Iterable[str]) -> set[str]:
    """开盘时实盘仍持有已删除腿（E、D）旧仓的行动日。

    实盘组合引擎在ACE家族旧仓清空前不开新仓，退役腿的旧仓也算；正式回放里已经没有这些腿，
    逐笔对账要在这些天去掉A/C计划，回放才和实盘一样不开新仓，之后的资金占用也不会错开。
    汇总表没有平仓状态时一天都不认（同 ``_held_from_before``）。
    """

    if live is None or "execution_status" not in live.columns:
        return set()
    retired = [buy for buy in _live_buys(live) if buy["leg"] in EXIT_ONLY_LEGS]
    if not retired:
        return set()
    return {str(day) for day in dates if _held_from_before(retired, str(day))}


def _m_reference_for(m_reference: Callable[[str], Mapping[str, Any] | None] | None, day: str) -> tuple[list, str]:
    """取day的M候选单参照；返回（候选列表，错误说明）。错误说明非空表示这天无法检查。"""

    if m_reference is None:
        return [], "没有提供M候选单参照"
    reference = m_reference(day)
    if not reference or str(reference.get("status", "")) != "OK":
        return [], _text((reference or {}).get("error")) or "M候选单参照不可用"
    return list(reference.get("candidates") or []), ""


def _l_reference_for(l_reference: Callable[[str], Mapping[str, Any] | None] | None, day: str) -> tuple[Any, str]:
    """取day的L首选参照；返回（首选字典或None，错误说明）。错误说明非空表示这天无法检查。"""

    if l_reference is None:
        return None, "没有提供L首选参照"
    reference = l_reference(day)
    if not reference or str(reference.get("status", "")) != "OK":
        return None, _text((reference or {}).get("error")) or "L首选参照不可用"
    return reference.get("first"), ""


def _first_buyable_ahead(
    candidates: Sequence[Mapping[str, Any]], bought: str, *, excused: set[str], budget: float | None
) -> str:
    """排在已买股票前面、且能确定“当天本该先买它”的第一只候选，没有则返回空串。

    实盘按排名跳过这几类：ACE的股票、ST、停牌/无行情、开盘就涨停、钱不够买一手。
    只有逐项都能确认不属于这几类才算；任何一项无法确认（没有开盘价或涨停价、
    实盘成交额未知）都不报警。钱够不够用已买股票的实际成交额作下限来判断。
    """

    for candidate in candidates:
        code = _text(candidate.get("ts_code"))
        if code == bought:
            return ""
        if not code or code in excused or is_st_name(_text(candidate.get("name"))):
            continue
        open_price = _positive(candidate.get("buy_open"))
        limit_up = _positive(candidate.get("buy_limit_up"))
        if open_price is None or limit_up is None or budget is None:
            continue
        if open_price >= limit_up - 1e-6:
            continue
        lot = min_order_shares(code)
        if lot * (limit_up - 0.01) <= budget + 1e-6:
            return code
    return ""


_RECOMPUTED_NOTE = "候选单是当晚用Tushare数据重算的，可能是实盘做错，也可能是QMT与Tushare数据不一致，需要复核"


def _m_buy_triggers(
    buy: Mapping[str, Any],
    *,
    ace_codes: set[str],
    excused: set[str],
    m_held: Sequence[str],
    m_reference: Callable[[str], Mapping[str, Any] | None] | None,
) -> list[ReviewTrigger]:
    """一笔M买入对照M的规则：不买ST、只买候选单里排最前的可买候选、不买ACE的股票、同时最多一只。"""

    day, code, name = buy["date"], buy["code"], buy["name"]
    triggers: list[ReviewTrigger] = []
    if is_st_name(name):
        triggers.append(ReviewTrigger(
            f"alignment:m_st:{day}:{code}", "实盘执行",
            f"{day}M买入了{code}{name}，名称带ST或退市标记；M不允许买这类股票",
        ))
    else:
        candidates, error = _m_reference_for(m_reference, day)
        ranked = [_text(c.get("ts_code")) for c in candidates]
        if error:
            triggers.append(ReviewTrigger(
                f"alignment:m_unchecked:{day}:{code}", "检查失效",
                f"{day}M买入了{code}，但M候选单没重算出来（{error}），这一笔买得对不对没有被检查",
                action=CHECK_REPAIR_ACTION,
            ))
        elif code not in ranked:
            listed = _codes_text(ranked)
            triggers.append(ReviewTrigger(
                f"alignment:m_extra:{day}:{code}", "实盘执行",
                f"{day}M买入了{code}，不在当天的M候选单里（候选：{listed}）；{_RECOMPUTED_NOTE}",
            ))
        else:
            ahead = _first_buyable_ahead(candidates, code, excused=excused, budget=buy["fill_amount"])
            if ahead:
                rank = ranked.index(code) + 1
                triggers.append(ReviewTrigger(
                    f"alignment:m_order:{day}:{code}", "实盘执行",
                    f"{day}M买入了候选第{rank}名{code}，但排在前面的{ahead}当天开盘没封涨停、"
                    f"钱也够买一手，应当先买它；{_RECOMPUTED_NOTE}",
                ))
    if code in ace_codes:
        triggers.append(ReviewTrigger(
            f"alignment:m_ace_same:{day}:{code}", "实盘执行",
            f"{day}M买入了{code}，但方案甲当天也买了或还持有这只；M应当跳过方案甲的股票",
        ))
    if m_held:
        listed = _codes_text(sorted(set(m_held)))
        triggers.append(ReviewTrigger(
            f"alignment:m_overlap:{day}:{code}", "实盘执行",
            f"{day}M买入了{code}，但之前买的M（{listed}）当天还没卖完；M同一时间最多持有一只",
        ))
    return triggers


def _l_buy_triggers(
    buy: Mapping[str, Any],
    *,
    ace_codes: set[str],
    l_held: Sequence[str],
    m_held: Sequence[str],
    l_reference: Callable[[str], Mapping[str, Any] | None] | None,
) -> list[ReviewTrigger]:
    """一笔L买入对照首选及同票规则：回避ACE计划/持仓、仍持有的M；L同时最多一只。"""

    day, code, name = buy["date"], buy["code"], buy["name"]
    triggers: list[ReviewTrigger] = []
    if is_st_name(name):
        triggers.append(ReviewTrigger(
            f"alignment:l_st:{day}:{code}", "实盘执行",
            f"{day}L买入了{code}{name}，名称带ST或退市标记；L不允许买这类股票",
        ))
    first, error = _l_reference_for(l_reference, day)
    if error:
        triggers.append(ReviewTrigger(
            f"alignment:l_unchecked:{day}:{code}", "检查失效",
            f"{day}L买入了{code}，但L首选没取到（{error}），这一笔买得对不对没有被检查",
            action=CHECK_REPAIR_ACTION,
        ))
    elif not first or _text(first.get("ts_code")) != code:
        expected = _text((first or {}).get("ts_code")) or "当天没有L计划"
        triggers.append(ReviewTrigger(
            f"alignment:l_extra:{day}:{code}", "实盘执行",
            f"{day}L买入了{code}，不是当天的L首选（{expected}）；L只买首选，买不到不递补",
        ))
    if code in ace_codes:
        triggers.append(ReviewTrigger(
            f"alignment:l_ace_same:{day}:{code}", "实盘执行",
            f"{day}L买入了{code}，但方案甲当天计划买入、已经买入或还持有这只；L应当跳过方案甲的股票",
        ))
    if code in m_held:
        triggers.append(ReviewTrigger(
            f"alignment:l_m_same:{day}:{code}", "实盘执行",
            f"{day}L买入了{code}，但账户里仍持有M的这只股票；L应当跳过M的持仓",
        ))
    if l_held:
        triggers.append(ReviewTrigger(
            f"alignment:l_overlap:{day}:{code}", "实盘执行",
            f"{day}L买入了{code}，但之前买的L（{_codes_text(sorted(set(l_held)))}）当天还没卖完；L同一时间最多持有一只",
        ))
    return triggers


def _c_forbidden(blocked, day, code):
    """证券代码按六位主码比较，兼容 QMT 成交汇总没有交易所后缀的情形。"""
    return any(c.partition(".")[0] == code.partition(".")[0] for c in blocked.get(day, ()))


def _l_missing_triggers(
    l_reference: Any,
    l_buys: Mapping[str, Sequence[Mapping[str, Any]]],
    history: Sequence[Mapping[str, Any]],
    actual: Mapping[tuple[str, str], str],
    ace_plan_codes: Mapping[str, Iterable[str]] | None,
    *,
    start: str,
    end: str,
    blocked_c_codes: Mapping[str, set[str]] | None = None,
    suspended: Callable[..., bool] | None = None,
) -> list[ReviewTrigger]:
    """L漏单：首选可买且不与ACE计划/持仓、M持仓冲突，账户里没有L，实盘却没买。

    需要参照能列出买入日（buy_days）和首选的开盘价、涨停价；任何一项缺失这天不报（不能确定就不算漏单）。
    """

    days = getattr(l_reference, "buy_days", None)
    if l_reference is None or days is None:
        return []
    triggers: list[ReviewTrigger] = []
    for day in days(start, end):
        if l_buys.get(day):
            continue
        first, error = _l_reference_for(l_reference, day)
        if error or not first:
            continue
        code = _text(first.get("ts_code"))
        open_price, limit_up = _positive(first.get("buy_open")), _positive(first.get("buy_limit_up"))
        if not code or open_price is None or limit_up is None or open_price >= limit_up - 1e-6:
            continue
        held = _held_from_before(history, day)
        active = _occupying(held, day, suspended)
        if any(b["leg"] == L_LEG for b in active):
            continue
        avoid = {b["code"] for b in held}
        avoid |= {c for d, c in actual if d == day}
        # 各腿原始计划不等于可执行的新开仓计划：旧ACE仓仍占用时，新信号已经被阻断。
        if not any(b["leg"] not in (M_LEG, L_LEG) for b in active):
            avoid |= {str(c) for c in (ace_plan_codes or {}).get(day, [])}
        if code in avoid or _c_forbidden(blocked_c_codes or {}, day, code):
            continue
        triggers.append(ReviewTrigger(
            f"alignment:l_missing:{day}:{code}", "实盘执行",
            f"{day}L首选{code}开盘没封涨停，实盘没有买入（漏单、没成交，或当天可用额度不够买一手）",
        ))
    return triggers


def _m_missing_triggers(
    m_reference: Any,
    l_reference: Any,
    m_buys: Mapping[str, Sequence[Mapping[str, Any]]],
    l_buys: Mapping[str, Sequence[Mapping[str, Any]]],
    history: Sequence[Mapping[str, Any]],
    actual: Mapping[tuple[str, str], str],
    ace_plan_codes: Mapping[str, Iterable[str]] | None,
    *,
    start: str,
    end: str,
    blocked_c_codes: Mapping[str, set[str]] | None = None,
    suspended: Callable[..., bool] | None = None,
) -> list[ReviewTrigger]:
    """M漏单（ACE+M+L，2026-12-23起）：ACE当天没有计划、买入和持仓，账户里也没有M旧仓，候选里有能买的，实盘却没买M。

    候选按排名跳过ST、公告判红、L当天首选/买入/持有的、停牌和开盘封涨停的。候选单或L首选重算不出来的这天不报
    （不能确定就不算漏单）；先看账户和ACE计划，确实该轮到M的日子才重算候选单。
    """

    days = getattr(m_reference, "buy_days", None)
    if days is None:
        return []
    ace_days = {day for day, _ in actual} | {day for day, codes in (ace_plan_codes or {}).items() if codes}
    triggers: list[ReviewTrigger] = []
    for day in days(start, end):
        held = _held_from_before(history, day)
        if m_buys.get(day) or day in ace_days or any(b["leg"] != L_LEG for b in _occupying(held, day, suspended)):
            continue
        candidates, error = _m_reference_for(m_reference, day)
        l_first, l_error = _l_reference_for(l_reference, day)
        if error or l_error:
            continue
        avoid = {b["code"] for b in (*held, *l_buys.get(day, ()))} | {_text((l_first or {}).get("ts_code"))}
        for candidate in candidates:
            code = _text(candidate.get("ts_code"))
            open_price, limit_up = _positive(candidate.get("buy_open")), _positive(candidate.get("buy_limit_up"))
            if (not code or code in avoid or is_st_name(_text(candidate.get("name")))
                    or _c_forbidden(blocked_c_codes or {}, day, code)
                    or open_price is None or limit_up is None or open_price >= limit_up - 1e-6):
                continue
            triggers.append(ReviewTrigger(
                f"alignment:m_missing:{day}:{code}", "实盘执行",
                f"{day}方案甲空闲，M候选{code}开盘没封涨停，实盘没有买M（漏单、没成交、可用额度不够买一手，"
                f"或收盘数据没核对通过）；{_RECOMPUTED_NOTE}",
            ))
            break
    return triggers


def alignment_triggers(
    replay: pd.DataFrame,
    live: pd.DataFrame,
    *,
    stop_dates: Iterable[str],
    start: str,
    end: str,
    ace_m_start: str = "",
    m_reference: Callable[[str], Mapping[str, Any] | None] | None = None,
    ace_plan_codes: Mapping[str, Iterable[str]] | None = None,
    ace_m_l_start: str = "",
    l_reference: Any = None,
    blocked_c_codes: Mapping[str, set[str]] | None = None,
    excluded_c_dates: Iterable[str] = (),
    suspended: Callable[..., bool] | None = None,
) -> list[ReviewTrigger]:
    """实盘逐笔与正式规则（单账户回放）对照。

    ace_m_l_start有值：从这个行动日起按ACE+M+L口径（2026-11-26），在ACE+M的检查上另加：
    - L：不买ST；只买l_reference(买入日)给出的首选、买不到不递补；不买ACE当天计划/买入/持有或M仍持有的股票；
      前一笔L没卖完不买；一天最多一只；首选开盘没封涨停却没买报漏单（参照能列出买入日时）。
    - M：ACE当天有计划或持有ACE时M不开仓；不买L当天买入或持有的股票；轮到M、候选里也有能买的却没买，报漏单（2026-12-23起）。
    l_reference(买入日)返回 {"status": "OK"或"ERROR", "error": 原因, "first": {"ts_code", "buy_open",
    "buy_limit_up"}或None}（src.strategy_l_reference.LReference）；拿不到首选时相关的那一笔报“没有被检查”。
    逐笔对账只在QMT外的每日检查里做（QMT里收盘流水线⑬的对账起始日留空），L的历史首选也只在QMT外读得到。

    replay：回放明细，需要action_date、ts_code、strategy_leg、position_opened；
    live：实盘真实买入，需要entry_date、ts_code、strategy_leg；ACE+M的检查还会用到
    name、execution_status、exit_date、entry_fill_amount（缺哪列，用到它的检查就不报警）。

    ace_m_start留空：全程按ACE+M之前的口径——停手日任何腿都不该开仓，replay应是
    停手过滤后的回放。
    ace_m_start有值：从这个行动日起按ACE+M口径，replay从这天起不应再剔除停手日计划：
    - A/C：停手日照常开仓（只是小仓），所以停手日也按回放逐笔对照；
    - M：不买ST；买的必须在m_reference(买入日)给出的候选单里，且排在它前面的候选
      都有不买的理由（ACE的股票、开盘就涨停、停牌、钱不够一手）；不买ACE当天买入或
      持有的股票；前一笔M没卖完不买；一天最多买一只。M停手日照常买，不算违规。
      ACE+M时期M“该买没买”不检查。
    m_reference(买入日)返回 {"status": "OK"或"ERROR", "error": 原因,
    "candidates": [{"ts_code", "name", "buy_open", "buy_limit_up"}, ...按排名先后]}；
    拿不到候选单时，相关的那一笔报“没有被检查”，不当成没问题。
    ace_plan_codes：每个行动日A/C各腿计划过的全部股票（M会回避，不能据此说M买错了顺序）。
    blocked_c_codes：实盘逐日凭据禁止的同票（C 专项，以及 A/C/M/L 共用的七类红色风险），各策略都不能买。
    excluded_c_dates 为 ACE 首选受阻的日期，其他股票按无新 ACE 计划核对，旧仓和真实买入仍然约束 M/L。
    suspended(代码, 买入日, 当天)：停牌锁住、过了计划卖出日的旧仓不再占名额（同票照旧不许买）；不传则旧仓一律占名额。
    """

    stops = {str(date) for date in stop_dates}
    rule_start = str(ace_m_start or "")
    opened = replay[
        replay["action_date"].astype(str).between(start, end)
        & replay["position_opened"].eq(True)
    ]
    planned = {(str(r.action_date), str(r.ts_code)): str(r.strategy_leg) for r in opened.itertuples()}
    window = live[live["entry_date"].astype(str).between(start, end)]

    def ace_m_rules(date: str) -> bool:
        return bool(rule_start) and date >= rule_start

    l_start = str(ace_m_l_start or "")

    def l_rules(date: str) -> bool:
        return bool(l_start) and date >= l_start

    blocked = blocked_c_codes or {}
    removed = set(excluded_c_dates)
    if removed:
        ace_plan_codes = {d: codes for d, codes in (ace_plan_codes or {}).items() if d not in removed}
    violations = set()
    actual: dict[tuple[str, str], str] = {}
    m_buys: dict[str, list[dict[str, Any]]] = {}
    l_buys: dict[str, list[dict[str, Any]]] = {}
    for buy in _live_buys(window):
        if _c_forbidden(blocked, buy["date"], buy["code"]):
            violations.add((buy["date"], buy["code"], buy["leg"]))
        if buy["leg"] == M_LEG and ace_m_rules(buy["date"]):
            m_buys.setdefault(buy["date"], []).append(buy)
        elif buy["leg"] == L_LEG and l_rules(buy["date"]):
            l_buys.setdefault(buy["date"], []).append(buy)
        else:
            actual[(buy["date"], buy["code"])] = buy["leg"]
    history = _live_buys(live) if (rule_start or l_start) and "execution_status" in live.columns else []

    triggers: list[ReviewTrigger] = []
    for date, code, leg in sorted(violations):
        triggers.append(ReviewTrigger(
            f"alignment:c_blocked:{date}:{code}:{leg}", "实盘执行",
            f"{date}公告风险凭据要求排除或待核验，实盘却买入了{leg}腿{code}，其他策略也应回避同票",
        ))
    for (date, code), leg in sorted(planned.items()):
        if (date, code) not in actual:
            reason = "漏单、没成交，或当天可用额度不够买一手" if ace_m_rules(date) else "漏单或没成交"
            triggers.append(ReviewTrigger(
                f"alignment:missing:{date}:{code}", "实盘执行",
                f"{date}正式规则应开仓{leg}腿{code}，实盘没有买入（{reason}）",
            ))
    for (date, code), leg in sorted(actual.items()):
        if not ace_m_rules(date) and date in stops:
            triggers.append(ReviewTrigger(
                f"alignment:stop_day:{date}:{code}", "实盘执行",
                f"{date}是停手日，实盘却买入了{leg}腿{code}",
            ))
        elif (date, code) not in planned and (date, code, leg) not in violations:
            triggers.append(ReviewTrigger(
                f"alignment:extra:{date}:{code}", "实盘执行",
                f"{date}实盘买入了{leg}腿{code}，正式规则当天没有这笔",
            ))

    for date in sorted(m_buys):
        held = _held_from_before(history, date)
        active = _occupying(held, date, suspended)
        held_ace = {b["code"] for b in held if b["leg"] not in (M_LEG, L_LEG)}
        active_ace = any(b["leg"] not in (M_LEG, L_LEG) for b in active)
        bought_ace = {code for day, code in actual if day == date}
        planned_ace = {str(code) for code in (ace_plan_codes or {}).get(date, [])}
        skipped = {alias for c in blocked.get(date, ()) for alias in (c, c.partition(".")[0])}
        l_codes = ({b["code"] for b in held if b["leg"] == L_LEG} | {b["code"] for b in l_buys.get(date, [])}
                   if l_rules(date) else set())
        rows = sorted(m_buys[date], key=lambda b: b["code"])
        bought_m = {b["code"] for b in rows}  # 一天买了多只另报m_multi，不再互相算作“该先买”
        for buy in rows:
            triggers.extend(_m_buy_triggers(
                buy,
                ace_codes=held_ace | bought_ace,
                excused=held_ace | bought_ace | planned_ace | bought_m | l_codes | skipped,
                m_held=[b["code"] for b in active if b["leg"] == M_LEG],
                m_reference=m_reference,
            ))
            if l_rules(date) and (planned_ace or active_ace or bought_ace):
                triggers.append(ReviewTrigger(
                    f"alignment:m_beside_ace:{date}:{buy['code']}", "实盘执行",
                    f"{date}方案甲当天有开仓计划或持仓，ACE+M+L下M不开仓，实盘却买入了M{buy['code']}",
                ))
            if buy["code"] in l_codes:
                triggers.append(ReviewTrigger(
                    f"alignment:m_l_same:{date}:{buy['code']}", "实盘执行",
                    f"{date}M买入了{buy['code']}，但L当天也买了或还持有这只；M应当跳过L的股票",
                ))
        codes = sorted({b["code"] for b in rows})
        if len(codes) > 1:
            listed = _codes_text(codes)
            triggers.append(ReviewTrigger(
                f"alignment:m_multi:{date}", "实盘执行",
                f"{date}M一天买了{len(codes)}只（{listed}）；M一天最多买一只",
            ))

    for date in sorted(l_buys):
        held = _held_from_before(history, date)
        active = _occupying(held, date, suspended)
        held_ace = {b["code"] for b in held if b["leg"] not in (M_LEG, L_LEG)}
        active_ace = any(b["leg"] not in (M_LEG, L_LEG) for b in active)
        bought_ace = {code for day, code in actual if day == date}
        planned_ace = set()
        if not active_ace:
            planned_ace = {str(code) for code in (ace_plan_codes or {}).get(date, [])}
            planned_ace |= {code for (day, code) in planned if day == date}
        rows = sorted(l_buys[date], key=lambda b: b["code"])
        for buy in rows:
            triggers.extend(_l_buy_triggers(
                buy, ace_codes=held_ace | bought_ace | planned_ace,
                l_held=[b["code"] for b in active if b["leg"] == L_LEG],
                m_held=[b["code"] for b in held if b["leg"] == M_LEG],
                l_reference=l_reference,
            ))
        codes = sorted({b["code"] for b in rows})
        if len(codes) > 1:
            triggers.append(ReviewTrigger(
                f"alignment:l_multi:{date}", "实盘执行",
                f"{date}L一天买了{len(codes)}只（{_codes_text(codes)}）；L一天最多买一只",
            ))
    if l_start:
        triggers.extend(_l_missing_triggers(
            l_reference, l_buys, history, actual, ace_plan_codes,
            start=max(str(start), l_start), end=str(end), blocked_c_codes=blocked, suspended=suspended))
        triggers.extend(_m_missing_triggers(
            m_reference, l_reference, m_buys, l_buys, history, actual, ace_plan_codes,
            start=max(str(start), l_start), end=str(end), blocked_c_codes=blocked, suspended=suspended))
    return triggers


def m_slippage_stats(live: pd.DataFrame, *, start: str, trades: int, limit_pct: float) -> dict[str, Any]:
    """M最近trades笔已平仓交易的实盘平均双边滑点（%），即成交汇总的total_slippage_bps/100：
    买入均价比开盘价高多少加上卖出均价比规则卖出价低多少（规则卖出价：计划卖出日摸到涨停价−0.01时
    为止盈价，否则为收盘价，见scripts/live_execution_audit.py），正数表示比规则差。

    只算start（ACE+M生效日）起、已平仓、买卖均价和开盘/收盘基准都齐全的M（缺基准时汇总里
    滑点记为0，不能算进去）；满trades笔才判断是否超过limit_pct。
    """

    return slippage_stats(live, legs=(M_LEG,), start=start, trades=trades, limit_pct=limit_pct)


def l_slippage_stats(live: pd.DataFrame, *, start: str, trades: int, limit_pct: float) -> dict[str, Any]:
    """L最近trades笔已平仓交易的实盘平均双边滑点（%），口径同M（ACE+M+L，start=新框架生效日）。"""

    return slippage_stats(live, legs=(L_LEG,), start=start, trades=trades, limit_pct=limit_pct)


def loss_streak_state(complete: pd.DataFrame) -> dict[str, Any]:
    """ACE+M+L连亏降仓状态（日报显示用，不报警）：按实盘已平仓交易的净收益，排序同回放（卖出日、买入日、ACE→L→M）。

    守护进程下单时按本地持仓记录自己算同一条规则（src.daemon.state.closed_trade_net_returns），这里只给人看。
    """

    from src.portfolio_ace_m import ALL_LEGS, fund_family, loss_streak_multiplier

    rows = []
    if complete is not None and len(complete):
        for record in complete.to_dict("records"):
            value = _number(record.get("net_return"))
            exit_date = _date_text(record.get("exit_date"))
            if value is None or not exit_date:
                continue
            leg = _text(record.get("strategy_leg")).upper()
            # 历史成交汇总还包括退役腿。与守护进程计算降仓时选取的策略一致。
            if leg not in ALL_LEGS:
                continue
            rank = {"ACE": 0, L_LEG: 1, M_LEG: 2}[fund_family(leg)]
            rows.append((exit_date, _date_text(record.get("entry_date")), rank, _text(record.get("ts_code")), leg, value))
    rows.sort()
    multiplier = loss_streak_multiplier([r[5] for r in rows])
    recent = [{"exit_date": r[0], "ts_code": r[3], "leg": r[4], "net_return": round(r[5], 6)} for r in rows[-2:]]
    return {"multiplier": multiplier, "recent": recent, "closed_trades": len(rows)}


def ace_slippage_stats(live: pd.DataFrame, *, start: str, trades: int, limit_pct: float) -> dict[str, Any]:
    """A/C合在一起最近trades笔已平仓交易的实盘平均双边滑点（%），口径同M（2026-11-13起）。"""

    return slippage_stats(live, legs=ACE_LEGS, start=start, trades=trades, limit_pct=limit_pct)


def slippage_stats(
    live: pd.DataFrame, *, legs: Sequence[str], start: str, trades: int, limit_pct: float
) -> dict[str, Any]:
    """legs这几条腿合在一起最近trades笔已平仓交易的实盘平均双边滑点（%），口径见m_slippage_stats。"""

    wanted = {str(leg).upper() for leg in legs}
    done = []
    if start and len(live):
        for record in live.to_dict("records"):
            if _text(record.get("strategy_leg")).upper() not in wanted:
                continue
            day = _date_text(record.get("entry_date"))
            if not day or day < str(start) or _text(record.get("execution_status")) != "已平仓":
                continue
            prices = [_positive(record.get(c)) for c in ("entry_vwap", "benchmark_open", "exit_vwap", "benchmark_close")]
            total = _number(record.get("total_slippage_bps"))
            if None in prices or total is None:
                continue
            done.append((day, _text(record.get("ts_code")), total / 100.0))
    done.sort()
    window = done[-int(trades):] if int(trades) > 0 else []
    average = sum(pct for _day, _code, pct in window) / len(window) if window else None
    return {
        "completed": len(done),
        "trades": int(trades),
        "limit_pct": float(limit_pct),
        "average_pct": average,
        "window": [{"entry_date": day, "ts_code": code, "slippage_pct": round(pct, 4)} for day, code, pct in window],
        "triggered": bool(int(trades) > 0 and len(window) >= int(trades) and average > float(limit_pct)),
    }


def m_slippage_triggers(stats: Mapping[str, Any] | None) -> list[ReviewTrigger]:
    """M实盘滑点超过报警线：回测按双边0.2%，双边约3%~4%时加M就不如只用ACE。"""

    if not stats or not stats.get("triggered"):
        return []
    window = list(stats.get("window") or [])
    return [ReviewTrigger(
        "m_slippage", "实盘执行",
        "M最近%d笔（%s~%s买入）实盘平均双边滑点%+.2f%%，超过报警线%.1f%%；回测按双边0.2%%，"
        "双边约3%%~4%%时加M就不如只用ACE，请查竞价和补单的成交价" % (
            len(window), window[0]["entry_date"], window[-1]["entry_date"],
            float(stats["average_pct"]), float(stats["limit_pct"])),
    )]


def l_slippage_triggers(stats: Mapping[str, Any] | None) -> list[ReviewTrigger]:
    """L实盘滑点超过报警线（ACE+M+L）：L买卖都在开盘和收盘，回测按双边0.2%。"""

    if not stats or not stats.get("triggered"):
        return []
    window = list(stats.get("window") or [])
    return [ReviewTrigger(
        "l_slippage", "实盘执行",
        "L最近%d笔（%s~%s买入）实盘平均双边滑点%+.2f%%，超过报警线%.1f%%；回测按双边0.2%%，"
        "请查竞价和补单的成交价" % (
            len(window), window[0]["entry_date"], window[-1]["entry_date"],
            float(stats["average_pct"]), float(stats["limit_pct"])),
    )]


def ace_slippage_triggers(stats: Mapping[str, Any] | None) -> list[ReviewTrigger]:
    """A/C实盘滑点超过报警线：ACE比M更怕滑点（回放里双边每多0.5%，只用ACE的样本外月均约少1.1个百分点）。"""

    if not stats or not stats.get("triggered"):
        return []
    window = list(stats.get("window") or [])
    return [ReviewTrigger(
        "ace_slippage", "实盘执行",
        "A/C最近%d笔（%s~%s买入）实盘平均双边滑点%+.2f%%，超过报警线%.1f%%；回测按双边0.2%%，"
        "双边1.2%%时只用ACE的样本外月均少一半、约2.2%%时不再赚钱，请查竞价和补单的成交价" % (
            len(window), window[0]["entry_date"], window[-1]["entry_date"],
            float(stats["average_pct"]), float(stats["limit_pct"])),
    )]


def pool_coverage_triggers(
    signal_date: str, pool_rows: int, limit_up_count: float | None, *, min_ratio: float, min_limit_up: float
) -> list[ReviewTrigger]:
    """研究池里信号日的涨停股只剩全市场涨停数的一小部分：数据多半出错，A/C会悄悄不出信号。

    2020-01~04-20封单金额放大1000倍时这个比例在0~3%，当时的A/C/E/M连续94个交易日没有一个信号，
    逐笔对账、因子健康都不会报（实盘和规则回放用同一份坏数据）。此后1589个交易日比例最低32%、中位81%。
    全市场涨停不到min_limit_up只时比例太不稳，不判断。
    """

    if limit_up_count is None or not float(limit_up_count) >= float(min_limit_up):
        return []
    ratio = float(pool_rows) / float(limit_up_count)
    if ratio >= float(min_ratio):
        return []
    return [ReviewTrigger(
        "pool_coverage", "数据",
        "%s研究池只有%d只涨停股，全市场%d只（%.0f%%，报警线%.0f%%；数据正常时最低32%%、中位81%%），"
        "数据可能出错，A/C会悄悄不出信号，请先查数据" % (
            signal_date, int(pool_rows), int(float(limit_up_count)), ratio * 100, float(min_ratio) * 100),
    )]


def signal_drought_triggers(signals: Mapping[str, Any] | None, *, line: int) -> list[ReviewTrigger]:
    """A/C计划、M候选（新框架含L首选）全部断流超过line个行动日，不管停不停手。

    2020-04-21以后研究回放里最长只有22个行动日完全没有信号（生产数据回放21天，到2024-02-21）；更早那94天是数据错误造成的。
    断流时实盘和规则回放一样“没有交易”，逐笔对账显示一致，所以要单独看。
    """

    if not signals or signals.get("gap") is None or int(signals["gap"]) <= int(line):
        return []
    last = dict(signals.get("last") or {})
    report_legs = REPORT_LEGS + (L_LEG,) if L_LEG in last else REPORT_LEGS
    names = "A/C和M、L" if L_LEG in last else "A/C和M"
    legs = "、".join("%s %s" % (leg, last[leg] or "无") for leg in report_legs if leg in last)
    return [ReviewTrigger(
        "signal_drought", "数据",
        "%s已连续%d个行动日没有选出一只股票（最近一次%s，历史最长%d天）：先查数据和程序，"
        "都正常才是行情让条件长期不满足。各腿最近一次：%s" % (
            names, int(signals["gap"]), signals.get("last_any") or "无", int(line), legs),
    )]


def m_early_triggers(recent: Mapping[str, Any] | None) -> list[ReviewTrigger]:
    return leg_early_triggers(recent, M_LEG)


def l_early_triggers(recent: Mapping[str, Any] | None) -> list[ReviewTrigger]:
    """L早期提醒（ACE+M+L，初级，只推送）：ACE+M+L回放里L按规则连亏超过上线前最长、或最近N笔连乘低于上线前最差。"""

    return leg_early_triggers(recent, L_LEG)


def m_solo_early_triggers(recent: Mapping[str, Any] | None) -> list[ReviewTrigger]:
    """M单独按规则的早期提醒（2026-12-10用户同意，初级，只推送）：新框架里M只在ACE空闲时开，组合回放里的M常常
    几个月不开、上面的M早期提醒跟着停住；这里按M自己的规则单独走（不管ACE、L占不占用），连亏超过上线前最长、
    或最近N笔连乘低于上线前最差就提醒。键是m_solo_early:*，和组合内M的m_early:*分开登记复核。"""

    return leg_early_triggers(recent, M_LEG, prefix="m_solo_early",
                              subject="M单独按规则（不管ACE、L占不占用，候选里第一只买得进的就买）",
                              tail="组合里M只在ACE空闲时开，这条看的是M信号本身；先查数据和行情，再看M本身；"
                                   "M规则年中不调，留还是撤在年度复核决定")


def below_historical_line(value: float, line: float) -> bool:
    """收益连乘和成本净值在复算时可能相差几个浮点尾数。显示时才按百分比取整。"""
    return value < line and not math.isclose(value, line, rel_tol=0.0, abs_tol=1e-12)


def leg_early_triggers(recent: Mapping[str, Any] | None, leg: str, *, prefix: str = "", subject: str = "",
                       tail: str = "") -> list[ReviewTrigger]:
    """M、L早期提醒（M 2026-11-24用户要求；L 2026-11-26随ACE+M+L），初级，只推送：按规则回放走出上线前的历史范围。

    M的两条线取2019-12-02~2026-11-10回放里M的历史极值（连亏最长5笔、最近10笔连乘最差-36.16%），
    上线前一次都没触发过；比“最近12个月转负”（中级）早得多。只提醒去查执行、数据、行情和策略本身，
    不改规则、不影响交易，去留仍在年度复核决定。recent["replay"]是回放名称（缺省ACE+M）。
    prefix、subject、tail给“M单独按规则”用（键名前缀、主语、结尾的处理说明），缺省是组合回放里的写法。
    """

    if not recent:
        return []
    found: list[ReviewTrigger] = []
    replay = str(recent.get("replay") or "ACE+M")
    prefix = prefix or "%s_early" % leg.lower()
    subject = subject or "%s按规则（%s回放）" % (leg, replay)
    tail = tail or "先查执行、数据和行情，再看%s本身；%s规则年中不调，留还是撤在年度复核决定" % (leg, leg)
    streak, line = int(recent.get("streak", 0) or 0), int(recent.get("max_loss_streak", 0) or 0)
    if line > 0 and streak > line:
        found.append(ReviewTrigger(
            "%s:streak" % prefix, leg,
            "%s已连续亏损%d笔（%s起，最近一笔%s），超过上线前历史最长%d笔：%s" % (
                subject, streak, recent.get("streak_from") or "无", recent.get("as_of") or "无", line, tail),
        ))
    value = recent.get("window_return")
    worst = recent.get("worst_window_return")
    if value is not None and worst is not None and below_historical_line(float(value), float(worst)):
        found.append(ReviewTrigger(
            "%s:window" % prefix, leg,
            "%s最近%d笔连乘%+.1f%%（%s~%s买入），低于上线前历史最差%+.1f%%：%s" % (
                subject, int(recent.get("window_trades", 10)), float(value) * 100,
                recent.get("window_from") or "无", recent.get("as_of") or "无", float(worst) * 100, tail),
        ))
    return found


def check_failure_trigger(name: str, error: BaseException | str) -> ReviewTrigger:
    """某项检查自己算失败：等于这一项今天没有被检查，必须让用户知道。"""

    return ReviewTrigger(
        f"check_failed:{name}", "检查失效",
        f"{name}没算成（{error}），这一项今天没有被检查",
        action=CHECK_REPAIR_ACTION,
    )


def _open_days_between(open_dates: Sequence[str], after: str, through: str) -> int:
    return sum(1 for date in open_dates if after < str(date) <= through)


def active_acknowledgements(entries: Iterable[Mapping[str, Any]] | None, today: str) -> dict[str, str]:
    """配置里登记的“已复核、仍在观察”条件；过了recheck_by日期自动失效、恢复提醒。"""

    result: dict[str, str] = {}
    today_compact = str(today).replace("-", "")
    for entry in entries or []:
        key = str(entry.get("key", "") or "")
        recheck_by = str(entry.get("recheck_by", "") or "").replace("-", "")
        if not key or not recheck_by or today_compact >= recheck_by:
            continue
        result[key] = (
            f"{entry.get('reviewed_on', '')}已复核：{entry.get('conclusion', '')}"
            f"（{entry.get('recheck_by', '')}前不重复提醒）"
        )
    return result


def plan_push(
    triggers: Sequence[ReviewTrigger],
    state: Mapping[str, Any],
    *,
    today: str,
    open_dates: Sequence[str],
    remind_every_open_days: int,
    acknowledged: Mapping[str, str] | None = None,
) -> PushPlan:
    """决定今天推什么；返回的state只在推送成功（或无需推送）后才应写回。

    已登记复核的条件不单独提醒，但其他条件推送时附在末尾；新增条件立即推送，
    持续中的条件每remind_every_open_days个交易日重复一次，全部解除时推送一次。
    """

    acknowledged = dict(acknowledged or {})
    previous = {str(key) for key in state.get("active_keys", [])}
    first_seen = {str(k): str(v) for k, v in (state.get("first_seen", {}) or {}).items()}
    pending = [trigger for trigger in triggers if trigger.key not in acknowledged]
    watched = [trigger for trigger in triggers if trigger.key in acknowledged]
    keys = {trigger.key for trigger in pending}
    new_keys = keys - previous
    last_alert = str(state.get("last_alert_date", "") or "")
    next_first_seen = {key: first_seen.get(key, today) for key in keys}
    base_state = {"active_keys": sorted(keys), "first_seen": next_first_seen, "last_alert_date": last_alert}

    if not keys:
        if previous:
            return PushPlan(
                "cleared",
                "✅ 方案甲临时复核条件已全部解除",
                f"截至{today}，此前提醒的{len(previous)}项条件都已解除或已登记复核；周报照常跟踪。",
                {"active_keys": [], "first_seen": {}, "last_alert_date": last_alert},
            )
        return PushPlan("", "", "", base_state)

    due = not last_alert or _open_days_between(open_dates, last_alert, today) >= remind_every_open_days
    if not new_keys and not due:
        return PushPlan("", "", "", base_state)

    ordered = sorted(pending, key=lambda t: (-t.tier, not t.requires_review, t.key not in new_keys, t.key))
    lines = []
    for index, trigger in enumerate(ordered, 1):
        tag = "新" if trigger.key in new_keys else f"自{next_first_seen[trigger.key]}起"
        lines.append(f"{index}.【{trigger.category}·{tag}】{trigger.detail}")
    actions = []
    for trigger in ordered:
        if trigger.action not in actions:
            actions.append(trigger.action)
    needs_review = any(trigger.requires_review for trigger in pending)
    tier = max(trigger.tier for trigger in pending)
    scopes = "、".join(dict.fromkeys(t.scope for t in ordered if t.tier == tier and t.scope))
    if tier >= 3:
        title = (
            f"⛔ 终极警告：程序和策略已经走坏，建议停止交易、优化策略（{scopes}）"
            if new_keys
            else f"⛔ 仍是终极警告：建议停止交易、优化策略（{scopes}）"
        )
    elif tier == 2:
        title = (
            f"⚠️ 中级警告：{scopes}需要策略复核"
            if new_keys
            else f"⚠️ 仍有中级警告：{scopes}需要策略复核"
        )
    elif needs_review:
        title = (
            f"🚨 请发起甲·临时复核：{len(keys)}项触发"
            if new_keys
            else f"🚨 仍需甲·临时复核：{len(keys)}项条件持续中"
        )
    else:
        title = f"📝 方案甲需记录事项：{len(keys)}项"
    body = "；".join(lines) + "。处理：" + "；".join(actions) + "。"
    if tier >= 3:
        body += FINAL_STANDARD + "。系统不会自己停止交易。"
    if watched:
        body += "另有已复核、仍在观察：" + "；".join(
            f"{trigger.detail}（{acknowledged[trigger.key]}）" for trigger in watched
        ) + "。"
    return PushPlan(
        "alert" if new_keys else "reminder",
        title,
        body,
        {**base_state, "last_alert_date": today},
    )
