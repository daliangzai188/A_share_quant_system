#!/usr/bin/env python3
"""三级警告冻结阈值的计算（换版时重算；2026-11-26 为 ACE+M+L 新框架写成可复现的脚本）。

阈值的来历见 docs/equity_curve_stop.md 第九节第8小节：用 2019-12-02~截止日的生产回放，取历史极值或分位后冻结。
本脚本用与生产链对照相同的冻结行情，把生产代码跑一遍：

  --framework ace_m    复算旧框架（均线判定）。
  --framework ace_m_l  复算现行框架（含三笔确认），加 --check 核对冻结配置（只读）。

新框架默认使用 20261110_ace_m_l 内配套的 L 历史首选和名称变更记录。

计算内容（全部用生产函数，不另写一套规则）：
- A/C 各腿单独按规则（每笔扣 0.2%）最近 12 个月收益：以每一笔为终点逐个算，取最差（终极线）和 5% 分位（参考）；
  E 于 2026-12-18 删除，不再有 E 的中级、终极线；
- L：组合回放里按规则最近 12 个月收益的第 5 百分位（中级线）；组合回放里的 M 也一并给出，只作参考；
- 早期提醒：M、L 按规则最长连亏笔数、最近 10 笔逐笔连乘的最差值；
- M 单独按规则（2026-12-10 加）：不管 ACE、L 占不占用、按 M 自己的规则单独走（src.strategy_warnings.m_solo_trades），
  同样取最长连亏笔数和最近 10 笔逐笔连乘的最差值（strategy_warnings.ace_m_l.m_solo_early）；2026-12-23 起新框架 M 的
  中级线（固定为 0）也看这份单独回放的最近 12 个月收益，这里给出它的历史最低值；
- 组合（按成本记账）历史最深回撤（中级线）；影子账（A/C，不停手）历史最深回撤（终极线）；
- 组合最近 12 个月比只用 ACE 落后的最长连续交易日数（参考）；信号断流：2020-04-21 以后最长连续没有任何信号的行动日数；
- 新框架另核对：生产算出的方案甲停手日与研究回放输入（--research-inputs，可选）逐日对照。

只读：不联网、不推送、不写生产状态；运行时把当前代码复制到临时目录（同 tests/golden/golden_master.py 的做法）。
用法：python research/ace_m_l_benchmark/build_warning_thresholds.py --framework ace_m_l --check
"""
from __future__ import annotations

import argparse
import json
import math
import os
import pickle
import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CODE_DIRS = ("src", "scripts", "config")
MODEL_TABLES = ("data/processed/fill_rate_table.csv", "data/processed/fill_rate_fallback.csv")
DEFAULT_DATA = Path.home() / "A_System_golden_data" / "20261110"
GAP_FROM = "20200421"   # 更早那段封单金额放大1000倍的数据错误不算（见 config strategy_warnings.file_role）


def runtime_root(args, tmp: Path) -> Path:
    root = tmp / "root"
    for name in CODE_DIRS:
        shutil.copytree(REPO / name, root / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (root / "data" / "processed").mkdir(parents=True)
    for rel in MODEL_TABLES:
        shutil.copy2(REPO / rel, root / rel)
    if args.framework == "ace_m_l":
        (root / "data/reference").mkdir()
        shutil.copy2(REPO / "data/reference/c_risk_history.csv", root / "data/reference/c_risk_history.csv")
    raw = root / "data" / "raw"
    raw.mkdir(parents=True)
    for child in (args.data / "raw").iterdir():
        if args.framework == "ace_m_l" and child.name == "namechange":
            continue
        (raw / child.name).symlink_to(child)
    config = json.loads((root / "config" / "config.json").read_text(encoding="utf-8"))
    config["portfolio_framework"] = args.framework
    if args.framework == "ace_m_l":
        (raw / "namechange").mkdir()
        (raw / "namechange" / "namechange_all.csv").symlink_to(args.namechange)
        (root / "reports" / "strategy_l").mkdir(parents=True)
        shutil.copy2(args.l_cache, root / "reports" / "strategy_l" / "l_picks_cache.json")
    (root / "config" / "config.json").write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    sys.path.insert(0, str(root))
    os.chdir(root)
    return root


def trailing_series(trades, *, window_days=365, min_trades=10):
    """以每一笔为终点的最近 window_days 天逐笔复利（不足 min_trades 笔不算），按终点日期排列。"""
    from src.strategy_warnings import trailing_return

    ordered = sorted(trades)
    out = []
    for i in range(len(ordered)):
        item = trailing_return(ordered[: i + 1], window_days=window_days, min_trades=min_trades)
        if item["value"] is not None:
            out.append((item["as_of"], float(item["value"])))
    return out


def early_stats(trades, window=10):
    ordered = sorted(trades)
    longest = streak = 0
    for _day, ret in ordered:
        streak = streak + 1 if ret < 0 else 0
        longest = max(longest, streak)
    worst = None
    for i in range(window, len(ordered) + 1):
        value = 1.0
        for _day, ret in ordered[i - window:i]:
            value *= 1.0 + ret
        value -= 1.0
        if worst is None or value < worst[1]:
            worst = (ordered[i - 1][0], value)
    return {"trades": len(ordered), "max_loss_streak": longest, "worst_window_return": worst}


def deepest_drawdown(series):
    values = series.astype(float)
    dd = values / values.cummax() - 1
    trough = dd.idxmin()
    peak = values.loc[:trough].idxmax()
    return {"value": float(dd.min()), "peak": str(peak), "trough": str(trough)}


def longest_behind(live, base, window=252):
    """最近 window 个交易日收益比只用 ACE 低的连续段：返回最长天数和最长的 5 段（天数、结束日）。"""
    import pandas as pd

    joined = pd.concat([live.astype(float), base.astype(float)], axis=1, keys=["live", "base"]).dropna()
    rel = ((joined["live"] / joined["live"].shift(window)) / (joined["base"] / joined["base"].shift(window)) - 1).dropna()
    runs, run, last = [], 0, ""
    for day, value in rel.items():
        if value < 0:
            run, last = run + 1, str(day)
        elif run:
            runs.append((run, last))
            run = 0
    if run:
        runs.append((run, last))
    runs.sort(reverse=True)
    return {"longest": runs[0][0] if runs else 0, "top5": runs[:5]}


def longest_gap(days, has_signal):
    longest = gap = 0
    for day in days:
        if day < GAP_FROM:
            continue
        gap = 0 if has_signal(day) else gap + 1
        longest = max(longest, gap)
    return longest


def pct(rows, q):
    """分位数，numpy 默认线性插值（与 2026-11-13 冻结现行阈值时的取法一致，由 --framework ace_m 复算核对）。"""
    import numpy as np

    values = [v for _d, v in rows]
    return float(np.percentile(values, q * 100)) if values else None


def require_complete(days, errors, picks):
    if errors:
        raise ValueError(f"M 候选重算失败 {len(errors)} 天，不能冻结预警线，最近日期 {sorted(errors)[-5:]}")
    if picks is not None:
        missing = [day for day in days if day not in picks]
        if missing:
            raise ValueError(f"L 首选缓存缺少 {len(missing)} 天，最近日期 {missing[-5:]}")


def check_baselines(config, result):
    """比对预警配置与独立复算。人工确认的固定标准只核对，不从历史收益反推。"""
    if result["framework"] != "ace_m_l" or result["window"] != ["20191202", "20261110"]:
        raise ValueError("核对配置必须使用 ACE+M+L 的正式冻结窗口")
    if result["m_reference_error_days"] != 0:
        raise ValueError("M 候选重算存在缺口，不得作为预警基准")
    health = result["health"]
    expected = {
        "portfolio_framework": "ace_m_l",
        "strategy_warnings": {
            "enabled": True, "replay_start": "20191202", "window_days": 365, "min_trades": 10,
            "trade_cost": 0.002, "relative_window": 252,
            "factor_health_months": 4, "escalate_open_days": 60,
            "ace_m_l": {
                "signal_gap_days": result["longest_signal_gap"], "relative_days": 43,
                "middle": {"M": 0.0, "L": result["family_L"]["p05_12m"],
                           "combo_drawdown": result["combo_drawdown"]["value"]},
                "final": {**{leg: result["leg_" + leg]["worst_12m"][1] for leg in "AC"},
                          "shadow_drawdown": result["shadow_drawdown"]["value"], "combo_drawdown": -0.50},
            },
        },
        "factor_health": {"enabled": True, "lines": {leg: health["factor_health"][leg]["line"] for leg in "AC"},
                          "expanded_lines": {leg: health["expanded"][leg]["line"] for leg in "AC"},
                          "window_months": 12, "min_periods": 10, "min_samples": 60, "min_month_samples": 3,
                          "consecutive_months": 2},
        "equity_curve_stop": {"weekly_report": {
            "enabled": True,
            **{k: health["shadow"][k] for k in ("shadow_3m_fail", "shadow_6m_fail", "worst_stop_missed_gain")},
            "window_3m": 63, "window_6m": 126, "regime_buckets": health["regime_buckets"],
            "regime_min_months": 5, "regime_stall_min_limit_up": 40, "regime_stall_months": 3}},
        "drawdown_alert": {"enabled": True, "threshold": -0.30},
        "review_triggers": {"enabled": True, "pool_coverage_min_ratio": 0.30, "pool_coverage_min_limit_up": 10,
                            "ace_slippage_limit_pct": min(1.0, health["ace_slippage"]["limit_pct"]),   # 只收紧不放宽（2026-12-25）
                            "m_slippage_limit_pct": 1.5, "l_slippage_limit_pct": 1.5, "live_loss_months": 3,
                            "m_slippage_trades": 10, "l_slippage_trades": 10, "ace_slippage_trades": 10},
    }
    for key, stats in (("m_early", result["family_M"]["early"]), ("l_early", result["family_L"]["early"]),
                       ("m_solo_early", result["m_solo"])):
        expected["strategy_warnings"]["ace_m_l"][key] = dict(
            window_trades=10, max_loss_streak=stats["max_loss_streak"],
            worst_window_return=stats["worst_window_return"][1])

    differences = []

    def compare(name, actual, target):
        if isinstance(target, dict) and isinstance(actual, dict):
            for key, item in target.items():
                compare(f"{name}.{key}", actual.get(key), item)
        elif isinstance(target, list) and isinstance(actual, list) and len(actual) == len(target):
            for i, item in enumerate(target):
                compare(f"{name}[{i}]", actual[i], item)
        elif isinstance(target, float) and type(actual) in (int, float):
            if not math.isclose(target, actual, rel_tol=0, abs_tol=1e-12):
                differences.append(f"{name} 配置 {actual}，复算 {target}")
        elif actual != target or (type(actual) is bool) != (type(target) is bool):
            differences.append(f"{name} 配置 {actual}，复算 {target}")

    compare("config", config, expected)
    if differences:
        raise ValueError("预警基准核对失败\n" + "\n".join(differences))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--framework", choices=("ace_m", "ace_m_l"), required=True)
    parser.add_argument("--data", type=Path)
    parser.add_argument("--end", default="20261110")
    parser.add_argument("--l-cache", type=Path)
    parser.add_argument("--namechange", type=Path)
    parser.add_argument("--research-inputs", type=Path, help="研究回放输入（含 allowed、l_allowed），新框架逐日对照用")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--check", action="store_true", help="按冻结清单校验输入，逐项核对当前 ACE+M+L 预警配置")
    parser.add_argument("--smoke", action="store_true",
                        help="新框架另走一遍生产入口：三级警告、日报数值行、空实盘的逐笔对账（端到端核对，不算阈值）")
    args = parser.parse_args()
    current = args.framework == "ace_m_l"
    args.data = (args.data or (DEFAULT_DATA.with_name("20261110_ace_m_l") if current else DEFAULT_DATA)).resolve()
    if current:
        extra = args.data / "supplement"
        cache = (extra / "strategy_l/l_picks_cache.json").resolve()
        names = (extra / "namechange/namechange_all.csv").resolve()
        args.l_cache = (args.l_cache or cache).resolve()
        args.namechange = (args.namechange or names).resolve()
        if args.check and (args.l_cache != cache or args.namechange != names):
            parser.error("--check 必须使用冻结清单中的 L 首选和名称变更记录")
    if args.check and (not current or args.end != "20261110"):
        parser.error("--check 只适用当前 ACE+M+L 正式冻结窗口")
    if args.research_inputs:
        args.research_inputs = args.research_inputs.resolve()
    if args.out:
        args.out = args.out.resolve()
    sys.path.insert(0, str(REPO))
    if args.check:
        from tests.golden.golden_master import verify_data
        verify_data(args.data, args.framework)
    cwd = Path.cwd()
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        try:
            root = runtime_root(args, tmp)
            result = compute(args, root, tmp)
        finally:
            os.chdir(cwd)
    text = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    print(text)
    if args.check:
        check_baselines(json.loads((REPO / "config/config.json").read_text(encoding="utf-8")), result)
        print("PASS 预警基准与冻结行情复算一致", file=sys.stderr)
    return 0


def compute(args, root: Path, tmp: Path) -> dict:
    import scripts.update_equity_curve_stop as prod
    from src.ace_m_replay import RawPrices, ace_plans_by_day, make_m_outcome, replay_ace_m, replay_ace_m_l
    from src.equity_curve_stop import ace_confirmed_flags, allowed_flags, load_settings
    from src.strategy_m import m_sort_for_config
    from src.strategy_m_reference import MReference
    from src.suspended_holding import DailySuspensions
    from src.strategy_warnings import _cached_m_inputs, _l_replay_inputs, leg_trades, load_warning_settings, m_solo_trades
    from src.utils.config import load_json_config

    config = load_json_config(root / "config" / "config.json")
    settings = load_settings(config, root)
    warning = load_warning_settings(config)
    raw = root / "data" / "raw"
    ds = args.data / "dataset"
    with_alignment = args.framework == "ace_m_l" and args.smoke
    shadow = prod.build_shadow_replay(project_root=root, feature_path=ds / "strict_feature_pool.csv",
                                      sentiment_path=ds / "market_sentiment.csv", calendar_path=raw / "trade_calendar.csv",
                                      start=settings.history_start, end=args.end, work_dir=tmp / "work")
    nav = shadow["nav"]
    gate = dict(ma_window=settings.ma_window, lag=settings.lag_trading_days)
    if args.framework == "ace_m_l":
        flags = ace_confirmed_flags(list(nav.index), nav.to_numpy(), shadow["detail"], **gate)
    else:
        flags = allowed_flags(nav.to_numpy(), **gate)
    ace_allowed = {str(d): bool(ok) for d, ok in zip(nav.index, flags)}
    days = [str(d) for d in shadow["action_dates"] if warning.replay_start <= str(d) <= args.end]
    reference = MReference(raw, sort_by=m_sort_for_config(config))
    open_days = reference.open_days()
    replay_days = [d for d in open_days if d <= args.end]
    if not days or days != [d for d in replay_days if d >= warning.replay_start]:
        raise ValueError("回放行动日与冻结交易日历不一致")
    cache = tmp / "warn_cache_ret5.json" if args.framework == "ace_m_l" and args.smoke else None
    candidates, errors, outcome, save = _cached_m_inputs(
        reference, make_m_outcome(RawPrices(raw), replay_days), open_days, days, cache)
    require_complete(days, errors, None)
    analysis = dict(config.get("analysis", {}) or {})
    fees = {"commission_rate": float(analysis.get("commission_rate", 0.0003)),
            "minimum_commission": float(analysis.get("minimum_commission", 5.0)),
            "transfer_rate": float(analysis.get("transfer_fee_rate", 0.00001)),
            "stamp_schedule": analysis.get("stamp_tax_schedule"), "suspended": DailySuspensions(raw)}
    plans = ace_plans_by_day(shadow["legs"])
    l_picks = None
    if args.framework == "ace_m_l":
        l_picks, l_outcome, l_allowed = _l_replay_inputs(root, raw, open_days, args.end)
        require_complete(days, errors, l_picks)
        from src.c_risk_history import replay_risks
        from src.a_turnover import replay_turnover
        live, trades = replay_ace_m_l(days, plans, ace_allowed, candidates, outcome, l_picks, l_outcome,
                                      l_allowed, c_risks=replay_risks(config, root),
                                      a_turnover=replay_turnover(config, raw, open_days), **fees)
    else:
        live, trades = replay_ace_m(days, plans, ace_allowed, candidates, outcome, **fees)
    ace_only, _ = replay_ace_m(days, plans, ace_allowed, {}, outcome, use_m=False, ace_halted_weight=0.0, **fees)

    legs = leg_trades(shadow["legs"], cost=warning.trade_cost)
    window = dict(window_days=warning.window_days, min_trades=warning.min_trades)
    out = {"framework": args.framework, "window": [days[0], days[-1]], "m_reference_error_days": len(errors),
           "combo_multiple": float(live.iloc[-1] / live.iloc[0]), "ace_only_multiple": float(ace_only.iloc[-1] / ace_only.iloc[0]),
           "trades": {fam: int((trades["family"] == fam).sum()) for fam in sorted(set(trades["family"]))}}
    for leg in ("A", "C"):
        rows = [(d, r) for d, r in legs[leg] if warning.replay_start <= d <= args.end]
        series = trailing_series(rows, **window)
        worst = min(series, key=lambda x: x[1]) if series else None
        out["leg_%s" % leg] = {"worst_12m": worst, "p05_12m": pct(series, 0.05),
                               "trades": len(rows), "windows": len(series)}
    families = ("M", "L") if args.framework == "ace_m_l" else ("M",)
    for fam in families:
        part = trades[trades["family"] == fam]
        rows = list(zip(part["action_date"].astype(str), part["ret"].astype(float)))
        series = trailing_series(rows, **window)
        early = warning.m_early if fam == "M" else warning.l_early
        out["family_%s" % fam] = {"min_12m": min(series, key=lambda x: x[1]) if series else None,
                                  "p05_12m": pct(series, 0.05),
                                  "negative_share": (sum(1 for _d, v in series if v < 0) / len(series)) if series else None,
                                  "windows": len(series), "early": early_stats(rows, int(early["window_trades"]))}
    solo = m_solo_trades(days, candidates, outcome, commission_rate=fees["commission_rate"],
                         transfer_rate=fees["transfer_rate"], stamp_schedule=fees["stamp_schedule"])
    save()
    # 2026-12-23年度复核起，新框架M的中级线（最近12个月转负）看这份单独回放；线固定为0，这里给出历史最低和窗口数
    solo_series = trailing_series(solo, **window)
    out["m_solo"] = dict(early_stats(solo, int(warning.m_solo_early.get("window_trades", 10))),
                         last_trade=solo[-1] if solo else None,
                         min_12m=min(solo_series, key=lambda x: x[1]) if solo_series else None,
                         negative_windows=sum(1 for _d, v in solo_series if v < 0), windows=len(solo_series))
    out["combo_drawdown"] = deepest_drawdown(live)
    out["shadow_drawdown"] = deepest_drawdown(nav[[str(d) >= warning.replay_start for d in nav.index]])
    out["longest_behind_ace_only"] = longest_behind(live, ace_only, warning.relative_window)
    leg_days = {leg: {str(d) for d in shadow["legs"][leg]["action_date"]} for leg in ("A", "C")
                if shadow["legs"].get(leg) is not None and not shadow["legs"][leg].empty}
    out["longest_signal_gap"] = longest_gap(days, lambda d: any(d in s for s in leg_days.values())
                                            or bool(candidates.get(d)) or bool((l_picks or {}).get(d)))
    out["stop_days"] = sum(1 for d in days if not ace_allowed.get(d, True))
    if args.framework == "ace_m_l":
        from research.ace_m_l_benchmark.health_baselines import compute_health_baselines
        out["health"] = compute_health_baselines(config, root, ds, shadow, ace_allowed, args.end)
    if args.framework == "ace_m_l" and args.research_inputs:
        research = pickle.load(open(args.research_inputs, "rb"))
        diff = [d for d in days if d in research["allowed"] and bool(research["allowed"][d]) != ace_allowed.get(d)]
        diff_l = [d for d in days if d in research["l_allowed"] and bool(research["l_allowed"][d]) != l_allowed.get(d)]
        out["research_check"] = {"ace_allowed_days_compared": sum(1 for d in days if d in research["allowed"]),
                                 "ace_allowed_diff": diff[:20], "ace_allowed_diff_count": len(diff),
                                 "l_allowed_days_compared": sum(1 for d in days if d in research["l_allowed"]),
                                 "l_allowed_diff": diff_l[:20], "l_allowed_diff_count": len(diff_l)}
    if with_alignment:
        out["smoke"] = smoke(args, root, shadow, config, settings, tmp)
    return out


def smoke(args, root: Path, shadow, config, settings, tmp: Path) -> dict:
    """新框架的生产入口端到端走一遍：配置里的 strategy_warnings.ace_m_l、L 回放输入、三级警告、日报数值行、
    逐笔对账（实盘为空：从 L 生效日起，首选开盘没封涨停的日子都应报漏单，其余不报）。"""
    import pandas as pd

    from src.daily_report import value_lines
    from src.live_alignment import run_alignment
    from src.strategy_m import m_sort_for_config
    from src.strategy_warnings import run_strategy_warnings

    raw = root / "data" / "raw"
    triggers, metrics = run_strategy_warnings(shadow, None, config, raw_dir=raw, cache_path=tmp / "warn_cache.json",
                                              today=args.end, ma_window=settings.ma_window,
                                              lag=settings.lag_trading_days, project_root=root)
    section = dict(config["strategy_warnings"]["ace_m_l"])
    lines = value_lines({
        "alignment": [], "warnings": metrics, "signals": metrics.get("signals"),
        "l_slippage": {"completed": 0, "trades": 10, "limit_pct": 1.5},
        "loss_streak": {"multiplier": 1.0, "recent": []},
        "thresholds": {"combo_middle": section["middle"]["combo_drawdown"], "combo_final": section["final"]["combo_drawdown"]},
    })
    start = "20261101"
    live = pd.DataFrame(columns=["entry_date", "ts_code", "strategy_leg", "name", "execution_status", "exit_date",
                                 "entry_fill_amount"])
    align = run_alignment(shadow, live, ma_window=settings.ma_window, lag=settings.lag_trading_days, start=start,
                          end=args.end, ace_m_start=start, raw_dir=raw, m_sort_by=m_sort_for_config(config),
                          ace_m_l_start=start, project_root=root)
    return {"framework_in_metrics": metrics.get("framework"), "l_trades": (metrics.get("replay") or {}).get("l_trades"),
            "triggers": [[t.key, t.detail] for t in triggers], "daily_lines": lines,
            "alignment": [[t.key, t.detail] for t in align]}


if __name__ == "__main__":
    raise SystemExit(main())
