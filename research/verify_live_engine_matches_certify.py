#!/usr/bin/env python3
"""核对A>C>E生产计划选择与方案甲认证口径一致。

本脚本不连接券商、不生成文件、不提交委托。它从当前正式严格候选重建每个
action_date的A/C/E计划，把同日候选交给CombinedLiveEngine，再验证：

1. A优先C、C优先E；
2. 只生成唯一静态BUY；
3. 无候选日不买入，并比对方案甲原有证书的计划签名、停手日和净值指标。

这里仅执行只读核对，不连接券商、不落地计划、不提交委托。
"""
from __future__ import annotations

from pathlib import Path
import sys
from typing import Any

import pandas as pd


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from research import certify_plan_jia_release as certifier  # noqa: E402
from research import validate_other_live_strategies_strict as strict  # noqa: E402
from research.acde_monthly_research import (  # noqa: E402
    _build_plans,
    plan_signature,
    _variant_sets,
    load_monthly_config,
    monthly_paths,
)
from src.acde_rolling_framework import build_monthly_research_window  # noqa: E402
from src.combined_live_engine import CombinedLiveEngine  # noqa: E402
from src.utils.config import load_json_config  # noqa: E402


EXPECTED_PRIORITY = ("A", "C", "E")


def make_engine() -> CombinedLiveEngine:
    """创建只读计划引擎；所有外部状态都由逐日测试数据显式注入。"""

    engine = object.__new__(CombinedLiveEngine)
    engine.project_root = PROJECT_ROOT
    engine.config = {
        "trade_mode": "backtest",
        "position": {"initial_cash": 500_000},
        "live_trade": {"max_single_order_amount": 0},
        "active_strategy_profile": {"mode": 1, "mode_name": "A_C_E"},
    }
    engine.load_positions = lambda: []
    engine.active_strategy_mode = lambda: 1
    engine.active_strategy_name = lambda: "A_C_E"
    engine.is_b_strategy_removed = lambda: True
    engine.load_today_e_signal = lambda _today: None
    engine.compute_e_preview = lambda _today: {
        "has_candidate": False,
        "has_scored_data": True,
        "neutral_segs": [],
    }
    return engine


def ac_order(row: dict[str, Any], action_date: str) -> dict[str, Any]:
    return {
        "paper_order_id": f"VERIFY-{row['strategy_leg']}-{action_date}-{row['ts_code']}",
        "signal_date": str(row.get("signal_date", "")),
        "strategy_leg": str(row["strategy_leg"]),
        "planned_order_date": action_date,
        "side": "BUY",
        "ts_code": str(row["ts_code"]),
        "name": str(row.get("name", "")),
        "reference_price": 10.0,
        "round_lot_shares": 10_000,
        "estimated_shares": 10_000,
        "planned_position_pct": 0.825,
    }


def e_signal(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "signal_date": str(row.get("signal_date", "")),
        "ts_code": str(row["ts_code"]),
        "name": str(row.get("name", "")),
        "limit_close": 10.0,
        "exit_offset": int(row.get("hold_offset", 2) or 2),
    }


def verify_daily_plan_selection(
    legs: dict[str, pd.DataFrame],
    *,
    research_action_dates: list[str],
) -> dict[str, int]:
    maps = {
        leg: strict.action_candidate_map(legs[leg], leg)
        for leg in EXPECTED_PRIORITY
    }
    candidate_action_dates = {
        date for mapping in maps.values() for date in mapping
    }
    # 同时核对无候选日和窗口末日信号在下一交易日生成的买单。
    action_dates = sorted(set(research_action_dates) | candidate_action_dates)
    checked = {"action_dates": 0, "static_buy_dates": 0, "no_candidate_dates": 0}
    engine = make_engine()

    for action_date in action_dates:
        ac_rows = [
            ac_order(maps[leg][action_date], action_date)
            for leg in ("A", "C")
            if action_date in maps[leg]
        ]
        ac_frame = pd.DataFrame(ac_rows)
        engine.load_latest_abc_orders = lambda frame=ac_frame: (
            PROJECT_ROOT / "reports" / "verification" / "synthetic_ac_orders.csv",
            frame.copy(),
        )
        e_payload = (
            e_signal(maps["E"][action_date])
            if action_date in maps["E"]
            else None
        )
        engine.load_yesterday_e_signal = lambda _today, payload=e_payload: payload

        _state, _decisions, orders = engine.build_mode1_plan(action_date)
        buys = (
            orders[orders["side"].astype(str).str.upper().eq("BUY")].copy()
            if not orders.empty and "side" in orders
            else pd.DataFrame()
        )
        expected_leg = next(
            (leg for leg in ("A", "C", "E") if action_date in maps[leg]),
            "",
        )
        if expected_leg:
            if len(buys) != 1:
                raise RuntimeError(
                    f"{action_date}预期{expected_leg}唯一BUY，生产计划却有{len(buys)}行"
                )
            actual_leg = str(buys.iloc[0].get("strategy_leg", "")).upper()
            actual_code = str(buys.iloc[0].get("ts_code", ""))
            expected_code = str(maps[expected_leg][action_date]["ts_code"])
            if (actual_leg, actual_code) != (expected_leg, expected_code):
                raise RuntimeError(
                    f"{action_date}计划选择不一致：生产={actual_leg}/{actual_code}，"
                    f"认证={expected_leg}/{expected_code}"
                )
            checked["static_buy_dates"] += 1
        else:
            if not buys.empty:
                raise RuntimeError(f"{action_date}无静态候选却生成了BUY计划")
            checked["no_candidate_dates"] += 1
        checked["action_dates"] += 1
    return checked


def main() -> int:
    config = load_json_config(PROJECT_ROOT / "config" / "config.json")
    actual_priority = tuple(
        config.get("portfolio_certification", {}).get("strategy_priority_order", [])
    )
    if actual_priority != EXPECTED_PRIORITY:
        raise RuntimeError(
            f"配置腿序漂移：actual={actual_priority} expected={EXPECTED_PRIORITY}"
        )

    monthly = load_monthly_config(
        PROJECT_ROOT / "config" / "acde_rolling_optimization.json"
    )
    window = build_monthly_research_window(certifier.CUTOFF)
    paths = monthly_paths(monthly, certifier.CUTOFF)
    context = certifier.formal_context(monthly, paths, window)
    baselines, _candidates = _variant_sets()
    legs = _build_plans(baselines, context=context, cutoff=certifier.CUTOFF)
    # 只读测量，避免写入新证书或覆盖历史报告。
    measured = certifier.run(measure_only=True)
    metrics = measured["gated_combo_metrics"]
    if (not certifier.EXPECTED_GATED_COMBO
            or not certifier.close_enough(metrics, certifier.EXPECTED_GATED_COMBO)
            or measured["stop_days_in_window"] != certifier.EXPECTED_STOP_DAYS_IN_WINDOW):
        raise RuntimeError("方案甲收益、分腿或停手日偏离已锁定基线")
    actual_counts = metrics["leg_counts"]
    signatures = {leg: plan_signature(legs[leg]) for leg in EXPECTED_PRIORITY}
    if signatures != measured["plan_signatures"]:
        raise RuntimeError("逐日计划与方案甲认证计划签名不一致")

    checked = verify_daily_plan_selection(
        legs,
        research_action_dates=list(context["action_dates"]),
    )
    print("A>C>E生产计划与方案甲认证核对通过")
    print(
        f"{int(metrics['trade_count'])}笔 | {float(metrics['equity_multiple']):.12f}倍 | "
        f"回撤{float(metrics['max_drawdown']):.4%} | 分腿{actual_counts}"
    )
    print(
        f"逐日计划核对：{checked['action_dates']}个真实开仓日，"
        f"静态唯一BUY={checked['static_buy_dates']}日，无候选且无买单={checked['no_candidate_dates']}日"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
