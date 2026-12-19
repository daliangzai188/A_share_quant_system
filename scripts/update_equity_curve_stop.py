#!/usr/bin/env python3
"""收盘流水线⑬：方案甲停手门禁——重算影子净值并写出下一个行动日的判定。

流程：
1. 用与月度研究/认证完全相同的 ``FiveYearResearchDatasetBuilder`` 从
   ``history_start`` 起重建严格as-of研究池（输出到本机临时目录，不进同步盘）；
2. 用正式A/C规则回放影子账（不停手），得到影子净值；
3. 按 ``src.equity_curve_stop`` 的唯一定义判定下一个行动日是否停手；
4. 写出判定文件与影子净值；停手/恢复状态变化时推送Bark；
5. 每周最后一个开市日推送空仓期周报（影子账表现、停手踏空/躲掉、离恢复还差多少、
   失败条件是否触发）。周报只读已算好的影子净值，失败不影响判定。
6. 每个交易日做一次临时复核触发检查（src.review_triggers）：影子账失败线、行情停滞、
   因子健康（A/C）、实盘连续亏损、实盘与正式规则逐笔对账、M和A/C实盘滑点、研究池覆盖率、信号断流、
   检查本身是否算成；命中即单独推送
   “请发起甲·临时复核”。三级警告（src.strategy_warnings）与逐笔对账同在QMT外计算：中级“策略复核”、
   终极“建议停止交易、优化策略”，只推送和终端打印，不停任何程序。检查失败不影响已写出的判定。

任何一步失败都不写判定文件：次日组合状态机会因判定缺失或过期按fail-closed
不开新仓，并由本脚本推送失败告警。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path
import sys
import time
import traceback

import numpy as np
import pandas as pd


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.equity_curve_stop import (  # noqa: E402
    build_shadow_replay,
    current_stop_episode,
    confirmed_decision_for_next_action_date,
    decision_for_next_action_date,
    expected_method,
    METHOD_ID,
    format_weekly_report,
    is_week_last_open_day,
    load_decision,
    completed_month_returns,
    load_regime_buckets,
    monthly_limit_up_mean,
    load_settings,
    load_weekly_report_settings,
    next_open_date,
    open_dates_from_calendar,
    regime_calibration,
    regime_stall_streak,
    utc_now_iso,
    weekly_report_payload,
    write_decision,
    write_shadow_nav,
)
from src.factor_health import (  # noqa: E402
    priced_profiles, profile_monthly, profile_offsets,
    condition_mask,
    load_settings as load_factor_health_settings,
    monthly_edge,
    parse_condition_profiles,
    rolling_health,
)
from src.review_triggers import (  # noqa: E402
    ace_slippage_stats,
    ace_slippage_triggers,
    active_acknowledgements,
    check_failure_trigger,
    factor_health_triggers,
    live_loss_streak_triggers,
    l_slippage_stats,
    l_slippage_triggers,
    m_slippage_stats,
    m_slippage_triggers,
    monthly_realized_pnl,
    plan_push,
    pool_coverage_triggers,
    regime_stall_triggers,
    shadow_triggers,
)
from src.utils.config import load_json_config  # noqa: E402
from src.equity_curve_stop_history import require_history  # noqa: E402


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="方案甲停手门禁：重算影子净值并判定下一个行动日")
    parser.add_argument("--signal-date", required=True, help="最新收盘日YYYYMMDD（判定其下一个交易日）")
    parser.add_argument(
        "--reuse-dataset",
        action="store_true",
        help="复用工作目录里已有的研究池（仅用于排查；正式流水线每天全量重建）",
    )
    return parser.parse_args()


def refresh_recent_daily_basic(signal_date: str, days: int = 10) -> list[str]:
    """重拉最近几个交易日中关键字段不完整的每日基本面（完整的文件会被跳过）。

    收盘流水线①在15:52左右采集，此时Tushare的量比尚未填充；⑬约在17:50运行，
    这里再拉一次，让研究池与影子账用上已经发布的完整数据。
    """

    from src.data_collector import DataCollector
    from src.data_source import TushareDataSource

    config_path = PROJECT_ROOT / "config" / "config.json"
    collector = DataCollector(data_source=TushareDataSource(config_path=config_path), config_path=config_path)
    calendar_path = PROJECT_ROOT / "data" / "raw" / "trade_calendar.csv"
    recent = [date for date in open_dates_from_calendar(calendar_path) if date <= str(signal_date)][-int(days):]
    for date in recent:
        collector.collect_daily_basic_by_date(trade_date=date, overwrite=False)
    return list(collector.daily_basic_incomplete_dates)


def check_volume_ratio_coverage(feature_path: Path, signal_date: str, max_null_ratio: float) -> list[str]:
    """研究池量比覆盖率门禁：除最新信号日外，任何一天整列缺失都直接报错。

    2026-07-31~09-30 量比全空却无人察觉，影子账因此缺了依赖量比的规则（当时的E腿，2026-12-18已删除）。
    E删除后仍保留这道数据质量门禁，量比整列缺失说明行情数据出了问题。
    最新信号日若Tushare仍未发布只告警：它只影响6个交易日之后的停手判定，下次运行会补齐。
    """

    pool = pd.read_csv(feature_path, usecols=["trade_date", "volume_ratio"], dtype={"trade_date": str})
    ratios = pool.groupby(pool["trade_date"].astype(str))["volume_ratio"].apply(lambda s: float(s.isna().mean()))
    bad = [date for date, ratio in ratios.items() if ratio > float(max_null_ratio) and date != str(signal_date)]
    if bad:
        raise RuntimeError(
            f"研究池量比缺失{len(bad)}个交易日（{bad[0]}~{bad[-1]}），研究池数据不完整；"
            "请先补齐 data/raw/daily_basic 后重跑⑬"
        )
    latest = ratios.get(str(signal_date))
    if latest is not None and latest > float(max_null_ratio):
        print(f"EQUITY_CURVE_STOP_VOLUME_RATIO_PENDING {signal_date} 空值率{latest:.0%}，下次运行补齐", flush=True)
        return [str(signal_date)]
    return []


def build_dataset(settings, signal_date: str) -> Path:
    from src.five_year_research import FiveYearResearchDatasetBuilder

    config = load_json_config(PROJECT_ROOT / "config" / "config.json")
    try:
        pending = refresh_recent_daily_basic(signal_date)
        if pending:
            print(f"EQUITY_CURVE_STOP_DAILY_BASIC_INCOMPLETE {','.join(pending)}", flush=True)
    except Exception as exc:  # 重拉失败不阻断：由下面的覆盖率门禁决定能否继续
        print(f"EQUITY_CURVE_STOP_DAILY_BASIC_REFRESH_FAILED {type(exc).__name__}: {exc}", flush=True)
    amount = float(config.get("fill_model", {}).get("default_planned_buy_amount", 412_500))
    require_history(PROJECT_ROOT, config, settings.history_start, signal_date)
    root = settings.work_dir / "dataset"
    builder = FiveYearResearchDatasetBuilder(research_root=root)
    builder.build_base_tables(start_date=settings.history_start, end_date=signal_date, overwrite=True)
    builder.build_strict_features(amount)
    check_volume_ratio_coverage(
        root / "strict_feature_pool.csv",
        signal_date,
        float((config.get("equity_curve_stop", {}) or {}).get("research_max_volume_ratio_null", 0.5)),
    )
    return root


def notify(title: str, body: str, *, level: str = "active") -> bool:
    """返回是否实际推送成功；调用方据此决定是否写状态（失败则下次重发）。"""
    try:
        from src.notify import notify as _notify

        return bool(_notify("equity_curve_stop", title, body, level=level))
    except Exception:
        traceback.print_exc()
        return False


def compute_factor_health(config, dataset_root: Path, calendar_path: Path) -> dict:
    """用整个涨停池算各腿条件集的滚动优势；任何异常都只记录，返回空表不影响周报。"""

    return compute_factor_health_checked(config, dataset_root, calendar_path)[0]


def compute_factor_health_checked(config, dataset_root: Path, calendar_path: Path) -> tuple[dict, str]:
    """沿用原有报警入口。无法核对全分支时明确报告检查失败。"""
    try:
        if not load_factor_health_settings(config).enabled:
            return {}, ""
        return next(iter(factor_health_history(config, dataset_root, calendar_path).values())), ""
    except Exception as exc:
        traceback.print_exc()
        print("FACTOR_HEALTH_FAILED", flush=True)
        return {}, f"{type(exc).__name__}: {exc}"


def factor_health_history(config, dataset_root, calendar_path, cutoffs=None):
    """批量复核和日报共用入口。每个截面只允许使用该日已成熟的收益。"""
    settings = load_factor_health_settings(config)
    section = config["factor_health"]
    months_back = int(section.get("months_back", 15))
    pool = pd.read_csv(dataset_root / "strict_feature_pool.csv",
                       dtype={"trade_date": str, "ts_code": str}, low_memory=False)
    if pool.empty:
        raise ValueError("研究池为空")
    cutoffs = list(cutoffs or [pool.trade_date.max()])

    def first_month(day):
        return (dt.datetime.strptime(day[:6] + "01", "%Y%m%d")
                - dt.timedelta(days=31 * months_back)).strftime("%Y%m")

    pool = pool[(pool.trade_date >= first_month(min(cutoffs))) & (pool.trade_date <= max(cutoffs))]
    dates = [day for day in open_dates_from_calendar(calendar_path) if day <= max(cutoffs)]
    if not set(cutoffs) <= set(dates) or not set(pool.trade_date) <= set(dates):
        raise ValueError("因子信号日或核验日不在交易日历中")
    strategy = load_json_config(PROJECT_ROOT / "config" / "strategy_config.json")
    original = parse_condition_profiles(strategy, original=True)
    labels = profile_offsets(pool, strategy)
    for leg, branches in original.items():
        mask, used = condition_mask(pool, branches)
        if not branches or used != len(branches):
            raise ValueError(f"{leg} 原条件分支或字段缺失")
        labels[leg + "_original"] = mask.to_numpy()
    panels = priced_profiles(labels, dates, PROJECT_ROOT / "data/raw")

    def assess(monthly, line):
        if not np.isfinite(float(line)):
            raise ValueError("因子线无效")
        return rolling_health(monthly, window=settings.window, min_periods=settings.min_periods,
                              min_samples=settings.min_samples, line=float(line),
                              consecutive_months=settings.consecutive_months,
                              min_month_samples=settings.min_month_samples)

    history = {}
    for day in cutoffs:
        frames = {hold: df[(df.trade_date >= first_month(day)) & (df.exit_date <= day)]
                  for hold, df in panels.items()}
        frame = frames[2]
        result = {}
        for leg, branches in original.items():
            item = assess(monthly_edge(frame, frame[leg + "_original"]), settings.lines[leg])
            item.update(branches_used=len(branches), branches_total=len(branches))
            item["expanded"] = assess(profile_monthly(frames, leg), section["expanded_lines"][leg])
            result[leg] = item
        history[day] = result
    return history


def pool_coverage_inputs(dataset_root: Path, signal_date: str) -> tuple[int, float | None]:
    """信号日研究池里的涨停股只数和全市场涨停数（研究池覆盖率检查用）；没有该日行情统计时后者为None。"""

    pool = pd.read_csv(dataset_root / "strict_feature_pool.csv", usecols=["trade_date"], dtype={"trade_date": str})
    rows = int((pool["trade_date"].astype(str) == str(signal_date)).sum())
    sentiment = pd.read_csv(dataset_root / "market_sentiment.csv", dtype={"trade_date": str}, low_memory=False)
    day = sentiment[sentiment["trade_date"].astype(str) == str(signal_date)]
    counts = pd.to_numeric(day["limit_up_count"], errors="coerce").dropna()
    return rows, (float(counts.iloc[-1]) if len(counts) else None)


def compute_regime_stall(config, nav, sentiment_path: Path, signal_date: str) -> dict | None:
    """正常行情连续不赚钱的进度（周报与临时复核检查共用）。"""

    section = dict((config.get("equity_curve_stop", {}) or {}).get("weekly_report", {}) or {})
    need_months = int(section.get("regime_stall_months", 3))
    labels = [str(date) for date in nav.index]
    rows = [
        {"ym": ym, "shadow_return": ret, "limit_up_mean": monthly_limit_up_mean(sentiment_path, ym)}
        for ym, ret in completed_month_returns(labels, nav.to_numpy(), count=need_months + 1)
    ]
    return regime_stall_streak(
        rows,
        min_limit_up=float(section.get("regime_stall_min_limit_up", 40)),
        need_months=need_months,
    )


def push_weekly_report(
    config,
    settings,
    nav,
    decision,
    calendar_path: Path,
    signal_date: str,
    sentiment_path: Path | None = None,
    factor_health: dict | None = None,
    detail=None,
) -> bool:
    """每周最后一个开市日推送周报；任何异常只记录，不影响已写出的判定。"""

    try:
        weekly = load_weekly_report_settings(config)
        if not weekly.enabled:
            return False
        opens = open_dates_from_calendar(calendar_path)
        if not is_week_last_open_day(opens, signal_date):
            return False
        regime = None
        stall = None
        if sentiment_path is not None:
            buckets, min_months = load_regime_buckets(config)
            labels = [str(date) for date in nav.index]
            month = str(signal_date)[:6]
            start = next((i for i in range(len(labels) - 1, -1, -1) if labels[i][:6] < month), None)
            values = nav.to_numpy()
            shadow_month = float(values[-1] / values[start] - 1.0) if start is not None else None
            regime = regime_calibration(
                monthly_limit_up_mean(sentiment_path, month),
                shadow_month,
                buckets,
                min_months=min_months,
            )
            stall = compute_regime_stall(config, nav, sentiment_path, signal_date)
        acknowledged = active_acknowledgements(
            (config.get("review_triggers", {}) or {}).get("acknowledged"), str(signal_date)
        )
        payload = weekly_report_payload(
            list(nav.index),
            nav.to_numpy(),
            decision,
            weekly,
            ma_window=settings.ma_window,
            lag=settings.lag_trading_days,
            detail=detail,
            future_open_dates=[date for date in opens if date > str(signal_date)],
            regime=regime,
            regime_stall=stall,
            factor_health=(
                factor_health
                if factor_health is not None
                else compute_factor_health(
                    config,
                    sentiment_path.parent if sentiment_path is not None else PROJECT_ROOT,
                    calendar_path,
                )
            ),
            acknowledged=acknowledged,
        )
        title, body = format_weekly_report(payload)
        notify(title, body, level="timeSensitive" if payload["failures"] else "active")
        print(f"EQUITY_CURVE_STOP_WEEKLY {signal_date} failures={len(payload['failures'])}", flush=True)
        return True
    except Exception:
        traceback.print_exc()
        print(f"EQUITY_CURVE_STOP_WEEKLY_FAILED {signal_date}", flush=True)
        return False


def _live_trades(config) -> tuple[pd.DataFrame, pd.DataFrame]:
    """实盘真实买入（全部腿）与已完整平仓交易（按统一费率估算费用后的净盈亏）。"""

    from src.live_performance import completed_live_trades
    from src.strategy_equity_ledger import _report_config
    from src.strategy_identity import normalize_strategy_frame

    path = PROJECT_ROOT / "reports" / "execution_tracking" / "trade_completion_summary.csv"
    if not path.exists():
        raise FileNotFoundError(f"实盘成交汇总不存在：{path}")
    raw = pd.read_csv(path, dtype={"trade_key": str, "ts_code": str}, low_memory=False)
    if raw.empty:
        return raw, raw
    filled = raw[pd.to_numeric(raw["entry_filled_qty"], errors="coerce").fillna(0).gt(0)].copy()
    filled = normalize_strategy_frame(filled)
    filled["entry_date"] = filled["entry_date"].astype(str).str.replace("-", "", regex=False).str[:8]
    report = _report_config(config)
    report["active_legs"] = sorted({str(leg) for leg in filled["strategy_leg"].fillna("") if str(leg)})
    complete, _quality = completed_live_trades(filled, report)
    return filled, complete


def _completed_months(signal_date: str, count: int = 12) -> list[str]:
    """信号日所在月之前的count个完整自然月（升序）。"""

    first = dt.date(int(signal_date[:4]), int(signal_date[4:6]), 1)
    months: list[str] = []
    for _ in range(count):
        first = (first - dt.timedelta(days=1)).replace(day=1)
        months.append(first.strftime("%Y%m"))
    return sorted(months)


def run_review_trigger_check(
    config,
    settings,
    shadow: dict,
    calendar_path: Path,
    signal_date: str,
    sentiment_path: Path,
    factor_health: dict,
    factor_health_error: str,
) -> bool:
    """每个交易日检查全部临时复核条件；命中就单独推送，返回是否完成（含推送成功）。"""

    section = dict(config.get("review_triggers", {}) or {})
    if not section.get("enabled", False):
        return False
    weekly = load_weekly_report_settings(config)
    warnings_checked = []  # 三级警告只在QMT外（逐笔对账启用时）计算；QMT内这里保持为空，不做任何新事
    nav = shadow["nav"]
    labels = [str(date) for date in nav.index]
    values = nav.to_numpy()
    triggers = []

    def guarded(name: str, func) -> None:
        try:
            triggers.extend(func())
        except Exception as exc:  # 检查自己失败也必须推送，不能当成“没问题”
            traceback.print_exc()
            triggers.append(check_failure_trigger(name, f"{type(exc).__name__}: {exc}"))

    guarded("影子账失败线", lambda: shadow_triggers(
        values,
        window_3m=weekly.window_3m,
        window_6m=weekly.window_6m,
        fail_3m=weekly.shadow_3m_fail,
        fail_6m=weekly.shadow_6m_fail,
        stop_episode=current_stop_episode(
            labels, values, ma_window=settings.ma_window, lag=settings.lag_trading_days,
            detail=shadow["detail"] if expected_method(config) == METHOD_ID else None,
        ),
        worst_missed_gain=weekly.worst_stop_missed_gain,
    ))
    guarded("正常行情连续不赚钱", lambda: regime_stall_triggers(
        compute_regime_stall(config, nav, sentiment_path, signal_date)
    ))
    if factor_health_error:
        triggers.append(check_failure_trigger("因子健康", factor_health_error))
    else:
        triggers.extend(factor_health_triggers(factor_health))

    try:
        filled, complete = _live_trades(config)
    except Exception as exc:
        traceback.print_exc()
        triggers.append(check_failure_trigger("实盘成交汇总", f"{type(exc).__name__}: {exc}"))
    else:
        guarded("实盘连续亏损", lambda: live_loss_streak_triggers(
            monthly_realized_pnl(complete, _completed_months(signal_date)),
            need_months=int(section.get("live_loss_months", 3)),
        ))
        start = str(section.get("alignment_start_date", "") or "")
        if start:
            def _alignment():
                # 到用时才导入：QMT内不做逐笔对账（起始日留空），不必加载M候选单重算
                from src.live_alignment import run_alignment
                from src.strategy_m import m_sort_for_config

                return run_alignment(
                    shadow,
                    filled,
                    ma_window=settings.ma_window,
                    lag=settings.lag_trading_days,
                    start=start,
                    end=str(signal_date),
                    ace_m_start=str(section.get("ace_m_start_date", "") or ""),
                    raw_dir=PROJECT_ROOT / "data" / "raw",
                    m_sort_by=m_sort_for_config(config),
                    ace_m_l_start=str(section.get("ace_m_l_start_date", "") or ""),
                    project_root=PROJECT_ROOT,
                    ac_start=str(section.get("ac_start_date", "") or ""),
                )
            guarded("实盘与正式规则逐笔对账", _alignment)
            # M实盘滑点与逐笔对账一样只在QMT外检查（QMT内起始日留空），两边不会重复推送
            guarded("M实盘滑点", lambda: m_slippage_triggers(m_slippage_stats(
                filled,
                start=str(section.get("ace_m_start_date", "") or ""),
                trades=int(section.get("m_slippage_trades", 10)),
                limit_pct=float(section.get("m_slippage_limit_pct", 1.5)),
            )))
            from src.portfolio_ace_m import FRAMEWORK_ACE_M_L, portfolio_framework

            if portfolio_framework(config) == FRAMEWORK_ACE_M_L:
                # ACE+M+L（2026-11-26）：L实盘滑点，口径同M
                guarded("L实盘滑点", lambda: l_slippage_triggers(l_slippage_stats(
                    filled,
                    start=str(section.get("ace_m_l_start_date", "") or ""),
                    trades=int(section.get("l_slippage_trades", 10)),
                    limit_pct=float(section.get("l_slippage_limit_pct", 1.5)),
                )))
            guarded("A/C实盘滑点", lambda: ace_slippage_triggers(ace_slippage_stats(
                filled,
                start=start,
                trades=int(section.get("ace_slippage_trades", 10)),
                limit_pct=float(section.get("ace_slippage_limit_pct", 1.2)),
            )))
            if (config.get("strategy_warnings") or {}).get("enabled"):
                def _warnings():
                    # 三级警告（中级=策略复核，终极=建议停止交易、优化策略）：只推送，不停任何程序
                    from src.strategy_warnings import run_strategy_warnings

                    found, _metrics = run_strategy_warnings(
                        shadow,
                        factor_health,
                        config,
                        raw_dir=PROJECT_ROOT / "data" / "raw",
                        cache_path=settings.work_dir / "strategy_warning_cache.json",
                        today=str(signal_date),
                        ma_window=settings.ma_window,
                        lag=settings.lag_trading_days,
                        project_root=PROJECT_ROOT,
                    )
                    warnings_checked.append(True)
                    return found
                guarded("三级警告（策略复核/停止交易建议）", _warnings)

    if str(section.get("alignment_start_date", "") or ""):
        # 研究池覆盖率与逐笔对账一样只在QMT外检查（QMT内起始日留空）
        guarded("研究池覆盖率", lambda: pool_coverage_triggers(
            str(signal_date), *pool_coverage_inputs(sentiment_path.parent, str(signal_date)),
            min_ratio=float(section.get("pool_coverage_min_ratio", 0.3)),
            min_limit_up=float(section.get("pool_coverage_min_limit_up", 10)),
        ))

    state_path = PROJECT_ROOT / str(section.get("state_path", "data/state/review_trigger_state.json"))
    try:
        state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    except (OSError, ValueError):
        state = {}
    acknowledged = active_acknowledgements(section.get("acknowledged"), str(signal_date))
    if warnings_checked:
        from src.strategy_warnings import escalate, load_warning_settings

        triggers = escalate(
            triggers,
            state,
            acknowledged=acknowledged,
            today=str(signal_date),
            open_dates=open_dates_from_calendar(calendar_path),
            open_days=load_warning_settings(config).escalate_open_days,
        )
    plan = plan_push(
        triggers,
        state,
        today=str(signal_date),
        open_dates=open_dates_from_calendar(calendar_path),
        remind_every_open_days=int(section.get("remind_every_open_days", 5)),
        acknowledged=acknowledged,
    )
    print(
        f"REVIEW_TRIGGERS {signal_date} active={len(triggers)} acknowledged="
        f"{sum(1 for t in triggers if t.key in acknowledged)} push={plan.kind or 'none'}："
        + ("；".join(t.detail for t in triggers) or "无"),
        flush=True,
    )
    if plan.kind and not notify(plan.title, plan.body, level="timeSensitive"):
        print(f"REVIEW_TRIGGERS_PUSH_FAILED {signal_date}（状态未更新，下个交易日重发）", flush=True)
        return False
    state_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = state_path.with_suffix(state_path.suffix + ".tmp")
    temporary.write_text(json.dumps(plan.state, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(state_path)
    return True


def main() -> int:
    args = parse_args()
    signal_date = str(args.signal_date)
    config = load_json_config(PROJECT_ROOT / "config" / "config.json")
    settings = load_settings(config, PROJECT_ROOT)
    if not settings.enabled:
        print("EQUITY_CURVE_STOP_DISABLED", flush=True)
        return 0
    started = time.time()
    from src.post_market_freshness import producer_identity

    started_identity = producer_identity(PROJECT_ROOT, signal_date, config)
    calendar_path = PROJECT_ROOT / "data" / "raw" / "trade_calendar.csv"
    next_date = next_open_date(calendar_path, signal_date)
    dataset_root = settings.work_dir / "dataset"
    if not (args.reuse_dataset and (dataset_root / "strict_feature_pool.csv").exists()):
        dataset_root = build_dataset(settings, signal_date)
    built_identity = producer_identity(PROJECT_ROOT, signal_date, config)
    if started_identity["source_sha256"] != built_identity["source_sha256"]:
        raise RuntimeError("影子账重建期间代码/配置发生变化，拒绝写判定，下一趟重新计算")
    shadow = build_shadow_replay(
        project_root=PROJECT_ROOT,
        feature_path=dataset_root / "strict_feature_pool.csv",
        sentiment_path=dataset_root / "market_sentiment.csv",
        calendar_path=calendar_path,
        start=settings.history_start,
        end=signal_date,
        work_dir=settings.work_dir,
    )
    nav = shadow["nav"]
    if nav.empty or str(nav.index[-1]) != signal_date:
        raise RuntimeError(
            f"影子净值最后一个行动日={nav.index[-1] if len(nav) else '空'}，不是收盘日{signal_date}"
        )
    previous = load_decision(settings)
    confirmed = expected_method(config) == METHOD_ID
    if confirmed:
        decision = confirmed_decision_for_next_action_date(
            list(nav.index), nav.to_numpy(), next_date, shadow["detail"],
            ma_window=settings.ma_window, lag=settings.lag_trading_days,
        )
    else:
        decision = decision_for_next_action_date(
            list(nav.index), nav.to_numpy(), next_date,
            ma_window=settings.ma_window, lag=settings.lag_trading_days,
        )
    decision.update(
        signal_date=signal_date,
        computed_at=utc_now_iso(),
        history_start=settings.history_start,
        elapsed_seconds=round(time.time() - started, 1),
    )
    finished_identity = producer_identity(PROJECT_ROOT, signal_date, config)
    if finished_identity != built_identity:
        raise RuntimeError("影子账回放期间代码/输入发生变化，拒绝写判定，下一趟重新计算")
    decision["producer_identity"] = finished_identity
    decision["research_pool_sha256"] = hashlib.sha256(
        (dataset_root / "strict_feature_pool.csv").read_bytes()).hexdigest()
    decision["diagnostic_dataset_reused"] = bool(args.reuse_dataset)
    write_shadow_nav(settings, nav)
    write_decision(settings, decision)
    state = "允许开仓" if decision["allowed"] else "停手"
    print(f"EQUITY_CURVE_STOP {next_date} {state}：{decision['reason']}", flush=True)

    was_allowed = previous.get("allowed") if previous else None
    if was_allowed is not None and bool(was_allowed) != bool(decision["allowed"]):
        if decision["allowed"]:
            notify(
                f"✅ 方案甲恢复开仓：{next_date}",
                f"{decision['reason']}。{next_date}起A/C恢复正常目标上限；"
                "实际新仓另受联开、连亏、总仓位及现金约束。",
                level="timeSensitive",
            )
        else:
            reason = (f"{decision['reason']}。影子净值回到均线或以上且近三笔已平仓复利为正，才恢复正常目标。"
                      if confirmed else "滞后影子净值低于均线，回到均线或以上后恢复正常目标。")
            notify(
                f"⏸ 方案甲停手：{next_date}起ACE按20%小仓执行",
                reason + "已有持仓照常到期卖出。实际新仓另受联开、连亏、总仓位及现金约束。",
                level="timeSensitive",
            )
    sentiment_path = dataset_root / "market_sentiment.csv"
    factor_health, factor_health_error = compute_factor_health_checked(config, dataset_root, calendar_path)
    push_weekly_report(
        config,
        settings,
        nav,
        decision,
        calendar_path,
        signal_date,
        sentiment_path=sentiment_path,
        factor_health=factor_health,
        detail=shadow["detail"] if confirmed else None,
    )
    try:
        run_review_trigger_check(
            config, settings, shadow, calendar_path, signal_date,
            sentiment_path, factor_health, factor_health_error,
        )
    except Exception as exc:  # 判定已写出；检查整体失败也要让用户知道
        traceback.print_exc()
        notify(
            "⚠️ 临时复核触发检查没有完成",
            f"{type(exc).__name__}: {exc}。今天的失败条件没有被检查，次日停手判定不受影响。"
            "请在Claude发送：甲·临时复核（先修好这项检查）。",
            level="timeSensitive",
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        traceback.print_exc()
        notify(
            "⛔ 方案甲停手门禁计算失败",
            f"{type(exc).__name__}: {exc}。次日将按fail-closed不开新仓，请检查收盘流水线⑬。",
            level="timeSensitive",
        )
        raise SystemExit(1)
