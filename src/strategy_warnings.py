"""方案甲三级警告（2026-11-13用户要求）：策略什么时候算走坏、该优化哪一部分。

- 初级（临时复核）：src.review_triggers 里原有的条件，出现异常先查原因，交易照常；
- 中级（策略复核）：按规则回放确认某一部分变差、超出历史正常范围，要研究优化，交易照常；
- 终极（建议停止交易、优化策略）：比历史上最差还差，或现行版本已不满足自己的上线硬门槛，
  或中级警告60个交易日没有处理。只推送和在终端打印，**不自动停止任何程序**，停不停由用户决定。

每条警告写明范围：某个策略（A/C腿、M、L）、全部策略（两个及以上策略同时变差，或ACE选股整体）、
整体组合（仓位分配与ACE+M的组合方式）。所有判定都用规则回放（不受实盘成交影响）；阈值在
config/config.json 的 strategy_warnings，由2019-12-02~2026-11-10的回放算出后冻结
（方法见docs/equity_curve_stop.md第九节第8小节），换版时按新版本重算。

另外只有这里同时拿得到A/C计划和M候选，所以“信号断流”（初级，src.review_triggers.signal_drought_triggers）
也在这里算：不管停不停手，规则连续多少个行动日没有选出一只股票。
M早期提醒（初级，2026-11-24用户要求，src.review_triggers.m_early_triggers）也在这里算：ACE+M回放里M
按规则连亏超过上线前最长、或最近10笔连乘低于上线前最差（strategy_warnings.m_early），只推送，不影响交易。
M单独按规则（初级，2026-12-10用户同意，src.review_triggers.m_solo_early_triggers）：新框架里M只在ACE空闲时开，
组合回放里的M常常几个月一笔不开，上面的M早期提醒跟着停住、看不到M信号本身变差；这里另按M自己的规则单独走一遍
（不管ACE、L占不占用），同样两条线（strategy_warnings.ace_m_l.m_solo_early），只推送，不影响交易、不改M规则。
2026-12-23年度复核（用户同意）起，新框架M的中级警告（最近12个月转负）和日报“策略体检”的M也看这份单独回放：组合内的
“最近12个月”以最后一笔为终点，M几个月不开仓时停在旧数字上，既会误报也会漏报。旧框架ACE+M仍看组合内。
"""
from __future__ import annotations

import datetime as dt
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import pandas as pd

from src.portfolio_ace_m import (
    ACE_STATIC_LEGS,
    FRAMEWORK_ACE_M,
    FRAMEWORK_ACE_M_L,
    L_LEG,
    REPORT_LEGS,
    portfolio_framework,
    report_legs,
)
from src.review_triggers import (
    FINAL_STANDARD,
    ReviewTrigger,
    below_historical_line,
    l_early_triggers,
    m_early_triggers,
    m_solo_early_triggers,
    signal_drought_triggers,
)
from src.suspended_holding import DailySuspensions
from src.trading_fees import stamp_tax_rate_for_date

TIER_MIDDLE = 2
TIER_FINAL = 3
LEGS = ACE_STATIC_LEGS
FACTOR_HEALTH_LEGS = ACE_STATIC_LEGS  # M的候选一年只有几十只，按因子健康的样本要求一个月都判不了，不算
SCOPE_NAMES = {"A": "A腿", "C": "C腿", "M": "M", "L": "L", "ALL": "全部策略", "COMBO": "整体组合"}
COMBO_NAMES = {FRAMEWORK_ACE_M: "ACE+M", FRAMEWORK_ACE_M_L: "ACE+M+L"}
# ACE+M+L 新框架（2026-11-26）的阈值放在 strategy_warnings.ace_m_l，按新框架的生产回放算出后冻结（换版时重算）；
# 这几项覆盖上一层的同名项。新框架打开而这一段没配置时三级警告报“没算成”，不拿现行框架的阈值凑合。
FRAMEWORK_OVERRIDE_KEYS = ("middle", "final", "reference", "m_early", "l_early", "m_solo_early", "signal_gap_days",
                           "relative_days",
                           "replay_start")
FRAMEWORK_REQUIRED_FIELDS = {
    "middle": ("M", "L", "combo_drawdown"),
    "final": ("A", "C", "shadow_drawdown", "combo_drawdown"),
    "reference": ("middle_M", "middle_L", "relative_history"),
    "m_early": ("window_trades", "max_loss_streak", "worst_window_return"),
    "l_early": ("window_trades", "max_loss_streak", "worst_window_return"),
    "m_solo_early": ("window_trades", "max_loss_streak", "worst_window_return"),
}
MIDDLE_CATEGORY = "中级·策略复核"
FINAL_CATEGORY = "终极·建议停止交易"
MIDDLE_ACTION = "请在Claude发送：甲·策略复核（%s）"
FINAL_ACTION = "建议先暂停交易（虚拟机运行 py -3.11 stop_windows.py），再在Claude发送：甲·强制优化（%s）"


@dataclass(frozen=True)
class WarningSettings:
    enabled: bool = False
    replay_start: str = "20191202"
    window_days: int = 365
    min_trades: int = 10
    trade_cost: float = 0.002
    factor_health_months: int = 4
    relative_window: int = 252
    relative_days: int = 20
    escalate_open_days: int = 60
    signal_gap_days: int = 22
    middle: Mapping[str, float] = field(default_factory=dict)
    final: Mapping[str, float] = field(default_factory=dict)
    reference: Mapping[str, Any] = field(default_factory=dict)
    m_early: Mapping[str, Any] = field(default_factory=dict)
    l_early: Mapping[str, Any] = field(default_factory=dict)
    m_solo_early: Mapping[str, Any] = field(default_factory=dict)
    framework: str = FRAMEWORK_ACE_M


def _validate_framework_warning_override(override: Mapping[str, Any]) -> None:
    """新框架冻结块必须完整，缺线或缺说明都报检查失败，不能继承旧框架的值。"""

    missing = [key for key in ("signal_gap_days", "relative_days") if override.get(key) is None]
    for block, keys in FRAMEWORK_REQUIRED_FIELDS.items():
        item = override.get(block)
        if not isinstance(item, Mapping):
            missing.append(block)
            continue
        for key in keys:
            if item.get(key) is None or (block == "reference" and not str(item[key]).strip()):
                missing.append("%s.%s" % (block, key))
            elif block != "reference" and not math.isfinite(float(item[key])):
                raise ValueError("冻结预警线无效：%s.%s" % (block, key))
    if missing:
        raise ValueError("strategy_warnings.ace_m_l冻结配置不完整：%s" % "、".join(missing))


def load_warning_settings(config: Mapping[str, Any]) -> WarningSettings:
    section = dict(config.get("strategy_warnings", {}) or {})
    framework = portfolio_framework(config)
    if framework == FRAMEWORK_ACE_M_L and section.get("enabled", False):
        override = section.get("ace_m_l")
        if not isinstance(override, Mapping) or not override:
            raise ValueError("组合框架是ACE+M+L，但strategy_warnings.ace_m_l（新框架的冻结阈值）没有配置")
        _validate_framework_warning_override(override)
        section.update({k: override[k] for k in FRAMEWORK_OVERRIDE_KEYS if k in override})
    return WarningSettings(
        enabled=bool(section.get("enabled", False)),
        replay_start=str(section.get("replay_start", "20191202")),
        window_days=int(section.get("window_days", 365)),
        min_trades=int(section.get("min_trades", 10)),
        trade_cost=float(section.get("trade_cost", 0.002)),
        factor_health_months=int(section.get("factor_health_months", 4)),
        relative_window=int(section.get("relative_window", 252)),
        relative_days=int(section.get("relative_days", 20)),
        escalate_open_days=int(section.get("escalate_open_days", 60)),
        signal_gap_days=int(section.get("signal_gap_days", 22)),
        middle={str(k): float(v) for k, v in dict(section.get("middle", {}) or {}).items()},
        final={str(k): float(v) for k, v in dict(section.get("final", {}) or {}).items()},
        reference=dict(section.get("reference", {}) or {}),
        m_early=dict(section.get("m_early", {}) or {}),
        l_early=dict(section.get("l_early", {}) or {}),
        m_solo_early=dict(section.get("m_solo_early", {}) or {}),
        framework=framework,
    )


def _truthy(value: Any) -> bool:
    return str(value).strip().lower() in ("true", "1", "1.0")


def leg_trades(legs: Mapping[str, pd.DataFrame], *, cost: float) -> dict[str, list[tuple[str, float]]]:
    """A/C各腿单独按规则做（每个成立、结果已知的计划都做，不管别的腿占不占用），每笔扣cost。"""

    result: dict[str, list[tuple[str, float]]] = {}
    for leg in LEGS:
        frame = legs.get(leg)
        rows: list[tuple[str, float]] = []
        if frame is not None and not frame.empty:
            for record in frame.to_dict("records"):
                if not (_truthy(record.get("position_opened")) and _truthy(record.get("outcome_observable"))
                        and str(record.get("status")) == "OK"):
                    continue
                value = float(record.get("stock_return_before_fees"))
                if value == value:
                    rows.append((str(record["action_date"]), value - float(cost)))
        result[leg] = sorted(rows)
    return result


def trailing_return(trades: Sequence[tuple[str, float]], *, window_days: int, min_trades: int) -> dict[str, Any]:
    """截至最后一笔的最近window_days天逐笔复利；不足min_trades笔时value为None。"""

    if not trades:
        return {"value": None, "trades": 0, "as_of": ""}
    ordered = sorted(trades)
    last = ordered[-1][0]
    since = (dt.datetime.strptime(last, "%Y%m%d") - dt.timedelta(days=int(window_days))).strftime("%Y%m%d")
    window = [ret for day, ret in ordered if since < day <= last]
    value = None
    if len(window) >= int(min_trades):
        value = 1.0
        for ret in window:
            value *= 1.0 + ret
        value -= 1.0
    return {"value": value, "trades": len(window), "as_of": last}


def m_recent_stats(trades: Sequence[tuple[str, float]], early: Mapping[str, Any],
                   replay: str = "") -> dict[str, Any] | None:
    """M早期提醒用的近况：当前连亏笔数（收益<0）和最近window_trades笔逐笔连乘，连同冻结线一起返回。

    没配置m_early时返回None（不算、不提醒）。“最近N笔”不足N笔时window_return为None。
    """

    if not early:
        return None
    window = int(early.get("window_trades", 10))
    ordered = sorted(trades)
    streak = 0
    for _day, ret in reversed(ordered):
        if ret < 0:
            streak += 1
        else:
            break
    recent = ordered[-window:] if window > 0 else []
    window_return = None
    if window > 0 and len(recent) >= window:
        window_return = 1.0
        for _day, ret in recent:
            window_return *= 1.0 + ret
        window_return -= 1.0
    result = {
        "streak": streak,
        "streak_from": ordered[-streak][0] if streak else "",
        "window_trades": window,
        "window_return": window_return,
        "window_from": recent[0][0] if window_return is not None else "",
        "as_of": ordered[-1][0] if ordered else "",
        "trades": len(ordered),
        "max_loss_streak": int(early.get("max_loss_streak", 0)),
        "worst_window_return": float(early.get("worst_window_return", -1.0)),
    }
    if replay:
        result["replay"] = replay
    return result


def m_solo_trades(
    days: Sequence[str],
    m_candidates: Mapping[str, Sequence[str]],
    m_outcome: Callable[[str, str], Any],
    *,
    commission_rate: float,
    transfer_rate: float,
    stamp_schedule: Sequence[Mapping[str, Any]] | None = None,
) -> list[tuple[str, float]]:
    """M单独按规则的逐笔（买入日, 净收益）：不管ACE、L占不占用，同一时间最多1只；有候选的日子按排名取第一只
    买得进的（与组合回放里M的选法相同），买入后到卖出日（含）不开新仓。

    收益=m_outcome的个股收益（开盘买、第一个收盘没跌停的日子收盘卖，买卖各含滑点）再扣佣金、过户费和卖出日的
    印花税；按比例扣、不计最低佣金（与本金无关）。
    """

    from src.ace_m_replay import UnsettledReplayOutcome, replay_outcome_as_of

    rows: list[tuple[str, float]] = []
    held_until = ""
    cutoff = str(days[-1]) if len(days) else ""
    for day in days:
        day = str(day)
        if held_until and day <= held_until:
            continue
        for code in m_candidates.get(day, []) or []:
            result = replay_outcome_as_of(m_outcome(str(code), day), day, cutoff)
            if result is None:
                continue
            if isinstance(result, UnsettledReplayOutcome):
                if result.entry_price is not None:
                    held_until = cutoff
                break
            exit_date, _entry, stock_return = result
            buy_cost = 1.0 + commission_rate + transfer_rate
            sell = (1.0 + float(stock_return)) * (
                1.0 - commission_rate - transfer_rate - stamp_tax_rate_for_date(str(exit_date), stamp_schedule))
            rows.append((day, sell / buy_cost - 1.0))
            held_until = str(exit_date)
            break
    return rows


def drawdown(series: pd.Series) -> dict[str, Any]:
    """当前回撤（相对此前最高点）及最近一次到达最高点的日子。"""

    if series is None or series.empty:
        return {"value": None, "peak": "", "as_of": ""}
    values = series.astype(float)
    top = float(values.max())
    peak = values[values == top].index[-1]
    return {"value": float(values.iloc[-1] / top - 1), "peak": str(peak), "as_of": str(values.index[-1])}


def relative_behind(live: pd.Series, base: pd.Series, *, window: int) -> dict[str, Any]:
    """ACE+M与只用ACE的最近window个交易日收益之比；返回最新相对收益和末尾连续落后的交易日数。"""

    joined = pd.concat([live.astype(float), base.astype(float)], axis=1, keys=["live", "base"]).dropna()
    if len(joined) <= window:
        return {"value": None, "days_behind": 0, "as_of": ""}
    rel = (joined["live"] / joined["live"].shift(window)) / (joined["base"] / joined["base"].shift(window)) - 1
    rel = rel.dropna()
    behind = 0
    for value in reversed(rel.tolist()):
        if value < 0:
            behind += 1
        else:
            break
    return {"value": float(rel.iloc[-1]), "days_behind": behind, "as_of": str(rel.index[-1])}


def warning_shadow_as_of(shadow: Mapping[str, Any], day: str) -> Mapping[str, Any]:
    """复查历史日报时，只给统计层当日收盘已知的结果。保持原始计划和交易门禁输入不变。"""
    nav = shadow["nav"]
    if nav.empty or str(nav.index[-1]) <= day:
        return shadow
    from src.equity_curve_stop import shadow_executions

    # 影子账把整笔收益记在买入日。截止日还未平仓的交易只保留占仓，不能算入收益。
    visible = nav.loc[nav.index.astype(str) <= day].copy()
    for entry, exit_day in shadow_executions(shadow["detail"]):
        if entry <= day < exit_day:
            start = visible.index.get_loc(entry)
            visible.iloc[start:] = visible.iloc[start - 1] if start else 1.0
            break
    legs = {}
    for leg, frame in shadow["legs"].items():
        if frame is None or frame.empty:
            legs[leg] = frame
            continue
        rows = frame.loc[frame["action_date"].astype(str) <= day].copy()
        if not rows.empty:
            pending = rows["exit_date"].astype(str) > day
            rows.loc[pending, "outcome_observable"] = False
        legs[leg] = rows
    return dict(shadow, nav=visible, legs=legs)


def compute_metrics(
    shadow: Mapping[str, Any],
    health: Mapping[str, Mapping[str, Any]] | None,
    live_equity: pd.Series,
    ace_equity: pd.Series,
    live_trades: pd.DataFrame,
    settings: WarningSettings,
    m_solo: Sequence[tuple[str, float]] = (),
) -> dict[str, Any]:
    """三级警告用到的全部数值（也写进状态文件和周报）。

    m_solo：M单独按规则的逐笔（m_solo_trades），只有新框架用：M的“最近12个月”看它，不看组合内的M。
    """

    legs = leg_trades(shadow["legs"], cost=settings.trade_cost)
    metrics: dict[str, Any] = {"legs": {}}
    for leg in LEGS:
        metrics["legs"][leg] = trailing_return(legs[leg], window_days=settings.window_days,
                                               min_trades=settings.min_trades)
    new = settings.framework == FRAMEWORK_ACE_M_L
    replay_name = COMBO_NAMES[FRAMEWORK_ACE_M_L] if new else ""

    def family_rows(family: str) -> list[tuple[str, float]]:
        if live_trades is None or live_trades.empty:
            return []
        part = live_trades[live_trades["family"] == family]
        return sorted(zip(part["action_date"].astype(str), part["ret"].astype(float)))

    m_rows = family_rows("M")
    metrics["legs"]["M"] = trailing_return(m_solo if new else m_rows, window_days=settings.window_days,
                                           min_trades=settings.min_trades)
    m_recent = m_recent_stats(m_rows, settings.m_early, replay_name)
    if m_recent is not None:
        metrics["m_recent"] = m_recent
    if new:
        l_rows = family_rows(L_LEG)
        metrics["legs"][L_LEG] = trailing_return(l_rows, window_days=settings.window_days,
                                                 min_trades=settings.min_trades)
        l_recent = m_recent_stats(l_rows, settings.l_early, replay_name)
        if l_recent is not None:
            metrics["l_recent"] = l_recent
        metrics["framework"] = FRAMEWORK_ACE_M_L
    health = dict(health or {})
    metrics["factor_health"] = {
        leg: {"months_below": int((health.get(leg) or {}).get("months_below", 0) or 0),
              "value": (health.get(leg) or {}).get("value"), "line": (health.get(leg) or {}).get("line")}
        for leg in FACTOR_HEALTH_LEGS
    }
    metrics["shadow_drawdown"] = drawdown(shadow["nav"])
    metrics["combo_drawdown"] = drawdown(live_equity)
    metrics["combo_relative"] = relative_behind(live_equity, ace_equity, window=settings.relative_window)
    return metrics


def signal_activity(legs: Mapping[str, pd.DataFrame], m_candidates: Mapping[str, Sequence[str]],
                    days: Sequence[str], l_picks: Mapping[str, Sequence[str]] | None = None) -> dict[str, Any]:
    """A/C计划与M候选（新框架再加L首选）最近一次出现的行动日，和最近一次之后又过了几个行动日（不管停不停手）。"""

    days = [str(d) for d in days]
    last: dict[str, str] = {}
    for leg in LEGS:
        frame = legs.get(leg)
        seen = set()
        if frame is not None and not frame.empty and "action_date" in frame.columns:
            seen = {str(d) for d in frame["action_date"]}
        hits = [d for d in days if d in seen]
        last[leg] = hits[-1] if hits else ""
    hits = [d for d in days if m_candidates.get(d)]
    last["M"] = hits[-1] if hits else ""
    if l_picks is not None:
        hits = [d for d in days if l_picks.get(d)]
        last[L_LEG] = hits[-1] if hits else ""
    last_any = max(last.values())
    return {"last": last, "last_any": last_any, "gap": sum(1 for d in days if d > last_any) if days else None,
            "as_of": days[-1] if days else ""}


def _pct(value: float) -> str:
    return "%+.1f%%" % (value * 100)


def _trigger(tier: int, scope: str, key: str, detail: str) -> ReviewTrigger:
    name = SCOPE_NAMES.get(scope, scope)
    if tier >= TIER_FINAL:
        return ReviewTrigger(key, FINAL_CATEGORY, detail, action=FINAL_ACTION % name, tier=TIER_FINAL, scope=name)
    return ReviewTrigger(key, MIDDLE_CATEGORY, detail, action=MIDDLE_ACTION % name, tier=TIER_MIDDLE, scope=name)


def warning_triggers(metrics: Mapping[str, Any], settings: WarningSettings) -> list[ReviewTrigger]:
    """按冻结阈值判出中级、终极警告（不含“中级拖着不处理”的升级，见 escalate）。"""

    middle, final, reference = settings.middle, settings.final, settings.reference
    triggers: list[ReviewTrigger] = []
    middle_scopes: list[str] = []
    final_scopes: list[str] = []
    for leg in FACTOR_HEALTH_LEGS:
        item = metrics["factor_health"].get(leg) or {"months_below": 0}
        if item["months_below"] >= settings.factor_health_months:
            middle_scopes.append(leg)
            # A、C沿用warn2:leg:A/C（已登记复核用的就是这个键）
            key = "warn2:leg:%s" % leg
            triggers.append(_trigger(TIER_MIDDLE, leg, key,
                "%s腿选股条件的优势已连续%d个月低于冻结线（中级线：连续%d个月；临时复核是2个月）" % (
                    leg, item["months_below"], settings.factor_health_months)))
    legs_to_check = report_legs(settings.framework)
    combo_name = COMBO_NAMES.get(settings.framework, "ACE+M")
    for leg in legs_to_check:
        item = metrics["legs"].get(leg)
        if item is None:
            continue
        value = item["value"]
        if value is None:
            continue
        label = "%s腿单独按规则" % leg if leg not in ("M", L_LEG) else "%s按规则" % leg
        if leg == "M" and settings.framework == FRAMEWORK_ACE_M_L:
            label = "M单独按规则（不管ACE、L占不占用）"
        if leg in final and below_historical_line(value, final[leg]):
            final_scopes.append(leg)
            triggers.append(_trigger(TIER_FINAL, leg, "warn3:leg:%s" % leg,
                "%s最近12个月收益%s（%d笔，截至%s），低于历史最差%s" % (
                    label, _pct(value), item["trades"], item["as_of"], _pct(final[leg]))))
        elif leg in middle and value < middle[leg]:
            middle_scopes.append(leg)
            note = reference.get("middle_%s" % leg, "")
            triggers.append(_trigger(TIER_MIDDLE, leg, "warn2:leg:%s" % leg,
                "%s最近12个月收益%s（%d笔，截至%s），低于中级线%s%s" % (
                    label, _pct(value), item["trades"], item["as_of"], _pct(middle[leg]),
                    "（%s）" % note if note else "")))
    middle_scopes = sorted(set(middle_scopes), key=legs_to_check.index)
    if len(middle_scopes) >= 2:
        names = "、".join(SCOPE_NAMES[s] for s in middle_scopes)
        triggers.append(_trigger(TIER_MIDDLE, "ALL", "warn2:all", "%s同时到中级警告" % names))
    if len(final_scopes) >= 2:
        names = "、".join(SCOPE_NAMES[s] for s in final_scopes)
        triggers.append(_trigger(TIER_FINAL, "ALL", "warn3:all", "%s同时到终极警告" % names))
    shadow = metrics["shadow_drawdown"]
    if (shadow["value"] is not None and "shadow_drawdown" in final
            and below_historical_line(shadow["value"], final["shadow_drawdown"])):
        triggers.append(_trigger(TIER_FINAL, "ALL", "warn3:all:shadow",
            "ACE影子账（A/C选股、从不停手）自%s回撤%s，超过历史最深%s" % (
                shadow["peak"], _pct(shadow["value"]), _pct(final["shadow_drawdown"]))))
    combo = metrics["combo_drawdown"]
    if combo["value"] is not None:
        if "combo_drawdown" in final and combo["value"] < final["combo_drawdown"]:
            triggers.append(_trigger(TIER_FINAL, "COMBO", "warn3:combo",
                "%s按现行规则和仓位回放，自%s回撤%s，超过现行版本的上线硬门槛%s" % (
                    combo_name, combo["peak"], _pct(combo["value"]), _pct(final["combo_drawdown"]))))
        elif "combo_drawdown" in middle and below_historical_line(combo["value"], middle["combo_drawdown"]):
            triggers.append(_trigger(TIER_MIDDLE, "COMBO", "warn2:combo:drawdown",
                "%s按现行规则和仓位回放，自%s回撤%s，超过历史最深%s" % (
                    combo_name, combo["peak"], _pct(combo["value"]), _pct(middle["combo_drawdown"]))))
    relative = metrics["combo_relative"]
    if relative["value"] is not None and relative["days_behind"] >= settings.relative_days:
        triggers.append(_trigger(TIER_MIDDLE, "COMBO", "warn2:combo:relative",
            "%s最近12个月收益比只用ACE（同版判定，停手不开仓）低%.1f%%，已连续%d个交易日落后（中级线：连续%d个交易日%s）" % (
                combo_name, abs(relative["value"]) * 100, relative["days_behind"], settings.relative_days,
                "；%s" % reference["relative_history"] if reference.get("relative_history") else "")))
    return triggers


def escalate(
    triggers: Sequence[ReviewTrigger],
    state: Mapping[str, Any],
    *,
    acknowledged: Mapping[str, str],
    today: str,
    open_dates: Sequence[str],
    open_days: int,
) -> list[ReviewTrigger]:
    """中级警告持续open_days个交易日仍未登记复核结论：另加一条同范围的终极警告。"""

    first_seen = {str(k): str(v) for k, v in (state.get("first_seen", {}) or {}).items()}
    dates = sorted(str(d) for d in open_dates)
    extra = []
    for trigger in triggers:
        if getattr(trigger, "tier", 1) != TIER_MIDDLE or trigger.key in acknowledged:
            continue
        since = first_seen.get(trigger.key, "")
        if not since:
            continue
        waited = sum(1 for d in dates if since < d <= str(today))
        if waited >= int(open_days):
            extra.append(ReviewTrigger(
                "warn3:escalated:%s" % trigger.key, FINAL_CATEGORY,
                "%s——这条中级警告自%s起已%d个交易日没有处理（没有登记复核结论），升为终极" % (
                    trigger.detail, since, waited),
                action=FINAL_ACTION % trigger.scope, tier=TIER_FINAL, scope=trigger.scope))
    return list(triggers) + extra


def warning_report(triggers: Sequence[ReviewTrigger], acknowledged: Mapping[str, str], metrics: Mapping[str, Any],
                   *, signal_date: str, generated_at: str) -> dict[str, Any]:
    """写给终端显示的状态：未处理的中级/终极警告（已登记复核的单列）。"""

    rows = []
    for trigger in sorted(triggers, key=lambda t: (-getattr(t, "tier", 1), t.key)):
        tier = getattr(trigger, "tier", 1)
        if tier < TIER_MIDDLE:
            continue
        rows.append({"tier": tier, "scope": getattr(trigger, "scope", ""), "key": trigger.key,
                     "detail": trigger.detail, "action": trigger.action,
                     "acknowledged": acknowledged.get(trigger.key, "")})
    return {"signal_date": str(signal_date), "generated_at": str(generated_at), "warnings": rows,
            "final_standard": FINAL_STANDARD if any(r["tier"] >= TIER_FINAL for r in rows) else "",
            "metrics": metrics}


def banner_lines(report: Mapping[str, Any] | None) -> list[str]:
    """终端横幅：终极警告醒目列出（建议停止交易），中级警告列出范围和处理口令；没有警告返回空列表。"""

    if not report:
        return []
    rows = [r for r in report.get("warnings", []) if not r.get("acknowledged")]
    if not rows:
        return []
    final_rows = [r for r in rows if int(r.get("tier", 0)) >= TIER_FINAL]
    middle_rows = [r for r in rows if int(r.get("tier", 0)) == TIER_MIDDLE]
    lines = ["=" * 60]
    if final_rows:
        scopes = "、".join(sorted({str(r.get("scope", "")) for r in final_rows}))
        lines.append("⛔ 终极警告（%s）：程序和策略已经走坏，建议停止交易、优化策略（%s）" % (
            report.get("signal_date", ""), scopes))
        for row in final_rows:
            lines.append("  - %s" % row.get("detail", ""))
        lines.append("  处理：%s" % final_rows[0].get("action", ""))
        if report.get("final_standard"):
            lines.append("  %s" % report["final_standard"])
        lines.append("  （系统不会自己停止交易，停不停由你决定）")
    if middle_rows:
        scopes = "、".join(sorted({str(r.get("scope", "")) for r in middle_rows}))
        lines.append("⚠️ 中级警告（%s）：%s需要策略复核" % (report.get("signal_date", ""), scopes))
        for row in middle_rows:
            lines.append("  - %s" % row.get("detail", ""))
        lines.append("  处理：%s" % middle_rows[0].get("action", ""))
    lines.append("=" * 60)
    return lines


def read_report(path: Path | str) -> dict[str, Any] | None:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


CACHE_VERSION = 1
REFRESH_OPEN_DAYS = 20


def _cached_m_inputs(reference: Callable[[str], Mapping[str, Any]], outcome: Callable[[str, str], Any],
                     open_days: Sequence[str], days: Sequence[str], cache_path: Path | str | None):
    """成功结果复用缓存；新日、近期日和历史失败日重算，避免补好数据后永久沿用旧错误。

    买卖只持久化已经结算的三元组，兼容原缓存的三元组和空值。未结算和数据未知的下次回放重新查，
    同一轮只算一次，停牌复牌或补数据后能得到结果。晚于本次截止日的历史缓存卖出不入账。
    """

    from src.ace_m_replay import UnsettledReplayOutcome, replay_outcome_as_of

    cache: dict[str, Any] = {}
    path = Path(cache_path) if cache_path else None
    if path is not None and path.exists():
        try:
            cache = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cache = {}
    if cache.get("version") != CACHE_VERSION:
        cache = {"version": CACHE_VERSION, "candidates": {}, "errors": {}, "outcomes": {}}
    recent = set(list(open_days)[-REFRESH_OPEN_DAYS:]) | set(list(days)[-REFRESH_OPEN_DAYS:])
    candidates: dict[str, list[str]] = {}
    errors: dict[str, str] = {}
    for day in days:
        day = str(day)
        if day not in recent and day in cache["candidates"]:
            codes = list(cache["candidates"][day])
        else:
            result = reference(day)
            if str(result.get("status", "")) != "OK":
                errors[day] = str(result.get("error", ""))
                cache["errors"][day] = errors[day]
                cache["candidates"].pop(day, None)
                continue
            codes = [str(c["ts_code"]) for c in result.get("candidates") or []]
            cache["candidates"][day] = codes
            cache["errors"].pop(day, None)
        if codes:
            candidates[day] = codes

    cutoff = str(days[-1]) if len(days) else ""
    calculated: dict[str, Any] = {}

    def cached_outcome(code: str, day: str):
        key = "%s|%s" % (code, day)
        value = cache["outcomes"].get(key)
        if value is not None:
            return replay_outcome_as_of(value, day, cutoff)
        if key not in calculated:
            value = replay_outcome_as_of(outcome(code, day), day, cutoff)
            calculated[key] = value
            cache["outcomes"][key] = None if value is None or isinstance(value, UnsettledReplayOutcome) else list(value)
        return calculated[key]

    def save() -> None:
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)

    return candidates, errors, cached_outcome, save


def run_strategy_warnings(
    shadow: Mapping[str, Any],
    health: Mapping[str, Mapping[str, Any]] | None,
    config: Mapping[str, Any],
    *,
    raw_dir: Path | str,
    cache_path: Path | str | None,
    today: str,
    ma_window: int,
    lag: int,
    project_root: Path | str | None = None,
    cl_reference_out: dict | None = None,
) -> tuple[list[ReviewTrigger], dict[str, Any]]:
    """ACE+M（新框架ACE+M+L）按现行规则和仓位回放、只用ACE回放、各腿单独，算出指标并判出中级/终极警告。

    project_root：新框架读L历史首选缓存和名称变更记录用，缺省按raw_dir的上两级目录。
    """

    if cl_reference_out is not None:
        cl_reference_out.clear()
    settings = load_warning_settings(config)
    if not settings.enabled:
        return [], {}
    from src.ace_m_replay import RawPrices, ace_plans_by_day, make_m_outcome, replay_ace_m
    from src.equity_curve_stop import ace_confirmed_flags, allowed_flags
    from src.strategy_m_reference import MReference

    nav = shadow["nav"]
    if settings.framework == FRAMEWORK_ACE_M_L:
        flags = ace_confirmed_flags(list(nav.index), nav.to_numpy(), shadow["detail"], ma_window=ma_window, lag=lag)
    else:
        flags = allowed_flags(nav.to_numpy(), ma_window=ma_window, lag=lag)
    ace_allowed = {str(day): bool(ok) for day, ok in zip(nav.index, flags)}
    days = [str(d) for d in shadow["action_dates"] if settings.replay_start <= str(d) <= str(today)]
    from src.strategy_m import M_SORT_RET5, m_sort_for_config

    sort_by = m_sort_for_config(config)
    reference = MReference(raw_dir, sort_by=sort_by)
    if cache_path and sort_by == M_SORT_RET5:   # 新框架M排序不同，候选缓存分开存，不和现行混用
        cache_path = Path(cache_path).with_name(Path(cache_path).stem + "_ret5" + Path(cache_path).suffix)
    open_days = reference.open_days()
    replay_days = [str(d) for d in open_days if str(d) <= str(today)]
    candidates, errors, outcome, save = _cached_m_inputs(
        reference, make_m_outcome(RawPrices(raw_dir), replay_days), open_days, days, cache_path)
    analysis = dict(config.get("analysis", {}) or {})
    fees = {
        "commission_rate": float(analysis.get("commission_rate", 0.0003)),
        "minimum_commission": float(analysis.get("minimum_commission", 5.0)),
        "transfer_rate": float(analysis.get("transfer_fee_rate", 0.00001)),
        "stamp_schedule": analysis.get("stamp_tax_schedule"),
    }
    fees["suspended"] = DailySuspensions(raw_dir)   # 停牌锁住的旧仓不占名额，和实盘同一判断
    plans = ace_plans_by_day(shadow["legs"])
    l_picks = None
    if settings.framework == FRAMEWORK_ACE_M_L:
        from src.ace_m_replay import replay_ace_m_l
        from src.c_risk_history import replay_risks
        from src.a_turnover import replay_turnover

        root = Path(project_root) if project_root is not None else Path(raw_dir).resolve().parent.parent
        l_picks, l_outcome, l_allowed = _l_replay_inputs(root, Path(raw_dir), open_days, str(today))
        book = {} if cl_reference_out is not None else None
        c_risks = replay_risks(config, root)
        live_equity, live_trades = replay_ace_m_l(days, plans, ace_allowed, candidates, outcome,
                                                  l_picks, l_outcome, l_allowed, reference_out=book,
                                                  c_risks=c_risks,
                                                  a_turnover=replay_turnover(config, raw_dir, open_days), **fees)
    else:
        live_equity, live_trades = replay_ace_m(days, plans, ace_allowed, candidates, outcome, **fees)
    ace_equity, _ace_trades = replay_ace_m(days, plans, ace_allowed, {}, outcome, use_m=False,
                                           ace_halted_weight=0.0, **fees)
    solo = None
    solo_rows: list[tuple[str, float]] = []
    if settings.m_solo_early or l_picks is not None:   # 在save()之前算，单独走M用到的买卖结果也进缓存
        solo_rows = m_solo_trades(days, candidates, outcome, commission_rate=fees["commission_rate"],
                                  transfer_rate=fees["transfer_rate"], stamp_schedule=fees["stamp_schedule"])
        solo = m_recent_stats(solo_rows, settings.m_solo_early, "M单独")
    save()
    report_shadow = warning_shadow_as_of(shadow, str(today)) if l_picks is not None else shadow
    metrics = compute_metrics(report_shadow, health, live_equity, ace_equity, live_trades, settings, solo_rows)
    metrics["signals"] = dict(signal_activity(shadow["legs"], candidates, days, l_picks), line=settings.signal_gap_days)
    if solo is not None:
        metrics["m_solo_recent"] = solo
    metrics["replay"] = {
        "start": days[0] if days else "", "end": days[-1] if days else "",
        "ace_m_multiple": float(live_equity.iloc[-1] / live_equity.iloc[0]) if len(live_equity) else None,
        "ace_only_multiple": float(ace_equity.iloc[-1] / ace_equity.iloc[0]) if len(ace_equity) else None,
        "m_trades": int((live_trades["family"] == "M").sum()) if len(live_trades) else 0,
        "m_reference_error_days": len(errors), "m_reference_errors_recent": sorted(errors)[-5:],
    }
    if l_picks is not None:
        metrics["replay"]["l_trades"] = int((live_trades["family"] == L_LEG).sum()) if len(live_trades) else 0
    triggers = warning_triggers(metrics, settings) + signal_drought_triggers(
        metrics["signals"], line=settings.signal_gap_days) + m_early_triggers(metrics.get("m_recent")) + (
        m_solo_early_triggers(metrics.get("m_solo_recent")))
    if l_picks is not None:
        triggers += l_early_triggers(metrics.get("l_recent"))
        if c_risks is not None:
            from src.c_risk_history import evidence_gaps

            pending = evidence_gaps(days, plans, c_risks)
            if pending:
                triggers.append(ReviewTrigger(
                    "c_risk:history", "数据", "C候选有%d天风险证据未确认，组合按暂停该股开仓回放，最近日期%s" %
                    (len(pending), "、".join(pending[-5:]))))
        if cl_reference_out is not None:
            from src.ace_m_replay import cl_reference_payload

            expected = [d for d in replay_days if d >= "20191202"]
            next_day = next((str(d) for d in open_days if str(d) > str(today)), "")
            # 不允许把截短或缺候选的回放当作两边同分。单独记录问题，保留其他预警。
            if (not expected or expected[-1] != str(today) or days != expected or errors or not next_day
                    or any(d not in l_picks or d not in ace_allowed for d in days)):
                cl_reference_out["error"] = "回放日期、下一交易日或历史候选不完整"
            else:
                try:
                    cl_reference_out.update(cl_reference_payload(book, str(today), next_day))
                except (KeyError, TypeError, ValueError) as exc:
                    cl_reference_out["error"] = str(exc)
    return triggers, metrics


def _l_replay_inputs(project_root: Path, raw_dir: Path, open_days: Sequence[str], today: str):
    """新框架回放要的L输入：历史首选（晚间信号脚本维护的缓存）、买卖结果、L自身逐日停手判定（与研究同口径）。"""

    from src.ace_m_replay import RawPrices, make_l_outcome
    from src.strategy_l import l_allowed_by_day, l_shadow_nav
    from src.strategy_l_reference import LReference, load_name_history

    picks = LReference(project_root, raw_dir).all_picks()
    names, list_dates = load_name_history(raw_dir / "stock_basic" / "stock_basic_all.csv",
                                          raw_dir / "namechange" / "namechange_all.csv")
    days = [str(d) for d in open_days if str(d) <= today]
    outcome = make_l_outcome(RawPrices(raw_dir), days, name_on=names.name_on, list_dates=list_dates)
    nav = l_shadow_nav(days, picks, outcome)
    return picks, outcome, l_allowed_by_day(nav)
