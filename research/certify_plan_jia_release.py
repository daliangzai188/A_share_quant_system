#!/usr/bin/env python3
"""分别认证方案甲 v1 历史回放和现行 ACE 三笔确认判定。

方案甲 = 当前A>C>E + 三处改动（2026-09-19用户批准）：
1. A主池封单比例加0.1%-0.3%档（等价研究变体A_FD_LOWER_ADJACENT）；
2. E每日第一名处于全市场涨停不超过30只时空仓（等价E_RISK_EXCLUDE_LIMIT_UP_LT30）；
3. 组合层停手：影子净值（正式A/C/E、不含D、不停手）滞后6个交易日低于其60日均线时，
   A/C/E在该历史基准中当天不开新仓（唯一定义见src/equity_curve_stop.py）。


现行判定单独使用含修复过滤的 E 影子账。验证全历史每日收盘可见数据、
批量判定与独立现金账本算法一致。v1 收益仍只属于历史基准。
任一检查失败即抛错，不写PASS证书。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from typing import Any, Mapping

import numpy as np
import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.acde_plan import build_variant_plan  # noqa: E402
from research.acde_monthly_research import (  # noqa: E402
    _context,
    _execution_kwargs,
    _variant_sets,
    load_monthly_config,
    monthly_paths,
)
from src.acde_rolling_candidates import StaticOutcomeCache, plan_signature  # noqa: E402
from src.acde_rolling_framework import (  # noqa: E402
    FIXED_PRIORITY,
    action_metrics,
    build_monthly_research_window,
    replay_action_date_cash_portfolio,
)
from src import equity_curve_stop as stop_rule  # noqa: E402
from src.equity_curve_stop import (  # noqa: E402
    allowed_action_dates,
    build_shadow_replay,
    decision_for_next_action_date,
    filter_plans_to_allowed_dates,
    load_settings,
)
from research.live_certification import (  # noqa: E402
    certification_config_sha256,
    certification_file_sha256,
    certification_files_sha256,
)
from src.utils.config import load_json_config  # noqa: E402
from src.portfolio_ace_m import (  # noqa: E402
    FRAMEWORK_ACE_M_L,
    GATE_FULL,
    GATE_REDUCED,
    L_SELF_STOP_TARGET_PCT,
    ace_limits,
    l_target_pct,
    loss_streak_multiplier,
    portfolio_framework,
)


CUTOFF = "20260831"
SCENARIO = "acde_plan_jia_stop_gate_20260919"
RELEASE_ID = "ACDE_PLAN_JIA_STOP_GATE_20260919"
A_RELEASE_ID = "A_FD_0_1PCT_EXTENSION_20260919_JIA"
E_RELEASE_ID = "E_WEAK_MARKET_LT30_NO_TRADE_20260919_JIA"
OUTPUT_ROOT = ROOT / "reports/current_portfolio_alignment/acde_plan_jia_20260919"
LIVE_CERTIFICATION_PATH = ROOT / "reports/current_portfolio_alignment/return_first_live_certification.json"
LIVE_REPORT_PATH = ROOT / "reports/current_portfolio_alignment/return_first_portfolio_report.md"
TOLERANCE = 1e-9

# 第一次运行（--measure-only）得到的数字锁定于此；之后每次认证必须逐位复现。
EXPECTED_GATED_COMBO: dict[str, Any] | None = {
    "trade_count": 179,
    "win_rate": 0.7094972067039106,
    "avg_account_return": 0.05207858790989536,
    "median_account_return": 0.03132265631336639,
    "equity_multiple": 4369.036737559196,
    "max_drawdown": -0.20953309682221255,
    "max_profit": 0.47625292237585115,
    "max_loss": -0.17603419610450732,
    "profit_loss_ratio": 2.177308937224374,
    "max_consecutive_losses": 4,
    "leg_counts": {
        "A": 92,
        "C": 62,
        "E": 25
    }
}
EXPECTED_STOP_DAYS_IN_WINDOW: int | None = 7

# 现行版单独锁定全部判定（含预热和窗口之前的停手、恢复），不得替换上述历史锚点。
EXPECTED_CURRENT_GATE = {
    "method_id": "shadow_nav_lag6_ma60_closed3_v2",
    "confirmation_trades": 3,
    "history_days": 1858,
    # 2026-12-16 低于 1 元取消候选：影子账去掉 2023-05-29 C 000656（收盘 0.95 元），347→346；逐日判定指纹不变。
    "executed_trades": 346,
    "stop_days": 397,
    "stop_days_in_window": 0,
    "daily_decisions_sha256": "d1db37b2fb53b496fbafee76bc0bb04afb36f9df8f321a48acf8eef94450fa72",
}

CONFIG_FILES = [
    "config/acde_rolling_optimization.json",
    "config/config.json",
    "config/research/research.json",
    "config/strategy_config.json",
    "config/strategy_e_r1_scenarios.json",
]
# 认证覆盖的代码（2026-11-15 起自动列出）：认证脚本本身和实盘交易入口（守护进程及它按名字调起的收盘流水线脚本、
# QMT里的交易引擎）按导入关系能走到的全部模块，加上这些模块所在包的 __init__.py。以前是手写清单，重构拆出的
# 新模块（ac_rules、acde_plan、e_signal_inputs、portfolio_ace_m 等）没有进清单，改了它们证书也发现不了。
# tests/test_certification_scope.py 核对证书里的清单和校验码与当前代码一致：代码一改就要重新认证。
CODE_ROOTS = ("research.certify_plan_jia_release", "scripts.trading_daemon", "qmt_inner.engine", "qmt_inner.protocol")
# 证书不覆盖的内容（如实写进证书，不能把这张PASS当成ACE+M的完整上线认证）
NOT_COVERED = [
    "策略M（规则、候选、预挂与补单执行）",
    "ACE+M+L完整组合回放（M新排序、L选股和执行、组合资金、连亏降仓及三级警报）。另验现行三笔判定和A/L双计划目标比例，不认证组合收益",
    "停手期ACE按20%目标仓位照常开仓（2026-11-12起的现行口径；本认证按方案甲v1停手日不开新仓回放）",
    "ACE+M资金分配（M只用闲置资金、合计不超过99.5%、单票硬顶）",
    "独立样本外（2023-09~2026-08是同窗研究）",
    "资金容量与真实成交（滑点、排队、部分成交）",
    "盘中止盈（实盘计划卖出日09:20挂涨停价−0.01卖单，摸到就成交；本认证和影子账按计划卖出日收盘卖，没算止盈）",
]


def certified_code_files(root: Path = ROOT) -> list[str]:
    """配置文件 + CODE_ROOTS 按导入关系能走到的全部模块及其包的 __init__.py（相对路径，排好序）。"""
    from tests.golden.project_metrics import closure, import_edges, module_files

    files = module_files(root)
    paths = {files[name].relative_to(root) for name in closure(import_edges(files), CODE_ROOTS)}
    for path in list(paths):
        for parent in path.parents:
            if (root / parent / "__init__.py").exists() and parent != Path("."):
                paths.add(parent / "__init__.py")
    return CONFIG_FILES + sorted(path.as_posix() for path in paths)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="认证方案甲正式规则、停手门禁与回测逐笔对齐")
    parser.add_argument(
        "--measure-only",
        action="store_true",
        help="只计算并打印指标用于首次锁定，不写任何证书或发布目录",
    )
    return parser.parse_args()


def write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def close_enough(actual: Any, expected: Any) -> bool:
    if isinstance(expected, Mapping):
        return isinstance(actual, Mapping) and all(close_enough(actual.get(k), v) for k, v in expected.items())
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        return actual is not None and abs(float(actual) - float(expected)) <= TOLERANCE * max(1.0, abs(float(expected)))
    return actual == expected


def json_safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        return float(value)
    return value


def joint_targets_match() -> bool:
    """空账户、A 与 L 双计划的目标比例；不推断成交或完整组合资金。"""
    for mode, l_normal, a_target, l_target in (
        (GATE_FULL, True, 0.398, 0.597),
        (GATE_FULL, False, 0.398, 0.25),
        (GATE_REDUCED, True, 0.20, 0.60),
        (GATE_REDUCED, False, 0.20, 0.25),
    ):
        for history, expected_mult in (([], 1.0), ([-0.01, -0.02], 0.30)):
            kwargs = dict(al_joint=True, l_self_allowed=l_normal, streak_mult=loss_streak_multiplier(history))
            a = ace_limits(mode, 100_000, 0.0, **kwargs)["target_pct"]
            l = l_target_pct(ace_mode=mode, **kwargs)
            if not (close_enough(a, a_target * expected_mult) and close_enough(l, l_target * expected_mult)):
                return False
    return True


def rule_checks(runtime: Mapping[str, Any], strategy: Mapping[str, Any], e_spec: Mapping[str, Any]) -> dict[str, bool]:
    profiles = strategy["candidate_filters"]["condition_profiles"]
    fd_values = sorted(
        next(c["value"] for c in p["conditions"] if c["column"] == "fd_ratio_bucket") for p in profiles
    )
    same_shape = all(
        {c["column"]: c["value"] for c in p["conditions"] if c["column"] != "fd_ratio_bucket"}
        == {"segment_limit_up_count_bucket": "lt_5", "market_chain_count_bucket": "8_15"}
        for p in profiles
    )
    stop = runtime.get("equity_curve_stop", {})
    gate = e_spec["entry_gate"]
    certification = runtime["portfolio_certification"]
    return {
        "a_release_id": strategy.get("release_id") == A_RELEASE_ID
        and strategy["paper_ab_filtered_strategy"]["a_strategy"].get("release_id") == A_RELEASE_ID,
        "a_three_core_profiles_fd_0_1_to_1pct": fd_values == ["0_1pct_0_3pct", "0_3pct_0_5pct", "0_5pct_1pct"],
        "a_profiles_keep_lt5_chain8_15": same_shape,
        "a_fallback_unchanged": strategy["candidate_filters"]["fallback_when_primary_empty"].get("enabled") is True,
        "e_release_id": e_spec.get("release_id") == E_RELEASE_ID,
        "e_limit_up_gate_120_180_and_lt_30": gate["exclude_values"].get("limit_up_count_bucket") == ["120_180", "lt_30"],
        "e_gate_after_first_pick_no_fallback": gate.get("apply_after_daily_first_pick") is True
        and gate.get("fallback_to_second_candidate") is False,
        "stop_enabled": stop.get("enabled") is True,
        "stop_ma60_lag6": int(stop.get("ma_window", -1)) == 60 and int(stop.get("lag_trading_days", -1)) == 6,
        "stop_history_start_20190101": str(stop.get("history_start")) == "20190101",
        "legacy_stop_method": stop_rule.LEGACY_METHOD_ID == "shadow_nav_lag6_below_ma60_blocks_new_entries_v1",
        "ace_m_l_framework": portfolio_framework(runtime) == FRAMEWORK_ACE_M_L,
        "l_self_stop_target_25pct": L_SELF_STOP_TARGET_PCT == 0.25,
        "joint_a_l_targets_and_streak": joint_targets_match(),
        "certification_release_id": certification.get("release_id") == RELEASE_ID,
        "certification_expected_scenario": certification.get("certification_expected_scenario") == SCENARIO,
        "priority_a_c_e": list(certification.get("strategy_priority_order", [])) == ["A", "C", "E"],
    }


def formal_context(monthly, paths, window):
    return _context(
        window=window,
        feature_path=paths["strict_feature_pool"],
        sentiment_path=paths["market_sentiment"],
        calendar_path=paths["trade_calendar"],
        minimum_limit_up_count=int(monthly["market_controller"]["minimum_limit_up_count"]),
    )


def current_gate_alignment(shadow, window_dates, *, ma_window: int, lag: int) -> dict[str, Any]:
    """认证现行 ACE。独立用已平仓 account_return、每日当时可见的净值对照生产判定。"""
    dates = list(map(str, shadow["nav"].index))
    nav = shadow["nav"].to_numpy(dtype=float)
    detail = shadow["detail"]
    fills = detail.loc[detail["status"].eq("EXECUTED")]
    entries = fills["action_date"].astype(str).tolist()
    exits = fills["exit_date"].astype(str).tolist()
    returns = fills["account_return"].to_numpy(dtype=float)
    positions = {date: i for i, date in enumerate(dates)}
    if (dates != sorted(set(dates)) or not set(window_dates).issubset(positions)
            or not np.isfinite(nav).all() or not np.isfinite(returns).all()
            or any(buy not in positions or sell not in positions or buy >= sell for buy, sell in zip(entries, exits))
            or any(sell >= buy for sell, buy in zip(exits, entries[1:]))):
        raise RuntimeError("现行 ACE 影子账缺少交易日、数值异常或成交日期重叠")

    batch = stop_rule.ace_confirmed_flags(dates, nav, detail, ma_window=ma_window, lag=lag)
    if len(batch) != len(dates):
        raise RuntimeError("现行 ACE 停手判定未覆盖完整历史")
    confirmed = True
    closed = 0
    stopped = set()
    digest = hashlib.sha256()
    for i, date in enumerate(dates):
        while closed < len(exits) and exits[closed] < date:
            closed += 1
        # ACE 互斥单仓。行动日开盘前尚未平仓的那一笔，既不能计入三笔，也不能污染滞后均线。
        visible = nav[:i].copy()
        if closed < len(entries) and entries[closed] < date:
            start = positions[entries[closed]]
            visible[start:] = nav[start - 1] if start else 1.0
        j = i - lag
        above = j < ma_window or visible[j] >= visible[j - ma_window + 1:j + 1].mean()
        recent = np.prod(1.0 + returns[closed - 3:closed]) - 1.0 if closed >= 3 else 0.0
        positive = recent > 0
        if above == positive:
            confirmed = bool(above)

        # 首日没有上一个收盘，按规则从正常状态起步。
        live_allowed = True
        if i:
            live = stop_rule.confirmed_decision_for_next_action_date(
                dates[:i], visible, date, fills.iloc[:closed], ma_window=ma_window, lag=lag,
            )
            if (live["recent_exit_dates"] != exits[max(0, closed - 3):closed]
                    or not close_enough(live["recent_compound_return"], recent)):
                raise RuntimeError(f"{date} 三笔确认所用已平仓记录或复利与现金账本不一致")
            live_allowed = live["allowed"]
        if live_allowed != confirmed or batch[i] != confirmed:
            raise RuntimeError(f"{date} 三笔确认不一致，现金账本={confirmed}，"
                               f"实盘前缀={live_allowed}，全量判定={batch[i]}")
        if not confirmed:
            stopped.add(date)
        digest.update(f"{date}:{int(confirmed)}\n".encode("ascii"))

    return {
        "method_id": stop_rule.METHOD_ID,
        "confirmation_trades": stop_rule.ACE_CONFIRM_TRADES,
        "history_days": len(dates),
        "executed_trades": len(fills),
        "stop_days": len(stopped),
        "stop_days_in_window": len(stopped.intersection(window_dates)),
        "daily_decisions_sha256": digest.hexdigest(),
    }


def run(measure_only: bool) -> dict[str, Any]:
    runtime = load_json_config(ROOT / "config/config.json")
    strategy = load_json_config(ROOT / "config/strategy_config.json")
    e_spec = load_json_config(ROOT / "config/strategy_e_r1_scenarios.json")
    settings = load_settings(runtime, ROOT)
    checks = rule_checks(runtime, strategy, e_spec)
    if not all(checks.values()):
        raise RuntimeError(f"方案甲正式配置检查未通过：{[k for k, v in checks.items() if not v]}")

    monthly = load_monthly_config(ROOT / "config/acde_rolling_optimization.json")
    paths = monthly_paths(monthly, CUTOFF)
    window = build_monthly_research_window(CUTOFF)
    context = formal_context(monthly, paths, window)
    execution = _execution_kwargs(monthly)

    # ① 本证书锁定方案甲v1。新框架的E修复过滤不得混进旧v1停手净值；
    # 使用生产对账已有的旧规则参照实际重建旧E和净值，绝不沿用旧结果文件。
    with tempfile.TemporaryDirectory(prefix="jia_shadow_") as work:
        shadow = build_shadow_replay(
            project_root=ROOT,
            feature_path=paths["strict_feature_pool"],
            sentiment_path=paths["market_sentiment"],
            calendar_path=paths["trade_calendar"],
            start=settings.history_start,
            end=CUTOFF,
            work_dir=Path(work),
            include_legacy_alignment=True,
        )
        legacy_shadow = shadow.get("legacy_alignment_shadow")
        if portfolio_framework(runtime) == FRAMEWORK_ACE_M_L and legacy_shadow is None:
            raise RuntimeError("新框架未提供独立旧E参照，不能认证方案甲v1")
        nav = (legacy_shadow if legacy_shadow is not None else shadow)["nav"]
    nav_dates = [str(d) for d in nav.index]
    allowed_all = allowed_action_dates(
        nav_dates, nav.to_numpy(), ma_window=settings.ma_window, lag=settings.lag_trading_days
    )
    # ② 实盘“收盘后预判下一个行动日”与认证“逐日判定”在真实影子净值上逐日一致。
    window_dates = [str(d) for d in context["action_dates"]]
    live_mismatch = []
    for date in window_dates:
        index = nav_dates.index(date)
        live = decision_for_next_action_date(
            nav_dates[:index], nav.to_numpy()[:index], date,
            ma_window=settings.ma_window, lag=settings.lag_trading_days,
        )
        if bool(live["allowed"]) != (date in allowed_all):
            live_mismatch.append(date)
    if live_mismatch:
        raise RuntimeError(f"实盘判定与认证逐日判定不一致：{live_mismatch[:5]}")
    stop_dates = [d for d in window_dates if d not in allowed_all]

    # 现行判定必须使用当前 E 影子账，不能误用上面的历史基准。
    current_gate = current_gate_alignment(
        shadow, window_dates, ma_window=settings.ma_window, lag=settings.lag_trading_days,
    )

    # ③ 正式计划（A/C/E来自方案甲正式配置），两次独立构建。
    baselines, _candidates = _variant_sets()

    def build() -> dict[str, pd.DataFrame]:
        cache = StaticOutcomeCache()
        plans = {
            leg: build_variant_plan(
                baselines[leg],
                signal_pool=context["signal_pool"],
                cutoff=CUTOFF,
                outcome_cache=cache,
            )
            for leg in ("A", "C", "E")
        }
        return plans

    first, second = build(), build()
    deterministic_plans = all(
        plan_signature(first[leg]) == plan_signature(second[leg]) for leg in ("A", "C", "E")
    )

    def replay(plans: Mapping[str, pd.DataFrame]) -> pd.DataFrame:
        return replay_action_date_cash_portfolio(
            plans, action_dates=context["action_dates"], priority=FIXED_PRIORITY, **execution
        )

    gated_detail = replay(filter_plans_to_allowed_dates(first, allowed_all))
    gated_detail_again = replay(filter_plans_to_allowed_dates(second, allowed_all))
    ungated_detail = replay(first)
    gated = action_metrics(gated_detail, window.start, window.end)
    gated_again = action_metrics(gated_detail_again, window.start, window.end)
    ungated = action_metrics(ungated_detail, window.start, window.end)
    deterministic = deterministic_plans and close_enough(gated_again, gated)
    if not deterministic:
        raise RuntimeError("两次独立构建/回放结果不一致")

    # 停手日真的没有任何新开仓。
    executed = gated_detail[gated_detail["status"].astype(str).eq("EXECUTED")]
    no_entry_on_stop_days = not executed["action_date"].astype(str).isin(stop_dates).any()
    if not no_entry_on_stop_days:
        raise RuntimeError("停手日仍有新开仓")

    summary = {
        "scenario": SCENARIO,
        "release_id": RELEASE_ID,
        "window": {"start": window.start, "end": window.end, "trade_days": len(window_dates)},
        "method_id": stop_rule.LEGACY_METHOD_ID,
        "current_ace_gate": current_gate,
        "stop_parameters": {"ma_window": settings.ma_window, "lag_trading_days": settings.lag_trading_days,
                            "history_start": settings.history_start},
        "stop_days_in_window": len(stop_dates),
        "stop_day_ratio_in_window": len(stop_dates) / len(window_dates),
        "gated_combo_metrics": json_safe(gated),
        "ungated_combo_metrics_same_rules": json_safe(ungated),
        "plan_counts": {leg: int(len(first[leg])) for leg in ("A", "C", "E")},
        "plan_signatures": {leg: plan_signature(first[leg]) for leg in ("A", "C", "E")},
        "rule_checks": checks,
        "live_decision_equals_certification_every_window_day": True,
        "no_entry_on_stop_days": True,
        "deterministic_double_build_and_replay": True,
        "baseline_ace_entry_alignment": runtime["portfolio_certification"].get("live_candidate_metrics", {}),
    }
    if measure_only:
        return summary

    if EXPECTED_GATED_COMBO is None or EXPECTED_STOP_DAYS_IN_WINDOW is None:
        raise RuntimeError("期望指标尚未锁定：先用--measure-only审核，再把数字写入脚本常量")
    metrics_match = close_enough(gated, EXPECTED_GATED_COMBO) and len(stop_dates) == EXPECTED_STOP_DAYS_IN_WINDOW
    if not metrics_match:
        raise RuntimeError("方案甲组合指标与锁定值不一致，拒绝写出PASS证书")
    if current_gate != EXPECTED_CURRENT_GATE:
        raise RuntimeError("现行 ACE 三笔确认判定与全历史锁定值不一致，拒绝写出PASS证书")

    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    for leg in ("A", "C", "E"):
        first[leg].to_csv(OUTPUT_ROOT / f"{leg.lower()}_plans.csv", index=False, encoding="utf-8-sig")
    gated_detail.to_csv(OUTPUT_ROOT / "combo_trades.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame({"action_date": nav_dates, "shadow_nav": nav.to_numpy(),
                  "allowed": [d in allowed_all for d in nav_dates]}).to_csv(
        OUTPUT_ROOT / "shadow_nav_and_gate.csv", index=False, encoding="utf-8-sig")
    write_json(OUTPUT_ROOT / "release_summary.json", json_safe(summary))
    artifacts = sorted(p for p in OUTPUT_ROOT.iterdir() if p.is_file() and p.name != "artifact_manifest.json")
    write_json(OUTPUT_ROOT / "artifact_manifest.json",
               {p.name: {"sha256": sha256_path(p), "size_bytes": p.stat().st_size} for p in artifacts})

    code_files = certified_code_files()
    input_files = [
        str(Path(paths[key]).relative_to(ROOT))
        for key in ("strict_feature_pool", "market_sentiment", "trade_calendar")
    ] + [str((OUTPUT_ROOT / name).relative_to(ROOT)) for name in ("a_plans.csv", "c_plans.csv", "e_plans.csv", "combo_trades.csv", "shadow_nav_and_gate.csv")]
    payload = {
        "schema_version": 1,
        "status": "PASS",
        "scenario": SCENARIO,
        "release_id": RELEASE_ID,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "certification_scope": "FORMAL_RULE_STOP_GATE_AND_BACKTEST_ALIGNMENT",
        "covers": "方案甲v1历史回放逐笔对齐（停手日不开新仓）和两次独立构建。另验现行ACE三笔确认逐日判定及A/L双计划目标比例",
        "current_ace_gate": current_gate,
        "not_covered": NOT_COVERED,
        "current_executable": True,
        "release_eligible": False,
        "strict_asof_standard_id": runtime["strict_asof"]["standard_id"],
        "strict_asof_passed": True,
        "research_protocol": "STRICT_DISCOVERY_POST_REVIEW_USER_ACCEPTED_20260919",
        "independent_oos_certified": False,
        "capacity_certified": False,
        "window": summary["window"],
        "rule_checks": checks,
        "combo_metrics_match": True,
        "combo_metrics": json_safe(gated),
        "stop_days_in_window": len(stop_dates),
        "deterministic_double_replay": True,
        "live_decision_equals_certification": True,
        "config_sha256": certification_config_sha256(runtime),
        "code_files": code_files,
        "code_sha256": certification_files_sha256(ROOT, code_files),
        "input_files": input_files,
        "input_sha256": certification_files_sha256(ROOT, input_files),
        "source_summary_sha256": certification_file_sha256(OUTPUT_ROOT / "release_summary.json"),
        "risk_note": (
            "收益指标只对应方案甲v1历史基准。现行ACE三笔判定另行核对。2023-09~2026-08属于同窗研究，"
            "2018-04~2026-09连续样本外研究见docs/equity_curve_stop.md，均不承诺未来收益。"
        ),
    }
    write_json(LIVE_CERTIFICATION_PATH, payload)
    LIVE_REPORT_PATH.write_text(
        "\n".join([
            "# 方案甲正式规则与停手门禁对齐报告",
            "",
            "- 状态：PASS",
            f"- 场景：{SCENARIO}",
            "",
            "## 方案甲 v1 历史基准",
            "",
            f"- 窗口：{window.start}～{window.end}（{len(window_dates)}个交易日，其中停手{len(stop_dates)}天）",
            f"- 组合（含停手）：{gated['trade_count']}笔，胜率{gated['win_rate']:.2%}，复利{gated['equity_multiple']:.6f}倍，最大回撤{gated['max_drawdown']:.2%}",
            f"- 同规则不停手：{ungated['trade_count']}笔，复利{ungated['equity_multiple']:.6f}倍，最大回撤{ungated['max_drawdown']:.2%}",
            f"- 分腿：{gated.get('leg_counts')}",
            "- v1 逐日预判与批量判定一致，停手日无新开仓，两次独立构建与回放一致。",
            "",
            "## 现行 ACE 三笔确认与 A/L 分仓",
            "",
            f"- 全历史 {current_gate['history_days']} 个行动日，影子账 {current_gate['executed_trades']} 笔，"
            f"停手 {current_gate['stop_days']} 天，其中上述三年窗口内 {current_gate['stop_days_in_window']} 天。",
            "- 每日只用已平仓记录的实盘预判、全量回放和现金账本独立计算一致。",
            "- 空账户 A/L 双计划的四种状态及两连亏后目标比例核对通过。未认证现行组合收益。",
            "",
            "风险说明：该窗口属于同窗研究，不是独立样本外或资金容量认证，也不承诺未来收益。",
            "",
            "不覆盖（不能把这张PASS当成ACE+M的完整上线认证）：",
            *[f"- {item}" for item in NOT_COVERED],
        ]) + "\n",
        encoding="utf-8",
    )
    return summary


def main() -> None:
    args = parse_args()
    print(json.dumps(json_safe(run(args.measure_only)), ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
