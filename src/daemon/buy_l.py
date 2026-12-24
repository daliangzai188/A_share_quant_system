"""策略L执行（ACE+M+L 新框架，2026-11-26）：09:20竞价预挂、09:26竞价结果、09:30~10:30买入POV。

结构照 src/daemon/buy_m.py（M 的执行代码不动）；差别：
- 计划来自 QMT 外算好、经注册表进来的 reports/strategy_l/l_signals_recent.json（docs/strategy_l.md 第二节第5小节），
  只有一只首选，买不到当天就不买（不递补）；
- 仓位按 src/portfolio_ace_m.py：ACE 停手期 60%、正常期 25%，L 自身停手时目标 25%，连亏降仓 ×0.3，
  不超过 99.5% − ACE − M（给 ACE 今日未成交目标留足）；
- 不买 ACE、M 持有或今日计划买入的股票；ST/上市前5日不买；开盘涨停不买（09:20 委托不高于涨停价减一分，开盘涨停不成交）；
- 卖出：planned_exit_date（买入后下一个交易日）随 A/C/M 同一收盘平仓链路。
只在 portfolio_framework=ace_m_l 且实盘时执行；现行框架下所有入口直接返回。
"""
from __future__ import annotations

import datetime
import math
import threading
import time
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

from src.utils.config import load_json_config
from src.utils.time_utils import now_beijing, today_beijing
from src.market_rules import (
    BOARD_LOT_SHARES, STAR_MIN_ORDER_SHARES, market_segment, next_open_buy_pov_slice, open_buy_pov_submit_deadline,
    open_ladder_prices,
)
from src.broker_execution_service import release_next_order_job
from src.portfolio_ace_m import (
    CL_LEGS,
    AC_LEGS,
    GATE_FULL,
    L_LEG,
    L_SELF_STOP_TARGET_PCT,
    M_LEG,
    ace_limits,
    l_budget,
    l_target_pct,
    position_in_family,
)
from src.daemon.common import (
    LADDER_PLACED,
    LADDER_STOP,
    POV_FIRST_SLICE_TIME,
    PROJECT_ROOT,
    _ml_auction_order,
    _ladder_hold_seconds,
    _ladder_outcome,
    _load_calendar,
    _restore_market_amount,
    _run_open_ladder,
    _sleep_until_slice,
    _entry_amount_text,
    _floor_buy_quantity_by_amount,
    _fmt_wan,
    _notify,
    _track_execution,
    _ts_code_aliases,
    logger,
    next_n_trade_days,
)
from src.daemon.state import (
    _exit_account_fingerprint, _l_load_state, _l_save_state, _pov_load_state, _record_live_buy, _trade_intent_store,
    _slot_released, load_pending_buys, load_positions,
)
from src.daemon.plans import (
    _blocked_c_aliases,
    AllocationError,
    _ace_gate_mode_for,
    _combined_open_action_for_current_mode,
    _limit_up_pct_for_stock,
    _round_stock_price,
    _al_split_eligible,
    _cl_split_eligible,
    _cl_plan_preference,
    _l_live_enabled,
    _l_plan_signal,
    _locked_ac_allocation,
    _select_unique_buy_order_for_action,
    L_SIGNAL_RECENT_PATH,
    has_open_local_position,
    loss_streak_multiplier_for,
    read_cached_combined_decisions,
    st_open_forbidden,
)
from src.daemon.qmt import (
    guard_sizing_equity,
    buy_quote_stale_skip,
    stale_skip_text,
    _broker_has_preexisting_strategy_position,
    _qmt_get,
    _read_pov_snapshot,
    _qmt_lock,
    _strategy_only_market_value,
)
from src.quote_freshness import (
    OPEN_QUOTE_MAX_RETRIES, OPEN_QUOTE_RETRY_SECONDS, auction_open_quote_block, open_ladder_ready,
)
from src.daemon.orders import (
    REFILL_CANCEL_CONFIRM_SECONDS, _adopt_submitted_auction, _confirm_fill, _refill_slice_failed, _refill_thread_stopped,
    _settle_ml_auction, _try_cancel_order,
)

L_POV_END_TIME = datetime.time(10, 30)
L_POV_START_TIME = POV_FIRST_SLICE_TIME  # 09:30:00开盘第一片阶梯挂单，之后09:35:10起每5分钟一片（2026-12-18起）
_l_state_lock = threading.RLock()
_l_pov_thread: threading.Thread | None = None
_l_pending_auction: dict[str, Any] = {}
_ace_submission_lock = threading.Lock()
_ace_submissions: dict[object, tuple[str, float, float | None, dict]] = {}


@contextmanager
def _reserve_ace_auction_for_l(request: Any, cash_before: float | None = None, allocation=None):
    """ACE 等重试时 L 可先执行。旧意图已终止而新意图未建立的间隙，保留这次申报金额。"""
    token = object()
    with _ace_submission_lock:
        _ace_submissions[token] = (request.business_date, request.quantity * request.price, cash_before, allocation or {})
    try:
        yield
    finally:
        with _ace_submission_lock:
            _ace_submissions.pop(token, None)


def _ace_auction_inflight(today_str: str, ctx: dict[str, Any]) -> bool:
    """先看仍在调用中的预挂，再查同一账户当日未终态意图，包括已返回结果未知的委托。"""
    with _ace_submission_lock:
        current = [v for v in _ace_submissions.values() if v[0] == today_str]
    submitting = sum(amount for _, amount, _, _ in current)
    cash_before = [cash for _, _, cash, _ in current if cash is not None]
    if not ctx.get("locked_a"):
        # 调度器允许 A/C 等回执时先算 L。先看调用中的分配，若刚好已结束则再读已落盘的预算。
        ctx["locked_a"] = next((a for _, _, _, a in current if a), None) or _locked_ac_allocation(today_str)
    if ctx.get("cash_before_ace") is not None:
        cash_before.append(ctx["cash_before_ace"])
    active_codes = set()
    rows = _trade_intent_store().list_active_intents(account_fingerprint=_exit_account_fingerprint(), side="BUY")
    active = 0.0
    inflight = bool(current)
    for row in rows:
        if row["business_date"] != today_str or not position_in_family(row, "ACE"):
            continue
        inflight = True
        unfilled = max(int(row["target_qty"]) - int(row.get("filled_qty", 0)), 0)
        price = float(row["limit_price"])
        if not math.isfinite(price) or price <= 0:
            raise ValueError("ACE在途买单限价无法确认，L暂停竞价预挂")
        active += unfilled * price
        if unfilled:
            active_codes.add(row["ts_code"])
    # 同一笔预挂可能同时存在于调用、意图、待确认单和券商冻结中，不叠加。
    ctx["frozen"] = max(ctx["frozen"], submitting, active)
    # 进程恢复时可能只剩结果待核的意图。仅取同日同代码的 ACE 原始快照，避免改变委托幂等键。
    if active_codes and not cash_before:
        saved = _pov_load_state()
        if saved.get("date") == today_str:
            cash_before.extend(float(it["available_cash_snapshot"]) for it in saved.get("items", [])
                               if it.get("ts_code") in active_codes and position_in_family(it, "ACE")
                               and it.get("available_cash_snapshot") is not None)
    if cash_before:
        ctx["cash_before_ace"] = min(cash_before)
    return inflight


def _l_signal_for_today(today_str: str) -> dict[str, Any] | None:
    return _l_plan_signal(today_str, path=L_SIGNAL_RECENT_PATH, calendar_loader=_load_calendar)


def _l_context(today_str: str, broker_positions: Any, total_asset: float, streak_mult: float,
               *, auction: bool = False) -> dict[str, Any]:
    """L 要回避的股票（ACE、M 持有或今日计划买入）、ACE/M 当前市值、需给 ACE 预留的未成交目标与已冻结的钱。"""

    avoid: set[str] = set()
    plan_active = False
    joint_ace_leg = joint_ace_code = joint_signal_date = ""
    combined = read_cached_combined_decisions()
    decisions = combined[0] if combined is not None else None
    orders_path = combined[1] if combined is not None else None
    open_action = _combined_open_action_for_current_mode(decisions)
    if open_action:
        plan_active = True
        for _, row in decisions.iterrows():
            if str(row.get("side", "")).upper() == "BUY" and str(row.get("ts_code", "")):
                avoid.update(_ts_code_aliases(row.get("ts_code", "")))
        try:
            import pandas as pd

            if orders_path is not None and Path(orders_path).exists():
                orders = pd.read_csv(orders_path, dtype={"ts_code": str})
                for code in orders.get("ts_code", pd.Series(dtype=str)).dropna().astype(str):
                    avoid.update(_ts_code_aliases(code))
                if open_action == "ALLOW_ABC_BUY_PREVIEW":
                    selected = _select_unique_buy_order_for_action(orders, open_action, context="L核对A/C分仓")
                    if len(selected) == 1:
                        row = selected.iloc[0]
                        if (str(row.get("strategy_leg", "")).upper() in AC_LEGS
                                and not st_open_forbidden(row["ts_code"], row.get("name", ""))):
                            joint_ace_leg = str(row["strategy_leg"]).upper()
                            joint_ace_code = str(row["ts_code"])
                            joint_signal_date = str(row["signal_date"]).split(".")[0]
        except Exception as exc:
            logger().warning("读取ACE今日计划单代码失败（L仍按决策表代码回避）：%s", exc)
    held = [p for p in load_positions() if str(p.get("status", "")).lower() in {"open", "sell_pending"}]
    locked_out = [p for p in held if _slot_released(p, today_str)]   # 停牌锁住的旧仓：不占名额，只占资金，同票照旧回避
    held_ace = [p for p in held if position_in_family(p, "ACE") and p not in locked_out]
    for p in held:
        if position_in_family(p, "ACE") or position_in_family(p, M_LEG) or p in locked_out:
            avoid.update(_ts_code_aliases(p.get("ts_code", "")))
    # ace_value 只含占名额的 ACE 仓；m_value 是其余并行占用：M 仓，加停牌锁住的 ACE、L 旧仓。两者之和不变。
    ace_value = _strategy_only_market_value(broker_positions, family="ACE", occupying=True, as_of_date=today_str)
    m_value = _strategy_only_market_value(broker_positions, family=M_LEG) + sum(
        _strategy_only_market_value(broker_positions, family=f, occupying=False, as_of_date=today_str)
        for f in ("ACE", L_LEG))
    old_ace = plan_active and _broker_has_preexisting_strategy_position(broker_positions, today_str, family="ACE")
    if old_ace or (joint_ace_leg == "C" and m_value > 0):
        joint_ace_code = ""
    # 午前缓存可能已由 BUY 刷新为持有。已成交的 A/C 成本仍要冲减锁定目标。
    bought_today = sum(float(p.get("shares", 0) or 0) * float(p.get("buy_price", 0) or 0)
                       for p in held_ace if str(p.get("buy_date", "")) == today_str)
    reserve = 0.0
    if plan_active:
        limits = ace_limits(_ace_gate_mode_for(today_str), total_asset, m_value, streak_mult=streak_mult)
        reserve = max(0.0, limits["target_amount"] - bought_today)
    frozen = 0.0
    cash_before = None
    pending = []
    pending_known = False
    try:
        pending = [o for o in load_pending_buys()
                   if str(o.get("strategy_leg", "")).strip().upper() not in (M_LEG, L_LEG)]
        frozen = sum(float(o.get("qty", 0) or 0) * float(o.get("ref_price", 0) or 0) for o in pending)
        cash_before = min((float(o["available_cash_snapshot"]) for o in pending
                           if o.get("available_cash_snapshot") is not None), default=None)
        pending_known = True
    except Exception as exc:
        logger().warning("读取ACE待成交买单失败，L按现金定仓时照旧全额给ACE预留：%s", exc)
    locked = _locked_ac_allocation(today_str, pending=pending)
    ctx = {"locked_a": locked, "avoid": avoid, "ace_value": ace_value, "m_value": m_value, "reserve": reserve, "frozen": frozen,
           "joint_ace_leg": joint_ace_leg, "joint_signal_date": joint_signal_date, "joint_ace_code": joint_ace_code,
           "held": held, "bought_today": bought_today,
           "cash_before_ace": cash_before, "ace_active": plan_active or bool(held_ace)}
    # 旧仓已按券商市值占资，且阻断当日 ACE 新买。仅撤销无法执行的缓存预留。
    # 竞价与开盘重算都核对当日实际承诺，不能把部分成交、未知委托或已锁定的 POV 当成空计划。
    dates = [str(p.get("buy_date", "")).replace("-", "")[:8] for p in held_ace]
    check_reserve = (old_ace and ace_value > 0 and bool(dates) and pending_known and not pending and not locked
                     and all(len(d) == 8 and d.isdigit() and d < today_str for d in dates))
    if not auction and not check_reserve:
        return ctx
    # 开盘后只查是否在途，不能把未确认的竞价冻结额加回可用现金。
    commitments = ctx if auction else dict(ctx)
    inflight = _ace_auction_inflight(today_str, commitments)
    ctx["locked_a"] = commitments["locked_a"]
    if check_reserve and not inflight and not ctx["locked_a"]:
        pov = _pov_load_state()
        active_pov = pov.get("date") == today_str and any(
            position_in_family(it, "ACE") and not it.get("done") for it in pov.get("items", []))
        if not active_pov:
            ctx["reserve"] = 0.0
    return ctx


def _l_commitment_state(today_str: str) -> tuple[dict[str, Any], tuple[str, int, bool]]:
    with _l_state_lock:
        state = _l_load_state()
        pending = bool((str(state.get("date", "")) != today_str or not state.get("items"))
                       and _l_pending_auction.get("date") == today_str)
        if pending:
            state = _l_pending_auction
        revision = (str(state.get("date", "")), int(state.get("state_revision", 0) or 0), pending)
        return state, revision


def l_commitment_revision(today_str: str) -> tuple[str, int, bool]:
    return _l_commitment_state(today_str)[1]


def l_commitment_for_m(today_str: str, broker_positions: Any, *, total_asset: float = 0.0,
                       streak_mult: float = 1.0) -> dict[str, Any]:
    """新框架里 M 定仓要扣掉的 L 占用（同日顺序 ACE→L→M）：

    value=L 当前持仓市值；unfilled=L 今日目标还没成交、也还没收口的金额（M 要给它留着）；
    frozen=L 已从可用资金冻结的竞价单（定仓时不重复预留）；codes=M 不能买的 L 股票；finalized=L 今日已收口。
    l_plan=同一执行快照内的 L 计划或已定仓记录，供 M 核对。
    """
    value = _strategy_only_market_value(broker_positions, family=L_LEG)
    codes: set[str] = set()
    for p in load_positions():
        if str(p.get("status", "")).lower() in {"open", "sell_pending"} and position_in_family(p, L_LEG):
            codes.update(_ts_code_aliases(p.get("ts_code", "")))
    unfilled = frozen = 0.0
    finalized = False
    state, revision = _l_commitment_state(today_str)
    l_plan = None
    if str(state.get("date", "")) == today_str and state.get("items"):
        item = state["items"][0]
        l_plan = item.get("signal") or (item if item.get("ts_code") and "l_allowed" in item else None)
        if item.get("ts_code"):
            codes.update(_ts_code_aliases(item.get("ts_code", "")))
        finalized = bool(item.get("finalized"))
        if not finalized:
            done_amount = float(item.get("auction_cost", 0.0) or 0.0) + float(item.get("cost_amt", 0.0) or 0.0)
            unfilled = max(float(item.get("target_amount", 0.0) or 0.0) - done_amount, 0.0)
            if item.get("stage") == "auction" and item.get("auction_order_id"):
                remaining = max(int(item.get("auction_qty", 0) or 0) - int(item.get("auction_seen_qty", 0) or 0), 0)
                frozen = remaining * float(item.get("auction_price", 0.0) or 0.0)
            if item.get("stage") == "select":
                signal = item.get("signal") or _l_signal_for_today(today_str)
                if signal is not None:
                    # 竞价状态尚未写入或竞价没成交。M可以继续，但要先给待按开盘价判定的L留额度并避同票。
                    codes.update(_ts_code_aliases(signal.get("ts_code", "")))
                    unfilled = max(unfilled, total_asset * l_target_pct(
                        ace_mode=_ace_gate_mode_for(today_str), l_self_allowed=bool(signal.get("l_allowed", False)),
                        streak_mult=streak_mult,
                    ))
    return {"value": value, "unfilled": unfilled, "frozen": frozen, "codes": codes,
            "finalized": finalized, "revision": revision, "l_plan": l_plan}


def _l_auction_cash(account: Any, ctx: dict[str, Any], positions: Any) -> tuple[float, float]:
    """竞价时可用余额可能仍是 ACE 下单前的值。用账户现金总额独立约束，冻结款只扣一次。"""
    reported = float(getattr(account, "available_cash", 0.0) or 0.0)
    asset = float(getattr(account, "total_asset", 0.0) or 0.0)
    # 打新、人工等持仓不占策略仓位额度，但持仓市值不能当成可用现金。
    market = max(float(getattr(account, "market_value", 0.0) or 0.0),
                 sum(max(float(getattr(p, "market_value", 0.0) or 0.0), 0.0) for p in (positions or [])))
    cash = max(0.0, asset - market)
    local = max(0.0, float(ctx["frozen"]))
    broker = max(0.0, float(getattr(account, "frozen_cash", 0.0) or 0.0))
    # 竞价撮合前 ACE 单笔冻结应覆盖整笔申报价款。较小冻结不能证明已覆盖该单。
    # 本地没有待确认单且券商可用、冻结相互矛盾时，不把冻结认作 ACE 多冻的金额。
    if local > 0 and 0 < broker < local - 0.01:
        reserved = local + broker
        ace_frozen = local
    else:
        reserved = max(local, broker)
        ace_frozen = reserved if local > 0 or reported + broker <= cash + 0.01 else 0.0
    available = max(0.0, min(reported, cash - reserved))
    # 申报前的可用余额已扣其他冻结。券商快照可能仍是申报前的值或已完整扣款，
    # 取两条余额上限的较小值，不能把独立冻结加回 L 的规则预算。
    if local > 0 and ctx.get("cash_before_ace") is not None:
        before = float(ctx["cash_before_ace"])
        if not math.isfinite(before) or before < 0:
            raise ValueError("ACE申报前现金快照无效，L暂停竞价预挂")
        available = min(available, max(0.0, before - local))
        ace_frozen = min(ace_frozen, before - available)
    if reported > available + 0.01:
        logger().warning("[L竞价] 可用余额%.2f超过扣除冻结后的现金，按%.2f封顶"
                         "（总资产%.2f，持仓市值%.2f，ACE待成交%.2f，券商冻结%.2f）。",
                         reported, available, asset, market, local, broker)
    return available, min(cash, ace_frozen)


def _l_budget(config: dict[str, Any], account: Any, ctx: dict[str, Any], signal: dict[str, Any], today_str: str,
              streak_mult: float, *, use_broker_frozen: bool = False, positions: Any = None) -> dict[str, float]:
    """L 的规则目标金额（和回测 replay_ace_m_l 同一口径）。

    use_broker_frozen：只在 09:20 竞价预挂时传 True（ACE 先预挂，L/M 尚未下单，先排除明显独立或不自洽的冻结）。
    2026-12-02（用户同意）：ACE 09:20 限价预挂，券商按委托价冻结，可能超过 ACE 目标，ACE 开盘成交后退回。
    回测里 L 只给 ACE 留它的目标金额，所以多冻的部分算回 L 的规则现金，L 的目标才和回测一致；
    竞价单实际能挂多少另按当时可用资金封顶，差额开盘后由 POV 尝试补足。
    其它时候（09:30 后重新定仓）ACE 的竞价残单已撤、成交已记账，照原来的算法，不加回。
    """
    ctx["avoid"].update(_blocked_c_aliases(today_str, config))
    mode = _ace_gate_mode_for(today_str)
    allowed = bool(signal.get("l_allowed", False))
    held = ctx.get("held", [])
    locked = ctx.get("locked_a") or {}
    ace_code = locked.get("a_code") or ctx.get("joint_ace_code", "")
    joint, preference = False, ""
    if locked:
        ctx["avoid"].update(_ts_code_aliases(ace_code))
        # 单开后晚到的 L 不得升仓。原计划已锁定时，不因盘中计划缓存刷新而调换方向。
        same_l = bool(_ts_code_aliases(locked["l_code"]) & _ts_code_aliases(signal.get("ts_code", "")))
        if locked.get("leg", "A") == "A":
            joint = same_l and _al_split_eligible(today_str, ace_code, signal, held)
            if joint:
                allowed = allowed and locked["allowed"]
        elif (same_l and mode == GATE_FULL and locked["allowed"]
              and _cl_split_eligible(today_str, ace_code, signal, held)):
            preference = locked.get("cl_preference")
            if preference not in CL_LEGS or locked.get("signal_date") != signal.get("signal_date"):
                raise AllocationError("C/L 定仓方向或信号日异常，禁止扩大仓位")
    elif ctx.get("joint_signal_date") == str(signal.get("signal_date", "")):
        if ctx.get("joint_ace_leg", "A") == "A":
            joint = _al_split_eligible(today_str, ace_code, signal, held)
        elif ctx.get("joint_ace_leg") == "C":
            if ctx.get("committed_cl_preference"):
                if mode == GATE_FULL and _cl_split_eligible(today_str, ace_code, signal, held):
                    preference = ctx["committed_cl_preference"]
            else:
                preference = _cl_plan_preference(today_str, ace_code, signal, held, mode)
    ctx["al_ace_code"] = ace_code if joint else ""
    ctx["cl_ace_code"] = ace_code if preference else ""
    ctx["cl_preference"] = preference
    target = l_target_pct(ace_mode=mode, l_self_allowed=allowed, streak_mult=streak_mult,
                          al_joint=joint, cl_preference=preference)
    available = float(getattr(account, "available_cash", 0.0) or 0.0)
    reserve, frozen = float(ctx["reserve"]), float(ctx["frozen"])
    if joint or preference:
        # 已买部分按买入成本冲减预留，市值则由 l_budget 单独计入账户总仓。
        limits = ace_limits(mode, float(getattr(account, "total_asset", 0.0) or 0.0), ctx["m_value"],
                            streak_mult=streak_mult, al_joint=joint, l_self_allowed=allowed, cl_preference=preference)
        reserve = max(0.0, limits["target_amount"] - ctx["bought_today"])
    if locked:
        # A 单开锁定后，迟到的 L 还需预留 A 的硬顶。C 平手、短历史及停手仍按原目标预留。
        amount = locked["target"] if joint or locked.get("leg") == "C" else locked["hard"]
        # C 风险限仓节省的资金当日保留现金，不能在竞价或补仓时转给 L。
        amount = max(amount, float(locked.get("c_reserved", 0.0)), float(locked.get("a_reserved", 0.0)))
        reserve = max(reserve, amount - ctx.get("bought_today", 0.0))
    excess = 0.0
    credited = frozen
    if use_broker_frozen:
        available, frozen = _l_auction_cash(account, ctx, positions)
        if reserve > 0:
            excess = max(frozen - reserve, 0.0)
            if frozen >= reserve:
                credited = reserve
    budget = l_budget(total_asset=float(getattr(account, "total_asset", 0.0) or 0.0),
                      available_cash=available + excess, target_pct=target,
                      ace_value=ctx["ace_value"], m_value=ctx["m_value"], ace_unfilled_target=reserve,
                      ace_frozen_pending=credited,
                      cash_buffer=float(config.get("live_trade", {}).get("cash_buffer_amount", 1000)))
    if use_broker_frozen:
        budget["auction_available"] = available
    return budget


def _l_cash_capped_quantity(code: str, qty: int, price: float, account: Any, config: dict[str, Any],
                            *, cash_limit: float | None = None) -> int:
    """实际委托不超过此刻可用资金（扣现金缓冲）；不够的部分留给后面开盘前预挂或开盘后补（2026-12-02）。"""
    cash = float(getattr(account, "available_cash", 0.0) or 0.0)
    if cash_limit is not None:
        cash = min(cash, cash_limit)
    cash -= float(config.get("live_trade", {}).get("cash_buffer_amount", 1000))
    return min(int(qty), _l_buy_quantity(code, cash, price))


def _l_buy_quantity(ts_code: str, amount: float, price: float) -> int:
    """科创板≥200股且可按1股递增；北交所≥100股可按1股递增；其余100股整数倍。保证 数量×价格 ≤ 金额。"""
    if amount <= 0 or price <= 0:
        return 0
    seg = market_segment(ts_code)
    if seg in ("star", "bj"):
        qty = int(Decimal(str(amount)) / Decimal(str(price)))
        while qty > 0 and qty * price > amount + 1e-6:
            qty -= 1
        return qty if qty >= (STAR_MIN_ORDER_SHARES if seg == "star" else BOARD_LOT_SHARES) else 0
    return _floor_buy_quantity_by_amount(amount, price, BOARD_LOT_SHARES)


def _l_upper_limit(quote: Any, ts_code: str, name: str) -> float:
    upper = float(getattr(quote, "upper_limit", 0.0) or 0.0) if quote is not None else 0.0
    if upper > 0:
        return upper
    pre_close = float(getattr(quote, "pre_close", 0.0) or 0.0) if quote is not None else 0.0
    if pre_close <= 0:
        return 0.0
    return _round_stock_price(pre_close * (1 + _limit_up_pct_for_stock(ts_code, name)))


def _l_submit_buy(broker_cfg: dict, *, ts_code: str, name: str, qty: int, price: float, signal_date: str,
                  today_str: str, exit_date: str, source_key: str, channel: str,
                  submit_deadline: str) -> tuple[bool, str, str]:
    from src.broker_adapter import OrderRequest

    if st_open_forbidden(ts_code, name):
        logger().error("⛔ [ST禁买] %s %s 命中ST/风险警示铁律，拦截L开仓委托。", ts_code, name)
        _notify("buy_result", "⛔ ST股禁买拦截",
                f"{ts_code} {name} 为ST/风险警示股，全局铁律禁止开仓，已拦截L开仓。", level="timeSensitive")
        return False, "", "ST禁买"
    request = OrderRequest(
        ts_code=ts_code, broker_code=ts_code, side="BUY", quantity=int(qty), price_type="FIXED_PRICE",
        price=float(price), strategy_name="A_SYSTEM_ABC", remark=f"L{channel}-{today_str}",
        strategy_leg=L_LEG, business_date=today_str, signal_date=signal_date, planned_exit_date=exit_date,
        purpose="OPEN", source_key=source_key, submit_deadline=submit_deadline,
        metadata={"execution_channel": f"L{channel}", "name": name, "exit_n_days": 1, "planned_exit_date": exit_date},
    )
    with _qmt_lock:
        adapter = _qmt_get(broker_cfg)
    # 代理本身串行访问券商。等待本单恢复时，查询、平仓和其他资金族必须能进队列。
    result = adapter.place_order(request)
    if not result.accepted:
        return False, "", str(result.message)
    return True, str(result.order_id or ""), ""


def _l_register_plan(item: dict[str, Any], today_str: str, status: str) -> None:
    code = str(item.get("ts_code", ""))
    target = float(item.get("target_amount", 0.0) or 0.0)
    reference = float(item.get("reference_price", 0.0) or 0.0)
    target_qty = _l_buy_quantity(code, target, reference) if reference > 0 else int(item.get("auction_qty", 0) or 0)
    auction_qty = int(item.get("auction_qty", 0) or 0)
    _track_execution(
        "register_entry_plan", entry_date=today_str, ts_code=code, name=str(item.get("name", "")),
        strategy_leg=L_LEG, signal_date=str(item.get("signal_date", "")), target_qty=target_qty,
        target_amount=target, reference_price=reference, auction_planned_qty=auction_qty,
        pov_planned_qty=max(target_qty - auction_qty, 0), planned_exit_date=str(item.get("exit_date", "")),
        status=status,
    )


def _l_exit_date(today_str: str) -> str:
    return next_n_trade_days(datetime.datetime.strptime(today_str, "%Y%m%d").date(), 1).strftime("%Y%m%d")


def _l_check(signal: dict[str, Any], quotes: dict[str, Any], avoid: set[str], *, require_open: bool) -> tuple[dict | None, str]:
    """检查当日唯一的 L 首选能不能下单；返回（候选, 不能买的原因）。不递补第二名。"""
    code, name = str(signal.get("ts_code", "")), str(signal.get("name", ""))
    if any(alias in avoid for alias in _ts_code_aliases(code)):
        return None, "与ACE/M今日持仓或计划同票"
    if st_open_forbidden(code, name):
        return None, "名称含ST/退"
    quote = quotes.get(code)
    if quote is None or bool(getattr(quote, "suspended", False)):
        return None, "无行情或停牌"
    upper = _l_upper_limit(quote, code, name)
    if upper <= 0:
        return None, "算不出涨停价"
    if require_open:
        open_px = float(getattr(quote, "open_price", 0.0) or 0.0)
        if open_px <= 0 or open_px >= upper - 1e-6:
            return None, "开盘涨停或无开盘价（按回测口径买不进）"
    return {"ts_code": code, "name": name, "upper_limit": upper,
            "close": float(getattr(quote, "pre_close", 0.0) or 0.0)}, ""


def job_l_premarket_buy() -> None:
    """09:20 L集合竞价预挂（在ACE预挂之后、M预挂之前；新框架顺序 ACE→L→M）。"""
    global _l_pending_auction

    log = logger()
    today_str = today_beijing().strftime("%Y%m%d")
    try:
        config = load_json_config(PROJECT_ROOT / "config" / "config.json")
        if not _l_live_enabled(config):
            return
        if now_beijing().time() >= datetime.time(9, 25):
            log.warning("[L] 执行时已过09:25，L竞价预挂窗口关闭，交09:26竞价后路径处理。")
            return
        with _l_state_lock:
            state = _l_load_state()
            if str(state.get("date", "")) == today_str and state.get("items"):
                log.info("[L] 今日L已有执行记录，跳过重复预挂。")
                return
            adopted = _adopt_submitted_auction(L_LEG, today_str)
            if adopted is not None:
                _l_save_state({"date": today_str, "items": [adopted], "state_revision": int(state.get("state_revision", 0) or 0)})
                return
        if has_open_local_position(L_LEG):
            log.info("[L] 仍有L持仓（今日到期收盘卖出），L同一时间最多1只，今日不开新仓。")
            return
        signal = _l_signal_for_today(today_str)
        if signal is None:
            log.info("[L] 今日无L开仓信号。")
            return
        from src.live_order_gateway import LiveOrderGateway

        confirm = str(config.get("live_trade", {}).get("real_order_confirm_text", "A_SYSTEM_REAL_ORDER_CONFIRMED"))
        LiveOrderGateway(PROJECT_ROOT / "config" / "config.json").assert_real_order_allowed(confirm, side="BUY")
        broker_cfg = config.get("broker", {})
        code = str(signal["ts_code"])
        with _qmt_lock:
            adapter = _qmt_get(broker_cfg)
            account = adapter.query_account()
            positions_live = adapter.query_positions()
            account = guard_sizing_equity(account, positions_live, today_str)
            quotes = adapter.get_full_tick([code])
        if _broker_has_preexisting_strategy_position(positions_live, today_str, family=L_LEG):
            log.warning("[L] 券商仍有L旧仓，今日L不开新仓。")
            return
        total_asset = float(getattr(account, "total_asset", 0.0) or 0.0)
        streak = loss_streak_multiplier_for(today_str, config)
        ctx = _l_context(today_str, positions_live, total_asset, streak, auction=True)
        budget = _l_budget(config, account, ctx, signal, today_str, streak, use_broker_frozen=True,
                           positions=positions_live)
        cand, why = _l_check(signal, quotes, ctx["avoid"], require_open=False)
        if cand is None:
            log.info("[L] 首选 %s %s 今日不能下单：%s（不递补）。", code, signal.get("name", ""), why)
            return
        name = str(cand.get("name", ""))
        # 目标预算可能含竞价后才会解冻的现金。只能用当下确认的可用金额定量、抬价。
        live_cfg = config.get("live_trade", {})
        cash = min(float(getattr(account, "available_cash", 0.0) or 0.0), budget["auction_available"])
        auction_cash = max(0.0, cash - float(live_cfg.get("cash_buffer_amount", 1000)))
        price, qty, target_qty = _ml_auction_order(
            ts_code=code, upper_limit=float(cand["upper_limit"]), pre_close=cand["close"],
            budget=budget["amount"], auction_cash=auction_cash, quantity_fn=_l_buy_quantity, live_cfg=live_cfg,
        )
        if target_qty <= 0:
            log.warning("[L] %s %s 预算%.0f元不足最小申报量（价%.2f），今日不买。", code, name, budget["amount"], price)
            return
        cash_limited = qty < target_qty and _l_buy_quantity(code, auction_cash, price) < target_qty
        exit_date = _l_exit_date(today_str)
        item = {"ts_code": code, "name": name, "signal_date": str(signal.get("signal_date", "")),
                "reference_price": float(cand.get("close", 0.0) or 0.0), "exit_date": exit_date,
                "target_amount": budget["amount"], "budget": budget, "streak_mult": streak, "total_asset": total_asset,
                "al_ace_code": ctx.get("al_ace_code", ""),
                "cl_ace_code": ctx.get("cl_ace_code", ""), "cl_preference": ctx.get("cl_preference", ""),
                "l_allowed": bool(signal.get("l_allowed", False)), "stage": "auction", "order_ids": [],
                "auction_order_id": "", "auction_qty": qty, "auction_price": price, "filled_qty": 0, "cost_amt": 0.0,
                "slice_no": 0, "open_price": 0.0, "done": False, "auction_cash_limited": cash_limited}
        ok, order_id, message = False, "", ""
        if qty > 0:
            # M 即使先于本单的重试完成开始定仓，也看得到 L 的预留和同票约束。
            with _l_state_lock:
                _l_pending_auction = {"date": today_str, "items": [dict(item)]}
            ok, order_id, message = _l_submit_buy(broker_cfg, ts_code=code, name=name, qty=qty, price=price,
                                                  signal_date=item["signal_date"], today_str=today_str,
                                                  exit_date=exit_date, source_key=f"L_AUCTION|{today_str}|{code}",
                                                  channel="竞价开仓", submit_deadline="09:24:50")
        if qty <= 0:
            item["stage"] = "pov"
            item["note"] = "竞价时可用资金被ACE竞价预挂单冻结，一手都挂不了"
            log.warning("[L] %s %s 竞价时可用资金被ACE竞价预挂单冻结，一手都挂不了；开盘没涨停则09:30起按可用资金走POV。",
                        code, name)
        elif not ok:
            item["stage"] = "pov"
            item["note"] = f"竞价预挂未受理：{message}"
            log.error("[L] %s %s 竞价预挂未受理：%s（%d股，限价%.2f，需%.2f，核定可用%.2f），"
                      "开盘没涨停则09:30起走POV。", code, name, message, qty, price, qty * price,
                      budget["auction_available"])
        else:
            item["auction_order_id"] = order_id
            item["order_ids"].append(order_id)
        with _l_state_lock:
            _l_save_state({"date": today_str, "items": [item], "state_revision": int(state.get("state_revision", 0) or 0)})
            _l_pending_auction = {}
        release_next_order_job()
        _l_register_plan(item, today_str, "L竞价预挂" if ok else
                         "L竞价资金被ACE冻结，转开盘后POV" if qty <= 0 else "L竞价未受理，转开盘后POV")
        note = ("方案甲停手期" if _ace_gate_mode_for(today_str) == "REDUCED" else "ACE正常期") + \
            ("" if item["l_allowed"] else f"、L自身停手基础目标{L_SELF_STOP_TARGET_PCT:.0%}") + ("" if streak >= 1.0 else "、连亏降仓×%.1f" % streak)
        rest = ("；竞价先挂%d股（竞价可用现金受冻结资金限制），缺口09:30起按实际成交额和可用资金走POV" % qty
                if cash_limited and qty > 0 else "")
        budget_text = "预算%s（%s，规则比例上限%.2f%%）" % (_entry_amount_text(budget["amount"], total_asset), note,
                                                    budget["pct"] * 100)
        if ok:
            log.warning("⏳ [L竞价开仓] %s %s %d股 限价%.2f %s%s",
                        code, name, qty, price, budget_text, rest)
            _notify("buy_result", "⏳ L集合竞价预挂",
                    f"策略=L {code} {name} {qty}股 限价{price:.2f}（不高于涨停价减0.01元，开盘涨停不成交）；{budget_text}{rest}；"
                    f"计划{exit_date[4:6]}-{exit_date[6:]}收盘卖出。")
        elif qty <= 0:
            _notify("buy_result", "⏳ L竞价没挂，等开盘后POV",
                    f"策略=L {code} {name}：此刻可用资金被ACE限价预挂的买单冻结，竞价一手都挂不了；{budget_text}；"
                    f"开盘没涨停则09:30起按目标金额和可用资金走POV，限价不超过开盘价+2%；"
                    f"计划{exit_date[4:6]}-{exit_date[6:]}收盘卖出。")
    except Exception as exc:
        log.error("[L] 集合竞价预挂异常（L今日不开仓，不影响ACE和M）：%s", exc)


def l_unstarted_signal(today_str: str, config: dict[str, Any]) -> dict[str, Any] | None:
    """今天该开L、却还没有任何执行记录时返回计划；已有记录、有L持仓、没有计划、首选被公告风险排除都返回None。"""
    with _l_state_lock:
        state = _l_load_state()
    if (str(state.get("date", "")) == today_str and state.get("items")) or has_open_local_position(L_LEG):
        return None
    signal = _l_signal_for_today(today_str)
    if signal is None or _ts_code_aliases(signal.get("ts_code", "")) & _blocked_c_aliases(today_str, config):
        return None
    return signal


def job_l_after_auction() -> None:
    """09:26 确认竞价结果，处理竞价残单；新买单由 09:30 起的 POV 执行。"""
    log = logger()
    today_str = today_beijing().strftime("%Y%m%d")
    try:
        config = load_json_config(PROJECT_ROOT / "config" / "config.json")
        if not _l_live_enabled(config):
            return
        broker_cfg = config.get("broker", {})
        with _l_state_lock:
            state = _l_load_state()
        if str(state.get("date", "")) != today_str or not state.get("items"):
            item = _adopt_submitted_auction(L_LEG, today_str)
            if item is None:
                signal = l_unstarted_signal(today_str, config)
                if signal is None:
                    return
                item = {"ts_code": "", "stage": "select", "signal": signal, "order_ids": [],
                        "filled_qty": 0, "cost_amt": 0.0, "slice_no": 0, "done": False}
            state = {"date": today_str, "items": [item], "state_revision": int(state.get("state_revision", 0) or 0)}
        item = state["items"][0]
        if item.get("done"):
            return
        if item.get("stage") == "auction":
            _settle_ml_auction(item, broker_cfg, today_str, L_LEG)
        elif item.get("stage") == "pov" and item.get("ts_code") and not item.get("auction_order_id"):
            try:
                _l_check_auction_open(item, broker_cfg)
            except Exception as exc:
                log.warning("[L] 竞价没挂上，09:26读取开盘价异常，留到首轮POV复查：%s", exc)
        with _l_state_lock:
            _l_save_state(state)
        _l_start_pov_worker()
    except Exception as exc:
        log.error("[L] 竞价后处理异常（不影响ACE和M）：%s", exc)


def _l_opened_limit_up(quote: Any, code: str, name: str) -> tuple[bool, float, float]:
    """（开盘是否涨停, 开盘价, 涨停价）；取不到开盘价或涨停价时算“没确认涨停”，由后面的行情检查兜底。"""
    upper = _l_upper_limit(quote, code, name) if quote is not None else 0.0
    open_px = float(getattr(quote, "open_price", 0.0) or 0.0) if quote is not None else 0.0
    return upper > 0 and open_px > 0 and open_px >= upper - 1e-6, open_px, upper


def _l_check_auction_open(item: dict[str, Any], broker_cfg: dict) -> None:
    """竞价未挂上时只读开盘行情，首选开盘涨停则不买。"""
    code, name = str(item.get("ts_code", "")), str(item.get("name", ""))
    def read_open():
        with _qmt_lock:
            return (_qmt_get(broker_cfg).get_full_tick([code]),)

    quote = _read_pov_snapshot(read_open, datetime.time(9, 30))[0].get(code)
    blocked_quote = auction_open_quote_block(quote, now_beijing())
    if blocked_quote is not None:
        logger().warning("[L] %s %s；留到首轮POV检查当日开盘价。", code, blocked_quote.detail)
        return
    limit_up, open_px, upper = _l_opened_limit_up(quote, code, name)
    if open_px > 0 and upper > 0:
        item["open_checked"] = True
        item["open_price"] = open_px
    if limit_up:
        item["done"], item["done_reason"] = True, "L首选开盘涨停（按回测口径买不进），不递补"
        logger().info("[L] %s %s %s", code, name, item["done_reason"])


def _l_settle_prefill(item: dict[str, Any], broker_cfg: dict) -> None:
    """结算旧版本已提交的开盘前预挂，成交计入补仓。"""
    log = logger()
    order_id, code = str(item.get("prefill_order_id", "")), str(item.get("ts_code", ""))
    qty, price = int(item.get("prefill_qty", 0) or 0), float(item.get("prefill_price", 0.0) or 0.0)
    fill = None
    try:
        with _qmt_lock:
            adapter = _qmt_get(broker_cfg)
            fill = adapter.get_order_fill(order_id)
    except Exception as exc:
        log.warning("[L] 查询开盘前预挂单成交异常：%s", exc)
    if fill is None or (int(getattr(fill, "filled_qty", 0) or 0) < qty and not bool(getattr(fill, "is_terminal", False))):
        _try_cancel_order(broker_cfg, order_id, code)
        time.sleep(2)
        try:
            with _qmt_lock:
                adapter = _qmt_get(broker_cfg)
                fill = adapter.get_order_fill(order_id)
        except Exception as exc:
            log.warning("[L] 预挂单撤单后复查异常：%s", exc)
    fq = int(getattr(fill, "filled_qty", 0) or 0) if fill is not None else 0
    if fq > 0:
        avg = float(getattr(fill, "avg_price", 0.0) or 0.0) or price
        item["filled_qty"] = int(item.get("filled_qty", 0) or 0) + fq
        item["cost_amt"] = float(item.get("cost_amt", 0.0) or 0.0) + fq * avg
        log.warning("✅ [L] %s %s 开盘前预挂成交%d股@%.2f", code, item.get("name", ""), fq, avg)
        _l_note_slice(item, "prefill_filled", qty=fq, price=avg)
    else:
        _l_note_slice(item, "prefill_unfilled", price=price)
    item["prefill_settled"] = True


L_STALE_RESUME = "行情恢复后下一片接着补，仍到10:30收口"


def _restore_cl_selection(ctx: dict[str, Any], item: dict[str, Any], signal: dict[str, Any]) -> None:
    """L 先定仓且竞价零成交时保留已核实的 C/L 方向，不能在首片按新文件调换。"""
    c_code, l_code = item["cl_ace_code"], item["ts_code"]
    preference = item.get("cl_preference")
    locked = ctx.get("locked_a")
    if (preference not in CL_LEGS or item.get("signal_date") != signal.get("signal_date")
            or not _ts_code_aliases(l_code) & _ts_code_aliases(signal.get("ts_code", ""))):
        raise AllocationError("C/L 竞价后计划或已定仓方向有变，暂停补仓")
    if locked:
        if (locked.get("leg") != "C" or locked.get("cl_preference") != preference
                or not _ts_code_aliases(locked["a_code"]) & _ts_code_aliases(c_code)
                or not _ts_code_aliases(locked["l_code"]) & _ts_code_aliases(l_code)):
            raise AllocationError("C/L 竞价后两端定仓记录不一致，暂停补仓")
    elif (ctx.get("joint_ace_leg") == "C" and ctx.get("joint_signal_date") == item.get("signal_date")
          and _ts_code_aliases(ctx.get("joint_ace_code", "")) & _ts_code_aliases(c_code)):
        ctx["committed_cl_preference"] = preference
    elif ctx.get("joint_ace_code"):
        raise AllocationError("C/L 竞价后 ACE 标的或策略有变，暂停补仓")


def _l_pov_round(state: dict[str, Any], broker_cfg: dict, config: dict, today_str: str) -> None:
    """L买入POV执行一片：stage=select 时按开盘规则检查首选；stage=pov 时补足剩余目标金额。"""
    log = logger()
    deadline = open_buy_pov_submit_deadline(now_beijing())
    item = state["items"][0]
    item.pop("open_quote_pending", None)  # 只反映本次执行；开盘行情还是竞价快照时下面重新标上
    if not _settle_ml_auction(item, broker_cfg, today_str, L_LEG):
        return  # 等下一片复核。程序重启直接进入 POV 时也不能越过原单。
    lt = config.get("live_trade", {})
    chase = float(lt.get("pov_chase_cap", 0.02))
    part = float(lt.get("pov_participation", 0.10))
    if item.get("stage") == "select":
        signal = item.get("signal") or _l_signal_for_today(today_str)
        if signal is None:
            item["done"], item["done_reason"] = True, "无L信号"
            return
        code = str(signal["ts_code"])
        def read_selection():
            with _qmt_lock:
                adapter = _qmt_get(broker_cfg)
                account = adapter.query_account()
                positions = adapter.query_positions()
                account = guard_sizing_equity(account, positions, today_str)
                return adapter.get_full_tick([code]), account, positions

        quotes, account, positions_live = _read_pov_snapshot(read_selection, deadline)
        streak = float(item.get("streak_mult", 0.0) or 0.0) or loss_streak_multiplier_for(today_str, config)
        ctx = _l_context(today_str, positions_live, float(getattr(account, "total_asset", 0.0) or 0.0), streak)
        try:
            if item.get("cl_ace_code"):
                # 竞价未成交回到 select，C 也可能没有受理记录。只沿用同一对标的已经核验的分仓方向。
                _restore_cl_selection(ctx, item, signal)
            budget = _l_budget(config, account, ctx, signal, today_str, streak)
            if item.get("cl_ace_code"):
                budget["amount"] = min(budget["amount"], float(item["target_amount"]))
        except AllocationError as exc:
            item["done"], item["done_reason"] = True, f"分仓校验失败，L 不补仓：{exc}"
            log.error("[L POV] %s", item["done_reason"])
            return
        # 行情过时不拿旧行情判断开盘涨停（判成涨停就当天放弃L），下一片再查（2026-12-11起）。
        quote = quotes.get(code)
        name = str(signal.get("name", ""))
        blocked = buy_quote_stale_skip("L开盘补仓", code, name, quote, L_STALE_RESUME, item, open_retry=True)
        if blocked is not None:
            if blocked.retry_soon:
                item["open_quote_pending"] = True  # 开盘头一分钟行情还是竞价快照：几秒后重查，不算一片
            else:
                _l_note_slice(item, "stale_quote")
            return
        _, open_px, upper = _l_opened_limit_up(quote, code, name)
        if not bool(getattr(quote, "suspended", False)) and (open_px <= 0 or upper <= 0):
            _l_note_slice(item, "no_quote")
            return
        cand, why = _l_check(signal, quotes, ctx["avoid"], require_open=True)
        if cand is None:
            item["done"], item["done_reason"] = True, "L首选今日买不进（%s），不递补" % why
            log.info("[L] %s", item["done_reason"])
            return
        item.update({"ts_code": code, "name": str(cand.get("name", "")),
                     "reference_price": float(cand.get("close", 0.0) or 0.0), "auction_qty": 0,
                     "signal_date": str(signal.get("signal_date", "")), "exit_date": _l_exit_date(today_str),
                     "target_amount": budget["amount"], "budget": budget, "streak_mult": streak,
                     "total_asset": float(getattr(account, "total_asset", 0.0) or 0.0),
                     "open_price": open_px, "al_ace_code": ctx.get("al_ace_code", ""),
                     "cl_ace_code": ctx.get("cl_ace_code", ""), "cl_preference": ctx.get("cl_preference", ""),
                     "l_allowed": bool(signal.get("l_allowed", False)),
                     "stage": "pov"})
        item.pop("signal", None)
        _l_register_plan(item, today_str, "L开盘后POV买入")
    code, name = str(item["ts_code"]), str(item.get("name", ""))
    if item.get("prefill_order_id") and not item.get("prefill_settled"):
        _l_settle_prefill(item, broker_cfg)
    if _ts_code_aliases(code) & _blocked_c_aliases(today_str, config):
        item["done"], item["done_reason"] = True, "同票命中 C 风险排除，停止补仓"
        return
    def read_slice():
        with _qmt_lock:
            adapter = _qmt_get(broker_cfg)
            return adapter.get_full_tick([code]), adapter.query_account()

    quotes, account = _read_pov_snapshot(read_slice, deadline)
    quote = quotes.get(code)
    if quote is None:
        _l_note_slice(item, "no_quote")
        return
    auction_open = float(item.get("auction_open_price", 0.0) or 0.0)
    # 阶梯挂价的开盘价：竞价成交价，竞价没成交就用当天09:25竞价结果里的开盘价（open_ladder_ready已核对时间）
    ladder_open = auction_open or float(getattr(quote, "open_price", 0.0) or 0.0)
    ladder = (not int(item.get("slice_no", 0) or 0) and not item.get("open_ladder_done") and ladder_open > 0
              and open_ladder_ready(quote, now_beijing()))
    # 行情过时不按旧价挂单，也不更新成交额基线，行情恢复后下一片按这段时间的真实成交额补回（2026-12-11起）。
    # 开盘第一片阶梯挂单例外：只用09:25就定了的开盘价挂，不用旧行情价（2026-12-18起，用户同意）。
    blocked = None if ladder else buy_quote_stale_skip("L开盘补仓", code, name, quote, L_STALE_RESUME, item,
                                                       open_retry=True)
    if blocked is not None:
        if blocked.retry_soon:
            item["open_quote_pending"] = True  # 开盘头一分钟行情还是竞价快照：几秒后重查，不算一片
        else:
            _l_note_slice(item, "stale_quote")
        return
    limit_up, first_open, upper = _l_opened_limit_up(quote, code, name)
    if not int(item.get("auction_filled_qty", 0) or 0):
        # 竞价没有成交时，以通过时效校验的当日开盘价判断是否开盘涨停。
        if first_open > 0 and upper > 0:
            item["open_checked"] = True
        if limit_up:
            item["done"], item["done_reason"] = True, "L首选开盘涨停（按回测口径买不进），不递补"
            log.info("[L] %s %s %s", code, name, item["done_reason"])
            return
    open_px = (ladder_open if ladder else first_open) or auction_open
    item["open_price"] = open_px
    last = float(getattr(quote, "last_price", 0.0) or 0.0)
    filled_amount = float(item.get("auction_cost", 0.0) or 0.0) + float(item.get("cost_amt", 0.0) or 0.0)
    remaining = float(item.get("target_amount", 0.0) or 0.0) - filled_amount
    ask1 = 0.0
    asks = getattr(quote, "ask_prices", None)
    if asks and len(asks) >= 1 and float(asks[0] or 0) > 0:
        ask1 = float(asks[0])
    if open_px <= 0 or last <= 0 or upper <= 0:
        _l_note_slice(item, "no_quote")
        return
    # 追价上限取整到分后当委托价上限，现价超过取整后的上限才跳过（同 A 的 POV；2026-11-27 修复：原来拿取整后的
    # 委托价和没取整的上限比，开盘价×1.02 向上取整时卖一价一到上限就整片跳过，现价在上限内也补不上）
    cap_price = _round_stock_price(open_px * (1 + chase))
    price = _round_stock_price(min(x for x in (ask1 or last, cap_price, upper - 0.01) if x > 0))
    if not ladder and (last >= upper - 1e-6 or last > cap_price + 1e-6):
        log.info("[L POV] %s 现价%.2f超过开盘价+%.0f%%（上限%.2f）或涨停，本片不追。", code, last, chase * 100, cap_price)
        _l_note_slice(item, "over_chase", last=last, cap=cap_price, pct=chase, limit_up=last >= upper - 1e-6)
        return
    prev_amt = float(item.get("last_market_amount", 0.0) or 0.0)
    cum_amt = float(getattr(quote, "amount", 0.0) or 0.0)
    flow = max(cum_amt - prev_amt, 0.0) if prev_amt > 0 else cum_amt
    item["last_market_amount"] = cum_amt
    slice_amount = min(remaining, max(part * flow, 0.0))
    by_flow = _l_buy_quantity(code, slice_amount, price)
    qty = _l_cash_capped_quantity(code, by_flow, price, account, config)   # 2026-12-02：不超过此刻可用资金
    if qty > 0 and ladder:   # 按成交额和资金这一片买得到才走阶梯；买不到一手照原来记原因、等下一片
        if not _l_open_ladder(item, broker_cfg, config, account, quote, today_str, deadline, chase, slice_amount):
            _restore_market_amount(item, prev_amt)
        return
    if qty <= 0:
        if _l_buy_quantity(code, remaining, price) <= 0:
            item["done"], item["done_reason"] = True, "剩余目标不足最小申报量"
        elif by_flow > 0:
            _l_note_slice(item, "no_cash")
        else:
            _l_note_slice(item, "small_flow", flow=flow, pct=part)
        return
    item["slice_no"] = int(item.get("slice_no", 0)) + 1
    _l_place_slice(item, broker_cfg, qty, price, today_str, deadline, f"L_POV|{today_str}|{code}|{item['slice_no']}")


def _l_open_ladder(item: dict[str, Any], broker_cfg: dict, config: dict, account: Any, quote: Any, today_str: str,
                   deadline: str, chase: float, slice_amount: float) -> bool:
    """L开盘第一片阶梯挂单（2026-12-18起，用户同意）：竞价成交价就是开盘价，不等QMT行情更新，09:30:00起按
    开盘价+2% → 开盘价 → 开盘价−2%从高到低各试一次，券商明确拒单才试下一档，同一时间只有一张单。
    受理的那一档挂到下一片前15秒再撤（开盘冲高常在第2分钟回落）；各档都被拒、没发出或没有可挂的档，回到行情重查（09:31前每2秒）。
    """
    code, name = str(item["ts_code"]), str(item.get("name", ""))
    prices = open_ladder_prices(float(item["open_price"]), chase, float(getattr(quote, "upper_limit", 0.0) or 0.0),
                                float(getattr(quote, "lower_limit", 0.0) or 0.0))
    item["slice_no"] = 1

    def try_price(price: float, step: int) -> str:
        qty = _l_cash_capped_quantity(code, _l_buy_quantity(code, slice_amount, price), price, account, config)
        if qty <= 0:
            return LADDER_STOP
        return _l_place_slice(item, broker_cfg, qty, price, today_str, deadline,
                              f"L_POV|{today_str}|{code}|1|LADDER{step}", ladder_step=step)

    outcome = _run_open_ladder(prices, try_price)
    item["open_ladder_done"] = True
    if outcome == LADDER_PLACED:
        return True
    item["slice_no"] = 0
    item["open_quote_pending"] = True  # 回到行情重查：09:31前每2秒查，拿到连续竞价行情按现价挂
    logger().warning("[L POV] %s %s 开盘阶梯挂单没挂上（%s，挂价%s），改为09:31前每2秒重查行情、按现价挂。", code, name,
                     outcome, "/".join(f"{x:.2f}" for x in prices) or "无")
    _l_note_slice(item, "ladder_missed", outcome=outcome)
    return False


def _l_place_slice(item: dict[str, Any], broker_cfg: dict, qty: int, price: float, today_str: str, deadline: str,
                   source_key: str, ladder_step: int = 0) -> str:
    """提交一片L补仓买单并确认成交（没成交撤单再复查）；返回阶梯挂单用的结果（成交与否都记进收口汇总）。"""
    log = logger()
    code, name = str(item["ts_code"]), str(item.get("name", ""))
    ok, order_id, message = _l_submit_buy(
        broker_cfg, ts_code=code, name=name, qty=qty, price=price, signal_date=str(item.get("signal_date", "")),
        today_str=today_str, exit_date=str(item.get("exit_date", "")),
        source_key=source_key, channel="买入POV", submit_deadline=deadline)
    if not ok:
        (log.warning if ladder_step else log.error)("[L POV] %s 第%d片%s未受理：%s", code, item["slice_no"],
                                                     f"开盘阶梯第{ladder_step}档{price:.2f}" if ladder_step else "", message)
        _l_note_slice(item, "ladder_rejected" if ladder_step else "rejected", message=str(message)[:40])
        return _ladder_outcome(False, message)
    item.setdefault("order_ids", []).append(order_id)
    item.setdefault("pov_order_ids", []).append(order_id)
    fill = _confirm_fill(broker_cfg, order_id, qty, "L买入POV",
                         timeout_sec=_ladder_hold_seconds(deadline, 60) if ladder_step else 60)  # 阶梯挂单挂到下一片前
    if int(getattr(fill, "filled_qty", 0) or 0) < qty and not bool(getattr(fill, "is_terminal", False)):
        _try_cancel_order(broker_cfg, order_id, code)
        # 等到委托终态再记最终成交数（2026-12-23起；以前只等2秒查一次，撤单回报晚到会漏记成交）；全查不到时保留撤单前已知的数
        final = _confirm_fill(broker_cfg, order_id, qty, "L买入POV终态",
                              timeout_sec=REFILL_CANCEL_CONFIRM_SECONDS, poll_sec=2)
        if int(getattr(final, "filled_qty", 0) or 0) >= int(getattr(fill, "filled_qty", 0) or 0):
            fill = final
    fq = int(getattr(fill, "filled_qty", 0) or 0)
    if fq > 0:
        avg = float(getattr(fill, "avg_price", 0.0) or 0.0) or price
        item["filled_qty"] = int(item.get("filled_qty", 0)) + fq
        item["cost_amt"] = float(item.get("cost_amt", 0.0)) + fq * avg
        log.warning("✅ [L POV] %s %s 第%d片成交%d股@%.2f", code, name, item["slice_no"], fq, avg)
        _l_note_slice(item, "filled", qty=fq, price=avg, traded_at=str(getattr(fill, "traded_at", "") or ""))
    else:
        _l_note_slice(item, "unfilled", price=price)
    return _ladder_outcome(True, "", fq, getattr(fill, "status_code", None))


def _l_note_slice(item: dict[str, Any], result: str, **detail: Any) -> None:
    """记下这一片补仓的结果（收口时汇总告诉用户每片为什么没补）。"""
    item.setdefault("slices", []).append(dict(detail, t=now_beijing().strftime("%H:%M"), result=result))


def _l_prefill_text(slices: list[dict[str, Any]]) -> str:
    """开盘前预挂那张单的说明（09:26 挂、09:30 开盘撮合、09:30:10 结算）。"""
    marks = {str(x.get("result", "")): x for x in slices if str(x.get("result", "")).startswith("prefill")}
    if "prefill_rejected" in marks:
        x = marks["prefill_rejected"]
        return "开盘前预挂%d股@%.2f未受理（%s），改为开盘后补" % (int(x.get("qty", 0)), float(x.get("price", 0)),
                                                       x.get("message", ""))
    if "prefill_none" in marks:
        return "开盘前没有预挂：%s" % marks["prefill_none"].get("why", "")
    if "prefill_placed" not in marks:
        return ""
    placed = marks["prefill_placed"]
    head = "%s开盘前预挂%d股@%.2f" % (placed.get("t", ""), int(placed.get("qty", 0)), float(placed.get("price", 0)))
    if "prefill_filled" in marks:
        got = marks["prefill_filled"]
        done = int(got.get("qty", 0))
        return head + "，开盘成交%d股@%.2f%s" % (done, float(got.get("price", 0)),
                                             "，其余撤单" if done < int(placed.get("qty", 0)) else "")
    if "prefill_unfilled" in marks:
        return head + "，开盘没成交，已撤单"
    return head + "，还没结算"


_L_SLICE_WHY = {
    "no_quote": "取不到行情",
    "stale_quote": "行情过时（超过30秒没更新），不按旧价挂单",
    "small_flow": "这5分钟成交太少，按成交额%.0f%%参与买不到一手",
    "no_cash": "可用资金暂时不够（ACE的买单还冻结着资金）",
    "rejected": "委托未受理",
    "unfilled": "委托后没成交，已撤单",
    "error": "这一片执行出错，跳过",
    "ladder_rejected": "开盘阶梯挂单这一档被券商拒单（股价已低于这一档能申报的范围），改挂下一档",
    "ladder_missed": "开盘阶梯挂单各档都没挂上，改为重查行情、按现价挂",
}


def _l_pov_receipt(slices: list[dict[str, Any]]) -> str:
    """回报时间与本地收口不同。无可用回报时间时明确标出本地确认时间。"""
    for row in reversed(slices):
        if row.get("result") != "filled":
            continue
        stamp = str(row.get("traded_at") or "").strip()
        if len(stamp) in (5, 6) and stamp.isdigit():
            stamp = stamp.zfill(6)
            stamp = "%s:%s:%s" % (stamp[:2], stamp[2:4], stamp[4:])
        try:
            ts = datetime.datetime.strptime(stamp, "%H:%M:%S").strftime("%H:%M:%S")
            return "末笔POV成交回报" + ts
        except ValueError:
            return "末笔POV %s确认" % row["t"] if row.get("t") else ""
    return ""


def _l_fill_summary(item: dict[str, Any], reason: str) -> str:
    """L 收口说明：目标、竞价和补仓各买了多少、按回测还差多少、每片为什么没补、怎么收口的。"""
    code, name = str(item.get("ts_code", "")), str(item.get("name", ""))
    target = float(item.get("target_amount", 0.0) or 0.0)
    budget = item.get("budget") or {}
    total = float(item.get("total_asset", 0.0) or 0.0) or (
        float(budget.get("by_pct", 0.0) or 0.0) / float(budget["pct"]) if float(budget.get("pct", 0.0) or 0.0) > 0 else 0.0)
    share = (lambda amount: "/%.1f%%" % (100 * amount / total) if total > 0 else "")
    a_qty, a_amt = int(item.get("auction_filled_qty", 0) or 0), float(item.get("auction_cost", 0.0) or 0.0)
    p_qty, p_amt = int(item.get("filled_qty", 0) or 0), float(item.get("cost_amt", 0.0) or 0.0)
    have_qty, have_amt = a_qty + p_qty, a_amt + p_amt
    if have_qty <= 0 and (target <= 0 or not code):
        return "L今日未开仓：%s。" % reason
    parts = ["策略=L %s %s：目标%s%s" % (code, name, _fmt_wan(target), share(target)),
             "竞价成交%d股%s" % (a_qty, _fmt_wan(a_amt)) if a_qty else
             "竞价预挂未受理" if str(item.get("note", "")).startswith("竞价预挂未受理") else
             "竞价没挂（可用资金被ACE竞价预挂单冻结）" if item.get("auction_cash_limited") and not item.get("auction_order_id")
             else "竞价没成交",
             "开盘后补仓成交%d股%s" % (p_qty, _fmt_wan(p_amt)) if p_qty else "开盘后补仓0股",
             "累计%d股%s%s" % (have_qty, _fmt_wan(have_amt), share(have_amt))]
    if have_qty > 0 and have_amt > 0:
        parts.append("按QMT记录合计%.2f元，均价%.4f元" % (have_amt, have_amt / have_qty))
        if target > 0:
            parts.append("金额完成%.2f%%，剩余%.2f元" % (100 * have_amt / target, max(target - have_amt, 0.0)))
        receipt = _l_pov_receipt(item.get("slices") or [])
        if p_qty and receipt:
            parts.append(receipt)
    # 开盘价在第一片补仓时才记下；补仓一片都没执行到时用竞价成交均价（集合竞价统一价成交，即开盘价）
    open_px = float(item.get("open_price", 0.0) or 0.0) or (a_amt / a_qty if a_qty > 0 else 0.0)
    gap = 0
    if open_px > 0 and target > 0 and code:
        should = _l_buy_quantity(code, target, open_px)
        gap = max(should - have_qty, 0)
        parts.append("按回测（目标÷开盘价%.2f，按申报单位取整）应买%d股，%s" % (
            open_px, should, "还差%d股约%s" % (gap, _fmt_wan(gap * open_px)) if gap else "参考股数已买足"))
    text = "；".join(parts) + "。"
    every = list(item.get("slices") or [])
    pre = _l_prefill_text(every)
    if pre:
        text += pre + "。"
    slices = [x for x in every if not str(x.get("result", "")).startswith("prefill")]
    if gap and slices:
        why = []
        chase = [x for x in slices if x.get("result") == "over_chase"]
        if chase:
            top = max(float(x.get("last", 0.0) or 0.0) for x in chase)
            why.append("%s现价超过开盘价+%.0f%%的上限%.2f元（最高%.2f元）%s，不追" % (
                "、".join(x["t"] for x in chase), 100 * float(chase[0].get("pct", 0.0) or 0.0),
                float(chase[0].get("cap", 0.0) or 0.0), top, "或涨停" if any(x.get("limit_up") for x in chase) else ""))
        for key, words in _L_SLICE_WHY.items():
            hit = [x for x in slices if x.get("result") == key]
            if hit:
                why.append("%s%s" % ("、".join(x["t"] for x in hit),
                                     words % (100 * float(hit[0].get("pct", 0.0) or 0.0)) if "%" in words else words))
        got = [x for x in slices if x.get("result") == "filled"]
        if got:
            why.append("成交的片：" + "、".join("%s %d股@%.2f" % (x["t"], int(x.get("qty", 0)), float(x.get("price", 0)))
                                             for x in got))
        text += "没补上的原因（09:30:00开盘第一片阶梯挂单，之后每5分钟一片，10:30收口，共%d片）：%s。" % (len(slices), "；".join(why))
    elif gap and item.get("stage") == "pov":
        text += "开盘后补仓一片都没执行到（可能是程序重启或行情异常），请看日志。"
    return text + "收口：%s。" % reason


def _l_pov_finalize(state: dict[str, Any], reason: str) -> None:
    item = state["items"][0]
    if item.get("finalized"):
        return
    if item.get("stage") == "auction":
        # 最后一查只核对持仓，不再下单或撤单。未确认的竞价单保留给重启核对。
        cfg = load_json_config(PROJECT_ROOT / "config" / "config.json")
        _settle_ml_auction(item, cfg.get("broker", {}), str(state["date"]), L_LEG, closing=True)
    if item.get("stage") == "auction":
        # 未知状态不释放预留，不把原单写成零成交。避免收口、恢复时重复报警。
        if item.get("auction_close_warned"):
            return
        item["auction_close_warned"] = True
        _notify("buy_result", "⚠️ L竞价委托结果待核对",
                f"{item.get('ts_code', '')} 截至收口仍未确认竞价原单，未叠加补仓，不能认定为未成交。",
                level="timeSensitive")
        return
    item["done"], item["finalized"], item["done_reason"] = True, True, reason
    if stale_skip_text(item):
        reason = "%s；%s" % (reason, stale_skip_text(item))
    fq = int(item.get("filled_qty", 0) or 0)
    if fq > 0:
        today_str = today_beijing().strftime("%Y%m%d")
        avg = float(item["cost_amt"]) / fq
        _record_live_buy(
            recovery_context="L买入POV", order_id=f"lpov-{today_str}-{item['ts_code']}", ts_code=str(item["ts_code"]),
            name=str(item.get("name", "")), signal_date=str(item.get("signal_date", "")), buy_date=today_str,
            shares=fq, buy_price=avg, strategy_leg=L_LEG, exit_n_days=1, execution_channel="L买入POV",
            benchmark_open=float(item.get("open_price", 0.0) or 0.0), planned_order_qty=fq,
            planned_exit_date_override=str(item.get("exit_date", "")),
            component_order_ids=[str(o) for o in item.get("pov_order_ids", []) if str(o)], exit_rule="FIXED_T2_CLOSE",
        )
    # 2026-11-27（用户要求）：收口一定推一条，像A一样写清楚目标、竞价、补仓、还差多少、每片为什么没补
    title = ("✅ L开仓完成" if fq > 0 else
             "ℹ️ L开仓金额校准结束" if float(item.get("auction_cost", 0.0) or 0.0) else "ℹ️ L今日未开仓")
    _notify("buy_result", title, _l_fill_summary(item, reason))


def _l_pov_worker() -> None:
    try:
        config = load_json_config(PROJECT_ROOT / "config" / "config.json")
        broker_cfg = config.get("broker", {})
        today_str = today_beijing().strftime("%Y%m%d")
        open_retries = 0
        while True:
            now = now_beijing()
            with _l_state_lock:
                state = _l_load_state()
            if str(state.get("date", "")) != today_str or not state.get("items"):
                return
            item = state["items"][0]
            if item.get("done"):
                with _l_state_lock:
                    _l_pov_finalize(state, str(item.get("done_reason", "完成")))
                    _l_save_state(state)
                return
            if now.time() >= L_POV_END_TIME:
                with _l_state_lock:
                    _l_pov_finalize(state, "10:30收口")
                    _l_save_state(state)
                return
            if now.time() < L_POV_START_TIME:
                time.sleep(min((datetime.datetime.combine(now.date(), L_POV_START_TIME, tzinfo=now.tzinfo) - now).total_seconds(), 60))
                continue
            sent = len(item.get("order_ids") or [])
            try:
                _l_pov_round(state, broker_cfg, config, today_str)
                item.pop("error_streak", None)
            except Exception as exc:
                if not _refill_slice_failed(L_LEG, item, exc, sent):
                    _l_note_slice(item, "error", message=str(exc)[:60])
            with _l_state_lock:
                retry_soon = bool(item.pop("open_quote_pending", False))
                remaining = (float(item.get("target_amount", 0.0) or 0.0) - float(item.get("auction_cost", 0.0) or 0.0)
                             - float(item.get("cost_amt", 0.0) or 0.0))
                if item.get("stage") == "pov" and item.get("ts_code") and remaining < 1.0:
                    item["done"], item["done_reason"] = True, "目标金额已买足"
                if item.get("done"):
                    # 当场收口：M 按 L 今日占用定仓，L 一结束就要让出没用到的预留（不等下一片）
                    _l_pov_finalize(state, str(item.get("done_reason", "完成")))
                _l_save_state(state)
                if item.get("done"):
                    return
            if retry_soon and open_retries < OPEN_QUOTE_MAX_RETRIES:
                # 开盘头一分钟行情还是09:25竞价快照：几秒后重查，09:31起按原来的行情过时处理（2026-12-18起）
                open_retries += 1
                time.sleep(OPEN_QUOTE_RETRY_SECONDS)
                continue
            now2 = now_beijing()
            nxt = min(next_open_buy_pov_slice(now2),  # 第一片09:30:00之后是09:35:10
                      datetime.datetime.combine(now2.date(), L_POV_END_TIME, tzinfo=now2.tzinfo))
            _sleep_until_slice(nxt, minimum=1.0)  # 按墙钟复核到点再执行（防早醒把本片截止算成本片开始时间）
    except Exception as exc:
        _refill_thread_stopped(L_LEG, exc, _l_finalize_now)


def _l_finalize_now(reason: str) -> None:
    """按已成交收口并保存（重启时已过10:30、补仓线程异常退出时用）；没有今天的记录就不动。"""
    with _l_state_lock:
        state = _l_load_state()
        if state.get("items") and str(state.get("date", "")) == today_beijing().strftime("%Y%m%d"):
            _l_pov_finalize(state, reason)
            _l_save_state(state)


def _l_start_pov_worker() -> None:
    global _l_pov_thread
    try:
        config = load_json_config(PROJECT_ROOT / "config" / "config.json")
    except Exception as exc:
        logger().warning("[L] 读取配置失败，L买入POV不启动（L今日不开仓，不影响ACE和M）：%s", exc)
        return
    if not _l_live_enabled(config):
        return
    with _l_state_lock:
        if _l_pov_thread is not None and _l_pov_thread.is_alive():
            return
        if now_beijing().time() >= L_POV_END_TIME:
            _l_finalize_now("重启时已过10:30，按已成交收口")
            return
        _l_pov_thread = threading.Thread(target=_l_pov_worker, name="l-pov", daemon=True)
        _l_pov_thread.start()
