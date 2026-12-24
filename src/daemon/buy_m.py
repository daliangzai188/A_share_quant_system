"""策略M执行：09:20竞价预挂、09:26竞价结果、09:30~10:30买入POV。

由 scripts/trading_daemon.py 按职责纯搬移拆出（2026-11-14，项目优化第4步）；分层规则见 src/daemon/__init__.py。
"""
from __future__ import annotations

import datetime
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

from src.utils.config import load_json_config
from src.utils.time_utils import now_beijing, today_beijing
from src.market_rules import (
    BOARD_LOT_SHARES, STAR_MIN_ORDER_SHARES, market_segment, next_open_buy_pov_slice, open_buy_pov_submit_deadline,
    open_ladder_prices,
)
from src.portfolio_ace_m import (
    FRAMEWORK_ACE_M_L, L_LEG, M_LEG, ace_limits, m_budget, ml_joint_plan, position_in_family,
)
from src.daemon.common import (
    LADDER_PLACED,
    LADDER_STOP,
    POV_FIRST_SLICE_TIME,
    PROJECT_ROOT,
    _ml_auction_order,
    _ladder_hold_seconds,
    _ladder_outcome,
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
    _m_load_state, _m_save_state, _pov_load_state, _record_live_buy, _slot_released, load_pending_buys, load_positions,
)
from src.daemon.plans import (
    _blocked_c_aliases,
    _ace_gate_mode_for,
    _combined_open_action_for_current_mode,
    _limit_up_pct_for_stock,
    _l_live_enabled,
    _round_stock_price,
    framework_from_config,
    has_open_local_position,
    loss_streak_multiplier_for,
    read_cached_combined_decisions,
    st_open_forbidden,
)
from src.quote_freshness import OPEN_QUOTE_MAX_RETRIES, OPEN_QUOTE_RETRY_SECONDS, open_ladder_ready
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
from src.daemon.orders import (
    REFILL_CANCEL_CONFIRM_SECONDS, _adopt_submitted_auction, _confirm_fill, _refill_slice_failed, _refill_thread_stopped,
    _settle_ml_auction, _try_cancel_order,
)
from src.daemon.buy_l import _l_signal_for_today, l_commitment_for_m, l_commitment_revision


# ══════════════════════════════════════════════════════════════════════════════
# 策略 M 执行路径（2026-11-12 用户确认上线的 ACE + M）
# 规则与资金唯一来源：src/strategy_m.py、src/portfolio_ace_m.py；研究回测见 docs/strategy_m.md。
#   09:20 集合竞价：第一只合格候选限价预挂，不高于涨停价减一分（开盘涨停不成交，等同回测“开盘涨停买不进”）；
#   09:26 竞价后：成交即记账；残单留待开盘撤单确认，开盘涨停才换下一只；余量交 M 买入POV；
#   09:30~10:30 M买入POV：每5分钟一片，价格不超过开盘价+2%、不追涨停，10:30收口；
#   卖出：planned_exit_date（买入后下一个交易日）随A/C同一收盘平仓链路执行。
# ACE+M+L：ACE有计划或旧仓时M不开仓。M与L同日双计划的限额按计划锁定，L未成交也不放大M。
# ══════════════════════════════════════════════════════════════════════════════

M_SIGNAL_RECENT_PATH = PROJECT_ROOT / "reports" / "strategy_m" / "m_signals_recent.json"
M_POV_END_TIME = datetime.time(10, 30)
M_POV_START_TIME = POV_FIRST_SLICE_TIME  # 09:30:00开盘第一片阶梯挂单，之后09:35:10起每5分钟一片（2026-12-18起）
_m_state_lock = threading.RLock()
_m_pov_thread: threading.Thread | None = None


def _m_signal_for_today(today_str: str) -> dict[str, Any] | None:
    from src.rolling_signal_store import latest_signal_for_buy_date
    from src.strategy_m import m_sort_for_config, m_version_for

    signal = latest_signal_for_buy_date(M_SIGNAL_RECENT_PATH, today_str)
    if not signal:
        return None
    # 正式版本跟着配置里的M排序方式走（2026-11-27修复：ACE+M+L按涨停前5日涨幅排序，信号版本是M_VERSION_RET5，
    # 原来固定拿旧版本号比，新框架的M信号全被当成“版本不符”拒掉）；现行框架仍是原来的M_VERSION。
    try:
        expected = m_version_for(m_sort_for_config(load_json_config(PROJECT_ROOT / "config" / "config.json")))
    except Exception as exc:
        logger().error("读取配置失败，定不了M信号的正式版本，按fail-closed今日M不开仓：%s", exc)
        return None
    if str(signal.get("m_version", "")) != expected:
        logger().error("M信号版本%s与正式版本%s不一致，按fail-closed今日M不开仓。",
                       signal.get("m_version", ""), expected)
        return None
    if str(signal.get("status", "")) != "SIGNAL_READY" or not signal.get("candidates"):
        return None
    # 2026-12-10 收盘数据核对：M的候选来自同一份涨停池和日线，没和Tushare核对通过就不开（ACE因此没计划时M本会顶上82.5%）。
    try:
        from src.close_data_check import close_data_gate

        gate = close_data_gate(load_json_config(PROJECT_ROOT / "config" / "config.json"), PROJECT_ROOT, today_str)
    except Exception as exc:
        logger().error("读取收盘数据核对结果失败，按fail-closed今日M不开仓：%s", exc)
        return None
    if not gate["allowed"]:
        logger().error("%s", gate["reason"])
        return None
    from src.candidate_risk import filter_m
    signal, notes = filter_m(signal, today_str)
    for note in notes:
        logger().warning("M候选 %s", note)
    return signal


def _m_live_enabled(config: dict[str, Any]) -> bool:
    return (
        str(config.get("trade_mode", "")).lower() == "live"
        and bool(config.get("broker_adapter_enabled"))
        and bool(config.get("qmt_enabled"))
        and bool((config.get("strategy_m", {}) or {}).get("enabled", True))
    )


def _active_c_commitment(today_str: str, config: dict, pending=None) -> bool:
    """C 风控后续阻断不能释放已提交的竞价或尚在校准的承诺。昨天和已收口的 POV 不占今天。"""
    if not config.get("c_risk_enabled") or today_str != today_beijing().strftime("%Y%m%d"):
        return False
    orders = load_pending_buys() if pending is None else pending
    if any(str(order.get("strategy_leg", "")).strip().upper() == "C" for order in orders):
        return True
    state = _pov_load_state()
    return state.get("date") == today_str and any(
        str(it.get("strategy_leg", "")).strip().upper() == "C" and not it.get("done")
        for it in state.get("items", []))


def _m_ace_context(today_str: str, broker_positions: Any, total_asset: float, *, config=None) -> dict[str, Any]:
    """ACE今日是否占用资金（有可执行开仓动作或已有ACE持仓）、ACE相关股票、需为ACE预留的未成交目标金额。"""

    ace_codes: set[str] = set()
    plan_active = False
    combined = read_cached_combined_decisions()
    decisions = combined[0] if combined is not None else None
    orders_path = combined[1] if combined is not None else None
    if decisions is not None and _combined_open_action_for_current_mode(decisions):
        plan_active = True
        for _, row in decisions.iterrows():
            if str(row.get("side", "")).upper() == "BUY" and str(row.get("ts_code", "")):
                ace_codes.update(_ts_code_aliases(row.get("ts_code", "")))
        try:
            import pandas as pd

            if orders_path is not None and Path(orders_path).exists():
                orders = pd.read_csv(orders_path, dtype={"ts_code": str})
                for code in orders.get("ts_code", pd.Series(dtype=str)).dropna().astype(str):
                    ace_codes.update(_ts_code_aliases(code))
        except Exception as exc:
            logger().warning("读取ACE今日计划单代码失败（M仍按决策表代码回避）：%s", exc)
    held = [p for p in load_positions() if str(p.get("status", "")).lower() in {"open", "sell_pending"}]
    locked_out = [p for p in held if _slot_released(p, today_str)]   # 停牌锁住的旧仓：不挡 M，只占资金，同票照旧回避
    held_ace = [p for p in held if position_in_family(p, "ACE") and p not in locked_out]
    for p in held:
        if position_in_family(p, "ACE") or p in locked_out:
            ace_codes.update(_ts_code_aliases(p.get("ts_code", "")))
    ace_value = _strategy_only_market_value(broker_positions, family="ACE", occupying=True, as_of_date=today_str)
    locked_value = sum(_strategy_only_market_value(broker_positions, family=f, occupying=False, as_of_date=today_str)
                       for f in ("ACE", M_LEG))
    m_value = _strategy_only_market_value(broker_positions, family=M_LEG, occupying=True, as_of_date=today_str)
    reserve = 0.0
    if plan_active:
        limits = ace_limits(_ace_gate_mode_for(today_str), total_asset, m_value + locked_value)
        bought_today = sum(
            float(p.get("shares", 0) or 0) * float(p.get("buy_price", 0) or 0)
            for p in held_ace if str(p.get("buy_date", "")) == today_str
        )
        reserve = max(0.0, limits["target_amount"] - bought_today)
    # ACE今日已挂、待确认的买单（09:20竞价种子单等）冻结的钱：已从可用资金扣掉，M按现金定仓时不再重复预留
    frozen = 0.0
    pending = None
    try:
        pending = load_pending_buys()
        frozen = sum(
            float(order.get("qty", 0) or 0) * float(order.get("ref_price", 0) or 0)
            for order in pending
            if str(order.get("strategy_leg", "")).strip().upper() != M_LEG
        )
    except Exception as exc:
        logger().warning("读取ACE待成交买单失败，M按现金定仓时照旧全额给ACE预留：%s", exc)
    active = plan_active or bool(held_ace) or _active_c_commitment(today_str, config or {}, pending)
    return {"active": active, "plan_active": plan_active, "codes": ace_codes,
            "ace_value": ace_value, "m_value": m_value, "reserve": reserve, "frozen": frozen, "locked_value": locked_value}


def _m_framework_extras(config: dict[str, Any], today_str: str, broker_positions: Any,
                        *, total_asset: float = 0.0) -> dict[str, Any]:
    """ACE+M+L 新框架下 M 定仓的额外参数（L 占用、连亏降仓）与要回避的 L 股票；现行框架返回空（M 与原来完全相同）。"""
    if framework_from_config(config) != FRAMEWORK_ACE_M_L:
        return {"on": False, "kwargs": {}, "codes": set(), "l_unfilled": 0.0}
    streak = loss_streak_multiplier_for(today_str, config)
    l_cm = l_commitment_for_m(today_str, broker_positions, total_asset=total_asset, streak_mult=streak)
    return {"on": True, "codes": set(l_cm["codes"]), "l_unfilled": float(l_cm["unfilled"]), "streak": streak,
            "l_finalized": bool(l_cm["finalized"]), "l_revision": l_cm["revision"], "l_plan": l_cm.get("l_plan"),
            "kwargs": {"framework": FRAMEWORK_ACE_M_L, "l_value": l_cm["value"], "l_unfilled_target": l_cm["unfilled"],
                       "l_frozen_pending": l_cm["frozen"], "streak_mult": streak}}


def _m_sizing_snapshot(broker_cfg: dict, config: dict, today_str: str, codes: list[str] | None = None):
    """L 状态变化前后的两套估值不能拼在一起定仓。变化时重新查一次。"""
    shared_budget = framework_from_config(config) == FRAMEWORK_ACE_M_L
    for _ in range(2):
        before = l_commitment_revision(today_str) if shared_budget else None
        with _qmt_lock:
            adapter = _qmt_get(broker_cfg)
            account = adapter.query_account()
            positions = adapter.query_positions()
            account = guard_sizing_equity(account, positions, today_str)
            quotes = adapter.get_full_tick(codes) if codes is not None else {}
        extras = _m_framework_extras(
            config, today_str, positions, total_asset=float(getattr(account, "total_asset", 0.0) or 0.0),
        )
        if not shared_budget or before == extras["l_revision"]:
            return account, positions, quotes, extras
    raise RuntimeError("L持仓或预留在查询资金期间变化，暂不使用这组快照给M定仓")


def _m_plan_budget(item: dict, signal: dict | None, config: dict, today_str: str, ctx: dict, extras: dict,
                   account: Any, positions_live: Any) -> dict[str, float]:
    """竞价、选股重试和 L 释放预留统一定仓。首次双计划锁住 L 代码和 M 金额上限。"""
    banned = _blocked_c_aliases(today_str, config)
    ctx["codes"].update(banned)
    if extras["on"] and signal and not item.get("ml_l_code") and _l_live_enabled(config):
        # 优先用同一资金快照里的 L 计划；L 未预挂、状态尚未落盘时读取当日正式信号。
        plan = extras.get("l_plan") or _l_signal_for_today(today_str) or {}
        l_code = str(plan.get("ts_code", ""))
        if l_code and not (_ts_code_aliases(l_code) & banned) and not st_open_forbidden(l_code, plan.get("name", "")):
            old = [pos for pos in load_positions() if str(pos.get("status", "")).lower() in {"open", "sell_pending"}
                   and str(pos.get("buy_date", "")) != today_str]
            old_l = any(position_in_family(pos, L_LEG) and not _slot_released(pos, today_str) for pos in old
                        ) or _broker_has_preexisting_strategy_position(positions_live, today_str, family=L_LEG)
            # M、L 同日分仓要求账户里没有任何旧仓，停牌锁住的也算（和回放同一条件）。
            any_old = old_l or any(position_in_family(pos, L_LEG) or _slot_released(pos, today_str) for pos in old)
            if not old_l:
                ctx["codes"].update(_ts_code_aliases(l_code))
            m_codes = [str(c.get("ts_code", "")) for c in signal.get("candidates", [])
                       if not (_ts_code_aliases(c.get("ts_code", "")) & banned)
                       and not st_open_forbidden(c.get("ts_code", ""), c.get("name", ""))]
            if ml_joint_plan(ace_mode=_ace_gate_mode_for(today_str), l_self_allowed=plan.get("l_allowed"),
                             m_signal_date=signal.get("signal_date", ""), l_signal_date=plan.get("signal_date", ""),
                             l_code=l_code, m_codes=m_codes, has_old_position=any_old):
                item["ml_l_code"] = l_code
                # 同日恢复后，即使新查的连亏倍数变大，也不放宽已锁定的 L 同日计划。
                item["streak_mult"] = min(extras["streak"], float(plan.get("streak_mult", 1.0)))
    kwargs = dict(extras["kwargs"])
    if item.get("ml_l_code"):
        ctx["codes"].update(_ts_code_aliases(item["ml_l_code"]))
        kwargs["ml_joint"] = True
        kwargs["streak_mult"] = min(float(item["streak_mult"]), float(extras["streak"]))
    ace_value = ctx["ace_value"]
    if "l_value" in kwargs:   # 停牌锁住的旧仓和 L 占用一起从 99.5% 里先扣，和回放同一口径
        kwargs["l_value"] += ctx["locked_value"]
    else:
        ace_value += ctx["locked_value"]
    budget = m_budget(total_asset=float(getattr(account, "total_asset", 0.0) or 0.0),
                      available_cash=float(getattr(account, "available_cash", 0.0) or 0.0),
                      ace_active_today=ctx["active"], ace_value=ace_value, ace_unfilled_target=ctx["reserve"],
                      ace_frozen_pending=ctx["frozen"],
                      cash_buffer=float(config.get("live_trade", {}).get("cash_buffer_amount", 1000)), **kwargs)
    if item.get("ml_l_code"):
        # 现金限制解除时可以补回原计划，但不能随总资产上涨或连亏状态重读而放大。
        cap = item.setdefault("ml_amount_cap", budget["by_pct"])
        budget["by_pct"] = min(budget["by_pct"], cap)
        budget["amount"] = min(budget["amount"], cap)
    return budget


def _m_refresh_target_after_l(item: dict[str, Any], broker_cfg: dict, config: dict, today_str: str) -> None:
    """新框架：M 定仓时给 L 留了今日目标；L 收口后（买不进或只买到一部分）把没用到的预留还给 M，M 的目标按回放口径重算一次。"""
    if float(item.get("l_reserved", 0.0) or 0.0) <= 0:
        return
    account, positions_live, _, extras = _m_sizing_snapshot(broker_cfg, config, today_str)
    # 盘前 L 仍在核实或进程中断时，缺少 L 状态不能当作 L 已释放预留。
    if not extras["on"] or not extras["l_finalized"] or extras["l_unfilled"] > 0:
        return
    total_asset = float(getattr(account, "total_asset", 0.0) or 0.0)
    ctx = _m_ace_context(today_str, positions_live, total_asset, config=config)
    budget = _m_plan_budget(item, None, config, today_str, ctx, extras, account, positions_live)
    filled_amount = float(item.get("auction_cost", 0.0) or 0.0) + float(item.get("cost_amt", 0.0) or 0.0)
    new_target = max(0.0, min(budget["by_pct"], budget["by_total_cap"], filled_amount + budget["by_cash"]))
    item["l_reserved"] = 0.0
    if new_target > float(item.get("target_amount", 0.0) or 0.0):
        logger().warning("[M] L今日已收口，没用到的预留还给M：M目标%.0f→%.0f元。", float(item.get("target_amount", 0.0) or 0.0),
                         new_target)
        item["target_amount"] = new_target


def _m_buy_quantity(ts_code: str, amount: float, price: float) -> int:
    """科创板≥200股且可按1股递增；其余100股整数倍。保证 数量×价格 ≤ 金额。"""
    if amount <= 0 or price <= 0:
        return 0
    if market_segment(ts_code) == "star":
        qty = int(Decimal(str(amount)) / Decimal(str(price)))
        while qty > 0 and qty * price > amount + 1e-6:
            qty -= 1
        return qty if qty >= STAR_MIN_ORDER_SHARES else 0
    return _floor_buy_quantity_by_amount(amount, price, BOARD_LOT_SHARES)


def _m_upper_limit(quote: Any, ts_code: str, name: str) -> float:
    upper = float(getattr(quote, "upper_limit", 0.0) or 0.0) if quote is not None else 0.0
    if upper > 0:
        return upper
    pre_close = float(getattr(quote, "pre_close", 0.0) or 0.0) if quote is not None else 0.0
    if pre_close <= 0:
        return 0.0
    return _round_stock_price(pre_close * (1 + _limit_up_pct_for_stock(ts_code, name)))


def _m_submit_buy(broker_cfg: dict, *, ts_code: str, name: str, qty: int, price: float, signal_date: str,
                  today_str: str, exit_date: str, source_key: str, channel: str,
                  submit_deadline: str) -> tuple[bool, str, str]:
    from src.broker_adapter import OrderRequest

    if st_open_forbidden(ts_code, name):
        logger().error("⛔ [ST禁买] %s %s 命中ST/风险警示铁律，拦截M开仓委托。", ts_code, name)
        _notify("buy_result", "⛔ ST股禁买拦截",
                f"{ts_code} {name} 为ST/风险警示股，全局铁律禁止开仓，已拦截M开仓。", level="timeSensitive")
        return False, "", "ST禁买"
    request = OrderRequest(
        ts_code=ts_code, broker_code=ts_code, side="BUY", quantity=int(qty), price_type="FIXED_PRICE",
        price=float(price), strategy_name="A_SYSTEM_ABC", remark=f"M{channel}-{today_str}",
        strategy_leg=M_LEG, business_date=today_str, signal_date=signal_date, planned_exit_date=exit_date,
        purpose="OPEN", source_key=source_key, submit_deadline=submit_deadline,
        metadata={"execution_channel": f"M{channel}", "name": name, "exit_n_days": 1,
                  "planned_exit_date": exit_date},
    )
    with _qmt_lock:
        adapter = _qmt_get(broker_cfg)
    result = adapter.place_order(request)
    if not result.accepted:
        return False, "", str(result.message)
    return True, str(result.order_id or ""), ""


def _m_register_plan(item: dict[str, Any], today_str: str, status: str) -> None:
    """M本次开仓计划登记进成交完成率记录（2026-11-18）。以前M没有登记，逐笔汇总里M是“缺少原始计划”，
    也没有开盘基准，M的买入滑点和完成率都算不出来。目标股数按信号日收盘价折算（和ACE同口径）。"""
    code = str(item.get("ts_code", ""))
    target = float(item.get("target_amount", 0.0) or 0.0)
    reference = float(item.get("reference_price", 0.0) or 0.0)
    target_qty = _m_buy_quantity(code, target, reference) if reference > 0 else int(item.get("auction_qty", 0) or 0)
    auction_qty = int(item.get("auction_qty", 0) or 0)
    _track_execution(
        "register_entry_plan", entry_date=today_str, ts_code=code, name=str(item.get("name", "")),
        strategy_leg=M_LEG, signal_date=str(item.get("signal_date", "")), target_qty=target_qty,
        target_amount=target, reference_price=reference, auction_planned_qty=auction_qty,
        pov_planned_qty=max(target_qty - auction_qty, 0), planned_exit_date=str(item.get("exit_date", "")),
        status=status,
    )


def _m_exit_date(today_str: str) -> str:
    return next_n_trade_days(datetime.datetime.strptime(today_str, "%Y%m%d").date(), 1).strftime("%Y%m%d")


def _m_pick_candidate(
    signal: dict[str, Any],
    quotes: dict[str, Any],
    skip: set[str],
    ace_codes: set[str],
    *,
    require_open: bool,
    item: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """按排名取首个可买候选；开盘结果尚无法核实则等待该候选。"""
    for cand in sorted(signal.get("candidates", []), key=lambda c: int(c.get("rank", 999))):
        code = str(cand.get("ts_code", ""))
        name = str(cand.get("name", ""))
        if not code or code in skip:
            continue
        if any(alias in ace_codes for alias in _ts_code_aliases(code)):
            logger().info("M候选 %s %s 与ACE/L今日持仓或计划同票，按规则跳过。", code, name)
            continue
        if st_open_forbidden(code, name):
            logger().warning("M候选 %s %s 名称含ST/退，跳过。", code, name)
            continue
        quote = quotes.get(code)
        if require_open:
            blocked = buy_quote_stale_skip("M开盘补仓", code, name, quote, M_STALE_RESUME, item, open_retry=True)
            if blocked is not None:
                if blocked.retry_soon and item is not None:
                    item["open_quote_pending"] = True  # 开盘头一分钟行情还是竞价快照：几秒后重查，不算一片
                return None, True
        if quote is None or bool(getattr(quote, "suspended", False)):
            logger().info("M候选 %s %s 无行情或停牌，跳过。", code, name)
            continue
        upper = _m_upper_limit(quote, code, name)
        if upper <= 0:
            if require_open:
                logger().warning("M候选 %s %s 涨停价尚未确认，等待下一片复核。", code, name)
                return None, True
            continue
        if require_open:
            open_px = float(getattr(quote, "open_price", 0.0) or 0.0)
            if open_px <= 0:
                logger().warning("M候选 %s %s 开盘价尚未确认，等待下一片复核。", code, name)
                return None, True
            if open_px >= upper - 1e-6:
                logger().info("M候选 %s %s 开盘价%.2f已涨停，按回测口径买不进，跳过。", code, name, open_px)
                continue
        return dict(cand, upper_limit=upper), False
    return None, False


def job_m_premarket_buy() -> None:
    """09:20 M集合竞价预挂（在ACE的09:20预挂之后执行）。"""
    log = logger()
    today_str = today_beijing().strftime("%Y%m%d")
    try:
        config = load_json_config(PROJECT_ROOT / "config" / "config.json")
        if not _m_live_enabled(config):
            log.info("[M] 非实盘或M未启用，跳过M集合竞价预挂。")
            return
        if now_beijing().time() >= datetime.time(9, 25):
            log.warning("[M] 执行时已过09:25，M竞价预挂窗口关闭，交09:26竞价后路径处理。")
            return
        with _m_state_lock:
            state = _m_load_state()
            if str(state.get("date", "")) == today_str and state.get("items"):
                log.info("[M] 今日M已有执行记录，跳过重复预挂。")
                return
            adopted = _adopt_submitted_auction(M_LEG, today_str)
            if adopted is not None:
                _m_save_state({"date": today_str, "items": [adopted], "state_revision": int(state.get("state_revision", 0) or 0)})
                return
        if has_open_local_position(M_LEG):
            log.info("[M] 仍有M持仓（今日到期收盘卖出），M同一时间最多1只，今日不开新仓。")
            return
        signal = _m_signal_for_today(today_str)
        if signal is None:
            log.info("[M] 今日无M开仓信号。")
            return
        from src.live_order_gateway import LiveOrderGateway

        confirm = str(config.get("live_trade", {}).get("real_order_confirm_text", "A_SYSTEM_REAL_ORDER_CONFIRMED"))
        LiveOrderGateway(PROJECT_ROOT / "config" / "config.json").assert_real_order_allowed(confirm, side="BUY")
        broker_cfg = config.get("broker", {})
        codes = [str(c.get("ts_code", "")) for c in signal.get("candidates", []) if str(c.get("ts_code", ""))]
        account, positions_live, quotes, extras = _m_sizing_snapshot(broker_cfg, config, today_str, codes)
        if _broker_has_preexisting_strategy_position(positions_live, today_str, family=M_LEG):
            log.warning("[M] 券商仍有M旧仓，今日M不开新仓。")
            return
        total_asset = float(getattr(account, "total_asset", 0.0) or 0.0)
        ctx = _m_ace_context(today_str, positions_live, total_asset, config=config)
        if extras["on"] and ctx["active"]:
            log.info("[M] ACE+M+L：ACE今日有开仓计划或持仓，M今日不开仓。")
            return
        ctx["codes"] |= extras["codes"]
        allocation = {}
        budget = _m_plan_budget(allocation, signal, config, today_str, ctx, extras, account, positions_live)
        exit_date = _m_exit_date(today_str)
        skip: set[str] = set()
        while True:
            cand, _ = _m_pick_candidate(signal, quotes, skip, ctx["codes"], require_open=False)
            if cand is None:
                log.info("[M] 今日M候选均不可下单（ACE/L同票/ST/停牌/资金不足）。")
                return
            code, name = str(cand["ts_code"]), str(cand.get("name", ""))
            # m_budget 已扣掉 L 的预留、现金缓冲和组合上限。昨收取当日行情口径。
            price, qty, _ = _ml_auction_order(
                ts_code=code, upper_limit=float(cand["upper_limit"]),
                pre_close=float(getattr(quotes.get(code), "pre_close", 0.0) or 0.0),
                budget=budget["amount"], auction_cash=budget["amount"],
                quantity_fn=_m_buy_quantity, live_cfg=config.get("live_trade", {}),
            )
            if qty <= 0:
                log.warning("[M] %s %s 预算%.0f元不足一手（价%.2f），换下一只。", code, name, budget["amount"], price)
                skip.add(code)
                continue
            break
        item = {**allocation, "ts_code": code, "name": name, "signal_date": str(signal.get("signal_date", "")),
                "reference_price": float(cand.get("close", 0.0) or 0.0),
                "exit_date": exit_date, "target_amount": budget["amount"], "budget": budget,
                "ace_active": ctx["active"], "stage": "auction", "order_ids": [], "auction_order_id": "",
                "auction_qty": qty, "auction_price": price, "filled_qty": 0, "cost_amt": 0.0, "tried": [code], "slice_no": 0,
                "open_price": 0.0, "done": False}
        if extras["on"]:
            item["l_reserved"] = extras["l_unfilled"]
            item.setdefault("streak_mult", extras["streak"])
        ok, order_id, message = _m_submit_buy(broker_cfg, ts_code=code, name=name, qty=qty, price=price,
                                              signal_date=item["signal_date"], today_str=today_str,
                                              exit_date=exit_date, source_key=f"M_AUCTION|{today_str}|{code}",
                                              channel="竞价开仓", submit_deadline="09:24:50")
        if not ok:
            item["stage"] = "pov"
            item["note"] = f"竞价预挂未受理：{message}"
            log.error("[M] %s %s 竞价预挂未受理：%s，交09:30起的M买入POV。", code, name, message)
        else:
            item["auction_order_id"] = order_id
            item["order_ids"].append(order_id)
        with _m_state_lock:
            state = {"date": today_str, "items": [item], "state_revision": int(state.get("state_revision", 0) or 0)}
            _m_save_state(state)
        _m_register_plan(item, today_str, "M竞价预挂" if ok else "M竞价未受理，转开盘后POV")
        if ok:
            mode_text = "ACE同时占用，M用闲置资金" if ctx["active"] else "ACE空闲"
            pct_text = f"{budget['pct']:.2%}"
            if item.get("ml_l_code"):
                mode_text = "M与L同日计划"
                pct_text = f"{budget['pct'] * 100:.4f}".rstrip("0").rstrip(".") + "%"
            log.warning("⏳ [M竞价开仓] %s %s %d股 限价%.2f 预算%s（以本次开仓前总资产为基数；%s，规则比例上限%s）",
                        code, name, qty, price, _entry_amount_text(budget["amount"], total_asset), mode_text, pct_text)
            _notify("buy_result", "⏳ M集合竞价预挂",
                    f"策略=M {code} {name} {qty}股 限价{price:.2f}（不高于涨停价减0.01元，开盘涨停不成交）；"
                    f"预算{_entry_amount_text(budget['amount'], total_asset)}（以本次开仓前总资产为基数；"
                    f"{mode_text}，规则比例上限{pct_text}）；"
                    f"计划{exit_date[4:6]}-{exit_date[6:]}收盘卖出。")
    except Exception as exc:
        log.error("[M] 集合竞价预挂异常（M今日不开仓，不影响ACE）：%s", exc)


def m_unstarted_signal(today_str: str) -> dict[str, Any] | None:
    """今天有M候选、却还没有任何执行记录时返回候选单；已有记录、有M持仓、没有可开的候选都返回None。"""
    with _m_state_lock:
        state = _m_load_state()
    if (str(state.get("date", "")) == today_str and state.get("items")) or has_open_local_position(M_LEG):
        return None
    return _m_signal_for_today(today_str)


def job_m_after_auction() -> None:
    """09:26 核对竞价成交及残单，待补金额交 09:30 起的 M 买入 POV。"""
    log = logger()
    today_str = today_beijing().strftime("%Y%m%d")
    try:
        config = load_json_config(PROJECT_ROOT / "config" / "config.json")
        if not _m_live_enabled(config):
            return
        broker_cfg = config.get("broker", {})
        with _m_state_lock:
            state = _m_load_state()
        if str(state.get("date", "")) != today_str or not state.get("items"):
            # 09:20没跑成（重启/延迟）：竞价后直接按开盘价规则交给POV路径选股。
            item = _adopt_submitted_auction(M_LEG, today_str)
            if item is None:
                signal = m_unstarted_signal(today_str)
                if signal is None:
                    return
                item = {"ts_code": "", "stage": "select", "signal": signal, "order_ids": [], "filled_qty": 0,
                        "cost_amt": 0.0, "tried": [], "slice_no": 0, "done": False}
            state = {"date": today_str, "items": [item], "state_revision": int(state.get("state_revision", 0) or 0)}
        item = state["items"][0]
        if item.get("done"):
            return
        if item.get("stage") == "auction":
            _settle_ml_auction(item, broker_cfg, today_str, M_LEG)
        with _m_state_lock:
            _m_save_state(state)
        _m_start_pov_worker()
    except Exception as exc:
        log.error("[M] 竞价后处理异常（不影响ACE）：%s", exc)


def _m_settle_prefill(item: dict[str, Any], broker_cfg: dict) -> None:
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
        log.warning("[M] 查询开盘前预挂单成交异常：%s", exc)
    if fill is None or (int(getattr(fill, "filled_qty", 0) or 0) < qty and not bool(getattr(fill, "is_terminal", False))):
        _try_cancel_order(broker_cfg, order_id, code)
        time.sleep(2)
        try:
            with _qmt_lock:
                adapter = _qmt_get(broker_cfg)
                fill = adapter.get_order_fill(order_id)
        except Exception as exc:
            log.warning("[M] 预挂单撤单后复查异常：%s", exc)
    fq = int(getattr(fill, "filled_qty", 0) or 0) if fill is not None else 0
    if fq > 0:
        avg = float(getattr(fill, "avg_price", 0.0) or 0.0) or price
        item["filled_qty"] = int(item.get("filled_qty", 0) or 0) + fq
        item["cost_amt"] = float(item.get("cost_amt", 0.0) or 0.0) + fq * avg
        log.warning("✅ [M] %s %s 开盘前预挂成交%d股@%.2f", code, item.get("name", ""), fq, avg)
    else:
        log.info("[M] %s 开盘前预挂%d股@%.2f开盘没成交，已撤单，接着按5分钟一片补。", code, qty, price)
    item["prefill_settled"] = True


M_STALE_RESUME = "行情恢复后下一片接着补，仍到10:30收口"


def _m_pov_round(state: dict[str, Any], broker_cfg: dict, config: dict, today_str: str) -> None:
    """M买入POV执行一片：stage=select 时按开盘规则选股；stage=pov 时补足剩余目标金额。"""
    log = logger()
    deadline = open_buy_pov_submit_deadline(now_beijing())
    item = state["items"][0]
    item.pop("open_quote_pending", None)  # 只反映本次执行；开盘行情还是竞价快照时下面重新标上
    if not _settle_ml_auction(item, broker_cfg, today_str, M_LEG):
        return  # 等下一片复核。程序重启直接进入 POV 时也不能越过原单。
    lt = config.get("live_trade", {})
    chase = float(lt.get("pov_chase_cap", 0.02))
    part = float(lt.get("pov_participation", 0.10))
    signal = item.get("signal") or _m_signal_for_today(today_str)
    if item.get("stage") == "select":
        from src.candidate_risk import filter_m
        signal, _ = filter_m(signal, today_str)
        if signal is None:
            item["done"], item["done_reason"] = True, "无M信号"
            return
        codes = [str(c.get("ts_code", "")) for c in signal.get("candidates", []) if str(c.get("ts_code", ""))]
        def read_selection():
            account, positions, quotes, extras = _m_sizing_snapshot(broker_cfg, config, today_str, codes)
            return quotes, account, positions, extras

        quotes, account, positions_live, extras = _read_pov_snapshot(read_selection, deadline)
        total_asset = float(getattr(account, "total_asset", 0.0) or 0.0)
        ctx = _m_ace_context(today_str, positions_live, total_asset, config=config)
        if extras["on"] and ctx["active"]:
            item["done"], item["done_reason"] = True, "ACE今日有开仓计划或持仓，M今日不开仓（ACE+M+L）"
            return
        ctx["codes"] |= extras["codes"]
        budget = _m_plan_budget(item, signal, config, today_str, ctx, extras, account, positions_live)
        if extras["on"]:
            item["l_reserved"] = extras["l_unfilled"]
        cand, pending = _m_pick_candidate(
            signal, quotes, set(item.get("tried", [])), ctx["codes"], require_open=True, item=item,
        )
        if pending:
            return
        if cand is None:
            item["done"], item["done_reason"] = True, "M候选均开盘涨停/停牌/与ACE或L同票，今日不买"
            log.info("[M] %s", item["done_reason"])
            return
        quote = quotes.get(str(cand["ts_code"]))
        item.update({"ts_code": str(cand["ts_code"]), "name": str(cand.get("name", "")),
                     "reference_price": float(cand.get("close", 0.0) or 0.0), "auction_qty": 0,
                     "signal_date": str(signal.get("signal_date", "")), "exit_date": _m_exit_date(today_str),
                     "target_amount": budget["amount"], "budget": budget, "ace_active": ctx["active"],
                     "open_price": float(getattr(quote, "open_price", 0.0) or 0.0),
                     "stage": "pov"})
        item.setdefault("tried", []).append(item["ts_code"])
        item.pop("signal", None)
        _m_register_plan(item, today_str, "M开盘后POV买入")
    code, name = str(item["ts_code"]), str(item.get("name", ""))
    if item.get("prefill_order_id") and not item.get("prefill_settled"):
        _m_settle_prefill(item, broker_cfg)
    if _ts_code_aliases(code) & _blocked_c_aliases(today_str, config):
        item["done"], item["done_reason"] = True, "同票命中 C 风险排除，停止补仓"
        return
    if framework_from_config(config) == FRAMEWORK_ACE_M_L and _active_c_commitment(today_str, config):
        item["done"], item["done_reason"] = True, "C 仍有待确认委托或开盘补仓，停止 M 补仓"
        return
    if float(item.get("l_reserved", 0.0) or 0.0) > 0:
        try:
            _m_refresh_target_after_l(item, broker_cfg, config, today_str)
        except Exception as exc:
            log.warning("[M] L收口后重算M目标失败，M按原目标继续：%s", exc)
    def read_slice():
        with _qmt_lock:
            return (_qmt_get(broker_cfg).get_full_tick([code]),)

    quote = _read_pov_snapshot(read_slice, deadline)[0].get(code)
    if quote is None:
        return
    auction_open = float(item.get("auction_open_price", 0.0) or 0.0)
    # 阶梯挂价的开盘价：竞价成交价，竞价没成交就用当天09:25竞价结果里的开盘价（open_ladder_ready已核对时间）
    ladder_open = auction_open or float(getattr(quote, "open_price", 0.0) or 0.0)
    ladder = (not int(item.get("slice_no", 0) or 0) and not item.get("open_ladder_done") and ladder_open > 0
              and open_ladder_ready(quote, now_beijing()))
    # 行情过时不按旧价挂单，也不更新成交额基线，行情恢复后下一片按这段时间的真实成交额补回（2026-12-11起）。
    # 开盘第一片阶梯挂单例外：只用09:25就定了的开盘价挂，不用旧行情价（2026-12-18起，用户同意）。
    blocked = None if ladder else buy_quote_stale_skip("M开盘补仓", code, name, quote, M_STALE_RESUME, item,
                                                       open_retry=True)
    if blocked is not None:
        if blocked.retry_soon:
            item["open_quote_pending"] = True  # 开盘头一分钟行情还是竞价快照：几秒后重查，不算一片
        return
    open_px = (ladder_open if ladder else float(getattr(quote, "open_price", 0.0) or 0.0)) or auction_open
    item["open_price"] = open_px
    upper = _m_upper_limit(quote, code, name)
    last = float(getattr(quote, "last_price", 0.0) or 0.0)
    filled_amount = float(item.get("auction_cost", 0.0) or 0.0) + float(item.get("cost_amt", 0.0) or 0.0)
    remaining = float(item.get("target_amount", 0.0) or 0.0) - filled_amount
    ask1 = 0.0
    asks = getattr(quote, "ask_prices", None)
    if asks and len(asks) >= 1 and float(asks[0] or 0) > 0:
        ask1 = float(asks[0])
    if open_px <= 0 or last <= 0 or upper <= 0:
        return
    # 追价上限取整到分后当委托价上限，现价超过取整后的上限才跳过（同 A 的 POV；2026-11-27 修复：原来拿取整后的
    # 委托价和没取整的上限比，开盘价×1.02 向上取整时卖一价一到上限就整片跳过，现价在上限内也补不上）
    cap_price = _round_stock_price(open_px * (1 + chase))
    price = _round_stock_price(min(x for x in (ask1 or last, cap_price, upper - 0.01) if x > 0))
    if not ladder and (last >= upper - 1e-6 or last > cap_price + 1e-6):
        log.info("[M POV] %s 现价%.2f超过开盘价+%.0f%%（上限%.2f）或涨停，本片不追。", code, last, chase * 100, cap_price)
        return
    prev_amt = float(item.get("last_market_amount", 0.0) or 0.0)
    cum_amt = float(getattr(quote, "amount", 0.0) or 0.0)
    flow = max(cum_amt - prev_amt, 0.0) if prev_amt > 0 else cum_amt
    item["last_market_amount"] = cum_amt
    slice_amount = min(remaining, max(part * flow, 0.0))
    qty = _m_buy_quantity(code, slice_amount, price)
    if qty > 0 and ladder:   # 按成交额这一片买得到才走阶梯；买不到一手照原来处理、等下一片
        if not _m_open_ladder(item, broker_cfg, quote, today_str, deadline, chase, slice_amount):
            _restore_market_amount(item, prev_amt)
        return
    if qty <= 0:
        if _m_buy_quantity(code, remaining, price) <= 0:
            item["done"], item["done_reason"] = True, "剩余目标不足一手"
        return
    item["slice_no"] = int(item.get("slice_no", 0)) + 1
    _m_place_slice(item, broker_cfg, qty, price, today_str, deadline, f"M_POV|{today_str}|{code}|{item['slice_no']}")


def _m_open_ladder(item: dict[str, Any], broker_cfg: dict, quote: Any, today_str: str, deadline: str, chase: float,
                   slice_amount: float) -> bool:
    """M开盘第一片阶梯挂单（2026-12-18起，用户同意）：竞价成交价就是开盘价，不等QMT行情更新，09:30:00起按
    开盘价+2% → 开盘价 → 开盘价−2%从高到低各试一次，券商明确拒单才试下一档，同一时间只有一张单。
    受理的那一档挂到下一片前15秒再撤（开盘冲高常在第2分钟回落）；各档都被拒、没发出或没有可挂的档，回到行情重查（09:31前每2秒）。
    """
    code, name = str(item["ts_code"]), str(item.get("name", ""))
    prices = open_ladder_prices(float(item["open_price"]), chase, float(getattr(quote, "upper_limit", 0.0) or 0.0),
                                float(getattr(quote, "lower_limit", 0.0) or 0.0))
    item["slice_no"] = 1

    def try_price(price: float, step: int) -> str:
        qty = _m_buy_quantity(code, slice_amount, price)
        if qty <= 0:
            return LADDER_STOP
        return _m_place_slice(item, broker_cfg, qty, price, today_str, deadline,
                              f"M_POV|{today_str}|{code}|1|LADDER{step}", ladder_step=step)

    outcome = _run_open_ladder(prices, try_price)
    item["open_ladder_done"] = True
    if outcome == LADDER_PLACED:
        return True
    item["slice_no"] = 0
    item["open_quote_pending"] = True  # 回到行情重查：09:31前每2秒查，拿到连续竞价行情按现价挂
    logger().warning("[M POV] %s %s 开盘阶梯挂单没挂上（%s，挂价%s），改为09:31前每2秒重查行情、按现价挂。", code, name,
                     outcome, "/".join(f"{x:.2f}" for x in prices) or "无")
    return False


def _m_place_slice(item: dict[str, Any], broker_cfg: dict, qty: int, price: float, today_str: str, deadline: str,
                   source_key: str, ladder_step: int = 0) -> str:
    """提交一片M补仓买单并确认成交（没成交撤单再复查）；返回阶梯挂单用的结果。"""
    log = logger()
    code, name = str(item["ts_code"]), str(item.get("name", ""))
    ok, order_id, message = _m_submit_buy(
        broker_cfg, ts_code=code, name=name, qty=qty, price=price, signal_date=str(item.get("signal_date", "")),
        today_str=today_str, exit_date=str(item.get("exit_date", "")),
        source_key=source_key, channel="买入POV", submit_deadline=deadline)
    if not ok:
        (log.warning if ladder_step else log.error)("[M POV] %s 第%d片%s未受理：%s", code, item["slice_no"],
                                                     f"开盘阶梯第{ladder_step}档{price:.2f}" if ladder_step else "", message)
        return _ladder_outcome(False, message)
    item.setdefault("order_ids", []).append(order_id)
    # POV 片单号单独记：收口记账只合并 POV 片（竞价那笔已在09:26单独记账），
    # 否则组合意图成交量会把竞价成交重复计入，触发持仓对账保护。
    item.setdefault("pov_order_ids", []).append(order_id)
    fill = _confirm_fill(broker_cfg, order_id, qty, "M买入POV",
                         timeout_sec=_ladder_hold_seconds(deadline, 60) if ladder_step else 60)  # 阶梯挂单挂到下一片前
    if int(getattr(fill, "filled_qty", 0) or 0) < qty and not bool(getattr(fill, "is_terminal", False)):
        _try_cancel_order(broker_cfg, order_id, code)
        # 等到委托终态再记最终成交数（2026-12-23起；以前只等2秒查一次，撤单回报晚到会漏记成交）；全查不到时保留撤单前已知的数
        final = _confirm_fill(broker_cfg, order_id, qty, "M买入POV终态",
                              timeout_sec=REFILL_CANCEL_CONFIRM_SECONDS, poll_sec=2)
        if int(getattr(final, "filled_qty", 0) or 0) >= int(getattr(fill, "filled_qty", 0) or 0):
            fill = final
    fq = int(getattr(fill, "filled_qty", 0) or 0)
    if fq > 0:
        avg = float(getattr(fill, "avg_price", 0.0) or 0.0) or price
        item["filled_qty"] = int(item.get("filled_qty", 0)) + fq
        item["cost_amt"] = float(item.get("cost_amt", 0.0)) + fq * avg
        log.warning("✅ [M POV] %s %s 第%d片成交%d股@%.2f", code, name, item["slice_no"], fq, avg)
    return _ladder_outcome(True, "", fq, getattr(fill, "status_code", None))


def _m_pov_finalize(state: dict[str, Any], reason: str) -> None:
    item = state["items"][0]
    if item.get("finalized"):
        return
    if item.get("stage") == "auction":
        # 最后一查只核对持仓，不再下单或撤单。未确认的竞价单保留给重启核对。
        cfg = load_json_config(PROJECT_ROOT / "config" / "config.json")
        _settle_ml_auction(item, cfg.get("broker", {}), str(state["date"]), M_LEG, closing=True)
    if item.get("stage") == "auction":
        # 未知状态不释放预留，不把原单写成零成交。避免收口、恢复时重复报警。
        if item.get("auction_close_warned"):
            return
        item["auction_close_warned"] = True
        _notify("buy_result", "⚠️ M竞价委托结果待核对",
                f"{item.get('ts_code', '')} 截至收口仍未确认竞价原单，未叠加补仓，不能认定为未成交。",
                level="timeSensitive")
        return
    item["done"], item["finalized"], item["done_reason"] = True, True, reason
    if stale_skip_text(item):
        reason = "%s；%s" % (reason, stale_skip_text(item))
    if item.get("slice_errors"):
        reason += "；其中%d片执行出错，没补" % int(item["slice_errors"])
    fq = int(item.get("filled_qty", 0) or 0)
    if fq > 0:
        today_str = today_beijing().strftime("%Y%m%d")
        avg = float(item["cost_amt"]) / fq
        _record_live_buy(
            recovery_context="M买入POV", order_id=f"mpov-{today_str}-{item['ts_code']}", ts_code=str(item["ts_code"]),
            name=str(item.get("name", "")), signal_date=str(item.get("signal_date", "")), buy_date=today_str,
            shares=fq, buy_price=avg, strategy_leg=M_LEG, exit_n_days=1, execution_channel="M买入POV",
            benchmark_open=float(item.get("open_price", 0.0) or 0.0),
            planned_order_qty=fq, planned_exit_date_override=str(item.get("exit_date", "")),
            component_order_ids=[str(o) for o in item.get("pov_order_ids", []) if str(o)], exit_rule="FIXED_T2_CLOSE",
        )
        _notify("buy_result", "✅ M开仓完成",
                f"策略=M {item['ts_code']} {item.get('name', '')} POV成交{fq}股 均价{avg:.2f}；"
                f"累计开仓{_fmt_wan(float(item.get('auction_cost', 0.0) or 0.0) + fq * avg)}（{reason}）。")
    elif not float(item.get("auction_cost", 0.0) or 0.0):
        _notify("buy_result", "ℹ️ M今日未开仓", f"M今日未成交：{reason}。")


def _m_pov_worker() -> None:
    try:
        config = load_json_config(PROJECT_ROOT / "config" / "config.json")
        broker_cfg = config.get("broker", {})
        today_str = today_beijing().strftime("%Y%m%d")
        open_retries = 0
        while True:
            now = now_beijing()
            with _m_state_lock:
                state = _m_load_state()
            if str(state.get("date", "")) != today_str or not state.get("items"):
                return
            item = state["items"][0]
            if item.get("done"):
                with _m_state_lock:
                    _m_pov_finalize(state, str(item.get("done_reason", "完成")))
                    _m_save_state(state)
                return
            if now.time() >= M_POV_END_TIME:
                with _m_state_lock:
                    _m_pov_finalize(state, "10:30收口")
                    _m_save_state(state)
                return
            if now.time() < M_POV_START_TIME:
                time.sleep(min((datetime.datetime.combine(now.date(), M_POV_START_TIME, tzinfo=now.tzinfo) - now).total_seconds(), 60))
                continue
            with _m_state_lock:
                sent = len(item.get("order_ids") or [])
                try:
                    _m_pov_round(state, broker_cfg, config, today_str)
                    item.pop("error_streak", None)
                except Exception as exc:
                    _refill_slice_failed(M_LEG, item, exc, sent)
                retry_soon = bool(item.pop("open_quote_pending", False))
                remaining = float(item.get("target_amount", 0.0) or 0.0) - float(item.get("auction_cost", 0.0) or 0.0) - float(item.get("cost_amt", 0.0) or 0.0)
                if item.get("stage") == "pov" and item.get("ts_code") and remaining < 1.0:
                    item["done"], item["done_reason"] = True, "目标金额已买足"
                _m_save_state(state)
            if retry_soon and not item.get("done") and open_retries < OPEN_QUOTE_MAX_RETRIES:
                # 开盘头一分钟行情还是09:25竞价快照：几秒后重查，09:31起按原来的行情过时处理（2026-12-18起）
                open_retries += 1
                time.sleep(OPEN_QUOTE_RETRY_SECONDS)
                continue
            now2 = now_beijing()
            nxt = min(next_open_buy_pov_slice(now2),  # 第一片09:30:00之后是09:35:10
                      datetime.datetime.combine(now2.date(), M_POV_END_TIME, tzinfo=now2.tzinfo))
            _sleep_until_slice(nxt, minimum=1.0)  # 按墙钟复核到点再执行（防早醒把本片截止算成本片开始时间）
    except Exception as exc:
        _refill_thread_stopped(M_LEG, exc, _m_finalize_now)


def _m_finalize_now(reason: str) -> None:
    """按已成交收口并保存（重启时已过10:30、补仓线程异常退出时用）；没有今天的记录就不动。"""
    with _m_state_lock:
        state = _m_load_state()
        if state.get("items") and str(state.get("date", "")) == today_beijing().strftime("%Y%m%d"):
            _m_pov_finalize(state, reason)
            _m_save_state(state)


def _m_start_pov_worker() -> None:
    global _m_pov_thread
    with _m_state_lock:
        if _m_pov_thread is not None and _m_pov_thread.is_alive():
            return
        if now_beijing().time() >= M_POV_END_TIME:
            _m_finalize_now("重启时已过10:30，按已成交收口")
            return
        _m_pov_thread = threading.Thread(target=_m_pov_worker, name="m-pov", daemon=True)
        _m_pov_thread.start()
