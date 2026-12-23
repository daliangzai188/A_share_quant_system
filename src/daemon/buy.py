"""ACE开仓执行：实盘定仓、普通开仓执行器、09:20预挂与补挂、09:30开盘POV、
盘前买单成交确认。

由 scripts/trading_daemon.py 按职责纯搬移拆出（2026-11-14，项目优化第4步）；分层规则见 src/daemon/__init__.py。
"""
from __future__ import annotations

import datetime
import json
import math
import threading
import time
from pathlib import Path
from typing import Any

from src.config_check import new_entry_block_reason
from qmt_inner.protocol import broker_rejection_message
from src.market_rules import next_open_buy_pov_slice, open_buy_pov_submit_deadline, open_ladder_prices, pov_buy_limit
from src.quote_freshness import open_ladder_ready
from src.utils.config import load_json_config, mkdir_p
from src.utils.time_utils import now_beijing, today_beijing
from src.portfolio_ace_m import ACE_FULL_HARD_CAP_PCT, ACE_FULL_TARGET_PCT, ace_limits, a_turnover_budget
from src.daemon.common import (
    LADDER_PLACED,
    LADDER_STOP,
    POV_FIRST_SLICE_TIME,
    PROJECT_ROOT,
    _ac_auction_order,
    _calculate_pov_buy_quantity,
    _ladder_hold_seconds,
    _ladder_outcome,
    _run_open_ladder,
    _effective_single_order_cap,
    _pov_auction_seed_quantity,
    _pov_auction_share_for,
    _retry_open_quote_waiting,
    _sleep_until_slice,
    _entry_amount_text,
    _entry_pct_text,
    _floor_buy_quantity_by_amount,
    _fmt_wan,
    _notify,
    _track_execution,
    _ts_code_aliases,
    append_risk_flag,
    logger,
    to_float,
    to_int,
)
from src.daemon.state import (
    _EXIT_ONLY_LEGS,
    _has_pending_buy_for_code,
    _mark_live_position_closed,
    _pov_load_state,
    _pov_save_state,
    _record_live_buy,
    _reduce_live_position_shares,
    _replace_pending_buy_order,
    find_open_position_by_code,
    load_pending_buys,
    load_positions,
    record_buy,
)
from src.daemon.plans import (
    AllocationError,
    _a_plan_limited,
    _c_plan_limited,
    _checked_ac_order_cap,
    explain_reject_reasons,
    _execute_orders_drop_t2_close_sells,
    _exclude_retired_buy_orders,
    _ace_gate_mode_for,
    _ac_allocation,
    _ac_split_inputs,
    _estimate_limit_up_price,
    _find_local_prev_close,
    _limit_up_pct_for_stock,
    _round_stock_price,
    _select_unique_buy_order_for_action,
    _signal_day_amount,
    loss_streak_multiplier_for,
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
    _qmt_reset,
    _non_ace_market_value,
    _strategy_only_market_value,
)
from src.daemon.orders import _confirm_fill, _try_cancel_order
from src.daemon.sell import _cancel_own_takeprofit_orders, _pick_sell_limit_price


_premarket_buy_monitor_thread: threading.Thread | None = None


# ── 平仓检查（最高优先级，独立运行，绝不因其他错误跳过）────────────────────

def _execute_orders_confirm_results(tag, submitted, accepted_any, broker_cfg, log):
    """逐笔确认买单成交：记录持仓、通知，部分成交和未成交按规则处理（从 _execute_orders_inprocess 拆出，语句原样）。"""
    # ── 成交确认 + 持仓回写（在 QMT 锁外执行，避免轮询期间长时间占锁）──
    today_str = today_beijing().strftime("%Y%m%d")
    for s in submitted:
        try:
            fill = _confirm_fill(broker_cfg, s["order_id"], s["qty"], tag)
            fill_price = fill.avg_price if fill.avg_price > 0 else s["ref_price"]
            if s["side"] == "BUY":
                if fill.filled_qty > 0:
                    _record_live_buy(
                        recovery_context=tag,
                        order_id=s["order_id"],
                        ts_code=s["ts_code"],
                        name=s["name"],
                        signal_date=s["signal_date"],
                        buy_date=today_str,
                        shares=fill.filled_qty,
                        buy_price=fill_price,
                        strategy_leg=s["strategy_leg"],
                        exit_n_days=s["exit_n"],
                        traded_at=getattr(fill, "traded_at", ""),
                        execution_channel="开盘补买" if "09:30" in tag else "普通买入",
                        planned_order_qty=s["qty"],
                        benchmark_open=0.0,
                        planned_exit_date_override=s.get("planned_exit_date", ""),
                        strategy_branch_id=s.get("strategy_branch_id", ""),
                        condition_profile_ids=s.get("condition_profile_ids", ""),
                        exit_rule=s.get("exit_rule", ""),
                    )
                    amount = fill.filled_qty * fill_price
                    if fill.filled_qty < s["qty"]:
                        planned_price = float(s.get("ref_price", fill_price) or fill_price)
                        planned_amount = int(s["qty"]) * planned_price
                        unfilled_amount = max(planned_amount - amount, 0.0)
                        log.warning("⚠️ [%s] %s 买入部分成交 %d/%d股 @%.2f，按实际成交记录持仓。",
                                    tag, s["ts_code"], fill.filled_qty, s["qty"], fill_price)
                        _notify("buy_result", "⚠️ 开仓部分成交",
                                f"策略={s['strategy_leg']} {s['ts_code']} {s['name']} 成交{fill.filled_qty}/{s['qty']}股 "
                                f"@{fill_price:.2f}。总委托金额{_fmt_wan(planned_amount)}，"
                                f"已成交金额{_fmt_wan(amount)}，未成交金额{_fmt_wan(unfilled_amount)}")
                    else:
                        log.info("✅ [%s] 持仓信息：策略=%s %s %s 持仓%d股 成本%.2f 市值%s",
                                 tag, s["strategy_leg"], s["ts_code"], s["name"],
                                 fill.filled_qty, fill_price, _fmt_wan(amount))
                        _notify("buy_result", "✅ 持仓信息",
                                f"策略={s['strategy_leg']} {s['ts_code']} {s['name']} "
                                f"持仓{fill.filled_qty}股 成本{fill_price:.2f} 市值{_fmt_wan(amount)}")
                else:
                    log.error("❌ [%s] %s 买入未成交（状态=%s），不记录持仓，避免幽灵持仓。",
                              tag, s["ts_code"], fill.status_text)
                    _notify("buy_result", "❌ 开仓未成交",
                            f"{s['ts_code']} {s['name']} 买入委托未成交，未记账，请回终端确认。",
                            level="critical", call=True)
            else:  # SELL
                local_pos = find_open_position_by_code(s["ts_code"], s["strategy_leg"])
                local_oid = local_pos.get("order_id", "") if local_pos else ""
                held = int(local_pos.get("shares", s["qty"])) if local_pos else s["qty"]
                if not local_oid:
                    log.warning("⚠️ [%s] %s 卖出后未找到本地持仓记录，跳过回写。", tag, s["ts_code"])
                    _notify("sell_fail", "❌ 平仓回写缺失",
                            f"{s['ts_code']} {s['name']} 卖出后未找到本地持仓记录，请立即核对QMT和positions.json。",
                            level="critical", call=True)
                elif fill.filled_qty >= held:
                    _mark_live_position_closed(
                        local_oid, today_str, fill_price, recovery_context=tag
                    )
                    log.info("✅ [%s] %s 卖出全部成交 %d股 @%.2f，已平仓。",
                             tag, s["ts_code"], fill.filled_qty, fill_price)
                    _notify("sell_success", "✅ 平仓成交",
                            f"{s['ts_code']} {s['name']} 卖出{fill.filled_qty}股 "
                            f"@{fill_price:.2f} 金额{_fmt_wan(fill.filled_qty * fill_price)}")
                elif fill.filled_qty > 0:
                    _reduce_live_position_shares(
                        local_oid,
                        held - fill.filled_qty,
                        fill_price=fill_price,
                        recovery_context=tag,
                    )
                    log.warning("⚠️ [%s] %s 卖出部分成交 %d/%d股 @%.2f，剩余%d股保留持仓待下次卖出。",
                                tag, s["ts_code"], fill.filled_qty, held, fill_price, held - fill.filled_qty)
                    _notify("sell_fail", "⚠️ 平仓部分成交",
                            f"{s['ts_code']} {s['name']} 卖出{fill.filled_qty}/{held}股 "
                            f"@{fill_price:.2f}，剩余{held - fill.filled_qty}股仍持有，请回终端查看。",
                            level="timeSensitive")
                else:
                    log.error("❌ [%s] %s 卖出未成交（状态=%s），持仓保留，等待下次重试或手动处理。",
                              tag, s["ts_code"], fill.status_text)
                    _notify("sell_fail", "❌ 平仓未成交",
                            f"{s['ts_code']} {s['name']} 平仓委托未成交，可能被动过夜，请立即回终端处理。",
                            level="critical", call=True)
        except Exception as e:
            log.error("❌ [%s] %s 成交确认/回写异常：%s —— 请手动核对！", tag, s["ts_code"], e)
            _notify("sell_fail", "❌ 平仓回写异常",
                    f"{s['ts_code']} {s['name']} 平仓成交确认/回写出现异常，请立即回终端核对持仓。",
                    level="critical", call=True)

    return accepted_any


def _execute_orders_submit_rows(
    tag, executable, OrderRequest, accepted_any, adapter, results, asdict, now_str, log, submitted, quote_map,
):
    """在QMT锁内逐行提交计划单：卖单按买档取价，买单先登记开仓台账，下单后记录结果和待确认委托（从 _execute_orders_inprocess 拆出，语句原样）。"""
    for _, row in executable.iterrows():
        side = str(row["side"]).upper()
        if side == "BUY" and str(row.get("strategy_leg", "")).strip().upper() in _EXIT_ONLY_LEGS:
            log.error("旧计划中的策略已退役，拒绝买入 %s。", row.get("ts_code", ""))
            continue
        qty = int(row["quantity"])
        ref_price = float(row.get("last_price", 0.0) or row.get("reference_price", 0.0))
        order_price_type = str(row["price_type"])
        order_price = float(row.get("price", 0.0))
        order_remark = str(row.get("remark", ""))
        branch_id = str(row.get("matched_strategy_branch_ids", ""))
        profile_ids = str(row.get("matched_condition_profile_ids", ""))
        exit_rule = str(row.get("exit_rule", ""))
        planned_exit_date = str(row.get("planned_exit_date", "")).split(".")[0]
        if side == "BUY" and str(row.get("strategy_leg", "")).upper() == "C":
            log.info(
                "[C分支退出裁决] %s %s 分支=%s profile=%s 规则=%s "
                "exit_n_days=%s 计划平仓日=%s",
                row.get("ts_code", ""),
                row.get("name", ""),
                branch_id,
                profile_ids,
                exit_rule,
                row.get("exit_n_days", ""),
                planned_exit_date,
            )
        # 卖出改用买10/买5挂限价，确保成交、避免被动过夜
        if side == "SELL":
            sell_price, sell_label = _pick_sell_limit_price(quote_map.get(str(row["ts_code"])))
            if sell_price > 0:
                order_price_type = "FIXED_PRICE"
                order_price = sell_price
                ref_price = sell_price
                order_remark = f"{order_remark}|平仓{sell_label}".strip("|")
                log.info("[%s] %s 平仓挂单取价 %s=%.2f", tag, row["ts_code"], sell_label, sell_price)
        else:
            _track_execution(
                "register_entry_plan",
                entry_date=today_beijing().strftime("%Y%m%d"),
                ts_code=str(row.get("ts_code", "")),
                name=str(row.get("name", "")),
                strategy_leg=str(row.get("strategy_leg", "")),
                signal_date=str(row.get("signal_date", "")),
                target_qty=qty,
                target_amount=qty * ref_price,
                reference_price=ref_price,
                auction_planned_qty=0,
                pov_planned_qty=0,
                pov_target_amount=0,
                status="待开盘补买执行",
            )
        request = OrderRequest(
            ts_code=str(row["ts_code"]),
            broker_code=str(row["broker_code"]),
            side=side,
            quantity=qty,
            price_type=order_price_type,
            price=order_price,
            strategy_name=str(row.get("strategy_name", "A_SYSTEM_ABC")),
            remark=order_remark,
            strategy_leg=str(row.get("strategy_leg", "")).upper(),
            business_date=today_beijing().strftime("%Y%m%d"),
            signal_date=str(row.get("signal_date", "")),
            planned_exit_date=str(row.get("planned_exit_date", "")),
            purpose="OPEN" if side == "BUY" else "CLOSE",
            source_key=(
                f"{tag}|{today_beijing().strftime('%Y%m%d')}|{side}|"
                f"{row['ts_code']}|{order_remark}|{qty}"
            ),
            metadata={
                "execution_channel": tag,
                "name": str(row.get("name", "")),
                "strategy_branch_id": branch_id,
                "condition_profile_ids": profile_ids,
                "exit_rule": exit_rule,
            },
        )
        result = adapter.place_order(request)
        results.append(asdict(result))
        if result.accepted:
            accepted_any = True
            log.info("✅ [%s] %s 已受理 %s %s %d股 参考价%.2f元 金额%.0f元（待成交确认）",
                     tag, now_str, side, row["ts_code"], qty, ref_price, qty * ref_price)
            raw_exit_n = row.get("exit_n_days", None)
            exit_n = int(float(raw_exit_n)) if raw_exit_n is not None and str(raw_exit_n) not in {"", "nan"} else 2
            submitted.append({
                "order_id": str(result.order_id or row.get("paper_order_id", f"live-{now_str}-{row['ts_code']}")),
                "side": side,
                "ts_code": str(row["ts_code"]),
                "name": str(row.get("name", "")),
                "signal_date": str(row.get("signal_date", "")),
                "strategy_leg": str(row.get("strategy_leg", "")),
                "qty": qty,
                "ref_price": ref_price,
                "exit_n": exit_n,
                "planned_exit_date": planned_exit_date,
                "strategy_branch_id": branch_id,
                "condition_profile_ids": profile_ids,
                "exit_rule": exit_rule,
            })
        else:
            log.error("❌ [%s] %s %s %s %d股 失败：%s",
                      tag, now_str, side, row["ts_code"], qty, result.message)
    return accepted_any


def _execute_orders_inprocess(
    planned_orders_path: Path | str,
    confirm: str,
    tag: str,
    *,
    allowed_sides: set[str] | None = None,
    allow_t2_close_sell_now: bool = False,
) -> bool:
    """普通开仓执行器；SELL只能走带退出批次/保护底线的唯一平仓状态机。"""
    import pandas as pd
    from dataclasses import asdict
    from src.live_order_gateway import LiveOrderGateway
    from src.broker_adapter import OrderRequest

    log = logger()
    if allowed_sides != {"BUY"}:
        log.critical(
            "[%s] 普通计划执行器拒绝SELL/未声明方向；所有平仓必须走唯一退出状态机。",
            tag,
        )
        return False
    config_path = PROJECT_ROOT / "config" / "config.json"
    gateway = LiveOrderGateway(config_path)

    try:
        gateway.assert_real_order_allowed(confirm, side="BUY")
    except RuntimeError as e:
        log.error("❌ [%s] 下单条件不满足：%s", tag, e)
        return False

    try:
        _, planned_orders = gateway.load_planned_orders(planned_orders_path)
    except Exception as e:
        log.error("❌ [%s] 读取计划单失败：%s", tag, e)
        return False

    if planned_orders.empty:
        log.info("[%s] 计划单为空，跳过", tag)
        return False

    if allowed_sides is not None and "side" in planned_orders.columns:
        allowed_upper = {side.upper() for side in allowed_sides}
        before = len(planned_orders)
        planned_orders = planned_orders[planned_orders["side"].astype(str).str.upper().isin(allowed_upper)].copy()
        skipped = before - len(planned_orders)
        if skipped:
            log.info("[%s] 跳过非本流程方向订单 %d 条，仅允许 side=%s", tag, skipped, sorted(allowed_upper))

    planned_orders = _exclude_retired_buy_orders(planned_orders)
    planned_orders = _execute_orders_drop_t2_close_sells(
        tag, allow_t2_close_sell_now, planned_orders, pd, log,
    )

    if planned_orders.empty:
        log.info("[%s] 过滤后无可执行订单，跳过", tag)
        return False

    broker_cfg = config_path and load_json_config(config_path).get("broker", {})
    with _qmt_lock:
      try:
        adapter = _qmt_get(broker_cfg)
        account = adapter.query_account()
        if "side" in planned_orders.columns:
            _sell_codes = set(
                planned_orders.loc[planned_orders["side"].astype(str).str.upper() == "SELL", "ts_code"]
                .dropna().astype(str)
            )
            if _sell_codes:
                # 先撤自家止盈单再取 positions/open_orders 快照：
                # 否则可用股数不足与重复单校验都会拒掉平仓单
                _cancel_own_takeprofit_orders(adapter, _sell_codes)
        positions = adapter.query_positions()
        account = guard_sizing_equity(account, positions, today_beijing().strftime("%Y%m%d"))
        open_orders = adapter.query_orders()
        ts_codes = sorted(
            planned_orders.get("ts_code", pd.Series(dtype=str))
            .dropna().astype(str).unique().tolist()
        )
        quote_map = adapter.get_full_tick(ts_codes) if ts_codes else {}
        # 旧策略仓未实际清空时取消衔接买入。这里是执行层兜底：即使磁盘上残留了
        # 旧版买入计划，也只保留卖单，绝不让历史计划绕过新的串行单仓口径。
        if _broker_has_preexisting_strategy_position(positions):
            buy_mask = planned_orders["side"].astype(str).str.upper().eq("BUY")
            if buy_mask.any():
                blocked = planned_orders[buy_mask]
                blocked_names = "、".join(
                    f"{row.get('ts_code', '')} {row.get('name', '')}" for _, row in blocked.iterrows()
                )
                log.warning(
                    "🚫 [%s] 券商仍有本系统旧策略仓，取消衔接开仓；已拦截买单：%s。",
                    tag,
                    blocked_names,
                )
                planned_orders = planned_orders[~buy_mask].copy()
                _notify(
                    "buy_result",
                    "🚫 旧仓未清空，已拦截新开仓",
                    f"{blocked_names} 未提交；券商仍实际持有本系统旧策略仓，确认清仓前不允许新买入。",
                    level="timeSensitive",
                )
        if planned_orders.empty:
            return False

        # 仓位口径只计策略持仓市值：打新中签/人工持仓不挤占策略额度。
        # 今日到期仓也必须计入，直到券商实际清空为止。
        entry_market_value = _strategy_only_market_value(
            positions,
            exclude_due_today=False,
            family="ACE",
        )
        planned_orders = resize_buy_orders_for_live_account(
            planned_orders=planned_orders,
            account=account,
            quote_map=quote_map,
            current_market_value=entry_market_value,
            transition_full_cash=False,
            m_market_value=_non_ace_market_value(positions),
            broker_positions=positions,
        )

        if "live_a_turnover" in planned_orders and planned_orders["live_a_turnover"].eq("LIMIT").any():
            logger().warning("A 缩量限仓仅允许通过核实最坏成交额的竞价和 POV 限价买入。")
            return False
        if "live_c_risk" in planned_orders and planned_orders["live_c_risk"].eq("LIMIT").any():
            logger().warning("C 风险限仓仅允许通过核实最坏成交额的竞价和 POV 限价买入。")
            return False
        preview = gateway.validate_planned_orders(
            planned_orders,
            account.available_cash,
            open_orders,
            quote_map,
            positions=positions,
            account_total_asset=account.total_asset,
            current_market_value=entry_market_value,
            transition_full_cash=False,
        )

        # 保存 preview CSV 供审计
        preview_csv = PROJECT_ROOT / "reports" / "live_trade" / "qmt_live_order_preview.csv"
        mkdir_p(preview_csv.parent)
        preview.to_csv(preview_csv, index=False, encoding="utf-8-sig")

        executable = preview[
            (preview["validation_status"].astype(str) == "PASS")
            & (preview["real_order_enabled"].astype(str).str.lower().isin({"true", "1"}))
        ]

        if executable.empty:
            rejected = preview[preview["validation_status"].astype(str) != "PASS"]
            for _, r in rejected.iterrows():
                reject_reason = explain_reject_reasons(r)
                log.warning(
                    "⚠️ [%s] %s %s 被拒绝：%s",
                    tag,
                    r.get("side", ""),
                    r.get("ts_code", ""),
                    reject_reason,
                )
                side_text = str(r.get("side", "")).upper()
                code_text = str(r.get("ts_code", ""))
                name_text = str(r.get("name", ""))
                if side_text == "SELL":
                    _notify("sell_fail", "❌ 平仓校验被拒",
                            f"{code_text} {name_text} 平仓未提交：{reject_reason}。请立即回终端核对持仓。",
                            level="critical", call=True)
                elif side_text == "BUY":
                    _notify("buy_result", "⚠️ 开仓校验被拒",
                            f"{code_text} {name_text} 开仓未提交：{reject_reason}。",
                            level="timeSensitive")
            return False

        now_str = now_beijing().strftime("%H:%M:%S")
        results = []
        accepted_any = False
        submitted: list[dict[str, Any]] = []   # 待成交确认的已受理委托
        accepted_any = _execute_orders_submit_rows(
            tag, executable, OrderRequest, accepted_any, adapter, results, asdict, now_str, log, submitted,
            quote_map,
        )

        # 保存提交结果 CSV
        result_csv = PROJECT_ROOT / "reports" / "live_trade" / "qmt_live_order_submitted_orders.csv"
        pd.DataFrame(results).to_csv(result_csv, index=False, encoding="utf-8-sig")

      except AllocationError as exc:
        log.error("[%s] 定仓校验失败，本轮不开仓：%s", tag, exc)
        return False
      except Exception as e:
        _qmt_reset()
        log.error("❌ [%s] 下单异常（已重置连接）：%s", tag, e)
        return False

    return _execute_orders_confirm_results(tag, submitted, accepted_any, broker_cfg, log)


def _resize_one_buy_order(
    quote_map, transition_full_cash, log_adjust, total_asset, available_cash, held_aliases,
    max_single_order_amount, round_lot_size, cash_buffer, max_position_pct, market_value, adjusted, idx, row,
    effective_total_position_pct, min_accept_scale, live_cfg,
):
    """按实时总资产、可用现金、行情和仓位上限给一条买单定股数，写回计划行（从 resize_buy_orders_for_live_account 拆出，语句原样）。"""
    side = str(row.get("side", "")).upper()
    if side != "BUY":
        return

    ts_code = str(row.get("ts_code", "")).upper()
    if held_aliases and any(al in held_aliases for al in _ts_code_aliases(ts_code)):
        adjusted.at[idx, "round_lot_shares"] = 0
        adjusted.at[idx, "estimated_shares"] = 0
        adjusted.at[idx, "planned_amount_by_equity"] = 0.0
        adjusted.at[idx, "risk_flags"] = append_risk_flag(
            row.get("risk_flags", ""), "SAME_STOCK_ALREADY_HELD_SKIP")
        logger().warning("🚫 [同票防线] %s 今日候选与已持仓相同,放弃买入(防同票连续暴露/黑天鹅集中度)。", ts_code)
        _notify("buy_result", "🚫 同票候选已放弃",
                f"{ts_code} 今日候选与当前持仓为同一只票,按集中度防线放弃买入"
                f"(避免同票连续暴露4天全仓押注)。", level="timeSensitive")
        return
    quote = quote_map.get(ts_code)
    reference_price = to_float(row.get("reference_price", 0.0))
    last_price = float(getattr(quote, "last_price", 0.0) or reference_price)
    price = last_price if last_price > 0 else reference_price
    if price <= 0:
        adjusted.at[idx, "round_lot_shares"] = 0
        adjusted.at[idx, "estimated_shares"] = 0
        adjusted.at[idx, "planned_amount_by_equity"] = 0.0
        adjusted.at[idx, "risk_flags"] = append_risk_flag(row.get("risk_flags", ""), "LIVE_SIZE_NO_PRICE")
        return

    cash_cap = max(0.0, available_cash - cash_buffer)
    single_position_cap = max(0.0, total_asset * max_position_pct)
    target_position_cap = max(
        0.0,
        total_asset * effective_total_position_pct - market_value,
    )
    min_acceptable_amount = max(
        0.0,
        total_asset * float(live_cfg.get("entry_min_acceptable_position_pct", 0.80)) * min_accept_scale
        - market_value,
    )
    pre_liquidity_target = min(
        cash_cap, single_position_cap, target_position_cap, max_single_order_amount
    )
    pre_liquidity_hard_cap = min(
        cash_cap, single_position_cap, max_single_order_amount
    )
    # 大资金退出容量硬顶。81笔5m/1m回放没有找到可“保证”14:57前退出的
    # 信号日比例；0.5%仅作为风险上限：1000万仓位要求信号日成交额至少20亿。
    # 当数据缺失时必须fail-closed，不能让读数失败反而解除千万级门禁。
    liq_cap = float("inf")
    signal_day_amount = 0.0
    _sig_date = str(row.get("signal_date", "")).strip().split(".")[0]
    if _sig_date and _sig_date.isdigit():
        signal_day_amount = _signal_day_amount(ts_code, _sig_date)
    if signal_day_amount > 0:
        liq_cap = signal_day_amount * float(
            live_cfg.get("total_liquidity_cap_pct", 0.005)
        )
    elif bool(live_cfg.get("liquidity_cap_fail_closed", True)):
        liq_cap = 0.0
        adjusted.at[idx, "risk_flags"] = append_risk_flag(
            adjusted.at[idx, "risk_flags"], "LIQUIDITY_CAP_DATA_MISSING"
        )
        logger().error(
            "实盘开仓拒绝：%s 信号日%s成交额缺失，退出容量门禁fail-closed。",
            ts_code, _sig_date or "未知",
        )
    # target_amount是POV最终要追踪的累计实际成交额；hard_cap_amount是任何时点
    # “已确认实际成交额 + 新买单最坏成交额”都不得突破的本次绝对硬顶。
    target_amount = min(pre_liquidity_target, liq_cap)
    hard_cap_amount = min(pre_liquidity_hard_cap, liq_cap)
    if liq_cap < pre_liquidity_target and liq_cap > 0:
        adjusted.at[idx, "risk_flags"] = append_risk_flag(
            adjusted.at[idx, "risk_flags"],
            f"EXIT_CAPACITY_CAP:{liq_cap:.0f}",
        )

    # 现金/固定单笔限额在下单前就不足本次验收下限时直接拒开，避免明知资金不足仍开
    # 一个明显偏小的仓。退出容量是更高优先级的流动性硬风控：若它低于本次验收下限，
    # 继续沿用既有“按容量缩仓”行为，不能为了凑比例突破可安全退出的上限。
    if pre_liquidity_target + 0.01 < min_acceptable_amount:
        adjusted.at[idx, "risk_flags"] = append_risk_flag(
            adjusted.at[idx, "risk_flags"],
            f"ENTRY_MIN_80_PCT_UNREACHABLE:{pre_liquidity_target:.0f}<{min_acceptable_amount:.0f}",
        )
        target_amount = 0.0
    elif 0 < target_amount + 0.01 < min_acceptable_amount:
        adjusted.at[idx, "risk_flags"] = append_risk_flag(
            adjusted.at[idx, "risk_flags"],
            f"ENTRY_BELOW_80_BY_EXIT_CAP:{target_amount:.0f}",
        )
        min_acceptable_amount = target_amount

    if row.get("live_a_turnover") == "LIMIT" and str(row.get("strategy_leg", "")).upper() == "A":
        # 先按原资格检查可用资金，缩量不能把原本不足开仓条件的票放进来。
        target_amount, hard_cap_amount = a_turnover_budget(target_amount, hard_cap_amount, total_asset)
        min_acceptable_amount = min(min_acceptable_amount, target_amount * float(
            live_cfg.get("entry_min_acceptable_position_pct", 0.80)) / ACE_FULL_TARGET_PCT)

    old_qty = to_int(row.get("round_lot_shares", row.get("estimated_shares", 0)))
    max_qty = _floor_buy_quantity_by_amount(target_amount, price, round_lot_size)
    # 2026-07-15 起执行层实时定仓（可放大可缩小）：种子股数只承载"买什么"，
    # "买多少"由下单时刻的 min(现金,单票仓位,总仓位,单笔限额) 决定——
    # 修复"晚间种子固化+resize只缩不放"导致改限额不生效、需手动重跑的顽疾。
    # old_qty<=0 保持0（0股占位=策略不买的语义，绝不放大）。
    new_qty = max_qty if old_qty > 0 else 0
    if round_lot_size > 0:
        new_qty -= new_qty % round_lot_size
    new_qty = max(0, new_qty)
    new_amount = new_qty * price

    adjusted.at[idx, "estimated_shares"] = new_qty
    adjusted.at[idx, "round_lot_shares"] = new_qty
    adjusted.at[idx, "planned_amount_by_equity"] = new_amount
    adjusted.at[idx, "live_cash_cap"] = cash_cap
    adjusted.at[idx, "live_target_amount"] = target_amount
    adjusted.at[idx, "live_min_acceptable_amount"] = min_acceptable_amount
    adjusted.at[idx, "live_hard_cap_amount"] = hard_cap_amount
    adjusted.at[idx, "live_equity_snapshot"] = total_asset
    adjusted.at[idx, "live_available_cash_snapshot"] = available_cash
    adjusted.at[idx, "planned_equity"] = total_asset
    if total_asset > 0:
        adjusted.at[idx, "planned_position_pct"] = new_amount / total_asset
    adjusted.at[idx, "transition_full_cash"] = transition_full_cash

    if new_qty != old_qty:
        adjusted.at[idx, "risk_flags"] = append_risk_flag(
            adjusted.at[idx, "risk_flags"],
            f"LIVE_SIZE_ADJUSTED:{old_qty}->{new_qty}",
        )
    if new_qty != old_qty and log_adjust:
        logger().warning(
            "实盘定仓：%s 种子计划%d股，按资金/仓位/单笔/退出容量调整为%d股；"
            "可用资金%.0f元，总资产%.0f元，当前市值%.0f元，单笔上限%.0f元，"
            "信号日成交额%.0f元，退出容量上限%.0f元，参考成交价%.2f元",
            ts_code,
            old_qty,
            new_qty,
            available_cash,
            total_asset,
            market_value,
            max_single_order_amount,
            signal_day_amount,
            liq_cap,
            price,
        )


def resize_buy_orders_for_live_account(
    planned_orders: "pd.DataFrame",
    account: Any,
    quote_map: dict[str, Any],
    current_market_value: float,
    transition_full_cash: bool = False,
    log_adjust: bool = True,
    m_market_value: float = 0.0,
    action_date: str = "",
    broker_positions: Any = None,
    c_preview: bool = False,
) -> "pd.DataFrame":
    """按实盘账户资金和风控上限缩放买入计划，避免用回测初始资金生成超额订单。

    log_adjust=False 供播报预演调用：那条"实盘定仓…调整为N股"是下单路径的语义，
    播报时打出来既是噪音，数字也和播报最终展示的股数（还要再按涨停价核冻结资金）
    不一致，会让人误以为要买N股(2026-07-31)。
    """
    if planned_orders.empty or "side" not in planned_orders.columns:
        return planned_orders

    config = load_json_config(PROJECT_ROOT / "config" / "config.json")
    live_cfg = config.get("live_trade", {})
    # 统一语义：max_single_order_amount=0 → 取消固定金额限额，由当日ACE模式的
    # 目标总仓位接管，同时保留单票硬顶；>0 → 额外施加单笔固定限额（元）。
    # transition_full_cash 仅兼容旧调用签名，不再放宽总仓位上限。
    max_single_order_amount = _effective_single_order_cap(live_cfg)
    # 85%是代码级绝对上限，配置只能收紧不能放宽；82.5%同理固定为本版目标上限。
    max_position_pct = min(float(live_cfg.get("max_position_pct", ACE_FULL_HARD_CAP_PCT)), ACE_FULL_HARD_CAP_PCT)
    max_total_position_pct = min(
        float(live_cfg.get("max_total_position_pct", ACE_FULL_TARGET_PCT)), ACE_FULL_TARGET_PCT
    )
    transition_full_cash = False
    round_lot_size = int(live_cfg.get("round_lot_size", 100))
    cash_buffer = float(live_cfg.get("cash_buffer_amount", 1000))

    total_asset = float(getattr(account, "total_asset", 0.0) or getattr(account, "available_cash", 0.0) or 0.0)
    # 2026-11-12 ACE+M：ACE目标=82.5%（方案甲停手期20%），且不超过99.5%−M当前持仓占比；
    # 单票硬顶=目标+2.5个百分点（同受99.5%约束）；80%验收线按目标等比例缩放。
    # current_market_value 由调用方传入ACE族（不含M）策略市值。
    ace_mode = _ace_gate_mode_for(action_date)
    # 2026-11-26 ACE+M+L：m_market_value 是 ACE 之外的并行仓（M，新框架加 L）；新框架连亏降仓 ×0.3（现行框架恒为1）。
    day = str(action_date or today_beijing().strftime("%Y%m%d")).replace("-", "")[:8]
    l_code, allowed, committed, locked, preference = _ac_split_inputs(planned_orders, config, day, ace_mode)
    c_limited = _c_plan_limited(planned_orders, day, config, locked, account, preview=c_preview)
    parallel = float(m_market_value or 0.0)
    if l_code and not locked and not committed:
        if (_broker_has_preexisting_strategy_position(broker_positions, day, family="L")
                or (preference and _broker_has_preexisting_strategy_position(broker_positions, day, family="M"))):
            l_code, allowed, preference = "", False, ""
    al_joint = bool(l_code) and not preference
    l_value = min(parallel, _strategy_only_market_value(broker_positions, family="L")) if (l_code or committed) and broker_positions else 0.0
    ace_cap = ace_limits(ace_mode, total_asset, parallel - l_value, l_value=max(l_value, committed),
                         streak_mult=loss_streak_multiplier_for(day, config),
                         al_joint=al_joint, l_self_allowed=allowed, cl_preference=preference,
                         c_risk_limited=c_limited)
    if locked and total_asset > 0:
        ace_cap["target_pct"] = min(ace_cap["target_pct"], locked["target"] / total_asset)
        ace_cap["hard_pct"] = min(ace_cap["hard_pct"], locked["hard"] / total_asset)
    max_position_pct = min(max_position_pct, ace_cap["hard_pct"])
    effective_total_position_pct = min(max_total_position_pct, ace_cap["target_pct"])
    min_accept_scale = (effective_total_position_pct / max_total_position_pct) if max_total_position_pct > 0 else 0.0
    available_cash = float(getattr(account, "available_cash", 0.0) or 0.0)
    market_value = float(current_market_value or 0.0)
    adjusted = planned_orders.copy()
    adjusted["live_al_joint"] = al_joint
    adjusted["live_cl_preference"] = preference
    adjusted["live_joint_l_code"] = l_code
    adjusted["live_l_self_allowed"] = allowed
    if _a_plan_limited(planned_orders, day, config, locked, account, ace_cap["hard_pct"]):
        adjusted["live_a_turnover"] = "LIMIT"
        reserve = ace_cap["target_amount"] if al_joint else ace_cap["hard_amount"]
        adjusted["live_a_reserved"] = locked.get("a_reserved", reserve)
    if c_limited:
        adjusted["live_c_risk"] = "LIMIT"
        adjusted["live_c_reserved"] = locked.get("c_reserved", locked.get("target", ace_cap["uncapped_target_amount"]))
    # 2026-08-03 统一实际成交额口径：参考价股数只负责给竞价段提供“种子数量”，
    # 真正的开仓目标按本次账户快照和当日ACE模式定仓。竞价按涨停价预挂后，
    # 09:30起POV按已确认实际成交额动态补到目标；验收下限与硬顶随本次目标缩放，
    # 硬顶同时约束累计持仓和按最坏委托价计算的累计买单。三项金额必须随计划落盘，
    # 不能再从09:20参考价或预估股数倒推，否则20cm/30cm股票会系统性少买。
    if "live_cash_cap" not in adjusted.columns:
        adjusted["live_cash_cap"] = 0.0
    for amount_column in (
        "live_target_amount",
        "live_min_acceptable_amount",
        "live_hard_cap_amount",
        "live_equity_snapshot",
        "live_available_cash_snapshot",
    ):
        if amount_column not in adjusted.columns:
            adjusted[amount_column] = 0.0
    if "risk_flags" not in adjusted.columns:
        adjusted["risk_flags"] = ""
    else:
        # planned_orders 来自 CSV 时，空 risk_flags 会被 pandas 读成 float64 NaN。
        # 后续需要追加 LIVE_SIZE_ADJUSTED 等字符串标记，先转 object，避免09:20实盘定仓时报dtype错误。
        adjusted["risk_flags"] = adjusted["risk_flags"].astype("object")

    # 同票集中度防线仍保留为纵深保护：即使上游串行仓位门禁失效，新候选也不能
    # 与昨日及更早买入且未清仓的同一标的重合。
    # ⚠️ 身份区分(用户强调):当日买入的持仓=POV拆单在途(竞价段已成交、
    # 平滑段继续买同一只票),绝不算同票冲突——只拦"昨日及更早买入且未清仓"
    # 的仓与收盘后新候选的重合。
    held_aliases: set[str] = set()
    if bool(live_cfg.get("same_stock_skip_enabled", True)):
        try:
            _today_s = today_beijing().strftime("%Y%m%d")
            for p in load_positions():
                if str(p.get("status", "")).lower() not in {"open", "sell_pending"}:
                    continue
                if str(p.get("buy_date", "")) == _today_s:
                    continue  # 当日买入=本候选的拆单开仓,不是"既有持仓"
                held_aliases.update(_ts_code_aliases(p.get("ts_code", "")))
        except Exception as e:
            logger().warning("同票检查读取持仓失败(本轮不拦截):%s", e)

    for idx, row in adjusted.iterrows():
        _resize_one_buy_order(
            quote_map, transition_full_cash, log_adjust, total_asset, available_cash, held_aliases,
            max_single_order_amount, round_lot_size, cash_buffer, max_position_pct, market_value, adjusted,
            idx, row, effective_total_position_pct, min_accept_scale, live_cfg,
        )

    return adjusted


# ── POV 贪心前置开仓执行引擎 ──────────────────────────────────────────────
# 2026-07-16 定稿(docs/two_phase_execution_design.md,83笔真实5m价格回放验证:
# 复利打平"开盘价满仓零冲击"理想口径,VWAP/TWAP铺满窗口方案被判死)。
#   竞价段 = 信号日成交额×pov_auction_share(0.1%),照旧09:20/09:24挂涨停参与竞价;
#   平滑段 = 09:30起每5分钟一片,片预算=min(剩余, 上一片实测成交额×pov_participation),
#            首片预算基数=信号日成交额×pov_first_slice_share(开盘5分钟量的实测25分位);
#   追价保护: 现价>开盘价×(1+pov_chase_cap)或涨停 → 该片跳过(涨了不追,等回落);
#   10:30收口,未完成放弃——宁可仓位不满,不追高破坏回测口径。
# 2026-08-03起，无论盘前估算是否需要拆分，开盘后都用同一POV状态按实际
# 成交额复核本次目标；已达目标则零下单结束，未达才分片补足。

POV_EXEC_LOG = PROJECT_ROOT / "reports" / "pov_execution_log.csv"
_pov_thread_lock = threading.Lock()
_pov_thread: threading.Thread | None = None


def _pov_enqueue(items: list[dict[str, Any]]) -> None:
    """把实际成交额校准任务并入当日队列并确保执行线程在跑。"""
    if not items:
        return
    today_str = today_beijing().strftime("%Y%m%d")
    state = _pov_load_state() or {"date": today_str, "items": []}
    existing = {it["ts_code"]: it for it in state.get("items", [])}
    for it in items:
        if it["ts_code"] not in existing:
            state.setdefault("items", []).append(it)
        else:
            # 同日重复触发只更新固定目标/风控快照，不重置已成交额和分片进度。
            old = existing[it["ts_code"]]
            allocation = it.get("al_allocation") or {}
            if allocation.get("c_risk") == "LIMIT" or allocation.get("a_turnover") == "LIMIT":
                old["al_allocation"] = it["al_allocation"]
            for key in (
                "target_actual_amount", "target_amt", "total_target_amt",
                "min_acceptable_amount", "hard_cap_amount", "equity_snapshot",
                "available_cash_snapshot", "broker_baseline_qty",
                "broker_baseline_cost_amount", "sig_amt", "reference_price",
            ):
                if key in it:
                    old[key] = it[key]
    _pov_save_state(state)
    for it in items:
        logger().warning(
            "📥 [POV] %s %s 实际成交额校准入队：本次目标%s、验收下限%s、"
            "硬顶%s；09:30确认竞价成交后按真实缺口分片执行。",
            it["ts_code"], it.get("name", ""),
            _entry_amount_text(it.get("target_actual_amount", it.get("target_amt", 0)), it.get("equity_snapshot")),
            _entry_amount_text(it.get("min_acceptable_amount", 0), it.get("equity_snapshot")),
            _entry_amount_text(it.get("hard_cap_amount", 0), it.get("equity_snapshot")),
        )
    _start_pov_worker()


def _enqueue_opening_pov_from_plan(
    planned_orders_path: Path | None,
    *,
    open_action: str,
    reason: str,
) -> bool:
    """09:30竞价主链缺失时，把普通正式候选恢复为同一套持久化POV任务。

    这里不再用普通计划执行器一次性整单追买。账户快照、本次目标与验收
    下限、硬顶、退出容量、ST/旧仓门禁都与09:20主路径共用；POV状态先
    落盘再启动线程，daemon重启后仍能按券商真实成交额继续，不会重复建仓。
    """

    log = logger()
    if planned_orders_path is None or not planned_orders_path.exists():
        log.error("09:30 %s失败：组合计划单不存在。", reason)
        return False
    try:
        import pandas as pd
        from src.live_order_gateway import LiveOrderGateway

        config = load_json_config(PROJECT_ROOT / "config" / "config.json")
        lt_cfg = config.get("live_trade", {})
        if not (
            bool(lt_cfg.get("pov_enabled", True))
            and bool(lt_cfg.get("entry_actual_amount_rebalance_enabled", True))
        ):
            log.error(
                "09:30 %s失败：买入POV/实际成交额校准未启用；为避免整单追买，"
                "本轮fail-closed不提交。",
                reason,
            )
            return False
        confirm = str(
            lt_cfg.get("real_order_confirm_text", "A_SYSTEM_REAL_ORDER_CONFIRMED")
        )
        try:
            LiveOrderGateway(PROJECT_ROOT / "config" / "config.json").assert_real_order_allowed(
                confirm, side="BUY"
            )
        except RuntimeError as exc:
            log.error("09:30 %s失败：实盘门禁未通过：%s", reason, exc)
            return False

        try:
            orders = pd.read_csv(planned_orders_path)
        except (OSError, pd.errors.EmptyDataError) as exc:
            log.error("09:30 %s失败：计划单读取失败：%s", reason, exc)
            return False
        buy_orders = _select_unique_buy_order_for_action(
            orders,
            open_action,
            context=f"09:30 {reason}",
        )
        if buy_orders.empty:
            return False

        broker_cfg = config.get("broker", {})
        ts_codes = buy_orders["ts_code"].dropna().astype(str).tolist()
        with _qmt_lock:
            adapter = _qmt_get(broker_cfg)
            account = adapter.query_account()
            positions_live = adapter.query_positions()
            account = guard_sizing_equity(account, positions_live, today_beijing().strftime("%Y%m%d"))
            quote_map = adapter.get_full_tick(ts_codes) if ts_codes else {}
        if _broker_has_preexisting_strategy_position(positions_live):
            log.warning("🚫 [09:30 POV恢复] 券商仍有本系统旧策略仓，全部新开仓取消。")
            return False

        buy_orders = resize_buy_orders_for_live_account(
            planned_orders=buy_orders,
            account=account,
            quote_map=quote_map,
            current_market_value=_strategy_only_market_value(
                positions_live, exclude_due_today=False, family="ACE"
            ),
            transition_full_cash=False,
            m_market_value=_non_ace_market_value(positions_live),
            broker_positions=positions_live,
        )
        today_str = today_beijing().strftime("%Y%m%d")
        pov_items: list[dict[str, Any]] = []
        for _, row in buy_orders.iterrows():
            ts_code = str(row.get("ts_code", ""))
            name_s = str(row.get("name", ""))
            qty = int(row.get("round_lot_shares", 0) or 0)
            target_amount = to_float(row.get("live_target_amount", 0.0))
            min_amount = to_float(row.get("live_min_acceptable_amount", 0.0))
            hard_amount = to_float(row.get("live_hard_cap_amount", 0.0))
            reference_price = to_float(row.get("reference_price", 0.0))
            if qty <= 0 or target_amount <= 0 or hard_amount <= 0:
                log.error(
                    "09:30 %s %s无法建立POV：股数=%d、目标=%.2f、硬顶=%.2f。",
                    ts_code,
                    name_s,
                    qty,
                    target_amount,
                    hard_amount,
                )
                continue
            if st_open_forbidden(ts_code, name_s):
                log.error("⛔ [ST禁买] %s %s 命中风险警示，09:30 POV恢复已拦截。", ts_code, name_s)
                continue
            signal_date_s = str(row.get("signal_date", "")).strip().split(".")[0]
            raw_exit_n = row.get("exit_n_days", None)
            exit_n = (
                int(float(raw_exit_n))
                if raw_exit_n is not None and str(raw_exit_n) not in {"", "nan"}
                else 2
            )
            baseline_qty, baseline_cost = _broker_position_quantity_and_cost(
                positions_live, ts_code
            )
            pov_items.append({
                "ts_code": ts_code,
                "name": name_s,
                "strategy_leg": str(row.get("strategy_leg", "")),
                "signal_date": signal_date_s,
                "broker_code": str(row.get("broker_code", ts_code)),
                "strategy_name": str(row.get("strategy_name", "A_SYSTEM_ABC")),
                "exit_n": exit_n,
                "planned_exit_date": str(row.get("planned_exit_date", "")).split(".")[0],
                "strategy_branch_id": str(row.get("matched_strategy_branch_ids", "")),
                "condition_profile_ids": str(row.get("matched_condition_profile_ids", "")),
                "exit_rule": str(row.get("exit_rule", "")),
                "sig_amt": _signal_day_amount(ts_code, signal_date_s),
                "target_amt": target_amount,
                "remain_amt": target_amount,
                "target_actual_amount": target_amount,
                "al_allocation": _ac_allocation(row, today_str),
                "min_acceptable_amount": min_amount,
                "hard_cap_amount": hard_amount,
                "equity_snapshot": to_float(row.get("live_equity_snapshot", 0.0)),
                "available_cash_snapshot": to_float(
                    row.get("live_available_cash_snapshot", 0.0)
                ),
                "broker_baseline_qty": baseline_qty,
                "broker_baseline_cost_amount": baseline_cost,
                "total_target_qty": qty,
                "total_target_amt": target_amount,
                "reference_price": reference_price,
                "auction_planned_qty": 0,
                "pov_planned_qty": qty,
                "filled_qty": 0,
                "cost_amt": 0.0,
                "slice_no": 0,
                "prev_cum_amount": 0.0,
                "done": False,
            })
            _track_execution(
                "register_entry_plan",
                entry_date=today_str,
                ts_code=ts_code,
                name=name_s,
                strategy_leg=str(row.get("strategy_leg", "")),
                signal_date=signal_date_s,
                target_qty=qty,
                target_amount=target_amount,
                reference_price=reference_price,
                auction_planned_qty=0,
                pov_planned_qty=qty,
                pov_target_amount=target_amount,
                status="09:30降级为持久化买入POV",
            )
        if not pov_items:
            log.error("09:30 %s未生成任何可执行POV任务，fail-closed不开仓。", reason)
            return False
        _pov_enqueue(pov_items)
        log.warning(
            "⚠️ 09:30 %s已转入持久化POV：%d只；不使用一次性整单追买。",
            reason,
            len(pov_items),
        )
        return True
    except Exception as exc:
        log.exception("09:30 %s建立POV异常：%s", reason, exc)
        return False


def _start_pov_worker() -> None:
    global _pov_thread
    with _pov_thread_lock:
        if _pov_thread is not None and _pov_thread.is_alive():
            return
        _pov_thread = threading.Thread(target=_pov_worker, daemon=True, name="pov-smooth-buy")
        _pov_thread.start()


def _pov_log_slice(row: dict[str, Any]) -> None:
    """逐片执行记录落盘——上线后据此滚动校准参数(竞价占比/首片占比/参与率)。"""
    try:
        import csv as _csv
        mkdir_p(POV_EXEC_LOG.parent)
        new_file = not POV_EXEC_LOG.exists()
        with open(POV_EXEC_LOG, "a", newline="", encoding="utf-8-sig") as f:
            w = _csv.DictWriter(f, fieldnames=[
                "date", "time", "ts_code", "name", "slice_no", "last_price", "open_price",
                "budget", "order_amt", "order_qty", "filled_qty", "fill_price", "remain_amt", "note"],
                extrasaction="ignore")
            if new_file:
                w.writeheader()
            w.writerow(row)
        _track_execution(
            "record_buy_slice",
            event_id=row.get("event_id", ""),
            entry_date=row.get("date", ""), time=row.get("time", ""),
            ts_code=row.get("ts_code", ""), name=row.get("name", ""),
            strategy_leg=row.get("strategy_leg", ""), signal_date=row.get("signal_date", ""),
            channel="买入POV", slice_no=row.get("slice_no", 0),
            order_id=row.get("order_id", ""), budget=row.get("budget", 0),
            order_price=row.get("order_price", 0), order_qty=row.get("order_qty", 0),
            filled_qty=row.get("filled_qty", 0), fill_price=row.get("fill_price", 0),
            benchmark_open=row.get("open_price", 0), remaining_amount=row.get("remain_amt", 0),
            status="已成交" if int(row.get("filled_qty", 0) or 0) > 0 else "未成交",
            note=row.get("note", ""),
        )
    except Exception as e:
        logger().warning("POV执行日志写入失败（不影响交易）：%s", e)


def _pov_slice_row(it: dict[str, Any], **kw: Any) -> dict[str, Any]:
    base = dict(date=today_beijing().strftime("%Y%m%d"), time=now_beijing().strftime("%H:%M:%S"),
                ts_code=it.get("ts_code", ""), name=it.get("name", ""), slice_no=it.get("slice_no", 0),
                last_price="", open_price="", budget="", order_amt="", order_qty="",
                filled_qty="", fill_price="", remain_amt=round(float(it.get("remain_amt", 0)), 2), note="",
                strategy_leg=it.get("strategy_leg", ""), signal_date=it.get("signal_date", ""),
                order_id="", order_price="", event_id="")
    base.update(kw)
    return base


def _broker_position_quantity_and_cost(
    broker_positions: Any, ts_code: str
) -> tuple[int, float]:
    """读取券商同代码持仓数量与成本额；兼容快照对象和字典测试桩。"""
    aliases = _ts_code_aliases(ts_code)
    quantity = 0
    cost_amount = 0.0
    for position in broker_positions or []:
        p_code = (
            position.get("ts_code", "")
            if isinstance(position, dict)
            else getattr(position, "ts_code", "")
        )
        if not any(alias in aliases for alias in _ts_code_aliases(p_code)):
            continue
        volume = int(
            (position.get("volume", 0) if isinstance(position, dict)
             else getattr(position, "volume", 0)) or 0
        )
        cost_price = float(
            (position.get("cost_price", 0.0) if isinstance(position, dict)
             else getattr(position, "cost_price", 0.0)) or 0.0
        )
        if volume > 0:
            quantity += volume
            cost_amount += volume * max(cost_price, 0.0)
    return quantity, cost_amount


def _today_local_entry_cost(ts_code: str) -> float:
    """汇总本地账本中同一标的今天已确认的竞价/POV实际买入成本。"""
    aliases = _ts_code_aliases(ts_code)
    today_str = today_beijing().strftime("%Y%m%d")
    total = 0.0
    for position in load_positions():
        if str(position.get("status", "")).lower() not in {"open", "sell_pending"}:
            continue
        buy_date = "".join(ch for ch in str(position.get("buy_date", "")) if ch.isdigit())[:8]
        if buy_date != today_str:
            continue
        if not any(alias in aliases for alias in _ts_code_aliases(position.get("ts_code", ""))):
            continue
        shares = int(position.get("entry_shares", position.get("shares", 0)) or 0)
        buy_price = float(position.get("buy_price", 0.0) or 0.0)
        total += max(shares, 0) * max(buy_price, 0.0)
    return total


def _confirmed_entry_actual_amount(it: dict[str, Any], broker_positions: Any) -> float:
    """取本次开仓累计实际成交额；优先本地成交明细，券商持仓成本兜底。

    09:20已存在的人工同票持仓通过baseline成本扣除，不把人工仓误计为策略开仓。
    券商成本回报短暂为0时，使用已落盘竞价成本+本线程已确认POV成本兜底。
    """
    _qty, broker_total_cost = _broker_position_quantity_and_cost(
        broker_positions, str(it.get("ts_code", ""))
    )
    baseline_cost = max(float(it.get("broker_baseline_cost_amount", 0.0) or 0.0), 0.0)
    broker_incremental_cost = max(broker_total_cost - baseline_cost, 0.0)
    local_and_running_cost = (
        _today_local_entry_cost(str(it.get("ts_code", "")))
        + max(float(it.get("cost_amt", 0.0) or 0.0), 0.0)
    )
    # 本地竞价成交价和POV逐片成交价都是不含手续费的真实成交额，口径最精确；
    # QMT cost_price在部分券商版本会把佣金摊入成本，只有本地尚无已确认成交时
    # 才用券商增量成本兜底，避免几十元费用误差导致少补一手。
    return local_and_running_cost if local_and_running_cost > 0 else broker_incremental_cost


def _limited_ac_committed_cost(item, broker_positions, actual: float) -> float:
    """A/C 限仓时核实同票全部存量，恢复时不能将已成交部分当作起始持仓扣除。"""
    qty, broker_cost = _broker_position_quantity_and_cost(broker_positions, item["ts_code"])
    previous = float(item.get("confirmed_actual_amount", 0.0) or 0.0)
    if not all(math.isfinite(x) and x >= 0 for x in (actual, broker_cost, previous)) or (qty > 0 and not broker_cost):
        raise AllocationError("限仓同票持仓成本不明，禁止补买")
    return max(actual, broker_cost, previous)


def _pov_submit_buy_slice(
    it, broker_cfg, today_str, log, lot_size, actual_amount, OrderRequest, qty, last, ts_code, name_s, price,
    target_amount, slice_no, budget, open_p, order_amount_cap, submit_deadline="", source_key="", ladder_step=0,
):
    """提交一片买入POV委托，确认成交（未成撤单再确认终态），累计实际成交额并判断是否完成（从 _pov_execute_slice 拆出，语句原样）。"""
    request = OrderRequest(
        ts_code=ts_code, broker_code=str(it.get("broker_code", ts_code)),
        side="BUY", quantity=qty, price_type="FIXED_PRICE", price=price,
        strategy_name=str(it.get("strategy_name", "A_SYSTEM_ABC")),
        remark=f"POV实际金额校准-{today_str}",
        strategy_leg=str(it.get("strategy_leg", "")).upper(),
        business_date=today_str,
        signal_date=str(it.get("signal_date", "")),
        planned_exit_date=str(it.get("planned_exit_date", "")),
        purpose="OPEN",
        source_key=source_key or f"BUY_POV|{today_str}|{ts_code}|{slice_no + 1}",
        submit_deadline=submit_deadline,
        metadata={
            "execution_channel": "买入POV",
            "name": name_s,
            "strategy_branch_id": str(it.get("strategy_branch_id", "")),
            "condition_profile_ids": str(it.get("condition_profile_ids", "")),
            "exit_rule": str(it.get("exit_rule", "")),
        },
    )
    with _qmt_lock:
        adapter = _qmt_get(broker_cfg)
    result = adapter.place_order(request)
    if not result.accepted:
        if ladder_step:
            it["_ladder_result"] = _ladder_outcome(False, result.message)
        (log.warning if ladder_step else log.error)(
            "❌ [POV] %s 片%d%s提交失败：%s（%d股，委托%.2f，取价时最新%.2f，开盘%.2f）", ts_code, slice_no + 1,
            f"开盘阶梯第{ladder_step}档" if ladder_step else "", result.message, qty, price, last, open_p)
        _pov_log_slice(_pov_slice_row(it, last_price=last, order_qty=qty, note=f"提交失败:{result.message}"))
        return True, None
    oid = str(result.order_id or "")
    fill = _confirm_fill(
        broker_cfg,
        oid,
        qty,
        f"POV片{slice_no + 1}",
        timeout_sec=_ladder_hold_seconds(submit_deadline, 90) if ladder_step else 90,  # 阶梯挂单挂到下一片前
        poll_sec=5,
    )
    if fill.filled_qty < qty and not fill.is_terminal:
        _try_cancel_order(broker_cfg, oid, ts_code)
        # 撤单成败以订单终态为准(2026-07-10口径),再确认一次拿最终成交数
        fill = _confirm_fill(
            broker_cfg,
            oid,
            qty,
            f"POV片{slice_no + 1}终态",
            timeout_sec=20,
            poll_sec=3,
        )
    fq = int(fill.filled_qty or 0)
    fp = float(fill.avg_price) if float(getattr(fill, "avg_price", 0) or 0) > 0 else last
    if ladder_step:
        it["_ladder_result"] = _ladder_outcome(True, "", fq, getattr(fill, "status_code", None))
    confirmed_after = actual_amount
    if fq > 0:
        it["filled_qty"] = int(it.get("filled_qty", 0)) + fq
        it["cost_amt"] = float(it.get("cost_amt", 0.0)) + fq * fp
        confirmed_after = actual_amount + fq * fp
        it["confirmed_actual_amount"] = confirmed_after
        it["remain_amt"] = max(target_amount - confirmed_after, 0.0)
        it.setdefault("order_ids", []).append(oid)
    if fq:
        outcome = f"成交{fq}股@{fp:.2f}"
    elif getattr(fill, "status_code", None) == 57:
        outcome = "零成交，" + broker_rejection_message(getattr(fill, "raw", None))
    elif getattr(fill, "status_code", None) in (53, 54):
        outcome = "零成交，已撤"
    else:
        outcome = "未确认成交，委托状态待核"
    log.info(
        "[POV] %s %s 片%d：累计实际%.2f万/目标%.2f万，预算%.1f万，"
        "挂%d股@%.2f（最坏%.2f万）%s，剩余%.2f万",
        ts_code, name_s, slice_no + 1, actual_amount / 1e4, target_amount / 1e4,
        budget / 1e4, qty, price, qty * price / 1e4, outcome,
        float(it["remain_amt"]) / 1e4,
    )
    _pov_log_slice(_pov_slice_row(
        it, event_id=f"买入POV|{today_str}|{ts_code}|{slice_no + 1}|{oid}",
        order_id=oid, order_price=price,
        last_price=last, open_price=open_p, budget=round(order_amount_cap, 0),
        order_amt=round(qty * price, 0), order_qty=qty,
        filled_qty=fq, fill_price=round(fp, 3) if fq else 0.0,
        note=f"成交后累计实际{confirmed_after:.2f}元" if fq else outcome,
    ))
    if confirmed_after + 0.01 >= target_amount:
        it["done"] = True
        it["done_reason"] = f"累计实际成交额已达到本次目标{_entry_amount_text(target_amount, it.get('equity_snapshot'))}"
    elif target_amount - confirmed_after < price * lot_size:
        it["done"] = True
        it["done_reason"] = f"距本次目标{_entry_amount_text(target_amount, it.get('equity_snapshot'))}不足一手"
        it["target_gap_one_lot_amount"] = round(price * lot_size, 2)
    return False, None


def _pov_quote_blocked(it: dict[str, Any], ts_code: str, name_s: str, quote: Any, slice_no: int) -> bool:
    """行情过时不计片数、不更新成交额基线，第一片有效时仍按首片预算计算。

    开盘头一分钟行情还停在09:25竞价快照时只标记open_quote_pending，线程几秒后只重跑这一只（2026-12-18起）。
    """
    blocked_quote = buy_quote_stale_skip(
        "ACE开盘补仓", ts_code, name_s, quote,
        "行情恢复后下个固定时点按首片规则复查，仍到10:30收口" if slice_no == 0
        else "行情恢复后下一片按累计成交额补回，仍到10:30收口", it, open_retry=True,
    )
    if blocked_quote is None:
        return False
    if blocked_quote.retry_soon:
        it["open_quote_pending"] = True
    else:
        _pov_log_slice(_pov_slice_row(it, note=f"{blocked_quote.detail},不按旧价挂单,本片跳过"))
    return True


def _pov_open_ladder(it: dict[str, Any], broker_cfg: dict, log: Any, quote: Any, ctx: dict[str, Any]) -> None:
    """开盘第一片阶梯挂单（2026-12-18起，用户同意）：开盘价09:25就定了，不等QMT行情更新，09:30:00起按
    开盘价+2% → 开盘价 → 开盘价−2%从高到低各试一次，券商明确拒单才试下一档，同一时间只有一张单。
    受理的那一档确认成交，没成交挂到下一片前15秒再撤（开盘冲高常在第2分钟回落），之后09:35:10起的片照常补。
    三档都被拒、没发出或没有可挂的档，回到原来的第一片：09:31前每2秒重查行情，拿到连续竞价行情按现价挂。
    """
    from src.broker_adapter import OrderRequest

    ts_code, name_s = str(it["ts_code"]), str(it.get("name", ""))
    prices = open_ladder_prices(ctx["open_p"], ctx["chase"], float(getattr(quote, "upper_limit", 0.0) or 0.0),
                                float(getattr(quote, "lower_limit", 0.0) or 0.0))

    def try_price(price: float, step: int) -> str:
        qty, _gap, _room, amount_cap = _calculate_pov_buy_quantity(
            target_amount=ctx["target"], hard_cap_amount=ctx["hard_cap"], confirmed_actual_amount=ctx["actual"],
            available_cash=ctx["cash"], cash_buffer=ctx["cash_buffer"], slice_budget=ctx["budget"],
            order_price=price, lot_size=ctx["lot"],
        )
        if qty < ctx["lot"] or ctx["actual"] + qty * price > ctx["hard_cap"] + 1e-6 or st_open_forbidden(ts_code, name_s):
            return LADDER_STOP
        it.pop("_ladder_result", None)
        _pov_submit_buy_slice(
            it, broker_cfg, ctx["today"], log, ctx["lot"], ctx["actual"], OrderRequest, qty, ctx["last"], ts_code,
            name_s, price, ctx["target"], 0, ctx["budget"], ctx["open_p"], amount_cap, ctx["deadline"],
            source_key=f"BUY_POV|{ctx['today']}|{ts_code}|1|LADDER{step}", ladder_step=step,
        )
        return str(it.pop("_ladder_result", LADDER_STOP))

    outcome = _run_open_ladder(prices, try_price)
    it["open_ladder_done"] = True
    if outcome == LADDER_PLACED:
        return
    it["slice_no"] = 0
    it["open_quote_pending"] = True
    text = "没有可挂的档" if not prices else ("各档都被券商拒单" if outcome != LADDER_STOP else "没挂上")
    log.warning("[POV] %s %s 开盘阶梯挂单%s（开盘%.2f，挂价%s），改为09:31前每2秒重查行情、按现价挂。",
                ts_code, name_s, text, ctx["open_p"], "/".join(f"{x:.2f}" for x in prices) or "无")
    _pov_log_slice(_pov_slice_row(it, open_price=ctx["open_p"], note=f"开盘阶梯挂单{text},改等行情"))


def _read_ac_pov_snapshot(broker_cfg, ts_code, deadline):
    """资金、持仓、行情在同一把短锁中读取；如需复取，锁外等待后整组重新查询。"""
    def read_slice():
        with _qmt_lock:
            adapter = _qmt_get(broker_cfg)
            account = adapter.query_account()
            positions = adapter.query_positions()
            return adapter.get_full_tick([ts_code]), account, positions

    quotes, account, positions = _read_pov_snapshot(read_slice, deadline)
    # 每片的硬顶按当时总资产算：读错偏低会误停补仓、误报“超过硬顶”，同样先核对（2026-12-23）。
    account = guard_sizing_equity(account, positions, today_beijing().strftime("%Y%m%d"))
    return quotes.get(ts_code), account, positions


def _pov_execute_slice(
    it: dict[str, Any],
    broker_cfg: dict,
    part: float,
    first_share: float,
    chase: float,
    today_str: str,
    log: Any,
    cash_buffer: float = 1000.0,
    max_position_pct: float = ACE_FULL_HARD_CAP_PCT,
    lot_size: int = 100,
    config: dict | None = None,
) -> None:
    """按累计实际成交额执行一片POV，并在下单前锁死本次最坏委托金额硬顶。"""
    from src.broker_adapter import OrderRequest

    it.pop("open_quote_pending", None)  # 只反映本次执行；开盘行情还是竞价快照时下面重新标上
    if str(it.get("strategy_leg", "")).strip().upper() in _EXIT_ONLY_LEGS:
        log.warning("策略已退役，按已确认的成交收口，不恢复 %s 补买。", it.get("ts_code", ""))
        _pov_finalize_item(it, log, "策略已退役，停止补买")
        return
    submit_deadline = open_buy_pov_submit_deadline(now_beijing())
    ts_code = str(it["ts_code"])
    name_s = str(it.get("name", ""))
    slice_no = int(it.get("slice_no", 0))
    try:
        # 竞价原单尚未终态时禁止叠加POV。否则残单和新单可能同时成交，任何单路
        # 资金计算都无法保证二者合计不超过本次硬顶。
        if _has_pending_buy_for_code(ts_code):
            _pov_log_slice(_pov_slice_row(it, note="竞价残单未确认终态,本片禁止叠加"))
            return

        quote, account, broker_positions = _read_ac_pov_snapshot(broker_cfg, ts_code, submit_deadline)
        if quote is None:
            _pov_log_slice(_pov_slice_row(it, note="无行情,本片跳过"))
            return
        ladder = slice_no == 0 and not it.get("open_ladder_done") and open_ladder_ready(quote, now_beijing())
        if not ladder and _pov_quote_blocked(it, ts_code, name_s, quote, slice_no):
            return
        open_p = float(getattr(quote, "open_price", 0.0) or getattr(quote, "open", 0.0) or 0.0)
        if not math.isfinite(open_p) or open_p <= 0:
            _pov_log_slice(_pov_slice_row(it, note="当日开盘价未确认,本片跳过"))
            return
        it["slice_no"] = slice_no + 1

        target_amount = float(
            it.get("target_actual_amount", it.get("total_target_amt", it.get("target_amt", 0.0)))
            or 0.0
        )
        stored_hard_cap = float(it.get("hard_cap_amount", 0.0) or 0.0)
        current_total_asset = float(getattr(account, "total_asset", 0.0) or 0.0)
        current_85_cap = current_total_asset * max_position_pct if current_total_asset > 0 else 0.0
        # 同时受开仓固定快照的本次硬顶和当前账户的配置仓位上限约束。
        # 两种金额取更小值，不用旧快照放大风险。
        hard_cap_amount = min(
            cap for cap in (stored_hard_cap, current_85_cap) if cap > 0
        ) if (stored_hard_cap > 0 or current_85_cap > 0) else 0.0
        actual_amount = _confirmed_entry_actual_amount(it, broker_positions)
        order_cap = _checked_ac_order_cap(it, today_str, config or {}, it.get("al_allocation") or {},
                                     to_float(it.get("equity_snapshot")), target_amount, stored_hard_cap, current_total_asset)
        if order_cap is not None:
            hard_cap_amount = min(hard_cap_amount, order_cap)
            actual_amount = _limited_ac_committed_cost(it, broker_positions, actual_amount)
        it["confirmed_actual_amount"] = actual_amount
        it["remain_amt"] = max(target_amount - actual_amount, 0.0)

        if hard_cap_amount <= 0 or target_amount <= 0:
            it["done"] = True
            it["done_reason"] = "本次目标或硬顶不可得"
            _pov_log_slice(_pov_slice_row(it, note="本次目标或硬顶不可得,停止买入"))
            return
        if actual_amount > hard_cap_amount + 1.0:
            it["done"] = True
            it["done_reason"] = f"累计实际成交额已超过本次硬顶{_entry_amount_text(hard_cap_amount, it.get('equity_snapshot'))}"
            log.critical(
                "🚨 [POV] %s 累计实际成交额%s已超过本次硬顶%s，停止全部补仓！",
                ts_code, _entry_amount_text(actual_amount, it.get("equity_snapshot")),
                _entry_amount_text(hard_cap_amount, it.get("equity_snapshot")),
            )
            if not it.get("hard_cap_breach_notified"):
                it["hard_cap_breach_notified"] = True
                _notify(
                    "buy_result", "🚨 开仓金额超过本次硬顶",
                    f"{ts_code} {name_s} QMT确认累计实际成交额"
                    f"{_entry_amount_text(actual_amount, it.get('equity_snapshot'))}，"
                    f"超过当前硬顶{_entry_amount_text(hard_cap_amount, it.get('equity_snapshot'))}。"
                    "系统已停止全部补仓，请立即核对。",
                    level="critical", call=True,
                )
            return
        if actual_amount + 0.01 >= target_amount:
            it["done"] = True
            it["done_reason"] = f"累计实际成交额已达到本次目标{_entry_amount_text(target_amount, it.get('equity_snapshot'))}"
            _pov_log_slice(_pov_slice_row(
                it, note=f"累计实际成交额{actual_amount:.2f}元已达本次目标"
                f"{_entry_amount_text(target_amount, it.get('equity_snapshot'))},不补仓"
            ))
            return

        last = float(getattr(quote, "last_price", 0.0) or 0.0)
        upper = float(getattr(quote, "upper_limit", 0.0) or 0.0)
        cum_amt = float(getattr(quote, "amount", 0.0) or 0.0)
        prev_cum = float(it.get("prev_cum_amount", 0.0) or 0.0)
        it["prev_cum_amount"] = cum_amt

        sig_amt = float(it.get("sig_amt", 0.0) or 0.0)
        if slice_no == 0:
            # 首片:盘中量差分尚不可用,用信号日成交额×实测首片占比;读不到就等第二片
            budget = sig_amt * first_share * part if sig_amt > 0 else 0.0
        else:
            budget = max(cum_amt - prev_cum, 0.0) * part
        if not math.isfinite(last) or last <= 0 or budget <= 0:
            _pov_log_slice(_pov_slice_row(it, last_price=last, budget=round(budget, 0),
                                          note="无现价或预算为0,本片跳过"))
            return
        if ladder:
            return _pov_open_ladder(it, broker_cfg, log, quote, dict(
                open_p=open_p, chase=chase, target=target_amount, hard_cap=hard_cap_amount, actual=actual_amount,
                cash=float(getattr(account, "available_cash", 0.0) or 0.0), cash_buffer=cash_buffer, budget=budget,
                lot=lot_size, last=last, today=today_str, deadline=submit_deadline))
        if upper > 0 and last >= upper - 1e-6:
            _pov_log_slice(_pov_slice_row(it, last_price=last, note="涨停,不追,本片跳过"))
            return
        cap_price = _round_stock_price(open_p * (1 + chase))
        if last > cap_price:
            _pov_log_slice(_pov_slice_row(it, last_price=last, open_price=open_p,
                                          note=f"追价保护:现价>开盘×{1 + chase:.2f},本片跳过"))
            return
        # 开盘追价保护与连续竞价申报上限分别核对。按最终委托限价校验资金与硬顶。
        strategy_limit = min(cap_price, upper) if upper > 0 else cap_price
        price = pov_buy_limit(ts_code, quote, strategy_limit)
        if not (0 < price <= strategy_limit):
            _pov_log_slice(_pov_slice_row(it, note="无有效连续竞价买入限价,本片跳过"))
            return
        if price < strategy_limit:
            log.info("[POV] %s 开盘保护限价%.2f超出当前申报范围，按盘口基准%.2f核定股数",
                     ts_code, strategy_limit, price)
        available_cash = float(getattr(account, "available_cash", 0.0) or 0.0)
        qty, target_gap, hard_room, order_amount_cap = _calculate_pov_buy_quantity(
            target_amount=target_amount,
            hard_cap_amount=hard_cap_amount,
            confirmed_actual_amount=actual_amount,
            available_cash=available_cash,
            cash_buffer=cash_buffer,
            slice_budget=budget,
            order_price=price,
            lot_size=lot_size,
        )
        it["remain_amt"] = target_gap
        if qty < lot_size:
            one_lot_amount = price * lot_size
            if target_gap + 0.01 < one_lot_amount:
                it["done"] = True
                it["done_reason"] = f"距本次目标{_entry_amount_text(target_amount, it.get('equity_snapshot'))}不足一手"
                it["target_gap_one_lot_amount"] = round(one_lot_amount, 2)
                note = "目标缺口不足一手,在允许误差内结束"
            elif hard_room + 0.01 < one_lot_amount:
                it["done"] = True
                it["done_reason"] = f"本次硬顶{_entry_amount_text(hard_cap_amount, it.get('equity_snapshot'))}空间不足一手"
                note = f"本次硬顶{_entry_amount_text(hard_cap_amount, it.get('equity_snapshot'))}空间不足一手,停止补仓"
            elif max(available_cash - cash_buffer, 0.0) + 0.01 < one_lot_amount:
                it["done"] = True
                it["done_reason"] = "真实可用现金不足一手"
                note = "QMT真实可用现金不足一手,停止补仓"
            else:
                note = "本片流动性预算不足一手,等待下一片"
            _pov_log_slice(_pov_slice_row(
                it, last_price=last, open_price=open_p, budget=round(budget, 0), note=note
            ))
            return
        if actual_amount + qty * price > hard_cap_amount + 1e-6:
            # 理论上纯函数已经保证；保留下单前最后断言，未来改计算也不能穿线。
            log.critical("POV下单前本次硬顶%s断言失败：%s",
                         _entry_amount_text(hard_cap_amount, it.get("equity_snapshot")), ts_code)
            _pov_log_slice(_pov_slice_row(it, note="本次硬顶断言失败,拒绝下单"))
            return
        if st_open_forbidden(ts_code, it.get("name", "")):
            if not it.get("st_blocked_notified"):
                it["st_blocked_notified"] = True
                log.error("⛔ [ST禁买] %s %s 命中ST/风险警示铁律，POV全部买入片拦截。", ts_code, it.get("name", ""))
                _notify("buy_result", "⛔ ST股禁买拦截",
                        f"{ts_code} {it.get('name','')} 为ST/风险警示股，全局铁律禁止开仓，POV买入片已全部拦截。",
                        level="timeSensitive")
            return
        _done, _value = _pov_submit_buy_slice(
            it, broker_cfg, today_str, log, lot_size, actual_amount, OrderRequest, qty, last, ts_code, name_s,
            price, target_amount, slice_no, budget, open_p, order_amount_cap, submit_deadline,
        )
        if _done:
            return _value
    except Exception as e:
        log.error("POV片执行异常（%s）：%s", ts_code, e)
        _pov_log_slice(_pov_slice_row(it, note=f"异常:{e}"))


def _pov_finalize_item(it: dict[str, Any], log: Any, reason: str) -> None:
    """单标的金额校准完结：落地POV成交，并按本次验收下限与硬顶验收。"""
    it["done"] = True
    it["finalized"] = True
    it["done_reason"] = reason
    if stale_skip_text(it):
        reason = f"{reason}；{stale_skip_text(it)}"
    today_str = today_beijing().strftime("%Y%m%d")
    fq = int(it.get("filled_qty", 0))
    ts_code = str(it["ts_code"])
    name_s = str(it.get("name", ""))
    target_amount = float(
        it.get("target_actual_amount", it.get("total_target_amt", it.get("target_amt", 0.0)))
        or 0.0
    )
    min_acceptable_amount = float(it.get("min_acceptable_amount", 0.0) or 0.0)
    hard_cap_amount = float(it.get("hard_cap_amount", 0.0) or 0.0)
    equity_snapshot = float(it.get("equity_snapshot", 0.0) or 0.0)
    actual_total = max(
        float(it.get("confirmed_actual_amount", 0.0) or 0.0),
        _today_local_entry_cost(ts_code) + float(it.get("cost_amt", 0.0) or 0.0),
    )
    it["confirmed_actual_amount"] = actual_total
    actual_pct = actual_total / equity_snapshot if equity_snapshot > 0 else 0.0
    if fq > 0:
        avg = float(it["cost_amt"]) / fq
        _record_live_buy(
            recovery_context="买入POV",
            order_id=f"pov-{today_str}-{ts_code}",
            ts_code=ts_code, name=name_s,
            signal_date=str(it.get("signal_date", "")),
            buy_date=today_str, shares=fq, buy_price=avg,
            strategy_leg=str(it.get("strategy_leg", "")),
            exit_n_days=int(it.get("exit_n", 2)),
            execution_channel="买入POV",
            planned_order_qty=int(it.get("pov_planned_qty", fq) or fq),
            planned_exit_date_override=str(it.get("planned_exit_date", "") or ""),
            component_order_ids=[str(oid) for oid in it.get("order_ids", []) if str(oid)],
            strategy_branch_id=str(it.get("strategy_branch_id", "")),
            condition_profile_ids=str(it.get("condition_profile_ids", "")),
            exit_rule=str(it.get("exit_rule", "")),
        )
        _notify("buy_result", "✅ POV平滑段买入完成",
                f"策略={it.get('strategy_leg', '')} {ts_code} {name_s} 平滑段成交{fq}股 "
                f"成本{avg:.2f} 市值{_fmt_wan(fq * avg)}；累计实际开仓"
                f"{_entry_amount_text(actual_total, equity_snapshot)}（本次目标"
                f"{_entry_amount_text(target_amount, equity_snapshot)}，"
                f"硬顶{_entry_amount_text(hard_cap_amount, equity_snapshot)}；{reason}）。")
        log.warning(
            "✅ [POV] %s %s 金额校准完结（%s）：POV成交%d股@%.2f，"
            "累计实际%s/目标%s",
            ts_code, name_s, reason, fq, avg, _entry_amount_text(actual_total, equity_snapshot),
            _entry_amount_text(target_amount, equity_snapshot),
        )
        _track_execution(
            "update_entry_status",
            entry_date=today_str, ts_code=ts_code,
            strategy_leg=str(it.get("strategy_leg", "")),
            signal_date=str(it.get("signal_date", "")),
            status="买入POV已结束",
        )
    else:
        _notify("buy_result", "ℹ️ 开仓金额校准结束",
                f"{ts_code} {name_s} POV未新增成交（{reason}）；集合竞价等渠道累计实际开仓"
                f"{actual_total / 1e4:.2f}万，占开仓快照总资产{_entry_pct_text(actual_total, equity_snapshot)}。")
        log.warning("[POV] %s %s 金额校准完结（%s）：POV零成交，累计实际%s",
                    ts_code, name_s, reason, _entry_amount_text(actual_total, equity_snapshot))
        _track_execution(
            "update_entry_status",
            entry_date=today_str, ts_code=ts_code,
            strategy_leg=str(it.get("strategy_leg", "")),
            signal_date=str(it.get("signal_date", "")),
            status="买入POV零成交",
        )

    # 验收下限不是强行追价线：涨停、超过开盘2%、流动性不足时仍须停止。但收口低于
    # 本次验收下限必须明确告警，不能把明显少仓静默当作完成；超过硬顶则升级为最高风险。
    if hard_cap_amount > 0 and actual_total > hard_cap_amount + 1.0:
        _notify(
            "buy_result", "🚨 开仓金额超过本次硬顶",
            f"{ts_code} {name_s} 最终累计实际开仓{_entry_amount_text(actual_total, equity_snapshot)}，"
            f"超过硬顶{_entry_amount_text(hard_cap_amount, equity_snapshot)}。"
            "系统已停止补仓，请立即核对QMT持仓与当日成交。",
            level="critical", call=True,
        )
    elif min_acceptable_amount > 0 and actual_total + 1.0 < min_acceptable_amount:
        # 2026-11-24（用户要求）：POV按委托价判断距本次目标不足一手而停下、累计实际确实只差不到一手时，
        # 少于验收下限只是整手取整（停手期目标20%与下限19.39%只差约0.6%，小账户常不到一手），
        # 是按规则正常完成：推✅成功提示、普通级别；其余少仓仍按⚠️紧急推送。时间写本次实际收口和
        # 最终收口10:30。只改推送。
        one_lot_amount = float(it.get("target_gap_one_lot_amount", 0.0) or 0.0)
        within_one_lot = one_lot_amount > 0 and target_amount - actual_total + 0.01 < one_lot_amount
        close_text = f"本次实际收口{now_beijing().strftime('%H:%M')}（最终收口10:30）"
        actual_text = (f"累计实际开仓{actual_total / 1e4:.2f}万"
                       f"（占开仓快照总资产{_entry_pct_text(actual_total, equity_snapshot)}）")
        if within_one_lot:
            _notify(
                "buy_result", "✅ 实际开仓正常（距目标不足一手）",
                f"{ts_code} {name_s} {close_text}，{actual_text}；距本次目标"
                f"{_entry_amount_text(target_amount, equity_snapshot)}不足一手，按规则补到目标为止、"
                f"不超过目标，开仓正常完成。整手取整后略低于验收下限"
                f"{_entry_amount_text(min_acceptable_amount, equity_snapshot)}，不需要处理。",
                level="active",
            )
        else:
            _notify(
                "buy_result", "⚠️ 实际开仓低于本次验收下限",
                f"{ts_code} {name_s} {close_text}，{actual_text}，低于验收下限"
                f"{_entry_amount_text(min_acceptable_amount, equity_snapshot)}。"
                f"原因：{reason}；系统不会突破+2%追价保护强补。",
                level="timeSensitive",
            )


def _finalize_expired_pov_for_startup() -> int:
    """交易对账及持仓投影成功后，对超时的当天POV按真实成交收口。

    原工作线程异常退出后，10:30之后重启不会再恢复买入线程。这里仅调用
    原收口及少仓告警路径，不查询券商，不补买，不撤单，不改持仓退出规则。
    """
    now = now_beijing()
    if now.time() < datetime.time(10, 30):
        return 0
    state = _pov_load_state()
    if state.get("date") != now.strftime("%Y%m%d"):
        return 0
    pending = [it for it in state.get("items", []) if not it.get("finalized")]
    for it in pending:
        _pov_finalize_item(it, logger(), "故障恢复已超过10:30，按已确认成交收口，放弃剩余买入")
    if pending:
        _pov_save_state(state)
        logger().warning("[POV恢复收口] 已结算%d项，不补买、不撤单。", len(pending))
    return len(pending)


def _pov_worker() -> None:
    """POV平滑段执行线程:09:30:00开盘第一片阶梯挂单,之后09:35:10起每5分钟一片,10:30收口。

    礼让式QMT访问(短锁),与止盈线程同款;只做BUY,与卖出链路零交叠
    (平滑段10:30前结束,14:40撤买单/14:55平仓在其之后)。
    """
    log = logger()
    try:
        config = load_json_config(PROJECT_ROOT / "config" / "config.json")
        broker_cfg = config.get("broker", {})
        lt = config.get("live_trade", {})
        # 实盘下单闸门:worker可能由断点恢复独立启动,必须自带校验(09:20路径的
        # gateway.assert_real_order_allowed 不覆盖这里)。
        try:
            from src.live_order_gateway import LiveOrderGateway
            LiveOrderGateway(PROJECT_ROOT / "config" / "config.json").assert_real_order_allowed(
                str(lt.get("real_order_confirm_text", "A_SYSTEM_REAL_ORDER_CONFIRMED")),
                side="BUY",
            )
        except RuntimeError as e:
            log.error("❌ [POV] 实盘下单条件不满足,平滑段执行线程退出：%s", e)
            return
        # POV线程支持断点恢复，不能假设一定经过当天09:20的计划门禁；恢复后先用
        # 券商真实持仓做一次串行单仓校验，防止旧状态文件在旧仓未清时继续买入。
        with _qmt_lock:
            adapter = _qmt_get(broker_cfg)
            positions_live = adapter.query_positions()
        if _broker_has_preexisting_strategy_position(positions_live):
            log.warning("🚫 [POV] 券商仍有本系统旧策略仓，取消剩余买入POV，线程退出。")
            return
        part = float(lt.get("pov_participation", 0.10))
        first_share = float(lt.get("pov_first_slice_share", 0.18))
        chase = float(lt.get("pov_chase_cap", 0.02))
        cash_buffer = float(lt.get("cash_buffer_amount", 1000.0))
        max_position_pct = min(float(lt.get("max_position_pct", ACE_FULL_HARD_CAP_PCT)), ACE_FULL_HARD_CAP_PCT)
        lot_size = int(lt.get("round_lot_size", 100))
        today_str = today_beijing().strftime("%Y%m%d")
        end_dt = now_beijing().replace(hour=10, minute=30, second=0, microsecond=0)
        first_dt = now_beijing().replace(hour=POV_FIRST_SLICE_TIME.hour, minute=POV_FIRST_SLICE_TIME.minute,
                                         second=0, microsecond=0)
        log.info("POV平滑执行线程启动：09:30:00开盘第一片阶梯挂单,之后每5分钟一片,参与率%.0f%%,首片基数%.0f%%,"
                 "追价保护+%.0f%%,10:30收口。", part * 100, first_share * 100, chase * 100)
        while True:
            now = now_beijing()
            state = _pov_load_state()
            todo = [it for it in state.get("items", []) if not it.get("done")]
            if not todo:
                log.info("POV平滑段全部完成,线程退出。")
                return
            if now >= end_dt:
                for it in todo:
                    _pov_finalize_item(it, log, "10:30收口,放弃剩余")
                _pov_save_state(state)
                return
            if now < first_dt:
                time.sleep(min((first_dt - now).total_seconds(), 60))
                continue
            # 当前处于某片时刻(或恢复启动晚到):立即执行一片
            def run_slices(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
                for it in items:
                    _pov_execute_slice(
                        it, broker_cfg, part, first_share, chase, today_str, log,
                        cash_buffer=cash_buffer,
                        max_position_pct=max_position_pct,
                        lot_size=lot_size, config=config,
                    )
                    if it.get("done") and not it.get("finalized"):
                        _pov_finalize_item(it, log, str(it.get("done_reason", "完成")))
                waiting = [it for it in items if it.pop("open_quote_pending", False) and not it.get("done")]
                _pov_save_state(state)
                return waiting

            _retry_open_quote_waiting(run_slices, run_slices(todo))
            # 对齐下一个5分钟网格（第一片09:30:00之后是09:35:10），按墙钟复核到点再执行（防早醒把本片截止算成本片开始时间）
            _sleep_until_slice(min(next_open_buy_pov_slice(now_beijing()), end_dt))
    except Exception as e:
        log.error("POV平滑执行线程异常退出：%s", e)
        _notify("system_error", "❌ POV平滑执行线程异常",
                f"平滑段买入线程异常:{e}。剩余买入已停止,今日仓位可能不满,请回终端核对。",
                level="critical", call=True)


def _new_buy_execution_gate() -> tuple[bool, str]:
    """只读预检新增BUY总门，供播报和09:30降级路径共用。

    非实盘/未接券商场景继续保留模拟计划；真正启用QMT实盘时必须经过与最终
    下单完全相同的LiveOrderGateway门禁。该函数不连接QMT、不查账户、不下单。
    配置检查不通过而禁止开新仓时（src/config_check），这里先说明原因（统一执行通道也会拒绝BUY）。
    """

    blocked = new_entry_block_reason()
    if blocked:
        return False, "配置检查不通过，禁止开新仓：%s" % blocked
    try:
        config = load_json_config(PROJECT_ROOT / "config" / "config.json")
        if not (
            str(config.get("trade_mode", "")).lower() == "live"
            and bool(config.get("broker_adapter_enabled"))
            and bool(config.get("qmt_enabled"))
        ):
            return True, ""
        from src.live_order_gateway import LiveOrderGateway

        confirm = str(
            config.get("live_trade", {}).get(
                "real_order_confirm_text", "A_SYSTEM_REAL_ORDER_CONFIRMED"
            )
        )
        LiveOrderGateway(
            PROJECT_ROOT / "config" / "config.json"
        ).assert_real_order_allowed(confirm, side="BUY")
        return True, ""
    except Exception as exc:
        return False, str(exc)


def _notify_new_buy_gate_block(stage: str, reason: str) -> None:
    message = (
        f"{stage}发现正式候选，但新增BUY安全门禁未通过：{reason}。"
        "系统按fail-closed保持空仓，不会转POV、不会切换其他策略腿，也不建议手动追买；"
        "请先完成并冻结当前组合的严格样本外/逐折发布认证。"
    )
    logger().error("⛔ %s", message)
    _notify(
        "buy_result",
        "⛔ 候选存在但新增BUY被安全门禁阻断",
        message,
        level="critical",
    )


def _premarket_buy_price(
    quote: Any,
    ts_code: str = "",
    name: str = "",
    signal_date: str = "",
) -> tuple[float, str]:
    ask_prices = getattr(quote, "ask_prices", None) if quote else None
    upper_limit = float(getattr(quote, "upper_limit", 0.0) or 0.0) if quote else 0.0
    if upper_limit > 0:
        return _round_stock_price(upper_limit), "涨停价"
    estimated_limit = _estimate_limit_up_price(quote, ts_code, name)
    if estimated_limit > 0:
        return estimated_limit, "估算涨停价（QMT未返回涨停价）"
    local_close, source = _find_local_prev_close(ts_code, signal_date)
    if local_close > 0:
        local_limit = _round_stock_price(local_close * (1 + _limit_up_pct_for_stock(ts_code, name)))
        return local_limit, f"本地收盘价估算涨停价（{source}）"

    # 最后兜底：如果完全拿不到涨停价/昨收价依据，但QMT仍有盘口或最新价，
    # 按“当前可见价格 × 1.099”挂单，尽量贴近10cm涨停，避免再次挂成卖一低价。
    fallback_base = 0.0
    fallback_source = ""
    if quote and getattr(quote, "last_price", 0) > 0:
        fallback_base = float(quote.last_price)
        fallback_source = "最新价"
    elif ask_prices and len(ask_prices) >= 1 and ask_prices[0] > 0:
        fallback_base = float(ask_prices[0])
        fallback_source = "卖1"
    elif ask_prices and len(ask_prices) >= 5 and ask_prices[4] > 0:
        fallback_base = float(ask_prices[4])
        fallback_source = "卖5"
    if fallback_base > 0:
        return _round_stock_price(fallback_base * 1.099), f"{fallback_source}×1.099兜底价（涨停价/昨收价不可用）"

    return 0.0, "无可用价格"


def _record_premarket_buy_fill(s: dict[str, Any], fill: Any, fallback_price: float) -> None:
    today_str = today_beijing().strftime("%Y%m%d")
    fill_price = fill.avg_price if getattr(fill, "avg_price", 0) > 0 else fallback_price
    _record_live_buy(
        recovery_context="盘前买入监控",
        order_id=str(s.get("order_id", "")),
        ts_code=str(s.get("ts_code", "")),
        name=str(s.get("name", "")),
        signal_date=str(s.get("signal_date", "")),
        buy_date=today_str,
        shares=int(fill.filled_qty),
        buy_price=float(fill_price),
        strategy_leg=str(s.get("strategy_leg", "")),
        exit_n_days=int(s.get("exit_n", 2)),
        traded_at=getattr(fill, "traded_at", ""),
        execution_channel="集合竞价买入",
        planned_order_qty=int(s.get("qty", 0) or 0),
        benchmark_open=0.0,
        planned_exit_date_override=str(s.get("planned_exit_date", "") or ""),
        strategy_branch_id=str(s.get("strategy_branch_id", "")),
        condition_profile_ids=str(s.get("condition_profile_ids", "")),
        exit_rule=str(s.get("exit_rule", "")),
    )
    amount = int(fill.filled_qty) * float(fill_price)
    logger().info("✅ [盘前买入监控] 持仓信息：策略=%s %s %s 持仓%d股 成本%.2f 市值%s",
                  s.get("strategy_leg", ""), s.get("ts_code", ""), s.get("name", ""),
                  int(fill.filled_qty), fill_price, _fmt_wan(amount))
    _notify("buy_result", "✅ 盘前持仓信息",
            f"策略={s.get('strategy_leg', '')} {s.get('ts_code', '')} {s.get('name', '')} "
            f"持仓{int(fill.filled_qty)}股 成本{fill_price:.2f} 市值{_fmt_wan(amount)}")


def _resubmit_premarket_buy(s: dict[str, Any], broker_cfg: dict, config: dict) -> dict[str, Any] | None:
    """竞价截止前发现预挂单被撤/废单后，按原竞价数量上限和最新资金复核限价。"""
    from src.broker_adapter import OrderRequest

    ts_code = str(s.get("ts_code", ""))
    name_s = str(s.get("name", ""))
    if str(s.get("strategy_leg", "")).strip().upper() in _EXIT_ONLY_LEGS:
        logger().warning("策略已退役，%s 仅核对旧委托，不补挂。", ts_code)
        return None
    planned_qty = int(s.get("qty", 0))
    live_cfg = config.get("live_trade", {})
    retry_count = int(s.get("retry_count", 0))
    max_retry = int(live_cfg.get("premarket_resubmit_max_count", 3))
    if retry_count >= max_retry:
        logger().warning("盘前买入监控：%s %s 已补挂%d次仍失败，停止集合竞价补挂，等待09:30流程。",
                         ts_code, name_s, retry_count)
        return None
    if not ts_code or planned_qty <= 0:
        return None

    with _qmt_lock:
        adapter = _qmt_get(broker_cfg)
        account = adapter.query_account()
        positions_live = adapter.query_positions()
        account = guard_sizing_equity(account, positions_live, today_beijing().strftime("%Y%m%d"))
        quote = adapter.get_full_tick([ts_code]).get(ts_code)

    if _broker_has_preexisting_strategy_position(positions_live):
        logger().warning("🚫 [盘前买入补挂] 券商仍有本系统旧策略仓，取消本次补挂。")
        return None

    price, price_label = _premarket_buy_price(quote, ts_code, name_s, str(s.get("signal_date", "")))
    if price <= 0:
        logger().warning("盘前买入监控：%s %s 无法获取补挂价格，等待下一轮。", ts_code, name_s)
        return None

    available_cash = float(getattr(account, "available_cash", 0.0) or 0.0)
    total_asset = float(getattr(account, "total_asset", 0.0) or available_cash)
    cash_buffer = float(live_cfg.get("cash_buffer_amount", 1000))
    max_single = _effective_single_order_cap(live_cfg)
    max_position_pct = min(float(live_cfg.get("max_position_pct", ACE_FULL_HARD_CAP_PCT)), ACE_FULL_HARD_CAP_PCT)
    stored_hard_cap = float(s.get("entry_hard_cap_amount", 0.0) or 0.0)
    hard_cap = min(
        cap for cap in (stored_hard_cap, total_asset * max_position_pct) if cap > 0
    ) if (stored_hard_cap > 0 or total_asset > 0) else 0.0
    today_str = today_beijing().strftime("%Y%m%d")
    try:
        order_cap = _checked_ac_order_cap(s, today_str, config, s.get("al_allocation") or {},
                                     to_float(s.get("entry_equity_snapshot")), to_float(s.get("entry_target_amount")),
                                     stored_hard_cap, to_float(getattr(account, "total_asset", 0.0)))
        if order_cap is not None:
            if _limited_ac_committed_cost(s, positions_live, _confirmed_entry_actual_amount(s, positions_live)) > 0:
                logger().warning("限仓已有同票成交，停止竞价补挂，交由 POV 对账。")
                return None
            hard_cap = min(hard_cap, order_cap)
    except AllocationError as exc:
        logger().error("限仓竞价补挂已拦截：%s", exc)
        return None
    usable = min(
        available_cash - cash_buffer,
        hard_cap,
        max_single,
    )
    # 原委托已通过容量检查，重试只允许缩量。现金变化时重新核价，不能恢复成固定涨停价定量。
    ceiling = price
    price, _, qty, _, _ = _ac_auction_order(
        upper_limit=ceiling, pre_close=to_float(getattr(quote, "pre_close", 0.0)),
        target_qty=planned_qty, auction_cash=usable, reference_price=0.0,
        signal_day_amount=0.0, live_cfg=live_cfg, pov_enabled=False,
    )
    if price < ceiling:
        price_label = "竞价限价"
    if qty <= 0:
        logger().warning("盘前买入监控：%s 可用资金%.0f元不足以补挂（价格%.2f）。", ts_code, available_cash, price)
        return None

    logger().warning("⏳ [盘前买入补挂] %s %s  %d股  %s=%.2f元", ts_code, name_s, qty, price_label, price)
    request = OrderRequest(
        ts_code=ts_code,
        broker_code=ts_code,
        side="BUY",
        quantity=qty,
        price_type="FIXED_PRICE",
        price=price,
        strategy_name="A_SYSTEM_ABC",
        remark=f"盘前买入补挂-{price_label}-{today_str}",
        strategy_leg=str(s.get("strategy_leg", "")).upper(),
        business_date=today_str,
        signal_date=str(s.get("signal_date", "")),
        planned_exit_date=str(s.get("planned_exit_date", "")),
        purpose="OPEN",
        source_key=(
            f"PREMARKET_RETRY|{today_str}|{s.get('strategy_leg', '')}|"
            f"{ts_code}|{retry_count + 1}"
        ),
        submit_deadline="09:24:50",
        metadata={"execution_channel": "盘前买入补挂", "name": name_s},
    )
    if st_open_forbidden(ts_code, s.get("name", "")):
        logger().error("⛔ [ST禁买] %s %s 命中ST/风险警示铁律，拦截盘前买入补挂。", ts_code, s.get("name", ""))
        _notify("buy_result", "⛔ ST股禁买拦截",
                f"{ts_code} {s.get('name','')} 为ST/风险警示股，全局铁律禁止开仓，已拦截补挂买入。",
                level="timeSensitive")
        return None
    with _qmt_lock:
        adapter = _qmt_get(broker_cfg)
        result = adapter.place_order(request)
    if not result.accepted:
        logger().error("❌ [盘前买入补挂] %s %s 提交失败：%s", ts_code, name_s, result.message)
        return None

    new_order = dict(s)
    new_order.update({
        "order_id": str(result.order_id or f"premarket-retry-{today_str}-{ts_code}"),
        "qty": qty,
        "ref_price": price,
        "retry_count": retry_count + 1,
        "last_retry_at": now_beijing().strftime("%H:%M:%S"),
    })
    logger().info("✅ [盘前买入补挂] %s %s %d股 @%.2f 委托已受理（继续等待09:30确认）",
                  ts_code, name_s, qty, price)
    return new_order


def _premarket_buy_monitor_loop() -> None:
    """监控09:20预挂买单；若券商撤单/废单，在竞价截止前复核限价补挂。"""
    config = load_json_config(PROJECT_ROOT / "config" / "config.json")
    broker_cfg = config.get("broker", {})
    cutoff = datetime.time(14, 55)
    poll_seconds = 15
    logger().info("盘前买入监控已启动：09:20-14:56 每%d秒检查一次成交/撤单/废单。", poll_seconds)
    while now_beijing().time() < cutoff:
        pending = load_pending_buys()
        if not pending:
            return
        for s in pending:
            order_id = str(s.get("order_id", ""))
            if not order_id:
                continue
            try:
                with _qmt_lock:
                    adapter = _qmt_get(broker_cfg)
                    fill = adapter.get_order_fill(order_id)
                if int(getattr(fill, "filled_qty", 0) or 0) > 0 and (
                    getattr(fill, "is_terminal", False) or getattr(fill, "is_filled", False)
                ):
                    _record_premarket_buy_fill(s, fill, float(s.get("ref_price", 0.0) or 0.0))
                    _replace_pending_buy_order(order_id, None)
                    continue
                if getattr(fill, "is_terminal", False):
                    if str(s.get("strategy_leg", "")).strip().upper() in _EXIT_ONLY_LEGS:
                        logger().info("已退役策略委托 %s 终态未成交，不再补挂。", order_id)
                        _replace_pending_buy_order(order_id, None)
                        continue
                    if now_beijing().time() >= datetime.time(9, 24, 50):
                        logger().warning(
                            "[盘前买入监控] %s %s 原委托%s终态未成交，移交实际金额POV。",
                            s.get("ts_code", ""), s.get("name", ""), order_id,
                        )
                        _replace_pending_buy_order(order_id, None)
                        continue
                    logger().warning(
                        "⚠️ [盘前买入监控] %s %s 原委托%s已终态未成交（状态=%s），准备补挂。",
                        s.get("ts_code", ""), s.get("name", ""), order_id, getattr(fill, "status_text", ""),
                    )
                    new_order = _resubmit_premarket_buy(s, broker_cfg, config)
                    if new_order is not None:
                        _replace_pending_buy_order(order_id, new_order)
            except Exception as e:
                logger().warning("盘前买入监控异常 order_id=%s：%s", order_id, e)
        time.sleep(poll_seconds)
    logger().info("盘前买入监控结束：已到14:56撤单窗口。")


def _start_premarket_buy_monitor() -> None:
    global _premarket_buy_monitor_thread
    if _premarket_buy_monitor_thread is not None and _premarket_buy_monitor_thread.is_alive():
        return
    if now_beijing().time() >= datetime.time(14, 55):
        return
    _premarket_buy_monitor_thread = threading.Thread(
        target=_premarket_buy_monitor_loop,
        daemon=True,
        name="premarket-buy-monitor",
    )
    _premarket_buy_monitor_thread.start()


def confirm_pending_premarket_buys(confirm_source: str = "09:30") -> None:
    """确认09:20盘前买单成交。

    09:30后必须撤销仍在排队的竞价残单并确认终态，再把真实成交额交给POV。
    若残单终态仍无法确认就继续保留pending，POV会fail-closed跳过，避免两路
    买单叠加后突破本次硬顶。
    """
    pending = load_pending_buys()
    if not pending:
        return

    logger().info("===== 确认盘前买单成交（%s）共%d笔 =====", confirm_source, len(pending))
    config = load_json_config(PROJECT_ROOT / "config" / "config.json")
    broker_cfg = config.get("broker", {})
    today_str = today_beijing().strftime("%Y%m%d")
    handoff_to_pov = (
        confirm_source != "09:26" or now_beijing().time() >= datetime.time(9, 30)
    )

    for s in pending:
        try:
            order_id = str(s.get("order_id", ""))
            ts_code = str(s.get("ts_code", ""))
            qty = int(s.get("qty", 0))
            ref_price = float(s.get("ref_price", 0.0))
            fill = _confirm_fill(
                broker_cfg,
                order_id,
                qty,
                f"盘前买入确认-{confirm_source}",
                timeout_sec=8,
                poll_sec=2,
            )
            if fill.filled_qty < qty and not fill.is_terminal:
                if not handoff_to_pov:
                    logger().info(
                        "[盘前买入确认] %s 09:26成交%d/%d股，原单仍有效；保留至09:30再撤残单并移交POV。",
                        ts_code, fill.filled_qty, qty,
                    )
                    continue
                logger().warning(
                    "[盘前买入确认] %s %s成交%d/%d股但原单未终态，先撤残单再移交POV。",
                    ts_code, confirm_source, fill.filled_qty, qty,
                )
                _try_cancel_order(broker_cfg, order_id, ts_code)
                fill = _confirm_fill(
                    broker_cfg,
                    order_id,
                    qty,
                    f"盘前买入撤单终态确认-{confirm_source}",
                    timeout_sec=20,
                    poll_sec=3,
                )
                if not fill.is_terminal:
                    logger().error(
                        "❌ [盘前买入确认] %s 残单终态仍不明确，保留pending并禁止POV叠加。",
                        ts_code,
                    )
                    _notify(
                        "buy_result", "⚠️ 竞价残单终态未确认",
                        f"{ts_code} {s.get('name','')} 竞价残单撤单后仍未确认终态。"
                        "系统已暂停该票POV补仓，避免累计委托突破本次硬顶，请核对QMT委托。",
                        level="timeSensitive",
                    )
                    continue
            fill_price = fill.avg_price if fill.avg_price > 0 else ref_price
            if fill.filled_qty > 0:
                _record_live_buy(
                    recovery_context=f"盘前买入确认-{confirm_source}",
                    order_id=order_id,
                    ts_code=ts_code,
                    name=str(s.get("name", "")),
                    signal_date=str(s.get("signal_date", "")),
                    buy_date=today_str,
                    shares=fill.filled_qty,
                    buy_price=fill_price,
                    strategy_leg=str(s.get("strategy_leg", "")),
                    exit_n_days=int(s.get("exit_n", 2)),
                    traded_at=getattr(fill, "traded_at", ""),
                    execution_channel="集合竞价买入",
                    planned_order_qty=qty,
                    benchmark_open=0.0,
                    planned_exit_date_override=str(
                        s.get("planned_exit_date", "") or ""
                    ),
                    strategy_branch_id=str(s.get("strategy_branch_id", "")),
                    condition_profile_ids=str(
                        s.get("condition_profile_ids", "")
                    ),
                    exit_rule=str(s.get("exit_rule", "")),
                )
                name_s = str(s.get("name", ""))
                amount = fill.filled_qty * fill_price
                if fill.filled_qty < qty:
                    planned_price = float(s.get("ref_price", fill_price) or fill_price)
                    planned_amount = qty * planned_price
                    unfilled_amount = max(planned_amount - amount, 0.0)
                    logger().warning("⚠️ [盘前买入确认] %s 部分成交 %d/%d股 @%.2f，残单已确认终态。",
                                     ts_code, fill.filled_qty, qty, fill_price)
                    _notify("buy_result", "⚠️ 盘前开仓部分成交",
                            f"策略={s.get('strategy_leg', '')} {ts_code} {name_s} 成交{fill.filled_qty}/{qty}股 "
                            f"@{fill_price:.2f}。总委托金额{_fmt_wan(planned_amount)}，"
                            f"已成交金额{_fmt_wan(amount)}，未成交金额{_fmt_wan(unfilled_amount)}")
                else:
                    strategy_leg_s = str(s.get("strategy_leg", ""))
                    logger().info("✅ [盘前买入确认] 持仓信息：策略=%s %s %s 持仓%d股 成本%.2f 市值%s",
                                  strategy_leg_s, ts_code, name_s, fill.filled_qty,
                                  fill_price, _fmt_wan(amount))
                    _notify("buy_result", "✅ 盘前持仓信息",
                            f"策略={strategy_leg_s} {ts_code} {name_s} "
                            f"持仓{fill.filled_qty}股 成本{fill_price:.2f} 市值{_fmt_wan(amount)}")
            else:
                if fill.is_terminal and str(s.get("strategy_leg", "")).strip().upper() in _EXIT_ONLY_LEGS:
                    logger().info("已退役策略委托 %s 终态未成交，清除记录，不补买。", order_id)
                elif not fill.is_terminal:
                    logger().warning(
                        "⚠️ [盘前买入确认] %s %s暂未成交（状态=%s），撤单终态不明确，禁止POV并继续监控。",
                        ts_code, confirm_source, fill.status_text,
                    )
                else:
                    logger().warning(
                        "[盘前买入确认] %s %s未成交且已终态（状态=%s），清除pending并移交实际金额POV。",
                        ts_code, confirm_source, fill.status_text,
                    )
            if fill.is_terminal:
                _replace_pending_buy_order(order_id, None)
        except Exception as e:
            logger().error("❌ [盘前买入确认] %s 异常：%s —— 请手动核对！", s.get("ts_code"), e)
            _notify("buy_result", "❌ 盘前开仓确认异常",
                    f"{s.get('ts_code','')} 盘前买单成交确认出现异常，请回终端核对持仓。",
                    level="critical", call=True)

    if load_pending_buys():
        _start_premarket_buy_monitor()
    logger().info("===== 盘前买单成交确认完成 =====")


def handle_combined_order_preview(
    planned_orders_path: Path | None,
    reason: str,
    *,
    allowed_sides: set[str] | None = None,
    allow_t2_close_sell_now: bool = False,
) -> bool:
    # 组合计划单预览 —— 次优先级，出错只记录
    try:
        import pandas as pd
        if planned_orders_path is None or not planned_orders_path.exists():
            logger().info("无组合 planned_orders，跳过：%s", reason)
            return False

        try:
            orders = pd.read_csv(planned_orders_path)
        except pd.errors.EmptyDataError:
            logger().info("组合 planned_orders 文件为空，跳过：%s", reason)
            return False
        if "side" not in orders.columns:
            logger().info("组合 planned_orders 无 side 列，跳过：%s", reason)
            return False

        orders = _exclude_retired_buy_orders(orders)
        executable_orders = orders[orders["side"].astype(str).str.upper().isin({"BUY", "SELL"})]
        if executable_orders.empty:
            logger().info("组合计划单无买卖计划，跳过：%s", reason)
            return False

        config = load_json_config(PROJECT_ROOT / "config" / "config.json")
        qmt_enabled = bool(config.get("broker_adapter_enabled")) and bool(config.get("qmt_enabled"))
        today_str = today_beijing().strftime("%Y%m%d")

        logger().info("发现组合计划 %d 条：%s", len(executable_orders), reason)

        if qmt_enabled:
            confirm = config.get("live_trade", {}).get(
                "real_order_confirm_text", "A_SYSTEM_REAL_ORDER_CONFIRMED")
            buy_rows = executable_orders[executable_orders["side"].astype(str).str.upper() == "BUY"]
            for _, row in buy_rows.iterrows():
                code = str(row.get("ts_code", ""))
                name_s = str(row.get("name", ""))
                qty = int(row.get("round_lot_shares", 0))
                ref_price = float(row.get("reference_price", 0.0))
                amount = qty * ref_price
                logger().warning("⏳ [准备开仓] %s %s  %d股  参考价%.2f元  预估金额%.0f元",
                                 code, name_s, qty, ref_price, amount)
            execution_tag = "平仓" if allowed_sides == {"SELL"} else "开仓"
            return _execute_orders_inprocess(
                planned_orders_path,
                confirm,
                execution_tag,
                allowed_sides=allowed_sides,
                allow_t2_close_sell_now=allow_t2_close_sell_now,
            )
        else:
            recorded_any = False
            buy_orders = executable_orders[executable_orders["side"].astype(str).str.upper() == "BUY"]
            for _, row in buy_orders.iterrows():
                try:
                    raw_exit_n = row.get("exit_n_days", None)
                    exit_n = int(float(raw_exit_n)) if raw_exit_n is not None and str(raw_exit_n) not in {"", "nan"} else 2
                    record_buy(
                        order_id=str(row.get("paper_order_id",
                                             f"paper-{today_str}-{row.get('ts_code', '')}")),
                        ts_code=str(row.get("ts_code", "")),
                        name=str(row.get("name", "")),
                        signal_date=str(row.get("signal_date", "")),
                        buy_date=today_str,
                        shares=int(row.get("round_lot_shares", 0)),
                        buy_price=float(row.get("reference_price", 0.0)),
                        strategy_leg=str(row.get("strategy_leg", "")),
                        exit_n_days=exit_n,
                        planned_exit_date_override=str(
                            row.get("planned_exit_date", "")
                        ).split(".")[0],
                        strategy_branch_id=str(
                            row.get("matched_strategy_branch_ids", "")
                        ),
                        condition_profile_ids=str(
                            row.get("matched_condition_profile_ids", "")
                        ),
                        exit_rule=str(row.get("exit_rule", "")),
                    )
                    recorded_any = True
                except Exception as e:
                    logger().error("记录持仓异常：%s", e)
            return recorded_any

    except Exception as e:
        logger().error("买入信号处理异常：%s", e)
        return False
