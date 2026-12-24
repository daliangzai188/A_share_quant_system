"""定时任务（跨模块编排）：08:50推送、09:00计划、09:20预挂、09:26同步、09:30开盘、14:40撤买单、
盘中重启恢复开仓任务。

由 scripts/trading_daemon.py 按职责纯搬移拆出（2026-11-14，项目优化第4步）；分层规则见 src/daemon/__init__.py。
"""
from __future__ import annotations

import datetime
from typing import Any

from src.portfolio_ace_m import FRAMEWORK_ACE_M_L
from src.trade_recovery import broker_order_aliases
from src.utils.config import load_json_config
from src.utils.time_utils import now_beijing, today_beijing
from src.daemon.common import (
    PROJECT_ROOT,
    _entry_amount_text,
    _ac_auction_order,
    _notify,
    _notify_once_per,
    _track_execution,
    is_trade_day,
    logger,
    to_float,
)
from src.daemon.state import (
    _append_pending_buys,
    _exit_account_fingerprint,
    _l_load_state,
    _m_load_state,
    _pov_active_today,
    _trade_intent_store,
    load_pending_buys,
)
from src.daemon.plans import (
    AllocationError,
    _ac_allocation,
    _checked_ac_order_cap,
    _combined_open_action_for_current_mode,
    _l_live_enabled,
    _select_unique_buy_order_for_action,
    _signal_day_amount,
    has_combined_action,
    framework_from_config,
    has_open_local_position,
    has_position_bought_today,
    load_combined_decisions,
    read_cached_combined_decisions,
    st_open_forbidden,
)
from src.daemon.qmt import (
    guard_sizing_equity,
    _broker_has_preexisting_strategy_position,
    _qmt_get,
    _qmt_lock,
    _qmt_query_account_positions,
    _non_ace_market_value,
    _strategy_only_market_value,
    reconcile_missing_local_positions,
)
from src.daemon.buy import (
    _broker_position_quantity_and_cost,
    _enqueue_opening_pov_from_plan,
    _new_buy_execution_gate,
    _notify_new_buy_gate_block,
    _pov_enqueue,
    _premarket_buy_price,
    _start_pov_worker,
    _start_premarket_buy_monitor,
    confirm_pending_premarket_buys,
    resize_buy_orders_for_live_account,
)
from src.daemon.buy_l import _reserve_ace_auction_for_l, job_l_after_auction, l_unstarted_signal
from src.daemon.buy_m import _m_live_enabled, job_m_after_auction, m_unstarted_signal
from src.daemon.close import check_and_close_positions, confirm_auction_exit_orders
from src.daemon.reports import (
    OPEN_PLAN_DEFAULT_EXECUTION_CUTOFF,
    _retry_morning_plan_notification_if_needed,
    push_open_plan_notification,
    report_next_day_candidates,
)


def job_premarket_sell() -> None:
    """09:23 重查逾期持仓，防止09:20平仓检查被延迟。"""
    if now_beijing().time() < datetime.time(9, 23):
        logger().warning("09:23平仓检查提前唤醒，本轮跳过。")
        return
    try:
        check_and_close_positions()
    except Exception as exc:
        logger().error("09:23 平仓检查异常：%s", exc)


def job_premarket_position_sync() -> None:
    """09:26 集合竞价成交确认：确认09:20买单 + 同步09:23平仓成交。

    9:25集合竞价撮合完成后，券商委托/持仓会更新：
    1. 先确认09:20预挂买单，成交则立刻记录本地持仓；未成交但仍排队则不撤单。
    2. 再核对竞价里挂的逾期平仓单，按券商成交价回写（2026-12-24）。
    3. 本地持仓统一按“连续3次完整快照缺少对应code”同步。
    """
    logger().info("===== 盘前持仓同步（09:26）=====")

    config = load_json_config(PROJECT_ROOT / "config" / "config.json")
    qmt_enabled = bool(config.get("broker_adapter_enabled")) and bool(config.get("qmt_enabled"))
    if not qmt_enabled:
        logger().info("[盘前持仓同步] 模拟盘，跳过实盘查询。")
        logger().info("===== 盘前持仓同步完成 =====")
        return

    try:
        confirm_pending_premarket_buys(confirm_source="09:26")
    except Exception as e:
        logger().error("09:26 盘前买单成交确认异常：%s —— 请手动核对！", e)

    broker_cfg = config.get("broker", {})
    synced_any = False
    try:
        synced_any = confirm_auction_exit_orders(broker_cfg) > 0
    except Exception as e:
        logger().error("09:26 竞价平仓确认异常：%s —— 平仓看门狗每分钟继续确认。", e)

    try:
        with _qmt_lock:
            adapter = _qmt_get(broker_cfg)
            _, live_positions = _qmt_query_account_positions(adapter)
    except Exception as e:
        logger().error("[盘前持仓同步] 查询实盘持仓失败：%s", e)
        logger().info("===== 盘前持仓同步完成 =====")
        return

    cleared = reconcile_missing_local_positions(
        live_positions,
        "盘前持仓同步09:26",
        snapshot_complete=True,
    )
    synced_any = synced_any or cleared > 0

    if not synced_any:
        logger().info("[盘前持仓同步] 无需同步（本地与实盘持仓一致）。")
        logger().info("===== 盘前持仓同步完成 =====")
        return

    # 持仓已更新，重新运行组合状态机刷新今日决策
    logger().info("[盘前持仓同步] 持仓已更新，重新生成今日组合决策...")
    try:
        from src.combined_live_engine import CombinedLiveEngine
        engine = CombinedLiveEngine(PROJECT_ROOT / "config" / "config.json")
        engine.write_plan()
        logger().info("✅ [盘前持仓同步] 组合决策已刷新，后续09:30补充买入任务将使用最新决策。")
    except Exception as e:
        logger().error("[盘前持仓同步] 刷新组合决策失败：%s，09:30补充买入将沿用旧决策。", e)

    logger().info("===== 盘前持仓同步完成 =====")


def job_preopen_plan() -> None:
    """09:00 提前生成组合状态机计划。

    A/C 的盘前开仓信息都来自上个交易日收盘后已有数据。
    因此开仓计划不需要等到09:20才计算；09:00先生成，09:20复核后可以直接挂单。
    """
    logger().info("===== 盘前计划生成（09:00）=====")
    combined = load_combined_decisions()
    if combined is None:
        # 2026-07-09 事故链第一环：09:00生成失败（共享盘IO慢180秒超时）后
        # 干等到09:20才现场重算，可能耗时数分钟并错过集合竞价。
        # 失败后立即重试一次，把恢复动作留在09:00~09:06的富余时段。
        logger().warning("09:00 组合状态机生成失败，立即重试一次（避免拖累09:20预挂窗口）。")
        combined = load_combined_decisions()
    if combined is None:
        logger().error("09:00 组合状态机决策生成两次失败，09:20将现场重算（可能影响集合竞价排队）。")
        return
    logger().info("09:00 组合状态机计划已生成，09:20复核后如有开仓计划将按预算和竞价容量限价预挂。")
    # 早盘开仓计划推送已前移至 08:50 独立任务(job_morning_plan_push)：
    # 正常情况09:00不重复推；仅当08:50通知没有成功落标时，利用距09:20仍有
    # 20分钟的窗口补发，避免“交易能下单、用户却没收到早盘计划”的静默故障。
    try:
        _retry_morning_plan_notification_if_needed("09:00计划生成完成")
    except Exception as exc:
        logger().warning("09:00早盘计划通知兜底失败（不改变下单）：%s", exc)
    logger().info("===== 盘前计划生成完成 =====")


def job_morning_plan_push() -> None:
    """08:50 早盘推送今日开仓计划(2026-07-24 用户要求从09:00前移)。

    推送读的是昨晚收盘流水线已生成的信号缓存(planned_orders)，与 09:00 的
    计划生成无依赖——纯轻活，提前到 08:50 让 09:00 专心干正事。
    有计划推详细(策略/股票/股数/金额)，无计划明示"今日无新开仓计划"。
    """
    logger().info("===== 早盘开仓计划推送（08:50）=====")
    try:
        report_next_day_candidates()
        push_open_plan_notification("早盘")
    except Exception as e:
        logger().warning("早盘开仓计划推送异常(不影响交易)：%s", e)


def _premarket_submit_auction_order(
    OrderRequest, row, today_str, broker_cfg, pending_buys, ts_code, name_s, qty, price_label, price,
    signal_date_s, total_target_qty, total_target_amount, min_acceptable_amount, hard_cap_amount,
    equity_snapshot,
):
    """提交09:20竞价预挂单；受理后原子追加待确认买单（从 _premarket_buy_one_order 拆出，语句原样）。"""
    logger().warning("⏳ [盘前买入] %s %s  %d股  %s=%.2f元", ts_code, name_s, qty, price_label, price)

    request = OrderRequest(
        ts_code=ts_code,
        broker_code=str(row.get("broker_code", ts_code)),
        side="BUY",
        quantity=qty,
        price_type="FIXED_PRICE",
        price=price,
        strategy_name=str(row.get("strategy_name", "A_SYSTEM_ABC")),
        remark=f"盘前买入-{price_label}-{today_str}",
        strategy_leg=str(row.get("strategy_leg", "")).upper(),
        business_date=today_str,
        signal_date=signal_date_s,
        planned_exit_date=str(row.get("planned_exit_date", "")),
        purpose="OPEN",
        source_key=(
            f"PREMARKET_OPEN|{today_str}|{row.get('strategy_leg', '')}|{ts_code}"
        ),
        submit_deadline="09:24:50",
        metadata={
            "execution_channel": "盘前买入",
            "name": name_s,
            "strategy_branch_id": str(
                row.get("matched_strategy_branch_ids", "")
            ),
            "condition_profile_ids": str(
                row.get("matched_condition_profile_ids", "")
            ),
            "exit_rule": str(row.get("exit_rule", "")),
        },
    )
    with _qmt_lock:
        adapter = _qmt_get(broker_cfg)
    cash_before = row.get("live_available_cash_snapshot")
    if cash_before is not None:
        cash_before = float(cash_before)
    allocation = _ac_allocation(row, today_str)
    with _reserve_ace_auction_for_l(request, cash_before, allocation):
        result = adapter.place_order(request)

        if result.accepted:
            # 09:20集合竞价预挂单09:25开始撮合，此处不立即记录持仓，落盘待确认，09:30按实盘成交确认
            raw_exit_n = row.get("exit_n_days", None)
            exit_n = int(float(raw_exit_n)) if raw_exit_n is not None and str(raw_exit_n) not in {"", "nan"} else 2
            pending_order = {
                "order_id": str(result.order_id or f"premarket-{today_str}-{ts_code}"),
                "ts_code": ts_code,
                "name": name_s,
                "signal_date": signal_date_s,
                "strategy_leg": str(row.get("strategy_leg", "")),
                "qty": qty,
                "ref_price": price,
                "exit_n": exit_n,
                "planned_exit_date": str(row.get("planned_exit_date", "")).split(".")[0],
                "strategy_branch_id": str(row.get("matched_strategy_branch_ids", "")),
                "condition_profile_ids": str(row.get("matched_condition_profile_ids", "")),
                "exit_rule": str(row.get("exit_rule", "")),
                "entry_target_qty": total_target_qty,
                "entry_target_amount": total_target_amount,
                "al_allocation": allocation,
                "entry_min_acceptable_amount": min_acceptable_amount,
                "entry_hard_cap_amount": hard_cap_amount,
                "entry_equity_snapshot": equity_snapshot,
                "available_cash_snapshot": cash_before,
            }
            # 券商受理一笔就原子追加一笔。若落盘失败，统一进程恢复会在
            # 新进程启动交易线程前按SQLite意图和QMT真实状态接管。
            _append_pending_buys([pending_order])
            pending_buys.append(pending_order)
            logger().info("✅ [盘前买入] %s %s %d股 @%.2f 委托已受理（09:20预挂，待09:30确认成交）",
                          ts_code, name_s, qty, price)
        else:
            logger().error("❌ [盘前买入] %s %s 提交失败：%s", ts_code, name_s, result.message)


def _premarket_buy_one_order(
    pov_enabled, actual_amount_rebalance_enabled, OrderRequest, row, quote_map, positions_live, today_str,
    broker_cfg, lt_cfg, pov_items, pending_buys, config,
):
    """09:20为一条计划单挂竞价买单，登记台账并安排POV补足（从 job_premarket_buy 拆出，语句原样）。"""
    try:
        ts_code  = str(row["ts_code"])
        name_s   = str(row.get("name", ""))
        qty      = int(row.get("round_lot_shares", 0))
        if qty <= 0:
            return

        signal_date_s = str(row.get("signal_date", ""))

        # 取价必须在 register_entry_plan 之前，台账登记的才是真正挂出去的股数。
        # 本次目标是最终实际成交额，不是09:20参考价×股数；集合竞价种子单
        # 必须按最终委托价核本次最坏成交硬顶，实际开盘价确定后的金额缺口
        # 交给09:30~10:30原有POV按真实成交额动态补足。
        quote = quote_map.get(ts_code)
        price, price_label = _premarket_buy_price(quote, ts_code, name_s, signal_date_s)
        if price <= 0:
            logger().warning("09:20 %s %s 无法获取涨停价/估算涨停价/卖档价格，跳过。", ts_code, name_s)
            return
        target_actual_amount = to_float(row.get("live_target_amount", 0.0))
        min_acceptable_amount = to_float(row.get("live_min_acceptable_amount", 0.0))
        hard_cap_amount = to_float(row.get("live_hard_cap_amount", 0.0))
        equity_snapshot = to_float(row.get("live_equity_snapshot", 0.0))
        available_cash_snapshot = to_float(row.get("live_available_cash_snapshot", 0.0))
        order_cap = _checked_ac_order_cap(row, today_str, config, _ac_allocation(row, today_str),
                                     equity_snapshot, target_actual_amount, hard_cap_amount, equity_snapshot)
        if order_cap is not None:
            if _broker_position_quantity_and_cost(positions_live, ts_code)[0] > 0:
                logger().warning("限仓同票已有持仓，禁止再次竞价预挂 %s。", ts_code)
                return
            hard_cap_amount = min(hard_cap_amount, order_cap)
        reference_price = to_float(row.get("reference_price", 0.0))
        sig_amt_pov = _signal_day_amount(ts_code, signal_date_s.strip().split(".")[0])
        ceiling = price
        price, total_target_qty, qty_auction, auction_cap, pov_auction_share = _ac_auction_order(
            upper_limit=ceiling, pre_close=to_float(getattr(quote, "pre_close", 0.0)),
            target_qty=qty, auction_cash=hard_cap_amount, reference_price=reference_price,
            signal_day_amount=sig_amt_pov, live_cfg=lt_cfg, pov_enabled=pov_enabled,
        )
        if price < ceiling:
            price_label = "竞价限价"
        if total_target_qty < qty:
            logger().info("[盘前买入] %s %s 本次硬顶%s，目标%d股→%d股，竞价%d股，最终限价%.2f。",
                          ts_code, name_s, _entry_amount_text(hard_cap_amount, equity_snapshot),
                          qty, total_target_qty, qty_auction, price)
        if total_target_qty <= 0:
            logger().error(
                "❌ [盘前买入] %s %s 本次目标%s不可执行或按委托价%.2f元不足一手"
                "（QMT可用现金%.2f万，本次硬顶%s），放弃本笔。",
                ts_code, name_s, _entry_amount_text(target_actual_amount, equity_snapshot),
                price, available_cash_snapshot / 1e4,
                _entry_amount_text(hard_cap_amount, equity_snapshot),
            )
            _notify("buy_result", "⚠️ 资金不足放弃开仓",
                    f"{ts_code} {name_s} 按委托价{price:.2f}元折算不足一手"
                    f"（可用现金{available_cash_snapshot / 1e4:.2f}万，本次硬顶"
                    f"{_entry_amount_text(hard_cap_amount, equity_snapshot)}），今日放弃开仓。",
                    level="timeSensitive")
            return

        qty = qty_auction
        total_target_amount = target_actual_amount
        pov_planned_qty = max(total_target_qty - qty, 0)
        pov_target_amount = 0.0
        if pov_planned_qty:
            smooth_amt = max(total_target_amount - qty * reference_price, 0.0)
            if reference_price <= 0 or sig_amt_pov <= 0:
                    logger().error(
                    "⛔ [POV] %s %s 无法可靠计算集合竞价容量（参考价%.3f、信号日成交额%.0f），竞价挂0股；"
                    "本次完整目标%s交给09:30后POV按实时成交量执行。",
                    ts_code, name_s, reference_price, sig_amt_pov,
                    _entry_amount_text(total_target_amount, equity_snapshot),
                )
            else:
                logger().warning(
                    "✂️ [POV] %s %s 竞价段限%.1f万(信号日成交%.0f万×%.2f%%),"
                    "竞价挂%d股；09:30后按实际成交额重算目标缺口（当前预估%.1f万）。",
                    ts_code, name_s, auction_cap / 1e4, sig_amt_pov / 1e4,
                    pov_auction_share * 100, qty, smooth_amt / 1e4,
                )
            pov_target_amount = smooth_amt

        if st_open_forbidden(ts_code, name_s):
            logger().error("⛔ [ST禁买] %s %s 命中ST/风险警示铁律，拦截09:20盘前买入委托。", ts_code, name_s)
            _notify("buy_result", "⛔ ST股禁买拦截",
                    f"{ts_code} {name_s} 为ST/风险警示股，全局铁律禁止开仓，已拦截盘前买入。",
                    level="timeSensitive")
            return

        # 无论竞价段是否按流动性拆分，只要启用实际金额校准就建立一个POV状态。
        # 09:30先读取竞价真实成交额；若已达本次目标立即结束，低于目标才使用
        # 原09:30~10:30分片框架补足。这样不新增独立补单系统，也不改变选股。
        if pov_enabled and actual_amount_rebalance_enabled:
            raw_exit_pov = row.get("exit_n_days", None)
            exit_n_pov = int(float(raw_exit_pov)) if raw_exit_pov is not None and str(raw_exit_pov) not in {"", "nan"} else 2
            baseline_qty, baseline_cost = _broker_position_quantity_and_cost(
                positions_live, ts_code
            )
            pov_items.append({
                "ts_code": ts_code, "name": name_s,
                "strategy_leg": str(row.get("strategy_leg", "")),
                "signal_date": signal_date_s,
                "broker_code": str(row.get("broker_code", ts_code)),
                "strategy_name": str(row.get("strategy_name", "A_SYSTEM_ABC")),
                "exit_n": exit_n_pov, "sig_amt": sig_amt_pov,
                "planned_exit_date": str(row.get("planned_exit_date", "")).split(".")[0],
                "strategy_branch_id": str(row.get("matched_strategy_branch_ids", "")),
                "condition_profile_ids": str(row.get("matched_condition_profile_ids", "")),
                "exit_rule": str(row.get("exit_rule", "")),
                "target_amt": total_target_amount, "remain_amt": total_target_amount,
                "target_actual_amount": total_target_amount,
                "al_allocation": _ac_allocation(row, today_str),
                "min_acceptable_amount": min_acceptable_amount,
                "hard_cap_amount": hard_cap_amount,
                "equity_snapshot": equity_snapshot,
                "available_cash_snapshot": available_cash_snapshot,
                "broker_baseline_qty": baseline_qty,
                "broker_baseline_cost_amount": baseline_cost,
                "total_target_qty": total_target_qty,
                "total_target_amt": total_target_amount,
                "reference_price": reference_price,
                "auction_planned_qty": qty,
                "pov_planned_qty": pov_planned_qty,
                "filled_qty": 0, "cost_amt": 0.0, "slice_no": 0,
                "prev_cum_amount": 0.0, "done": False,
            })
            # 即使竞价段原本足以容纳全部参考股数，也必须由POV复核实际金额。
            pov_target_amount = max(total_target_amount - qty * reference_price, 0.0)

        _track_execution(
            "register_entry_plan",
            entry_date=today_str, ts_code=ts_code, name=name_s,
            strategy_leg=str(row.get("strategy_leg", "")),
            signal_date=signal_date_s,
            target_qty=total_target_qty,
            target_amount=total_target_amount,
            reference_price=reference_price,
            auction_planned_qty=qty,
            pov_planned_qty=pov_planned_qty,
            pov_target_amount=pov_target_amount,
            status="待竞价确认并按实际成交额POV校准" if (
                pov_enabled and actual_amount_rebalance_enabled
            ) else "待竞价执行",
        )

        if qty <= 0:
            logger().warning(
                "[POV] %s %s 竞价段不足一手，本次目标%s全部交给09:30后POV。",
                ts_code, name_s, _entry_amount_text(total_target_amount, equity_snapshot),
            )
            return
        _premarket_submit_auction_order(
            OrderRequest, row, today_str, broker_cfg, pending_buys, ts_code, name_s, qty, price_label, price,
            signal_date_s, total_target_qty, total_target_amount, min_acceptable_amount, hard_cap_amount,
            equity_snapshot,
        )

    except Exception as e:
        logger().error("盘前买入异常（%s）：%s", row.get("ts_code"), e)


def job_premarket_buy() -> None:
    """09:20集合竞价预挂当前组合计划；有旧仓时不提交新买单。"""
    logger().info("===== 集合竞价买入预挂（09:20）=====")

    # 平仓最高优先：逾期持仓（如昨日平仓失败残留）先于一切买入动作清理。
    # 2026-07-09 事故：共享盘IO慢曾导致盘前任务拖延、逾期仓无人处理。
    # 平仓检查冗余挂载到09:20/09:23/09:30，
    # 任一任务存活即可完成清理；无逾期仓时本调用毫秒级返回。
    try:
        check_and_close_positions()
    except Exception as e:
        logger().error("09:20 平仓检查异常：%s", e)

    # 09:25集合竞价撮合后不能再把“09:20涨停价预挂”伪装成竞价委托。
    # 调度器现在会补跑被前一任务拖延的节点，因此这里必须用真实市场时段硬挡：
    # 错过竞价就留给09:30确认/POV链路，绝不在09:25-09:30静默段盲发买单。
    if now_beijing().time() >= datetime.time(9, 25):
        logger().error(
            "⛔ 09:20集合竞价买入任务执行时已到%s，竞价预挂窗口已关闭；"
            "本轮禁止提交，交09:30开盘确认/补买链路处理。",
            now_beijing().strftime("%H:%M:%S"),
        )
        _notify(
            "buy_result",
            "⚠️ 集合竞价预挂窗口已错过",
            "09:20买入任务执行延迟到09:25之后，系统已禁止伪竞价下单；"
            "09:30会按真实持仓、在途委托和组合计划继续确认或补买。",
            level="timeSensitive",
        )
        return

    if has_position_bought_today("ACE"):
        logger().info("09:20 今日已有买入成交，跳过集合竞价买入预挂。")
        return

    combined = read_cached_combined_decisions()
    if combined is None:
        logger().warning("09:20 未找到今日组合状态机缓存，临时生成一次；若耗时较长可能影响集合竞价排队。")
        combined = load_combined_decisions()
    decisions          = combined[0] if combined is not None else None
    combined_orders_path = combined[1] if combined is not None else None
    if decisions is None:
        logger().error("09:20 组合状态机决策获取失败，跳过集合竞价买入预挂。")
        return

    open_action = _combined_open_action_for_current_mode(decisions)
    if not open_action:
        logger().info("09:20 今日无开仓计划，跳过集合竞价买入预挂。")
        return

    config     = load_json_config(PROJECT_ROOT / "config" / "config.json")
    qmt_enabled = bool(config.get("broker_adapter_enabled")) and bool(config.get("qmt_enabled"))
    if not qmt_enabled:
        logger().info("[盘前买入] 模拟盘，跳过实盘挂单。")
        return

    import pandas as pd
    if combined_orders_path is None or not combined_orders_path.exists():
        logger().error("09:20 找不到计划单文件，跳过集合竞价买入预挂。")
        return
    try:
        orders = pd.read_csv(combined_orders_path)
    except Exception as e:
        logger().error("09:20 读取计划单失败：%s", e)
        return

    buy_orders = _select_unique_buy_order_for_action(
        orders,
        open_action,
        context="09:20集合竞价预挂",
    )
    if buy_orders.empty:
        logger().info("09:20 没有与正式动作匹配的唯一买入行，跳过。")
        return

    broker_cfg = config.get("broker", {})
    confirm    = config.get("live_trade", {}).get("real_order_confirm_text", "A_SYSTEM_REAL_ORDER_CONFIRMED")
    today_str  = today_beijing().strftime("%Y%m%d")

    from src.broker_adapter import OrderRequest
    from src.live_order_gateway import LiveOrderGateway
    gateway = LiveOrderGateway(PROJECT_ROOT / "config" / "config.json")
    try:
        gateway.assert_real_order_allowed(confirm, side="BUY")
    except RuntimeError as e:
        logger().error("❌ [盘前买入] 下单条件不满足：%s", e)
        _notify_new_buy_gate_block("09:20集合竞价预挂", str(e))
        return

    with _qmt_lock:
        adapter = _qmt_get(broker_cfg)
        account = adapter.query_account()
        positions_live = adapter.query_positions()
        account = guard_sizing_equity(account, positions_live, today_str)

    # 实盘执行层必须以券商真实持仓为准。ACE旧仓（含今日到期/待卖）尚未清空时，
    # 即使组合计划文件因缓存或旧版本仍带BUY，也要在任何委托提交前直接拦截。
    # 当日集合竞价/POV已成交的同一笔新仓不属于“旧仓”，不会误伤后续拆单。
    if _broker_has_preexisting_strategy_position(positions_live):
        logger().warning("🚫 [盘前买入] 券商仍有ACE旧仓，取消ACE衔接开仓；本轮全部买单跳过。")
        _notify(
            "buy_result",
            "🚫 ACE旧仓未清空，跳过本轮ACE开仓",
            "券商仍实际持有ACE旧仓（含今日到期或待卖仓）；ACE家族内部串行持仓，本轮ACE买单全部取消。",
            level="timeSensitive",
        )
        return

    ts_codes = buy_orders["ts_code"].dropna().astype(str).tolist()
    with _qmt_lock:
        adapter   = _qmt_get(broker_cfg)
        quote_map = adapter.get_full_tick(ts_codes)

    # 按账户资金缩放订单：只计策略持仓市值，打新中签/人工持仓不挤占策略额度；
    # 但所有未清空的策略仓都计入，不再排除今日到期仓。
    try:
        buy_orders = resize_buy_orders_for_live_account(
            planned_orders=buy_orders,
            account=account,
            # 与回放共用信号日参考价计算目标股数，竞价最新价不能提前改变定量。
            # 实时昨收、涨停价仍从原 quote_map 交给竞价定量和限价函数。
            quote_map={},
            current_market_value=_strategy_only_market_value(
                positions_live,
                exclude_due_today=False,
                family="ACE",
                occupying=True,
            ),
            transition_full_cash=False,
            m_market_value=_non_ace_market_value(positions_live),
            broker_positions=positions_live,
        )
    except AllocationError as exc:
        logger().error("[盘前买入] A/C 定仓校验失败，本轮不预挂：%s", exc)
        _notify("buy_result", "⚠️ 盘前定仓校验未通过", f"本轮未预挂，开盘补仓仍需重新校验。{exc}",
                level="timeSensitive")
        return

    lt_cfg = config.get("live_trade", {})
    pov_enabled = bool(lt_cfg.get("pov_enabled", True))
    actual_amount_rebalance_enabled = bool(
        lt_cfg.get("entry_actual_amount_rebalance_enabled", True)
    )
    pov_items: list[dict[str, Any]] = []

    pending_buys: list[dict[str, Any]] = []
    for _, row in buy_orders.iterrows():
        _premarket_buy_one_order(
            pov_enabled, actual_amount_rebalance_enabled, OrderRequest, row, quote_map, positions_live,
            today_str, broker_cfg, lt_cfg, pov_items, pending_buys, config,
        )

    if pending_buys:
        _start_premarket_buy_monitor()
        # 开仓计划通知：09:20预挂成功即推送，让用户开盘前就知道今日买什么，
        # 不必等09:30成交确认。金额按实际委托限价估算，竞价可能不成交。
        # 预挂失败的场景由09:30补买路径的“开仓执行降级”告警覆盖。
        plan_parts = []
        for b in pending_buys:
            qty_b = int(b.get("qty", 0))
            rp_b = float(b.get("ref_price", 0.0))
            plan_parts.append(
                f"策略{b.get('strategy_leg','')} {b.get('ts_code','')} {b.get('name','')} "
                f"{qty_b}股（预挂{rp_b:.2f}元，预估约{qty_b * rp_b / 10000:.2f}万）"
                f"；本次目标{_entry_amount_text(to_float(b.get('entry_target_amount', 0.0)), to_float(b.get('entry_equity_snapshot', 0.0)))}"
                f"，验收下限{_entry_amount_text(to_float(b.get('entry_min_acceptable_amount', 0.0)), to_float(b.get('entry_equity_snapshot', 0.0)))}"
                f"，硬顶{_entry_amount_text(to_float(b.get('entry_hard_cap_amount', 0.0)), to_float(b.get('entry_equity_snapshot', 0.0)))}"
            )
        _notify("buy_result", "📋 今日开仓计划已预挂",
                "；".join(plan_parts) + "。09:20集合竞价预挂完成，若竞价成交则按开盘价结算，"
                "09:30确认实际成交额后，低于本次目标的缺口由现有POV在本次硬顶内校准。",
                level="timeSensitive")
    if pov_items:
        _pov_enqueue(pov_items)
    logger().info("===== 盘前买入挂单完成（受理%d笔，待开盘确认；POV平滑段=%d笔）=====",
                  len(pending_buys), len(pov_items))


def job_morning() -> None:
    logger().info("===== 盘前任务（09:20）=====")

    # ① 平仓检查 —— 最高优先级，独立执行
    try:
        check_and_close_positions()
    except Exception as e:
        logger().error("平仓检查异常：%s —— 请立即手动检查持仓！", e)

    combined = load_combined_decisions()
    decisions = combined[0] if combined is not None else None
    if decisions is None:
        logger().error("组合状态机决策生成失败，早盘不执行A/C买入预览。")
        return

    # ② A/C 买入信号 —— 本方法先完成09:20复核，调度器随后调用 job_premarket_buy 提交。
    if has_combined_action(decisions, "ALLOW_ABC_BUY_PREVIEW"):
        logger().info("组合状态机允许A/C买入；09:20复核完成后立即集合竞价预挂，09:30确认成交/必要时补单。")
    else:
        logger().info("组合状态机未允许A/C买入，跳过。")

    logger().info("===== 盘前任务完成 =====")


def job_opening_buy(*, recovery_only: bool = False) -> None:
    logger().info("===== 开盘买入任务（09:30）=====")

    # 平仓检查冗余点③：确保逾期清理不因09:20/09:23被挤而丢失（见 job_premarket_buy 处注释）
    try:
        check_and_close_positions()
    except Exception as e:
        logger().error("09:30 平仓检查异常：%s", e)

    # 先确认09:20盘前买单是否在开盘成交，再决定是否需要补单
    try:
        confirm_pending_premarket_buys()
    except Exception as e:
        logger().error("盘前买单成交确认异常：%s —— 请手动核对！", e)

    if _pov_active_today():
        # POV平滑段正在分片买入剩余仓位:补买路径必须让位,否则重复建仓。
        logger().info("09:30 POV平滑段执行中，剩余买入由POV线程接管，跳过开盘补买。")
        _start_pov_worker()
        logger().info("===== 开盘买入任务完成 =====")
        return

    if has_position_bought_today("ACE"):
        logger().info("09:30 检测到今日已有买入成交（09:20盘前买入已成交），跳过重复买入。")
        logger().info("===== 开盘买入任务完成 =====")
        return

    if load_pending_buys():
        logger().info("09:30 仍有09:20盘前买单在排队/待补挂，跳过新的开盘补买，避免重复委托。")
        logger().info("===== 开盘买入任务完成 =====")
        return

    if recovery_only:
        logger().warning(
            "开盘恢复确认已完成；当前已过普通开盘补买宽限，不新建A/C买单。"
        )
        logger().info("===== 开盘买入恢复任务完成 =====")
        return

    combined = load_combined_decisions()
    decisions = combined[0] if combined is not None else None
    combined_orders_path = combined[1] if combined is not None else None
    if decisions is None:
        logger().error("组合状态机决策生成失败，09:30不执行买入。")
        return

    # 与09:20共用同一个动作解析器，避免新增策略腿后两个入口名单漂移：
    # 当前正式腿序为 A > C，一个组合计划只执行最高优先动作一次。
    open_action = _combined_open_action_for_current_mode(decisions)

    if open_action:
        buy_gate_ok, buy_gate_reason = _new_buy_execution_gate()
        if not buy_gate_ok:
            _notify_new_buy_gate_block("09:30开盘执行", buy_gate_reason)
            logger().info("===== 开盘买入任务完成（新增BUY门禁阻断）=====")
            return

    # 走到这里=今日有买入窗口但09:20预挂链路没有产生持仓、也没有待确认单
    # （预挂失败/未执行/被拒）。属于执行降级：失去集合竞价排队优势；普通
    # A/C普通候选不再一次性整单追买，而是建立同一套持久化POV任务。
    # （2026-07-03 德冠新材即此场景：预挂未生效，09:30补买20.33，事后才发现。）
    if open_action:
        logger().warning(
            "09:20盘前预挂未生效；先建立09:30持久化POV，确认接管后再发送降级通知。"
        )

    action_reason = {
        "ALLOW_ABC_BUY_PREVIEW": "A/C 09:30开仓",
    }
    attempted_buy = bool(open_action)
    accepted_buy = False
    if open_action:
        action_label = action_reason.get(open_action, f"{open_action} 09:30开仓")
        if now_beijing().time() >= OPEN_PLAN_DEFAULT_EXECUTION_CUTOFF:
            # 调度器如果在09:35后才补跑09:30任务，不再从旧计划新建POV。
            logger().warning(
                "%s实际执行时已过普通候选09:35恢复宽限；不再新建买入POV，"
                "不追买原候选。",
                action_label,
            )
        else:
            accepted_buy = _enqueue_opening_pov_from_plan(
                combined_orders_path,
                open_action=open_action,
                reason=action_label,
            )

    if accepted_buy:
        _notify(
            "buy_result",
            "⚠️ 开仓执行已降级并接管",
            "09:20盘前预挂未生效；09:30已成功落盘并启动持久化POV，继续遵守"
            "本次目标金额、验收下限、+2%追价保护和本次硬顶。",
            level="timeSensitive",
        )

    if not attempted_buy:
        logger().info("09:30无A/C买入计划。")
    elif not accepted_buy and not has_position_bought_today("ACE"):
        logger().warning(
            "09:30 %s开仓未提交成功/未成交；不追补其他静态候选。",
            open_action,
        )

    logger().info("===== 开盘买入任务完成 =====")


def startup_catchup_opening_buy() -> None:
    """盘中重启守护进程时，恢复A/C的开盘确认，以及开盘后仍在执行的POV（L、M见 startup_catchup_ml）。

    09:20-09:25 的竞价预挂窗口由调度器走和09:20定时任务同一条路（ACE→L→M）；09:25之后不再补挂集合竞价单，
    等09:30开盘流程处理。（E 2026-12-18 删除，不再有E延迟开仓。）
    """
    now = now_beijing()
    if not is_trade_day(now.date()):
        return
    if datetime.time(9, 0) <= now.time() < datetime.time(9, 20):
        logger().info("启动补检：当前已过09:00未到09:20，先补生成今日组合计划。")
        job_preopen_plan()
        return
    if datetime.time(9, 25) <= now.time() < datetime.time(9, 30):
        logger().warning("启动补检：已过09:25集合竞价申报窗口，不再补挂，等09:30开盘流程。")
        return
    if datetime.time(9, 30) <= now.time() < datetime.time(9, 35):
        # 进程可能恰在开盘切换时重启。此窗口仍属于既有09:30确认/补单和
        # POV执行模型；先恢复竞价成交、在途单及真实金额缺口，不把它误判成
        # “整天已错过”并放弃已有成交。
        logger().warning("启动补检：当前位于09:30-09:35，立即恢复开盘成交确认/补单链路。")
        job_opening_buy()
        return
    if (
        datetime.time(9, 35) <= now.time() < datetime.time(10, 30)
        and load_pending_buys()
    ):
        # 只恢复09:20已提交委托的成交/撤残单/POV归属，绝不因重启在9:35后
        # 新建普通开盘买单。
        logger().warning("启动补检：发现09:20遗留待确认买单，先恢复真实成交与终态，不追补新普通买单。")
        job_opening_buy(recovery_only=True)
        # 先等在途委托核清。
        family = "ACE" if framework_from_config() == FRAMEWORK_ACE_M_L else None
        if load_pending_buys() or has_position_bought_today(family) or has_open_local_position(family) or _pov_active_today():
            return
    if not (datetime.time(9, 20) <= now.time() < datetime.time(14, 55)):
        return
    if _pov_active_today():
        logger().info("启动补检：今日实际成交额POV仍在执行/待恢复，恢复POV线程。")
        _start_pov_worker()


def startup_catchup_ml() -> None:
    """09:26~09:35重启、09:20又没跑成时，把L、M交给09:30起的补仓线程（2026-12-23起；以前这种情况当天静默不开）。

    只补没有今天记录的：有记录的，启动时已经恢复了补仓线程，两边同时写会丢成交。
    """
    today_str = today_beijing().strftime("%Y%m%d")
    for leg, load_state, job in (("L", _l_load_state, job_l_after_auction), ("M", _m_load_state, job_m_after_auction)):
        state = load_state()
        if str(state.get("date", "")) != today_str or not state.get("items"):
            logger().warning("启动补检：%s今天还没有执行记录，补做竞价后处理。", leg)
            job()


def notify_ml_not_started(source: str) -> None:
    """L、M今天有计划，过了09:35却没有任何执行记录时推送（2026-12-23起；A/C 见 job_open_plan_fill_check）。

    有记录的，收口时会推送成交和没买的原因，这里不重复。只读检查：不下单、不补开（回测按开盘价买）。
    """
    log = logger()
    try:
        config = load_json_config(PROJECT_ROOT / "config" / "config.json")
        today_str = today_beijing().strftime("%Y%m%d")
        missed = []
        if _l_live_enabled(config):
            signal = l_unstarted_signal(today_str, config)
            if signal is not None:
                missed.append(("L", f"{signal.get('ts_code', '')} {signal.get('name', '')}"))
        if _m_live_enabled(config):
            combined = read_cached_combined_decisions()
            # ACE+M+L 下 ACE 有计划或持仓时，M 本来就不开
            ace_busy = framework_from_config(config) == FRAMEWORK_ACE_M_L and (
                has_open_local_position("ACE")
                or bool(combined is not None and _combined_open_action_for_current_mode(combined[0])))
            signal = None if ace_busy else m_unstarted_signal(today_str)
            if signal is not None:
                first = min(signal["candidates"], key=lambda c: int(c.get("rank", 999)))
                missed.append(("M", f"首选{first.get('ts_code', '')} {first.get('name', '')}"))
        for leg, text in missed:
            body = (f"{source}：{leg}今天有开仓计划（{text}），但没有任何执行记录，竞价和开盘补仓都没跑起来，多半是程序在开盘前后"
                    f"停过或出错。09:35以后不补开（回测按开盘价买），今天{leg}不开仓。请告诉 Claude 查原因。")
            _notify_once_per(f"not_started:{leg}:{today_str}", 86400, f"⚠️ {leg}今天错过开仓", body, level="timeSensitive")
            log.error("[开仓核查] %s", body)
    except Exception as exc:
        log.warning("L、M开仓核查异常（不影响交易）：%s", exc)


def _own_order_ids_today() -> set[str]:
    """委托账本里今天属于本系统的全部券商单号；读不到时返回空集，14:40撤单退回按备注认单。"""
    try:
        return _trade_intent_store().list_claimed_broker_order_ids(
            account_fingerprint=_exit_account_fingerprint(), business_date=today_beijing().strftime("%Y%m%d"))
    except Exception as exc:
        logger().error("14:40撤买单：读委托账本失败，改按备注认单：%s", exc)
        return set()


def job_cancel_unfilled_buy_orders() -> None:
    """14:40 撤销所有未成交【买单/开仓单】。

    ⚠️ 只撤买单（order_type==STOCK_BUY/23）。挂出去还没成交的平仓卖单一律不撤，
       无法确定方向的委托也跳过（宁可漏撤买单，也绝不误撤卖单导致持仓被动过夜）。
    """
    log = logger()
    log.info("===== 14:40 撤未成交买单（不动卖单）=====")

    config = load_json_config(PROJECT_ROOT / "config" / "config.json")
    qmt_enabled = bool(config.get("broker_adapter_enabled")) and bool(config.get("qmt_enabled"))
    if not qmt_enabled:
        log.info("非实盘模式，跳过14:40撤买单")
        return

    broker_cfg = config.get("broker", {})
    # 终态状态码：部撤(53)、已撤(54)、已成(56)、废单(57)——这些无需撤
    TERMINAL_STATUS = {53, 54, 56, 57}
    BUY_ORDER_TYPE = 23   # STOCK_BUY（qmt_adapter：BUY->23, SELL->24）
    SELL_ORDER_TYPE = 24  # STOCK_SELL，用于日志区分，绝不撤
    _id_names = ["order_id", "m_nOrderID", "order_sysid", "m_strOrderSysID"]
    _ts_names = ["stock_code", "m_strInstrumentID", "instrument_id", "ts_code"]
    _type_names = ["order_type", "m_nOrderType", "order_side", "m_nDirection"]

    def _pick(d: dict, keys: list, default: Any = "") -> Any:
        for k in keys:
            if k in d and d[k] not in (None, ""):
                return d[k]
        return default

    def _as_int(v: Any, default: int = -1) -> int:
        try:
            return int(v)
        except (TypeError, ValueError):
            return default

    try:
        with _qmt_lock:
            adapter = _qmt_get(broker_cfg)
            orders = adapter.query_orders()
    except Exception as e:
        log.error("14:40撤买单：查询委托失败：%s", e)
        return

    if not orders:
        log.info("14:40撤买单：无委托记录")
        return

    # 只撤本系统下的单。手动单、新股/新债申购(如733xxx申购代码, order_id常为0)、任何第三方委托一律不碰
    # （2026-07-14 事故：撤买单把可转债申购单当自家买单撤，order_id=0报错）。
    # 先按委托账本的券商单号认单（2026-12-23起）：QMT重启后委托备注会变空、单号换成内部引用号，只看备注时
    # 自家的单也会当成别人的单留着；L、M和A/C补仓单的备注原来也不在名单里。同一张委托的全部编号都比对。
    # 账本里没有或读不到时按备注认。该撤的没撤，尾盘炸板时会变成回测口径外的买入。
    own_ids = _own_order_ids_today()
    OWN_BUY_PREFIXES = ("A_SYSTEM", "盘前买入", "POV平滑", "POV实际金额校准", "L竞价开仓", "L买入POV", "M竞价开仓", "M买入POV")
    _remark_names = ["order_remark", "m_strRemark", "remark"]

    cancelled = failed = skipped = kept_sell = kept_foreign = 0
    for o in orders:
        order_id = str(_pick(o, _id_names, "")).strip()
        in_ledger = bool(own_ids.intersection(broker_order_aliases(o)))
        if not in_ledger and (not order_id or _as_int(order_id, 0) <= 0):
            continue   # 无效order_id（申购单常为0），无法撤也不该撤
        status_code = _as_int(_pick(o, ["order_status", "m_nOrderStatus", "status"], -1))
        if status_code in TERMINAL_STATUS:
            skipped += 1
            continue
        ts_code = str(_pick(o, _ts_names, "")).strip()
        order_type = _as_int(_pick(o, _type_names, -1))
        # 只撤能明确判定为买单的委托；卖单/未知方向一律保留，绝不误撤平仓单。
        if order_type != BUY_ORDER_TYPE:
            kept_sell += 1
            label = "卖单(平仓)" if order_type == SELL_ORDER_TYPE else f"未知方向(order_type={order_type})"
            log.warning("14:40撤买单：保留不撤 %s order_id=%s [%s]", ts_code, order_id, label)
            continue
        remark = str(_pick(o, _remark_names, "")).strip()
        if not in_ledger and not remark.startswith(OWN_BUY_PREFIXES):
            kept_foreign += 1
            log.info("14:40撤买单：非本系统委托，保留不撤 %s order_id=%s remark=%r（手动/申购/第三方）",
                     ts_code, order_id, remark[:20])
            continue
        try:
            with _qmt_lock:
                adapter = _qmt_get(broker_cfg)
                ok = adapter.cancel_order(order_id)
            if ok:
                cancelled += 1
                log.warning("14:40撤买单已发: %s order_id=%s 状态码=%s", ts_code, order_id, status_code)
            else:
                failed += 1
                log.error("14:40撤买单失败: %s order_id=%s 状态码=%s", ts_code, order_id, status_code)
        except Exception as e:
            failed += 1
            log.error("14:40撤买单异常: %s order_id=%s: %s", ts_code, order_id, e)

    log.warning("14:40撤买单完成：撤买单=%d 失败=%d 保留卖单/未知=%d 非本系统保留=%d 已终态跳过=%d",
                cancelled, failed, kept_sell, kept_foreign, skipped)
    if cancelled > 0 or failed > 0:
        try:
            _notify(
                "sell_result",
                "14:40撤未成交买单" if failed == 0 else "⚠️ 14:40撤买单部分失败",
                f"撤买单={cancelled}笔 失败={failed}笔 保留卖单={kept_sell}笔 终态跳过={skipped}笔",
                level="timeSensitive" if failed == 0 else "critical",
            )
        except Exception:
            pass  # 可以忽略：_notify 自身已捕获并记录所有异常，这里只防意外

    log.info("===== 14:40 撤未成交买单完成 =====")
